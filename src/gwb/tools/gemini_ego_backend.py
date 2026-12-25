"""Gemini Web automation backend running natively over ego lite (ego-browser) TaskSpaces."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.tools import browser_tools
from gwb.tools.dispatcher import ToolError, opt_bool, opt_int, text
from gwb.tools.gemini_mailbox import (
    MAIN_CHAT_PREFIX,
    _app_base_url,
    _extract_chat_id,
    _format_child_title,
    _format_main_title,
    _load_sessions,
    _remove_sessions,
    _upsert_session,
    ack_mailbox_messages,
    coalesce_mailbox_messages,
    enqueue_main_chat_message,
    peek_mailbox_messages,
    resolve_chat_app_base_url,
)

_EGO_GEMINI_COMMON_JS = r"""
const _sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const _CHAT_ID_RE = /\/app\/([A-Za-z0-9_-]{6,})/;
const _RESERVED_APP_SEGS = new Set([
  "download", "settings", "extensions", "gems", "mystuff", "saved-info",
  "scheduled", "updates", "help", "faq", "customize", "app", "unknown",
]);

function extractChatId(url) {
  const m = String(url || "").match(_CHAT_ID_RE);
  if (!m) return "";
  return _RESERVED_APP_SEGS.has(m[1].toLowerCase()) ? "" : m[1];
}

function appBaseUrl(url, fallback) {
  const m = String(url || "").trim().match(/^(https?:\/\/gemini\.google\.com(?:\/u\/\d+)?\/app)(?:[/?#]|$)/i);
  return m ? m[1] : (fallback || "https://gemini.google.com/app");
}

async function openSpace(spaceName) {
  let spaces = await listTaskSpaces();
  let found = spaces.find((s) => s.name === spaceName);
  if (!found) {
    try {
      return await createTaskSpace(spaceName);
    } catch (err) {
      if (!String(err && err.message ? err.message : err).includes("EGO_TASK_SPACE_NAME_IN_USE")) {
        throw err;
      }
      spaces = await listTaskSpaces();
      found = spaces.find((s) => s.name === spaceName);
      if (!found) throw err;
    }
  }
  if (found.ownership === "user") return await claimTaskSpace(spaceName);
  if (found.ownership === "agentDelegatedToUser") return await takeOverTaskSpace(spaceName);
  return await useTaskSpace(spaceName);
}

function isReusableBlank(url) {
  const low = String(url || "").trim().toLowerCase();
  return low === "" || low === "about:blank" || low.startsWith("edge://newtab") || low.startsWith("chrome://newtab");
}

function pickPage(tabs, task, opts = {}) {
  const chatId = opts.chatId || "";
  if (!tabs || tabs.length === 0) return { page: task.page("p1"), tab: null, index: 0 };
  if (chatId) {
    const exactIdx = tabs.findIndex((t) => extractChatId(t.url) === chatId);
    if (exactIdx >= 0) return { page: tabs[exactIdx].page, tab: tabs[exactIdx], index: exactIdx };
  }
  if (typeof opts.tabIndex === "number" && opts.tabIndex >= 0 && opts.tabIndex < tabs.length) {
    return { page: tabs[opts.tabIndex].page, tab: tabs[opts.tabIndex], index: opts.tabIndex };
  }
  const agentGemIdx = tabs.findIndex(
    (t) => t.openedBy !== "unknown" && String(t.url || "").toLowerCase().includes("gemini.google.com")
  );
  if (agentGemIdx >= 0) return { page: tabs[agentGemIdx].page, tab: tabs[agentGemIdx], index: agentGemIdx };
  const anyGemIdx = tabs.findIndex((t) => String(t.url || "").toLowerCase().includes("gemini.google.com"));
  if (anyGemIdx >= 0) return { page: tabs[anyGemIdx].page, tab: tabs[anyGemIdx], index: anyGemIdx };
  const blankIdx = tabs.findIndex((t) => t.openedBy !== "unknown" && isReusableBlank(t.url));
  if (blankIdx >= 0) return { page: tabs[blankIdx].page, tab: tabs[blankIdx], index: blankIdx };
  const lastIdx = tabs.length - 1;
  return { page: tabs[lastIdx].page, tab: tabs[lastIdx], index: lastIdx };
}

async function detectIssue(page, task, cfg) {
  let info = null;
  try {
    info = await page.evaluate((inputSels) => {
      const isVisible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (!st || st.display === "none" || st.visibility === "hidden") return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      let hasEditor = false;
      for (const sel of inputSels) {
        for (const el of document.querySelectorAll(sel)) {
          if (isVisible(el)) { hasEditor = true; break; }
        }
        if (hasEditor) break;
      }
      const stopNodes = document.querySelectorAll('button[aria-label*="Stop"], button[aria-label*="停止"]');
      let generating = false;
      for (const el of stopNodes) {
        if (isVisible(el)) { generating = true; break; }
      }
      return {
        url: location.href || "",
        title: document.title || "",
        body: (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : ""),
        hasEditor,
        generating,
      };
    }, cfg.inputSelectors);
  } catch (_e) {
    return null;
  }
  const lowUrl = String(info.url || "").toLowerCase();
  if (lowUrl.includes("accounts.google.com") || lowUrl.includes("/servicelogin")) {
    await task.handOff();
    return "not_logged_in";
  }
  const hay = `${info.title}\n${info.url}\n${info.body}`.toLowerCase();
  for (const m of cfg.loginMarkers || []) {
    if (hay.includes(m)) {
      await task.handOff();
      return "not_logged_in";
    }
  }
  for (const m of cfg.captchaMarkers || []) {
    if (hay.includes(m)) {
      if (info.hasEditor && !lowUrl.includes("google.com/sorry") && !lowUrl.includes("/sorry/index")) {
        continue;
      }
      await task.handOff();
      return `captcha:${m}`;
    }
  }
  for (const m of cfg.securityMarkers || []) {
    if (hay.includes(m)) {
      if (info.hasEditor) continue;
      await task.handOff();
      return `captcha:${m}`;
    }
  }
  for (const m of cfg.riskMarkers || []) {
    if (hay.includes(m)) {
      return `risk:${m}`;
    }
  }
  return null;
}

async function ensureSidebarOpen(page, sidebarSels) {
  const alreadyVisible = await page.evaluate(() => {
    for (const a of document.querySelectorAll('a[href*="/app/"]')) {
      const r = a.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) return true;
    }
    return false;
  });
  if (alreadyVisible) return;
  const clicked = await page.evaluate((sels) => {
    for (const sel of sels) {
      for (const el of document.querySelectorAll(sel)) {
        const st = window.getComputedStyle(el);
        const r = el.getBoundingClientRect();
        if (!st || st.display === "none" || st.visibility === "hidden" || r.width === 0 || r.height === 0) continue;
        const aria = (el.getAttribute("aria-label") || "").toLowerCase();
        const txt = (el.innerText || "").toLowerCase();
        if (aria.includes("全部") || txt.includes("全部") || aria.includes("toggle all")) continue;
        el.click();
        return true;
      }
    }
    return false;
  }, sidebarSels);
  if (clicked) await _sleep(400);
}

async function switchChat(page, chatId, baseUrl, explicitUrl, cfg) {
  const curUrl = String(await page.url() || "");
  const dest = explicitUrl || (chatId ? `${baseUrl}/${chatId}` : baseUrl);
  if (explicitUrl) {
    if (curUrl !== explicitUrl) {
      await page.goto(explicitUrl);
      await _sleep(800);
    }
    return;
  }
  if (!curUrl.toLowerCase().includes("gemini.google.com")) {
    await page.goto(dest);
    await _sleep(1000);
    return;
  }
  const curBase = appBaseUrl(curUrl, "");
  if (chatId && curBase && curBase.toLowerCase() !== baseUrl.toLowerCase()) {
    await page.goto(dest);
    await _sleep(800);
    return;
  }
  if (chatId) {
    if (extractChatId(curUrl) === chatId) return;
    await ensureSidebarOpen(page, cfg.sidebarSelectors);
    const clicked = await page.evaluate((cid) => {
      const els = Array.from(document.querySelectorAll('a[href*="/app/"], [href*="/app/"]'));
      const hit = els.find((el) => (el.getAttribute("href") || "").includes("/app/" + cid));
      if (!hit) return false;
      hit.scrollIntoView({ block: "center" });
      hit.click();
      return true;
    }, chatId);
    if (clicked) {
      for (let i = 0; i < 10; i++) {
        await _sleep(300);
        if (extractChatId(await page.url()) === chatId) return;
      }
    }
    await page.goto(dest);
    await _sleep(800);
    return;
  }
  if (!extractChatId(curUrl)) return;
  const startedNew = await page.evaluate(() => {
    const sels = [
      'a[href="/app"]', 'a[href$="/app"]', '[data-test-id="new-chat-button"]',
      'button[aria-label*="New chat"]', 'button[aria-label*="新对话"]',
    ];
    for (const sel of sels) {
      for (const el of document.querySelectorAll(sel)) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          el.click();
          return true;
        }
      }
    }
    return false;
  });
  if (startedNew) {
    for (let i = 0; i < 6; i++) {
      await _sleep(300);
      if (!extractChatId(await page.url())) return;
    }
  }
  await page.goto(baseUrl);
  await _sleep(800);
}

