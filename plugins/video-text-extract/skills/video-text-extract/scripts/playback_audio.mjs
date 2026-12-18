// Only collect bytes delivered by the player for one public media track.
import { createRequire } from 'node:module';
import { open } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';

export function addRange(ranges, start, end) {
  ranges.push([start, end]);
  ranges.sort((a, b) => a[0] - b[0]);
  const merged = [];
  for (const pair of ranges) {
    const last = merged.at(-1);
    if (!last || pair[0] > last[1] + 1) merged.push(pair);
    else last[1] = Math.max(last[1], pair[1]);
  }
  return merged;
}

async function collect(cat, url, track, output) {
  const { chromium } = createRequire(cat)('playwright');
  const browser = await chromium.launch();
  const file = await open(output, 'wx');
  try {
    const page = await browser.newPage();
    const autoVideo = track === 'auto-video';
    let selected = autoVideo ? null : track;
    let total, ranges = [], lastProgress = Date.now(), failure;
    let pending = Promise.resolve();
    // A hung page can also block Playwright evaluation and browser.close().
    // The worker owns the entire child process group and reaps it on exit.
    const watchdog = setInterval(() => {
      if (Date.now() - lastProgress > 120000) {
        console.error('Playback stalled for 120 seconds without new media');
        process.exit(1);
      }
    }, 5000);
    watchdog.unref();
    page.on('response', response => {
      const media = new URL(response.url());
      if (response.status() !== 206) return;
      if (autoVideo && !/^\/upgcxcode\/[\d/]+\/\d+-\d+-\d+\.m4s$/.test(media.pathname)) return;
      if (selected && media.pathname !== selected) return;
      const match = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(response.headers()['content-range']);
      if (!match) return;
      const [start, end, size] = match.slice(1).map(Number);
      pending = pending.then(async () => {
        if (failure || (selected && media.pathname !== selected) ||
            ranges.some(([a,b]) => a <= start && end <= b)) return;
        if (!selected && start !== 0) return;
        if (!Number.isSafeInteger(size) || start > end || end >= size || (total && total !== size))
          throw Error('Inconsistent playback range');
        // The process watchdog bounds stalled reads. A slow but valid range must not be lost.
        const data = await response.body().catch(() => null);
        if (!data) return;
        if (!selected) {
          // Both DASH streams may be labelled video/mp4. Inspect the MP4 handler.
          const hdlr = data.indexOf('hdlr');
          if (hdlr < 0 || data.toString('ascii', hdlr + 12, hdlr + 16) !== 'vide') return;
          selected = media.pathname;
        }
        total = size;
        if (data.length !== end - start + 1) throw Error('Incomplete playback range');
        const written = await file.write(data, 0, data.length, start);
        if (written.bytesWritten !== data.length) throw Error('Partial disk write');
        ranges = addRange(ranges, start, end);
        lastProgress = Date.now();
      }).catch(error => { failure = error; });
    });
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 });
    const video = page.locator('video').first();
    await video.waitFor({ state: 'attached', timeout: 60000 });
    if (await video.evaluate(v => v.paused)) {
      await video.click({ timeout: 5000 }).catch(() => {});
    }
    lastProgress = Date.now();
    await video.evaluate(v => { v.muted = true; v.play().catch(() => {}); });
    let duration;
    while (!failure && Date.now() - lastProgress < 120000) {
      await page.waitForTimeout(1000);
      const state = await video.evaluate(v => {
        if (v.playbackRate !== 8) v.playbackRate = 8;
        if (v.paused && !v.ended) v.play().catch(() => {});
        return { duration: v.duration, ended: v.ended };
      });
      if (Number.isFinite(state.duration) && state.duration > 0) duration = state.duration;
      if (state.ended) await pending;
      if (!failure && duration && ranges.length === 1 && ranges[0][0] === 0 && ranges[0][1] + 1 === total) {
        console.log(JSON.stringify({ duration, bytes: total }));
        return;
      }
      if (state.ended) break;
    }
    console.error(JSON.stringify({ ranges: ranges.slice(0, 5), total, duration, failure: failure?.name,
      reason: failure?.code, elapsed: Date.now() - lastProgress }));
    throw Error('Playback incomplete');
  } finally {
    await browser.close();
    await file.close();
  }
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  collect(...process.argv.slice(2)).catch(error => {
    console.error(error.name, error.code || '');
    console.error('Incomplete player media. Check full playback access or supply a local recording.');
    process.exitCode = 1;
  });
}
