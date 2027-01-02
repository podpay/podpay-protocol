/* PODPAY Fullscreen QRIS-Style QR Scanner (Kamera Layar Penuh + Upload Galeri + Flash + Watermark) */
(function () {
  var startBtn = document.getElementById("qr-scan-start");
  var fileInput = document.getElementById("qr-file-input");
  var modalFileInput = document.getElementById("qris-modal-file-input");
  var statusEl = document.getElementById("qr-scan-status");
  var modalEl = document.getElementById("qris-fullscreen-modal");
  var modalHintEl = document.getElementById("qris-modal-hint");
  var closeBtn = document.getElementById("qris-close-btn");
  var flashBtn = document.getElementById("qris-flash-btn");
  var flashLabel = document.getElementById("qris-flash-label");
  var readerEl = document.getElementById("qr-reader-fullscreen");
  var fileHelperEl = document.getElementById("qr-file-helper");
  var codeInput = document.getElementById("claim_code");
  var pinInput = document.getElementById("confirmation_pin");

  if (!modalEl || !readerEl) return;

  var scanner = null;
  var running = false;
  var flashOn = false;

  function setStatus(msg, isErr) {
    if (!statusEl) return;
    statusEl.textContent = msg;
    statusEl.className = "text-xs " + (isErr ? "text-red-600 font-semibold" : "text-slate-500");
  }

  function setModalHint(msg, isErr) {
    if (!modalHintEl) return;
    modalHintEl.textContent = msg;
    modalHintEl.className =
      "mt-5 text-xs font-semibold px-3.5 py-1.5 rounded-full backdrop-blur " +
      (isErr ? "bg-red-500/80 text-white" : "bg-black/55 text-slate-100");
  }

  function renderFlashState() {
    if (!flashBtn || !flashLabel) return;
    if (flashOn) {
      flashBtn.classList.add("bg-amber-400", "text-slate-950", "border-amber-300");
      flashBtn.classList.remove("bg-white/15", "text-white", "border-white/20");
      flashLabel.textContent = "Flash: Nyala";
    } else {
      flashBtn.classList.remove("bg-amber-400", "text-slate-950", "border-amber-300");
      flashBtn.classList.add("bg-white/15", "text-white", "border-white/20");
      flashLabel.textContent = "Flash";
    }
  }

  function extractClaimCode(raw) {
    var s = (raw || "").trim();
    if (!s) return "";
    try {
      var u = new URL(s, window.location.origin);
      var m = u.pathname.match(/\/claim\/([^\/?#]+)/i);
      if (m) return decodeURIComponent(m[1]).trim();
    } catch (e) {}
    var m2 = s.match(/\/claim\/([^\/?#]+)/i);
    if (m2) return decodeURIComponent(m2[1]).trim();
    return s;
  }

  function getActiveVideoTrack() {
    var video = readerEl.querySelector("video");
    if (!video || !video.srcObject || !video.srcObject.getVideoTracks) return null;
    var tracks = video.srcObject.getVideoTracks();
    return tracks && tracks.length ? tracks[0] : null;
  }

  async function setTorch(enable) {
    var track = getActiveVideoTrack();
    if (!track) {
      setModalHint("Kamera belum siap untuk flash.", true);
      return false;
    }
    try {
      var caps = track.getCapabilities ? track.getCapabilities() : {};
      if (caps && "torch" in caps && !caps.torch) {
        setModalHint("Flash tidak didukung di kamera ini.", true);
        return false;
      }
      await track.applyConstraints({ advanced: [{ torch: Boolean(enable) }] });
      flashOn = Boolean(enable);
      renderFlashState();
      setModalHint(flashOn ? "Flash / senter dinyalakan" : "Posisikan QR di dalam kotak", false);
      return true;
    } catch (e) {
      setModalHint("Flash tidak tersedia di perangkat/browser ini.", true);
      return false;
    }
  }

  async function closeScanner() {
    if (flashOn) {
      try { await setTorch(false); } catch (e) {}
    }
    flashOn = false;
    renderFlashState();
    if (scanner && running) {
      try { await scanner.stop(); } catch (e) {}
      try { await scanner.clear(); } catch (e) {}
    }
    running = false;
    readerEl.innerHTML = "";
    modalEl.classList.add("hidden");
    modalEl.classList.remove("flex");
    document.body.style.overflow = "";
  }

  async function onScanSuccess(decodedText) {
    var raw = (decodedText || "").trim();
    // Cek apakah ini QR POD-Delivery V2.0 (/delivery-scan/pickup/{id}?pin=... atau /delivery-scan/confirm/{id}?pin=...)
    var deliveryPath = "";
    try {
      var du = new URL(raw, window.location.origin);
      if (/^\/delivery-scan\/(pickup|confirm)\/\d+/i.test(du.pathname)) {
        deliveryPath = du.pathname + du.search;
      }
    } catch (e) {}
    if (!deliveryPath) {
      var dm = raw.match(/(\/delivery-scan\/(?:pickup|confirm)\/\d+(?:\?[^\s]*)?)/i);
      if (dm) deliveryPath = dm[1];
    }
    if (deliveryPath) {
      if (navigator && typeof navigator.vibrate === "function") {
        try { navigator.vibrate(45); } catch (e) {}
      }
      setStatus("QR POD-Delivery terbaca! Memproses Handshake...", false);
      await closeScanner();
      window.location.href = deliveryPath;
      return;
    }

    var code = extractClaimCode(raw);
    if (!code) {
      setModalHint("QR terbaca, tapi kode klaim tidak ditemukan.", true);
      setStatus("QR terbaca, tapi kode klaim tidak ditemukan.", true);
      return;
    }
    if (navigator && typeof navigator.vibrate === "function") {
      try { navigator.vibrate(45); } catch (e) {}
    }
    if (codeInput) codeInput.value = code;
    setStatus("QR terbaca: " + code + ". Membuka halaman input PIN...", false);
    await closeScanner();
    // Langsung buka halaman khusus input PIN (/claim/{code}) agar kode klaim aman di URL
    // dan bila salah PIN user tetap di halaman PIN tanpa perlu scan ulang.
    window.location.href = "/claim/" + encodeURIComponent(code);
  }

  async function openFullscreenCamera() {
    if (!window.Html5Qrcode) {
      setStatus("Library pemindai QR belum termuat. Cek koneksi internet.", true);
      return;
    }
    modalEl.classList.remove("hidden");
    modalEl.classList.add("flex");
    document.body.style.overflow = "hidden";
    flashOn = false;
    renderFlashState();
    setModalHint("Membuka kamera belakang...", false);

    try {
      readerEl.innerHTML = "";
      scanner = new Html5Qrcode("qr-reader-fullscreen");
      await scanner.start(
        { facingMode: "environment" },
        {
          fps: 12,
          disableFlip: false,
          qrbox: function (vw, vh) {
            var edge = Math.min(vw, vh, 280);
            var size = Math.max(200, Math.floor(edge * 0.78));
            return { width: size, height: size };
          }
        },
        onScanSuccess,
        function () {}
      );
      running = true;
      setModalHint("Posisikan QR PODPAY di dalam kotak", false);
      setStatus("Kamera layar penuh aktif.", false);
    } catch (e) {
      await closeScanner();
      setStatus(
        "Gagal membuka kamera: " + (e && e.message ? e.message : e) + ". Izinkan akses kamera atau pakai Upload Galeri.",
        true
      );
    }
  }

  async function handleFileUpload(file, inputEl) {
    if (!file) return;
    if (!window.Html5Qrcode) {
      setStatus("Library pemindai QR belum termuat.", true);
      return;
    }
    try {
      await closeScanner();
      setStatus("Membaca QR dari gambar...", false);
      if (fileHelperEl) fileHelperEl.innerHTML = "";
      var tmp = new Html5Qrcode("qr-file-helper");
      var text = await tmp.scanFile(file, true);
      try { await tmp.clear(); } catch (e) {}
      await onScanSuccess(text);
    } catch (e) {
      setStatus("Gagal membaca QR dari gambar. Pastikan foto QR jelas dan tidak terpotong.", true);
    } finally {
      if (inputEl) inputEl.value = "";
    }
  }

  if (startBtn) startBtn.addEventListener("click", openFullscreenCamera);
  if (closeBtn) closeBtn.addEventListener("click", function () {
    closeScanner();
    setStatus("Kamera ditutup.", false);
  });
  if (flashBtn) flashBtn.addEventListener("click", function () {
    setTorch(!flashOn);
  });
  if (fileInput) fileInput.addEventListener("change", function (e) {
    handleFileUpload(e.target.files && e.target.files[0], fileInput);
  });
  if (modalFileInput) modalFileInput.addEventListener("change", function (e) {
    handleFileUpload(e.target.files && e.target.files[0], modalFileInput);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && !modalEl.classList.contains("hidden")) {
      closeScanner();
    }
  });
  window.addEventListener("beforeunload", function () {
    if (scanner && running) {
      try { scanner.stop(); } catch (e) {}
    }
  });
})();