async function isGenerating(page, stopSels) {
  return await page.evaluate((sels) => {
    for (const sel of sels) {
      for (const el of document.querySelectorAll(sel)) {
        const st = window.getComputedStyle(el);
        const r = el.getBoundingClientRect();
        if (st && st.display !== "none" && st.visibility !== "hidden" && r.width > 0 && r.height > 0) {
          return true;
        }
      }
    }
    return false;
  }, stopSels);
}

async function waitIdle(page, stopSels, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  let stable = 0;
  while (Date.now() < deadline) {
    if (!(await isGenerating(page, stopSels))) {
      stable += 1;
      if (stable >= 3) return true;
    } else {
      stable = 0;
    }
    await _sleep(1000);
  }
  return !(await isGenerating(page, stopSels));
}

async function extractLastResponse(page, cfg) {
  return await page.evaluate(({ subSels, respSels, stopSels }) => {
    const mergePre = (node, visibleTxt) => {
      const seen = new Set();
      const extras = [];
      const normVis = String(visibleTxt || "").replace(/\s+/g, "");
      for (const pre of node.querySelectorAll("pre, code-block pre")) {
        const t = String(pre.textContent || "").trim();
        if (!t || seen.has(t)) continue;
        seen.add(t);
        if (!normVis.includes(t.replace(/\s+/g, ""))) extras.push(t);
      }
      if (!extras.length) return visibleTxt;
      return visibleTxt ? (visibleTxt + "\n" + extras.join("\n\n")).trim() : extras.join("\n\n");
    };
    let generating = false;
    for (const sel of stopSels) {
      for (const el of document.querySelectorAll(sel)) {
        const st = window.getComputedStyle(el);
        const r = el.getBoundingClientRect();
        if (st && st.display !== "none" && st.visibility !== "hidden" && r.width > 0 && r.height > 0) {
          generating = true;
          break;
        }
      }
      if (generating) break;
    }
    const mrs = document.querySelectorAll("model-response");
    if (mrs.length > 0) {
      const last = mrs[mrs.length - 1];
      for (const subSel of subSels) {
        const nodes = last.querySelectorAll(subSel);
        if (nodes.length > 0) {
          const node = nodes[nodes.length - 1];
          const txt = mergePre(node, String(node.innerText || "").trim());
          if (txt) return { count: mrs.length, text: txt, generating, url: location.href || "" };
        }
      }
      return { count: mrs.length, text: "", generating, url: location.href || "" };
    }
    let firstEmpty = 0;
    for (const sel of respSels) {
      const nodes = document.querySelectorAll(sel);
      if (nodes.length > 0) {
        if (!firstEmpty) firstEmpty = nodes.length;
        const node = nodes[nodes.length - 1];
        const txt = mergePre(node, String(node.innerText || "").trim());
        if (txt) return { count: nodes.length, text: txt, generating, url: location.href || "" };
      }
    }
    return { count: firstEmpty, text: "", generating, url: location.href || "" };
  }, { subSels: cfg.taskReplySubselectors, respSels: cfg.responseSelectors, stopSels: cfg.stopSelectors });
}

async function locateEditor(page, inputSels, timeoutMs = 4000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await page.evaluate((sels) => {
      for (const old of document.querySelectorAll("[data-gwb-ego-editor]")) {
        old.removeAttribute("data-gwb-ego-editor");
      }
      for (const sel of sels) {
        for (const el of document.querySelectorAll(sel)) {
          const st = window.getComputedStyle(el);
          const r = el.getBoundingClientRect();
          if (st && st.display !== "none" && st.visibility !== "hidden" && r.width > 0 && r.height > 0) {
            el.setAttribute("data-gwb-ego-editor", "1");
            return true;
          }
        }
      }
      return false;
    }, inputSels);
    if (ok) return 'css=[data-gwb-ego-editor="1"]';
    await _sleep(250);
  }
  return null;
}

async function focusAndClearEditor(page, editorSel, keepChipName = "") {
  return await page.evaluate((chipName) => {
    const el = document.querySelector('[data-gwb-ego-editor="1"]');
    if (!el) return { ok: false, hasChip: false };
    if (chipName) {
      const chips = Array.from(el.querySelectorAll(
        'span.inline-chip, [data-at-mention-chip], .query-mention-chip, [data-chip-raw-text]'
      ));
      const match = chips.find((c) => ((c.innerText || "") + " " + (c.getAttribute("data-chip-raw-text") || "")).toLowerCase().includes(chipName.toLowerCase()));
      if (match) {
        let rootChip = match;
        while (rootChip.parentElement && rootChip.parentElement !== el && rootChip.parentElement.tagName !== "P" && rootChip.parentElement.tagName !== "DIV") {
          rootChip = rootChip.parentElement;
        }
        const kept = rootChip.cloneNode(true);
        el.replaceChildren();
        const p = document.createElement("p");
        p.appendChild(kept);
        const sp = document.createTextNode(" ");
        p.appendChild(sp);
        el.appendChild(p);
        el.focus();
        try {
          const sel = window.getSelection();
          const range = document.createRange();
          range.setStartAfter(sp);
          range.collapse(true);
          if (sel) { sel.removeAllRanges(); sel.addRange(range); }
        } catch (_e) {}
        el.dispatchEvent(new Event("input", { bubbles: true }));
        return { ok: true, hasChip: true };
      }
    }
    el.focus();
    if ("value" in el && (el.tagName === "TEXTAREA" || el.tagName === "INPUT")) {
      el.value = "";
      el.dispatchEvent(new Event("input", { bubbles: true }));
    } else {
      try {
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(el);
        if (sel) { sel.removeAllRanges(); sel.addRange(range); }
        document.execCommand("delete", false, null);
      } catch (_e) {}
      if (String(el.innerText || el.textContent || "").trim().length > 0) {
        const p = document.createElement("p");
        p.appendChild(document.createElement("br"));
        el.replaceChildren(p);
      }
      el.dispatchEvent(new Event("input", { bubbles: true }));
    }
    return { ok: true, hasChip: false };
  }, keepChipName);
}

async function ensureTaskMode(page, select) {
  const isRemy = await page.evaluate(() => Boolean(document.querySelector("chat-window.is-remy-mode")));
  if (isRemy) return;
  const deadline = Date.now() + (select ? 8000 : 1500);
  while (Date.now() < deadline) {
    const res = await page.evaluate((shouldClick) => {
      const candidates = Array.from(document.querySelectorAll('[role="tab"], button[aria-pressed]'));
      for (const el of candidates) {
        const txt = String(el.innerText || el.getAttribute("aria-label") || "").trim();
        if (!/^(?:任务|任務|Tasks?)$/i.test(txt)) continue;
        const st = window.getComputedStyle(el);
        const r = el.getBoundingClientRect();
        if (!st || st.display === "none" || st.visibility === "hidden" || r.width < 4 || r.height < 4) continue;
        const attr = el.getAttribute("aria-pressed") !== null ? "aria-pressed" : "aria-selected";
        if (el.getAttribute(attr) === "true") return "ok";
        if (shouldClick) {
          el.click();
          return "clicked";
        }
        return "not_selected";
      }
      return "missing";
    }, select);
    if (res === "ok") return;
    if (res === "not_selected" && !select) break;
    await _sleep(250);
  }
  throw new Error("Gemini Task mode unconfirmed. New chat blocked.");
}

