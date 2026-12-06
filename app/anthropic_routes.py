"""
Anthropic Messages API 路由 — MiMo2API 适配层

将 Anthropic Messages API 格式请求转换为 MiMo API 调用并转换回 Anthropic 格式。

转换路径:
  Anthropic Request → convert_request() → OpenAI dict
    → build_query_from_messages() + MimoClient
  MiMo Response → OCR/Analyze → OpenAI dict → convert_response() → Anthropic Response
"""
import json
import uuid
import time
import re
import httpx
import base64 as b64
from typing import Optional, AsyncIterator

from fastapi import APIRouter, HTTPException, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse

from .anthropic import (
    convert_request as _anthropic_convert_request,
    convert_response as _anthropic_convert_response,
    stream_response as _anthropic_stream_response,
    nonstream_to_sse as _anthropic_nonstream_to_sse,
    error_response as _anthropic_error_response,
)
from .batch import (
    count_tokens as _anthropic_count_tokens,
    store_message as _anthropic_store_message,
    get_message as _anthropic_get_message,
    create_batch as _anthropic_create_batch,
    get_batch as _anthropic_get_batch,
    list_batches as _anthropic_list_batches,
    cancel_batch as _anthropic_cancel_batch,
    get_batch_results as _anthropic_get_batch_results,
    delete_batch as _anthropic_delete_batch,
    process_batch_requests as _anthropic_process_batch_requests,
)
from .batch import init_batch_storage as _anthropic_init_batch_storage
from .mimo_client import MimoClient, MimoApiError, stream_chat, send_warmup
from .config import config_manager
from .models import OpenAIMessage
from .utils import build_query_from_messages, extract_medias_from_messages, upload_media_to_mimo, upload_text_file_to_mimo
from .tool_call import extract_tool_call, get_tool_names
from .context_compressor import compress_messages, truncate_messages
from .continuity import next_query
from .session_store import (
    update_tokens as _update_session_tokens,
    set_saved_upto as _set_saved_upto,
)
from .usage_store import add_usage as _add_usage
from .debug_log import log as _dbg
from .routes import (
    _strip_tool_result_blocks,
    _strip_tool_name_prefix, _strip_mimo_prefix, _safe_flush, _clean_response_text,
    validate_api_key,
)

router = APIRouter()

# ── Anthropic 模型名 → MiMo 内部模型名映射 ──
# Claude Code CLI 等工具期望 Anthropic 风格的模型名，MiMo 原生名不兼容。
# 此映射表在 Anthropic 端点请求时自动转换。
# ⚠️ 仅映射到 2.5 系列，使用旧版模型可能导致账号被封禁。
# 目标：opus 级 → mimo-v2.5-pro；sonnet/haiku 级 → mimo-v2.5
ANTHROPIC_MODEL_ALIASES = {
    # Claude 4.7
    "claude-opus-4-7": "mimo-v2.5-pro",
    "claude-sonnet-4-7": "mimo-v2.5",
    "claude-haiku-4-7": "mimo-v2.5",
    # Claude 4.6
    "claude-opus-4-6": "mimo-v2.5-pro",
    "claude-sonnet-4-6": "mimo-v2.5",
    "claude-haiku-4-6": "mimo-v2.5",
    # Claude 4.5
    "claude-opus-4-5": "mimo-v2.5-pro",
    "claude-sonnet-4-5": "mimo-v2.5",
    "claude-haiku-4-5": "mimo-v2.5",
    # Claude 4.0 / 4.1
    "claude-opus-4-1": "mimo-v2.5-pro",
    "claude-opus-4-0": "mimo-v2.5-pro",
    "claude-sonnet-4-0": "mimo-v2.5",
    "claude-haiku-4-0": "mimo-v2.5",
    # Claude 3.x
    "claude-3-7-sonnet": "mimo-v2.5",
    "claude-3-5-sonnet": "mimo-v2.5",
    "claude-3-opus": "mimo-v2.5-pro",
    "claude-3-sonnet": "mimo-v2.5",
    "claude-3-haiku": "mimo-v2.5",
    # Search / nothinking / thinking 变体
    "claude-opus-4-7-search": "mimo-v2.5-pro",
    "claude-opus-4-6-search": "mimo-v2.5-pro",
    "claude-sonnet-4-7-search": "mimo-v2.5",
    "claude-sonnet-4-6-search": "mimo-v2.5",
    "claude-sonnet-4-7-nothinking": "mimo-v2.5",
    "claude-sonnet-4-6-nothinking": "mimo-v2.5",
    "claude-haiku-4-5-nothinking": "mimo-v2.5",
    "claude-sonnet-4-7-thinking": "mimo-v2.5",
    "claude-opus-4-7-thinking": "mimo-v2.5-pro",
}


