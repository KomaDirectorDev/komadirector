/**
 * Fill's key position strip (docs/plan.md §7 rule 3): dragging a key marker, nudging it with the
 * keyboard and typing an offset move the key with `PUT /keys/{key_id}/time`; the drag stops at the
 * neighbours and the parent gap's end, and the core's refusal is shown. A marker goes straight to its new
 * position and stays there: every position it takes during a move is recorded.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { copyFile, mkdir } from "node:fs/promises";
import path from "node:path";
import { afterEach, test } from "node:test";
import type { Page } from "playwright-core";
import { seedFlipbook } from "../../../test/flipbook-fixture.ts";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait } from "./harness.ts";

let current: Page | undefined;
afterEach(saveOnFailure(() => current, "key-time"));

async function keyTimes(env: Env): Promise<Record<string, number>> {
  const { project } = await call(env.client.api.GET("/project"));
  return Object.fromEntries(project.keys.map((key) => [key.id, key.timeFrames]));
}

async function waitForKeyTime(env: Env, keyId: string, expected: number): Promise<void> {
  const deadline = Date.now() + 10_000;
  for (;;) {
    const actual = (await keyTimes(env))[keyId];
    if (actual === expected) return;
    if (Date.now() > deadline) assert.fail(`key ${keyId} stayed at ${actual}, expected ${expected}`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}

/** Chooses two images in the leaf gap `after` → `before`: it then needs 3 frames, which the range of a move does not count. */
async function chooseTwoBetween(env: Env, after: string, before: string): Promise<void> {
  const { folder, project } = await call(env.client.api.GET("/project"));
  const extras = [];
  for (const [i, cut] of project.cuts.slice(2, 4).entries()) {
    const rel = `gaps/flipbook/extra-${i}${path.extname(cut.src)}`;
    await copyFile(path.join(folder, cut.src), path.join(folder, rel));
    extras.push(rel);
  }
  await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", { params: { path: { after, before } }, body: { chosen: extras } }));
}

/** Every frame the marker of each key takes from now on, also one that is there only between two timers. */
async function recordFrames(page: Page): Promise<() => Promise<Record<string, number[]>>> {
  const recorder = await page.getByTestId("key-strip").evaluateHandle((strip) => {
    const taken: Record<string, number[]> = {};
    const take = (records: MutationRecord[]) => {
      // A record has the value before its change; the last one of a marker leads to the value it has now.
      const markers = new Set(records.map((record) => record.target as Element));
      for (const marker of markers) {
        const before = records.filter((record) => record.target === marker).slice(1).map((record) => Number(record.oldValue));
        (taken[marker.getAttribute("data-key")!] ??= []).push(...before, Number(marker.getAttribute("data-frame")));
      }
    };
    const observer = new MutationObserver(take);
    observer.observe(strip, { subtree: true, attributes: true, attributeFilter: ["data-frame"], attributeOldValue: true });
    return { stop: () => { take(observer.takeRecords()); observer.disconnect(); return taken; } };
  });
  return () => recorder.evaluate((it) => it.stop());
}