async function activateMcpChip(page, connectorName) {
  const init = await focusAndClearEditor(page, 'css=[data-gwb-ego-editor="1"]', connectorName);
  if (init.hasChip) return true;
  const panelSel = '.at-mentions-v2-panel, [class*="at-mention"], .cdk-overlay-pane mat-option, .cdk-overlay-pane [role="listbox"], .cdk-overlay-pane [role="menu"]';
  const optSel = 'button.at-mentions-v2-item, .at-mentions-v2-panel [role="menuitem"], .cdk-overlay-pane [role="menuitem"], mat-option, [role="option"], .cdk-overlay-pane button, .cdk-overlay-pane [role="listitem"]';
  for (let attempt = 0; attempt < 3; attempt++) {
    await focusAndClearEditor(page, 'css=[data-gwb-ego-editor="1"]', "");
    await page.click('css=[data-gwb-ego-editor="1"]').catch(() => {});
    await page.focus('css=[data-gwb-ego-editor="1"]').catch(() => {});
    if (attempt === 2) {
      await page.keyboard.insertText("@");
      await page.evaluate(() => {
        const el = document.querySelector('[data-gwb-ego-editor="1"]');
        if (!el) return false;
        try {
          el.dispatchEvent(new InputEvent("input", { bubbles: true, data: "@", inputType: "insertText" }));
        } catch (_e) {
          el.dispatchEvent(new Event("input", { bubbles: true }));
        }
        return true;
      });
    } else {
      await page.keyboard.type("@", { delay: 35 });
    }
    const panelDeadline = Date.now() + 2500;
    let panelSeen = false;
    while (Date.now() < panelDeadline) {
      panelSeen = await page.evaluate((s) => Boolean(document.querySelector(s)), panelSel);
      if (panelSeen) break;
      await _sleep(150);
    }
    if (!panelSeen) {
      await page.keyboard.press("Escape").catch(() => {});
      continue;
    }
    await page.keyboard.type("Gemini Win", { delay: 25 });
    let hit = { found: false };
    const optDeadline = Date.now() + 1800;
    while (Date.now() < optDeadline) {
      await _sleep(200);
      hit = await page.evaluate(({ oSel, name }) => {
        for (const el of document.querySelectorAll(oSel)) {
          const txt = String(el.innerText || "").trim();
          if (!txt.toLowerCase().includes(name.toLowerCase())) continue;
          const st = window.getComputedStyle(el);
          const r = el.getBoundingClientRect();
          if (!st || st.display === "none" || st.visibility === "hidden" || r.width === 0 || r.height === 0) continue;
          if (String(el.getAttribute("aria-disabled") || "").toLowerCase() === "true") {
            return { disabled: true };
          }
          el.click();
          return { clicked: true };
        }
        return { found: false };
      }, { oSel: optSel, name: connectorName });
      if (hit && (hit.disabled || hit.clicked)) break;
    }
    if (hit && hit.disabled) {
      await page.keyboard.press("Escape").catch(() => {});
      await focusAndClearEditor(page, 'css=[data-gwb-ego-editor="1"]', "");
      throw new Error(
        "Gemini Win Bridge 连接器在 Gemini 端处于未连接或当前模型禁用状态（aria-disabled=true）；" +
        "请打开 https://gemini.google.com/customize/connectors 点击 Gemini Win Bridge -> Connect 重新连接。"
      );
    }
    if (hit && hit.clicked) {
      for (let i = 0; i < 6; i++) {
        await _sleep(200);
        const has = await page.evaluate((name) => {
          const el = document.querySelector('[data-gwb-ego-editor="1"]');
          if (!el) return false;
          const chips = Array.from(el.querySelectorAll('[data-at-mention-chip], .inline-chip, .query-mention-chip, [data-chip-raw-text]'));
          return chips.some((c) => ((c.innerText || "") + " " + (c.getAttribute("data-chip-raw-text") || "")).toLowerCase().includes(name.toLowerCase()));
        }, connectorName);
        if (has) {
          await page.keyboard.insertText(" ");
          return true;
        }
      }
    }
    await page.keyboard.press("Escape").catch(() => {});
  }
  await focusAndClearEditor(page, 'css=[data-gwb-ego-editor="1"]', "");
  return false;
}

async function sendPromptOnPage(page, task, opts, cfg) {
  const issue0 = await detectIssue(page, task, cfg);
  if (issue0) return { issue: issue0 };
  if (opts.taskMode === true) {
    await ensureTaskMode(page, true);
  }
  const prev = await extractLastResponse(page, cfg);
  const prevUqCount = await page.evaluate(() => document.querySelectorAll("user-query").length);

  if (opts.files && opts.files.length > 0) {
    const fileOk = await page.evaluate(() => {
      const inp = document.querySelector('input[type="file"]');
      if (!inp) return false;
      inp.setAttribute("data-gwb-ego-file", "1");
      return true;
    });
    if (!fileOk) throw new Error("未在 Gemini 页面找到文件上传输入框 input[type=file]。");
    await page.setInputFiles('css=[data-gwb-ego-file="1"]', opts.files);
    await _sleep(1000);
  }

  const editorSel = await locateEditor(page, cfg.inputSelectors, 4000);
  if (!editorSel) {
    throw new Error("未在 Gemini 页面找到输入框，可能未登录或前端改版；请先运行 Action=inspect 检查。");
  }

  let finalPrompt = String(opts.prompt || "");
  if (opts.enableMcp) {
    const activated = await activateMcpChip(page, cfg.connectorName);
    if (activated) {
      const stripped = finalPrompt.replace(/^\s*@Gemini\s+Win\s+Bridge[\s:：,，]*/i, "");
      finalPrompt = stripped.trim() ? stripped : "继续";
      await focusAndClearEditor(page, editorSel, cfg.connectorName);
    } else if (opts.requireMcpChip) {
      throw new Error(`未能激活 @${cfg.connectorName} 扩展标签 (mcp_chip_missing)，已中止裸发以保留信箱重试`);
    }
  } else {
    await focusAndClearEditor(page, editorSel, "");
  }

  if (opts.taskMode === true) {
    await ensureTaskMode(page, false);
  }

  await page.focus(editorSel).catch(() => {});
  await page.keyboard.insertText(finalPrompt);
  await _sleep(250);

  const sendDeadline = Date.now() + 2500;
  let clickedSend = false;
  while (Date.now() < sendDeadline) {
    clickedSend = await page.evaluate((sels) => {
      for (const sel of sels) {
        for (const el of document.querySelectorAll(sel)) {
          const st = window.getComputedStyle(el);
          const r = el.getBoundingClientRect();
          if (!st || st.display === "none" || st.visibility === "hidden" || r.width === 0 || r.height === 0) continue;
          if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;
          el.click();
          return true;
        }
      }
      return false;
    }, cfg.sendSelectors);
    if (clickedSend) break;
    await _sleep(200);
  }
  if (!clickedSend) {
    await page.keyboard.press("Control+Enter");
    await _sleep(300);
  }

  const headProbe = finalPrompt.replace(/@?\s*Gemini\s+Win\s+Bridge/gi, "").trim().slice(0, 12);
  let submitted = false;
  for (let tick = 0; tick < 10; tick++) {
    await _sleep(500);
    const st = await page.evaluate(({ stopSels, prevUq, probe }) => {
      let gen = false;
      for (const sel of stopSels) {
        for (const el of document.querySelectorAll(sel)) {
          const cs = window.getComputedStyle(el);
          const r = el.getBoundingClientRect();
          if (cs && cs.display !== "none" && cs.visibility !== "hidden" && r.width > 0 && r.height > 0) {
            gen = true;
            break;
          }
        }
        if (gen) break;
      }
      const uqNow = document.querySelectorAll("user-query").length;
      const ed = document.querySelector('[data-gwb-ego-editor="1"]');
      const rem = ed ? String(ed.innerText || ed.value || "").replace(/@?\s*Gemini\s+Win\s+Bridge/gi, "").trim() : "";
      return { gen, uqGrew: uqNow > prevUq, cleared: probe ? !rem.includes(probe) : rem.length === 0 };
    }, { stopSels: cfg.stopSelectors, prevUq: prevUqCount, probe: headProbe });
    if (st.gen || st.uqGrew || st.cleared) {
      submitted = true;
      break;
    }
    if (tick === 2) {
      const retryClicked = await page.evaluate((sels) => {
        for (const sel of sels) {
          for (const el of document.querySelectorAll(sel)) {
            const st = window.getComputedStyle(el);
            const r = el.getBoundingClientRect();
            if (!st || st.display === "none" || st.visibility === "hidden" || r.width === 0 || r.height === 0) continue;
            if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;
            el.click();
            return true;
          }
        }
        return false;
      }, cfg.sendSelectors);
      if (!retryClicked) {
        await page.keyboard.press("Control+Enter").catch(() => {});
      }
    } else if (tick === 5) {
      await page.keyboard.press("Enter").catch(() => {});
    }
  }
  return { issue: null, prevCount: prev.count, prevText: prev.text, submitted };
}

async function waitResponseStable(page, task, prevCount, prevText, timeoutMs, cfg) {
  const deadline = Date.now() + timeoutMs;
  let lastText = "";
  let stable = 0;
  while (Date.now() < deadline) {
    const issue = await detectIssue(page, task, cfg);
    if (issue) return { issue, reply: "" };
    const cur = await extractLastResponse(page, cfg);
    const changed = Boolean(cur.text) && (cur.count > prevCount || cur.text !== prevText);
    if (changed) {
      if (cur.text === lastText && !cur.generating) {
        stable += 1;
        if (stable >= 3) return { issue: null, reply: cur.text };
      } else {
        lastText = cur.text;
        stable = 0;
      }
    }
    await _sleep(1000);
  }
  const curId = extractChatId(await page.url());
  if (curId && !lastText) {
    try {
      await page.reload();
      await _sleep(2000);
      const after = await extractLastResponse(page, cfg);
      if (after.text && (after.count > prevCount || after.text !== prevText)) {
        return { issue: null, reply: after.text };
      }
    } catch (_e) {}
  }
  if (lastText) {
    return { issue: null, reply: `${lastText}\n\n[timeout after ${Math.round(timeoutMs / 1000)}s]` };
  }
  throw new Error(`等待 Gemini 网页回复超时 (${Math.round(timeoutMs / 1000)}s)`);
}

async function readSidebarChats(page, limit, sidebarSels) {
  await ensureSidebarOpen(page, sidebarSels);
  const raw = await page.evaluate((lim) => {
    return Array.from(document.querySelectorAll('a[href*="/app/"]')).slice(0, lim).map((a) => ({
      title: String(a.innerText || "").trim().replace(/\s+/g, " "),
      href: a.getAttribute("href") || "",
    }));
  }, limit);
  const base = appBaseUrl(await page.url(), "https://gemini.google.com/app");
  const out = [];
  const seen = new Set();
  for (const item of raw || []) {
    const cid = extractChatId(item.href);
    const title = String(item.title || "").trim();
    if (!cid || !title || seen.has(cid)) continue;
    seen.add(cid);
    out.push({ chatId: cid, title, url: `${base}/${cid}` });
  }
  return out;
}

