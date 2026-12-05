---
title: "OpenAI parity step of conversation continuity: decisions before touching chat/completions"
author: Pedro
date: 2026-12-05
branch: fix/conversation-continuity
cost: { minutes: 80, tokens: 178837 }
id: l-9accaf65
scope: repo
status: active
src: agent
touches:
  - GLOSSARY.md
  - app/anthropic_routes.py
  - app/continuity.py
  - docs/adr/0001-conversation-continuity.md
  - app/config.py
  - app/debug_log.py
  - app/mimo_client.py
  - app/session_store.py
  - app/utils.py
  - tests/test_anthropic_session_continuation.py
---

## Decided
Step two of conversation continuity (OpenAI `/v1/chat/completions` → `next_query`) will:
- Add a `passthrough` parameter to `next_query` — the OpenAI route passes tools-passthrough mode to the query builders, Anthropic never uses it.
- Move the warmup sender out of the Anthropic route into the shared client module, so both routes import it without a routes ↔ anthropic_routes circular import.
- Drive the whole route through one `next_query()` call with a route-owned compression callback (same shape as Anthropic).
- Record `saved_upto` from `plan.after_warmup_mark(warm_ok)` after sending warmups, and from `plan.saved_mark` on the `turn_saved` stream event or after non-stream `call_api`.

The in-stream "正在压缩上下文" progress message goes away: compression now runs before the response starts. Accepted — the spec's parity list doesn't include it, and keeping it would mean building the plan inside the stream generator.

## Tried and ruled out
- Fixing only account + session selection in the OpenAI route and leaving its four inline chunking blocks: the spec explicitly rejects account+messages-only as partial parity.
- Importing the warmup sender from the Anthropic route into the OpenAI route: circular import (anthropic_routes already imports from routes).

## Watch out
- `stream_chat` already yields `turn_cut`/`turn_saved`, but `_stream_response` ignores both — until it consumes them the OpenAI side never records saved-marks and every turn resends full history.
- `chat_completions` takes a pydantic body (`OpenAIRequest`), not `Request`: the `x-claude-code-session-id` header must arrive as a `Header()` parameter, not `request.headers`.
- OpenAI compression gate was `conv_is_new and should_compress`; parity moves it to `full and should_compress` inside the module.
- Test seam for the new suite is the same as Anthropic's: real router + TestClient + fake streaming client + temp session file.

## In the code
- `app/continuity.py`: `next_query()`, `Plan` (add `passthrough` here).
- `app/routes.py`: `chat_completions`, `_stream_response` (drop `needs_compression`/`raw_*` params, consume `turn_saved`).
- `app/anthropic_routes.py`: `_send_warmup` moves to `app/mimo_client.py`.
- New tests: `tests/test_openai_session_continuation.py`, patterned on `tests/test_anthropic_session_continuation.py` (second turn reuses conversation, only unsaved messages sent, warmups recorded, dead account moves conversation on).
