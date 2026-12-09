const state = {
  selectedRunId: null,
  runs: [],
  events: [],
};

const API_BASE_URL = String(window.NEXUS_API_BASE_URL || "").replace(/\/+$/, "");
const USE_BEARER_AUTH = window.NEXUS_AUTH_MODE === "bearer";
const ACCESS_TOKEN_KEY = "nexus_access_token";

async function api(path, options = {}) {
  const { headers = {}, ...requestOptions } = options;
  const requestHeaders = new Headers(headers);
  if (requestOptions.body && !requestHeaders.has("Content-Type")) {
    requestHeaders.set("Content-Type", "application/json");
  }
  if (USE_BEARER_AUTH) {
    const token = window.sessionStorage.getItem(ACCESS_TOKEN_KEY);
    if (token) requestHeaders.set("Authorization", `Bearer ${token}`);
  }
  const res = await fetch(`${API_BASE_URL}${path}`, {
    ...requestOptions,
    credentials: USE_BEARER_AUTH ? "omit" : "same-origin",
    headers: requestHeaders,
  });
  const data = await res.json();
  if (!res.ok) {
    const error = new Error(data.error || `HTTP ${res.status}`);
    error.status = res.status;
    throw error;
  }
  return data;
}

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

// Navigation tabs
const navButtons = [...document.querySelectorAll(".nav-btn")];

function activateTab(button, moveFocus = false) {
  navButtons.forEach((tab) => {
    const active = tab === button;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    document.getElementById(tab.getAttribute("aria-controls")).classList.toggle("active", active);
  });
  if (moveFocus) button.focus();
}

navButtons.forEach((button) => {
  button.addEventListener("click", () => activateTab(button));
  button.addEventListener("keydown", (event) => {
    const index = navButtons.indexOf(button);
    let nextIndex;
    if (event.key === "ArrowDown" || event.key === "ArrowRight") {
      nextIndex = (index + 1) % navButtons.length;
    } else if (event.key === "ArrowUp" || event.key === "ArrowLeft") {
      nextIndex = (index - 1 + navButtons.length) % navButtons.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = navButtons.length - 1;
    } else {
      return;
    }
    event.preventDefault();
    activateTab(navButtons[nextIndex], true);
  });
});

// Quick prompt chips
document.querySelectorAll(".chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    document.getElementById("goalInput").value = chip.dataset.prompt;
  });
});

// Launch autonomous run
document.getElementById("launchForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("goalInput");
  const goal = input.value.trim();
  if (!goal) return;
  const { run } = await api("/api/runs", {
    method: "POST",
    body: JSON.stringify({ goal }),
  });
  input.value = "";
  await refreshRuns();
  await selectRun(run.id);
});

document.getElementById("cancelRunBtn").addEventListener("click", async () => {
  if (!state.selectedRunId) return;
  await api(`/api/runs/${state.selectedRunId}/cancel`, { method: "POST" });
  await selectRun(state.selectedRunId);
});

document.getElementById("injectBtn").addEventListener("click", async () => {
  if (!state.selectedRunId) return;
  const input = document.getElementById("injectInput");
  const note = input.value.trim();
  if (!note) return;
  await api(`/api/runs/${state.selectedRunId}/inject`, {
    method: "POST",
    body: JSON.stringify({ note }),
  });
  input.value = "";
});

async function refreshHealth() {
  const health = await api("/api/health");
  document.getElementById("llmMeta").textContent =
    `LLM: ${health.active_llm.provider} (${health.active_llm.model})`;
  document.getElementById("toolsMeta").textContent =
    `Connected tools: ${health.tool_count} | Active runs: ${health.active_runs}`;

  const grid = document.getElementById("connectorsGrid");
  grid.innerHTML = health.connectors
    .map(
      (c) => `
      <div class="connector-card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <strong>${escapeHtml(c.name)}</strong>
          <span class="badge ${escapeHtml(c.status)}">${escapeHtml(c.status)}</span>
        </div>
        <div class="muted" style="margin-top:6px;">${escapeHtml(c.detail)}</div>
      </div>`
    )
    .join("");
}