async function openChatMenu(page, chatId, sidebarSels) {
  await ensureSidebarOpen(page, sidebarSels);
  const res = await page.evaluate((cid) => {
    const conv = document.querySelector(`a[href*="/app/${cid}"]`);
    if (!conv) return null;
    const baseTitle = String(conv.innerText || "").trim();
    const item = conv.closest("gem-nav-list-item, [data-test-id='conversation']") || conv.parentElement;
    if (!item) return null;
    const btns = Array.from(item.querySelectorAll('button[aria-label*="More options"], button'));
    const more = btns.length ? btns[btns.length - 1] : null;
    if (!more) return null;
    more.click();
    return { baseTitle };
  }, chatId);
  if (res) await _sleep(400);
  return res;
}

async function renameChat(page, chatId, newTitle, cfg) {
  const opened = await openChatMenu(page, chatId, cfg.sidebarSelectors);
  if (!opened) return "";
  if (opened.baseTitle === newTitle) {
    await page.keyboard.press("Escape").catch(() => {});
    return newTitle;
  }
  const clickedRename = await page.evaluate((sels) => {
    for (const sel of sels) {
      const m = sel.match(/^(.+):has-text\("([^"]+)"\)$/);
      const nodes = m ? Array.from(document.querySelectorAll(m[1])).filter((n) => (n.innerText || "").includes(m[2])) : Array.from(document.querySelectorAll(sel));
      for (const el of nodes) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) { el.click(); return true; }
      }
    }
    return false;
  }, cfg.renameMenuSelectors);
  if (!clickedRename) {
    await page.keyboard.press("Escape").catch(() => {});
    return "";
  }
  await _sleep(400);
  const marked = await page.evaluate(() => {
    for (const old of document.querySelectorAll("[data-gwb-ego-rename]")) old.removeAttribute("data-gwb-ego-rename");
    const sels = [
      'input[aria-label*="Rename"]', 'input[aria-label*="重命名"]',
      '.cdk-overlay-pane input[type="text"]', '[role="dialog"] input',
      'mat-dialog-container input', 'input[type="text"]',
    ];
    for (const sel of sels) {
      for (const el of document.querySelectorAll(sel)) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          el.setAttribute("data-gwb-ego-rename", "1");
          return true;
        }
      }
    }
    return false;
  });
  if (!marked) {
    await page.keyboard.press("Escape").catch(() => {});
    return "";
  }
  await page.fill('css=[data-gwb-ego-rename="1"]', newTitle);
  await _sleep(200);
  const saved = await page.evaluate((sels) => {
    const all = [
      '.cdk-overlay-pane button:has-text("Rename")',
      '.cdk-overlay-pane button:has-text("Save")',
      '.cdk-overlay-pane button:has-text("重命名")',
      '.cdk-overlay-pane button:has-text("保存")',
      ...sels,
    ];
    for (const sel of all) {
      const m = sel.match(/^(.+):has-text\("([^"]+)"\)$/);
      const nodes = m ? Array.from(document.querySelectorAll(m[1])).filter((n) => (n.innerText || "").includes(m[2])) : Array.from(document.querySelectorAll(sel));
      for (const el of nodes) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) { el.click(); return true; }
      }
    }
    return false;
  }, cfg.confirmRenameSelectors);
  if (!saved) await page.keyboard.press("Enter");
  await _sleep(600);
  return newTitle;
}

async function deleteChat(page, chatId, cfg) {
  const opened = await openChatMenu(page, chatId, cfg.sidebarSelectors);
  if (!opened) return false;
  const clickedDel = await page.evaluate((sels) => {
    for (const sel of sels) {
      const m = sel.match(/^(.+):has-text\("([^"]+)"\)$/);
      const nodes = m ? Array.from(document.querySelectorAll(m[1])).filter((n) => (n.innerText || "").includes(m[2])) : Array.from(document.querySelectorAll(sel));
      for (const el of nodes) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) { el.click(); return true; }
      }
    }
    return false;
  }, cfg.deleteMenuSelectors);
  if (!clickedDel) {
    await page.keyboard.press("Escape").catch(() => {});
    return false;
  }
  await _sleep(400);
  const confirmed = await page.evaluate((sels) => {
    for (const sel of sels) {
      const m = sel.match(/^(.+):has-text\("([^"]+)"\)$/);
      const nodes = m ? Array.from(document.querySelectorAll(m[1])).filter((n) => (n.innerText || "").includes(m[2])) : Array.from(document.querySelectorAll(sel));
      for (const el of nodes) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) { el.click(); return true; }
      }
    }
    return false;
  }, cfg.confirmDeleteSelectors);
  if (!confirmed) {
    await page.keyboard.press("Escape").catch(() => {});
    return false;
  }
  const deadline = Date.now() + 3000;
  while (Date.now() < deadline) {
    const stillThere = await page.evaluate((cid) => Boolean(document.querySelector(`a[href*="/app/${cid}"]`)), chatId);
    if (!stillThere) return true;
    await _sleep(250);
  }
  return !(await page.evaluate((cid) => Boolean(document.querySelector(`a[href*="/app/${cid}"]`)), chatId));
}

async function closeExtraAgentTabs(task, keepTargetId) {
  const tabs = await task.tabs();
  let closed = 0;
  for (const t of tabs) {
    if (t.openedBy === "unknown") continue; // never close (user) tabs
    if (keepTargetId && t.targetId === keepTargetId) continue;
    const low = String(t.url || "").toLowerCase();
    if (!(low.includes("gemini.google.com") || isReusableBlank(low))) continue;
    try {
      await t.page.close();
      closed += 1;
    } catch (_e) {}
  }
  return closed;
}

async function waitChatId(page, timeoutMs = 3500) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const cid = extractChatId(await page.url());
    if (cid) return cid;
    await _sleep(300);
  }
  return extractChatId(await page.url());
}
"""


def _shared_cfg() -> dict[str, Any]:
    from gwb.tools import gemini_web_tools as gwt

    return {
        "inputSelectors": list(gwt._INPUT_SELECTORS),
        "sendSelectors": list(gwt._SEND_SELECTORS),
        "stopSelectors": list(gwt._STOP_SELECTORS),
        "taskReplySubselectors": list(gwt._TASK_REPLY_SUBSELECTORS),
        "responseSelectors": list(gwt._RESPONSE_SELECTORS),
        "sidebarSelectors": list(gwt._SIDEBAR_OPEN_SELECTORS),
        "renameMenuSelectors": list(gwt._RENAME_MENU_SELECTORS),
        "deleteMenuSelectors": list(gwt._DELETE_MENU_SELECTORS),
        "confirmDeleteSelectors": list(gwt._CONFIRM_DELETE_SELECTORS),
        "confirmRenameSelectors": list(gwt._CONFIRM_RENAME_SELECTORS),
        "captchaMarkers": list(browser_tools._CAPTCHA_MARKERS),
        "loginMarkers": list(gwt._LOGIN_EXPIRED_MARKERS),
        "securityMarkers": list(gwt._SECURITY_CHALLENGE_MARKERS),
        "riskMarkers": list(gwt._RISK_MARKERS),
        "connectorName": gwt.MCP_CONNECTOR_NAME,
        "geminiUrl": gwt.GEMINI_APP_URL,
        "mainPrefix": MAIN_CHAT_PREFIX,
    }


def _raise_for_issue(issue: str | None) -> None:
    from gwb.tools import gemini_web_tools as gwt

    if not issue:
        return
    if issue.startswith(("captcha:", "risk:")):
        gwt._RISK_COOLDOWN_UNTIL = time.monotonic() + gwt._RISK_COOLDOWN_S
        raise gwt._AccountRiskError(
            f"已停止并调用 task.handOff()（触发风控/验证码：{issue}）。"
            f"请用户在 ego lite 窗口中手动完成验证；系统已暂停自动重发 {int(gwt._RISK_COOLDOWN_S)}s。"
        )
    if issue == "not_logged_in":
        raise gwt._AccountRiskError(
            "已停止并调用 task.handOff()（未登录或登录已过期）。"
            "请用户直接在 ego lite 窗口中手动登录 Google 账号后再重试。"
        )
    raise gwt._AccountRiskError(f"Gemini 页面状态异常：{issue}")


def _resolve_abs_posix_files(files: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in files or []:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise ToolError(f"missing file: {raw}")
        out.append(p.as_posix())
    return out


async def ego_inspect(space_name: str) -> list[dict]:
    shots_dir = config_dir() / "ego-scripts"
    shots_dir.mkdir(parents=True, exist_ok=True)
    shot_path = shots_dir / f"gem_inspect_{uuid.uuid4().hex[:12]}.png"

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const task = await openSpace(PAYLOAD.spaceName);
let tabs = await task.tabs();
const picked = pickPage(tabs, task, {});
const page = picked.page;
if (!String(await page.url() || "").toLowerCase().includes("gemini.google.com")) {
  await page.goto(PAYLOAD.cfg.geminiUrl);
  await _sleep(1500);
  tabs = await task.tabs();
}
const issue = await detectIssue(page, task, PAYLOAD.cfg);
const editorSel = await locateEditor(page, PAYLOAD.cfg.inputSelectors, 800);
const sendFound = await page.evaluate((sels) => {
  for (const sel of sels) {
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute("aria-disabled") !== "true") {
        return true;
      }
    }
  }
  return false;
}, PAYLOAD.cfg.sendSelectors);
const curUrl = await page.url();
let shotSaved = false;
try {
  await page.screenshot({ path: PAYLOAD.shotPath });
  shotSaved = true;
} catch (_e) {}
_emit({
  ok: true,
  spaceName: PAYLOAD.spaceName,
  url: curUrl,
  issue,
  inputFound: Boolean(editorSel),
  sendFound: Boolean(sendFound),
  tabs: tabs.map((t, idx) => ({
    index: idx,
    title: t.title || "(untitled)",
    url: t.url || "",
    openedBy: t.openedBy || "",
    active: picked.tab ? t.targetId === picked.tab.targetId : idx === 0,
  })),
  shotSaved,
});
"""
    async with browser_tools.ego_lock_for(space_name):
        try:
            res = await browser_tools._run_ego_script(
                js_body,
                {
                    "spaceName": space_name,
                    "cfg": _shared_cfg(),
                    "shotPath": shot_path.resolve().as_posix(),
                },
                timeout_s=90,
            )
            tab_lines = []
            for t in res.get("tabs") or []:
                mark = " *" if t.get("active") else ""
                user_tag = " (user)" if t.get("openedBy") == "unknown" else ""
                tab_lines.append(f"[{t['index']}]{mark} {t['title']}{user_tag} — {t['url']}")
            summary = [
                f"Backend: ego-browser | SpaceName: {res.get('spaceName')}",
                f"Target URL: {res.get('url')}",
                f"Login/Risk check: {res.get('issue') or 'OK'}",
                f"Input box found: {res.get('inputFound')}",
                f"Send button found: {res.get('sendFound')}",
                "",
                f"All tabs ({len(tab_lines)}):",
                *tab_lines,
            ]
            blocks: list[dict] = [text("\n".join(summary))]
            if res.get("shotSaved") and shot_path.is_file():
                b64 = await asyncio.to_thread(browser_tools._encode_png_to_jpeg_b64, shot_path)
                blocks.append({"type": "image", "data": b64, "mimeType": "image/jpeg"})
            return blocks
        finally:
            shot_path.unlink(missing_ok=True)


