/* =========================================================================
   右栏：执行过程
   实时展示模型每一轮调用了哪些工具（本地 / MCP）、参数、返回与耗时。
   历史回放时从消息里重建（没有耗时数据，只显示结构）。
   ========================================================================= */

const trace = (() => {
  const body = () => document.getElementById("trace-body");
  const emptyEl = () => document.getElementById("trace-empty");
  const statsEl = () => document.getElementById("trace-stats");

  let turnIndex = 0;
  let current = null;          // 正在进行的一轮
  let timer = null;
  let totalTools = 0;
  let totalMcp = 0;
  let lastDuration = null;

  const toolSteps = new Map(); // tool_call_id -> step 对象

  // 规划模式：当前这一轮的计划块（步骤清单 + 每一步的工具归到各自名下）
  let planBlock = null;
  const PLAN_MARKS = { pending: "○", running: "◌", done: "✓", blocked: "✕", skipped: "–" };
  const PLAN_LABELS = { pending: "待执行", running: "进行中", done: "完成",
                        blocked: "走不通", skipped: "已跳过" };

  // ---------- 小工具 ----------

  function fmtDuration(ms) {
    if (ms == null) return "—";
    if (ms < 1000) return `${Math.round(ms)}ms`;
    return `${(ms / 1000).toFixed(1)}s`;
  }

  function preview(text, limit = 400) {
    const s = String(text ?? "");
    return s.length > limit ? s.slice(0, limit) + `\n…（共 ${s.length} 字符）` : s;
  }

  function scrollBottom() {
    const el = body();
    el.scrollTop = el.scrollHeight;
  }

  function showEmpty(show) {
    const el = emptyEl();
    if (el) el.style.display = show ? "" : "none";
  }

  function updateStats() {
    const stats = statsEl().querySelectorAll(".stat em");
    stats[0].textContent = totalTools;
    stats[1].textContent = totalMcp;
    stats[2].textContent = lastDuration != null ? fmtDuration(lastDuration) : "—";
    statsEl().querySelectorAll(".stat")[2].classList.toggle("done", lastDuration != null);
  }

  function refreshTurnLabels(turn) {
    turn.sum.textContent = turn.tools
      ? `工具 ${turn.tools} · MCP ${turn.mcp}`
      : "未调用工具";
  }

  // ---------- 结构 ----------

  function createTurn(prompt) {
    turnIndex += 1;
    const root = ui.el("div", "turn live");
    const head = ui.el("div", "turn-head");
    head.appendChild(ui.el("span", "turn-index", `#${turnIndex}`));
    head.appendChild(ui.el("span", "turn-prompt", prompt || "（无输入）"));
    const state = ui.el("span", "turn-state running");
    head.appendChild(state);

    const steps = ui.el("div", "turn-steps");
    const empty = ui.el("div", "turn-empty", "本轮没有调用工具");
    const foot = ui.el("div", "turn-foot");
    const sum = ui.el("span", "turn-sum", "运行中…");
    const time = ui.el("span", "turn-time", "—");
    foot.append(sum, time);

    root.append(head, steps, empty, foot);
    body().appendChild(root);

    return {
      index: turnIndex,
      root,
      state,
      steps,
      empty,
      sum,
      time,
      tools: 0,
      mcp: 0,
      startedAt: performance.now(),
      ended: false,
    };
  }

  function createStep({ id, name, args, source }) {
    const root = ui.el("div", "step running");
    const head = ui.el("button", "step-head");
    head.type = "button";

    head.appendChild(ui.el("span", "step-dot"));

    const nameEl = ui.el("span", "step-name", name);
    nameEl.title = name;
    head.appendChild(nameEl);

    const isMcp = source === "mcp" || (source == null && String(name).includes("__"));
    head.appendChild(ui.el("span", `badge ${isMcp ? "mcp" : "local"}`, isMcp ? "MCP" : "LOCAL"));

    const time = ui.el("span", "step-time", "");
    head.appendChild(time);

    const chevron = ui.el("span", "step-chevron");
    chevron.innerHTML = ui.icon("chevron");
    head.appendChild(chevron);

    const bodyEl = ui.el("div", "step-body");
    const argsKv = ui.el("div", "kv");
    argsKv.appendChild(ui.el("div", "kv-label", "参数"));
    argsKv.appendChild(ui.el("pre", null, preview(args || "{}")));
    bodyEl.appendChild(argsKv);

    root.append(head, bodyEl);
    root.classList.add("open");  // 进行中的步骤默认展开，方便看参数
    head.addEventListener("click", () => root.classList.toggle("open"));

    return { id, root, time, bodyEl, startedAt: performance.now(), isMcp };
  }

  // ---------- 对外：一轮的生命周期 ----------

  function startTurn(prompt, { historical = false } = {}) {
    showEmpty(false);
    planBlock = null;
    current = createTurn(prompt);
    lastDuration = null;
    updateStats();
    scrollBottom();

    if (!historical) {
      if (timer) clearInterval(timer);
      timer = setInterval(() => {
        if (!current || current.ended) return;
        lastDuration = performance.now() - current.startedAt;
        current.time.textContent = fmtDuration(lastDuration);
        updateStats();
      }, 120);
    }
    return current;
  }

  // ---------- 计划（规划模式）----------

  /** 右栏顶部的计划块：列出各步骤与状态；同一步骤的工具调用归到它名下。 */
  function showPlan(plan) {
    if (!current) startTurn("");
    if (!planBlock) {
      const root = ui.el("div", "plan-block");
      const head = ui.el("div", "plan-block-head");
      head.appendChild(ui.el("span", "plan-block-title", "计划"));
      head.appendChild(ui.el("span", "plan-block-count", ""));
      root.appendChild(head);
      current.steps.appendChild(root);
      planBlock = { root, rows: new Map(), groups: new Map() };
    }
    planBlock.root.querySelector(".plan-block-count").textContent =
      `${plan.steps.length} 步${plan.replans ? ` · 调整 ${plan.replans} 次` : ""}`;
    for (const step of plan.steps) {
      let row = planBlock.rows.get(step.id);
      if (!row) {
        row = ui.el("div", "plan-group");
        const title = ui.el("div", "plan-group-head");
        title.appendChild(ui.el("span", "plan-mark", "○"));
        title.appendChild(ui.el("span", "plan-group-id", step.id));
        title.appendChild(ui.el("span", "plan-group-title", step.title));
        title.appendChild(ui.el("span", "plan-group-state", ""));
        const groupBody = ui.el("div", "plan-group-body");
        row.append(title, groupBody);
        planBlock.root.appendChild(row);
        planBlock.rows.set(step.id, row);
        planBlock.groups.set(step.id, groupBody);
      }
      row.className = `plan-group ${step.status}`;
      row.querySelector(".plan-mark").textContent = PLAN_MARKS[step.status] || "○";
      row.querySelector(".plan-group-title").textContent = step.title;
      row.querySelector(".plan-group-state").textContent = PLAN_LABELS[step.status] || "";
    }
    scrollBottom();
  }

  // 带步骤标识的条目归到那一步名下；没有计划块就照常排在本轮里
  function containerFor(stepId) {
    if (!stepId || !planBlock) return current.steps;
    let group = planBlock.groups.get(stepId);
    if (!group) {
      group = ui.el("div", "plan-group-body");
      planBlock.groups.set(stepId, group);
      planBlock.root.appendChild(group);
    }
    return group;
  }

  function addTool({ id, name, args, source, stepId }) {
    if (!current) startTurn("");

    const step = createStep({ id, name, args, source });
    containerFor(stepId).appendChild(step.root);

    current.tools += 1;
    totalTools += 1;
    if (step.isMcp) {
      current.mcp += 1;
      totalMcp += 1;
    }
    refreshTurnLabels(current);
    updateStats();

    if (id) toolSteps.set(id, step);
    scrollBottom();
    return step;
  }

  function addApproval({ id, name, args, token, onDecide, stepId }) {
    // 确认卡片：右栏提示"这个工具要执行了，等用户点头"。
    // 批准后走 tool_start -> tool_result 正常流程（由 finishApproval 解锁）。
    if (!current) startTurn("");

    const root = ui.el("div", "step approval running open");
    const head = ui.el("div", "step-head");

    head.appendChild(ui.el("span", "step-dot"));

    const nameEl = ui.el("span", "step-name", name);
    nameEl.title = name;
    head.appendChild(nameEl);
    head.appendChild(ui.el("span", "badge approval", "待确认"));

    const time = ui.el("span", "step-time", "");
    head.appendChild(time);

    const bodyEl = ui.el("div", "step-body");
    const argsKv = ui.el("div", "kv");
    argsKv.appendChild(ui.el("div", "kv-label", "参数"));
    argsKv.appendChild(ui.el("pre", null, preview(args || "{}")));
    bodyEl.appendChild(argsKv);

    // 决策区：批准走正常流程，拒绝把"拒绝"本身作为结果回传给模型
    const actions = ui.el("div", "kv approval-actions");
    actions.appendChild(ui.el("div", "kv-label", "确认"));
    const btnRow = ui.el("div", "approval-btns");
    const okBtn = ui.el("button", "btn sm", "批准");
    okBtn.type = "button";
    const noBtn = ui.el("button", "btn sm danger", "拒绝");
    noBtn.type = "button";
    btnRow.append(okBtn, noBtn);
    actions.appendChild(btnRow);
    bodyEl.appendChild(actions);

    okBtn.addEventListener("click", () => { if (onDecide) onDecide(true); });
    noBtn.addEventListener("click", () => { if (onDecide) onDecide(false); });

    root.append(head, bodyEl);
    containerFor(stepId).appendChild(root);

    if (id) toolSteps.set(id, { root, time, bodyEl, startedAt: performance.now(), isMcp: false, approval: true });
    scrollBottom();
  }

  function finishApproval(id, approved) {
    // 决策到达：锁按钮、摘掉"待确认"样式。批准的话接下来会有 tool_start
    // 复用这个步骤对象继续走；拒绝则补一行结果说明。
    const step = toolSteps.get(id);
    if (!step || !step.approval) return;
    step.root.classList.remove("running");
    if (approved) {
      step.root.classList.remove("approval");
      const badge = step.root.querySelector(".badge.approval");
      if (badge) badge.textContent = "已批准";
    } else {
      step.root.classList.add("rejected");
      const badge = step.root.querySelector(".badge.approval");
      if (badge) badge.textContent = "已拒绝";
      step.root.classList.remove("open");
    }
    const btns = step.root.querySelector(".approval-actions");
    if (btns) btns.remove();
    scrollBottom();
  }

  function addThought(text, { historical = false, synthetic = false, stepId } = {}) {
    // 思考块：插在工具步骤之前，展示模型"为什么调这个工具"。
    // 默认折叠，避免右栏被思考文字刷屏；用户点开才看。
    //
    // synthetic=true：模型一个字没说就发了工具调用，这句是后端补记的。
    // 换个标签区分，别让人把它当成模型原话。
    if (!text) return;
    if (!current) startTurn("");

    const root = ui.el("div", "thought" + (historical ? "" : ""));
    const head = ui.el("button", "thought-head");
    head.type = "button";

    head.appendChild(ui.el("span", "thought-dot"));
    head.appendChild(ui.el("span", "thought-label", synthetic ? "思考（自动补记）" : "思考"));
    const preview = ui.el("span", "thought-preview", text);
    preview.title = text;
    head.appendChild(preview);

    const chevron = ui.el("span", "step-chevron");
    chevron.innerHTML = ui.icon("chevron");
    head.appendChild(chevron);

    const body = ui.el("div", "thought-body");
    body.appendChild(ui.el("div", "thought-text", text));

    root.append(head, body);
    head.addEventListener("click", () => root.classList.toggle("open"));

    containerFor(stepId).appendChild(root);
    scrollBottom();
  }

  function finishTool(id, result, { historical = false } = {}) {
    const step = toolSteps.get(id);
    if (!step) return;

    step.root.classList.remove("running");
    step.root.classList.add("ok");

    if (historical) {
      step.time.textContent = "";
      step.root.classList.remove("open");  // 历史步骤默认收起，避免右栏过长
    } else {
      step.time.textContent = fmtDuration(performance.now() - step.startedAt);
      step.root.classList.add("open");
    }

    if (result !== undefined && result !== null && result !== "") {
      let kv = step.bodyEl.querySelector(".kv-result");
      if (!kv) {
        kv = ui.el("div", "kv kv-result");
        kv.appendChild(ui.el("div", "kv-label", "结果"));
        kv.appendChild(ui.el("pre", null, preview(result)));
        step.bodyEl.appendChild(kv);
      }
    }
    scrollBottom();
  }

  function addNote(text, label = "系统") {
    // 后端做的一件「不是模型说的话」的事（目前只有上下文压缩）。
    // 复用思考块的样式，但标签不同、不能折叠：一行就说完，点开没内容。
    if (!text) return;
    if (!current) startTurn("");

    const root = ui.el("div", "thought note open");
    const head = ui.el("div", "thought-head");
    head.appendChild(ui.el("span", "thought-dot"));
    head.appendChild(ui.el("span", "thought-label", label));
    head.appendChild(ui.el("span", "thought-preview", text));
    root.appendChild(head);

    current.steps.appendChild(root);
    scrollBottom();
  }

  function addError(message) {
    if (!current) startTurn("");
    const root = ui.el("div", "step error open");
    const head = ui.el("div", "step-head");
    head.appendChild(ui.el("span", "step-dot"));
    head.appendChild(ui.el("span", "step-name", "执行出错"));

    const bodyEl = ui.el("div", "step-body");
    bodyEl.appendChild(ui.el("pre", null, preview(message)));
    root.append(head, bodyEl);

    current.steps.appendChild(root);
    scrollBottom();
  }

  function endTurn(status = "ok") {
    if (!current || current.ended) return;
    current.ended = true;
    // 本轮没等到结果的工具步骤不能再转圈：停止/出错时标成未完成
    if (status !== "ok") {
      for (const step of toolSteps.values()) {
        if (step.root.classList.contains("running")) {
          step.root.classList.remove("running");
          step.root.classList.add("incomplete");
          step.time.textContent = "未完成";
        }
      }
    }
    if (timer) { clearInterval(timer); timer = null; }

    lastDuration = performance.now() - current.startedAt;

    current.state.className = `turn-state ${status}`;
    current.root.classList.remove("live");
    current.empty.classList.toggle("show", current.tools === 0);
    refreshTurnLabels(current);
    current.time.textContent = fmtDuration(lastDuration);
    updateStats();

    current = null;
    scrollBottom();
  }

  // ---------- 对外：历史回放 ----------

  function reset() {
    toolSteps.clear();
    planBlock = null;
    turnIndex = 0;
    current = null;
    totalTools = 0;
    totalMcp = 0;
    lastDuration = null;
    if (timer) { clearInterval(timer); timer = null; }

    body().querySelectorAll(".turn").forEach((n) => n.remove());
    showEmpty(true);
    updateStats();
  }

  function finalizeHistoricalTurn() {
    if (!current) return;
    current.ended = true;
    current.root.classList.remove("live");
    current.state.className = "turn-state ok";
    current.empty.classList.toggle("show", current.tools === 0);
    refreshTurnLabels(current);
    current.time.textContent = "";
    current = null;
  }

  function renderHistory(messages) {
    reset();
    showEmpty(true);

    for (const m of messages || []) {
      if (m.role === "user") {
        finalizeHistoricalTurn();  // 上一轮到此为止
        startTurn(m.content || "", { historical: true });
        if (m.plan) replayPlan(m.plan);
      } else if (m.role === "assistant") {
        // 思考：历史消息里存了 reasoning 私有字段
        if (m.reasoning) {
          addThought(m.reasoning, { historical: true });
        }
        for (const tc of m.tool_calls || []) {
          const fn = tc.function || {};
          addTool({
            id: tc.id,
            name: fn.name || "unknown",
            args: fn.arguments || "{}",
            source: String(fn.name || "").includes("__") ? "mcp" : "local",
          });
        }
      } else if (m.role === "tool") {
        finishTool(m.tool_call_id, m.content, { historical: true });
      }
    }

    finalizeHistoricalTurn();
    if (timer) { clearInterval(timer); timer = null; }
    updateStats();
    showEmpty(turnIndex === 0);
    if (turnIndex) scrollBottom();
  }

  /** 历史里的计划：清单 + 每一步留下的工具痕迹（没有耗时，只显示结构）。 */
  function replayPlan(plan) {
    showPlan(plan);
    let n = 0;
    for (const step of plan.steps || []) {
      for (const entry of step.trace || []) {
        n += 1;
        const id = `hist-plan-${turnIndex}-${n}`;
        addTool({ id, name: entry.name || "unknown", args: entry.args || "{}",
                  source: String(entry.name || "").includes("__") ? "mcp" : "local",
                  stepId: step.id });
        finishTool(id, entry.result, { historical: true });
      }
    }
  }

  function init() {
    updateStats();
  }

  return { init, startTurn, addTool, addThought, addNote, addApproval, finishApproval, finishTool, addError, endTurn, reset, renderHistory, showPlan };
})();
