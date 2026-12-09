#!/usr/bin/env node
// P-UX-03 复验：按用户路径点击，检查坏行摘要覆盖全部坏行 + 插件页异常面板来自真实记录。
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

const args = process.argv.slice(2);
const flag = (n, d) => { const i = args.indexOf(n); return i >= 0 ? args[i + 1] : d; };
const BASE_URL = flag("--url", "http://127.0.0.1:8766/");
const OUT_DIR = path.resolve(flag("--out", "验收/workbench"));
const PORT = Number(flag("--debug-port", "9223"));
const CHROME = findChrome();
await mkdir(OUT_DIR, { recursive: true });

async function waitJson(url, tries = 40) {
  for (let i = 0; i < tries; i++) {
    try { const r = await fetch(url); if (r.ok) return await r.json(); } catch {}
    await sleep(250);
  }
  throw new Error("CDP not ready");
}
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
      setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); reject(new Error("timeout " + method)); } }, 60000);
    });
  }
}
async function ev(cdp, expression) {
  const r = await cdp.call("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error("eval failed: " + JSON.stringify(r.exceptionDetails));
  return r.result?.value;
}
async function shot(cdp, file, selector) {
  let clip;
  if (selector) {
    const rect = await ev(cdp, "(() => { const e = document.querySelector(" + JSON.stringify(selector) + "); e.scrollIntoView({block:'start'}); const hh = (document.querySelector('header')||{offsetHeight:0}).offsetHeight; window.scrollBy(0, -(hh + 12)); const r = e.getBoundingClientRect(); return {x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height}; })()");
    await sleep(200);
    clip = { x: Math.max(0, rect.x - 8), y: Math.max(0, rect.y - 8), width: rect.w + 16, height: rect.h + 16, scale: 1 };
  }
  const r = await cdp.call("Page.captureScreenshot", { format: "png", captureBeyondViewport: !!clip, ...(clip ? { clip } : {}) });
  await writeFile(file, Buffer.from(r.data, "base64"));
}
const clickView = (name) => "(() => { const b=[...document.querySelectorAll('#view-nav button')].find(x=>x.textContent.trim()===" + JSON.stringify(name) + "); if(!b) throw new Error('no view'); b.click(); return true; })()";
const clickBtn = (text) => "(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()===" + JSON.stringify(text) + "); if(!b) throw new Error('no button " + text + "'); b.click(); return true; })()";

const profile = path.join(os.tmpdir(), "pux03-chrome-" + PORT);
const chrome = spawn(CHROME, ["--remote-debugging-port=" + PORT, "--user-data-dir=" + profile, "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--window-size=1440,1400", "--headless=new", "--disable-gpu", BASE_URL], { stdio: "ignore" });
const report = { url: BASE_URL, steps: {} };
try {
  const tabs = await waitJson("http://127.0.0.1:" + PORT + "/json/list");
  const page = tabs.find((t) => t.type === "page") || tabs[0];
  const cdp = new Cdp(page.webSocketDebuggerUrl);
  await cdp.call("Page.enable"); await cdp.call("Runtime.enable");
  for (let i = 0; i < 40; i++) { if (await ev(cdp, "!!document.querySelector('#pux03-slot-import .pux03-empty, #pux03-slot-import div:nth-child(2)') && !/读取中/.test(document.getElementById('pux03-exceptions').innerText)")) break; await sleep(250); }

  const panelText = "document.getElementById('pux03-exceptions').innerText";
  // 0) 进入插件页，记录操作前的面板
  await ev(cdp, clickView("插件配置")); await sleep(800);
  report.steps.before = await ev(cdp, panelText);
  await shot(cdp, path.join(OUT_DIR, "pux03_panel_before.png"), "#pux03-exceptions");

  // 1) 规则管理 → 导入含坏行测试文件
  await ev(cdp, clickView("规则管理")); await sleep(300);
  await ev(cdp, clickBtn("导入含坏行测试文件")); await sleep(1800);
  report.steps.bad_import_summary = await ev(cdp, "(document.getElementById('import-result')||{}).innerText");
  await shot(cdp, path.join(OUT_DIR, "bad_import_all_lines.png"), "#view-rules .panel");

  // 2) 构建状态 → 注入坏规则失败
  await ev(cdp, clickView("构建状态")); await sleep(300);
  await ev(cdp, clickBtn("注入坏规则失败")); await sleep(3000);
  report.steps.bad_build = await ev(cdp, "(document.getElementById('build-msg')||{}).innerText");

  // 3) 插件配置 → 勾选 crash_demo → 运行评估
  await ev(cdp, clickView("插件配置")); await sleep(500);
  report.steps.crash_enabled_by_click = await ev(cdp, "(() => { const inp=[...document.querySelectorAll('#plugin-list input[type=checkbox]')].find(x=>x.dataset.pid==='crash_demo'); if(!inp) return 'no checkbox'; if(!inp.checked){ inp.click(); return 'clicked'; } return 'already'; })()");
  await sleep(800);
  await ev(cdp, clickBtn("运行评估"));
  for (let i = 0; i < 80; i++) { const t = await ev(cdp, "(document.getElementById('eval-result')||{}).innerText || ''"); if (/plugin_failed|plugin_timeout/.test(t)) break; await sleep(500); }
  report.steps.eval_result = await ev(cdp, "((document.getElementById('eval-result')||{}).innerText||'').slice(0,1500)");
  await sleep(800);
  // 4) 面板
  report.steps.after = await ev(cdp, panelText);
  report.steps.slots = await ev(cdp, "(() => { const g = id => (document.getElementById(id)||{}).innerText || ''; return { import: g('pux03-slot-import'), build: g('pux03-slot-build'), plugin: g('pux03-slot-plugin') }; })()");
  await shot(cdp, path.join(OUT_DIR, "pux03_panel_real.png"), "#pux03-exceptions");
  await shot(cdp, path.join(OUT_DIR, "pux03_plugins_view_full.png"));
  report.api_exceptions = await (await fetch(new URL("/api/exceptions", BASE_URL))).json();

  const s = report.steps.bad_import_summary || "";
  const summary = s.split("\n").filter(l => /^(失败对象|原因|可继续)：/.test(l.trim()));
  report.checks = {
    summary_lines: summary,
    summary_lists_line2_and_3: /失败对象：规则 JSONL 第 2、3 行（共 2 条坏行）/.test(s),
    summary_line3_reason_missing_rule_text: /第 3 行：缺少 rule_text/.test(s),
    summary_line3_next_is_fill_rule_text: /第 3 行：在该行补上 rule_text 后重导/.test(s),
    detail_line3_not_fix_json: !/"line_no": 3,[\s\S]*?"next_action": "修正该行 JSON/.test(s),
  };
  const slots = report.steps.slots;
  const banned = ["含行号", "对应 job / 规则 ID@版本", "插件名（conclusion / evidence / crash_demo / timeout_demo）"];
  const all = slots.import + slots.build + slots.plugin;
  report.checks.panel_no_template_phrases = !banned.some(b => all.includes(b));
  report.checks.panel_import_real = /imp_/.test(slots.import) && /第 2、3 行/.test(slots.import) && /第 3 行：在该行补上 rule_text/.test(slots.import);
  report.checks.panel_build_real = /job_/.test(slots.build) && /bad_rule/.test(slots.build);
  report.checks.panel_plugin_real = /crash_demo/.test(slots.plugin) && /plugin_failed|plugin_timeout/.test(slots.plugin) && /evr_/.test(slots.plugin);
  report.ok = Object.entries(report.checks).filter(([k]) => k !== "summary_lines").every(([, v]) => v === true);
  await writeFile(path.join(OUT_DIR, "pux03_drive_report.json"), JSON.stringify(report, null, 2) + "\n");
  console.log(JSON.stringify(report, null, 2));
} catch (e) {
  report.error = String(e && e.stack || e);
  await writeFile(path.join(OUT_DIR, "pux03_drive_report.json"), JSON.stringify(report, null, 2) + "\n");
  console.error(report.error);
  process.exitCode = 1;
} finally {
  chrome.kill("SIGTERM"); await sleep(400); try { chrome.kill("SIGKILL"); } catch {}
}
