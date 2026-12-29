/**
 * The assistant dock's open state and width, kept in app settings so they outlive a restart.
 * Called once (`Workbench.tsx`) and passed down, so the dock and the top-bar button never disagree.
 */
import { useSetting } from "../core/queries.ts";
import { DOCK_DEFAULT_WIDTH, DOCK_OPEN_KEY, DOCK_WIDTH_KEY, isDockWidth } from "./model.ts";

const isBoolean = (v: unknown): v is boolean => typeof v === "boolean";

export type Dock = ReturnType<typeof useDock>;

export function useDock() {
  const [open, setOpen] = useSetting<boolean>(DOCK_OPEN_KEY, false, isBoolean);
  const [width, setWidth] = useSetting<number>(DOCK_WIDTH_KEY, DOCK_DEFAULT_WIDTH, isDockWidth);
  return { open, setOpen, toggle: () => setOpen(!open), width, setWidth };
}
