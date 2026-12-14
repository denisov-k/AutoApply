// Заполнить форму отклика строго по листу ответов (aa/apply/formsheet.py) и, в боевом режиме, отправить. Без модели.
//
//   echo '<json>' | node browser/form_fill.mjs
//   вход (stdin): {"url": адрес формы, "id": "v123", "dry": true|false, "fields": [поля листа с value/source]}
//   выход (stdout, последней строкой): {"status": "submitted|ready|captcha|blocked|unfilled|invalid|unclear",
//          "reason": ..., "failed": [{"id", "label", "why"}], "screenshot": имя файла}
//
// unfilled / invalid: форма не отправлена (не нашлось поле или форма не приняла значения) — сервер передаёт её
// браузерной сессии с моделью. unclear: Submit нажат, а подтверждения не видно — повторно не отправлять.
// Капчу и защиту от ботов не обходит: captcha / blocked. Код из письма (Greenhouse) берёт browser/fetch_code.py.
import { createRequire } from "module";
import { execFileSync } from "child_process";
import fs from "fs";

const require = createRequire("/usr/local/lib/node_modules/@playwright/mcp/");
const { chromium } = require("playwright");

const PROFILE = process.env.AA_BROWSER_PROFILE || "/app/secrets/browser";
const SHOTS = process.env.AA_SHOTS || "/app/work/forms";
const EXE = fs.existsSync("/opt/ms-playwright") ? fs.readdirSync("/opt/ms-playwright")
  .filter(d => d.startsWith("chromium_headless_shell"))
  .map(d => `/opt/ms-playwright/${d}/chrome-headless-shell-linux64/chrome-headless-shell`)[0] : undefined;
