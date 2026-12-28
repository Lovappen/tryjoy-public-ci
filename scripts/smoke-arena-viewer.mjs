import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const url = new URL("https://lovappen.github.io/PocketFun-public-ci/games/arena-3d/?viewer=3d#arena-action-gallery");
const origin = url.origin;
const documentUrl = new URL(url);
documentUrl.hash = "";
const site = new URL("/PocketFun-public-ci/", origin);
const staticUrls = new Set([
  documentUrl.href,
  new URL("favicon.ico", origin).href,
  new URL("favicon.ico", site).href,
  ...[
    "arena-viewer-engine.js",
    "arena-motion.js",
    "three-r180/build/three.core.js",
    "three-r180/build/three.module.js",
    "three-r180/examples/jsm/loaders/GLTFLoader.js",
    "three-r180/examples/jsm/utils/BufferGeometryUtils.js",
    "three-r180/examples/jsm/controls/OrbitControls.js",
    "three-r180/examples/jsm/environments/RoomEnvironment.js",
  ].map(path => new URL(`shared/${path}`, site).href),
]);
const require = createRequire(import.meta.url);
let phase = 222;
let blockedRequest = false;
let privateModelSelected = false;
let browser;

function assertRendered(frame) {
  const colors = new Set();
  const { data } = frame;
  for (let i = 0; i < data.length && colors.size < 32; i += 4) {
    colors.add((data[i] >> 3) * 1024 + (data[i + 1] >> 3) * 32 + (data[i + 2] >> 3));
  }
  assert.equal(colors.size, 32);
}

function assertChanged(previous, current) {
  assert.equal(previous.width, current.width);
  assert.equal(previous.height, current.height);
  const { data: a } = previous;
  const { data: b } = current;
  let changed = 0;
  for (let i = 0; i < a.length; i += 4) {
    if (Math.max(Math.abs(a[i] - b[i]), Math.abs(a[i + 1] - b[i + 1]), Math.abs(a[i + 2] - b[i + 2])) > 20) changed += 1;
  }
  assert.ok(changed > previous.width * previous.height * 0.0075);
}

function assertRestored(previous, current) {
  assert.equal(previous.width, current.width);
  assert.equal(previous.height, current.height);
  const { data: a } = previous;
  const { data: b } = current;
  let changed = 0;
  for (let i = 0; i < a.length; i += 4) {
    if (Math.max(Math.abs(a[i] - b[i]), Math.abs(a[i + 1] - b[i + 1]), Math.abs(a[i + 2] - b[i + 2])) > 8) changed += 1;
  }
  assert.ok(changed <= previous.width * previous.height * 0.001);
}

