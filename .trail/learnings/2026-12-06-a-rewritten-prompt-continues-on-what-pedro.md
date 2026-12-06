---
title: "A rewritten prompt continues on what MiMo saved, and MiMo's rate limit goes back as a 429 before the stream opens"
author: Pedro
date: 2026-12-06
branch: fix/conversation-continuity
cost: { minutes: 48, tokens: 696670 }
id: l-f8301046
scope: repo
status: active
src: agent
touches:
  - app/session_store.py
  - app/mimo_client.py
  - app/anthropic_routes.py
  - tests/test_anthropic_session_continuation.py
  - tools/xiaomi-signup/signup-xiaomi.mjs
  - tools/xiaomi-signup/test/signup-xiaomi.test.mjs
  - app/utils.py
  - app/continuity.py
  - app/tool_sieve.py
  - tests/test_stream_text_and_mimoml.py
---

## Decided
- After Esc + rewriting the last prompt, Claude Code replaces that message, so the previous request's fingerprint is no longer a prefix of the new one. Each conversation now also keeps a fingerprint of what MiMo has saved (`hist[:saved_upto]`) and reuses the conversation when the request extends it. In the real session (15:51) the miss opened a new conversation with 4 warmups, took 352 s and failed; the replay with the fix stays in 1 conversation and sends 6K instead.
- That saved-prefix match only counts while `saved_upto` is unchanged since it was taken. If MiMo saved the turn the client then discarded (rewind), continuing would show the model a turn that no longer exists, so that case opens a new conversation.
- A match on the saved prefix is never treated as a fork, even though its tail has no assistant message. agent_summary forks still match the full fingerprint, which is longer, so they are still caught.
- "抱歉，目前请求量超限" arrives as an SSE `error` event, after the proxy has already answered 200. The streaming route now reads MiMo's first event before opening the response and returns 429 `rate_limit_error` with `retry-after: 60`. Before, the connection dropped and Claude Code retried every ~37 s for 30 min without saying why.
- Query size limit depends on the model: 102000 chars on react/chat (flash, pro), 50000 on the ultra model's fastchat gateway. Measured on Dec 6 2026: 50000 passes, 50001 gets the stream error "query is too long"; it counts characters, not tokens (49,900 CJK chars pass). With one 102K limit for all models, Claude Code on ultra failed every attempt: an 85,938-char first query, 502 eleven times.
- The MIMOML_RULES block restated in front of the last chunk (890 chars) is reserved in the chunk budget. It used to be added after the chunk was filled, so a nearly full last chunk went over the limit and MiMo rejected it.
- The streaming sieve holds back the longest tail that could still become a tool-call start tag. It used to scan right to left and stop at the first match: in "<|MiMoML|tool" that is "tool" (a prefix of TOOL_CALL:), so it released "<|MiMoML|" as text and the whole call reached Claude Code as text. The fastchat gateway splits exactly there ("<|MiMoML|tool" | "_calls>"), so every ultra tool call was lost.
- MiMo's HTTP 429 {"code":4004,"msg":"今日 Token 额度已达上限，次日 0 点（UTC+8）恢复"} is a daily token quota of ONE account for ONE model. Checked live on Dec 6: account …5550 had no ultra quota while flash still worked on it, and the other 6 accounts still had ultra quota. The proxy now remembers (account, model) as out until 00:00 UTC+8, skips that account for that model when choosing one, and answers 429 with retry-after 1 while another account has quota, so Claude Code's retry lands on that account (a new conversation with the full history resent).
- Before, account affinity kept the conversation on its exhausted owner and the proxy answered retry-after 60, so Claude Code retried up to 300 times against the same 429 until midnight in China (10:00 at UTC-6).

## Tried and ruled out
- Treating 请求量超限 as an account problem. On Dec 5 it hit mimo-v2.6-flash on all 3 accounts at once, including new conversations, while mimo-v2.5-pro answered on the same account. So the account is not dropped from the pool.
- Reading the limit from MiMo's model catalog (open-apis/bot/config): it only says nToken 1M for every model.
- Keeping the "<think" exception in the holdback: "<" and "<t" are prefixes of both <think and tool tags, and releasing "<" broke the tool tag on the next chunk. "<th" is no tool prefix, so think tags still pass right away.
- Marking the account invalid (is_valid=False, as for 401/451/461): it would drop the account for every model, and the quota comes back the next day.

## Watch out
- Replaying a session from its transcript treats an interrupted request as answered unless the replay checks whether the next request replaced its last message. Without that check the replay hides this bug.
- Slow turns in the Dec 5 session tracked the model's reasoning length (60K chars ≈ 7 min, 122K ≈ 12 min), not the proxy.
In the code: `app/session_store.py` (`_anchor`, `_best_match` returns `by_anchor`), `app/mimo_client.py` (`_event_error`), `app/anthropic_routes.py` (`_upstream_error`, the first event is read before `StreamingResponse`, a warmup MimoApiError returns early). Tests: `tests/test_anthropic_session_continuation.py` (`test_reprompt_after_interrupt_continues_the_conversation`, `test_rewind_over_a_saved_turn_opens_a_new_conversation`, `test_mimo_rate_limit_is_a_429_not_a_dropped_stream`).
- The fastchat gateway answers HTTP 429 "请求过于频繁" after about 20 quick requests; space live probes about 25 s apart.
- "<|MiMoML|function_calls>" is never parsed by extract_tool_call, split or not (older and separate).
- Claude Code 2.1.337 defaults (read from its binary): API_TIMEOUT_MS 600000 and a 300000 ms stream-idle cutoff. A turn the proxy holds over 10 min, or one where MiMo goes silent for 5 min, is retried from scratch.

In the code: `max_query_chars` and `build_chunked_queries(model=, rules=)` in app/utils.py, `next_query` in app/continuity.py, `StreamSieve._split_safe` in app/tool_sieve.py. Tests: `test_ultra_queries_fit_its_50k_limit`, `test_last_chunk_with_restated_rules_stays_under_the_limit` (tests/test_anthropic_session_continuation.py), `test_tool_call_split_inside_its_opening_tag_is_still_a_tool_call` (tests/test_stream_text_and_mimoml.py).
- The ultra model's daily quota runs out fast: two accounts used it up in one morning (one with a Claude Code session, one mostly with test probes of 40-50K-character queries). MiMo's usage counts the whole conversation context as prompt tokens on every turn (promptTokens grew 11,976 → 23,489 across two calls in one conversation), which probably explains it; the quota size itself is unknown.
- The quota marks live in memory: after a restart, each exhausted account gets one more 4004 before it's skipped.

In the code: `QUOTA_OUT`, `quota_out` and `_note_quota` in app/mimo_client.py; `get_account_for` and `has_quota` in app/config.py; `_upstream_error(e, model)` in app/anthropic_routes.py. Test: `test_daily_quota_moves_the_conversation_to_an_account_with_quota` (real MimoClient, fake HTTP).
- Correction to the note above: account …2278 still had ultra quota at about 08:27 (after the morning's test probes) and had none at about 08:29. What used it up in those minutes is unknown, so the probes are not shown to be the cause.

In the code: `quota_out` in app/mimo_client.py.
