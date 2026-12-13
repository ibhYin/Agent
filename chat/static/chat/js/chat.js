/* =========================================================================
   中栏：对话
   会话切换、消息渲染、SSE 事件映射（聊天文本 + 右侧执行过程）。
   ========================================================================= */

const chat = (() => {
  let sessionId = null;
  let busy = false;
  let controller = null;
  let currentBubble = null;
  // 该会话待恢复的断点 run_id（/chat/runs/pending 查到的）；null = 没有断点
  let pendingRunId = null;
  // 会话的规划模式：auto（模型判断要不要拆步骤）| plan（每次都先规划）| off（普通循环）
  let orchestration = "auto";

  // ---------- 头部与状态 ----------

  function setHeader(session) {
    const title = document.getElementById("chat-title");
    const meta = document.getElementById("chat-meta");
    if (!session) {
      title.textContent = "新对话";
      meta.textContent = "开始输入吧";
      return;
    }
    title.textContent = session.title || "新对话";
    const turns = session.turn_count ?? session.message_count;
    meta.textContent = `${turns} 轮对话 · ${ui.relativeTime(session.updated_at)}`;
  }

  function updateMeta(session) {
    setHeader(session);
  }

  function setStatus(text, kind = "") {
    const el = document.getElementById("composer-status");
    el.textContent = text;
    el.className = "composer-status" + (kind ? " " + kind : "");
  }

  function setBusy(value) {
    busy = value;
    const input = document.getElementById("input");
    const sendBtn = document.getElementById("send");
    input.disabled = value;
    sendBtn.innerHTML = ui.icon(value ? "stop" : "send");
    sendBtn.title = value ? "停止生成" : "发送";
    sendBtn.setAttribute("aria-label", value ? "停止生成" : "发送");
    if (!value) input.focus();
  }

  // ---------- 会话 ----------

  async function openSession(id) {
    if (busy) stop();

    sessionId = id;
    currentBubble = null;

    const meta = sessions.find(id);
    setHeader(meta);
    ui.clearMessages();
    trace.reset();

    try {
      const data = await api.history(id);
      renderHistory(data.messages || []);
      trace.renderHistory(data.messages || []);
      orchestration = data.orchestration || "auto";
      syncOrchestrationSelect();
      setStatus("就绪");
    } catch (e) {
      ui.addError("无法加载历史记录：" + e.message);
      setStatus("加载失败", "error");
    }

    await refreshResumeButton();

    document.getElementById("messages").scrollTop = 0;
  }

  // ---------- 断点续跑 ----------

  async function refreshResumeButton() {
    // 会话里还有"没跑完的运行"（中断 / 等确认）时显示「继续执行」。
    // 查询失败就当没有断点——按钮只是便利入口，不该挡住聊天。
    const btn = document.getElementById("resume-run");
    pendingRunId = null;
    btn.hidden = true;
    if (!sessionId) return;
    try {
      const data = await api.pendingRun(sessionId);
      if (data.run) {
        pendingRunId = data.run.run_id;
        btn.querySelector("span").textContent = data.run.awaiting_plan
          ? "有一份计划等你确认"
          : data.run.state === "awaiting_input"
            ? "继续执行：有等待确认的任务"
            : "继续执行上次中断的任务";
        btn.hidden = false;
      }
    } catch (_) { /* 后端没有这个端点或查询失败：不显示按钮 */ }
  }

  async function resume() {
    if (!pendingRunId || busy) return;
    setBusy(true);
    setStatus("恢复执行…", "busy");
    currentBubble = null;
    trace.startTurn("（继续上次中断的任务）");
    planCard.beginTurn();
    controller = new AbortController();

    try {
      await api.resumeRun({
        runId: pendingRunId,
        onEvent: handleEvent,
        signal: controller.signal,
      });
    } catch (e) {
      if (e.name === "AbortError") {
        trace.endTurn("stopped");
        setStatus("已停止");
      } else {
        ui.addError("恢复失败：" + e.message);
        trace.addError("恢复失败：" + e.message);
        trace.endTurn("error");
        setStatus("恢复失败", "error");
      }
    } finally {
      ui.setTyping(currentBubble, false);
      setBusy(false);
      controller = null;
      sessions.refresh().catch(() => {});
      // 恢复可能再次中断（用户又停了）：重新查一次断点，决定按钮去留
      await refreshResumeButton();
    }
  }

  function renderHistory(messages) {
    for (const m of messages) {
      if (m.role === "user") {
        ui.addUser(m.content || "");
        // 这一轮走过规划：计划卡片排在提问和回答之间
        if (m.plan && m.plan.steps && m.plan.steps.length) planCard.show(m.plan);
      } else if (m.role === "assistant" && m.content) {
        ui.setRich(ui.addAssistant(), m.content);
      }
      // role="tool" 的内容归右侧过程面板展示
    }
    if (messages.length) ui.setEmpty(false);
  }

  // ---------- 发送与流式 ----------

  function handleEvent(event) {
    switch (event.type) {
      case "text_delta":
        if (!currentBubble) currentBubble = ui.addAssistant();
        ui.appendRich(currentBubble, event.content);
        ui.setTyping(currentBubble, true);
        ui.scrollToBottom();
        break;

      case "retry":
        // LLM 临时性失败（限流 / 断连 / 5xx），后端正在退避等待后重试
        setStatus(`${event.message}，${event.delay} 秒后重试（${event.attempt}/${event.max}）`, "busy");
        break;

      case "plan":
        // 规划模式：模型的步骤清单。待确认时卡片可编辑，执行中逐步打勾。
        ui.setTyping(currentBubble, false);
        currentBubble = null;
        trace.showPlan(event.plan);
        planCard.handle(event, confirmPlan);
        if (event.plan.phase === "confirm") {
          setStatus("计划等你确认", "");
        } else if (event.reason === "replan") {
          setStatus("执行中发现问题，计划已调整，继续执行…", "busy");
        } else {
          setStatus("按计划执行…", "busy");
        }
        break;

      case "tool_start":
        ui.setTyping(currentBubble, false);
        currentBubble = null;
        trace.addTool({
          id: event.id,
          name: event.name,
          args: event.args,
          source: event.source,
          stepId: event.step_id,
        });
        setStatus(`调用 ${event.name}…`, "busy");
        break;

      case "thought":
        // 模型在调工具前的思考，展示在右栏，不打断对话流。
        //
        // retract=true 表示这段文字刚才是作为正文流进中栏的，但它其实是
        // 思考（本轮要调工具，说的不是答案）。后端已经判定完毕，这里把
        // 它从中栏撤掉，否则同一句话会在中栏和右栏各显示一次。
        if (event.retract && currentBubble) {
          const remaining = event.remaining || "";
          if (remaining) {
            ui.setRich(currentBubble, remaining);   // 前缀场景：保留后半句
          } else {
            ui.setRich(currentBubble, "");          // 整段都是思考：清空并移除该气泡
            ui.dropIfEmpty(currentBubble);
            currentBubble = null;
          }
        }
        trace.addThought(event.content, { synthetic: !!event.synthetic, stepId: event.step_id });
        break;

      case "compaction":
        // 后端在发这条消息之前压了一次上下文：更老的一段已经换成摘要。
        // 原文仍在数据库里，右栏只是记一笔，免得用户以为历史丢了。
        trace.addNote(
          `已把更早的 ${event.covered_messages} 条消息压成一段摘要（${event.summary_chars} 字符）`,
          "上下文压缩"
        );
        break;

      case "approval_required":
        // 有副作用的工具在执行前要用户确认（host-mediated consent）。
        // 中栏出一张确认卡片，右栏记一条；用户决策前流一直挂起。
        ui.setTyping(currentBubble, false);
        currentBubble = null;
        trace.addApproval({
          id: event.id,
          name: event.name,
          args: event.args,
          token: event.approval_token,
          onDecide: (approved) => decideApproval(event, approved),
          stepId: event.step_id,
        });
        setStatus(`等待确认：${event.name}`, "busy");
        break;

      case "approval_done":
        // 用户已决策（也可能在另一端点过）：把卡片收尾、更新状态
        trace.finishApproval(event.id, event.approved);
        setStatus(event.approved ? "已批准，执行工具…" : "已拒绝", "busy");
        break;

      case "paused":
        // 运行挂起等用户表态（比如确认计划）：这一轮的计时到此为止，
        // 续跑时会另起一轮
        trace.endTurn("ok");
        break;

      case "tool_result":
        trace.finishTool(event.id, event.result);
        setStatus("工具已返回，继续生成…", "busy");
        break;

      case "error":
        ui.setTyping(currentBubble, false);
        currentBubble = null;
        ui.addError(event.message);
        trace.addError(event.message);
        trace.endTurn("error");
        setStatus("出错", "error");
        break;

      case "cancelled":
        ui.setTyping(currentBubble, false);
        currentBubble = null;
        trace.endTurn("stopped");
        setStatus("已停止");
        break;

      case "done":
        ui.setTyping(currentBubble, false);
        currentBubble = null;
        trace.endTurn("ok");
        setStatus("就绪");
        break;

      // "message"：后端落库用，界面已实时呈现
    }
  }

  async function send() {
    const input = document.getElementById("input");
    const text = input.value.trim();
    if (!text || busy) return;

    // 模式先记下来：新建会话会重新加载会话信息，把下拉框同步成服务器上的值
    const mode = orchestration;
    if (!sessionId) {
      await sessions.newSession();
      if (!sessionId) return;
    }
    if (orchestration !== mode) setOrchestration(mode);

    input.value = "";
    autoGrow(input);
    ui.addUser(text);
    setBusy(true);
    setStatus("正在生成…", "busy");
    currentBubble = null;
    trace.startTurn(text);
    planCard.beginTurn();
    // 新的一轮开始：旧断点不再是会话最新的动静，按钮立即收起
    pendingRunId = null;
    document.getElementById("resume-run").hidden = true;

    controller = new AbortController();

    try {
      await api.streamChat({
        sessionId,
        message: text,
        orchestration,
        onEvent: handleEvent,
        signal: controller.signal,
      });
    } catch (e) {
      if (e.name === "AbortError") {
        trace.endTurn("stopped");
        setStatus("已停止");
      } else {
        ui.addError("请求失败：" + e.message);
        trace.addError("请求失败：" + e.message);
        trace.endTurn("error");
        setStatus("请求失败", "error");
      }
    } finally {
      ui.setTyping(currentBubble, false);
      setBusy(false);
      controller = null;
      // 会话标题/条数可能被后端更新，刷新左栏与头部
      sessions.refresh().catch(() => {});
      // 这一轮也可能被中断（点了停止 / 连接断了）：重新查断点，决定按钮去留
      await refreshResumeButton();
    }
  }

  function stop() {
    if (controller) controller.abort();
  }

  // ---------- 规划模式 ----------

  // 计划卡片上的「同意执行 / 不按计划」：带着（改过的）步骤续跑这次运行
  async function confirmPlan({ runId, approved, steps }) {
    if (busy) return;
    if (!runId) {
      ui.toast("这次运行已经结束，无法确认计划", "err");
      return;
    }
    setBusy(true);
    setStatus(approved ? "按计划执行…" : "不按计划，直接回答…", "busy");
    // 右栏另起一轮（上一轮在 paused 时已收尾）；中栏的计划卡片接着用同一张
    trace.startTurn("（确认计划，继续执行）");
    controller = new AbortController();
    // 确认即续跑：断点按钮收起
    pendingRunId = null;
    document.getElementById("resume-run").hidden = true;

    try {
      await api.confirmPlan({
        runId, approved, steps,
        onEvent: handleEvent,
        signal: controller.signal,
      });
    } catch (e) {
      if (e.name === "AbortError") {
        trace.endTurn("stopped");
        setStatus("已停止");
      } else {
        ui.addError("确认计划失败：" + e.message);
        trace.addError("确认计划失败：" + e.message);
        trace.endTurn("error");
        setStatus("确认失败", "error");
      }
    } finally {
      ui.setTyping(currentBubble, false);
      setBusy(false);
      controller = null;
      sessions.refresh().catch(() => {});
      await refreshResumeButton();
    }
  }

  function syncOrchestrationSelect() {
    const select = document.getElementById("orchestration");
    if (select && select.value !== orchestration) select.value = orchestration;
  }

  function setOrchestration(mode) {
    orchestration = mode;
    syncOrchestrationSelect();
  }

  async function decideApproval(event, approved) {
    // 决策按钮点击 -> POST /chat/approve -> 后端唤醒 run_agent。
    // approval_done 事件由后端流推回来统一收尾，这里不重复改卡片状态，
    // 只在请求失败时兜底提示（流断掉的情况下按钮 already disabled 无所谓）。
    try {
      await api.approveTool(sessionId, event.approval_token, approved);
    } catch (e) {
      ui.addError("确认请求失败：" + e.message);
      setStatus("确认失败", "error");
    }
  }

  function autoGrow(textarea) {
    textarea.style.height = "auto";
    textarea.style.height = Math.min(textarea.scrollHeight, 160) + "px";
  }

  // ---------- 初始化 ----------

  function init() {
    const input = document.getElementById("input");
    const sendBtn = document.getElementById("send");

    sendBtn.addEventListener("click", () => (busy ? stop() : send()));
    document.getElementById("resume-run").addEventListener("click", resume);
    input.addEventListener("input", () => autoGrow(input));
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        send();
      }
    });

    document.getElementById("sidebar-toggle").addEventListener("click", () => ui.openPanel("sidebar"));
    document.getElementById("trace-toggle").addEventListener("click", () => ui.openPanel("trace"));
    document.getElementById("trace-close").addEventListener("click", ui.closeDrawers);

    // 规划模式下拉框：改了就存回会话，下一轮消息按新模式走
    document.getElementById("orchestration").addEventListener("change", (e) => {
      const mode = e.target.value;
      setOrchestration(mode);
      if (sessionId) {
        api.setOrchestration(sessionId, mode).catch((err) => {
          ui.toast("模式没能保存：" + err.message, "err");
        });
      }
    });
    syncOrchestrationSelect();

    document.getElementById("model-chip").addEventListener("click", () => settings.open("llm"));
    document.getElementById("banner-settings").addEventListener("click", () => settings.open("llm"));

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") ui.closeDrawers();
    });
  }

  return { init, openSession, updateMeta, send, stop };
})();
