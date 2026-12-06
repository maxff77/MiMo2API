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


NATIVE = [{"id": "n1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]


class ScriptedClient:
    """MiMo falso: cada turno responde lo que diga SCRIPT (llamada nativa → stream_chat corta, como el real)."""
    SCRIPT = []

    def __init__(self, account):
        pass

    WARMUP_SCRIPT = []  # True = el modelo llama una herramienta en el warmup

    async def stream_api(self, query, thinking, model, multi_medias=None, conversation_id=None, reasoning_effort=None):
        CALLS.append((query, conversation_id))
        if "内容未完" in query:  # warmup
            native = ScriptedClient.WARMUP_SCRIPT.pop(0) if ScriptedClient.WARMUP_SCRIPT else False
        else:
            native = ScriptedClient.SCRIPT.pop(0)
        yield {"type": "tool_calls", "calls": NATIVE} if native else {"type": "text", "content": "listo"}

    async def call_api(self, query, thinking=False, model=None, multi_medias=None, attachments=None, conversation_id=None, reasoning_effort=None):
        CALLS.append((query, conversation_id))
        return "ok", "", {}, []


def _post_turns(system, script, turns, session="cc-1", accounts=("a",), model="mimo-v2.5-pro"):
    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    ar.MimoClient = ScriptedClient
    ScriptedClient.SCRIPT = list(script)
    ar.validate_api_key = lambda auth: True
    vars(ar.config_manager).pop("get_next_account", None)
    ar.config_manager.config.mimo_accounts = [MimoAccount(service_token="x", user_id=u, xiaomichatbot_ph="x", is_valid=True)
                                              for u in accounts]
    api = FastAPI()
    api.include_router(ar.router)
    http = TestClient(api)
    tools = [{"name": "Bash", "description": "run", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]
    sent = []
    for msgs in turns:
        n = len(CALLS)
        r = http.post("/v1/messages", headers={"x-claude-code-session-id": session} if session else {},
                      json={"model": model, "stream": True, "max_tokens": 10,
                            "system": system, "tools": tools, "messages": msgs})
        assert r.status_code == 200, r.text
        sent.append(CALLS[n:])
    return sent


def _claude_code_turns():
    use = lambda i: {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": "Bash", "input": {"command": "ls"}}]}
    res = lambda i, out: {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": out}]}
    t = [[{"role": "user", "content": "TAREA configura el repo"}]]
    t.append(t[-1] + [use("c1"), res("c1", "RES1")])
    t.append(t[-1] + [use("c2"), res("c2", "RES2")])
    t.append(t[-1] + [{"role": "assistant", "content": "listo"}, {"role": "user", "content": "PREGUNTA2"}])
    t.append(t[-1] + [use("c3"), res("c3", "RES3")])
    return t


def test_cut_turns_are_resent_until_mimo_saves_one():
    """MiMo no guarda un turno cuyo stream se corta en la llamada nativa (ni la pregunta ni la llamada): el modelo
    empezaba el turno siguiente sin la tarea ("unclear what the original task was", Claude Code real)."""
    CALLS.clear()
    #        turno: 1 cortado, 2 cortado, 3 guardado, 4 cortado, 5 guardado
    sent = _post_turns("S" * 3000, [True, True, False, True, False], _claude_code_turns())
    q = [s[-1][0] for s in sent]
    assert len({c for s in sent for _, c in s}) == 1, "debe seguir en la misma conversación"
    assert "TAREA" in q[1] and "S" * 100 in q[1] and "RES1" in q[1], "turno 1 cortado → el 2 reenvía todo"
    assert "TAREA" in q[2] and "RES2" in q[2], "turno 2 cortado → el 3 reenvía todo"
    assert "TAREA" not in q[3] and "PREGUNTA2" in q[3], "turno 3 guardado → el 4 manda solo lo nuevo"
    assert "PREGUNTA2" in q[4] and "RES3" in q[4] and "TAREA" not in q[4], "turno 4 cortado → el 5 lo reenvía"


def test_cut_after_warmups_continues_the_same_conversation():
    """MiMo guarda los warmups (system+tools) aunque el último trozo se corte. Abandonar esa conversación hacía
    que cada turno abriera otra y repitiera warmups: 2-3 generaciones por turno (réplica de sesión real)."""
    CALLS.clear()
    sent = _post_turns("S" * 120000, [True, True, False], _claude_code_turns()[:3])
    assert len(sent[0]) > 1, "el turno 1 debía llevar warmups"
    assert {c for s in sent for _, c in s} == {sent[0][0][1]}, "todo en la misma conversación"
    for turn in sent[1:]:
        assert len(turn) == 1, "sin warmups después del turno 1"
        assert "S" * 100 not in turn[0][0], "system ya guardado en MiMo: no se reenvía"
        assert "TAREA" in turn[0][0], "el último trozo del turno 1 se cortó: se reenvía"


def test_warmup_where_the_model_calls_a_tool_is_cut_and_repeated():
    """Leer un warmup hasta el final cuando el modelo se pone a llamar herramientas costó 93 s (sesión real):
    se corta al primer toolCall y se repite; sigue contando como guardado y el turno 2 no reenvía el system."""
    CALLS.clear()
    ScriptedClient.WARMUP_SCRIPT = [True, False]
    try:
        sent = _post_turns("S" * 120000, [True, False], _claude_code_turns()[:2])
    finally:
        ScriptedClient.WARMUP_SCRIPT = []
    warm = [q for q, _ in sent[0] if "内容未完" in q]
    assert warm[0] == warm[1] and len(warm) == len(set(warm)) + 1, "solo el warmup cortado se repite, igual"
    assert len(sent[1]) == 1 and "S" * 100 not in sent[1][0][0], "y cuenta como guardado"


def test_resend_over_the_query_limit_is_saved_by_warmups():
    """Lo pendiente crece mientras los turnos se cortan; pasado el límite de MiMo (102K) va en warmups, que MiMo
    guarda, y el turno siguiente vuelve a ser pequeño."""
    import os
    os.environ["MIMO_MAX_QUERY_CHARS"] = "5000"
    try:
        CALLS.clear()
        use = lambda i: {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": "Bash", "input": {"command": "ls"}}]}
        res = lambda i: {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": f"R{i}" + "x" * 1500}]}
        t = [[{"role": "user", "content": "TAREA"}]]
        for i in range(1, 6):
            t.append(t[-1] + [use(f"c{i}"), res(f"c{i}")])
        sent = _post_turns("S" * 100, [True] * 6, t)
        assert any(len(s) > 1 for s in sent[1:]), "algún turno debía pasar del límite y llevar warmups"
        assert all(len(q) <= 5000 for s in sent for q, _ in s), "ninguna query pasa del límite"
        k = max(i for i, s in enumerate(sent) if i and len(s) > 1)  # último turno con warmups
        assert k + 1 < len(sent) and len(sent[k + 1]) == 1 and "TAREA" not in sent[k + 1][0][0], \
            "tras los warmups lo guardado no se reenvía"
    finally:
        del os.environ["MIMO_MAX_QUERY_CHARS"]


def test_sessions_with_the_same_first_message_do_not_mix():
    """El 1º mensaje de toda sesión de Claude Code empieza igual (CLAUDE.md) y la huella mira 200 caracteres:
    el turno 2 de una sesión nueva se metió en la conversación de otra sesión de ayer."""
    CALLS.clear()
    turns = _claude_code_turns()[:2]
    _post_turns("S" * 3000, [True, True], turns, session="ayer")
    ss_file = ss.SESSION_FILE
    n = len(CALLS)
    ar.MimoClient = ScriptedClient
    ScriptedClient.SCRIPT = [True, True]
    http = TestClient(_app())
    for msgs in (turns[0], turns[1]):
        http.post("/v1/messages", headers={"x-claude-code-session-id": "hoy"},
                  json={"model": "mimo-v2.5-pro", "stream": True, "max_tokens": 10, "system": "S" * 3000, "messages": msgs})
    assert ss.SESSION_FILE == ss_file
    ayer = {c for _, c in CALLS[:n]}
    hoy = {c for _, c in CALLS[n:]}
    assert not ayer & hoy, (ayer, hoy)


def test_banned_account_is_dropped_and_the_turn_moves_on():
    """461 "永久封禁" = cuenta bloqueada. Solo el 401 la sacaba del pool → la conversación siguió atada a ella y
    Claude Code reintentó 110 veces en 9 h (sesión real)."""
    import asyncio
    from app.mimo_client import MimoClient, MimoApiError
    acct = MimoAccount(service_token="x", user_id="b", xiaomichatbot_ph="x", is_valid=True)

    class Resp:
        status_code = 461
        async def aread(self):
            return "永久封禁".encode()

    class Ctx:
        async def __aenter__(self):
            return Resp()
        async def __aexit__(self, *a):
            return False

    class H:
        def __init__(self, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def stream(self, *a, **k):
            return Ctx()

    import app.mimo_client as mc
    real = mc.httpx.AsyncClient
    mc.httpx.AsyncClient = H
    try:
        async def run():
            async for _ in MimoClient(acct).stream_api("q", False, "m"):
                pass
        try:
            asyncio.run(run())
        except MimoApiError as e:
            assert e.status_code == 461
    finally:
        mc.httpx.AsyncClient = real
    assert acct.is_valid is False, "cuenta bloqueada debe salir del pool"


def test_agent_summary_fork_does_not_take_over_the_conversation():
    """Claude Code pregunta cada tanto "Describe your most recent action in 3-5 words" a un subagente en segundo plano
    con sus mismos mensajes + ese prompt (querySource agent_summary). Se metía en la conversación del subagente y le
    cambiaba la huella: el siguiente turno real abría otra conversación con todo reenviado (5 en 12 turnos, real)."""
    CALLS.clear()
    t = _claude_code_turns()[:3]
    fork = t[1] + [{"role": "user", "content": "Describe your most recent action in 3-5 words"}]
    #               turno 1 cortado, turno 2 cortado, fork responde texto, turno 3 cortado
    sent = _post_turns("S" * 3000, [True, True, False, True], [t[0], t[1], fork, t[2]])
    conv = [s[-1][1] for s in sent]
    assert conv[0] == conv[1] == conv[3], "el subagente debe seguir en su conversación"
    assert conv[2] != conv[0], "el fork va aparte"
    assert "3-5 words" not in sent[3][-1][0] and "TAREA" in sent[3][-1][0] and "RES2" in sent[3][-1][0]


def test_prompt_sent_as_block_then_as_text_stays_in_the_conversation():
    """Claude Code manda el último mensaje como bloque con cache_control y, en el request siguiente, como texto plano
    (capturado de Claude Code 2.1.337). La huella compara str(content): tras cada "continuja" o "si, hazlo" respondido
    con una herramienta, el turno siguiente abría otra conversación y lo reenviaba todo (3-4 min por turno, real)."""
    CALLS.clear()
    t = _claude_code_turns()
    as_block = t[3][:-1] + [{"role": "user", "content": [
        {"type": "text", "text": "PREGUNTA2", "cache_control": {"type": "ephemeral"}}]}]
    #          turno guardado, PREGUNTA2 (bloque) cortado, turno siguiente (PREGUNTA2 ya como texto plano)
    sent = _post_turns("S" * 3000, [False, True, True], [t[2], as_block, t[4]])
    assert len({c for s in sent for _, c in s}) == 1, "debe seguir en la misma conversación"
    assert "TAREA" not in sent[2][-1][0] and "PREGUNTA2" in sent[2][-1][0], "solo lo que MiMo no guardó"


def test_away_summary_fork_does_not_take_over_the_conversation():
    """Al volver de una pausa Claude Code pide un resumen (querySource away_summary) con la conversación + la respuesta
    del modelo + este prompt. Entraba como un turno más, cambiaba la huella y el siguiente mensaje real abría otra
    conversación con todo reenviado (281 s, sesión real 07:41)."""
    CALLS.clear()
    t = _claude_code_turns()
    away = t[2] + [{"role": "assistant", "content": "listo"}, {"role": "user", "content":
                   "The user stepped away and is coming back. Recap in under 40 words, 1-2 plain sentences, no markdown."}]
    #          turno guardado, resumen (texto), mensaje real cortado, turno siguiente cortado
    sent = _post_turns("S" * 3000, [False, False, True, True], [t[2], away, t[3], t[4]])
    conv = [s[-1][1] for s in sent]
    assert conv[0] == conv[2] == conv[3], "la conversación sigue"
    assert conv[1] != conv[0], "el resumen va aparte"
    assert "stepped away" not in sent[2][-1][0] and "PREGUNTA2" in sent[2][-1][0]


def test_reprompt_after_interrupt_continues_the_conversation():
    """Esc y reescribir: Claude Code cambia el último mensaje (el interrumpido no se guardó en MiMo). La huella del
    request anterior ya no es prefijo del nuevo → conversación nueva con todo reenviado: 4 trozos previos, 352 s y
    falló (sesión real, 15:51)."""
    CALLS.clear()
    t = _claude_code_turns()
    again = t[2] + [{"role": "assistant", "content": "listo"}, {"role": "user", "content": "PREGUNTA2 REESCRITA"}]
    #          turno guardado, PREGUNTA2 interrumpida (no guardada), reescrita
    sent = _post_turns("S" * 3000, [False, True, True], [t[2], t[3], again])
    assert len({c for s in sent for _, c in s}) == 1, "debe seguir en la misma conversación"
    q = sent[2][-1][0]
    assert "TAREA" not in q and "S" * 100 not in q and "PREGUNTA2 REESCRITA" in q, q[:300]


def test_rewind_over_a_saved_turn_opens_a_new_conversation():
    """Si MiMo sí guardó el turno que el cliente descartó, seguir en esa conversación le mostraría al modelo un turno
    que ya no existe: ahí sí toca conversación nueva."""
    CALLS.clear()
    t = _claude_code_turns()
    rewind = t[2] + [{"role": "assistant", "content": "listo"}, {"role": "user", "content": "OTRA COSA"}]
    #          turno guardado, PREGUNTA2 respondida con texto (guardada), el cliente la descarta
    sent = _post_turns("S" * 3000, [False, False, True], [t[2], t[3], rewind])
    assert sent[2][-1][1] != sent[1][-1][1] and "TAREA" in sent[2][-1][0]


def test_mimo_rate_limit_is_a_429_not_a_dropped_stream():
    """"请求量超限" llega como evento error dentro del stream: el proxy ya había mandado 200 y cortaba la conexión →
    Claude Code reintentaba cada ~37 s durante 30 min sin decir por qué (sesión real, 19:01)."""
    from app.mimo_client import MimoApiError, _event_error
    assert _event_error({"type": "text", "content": "抱歉，目前请求量超限，请稍后重试！"}).status_code == 429

    class Limited:
        def __init__(self, account):
            pass

        async def stream_api(self, query, thinking, model, multi_medias=None, conversation_id=None, reasoning_effort=None):
            raise _event_error({"type": "text", "content": "抱歉，目前请求量超限，请稍后重试！"})
            yield

    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    ar.MimoClient = Limited
    ar.validate_api_key = lambda auth: True
    vars(ar.config_manager).pop("get_next_account", None)
    ar.config_manager.config.mimo_accounts = [MimoAccount(service_token="x", user_id="a", xiaomichatbot_ph="x", is_valid=True)]
    r = TestClient(_app()).post("/v1/messages", json={"model": "mimo-v2.5-pro", "stream": True, "max_tokens": 10,
                                                      "messages": [{"role": "user", "content": "hola"}]})
    assert r.status_code == 429 and r.headers.get("retry-after"), (r.status_code, r.text[:200])
    assert r.json()["error"]["type"] == "rate_limit_error" and "请求量超限" in r.text


def test_ultra_queries_fit_its_50k_limit():
    """El gateway ultra (fastchat) contesta "query is too long" pasado 50000 caracteres (medido 6 dic: 50000 pasa,
    50001 no) y el proxy partía a 102K para todos los modelos: con Claude Code (system + tools ~147K) el ultra
    fallaba en cada intento."""
    t = _claude_code_turns()
    t.append(t[-1] + [{"role": "assistant", "content": [{"type": "tool_use", "id": "c9", "name": "Bash", "input": {"command": "ls"}}]},
                      {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c9", "content": "R" * 60000}]}])
    sent = _post_turns("S" * 130000, [True, True, False, True, True, True], t, model="mimo-v2.6-pro-ultraspeed-studio")
    sizes = [len(q) for s in sent for q, _ in s]
    assert max(sizes) <= 50000, sizes


def test_last_chunk_with_restated_rules_stays_under_the_limit():
    """El último chunk lleva MIMOML_RULES delante (890 caracteres) y se añadían después de llenar el chunk: si el
    resto del historial casi lo llenaba, la query pasaba del límite y MiMo la rechazaba."""
    import os
    from app.tool_call import MIMOML_RULES
    os.environ["MIMO_MAX_QUERY_CHARS"] = "20000"
    try:
        for fill in range(15000, 20001, 250):
            t = [[{"role": "user", "content": "TAREA"}, {"role": "assistant", "content": "a"}, {"role": "user", "content": "B" * fill}]]
            sizes = [len(q) for s in _post_turns("S" * 30000, [False], t) for q, _ in s]
            assert max(sizes) <= 20000, (fill, sizes)
            assert MIMOML_RULES in CALLS[-1][0]
    finally:
        del os.environ["MIMO_MAX_QUERY_CHARS"]


def test_daily_quota_moves_the_conversation_to_an_account_with_quota():
    """429 code 4004 "今日 Token 额度已达上限" = cupo diario de ESA cuenta para ESE modelo (6 dic: la …5550 sin cupo de
    ultra, flash sí; otras 6 cuentas con cupo). La conversación seguía atada a la cuenta dueña y Claude Code reintentaba
    300 veces contra el mismo 429 hasta las 0:00 UTC+8 (sesión real). MimoClient real, HTTP falso."""
    import json as _j
    import app.mimo_client as mc
    ULTRA, BODY = "mimo-v2.6-pro-ultraspeed-studio", '{"code":4004,"msg":"今日 Token 额度已达上限，次日 0 点（UTC+8）恢复","data":null}'
    seen = []

    class Resp:
        def __init__(self, status):
            self.status_code = status
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def aread(self):
            return BODY.encode()
        async def aiter_lines(self):
            yield "event: message"
            yield "data: " + _j.dumps({"type": "text", "content": "<think>\x00x</think>\x00listo"})

    class HTTP:
        def __init__(self, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def stream(self, method, url, **k):
            uid = k["cookies"]["userId"]
            seen.append((uid, k["json"]["query"]))
            return Resp(429 if uid == "a" and sum(u == "a" for u, _ in seen) > 1 else 200)

    ss.SESSION_FILE = Path(tempfile.mkdtemp()) / "sessions.json"
    ar.MimoClient, real_http = mc.MimoClient, mc.httpx.AsyncClient
    mc.httpx.AsyncClient = HTTP
    mc.QUOTA_OUT.clear() if hasattr(mc, "QUOTA_OUT") else None
    ar.validate_api_key = lambda auth: True
    vars(ar.config_manager).pop("get_next_account", None)
    ar.config_manager.config.mimo_accounts = [MimoAccount(service_token="x", user_id=u, xiaomichatbot_ph="x", is_valid=True)
                                              for u in ("a", "b")]
    ar.config_manager.account_idx = 0
    http = TestClient(_app())
    tools = [{"name": "Bash", "description": "run", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]
    m1 = [{"role": "user", "content": "TAREA"}]
    m2 = m1 + [{"role": "assistant", "content": "listo"}, {"role": "user", "content": "SIGUE"}]
    post = lambda m: http.post("/v1/messages", headers={"x-claude-code-session-id": "cc-q"},
                               json={"model": ULTRA, "stream": True, "max_tokens": 10, "system": "S", "tools": tools, "messages": m})
    try:
        assert post(m1).status_code == 200
        r = post(m2)
        assert r.status_code == 429 and r.headers.get("retry-after") == "1", (r.status_code, r.headers.get("retry-after"))
        r = post(m2)  # el reintento de Claude Code
        assert r.status_code == 200, r.text[:200]
        assert seen[-1][0] == "b" and "TAREA" in seen[-1][1], seen[-1]
        assert not mc.quota_out(ar.config_manager.config.mimo_accounts[0], "mimo-v2.6-flash"), "flash en la misma cuenta sigue"
    finally:
        mc.httpx.AsyncClient = real_http


def _app():
    api = FastAPI()
    api.include_router(ar.router)
    return api


if __name__ == "__main__":
    for fn in (test_second_claude_code_turn_continues_same_conversation, test_same_first_message_continues_newest_session_not_oldest,
               test_turns_stay_on_the_account_that_owns_the_conversation, test_cut_turns_are_resent_until_mimo_saves_one,
               test_cut_after_warmups_continues_the_same_conversation, test_warmup_where_the_model_calls_a_tool_is_cut_and_repeated,
               test_resend_over_the_query_limit_is_saved_by_warmups,
               test_sessions_with_the_same_first_message_do_not_mix, test_banned_account_is_dropped_and_the_turn_moves_on,
               test_agent_summary_fork_does_not_take_over_the_conversation,
               test_prompt_sent_as_block_then_as_text_stays_in_the_conversation,
               test_away_summary_fork_does_not_take_over_the_conversation,
               test_reprompt_after_interrupt_continues_the_conversation,
               test_rewind_over_a_saved_turn_opens_a_new_conversation,
               test_mimo_rate_limit_is_a_429_not_a_dropped_stream,
               test_ultra_queries_fit_its_50k_limit, test_last_chunk_with_restated_rules_stays_under_the_limit,
               test_daily_quota_moves_the_conversation_to_an_account_with_quota):
        CALLS.clear()
        try:
            fn()
            print("PASS", fn.__name__)
        except AssertionError as e:
            print("FAIL", fn.__name__, e)
