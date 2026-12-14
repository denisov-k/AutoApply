// Поля формы отклика на любой странице: подписи, типы, варианты, обязательность (для листа ответов,
// aa/apply/formschema.py). Ничего не заполняет и не отправляет.
//
//   node browser/form_schema.mjs <адрес>      печатает JSON {"url": ..., "fields": [...]}; код 1 — страница не открылась
//
// Если на странице нет формы, один-два раза нажимает кнопку или ссылку отклика (Apply, Откликнуться, Bewerben...).
// Свой чистый браузер без профиля: входы на сайты тут не нужны, а профиль сервера занят браузером форм.
import { createRequire } from "module";
import fs from "fs";

const require = createRequire("/usr/local/lib/node_modules/@playwright/mcp/");
const { chromium } = require("playwright");

const EXE = fs.existsSync("/opt/ms-playwright") ? fs.readdirSync("/opt/ms-playwright")
  .filter(d => d.startsWith("chromium_headless_shell"))
  .map(d => `/opt/ms-playwright/${d}/chrome-headless-shell-linux64/chrome-headless-shell`)[0] : undefined;
const APPLY = /^\s*(apply( now| for this (job|position|role))?|i'?m interested|откликнуться|подать заявку|bewerben|jetzt bewerben|postuler|candidatar(se)?|solliciteren|aplicar)\s*$/i;

// Выполняется в странице: обходит DOM вместе с shadow root (SmartRecruiters) и собирает поля
function collect() {
  const text = el => (el ? (el.innerText || el.textContent || "") : "").replace(/\s+/g, " ").trim();
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return (r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none") || el.type === "file";
  };
  const all = [];
  const walk = root => {
    for (const el of root.querySelectorAll("*")) {
      if (el.matches("input, select, textarea, [role=combobox], [role=radiogroup], [contenteditable=true]")) all.push(el);
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  // текст предка без ветки, где лежит само поле (или группа вариантов): подпись вопроса рядом с полем
  const textExcept = (p, inner) => [...p.childNodes].filter(c => !c.contains(inner))
    .map(c => (c.nodeType === 3 ? c.textContent : text(c))).join(" ").replace(/\s+/g, " ").trim();
  const nearText = (start, inner) => {
    let p = start.parentElement, child = inner;
    for (let i = 0; p && i < 5; i++, child = p, p = p.parentElement) {
      const t = textExcept(p, child);
      if (t && t.length < 400) return t;
    }
    return "";
  };
  const labelOf = el => {
    const root = el.getRootNode();
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const t = by.split(/\s+/).map(id => text(root.getElementById ? root.getElementById(id) : document.getElementById(id))).join(" ").trim();
      if (t) return t;
    }
    if (el.id && root.querySelector) {
      const l = root.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l && text(l)) return text(l);
    }
    const anc = el.closest("label");
    if (anc && text(anc)) return text(anc);
    if (el.getAttribute("aria-label")) return el.getAttribute("aria-label").trim();
    const fs = el.closest("fieldset");
    const lg = fs && fs.querySelector("legend");
    if (lg && text(lg)) return text(lg);
    return nearText(el, el) || el.placeholder || el.name || "";
  };
  // подпись одного варианта (радио, галочка): label[for], обёртка label, aria-label, текст рядом
  const optLabel = el => {
    const root = el.getRootNode();
    const l = el.id && root.querySelector ? root.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
    const sib = el.nextElementSibling || (el.parentElement && el.parentElement.nextElementSibling);
    return text(l) || text(el.closest("label")) || el.getAttribute("aria-label") || text(sib) || el.value || "";
  };
  const out = [], groups = {};
  let n = 0;
  for (const el of all) {
    const tag = el.tagName.toLowerCase(), type = (el.type || "").toLowerCase();
    if (["hidden", "submit", "button", "reset", "image", "search"].includes(type) || !visible(el)) continue;
    const required = el.required || el.getAttribute("aria-required") === "true" || /\*|✱|\(required\)|\(обязательно\)/i.test(labelOf(el));
    if (type === "radio" || type === "checkbox") {
      const fs = el.closest("fieldset, [role=radiogroup], [role=group]");
      const key = el.name || (fs && (fs.id || fs.getAttribute("aria-labelledby"))) || `cb${n++}`;
      const own = optLabel(el);
      if (!groups[key]) {
        const lg = fs && (fs.querySelector("legend") || (fs.getAttribute("aria-labelledby") && document.getElementById(fs.getAttribute("aria-labelledby"))));
        groups[key] = { id: key, label: text(lg), required, els: [],
                        type: type === "radio" ? "select" : "checkbox", options: [] };
        out.push(groups[key]);
      }
      groups[key].options.push(own);
      groups[key].els.push(el);
      if (type === "checkbox" && groups[key].options.length > 1) groups[key].type = "multiselect";
      continue;
    }
    const f = { id: el.name || el.id || `f${n++}`, label: labelOf(el), required, options: [] };
    if (tag === "select") {
      f.type = el.multiple ? "multiselect" : "select";
      f.options = [...el.options].map(o => text(o)).filter(t => t && !/^(select|choose|выберите|--)/i.test(t));
    } else if (tag === "textarea" || el.isContentEditable) f.type = "textarea";
    else if (type === "file") f.type = "file";
    else if (el.getAttribute("role") === "combobox") f.type = "select";
    else f.type = "text";
    out.push(f);
  }
  // подпись группы вариантов: общий предок всех вариантов и текст рядом с ним (вопрос над радиокнопками)
  for (const g of Object.values(groups)) {
    if (!g.label) {
      let box = g.els[0].parentElement;
      while (box && !g.els.every(e => box.contains(e))) box = box.parentElement;
      g.label = (g.els.length > 1 && box && nearText(box, box)) || (g.options.length === 1 ? g.options[0] : "")
        || nearText(g.els[0], g.els[0]) || g.id;
    }
    delete g.els;
  }
  return out.map(f => ({ ...f, label: f.label.slice(0, 400), options: [...new Set(f.options)].slice(0, 80) }));
}

async function fieldsOf(page) {
  let best = [];
  for (const fr of page.frames()) {   // формы Greenhouse и других часто во встроенном фрейме
    try {
      const f = await fr.evaluate(collect);
      if (f.length > best.length) best = f;
    } catch { /* фрейм закрылся или чужой: пропускаем */ }
  }
  return best;
}

const url = process.argv[2];
if (!url) { console.error("usage: node browser/form_schema.mjs <url>"); process.exit(2); }
const browser = await chromium.launch({ headless: true, executablePath: EXE, args: ["--no-sandbox"] });
try {
  const page = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
  try {
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 45000 });
  } catch (e) {
    console.error(`не открылась: ${e.message.split("\n")[0]}`);
    process.exit(1);
  }
  // формы на React и в shadow DOM дорисовываются не сразу: ждём поля до 20 секунд
  let fields = [];
  for (let i = 0; i < 10 && fields.filter(f => f.type !== "checkbox").length < 3; i++) {
    await page.waitForTimeout(2000);
    fields = await fieldsOf(page);
  }
  for (let hop = 0; hop < 2 && fields.filter(f => f.type !== "checkbox").length < 3; hop++) {
    const btn = page.getByRole("link", { name: APPLY }).or(page.getByRole("button", { name: APPLY })).first();
    if (!(await btn.count())) break;
    await btn.click({ timeout: 10000 }).catch(() => {});
    await page.waitForTimeout(5000);
    fields = await fieldsOf(page);
  }
  console.log(JSON.stringify({ url: page.url(), fields }));
} finally {
  await browser.close();
}
