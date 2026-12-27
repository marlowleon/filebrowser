import { startScan } from "./scan.js";
import { viewerType, showContent } from "./viewer.js";

const $ = (id) => document.getElementById(id);
const labels = { files: "All files", recent: "Recent", starred: "Starred", scans: "My scans" };
const join = (folder, name) => (folder ? folder + "/" + name : name);
const parent = (path) => path.split("/").slice(0, -1).join("/");
const size = (value) => {
  const n = Math.max(0, Math.min(4, Math.floor(Math.log2(value) / 10)));
  return Number((value / 1024 ** n).toFixed(1)) + " " + ["B", "KB", "MB", "GB", "TB"][n];
};
const icon = (name) =>
  '<svg aria-hidden="true" class="icon"><use href="/web/icons.svg#' + name + '"></use></svg>';
const el = (tag, cls = "", text = "") => {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
};
const glyph = (name) => {
  const tmp = el("template");
  tmp.innerHTML = icon(name);
  return tmp.content.firstChild;
};
function button(label, name, click, cls = "plain", iconOnly = false) {
  const b = el("button", cls);
  b.type = "button";
  if (name) b.append(glyph(name));
  if (iconOnly) {
    b.title = label;
    b.setAttribute("aria-label", label);
  } else b.append(document.createTextNode(label));
  b.onclick = click;
  return b;
}
document.querySelectorAll("[data-icon]").forEach((i) => i.replaceWith(glyph(i.dataset.icon)));
const themes = [
  ["light", "sun", "Light mode"],
  ["dark", "moon", "Dark mode"],
  ["system", "monitor", "Use device theme"],
];
for (const group of document.querySelectorAll(".appearance")) {
  for (const [value, symbol, label] of themes) {
    const toggle = button(label, symbol, () => preferences.set("theme", value), "plain square", true);
    toggle.dataset.appearanceChoice = value;
    toggle.setAttribute("aria-pressed", String(document.documentElement.dataset.appearance === value));
    group.append(toggle);
  }
}

let user,
  drive,
  ready = false,
  section = "files",
  path = "",
  query = "",
  entries = [],
  listing = 0,
  sortBy = "name",
  reverse = false;
let grid = preferences.get("display") === "grid";
let toastTimer, searchTimer;
function toast(text, stay = false) {
  clearTimeout(toastTimer);
  $("toast").textContent = text;
  $("toast").hidden = false;
  if (!stay) toastTimer = setTimeout(() => ($("toast").hidden = true), 3900);
}
async function api(url, options = {}) {
  const method = options.method || (options.body ? "POST" : "GET");
  const headers = new Headers(options.headers);
  if (method === "POST") {
    headers.set("X-Filebrowser", "1");
    if (user?.csrf) headers.set("X-CSRF-Token", user.csrf);
  }
  const response = await fetch(url, {
    ...options,
    method,
    headers,
    mode: "same-origin",
    cache: "no-store",
  });
  if (!response.ok) {
    const { detail } = await response.json().catch(() => ({}));
    if (response.status === 401 && user?.csrf && url !== "/api/password") {
      location.replace("/");
    }
    throw new Error(detail || "Unable to complete your request.");
  }
  return response;
}
const post = async (op, fields = {}, scope) =>
  (
    await api(scope ? locationURL("/api/" + op, scope) : "/api/" + op, {
      body: JSON.stringify(fields),
      headers: { "Content-Type": "application/json" },
    })
  ).json();

// A new object is created each time a location is entered, even on Back.
// Work that outlives the view keeps its original target.
const multiple = () => user.locations.length > 1;
const locationLabel = () => (multiple() || drive.id !== "local" ? drive.label : "");
const writable = (scope) => !!(scope?.writable && user.write);
const canWrite = (scope = drive) => scope === drive && ready && writable(scope);
const canScan = (scope = drive) => scope === drive && ready && user.locations.some(writable);
function locationURL(url, scope) {
  if (!scope?.id) throw new Error("Choose a storage location.");
  return url + (url.includes("?") ? "&" : "?") + new URLSearchParams({ location: scope.id });
}
function mutate(op, fields, scope) {
  if (scope !== drive || !ready || (op !== "star" && !writable(scope)))
    throw new Error("This location is unavailable for that action.");
  return post(op, fields, scope);
}
const fileURL = (file) => locationURL("/api/download?" + new URLSearchParams({ path: file.path }), drive);
const getFiles = async (params, scope = drive) =>
  (await api(locationURL("/api/files?" + new URLSearchParams(params), scope))).json();

