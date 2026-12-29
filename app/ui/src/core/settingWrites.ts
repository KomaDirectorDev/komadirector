/**
 * The order in which app settings are written. The core takes writes in the order they reach it, and two
 * requests sent one after the other can reach it the other way round: then an earlier choice was the one kept. So
 * a write of a setting goes out only once the one before it was answered. Every write is sent, none is skipped.
 */

import type { SettingKey } from "./coreLaunch.ts";

/** The last write of each setting, until it is answered. It never rejects. */
const inFlight = new Map<SettingKey, Promise<void>>();

/** Whether a write of `key` is on its way, so that the next one has to wait. */
export function settingWriteWaits(key: SettingKey): boolean {
  return inFlight.has(key);
}

/** Calls `send` once the earlier writes of `key` are answered, taken or not: at once when there is none. */
export function writeSettingInOrder<T>(key: SettingKey, send: () => Promise<T>): Promise<T> {
  const earlier = inFlight.get(key);
  const own = earlier ? earlier.then(send) : send();
  const answered = own.then(() => undefined, () => undefined);
  inFlight.set(key, answered);
  void answered.then(() => {
    if (inFlight.get(key) === answered) inFlight.delete(key);
  });
  return own;
}

/** Whether any setting written in order is not answered yet: closing the window now could lose it. */
export function settingWritesPending(): boolean {
  return inFlight.size > 0;
}

/**
 * Waits until every setting written in order is answered, also those chosen meanwhile, but at most `ms`: a core
 * that does not answer must not keep the window open. Resolves to whether all were answered.
 */
export async function settingWritesAnswered(ms: number): Promise<boolean> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let late = false;
  const limit = new Promise<void>((resolve) => {
    timer = setTimeout(() => {
      late = true;
      resolve();
    }, ms);
  });
  while (inFlight.size > 0 && !late) await Promise.race([Promise.all(inFlight.values()), limit]);
  clearTimeout(timer);
  return !late;
}
