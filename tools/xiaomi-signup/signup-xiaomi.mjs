#!/usr/bin/env node
// Xiaomi/MiMo account probe: email+password login and overseas email signup.
//
// Phase 1 (login) drives the Xiaomi Account login for an existing account and
// captures the three cookies the pool needs. Phase 2 (signup) registers a new
// account with an address on the operator's domains, reading the verification
// code from the mail worker. A human solves the image captcha and any extra
// verification in the visible window; nothing of that is automated.
//
// Both phases write `~/.mimo2api-auth/signup/<email>.json` (0600) with the
// cookies and password, then run scripts/import_signup.py on it, which adds
// the account through the admin panel's import endpoint (--no-import skips it).
//
// stdout: the account email (signup also allows reading email:password from a
// TTY only). Progress and diagnostics go to stderr.

import { spawnSync } from 'node:child_process'
import { randomBytes, randomInt } from 'node:crypto'
import {
  appendFileSync, chmodSync, existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync,
} from 'node:fs'
import { mkdir, rm } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

// import: the account was created and saved, but adding it to the pool failed.
export const EXIT = { ok: 0, config: 2, captcha: 3, code: 4, rejected: 5, page: 6, import: 7 }

const DEFAULT_WORKER_URL = 'https://email-inbound.lohari.workers.dev/emails'
const DEFAULT_DOMAINS_FILE = join(homedir(), 'Documents', 'deepseek-creator account', 'config', 'domains.txt')
const DEFAULT_STATE_DIR = join(homedir(), '.mimo2api-auth', 'signup')
const POLL_MS = 4000
const CLOCK_SKEW_MS = 120000

const FIRST = [
  'juan', 'maria', 'carlos', 'ana', 'miguel', 'laura', 'jose', 'patricia',
  'luis', 'rosa', 'antonio', 'guadalupe', 'francisco', 'teresa', 'pedro',
  'martha', 'alejandro', 'leticia', 'ricardo', 'sandra', 'diego', 'sofia',
  'daniel', 'valeria', 'jorge', 'camila', 'raul', 'isabel', 'hector', 'elena',
]
const LAST = [
  'garcia', 'hernandez', 'lopez', 'martinez', 'gonzalez', 'rodriguez', 'perez',
  'sanchez', 'ramirez', 'torres', 'flores', 'rivera', 'gomez', 'diaz', 'cruz',
  'morales', 'reyes', 'ortiz', 'gutierrez', 'castillo', 'romero', 'vargas',
  'medina', 'silva', 'rojas', 'mendoza', 'guerrero', 'navarro', 'campos', 'rios',
]
const ALNUM = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'

// ─── Pure helpers ───────────────────────────────────────────────────────────

export function parseArgs(argv) {
  const options = {
    mode: null,
    email: null,
    attempts: 3,
    domain: null,
    domainsFile: DEFAULT_DOMAINS_FILE,
    codeTimeoutSeconds: 180,
    captchaTimeoutSeconds: 0,
    hardCapSeconds: 600,
    noImport: false,
    help: false,
  }
  const integer = (name, raw, min) => {
    const value = Number(raw)
    if (!Number.isInteger(value) || value < min) {
      throw new Error(`${name} must be an integer >= ${min}`)
    }
    return value
  }
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i]
    const value = () => {
      const next = argv[++i]
      if (next === undefined) throw new Error(`${arg} needs a value`)
      return next
    }
    switch (arg) {
      case '--mode':
        options.mode = value()
        if (!['login', 'signup'].includes(options.mode)) {
          throw new Error('--mode must be login or signup')
        }
        break
      case '--email': options.email = value(); break
      case '--attempts': options.attempts = integer(arg, value(), 1); break
      case '--domain': options.domain = value(); break
      case '--domains-file': options.domainsFile = value(); break
      case '--code-timeout': options.codeTimeoutSeconds = integer(arg, value(), 1); break
      case '--captcha-timeout': options.captchaTimeoutSeconds = integer(arg, value(), 0); break
      case '--hard-cap': options.hardCapSeconds = integer(arg, value(), 1); break
      case '--no-import': options.noImport = true; break
      case '--help':
      case '-h':
        options.help = true
        break
      default:
        throw new Error(`unknown option: ${arg}`)
    }
  }
  return options
}

export function loadDomains(file) {
  return readFileSync(file, 'utf8')
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith('#'))
}

export function shuffle(items, nextInt) {
  const copy = [...items]
  for (let i = copy.length - 1; i > 0; i--) {
    const j = nextInt(0, i + 1)
    ;[copy[i], copy[j]] = [copy[j], copy[i]]
  }
  return copy
}

export function generatePassword(nextInt) {
  const chars = Array.from({ length: 14 }, () => ALNUM[nextInt(0, ALNUM.length)])
  if (!/[A-Za-z]/.test(chars.join(''))) chars[0] = 'A'
  if (!/\d/.test(chars.join(''))) chars[1] = '7'
  return chars.join('')
}

export function mintLocalPart(nextInt, used, domain) {
  for (let i = 0; i < 200; i++) {
    const first = FIRST[nextInt(0, FIRST.length)]
    const last = LAST[nextInt(0, LAST.length)]
    const n2 = nextInt(10, 100)
    const n4 = nextInt(1000, 10000)
    const year = nextInt(1975, 2003)
    const pattern = nextInt(0, 7)
    const local = [
      `${first}.${last}`,
      `${first}${last}${n2}`,
      `${last}_${first}${n2}`,
      `${first}${n4}`,
      `${first[0]}.${last}${n2}`,
      `${first}_${last}${year}`,
      `${first[0]}${last}`,
    ][pattern]
    const email = `${local}@${domain}`
    if (!used.has(email)) return email
  }
  throw new Error(`no unique address on ${domain}`)
}