def _resolve_anthropic_model(model: str) -> str:
    """将 Anthropic 风格模型名映射为 MiMo 内部模型名。

    - 已是 mimo-* → 原样返回
    - 表内精确匹配 → 对应 2.5 型号
    - 带日期后缀（claude-sonnet-4-6-20250929）→ 去掉日期再匹配
    - 未知 claude-* 启发式：含 opus → v2.5-pro，其余 → v2.5
    - 其它原样返回
    """
    if not model:
        return model
    m = model.lower().strip()
    if m.startswith("mimo-"):
        return m

    if m in ANTHROPIC_MODEL_ALIASES:
        return ANTHROPIC_MODEL_ALIASES[m]

    # 去掉 -YYYYMMDD / -YYYY-MM-DD 日期后缀
    base = re.sub(r"-\d{8}$", "", m)
    base = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", base)
    if base in ANTHROPIC_MODEL_ALIASES:
        return ANTHROPIC_MODEL_ALIASES[base]

    # 去掉 -latest / @latest
    base = re.sub(r"[-@]latest$", "", base)
    if base in ANTHROPIC_MODEL_ALIASES:
        return ANTHROPIC_MODEL_ALIASES[base]

    # 未知 Claude 名：启发式落到 2.5 系列
    if m.startswith("claude-"):
        return "mimo-v2.5-pro" if "opus" in m else "mimo-v2.5"

    return model

# ─── 常量 ─────────────────────────────────────────────────────

THINK_OPEN = "<think>"
THINK_CLOSE = "</think>"

# ─── Anthropic SSE 辅助函数 ───────────────────────────────────

def _make_msg_id() -> str:
    return f"msg_{uuid.uuid4().hex[:24]}"


def _make_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _make_message_start(model: str, msg_id: str, usage: dict = None) -> str:
    return _make_sse("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": model,
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": usage.get("promptTokens", 0) if usage else 0, "output_tokens": 0},
        },
    })


def _make_cb_start(index: int, block: dict) -> str:
    return _make_sse("content_block_start", {
        "type": "content_block_start", "index": index, "content_block": block,
    })


def _make_text_delta(index: int, text: str) -> str:
    return _make_sse("content_block_delta", {
        "type": "content_block_delta", "index": index,
        "delta": {"type": "text_delta", "text": text},
    })


def _make_thinking_delta(index: int, text: str) -> str:
    return _make_sse("content_block_delta", {
        "type": "content_block_delta", "index": index,
        "delta": {"type": "thinking_delta", "thinking": text},
    })


def _make_cb_stop(index: int) -> str:
    return _make_sse("content_block_stop", {
        "type": "content_block_stop", "index": index,
    })


def _make_message_delta(stop_reason: str = "end_turn", usage: dict = None) -> str:
    return _make_sse("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason},
        "usage": {
            "input_tokens": usage.get("promptTokens", 0) if usage else 0,
            "output_tokens": usage.get("completionTokens", 0) if usage else 0,
        },
    })


def _make_message_stop() -> str:
    return _make_sse("message_stop", {"type": "message_stop"})


# ─── 流式转换：MiMo SSE → Anthropic SSE ───────────────────────

class _StreamState:
    """追踪 Anthropic 流式状态。"""
    def __init__(self):
        self.buf = ""
        self.in_think = False
        self.text_index = None
        self.think_index = None
        self.next_index = 0
        self.think_active = False
        self.text_active = False
        self.any_think = False
        self.any_text = False
        self.finished = False
        self.collected_tool_calls = []
        self.text_buffer = ""  # 累积全文用于工具调用检测


