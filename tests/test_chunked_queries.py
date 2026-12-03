"""Regresión: system prompt más largo que MIMO_MAX_QUERY_CHARS colgaba build_chunked_queries
(chunk_budget negativo → while infinito → 40+ GB de RAM). Ejecutar: python tests/test_chunked_queries.py"""
import os
import signal
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MIMO_MAX_QUERY_CHARS"] = "1000"

from app.models import OpenAIMessage as M  # noqa: E402
from app.utils import build_chunked_queries  # noqa: E402


def _timeout(*_):
    raise AssertionError("build_chunked_queries no terminó en 2 s (bucle infinito)")


def test_system_longer_than_limit():
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(2)
    try:
        chunks = build_chunked_queries([M(role="system", content="S" * 2500), M(role="user", content="hola")])
    finally:
        signal.alarm(0)
    assert all(len(c) <= 1000 for c in chunks), [len(c) for c in chunks]
    assert "S" * 2500 in "".join(c.replace("\n\n（内容未完，请不要回复，等待后续内容）", "") for c in chunks).replace("system: ", "")
    assert chunks[-1].endswith("user: hola"), chunks[-1][-50:]


def test_long_user_message_still_splits():
    chunks = build_chunked_queries([M(role="system", content="sys"), M(role="user", content="U" * 3000)])
    assert all(len(c) <= 1000 for c in chunks), [len(c) for c in chunks]
    assert chunks[0].startswith("system: sys")


if __name__ == "__main__":
    test_long_user_message_still_splits()
    test_system_longer_than_limit()
    print("OK")
