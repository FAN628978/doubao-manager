import {localApi, updateSettings} from "./api.js";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));

const isZoomPercent = value => Number.isInteger(value) && value >= 25 && value <= 500;

const taskActions = {
  dispatch: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/dispatch`),
  prepare: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/prepare-manual`),
  send: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/send?confirm_send=true`),
  confirm: (post, jobId, message) => {
    if (!message.presetId) throw new Error("请选择确认语预设");
    return post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/send-confirmation?confirm_send=true`,
      JSON.stringify({preset_id: message.presetId}));
  },
  download: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/recall?force_redownload=true`),
  push: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/push-result`),
  takeover: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/takeover`),
  resume_takeover: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/resume-takeover`),
  exhaust_quota: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/exhaust-account-quota`),
  pause_account: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/pause-account`),
  restart_auto: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/restart-auto`),
  restart_same_account: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/restart-auto?keep_account=true`),
  next_task: (post, jobId) => post(`/api/v1/videos/generations/${encodeURIComponent(jobId)}/dispatch-next`)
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
    });
    if (!isZoomPercent(settings?.zoom_percent)) throw new Error("无效的页面缩放比例");
    return settings.zoom_percent;
  },
  async "hub.autoAccept.get"() {
    const status = await localApi("/api/hub/status", {
      cache: "no-store", signal: AbortSignal.timeout(3000)
    });
    return {auto_accept: Boolean(status?.auto_accept)};
  },
  async "hub.autoAccept.update"(message) {
    const result = await localApi("/api/hub/auto-accept", {
      method: "PUT", body: JSON.stringify({auto_accept: Boolean(message.enabled)})
    });
    return {auto_accept: Boolean(result?.auto_accept)};
  },
  async "task.applyZoom"(message, sender) {
    const zoomPercent = message.zoomPercent;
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
    const post = (path, body) => localApi(path, {
      method: "POST", body,
      headers: message.operatorAction === true ? {"X-Operator-Action": "true"} : {}
    });
    return action(post, jobId, message);
  }
};

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const handler = handlers[message?.type];
  if (!handler) {
    sendResponse({ok: false, error: `扩展不支持消息：${message?.type || "空"}`});
    return false;
  }
  Promise.resolve(handler(message, sender))
    .then(data => sendResponse({ok: true, data}))
    .catch(error => sendResponse({ok: false, error: error.message || String(error)}));
  return true;
});
