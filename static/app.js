"use strict";

let state = null;
let toastTimer = null;
let activeView = "solved";
let activeTab = "logs";
let activeLogFilter = "all";
let bountyQuery = "";
let logQuery = "";
let pinLogTop = true;
const openPatches = new Set();
const openSteps = new Set();
const openXThreads = new Set();
const xThreadCache = new Map();
const xVerifyStatus = new Map();
const confirmSubmitOpen = new Set();
const submittingAgents = new Set();
const submitErrors = new Map();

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

  // Format 1: === Tweet 1 === / === Post 1 ===
  if (/^===\s*(?:Tweet|Post)\s+\d+\s*===/im.test(cleaned)) {
    return cleaned
      .split(/^===\s*(?:Tweet|Post)\s+\d+\s*===\s*$/im)
      .map((s) => s.trim())
      .filter(Boolean);
  }
  // Format 2: "1/ ..." / "2/ ..." at start of line
  const slashParts = cleaned.split(/(?=^\d{1,2}\/\s+)/m).map((s) => s.trim()).filter(Boolean);
  if (slashParts.length >= 2 && /^\d{1,2}\/\s+/.test(slashParts[0])) {
    return slashParts.map((s) => s.replace(/^\d{1,2}\/\s+/, "").trim()).filter(Boolean);
  }
  // Format 3: "Tweet 1:" / "Post 1:"
  const labelParts = cleaned.split(/(?=^(?:Tweet|Post)\s+\d+\s*[:\-])/im).map((s) => s.trim()).filter(Boolean);
  if (labelParts.length >= 2 && /^(?:Tweet|Post)\s+\d+\s*[:\-]/i.test(labelParts[0])) {
    return labelParts.map((s) => s.replace(/^(?:Tweet|Post)\s+\d+\s*[:\-]\s*/i, "").trim()).filter(Boolean);
  }
  // Fallback: paragraph blocks
  return cleaned.split(/\n{2,}/).map((s) => s.trim()).filter(Boolean);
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
        <span>Free X Thread Composer (${postedSet.size}/${total} posted · No password / No API key)</span>
        <div class="action-group">
          ${verifyPill}
          <button type="button" class="btn xs" data-copy-post="${esc(agId)}">Copy All</button>
          <button type="button" class="btn xs" data-close-x="${esc(agId)}">Close</button>
        </div>
      </div>
      <div class="x-drawer-tip"><strong>What to submit on Superteam Earn:</strong> ONLY paste <strong>Tweet 1's link</strong> (NOT all ${total} links — replies stay connected under Tweet 1). After posting Tweet 1, paste its link below to turn buttons 2..${total} into direct <strong>Reply</strong> buttons and verify it is live!</div>
      <div class="x-verify-bar">
        <label for="x-url-${esc(agId)}" class="sr-only">Paste Tweet 1 live URL</label>
        <input id="x-url-${esc(agId)}" type="url" class="search-input x-url-input" data-x-url-input="${esc(agId)}" value="${esc(meta.url)}" placeholder="Paste Tweet 1 URL (https://x.com/FinithicDeocr7/status/...)" />
        <button type="button" class="btn xs primary" data-verify-x="${esc(agId)}">Check if Live</button>
        <button type="button" class="btn xs emerald" data-copy-x-link="${esc(agId)}">Copy Thread Link</button>
        ${safeBounty ? `<a class="btn xs" href="${esc(safeBounty)}" target="_blank" rel="noopener noreferrer">Open Bounty ↗</a>` : ""}
      </div>
      ${verify && !verify.live ? `<div class="warn-line">${esc(verify.error || "Post not found on X.")}</div>` : ""}
      ${rowsHtml}
    </div>
  `;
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
  return s.startsWith("https://") || s.startsWith("http://") ? s : "";
}

function toast(msg, ms = 3200) {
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
  if (!text) return toast(`No ${label} set in .env`);
  try {
    await navigator.clipboard.writeText(text);
    toast(`Copied ${label}`);
  } catch {
    toast("Copy failed — copy manually");
  }
}

function currencyBadge(b) {
  const cur = (b.currency || "USD").toUpperCase();
  const net = b.network || "";
  const m = b.chain_match || "check";
  if (m === "matched") return `<span class="pill green">&check; ${esc(cur)}${net ? " · " + esc(net) : ""}</span>`;
  if (m === "mismatch") return `<span class="pill rose">${esc(cur)} · ${esc(net || "Mismatch")}</span>`;
  if (m === "check") return `<span class="pill blue">${esc(cur)}</span>`;
  return `<span class="pill amber">USD</span>`;
}

function claimAddressFor(b, cfg) {
  if (b.chain_match === "mismatch" || b.chain_match === "usd_only") return "";
  if ((b.currency || "").toUpperCase() === "INR") return cfg.user_upi_id || "";
  const match = String(b.payout_instructions || "").match(/\):\s*([A-Za-z0-9]{26,64})\b/);
  return match ? match[1] : "";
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
    el.textContent = "BTC · ETH · BSC · POL · SOL · TRX/USDT (click Sync)";
    return;
  }
  const parts = [];
  if (wt.btc?.ok) parts.push(`BTC ${wt.btc.received_btc}`);
  if (wt.ethereum?.ok) parts.push(`ETH ${wt.ethereum.ETH} / USDC ${wt.ethereum.USDC}`);
  if (wt.bsc?.ok) parts.push(`BSC USDC ${wt.bsc.USDC}`);
  if (wt.polygon?.ok) parts.push(`POL USDC ${wt.polygon.USDC}`);
  if (wt.solana?.ok) parts.push(`SOL ${wt.solana.SOL}`);
  if (wt.tron?.ok) parts.push(`TRX ${wt.tron.TRX} / USDT ${wt.tron.USDT ?? 0}`);
  el.textContent = parts.length ? parts.join(" · ") : "RPC sync pending";
}

function legitBadge(b) {
  const s = String(b.legit_status || "UNCHECKED").toUpperCase();
  if (s === "LEGIT_ESCROWED") return `<span class="pill green">VERIFIED ESCROW</span>`;
  if (s === "LIKELY_LEGIT") return `<span class="pill blue">CHECK ESCROW</span>`;
  if (s === "UNFUNDED_OR_CLAIM_FIRST") return `<span class="pill amber">NOT ESCROWED</span>`;
  if (s === "CROWDED") return `<span class="pill amber">CROWDED</span>`;
  if (s === "FAKE_OR_MIRROR") return `<span class="pill rose">SKIP: FAKE/MIRROR</span>`;
  return "";
}

function matchesLogFilter(l) {
  const src = String(l.source || "").toLowerCase();
  const lvl = String(l.level || "").toLowerCase();
  const msg = String(l.message || "").toLowerCase();

  if (activeLogFilter === "warn" && !["warn", "error"].includes(lvl)) return false;
  if (activeLogFilter === "solve" && !["orchestrator", "self_improve", "hexbrain", "preflight", "cleanup", "policy"].includes(src) && !src.startsWith("agent_")) return false;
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

function isClaimableCard(b, ag) {
  if (!["ready_for_review", "submitted", "paid"].includes(b.status)) return false;
  // ALWAYS keep PRs you already submitted or got paid for visible!
  if (b.status === "submitted" || b.status === "paid") return true;
  if (["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || ""))) return false;
  if (["usd_only", "mismatch"].includes(String(b.chain_match || ""))) return false;
  if (String(b.competition_note || "").startsWith("ASSIGNED to @")) return false;
  if (!ag || ag.status !== "completed") return false;
  const acc = String(b.agent_access || "CHECK_RULES").toUpperCase();
  const hasRealPatch = Array.isArray(ag.files_created) && ag.files_created.includes("solution.patch");
  const score = Number(ag.review_score || 0);
  // Real GitHub PR ready & cleared
  if (ag.repo_cloned && hasRealPatch && ag.syntax_ok && score >= 70 && !["NO_AI_POLICY", "HUMAN_ONLY"].includes(acc)) {
    return true;
  }
  // Legit escrowed manual-submission bounty (e.g., Superteam Earn USDC)
  if (!ag.repo_cloned && b.legit_status === "LEGIT_ESCROWED" && score >= 70) {
    return true;
  }
  return false;
}

function claimSafetyNote(b, addr) {
  const cur = (b.currency || "USD").toUpperCase();
  const net = b.network || "exact network";
  if (cur === "INR") return `Receive-only UPI: ${addr || "set in .env"}`;
  if (!addr) return `Double-check ${cur} network (${net}) inside CoinDCX before pasting any address.`;
  if (net === "Solana") return `Solana check: address must start with G7MV... (NEVER paste 0x...).`;
  if (net === "TRON TRC-20") return `TRON check: address must start with T... (NEVER paste 0x...).`;
  if (net === "Bitcoin Mainnet") return `BTC check: address must start with bc1q... (Mainnet only).`;
  return `Network check (${net}): confirm ${cur} on ${net} inside CoinDCX before pasting.`;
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
  const blockedHtml = blocked.slice(0, 30)
    .map((b) => {
      const ag = (agents || []).find((a) => a.bounty_id === b.id && a.status === "completed");
      const href = safeUrl(b.url);
      const why = b.legit_reason || ag?.review_notes || b.chain_match || "Blocked by quality/policy gate";
      return `
        <article class="bounty-card failed">
          <div class="card-top">
            <div class="badges">${currencyBadge(b)}${legitBadge(b)}<span class="pill rose">HIDDEN</span></div>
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
  const { config, scanner, counts, bounties, agents, ledger, logs, wallet_tracker, payment_alerts, best_model, model_leaderboard, strategy_memory, knowledge_base, knowledge_total_core, obscura_installed } = state;

  // Payment / Activation arrival banner
  const alertBanner = document.getElementById("payment-alert-banner");
  const alertText = document.getElementById("payment-alert-text");
  if (alertBanner && alertText) {
    const alerts = Array.isArray(payment_alerts) ? payment_alerts : [];
    const activatedList = (bounties || []).filter((b) => String(b.competition_note || "").startsWith("ACTIVATED FOR YOU"));
    const bannerParts = [];
    for (const a of alerts.slice(0, 3)) {
      bannerParts.push(`PAYMENT +${esc(a.delta)} ${esc(a.symbol)} (${esc(a.network)})`);
    }
    for (const act of activatedList.slice(0, 2)) {
      bannerParts.push(`ACTIVATED FOR YOU: ${esc(String(act.title || "").slice(0, 50))} — click Solve!`);
    }
    if (bannerParts.length > 0) {
      alertText.innerHTML = bannerParts.join(" · ");
      alertBanner.classList.remove("hidden");
    } else {
      alertBanner.classList.add("hidden");
    }
  }

  // Top controls & status badges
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
    autoText.textContent = `Auto ON (${scanner.auto_spawned_count}/${scanner.auto_spawn_cap})`;
  } else {
    autoBtn.className = "pill clickable";
    autoDot.className = "dot paused";
    autoText.textContent = "Auto OFF";
  }

  const autoForkBtn = document.getElementById("btn-autofork-toggle");
  const autoForkTxt = document.getElementById("autofork-text");
  if (autoForkBtn && autoForkTxt) {
    autoForkBtn.className = scanner.auto_prep_fork_enabled ? "pill violet clickable" : "pill clickable";
    autoForkTxt.textContent = scanner.auto_prep_fork_enabled ? "Auto-Fork: ON" : "Auto-Fork: OFF";
  }

  const statusChip = document.getElementById("live-status-line");
  if (statusChip) {
    const bits = [];
    if (scanner.solving_batch) bits.push("Solving batch");
    else if (scanner.scanning) bits.push("Scanning");
    else bits.push(active ? `Idle · ${scanner.interval_sec}s` : "Paused");
    if (scanner.last_scan_at) bits.push(scanner.last_scan_at.replace("T", " ").slice(11, 19) + " UTC");
    if (scanner.last_error) bits.push(`Err: ${scanner.last_error.slice(0, 36)}`);
    statusChip.textContent = bits.join(" · ");
  }

  const badgeEl = document.getElementById("intel-badges");
  if (badgeEl) {
    const items = [];
    if (config.hexbrain_configured) items.push(`<span class="pill violet">HexBrain</span>`);
    if (obscura_installed) items.push(`<span class="pill blue">Obscura</span>`);
    items.push(`<span class="pill green">Shield ON</span>`);
    badgeEl.innerHTML = items.join("");
  }

  renderWalletSummary(wallet_tracker);

  // Agent map (compute BEFORE pill counts so Claimable shows exact legit count!)
  const agentByBounty = {};
  for (const ag of agents || []) {
    if (!agentByBounty[ag.bounty_id] || (ag.status === "completed" && agentByBounty[ag.bounty_id].status !== "completed")) {
      agentByBounty[ag.bounty_id] = ag;
    }
  }
  const bountiesById = {};
  for (const b of bounties || []) bountiesById[b.id] = b;

  const claimableList = (bounties || []).filter((b) => isClaimableCard(b, agentByBounty[b.id]));
  const hiddenCount =
    (agents || []).filter((a) => a.status === "failed").length +
    (bounties || []).filter(
      (b) =>
        !["submitted", "paid"].includes(b.status) &&
        (b.legit_status === "FAKE_OR_MIRROR" ||
          b.legit_status === "CROWDED" ||
          (b.status === "ready_for_review" && !isClaimableCard(b, agentByBounty[b.id])))
    ).length;

  // KPIs
  document.getElementById("kpi-found").textContent = String(counts.total || 0);
  document.getElementById("kpi-matched-sub").textContent = `${counts.matched || 0} crypto/INR`;
  document.getElementById("kpi-ready").textContent = String(claimableList.length);
  document.getElementById("kpi-prs-sub").textContent = `${counts.tracked_prs || 0} PRs tracked`;
  document.getElementById("kpi-agents").textContent = `${counts.agents_completed || 0} / ${counts.agents_failed || 0}`;
  document.getElementById("kpi-active-sub").textContent = `${counts.agents_active || 0} active`;
  document.getElementById("kpi-earned").textContent = `₹${Number(ledger.total_earnings_inr || 0).toLocaleString("en-IN")}`;
  document.getElementById("best-model-sub").textContent = best_model?.model
    ? `${best_model.model} (${best_model.avg_score})`
    : "Model: —";

  // Filter pill labels
  const matchedVisibleCount = (bounties || []).filter(
    (b) => (b.chain_match === "matched" || b.chain_match === "check") && !["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || ""))
  ).length;
  const pillLabels = {
    solved: `Claimable (${claimableList.length})`,
    matched: `Crypto/INR (${matchedVisibleCount})`,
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
    else if (activeView === "working") filtered = filtered.filter((b) => b.status === "working");
    else if (activeView === "matched") filtered = filtered.filter((b) => (b.chain_match === "matched" || b.chain_match === "check") && !["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || "")));
    else if (activeView === "highwin") filtered = filtered.filter((b) => Number(b.win_score || 0) >= 75 && !["FAKE_OR_MIRROR", "CROWDED"].includes(String(b.legit_status || "")));
    else if (activeView === "all") filtered = filtered.filter((b) => !["FAKE_OR_MIRROR"].includes(String(b.legit_status || "")));

    if (bountyQuery) {
      const q = bountyQuery.toLowerCase();
      filtered = filtered.filter(
        (b) =>
          String(b.title || "").toLowerCase().includes(q) ||
          String(b.company || "").toLowerCase().includes(q) ||
          String(b.url || "").toLowerCase().includes(q) ||
          String(b.currency || "").toLowerCase().includes(q) ||
          String(b.network || "").toLowerCase().includes(q)
      );
    }

    const visible = filtered.slice(0, 60);
    if (!visible.length) {
      feed.innerHTML = `<div class="panel muted-text">No bounties match this filter. Switch tabs or click <strong>Solve 2</strong>.</div>`;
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
          const isClaimed = String(b.competition_note || "").startsWith("ASSIGNED to @");
          const isMerged = String(b.competition_note || "").startsWith("PR MERGED");
          const isActivatedForYou = String(b.competition_note || "").startsWith("ACTIVATED FOR YOU");
          const isWaitingActivation = String(b.competition_note || "").startsWith("Waiting for activation");
          const acc = String(b.agent_access || "CHECK_RULES").toUpperCase();
          const restricted = acc === "NO_AI_POLICY" || acc === "HUMAN_ONLY";
          const cardCls =
            b.status === "ready_for_review" || b.status === "paid"
              ? "ready"
              : b.status === "working"
              ? "working"
              : "";

          const warnBits = [];
          if (b.chain_match === "mismatch") warnBits.push(`Chain mismatch: ${b.network}`);
          if (isClaimed) warnBits.push(b.competition_note);
          if (restricted) warnBits.push(`${acc.replace("_", " ")} — manual review only`);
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
                <div class="steps-head">
                  <span>&#10003; Step 1 Done — Waiting for owner reply</span>
                  <span class="pill amber">NOTHING TO DO</span>
                </div>
                <div class="legit-reason">Your activation comment is live on GitHub. Your agent auto-checks every scan cycle — when the owner replies YES, this card turns green (<strong>ACTIVATED — SOLVE!</strong>) automatically.</div>
                <div class="claim-safety-note">After merge &amp; approval: claim ONLY via official link / ${esc(claimSafetyNote(b, claimAddr))}</div>
              </div>`;
            } else if (isActivatedForYou && b.status === "discovered") {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head">
                  <span>&#10003; Activated! Ready to build</span>
                  <span class="pill green">ACTION: SOLVE</span>
                </div>
                <div class="legit-reason">The maintainer approved you! Click <strong>Solve</strong> on this card (or tell Antigravity if the repo is &gt;200 MB) to build and submit the PR.</div>
              </div>`;
            } else if (isMerged) {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head">
                  <span>&#10003; PR Merged — Ready to Claim Money!</span>
                  <span class="pill green">CLAIM PAYOUT</span>
                </div>
                <div class="legit-reason">Your PR was merged upstream. Claim your <strong>${esc(b.budget_text || cur)}</strong> now and convert to INR inside CoinDCX.</div>
                <div class="claim-safety-note">${esc(claimSafetyNote(b, claimAddr))}</div>
              </div>`;
            } else if (b.status === "submitted" && prOpenNote && !isFakeOrMirror) {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head">
                  <span>&#10003; PR Submitted — Waiting for Merge</span>
                  <span class="pill violet">AUTO-TRACKING</span>
                </div>
                <div class="legit-reason">Nothing to do right now. Your agent auto-checks this PR every scan and alerts you the moment it merges so you can claim your payout.</div>
              </div>`;
            } else if (stepsList.length) {
              stepsHtml = `<div class="steps-drawer">
                <div class="steps-head">
                  <span>${isFakeOrMirror ? "Not a real bounty — Do Not Submit / Close PR:" : isBadFlagged ? "Crowded issue — low win chance:" : isManualClaim ? "Auto-claim not possible — Exact Manual Steps:" : "How to Submit &amp; Claim:"}</span>
                  <span class="pill ${isFakeOrMirror ? "rose" : isBadFlagged ? "amber" : isManualClaim ? "amber" : "green"}">${isFakeOrMirror ? "SKIP / CLOSE" : isBadFlagged ? "CROWDED" : isManualClaim ? "MANUAL CLAIM" : "1-CLICK PR"}</span>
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
            else if (!ag.syntax_ok) blockReason = "Syntax/Sec";
            else if (restricted) blockReason = acc.replace("_", " ");
            else if (String(ag.review_notes || "").includes("Critic check failed")) blockReason = "Critic Offline";
            else if (score < 70) blockReason = `Critic ${score}/100`;

            const isSocialOrContent =
              b.source === "superteam_bounty" ||
              /\b(?:twitter|tweet|thread|x post|blog|article|copywriting|video script)\b/i.test(String(b.title || ""));
            const primaryBtn = alreadySubmitted
              ? `<a class="btn sm violet" href="${esc(prUrl)}" target="_blank" rel="noopener noreferrer">PR Opened ↗</a>${canCloseBadPr ? `<button type="button" class="btn sm rose" data-close-pr="${esc(ag.id)}" ${isSubmitting ? "disabled" : ""}>${isSubmitting ? "Closing..." : "Close PR &amp; Remove"}</button>` : ""}`
              : prAllowed
              ? `<button type="button" class="btn sm emerald" data-open-submit="${esc(ag.id)}">Review &amp; Submit PR</button>`
              : ag.repo_cloned
              ? `<button type="button" class="btn sm" disabled title="${esc(ag.review_notes || blockReason)}">Blocked (${esc(blockReason)})</button>${!restricted ? `<button type="button" class="btn sm primary" data-solve-now="${esc(b.id)}">Re-Solve</button>` : ""}`
              : isSocialOrContent
              ? `${href ? `<a class="btn sm primary" href="${esc(href)}" target="_blank" rel="noopener noreferrer">Open Bounty ↗</a>` : ""}<button type="button" class="btn sm emerald" data-open-x="${esc(ag.id)}">${openXThreads.has(ag.id) ? "Hide X Helper" : "Post in X ↗"}</button><button type="button" class="btn sm" data-copy-post="${esc(ag.id)}">Copy Post</button><button type="button" class="btn sm" data-copy-claim="${esc(ag.id)}">Copy Claim</button>`
              : `${href ? `<a class="btn sm primary" href="${esc(href)}" target="_blank" rel="noopener noreferrer">Open Bounty ↗</a>` : ""}${!restricted ? `<button type="button" class="btn sm" data-solve-now="${esc(b.id)}">Re-Solve</button>` : ""}<button type="button" class="btn sm" data-copy-claim="${esc(ag.id)}">Copy Claim</button>`;

            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)} · ${score}/100 · ${esc(ag.provider_route || "AI")}</span>
                <div class="action-group">
                  ${primaryBtn}
                  <button type="button" class="btn sm" data-toggle-steps="${esc(b.id)}">${stepsOpen ? "Hide Claim Steps ▴" : "How to Claim ▾"}</button>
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
                  <span>Auto-checks if legit, then submits PR to <strong>${esc(b.company || "repo")}</strong> (cancels if fake/crowded):</span>
                  <div class="action-group">
                    <button type="button" class="btn sm emerald" data-confirm-submit="${esc(ag.id)}" ${isSubmitting ? "disabled" : ""}>${isSubmitting ? "Checking &amp; Submitting..." : "Confirm &amp; Submit PR"}</button>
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
            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)} · solving now...</span>
              </div>
            `;
          } else {
            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)}${b.competition_note ? " · " + esc(b.competition_note.slice(0, 48)) : ""}</span>
                <div class="action-group">
                  <button type="button" class="btn sm" data-check-legit="${esc(b.id)}">Check</button>
                  <button type="button" class="btn sm" data-toggle-steps="${esc(b.id)}">${stepsOpen ? "Hide Status ▴" : isWaitingActivation || isMerged ? "Status ▾" : "How to Claim ▾"}</button>
                  ${isWaitingActivation ? `<button type="button" class="btn sm" disabled title="Waiting for maintainer activation on GitHub">Waiting Reply</button>` : `<button type="button" class="btn sm ${isActivatedForYou ? "emerald" : "primary"}" data-solve-now="${esc(b.id)}">${ag?.status === "failed" ? "Retry" : isActivatedForYou ? "Solve Now" : "Solve"}</button>`}
                  ${href ? `<a class="btn sm" href="${esc(href)}" target="_blank" rel="noopener noreferrer">Open ↗</a>` : ""}
                </div>
              </div>
            `;
          }

          return `
            <article class="bounty-card ${cardCls}">
              <div class="card-top">
                <div class="badges">
                  ${currencyBadge(b)}
                  ${legitBadge(b)}
                  <span class="pill green">${esc(b.budget_text || "Paid")}</span>
                  <span class="pill ${winCls}">Win ${winScore}%</span>
                  ${isClaimed ? `<span class="pill rose">CLAIMED</span>` : ""}
                  ${isActivatedForYou ? `<span class="pill green">ACTIVATED — SOLVE!</span>` : ""}
                  ${isWaitingActivation ? `<span class="pill amber">WAITING REPLY</span>` : ""}
                  ${isMerged ? `<span class="pill green">PR MERGED</span>` : ""}
                  ${restricted ? `<span class="pill amber">${esc(acc.replace("_", " "))}</span>` : ""}
                  ${ag?.status === "completed" && Array.isArray(ag.files_created) && ag.files_created.includes("solution.patch") && ag.syntax_ok && score >= 70 && !restricted ? `<span class="pill green">SAFE</span>` : ""}
                </div>
                ${statusPill(b.status)}
              </div>
              <div class="card-click-head" data-toggle-steps="${esc(b.id)}" title="Click to show exact claim steps">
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

  // Dynamic listeners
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
          btn.textContent = "Steps";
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
        toast(`PR submitted! Claim message copied.`, 5500);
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
        toast(res.already_closed ? "PR was already closed — card removed." : "PR closed on GitHub & removed!", 5500);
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
        toast("Branch pushed + claim copied. Click 'Create pull request' on GitHub.", 5000);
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
      const agId = btn.dataset.copyTweetAg || "";
      const idx = Number(btn.dataset.copyTweetIdx || 0);
      const list = xThreadCache.get(agId) || [];
      if (list[idx]) await copyText(list[idx], `Tweet ${idx + 1}/${list.length}`);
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
          toast(`LIVE! Verified on X (@${res.author_name}) — click Copy Thread Link!`, 5000);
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
      copyText(meta.url.split("?", 1)[0], "Tweet 1 thread link (paste into Superteam Earn)");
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
          body: JSON.stringify({ task_mode: "unrestricted", provider_override: "auto" }),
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
    btn.addEventListener("click", async () => {
      const raw = prompt("Confirmed payout in INR (₹):", "1000");
      if (!raw) return;
      const amt = Number(raw);
      if (!Number.isFinite(amt) || amt <= 0) return toast("Invalid amount");
      await api(`/api/bounties/${encodeURIComponent(btn.dataset.paidId || "")}/status`, {
        method: "POST",
        body: JSON.stringify({ status: "paid", paid_amount_inr: amt }),
      });
      toast(`Saved ₹${amt.toLocaleString("en-IN")}`);
      await refresh();
    });
  });

  // Right Pane: Logs, Models, Evolution Memory
  renderLogs(logs);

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
      : `<div class="panel muted-text">No model telemetry recorded yet.</div>`;
  }

  const extras = Array.isArray(config.extra_networks) ? config.extra_networks : [];
  document.getElementById("extra-nets-line").textContent = extras.length
    ? `Active extra payout rails: ${extras.join(", ")}`
    : "No extra payout rails configured.";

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
      : `<div class="panel muted-text">Click <strong>Train Knowledge</strong> to sync defensive playbooks from HexBrain (15,316 reports).</div>`;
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
    if (activeEl && activeEl.dataset && activeEl.dataset.xUrlInput) return;
    render();
  } catch (err) {
    if (errEl) {
      errEl.textContent = `Server offline (${err.message}). Run: python run.py`;
      errEl.classList.remove("hidden");
    }
  }
}

