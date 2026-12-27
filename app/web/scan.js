const MiB = 1024 * 1024;
const fullPage = () => [
  [0, 0],
  [1, 0],
  [1, 1],
  [0, 1],
];
const isFullPage = (corners) =>
  fullPage().every(([x, y], i) => corners[i][0] === x && corners[i][1] === y);

function defaultName() {
  const now = new Date();
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000);
  return "Scan " + local.toISOString().slice(0, 19).replace("T", " ").replaceAll(":", ".");
}

// Only fixed markup and the app's trusted icon sprite are interpolated here.
function markup(icon) {
  const tool = (id, label, glyph, text = "") => `
    <button data-tool="${id}" class="plain" title="${label}" aria-label="${label}">
      ${icon(glyph)}${text}
    </button>`;
  return `
    <div class="scan-header">
      <span class="scan-badge">${icon("scan-line")}</span>
      <h2 id="scan-title">Smart Scan</h2>
      ${tool("close", "Close Smart Scan", "x")}
    </div>
    <div class="scan-body">
      <section class="scan-work" aria-label="Scan editor">
        <input type="file" hidden accept="image/jpeg,image/png,image/webp" multiple>
        <input type="file" hidden accept="image/jpeg,image/png,image/webp" capture="environment">
        <div class="scan-empty">
          <div class="scan-illustration" aria-hidden="true">
            <span></span><i></i><b></b>
          </div>
          <strong>Add your first page</strong>
          <p>Keep all four corners in view. Smart Scan will crop and straighten the paper.</p>
          <div class="scan-actions">
            <button class="primary" data-tool="choose" autofocus>${icon("images")}Choose photos</button>
            <button data-tool="camera">${icon("camera")}Take photo</button>
          </div>
          <small>JPEG, PNG or WebP · Up to 16 MiB per photo</small>
        </div>
        <div class="scan-editor" hidden>
          <div>
            <div class="scan-toolbar">
              <div class="scan-segment">
                ${tool("preview", "Preview", "eye", "Preview")}
                ${tool("crop", "Adjust crop", "crop", "Crop")}
              </div>
              <div class="scan-edit-actions">
                ${tool("rotate", "Rotate clockwise", "rotate-cw", "Rotate")}
                ${tool("auto", "Restore detected edges", "scan", "Auto")}
                ${tool("reset", "Use full photo", "maximize")}
              </div>
            </div>
            <p class="scan-crop-note" role="status" hidden>Paper edges unclear. Use Crop to adjust the corners.</p>
          </div>
          <div class="scan-stage">
            <div class="scan-frame">
              <img alt="Current page" draggable="false">
              <div class="scan-overlay" hidden>
                <svg viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true">
                  <path fill-rule="evenodd"></path>
                  <polygon vector-effect="non-scaling-stroke"></polygon>
                </svg>
              </div>
            </div>
          </div>
          <div class="scan-tools">
            <div class="scan-filters scan-segment" aria-label="Page filter">
              <button class="plain" data-mode="original">Original</button>
              <button class="plain" data-mode="color">Color</button>
              <button class="plain" data-mode="gray">Gray</button>
              <button class="plain" data-mode="mono">B&amp;W</button>
            </div>
            <span hidden>Drag the corners or use the arrow keys to adjust.</span>
          </div>
          <div class="scan-pages">
            <div class="scan-page-list" aria-label="Pages"></div>
            ${tool("more", "Add pages", "plus")}
            ${tool("capture", "Take another photo", "camera")}
            <div class="scan-order">
              ${tool("left", "Move page earlier", "chevron-left")}
              ${tool("right", "Move page later", "chevron-right")}
              ${tool("remove", "Remove current page", "trash-2")}
            </div>
          </div>
        </div>
        <div class="scan-camera" hidden>
          <video muted playsinline autoplay></video>
          <div class="scan-actions">
            <button data-tool="back">Back</button>
            <button class="primary" data-tool="snap">${icon("camera")}Capture</button>
          </div>
        </div>
      </section>
      <section class="scan-options" aria-label="Export options">
        <div>
          <span id="scan-location-label">Save to</span>
          <button class="scan-choice" data-tool="location" aria-haspopup="dialog" aria-labelledby="scan-location-label scan-location">
            ${icon("hard-drive")}<bdi id="scan-location"></bdi>${icon("chevrons-up-down")}
          </button>
        </div>
        <div>
          <span id="scan-destination">Folder</span>
          <button class="scan-choice" data-tool="destination" aria-haspopup="dialog" aria-labelledby="scan-destination scan-folder">
            ${icon("folder")}<bdi id="scan-folder"></bdi>${icon("chevron-right")}
          </button>
        </div>
        <div>
          <label for="scan-name">File name</label>
          <div class="scan-filename"><input id="scan-name" autocomplete="off" maxlength="251"><span>.pdf</span></div>
        </div>
        <div>
          <span id="scan-format">File format</span>
          <div class="scan-segment" role="group" aria-labelledby="scan-format">
            <button class="plain" data-tool="pdf">PDF</button>
            <button class="plain" data-tool="jpeg">JPEG</button>
          </div>
          <small class="scan-multipage" hidden>Multiple pages require PDF.</small>
        </div>
        <label class="scan-ocr">
          <span>Searchable PDF<small>Recognize printed English text</small></span>
          <input type="checkbox" role="switch" checked>
        </label>
        <p class="scan-private">${icon("shield-check")}Photos are processed on this server.</p>
      </section>
    </div>
    <div class="scan-alert" role="alert" hidden></div>
    <div class="scan-footer">
      <span class="scan-count" role="status"></span>
      <button data-tool="keep" hidden>Keep editing</button>
      <button data-tool="cancel">Cancel</button>
      <button class="primary" data-tool="save" disabled>${icon("check")}<span>Save PDF</span></button>
    </div>`;
}

