from itsdangerous import URLSafeTimedSerializer
from unittest.mock import MagicMock
from flask import g
from server import app
from types import SimpleNamespace
from functools import cache
from time import time
import io
import pymupdf
import pytest
from sqlalchemy import create_engine, event, text
import watermarking_utils as wm
import server
from itsdangerous import TimestampSigner


@pytest.fixture
def identification_engine(monkeypatch):
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def sqlite_binary_comparison(conn, cursor, statement, parameters, context, executemany):
        # SQLite TEXT already uses BINARY collation and lacks MariaDB's unary BINARY.
        return statement.replace("BINARY ", ""), parameters

    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE Documents (id INTEGER PRIMARY KEY, ownerid INTEGER)"))
        conn.execute(text("""CREATE TABLE Versions (
            id INTEGER PRIMARY KEY, documentid INTEGER, method TEXT,
            secret TEXT, intended_for TEXT
        )"""))
        conn.execute(text("INSERT INTO Documents VALUES (42, 1), (43, 1), (44, 2)"))
        conn.execute(text("""INSERT INTO Versions VALUES
            (1, 42, 'invisible-text', 'single', 'Alice'),
            (2, 42, 'invisible-text', 'shared', 'Bob'),
            (3, 42, 'invisible-text', 'shared', 'Charlie'),
            (4, 43, 'invisible-text', 'unmatched', 'David'),
            (5, 42, 'redundant-qr', 'unmatched', 'Emma'),
            (6, 42, 'invisible-text', 'UNMATCHED', 'Frank'),
            (7, 42, 'INVISIBLE-TEXT', 'unmatched', 'Grace')
        """))
    monkeypatch.setitem(app.config, "_ENGINE", engine)
    try:
        yield
    finally:
        engine.dispose()


def identification_pdf(width=595, height=842):
    with pymupdf.open() as pdf:
        pdf.new_page(width=width, height=height)
        return pdf.tobytes()


@cache
def marked_pdf(secret):
    return wm.apply_watermark(method="invisible-text", pdf=identification_pdf(),
                              secret=secret, key="test-key")


@pytest.fixture(scope="module")
def qr_pdf():
    return wm.apply_watermark(method="redundant-qr", pdf=identification_pdf(1000, 1000),
                              secret="unmatched", key="qr-test-key")


def owner_token():
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
        "uid": 1, "login": "owner", "email": "owner@example.test"
    })


@pytest.fixture
def identify(identification_engine):
    client = app.test_client()
    token = owner_token()

    def post(doc=42, pdf=marked_pdf("single"), auth=token, **fields):
        data = {"method": "invisible-text", "key": "test-key", **fields}
        data = {k: v for k, v in data.items() if v is not None}
        if pdf is not None:
            data["file"] = (io.BytesIO(pdf), "copy.pdf", "application/pdf")
        return client.post(
            f"/api/identify-document/{doc}", data=data, content_type="multipart/form-data",
            headers={"Authorization": f"Bearer {auth}"} if auth else {},
        )
    return post


def assert_identification_error(response, status):
    assert response.status_code == status, response.get_data(as_text=True)
    assert response.is_json
    assert set(response.json) == {"error"}
    assert isinstance(response.json["error"], str) and response.json["error"].strip()


@pytest.mark.parametrize("secret, position, matches", [
    pytest.param("single", "center", [{"versionid": 1, "intended_for": "Alice"}], id="one-match"),
    pytest.param("shared", "corners", [
        {"versionid": 2, "intended_for": "Bob"},
        {"versionid": 3, "intended_for": "Charlie"},
    ], id="multiple-matches"),
    pytest.param("unmatched", None, [], id="no-matches"),
])
def test_identify_document(identify, secret, position, matches):
    response = identify(pdf=marked_pdf(secret), position=position)
    assert response.status_code == 200, response.data
    assert response.is_json
    assert response.json == {
        "documentid": 42, "method": "invisible-text", "secret": secret, "matches": matches,
    }


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_identify_document_unsupported_method(method):
    response = app.test_client().open("/api/identify-document/42", method=method)
    assert_identification_error(response, 405)
    assert response.json == {"error": "method not allowed"}
    assert set(response.allow) == {"POST", "OPTIONS"}


