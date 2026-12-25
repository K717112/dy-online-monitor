// ===== Douyin Online Recorder (Plus) — background.js =====
// 与原版区别：
//   1. 每条 record 先落 storage（800ms 防抖），不再只靠 2 秒后的 setTimeout 才写
//   2. alarm 在 onInstalled / onStartup / 每次 SW 启动时都会确保存在
//   3. CSV 做了转义，下载失败会记录日志
//   4. 支持 popup 发来的 export-csv / flush-now 消息

const RECORD_KEY = "douyin_online_records";
const ALARM_NAME = "minute-task";

let buffer = {};
let exportTimer = null;
let dirty = false;

chrome.runtime.onInstalled.addListener(ensureAlarm);
chrome.runtime.onStartup.addListener(ensureAlarm);
ensureAlarm(); // Service Worker 每次被唤醒都检查一次

function ensureAlarm() {
  chrome.alarms.get(ALARM_NAME, alarm => {
    if (!alarm) chrome.alarms.create(ALARM_NAME, { periodInMinutes: 1 });
  });
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === "record" && message.payload) {
    enqueue(message.payload);
    sendResponse?.({ ok: true });
    return false;
  }
  if (message?.type === "flush-now") {
    flush().then(() => sendResponse?.({ ok: true }));
    return true;
  }
  if (message?.type === "export-csv") {
    flush()
      .then(exportCSV)
      .then(ok => sendResponse?.({ ok }))
      .catch(err => {
        console.error("导出失败", err);
        sendResponse?.({ ok: false, error: String(err) });
      });
    return true;
  }
  return false;
});

function enqueue(payload) {
  const minute = String(payload.time || "").slice(0, 16); // YYYY-MM-DD HH:mm
  if (!minute || !payload.name) return;

  if (!buffer[minute]) buffer[minute] = {};
  buffer[minute][payload.name] = {
    status: payload.online ? "在线" : "离线",
    online: Boolean(payload.online),
    raw_status: payload.raw_status ?? "unknown"
  };
  dirty = true;

  // 防抖：一批采样消息到达后 800ms 内统一写一次
  if (!exportTimer) exportTimer = setTimeout(flush, 800);
}

async function flush() {
  if (exportTimer) {
    clearTimeout(exportTimer);
    exportTimer = null;
  }

  const pending = buffer;
  buffer = {};
  const minutes = Object.keys(pending);
  if (!minutes.length) return;

  try {
    const result = await chrome.storage.local.get(RECORD_KEY);
    const records = result[RECORD_KEY] || {};
    for (const minute of minutes) {
      records[minute] = { ...(records[minute] || {}), ...pending[minute] };
    }
    await chrome.storage.local.set({ [RECORD_KEY]: records });
  } catch (err) {
    console.error("写入 storage 失败", err);
  }
}

chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name !== ALARM_NAME) return;

  pingContent();

  // 等各标签页把 record 发回来，再落盘 + 导出
  setTimeout(async () => {
    await flush();
    if (dirty) {
      dirty = false;
      try {
        await exportCSV();
      } catch (err) {
        console.error("定时导出失败", err);
      }
    }
  }, 2500);
});

function pingContent() {
  chrome.tabs.query({ url: "https://www.douyin.com/*" }, tabs => {
    for (const tab of tabs) {
      chrome.tabs.sendMessage(tab.id, { type: "sample-once" }, () => {
        // 有些标签页没有 content script（比如扩展刚重载），忽略 lastError
        void chrome.runtime.lastError;
      });
    }
  });
}

function csvCell(value) {
  const text = String(value ?? "");
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

async function exportCSV() {
  const result = await chrome.storage.local.get(RECORD_KEY);
  const data = result[RECORD_KEY] || {};
  const minutes = Object.keys(data).sort();
  if (!minutes.length) return false;

  let csv = "\ufeff时间,好友,状态,在线,原始状态\n";
  for (const minute of minutes) {
    for (const name of Object.keys(data[minute])) {
      const r = data[minute][name];
      csv += [minute, name, r.status, r.online, r.raw_status].map(csvCell).join(",") + "\n";
    }
  }

  await chrome.downloads.download({
    url: "data:text/csv;charset=utf-8," + encodeURIComponent(csv),
    filename: "DouyinOnline.csv",
    conflictAction: "overwrite",
    saveAs: false
  });
  return true;
}