export async function startScan({
  path, target, api, chooseLocation, chooseFolder, done, icon, locationIcon, initial,
}) {
  const dialog = document.createElement("dialog");
  dialog.className = "scan-dialog";
  dialog.setAttribute("aria-labelledby", "scan-title");
  dialog.innerHTML = markup(icon);
  document.body.append(dialog);
  const $ = (selector) => dialog.querySelector(selector);
  const tool = (id) => $(`[data-tool="${id}"]`);
  tool("location").disabled = !chooseLocation;
  const frame = $(".scan-frame");
  const overlay = $(".scan-overlay");
  const image = $(".scan-frame img");
  const stage = $(".scan-stage");
  const video = $("video");
  const pages = [];
  const current = () => pages[index];
  const bytes = () => pages.reduce((n, page) => n + page.file.size, 0);
  const nameInput = $("#scan-name");
  const ocr = $(".scan-ocr input");
  const counter = $(".scan-count");
  const alert = $(".scan-alert");
  let index = 0;
  let folder = path;
  let format = "pdf";
  let cropping = false;
  let busy = false;
  let saving = false;
  let stream = null;
  let discarded = false;
  nameInput.value = initial?.name?.replace(/\.[^.]+$/, "") || defaultName();

  function warn(message = "") {
    alert.hidden = !message;
    alert.textContent = message;
  }

  function release(page) {
    URL.revokeObjectURL(page.source);
    if (page.preview) URL.revokeObjectURL(page.preview);
  }

  function stopCamera() {
    stream?.getTracks().forEach((track) => track.stop());
    stream = null;
    video.srcObject = null;
  }

  function close() {
    if (saving) return;
    if (stream) {
      stopCamera();
      refresh();
      return;
    }
    if (pages.length && !discarded) {
      discarded = true;
      warn("Discard the unsaved pages?");
      tool("cancel").textContent = "Discard";
      tool("save").hidden = true;
      tool("keep").hidden = false;
      tool("keep").focus();
      return;
    }
    dialog.close();
  }

  function resetDiscard() {
    if (!discarded) return;
    discarded = false;
    tool("cancel").textContent = "Cancel";
    tool("save").hidden = false;
    tool("keep").hidden = true;
    warn();
  }

  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    if (discarded) resetDiscard();
    else close();
  });
  dialog.addEventListener(
    "close",
    () => {
      observer.disconnect();
      stopCamera();
      pages.forEach(release);
      dialog.remove();
    },
    { once: true },
  );
  tool("close").onclick = tool("cancel").onclick = close;
  tool("keep").onclick = resetDiscard;
  $(".scan-body").addEventListener("pointerdown", resetDiscard);
  $(".scan-body").addEventListener("focusin", resetDiscard);

  function updateExport() {
    if (pages.length > 1) format = "pdf";
    const pdf = format === "pdf";
    tool("pdf").setAttribute("aria-pressed", pdf);
    tool("jpeg").setAttribute("aria-pressed", !pdf);
    tool("jpeg").disabled = pages.length > 1;
    $(".scan-multipage").hidden = pages.length < 2;
    $(".scan-ocr").hidden = !pdf;
    $(".scan-filename span").textContent = pdf ? ".pdf" : ".jpg";
    tool("location").querySelector("use").setAttribute("href", "/web/icons.svg#" + locationIcon(target));
    $("#scan-location").textContent = target.label;
    tool("location").title = target.label;
    $("#scan-folder").textContent = folder || "Root folder";
    tool("destination").title = target.label + (folder ? " / " + folder : "");
    tool("save").querySelector("span").textContent = pdf ? "Save PDF" : "Save JPEG";
    tool("save").disabled = !pages.length || !!stream || busy;
    tool("close").disabled = tool("cancel").disabled = saving;
    if (!busy) {
      const size =
        bytes() < MiB / 10
          ? Math.ceil(bytes() / 1024) + " KiB"
          : (bytes() / MiB).toFixed(1) + " MiB";
      counter.textContent = pages.length
        ? `${pages.length} page${pages.length === 1 ? "" : "s"} · ${size}`
        : "Up to 12 pages";
    }
  }

  function refresh() {
    const page = current();
    $(".scan-empty").hidden = !!page || !!stream;
    $(".scan-editor").hidden = !page || !!stream;
    $(".scan-camera").hidden = !stream;
    updateExport();
    if (!page) return;
    overlay.hidden = !cropping;
    tool("crop").setAttribute("aria-pressed", cropping);
    tool("preview").setAttribute("aria-pressed", !cropping);
    tool("rotate").hidden = cropping;
    tool("auto").hidden = tool("reset").hidden = !cropping;
    const fallback = isFullPage(page.detected);
    tool("auto").disabled = fallback;
    $(".scan-crop-note").hidden = cropping || !fallback || !isFullPage(page.corners);
    $(".scan-filters").hidden = cropping;
    $(".scan-tools span").hidden = !cropping;
    dialog.querySelectorAll("[data-mode]").forEach((button) => {
      button.setAttribute("aria-pressed", page.mode === button.dataset.mode);
    });
    tool("left").disabled = !index;
    tool("right").disabled = index === pages.length - 1;
    tool("more").disabled = tool("capture").disabled = pages.length >= 12;
    const list = $(".scan-page-list");
    list.replaceChildren(
      ...pages.map((_, n) => {
        const button = document.createElement("button");
        button.className = "plain";
        button.textContent = String(n + 1);
        button.setAttribute("aria-label", "Page " + (n + 1));
        button.setAttribute("aria-pressed", index === n);
        button.onclick = () => {
          if (index === n) return;
          index = n;
          preview();
        };
        return button;
      }),
    );
    list.children[index].scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  function progress(text) {
    counter.replaceChildren();
    counter.insertAdjacentHTML("afterbegin", icon("loader-circle"));
    counter.append(text);
  }

  // Serialize requests to the single image worker and freeze edits during a save.
  async function run(text, operation, commit = false) {
    if (busy || !dialog.open) return;
    const previous = document.activeElement;
    resetDiscard();
    busy = true;
    saving = commit;
    warn();
    progress(text);
    $(".scan-body").inert = true;
    updateExport();
    try {
      await operation();
    } catch (error) {
      if (dialog.open) warn(error.message || "Please try again.");
    } finally {
      saving = busy = false;
      $(".scan-body").inert = false;
      updateExport();
      if (dialog.open && !discarded && previous?.isConnected && previous.closest(".scan-body")) {
        previous.focus({ preventScroll: true });
      }
    }
  }

  function fit() {
    if (!image.naturalWidth || !stage.clientWidth) return;
    const scale = Math.min(
      (stage.clientWidth - 46) / image.naturalWidth,
      (stage.clientHeight - 46) / image.naturalHeight,
    );
    frame.style.width = Math.round(image.naturalWidth * scale) + "px";
    frame.style.height = Math.round(image.naturalHeight * scale) + "px";
  }
  const observer = new ResizeObserver(fit);
  observer.observe(stage);
  image.onload = fit;

  function drawCorners() {
    const corners = current().corners;
    const coords = corners.map(([x, y]) => `${x * 1000},${y * 1000}`).join(" ");
    $(".scan-overlay polygon").setAttribute("points", coords);
    $(".scan-overlay path").setAttribute("d", `M0 0 H1000 V1000 H0 Z M${coords} Z`);
    overlay.querySelectorAll("button").forEach((handle, n) => {
      const [x, y] = corners[n];
      handle.style.left = x * 100 + "%";
      handle.style.top = y * 100 + "%";
      handle.title = `${Math.round(x * 100)}%, ${Math.round(y * 100)}%`;
    });
  }

  ["Top left", "Top right", "Bottom right", "Bottom left"].forEach((label, n) => {
    const handle = document.createElement("button");
    handle.className = "scan-handle";
    handle.setAttribute("aria-label", label + " crop corner");
    overlay.append(handle);
    const place = (x, y) => {
      current().corners[n] = [x, y].map((value) => Math.max(0, Math.min(1, value)));
      drawCorners();
    };
    handle.onpointerdown = (event) => handle.setPointerCapture(event.pointerId);
    handle.onpointermove = (event) => {
      if (!handle.hasPointerCapture(event.pointerId)) return;
      const rect = frame.getBoundingClientRect();
      place((event.clientX - rect.left) / rect.width, (event.clientY - rect.top) / rect.height);
    };
    handle.onkeydown = (event) => {
      const deltas = {
        ArrowLeft: [-1, 0],
        ArrowRight: [1, 0],
        ArrowUp: [0, -1],
        ArrowDown: [0, 1],
      };
      const delta = deltas[event.key];
      if (!delta) return;
      event.preventDefault();
      const [x, y] = current().corners[n];
      const step = event.shiftKey ? 0.025 : 0.005;
      place(x + step * delta[0], y + step * delta[1]);
    };
  });

  function edit() {
    cropping = true;
    image.src = current().source;
    drawCorners();
    refresh();
  }

  const options = (page) => ({ corners: page.corners, rotation: page.rotation, mode: page.mode });
  const post = (action, body, settings = {}) =>
    api(
      "/api/scan/" + action,
      { method: "POST", body, headers: { "X-Scan-Options": JSON.stringify(settings) } },
      target,
    );

  async function showPreview() {
    const page = current();
    const key = JSON.stringify(options(page));
    if (key !== page.key) {
      progress("Preparing preview…");
      try {
        const blob = await (await post("render", page.file, options(page))).blob();
        if (!dialog.open) return;
        if (page.preview) URL.revokeObjectURL(page.preview);
        page.preview = URL.createObjectURL(blob);
        page.key = key;
      } catch (error) {
        if (dialog.open) edit();
        throw error;
      }
    }
    cropping = false;
    image.src = page.preview;
    refresh();
  }

  const preview = () => run("Preparing preview…", showPreview);
  tool("preview").onclick = preview;
  tool("crop").onclick = edit;
  tool("auto").onclick = () => {
    current().corners = structuredClone(current().detected);
    drawCorners();
  };
  tool("reset").onclick = () => {
    current().corners = fullPage();
    drawCorners();
  };
  tool("rotate").onclick = () => {
    current().rotation = (current().rotation + 90) % 360;
    preview();
  };
  dialog.querySelectorAll("[data-mode]").forEach((button) => {
    button.onclick = () => {
      current().mode = button.dataset.mode;
      preview();
    };
  });

  function move(delta) {
    const page = pages.splice(index, 1)[0];
    index += delta;
    pages.splice(index, 0, page);
    refresh();
  }
  tool("left").onclick = () => move(-1);
  tool("right").onclick = () => move(1);
  tool("remove").onclick = () => {
    release(pages.splice(index, 1)[0]);
    index = Math.max(0, Math.min(index, pages.length - 1));
    image.removeAttribute("src");
    if (pages.length) preview();
    else refresh();
  };

  async function add(files) {
    if (!files.length) return;
    if (pages.length + files.length > 12) throw new Error("Add up to 12 pages.");
    if (files.some((file) => file.size > 16 * MiB))
      throw new Error("Select photos up to 16 MiB each.");
    if (files.reduce((total, file) => total + file.size, bytes()) > 64 * MiB) {
      throw new Error("Choose up to 64 MiB of photos in total.");
    }
    const staged = [];
    for (const file of files) {
      progress(`Finding edges · ${staged.length + 1} of ${files.length}`);
      const detected = await (await post("detect", file)).json();
      if (!dialog.open) return;
      staged.push({
        file,
        detected,
        corners: structuredClone(detected),
        rotation: 0,
        mode: "color",
      });
    }
    index = pages.length;
    for (const page of staged) pages.push({ ...page, source: URL.createObjectURL(page.file) });
    await showPreview();
  }
  const addFiles = (files) => run("Finding edges…", () => add(files));
  dialog.querySelectorAll('input[type="file"]').forEach((input) => {
    input.onchange = () => {
      const selection = Array.from(input.files);
      input.value = "";
      addFiles(selection);
    };
  });
  tool("choose").onclick = tool("more").onclick = () => $("input[multiple]").click();
  const work = $(".scan-work");
  dialog.ondragover = (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (!busy && !stream) work.classList.add("scan-drag");
  };
  dialog.ondragleave = (event) => {
    if (!dialog.contains(event.relatedTarget)) work.classList.remove("scan-drag");
  };
  dialog.ondrop = (event) => {
    event.preventDefault();
    event.stopPropagation();
    work.classList.remove("scan-drag");
    if (!stream) addFiles(Array.from(event.dataTransfer.files));
  };

  tool("camera").onclick = tool("capture").onclick = () => {
    if (matchMedia("(pointer: coarse)").matches || !navigator.mediaDevices?.getUserMedia) {
      $("input[capture]").click();
      return;
    }
    run("Opening camera…", async () => {
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: "environment" }, width: { ideal: 2560 } },
          audio: false,
        });
        if (!dialog.open) return stopCamera();
        video.srcObject = stream;
        refresh();
        await video.play();
      } catch {
        stopCamera();
        refresh();
        throw new Error("Camera unavailable. Allow camera access or choose a photo instead.");
      }
    });
  };
  tool("back").onclick = () => {
    stopCamera();
    refresh();
  };
  tool("snap").onclick = () =>
    run("Capturing…", async () => {
      const canvas = document.createElement("canvas");
      canvas.width = video.videoWidth;
      canvas.height = video.videoHeight;
      canvas.getContext("2d").drawImage(video, 0, 0);
      const photo = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.94));
      stopCamera();
      refresh();
      if (!photo) throw new Error("Could not capture this page. Try again.");
      await add([photo]);
    });

  tool("pdf").onclick = () => {
    format = "pdf";
    updateExport();
  };
  tool("jpeg").onclick = () => {
    format = "jpeg";
    updateExport();
  };
  tool("location").onclick = async () => {
    const next = await chooseLocation(target);
    if (!dialog.open || !next || next.id === target.id) return;
    target = next;
    folder = "";
    warn();
    updateExport();
  };
  tool("destination").onclick = async () => {
    try {
      const selection = await chooseFolder(folder, target);
      if (selection != null) {
        folder = selection;
        warn();
      }
      updateExport();
    } catch (error) {
      warn(error.message);
    }
  };

  tool("save").onclick = () =>
    run(
      "Saving scan…",
      async () => {
        const base = nameInput.value.trim().replace(/\.(pdf|jpe?g)$/i, "");
        if (!base || base.startsWith(".") || /[\\/]/.test(base)) {
          throw new Error("Use a file name without slashes or a leading dot.");
        }
        const pdf = format === "pdf";
        const name = base + (pdf ? ".pdf" : ".jpg");
        const savedPath = folder ? folder + "/" + name : name;
        const settings = {
          pages: pages.map((page) => ({ ...options(page), size: page.file.size })),
          ocr: pdf && ocr.checked,
        };
        if (settings.ocr) progress("Recognizing text…");
        const body = new Blob(
          pages.map((page) => page.file),
          { type: "application/octet-stream" },
        );
        await post(format + "?" + new URLSearchParams({ path: savedPath }), body, settings);
        dialog.close();
        await done(savedPath, target);
      },
      true,
    );

  refresh();
  dialog.showModal();
  if (initial) await addFiles([initial]);
}