def test_identify_document_head_and_options():
    client = app.test_client()
    head = client.head("/api/identify-document/42")
    options = client.options("/api/identify-document/42")
    assert head.status_code == 405 and head.is_json
    assert options.status_code == 200
    for response in (head, options):
        assert response.data == b""
        assert set(response.allow) == {"POST", "OPTIONS"}


def test_identify_document_malformed_path():
    response = app.test_client().post("/api/identify-document/42/extra")
    assert_identification_error(response, 404)
    assert response.json == {"error": "invalid identification path"}


def test_identify_document_routing_preserves_other_routes():
    client = app.test_client()
    with client.get("/style.css") as css:
        assert css.status_code == 200
        assert css.mimetype == "text/css"
    missing = client.get("/api/identify-documentation/42")
    assert missing.status_code == 404
    assert missing.mimetype == "text/html"
    unsupported = client.put("/api/read-watermark/42")
    assert unsupported.status_code == 405
    assert unsupported.mimetype == "text/html"
    assert client.post("/api/read-watermark/42").status_code == 401


@pytest.mark.parametrize("kind", ["missing", "invalid", "expired"])
def test_identify_document_authentication(identify, monkeypatch, kind):
    token = None
    if kind == "invalid":
        token = "invalid-token"
    elif kind == "expired":
        old = int(time()) - app.config["TOKEN_TTL_SECONDS"] - 60
        with monkeypatch.context() as clock:
            clock.setattr(TimestampSigner, "get_timestamp", lambda self: old)
            token = owner_token()
    response = identify(auth=token)
    assert_identification_error(response, 401)
    if kind == "expired":
        assert response.json["error"] == "Token expired"


def test_identify_document_ownership(identify):
    foreign, missing = identify(doc=44), identify(doc=999)
    for response in (foreign, missing):
        assert_identification_error(response, 404)
    assert foreign.data == missing.data


@pytest.mark.parametrize("pdf", [None, b"", b"plain text", b"%PDF-1.7\nbroken\n%%EOF"],
                         ids=["missing", "empty", "disguised", "malformed"])
def test_identify_document_invalid_pdf(identify, monkeypatch, pdf):
    reader = MagicMock()
    monkeypatch.setattr(wm, "read_watermark", reader)
    assert_identification_error(identify(pdf=pdf), 400)
    reader.assert_not_called()


@pytest.mark.parametrize("fields", [
    pytest.param({"method": None}, id="missing-method"),
    pytest.param({"key": None}, id="missing-key"),
    pytest.param({"key": "   "}, id="blank-key"),
    pytest.param({"method": ["invisible-text"] * 2}, id="duplicate-method"),
    pytest.param({"position": "left"}, id="invalid-position"),
])
def test_identify_document_invalid_parameters(identify, fields):
    assert_identification_error(identify(**fields), 400)


def test_identify_document_unknown_method(identify):
    assert_identification_error(identify(method="not-registered"), 405)


@pytest.mark.parametrize("failure", ["database", "extraction"])
def test_identify_document_error_disclosure(identify, monkeypatch, failure):
    error = RuntimeError("SELECT secret FROM Versions /private/db password=private-test-key")
    fail = MagicMock(side_effect=error)
    if failure == "database":
        monkeypatch.setattr(app.config["_ENGINE"], "connect", fail)
    else:
        monkeypatch.setattr(wm, "read_watermark", fail)
    response = identify()
    fail.assert_called_once()
    assert_identification_error(response, 500)
    assert response.json == {"error": "document identification failed"}


