"use strict";

let state = null;
let toastTimer = null;
let activeView = "solved";
let activeSource = "all";
let activeTab = "earnings";
let activeEngineMode = "all";
let activeLogFilter = "all";
let bountyQuery = "";
let logQuery = "";
let pinLogTop = true;
let providerHealth = null;
let desktopAlertsEnabled = false;
let busyActions = 0;
let hasRenderedOnce = false;
const notifiedActionKeys = new Set();
const localDismissedActions = new Set();
const openPatches = new Set();
const openSteps = new Set();
const openXThreads = new Set();
const xThreadCache = new Map();
const xVerifyStatus = new Map();
const confirmSubmitOpen = new Set();
const submittingAgents = new Set();
const submitErrors = new Map();

const SOURCE_LABELS = {
  bountyhub_bounty: "BountyHub Escrowed",
  algora_bounty: "Algora Escrowed",
  github_bounty: "GitHub Code Bounty",
  opire_bounty: "Opire Escrowed",
  poidh_bounty: "POIDH On-Chain ETH",
  unstop_inr: "Unstop Online INR",
  devfolio_online: "Devfolio Online",
  superteam_bounty: "Superteam Bounty",
  superteam_grant: "Superteam Grant",
  immunefi_bounty: "Immunefi Web3",
  cantina_bounty: "Cantina Web3",
  sherlock_contest: "Sherlock Audit",
  bug_bounty: "Bug Bounty",
  devpost_challenge: "Devpost",
  custom: "Custom / RSS",
};

function fmtCap(cap) {
  const n = Number(cap ?? 0);
  return n <= 0 ? "Unlimited" : String(n);
}

function fmtInr(num) {
  const n = Number(num || 0);
  if (!Number.isFinite(n) || n <= 0) return "₹0";
  if (n >= 1000) return `₹${Math.round(n).toLocaleString("en-IN")}`;
  return `₹${n.toLocaleString("en-IN", { maximumFractionDigits: 2 })}`;
}

function loadXMeta(agId) {
  try {
    const raw = localStorage.getItem(`earn_x_${agId}`);
    const obj = raw ? JSON.parse(raw) : {};
    return {
      url: String(obj.url || ""),
      posted: Array.isArray(obj.posted) ? obj.posted : [],
    };
  } catch {
    return { url: "", posted: [] };
  }
}

function saveXMeta(agId, meta) {
  try {
    localStorage.setItem(`earn_x_${agId}`, JSON.stringify(meta));
  } catch {}
}

function extractTweetId(rawUrl) {
  const m = String(rawUrl || "").trim().split("?", 1)[0].match(/^https:\/\/(?:x|twitter)\.com\/[a-zA-Z0-9_]{1,30}\/status\/(\d{1,25})\/?$/);
  return m ? m[1] : "";
}

function splitIntoTweets(rawText) {
  const cleaned = String(rawText || "")
    .replace(/^===FILE:[^\r\n]*\r?\n?/gm, "")
    .replace(/\r?\n?===END_FILE(?:===)?\s*$/gm, "")
    .replace(/^#\s+[^\r\n]+\r?\n+/m, "")
    .trim();
  if (!cleaned) return [];
  if (/^===\s*(?:Tweet|Post)\s+\d+\s*===/im.test(cleaned)) {
    return cleaned.split(/^===\s*(?:Tweet|Post)\s+\d+\s*===\s*$/im).map((s) => s.trim()).filter(Boolean);
  }
  const slashParts = cleaned.split(/(?=^\d{1,2}\/\s+)/m).map((s) => s.trim()).filter(Boolean);
  if (slashParts.length >= 2 && /^\d{1,2}\/\s+/.test(slashParts[0])) {
    return slashParts.map((s) => s.replace(/^\d{1,2}\/\s+/, "").trim()).filter(Boolean);
  }
  const labelParts = cleaned.split(/(?=^(?:Tweet|Post)\s+\d+\s*[:\-])/im).map((s) => s.trim()).filter(Boolean);
  if (labelParts.length >= 2 && /^(?:Tweet|Post)\s+\d+\s*[:\-]/i.test(labelParts[0])) {
    return labelParts.map((s) => s.replace(/^(?:Tweet|Post)\s+\d+\s*[:\-]\s*/i, "").trim()).filter(Boolean);
  }
  return cleaned.split(/\n{2,}/).map((s) => s.trim()).filter(Boolean);
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function safeUrl(raw) {
  const s = String(raw || "").trim();
  if (!s || /[\r\n<>"]/.test(s)) return "";
  if (s.startsWith("https://") || s.startsWith("http://")) return s;
  if (s.startsWith("mailto:") && /^mailto:[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}(?:\?subject=[^<>"]+)?$/.test(s)) return s;
  if (s.startsWith("/api/") && /^\/api\/[a-zA-Z0-9._\/\-]+$/.test(s)) return s;
  if (s.startsWith("/p/") && /^\/p\/d_[a-f0-9]{8,16}$/.test(s)) return s;
  return "";
}

function toast(msg, ms = 3400) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("show");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), ms);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

async function copyText(text, label) {
  if (!text) return toast(`No ${label} configured yet — open Settings to add it.`);
  try {
    await navigator.clipboard.writeText(text);
    toast(`Copied ${label}`);
  } catch {
    toast("Copy failed — copy manually");
  }
}

function renderXDrawerHtml(agId, bountyHref) {
  if (!openXThreads.has(agId)) return "";
  const tweets = xThreadCache.get(agId);
  if (!tweets) {
    return `<div class="x-drawer"><div class="x-drawer-head"><span>Loading thread...</span></div></div>`;
  }
  if (!tweets.length) {
    return `<div class="x-drawer"><div class="x-drawer-head"><span>No thread content found.</span><button type="button" class="btn xs" data-close-x="${esc(agId)}">Close</button></div></div>`;
  }
  const total = tweets.length;
  const meta = loadXMeta(agId);
  const postedSet = new Set(meta.posted);
  const tweet1Id = extractTweetId(meta.url);
  const verify = xVerifyStatus.get(agId);
  const verifyPill = verify
    ? verify.live
      ? `<span class="pill green">LIVE &check; ${esc(verify.author_name || "")}</span>`
      : `<span class="pill rose">NOT LIVE</span>`
    : "";
  const safeBounty = safeUrl(bountyHref);

  const rowsHtml = tweets
    .map((tw, idx) => {
      const len = tw.length;
      const lenCls = len <= 280 ? "green" : "amber";
      const isPosted = postedSet.has(idx);
      const replyParam = idx > 0 && tweet1Id ? `in_reply_to=${encodeURIComponent(tweet1Id)}&` : "";
      const intentUrl = safeUrl(`https://x.com/intent/tweet?${replyParam}text=${encodeURIComponent(tw)}`);
      const btnLabel = idx === 0 ? `Post 1/${total} in X ↗` : tweet1Id ? `Reply ${idx + 1}/${total} in X ↗` : `Post ${idx + 1}/${total} in X ↗`;
      return `
        <div class="x-tweet-row ${isPosted ? "posted" : ""}">
          <div class="x-tweet-top">
            <div class="badges">
              <span class="pill violet">${idx + 1}/${total}</span>
              <span class="pill ${lenCls}">${len}/280</span>
              ${isPosted ? `<span class="pill green">POSTED &check;</span>` : ""}
            </div>
            <div class="action-group">
              ${intentUrl ? `<a class="btn xs ${idx === 0 ? "emerald" : "primary"}" href="${esc(intentUrl)}" target="_blank" rel="noopener noreferrer" data-mark-x-ag="${esc(agId)}" data-mark-x-idx="${idx}">${btnLabel}</a>` : ""}
              <button type="button" class="btn xs" data-copy-tweet-ag="${esc(agId)}" data-copy-tweet-idx="${idx}">Copy ${idx + 1}/${total}</button>
              <button type="button" class="btn xs ${isPosted ? "active-toggle" : ""}" data-toggle-x-posted="${esc(agId)}" data-toggle-x-idx="${idx}">${isPosted ? "Undo" : "Mark Posted"}</button>
            </div>
          </div>
          <pre class="x-tweet-text">${esc(tw)}</pre>
        </div>
      `;
    })
    .join("");
  return `
    <div class="x-drawer">
      <div class="x-drawer-head">
        <span>Free X Thread Composer (${postedSet.size}/${total} posted)</span>
        <div class="action-group">
          ${verifyPill}
          <button type="button" class="btn xs" data-copy-post="${esc(agId)}">Copy All</button>
          <button type="button" class="btn xs" data-close-x="${esc(agId)}">Close</button>
        </div>
      </div>
      <div class="x-drawer-tip"><strong>Superteam Earn tip:</strong> Post Tweet 1, paste its link below to turn buttons 2..${total} into direct Reply links, verify LIVE, then submit ONLY Tweet 1's URL.</div>
      <div class="x-verify-bar">
        <label for="x-url-${esc(agId)}" class="sr-only">Paste Tweet 1 live URL</label>
        <input id="x-url-${esc(agId)}" type="url" class="search-input x-url-input" data-x-url-input="${esc(agId)}" value="${esc(meta.url)}" placeholder="Paste Tweet 1 URL (https://x.com/handle/status/...)" />
        <button type="button" class="btn xs primary" data-verify-x="${esc(agId)}">Check if Live</button>
        <button type="button" class="btn xs emerald" data-copy-x-link="${esc(agId)}">Copy Thread Link</button>
        ${safeBounty ? `<a class="btn xs" href="${esc(safeBounty)}" target="_blank" rel="noopener noreferrer">Open Bounty ↗</a>` : ""}
      </div>
      ${verify && !verify.live ? `<div class="warn-line">${esc(verify.error || "Post not found on X.")}</div>` : ""}
      ${rowsHtml}
    </div>
  `;
}

function currencyBadge(b) {
  const cur = (b.currency || "USD").toUpperCase();
  const net = b.network || "";
  const m = b.chain_match || "check";
  if (cur === "INR") return `<span class="pill green">&check; INR · Direct UPI/Bank</span>`;
  if (m === "usd_inr_rail") return `<span class="pill violet">&check; USD → INR (Stripe/Bank)</span>`;
  if (m === "matched") return `<span class="pill green">&check; ${esc(cur)}${net ? " · " + esc(net) : ""}</span>`;
  if (m === "mismatch") return `<span class="pill rose">${esc(cur)} · ${esc(net || "Mismatch")}</span>`;
  if (m === "check") return `<span class="pill blue">${esc(cur)}</span>`;
  return `<span class="pill amber">USD</span>`;
}

function sourceBadge(src) {
  const key = String(src || "").startsWith("rss:") ? "custom" : String(src || "");
  const label = SOURCE_LABELS[key] || src || "Source";
  const cls = key === "unstop_inr" || key === "devfolio_online" ? "green" : key === "bountyhub_bounty" || key === "algora_bounty" || key === "opire_bounty" || key === "poidh_bounty" ? "violet" : "blue";
  return `<span class="pill ${cls}">${esc(label)}</span>`;
}

function claimAddressFor(b, cfg) {
  if (b.chain_match === "mismatch" || b.chain_match === "usd_only") return "";
  const cur = (b.currency || "").toUpperCase();
  if (cur === "INR") return cfg.user_upi_id || "";
  const net = String(b.network || "");
  if (net === "Solana") return cfg.coindcx_usdc_solana || cfg.coindcx_sol_address || "";
  if (net === "TRON TRC-20") return cfg.coindcx_usdt_trc20 || "";
  if (net === "Bitcoin Mainnet") return cfg.coindcx_btc_address || "";
  if (net === "Base") return cfg.coindcx_usdc_base || cfg.coindcx_usdc_erc20 || "";
  if (net === "Arbitrum") return cfg.coindcx_usdc_arbitrum || cfg.coindcx_usdc_erc20 || "";
  const match = String(b.payout_instructions || "").match(/\):\s*([A-Za-z0-9]{26,64})\b/);
  return match ? match[1] : (cfg.coindcx_usdc_erc20 || cfg.coindcx_usdc_bsc || "");
}

function statusPill(status) {
  const map = {
    working: ["amber", "SOLVING"],
    ready_for_review: ["green", "READY"],
    submitted: ["violet", "SUBMITTED"],
    paid: ["green", "PAID"],
    discovered: ["", "OPEN"],
    failed: ["rose", "FAILED"],
  };
  const [cls, label] = map[status] || ["", esc(status)];
  return `<span class="pill ${cls}">${label}</span>`;
}

function ciPill(ciStatus) {
  const s = String(ciStatus || "").trim();
  if (!s) return "";
  if (s === "MERGED") return `<span class="pill green">MERGED</span>`;
  if (s.startsWith("CI PASS")) return `<span class="pill green">${esc(s)}</span>`;
  if (s.startsWith("CLA SIGNED")) return `<span class="pill blue">${esc(s)}</span>`;
  if (s.startsWith("CLA REQUIRED") || s.startsWith("CI FAIL")) return `<span class="pill rose">${esc(s)}</span>`;
  if (s.startsWith("CI PENDING")) return `<span class="pill amber">${esc(s)}</span>`;
  return `<span class="pill">${esc(s)}</span>`;
}

async function loadInlinePatch(agentId, boxEl) {
  boxEl.textContent = "Loading patch...";
  try {
    const res = await fetch(`/api/agents/${encodeURIComponent(agentId)}/patch`);
    if (!res.ok) {
      const errJson = await res.json().catch(() => ({}));
      throw new Error(errJson.detail || `HTTP ${res.status}`);
    }
    boxEl.textContent = await res.text();
  } catch (err) {
    boxEl.textContent = `Patch unavailable: ${err.message}`;
  }
}

function renderWalletSummary(wt) {
  const el = document.getElementById("wallet-live-summary");
  if (!el) return;
  if (!wt || !wt.updated_at) {
    el.textContent = "BTC · ETH · BSC · POL · BASE · ARB · SOL (+USDC) · TRX (+USDT) — click Sync 8-Chain";
    return;
  }
  const parts = [];
  if (wt.btc?.ok) parts.push(`BTC ${wt.btc.balance_btc}`);
  if (wt.ethereum?.ok) parts.push(`ETH ${wt.ethereum.ETH} / USDC ${wt.ethereum.USDC}`);
  if (wt.bsc?.ok) parts.push(`BSC USDC ${wt.bsc.USDC}`);
  if (wt.polygon?.ok) parts.push(`POL USDC ${wt.polygon.USDC}`);
  if (wt.base?.ok) parts.push(`BASE USDC ${wt.base.USDC}`);
  if (wt.arbitrum?.ok) parts.push(`ARB USDC ${wt.arbitrum.USDC}`);
  if (wt.solana?.ok) parts.push(`SOL ${wt.solana.SOL} / USDC ${wt.solana.USDC ?? 0}`);
  if (wt.tron?.ok) parts.push(`TRX ${wt.tron.TRX} / USDT ${wt.tron.USDT ?? 0}`);
  el.textContent = parts.length ? parts.join(" · ") : "RPC sync pending — click Sync 8-Chain";
}

function legitBadge(b) {
  const s = String(b.legit_status || "UNCHECKED").toUpperCase();
  if (s === "LEGIT_ESCROWED") return `<span class="pill green">VERIFIED ESCROW</span>`;
  if (s === "LIKELY_LEGIT") return `<span class="pill blue">LIKELY LEGIT</span>`;
  if (s === "UNFUNDED_OR_CLAIM_FIRST") return `<span class="pill amber">VERIFY ESCROW</span>`;
  if (s === "CROWDED") return `<span class="pill amber">CROWDED</span>`;
  if (s === "FAKE_OR_MIRROR") return `<span class="pill rose">SKIP: FAKE/MIRROR</span>`;
  return "";
}

function matchesLogFilter(l) {
  const src = String(l.source || "").toLowerCase();
  const lvl = String(l.level || "").toLowerCase();
  const msg = String(l.message || "").toLowerCase();

  if (activeLogFilter === "warn" && !["warn", "error"].includes(lvl)) return false;
  if (activeLogFilter === "solve" && !["orchestrator", "self_improve", "hexbrain", "preflight", "cleanup", "policy", "autopilot"].includes(src) && !src.startsWith("agent_")) return false;
  if (activeLogFilter === "scout" && !["scout", "tracker", "obscura", "shield", "legit"].includes(src)) return false;
  if (activeLogFilter === "pr" && !["github_pr", "payout", "upi"].includes(src)) return false;

  if (logQuery) {
    const q = logQuery.toLowerCase();
    if (!msg.includes(q) && !src.includes(q) && !lvl.includes(q)) return false;
  }
  return true;
}

function renderLogs(logs) {
  const listEl = document.getElementById("log-list");
  if (!listEl) return;
  const prevScroll = listEl.scrollTop;
  const all = Array.isArray(logs) ? logs : [];
  const filtered = all.filter(matchesLogFilter);

  document.getElementById("log-count").textContent = `${filtered.length}/${all.length}`;
  listEl.innerHTML = filtered.length
    ? filtered
        .map((l) => {
          const ts = String(l.created_at || "").replace("T", " ").slice(11, 19);
          const lvl = esc(l.level || "info");
          return `
            <div class="log-row ${lvl}">
              <span class="log-ts">${esc(ts)}</span>
              <span class="log-src" title="${esc(l.source)}">${esc(l.source || "sys")}</span>
              <span class="log-msg">${esc(l.message)}</span>
            </div>
          `;
        })
        .join("")
    : `<div class="panel muted-text">No logs match the current filter.</div>`;

  listEl.scrollTop = pinLogTop ? 0 : prevScroll;
}

function renderHumanActionCenter(actions, scanner) {
  const el = document.getElementById("human-action-center");
  if (!el) return;
  const list = (Array.isArray(actions) ? actions : []).filter((a) => !localDismissedActions.has(String(a.action_key || "")));

  // Optional desktop notifications for newly arrived human-required actions
  if (desktopAlertsEnabled && "Notification" in window && Notification.permission === "granted") {
    for (const a of list) {
      const key = String(a.action_key || a.title || "");
      if (key && !notifiedActionKeys.has(key)) {
        notifiedActionKeys.add(key);
        try {
          new Notification(`Earn Autopilot: ${a.kind}`, {
            body: `${a.title}\n${a.reason}`,
          });
        } catch {}
      }
    }
  }

  if (!list.length) {
    el.className = "action-center calm";
    el.innerHTML = `
      <div><strong>&check; ZERO MANUAL CLICKS NEEDED</strong> — Full Autopilot (Unlimited Mode · Stop &amp; Resume Ready) is scanning 14 sources, claiming, coding, testing, auto-submitting PRs, and tracking 8 blockchains hands-free.</div>
      <span class="pill green">Auto-PRs ${scanner?.daily_prs_submitted || 0}/${fmtCap(scanner?.daily_pr_cap)} · Auto-Rebases ${scanner?.daily_pr_rebases || 0} · Auto-Fixes ${scanner?.daily_pr_fixes || 0}</span>
    `;
    return;
  }

  const hasCritical = list.some((x) => x.urgency === "critical");
  el.className = `action-center ${hasCritical ? "critical" : "urgent"}`;
  el.innerHTML = `
    <div class="action-center-head">
      <span>&#9889; YOUR MANUAL CLICK NEEDED (${list.length}) — Everything else is 100% Autonomous</span>
      <span class="pill blink-pill">CLICK BLINKING BUTTON BELOW</span>
    </div>
    <div class="action-item-list">
      ${list
        .map((a, idx) => {
          const isCrit = a.urgency === "critical";
          const href = safeUrl(a.url);
          const stepsTxt = Array.isArray(a.steps) && a.steps.length
            ? a.steps.map((s, i) => `${i + 1}. ${s}`).join("  →  ")
            : "";
          return `
            <div class="action-item-row ${isCrit ? "critical" : ""}">
              <div class="action-item-info">
                <div class="action-item-title">
                  <span class="pill ${isCrit ? "green" : "amber"}">#${idx + 1} ${esc(a.kind)}</span>
                  ${a.inr > 0 ? `<span class="pill green">${fmtInr(a.inr)}</span>` : ""}
                  <span>${esc(a.title)}</span>
                </div>
                <div class="action-item-reason"><strong>Why you must click:</strong> ${esc(a.reason)}</div>
                ${stepsTxt ? `<div class="action-item-steps">${esc(stepsTxt)}</div>` : ""}
              </div>
              <div class="action-group">
                ${a.pr_url_copy ? `<button type="button" class="btn sm primary" data-copy-raw="${esc(a.pr_url_copy)}" data-copy-lbl="PR URL">1. Copy PR URL</button>` : ""}
                ${a.pitch_copy ? `<button type="button" class="btn sm primary" data-copy-raw="${esc(a.pitch_copy)}" data-copy-lbl="Anonymous Pitch">1. Copy Pitch</button>` : ""}
                ${a.demo_url ? `<a class="btn sm" href="${esc(a.demo_url)}" target="_blank" rel="noopener noreferrer">Preview as Client ↗</a>` : ""}
                ${a.can_smtp_send && a.lead_id ? `<button type="button" class="btn sm btn-blink emerald" data-smtp-send="${esc(a.lead_id)}">Send Anonymous Mail</button>` : ""}
                ${a.mcp_publish_all ? `<button type="button" class="btn sm btn-blink emerald" data-mcp-publish-all="1">Publish All Live via MCP (${Number(a.unpublished_count || 0)}) &check;</button>` : ""}
                ${a.product_id ? `<a class="btn sm primary" href="/api/products/${esc(a.product_id)}/zip" target="_blank" rel="noopener noreferrer">1. ZIP</a>` : ""}
                ${a.product_id ? `<button type="button" class="btn sm" data-copy-prod-listing="${esc(a.product_id)}">2. Copy Listing</button>` : ""}
                ${a.has_kit && a.agent_id ? `<button type="button" class="btn sm primary" data-copy-kit="${esc(a.agent_id)}">1. Copy Kit</button>` : ""}
                ${a.has_kit && a.agent_id ? `<a class="btn sm" href="/api/agents/${esc(a.agent_id)}/zip" target="_blank" rel="noopener noreferrer">ZIP</a>` : ""}
                ${href ? `<a class="btn sm btn-blink ${isCrit ? "emerald" : ""}" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(a.cta || "Do This Now ↗")}</a>` : ""}
                <button type="button" class="btn sm" data-dismiss-action="${esc(a.action_key)}" data-dismiss-bounty="${esc(a.bounty_id || "")}" data-dismiss-agent="${esc(a.agent_id || "")}" data-dismiss-kind="${esc(a.kind || "")}" title="Confirm click done — stops blinking and starts live post-click tracking">Done &check;</button>
              </div>
            </div>
          `;
        })
        .join("")}
    </div>
  `;

  el.querySelectorAll("[data-copy-raw]").forEach((btn) => {
    btn.addEventListener("click", () => copyText(btn.dataset.copyRaw || "", btn.dataset.copyLbl || "URL"));
  });

  el.querySelectorAll("[data-mcp-publish-all]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Publishing via MCP...";
      toast("Attaching verified offline files & publishing all products LIVE via Gumroad MCP...", 4500);
      try {
        const res = await api("/api/gumroad/publish-all", { method: "POST" });
        toast(`PUBLISHED ${res.published_count || 0} product(s) LIVE on Gumroad via MCP!`, 6000);
        await refresh();
      } catch (err) {
        toast(`MCP Publish error: ${err.message}`, 5500);
        btn.disabled = false;
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });

  el.querySelectorAll("[data-smtp-send]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Sending...";
      try {
        const res = await api(`/api/outreach/send/${encodeURIComponent(btn.dataset.smtpSend || "")}`, { method: "POST" });
        toast(res.sent ? `Anonymous email SENT from ${res.from} to ${res.to}!` : (res.reason || "Skipped"), 5000);
        await refresh();
      } catch (err) {
        toast(`Send error: ${err.message}`, 5500);
        btn.disabled = false;
        btn.textContent = "Send Anonymous Mail";
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });

  el.querySelectorAll("[data-copy-prod-listing]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await fetch(`/api/products/${encodeURIComponent(btn.dataset.copyProdListing || "")}/listing`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await copyText(await res.text(), "Gumroad Listing Copy");
      } catch (err) {
        toast(`Listing copy error: ${err.message}`);
      }
    });
  });

  el.querySelectorAll("[data-copy-kit]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await fetch(`/api/agents/${encodeURIComponent(btn.dataset.copyKit || "")}/submit-kit`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await copyText(await res.text(), "Paste-ready Portal Submit Kit");
      } catch (err) {
        toast(`Copy Kit error: ${err.message}`);
      }
    });
  });

  el.querySelectorAll("[data-dismiss-action]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const key = btn.dataset.dismissAction || "";
      if (!key) return;
      busyActions++;
      try {
        localDismissedActions.add(key);
        render();
        await api("/api/actions/dismiss", {
          method: "POST",
          body: JSON.stringify({
            action_key: key,
            bounty_id: btn.dataset.dismissBounty || "",
            agent_id: btn.dataset.dismissAgent || "",
            kind: btn.dataset.dismissKind || "",
          }),
        });
        toast("Click confirmed — stopped blinking & moved to Live Tracked Progress!");
        await refresh();
      } catch (err) {
        localDismissedActions.delete(key);
        toast(`Error: ${err.message}`, 4500);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });
}

