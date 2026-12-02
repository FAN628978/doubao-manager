(() => {
  if (globalThis.__DOUBAO_TASK_PANEL_MOUNTED__) return;
  globalThis.__DOUBAO_TASK_PANEL_MOUNTED__ = true;

  function mount() {
    if (!document.documentElement || document.getElementById("doubao-manager-extension-root")) return;
    const host = document.createElement("div");
    host.id = "doubao-manager-extension-root";
    document.documentElement.appendChild(host);
    const panel = globalThis.DoubaoTaskPanel.createPanel(host);
    panel.renderWaiting("该网页尚未绑定分镜任务");
    chrome.runtime.sendMessage({type: "settings.get"}, () => void chrome.runtime.lastError);

    let bindingToken = "";
    let zoomRequested = false;
    let resolving = false;
    const send = message => new Promise(resolve => {
      chrome.runtime.sendMessage(message, response => resolve(
        chrome.runtime.lastError ? {ok: false, error: chrome.runtime.lastError.message} : response
      ));
    });
    const applyPageZoom = async () => {
      if (zoomRequested) return;
      zoomRequested = true;
      const response = await send({type: "task.applyZoom"}).catch(() => null);
      zoomRequested = Boolean(response?.ok);
    };
    const pageToken = () => (document.querySelector('meta[name="doubao-manager-task-binding"]')?.content || "").trim();
    const sync = async () => {
      const token = pageToken();
      if (bindingToken && token !== bindingToken) {
        bindingToken = "";
        panel.renderWaiting("正在识别当前任务…");
      }
      if (!token || resolving) return;
      bindingToken = token;
      resolving = true;
      try {
        const response = await send({type: "task.resolve", bindingToken});
        if (pageToken() !== token) return;
        if (!response?.ok) throw new Error(response?.error || "无法读取任务状态");
        panel.renderTask(response.data);
      } catch (error) {
        panel.feedback(error.message || "任务状态同步失败", true);
      } finally {
        resolving = false;
      }
    };
    panel.setActionHandler(async (action, presetId, expectedJobId) => {
      try {
        const current = pageToken();
        if (!current || current !== bindingToken) return;
        const resolved = await send({type: "task.resolve", bindingToken});
        const task = resolved?.data;
        if (pageToken() !== current || (task && task.job_id !== expectedJobId)) return;
        const definition = [
          ...(task?.actions || []), ...(task?.manual_controls || [])
        ].find(item => item.key === action);
        if (!resolved?.ok || !task || !definition?.enabled) {
          panel.feedback(resolved?.error || definition?.reason || "当前操作不可执行", true);
          return;
        }
        panel.feedback(`正在执行：${definition.label}…`);
        const quotaPrefix = {exhaust_quota: "__exhaust_quota__", zero_quota: "__zero_quota__"}[action];
        const response = await send({
          type: "task.action", action: quotaPrefix ? "dispatch" : action,
          jobId: quotaPrefix ? `${quotaPrefix}${task.job_id}` : task.job_id, presetId
        });
        if (!response?.ok) throw new Error(response?.error || "操作失败");
        panel.feedback(response.data?.message || (action === "download"
          ? "下载任务已启动；完成后会自动归档，最后一个任务完成时将关闭账号窗口。"
          : `${definition.label}操作成功`));
      } catch (error) {
        panel.feedback(error.message || String(error), true);
      } finally {
        await sync();
      }
    });
    new MutationObserver(records => {
      panel.scheduleLayout();
      if (records.some(record => record.type === "childList")) sync();
    }).observe(document.documentElement, {
      childList: true, subtree: true, attributes: true, attributeFilter: ["class", "style", "hidden", "data-testid"]
    });
    window.addEventListener("pageshow", event => {
      if (event.persisted) {
        zoomRequested = false;
        applyPageZoom();
      }
    });
    applyPageZoom();
    sync();
    setInterval(() => {
      applyPageZoom();
      sync();
    }, 3000);
  }

  if (document.documentElement) mount();
  else document.addEventListener("DOMContentLoaded", mount, {once: true});
})();
