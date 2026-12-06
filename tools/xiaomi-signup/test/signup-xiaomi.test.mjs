import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, statSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import {
  EXIT,
  parseArgs,
  runCli,
  generatePassword,
  mintLocalPart,
  extractCode,
  hasCaptchaHint,
  hasExtraVerificationHint,
  createFileState,
  createMailbox,
  classifyBody,
  pickCookies,
} from '../signup-xiaomi.mjs'

function rng(seed = 1) {
  let s = seed >>> 0
  return (min, max) => {
    s = (Math.imul(s, 1664525) + 1013904223) >>> 0
    return min + (s % (max - min))
  }
}

// ─── Slice A: CLI surface and pure helpers ──────────────────────────────────

test('parseArgs: defaults, mode, and validation', () => {
  const defaults = parseArgs([])
  assert.equal(defaults.mode, null)
  assert.equal(defaults.attempts, 3)
  assert.equal(defaults.codeTimeoutSeconds, 180)
  assert.equal(defaults.captchaTimeoutSeconds, 0)
  assert.equal(defaults.hardCapSeconds, 600)
  assert.equal(defaults.domain, null)
  assert.equal(defaults.email, null)

  const parsed = parseArgs(['--mode', 'login', '--email', 'a@b.test', '--attempts', '2'])
  assert.equal(parsed.mode, 'login')
  assert.equal(parsed.email, 'a@b.test')
  assert.equal(parsed.attempts, 2)

  assert.equal(defaults.noImport, false)
  assert.equal(parseArgs(['--no-import']).noImport, true)

  assert.throws(() => parseArgs(['--mode', 'nope']))
  assert.throws(() => parseArgs(['--bogus']))
  assert.throws(() => parseArgs(['--attempts', '0']))
})

test('runCli without a mode exits config and explains why', () => {
  const out = []
  const err = []
  const code = runCli([], { stdout: (line) => out.push(line), stderr: (line) => err.push(line), randomInt: rng() })

  assert.equal(code, EXIT.config)
  assert.equal(out.length, 0)
  assert.match(err.join('\n'), /--mode/)
})

test('runCli --help prints usage and exits ok', () => {
  const out = []
  const code = runCli(['--help'], { stdout: (line) => out.push(line), stderr: () => {}, randomInt: rng() })

  assert.equal(code, EXIT.ok)
  assert.match(out.join('\n'), /Usage: signup-xiaomi/)
})

test('generated passwords always contain a letter and a digit', () => {
  for (const value of [0, 1, 25, 26, 51, 52]) {
    const password = generatePassword(() => value)
    assert.match(password, /^[A-Za-z0-9]{14}$/)
    assert.match(password, /[A-Za-z]/)
    assert.match(password, /\d/)
  }
})

test('mintLocalPart produces unique addresses on the domain', () => {
  const nextInt = rng(7)
  const used = new Set()
  const first = mintLocalPart(nextInt, used, 'd.test')
  used.add(first)
  const second = mintLocalPart(nextInt, used, 'd.test')

  assert.match(first, /^[a-z0-9._]+@d\.test$/)
  assert.match(second, /^[a-z0-9._]+@d\.test$/)
  assert.notEqual(first, second)
})

test('extractCode prefers a number next to a verification word', () => {
  assert.equal(
    extractCode('<p>Order 999999</p><p>Your verification code: 123456</p>'),
    '123456',
  )
  assert.equal(extractCode('<p>No code here</p>'), null)
})

test('captcha hints do not fire on the one-time-code step', () => {
  assert.equal(hasCaptchaHint('Access Verification Drag to complete the puzzle'), true)
  assert.equal(hasCaptchaHint('Please verify that you are a real person'), true)
  // The email OTP page also says "verification code"; it must not be mistaken for a captcha.
  assert.equal(hasCaptchaHint('Enter your verification code'), false)
  assert.equal(hasCaptchaHint('Your MiMo verification code is 123456'), false)
})

test('extra verification hints flag a phone/SMS step', () => {
  assert.equal(hasExtraVerificationHint('Enter your phone number to receive an SMS'), true)
  assert.equal(hasExtraVerificationHint('请输入短信验证码'), true)
  assert.equal(hasExtraVerificationHint('Verify your email'), false)
})

test('the login form label is not an extra verification step', () => {
  // Verified live: the account field is labelled "Correo/Teléfono/Cuenta Mi";
  // a false hint here also disabled the submit retry.
  assert.equal(hasExtraVerificationHint('Iniciar sesión Correo/Teléfono/Cuenta Mi Contraseña'), false)
  assert.equal(hasExtraVerificationHint('Sign in Email/Phone/Xiaomi Account Password'), false)
  assert.equal(hasExtraVerificationHint('登录 邮箱/手机号码/小米ID 密码'), false)
})

