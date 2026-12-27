// Load before the stylesheets so the first paint uses the saved theme.
const preferences = (() => {
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;
  const browserColor = document.querySelector('meta[name="theme-color"]');

  function get(key) {
    try {
      return localStorage.getItem(key);
    } catch {
      return null;
    }
  }

  function applyTheme(value) {
    const choice = value === "dark" || value === "light" ? value : "system";
    const dark = choice === "dark" || (choice === "system" && system.matches);
    root.dataset.appearance = choice;
    root.dataset.theme = dark ? "dark" : "light";
    browserColor.content = dark ? "#141621" : "#fafaff";
    for (const control of document.querySelectorAll("[data-appearance-choice]")) {
      control.setAttribute("aria-pressed", String(control.dataset.appearanceChoice === choice));
    }
  }

  function set(key, value) {
    if (key === "theme") applyTheme(value);
    try {
      localStorage.setItem(key, value);
    } catch {
      // Preferences still work for this page when storage is disabled.
    }
  }

  applyTheme(get("theme"));
  system.addEventListener("change", () => applyTheme(root.dataset.appearance));
  window.addEventListener("storage", (event) => {
    if (event.key === "theme" || event.key === null) applyTheme(get("theme"));
  });
  return { get, set };
})();