async def _anthropic_stream_think_wrapper(
    mimo_stream: AsyncIterator[dict],
    model: str,
    msg_id: str,
    tool_names: list = None,
) -> AsyncIterator[str]:
    """
    将 MiMo 的流式事件（含 <think> 标签 + 可能含 TOOL_CALL）实时转换为 Anthropic SSE 事件。

    - 无工具：思考链实时流式，文本实时流式
    - 有工具：思考链实时流式，文本经 StreamSieve 实时筛分（TOOL_CALL 被捕获，正文流式）

    关键顺序约束（按 Anthropic 协议）：
      1. thinking block 必须在 text block 之前（index 更小）
      2. tool_use blocks 在 text 之后
      3. 每个 block 必须有 start→delta×N→stop
    """
    st = _StreamState()
    has_tools = tool_names is not None
    api_usage = {}
    yield _make_message_start(model, msg_id, api_usage)

    # 有工具时创建 StreamSieve 实时筛分 TOOL_CALL
    sieve = None
    collected_tool_calls = []
    if has_tools:
        from .tool_sieve import StreamSieve
        sieve = StreamSieve(
            mode='tool_call',
            parse_fn=lambda text: extract_tool_call(text, tool_names),
        )

    def _emit_text(text: str) -> list:
        """将清理后的文本以 text_delta 形式发出，返回 SSE 事件列表。"""
        if not text:
            return []
        events = []
        if not st.any_text:
            idx = st.next_index
            st.next_index += 1
            st.text_index = idx
            st.text_active = True
            st.any_text = True
            events.append(_make_cb_start(idx, {"type": "text", "text": ""}))
        events.append(_make_text_delta(st.text_index, text))
        return events

    def _flush_sieve(buf_text: str) -> list:
        """将文本送入 sieve 并返回 SSE 事件列表。"""
        if not buf_text:
            return []
        events = []
        if has_tools and sieve:
            for ev in sieve.feed(buf_text):
                if ev.type == 'text':
                    clean = _clean_response_text(ev.data)
                    if clean:
                        events.extend(_emit_text(clean))
                elif ev.type == 'tool_calls':
                    collected_tool_calls.extend(ev.data)
        else:
            clean = _clean_response_text(buf_text)
            events.extend(_emit_text(clean))
        return events

    api_usage = {}
    async for ev in mimo_stream:
        if ev.get("type") == "usage":
            api_usage = ev
            continue
        if ev.get("type") == "tool_calls":  # 上游原生调用（stream_chat 已按 tool_names 过滤）
            collected_tool_calls.extend(ev["calls"])
            continue
        chunk = ev.get("content", "")
        if not chunk:
            continue

        st.buf += chunk.replace("\x00", "")

        while True:
            if not st.in_think:
                oi = st.buf.find(THINK_OPEN)
                if oi != -1:
                    pre = st.buf[:oi]
                    if pre:
                        for s in _flush_sieve(pre):
                            yield s
                    st.in_think = True
                    st.buf = st.buf[oi + len(THINK_OPEN):]
                    continue

                # 无 <think> → 普通文本（经 sieve）
                if st.buf:
                    for s in _flush_sieve(st.buf):
                        yield s
                    st.buf = ""
                break

            else:
                # in_think — 找 </think>
                ci = st.buf.find(THINK_CLOSE)
                if ci != -1:
                    think_text = st.buf[:ci]
                    if think_text:
                        if not st.any_think:
                            idx = st.next_index
                            st.next_index += 1
                            st.think_index = idx
                            st.think_active = True
                            st.any_think = True
                            yield _make_cb_start(idx, {"type": "thinking", "thinking": "", "signature": ""})
                        yield _make_thinking_delta(st.think_index, think_text)
                    if st.think_active:
                        yield _make_cb_stop(st.think_index)
                        st.think_active = False
                    st.in_think = False
                    st.buf = st.buf[ci + len(THINK_CLOSE):]
                    continue

                # thinking 未闭合 → flush 安全的 thinking delta
                safe, keep = _safe_flush(st.buf)
                if safe:
                    if not st.any_think:
                        idx = st.next_index
                        st.next_index += 1
                        st.think_index = idx
                        st.think_active = True
                        st.any_think = True
                        yield _make_cb_start(idx, {"type": "thinking", "thinking": "", "signature": ""})
                    yield _make_thinking_delta(st.think_index, safe)
                st.buf = keep
                break

    # --- 流结束：处理剩余 buffer ---
    if st.buf:
        if st.in_think:
            if not st.any_think:
                idx = st.next_index
                st.next_index += 1
                st.think_index = idx
                st.think_active = True
                st.any_think = True
                yield _make_cb_start(idx, {"type": "thinking", "thinking": "", "signature": ""})
            yield _make_thinking_delta(st.think_index, st.buf)
            if st.think_active:
                yield _make_cb_stop(st.think_index)
                st.think_active = False
        else:
            for s in _flush_sieve(st.buf):
                yield s

    if st.think_active:
        yield _make_cb_stop(st.think_index)
        st.think_active = False

    # --- 刷新 sieve 回收残留 text/tool_calls ---
    if has_tools and sieve:
        for ev in sieve.flush():
            if ev.type == 'text':
                clean = _clean_response_text(ev.data)
                if clean:
                    for s in _emit_text(clean):
                        yield s
            elif ev.type == 'tool_calls':
                collected_tool_calls.extend(ev.data)

    # --- 决定 stop_reason ---
    stop_reason = "end_turn"
    if collected_tool_calls:
        stop_reason = "tool_use"
        # 有工具调用：不发 text，关闭可能已开启的 text block
        st.text_active = False  # 重置，不发 text stop
        st.any_text = False
        # 发 tool_use blocks
        for tc in collected_tool_calls:
            fn = tc.get("function", {})
            try:
                arguments = json.loads(fn.get("arguments", "{}"))
            except (json.JSONDecodeError, TypeError):
                arguments = {}
            idx = st.next_index
            st.next_index += 1
            # Claude Code arma el input SOLO con input_json_delta e ignora el del block_start:
            # con el input dentro del start le llegaba {} → "The required parameter `command` is missing"
            yield _make_cb_start(idx, {
                "type": "tool_use",
                "id": tc.get("id", f"tu_{uuid.uuid4().hex[:24]}"),
                "name": fn.get("name", ""),
                "input": {},
            })
            yield _make_sse("content_block_delta", {
                "type": "content_block_delta", "index": idx,
                "delta": {"type": "input_json_delta", "partial_json": json.dumps(arguments, ensure_ascii=False)},
            })
            yield _make_cb_stop(idx)
    else:
        # 无工具调用：text 已在流中发出，只需关闭 text block
        if st.text_active:
            yield _make_cb_stop(st.text_index)
            st.text_active = False

    yield _make_message_delta(stop_reason, api_usage)
    yield _make_message_stop()


