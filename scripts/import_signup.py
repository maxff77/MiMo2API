#!/usr/bin/env python3
"""Import a signup-probe account into MiMo2API's pool through the admin panel.

Reads the state JSON written by tools/xiaomi-signup/signup-xiaomi.mjs and calls
the running server's POST /api/account/import-cookie, which validates the
account with a real "hi" call before saving. Never writes config.json: the
running server saves from memory and would overwrite the file.

The admin password comes from MIMO_ADMIN_PASSWORD when set, otherwise it is
read (never written) from config.json and Fernet-decrypted with .secret_key.
Passwords never go in argv.

Exit codes: 0 ok, 2 config/state error, 5 the panel rejected the account,
6 the panel is unreachable or answered with an HTTP error.
"""

import argparse
import base64
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_STATE_DIR = Path.home() / ".mimo2api-auth" / "signup"
DEFAULT_PANEL_URL = "http://127.0.0.1:8080"
COOKIE_FIELDS = ("service_token", "user_id", "xiaomichatbot_ph")


def mask(value: str) -> str:
    value = str(value or "")
    if len(value) <= 12:
        return "***"
    return f"{value[:6]}…{value[-4:]}"


def load_state(target: str, state_dir: str) -> dict:
    path = Path(target)
    if not path.is_file():
        path = Path(state_dir) / f"{target}.json"
    if not path.is_file():
        raise FileNotFoundError(f"no state file for {target} in {state_dir}")
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError(f"state file is not a JSON object: {path}")
    missing = [field for field in COOKIE_FIELDS if not state.get(field)]
    if missing:
        raise ValueError(
            f"state has no cookies yet ({', '.join(missing)}); "
            "the browser step did not finish"
        )
    return state


def unquote(value) -> str:
    """Browser jars and DevTools keep these cookies as "..."; MiMo needs them bare."""
    value = str(value or "").strip()
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value


def payload_of(state: dict) -> dict:
    return {
        "serviceToken": unquote(state["service_token"]),
        "userId": unquote(state["user_id"]),
        "xiaomichatbot_ph": unquote(state["xiaomichatbot_ph"]),
    }


def masked_payload(payload: dict) -> dict:
    return {key: mask(value) for key, value in payload.items()}


ENC_PREFIX = "enc:v1:"


def decrypt_admin_password(raw: str, config_path: Path) -> str:
    """Read-only copy of app.config.SecretBox.decrypt.

    Importing app.config instantiates its module-level ConfigManager, which can
    create or rewrite config.json as a side effect; the importer must never
    write the file it is reading.
    """
    if not isinstance(raw, str) or not raw:
        return ""
    if not raw.startswith(ENC_PREFIX):
        return raw  # legacy plaintext
    key_path = config_path.parent / ".secret_key"
    if not key_path.is_file():
        raise FileNotFoundError(f"missing {key_path}; cannot decrypt admin_password")
    from cryptography.fernet import Fernet, InvalidToken

    try:
        blob = raw[len(ENC_PREFIX):].encode("ascii")
        return Fernet(key_path.read_bytes().strip()).decrypt(blob).decode("utf-8")
    except (InvalidToken, ValueError) as error:
        raise RuntimeError(f"cannot decrypt admin_password: {error}")


def read_admin_password(config_file: str | None, env) -> str:
    override = (env.get("MIMO_ADMIN_PASSWORD") or "").strip()
    if override:
        return override
    path = Path(config_file) if config_file else ROOT / "config.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"config file not found: {path}; set MIMO_ADMIN_PASSWORD or pass --config"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"cannot read {path}: {error}")
    if not isinstance(data, dict):
        raise RuntimeError(f"unexpected config shape in {path}")
    return decrypt_admin_password(data.get("admin_password", ""), path)


def post_import(panel_url: str, admin_password: str, payload: dict, timeout: float = 180):
    import httpx

    auth = base64.b64encode(f"admin:{admin_password}".encode()).decode()
    url = panel_url.rstrip("/") + "/api/account/import-cookie"
    response = httpx.post(
        url,
        json=payload,
        headers={"Authorization": f"Basic {auth}"},
        timeout=timeout,
    )
    try:
        body = response.json()
    except Exception:
        body = None
    return response.status_code, body


def main(argv=None, env=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(
        description="Import a Xiaomi/MiMo account through the admin panel import endpoint.",
    )
    parser.add_argument("target", help="account email or path to its state JSON")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    parser.add_argument("--panel-url", default=DEFAULT_PANEL_URL)
    parser.add_argument("--config", default=None, help="config.json path (default: repo root)")
    parser.add_argument("--no-import", action="store_true", help="print the masked payload and post nothing")
    args = parser.parse_args(argv)

    try:
        state = load_state(args.target, args.state_dir)
    except (FileNotFoundError, ValueError, OSError) as error:
        print(f"import-signup: {error}", file=sys.stderr)
        return 2

    payload = payload_of(state)
    if args.no_import:
        print(json.dumps(masked_payload(payload), indent=2))
        print(
            f"import-signup: dry run for {state.get('email')} "
            f"({state.get('status')}); nothing was posted",
            file=sys.stderr,
        )
        return 0

    try:
        admin_password = read_admin_password(args.config, env)
    except (FileNotFoundError, RuntimeError, OSError) as error:
        print(f"import-signup: {error}", file=sys.stderr)
        return 2
    if not admin_password:
        print(
            "import-signup: no admin password (set MIMO_ADMIN_PASSWORD or pass --config)",
            file=sys.stderr,
        )
        return 2

    try:
        status, body = post_import(args.panel_url, admin_password, payload)
    except Exception as error:
        print(f"import-signup: panel unreachable at {args.panel_url}: {error}", file=sys.stderr)
        return 6

    if status >= 400:
        detail = body.get("error") if isinstance(body, dict) else body
        print(f"import-signup: panel HTTP {status}: {detail}", file=sys.stderr)
        return 6
    if not isinstance(body, dict):
        print("import-signup: malformed panel response (expected a JSON object)", file=sys.stderr)
        return 6
    if not body.get("ok"):
        print(f"import-signup: rejected: {body.get('error') or body}", file=sys.stderr)
        return 5

    print(f"imported user_id={body.get('user_id')} response={str(body.get('response') or '')[:80]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
