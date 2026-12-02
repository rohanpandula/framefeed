(function () {
  "use strict";

  // 1. Hero interactive wall frame
  var modes = ["then-now", "diptych", "solo", "spotlight"];
  var telemetryByMode = {
    "then-now": "CLIP similarity 0.91 · framing Δ 0.06 · ~1× per hour · 48-pair memory",
    "diptych": "CLIP visual + palette match · balanced 6-of-12 cap · Cormorant Garamond captions",
    "solo": "cover-face-safe · YuNet ≥ 0.60 · white-border trim · 1920 × 1080 native",
    "spotlight": "Bounded 12-photo upload spotlight queue · solo 5m hold per new arrival"
  };

  var currentModeIndex = 0;
  var autoCycle = true;
  var cycleMs = 6500;
  var progressStart = performance.now();
  var rafId = null;
  var dropQueue = 1;
  var dropCurrent = 1;

  var slides = document.querySelectorAll(".slide");
  var pills = document.querySelectorAll(".mode-pill");
  var telemetryEl = document.getElementById("telemetry-text");
  var progressEl = document.getElementById("slide-progress-bar");
  var btnFaceBoxes = document.getElementById("btn-face-boxes");
  var faceOverlay = document.getElementById("face-overlay");
  var btnSimDrop = document.getElementById("btn-sim-drop");
  var spotlightLabel = document.getElementById("spotlight-label");
  var btnAutoplay = document.getElementById("btn-autoplay");

  function setMode(mode) {
    currentModeIndex = modes.indexOf(mode);
    if (currentModeIndex < 0) currentModeIndex = 0;
    slides.forEach(function (el) {
      el.classList.toggle("active", el.getAttribute("data-slide") === mode);
    });
    pills.forEach(function (pill) {
      var active = pill.getAttribute("data-mode") === mode;
      pill.classList.toggle("active", active);
      pill.setAttribute("aria-selected", active ? "true" : "false");
    });
    telemetryEl.textContent = telemetryByMode[mode];
    btnFaceBoxes.hidden = mode !== "solo";
    btnSimDrop.hidden = mode !== "spotlight";
    progressStart = performance.now();
  }

  function tickProgress(now) {
    if (autoCycle) {
      var elapsed = now - progressStart;
      var pct = Math.min(100, (elapsed / cycleMs) * 100);
      progressEl.style.width = pct + "%";
      if (elapsed >= cycleMs) {
        setMode(modes[(currentModeIndex + 1) % modes.length]);
      }
    } else {
      progressEl.style.width = "0%";
    }
    rafId = window.requestAnimationFrame(tickProgress);
  }

  pills.forEach(function (pill) {
    pill.addEventListener("click", function () {
      setMode(pill.getAttribute("data-mode"));
    });
  });

  btnAutoplay.addEventListener("click", function () {
    autoCycle = !autoCycle;
    btnAutoplay.textContent = "Auto-cycle: " + (autoCycle ? "On" : "Off");
    btnAutoplay.setAttribute("aria-pressed", autoCycle ? "true" : "false");
    progressStart = performance.now();
  });

  btnFaceBoxes.addEventListener("click", function () {
    faceOverlay.hidden = !faceOverlay.hidden;
    btnFaceBoxes.textContent = faceOverlay.hidden ? "Show YuNet boxes" : "Hide YuNet boxes";
  });

  btnSimDrop.addEventListener("click", function () {
    dropQueue = 4;
    dropCurrent = 1;
    spotlightLabel.textContent = "Upload spotlight · photo 1 of 4 · solo 5m hold · 3 queued";
    window.setTimeout(function () {
      if (dropQueue === 4) {
        dropCurrent = 2;
        spotlightLabel.textContent = "Upload spotlight · photo 2 of 4 · solo 5m hold · 2 queued";
      }
    }, 1800);
  });

  setMode("then-now");
  rafId = window.requestAnimationFrame(tickProgress);

  // 2. Rolling 6-of-12 Layout Balance Simulator (mirrors layout_balance.py)
  var initialSlots = [
    "solo", "diptych", "diptych", "solo", "diptych", "solo",
    "diptych", "solo", "diptych", "solo", "diptych", "solo"
  ];
  var slots = initialSlots.slice();
  var slotStrip = document.getElementById("slot-strip");
  var balanceRatio = document.getElementById("balance-ratio");
  var balanceLog = document.getElementById("balance-log");

  function renderSlots() {
    slotStrip.innerHTML = "";
    var regular = slots.filter(function (s) { return s !== "upload"; }).slice(-12);
    var pairs = regular.filter(function (s) { return s === "diptych"; }).length;
    balanceRatio.textContent = pairs + " / " + regular.length + " diptychs";

    slots.slice(-12).forEach(function (kind, i) {
      var el = document.createElement("div");
      el.className = "slot-pill " + kind;
      el.title = kind === "diptych" ? "Paired diptych" : kind === "upload" ? "Solo new upload" : "Solo rotation";
      var icons = kind === "diptych" ? "<i></i><i></i>" : "<i></i>";
      var label = kind === "diptych" ? "2-UP" : kind === "upload" ? "NEW" : "SOLO";
      el.innerHTML = '<span class="slot-icon">' + icons + '</span><span>' + label + "</span>";
      slotStrip.appendChild(el);
    });
  }

  function pairingAllowed() {
    var regular = slots.filter(function (s) { return s !== "upload"; }).slice(-11);
    var pairs = regular.filter(function (s) { return s === "diptych"; }).length;
    return 2 * (pairs + 1) <= regular.length + 1;
  }

  document.getElementById("sim-add-portrait").addEventListener("click", function () {
    if (pairingAllowed()) {
      slots.push("diptych");
      balanceLog.textContent = "Portrait pick paired into a theme-matched diptych (within 6-of-12 cap).";
    } else {
      slots.push("solo");
      balanceLog.textContent = "Cap reached (6 of last 12 are diptychs) — rendered solo so single photos breathe.";
    }
    slots = slots.slice(-12);
    renderSlots();
  });

  document.getElementById("sim-add-landscape").addEventListener("click", function () {
    slots.push("solo");
    slots = slots.slice(-12);
    balanceLog.textContent = "Landscape pick rendered full-bleed solo (cover-face-safe).";
    renderSlots();
  });

  document.getElementById("sim-add-upload").addEventListener("click", function () {
    slots.push("upload");
    slots = slots.slice(-12);
    balanceLog.textContent = "New upload shown solo for 5m without counting against the regular diptych window.";
    renderSlots();
  });

  document.getElementById("sim-reset-balance").addEventListener("click", function () {
    slots = initialSlots.slice();
    balanceLog.textContent = "Reset to a balanced 12-slot window (6 diptychs / 6 solo).";
    renderSlots();
  });

  renderSlots();

  // 3. EXIF Recency Weighting Chart
  var boostInput = document.getElementById("input-boost");
  var decayInput = document.getElementById("input-decay");
  var valBoost = document.getElementById("val-boost");
  var valDecay = document.getElementById("val-decay");
  var recencyRatio = document.getElementById("recency-ratio");
  var curveLine = document.getElementById("curve-line");
  var curveArea = document.getElementById("curve-area");
  var curveMarkers = document.getElementById("curve-markers");
  var chartGrid = document.querySelector(".chart-grid");

  function drawRecencyChart() {
    var boost = Number(boostInput.value);
    var decay = Number(decayInput.value);
    valBoost.textContent = boost.toFixed(1);
    valDecay.textContent = decay + "d";

    var maxAge = 180;
    var maxWeight = Math.max(8, 1 + boost + 0.5);
    var padL = 34, padR = 14, padT = 14, padB = 26;
    var w = 420 - padL - padR;
    var h = 175 - padT - padB;

    function xFor(day) { return padL + (day / maxAge) * w; }
    function yFor(weight) { return padT + h - ((weight - 0.5) / (maxWeight - 0.5)) * h; }

    var todayW = 1 + boost;
    var oldW = 1 + boost * Math.exp(-maxAge / decay);
    recencyRatio.textContent = (todayW / oldW).toFixed(1) + "× newest vs 6mo";

    // Grid lines
    chartGrid.innerHTML = "";
    [0, 30, 60, 120, 180].forEach(function (d) {
      var x = xFor(d);
      chartGrid.innerHTML += '<line x1="' + x + '" y1="' + padT + '" x2="' + x + '" y2="' + (padT + h) + '" stroke="rgba(25,22,19,0.08)" />';
      chartGrid.innerHTML += '<text x="' + x + '" y="' + (175 - 8) + '" text-anchor="middle" font-family="JetBrains Mono,monospace" font-size="9" fill="#8a7f73">' + (d === 0 ? "Today" : d + "d") + "</text>";
    });
    [1, Math.round(maxWeight / 2), Math.round(maxWeight)].forEach(function (wt) {
      var y = yFor(wt);
      chartGrid.innerHTML += '<line x1="' + padL + '" y1="' + y + '" x2="' + (padL + w) + '" y2="' + y + '" stroke="rgba(25,22,19,0.08)" />';
      chartGrid.innerHTML += '<text x="' + (padL - 6) + '" y="' + (y + 3) + '" text-anchor="end" font-family="JetBrains Mono,monospace" font-size="9" fill="#8a7f73">' + wt + "×</text>";
    });

    var pts = [];
    for (var day = 0; day <= maxAge; day += 3) {
      var weight = 1 + boost * Math.exp(-day / decay);
      pts.push([xFor(day), yFor(weight)]);
    }
    var lineD = pts.map(function (p, i) { return (i === 0 ? "M" : "L") + p[0].toFixed(1) + "," + p[1].toFixed(1); }).join(" ");
    var areaD = lineD + " L" + xFor(maxAge).toFixed(1) + "," + (padT + h).toFixed(1) + " L" + xFor(0).toFixed(1) + "," + (padT + h).toFixed(1) + " Z";
    curveLine.setAttribute("d", lineD);
    curveArea.setAttribute("d", areaD);

    curveMarkers.innerHTML = "";
    [0, 14, 90].forEach(function (d) {
      var wt = 1 + boost * Math.exp(-d / decay);
      var cx = xFor(d), cy = yFor(wt);
      curveMarkers.innerHTML += '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="4" fill="#b85d28" stroke="#fbf8f2" stroke-width="2" />';
    });
  }

  boostInput.addEventListener("input", drawRecencyChart);
  decayInput.addEventListener("input", drawRecencyChart);
  drawRecencyChart();

  // 4. Interactive Darkroom Crop Editor (exact crop_box() math from frameops.py)
  var cropSources = {
    solo: { src: "assets/solo-landscape.jpg", paired: false },
    left: { src: "assets/then-early.jpg", paired: true },
    right: { src: "assets/then-recent.jpg", paired: true }
  };
  var cropCanvas = document.getElementById("demo-crop-canvas");
  var cropSelect = document.getElementById("demo-crop-photo");
  var cropZoom = document.getElementById("demo-crop-zoom");
  var cropX = document.getElementById("demo-crop-x");
  var cropY = document.getElementById("demo-crop-y");
  var cropZoomOut = document.getElementById("demo-zoom-val");
  var cropXOut = document.getElementById("demo-x-val");
  var cropYOut = document.getElementById("demo-y-val");
  var cropJsonOut = document.getElementById("crop-json-out");
  var cropStatus = document.getElementById("demo-crop-status");
  var cropImg = null;
  var cropPaired = false;

  function drawCropCanvas() {
    if (!cropImg || !cropImg.naturalWidth) return;
    var zoom = Number(cropZoom.value);
    var x = Number(cropX.value);
    var y = Number(cropY.value);
    cropZoomOut.textContent = zoom.toFixed(2) + "×";
    cropXOut.textContent = x.toFixed(2);
    cropYOut.textContent = y.toFixed(2);
    cropJsonOut.textContent = JSON.stringify({ x: Number(x.toFixed(2)), y: Number(y.toFixed(2)), zoom: Number(zoom.toFixed(2)) });

    var width = cropImg.naturalWidth;
    var height = cropImg.naturalHeight;
    var aspect = cropPaired ? width / height : 16 / 9;
    var cropW = Math.min(width, height * aspect) / zoom;
    var cropH = cropW / aspect;
    var left = Math.min(Math.max(x * width - cropW / 2, 0), width - cropW);
    var top = Math.min(Math.max(y * height - cropH / 2, 0), height - cropH);

    cropCanvas.width = Math.max(1, Math.min(640, Math.round(360 * aspect)));
    cropCanvas.height = Math.max(1, Math.round(cropCanvas.width / aspect));
    var ctx = cropCanvas.getContext("2d");
    ctx.clearRect(0, 0, cropCanvas.width, cropCanvas.height);
    ctx.drawImage(cropImg, left, top, cropW, cropH, 0, 0, cropCanvas.width, cropCanvas.height);
  }

  function loadCropTarget(key) {
    var spec = cropSources[key];
    cropPaired = spec.paired;
    var img = new Image();
    img.onload = function () {
      cropImg = img;
      drawCropCanvas();
    };
    img.src = spec.src;
  }

  cropSelect.addEventListener("change", function () {
    cropZoom.value = "1";
    cropX.value = "0.5";
    cropY.value = "0.5";
    loadCropTarget(cropSelect.value);
    cropStatus.innerHTML = "Loaded target — adjust zoom and framing, then save.";
  });

  [cropZoom, cropX, cropY].forEach(function (input) {
    input.addEventListener("input", drawCropCanvas);
  });

  document.getElementById("demo-crop-save").addEventListener("click", function () {
    cropStatus.innerHTML = "Saved locally — FrameFeed re-renders the current slide on the next scan.";
  });

  document.getElementById("demo-crop-reset").addEventListener("click", function () {
    cropZoom.value = "1";
    cropX.value = "0.5";
    cropY.value = "0.5";
    drawCropCanvas();
    cropStatus.innerHTML = "Automatic face-safe cropping restored.";
  });

  loadCropTarget("solo");

  // 5. Deploy snippet tabs & copy
  var snippets = {
    quickstart: "git clone https://github.com/rohanpandula/framefeed.git\ncd framefeed\n./scripts/init.sh\ndocker compose up -d --build",
    lcd: "# Android Color Screen (1080p wall frame or tablet via /<secret>/kiosk.html)\nFRAME_WIDTH=1920\nFRAME_HEIGHT=1080\nROTATION_SECONDS=300\nNEW_PHOTO_HOLD_SECONDS=300\nSCAN_INTERVAL_SECONDS=60\nFACE_MIN_SCORE=0.60\nFRAME_DIPTYCH_ENABLED=1\nFRAME_TRIM_WHITE_MATTE=1\n# Optional: private YYYY-MM-DD birth date for age captions & then-and-now\nFRAME_DIPTYCH_BIRTH_DATE=",
    eink: "# Color E-Ink Display (1600x1200 low-power frame via /<secret>/)\nFRAME_WIDTH=1600\nFRAME_HEIGHT=1200\nFRAME_ROTATION=0\nROTATION_SECONDS=3600\nNEW_PHOTO_HOLD_SECONDS=3900\nSCAN_INTERVAL_SECONDS=300\nFACE_MIN_SCORE=0.60",
    clip: "mkdir -p models/clip-visual\nmodel_url=https://huggingface.co/immich-app/ViT-B-32__openai/resolve/a857c8de2c07bbcfa6646adfcf31b798845afa1e/visual\ncurl -fL \"$model_url/model.onnx\" -o models/clip-visual/model.onnx\ncurl -fL \"$model_url/preprocess_cfg.json\" -o models/clip-visual/preprocess_cfg.json\ndocker compose -f compose.yaml -f compose.themes.yaml up -d --build"
  };

  var deployCode = document.getElementById("deploy-code");
  var deployTabs = document.querySelectorAll(".deploy-tab");
  var copyBtn = document.getElementById("btn-copy-code");

  deployTabs.forEach(function (tab) {
    tab.addEventListener("click", function () {
      var key = tab.getAttribute("data-tab");
      deployTabs.forEach(function (t) {
        var active = t === tab;
        t.classList.toggle("active", active);
        t.setAttribute("aria-selected", active ? "true" : "false");
      });
      deployCode.textContent = snippets[key];
      copyBtn.textContent = "Copy";
    });
  });

  copyBtn.addEventListener("click", function () {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(deployCode.textContent).then(function () {
        copyBtn.textContent = "Copied";
        window.setTimeout(function () { copyBtn.textContent = "Copy"; }, 1600);
      });
    }
  });
})();
