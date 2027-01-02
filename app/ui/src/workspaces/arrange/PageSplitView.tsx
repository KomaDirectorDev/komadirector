import { CoreError, call } from "@komadirector/core-client";
import {
  type KeyboardEvent,
  type MouseEvent,
  type PointerEvent,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { flushSync } from "react-dom";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { inOpening, type Page, type ProjectView, useJobs, usePlugins, useProjectActions, useProjectNow, useRereadProject, useValidatePluginSettings } from "../../core/queries.ts";
import { SettingsForm } from "../../plugins/SettingsForm.tsx";
import { missingPluginText, type Plugin } from "../../plugins/model.ts";
import { normalizeSettingsSchema, pruneHiddenValues, type SettingsIssue } from "../../plugins/settingsSchema.ts";
import { applyTracker, useProjectDraft } from "../../state/projectDrafts.ts";
import { useDefaultPlugin } from "../../settings/useDefaultPlugin.ts";
import { preferredPlugin, waitForJobResult } from "../fill/model.ts";
import { applyQuestion, replaceQuestion } from "./attachedWork.ts";
import { thumbDeviceWidth } from "./grid.ts";
import { toStepInput } from "./preprocess.ts";
import { useSegmentRuns } from "./segmentRuns.ts";
import {
  type DraftSplit,
  type EditedSplits,
  type Point,
  type Polygon,
  type SentSplits,
  applyEnded,
  applyErrorMessage,
  applyFailed,
  applyRefusal,
  applyThrownError,
  defaultNewBox,
  edgeMidpoints,
  insertVertex,
  keptOver,
  mergePolygons,
  moveSplitOrder,
  moveVertex,
  polygonCentroid,
  polygonsEqual,
  removeVertex,
  savedAfterAll,
  shownSplits,
  splitPolygon,
  svgPointsAttr,
  translatePolygon,
} from "./splits.ts";

function defaultSettingsOf(plugin: Plugin | null): Record<string, unknown> {
  if (!plugin) return {};
  const normalized = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities);
  return pruneHiddenValues((plugin.defaultSettings ?? {}) as Record<string, unknown>, normalized.hiddenFields);
}

function pageDrafts(page: Page): DraftSplit[] {
  return page.splits.map((s) => ({
    polygon: s.polygon.map<Point>((pt) => [pt[0] ?? 0, pt[1] ?? 0]),
    cutId: s.cutId,
  }));
}

/** Stands for one version of a page's saved splits. */
const versionKey = (pageId: string, saved: readonly DraftSplit[]) => `${pageId}:${JSON.stringify(saved)}`;

/**
 * How long Apply keeps the splits from being edited while the core does not answer: as long as leaving waits
 * for it (`frame/leaving.ts`). After that they can be edited again, so a core that never answers does not lock them
 * for good; what is edited then goes on top of the version the Apply makes (`shownSplits`).
 */
const LOCKED_AT_MOST_MS = 5_000;

const NO_ISSUES: readonly SettingsIssue[] = [];

type DragState =
  | { kind: "vertex"; splitIndex: number; vertexIndex: number }
  | { kind: "polygon"; splitIndex: number; start: Point; initial: Polygon };

export interface PageSplitViewProps {
  project: ProjectView;
  page: Page;
  pages: readonly Page[];
  initialSplitIndex: number | null;
  autoSegment?: boolean;
  onAutoSegmentConsumed?: () => void;
  onSelectPage(pageId: string): void;
  onBack(): void;
}

/**
 * Arrange page-view mode (FR-3): overlay cut polygons on the source page,
 * correct splits in place (drag vertices, add/remove vertices, move, split, merge,
 * add, delete, reorder, or re-run a `segment` plugin), and apply to update project cuts.
 */