function showMenu(anchor, actions) {
  const menu = $("menu");
  menu.replaceChildren();
  for (const [label, name, action, cls] of actions.filter(Boolean)) {
    menu.append(
      button(
        label,
        name,
        async () => {
          menu.hidePopover();
          try {
            await action();
          } catch (e) {
            toast(e.message);
          }
        },
        "plain " + (cls || ""),
      ),
    );
  }
  menu.showPopover();
  const r = anchor.getBoundingClientRect();
  menu.style.left =
    Math.max(8, Math.min(innerWidth - menu.offsetWidth - 8, r.right - menu.offsetWidth)) + "px";
  menu.style.top =
    Math.max(
      8,
      r.bottom + menu.offsetHeight + 10 > innerHeight
        ? r.top - menu.offsetHeight - 5
        : r.bottom + 5,
    ) + "px";
  menu.querySelector("button").focus({ preventScroll: true });
}

function modal(title, cls = "") {
  const dialog = el("dialog", "edit " + cls);
  const row = el("div", "row"),
    content = el("div"),
    foot = el("footer"),
    error = el("div", "error");
  error.setAttribute("role", "alert");
  dialog.setAttribute("aria-label", title);
  row.append(
    el("h2", "", title),
    button("Close", "x", () => dialog.close(), "plain square", true),
  );
  dialog.append(row, content, error, foot);
  document.body.append(dialog);
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  return { dialog, content, foot, error };
}

const locationIcon = (item) =>
  item.id === "local" ? "hard-drive" : item.kind === "folder" ? "folder" : "network";
function locationMark(item) {
  const mark = el("span", "locationMark");
  mark.append(glyph(locationIcon(item)));
  return mark;
}
function showLocation() {
  $("locationPicker").hidden = $("locationBar").hidden = !locationLabel();
  if (!locationLabel()) return;
  const name = el("span", "locationName");
  name.append(el("small", "", "Location"), el("bdi", "ellipsis", drive.label));
  $("locationPicker").replaceChildren(locationMark(drive), name, glyph("chevrons-up-down"));
  $("currentLocation").replaceChildren(
    glyph(locationIcon(drive)),
    el("bdi", "ellipsis", drive.label),
    glyph("chevron-down"),
  );
  for (const id of ["locationPicker", "currentLocation"]) {
    $(id).title = drive.label;
    $(id).setAttribute(
      "aria-label",
      "Change location · " + drive.label + (writable(drive) ? "" : " · Read only"),
    );
  }
  $("locationReadOnly").hidden = writable(drive);
}

function pickLocation(locations, currentId, title) {
  const { dialog, content, foot } = modal(title, "locationDialog");
  let chosen = null;
  foot.remove();
  const list = el("div", "locationChoices");
  list.setAttribute("role", "group");
  list.setAttribute("aria-label", "Storage locations");
  const search = el("input");
  if (locations.length > 6) {
    const field = el("label", "search");
    search.type = "search";
    search.autocomplete = "off";
    search.placeholder = "Find a location";
    search.setAttribute("aria-label", search.placeholder);
    field.append(glyph("search"), search);
    content.append(field);
  }
  content.append(list);

  function filter() {
    const text = search.value.trim().toLocaleLowerCase();
    list.replaceChildren();
    for (const item of locations) {
      if (!item.label.toLocaleLowerCase().includes(text)) continue;
      const selected = currentId === item.id;
      const choice = button("", "", () => {
        chosen = item;
        dialog.close();
      });
      choice.dataset.location = item.id;
      choice.setAttribute("aria-pressed", String(selected));
      const label = el("span", "locationName");
      const kind =
        item.id === "local" ? "Local storage" : item.kind === "folder" ? "Local folder" : "Network share";
      label.append(
        el("bdi", "", item.label),
        el("small", "", kind + (writable(item) ? " · Read and write" : " · Read only")),
      );
      choice.append(locationMark(item), label);
      if (selected) choice.append(glyph("check"));
      list.append(choice);
    }
    if (!list.childElementCount) list.append(el("p", "", "No matching locations."));
    list.scrollTop = 0;
  }
  search.oninput = filter;
  dialog.onkeydown = (event) => {
    const items = [...list.querySelectorAll("button")];
    if (!items.length) return;
    if (event.target === search && event.key === "Enter") return items[0].click();
    if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    const index = items.indexOf(event.target);
    const next = event.key === "ArrowDown" ? index + 1 : index < 0 ? -1 : index - 1;
    items.at(next % items.length).focus();
  };
  filter();
  dialog.showModal();
  (search.isConnected ? search : list.querySelector('[aria-pressed="true"]'))?.focus();
  return new Promise((resolve) => (dialog.onclose = () => resolve(chosen)));
}
async function chooseLocation() {
  const item = await pickLocation(user.locations, drive.id, "Choose location");
  if (!item) return;
  sidebar(false);
  if (drive.id !== item.id) navigate("files", "", true, item.id);
  else if (!ready) load();
  $("currentLocation").focus({ preventScroll: true });
}
$("locationPicker").onclick = $("currentLocation").onclick = chooseLocation;

