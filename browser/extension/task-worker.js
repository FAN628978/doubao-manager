import {localApi, updateSettings} from "./api.js";

const isZoomPercent = value => Number.isInteger(value) && value >= 25 && value <= 500;

const taskActions = {
  dispatch: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/dispatch`, {method: "POST"}),
  prepare: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/prepare-manual`, {method: "POST"}),
  send: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/send?confirm_send=true`, {method: "POST"}),
  confirm: (jobId, message) => {
    if (!message.presetId) throw new Error("请选择确认语预设");
    return localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/send-confirmation?confirm_send=true`, {
      method: "POST", body: JSON.stringify({preset_id: message.presetId})
    });
  },
  download: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/recall?force_redownload=true`, {method: "POST"}),
  push: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/push-result`, {method: "POST"}),
  takeover: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/takeover`, {method: "POST"}),
  resume_takeover: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/resume-takeover`, {method: "POST"}),
  exhaust_quota: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/exhaust-account-quota`, {method: "POST"}),
  restart_auto: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/restart-auto`, {method: "POST"}),
  restart_same_account: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/restart-auto?keep_account=true`, {method: "POST"}),
  next_task: jobId => localApi(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/dispatch-next`, {method: "POST"})
};

const handlers = {
  "processingLimit.update"(message) {
    return localApi("/api/settings/processing-limit", {
      method: "PUT", body: JSON.stringify({processing_limit: message.value})
    });
  },
  "timer.update"(message) {
    return localApi("/api/settings/next-task-timer", {
      method: "PATCH", body: JSON.stringify(message.patch)
    });
  },
  async "settings.get"() {
    const value = await chrome.storage.local.get(["apiBase", "apiKey"]);
    return {apiBase: value.apiBase || "http://127.0.0.1:8765", hasApiKey: Boolean(value.apiKey)};
  },
  async "settings.update"(message) {
    const value = await updateSettings(message.value || {});
    return {apiBase: value.apiBase, hasApiKey: Boolean(value.apiKey)};
  },
  async "settings.open"() {
    await chrome.runtime.openOptionsPage();
    return {opened: true};
  },
  async "settings.browserZoom"() {
    const settings = await localApi("/api/settings/browser-zoom", {
      cache: "no-store", signal: AbortSignal.timeout(2000)
    }).catch(() => null);
    if (isZoomPercent(settings?.zoom_percent)) {
      await chrome.storage.local.set({browserZoomPercent: settings.zoom_percent});
      return settings.zoom_percent;
    }
    const {browserZoomPercent} = await chrome.storage.local.get("browserZoomPercent");
    return isZoomPercent(browserZoomPercent) ? browserZoomPercent : 75;
  },
  async "task.applyZoom"(message, sender) {
    const zoomPercent = message.zoomPercent ?? 75;
    if (!isZoomPercent(zoomPercent)) throw new Error("无效的页面缩放比例");
    const tabId = sender.tab.id;
    await chrome.tabs.setZoomSettings(tabId, {mode: "automatic", scope: "per-origin"});
    await chrome.tabs.setZoom(tabId, zoomPercent / 100);
  },
  async "task.resolve"(message) {
    return localApi(`/api/v1/extension/tasks/resolve?binding_token=${encodeURIComponent(message.bindingToken || "")}`);
  },
  async "task.action"(message) {
    const action = taskActions[message.action];
    const jobId = String(message.jobId || "").trim();
    if (!action) throw new Error(`当前扩展版本不支持任务操作：${message.action || "空"}，请重新加载扩展`);
    if (!jobId) throw new Error("任务 ID 缺失，请刷新任务页面后重试");
    return action(jobId, message);
  }
};

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const handler = handlers[message?.type];
  if (!handler) return false;
  Promise.resolve(handler(message, sender))
    .then(data => sendResponse({ok: true, data}))
    .catch(error => sendResponse({ok: false, error: error.message || String(error)}));
  return true;
});
