import { startScan } from "./scan.js";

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
const post = async (op, fields = {}) =>
  (
    await api("/api/" + op, {
      body: JSON.stringify(fields),
      headers: { "Content-Type": "application/json" },
    })
  ).json();
const fileURL = (file) => "/api/download?" + new URLSearchParams({ path: file.path });
const getFiles = async (params) => (await api("/api/files?" + new URLSearchParams(params))).json();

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
function newFolder(folder = path, after = load) {
  return edit("New folder", [["Folder name"]], "Create", async (name) => {
    await post("mkdir", { path: join(folder, name) });
    toast("Folder created");
    await after();
  });
}

function chooseFolder(start) {
  const { dialog, content, foot, error } = modal("Choose a folder");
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
      selected = here;
      dialog.close();
    },
    "primary",
  );
  const create = button("New folder", "folder-plus", () => newFolder(here, () => browse(here)), "");
  foot.append(create, accept);
  async function browse(folder) {
    const id = ++ticket;
    list.replaceChildren();
    create.disabled = accept.disabled = true;
    error.textContent = "";
    folderName.textContent = folder ? "All files / " + folder.split("/").join(" / ") : "All files";
    if (folder)
      list.append(button("Up one level", "arrow-left", () => browse(parent(folder)), "plain pick"));
    try {
      const data = await getFiles({ path: folder });
      if (id !== ticket) return;
      const folders = data.entries.filter((f) => f.kind === "folder");
      for (const item of folders) {
        const row = button("", "folder", () => browse(item.path), "plain pick");
        row.append(el("span", "ellipsis", item.name), el("span", "spacer"), glyph("chevron-right"));
        list.append(row);
      }
      if (!folders.length) list.append(el("small", "", "No subfolders"));
      if (data.truncated) error.textContent = "Some folders could not be listed.";
      here = folder;
      create.disabled = accept.disabled = false;
    } catch (e) {
      error.textContent = e.message;
    }
  }
  browse(start);
  dialog.showModal();
  return new Promise((resolve) => (dialog.onclose = () => resolve(selected)));
}

