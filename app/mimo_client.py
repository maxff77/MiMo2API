"""Mimo API客户端"""

import json
import os
import uuid
import httpx
import asyncio
import time
import traceback
from typing import Optional, Tuple, AsyncIterator
from .config import MimoAccount
from .debug_log import log as _dbg, summarize as _summarize

# ─── 重试配置 ─────────────────────────────────────────────
MAX_RETRIES = 3
# 401 = cookie caducada; 451/461 = cuenta bloqueada por MiMo (temporal/permanente, "永久封禁"). Con cualquiera la
# cuenta deja de servir: fuera del pool. Antes solo 401 → una cuenta bloqueada seguía recibiendo su conversación
# (afinidad de cuenta) y Claude Code reintentó 110 veces en 9 h sin respuesta (sesión real).
DEAD_ACCOUNT_STATUS = (401, 451, 461)
RETRY_BASE_DELAY = 1.0
# 429 {"code":4004,"msg":"今日 Token 额度已达上限，次日 0 点（UTC+8）恢复"} = cupo diario de tokens de ESA cuenta para ESE
# modelo (6 dic: la …5550 sin cupo de ultra y con flash; las otras 6 con cupo de ultra). Sin esto la conversación seguía
# en su cuenta dueña y Claude Code reintentaba 300 veces contra el mismo 429 hasta la medianoche china.
QUOTA_OUT: dict = {}  # (user_id, model) → epoch en que vuelve el cupo (0:00 UTC+8); ponytail: en memoria, un reinicio lo olvida


def quota_out(account, model: str) -> bool:
    return QUOTA_OUT.get((account.user_id, model), 0) > time.time()


