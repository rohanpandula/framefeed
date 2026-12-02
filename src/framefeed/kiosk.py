"""Render the browser kiosk viewer for an already published frame."""

import hashlib
from html import escape

_STYLE = (
    "html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}\n"
    "    img{position:absolute;top:0;right:0;bottom:0;left:0;margin:auto;\n"
    "        width:auto;height:auto;max-width:100%;max-height:100%}"
)

_SCRIPT_TEMPLATE = r"""  <script>
  (function () {
    "use strict";
    var current = document.getElementById("frame");
    var kioskVersion = "__KIOSK_VERSION__";
    var reloadCooldownMs = 300000;

    var key = window.location.pathname.split("/")[1] || "";
    var ua = window.navigator.userAgent;
    var tracked = /^[A-Za-z0-9_-]{48,128}$/.test(key) && /Android/i.test(ua) && /\bwv\b/i.test(ua);
    var lastReport = "";
    var lastSent = 0;

    function maybeReload(targetVersion) {
      if (typeof targetVersion !== "string" || !/^[a-f0-9]{8,32}$/.test(targetVersion) ||
          targetVersion === kioskVersion) {
        return false;
      }
      var now = Date.now();
      try {
        var priorVersion = window.sessionStorage.getItem("ff_reload_version") || "";
        var priorAt = Number(window.sessionStorage.getItem("ff_reload_at") || "0");
        if (priorVersion === targetVersion && now - priorAt < reloadCooldownMs) {
          return false;
        }
        window.sessionStorage.setItem("ff_reload_version", targetVersion);
        window.sessionStorage.setItem("ff_reload_at", String(now));
      } catch (error) {
        if (window.location.search === "?v=" + targetVersion) return false;
      }
      window.location.replace(
        window.location.pathname + "?v=" + encodeURIComponent(targetVersion)
      );
      return true;
    }

    function reportLoaded() {
      if (!tracked || document.visibilityState === "hidden") return;
      var painted = current;
      window.requestAnimationFrame(function () {
        window.requestAnimationFrame(function () {
          var match = /^frames\/frame-([a-f0-9]{16})\.jpg$/.exec(painted.getAttribute("src") || "");
          if (current !== painted || document.visibilityState === "hidden" || !match ||
              !painted.complete || painted.naturalWidth !== Number(painted.getAttribute("width")) ||
              painted.naturalHeight !== Number(painted.getAttribute("height"))) return;
          if (lastReport === match[1] && Date.now() - lastSent < 24000) return;
          lastReport = match[1];
          lastSent = Date.now();
          var request = new XMLHttpRequest();
          request.open("POST", "/admin/api/display-checkin", true);
          request.timeout = 8000;
          request.setRequestHeader("Content-Type", "application/json");
          request.setRequestHeader("X-Frame-Key", key);
          request.send(JSON.stringify({revision: match[1]}));
        });
      });
    }

    current.addEventListener("load", reportLoaded);
    document.addEventListener("visibilitychange", reportLoaded);
    reportLoaded();

    function schedule() {
      reportLoaded();
      window.setTimeout(poll, 30000);
    }

    function validDimension(value) {
      return typeof value === "number" && value >= 100 && value <= 10000 &&
        value === Math.floor(value);
    }

    function preload(frame) {
      var next = new Image();
      next.id = "frame";
      next.alt = "";
      next.width = frame.width;
      next.height = frame.height;
      var timeout = window.setTimeout(function () {
        finish();
        next.removeAttribute("src");
      }, 10000);

      function finish() {
        window.clearTimeout(timeout);
        next.onload = next.onerror = null;
        schedule();
      }

      next.onload = function () {
        // Move the loaded element into the page to avoid a second JPEG request.
        if (next.naturalWidth === frame.width && next.naturalHeight === frame.height) {
          current.parentNode.replaceChild(next, current);
          current = next;
        }
        finish();
      };
      next.onerror = finish;
      next.src = frame.image;
    }

    function poll() {
      // Bound the initial HTML image request as well as subsequent preloads.
      if (!current.complete) current.removeAttribute("src");
      var request = new XMLHttpRequest();
      request.open("GET", "current.json", true);
      request.timeout = 8000;
      request.onerror = request.ontimeout = request.onabort = schedule;
      request.onload = function () {
        var frame;
        try {
          if (request.status === 200) frame = JSON.parse(request.responseText);
        } catch (error) {
          schedule();
          return;
        }
        if (frame && maybeReload(frame.kiosk_version)) return;
        if (!frame || typeof frame.revision !== "string" || frame.revision.length !== 16 ||
            !/^[a-f0-9]+$/.test(frame.revision) ||
            frame.image !== "frames/frame-" + frame.revision + ".jpg" ||
            !validDimension(frame.width) || !validDimension(frame.height) ||
            (current.naturalWidth > 0 && current.getAttribute("src") === frame.image)) {
          schedule();
          return;
        }
        preload(frame);
      };
      request.send();
    }

    schedule();
  }());
  </script>
</body>
</html>
"""

KIOSK_VERSION = hashlib.sha256(f"{_STYLE}\n{_SCRIPT_TEMPLATE}".encode()).hexdigest()[:12]


def kiosk_html(filename: str, width: int, height: int, *, version: str = KIOSK_VERSION) -> str:
    script = _SCRIPT_TEMPLATE.replace("__KIOSK_VERSION__", escape(version, quote=True))
    return (
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="robots" content="noindex,nofollow,noarchive,nosnippet,noimageindex">
  <meta name="referrer" content="no-referrer">
  <meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate, max-age=0">
  <title>FrameFeed</title>
  <link rel="icon" href="data:,">
  <style>
    {_STYLE}
  </style>
</head>
<body>
  <img id="frame" src="frames/{escape(filename, quote=True)}"
       width="{width}" height="{height}" alt="">
"""
        + script
    )
