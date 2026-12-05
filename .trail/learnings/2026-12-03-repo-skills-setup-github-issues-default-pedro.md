---
title: "Repo skills setup: GitHub issues + default triage labels"
author: Pedro
date: 2026-12-03
branch: main
cost: { minutes: 6, tokens: 266010 }
id: l-a28a7a22
scope: repo
status: active
src: agent
---

## Decided
- Issue tracker: GitHub Issues via gh CLI (repo maxff77/MiMo2API). Skills to-tickets/triage/to-spec read and write there.
- Triage labels: the five defaults as-is (needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix).
- Domain docs: single-context layout (root GLOSSARY.md + docs/adr/) — no monorepo signals found.

## Tried and ruled out
- Local markdown (.scratch/): no existing convention in this repo; remote already points at GitHub.
- GitLab / other trackers: remote is github.com, gh CLI available.

## Watch out
- PRs-as-request-surface flag stays off in docs/agents/issue-tracker.md (flip later if external PRs should enter triage).
