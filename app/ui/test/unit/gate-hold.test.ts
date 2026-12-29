import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { gateHoldsClose } from "../../src/frame/gateHold.ts";
import { registerDraft } from "../../src/state/projectDrafts.ts";

describe("closing on the core screen", () => {
  test("kept text holds the window, and nothing else does", () => {
    assert.equal(gateHoldsClose(), false);
    const off = registerDraft({ label: "kept for A", projectOnly: true, leaveOnly: true, quitOnly: true });
    try {
      assert.equal(gateHoldsClose(), true);
    } finally {
      off();
    }
    assert.equal(gateHoldsClose(), false);
  });
});
