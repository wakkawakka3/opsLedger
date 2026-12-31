const state = {
  conversationId: null,
  activeOrderId: null,
  orders: [],
  chaosMode: false,
  pendingApproval: null,
  lastExecutedPayload: null,
  sending: false,
};

const el = (id) => document.getElementById(id);

function escapeHtml(raw) {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatInlineMarkdown(text) {
  let safe = escapeHtml(text);
  safe = safe.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  safe = safe.replace(/`([^`]+)`/g, "<code>$1</code>");
  return safe;
}

function showBanner(message, kind = "info") {
  const banner = el("global-banner");
  if (!message) {
    banner.classList.add("hidden");
    return;
  }
  banner.textContent = message;
  banner.className = `banner ${kind}`;
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let detail = `Request failed (${res.status})`;
    try {
      const errBody = await res.json();
      detail = errBody.detail || errBody.message || detail;
    } catch (_) {
      // ignore non-JSON errors
    }
    throw new Error(detail);
  }
  return res.json();
}

function setChaosUI(enabled) {
  state.chaosMode = Boolean(enabled);
  el("chaos-toggle").checked = state.chaosMode;
  el("chaos-dot").classList.toggle("active", state.chaosMode);
  const stateText = el("chaos-state-text");
  stateText.textContent = state.chaosMode ? "ON" : "OFF";
  stateText.classList.toggle("active", state.chaosMode);

  if (state.chaosMode) {
    showBanner(
      "Chaos Mode is active: ORD-5030 returns HTTP 503 on attempts 1–2 before recovering; ORD-5040 cancels shipment then times out on refund.",
      "warn"
    );
  } else {
    showBanner("");
  }
}

async function loadHealth() {
  const data = await apiFetch("/api/health");
  const llmPill = el("llm-pill");
  if (data.gemini_configured) {
    const modePrefix = data.gemini_use_vertexai ? "Vertex" : "Gemini";
    llmPill.textContent = `${modePrefix}: ${data.gemini_model} · ${data.retrieval_mode || "hybrid_rrf"}`;
    llmPill.className = "pill pill-ok";
  } else {
    llmPill.textContent = `Deterministic Mode · ${data.retrieval_mode || "hybrid_rrf"}`;
    llmPill.className = "pill pill-warn";
    llmPill.title = "Set GEMINI_API_KEY in .env to enable Gemini synthesis.";
  }
  el("escalation-count").textContent = data.open_escalations;
  el("escalations-tab-badge").textContent = data.open_escalations;
  setChaosUI(data.chaos_mode);
}

function statusBadgeClass(status) {
  switch (status) {
    case "succeeded":
    case "delivered":
    case "refunded":
    case "cancelled_refunded":
    case "ok":
      return "badge-ok";
    case "partially_refunded":
    case "approval_required":
      return "badge-accent";
    case "processing":
    case "in_transit":
    case "pending":
      return "badge-info";
    case "escalated":
    case "cancelled_refund_pending":
    case "timeout_pending_reconciliation":
    case "high":
    case "medium":
      return "badge-warn";
    case "failed":
    case "blocked":
    case "denied":
    case "critical":
      return "badge-danger";
    default:
      return "badge-neutral";
  }
}

function renderOrdersTable() {
  const q = el("order-search").value.trim().toLowerCase();
  const rows = state.orders.filter((o) => {
    if (!q) return true;
    const hay = `${o.id} ${o.customer_name} ${o.customer_tier} ${o.customer_region} ${o.item_name} ${o.status} ${o.chaos_scenario || ""}`.toLowerCase();
    return hay.includes(q);
  });

  el("orders-count-badge").textContent = state.orders.length;
  const tbody = el("orders-tbody");
  if (rows.length === 0) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--text-muted);text-align:center;padding:20px;">No matching orders.</td></tr>`;
    return;
  }

  tbody.innerHTML = rows
    .map((o) => {
      const total = (Number(o.item_subtotal) + Number(o.shipping_fee)).toFixed(2);
      const flags = [];
      if (o.chaos_scenario) flags.push(`<span class="badge badge-warn">${escapeHtml(o.chaos_scenario)}</span>`);
      if (o.injection_detected) flags.push(`<span class="badge badge-danger">injection</span>`);
      if (o.fraud_flag) flags.push(`<span class="badge badge-danger">fraud</span>`);
      if (o.chargeback_open) flags.push(`<span class="badge badge-warn">chargeback</span>`);
      if (o.category === "damaged" || o.item_condition === "damaged" || o.item_condition === "defective") {
        flags.push(`<span class="badge badge-info">${escapeHtml(o.item_condition)}</span>`);
      }
      if (o.active_refund_status === "timeout_pending_reconciliation") {
        flags.push(`<span class="badge badge-warn">reconcile</span>`);
      }
      return `
        <tr>
          <td>
            <span class="mono">${escapeHtml(o.id)}</span>
            <span class="sub-line">${escapeHtml(o.placed_date || "")}</span>
          </td>
          <td>
            ${escapeHtml(o.customer_name)}
            <span class="sub-line">${escapeHtml(o.customer_tier)} · ${escapeHtml(o.customer_region)}</span>
          </td>
          <td>
            ${escapeHtml(o.item_name)}
            <span class="sub-line">${escapeHtml(o.category)} · ${escapeHtml(o.item_condition)}</span>
          </td>
          <td class="num mono">
            $${total}
            <span class="sub-line">ship $${escapeHtml(o.shipping_fee)}</span>
          </td>
          <td><span class="badge ${statusBadgeClass(o.status)}">${escapeHtml(o.status)}</span></td>
          <td><div class="flag-stack">${flags.join("") || `<span class="sub-line">—</span>`}</div></td>
          <td>
            <button class="btn btn-ghost btn-sm inspect-order-btn" data-order-id="${escapeHtml(o.id)}" type="button">
              Inspect
            </button>
          </td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll(".inspect-order-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.orderId;
      sendMessage(`Check refund eligibility for ${id}.`);
    });
  });
}

async function loadOrders() {
  state.orders = await apiFetch("/api/orders");
  renderOrdersTable();
}

async function loadRefunds() {
  const refunds = await apiFetch("/api/refunds");
  el("refunds-count-badge").textContent = refunds.length;
  const tbody = el("refunds-tbody");
  if (refunds.length === 0) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--text-muted);text-align:center;padding:20px;">No refunds recorded.</td></tr>`;
    return;
  }

  tbody.innerHTML = refunds
    .map(
      (r) => `
      <tr>
        <td><span class="mono">${escapeHtml(r.id)}</span></td>
        <td><span class="mono">${escapeHtml(r.order_id)}</span></td>
        <td class="num mono">$${escapeHtml(r.approved_amount)}</td>
        <td class="mono">fee $${escapeHtml(r.restocking_fee)}<span class="sub-line">ship $${escapeHtml(r.shipping_refunded)}</span></td>
        <td class="mono">${escapeHtml(r.attempts)}</td>
        <td><span class="mono" title="${escapeHtml(r.idempotency_key)}">${escapeHtml(r.idempotency_key.slice(0, 22))}${r.idempotency_key.length > 22 ? "…" : ""}</span></td>
        <td><span class="badge ${statusBadgeClass(r.status)}">${escapeHtml(r.status)}</span></td>
      </tr>
    `
    )
    .join("");
}