# ─── /v1/messages ────────────────────────────────────────────

def _upstream_error(e: "MimoApiError", model: str) -> JSONResponse:
    """Error de MiMo antes de mandar nada al cliente, en formato Anthropic: 429 + retry-after si MiMo limita.
    Cupo diario agotado en esta cuenta (4004) y otra con cupo → retry-after 1: el reintento ya va a esa otra."""
    limited = e.status_code == 429
    moved = limited and "额度已达上限" in (e.response_body or "") and config_manager.has_quota(model)
    return JSONResponse(
        status_code=429 if limited else 502,
        content={"type": "error", **_anthropic_error_response(f"MiMo API: {e.response_body[:200]}",
                                                              "rate_limit_error" if limited else "api_error")},
        headers={"retry-after": "1" if moved else "60"} if limited else None,
    )


@router.post("/v1/messages")
async def anthropic_messages(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """Anthropic Messages API 兼容端点。"""
    auth = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(auth):
        raise HTTPException(
            status_code=401,
            detail=_anthropic_error_response("invalid api key", "authentication_error"),
        )

    body = await request.json()
    stream = body.get("stream", False)
    model = body.get("model", "mimo-v2.5")
    model = _resolve_anthropic_model(model)  # Anthropic 别名映射
    msg_id = _make_msg_id()

    # ── 转换格式：Anthropic → OpenAI ──
    openai_body = _anthropic_convert_request(body)
    openai_messages = openai_body.get("messages", [])
    openai_tools = openai_body.get("tools", None)

    # ── 构建 MiMo query ──
    # build_query_from_messages 需要 OpenAIMessage 对象（不是 dict）
    msgs_as_objects = []
    for m in openai_messages:
        if isinstance(m, dict):
            msgs_as_objects.append(OpenAIMessage(**m))
        else:
            msgs_as_objects.append(m)

    # ── Conversation continuity: la ruta solo ejecuta el plan (ADR-0001) ──
    # Claude Code manda su id de sesión: las conversaciones de una sesión nunca se mezclan con las de otra
    client_session = request.headers.get("x-claude-code-session-id")
    tools_dict = openai_tools

    async def _compress(msgs, acct):
        # El modo es política de la ruta; continuidad decide cuándo comprimir (full + umbral)
        if config_manager.config.compression_mode == "compress":
            _, out = await compress_messages(msgs, model, MimoClient(acct))
            return out
        return truncate_messages(msgs)

    plan = await next_query(msgs_as_objects, model, tools_dict, client_session, compress=_compress)
    if plan.account is None:
        raise HTTPException(
            status_code=503,
            detail=_anthropic_error_response("no mimo account", "service_error"),
        )
    account = plan.account
    conv_id = plan.conversation_id
    conv_is_new = plan.is_new

    # ── 提取并上传图片/文件 ──
    query_text, base64_medias, text_files, processed_msgs = extract_medias_from_messages(msgs_as_objects)

    # 扫描 HTTP URL 图片（Anthropic source.type="url" → image_url with HTTP URL）
    http_images = []
    for m in openai_messages:
        if isinstance(m, dict) and m.get("role") == "user":
            content = m.get("content", "")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "image_url":
                        img_url = item.get("image_url", {})
                        url = img_url.get("url", "") if isinstance(img_url, dict) else str(img_url)
                        if url and (url.startswith("http://") or url.startswith("https://")):
                            http_images.append(url)

    if http_images:
        async with httpx.AsyncClient(timeout=30) as http_client:
            for url in http_images:
                try:
                    resp = await http_client.get(url)
                    if resp.status_code == 200:
                        img_b64 = b64.b64encode(resp.content).decode()
                        content_type = resp.headers.get("content-type", "image/jpeg")
                        base64_medias.append({
                            "base64": img_b64,
                            "mimeType": content_type,
                            "type": "image"
                        })
                except Exception as e:
                    print(f"[Anthropic] failed to download image URL {url}: {e}")

    # 上传到 MiMo CDN
    multi_medias = []
    if base64_medias:
        for media in base64_medias:
            media_obj = await upload_media_to_mimo(
                media["base64"], media["mimeType"], account, model
            )
            if media_obj:
                multi_medias.append(media_obj)

    if text_files:
        for tf in text_files:
            media_obj = await upload_text_file_to_mimo(
                tf["base64"], tf["filename"], tf["mimeType"], account, model
            )
            if media_obj:
                multi_medias.append(media_obj)

    client = MimoClient(account)
    query = plan.query
    # Los chunks previos al último (warmups) se leen hasta el final → MiMo los guarda aunque el último se corte;
    # covered/base/marcas viven en Plan (continuity.after_warmup_mark).
    warm_ok, upstream = True, None
    for warmup_query in plan.chunks[:-1]:
        try:
            await send_warmup(client, warmup_query, model, conv_id)
            print(f"[QueryGuard] Sent warmup chunk ({len(warmup_query)} chars) to conv {conv_id[:8]}")
        except Exception as e:
            warm_ok, upstream = False, e if isinstance(e, MimoApiError) else None
            print(f"[QueryGuard] Warmup chunk failed: {e}")
            break
    if plan.warmups:
        # warmup fallido o historial comprimido: no se sabe qué guardó MiMo → conversación descartada
        _set_saved_upto(account.user_id, conv_id, plan.after_warmup_mark(warm_ok))
    if upstream:
        return _upstream_error(upstream, model)  # MiMo no responde: no gastar la query final en lo mismo

    def _mark_saved():
        _set_saved_upto(account.user_id, conv_id, plan.saved_mark)  # n_hist + 1: + la respuesta del modelo

    # ── 工具名（用于后续提取） ──
    tool_names = get_tool_names(tools_dict) if tools_dict else None
    _dbg("req", conv=conv_id, new=conv_is_new, acct=account.user_id, msg_id=msg_id, model=model, stream=stream,
         n_msgs=len(plan.messages), roles="".join(m.role[0] for m in plan.messages), tools=len(tools_dict or []),
         max_tokens=body.get("max_tokens"), system_head=str(body.get("system"))[:200],
         last=[[m.role, str(m.content)[:400]] for m in plan.messages[-3:]],
         full=plan.full, saved_upto=plan.saved, warmups=plan.warmups, query_len=len(plan.query))

    # ═══════════════════════════════════════════════════════════
    # 流式
    # ═══════════════════════════════════════════════════════════
    if stream:
        async def _observe(gen):
            async for it in gen:
                if it.get("type") == "turn_saved":
                    _mark_saved()
                yield it

        mimo_gen = _observe(stream_chat(client, query, False, model, multi_medias=multi_medias, conversation_id=conv_id,
                                        tool_names=tool_names))
        # El primer evento antes del 200: un error de MiMo ("请求量超限" llega como evento) cortaba la conexión con el
        # stream ya abierto y Claude Code reintentaba cada ~37 s sin decir por qué (sesión real, 30 min).
        try:
            first = [await mimo_gen.__anext__()]
        except StopAsyncIteration:
            first = []
        except MimoApiError as e:
            _dbg("resp", conv=conv_id, msg_id=msg_id, error=repr(e)[:1000], sse="")
            return _upstream_error(e, model)

        async def _primed():
            for it in first:
                yield it
            async for it in mimo_gen:
                yield it

        async def _wrap():
            mimo_gen = _primed()
            sent, err = [], None
            try:
                async for event in _anthropic_stream_think_wrapper(
                    mimo_gen, model, msg_id, tool_names=tool_names,
                ):
                    sent.append(event)
                    yield event
            except BaseException as e:  # incluye desconexión del cliente
                err = repr(e)[:1000]
                raise
            finally:
                _dbg("resp", conv=conv_id, msg_id=msg_id, error=err,
                     sse="".join(x if isinstance(x, str) else x.decode(errors="replace") for x in sent)[-60000:])

        return StreamingResponse(
            _wrap(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    # ═══════════════════════════════════════════════════════════
    # 非流式
    # ═══════════════════════════════════════════════════════════
    try:
        content, think_content, usage, _ = await client.call_api(
            query, False, model, multi_medias=multi_medias, conversation_id=conv_id,
        )
        _mark_saved()  # sin stream MiMo responde completo → guarda el turno

        # 保存用量
        if usage:
            _add_usage(model, usage.get("promptTokens", 0), usage.get("completionTokens", 0))
            _update_session_tokens(account.user_id, conv_id, usage.get("promptTokens", 0))

        # 清理模型输出
        content = _strip_tool_result_blocks(content)

        # 提取工具调用
        tool_calls = None
        if tool_names:
            result = extract_tool_call(content, tool_names)
            if result:
                if result[0]:
                    tool_calls = result[0]
                if result[1] is not None:
                    content = result[1]  # 使用清理后的文本（含 MiMoML 残留清理）

        content = _strip_tool_name_prefix(content, tool_names or [])
        content = _strip_mimo_prefix(content)

        # 构建 OpenAI 格式的非流式响应
        message = {"role": "assistant", "content": content}
        if think_content:
            message["reasoning_content"] = think_content
        if tool_calls:
            message["tool_calls"] = tool_calls
            message["content"] = None  # 有工具调用时 content 必须为 null

        openai_result = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}],
            "usage": {
                "prompt_tokens": usage.get("promptTokens", 0) if usage else 0,
                "completion_tokens": usage.get("completionTokens", 0) if usage else 0,
                "total_tokens": (usage.get("promptTokens", 0) + usage.get("completionTokens", 0)) if usage else 0,
            },
        }

        # 转换为 Anthropic 格式
        anthropic_result = _anthropic_convert_response(openai_result, model, msg_id)

        # 存储消息
        _anthropic_store_message(msg_id, anthropic_result)

        return anthropic_result

    except MimoApiError as e:
        raise HTTPException(
            status_code=e.status_code,
            detail=_anthropic_error_response(f"MiMo API: {e.response_body[:200]}", "api_error"),
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=_anthropic_error_response(str(e), "internal_error"),
        )