function setEngineMode(mode) {
  activeEngineMode = mode || "all";
  document.querySelectorAll(".engine-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.engineMode === activeEngineMode);
  });
  const ws = document.querySelector(".workspace");
  const ov = document.getElementById("engines-overview");
  const stats = document.querySelector(".stats-bar");
  const focusIntel = ["b", "c", "logs"].includes(activeEngineMode);
  ws?.classList.toggle("focus-intel", focusIntel);
  // Hide redundant inner sub-tab bar when focused directly on Engine B or Engine C!
  ws?.classList.toggle("hide-subtabs", activeEngineMode === "b" || activeEngineMode === "c");
  ov?.classList.toggle("hidden", activeEngineMode !== "all");
  stats?.classList.toggle("hidden", activeEngineMode === "b" || activeEngineMode === "logs");

  // Show only relevant inner sub-tabs for Engine A vs Logs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const t = btn.dataset.tab;
    let show = true;
    if (activeEngineMode === "a") show = t === "earnings" || t === "failed";
    else if (activeEngineMode === "logs") show = t === "logs" || t === "models" || t === "memory";
    btn.classList.toggle("hidden", !show);
  });

  if (activeEngineMode === "a") switchTab("earnings");
  else if (activeEngineMode === "b") switchTab("gigs");
  else if (activeEngineMode === "c") switchTab("products");
  else if (activeEngineMode === "logs") switchTab("logs");
}

function switchTab(tabName) {
  activeTab = tabName || "earnings";
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const on = b.dataset.tab === activeTab;
    b.classList.toggle("active", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  ["earnings", "gigs", "products", "failed", "logs", "models", "memory"].forEach((t) => {
    document.getElementById(`panel-${t}`)?.classList.toggle("hidden", activeTab !== t);
  });
  document.getElementById("log-tools-wrap")?.classList.toggle("hidden", activeTab !== "logs");
}

function renderEnginesOverview() {
  const el = document.getElementById("engines-overview");
  if (!el || !state) return;
  const sc = state.scanner || {};
  const ep = state.earnings_pipeline || {};
  const prs = Array.isArray(state.submitted_prs) ? state.submitted_prs : [];
  const leads = Array.isArray(state.freelance_leads) ? state.freelance_leads : [];
  const prods = Array.isArray(state.digital_products) ? state.digital_products : [];
  const logs = Array.isArray(state.logs) ? state.logs : [];

  const readyLeads = leads.filter((l) => l.status === "pitch_ready").length;
  const emailLeads = leads.filter((l) => String(l.contact_email || "").trim()).length;
  const flagship = prods[0] || null;
  const prodRev = prods.reduce((s, p) => s + Number(p.revenue_inr || 0), 0);
  const prodSales = prods.reduce((s, p) => s + Number(p.sales_count || 0), 0);
  const latestLog = logs[0] || null;
  const latestTs = latestLog?.created_at ? String(latestLog.created_at).slice(11, 19) : "";

  const gr = state.gumroad || {};
  const grBadge = gr.connected
    ? `<span class="pill green">GUMROAD MCP LIVE · ${gr.total_sales_count || 0} SALES</span>`
    : `<span class="pill amber">${prods.length} BUILT · CONNECT GUMROAD</span>`;

  const os = state.outreach_stats || {};
  const navSent = document.getElementById("nav-sent-count");
  const navRep = document.getElementById("nav-reply-count");
  if (navSent) navSent.textContent = String(os.mails_sent || 0);
  if (navRep) navRep.textContent = String(os.total_replies || 0);

  el.innerHTML = `
    <div class="engine-card ${sc.solving_batch || sc.scanning ? "active-glow" : ""}">
      <div class="engine-top">
        <span>Engine A · Escrow Bounties &amp; PRs</span>
        <span class="pill ${sc.escrow_only_mode ? "green" : "blue"}">${sc.escrow_only_mode ? "ESCROW ONLY" : "ALL CODE"}</span>
      </div>
      <div class="engine-stats">
        <strong>${prs.length}</strong> live open PRs · <strong>${fmtInr(ep.active_prs_pipeline_inr || 0)}</strong> active pipeline · Auto-PRs today: <strong>${sc.daily_prs_submitted || 0}/${fmtCap(sc.daily_pr_cap)}</strong>
      </div>
      <div class="engine-actions">
        <button type="button" class="btn xs primary" data-ov-mode="a">Open Engine A</button>
        <button type="button" class="btn xs" data-ov-tab="failed">Failed (${(state.failed_diagnostics || []).filter((x) => x.can_auto_heal).length})</button>
        <button type="button" class="btn xs emerald" data-ov-act="solve">Solve Next</button>
      </div>
    </div>

    <div class="engine-card ${readyLeads > 0 || (os.total_replies || 0) > 0 ? "active-glow" : ""}">
      <div class="engine-top">
        <span>Engine B · Anonymous Outreach &amp; Demos</span>
        <span class="pill ${(os.total_replies || 0) > 0 ? "green" : readyLeads > 0 ? "amber" : "blue"}">${os.mails_sent || 0} SENT · ${os.total_replies || 0} REPLIES</span>
      </div>
      <div class="engine-stats">
        Persona: <strong>${esc(state.config?.outreach_brand_name || "DevCraft Studio")}</strong> (Zero Personal Info) · <strong>${os.public_demos_live || 0}</strong> public CDN demos · <strong>${readyLeads}</strong> ready
      </div>
      <div class="engine-actions">
        <button type="button" class="btn xs primary" data-ov-mode="b">Open Engine B</button>
        <button type="button" class="btn xs violet" data-ov-act="sync-replies">Check Replies</button>
        <button type="button" class="btn xs emerald" data-ov-act="add-gig">+ Paste Brief</button>
      </div>
    </div>

    <div class="engine-card ${flagship && flagship.status === "built" ? "active-glow" : ""}">
      <div class="engine-top">
        <span>Engine C · Products &amp; Gumroad MCP</span>
        ${grBadge}
      </div>
      <div class="engine-stats">
        <strong>${esc(flagship ? flagship.name.split("—")[0].trim() : "Product Studio")}</strong> · Gumroad MCP: <strong>${gr.connected ? `${(gr.mcp_tools || []).length} tools · ${fmtInr(gr.total_revenue_inr || 0)}` : "Click Connect"}</strong> · Local sales: <strong>${prodSales}</strong> (${fmtInr(prodRev)})
      </div>
      <div class="engine-actions">
        <button type="button" class="btn xs primary" data-ov-mode="c">Open Engine C</button>
        ${!gr.connected ? `<button type="button" class="btn xs btn-blink emerald" data-ov-act="connect-gumroad">Connect Gumroad ↗</button>` : `<button type="button" class="btn xs emerald" data-ov-act="sync-gumroad">Sync Gumroad</button>`}
        ${flagship ? `<a class="btn xs" href="/api/products/${esc(flagship.id)}/preview" target="_blank" rel="noopener noreferrer">Preview ↗</a>` : ""}
        ${flagship ? `<a class="btn xs" href="/api/products/${esc(flagship.id)}/zip" target="_blank" rel="noopener noreferrer">ZIP</a>` : ""}
      </div>
    </div>

    <div class="live-ticker">
      <div class="live-ticker-text"><strong>LIVE NOW:</strong> ${latestLog ? `[${esc(latestTs)}] [${esc(latestLog.source || "sys")}] ${esc(latestLog.message)}` : "Waiting for live events..."}</div>
      <button type="button" class="btn xs" data-ov-tab="logs">Full Live Log (${logs.length})</button>
    </div>
  `;

  el.querySelectorAll("[data-ov-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.ovTab || "earnings"));
  });
  el.querySelectorAll("[data-ov-mode]").forEach((btn) => {
    btn.addEventListener("click", () => setEngineMode(btn.dataset.ovMode || "all"));
  });
  el.querySelectorAll("[data-ov-act]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const act = btn.dataset.ovAct;
      if (act === "solve") document.getElementById("btn-next-batch")?.click();
      else if (act === "scan-gigs") { setEngineMode("b"); document.getElementById("btn-scan-gigs")?.click(); }
      else if (act === "sync-replies") { setEngineMode("b"); document.getElementById("btn-sync-replies")?.click(); }
      else if (act === "add-gig") { setEngineMode("b"); document.getElementById("add-gig-form")?.classList.remove("hidden"); document.getElementById("gig-title")?.focus(); }
      else if (act === "connect-gumroad") { startGumroadOAuthFlow(); }
      else if (act === "sync-gumroad") { syncGumroadNow(); }
    });
  });
}

async function startGumroadOAuthFlow() {
  busyActions++;
  toast("Opening Gumroad OAuth approval page...", 3500);
  try {
    const res = await api("/api/gumroad/oauth/start", { method: "POST" });
    if (res.authorize_url) {
      window.open(res.authorize_url, "_blank", "noopener,noreferrer");
      toast("Approve in Gumroad tab — it redirects right back and connects MCP automatically!", 6000);
    }
  } catch (err) {
    toast(`Gumroad OAuth error: ${err.message}`, 5500);
  } finally {
    busyActions = Math.max(0, busyActions - 1);
  }
}

async function syncGumroadNow() {
  busyActions++;
  toast("Syncing Gumroad Antigravity MCP products, sales & payouts...", 3500);
  try {
    const res = await api("/api/gumroad/sync", { method: "POST" });
    toast(`Gumroad synced: ${(res.products || []).length} products · ${res.total_sales_count || 0} sales (${fmtInr(res.total_revenue_inr || 0)})`, 4500);
    await refresh();
  } catch (err) {
    toast(`Gumroad sync error: ${err.message}`, 4500);
  } finally {
    busyActions = Math.max(0, busyActions - 1);
  }
}

