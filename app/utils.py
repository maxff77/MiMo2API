"""工具函数 — MiMo2API

凭证解析、媒体提取/上传、消息构建。
"""

import re
import hashlib
import json as _json
import httpx
from typing import Optional, List, Tuple, Dict, Any
from .config import MimoAccount


def max_query_chars(model: str = "") -> int:
    """Tope de caracteres por query que acepta MiMo: 102000 en react/chat (issue #20). El gateway ultra (fastchat)
    contesta "query is too long" pasado 50000 (medido 6 dic 2026: 50000 pasa, 50001 no; cuenta caracteres, no
    tokens), y con el tope de 102K Claude Code fallaba en cada intento con el ultra."""
    from .mimo_client import _use_fastchat
    limit = int(__import__("os").getenv("MIMO_MAX_QUERY_CHARS", "102000"))
    return min(limit, 50000) if _use_fastchat(model) else limit


def parse_curl(curl_command: str) -> Optional[MimoAccount]:
    """解析cURL命令提取Mimo账号凭证。"""
    account = {
        'service_token': '',
        'user_id': '',
        'xiaomichatbot_ph': ''
    }

    cookie_match = re.search(r"(?:-b|--cookie)\s+'([^']+)'", curl_command)
    if not cookie_match:
        cookie_match = re.search(r'(?:-b|--cookie)\s+"([^"]+)"', curl_command)
    if not cookie_match:
        cookie_match = re.search(r"-H\s+'[Cc]ookie:\s*([^']+)'", curl_command)
    if not cookie_match:
        cookie_match = re.search(r'-H\s+"[Cc]ookie:\s*([^"]+)"', curl_command)
    if not cookie_match:
        return None

    cookies = cookie_match.group(1)

    service_token_match = re.search(r'serviceToken="([^"]+)"', cookies)
    if service_token_match:
        account['service_token'] = service_token_match.group(1)

    user_id_match = re.search(r'userId=(\d+)', cookies)
    if user_id_match:
        account['user_id'] = user_id_match.group(1)

    ph_match = re.search(r'xiaomichatbot_ph="([^"]+)"', cookies)
    if ph_match:
        account['xiaomichatbot_ph'] = ph_match.group(1)

    if not account['service_token']:
        return None

    return MimoAccount(**account)


def extract_medias_from_messages(messages: list) -> Tuple[str, list, list, list]:
    """从消息列表中提取图片/视频/音频媒体和文本文件。

    Returns:
        (query_text, base64_medias, text_files, processed_messages)
        text_files: [{"base64": ..., "filename": ..., "mimeType": ...}, ...]
    """
    base64_medias = []
    text_files = []
    seen_base64 = set()
    processed_messages = []

    for msg in messages:
        text = ""
        content = msg.content or ""

        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text":
                    text += item.get("text", "")
                elif item.get("type") == "image_url":
                    img_url = item.get("image_url", {})
                    url = img_url.get("url", "") if isinstance(img_url, dict) else str(img_url)
                    if url and url.startswith("data:"):
                        base64 = url.split(",", 1)[1] if "," in url else url
                        if base64 and base64 not in seen_base64:
                            mime = url.split(";")[0].split(":")[1] if ";" in url else "image/jpeg"
                            base64_medias.append({
                                "base64": base64,
                                "mimeType": mime,
                                "type": "image"
                            })
                            seen_base64.add(base64)
                elif item.get("type") == "file":
                    # 文本文件：收集 base64 用于 MiMo 上传（mediaType="file"）
                    file_obj = item.get("file", {})
                    if isinstance(file_obj, dict):
                        filename = file_obj.get("filename", "file.txt")
                        file_data = file_obj.get("file_data", "") or file_obj.get("data", "")
                        if file_data and file_data not in seen_base64:
                            ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "txt"
                            text_files.append({
                                "base64": file_data,
                                "filename": filename,
                                "mimeType": "text/plain"
                            })
                            seen_base64.add(file_data)
        else:
            text = str(content) if content else ""

        if hasattr(msg, 'tool_calls') and msg.tool_calls:
            text = _serialize_tool_calls(msg.tool_calls)

        if msg.role == "tool":
            tool_call_id = getattr(msg, 'tool_call_id', '') or ''
            text = _format_tool_result(text, tool_call_id, getattr(msg, 'name', '') or '')

        processed_messages.append({"role": msg.role, "text": text})

    query_text = processed_messages[-1]["text"] if processed_messages else ""
    return query_text, base64_medias, text_files, processed_messages


