"use strict";

let state = null;
let toastTimer = null;
const openPatches = new Set();

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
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

function currencyBadge(bounty) {
  const cur = (bounty.currency || "USD").toUpperCase();
  const net = bounty.network || "";
  const match = bounty.chain_match || "check";
  if (match === "matched") {
    return `<span class="pill green">&check; ${esc(cur)} (${esc(net || "Matched")})</span>`;
  }
  if (match === "mismatch") {
    return `<span class="pill rose">&excl; ${esc(cur)} (${esc(net || "Chain Mismatch")})</span>`;
  }
  if (match === "check") {
    return `<span class="pill blue">${esc(cur)} (${esc(net || "Verify Chain")})</span>`;
  }
  return `<span class="pill amber">USD (No USD App)</span>`;
}

function claimAddressFor(bounty, cfg) {
  if (bounty.chain_match === "mismatch" || bounty.chain_match === "usd_only") return "";
  const cur = (bounty.currency || "USD").toUpperCase();
  if (cur === "INR") return cfg.user_upi_id || "";
  const m = String(bounty.payout_instructions || "").match(/\):\s*([A-Za-z0-9]{26,64})\b/);
  return m ? m[1] : "";
}

function statusPill(status) {
  const map = {
    working: ["amber", "AUTO-SOLVING &amp; IMPROVING..."],
    ready_for_review: ["green", "AUTO-VERIFIED &amp; READY"],
    submitted: ["violet", "SUBMITTED"],
    paid: ["green", "PAID"],
    discovered: ["", "AUTO-QUEUED"],
  };
  const [cls, label] = map[status] || ["", esc(status)];
  return `<span class="pill ${cls}">${label}</span>`;
}

function shortAddr(addr) {
  if (!addr) return "Not set";
  if (addr.length <= 16) return addr;
  return `${addr.slice(0, 8)}...${addr.slice(-6)}`;
}