function renderEarningsTab() {
  const box = document.getElementById("earnings-box");
  if (!box || !state) return;
  const { submitted_prs, tracked_progress, wallet_tracker, ledger, prices, earnings_pipeline, config, scanner, needs_your_click } = state;
  const prs = Array.isArray(submitted_prs) ? submitted_prs : [];
  const progList = Array.isArray(tracked_progress) ? tracked_progress : [];
  const blockers = Array.isArray(needs_your_click) ? needs_your_click : [];
  const wt = wallet_tracker || {};
  const rates = (prices && prices.rates_inr) || wt.rates_inr || {};
  const ep = earnings_pipeline || {};

  // 0. Autonomous Continuity Strip + Live Funnel + "Needs 1 Click From You"
  const continuityHtml = `
    <div class="continuity-strip">
      <span><strong>Unlimited &amp; Resume Ready:</strong> ${esc(scanner?.resume_summary || "Stop & restart anytime — picks up right where it left off.")}</span>
      ${!scanner?.base_arb_configured ? `<button type="button" id="btn-setup-l2" class="btn xs amber">+ Add Base/Arbitrum Wallet</button>` : `<span class="pill green">Base/Arb Ready &check;</span>`}
    </div>
  `;
  const funnelHtml = `
    <div class="rates-strip">
      <strong>Autopilot Today:</strong>
      Claims ${scanner?.daily_claims_posted || 0} ·
      Auto-PRs ${scanner?.daily_prs_submitted || 0}/${fmtCap(scanner?.daily_pr_cap)} ·
      Fixes ${scanner?.daily_pr_fixes || 0} ·
      Rebases ${scanner?.daily_pr_rebases || 0} ·
      Payout Claims ${scanner?.daily_payout_claims || 0}
    </div>
  `;

  // 0b. Live Post-Click & Submitted Progress Tracker (shows exact 5-step progress AFTER every click!)
  const stepNames = ["Solved", "Submitted", "Your Click", "Merged", "Paid ₹"];
  const progressHtml = progList.length
    ? progList
        .map((tp) => {
          const stepIdx = Number(tp.step_index || 1);
          const cls = stepIdx >= 4 ? "merged" : tp.human_click_status ? "clicked" : "";
          const prHref = safeUrl(tp.pr_url);
          const actHref = safeUrl(tp.action_url || tp.url);
          const stepsRow = stepNames
            .map((nm, i) => {
              const sNum = i + 1;
              const sCls = sNum < stepIdx ? "step-done" : sNum === stepIdx ? "step-now" : "";
              const mark = sNum <= stepIdx ? "✓ " : "";
              return `<span class="${sCls}">${mark}${nm}</span>`;
            })
            .join("");
          return `
            <div class="progress-card ${cls}">
              <div class="intel-title">
                <span>${esc(tp.company || SOURCE_LABELS[tp.source] || tp.source)} — ${esc(String(tp.title || "").slice(0, 62))}</span>
                <div class="badges">
                  ${tp.estimated_inr > 0 ? `<span class="pill green">${fmtInr(tp.estimated_inr)}</span>` : ""}
                  <span class="pill ${stepIdx >= 4 ? "green" : stepIdx === 3 ? "blue" : "violet"}">${esc(tp.stage_label)}</span>
                </div>
              </div>
              <div class="progress-bar-track"><div class="progress-bar-fill pct-${Number(tp.progress_pct || 25)}"></div></div>
              <div class="progress-steps-row">${stepsRow}</div>
              <div class="intel-detail"><strong>Live Status:</strong> ${esc(tp.live_detail || "")}</div>
              <div class="card-actions">
                <span class="repo-tag">${tp.human_clicked_at ? `Clicked: ${esc(String(tp.human_clicked_at).replace("T", " ").slice(0, 16))} UTC` : esc(tp.budget_text || "")}</span>
                <div class="action-group">
                  ${prHref ? `<a class="btn xs primary" href="${esc(prHref)}" target="_blank" rel="noopener noreferrer">Open PR ↗</a>` : ""}
                  ${actHref && actHref !== prHref ? `<a class="btn xs" href="${esc(actHref)}" target="_blank" rel="noopener noreferrer">Portal / Claim ↗</a>` : ""}
                  ${tp.status !== "paid" ? `<button type="button" class="btn xs emerald" data-paid-id="${esc(tp.bounty_id)}">Mark Paid ₹</button>` : `<span class="pill green">PAID &check;</span>`}
                </div>
              </div>
            </div>
          `;
        })
        .join("")
    : `<div class="panel muted-text">Every PR submitted and every blinking action you click 'Done ✓' on moves here with a live 5-step progress tracker.</div>`;
  const blockersHtml = blockers.length
    ? blockers
        .map((it) => {
          const href = safeUrl(it.url);
          const isCrit = it.urgency === "critical";
          const pillCls = isCrit ? "green" : it.kind === "SIGN CLA" ? "rose" : "amber";
          return `
            <div class="intel-card">
              <div class="intel-title">
                <span>${esc(it.title)}</span>
                <span class="pill ${pillCls}">${esc(it.kind)}${it.inr > 0 ? " · " + fmtInr(it.inr) : ""}</span>
              </div>
              <div class="intel-detail"><strong>Why:</strong> ${esc(it.reason || "")}</div>
              <div class="card-actions">
                <span class="repo-tag">${it.steps ? esc(it.steps[0] || "") : ""}</span>
                <div class="action-group">
                  ${it.mcp_publish_all ? `<button type="button" class="btn xs btn-blink emerald" data-mcp-publish-all="1">Publish All via MCP (${Number(it.unpublished_count || 0)}) &check;</button>` : ""}
                  ${it.has_kit && it.agent_id ? `<button type="button" class="btn xs primary" data-copy-kit="${esc(it.agent_id)}">Copy Kit</button>` : ""}
                  ${href ? `<a class="btn xs btn-blink ${isCrit ? "emerald" : ""}" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(it.cta || "Open ↗")}</a>` : ""}
                  <button type="button" class="btn xs" data-dismiss-action="${esc(it.action_key)}" data-dismiss-bounty="${esc(it.bounty_id || "")}" data-dismiss-agent="${esc(it.agent_id || "")}" data-dismiss-kind="${esc(it.kind || "")}">Done &check;</button>
                </div>
              </div>
            </div>
          `;
        })
        .join("")
    : `<div class="panel muted-text">Zero manual clicks needed right now — Autopilot is handling scanning, claiming, coding, testing, PR submission, rebasing, and on-chain verification hands-free.</div>`;

  // 1. Active Submitted PRs & Payout Status
  const prsHtml = prs.length
    ? prs
        .map((p) => {
          const prHref = safeUrl(p.pr_url);
          const inrTxt = p.estimated_inr > 0 ? `≈ ${fmtInr(p.estimated_inr)}` : "";
          const isMerged = p.review_status === "MERGED";
          return `
            <div class="intel-card ${isMerged ? "has-funds" : ""}">
              <div class="intel-title">
                <span>${prHref ? `<a href="${esc(prHref)}" target="_blank" rel="noopener noreferrer">${esc(p.company || "GitHub PR")} ↗</a>` : esc(p.company)}</span>
                <div class="badges">
                  <span class="pill green">${esc(p.budget_text || p.currency)} ${esc(inrTxt)}</span>
                  ${ciPill(p.ci_status)}
                </div>
              </div>
              <div class="intel-detail">${esc(p.title.slice(0, 110))}</div>
              <div class="card-actions">
                <span class="repo-tag">Critic ${p.review_score}/100 · ${esc(p.review_status || p.status)}</span>
                <div class="action-group">
                  ${prHref ? `<a class="btn xs primary" href="${esc(prHref)}" target="_blank" rel="noopener noreferrer">Open PR ↗</a>` : ""}
                  <button type="button" class="btn xs emerald" data-paid-id="${esc(p.bounty_id)}">Mark Paid ₹</button>
                </div>
              </div>
            </div>
          `;
        })
        .join("")
    : `<div class="panel muted-text">No live PRs submitted yet. Auto-PR submits automatically when a verified Crypto/INR patch scores &ge; ${state.scanner?.min_auto_pr_score || 85}/100.</div>`;

  // 2. 8-Chain Real Verified On-Chain Balances
  const chains = [
    { key: "solana", label: "Solana (SOL + SPL)", vals: wt.solana?.ok ? `SOL ${wt.solana.SOL} · USDC ${wt.solana.USDC ?? 0} · USDT ${wt.solana.USDT ?? 0}` : "Click Sync 8-Chain", addr: wt.solana?.usdc_address || wt.solana?.address || "", inr: wt.solana?.inr_value || 0, ok: wt.solana?.ok },
    { key: "ethereum", label: "Ethereum (ERC-20)", vals: wt.ethereum?.ok ? `ETH ${wt.ethereum.ETH} · USDC ${wt.ethereum.USDC} · USDT ${wt.ethereum.USDT}` : "Click Sync 8-Chain", addr: wt.ethereum?.address || "", inr: wt.ethereum?.inr_value || 0, ok: wt.ethereum?.ok },
    { key: "base", label: "Base (L2 USDC)", vals: wt.base?.ok ? `ETH ${wt.base.ETH} · USDC ${wt.base.USDC}` : "Click Sync 8-Chain", addr: wt.base?.address || "", inr: wt.base?.inr_value || 0, ok: wt.base?.ok },
    { key: "arbitrum", label: "Arbitrum One", vals: wt.arbitrum?.ok ? `ETH ${wt.arbitrum.ETH} · USDC ${wt.arbitrum.USDC} · USDT ${wt.arbitrum.USDT}` : "Click Sync 8-Chain", addr: wt.arbitrum?.address || "", inr: wt.arbitrum?.inr_value || 0, ok: wt.arbitrum?.ok },
    { key: "polygon", label: "Polygon PoS", vals: wt.polygon?.ok ? `POL ${wt.polygon.POL} · USDC ${wt.polygon.USDC} · USDT ${wt.polygon.USDT}` : "Click Sync 8-Chain", addr: wt.polygon?.address || "", inr: wt.polygon?.inr_value || 0, ok: wt.polygon?.ok },
    { key: "bsc", label: "BNB Smart Chain", vals: wt.bsc?.ok ? `BNB ${wt.bsc.BNB} · USDC ${wt.bsc.USDC} · USDT ${wt.bsc.USDT}` : "Click Sync 8-Chain", addr: wt.bsc?.address || "", inr: wt.bsc?.inr_value || 0, ok: wt.bsc?.ok },
    { key: "tron", label: "TRON (TRC-20)", vals: wt.tron?.ok ? `TRX ${wt.tron.TRX} · USDT ${wt.tron.USDT}` : "Click Sync 8-Chain", addr: wt.tron?.address || "", inr: wt.tron?.inr_value || 0, ok: wt.tron?.ok },
    { key: "btc", label: "Bitcoin Mainnet", vals: wt.btc?.ok ? `BTC ${wt.btc.balance_btc} (Rx ${wt.btc.received_btc})` : "Click Sync 8-Chain", addr: wt.btc?.address || "", inr: wt.btc?.inr_value || 0, ok: wt.btc?.ok },
  ];
  const chainGridHtml = `
    <div class="chain-grid">
      ${chains
        .map(
          (c) => `
        <div class="chain-tile ${c.inr > 0 ? "has-funds" : ""}">
          <div class="chain-head">
            <span>${esc(c.label)}</span>
            <span class="chain-inr">${fmtInr(c.inr)}</span>
          </div>
          <div class="chain-vals">${esc(c.vals)}</div>
          <div class="card-actions">
            <span class="repo-tag">${c.addr ? esc(c.addr.slice(0, 8) + "..." + c.addr.slice(-4)) : "Not set"}</span>
            ${c.addr ? `<button type="button" class="btn xs" data-copy-addr="${esc(c.addr)}" data-copy-cur="${esc(c.label)}">Copy</button>` : ""}
          </div>
        </div>
      `
        )
        .join("")}
    </div>
  `;

  // 3. Verified Ledger Entries + Quick UPI Receipt Logger
  const entries = (ledger?.entries || []).filter((e) => e.entry_type === "client_earning");
  const ledgerHtml = entries.length
    ? entries
        .slice(0, 15)
        .map((e) => {
          const isOnChain = e.verification_source === "onchain_verified";
          const ts = String(e.created_at || "").replace("T", " ").slice(0, 16);
          return `
            <div class="intel-card">
              <div class="intel-title">
                <span>${fmtInr(e.amount_inr)} ${e.crypto_amount > 0 ? `(${e.crypto_amount} ${esc(e.currency)})` : ""}</span>
                <span class="pill ${isOnChain ? "green" : "blue"}">${isOnChain ? "ON-CHAIN VERIFIED" : "UPI CONFIRMED"}</span>
              </div>
              <div class="intel-detail">${esc(e.note || "")} · ${esc(ts)} UTC</div>
            </div>
          `;
        })
        .join("")
    : `<div class="panel muted-text">₹0 confirmed earned so far (100% honest — zero simulated earnings). On-chain crypto arrivals auto-verify &amp; log in INR on every sync; UPI/INR wins can be recorded below.</div>`;

  // 4. Live CoinDCX INR Exchange Rates
  const rateSyms = ["BTC", "ETH", "SOL", "USDC", "USDT", "BNB", "POL", "TRX"];
  const rateParts = rateSyms.filter((s) => rates[s]).map((s) => `${s} ${fmtInr(rates[s])}`);
  const ratesHtml = rateParts.length
    ? `<div class="rates-strip"><strong>Live ${esc(prices?.source || "CoinDCX")} INR:</strong> ${esc(rateParts.join(" · "))}</div>`
    : `<div class="rates-strip">Live INR rates pending — click Sync 8-Chain.</div>`;

  box.innerHTML = `
    ${continuityHtml}
    ${funnelHtml}
    <div class="section-divider">Needs 1 Click From You (${blockers.length})</div>
    ${blockersHtml}
    <div class="section-divider">Live Tracked Progress After Your Clicks &amp; PRs (${progList.length})</div>
    ${progressHtml}
    <div class="section-divider">Active PRs &amp; Payout Pipeline (${prs.length} Live · Est. ${fmtInr(ep.active_prs_pipeline_inr)})</div>
    ${prsHtml}
    <div class="section-divider">8-Chain Verified On-Chain Balances (Live Total: ${fmtInr(ep.verified_onchain_live_inr)})</div>
    ${chainGridHtml}
    ${ratesHtml}
    <div class="section-divider">Verified Real Earnings Ledger (On-Chain ${fmtInr(ep.verified_onchain_ledger_inr)} · UPI ${fmtInr(ep.verified_upi_ledger_inr)})</div>
    <form id="upi-receipt-form" class="inline-form">
      <input id="upi-amt" type="number" min="1" step="0.01" class="search-input" placeholder="Confirmed INR ₹" required />
      <input id="upi-note" type="text" class="search-input" placeholder="Bounty / UPI UTR ref" required />
      <button type="submit" class="btn xs emerald">+ Log UPI ₹</button>
    </form>
    ${ledgerHtml}
    <div class="net-footer">Direct UPI: <strong>${esc(config?.user_upi_id || "Set in Settings")}</strong> · Zero fake numbers: every rupee shown is either on-chain RPC verified or manually confirmed.</div>
  `;

  box.querySelectorAll("[data-copy-addr]").forEach((btn) => {
    btn.addEventListener("click", () => copyText(btn.dataset.copyAddr || "", btn.dataset.copyCur || "address"));
  });
  box.querySelectorAll("[data-paid-id]").forEach((btn) => {
    btn.addEventListener("click", () => promptMarkPaid(btn.dataset.paidId || ""));
  });
  box.querySelectorAll("[data-copy-kit]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await fetch(`/api/agents/${encodeURIComponent(btn.dataset.copyKit || "")}/submit-kit`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await copyText(await res.text(), "Paste-ready Portal Submit Kit");
      } catch (err) {
        toast(`Copy Kit error: ${err.message}`);
      }
    });
  });
  box.querySelectorAll("[data-mcp-publish-all]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Publishing via MCP...";
      try {
        const res = await api("/api/gumroad/publish-all", { method: "POST" });
        toast(`PUBLISHED ${res.published_count || 0} product(s) LIVE on Gumroad via MCP!`, 6000);
        await refresh();
      } catch (err) {
        toast(`MCP Publish error: ${err.message}`, 5500);
        btn.disabled = false;
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });
  box.querySelectorAll("[data-dismiss-action]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const key = btn.dataset.dismissAction || "";
      if (!key) return;
      busyActions++;
      try {
        localDismissedActions.add(key);
        render();
        await api("/api/actions/dismiss", {
          method: "POST",
          body: JSON.stringify({
            action_key: key,
            bounty_id: btn.dataset.dismissBounty || "",
            agent_id: btn.dataset.dismissAgent || "",
            kind: btn.dataset.dismissKind || "",
          }),
        });
        toast("Click confirmed — now tracked live in Progress!");
        await refresh();
      } catch (err) {
        localDismissedActions.delete(key);
        toast(`Error: ${err.message}`, 4500);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });
  document.getElementById("btn-setup-l2")?.addEventListener("click", openSettingsModal);
  const upiForm = document.getElementById("upi-receipt-form");
  if (upiForm) {
    upiForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const amt = Number(document.getElementById("upi-amt")?.value || 0);
      const note = String(document.getElementById("upi-note")?.value || "").trim();
      if (!Number.isFinite(amt) || amt <= 0) return toast("Enter valid INR amount > 0");
      try {
        await api("/api/ledger", {
          method: "POST",
          body: JSON.stringify({ entry_type: "client_earning", amount_inr: amt, note: `UPI Confirmed: ${note}` }),
        });
        toast(`Recorded confirmed UPI earning: ${fmtInr(amt)}`);
        await refresh();
      } catch (err) {
        toast(`Error: ${err.message}`);
      }
    });
  }
}

function buildGmailComposeUrl(toEmail, subject, bodyText, publicDemoUrl) {
  const to = String(toEmail || "").trim();
  if (!to || !to.includes("@")) return "";
  const cfg = state?.config || {};
  const sender = String(cfg.outreach_from_email || "").trim();
  const personal = String(cfg.user_gmail_address || "").trim().toLowerCase();
  const brand = String(cfg.outreach_brand_name || "DevCraft Studio").trim();
  let body = String(bodyText || "").trim();
  const pub = String(publicDemoUrl || "").trim();
  if (pub.startsWith("https://") && !body.includes(pub)) {
    body += `\n\nInteractive read-only preview: ${pub}`;
  }
  if (body && !body.toLowerCase().includes(brand.toLowerCase())) {
    body += `\n\nBest,\n${brand}`;
  }
  const params = new URLSearchParams();
  // Strictly NEVER use personal Gmail for anonymous outreach!
  if (sender && sender.includes("@") && sender.toLowerCase() !== personal) {
    params.set("authuser", sender);
  }
  params.set("view", "cm");
  params.set("fs", "1");
  params.set("to", to);
  params.set("su", String(subject || "").slice(0, 120));
  if (body) params.set("body", body.slice(0, 1200));
  return `https://mail.google.com/mail/?${params.toString()}`;
}

