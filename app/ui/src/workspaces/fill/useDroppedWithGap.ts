/** Reports what was typed for a gap that is gone (`droppedInputs.ts`). */
import { useCallback, useLayoutEffect, useRef } from "react";
import { useProjectNow } from "../../core/queries.ts";
import { useUi } from "../../state/ui.ts";
import type { DroppedInput } from "./droppedInputs.ts";
import { type GapPair, activeGapList } from "./model.ts";

/** Tells the user about `inputs`. */
export function reportDropped(inputs: readonly DroppedInput[]): void {
  if (inputs.length === 0) return;
  const keysOnly = inputs.every((input) => input.reason === "key");
  console.info(`fill: ${inputs.length} input(s) not applied are dropped, their ${keysOnly ? "key" : "gap"} is gone`);
  useUi.getState().addDroppedInputs(inputs);
}

/**
 * For an editor that goes away with its gap: as it does, tells the user about `inputs` if the gap is gone. Not when
 * another gap, workspace or project is shown: then the user was asked before (`frame/leaving.ts`). The function it
 * returns does the same at any time, for a request that fails after the editor went away.
 */
export function useDroppedWithGap(pair: GapPair, opening: string, inputs: () => DroppedInput[]): (inputs: readonly DroppedInput[]) => void {
  const projectNow = useProjectNow();
  const latest = useRef(inputs);
  useLayoutEffect(() => {
    latest.current = inputs;
  });
  const report = useCallback((dropped: readonly DroppedInput[]) => {
    const project = projectNow();
    if (project?.opening === opening && !activeGapList(project).some((gap) => gap.key === pair.key)) reportDropped(dropped);
  }, [opening, pair.key, projectNow]);
  useLayoutEffect(() => () => report(latest.current()), [report]);
  return report;
}