async function loadInlinePatch(agentId, boxEl) {
  boxEl.textContent = "Loading verified solution.patch...";
  try {
    const res = await fetch(`/api/agents/${encodeURIComponent(agentId)}/patch`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    boxEl.textContent = await res.text();
  } catch (err) {
    boxEl.textContent = `Could not load patch: ${err.message}`;
  }
}

function renderWalletSummary(wt) {
  const el = document.getElementById("wallet-live-summary");
  if (!el) return;
  if (!wt) {
    el.textContent = "Waiting for on-chain sync...";
    return;
  }
  const btc = wt.btc || {};
  const eth = wt.ethereum || {};
  const bsc = wt.bsc || {};
  const parts = [];
  if (btc.ok) parts.push(`BTC Rx: ${btc.received_btc} (${btc.tx_count} tx)`);
  if (eth.ok) parts.push(`ETH: ${eth.ETH} | ERC20 USDC: ${eth.USDC} | USDT: ${eth.USDT}`);
  if (bsc.ok) parts.push(`BSC BNB: ${bsc.BNB} | USDC: ${bsc.USDC} | USDT: ${bsc.USDT}`);
  el.textContent = parts.length ? parts.join(" • ") : "RPC sync pending...";
}

function render() {
  if (!state) return;
  const { config, scanner, counts, bounties, agents, ledger, logs, wallet_tracker, model_leaderboard } = state;

  const autoBtn = document.getElementById("btn-autopilot-toggle");
  const autoDot = document.getElementById("autopilot-dot");
  const autoText = document.getElementById("autopilot-text");
  const active = scanner.auto_enabled && scanner.auto_spawn_enabled;
  if (scanner.scanning || scanner.solving_batch) {
    autoBtn.className = "pill blue clickable";
    autoDot.className = "dot pulse";
    autoText.textContent = scanner.solving_batch ? "Auto-Improving Code..." : "Scanning & Syncing...";
  } else if (active) {
    autoBtn.className = "pill green clickable";
    autoDot.className = "dot pulse";
    autoText.textContent = `Autopilot ON (${scanner.auto_spawned_count}/${scanner.auto_spawn_cap})`;
  } else {
    autoBtn.className = "pill clickable";
    autoDot.className = "dot paused";
    autoText.textContent = "Autopilot PAUSED";
  }

  const upiText = config.user_upi_id || "Set in .env";
  const evmAddr = config.coindcx_usdc_erc20 || config.coindcx_usdc_bsc || "";
  const btcAddr = config.coindcx_btc_address || "";

  document.getElementById("upi-pill").textContent = `UPI: ${upiText}`;
  document.getElementById("coindcx-pill").textContent = config.coindcx_configured
    ? `CoinDCX: ${shortAddr(evmAddr)}`
    : "CoinDCX: Not Set";
  document.getElementById("banner-upi").textContent = upiText;
  document.getElementById("banner-evm").textContent = evmAddr || "Not set";
  document.getElementById("banner-btc").textContent = btcAddr || "Not set";
  renderWalletSummary(wallet_tracker);

  document.getElementById("kpi-found").textContent = String(counts.total || 0);
  document.getElementById("kpi-agents").textContent = String(counts.agents_total || 0);
  document.getElementById("kpi-ready").textContent = String(counts.solved || 0);
  document.getElementById("kpi-earned").textContent = `₹${Number(ledger.total_earnings_inr || 0).toLocaleString("en-IN")}`;

  const agentByBounty = {};
  for (const ag of agents || []) {
    if (!agentByBounty[ag.bounty_id]) agentByBounty[ag.bounty_id] = ag;
  }

  const feed = document.getElementById("approval-feed");
  const visible = (bounties || []).slice(0, 30);

  if (!visible.length) {
    feed.innerHTML = `<div class="panel muted-text">Scout 2.0 is scanning GitHub, Superteam Earn, HackerOne, Bugcrowd &amp; Devpost...</div>`;
  } else {
    feed.innerHTML = visible
      .map((b) => {
        const ag = agentByBounty[b.id];
        const cur = (b.currency || "USD").toUpperCase();
        const claimAddr = claimAddressFor(b, config);
        const noteCls =
          b.chain_match === "mismatch"
            ? "mismatch"
            : b.chain_match === "matched"
            ? "inr"
            : "usdc";
        const cardCls =
          b.status === "ready_for_review" || b.status === "paid"
            ? "ready"
            : b.status === "working"
            ? "working"
            : "";

        const winScore = Number(b.win_score || 50);
        const winCls = winScore >= 75 ? "green" : winScore >= 55 ? "blue" : "";

        const agentInfo = ag
          ? `Specialist: <strong>${esc(ag.agent_name)}</strong> (<code>agents/${esc(ag.id)}/</code> &bull; ${(ag.files_created || []).length} files via ${esc(ag.provider_route || "AI")}) &mdash; ${esc(ag.summary || "")}`
          : `Auto-Queued &bull; ${esc(b.company || b.source)} &bull; ${esc(b.competition_note || "")}`;

        const score = Number(ag?.review_score || 0);
        const criticCls = score >= 80 ? "green" : score >= 70 ? "amber" : "rose";
        const criticLabel = score < 70 ? `Critic ${score}/100 — NEEDS FIX` : `Critic ${score}/100`;
        const hist = Array.isArray(ag?.improvement_history) ? ag.improvement_history : [];
        const histTxt = hist.length > 1 ? hist.map((h) => `R${h.round}:${h.critic_score}`).join(" → ") : "";

        const auditStrip =
          ag && ag.status === "completed"
            ? `
            <div class="audit-strip">
              <span class="pill ${criticCls}">${criticLabel}</span>
              <span class="pill ${ag.syntax_ok ? "green" : "rose"}">${ag.syntax_ok ? "Syntax OK" : "Syntax Warning"}</span>
              ${histTxt ? `<span class="pill violet">Auto-Improved (${esc(histTxt)})</span>` : ""}
              ${ag.repo_cloned ? `<span class="pill blue">Real Repo Patch</span>` : ""}
              <span>${esc(ag.review_notes || "")}</span>
            </div>
          `
            : "";

        let barHtml = "";
        let inlinePatchHtml = "";
        if (ag && ag.status === "completed") {
          const isOpen = openPatches.has(ag.id);
          const prAllowed = Boolean(ag.repo_cloned && ag.syntax_ok && score >= 70);
          const prBtn = ag.pr_compare_url
            ? `<a class="btn sm violet" href="${esc(ag.pr_compare_url)}" target="_blank" rel="noopener noreferrer">Open Pre-Filled GitHub PR ↗</a>`
            : prAllowed
            ? `<button type="button" class="btn sm primary" data-prep-pr="${esc(ag.id)}">Fork &amp; Push Branch (PR)</button>`
            : ag.repo_cloned
            ? `<button type="button" class="btn sm" disabled title="Quality gate: Critic score must be >= 70 and syntax OK">PR Blocked (Low Score)</button>`
            : "";

          barHtml = `
            <div class="approval-bar">
              <span class="muted-text"><strong>Auto-Packaged:</strong> Patch, syntax &amp; Critic audit completed automatically.</span>
              <div class="approval-actions">
                <button type="button" class="btn sm" data-toggle-patch="${esc(ag.id)}">${isOpen ? "Hide Patch" : "Inspect Patch"}</button>
                <a class="btn sm emerald" href="/api/agents/${esc(ag.id)}/zip" target="_blank" rel="noopener noreferrer">ZIP</a>
                ${prBtn}
                ${
                  claimAddr
                    ? `<button type="button" class="btn sm" data-copy-addr="${esc(claimAddr)}" data-copy-cur="${esc(cur)}" data-copy-net="${esc(b.network || "")}">Copy ${esc(cur)}</button>`
                    : ""
                }
                ${b.url ? `<a class="btn sm" href="${esc(b.url)}" target="_blank" rel="noopener noreferrer">Bounty ↗</a>` : ""}
                ${
                  cur === "INR"
                    ? `<a class="btn sm amber" href="/api/bounties/${esc(b.id)}/invoice" target="_blank" rel="noopener noreferrer">UPI QR</a>`
                    : ""
                }
                <button type="button" class="btn sm" data-paid-id="${esc(b.id)}">Earned ₹</button>
              </div>
            </div>
          `;
          inlinePatchHtml = `<pre id="patch-box-${esc(ag.id)}" class="inline-patch ${isOpen ? "" : "hidden"}">Loading patch...</pre>`;
        } else if (b.status === "working" || (ag && ag.status !== "failed")) {
          barHtml = `
            <div class="approval-bar">
              <span class="muted-text">Autonomous loop active: Clone &rarr; Code &rarr; Verify (Py/JS/TS/CSS/HTML) &rarr; Critic &rarr; Up to 3 Auto-Improve Rounds...</span>
            </div>
          `;
        } else {
          barHtml = `
            <div class="approval-bar">
              <span class="muted-text">${esc(b.competition_note || "Queued for Autopilot.")}</span>
              <div class="approval-actions">
                ${b.url ? `<a class="btn sm" href="${esc(b.url)}" target="_blank" rel="noopener noreferrer">Preview ↗</a>` : ""}
                <button type="button" class="btn sm primary" data-solve-now="${esc(b.id)}">Run Auto-Solver Now</button>
              </div>
            </div>
          `;
        }

        return `
          <article class="bounty-card ${cardCls}">
            <div class="card-top">
              <div class="approval-actions">
                ${currencyBadge(b)}
                <span class="pill green">${esc(b.budget_text || "Paid Bounty")}</span>
                <span class="pill ${winCls}">Win ${winScore}%</span>
                ${statusPill(b.status)}
              </div>
              <span class="muted-text">${esc(b.category || b.source)}</span>
            </div>
            <h2 class="card-title">${esc(b.title)}</h2>
            <div class="card-sub">${agentInfo}</div>
            ${auditStrip}
            <div class="payout-note ${noteCls}">${esc(b.payout_instructions || "")}</div>
            ${barHtml}
            ${inlinePatchHtml}
          </article>
        `;
      })
      .join("");

    openPatches.forEach((agId) => {
      const box = document.getElementById(`patch-box-${agId}`);
      if (box) loadInlinePatch(agId, box);
    });

    feed.querySelectorAll("[data-toggle-patch]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const agId = btn.dataset.togglePatch || "";
        const box = document.getElementById(`patch-box-${agId}`);
        if (!box) return;
        if (openPatches.has(agId)) {
          openPatches.delete(agId);
          box.classList.add("hidden");
          btn.textContent = "Inspect Patch";
        } else {
          openPatches.add(agId);
          box.classList.remove("hidden");
          btn.textContent = "Hide Patch";
          loadInlinePatch(agId, box);
        }
      });
    });

    feed.querySelectorAll("[data-prep-pr]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const agId = btn.dataset.prepPr || "";
        btn.disabled = true;
        btn.textContent = "Forking & Pushing Branch...";
        try {
          const res = await api(`/api/agents/${encodeURIComponent(agId)}/prepare-pr`, { method: "POST" });
          toast(`Branch '${res.branch}' pushed to ${res.fork}! Opening PR preview...`, 5000);
          window.open(res.pr_compare_url, "_blank", "noopener,noreferrer");
          await refresh();
        } catch (err) {
          toast(`PR prep error: ${err.message}`, 5500);
          btn.disabled = false;
          btn.textContent = "Fork & Push Branch (PR)";
        }
      });
    });

    feed.querySelectorAll("[data-solve-now]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.dataset.solveNow || "";
        btn.disabled = true;
        btn.textContent = "Cloning & Auto-Improving...";
        try {
          const res = await api(`/api/agents/spawn/${encodeURIComponent(id)}`, {
            method: "POST",
            body: JSON.stringify({ task_mode: "unrestricted", provider_override: "auto" }),
          });
          toast(`${res.agent.agent_name} done in ${res.rounds_run} round(s) • Critic ${res.critic.score}/100`);
          await refresh();
        } catch (err) {
          toast(`Error: ${err.message}`, 4500);
          btn.disabled = false;
          btn.textContent = "Run Auto-Solver Now";
        }
      });
    });

    feed.querySelectorAll("[data-copy-addr]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const addr = btn.dataset.copyAddr || "";
        const cur = btn.dataset.copyCur || "";
        const net = btn.dataset.copyNet || "";
        await navigator.clipboard.writeText(addr);
        toast(`Copied ${cur} (${net || "verify network"}) address!`, 3800);
      });
    });

    feed.querySelectorAll("[data-paid-id]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const raw = prompt("Enter confirmed earned amount in INR (₹):", "1000");
        if (!raw) return;
        const amt = Number(raw);
        if (!Number.isFinite(amt) || amt <= 0) return toast("Enter a valid ₹ amount.");
        await api(`/api/bounties/${encodeURIComponent(btn.dataset.paidId || "")}/status`, {
          method: "POST",
          body: JSON.stringify({ status: "paid", paid_amount_inr: amt }),
        });
        toast(`Recorded ₹${amt.toLocaleString("en-IN")} earned!`);
        await refresh();
      });
    });
  }

  const lbBox = document.getElementById("leaderboard-box");
  if (lbBox) {
    const lb = model_leaderboard || [];
    lbBox.innerHTML = lb.length
      ? lb
          .map(
            (m) => `
          <div class="lb-card">
            <div class="lb-model">${esc(m.provider)}/${esc(m.model)}</div>
            <div class="muted-text">Avg Critic: <strong>${m.avg_score}/100</strong> &bull; Syntax: ${m.syntax_pass_pct}% &bull; ${m.runs} run(s)</div>
          </div>
        `
          )
          .join("")
      : `<div class="muted-text">Model telemetry populates automatically after the first agent run.</div>`;
  }

  document.getElementById("log-count").textContent = String((logs || []).length);
  document.getElementById("log-list").innerHTML = (logs || [])
    .map(
      (l) => `
      <div class="log-row ${esc(l.level)}">
        [${esc(l.created_at.replace("T", " ").slice(11, 19))}] [${esc(l.source)}] ${esc(l.message)}
      </div>
    `
    )
    .join("");
}

