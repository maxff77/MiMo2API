# ADR-0001: Conversation continuity lives in one module

Date: 2026-12-05

## Context

The decision of "what do we send to MiMo next turn" was assembled inline, per route, from four
different modules (`anthropic_routes`, `session_store`, `config`, `utils`). Every continuity bug
in this repo's history traces to that split: conversations round-robined across two MiMo
accounts, missing `saved_upto` resends (context blow-up or a forgotten task), warmup
abandonment repeating 2-3 generations per turn, 9 hours of retries against a banned account.
The Anthropic and OpenAI route families had already drifted into different behaviors for the
same problem.

## Decision

The concept is **conversation continuity**: which account owns the conversation, what the MiMo
server hasn't saved yet, and what gets re-sent. It lives in one module, `app/continuity.py`.
Routes ask `next_query(...)` and execute the returned plan; they never assemble the decision
themselves. `session_store` and the query builders in `utils` are implementation behind this
seam, not public interface for routes.

The plan (`Plan`) is data: the account (including the dead-account fallback, which is decided
inside `get_account_for` behind the seam), the conversation id, the chunking into warmup chunks
plus the final query, the covered-messages accounting, and the saved-marks to record after
execution. The fingerprint rule stays inside `session_store`; callers only pass messages, model,
and the client session header.

What stays outside the module:

- **HTTP and streaming** — warmup sending, the model call, media upload.
- **Compression** — orthogonal policy; the route supplies it as a `compress` callback that
  `next_query` invokes only when the conversation is full. A compressed conversation
  invalidates saved-message indices, so the plan carries the `compressed` flag.
- **Stream turn events** — `turn_cut`/`turn_saved` are produced during execution and consumed
  by the route; the plan only specifies *what mark* to record.
- **Responses API and batch** — plain round-robin without sessions; they can opt in later
  because the interface already accepts the session header.

## Consequences

- A third route family can't re-create the decision: it calls `next_query`.
- Migration is two steps, each its own commit: (1) extract with the Anthropic route's logic,
  provably behavior-neutral with the existing continuation suite untouched; (2) move
  `/v1/chat/completions` to full parity (owning account by session, saved-tracking, warmups,
  cut-turn resend) with new tests at the same route seam.
- Continuity bugs are fixed in one place instead of four.