async function loadEscalations() {
  const rows = await apiFetch("/api/escalations");
  el("escalation-count").textContent = rows.length;
  el("escalations-tab-badge").textContent = rows.length;
  const tbody = el("escalations-tbody");
  if (rows.length === 0) {
    tbody.innerHTML = `<tr><td colspan="5" style="color:var(--text-muted);text-align:center;padding:20px;">No open escalations.</td></tr>`;
    return;
  }

  tbody.innerHTML = rows
    .map(
      (e) => `
      <tr>
        <td class="mono">${escapeHtml(e.id)}</td>
        <td><span class="badge badge-neutral">${escapeHtml(e.category)}</span></td>
        <td><span class="badge ${statusBadgeClass(e.severity)}">${escapeHtml(e.severity)}</span></td>
        <td class="mono">${escapeHtml(e.order_id || "—")}</td>
        <td>${escapeHtml(e.summary)}</td>
      </tr>
    `
    )
    .join("");
}

async function loadPolicies() {
  const docs = await apiFetch("/api/policies");
  el("policies-count-badge").textContent = docs.length;
  el("policies-list").innerHTML = docs
    .map(
      (doc) => `
      <div class="policy-card">
        <div class="policy-card-head">
          <div>
            <span class="badge badge-accent mono">${escapeHtml(doc.doc_id)}</span>
            <span class="policy-title">${escapeHtml(doc.title)}</span>
          </div>
          <span class="mono" style="color:var(--text-muted)">eff. ${escapeHtml(doc.effective_date)} · p${escapeHtml(doc.priority)}</span>
        </div>
        <ul class="policy-sec-list">
          ${doc.sections
            .map(
              (s) => `
              <li>
                <span><code class="mono">${escapeHtml(s.section_id)}</code> ${escapeHtml(s.section_title)}</span>
                ${s.supersedes && s.supersedes.length ? `<span class="badge badge-warn">overrides ${s.supersedes.length}</span>` : ""}
              </li>`
            )
            .join("")}
        </ul>
      </div>
    `
    )
    .join("");
}

