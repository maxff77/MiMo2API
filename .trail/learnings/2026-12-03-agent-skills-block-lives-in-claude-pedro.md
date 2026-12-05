---
title: "Agent skills block lives in CLAUDE.md, not AGENTS.md"
author: Pedro
date: 2026-12-03
branch: fix/claude-code-context-loss
cost: { minutes: 14, tokens: 162098 }
id: l-c528bc85
scope: repo
status: active
src: agent
touches:
  - CLAUDE.md
  - docs/agents/issue-tracker.md
  - docs/agents/triage-labels.md
  - docs/agents/domain.md
---

## Decided
En este repo (MiMo2API) el bloque `## Agent skills` del skill setup-matt-pocock-skills vive en `CLAUDE.md` en la raíz, no en `AGENTS.md`. El usuario lo eligió explícitamente cuando ambos no existían.

## Tried and ruled out
- `AGENTS.md`: descartado — no hay otro consumidor besides Claude Code que lo necesite; el usuario ya trabaja en Claude Code.
- Ambos archivos duplicando el bloque: descartado — dos fuentes que se pueden desincronizar.

## Watch out
Si algún día aparece `AGENTS.md` (otro tool lo genera), no copiar el bloque ahí; mantener `CLAUDE.md` como única fuente o referenciarlo.

## In the code:
- `CLAUDE.md` (raíz del repo): sección `## Agent skills` con `### Issue tracker`, `### Triage labels`, `### Domain docs`.
- Archivos referenciados: `docs/agents/issue-tracker.md`, `docs/agents/triage-labels.md`, `docs/agents/domain.md`.