@pytest.mark.parametrize("position, status", [("all", 200), ("bad", 400)])
def test_identify_document_cleanup(identify, tmp_path, monkeypatch, position, status):
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    streams = []
    parse = server.parse_form_data

    def track_uploads(environ, *, stream_factory, **options):
        def capture(*args, **kwargs):
            stream = stream_factory(*args, **kwargs)
            streams.append(stream)
            return stream
        return parse(environ, stream_factory=capture, **options)

    monkeypatch.setattr(server, "parse_form_data", track_uploads)
    response = identify(position=position)
    assert response.status_code == status
    assert streams and all(stream.closed for stream in streams)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", ["missing-watermark", "wrong-key"])
def test_identify_document_extraction_failure(identify, qr_pdf, failure):
    if failure == "wrong-key":
        response = identify(pdf=qr_pdf, method="redundant-qr", key="wrong-key")
    else:
        response = identify(pdf=identification_pdf())
    assert_identification_error(response, 400)
    assert response.json["error"] == "watermark extraction failed"


def test_identify_document_redundant_qr(identify, qr_pdf):
    response = identify(pdf=qr_pdf, method="redundant-qr", key="qr-test-key")
    assert response.status_code == 200, response.data
    assert response.json == {
        "documentid": 42, "method": "redundant-qr", "secret": "unmatched",
        "matches": [{"versionid": 5, "intended_for": "Emma"}],
    }


@pytest.mark.parametrize("limit", ["bytes", "pixels-per-page"])
def test_identify_document_limits(identify, monkeypatch, limit):
    reader = MagicMock()
    monkeypatch.setattr(wm, "read_watermark", reader)
    if limit == "bytes":
        response = identify(pdf=b"x" * (16 * 1024 * 1024))  # plus multipart overhead
    else:
        response = identify(pdf=identification_pdf(1334, 1334), method="redundant-qr")
    assert_identification_error(response, 413)
    reader.assert_not_called()


def test_healthz_route():
    client = app.test_client()
    resp = client.get("/healthz")

    assert resp.status_code == 200
    assert resp.is_json
    
def test_delete_document_requires_authentication():
    client = app.test_client()

    resp = client.delete("/api/delete-document/1")

    assert resp.status_code == 401

def test_get_document_requires_authentication():
    client = app.test_client()

    resp = client.get("/api/get-document/1")

    assert resp.status_code == 401
    assert resp.is_json
    assert resp.get_json()["error"] == "Missing or invalid Authorization header"