function stripHtml(raw) {
  return String(raw || '')
    .replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/g, ' ')
    .replace(/&amp;/g, '&')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/\s+/g, ' ')
    .trim()
}

export function extractCode(raw) {
  const text = stripHtml(raw)
  const matches = [...text.matchAll(/(?<!\d)(\d{6})(?!\d)/g)]
  if (!matches.length) return null
  // Word boundaries: 'pin' must not match inside 'shipping', 'code' not inside 'decode'.
  const words = [...text.matchAll(/\b(?:code|verification|verify|otp|pin)\b|código|codigo/gi)]
    .map((match) => match.index)
  if (!words.length) return matches[0][1]
  let best = null
  for (const match of matches) {
    const distance = Math.min(...words.map((index) => Math.abs(index - match.index)))
    if (distance <= 60 && (!best || distance < best.distance)) {
      best = { code: match[1], distance }
    }
  }
  return best ? best.code : matches[0][1]
}

// A captcha page, not the email one-time-code step: the OTP page also says
// "verification code", so that string must never count as a captcha hint.
const CAPTCHA_HINTS = [
  'access verification', 'drag to complete', 'complete the operation',
  'verify that you are a real person', 'complete the puzzle', 'captcha',
  'verificación de acceso', 'arrastra', 'completa la operación', 'captcha',
]
// Specific phrases only: the login field itself is labelled
// "Correo/Teléfono/Cuenta Mi" / "邮箱/手机号码/小米ID".
const EXTRA_VERIFICATION_HINTS = [
  'sms', 'phone number', 'phone verification', 'número de teléfono',
  'verificar teléfono', 'verifica tu teléfono', '短信', '验证手机',
]

export function hasCaptchaHint(text) {
  const body = String(text || '').toLowerCase()
  return CAPTCHA_HINTS.some((hint) => body.includes(hint))
}

export function hasExtraVerificationHint(text) {
  const body = String(text || '').toLowerCase()
  return EXTRA_VERIFICATION_HINTS.some((hint) => body.includes(hint))
}

const DOMAIN_HINTS = [
  'invalid email', 'not a valid email', 'unsupported domain', 'domain is not',
  'correo inválido', 'correo invalido', 'dominio no permitido',
]
const ADDRESS_TAKEN_HINTS = [
  'already registered', 'already exists', 'already in use', 'email is taken',
  'ya está registrado', 'ya esta registrado', 'ya existe', 'correo ya registrado',
]
// Account-level failures: retrying with another address would not help.
const REJECT_HINTS = [
  'incorrect email or password', 'wrong password', 'invalid password',
  'incorrect password', 'username or password',
  // Verified live: "El usuario o la contraseña que ingresó son incorrectos."
  'usuario o la contraseña', 'son incorrectos',
  'contraseña incorrecta', 'account is blocked', 'account blocked',
]

export function classifyBody(text) {
  const body = String(text || '').toLowerCase()
  if (DOMAIN_HINTS.some((hint) => body.includes(hint))) return 'domain_rejected'
  if (ADDRESS_TAKEN_HINTS.some((hint) => body.includes(hint))) return 'address_taken'
  if (REJECT_HINTS.some((hint) => body.includes(hint))) return 'rejected'
  return null
}

export function pickCookies(cookies) {
  // The jar keeps RFC 6265 quoted values ("..."); MiMo needs them bare, or the
  // ph stops matching and react/chat answers 401.
  const unquote = (value) => String(value ?? '').replace(/^"(.*)"$/, '$1')
  const byName = new Map((cookies || []).map((cookie) => [cookie.name, unquote(cookie.value)]))
  // Xiaomi's SSO sets the service cookie as `<sid>_serviceToken`
  // (xiaomichatbot_serviceToken); older sessions have it as serviceToken.
  const service_token = byName.get('serviceToken') || byName.get('xiaomichatbot_serviceToken')
  const user_id = byName.get('userId')
  const xiaomichatbot_ph = byName.get('xiaomichatbot_ph')
  if (!service_token || !user_id || !xiaomichatbot_ph) return null
  return { service_token, user_id, xiaomichatbot_ph }
}

// ─── State ──────────────────────────────────────────────────────────────────

export function createFileState(dir) {
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const usedFile = join(dir, 'used_emails.txt')
  const blockedFile = join(dir, 'domains_blocked.txt')
  const read = (file) => {
    if (!existsSync(file)) return []
    return readFileSync(file, 'utf8').split('\n').map((line) => line.trim()).filter(Boolean)
  }
  const accountFile = (email) => join(dir, `${email}.json`)
  return {
    load: () => ({ used: read(usedFile), blocked: read(blockedFile) }),
    markUsed: (email) => appendFileSync(usedFile, `${email}\n`),
    blockDomain: (domain) => appendFileSync(blockedFile, `${domain}\n`),
    saveAccount(email, data) {
      const file = accountFile(email)
      let previous = {}
      if (existsSync(file)) {
        try {
          previous = JSON.parse(readFileSync(file, 'utf8'))
        } catch {
          previous = {}
        }
      }
      const payload = {
        ...previous,
        ...data,
        email,
        updated_at: new Date().toISOString(),
      }
      writeFileSync(file, `${JSON.stringify(payload, null, 2)}\n`, { mode: 0o600 })
      chmodSync(file, 0o600)
      return file
    },
    loadAccount(email) {
      const file = accountFile(email)
      if (!existsSync(file)) return null
      return JSON.parse(readFileSync(file, 'utf8'))
    },
  }
}