function edit(title, fields, submit, action, message = "") {
  const { dialog, content, foot, error } = modal(title);
  const inputs = [];
  if (message) content.append(el("p", "", message));
  for (const [label, value = "", type = "text", autocomplete = "off"] of fields) {
    const wrap = el("label", "", label),
      input = el("input");
    Object.assign(input, {
      type,
      value,
      autocomplete,
      required: true,
      maxLength: type === "password" ? 512 : 255,
    });
    wrap.append(input);
    content.append(wrap);
    inputs.push(input);
  }
  const go = button(
    submit,
    "",
    async () => {
      if (!inputs.every((i) => i.reportValidity())) return;
      error.textContent = "";
      go.disabled = true;
      try {
        const values = inputs.map((i) => (i.type === "text" ? i.value.trim() : i.value));
        if (
          inputs[0]?.type === "text" &&
          (!values[0] || /[\\/]/.test(values[0]) || values[0].startsWith("."))
        )
          throw new Error("Choose a name without slashes or a leading dot.");
        await action(...values);
        dialog.close();
      } catch (e) {
        error.textContent = e.message;
      } finally {
        go.disabled = false;
      }
    },
    submit === "Delete" ? "danger" : "primary",
  );
  foot.append(
    button("Cancel", "", () => dialog.close(), ""),
    go,
  );
  dialog.onkeydown = (e) => {
    if (e.key === "Enter" && inputs.includes(e.target)) go.click();
  };
  dialog.showModal();
  inputs[0]?.select();
  return dialog;
}
function newFolder(folder = path, after = load, scope = drive, available = () => canWrite(scope)) {
  if (!writable(scope) || !available()) return;
  return edit("New folder", [["Folder name"]], "Create", async (name) => {
    if (!available()) throw new Error("This location is no longer available.");
    await post("mkdir", { path: join(folder, name) }, scope);
    if (!available()) return;
    toast("Folder created");
    await after();
  });
}

function chooseFolder(start, scope = drive, validateGrant = null) {
  const available = validateGrant ? () => user.admin && scope.id === "local" : () => canWrite(scope);
  return folderPicker(start, scope, available, validateGrant);
}

function folderPicker(start, scope, available, validateGrant = null) {
  if (!available()) return Promise.resolve(null);
  const { dialog, content, foot, error } = modal(validateGrant ? "Choose local folder" : "Choose a folder");
  let here = start,
    selected = null,
    ticket = 0;
  const folderName = el("p", "pickPath"),
    list = el("div", "pickList");
  content.append(folderName, list);
  const accept = button(
    "Choose folder",
    "check",
    () => {
      if (!available()) return;
      selected = here;
      dialog.close();
    },
    "primary",
  );
  const create = button(
    "New folder",
    "folder-plus",
    () => newFolder(here, () => browse(here), scope, () => dialog.open && available()),
    "",
  );
  foot.append(validateGrant ? button("Cancel", "", () => dialog.close(), "") : create, accept);
  const hint = el("small", "folderHint");
  if (validateGrant) content.append(hint);
  async function browse(folder) {
    const id = ++ticket;
    list.replaceChildren();
    create.disabled = accept.disabled = true;
    error.textContent = "";
    hint.textContent = "";
    const root = scope.label;
    folderName.textContent = folder ? root + " / " + folder.split("/").join(" / ") : root;
    if (folder)
      list.append(button("Up one level", "arrow-left", () => browse(parent(folder)), "plain pick"));
    try {
      const data = await getFiles({ path: folder }, scope);
      if (id !== ticket || !dialog.open || !available()) return;
      const folders = data.entries.filter((f) => f.kind === "folder");
      for (const item of folders) {
        const row = button("", "folder", () => browse(item.path), "plain pick");
        row.append(el("span", "ellipsis", item.name), el("span", "spacer"), glyph("chevron-right"));
        list.append(row);
      }
      if (!folders.length) list.append(el("small", "", "No subfolders"));
      if (data.truncated) error.textContent = "Some folders could not be listed.";
      here = folder;
      create.disabled = false;
      const reason = validateGrant?.(folder);
      accept.disabled = !!reason;
      if (validateGrant) hint.textContent = reason || "Access includes all subfolders.";
    } catch (e) {
      if (id === ticket) error.textContent = e.message;
    }
  }
  dialog.showModal();
  browse(start);
  return new Promise((resolve) => (dialog.onclose = () => resolve(selected)));
}

