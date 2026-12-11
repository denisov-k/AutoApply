// Вход на сайт с капчей (Хабр Карьера и т.п.) на компьютере владельца, перенос сессии на сервер.
// Запускать у себя (нужны Node и Google Chrome):
//   npm i playwright-core
//   node remote_login.mjs https://career.habr.com/users/auth/tmid state.json
// Откроется окно Chrome с чистым профилем: войдите как обычно и закройте окно.
// Cookies сохранятся в state.json. Дальше на сервере:
//   scp state.json <сервер>:/opt/autoapply/app/work/state.json
//   aa node scripts/site_login.mjs import work/state.json && rm work/state.json
import { chromium } from "playwright-core";

const [url, out = "state.json"] = process.argv.slice(2);
if (!url) {
  console.error("использование: node remote_login.mjs <страница входа> [state.json]");
  process.exit(2);
}
const exe = process.env.AA_CHROME_EXE;   // свой Chromium, если Chrome запускать нельзя (политика RemoteDebuggingAllowed)
const browser = await chromium.launch(exe ? { executablePath: exe, headless: false }
                                          : { channel: process.env.AA_CHANNEL || "chrome", headless: false });
const ctx = await browser.newContext();
const page = await ctx.newPage();
await page.goto(url);
console.log("Войдите в открывшемся окне и закройте его.");
let saved = 0;
const save = async () => {
  try {
    const st = await ctx.storageState({ path: out });
    saved = st.cookies.length;
  } catch { /* окно уже закрыто */ }
};
const timer = setInterval(save, 3000);   // сохраняем на ходу: после закрытия окна контекст недоступен
await new Promise(r => page.on("close", r));
clearInterval(timer);
await browser.close().catch(() => {});
console.log(`сохранено cookies: ${saved} → ${out}`);
