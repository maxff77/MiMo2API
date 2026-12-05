---
title: "With several MiMo accounts, a conversation must stay on the account that owns it"
author: Pedro
date: 2026-12-03
branch: main
cost: { minutes: 155, tokens: 1527459 }
id: l-d4cf5013
scope: repo
status: active
src: agent
touches:
  - tests/test_anthropic_session_continuation.py
  - app/session_store.py
  - app/config.py
  - app/anthropic_routes.py
  - app/routes.py
  - tests/test_stream_text_and_mimoml.py
  - app/utils.py
  - app/context_compressor.py
  - app/debug_log.py
  - app/mimo_client.py
---

## Decided
- Pick the account by session first: if the request continues a stored conversation (fingerprint match across every account's sessions), use the account that owns that conversation; round-robin only picks the account for new conversations. A MiMo conversationId lives in one account, and continuation sends only what came after the last assistant message. Per-request round-robin over 2 accounts alternated a Claude Code session's turns between two upstream conversations, each missing the other's turns: the AskUserQuestion answer went to conversation A, the next Bash tool_result went to B, and B replied "still waiting for your answer" after every user reply.
- If the owning account is invalid (401), another account is picked and opens a new conversation with the full history.
- Only the system messages at the very start form the system prompt. Later `role: "system"` messages stay in their place in the history and go upstream as `system: ...` lines. Claude Code sends hook output (SessionStart, Stop hook feedback, UserPromptSubmit context) as mid-conversation system messages. The query builders used to pull every system message out and keep only the last one, so a new conversation lost the real Claude Code system prompt (the last hook text replaced it), and on continuation turns the hook text never reached the model.
- MiMo saves a turn only if its stream is read to the end. The proxy cuts the stream at the model's native tool call, and that turn is lost entirely, the user's message and the call. Asked in the same conversation afterwards, the model answered "esta es la primera interacción" (2 of 2 cut, 2 of 2 read to the end remembered). This is why Claude Code through the proxy forgot the task, asked the same AskUserQuestion again and attributed a Read result to an earlier ls.
- Each conversation now records how far MiMo really saved it. The next request sends what MiMo lacks: everything when nothing is saved yet, otherwise the messages from that point on, including the cut turn.
- Tool results carry the name and arguments of the call they answer. The model made the call inside its reasoning, MiMo's built-in channel told it "工具调用失败", and a bare result id was not enough to connect them.
- With real Claude Code (ls, Read, answer), 2 of 2 runs that reached MiMo kept the task in every turn and finished in 3 turns.
- Warmup chunks (everything before the last chunk of an oversized query) are read to the end, so MiMo saves them even when the last chunk is cut at a native tool call. The conversation is kept and the next turn resumes from what the warmups covered. This replaces the earlier rule that dropped such a conversation: with that rule every turn of a real interactive session opened a new conversation and repeated the warmups (replay of a real 32-turn session: 73 generations and 5.2M chars uploaded; now 34 and 1.8M; live turns about 14 s).
- A resend that no longer fits under the 102K limit goes out as warmups too, so MiMo saves it and the next turn is small again.
- When the model calls a tool inside a warmup (it ignores the "don't reply" suffix: 93 s and 16 failing calls measured), the warmup is cut at the first call and sent again. A cut turn leaves nothing saved, so sending it again duplicates nothing.
- MiMo answers HTTP 461 "永久封禁" (permanent ban) or 451 (temporary) for a banned account. Treat them like 401: the account leaves the pool. Before, a conversation stayed on its banned owner account and Claude Code retried 110 times over 9 hours with no answer.
- Conversations are scoped by Claude Code's `X-Claude-Code-Session-Id` header. The fingerprint looks at 200 chars per message, and the first message of every Claude Code session starts with the same CLAUDE.md text, so a new session's turn 2 went into another session's day-old conversation.
- A request that continues a stored conversation but brings no new assistant message (only new user content) is a fork, not a turn: it goes to a throwaway MiMo conversation that is never registered. A real turn always carries the model's previous reply before the new content.
- Why: while a subagent runs in the background, Claude Code sends `agent_summary` requests on a timer: the subagent's own messages plus "Describe your most recent action in 3-5 words…", with the same system, tools and model (with use-mimo-web every model is mimo-v2.6-flash). The fork matched the subagent's conversation and overwrote its rolling fingerprint, so the next real turn no longer matched and opened a new conversation with everything resent (warmups included). Real session on Dec 5: the main thread stayed in 1 conversation, the subagent was split into 5 in 12 turns, and it lost its task right after one of those full resends.
- The fingerprint that picks the MiMo conversation compares each message's text, not `str(content)`. Claude Code 2.1.337 sends the last message as a block list (to hang `cache_control` on it) and, in the next request, the same message as a plain string. With `str(content)`, every short prompt without a hook attachment ("continuja", "si, hazlo") answered with a tool call made the next request open a new conversation and resend everything: 5 splits in one real session, 175-281 s per turn, 52 MiMo generations instead of 35.
- Claude Code's recap after a pause (querySource `away_summary`) goes to a throwaway conversation, like `agent_summary`. It carries the model's last reply, so the "no assistant in the tail" fork rule let it in, it overwrote the fingerprint, and the next real prompt opened a new conversation.

## Tried and ruled out
- Blaming the proxy for dropping the user's text: replaying the 15 real requests with one account showed every answer in the upstream query. It went red only with the real 2-account rotation.
- Blaming the flash model: when an interrupted request forced a new conversation with full history, it understood at once.
- Blaming the Anthropic→OpenAI conversion: it already keeps the system messages in order. The loss was in the query builders.
- Reading the stream to the end after taking the native call: memory works, but MiMo keeps the model retrying the call on its built-in channel (10 calls in 63 s on one turn, over 300 s silent on another, which is Claude Code's idle limit).
- Cutting right after MiMo's first built-in tool reply ("工具调用失败", about 0.3 s after the call): the turn is still forgotten.
- A MiMo "stop generation" endpoint so that cut turns are saved: the web app has none. It stops by aborting the fetch, and the dialog list keeps only successful dialogs in context.
- Matching the prompt text ("Describe your most recent action"): it breaks with any Claude Code wording change; the structural rule covers it.
- Headers (`x-claude-code-agent-id`, `x-claude-code-request-class`): not seen in captured requests to a custom base URL, and the fork carries the same agent context as the subagent anyway.
- Replaying sessions rebuilt from the transcript (`api-request` base/keep/tail): blind to this bug. Claude Code hashes messages in one normalized form, so the rebuild always has the list form; it stayed green while the live proxy split. Only a capture of the real wire showed the list→string switch.
- Blaming cache_control itself: the converter drops it; the form change is what broke the match.

## Watch out
- Mid-conversation `role: "system"` messages (Claude Code hook output: Stop hook feedback, UserPromptSubmit context) are not sent upstream on continuation turns. Not fixed.
- `MimoAccount.is_valid` defaults to False and `get_next_account` falls back to all accounts when none is valid; the owner lookup must use the same pool, or it never matches.
- To replay a real Claude Code session offline: its transcript (`~/.claude/projects/<project>/<session>.jsonl`) stores each request as `api-request` (base + keep + tail hashes) plus `api-request-blob` entries. Hash = sha256 of `json.dumps(message, sort_keys=True, separators=(',',':'), ensure_ascii=False)`. Typed prompts go on the wire as `[{"type":"text","text":...}]`; assistant entries with one message.id are merged.

In the code:
- app/config.py `ConfigManager.get_account_for`; app/session_store.py `find_account`, `_best_match`
- Call sites: app/anthropic_routes.py `anthropic_messages`, app/routes.py `chat_completions` (batch and Responses keep plain round-robin: no sessions)
- Test: `python tests/test_anthropic_session_continuation.py` (`test_turns_stay_on_the_account_that_owns_the_conversation`)
- This updates the "Watch out" in the learning on keeping a conversation on its owning account: mid-conversation system messages now reach the model on continuation.
- The compressor's split still moves every system message to the head (none are lost, but their order changes).

In the code: app/utils.py `_split_system`, used by `build_query_from_messages` and `build_chunked_queries`; app/context_compressor.py `split_messages` left as is. Test: `python tests/test_stream_text_and_mimoml.py` (`test_mid_conversation_system_messages_stay_in_place`).
- The model usually calls tools natively, so most Claude Code turns are cut and every request becomes a full resend (about 80-90K chars; first event 13-27 s instead of 1-11 s for small deltas).
- Warmup chunks are saved even when the final chunk is cut. Such a conversation is marked broken and the next request opens a new one; resending everything there would duplicate system and tools.
- MiMo streams still stall: a first event and then silence until Claude Code gives up at 300 s, or 100-175 s before the first event. Not solved.
- Do not name a script after a library module in a directory that ends up on sys.path: a `h2.py` was imported by httpx in place of the real `h2` package.

- app/mimo_client.py `stream_chat` yields `{"type":"turn_cut"}` / `{"type":"turn_saved"}` last (consumers skip items without content)
- app/session_store.py `saved_upto` (None = nothing saved, int = saved up to that message, -1 = BROKEN, missing = old session using the after-last-assistant rule), `get_saved_upto`, `set_saved_upto`
- app/anthropic_routes.py `anthropic_messages`: `full = saved is None`, `_mark_saved`; app/utils.py `build_query_from_messages(..., since=)`, `_tool_calls_by_id`
- Only `/v1/messages` does this; `/v1/chat/completions` still uses the old rule.
- Debug log: `MIMO_DEBUG_LOG=1` writes logs/mimo_debug.jsonl (request, upstream query and reply, what the client got, header and first-event times).
- Tests: `python tests/test_anthropic_session_continuation.py` (`test_cut_turns_are_resent_until_mimo_saves_one`, `test_cut_after_warmups_moves_to_a_new_conversation`), `python tests/test_stream_text_and_mimoml.py`
- `MIMO_MAX_QUERY_CHARS` is read by both the chunker (default 102000, per call) and the context compressor (default 1048576, at import). Lowering it to test chunking also turns on compression, which drops the conversation. Set it after the compressor is imported.
- `is_valid` is only in memory: after a restart a banned account fails once more before it leaves the pool. Remove banned accounts from config.json.
- A test proxy started from the repo shares the live server's sessions.json. Give it its own session file.

- app/anthropic_routes.py `anthropic_messages` (covered / base / warm_ok, `client_session`), `_send_warmup`
- app/utils.py `build_chunked_queries(..., saved_out=)`: message warmups now carry the "内容未完" suffix
- app/mimo_client.py `DEAD_ACCOUNT_STATUS = (401, 451, 461)`
- app/session_store.py `_best_match(..., client_session)`
- Tests: `python tests/test_anthropic_session_continuation.py`
- A fork that already includes the model's last reply (e.g. `away_summary` after a final answer) still enters the conversation: indistinguishable from a real follow-up by shape.
- A real turn misread as a fork (e.g. user interrupts before any reply) only costs one full resend in a throwaway conversation; the stored conversation stays correct.
- Client-side, `CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES=1` removes these requests entirely (one MiMo generation each).
In the code: `app/session_store.py` `get_or_create_session` (tail without assistant → throwaway id); regression test `tests/test_anthropic_session_continuation.py::test_agent_summary_fork_does_not_take_over_the_conversation`.
- Verify wire shapes against a real `claude` pointed at a fake endpoint that logs bodies (no MiMo traffic). The fake must answer text after a tool call or Claude Code loops.
- After deploying, conversations stored with the old fingerprint miss once and resend once.
- `CLAUDE_CODE_ENABLE_AWAY_SUMMARY=0` and `CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES=1` stop those aux requests on the client; the throwaway still costs a full resend.

## In the code
- `app/session_store.py`: `_content_text` (used by `_fingerprint`), `CLAUDE_CODE_AUX_PROMPTS` and the fork rule in `get_or_create_session`
- Tests: `test_prompt_sent_as_block_then_as_text_stays_in_the_conversation`, `test_away_summary_fork_does_not_take_over_the_conversation` in `tests/test_anthropic_session_continuation.py`
