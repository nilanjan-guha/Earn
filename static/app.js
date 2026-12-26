let appState = null;
let currentFilter = "all";
let currentSource = "all";
let selectedBountyId = null;
let selectedAgentId = null;

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function toast(msg, ms = 3400) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.classList.remove("show"), ms);
}

async function api(path, options = {}) {
  const opts = {
    headers: { "Content-Type": "application/json" },
    ...options,
  };
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `HTTP ${res.status}`);
  }
  return data;
}

function sourceBadge(source) {
  const map = {
    github_bounty: ["violet", "GITHUB BOUNTY"],
    bug_bounty: ["rose", "HACKERONE BUG BOUNTY"],
    devpost_challenge: ["blue", "DEVPOST CHALLENGE"],
    custom: ["amber", "DIRECT BOUNTY"],
  };
  const [cls, label] = map[source] || ["", source.toUpperCase()];
  return `<span class="pill ${cls} compact">${label}</span>`;
}

function statusBadge(status) {
  const map = {
    working: ["amber", "AGENT SOLVING..."],
    ready_for_review: ["green", "AGENT SOLVED"],
    discovered: ["", "OPEN"],
    submitted: ["violet", "SUBMITTED"],
    paid: ["green", "PAID"],
    completed: ["green", "COMPLETED"],
    analyzing: ["blue", "ARCHITECTING"],
    coding: ["amber", "WRITING CODE"],
    spawning: ["blue", "SPAWNING"],
    failed: ["rose", "FAILED"],
  };
  const [cls, label] = map[status] || ["", String(status || "").toUpperCase()];
  return `<span class="pill ${cls} compact">${label}</span>`;
}

function renderTopAndKpis() {
  const { config, scanner, counts, ledger, models } = appState;

  const scannerPill = document.getElementById("scanner-pill");
  const scannerDot = document.getElementById("scanner-dot");
  const scannerText = document.getElementById("scanner-text");
  if (scanner.scanning) {
    scannerPill.className = "pill blue clickable";
    scannerDot.className = "dot pulse";
    scannerText.textContent = "Scout Scanning...";
  } else if (scanner.auto_enabled) {
    scannerPill.className = "pill green clickable";
    scannerDot.className = "dot pulse";
    scannerText.textContent = `Scout Scan ON (${scanner.interval_sec}s)`;
  } else {
    scannerPill.className = "pill clickable";
    scannerDot.className = "dot paused";
    scannerText.textContent = "Scout Scan PAUSED";
  }

  const autoPill = document.getElementById("autospawn-pill");
  const autoTxt = document.getElementById("autospawn-text");
  if (scanner.auto_spawn_enabled) {
    autoPill.className = "pill violet clickable";
    autoTxt.textContent = `Auto-Spawn Agents: ON (${scanner.auto_spawned_count}/${scanner.auto_spawn_cap})`;
  } else {
    autoPill.className = "pill amber clickable";
    autoTxt.textContent = "Auto-Spawn Agents: OFF";
  }

  const abCount = models?.abliteration?.models?.length || 0;
  document.getElementById("ab-pill").textContent = `Abliteration: ${config.abliteration_model} (${abCount})`;
  document.getElementById("gem-pill").textContent = config.gemini_configured
    ? `Gemini (${config.gemini_key_count} keys)`
    : "Gemini: Off";
  document.getElementById("cf-pill").textContent = config.cloudflare_configured ? "Cloudflare AI" : "CF: Off";

  const upiPill = document.getElementById("upi-pill");
  if (config.user_upi_id) {
    upiPill.textContent = `UPI: ${config.user_upi_id}`;
    upiPill.className = "pill green clickable";
  } else {
    upiPill.textContent = "Set UPI in .env";
    upiPill.className = "pill amber clickable";
  }

  document.getElementById("kpi-gh-bounties").textContent = counts.github_bounty;
  document.getElementById("kpi-bug-bounties").textContent = counts.bug_bounty;
  document.getElementById("kpi-challenges").textContent = counts.devpost_challenge;
  document.getElementById("kpi-agents-count").textContent = counts.agents_total;
  document.getElementById("kpi-agents-sub").textContent = `${counts.agents_completed} solved • ${counts.agents_active} active in agents/`;
  document.getElementById("kpi-last-scan").textContent = scanner.last_scan_at
    ? `Last scan: ${scanner.last_scan_at.replace("T", " ").replace("+00:00", " UTC")}`
    : "Scanning paid bounty feeds...";
  document.getElementById("kpi-earnings").textContent = `₹${Number(ledger.total_earnings_inr).toLocaleString("en-IN")}`;
  document.getElementById("kpi-net").textContent = `Net tracked profit: ₹${Number(ledger.net_profit_inr).toLocaleString("en-IN")}`;
}

