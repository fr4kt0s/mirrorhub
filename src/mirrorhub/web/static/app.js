// Client behavior without inline scripts.
(function () {
  "use strict";

  var MAX_LOG_CHARS = 256 * 1024;
  var activeSource = null;
  var activeLog = null;
  var pendingText = "";
  var flushTimer = null;

  function flushLog() {
    if (activeLog && pendingText) {
      var combined = activeLog.textContent + pendingText;
      activeLog.textContent = combined.slice(-MAX_LOG_CHARS);
      activeLog.scrollTop = activeLog.scrollHeight;
    }
    pendingText = "";
    flushTimer = null;
  }

  function stopStream() {
    if (flushTimer !== null) {
      window.clearTimeout(flushTimer);
      flushTimer = null;
    }
    flushLog();
    if (activeSource) {
      activeSource.close();
    }
    activeSource = null;
    activeLog = null;
  }

  function setText(id, value) {
    var element = document.getElementById(id);
    if (element) {
      element.textContent = value;
    }
  }

  function startStream() {
    var element = document.getElementById("job-log");
    if (element === activeLog) {
      return;
    }

    stopStream();

    if (!element || !element.dataset.sse) {
      return;
    }

    activeLog = element;
    var source = new EventSource(element.dataset.sse);
    activeSource = source;

    source.addEventListener("log", function (event) {
      if (source !== activeSource) {
        return;
      }

      var message = JSON.parse(event.data);
      pendingText = (
        pendingText + String(message.text || "")
      ).slice(-MAX_LOG_CHARS);

      if (flushTimer === null) {
        flushTimer = window.setTimeout(flushLog, 100);
      }
    });

    source.addEventListener("logout", function () {
      if (source !== activeSource) {
        return;
      }
      stopStream();
      window.location.reload();
    });

    source.addEventListener("status", function (event) {
      if (source !== activeSource) {
        return;
      }

      var state = JSON.parse(event.data);
      var badge = document.getElementById("job-status");
      if (badge && state.status) {
        badge.textContent = state.status;
        badge.className = "badge badge-" + state.status;
      }

      if (state.attempt !== undefined) {
        setText(
          "job-attempt",
          state.attempt + " of " + state.max_attempts
        );
      }

      var progress = document.getElementById("job-progress");
      if (progress) {
        if (state.progress_pct === null) {
          progress.removeAttribute("value");
        } else if (state.progress_pct !== undefined) {
          progress.value = state.progress_pct;
        }
      }

      setText(
        "job-progress-pct",
        state.progress_pct === null || state.progress_pct === undefined
          ? "indeterminate"
          : Math.round(state.progress_pct) + "%"
      );
      setText("job-progress-text", state.progress_text || "");
      setText(
        "job-exit-code",
        state.exit_code === null || state.exit_code === undefined
          ? "-"
          : String(state.exit_code)
      );
      setText("job-error", state.error_summary || "");

      if (state.finished_at) {
        setText("job-finished", state.finished_at + " UTC");
      }

      if (state.stream_complete) {
        stopStream();
      }
    });

    source.onerror = function () {
      // EventSource reconnects transient failures automatically.
      // HTTP 204 closes the connection permanently.
      if (
        source === activeSource &&
        source.readyState === EventSource.CLOSED
      ) {
        stopStream();
      }
    };
  }

  // Next runs of a schedule are shown in UTC; add the browser's local time.
  function localizeTimes(root) {
    (root || document).querySelectorAll("time[data-local]").forEach(function (node) {
      if (node.dataset.localized === "true") {
        return;
      }
      var when = new Date(node.getAttribute("datetime"));
      if (isNaN(when.getTime())) {
        return;
      }
      node.dataset.localized = "true";
      var local = when.toLocaleString([], {
        weekday: "short", hour: "2-digit", minute: "2-digit"
      });
      node.appendChild(document.createTextNode(" (" + local + " local)"));
    });
  }

  // <details data-remember="key">: keep a section opened or closed across visits
  // (per browser; without storage the page's default applies).
  function rememberDetails(root) {
    root.querySelectorAll("details[data-remember]").forEach(function (details) {
      if (details.dataset.rememberReady) {
        return;
      }
      details.dataset.rememberReady = "1";
      var key = "mirrorhub.open." + details.getAttribute("data-remember");
      if (details.hasAttribute("data-force-open")) {
        // The page points at an entry inside (e.g. the schedule just saved):
        // keep it open and show that entry, whatever was remembered.
        details.open = true;
        var target = window.location.hash && document.getElementById(window.location.hash.slice(1));
        if (target && details.contains(target)) {
          target.scrollIntoView({ block: "center" });
        }
      }
      try {
        var stored = window.localStorage.getItem(key);
        if (stored !== null && !details.hasAttribute("data-force-open")) {
          details.open = stored === "1";
        }
      } catch (error) {
        return;
      }
      details.addEventListener("toggle", function () {
        try {
          window.localStorage.setItem(key, details.open ? "1" : "0");
        } catch (error) {
          // storage unavailable: nothing to remember
        }
      });
    });
  }

  // Small screens: the Menu button shows and hides the navigation groups. The
  // button stays hidden without script, so the list is then always visible.
  function setupMenu() {
    var button = document.getElementById("menu-toggle");
    var sidebar = button && button.closest(".sidebar");
    if (!sidebar || sidebar.classList.contains("js-menu")) {
      return;
    }
    sidebar.classList.add("js-menu");
    button.hidden = false;
    function setOpen(open) {
      sidebar.classList.toggle("menu-open", open);
      button.setAttribute("aria-expanded", open ? "true" : "false");
    }
    button.addEventListener("click", function () {
      setOpen(!sidebar.classList.contains("menu-open"));
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && sidebar.classList.contains("menu-open")) {
        setOpen(false);
        button.focus();
      }
    });
  }

  function initialize() {
    localizeTimes(document);
    rememberDetails(document);
    setupMenu();
    startStream();
  }

  // htmx does not swap 4xx/5xx responses. Show their message above the page
  // instead of failing silently (e.g. a repository that cannot be deleted yet).
  function requestErrorText(xhr) {
    var type = xhr.getResponseHeader("Content-Type") || "";
    var text = "";
    if (type.indexOf("text/html") === 0) {
      // DOMParser builds an inert document: no scripts run, nothing is loaded.
      var doc = new DOMParser().parseFromString(xhr.responseText, "text/html");
      var node = doc.querySelector("main .alert-error, main .card p");
      if (node) {
        var items = node.querySelectorAll("li");
        var parts = items.length ? Array.prototype.map.call(items, function (item) {
          return item.textContent;
        }) : [node.textContent];
        text = parts.map(function (part) {
          return part.replace(/\s+/g, " ").trim();
        }).filter(Boolean).join("; ");
      }
    } else if (type.indexOf("text/plain") === 0) {
      text = xhr.responseText.trim().slice(0, 500);
    }
    return text || "Request failed (HTTP " + xhr.status + ").";
  }

  function showRequestError(message) {
    var main = document.querySelector("main.container");
    if (!main) {
      return;
    }
    var box = document.getElementById("request-error");
    if (!box) {
      box = document.createElement("div");
      box.id = "request-error";
      box.className = "alert alert-error";
      box.setAttribute("role", "alert");
      main.insertBefore(box, main.firstChild);
    }
    box.textContent = message;
  }

  document.addEventListener("htmx:responseError", function (event) {
    var xhr = event.detail.xhr;
    if (xhr.status === 401 || xhr.status === 403) {
      window.location.reload();
      return;
    }
    showRequestError(requestErrorText(xhr));
  });

  document.addEventListener("htmx:afterSwap", initialize);

  document.addEventListener("htmx:beforeCleanupElement", function (event) {
    var element = event.detail.elt;
    if (
      activeLog &&
      (element === activeLog || element.contains(activeLog))
    ) {
      stopStream();
    }
  });

  window.addEventListener("pagehide", stopStream);
  window.addEventListener("pageshow", initialize);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initialize);
  } else {
    initialize();
  }
})();