async function refreshRuns() {
  const { runs } = await api("/api/runs");
  state.runs = runs;
  const list = document.getElementById("runsList");
  list.innerHTML = runs
    .map(
      (r) => `
      <button type="button" class="run-item ${r.id === state.selectedRunId ? "active" : ""}" data-id="${escapeHtml(r.id)}" aria-pressed="${r.id === state.selectedRunId}">
        <div class="run-item-goal">${escapeHtml(r.goal)}</div>
        <div class="run-item-meta">
          <span class="badge ${escapeHtml(r.status)}">${escapeHtml(r.status)}</span>
          <span>${r.adaptation_count ? `${r.adaptation_count} adapts` : r.provider}</span>
        </div>
      </button>`
    )
    .join("");

  list.querySelectorAll(".run-item").forEach((el) => {
    el.addEventListener("click", () => selectRun(el.dataset.id));
  });

  if (!state.selectedRunId && runs.length > 0) {
    await selectRun(runs[0].id);
  }
}

async function selectRun(runId) {
  state.selectedRunId = runId;
  const { run, events } = await api(`/api/runs/${runId}`);
  state.events = events;
  renderRun(run, events);
  await refreshRunsSelectionHighlight();
}

function refreshRunsSelectionHighlight() {
  document.querySelectorAll(".run-item").forEach((el) => {
    el.classList.toggle("active", el.dataset.id === state.selectedRunId);
    el.setAttribute("aria-pressed", String(el.dataset.id === state.selectedRunId));
  });
}

function renderRun(run, events) {
  const bar = document.getElementById("activeRunBar");
  bar.classList.remove("hidden");
  const badge = document.getElementById("runStatusBadge");
  badge.className = `badge ${run.status}`;
  badge.textContent = run.status;
  document.getElementById("runGoalTitle").textContent = run.goal;
  document.getElementById("runStats").textContent =
    ` · Steps: ${run.iteration_count} · Adaptations: ${run.adaptation_count}`;

  const plan = run.plan || {};
  const steps = plan.steps || [];
  document.getElementById("planRevision").textContent =
    `Rev ${plan.revision || 1}${plan.adaptation_reason ? " · Adapted" : ""}`;

  const planBox = document.getElementById("planSteps");
  if (steps.length === 0) {
    planBox.innerHTML = `<div class="empty-state">Generating multi-step plan...</div>`;
  } else {
    planBox.innerHTML = steps
      .map(
        (s, idx) => `
        <div class="step-card ${escapeHtml(s.status)}">
          <div class="step-title">
            <span>${idx + 1}. ${escapeHtml(s.title)}</span>
            <span class="badge">${escapeHtml(s.status)}</span>
          </div>
          <div class="step-desc">${escapeHtml(s.description)}</div>
          ${s.notes ? `<div class="muted" style="margin-top:4px;">Note: ${escapeHtml(s.notes)}</div>` : ""}
        </div>`
      )
      .join("");
  }

  document.getElementById("eventCount").textContent = `${events.length} events`;
  const trace = document.getElementById("eventTrace");
  trace.innerHTML = events
    .map(
      (ev) => `
      <div class="event-card">
        <div class="event-head">
          <span class="event-type ${escapeHtml(ev.event_type)}">${escapeHtml(ev.event_type)}</span>
          <span class="muted">${new Date(ev.timestamp).toLocaleTimeString()}</span>
        </div>
        <div class="event-msg">${escapeHtml(ev.message)}</div>
      </div>`
    )
    .join("");
  trace.scrollTop = trace.scrollHeight;

  const summaryCard = document.getElementById("summaryCard");
  if (run.summary || run.error) {
    summaryCard.classList.remove("hidden");
    document.getElementById("runSummaryText").textContent = run.summary || `Error: ${run.error}`;
  } else {
    summaryCard.classList.add("hidden");
  }
}

