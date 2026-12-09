#!/usr/bin/env node
/**
 * Drive the local workbench via Chrome DevTools Protocol.
 * Clicks by button text / accessible names (no coordinate hard-clicks).
 * Usage: node scripts/ux_drive_chrome.mjs --url http://127.0.0.1:8765/ --out 验收/workbench
 */
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, writeFile, readFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import path from "node:path";
import { createHash } from "node:crypto";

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
function flag(name, def) {
  const i = args.indexOf(name);
  return i >= 0 ? args[i + 1] : def;
}
const BASE_URL = flag("--url", "http://127.0.0.1:8765/");
const OUT_DIR = path.resolve(flag("--out", "验收/workbench"));
const PORT = Number(flag("--debug-port", "9222"));
const CHROME = findChrome();

await mkdir(OUT_DIR, { recursive: true });

async function waitJson(url, tries = 40) {
  for (let i = 0; i < tries; i++) {
    try {
      const r = await fetch(url);
      if (r.ok) return await r.json();
    } catch {}
    await sleep(250);
  }
  throw new Error("CDP endpoint not ready: " + url);
}

class Cdp {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.n = 0;
    this.pending = new Map();
    this.ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error)));
        else resolve(msg.result);
      }
    };
    this.ready = new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = reject;
    });
  }
  async call(method, params = {}) {
    await this.ready;
    const id = ++this.n;
    this.ws.send(JSON.stringify({ id, method, params }));
    return await new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error("CDP timeout " + method));
        }
      }, 60000);
    });
  }
  close() {
    try { this.ws.close(); } catch {}
  }
}

async function evalInPage(cdp, expression) {
  const r = await cdp.call("Runtime.evaluate", {
    expression,
    awaitPromise: true,
    returnByValue: true,
  });
  if (r.exceptionDetails) {
    throw new Error("eval failed: " + JSON.stringify(r.exceptionDetails.text || r.exceptionDetails));
  }
  return r.result?.value;
}

async function screenshot(cdp, file) {
  const r = await cdp.call("Page.captureScreenshot", { format: "png", fromSurface: true });
  const buf = Buffer.from(r.data, "base64");
  await writeFile(file, buf);
  return buf.length;
}

const userData = path.join(OUT_DIR, ".chrome-profile");
await mkdir(userData, { recursive: true });
const chrome = spawn(CHROME, [
  "--remote-debugging-port=" + PORT,
  "--user-data-dir=" + userData,
  "--no-first-run",
  "--no-default-browser-check",
  "--disable-extensions",
  "--window-size=1440,1100",
  "--headless=new",
  "--disable-gpu",
  BASE_URL,
], { stdio: ["ignore", "ignore", "pipe"] });

const report = {
  ok: false,
  url: BASE_URL,
  checks: {},
  screenshots: {},
  ax_names: [],
  errors: [],
};

