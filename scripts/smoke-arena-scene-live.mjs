import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const url = "https://lovappen.github.io/PocketFun-public-ci/games/arena-3d/?action=luna-s4-0&compare=scene#arena-action-gallery";
const origin = new URL(url).origin;
let phase = 171;
let browser;
try {
  const { chromium } = await import(pathToFileURL(process.argv[2]));
  browser = await chromium.launch({ executablePath: process.env.ARENA_CHROME_EXECUTABLE || undefined });
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, serviceWorkers: "block" });
  await context.route("**/*", route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  phase = 172;
  const response = await page.goto(url, { waitUntil: "domcontentloaded" });
  assert.ok(response?.ok() && page.url() === url);
  phase = 180;
  const dialog = page.getByRole("dialog");
  const pair = dialog.locator(".arena-scene-pair");
  await pair.waitFor({ state: "visible" });
  assert.equal(await pair.locator("video").count(), 2);

  phase = 173;
  const avc = await page.evaluate(() => document.createElement("video").canPlayType('video/mp4; codecs="avc1.42E01E"'));
  if (!avc && !process.env.ARENA_CHROME_EXECUTABLE) {
    phase = 87;
    throw new Error();
  }
  const focus = pair.getByRole("button", { name: "循环 2.33–3.00 秒", exact: true });
  async function checkPlayback(leftSuffix, rightSuffix = "-luna-s4-0-flutter-scene.mp4", requireLoop = false) {
    phase = 173;
    await focus.click();
    await page.waitForFunction(suffixes => {
      const videos = [...document.querySelectorAll(".arena-scene-pair video")];
      return videos.length === 2 && videos.every((video, index) => video.currentSrc &&
        new URL(video.currentSrc).pathname.endsWith(suffixes[index]) && Math.abs(video.duration - 8) <= 1 / 12);
    }, [leftSuffix, rightSuffix]);

    phase = 174;
    await page.waitForFunction(() => {
      const [a, b] = document.querySelectorAll(".arena-scene-pair video");
      return !a.paused && !b.paused && a.currentTime >= 2.50 && a.currentTime <= 3.09 &&
        b.currentTime >= 2.50 && b.currentTime <= 3.09 && Math.abs(a.currentTime - b.currentTime) <= 1 / 12;
    });
    if (requireLoop) {
      await page.waitForFunction(() => {
        const videos = [...document.querySelectorAll(".arena-scene-pair video")];
        return videos.length === 2 && videos.every(video => !video.paused && !video.seeking &&
          video.currentTime >= 2.32 && video.currentTime < 2.49)
          && Math.abs(videos[0].currentTime - videos[1].currentTime) <= 1 / 12;
      });
    }
    phase = 175;
    await pair.getByRole("button", { name: "暂停对照", exact: true }).click();
    await page.waitForFunction(() => {
      const videos = [...document.querySelectorAll(".arena-scene-pair video")];
      return videos.length === 2 && videos.every(video => video.paused);
    });
  }
  await checkPlayback("-luna-s4-0.mp4");
  const variant = pair.getByRole("combobox", { name: "ThreeRT 版本", exact: true, includeHidden: true });
  if (await variant.count()) {
    phase = 173;
    await variant.selectOption({ label: "SDK 实验版" });
    await checkPlayback("-luna-s4-0-threert-sdk.mp4");
  }
  const right = pair.getByRole("combobox", { name: "右侧对照来源", exact: true });

  phase = 176;
  await dialog.getByRole("button", { name: "播放短视频", exact: true }).click();
  await pair.waitFor({ state: "hidden" });
  await page.waitForFunction(() => {
    const ordinary = document.querySelector(".arena-gallery-dialog-media > video");
    const pair = [...document.querySelectorAll(".arena-scene-pair video")];
    return ordinary && !ordinary.hidden && !ordinary.paused && ordinary.currentTime > 0 &&
      pair.length === 2 && pair.every(video => video.paused && !video.hasAttribute("src"));
  });
  await page.waitForURL(current =>
    current.searchParams.get("action") === "luna-s4-0" && !current.searchParams.has("compare"));
  await dialog.locator("form[method=dialog]").getByRole("button", { name: "关闭", exact: true }).click();
  await dialog.waitFor({ state: "hidden" });

  phase = 177;
  const expected = new URL(url);
  expected.searchParams.delete("action");
  expected.searchParams.delete("compare");
  await page.waitForURL(expected.href);
  async function openComparison(source) {
    phase = 181;
    const comparisonUrl = new URL(url);
    comparisonUrl.searchParams.set("compare", source);
    const comparisonResponse = await page.goto(comparisonUrl.href, { waitUntil: "domcontentloaded" });
    assert.ok(comparisonResponse?.ok() && page.url() === comparisonUrl.href);
    phase = 182;
    await pair.waitFor({ state: "visible" });
    phase = 183;
    assert.equal(await right.inputValue(), source);
  }

  await openComparison("threejs");
  await checkPlayback("-luna-s4-0.mp4", "-luna-s4-0-threejs-web.mp4", true);

  await openComparison("camera");
  await checkPlayback("-luna-s4-0-threejs-web.mp4", "-luna-s4-0-threejs-s4-camera.mp4", true);

  await openComparison("curves");
  await checkPlayback("-luna-s4-0-threejs-web.mp4", "-luna-s4-0-threejs-source-curves.mp4", true);

  const s4CurvesSuffix = "-luna-s4-0-threejs-s4-curves.mp4";
  const s4CurvesLabel = "Three.js · S4 近似机位 · 7 条原旋转曲线切线近似（非 Unity 录屏）";
  async function checkCurveComparison(leftLabel, leftSuffix) {
    phase = 173;
    const clips = pair.locator("video");
    assert.equal(await clips.nth(0).getAttribute("aria-label"), leftLabel);
    assert.equal(await clips.nth(1).getAttribute("aria-label"), s4CurvesLabel);
    assert.equal(await focus.getAttribute("aria-pressed"), "false");
    if (await variant.count()) assert.ok(await variant.isHidden());
    await checkPlayback(leftSuffix, s4CurvesSuffix, true);
  }

  const originalCurvesLabel = "Three.js WebGL · 原机位 · 7 条原旋转曲线切线近似（非 Unity 录屏）";
  await openComparison("curveview");
  await checkCurveComparison(originalCurvesLabel, "-luna-s4-0-threejs-source-curves.mp4");

  await openComparison("s4curves");
  await checkCurveComparison("Three.js · S4 近似机位 · 原 GLB（非 Unity 录屏）", "-luna-s4-0-threejs-s4-camera.mp4");

  phase = 184;
  await right.selectOption("curveview");
  phase = 185;
  const curveViewUrl = new URL(url);
  curveViewUrl.searchParams.set("compare", "curveview");
  await page.waitForURL(curveViewUrl.href);
  await checkCurveComparison(originalCurvesLabel, "-luna-s4-0-threejs-source-curves.mp4");

  await openComparison("sdkcurves");
  phase = 173;
  const sdkVideos = pair.locator("video");
  assert.equal(await sdkVideos.nth(0).getAttribute("aria-label"), "ThreeRT CPU 软件离屏 · SDK 实验版");
  assert.equal(await sdkVideos.nth(1).getAttribute("aria-label"),
    "ThreeRT CPU 软件离屏 · SDK 实验版 · SDK 按 7 条原曲线采样（非 Unity 录屏）");
  assert.ok(await variant.isHidden());
  await checkPlayback("-luna-s4-0-threert-sdk.mp4", "-luna-s4-0-threert-source-curves.mp4", true);

  phase = 183;
  const manifestUrl = new URL("../../data/arena-scene-comparison.json", url);
  const comparisonManifest = await page.request.get(manifestUrl.href, { maxRedirects: 0, timeout: 10_000 });
  assert.ok(comparisonManifest.ok());
  const hasSdkExport = Object.hasOwn(await comparisonManifest.json(), "sdkExport");
  assert.equal(await right.locator('option[value="sdkexport"]').count(), Number(hasSdkExport));
  if (hasSdkExport) {
    await openComparison("sdkexport");
    phase = 173;
    assert.equal(await sdkVideos.nth(0).getAttribute("aria-label"), "ThreeRT CPU 软件离屏 · SDK 实验版 · 原 GLB · 同机位");
    assert.equal(await sdkVideos.nth(1).getAttribute("aria-label"),
      "ThreeRT CPU 软件离屏 · QA 播放 · Unity .anim 全片段位置、旋转与缩放曲线 · 同机位（非 Unity 录屏）");
    assert.equal(await focus.getAttribute("aria-pressed"), "false");
    assert.ok(await variant.isHidden());
    await checkPlayback("-luna-s4-0-threert-sdk.mp4", "-luna-s4-0-threert-unity-export.mp4", true);
  }

  phase = 186;
  await right.selectOption("scene");
  phase = 187;
  await page.waitForURL(url);
  await checkPlayback("-luna-s4-0.mp4", "-luna-s4-0-flutter-scene.mp4", true);
} catch {
  process.exitCode = phase;
} finally {
  try { await browser?.close(); } catch { process.exitCode ||= 171; }
}
