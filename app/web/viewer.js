import { showWorkbook } from "./workbook.js";

// Only passive image and media types go directly to a browser decoder.
// Documents arrive as rendered pixels or a grid of plain text.
const direct = /\.(mp4|m4v|mov|webm|mkv|ogv|mp3|wav|oga|ogg|opus|m4a|aac|flac|weba)$/i;
const blockSize = 32768;
export function viewerType(name) {
  if (/\.(png|jpe?g|jfif|gif|bmp|webp|avif|ico)$/i.test(name)) return "image";
  if (/\.(heic|heif|hif)$/i.test(name)) return "heic";
  if (/\.pdf$/i.test(name)) return "pdf";
  if (/\.docx?$/i.test(name)) return "word";
  if (/\.(xls|xlsx|xlsm)$/i.test(name)) return "sheet";
  if (/\.(mp4|mov|m4v|3gp|3g2|mkv|webm|avi|wmv|flv|mpg|mpeg|m2ts|mts|vob|ogv|hevc|h265|h264|mjpeg)$/i.test(name))
    return "video";
  if (/\.(mp3|aac|m4a|mp2|ac3|eac3|dts|wma|flac|wav|aiff?|ape|wv|amr|caf|ogg|oga|opus|weba)$/i.test(name))
    return "audio";
  return "bytes";
}

export function formatBlock(bytes, offset) {
  let start = 0;
  // The previous section includes up to three UTF-8 continuation bytes.
  while (offset && start < 3 && (bytes[start] & 0xc0) === 0x80) start++;
  const text = new TextDecoder().decode(bytes.subarray(start));
  if (!/[\x00-\x08\x0b\x0e-\x1f]/.test(text) && !text.includes("\ufffd")) {
    return { label: "Plain text", value: text };
  }
  const lines = [];
  bytes = bytes.subarray(0, blockSize);
  const hex = (n, width) => n.toString(16).padStart(width, "0");
  for (let i = 0; i < bytes.length; i += 16) {
    const row = Array.from(bytes.subarray(i, i + 16));
    const bits = row.map((v) => hex(v, 2)).join(" ").padEnd(47);
    const ascii = row.map((v) => (v >= 32 && v <= 126 ? String.fromCharCode(v) : ".")).join("");
    lines.push(hex(offset + i, 8) + "  " + bits + "  " + ascii);
  }
  return { label: "Binary · Hex view", value: lines.join("\n") };
}

function clock(seconds) {
  const minutes = Math.floor(seconds / 60);
  const pad = (value) => String(value).padStart(2, "0");
  const hours = Math.floor(minutes / 60);
  return (hours ? hours + ":" : "") + pad(minutes % 60) + ":" + pad(Math.floor(seconds % 60));
}

