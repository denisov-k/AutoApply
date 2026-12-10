// Входы на сайты в браузере сервера (профиль /app/secrets/browser, общий с Playwright MCP).
// Пароли и коды подставляет этот скрипт; Claude их не видит.
//
//   node scripts/site_login.mjs check <site>          код выхода 0: вход есть, 1: нет
//   node scripts/site_login.mjs login getmatch        вход по коду (код читает scripts/fetch_code.py)
//   node scripts/site_login.mjs import <state.json>   перенести cookies, сохранённые remote_login.mjs у владельца
//
// Сайты: getmatch (код в Telegram или на почту, логин GETMATCH_LOGIN в .env), habr (вход вручную, капча).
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
  const id = env("GETMATCH_LOGIN");
  if (!id) throw new Error("в .env нет GETMATCH_LOGIN (почта или Telegram для входа в getmatch)");
  let [p, ok] = await isIn(ctx, "getmatch");
  if (ok) return true;
  await p.getByRole("button", { name: "Войти", exact: true }).first().click();
  const box = p.getByPlaceholder(/почта|телеграм/i);
  await box.waitFor({ timeout: 15000 });
  await box.fill(id);
  const since = Math.floor(Date.now() / 1000) - 5;
  await p.getByRole("button", { name: /Войти по коду/i }).click();
  await p.waitForTimeout(3000);
  await p.screenshot({ path: `${SHOTS}/login_getmatch_code.png` });
  const code = execFileSync("python", ["scripts/fetch_code.py", "getmatch", "--since", String(since)],
    { cwd: "/app", encoding: "utf8", timeout: 200000 }).trim();
  if (!/^\d{4,8}$/.test(code)) throw new Error("код getmatch не пришёл");
  // поле кода: одно поле или несколько ячеек по цифре; печать с клавиатуры работает в обоих случаях
  const first = p.locator('input[autocomplete="one-time-code"], input[inputmode="numeric"], input[type="tel"], input[type="number"]').first();
  if (await first.count()) await first.click(); else await p.locator("input:visible").last().click();
  await p.keyboard.type(code, { delay: 80 });
  await p.waitForTimeout(1500);
  await p.keyboard.press("Enter").catch(() => {});
  await p.waitForTimeout(5000);
  [p, ok] = await isIn(ctx, "getmatch");
  if (!ok) await p.screenshot({ path: `${SHOTS}/login_getmatch_fail.png` });
  return ok;
}

async function importState(ctx, file) {
  const st = JSON.parse(fs.readFileSync(file, "utf8"));
  await ctx.addCookies(st.cookies || []);
  return (st.cookies || []).length;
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
