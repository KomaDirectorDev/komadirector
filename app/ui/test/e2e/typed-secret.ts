// Steps of the test that text typed into a secret's field survives a late answer of the shell.
import assert from "node:assert/strict";
import type { Page } from "playwright-core";

const DRAFT = "kd-typed-draft-1f";
const FIELD = "secret-GEMINI_API_KEY";

/** What the shell does while and after the user types: it answers, or it first refuses and then answers. */
export const LATE_ANSWERS = ["the first answer", "a refusal and the answer after it"] as const;

type Held = { resolve(names: string[]): void; reject(error: Error): void };
type TestGlobals = {
  __komaDirectorMockDriver: { stubSecretsStatus(stored: Promise<string[]>): void };
  __heldStatus: Held[];
};

/** The next `count` questions for the secrets' status wait for {@link answerStatus}. */
async function holdStatus(page: Page, count: number): Promise<void> {
  await page.evaluate((n) => {
    const g = globalThis as unknown as TestGlobals;
    g.__heldStatus = Array.from({ length: n }, () => {
      let held!: Held;
      g.__komaDirectorMockDriver.stubSecretsStatus(new Promise((resolve, reject) => { held = { resolve, reject }; }));
      return held;
    });
  }, count);
}

/** Answers the oldest held question: the Gemini key is stored, or the file cannot be read. */
async function answerStatus(page: Page, answer: "stored" | "refused"): Promise<void> {
  await page.evaluate((a) => {
    const held = (globalThis as unknown as TestGlobals).__heldStatus.shift()!;
    if (a === "stored") held.resolve(["GEMINI_API_KEY"]);
    else held.reject(new Error("held for the test"));
  }, answer);
}

/** Types before the shell has answered, then lets it say that a key is stored. `open` shows the closed section. */
export async function typedSecretStays(page: Page, open: () => Promise<void>, late: (typeof LATE_ANSWERS)[number]): Promise<void> {
  const refused = late !== "the first answer";
  await holdStatus(page, refused ? 2 : 1);
  await open();
  const input = page.getByTestId(`${FIELD}-input`);
  await input.fill(DRAFT);
  if (refused) {
    await answerStatus(page, "refused");
    await page.getByText("held for the test").waitFor();
  }
  await answerStatus(page, "stored");
  await page.locator(`[data-testid=${FIELD}][data-state=stored]`).waitFor();
  await page.getByText("held for the test").waitFor({ state: "detached" });
  assert.equal(await input.count(), 1, "the field with the typed text is gone");
  assert.equal(await input.inputValue(), DRAFT);
  assert.ok(await page.getByTestId("connections-save").isEnabled(), "the typed text cannot be saved");

  // Like after Replace: Cancel drops the text and shows the stored key.
  await page.getByTestId(FIELD).getByRole("button", { name: "Cancel" }).click();
  await page.getByTestId(`${FIELD}-masked`).waitFor();
}

/** Text that was cleared again before the answer keeps nothing: the stored key shows as usual. */
export async function clearedSecretShowsStored(page: Page, open: () => Promise<void>): Promise<void> {
  await holdStatus(page, 1);
  await open();
  await page.getByTestId(`${FIELD}-input`).fill(DRAFT);
  await page.getByTestId(`${FIELD}-input`).fill("");
  await answerStatus(page, "stored");
  await page.getByTestId(`${FIELD}-masked`).waitFor();
}