async function loadMetrics() {
  const m = await apiFetch("/api/metrics");
  el("met-tickets").textContent = String(m.tickets_count);
  el("met-latency").textContent = `${m.p50_latency_ms} / ${m.p95_latency_ms} ms`;
  el("met-tokens").textContent = String(m.avg_tokens_per_ticket);
  el("met-cost").textContent = `$${Number(m.total_cost_usd || 0).toFixed(4)}`;
  el("met-grounding").textContent = `${m.grounding_blocks} blk / ${m.grounding_checks}`;
}

async function refreshLedger() {
  await Promise.all([loadOrders(), loadRefunds(), loadEscalations(), loadMetrics()]);
}

function clearEmptyChat() {
  const empty = el("chat-messages").querySelector(".empty-chat");
  if (empty) empty.remove();
}

function scrollChatBottom() {
  const container = el("chat-messages");
  container.scrollTop = container.scrollHeight;
}

function appendUserMessage(text) {
  clearEmptyChat();
  const node = document.createElement("div");
  node.className = "msg msg-user";
  node.textContent = text;
  el("chat-messages").appendChild(node);
  scrollChatBottom();
}

function appendSystemReceipt(text, kind = "ok") {
  clearEmptyChat();
  const node = document.createElement("div");
  node.className = `msg-system-receipt ${kind}`;
  node.textContent = text;
  el("chat-messages").appendChild(node);
  scrollChatBottom();
}

