#!/usr/bin/env node
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
import os from "node:os";
import { setTimeout as sleep } from "node:timers/promises";
import path from "node:path";

function findChrome() {
  const candidates = [
    process.env.CHROME_PATH,
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
  ].filter(Boolean);
  return candidates.find((p) => existsSync(p)) || candidates[0];
}

const args = Object.fromEntries(process.argv.slice(2).map((a) => { const m = a.match(/^--([^=]+)=(.*)$/); return m ? [m[1], m[2]] : [a, true]; }));
const BASE_URL = args.url || "http://127.0.0.1:8765/";
const OUT_DIR = path.resolve(args.out || "验收/workbench");
const PORT = Number(args["debug-port"] || 9224);
const PREFIX = args.prefix || "t46_judge";
const MODE = args.mode || "judge";
const CHROME = findChrome();
await mkdir(OUT_DIR, { recursive: true });
const userData = path.join(os.tmpdir(), "t46-chrome-" + PORT);
await mkdir(userData, { recursive: true });
const chrome = spawn(CHROME, [
  "--remote-debugging-port=" + PORT, "--user-data-dir=" + userData, "--no-first-run", "--no-default-browser-check",
  "--disable-extensions", "--window-size=1440,1100", "--headless=new", "--disable-gpu", "about:blank",
], { stdio: ["ignore", "ignore", "pipe"] });