test('file state tracks used addresses, blocked domains, and per-account JSON', () => {
  const dir = mkdtempSync(join(tmpdir(), 'signup-xiaomi-state-'))
  const state = createFileState(dir)

  state.markUsed('a@d.test')
  state.blockDomain('bad.test')
  const loaded = state.load()
  assert.deepEqual(loaded.used, ['a@d.test'])
  assert.deepEqual(loaded.blocked, ['bad.test'])

  state.saveAccount('a@d.test', { status: 'minted' })
  state.saveAccount('a@d.test', { status: 'cookies_captured', service_token: 'st' })
  const file = join(dir, 'a@d.test.json')
  const saved = JSON.parse(readFileSync(file, 'utf8'))
  assert.equal(saved.email, 'a@d.test')
  assert.equal(saved.status, 'cookies_captured')
  assert.equal(saved.service_token, 'st')
  assert.ok(saved.updated_at)
  assert.equal(statSync(file).mode & 0o777, 0o600)
  assert.equal(state.loadAccount('a@d.test').status, 'cookies_captured')
})

// ─── Slice B: signup orchestration ──────────────────────────────────────────

const WORKER = 'https://worker.test/emails'
const CODE_ROW = {
  received_at: '2026-12-06 15:00:00',
  from_addr: 'noreply@xiaomi.com',
  subject: 'Your verification code',
  html: '<p>Your verification code is <b>123456</b></p>',
}

function makeClock(start = 1_000_000) {
  let now = start
  return { now: () => now, sleep: async (ms) => { now += ms }, advance: (ms) => { now += ms } }
}

function response(body) {
  return {
    ok: true,
    status: 200,
    json: async () => body,
    text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
  }
}

function makeFetch({ rows = () => [] } = {}) {
  const calls = []
  const impl = async (url, init = {}) => {
    calls.push({ url: String(url), headers: init.headers || {} })
    return response(rows())
  }
  impl.calls = calls
  return impl
}

const COOKIES = { service_token: 'st-1', user_id: '42', xiaomichatbot_ph: 'ph-1' }

function makeBrowser(script = {}) {
  const calls = { signup: [], login: [] }
  return {
    calls,
    async signup(email, password, getCode) {
      calls.signup.push({ email, password })
      const kind = typeof script.signup === 'function' ? script.signup(email) : (script.signup || 'ok')
      if (kind !== 'ok') return { ok: false, kind }
      const code = await getCode()
      if (!code) return { ok: false, kind: 'code_timeout' }
      return { ok: true, cookies: COOKIES }
    },
    async login(email, password) {
      calls.login.push({ email, password })
      const kind = typeof script.login === 'function' ? script.login(email) : (script.login || 'ok')
      if (kind !== 'ok') return { ok: false, kind }
      return { ok: true, cookies: COOKIES }
    },
  }
}

function harness({ browser, fetchImpl, clock = makeClock(), domains = ['d.test'], token = 't', prompt } = {}) {
  const out = []
  const err = []
  const dir = mkdtempSync(join(tmpdir(), 'signup-xiaomi-'))
  const state = createFileState(dir)
  const mailbox = createMailbox({ workerUrl: WORKER, token, fetchImpl: fetchImpl || makeFetch(), clock })
  const b = browser || makeBrowser()
  return {
    deps: {
      browser: b,
      mailbox,
      clock,
      state,
      prompt,
      stdout: (line) => out.push(line),
      stderr: (line) => err.push(line),
      randomInt: rng(1),
      domains,
    },
    out, err, dir, state, browser: b, clock,
  }
}

test('signup: captures cookies, writes the state file, prints only the email', async () => {
  const h = harness({ fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })
  const code = await runCli(['--mode', 'signup', '--attempts', '1'], h.deps)

  assert.equal(code, EXIT.ok)
  assert.equal(h.out.length, 1)
  const email = h.out[0]
  assert.match(email, /^[a-z0-9._]+@d\.test$/)

  const saved = h.state.loadAccount(email)
  assert.equal(saved.status, 'cookies_captured')
  assert.equal(saved.phase, 'signup')
  assert.equal(saved.password.length, 14)
  assert.equal(saved.service_token, 'st-1')
  assert.equal(saved.user_id, '42')
  assert.equal(saved.xiaomichatbot_ph, 'ph-1')

  assert.equal(h.browser.calls.signup.length, 1)
  assert.equal(h.browser.calls.signup[0].email, email)
  assert.ok(!h.out.join('\n').includes(saved.password), 'the password must not reach stdout')
  assert.ok(!h.err.join('\n').includes(saved.password), 'the password must not reach stderr')
  assert.deepEqual(
    readFileSync(join(h.dir, 'used_emails.txt'), 'utf8').trim().split('\n'),
    [email],
  )
})