function appendAssistantMessage(data) {
  clearEmptyChat();
  const node = document.createElement("div");
  const status = data.status || "ok";
  node.className = `msg msg-assistant status-${status}`;

  const citationsHtml = (data.citations || [])
    .map((c) => `<span class="cit-badge">${escapeHtml(c)}</span>`)
    .join("");

  const stepsHtml =
    data.trace_steps && data.trace_steps.length
      ? `
        <div class="trace-section-title">Step Timings</div>
        <table class="trace-table">
          <thead><tr><th>Step</th><th>ms</th><th>Detail</th></tr></thead>
          <tbody>
            ${data.trace_steps
              .map(
                (s) => `<tr><td>${escapeHtml(s.step)}</td><td>${escapeHtml(s.duration_ms)}</td><td>${escapeHtml(s.detail || "")}</td></tr>`
              )
              .join("")}
          </tbody>
        </table>
      `
      : "";

  const chunksHtml =
    data.retrieved_chunks && data.retrieved_chunks.length
      ? `
        <div class="trace-section-title">Retrieved Chunks (BM25 + Vector → RRF)</div>
        <table class="trace-table">
          <thead><tr><th>Citation</th><th>KW</th><th>Vec</th><th>RRF</th></tr></thead>
          <tbody>
            ${data.retrieved_chunks
              .map(
                (c) => `<tr><td>${escapeHtml(c.citation)}</td><td>${escapeHtml(c.keyword_score)} (#${escapeHtml(c.keyword_rank ?? "-")})</td><td>${escapeHtml(c.vector_score)} (#${escapeHtml(c.vector_rank ?? "-")})</td><td>${escapeHtml(c.rrf_score)}</td></tr>`
              )
              .join("")}
          </tbody>
        </table>
      `
      : "";

  const gc = data.grounding_check;
  const gcLabel = gc ? (gc.blocked ? "grounding: BLOCKED" : "grounding: PASS") : "grounding: n/a";
  const costStr = `$${Number(data.estimated_cost_usd || 0).toFixed(5)}`;
  const latStr = data.total_latency_ms !== undefined ? `${data.total_latency_ms}ms` : "—";
  const tokStr = `${data.total_tokens || 0} tok`;

  const hasTrace = (data.tool_calls && data.tool_calls.length) || (data.trace_steps && data.trace_steps.length);
  const traceHtml = hasTrace
    ? `
      <details class="tool-trace">
        <summary>Execution trace (${latStr} · ${tokStr} · ${costStr} · ${gcLabel} · ${data.steps_used || 1}/${data.max_steps || 8} steps)</summary>
        ${stepsHtml}
        ${chunksHtml}
        ${gc && gc.issues && gc.issues.length ? `<div class="trace-section-title">Grounding Issues</div><pre>${escapeHtml(JSON.stringify(gc.issues, null, 2))}</pre>` : ""}
        ${data.tool_calls && data.tool_calls.length ? `<div class="trace-section-title">Tool Calls (JSON)</div><pre>${escapeHtml(JSON.stringify(data.tool_calls, null, 2))}</pre>` : ""}
      </details>
    `
    : "";

  const approveBtnHtml = data.approval_request
    ? `<div class="msg-actions">
         <button class="btn btn-primary btn-sm approve-action-btn" type="button">
           Review &amp; Approve (${escapeHtml(data.approval_request.currency)} ${escapeHtml(data.approval_request.calculated_refund)})
         </button>
       </div>`
    : "";

  const statusLabel = status.replace(/_/g, " ");
  node.innerHTML = `
    <div class="msg-header">
      <span class="msg-sender">OpsLedger</span>
      <span class="badge ${statusBadgeClass(status)}">${escapeHtml(statusLabel)}</span>
    </div>
    <div class="msg-body">${formatInlineMarkdown(data.reply || "")}</div>
    ${citationsHtml ? `<div class="msg-citations">${citationsHtml}</div>` : ""}
    ${approveBtnHtml}
    ${traceHtml}
  `;

  if (data.approval_request) {
    node.querySelector(".approve-action-btn").addEventListener("click", () => {
      openApprovalModal(data.approval_request);
    });
  }

  el("chat-messages").appendChild(node);
  scrollChatBottom();
}

async function sendMessage(text) {
  const clean = text.trim();
  if (!clean || state.sending) return;

  state.sending = true;
  el("send-btn").disabled = true;
  appendUserMessage(clean);
  el("chat-input").value = "";

  const loader = document.createElement("div");
  loader.className = "loading-row";
  loader.textContent = "Checking order records and policy precedence…";
  el("chat-messages").appendChild(loader);
  scrollChatBottom();

  try {
    const data = await apiFetch("/api/chat", {
      method: "POST",
      body: JSON.stringify({
        message: clean,
        conversation_id: state.conversationId,
      }),
    });
    loader.remove();

    state.conversationId = data.conversation_id;
    state.activeOrderId = data.active_order_id;
    el("session-id-label").textContent = state.conversationId;

    const badge = el("active-order-badge");
    if (state.activeOrderId) {
      badge.textContent = state.activeOrderId;
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }

    appendAssistantMessage(data);

    // Refresh escalations and live telemetry after every turn
    loadMetrics();
    if (data.escalations && data.escalations.length) {
      loadEscalations();
    }
  } catch (err) {
    loader.remove();
    appendSystemReceipt(`Error: ${err.message}`, "err");
  } finally {
    state.sending = false;
    el("send-btn").disabled = false;
    el("chat-input").focus();
  }
}

function generateIdempotencyKey(orderId) {
  const rand = Math.random().toString(36).slice(2, 8).toUpperCase();
  return `idem-${orderId}-${Date.now().toString(36)}-${rand}`;
}

function openApprovalModal(req) {
  state.pendingApproval = req;
  state.lastExecutedPayload = null;

  el("m-order-id").textContent = req.order_id;
  el("m-action-type").textContent = req.action_type;
  el("m-subtotal").textContent = `${req.currency} ${req.item_subtotal}`;
  el("m-restocking").textContent = `-${req.currency} ${req.restocking_fee}`;
  el("m-intercept").textContent = `-${req.currency} ${req.intercept_fee}`;
  el("m-shipping").textContent = `+${req.currency} ${req.shipping_refunded}`;
  el("m-total").textContent = `${req.currency} ${req.calculated_refund}`;
  el("m-idempotency-key").value = generateIdempotencyKey(req.order_id);
  el("m-citations").innerHTML = (req.applied_policies || [])
    .map((c) => `<span class="cit-badge">${escapeHtml(c)}</span>`)
    .join("");

  const warnBox = el("modal-chaos-warning");
  if (state.chaosMode && req.chaos_scenario) {
    warnBox.textContent =
      req.chaos_scenario === "transient_503"
        ? "Chaos Mode ON: payment gateway will fail with HTTP 503 on attempts 1–2 and retry with exponential backoff."
        : "Chaos Mode ON: shipment cancellation will succeed, then the payment gateway will time out to demonstrate partial-state handling.";
    warnBox.classList.remove("hidden");
  } else {
    warnBox.classList.add("hidden");
  }

  el("modal-result").classList.add("hidden");
  el("modal-replay-btn").classList.add("hidden");
  el("modal-confirm-btn").disabled = false;
  el("modal-confirm-btn").textContent = "Confirm & Execute";
  el("approval-modal").classList.remove("hidden");
}

function closeApprovalModal() {
  el("approval-modal").classList.add("hidden");
}

async function runRefundExecution(payload) {
  const resultBox = el("modal-result");
  const confirmBtn = el("modal-confirm-btn");
  confirmBtn.disabled = true;
  confirmBtn.textContent = "Executing…";
  resultBox.classList.add("hidden");

  try {
    const res = await apiFetch("/api/refunds/execute", {
      method: "POST",
      body: JSON.stringify(payload),
    });

    state.lastExecutedPayload = payload;
    let kind = "ok";
    if (res.outcome === "partial_failure_escalated" || res.outcome === "idempotent_replay") {
      kind = "warn";
    } else if (!res.ok) {
      kind = "err";
    }

    const attemptsInfo =
      res.attempt_log && res.attempt_log.length
        ? `\nAttempts: ${res.attempt_log
            .map((a) => `#${a.attempt} ${a.status}${a.http_status ? ` (${a.http_status})` : ""}`)
            .join(" → ")}`
        : "";

    resultBox.textContent = `${res.message}${attemptsInfo}`;
    resultBox.className = `modal-result ${kind}`;
    resultBox.style.whiteSpace = "pre-line";
    resultBox.classList.remove("hidden");

    el("modal-replay-btn").classList.remove("hidden");
    confirmBtn.textContent = "Executed";
    appendSystemReceipt(
      `[${res.outcome}] ${res.message}`,
      kind
    );
    await refreshLedger();
  } catch (err) {
    resultBox.textContent = `Execution error: ${err.message}`;
    resultBox.className = "modal-result err";
    resultBox.classList.remove("hidden");
    confirmBtn.disabled = false;
    confirmBtn.textContent = "Confirm & Execute";
  }
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const active = b.dataset.tab === tabName;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".tab-content").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `tab-${tabName}`);
  });
}

function resetSession() {
  state.conversationId = null;
  state.activeOrderId = null;
  el("session-id-label").textContent = "New session";
  el("active-order-badge").classList.add("hidden");
  el("chat-messages").innerHTML = `
    <div class="empty-chat">
      <div class="empty-title">New session started</div>
      <p class="empty-copy">Enter an order ID, ask a policy question, or select a scenario above.</p>
    </div>
  `;
}

function bindEvents() {
  el("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendMessage(el("chat-input").value);
  });

  el("chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage(el("chat-input").value);
    }
  });

  el("new-session-btn").addEventListener("click", resetSession);
  el("order-search").addEventListener("input", renderOrdersTable);
  el("refresh-ledger-btn").addEventListener("click", refreshLedger);
  el("escalations-pill").addEventListener("click", () => switchTab("escalations"));

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  el("chaos-toggle").addEventListener("change", async (e) => {
    const target = e.target.checked;
    try {
      const res = await apiFetch("/api/chaos", {
        method: "POST",
        body: JSON.stringify({ enabled: target }),
      });
      setChaosUI(res.enabled);
    } catch (err) {
      e.target.checked = !target;
      showBanner(`Could not toggle Chaos Mode: ${err.message}`, "error");
    }
  });

  document.querySelectorAll(".preset-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (btn.dataset.chaos === "true" && !state.chaosMode) {
        try {
          const res = await apiFetch("/api/chaos", {
            method: "POST",
            body: JSON.stringify({ enabled: true }),
          });
          setChaosUI(res.enabled);
        } catch (err) {
          showBanner(`Could not enable Chaos Mode: ${err.message}`, "error");
        }
      }
      sendMessage(btn.dataset.prompt);
    });
  });

  el("modal-close-btn").addEventListener("click", closeApprovalModal);
  el("modal-cancel-btn").addEventListener("click", closeApprovalModal);
  el("approval-modal").addEventListener("click", (e) => {
    if (e.target === el("approval-modal")) closeApprovalModal();
  });

  el("modal-confirm-btn").addEventListener("click", () => {
    if (!state.pendingApproval) return;
    runRefundExecution({
      order_id: state.pendingApproval.order_id,
      approval_token: state.pendingApproval.approval_token,
      idempotency_key: el("m-idempotency-key").value.trim(),
      approved_by: el("m-operator").value.trim() || "ops_operator",
    });
  });

  el("modal-replay-btn").addEventListener("click", () => {
    if (!state.lastExecutedPayload) return;
    runRefundExecution(state.lastExecutedPayload);
  });
}

async function init() {
  bindEvents();
  try {
    await Promise.all([loadHealth(), refreshLedger(), loadPolicies()]);
  } catch (err) {
    showBanner(`Failed to connect to OpsLedger API: ${err.message}`, "error");
  }
}

init();
