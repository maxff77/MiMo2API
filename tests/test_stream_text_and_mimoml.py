"""Regresión (Claude Code vía /v1/messages):
1) Limpieza por chunk comía espacios de borde y nombres de tools en el texto:
   "ninguna herramienta ... `Bash`" → "ningunaherramienta ... ``".
2) MiMoML con <invoke> repetido sin cerrar → `command` salía como lista → InputValidationError en Claude Code.
Ejecutar: python tests/test_stream_text_and_mimoml.py"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.anthropic_routes import _anthropic_stream_think_wrapper  # noqa: E402
from app.routes import _clean_response_text  # noqa: E402
from app.tool_call import extract_tool_call  # noqa: E402

CC_TOOLS = ["Bash", "Read", "Edit", "Write", "Skill"]
EXPECTED = "No pude ejecutar ninguna herramienta: todos los llamados a `Bash` fallaron.\n\nRead the file."
CHUNKS = ["No pude ejecutar", " ninguna", " herramienta: todos", " los llamados a `", "Bash",
          "` fallaron.\n\n", "Read", " the file."]


def _anthropic_stream(chunks, tools):
    async def gen():
        for c in chunks:
            yield {"content": c}
    return _collect(gen(), tools)


def _collect(gen, tools):
    async def run():
        text, uses = "", []
        async for sse in _anthropic_stream_think_wrapper(gen, "m", "id", tool_names=tools):
            for line in sse.splitlines():
                if not line.startswith("data: "):
                    continue
                d = json.loads(line[6:])
                if d.get("type") == "content_block_delta" and d["delta"].get("type") == "text_delta":
                    text += d["delta"]["text"]
                if d.get("type") == "content_block_start" and d["content_block"]["type"] == "tool_use":
                    uses.append(dict(d["content_block"], json=""))
                if d.get("type") == "content_block_delta" and d["delta"].get("type") == "input_json_delta":
                    uses[-1]["json"] += d["delta"]["partial_json"]
        # Como Claude Code: el input sale SOLO de input_json_delta; el "input" del content_block_start se ignora.
        return text, [dict(u, input=json.loads(u["json"]) if u["json"] else {}) for u in uses]

    return asyncio.run(run())


def test_anthropic_stream_keeps_spaces_and_tool_words():
    text, _ = _anthropic_stream(CHUNKS, CC_TOOLS)
    assert text == EXPECTED, repr(text)


def test_openai_stream_chunk_cleaner_keeps_spaces_and_tool_words():
    assert "".join(_clean_response_text(c) for c in CHUNKS) == EXPECTED


# Salida real de mimo-v2.5-pro (capturada): primer invoke sin cerrar + el mismo invoke repetido.
DUP = """<|MiMoML|tool_calls>
    <|MiMoML|invoke name="Bash">
    <|MiMoML|parameter name="command"><![CDATA[git remote -v && ls]]></|MiMoML|parameter>
  <|MiMoML|invoke name="Bash">
    <|MiMoML|parameter name="command"><![CDATA[git remote -v && ls]]></|MiMoML|parameter>
  </|MiMoML|invoke>
</|MiMoML|tool_calls>"""


def _calls(text):
    tc, _ = extract_tool_call(text, CC_TOOLS)
    return [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in tc or []]


def test_duplicated_unclosed_invoke_gives_one_string_command():
    assert _calls(DUP) == [("Bash", {"command": "git remote -v && ls"})], _calls(DUP)


def test_two_invokes_first_unclosed_keep_their_own_args():
    text = """<|MiMoML|tool_calls>
