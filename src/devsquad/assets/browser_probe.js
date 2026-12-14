// DevSquad browser probe. Loads a page in jsdom, reports script errors, clicks the buttons to see
// whether anything changes, and runs scenarios (click / type steps, then check what the page shows).
// Input: JSON on stdin. Output: the last line is PROBE_JSON:<json>. Needs jsdom (NODE_PATH points at it).
"use strict";
const fs = require("fs");
const { JSDOM, VirtualConsole } = require("jsdom");

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const URL_TO_LOAD = input.url;
const SCENARIOS = input.scenarios || [];
const EXPLORE = input.explore !== false;
const ALIASES = input.aliases || [];
const SETTLE_MS = input.settleMs || 300;
const LOAD_TIMEOUT_MS = input.loadTimeoutMs || 8000;
const MAX_CLICKS = 60;

const CLICKABLE = 'button, input[type="button"], input[type="submit"], [role="button"], [onclick], .btn, .button, ' +
  '.key, .calc-btn, .calc-button, [data-key], [data-value], [data-action], [data-num], [data-number], [data-operator]';
const DISPLAYS = 'input, output, textarea, [id*="display" i], [class*="display" i], [id*="result" i], ' +
  '[class*="result" i], [id*="screen" i], [class*="screen" i], [id*="output" i], [class*="output" i], [id*="answer" i]';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const norm = (s) => String(s == null ? "" : s).replace(/\s+/g, " ").trim().toLowerCase();

function canon(s) {
  const n = norm(s);
  for (const group of ALIASES) {
    if (group.map(norm).includes(n)) return norm(group[0]);
  }
  return n;
}

function labelsOf(el) {
  const out = [];
  const add = (v) => { const n = norm(v); if (n && !out.includes(n)) out.push(n); };
  add(el.textContent);
  add(el.value);
  add(el.getAttribute("aria-label"));
  for (const a of ["data-value", "data-key", "data-num", "data-number", "data-operator", "data-action"]) add(el.getAttribute(a));
  add(el.getAttribute("title"));
  add(el.id);
  return out;
}

function primaryLabel(el) {
  const l = labelsOf(el);
  return l.length ? l[0].slice(0, 30) : "(unlabeled " + el.tagName.toLowerCase() + ")";
}

function clickables(doc) {
  const seen = new Set();
  const out = [];
  for (const el of doc.querySelectorAll(CLICKABLE)) {
    if (seen.has(el) || el.disabled) continue;
    seen.add(el);
    out.push(el);
  }
  return out.slice(0, MAX_CLICKS);
}

function fieldsOf(doc) {
  const out = [];
  for (const el of doc.querySelectorAll("input:not([type=button]):not([type=submit]), textarea, select")) {
    const name = el.id || el.getAttribute("name") || el.getAttribute("placeholder") || el.getAttribute("aria-label");
    if (name && !out.includes(name)) out.push(name);
  }
  return out.slice(0, 20);
}

function snapshot(doc) {
  const vals = Array.from(doc.querySelectorAll("input, textarea, select, output"))
    .map((e) => (e.value !== undefined ? e.value : e.textContent));
  return (doc.body ? doc.body.innerHTML : "") + "||" + vals.join("|");
}

function displayValues(doc) {
  const out = [];
  for (const el of doc.querySelectorAll(DISPLAYS)) {
    const type = (el.getAttribute("type") || "").toLowerCase();
    if (["button", "submit", "checkbox", "radio"].includes(type)) continue;
    const v = String(el.value !== undefined && el.tagName !== "OUTPUT" ? el.value : el.textContent).replace(/\s+/g, " ").trim();
    if (v && v.length <= 80 && !out.includes(v)) out.push(v);
  }
  return out.slice(0, 6);
}

function contains(haystack, expected) {
  const e = String(expected).trim();
  if (/^-?\d+(\.\d+)?$/.test(e)) {
    const esc = e.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return new RegExp("(?<![\\d.])" + esc + "(?!\\d|\\.\\d)").test(haystack);
  }
  return norm(haystack).includes(norm(e));
}