test('signup without EMAIL_TOKEN exits config before touching the browser', async () => {
  const h = harness({ token: '' })
  const code = await runCli(['--mode', 'signup', '--attempts', '1'], h.deps)

  assert.equal(code, EXIT.config)
  assert.equal(h.browser.calls.signup.length, 0)
  assert.equal(h.out.length, 0)
})

test('signup with an empty domain list exits config', async () => {
  const h = harness({ domains: [] })
  const code = await runCli(['--mode', 'signup', '--attempts', '1'], h.deps)

  assert.equal(code, EXIT.config)
  assert.equal(h.out.length, 0)
})

test('a code timeout retries with a new address and keeps the partial state', async () => {
  let n = 0
  const browser = makeBrowser({ signup: () => (++n < 2 ? 'code_timeout' : 'ok') })
  const h = harness({ browser, fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })

  const code = await runCli(['--mode', 'signup', '--attempts', '3'], h.deps)

  assert.equal(code, EXIT.ok)
  assert.equal(h.browser.calls.signup.length, 2)
  const emails = h.browser.calls.signup.map((call) => call.email)
  assert.equal(new Set(emails).size, 2)
  assert.equal(h.state.loadAccount(emails[0]).status, 'address_minted')
  assert.equal(h.state.loadAccount(emails[1]).status, 'cookies_captured')
})

test('a rejected domain is blocked and the next attempt uses another domain', async () => {
  const browser = makeBrowser({
    signup: (email) => (email.endsWith('@a.test') ? 'domain_rejected' : 'ok'),
  })
  const h = harness({ browser, domains: ['a.test', 'b.test'], fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })

  const code = await runCli(['--mode', 'signup', '--attempts', '2'], h.deps)

  assert.equal(code, EXIT.ok)
  assert.match(h.out[0], /@b\.test$/)
  assert.deepEqual(
    readFileSync(join(h.dir, 'domains_blocked.txt'), 'utf8').trim().split('\n'),
    ['a.test'],
  )
})

test('a forced domain that is rejected exits rejected and prints nothing', async () => {
  const browser = makeBrowser({ signup: () => 'domain_rejected' })
  const h = harness({ browser, domains: ['a.test'] })

  const code = await runCli(['--mode', 'signup', '--domain', 'a.test', '--attempts', '2'], h.deps)

  assert.equal(code, EXIT.rejected)
  assert.equal(h.out.length, 0)
  assert.deepEqual(
    readFileSync(join(h.dir, 'domains_blocked.txt'), 'utf8').trim().split('\n'),
    ['a.test'],
  )
})

test('a captcha timeout exits captcha and prints nothing', async () => {
  const browser = makeBrowser({ signup: () => 'captcha_timeout' })
  const h = harness({ browser })

  const code = await runCli(['--mode', 'signup', '--attempts', '1'], h.deps)

  assert.equal(code, EXIT.captcha)
  assert.equal(h.out.length, 0)
})

test('a completed signup past the cap is still saved and printed', async () => {
  const clock = makeClock()
  const browser = makeBrowser({
    signup: () => {
      clock.advance(700000)
      return 'ok'
    },
  })
  const h = harness({ browser, clock, fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })

  const code = await runCli(['--mode', 'signup', '--attempts', '1'], h.deps)

  assert.equal(code, EXIT.ok)
  assert.equal(h.out.length, 1)
  assert.equal(h.state.loadAccount(h.out[0]).status, 'cookies_captured')
})

test('a failed attempt past the cap stops the retries', async () => {
  const clock = makeClock()
  const browser = makeBrowser({
    signup: () => {
      clock.advance(700000)
      return 'code_timeout'
    },
  })
  const h = harness({ browser, clock, fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })

  const code = await runCli(['--mode', 'signup', '--attempts', '3'], h.deps)

  assert.equal(code, EXIT.captcha)
  assert.equal(h.browser.calls.signup.length, 1)
  assert.equal(h.out.length, 0)
})

// ─── Auto-import into the pool ─────────────────────────────────────────────