function scan(initial) {
  return startScan({
    path,
    api,
    chooseFolder,
    icon,
    initial,
    done: async (saved) => {
      await navigate("files", parent(saved));
      toast("Saved " + saved.split("/").pop());
    },
  });
}
function fileIcon(file) {
  const box = el("span", "fileGlyph");
  const name = file.name.toLowerCase();
  let type = "file-text";
  if (/\.(png|jpeg|jpg|webp|heic|gif)$/.test(name)) {
    type = "file-image";
    box.classList.add("pic");
  } else if (name.endsWith(".pdf")) box.classList.add("pdf");
  else if (/\.(zip|7z|tar|gz|rar)$/.test(name)) {
    type = "file-archive";
    box.classList.add("zip");
  } else if (/\.(mp3|wav|flac)$/.test(name)) type = "file-music";
  else if (/\.(mp4|mov|webm)$/.test(name)) type = "file-video";
  else if (/\.(csv|xls|xlsx)$/.test(name)) type = "file-spreadsheet";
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
async function preview(file) {
  const { dialog, content, foot, error } = modal(file.name, "preview");
  const dl = el("a", "button", "Download");
  dl.href = fileURL(file);
  dl.download = file.name;
  dl.prepend(glyph("download"));
  foot.append(dl);
  const info = el(
    "p",
    "",
    size(file.size) + " · " + new Date(file.modified * 1000).toLocaleString(),
  );
  content.append(info);
  dialog.showModal();
  try {
    if (picture(file)) {
      const image = await getImage(file);
      if (!dialog.open) return;
      const img = el("img");
      const address = URL.createObjectURL(image);
      dialog.addEventListener("close", () => URL.revokeObjectURL(address));
      img.alt = file.name;
      img.src = address;
      content.prepend(img);
      if (user.write)
        foot.prepend(
          button(
            "Smart Scan",
            "scan-line",
            () => {
              dialog.close();
              scan(image);
            },
            "primary",
          ),
        );
    } else if (/\.(txt|md|csv|log|json|tsv|xml|ya?ml)$/i.test(file.name) && file.size <= 524288) {
      content.prepend(el("pre", "", await (await api(fileURL(file))).text()));
    } else {
      content.prepend(fileIcon(file));
      content.append(el("p", "", "Download this file to view it on your device."));
    }
  } catch (e) {
    error.textContent = e.message;
  }
}
async function star(f) {
  await post("star", { path: f.path, starred: !f.starred });
  await load();
}
function fileMenu(anchor, f) {
  const folder = f.kind === "folder";
  const move = async (destination) => {
    await post("move", { path: f.path, destination });
    await load();
    toast("Moved to " + destination);
  };
  showMenu(anchor, [
    [folder ? "Open" : "View details", folder ? "folder-open" : "eye", () => openFile(f)],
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
    user.write &&
      !folder &&
      picture(f) && ["Smart Scan", "scan-line", async () => scan(await getImage(f))],
    [f.starred ? "Remove star" : "Add star", "star", () => star(f)],
    (section !== "files" || query) && [
      "Show in folder",
      "folder",
      () => navigate("files", parent(f.path)),
    ],
    user.write && [
      "Rename",
      "pencil",
      () =>
        edit("Rename", [[folder ? "Folder name" : "File name", f.name]], "Rename", (name) =>
          move(join(parent(f.path), name)),
        ),
    ],
    user.write && [
      "Move to…",
      "folder-input",
      async () => {
        const dest = await chooseFolder(parent(f.path));
        if (dest !== null) await move(join(dest, f.name));
      },
    ],
    user.write && [
      "Delete",
      "trash-2",
      () =>
        edit(
          "Delete " + (folder ? "folder" : "file") + "?",
          [],
          "Delete",
          async () => {
            await post("delete", { path: f.path });
            await load();
            toast("Deleted " + f.name);
          },
          folder
            ? "Remove “" + f.name + "”? Only empty folders can be deleted."
            : "“" + f.name + "” will move to private trash. A server administrator can recover it.",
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
  const sorted = entries.slice();
  if (sortBy !== "activity")
    sorted.sort((a, b) => {
      const diff =
        sortBy === "name"
          ? a.name.localeCompare(b.name, undefined, { numeric: true })
          : a[sortBy] - b[sortBy];
      return reverse ? -diff : diff;
    });
  for (const mode of ["grid", "list"])
    $(mode).setAttribute("aria-pressed", String(grid === (mode === "grid")));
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
        files: user.write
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
      button("browse files", "", () => $("uploader").click(), "link"),
      " on your device",
    );
    empty.append(details);
  }
  if (!query && section === "scans" && user.write)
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
  document.title = title + " · filebrowser";
}
async function load() {
  const id = ++listing;
  $("notice").textContent = "";
  $("banner").hidden = !!(section !== "files" || query || path || !user.write);
  document
    .querySelectorAll("[data-section]")
    .forEach((b) => b.classList.toggle("active", section === b.dataset.section));
  crumbs();
  try {
    const data = await getFiles({ path, q: query, section });
    if (id !== listing) return;
    entries = data.entries;
    const { total, used } = data.usage;
    const percent = Math.round((used * 100) / (total || 1));
    $("percent").textContent = percent + "%";
    document.querySelector("progress").value = percent;
    $("disk").textContent = size(used) + " of " + size(total) + " used";
    if (data.truncated)
      $("notice").textContent = "Showing partial results. Narrow your search or open a subfolder.";
    render();
  } catch (e) {
    if (id !== listing) return;
    $("notice").textContent = e.message;
    entries = [];
    $("files").hidden = $("folders").hidden = true;
  }
}
function sidebar(open) {
  $("sidebar").classList.toggle("open", open);
  $("shade").hidden = !open;
}
function navigate(to = "files", dest = "", historyEntry = true) {
  sidebar(false);
  clearTimeout(searchTimer);
  section = to;
  path = dest;
  $("search").value = query = "";
  sortBy = to === "files" ? "name" : "activity";
  reverse = false;
  if (historyEntry) history.pushState({ section, path }, "", "/");
  window.scrollTo(0, 0);
  return load();
}

let uploading = false;
async function upload(fileList) {
  const files = Array.from(fileList);
  $("uploader").value = "";
  if (!files.length || !user.write) return;
  if (uploading) return toast("Wait for the current upload to finish.");
  uploading = true;
  const dest = path;
  const failures = [];
  try {
    for (const [i, f] of files.entries()) {
      toast("Uploading " + (i + 1) + " of " + files.length + " · " + f.name, true);
      try {
        if (f.size > user.maxUpload) throw new Error("Maximum size is " + size(user.maxUpload));
        await api("/api/upload?" + new URLSearchParams({ path: join(dest, f.name) }), { body: f });
      } catch (e) {
        failures.push(f.name + ": " + e.message);
      }
    }
    if (path === dest && (section !== "files" || query)) await navigate("files", dest);
    else await load();
    toast(
      failures.length
        ? failures.length + " failed · " + failures[0]
        : files.length === 1
          ? "Uploaded " + files[0].name
          : files.length + " files uploaded",
    );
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
$("upload").onclick = () => $("uploader").click();
$("uploader").onchange = (e) => upload(e.target.files);
$("mkdir").onclick = () => newFolder(path, () => navigate("files", path));
$("sideScan").onclick = $("startScan").onclick = () => {
  sidebar(false);
  scan();
};
$("account").onclick = (e) =>
  showMenu(e.currentTarget, [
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
            toast("Password changed. Other local sessions ended.");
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
    if (section !== "files") {
      section = "files";
      sortBy = "name";
      reverse = false;
    }
    query = text;
    load();
  }, 240);
};
window.addEventListener("pageshow", (e) => {
  if (e.persisted) location.reload();
});
window.onpopstate = (e) => {
  if (user?.csrf) navigate(e.state?.section || "files", e.state?.path || "", false);
};
document.addEventListener("keydown", (e) => {
  if (!user?.csrf || document.querySelector("dialog[open]")) return;
  if (e.key === "Escape") sidebar(false);
  if (e.key === "/" && e.target !== $("search") && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    $("search").focus();
  }
});
for (const type of ["dragover", "drop", "dragleave", "dragend"])
  window.addEventListener(type, (e) => {
    if (document.querySelector("dialog[open]")) return;
    e.preventDefault();
    if (!user?.write) return;
    if (type === "dragover" && e.dataTransfer.types.includes("Files")) $("drop").hidden = false;
    else if (type === "dragleave" && e.relatedTarget) return;
    else $("drop").hidden = true;
    if (type === "drop") upload(e.dataTransfer.files);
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
  $("workspace").classList.toggle("readonly", !user.write);
  $("username").textContent = user.name;
  $("avatar").textContent = user.name[0].toUpperCase();
  $("accountType").textContent = user.local
    ? "Local account"
    : user.write
      ? "OpenID"
      : "OpenID · Read only";
  await navigate("files", "", false);
}
boot().catch((e) => toast(e.message, true));
