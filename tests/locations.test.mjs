import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { setImmediate as settle } from "node:timers/promises";
import { runInNewContext } from "node:vm";

// Exercise the browser's actual file picker and history handlers without loading the scanner.
const source = readFileSync(new URL("../app/web/app.js", import.meta.url), "utf8").replace(
  /^import .*;$/gm,
  "",
);

async function browser(fetch, startScan) {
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
  runInNewContext(source, {
    document, window, fetch, startScan, URLSearchParams, Headers,
    preferences: { get: noop }, location: { search: "" }, history: { replaceState: noop, pushState: noop },
    setTimeout: noop, clearTimeout: noop,
  });
  await settle();
  return { window, nodes };
}

test("switching locations mid-upload keeps every file in its intended share", async () => {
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
  const { window, nodes } = await browser(fetch);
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

test("Smart Scan targets a writable share independently and opens its folder after saving", async () => {
  const local = { id: "local", label: "Local files", writable: true };
  const team = { id: "team", label: "Team", writable: true };
  const archive = { id: "archive", label: "Archive", writable: false };
  const profile = { name: "Test", write: true, csrf: "test", locations: [local, team, archive] };
  const requests = [];
  let editor;
  const { nodes, window } = await browser(async (url) => {
    const { pathname, searchParams } = new URL(url, "https://example.invalid");
    requests.push([pathname, searchParams.get("location"), searchParams.get("path")]);
    return { ok: true, json: async () => (pathname === "/api/session" ? profile : { entries: [] }) };
  }, (options) => { editor = options; });
  window.onpopstate({ state: { locationId: "local", section: "files", path: "Inbox" } });
  await settle();
  nodes.sideScan.onclick();
  assert.equal(editor.target, local);
  assert.equal(editor.path, "Inbox");
  assert.throws(() => editor.api("/api/scan/detect", {}, archive), /writable/);
  assert.throws(() => editor.api("/api/scan/pdf", {}, { ...team }), /writable/);
  await editor.api("/api/scan/detect", { method: "POST" }, team);
  await editor.api("/api/scan/pdf?path=Work%2Fscan.pdf", { method: "POST" }, team);
  await editor.done("Work/scan.pdf", team);
  assert.deepEqual(requests.slice(-4), [
    ["/api/files", "local", "Inbox"],
    ["/api/scan/detect", "team", null],
    ["/api/scan/pdf", "team", "Work/scan.pdf"],
    ["/api/files", "team", "Work"],
  ]);
  assert.throws(() => editor.api("/api/scan/jpeg", {}, team), /writable/);
});

test("Smart Scan stays hidden without a writable destination", async () => {
  const locations = [{ id: "archive", label: "Archive", writable: false }];
  const profile = { name: "Reader", write: false, csrf: "test", locations };
  const { nodes } = await browser(async (url) => ({
    ok: true, json: async () => (url === "/api/session" ? profile : { entries: [] }),
  }));
  assert.equal(nodes.sideScan.hidden, true);
  assert.equal(nodes.banner.hidden, true);
});
