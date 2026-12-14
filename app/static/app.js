const roleSelect = document.querySelector("#role");
const roleNote = document.querySelector("#role-note");
const statusNode = document.querySelector("#status");
const transcript = document.querySelector("#transcript");
const welcome = document.querySelector("#welcome");
const answerActions = document.querySelector("#answer-actions");
const form = document.querySelector("#ask-form");
const questionBox = document.querySelector("#question");
const askButton = document.querySelector("#ask-button");
let activeThread = "";

const ROLE_NOTES = {
  national_director: "全国总监可以看全部区域。手机号仍会脱敏。",
  east_ops: "华东运营只能看到华东。成本列和原始订单表不可见。",
};

roleSelect.addEventListener("change", () => {
  activeThread = "";
  transcript.querySelectorAll(".option").forEach((button) => { button.disabled = true; });
  roleNote.textContent = ROLE_NOTES[roleSelect.value] || "";
});

document.querySelectorAll("[data-question]").forEach((button) => {
  button.addEventListener("click", () => {
    questionBox.value = button.dataset.question;
    questionBox.focus();
  });
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const question = questionBox.value.trim();
  if (!question || askButton.disabled) return;
  welcome.hidden = true;
  transcript.querySelectorAll(".option").forEach((button) => { button.disabled = true; });
  const turn = document.createElement("section");
  turn.className = "turn";
  transcript.appendChild(turn);
  appendBubble(turn, "你", question, "user");
  questionBox.value = "";
  await runTurn(turn, "/api/ask", { question, role: roleSelect.value, thread_id: activeThread || null });
});

async function runTurn(turn, url, payload) {
  setBusy(true);
  statusNode.textContent = "正在处理当前问题";
  const pending = appendBubble(turn, "分析助手", "正在查数…", "pending");
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(120_000),
    });
    const body = await response.json();
    if (!response.ok) {
      appendBubble(turn, "系统", body.detail || "请求失败。", "error");
      return;
    }
    renderResult(turn, body);
  } catch (error) {
    const message = error.name === "TimeoutError"
      ? "等待超过两分钟，请重新发送问题。"
      : "未收到本地服务的有效响应，请重试。";
    appendBubble(turn, "系统", message, "error");
  } finally {
    pending.remove();
    statusNode.textContent = "";
    setBusy(false);
  }
}

function renderResult(turn, body) {
  if (body.status === "error") {
    if (body.code === "THREAD_EXPIRED") activeThread = "";
    appendBubble(turn, "系统", body.message || "这次没有完成。", "error");
    return;
  }
  if (body.status === "clarify") {
    activeThread = "";
    renderClarify(turn, body.thread_id, body.clarify || {});
    return;
  }
  activeThread = body.thread_id || "";
  const answer = appendBubble(turn, "分析助手", body.answer || "这次没有形成文字回答。", "answer");
  answer.appendChild(renderActions(body));
}

function renderClarify(turn, threadId, clarify) {
  const bubble = appendBubble(turn, "分析助手", clarify.question || "请选择口径", "answer");
  const clarifyBox = document.createElement("div");
  clarifyBox.className = "clarify";
  bubble.appendChild(clarifyBox);
  (clarify.options || []).forEach((option) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "option";
    button.innerHTML = `<span>${escapeHtml(option.label || option.id)}</span><small>${escapeHtml(option.expr || "")} ${escapeHtml(option.note || "")}</small>`;
    button.addEventListener("click", () => {
      if (askButton.disabled) return;
      clarifyBox.querySelectorAll("button").forEach((item) => { item.disabled = true; });
      appendBubble(turn, "你", option.label || option.id, "user");
      runTurn(turn, `/api/sessions/${threadId}/resume`, { choice: option.id });
    });
    clarifyBox.appendChild(button);
  });
}

