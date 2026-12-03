"""Regresión: /v1/messages nunca guardaba la huella del mensaje → cada turno de Claude Code
abría conversación nueva (reenvío de ~600KB + warmups ~160s, sin continuación).
Ejecutar: python tests/test_anthropic_session_continuation.py"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.anthropic_routes as ar  # noqa: E402
import app.session_store as ss  # noqa: E402
from app.config import MimoAccount  # noqa: E402

CALLS = []  # (query, conversation_id)


class FakeClient:
    def __init__(self, account):
        pass

    async def stream_api(self, query, thinking, model, multi_medias=None, conversation_id=None, reasoning_effort=None):
        CALLS.append((query, conversation_id))
        yield {"type": "text", "content": "ok"}


def test_second_claude_code_turn_continues_same_conversation():
    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    ar.MimoClient = FakeClient
    ar.validate_api_key = lambda auth: True
    ar.config_manager.get_next_account = lambda: MimoAccount(service_token="x", user_id="u1", xiaomichatbot_ph="x")
    api = FastAPI()
    api.include_router(ar.router)
    http = TestClient(api)
    tools = [{"name": "Bash", "description": "run", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]
    m1 = [{"role": "user", "content": "corre ls"}]
    m2 = m1 + [{"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "ls"}}]},
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "app"}]}]
    for msgs in (m1, m2):
        r = http.post("/v1/messages", json={"model": "mimo-v2.5-pro", "stream": True, "max_tokens": 10,
                                            "system": "S" * 3000, "tools": tools, "messages": msgs})
        assert r.status_code == 200, r.text
    (q1, c1), (q2, c2) = CALLS
    assert c1 == c2, "turno 2 abrió conversación nueva"
    assert "S" * 100 not in q2 and "corre ls" not in q2, q2[:300]


def test_same_first_message_continues_newest_session_not_oldest():
    """Repetir el mismo /comando deja varias sesiones con la misma huella; el turno 2 caía en la más vieja
    (conversación ajena llena de intentos fallidos)."""
    from types import SimpleNamespace as M
    import time as _t
    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    u1 = [M(role="user", content="/setup")]
    old, _ = ss.get_or_create_session("u", u1, "m")
    ss.update_fingerprint("u", old, u1)
    _t.sleep(0.01)
    new, _ = ss.get_or_create_session("u", u1, "m")
    ss.update_fingerprint("u", new, u1)
    turn2 = u1 + [M(role="assistant", content="call"), M(role="user", content="result")]
    got, is_new = ss.get_or_create_session("u", turn2, "m")
    assert (got, is_new) == (new, False), (got, new, old)


def test_turns_stay_on_the_account_that_owns_the_conversation():
    """Con 2 cuentas el round-robin mandaba turnos alternos a 2 conversaciones MiMo distintas; cada una
    solo recibía deltas → la respuesta del usuario llegaba a una y el siguiente tool_result a la otra
    ("Pendiente tu respuesta" en bucle, sesión real de Claude Code)."""
    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    ar.MimoClient = FakeClient
    ar.validate_api_key = lambda auth: True
    vars(ar.config_manager).pop("get_next_account", None)  # el primer test lo reemplaza por una lambda
    ar.config_manager.config.mimo_accounts = [MimoAccount(service_token="x", user_id=u, xiaomichatbot_ph="x") for u in ("a", "b")]
    api = FastAPI()
    api.include_router(ar.router)
    http = TestClient(api)
    tools = [{"name": "Bash", "description": "run", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]
    use = lambda i: {"role": "assistant", "content": [{"type": "tool_use", "id": f"c{i}", "name": "Bash", "input": {"command": "ls"}}]}
    res = lambda i: {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"c{i}", "content": "app"}]}
    m = [{"role": "user", "content": "configura el repo"}]
    turns = [m, m + [use(1), res(1)]]
    turns.append(turns[-1] + [{"role": "assistant", "content": "¿GitHub o local?"}, {"role": "user", "content": "github"}])
    turns.append(turns[-1] + [use(2), res(2)])
    for msgs in turns:
        r = http.post("/v1/messages", json={"model": "mimo-v2.5-pro", "stream": True, "max_tokens": 10,
                                            "tools": tools, "messages": msgs})
        assert r.status_code == 200, r.text
    convs = [c for _, c in CALLS]
    assert len(set(convs)) == 1, f"turnos repartidos en {len(set(convs))} conversaciones: {convs}"


if __name__ == "__main__":
    for fn in (test_second_claude_code_turn_continues_same_conversation, test_same_first_message_continues_newest_session_not_oldest,
               test_turns_stay_on_the_account_that_owns_the_conversation):
        CALLS.clear()
        try:
            fn()
            print("PASS", fn.__name__)
        except AssertionError as e:
            print("FAIL", fn.__name__, e)