async function refresh() {
  try {
    state = await api("/api/state");
    render();
  } catch (err) {
    console.error(err);
  }
}

document.getElementById("btn-autopilot-toggle")?.addEventListener("click", async () => {
  const next = !(state?.scanner?.auto_enabled && state?.scanner?.auto_spawn_enabled);
  await api("/api/scanner/toggle", { method: "POST", body: JSON.stringify({ enabled: next }) });
  await api("/api/agents/auto-spawn/toggle", { method: "POST", body: JSON.stringify({ enabled: next }) });
  toast(next ? "Autopilot ON" : "Autopilot PAUSED");
  await refresh();
});

document.getElementById("btn-next-batch")?.addEventListener("click", async () => {
  await api("/api/autopilot/run-batch", { method: "POST" });
  toast("Autopilot solving & self-improving next 2 bounties!");
  await refresh();
});

document.getElementById("btn-sync-tracker")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Syncing...";
  try {
    const res = await api("/api/tracker/sync", { method: "POST" });
    toast(`Synced ${res.upstream.checked} bounties (${res.upstream.closed_archived} closed archived) + live BTC/ETH/BSC RPCs!`);
    await refresh();
  } catch (err) {
    toast(`Sync error: ${err.message}`, 4000);
  } finally {
    btn.disabled = false;
    btn.textContent = "Sync Trackers";
  }
});

document.getElementById("btn-stop-server")?.addEventListener("click", async () => {
  if (!confirm("Stop Earn Autopilot server?")) return;
  await api("/api/server/shutdown", { method: "POST" });
  toast("Server stopped cleanly.", 5000);
});

refresh();
setInterval(refresh, 10000);