function renderActions(body) {
  const actions = answerActions.content.cloneNode(true);
  const chartPanel = actions.querySelector("[data-chart-panel]");
  const tracePanel = actions.querySelector("[data-trace-panel]");
  renderChart(chartPanel, body.chart);
  renderTraces(tracePanel, body.tools || []);
  actions.querySelector(".evidence").hidden = chartPanel.hidden && tracePanel.hidden;

  const feedback = actions.querySelector(".feedback");
  const feedbackStatus = feedback.querySelector(".note");
  const votes = feedback.querySelectorAll("[data-vote]");
  votes.forEach((button) => {
    button.addEventListener("click", () => {
      votes.forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
      feedbackStatus.textContent = "";
    });
  });
  feedback.addEventListener("submit", async (event) => {
    event.preventDefault();
    const selected = feedback.querySelector("[aria-pressed='true']");
    if (!selected) {
      feedbackStatus.textContent = "请先选择有用或没用。";
      return;
    }
    const submit = feedback.querySelector("[type='submit']");
    submit.disabled = true;
    try {
      const response = await fetch("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: AbortSignal.timeout(10_000),
        body: JSON.stringify({
          thread_id: body.thread_id,
          vote: selected.dataset.vote,
          reason: feedback.elements.reason.value,
        }),
      });
      feedbackStatus.textContent = response.ok ? "已记下反馈。" : "反馈未保存，请重试。";
    } catch {
      feedbackStatus.textContent = "反馈未保存，请重试。";
    } finally {
      submit.disabled = false;
    }
  });
  return actions;
}

function renderChart(chartPanel, chart) {
  const chartNode = chartPanel.querySelector("[data-chart]");
  if (!chart || !Array.isArray(chart.items) || chart.items.length === 0) {
    chartPanel.hidden = true;
    return;
  }
  chartPanel.hidden = false;
  const max = Math.max(...chart.items.map((item) => Math.abs(Number(item.delta) || 0)), 1);
  chart.items.forEach((item) => {
    const delta = Number(item.delta) || 0;
    const row = document.createElement("div");
    row.className = "bar-row";
    const label = document.createElement("span");
    label.textContent = String(item.key);
    const track = document.createElement("div");
    track.className = "bar-track";
    const fill = document.createElement("div");
    fill.className = delta > 0 ? "bar-fill rise" : "bar-fill";
    fill.style.width = `${Math.max(4, (Math.abs(delta) / max) * 100)}%`;
    track.appendChild(fill);
    const value = document.createElement("span");
    const direction = delta < 0 ? "下降" : delta > 0 ? "上升" : "持平";
    value.textContent = `${direction} ${formatNumber(delta)}`;
    row.append(label, track, value);
    chartNode.appendChild(row);
  });

  const table = document.createElement("table");
  table.className = "chart-table";
  const caption = document.createElement("caption");
  caption.textContent = `${chart.metric}，${chart.base_period} → ${chart.current_period}`;
  table.appendChild(caption);
  table.insertAdjacentHTML("beforeend", "<thead><tr><th>维度</th><th>对比期</th><th>当前期</th><th>变化</th><th>相当于净变化</th></tr></thead>");
  const tbody = document.createElement("tbody");
  chart.items.forEach((item) => {
    const tr = document.createElement("tr");
    [item.key, formatNumber(item.base), formatNumber(item.current), formatNumber(item.delta), formatShare(item.share)]
      .forEach((cell) => {
        const td = document.createElement("td");
        td.textContent = String(cell);
        tr.appendChild(td);
      });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  chartNode.appendChild(table);
}

function renderTraces(tracePanel, tools) {
  const tracesNode = tracePanel.querySelector("[data-traces]");
  if (!tools.length) {
    tracePanel.hidden = true;
    return;
  }
  tracePanel.hidden = false;
  tools.forEach((tool) => {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = tool.name || "tool";
    const pre = document.createElement("pre");
    pre.textContent = tool.content || "";
    details.append(summary, pre);
    tracesNode.appendChild(details);
  });
}

function appendBubble(turn, who, text, kind) {
  const block = document.createElement("article");
  block.className = `bubble ${kind}`;
  const label = document.createElement("p");
  label.className = "who";
  label.textContent = who;
  const body = document.createElement("p");
  body.className = "message";
  body.innerHTML = escapeHtml(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  block.append(label, body);
  turn.appendChild(block);
  block.scrollIntoView({ block: "nearest" });
  return block;
}

function setBusy(busy) {
  askButton.disabled = busy;
  roleSelect.disabled = busy;
  form.setAttribute("aria-busy", busy ? "true" : "false");
}

function formatNumber(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "-";
  return number.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

function formatShare(value) {
  if (value === null || value === undefined) return "-";
  return `${(Number(value) * 100).toFixed(1)}%`;
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "\"": "&quot;",
    "'": "&#39;",
  }[char]));
}