function renderClientGigsTab() {
  const dashBox = document.getElementById("outreach-dashboard-box");
  const box = document.getElementById("gigs-box");
  const cntEl = document.getElementById("gigs-count");
  const sumEl = document.getElementById("gigs-summary-line");
  if (!box || !state) return;
  const leads = Array.isArray(state.freelance_leads) ? state.freelance_leads : [];
  const os = state.outreach_stats || {};
  const cfg = state.config || {};
  const sc = state.scanner || {};
  const readyCnt = leads.filter((l) => l.status === "pitch_ready").length;
  const autoSendBtn = document.getElementById("btn-outreach-autosend");
  if (autoSendBtn) {
    autoSendBtn.textContent = sc.outreach_auto_send_enabled ? "Auto-Send: ON" : "Auto-Send: OFF";
    autoSendBtn.className = sc.outreach_auto_send_enabled ? "btn xs emerald" : "btn xs";
  }
  if (dashBox) {
    const setupBanner = !cfg.outreach_mailbox_configured
      ? `
        <div class="intel-card card-needs-human">
          <div class="intel-title">
            <span>Why 0 Mails Sent? Add 1 Separate Outreach Email (Personal Gmail Protected)</span>
            <button type="button" class="btn xs btn-blink amber" id="btn-inline-open-setup">Connect Separate Mailbox</button>
          </div>
          <div class="intel-detail">
            <strong>${os.demos_built || 0} anonymous demos</strong> are already built and ready, but Auto-Send is safely paused so nothing goes out from your personal Gmail. Click <strong>Connect Separate Mailbox</strong> once — Auto-Send &amp; IMAP Reply Sync start automatically!
          </div>
        </div>
      `
      : "";
    dashBox.innerHTML = `
      ${setupBanner}
      <div class="outreach-metrics">
        <div class="outreach-kpi"><div class="lbl">Mails Sent</div><div class="val">${os.mails_sent || 0} <span class="kpi-note">(${os.sent_today || 0}/${cfg.outreach_daily_email_cap || 5} today)</span></div></div>
        <div class="outreach-kpi ${(os.total_replies || 0) > 0 ? "replied" : ""}"><div class="lbl">Replies Received</div><div class="val">${os.total_replies || 0} <span class="kpi-note">(${os.leads_replied || 0} clients)</span></div></div>
        <div class="outreach-kpi"><div class="lbl">Read-Only Demos</div><div class="val">${os.demos_built || 0} <span class="kpi-note-accent">(${os.public_demos_live || 0} public CDN)</span></div></div>
        <div class="outreach-kpi"><div class="lbl">Separate Mailbox</div><div class="val val-compact">${cfg.outreach_mailbox_configured ? `<span class="val-ok">LIVE ✓</span> ${esc(cfg.outreach_from_email)}` : `<span class="val-warn">Not Set</span>`}</div></div>
        <div class="outreach-kpi"><div class="lbl">Anonymous Persona</div><div class="val val-compact">${esc(cfg.outreach_brand_name || "DevCraft Studio")} · <span class="kpi-note-accent">${esc(cfg.public_demo_provider || "Local Preview")}</span></div></div>
      </div>
    `;
    document.getElementById("btn-inline-open-setup")?.addEventListener("click", () => {
      document.getElementById("btn-toggle-outreach-setup")?.click();
    });
  }
  if (cntEl) cntEl.textContent = String(leads.length);
  if (sumEl) {
    sumEl.textContent = `Privacy Shield ON (Zero Personal Name / Personal Email / GitHub) · ${readyCnt} ready · ${os.mails_sent || 0} sent · ${os.total_replies || 0} replies`;
  }
  if (!leads.length) {
    box.innerHTML = `<div class="panel muted-text">Click 'Scan Gigs' to pull live global remote/contract dev leads, or '+ Paste Brief' to instantly build an anonymous pitch &amp; read-only interactive demo!</div>`;
    return;
  }
  box.innerHTML = leads
    .map((l) => {
      const hasPitch = Boolean(l.pitch_text);
      const isReady = l.status === "pitch_ready";
      const isReplied = l.status === "replied" || Number(l.reply_count || 0) > 0;
      const email = String(l.contact_email || "").trim();
      const pubUrl = safeUrl(l.public_demo_url);
      const clientPreviewUrl = pubUrl || (l.public_slug ? `/p/${esc(l.public_slug)}` : (l.demo_path ? `/api/freelance/${esc(l.id)}/demo` : ""));
      const sepComposeUrl = (email && cfg.outreach_from_email)
        ? buildGmailComposeUrl(email, l.pitch_subject || l.title, l.pitch_text || "", l.public_demo_url || "")
        : (!email ? safeUrl(l.url) : "");
      const skills = (Array.isArray(l.skills_matched) ? l.skills_matched : []).slice(0, 5).join(", ");
      const stCls = isReplied || l.status === "paid" ? "green" : isReady ? "amber" : l.status === "pitched" ? "violet" : "blue";
      return `
        <div class="intel-card ${isReplied ? "has-funds" : isReady ? "card-needs-human" : ""}">
          <div class="intel-title">
            <span>${esc(l.company || l.source)} — ${esc(String(l.title || "").slice(0, 74))}</span>
            <div class="badges">
              <span class="pill green">${l.fit_score}% fit</span>
              ${pubUrl ? `<span class="pill blue">PUBLIC CDN ✓</span>` : l.demo_path ? `<span class="pill">LOCAL PREVIEW</span>` : ""}
              <span class="pill ${stCls}">${esc(l.status.toUpperCase())}</span>
            </div>
          </div>
          <div class="intel-detail">${esc(l.budget_text || "")} ${l.estimated_inr >= 500 ? `(${fmtInr(l.estimated_inr)})` : ""} · ${esc(skills || l.source)} ${email ? `· Target: ${esc(email)}` : ""}</div>
          ${hasPitch && !l.sent_at ? `<div class="lesson-line"><strong>Anonymous Draft (${esc(cfg.outreach_brand_name || "DevCraft Studio")}):</strong> ${esc(String(l.pitch_text).slice(0, 240))}</div>` : ""}
          ${pubUrl ? `<div class="intel-detail">Public Read-Only Client Link: <a href="${esc(pubUrl)}" target="_blank" rel="noopener noreferrer">${esc(pubUrl)} ↗</a></div>` : ""}
          ${l.sent_at ? `<div class="sent-box"><strong>✉ SENT (${esc(String(l.sent_at).slice(0, 16))})</strong> from <code>${esc(l.sent_from_email || cfg.outreach_from_email || "separate")}</code> → <code>${esc(email)}</code><br/><em>${esc(l.sent_subject || "")}</em> — ${esc(String(l.sent_body || "").slice(0, 220))}</div>` : ""}
          ${isReplied ? `<div class="reply-box"><strong>💬 CLIENT REPLY (${l.reply_count || 1}) from ${esc(l.reply_from || email)} (${esc(l.reply_received_at || "")}):</strong><br/>${esc(String(l.reply_snippet || ""))}</div>` : ""}
          <div class="card-actions">
            <span class="repo-tag">${esc(l.demo_summary || l.source)}</span>
            <div class="action-group">
              ${!hasPitch ? `<button type="button" class="btn xs primary" data-build-pitch="${esc(l.id)}">Build Demo</button>` : ""}
              ${clientPreviewUrl ? `<a class="btn xs primary" href="${esc(clientPreviewUrl)}" target="_blank" rel="noopener noreferrer">Preview as Client ↗</a>` : ""}
              ${l.demo_path && cfg.public_demo_host_configured && !pubUrl ? `<button type="button" class="btn xs" data-pub-demo="${esc(l.id)}">Publish Link</button>` : ""}
              ${email && hasPitch && !l.sent_at && cfg.outreach_mailbox_configured ? `<button type="button" class="btn xs btn-blink emerald" data-send-smtp-lead="${esc(l.id)}">Send Now</button>` : ""}
              ${(l.sent_at || isReplied) && l.status !== "paid" ? `<button type="button" class="btn xs emerald" data-lead-paid="${esc(l.id)}">Log Paid ₹</button>` : ""}
              ${l.status === "paid" ? `<span class="pill green">PAID &check;</span>` : ""}
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  box.querySelectorAll("[data-send-smtp-lead]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Sending...";
      try {
        const res = await api(`/api/outreach/send/${encodeURIComponent(btn.dataset.sendSmtpLead || "")}`, { method: "POST" });
        toast(res.sent ? `Anonymous email SENT from ${res.from} to ${res.to}!` : (res.reason || "Skipped"), 5000);
        await refresh();
      } catch (err) {
        toast(`Send error: ${err.message}`, 5500);
        btn.disabled = false;
        btn.textContent = "Send Anonymous Mail";
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });

  box.querySelectorAll("[data-pub-demo]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Publishing...";
      try {
        const res = await api(`/api/outreach/publish-demo/${encodeURIComponent(btn.dataset.pubDemo || "")}`, { method: "POST" });
        toast(res.public_url ? `Public read-only demo LIVE: ${res.public_url}` : "Configure Netlify or Cloudflare Pages token first", 5000);
        await refresh();
      } catch (err) {
        toast(`Publish error: ${err.message}`, 4500);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
        btn.disabled = false;
        btn.textContent = "Publish Public Link";
      }
    });
  });

  box.querySelectorAll("[data-build-pitch]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Building...";
      toast("Building 4-line pitch & interactive HTML demo (~15s)...", 4000);
      try {
        await api(`/api/freelance/${encodeURIComponent(btn.dataset.buildPitch || "")}/pitch`, { method: "POST" });
        toast("Pitch & interactive HTML demo ready!");
        await refresh();
      } catch (err) {
        toast(`Pitch build error: ${err.message}`, 4500);
        btn.disabled = false;
        btn.textContent = "Build Pitch & Demo";
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });

  box.querySelectorAll("[data-copy-lead-pitch]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const lead = leads.find((x) => x.id === btn.dataset.copyLeadPitch);
      copyText(lead?.pitch_text || "", "4-line Client Pitch");
    });
  });

  box.querySelectorAll("[data-lead-status]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      try {
        await api(`/api/freelance/${encodeURIComponent(btn.dataset.leadStatus || "")}/status`, {
          method: "POST",
          body: JSON.stringify({ status: btn.dataset.newSt || "pitched" }),
        });
        toast("Client gig status updated!");
        await refresh();
      } catch (err) {
        toast(`Update error: ${err.message}`, 4500);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });

  box.querySelectorAll("[data-lead-paid]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const raw = prompt("Enter confirmed INR ₹ received from this client (UPI / PayPal -> Bank):", "10000");
      if (!raw) return;
      const amt = Number(raw);
      if (!Number.isFinite(amt) || amt <= 0) return toast("Enter valid INR amount");
      busyActions++;
      try {
        await api(`/api/freelance/${encodeURIComponent(btn.dataset.leadPaid || "")}/status`, {
          method: "POST",
          body: JSON.stringify({ status: "paid", paid_amount_inr: amt }),
        });
        toast(`Recorded verified ₹${amt} client gig earning!`);
        await refresh();
      } catch (err) {
        toast(`Payment log error: ${err.message}`, 4500);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });
}

function renderGumroadMcpPanel() {
  const gbox = document.getElementById("gumroad-mcp-box");
  if (!gbox || !state) return;
  const gr = state.gumroad || {};
  const connected = Boolean(gr.connected);
  const tools = Array.isArray(gr.mcp_tools) ? gr.mcp_tools : [];
  const grProds = Array.isArray(gr.products) ? gr.products : [];
  const grSales = Array.isArray(gr.sales) ? gr.sales : [];
  const grPayouts = Array.isArray(gr.payouts) ? gr.payouts : [];
  const acct = gr.account || {};
  const bal = gr.balance || {};
  const acctLabel = [acct.name, acct.username ? `@${acct.username}` : "", acct.email].filter(Boolean).join(" · ") || "Connected Store";
  const balLine = bal.payouts_status
    ? `Payouts: <strong>${esc(bal.payouts_status.toUpperCase())}</strong> · Unpaid Balance: <strong>$${Number(bal.unpaid_usd || 0).toFixed(2)}</strong>${bal.minimum_payout ? ` · Min Payout: ${esc(bal.minimum_payout)}` : ""}`
    : "";

  if (!connected) {
    gbox.innerHTML = `
      <div class="intel-card card-needs-human">
        <div class="intel-title">
          <span>Gumroad Antigravity MCP Connector</span>
          <span class="pill amber">NOT CONNECTED</span>
        </div>
        <div class="intel-detail">
          Endpoint: <code>${esc(gr.mcp_url || "https://gumroad.com/antigravity/v1/mcp")}</code><br/>
          Click <strong>Connect Gumroad ↗</strong> once to authorize via OAuth 2.0 PKCE — live products, real sales (auto-credited to Verified Real Earned ₹), payouts, and MCP draft creation appear right here!
        </div>
        ${gr.last_error ? `<div class="lesson-line">${esc(gr.last_error)}</div>` : ""}
        <div class="card-actions">
          <span class="repo-tag">OAuth 2.0 PKCE · Zero password stored</span>
          <div class="action-group">
            <button type="button" class="btn xs btn-blink emerald" id="btn-gumroad-connect">Connect Gumroad ↗</button>
            <a class="btn xs" href="https://gumroad.com/products/new" target="_blank" rel="noopener noreferrer">Open gumroad.com/products/new ↗</a>
          </div>
        </div>
      </div>
    `;
    document.getElementById("btn-gumroad-connect")?.addEventListener("click", startGumroadOAuthFlow);
    return;
  }

  const toolsBadges = tools.slice(0, 8).map((t) => `<span class="pill blue" title="${esc(t.description)}">${esc(t.name)}</span>`).join(" ");
  const salesHtml = grSales.length
    ? grSales.slice(0, 5).map((s) => `<div class="intel-detail">✓ <strong>${esc(s.product_name)}</strong> · ${esc(s.price_formatted)} (${fmtInr(s.amount_inr)}) · ${esc(s.created_at)}</div>`).join("")
    : `<div class="intel-detail">No Gumroad sales recorded yet — live auto-sync will credit your verified INR ledger the moment a buyer checks out!</div>`;
  const prodsHtml = grProds.length
    ? grProds.slice(0, 5).map((p) => {
        const href = safeUrl(p.url);
        return `<div class="intel-detail">• <strong>${esc(p.name)}</strong> (${esc(p.price_formatted)} · ${p.sales_count} sales · ${p.published ? "LIVE" : "DRAFT"}) ${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">Open ↗</a>` : ""}</div>`;
      }).join("")
    : `<div class="intel-detail">No products in your Gumroad store yet — click <strong>Push Draft via MCP</strong> or <strong>Upload on Gumroad ↗</strong> below!</div>`;
  const payoutsHtml = grPayouts.length
    ? `<div class="lesson-line">Latest Payout: <strong>${esc(grPayouts[0].amount)} ${esc(grPayouts[0].currency)}</strong> (${esc(grPayouts[0].status)} · ${esc(grPayouts[0].created_at)})</div>`
    : "";

  gbox.innerHTML = `
    <div class="intel-card has-funds">
      <div class="intel-title">
        <span>Gumroad Live Store · ${esc(acctLabel)}</span>
        <div class="badges">
          <span class="pill ${gr.mcp_ready ? "green" : "blue"}">${gr.mcp_ready ? `MCP LIVE (${tools.length} tools)` : "API CONNECTED"}</span>
          <span class="pill green">${gr.total_sales_count || 0} Sales · ${fmtInr(gr.total_revenue_inr || 0)}</span>
        </div>
      </div>
      <div class="intel-detail">MCP: <code>${esc(gr.mcp_url)}</code> · Synced: ${esc(gr.last_sync_at || "just now")}</div>
      ${balLine ? `<div class="intel-detail">${balLine}</div>` : ""}
      ${toolsBadges ? `<div class="badges tools-row">${toolsBadges}</div>` : ""}
      <div class="lesson-line"><strong>Live Gumroad Products (${grProds.length}):</strong>${prodsHtml}</div>
      <div class="lesson-line"><strong>Verified Recent Sales (${grSales.length}):</strong>${salesHtml}</div>
      ${payoutsHtml}
      ${gr.last_error ? `<div class="lesson-line">${esc(gr.last_error)}</div>` : ""}
      <div class="card-actions">
        <a class="btn xs" href="https://gumroad.com/products/new" target="_blank" rel="noopener noreferrer">New Product ↗</a>
        <div class="action-group">
          <button type="button" class="btn xs primary" id="btn-gumroad-sync">Sync Now</button>
          <button type="button" class="btn xs" id="btn-gumroad-disconnect">Disconnect</button>
        </div>
      </div>
    </div>
  `;
  document.getElementById("btn-gumroad-sync")?.addEventListener("click", syncGumroadNow);
  document.getElementById("btn-gumroad-disconnect")?.addEventListener("click", async () => {
    if (!confirm("Disconnect Gumroad MCP from this local workspace?")) return;
    try {
      await api("/api/gumroad/disconnect", { method: "POST" });
      toast("Gumroad disconnected");
      await refresh();
    } catch (err) {
      toast(`Disconnect error: ${err.message}`, 4500);
    }
  });
}

function renderProductsTab() {
  renderGumroadMcpPanel();
  const box = document.getElementById("products-box");
  const cntEl = document.getElementById("products-count");
  const sumEl = document.getElementById("products-summary-line");
  if (!box || !state) return;
  const prods = Array.isArray(state.digital_products) ? state.digital_products : [];
  const totalRev = prods.reduce((s, p) => s + Number(p.revenue_inr || 0), 0);
  const totalSales = prods.reduce((s, p) => s + Number(p.sales_count || 0), 0);
  const readyProdsCount = prods.filter((p) => p.status === "built").length;
  const autoPubBtn = document.getElementById("btn-gumroad-autopub");
  if (autoPubBtn) {
    const on = Boolean(state?.scanner?.auto_publish_gumroad_mcp);
    autoPubBtn.textContent = on ? "Auto-Publish MCP: ON" : "Auto-Publish MCP: OFF";
    autoPubBtn.className = `btn xs ${on ? "emerald" : ""}`;
  }
  const pubAllBtn = document.getElementById("btn-publish-all-gumroad");
  if (pubAllBtn) {
    const showPubAll = Boolean(state?.gumroad?.connected && readyProdsCount > 0);
    pubAllBtn.classList.toggle("hidden", !showPubAll);
    pubAllBtn.textContent = `Publish All Live (${readyProdsCount}) ✓`;
  }
  if (cntEl) cntEl.textContent = String(prods.length);
  if (sumEl) {
    sumEl.textContent = `${prods.length} ship-ready tool(s) · ${totalSales} sales · ${fmtInr(totalRev)} revenue`;
  }
  if (!prods.length) {
    box.innerHTML = `<div class="panel muted-text">No micro-products built yet. Click '+ AI Build Product' above!</div>`;
    return;
  }
  box.innerHTML = prods
    .map((p) => {
      const isBuilt = p.status === "built";
      const storeHref = safeUrl(p.store_url);
      return `
        <div class="intel-card ${isBuilt ? "card-needs-human" : "has-funds"}">
          <div class="intel-title">
            <span>${esc(p.name)}</span>
            <div class="badges">
              <span class="pill green">₹${Math.round(p.price_inr)} / $${Math.round(p.price_usd)}</span>
              <span class="pill ${isBuilt ? "amber" : "green"}">${isBuilt ? "READY TO UPLOAD" : "PUBLISHED ✓"}</span>
            </div>
          </div>
          <div class="intel-detail">${esc(p.tagline || "")}</div>
          <div class="lesson-line">Sales: <strong>${p.sales_count || 0}</strong> · Verified Revenue: <strong>${fmtInr(p.revenue_inr || 0)}</strong> ${storeHref ? `· <a href="${esc(storeHref)}" target="_blank" rel="noopener noreferrer">Live Store ↗</a>` : ""}</div>
          <div class="card-actions">
            <div class="action-group">
              <a class="btn xs primary" href="/api/products/${esc(p.id)}/preview" target="_blank" rel="noopener noreferrer">Live Preview ↗</a>
              <a class="btn xs" href="/api/products/${esc(p.id)}/zip" target="_blank" rel="noopener noreferrer">ZIP</a>
              ${state?.gumroad?.connected && isBuilt ? `<button type="button" class="btn xs btn-blink emerald" data-gumroad-publish="${esc(p.id)}">Attach Files &amp; Publish Live via MCP ✓</button>` : ""}
              ${!isBuilt ? `<button type="button" class="btn xs" data-copy-prod-text="/api/products/${esc(p.id)}/launch-posts" data-copy-lbl="Launch Posts">Copy Launch Posts</button>` : ""}
              ${isBuilt && !state?.gumroad?.connected ? `<button type="button" class="btn xs" data-copy-prod-text="/api/products/${esc(p.id)}/listing" data-copy-lbl="Gumroad Listing">Copy Listing</button>` : ""}
              ${!isBuilt ? `<button type="button" class="btn xs emerald" data-sale-prod="${esc(p.id)}" data-sale-def="${Math.round(p.price_inr)}">+ Log Sale ₹</button>` : ""}
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  box.querySelectorAll("[data-copy-prod-text]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await fetch(btn.dataset.copyProdText || "");
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await copyText(await res.text(), btn.dataset.copyLbl || "Copy");
      } catch (err) {
        toast(`Error: ${err.message}`);
      }
    });
  });

  box.querySelectorAll("[data-gumroad-publish]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("Attach the verified offline buyer files (HTML app + Quick Start Guide) and PUBLISH this product LIVE for sale on Gumroad via MCP?")) return;
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Attaching & Publishing...";
      toast("Uploading clean buyer files & publishing LIVE on Gumroad via MCP...", 4500);
      try {
        const res = await api(`/api/gumroad/publish/${encodeURIComponent(btn.dataset.gumroadPublish || "")}`, { method: "POST" });
        toast(`LIVE ON GUMROAD! ${res.live_url || "Published"} (attached ${(res.attached_files || []).length} file(s))`, 6500);
        if (res.live_url) window.open(res.live_url, "_blank", "noopener,noreferrer");
        await refresh();
      } catch (err) {
        toast(`Gumroad publish error: ${err.message}`, 5500);
        btn.disabled = false;
        btn.textContent = "Attach Files & Publish Live via MCP ✓";
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });

  box.querySelectorAll("[data-gumroad-draft]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      busyActions++;
      btn.disabled = true;
      btn.textContent = "Drafting...";
      try {
        const res = await api(`/api/gumroad/draft/${encodeURIComponent(btn.dataset.gumroadDraft || "")}`, { method: "POST" });
        if (res.created) {
          toast(`Draft created on Gumroad via MCP (${res.tool})! Now attach your ZIP & hit Publish.`, 5500);
          window.open(res.dashboard_url || "https://gumroad.com/products", "_blank", "noopener,noreferrer");
        } else {
          toast(res.message || "Opened Gumroad New Product page", 5000);
          window.open(res.fallback_url || "https://gumroad.com/products/new", "_blank", "noopener,noreferrer");
        }
        await refresh();
      } catch (err) {
        toast(`Gumroad draft error: ${err.message}`, 5000);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
        btn.disabled = false;
        btn.textContent = "Push Draft via MCP";
      }
    });
  });

  box.querySelectorAll("[data-pub-prod]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const storeUrl = prompt("Paste your live Gumroad / Topmate / Razorpay link (or leave blank to mark published):", "https://");
      if (storeUrl === null) return;
      busyActions++;
      try {
        await api(`/api/products/${encodeURIComponent(btn.dataset.pubProd || "")}/publish`, {
          method: "POST",
          body: JSON.stringify({ store_url: storeUrl.trim() === "https://" ? "" : storeUrl.trim() }),
        });
        toast("Product marked PUBLISHED — stopped blinking!");
        await refresh();
      } catch (err) {
        toast(`Publish error: ${err.message}`, 4500);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });

  box.querySelectorAll("[data-sale-prod]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const raw = prompt("Enter verified INR ₹ received from this sale:", btn.dataset.saleDef || "299");
      if (!raw) return;
      const amt = Number(raw);
      if (!Number.isFinite(amt) || amt <= 0) return toast("Enter valid INR amount");
      busyActions++;
      try {
        await api(`/api/products/${encodeURIComponent(btn.dataset.saleProd || "")}/sale`, {
          method: "POST",
          body: JSON.stringify({ amount_inr: amt, note: "Verified Gumroad/Topmate/UPI sale" }),
        });
        toast(`Recorded verified ₹${amt} product sale!`);
        await refresh();
      } catch (err) {
        toast(`Sale log error: ${err.message}`, 4500);
      } finally {
        busyActions = Math.max(0, busyActions - 1);
      }
    });
  });
}

function renderFailedTab() {
  const box = document.getElementById("failed-box");
  const cntEl = document.getElementById("failed-count");
  const sumEl = document.getElementById("failed-summary-line");
  if (!box || !state) return;
  const items = Array.isArray(state.failed_diagnostics) ? state.failed_diagnostics : [];
  const fixable = items.filter((x) => x.can_auto_heal);
  if (cntEl) cntEl.textContent = String(fixable.length || items.length);
  if (sumEl) {
    sumEl.textContent = `${fixable.length} fixable auto-healable · ${items.length - fixable.length} skipped/non-legit`;
  }
  if (!items.length) {
    box.innerHTML = `<div class="panel muted-text">Zero failed coding bounties — every attempted bounty is passing cleanly!</div>`;
    return;
  }
  box.innerHTML = items
    .map((f) => {
      const href = safeUrl(f.url);
      const pillCls = f.can_auto_heal ? "amber" : "rose";
      return `
        <div class="intel-card">
          <div class="intel-title">
            <span>${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(f.company || f.source)} ↗</a>` : esc(f.company)}</span>
            <div class="badges">
              ${f.estimated_inr > 0 ? `<span class="pill green">${fmtInr(f.estimated_inr)}</span>` : ""}
              <span class="pill ${pillCls}">${esc(f.category)}</span>
            </div>
          </div>
          <div class="intel-detail"><strong>${esc(String(f.title || "").slice(0, 90))}</strong></div>
          <div class="lesson-line"><strong>Why it failed:</strong> ${esc(f.diagnosis)}</div>
          <div class="card-actions">
            <span class="repo-tag">Retries: ${Number(f.retry_count || 0)}/3 · Legit: ${esc(f.legit_status)}</span>
            <div class="action-group">
              ${f.can_auto_heal ? `<button type="button" class="btn xs primary" data-auto-heal="${esc(f.bounty_id)}">Auto-Fix Now</button>` : `<span class="pill">Auto-Skipped</span>`}
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  box.querySelectorAll("[data-auto-heal]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const bid = btn.dataset.autoHeal || "";
      if (!bid) return;
      btn.disabled = true;
      btn.textContent = "Healing...";
      try {
        await api(`/api/bounties/${encodeURIComponent(bid)}/auto-heal`, { method: "POST" });
        toast("Auto-Heal finished — check Earnings & PRs!");
        await refresh();
      } catch (err) {
        toast(`Auto-Heal error: ${err.message}`, 4500);
        btn.disabled = false;
        btn.textContent = "Auto-Fix Now";
      }
    });
  });
}

function renderSourcesAndModelsTab() {
  if (!state) return;
  const { counts, custom_feeds, model_leaderboard, best_model, config } = state;

  const srcBox = document.getElementById("sources-health-box");
  if (srcBox) {
    const items = [
      ["BountyHub Escrowed", counts.bountyhub_bounty || 0],
      ["Algora Escrowed", counts.algora_bounty || 0],
      ["Opire Escrowed API", counts.opire_bounty || 0],
      ["GitHub Code Bounties", counts.github_bounty || 0],
      ["POIDH On-Chain ETH", counts.poidh_bounty || 0],
      ["Unstop Online INR", counts.unstop_inr || 0],
      ["Devfolio Online INR/Web3", counts.devfolio_online || 0],
      ["Superteam Bounties", counts.superteam_bounty || 0],
      ["Superteam Grants", counts.superteam_grant || 0],
      ["Immunefi Web3 API", counts.immunefi_bounty || 0],
      ["Cantina Web3 API", counts.cantina_bounty || 0],
      ["Sherlock Live Contests", counts.sherlock_contest || 0],
    ];
    srcBox.innerHTML = `
      <div class="section-divider">Verified Live Crypto &amp; INR Sources</div>
      <div class="sources-grid">
        ${items
          .map(
            ([label, cnt]) => `
          <div class="source-chip-card">
            <span>${esc(label)}</span>
            <span class="pill ${cnt > 0 ? "green" : ""}">${cnt}</span>
          </div>
        `
          )
          .join("")}
      </div>
    `;
  }

  const feedsBox = document.getElementById("feeds-list-box");
  if (feedsBox) {
    const feeds = Array.isArray(custom_feeds) ? custom_feeds : [];
    feedsBox.innerHTML = feeds.length
      ? feeds
          .map(
            (f) => `
          <div class="intel-card">
            <div class="intel-title">
              <span>${esc(f.name)}</span>
              <button type="button" class="btn xs rose" data-del-feed="${esc(f.id)}">Remove</button>
            </div>
            <div class="intel-detail">${esc(f.url)}</div>
          </div>
        `
          )
          .join("")
      : `<div class="muted-text">Add any public HTTPS RSS/Atom bounty feed above to scan it automatically.</div>`;
    feedsBox.querySelectorAll("[data-del-feed]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/feeds/${encodeURIComponent(btn.dataset.delFeed || "")}`, { method: "DELETE" });
          toast("Feed removed");
          await refresh();
        } catch (err) {
          toast(`Feed delete error: ${err.message}`);
        }
      });
    });
  }

  const phBox = document.getElementById("providers-health-box");
  if (phBox && providerHealth) {
    phBox.innerHTML = Object.entries(providerHealth)
      .map(
        ([k, v]) => `
        <div class="intel-card">
          <div class="intel-title">
            <span>${esc(k)}</span>
            <span class="pill ${v.ok ? "green" : "rose"}">${v.ok ? "LIVE" : "OFFLINE"}</span>
          </div>
          <div class="intel-detail">${esc(v.detail || "")}</div>
        </div>
      `
      )
      .join("");
  }

  const bestEl = document.getElementById("best-model-sub");
  if (bestEl) {
    bestEl.textContent = best_model?.model
      ? `Top Model: ${best_model.provider}/${best_model.model} (${best_model.avg_score}/100)`
      : "Top Model: Running live telemetry...";
  }

  const lbBox = document.getElementById("leaderboard-box");
  if (lbBox) {
    const lb = model_leaderboard || [];
    lbBox.innerHTML = lb.length
      ? lb
          .map(
            (m) => `
          <div class="intel-card">
            <div class="intel-title">
              <span>${esc(m.provider)}/${esc(m.model)}</span>
              <span class="pill ${Number(m.avg_score) >= 70 ? "green" : Number(m.avg_score) >= 40 ? "amber" : "rose"}">${m.avg_score}/100</span>
            </div>
            <div class="intel-detail">Syntax: ${m.syntax_pass_pct}% · Runs: ${m.runs}x · Avg: ${(Number(m.avg_latency_ms || 0) / 1000).toFixed(1)}s</div>
          </div>
        `
          )
          .join("")
      : `<div class="panel muted-text">Fresh frontier telemetry builds automatically as bounties solve.</div>`;
  }

  const extras = Array.isArray(config.extra_networks) ? config.extra_networks : [];
  const exEl = document.getElementById("extra-nets-line");
  if (exEl) {
    exEl.textContent = extras.length
      ? `Active CoinDCX extra chains: ${extras.join(", ")}`
      : "Configure Solana / Polygon / Base / Arbitrum / TRON deposit addresses in Settings.";
  }
}