async function scan(initial, scope = drive) {
  if (!canScan(scope)) return;
  // The scan's destination is independent of the browser and its history.
  const targets = user.locations.filter(writable);
  const pick = (current) => pickLocation(targets, current?.id, "Choose where to save");
  const available = (target) => scope === drive && targets.includes(target) && writable(target);
  // Never silently send a scan from a read-only view to another location.
  const target = targets.find((item) => item.id === scope.id) || (await pick());
  if (!available(target)) return;
  return startScan({
    path: target.id === scope.id ? path : "",
    target,
    chooseLocation: targets.length > 1 ? pick : null,
    api: (url, options, destination) => {
      if (!available(destination)) throw new Error("Choose a writable scan location.");
      return api(locationURL(url, destination), options);
    },
    chooseFolder: (start, destination) =>
      folderPicker(start, destination, () => available(destination)),
    icon,
    locationIcon,
    initial,
    done: async (saved, destination) => {
      if (scope !== drive) return;
      await navigate("files", parent(saved), true, destination.id);
      toast("Saved to " + destination.label + " / " + saved);
    },
  });
}
function fileIcon(file) {
  const box = el("span", "fileGlyph");
  const name = file.name.toLowerCase();
  let type = "file-text";
  const kind = viewerType(name);
  if (kind === "image" || kind === "heic") {
    type = "file-image";
    box.classList.add("pic");
  } else if (name.endsWith(".pdf")) box.classList.add("pdf");
  else if (kind === "word") box.classList.add("word");
  else if (kind === "sheet") {
    type = "file-spreadsheet";
    box.classList.add("sheet");
  } else if (/\.(zip|7z|tar|gz|rar)$/.test(name)) {
    type = "file-archive";
    box.classList.add("zip");
  } else if (kind === "audio") type = "file-music";
  else if (kind === "video") type = "file-video";
  else if (/\.csv$/.test(name)) type = "file-spreadsheet";
  box.append(glyph(type));
  return box;
}

const picture = (file) => /\.(png|jpe?g|webp)$/i.test(file.name) && file.size <= 16 * 1024 * 1024;
const getImage = async (file) => {
  const data = await (await api(fileURL(file))).blob();
  const extension = file.name.split(".").pop().toLowerCase();
  return new File([data], file.name, {
    type: "image/" + (extension === "jpg" ? "jpeg" : extension),
  });
};
function preview(file) {
  const scope = drive;
  const { dialog, content, foot, error } = modal(file.name, "preview");
  const url = (endpoint, params = {}) =>
    locationURL("/api/" + endpoint + "?" + new URLSearchParams({ path: file.path, ...params }), scope);
  const title = dialog.querySelector("h2");
  title.title = file.name;
  title.before(fileIcon(file));
  const info = el(
    "span",
    "preview-info",
    size(file.size) + " · " + new Date(file.modified * 1000).toLocaleDateString(),
  );
  const dl = el("a", "button", "Download");
  dl.href = url("download");
  dl.download = file.name;
  dl.prepend(glyph("download"));
  foot.append(info, dl);
  if (picture(file) && canScan(scope)) {
    const smartScan = button("Smart Scan", "scan-line", async () => {
      smartScan.disabled = true;
      try {
        const photo = await getImage(file);
        if (!dialog.open || !canScan(scope)) return;
        dialog.close();
        scan(photo, scope);
      } catch (err) {
        error.textContent = err.message;
      } finally {
        smartScan.disabled = false;
      }
    }, "primary");
    dl.before(smartScan);
  }
  dialog.showModal();
  showContent({ file, url, dialog, content, error, api, el, button, glyph });
}
async function star(f) {
  const scope = drive;
  await mutate("star", { path: f.path, starred: !f.starred }, scope);
  if (drive === scope) await load();
}
function fileMenu(anchor, f) {
  const scope = drive;
  const folder = f.kind === "folder";
  const move = async (destination) => {
    await mutate("move", { path: f.path, destination }, scope);
    if (drive !== scope) return;
    await load();
    if (drive === scope) toast("Moved to " + destination);
  };
  showMenu(anchor, [
    [folder ? "Open" : "Preview", folder ? "folder-open" : "eye", () => openFile(f)],
    !folder && [
      "Download",
      "download",
      () => {
        const link = el("a");
        link.download = f.name;
        link.href = fileURL(f);
        link.click();
      },
    ],
    canScan(scope) &&
      !folder &&
      picture(f) && ["Smart Scan", "scan-line", async () => scan(await getImage(f), scope)],
    [f.starred ? "Remove star" : "Add star", "star", () => star(f)],
    (section !== "files" || query) && [
      "Show in folder",
      "folder",
      () => navigate("files", parent(f.path)),
    ],
    canWrite(scope) && [
      "Rename",
      "pencil",
      () =>
        edit("Rename", [[folder ? "Folder name" : "File name", f.name]], "Rename", (name) =>
          move(join(parent(f.path), name)),
        ),
    ],
    canWrite(scope) && [
      "Move to…",
      "folder-input",
      async () => {
        const dest = await chooseFolder(parent(f.path), scope);
        if (dest !== null) await move(join(dest, f.name));
      },
    ],
    canWrite(scope) && [
      "Delete",
      "trash-2",
      () =>
        edit(
          "Delete " + (folder ? "folder" : "file") + "?",
          [],
          "Delete",
          async () => {
            await mutate("delete", { path: f.path }, scope);
            if (drive !== scope) return;
            await load();
            if (drive === scope) toast("Deleted " + f.name);
          },
          folder
            ? "Remove “" + f.name + "”? Only empty folders can be deleted."
            : "“" + f.name + "” will move to the trash in this location. A server administrator can recover it.",
        ),
      "danger",
    ],
  ]);
}
const openFile = (f) => (f.kind === "folder" ? navigate("files", f.path) : preview(f));
const more = (f) =>
  button(
    "Actions for " + f.name,
    "ellipsis",
    (e) => fileMenu(e.currentTarget, f),
    "plain square",
    true,
  );