async def ego_list_sessions(args: dict, space_name: str) -> list[dict]:
    parent_filter = str(args.get("ParentSession") or "").strip()
    registered = _load_sessions()
    if parent_filter:
        registered = [r for r in registered if r.get("parentSession") == parent_filter]

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const spaces = await listTaskSpaces();
const found = spaces.find((s) => s.name === PAYLOAD.spaceName);
let openTabs = [];
let sidebarChats = [];
if (found && found.ownership === "agent") {
  const task = await useTaskSpace(PAYLOAD.spaceName);
  const tabs = await task.tabs();
  openTabs = tabs.map((t, idx) => ({
    tabIndex: idx,
    url: t.url || "",
    title: t.title || "",
    chatId: extractChatId(t.url),
    openedBy: t.openedBy || "",
  }));
  const gtab = tabs.find((t) => String(t.url || "").toLowerCase().includes("gemini.google.com"));
  if (gtab) {
    sidebarChats = await readSidebarChats(gtab.page, 25, PAYLOAD.cfg.sidebarSelectors);
  }
}
_emit({
  ok: true,
  egoSpaces: spaces,
  spaceExists: Boolean(found),
  spaceOwnership: found ? found.ownership : null,
  openTabs,
  sidebarChats,
});
"""
    ego_spaces: list[dict[str, Any]] = []
    open_tabs: list[dict[str, Any]] = []
    sidebar_chats: list[dict[str, str]] = []
    space_exists = False
    try:
        async with browser_tools.ego_lock_for(space_name):
            res = await browser_tools._run_ego_script(
                js_body,
                {"spaceName": space_name, "cfg": _shared_cfg()},
                timeout_s=60,
            )
            ego_spaces = list(res.get("egoSpaces") or [])
            open_tabs = list(res.get("openTabs") or [])
            sidebar_chats = list(res.get("sidebarChats") or [])
            space_exists = bool(res.get("spaceExists"))
    except Exception as exc:
        logging.getLogger(__name__).warning("ego_list_sessions failed for %s: %s", space_name, exc)

    return [
        text(
            json.dumps(
                {
                    "backend": "ego-browser",
                    "spaceName": space_name,
                    "spaceExists": space_exists,
                    "egoSpaces": ego_spaces,
                    "openTabs": open_tabs,
                    "registeredChildren": registered[-30:],
                    "sidebarChats": sidebar_chats,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    ]


async def ego_send_and_collect_on_chat(
    prompt: str,
    *,
    chat_id: str | None = None,
    parent_session: str = "GWB",
    role: str = "Agent",
    files: list[str] | None = None,
    timeout_s: int = 180,
    auto_rename: bool = True,
    delete_after: bool = False,
    enable_mcp: bool = True,
    require_mcp_chip: bool = False,
    task_mode: bool | None = None,
    mark_as_main: bool = False,
    close_extra_tabs: bool = False,
    space_name: str = browser_tools.EGO_DEFAULT_SPACE,
) -> dict[str, Any]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("prompt is required")
    abs_files = _resolve_abs_posix_files(files)
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE
    base_url = resolve_chat_app_base_url(chat_id, None, _shared_cfg()["geminiUrl"])
    desired_child_title = _format_child_title(role, parent_session, role)

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const task = await openSpace(PAYLOAD.spaceName);
const tabs = await task.tabs();
const picked = pickPage(tabs, task, { chatId: PAYLOAD.chatId });
const page = picked.page;
if (PAYLOAD.closeExtraTabs && picked.tab) {
  await closeExtraAgentTabs(task, picked.tab.targetId);
}
await switchChat(page, PAYLOAD.chatId, PAYLOAD.baseUrl, null, PAYLOAD.cfg);
if (PAYLOAD.chatId) {
  const idle = await waitIdle(page, PAYLOAD.cfg.stopSelectors, 45000);
  if (!idle) throw new Error("Target Gemini chat is still generating after waiting 45s");
}
const sent = await sendPromptOnPage(page, task, {
  prompt: PAYLOAD.prompt,
  files: PAYLOAD.files,
  enableMcp: PAYLOAD.enableMcp,
  requireMcpChip: PAYLOAD.requireMcpChip,
  taskMode: PAYLOAD.taskMode,
}, PAYLOAD.cfg);
if (sent.issue) {
  _emit({ ok: true, issue: sent.issue });
} else {
  if (!sent.submitted) throw new Error("Prompt was not submitted in Gemini input box");
  const waited = await waitResponseStable(page, task, sent.prevCount, sent.prevText, PAYLOAD.timeoutMs, PAYLOAD.cfg);
  if (waited.issue) {
    _emit({ ok: true, issue: waited.issue });
  } else {
    const finalCid = (await waitChatId(page, 3500)) || PAYLOAD.chatId || "";
    let finalTitle = "";
    let deleted = false;
    if (finalCid) {
      if (PAYLOAD.deleteAfter) {
        deleted = await deleteChat(page, finalCid, PAYLOAD.cfg);
      } else if (PAYLOAD.markAsMain) {
        finalTitle = await renameChat(page, finalCid, PAYLOAD.mainTitle, PAYLOAD.cfg);
      } else if (PAYLOAD.autoRename && !PAYLOAD.chatId) {
        finalTitle = await renameChat(page, finalCid, PAYLOAD.childTitle, PAYLOAD.cfg);
      }
    }
    _emit({
      ok: true,
      issue: null,
      chatId: finalCid,
      url: await page.url(),
      title: finalTitle,
      reply: waited.reply,
      deleted,
    });
  }
}
"""
    async with browser_tools.ego_lock_for(clean_space):
        res = await browser_tools._run_ego_script(
            js_body,
            {
                "spaceName": clean_space,
                "chatId": chat_id or "",
                "baseUrl": base_url,
                "prompt": prompt.strip(),
                "files": abs_files,
                "timeoutMs": max(20, int(timeout_s)) * 1000,
                "enableMcp": bool(enable_mcp),
                "requireMcpChip": bool(require_mcp_chip),
                "taskMode": task_mode,
                "autoRename": bool(auto_rename),
                "deleteAfter": bool(delete_after),
                "markAsMain": bool(mark_as_main),
                "mainTitle": _format_main_title(role if not chat_id else ""),
                "childTitle": desired_child_title,
                "closeExtraTabs": bool(close_extra_tabs),
                "cfg": _shared_cfg(),
            },
            timeout_s=max(90, int(timeout_s) + 60),
        )
    _raise_for_issue(res.get("issue"))
    final_cid = str(res.get("chatId") or chat_id or "")
    final_title = str(res.get("title") or "")
    deleted = bool(res.get("deleted"))
    if final_cid:
        if deleted:
            _remove_sessions({final_cid})
        elif not chat_id and not mark_as_main:
            _upsert_session(
                final_cid,
                parent_session=parent_session,
                role=role,
                title=final_title or role,
                url=str(res.get("url") or ""),
                cdp_url="",
                space_name=clean_space,
            )
    return {
        "chatId": final_cid,
        "url": str(res.get("url") or ""),
        "title": final_title,
        "reply": str(res.get("reply") or ""),
        "deleted": deleted,
        "backend": "ego-browser",
        "spaceName": clean_space,
        "stageTimingsMs": {},
    }