function isClaimableCard(b, ag) {
  if (!["ready_for_review", "submitted", "paid"].includes(b.status)) return false;
  if (b.status === "submitted" || b.status === "paid") return true;
  if (["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || ""))) return false;
  if (["usd_only", "mismatch"].includes(String(b.chain_match || ""))) return false;
  if (String(b.competition_note || "").startsWith("ASSIGNED to @")) return false;
  if (!ag || ag.status !== "completed") return false;
  const acc = String(b.agent_access || "CHECK_RULES").toUpperCase();
  const hasRealPatch = Array.isArray(ag.files_created) && ag.files_created.includes("solution.patch");
  const score = Number(ag.review_score || 0);
  if (ag.repo_cloned && hasRealPatch && ag.syntax_ok && score >= 70 && !["NO_AI_POLICY", "HUMAN_ONLY"].includes(acc)) {
    return true;
  }
  if (!ag.repo_cloned && ["LEGIT_ESCROWED", "LIKELY_LEGIT"].includes(String(b.legit_status || "")) && score >= 70) {
    return true;
  }
  return false;
}

function claimSafetyNote(b, addr) {
  const cur = (b.currency || "USD").toUpperCase();
  const net = b.network || "exact network";
  if (cur === "INR") return `Direct INR UPI / Bank: ${addr || "set USER_UPI_ID in Settings"}`;
  if (!addr) return `Double-check ${cur} network (${net}) inside CoinDCX before pasting any address.`;
  if (net === "Solana") return `Solana check: use your Base58 Solana address (NEVER paste 0x...).`;
  if (net === "TRON TRC-20") return `TRON check: address must start with T... (NEVER paste 0x...).`;
  if (net === "Bitcoin Mainnet") return `BTC check: address must start with bc1q... (Mainnet only).`;
  return `Network check (${net}): confirm ${cur} on ${net} inside CoinDCX before pasting.`;
}

async function promptMarkPaid(bountyId) {
  const raw = prompt("Confirmed REAL payout received in INR (₹):", "1000");
  if (!raw) return;
  const amt = Number(raw);
  if (!Number.isFinite(amt) || amt <= 0) return toast("Invalid INR amount");
  await api(`/api/bounties/${encodeURIComponent(bountyId)}/status`, {
    method: "POST",
    body: JSON.stringify({ status: "paid", paid_amount_inr: amt }),
  });
  toast(`Recorded verified earning: ${fmtInr(amt)}`);
  await refresh();
}

function renderFailedAgents(agents, bounties, bountiesById) {
  const failed = (agents || []).filter((a) => a.status === "failed");
  const blocked = (bounties || []).filter(
    (b) =>
      !["submitted", "paid"].includes(b.status) &&
      (b.legit_status === "FAKE_OR_MIRROR" ||
        b.legit_status === "CROWDED" ||
        (b.status === "ready_for_review" && !isClaimableCard(b, (agents || []).find((a) => a.bounty_id === b.id && a.status === "completed"))))
  );
  if (!failed.length && !blocked.length) return `<div class="panel muted-text">Nothing hidden or failed right now.</div>`;
  const failedHtml = failed
    .map((ag) => {
      const b = bountiesById[ag.bounty_id];
      const href = safeUrl(b?.url);
      return `
        <article class="bounty-card failed">
          <div class="card-top">
            <div class="badges"><span class="pill rose">FAILED</span><span class="pill">${esc(ag.id)}</span></div>
            <span class="repo-tag">${esc(String(ag.updated_at || "").replace("T", " ").slice(11, 19))} UTC</span>
          </div>
          <h2 class="card-title">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(ag.bounty_title)} ↗</a>` : esc(ag.bounty_title)}</h2>
          <div class="warn-line">${esc((ag.error_text || "Error").slice(0, 180))}</div>
          <div class="card-actions">
            <span class="repo-tag">${esc(ag.provider_route || "")}</span>
            <button type="button" class="btn sm primary" data-solve-now="${esc(ag.bounty_id)}">Retry</button>
          </div>
        </article>
      `;
    })
    .join("");
  const blockedHtml = blocked
    .slice(0, 30)
    .map((b) => {
      const ag = (agents || []).find((a) => a.bounty_id === b.id && a.status === "completed");
      const href = safeUrl(b.url);
      const why = b.legit_reason || ag?.review_notes || b.chain_match || "Blocked by quality/policy gate";
      return `
        <article class="bounty-card failed">
          <div class="card-top">
            <div class="badges">${sourceBadge(b.source)}${currencyBadge(b)}${legitBadge(b)}<span class="pill rose">HIDDEN</span></div>
            <span class="repo-tag">${esc(b.company || b.source)}</span>
          </div>
          <h2 class="card-title">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(b.title)} ↗</a>` : esc(b.title)}</h2>
          <div class="warn-line">${esc(String(why).slice(0, 200))}</div>
        </article>
      `;
    })
    .join("");
  return failedHtml + blockedHtml;
}