function favorite(f) {
  return button(
    (f.starred ? "Unstar " : "Star ") + f.name,
    "star",
    async () => {
      try {
        await star(f);
      } catch (e) {
        toast(e.message);
      }
    },
    "plain square" + (f.starred ? " starred" : ""),
    true,
  );
}
function folderCard(f) {
  const card = el("div", "card"),
    open = button("", "", () => openFile(f));
  const colors = ["#598df5", "#f5ac38", "#20baa2", "#9171ed"];
  const color =
    colors[["Documents", "Photos", "Projects", "Scans"].indexOf(f.name)] ||
    colors[f.name.charCodeAt(0) % 4];
  open.innerHTML =
    '<svg class="folder" viewBox="0 0 44 38" fill="' +
    color +
    '" aria-hidden="true"><path d="M1 7q0-5 5-5h10q2 0 4 3l2 2h16q5 0 5 5v18q0 5-5 5H6q-5 0-5-5Z"/><path fill="#fff" opacity=".67" d="M4 14q0-3 3-3h29q4 0 4 3v13H4z"/><rect x="1" y="13" width="42" height="23" rx="4"/><rect fill="#fff" opacity=".19" x="1" y="13" width="42" height="23" rx="4"/></svg>';
  open.append(el("span", "ellipsis", f.name));
  open.title = f.path;
  card.append(open);
  if (f.starred) card.append(favorite(f));
  card.append(more(f));
  return card;
}
function fileRow(f) {
  const row = el("div", grid ? "tile" : "fileRow"),
    open = button("", "", () => openFile(f), "plain fileName");
  const label = el("span", "ellipsis", f.name);
  open.title = f.path;
  if (query || section !== "files") label.append(el("small", "", parent(f.path) || "All files"));
  else if (grid || innerWidth < 590) label.append(el("small", "", size(f.size)));
  open.append(fileIcon(f), label);
  row.append(open);
  if (!grid) {
    row.append(
      el(
        "span",
        "fileDate",
        new Date(f.modified * 1000).toLocaleDateString(undefined, {
          day: "numeric",
          month: "short",
          year: "numeric",
        }),
      ),
      el("span", "fileSize", size(f.size)),
    );
  }
  const actions = el("div", "row");
  actions.append(favorite(f), more(f));
  row.append(actions);
  return row;
}
function render() {
  for (const mode of ["grid", "list"])
    $(mode).setAttribute("aria-pressed", String(grid === (mode === "grid")));
  if (!entries || !ready) return;
  const sorted = entries.slice();
  if (sortBy !== "activity")
    sorted.sort((a, b) => {
      const diff =
        sortBy === "name"
          ? a.name.localeCompare(b.name, undefined, { numeric: true })
          : a[sortBy] - b[sortBy];
      return reverse ? -diff : diff;
    });
  $("sort").querySelector("span").textContent = {
    name: "Name",
    modified: "Modified",
    size: "Size",
    activity: "Latest",
  }[sortBy];
  const folders = sorted.filter((f) => f.kind === "folder");
  const files = sorted.filter((f) => f.kind === "file");
  $("folders").hidden = !folders.length;
  $("nFolders").textContent = folders.length;
  $("nFiles").textContent = files.length;
  $("cards").replaceChildren(...folders.map(folderCard));
  $("files").hidden = !!folders.length && !files.length && (query !== "" || section !== "files");
  $("items").replaceChildren();
  if (files.length) {
    const group = el("div", grid ? "tiles" : "table");
    if (!grid) {
      const head = el("div", "fileRow head");
      head.append(
        el("span", "", "Name"),
        el("span", "fileDate", "Last modified"),
        el("span", "fileSize", "Size"),
      );
      group.append(head);
    }
    group.append(...files.map(fileRow));
    $("items").append(group);
    return;
  }
  const empty = el("div", "empty");
  const mark = el("span", "medallion");
  mark.append(
    glyph(
      query
        ? "search"
        : { files: "cloud-upload", recent: "clock-3", starred: "star", scans: "scan-line" }[
            section
          ],
    ),
  );
  const [title, caption] = query
    ? ["No results", "Try another name or check the spelling."]
    : {
        files: canWrite()
          ? ["Drop files here to upload", ""]
          : ["No files here", "This folder has no files yet."],
        recent: ["No recent files", "Files you upload or open will appear here."],
        starred: ["No starred files", "Star a file or folder for quick access."],
        scans: ["No scans yet", "Documents you save with Smart Scan will appear here."],
      }[section];
  empty.append(mark, el("strong", "", title));
  if (caption) empty.append(el("span", "", caption));
  else {
    const details = el("span", "", "or ");
    details.append(
      button("browse files", "", chooseUpload, "link"),
      " on your device",
    );
    empty.append(details);
  }
  if (!query && section === "scans" && canScan())
    empty.append(button("Start scan", "scan-line", () => scan(), "primary"));
  $("items").append(empty);
}

