// ===== Douyin Online Recorder (Plus) — popup.js =====
const $ = id => document.getElementById(id);

let targets = [];
let settings = { autoOpenPanel: true };

init();

async function init() {
  const data = await chrome.storage.local.get(["targets", "settings", "last_sample"]);
  targets = Array.isArray(data.targets) ? data.targets : [];
  settings = { autoOpenPanel: data.settings?.autoOpenPanel !== false, ...(data.settings || {}) };

  $("autoOpen").checked = settings.autoOpenPanel !== false;

  renderList();
  renderStatus(data.last_sample);

  $("addBtn").addEventListener("click", addTarget);
  $("label").addEventListener("keydown", e => { if (e.key === "Enter") addTarget(); });
  $("aliases").addEventListener("keydown", e => { if (e.key === "Enter") addTarget(); });
  $("autoOpen").addEventListener("change", saveSettings);
  $("readPage").addEventListener("click", readPageNames);
  $("openPanel").addEventListener("click", openPanel);
  $("sampleNow").addEventListener("click", sampleNow);
  $("exportCsv").addEventListener("click", exportCsv);
  $("clearData").addEventListener("click", clearData);
  $("list").addEventListener("click", onListClick);
}

function splitAliases(text) {
  return String(text || "")
    .split(/[,，、;；\n]/)
    .map(s => s.trim())
    .filter(Boolean);
}

async function saveTargets() {
  await chrome.storage.local.set({ targets });
}

async function addTarget() {
  const label = $("label").value.trim();
  if (!label) {
    $("label").focus();
    return;
  }

  const aliases = [...new Set([label, ...splitAliases($("aliases").value)])];
  const existing = targets.find(t => t.label === label);

  if (existing) {
    existing.aliases = [...new Set([...(existing.aliases || []), ...aliases])];
  } else {
    targets.push({
      id: (crypto.randomUUID ? crypto.randomUUID() : String(Date.now())),
      label,
      aliases
    });
  }

  await saveTargets();
  $("label").value = "";
  $("aliases").value = "";
  renderList();
  $("label").focus();
}

function renderList() {
  const list = $("list");
  if (!targets.length) {
    list.innerHTML = '<li class="empty">还没有监控目标</li>';
    return;
  }
  list.innerHTML = "";
  for (const t of targets) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = t.label;
    const aliases = document.createElement("span");
    aliases.className = "aliases";
    aliases.textContent = (t.aliases || []).join(" / ");
    aliases.title = (t.aliases || []).join(" / ");
    const del = document.createElement("button");
    del.className = "small danger";
    del.dataset.id = t.id;
    del.textContent = "删除";
    li.append(name, aliases, del);
    list.appendChild(li);
  }
}

async function onListClick(e) {
  const id = e.target?.dataset?.id;
  if (!id) return;
  targets = targets.filter(t => t.id !== id);
  await saveTargets();
  renderList();
}

async function saveSettings() {
  settings.autoOpenPanel = $("autoOpen").checked;
  await chrome.storage.local.set({ settings });
}

function renderStatus(sample) {
  const el = $("status");
  if (!sample) {
    el.textContent = "尚无采样记录";
    return;
  }
  const lines = [
    `上次采样：${sample.at} (UTC)`,
    `会话项 ${sample.items} 个 · 命中 ${sample.matched} 个${sample.openedPanel ? " · 自动打开了面板" : ""}`,
    `${sample.monitor ? "监控标签页" : "普通标签页（未带 ?dyrec=1）"}`
  ];
  if (sample.names?.length) lines.push(sample.names.join("，"));
  el.textContent = lines.join("\n");
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab || null;
}

function sendToTab(tabId, msg) {
  return new Promise(resolve => {
    chrome.tabs.sendMessage(tabId, msg, response => {
      const err = chrome.runtime.lastError;
      resolve(err ? { error: err.message } : response);
    });
  });
}

async function readPageNames() {
  const tab = await activeTab();
  if (!tab) return;
  const res = await sendToTab(tab.id, { type: "list-names" });
  const chips = $("chips");
  chips.innerHTML = "";

  if (!res || res.error) {
    chips.innerHTML = '<span class="hint">当前页不是抖音页面，或页面还没加载完</span>';
    return;
  }
  if (!res.names?.length) {
    chips.innerHTML = '<span class="hint">当前页面里没有可见的会话项：先在抖音里打开「消息」面板</span>';
    return;
  }
  for (const name of res.names) {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = name;
    chip.title = "点击填入上面的输入框";
    chip.addEventListener("click", () => {
      $("label").value = name;
      $("aliases").value = name;
      $("label").focus();
    });
    chips.appendChild(chip);
  }
}

async function openPanel() {
  const tab = await activeTab();
  if (!tab) return;
  const res = await sendToTab(tab.id, { type: "open-panel" });
  if (res?.error) {
    $("status").textContent = "当前页不是抖音页面，或页面还没加载完";
  }
}

async function sampleNow() {
  const tab = await activeTab();
  if (!tab) return;
  const res = await sendToTab(tab.id, { type: "sample-once" });
  if (res?.error) {
    $("status").textContent = "当前页不是抖音页面，或页面还没加载完";
    return;
  }
  setTimeout(refreshStatus, 1200);
}

async function refreshStatus() {
  const data = await chrome.storage.local.get("last_sample");
  renderStatus(data.last_sample);
}

async function exportCsv() {
  const res = await chrome.runtime.sendMessage({ type: "export-csv" });
  $("status").textContent = res?.ok ? "已导出：DouyinOnline.csv（浏览器下载目录）" : "没有可导出的记录";
}

async function clearData() {
  if (!confirm("确定清空全部在线记录吗？此操作不可恢复。")) return;
  await chrome.storage.local.remove("douyin_online_records");
  $("status").textContent = "记录已清空";
}