function render() {
  if (!state) return;
  const {
    config,
    scanner,
    counts,
    bounties,
    agents,
    ledger,
    logs,
    wallet_tracker,
    payment_alerts,
    earnings_pipeline,
    strategy_memory,
    knowledge_base,
    knowledge_total_core,
    obscura_installed,
  } = state;
  const ep = earnings_pipeline || {};

  // Payment / Activation arrival banner
  const alertBanner = document.getElementById("payment-alert-banner");
  const alertText = document.getElementById("payment-alert-text");
  if (alertBanner && alertText) {
    const alerts = Array.isArray(payment_alerts) ? payment_alerts : [];
    const activatedList = (bounties || []).filter((b) => String(b.competition_note || "").startsWith("ACTIVATED FOR YOU"));
    const mergedList = (bounties || []).filter((b) => String(b.pr_review_status || "") === "MERGED" && b.status !== "paid");
    const bannerParts = [];
    for (const a of alerts.slice(0, 3)) {
      bannerParts.push(`VERIFIED PAYMENT +${esc(a.delta)} ${esc(a.symbol)} (${esc(a.network)})`);
    }
    for (const m of mergedList.slice(0, 2)) {
      bannerParts.push(`PR MERGED — CLAIM PAYOUT: ${esc(String(m.title || "").slice(0, 48))}`);
    }
    for (const act of activatedList.slice(0, 2)) {
      bannerParts.push(`ACTIVATED FOR YOU: ${esc(String(act.title || "").slice(0, 48))}`);
    }
    if (bannerParts.length > 0) {
      alertText.innerHTML = bannerParts.join(" · ");
      alertBanner.classList.remove("hidden");
    } else {
      alertBanner.classList.add("hidden");
    }
  }

  // Top bar controls
  const active = scanner.auto_enabled && scanner.auto_spawn_enabled;
  const autoBtn = document.getElementById("btn-autopilot-toggle");
  const autoDot = document.getElementById("autopilot-dot");
  const autoText = document.getElementById("autopilot-text");
  if (scanner.scanning || scanner.solving_batch) {
    autoBtn.className = "pill blue clickable";
    autoDot.className = "dot pulse";
    autoText.textContent = scanner.solving_batch ? "Solving..." : "Scanning...";
  } else if (active) {
    autoBtn.className = "pill green clickable";
    autoDot.className = "dot pulse";
    autoText.textContent = `Auto ON (${scanner.auto_spawned_count})`;
  } else {
    autoBtn.className = "pill clickable";
    autoDot.className = "dot paused";
    autoText.textContent = "Auto OFF";
  }

  const autoPrBtn = document.getElementById("btn-autopr-toggle");
  const autoPrTxt = document.getElementById("autopr-text");
  if (autoPrBtn && autoPrTxt) {
    autoPrBtn.className = scanner.auto_submit_pr_enabled ? "pill violet clickable" : "pill clickable";
    autoPrTxt.textContent = scanner.auto_submit_pr_enabled
      ? `Auto-PR ≥${scanner.min_auto_pr_score || 85}: ON (${scanner.daily_prs_submitted || 0}/${fmtCap(scanner.daily_pr_cap)})`
      : "Auto-PR: OFF";
  }

  const autoClaimBtn = document.getElementById("btn-autoclaim-toggle");
  const autoClaimTxt = document.getElementById("autoclaim-text");
  if (autoClaimBtn && autoClaimTxt) {
    autoClaimBtn.className = scanner.auto_claim_comment_enabled ? "pill blue clickable" : "pill clickable";
    autoClaimTxt.textContent = scanner.auto_claim_comment_enabled
      ? `Auto-Claim: ON (${scanner.daily_claims_posted || 0})`
      : "Auto-Claim: OFF";
  }

  const escBtn = document.getElementById("btn-escrow-toggle");
  const escTxt = document.getElementById("escrow-text");
  if (escBtn && escTxt) {
    const on = Boolean(scanner.escrow_only_mode);
    escBtn.className = `pill ${on ? "green" : "amber"} clickable`;
    escTxt.textContent = on ? "Escrow-Only: ON" : "Escrow-Only: OFF";
  }

  const statusChip = document.getElementById("live-status-line");
  if (statusChip) {
    const bits = [];
    if (scanner.solving_batch) bits.push("Solving batch");
    else if (scanner.scanning) bits.push("Scanning 10+ sources");
    else bits.push(active ? `Autonomous · ${scanner.interval_sec}s` : "Paused");
    if (scanner.last_scan_at) bits.push(scanner.last_scan_at.replace("T", " ").slice(11, 19) + " UTC");
    if (scanner.last_error) bits.push(`Err: ${scanner.last_error.slice(0, 36)}`);
    statusChip.textContent = bits.join(" · ");
  }

  const badgeEl = document.getElementById("intel-badges");
  if (badgeEl) {
    const items = [`<span class="pill green">8-Chain</span>`, `<span class="pill blue">CoinDCX INR</span>`];
    if (config.hexbrain_configured) items.push(`<span class="pill violet">HexBrain</span>`);
    if (obscura_installed) items.push(`<span class="pill blue">Obscura</span>`);
    items.push(`<span class="pill green">10-Gate Shield</span>`);
    badgeEl.innerHTML = items.join("");
  }

  renderWalletSummary(wallet_tracker);
  renderHumanActionCenter(state.needs_your_click, scanner);

  const actionByBounty = {};
  for (const act of state.needs_your_click || []) {
    if (act.bounty_id && !localDismissedActions.has(String(act.action_key || "")) && !actionByBounty[act.bounty_id]) {
      actionByBounty[act.bounty_id] = act;
    }
  }

  // Agent map
  const agentByBounty = {};
  for (const ag of agents || []) {
    if (!agentByBounty[ag.bounty_id] || (ag.status === "completed" && agentByBounty[ag.bounty_id].status !== "completed")) {
      agentByBounty[ag.bounty_id] = ag;
    }
  }
  const bountiesById = {};
  for (const b of bounties || []) bountiesById[b.id] = b;

  const claimableList = (bounties || []).filter((b) => isClaimableCard(b, agentByBounty[b.id]));
  const inrList = (bounties || []).filter(
    (b) => String(b.currency || "").toUpperCase() === "INR" && !["FAKE_OR_MIRROR"].includes(String(b.legit_status || ""))
  );
  const usdInrList = (bounties || []).filter(
    (b) => b.chain_match === "usd_inr_rail" && !["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || ""))
  );
  const cryptoList = (bounties || []).filter(
    (b) =>
      String(b.currency || "").toUpperCase() !== "INR" &&
      (b.chain_match === "matched" || b.chain_match === "check") &&
      !["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || ""))
  );
  const hiddenCount =
    (agents || []).filter((a) => a.status === "failed").length +
    (bounties || []).filter(
      (b) =>
        !["submitted", "paid"].includes(b.status) &&
        (b.legit_status === "FAKE_OR_MIRROR" ||
          b.legit_status === "CROWDED" ||
          (b.status === "ready_for_review" && !isClaimableCard(b, agentByBounty[b.id])))
    ).length;

  // KPIs — 100% REAL VERIFIED NUMBERS ONLY
  document.getElementById("kpi-earned").textContent = fmtInr(ep.total_verified_earned_inr ?? ledger.total_earnings_inr ?? 0);
  document.getElementById("kpi-earned-split").textContent = `On-Chain ${fmtInr(ep.verified_onchain_ledger_inr)} · UPI ${fmtInr(ep.verified_upi_ledger_inr)}`;
  document.getElementById("kpi-onchain-live").textContent = fmtInr(ep.verified_onchain_live_inr || 0);
  document.getElementById("kpi-chains-sub").textContent = `${ep.chains_synced || 0}/${ep.chains_total || 8} chains live`;
  document.getElementById("kpi-ready").textContent = `${counts.tracked_prs || 0} PRs · ${claimableList.length}`;
  document.getElementById("kpi-prs-sub").textContent = `Pipeline ≈ ${fmtInr((ep.active_prs_pipeline_inr || 0) + (ep.ready_solutions_pipeline_inr || 0))}`;
  document.getElementById("kpi-found").textContent = String(counts.total || 0);
  document.getElementById("kpi-matched-sub").textContent = `${inrList.length} INR · ${cryptoList.length} Crypto · ${counts.working || 0} solving`;

  // Filter pill labels
  const pillLabels = {
    solved: `Claimable & PRs (${claimableList.length})`,
    inr: `INR Cash (${inrList.length})`,
    usd_inr: `USD→INR (${usdInrList.length})`,
    matched: `Crypto (${cryptoList.length})`,
    working: `Solving (${counts.working || 0})`,
    highwin: "High Win",
    all: `All (${counts.total || 0})`,
    failed: `Hidden (${hiddenCount})`,
  };
  document.querySelectorAll(".filter-pill").forEach((pill) => {
    const v = pill.dataset.view || "solved";
    pill.textContent = pillLabels[v] || v;
    pill.classList.toggle("active", v === activeView);
  });

  // Render bounty feed
  const feed = document.getElementById("approval-feed");
  if (activeView === "failed") {
    feed.innerHTML = renderFailedAgents(agents, bounties, bountiesById);
  } else {
    let filtered = bounties || [];
    if (activeView === "solved") filtered = claimableList;
    else if (activeView === "inr") filtered = inrList;
    else if (activeView === "usd_inr") filtered = usdInrList;
    else if (activeView === "matched") filtered = cryptoList;
    else if (activeView === "working") filtered = filtered.filter((b) => b.status === "working");
    else if (activeView === "highwin") filtered = filtered.filter((b) => Number(b.win_score || 0) >= 75 && !["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || "")));
    else if (activeView === "all") filtered = filtered.filter((b) => !["FAKE_OR_MIRROR"].includes(String(b.legit_status || "")));

    if (activeSource && activeSource !== "all") {
      filtered = filtered.filter((b) =>
        activeSource === "custom" ? b.source === "custom" || String(b.source || "").startsWith("rss:") : b.source === activeSource
      );
    }

    if (bountyQuery) {
      const q = bountyQuery.toLowerCase();
      filtered = filtered.filter(
        (b) =>
          String(b.title || "").toLowerCase().includes(q) ||
          String(b.company || "").toLowerCase().includes(q) ||
          String(b.url || "").toLowerCase().includes(q) ||
          String(b.currency || "").toLowerCase().includes(q) ||
          String(b.network || "").toLowerCase().includes(q) ||
          String(b.source || "").toLowerCase().includes(q)
      );
    }

    const visible = filtered.slice(0, 70);
    if (!visible.length) {
      if (activeView === "working") {
        const escMode = Boolean(state?.scanner?.escrow_only_mode);
        const livePrs = (state?.submitted_prs || []).length;
        feed.innerHTML = `<div class="panel muted-text"><strong>0 actively coding right now</strong> — ${livePrs} live PR(s) are already submitted &amp; tracked. ${escMode ? "Escrow-Only mode is ON (solves fresh BountyHub / Algora / Opire escrowed drops). Click <strong>Scan All</strong> or turn <strong>Escrow-Only OFF</strong> in the top bar to also solve verified LIKELY_LEGIT GitHub bounties." : "Click <strong>Scan All</strong> or <strong>Solve Next</strong> to pull fresh bounties."}</div>`;
      } else {
        feed.innerHTML = `<div class="panel muted-text">No bounties match this filter. Click <strong>Scan All</strong> or switch tabs.</div>`;
      }
    } else {
      feed.innerHTML = visible
        .map((b) => {
          const ag = agentByBounty[b.id];
          const cur = (b.currency || "USD").toUpperCase();
          const claimAddr = claimAddressFor(b, config);
          const href = safeUrl(b.url);
          const winScore = Number(b.win_score || 50);
          const winCls = winScore >= 75 ? "green" : winScore >= 55 ? "blue" : "";
          const score = Number(ag?.review_score || 0);
          const estInr = Number(b.estimated_inr || 0);
          const inrPill = estInr > 0 && cur !== "INR" ? `<span class="pill green">≈ ${fmtInr(estInr)}</span>` : "";
          const isClaimed = String(b.competition_note || "").startsWith("ASSIGNED to @");
          const isMerged = String(b.pr_review_status || "") === "MERGED" || String(b.competition_note || "").startsWith("PR MERGED");
          const isActivatedForYou = String(b.competition_note || "").startsWith("ACTIVATED FOR YOU");
          const isWaitingActivation = String(b.competition_note || "").startsWith("Waiting for activation");
          const acc = String(b.agent_access || "CHECK_RULES").toUpperCase();
          const restricted = acc === "NO_AI_POLICY" || acc === "HUMAN_ONLY";
          const humanAct = actionByBounty[b.id] || null;
          const cardCls =
            (humanAct ? "card-needs-human " : "") +
            (b.status === "ready_for_review" || b.status === "paid" || isMerged
              ? "ready"
              : b.status === "working"
              ? "working"
              : "");

          const warnBits = [];
          if (b.chain_match === "mismatch") warnBits.push(`Chain mismatch: ${b.network}`);
          if (isClaimed) warnBits.push(b.competition_note);
          if (restricted) warnBits.push(`${acc.replace("_", " ")} — manual submission only`);
          if (ag && ag.status === "completed" && !ag.syntax_ok) warnBits.push(ag.syntax_report || "Syntax / security check failed");
          const warnHtml = warnBits.length ? `<div class="warn-line">${esc(warnBits.join(" · "))}</div>` : "";

          const noteText = ag?.status === "completed" ? String(ag.review_notes || "").slice(0, 210) : "";
          const metaHtml = noteText ? `<div class="card-meta-note">${esc(noteText)}</div>` : "";
          const legitLine = b.legit_reason ? `<div class="legit-reason"><strong>Legit Check:</strong> ${esc(b.legit_reason)}</div>` : "";
          const stepsList = Array.isArray(b.manual_steps) ? b.manual_steps : [];
          const stepsOpen = openSteps.has(b.id);
          const isManualClaim = !ag?.repo_cloned || ["HUMAN_ONLY", "NO_AI_POLICY"].includes(acc);
          const isFakeOrMirror = String(b.legit_status || "").toUpperCase() === "FAKE_OR_MIRROR";
          const isBadFlagged = ["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || "").toUpperCase());
          const prOpenNote = /^PR #\d+ OPEN/i.test(String(b.competition_note || ""));

          let stepsHtml = "";
          if (stepsOpen) {
            if (isWaitingActivation) {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head"><span>&#10003; Waiting for owner reply</span><span class="pill amber">AUTO-WATCHING</span></div>
                <div class="legit-reason">Your agent checks every scan cycle and activates automatically when the maintainer replies YES.</div>
                <div class="claim-safety-note">${esc(claimSafetyNote(b, claimAddr))}</div>
              </div>`;
            } else if (isMerged) {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head"><span>&#10003; PR Merged — Ready to Claim Payout!</span><span class="pill green">CLAIM NOW</span></div>
                <div class="legit-reason">Your PR was merged upstream. Claim <strong>${esc(b.budget_text || cur)}</strong> (${estInr > 0 ? fmtInr(estInr) : ""}) and settle into INR.</div>
                <div class="claim-safety-note">${esc(claimSafetyNote(b, claimAddr))}</div>
              </div>`;
            } else if (b.status === "submitted" && prOpenNote && !isFakeOrMirror) {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head"><span>&#10003; PR Submitted — Live CI &amp; Merge Tracking</span><span class="pill violet">AUTO-TRACKING</span></div>
                <div class="legit-reason">${esc(b.competition_note || "Monitoring PR upstream...")}</div>
              </div>`;
            } else if (stepsList.length) {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head">
                  <span>${isFakeOrMirror ? "Not a real bounty — Skip:" : isBadFlagged ? "Crowded issue:" : isManualClaim ? "Exact Claim Steps:" : "How to Submit &amp; Claim:"}</span>
                  <span class="pill ${isFakeOrMirror ? "rose" : isBadFlagged ? "amber" : isManualClaim ? "amber" : "green"}">${isFakeOrMirror ? "SKIP" : isBadFlagged ? "CROWDED" : isManualClaim ? "MANUAL CLAIM" : "AUTO / 1-CLICK PR"}</span>
                </div>
                <ol>${stepsList.map((st) => `<li>${esc(st)}</li>`).join("")}</ol>
                ${isFakeOrMirror ? "" : `<div class="claim-safety-note">${esc(claimSafetyNote(b, claimAddr))}</div>`}
              </div>`;
            }
          }

          let actionsHtml = "";
          let confirmBoxHtml = "";
          let patchBoxHtml = "";
          if (ag && ag.status === "completed") {
            const isOpen = openPatches.has(ag.id);
            const isConfirmOpen = confirmSubmitOpen.has(ag.id);
            const hasRealPatch = Array.isArray(ag.files_created) && ag.files_created.includes("solution.patch");
            const prAllowed = Boolean(ag.repo_cloned && hasRealPatch && ag.syntax_ok && score >= 70 && !restricted);
            const prUrl = safeUrl(ag.pr_compare_url);
            const alreadySubmitted = prUrl && prUrl.includes("/pull/");
            const isSubmitting = submittingAgents.has(ag.id);
            const errText = submitErrors.get(ag.id) || "";
            const canCloseBadPr = alreadySubmitted && String(b.legit_status || "").toUpperCase() === "FAKE_OR_MIRROR";
            let blockReason = "Low Score";
            if (!hasRealPatch) blockReason = "No Patch";
            else if (!ag.syntax_ok) blockReason = "Syntax/Test";
            else if (restricted) blockReason = acc.replace("_", " ");
            else if (String(ag.review_notes || "").includes("Critic check failed")) blockReason = "Critic Offline";
            else if (score < 70) blockReason = `Critic ${score}/100`;

            const isSocialOrContent =
              b.source === "superteam_bounty" ||
              /\b(?:twitter|tweet|thread|x post|blog|article|copywriting|video script)\b/i.test(String(b.title || ""));
            const actHref = safeUrl(humanAct?.url) || href;
            const primaryBtn = alreadySubmitted
              ? `${humanAct ? `<a class="btn sm btn-blink ${humanAct.urgency === "critical" ? "emerald" : ""}" href="${esc(actHref)}" target="_blank" rel="noopener noreferrer" title="${esc(humanAct.reason)}">${esc(humanAct.cta)}</a>` : ""}<a class="btn sm violet" href="${esc(prUrl)}" target="_blank" rel="noopener noreferrer">PR Opened ↗</a>${canCloseBadPr ? `<button type="button" class="btn sm rose" data-close-pr="${esc(ag.id)}" ${isSubmitting ? "disabled" : ""}>Close PR</button>` : ""}`
              : prAllowed
              ? `<button type="button" class="btn sm emerald" data-open-submit="${esc(ag.id)}">Review &amp; Submit PR</button>`
              : ag.repo_cloned
              ? `<button type="button" class="btn sm" disabled title="${esc(ag.review_notes || blockReason)}">Blocked (${esc(blockReason)})</button>${!restricted ? `<button type="button" class="btn sm primary" data-solve-now="${esc(b.id)}">Re-Solve</button>` : ""}`
              : isSocialOrContent
              ? `${actHref ? `<a class="btn sm ${humanAct ? "btn-blink" : "primary"}" href="${esc(actHref)}" target="_blank" rel="noopener noreferrer">Open Bounty ↗</a>` : ""}<button type="button" class="btn sm emerald" data-open-x="${esc(ag.id)}">${openXThreads.has(ag.id) ? "Hide X Helper" : "Post in X ↗"}</button><button type="button" class="btn sm" data-copy-post="${esc(ag.id)}">Copy Post</button>`
              : `${actHref ? `<a class="btn sm ${humanAct ? "btn-blink" : "primary"}" href="${esc(actHref)}" target="_blank" rel="noopener noreferrer">Open Portal ↗</a>` : ""}<button type="button" class="btn sm primary" data-copy-kit="${esc(ag.id)}">Copy Kit</button>${!restricted ? `<button type="button" class="btn sm" data-solve-now="${esc(b.id)}">Re-Solve</button>` : ""}`;

            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)} · ${score}/100 · ${esc(ag.provider_route || "AI")}</span>
                <div class="action-group">
                  ${primaryBtn}
                  <button type="button" class="btn sm" data-toggle-steps="${esc(b.id)}">${stepsOpen ? "Hide Steps ▴" : "How to Claim ▾"}</button>
                  <button type="button" class="btn sm" data-check-legit="${esc(b.id)}">Check</button>
                  <button type="button" class="btn sm" data-toggle-patch="${esc(ag.id)}">${isOpen ? "Hide" : "Patch"}</button>
                  <a class="btn sm" href="/api/agents/${esc(ag.id)}/zip" target="_blank" rel="noopener noreferrer">ZIP</a>
                  ${claimAddr ? `<button type="button" class="btn sm" data-copy-addr="${esc(claimAddr)}" data-copy-cur="${esc(cur)}">Copy ${esc(cur)}</button>` : ""}
                  ${cur === "INR" ? `<a class="btn sm amber" href="/api/bounties/${esc(b.id)}/invoice" target="_blank" rel="noopener noreferrer">QR</a>` : ""}
                  <button type="button" class="btn sm" data-paid-id="${esc(b.id)}">Paid ₹</button>
                </div>
              </div>
            `;
            confirmBoxHtml = isConfirmOpen
              ? `
                <div class="confirm-strip">
                  <span>Auto-verifies live legitimacy, then submits PR to <strong>${esc(b.company || "repo")}</strong>:</span>
                  <div class="action-group">
                    <button type="button" class="btn sm emerald" data-confirm-submit="${esc(ag.id)}" ${isSubmitting ? "disabled" : ""}>${isSubmitting ? "Submitting..." : "Confirm &amp; Submit PR"}</button>
                    <button type="button" class="btn sm" data-oneclick-pr="${esc(ag.id)}" ${isSubmitting ? "disabled" : ""}>Open on GitHub</button>
                    <button type="button" class="btn sm" data-cancel-submit="${esc(ag.id)}" ${isSubmitting ? "disabled" : ""}>Cancel</button>
                  </div>
                </div>
                ${errText ? `<div class="warn-line">${esc(errText)}</div>` : ""}
              `
              : errText
              ? `<div class="warn-line">${esc(errText)}</div>`
              : "";
            patchBoxHtml = `${renderXDrawerHtml(ag.id, href)}<pre id="patch-box-${esc(ag.id)}" class="inline-patch ${isOpen ? "" : "hidden"}">Loading...</pre>`;
          } else if (b.status === "working") {
            actionsHtml = `<div class="card-actions"><span class="repo-tag">${esc(b.company || b.source)} · frontier agent solving...</span></div>`;
          } else {
            const canClaimCmd = (b.source === "opire_bounty" || String(b.description || "").toLowerCase().includes("algora.io")) && !b.claim_commented && !restricted;
            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)}${b.competition_note ? " · " + esc(b.competition_note.slice(0, 56)) : ""}</span>
                <div class="action-group">
                  <button type="button" class="btn sm" data-check-legit="${esc(b.id)}">Check</button>
                  ${canClaimCmd ? `<button type="button" class="btn sm violet" data-claim-cmd="${esc(b.id)}">Post /try</button>` : ""}
                  <button type="button" class="btn sm" data-toggle-steps="${esc(b.id)}">${stepsOpen ? "Hide ▴" : "Steps ▾"}</button>
                  ${isWaitingActivation ? `<button type="button" class="btn sm" disabled>Waiting Reply</button>` : `<button type="button" class="btn sm ${isActivatedForYou ? "emerald" : "primary"}" data-solve-now="${esc(b.id)}">${ag?.status === "failed" ? "Retry" : isActivatedForYou ? "Solve Now" : "Solve"}</button>`}
                  ${href ? `<a class="btn sm" href="${esc(href)}" target="_blank" rel="noopener noreferrer">Open ↗</a>` : ""}
                </div>
              </div>
            `;
          }

          return `
            <article class="bounty-card ${cardCls}">
              <div class="card-top">
                <div class="badges">
                  ${sourceBadge(b.source)}
                  ${currencyBadge(b)}
                  ${legitBadge(b)}
                  <span class="pill green">${esc(b.budget_text || "Paid")}</span>
                  ${inrPill}
                  <span class="pill ${winCls}">Win ${winScore}%</span>
                  ${humanAct ? `<span class="pill blink-pill">&#9889; YOUR CLICK: ${esc(humanAct.kind)}</span>` : ""}
                  ${ciPill(b.pr_ci_status)}
                  ${isClaimed ? `<span class="pill rose">CLAIMED</span>` : ""}
                  ${isActivatedForYou ? `<span class="pill green">ACTIVATED!</span>` : ""}
                  ${isWaitingActivation ? `<span class="pill amber">WAITING REPLY</span>` : ""}
                  ${isMerged ? `<span class="pill green">PR MERGED</span>` : ""}
                  ${restricted ? `<span class="pill amber">${esc(acc.replace("_", " "))}</span>` : ""}
                  ${ag?.status === "completed" && Array.isArray(ag.files_created) && ag.files_created.includes("solution.patch") && ag.syntax_ok && score >= 70 && !restricted ? `<span class="pill green">VERIFIED</span>` : ""}
                </div>
                ${statusPill(b.status)}
              </div>
              <div class="card-click-head" data-toggle-steps="${esc(b.id)}" title="Click to toggle claim steps">
                <h2 class="card-title">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(b.title)} ↗</a>` : esc(b.title)}</h2>
              </div>
              ${warnHtml}
              ${legitLine}
              ${metaHtml}
              ${actionsHtml}
              ${confirmBoxHtml}
              ${stepsHtml}
              ${patchBoxHtml}
            </article>
          `;
        })
        .join("");
    }
  }

  // Re-open patch boxes
  openPatches.forEach((agId) => {
    const box = document.getElementById(`patch-box-${agId}`);
    if (box) loadInlinePatch(agId, box);
  });

  // Dynamic card listeners
  feed.querySelectorAll("[data-toggle-steps]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      if (e.target && e.target.closest && e.target.closest("a")) return;
      const bid = btn.dataset.toggleSteps || "";
      if (openSteps.has(bid)) {
        openSteps.delete(bid);
        render();
        return;
      }
      const b = bountiesById[bid];
      if (!b || !Array.isArray(b.manual_steps) || !b.manual_steps.length) {
        btn.disabled = true;
        btn.textContent = "Checking...";
        try {
          await api(`/api/bounties/${encodeURIComponent(bid)}/verify`, { method: "POST" });
          openSteps.add(bid);
          await refresh();
        } catch (err) {
          toast(`Verify error: ${err.message}`);
          btn.disabled = false;
        }
        return;
      }
      openSteps.add(bid);
      render();
    });
  });

  feed.querySelectorAll("[data-check-legit]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const bid = btn.dataset.checkLegit || "";
      btn.disabled = true;
      btn.textContent = "...";
      try {
        const res = await api(`/api/bounties/${encodeURIComponent(bid)}/verify`, { method: "POST" });
        toast(`${res.verdict.legit_status}: ${res.verdict.legit_reason}`, 5000);
        openSteps.add(bid);
        await refresh();
      } catch (err) {
        toast(`Check error: ${err.message}`);
        btn.disabled = false;
        btn.textContent = "Check";
      }
    });
  });

  feed.querySelectorAll("[data-claim-cmd]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const bid = btn.dataset.claimCmd || "";
      btn.disabled = true;
      btn.textContent = "Posting...";
      try {
        const res = await api(`/api/bounties/${encodeURIComponent(bid)}/claim-comment`, { method: "POST" });
        toast(res.claimed ? `Posted '${res.comment}' on GitHub!` : `Skipped: ${res.reason}`);
        await refresh();
      } catch (err) {
        toast(`Claim error: ${err.message}`);
        btn.disabled = false;
        btn.textContent = "Post /try";
      }
    });
  });

  feed.querySelectorAll("[data-toggle-patch]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const agId = btn.dataset.togglePatch || "";
      const box = document.getElementById(`patch-box-${agId}`);
      if (!box) return;
      if (openPatches.has(agId)) {
        openPatches.delete(agId);
        box.classList.add("hidden");
        btn.textContent = "Patch";
      } else {
        openPatches.add(agId);
        box.classList.remove("hidden");
        btn.textContent = "Hide";
        loadInlinePatch(agId, box);
      }
    });
  });

  feed.querySelectorAll("[data-open-submit]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const agId = btn.dataset.openSubmit || "";
      confirmSubmitOpen.add(agId);
      openPatches.add(agId);
      render();
    });
  });

  feed.querySelectorAll("[data-cancel-submit]").forEach((btn) => {
    btn.addEventListener("click", () => {
      confirmSubmitOpen.delete(btn.dataset.cancelSubmit || "");
      render();
    });
  });

  feed.querySelectorAll("[data-confirm-submit]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const agId = btn.dataset.confirmSubmit || "";
      submittingAgents.add(agId);
      submitErrors.delete(agId);
      render();
      try {
        const res = await api(`/api/agents/${encodeURIComponent(agId)}/submit-pr`, {
          method: "POST",
          body: JSON.stringify({ confirm_reviewed: true }),
        });
        if (res.claim_message) await navigator.clipboard.writeText(res.claim_message).catch(() => {});
        confirmSubmitOpen.delete(agId);
        submitErrors.delete(agId);
        toast("PR submitted! Claim message copied.", 5500);
        await refresh();
      } catch (err) {
        submitErrors.set(agId, `PR error: ${err.message}`);
        toast(`Cancelled: ${err.message}`, 7000);
        await refresh();
      } finally {
        submittingAgents.delete(agId);
        render();
      }
    });
  });

  feed.querySelectorAll("[data-close-pr]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const agId = btn.dataset.closePr || "";
      submittingAgents.add(agId);
      submitErrors.delete(agId);
      render();
      try {
        const res = await api(`/api/agents/${encodeURIComponent(agId)}/close-pr`, { method: "POST" });
        openPatches.delete(agId);
        confirmSubmitOpen.delete(agId);
        toast(res.already_closed ? "PR already closed — removed." : "PR closed on GitHub & removed!", 5500);
        await refresh();
      } catch (err) {
        submitErrors.set(agId, `Close PR error: ${err.message}`);
        toast(`Error: ${err.message}`, 6000);
      } finally {
        submittingAgents.delete(agId);
        render();
      }
    });
  });

  feed.querySelectorAll("[data-oneclick-pr]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const agId = btn.dataset.oneclickPr || "";
      submittingAgents.add(agId);
      submitErrors.delete(agId);
      render();
      try {
        const res = await api(`/api/agents/${encodeURIComponent(agId)}/prepare-pr`, { method: "POST" });
        if (res.claim_message) await navigator.clipboard.writeText(res.claim_message).catch(() => {});
        confirmSubmitOpen.delete(agId);
        const prHref = safeUrl(res.pr_compare_url);
        if (prHref) window.open(prHref, "_blank", "noopener,noreferrer");
        toast("Branch pushed + claim copied.", 5000);
        await refresh();
      } catch (err) {
        submitErrors.set(agId, `PR error: ${err.message}`);
        toast(`Cancelled: ${err.message}`, 7000);
        await refresh();
      } finally {
        submittingAgents.delete(agId);
        render();
      }
    });
  });

  feed.querySelectorAll("[data-open-x]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const agId = btn.dataset.openX || "";
      if (openXThreads.has(agId)) {
        openXThreads.delete(agId);
        render();
        return;
      }
      openXThreads.add(agId);
      if (!xThreadCache.has(agId)) {
        render();
        try {
          const res = await fetch(`/api/agents/${encodeURIComponent(agId)}/solution`);
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          xThreadCache.set(agId, splitIntoTweets(await res.text()));
        } catch (err) {
          toast(`Thread load error: ${err.message}`);
          xThreadCache.set(agId, []);
        }
      }
      render();
    });
  });

  feed.querySelectorAll("[data-close-x]").forEach((btn) => {
    btn.addEventListener("click", () => {
      openXThreads.delete(btn.dataset.closeX || "");
      render();
    });
  });

  feed.querySelectorAll("[data-copy-tweet-ag]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const agId = btn.dataset.copyTweetAg || "";
        const idx = Number(btn.dataset.copyTweetIdx || 0);
        const list = xThreadCache.get(agId) || [];
        if (list[idx]) await copyText(list[idx], `Tweet ${idx + 1}/${list.length}`);
      } catch (err) {
        toast(`Copy error: ${err.message}`);
      }
    });
  });

  feed.querySelectorAll("[data-mark-x-ag]").forEach((link) => {
    link.addEventListener("click", () => {
      const agId = link.dataset.markXAg || "";
      const idx = Number(link.dataset.markXIdx || 0);
      const meta = loadXMeta(agId);
      if (!meta.posted.includes(idx)) {
        meta.posted.push(idx);
        saveXMeta(agId, meta);
        setTimeout(() => render(), 300);
      }
    });
  });

  feed.querySelectorAll("[data-toggle-x-posted]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const agId = btn.dataset.toggleXPosted || "";
      const idx = Number(btn.dataset.toggleXIdx || 0);
      const meta = loadXMeta(agId);
      const pos = meta.posted.indexOf(idx);
      if (pos >= 0) meta.posted.splice(pos, 1);
      else meta.posted.push(idx);
      saveXMeta(agId, meta);
      render();
    });
  });

  feed.querySelectorAll("[data-x-url-input]").forEach((inp) => {
    inp.addEventListener("input", () => {
      const agId = inp.dataset.xUrlInput || "";
      const meta = loadXMeta(agId);
      meta.url = String(inp.value || "").trim();
      saveXMeta(agId, meta);
      xVerifyStatus.delete(agId);
    });
    inp.addEventListener("blur", () => {
      if (extractTweetId(inp.value)) render();
    });
  });

  feed.querySelectorAll("[data-verify-x]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const agId = btn.dataset.verifyX || "";
      const meta = loadXMeta(agId);
      if (!meta.url) return toast("Paste your Tweet 1 URL first");
      btn.disabled = true;
      btn.textContent = "Checking...";
      try {
        const res = await api(`/api/x/verify?url=${encodeURIComponent(meta.url)}`);
        xVerifyStatus.set(agId, res);
        if (res.live) {
          meta.url = res.url;
          saveXMeta(agId, meta);
          toast(`LIVE! Verified on X (@${res.author_name})`, 5000);
        } else {
          toast(`Not live: ${res.error || "Check link"}`, 5000);
        }
        render();
      } catch (err) {
        toast(`Verify error: ${err.message}`, 5000);
        btn.disabled = false;
        btn.textContent = "Check if Live";
      }
    });
  });

  feed.querySelectorAll("[data-copy-x-link]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const agId = btn.dataset.copyXLink || "";
      const meta = loadXMeta(agId);
      if (!meta.url) return toast("Paste your Tweet 1 URL first");
      copyText(meta.url.split("?", 1)[0], "Tweet 1 thread link");
    });
  });

  feed.querySelectorAll("[data-copy-post]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await fetch(`/api/agents/${encodeURIComponent(btn.dataset.copyPost || "")}/solution`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await copyText(await res.text(), "Ready-to-post draft");
      } catch (err) {
        toast(`Error: ${err.message}`);
      }
    });
  });

  feed.querySelectorAll("[data-copy-kit]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await fetch(`/api/agents/${encodeURIComponent(btn.dataset.copyKit || "")}/submit-kit`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await copyText(await res.text(), "Paste-ready Portal Submit Kit");
      } catch (err) {
        toast(`Copy Kit error: ${err.message}`);
      }
    });
  });

  feed.querySelectorAll("[data-copy-claim]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await fetch(`/api/agents/${encodeURIComponent(btn.dataset.copyClaim || "")}/claim-message`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await copyText(await res.text(), "Claim message");
      } catch (err) {
        toast(`Error: ${err.message}`);
      }
    });
  });

  feed.querySelectorAll("[data-solve-now]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "Running...";
      try {
        const res = await api(`/api/agents/spawn/${encodeURIComponent(btn.dataset.solveNow || "")}`, {
          method: "POST",
          body: JSON.stringify({ task_mode: "coding", provider_override: "auto" }),
        });
        toast(res.skipped ? `Skipped: ${res.reason}` : `Done · Critic ${res.critic?.score ?? 0}/100`);
        await refresh();
      } catch (err) {
        toast(`Error: ${err.message}`, 4500);
        btn.disabled = false;
        btn.textContent = "Retry";
      }
    });
  });

  feed.querySelectorAll("[data-copy-addr]").forEach((btn) => {
    btn.addEventListener("click", () => copyText(btn.dataset.copyAddr || "", btn.dataset.copyCur || "address"));
  });

  feed.querySelectorAll("[data-paid-id]").forEach((btn) => {
    btn.addEventListener("click", () => promptMarkPaid(btn.dataset.paidId || ""));
  });

  // All-in-one 3-Engine Live Overview Strip + Right pane tabs
  renderEnginesOverview();
  renderEarningsTab();
  renderClientGigsTab();
  renderProductsTab();
  renderFailedTab();
  renderLogs(logs);
  renderSourcesAndModelsTab();

  // Evolution tab
  const kbItems = Array.isArray(knowledge_base) ? knowledge_base : [];
  const kbTotal = Number(knowledge_total_core || 12);
  const kbStatus = document.getElementById("kb-status-line");
  if (kbStatus) {
    kbStatus.textContent = config.hexbrain_configured
      ? `HexBrain Knowledge: ${kbItems.length}/${kbTotal} classes learned`
      : "HexBrain not configured in .env";
  }
  const kbBox = document.getElementById("knowledge-box");
  if (kbBox) {
    kbBox.innerHTML = kbItems.length
      ? kbItems
          .map(
            (k) => `
          <div class="intel-card">
            <div class="intel-title">
              <span>${esc(k.topic)}</span>
              <span class="pill violet">${esc(k.report_count)} reports</span>
            </div>
            <div class="intel-detail">${esc(k.summary)}</div>
            ${k.lesson ? `<div class="lesson-line">${esc(k.lesson)}</div>` : ""}
          </div>
        `
          )
          .join("")
      : `<div class="panel muted-text">Click <strong>Train Knowledge</strong> to sync defensive playbooks from HexBrain.</div>`;
  }

  const memBox = document.getElementById("memory-box");
  if (memBox) {
    const mem = strategy_memory || [];
    memBox.innerHTML = mem.length
      ? mem
          .map(
            (s) => `
          <div class="intel-card">
            <div class="intel-title">
              <span>${esc(s.archetype)} · ${esc(s.repo_lang)}</span>
              <span class="pill ${Number(s.best_score) >= 75 ? "green" : "amber"}">Best ${s.best_score}/100</span>
            </div>
            <div class="intel-detail">Winner: <strong>${esc(s.best_provider)}/${esc(s.best_model)}</strong> · Avg ${s.avg_score}/100 · ${s.runs} run(s)</div>
            ${s.last_lesson ? `<div class="lesson-line">Lesson: ${esc(s.last_lesson)}</div>` : ""}
          </div>
        `
          )
          .join("")
      : `<div class="panel muted-text">Evolved playbooks appear after the first completed run.</div>`;
  }
}