// ─── Mailbox ────────────────────────────────────────────────────────────────

function parseSqliteUtc(value) {
  const stamp = Date.parse(`${String(value).replace(' ', 'T')}Z`)
  return Number.isFinite(stamp) ? stamp : 0
}

function parseUnix(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return 0
  return number > 10_000_000_000 ? number : number * 1000
}

function rowTime(row) {
  if (row?.received_at) return parseSqliteUtc(row.received_at)
  if (row?.timestamp !== undefined) return parseUnix(row.timestamp)
  return 0
}

function isRecent(row, since, skewMs = CLOCK_SKEW_MS) {
  const stamp = rowTime(row)
  return !stamp || stamp >= since - skewMs
}

class MailboxAuthError extends Error {
  constructor(message) {
    super(message)
    this.name = 'MailboxAuthError'
  }
}

export function createMailbox({
  workerUrl = DEFAULT_WORKER_URL,
  token = '',
  fetchImpl = globalThis.fetch,
  clock,
} = {}) {
  const workerRows = async (email) => {
    const url = new URL(workerUrl)
    url.searchParams.set('to', email)
    url.searchParams.set('limit', '10')
    const response = await fetchImpl(url, {
      headers: {
        Authorization: `Bearer ${token}`,
        // Cloudflare in front of the worker rejects non-browser clients (403).
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
          + 'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36',
        Accept: 'application/json',
      },
      signal: AbortSignal.timeout(10000),
    })
    if ([401, 403, 404].includes(response.status)) {
      throw new MailboxAuthError(`mailbox HTTP ${response.status}; check EMAIL_TOKEN and EMAIL_WORKER_URL`)
    }
    if (!response.ok) throw new Error(`mailbox HTTP ${response.status}`)
    const rows = await response.json()
    if (!Array.isArray(rows)) throw new MailboxAuthError('mailbox returned an unexpected payload')
    return rows
  }

  const waitForCode = async (email, since, timeoutMs, { skewMs } = {}) => {
    const deadline = clock.now() + timeoutMs
    while (clock.now() <= deadline) {
      let rows = []
      try {
        rows = await workerRows(email)
      } catch (error) {
        if (error?.name === 'MailboxAuthError') throw error
        rows = []
      }
      for (const row of rows) {
        if (!isRecent(row, since, skewMs)) continue
        const code = extractCode(row.html) || extractCode(row.text)
        if (code) return code
      }
      await clock.sleep(POLL_MS)
    }
    return null
  }

  return { hasToken: Boolean(token), waitForCode }
}

// ─── Apostate browser adapter ───────────────────────────────────────────────
//
// Heuristics, not verified DOM: Xiaomi's login/register pages are a React app
// and their markup is not public. Every step is best-effort and the human is
// sitting in front of the visible window: anything the selectors miss can be
// completed by hand, and the success signal is always the aistudio cookie set,
// never a specific button or URL.

const REGISTER_URL = 'https://account.xiaomi.com/pass/register?sid=xiaomichatbot'
const AISTUDIO_URL = 'https://aistudio.xiaomimimo.com/'
// The service's own loginUrl carries a signed callback (/sts?sign=...); a bare
// serviceLogin callback is unsigned and /sts answers 401.
const AISTUDIO_INFO = 'https://aistudio.xiaomimimo.com/open-apis/user/info'
// Authentication probe: 200 only once the session (and first-login consent) is valid.
const AISTUDIO_USER = 'https://aistudio.xiaomimimo.com/open-apis/user/mi/get'
const EMAIL_SELECTORS = [
  'input[type=email]',
  'input[name=email]',
  'input[name=account]',
  'input[autocomplete=username]',
  'input[placeholder*="email" i]',
  'input[placeholder*="correo" i]',
  'input[placeholder*="usuario" i]',
]
// Anchored: the page also has nav links named "Iniciar sesión"/"Registrarse"
// and "Iniciar sesión con Google"; unanchored matches click the wrong element.
const SUBMIT = /^(sign in|log in|log-in|iniciar sesión|iniciar sesion|entrar|continue|continuar|next|siguiente)$/i
const CREATE = /^(siguiente|next|continuar|continue|crear cuenta|create account|registrarse|register|sign up)$/i
const VERIFY = /^(verify|verificar|confirm|confirmar|continue|continuar|next|siguiente|create|crear)$/i

