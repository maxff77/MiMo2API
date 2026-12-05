"""MIMO_DEBUG_LOG=1 → logs/mimo_debug.jsonl: cada request entrante, la query que sube a MiMo, lo que MiMo
responde (razonamiento, texto, toolCalls, eventos) y lo que recibe el cliente. Apagado por defecto: guarda
conversaciones completas. Correlacionar por `conv` (conversationId) y `t`."""
import json
import os
import time
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "logs" / "mimo_debug.jsonl"
MAX_BYTES = 200 * 1024 * 1024


def on() -> bool:
    return os.getenv("MIMO_DEBUG_LOG", "") not in ("", "0")


def log(ev: str, **fields) -> None:
    if not on():
        return
    try:
        PATH.parent.mkdir(exist_ok=True)
        (PATH.parent / ".gitignore").exists() or (PATH.parent / ".gitignore").write_text("*\n")
        if PATH.exists() and PATH.stat().st_size > MAX_BYTES:
            PATH.replace(PATH.with_suffix(".old.jsonl"))  # ponytail: una sola rotación
        with PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}",
                                "ev": ev, **fields}, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass  # el log nunca tumba un request


def summarize(rec: list, t0: float) -> dict:
    """Eventos SSE crudos de MiMo [(evento, payload, t)] → razonamiento/texto/toolCalls concatenados + el resto,
    y cuánto tardaron los headers HTTP y el primer evento (para distinguir dónde se cuelga un stream)."""
    out = {"reasoning": "", "content": "", "tool_calls": [], "message_types": [], "other": [],
           "secs_headers": next((round(t - t0, 1) for ev, _, t in rec if ev == "_http"), None),
           "secs_first_event": next((round(t - t0, 1) for ev, _, t in rec if ev != "_http"), None)}
    for ev, p, _ in rec:
        if ev == "message" and isinstance(p, dict):
            out["reasoning"] += p.get("reasoningContent") or ""
            out["content"] += p.get("content") or ""
            out["tool_calls"] += p.get("toolCalls") or []
            mt = p.get("messageType")
            if mt not in out["message_types"]:
                out["message_types"].append(mt)
            if mt not in (None, "assistant") or set(p) - {"reasoningContent", "content", "toolCalls", "messageType"}:
                out["other"].append([ev, p])  # mensajes raros (tool del canal interno de MiMo, etc.) completos
        else:
            out["other"].append([ev, p])
    return out