function formatError(e) {
  let msg = String((e && e.message) || e).replace(/\s+/g, " ").trim();
  const stack = (e && e.detail && e.detail.stack) || (e && e.stack) || "";
  const m = /(https?:\/\/[^\s)]+?):(\d+):(\d+)/.exec(stack);
  if (m) {
    try { msg += " (" + new URL(m[1]).pathname.replace(/^\//, "") + ":" + m[2] + ")"; } catch (_) { /* ignore */ }
  }
  return msg.slice(0, 300);
}

const IGNORED = [/^Not implemented:/i, /Could not parse CSS/i];

async function load() {
  const errors = [];
  const add = (m) => { if (!IGNORED.some((r) => r.test(m)) && !errors.includes(m)) errors.push(m); };
  const vc = new VirtualConsole();
  vc.on("jsdomError", (e) => add(formatError(e)));
  vc.on("error", (...a) => add("console.error: " + a.map(String).join(" ").slice(0, 200)));
  const options = {
    runScripts: "dangerously", resources: "usable", pretendToBeVisual: true, virtualConsole: vc,
    beforeParse(window) {
      window.addEventListener("unhandledrejection", (ev) => add("Unhandled promise rejection: " + formatError(ev.reason)));
    },
  };
  let dom;
  if (typeof fetch === "function") {
    // Read the page as UTF-8 (simple dev servers often send no charset, and jsdom would guess Latin-1).
    const res = await fetch(URL_TO_LOAD);
    dom = new JSDOM(await res.text(), { ...options, url: URL_TO_LOAD });
  } else {
    dom = await JSDOM.fromURL(URL_TO_LOAD, options);
  }
  const w = dom.window;
  await new Promise((resolve) => {
    if (w.document.readyState === "complete") return resolve();
    const t = setTimeout(resolve, LOAD_TIMEOUT_MS);
    w.addEventListener("load", () => { clearTimeout(t); resolve(); });
  });
  await sleep(SETTLE_MS);
  return { dom, errors };
}

function findButton(doc, wanted) {
  const target = canon(wanted);
  const all = Array.from(doc.querySelectorAll(CLICKABLE));
  for (const el of all) if (labelsOf(el).some((l) => canon(l) === target)) return el;
  return null;
}

function findField(doc, wanted) {
  const target = norm(wanted);
  for (const el of doc.querySelectorAll("input, textarea, select")) {
    const names = [el.id, el.getAttribute("name"), el.getAttribute("placeholder"), el.getAttribute("aria-label")].map(norm);
    if (names.some((n) => n && (n === target || n.includes(target) || target.includes(n)))) return el;
  }
  return null;
}

async function runScenario(s) {
  const { dom, errors } = await load();
  const doc = dom.window.document;
  const result = { name: s.name, expect: s.expect, ok: false, got: [], error: null };
  try {
    for (const step of s.steps) {
      if (step.click !== undefined) {
        const el = findButton(doc, step.click);
        if (!el) { result.error = 'no button labeled "' + step.click + '"'; break; }
        el.click();
      } else if (step.field !== undefined) {
        const el = findField(doc, step.field);
        if (!el) { result.error = 'no field named "' + step.field + '"'; break; }
        el.value = step.text;
        el.dispatchEvent(new dom.window.Event("input", { bubbles: true }));
        el.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
      }
      await sleep(15);
    }
    await sleep(40);
    if (!result.error) {
      result.got = displayValues(doc);
      const haystack = result.got.length ? result.got.join(" | ") : (doc.body.textContent || "");
      result.ok = contains(haystack, s.expect);
      if (!result.ok && errors.length) result.error = "the page raised: " + errors[0];
    }
  } finally {
    dom.window.close();
  }
  return result;
}

async function main() {
  const out = { title: "", loadErrors: [], clickables: 0, changed: 0, clickErrors: [], buttons: [], fields: [], scenarios: [] };
  if (EXPLORE) {
    const { dom, errors } = await load();
    const doc = dom.window.document;
    out.title = doc.title || "";
    const items = clickables(doc);
    out.loadErrors = errors.slice();
    out.clickables = items.length;
    out.buttons = Array.from(new Set(items.map(primaryLabel))).slice(0, 40);
    out.fields = fieldsOf(doc);
    for (const el of items) {
      const before = snapshot(doc);
      const eb = errors.length;
      try { el.click(); } catch (e) { errors.push(String(e && e.message || e)); }
      await sleep(15);
      if (snapshot(doc) !== before) out.changed++;
      if (errors.length > eb) out.clickErrors.push('clicking "' + primaryLabel(el) + '": ' + errors[errors.length - 1]);
    }
    out.clickErrors = out.clickErrors.slice(0, 5);
    dom.window.close();
  }
  for (const s of SCENARIOS) out.scenarios.push(await runScenario(s));
  return out;
}

main().then((out) => {
  process.stdout.write("\nPROBE_JSON:" + JSON.stringify(out) + "\n", () => process.exit(0));
}).catch((e) => {
  process.stdout.write("\nPROBE_JSON:" + JSON.stringify({ fatal: String((e && e.message) || e) }) + "\n", () => process.exit(0));
});