def _serialize_tool_calls(tool_calls: list) -> str:
    """工具调用序列化 — MiMoML 形态（兼容 dict 和 pydantic model）。

    与提示词要求的格式一致。模型的原生调用（上游 toolCalls 事件）由 stream_chat 直接接住；
    历史里保持 MiMoML 示范，避免模型去模仿别的文本格式。
    """
    tc_lines = []
    for tc in tool_calls:
        fn = _safe_nested_get(tc, "function")
        if not fn:
            continue
        fname = _safe_nested_get(fn, "name", default="") or ""
        args_str = _safe_nested_get(fn, "arguments", default="{}")

        try:
            args = _json.loads(args_str) if isinstance(args_str, str) else args_str
        except Exception:
            args = None

        params = ""
        if isinstance(args, dict):
            for k, v in args.items():
                if v is not None and not isinstance(v, (str, int, float, bool)):
                    v = _json.dumps(v, ensure_ascii=False)
                v = str(v).replace("]]>", "]]&gt;")
                params += f'  <|MiMoML|parameter name="{k}"><![CDATA[{v}]]></|MiMoML|parameter>\n'

        tc_lines.append(f'<|MiMoML|invoke name="{fname}">\n{params}</|MiMoML|invoke>')

    return "<|MiMoML|tool_calls>\n" + "\n".join(tc_lines) + "\n</|MiMoML|tool_calls>"


def _tool_calls_by_id(messages: list) -> dict:
    """id → (nombre, argumentos) de las llamadas del asistente. El tool_result de Anthropic solo trae el id."""
    out = {}
    for msg in messages:
        for tc in getattr(msg, "tool_calls", None) or []:
            fn = _safe_nested_get(tc, "function") or {}
            args = _safe_nested_get(fn, "arguments", default="") or ""
            out[_safe_nested_get(tc, "id", default="")] = (
                _safe_nested_get(fn, "name", default="") or "",
                args if isinstance(args, str) else _json.dumps(args, ensure_ascii=False),
            )
    return out


def _format_tool_result(content: str, tool_call_id: str = "", name: str = "", args: str = "") -> str:
    """工具结果统一格式 — antml 方言的 <function_results> 块。

    旧格式 `[tool_result id=xxx]` 模型不认识（实测思考链报"结果没传过来"后循环重调）；
    function_results 与 v2.6 的 antml 调用方言同源。
    """
    clean = re.sub(r"\[TOOL_RESULT\]\s*", "", content or "", flags=re.IGNORECASE).strip()
    clean = clean.replace("]]>", "]]&gt;")
    id_attr = f' id="{tool_call_id}"' if tool_call_id else ""
    name_attr = f' name="{name}"' if name else ""
    # nombre + argumentos: el modelo hizo la llamada nativa en su razonamiento y MiMo le contestó "工具调用失败";
    # sin esto atribuía el resultado real a la llamada anterior (Read beta.txt leído como salida de ls)
    input_attr = f" input='{args[:500]}'" if args else ""
    return f"<function_results>\n<result{id_attr}{name_attr}{input_attr}><![CDATA[{clean}]]></result>\n</function_results>"