def test_create_watermark_rejects_invalid_json():
    serializer = URLSafeTimedSerializer(
        app.config["SECRET_KEY"],
        salt="tatou-auth"
    )
    token = serializer.dumps({
        "uid": 999999,
        "login": "fuzz_test",
        "email": "fuzz@example.invalid"
    })

    client = app.test_client()

    response = client.post(
        "/api/create-watermark/999999",
        json=True,
        headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "JSON body must be an object"


def test_create_watermark_body_id_rejects_invalid_json():
    serializer = URLSafeTimedSerializer(
        app.config["SECRET_KEY"],
        salt="tatou-auth"
    )

    token = serializer.dumps({
        "uid": 999999,
        "login": "fuzz_test",
        "email": "fuzz@example.invalid"
    })

    response = app.test_client().post(
        "/api/create-watermark",
        json=True,
        headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "JSON body must be an object"


def test_upload_document_when_filename_not_empty():
    view = app.view_functions["upload_document"]

    with app.test_request_context(
        "/api/upload-document",
        method="POST",
        data={"file":(io.BytesIO(b"not a pdf"), "test.pdf", "text/plain")},
        content_type="multipart/form-data", 
    ):
        response, status = view.__wrapped__()

    assert status == 400
    assert response.get_json()["error"] == "invalid file type"


def test_get_document_returns_404_when_not_owned(monkeypatch):
    engine = MagicMock()

    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = None

    monkeypatch.setitem(app.config, "_ENGINE", engine)

    with app.test_request_context(
        "/api/get-document/13"):
        g.user = {"id":31}
        response, status = app.view_functions["get_document"].__wrapped__(13)

    assert status == 404
    assert response.get_json()["error"] == "document not found"


def test_create_user_requires_fields():
    client = app.test_client()

    response = client.post(
        "/api/create-user",
        json={}
    )

    assert response.status_code == 400
    assert "error" in response.get_json()

def test_login_requires_credentials():
    client = app.test_client()

    response = client.post(
        "/api/login",
        json={}
    )

    assert response.status_code == 400
    assert "error" in response.get_json()

def test_list_documents_requires_authentication():
    client = app.test_client()

    response = client.get("/api/list-documents")

    assert response.status_code == 401

def test_list_versions_requires_authentication():
    client = app.test_client()

    response = client.get("/api/list-versions")

    assert response.status_code == 401

def test_list_versions_by_id_requires_authentication():
    client = app.test_client()

    response = client.get("/api/list-versions/1")

    assert response.status_code == 401

def test_list_all_versions_requires_authentication():
    client = app.test_client()

    response = client.get("/api/list-all-versions")

    assert response.status_code == 401

def test_get_document_without_id_requires_authentication():
    client = app.test_client()

    response = client.get("/api/get-document")

    assert response.status_code == 401

def test_delete_document_without_id_requires_authentication():
    client = app.test_client()

    response = client.delete("/api/delete-document")

    assert response.status_code == 401

def test_delete_document_post_requires_authentication():
    client = app.test_client()

    response = client.post("/api/delete-document", json={"id": 1})

    assert response.status_code == 401

def test_read_watermark_requires_authentication():
    client = app.test_client()

    response = client.post("/api/read-watermark", 
                           json={
                               "id": 1,
                               "method":"invisible-text",
                               "key":"test"
                               }
                            )
    

    assert response.status_code == 401

def test_read_watermark_by_id_requires_authentication():
    client = app.test_client()

    response = client.post("/api/read-watermark/1", 
                           json={
                               "method":"invisible-text",
                               "key":"test"
                               }
                            )
    

    assert response.status_code == 401

def test_get_document_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owned.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")

    row = MagicMock()
    row.path = str(pdf_path)
    row.name = "owned.pdf"
    row.sha256 = "abc123"

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)

    with app.test_request_context(
        "/api/get-document/1"):
        g.user = {"id": 1}
        response = app.view_functions["get_document"].__wrapped__(1)

    assert response.status_code == 200
    assert response.mimetype == "application/pdf"


def test_delete_document_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owned.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")

    row = MagicMock()
    row.id = 1
    row.path = str(pdf_path)

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)

    with app.test_request_context(
        "/api/delete-document/1",
        method = "DELETE"
        ):
        g.user = {"id": 1}
        response, status = app.view_functions["delete_document"].__wrapped__(1)

    assert status == 200

    data = response.get_json()
    assert data["deleted"] is True
    assert data["id"] == 1
    assert data["file_deleted"] is True
    assert not pdf_path.exists()

def test_read_watermark_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owned.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")

    row = MagicMock()
    row.id = 1
    row.name = "owned.pdf"
    row.path = str(pdf_path)

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)

    monkeypatch.setattr("server.WMUtils.read_watermark", lambda method, pdf, key: "synthetic secret")

    with app.test_request_context(
        "/api/read-watermark/1",
        method="POST",
        json={
            "method": "invisible-text",
            "key": "test-key"
        }
    ):
        g.user = {"id": 1}
        response, status = app.view_functions["read_watermark"].__wrapped__(1)

    assert status == 201

    data = response.get_json()
    assert data["documentid"] == 1
    assert data["secret"] == "synthetic secret"
    assert data["method"] == "invisible-text"