export function createApostateBrowser({
  profileRoot = join(homedir(), '.mimo2api-auth', 'profiles'),
  // Root for one persistent login profile per account: it keeps Xiaomi's device
  // trust, so the identity email is not re-triggered on every run. Per account,
  // because a reused session would hand one account's cookies to another.
  loginProfile = null,
  stderr = () => {},
} = {}) {
  const open = async (tag, account = null) => {
    const { launchPersistentContext } = await import('@heretic-tech/apostate')
    const persistent = Boolean(loginProfile && tag === 'login' && account)
    const dir = persistent
      ? join(loginProfile, account.toLowerCase())
      : join(profileRoot, `xiaomi-${tag}-${randomBytes(6).toString('hex')}`)
    if (persistent) {
      await mkdir(dir, { recursive: true, mode: 0o700 })
    } else {
      await rm(dir, { recursive: true, force: true }).catch(() => {})
      await mkdir(dir, { recursive: true, mode: 0o700 })
    }
    // A persistent profile must keep its fingerprint too: a new seed is a new
    // device to Xiaomi, which re-triggers the identity email on every login.
    let fingerprint = randomInt(10000, 100000)
    if (persistent) {
      const seedFile = join(dir, '.apostate-seed')
      const saved = existsSync(seedFile) ? Number(readFileSync(seedFile, 'utf8').trim()) : NaN
      if (Number.isInteger(saved)) fingerprint = saved
      else writeFileSync(seedFile, `${fingerprint}\n`, { mode: 0o600 })
    }
    const context = await launchPersistentContext(dir, {
      fingerprint,
      fingerprintPlatform: 'macos',
      headless: false,
      timeout: 60000,
      args: ['--fingerprint-noise'],
    })
    const page = context.pages()[0] || await context.newPage()
    return { context, page, dir, tag, warned: new Set(), persistent }
  }

  const finish = async (session) => {
    await session.context.close().catch(() => {})
    if (!session.persistent) await rm(session.dir, { recursive: true, force: true }).catch(() => {})
  }

  const bodyText = (page) => page.locator('body').innerText().catch(() => '')

  const goto = async (page, url) => {
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 })
    await page.waitForTimeout(1500)
  }

  const clickButton = async (page, pattern) => {
    // Buttons first: nav links repeat the submit's words and come earlier in
    // the DOM on Xiaomi's pages.
    for (const selector of ['button', '[role=button]', 'a']) {
      const targets = page.locator(selector).filter({ hasText: pattern })
      const count = await targets.count().catch(() => 0)
      for (let i = 0; i < count; i++) {
        const target = targets.nth(i)
        if (!(await target.isVisible().catch(() => false))) continue
        await target.click({ timeout: 8000 }).catch(async () => {
          await target.evaluate((element) => element.click()).catch(() => {})
        })
        return true
      }
    }
    return false
  }

  const fillFirst = async (page, selectors, value) => {
    for (const selector of selectors) {
      const locator = page.locator(selector).first()
      if (!(await locator.isVisible().catch(() => false))) continue
      await locator.fill(value, { timeout: 5000 }).catch(() => {})
      return true
    }
    return false
  }

  const checkBoxes = async (page) => {
    const boxes = page.locator('input[type=checkbox]')
    const count = await boxes.count().catch(() => 0)
    for (let i = 0; i < count; i++) {
      const box = boxes.nth(i)
      if (!(await box.isVisible().catch(() => false))) continue
      if (!(await box.isChecked().catch(() => false))) await box.check({ force: true }).catch(() => {})
    }
  }

  const dismissCookieBanner = async (page) => {
    await clickButton(page, /aceptar cookies|accept cookies|accept all|aceptar todo/i)
  }

  const warnOnce = (session, key, line) => {
    if (session.warned.has(key)) return
    session.warned.add(key)
    stderr(line)
  }

  const collectCookies = async (context) => {
    // All cookies of the aistudio domain, path-scoped ones included: the API
    // credential can live on a sub-path that context.cookies(url) misses.
    const all = await context.cookies().catch(() => [])
    const mine = all.filter((cookie) => String(cookie.domain || '').endsWith('xiaomimimo.com'))
    return pickCookies(mine)
  }

  const otpInputs = async (page) => {
    const groups = [
      page.locator('input[autocomplete=one-time-code]'),
      page.locator('input[inputmode=numeric]'),
      page.locator('input[maxlength="6"]'),
      page.locator('input[aria-label*="code" i]'),
      page.locator('input[aria-label*="código" i]'),
    ]
    for (const group of groups) {
      const count = await group.count().catch(() => 0)
      for (let i = 0; i < count; i++) {
        if (await group.nth(i).isVisible().catch(() => false)) return group
      }
    }
    return null
  }

  const fillOtp = async (page, inputs, code, { pressEnter = true } = {}) => {
    const visible = []
    const count = await inputs.count().catch(() => 0)
    for (let i = 0; i < count; i++) {
      const input = inputs.nth(i)
      if (await input.isVisible().catch(() => false)) visible.push(input)
    }
    if (visible.length >= code.length) {
      for (let i = 0; i < code.length; i++) await visible[i].fill(code[i]).catch(() => {})
    } else if (visible.length) {
      await visible[0].fill(code).catch(() => {})
    }
    await page.waitForTimeout(300)
    if (pressEnter) await page.keyboard.press('Enter').catch(() => {})
  }

  const waitForOtpStep = async (session, captchaTimeoutMs, retrySubmit) => {
    const cap = captchaTimeoutMs > 0 ? captchaTimeoutMs : Number.POSITIVE_INFINITY
    const start = Date.now()
    const deadline = start + cap
    let retried = false
    while (Date.now() <= deadline) {
      const inputs = await otpInputs(session.page)
      if (inputs) return { ok: true, inputs }
      const body = await bodyText(session.page)
      let warned = false
      if (hasCaptchaHint(body)) {
        warnOnce(session, 'captcha', 'captcha de Xiaomi en pantalla; resolvelo en la ventana visible')
        warned = true
      }
      if (hasExtraVerificationHint(body)) {
        warnOnce(session, 'extra', 'Xiaomi pide verificación extra (teléfono/SMS); resolvela a mano o abortá')
        warned = true
      }
      const kind = classifyBody(body)
      if (kind) return { ok: false, kind }
      // The submit is a plain button whose click can be swallowed before React
      // hydrates; one Enter in the password field after 8 s retries the form.
      if (!retried && retrySubmit && !warned && Date.now() - start > 8000) {
        retried = true
        await retrySubmit()
      }
      await session.page.waitForTimeout(1000)
    }
    const body = await bodyText(session.page)
    return { ok: false, kind: hasCaptchaHint(body) ? 'captcha_timeout' : 'page' }
  }

  // null = aistudio answered without a loginUrl, i.e. the profile already holds
  // a valid session (user/info then answers 404 instead of 401 + loginUrl).
  const loginUrlFor = async (page) => {
    const response = await page.request.get(AISTUDIO_INFO).catch(() => null)
    const body = response ? await response.json().catch(() => ({})) : {}
    return body.loginUrl || null
  }

  // First-login agreement (age 18+ and terms), verified live: the SPA opens the
  // modal only from its own "Sign in" button, and its inputs are appearance-none,
  // so check() does not reach React; clicking the labels does. Confirming sends
  // POST /open-apis/agreement/event. Returns true once the modal is gone or was
  // never needed.
  const acceptAgreement = async (session) => {
    const page = session.page
    const radio = page.locator('input[name="agreement-age-choice"][value="adult"]').first()
    if (!(await radio.isVisible().catch(() => false))) {
      const signIn = page.locator('button, a').filter({ hasText: /^(sign in|iniciar sesión)$/i }).first()
      if (!(await signIn.isVisible().catch(() => false))) return true
      await signIn.click().catch(() => {})
      await page.waitForTimeout(4000)
      if (!(await radio.isVisible().catch(() => false))) return true
    }
    await page.locator('label:has(input[name="agreement-age-choice"][value="adult"])').first().click().catch(() => {})
    // position: the label also holds the agreement links; click its left edge
    await page.locator('label[for="agreement-consent-checkbox"]').first().click({ position: { x: 2, y: 8 } }).catch(() => {})
    const confirm = page.locator('[data-track-id="agreement_confirm_btn"]').first()
    for (let i = 0; i < 10 && (await confirm.isDisabled().catch(() => true)); i++) await page.waitForTimeout(300)
    await confirm.click({ timeout: 8000 }).catch(() => {})
    await page.waitForTimeout(3000)
    const accepted = !(await radio.isVisible().catch(() => false))
    stderr(accepted ? 'acuerdo de usuario aceptado (mayor de 18)' : 'no pude aceptar el acuerdo; aceptalo a mano en la ventana')
    return accepted
  }

  const handleIdentityGate = async (session, getCode) => {
    const page = session.page
    stderr('Xiaomi pide verificar la identidad por email; enviando código')
    const sent = (await clickButton(page, /obtener código|get code|send code/i))
      || (await clickButton(page, /^enviar$|^send$/i))
    if (!sent) stderr('no encontré el botón para enviar el código de identidad')
    if (!getCode) {
      stderr('sin EMAIL_TOKEN: ingresá el código de identidad a mano en la ventana')
      return false
    }
    // Only mail sent after the click counts: a previous run's code otherwise
    // wins the race and the gate silently rejects it.
    const code = await getCode(Date.now() - 1000, { skewMs: 2000 })
    if (!code) {
      stderr('no llegó el código de identidad; completalo a mano en la ventana')
      return false
    }
    const ticket = page.locator('input[name=ticket]').first()
    if (await ticket.isVisible().catch(() => false)) {
      await ticket.fill(String(code))
    } else {
      const inputs = await otpInputs(page)
      if (inputs) await fillOtp(page, inputs, String(code), { pressEnter: false })
    }
    await clickButton(page, /^(enviar|send|verificar|verify)$/i)
    await page.waitForTimeout(4000)
    return !page.url().includes('identity/verifyEmail')
  }

  const sessionLooksValid = async (session) => {
    const response = await session.page.request.get(AISTUDIO_USER).catch(() => null)
    return Boolean(response && response.status() === 200)
  }

  const waitForSession = async (session, captchaTimeoutMs, { getCode, retrySubmit } = {}) => {
    const cap = captchaTimeoutMs > 0 ? captchaTimeoutMs : 600000
    const start = Date.now()
    const deadline = start + cap
    let nudged = false
    let retried = false
    let identityDone = false
    let identityAttempts = 0
    let agreementDone = false
    while (Date.now() <= deadline) {
      if (!identityDone && session.page.url().includes('identity/verifyEmail')) {
        identityAttempts += 1
        const progressed = await handleIdentityGate(session, getCode)
        identityDone = progressed || identityAttempts >= 2
        if (!identityDone) stderr('reintentando la verificación de identidad')
        continue
      }
      const cookies = await collectCookies(session.context)
      if (cookies) {
        // SSO cookies exist; open the SPA itself (the /sts redirect lands on a
        // JSON endpoint of the same host) so the first-login agreement can show.
        const here = new URL(session.page.url())
        if (here.hostname !== 'aistudio.xiaomimimo.com' || here.pathname.startsWith('/open-apis')) {
          await goto(session.page, AISTUDIO_URL).catch(() => {})
        }
        if (!agreementDone) agreementDone = await acceptAgreement(session)
        if (await sessionLooksValid(session)) {
          // Accepting the agreement can set or rotate the session cookie:
          // re-read it instead of returning the pre-consent snapshot.
          const fresh = await collectCookies(session.context)
          if (fresh) return { ok: true, cookies: fresh }
        }
        await session.page.waitForTimeout(2000)
        continue
      }
      const body = await bodyText(session.page)
      let warned = false
      if (hasCaptchaHint(body)) {
        warnOnce(session, 'captcha', 'captcha de Xiaomi en pantalla; resolvelo en la ventana visible')
        warned = true
      }
      // the email identity page is handled above; its copy is not a phone step
      if (hasExtraVerificationHint(body) && !session.page.url().includes('identity/verifyEmail')) {
        warnOnce(session, 'extra', 'Xiaomi pide verificación extra (teléfono/SMS); resolvela a mano o abortá')
        warned = true
      }
      const kind = classifyBody(body)
      if (kind) return { ok: false, kind }
      if (!retried && retrySubmit && !warned && Date.now() - start > 8000) {
        retried = true
        await retrySubmit()
      }
      if (!nudged && !warned && Date.now() - start > 10000
        && !session.page.url().includes('identity/verifyEmail')) {
        nudged = true
        if (!session.page.url().includes('aistudio.xiaomimimo.com')) {
          stderr('abriendo aistudio para completar la sesión')
          await goto(session.page, AISTUDIO_URL).catch(() => {})
        }
      }
      await session.page.waitForTimeout(1500)
    }
    const body = await bodyText(session.page)
    return { ok: false, kind: hasCaptchaHint(body) ? 'captcha_timeout' : 'page' }
  }

  return {
    async login(email, password, { captchaTimeoutMs = 0, getCode } = {}) {
      const session = await open('login', email)
      try {
        const target = await loginUrlFor(session.page)
        if (!target) {
          stderr('el perfil ya tiene una sesión de aistudio vigente; la reutilizo')
          await goto(session.page, AISTUDIO_URL)
          return await waitForSession(session, captchaTimeoutMs, { getCode })
        }
        await goto(session.page, target)
        await dismissCookieBanner(session.page)
        // A persistent profile's passToken can finish the SSO with no form.
        if (!(await session.page.locator(EMAIL_SELECTORS.join(', ')).first().isVisible().catch(() => false))) {
          return await waitForSession(session, captchaTimeoutMs, { getCode })
        }
        if (!(await fillFirst(session.page, EMAIL_SELECTORS, email))) {
          stderr('no encontré el campo de email del login; completalo a mano en la ventana')
        }
        const passwordInput = session.page.locator('input[type=password]').first()
        if (!(await passwordInput.isVisible().catch(() => false))) {
          await clickButton(session.page, SUBMIT)
          await passwordInput.waitFor({ state: 'visible', timeout: 15000 }).catch(() => {})
        }
        await fillFirst(session.page, ['input[type=password]'], password)
        await checkBoxes(session.page)
        await clickButton(session.page, SUBMIT)
        return await waitForSession(session, captchaTimeoutMs, {
          getCode,
          retrySubmit: () => passwordInput.press('Enter').catch(() => {}),
        })
      } catch {
        return { ok: false, kind: 'page' }
      } finally {
        await finish(session)
      }
    },

    async signup(email, password, getCode, { captchaTimeoutMs = 0 } = {}) {
      const session = await open('signup')
      try {
        await goto(session.page, (await loginUrlFor(session.page)) || REGISTER_URL)
        await dismissCookieBanner(session.page)
        // The register link keeps the signed callback from the login page.
        if (!(await clickButton(session.page, /^(registrarse|sign up|register|crear cuenta)$/i))) {
          await goto(session.page, REGISTER_URL)
        }
        await session.page.waitForTimeout(1500)
        await clickButton(session.page, /use an email|email address|correo electrónico|usar un correo/i)
        await session.page.waitForTimeout(1200)
        if (!(await fillFirst(session.page, EMAIL_SELECTORS, email))) {
          stderr('no encontré el campo de email del registro; completalo a mano en la ventana')
        }
        await session.page.locator('input[type=password]').first()
          .waitFor({ state: 'visible', timeout: 15000 }).catch(() => {})
        const passwords = session.page.locator('input[type=password]')
        const count = await passwords.count().catch(() => 0)
        for (let i = 0; i < count; i++) {
          const input = passwords.nth(i)
          if (await input.isVisible().catch(() => false)) await input.fill(password).catch(() => {})
        }
        await checkBoxes(session.page)
        await clickButton(session.page, CREATE)
        const otp = await waitForOtpStep(
          session,
          captchaTimeoutMs,
          () => session.page.locator('input[type=password]').last().press('Enter').catch(() => {}),
        )
        if (!otp.ok) return otp
        const code = await getCode()
        if (!code) return { ok: false, kind: 'code_timeout' }
        await fillOtp(session.page, otp.inputs, String(code))
        await clickButton(session.page, VERIFY)
        return await waitForSession(session, captchaTimeoutMs, { getCode })
      } catch (error) {
        return { ok: false, kind: error?.name === 'MailboxAuthError' ? 'config' : 'page' }
      } finally {
        await finish(session)
      }
    },
  }
}