def _safe_nested_get(obj, *keys, default=None):
    """安全嵌套取值 — 兼容 dict 和 pydantic model。"""
    for key in keys:
        if obj is None:
            return default
        if isinstance(obj, dict):
            obj = obj.get(key, default)
        else:
            obj = getattr(obj, key, default)
    return obj


async def upload_text_file_to_mimo(
    base64_data: str,
    filename: str,
    mime_type: str,
    account: MimoAccount,
    model: str = "mimo-v2.5-pro"
) -> Optional[Dict[str, Any]]:
    """上传文本文件到小米Mimo服务器。

    三步流程：genUploadInfo -> PUT 上传 -> resource/parse
    返回 multiMedias 格式的 dict，可直接传给 MiMo chat API。
    """
    if "," in base64_data:
        base64_data = base64_data.split(",", 1)[1]

    import base64 as b64
    binary_data = b64.b64decode(base64_data)

    md5 = hashlib.md5(binary_data).hexdigest()

    cookie = f"serviceToken={account.service_token}; userId={account.user_id}; xiaomichatbot_ph={account.xiaomichatbot_ph}"
    headers = {
        "Cookie": cookie,
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://aistudio.xiaomimimo.com/",
        "Origin": "https://aistudio.xiaomimimo.com"
    }

    async with httpx.AsyncClient(timeout=60) as client:
        try:
            ph = account.xiaomichatbot_ph
            info_res = await client.post(
                f"https://aistudio.xiaomimimo.com/open-apis/resource/genUploadInfo?xiaomichatbot_ph={ph}",
                json={"fileName": filename, "fileContentMd5": md5},
                headers=headers
            )
            info_data = info_res.json()
            if info_data.get("code") != 0 or not info_data.get("data"):
                print(f"[uploadTextFile] genUploadInfo failed: {info_data}")
                return None

            upload_url = info_data["data"]["uploadUrl"]
            resource_url = info_data["data"]["resourceUrl"]
            object_name = info_data["data"]["objectName"]

            put_headers = {"Content-Type": "application/octet-stream"}
            put_res = await client.put(upload_url, content=binary_data, headers=put_headers)
            if put_res.status_code != 200:
                print(f"[uploadTextFile] PUT failed: {put_res.status_code}")
                return None

            from urllib.parse import quote

            parse_params = {
                "fileUrl": resource_url,
                "objectName": object_name,
                "model": model,
                "xiaomichatbot_ph": ph,
            }

            parse_res = None
            for attempt in range(5):
                try:
                    resp = await client.post(
                        "https://aistudio.xiaomimimo.com/open-apis/resource/parse",
                        params=parse_params,
                        json={},
                        headers={
                            "Content-Type": "application/json",
                            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                            "Referer": "https://aistudio.xiaomimimo.com/",
                            "Origin": "https://aistudio.xiaomimimo.com"
                        },
                        cookies=cookies
                    )
                    data = resp.json()
                    if data.get("code") == 0 and data.get("data", {}).get("id"):
                        parse_res = data
                        import asyncio
                        await asyncio.sleep(3)
                        break
                except Exception:
                    pass
                import asyncio
                await asyncio.sleep(2)

            if not parse_res:
                print("[uploadTextFile] Parse failed after retries")
                return None

            resource_id = parse_res["data"]["id"]
            return {
                "mediaType": "file",
                "fileUrl": resource_url,
                "compressedVideoUrl": "",
                "audioTrackUrl": "",
                "name": filename,
                "size": len(binary_data),
                "status": "completed",
                "objectName": object_name,
                "tokenUsage": parse_res["data"].get("tokenUsage", 0),
                "url": resource_id
            }

        except Exception as e:
            print(f"[uploadTextFile] Error: {e}")
            return None