async function refresh() {
  const errEl = document.getElementById("conn-error");
  try {
    state = await api("/api/state");
    errEl?.classList.add("hidden");
    const activeEl = document.activeElement;
    const activeTag = String(activeEl?.tagName || "").toUpperCase();
    const formOpen =
      !document.getElementById("settings-modal")?.classList.contains("hidden") ||
      !document.getElementById("add-gig-form")?.classList.contains("hidden") ||
      !document.getElementById("outreach-setup-form")?.classList.contains("hidden") ||
      !document.getElementById("new-prod-form")?.classList.contains("hidden");
    if (
      hasRenderedOnce &&
      (busyActions > 0 ||
        formOpen ||
        ["INPUT", "TEXTAREA", "SELECT"].includes(activeTag))
    ) {
      return;
    }
    render();
    hasRenderedOnce = true;
  } catch (err) {
    if (errEl) {
      errEl.textContent = `Server offline (${err.message}). Start the app with: python run.py (or double-click start_autopilot.bat), then open http://127.0.0.1:8000`;
      errEl.classList.remove("hidden");
    }
  }
}

function openSettingsModal() {
  if (!state) {
    toast("Server is offline — run python run.py and open http://127.0.0.1:8000", 4500);
    return;
  }
  const c = state.config || {};
  const s = state.scanner || {};
  const setVal = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.value = val ?? "";
  };
  setVal("set-daily-cap", s.daily_pr_cap ?? 0);
  setVal("set-min-score", s.min_auto_pr_score ?? 85);
  setVal("set-interval", c.auto_scan_interval_sec ?? 300);
  setVal("set-upi", c.user_upi_id || "");
  setVal("set-usd-rail", c.usd_payout_rail || "stripe_connect");
  setVal("set-payee", c.user_payee_name || "");
  setVal("set-gmail", c.user_gmail_address || "");
  setVal("set-gumroad-mcp", c.gumroad_mcp_url || "https://gumroad.com/antigravity/v1/mcp");
  setVal("set-gumroad-token", "");
  setVal("set-skills", c.user_skills_csv || "");
  setVal("set-evm", c.coindcx_usdc_erc20 || c.coindcx_eth_erc20 || "");
  setVal("set-base", c.coindcx_usdc_base || "");
  setVal("set-arb", c.coindcx_usdc_arbitrum || "");
  setVal("set-sol", c.coindcx_sol_address || c.coindcx_usdc_solana || "");
  setVal("set-btc", c.coindcx_btc_address || "");
  setVal("set-trx", c.coindcx_usdt_trc20 || "");
  document.getElementById("settings-modal")?.classList.remove("hidden");
}

// Static bindings
document.querySelectorAll(".filter-pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    activeView = pill.dataset.view || "solved";
    render();
  });
});

document.getElementById("source-filter")?.addEventListener("change", (e) => {
  activeSource = String(e.target.value || "all");
  render();
});

document.querySelectorAll(".engine-tab").forEach((btn) => {
  btn.addEventListener("click", () => setEngineMode(btn.dataset.engineMode || "all"));
});

document.getElementById("btn-outreach-autosend")?.addEventListener("click", async () => {
  try {
    const next = !state?.scanner?.outreach_auto_send_enabled;
    await api("/api/autopilot/config", {
      method: "POST",
      body: JSON.stringify({ outreach_auto_send_enabled: next }),
    });
    toast(next ? "Autonomous Anonymous Outreach Auto-Send ON (uses separate SMTP mailbox only)" : "Outreach Auto-Send OFF (manual confirm)");
    await refresh();
  } catch (err) {
    toast(`Toggle error: ${err.message}`, 4500);
  }
});

document.getElementById("btn-sync-replies")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Checking...";
  try {
    const res = await api("/api/outreach/sync-replies", { method: "POST" });
    if (res.checked) {
      toast(`Checked ${res.messages_scanned || 0} inbox message(s) · ${res.new_replies || 0} new client reply(s)!`, 4500);
    } else {
      toast(res.reason || res.error || "Configure separate outreach mailbox first", 5000);
    }
    await refresh();
  } catch (err) {
    toast(`Reply sync error: ${err.message}`, 4500);
  } finally {
    btn.disabled = false;
    btn.textContent = "Check Replies";
  }
});