// Static bindings
document.querySelectorAll(".filter-pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    activeView = pill.dataset.view || "solved";
    render();
  });
});

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    activeTab = btn.dataset.tab || "logs";
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const on = b.dataset.tab === activeTab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.getElementById("panel-logs")?.classList.toggle("hidden", activeTab !== "logs");
    document.getElementById("panel-models")?.classList.toggle("hidden", activeTab !== "models");
    document.getElementById("panel-memory")?.classList.toggle("hidden", activeTab !== "memory");
  });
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
  copyText(c.coindcx_usdc_erc20 || c.coindcx_usdc_bsc || "", "EVM address");
});
document.getElementById("btn-copy-btc")?.addEventListener("click", () => copyText(state?.config?.coindcx_btc_address || "", "BTC address"));

document.getElementById("btn-autopilot-toggle")?.addEventListener("click", async () => {
  const next = !(state?.scanner?.auto_enabled && state?.scanner?.auto_spawn_enabled);
  await api("/api/scanner/toggle", { method: "POST", body: JSON.stringify({ enabled: next }) });
  await api("/api/agents/auto-spawn/toggle", { method: "POST", body: JSON.stringify({ enabled: next }) });
  toast(next ? "Autopilot ON" : "Autopilot PAUSED");
  await refresh();
});

