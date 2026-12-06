#!/usr/bin/env python3
"""Tests for scripts/import_signup.py — the panel import CLI (issue #5).

Plain asserts, no pytest. Run with:
    ./venv/bin/python tests/test_import_signup.py
"""

import base64
import contextlib
import io
import json
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import import_signup  # noqa: E402

STATE = {
    "email": "alice@d.test",
    "password": "pw-abcdef123456",
    "service_token": "st-xyz-0123456789",
    "user_id": "42",
    "xiaomichatbot_ph": "ph-abc-9876543210",
    "phase": "signup",
    "status": "cookies_captured",
    "updated_at": "2026-12-06T15:00:00Z",
}


def write_state(directory, state=STATE):
    path = Path(directory) / f"{state['email']}.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


class StubPanel:
    """Local stand-in for POST /api/account/import-cookie."""

    def __init__(self, body=None, status=200):
        self.requests = []
        self.body = body if body is not None else {"ok": True, "user_id": "42", "response": "hi"}
        self.status = status
        panel = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                panel.requests.append({
                    "path": self.path,
                    "authorization": self.headers.get("Authorization", ""),
                    "body": self.rfile.read(length).decode("utf-8"),
                })
                payload = json.dumps(panel.body).encode("utf-8")
                self.send_response(panel.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.httpd.shutdown()
        self.httpd.server_close()


def run_main(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = import_signup.main(argv, env if env is not None else {"MIMO_ADMIN_PASSWORD": "test-pass"})
    return code, out.getvalue(), err.getvalue()


def basic_for(password):
    return base64.b64encode(f"admin:{password}".encode()).decode()


def test_load_state_by_email_and_by_path():
    with tempfile.TemporaryDirectory() as directory:
        path = write_state(directory)

        by_email = import_signup.load_state("alice@d.test", directory)
        assert by_email["user_id"] == "42"
        by_path = import_signup.load_state(str(path), directory)
        assert by_path["service_token"] == STATE["service_token"]


def test_load_state_rejects_a_state_without_cookies():
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory, {**STATE, "status": "address_minted", "service_token": ""})
        try:
            import_signup.load_state("alice@d.test", directory)
        except ValueError as error:
            assert "cookies" in str(error).lower()
        else:
            raise AssertionError("a state without cookies must be rejected")


def test_dry_run_prints_masked_payload_and_posts_nothing():
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        with StubPanel() as panel:
            code, out, _ = run_main([
                "alice@d.test", "--state-dir", directory,
                "--panel-url", panel.url, "--no-import",
            ])
            assert code == 0
            assert panel.requests == []
    assert STATE["service_token"] not in out
    assert STATE["xiaomichatbot_ph"] not in out
    assert "st-xyz" in out  # the masked prefix is still recognizable


def test_import_posts_the_three_cookies_with_basic_auth():
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        with StubPanel() as panel:
            code, out, _ = run_main(["alice@d.test", "--state-dir", directory, "--panel-url", panel.url])
            assert code == 0
            assert len(panel.requests) == 1
            request = panel.requests[0]
            assert request["path"] == "/api/account/import-cookie"
            assert request["authorization"] == f"Basic {basic_for('test-pass')}"
            assert json.loads(request["body"]) == {
                "serviceToken": STATE["service_token"],
                "userId": STATE["user_id"],
                "xiaomichatbot_ph": STATE["xiaomichatbot_ph"],
            }
    assert "42" in out


def test_import_strips_cookie_quotes_from_the_state():
    # Browser jars and DevTools show these values wrapped in quotes; the panel
    # needs them bare or MiMo answers 401.
    quoted = {**STATE, "service_token": f'"{STATE["service_token"]}"', "xiaomichatbot_ph": f'"{STATE["xiaomichatbot_ph"]}"'}
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory, quoted)
        with StubPanel() as panel:
            code, _, _ = run_main(["alice@d.test", "--state-dir", directory, "--panel-url", panel.url])
            assert code == 0
            sent = json.loads(panel.requests[0]["body"])
    assert sent["serviceToken"] == STATE["service_token"]
    assert sent["xiaomichatbot_ph"] == STATE["xiaomichatbot_ph"]


