---
title: "With several MiMo accounts, a conversation must stay on the account that owns it"
author: Pedro
date: 2026-12-03
branch: main
cost: { minutes: 16, tokens: 203343 }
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
---

## Decided
- Pick the account by session first: if the request continues a stored conversation (fingerprint match across every account's sessions), use the account that owns that conversation; round-robin only picks the account for new conversations. A MiMo conversationId lives in one account, and continuation sends only what came after the last assistant message. Per-request round-robin over 2 accounts alternated a Claude Code session's turns between two upstream conversations, each missing the other's turns: the AskUserQuestion answer went to conversation A, the next Bash tool_result went to B, and B replied "still waiting for your answer" after every user reply.
- If the owning account is invalid (401), another account is picked and opens a new conversation with the full history.
- Only the system messages at the very start form the system prompt. Later `role: "system"` messages stay in their place in the history and go upstream as `system: ...` lines. Claude Code sends hook output (SessionStart, Stop hook feedback, UserPromptSubmit context) as mid-conversation system messages. The query builders used to pull every system message out and keep only the last one, so a new conversation lost the real Claude Code system prompt (the last hook text replaced it), and on continuation turns the hook text never reached the model.

## Tried and ruled out
- Blaming the proxy for dropping the user's text: replaying the 15 real requests with one account showed every answer in the upstream query. It went red only with the real 2-account rotation.
- Blaming the flash model: when an interrupted request forced a new conversation with full history, it understood at once.
- Blaming the Anthropic→OpenAI conversion: it already keeps the system messages in order. The loss was in the query builders.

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