function populateSettingsSelects() {
  if (!appState?.models) return;
  const cfg = appState.config;
  const fill = (id, list, current) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.innerHTML = (list || [])
      .map((m) => `<option value="${esc(m.id)}" ${m.id === current ? "selected" : ""}>${esc(m.name)}</option>`)
      .join("");
  };
  fill("set-ab-model", appState.models.abliteration?.models, cfg.abliteration_model);
  fill("set-gem-model", appState.models.gemini?.models, cfg.gemini_model);
  fill("set-cf-model", appState.models.cloudflare?.models, cfg.cloudflare_ai_model);
  fill("set-or-model", appState.models.openrouter?.models, cfg.openrouter_model);
}

function renderBountyList() {
  const listEl = document.getElementById("bounty-list");
  const bounties = appState.bounties || [];
  document.getElementById("bounty-list-count").textContent = `${bounties.length} live bounties`;

  if (!bounties.length) {
    listEl.innerHTML = `<div class="muted-sm">No bounties in this filter yet. Click <strong>Scan Bounties Now</strong>.</div>`;
    return;
  }

  if (!selectedBountyId || !bounties.some((b) => b.id === selectedBountyId)) {
    selectedBountyId = bounties[0].id;
  }

  listEl.innerHTML = bounties
    .map((b) => {
      let extra = "";
      if (b.status === "ready_for_review" || b.status === "paid") extra = "ready";
      else if (b.status === "working") extra = "needs-action";
      const spawned = (appState.agents || []).filter((a) => a.bounty_id === b.id).length;

      return `
        <div class="job-item ${extra} ${b.id === selectedBountyId ? "selected" : ""}" data-bounty-id="${esc(b.id)}">
          <div class="job-title">${esc(b.title)}</div>
          <div class="job-meta">
            ${sourceBadge(b.source)}
            <span class="pill green compact">${esc((b.budget_text || "Paid Bounty").slice(0, 28))}</span>
            ${statusBadge(b.status)}
            ${spawned ? `<span class="pill violet compact">${spawned} Agent(s)</span>` : ""}
          </div>
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll(".job-item").forEach((el) => {
    el.addEventListener("click", () => {
      selectedBountyId = el.dataset.bountyId;
      renderBountyList();
      renderBountyInspector();
    });
  });

  renderBountyInspector();
}

async function loadFileIntoViewer(agentId, relPath, viewerEl) {
  viewerEl.textContent = `Loading agents/${agentId}/${relPath}...`;
  try {
    const res = await fetch(`/api/agents/${encodeURIComponent(agentId)}/file?path=${encodeURIComponent(relPath)}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    viewerEl.textContent = await res.text();
  } catch (err) {
    viewerEl.textContent = `Could not load file: ${err.message}`;
  }
}

function renderBountyInspector() {
  const box = document.getElementById("bounty-inspector");
  const bounty = (appState.bounties || []).find((b) => b.id === selectedBountyId);
  if (!bounty) {
    box.innerHTML = `<p class="muted-text">Select a scanned bounty on the left.</p>`;
    return;
  }

  const abModels = appState.models?.abliteration?.models || [];
  const gemModels = appState.models?.gemini?.models || [];
  const cfModels = appState.models?.cloudflare?.models || [];
  const orModels = appState.models?.openrouter?.models || [];

  const modelOptions = [
    `<option value="">Auto Route (Best Model)</option>`,
    ...abModels.map((m) => `<option value="abliteration::${esc(m.id)}">Abliteration: ${esc(m.name)}</option>`),
    ...gemModels.map((m) => `<option value="gemini::${esc(m.id)}">Gemini: ${esc(m.name)}</option>`),
    ...cfModels.map((m) => `<option value="cloudflare::${esc(m.id)}">Cloudflare AI: ${esc(m.name)}</option>`),
    ...orModels.map((m) => `<option value="openrouter::${esc(m.id)}">OpenRouter: ${esc(m.name)}</option>`),
  ].join("");

  const linkedAgents = (appState.agents || []).filter((a) => a.bounty_id === bounty.id);
  const latestAgent = linkedAgents[0] || null;

  const agentSection = latestAgent
    ? `
      <div class="agent-mini-card">
        <div class="badge-row">
          <strong>Spawned Agent: ${esc(latestAgent.agent_name)}</strong>
          ${statusBadge(latestAgent.status)}
          ${latestAgent.provider_route ? `<span class="pill violet compact">${esc(latestAgent.provider_route)}</span>` : ""}
        </div>
        <div class="muted-desc">Workspace: <code>agents/${esc(latestAgent.id)}/</code> &bull; Payout Path: <strong>${esc(latestAgent.payout_guide || "Official platform submission")}</strong></div>
        <div class="action-row mt-14">
          <a class="btn sm emerald" href="/api/agents/${esc(latestAgent.id)}/zip" target="_blank" rel="noopener noreferrer">Download Solution Bundle (.zip)</a>
          ${bounty.url ? `<a class="btn sm primary" href="${esc(bounty.url)}" target="_blank" rel="noopener noreferrer">Open Official Bounty Page ↗</a>` : ""}
          <a class="btn sm" href="/api/bounties/${esc(bounty.id)}/invoice" target="_blank" rel="noopener noreferrer">Direct UPI Invoice (${esc(appState.config.user_upi_id || "UPI")})</a>
        </div>
        <div class="file-chips" id="bounty-file-chips">
          ${(latestAgent.files_created || [])
            .map(
              (f, idx) =>
                `<button type="button" class="file-chip ${idx === 0 ? "active" : ""}" data-agent-id="${esc(latestAgent.id)}" data-file-path="${esc(f)}">${esc(f)}</button>`
            )
            .join("")}
        </div>
        <div id="bounty-file-viewer" class="code-box">Click any generated file above to inspect the code written by this specialist agent.</div>

        <div class="payout-row">
          <label for="inp-paid-amt" class="muted-sm">Claimed Payout (₹):</label>
          <input id="inp-paid-amt" class="amount-input" type="number" min="1" step="1" value="${Number(bounty.paid_amount_inr || 2000)}" />
          <button id="btn-mark-submitted" type="button" class="btn sm">Mark PR / Entry Submitted</button>
          <button id="btn-mark-paid" type="button" class="btn sm emerald">Mark Payout Received (₹)</button>
        </div>
      </div>
    `
    : "";

  box.innerHTML = `
    <div class="badge-row">
      ${sourceBadge(bounty.source)}
      <span class="pill green compact">${esc(bounty.budget_text || "Paid Bounty")}</span>
      ${statusBadge(bounty.status)}
      <span class="pill blue compact">Fit ${bounty.fit_score}%</span>
    </div>
    <h2 class="inspector-title">${esc(bounty.title)}</h2>
    <div class="muted-desc">
      <strong>${esc(bounty.company || "Open Bounty")}</strong>
      ${bounty.url ? ` &bull; <a href="${esc(bounty.url)}" target="_blank" rel="noopener noreferrer">Open Original Bounty / Scope ↗</a>` : ""}
    </div>

    <div class="bounty-desc-box">${esc(bounty.description || "Open the bounty link for exact requirements.")}</div>

    <div class="spawn-controls">
      <h3>Spawn a Dedicated Specialist Agent for This Bounty</h3>
      <p class="muted-desc">Creates a brand-new specialist sub-agent inside <code>agents/&lt;agent_id&gt;/</code> (<code>agent_spec.json</code>, standalone <code>agent_runner.py</code>, real solution code files under <code>solution/</code>, and a ready-to-submit ZIP bundle).</p>
      <div class="form-grid">
        <div class="field">
          <label for="spawn-task-mode">Agent Mode</label>
          <select id="spawn-task-mode">
            <option value="unrestricted">Unrestricted Solver (Abliteration AI)</option>
            <option value="coding">Coding Specialist (Gemini 4 Neon / OpenRouter)</option>
            <option value="standard">Standard Solver (Gemini 2-Key)</option>
            <option value="fast_triage">Fast Free Solver (Cloudflare AI)</option>
          </select>
        </div>
        <div class="field">
          <label for="spawn-model-override">Specific Model Override</label>
          <select id="spawn-model-override">${modelOptions}</select>
        </div>
      </div>
      <div class="field">
        <label for="spawn-note">Optional Extra Focus for This Specialist Agent</label>
        <input id="spawn-note" type="text" placeholder="e.g. Write complete Python implementation + pytest suite + PR description" />
      </div>
      <button id="btn-spawn-agent" type="button" class="btn primary">Spawn New Specialist Agent &amp; Solve Now</button>
    </div>

    ${agentSection}
  `;

  document.getElementById("btn-spawn-agent")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Spawning Specialist Agent & Generating Code Files...";
    try {
      const mode = document.getElementById("spawn-task-mode").value;
      const ov = document.getElementById("spawn-model-override").value;
      const note = document.getElementById("spawn-note").value.trim();
      let prov = "auto";
      let mod = "";
      if (ov) {
        [prov, mod] = ov.split("::");
      }
      const res = await api(`/api/agents/spawn/${encodeURIComponent(bounty.id)}`, {
        method: "POST",
        body: JSON.stringify({
          task_mode: mode,
          provider_override: prov,
          model_override: mod,
          manual_note: note,
        }),
      });
      selectedAgentId = res.agent.id;
      toast(`Spawned ${res.agent.agent_name} — created ${res.agent.files_created.length} files in agents/${res.agent.id}/!`);
      await refreshState();
    } catch (err) {
      toast(`Spawn failed: ${err.message}`, 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "Spawn New Specialist Agent & Solve Now";
    }
  });

  const viewer = document.getElementById("bounty-file-viewer");
  const chips = document.querySelectorAll("#bounty-file-chips .file-chip");
  chips.forEach((chip) => {
    chip.addEventListener("click", () => {
      chips.forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      loadFileIntoViewer(chip.dataset.agentId, chip.dataset.filePath, viewer);
    });
  });
  if (chips.length > 0 && viewer) {
    const preferred = [...chips].find((c) => c.dataset.filePath.startsWith("solution/")) || chips[0];
    chips.forEach((c) => c.classList.toggle("active", c === preferred));
    loadFileIntoViewer(preferred.dataset.agentId, preferred.dataset.filePath, viewer);
  }

  document.getElementById("btn-mark-submitted")?.addEventListener("click", async () => {
    await api(`/api/bounties/${encodeURIComponent(bounty.id)}/status`, {
      method: "POST",
      body: JSON.stringify({ status: "submitted" }),
    });
    toast("Marked bounty solution as Submitted!");
    await refreshState();
  });

  document.getElementById("btn-mark-paid")?.addEventListener("click", async () => {
    const amt = Number(document.getElementById("inp-paid-amt")?.value || 0);
    await api(`/api/bounties/${encodeURIComponent(bounty.id)}/status`, {
      method: "POST",
      body: JSON.stringify({ status: "paid", paid_amount_inr: amt }),
    });
    toast(`Recorded ₹${amt} confirmed payout!`);
    await refreshState();
  });
}