// ─── Orchestration ──────────────────────────────────────────────────────────

function exitFor(kind) {
  switch (kind) {
    case 'captcha_timeout':
    case 'hard_cap': return EXIT.captcha
    case 'code_timeout': return EXIT.code
    case 'rejected':
    case 'domain_rejected':
    case 'address_taken': return EXIT.rejected
    case 'config': return EXIT.config
    default: return EXIT.page
  }
}

async function safe(call) {
  try {
    const result = await call()
    return result && typeof result === 'object' ? result : { ok: false, kind: 'page' }
  } catch {
    return { ok: false, kind: 'page' }
  }
}

async function importCaptured(email, { importAccount, stderr }) {
  if (!importAccount) return EXIT.ok
  if (await importAccount(email) === 0) return EXIT.ok
  stderr(`import failed; the account is saved. Retry: ./venv/bin/python scripts/import_signup.py ${email}`)
  return EXIT.import
}

export async function run(options, deps) {
  const {
    browser, mailbox, clock, stdout, stderr, randomInt: nextInt, domains = [],
  } = deps
  const state = deps.state || (deps.stateFactory ? deps.stateFactory() : null)
  if (!state) {
    stderr('no state store available')
    return EXIT.config
  }
  const captchaTimeoutMs = options.captchaTimeoutSeconds * 1000

  if (options.mode === 'login') {
    return runLogin(options, { ...deps, state }, captchaTimeoutMs)
  }

  if (!mailbox.hasToken) {
    stderr('EMAIL_TOKEN is required for the email worker')
    return EXIT.config
  }
  if (!options.domain && domains.length === 0) {
    stderr('the domain list is empty')
    return EXIT.config
  }

  const saved = state.load()
  const used = new Set(saved.used)
  const blocked = new Set(saved.blocked)
  let usable = options.domain ? [options.domain] : domains.filter((domain) => !blocked.has(domain))
  if (usable.length === 0) {
    stderr('no usable domains left')
    return EXIT.config
  }

  let domainIndex = 0
  let lastKind = null

  for (let attempt = 1; attempt <= options.attempts; attempt++) {
    if (usable.length === 0) {
      lastKind = 'rejected'
      break
    }
    let email
    try {
      const domain = usable[domainIndex % usable.length]
      domainIndex += 1
      email = mintLocalPart(nextInt, used, domain)
    } catch {
      stderr('could not mint an address')
      lastKind = 'page'
      continue
    }
    used.add(email)
    state.markUsed(email)
    const password = generatePassword(nextInt)
    state.saveAccount(email, { phase: 'signup', status: 'address_minted', password })

    const attemptStart = clock.now()
    const overCap = () => clock.now() - attemptStart > options.hardCapSeconds * 1000
    stderr(`attempt ${attempt}/${options.attempts}: ${email}`)

    const getCode = async (since, waitOptions) => {
      try {
        // Anchor the lookback at the attempt start: the mail is sent on form
        // submission, which can precede the OTP step by minutes (human captcha).
        // The identity gate passes its own fresh anchor.
        return await mailbox.waitForCode(email, since ?? attemptStart, options.codeTimeoutSeconds * 1000, waitOptions)
      } catch (error) {
        if (error?.name === 'MailboxAuthError') throw error
        return null
      }
    }

    const result = await safe(() => browser.signup(email, password, getCode, { captchaTimeoutMs }))
    if (!result.ok) {
      lastKind = result.kind || 'page'
      stderr(`signup failed: ${lastKind}`)
      if (lastKind === 'config') {
        stderr('the email worker rejected the request; check EMAIL_TOKEN and EMAIL_WORKER_URL')
        return EXIT.config
      }
      if (lastKind === 'domain_rejected') {
        const domain = email.split('@')[1]
        state.blockDomain(domain)
        usable = usable.filter((item) => item !== domain)
        stderr(`domain blocked: ${domain}`)
        if (options.domain) break
      }
      if (lastKind === 'rejected') break
      if (overCap()) {
        lastKind = 'hard_cap'
        stderr('attempt hard cap reached')
        break
      }
      continue
    }

    // A late success is still a success: save the capture instead of discarding it.
    state.saveAccount(email, { phase: 'signup', status: 'cookies_captured', ...result.cookies })
    stdout(email)
    stderr(`cookies captured for ${email}`)
    return importCaptured(email, deps)
  }

  return lastKind ? exitFor(lastKind) : EXIT.page
}

