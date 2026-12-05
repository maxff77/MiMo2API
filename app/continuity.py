"""Conversation continuity — qué se le manda a MiMo en el siguiente turno.

ADR-0001: una sola costura para todas las rutas. La ruta llama a next_query() y ejecuta el
Plan devuelto; nunca arma la decisión ella misma. session_store y los builders de query de
utils son implementación detrás de la costura, no interfaz pública de las rutas.

El módulo no hace HTTP ni streaming: la compresión (que sí llama a la API) entra por el
callback `compress` que la ruta provee — el módulo decide cuándo, la ruta decide cómo.
"""

import os
from dataclasses import dataclass, field
from typing import Any, Optional

from .config import config_manager
from .context_compressor import should_compress
from .session_store import (
    get_or_create_session,
    update_fingerprint,
    get_saved_upto,
    BROKEN,
)
from .utils import build_query_from_messages, build_chunked_queries, _split_system


@dataclass
class Plan:
    """Qué ejecutar en este turno: todo lo que antes se armaba inline en la ruta.

    account=None → no hay cuenta disponible; la ruta responde 503 sin hacer nada más.
    """

    account: Any = None
    conversation_id: str = ""
    is_new: bool = False
    messages: list = field(default_factory=list)   # tras la compresión: lo que se registra en debug
    chunks: list = field(default_factory=list)     # warmups + query final (la última)
    full: bool = True                              # True → reenviar todo; False → solo desde saved
    saved: Any = None                              # saved_upto leído (None | int | "legacy")
    compressed: bool = False                       # índices del cliente ya no aplican
    base: int = 0                                  # offset de saved_upto dentro de chunks rearmados
    covered: list = field(default_factory=list)    # mensajes enteros en los chunks previos al último
    saved_mark: int = 0                            # saved_upto al guardar el turno (n_hist + 1)

    @property
    def query(self) -> str:
        return self.chunks[-1]

    @property
    def warmups(self) -> int:
        return len(self.chunks) - 1

    def after_warmup_mark(self, warm_ok: bool):
        """saved_upto a grabar tras enviar los warmups.

        warmup fallido o historial comprimido: no se sabe qué guardó MiMo → conversación descartada (BROKEN).
        """
        return self.base + self.covered[0] if warm_ok and not self.compressed else BROKEN


async def next_query(
    messages: list,
    model: str,
    tools: Optional[list],
    client_session: Optional[str],
    compress=None,
    passthrough: bool = False,
) -> Plan:
    """Decisión de conversation continuity para este turno.

    Args:
        messages: OpenAIMessage del cliente, tal cual los mandó (índices pre-compresión).
        model: modelo MiMo (ya resuelto).
        tools: definiciones de herramientas OpenAI o None.
        client_session: X-Claude-Code-Session-Id (o None para otros clientes).
        compress: callback async (messages, account) -> messages que aplica la política de
            compresión de la ruta. Se invoca solo si toca comprimir (full + umbral); si es
            None no se comprime.
        passthrough: embeber las definiciones de herramientas crudas (política OpenAI;
            Anthropic nunca lo usa).

    Returns:
        Plan con la cuenta, la conversación, los chunks y las marcas a grabar tras ejecutar.
    """
    # ── 获取账号：续接会话必须用会话所属账号 ──
    account = config_manager.get_account_for(messages, model, client_session)
    if account is None:
        return Plan(account=None)

    # ── 会话管理 ──
    conversation_id, is_new = get_or_create_session(account.user_id, messages, model, client_session)
    # 新会话指纹为空且永不匹配：不写的话 Claude Code 每轮都开新会话（全量重发 + warmups）
    update_fingerprint(account.user_id, conversation_id, messages)

    # MiMo solo guarda un turno si su stream se lee hasta el final; el proxy lo corta en cada llamada nativa y ese
    # turno se pierde entero. Se manda lo que MiMo no tiene: todo si la conversación está vacía (nueva, o con su
    # primer turno cortado), si no desde saved_upto. Sin esto el modelo olvidaba la tarea (Claude Code real).
    n_hist = len(_split_system(messages)[1])  # antes de comprimir: índices como los manda el cliente
    saved = None if is_new else get_saved_upto(account.user_id, conversation_id)
    full = saved is None

    compressed = False
    if full and should_compress(messages):
        compressed = True  # los índices ya no son los del cliente → no se puede llevar saved_upto
        if compress is not None:
            messages = await compress(messages, account)

    # Los chunks previos al último (warmups) se leen hasta el final → MiMo los guarda aunque el último se corte.
    # covered = mensajes que quedan enteros en ellos; desde ahí sigue el turno siguiente, en esta misma conversación.
    # Antes una conversación con warmups se abandonaba → cada turno abría otra y repetía warmups: 2-3 generaciones
    # y ~150-200K caracteres por turno en vez de 1 (réplica de una sesión real de 32 turnos: 73 generaciones, 5,2M).
    covered, base = [], 0
    if full:
        chunks = build_chunked_queries(messages, tools=tools, passthrough=passthrough, saved_out=covered)
    else:
        since = None if saved == "legacy" else saved
        chunks = [build_query_from_messages(messages, tools=tools, passthrough=passthrough,
                                            continuation=True, since=since,
                                            no_truncate=since is not None)]
        if since is not None and len(chunks[0]) > int(os.getenv("MIMO_MAX_QUERY_CHARS", "102000")):
            # lo pendiente desde saved_upto ya no cabe en una query: los warmups lo guardan y el turno sigue ligero
            from .tool_call import MIMOML_RULES
            base = since
            chunks = build_chunked_queries(_split_system(messages)[1][since:], saved_out=covered)
            if tools:
                chunks[-1] = f"system: {MIMOML_RULES}\n" + chunks[-1]

    return Plan(
        account=account,
        conversation_id=conversation_id,
        is_new=is_new,
        messages=messages,
        chunks=chunks,
        full=full,
        saved=saved,
        compressed=compressed,
        base=base,
        covered=covered,
        saved_mark=n_hist + 1,  # + la respuesta del modelo
    )