for (const name of browserNames) {
  test(`a key marker never goes back to its old position during a move (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 5);
      const { keys: [k1, k2, k3] } = await seedFlipbook(env.client); // frames 3, 6 and 9
      assert.ok(k1 && k2 && k3);
      const { folder } = await call(env.client.api.GET("/project"));
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      const browser = await BROWSERS[name]!.launch();
      try {
        const page = await openUi(browser, env);
        current = page;
        await settleShownGap(env, page);
        const marker = (id: string) => page.locator(`[data-testid="key-marker"][data-key="${id}"]`);
        const shows = (id: string, attribute: string, value: number) =>
          page.locator(`[data-testid="key-marker"][data-key="${id}"][${attribute}="${value}"]`).waitFor();
        await shows(k3, "data-frame", 9);
        // k3 can move from k2 to the gap's end: its limit comes from the project alone, not from the move under way.
        const end = 6 + Number(await marker(k3).getAttribute("aria-valuemax"));

        // Added once and kept for all three moves; each move only sets what they wait for. Removing them after a move and
        // adding them again at once made Playwright refuse the next held request at random (route-cleanup.ts).
        let answered = Promise.resolve();
        let readable = Promise.resolve();
        await page.route("**/keys/*/time", async (route) => {
          await answered;
          await route.continue();
        });
        await page.route("**/project", async (route) => {
          await readable;
          await route.continue();
        });

        /** The positions taken while `act` moves k2 to `offset`; the answer comes while the page cannot read the project itself. */
        const during = async (offset: number, act: () => Promise<void>): Promise<Record<string, number[]>> => {
          let answer!: () => void;
          let read!: () => void;
          answered = new Promise<void>((resolve) => (answer = resolve));
          readable = new Promise<void>((resolve) => (read = resolve));
          try {
            const stop = await recordFrames(page);
            const asked = page.waitForRequest("**/keys/*/time");
            await act();
            await asked;
            await shows(k2, "aria-valuenow", offset);
            answer();
            await shows(k3, "aria-valuemax", end - (3 + offset)); // the new project is drawn
            return await stop();
          } finally {
            answer();
            read();
          }
        };

        try {
          assert.deepEqual(await during(4, () => marker(k2).press("ArrowRight")), { [k2]: [7], [k3]: [10] }, "arrow key");

          const box = (await marker(k2).boundingBox())!;
          const strip = (await page.getByTestId("key-strip").boundingBox())!;
          await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
          await page.mouse.down();
          await page.mouse.move(Math.max(1, strip.x - 8), box.y + box.height / 2, { steps: 4 });
          await page.locator(`[data-testid="key-marker"][data-key="${k2}"][aria-valuenow="1"].dragging`).waitFor();
          assert.deepEqual(await during(1, () => page.mouse.up()), {}, "drag: it stays where it was let go");

          assert.deepEqual(await during(4, async () => {
            await page.getByTestId("key-offset-input").fill("4");
            await page.getByTestId("key-offset-apply").click();
          }), { [k2]: [7], [k3]: [10] }, "typed offset");
        } finally {
          await unrouteAndWait(page);
        }

        // A change from elsewhere shows.
        let stop = await recordFrames(page);
        await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k2 } }, body: { timeFrames: 5 } }));
        await shows(k2, "data-frame", 8);
        assert.deepEqual(await stop(), { [k2]: [8], [k3]: [11] }, "a move from elsewhere");

        // A refused move goes back.
        await chooseTwoBetween(env, k1, k2);
        stop = await recordFrames(page);
        await marker(k2).press("Home");
        await page.getByTestId("key-time-error").waitFor();
        await shows(k2, "data-frame", 8);
        assert.deepEqual(await stop(), { [k2]: [4, 8], [k3]: [7, 11] }, "a refused move");
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`Fill moves accepted keys inside their gap and shows the core's refusal (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 5);
      // Three nested keys k1 < k2 < k3, each at offset 3 from the previous one (its parent gap's start).
      const { keys: [k1, k2, k3] } = await seedFlipbook(env.client);
      assert.ok(k1 && k2 && k3);
      // The gap's length comes from the timeline (docs/plan.md §7).
      const { folder: projectFolder } = await call(env.client.api.GET("/project"));
      await call(env.client.api.POST("/timeline/build", { body: { folder: projectFolder } }));
      const browser = await BROWSERS[name]!.launch();
      try {
        const page = await openUi(browser, env);
        current = page;
        const marker = (id: string) => page.locator(`[data-testid="key-marker"][data-key="${id}"]`);
        const frameOf = async (id: string) => Number(await marker(id).getAttribute("data-frame"));
        await page.getByTestId("key-marker").nth(2).waitFor();
        assert.deepEqual(await page.getByTestId("key-marker").evaluateAll((els) => els.map((el) => el.getAttribute("data-key"))),
          [k1, k2, k3]);
        const k1Frame = await frameOf(k1);

        // Keyboard: End moves k2 as far as k3 (carried along, 3 frames later) lets it.
        await marker(k2).focus();
        const max = Number(await marker(k2).getAttribute("aria-valuemax"));
        assert.ok(max > 3, `k2 has room to move right (max ${max})`);
        await marker(k2).press("End");
        await waitForKeyTime(env, k2, max);
        await page.locator(`[data-testid="key-marker"][data-key="${k2}"][aria-valuenow="${max}"]`).waitFor();
        assert.equal(await frameOf(k3), (await frameOf(k2)) + 3, "k3 keeps its offset from k2");
        assert.equal((await keyTimes(env))[k3], 3);

        // Drag: pulling k2 far to the left stops right after k1 (offset 1 in its gap).
        const box = (await marker(k2).boundingBox())!;
        const strip = (await page.getByTestId("key-strip").boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.down();
        // Past the strip's left end, still inside the window.
        await page.mouse.move(Math.max(1, strip.x - 8), box.y + box.height / 2, { steps: 8 });
        // The drag stops at the left neighbour while the pointer is still down.
        await page.locator(`[data-testid="key-marker"][data-key="${k2}"][aria-valuenow="1"].dragging`).waitFor();
        await page.mouse.up();
        await waitForKeyTime(env, k2, 1);
        await page.locator(`[data-testid="key-marker"][data-key="${k2}"][data-frame="${k1Frame + 1}"]`).waitFor();

        // Numeric field: select k1 and type an offset.
        await marker(k1).focus();
        await page.getByTestId("key-offset-input").fill("5");
        await page.getByTestId("key-offset-apply").click();
        await waitForKeyTime(env, k1, 5);
        await page.locator(`[data-testid="key-marker"][data-key="${k1}"][aria-valuenow="5"]`).waitFor();
        // An offset outside the range cannot be sent.
        await page.getByTestId("key-offset-input").fill("0");
        assert.equal(await page.getByTestId("key-offset-apply").isDisabled(), true);

        // Refusal: two chosen images in the leaf gap k1 → k2 need frames the range does not count.
        await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k2 } }, body: { timeFrames: 4 } }));
        await chooseTwoBetween(env, k1, k2);
        await page.locator(`[data-testid="key-marker"][data-key="${k2}"][aria-valuenow="4"]`).waitFor();
        await marker(k2).focus();
        await marker(k2).press("Home");
        const refusal = page.getByTestId("key-time-error");
        await refusal.waitFor();
        assert.match(await refusal.innerText(), /needs at least 3 frames/);
        assert.equal((await keyTimes(env))[k2], 4, "the core kept the key where it was");
        await page.locator(`[data-testid="key-marker"][data-key="${k2}"][aria-valuenow="4"]`).waitFor();
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`nested keys made before the first build move in Fill (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { folder, project } = await call(env.client.api.GET("/project"));
      const ext = path.extname(project.cuts[0]!.src);
      const outerPath = `gaps/nested/outer${ext}`;
      const innerPath = `gaps/nested/inner${ext}`;
      await mkdir(path.join(folder, "gaps/nested"), { recursive: true });
      await copyFile(path.join(folder, project.cuts[0]!.src), path.join(folder, outerPath));
      await copyFile(path.join(folder, project.cuts[1]!.src), path.join(folder, innerPath));

      await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", {
        params: { path: { after: "c001", before: "c002" } },
        body: { chosen: [outerPath] },
      }));
      const withOuter = await call(env.client.api.POST("/gaps/{after}/{before}/keys", {
        params: { path: { after: "c001", before: "c002" } },
        body: { path: outerPath },
      }));
      const k1 = withOuter.project.keys[0]!.id;
      await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", {
        params: { path: { after: "c001", before: k1 } },
        body: { chosen: [innerPath] },
      }));
      const withInner = await call(env.client.api.POST("/gaps/{after}/{before}/keys", {
        params: { path: { after: "c001", before: k1 } },
        body: { path: innerPath },
      }));
      const k2 = withInner.project.keys[1]!.id;

      const browser = await BROWSERS[name]!.launch();
      try {
        const page = await openUi(browser, env);
        current = page;
        await settleShownGap(env, page);
        const marker = (id: string) => page.locator(`[data-testid="key-marker"][data-key="${id}"]`);
        await page.getByTestId("key-marker").nth(1).waitFor();
        assert.deepEqual(
          await page.getByTestId("key-marker").evaluateAll((els) => els.map((el) => el.getAttribute("data-key"))),
          [k2, k1],
        );

        await marker(k1).focus();
        await page.locator(`[data-testid="key-offset-range"]:has-text("frames 2+ from the gap start")`).waitFor();
        await page.getByTestId("key-offset-input").fill("1");
        assert.equal(await page.getByTestId("key-offset-apply").isDisabled(), true);

        await page.getByTestId("key-offset-input").fill("10");
        await page.getByTestId("key-offset-apply").click();
        await page.locator(`[data-testid="key-marker"][data-key="${k2}"][aria-valuemax="9"]`).waitFor();
        await page.locator(`[data-testid="key-marker"][data-key="${k1}"][aria-valuenow="10"]`).waitFor();
        assert.equal(await page.getByTestId("key-time-error").count(), 0);

        await marker(k2).focus();
        await page.locator(`[data-testid="key-offset-range"]:has-text("frames 1–9 from the gap start")`).waitFor();
        await page.getByTestId("key-offset-input").fill("4");
        await page.getByTestId("key-offset-apply").click();
        await page.locator(`[data-testid="key-marker"][data-key="${k1}"][aria-valuemin="5"]`).waitFor();
        await page.locator(`[data-testid="key-marker"][data-key="${k2}"][aria-valuenow="4"]`).waitFor();
        assert.equal(await page.getByTestId("key-time-error").count(), 0);
        assert.deepEqual(await keyTimes(env), { [k1]: 10, [k2]: 4 });
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`dragging an unset key after a build moves the marker with the pointer (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { folder, project } = await call(env.client.api.GET("/project"));
      const ext = path.extname(project.cuts[0]!.src);
      const keyPath = `gaps/unset-drag/k1${ext}`;
      await mkdir(path.join(folder, "gaps/unset-drag"), { recursive: true });
      await copyFile(path.join(folder, project.cuts[0]!.src), path.join(folder, keyPath));

      await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", {
        params: { path: { after: "c001", before: "c002" } },
        body: { chosen: [keyPath] },
      }));
      const accepted = await call(env.client.api.POST("/gaps/{after}/{before}/keys", {
        params: { path: { after: "c001", before: "c002" } },
        body: { path: keyPath },
      }));
      const k1 = accepted.project.keys[0]!.id;
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      assert.equal((await keyTimes(env))[k1], 0);

      const browser = await BROWSERS[name]!.launch();
      try {
        const page = await openUi(browser, env);
        current = page;
        await settleShownGap(env, page);
        const marker = page.locator(`[data-testid="key-marker"][data-key="${k1}"]`);
        await marker.waitFor();
        const startBox = (await marker.boundingBox())!;
        const strip = (await page.getByTestId("key-strip").boundingBox())!;

        await page.mouse.move(startBox.x + startBox.width / 2, startBox.y + startBox.height / 2);
        await page.mouse.down();
        await page.mouse.move(startBox.x + startBox.width / 2 + strip.width * 0.3, startBox.y + startBox.height / 2, { steps: 6 });
        await page.locator(`[data-testid="key-marker"][data-key="${k1}"][aria-valuenow="5"].dragging`).waitFor();
        const dragBox = (await marker.boundingBox())!;
        assert.ok(
          dragBox.x - startBox.x > strip.width * 0.2,
          `marker should move right with the pointer (start ${startBox.x}, drag ${dragBox.x}, strip ${strip.width})`,
        );

        await page.mouse.up();
        await waitForKeyTime(env, k1, 5);
        await page.locator(`[data-testid="key-marker"][data-key="${k1}"][aria-valuenow="5"]:not(.dragging)`).waitFor();
        const endBox = (await marker.boundingBox())!;
        assert.ok(
          Math.abs(endBox.x - dragBox.x) < 2,
          `marker should stay where it was let go (drag ${dragBox.x}, end ${endBox.x})`,
        );
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