async function runLogin(options, deps, captchaTimeoutMs) {
  const { browser, state, stdout, stderr, prompt, mailbox, clock } = deps
  if (!prompt) {
    stderr('login mode needs an interactive prompt for the account password')
    return EXIT.config
  }
  const answers = await prompt({ email: options.email })
  const email = options.email || answers?.email
  const password = answers?.password
  if (!email || !password) {
    stderr('email and password are required')
    return EXIT.config
  }
  const getCode = mailbox && mailbox.hasToken
    ? async (since, waitOptions) => {
        try {
          return await mailbox.waitForCode(email, since ?? clock.now() - 1000, 120000, waitOptions)
        } catch {
          return null
        }
      }
    : undefined

  const result = await safe(() => browser.login(email, password, { captchaTimeoutMs, getCode }))
  if (!result.ok) {
    stderr(`login failed: ${result.kind || 'page'}`)
    return exitFor(result.kind || 'page')
  }

  state.saveAccount(email, { phase: 'login', status: 'cookies_captured', password, ...result.cookies })
  stdout(email)
  stderr(`cookies captured for ${email}`)
  return importCaptured(email, deps)
}

// ─── CLI ────────────────────────────────────────────────────────────────────

const USAGE = `Usage: signup-xiaomi [options]

Phase 1 (--mode login): log in to an existing Xiaomi account with email and
password, capture the three MiMo cookies, and write the account state file.
Phase 2 (--mode signup): register a new account with an address on your own
domains, read the verification code from the mail worker, and write the state.

On success the tool runs scripts/import_signup.py, which validates the account
through the admin panel (the server must be running) and adds it to the pool.
A human solves the captcha and any phone/SMS step in the visible browser
window; nothing of that is automated.

Options:
  --mode login|signup       required
  --email EMAIL             login email (otherwise prompted)
  --attempts N              attempts per signup (default 3)
  --domain DOMAIN           force one domain
  --domains-file FILE       domain list (default: the Qwen2API list)
  --code-timeout SECONDS    verification code wait (default 180)
  --captcha-timeout SEC     cap for a captcha/extra step (0 = up to the 600 s hard cap)
  --hard-cap SECONDS        per-attempt hard cap (default 600)
  --no-import               only save the state file; do not add it to the pool
  --help                    show this help

Environment: EMAIL_WORKER_URL, EMAIL_TOKEN (read from the environment or the tool's .env).
`