<|MiMoML|invoke name="Read"><|MiMoML|parameter name="file_path"><![CDATA[/a]]></|MiMoML|parameter>
<|MiMoML|invoke name="Bash"><|MiMoML|parameter name="command"><![CDATA[ls]]></|MiMoML|parameter></|MiMoML|invoke>
</|MiMoML|tool_calls>"""
    assert _calls(text) == [("Read", {"file_path": "/a"}), ("Bash", {"command": "ls"})], _calls(text)


def test_anthropic_stream_dup_invoke_tool_use_input():
    _, uses = _anthropic_stream([DUP[:40], DUP[40:130], DUP[130:]], CC_TOOLS)
    assert [(u["name"], u["input"]) for u in uses] == [("Bash", {"command": "git remote -v && ls"})], uses


def test_mixed_or_json_parameters_keep_command():
    """Modelo confundido: invoke MiMoML con <parameter> antml, o JSON directo → antes {} → 'command is missing'."""
    a = "antml" + ":"
    mixed = (f'<|MiMoML|tool_calls>\n<|MiMoML|invoke name="Bash">\n<{a}parameter name="command">ls</{a}parameter>\n'
             '</|MiMoML|invoke>\n</|MiMoML|tool_calls>')
    as_json = '<|MiMoML|tool_calls>\n<|MiMoML|invoke name="Bash">{"command": "ls"}</|MiMoML|invoke>\n</|MiMoML|tool_calls>'
    assert _calls(mixed) == [("Bash", {"command": "ls"})], _calls(mixed)
    assert _calls(as_json) == [("Bash", {"command": "ls"})], _calls(as_json)


# 3) Prompt: Claude Code manda ~1.2MB de system+tools. Continuación lo reenviaba cada turno; el historial
#    enseñaba <invoke> antml (lo intercepta el upstream → "工具调用失败"); la regla quedaba en un warmup temprano.
from app.models import OpenAIMessage as M  # noqa: E402
from app.utils import build_chunked_queries, build_query_from_messages  # noqa: E402

BIG_TOOLS = [{"type": "function", "function": {"name": f"t{i}", "description": "x" * 5000,
                                               "parameters": {"type": "object", "properties": {}}}} for i in range(40)]
HISTORY = [M(role="system", content="S" * 30000), M(role="user", content="corre ls"),
           M(role="assistant", tool_calls=[{"id": "tu_1", "type": "function",
                                             "function": {"name": "t1", "arguments": '{"command": "ls"}'}}]),
           M(role="tool", content="app", tool_call_id="tu_1")]
ANTML_INVOKE = "<" + "antml:invoke"


def test_continuation_does_not_resend_system_and_tools():
    q = build_query_from_messages(HISTORY, tools=BIG_TOOLS, continuation=True)
    assert len(q) < 5000, len(q)
    assert "<|MiMoML|tool_calls>" in q and "x" * 100 not in q and "S" * 100 not in q


def test_continuation_sends_new_question_not_old_tool_results():
    h = HISTORY[1:3] + [M(role="tool", content="RESULTADO_VIEJO", tool_call_id="tu_1"),
                        M(role="assistant", content="Hay 3 archivos."), M(role="user", content="PREGUNTA_NUEVA")]
    q = build_query_from_messages(h, tools=BIG_TOOLS[:1], continuation=True)
    assert "PREGUNTA_NUEVA" in q and "RESULTADO_VIEJO" not in q, q[-300:]


def test_continuation_sends_trailing_tool_results_and_text():
    h = HISTORY[1:] + [M(role="user", content="y ahora lee README")]
    q = build_query_from_messages(h, tools=BIG_TOOLS[:1], continuation=True)
    assert q.index("tool: ") < q.index("user: y ahora lee README") and "corre ls" not in q, q[-300:]


def test_mid_conversation_system_messages_stay_in_place():
    """Claude Code manda la salida de hooks como role=system a mitad de conversación. Se sacaban todos
    a la cabecera y el último pisaba al real: conversación nueva sin el system prompt de Claude Code,
    y en continuación el hook no llegaba nunca."""
    h = [M(role="system", content="SYS_REAL"), M(role="user", content="hola"), M(role="system", content="HOOK_INICIO"),
         M(role="assistant", content="¿A o B?"), M(role="user", content="A"), M(role="system", content="HOOK_FINAL")]
    for q in (build_query_from_messages(h, tools=BIG_TOOLS[:1]), "".join(build_chunked_queries(h, tools=BIG_TOOLS[:1]))):
        assert q.startswith("system: SYS_REAL"), q[:80]
        assert q.index("user: hola") < q.index("system: HOOK_INICIO") < q.index("assistant: ¿A o B?"), q[-300:]
        assert q.rstrip().endswith("system: HOOK_FINAL"), q[-120:]
    q = build_query_from_messages(h, tools=BIG_TOOLS[:1], continuation=True)
    assert "user: A\nsystem: HOOK_FINAL" in q and "SYS_REAL" not in q and "HOOK_INICIO" not in q, q[-200:]


def test_anthropic_mid_conversation_system_blocks_become_plain_text():
    """Los hooks de Claude Code llegan como role=system con lista de bloques: caían en el fallback
    str(content) y el modelo leía el repr de Python con \\n escapados."""
    from app.anthropic import convert_request
    ob = convert_request({"messages": [
        {"role": "user", "content": "hola"},
        {"role": "system", "content": [{"type": "text", "text": "HOOK\nlinea 2"}, {"type": "text", "text": "otro"}]},
    ], "max_tokens": 1})
    assert ob["messages"][-1] == {"role": "system", "content": "HOOK\nlinea 2\notro"}, ob["messages"][-1]


def test_tool_result_names_the_call_it_answers():
    """El resultado iba sin nombre ni argumentos: el modelo hace la llamada nativa en su razonamiento, el canal
    interno de MiMo le contesta "工具调用失败", y al llegar el resultado real lo atribuía a la llamada anterior
    (leyó 'ciruela' de Read beta.txt como la salida de ls, Claude Code real)."""
    from app.anthropic import convert_request
    use = lambda i, name, inp: {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}
    res = lambda i, out: {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": out}]}
    ob = convert_request({"messages": [{"role": "user", "content": "lee el archivo b"},
                                       use("c1", "Bash", {"command": "ls"}), res("c1", "beta.txt"),
                                       use("c2", "Read", {"file_path": "/d/beta.txt"}), res("c2", "ciruela")], "max_tokens": 1})
    msgs = [M(**m) for m in ob["messages"]]
    q = build_query_from_messages(msgs, tools=BIG_TOOLS[:1], continuation=True)
    assert 'name="Read"' in q and "/d/beta.txt" in q and "ciruela" in q, q[-300:]
    q = "".join(build_chunked_queries(msgs, tools=BIG_TOOLS[:1]))
    assert 'name="Bash"' in q and 'name="Read"' in q, q[-400:]


def test_anthropic_tool_result_keeps_accompanying_text():
    from app.anthropic import convert_request
    ob = convert_request({"messages": [
        {"role": "user", "content": "corre ls"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "ls"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "app"},
                                     {"type": "text", "text": "Ahora lee README.md"}]}]})
    assert [(m["role"], m["content"] if m["role"] == "tool" else str(m["content"])) for m in ob["messages"][-2:]][0] == ("tool", "app")
    assert "Ahora lee README.md" in str(ob["messages"][-1]["content"]) and ob["messages"][-1]["role"] == "user", ob["messages"][-2:]


def test_history_tool_calls_serialized_as_mimoml():
    q = build_query_from_messages(HISTORY[1:], tools=BIG_TOOLS[:1])
    history = q[q.index("\nuser: corre ls"):]  # la regla del system menciona <invoke> a propósito
    assert ANTML_INVOKE not in history and '<|MiMoML|invoke name="t1">' in history, history


def test_chunked_final_chunk_restates_rules():
    os.environ["MIMO_MAX_QUERY_CHARS"] = "50000"
    try:
        chunks = build_chunked_queries(HISTORY, tools=BIG_TOOLS)
    finally:
        del os.environ["MIMO_MAX_QUERY_CHARS"]
    assert len(chunks) > 1 and "TOOL CALL FORMAT" in chunks[-1], [len(c) for c in chunks]


# 4) 模型在思考里发原生调用，上游 SSE 给出结构化 toolCalls{name, arguments}，再当自家内置工具执行 →
#    "工具调用失败" → 模型反复重试后放弃。原生调用就是真调用：直接转成 tool_use，不再读上游。
from app.mimo_client import stream_chat  # noqa: E402

NATIVE = [{"id": "call_1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "git remote -v && ls -la", "run_in_background": false}'}}]


class FakeClient:
    def __init__(self, *responses):
        self.responses, self.calls, self.read_after_call, self.done = list(responses), [], False, False

    async def stream_api(self, query, thinking, model, multi_medias=None, conversation_id=None, reasoning_effort=None):
        self.calls.append((query, conversation_id))
        seen_call = False
        for item in self.responses.pop(0):
            if seen_call:
                self.read_after_call = True
            seen_call = seen_call or item["type"] == "tool_calls"
            yield item
        self.done = True


def test_native_tool_call_becomes_tool_use():
    fake = FakeClient([{"type": "reasoning", "content": "Run git remote."}, {"type": "tool_calls", "calls": NATIVE},
                       {"type": "reasoning", "content": "The tool call failed."}, {"type": "text", "content": "No pude."}])
    text, uses = _collect(stream_chat(fake, "q", False, "m", conversation_id="c1", tool_names=CC_TOOLS), CC_TOOLS)
    assert [(u["name"], u["input"]) for u in uses] == [("Bash", {"command": "git remote -v && ls -la", "run_in_background": False})], uses
    assert text == "" and not fake.read_after_call, (text, fake.read_after_call)
    # el corte se marca: MiMo no guarda ese turno y el siguiente debe reenviarlo
    items = asyncio.run(_items(stream_chat(FakeClient([{"type": "tool_calls", "calls": NATIVE}, {"type": "text", "content": "x"}]),
                                           "q", False, "m", tool_names=CC_TOOLS)))
    assert [i["type"] for i in items] == ["tool_calls", "turn_cut"], items
    items = asyncio.run(_items(stream_chat(FakeClient([{"type": "text", "content": "hola"}]), "q", False, "m", tool_names=CC_TOOLS)))
    assert [i["type"] for i in items] == ["text", "turn_saved"], items


async def _items(gen):
    return [i async for i in gen]


def test_native_call_to_unknown_tool_is_ignored():
    fake = FakeClient([{"type": "tool_calls", "calls": [{"id": "x", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
                       {"type": "text", "content": "Hola"}])
    text, uses = _collect(stream_chat(fake, "q", False, "m", conversation_id="c1", tool_names=CC_TOOLS), CC_TOOLS)
    assert text == "Hola" and not uses, (text, uses)


def test_tool_call_split_inside_its_opening_tag_is_still_a_tool_call():
    """El ultra (fastchat) partió '<|MiMoML|tool' | '_calls>…': el sieve retenía solo 'tool' (prefijo de TOOL_CALL:)
    y soltaba '<|MiMoML|' como texto → la llamada entera llegaba a Claude Code como texto (corrida real con el ultra)."""
    for tag in ("tool_calls",):  # <|MiMoML|function_calls> no lo parsea extract_tool_call ni sin cortes (aparte)
        call = (f'<|MiMoML|{tag}>\n  <|MiMoML|invoke name="Bash">\n    <|MiMoML|parameter name="command">'
                f'<![CDATA[ls]]></|MiMoML|parameter>\n  </|MiMoML|invoke>\n</|MiMoML|{tag}>')
        for cut in range(1, len(f"<|MiMoML|{tag}>")):
            text, uses = _anthropic_stream([call[:cut], call[cut:]], CC_TOOLS)
            assert [u["name"] for u in uses] == ["Bash"] and not text.strip(), (tag, cut, text[:40])


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("PASS", name)
            except AssertionError as e:
                failed += 1
                print("FAIL", name, e)
    sys.exit(1 if failed else 0)