async def ego_enqueue_and_flush_main_chat(
    chat_id: str,
    sender: str,
    body: str,
    *,
    space_name: str = browser_tools.EGO_DEFAULT_SPACE,
    mark_as_main: bool = True,
    enable_mcp: bool = True,
    require_mcp_chip: bool | None = None,
    close_extra_tabs: bool = False,
    wait_reply: bool = True,
    timeout_s: int = 180,
) -> dict[str, Any]:
    if not chat_id or not body.strip():
        raise ToolError("chat_id and non-empty body are required")
    must_chip = bool(enable_mcp) if require_mcp_chip is None else (bool(enable_mcp) and bool(require_mcp_chip))
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE
    base_url = resolve_chat_app_base_url(chat_id, None, _shared_cfg()["geminiUrl"])

    async with browser_tools.ego_lock_for(clean_space):
        queued = enqueue_main_chat_message(chat_id, sender, body)
        items = peek_mailbox_messages(chat_id)
        if not items:
            return {
                "chatId": chat_id,
                "url": f"{base_url}/{chat_id}",
                "coalescedCount": 0,
                "skippedAlreadyFlushed": True,
                "reply": "",
                "backend": "ego-browser",
                "spaceName": clean_space,
            }
        sent_ids = {str(it["id"]) for it in items if it.get("id")}
        merged = coalesce_mailbox_messages(items)

        js_body = _EGO_GEMINI_COMMON_JS + r"""
const task = await openSpace(PAYLOAD.spaceName);
const tabs = await task.tabs();
const picked = pickPage(tabs, task, { chatId: PAYLOAD.chatId });
const page = picked.page;
if (PAYLOAD.closeExtraTabs && picked.tab) {
  await closeExtraAgentTabs(task, picked.tab.targetId);
}
await switchChat(page, PAYLOAD.chatId, PAYLOAD.baseUrl, null, PAYLOAD.cfg);
const idle = await waitIdle(page, PAYLOAD.cfg.stopSelectors, 45000);
if (!idle) throw new Error("Target Gemini chat is still generating after waiting 45s");
const sent = await sendPromptOnPage(page, task, {
  prompt: PAYLOAD.prompt,
  files: [],
  enableMcp: PAYLOAD.enableMcp,
  requireMcpChip: PAYLOAD.requireMcpChip,
  taskMode: null,
}, PAYLOAD.cfg);
if (sent.issue) {
  _emit({ ok: true, issue: sent.issue });
} else if (!PAYLOAD.waitReply) {
  if (!sent.submitted) throw new Error("Prompt was not submitted in Gemini input box");
  _emit({ ok: true, issue: null, sentOnly: true, url: await page.url(), reply: "" });
} else {
  const waited = await waitResponseStable(page, task, sent.prevCount, sent.prevText, PAYLOAD.timeoutMs, PAYLOAD.cfg);
  if (waited.issue) {
    _emit({ ok: true, issue: waited.issue });
  } else {
    _emit({ ok: true, issue: null, sentOnly: false, url: await page.url(), reply: waited.reply });
  }
}
"""
        try:
            res = await browser_tools._run_ego_script(
                js_body,
                {
                    "spaceName": clean_space,
                    "chatId": chat_id,
                    "baseUrl": base_url,
                    "prompt": merged,
                    "enableMcp": bool(enable_mcp),
                    "requireMcpChip": must_chip,
                    "waitReply": bool(wait_reply),
                    "closeExtraTabs": bool(close_extra_tabs),
                    "timeoutMs": max(20, int(timeout_s)) * 1000,
                    "cfg": _shared_cfg(),
                },
                timeout_s=max(90, int(timeout_s) + 60) if wait_reply else 90,
            )
            _raise_for_issue(res.get("issue"))
            ack_mailbox_messages(chat_id, sent_ids)
            return {
                "chatId": chat_id,
                "url": str(res.get("url") or f"{base_url}/{chat_id}"),
                "coalescedCount": len(items),
                "skippedAlreadyFlushed": False,
                "sentOnly": bool(res.get("sentOnly")),
                "reply": str(res.get("reply") or ""),
                "backend": "ego-browser",
                "spaceName": clean_space,
                "stageTimingsMs": {},
            }
        except Exception:
            if sender == "AutoContinue":
                ack_mailbox_messages(chat_id, {str(queued["id"])})
            raise