export function runCli(argv, deps) {
  let options
  try {
    options = parseArgs(argv)
  } catch (error) {
    deps.stderr(error.message)
    return EXIT.config
  }
  if (options.help) {
    deps.stdout(USAGE.trimEnd())
    return EXIT.ok
  }
  if (!options.mode) {
    deps.stderr('--mode login|signup is required')
    return EXIT.config
  }

  let domains = deps.domains
  if (options.mode === 'signup' && !domains && !options.domain) {
    try {
      domains = loadDomains(options.domainsFile)
    } catch (error) {
      deps.stderr(`cannot read domains file ${options.domainsFile}: ${error.message}`)
      return EXIT.config
    }
    domains = shuffle(domains, deps.randomInt)
  }
  return run(options, { ...deps, domains, importAccount: options.noImport ? undefined : deps.importAccount })
}

// ─── Entry point ────────────────────────────────────────────────────────────

function makePrompt() {
  const askLine = async (question) => {
    const { createInterface } = await import('node:readline/promises')
    const rl = createInterface({ input: process.stdin, output: process.stderr })
    try {
      return (await rl.question(question)).trim()
    } finally {
      rl.close()
    }
  }
  const askHidden = (question) => new Promise((resolve) => {
    process.stderr.write(question)
    const stdin = process.stdin
    const wasRaw = stdin.isRaw
    let value = ''
    let escape = false
    const restore = () => {
      stdin.setRawMode(Boolean(wasRaw))
      stdin.pause()
      stdin.removeListener('data', onData)
      stdin.removeListener('end', onEnd)
      stdin.removeListener('error', onEnd)
    }
    const done = (answer) => {
      restore()
      process.stderr.write('\n')
      resolve(answer)
    }
    const onEnd = () => done('')
    const onData = (chunk) => {
      for (const char of chunk) {
        if (escape) {
          if (/[A-Za-z~]/.test(char)) escape = false
          continue
        }
        if (char === '\u001b') {
          escape = true
          continue
        }
        if (char === '\r' || char === '\n') {
          done(value)
          return
        }
        if (char === '\u0003') {
          restore()
          process.exit(130)
        }
        if (char === '\u007f' || char === '\b') {
          value = value.slice(0, -1)
          continue
        }
        if (char < ' ') continue
        value += char
      }
    }
    stdin.setRawMode(true)
    stdin.resume()
    stdin.setEncoding('utf8')
    stdin.on('data', onData)
    stdin.once('end', onEnd)
    stdin.once('error', onEnd)
  })
  return async ({ email } = {}) => ({
    email: email || await askLine('Xiaomi account email: '),
    password: await askHidden('Xiaomi account password: '),
  })
}

