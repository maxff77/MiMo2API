# GLOSSARY

## conversation continuity

The decision of what to send MiMo on the next turn, covering three things as one:

1. **Account ownership** — which MiMo account serves this conversation (the owner of the
   stored session, or the fallback when that account is dead), so a conversation is never
   split across two MiMo sessions.
2. **What MiMo hasn't saved yet** — how far the upstream server has persisted the
   conversation (`saved_upto`), so only the unsaved remainder is sent.
3. **What gets re-sent** — cut turns (the upstream truncates when the model calls a tool
   natively) are re-sent until MiMo saves one; warmup chunks carry oversized history so the
   final query stays small.

Owned by `app/continuity.py` (`next_query`), which returns a plan the routes execute.
See `docs/adr/0001-conversation-continuity.md`.

**Not to be called:** "next query" (that is the function name, not the concept),
"turn resume" (too narrow), "session" (only the storage record, not the decision).

## warmup chunk

A query chunk sent before the final query of a turn. MiMo saves a chunk only if its stream is
read to the end, so warmups are read fully (cut and repeated if the model calls tools during
them); the messages they cover stay saved even when the final chunk is cut. See
`build_chunked_queries` (`saved_out`) and `_send_warmup`.

## cut turn

A MiMo turn whose stream was cut (the proxy stops at a native tool call), leaving nothing
saved upstream. The next turn must re-send it; `saved_upto` not advancing is the signal.

## saved_upto

How far MiMo has saved a conversation: `None` (nothing saved — send everything), an `int`
index into the non-system messages (send from there), `"legacy"` (session from before the
field — use the tail heuristic), `BROKEN` (-1, warmups saved but the final turn was cut —
don't reuse the session).
