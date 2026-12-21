/* Reading Framework — Static Showcase Interactions
 * Pure client-side UI helpers (theme switcher, copy button, sample reader controls).
 * Makes zero network requests and requires no external dependencies.
 */

(function () {
  "use strict";

  var THEME_KEY = "rf-showcase-theme";
  var SIZE_KEY = "rf-showcase-font-size";
  var VALID_THEMES = ["light", "sepia", "dark"];

  function readStorage(key) {
    try {
      return window.localStorage.getItem(key);
    } catch (_) {
      return null;
    }
  }

  function writeStorage(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (_) {
      /* ignore storage restrictions */
    }
  }

  function applyTheme(theme) {
    var chosen = VALID_THEMES.indexOf(theme) !== -1 ? theme : "light";
    if (chosen === "light") {
      document.documentElement.removeAttribute("data-theme");
    } else {
      document.documentElement.setAttribute("data-theme", chosen);
    }
    var buttons = document.querySelectorAll("[data-theme-option]");
    buttons.forEach(function (btn) {
      btn.setAttribute(
        "aria-pressed",
        btn.getAttribute("data-theme-option") === chosen ? "true" : "false"
      );
    });
    writeStorage(THEME_KEY, chosen);
  }

  function initThemeSwitcher() {
    var saved = readStorage(THEME_KEY) || "light";
    applyTheme(saved);
    document.querySelectorAll("[data-theme-option]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        applyTheme(btn.getAttribute("data-theme-option"));
      });
    });
  }

  function initCopyButtons() {
    document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var targetId = btn.getAttribute("data-copy-target");
        var codeEl = document.getElementById(targetId);
        if (!codeEl) return;
        var text = codeEl.textContent || "";
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(function () {
            var original = btn.textContent;
            btn.textContent = "Copied";
            window.setTimeout(function () {
              btn.textContent = original;
            }, 1600);
          });
        }
      });
    });
  }

  function initSampleReader() {
    var tabs = Array.prototype.slice.call(
      document.querySelectorAll("[data-chapter-tab]")
    );
    var panels = Array.prototype.slice.call(
      document.querySelectorAll("[data-chapter-panel]")
    );
    if (!tabs.length || !panels.length) return;

    function selectChapter(chapterId, scrollToTop) {
      tabs.forEach(function (tab) {
        var active = tab.getAttribute("data-chapter-tab") === chapterId;
        tab.setAttribute("aria-selected", active ? "true" : "false");
      });
      panels.forEach(function (panel) {
        var active = panel.getAttribute("data-chapter-panel") === chapterId;
        panel.hidden = !active;
      });
      if (scrollToTop) {
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
      updateProgress();
    }

    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        selectChapter(tab.getAttribute("data-chapter-tab"), false);
      });
    });

    document.querySelectorAll("[data-chapter-jump]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        selectChapter(btn.getAttribute("data-chapter-jump"), true);
      });
    });

    // Font size controls
    var sizes = [1.0, 1.12, 1.24, 1.36];
    var savedIdx = parseInt(readStorage(SIZE_KEY) || "1", 10);
    var sizeIdx = isNaN(savedIdx)
      ? 1
      : Math.max(0, Math.min(sizes.length - 1, savedIdx));

    function applySize() {
      document.documentElement.style.setProperty(
        "--reader-size",
        sizes[sizeIdx] + "rem"
      );
      writeStorage(SIZE_KEY, String(sizeIdx));
    }

    applySize();

    var decBtn = document.getElementById("font-decrease");
    var incBtn = document.getElementById("font-increase");
    if (decBtn) {
      decBtn.addEventListener("click", function () {
        if (sizeIdx > 0) {
          sizeIdx -= 1;
          applySize();
        }
      });
    }
    if (incBtn) {
      incBtn.addEventListener("click", function () {
        if (sizeIdx < sizes.length - 1) {
          sizeIdx += 1;
          applySize();
        }
      });
    }

    // Scroll reading progress bar
    var bar = document.getElementById("reading-progress");
    function updateProgress() {
      if (!bar) return;
      var doc = document.documentElement;
      var maxScroll = doc.scrollHeight - doc.clientHeight;
      var pct = maxScroll > 0 ? Math.min(100, Math.max(0, (window.scrollY / maxScroll) * 100)) : 0;
      bar.style.width = pct.toFixed(1) + "%";
    }

    window.addEventListener("scroll", updateProgress, { passive: true });
    window.addEventListener("resize", updateProgress);
    updateProgress();
  }

  document.addEventListener("DOMContentLoaded", function () {
    initThemeSwitcher();
    initCopyButtons();
    initSampleReader();
  });
})();