function crumbs() {
  const box = $("breadcrumbs");
  box.replaceChildren();
  let sub = "";
  function add(name, dest) {
    box.append(
      button(name, "", () => navigate("files", dest)),
      glyph("chevron-right"),
    );
  }
  if (section === "files" && path) {
    add(labels.files, "");
    for (const name of path.split("/").slice(0, -1)) {
      sub = join(sub, name);
      add(name, sub);
    }
  }
  let title = path.split("/").pop() || labels[section];
  if (query) {
    add(title, path);
    title = "Search results";
  }
  box.append(el("h1", "", title));
  box.scrollLeft = box.scrollWidth;
  document.title = title + (locationLabel() ? " · " + drive.label : "") + " · filebrowser";
}
function setUsage(usage) {
  const meter = document.querySelector(".storage progress");
  const known = usage?.total > 0 && Number.isFinite(usage.used);
  meter.hidden = !known;
  if (!known) {
    $("percent").textContent = "";
    $("disk").textContent = "Usage unavailable";
    return;
  }
  const percent = Math.round((usage.used * 100) / usage.total);
  $("percent").textContent = percent + "%";
  meter.value = percent;
  $("disk").textContent = size(usage.used) + " of " + size(usage.total) + " used";
}

function updateActions() {
  $("workspace").classList.toggle("readonly", !canWrite());
  $("sideScan").hidden = !canScan();
  $("banner").hidden = !!(section !== "files" || query || path || !canScan());
}

function loadError(message) {
  setUsage(null);
  const notice = $("notice");
  notice.className = "";
  const error = el("div", "empty locationError");
  const mark = el("span", "medallion");
  mark.append(glyph("circle-alert"));
  const actions = el("div", "row");
  actions.append(button("Retry", "refresh-cw", load, ""));
  if (multiple()) actions.append(button("Change location", "network", chooseLocation, ""));
  error.append(mark, el("strong", "", "Couldn’t load files"), el("span", "", message), actions);
  notice.replaceChildren(error);
}

async function load() {
  const id = ++listing;
  const notice = $("notice");
  notice.className = "";
  notice.replaceChildren();
  // Never leave clickable entries from the previous directory while waiting.
  $("menu").hidePopover();
  entries = null;
  $("items").replaceChildren();
  $("cards").replaceChildren();
  $("files").hidden = $("folders").hidden = true;
  document
    .querySelectorAll("[data-section]")
    .forEach((b) => b.classList.toggle("active", section === b.dataset.section));
  crumbs();
  const waiting = setTimeout(() => {
    if (id !== listing) return;
    notice.className = "loading";
    notice.replaceChildren(glyph("loader-circle"), "Loading files…");
  }, 350);
  try {
    const data = await getFiles({ path, q: query, section });
    if (id !== listing) return;
    entries = data.entries;
    setUsage(data.usage);
    notice.className = "";
    notice.textContent = data.truncated
      ? "Showing partial results. Narrow your search or open a subfolder."
      : "";
    ready = true;
    updateActions();
    render();
  } catch (e) {
    if (id !== listing) return;
    ready = false;
    updateActions();
    loadError(e.message);
  } finally {
    clearTimeout(waiting);
  }
}
function sidebar(open) {
  $("sidebar").classList.toggle("open", open);
  $("shade").hidden = !open;
}
function viewState() {
  return { section, path, query, locationId: drive.id };
}

