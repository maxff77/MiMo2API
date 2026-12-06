---
title: "A rewritten prompt continues on what MiMo saved, and MiMo's rate limit goes back as a 429 before the stream opens"
author: Pedro
date: 2026-12-06
branch: fix/conversation-continuity
cost: { minutes: 15, tokens: 289704 }
id: l-f8301046
scope: repo
status: active
src: agent
touches:
  - app/session_store.py
  - app/mimo_client.py
  - app/anthropic_routes.py
  - tests/test_anthropic_session_continuation.py
---

## Decided
- After Esc + rewriting the last prompt, Claude Code replaces that message, so the previous request's fingerprint is no longer a prefix of the new one. Each conversation now also keeps a fingerprint of what MiMo has saved (`hist[:saved_upto]`) and reuses the conversation when the request extends it. In the real session (15:51) the miss opened a new conversation with 4 warmups, took 352 s and failed; the replay with the fix stays in 1 conversation and sends 6K instead.
- That saved-prefix match only counts while `saved_upto` is unchanged since it was taken. If MiMo saved the turn the client then discarded (rewind), continuing would show the model a turn that no longer exists, so that case opens a new conversation.
- A match on the saved prefix is never treated as a fork, even though its tail has no assistant message. agent_summary forks still match the full fingerprint, which is longer, so they are still caught.
- "抱歉，目前请求量超限" arrives as an SSE `error` event, after the proxy has already answered 200. The streaming route now reads MiMo's first event before opening the response and returns 429 `rate_limit_error` with `retry-after: 60`. Before, the connection dropped and Claude Code retried every ~37 s for 30 min without saying why.
## Tried and ruled out
- Treating 请求量超限 as an account problem. On Dec 5 it hit mimo-v2.6-flash on all 3 accounts at once, including new conversations, while mimo-v2.5-pro answered on the same account. So the account is not dropped from the pool.
## Watch out
- Replaying a session from its transcript treats an interrupted request as answered unless the replay checks whether the next request replaced its last message. Without that check the replay hides this bug.
- Slow turns in the Dec 5 session tracked the model's reasoning length (60K chars ≈ 7 min, 122K ≈ 12 min), not the proxy.
In the code: `app/session_store.py` (`_anchor`, `_best_match` returns `by_anchor`), `app/mimo_client.py` (`_event_error`), `app/anthropic_routes.py` (`_upstream_error`, the first event is read before `StreamingResponse`, a warmup MimoApiError returns early). Tests: `tests/test_anthropic_session_continuation.py` (`test_reprompt_after_interrupt_continues_the_conversation`, `test_rewind_over_a_saved_turn_opens_a_new_conversation`, `test_mimo_rate_limit_is_a_429_not_a_dropped_stream`).