async def ego_run_parallel(args: dict, space_name: str) -> list[dict]:
    from gwb.tools import gemini_web_tools as gwt

    tasks = gwt._validate_tasks(args.get("Tasks"))
    timeout_s = opt_int(args, "TimeoutSec", 180) or 180
    if not 20 <= timeout_s <= 600:
        raise ToolError("TimeoutSec must be between 20 and 600")
    close_after = opt_bool(args, "CloseAfter", True)
    cleanup_extra_tabs = opt_bool(args, "CleanupExtraTabs", False)
    auto_rename = opt_bool(args, "AutoRename", True)
    delete_after = opt_bool(args, "DeleteAfter", False)
    default_use_mcp = opt_bool(args, "EnableMcp", True)
    default_task_mode = opt_bool(args, "TaskMode", False) if args.get("TaskMode") is not None else None
    parent_session = str(args.get("ParentSession") or "GWB").strip() or "GWB"
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE

    if len(tasks) == 1:
        task0 = tasks[0]
        use_mcp = default_use_mcp if task0.get("UseMcp") is None else bool(task0["UseMcp"])
        use_tm = default_task_mode if task0.get("TaskMode") is None else bool(task0["TaskMode"])
        res = await gwt.send_and_collect_on_chat(
            task0["Prompt"],
            chat_id=None,
            parent_session=parent_session,
            role=task0["Role"],
            files=task0["Files"],
            timeout_s=timeout_s,
            auto_rename=auto_rename,
            delete_after=delete_after,
            enable_mcp=use_mcp,
            task_mode=use_tm,
            close_extra_tabs=cleanup_extra_tabs,
            cdp_url="",
            space_name=clean_space,
        )
        final_title = "[deleted]" if res.get("deleted") else str(res.get("title") or "")
        meta = (
            f"ChatId: {res.get('chatId') or 'unknown'} | Parent: {parent_session}"
            + (f" | Title: {final_title}" if final_title else "")
            + f" | Space: {clean_space} | Tab #0 | {res.get('url') or gwt.GEMINI_APP_URL}"
        )
        return [text(f"### [{task0['Role']}] ({meta})\n{res.get('reply') or ''}")]

    payload_tasks = []
    for t in tasks:
        payload_tasks.append(
            {
                "role": t["Role"],
                "prompt": t["Prompt"],
                "files": _resolve_abs_posix_files(t.get("Files")),
                "enableMcp": default_use_mcp if t.get("UseMcp") is None else bool(t["UseMcp"]),
                "taskMode": default_task_mode if t.get("TaskMode") is None else bool(t["TaskMode"]),
                "childTitle": _format_child_title(t["Role"], parent_session, t["Role"]),
            }
        )

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const task = await openSpace(PAYLOAD.spaceName);
const initTabs = await task.tabs();
const basePicked = pickPage(initTabs, task, {});
if (PAYLOAD.cleanupExtraTabs && basePicked.tab) {
  await closeExtraAgentTabs(task, basePicked.tab.targetId);
}
const createdPages = [];
const pending = [];
try {
  for (let i = 0; i < PAYLOAD.tasks.length; i++) {
    const tk = PAYLOAD.tasks[i];
    if (i > 0) await _sleep(1800);
    const pg = await task.newPage();
    createdPages.push(pg);
    await pg.goto(PAYLOAD.cfg.geminiUrl);
    await _sleep(1500);
    const sent = await sendPromptOnPage(pg, task, {
      prompt: tk.prompt,
      files: tk.files,
      enableMcp: tk.enableMcp,
      requireMcpChip: false,
      taskMode: tk.taskMode,
    }, PAYLOAD.cfg);
    pending.push({ tk, pg, sent, tabIndex: i });
  }
  const results = await Promise.all(pending.map(async (item) => {
    if (item.sent.issue) {
      return { role: item.tk.role, issue: item.sent.issue, reply: `[ERROR: ${item.sent.issue}]`, chatId: "", url: await item.pg.url(), title: "", deleted: false, tabIndex: item.tabIndex };
    }
    try {
      if (!item.sent.submitted) {
        return { role: item.tk.role, issue: null, reply: "[ERROR: Prompt was not submitted in Gemini input box]", chatId: "", url: await item.pg.url(), title: "", deleted: false, tabIndex: item.tabIndex };
      }
      const waited = await waitResponseStable(item.pg, task, item.sent.prevCount, item.sent.prevText, PAYLOAD.timeoutMs, PAYLOAD.cfg);
      if (waited.issue) {
        return { role: item.tk.role, issue: waited.issue, reply: `[ERROR: ${waited.issue}]`, chatId: "", url: await item.pg.url(), title: "", deleted: false, tabIndex: item.tabIndex };
      }
      const cid = await waitChatId(item.pg, 3500);
      let title = "";
      let deleted = false;
      if (cid) {
        if (PAYLOAD.deleteAfter) {
          deleted = await deleteChat(item.pg, cid, PAYLOAD.cfg);
        } else if (PAYLOAD.autoRename) {
          title = await renameChat(item.pg, cid, item.tk.childTitle, PAYLOAD.cfg);
        }
      }
      return { role: item.tk.role, issue: null, reply: waited.reply, chatId: cid, url: await item.pg.url(), title, deleted, tabIndex: item.tabIndex };
    } catch (err) {
      return { role: item.tk.role, issue: null, reply: `[ERROR: ${err && err.message ? err.message : err}]`, chatId: "", url: await item.pg.url(), title: "", deleted: false, tabIndex: item.tabIndex };
    }
  }));
  _emit({ ok: true, results });
} finally {
  if (PAYLOAD.closeAfter) {
    for (const pg of createdPages) {
      try { await pg.close(); } catch (_e) {}
    }
  }
}
"""
    async with browser_tools.ego_lock_for(clean_space):
        res = await browser_tools._run_ego_script(
            js_body,
            {
                "spaceName": clean_space,
                "tasks": payload_tasks,
                "timeoutMs": timeout_s * 1000,
                "closeAfter": bool(close_after),
                "cleanupExtraTabs": bool(cleanup_extra_tabs),
                "autoRename": bool(auto_rename),
                "deleteAfter": bool(delete_after),
                "cfg": _shared_cfg(),
            },
            timeout_s=max(120, timeout_s + 90),
        )
    sections: list[str] = []
    for item in res.get("results") or []:
        cid = str(item.get("chatId") or "").strip()
        deleted = bool(item.get("deleted"))
        final_title = "[deleted]" if deleted else str(item.get("title") or "")
        if cid:
            if deleted:
                _remove_sessions({cid})
            else:
                _upsert_session(
                    cid,
                    parent_session=parent_session,
                    role=str(item.get("role") or "Agent"),
                    title=final_title or str(item.get("role") or "Agent"),
                    url=str(item.get("url") or ""),
                    cdp_url="",
                    space_name=clean_space,
                )
        meta = (
            f"ChatId: {cid or 'unknown'} | Parent: {parent_session}"
            + (f" | Title: {final_title}" if final_title else "")
            + f" | Space: {clean_space} | Tab #{item.get('tabIndex', -1)} | {item.get('url') or gwt.GEMINI_APP_URL}"
        )
        sections.append(f"### [{item.get('role')}] ({meta})\n{item.get('reply') or ''}")
    return [text("\n\n".join(sections))]


async def ego_followup(args: dict, space_name: str) -> list[dict]:
    chat_id = str(args.get("ChatId") or "").strip() or None
    target_url = str(args.get("Url") or "").strip() or None
    tab_index = opt_int(args, "TabIndex", None)
    if not chat_id and not target_url and tab_index is None:
        raise ToolError("ChatId, Url, or TabIndex is required for Action=followup")
    prompt = args.get("Prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("Prompt is required for Action=followup")
    timeout_s = opt_int(args, "TimeoutSec", 180) or 180
    if not 20 <= timeout_s <= 600:
        raise ToolError("TimeoutSec must be between 20 and 600")
    cleanup_extra_tabs = opt_bool(args, "CleanupExtraTabs", False)
    enable_mcp = opt_bool(args, "EnableMcp", True)
    task_mode = opt_bool(args, "TaskMode", False) if args.get("TaskMode") is not None else None
    abs_files = _resolve_abs_posix_files(args.get("Files"))
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE
    base_url = resolve_chat_app_base_url(chat_id, None, _shared_cfg()["geminiUrl"])

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const task = await openSpace(PAYLOAD.spaceName);
const tabs = await task.tabs();
const picked = pickPage(tabs, task, { chatId: PAYLOAD.chatId, tabIndex: PAYLOAD.tabIndex });
const page = picked.page;
if (PAYLOAD.cleanupExtraTabs && picked.tab) {
  await closeExtraAgentTabs(task, picked.tab.targetId);
}
if (PAYLOAD.chatId || PAYLOAD.targetUrl) {
  await switchChat(page, PAYLOAD.chatId, PAYLOAD.baseUrl, PAYLOAD.targetUrl, PAYLOAD.cfg);
}
const idle = await waitIdle(page, PAYLOAD.cfg.stopSelectors, 45000);
if (!idle) throw new Error("Target Gemini chat is still generating after waiting 45s");
const sent = await sendPromptOnPage(page, task, {
  prompt: PAYLOAD.prompt,
  files: PAYLOAD.files,
  enableMcp: PAYLOAD.enableMcp,
  requireMcpChip: false,
  taskMode: PAYLOAD.taskMode,
}, PAYLOAD.cfg);
if (sent.issue) {
  _emit({ ok: true, issue: sent.issue });
} else {
  if (!sent.submitted) throw new Error("Prompt was not submitted in Gemini input box");
  const waited = await waitResponseStable(page, task, sent.prevCount, sent.prevText, PAYLOAD.timeoutMs, PAYLOAD.cfg);
  if (waited.issue) {
    _emit({ ok: true, issue: waited.issue });
  } else {
    const finalUrl = await page.url();
    _emit({ ok: true, issue: null, chatId: extractChatId(finalUrl) || PAYLOAD.chatId || "unknown", url: finalUrl, reply: waited.reply });
  }
}
"""
    async with browser_tools.ego_lock_for(clean_space):
        res = await browser_tools._run_ego_script(
            js_body,
            {
                "spaceName": clean_space,
                "chatId": chat_id or "",
                "targetUrl": target_url or "",
                "tabIndex": tab_index,
                "baseUrl": base_url,
                "cleanupExtraTabs": bool(cleanup_extra_tabs),
                "prompt": prompt.strip(),
                "files": abs_files,
                "enableMcp": bool(enable_mcp),
                "taskMode": task_mode,
                "timeoutMs": timeout_s * 1000,
                "cfg": _shared_cfg(),
            },
            timeout_s=max(90, timeout_s + 60),
        )
    _raise_for_issue(res.get("issue"))
    cur_cid = str(res.get("chatId") or chat_id or "unknown")
    return [text(f"### [ChatId: {cur_cid} | Space: {clean_space} | {res.get('url')}]\n{res.get('reply') or ''}")]


