import assert from "node:assert/strict";
import { describe, test } from "node:test";
import type { CoreClient } from "@komadirector/core-client";
import type { Page } from "playwright-core";
import { assistantDockSaved, openAssistantDock } from "./assistant-dock.ts";

interface FakeDockPageOptions {
  pressedOnEvaluate: string | null;
}

function fakeDockPage({ pressedOnEvaluate }: FakeDockPageOptions) {
  const events: string[] = [];
  let dockVisible = pressedOnEvaluate === "true";

  const indicator = {
    waitFor: async (opts?: { state?: string; timeout?: number }) => {
      events.push(`indicator.waitFor:${opts?.state ?? "default"}`);
    },
    evaluate: async (fn: (button: HTMLElement) => void) => {
      events.push("indicator.evaluate");
      const fakeButton = {
        getAttribute: (name: string) => (name === "aria-pressed" ? pressedOnEvaluate : null),
        click: () => {
          events.push("indicator.click");
          dockVisible = !dockVisible;
        },
      } as unknown as HTMLElement;
      fn(fakeButton);
    },
  };

  const dock = {
    waitFor: async (opts?: { state?: string; timeout?: number }) => {
      events.push(`dock.waitFor:${opts?.state ?? "default"}`);
      if (!dockVisible) throw new Error("assistant-dock is not visible");
    },
  };

  const page = {
    getByTestId: (id: string) => {
      if (id === "assistant-indicator") return indicator;
      if (id === "assistant-dock") return dock;
      throw new Error(`unexpected testid: ${id}`);
    },
  } as unknown as Page;

  return { page, events, isDockVisible: () => dockVisible };
}

describe("openAssistantDock", () => {
  test("clicks the indicator when aria-pressed is false and waits for the dock", async () => {
    const fake = fakeDockPage({ pressedOnEvaluate: "false" });
    await openAssistantDock(fake.page, 1_000);
    assert.equal(fake.isDockVisible(), true);
    assert.deepEqual(fake.events, [
      "indicator.waitFor:visible",
      "indicator.evaluate",
      "indicator.click",
      "dock.waitFor:visible",
    ]);
  });

  test("does not click when aria-pressed is already true", async () => {
    const fake = fakeDockPage({ pressedOnEvaluate: "true" });
    await openAssistantDock(fake.page, 1_000);
    assert.equal(fake.isDockVisible(), true);
    assert.deepEqual(fake.events, [
      "indicator.waitFor:visible",
      "indicator.evaluate",
      "dock.waitFor:visible",
    ]);
  });
});

describe("assistantDockSaved", () => {
  /** A client whose `GET /settings` answers with each of `answers` in turn, then keeps giving the last one. */
  const savedIn = (answers: Record<string, unknown>[]) => {
    let reads = 0;
    const GET = async (path: string) => {
      assert.equal(path, "/settings");
      const values = answers[Math.min(reads, answers.length - 1)];
      reads += 1;
      return { data: { values }, response: new Response(null, { status: 200 }) };
    };
    return { client: { api: { GET } } as unknown as CoreClient, reads: () => reads };
  };
  const open = { "ui.assistant.open": true };

  test("waits until the core has both the open dock and the agent", async () => {
    const core = savedIn([{}, open, { ...open, "assistant.agent": "prompt.other" }, { ...open, "assistant.agent": "prompt.mine" }]);
    await assistantDockSaved(core.client, "prompt.mine", 5_000);
    assert.equal(core.reads(), 4);
  });

  test("names the setting the core did not save", async () => {
    await assert.rejects(assistantDockSaved(savedIn([open]).client, "prompt.mine", 100), /did not save within 100 ms: assistant\.agent$/);
  });
});