try {
  const tabs = await waitJson("http://127.0.0.1:" + PORT + "/json/list");
  const page = tabs.find((t) => t.type === "page") || tabs[0];
  if (!page?.webSocketDebuggerUrl) throw new Error("no page target");
  const cdp = new Cdp(page.webSocketDebuggerUrl);
  await cdp.call("Page.enable");
  await cdp.call("Runtime.enable");
  await cdp.call("Accessibility.enable");
  for (let i = 0; i < 40; i++) {
    const ready = await evalInPage(
      cdp,
      "!!document.querySelector('#p-ux-01-entries') && !!document.querySelector('#view-nav')"
    );
    if (ready) break;
    await sleep(250);
  }

  const entryLabels = ["导入全部规则", "单条真实构建", "证据定位", "候选激活", "版本回滚"];
  const viewLabels = ["规则管理", "构建状态", "审核证据", "版本比较", "插件配置"];
  const viewFiles = {
    "规则管理": "view_rules.png",
    "构建状态": "view_builds.png",
    "审核证据": "view_evidence.png",
    "版本比较": "view_compare.png",
    "插件配置": "view_plugins.png",
  };

  const foundEntries = await evalInPage(
    cdp,
    "(() => { const texts = [...document.querySelectorAll('#p-ux-01-entries button')].map(b => b.textContent.trim()); return " +
      JSON.stringify(entryLabels) +
      ".map(t => ({t, ok: texts.includes(t)})); })()"
  );
  report.checks.ux01_entries = foundEntries;
  report.checks.ux01 = foundEntries.every((x) => x.ok);

  const shotHashes = {};
  for (const name of viewLabels) {
    await evalInPage(
      cdp,
      "(() => { const b = [...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim() === " +
        JSON.stringify(name) +
        "); if (!b) throw new Error('missing view'); b.click(); return b.dataset.view; })()"
    );
    if (name === '审核证据') {
      for (let i = 0; i < 40; i++) {
        const n = await evalInPage(cdp, "document.querySelectorAll('#unit-list .list-item').length");
        if (n > 0) break;
        await sleep(250);
      }
    } else if (name === '版本比较') {
      for (let i = 0; i < 40; i++) {
        const st = await evalInPage(cdp, "(() => { const a=document.getElementById('cmp-a'); const b=document.getElementById('cmp-b'); const r=(document.getElementById('compare-result')||{}).innerText||''; return {same: !!(a&&b&&a.value&&a.value===b.value), hasResult: !!r.trim()}; })()");
        if (st && !st.same && st.hasResult) break;
        await sleep(250);
      }
    } else {
      await sleep(450);
    }
    const fileName = viewFiles[name];
    const fp = path.join(OUT_DIR, fileName);
    const n = await screenshot(cdp, fp);
    const buf = await readFile(fp);
    const h = createHash("sha256").update(buf).digest("hex");
    shotHashes[fileName] = { bytes: n, sha256: h };
    report.screenshots[fileName] = shotHashes[fileName];
  }
  const unique = new Set(Object.values(shotHashes).map((x) => x.sha256));
  report.checks.ux04_views_present = viewLabels;
  report.checks.ux04_screenshots_distinct = unique.size === viewLabels.length;
  report.checks.ux04 = report.checks.ux04_screenshots_distinct;

  await evalInPage(
    cdp,
    "[...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim()==='规则管理').click()"
  );
  await sleep(200);
  await screenshot(cdp, path.join(OUT_DIR, "home.png"));

  await evalInPage(
    cdp,
    "[...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim()==='规则管理').click()"
  );
  await sleep(200);
  await evalInPage(
    cdp,
    "(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='导入含坏行测试文件'); if(!b) throw new Error('no bad import'); b.click(); return true; })()"
  );
  await sleep(1800);
  const badImport = await evalInPage(
    cdp,
    "(() => { const t = (document.getElementById('import-result')||{}).innerText || ''; return { text: t.slice(0,1200), hasObject: /失败对象|坏行|JSONL/.test(t), hasReason: /原因|error|失败/.test(t), hasNext: /可继续|重试|修正/.test(t) }; })()"
  );
  report.checks.ux03_bad_import = badImport;
  await screenshot(cdp, path.join(OUT_DIR, "ux03_bad_import.png"));

  await evalInPage(
    cdp,
    "[...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim()==='构建状态').click()"
  );
  await sleep(200);
  await evalInPage(
    cdp,
    "(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='注入坏规则失败'); if(!b) throw new Error('no inject'); b.click(); return true; })()"
  );
  await sleep(2500);
  const badBuild = await evalInPage(
    cdp,
    "(() => { const t = (document.getElementById('build-msg')||{}).innerText || ''; return { text: t.slice(0,1200), hasObject: /失败对象|job|构建失败/.test(t), hasReason: /原因|error|失败/.test(t), hasNext: /可继续|重试|修正/.test(t) }; })()"
  );
  report.checks.ux03_bad_build = badBuild;
  await screenshot(cdp, path.join(OUT_DIR, "ux03_bad_build.png"));

  await fetch(new URL("/api/plugins/set", BASE_URL), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ plugin_id: "crash_demo", enabled: true }),
  });
  await fetch(new URL("/api/plugins/set", BASE_URL), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ plugin_id: "conclusion", enabled: true }),
  });
  await evalInPage(
    cdp,
    "[...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim()==='插件配置').click()"
  );
  await sleep(300);
  await evalInPage(
    cdp,
    "(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='运行评估'); if(!b) throw new Error('no eval'); b.click(); return true; })()"
  );
  await sleep(5000);
  const badPlugin = await evalInPage(
    cdp,
    "(() => { const box = document.getElementById('eval-result'); const t = (box && box.innerText) || ''; return { text: t.slice(0,1500), hasObject: /失败插件|crash_demo/.test(t), hasReason: /plugin_failed|失败|原因|Traceback|crash/.test(t), hasNext: /可继续|禁用|重跑/.test(t), fromEvalResult: true }; })()"
  );
  report.checks.ux03_bad_plugin = badPlugin;
  await screenshot(cdp, path.join(OUT_DIR, "plugins.png"));
  await screenshot(cdp, path.join(OUT_DIR, "ux03_plugin_fail.png"));
  report.checks.ux03 =
    !!(badImport.hasObject && badImport.hasReason && badImport.hasNext) &&
    !!(badBuild.hasObject && badBuild.hasReason && badBuild.hasNext) &&
    !!(badPlugin.hasObject && badPlugin.hasReason && badPlugin.hasNext);

  await evalInPage(
    cdp,
    "[...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim()==='审核证据').click()"
  );
  await sleep(200);
  await evalInPage(
    cdp,
    "(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='加载 baseline 预测'); if (b) b.click(); return !!b; })()"
  );
  await sleep(2800);
  const clicked = await evalInPage(
    cdp,
    "(() => { const items = [...document.querySelectorAll('#unit-list .list-item')]; const hit = items.find(x => (x.textContent||'').trim().length > 0); if (hit) { hit.click(); return hit.textContent.trim().slice(0,120); } return null; })()"
  );
  await sleep(1800);
  const explain = await evalInPage(
    cdp,
    "(() => { const t = (document.getElementById('explain-panel')||{}).innerText || ''; return { text: t.slice(0,2000), clicked: " +
      JSON.stringify(clicked) +
      " }; })()"
  );
  if (explain && explain.text) {
    explain.hasRuleId = /规则 ID \/ 版本/.test(explain.text) && /R\d+|B\d+/.test(explain.text);
    explain.hasRuleText = /规则原文/.test(explain.text) && explain.text.length > 40;
    explain.hasConclusion = /结论与理由/.test(explain.text);
    explain.hasMaterial = /材料 \/ 源页/.test(explain.text);
    explain.hasArtifact = /产物版本 \/ 哈希/.test(explain.text) && /[a-f0-9]{16,}/.test(explain.text);
  }
  report.checks.ux02_explain = explain;
  report.checks.ux02 =
    !!(explain && explain.hasRuleId && explain.hasRuleText && explain.hasConclusion && explain.hasMaterial && explain.hasArtifact);
  await screenshot(cdp, path.join(OUT_DIR, "ux02_explain.png"));

  const ax = await cdp.call("Accessibility.getFullAXTree");
  const names = [];
  for (const n of ax.nodes || []) {
    const name = n.name?.value || n.role?.value;
    if (name && /导入|构建|证据|激活|回滚|规则|插件|比较/.test(String(name))) names.push(String(name));
  }
  report.ax_names = [...new Set(names)].slice(0, 40);
  report.ok = !!(report.checks.ux01 && report.checks.ux02 && report.checks.ux03 && report.checks.ux04);
  await writeFile(path.join(OUT_DIR, "ux_drive_report.json"), JSON.stringify(report, null, 2) + "\n");
  console.log(JSON.stringify({
    ok: report.ok,
    checks: {
      ux01: report.checks.ux01,
      ux02: report.checks.ux02,
      ux03: report.checks.ux03,
      ux04: report.checks.ux04,
      distinct_shots: unique.size,
    },
  }, null, 2));
  cdp.close();
} catch (e) {
  report.errors.push(String(e && e.stack || e));
  await writeFile(path.join(OUT_DIR, "ux_drive_report.json"), JSON.stringify(report, null, 2) + "\n");
  console.error(e);
  process.exitCode = 1;
} finally {
  chrome.kill("SIGTERM");
  await sleep(500);
  try { chrome.kill("SIGKILL"); } catch {}
}
