---
title: "Xiaomi signup: overseas email flow, human solves the captcha, probe spec in issue #5"
author: Pedro
date: 2026-12-06
branch: fix/conversation-continuity
cost: { minutes: 136, tokens: 1030649 }
id: l-58003e32
scope: repo
status: active
src: agent
touches:
  - app/routes.py
  - app/config.py
  - scripts/import_signup.py
  - tests/test_import_signup.py
  - tools/xiaomi-signup/package.json
  - tools/xiaomi-signup/signup-xiaomi.mjs
  - tools/xiaomi-signup/test/signup-xiaomi.test.mjs
  - app/auth.py
  - requirements.txt
  - tools/xiaomi-signup/inspect.tmp.mjs
---

## Decided
- MiMo AI Studio has no account system of its own: login/signup are Xiaomi Account SSO (account.xiaomi.com / global.account.xiaomi.com, service sid=xiaomichatbot). Registration is region-routed; the email path (email + password + repassword + agreements checkbox, no phone field) exists for non-mainland regions — this machine's IP routed to region=MX. The captcha is Xiaomi's own image-code challenge, risk-triggered; no Geetest/reCAPTCHA/Turnstile.
- The pool credential is three cookies: serviceToken, userId, xiaomichatbot_ph. serviceToken expires in roughly 24 hours, so accounts need periodic re-login.
- The signup probe (issue #5) is: Node + Apostate browser tool (same stack as Qwen2API's signup), headful, human solves the captcha; phase 1 = email/password login of an existing account, phase 2 = email signup with addresses on 2-3 reserved domains; Python importer posts the cookies to the panel's existing /api/account/import-cookie, which validates with a real "hi".
- Import must go through the running server, never a direct config.json write: the server saves its in-memory config and would overwrite the file.
- Email codes come from the existing Cloudflare worker read API: GET {EMAIL_WORKER_URL}?to=<addr>&limit=10 with Bearer EMAIL_TOKEN (default https://email-inbound.lohari.workers.dev/emails).
- The signup probe is two CLIs: a Node/Apostate browser tool that captures the three aistudio cookies into a per-account state file, and a Python importer that POSTs them to the admin panel's existing import endpoint. Success is the endpoint's real "hi" call.
- Import never writes config.json: the running server holds config in memory and its next save would overwrite the file. The panel endpoint keeps the server as the single writer.
- The importer decrypts admin_password read-only (a copy of SecretBox) because importing the app's config module runs a module-level ConfigManager, which can create or rewrite config.json in the CWD.
- A completed signup is saved even if it crossed --hard-cap; the cap only stops retries after a failed attempt.
- Browser success is the aistudio cookie set, never a specific button or URL: Xiaomi's login/register markup is a React app we cannot verify statically, so selectors are best-effort and the human fills the gaps.
- Real Xiaomi DOM verified (headless Apostate, no register submissions): the login form is `input[name=account]` + `input[name=password]` + an agreement checkbox, submitted with a `<button>` named "Iniciar sesión". Nav links share those labels ("Iniciar sesión", "Registrarse", "Iniciar sesión con Google"), so click buttons first and anchor the text regex, or the wrong element gets clicked.
- The register page lands directly on the email form (region=US, es_US): `input[name=email]`, `password`, `repassword`, checkbox, button "Siguiente". There is no "use an email address" step. Password policy is 8-16 chars with 2 of digits/letters/symbols; the 14-char alphanumeric generator complies.
- A wrong password is rejected with "El usuario o la contraseña que ingresó son incorrectos." That exact wording must be in the reject hints, or the tool waits until the captcha timeout instead of exiting with the rejected code.
- The pages show an "Aceptar cookies" banner; dismiss it before filling.
- The mail worker's read token already exists as a hardcoded default in the mail engine's own scripts; the probe copies it into a gitignored .env (0600) in the tool directory and runs with `node --env-file=.env`. Never in argv, never committed.
- The signup run uses a 2-3 domain file reserved for MiMo (~/.mimo2api-auth/signup/domains-mimo.txt), not the full shared pool.
- Updated: the signup tool now loads the .env next to its own script at startup (process.loadEnvFile), so `node --env-file` is no longer needed; real environment variables still take precedence.
- The help text must stay a plain template literal: backticks inside it terminate the template and break the module (this happened and shipped in a commit).

In the code: tools/xiaomi-signup/signup-xiaomi.mjs (loadLocalEnv, USAGE); .env is 0600 and gitignored.
- Root cause of "account created but import says 401": the browser jar stores serviceToken and xiaomichatbot_ph as RFC 6265 quoted values ("..."). Sent quoted, the ph no longer matches and react/chat and conversation/save answer 401, while endpoints that ignore ph (mimo-claw/status, user/mi/get) answer 200 — which hid it. Fix: strip the quotes at capture (pickCookies) and again at import (payload_of), since DevTools also shows them quoted. The panel's cURL importer already stripped them, which is why the old accounts worked.
- The /sts 401 page in the first run is a separate cause: the SSO must start from aistudio's own loginUrl (GET /open-apis/user/info → 401 + loginUrl with a signed /sts?sign=... callback). A bare serviceLogin callback is unsigned.
- New accounts also hit an identity email gate (account.xiaomi.com/fe/service/identity/verifyEmail, input name=ticket, code by mail) and a first-login agreement modal (18+ and terms). The modal only opens from the SPA's own "Sign in" button; its inputs are appearance-none, so click the labels, not check(). Confirming sends POST /open-apis/agreement/event.
- Login uses one persistent profile per account with a fixed fingerprint seed (.apostate-seed): a new seed is a new device and re-triggers the identity email; a shared profile would hand one account's session to another.
- Verified end to end on brand-new accounts: two signups made by the tool (agreement modal included) were imported through the panel and answered the real "hi" probe. The signup → import path works as shipped; the earlier "agreement on a fresh account is unverified" no longer applies.
- The panel's manual cookie import strips the quotes too, so values pasted from DevTools work the same as the script.

## Tried and ruled out
- Pure-HTTP signup first: the signup is a JS SPA with Xiaomi risk scripts and no public endpoint, so the browser is the probe's first rung.
- Solving the captcha automatically: policy line, and likely a ToS violation.
- Forcing a registration region: Xiaomi already routes by IP; forcing is a gratuitous risk signal.
- Proving the account through /v1/chat/completions: round-robin can pick another account, so it does not prove the new one; the import endpoint's own "hi" call does.
- Calling the app's ConfigManager from the importer to read the password: importing the module has filesystem side effects (creates config.json and .secret_key, rewrites legacy plaintext, overwrites an unparseable config with defaults). The read-only decrypt avoids all of it.
- Proving the new account through /v1/chat/completions: round-robin can pick another account, so it proves nothing about the new one.
- HTTP-only signup: the signup is a JS SPA with Xiaomi risk scripts and no public endpoint; the browser is the first rung.
- Cookie name: the API accepts the token as serviceToken and as xiaomichatbot_serviceToken (verified with a working account).
- Missing conversation/save, body keys, x-timezone, model (v2.5-pro vs v2.6-pro): all fine once the values are unquoted — bisected one variable at a time from the UI's exact request.
- "New email accounts are not entitled to chat": the SPA chats with the same session, so the account is fine.

## Watch out
- In this clone, gh resolves the repo to the upstream remote (Fly143/MiMo2API) and 404s; pass -R maxff77/MiMo2API explicitly.
- Qwen2API's signup script is browser-driven and prints email:password; import there is manual. Do not assume HTTP signup endpoints exist.

In the code: app/routes.py:_validate_and_save and _probe_account (the import seam); app/config.py (Fernet-encrypted accounts, idempotent by user_id); the mail worker lives outside this repo (cc/workers/email-inbound).
- Apostate is imported dynamically, so the Node tests run without node_modules; the real run needs `npm install` in the tool directory first.
- The mail worker's read endpoint returns 401 for a bad token; swallowing it looks like an empty inbox. Treat 401/403/404 and a non-array payload as config errors.
- OTP freshness must be anchored at form submission, not at when the OTP page renders: a human captcha can delay the step by minutes while the mail is already older than the window.
- In this clone gh resolves to the upstream remote; pass -R maxff77/MiMo2API.

In the code: tools/xiaomi-signup/signup-xiaomi.mjs (mailbox, run, Apostate adapter); scripts/import_signup.py (decrypt_admin_password, post_import); app/routes.py:_validate_and_save does the "hi" probe; state in ~/.mimo2api-auth/signup/ (0600); env EMAIL_WORKER_URL / EMAIL_TOKEN / MIMO_ADMIN_PASSWORD.
- The first Apostate launch downloads Chromium 155 into ~/Library/Caches/apostate and logs a Widevine EPERM warning; the launch still works.
- The real login probe needs the human's credentials on a TTY; a fake-account run (`nobody@example.com`) validated fill + submit + rejection classification end-to-end.

In the code: tools/xiaomi-signup/signup-xiaomi.mjs (clickButton prefers button > [role=button] > a; anchored SUBMIT/CREATE/VERIFY; checkBoxes; dismissCookieBanner; retrySubmit after 8 s); state/import facts in the earlier sections of this learning.
- Verified: the worker's read endpoint answers 200 with the 64-char Bearer token; without it the run exits 2 asking for EMAIL_TOKEN before touching the browser.
- `.env` must stay in .gitignore — it now is.

In the code: tools/xiaomi-signup/.env (local, 0600, ignored); tools/xiaomi-signup/signup-xiaomi.mjs reads process.env only.
- user/info answers 404 (no loginUrl) when the session is already valid; treat that as "reuse the session", not as "fall back to serviceLogin".
- Xiaomi stops sending identity codes after ~10 requests in a short time; repeated fresh-profile logins hit that.
- The login form label "Correo/Teléfono/Cuenta Mi" (and 邮箱/手机号码/小米ID) must not count as a phone/SMS step.

In the code: tools/xiaomi-signup/signup-xiaomi.mjs (pickCookies, loginUrlFor, acceptAgreement, handleIdentityGate, open per-account profile); scripts/import_signup.py (unquote/payload_of); app/routes.py import-curl regex already strips quotes.
- The running server does not hot-reload: a change to the panel's import route only applies after restarting it. The import script strips quotes itself, so it works against an old server.

In the code: app/routes.py import_cookie (_bare); per-account bulk import is `for f in ~/.mimo2api-auth/signup/*@*.json; do ./venv/bin/python scripts/import_signup.py "$f"; done` (re-import replaces by user_id; states without cookies exit 2 and are skipped).
