"""Paridad OpenAI: /v1/chat/completions ejecuta conversation continuity igual que
/v1/messages — cuenta dueña por sesión, reenvío de lo no guardado, warmups registrados,
cuenta muerta → conversación nueva con historial completo.
Ejecutar: python tests/test_openai_session_continuation.py"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.routes as rt  # noqa: E402
import app.session_store as ss  # noqa: E402
from app.config import MimoAccount  # noqa: E402

CALLS = []  # (query, conversation_id)

NATIVE = [{"id": "n1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]

TOOLS = [{"type": "function", "function": {
    "name": "Bash", "description": "run",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}}}]


class ScriptedClient:
    """MiMo falso: SCRIPT[i]=True → el turno se corta en tool nativo; False → stream completo (guardado).

    Los warmups (query con el sufijo de chunk) leen WARMUP_SCRIPT aparte.
    """
    SCRIPT = []
    WARMUP_SCRIPT = []

    def __init__(self, account):
        pass

    async def stream_api(self, query, thinking, model, multi_medias=None, conversation_id=None, reasoning_effort=None):
        CALLS.append((query, conversation_id))
        if "内容未完" in query:  # warmup
            native = ScriptedClient.WARMUP_SCRIPT.pop(0) if ScriptedClient.WARMUP_SCRIPT else False
        else:
            native = ScriptedClient.SCRIPT.pop(0) if ScriptedClient.SCRIPT else False
        yield {"type": "tool_calls", "calls": NATIVE} if native else {"type": "text", "content": "listo"}

    async def call_api(self, query, thinking=False, model=None, multi_medias=None, attachments=None,
                       conversation_id=None, reasoning_effort=None):
        CALLS.append((query, conversation_id))
        return "ok", "", {}, []


def _app():
    api = FastAPI()
    api.include_router(rt.router)
    return api


def _turns(system="S" * 3000):
    use = lambda i: {"role": "assistant", "content": None, "tool_calls": [
        {"id": i, "type": "function", "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]}
    res = lambda i, out: {"role": "tool", "tool_call_id": i, "content": out}
    t = [[{"role": "system", "content": system}, {"role": "user", "content": "TAREA configura el repo"}]]
    t.append(t[-1] + [use("c1"), res("c1", "RES1")])
    t.append(t[-1] + [use("c2"), res("c2", "RES2")])
    t.append(t[-1] + [{"role": "assistant", "content": "listo"}, {"role": "user", "content": "PREGUNTA2"}])
    t.append(t[-1] + [use("c3"), res("c3", "RES3")])
    return t


def _post_turns(script, turns, session="cc-1", accounts=("a",)):
    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    rt.MimoClient = ScriptedClient
    ScriptedClient.SCRIPT = list(script)
    ScriptedClient.WARMUP_SCRIPT = []
    rt.validate_api_key = lambda auth: True
    vars(rt.config_manager).pop("get_next_account", None)
    rt.config_manager.account_idx = 0  # round-robin arranca en la primera cuenta
    rt.config_manager.config.mimo_accounts = [
        MimoAccount(service_token="x", user_id=u, xiaomichatbot_ph="x", is_valid=True)
        for u in accounts
    ]
    http = TestClient(_app())
    sent = []
    for msgs in turns:
        n = len(CALLS)
        r = http.post(
            "/v1/chat/completions",
            headers={"x-claude-code-session-id": session} if session else {},
            json={"model": "mimo-v2.5-pro", "stream": True, "max_tokens": 10,
                  "tools": TOOLS, "messages": msgs},
        )
        assert r.status_code == 200, r.text
        sent.append(CALLS[n:])
    return sent


def test_second_turn_reuses_the_owning_conversation():
    """Segundo turno en la misma conversación MiMo; el system ya guardado no se reenvía."""
    CALLS.clear()
    sent = _post_turns([False, False], _turns()[:2])
    convs = {c for turn in sent for _, c in turn}
    assert len(convs) == 1, f"turnos repartidos en {len(convs)} conversaciones: {convs}"
    q2 = sent[1][-1][0]
    assert "S" * 100 not in q2, "system ya guardado: no se reenvía en continuación"


def test_cut_turns_are_resent_until_mimo_saves_one():
    """MiMo no guarda un turno cortado en tool nativo: el siguiente debe reenviar la tarea;
    solo cuando un turno se guarda pasa a mandar solo lo nuevo."""
    CALLS.clear()
    #        turno: 1 cortado, 2 guardado, 3 guardado
    sent = _post_turns([True, False, False], _turns()[:3])
    assert len({c for turn in sent for _, c in turn}) == 1, "debe seguir en la misma conversación"
    q2 = sent[1][-1][0]
    q3 = sent[2][-1][0]
    assert "TAREA" in q2, "turno 1 cortado → el 2 reenvía todo"
    assert "RES1" in q2, "turno 1 cortado → el 2 reenvía el tool result"
    assert "TAREA" not in q3, "turno 2 guardado → el 3 manda solo lo nuevo"
    assert "RES2" in q3, "turno 3 debe llevar el tool result nuevo"


def test_warmup_chunks_are_recorded():
    """Los warmups (system enorme) se guardan aunque el turno final se corte: el turno 2
    no reenvía system ni repite warmups, pero sí reenvía lo que quedó cortado."""
    CALLS.clear()
    big = "S" * 120000
    t = _turns(system=big)[:2]
    sent = _post_turns([True, False], t)
    turn1 = sent[0]
    assert len(turn1) > 1, "el turno 1 debía llevar warmups"
    assert any("内容未完" in q for q, _ in turn1), "chunks previos con sufijo de continuación"
    assert len(sent[1]) == 1, "sin warmups en el turno 2"
    q2 = sent[1][0][0]
    assert "S" * 100 not in q2, "system ya guardado en los warmups: no se reenvía"
    assert "TAREA" in q2, "el turno final se cortó → se reenvía desde el mark de warmups"
    assert sent[1][0][1] == turn1[0][1], "misma conversación tras los warmups"


def test_dead_account_moves_the_conversation_on():
    """Cuenta dueña marcada inválida (401/461): la conversación pasa a otra cuenta con
    historial completo, sin quedar atada a la muerta."""
    CALLS.clear()
    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    rt.MimoClient = ScriptedClient
    ScriptedClient.SCRIPT = [False, False]
    ScriptedClient.WARMUP_SCRIPT = []
    rt.validate_api_key = lambda auth: True
    vars(rt.config_manager).pop("get_next_account", None)
    accs = [MimoAccount(service_token="x", user_id=u, xiaomichatbot_ph="x", is_valid=True)
            for u in ("a", "b")]
    rt.config_manager.config.mimo_accounts = accs
    rt.config_manager.account_idx = 0  # sin esto el paridad de turnos depende de tests previos
    http = TestClient(_app())
    t = _turns()[:2]

    r = http.post("/v1/chat/completions",
                  headers={"x-claude-code-session-id": "cc-1"},
                  json={"model": "mimo-v2.5-pro", "stream": True, "max_tokens": 10,
                        "tools": TOOLS, "messages": t[0]})
    assert r.status_code == 200, r.text
    conv1 = CALLS[-1][1]
    owner = next(a for a in rt.config_manager.config.mimo_accounts if a.user_id == "a")
    assert owner.is_valid, "la cuenta a debe servir el turno 1 (round-robin desde 0)"

    owner.is_valid = False  # la cuenta dueña muere

    r = http.post("/v1/chat/completions",
                  headers={"x-claude-code-session-id": "cc-1"},
                  json={"model": "mimo-v2.5-pro", "stream": True, "max_tokens": 10,
                        "tools": TOOLS, "messages": t[1]})
    assert r.status_code == 200, r.text
    conv2, q2 = CALLS[-1][1], CALLS[-1][0]
    assert conv2 != conv1, "la conversación debe moverse de la cuenta muerta"
    assert "TAREA" in q2, "cuenta nueva → historial completo"


if __name__ == "__main__":
    for fn in (test_second_turn_reuses_the_owning_conversation,
               test_cut_turns_are_resent_until_mimo_saves_one,
               test_warmup_chunks_are_recorded,
               test_dead_account_moves_the_conversation_on):
        CALLS.clear()
        try:
            fn()
            print("PASS", fn.__name__)
        except AssertionError as e:
            print("FAIL", fn.__name__, e)
