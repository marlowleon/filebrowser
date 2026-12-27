import assert from "node:assert/strict";
import { test } from "node:test";
import { viewerType, formatBlock } from "../app/web/viewer.js";

test("viewer routes use the last extension, including camera and Apple formats", () => {
  for (const [kind, names] of Object.entries({
    image: ["test.PNG", "a.b.JPG", "image.jpeg", "shot.webp", "motion.gif", "1.avif"],
    video: ["first.MOV", "movie.mp4", "film.HEVC", "test.h265", "test.webm"],
    audio: ["song.MP3", "sound.wav", "sample.M4A", "audio.flac"],
    heic: ["photo.HEIC", "IMG_1.heif", "picture.hif"],
    pdf: ["scan.PDF"],
    bytes: ["README", "diagram.svg", "notes.md", "index.html", "video.mp4.html", "secret.bin"],
  })) {
    for (const name of names) assert.equal(viewerType(name), kind, name);
  }
});

test("the text view keeps markup literal and preserves a split UTF-8 character", () => {
  const encode = (text) => new TextEncoder().encode(text);
  const markup = "<script>alert(1)</script>";
  assert.deepEqual(formatBlock(encode(markup), 0), { label: "Plain text", value: markup });
  const text = "x".repeat(32767) + "📄" + " tail";
  const bytes = encode(text);
  const first = formatBlock(bytes.slice(0, 32771), 0);
  const next = formatBlock(bytes.slice(32768), 32768);
  assert.equal(first.value + next.value, text);
});

test("binary pages show byte offsets and plain printable characters", () => {
  const result = formatBlock(new Uint8Array([0, 1, 127, 255, 65]), 32768);
  assert.equal(result.label, "Binary · Hex view");
  assert.match(result.value, /^00008000  00 01 7f ff 41 +\.\.\.\.A$/);
});
