---
title: "Claude Code through the proxy: never strip or drop names per stream chunk, and never resend system+tools on continuation"
author: Pedro
date: 2026-12-03
branch: main
cost: { minutes: 93, tokens: 636784 }
id: l-2586aed4
scope: repo
status: active
src: agent
touches:
  - tests/test_stream_text_and_mimoml.py
  - app/utils.py
  - app/routes.py
  - app/anthropic_routes.py
  - app/tool_call.py
  - app/anthropic.py
  - app/mimo_client.py
  - app/session_store.py
---

## Decided
- Streaming text is cleaned per chunk, so the per-chunk cleaner must not `.strip()` and must not delete client tool names. Claude Code tool names are ordinary words (Bash, Read, Edit, Write): deleting a chunk-leading tool name turned "`Bash`" into "``", and stripping ate the spaces between chunks ("ninguna herramienta" became "ningunaherramienta"). Native MiMo names (webSearch, getTime…) are dropped only when the whole chunk is exactly that name.
- MiMoML invokes are split at the next invoke open tag. MiMo really does emit an unclosed invoke followed by the same invoke again; the old non-greedy `.*?</invoke>` crossed into the second one, merged the repeated `command` into a list, and Claude Code rejected it with InputValidationError. Identical calls are deduplicated.
- Continuation turns send only what came after the last assistant message, plus the short MiMoML rules. The old code sent every `role=tool` message in the whole history, which dropped the user's new question and resent stale tool results. It also resent the system prompt and tools JSON each turn: about 1.2 MB for Claude Code (208 tools, 180 of them MCP), which fills the 1M context in 2–3 turns.
- Past tool calls in history are serialized as MiMoML, not antml `<invoke>`. The history was teaching the format the upstream intercepts.
- Tools JSON is compact (1.0 MB → 0.56 MB). When a new conversation is split into warmup chunks, the MiMoML rules are restated at the top of the final chunk, because otherwise they sit in an early warmup behind the JSON.
- Text that arrives in the same Anthropic user message as a `tool_result` is now kept as a user message after the tool messages. It used to be dropped, so Claude Code's follow-up instructions and system-reminders never reached the model.
- MiMo's web upstream runs any non-MiMoML tool call (the model's native format) through its own built-in tool channel. That channel has no Claude Code tools, so it answers "工具调用失败" and tells the model to answer without tools, and the model gives up. This happens on most new Claude Code conversations (full real payload: 3/3).
- No SSE event marks this. The only signal is the model's reasoning ("The tool failed", "tool calls keep failing", "answer directly without tools", "工具调用失败"). The reasoning ends before any answer text, so the proxy decides when the reasoning closes: on a hit it holds the answer text; if no MiMoML call can be parsed from that text, it sends one correction message in the same conversation and streams that answer instead. On the real payload the correction returned `Bash ls` in 5s.
- Only one retry, never a loop, and the second thinking block is dropped, so clients see one thinking block.

In the code: `app/mimo_client.py` `stream_chat(..., tool_names=)`, `_INTERCEPT_RE`, `RECOVERY_QUERY`. Wired into the Anthropic stream (`anthropic_routes._wrap`) and the OpenAI chat tools stream (`routes._stream_response`). Not wired into the Responses stream (it has no conversation_id) or the non-stream paths. Tests: `tests/test_stream_text_and_mimoml.py::test_intercepted_tool_call_is_recovered_in_same_conversation`.
- The model calls tools natively, during its thinking. The upstream SSE sends a `toolCalls` message with name and JSON arguments, then runs the call against its own built-in tools, which fails with "工具调用失败". `stream_chat` takes the first native call whose name is a client tool as the real call and stops reading the upstream. This replaces the text-heuristic "re-ask once" recovery saved earlier in this session: that was removed and is not needed.
- In the Anthropic stream, tool input must go in `input_json_delta`. Real Claude Code ignores `input` on `content_block_start`, so every tool call arrived as `{}` ("The required parameter `command` is missing"). That was the main cause of the user's errors.
- `/v1/messages` must store the fingerprint of the request, or every turn opens a new upstream conversation.
- When several sessions share a fingerprint (the same /command run twice), use the longest match, and on a tie the most recently used. Taking the first one continued an old conversation full of failed attempts.

