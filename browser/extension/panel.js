(() => {
  const stateLabels = {
    queued: "排队中", opening: "打开页面", configuring: "配置参数", uploading: "上传素材",
    submitting: "提交中", confirming: "发送确认语", generating: "生成中",
    downloading: "下载视频", awaiting_manual_send: "待人工发送",
    needs_review: "需人工处理", downloaded: "已归档", stopped: "已停止"
  };

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, char => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"
    })[char]);
  }

  function createPanel(host) {
    let actionHandler = null;
    let renderSignature = "";
    let currentJobId = "";
    let nextTaskPending = false;
    const shadow = host.attachShadow({mode: "open"});
    const style = document.createElement("link");
    style.rel = "stylesheet";
    style.href = chrome.runtime.getURL("panel.css");
    shadow.appendChild(style);
    const root = document.createElement("div");
    root.className = "db-task-panel is-loading";
    root.innerHTML = `
      <button class="db-panel-opener" type="button" title="打开任务面板">任务</button>
      <section class="db-panel-card" aria-label="豆包分镜任务控制面板">
        <header><div><b>分镜任务</b><span data-role="status">正在识别当前任务…</span></div>
          <nav><button data-action="settings" title="扩展设置">⚙</button><button data-action="collapse" title="折叠">−</button><button data-action="close" title="关闭">×</button></nav>
        </header>
        <div class="db-panel-options">
          <label class="db-auto-accept"><span>自动接单</span><input data-role="auto-accept" type="checkbox" role="switch" aria-label="自动接单"><i aria-hidden="true"></i></label>
        </div>
        <form class="db-processing-limit" hidden>
          <label for="processing-limit">全局并发数</label>
          <input id="processing-limit" type="number" min="0" step="1" required aria-describedby="limit-hint">
          <span id="limit-hint">0 不限</span><button type="submit">保存</button>
        </form>
        <main data-role="content"><div class="db-panel-empty">正在连接本地管理服务…</div></main>
        <footer data-role="feedback">扩展不会影响后台自动任务</footer>
      </section>`;
    shadow.appendChild(root);
    const autoAcceptToggle = root.querySelector('[data-role="auto-accept"]');
    let autoAcceptBusy = false;
    const runtimeMessage = (message, retries = 2) => new Promise(resolve => {
      chrome.runtime.sendMessage(message, response => {
        const error = chrome.runtime.lastError?.message;
        if (error && retries > 0) {
          setTimeout(() => runtimeMessage(message, retries - 1).then(resolve), 150);
          return;
        }
        resolve(error ? {ok: false, error} : response);
      });
    });
    async function loadAutoAccept() {
      if (autoAcceptBusy) return;
      autoAcceptBusy = true;
      autoAcceptToggle.disabled = true;
      try {
        const result = await runtimeMessage({type: "hub.autoAccept.get"});
        if (!result?.ok) throw new Error(result?.error || "无法读取自动接单状态");
        autoAcceptToggle.checked = Boolean(result.data?.auto_accept);
        autoAcceptToggle.closest("label").title = autoAcceptToggle.checked ? "自动领取新的调度中心任务" : "已停止自动领取调度中心任务";
      } catch (error) {
        const footer = root.querySelector('[data-role="feedback"]');
        footer.textContent = error.message;
        footer.classList.add("is-error");
      } finally {
        autoAcceptBusy = false;
        autoAcceptToggle.disabled = false;
      }
    }
    autoAcceptToggle.addEventListener("change", async () => {
      const enabled = autoAcceptToggle.checked;
      autoAcceptBusy = true;
      autoAcceptToggle.disabled = true;
      try {
        const result = await runtimeMessage({type: "hub.autoAccept.update", enabled});
        if (!result?.ok) throw new Error(result?.error || "无法保存自动接单设置");
        autoAcceptToggle.checked = Boolean(result.data?.auto_accept);
        root.querySelector('[data-role="feedback"]').textContent = autoAcceptToggle.checked ? "自动接单已开启" : "自动接单已关闭";
        root.querySelector('[data-role="feedback"]').classList.remove("is-error");
      } catch (error) {
        autoAcceptToggle.checked = !enabled;
        root.querySelector('[data-role="feedback"]').textContent = error.message;
        root.querySelector('[data-role="feedback"]').classList.add("is-error");
      } finally {
        autoAcceptBusy = false;
        autoAcceptToggle.disabled = false;
      }
    });
    loadAutoAccept();
    setInterval(loadAutoAccept, 5000);
    const composerSelector = '[data-testid="chat_input"]';
    const sendSelector = ['[data-testid="chat_input_send_button"]',
      `${composerSelector} button[aria-label*="发送"]`, `${composerSelector} button[type="submit"]`].join(",");
    let composer = null;
    let layoutFrame = 0;
    const composerResize = new ResizeObserver(scheduleLayout);
    function scheduleLayout() {
      if (layoutFrame) return;
      layoutFrame = requestAnimationFrame(() => {
        layoutFrame = 0;
        const currentComposer = document.querySelector(composerSelector);
        if (currentComposer !== composer) {
          composerResize.disconnect();
          composer = currentComposer;
          if (composer) composerResize.observe(composer);
        }
        const panelBounds = root.getBoundingClientRect();
        let sendBounds;
        for (const button of document.querySelectorAll(sendSelector)) {
          const bounds = button.getBoundingClientRect();
          if (bounds.width && bounds.height && bounds.right > panelBounds.left &&
              bounds.left < panelBounds.right && bounds.bottom > 0 && bounds.top < innerHeight &&
              getComputedStyle(button).visibility === "visible") {
            sendBounds = bounds;
            break;
          }
        }
        // When there is little space above the button, keep the panel usable below it.
        const below = Boolean(sendBounds && sendBounds.top < 220 && innerHeight - sendBounds.bottom > sendBounds.top);
        root.classList.toggle("is-below-send", below);
        root.style.setProperty("--db-send-top", sendBounds && !below ? `${sendBounds.top - 8}px` : "");
        root.style.setProperty("--db-send-bottom", below ? `${sendBounds.bottom + 8}px` : "");
      });
    }
    style.addEventListener("load", scheduleLayout);
    window.addEventListener("resize", scheduleLayout);
    window.addEventListener("scroll", scheduleLayout, {capture: true, passive: true});
    scheduleLayout();

    const limitForm = root.querySelector(".db-processing-limit");
    const limitInput = limitForm.querySelector("input");
    const limitSave = limitForm.querySelector("button");
    let limitEdited = false;
    limitInput.addEventListener("input", () => { limitEdited = true; });
    limitForm.addEventListener("submit", async event => {
      event.preventDefault();
      if (limitSave.disabled || !limitForm.reportValidity()) return;
      const value = limitInput.valueAsNumber;
      limitInput.disabled = limitSave.disabled = true;
      try {
        let result = await chrome.runtime.sendMessage({type: "processingLimit.update", value});
        if (result == null) {
          // A cached worker can still forward the original dispatch action.
          result = await chrome.runtime.sendMessage({
            type: "task.action", action: "dispatch", jobId: "__processing_limit__" + value
          });
        }
        if (!result?.ok) throw new Error(result?.error || "扩展后台未响应，无法保存并发数");
        if (result.data?.processing_limit !== value) throw new Error("本地服务未确认新的并发数");
        limitInput.value = String(result.data.processing_limit);
        limitEdited = false;
        feedback("全局并发数已保存");
      } catch (error) {
        feedback(error.message, true);
      } finally {
        limitInput.disabled = limitSave.disabled = false;
      }
    });
    const timer = document.createElement("span");
    timer.className = "db-next-timer";
    timer.innerHTML = `
      <label title="所有任务共用一个倒计时。到点且有并发名额时放行一个任务"><input type="checkbox" role="switch">全局定时</label>
      <input type="number" aria-label="倒计时秒数" min="1" max="86400" step="1" value="60" required>
      <span>秒</span>`;
    const toggle = timer.querySelector('[role="switch"]');
    const seconds = timer.querySelector('[type="number"]');
    let sharedTimer = null;
    let timerWrites = Promise.resolve();
    let savingToggle = false;
    const nextButton = () => root.querySelector('[data-task-action="next_task"]');
    function updateNextControls() {
      const button = nextButton();
      if (button) button.disabled = nextTaskPending || button.dataset.baseDisabled === "true";
      toggle.disabled = !sharedTimer || savingToggle;
      seconds.disabled = !sharedTimer || toggle.checked || savingToggle;
    }
    function displayCountdown() {
      if (!sharedTimer?.enabled || !timer.isConnected) return;
      const interval = sharedTimer.interval_seconds;
      const remaining = Math.ceil((sharedTimer.deadline_ms - Date.now()) / 1000);
      seconds.value = String(remaining > 0 ? remaining : interval + remaining % interval);
    }
    function applyTimer(value) {
      if (value && sharedTimer && value.revision < sharedTimer.revision) return;
      sharedTimer = value;
      if (savingToggle) return;
      toggle.checked = Boolean(value?.enabled);
      if (toggle.checked) displayCountdown();
      else seconds.value = String(value?.interval_seconds ?? 60);
      updateNextControls();
    }
    setInterval(displayCountdown, 250);
    async function runNextTask() {
      if (!actionHandler || nextButton()?.disabled !== false || nextTaskPending) return;
      nextTaskPending = true;
      updateNextControls();
      try {
        await actionHandler("next_task", "", currentJobId);
      } finally {
        nextTaskPending = false;
        updateNextControls();
      }
    }
    async function saveTimer(patch) {
      const changingToggle = "enabled" in patch;
      if (changingToggle) savingToggle = true;
      updateNextControls();
      try {
        const request = timerWrites.then(async () => {
          const result = await chrome.runtime.sendMessage({type: "timer.update", patch});
          if (result != null) return result;
          // Older cached workers only recognize the original task actions.
          return chrome.runtime.sendMessage({
            type: "task.action", action: "dispatch", jobId: "__next_task_timer__" + JSON.stringify(patch)
          });
        });
        timerWrites = request.catch(() => {});
        const result = await request;
        if (!result?.ok) throw new Error(result?.error || "无法保存全局定时设置");
        applyTimer(result.data);
      } catch (error) {
        root.querySelector('[data-role="feedback"]').textContent = error.message;
      } finally {
        if (changingToggle) savingToggle = false;
        applyTimer(sharedTimer);
      }
    }
    seconds.addEventListener("change", () => {
      if (seconds.validity.valid && seconds.valueAsNumber !== sharedTimer?.interval_seconds) {
        saveTimer({interval_seconds: seconds.valueAsNumber});
      }
    });
    toggle.addEventListener("change", () => {
      if (toggle.checked && !seconds.reportValidity()) {
        toggle.checked = false;
        seconds.focus();
        return;
      }
      saveTimer({enabled: toggle.checked});
    });
    const collapse = root.querySelector('[data-action="collapse"]');
    root.querySelector('[data-action="settings"]').addEventListener("click", () => {
      chrome.runtime.sendMessage({type: "settings.open"}, () => void chrome.runtime.lastError);
    });
    chrome.storage.local.get(["panelClosed", "panelCollapsed"]).then(value => {
      root.classList.toggle("is-closed", Boolean(value.panelClosed));
      root.classList.toggle("is-collapsed", Boolean(value.panelCollapsed));
      collapse.textContent = value.panelCollapsed ? "+" : "−";
    });
    root.querySelector('[data-action="close"]').addEventListener("click", () => {
      root.classList.add("is-closed"); chrome.storage.local.set({panelClosed: true});
    });
    root.querySelector(".db-panel-opener").addEventListener("click", () => {
      root.classList.remove("is-closed"); chrome.storage.local.set({panelClosed: false});
    });
    collapse.addEventListener("click", () => {
      root.classList.toggle("is-collapsed");
      collapse.textContent = root.classList.contains("is-collapsed") ? "+" : "−";
      chrome.storage.local.set({panelCollapsed: root.classList.contains("is-collapsed")});
    });
    const bindTaskButtons = () => {
      const quotaMenu = root.querySelector(".db-quota-menu");
      const quotaToggle = quotaMenu?.querySelector("summary");
      quotaMenu?.addEventListener("focusout", event => {
        if (!quotaMenu.contains(event.relatedTarget)) quotaMenu.open = false;
      });
      quotaMenu?.addEventListener("keydown", event => {
        if (event.key !== "Escape" || !quotaMenu.open) return;
        event.stopPropagation();
        quotaToggle.focus();
        quotaMenu.open = false;
      });
      root.querySelectorAll("[data-task-action]").forEach(button => {
        button.addEventListener("click", () => {
          if (button.disabled || !actionHandler) return;
          if (button.dataset.taskAction === "next_task") return runNextTask();
          if (quotaMenu?.contains(button)) {
            quotaToggle.focus();
            quotaMenu.open = false;
          }
          const preset = root.querySelector('[data-role="confirmation-preset"]');
          actionHandler(button.dataset.taskAction, preset?.value || "", currentJobId);
        });
      });
    };
    function feedback(message, failed = false) {
      const footer = root.querySelector('[data-role="feedback"]');
      footer.textContent = message;
      footer.classList.toggle("is-error", failed);
    }
    return {
      root,
      feedback,
      scheduleLayout,
      setActionHandler(handler) { actionHandler = handler; },
      renderWaiting(message) {
        limitForm.hidden = true;
        limitEdited = false;
        currentJobId = "";
        renderSignature = "";
        root.classList.remove("is-loading");
        root.querySelector('[data-role="status"]').textContent = "未绑定任务";
        root.querySelector('[data-role="content"]').innerHTML = `<div class="db-panel-empty">${escapeHtml(message)}</div>`;
      },
      renderTask(task) {
        limitForm.hidden = !Number.isInteger(task.processing_limit);
        if (!limitForm.hidden && !limitEdited && !limitSave.disabled) {
          limitInput.value = String(task.processing_limit);
        }
        const signature = JSON.stringify(task);
        if (signature === renderSignature) return;
        currentJobId = task.job_id;
        renderSignature = signature;
        root.classList.remove("is-loading");
        const redownloading = task.recall_state === "recalling" && task.status === "downloaded";
        const statusText = redownloading
          ? "正在重新下载视频" : (stateLabels[task.status] || task.status);
        root.querySelector('[data-role="status"]').textContent = statusText;
        const mode = task.submit_mode === "manual" ? "人工发送" : "自动执行";
        const error = task.error_message || task.error_code;
        const presets = (task.confirmation_presets || []).map(preset =>
          `<option value="${escapeHtml(preset.id)}">${escapeHtml(preset.name)} · ${escapeHtml(preset.text)}</option>`
        ).join("");
        const actions = (task.actions || []).map((action, index) => `
          <button type="button" data-task-action="${escapeHtml(action.key)}" data-base-disabled="${!action.enabled}"
            ${action.enabled ? "" : "disabled"} title="${escapeHtml(action.enabled ? action.confirm : action.reason)}">
            <i>${index + 1}</i><span>${escapeHtml(action.label)}</span>
          </button>`).join("");
        const manualControls = task.manual_controls || [];
        const pauseAccount = manualControls.find(control => control.key === "pause_account");
        const manualButton = control => `
          <button type="button" class="db-manual-control" data-task-action="${escapeHtml(control.key)}"
            data-base-disabled="${!control.enabled}" ${control.enabled ? "" : "disabled"}
            title="${escapeHtml(control.enabled ? control.confirm : control.reason)}">${escapeHtml(control.label)}</button>`;
        const controls = manualControls.map(control => {
          if (control === pauseAccount) return "";
          const button = manualButton(control);
          if (control.key === "exhaust_quota" && pauseAccount) {
            const toggle = pauseAccount.enabled
              ? `<details class="db-quota-menu">
                  <summary class="db-manual-control db-quota-toggle" aria-label="更多账号操作" title="更多账号操作"></summary>
                  ${manualButton(pauseAccount)}
                </details>`
              : `<button type="button" class="db-manual-control db-quota-toggle" aria-label="更多账号操作"
                  title="${escapeHtml(pauseAccount.reason)}" disabled></button>`;
            return `<div class="db-quota-controls">${button}${toggle}</div>`;
          }
          return control.key === "next_task" ? `<div class="db-next-row">${button}</div>` : button;
        }).join("");
        const events = (task.events || []).slice(-5).reverse().map(event => `
          <li><time>${escapeHtml(formatTime(event.timestamp))}</time><span>${escapeHtml(event.message)}</span></li>`).join("");
        const timerFocus = timer.contains(shadow.activeElement) ? shadow.activeElement : null;
        root.querySelector('[data-role="content"]').innerHTML = `
          <div class="db-task-title"><b>${escapeHtml(task.task_name || task.shot_id || task.job_id)}</b><span>${escapeHtml(mode)}</span></div>
          <dl class="db-task-meta">
            <div><dt>账号</dt><dd>${escapeHtml(task.account_name || task.account_id || "待分配")}</dd></div>
            <div><dt>状态</dt><dd>${escapeHtml(statusText)}</dd></div>
            <div class="wide"><dt>最近操作</dt><dd>${escapeHtml(formatTime(task.last_action_at))}</dd></div>
          </dl>
          ${error ? `<div class="db-task-error"><b>当前异常</b><span>${escapeHtml(error)}</span></div>` : ""}
          ${controls ? `<section class="db-manual-controls ${task.takeover?.active ? "is-active" : ""}">
            <b>${task.takeover?.active ? "人工接管中" : "人工与恢复"}</b><div>${controls}</div></section>` : ""}
          <section class="db-task-actions" data-role="actions">
            ${actions}
            <label class="db-confirm-preset"><span>确认语预设</span><select data-role="confirmation-preset">${presets}</select></label>
          </section>
          <details class="db-task-events" ${error ? "open" : ""}><summary>最近操作记录</summary><ul>${events || "<li><span>暂无操作记录</span></li>"}</ul></details>`;
        bindTaskButtons();
        root.querySelector(".db-next-row")?.appendChild(timer);
        if (task.next_task_timer?.revision !== sharedTimer?.revision) applyTimer(task.next_task_timer);
        updateNextControls();
        timerFocus?.focus({preventScroll: true});
        this.feedback(redownloading
          ? "正在从当前任务绑定的网页重新下载并校验视频…"
          : task.recall_state === "recalling"
            ? "正在原任务页面等待生成结果；完成后会自动下载归档…"
            : (task.last_action || "任务状态已同步"));
      }
    };
  }

  function formatTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", {hour12: false});
  }

  globalThis.DoubaoTaskPanel = {createPanel, escapeHtml, stateLabels, formatTime};
})();
