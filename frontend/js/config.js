/* ==========================================================================
   frontend/js/config.js — TaskMeet runtime configuration
   --------------------------------------------------------------------------
   Resolves the backend origin for the API and the /live WebSocket.

   On Vercel this file is REGENERATED at build time by scripts/vercel-build.sh
   from the TM_API_BASE environment variable. The value committed here is the
   local-development fallback (empty string = same origin as the page), so
   running `python run_local.py` keeps working with no changes.

   Resolution order (first match wins):
     1. ?api=https://host   query parameter  (one-off testing)
     2. localStorage tm_api_base             (sticky local override)
     3. TM_API_BASE below                    (injected at build time)
     4. ""                                   (same origin)
   ========================================================================== */
(function () {
  "use strict";

  // Replaced during the Vercel build. Leave empty for same-origin serving.
  var TM_API_BASE = "";

  function readOverride() {
    try {
      var q = new URLSearchParams(window.location.search).get("api");
      if (q) {
        localStorage.setItem("tm_api_base", q);
        return q;
      }
    } catch (_) {}
    try {
      var saved = localStorage.getItem("tm_api_base");
      if (saved) return saved;
    } catch (_) {}
    return null;
  }

  // Strip any trailing slash so `${base}${path}` never yields a double slash.
  function normalise(value) {
    if (!value) return "";
    return String(value).trim().replace(/\/+$/, "");
  }

  var base = normalise(readOverride() || TM_API_BASE);

  // Derive the WebSocket origin from the API origin: http->ws, https->wss.
  var wsBase;
  if (base) {
    wsBase = base.replace(/^https:/i, "wss:").replace(/^http:/i, "ws:");
  } else {
    wsBase = (window.location.protocol === "https:" ? "wss://" : "ws://") + window.location.host;
  }

  window.TM_API_BASE = base;   // "" means same origin
  window.TM_WS_BASE  = wsBase; // always absolute, e.g. wss://api.example.com

  // Build an absolute API URL for a root-relative path such as "/auth/login".
  window.tmApiUrl = function (path) {
    return window.TM_API_BASE + (path || "");
  };
})();
