/* =========================================================================
   计划卡片（中栏）
   规划模式下，模型拆出来的步骤清单渲染成一张卡片：待确认时可以改步骤，
   执行中逐步打勾。纯渲染 + 收集用户的编辑，不碰网络——决定交给 chat 模块。
   ========================================================================= */

const planCard = (() => {
  const MARKS = { pending: "○", running: "◌", done: "✓", blocked: "✕", skipped: "–" };
  const LABELS = { pending: "待执行", running: "进行中", done: "完成",
                   blocked: "走不通", skipped: "已跳过" };

  let current = null;   // 这一轮的卡片：{ plan, runId, editable, decided, note }

  // 新的一轮开始：上一张卡片留在原地，之后的事件另起一张
  const beginTurn = () => { current = null; };

  // ---------- 渲染 ----------

  function mount(plan) {
    const row = ui.el("div", "msg plan");
    const avatar = ui.el("div", "msg-avatar");
    avatar.innerHTML = ui.icon("layers");
    const main = ui.el("div", "msg-main");
    main.appendChild(ui.el("div", "msg-role", "PLAN"));
    const card = ui.el("div", "plan-card");
    main.appendChild(card);
    row.append(avatar, main);
    document.querySelector(".messages-inner").appendChild(row);
    ui.setEmpty(false);
    return card;
  }

  function stepRow(step, editable) {
    const row = ui.el("div", `plan-step ${step.status || "pending"}`);

    if (editable) {
      const title = ui.el("input", "plan-edit-title");
      title.value = step.title;
      title.placeholder = "步骤标题（必填）";
      title.dataset.field = "title";
      const detail = ui.el("textarea", "plan-edit-detail");
      detail.rows = 2;
      detail.value = step.detail || "";
      detail.placeholder = "具体说明（可选）";
      detail.dataset.field = "detail";
      const del = ui.el("button", "plan-del", "删除");
      del.type = "button";
      del.title = "删掉这一步";
      del.addEventListener("click", () => row.remove());
      row.append(title, detail, del);
      row.dataset.id = step.id;
      return row;
    }

    const mark = ui.el("span", "plan-mark", MARKS[step.status] || "○");
    const body = ui.el("div", "plan-step-body");
    const head = ui.el("div", "plan-step-head");
    head.appendChild(ui.el("span", "plan-step-id", step.id));
    head.appendChild(ui.el("span", "plan-step-title", step.title));
    head.appendChild(ui.el("span", "plan-step-state", LABELS[step.status] || "待执行"));
    body.appendChild(head);
    if (step.detail) body.appendChild(ui.el("div", "plan-step-detail", step.detail));
    const notes = [];
    if (step.depends_on && step.depends_on.length) notes.push(`依赖 ${step.depends_on.join("、")}`);
    if (step.rerun) notes.push("中断后重跑");
    if (notes.length) body.appendChild(ui.el("div", "plan-step-note", notes.join(" · ")));
    if (step.summary) body.appendChild(ui.el("div", "plan-step-summary", step.summary));
    row.append(mark, body);
    return row;
  }

  function render() {
    const { plan, editable, decided, note } = current;
    const card = current.card;
    card.className = "plan-card" + (editable ? " editable" : "");
    card.innerHTML = "";

    const head = ui.el("div", "plan-head");
    const phaseText = editable ? "等你确认"
      : plan.phase === "confirm" ? "未确认"
      : plan.phase === "direct" ? "未按计划执行"
      : plan.phase === "finished" ? "已完成"
      : "执行中";
    head.appendChild(ui.el("span", "plan-title", `计划 · ${plan.steps.length} 步`));
    head.appendChild(ui.el("span", "plan-phase", phaseText));
    if (plan.replans) head.appendChild(ui.el("span", "plan-replans", `调整过 ${plan.replans} 次`));
    card.appendChild(head);
    if (plan.goal) card.appendChild(ui.el("div", "plan-goal", plan.goal));

    const list = ui.el("div", "plan-steps");
    for (const step of plan.steps) list.appendChild(stepRow(step, editable));
    card.appendChild(list);

    if (note) card.appendChild(ui.el("div", "plan-note", note));

    const foot = ui.el("div", "plan-foot");
    if (editable) {
      const add = ui.el("button", "btn ghost sm", "＋ 添加一步");
      add.type = "button";
      add.addEventListener("click", () => {
        list.appendChild(stepRow({ id: freshId(), title: "", detail: "" }, true));
        list.lastElementChild.querySelector("input").focus();
        ui.scrollToBottom();
      });
      const reject = ui.el("button", "btn ghost sm", "不按计划，直接回答");
      reject.type = "button";
      reject.title = "放弃这份计划，按普通方式回答这一次的请求";
      reject.addEventListener("click", () => decide(false));
      const ok = ui.el("button", "btn sm", "同意执行");
      ok.type = "button";
      ok.addEventListener("click", () => decide(true));
      foot.append(add, reject, ok);
    } else if (decided) {
      foot.appendChild(ui.el("span", "plan-hint", decided));
    } else if (plan.phase === "confirm") {
      foot.appendChild(ui.el("span", "plan-hint", "这份计划还在等你确认：点输入框上方的「继续执行」"));
    }
    if (foot.childElementCount) card.appendChild(foot);
    ui.scrollToBottom();
  }

  function freshId() {
    return "u" + Date.now().toString(36) + Math.floor(Math.random() * 1296).toString(36);
  }

  // ---------- 用户的编辑与决定 ----------

  function readEdited() {
    const steps = [];
    for (const row of current.card.querySelectorAll(".plan-step")) {
      const title = (row.querySelector('[data-field="title"]').value || "").trim();
      if (!title) continue;   // 标题空着的行当作没写完，不提交
      steps.push({
        id: row.dataset.id,
        title,
        detail: (row.querySelector('[data-field="detail"]').value || "").trim(),
        depends_on: (current.plan.steps.find((s) => s.id === row.dataset.id) || {}).depends_on || [],
      });
    }
    // 依赖指向的步骤被删了：这条依赖一起去掉
    const alive = new Set(steps.map((s) => s.id));
    for (const step of steps) step.depends_on = step.depends_on.filter((d) => alive.has(d));
    return steps;
  }

  function decide(approved) {
    const steps = approved ? readEdited() : undefined;
    if (approved && !steps.length) {
      ui.toast("至少保留一步，或者选「不按计划，直接回答」", "err");
      return;
    }
    const { runId } = current;
    current.decided = approved ? "已确认，开始执行…" : "已选择不按计划执行";
    current.editable = false;
    current.note = "";
    render();
    current.onDecide({ runId, approved, steps });
  }

  // ---------- 对外 ----------

  /** 收到一条 plan 事件：这一轮还没有卡片就新建，有就更新。 */
  function handle(event, onDecide) {
    const plan = event.plan || { steps: [], phase: "execute" };
    if (!current) {
      current = { card: mount(plan), decided: "", note: "" };
    }
    current.plan = plan;
    current.runId = event.run_id || (current.runId ?? null);
    current.onDecide = onDecide;
    // 只有"正在进行的运行 + 仍待确认"才可编辑；执行起来之后就只读
    if (!current.decided) {
      current.editable = plan.phase === "confirm" && !!current.runId;
    }
    current.note = event.reason === "replan"
      ? `执行中发现问题，计划已调整（第 ${plan.replans} 次）` : "";
    render();
    if (current.editable) ui.scrollToBottom();
  }

  /** 历史回放：只读卡片。 */
  function show(plan) {
    current = { card: mount(plan), plan, editable: false, decided: "", note: "" };
    render();
    current = null;   // 历史卡片不再接收更新
  }

  return { beginTurn, handle, show };
})();