async def ego_switch(args: dict, space_name: str) -> list[dict]:
    chat_id = str(args.get("ChatId") or "").strip() or None
    target_url = str(args.get("Url") or "").strip() or None
    new_chat = opt_bool(args, "NewChat", False)
    close_extra = opt_bool(args, "CloseExtraTabs", False)
    if not new_chat and not chat_id and not target_url:
        raise ToolError("Action=switch requires ChatId, Url, or NewChat=true")
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE
    base_url = resolve_chat_app_base_url(chat_id, None, _shared_cfg()["geminiUrl"])

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const task = await openSpace(PAYLOAD.spaceName);
const tabs = await task.tabs();
const picked = pickPage(tabs, task, { chatId: PAYLOAD.chatId });
const page = picked.page;
const closed = (PAYLOAD.closeExtra && picked.tab) ? await closeExtraAgentTabs(task, picked.tab.targetId) : 0;
await switchChat(page, PAYLOAD.newChat ? "" : PAYLOAD.chatId, PAYLOAD.baseUrl, PAYLOAD.targetUrl, PAYLOAD.cfg);
const issue = await detectIssue(page, task, PAYLOAD.cfg);
const finalUrl = await page.url();
_emit({
  ok: true,
  issue,
  url: finalUrl,
  chatId: extractChatId(finalUrl),
  closedExtraTabs: closed,
  spaceName: PAYLOAD.spaceName,
});
"""
    async with browser_tools.ego_lock_for(clean_space):
        res = await browser_tools._run_ego_script(
            js_body,
            {
                "spaceName": clean_space,
                "chatId": chat_id or "",
                "targetUrl": target_url or "",
                "newChat": bool(new_chat),
                "closeExtra": bool(close_extra),
                "baseUrl": base_url,
                "cfg": _shared_cfg(),
            },
            timeout_s=60,
        )
    _raise_for_issue(res.get("issue"))
    return [
        text(
            json.dumps(
                {
                    "ok": True,
                    "backend": "ego-browser",
                    "spaceName": clean_space,
                    "url": res.get("url") or "",
                    "chatId": res.get("chatId") or "",
                    "closedExtraTabs": int(res.get("closedExtraTabs") or 0),
                },
                ensure_ascii=False,
            )
        )
    ]


async def ego_cleanup(args: dict, space_name: str) -> list[dict]:
    close_extra = opt_bool(args, "CloseExtraTabs", True)
    delete_chats = opt_bool(args, "DeleteChats", False)
    only_registered = opt_bool(args, "OnlyRegistered", False)
    match_suffix = str(args.get("MatchSuffix") or "").strip()
    parent_filter = str(args.get("ParentSession") or "").strip()
    finish_space = opt_bool(args, "FinishSpace", False)
    raw_chat_ids = args.get("ChatIds")
    explicit_ids: list[str] = []
    if raw_chat_ids is not None:
        if not isinstance(raw_chat_ids, list) or not all(isinstance(x, str) for x in raw_chat_ids):
            raise ToolError("ChatIds must be an array of chat ID strings")
        explicit_ids = [x.strip() for x in raw_chat_ids if x.strip()]
    if delete_chats and not explicit_ids and not match_suffix and not only_registered:
        raise ToolError(
            "DeleteChats=true requires ChatIds, MatchSuffix, or OnlyRegistered=true to prevent deleting normal chats"
        )
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE
    targets: list[str] = list(explicit_ids)
    if delete_chats and only_registered:
        for rec in _load_sessions():
            if parent_filter and rec.get("parentSession") != parent_filter:
                continue
            cid = str(rec.get("chatId") or "").strip()
            if cid and cid not in targets:
                targets.append(cid)

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const spaces = await listTaskSpaces();
const found = spaces.find((s) => s.name === PAYLOAD.spaceName);
if (!found) {
  _emit({ ok: true, closedExtraTabs: 0, remainingTabs: 0, deletedChatIds: [], failedChatIds: [], finished: false, spaceExisted: false });
} else {
  const task = await openSpace(PAYLOAD.spaceName);
  const tabs = await task.tabs();
  const picked = pickPage(tabs, task, {});
  const page = picked.page;
  const closedTabs = (PAYLOAD.closeExtra && picked.tab) ? await closeExtraAgentTabs(task, picked.tab.targetId) : 0;
  const deletedIds = [];
  const failedIds = [];
  if (PAYLOAD.deleteChats) {
    if (!String(await page.url() || "").toLowerCase().includes("gemini.google.com")) {
      await page.goto(PAYLOAD.cfg.geminiUrl);
      await _sleep(1500);
    }
    const delTargets = [...PAYLOAD.targets];
    if (PAYLOAD.matchSuffix) {
      const items = await readSidebarChats(page, 50, PAYLOAD.cfg.sidebarSelectors);
      for (const it of items) {
        if (it.title.includes(PAYLOAD.matchSuffix) && !delTargets.includes(it.chatId)) {
          delTargets.push(it.chatId);
        }
      }
    }
    for (const cid of delTargets) {
      if (await deleteChat(page, cid, PAYLOAD.cfg)) deletedIds.push(cid);
      else failedIds.push(cid);
    }
  }
  let finished = false;
  if (PAYLOAD.finishSpace) {
    await task.finish({ keep: [] });
    finished = true;
  }
  const remTabs = finished ? 0 : (await task.tabs()).length;
  _emit({ ok: true, closedExtraTabs: closedTabs, remainingTabs: remTabs, deletedChatIds: deletedIds, failedChatIds: failedIds, finished, spaceExisted: true });
}
"""
    async with browser_tools.ego_lock_for(clean_space):
        res = await browser_tools._run_ego_script(
            js_body,
            {
                "spaceName": clean_space,
                "closeExtra": bool(close_extra),
                "deleteChats": bool(delete_chats),
                "targets": targets,
                "matchSuffix": match_suffix,
                "finishSpace": bool(finish_space),
                "cfg": _shared_cfg(),
            },
            timeout_s=90,
        )
    deleted_ids = list(res.get("deletedChatIds") or [])
    if deleted_ids:
        _remove_sessions(set(deleted_ids))
    return [
        text(
            json.dumps(
                {
                    "ok": True,
                    "backend": "ego-browser",
                    "spaceName": clean_space,
                    "closedExtraTabs": int(res.get("closedExtraTabs") or 0),
                    "remainingTabs": int(res.get("remainingTabs") or 0),
                    "deletedChatIds": deleted_ids,
                    "failedChatIds": list(res.get("failedChatIds") or []),
                    "finished": bool(res.get("finished")),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    ]


async def ego_tag_main(args: dict, space_name: str) -> list[dict]:
    chat_id = str(args.get("ChatId") or "").strip()
    if not chat_id:
        raise ToolError("ChatId is required for Action=tag_main")
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE
    base_url = resolve_chat_app_base_url(chat_id, None, _shared_cfg()["geminiUrl"])

    js_body = _EGO_GEMINI_COMMON_JS + r"""
const task = await openSpace(PAYLOAD.spaceName);
const tabs = await task.tabs();
const picked = pickPage(tabs, task, { chatId: PAYLOAD.chatId });
const page = picked.page;
await switchChat(page, PAYLOAD.chatId, PAYLOAD.baseUrl, null, PAYLOAD.cfg);
const cur = await openChatMenu(page, PAYLOAD.chatId, PAYLOAD.cfg.sidebarSelectors);
let title = "";
if (cur) {
  await page.keyboard.press("Escape").catch(() => {});
  const desired = cur.baseTitle.startsWith(PAYLOAD.cfg.mainPrefix)
    ? cur.baseTitle.slice(0, 60)
    : (PAYLOAD.cfg.mainPrefix + cur.baseTitle).slice(0, 60);
  title = await renameChat(page, PAYLOAD.chatId, desired, PAYLOAD.cfg);
}
_emit({ ok: Boolean(title), chatId: PAYLOAD.chatId, title, url: await page.url() });
"""
    async with browser_tools.ego_lock_for(clean_space):
        res = await browser_tools._run_ego_script(
            js_body,
            {
                "spaceName": clean_space,
                "chatId": chat_id,
                "baseUrl": base_url,
                "cfg": _shared_cfg(),
            },
            timeout_s=60,
        )
    title = str(res.get("title") or "")
    if title:
        _upsert_session(
            chat_id,
            parent_session="GWB",
            role="Main",
            title=title,
            url=str(res.get("url") or f"{base_url}/{chat_id}"),
            cdp_url="",
            space_name=clean_space,
        )
    return [
        text(
            json.dumps(
                {
                    "ok": bool(res.get("ok")),
                    "backend": "ego-browser",
                    "spaceName": clean_space,
                    "chatId": chat_id,
                    "title": title,
                },
                ensure_ascii=False,
            )
        )
    ]


async def ego_handle_auto_continue(ctx: AppContext, args: dict, space_name: str) -> list[dict]:
    from gwb.tools import gemini_auto_continue as gac
    from gwb.tools import gemini_web_tools as gwt

    delay_s = opt_int(args, "DelaySec", 8)
    if delay_s is None:
        delay_s = 8
    if not 1 <= delay_s <= 120:
        raise ToolError("DelaySec must be between 1 and 120")
    chat_id = str(args.get("ChatId") or "").strip() or None
    prompt = str(args.get("Prompt") or "").strip() or None
    if not chat_id:
        chat_id = gac._extract_chat_id_from_prompt(prompt)
    if not chat_id:
        bound_cid = getattr(ctx, "_last_bound_chat_id", None)
        bound_ts = float(getattr(ctx, "_last_bound_chat_ts", 0.0) or 0.0)
        if isinstance(bound_cid, str) and bound_cid.strip() and (time.monotonic() - bound_ts) <= 600.0:
            chat_id = bound_cid.strip()
    clean_space = str(space_name or "").strip() or browser_tools.EGO_DEFAULT_SPACE

    async def _run() -> None:
        cur_delay = float(delay_s)
        for attempt in range(gac._EXPLICIT_MAX_RETRIES + 1):
            await asyncio.sleep(cur_delay)
            if ctx.config.emergency_readonly:
                return
            if time.monotonic() < gwt._RISK_COOLDOWN_UNTIL:
                return
            target_cid = chat_id
            if not target_cid:
                for rec in reversed(_load_sessions()):
                    if rec.get("role") == "Main" and rec.get("chatId"):
                        target_cid = str(rec["chatId"]).strip()
                        break
            if not target_cid:
                ctx.audit.add(
                    "auto_continue",
                    "auto_continue_skip",
                    {"spaceName": clean_space},
                    False,
                    "no_main_chat",
                    event="auto_continue_skip",
                )
                return
            try:
                await ego_enqueue_and_flush_main_chat(
                    target_cid,
                    "AutoContinue",
                    (prompt or "").strip() or "继续",
                    space_name=clean_space,
                    mark_as_main=False,
                    enable_mcp=True,
                    close_extra_tabs=False,
                    wait_reply=False,
                    timeout_s=180,
                )
                ctx.audit.add(
                    "auto_continue",
                    "auto_continue_sent",
                    {"chatId": target_cid, "spaceName": clean_space},
                    True,
                    "sent",
                    event="auto_continue_sent",
                )
                return
            except Exception as exc:
                msg = str(exc)
                if "still generating" in msg.lower() and attempt < gac._EXPLICIT_MAX_RETRIES:
                    cur_delay = gac._EXPLICIT_RETRY_DELAY_S
                    continue
                ctx.audit.add(
                    "auto_continue",
                    "auto_continue_skip",
                    {"chatId": target_cid, "spaceName": clean_space},
                    False,
                    f"{type(exc).__name__}: {exc}",
                    event="auto_continue_skip",
                )
                return

    gwt._spawn_bg(_run())
    return [
        text(
            json.dumps(
                {
                    "ok": True,
                    "scheduled": True,
                    "backend": "ego-browser",
                    "spaceName": clean_space,
                    "delaySec": delay_s,
                    "chatId": chat_id,
                },
                ensure_ascii=False,
            )
        )
    ]
