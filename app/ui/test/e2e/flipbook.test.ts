import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { test } from "node:test";
import { seedFlipbook } from "../../../test/flipbook-fixture.ts";
import { BROWSERS, browserNames, openUi, projectSwitch, projectWithCuts, settleShownGap, startEnv } from "./harness.ts";

for (const name of browserNames) {
  test(`Fill plays accepted keys and saves pair notes (${name})`, { timeout: 60_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 5);
      const { after, before, keys } = await seedFlipbook(env.client);
      const { folder } = await call(env.client.api.GET("/project"));
      const browser = await BROWSERS[name]!.launch();
      try {
        const page = await openUi(browser, env);
        const widths = new Set<string | null>();
        page.on("request", (req) => {
          const url = new URL(req.url());
          if (url.pathname.includes("/img/file/gaps/flipbook/")) widths.add(url.searchParams.get("w"));
        });
        await page.getByRole("button", { name: "Flipbook", exact: true }).click();
        const canvas = page.getByLabel("Flipbook preview");
        await canvas.locator(`xpath=self::*[@data-frame='${after}']`).waitFor();
        const expected = [after, ...keys, before];
        for (const rate of ["8", "12"]) {
          await page.getByLabel("Playback speed").selectOption(rate);
          const observed = await canvas.evaluate(async (element, count) => {
            const ids: string[] = [];
            const play = Array.from(document.querySelectorAll("button"))
              .find((button) => button.textContent === "Play");
            if (!play) throw new Error("Play is missing");
            const seen = new Promise<string[]>((resolve, reject) => {
              const timeout = window.setTimeout(() => {
                observer.disconnect();
                reject(new Error(`playback stalled after ${ids.join(", ")}`));
              }, 5000);
              const observer = new MutationObserver(() => {
                const id = element.getAttribute("data-frame");
                if (!id || id === ids.at(-1)) return;
                ids.push(id);
                if (ids.length < count) return;
                observer.disconnect();
                window.clearTimeout(timeout);
                resolve(ids);
              });
              observer.observe(element, { attributes: true, attributeFilter: ["data-frame"] });
            });
            play.click();
            return seen;
          }, expected.length + 1);
          const first = expected.indexOf(observed[0]!);
          assert.ok(first >= 0);
          assert.deepEqual(observed, observed.map((_, i) => expected[(first + i) % expected.length]));
          await page.getByRole("button", { name: "Pause", exact: true }).click();
        }
        assert.ok(widths.size > 0, "expected size-aware accepted key requests");
        assert.ok([...widths].every((width) => width && Number(width) <= 512 && Number(width) > 0));

        // Re-entering playback starts on the left endpoint and allows manual pair selection.
        await page.getByRole("button", { name: "Back to gap" }).click();
        await page.getByRole("button", { name: "Flipbook", exact: true }).click();
        const note = page.getByLabel("Pair note");
        await note.selectOption("boils");
        await page.waitForFunction(() => document.querySelector<HTMLSelectElement>('[aria-label="Pair note"]')?.value === "boils"
          && !document.querySelector<HTMLSelectElement>('[aria-label="Pair note"]')?.disabled);
        await page.getByRole("button", { name: "Next key" }).click();
        await canvas.locator(`xpath=self::*[@data-frame='${keys[0]}']`).waitFor();
        const pixel = await canvas.evaluate((element: HTMLCanvasElement) => [...element.getContext("2d")!
          .getImageData(element.width / 2, element.height / 2, 1, 1).data]);
        assert.deepEqual(pixel, [74, 182, 46, 255], "the canvas contains the accepted key image");
        await note.selectOption("drifts");
        await page.waitForFunction(() => document.querySelector<HTMLSelectElement>('[aria-label="Pair note"]')?.value === "drifts"
          && !document.querySelector<HTMLSelectElement>('[aria-label="Pair note"]')?.disabled);
        // Fill still classifies the gap in the background: Close would ask about that job and wait.
        await settleShownGap(env, page);
        await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
        await page.getByTestId("no-project").waitFor();
        // Windows can use different short/long path names for the same recent project.
        await page.locator(".recent button").filter({ hasText: path.basename(folder) }).click();
        await page.getByRole("button", { name: "Flipbook", exact: true }).click();
        assert.equal(await note.inputValue(), "boils");
        await page.getByRole("button", { name: "Next key" }).click();
        await canvas.locator(`xpath=self::*[@data-frame='${keys[0]}']`).waitFor();
        assert.equal(await note.inputValue(), "drifts");
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