async function refreshApprovals() {
  const { approvals } = await api("/api/approvals?status=pending");
  const banner = document.getElementById("approvalsBanner");
  if (!approvals.length) {
    banner.classList.add("hidden");
    banner.innerHTML = "";
    return;
  }
  banner.classList.remove("hidden");
  banner.innerHTML = approvals
    .map(
      (a) => `
      <div class="approval-row">
        <div>
          <strong>Approval Required:</strong> <code>${escapeHtml(a.tool_name)}</code>
          — ${escapeHtml(a.reason)}
          <div class="muted">${escapeHtml(JSON.stringify(a.arguments))}</div>
        </div>
        <div style="display:flex;gap:8px;">
          <button class="btn primary small" data-approve="${a.id}">Approve</button>
          <button class="btn danger small" data-reject="${a.id}">Reject</button>
        </div>
      </div>`
    )
    .join("");

  banner.querySelectorAll("[data-approve]").forEach((btn) =>
    btn.addEventListener("click", () => resolveApproval(btn.dataset.approve, true))
  );
  banner.querySelectorAll("[data-reject]").forEach((btn) =>
    btn.addEventListener("click", () => resolveApproval(btn.dataset.reject, false))
  );
}

async function resolveApproval(id, approved) {
  await api(`/api/approvals/${id}/resolve`, {
    method: "POST",
    body: JSON.stringify({ approved }),
  });
  await refreshApprovals();
}

async function refreshTools() {
  const { tools } = await api("/api/tools");
  const box = document.getElementById("toolsTable");
  box.innerHTML = tools
    .map(
      (t) => `
      <div class="list-row">
        <div>
          <strong>${escapeHtml(t.name)}</strong>
          <span class="badge">${escapeHtml(t.category)}</span>
          <span class="badge">${escapeHtml(t.risk_level)}</span>
          <div class="muted">${escapeHtml(t.description)}</div>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          <button class="btn small" data-toggle-tool="${escapeHtml(t.name)}" data-enabled="${t.enabled}">
            ${t.enabled ? "Disable" : "Enable"}
          </button>
          ${t.category === "custom" ? `<button class="btn danger small" data-del-ct="${escapeHtml(t.name)}">Delete</button>` : ""}
        </div>
      </div>`
    )
    .join("");

  box.querySelectorAll("[data-toggle-tool]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const next = btn.dataset.enabled !== "true";
      await api(`/api/tools/${btn.dataset.toggleTool}/toggle`, {
        method: "POST",
        body: JSON.stringify({ enabled: next }),
      });
      await refreshTools();
      await refreshHealth();
    });
  });

  box.querySelectorAll("[data-del-ct]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/custom-tools/${btn.dataset.delCt}`, { method: "DELETE" });
      await refreshTools();
      await refreshHealth();
    });
  });
}

document.getElementById("customToolForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  await api("/api/custom-tools", {
    method: "POST",
    body: JSON.stringify({
      name: document.getElementById("ctName").value,
      endpoint_url: document.getElementById("ctUrl").value,
      method: document.getElementById("ctMethod").value,
      description: document.getElementById("ctDesc").value,
    }),
  });
  e.target.reset();
  await refreshTools();
  await refreshHealth();
});

async function refreshMemories(query = "") {
  const { memories } = await api(`/api/memories?q=${encodeURIComponent(query)}`);
  const box = document.getElementById("memoryList");
  if (!memories.length) {
    box.innerHTML = `<div class="empty-state">No memories stored yet.</div>`;
    return;
  }
  box.innerHTML = memories
    .map(
      (m) => `
      <div class="list-row">
        <div>
          <strong>${escapeHtml(m.key)}</strong>
          <div>${escapeHtml(m.value)}</div>
          <div class="muted">Tags: ${escapeHtml((m.tags || []).join(", ") || "none")}</div>
        </div>
        <button class="btn danger small" data-del-mem="${escapeHtml(m.key)}">Delete</button>
      </div>`
    )
    .join("");
  box.querySelectorAll("[data-del-mem]").forEach((btn) =>
    btn.addEventListener("click", async () => {
      await api(`/api/memories/${encodeURIComponent(btn.dataset.delMem)}`, { method: "DELETE" });
      await refreshMemories(document.getElementById("memSearch").value);
    })
  );
}

