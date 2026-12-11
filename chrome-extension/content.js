'use strict';

/* ちいかわ＆メロジョイ 自動購入サポート — content script
 *
 * 自動モードが ON のタブだけで動く。
 *   1) hCaptcha / checkpoint 画面 → 何もせず待つ（手動で解いてもらう）
 *   0) ログイン／認証画面（Shop / Shop Pay / ストアのアカウント）
 *      → 更新も押下もせず待つ（手動でログインしてもらう）
 *   2) 「Something went wrong」「リンクはもう存在しておりません」等
 *      → 設定した間隔（既定 1000ms）で自動リロード
 *   3) カート画面（商品が入っている） → 「ご購入手続きへ」を1回だけ押す
 *   4) 決済画面（/checkouts/...・shop.app・Shop Pay）
 *      → 「Google Pay」の選択肢があれば選び、支払いボタンが押せるように
 *        なったら1回だけ押す（Google Pay は外部の決済画面へ移るので、
 *        押したあとも自動モードを続ける）
 *   5) Oceanpayment の決済画面（secure.oceanpayment.com）
 *      → 黒い「G Pay」ボタンを1回だけ押して自動モードを終了
 *   6) 完了画面（/thank_you など） → 自動モードを終了
 *
 * ちいかわマーケット（chiikawamarket.jp）とメロジョイジャパン
 * （mellojoyjapan.com / Shopify の決済・ログイン）の両方で動く。
 * 画面右上に小さなバッジで状態を出し、「停止」でいつでも止められる。
 */

