#!/usr/bin/env node
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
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

const BASE_URL = process.argv[2] || "http://127.0.0.1:8765/";
const OUT_DIR = path.resolve(process.argv[3] || "验收/workbench");
const PORT = Number(process.argv[4] || "9223");
const CHROME = findChrome();

await mkdir(OUT_DIR, { recursive: true });
const userData = path.join(OUT_DIR, ".chrome-reshoot-profile");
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
}

async function waitJson(url, tries = 40) {
  for (let i = 0; i < tries; i++) {
    try {
      const r = await fetch(url);
      if (r.ok) return await r.json();
    } catch {}
    await sleep(250);
  }
  throw new Error("CDP not ready " + url);
}

async function evalInPage(cdp, expression) {
  const r = await cdp.call("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails.text || r.exceptionDetails));
  return r.result?.value;
}

async function screenshot(cdp, file) {
  const r = await cdp.call("Page.captureScreenshot", { format: "png", fromSurface: true });
  await writeFile(file, Buffer.from(r.data, "base64"));
}

const report = {};
try {
  const tabs = await waitJson("http://127.0.0.1:" + PORT + "/json/list");
  const page = tabs.find((t) => t.type === "page") || tabs[0];
  const cdp = new Cdp(page.webSocketDebuggerUrl);
  await cdp.call("Page.enable");
  await cdp.call("Runtime.enable");
  for (let i = 0; i < 40; i++) {
    const ready = await evalInPage(cdp, "!!document.querySelector('#view-nav')");
    if (ready) break;
    await sleep(200);
  }

  // Only click view-nav 审核证据
  await evalInPage(cdp, `(() => {
    const b = [...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim() === '审核证据');
    if (!b) throw new Error('missing 审核证据');
    b.click();
    return b.dataset.view;
  })()`);

  let evidence = null;
  for (let i = 0; i < 40; i++) {
    evidence = await evalInPage(cdp, `(() => {
      const sel = document.getElementById('run-select');
      const opt = sel && sel.options[sel.selectedIndex];
      const items = [...document.querySelectorAll('#unit-list .list-item')];
      const explain = (document.getElementById('explain-panel') || {}).innerText || '';
      const c = document.getElementById('evCanvas');
      let nonBlack = false;
      if (c && c.width && c.height) {
        const ctx = c.getContext('2d');
        const data = ctx.getImageData(0, 0, c.width, c.height).data;
        for (let i = 0; i < data.length; i += 16) {
          if (data[i] > 20 || data[i+1] > 20 || data[i+2] > 20) { nonBlack = true; break; }
        }
      }
      return {
        selected: opt ? opt.textContent.trim() : null,
        unitCount: items.length,
        firstUnit: items[0] ? items[0].innerText.trim().slice(0, 80) : null,
        explain: explain.slice(0, 400),
        canvasNonBlack: nonBlack,
        canvasW: c ? c.width : 0,
        canvasH: c ? c.height : 0,
      };
    })()`);
    if (evidence.unitCount > 0 && evidence.canvasNonBlack && /规则 ID/.test(evidence.explain)) break;
    await sleep(250);
  }
  report.evidence = evidence;
  await screenshot(cdp, path.join(OUT_DIR, "view_evidence.png"));

  // Only click view-nav 版本比较
  await evalInPage(cdp, `(() => {
    const b = [...document.querySelectorAll('#view-nav button')].find(x => x.textContent.trim() === '版本比较');
    if (!b) throw new Error('missing 版本比较');
    b.click();
    return b.dataset.view;
  })()`);

  let compare = null;
  for (let i = 0; i < 60; i++) {
    compare = await evalInPage(cdp, `(() => {
      const a = document.getElementById('cmp-a');
      const b = document.getElementById('cmp-b');
      const oa = a && a.options[a.selectedIndex];
      const ob = b && b.options[b.selectedIndex];
      const result = (document.getElementById('compare-result') || {}).innerText || '';
      return {
        baseline: oa ? oa.textContent.trim() : null,
        candidate: ob ? ob.textContent.trim() : null,
        same: !!(a && b && a.value && a.value === b.value),
        result: result.slice(0, 800),
      };
    })()`);
    if (compare.baseline && compare.candidate && !compare.same && compare.result.trim()) break;
    await sleep(250);
  }
  report.compare = compare;
  await screenshot(cdp, path.join(OUT_DIR, "view_compare.png"));

  await writeFile(path.join(OUT_DIR, "reshoot_two_views.json"), JSON.stringify(report, null, 2) + "\n");
  console.log(JSON.stringify(report, null, 2));
} catch (e) {
  console.error(e);
  process.exitCode = 1;
} finally {
  chrome.kill("SIGTERM");
  await sleep(400);
  try { chrome.kill("SIGKILL"); } catch {}
}