function loadLocalEnv() {
  // Read the .env next to this script when the environment is missing the
  // worker settings; real environment variables take precedence.
  if (process.env.EMAIL_TOKEN && process.env.EMAIL_WORKER_URL) return
  try {
    process.loadEnvFile(fileURLToPath(new URL('.env', import.meta.url)))
  } catch {
    // no .env next to the tool
  }
}

export async function main(argv = process.argv.slice(2)) {
  loadLocalEnv()
  const clock = {
    now: () => Date.now(),
    sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  }
  const stderr = (line) => process.stderr.write(`signup-xiaomi: ${line}\n`)
  const mailbox = createMailbox({
    workerUrl: process.env.EMAIL_WORKER_URL || DEFAULT_WORKER_URL,
    token: process.env.EMAIL_TOKEN || '',
    fetchImpl: globalThis.fetch,
    clock,
  })
  const browser = createApostateBrowser({
    stderr,
    loginProfile: join(homedir(), '.mimo2api-auth', 'profiles', 'login'),
  })
  const prompt = process.stdin.isTTY ? makePrompt() : undefined

  try {
    return await runCli(argv, {
      browser,
      mailbox,
      clock,
      // Created lazily so --help and parse errors never touch the filesystem.
      stateFactory: () => createFileState(DEFAULT_STATE_DIR),
      prompt,
      stdout: (line) => process.stdout.write(`${line}\n`),
      stderr,
      randomInt,
      // The importer's output goes to stderr: stdout carries only the email.
      importAccount: (email) => {
        const repo = fileURLToPath(new URL('../..', import.meta.url))
        const result = spawnSync(
          join(repo, 'venv', 'bin', 'python'),
          [join(repo, 'scripts', 'import_signup.py'), email],
          { stdio: ['ignore', 2, 2] },
        )
        return result.status ?? 1
      },
    })
  } catch (error) {
    stderr(`error: ${error.message}`)
    // Filesystem/state failures are environment errors (exit 2), not browser failures.
    return error && (error.syscall || error.code) ? EXIT.config : EXIT.page
  }
}

// realpath: Node resolves import.meta.url through symlinks, argv[1] keeps them
// (npm bin links). Without this, the installed command exits 0 doing nothing.
const isMain = (() => {
  if (!process.argv[1]) return false
  try {
    return fileURLToPath(import.meta.url) === realpathSync(process.argv[1])
  } catch {
    return false
  }
})()
if (isMain) {
  main()
    .then((code) => { process.exitCode = code })
    .catch((error) => {
      process.stderr.write(`signup-xiaomi: ${error.message}\n`)
      process.exitCode = EXIT.page
    })
}