## Tried and ruled out
- Blaming only the parser: a baseline run with the real Claude Code payload (old code) took 362 s across 12 warmups of about 100 KB, made 2 usage rounds (the upstream intercepted an antml invoke), and ended with "Tool call failed. I can't run ls". So the prompt and size problems are real, not just parsing.
- Prompt-only fixes for the first turn (MiMoML history, compact JSON, rules restated in the final chunk): with the real Claude Code payload, turn 1 still failed 3 out of 3 times. The model tries the platform's own tool channel, the upstream answers "工具调用失败", then tells it to "answer directly without tools".
- Cutting the tools to the 28 core ones (no MCP): it still failed once, so payload size is not the main cause. It only shortens the warmups.
- Using "more than one usage event" as the interception signal: every upstream response sends two identical usage events.
- Looking for a dedicated SSE event for the interception: there is none, only dialogId, message (assistant), usage x2 and finish.
- Counting usage events as an interception signal: the upstream always sends 2 identical usage events.
- Dropping MCP tools (`--strict-mcp-config`): faster, but the 28-tool core payload was intercepted too.
- The request body has no switch to turn off the built-in tool channel. `webSearchStatus: disabled` is already sent.
- Clients that read `content_block_start.input` hide the `{}` bug. Verify with real `claude -p` (ANTHROPIC_BASE_URL at a test port, `--output-format stream-json`).
- Earlier claim: "no SSE event marks the interception". That was wrong. The `toolCalls` and `messageType: tool` events are there.

## Watch out
- Even with 3 small tools, mimo-v2.5-pro often makes one antml attempt first. The upstream intercepts it inside the same generation, so you see 2 usage events and "The tool call failed" inside think. The proxy cannot see or block that; only the prompt can reduce it.
- `_MIMO_SSE_PREFIXES` in mimo_client is defined but never used: nothing filters native names at the SSE level.
- The source files contain the literal `antml:`-prefixed tags; some terminals render them without the prefix, so exact-string edits can miss.

In the code:
- app/routes.py `_clean_response_text`, `_strip_tool_result_blocks`, `_strip_tool_name_prefix`
- app/anthropic_routes.py `_anthropic_stream_think_wrapper` (`_flush_sieve`, final `sieve.flush`)
- app/tool_call.py `_extract_mimoml_tool_call`, `_split_invokes`, `_append_call`, `MIMOML_RULES`, `build_tool_prompt`
- app/utils.py `_serialize_tool_calls`, `build_query_from_messages` (continuation), `build_chunked_queries` (final chunk)
- Regression tests: `python tests/test_stream_text_and_mimoml.py`
- A one-line system correction sent in the same conversation ("the built-in channel can't run these tools; write the call as a <|MiMoML|tool_calls> block in your answer, not inside thinking") produced a correct MiMoML Bash call in 5 s (1 out of 1). The only detection signal is text: "工具调用失败" or "tool (call) failed" in the reasoning or content.
- In its reasoning the model sometimes says its real tools are only `search`/`scrape` and treats our tool rules as a "jail" or injection.
- Upstream content sometimes repeats the tail of the first content chunk at the reasoning-to-tool-call boundary ("<|MiMoML|tool_calls>\n  " followed by "|tool_calls>\n  "). The parser tolerates it, but visible text can be duplicated. Root cause not found.
- `MIMO_CLIENT_TIMEOUT` defaults to 0 (no timeout): a hung upstream call blocks forever.

- app/anthropic.py `convert_request` (user message with tool_result)
- app/mimo_client.py `stream_api`, `_iter_events`, `TIMEOUT`
- Test: `python tests/test_stream_text_and_mimoml.py` (`test_anthropic_tool_result_keeps_accompanying_text`)
- The detection is a text heuristic. If a Claude Code tool really fails and the model says "the tool failed" and then answers in text, the proxy sends one unneeded correction.
- The held answer text is not streamed live, only on intercepted turns.
- One MiMo account rate-limits ("请求量超限") under parallel tests, and the user's live server shares it.
- sessions.json is shared by every server process on the machine.

In the code: `app/mimo_client.py` (`stream_api` yields `tool_calls`, `stream_chat` stops at the first one), `app/anthropic_routes.py` (tool_use + `input_json_delta`, `_update_session_fingerprint`), `app/session_store.py` (`get_or_create_session`). Tests: `tests/test_stream_text_and_mimoml.py`, `tests/test_anthropic_session_continuation.py`.
