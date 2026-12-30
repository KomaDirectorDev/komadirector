/** Local UI state that does not outlive the window: workspace, cut selection, Fill state, open drawer (Zustand). */
import { create } from "zustand";
import {
  type DismissedText, type DraftMeta, type FieldOffer, type FieldOffers, type GapOffers, type PendingUse, type PromptField, belowAfterUse, dismissLine, startUse, undoDismiss, withDismissed, withOffers,
} from "../workspaces/fill/draftedTexts.ts";
import type { DroppedInput } from "../workspaces/fill/droppedInputs.ts";
import { type ShownGap, gapKey } from "../workspaces/fill/model.ts";
import { EMPTY_SELECTION, type Selection } from "../workspaces/arrange/grid.ts";

export type Workspace = "arrange" | "fill" | "timeline";
/**
 * The drawer on the right of the workspace, opened from the top bar's indicators. The assistant is not a
 * drawer: it has its own dock that stays open beside them (`DOCK_OPEN_KEY`).
 */
export type Drawer = "jobs" | "plugins";
/** A request to open the Settings dialog on a section, from outside the top bar (the assistant dock). */
export interface SettingsRequest {
  section: "general" | "connections" | "agents" | "plugins";
  /** Grows with every request, so asking twice for the same section opens it twice. */
  seq: number;
}
/** How the Fill workspace compares a candidate with cuts A and B. */
export type CompareMode = "side-by-side" | "flip" | "onion";
/** A negative prompt drafted by a plugin in this opening: `project.json` stores no `by` for it. */
export interface DraftedNegative {
  value: string;
  by: string;
}
/**
 * The Export panel's last render and where its video was saved. Kept here, not in the panel, so
 * progress, Cancel, "Save video as…" and "Show in folder" survive a trip to another workspace.
 * Reset with the rest of the project's state.
 */
export interface ExportState {
  jobId: string | null;
  saved: { jobId: string; path: string } | null;
}

/** A change of what the workspace area shows, before it happens. */
export interface WorkspaceSwitch {
  workspace: Workspace;
  /** What is to change within that workspace; left out, only the workspace does. */
  view?: ViewMove;
  /** False for a switch the user did not ask for as such. */
  byUser: boolean;
}

/**
 * A move within one workspace that takes editor state away: another gap or the flipbook in Fill, another page or
 * the grid (`page` null) in Arrange's page view.
 */
export type ViewMove =
  | { kind: "gap"; gap: [string, string] }
  | { kind: "flipbook" }
  | { kind: "page"; page: string | null };

/**
 * Asked before what is on screen is replaced: it calls `go` once nothing on screen would be lost without
 * the user knowing, at once when there is nothing.
 */
export type WorkspaceGuard = (next: WorkspaceSwitch, go: () => void) => void;
let workspaceGuard: WorkspaceGuard | null = null;

/** Sets the guard every change of workspace, gap or page goes through (`useProjectCommands`), until the returned function is called. */
export function guardWorkspace(guard: WorkspaceGuard): () => void {
  workspaceGuard = guard;
  return () => {
    if (workspaceGuard === guard) workspaceGuard = null;
  };
}

/** Lets the guard decide about `next`, or goes at once when there is none. */
function guarded(next: WorkspaceSwitch, go: () => void): void {
  if (workspaceGuard) workspaceGuard(next, go);
  else go();
}

/** Shows Fill's flipbook with `go`: it takes the place of the gap's mask editor and key positions. */
export function leaveForFlipbook(go: () => void): void {
  guarded({ workspace: "fill", view: { kind: "flipbook" }, byUser: true }, go);
}