def test_list_documents_success(monkeypatch):
    row = SimpleNamespace(id=1, name="owned.pdf", creation="2026-10-20T12:00:00", sha256_hex="ABC123", size=123)

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.all.return_value = [row]

    monkeypatch.setitem(app.config, "_ENGINE", engine)

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
        "uid": 1,
        "login": "owner",
        "email": "owner@example.test"
    })

    response = app.test_client().get(
        "/api/list-documents",
        headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200

    data = response.get_json()
    assert len(data["documents"]) == 1
    assert data["documents"][0]["id"] == 1
    assert data["documents"][0]["name"] == "owned.pdf"


def test_list_versions_success(monkeypatch):
    row = SimpleNamespace(id=10, documentid=1, link="test-link", intended_for="Group_01", secret="test_secret", method="invisible-text"
    )

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.all.return_value = [row]

    monkeypatch.setitem(app.config, "_ENGINE", engine)

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
        "uid": 1,
        "login": "owner",
        "email": "owner@example.test"
    })

    response = app.test_client().get(
        "/api/list-versions/1",
        headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200

    data = response.get_json()
    assert len(data["versions"]) == 1
    assert data["versions"][0]["id"] == 10
    assert data ["versions"][0]["secret"] == "test_secret"

def test_list_versions_query_parameter_success(monkeypatch):
    row = SimpleNamespace(id=10, documentid=1, link="test-link", intended_for="Group_01", secret="test_secret", method="invisible-text"
    )
    
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.all.return_value = [row]

    monkeypatch.setitem(app.config, "_ENGINE", engine)  

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
        "uid": 1,
        "login": "owner",
        "email": "owner@example.test"
    })

    response = app.test_client().get(
        "/api/list-versions?id=1",
        headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200
    assert len(response.get_json()["versions"]) == 1

def test_list_all_versions_success(monkeypatch):
    row = SimpleNamespace(id=10, documentid=1, link="test-link", intended_for="Group_01", method="invisible-text"
    )

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.all.return_value = [row]

    monkeypatch.setitem(app.config, "_ENGINE", engine)

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
        "uid": 1,
        "login": "owner",
        "email": "owner@example.test"
    })

    response = app.test_client().get(
        "/api/list-all-versions",
        headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200

    data = response.get_json()
    assert len(data["versions"]) == 1
    assert data["versions"][0]["documentid"] == 1   
    assert data["versions"][0]["link"] == "test-link"


def test_get_watermarking_methods_success():
    response = app.test_client().get("/api/get-watermarking-methods")

    assert response.status_code == 200

    data = response.get_json()
    assert "methods" in data
    assert "count" in data
    assert data["count"] == len(data["methods"])


def test_create_user_success(monkeypatch):
    insert_result = MagicMock()
    insert_result.lastrowid = 1

    user_row = SimpleNamespace(id=1, email="owner@example.test", login="owner")

    conn= MagicMock()
    conn.execute.side_effect = [
        insert_result,  
        MagicMock(one=MagicMock(return_value=user_row))
     ]  

    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn

    monkeypatch.setitem(app.config, "_ENGINE", engine)

    response = app.test_client().post(
        "/api/create-user",
        json={
            "email": "owner@example.test",
            "login": "owner",
            "password": "test-password"
        }
    )

    assert response.status_code == 201

    data = response.get_json()
    assert data["id"] == 1
    assert data["email"] == "owner@example.test"
    assert data["login"] == "owner"


def test_login_success(monkeypatch):
    user_row = SimpleNamespace(id=1, email="owner@example.test", login="owner", hpassword="fake-hash")

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = user_row

    monkeypatch.setitem(app.config, "_ENGINE", engine)

    monkeypatch.setattr("server.check_password_hash", lambda stored_hash, password: True)


    response = app.test_client().post(
        "/api/login",
        json={
            "email": "owner@example.test",
            "password": "test-password"
        }
    )

    assert response.status_code == 200

    data = response.get_json()
    assert "token" in data
    assert data ["token_type"] == "bearer"

def test_upload_document_success(monkeypatch, tmp_path):
    row = SimpleNamespace(id=1, name="uploaded.pdf", creation="2026-10-20T12:00:00", sha256_hex="ABC123", size=20)

    conn = MagicMock()

    # 1. INSERT INTO Documents
    # 2. SELECT LAST_INSERT_ID()
    # 3. SELECT document row
    insert_result = MagicMock()
    last_id_result = MagicMock()
    last_id_result.scalar.return_value = 1
    select_result = MagicMock()
    select_result.one.return_value = row

    conn.execute.side_effect = [
        insert_result,  
        last_id_result,  
        select_result  
    ]
    
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
        "uid": 1,
        "login": "owner",
        "email": "owner@example.test"
    })

    response = app.test_client().post(
        "/api/upload-document",
        data={
            "name": "uploaded.pdf",
            "file": (io.BytesIO(b"%PDF-1.4\n% test pdf\n"), "uploaded.pdf", "application/pdf")
        },
        content_type="multipart/form-data",
        headers={"Authorization": f"Bearer {token}"}    
    )

    assert response.status_code == 201

    data = response.get_json()
    assert data["id"] == 1
    assert data["name"] == "uploaded.pdf"