def _note_quota(account, model: str, e) -> None:
    if e.status_code == 429 and "额度已达上限" in (e.response_body or ""):
        day = 86400
        QUOTA_OUT[(account.user_id, model)] = ((time.time() + 8 * 3600) // day + 1) * day - 8 * 3600
RETRY_MAX_DELAY = 10.0


THINK_OPEN = "<think>"
THINK_CLOSE = "</think>"


async def stream_chat(client, query, thinking, model, multi_medias=None,
                      conversation_id=None, reasoning_effort=None, tool_names=None):
    """stream_api 的兼容层：把 v3 的 reasoning 增量折成 <think> 标签。

    routes / anthropic_routes 各端点仍按标签解析思考块，这里只做协议形状转换，
    正文、usage、citations 原样透传。
    给了 tool_names 时：模型在思考里发的原生调用（上游 toolCalls 事件）就是真调用 → 产出
    {"type":"tool_calls"} 后停止读上游。不停的话上游拿自家内置工具执行它 → "工具调用失败"，
    模型反复重试（实测一轮 10 次 / 60 s 以上）。

    最后一项是标记（没有 content，各消费方都会跳过）：
      {"type":"turn_cut"}   在原生调用处断开 → MiMo 不保存这一轮（问题和调用都丢，实测）
      {"type":"turn_saved"} 上游读到结尾 → MiMo 已保存这一轮
    路由据此记录会话里 MiMo 真正存到哪一条消息，下一轮补发缺的部分（session_store.saved_upto）。
    """
    in_think = False
    async for item in client.stream_api(
        query, thinking, model, multi_medias,
        conversation_id=conversation_id, reasoning_effort=reasoning_effort,
    ):
        kind = item.get("type")
        if kind == "tool_calls":
            from .tool_call import _resolve_tool_name
            calls = []
            for c in item["calls"] if tool_names else []:
                name = _resolve_tool_name(c["function"]["name"], tool_names)
                if name:
                    calls.append({**c, "function": {**c["function"], "name": name}})
            if not calls:
                continue  # 上游自家工具（搜索等）
            if in_think:
                yield {"type": "text", "content": THINK_CLOSE}
            yield {"type": "tool_calls", "calls": calls}
            yield {"type": "turn_cut"}
            return
        if kind == "reasoning":
            piece = item.get("content") or ""
            if not piece:
                continue
            if not in_think:
                in_think = True
                piece = THINK_OPEN + piece
            yield {"type": "text", "content": piece}
            continue
        if kind == "text":
            piece = item.get("content") or ""
            if not piece:
                continue
            if in_think:
                in_think = False
                piece = THINK_CLOSE + piece
            yield {"type": "text", "content": piece}
            continue
        yield item
    if in_think:
        yield {"type": "text", "content": THINK_CLOSE}
    yield {"type": "turn_saved"}


async def send_warmup(client, query: str, model: str, conv_id: str, tries: int = 3) -> None:
    """Manda un trozo previo y lo lee hasta el final: solo así MiMo lo guarda.

    A veces el modelo ignora el "no respondas" y llama herramientas (las definiciones van en el trozo); el canal
    interno de MiMo las falla y el modelo reintenta: 93 s y 16 llamadas medidos en un solo trozo. Al primer
    toolCall se corta y se repite: un turno cortado no deja nada guardado, así que repetir no duplica.
    Vive aquí (no en la ruta) para que Anthropic y OpenAI lo compartan sin import circular.
    """
    for _ in range(tries):
        cut = False
        async for item in client.stream_api(query, False, model, conversation_id=conv_id):
            if item.get("type") == "tool_calls":
                cut = True
                break
        if not cut:
            return
    raise RuntimeError(f"warmup: el modelo llamó herramientas en {tries} intentos")


def _event_error(payload) -> "MimoApiError":
    """Evento `error` del stream de MiMo. "请求量超限" = MiMo limita el modelo (5 dic: mimo-v2.6-flash en las 3 cuentas a
    la vez, mimo-v2.5-pro respondía): es un 429 que el cliente debe esperar, no un fallo del proxy."""
    body = json.dumps(payload, ensure_ascii=False)
    return MimoApiError(429 if "请求量超限" in body else 502, body)


class MimoApiError(Exception):
    """MiMo API上游错误，携带HTTP状态码和响应体"""
    def __init__(self, status_code: int, response_body: str):
        self.status_code = status_code
        self.response_body = response_body
        super().__init__(f"MiMo API error {status_code}: {response_body[:200]}")


def _use_fastchat(model: str) -> bool:
    """ultra 系模型只在 fastchat 网关可用（react/chat 对其回「模型名称错误」）。"""
    return "ultraspeed" in (model or "").lower()


class FastchatSplitter:
    """fastchat bot/chat 的 message.content 拆分器。

    实测协议（3 次采样一致）：``<think>\x00思考文本</think>\x00正文``。
    - NUL 前是 <think>（无斜杠）→ 其后进入思考段
    - NUL 前是 </think>（带斜杠）→ 其后进入正文段
    上游忽略 enableThinking，思考段总是下发；是否对外暴露由调用方按 thinking 旗标过滤。
    标记与 NUL 可能跨 chunk：尾部按分隔符前缀持有，输出时剥净残留标记。
    """

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self):
        self.mode = "text"
        self._buf = ""

    def feed(self, chunk: str) -> list:
        """喂入增量内容，返回 [(mode, text), ...]，mode ∈ {"reasoning","text"}。"""
        self._buf += chunk or ""
        out = []
        while True:
            i = self._buf.find("\x00")
            if i < 0:
                break
            head, self._buf = self._buf[:i], self._buf[i + 1:]
            prev_mode = self.mode
            if head.endswith(self._CLOSE):
                self.mode = "text"
                head = head[: -len(self._CLOSE)]
            elif head.endswith(self._OPEN):
                self.mode = "reasoning"
                head = head[: -len(self._OPEN)]
            head = self._clean(head)
            if head:
                out.append((prev_mode, head))
        # 无 NUL：持有尾部可能的分隔符前缀（标记或 NUL 跨 chunk）
        hold = 0
        for tag in (self._OPEN, self._CLOSE):
            for k in range(len(tag), 0, -1):
                if self._buf.endswith(tag[:k]):
                    hold = max(hold, k)
                    break
        if hold:
            text, self._buf = self._buf[:-hold], self._buf[-hold:]
        else:
            text, self._buf = self._buf, ""
        text = self._clean(text)
        if text:
            out.append((self.mode, text))
        return out

    def flush(self) -> list:
        """流结束：吐出持有缓冲（剥标记后）。"""
        out = []
        if self._buf:
            text = self._clean(self._buf)
            self._buf = ""
            if text:
                out.append((self.mode, text))
        return out

    @classmethod
    def _clean(cls, text: str) -> str:
        return text.replace(cls._OPEN, "").replace(cls._CLOSE, "").replace("\x00", "")