interface UiState {
  workspace: Workspace;
  /**
   * The view on screen is the one to keep in this opening: the remembered one was restored or could not be read, or the
   * user was first (`viewChosen`). Until then `useResumeView` may still replace it, so nothing is started for it alone.
   */
  viewSettled: boolean;
  /** The user chose a workspace or did something in the one on screen in this opening: it becomes the remembered view. */
  viewChosen: boolean;
  selection: Selection;
  arrangePageId: string | null;
  arrangeSplitIndex: number | null;
  drawer: Drawer | null;
  settingsRequest: SettingsRequest | null;
  /** The gap chosen last, which is also remembered for the next start. Fill can show another one (`shownGap`). */
  activeGap: [string, string] | null;
  /** The gap on screen in Fill, set and cleared by Fill itself: no choice of the user, and never remembered. */
  shownGap: ShownGap | null;
  selectedGaps: ReadonlySet<string>;
  keptCandidates: ReadonlySet<string>;
  compareMode: CompareMode;
  draftMetadata: ReadonlyMap<string, DraftMeta>;
  /** Negative prompts written by a prompt plugin in this opening, by gap key: `project.json` stores no `by` for them. */
  draftedNegative: ReadonlyMap<string, DraftedNegative>;
  /** Drafted and replaced texts beside the prompt fields, by gap key, until dismissed or typed over; a new draft of the gap ends old drafts. */
  offeredDrafts: ReadonlyMap<string, GapOffers>;
  /** Dismissed replaced texts, newest first, which Undo brings back while their gap is on screen. */
  dismissedOffers: readonly DismissedText[];
  /** What was typed for gaps that are gone, shown in Fill until dismissed: this can be its only copy. */
  droppedInputs: readonly DroppedInput[];
  pluginSettingsDrafts: ReadonlyMap<string, Record<string, unknown>>;
  trustDialogPluginId: string | null;
  exportState: ExportState;
  /**
   * Shows another workspace, once the text being typed in this one is saved (`guardWorkspace`). `by`: "app" for
   * the assistant or a file drop, which never give up what is not saved or applied.
   */
  setWorkspace(workspace: Workspace, by?: "user" | "app"): void;
  /**
   * Keeps the view on screen from being replaced by the remembered one (`viewSettled`). `by`: "app" when nothing was
   * chosen, but there is no remembered view to wait for.
   */
  settleView(by?: "user" | "app"): void;
  /** Shows a gap in Fill for the assistant, under the same rule. */
  showGapForAssistant(gap: [string, string]): void;
  setSelection(selection: Selection): void;
  /**
   * Shows a page to split, or the grid again, unless that drops splits the user was not told about. `by`:
   * "app" when the page shows by itself, once its import is done.
   */
  openPageView(pageId: string, splitIndex?: number | null, by?: "user" | "app"): void;
  closePageView(): void;
  toggleDrawer(drawer: Drawer): void;
  closeDrawer(): void;
  requestSettings(section: SettingsRequest["section"]): void;
  /** Shows another gap in Fill for the user, unless that drops a mask or a key offset not told about yet. */
  setActiveGap(gap: [string, string]): void;
  setShownGap(shown: ShownGap | null): void;
  toggleGapSelected(key: string): void;
  setSelectedGaps(keys: Iterable<string>): void;
  clearSelectedGaps(): void;
  toggleKeptCandidate(path: string): void;
  /**
   * Clears the state of the project opening on screen when another opening replaces it (New, Open,
   * Create, Close, a reopen of the same folder). Save as keeps the opening and never calls it, so
   * the export and stars stay across it.
   */
  resetProjectState(): void;
  setDraftMeta(gap: string, meta: DraftMeta): void;
  /** Records or clears the plugin that drafted a gap's negative prompt in this opening. */
  setDraftedNegative(gap: string, entry: DraftedNegative | null): void;
  /** Changes what is offered beside one of the gap's prompt fields. */
  changeOffers(gap: string, field: PromptField, change: (offers: FieldOffers) => FieldOffers): void;
  /** Notes that the text of a line is about to be written into the field; dismissed texts keep their places. */
  startOfferUse(gap: string, field: PromptField, use: PendingUse): void;
  /** Dismisses a line beside a field that holds `shown`. A replaced text can be brought back with `undoDismissOffer`. */
  dismissOffer(gap: string, field: PromptField, shown: string, line: FieldOffer): void;
  /** Offers one of `dismissedOffers` again; `shown` is the text in its field. */
  undoDismissOffer(dismissed: DismissedText, shown: string): void;
  addDroppedInputs(inputs: readonly DroppedInput[]): void;
  dismissDroppedInputs(): void;
  setPluginSettingsDraft(plugin: string, values: Record<string, unknown>): void;
  setCompareMode(mode: CompareMode): void;
  openTrustDialog(pluginId: string): void;
  closeTrustDialog(): void;
  setExportJob(jobId: string): void;
  setExportSaved(saved: { jobId: string; path: string }): void;
}