(function (root) {
  var DEFAULTS = { intervalMs: 1000, clickFinal: true };
  var MAX_RELOADS = 3600; // 1秒間隔で1時間ぶん。暴走しないための上限
  var BACKOFF_MS = 3000; // 429（アクセス制限）のときは3秒待つ

  /* ------------------------------------------------------------ 判定（純粋関数） */

  var CAPTCHA_PATH_RE = /\/(checkpoint|challenge)(\/|\?|$)/i;
  var CHECKOUT_RE = /\/checkouts?\//i;
  /* ログイン／認証の画面。ここでは更新も押下もせず、手動のログインを待つ。
   * メロジョイの「Shopで続行」は mellojoyjapan.com/account/login から
   * shopify.com/<ストアID>/account へ移り、ログイン後に /checkouts/ へ進む。 */
  var AUTH_PATH_RE = /(^|\/)(account|accounts|login|signin|sign_in|customer_authentication)(\/|$)/i;
  var COMPLETE_RE = /(^|\/)(thank_you|thank-you)(\/|$)|(^|\/)orders\/[^/]+/i;
  var BUSY_RE = /(too many requests|混み合っています|アクセスが集中|リクエストが多すぎます|rate limit)|(^|[\s>])429([\s<]|$)/i;
  var SOLD_RE = /(売り切れ|在庫がありません|在庫切れ|販売終了|SOLD\s?OUT|sold\s?out)/;
  var ERROR_TEXTS = [
    'Something went wrong',
    'リンクは存在しません',
    'リンクはもう存在しておりません',
    'リンクはもう存在していません',
    'This page is not available',
    'ページが見つかりません',
    'ページを表示できません',
    'お探しのページは見つかりません',
    'カートに追加できませんでした',
    'カートに入れることができませんでした',
    'カートは空です',
    'Your cart is empty'
  ];

  var OCEAN_BASE_HOST = 'oceanpayment.com';

  function isOceanHost(host) {
    if (!host) return false;
    return host === OCEAN_BASE_HOST || host.slice(-(OCEAN_BASE_HOST.length + 1)) === '.' + OCEAN_BASE_HOST;
  }

  function classify(info) {
    info = info || {};
    var url = info.url || '';
    var text = info.text || '';
    var path = '';
    var host = '';
    try {
      var parsed = new URL(url);
      path = parsed.pathname || '';
      host = (parsed.hostname || '').toLowerCase();
    } catch (e) {
      path = '';
      host = '';
    }

    var isShopPayHost =
      host === 'shop.app' ||
      host.slice(-9) === '.shop.app' ||
      host === 'pay.shopify.com' ||
      host === 'checkout.shopify.com' ||
      host === 'checkouts.shopify.com';
    var isShopifyHost = host === 'shopify.com' || host.slice(-12) === '.shopify.com';

    if (info.hasCaptcha || CAPTCHA_PATH_RE.test(path)) return { state: 'captcha' };
    if (COMPLETE_RE.test(path)) return { state: 'complete' };
    if (isShopPayHost && /(ご注文ありがとうございます|注文が完了|Thank you for your order|Order confirmed)/i.test(text)) {
      return { state: 'complete' };
    }
    /* メロジョイの決済で「Google Pay」を選ぶと移る Oceanpayment の画面。
     * ここでは黒い「G Pay」ボタンを押すだけなので、checkout より先に判定する。 */
    if (isOceanHost(host)) return { state: 'oceanpayment' };
    if (CHECKOUT_RE.test(path) || isShopPayHost) return { state: 'checkout' };
    /* shopify.com のアカウント画面（shopify.com/<ストアID>/account など）や
     * ストアのログイン画面は、更新せずに待つ。エラー文言より先に見る
     * （ログイン画面の下に「カートは空です」等が混ざることがあるため）。 */
    if (AUTH_PATH_RE.test(path) || (isShopifyHost && /(account|login|signin)/i.test(path))) {
      return { state: 'auth' };
    }
    if (BUSY_RE.test(text)) return { state: 'busy', reason: 'アクセス制限' };
    /* エラー画面の判定を「売り切れ」より先に行う。
     * 公開待ちのエラーページでも、ヘッダー・フッター・おすすめ商品などに
     * 「在庫がありません」等の文字が混ざることがあり、それを拾って
     * 自動更新を止めてしまうのを防ぐため。 */
    for (var i = 0; i < ERROR_TEXTS.length; i++) {
      if (text.indexOf(ERROR_TEXTS[i]) !== -1) {
        return { state: 'error', reason: ERROR_TEXTS[i] };
      }
    }
    if (/(^|[\s>])(404|410)([\s<]|$)/.test(text)) {
      return { state: 'error', reason: 'HTTP 404/410' };
    }
    if (SOLD_RE.test(text)) return { state: 'soldout', reason: '在庫なし／販売終了' };
    if (/\/cart\//.test(path)) return { state: 'cart' };
    return { state: 'wait' };
  }

  var PAY_SELECTORS = [
    '#checkout-pay-button',
    'button[id*="checkout-pay-button"]',
    '[data-testid="checkout-pay-button"]',
    '[data-testid*="pay-button"]',
    '[data-testid*="payNow"]',
    'button[name="complete-payment"]',
    '#continue_button'
  ];
  var PAY_TEXT_RE = /(今すぐ支払う|注文を完了する|注文を確定する|購入を確定する|注文を確定|Shop Payで支払う|Pay now|Complete order|Place order|Pay\s+[¥$€£0-9]|^[¥$€£0-9,.\s円]*支払う$)/i;
  var PAY_EXCLUDE_RE = /(変更|選択|編集|追加|戻る|キャンセル|削除|方法|について|ヘルプ|規約|change|edit|select|add|back|cancel|remove|method|help|terms)/i;

  var PROCEED_SELECTORS = [
    'button[name="checkout"]',
    'input[name="checkout"]',
    '#checkout',
    '.cart__checkout-button',
    'button[data-testid="cart-checkout-button"]'
  ];
  var PROCEED_TEXT_RE = /^(ご購入手続きへ|購入手続きへ|レジに進む|チェックアウト|Checkout)/i;

  function normalizeText(value) {
    return String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  }

  function isVisible(el) {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    var rect = el.getBoundingClientRect();
    if (!rect || rect.width <= 1 || rect.height <= 1) return false;
    var style = null;
    try {
      var view = (el.ownerDocument && el.ownerDocument.defaultView) || window;
      style = view.getComputedStyle(el);
    } catch (e) {
      style = null;
    }
    if (style) {
      if (style.visibility === 'hidden' || style.display === 'none') return false;
      if (Number(style.opacity) === 0) return false;
    }
    return true;
  }

  function isBlocked(el) {
    if (!el) return true;
    if (el.disabled === true) return true;
    if (el.getAttribute('aria-disabled') === 'true') return true;
    if (el.getAttribute('aria-busy') === 'true') return true;
    if (el.classList && (el.classList.contains('disabled') || el.classList.contains('btn--disabled'))) return true;
    if (!isVisible(el)) return true;
    return false;
  }

  function queryDeepAll(rootNode, selector, out) {
    out = out || [];
    if (!rootNode || typeof rootNode.querySelectorAll !== 'function') return out;
    var matched = rootNode.querySelectorAll(selector);
    for (var i = 0; i < matched.length; i++) out.push(matched[i]);
    var all = rootNode.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
      if (all[j].shadowRoot) {
        queryDeepAll(all[j].shadowRoot, selector, out);
      }
    }
    return out;
  }

  function findPayButton(doc) {
    doc = doc || document;
    var i;
    for (i = 0; i < PAY_SELECTORS.length; i++) {
      var list = queryDeepAll(doc, PAY_SELECTORS[i]);
      for (var k = 0; k < list.length; k++) {
        if (isVisible(list[k])) return list[k];
      }
    }
    var nodes = queryDeepAll(doc, 'button, input[type="submit"], [role="button"]');
    for (i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var label = normalizeText(el.innerText || el.value || el.getAttribute('aria-label') || '');
      if (label && PAY_TEXT_RE.test(label) && !PAY_EXCLUDE_RE.test(label) && isVisible(el)) return el;
    }
    return null;
  }

  function findProceedButton(doc) {
    doc = doc || document;
    var i;
    for (i = 0; i < PROCEED_SELECTORS.length; i++) {
      var bySel = doc.querySelector(PROCEED_SELECTORS[i]);
      if (bySel && isVisible(bySel)) return bySel;
    }
    var nodes = doc.querySelectorAll('button, a[role="button"], [role="button"]');
    for (i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var label = normalizeText(el.innerText || el.getAttribute('aria-label') || '');
      if (PROCEED_TEXT_RE.test(label) && isVisible(el)) return el;
    }
    return null;
  }

  /* ------------------------------------------------------------ Google Pay（お支払い方法） */

  var GPAY_OPTION_RE = /(google\s*pay|g\s*pay)/i;
  var CARD_OPTION_RE = /(credit\s*\/?\s*debit|credit\s*card|debit\s*card|クレジット|デビット)/i;

  function ownerDoc(el) {
    return (el && el.ownerDocument) || document;
  }

  function closestLabel(el) {
    if (!el) return null;
    try {
      if (typeof el.closest === 'function') {
        var lab = el.closest('label');
        if (lab) return lab;
      }
    } catch (e) {
      /* noop */
    }
    var id = el.getAttribute && el.getAttribute('id');
    if (!id) return null;
    var doc = ownerDoc(el);
    try {
      var esc = (window.CSS && window.CSS.escape) ? window.CSS.escape(id) : String(id).replace(/(["\\])/g, '\\$1');
      return doc.querySelector('label[for="' + esc + '"]');
    } catch (e) {
      return null;
    }
  }

  function optionText(el) {
    if (!el) return '';
    var doc = ownerDoc(el);
    var parts = [];
    var aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria) parts.push(aria);
    var labelled = el.getAttribute && el.getAttribute('aria-labelledby');
    if (labelled) {
      var ids = String(labelled).split(/\s+/);
      for (var i = 0; i < ids.length; i++) {
        var named = null;
        try {
          named = doc.getElementById(ids[i]);
        } catch (e) {
          named = null;
        }
        if (named) parts.push(named.innerText || named.textContent || '');
      }
    }
    var label = closestLabel(el);
    if (label) parts.push(label.innerText || label.textContent || '');
    if (el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') {
      parts.push(el.innerText || el.textContent || '');
    }
    return normalizeText(parts.join(' '));
  }

  function isChoiceChecked(el) {
    if (!el) return false;
    if (el.checked === true) return true;
    if (el.getAttribute && el.getAttribute('aria-checked') === 'true') return true;
    if (el.classList && (el.classList.contains('selected') || el.classList.contains('is-selected'))) return true;
    if (typeof el.querySelector === 'function') {
      var inner = el.querySelector('input[type="radio"]');
      if (inner && inner.checked === true) return true;
    }
    return false;
  }

  /* 決済画面の「Google Pay」選択肢（ラジオボタン／行）を探す。
   * メロジョイは Shopify の決済ではなく独自の決済画面で、
   * 「GooglePay」「Credit/Debit Card」の2択から選ぶ形になっている。 */
  function findGpayOption(doc) {
    doc = doc || document;
    var nodes = queryDeepAll(doc, 'input[type="radio"], [role="radio"]');
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var text = optionText(el);
      if (!text || !GPAY_OPTION_RE.test(text)) continue;
      /* 「Credit/Debit Card にリダイレクトされます」のような説明文だけの行を掴まない */
      if (CARD_OPTION_RE.test(text) && !/google/i.test(text)) continue;
      var label = closestLabel(el);
      var clickTarget = (label && isVisible(label)) ? label : el;
      if (!isVisible(el) && !(label && isVisible(label))) continue;
      var checked = isChoiceChecked(el) || (label ? isChoiceChecked(label) : false);
      return { radio: el, label: label, clickTarget: clickTarget, checked: checked };
    }
    return null;
  }

  var GPAY_BUTTON_RE = /(g\s*pay|google\s*pay|googlepay|gpay)/i;
  var CANCEL_BUTTON_RE = /(キャンセル|cancel|戻る|閉じる|close|back)/i;
  var CLICKABLE_SELECTOR =
    'button, [role="button"], a, input[type="button"], input[type="submit"], [onclick]';

  function describeElement(el) {
    var parts = [];
    try {
      parts.push(el.innerText || '');
      parts.push(el.textContent || '');
      parts.push(el.value || '');
      parts.push(el.getAttribute('aria-label') || '');
      parts.push(el.getAttribute('title') || '');
      parts.push(el.getAttribute('data-testid') || '');
      parts.push(el.getAttribute('name') || '');
      parts.push(el.id || '');
      var cls = el.className;
      parts.push(cls && typeof cls === 'object' && cls.baseVal !== undefined ? cls.baseVal : (cls || ''));
    } catch (e) {
      /* noop */
    }
    return normalizeText(parts.join(' '));
  }

  function iframeDocs(doc) {
    var out = [];
    var iframes = doc.querySelectorAll('iframe');
    for (var i = 0; i < iframes.length; i++) {
      var idoc = null;
      try {
        idoc = iframes[i].contentDocument;
      } catch (e) {
        idoc = null; /* 別サイトの iframe（Google など）は中を見られない */
      }
      if (idoc) out.push(idoc);
    }
    return out;
  }

  function findGpayButtonIn(doc, depth) {
    depth = depth || 0;
    var nodes = queryDeepAll(doc, CLICKABLE_SELECTOR);
    var fallback = null;
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var desc = describeElement(el);
      if (!desc || !GPAY_BUTTON_RE.test(desc)) continue;
      var labelText = normalizeText(el.innerText || el.value || el.getAttribute('aria-label') || '');
      if (labelText && CANCEL_BUTTON_RE.test(labelText) && !GPAY_BUTTON_RE.test(labelText)) continue;
      if (!isVisible(el)) continue;
      if (!isBlocked(el)) return el;
      if (!fallback) fallback = el;
    }
    if (fallback) return fallback;
    if (depth < 2) {
      var docs = iframeDocs(doc);
      for (var j = 0; j < docs.length; j++) {
        var found = findGpayButtonIn(docs[j], depth + 1);
        if (found) return found;
      }
    }
    return null;
  }

  /* Oceanpayment の画面の黒い「G Pay」ボタン（「キャンセル」は押さない） */
  function findGpayButton(doc) {
    return findGpayButtonIn(doc || document, 0);
  }

  /* 押せるボタンが無く、Google の iframe の中にありそうなときの目印 */
  function hasGooglePayFrame(doc) {
    doc = doc || document;
    var iframes = doc.querySelectorAll('iframe');
    for (var i = 0; i < iframes.length; i++) {
      var src = String(iframes[i].getAttribute('src') || '') + ' ' + String(iframes[i].getAttribute('title') || '');
      if (/(pay\.google|google[^ ]*pay|gpay)/i.test(src)) return true;
    }
    return false;
  }

  function hasCaptchaWidget(doc) {
    doc = doc || document;
    var iframes = doc.querySelectorAll('iframe');
    for (var i = 0; i < iframes.length; i++) {
      var src = (iframes[i].getAttribute('src') || '').toLowerCase();
      if (
        src.indexOf('hcaptcha') !== -1 ||
        src.indexOf('challenges.cloudflare.com') !== -1 ||
        src.indexOf('recaptcha') !== -1
      ) {
        return true;
      }
    }
    var nodes = doc.querySelectorAll(
      '.h-captcha, [data-hcaptcha-widget-id], #hcaptcha, #cf-challenge-running, ' +
      '.cf-turnstile, .shopify-challenge__container, form[action*="challenge"]'
    );
    if (nodes && nodes.length) return true;
    var text = '';
    try {
      text = (doc.body && doc.body.innerText) || '';
    } catch (e) {
      text = '';
    }
    if (/hCaptcha|キャプチャ認証|ロボットではありません/i.test(text)) return true;
    return false;
  }

  /* ------------------------------------------------------------ 状態 */

  var state = {
    auto: false,
    settings: { intervalMs: DEFAULTS.intervalMs, clickFinal: DEFAULTS.clickFinal },
    deadline: 0
  };
  var timer = null;
  var badgeHost = null;
  var badgeRoot = null;
  var reloads = 0;

  function readSessionNumber(key) {
    try {
      var raw = window.sessionStorage.getItem(key);
      return raw ? Number(raw) || 0 : 0;
    } catch (e) {
      return 0;
    }
  }

  function writeSession(key, value) {
    try {
      window.sessionStorage.setItem(key, String(value));
    } catch (e) {
      /* noop */
    }
  }

  /* ------------------------------------------------------------ 送受信 */

  function send(msg, callback) {
    try {
      chrome.runtime.sendMessage(msg, function (res) {
        if (chrome.runtime.lastError) {
          if (callback) callback(null);
          return;
        }
        if (callback) callback(res || null);
      });
    } catch (e) {
      if (callback) callback(null);
    }
  }

  function report(text) {
    send({ type: 'AUTO_EVENT', text: text });
  }

  function fetchState() {
    send({ type: 'AUTO_HELLO', marker: detectMarker() }, applyState);
  }

  function applyState(res) {
    if (!res) return;
    if (res.settings) {
      state.settings = {
        intervalMs: Number(res.settings.intervalMs) || DEFAULTS.intervalMs,
        clickFinal: res.settings.clickFinal !== false
      };
    }
    var was = state.auto;
    state.auto = !!res.auto;
    state.deadline = Number(res.deadline) || 0;

    if (state.auto && !was) {
      reloads = readSessionNumber('ccAutoReloads');
      tick();
    } else if (!state.auto && was) {
      clearTimeout(timer);
      timer = null;
      hideBadge();
    }
  }

  function detectMarker() {
    try {
      var hash = window.location.hash || '';
      var search = window.location.search || '';
      if (/(^|[#&?])pickle_auto=1([&#]|$)/.test(hash)) return true;
      if (/(^|[?&])pickle_auto=1([&#]|$)/.test(search)) return true;
    } catch (e) {
      /* noop */
    }
    return false;
  }

  /* ------------------------------------------------------------ バッジ */

  function ensureBadge() {
    if (badgeHost && badgeHost.isConnected) return;
    badgeHost = document.createElement('div');
    badgeHost.id = 'cc-auto-badge-host';
    badgeHost.setAttribute('data-cc-auto-badge', '1');
    badgeHost.style.cssText = 'position:fixed;top:10px;right:10px;z-index:2147483647;pointer-events:none;';
    badgeRoot = badgeHost.attachShadow({ mode: 'open' });
    badgeRoot.innerHTML =
      '<style>' +
      '.b{pointer-events:auto;display:flex;align-items:center;gap:8px;max-width:min(92vw,440px);' +
      'background:rgba(38,26,32,.93);color:#FFFFFF;padding:8px 10px;border-radius:999px;' +
      'box-shadow:0 10px 26px -10px rgba(0,0,0,.6);border:1px solid rgba(255,255,255,.18);' +
      'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Hiragino Sans","Noto Sans JP",sans-serif;' +
      'font-size:12px;font-weight:600;line-height:1.35;}' +
      '.i{flex:0 0 auto;font-size:13px;line-height:1;}' +
      '.t{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}' +
      '.s{flex:0 0 auto;font-family:inherit;font-size:11px;font-weight:700;line-height:1;' +
      'color:#FFC3D2;background:transparent;border:1px solid rgba(255,195,210,.6);' +
      'border-radius:999px;padding:6px 9px;cursor:pointer;}' +
      '.s:hover{background:rgba(255,195,210,.18);}' +
      '</style>' +
      '<div class="b"><span class="i"></span><span class="t"></span><button class="s" type="button">停止</button></div>';
    var target = document.documentElement || document.body;
    if (target) target.appendChild(badgeHost);
  }

  function setBadge(icon, text, kind) {
    ensureBadge();
    if (!badgeRoot) return;
    badgeHost.style.display = 'block';
    var iconEl = badgeRoot.querySelector('.i');
    var textEl = badgeRoot.querySelector('.t');
    var buttonEl = badgeRoot.querySelector('.s');
    if (iconEl) iconEl.textContent = icon || '';
    if (textEl) {
      textEl.textContent = text || '';
      textEl.title = text || '';
    }
    if (!buttonEl) return;
    if (kind === 'done' || kind === 'stop') {
      buttonEl.textContent = '閉じる';
      buttonEl.onclick = function () {
        badgeHost.style.display = 'none';
      };
    } else {
      buttonEl.textContent = '停止';
      buttonEl.onclick = function () {
        stopByUser();
      };
    }
    badgeHost.setAttribute('data-cc-auto-state', kind || '');
    badgeHost.setAttribute('data-cc-auto-text', text || '');
  }

  function hideBadge() {
    if (badgeHost) badgeHost.style.display = 'none';
  }

  function stopByUser() {
    state.auto = false;
    clearTimeout(timer);
    timer = null;
    send({ type: 'AUTO_STOP' });
    setBadge('⛔', '停止しました（自動モードOFF）', 'stop');
  }

  function finish(text) {
    state.auto = false;
    clearTimeout(timer);
    timer = null;
    send({ type: 'AUTO_DONE', text: text || '完了' });
  }

  /* ------------------------------------------------------------ 動き */

  function collectInfo() {
    var text = '';
    try {
      text = (document.body && document.body.innerText) || '';
    } catch (e) {
      text = '';
    }
    return {
      url: window.location.href,
      text: String(text).slice(0, 40000),
      hasCaptcha: hasCaptchaWidget(document)
    };
  }

  function schedule(ms) {
    clearTimeout(timer);
    var jitter = Math.round((Math.random() * 2 - 1) * 100);
    var wait = Math.max(200, Math.round(ms) + jitter);
    timer = window.setTimeout(tick, wait);
  }

  function reloadLater(ms, label, reason) {
    reloads += 1;
    writeSession('ccAutoReloads', reloads);
    if (reloads > MAX_RELOADS) {
      setBadge('🔴', '更新が' + MAX_RELOADS + '回に達したので止めました', 'stop');
      report('上限到達で停止');
      finish('更新回数の上限');
      return;
    }
    setBadge('🔄', label + '（' + reloads + '回目）', 'reload');
    report('自動更新 ' + reloads + '回目' + (reason ? ' / ' + reason : ''));
    clearTimeout(timer);
    timer = window.setTimeout(function () {
      try {
        window.location.reload();
      } catch (e) {
        /* noop */
      }
      /* リロードが通らなかったときのために、少しあとで見直す */
      timer = window.setTimeout(tick, 5000);
    }, Math.max(400, Math.round(ms)));
  }

  function handleCheckout() {
    /* メロジョイは「Google Pay」か「Credit/Debit Card」を選ぶ決済画面。
     * デフォルトは Credit/Debit Card なので、Google Pay に切り替えてから進む。
     * 何度も押さないよう、選択の試行回数を覚えておく（最大3回）。 */
    var gpayOption = findGpayOption(document);
    if (gpayOption && !gpayOption.checked) {
      var tries = readSessionNumber('ccAutoGpayTries');
      if (tries < 3) {
        writeSession('ccAutoGpayTries', tries + 1);
        setBadge('💳', 'Google Payを選択しています…', 'wait');
        try {
          gpayOption.clickTarget.click();
        } catch (e) {
          /* noop */
        }
        report('Google Pay を選択しました');
      } else {
        setBadge('💳', 'Google Payの選択待ち…（手動で選んでください）', 'wait');
      }
      schedule(500);
      return;
    }
    var gpayChosen = !!(gpayOption && gpayOption.checked);

    var button = findPayButton(document);
    if (!button) {
      setBadge('🟢', '決済画面を検出（支払いボタンの表示待ち）', 'wait');
      schedule(600);
      return;
    }
    if (isBlocked(button)) {
      setBadge('🟢', '支払いボタンの準備待ち…', 'wait');
      schedule(500);
      return;
    }
    if (!state.settings.clickFinal) {
      setBadge('🔵', '決済画面で停止中（手動で支払ってください）', 'stop');
      schedule(1500);
      return;
    }
    if (readSessionNumber('ccAutoPayClicks') > 0) {
      if (gpayChosen) {
        setBadge('🔄', '決済画面（G Payボタン）へ移動中…', 'wait');
      } else {
        setBadge('✅', '支払いボタンは押済みです（二重押ししません）', 'done');
      }
      schedule(2000);
      return;
    }

    /* ここで1回だけ押す。
     * Google Pay を選んでいる場合は外部（secure.oceanpayment.com）へ移るので、
     * 押したあとも自動モードを終了せず、移った先の G Pay ボタンまで続ける。 */
    writeSession('ccAutoPayClicks', 1);
    var label = normalizeText(button.innerText || button.value || '');
    try {
      button.scrollIntoView({ block: 'center' });
    } catch (e) {
      /* noop */
    }
    var clicked = false;
    try {
      button.click();
      clicked = true;
    } catch (e) {
      clicked = false;
    }
    if (gpayChosen) {
      setBadge('🔄', '決済画面（G Payボタン）へ移動中…', 'wait');
      report((clicked ? '支払いボタンを押しました' : '支払いボタンを押せませんでした') +
             (label ? '：' + label : '') + '（Google Pay・決済画面へ）');
      schedule(1200);
      return;
    }
    setBadge(
      '✅',
      clicked ? '支払いボタンを押しました（画面を確認してください）' : '支払いボタンを押せませんでした（手動で押してください）',
      'done'
    );
    report((clicked ? '支払いボタンを押しました' : '支払いボタンを押せませんでした') + (label ? '：' + label : ''));
    finish(clicked ? '支払いボタンを押しました' : '支払いボタンを押せませんでした');
  }

  /* Oceanpayment の決済画面：黒い「G Pay」ボタンを1回だけ押して終了 */
  function handleOceanpayment() {
    var button = findGpayButton(document);
    if (!button) {
      if (hasGooglePayFrame(document)) {
        setBadge('⚪', 'G Payボタンを手動で押してください（Googleの枠内）', 'wait');
      } else {
        setBadge('🔵', 'G Payボタンの表示待ち…', 'wait');
      }
      schedule(600);
      return;
    }
    if (isBlocked(button)) {
      setBadge('🔵', 'G Payボタンの準備待ち…', 'wait');
      schedule(500);
      return;
    }
    if (!state.settings.clickFinal) {
      setBadge('🔵', 'G Payの画面で停止中（手動で押してください）', 'stop');
      schedule(1500);
      return;
    }
    if (readSessionNumber('ccAutoOceanClicks') > 0) {
      setBadge('✅', 'G Payボタンは押済みです（画面を確認してください）', 'done');
      schedule(2000);
      return;
    }

    writeSession('ccAutoOceanClicks', 1);
    var label = describeElement(button).slice(0, 60);
    try {
      button.scrollIntoView({ block: 'center' });
    } catch (e) {
      /* noop */
    }
    var clicked = false;
    try {
      button.click();
      clicked = true;
    } catch (e) {
      clicked = false;
    }
    setBadge(
      '✅',
      clicked ? 'G Payボタンを押しました（画面を確認してください）' : 'G Payボタンを押せませんでした（手動で押してください）',
      'done'
    );
    report((clicked ? 'G Payボタンを押しました' : 'G Payボタンを押せませんでした') + (label ? '：' + label : ''));
    finish(clicked ? 'G Payボタンを押しました' : 'G Payボタンを押せませんでした');
  }

  function handleProceed() {
    var key = 'ccAutoProceed:' + window.location.pathname;
    var button = findProceedButton(document);
    if (button && !isBlocked(button) && readSessionNumber(key) === 0) {
      writeSession(key, 1);
      setBadge('🛒', 'カートを検出（購入手続きへ進みます）', 'wait');
      try {
        button.click();
      } catch (e) {
        /* noop */
      }
      report('購入手続きへ進みました');
      schedule(1200);
      return;
    }
    setBadge('🛒', 'カート画面（購入手続きを待っています）', 'wait');
    schedule(1500);
  }

  function tick() {
    timer = null;
    if (!state.auto) return;
    if (state.deadline && Date.now() > state.deadline) {
      setBadge('⏰', '自動モードの有効期限が切れました', 'stop');
      finish('有効期限切れ');
      return;
    }

    var result = classify(collectInfo());

    if (result.state === 'captcha') {
      setBadge('🟡', 'hCaptcha待機中（手動で解除してください）', 'captcha');
      report('hCaptcha待機中');
      schedule(1200);
      return;
    }
    if (result.state === 'complete') {
      setBadge('🎉', '購入完了を検出しました', 'done');
      report('購入完了');
      finish('購入完了');
      return;
    }
    if (result.state === 'auth') {
      setBadge('🔑', 'ログイン待ち（手動でログインしてください）', 'wait');
      report('ログイン待ち');
      schedule(1500);
      return;
    }
    if (result.state === 'oceanpayment') {
      handleOceanpayment();
      return;
    }
    if (result.state === 'checkout') {
      handleCheckout();
      return;
    }
    if (result.state === 'busy') {
      reloadLater(BACKOFF_MS, 'アクセス制限中…少し待って更新します', result.reason);
      return;
    }
    if (result.state === 'soldout') {
      setBadge('🔴', '在庫なし／販売終了の表示（自動更新を止めました）', 'stop');
      schedule(1500);
      return;
    }
    if (result.state === 'error') {
      reloadLater(state.settings.intervalMs, '公開待ち自動更新中', result.reason);
      return;
    }
    if (result.state === 'cart') {
      handleProceed();
      return;
    }
    setBadge('⚪', '様子を見ています（自動モードON）', 'wait');
    schedule(1500);
  }

  /* ------------------------------------------------------------ 起動 */

  function boot() {
    if (window.__ccAutoBooted) return;
    window.__ccAutoBooted = true;

    reloads = readSessionNumber('ccAutoReloads');

    fetchState();

    try {
      chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
        if (msg && msg.type === 'STATE_CHANGED') {
          fetchState();
          if (sendResponse) sendResponse({ ok: true });
        }
      });
    } catch (e) {
      /* noop */
    }

    /* ページ側の描き替えでバッジが消えたら付け直す */
    window.setInterval(function () {
      if (state.auto && badgeHost && !badgeHost.isConnected) {
        badgeHost = null;
        badgeRoot = null;
        ensureBadge();
        setBadge('⚪', '様子を見ています（自動モードON）', 'wait');
      }
    }, 3000);
  }

  var api = {
    classify: classify,
    findPayButton: findPayButton,
    findProceedButton: findProceedButton,
    findGpayOption: findGpayOption,
    findGpayButton: findGpayButton,
    isOceanHost: isOceanHost,
    hasCaptchaWidget: hasCaptchaWidget,
    isBlocked: isBlocked,
    detectMarker: detectMarker,
    defaults: DEFAULTS
  };

  root.CCAuto = api;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }

  if (typeof document !== 'undefined' && typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.id) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', boot);
    } else {
      boot();
    }
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);