class MimoClient:
    """Mimo API客户端"""

    # v3 协议（2026-10 起唯一可用）。旧 /open-apis/bot/chat 固定回 event:error
    # {"type":"text","content":"平台升级啦，请「刷新页面」畅享更好的体验！"}，不再产生任何回答。
    API_URL = "https://aistudio.xiaomimimo.com/open-apis/react/chat"
    LEGACY_API_URL = "https://aistudio.xiaomimimo.com/open-apis/bot/chat"
    # fastchat 网关（2026-11 起）：ultra 系模型独占，react/chat 对其回 event:error「模型名称错误」。
    # 请求体是老 bot/chat 形态（query + modelConfig + isEditedQuery），SSE 事件名与 react 相同。
    FASTCHAT_API_URL = "https://aistudio.xiaomimimo.com/fastchat/open-apis/bot/chat"
    # 主对话 HTTP 超时（秒）。默认 0 = 不限：思考+输出整条流纯透传，不设代理侧时限。
    # 需要保护时显式设 MIMO_CLIENT_TIMEOUT=600 等。
    _t = float(os.getenv("MIMO_CLIENT_TIMEOUT", "0") or "0")
    TIMEOUT = None if _t <= 0 else _t

    # MiMo API 原生 SSE 事件前缀（始终在 SSE #2 输出，独立于我们的工具定义）
    _MIMO_SSE_PREFIXES = {'webSearch', 'getTime', 'getTimeInfo', 'sessionSearch',
                          'imageSearch', 'fileSearch', 'getLocation', 'webExtract',
                          'getWeather', 'calculator'}

    def __init__(self, account: MimoAccount):
        self.account = account

    def _create_headers(self) -> dict:
        """创建请求头"""
        return {
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Origin": "https://aistudio.xiaomimimo.com",
            "Referer": "https://aistudio.xiaomimimo.com/",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
            "x-timezone": "Asia/Shanghai",
        }

    def _create_cookies(self) -> dict:
        """创建Cookies"""
        return {
            "serviceToken": self.account.service_token,
            "userId": self.account.user_id,
            "xiaomichatbot_ph": self.account.xiaomichatbot_ph,
        }

    def _create_request_body(self, query: str, thinking: bool, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, temperature: float = None, top_p: float = None, reasoning_effort: str = None, fastchat: bool = False) -> dict:
        """创建请求体。temperature/topP/reasoning_effort 仅在显式传入时带上；仅 thinking 且无档位时默认 high。
        fastchat=True 时按老 bot/chat 形态补 isEditedQuery 字段。"""
        model_config = {
            "enableThinking": thinking,
            "webSearchStatus": "disabled",
            "model": model,
        }
        if temperature is not None:
            model_config["temperature"] = temperature
        if top_p is not None:
            model_config["topP"] = top_p
        if reasoning_effort:
            model_config["reasoning_effort"] = reasoning_effort
        elif thinking:
            model_config["reasoning_effort"] = "high"
        body = {
            "msgId": uuid.uuid4().hex[:32],
            "conversationId": conversation_id or uuid.uuid4().hex[:32],
            "query": query,
            "modelConfig": model_config,
            "multiMedias": multi_medias or [],
            "attachments": attachments or []
        }
        if fastchat:
            body["isEditedQuery"] = False
        return body

    async def call_api(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None) -> Tuple[str, str, dict]:
        """调用Mimo API（非流式），带重试"""
        last_error = None
        for attempt in range(MAX_RETRIES):
            try:
                return await self._call_api_once(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort)
            except MimoApiError as e:
                last_error = e
                if e.status_code in DEAD_ACCOUNT_STATUS:
                    self.account.is_valid = False  # get_next_account / get_account_for la saltan
                _note_quota(self.account, model, e)
                if e.status_code in (403, 404, *DEAD_ACCOUNT_STATUS) or quota_out(self.account, model):
                    raise
                if attempt < MAX_RETRIES - 1:
                    delay = min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY)
                    print(f"[Retry] {attempt+1}/{MAX_RETRIES} failed ({e.status_code}), retry in {delay}s...")
                    await asyncio.sleep(delay)
            except Exception as e:
                last_error = e
                if attempt < MAX_RETRIES - 1:
                    delay = min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY)
                    print(f"[Retry] {attempt+1}/{MAX_RETRIES} failed ({e}), retry in {delay}s...")
                    await asyncio.sleep(delay)
        raise last_error

    async def _call_api_once(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None) -> Tuple[str, str, dict]:
        rec, t0, err = [], time.time(), None
        try:
            return await self._call_api_raw(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort, rec)
        except BaseException as e:
            err = repr(e)[:1000]
            raise
        finally:
            _dbg("up", kind="call", conv=conversation_id, acct=self.account.user_id, model=model,
                 secs=round(time.time() - t0, 1), error=err, query=query, **_summarize(rec, t0))

    async def _call_api_raw(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None, rec: list = None) -> Tuple[str, str, dict]:
        """
        调用Mimo API（非流式）单次执行

        Args:
            conversation_id: 复用现有 MiMo 会话 ID（None=新建）

        Returns:
            (content, think_content, usage)
        """
        fastchat = _use_fastchat(model)
        body = self._create_request_body(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort=reasoning_effort, fastchat=fastchat)

        async with httpx.AsyncClient(timeout=self.TIMEOUT) as client:
            response = await client.post(
                self.FASTCHAT_API_URL if fastchat else self.API_URL,
                params={"xiaomichatbot_ph": self.account.xiaomichatbot_ph},
                headers=self._create_headers(),
                cookies=self._create_cookies(),
                json=body
            )

            if rec is not None:
                rec.append(("_http", {"status": response.status_code}, time.time()))
            if response.status_code != 200:
                raise MimoApiError(response.status_code, response.text)

            content_parts = []
            think_parts = []
            citations = []
            usage = {"promptTokens": 0, "completionTokens": 0}
            splitter = FastchatSplitter() if fastchat else None

            async for event, payload in self._iter_events(response, rec):
                if event == "error":
                    raise _event_error(payload)
                if event == "message" and isinstance(payload, dict):
                    if fastchat:
                        for mode, text in self._fastchat_message(payload, splitter):
                            (think_parts if mode == "reasoning" else content_parts).append(text)
                    else:
                        think_parts.append(payload.get("reasoningContent") or "")
                        content_parts.append(payload.get("content") or "")
                elif event in ("search", "web_search"):
                    citations = self._search_results(payload) or citations
                elif isinstance(payload, dict) and "promptTokens" in payload:
                    usage = {
                        "promptTokens": payload.get("promptTokens", 0),
                        "completionTokens": payload.get("completionTokens", 0),
                        "totalTokens": payload.get("totalTokens", 0),
                        "nativeUsage": payload.get("nativeUsage", {}),
                    }

            if fastchat:
                for mode, text in self._fastchat_flush(splitter):
                    (think_parts if mode == "reasoning" else content_parts).append(text)

            # v3 把思考与正文分成两个字段；老式 <think> 标签仅作兜底
            full_content = "".join(content_parts).replace("\x00", "")
            think_content = "".join(think_parts).replace("\x00", "")
            if not think_content:
                full_content, think_content = self._parse_think_tags(full_content)

            return full_content, think_content, usage, citations

    @staticmethod
    def _fastchat_message(payload: dict, splitter: "FastchatSplitter"):
        """fastchat message → (mode, text) 序列。上游忽略 enableThinking 总会思考，思考段照常下发。"""
        ptype = payload.get("type")
        if ptype in ("thinking", "reasoning") or payload.get("reasoningContent"):
            yield "reasoning", payload.get("reasoningContent") or payload.get("content") or ""
            return
        for mode, text in splitter.feed(payload.get("content") or ""):
            if text:
                yield mode, text

    @staticmethod
    def _fastchat_flush(splitter: "FastchatSplitter"):
        """fastchat 流结束：吐出拆分器持有的尾部缓冲。"""
        for mode, text in splitter.flush():
            if text:
                yield mode, text

    @staticmethod
    def _search_results(payload) -> list:
        """从 web_search 事件里取检索结果列表（事件形状随上游而变，缺字段返回空）。

        上游形状：{"toolCalls":[{name,arguments}], "responses":[{id,name,responseData:"<json str>"}]}
        responseData 是 JSON 字符串，解析后为 [{url,title,summary,datePublished,...}]。
        """
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            return []
        for item in payload.get("responses") or []:
            raw = item.get("responseData") if isinstance(item, dict) else None
            if isinstance(raw, str) and raw.strip().startswith("["):
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, list):
                    return data
        return []

    @staticmethod
    async def _iter_events(response, rec=None):
        """解析 v3 SSE：`id:` / `event:` / `data:` 三段式，按事件名逐个产出。

        事件名：dialogId / message / usage / finish / search / error。
        `data:[DONE]` 直接结束；解析失败的行丢弃。
        """
        event = None
        async for line in response.aiter_lines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("event:"):
                event = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw:
                continue
            if raw == "[DONE]":
                return
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if rec is not None:
                rec.append((event or "message", payload, time.time()))
            yield (event or "message"), payload
            event = None

    async def stream_api(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None) -> AsyncIterator[dict]:
        rec, t0, err = [], time.time(), None
        try:
            async for item in self._stream_api_raw(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort, rec):
                yield item
        except BaseException as e:  # GeneratorExit = el llamador dejó de leer (p. ej. en la 1ª toolCall)
            err = repr(e)[:1000]
            if isinstance(e, MimoApiError):
                _note_quota(self.account, model, e)
            raise
        finally:
            _dbg("up", kind="stream", conv=conversation_id, acct=self.account.user_id, model=model,
                 secs=round(time.time() - t0, 1), error=err, query=query, **_summarize(rec, t0))

    async def _stream_api_raw(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None, rec: list = None) -> AsyncIterator[dict]:
        """
        调用Mimo API（流式，v3 协议）

        Yields:
            {"type":"text","content":...}      正文增量
            {"type":"reasoning","content":...} 思考增量（上游 reasoningContent）
            {"type":"usage", ...}              用量
            {"type":"citations","data":[...]}  搜索结果（webSearch 开启时）
        """
        fastchat = _use_fastchat(model)
        body = self._create_request_body(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort=reasoning_effort, fastchat=fastchat)

        async with httpx.AsyncClient(timeout=self.TIMEOUT) as client:
            async with client.stream(
                "POST",
                self.FASTCHAT_API_URL if fastchat else self.API_URL,
                params={"xiaomichatbot_ph": self.account.xiaomichatbot_ph},
                headers=self._create_headers(),
                cookies=self._create_cookies(),
                json=body
            ) as response:
                if rec is not None:
                    rec.append(("_http", {"status": response.status_code}, time.time()))
                if response.status_code != 200:
                    error_body = await response.aread()
                    if response.status_code in DEAD_ACCOUNT_STATUS:
                        self.account.is_valid = False
                    raise MimoApiError(response.status_code, error_body.decode(errors="replace"))

                splitter = FastchatSplitter() if fastchat else None

                async for event, payload in self._iter_events(response, rec):
                    if event == "error":
                        raise _event_error(payload)
                    if event == "message" and isinstance(payload, dict):
                        if fastchat:
                            for mode, text in self._fastchat_message(payload, splitter):
                                yield {"type": mode, "content": text}
                        else:
                            reasoning = payload.get("reasoningContent")
                            if reasoning:
                                yield {"type": "reasoning", "content": reasoning}
                            text = payload.get("content")
                            if text:
                                yield {"type": "text", "content": text}
                            if payload.get("toolCalls"):
                                yield {"type": "tool_calls", "calls": [
                                    {"id": c.get("id") or f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                                     "function": {"name": c.get("name", ""), "arguments": c.get("arguments") or "{}"}}
                                    for c in payload["toolCalls"]]}
                    elif event in ("search", "web_search"):
                        results = self._search_results(payload)
                        if results:
                            yield {"type": "citations", "data": results}
                    elif isinstance(payload, dict) and "promptTokens" in payload:
                        yield {"type": "usage", "promptTokens": payload.get("promptTokens", 0),
                               "completionTokens": payload.get("completionTokens", 0),
                               "totalTokens": payload.get("totalTokens", 0),
                               "nativeUsage": payload.get("nativeUsage", {})}

                if fastchat:
                    for mode, text in self._fastchat_flush(splitter):
                        yield {"type": mode, "content": text}

    @staticmethod
    def _parse_think_tags(text: str) -> Tuple[str, str]:
        """
        解析think标签

        Returns:
            (content, think_content)
        """
        start = text.find("<think>")
        if start == -1:
            return text, ""

        end = text.find("</think>")
        if end == -1:
            return text, ""

        think_content = text[start + 7:end]
        content = text[end + 8:]
        return content, think_content

    async def delete_conversations(self, conversation_ids: list) -> bool:
        """删除 MiMo 服务端对话记录。

        Args:
            conversation_ids: 要删除的 conversation_id 列表

        Returns:
            True 表示全部删除成功
        """
        if not conversation_ids:
            return True
        url = "https://aistudio.xiaomimimo.com/open-apis/chat/conversation/delete"
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    url,
                    params={"xiaomichatbot_ph": self.account.xiaomichatbot_ph},
                    headers=self._create_headers(),
                    cookies=self._create_cookies(),
                    json=conversation_ids,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("code") == 0
                print(f"[Cleanup] MiMo delete failed: HTTP {resp.status_code}")
                return False
        except Exception as e:
            print(f"[Cleanup] MiMo delete error: {e}")
            return False