async def upload_media_to_mimo(
    base64_data: str,
    mime_type: str,
    account: MimoAccount,
    model: str = "mimo-v2.5"
) -> Optional[Dict[str, Any]]:
    """上传媒体文件到小米Mimo服务器。

    三步流程：genUploadInfo -> PUT 上传 -> resource/parse
    """
    if "," in base64_data:
        base64_data = base64_data.split(",", 1)[1]

    import base64 as b64
    binary_data = b64.b64decode(base64_data)

    md5 = hashlib.md5(binary_data).hexdigest()
    import uuid
    ext = mime_type.split("/")[-1] if "/" in mime_type else "jpg"
    if ext == "jpeg":
        ext = "jpg"
    file_name = f"{uuid.uuid4().hex}.{ext}"

    ph = account.xiaomichatbot_ph
    cookies = {"serviceToken": account.service_token, "userId": account.user_id, "xiaomichatbot_ph": ph}
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://aistudio.xiaomimimo.com/",
        "Origin": "https://aistudio.xiaomimimo.com"
    }

    async with httpx.AsyncClient(timeout=30) as client:
        try:
            info_res = await client.post(
                "https://aistudio.xiaomimimo.com/open-apis/resource/genUploadInfo",
                params={"xiaomichatbot_ph": ph},
                json={"fileName": file_name},
                headers=headers,
                cookies=cookies
            )
            info_data = info_res.json()
            if info_data.get("code") != 0 or not info_data.get("data"):
                print(f"[uploadMedia] genUploadInfo failed: {info_data}")
                return None

            upload_url = info_data["data"]["uploadUrl"]
            resource_url = info_data["data"]["resourceUrl"]
            object_name = info_data["data"]["objectName"]

            put_headers = {"Content-Type": "application/octet-stream"}
            put_res = await client.put(upload_url, content=binary_data, headers=put_headers)
            if put_res.status_code != 200:
                print(f"[uploadMedia] PUT failed: {put_res.status_code}")
                return None

            from urllib.parse import quote

            parse_params = {
                "fileUrl": resource_url,
                "objectName": object_name,
                "model": model,
                "xiaomichatbot_ph": ph,
            }

            parse_res = None
            for attempt in range(5):
                try:
                    resp = await client.post(
                        "https://aistudio.xiaomimimo.com/open-apis/resource/parse",
                        params=parse_params,
                        json={},
                        headers={
                            "Content-Type": "application/json",
                            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                            "Referer": "https://aistudio.xiaomimimo.com/",
                            "Origin": "https://aistudio.xiaomimimo.com"
                        },
                        cookies=cookies
                    )
                    data = resp.json()
                    if data.get("code") == 0 and data.get("data", {}).get("id"):
                        parse_res = data
                        import asyncio
                        await asyncio.sleep(3)
                        break
                except Exception:
                    pass
                import asyncio
                await asyncio.sleep(2)

            if not parse_res:
                print("[uploadMedia] Parse failed after retries")
                return None

            resource_id = parse_res["data"]["id"]
            is_video = mime_type.startswith("video/")
            is_audio = mime_type.startswith("audio/")
            media_type = "video" if is_video else ("audio" if is_audio else "image")

            return {
                "mediaType": media_type,
                "fileUrl": resource_url,
                "compressedVideoUrl": "",
                "audioTrackUrl": resource_url if is_audio else "",
                "name": file_name,
                "size": len(binary_data),
                "status": "completed",
                "objectName": object_name,
                "tokenUsage": parse_res["data"].get("tokenUsage", 106),
                "url": resource_id
            }

        except Exception as e:
            print(f"[uploadMedia] Error: {e}")
            return None


