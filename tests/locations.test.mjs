import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { setImmediate as settle } from "node:timers/promises";
import { runInNewContext } from "node:vm";

// Exercise the browser's actual file picker and history handlers without loading the scanner.
const source = readFileSync(new URL("../app/web/app.js", import.meta.url), "utf8").replace(
  /^import .*;$/m,
  "",
);

test("switching locations mid-upload keeps every file in its intended share", async () => {
  const noop = () => {};
  const node = () => ({
    append: noop, replaceChildren: noop, setAttribute: noop, hidePopover: noop,
    classList: { toggle: noop }, content: {}, querySelector: node,
  });
  const nodes = {};
  const document = {
    createElement: node,
    createTextNode: node,
    getElementById: (id) => (nodes[id] ??= node()),
    addEventListener: noop,
    querySelectorAll: () => [],
    querySelector: (selector) => (selector === "dialog[open]" ? null : node()),
  };
  const window = { addEventListener: noop, scrollTo: noop };
  const locations = ["local", "team"].map((id) => ({ id, label: id, writable: true }));
  const profile = { name: "Test", write: true, csrf: "test", locations, maxUpload: 500 };
  const uploads = [], listings = [];
  let release;
  const paused = new Promise((resolve) => (release = resolve));
  async function fetch(url) {
    const { pathname, searchParams } = new URL(url, "https://example.invalid");
    const location = searchParams.get("location");
    if (pathname === "/api/files") listings.push(location);
    if (pathname === "/api/upload") {
      uploads.push([location, searchParams.get("path")]);
      if (uploads.length === 1) await paused;
    }
    return { ok: true, json: async () => (pathname === "/api/session" ? profile : { entries: [] }) };
  }
  runInNewContext(source, {
    document, window, fetch, URLSearchParams, Headers,
    preferences: { get: noop }, location: { search: "" }, history: { replaceState: noop },
    setTimeout: noop, clearTimeout: noop,
  });
  await settle();
  window.onpopstate({ state: { locationId: "team", section: "files", path: "Drafts" } });
  await settle();
  nodes.uploader.onchange({ target: { files: [{ name: "A&B", size: 1 }, { name: "B", size: 2 }] } });
  assert.deepEqual(uploads, [["team", "Drafts/A&B"]]);
  window.onpopstate({ state: { locationId: "local", section: "files", path: "" } });
  release();
  await settle();
  assert.deepEqual(uploads, [["team", "Drafts/A&B"], ["team", "Drafts/B"]]);
  assert.deepEqual(listings, ["local", "team", "local"]);
});