function renderAgentFactory() {
  const listEl = document.getElementById("agent-list");
  const agents = appState.agents || [];
  document.getElementById("agent-list-count").textContent = `${agents.length} agents`;

  if (!agents.length) {
    listEl.innerHTML = `<div class="muted-sm">No specialist agents spawned yet. Select any bounty in Tab 1 and click <strong>Spawn New Specialist Agent &amp; Solve Now</strong> (or turn on <strong>Auto-Spawn Agents</strong>).</div>`;
    return;
  }

  if (!selectedAgentId || !agents.some((a) => a.id === selectedAgentId)) {
    selectedAgentId = agents[0].id;
  }

  listEl.innerHTML = agents
    .map(
      (a) => `
      <div class="job-item ${a.status === "completed" ? "ready" : "needs-action"} ${a.id === selectedAgentId ? "selected" : ""}" data-agent-id="${esc(a.id)}">
        <div class="job-title">${esc(a.agent_name)}</div>
        <div class="job-meta">
          ${statusBadge(a.status)}
          <span>${esc(a.id)}</span>
          <span>&bull; ${(a.files_created || []).length} files</span>
          ${a.provider_route ? `<span>&bull; ${esc(a.provider_route)}</span>` : ""}
        </div>
      </div>
    `
    )
    .join("");

  listEl.querySelectorAll(".job-item").forEach((el) => {
    el.addEventListener("click", () => {
      selectedAgentId = el.dataset.agentId;
      renderAgentFactory();
    });
  });

  const inspector = document.getElementById("agent-inspector");
  const ag = agents.find((a) => a.id === selectedAgentId);
  if (!ag) return;

  inspector.innerHTML = `
    <div class="badge-row">
      ${statusBadge(ag.status)}
      <span class="pill violet compact">${esc(ag.specialty)}</span>
      ${ag.provider_route ? `<span class="pill blue compact">${esc(ag.provider_route)}</span>` : ""}
    </div>
    <h2 class="inspector-title">${esc(ag.agent_name)}</h2>
    <div class="muted-desc">Target Bounty: <strong>${esc(ag.bounty_title)}</strong></div>
    <div class="muted-desc">Codebase Folder: <code>agents/${esc(ag.id)}/</code> &bull; Payout Path: <strong>${esc(ag.payout_guide || "")}</strong></div>
    <div class="safety-note">${esc(ag.summary || "Specialist agent generated real code files for this bounty.")}</div>
    <div class="action-row">
      <a class="btn sm emerald" href="/api/agents/${esc(ag.id)}/zip" target="_blank" rel="noopener noreferrer">Download Full Solution (.zip)</a>
    </div>
    <div class="file-chips" id="factory-file-chips">
      ${(ag.files_created || [])
        .map((f, i) => `<button type="button" class="file-chip ${i === 0 ? "active" : ""}" data-file-path="${esc(f)}">${esc(f)}</button>`)
        .join("")}
    </div>
    <div id="factory-file-viewer" class="code-box">Select a file above to inspect its code.</div>
  `;

  const fv = document.getElementById("factory-file-viewer");
  const fchips = document.querySelectorAll("#factory-file-chips .file-chip");
  fchips.forEach((chip) => {
    chip.addEventListener("click", () => {
      fchips.forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      loadFileIntoViewer(ag.id, chip.dataset.filePath, fv);
    });
  });
  if (fchips.length > 0) {
    const pref = [...fchips].find((c) => c.dataset.filePath.startsWith("solution/")) || fchips[0];
    fchips.forEach((c) => c.classList.toggle("active", c === pref));
    loadFileIntoViewer(ag.id, pref.dataset.filePath, fv);
  }
}

