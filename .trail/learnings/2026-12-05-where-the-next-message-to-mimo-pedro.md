---
title: "Where the next-message-to-MiMo decision lives: one module, not per-route"
author: Pedro
date: 2026-12-05
branch: main
cost: { minutes: 1, tokens: 0 }
id: l-f2ca9a9c
scope: repo
status: active
src: agent
touches:
  - app/utils.py
  - app/anthropic_routes.py
  - app/session_store.py
  - app/routes.py
  - app/context_compressor.py
---

## Decided

The decision of *what to send MiMo on the next turn* — which account, what MiMo already saved, what to re-send, how to chunk warmups, fallback when the owning account is banned — belongs in one module (`app/continuity.py`) that composes `session_store` + `utils` behind it. Routes ask it "what do I send?" and execute; they never assemble the decision themselves. `session_store` and `utils` are implementation behind that seam, not public interface for routes.

The module returns a pure plan. `turn_cut` / `turn_saved` stay OUT: produced by the client during the stream, consumed by the route after — execution, not decision.

Concept name in the glossary is **conversation continuity**: it covers account-ownership + what's not saved yet + re-send. `next_query` is the function name, not the concept.

An ADR (half a page) is written *before* touching code. After-the-fact ADRs describe what was done, not what was decided.

Why: the decision is currently spread across `anthropic_routes`, `session_store` and `utils`, so every new route re-assembles it — that is how the wrong-account and missing-`saved_upto` bugs were born, and how `chat/completions` would have inherited them.

## In the code

- `app/utils.py`:`build_query_from_messages(messages, tools, passthrough, continuation, no_truncate, since)` — `since` is "how far MiMo saved" (`session_store.get_saved_upto`)
- `app/utils.py`:`build_chunked_queries` — splits into warmup chunks
- `app/anthropic_routes.py`:`anthropic_messages` — assembles the decision inline: `config_manager.get_account_for(msgs, model, client_session)` from header `x-claude-code-session-id`, then `extract_medias_from_messages`
- `app/session_store.py`:`get_saved_upto(account_id, conversation_id)`
- `app/routes.py`:`_stream_response_events` and the OpenAI `chat/completions` path — the second route to consume the module instead of calling `build_query_from_messages(since=...)` / `build_chunked_queries` directly
- `test_anthropic_session_continuation.py` — end-to-end regression net, not rewritten against the module
- `app/context_compressor.py`:`compress_messages` — runs before query build, orthogonal to continuity

## Tried and ruled out

- Rewriting the continuity tests against the module directly: loses the end-to-end regression net for a pure-move extraction.
- Extract + migrate both routes in one diff: no way to tell which step broke it.
- Leaving chunking in `utils` called directly by routes: the decision gets split across files again, module becomes a facade.
- Naming the concept "turn resume" or "next query": too narrow / collides with the function name.
- Putting `turn_cut`/`turn_saved` inside the module: it's stream execution, would make the plan impure.

## Watch out

- `x-claude-code-session-id` header picks the account — a conversation must stay on the account that owns it.
- Mid-conversation `role: "system"` messages (hook output) are rendered in place, not stripped.
- Claude Code's system + tools JSON is ~1.2MB; on continuation only minimal MiMoML rules are re-sent, never the full set — resending blows the 1M context in 2-3 turns.
- `since` == len is an identical retry → falls through to the tail heuristic, not a re-send of everything.
