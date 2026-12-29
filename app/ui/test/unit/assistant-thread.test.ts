// The assistant thread view's pure parts: the safe Markdown subset, plan items, tool titles,
// status marks, approval labels and the "at the bottom" check behind auto-scroll.
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { parseInline, parseMarkdown } from "../../src/assistant/markdown.ts";
import { approvalLabel, isAtBottom, planItems, statusMark, toolTitle } from "../../src/assistant/model.ts";

describe("markdown", () => {
  test("inline code, strong, emphasis and links; the rest stays text", () => {
    assert.deepEqual(parseInline("Run `get_project`, **then** *look* at [docs](https://x.test/a)."), [
      { kind: "text", text: "Run " },
      { kind: "code", text: "get_project" },
      { kind: "text", text: ", " },
      { kind: "strong", text: "then" },
      { kind: "text", text: " " },
      { kind: "em", text: "look" },
      { kind: "text", text: " at " },
      { kind: "link", text: "docs", href: "https://x.test/a" },
      { kind: "text", text: "." },
    ]);
    assert.deepEqual(parseInline("2 * 3 and <b>html</b>"), [{ kind: "text", text: "2 * 3 and <b>html</b>" }]);
  });

  test("paragraphs, headings, lists and fenced code", () => {
    const blocks = parseMarkdown("# Done\n\nImported 12 cuts\nand drafted prompts.\n\n- one\n- two\n1. first\n\n```json\n{\"a\": 1}\n```\nafter");
    assert.deepEqual(blocks.map((b) => b.kind), ["heading", "p", "list", "list", "code", "p"]);
    assert.deepEqual(blocks[1], { kind: "p", inlines: [{ kind: "text", text: "Imported 12 cuts\nand drafted prompts." }] });
    assert.equal(blocks[2]!.kind === "list" && blocks[2]!.items.length, 2);
    assert.equal(blocks[3]!.kind === "list" && blocks[3]!.ordered, true);
    assert.deepEqual(blocks[4], { kind: "code", lang: "json", text: '{"a": 1}' });
  });

  test("an unclosed fence (a reply still streaming) runs to the end", () => {
    assert.deepEqual(parseMarkdown("```\nline 1\nline 2"), [{ kind: "code", lang: "", text: "line 1\nline 2" }]);
    assert.deepEqual(parseMarkdown(""), []);
  });
});

test("planItems reads the core's [status] lines", () => {
  assert.deepEqual(planItems("[completed] Import the cuts\n[in_progress] Fill\n[pending] Check\nloose line\n"), [
    { status: "completed", content: "Import the cuts" },
    { status: "in_progress", content: "Fill" },
    { status: "pending", content: "Check" },
    { status: "pending", content: "loose line" },
  ]);
});

test("toolTitle drops the MCP server suffix", () => {
  assert.equal(toolTitle("reorder_cuts (komadirector MCP Server)"), "reorder_cuts");
  assert.equal(toolTitle("Run a shell command"), "Run a shell command");
  assert.equal(toolTitle("(x MCP Server)"), "(x MCP Server)");
});

test("statusMark and approvalLabel", () => {
  assert.deepEqual(["completed", "failed", "in_progress", "pending"].map((status) => statusMark({ kind: "tool", status })), ["✓", "✕", "⟳", "·"]);
  assert.deepEqual(["allowed", "always", "auto", "denied", "cancelled", "refused", "outdated"].map((status) => statusMark({ kind: "approval", status })), ["✓", "✓", "✓", "✕", "–", "–", "–"]);
  assert.deepEqual(["allowed", "always", "auto", "denied", "cancelled", "refused", "outdated"].map(approvalLabel), ["Allowed", "Always allowed", "Auto-approved", "Denied", "Cancelled", "Not run (Plan mode)", "Not run (the project changed)"]);
});

test("isAtBottom allows a few pixels of slack", () => {
  assert.equal(isAtBottom({ scrollHeight: 1000, clientHeight: 300, scrollTop: 700 }), true);
  assert.equal(isAtBottom({ scrollHeight: 1000, clientHeight: 300, scrollTop: 680 }), true);
  assert.equal(isAtBottom({ scrollHeight: 1000, clientHeight: 300, scrollTop: 600 }), false);
});