export function showContent({ file, url, dialog, content, error, api, el, button, glyph }) {
  const kind = viewerType(file.name);
  const controller = new AbortController();
  const { signal } = controller;
  const request = (op, params = {}) => api(url("view", { op, ...params }), { signal });
  const stage = el("div", "view-stage");
  const tools = el("div", "view-tools");
  const status = el("span", "view-status");
  status.setAttribute("role", "status");
  content.className = "view-content";
  content.append(stage, status, tools);
  dialog.dataset.view = kind;
  let address, media;
  function stop() {
    if (!media) return;
    media.onerror = media.onloadedmetadata = media.ontimeupdate = null;
    media.pause();
    media.removeAttribute("src");
    media.load();
    media = null;
  }
  dialog.addEventListener("close", () => {
    controller.abort();
    stop();
    if (address) URL.revokeObjectURL(address);
  }, { once: true });
  function message(text = "") {
    status.textContent = text;
    status.hidden = !text;
    error.replaceChildren();
  }
  function failed(reason) {
    if (!dialog.open) return;
    message();
    error.textContent = reason.message || "Preview unavailable.";
    error.append(button("View raw data", "", () => {
      stop();
      message();
      tools.replaceChildren();
      stage.replaceChildren();
      dialog.dataset.view = "bytes";
      pages("bytes");
    }, "plain"));
  }

  function pages(type) {
    let page = 1, count = 1, loading = false, zoom = 0;
    const paged = type === "pdf" || type === "word";
    const previous = button("Previous page", "chevron-left", () => load(page - 1), "plain square", true);
    const next = button("Next page", "chevron-right", () => load(page + 1), "plain square", true);
    const position = el("input");
    position.type = "number";
    position.min = 1;
    position.setAttribute("aria-label", paged ? "Page number" : "Section number");
    position.onchange = () => load(position.valueAsNumber);
    position.onkeydown = (event) => { if (event.key === "Enter") position.blur(); };
    const total = el("span");
    const nav = el("div", "view-nav");
    nav.hidden = true;
    nav.append(previous, position, total, next);
    const label = el("span", "view-label");
    tools.append(label, nav);
    const picture = el("img");
    picture.alt = file.name;
    const decrease = button("Zoom out", "", () => scale(zoom - 1), "plain square", true);
    decrease.textContent = "−";
    const reset = button("Fit", "maximize", () => scale(0));
    reset.title = "Fit to screen";
    const increase = button("Zoom in", "plus", () => scale(zoom + 1), "plain square", true);
    function scale(value) {
      zoom = Math.max(0, Math.min(5, value));
      picture.dataset.zoom = zoom;
      if (zoom && picture.naturalWidth) {
        const inset = paged ? 24 : 0;
        const fit = Math.min(
          picture.naturalWidth,
          stage.clientWidth - inset,
          (stage.clientHeight - inset) * picture.naturalWidth / picture.naturalHeight,
        );
        picture.width = Math.round(fit * [1, 1.5, 2, 3, 4, 5][zoom]);
      } else {
        picture.removeAttribute("width");
      }
      decrease.disabled = zoom === 0;
      increase.disabled = zoom === 5;
      stage.scrollTo(0, 0);
    }
    if (type !== "bytes") {
      const actions = el("div", "view-zoom");
      actions.append(decrease, reset, increase);
      tools.append(actions);
      picture.onclick = () => scale(zoom ? 0 : 1);
      scale(0);
    }
    const arrows = (event) => {
      if (!dialog.open || !nav.isConnected || event.target === position || count < 2 || loading || zoom) return;
      if (event.key === "ArrowLeft") previous.click();
      if (event.key === "ArrowRight") next.click();
    };
    document.addEventListener("keydown", arrows, { signal });
    async function load(number) {
      if (loading || !Number.isInteger(number) || number < 1 || number > count) {
        position.value = page;
        return;
      }
      loading = true;
      previous.disabled = next.disabled = position.disabled = true;
      message(paged ? "Opening page " + number + "…" : "Opening file…");
      try {
        let source;
        if (type === "image") {
          source = url("preview");
        } else {
          const response = await request(type, { page: number });
          count = Number(response.headers.get("X-Preview-Pages")) || 1;
          if (type === "bytes") {
            const data = new Uint8Array(await response.arrayBuffer());
            if (!dialog.open) return;
            const { label: name, value } = formatBlock(data, (number - 1) * blockSize);
            label.textContent = data.length ? name : "Empty file";
            const pre = el("pre", name.startsWith("Binary") ? "view-binary" : "", value || "This file is empty.");
            stage.replaceChildren(pre);
          } else {
            const blob = await response.blob();
            if (!dialog.open) return;
            if (address) URL.revokeObjectURL(address);
            source = address = URL.createObjectURL(blob);
          }
        }
        if (source) {
          picture.src = source;
          await picture.decode();
          if (!dialog.open) return;
          stage.replaceChildren(picture);
          scale(zoom);
          label.textContent = type === "word" ? "Word" : type === "pdf" ? "PDF" : "";
        }
        page = number;
        stage.scrollTo(0, 0);
        message();
      } catch (err) {
        if (type === "bytes") {
          message();
          error.textContent = err.message;
        } else {
          failed(err.name === "EncodingError" ? new Error("This image could not be displayed.") : err);
        }
      } finally {
        loading = false;
        position.disabled = false;
        position.max = count;
        position.value = page;
        total.textContent = "of " + count;
        previous.disabled = page <= 1;
        next.disabled = page >= count;
        nav.hidden = count <= 1;
      }
    }
    load(1);
  }

  async function playback() {
    const video = kind === "video";
    const native = direct.test(file.name);
    let info;
    message("Opening " + kind + "…");
    // Some browsers accept a QuickTime or MP4 container but only play the
    // audio track of HEVC movies. Check the actual codecs before playback.
    if (video || !native) {
      try {
        info = await (await request("info")).json();
      } catch (err) {
        if (!native) return failed(err);
      }
    }
    if (!dialog.open) return;
    const sample = el(kind);
    const hevc = info?.video === "hevc";
    const unsupported = (hevc && !sample.canPlayType('video/mp4; codecs="hvc1.1.6.L93.B0"')) ||
      (info?.video === "h264" && !sample.canPlayType('video/mp4; codecs="avc1.42E01E"'));
    const webm = !!sample.canPlayType('video/webm; codecs="vp8, opus"');
    let convertedOnce = false;
    function play(convert, start = 0, resume = false) {
      stop();
      message(convert ? "Preparing compatible playback…" : "Opening " + kind + "…");
      if (convert) convertedOnce = true;
      const player = media = el(kind);
      player.controls = true;
      player.playsInline = true;
      player.preload = "metadata";
      player.setAttribute("aria-label", file.name);
      stage.replaceChildren();
      if (!video) {
        const art = el("div", "view-album");
        art.append(glyph("file-music"));
        stage.append(art, el("strong", "view-track", file.name));
      }
      stage.append(player);
      const label = el("span", "view-label", convert ? "Compatible playback" : "Original");
      tools.replaceChildren(label);
      if (native) {
        const change = button(convert ? "Play original" : "Compatibility mode", "refresh-cw", () => {
          const at = start + (player.currentTime || 0);
          play(!convert, at, !player.paused);
        });
        tools.append(change);
      }
      if (convert && info?.duration > 1) {
        // A live conversion has no byte offsets. Seeking starts the encoder
        // at the requested time using the original, seekable descriptor.
        const seek = el("input");
        seek.type = "range";
        seek.min = 0;
        seek.max = Math.ceil(info.duration) - 1;
        seek.value = start;
        seek.setAttribute("aria-label", "Seek in original file");
        const time = el("span", "view-time");
        const show = (pos) => { time.textContent = clock(pos) + " / " + clock(info.duration); };
        show(start);
        let editing = false;
        seek.oninput = () => { editing = true; show(seek.valueAsNumber); };
        seek.onchange = () => play(true, seek.valueAsNumber, !player.paused);
        player.ontimeupdate = () => {
          if (!editing) {
            seek.value = start + player.currentTime;
            show(start + player.currentTime);
          }
        };
        const scrub = el("div", "view-seek");
        scrub.append(seek, time);
        tools.prepend(scrub);
      }
      player.onloadedmetadata = () => {
        if (!convert && video && info?.video && !player.videoWidth && !convertedOnce) {
          play(true);
          return;
        }
        message();
        if (!convert && start) player.currentTime = start;
        if (resume) player.play().catch(() => {});
      };
      player.onerror = () => {
        if (!convert && !convertedOnce) play(true);
        else failed(new Error("Playback unavailable. Check the file or try again in a moment."));
      };
      player.src = convert ? url("view", { op: kind, start }) : url("preview");
    }
    play(!native || (unsupported && webm));
  }

  if (kind === "video" || kind === "audio") playback();
  else if (kind === "sheet")
    showWorkbook({ stage, tools, request, message, failed, signal, el, button, glyph });
  else pages(kind);
}
