"""会话管理 — 消息指纹续接 MiMo conversationId

通过 SHA256 指纹检测消息连续性，复用 MiMo 后端会话，
避免每次都生成新 conversationId 导致上下文丢失。

参考实现：
  GoblinHonest/mimo2api_mimoapi — session.ts / session-marker.ts
  (https://github.com/GoblinHonest/mimo2api_mimoapi)
"""

import json
import hashlib
import time
import uuid
from pathlib import Path

SESSION_FILE = Path(__file__).parent.parent / "sessions.json"

# token 超限后强制清屏（MiMo 上下文 ~128K，留余量）
TOKEN_THRESHOLD = 150000
# 会话 7 天过期
SESSION_TTL = 3 * 86400
# 每个账号最多保留的会话数
MAX_SESSIONS_PER_ACCOUNT = 20
# saved_upto: conversación con warmups guardados pero el turno final cortado → no se reutiliza
BROKEN = -1
# Prompts fijos de las peticiones auxiliares de Claude Code 2.1.337 (sacados del binario): away_summary, agent_summary
CLAUDE_CODE_AUX_PROMPTS = ("The user stepped away and is coming back. Recap",
                           "Describe your most recent action in 3-5 words")


def _load() -> dict:
    if not SESSION_FILE.exists():
        return {}
    try:
        return json.loads(SESSION_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save(data: dict) -> None:
    SESSION_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def _content_text(content) -> str:
    """Claude Code manda el último mensaje como lista de bloques (para colgarle cache_control) y, en el request
    siguiente, el mismo mensaje como texto plano. Con str(content) la huella cambiaba: tras cada mensaje corto
    respondido con una herramienta se abría otra conversación con todo reenviado (sesión real, 3-4 min por turno)."""
    if isinstance(content, list) and content and all(isinstance(b, dict) and b.get('type') == 'text' for b in content):
        return "".join(b.get('text') or '' for b in content)
    return str(content)


def _fingerprint(messages: list) -> str:
    """计算消息列表的 SHA256 指纹。

    只取最后 5 条非 system 消息，每条消息截断到前 200 字符。
    与 GoblinHonest 的 calculateMessageFingerprint 策略一致。
    """
    non_sys = [m for m in messages if getattr(m, 'role', '') != 'system']
    recent = non_sys[-5:]
    if not recent:
        return ''
    content = json.dumps([
        {
            "role": getattr(m, 'role', ''),
            "content": _content_text(getattr(m, 'content', ''))[:200],
        }
        for m in recent
    ], sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()


def _is_continuation(messages: list, stored_fingerprint: str) -> int:
    """检查当前消息列表是否是存储在 fingerprint 中的会话的延续。

    策略（与 GoblinHonest 的 isMessageContinuation 一致）：
    从最长 slice 开始往前查找，看是否有一段消息的指纹匹配存储的指纹。
    """
    if not stored_fingerprint:
        return False

    non_sys = [m for m in messages if getattr(m, 'role', '') != 'system']
    # 只有 1 条非 system 消息 → 新对话
    if len(non_sys) < 2:
        return False

    for i in range(len(non_sys), 0, -1):
        slice_msgs = (
            [m for m in messages if getattr(m, 'role', '') == 'system']
            + non_sys[:i]
        )
        slice_fp = _fingerprint(slice_msgs)
        if slice_fp == stored_fingerprint:
            return i  # 匹配的消息条数：越长越具体

    return 0


def _anchor(messages: list, saved):
    """[huella de hist[:saved_upto], saved_upto]: lo que MiMo ya tiene guardado de este request.

    Esc y reescribir cambia el último mensaje: la huella del request entero deja de ser prefijo del siguiente y se
    abría conversación nueva con todo reenviado (4 trozos previos, 352 s y falló: sesión real 15:51). Lo guardado
    sí sigue siendo prefijo. Vale mientras saved_upto no cambie: si MiMo guardó el turno que el cliente descartó,
    seguir ahí le mostraría al modelo un turno que ya no existe."""
    hist = messages[next((i for i, m in enumerate(messages) if getattr(m, 'role', '') != 'system'), len(messages)):]
    if not isinstance(saved, int) or not 0 < saved <= len(hist):  # mismos índices que _split_system / saved_upto
        return None
    return [_fingerprint(hist[:saved]), saved]


def _best_match(sessions: list, messages: list, model: str, client_session: str = None) -> tuple:
    """(session, (匹配条数, last_used), por_anchor) or (None, None, False).

    同一个开场消息（比如重复跑同一个 /命令）会留下多条同指纹会话：取匹配最长的，平局取最近用过的。
    曾取列表里第一条 → 第二轮接进最旧的会话，里面是别的会话的失败记录（Claude Code 实测）
    """
    best, best_key, best_anchor = None, None, False
    for s in sessions:
        if s.get('model') != model or not s.get('fingerprint'):
            continue
        if s.get('client_session') != client_session:
            # La huella mira 200 caracteres por mensaje y el 1º de toda sesión de Claude Code empieza igual
            # (el CLAUDE.md): sin esto un turno nuevo se metió en la conversación de otra sesión de ayer.
            continue
        if s.get('saved_upto') == BROKEN:
            continue  # MiMo guardó solo los warmups de un turno cortado: reenviar todo ahí duplicaría system+tools
        if s.get('prompt_tokens', 0) > TOKEN_THRESHOLD:
            continue  # 超限 → 清屏，不再复用
        if time.time() - s.get('last_used', 0) >= SESSION_TTL:
            continue
        n = _is_continuation(messages, s['fingerprint'])
        anchor = s.get('anchor')
        by_anchor = not n and bool(anchor) and anchor[1] == s.get('saved_upto')
        if by_anchor:
            n = _is_continuation(messages, anchor[0])
        if n and (best_key is None or (n, s.get('last_used', 0)) > best_key):
            best, best_key, best_anchor = s, (n, s.get('last_used', 0)), by_anchor
    return best, best_key, best_anchor


def find_account(messages: list, model: str, client_session: str = None):
    """Which account's MiMo conversation these messages continue (user_id), or None.

    conversationId 属于某个账号，续接只发增量：轮询换号会把同一对话拆到两个 MiMo 会话，
    各自缺对方的轮次（用户的回答进了 A，下一个 tool_result 进了 B → 模型一直“等你回答”，Claude Code 实测）。
    """
    found, found_key = None, None
    for key, sessions in _load().items():
        _, k, _ = _best_match(sessions, messages, model, client_session)
        if k and (found_key is None or k > found_key):
            found, found_key = key.removeprefix("account_"), k
    return found


def get_or_create_session(
    account_id: str,
    messages: list,
    model: str = "mimo-v2.5-pro",
    client_session: str = None,
) -> tuple:
    """获取或创建会话。client_session = X-Claude-Code-Session-Id (o None para otros clientes).

    Args:
        account_id: 账号标识（如 user_id）
        messages: 当前请求的消息列表
        model: 模型名

    Returns:
        (conversation_id: str, is_new: bool)
        - conversation_id: MiMo 会话 ID（复用或新建）
        - is_new: True=新建会话, False=复用了现有会话
    """
    db = _load()
    key = f"account_{account_id}"
    sessions = db.get(key, [])
    current_fp = _fingerprint(messages)

    if not current_fp:
        # 空消息 → 全新的会话
        return _create_new(key, model, sessions, db, client_session)

    now = time.time()

    # 清理过期会话
    sessions = [s for s in sessions if now - s.get('last_used', 0) < SESSION_TTL]

    best, key_, by_anchor = _best_match(sessions, messages, model, client_session)
    tail = [m for m in messages if getattr(m, 'role', '') != 'system'][key_[0]:] if best else []
    aux = bool(tail) and _content_text(getattr(tail[-1], 'content', '')).startswith(CLAUDE_CODE_AUX_PROMPTS)
    if tail and (aux or not by_anchor and not any(getattr(m, 'role', '') == 'assistant' for m in tail)):
        # Fork, no turno: un turno real trae la respuesta anterior del modelo antes de lo nuevo; un fork solo cuelga
        # un mensaje de usuario a lo ya enviado (Claude Code: "Describe your most recent action in 3-5 words" a un
        # subagente, querySource agent_summary), o es el resumen al volver de una pausa (away_summary, que sí trae
        # la respuesta del modelo). Entraba en la conversación, le cambiaba la huella y el siguiente turno real abría
        # otra con todo reenviado. Va a una conversación desechable que no se registra.
        return uuid.uuid4().hex[:32], True
    if best:
        # 复用会话：更新指纹和最后使用时间
        best['fingerprint'] = current_fp
        best['anchor'] = _anchor(messages, best.get('saved_upto'))
        best['last_used'] = now
        _save({**db, key: sessions})
        return best['conversation_id'], False

    # 没有匹配的会话 → 创建新会话
    return _create_new(key, model, sessions, db, client_session)


def _create_new(key: str, model: str, sessions: list, db: dict, client_session: str = None) -> tuple:
    """创建新会话并持久化。"""
    now = time.time()
    conv_id = uuid.uuid4().hex[:32]
    current_fp = ''  # 空指纹，首次使用时由 update_tokens 更新

    sessions.append({
        'conversation_id': conv_id,
        'fingerprint': current_fp,
        'prompt_tokens': 0,
        'saved_upto': None,  # nada guardado todavía en MiMo (ver get_saved_upto)
        'client_session': client_session,
        'model': model,
        'created': now,
        'last_used': now,
    })

    # 限制每个账号的会话数
    if len(sessions) > MAX_SESSIONS_PER_ACCOUNT:
        sessions = sessions[-MAX_SESSIONS_PER_ACCOUNT:]

    _save({**db, key: sessions})
    return conv_id, True


def update_fingerprint(account_id: str, conversation_id: str, messages: list) -> None:
    """首次响应后用真正的消息指纹更新会话。"""
    db = _load()
    key = f"account_{account_id}"
    sessions = db.get(key, [])
    fp = _fingerprint(messages)
    if not fp:
        return
    for s in sessions:
        if s['conversation_id'] == conversation_id:
            if not s.get('fingerprint'):
                s['fingerprint'] = fp
            break
    _save({**db, key: sessions})


def update_tokens(account_id: str, conversation_id: str, prompt_tokens: int) -> None:
    """记录会话的上下文 token 峰值。

    上游返回的 prompt_tokens 是「本次请求的完整上下文长度」（已含历史），并非增量；
    累加会随轮次线性放大，导致真实上下文远未达上限就触碰 TOKEN_THRESHOLD 而清屏
    重建会话、丢失多轮上下文。这里取峰值。
    """
    if not prompt_tokens:
        return
    db = _load()
    key = f"account_{account_id}"
    sessions = db.get(key, [])
    for s in sessions:
        if s['conversation_id'] == conversation_id:
            s['prompt_tokens'] = max(s.get('prompt_tokens', 0), prompt_tokens)
            s['last_used'] = time.time()
            break
    _save({**db, key: sessions})


def get_expired_sessions(account_id: str = None, ttl: int = SESSION_TTL) -> list:
    """获取过期的会话列表。

    Args:
        account_id: None=所有账号, str=指定账号
        ttl: 多少秒未使用算过期

    Returns:
        [(account_label, conversation_id, model, days_ago), ...]
    """
    db = _load()
    now = time.time()
    expired = []

    keys = [f"account_{account_id}"] if account_id else list(db.keys())
    for key in keys:
        if not key.startswith("account_"):
            continue
        account_label = key[8:]  # strip "account_" prefix
        for s in db.get(key, []):
            age = now - s.get("last_used", s.get("created", now))
            if age > ttl:
                expired.append((
                    account_label,
                    s["conversation_id"],
                    s.get("model", ""),
                    round(age / 86400, 1),
                ))

    return expired


def remove_session(account_id: str, conversation_id: str) -> None:
    """从存储中移除指定会话。"""
    db = _load()
    key = f"account_{account_id}"
    sessions = db.get(key, [])
    db[key] = [s for s in sessions if s.get("conversation_id") != conversation_id]
    _save(db)


def get_saved_upto(account_id: str, conversation_id: str):
    """Hasta qué mensaje (índice tras el system inicial) tiene MiMo guardada esta conversación.

    None = nada guardado (conversación vacía): hay que mandar todo. int = mandar desde ahí.
    "legacy" = sesión de antes de este campo: se usa la heurística vieja (lo que va tras el último assistant).
    MiMo solo guarda un turno si su stream se lee hasta el final; el proxy lo corta en cada llamada nativa del
    modelo, y ese turno se pierde entero (la pregunta y la llamada). Sin esto el modelo olvidaba la tarea.
    """
    for s in _load().get(f"account_{account_id}", []):
        if s['conversation_id'] == conversation_id:
            return s.get('saved_upto', "legacy")
    return None


def set_saved_upto(account_id: str, conversation_id: str, value) -> None:
    db = _load()
    for s in db.get(f"account_{account_id}", []):
        if s['conversation_id'] == conversation_id:
            s['saved_upto'] = value
            _save(db)
            return