def _split_system(messages: list) -> tuple:
    """(system prompt, resto). Solo los system iniciales forman el prompt; los de mitad de conversación
    (Claude Code manda ahí la salida de hooks) se quedan en su sitio del historial.
    Antes se sacaban todos y el último pisaba al real: conversación nueva sin el system prompt de
    Claude Code, y en continuación el hook nunca llegaba."""
    i = 0
    while i < len(messages) and messages[i].role == "system":
        i += 1
    texts = []
    for msg in messages[:i]:
        content = msg.content or ""
        if isinstance(content, list):
            content = " ".join(item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text")
        texts.append(str(content).strip())
    return "\n\n".join(t for t in texts if t), list(messages[i:])


def build_query_from_messages(
    messages: list,
    tools: list = None,
    passthrough: bool = False,
    continuation: bool = False,
    no_truncate: bool = False,
    since: int = None,
    model: str = "",
) -> str:
    """从消息列表构建查询字符串。

    格式：系统消息（含工具提示词）→ 对话历史。
    MiMo API 没有 system/user 角色分离，query 是纯文本拼接。
    工具提示词嵌入 system 消息一次，不再每轮重复注入。
    无 system 消息但有 tools 时自动补 system。
    passthrough=True 时跳过 MiMoML 格式说明书，直接嵌入原始工具定义。

    continuation=True 时只发最小 MiMoML 规则（有 tools 时）+ 最后一条 user 消息 / 工具结果，
    跳过历史对话（MiMo 服务端通过 conversationId 已有上下文）。
    """
    from .tool_call import build_tool_prompt

    query_parts = []
    # non_system_msgs 仍含对话中段的 system（hook 输出），按原位渲染为 "system: ..."
    system_text, non_system_msgs = _split_system(messages)
    calls = _tool_calls_by_id(messages)

    # continuation 模式：默认只取最后一条 user 消息
    # （MiMo 服务端通过 conversationId 已有上下文）
    # 尾部带工具回传时只发 tool 结果：模型自己记得刚发的调用，
    # 重发 user 问题会被当成"用户重复提问"→ 拿不到结果就循环重调工具（RikkaHub 实测）
    # 只发上次 assistant 之后的新消息（尾部工具结果 / 新问题）。曾取全历史所有 role=tool：
    # 工具用过一次后，用户的新问题被丢、旧工具结果每轮重发（Claude Code 实测）
    # since = hasta dónde guardó MiMo (session_store.get_saved_upto): manda todo lo que le falta, incluido un turno
    # cortado en una llamada nativa (MiMo no lo guardó). >= len = reintento idéntico → heurística de abajo.
    if continuation and since is not None and 0 <= since < len(non_system_msgs):
        non_system_msgs = non_system_msgs[since:]
    elif continuation and non_system_msgs:
        last_asst = max((i for i, m in enumerate(non_system_msgs) if m.role == "assistant"), default=-1)
        tail = non_system_msgs[last_asst + 1:] if last_asst >= 0 else []
        if tail:
            non_system_msgs = tail
        else:
            last_user = None
            for msg in reversed(non_system_msgs):
                if msg.role == "user":
                    last_user = msg
                    break
            if last_user:
                non_system_msgs = [last_user]

    for msg in non_system_msgs:
        role = msg.role
        content = msg.content or ""

        if isinstance(content, list):
            text_parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text_parts.append(item.get("text", ""))
            content = " ".join(text_parts)

        if hasattr(msg, 'tool_calls') and msg.tool_calls:
            content = _serialize_tool_calls(msg.tool_calls)

        if role == "tool":
            tool_call_id = getattr(msg, 'tool_call_id', '') or ''
            name, args = calls.get(tool_call_id, ("", ""))
            content = _format_tool_result(content, tool_call_id, getattr(msg, 'name', '') or name, args)

        query_parts.append(f"{role}: {content}")

    # 续接：上游 conversationId 里已有 system + tools JSON，不重发。
    # Claude Code 的 system+工具定义约 1.2MB，每轮重发进同一会话 2-3 轮就撑爆 1M 上下文；只重申最小规则
    if continuation:
        from .tool_call import MIMOML_RULES
        system_text = MIMOML_RULES if tools else ""
    # 工具提示词嵌入 system 消息（新会话一次）
    elif tools:
        tool_prompt = build_tool_prompt(tools, passthrough=passthrough)
        if tool_prompt:
            if system_text:
                system_text = system_text + "\n\n" + tool_prompt
            else:
                system_text = tool_prompt

    # system 消息插入最前面
    if system_text:
        query_parts.insert(0, f"system: {system_text}")

    full_query = "\n".join(query_parts)

    # === 长度保护：v2.5/v2.5-pro 上下文窗口 1M，实测单条 query 1M 字符仍 200（无 ~100KB 硬限）；
    # 老模型（v2-flash 等）若服务端拒长文本，可调小 MIMO_MAX_QUERY_CHARS 环境变量覆盖。
    # continuation 模式下只发增量，通常远低于限制。
    # 非 continuation 模式下采用滑动窗口：保留 system，从尾部裁剪历史。
    MAX_QUERY_CHARS = max_query_chars(model)
    if not no_truncate and len(full_query) > MAX_QUERY_CHARS:
        system_prefix = ""
        history_parts = query_parts
        if system_text:
            system_prefix = f"system: {system_text}\n"
            history_parts = query_parts[1:]  # 去掉 system 行

        kept = []
        used = len(system_prefix)
        for part in reversed(history_parts):
            part_len = len(part) + 1  # +1 是换行符
            if used + part_len > MAX_QUERY_CHARS and kept:
                break
            kept.insert(0, part)
            used += part_len

        full_query = system_prefix + "\n".join(kept)
        print(
            f"[QueryGuard] MiMo query exceeded {MAX_QUERY_CHARS} chars, "
            f"kept system + last {len(kept)} history parts "
            f"(final {len(full_query)} chars). Older history was truncated."
        )

    return full_query


def build_chunked_queries(
    messages: list,
    tools: list = None,
    passthrough: bool = False,
    saved_out: list = None,
    model: str = "",
    rules: bool = None,
) -> list:
    """当全量 query 超限时，按消息边界拆分成多个 chunk。

    saved_out: si se pasa una lista, se le añade cuántos mensajes (tras el system inicial) quedan enteros en los
    chunks previos al último. MiMo guarda esos chunks (se leen hasta el final) aunque el último se corte.
    model: el tope depende del modelo (max_query_chars).
    rules: MIMOML_RULES delante del último chunk. None = solo si hay tools y se parte; True = siempre.

    每个 chunk 包含 system + tools + 一部分历史消息，均在限制内。
    调用方按顺序发送 chunk，MiMo 通过 conversationId 累积上下文。
    最后一个 chunk 包含最新的 user 消息（触发模型回复）。

    Returns:
        [query_str, ...] — 如果不需要拆分则返回 [full_query]（单元素列表）
    """
    MAX_QUERY_CHARS = max_query_chars(model)

    from .tool_call import build_tool_prompt, MIMOML_RULES
    head = f"system: {MIMOML_RULES}\n" if (bool(tools) if rules is None else rules) else ""

    # 提取 system 和 tool prompt（non_system_msgs 仍含对话中段的 system）
    system_text, non_system_msgs = _split_system(messages)
    calls = _tool_calls_by_id(messages)

    if tools:
        tool_prompt = build_tool_prompt(tools, passthrough=passthrough)
        if tool_prompt:
            system_text = (system_text + "\n\n" + tool_prompt).strip() if system_text else tool_prompt

    system_prefix = f"system: {system_text}\n" if system_text else ""
    sys_len = len(system_prefix)

    # 先试整体构建（不做截断，让 build_chunked_queries 自己拆分）
    full_query = build_query_from_messages(messages, tools=tools, passthrough=passthrough, no_truncate=True)
    if len(full_query) + (len(head) if rules else 0) <= MAX_QUERY_CHARS:
        if saved_out is not None:
            saved_out.append(0)
        return [head + full_query] if rules else [full_query]

    # 需要拆分：把 non_system_msgs 转成 "role: content" 字符串列表
    msg_strs = []
    for msg in non_system_msgs:
        content = msg.content or ""
        if isinstance(content, list):
            text_parts = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"]
            content = " ".join(text_parts)
        if hasattr(msg, 'tool_calls') and msg.tool_calls:
            content = _serialize_tool_calls(msg.tool_calls)
        if msg.role == "tool":
            tool_call_id = getattr(msg, 'tool_call_id', '') or ''
            name, args = calls.get(tool_call_id, ("", ""))
            content = _format_tool_result(content, tool_call_id, getattr(msg, 'name', '') or name, args)
        msg_strs.append(f"{msg.role}: {content}")

    # 按消息边界拆分 — system prompt 只在第一个 chunk 注入
    # 后续 chunk 不带 system。Se reserva el sitio de head en todos: va delante del último y, sumado después de
    # llenarlo, lo sacaba del tope (MiMo rechaza la query). Solo si deja la mitad: un presupuesto ≤0 cuelga el bucle.
    available = MAX_QUERY_CHARS - 1 - (len(head) if len(head) < MAX_QUERY_CHARS // 2 else 0)
    chunks = []
    current_parts = []
    current_len = 0
    first_chunk = True
    suffix = "\n\n（内容未完，请不要回复，等待后续内容）"
    n_done = 0  # mensajes ya enteros en chunks previos

    # system 占一半以上预算时单独分段先发；否则首个 chunk 的 chunk_budget 可能 ≤0 → 下方 while 死循环吃光内存
    if sys_len + 1 > available // 2:
        step = available - len(suffix)
        for i in range(0, sys_len, step):
            chunks.append(system_prefix[i:i + step] + suffix)
        first_chunk = False

    for i, ms in enumerate(msg_strs):
        part_len = len(ms) + 1  # +1 for \n
        # 第一个 chunk 需要预留 system 空间
        chunk_available = available - (sys_len + 1 if first_chunk else 0)
        if part_len > chunk_available:
            # 单条消息本身就超限 → 按字符拆成多段
            if current_parts:
                prefix = system_prefix if first_chunk else ""
                chunks.append(prefix + "\n".join(current_parts) + suffix)
                first_chunk = False
                n_done = i
                current_parts = []
                current_len = 0
            # 拆分这条超长消息
            role_prefix = ms.split(": ", 1)[0] + ": " if ": " in ms else ""
            body = ms[len(role_prefix):]
            chunk_budget = chunk_available - len(role_prefix) - len(suffix) - 1
            pos = 0
            while pos < len(body):
                segment = body[pos:pos + chunk_budget]
                if pos + chunk_budget < len(body):
                    # 非最后一段，加提示让模型不要回复
                    prefix = system_prefix if first_chunk else ""
                    chunks.append(prefix + role_prefix + segment + suffix)
                    first_chunk = False
                else:
                    # 最后一段，正常发送
                    current_parts.append(role_prefix + segment)
                    current_len = len(role_prefix) + len(segment) + 1
                pos += chunk_budget
        elif current_parts and current_len + part_len > chunk_available:
            # 当前 chunk 满了，保存并开始新 chunk。也带 suffix：没有的话模型会回答这段半截上下文
            # （带工具时常是原生调用 → 上游内置通道失败、模型反复重试，预热一段就几十秒）
            prefix = system_prefix if first_chunk else ""
            chunks.append(prefix + "\n".join(current_parts) + suffix)
            first_chunk = False
            n_done = i
            current_parts = [ms]
            current_len = part_len
        else:
            current_parts.append(ms)
            current_len += part_len

    if current_parts:
        prefix = system_prefix if first_chunk else ""
        chunks.append(prefix + "\n".join(current_parts))

    final = [c for c in chunks if c.strip()]
    if saved_out is not None:
        saved_out.append(n_done)
    if head and (rules or len(final) > 1):
        final[-1] = head + final[-1]
    print(f"[QueryGuard] Query split into {len(final)} chunks: {[len(c) for c in final]} chars")
    return final