document.getElementById("btn-autofork-toggle")?.addEventListener("click", async () => {
  const next = !state?.scanner?.auto_prep_fork_enabled;
  await api("/api/agents/auto-fork/toggle", { method: "POST", body: JSON.stringify({ enabled: next }) });
  toast(next ? "Auto-Fork ON (own fork, >=85)" : "Auto-Fork OFF");
  await refresh();
});

document.getElementById("btn-next-batch")?.addEventListener("click", async () => {
  await api("/api/autopilot/run-batch", { method: "POST" });
  toast("Solving next 2 crypto/INR bounties...");
  await refresh();
});

document.getElementById("btn-dismiss-alerts")?.addEventListener("click", async () => {
  await api("/api/alerts/dismiss", { method: "POST" });
  await refresh();
});

document.getElementById("btn-sync-tracker")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Syncing...";
  try {
    const res = await api("/api/tracker/sync", { method: "POST" });
    toast(`Synced ${res.upstream.checked} · ${res.upstream.closed_archived} closed · ${res.upstream.prs_tracked || 0} PRs`);
    await refresh();
  } catch (err) {
    toast(`Sync error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Sync";
  }
});

document.getElementById("btn-train-kb")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Training...";
  try {
    const res = await api("/api/hexbrain/train?limit=4", { method: "POST" });
    toast(`Learned ${res.synced} playbook(s) (${res.total_learned} total cached)!`, 4500);
    await refresh();
  } catch (err) {
    toast(`Train error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Train Knowledge";
  }
});

document.getElementById("btn-stop-server")?.addEventListener("click", async () => {
  if (!confirm("Stop Earn Autopilot?")) return;
  await api("/api/server/shutdown", { method: "POST" });
  toast("Server stopped");
});

refresh();
setInterval(refresh, 5000);