const NO_EXPORT: ExportState = { jobId: null, saved: null };

/** Local UI state (workspace, selection, export); `resetProjectState` clears it for a new opening. */
export const useUi = create<UiState>((set) => ({
  // Fill is the default workspace.
  workspace: "fill",
  viewSettled: false,
  viewChosen: false,
  selection: EMPTY_SELECTION,
  arrangePageId: null,
  arrangeSplitIndex: null,
  drawer: null,
  settingsRequest: null,
  activeGap: null,
  shownGap: null,
  selectedGaps: new Set(),
  keptCandidates: new Set(),
  compareMode: "side-by-side",
  draftMetadata: new Map(),
  draftedNegative: new Map(),
  offeredDrafts: new Map(),
  dismissedOffers: [],
  droppedInputs: [],
  pluginSettingsDrafts: new Map(),
  trustDialogPluginId: null,
  exportState: NO_EXPORT,
  setWorkspace: (workspace, by = "user") => {
    // Also for the workspace already shown, and for a switch the guard holds back: the user has chosen.
    if (by === "user") set({ viewSettled: true, viewChosen: true });
    guarded({ workspace, byUser: by === "user" }, () => set({ workspace }));
  },
  settleView: (by = "user") => set((s) => {
    const viewChosen = s.viewChosen || by === "user";
    return s.viewSettled && s.viewChosen === viewChosen ? s : { viewSettled: true, viewChosen };
  }),
  showGapForAssistant: (gap) =>
    guarded({ workspace: "fill", view: { kind: "gap", gap }, byUser: false }, () => set({ workspace: "fill", activeGap: gap })),
  setSelection: (selection) => set({ selection }),
  openPageView: (pageId, splitIndex = null, by = "user") =>
    guarded({ workspace: "arrange", view: { kind: "page", page: pageId }, byUser: by === "user" },
      () => set({ arrangePageId: pageId, arrangeSplitIndex: splitIndex })),
  closePageView: () =>
    guarded({ workspace: "arrange", view: { kind: "page", page: null }, byUser: true },
      () => set({ arrangePageId: null, arrangeSplitIndex: null })),
  toggleDrawer: (drawer) => set((s) => ({ drawer: s.drawer === drawer ? null : drawer })),
  closeDrawer: () => set({ drawer: null }),
  requestSettings: (section) => set((s) => ({ settingsRequest: { section, seq: (s.settingsRequest?.seq ?? 0) + 1 } })),
  setActiveGap: (gap) => guarded({ workspace: "fill", view: { kind: "gap", gap }, byUser: true }, () => set({ activeGap: gap })),
  setShownGap: (shownGap) => set(({ dismissedOffers }) => ({
    shownGap,
    dismissedOffers: dismissedOffers.filter(({ gap }) => shownGap && gap === gapKey(...shownGap.gap)),
  })),
  toggleGapSelected: (key) =>
    set((s) => {
      const next = new Set(s.selectedGaps);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return { selectedGaps: next };
    }),
  setSelectedGaps: (keys) => set({ selectedGaps: new Set(keys) }),
  clearSelectedGaps: () => set({ selectedGaps: new Set() }),
  toggleKeptCandidate: (path) =>
    set((s) => {
      const next = new Set(s.keptCandidates);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return { keptCandidates: next };
    }),
  resetProjectState: () => set((s) => {
    if (s.keptCandidates.size > 0) {
      console.info(`project: cleared ${s.keptCandidates.size} star(s) of the previous opening`);
    }
    return {
      viewSettled: false,
      viewChosen: false,
      selection: EMPTY_SELECTION,
      arrangePageId: null,
      arrangeSplitIndex: null,
      activeGap: null,
      // Not `shownGap`: Fill sets it for the new project before this runs, and nothing would set it again. It names its
      // opening, so one of the project before is ignored (`resolveShownGap`).
      selectedGaps: new Set(),
      // Interim until stars are project data.
      keptCandidates: new Set(),
      draftMetadata: new Map(),
      draftedNegative: new Map(),
      offeredDrafts: new Map(),
      dismissedOffers: [],
      droppedInputs: [],
      trustDialogPluginId: null,
      exportState: NO_EXPORT,
    };
  }),
  setDraftMeta: (gap, meta) => set((s) => ({ draftMetadata: new Map(s.draftMetadata).set(gap, meta) })),
  setDraftedNegative: (gap, entry) => set((s) => {
    const prev = s.draftedNegative.get(gap);
    if (entry === null && !prev) return {};
    if (entry !== null && prev && prev.value === entry.value && prev.by === entry.by) return {};
    const next = new Map(s.draftedNegative);
    if (entry) next.set(gap, entry);
    else next.delete(gap);
    return { draftedNegative: next };
  }),
  changeOffers: (gap, field, change) => set((s) => ({ offeredDrafts: withOffers(s.offeredDrafts, gap, field, change) })),
  startOfferUse: (gap, field, use) => set((s) => ({
    offeredDrafts: withOffers(s.offeredDrafts, gap, field, (offers) => startUse(offers, use)),
    dismissedOffers: belowAfterUse(s.dismissedOffers, gap, field, use),
  })),
  dismissOffer: (gap, field, shown, line) => set((s) => {
    const before = s.offeredDrafts.get(gap)?.[field];
    const offeredDrafts = withOffers(s.offeredDrafts, gap, field, (offers) => dismissLine(offers, shown, line));
    if (!before || offeredDrafts === s.offeredDrafts) return {};
    const dismissedOffers = withDismissed(s.dismissedOffers, gap, field, before, shown, line);
    if (dismissedOffers !== s.dismissedOffers) console.info(`fill: a replaced text (${field}) was dismissed; Undo offers it again`);
    return { offeredDrafts, dismissedOffers };
  }),
  undoDismissOffer: (dismissed, shown) => set((s) => {
    if (!s.dismissedOffers.includes(dismissed)) return {};
    const { gap, field } = dismissed;
    console.info(`fill: a dismissed text (${field}) is offered again`);
    return {
      dismissedOffers: s.dismissedOffers.filter((one) => one !== dismissed),
      offeredDrafts: withOffers(s.offeredDrafts, gap, field, (offers) => undoDismiss(offers, shown, dismissed)),
    };
  }),
  addDroppedInputs: (inputs) => set((s) => ({ droppedInputs: [...s.droppedInputs, ...inputs] })),
  dismissDroppedInputs: () => set({ droppedInputs: [] }),
  setPluginSettingsDraft: (plugin, values) => set((s) => ({ pluginSettingsDrafts: new Map(s.pluginSettingsDrafts).set(plugin, values) })),
  setCompareMode: (compareMode) => set({ compareMode }),
  openTrustDialog: (trustDialogPluginId) => set({ trustDialogPluginId }),
  closeTrustDialog: () => set({ trustDialogPluginId: null }),
  setExportJob: (jobId) => set((s) => ({ exportState: { ...s.exportState, jobId } })),
  setExportSaved: (saved) => set((s) => ({ exportState: { ...s.exportState, saved } })),
}));
