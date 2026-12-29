/** Asks the shell for its secrets' status until it can answer: its file may be held for a moment. */

/** Pause between a failed answer and the next question. */
export const ASK_AGAIN_MS = 3_000;

/**
 * Asks `ask` until it answers, `ASK_AGAIN_MS` after each failure. Each failure goes to `onError`, the one
 * answer to `onAnswer`. Returns what stops it; nothing is reported after that, also not an answer on its way.
 */
export function askUntilAnswered<T>(
  ask: () => Promise<T>,
  onAnswer: (answer: T) => void,
  onError: (error: unknown) => void,
): () => void {
  let live = true;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const next = async (): Promise<void> => {
    try {
      const answer = await ask();
      if (live) onAnswer(answer);
    } catch (error) {
      if (!live) return;
      onError(error);
      timer = setTimeout(() => void next(), ASK_AGAIN_MS);
    }
  };
  void next();
  return () => {
    live = false;
    clearTimeout(timer);
  };
}