try {
  const { chromium } = await import(pathToFileURL(process.argv[2]));
  const { PNG } = require(process.argv[3]);
  const model = process.argv[4];
  browser = await chromium.launch({
    headless: true,
    args: ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-background-networking"],
  });
  const context = await browser.newContext({
    viewport: { width: 1200, height: 900 },
    serviceWorkers: "block",
    acceptDownloads: false,
  });
  await context.routeWebSocket("**/*", socket => {
    blockedRequest = true;
    return socket.close();
  });
  await context.route("**/*", async route => {
    const request = route.request();
    const target = new URL(request.url());
    const method = request.method();
    const readOnly = (method === "GET" || method === "HEAD") && request.postDataBuffer() === null;
    // Blob reads are local to the page, including textures extracted from the GLB.
    if (target.protocol === "blob:" && target.origin === origin && readOnly) return route.continue();
    if (!readOnly || target.origin !== origin || target.username || target.password
      || (target.search && target.href !== documentUrl.href)
      || (privateModelSelected && !staticUrls.has(target.href))) {
      blockedRequest = true;
      return route.abort("blockedbyclient");
    }
    // A continued request can follow a redirect without re-entering this handler.
    const response = await route.fetch({
      maxRedirects: 0,
      ...(privateModelSelected && { headers: { accept: "*/*" } }),
    });
    try {
      if (response.status() >= 300 && response.status() < 400 && response.headers().location) {
        blockedRequest = true;
        return await route.abort("blockedbyclient");
      }
      if (!privateModelSelected && response.ok()
        && /^(stylesheet|script|image|font|fetch)$/.test(request.resourceType())) staticUrls.add(target.href);
      return await route.fulfill({ response });
    } finally {
      await response.dispose();
    }
  });

  phase = 223;
  const page = await context.newPage();
  page.setDefaultTimeout(12_000);
  const response = await page.goto(url.href, { waitUntil: "domcontentloaded" });
  assert.ok(response?.ok() && page.url() === url.href);
  const dialog = page.getByRole("dialog", { name: "实时 3D", exact: true });
  await dialog.waitFor({ state: "visible" });
  const file = dialog.getByLabel("选择 GLB 文件", { exact: true });
  const canvas = dialog.getByLabel("Luna 实时 3D 画面", { exact: true });
  const clip = dialog.getByRole("combobox", { name: "动画片段", exact: true });
  const slider = dialog.getByRole("slider", { name: "播放进度", exact: true });
  const button = name => dialog.getByRole("button", { name, exact: true });
  const play = button("播放");
  const pause = button("暂停");
  const focus = button("循环 2.33–3.00 秒");
  const remember = dialog.getByRole("checkbox", { name: "在此浏览器记住模型", exact: true });
  const entry = page.getByRole("button", { name: "打开实时 3D", exact: true })
    .or(page.getByRole("link", { name: "实时 3D", exact: true }));
  const readTime = () => slider.evaluate(input => input.valueAsNumber);
  const waitForTime = (min, max) => page.waitForFunction(([min, max]) => {
    const time = document.querySelector('input[aria-label="播放进度"]')?.valueAsNumber;
    return time >= min && time <= max;
  }, [min, max], { polling: "raf" });
  const snapshot = async () => PNG.sync.read(await canvas.screenshot({ timeout: 12_000 }));
  async function waitForModel() {
    await canvas.waitFor({ state: "visible", timeout: 30_000 });
    await page.waitForFunction(() => {
      const input = document.querySelector('input[aria-label="播放进度"]');
      const canvas = document.querySelector('canvas[aria-label="Luna 实时 3D 画面"]');
      return input && !input.disabled && Number(input.max) > 0 && canvas?.width > 0;
    }, undefined, { timeout: 30_000 });
  }

  phase = 224;
  // Record concrete public lazy-image URLs before the private file is present.
  const publicImages = await page.locator("img[src]").evaluateAll(images => images.map(image => image.src));
  const media = new URL("media/", site).href;
  for (const value of publicImages) {
    if (value.startsWith(media) && /\.(png|jpe?g|webp|avif)$/i.test(value)) staticUrls.add(value);
  }
  privateModelSelected = true;
  await file.setInputFiles(model);
  await waitForModel();
  phase = 225;
  assert.ok(await canvas.evaluate(element => {
    const gl = element.getContext("webgl2");
    return gl && !gl.isContextLost() && gl.drawingBufferWidth > 0 && gl.drawingBufferHeight > 0;
  }));
  assertRendered(await snapshot());

  phase = 226;
  await clip.selectOption({ label: "Luna · 动作 4 · 循环" });
  assert.ok(Number(await slider.getAttribute("max")) >= 3);
  if (await pause.isVisible()) await pause.click();
  await play.waitFor({ state: "visible" });
  const startTime = await readTime();
  await play.click();
  await pause.waitFor({ state: "visible" });
  await waitForTime(startTime + 0.10, Infinity);
  await pause.click();
  await play.waitFor({ state: "visible" });
  const pausedTime = await readTime();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await readTime(), pausedTime);

  phase = 227;
  const sliderBox = await slider.boundingBox();
  assert.ok(sliderBox && sliderBox.width >= 80);
  const sliderY = sliderBox.y + sliderBox.height / 2;
  try {
    await page.mouse.move(sliderBox.x + sliderBox.width * 0.25, sliderY);
    await page.mouse.down();
    await page.mouse.move(sliderBox.x + sliderBox.width * 0.55, sliderY, { steps: 8 });
  } finally {
    await page.mouse.up();
  }
  const duration = Number(await slider.getAttribute("max"));
  const seekTime = await readTime();
  assert.ok(seekTime > duration * 0.45 && seekTime < duration * 0.65);
  assert.ok(await play.isVisible());

  phase = 228;
  await button("下一帧").click();
  const next = await readTime();
  assert.ok(next > seekTime && next - seekTime < 0.2);
  await button("上一帧").click();
  const previous = await readTime();
  assert.ok(previous < next && next - previous < 0.2);

  phase = 229;
  await button("全身").click();
  const full = await snapshot();
  await button("脚踝特写").click();
  assert.equal(await button("脚踝特写").getAttribute("aria-pressed"), "true");
  const ankle = await snapshot();
  assertRendered(ankle);
  assertChanged(full, ankle);

  phase = 230;
  await button("全身").click();
  const orbitStart = await snapshot();
  const canvasBox = await canvas.boundingBox();
  assert.ok(canvasBox);
  const x = canvasBox.x + canvasBox.width * 0.5;
  const y = canvasBox.y + canvasBox.height * 0.5;
  try {
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 90, y + 24, { steps: 8 });
  } finally {
    await page.mouse.up();
  }
  assertChanged(orbitStart, await snapshot());

  phase = 231;
  await button("S4 机位").click();
  assert.equal(await button("S4 机位").getAttribute("aria-pressed"), "true");
  await focus.click();
  assert.equal(await focus.getAttribute("aria-pressed"), "true");
  if (await play.isVisible()) await play.click();
  await waitForTime(2.70, 3.02);
  await waitForTime(2.30, 2.62);
  await pause.click();
  await play.waitFor({ state: "visible" });

  // Check the two sources at the exact same ankle pose time, with a fixed
  // camera. Keep the private file, screenshots and export in runner memory.
  phase = 235;
  await slider.evaluate(input => {
    input.value = "2.7";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await button("脚踝特写").click();
  const originalTime = await readTime();
  const beforeImport = await snapshot();
  const sourceA = button("A · 原 GLB");
  const sourceB = button("B · Unity 导出曲线");
  await dialog.locator("#arena-viewer-motion-file").setInputFiles(process.argv[5]);
  await sourceB.waitFor({ state: "visible", timeout: 30_000 });
  await page.waitForFunction(() => [...document.querySelectorAll("button")].some(
    node => node.textContent === "B · Unity 导出曲线" && node.getAttribute("aria-pressed") === "true"));
  phase = 236;
  assert.ok(await play.isVisible());
  assert.equal(await readTime(), originalTime);
  assert.equal(await focus.getAttribute("aria-pressed"), "true");
  assert.equal(await button("脚踝特写").getAttribute("aria-pressed"), "true");
  const afterImport = await snapshot();
  assertRendered(afterImport);
  assertChanged(beforeImport, afterImport);
  await sourceA.click();
  assert.equal(await readTime(), originalTime);
  assert.equal(await sourceA.getAttribute("aria-pressed"), "true");
  const restored = await snapshot();
  assertChanged(afterImport, restored);
  assertRestored(beforeImport, restored);
  await sourceB.click();
  assert.equal(await readTime(), originalTime);
  phase = 237;
  const download = button("下载动画 JSON");
  await download.waitFor({ state: "visible" });
  assert.ok(await download.isEnabled());
  assert.ok(await download.evaluate(async control => {
    const createObjectURL = URL.createObjectURL;
    let blob;
    let blobUrl;
    let requestedDownload = false;
    function catchDownload(event) {
      const anchor = event.target.closest("a[download]");
      if (!anchor) return;
      event.preventDefault();
      requestedDownload = anchor.href === blobUrl && anchor.download === "Luna-4-default.json";
    }
    URL.createObjectURL = data => {
      blob = data;
      blobUrl = createObjectURL.call(URL, data);
      return blobUrl;
    };
    document.addEventListener("click", catchDownload, true);
    try {
      control.click();
      if (!requestedDownload || !(blob instanceof Blob) || blob.type !== "application/json"
        || blob.size === 0 || blob.size > 64 * 1024 * 1024 || !blobUrl?.startsWith(`blob:${location.origin}/`)) return false;
      const motion = JSON.parse(await blob.text());
      if (motion?.name !== "Luna-4-default" || motion.duration !== 8
        || !Array.isArray(motion.tracks) || motion.tracks.length !== 1047) return false;
      const paths = new Map([["rotation", 4], ["translation", 3], ["scale", 3]]);
      const bindings = new Set();
      const kinds = new Set();
      let hasTangent = false;
      for (const { nodePath, path, times, values, interpolation } of motion.tracks) {
        const size = paths.get(path);
        const binding = path + ":" + nodePath;
        if (!size || typeof nodePath !== "string" || !nodePath || bindings.has(binding)
          || interpolation !== "CUBICSPLINE" || !Array.isArray(times) || times.length < 2
          || times[0] !== 0 || times.at(-1) !== 8
          || !times.every((time, index) => Number.isFinite(time) && (index === 0 || time > times[index - 1]))
          || !Array.isArray(values) || values.length !== times.length * size * 3
          || !values.every(Number.isFinite)) return false;
        bindings.add(binding);
        kinds.add(path);
        for (let i = 0; !hasTangent && i < values.length; i++) {
          if (Math.floor(i / size) % 3 !== 1 && values[i] !== 0) hasTangent = true;
        }
      }
      return kinds.size === paths.size && hasTangent;
    } finally {
      document.removeEventListener("click", catchDownload, true);
      URL.createObjectURL = createObjectURL;
      if (blobUrl) URL.revokeObjectURL(blobUrl);
    }
  }));
  phase = 232;
  await button("关闭").click();
  await dialog.waitFor({ state: "hidden" });
  await page.waitForURL(current => !current.searchParams.has("viewer"));
  await page.setViewportSize({ width: 390, height: 844 });
  await entry.first().click();
  await dialog.waitFor({ state: "visible" });
  assert.equal(await file.evaluate(input => input.files.length), 0);
  assert.ok(!(await remember.isChecked()));
  assert.ok(!(await canvas.isVisible()));

  phase = 233;
  await remember.check();
  await file.setInputFiles(model);
  await waitForModel();
  await dialog.getByText("模型已保存在此浏览器。", { exact: true }).waitFor();
  await page.reload({ waitUntil: "domcontentloaded" });
  await dialog.waitFor({ state: "visible" });
  await waitForModel();
  assert.ok(await remember.isChecked());
  assert.equal(await file.evaluate(input => input.files.length), 0);
  assertRendered(await snapshot());

  phase = 234;
  await button("清除本地模型").click();
  await dialog.getByText("已清除浏览器中的模型。", { exact: true }).waitFor();
  await canvas.waitFor({ state: "hidden" });
  assert.ok(!(await remember.isChecked()));
  await button("关闭").click();
  await dialog.waitFor({ state: "hidden" });
} catch {
  process.exitCode = phase;
} finally {
  try { await browser?.close(); } catch { process.exitCode ||= 222; }
  if (blockedRequest) process.exitCode = 238;
}