def test_get_version_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "watermarked.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")

    row = SimpleNamespace(
        id=10,
        documentid=1,
        link="test-link",
        intended_for="Group_01",
        path=str(pdf_path)
    )
    
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)

    response = app.test_client().get(
        "/api/get-version/test-link"
    )

    assert response.status_code == 200
    assert response.mimetype == "application/pdf"

def test_get_document_query_parameter_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owned.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")

    row = SimpleNamespace(
        path=str(pdf_path),
        name="owned.pdf",
        sha256_hex="ABC123",
        size=20
    )

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row
    
    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
            "uid": 1,
            "login": "owner",
            "email": "owner@example.test" 
    })

    response = app.test_client().get(
        "/api/get-document?id=1",
        headers={"Authorization": f"Bearer {token}"} 
        
    )

    assert response.status_code == 200
    assert response.mimetype == "application/pdf"  


def test_delete_document_body_id_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owned.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")

    row = SimpleNamespace(
        id = 1,
        path=str(pdf_path)
    )

    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row
    engine.begin.return_value.__enter__.return_value = MagicMock()

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)
    
    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
                "uid": 1,
                "login": "owner",
                "email": "owner@example.test" 
        })
    
    response = app.test_client().post(
        "/api/delete-document",
        json={"id":1},
        headers={"Authorization": f"Bearer {token}"} 
    )

    assert response.status_code == 200

    data = response.get_json()
    assert data["deleted"] is True
    assert data["id"] == 1
    assert not pdf_path.exists()

def test_read_watermark_body_id_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owned.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")
    
    row = SimpleNamespace(
        id = 1,
        name="owned.pdf",
        path=str(pdf_path)
        )
    
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)
    
    monkeypatch.setattr("server.WMUtils.read_watermark", lambda method, pdf, key: "synthetic secret")

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
                    "uid": 1,
                    "login": "owner",
                    "email": "owner@example.test" 
            })
        
    response = app.test_client().post(
            "/api/read-watermark",
            json={"id":1,
                  "method": "invisible-text",
                  "key": "test-key"
                  },
            headers={"Authorization": f"Bearer {token}"} 
    )

    assert response.status_code == 201

    data = response.get_json()
    assert data ["documentid"] == 1
    assert data ["secret"] == "synthetic secret"
    assert data ["method"] == "invisible-text"


def test_delete_document_query_parameter_success(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owned.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test pdf\n")
    
    row = SimpleNamespace(
        id = 1,
        path=str(pdf_path)
        )
    
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.first.return_value = row
    engine.begin.return_value.__enter__.return_value = MagicMock()

    monkeypatch.setitem(app.config, "_ENGINE", engine)
    monkeypatch.setitem(app.config, "STORAGE_DIR", tmp_path)
    

    token = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="tatou-auth").dumps({
                    "uid": 1,
                    "login": "owner",
                    "email": "owner@example.test" 
            })
        
    response = app.test_client().delete(
            "/api/delete-document?id=1",
            headers={"Authorization": f"Bearer {token}"} 
    )

    assert response.status_code == 200

    data = response.get_json()
    assert data ["deleted"] is True
    assert int(data["id"]) == 1
    assert not pdf_path.exists()