export function PageSplitView({
  project,
  page,
  pages,
  initialSplitIndex,
  autoSegment = false,
  onAutoSegmentConsumed,
  onSelectPage,
  onBack,
}: PageSplitViewProps) {
  const client = useCoreClient();
  const actions = useProjectActions();
  // Segmentation and split edits name the opening rendered when the user acted; a segmentation chain stops
  // once another one is shown.
  const opening = project.opening;
  const projectNow = useProjectNow();
  const rereadProject = useRereadProject();
  const jobs = useJobs().data?.jobs ?? [];
  const pluginsQuery = usePlugins();
  const validateSettings = useValidatePluginSettings();

  const saved = useMemo(() => pageDrafts(page), [page]);
  const savedPolygons = useMemo(() => saved.map((s) => s.polygon), [saved]);
  const savedKey = useMemo(() => versionKey(page.id, saved), [page.id, saved]);
  const [draftState, setDraftState] = useState<EditedSplits | null>(null);
  const [sent, setSent] = useState<SentSplits | null>(null);
  /** The Applies of the page shown: leaving it must not wait for the ones of another page. */
  const [applies, setApplies] = useState(applyTracker);
  /** The pages with an Apply that has no answer yet, also after the user went to another page and back. */
  const [unanswered, setUnanswered] = useState<readonly string[]>([]);
  /** The Apply that took longer than `LOCKED_AT_MOST_MS`: it no longer keeps the splits from being edited. */
  const [overdue, setOverdue] = useState<SentSplits | null>(null);
  const applying = sent !== null && sent.answer === null && !sent.lost;
  const locked = applying && overdue !== sent;
  useEffect(() => {
    if (!sent || sent.answer !== null || sent.lost) return;
    const timer = setTimeout(() => {
      console.info("splits: the core has not answered the Apply yet; they can be edited again");
      setOverdue(sent);
    }, LOCKED_AT_MOST_MS);
    return () => clearTimeout(timer);
  }, [sent]);
  const [selectionState, setSelectionState] = useState<{ key: string; index: number | null } | null>(null);
  /** The segmentation started on this page; the ones of other pages say and block nothing here. */
  const run = useSegmentRuns((s) => s.pages[page.id]);
  const startSegmentRun = useSegmentRuns((s) => s.start);
  const cancelSegmentRun = useSegmentRuns((s) => s.cancel);
  const dismissRun = useSegmentRuns((s) => s.dismiss);
  const segmenting = run?.running != null;
  /** Why something failed, by page ID: an answer can come after the user went to another page. */
  const [errors, setErrors] = useState<Readonly<Record<string, string>>>({});
  const error = [errors[page.id], run?.error].filter(Boolean).join(" ") || null;
  const setActionError = useCallback((message: string | null) => setErrors((now) => {
    const others = Object.fromEntries(Object.entries(now).filter(([id]) => id !== page.id));
    return message === null ? others : { ...others, [page.id]: message };
  }), [page.id]);
  /** Takes away everything that says why something failed on this page. */
  const clearErrors = useCallback(() => {
    setActionError(null);
    dismissRun(page.id);
  }, [dismissRun, page.id, setActionError]);
  const [selectedPluginId, setSelectedPluginId] = useState("");
  const [settingsByPlugin, setSettingsByPlugin] = useState<Record<string, Record<string, unknown>>>({});

  const { items: drafts, savedChanged } = useMemo(() => shownSplits(draftState, sent, page.id, savedKey, saved), [draftState, sent, page.id, savedKey, saved]);
  // The Apply is over once the page shows its version, or already a later one: from here on the edits belong to the
  // version shown like any others, so the next change of the page is not taken for the Apply's again. After a lost answer
  // the next version tells whether the Apply made it.
  if (sent && applyEnded(sent, savedKey, savedChanged)) {
    // Edits on another version than the one shown keep theirs, until the user has chosen.
    if (draftState?.key === sent.key && !savedChanged) setDraftState(drafts === saved ? null : { page: page.id, key: savedKey, on: saved, items: drafts });
    if (savedAfterAll(sent, saved)) setActionError(null);
    setSent(null);
  }
  // Nothing of the edits is left to choose about: they must not count against a later version either.
  if (!sent && draftState && draftState.key !== savedKey && !savedChanged) setDraftState(null);
  /** The one way the splits are edited; it does nothing while an Apply is under way. */
  const setDrafts = useCallback(
    (updater: DraftSplit[] | ((prev: DraftSplit[]) => DraftSplit[])) => {
      if (locked) return;
      setDraftState((prev) => {
        const base = shownSplits(prev, sent, page.id, savedKey, saved);
        const next = typeof updater === "function" ? updater(base.items) : updater;
        return { page: page.id, key: savedKey, on: saved, ...(base.savedChanged && prev), items: next };
      });
    },
    [locked, page.id, saved, savedKey, sent],
  );

  useEffect(() => {
    if (savedChanged) console.info("splits: the saved splits changed while others are edited; the user chooses");
  }, [savedChanged]);
  // Edits that stay on screen over another saved version keep their selection: Delete must not hit another split.
  const shownKey = savedChanged && draftState ? draftState.key : savedKey;

  const defaultSelectedIndex =
    initialSplitIndex != null && initialSplitIndex < drafts.length
      ? initialSplitIndex
      : drafts.length > 0
        ? 0
        : null;
  const selectedIndex =
    selectionState?.key === shownKey
      ? selectionState.index != null && selectionState.index < drafts.length
        ? selectionState.index
        : null
      : defaultSelectedIndex;
  const setSelectedIndex = useCallback(
    (updater: number | null | ((prev: number | null) => number | null)) => {
      setSelectionState((prev) => {
        const base = prev?.key === shownKey ? prev.index : defaultSelectedIndex;
        const next = typeof updater === "function" ? updater(base) : updater;
        return { key: shownKey, index: next };
      });
    },
    [defaultSelectedIndex, shownKey],
  );

  const plugins = useMemo(() => pluginsQuery.data?.plugins ?? [], [pluginsQuery.data]);
  const segmentPlugins = useMemo(() => plugins.filter((p) => p.role === "segment"), [plugins]);
  const defaultSegment = useDefaultPlugin("segment");
  const segmentPlugin = useMemo(() => {
    const chosen = segmentPlugins.find((p) => p.id === selectedPluginId);
    return chosen ?? preferredPlugin(plugins, "segment", ["segment.opencv", "segment.fake-gutters"], defaultSegment);
  }, [segmentPlugins, plugins, selectedPluginId, defaultSegment]);

  const hiddenFields = useMemo(
    () => (segmentPlugin ? normalizeSettingsSchema(segmentPlugin.settingsSchema, segmentPlugin.capabilities).hiddenFields : []),
    [segmentPlugin],
  );
  const currentSettings = useMemo(() => {
    if (!segmentPlugin) return {};
    return settingsByPlugin[segmentPlugin.id] ?? defaultSettingsOf(segmentPlugin);
  }, [segmentPlugin, settingsByPlugin]);

  useEffect(() => {
    return () => {
      // Splits not applied were given up with the page: they must not come back with it.
      setDraftState(null);
      setSent(null);
      setApplies(applyTracker);
      clearErrors(); // they were seen; one that comes later waits for the user at its page
    };
  }, [page.id, clearErrors]);

  const runSegment = useCallback(
    async (plugin: Plugin, rawSettings: Record<string, unknown>, confirmOverwrite = false) => {
      if (confirmOverwrite) {
        const existingIds = page.splits.map((s) => s.cutId).filter((id): id is string => id != null);
        const question = replaceQuestion(existingIds, project.project);
        if (question !== null && !window.confirm(question)) return;
      }
      setActionError(null);
      const cleanSettings = pruneHiddenValues(rawSettings, hiddenFields);
      await startSegmentRun(page.id, plugin.id, project.project, {
        project: () => {
          const now = projectNow();
          return now?.opening === opening ? { ...now.project, revision: now.revision } : null;
        },
        check: async () => {
          const check = await validateSettings.mutateAsync({ pluginId: plugin.id, values: cleanSettings });
          return check.ok ? { ok: true, settings: check.settings ?? cleanSettings } : { ok: false, issues: check.issues };
        },
        submit: async (settings) => {
          const submitted = await call(
            client.api.POST("/jobs", {
              body: {
                pluginId: plugin.id,
                input: { page: page.src },
                settings: settings as Record<string, never>,
                tag: `segment ${page.name ?? page.id}`,
              },
              ...inOpening(opening),
            }),
          );
          return submitted.id;
        },
        wait: (submittedId, signal) =>
          waitForJobResult(
            (jobId) => call(client.api.GET("/jobs/{job_id}", { params: { path: { job_id: jobId } }, signal })),
            (onEvent, onOpen) =>
              client.events(onEvent, {
                onState: (s) => {
                  if (s === "open") onOpen();
                },
              }),
            submittedId,
            { signal },
          ),
        cancelJob: (jobId) => call(client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: jobId } }, ...inOpening(opening) })),
        jobs: async (signal) =>
          (await call(client.api.GET("/jobs", signal ? { signal } : undefined))).jobs.filter((job) => job.opening === null || job.opening === opening),
        apply: (runId, revision) => actions.applyPageSegmentRun.mutateAsync({ opening, pageId: page.id, runId, revision }),
        reread: rereadProject,
      });
    },
    [actions.applyPageSegmentRun, client, hiddenFields, opening, page.id, page.name, page.splits, page.src, project.project, projectNow, rereadProject, setActionError, startSegmentRun, validateSettings],
  );

  // When a page is freshly imported via "Split pages…", run the default segment plugin once.
  const autoRanForRef = useRef<string | null>(null);
  useEffect(() => {
    if (!autoSegment || !segmentPlugin || segmenting) return;
    if (autoRanForRef.current === page.id) return;
    autoRanForRef.current = page.id;
    onAutoSegmentConsumed?.();
    void runSegment(segmentPlugin, defaultSettingsOf(segmentPlugin), false);
  }, [autoSegment, onAutoSegmentConsumed, page.id, runSegment, segmentPlugin, segmenting]);

  // Measure the stage container so we request a screen-sized image tier (never w=0 original).
  const stageRef = useRef<HTMLDivElement>(null);
  const [stageWidth, setStageWidth] = useState(720);
  useLayoutEffect(() => {
    const el = stageRef.current;
    if (!el) return;
    const measure = () => setStageWidth(Math.max(256, Math.min(1024, el.clientWidth || 720)));
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    measure();
    return () => observer.disconnect();
  }, []);

  const imgSrc = client.fileUrl(page.src, Math.min(2048, thumbDeviceWidth(stageWidth, window.devicePixelRatio)));
  const releaseImg = useCallback((img: HTMLImageElement | null) => () => img?.removeAttribute("src"), []);

  // SVG pointer interaction for vertex drag & polygon drag (window-level listeners work identically in Chromium & WebKit).
  const svgRef = useRef<SVGSVGElement>(null);
  const dragRef = useRef<DragState | null>(null);

  const clientToPage = useCallback(
    (clientX: number, clientY: number): Point | null => {
      const svg = svgRef.current;
      if (!svg) return null;
      const rect = svg.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return null;
      const x = ((clientX - rect.left) / rect.width) * page.width;
      const y = ((clientY - rect.top) / rect.height) * page.height;
      return [x, y];
    },
    [page.height, page.width],
  );

  useEffect(() => {
    const onMove = (e: globalThis.PointerEvent) => {
      const drag = dragRef.current;
      if (!drag) return;
      const pt = clientToPage(e.clientX, e.clientY);
      if (!pt) return;
      if (drag.kind === "vertex") {
        setDrafts((prev) =>
          prev.map((item, i) =>
            i === drag.splitIndex
              ? { ...item, polygon: moveVertex(item.polygon, drag.vertexIndex, pt, page.width, page.height) }
              : item,
          ),
        );
      } else {
        const dx = pt[0] - drag.start[0];
        const dy = pt[1] - drag.start[1];
        setDrafts((prev) =>
          prev.map((item, i) =>
            i === drag.splitIndex
              ? { ...item, polygon: translatePolygon(drag.initial, dx, dy, page.width, page.height) }
              : item,
          ),
        );
      }
    };
    const onUp = () => {
      dragRef.current = null;
    };
    window.addEventListener("pointermove", onMove, true);
    window.addEventListener("pointerup", onUp, true);
    window.addEventListener("pointercancel", onUp, true);
    return () => {
      window.removeEventListener("pointermove", onMove, true);
      window.removeEventListener("pointerup", onUp, true);
      window.removeEventListener("pointercancel", onUp, true);
    };
  }, [clientToPage, page.height, page.width, setDrafts]);

  const startVertexDrag = (e: PointerEvent<SVGCircleElement>, splitIndex: number, vertexIndex: number) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    setSelectedIndex(splitIndex);
    if (locked) return; // choosing a split changes nothing, dragging it would
    dragRef.current = { kind: "vertex", splitIndex, vertexIndex };
  };

  const startPolygonDrag = (e: PointerEvent<SVGPolygonElement>, splitIndex: number) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    setSelectedIndex(splitIndex);
    const pt = clientToPage(e.clientX, e.clientY);
    const item = drafts[splitIndex];
    if (!pt || !item || locked) return;
    dragRef.current = { kind: "polygon", splitIndex, start: pt, initial: item.polygon };
  };

  const onRemoveVertex = (e: MouseEvent, splitIndex: number, vertexIndex: number) => {
    e.preventDefault();
    e.stopPropagation();
    setDrafts((prev) =>
      prev.map((item, i) => (i === splitIndex ? { ...item, polygon: removeVertex(item.polygon, vertexIndex) } : item)),
    );
  };

  const onInsertVertex = (e: MouseEvent, splitIndex: number, edgeIndex: number, midpoint: Point) => {
    e.stopPropagation();
    setSelectedIndex(splitIndex);
    setDrafts((prev) =>
      prev.map((item, i) =>
        i === splitIndex
          ? { ...item, polygon: insertVertex(item.polygon, edgeIndex, midpoint, page.width, page.height) }
          : item,
      ),
    );
  };

  // Editing actions
  const draftPolygons = useMemo(() => drafts.map((d) => d.polygon), [drafts]);
  // An Apply of another page does not keep this one from being applied. `isPending` ends once the answer is drawn.
  const waiting = unanswered.includes(page.id);
  const applyBusy = waiting || (sent !== null && actions.setPageSplits.isPending);
  const dirty = useMemo(() => !polygonsEqual(draftPolygons, savedPolygons), [draftPolygons, savedPolygons]);
  // Saved, but the page does not show it yet: nothing is lost by leaving now.
  const applied = sent !== null && sent.answer !== null && draftState?.items === sent.items;
  useProjectDraft(dirty && !applied, { label: "the page splits (Apply splits)", content: [JSON.stringify(draftPolygons)], applying: applies.pending });
  const selectedItem = selectedIndex != null ? drafts[selectedIndex] ?? null : null;
  const selectedPoly = selectedItem?.polygon ?? null;

  /** The two answers when the saved splits changed under the edits. Keeping the edits applies nothing yet. */
  const keepMine = () => {
    setDraftState({ page: page.id, key: savedKey, on: saved, items: keptOver(drafts, saved) });
    setSelectionState({ key: savedKey, index: selectedIndex });
    setActionError(null);
  };
  const takeSaved = () => {
    dragRef.current = null; // a drag still held would edit the saved ones
    setDraftState(null);
    clearErrors();
  };

  const addBox = () => {
    const box = defaultNewBox(page.width, page.height, drafts.length);
    setDrafts((prev) => [...prev, { polygon: box, cutId: null }]);
    setSelectedIndex(drafts.length);
  };

  const deleteSelected = () => {
    if (selectedIndex == null || locked) return;
    setDrafts((prev) => prev.filter((_, i) => i !== selectedIndex));
    setSelectedIndex((prev) => {
      if (prev == null) return null;
      const nextLen = drafts.length - 1;
      return nextLen === 0 ? null : Math.min(prev, nextLen - 1);
    });
  };

  const splitSelected = (axis: "horizontal" | "vertical") => {
    if (selectedIndex == null || !selectedItem) return;
    const parts = splitPolygon(selectedItem.polygon, axis, true);
    if (!parts) return;
    // First half keeps the existing cutId so attached work survives; second half becomes a new cut.
    const nextPair: DraftSplit[] = [
      { ...selectedItem, polygon: parts[0] },
      { polygon: parts[1], cutId: null },
    ];
    setDrafts((prev) => [...prev.slice(0, selectedIndex), ...nextPair, ...prev.slice(selectedIndex + 1)]);
  };

  const mergeWithNext = () => {
    if (selectedIndex == null || selectedIndex >= drafts.length - 1) return;
    const a = drafts[selectedIndex]!;
    const b = drafts[selectedIndex + 1]!;
    const sentAs = a.sent ?? b.sent;
    const merged: DraftSplit = {
      polygon: mergePolygons(a.polygon, b.polygon),
      cutId: a.cutId ?? b.cutId,
      ...(sentAs !== undefined && { sent: sentAs }),
    };
    setDrafts((prev) => [...prev.slice(0, selectedIndex), merged, ...prev.slice(selectedIndex + 2)]);
  };

  const moveSelectedOrder = (delta: -1 | 1) => {
    if (selectedIndex == null) return;
    const target = selectedIndex + delta;
    if (target < 0 || target >= drafts.length) return;
    setDrafts((prev) => moveSplitOrder(prev, selectedIndex, delta));
    setSelectedIndex(target);
  };

  const applySplits = async () => {
    clearErrors();
    const savedCutIds = page.splits.map((s) => s.cutId).filter((id): id is string => id != null);
    const keptCutIds = drafts.map((d) => d.cutId).filter((id): id is string => id != null);
    const question = applyQuestion(savedCutIds, keptCutIds, project.project, jobs);
    if (question !== null && !window.confirm(question)) {
      console.info("splits: Apply cancelled at confirmation");
      return;
    }
    const sending: SentSplits = { page: page.id, key: savedKey, on: saved, items: drafts.map((d, i) => ({ ...d, sent: i })), answer: null };
    dragRef.current = null; // a drag still held must not go on once the splits can be edited again
    setDraftState(sending);
    setSent(sending);
    setUnanswered((now) => [...now, page.id]);
    const answered = () => setUnanswered((now) => now.filter((id) => id !== page.id));
    const send = async () => {
      let answer: string;
      try {
        const result = await actions.setPageSplits.mutateAsync({
          opening,
          pageId: page.id,
          body: {
            polygons: drafts.map((d) => d.polygon),
            cutIds: drafts.map((d) => d.cutId),
            was: saved.map((s) => ({ polygon: s.polygon, cutId: s.cutId })),
            // What the question was asked about: the core refuses to take away steps, an order or other work that are not in it.
            cutsWas: project.project.cuts.map((cut) => ({ id: cut.id, preprocess: cut.preprocess.map(toStepInput) })),
            workWas: project.cutWork,
          },
        });
        answer = versionKey(page.id, pageDrafts(result.page));
      } catch (err) {
        const left = applyFailed(sending, err);
        if (err instanceof CoreError && applyRefusal(err) !== undefined) {
          console.info(`splits: the core refused this Apply (${err.type}); nothing was written`);
        } else if (left) {
          console.info("splits: no answer tells whether the Apply was saved; the next version of the page does");
        }
        setSent((now) => (now === sending ? left : now)); // still drafts, to send again
        // Together with that: the page can show already that a lost one went in, which takes the error away.
        setActionError(applyErrorMessage(err));
        answered();
        throw applyThrownError(err);
      }
      // Drawn at once: leaving looks for drafts as soon as this resolves.
      flushSync(() => {
        setSent((now) => (now === sending ? { ...sending, answer } : now));
        answered();
      });
    };
    await applies.track(send()).catch(() => undefined); // its error is on the page already
  };

  const onStageKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if ((e.key === "Delete" || e.key === "Backspace") && selectedIndex != null) {
      e.preventDefault();
      deleteSelected();
    } else if (e.key === "Escape") {
      setSelectedIndex(null);
    }
  };

  // Handle radius scales cleanly with page dimensions so handles stay usable on both 600px and 3000px pages.
  const handleRadius = Math.max(5, Math.round(Math.max(page.width, page.height) * 0.01));
  const strokeWidth = Math.max(2, Math.round(Math.max(page.width, page.height) * 0.0035));
  const fontSize = Math.max(16, Math.round(Math.max(page.width, page.height) * 0.028));

  return (
    <div className="arrange" data-testid="page-split-view">
      <div className="arrange-main">
        <div className="toolbar">
          <button type="button" data-testid="back-to-grid" onClick={onBack}>
            ← Grid
          </button>
          {pages.length > 1 ? (
            <select
              aria-label="Page"
              data-testid="page-select"
              value={page.id}
              onChange={(e) => onSelectPage(e.target.value)}
            >
              {pages.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name ?? p.id}
                </option>
              ))}
            </select>
          ) : (
            <span className="label" data-testid="page-name">
              {page.name ?? page.id}
            </span>
          )}
          <span className="muted">
            {page.width}×{page.height} · {drafts.length} splits
          </span>
          <span className="spacer" />
          <button type="button" data-testid="add-split" disabled={locked} onClick={addBox}>
            + Box
          </button>
          <button
            type="button"
            data-testid="split-horizontal"
            disabled={locked || selectedPoly == null}
            onClick={() => splitSelected("horizontal")}
          >
            Split H
          </button>
          <button
            type="button"
            data-testid="split-vertical"
            disabled={locked || selectedPoly == null}
            onClick={() => splitSelected("vertical")}
          >
            Split V
          </button>
          <button
            type="button"
            data-testid="merge-next"
            disabled={locked || selectedIndex == null || selectedIndex >= drafts.length - 1}
            onClick={mergeWithNext}
          >
            Merge next
          </button>
          <button type="button" data-testid="delete-split" disabled={locked || selectedIndex == null} onClick={deleteSelected}>
            Delete
          </button>
          <button
            type="button"
            data-testid="revert-splits"
            disabled={locked || !dirty}
            onClick={() => {
              if (savedChanged) return takeSaved();
              setDrafts(saved);
              clearErrors();
            }}
          >
            Revert
          </button>
          <button
            type="button"
            className="primary"
            data-testid="apply-splits"
            disabled={applyBusy || segmenting || savedChanged}
            onClick={() => void applySplits()}
          >
            {applyBusy ? "Applying…" : dirty ? "Apply splits*" : "Apply splits"}
          </button>
        </div>

        {error ? (
          <p className="error banner" data-testid="split-error">
            {error}
          </p>
        ) : null}
        {savedChanged ? (
          <div className="banner row" role="status" data-testid="saved-splits-changed">
            <span>
              The saved splits of this page changed while you were editing (now {saved.length}). Yours are still shown and not applied.
            </span>
            <button type="button" disabled={applying} onClick={keepMine}>
              Keep mine
            </button>
            <button type="button" disabled={applying} onClick={takeSaved}>
              Take the saved ones
            </button>
          </div>
        ) : null}
        {segmenting ? (
          <div className="banner row" role="status" data-testid="segmenting-status">
            <span>{run.applying ? `Applying splits from ${run.running}…` : `Running ${run.running}…`}</span>
            <button type="button" data-testid="cancel-segment" onClick={() => cancelSegmentRun(page.id)}>
              {run.applying ? "Stop waiting" : "Cancel"}
            </button>
          </div>
        ) : null}

        <div
          ref={stageRef}
          className="page-stage"
          tabIndex={0}
          onKeyDown={onStageKeyDown}
          onClick={(e) => {
            if (e.target === e.currentTarget) setSelectedIndex(null);
          }}
        >
          <div className="page-canvas" style={{ aspectRatio: `${page.width} / ${page.height}` }}>
            <img
              className="page-image"
              data-testid="page-image"
              src={imgSrc}
              alt={page.name ?? page.id}
              draggable={false}
              ref={releaseImg}
            />
            <svg
              ref={svgRef}
              className={`page-overlay${locked ? " locked" : ""}`}
              data-testid="split-overlay"
              viewBox={`0 0 ${page.width} ${page.height}`}
            >
              {drafts.map((item, i) => {
                const poly = item.polygon;
                const isSelected = i === selectedIndex;
                const [cx, cy] = polygonCentroid(poly);
                return (
                  <g key={i}>
                    <polygon
                      className={`split-poly${isSelected ? " selected" : ""}`}
                      data-testid="split-polygon"
                      data-split-index={i}
                      data-selected={isSelected ? "true" : "false"}
                      points={svgPointsAttr(poly)}
                      strokeWidth={isSelected ? strokeWidth * 1.4 : strokeWidth}
                      onPointerDown={(e) => startPolygonDrag(e, i)}
                    />
                    <text
                      className="split-label"
                      x={cx}
                      y={cy}
                      fontSize={fontSize}
                      textAnchor="middle"
                      dominantBaseline="central"
                    >
                      {i + 1}
                    </text>
                  </g>
                );
              })}

              {selectedIndex != null && selectedPoly ? (
                <g>
                  {edgeMidpoints(selectedPoly).map((mid, edgeIdx) => (
                    <circle
                      key={`mid-${edgeIdx}`}
                      className="split-midpoint"
                      data-testid="split-midpoint"
                      data-split-index={selectedIndex}
                      data-edge-index={edgeIdx}
                      cx={mid[0]}
                      cy={mid[1]}
                      r={handleRadius * 0.72}
                      strokeWidth={strokeWidth * 0.8}
                      onClick={(e) => onInsertVertex(e, selectedIndex, edgeIdx, mid)}
                    >
                      <title>Click to add vertex</title>
                    </circle>
                  ))}
                  {selectedPoly.map((pt, vIdx) => (
                    <circle
                      key={`v-${vIdx}`}
                      className="split-vertex"
                      data-testid="split-vertex"
                      data-split-index={selectedIndex}
                      data-vertex-index={vIdx}
                      cx={pt[0]}
                      cy={pt[1]}
                      r={handleRadius}
                      strokeWidth={strokeWidth * 0.9}
                      onPointerDown={(e) => startVertexDrag(e, selectedIndex, vIdx)}
                      onContextMenu={(e) => onRemoveVertex(e, selectedIndex, vIdx)}
                    >
                      <title>Drag to move vertex · right-click to remove</title>
                    </circle>
                  ))}
                </g>
              ) : null}
            </svg>
            {applying || waiting ? (
              <p className="page-applying" role="status" data-testid="applying-status">
                {locked
                  ? `Applying the splits… They cannot be edited until this is done, for ${LOCKED_AT_MOST_MS / 1_000} seconds at most.`
                  : "The core has not answered yet. You can edit the splits again; Apply works again once it has."}
              </p>
            ) : null}
          </div>
        </div>
      </div>

      <aside className="side" data-testid="split-side-panel">
        <h3>Cut polygons ({drafts.length})</h3>
        <p className="muted split-help">
          Drag handles to adjust corners, click midpoints to add vertices, right-click a vertex to remove.
        </p>

        {drafts.length === 0 ? (
          <p className="muted">No splits yet. Run a segment plugin below or click + Box.</p>
        ) : (
          <ol className="split-list" data-testid="split-list">
            {drafts.map((item, i) => {
              const isSelected = i === selectedIndex;
              return (
                <li
                  key={i}
                  className={`split-item${isSelected ? " selected" : ""}`}
                  data-testid="split-list-item"
                  data-split-index={i}
                  onClick={() => setSelectedIndex(i)}
                >
                  <span className="split-item-name">
                    <strong>#{i + 1}</strong> · {item.polygon.length} pts
                    {item.cutId ? <span className="muted"> ({item.cutId})</span> : null}
                  </span>
                  <span className="split-item-actions">
                    <button
                      type="button"
                      data-testid="move-split-up"
                      aria-label={`Move split ${i + 1} earlier`}
                      disabled={locked || i === 0}
                      onClick={(e) => {
                        e.stopPropagation();
                        setDrafts((prev) => moveSplitOrder(prev, i, -1));
                        setSelectedIndex(i - 1);
                      }}
                    >
                      ↑
                    </button>
                    <button
                      type="button"
                      data-testid="move-split-down"
                      aria-label={`Move split ${i + 1} later`}
                      disabled={locked || i === drafts.length - 1}
                      onClick={(e) => {
                        e.stopPropagation();
                        setDrafts((prev) => moveSplitOrder(prev, i, 1));
                        setSelectedIndex(i + 1);
                      }}
                    >
                      ↓
                    </button>
                  </span>
                </li>
              );
            })}
          </ol>
        )}

        {selectedIndex != null && selectedPoly ? (
          <div className="row split-plugin-row">
            <button
              type="button"
              disabled={locked || selectedIndex === 0}
              onClick={() => moveSelectedOrder(-1)}
            >
              Earlier
            </button>
            <button
              type="button"
              disabled={locked || selectedIndex >= drafts.length - 1}
              onClick={() => moveSelectedOrder(1)}
            >
              Later
            </button>
          </div>
        ) : null}

        <hr className="split-sep" />
        <h3>Segmentation plugin</h3>
        {segmentPlugins.length === 0 ? (
          <p className="muted">{missingPluginText(pluginsQuery, "No segment plugin available.")}</p>
        ) : (
          <>
            <label className="field-label">
              Plugin
              <select
                data-testid="segment-plugin-select"
                value={segmentPlugin?.id ?? ""}
                onChange={(e) => {
                  setSelectedPluginId(e.target.value);
                  dismissRun(page.id);
                }}
              >
                {segmentPlugins.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.id}@{p.version}
                  </option>
                ))}
              </select>
            </label>
            {segmentPlugin ? (
              <details className="split-settings">
                <summary>Settings</summary>
                <SettingsForm
                  plugin={segmentPlugin}
                  value={currentSettings}
                  issues={run?.issues ?? NO_ISSUES}
                  disabled={segmenting}
                  onChange={(next) =>
                    setSettingsByPlugin((prev) => ({
                      ...prev,
                      [segmentPlugin.id]: next,
                    }))
                  }
                />
              </details>
            ) : null}
            <button
              type="button"
              data-testid="run-segment"
              disabled={!segmentPlugin || segmenting || locked}
              onClick={() => segmentPlugin && void runSegment(segmentPlugin, currentSettings, true)}
              className="split-confirm"
            >
              {segmenting ? "Segmenting…" : "Re-segment page"}
            </button>
          </>
        )}
      </aside>
    </div>
  );
}