document.getElementById("btn-toggle-outreach-setup")?.addEventListener("click", () => {
  const form = document.getElementById("outreach-setup-form");
  if (!form) return;
  const opening = form.classList.contains("hidden");
  if (opening && state?.config) {
    const c = state.config;
    const sv = (id, v) => { const el = document.getElementById(id); if (el) el.value = v ?? ""; };
    sv("out-brand", c.outreach_brand_name || "DevCraft Studio");
    sv("out-from", c.outreach_from_email || "");
    sv("out-smtp-host", c.outreach_smtp_host || "smtp.gmail.com");
    sv("out-smtp-port", c.outreach_smtp_port || 587);
    sv("out-imap-host", c.outreach_imap_host || "imap.gmail.com");
    sv("out-smtp-pass", "");
    sv("out-daily-cap", c.outreach_daily_email_cap || 5);
    sv("out-netlify-tok", "");
    sv("out-cf-tok", "");
    sv("out-cf-proj", c.cloudflare_pages_project || "");
  }
  form.classList.toggle("hidden");
});

document.getElementById("outreach-setup-form")?.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const v = (id) => String(document.getElementById(id)?.value || "").trim();
  const fromEmail = v("out-from");
  if (fromEmail && state?.config?.user_gmail_address && fromEmail.toLowerCase() === state.config.user_gmail_address.toLowerCase()) {
    return toast("Blocked: Use a DIFFERENT separate outreach email, NOT your personal Gmail!", 5500);
  }
  try {
    await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        OUTREACH_BRAND_NAME: v("out-brand") || "DevCraft Studio",
        OUTREACH_FROM_EMAIL: fromEmail,
        OUTREACH_SMTP_HOST: v("out-smtp-host") || "smtp.gmail.com",
        OUTREACH_SMTP_PORT: v("out-smtp-port") || "587",
        OUTREACH_SMTP_USER: fromEmail,
        OUTREACH_SMTP_PASS: v("out-smtp-pass"),
        OUTREACH_IMAP_HOST: v("out-imap-host") || "imap.gmail.com",
        OUTREACH_IMAP_PORT: "993",
        OUTREACH_IMAP_USER: fromEmail,
        OUTREACH_IMAP_PASS: v("out-smtp-pass"),
        OUTREACH_DAILY_EMAIL_CAP: v("out-daily-cap") || "5",
        NETLIFY_AUTH_TOKEN: v("out-netlify-tok"),
        CLOUDFLARE_PAGES_TOKEN: v("out-cf-tok"),
        CLOUDFLARE_PAGES_PROJECT: v("out-cf-proj"),
      }),
    });
    document.getElementById("outreach-setup-form")?.classList.add("hidden");
    // Auto-enable Auto-Send & trigger immediate reply sync + send sweep when a valid separate mailbox is saved!
    if (fromEmail && (v("out-smtp-pass") || state?.config?.outreach_mailbox_configured)) {
      await api("/api/autopilot/config", { method: "POST", body: JSON.stringify({ outreach_auto_send_enabled: true }) });
      toast("Separate Mailbox saved! Auto-Send ON — starting autonomous send & IMAP reply sync...", 5500);
      await api("/api/outreach/sync-replies", { method: "POST" }).catch(() => {});
    } else {
      toast("Anonymous Outreach settings saved!");
    }
    await refresh();
  } catch (err) {
    toast(`Save error: ${err.message}`, 5000);
  }
});

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab || "earnings"));
});

document.getElementById("btn-escrow-toggle")?.addEventListener("click", async () => {
  try {
    const next = !state?.scanner?.escrow_only_mode;
    await api("/api/autopilot/config", {
      method: "POST",
      body: JSON.stringify({ escrow_only_mode: next }),
    });
    toast(next ? "Engine A Escrow-Only ON (Opire / BountyHub / Verified Escrow only)" : "Escrow-Only OFF (all GitHub code bounties)");
    await refresh();
  } catch (err) {
    toast(`Toggle error: ${err.message} (is python run.py running?)`, 4500);
  }
});

document.getElementById("btn-scan-gigs")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Scanning...";
  try {
    const res = await api("/api/freelance/scan", { method: "POST" });
    toast(`Found ${res.added || 0} new client gig(s) · prepared ${res.pitches_prepared || 0} pitch+demo!`);
    await refresh();
  } catch (err) {
    toast(`Gig scan error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Scan Gigs";
  }
});

document.getElementById("btn-toggle-add-gig")?.addEventListener("click", () => {
  document.getElementById("add-gig-form")?.classList.toggle("hidden");
});

document.getElementById("add-gig-form")?.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const btn = document.getElementById("btn-submit-gig");
  if (btn) { btn.disabled = true; btn.textContent = "Building Pitch & Demo..."; }
  try {
    const contactRaw = String(document.getElementById("gig-email")?.value || "").trim();
    const isEmail = contactRaw.includes("@") && !contactRaw.startsWith("http");
    await api("/api/freelance/add", {
      method: "POST",
      body: JSON.stringify({
        title: String(document.getElementById("gig-title")?.value || "").trim(),
        company: String(document.getElementById("gig-company")?.value || "").trim(),
        budget_text: String(document.getElementById("gig-budget")?.value || "").trim() || "Negotiable",
        contact_email: isEmail ? contactRaw : "",
        url: isEmail ? "" : contactRaw,
        description: String(document.getElementById("gig-desc")?.value || "").trim(),
      }),
    });
    document.getElementById("add-gig-form")?.reset();
    document.getElementById("add-gig-form")?.classList.add("hidden");
    toast("Client Pitch + Live Working Demo built & blinking at top!");
    await refresh();
  } catch (err) {
    toast(`Error: ${err.message}`, 4500);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Build Pitch & Demo"; }
  }
});

document.getElementById("btn-gumroad-autopub")?.addEventListener("click", async () => {
  try {
    const next = !state?.scanner?.auto_publish_gumroad_mcp;
    await api("/api/autopilot/config", {
      method: "POST",
      body: JSON.stringify({ auto_publish_gumroad_mcp: next }),
    });
    toast(next ? "Gumroad MCP Auto-Publish ON — drafts automatically go LIVE via MCP!" : "Gumroad MCP Auto-Publish OFF (draft-only mode)", 4500);
    await refresh();
  } catch (err) {
    toast(`Toggle error: ${err.message}`, 4500);
  }
});

document.getElementById("btn-productize-demos")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busyActions++;
  btn.disabled = true;
  btn.textContent = "Packaging & Uploading...";
  toast("White-labeling top built apps, verifying JS, and pushing Gumroad drafts via MCP...", 5000);
  try {
    const res = await api("/api/products/productize-batch?max_count=3", { method: "POST" });
    toast(`Productized ${res.created || 0} commercial app(s) & uploaded drafts with files to Gumroad!`, 5500);
    await refresh();
  } catch (err) {
    toast(`Productize error: ${err.message}`, 5000);
  } finally {
    busyActions = Math.max(0, busyActions - 1);
    btn.disabled = false;
    btn.textContent = "Auto-Sell Demos (+3)";
  }
});

document.getElementById("btn-publish-all-gumroad")?.addEventListener("click", async (e) => {
  if (!confirm("Attach all verified offline buyer files and PUBLISH every ready product LIVE for sale on Gumroad (USD -> INR bank payouts)?")) return;
  const btn = e.currentTarget;
  busyActions++;
  btn.disabled = true;
  btn.textContent = "Publishing Live...";
  try {
    const res = await api("/api/gumroad/publish-all", { method: "POST" });
    toast(`PUBLISHED ${res.published_count || 0} product(s) LIVE on Gumroad!`, 6000);
    await refresh();
  } catch (err) {
    toast(`Publish All error: ${err.message}`, 5500);
  } finally {
    busyActions = Math.max(0, busyActions - 1);
    btn.disabled = false;
  }
});

document.getElementById("btn-toggle-new-prod")?.addEventListener("click", () => {
  document.getElementById("new-prod-form")?.classList.toggle("hidden");
});

document.getElementById("new-prod-form")?.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const btn = document.getElementById("btn-submit-prod");
  if (btn) { btn.disabled = true; btn.textContent = "Building ZIP..."; }
  try {
    const inr = Number(document.getElementById("prod-price-inr")?.value || 299);
    await api("/api/products/generate", {
      method: "POST",
      body: JSON.stringify({
        name: String(document.getElementById("prod-name")?.value || "").trim(),
        idea: String(document.getElementById("prod-idea")?.value || "").trim(),
        price_inr: inr,
        price_usd: Math.max(5, Math.round(inr / 35)),
      }),
    });
    document.getElementById("new-prod-form")?.reset();
    document.getElementById("new-prod-form")?.classList.add("hidden");
    toast("New offline micro-product + ZIP + Gumroad copy built!");
    await refresh();
  } catch (err) {
    toast(`Product build error: ${err.message}`, 4500);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Build & Package ZIP"; }
  }
});

document.getElementById("btn-auto-heal-all")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Healing...";
  try {
    const res = await api("/api/bounties/auto-heal-all", { method: "POST" });
    toast(`Auto-Heal queued ${res.requeued || 0} failed coding bounty(s) at top priority!`);
    await refresh();
  } catch (err) {
    toast(`Auto-Heal error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Auto-Heal Top 3";
  }
});

document.querySelectorAll(".log-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    activeLogFilter = chip.dataset.logfilter || "all";
    document.querySelectorAll(".log-chip").forEach((c) => c.classList.toggle("active", c.dataset.logfilter === activeLogFilter));
    renderLogs(state?.logs || []);
  });
});

document.getElementById("bounty-search")?.addEventListener("input", (e) => {
  bountyQuery = String(e.target.value || "").trim();
  render();
});

document.getElementById("log-search")?.addEventListener("input", (e) => {
  logQuery = String(e.target.value || "").trim();
  renderLogs(state?.logs || []);
});

document.getElementById("btn-autoscroll")?.addEventListener("click", (e) => {
  pinLogTop = !pinLogTop;
  e.currentTarget.classList.toggle("active-toggle", pinLogTop);
  e.currentTarget.textContent = pinLogTop ? "Pin Top" : "Free Scroll";
});

document.getElementById("btn-copy-logs")?.addEventListener("click", () => {
  const rows = (state?.logs || []).filter(matchesLogFilter);
  const txt = rows.map((l) => `[${l.created_at}] [${l.level}] [${l.source}] ${l.message}`).join("\n");
  copyText(txt, `${rows.length} log line(s)`);
});

document.getElementById("btn-copy-upi")?.addEventListener("click", () => copyText(state?.config?.user_upi_id || "", "UPI"));
document.getElementById("btn-copy-evm")?.addEventListener("click", () => {
  const c = state?.config || {};
  copyText(c.coindcx_usdc_erc20 || c.coindcx_usdc_bsc || c.coindcx_eth_erc20 || "", "EVM address");
});
document.getElementById("btn-copy-sol")?.addEventListener("click", () => {
  const c = state?.config || {};
  copyText(c.coindcx_sol_address || c.coindcx_usdc_solana || "", "Solana address");
});
document.getElementById("btn-copy-btc")?.addEventListener("click", () => copyText(state?.config?.coindcx_btc_address || "", "BTC address"));
document.getElementById("btn-copy-trx")?.addEventListener("click", () => copyText(state?.config?.coindcx_usdt_trc20 || "", "TRON TRC-20 address"));

document.getElementById("btn-autopilot-toggle")?.addEventListener("click", async () => {
  try {
    const next = !(state?.scanner?.auto_enabled && state?.scanner?.auto_spawn_enabled);
    await api("/api/autopilot/config", {
      method: "POST",
      body: JSON.stringify({ auto_scan_enabled: next, auto_spawn_enabled: next }),
    });
    toast(next ? "Autonomous Engine ON" : "Autonomous Engine PAUSED");
    await refresh();
  } catch (err) {
    toast(`Autopilot toggle error: ${err.message}`, 4500);
  }
});

document.getElementById("btn-autopr-toggle")?.addEventListener("click", async () => {
  try {
    const next = !state?.scanner?.auto_submit_pr_enabled;
    await api("/api/autopilot/config", {
      method: "POST",
      body: JSON.stringify({ auto_submit_pr_enabled: next }),
    });
    toast(next ? "10-Gate Auto-Submit PR ON" : "Auto-Submit PR OFF (manual confirm)");
    await refresh();
  } catch (err) {
    toast(`Auto-PR toggle error: ${err.message}`, 4500);
  }
});

document.getElementById("btn-autoclaim-toggle")?.addEventListener("click", async () => {
  try {
    const next = !state?.scanner?.auto_claim_comment_enabled;
    await api("/api/autopilot/config", {
      method: "POST",
      body: JSON.stringify({ auto_claim_comment_enabled: next }),
    });
    toast(next ? "Auto-Claim (/attempt & /try) ON" : "Auto-Claim OFF");
    await refresh();
  } catch (err) {
    toast(`Auto-Claim toggle error: ${err.message}`, 4500);
  }
});

document.getElementById("btn-scan-now")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Scanning...";
  try {
    const res = await api("/api/scanner/scan-now", { method: "POST" });
    toast(`Scanned ${res.fetched_total || 0} live bounties (${res.newly_added || 0} new)!`, 4500);
    await refresh();
  } catch (err) {
    toast(`Scan error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Scan All";
  }
});

document.getElementById("btn-next-batch")?.addEventListener("click", async () => {
  try {
    await api("/api/autopilot/run-batch", { method: "POST" });
    toast("Solving next 3 fast-win bounties in parallel...");
    await refresh();
  } catch (err) {
    toast(`Solve batch error: ${err.message}`, 4500);
  }
});

document.getElementById("btn-dismiss-alerts")?.addEventListener("click", async () => {
  try {
    await api("/api/alerts/dismiss", { method: "POST" });
    await refresh();
  } catch (err) {
    toast(`Alert error: ${err.message}`);
  }
});

document.getElementById("btn-sync-tracker")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Syncing...";
  try {
    const res = await api("/api/tracker/sync", { method: "POST" });
    const chains = res.wallet?.chains_synced ?? 0;
    const prs = res.upstream?.prs_tracked ?? 0;
    const grSales = res.gumroad?.total_sales_count ?? 0;
    const rep = res.outreach_replies?.new_replies ?? 0;
    toast(`Synced ${chains}/8 chains · ${prs} PRs · ${grSales} Gumroad sales · ${rep} new client replies!`, 4500);
    await refresh();
  } catch (err) {
    toast(`Sync error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Sync All";
  }
});

document.getElementById("btn-check-providers")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Checking...";
  try {
    providerHealth = await api("/api/providers/health");
    renderSourcesAndModelsTab();
    toast("Provider health updated");
  } catch (err) {
    toast(`Health error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Check Providers";
  }
});

document.getElementById("feed-add-form")?.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const name = String(document.getElementById("feed-name")?.value || "").trim();
  const url = String(document.getElementById("feed-url")?.value || "").trim();
  if (!name || !url) return;
  try {
    await api("/api/feeds", { method: "POST", body: JSON.stringify({ name, url }) });
    document.getElementById("feed-name").value = "";
    document.getElementById("feed-url").value = "";
    toast(`Added feed '${name}'`);
    await refresh();
  } catch (err) {
    toast(`Feed error: ${err.message}`);
  }
});

document.getElementById("btn-train-kb")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Training...";
  try {
    const res = await api("/api/hexbrain/train?limit=4", { method: "POST" });
    toast(`Learned ${res.synced} playbook(s) (${res.total_learned} total)!`, 4500);
    await refresh();
  } catch (err) {
    toast(`Train error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Train Knowledge";
  }
});

document.getElementById("btn-open-settings")?.addEventListener("click", openSettingsModal);
document.getElementById("btn-notify-toggle")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  if (!("Notification" in window)) {
    return toast("Browser notifications not supported here.");
  }
  try {
    if (!desktopAlertsEnabled) {
      const perm = await Notification.requestPermission();
      if (perm !== "granted") return toast("Notification permission denied by browser.");
      desktopAlertsEnabled = true;
      btn.classList.add("active-toggle");
      btn.textContent = "🔔 Alerts ON";
      toast("Desktop popup alerts ON — you'll be pinged whenever 1 click is needed!");
    } else {
      desktopAlertsEnabled = false;
      btn.classList.remove("active-toggle");
      btn.textContent = "🔔 Alerts";
      toast("Desktop alerts OFF");
    }
  } catch (err) {
    toast(`Alerts error: ${err.message}`);
  }
});
document.getElementById("btn-close-settings")?.addEventListener("click", () => {
  document.getElementById("settings-modal")?.classList.add("hidden");
  render();
});

document.getElementById("settings-form")?.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const v = (id) => String(document.getElementById(id)?.value || "").trim();
  try {
    await api("/api/autopilot/config", {
      method: "POST",
      body: JSON.stringify({
        daily_pr_cap: v("set-daily-cap") === "" ? 0 : Math.max(0, Number(v("set-daily-cap"))),
        min_auto_pr_score: Number(v("set-min-score") || 85),
      }),
    });
    const evm = v("set-evm");
    const sol = v("set-sol");
    await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        AUTO_SCAN_INTERVAL_SEC: v("set-interval") || "300",
        USER_UPI_ID: v("set-upi"),
        USD_PAYOUT_RAIL: v("set-usd-rail") || "stripe_connect",
        USER_PAYEE_NAME: v("set-payee"),
        USER_GMAIL_ADDRESS: v("set-gmail"),
        GUMROAD_MCP_URL: v("set-gumroad-mcp") || "https://gumroad.com/antigravity/v1/mcp",
        GUMROAD_ACCESS_TOKEN: v("set-gumroad-token"),
        USER_SKILLS: v("set-skills"),
        COINDCX_ETH_ERC20: evm,
        COINDCX_USDC_ERC20: evm,
        COINDCX_USDC_BSC: evm,
        COINDCX_USDT_ERC20: evm,
        COINDCX_USDT_BSC: evm,
        COINDCX_USDC_POLYGON: evm,
        COINDCX_USDT_POLYGON: evm,
        COINDCX_USDC_BASE: v("set-base"),
        COINDCX_USDC_ARBITRUM: v("set-arb"),
        COINDCX_SOL_ADDRESS: sol,
        COINDCX_USDC_SOLANA: sol,
        COINDCX_BTC_ADDRESS: v("set-btc"),
        COINDCX_USDT_TRC20: v("set-trx"),
      }),
    });
    document.getElementById("settings-modal")?.classList.add("hidden");
    toast("Settings saved! Syncing wallets...");
    await api("/api/tracker/sync", { method: "POST" }).catch(() => {});
    await refresh();
  } catch (err) {
    toast(`Save error: ${err.message}`, 5500);
  }
});

document.getElementById("btn-stop-server")?.addEventListener("click", async () => {
  if (!confirm("Stop Earn Autopilot?")) return;
  try {
    await api("/api/server/shutdown", { method: "POST" });
    toast("Server stopped");
  } catch (err) {
    toast(`Stop error: ${err.message}`);
  }
});

refresh();
setInterval(refresh, 5000);