function renderLedgerLogsAndSettings() {
  const ledgerEl = document.getElementById("ledger-list");
  const entries = appState.ledger?.entries || [];
  ledgerEl.innerHTML = entries.length
    ? entries
        .map(
          (e) => `
          <div class="log-row ${e.entry_type === "client_earning" ? "success" : "action"}">
            [${esc(e.created_at.replace("T", " ").slice(0, 19))}]
            <strong>${e.entry_type === "client_earning" ? "+₹" : "-₹"}${Number(e.amount_inr).toLocaleString("en-IN")}</strong>
            — ${esc(e.note)}
          </div>
        `
        )
        .join("")
    : `<div class="muted-sm">No ledger entries yet.</div>`;

  const logsEl = document.getElementById("log-list");
  logsEl.innerHTML = (appState.logs || [])
    .map(
      (l) => `
      <div class="log-row ${esc(l.level)}">
        [${esc(l.created_at.replace("T", " ").slice(11, 19))}] [${esc(l.source)}] ${esc(l.message)}
      </div>
    `
    )
    .join("");

  const feedsEl = document.getElementById("feed-list");
  const feeds = appState.custom_feeds || [];
  feedsEl.innerHTML = feeds.length
    ? feeds
        .map(
          (f) => `
          <div class="log-row">
            <strong>${esc(f.name)}</strong> — ${esc(f.url)}
            <button type="button" class="btn sm rose" data-del-feed="${f.id}">Remove</button>
          </div>
        `
        )
        .join("")
    : `<div class="muted-sm">No custom bounty RSS feeds added.</div>`;

  feedsEl.querySelectorAll("[data-del-feed]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/feeds/${btn.dataset.delFeed}`, { method: "DELETE" });
      await refreshState();
    });
  });

  const cfg = appState.config;
  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if (el && document.activeElement !== el) el.value = v ?? "";
  };
  setVal("set-upi-id", cfg.user_upi_id);
  setVal("set-payee-name", cfg.user_payee_name);
  setVal("set-ab-effort", cfg.abliteration_reasoning_effort);
  setVal("set-interval", cfg.auto_scan_interval_sec);
  setVal("set-skills", cfg.user_skills_csv);
}