function navigate(to = "files", dest = "", historyEntry = true, locationId = drive?.id, text = "") {
  sidebar(false);
  clearTimeout(searchTimer);
  if (drive?.id !== locationId) {
    const next = user.locations.find((item) => item.id === locationId);
    if (!next) {
      if (!drive) throw new Error("The requested storage location is unavailable.");
      history.replaceState(viewState(), "", "/");
      toast("This location is no longer available.");
      return;
    }
    drive = { ...next };
    ready = false;
    $("drop").hidden = true;
    setUsage(null);
    showLocation();
  }
  section = to;
  path = dest;
  $("search").value = query = text;
  sortBy = to === "files" ? "name" : "activity";
  reverse = false;
  updateActions();
  if (historyEntry) history.pushState(viewState(), "", "/");
  else history.replaceState(viewState(), "", "/");
  window.scrollTo(0, 0);
  return load();
}

let uploading = false;
let pickerTarget, dropTarget;
const uploadTarget = () => ({ scope: drive, dest: path });
function chooseUpload() {
  if (!canWrite()) return;
  pickerTarget = uploadTarget();
  $("uploader").click();
}
async function upload(fileList, { scope, dest } = uploadTarget()) {
  const files = Array.from(fileList);
  $("uploader").value = "";
  if (!files.length) return;
  if (!canWrite(scope) || path !== dest) return toast("The folder changed. Select the files again.");
  if (uploading) return toast("Wait for the current upload to finish.");
  uploading = true;
  const failures = [];
  const context = locationLabel() ? " · " + scope.label : "";
  try {
    for (const [i, f] of files.entries()) {
      toast("Uploading " + (i + 1) + " of " + files.length + context + " · " + f.name, true);
      try {
        if (f.size > user.maxUpload) throw new Error("Maximum size is " + size(user.maxUpload));
        const url = locationURL("/api/upload?" + new URLSearchParams({ path: join(dest, f.name) }), scope);
        await api(url, { body: f });
      } catch (e) {
        failures.push(f.name + ": " + e.message);
      }
    }
    if (drive === scope && path === dest) {
      if (section !== "files" || query) await navigate("files", dest);
      else await load();
    }
    const summary = failures.length
      ? failures.length + " failed · " + failures[0]
      : files.length === 1
        ? "Uploaded " + files[0].name
        : files.length + " files uploaded";
    toast(summary + context);
  } finally {
    uploading = false;
  }
}
$("sort").onclick = (e) => {
  const sorts = [
    ["name", "Name", "arrow-up"],
    ["modified", "Last modified", "clock-3"],
    ["size", "Size", "arrow-down"],
  ];
  if (section !== "files") sorts.unshift(["activity", "Latest activity", "history"]);
  showMenu(
    e.currentTarget,
    sorts.map(([key, label, g]) => [
      label,
      sortBy === key ? (reverse ? "arrow-down" : "arrow-up") : g,
      () => {
        reverse = key === "activity" ? false : sortBy === key ? !reverse : key !== "name";
        sortBy = key;
        render();
      },
    ]),
  );
};
$("shade").onclick = () => sidebar(false);
$("burger").onclick = () => sidebar(true);
$("refresh").onclick = () => load();
$("upload").onclick = chooseUpload;
$("uploader").onchange = (e) => {
  upload(e.target.files, pickerTarget);
  pickerTarget = undefined;
};
$("uploader").oncancel = () => (pickerTarget = undefined);
$("mkdir").onclick = () => newFolder(path, () => navigate("files", path));
$("sideScan").onclick = $("startScan").onclick = () => {
  sidebar(false);
  scan();
};
async function manageUsers() {
  if (!user?.admin) return;
  sidebar(false);
  try {
    const { showUsers } = await import("./users.js");
    if (document.querySelector("dialog[open]")) return;
    showUsers({ api, post, modal, button, el, glyph, chooseFolder });
  } catch (error) {
    toast(error.message);
  }
}
$("manageUsers").onclick = manageUsers;
$("checkAccess").onclick = () => location.reload();
$("account").onclick = (e) =>
  showMenu(e.currentTarget, [
    user.admin && ["Users", "users", manageUsers],
    user.local && [
      "Change password",
      "key-round",
      () =>
        edit(
          "Change password",
          [
            ["Current password", "", "password", "current-password"],
            ["New password · 15 characters or more", "", "password", "new-password"],
            ["Confirm password", "", "password", "new-password"],
          ],
          "Save password",
          async (password, newPassword, confirm) => {
            if (newPassword !== confirm) throw new Error("The passwords don’t match.");
            await post("password", { password, newPassword });
            user = await (await api("/api/session")).json();
            toast("Password changed. Your other sessions ended.");
          },
        ),
    ],
    [
      "Sign out",
      "log-out",
      async () => {
        const { url } = await post("logout");
        location.replace(url);
      },
    ],
  ]);
