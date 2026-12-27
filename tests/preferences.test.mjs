import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../app/web/preferences.js", import.meta.url), "utf8");

function load(storage, dark = false) {
  const listeners = {};
  const listen = (name, fn) => (listeners[name] = fn);
  const system = { matches: dark, addEventListener: listen };
  const root = { dataset: {} };
  const meta = {};
  const preferences = runInNewContext(source + "\npreferences", {
    window: { matchMedia: () => system, addEventListener: listen },
    document: { documentElement: root, querySelector: () => meta, querySelectorAll: () => [] },
    localStorage: storage,
  });
  return { preferences, state: root.dataset, system, listeners };
}

test("first paint follows the device until the user chooses a theme", () => {
  const saved = new Map();
  const storage = { getItem: (key) => saved.get(key), setItem: (key, value) => saved.set(key, value) };
  const { preferences, state, system, listeners } = load(storage);
  assert.equal(state.theme, "light");
  system.matches = true;
  listeners.change();
  assert.equal(state.theme, "dark");
  preferences.set("theme", "light");
  listeners.change();
  assert.equal(state.theme, "light");
  assert.equal(load(storage, true).state.theme, "light");
  saved.set("theme", "dark");
  listeners.storage({ key: "theme" });
  assert.equal(state.appearance, "dark");
  system.matches = false;
  listeners.change();
  assert.equal(state.theme, "dark");
  preferences.set("theme", "system");
  assert.equal(state.theme, "light");
});

test("blocked storage still allows changing the theme for the current page", () => {
  const { preferences, state } = load(null, true);
  assert.equal(state.theme, "dark");
  preferences.set("theme", "light");
  assert.equal(state.theme, "light");
});