async function refreshState() {
  try {
    appState = await api(
      `/api/state?status=${encodeURIComponent(currentFilter)}&source=${encodeURIComponent(currentSource)}`
    );
    renderTopAndKpis();
    populateSettingsSelects();
    renderBountyList();
    renderAgentFactory();
    renderLedgerLogsAndSettings();
  } catch (err) {
    console.error(err);
  }
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
}

function initEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.getElementById("upi-pill").addEventListener("click", () => switchTab("upi"));

  document.getElementById("scanner-pill").addEventListener("click", async () => {
    const next = !appState?.scanner?.auto_enabled;
    await api("/api/scanner/toggle", { method: "POST", body: JSON.stringify({ enabled: next }) });
    toast(next ? "Bounty Scout auto-scanner ENABLED" : "Bounty Scout PAUSED");
    await refreshState();
  });

  document.getElementById("autospawn-pill").addEventListener("click", async () => {
    const next = !appState?.scanner?.auto_spawn_enabled;
    await api("/api/agents/auto-spawn/toggle", { method: "POST", body: JSON.stringify({ enabled: next }) });
    toast(next ? "Auto-Spawn Specialist Agents ENABLED (cap: 5/session)" : "Auto-Spawn Specialist Agents OFF");
    await refreshState();
  });

  document.getElementById("btn-scan-now").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Scanning Bounties...";
    try {
      const res = await api("/api/scanner/scan-now", { method: "POST", body: JSON.stringify({}) });
      toast(`Scout checked ${res.fetched_total || 0} live paid bounties (${res.newly_added || 0} new)!`);
      await refreshState();
    } catch (err) {
      toast(`Scan error: ${err.message}`, 4000);
    } finally {
      btn.disabled = false;
      btn.textContent = "Scan Bounties Now";
    }
  });

  document.getElementById("btn-stop-server").addEventListener("click", async () => {
    if (!confirm("Stop the local Bounty Factory server? You can restart anytime with 'python run.py'.")) return;
    await api("/api/server/shutdown", { method: "POST" });
    toast("Server stopped cleanly.", 6000);
  });

  document.querySelectorAll(".filter-pill").forEach((pill) => {
    pill.addEventListener("click", async () => {
      currentFilter = pill.dataset.filter || "all";
      currentSource = pill.dataset.source || "all";
      document.querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
      await refreshState();
    });
  });

  // Custom Bounty Modal
  const modal = document.getElementById("custom-bounty-modal");
  document.getElementById("btn-open-custom-bounty").addEventListener("click", () => modal.classList.add("open"));
  document.getElementById("btn-close-modal").addEventListener("click", () => modal.classList.remove("open"));
  document.getElementById("btn-submit-custom-bounty").addEventListener("click", async () => {
    const title = document.getElementById("cb-title").value.trim();
    const description = document.getElementById("cb-desc").value.trim();
    if (!title || !description) return toast("Enter both title and problem description.");
    const res = await api("/api/bounties/custom", {
      method: "POST",
      body: JSON.stringify({
        title,
        company: document.getElementById("cb-company").value.trim(),
        budget_text: document.getElementById("cb-budget").value.trim(),
        url: document.getElementById("cb-url").value.trim(),
        description,
      }),
    });
    selectedBountyId = res.bounty.id;
    modal.classList.remove("open");
    toast("Custom bounty added!");
    await refreshState();
  });

  // Quick UPI
  document.getElementById("btn-gen-quick-upi").addEventListener("click", () => {
    const upi = appState?.config?.user_upi_id;
    if (!upi) return toast("Set USER_UPI_ID in Settings first!");
    const amt = Number(document.getElementById("quick-upi-amount").value || 0);
    const note = document.getElementById("quick-upi-note").value.trim() || "Bounty Payout";
    const pn = appState.config.user_payee_name || "Developer";
    const uri = `upi://pay?pa=${encodeURIComponent(upi)}&pn=${encodeURIComponent(pn)}&cu=INR&tn=${encodeURIComponent(note)}${amt > 0 ? `&am=${amt.toFixed(2)}` : ""}`;
    const msg = `Direct UPI Settlement for "${note}":\n• Amount: ${amt > 0 ? "₹" + amt.toLocaleString("en-IN") : "As agreed"}\n• UPI ID: ${upi}\n• Name: ${pn}\n• Link: ${uri}`;

    const out = document.getElementById("quick-upi-result");
    out.classList.remove("hidden");
    out.innerHTML = `
      <img class="qr-preview" src="/api/upi/qr?amount=${encodeURIComponent(amt)}&note=${encodeURIComponent(note)}&t=${Date.now()}" alt="UPI QR" />
      <div style="flex:1;min-width:240px;">
        <div class="code-box">${esc(msg)}</div>
        <button id="btn-copy-quick-upi" type="button" class="btn sm primary mt-14">Copy UPI Settlement Text</button>
      </div>
    `;
    document.getElementById("btn-copy-quick-upi").addEventListener("click", async () => {
      await navigator.clipboard.writeText(msg);
      toast("UPI details copied!");
    });
  });

  document.getElementById("btn-add-ledger").addEventListener("click", async () => {
    const entry_type = document.getElementById("ledger-type").value;
    const amount_inr = Number(document.getElementById("ledger-amount").value || 0);
    const note = document.getElementById("ledger-note").value.trim();
    if (amount_inr <= 0) return toast("Enter an amount > 0");
    await api("/api/ledger", { method: "POST", body: JSON.stringify({ entry_type, amount_inr, note }) });
    document.getElementById("ledger-amount").value = "";
    document.getElementById("ledger-note").value = "";
    toast("Ledger updated!");
    await refreshState();
  });

  document.getElementById("btn-add-feed").addEventListener("click", async () => {
    const name = document.getElementById("feed-name").value.trim();
    const url = document.getElementById("feed-url").value.trim();
    if (!name || !url) return toast("Enter feed name and RSS URL.");
    await api("/api/feeds", { method: "POST", body: JSON.stringify({ name, url }) });
    document.getElementById("feed-name").value = "";
    document.getElementById("feed-url").value = "";
    toast("Custom bounty feed added!");
    await refreshState();
  });

  document.getElementById("btn-refresh-state").addEventListener("click", refreshState);

  document.getElementById("btn-save-settings").addEventListener("click", async () => {
    try {
      await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          USER_UPI_ID: document.getElementById("set-upi-id").value.trim(),
          USER_PAYEE_NAME: document.getElementById("set-payee-name").value.trim(),
          ABLITERATION_MODEL: document.getElementById("set-ab-model").value,
          ABLITERATION_REASONING_EFFORT: document.getElementById("set-ab-effort").value,
          GEMINI_MODEL: document.getElementById("set-gem-model").value,
          CLOUDFLARE_AI_MODEL: document.getElementById("set-cf-model").value,
          OPENROUTER_MODEL: document.getElementById("set-or-model").value,
          AUTO_SCAN_INTERVAL_SEC: document.getElementById("set-interval").value,
          USER_SKILLS: document.getElementById("set-skills").value.trim(),
        }),
      });
      toast("Settings saved to .env!");
      await refreshState();
    } catch (err) {
      toast(`Error: ${err.message}`, 4500);
    }
  });

  document.getElementById("btn-test-providers").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const grid = document.getElementById("provider-health-grid");
    btn.disabled = true;
    btn.textContent = "Testing all keys live...";
    try {
      const health = await api("/api/providers/health");
      grid.innerHTML = Object.entries(health)
        .map(
          ([name, info]) => `
          <div class="kpi-card">
            <div class="kpi-label">${esc(name)}</div>
            <div class="muted-sm">${info.ok ? "✅" : "⚠️"} ${esc(info.detail)}</div>
          </div>
        `
        )
        .join("");
      toast("Provider health check finished!");
    } catch (err) {
      toast(`Health check failed: ${err.message}`, 4000);
    } finally {
      btn.disabled = false;
      btn.textContent = "Test All API Keys Live";
    }
  });
}

initEvents();
refreshState();
setInterval(refreshState, 15000);