document
  .querySelectorAll("[data-section]")
  .forEach((b) => (b.onclick = () => navigate(b.dataset.section)));
for (const mode of ["grid", "list"])
  $(mode).onclick = () => {
    grid = mode === "grid";
    preferences.set("display", mode);
    render();
  };
$("search").oninput = (e) => {
  const text = e.target.value.trim();
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    const enteringSearch = !query && text;
    if (section !== "files") {
      section = "files";
      sortBy = "name";
      reverse = false;
    }
    query = text;
    if (enteringSearch) history.pushState(viewState(), "", "/");
    else history.replaceState(viewState(), "", "/");
    load();
  }, 240);
};
window.addEventListener("pageshow", (e) => {
  if (e.persisted) location.reload();
});
window.onpopstate = (e) => {
  if (!user?.csrf || !drive) return;
  if (document.querySelector("dialog[open]")) {
    history.pushState(viewState(), "", "/");
    return;
  }
  const state = e.state;
  if (state?.locationId)
    navigate(state.section, state.path, false, state.locationId, state.query);
};
document.addEventListener("keydown", (e) => {
  if (!user?.csrf || document.querySelector("dialog[open]")) return;
  if (e.key === "Escape") sidebar(false);
  if (drive && e.key === "/" && e.target !== $("search") && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    $("search").focus();
  }
});
for (const type of ["dragover", "drop", "dragleave", "dragend"])
  window.addEventListener(type, (e) => {
    if (document.querySelector("dialog[open]")) return;
    e.preventDefault();
    if (type === "dragover" && e.dataTransfer.types.includes("Files")) {
      if (!canWrite()) return;
      dropTarget ??= uploadTarget();
      $("drop").hidden = false;
      return;
    }
    if (type === "dragleave" && e.relatedTarget) return;
    $("drop").hidden = true;
    if (type === "drop" && canWrite()) upload(e.dataTransfer.files, dropTarget);
    dropTarget = undefined;
  });

$("reveal").onclick = (e) => {
  const input = $("credentials").elements.password;
  const hide = input.type === "text";
  input.type = hide ? "password" : "text";
  e.currentTarget.replaceChildren(glyph(hide ? "eye" : "eye-off"));
  e.currentTarget.setAttribute("aria-label", hide ? "Show password" : "Hide password");
};
$("credentials").onsubmit = async (e) => {
  e.preventDefault();
  const form = e.target,
    b = form.querySelector(".primary");
  b.disabled = true;
  $("loginError").textContent = "";
  try {
    await post("login", Object.fromEntries(new FormData(form)));
    form.reset();
    await boot();
  } catch (err) {
    $("loginError").textContent = err.message;
  } finally {
    b.disabled = false;
  }
};
async function boot() {
  user = await (await api("/api/session")).json();
  const failed = location.search.includes("signin=failed");
  history.replaceState(null, "", "/");
  if (!user.csrf) {
    $("login").hidden = false;
    $("credentials").hidden = user.mode === "oidc";
    $("oidc").hidden = user.mode === "local";
    $("or").hidden = user.mode !== "both";
    if (failed)
      $("loginError").textContent =
        "OpenID sign-in failed. Check your access with the administrator.";
    return;
  }
  $("login").hidden = true;
  $("workspace").hidden = false;
  $("username").textContent = user.name;
  $("avatar").textContent = ([...user.name][0] || "?").toUpperCase();
  const first = user.locations[0];
  $("accountType").textContent = user.admin
    ? "Administrator"
    : (user.local ? "Local account" : "OpenID") + (first && !user.write ? " · Read only" : "");
  $("manageUsers").hidden = !user.admin;
  $("workspace").classList.toggle("noLocations", !first);
  $("noAccess").hidden = !!first;
  $("registeredAccount").hidden = !!first || user.local || user.admin;
  if (!first) {
    ready = false;
    drive = undefined;
    updateActions();
    return;
  }
  await navigate("files", "", false, first.id);
}
boot().catch((e) => toast(e.message, true));