def test_the_panel_import_cookie_endpoint_strips_quotes():
    # Same root cause on the panel side: values pasted from DevTools come quoted.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import app.routes as routes
    from app.auth import verify_admin

    seen = []

    async def fake_validate(st, uid, ph):
        seen.append((st, uid, ph))
        return {"ok": True}

    original = routes._validate_and_save
    routes._validate_and_save = fake_validate
    try:
        api = FastAPI()
        api.include_router(routes.router)
        api.dependency_overrides[verify_admin] = lambda: "admin"
        response = TestClient(api).post("/api/account/import-cookie", json={
            "serviceToken": ' "st+/=" ', "userId": "42", "xiaomichatbot_ph": '"ph=="',
        })
    finally:
        routes._validate_and_save = original
    assert response.json() == {"ok": True}
    assert seen == [("st+/=", "42", "ph==")]


def test_a_panel_rejection_exits_5():
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        body = {"ok": False, "error": "验证失败 (HTTP 401): bad cookie"}
        with StubPanel(body=body) as panel:
            code, _, err = run_main(["alice@d.test", "--state-dir", directory, "--panel-url", panel.url])
    assert code == 5
    assert "验证失败" in err


def test_a_missing_state_exits_2():
    with tempfile.TemporaryDirectory() as directory:
        code, _, err = run_main(["nobody@d.test", "--state-dir", directory])
    assert code == 2
    assert "nobody@d.test" in err


def test_an_unreachable_panel_exits_6():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        code, _, err = run_main([
            "alice@d.test", "--state-dir", directory,
            "--panel-url", f"http://127.0.0.1:{port}",
        ])
    assert code == 6
    assert "panel" in err.lower()


def test_main_with_a_missing_config_exits_2():
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        code, _, err = run_main(
            [
                "alice@d.test", "--state-dir", directory,
                "--config", str(Path(directory) / "config.json"),
            ],
            env={},
        )
    assert code == 2
    assert "config" in err.lower()


def test_a_malformed_panel_response_exits_6():
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        with StubPanel(body=[]) as panel:
            code, _, err = run_main(["alice@d.test", "--state-dir", directory, "--panel-url", panel.url])
    assert code == 6
    assert "malformed" in err.lower()


def test_a_state_file_that_is_not_an_object_exits_2():
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory) / "alice@d.test.json").write_text("null", encoding="utf-8")
        code, _, err = run_main(["alice@d.test", "--state-dir", directory])
    assert code == 2
    assert "alice@d.test" in err


def test_the_admin_password_can_come_from_a_plaintext_config():
    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        config = Path(directory) / "config.json"
        config.write_text(json.dumps({"admin_password": "from-config"}), encoding="utf-8")
        before = config.read_text(encoding="utf-8")
        with StubPanel() as panel:
            code, _, _ = run_main(
                [
                    "alice@d.test", "--state-dir", directory,
                    "--panel-url", panel.url, "--config", str(config),
                ],
                env={},
            )
            assert code == 0
            assert panel.requests[0]["authorization"] == f"Basic {basic_for('from-config')}"
        assert config.read_text(encoding="utf-8") == before
        assert not (Path(directory) / ".secret_key").exists()


def test_an_encrypted_admin_password_is_decrypted_without_touching_the_config():
    from cryptography.fernet import Fernet

    with tempfile.TemporaryDirectory() as directory:
        write_state(directory)
        key = Fernet.generate_key()
        (Path(directory) / ".secret_key").write_bytes(key)
        token = Fernet(key).encrypt(b"super-secret").decode("ascii")
        config = Path(directory) / "config.json"
        config.write_text(json.dumps({"admin_password": "enc:v1:" + token}), encoding="utf-8")
        before = config.read_text(encoding="utf-8")
        with StubPanel() as panel:
            code, _, _ = run_main(
                [
                    "alice@d.test", "--state-dir", directory,
                    "--panel-url", panel.url, "--config", str(config),
                ],
                env={},
            )
            assert code == 0
            assert panel.requests[0]["authorization"] == f"Basic {basic_for('super-secret')}"
        assert config.read_text(encoding="utf-8") == before


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} tests passed")
