// ===== Douyin Online Recorder (Plus) — content.js =====
// 与原版区别：
//   1. 目标名单从 chrome.storage 读（popup 界面管理），不再写死在代码里
//   2. 每个目标有 label（写入 CSV 的固定名）+ aliases（出现过的显示名）
//   3. 会话项/标题/状态选择器有多级降级，优先 data-e2e
//   4. 标签页 URL 带 ?dyrec=1 时记为「监控标签页」：面板关着会自动点开「消息」
//   5. 采样结果写入 last_sample，popup 里能看到

const MONITOR_FLAG = "dyrec_monitor";

// 打开 https://www.douyin.com/?dyrec=1 的标签页会带上监控标记（sessionStorage 同标签页内常驻）
try {
  if (new URL(location.href).searchParams.get("dyrec") === "1") {
    sessionStorage.setItem(MONITOR_FLAG, "1");
  }
} catch (e) { /* ignore */ }

const IS_MONITOR = (() => {
  try { return sessionStorage.getItem(MONITOR_FLAG) === "1"; } catch (e) { return false; }
})();

// ---------- 选择器（多级降级） ----------
const ITEM_SELECTORS = [
  '[data-e2e="conversation-item"]',
  '[class*="conversationConversationItemwrapper"]',
  '[class*="ConversationItemwrapper"]',
  '[class*="conversationItem"]'
];

const TITLE_SELECTORS = [
  '[data-e2e="conversation-title"]',
  '[class*="conversationConversationItemtitle"]',
  '[class*="ConversationItemtitle"]',
  '[class*="conversationTitle"]',
  '.FUWX84Hq'
];

const STATUS_SELECTORS = [
  '.Wa0KRQSP span',
  '[class*="ConversationItemDesc"]',
  '[class*="conversationDesc"]'
];

function pick(root, selectors) {
  for (const sel of selectors) {
    try {
      const el = root.querySelector(sel);
      if (el) return el;
    } catch (e) { /* 语法不支持就跳过 */ }
  }
  return null;
}

function pickAll(selectors) {
  for (const sel of selectors) {
    try {
      const list = [...document.querySelectorAll(sel)];
      if (list.length) return list;
    } catch (e) { /* 跳过 */ }
  }
  return [];
}

function isVisible(el) {
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
}

// ---------- 采样 ----------
async function sampleOnce() {
  if (!chrome?.runtime?.sendMessage) return;

  const now = new Date().toISOString().replace("T", " ").slice(0, 19);

  let targets = [];
  let autoOpenPanel = true;
  try {
    const cfg = await chrome.storage.local.get(["targets", "settings"]);
    targets = Array.isArray(cfg.targets) ? cfg.targets : [];
    autoOpenPanel = cfg.settings?.autoOpenPanel !== false;
  } catch (e) {
    console.warn("读取配置失败", e);
  }

  let items = pickAll(ITEM_SELECTORS).filter(isVisible);
  let openedPanel = false;

  // 面板关着（会话项不在 DOM/不可见）→ 自动点「消息」入口打开
  if (!items.length && IS_MONITOR && autoOpenPanel) {
    openedPanel = openMessagePanel();
    if (openedPanel) {
      await sleep(900);
      items = pickAll(ITEM_SELECTORS).filter(isVisible);
    }
  }

  let matched = 0;
  const reported = [];

  for (const item of items) {
    const displayName = getDisplayName(item);
    if (!displayName) continue;

    const target = resolveTarget(displayName, targets);
    if (!target) continue;

    const rawStatus = getRawStatus(item);
    const online = isOnlineDot(item) || isPureOnlineText(rawStatus);

    await send({
      type: "record",
      payload: {
        time: now,
        name: target.label,          // 统一用固定名落库，改昵称不断档
        status: online ? "在线" : "离线",
        online,
        raw_status: rawStatus || "unknown"
      }
    });

    matched++;
    reported.push(`${target.label}${online ? "在线" : "离线"}`);
  }

  try {
    await chrome.storage.local.set({
      last_sample: {
        at: now,
        items: items.length,
        matched,
        openedPanel,
        monitor: IS_MONITOR,
        names: reported.slice(0, 30)
      }
    });
  } catch (e) { /* ignore */ }

  console.log(
    `[DyOnlineRecorder+] ${now} items=${items.length} matched=${matched} monitor=${IS_MONITOR} openedPanel=${openedPanel}`
  );
}

function getDisplayName(item) {
  const el = pick(item, TITLE_SELECTORS);
  if (!el) return null;
  const text = (el.innerText || el.textContent || "").trim();
  if (!text) return null;
  // [data-e2e="conversation-title"] 的 innerText 可能是「名字\n未读数\n时间」，第一行才是名字
  const firstLine = text.split("\n").map(s => s.trim()).filter(Boolean)[0];
  return firstLine || null;
}

function getRawStatus(item) {
  const el = pick(item, STATUS_SELECTORS);
  if (!el) return "";
  return (el.innerText || el.textContent || "")
    .split("\n").map(s => s.trim()).filter(Boolean).join(" ").trim();
}

// 绿点判定：先试原版用过的 class，再退化为「小尺寸 + 绿色背景」的通用扫描
function isOnlineDot(item) {
  const known = item.querySelector(".R9Lraxqu");
  if (known && isVisible(known)) return true;

  for (const el of item.querySelectorAll("*")) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || r.width > 16 || r.height > 16) continue;
    const bg = getComputedStyle(el).backgroundColor;
    const m = /rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/.exec(bg);
    if (!m) continue;
    const rr = Number(m[1]), gg = Number(m[2]), bb = Number(m[3]);
    // 明显偏绿、且不是灰色/白色
    if (gg >= 130 && gg > rr + 25 && gg > bb + 10) return true;
  }
  return false;
}

function isPureOnlineText(text) {
  if (!text) return false;
  // 只认纯在线文案；「昨天在线」「3分钟前在线」这类是离线
  return /^(在线|当前在线|在线中|现在在线)$/.test(text);
}

function resolveTarget(displayName, targets) {
  const name = displayName.trim();
  return targets.find(t =>
    t.label === name || (Array.isArray(t.aliases) && t.aliases.includes(name))
  ) || null;
}

function openMessagePanel() {
  if (pickAll(ITEM_SELECTORS).some(isVisible)) return false; // 面板已经开着，别再点（toggle）
  const entry = document.querySelector('[data-e2e="im-entry"]');
  if (!entry) return false;
  const leaf = entry.querySelector("i") || entry;
  // 抖音的「消息」按钮事件挂在内层和容器上：两个都点一下
  try { leaf.click(); } catch (e) {}
  try { entry.click(); } catch (e) {}
  return true;
}

function getVisibleNames() {
  const names = [];
  for (const item of pickAll(ITEM_SELECTORS).filter(isVisible)) {
    const name = getDisplayName(item);
    if (name && !names.includes(name)) names.push(name);
  }
  return names;
}

function send(msg) {
  return new Promise(resolve => {
    try {
      chrome.runtime.sendMessage(msg, () => { void chrome.runtime.lastError; resolve(); });
    } catch (e) { resolve(); }
  });
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type === "sample-once") {
    sampleOnce();
    sendResponse?.({ ok: true });
    return false;
  }
  if (msg?.type === "list-names") {
    sendResponse?.({ names: getVisibleNames() });
    return false;
  }
  if (msg?.type === "open-panel") {
    sendResponse?.({ ok: openMessagePanel() });
    return false;
  }
  return false;
});

console.log("✅ Douyin Online Recorder (Plus) content.js loaded", { IS_MONITOR });
