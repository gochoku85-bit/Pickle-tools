'use strict';

/* ポップアップ：開いているタブの自動モード ON/OFF と設定 */

(function () {
  var state = { tabId: null, auto: false, deadline: 0, canUse: false, settings: { intervalMs: 1000, clickFinal: true } };

  var statusEl = document.getElementById('status');
  var statusTitle = document.getElementById('statusTitle');
  var statusDetail = document.getElementById('statusDetail');
  var toggleBtn = document.getElementById('toggle');
  var stopBtn = document.getElementById('stop');
  var intervalSelect = document.getElementById('interval');
  var clickFinalBox = document.getElementById('clickFinal');

  function send(msg, callback) {
    chrome.runtime.sendMessage(msg, function (res) {
      if (chrome.runtime.lastError) {
        if (callback) callback(null);
        return;
      }
      if (callback) callback(res || null);
    });
  }

  function remainingLabel(deadline) {
    var left = Math.max(0, Math.round((deadline - Date.now()) / 60000));
    return '残り約' + left + '分';
  }

  function render() {
    statusEl.classList.toggle('on', !!state.auto);
    if (state.auto) {
      statusTitle.textContent = '自動モード ON';
      var parts = [];
      if (state.settings.clickFinal) parts.push('支払いボタンも自動で押します');
      else parts.push('決済画面で止まります');
      parts.push('更新間隔 ' + (state.settings.intervalMs / 1000).toFixed(1) + '秒');
      parts.push(remainingLabel(state.deadline));
      if (state.lastEvent && state.lastEvent.text) parts.push(state.lastEvent.text);
      statusDetail.textContent = parts.join(' ／ ');
      toggleBtn.style.display = 'none';
      stopBtn.style.display = 'block';
    } else {
      statusTitle.textContent = state.canUse ? 'このタブは自動モード OFF' : 'このページでは動きません';
      if (state.lastResult && state.lastResult.text) {
        statusDetail.textContent = '前回：' + state.lastResult.text;
      } else if (state.canUse) {
        statusDetail.textContent = 'ちいかわマーケット・メロジョイジャパンのカート／決済ページで使えます。';
      } else {
        statusDetail.textContent = 'ちいかわマーケット・メロジョイジャパンのページを開いてから使ってください。';
      }
      toggleBtn.style.display = 'block';
      toggleBtn.textContent = 'このタブで自動モードON';
      toggleBtn.disabled = !state.canUse;
      stopBtn.style.display = 'none';
    }
    intervalSelect.value = String(state.settings.intervalMs);
    if (intervalSelect.value !== String(state.settings.intervalMs)) {
      intervalSelect.value = '1000';
    }
    clickFinalBox.checked = state.settings.clickFinal !== false;
  }

  function load() {
    chrome.tabs.query({ active: true, currentWindow: true }, function (tabs) {
      var tab = tabs && tabs[0];
      var tabId = tab ? tab.id : null;
      send({ type: 'POPUP_STATE', tabId: tabId }, function (res) {
        if (!res || !res.ok) return;
        state.tabId = tabId;
        state.auto = !!res.auto;
        state.deadline = res.deadline || 0;
        state.lastEvent = res.lastEvent || null;
        state.lastResult = res.lastResult || null;
        state.canUse = !!res.canUse;
        if (res.settings) state.settings = res.settings;
        render();
      });
    });
  }

  toggleBtn.addEventListener('click', function () {
    if (state.tabId === null) return;
    send({ type: 'SET_AUTO', tabId: state.tabId, auto: true }, function () {
      load();
    });
  });

  stopBtn.addEventListener('click', function () {
    if (state.tabId === null) return;
    send({ type: 'SET_AUTO', tabId: state.tabId, auto: false }, function () {
      load();
    });
  });

  intervalSelect.addEventListener('change', function () {
    state.settings.intervalMs = Number(intervalSelect.value) || 1000;
    send({ type: 'SET_SETTINGS', settings: { intervalMs: state.settings.intervalMs } }, function (res) {
      if (res && res.settings) state.settings = res.settings;
      render();
    });
  });

  clickFinalBox.addEventListener('change', function () {
    state.settings.clickFinal = !!clickFinalBox.checked;
    send({ type: 'SET_SETTINGS', settings: { clickFinal: state.settings.clickFinal } }, function (res) {
      if (res && res.settings) state.settings = res.settings;
      render();
    });
  });

  load();
})();