document.getElementById("memoryForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const tags = document
    .getElementById("memTags")
    .value.split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  await api("/api/memories", {
    method: "POST",
    body: JSON.stringify({
      key: document.getElementById("memKey").value,
      value: document.getElementById("memValue").value,
      tags,
    }),
  });
  e.target.reset();
  await refreshMemories();
});

document.getElementById("memSearch").addEventListener("input", (e) => {
  refreshMemories(e.target.value);
});

async function refreshSchedules() {
  const { schedules } = await api("/api/schedules");
  const box = document.getElementById("scheduleList");
  if (!schedules.length) {
    box.innerHTML = `<div class="empty-state">No recurring schedules configured.</div>`;
    return;
  }
  box.innerHTML = schedules
    .map(
      (s) => `
      <div class="list-row">
        <div>
          <strong>${escapeHtml(s.name)}</strong>
          <span class="badge ${s.enabled ? "connected" : ""}">${s.enabled ? "enabled" : "paused"}</span>
          <div>${escapeHtml(s.goal)}</div>
          <div class="muted">Every ${s.interval_seconds}s · Next: ${new Date(s.next_run_at).toLocaleString()}</div>
        </div>
        <div style="display:flex;gap:8px;">
          <button class="btn small" data-toggle-sched="${s.id}" data-enabled="${s.enabled}">${s.enabled ? "Pause" : "Resume"}</button>
          <button class="btn danger small" data-del-sched="${s.id}">Delete</button>
        </div>
      </div>`
    )
    .join("");
  box.querySelectorAll("[data-toggle-sched]").forEach((btn) =>
    btn.addEventListener("click", async () => {
      await api(`/api/schedules/${btn.dataset.toggleSched}/toggle`, {
        method: "POST",
        body: JSON.stringify({ enabled: btn.dataset.enabled !== "true" }),
      });
      await refreshSchedules();
    })
  );
  box.querySelectorAll("[data-del-sched]").forEach((btn) =>
    btn.addEventListener("click", async () => {
      await api(`/api/schedules/${btn.dataset.delSched}`, { method: "DELETE" });
      await refreshSchedules();
    })
  );
}

document.getElementById("scheduleForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  await api("/api/schedules", {
    method: "POST",
    body: JSON.stringify({
      name: document.getElementById("schedName").value,
      goal: document.getElementById("schedGoal").value,
      interval_seconds: Number(document.getElementById("schedInterval").value || 300),
    }),
  });
  e.target.reset();
  await refreshSchedules();
});

async function loadSettings() {
  const { settings } = await api("/api/settings");
  document.getElementById("setProvider").value = settings.provider || "auto";
  document.getElementById("setModel").value = settings.model || "";
  document.getElementById("setSafety").value = settings.safety_mode || "confirm_destructive";
  document.getElementById("setMaxSteps").value = settings.max_steps || 18;
  document.getElementById("setOpenaiUrl").value = settings.openai_base_url || "";
  document.getElementById("setOllamaUrl").value = settings.ollama_base_url || "";
  document.getElementById("setSmtpHost").value = settings.smtp_host || "";
  document.getElementById("setSmtpPort").value = settings.smtp_port || 587;
  document.getElementById("setSmtpUser").value = settings.smtp_user || "";
}

document.getElementById("settingsForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    provider: document.getElementById("setProvider").value,
    model: document.getElementById("setModel").value,
    safety_mode: document.getElementById("setSafety").value,
    max_steps: Number(document.getElementById("setMaxSteps").value || 18),
    openai_base_url: document.getElementById("setOpenaiUrl").value,
    ollama_base_url: document.getElementById("setOllamaUrl").value,
    smtp_host: document.getElementById("setSmtpHost").value,
    smtp_port: Number(document.getElementById("setSmtpPort").value || 587),
    smtp_user: document.getElementById("setSmtpUser").value,
  };
  const secretMap = [
    ["setGeminiKey", "gemini_api_key"],
    ["setOpenaiKey", "openai_api_key"],
    ["setAnthropicKey", "anthropic_api_key"],
    ["setGithubToken", "github_token"],
    ["setSlackUrl", "slack_webhook_url"],
    ["setDiscordUrl", "discord_webhook_url"],
    ["setSmtpPass", "smtp_pass"],
  ];
  for (const [elId, key] of secretMap) {
    const val = document.getElementById(elId).value.trim();
    if (val) payload[key] = val;
  }
  await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
  document.getElementById("settingsSavedMsg").textContent = "Saved and reconnected.";
  await refreshHealth();
});

