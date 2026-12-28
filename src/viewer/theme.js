/* Applies the theme before the page is painted. A choice made with the button is remembered;
 * until then the system setting is followed.
 */
(function () {
  "use strict";
  const KEY = "archive-viewer-theme";
  const system = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
  let chosen = null;
  try { chosen = localStorage.getItem(KEY); } catch (e) { /* storage blocked */ }

  const apply = () => {
    const theme = chosen === "light" || chosen === "dark" ? chosen : (system && system.matches ? "light" : "dark");
    document.documentElement.dataset.theme = theme;
  };
  apply();
  if (system && system.addEventListener) system.addEventListener("change", apply);

  window.ArchiveTheme = {
    toggle() {
      chosen = document.documentElement.dataset.theme === "light" ? "dark" : "light";
      try { localStorage.setItem(KEY, chosen); } catch (e) { /* lasts until reload */ }
      apply();
    },
  };
})();