function fakeImport(status = 0) {
  const calls = []
  return { calls, importAccount: async (email) => { calls.push(email); return status } }
}

test('a signup success imports the printed account', async () => {
  const h = harness({ fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })
  const imp = fakeImport()
  const code = await runCli(['--mode', 'signup', '--attempts', '1'], { ...h.deps, importAccount: imp.importAccount })

  assert.equal(code, EXIT.ok)
  assert.deepEqual(imp.calls, h.out)
})

test('a failed import exits import, keeps the capture, and says how to retry', async () => {
  const h = harness({ fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })
  const imp = fakeImport(6)
  const code = await runCli(['--mode', 'signup', '--attempts', '1'], { ...h.deps, importAccount: imp.importAccount })

  assert.equal(code, EXIT.import)
  const email = h.out[0]
  assert.equal(h.state.loadAccount(email).status, 'cookies_captured')
  assert.ok(h.err.some((line) => line.includes(`import_signup.py ${email}`)))
})

test('--no-import skips the import', async () => {
  const h = harness({ fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })
  const imp = fakeImport()
  const code = await runCli(['--mode', 'signup', '--attempts', '1', '--no-import'], { ...h.deps, importAccount: imp.importAccount })

  assert.equal(code, EXIT.ok)
  assert.deepEqual(imp.calls, [])
})

test('a login success imports the account too', async () => {
  const h = harness({ prompt: async () => ({ email: 'me@d.test', password: 'secret-pass' }) })
  const imp = fakeImport()
  const code = await runCli(['--mode', 'login'], { ...h.deps, importAccount: imp.importAccount })

  assert.equal(code, EXIT.ok)
  assert.deepEqual(imp.calls, ['me@d.test'])
})

// ─── Slice C: login orchestration ──────────────────────────────────────────

test('login: captures cookies, writes the state file, prints only the email', async () => {
  const prompt = async () => ({ email: 'me@d.test', password: 'secret-pass' })
  const h = harness({ prompt })

  const code = await runCli(['--mode', 'login'], h.deps)

  assert.equal(code, EXIT.ok)
  assert.deepEqual(h.out, ['me@d.test'])
  assert.equal(h.browser.calls.login.length, 1)
  assert.deepEqual(h.browser.calls.login[0], { email: 'me@d.test', password: 'secret-pass' })

  const saved = h.state.loadAccount('me@d.test')
  assert.equal(saved.phase, 'login')
  assert.equal(saved.status, 'cookies_captured')
  assert.equal(saved.password, 'secret-pass')
  assert.equal(saved.service_token, 'st-1')
  assert.equal(saved.user_id, '42')
  assert.equal(saved.xiaomichatbot_ph, 'ph-1')

  assert.ok(!h.out.join('\n').includes('secret-pass'), 'the password must not reach stdout')
  assert.ok(!h.err.join('\n').includes('secret-pass'), 'the password must not reach stderr')
})

test('login accepts --email and still asks for the password', async () => {
  const hints = []
  const prompt = async (hint) => {
    hints.push(hint.email)
    return { password: 'pw-123456' }
  }
  const h = harness({ prompt })

  const code = await runCli(['--mode', 'login', '--email', 'flag@d.test'], h.deps)

  assert.equal(code, EXIT.ok)
  assert.deepEqual(hints, ['flag@d.test'])
  assert.deepEqual(h.out, ['flag@d.test'])
  assert.equal(h.browser.calls.login[0].email, 'flag@d.test')
})

test('a rejected login exits rejected and prints nothing', async () => {
  const browser = makeBrowser({ login: () => 'rejected' })
  const prompt = async () => ({ email: 'me@d.test', password: 'wrong' })
  const h = harness({ browser, prompt })

  const code = await runCli(['--mode', 'login'], h.deps)

  assert.equal(code, EXIT.rejected)
  assert.equal(h.out.length, 0)
})

test('a login captcha timeout exits captcha and prints nothing', async () => {
  const browser = makeBrowser({ login: () => 'captcha_timeout' })
  const prompt = async () => ({ email: 'me@d.test', password: 'pw' })
  const h = harness({ browser, prompt })

  const code = await runCli(['--mode', 'login'], h.deps)

  assert.equal(code, EXIT.captcha)
  assert.equal(h.out.length, 0)
})

test('login without an interactive prompt exits config before touching the browser', async () => {
  const h = harness()

  const code = await runCli(['--mode', 'login'], h.deps)

  assert.equal(code, EXIT.config)
  assert.equal(h.browser.calls.login.length, 0)
})