function connectSSE() {
  const es = new EventSource("/api/events");
  const dot = document.getElementById("sseDot");
  const label = document.getElementById("sseLabel");

  es.addEventListener("connected", () => {
    dot.classList.add("online");
    label.textContent = "Live Event Stream";
  });

  es.addEventListener("agent_event", async (msg) => {
    const evt = JSON.parse(msg.data);
    if (evt.run_id === state.selectedRunId) {
      await selectRun(evt.run_id);
    } else {
      await refreshRuns();
    }
    if (evt.event_type === "approval_required" || evt.event_type === "approval_resolved") {
      await refreshApprovals();
    }
    if (evt.event_type === "task_completed" || evt.event_type === "task_failed") {
      await refreshMemories();
      await refreshHealth();
    }
  });

  es.onerror = () => {
    dot.classList.remove("online");
    label.textContent = "Reconnecting...";
  };
}

function connectPolling() {
  const dot = document.getElementById("sseDot");
  const label = document.getElementById("sseLabel");
  const completedRuns = new Map(
    state.runs.map((run) => [run.id, Boolean(run.completed_at)]),
  );
  let polling = false;

  const poll = async () => {
    if (polling) return;
    polling = true;
    try {
      await refreshRuns();
      if (state.selectedRunId) await selectRun(state.selectedRunId);
      await refreshApprovals();

      const completedNewRun = state.runs.some((run) => {
        const wasCompleted = completedRuns.get(run.id) || false;
        completedRuns.set(run.id, Boolean(run.completed_at));
        return !wasCompleted && Boolean(run.completed_at);
      });
      if (completedNewRun) {
        await Promise.all([refreshMemories(), refreshHealth()]);
      }

      dot.classList.add("online");
      label.textContent = "Updates every 3 seconds";
    } catch (error) {
      dot.classList.remove("online");
      label.textContent = `Polling error: ${error.message}`;
    } finally {
      polling = false;
    }
  };

  void poll();
  window.setInterval(() => void poll(), 3000);
}

async function authenticate() {
  const { required } = await api("/api/auth");
  if (!required) return true;

  if (USE_BEARER_AUTH && window.sessionStorage.getItem(ACCESS_TOKEN_KEY)) {
    try {
      await api("/api/settings");
      return true;
    } catch (error) {
      if (error.status !== 401) throw error;
      window.sessionStorage.removeItem(ACCESS_TOKEN_KEY);
    }
  }

  while (true) {
    const token = window.prompt("Enter the NexusAgent access token to continue.");
    if (token === null) return false;
    try {
      await api("/api/auth", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      if (USE_BEARER_AUTH) {
        window.sessionStorage.setItem(ACCESS_TOKEN_KEY, token);
      }
      return true;
    } catch (error) {
      window.alert(error.message);
    }
  }
}

async function init() {
  try {
    if (!(await authenticate())) {
      document.getElementById("sseLabel").textContent = "Sign-in required";
      return;
    }
    await Promise.all([
      refreshHealth(),
      refreshRuns(),
      refreshApprovals(),
      refreshTools(),
      refreshMemories(),
      refreshSchedules(),
      loadSettings(),
    ]);
    if (window.NEXUS_EVENT_MODE === "polling") {
      connectPolling();
    } else {
      connectSSE();
    }
  } catch (error) {
    document.getElementById("sseLabel").textContent = `Unable to load Mission Control: ${error.message}`;
  }
}

init();