# ─── /v1/messages/count_tokens ──────────────────────────────

@router.post("/v1/messages/count_tokens")
async def anthropic_count_tokens_ep(request: Request):
    """计算 Anthropic 格式消息的 token 数（本地估算）。"""
    body = await request.json()
    # 用 tiktoken 估算（需要 tiktoken 库）
    try:
        import tiktoken
        enc = tiktoken.get_encoding("cl100k_base")
        return _anthropic_count_tokens(body, enc)
    except ImportError:
        # 无 tiktoken 时返回 0
        return {"input_tokens": 0, "output_tokens": 0}


# ─── /v1/messages/{message_id} ──────────────────────────────

@router.get("/v1/messages/{message_id}")
async def anthropic_get_msg_ep(message_id: str):
    """查询已存储的消息。"""
    msg = _anthropic_get_message(message_id)
    if msg is None:
        raise HTTPException(
            status_code=404,
            detail=_anthropic_error_response(f"Message {message_id} not found", "not_found_error"),
        )
    return msg


# ─── Batches ────────────────────────────────────────────────

@router.post("/v1/messages/batches")
async def anthropic_create_batch_ep(request: Request):
    """创建批量任务。"""
    body = await request.json()
    requests_data = body.get("requests", [])
    model = body.get("model", "mimo-v2.5")
    model = _resolve_anthropic_model(model)  # Anthropic 别名映射
    batch = _anthropic_create_batch(requests_data, model)

    # 异步处理每个请求
    async def _process_one(req):
        ob = _anthropic_convert_request(req.get("body", {}))
        msgs = ob.get("messages", [])
        msgs_objs = [OpenAIMessage(**m) if isinstance(m, dict) else m for m in msgs]
        query = build_query_from_messages(msgs_objs)

        account = config_manager.get_next_account()
        if not account:
            return _anthropic_error_response("no mimo account", "service_error")

        client = MimoClient(account)
        try:
            c, tc, usage, _ = await client.call_api(query, False, model)
            message = {"role": "assistant", "content": c}
            if tc:
                message["reasoning_content"] = tc
            openai_resp = {
                "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
                "object": "chat.completion", "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
            ant = _anthropic_convert_response(openai_resp, model)
            return ant
        except Exception as e:
            return _anthropic_error_response(str(e)[:500], "api_error")

    import asyncio
    asyncio.create_task(_anthropic_process_batch_requests(batch["id"], _process_one))
    return batch


@router.get("/v1/messages/batches")
async def anthropic_list_batches_ep(status: str = None, limit: int = 20, after_id: str = None):
    """批量任务列表。"""
    return _anthropic_list_batches(status, min(limit, 100), after_id)


@router.get("/v1/messages/batches/{batch_id}")
async def anthropic_get_batch_ep(batch_id: str):
    """批量任务详情。"""
    b = _anthropic_get_batch(batch_id)
    if b is None:
        raise HTTPException(
            status_code=404,
            detail=_anthropic_error_response(f"Batch {batch_id} not found", "not_found_error"),
        )
    return b


@router.post("/v1/messages/batches/{batch_id}/cancel")
async def anthropic_cancel_batch_ep(batch_id: str):
    """取消批量任务。"""
    b = _anthropic_cancel_batch(batch_id)
    if b is None:
        raise HTTPException(
            status_code=404,
            detail=_anthropic_error_response(f"Batch {batch_id} not found", "not_found_error"),
        )
    return b


@router.get("/v1/messages/batches/{batch_id}/results")
async def anthropic_batch_results_ep(batch_id: str):
    """下载批量任务结果。"""
    results = _anthropic_get_batch_results(batch_id)
    if results is None:
        raise HTTPException(
            status_code=404,
            detail=_anthropic_error_response(f"Results for batch {batch_id} not found", "not_found_error"),
        )
    return StreamingResponse(
        iter([json.dumps(r, ensure_ascii=False) + "\n" for r in results]),
        media_type="application/jsonl",
        headers={"Content-Disposition": f"attachment; filename={batch_id}_results.jsonl"},
    )


@router.delete("/v1/messages/batches/{batch_id}")
async def anthropic_delete_batch_ep(batch_id: str):
    """删除批量任务。"""
    _anthropic_delete_batch(batch_id)
    return {"id": batch_id, "type": "message_batch_deleted", "object": "message_batch"}