// ─── Slice D: browser helpers ───────────────────────────────────────────────

test('classifyBody separates domain, taken-address, and account rejections', () => {
  assert.equal(classifyBody('This email address is not a valid email'), 'domain_rejected')
  assert.equal(classifyBody('This email address is already registered'), 'address_taken')
  assert.equal(classifyBody('Incorrect email or password'), 'rejected')
  assert.equal(
    classifyBody('El usuario o la contraseña que ingresó son incorrectos.'),
    'rejected',
  )
  assert.equal(classifyBody('Enter your password'), null)
})

test('pickCookies extracts the three pool cookies and rejects incomplete sets', () => {
  const cookies = [
    { name: 'serviceToken', value: 'st' },
    { name: 'userId', value: '42' },
    { name: 'xiaomichatbot_ph', value: 'ph' },
    { name: 'other', value: 'x' },
  ]
  assert.deepEqual(pickCookies(cookies), { service_token: 'st', user_id: '42', xiaomichatbot_ph: 'ph' })
  assert.equal(pickCookies(cookies.slice(0, 2)), null)
  assert.equal(pickCookies([]), null)
})

test('pickCookies strips the RFC 6265 quotes the browser jar keeps', () => {
  // Verified live: the jar holds serviceToken and xiaomichatbot_ph as "..."; sent
  // quoted, the ph no longer matches and react/chat answers 401.
  const cookies = [
    { name: 'xiaomichatbot_serviceToken', value: '"st+/="' },
    { name: 'userId', value: '42' },
    { name: 'xiaomichatbot_ph', value: '"ph=="' },
  ]
  assert.deepEqual(pickCookies(cookies), { service_token: 'st+/=', user_id: '42', xiaomichatbot_ph: 'ph==' })
})

test('pickCookies accepts the SSO-prefixed service token cookie', () => {
  const cookies = [
    { name: 'xiaomichatbot_serviceToken', value: 'st' },
    { name: 'userId', value: '42' },
    { name: 'xiaomichatbot_ph', value: 'ph' },
  ]
  assert.deepEqual(pickCookies(cookies), { service_token: 'st', user_id: '42', xiaomichatbot_ph: 'ph' })
})

// ─── Review-fix coverage ────────────────────────────────────────────────────

test('extractCode ignores numbers next to words that merely contain "pin"', () => {
  assert.equal(
    extractCode('<p>Your verification code: 654321 Shipping ref 111111</p>'),
    '654321',
  )
})

test('--domain does not require the domains file', async () => {
  const h = harness({ fetchImpl: makeFetch({ rows: () => [CODE_ROW] }) })
  delete h.deps.domains

  const code = await runCli([
    '--mode', 'signup', '--domain', 'x.test',
    '--domains-file', '/nonexistent/domains.txt', '--attempts', '1',
  ], h.deps)

  assert.equal(code, EXIT.ok)
  assert.match(h.out[0], /@x\.test$/)
})

test('waitForCode can exclude mail older than the anchor', async () => {
  const row = (clock) => ({
    timestamp: Math.floor((clock.now() - 120000) / 1000),
    html: 'code 111111',
  })
  const fetchImpl = (oldRow) => async () => ({ ok: true, status: 200, json: async () => [oldRow] })

  const clock1 = makeClock()
  const strict = createMailbox({ workerUrl: WORKER, token: 't', clock: clock1, fetchImpl: fetchImpl(row(clock1)) })
  assert.equal(await strict.waitForCode('a@d.test', clock1.now(), 1000, { skewMs: 0 }), null)

  const clock2 = makeClock()
  const loose = createMailbox({ workerUrl: WORKER, token: 't', clock: clock2, fetchImpl: fetchImpl(row(clock2)) })
  assert.equal(await loose.waitForCode('a@d.test', clock2.now(), 1000), '111111')
})

test('an email worker 401 is a config error, not a code timeout', async () => {
  const clock = makeClock()
  const mailbox = createMailbox({
    workerUrl: WORKER,
    token: 'bad',
    clock,
    fetchImpl: async () => ({ ok: false, status: 401, json: async () => ({}) }),
  })

  await assert.rejects(() => mailbox.waitForCode('a@d.test', 0, 1000), /401/)
})

test('a mail config failure from the browser step exits config', async () => {
  const browser = makeBrowser({ signup: () => 'config' })
  const h = harness({ browser })

  const code = await runCli(['--mode', 'signup', '--attempts', '1'], h.deps)

  assert.equal(code, EXIT.config)
  assert.equal(h.out.length, 0)
})
