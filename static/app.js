"use strict";

let state = null;
let toastTimer = null;
let activeView = "solved";
let showFullLogs = false;
const openPatches = new Set();
const confirmSubmitOpen = new Set();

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
    toast(`Copy failed — open item manually`);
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
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    boxEl.textContent = await res.text();
  } catch (err) {
    boxEl.textContent = `Patch error: ${err.message}`;
  }
}

function renderWalletSummary(wt) {
  const el = document.getElementById("wallet-live-summary");
  if (!el) return;
  if (!wt || !wt.updated_at) {
    el.textContent = "BTC · ETH · BSC · POL · SOL · TRX (click Sync)";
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

function renderFailedAgents(agents, bountiesById) {
  const failed = (agents || []).filter((a) => a.status === "failed");
  if (!failed.length) return `<div class="panel muted-text">No failed agents.</div>`;
  return failed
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
          <div class="warn-line">${esc((ag.error_text || "Error").slice(0, 140))}</div>
          <div class="card-actions">
            <span class="repo-tag"></span>
            <button type="button" class="btn sm primary" data-solve-now="${esc(ag.bounty_id)}">Retry</button>
          </div>
        </article>
      `;
    })
    .join("");
}

function render() {
  if (!state) return;
  const { config, scanner, counts, bounties, agents, ledger, logs, wallet_tracker, payment_alerts, best_model, model_leaderboard } = state;

  // Payment arrival banner (only shown when real delta detected)
  const alertBanner = document.getElementById("payment-alert-banner");
  const alertText = document.getElementById("payment-alert-text");
  if (alertBanner && alertText) {
    const alerts = Array.isArray(payment_alerts) ? payment_alerts : [];
    if (alerts.length > 0) {
      alertText.innerHTML = alerts
        .slice(0, 3)
        .map((a) => `PAYMENT +${esc(a.delta)} ${esc(a.symbol)} (${esc(a.network)})`)
        .join(" · ");
      alertBanner.classList.remove("hidden");
    } else {
      alertBanner.classList.add("hidden");
    }
  }

  // Top toggles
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
    statusChip.textContent = scanner.solving_batch
      ? "Solving batch"
      : scanner.scanning
      ? "Scanning"
      : scanner.last_error
      ? `Err: ${scanner.last_error.slice(0, 42)}`
      : active
      ? "Idle"
      : "Paused";
  }

  renderWalletSummary(wallet_tracker);

  // KPIs
  document.getElementById("kpi-found").textContent = String(counts.total || 0);
  document.getElementById("kpi-ready").textContent = String(counts.solved || 0);
  document.getElementById("kpi-agents").textContent = `${counts.agents_completed || 0} / ${counts.agents_failed || 0}`;
  document.getElementById("kpi-earned").textContent = `₹${Number(ledger.total_earnings_inr || 0).toLocaleString("en-IN")}`;

  // Filter pills
  const pillLabels = {
    solved: `Ready (${counts.solved || 0})`,
    all: `All (${counts.total || 0})`,
    matched: `Crypto/INR (${counts.matched || 0})`,
    working: `Solving (${counts.working || 0})`,
    highwin: "High Win",
    failed: `Failed (${counts.agents_failed || 0})`,
  };
  document.querySelectorAll(".filter-pill").forEach((pill) => {
    const v = pill.dataset.view || "solved";
    pill.textContent = pillLabels[v] || v;
    pill.classList.toggle("active", v === activeView);
  });

  // Map best agent per bounty
  const agentByBounty = {};
  for (const ag of agents || []) {
    if (!agentByBounty[ag.bounty_id] || (ag.status === "completed" && agentByBounty[ag.bounty_id].status !== "completed")) {
      agentByBounty[ag.bounty_id] = ag;
    }
  }
  const bountiesById = {};
  for (const b of bounties || []) bountiesById[b.id] = b;

  const feed = document.getElementById("approval-feed");
  if (activeView === "failed") {
    feed.innerHTML = renderFailedAgents(agents, bountiesById);
  } else {
    let filtered = bounties || [];
    if (activeView === "solved") filtered = filtered.filter((b) => ["ready_for_review", "submitted", "paid"].includes(b.status));
    else if (activeView === "working") filtered = filtered.filter((b) => b.status === "working");
    else if (activeView === "matched") filtered = filtered.filter((b) => b.chain_match === "matched" || b.chain_match === "check");
    else if (activeView === "highwin") filtered = filtered.filter((b) => Number(b.win_score || 0) >= 75);

    const visible = filtered.slice(0, 35);
    if (!visible.length) {
      feed.innerHTML = `<div class="panel muted-text">No items here. Switch filter or click <strong>Solve 2</strong>.</div>`;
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
          if (restricted) warnBits.push(`${acc.replace("_", " ")} — manual check required`);
          if (ag && ag.status === "completed" && !ag.syntax_ok) warnBits.push("Syntax / security check failed");
          const warnHtml = warnBits.length ? `<div class="warn-line">${esc(warnBits.join(" · "))}</div>` : "";

          let actionsHtml = "";
          let patchBoxHtml = "";
          let confirmBoxHtml = "";
          if (ag && ag.status === "completed") {
            const isOpen = openPatches.has(ag.id);
            const isConfirmOpen = confirmSubmitOpen.has(ag.id);
            const hasRealPatch = Array.isArray(ag.files_created) && ag.files_created.includes("solution.patch");
            const prAllowed = Boolean(ag.repo_cloned && hasRealPatch && ag.syntax_ok && score >= 70 && !restricted);
            const prUrl = safeUrl(ag.pr_compare_url);
            const alreadySubmitted = prUrl && prUrl.includes("/pull/");
            let blockReason = "Low Score";
            if (!hasRealPatch) blockReason = "No Patch";
            else if (!ag.syntax_ok) blockReason = "Syntax/Sec";
            else if (restricted) blockReason = acc.replace("_", " ");
            else if (String(ag.review_notes || "").includes("Critic check failed")) blockReason = "Critic Offline";
            else if (score < 70) blockReason = `Critic ${score}/100`;
            const primaryBtn = alreadySubmitted
              ? `<a class="btn sm violet" href="${esc(prUrl)}" target="_blank" rel="noopener noreferrer">PR Opened ↗</a>`
              : prAllowed
              ? `<button type="button" class="btn sm emerald" data-open-submit="${esc(ag.id)}">Review &amp; Submit PR</button>`
              : ag.repo_cloned
              ? `<button type="button" class="btn sm" disabled title="${esc(ag.review_notes || blockReason)}">Blocked (${esc(blockReason)})</button>`
              : `<button type="button" class="btn sm primary" data-copy-claim="${esc(ag.id)}">Copy Claim</button>`;

            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)} · ${score}/100</span>
                <div class="action-group">
                  ${primaryBtn}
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
                <span>Submit verified PR to <strong>${esc(b.company || "repo")}</strong> from your GitHub account? (Shield + Secret Scan ON)</span>
                <div class="action-group">
                  <button type="button" class="btn sm emerald" data-confirm-submit="${esc(ag.id)}">Confirm &amp; Submit PR</button>
                  <button type="button" class="btn sm" data-oneclick-pr="${esc(ag.id)}">Open on GitHub</button>
                  <button type="button" class="btn sm" data-cancel-submit="${esc(ag.id)}">Cancel</button>
                </div>
              </div>
            `
              : "";
            patchBoxHtml = `<pre id="patch-box-${esc(ag.id)}" class="inline-patch ${isOpen ? "" : "hidden"}">Loading...</pre>`;
          } else if (b.status === "working") {
            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)} · running</span>
              </div>
            `;
          } else {
            actionsHtml = `
              <div class="card-actions">
                <span class="repo-tag">${esc(b.company || b.source)}</span>
                <div class="action-group">
                  <button type="button" class="btn sm primary" data-solve-now="${esc(b.id)}">${ag?.status === "failed" ? "Retry" : "Solve"}</button>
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
                  <span class="pill green">${esc(b.budget_text || "Paid")}</span>
                  <span class="pill ${winCls}">Win ${winScore}%</span>
                  ${isClaimed ? `<span class="pill rose">CLAIMED</span>` : ""}
                  ${String(b.competition_note || "").startsWith("PR MERGED") ? `<span class="pill green">PR MERGED</span>` : ""}
                  ${restricted ? `<span class="pill amber">${esc(acc.replace("_", " "))}</span>` : ""}
                  ${ag?.status === "completed" && Array.isArray(ag.files_created) && ag.files_created.includes("solution.patch") && ag.syntax_ok && score >= 70 && !restricted ? `<span class="pill green">SAFE</span>` : ""}
                </div>
                ${statusPill(b.status)}
              </div>
              <h2 class="card-title">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(b.title)} ↗</a>` : esc(b.title)}</h2>
              ${warnHtml}
              ${actionsHtml}
              ${confirmBoxHtml}
              ${patchBoxHtml}
            </article>
          `;
        })
        .join("");
    }
  }

  // Re-open active patch viewers
  openPatches.forEach((agId) => {
    const box = document.getElementById(`patch-box-${agId}`);
    if (box) loadInlinePatch(agId, box);
  });

  // Dynamic handlers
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
      btn.disabled = true;
      btn.textContent = "Submitting PR...";
      try {
        const res = await api(`/api/agents/${encodeURIComponent(agId)}/submit-pr`, {
          method: "POST",
          body: JSON.stringify({ confirm_reviewed: true }),
        });
        if (res.claim_message) {
          await navigator.clipboard.writeText(res.claim_message).catch(() => {});
        }
        confirmSubmitOpen.delete(agId);
        toast(`PR submitted directly! Claim message copied.`, 5000);
        await refresh();
      } catch (err) {
        toast(`Blocked: ${err.message}`, 5500);
        btn.disabled = false;
        btn.textContent = "Confirm & Submit PR";
      }
    });
  });

  feed.querySelectorAll("[data-oneclick-pr]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const agId = btn.dataset.oneclickPr || "";
      btn.disabled = true;
      btn.textContent = "Preparing...";
      try {
        const res = await api(`/api/agents/${encodeURIComponent(agId)}/prepare-pr`, { method: "POST" });
        if (res.claim_message) {
          await navigator.clipboard.writeText(res.claim_message).catch(() => {});
        }
        confirmSubmitOpen.delete(agId);
        const prHref = safeUrl(res.pr_compare_url);
        if (prHref) window.open(prHref, "_blank", "noopener,noreferrer");
        toast("Branch pushed + claim copied. Click 'Create pull request' on GitHub.", 5000);
        await refresh();
      } catch (err) {
        toast(`Blocked: ${err.message}`, 5500);
        btn.disabled = false;
        btn.textContent = "Open on GitHub";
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

  // Collapsible logs & leaderboard
  document.getElementById("log-count").textContent = String((logs || []).length);
  document.getElementById("best-model-line").textContent = best_model?.model
    ? `Best: ${best_model.provider}/${best_model.model} (${best_model.avg_score}/100)`
    : "Best: —";
  const extras = Array.isArray(config.extra_networks) ? config.extra_networks : [];
  document.getElementById("extra-nets-line").textContent = extras.length ? `Active: ${extras.join(", ")}` : "Active: —";

  document.getElementById("log-list").innerHTML = (logs || [])
    .slice(0, 40)
    .map(
      (l) => `<div class="log-row ${esc(l.level)}">[${esc(l.created_at.replace("T", " ").slice(11, 19))}] ${esc(l.message)}</div>`
    )
    .join("");

  const lbBox = document.getElementById("leaderboard-box");
  if (lbBox) {
    const lb = model_leaderboard || [];
    lbBox.innerHTML = lb
      .map(
        (m) => `
        <div class="lb-card">
          <div class="lb-model">${esc(m.provider)}/${esc(m.model)}</div>
          <div class="muted-text">${m.avg_score}/100 · ${m.syntax_pass_pct}% syntax · ${m.runs}x</div>
        </div>
      `
      )
      .join("");
  }
}

async function refresh() {
  const errEl = document.getElementById("conn-error");
  try {
    state = await api("/api/state");
    errEl?.classList.add("hidden");
    render();
  } catch (err) {
    if (errEl) {
      errEl.textContent = `Server offline (${err.message}). Run: python run.py`;
      errEl.classList.remove("hidden");
    }
  }
}

document.querySelectorAll(".filter-pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    activeView = pill.dataset.view || "solved";
    render();
  });
});

document.getElementById("btn-toggle-logs")?.addEventListener("click", () => {
  showFullLogs = !showFullLogs;
  document.getElementById("full-log-panel")?.classList.toggle("hidden", !showFullLogs);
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
  toast("Solving next 2...");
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
    toast(`Synced ${res.upstream.checked} · ${res.upstream.closed_archived} closed · ${res.upstream.assigned_detected || 0} claimed`);
    await refresh();
  } catch (err) {
    toast(`Sync error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Sync";
  }
});

document.getElementById("btn-stop-server")?.addEventListener("click", async () => {
  if (!confirm("Stop Earn Autopilot?")) return;
  await api("/api/server/shutdown", { method: "POST" });
  toast("Server stopped");
});

refresh();
setInterval(refresh, 8000);
