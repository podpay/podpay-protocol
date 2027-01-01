/* PODPAY Sonic Logo & Floating Top Notification Popup (Heads-Up ala HP/Android/iOS).
 *
 * - Suara ciri khas: "PODPAY Coin-Bell" (B5 -> E6 + shimmer kristal, 0.75 detik, tanpa TTS).
 * - Visual: Popup notifikasi melayang di bagian atas layar (tidak mengganggu isi dashboard),
 *   otomatis muncul turun & hilang sendiri + memicu Notifikasi OS/Browser bila diizinkan.
 */
(function (global) {
  var STORAGE_KEY = "podpay_sound_enabled";
  var audioCtx = null;

  function isEnabled() {
    try {
      return localStorage.getItem(STORAGE_KEY) !== "0";
    } catch (e) {
      return true;
    }
  }

  function setEnabled(val) {
    try {
      localStorage.setItem(STORAGE_KEY, val ? "1" : "0");
    } catch (e) {}
    if (val) {
      unlock();
      requestNotificationPermission();
    }
  }

  function unlock() {
    try {
      var AC = global.AudioContext || global.webkitAudioContext;
      if (!AC) return null;
      if (!audioCtx) audioCtx = new AC();
      if (audioCtx.state === "suspended") audioCtx.resume();
      return audioCtx;
    } catch (e) {
      return null;
    }
  }

  function requestNotificationPermission() {
    try {
      if ("Notification" in global && Notification.permission === "default") {
        Notification.requestPermission();
      }
    } catch (e) {}
  }

  function scheduleTone(ctx, freq, startOffset, duration, peakGain, waveType) {
    var now = ctx.currentTime + startOffset;
    var osc = ctx.createOscillator();
    var gain = ctx.createGain();
    osc.type = waveType || "sine";
    osc.frequency.setValueAtTime(freq, now);
    gain.gain.setValueAtTime(0.0001, now);
    gain.gain.exponentialRampToValueAtTime(peakGain, now + 0.008);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + duration);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + duration + 0.03);
  }

  function playCoinBell(force) {
    if (!force && !isEnabled()) return false;
    var ctx = unlock();
    if (!ctx) return false;
    try {
      // Nada 1 (0.00s): "Bling!" — koin B5 (987.77 Hz) + harmonik kristal B6
      scheduleTone(ctx, 987.77, 0.00, 0.16, 0.24, "sine");
      scheduleTone(ctx, 1975.53, 0.00, 0.11, 0.07, "triangle");

      // Nada 2 (0.095s): "Diiing~" — resonansi koin masuk E6 (1318.51 Hz) + shimmer E7 & B6
      scheduleTone(ctx, 1318.51, 0.095, 0.65, 0.28, "sine");
      scheduleTone(ctx, 2637.02, 0.095, 0.42, 0.055, "sine");
      scheduleTone(ctx, 1975.53, 0.105, 0.30, 0.035, "triangle");

      if (navigator && typeof navigator.vibrate === "function") {
        navigator.vibrate([35, 35, 75]);
      }
      return true;
    } catch (e) {
      return false;
    }
  }

  function sendOsNotification(title, body) {
    if (!isEnabled()) return;
    try {
      if ("Notification" in global && Notification.permission === "granted") {
        new Notification(title, {
          body: body,
          icon: "/static/favicon-192x192.png",
          badge: "/static/favicon-32x32.png"
        });
      }
    } catch (e) {}
  }

  function ensurePopupStyles() {
    if (document.getElementById("podpay-popup-style")) return;
    var style = document.createElement("style");
    style.id = "podpay-popup-style";
    style.textContent =
      "@keyframes podpaySlideDown{0%{opacity:0;transform:translate(-50%,-28px) scale(0.96);}100%{opacity:1;transform:translate(-50%,0) scale(1);}}" +
      "@keyframes podpaySlideUp{0%{opacity:1;transform:translate(-50%,0) scale(1);}100%{opacity:0;transform:translate(-50%,-28px) scale(0.96);}}" +
      ".podpay-heads-up{position:fixed;top:14px;left:50%;transform:translateX(-50%);z-index:99999;width:min(92vw,420px);" +
      "background:rgba(15,23,42,0.96);color:#f8fafc;border:1px solid rgba(52,211,153,0.45);border-radius:18px;" +
      "box-shadow:0 18px 40px -10px rgba(0,0,0,0.45);padding:12px 14px;display:flex;align-items:center;gap:12px;" +
      "backdrop-filter:blur(10px);animation:podpaySlideDown 260ms cubic-bezier(0.22,1,0.36,1) forwards;}" +
      ".podpay-heads-up.closing{animation:podpaySlideUp 220ms ease-in forwards;}";
    document.head.appendChild(style);
  }

  function showPopup(title, body, opts) {
    opts = opts || {};
    ensurePopupStyles();
    var existing = document.getElementById("podpay-heads-up-popup");
    if (existing && existing.parentNode) existing.parentNode.removeChild(existing);

    var isErr = opts.variant === "error";
    var el = document.createElement("div");
    el.id = "podpay-heads-up-popup";
    el.className = "podpay-heads-up";
    if (isErr) {
      el.style.borderColor = "rgba(248,113,113,0.75)";
      el.style.background = "rgba(69,10,10,0.96)";
    }
    el.setAttribute("role", isErr ? "alert" : "status");
    el.setAttribute("aria-live", "assertive");

    var icon = document.createElement("img");
    icon.src = "/static/favicon-192x192.png";
    icon.alt = "PODPAY";
    icon.style.cssText = "width:38px;height:38px;object-fit:contain;flex-shrink:0;";

    var txtWrap = document.createElement("div");
    txtWrap.style.cssText = "min-width:0;flex:1;";

    var headRow = document.createElement("div");
    headRow.style.cssText = "display:flex;align-items:center;gap:6px;";
    var appTag = document.createElement("span");
    appTag.textContent = isErr ? "PODPAY · PERHATIAN" : "PODPAY";
    appTag.style.cssText = "font-size:10px;font-weight:800;letter-spacing:0.08em;color:" + (isErr ? "#fca5a5" : "#34d399") + ";text-transform:uppercase;";
    var nowTag = document.createElement("span");
    nowTag.textContent = "· baru saja";
    nowTag.style.cssText = "font-size:10px;color:#94a3b8;";
    headRow.appendChild(appTag);
    headRow.appendChild(nowTag);

    var titleEl = document.createElement("p");
    titleEl.textContent = title;
    titleEl.style.cssText = "margin:2px 0 0;font-size:13px;font-weight:800;color:#ffffff;line-height:1.25;";

    var bodyEl = document.createElement("p");
    bodyEl.textContent = body;
    bodyEl.style.cssText = "margin:2px 0 0;font-size:12px;color:#cbd5e1;line-height:1.3;";

    txtWrap.appendChild(headRow);
    txtWrap.appendChild(titleEl);
    txtWrap.appendChild(bodyEl);

    el.appendChild(icon);
    el.appendChild(txtWrap);

    if (opts.badge) {
      var badgeEl = document.createElement("span");
      badgeEl.textContent = opts.badge;
      badgeEl.style.cssText = "flex-shrink:0;background:rgba(16,185,129,0.2);color:#6ee7b7;border:1px solid rgba(52,211,153,0.4);border-radius:999px;padding:4px 9px;font-size:12px;font-weight:800;";
      el.appendChild(badgeEl);
    }

    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "Tutup notifikasi");
    closeBtn.textContent = "×";
    closeBtn.style.cssText = "flex-shrink:0;background:transparent;border:none;color:#94a3b8;font-size:18px;line-height:1;padding:2px 4px;cursor:pointer;";
    function dismiss() {
      if (!el.parentNode) return;
      el.classList.add("closing");
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 220);
    }
    closeBtn.addEventListener("click", dismiss);
    el.appendChild(closeBtn);

    document.body.appendChild(el);
    var duration = typeof opts.duration === "number" ? opts.duration : 5500;
    if (duration > 0) {
      setTimeout(dismiss, duration);
    }
    return el;
  }

  function notifySuccess(title, body, opts) {
    playCoinBell(false);
    showPopup(title, body, opts);
    sendOsNotification(title, body);
  }

  document.addEventListener("pointerdown", function () {
    if (isEnabled()) unlock();
  }, { once: true });

  global.PODPAYSound = {
    isEnabled: isEnabled,
    setEnabled: setEnabled,
    unlock: unlock,
    requestNotificationPermission: requestNotificationPermission,
    playCoinBell: playCoinBell,
    sendNotification: sendOsNotification,
    showPopup: showPopup,
    notifySuccess: notifySuccess
  };
})(window);
