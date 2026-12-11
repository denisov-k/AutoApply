// Входы на сайты в браузере сервера (профиль /app/secrets/browser, общий с Playwright MCP).
// Пароли и коды подставляет этот скрипт; Claude их не видит.
//
//   node browser/site_login.mjs check <site>          код выхода 0: вход есть, 1: нет
//   node browser/site_login.mjs login getmatch        вход по коду (код читает browser/fetch_code.py)
//   node browser/site_login.mjs import <файл>         перенести cookies: state.json от remote_login.mjs,
//                                                      cookies.txt или JSON из расширения Chrome
//
// Сайты: getmatch (вход по коду из письма; логин: ваша почта из SMTP_FROM / SMTP_USER, иначе GETMATCH_LOGIN),
// habr (вход вручную, капча). Коды и ссылки из писем читает browser/fetch_code.py.
// Запускать, когда браузер MCP закрыт (профиль занимает один процесс).
import { createRequire } from "module";
import { execFileSync } from "child_process";
import fs from "fs";

const require = createRequire("/usr/local/lib/node_modules/@playwright/mcp/");
const { chromium } = require("playwright");

const PROFILE = process.env.AA_BROWSER_PROFILE || "/app/secrets/browser";
const SHOTS = "/app/work/forms";
const EXE = fs.readdirSync("/opt/ms-playwright").filter(d => d.startsWith("chromium_headless_shell"))
  .map(d => `/opt/ms-playwright/${d}/chrome-headless-shell-linux64/chrome-headless-shell`)[0];

const SITES = {
  getmatch: {
    home: "https://getmatch.ru/",
    loggedIn: async p => (await p.getByRole("button", { name: "Войти", exact: true }).count()) === 0,
  },
  habr: {
    home: "https://career.habr.com/",
    loggedIn: async p => (await p.locator('a[href*="/users/auth"]').count()) === 0,
  },
};

function env(name) {
  if (process.env[name]) return process.env[name];
  const m = fs.readFileSync("/app/.env", "utf8").match(new RegExp(`^${name}=(.*)$`, "m"));
  return m ? m[1].trim().replace(/^["']|["']$/g, "") : "";
}

async function open() {
  fs.mkdirSync(SHOTS, { recursive: true });
  return chromium.launchPersistentContext(PROFILE, {
    headless: true, executablePath: EXE, args: ["--no-sandbox"], viewport: { width: 1280, height: 900 },
  });
}

async function isIn(ctx, site) {
  const p = ctx.pages()[0] || await ctx.newPage();
  await p.goto(SITES[site].home, { waitUntil: "domcontentloaded", timeout: 60000 });
  await p.waitForTimeout(3000);
  return [p, await SITES[site].loggedIn(p)];
}

async function loginGetmatch(ctx) {
  const id = env("GETMATCH_LOGIN") || env("SMTP_FROM") || env("SMTP_USER");
  if (!id) throw new Error("нет почты для входа: настройте почту (scripts/mail_setup.py)");
  let [p, ok] = await isIn(ctx, "getmatch");
  if (ok) return true;
  await p.getByRole("button", { name: "Войти", exact: true }).first().click();
  const box = p.locator('input[name="login_username"]').or(p.getByPlaceholder("Почта или телеграм", { exact: true })).first();
  await box.waitFor({ timeout: 15000 });
  await box.fill(id);
  const since = Math.floor(Date.now() / 1000) - 5;
  await p.getByRole("button", { name: /Войти по коду/i }).click();
  await p.waitForTimeout(3000);
  await p.screenshot({ path: `${SHOTS}/login_getmatch_code.png` });
  const code = execFileSync("python", ["browser/fetch_code.py", "getmatch", "--since", String(since)],
    { cwd: "/app", encoding: "utf8", timeout: 200000 }).trim();
  if (!/^\d{4,8}$/.test(code)) throw new Error("код getmatch не пришёл");
  // поле кода внутри окна входа («Код для входа»); на главной есть скрытые поля формы обратной связи
  const codeBox = p.getByPlaceholder(/код/i).or(p.locator('input[autocomplete="one-time-code"]'))
    .filter({ visible: true }).first();
  await codeBox.click({ timeout: 15000 });
  await p.keyboard.type(code, { delay: 80 });
  await p.waitForTimeout(1500);
  await p.keyboard.press("Enter").catch(() => {});
  await p.waitForTimeout(5000);
  [p, ok] = await isIn(ctx, "getmatch");
  if (!ok) await p.screenshot({ path: `${SHOTS}/login_getmatch_fail.png` });
  return ok;
}

// Форматы: state.json от remote_login.mjs; cookies.txt (Netscape, «Get cookies.txt LOCALLY»);
// JSON-массив (Cookie-Editor и подобные расширения).
function parseCookies(text) {
  const t = text.trim();
  if (t.startsWith("{")) return JSON.parse(t).cookies || [];
  const same = (v) => ({ no_restriction: "None", none: "None", lax: "Lax", strict: "Strict" })[String(v || "").toLowerCase()] || "Lax";
  if (t.startsWith("[")) {
    return JSON.parse(t).map((c) => ({
      name: c.name, value: c.value, domain: c.domain, path: c.path || "/",
      expires: c.expirationDate ? Math.floor(c.expirationDate) : -1,
      httpOnly: !!c.httpOnly, secure: !!c.secure, sameSite: same(c.sameSite),
    }));
  }
  const out = [];
  for (let line of t.split(/\r?\n/)) {
    let httpOnly = false;
    if (line.startsWith("#HttpOnly_")) { httpOnly = true; line = line.slice(10); }
    if (!line || line.startsWith("#")) continue;
    const f = line.split("\t");
    if (f.length < 7) continue;
    const [domain, , path, secure, expires, name, ...rest] = f;
    out.push({ name, value: rest.join("\t"), domain, path, expires: Number(expires) > 0 ? Number(expires) : -1,
               httpOnly, secure: secure.toUpperCase() === "TRUE", sameSite: "Lax" });
  }
  return out;
}

async function importState(ctx, file) {
  const cookies = parseCookies(fs.readFileSync(file, "utf8"));
  await ctx.addCookies(cookies);
  return cookies.length;
}

const [cmd, arg] = process.argv.slice(2);
const ctx = await open();
let code = 1;
try {
  if (cmd === "check") {
    const [, ok] = await isIn(ctx, arg);
    console.log(ok ? "вход есть" : "входа нет");
    code = ok ? 0 : 1;
  } else if (cmd === "login" && arg === "getmatch") {
    const ok = await loginGetmatch(ctx);
    console.log(ok ? "вошёл в getmatch" : "вход в getmatch не удался, скриншот work/forms/login_getmatch_fail.png");
    code = ok ? 0 : 1;
  } else if (cmd === "import") {
    console.log(`перенёс cookies: ${await importState(ctx, arg)}`);
    code = 0;
  } else {
    console.error("использование: check <site> | login getmatch | import <state.json>");
    code = 2;
  }
} catch (e) {
  console.error(String(e.message || e).slice(0, 500));
} finally {
  await ctx.close();
}
process.exit(code);