class Cdp {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl); this.n = 0; this.pending = new Map();
    this.ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id); this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error))); else resolve(msg.result);
      }
    };
    this.ready = new Promise((res, rej) => { this.ws.onopen = res; this.ws.onerror = rej; });
  }
  async call(method, params = {}) {
    await this.ready; const id = ++this.n;
    this.ws.send(JSON.stringify({ id, method, params }));
    return await new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); reject(new Error("CDP timeout " + method)); } }, 60000);
    });
  }
}
async function waitJson(url, tries = 40) {
  for (let i = 0; i < tries; i++) { try { const r = await fetch(url); if (r.ok) return await r.json(); } catch {} await sleep(250); }
  throw new Error("CDP not ready " + url);
}
async function evalInPage(cdp, expression) {
  const r = await cdp.call("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails.exception?.description || r.exceptionDetails.text));
  return r.result?.value;
}
async function screenshot(cdp, name, clipSelector) {
  const file = path.join(OUT_DIR, name);
  let params = { format: "png", fromSurface: true, captureBeyondViewport: true };
  if (clipSelector) {
    const rect = await evalInPage(cdp, "(() => { const e = document.querySelector(" + JSON.stringify(clipSelector) + "); if (!e) return null; const r = e.getBoundingClientRect(); return { x: r.left + scrollX, y: r.top + scrollY, width: r.width, height: r.height }; })()");
    if (rect) params.clip = { ...rect, scale: 1 };
  }
  const r = await cdp.call("Page.captureScreenshot", params);
  await writeFile(file, Buffer.from(r.data, "base64"));
  return file;
}
const clickNav = (label) => "(() => { const b = [...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim() === " + JSON.stringify(label) + "); if (!b) throw new Error('missing nav'); b.click(); return true; })()";
const clickText = (label) => "(() => { const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim() === " + JSON.stringify(label) + " && x.offsetParent !== null); if (!b) throw new Error('missing button'); b.click(); return true; })()";

const COMPARE_STATE = String.raw`(() => {
  const a = document.getElementById('cmp-a'); const b = document.getElementById('cmp-b');
  const oa = a && a.options[a.selectedIndex]; const ob = b && b.options[b.selectedIndex];
  const guard = document.getElementById('compare-guard');
  const warn = document.getElementById('compare-mismatch-warning');
  const result = (document.getElementById('compare-result') || {}).innerText || '';
  return {
    baseline: oa ? oa.textContent.trim() : null, baseline_value: a ? a.value : null,
    candidate: ob ? ob.textContent.trim() : null, candidate_value: b ? b.value : null,
    candidate_options: b ? [...b.options].map(o => o.textContent.trim()) : [],
    guard_text: guard ? guard.innerText.trim() : null,
    warning_visible: !!(warn && warn.offsetParent !== null),
    warning_kind: warn ? warn.dataset.kind : null,
    result_text: result.trim(),
    result_has_regressed: /regressed/.test(result),
  };
})()`;

const ACTIVE_STATE = String.raw`(() => {
  const box = document.getElementById('active-box');
  const bar = document.getElementById('active-status-bar');
  const det = document.getElementById('active-paths');
  const paths = det ? [...det.querySelectorAll('.kv-row')].map(r => { const v = r.querySelector('.v'); return { k: r.querySelector('.lbl').textContent, text: v.textContent, wraps: v.scrollWidth <= v.clientWidth + 1 }; }) : [];
  return {
    text: box ? box.innerText.trim() : null,
    has_json_dump: box ? /活动指针: \{/.test(box.innerText) : null,
    bar_present: !!bar,
    active_name: (document.getElementById('active-name') || {}).textContent || null,
    short_sha: (document.getElementById('active-short-sha') || {}).textContent || null,
    copy_button: !!document.getElementById('btn-copy-active-sha'),
    details_open: det ? det.open : null,
    box_overflow_x: box ? box.scrollWidth > box.clientWidth + 1 : null,
    doc_overflow_x: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
    path_rows: paths,
  };
})()`;

const EXC_STATE = String.raw`(() => {
  const panel = document.getElementById('pux03-exceptions');
  const slots = {};
  for (const k of ['import', 'build', 'plugin']) {
    const el = document.getElementById('pux03-slot-' + k);
    const cs = el ? getComputedStyle(el) : null;
    slots[k] = el ? { occurred: el.dataset.occurred, has_errbox: el.classList.contains('errbox'), has_neutral: el.classList.contains('neutral-slot'), border_color: cs.borderTopColor, text: el.innerText.trim() } : null;
  }
  const btn = document.getElementById('btn-disable-failed-plugin');
  return {
    summary: (panel.querySelector('summary') || {}).innerText || null,
    panel_text_has_sqlite: /SQLite/i.test(panel.innerText),
    slots,
    disable_button: btn ? { text: btn.textContent.trim(), disabled: btn.disabled, pid: btn.dataset.pid } : null,
  };
})()`;

const report = { url: BASE_URL, mode: MODE, screenshots: {} };
try {
  const tabs = await waitJson("http://127.0.0.1:" + PORT + "/json/list");
  const page = tabs.find((t) => t.type === "page") || tabs[0];
  const cdp = new Cdp(page.webSocketDebuggerUrl);
  await cdp.call("Page.enable"); await cdp.call("Runtime.enable");
  await cdp.call("Emulation.setDeviceMetricsOverride", { width: 1440, height: 1100, deviceScaleFactor: 1, mobile: false });
  try {
    const origin = new URL(BASE_URL).origin;
    await cdp.call("Browser.grantPermissions", { origin, permissions: ["clipboardReadWrite", "clipboardSanitizedWrite"] });
  } catch (e) { report.grant_permissions_error = String(e); }
  await cdp.call("Page.navigate", { url: BASE_URL });
  for (let i = 0; i < 40; i++) { if (await evalInPage(cdp, "!!document.querySelector('#view-nav') && document.querySelectorAll('#cmp-a option').length > 0")) break; await sleep(200); }
  await sleep(500);

  if (MODE === "judge" || MODE === "protected") {
    await evalInPage(cdp, clickNav("版本比较"));
    await sleep(2500);
    report.compare_on_open = await evalInPage(cdp, COMPARE_STATE);
    report.active_collapsed = await evalInPage(cdp, ACTIVE_STATE);
    report.screenshots.compare = await screenshot(cdp, PREFIX + "_compare.png");
    if (MODE === "judge") {
      await evalInPage(cdp, clickText("标准比较"));
      await sleep(1500);
      report.compare_after_manual_click = await evalInPage(cdp, COMPARE_STATE);
      report.screenshots.compare_manual = await screenshot(cdp, PREFIX + "_compare_manual_click.png");
      await evalInPage(cdp, String.raw`(() => { const b = document.getElementById('cmp-b'); const o = [...b.options].find(o => /post-activate/.test(o.textContent)); b.value = o.value; b.dispatchEvent(new Event('change')); return b.value; })()`);
      await sleep(300);
      await evalInPage(cdp, clickText("标准比较"));
      await sleep(1500);
      report.compare_manual_post_activate = await evalInPage(cdp, COMPARE_STATE);
      report.screenshots.compare_post_activate = await screenshot(cdp, PREFIX + "_compare_manual_post_activate.png");
    }
    await evalInPage(cdp, "(() => { const d = document.getElementById('active-paths'); if (d) d.open = true; return !!d; })()");
    await sleep(300);
    report.active_expanded = await evalInPage(cdp, ACTIVE_STATE);
    report.screenshots.active_expanded = await screenshot(cdp, PREFIX + "_active_expanded.png", "#view-compare .panel");
    const copyClicked = await evalInPage(cdp, "(() => { const b = document.getElementById('btn-copy-active-sha'); if (!b) return false; b.click(); return true; })()");
    await sleep(800);
    report.copy = { clicked: copyClicked };
    report.copy.button_text_after = await evalInPage(cdp, "(document.getElementById('btn-copy-active-sha')||{}).textContent");
    report.copy.toast = await evalInPage(cdp, "(document.getElementById('toast')||{}).textContent");
    try { report.copy.clipboard = await evalInPage(cdp, "navigator.clipboard.readText()"); } catch (e) { report.copy.clipboard_error = String(e); }
    report.copy.expected_active_sha = await evalInPage(cdp, "fetch('/api/active').then(r=>r.json()).then(d => (d.pointer||{}).active_sha256 || null)");
  }

  if (MODE === "judge" || MODE === "disable") {
    await evalInPage(cdp, clickNav("插件配置"));
    await sleep(1500);
    report.exceptions_before = await evalInPage(cdp, EXC_STATE);
    report.screenshots.plugins = await screenshot(cdp, PREFIX + "_plugins.png");
    if (MODE === "disable" && report.exceptions_before.disable_button && !report.exceptions_before.disable_button.disabled) {
      const pid = report.exceptions_before.disable_button.pid;
      const plugState = "fetch('/api/plugins').then(r=>r.json()).then(d => Object.fromEntries(d.plugins.map(p => [p.plugin_id, p.enabled])))";
      report.plugin_enabled_before = await evalInPage(cdp, plugState);
      await evalInPage(cdp, "(() => { document.getElementById('btn-disable-failed-plugin').click(); return true; })()");
      await sleep(1500);
      report.exceptions_after_disable = await evalInPage(cdp, EXC_STATE);
      report.plugin_enabled_after = await evalInPage(cdp, plugState);
      report.plugin_list_checkbox_after = await evalInPage(cdp, "(() => { const i = [...document.querySelectorAll('#plugin-list input[type=checkbox]')].find(x => x.dataset.pid === " + JSON.stringify(pid) + "); return i ? i.checked : null; })()");
      report.screenshots.plugins_after_disable = await screenshot(cdp, PREFIX + "_plugins_after_disable.png");
      if (report.plugin_enabled_before[pid]) {
        await evalInPage(cdp, "fetch('/api/plugins/set', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({plugin_id: " + JSON.stringify(pid) + ", enabled: true})}).then(r=>r.json())");
        report.plugin_enabled_restored = await evalInPage(cdp, plugState);
      }
    }
  }
  await writeFile(path.join(OUT_DIR, PREFIX + "_drive_report.json"), JSON.stringify(report, null, 2) + "\n");
  console.log(JSON.stringify(report, null, 2));
} catch (e) {
  console.error(e); process.exitCode = 1;
} finally {
  chrome.kill("SIGTERM"); await sleep(400); try { chrome.kill("SIGKILL"); } catch {}
}
