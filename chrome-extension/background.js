'use strict';

/* ちいかわ＆メロジョイ 自動購入サポート — background (Manifest V3 service worker)
 *
 * 役割：
 *  - 「自動モード」が ON のタブ（tabId）だけを chrome.storage.session に記録する
 *  - 記録されたタブだけが content.js から自動進行の許可をもらえる
 *  - ポップアップからの ON/OFF・設定変更・停止を受け付ける
 *
 * 誤爆防止の考え方：
 *  - 自動モードは、PC版の「スタート」（🚀 自動購入スタート／12時速購入）
 *    から開いた URL（末尾に #pickle_auto=1 / ?pickle_auto=1 が付いたもの）を
 *    開いたタブだけ。
 *  - サーバー側のリダイレクトで URL のしるしが消えても、
 *    一度登録した tabId で覚えているので途切れない。
 *    （メロジョイは /account → shopify.com → /checkouts/ と、サイトをまたぐ）
 *  - 自動モードには有効期限（60分）があり、タブを閉じる／完了する／
 *    対象外のサイトへ移ると自動で OFF になる。
 */

var DEFAULTS = { intervalMs: 1000, clickFinal: true };
var AUTO_TTL_MS = 60 * 60 * 1000; // 自動モードの有効期限（60分）
var ALLOWED_HOSTS = [
  'chiikawamarket.jp',
  'mellojoyjapan.com',
  'shopify.com',        // checkout / pay / accounts など（Shop Pay のログイン・決済）
  'shop.app',
  'myshopify.com',
  'oceanpayment.com'    // メロジョイの決済で Google Pay を選ぶと移る先（secure.oceanpayment.com）
];
var MARKER_RE = /(^|[#&?])pickle_auto=1([&#]|$)/;

function now() {
  return Date.now();
}

function hostOf(url) {
  try {
    return new URL(url).hostname.toLowerCase();
  } catch (e) {
    return '';
  }
}

function isAllowedUrl(url) {
  var h = hostOf(url);
  if (!h) return true; // 判定できないときは消さない（買い物の途中で止めない）
  for (var i = 0; i < ALLOWED_HOSTS.length; i++) {
    var base = ALLOWED_HOSTS[i];
    if (h === base || h.slice(-(base.length + 1)) === '.' + base) return true;
  }
  return false;
}

function clampInterval(value) {
  var v = Number(value);
  if (!isFinite(v) || v <= 0) v = DEFAULTS.intervalMs;
  return Math.max(400, Math.min(5000, Math.round(v)));
}

/* ---------------------------------------------------------- storage */

async function readAutoTabs() {
  var got = await chrome.storage.session.get('autoTabs');
  var tabs = (got && got.autoTabs) || {};
  var changed = false;
  Object.keys(tabs).forEach(function (key) {
    var entry = tabs[key];
    if (!entry || !entry.deadline || entry.deadline <= now()) {
      delete tabs[key];
      changed = true;
    }
  });
  if (changed) await chrome.storage.session.set({ autoTabs: tabs });
  return tabs;
}

async function writeAutoTabs(tabs) {
  await chrome.storage.session.set({ autoTabs: tabs });
}

async function readSettings() {
  var got = await chrome.storage.local.get('settings');
  var stored = (got && got.settings) || {};
  return {
    intervalMs: clampInterval(stored.intervalMs),
    clickFinal: stored.clickFinal !== false
  };
}

async function saveSettings(patch) {
  var current = await readSettings();
  var next = {
    intervalMs: clampInterval(patch.intervalMs != null ? patch.intervalMs : current.intervalMs),
    clickFinal: patch.clickFinal != null ? !!patch.clickFinal : current.clickFinal
  };
  await chrome.storage.local.set({ settings: next });
  return next;
}

/* ---------------------------------------------------------- badge / tab */

function setBadge(tabId, text) {
  if (tabId == null) return;
  try {
    chrome.action.setBadgeText({ tabId: tabId, text: text || '' });
    if (text) {
      chrome.action.setBadgeBackgroundColor({ tabId: tabId, color: '#C24468' });
      chrome.action.setBadgeTextColor({ tabId: tabId, color: '#FFFFFF' });
    }
  } catch (e) {
    /* タブが閉じているときなど */
  }
}

function notifyTab(tabId) {
  if (tabId == null) return;
  try {
    chrome.tabs.sendMessage(tabId, { type: 'STATE_CHANGED' }, function () {
      if (chrome.runtime.lastError) {
        /* content script が居ないページでは何もしない */
      }
    });
  } catch (e) {
    /* noop */
  }
}

async function markAuto(tabId, eventText) {
  var tabs = await readAutoTabs();
  var previous = tabs[tabId] || {};
  tabs[tabId] = {
    since: previous.since || now(),
    deadline: now() + AUTO_TTL_MS,
    lastEvent: eventText ? { text: eventText, at: now() } : previous.lastEvent || null
  };
  await writeAutoTabs(tabs);
  setBadge(tabId, 'ON');
  return tabs[tabId];
}

async function clearAuto(tabId, eventText) {
  var tabs = await readAutoTabs();
  var entry = tabs[tabId];
  delete tabs[tabId];
  await writeAutoTabs(tabs);
  setBadge(tabId, '');
  if (entry && eventText) {
    /* 終了理由は「直近の出来事」として残す（次に ON したときに見える） */
    await chrome.storage.local.set({
      lastResult: { tabId: tabId, text: eventText, at: now() }
    });
  }
}

async function updateEvent(tabId, text) {
  var tabs = await readAutoTabs();
  var entry = tabs[tabId];
  if (!entry) return;
  if (entry.lastEvent && entry.lastEvent.text === text) return;
  entry.lastEvent = { text: text, at: now() };
  await writeAutoTabs(tabs);
}

/* ---------------------------------------------------------- messages */

async function handleMessage(msg, sender) {
  var type = msg && msg.type;
  var senderTabId = sender && sender.tab ? sender.tab.id : null;

  if (type === 'AUTO_HELLO') {
    if (senderTabId === null || senderTabId === undefined) {
      return { ok: false, auto: false, settings: await readSettings() };
    }
    var tabs = await readAutoTabs();
    if (msg.marker && !tabs[senderTabId]) {
      await markAuto(senderTabId, '自動モード開始（🚀から起動）');
      tabs = await readAutoTabs();
    }
    var entry = tabs[senderTabId];
    return {
      ok: true,
      tabId: senderTabId,
      auto: !!entry,
      deadline: entry ? entry.deadline : 0,
      settings: await readSettings()
    };
  }

  if (type === 'AUTO_EVENT') {
    if (senderTabId !== null && senderTabId !== undefined && msg.text) {
      await updateEvent(senderTabId, String(msg.text).slice(0, 120));
    }
    return { ok: true };
  }

  if (type === 'AUTO_DONE' || type === 'AUTO_STOP') {
    var target = senderTabId !== null && senderTabId !== undefined ? senderTabId : msg.tabId;
    if (target !== null && target !== undefined) {
      await clearAuto(target, type === 'AUTO_DONE' ? (msg.text ? String(msg.text) : '完了') : '手動で停止しました');
    }
    return { ok: true };
  }

  if (type === 'POPUP_STATE') {
    var tabId = msg.tabId;
    var list = await readAutoTabs();
    var current = tabId !== null && tabId !== undefined ? list[tabId] : null;
    var result = await chrome.storage.local.get('lastResult');
    var canUse = false;
    if (tabId !== null && tabId !== undefined) {
      try {
        var tab = await chrome.tabs.get(tabId);
        /* host 権限があるサイトだけ URL が読める */
        canUse = !!(tab && tab.url && isAllowedUrl(tab.url));
      } catch (e) {
        canUse = false;
      }
    }
    return {
      ok: true,
      tabId: tabId,
      auto: !!current,
      deadline: current ? current.deadline : 0,
      lastEvent: current ? current.lastEvent : null,
      settings: await readSettings(),
      lastResult: (result && result.lastResult) || null,
      canUse: canUse
    };
  }

  if (type === 'SET_AUTO') {
    if (msg.auto) await markAuto(msg.tabId, '手動でON');
    else await clearAuto(msg.tabId, '手動でOFF');
    notifyTab(msg.tabId);
    return { ok: true, auto: !!msg.auto };
  }

  if (type === 'SET_SETTINGS') {
    var settings = await saveSettings(msg.settings || {});
    var armed = await readAutoTabs();
    Object.keys(armed).forEach(function (key) {
      notifyTab(Number(key));
    });
    return { ok: true, settings: settings };
  }

  if (type === 'GET_SETTINGS') {
    return { ok: true, settings: await readSettings() };
  }

  return { ok: false, error: 'unknown message type' };
}

chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
  handleMessage(msg, sender).then(
    function (res) {
      sendResponse(res || { ok: true });
    },
    function (err) {
      sendResponse({ ok: false, error: String(err) });
    }
  );
  return true; // 非同期に応答する
});

/* ---------------------------------------------------------- tab events */

chrome.tabs.onUpdated.addListener(function (tabId, changeInfo, tab) {
  var url = changeInfo && changeInfo.url;
  if (!url) return;
  readAutoTabs().then(function (tabs) {
    if (MARKER_RE.test(url) && !tabs[tabId]) {
      return markAuto(tabId, '自動モード開始（URLのしるしを検出）');
    }
    if (tabs[tabId] && !isAllowedUrl(url)) {
      return clearAuto(tabId, '別のサイトへ移動したためOFF');
    }
    return null;
  }).catch(function () {});
});

chrome.tabs.onRemoved.addListener(function (tabId) {
  clearAuto(tabId, null).catch(function () {});
});

/* ---------------------------------------------------------- lifecycle */

async function clearAll() {
  var tabs = await readAutoTabs().catch(function () { return {}; });
  Object.keys(tabs).forEach(function (key) {
    setBadge(Number(key), '');
  });
  await chrome.storage.session.set({ autoTabs: {} }).catch(function () {});
}

chrome.runtime.onInstalled.addListener(function () {
  clearAll();
});

chrome.runtime.onStartup.addListener(function () {
  clearAll();
});