const T = 8000;
const SUBMIT = /^\s*(submit( application| your application)?|send( application)?|apply( now)?|отправить( отклик| заявку)?|откликнуться|bewerbung (absenden|senden)|absenden|envoyer( ma candidature)?|postuler|enviar( candidatura)?|solliciteren|verstuur)\s*$/i;
const DONE = /thank(s| you)\b|application (has been |was )?(submitted|received|sent)|we('ve| have) received your application|successfully (submitted|applied)|your application is (in|complete)|спасибо|заявка (отправлена|принята)|отклик отправлен|vielen dank|merci|gracias|bedankt/i;
const SPAM = /flagged as (possible )?spam|problem verifying this submission|could not verify|suspicious activity/i;
const CODE = /security code|verification code|confirm(ation)? code|код подтверждения/i;

const clean = s => (s || "").replace(/[*✱]/g, "").replace(/\(required\)|\(обязательно\)/gi, "").replace(/\s+/g, " ").trim();
const baseId = id => (id || "").replace(/#\d+$/, "");
const nth = id => { const m = /#(\d+)$/.exec(id || ""); return m ? Number(m[1]) - 1 : 0; };
const esc = s => s.replace(/(["\\])/g, "\\$1");

// Поле по id (name / id атрибут) или по подписи; во всех фреймах (встроенные формы Greenhouse)
async function locate(page, f, extra = "") {
  const id = baseId(f.id), idx = nth(f.id), label = clean(f.label);
  for (const fr of page.frames()) {
    const sels = [`[name="${esc(id)}"]${extra}`, `[id="${esc(id)}"]${extra}`];
    for (const s of sels) {
      const loc = fr.locator(s);
      if (await loc.count().catch(() => 0) > idx) return loc.nth(idx);
    }
    if (label && label.length < 200) {
      const loc = fr.getByLabel(label, { exact: false });
      const n = await loc.count().catch(() => 0);
      if (n > idx) return loc.nth(idx);
      if (n > 0) return loc.first();
    }
  }
  return null;
}

async function tagOf(loc) {
  return loc.evaluate(el => ({ tag: el.tagName.toLowerCase(), type: (el.type || "").toLowerCase(),
    role: el.getAttribute("role") || "", multiple: !!el.multiple, name: el.name || "" }));
}

// Выбор в нестандартном списке (react-select, combobox): открыть, напечатать, кликнуть вариант
async function pickCombo(page, loc, value) {
  await loc.click({ timeout: T });
  await loc.fill("").catch(() => {});
  await page.keyboard.type(String(value).slice(0, 40), { delay: 20 });
  await page.waitForTimeout(900);
  for (const fr of page.frames()) {
    const exact = fr.getByRole("option", { name: String(value), exact: true });
    if (await exact.count().catch(() => 0)) { await exact.first().click({ timeout: T }); return true; }
  }
  for (const fr of page.frames()) {
    const any = fr.getByRole("option", { name: String(value) });
    if (await any.count().catch(() => 0)) { await any.first().click({ timeout: T }); return true; }
  }
  return false;   // варианта нет: Enter не жмём (он отправил бы форму)
}

// Отметить / снять галочку или радиокнопку. Спрятанные стилями поля (Lever) не реагируют на клик по координатам:
// тогда клик по самому элементу в странице (тот же click, что от подписи), с проверкой результата
async function setChecked(loc, want = true) {
  try {
    if (want) await loc.check({ timeout: T, force: true }); else await loc.uncheck({ timeout: T, force: true });
  } catch {
    await loc.evaluate((el, w) => { if (el.checked !== w) el.click(); }, want);
  }
  if ((await loc.isChecked().catch(() => !want)) !== want) throw new Error("галочка не ставится");
}

// Все радиокнопки и галочки фрейма: name и подпись варианта
async function choiceInputs(fr) {
  return fr.locator('input[type="radio"], input[type="checkbox"]').evaluateAll(els => els.map((el, i) => {
    const r = el.getRootNode();
    const l = el.id && r.querySelector ? r.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
    const t = x => (x ? (x.innerText || x.textContent || "") : "").replace(/\s+/g, " ").trim();
    const sib = el.nextElementSibling || (el.parentElement && el.parentElement.nextElementSibling);
    return { i, name: el.name || "", label: t(l) || t(el.closest("label")) || el.getAttribute("aria-label") || t(sib) || el.value || "" };
  })).catch(() => []);
}

// Группа радиокнопок или галочек: по name, а если name другой (Ashby меняет его при каждой загрузке) — группа,
// у которой те же варианты, что в листе. Отметить варианты с нужными подписями
async function pickInGroup(page, f, values) {
  const norm = s => clean(String(s)).toLowerCase();
  const want = new Set(values.map(norm));
  const opts = new Set((f.options || []).map(norm));
  for (const fr of page.frames()) {
    const all = await choiceInputs(fr);
    if (!all.length) continue;
    const groups = {};
    for (const x of all) (groups[x.name || `#${x.i}`] ||= []).push(x);
    let g = groups[baseId(f.id)];
    if (!g && opts.size > 1) {
      g = Object.values(groups).find(gr => gr.length === opts.size && gr.every(x => opts.has(norm(x.label))));
    }
    if (!g) continue;
    const boxes = fr.locator('input[type="radio"], input[type="checkbox"]');
    let hit = 0;
    for (const x of g) {
      if (want.has(norm(x.label))) { await setChecked(boxes.nth(x.i)); hit++; }
    }
    return hit === want.size;
  }
  return false;
}

async function fillField(page, f) {
  const v = f.value;
  if (f.type === "file") {
    if (!v || !fs.existsSync(v)) return "нет файла";
    let loc = await locate(page, f);
    if (loc && (await tagOf(loc)).type !== "file") loc = null;
    if (!loc) {   // поле файла часто спрятано за кнопкой: ищем input[type=file] с тем же id/name, иначе по порядку
      for (const fr of page.frames()) {
        const inputs = fr.locator('input[type="file"]');
        if (await inputs.count().catch(() => 0)) { loc = inputs.nth(Math.min(nth(f.id), (await inputs.count()) - 1)); break; }
      }
    }
    if (!loc) return "не найдено поле файла";
    await loc.setInputFiles(v, { timeout: T });
    return "";
  }
  if (f.type === "checkbox") {
    if (await pickInGroup(page, f, v ? (f.options || []).slice(0, 1) : [])) return "";
    const loc = await locate(page, f);
    if (!loc) return "не найдено";
    await setChecked(loc, !!v);
    return "";
  }
  if (f.type === "select" || f.type === "multiselect") {
    const values = Array.isArray(v) ? v : [v];
    if (await pickInGroup(page, f, values)) return "";
    const loc = await locate(page, f);
    if (!loc) return "не найдено";
    const t = await tagOf(loc);
    if (t.tag === "select") {
      await loc.selectOption(values.map(x => ({ label: String(x) })), { timeout: T });
      return "";
    }
    for (const x of values) if (!(await pickCombo(page, loc, x))) return `нет варианта «${x}»`;
    return "";
  }
  const loc = await locate(page, f);
  if (!loc) return "не найдено";
  const t = await tagOf(loc);
  if (t.role === "combobox" && t.tag !== "textarea") {
    // поле с подсказками (город): напечатать и выбрать первую; нет подсказок на «Город, Страна» — только город
    for (const q of [String(v), String(v).split(",")[0].trim()]) {
      await loc.fill("", { timeout: T });
      await loc.pressSequentially(q, { delay: 40, timeout: T * 2 });
      if (await clickSuggestion(page, 5000)) return "";
    }
    return "нет подсказки для значения";
  }
  await loc.fill(String(v), { timeout: T });
  if (f.type === "textarea") return "";
  // поле с подсказками без role=combobox (город у Lever): подсказка появилась — выбрать первую. Если поле очищается
  // после ухода фокуса, напечатать город по буквам и дождаться подсказок. Enter не жмём: он отправил бы форму
  if (await clickSuggestion(page, 1500)) return "";
  await loc.press("Tab").catch(() => {});
  await page.waitForTimeout(400);
  if (await loc.inputValue().catch(() => "x")) return "";
  await loc.click({ timeout: T });
  await loc.pressSequentially(String(v).split(",")[0].trim(), { delay: 60, timeout: T * 2 });
  if (await clickSuggestion(page, 10000)) return "";
  return "нет подсказки для значения";
}

const SUGGEST = '[role="option"], [class*="dropdown-results"] > *, .pac-item';
async function clickSuggestion(page, ms) {
  for (let w = 0; w < ms; w += 500) {
    await page.waitForTimeout(500);
    for (const fr of page.frames()) {
      const opt = fr.locator(SUGGEST).filter({ visible: true });
      if (await opt.count().catch(() => 0)) { await opt.first().click({ timeout: T }).catch(() => {}); return true; }
    }
  }
  return false;
}

// После заполнения: обязательные поля, которые остались пустыми (их не было в листе). Обязательная галочка согласия
// на обработку данных / с политикой — решение владельца «да», ставится сама; рассылки и маркетинг не трогаем.
async function leftovers(page) {
  const out = [];
  for (const fr of page.frames()) {
    const res = await fr.evaluate(() => {
      const t = x => (x ? (x.innerText || x.textContent || "") : "").replace(/\s+/g, " ").trim();
      const CONSENT = /consent|agree|acknowledge|i (have )?read|privacy|gdpr|data protection|согласи|ознакомлен|datenschutz|einverstanden|j'accepte/i;
      const MARKETING = /marketing|newsletter|sms|future (job )?opportunit|similar (jobs|roles)|рассылк|talent community/i;
      const labelOf = el => {
        const r = el.getRootNode();
        const l = el.id && r.querySelector ? r.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
        let s = t(l) || t(el.closest("label")) || el.getAttribute("aria-label") || "";
        let p = el.parentElement;
        for (let i = 0; !s && p && i < 4; i++, p = p.parentElement) s = t(p).slice(0, 200);
        return s;
      };
      const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const nearGroup = el => {   // подпись вопроса группы: текст ближайшего предка со всеми вариантами
        let p = el.parentElement;
        for (let i = 0; p && i < 6; i++, p = p.parentElement) {
          const s = t(p);
          if (s.length > 30) return s.slice(0, 160);
        }
        return labelOf(el);
      };
      const left = [], checked = [], seen = new Set();
      for (const el of document.querySelectorAll("input, select, textarea")) {
        const type = (el.type || "").toLowerCase();
        if (["hidden", "submit", "button", "file", "search"].includes(type) || !visible(el) && type !== "checkbox" && type !== "radio") continue;
        const label = labelOf(el);
        const req = el.required || el.getAttribute("aria-required") === "true" || /\*|✱/.test(label.slice(-3) + (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`) ? t(document.querySelector(`label[for="${CSS.escape(el.id)}"]`)).slice(-3) : ""));
        if (!req) continue;
        if (type === "checkbox") {
          const same = el.name ? [...document.querySelectorAll(`input[type=checkbox][name="${CSS.escape(el.name)}"]`)] : [el];
          if (same.length > 1) {   // группа галочек: достаточно одной отмеченной
            if (seen.has(el.name)) continue;
            seen.add(el.name);
            if (!same.some(x => x.checked)) left.push(nearGroup(same[0]));
            continue;
          }
          if (el.checked) continue;
          if (CONSENT.test(label) && !MARKETING.test(label)) { el.click(); checked.push(label.slice(0, 80)); continue; }
          left.push(label);
        } else if (type === "radio") {
          if (seen.has(el.name)) continue;
          seen.add(el.name);
          if (![...document.querySelectorAll(`input[name="${CSS.escape(el.name)}"]`)].some(x => x.checked)) left.push(nearGroup(el));
        } else if (el.getAttribute("role") === "combobox") {
          let p = el.parentElement, shown = !!el.value;
          for (let i = 0; !shown && p && i < 5; i++, p = p.parentElement) shown = !!p.querySelector('[class*="single-value"], [class*="multi-value"], [class*="singleValue"], [class*="multiValue"]');
          if (!shown) left.push(label);
        } else if (!el.value) left.push(label);
      }
      return { left, checked };
    }).catch(() => ({ left: [], checked: [] }));
    out.push(...res.left.map(l => ({ id: "", label: l.slice(0, 200), why: "обязательное поле не из листа" })));
  }
  return out;
}

async function pageText(page) {
  let s = "";
  for (const fr of page.frames()) s += " " + await fr.locator("body").innerText({ timeout: 3000 }).catch(() => "");
  return s;
}

async function captchaShown(page) {
  for (const fr of page.frames()) {
    const u = fr.url();
    if (/recaptcha\/(api2|enterprise)\/bframe|hcaptcha\.com.*(challenge|hcaptcha\.html)/.test(u)) {
      const el = await fr.frameElement().catch(() => null);
      if (el && await el.isVisible().catch(() => false)) return true;
    }
  }
  return false;
}

async function invalidFields(page) {
  const out = [];
  for (const fr of page.frames()) {
    const bad = await fr.locator('[aria-invalid="true"]').evaluateAll(els => els.map(e => e.name || e.id || e.getAttribute("aria-label") || "")).catch(() => []);
    out.push(...bad.filter(Boolean));
  }
  return out;
}

async function enterCode(page, sender) {
  const since = Math.floor(Date.now() / 1000) - 120;
  let code = "";
  try {
    code = execFileSync("python", ["browser/fetch_code.py", sender, "--alnum", "--since", String(since)],
      { cwd: "/app", encoding: "utf8", timeout: 220000 }).trim();
  } catch { return false; }   // код не пришёл: решает сервер (unclear)
  if (!code) return false;
  for (const fr of page.frames()) {
    const box = fr.locator('input[autocomplete="one-time-code"], input[id*="security"], input[name*="security"], input[name*="code"]').filter({ visible: true }).first();
    if (await box.count().catch(() => 0)) {
      await box.click({ timeout: T });
      await page.keyboard.type(code, { delay: 60 });
      return true;
    }
  }
  return false;
}

async function main() {
  const job = JSON.parse(fs.readFileSync(0, "utf8"));
  const out = { status: "", reason: "", failed: [], screenshot: "" };
  fs.mkdirSync(SHOTS, { recursive: true });
  const ctx = await chromium.launchPersistentContext(PROFILE, {
    headless: true, executablePath: EXE, args: ["--no-sandbox"], viewport: { width: 1280, height: 900 } });
  try {
    const page = ctx.pages()[0] || await ctx.newPage();
    await page.goto(job.url, { waitUntil: "domcontentloaded", timeout: 60000 });
    for (let i = 0; i < 10; i++) {   // форма дорисовывается скриптом
      await page.waitForTimeout(1500);
      if (await page.locator("input, textarea, select").count() > 2) break;
    }
    for (const f of job.fields) {
      if (f.source === "skip" || f.source === "unknown" || f.value === null || f.value === undefined || f.value === "") continue;
      try {
        const why = await fillField(page, f);
        if (why) out.failed.push({ id: f.id, label: f.label, why });
      } catch (e) {
        out.failed.push({ id: f.id, label: f.label, why: String(e.message || e).split("\n")[0].slice(0, 160) });
      }
    }
    const left = await leftovers(page);
    out.failed.push(...left);
    out.screenshot = `${job.id}_filled.png`;
    await page.screenshot({ path: `${SHOTS}/${out.screenshot}`, fullPage: true }).catch(() => {});
    const missedRequired = out.failed.filter(x => !x.id || (job.fields.find(f => f.id === x.id) || {}).required);
    if (missedRequired.length) {
      out.status = "unfilled";
      out.reason = `не заполнены: ${missedRequired.map(x => clean(x.label).slice(0, 50)).join("; ")}`;
      return out;
    }
    if (job.dry) { out.status = "ready"; return out; }
    let btn = null;
    for (const fr of page.frames()) {
      const b = fr.getByRole("button", { name: SUBMIT }).filter({ visible: true });
      if (await b.count().catch(() => 0)) { btn = b.last(); break; }
    }
    if (!btn) { out.status = "unfilled"; out.reason = "не нашлась кнопка отправки"; return out; }
    const before = page.url();
    await btn.click({ timeout: T });
    for (let i = 0; i < 20; i++) {
      await page.waitForTimeout(1500);
      const text = await pageText(page);
      if (SPAM.test(text)) { out.status = "blocked"; out.reason = "система пометила заявку как спам / не прошла проверку"; break; }
      if (await captchaShown(page)) { out.status = "captcha"; out.reason = "капча с картинками после отправки"; break; }
      if (CODE.test(text) && !out.codeTried) {
        out.codeTried = true;
        const host = new URL(job.url).hostname.split(".").slice(-2, -1)[0] || "greenhouse";
        if (await enterCode(page, host)) {
          const again = page.getByRole("button", { name: SUBMIT }).filter({ visible: true });
          if (await again.count()) await again.last().click({ timeout: T }).catch(() => {});
          continue;
        }
        out.status = "unclear"; out.reason = "нужен код из письма, он не пришёл"; break;
      }
      if (DONE.test(text) || /confirmation|thank|success/i.test(page.url()) && page.url() !== before) {
        out.status = "submitted"; break;
      }
      const bad = await invalidFields(page);
      if (bad.length && i >= 2) { out.status = "invalid"; out.reason = `форма не приняла: ${bad.slice(0, 6).join(", ")}`; break; }
    }
    if (!out.status) { out.status = "unclear"; out.reason = "Submit нажат, подтверждения не видно"; }
    out.screenshot = `${job.id}_done.png`;
    await page.screenshot({ path: `${SHOTS}/${out.screenshot}`, fullPage: true }).catch(() => {});
    return out;
  } finally {
    await ctx.close();
  }
}

main().then(o => { delete o.codeTried; console.log(JSON.stringify(o)); })
  .catch(e => { console.log(JSON.stringify({ status: "unfilled", reason: `скрипт: ${String(e.message || e).split("\n")[0].slice(0, 200)}`, failed: [] })); });
