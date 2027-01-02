import {
  DndContext,
  type DragEndEvent,
  type DragMoveEvent,
  type DragStartEvent,
  PointerSensor,
  useDraggable,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import { defaultRangeExtractor, type Range, useVirtualizer } from "@tanstack/react-virtual";
import { type KeyboardEvent, type MouseEvent, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { Cut } from "../../core/queries.ts";
import { useUi } from "../../state/ui.ts";
import type { StepDone } from "./cutUndo.ts";
import {
  type GridLayout,
  type ThumbSize,
  changesOrder,
  dragged,
  dropIndex,
  dropLine,
  keyboardMoveIndex,
  layout,
  moveAnnouncement,
  moveStep,
  moved,
  navigate,
  releaseScrollTop,
  rowCount,
  rowStride,
  select,
} from "./grid.ts";
import { Thumb } from "./Thumb.tsx";

const isMac = typeof navigator !== "undefined" && /Mac/i.test(navigator.platform);

/** Read by screen readers on every cut (dnd-kit's default text describes a keyboard drag it does not have here). */
const INSTRUCTIONS =
  "Arrow keys, Home and End move between cuts; with Shift they select several. " +
  "Alt with an arrow key, Home or End moves the selected cuts. Delete removes them.";

/** The option element of a cut, for `aria-activedescendant`. */
const optionId = (cutId: string): string => `cut-option-${cutId}`;

/** What the cut grid of Arrange shows and reports; it changes nothing by itself. */
export interface CutGridProps {
  cuts: readonly Cut[];
  size: ThumbSize;
  onMove(ids: string[], index: number): void;
  onDelete(ids: string[]): void;
  /** What an Undo or Redo just did: read out, and the first cut that is back comes into view. */
  done: StepDone | null;
}

function useGridMetrics(ref: React.RefObject<HTMLElement | null>) {
  const [width, setWidth] = useState(0);
  const [spacing, setSpacing] = useState<number>();
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const observer = new ResizeObserver(() => setWidth(el.clientWidth));
    observer.observe(el);
    setWidth(el.clientWidth);
    // The same spacing drives virtual row offsets, drag coordinates and the rendered grid.
    const value = Number.parseFloat(getComputedStyle(el).getPropertyValue("--cut-grid-spacing"));
    if (Number.isFinite(value)) setSpacing(value);
    return () => observer.disconnect();
  }, [ref]);
  return { width, spacing };
}

/**
 * All cuts in a virtual grid: only the visible rows (plus a little overscan) are in the DOM.
 * Dragging works on positions, not on DOM targets, so a drop can land on rows that are not rendered.
 */
export function CutGrid({ cuts, size, onMove, onDelete, done }: CutGridProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const { width, spacing } = useGridMetrics(scrollRef);
  const g = layout(width, size, spacing, spacing);
  const order = useMemo(() => cuts.map((c) => c.id), [cuts]);
  const selection = useUi((s) => s.selection);
  const setSelection = useUi((s) => s.setSelection);
  // The cut the keyboard is on. Arrow keys move it; it is shown only while the grid has focus.
  const [active, setActive] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  // Set by a keyboard action: scroll the active cut into view, also after the core reorders the cuts.
  const revealRef = useRef(false);

  // `index`: where the drop line stands (null: no line), in `order` and at `scrollTop`, the cuts
  // and the scroll position it was worked out with.
  const [drag, setDrag] = useState<{
    ids: string[];
    index: number | null;
    order: readonly string[];
    scrollTop: number;
    sourceRow: number;
    pointer: { x: number; y: number } | null;
  } | null>(null);
  const dragRef = useRef<{ ids: string[]; sourceRow: number } | null>(null);
  const pointerRef = useRef<{ x: number; y: number } | null>(null);

  useEffect(() => {
    const track = (event: globalThis.PointerEvent) => {
      if (dragRef.current !== null) {
        pointerRef.current = { x: event.clientX, y: event.clientY };
      }
    };
    window.addEventListener("pointermove", track, true);
    window.addEventListener("pointerup", track, true);
    return () => {
      window.removeEventListener("pointermove", track, true);
      window.removeEventListener("pointerup", track, true);
    };
  }, []);

  const sourceRow = drag?.sourceRow ?? null;
  // While dragging, keep the row of the dragged cell rendered even when auto-scroll moves it out of
  // view: dnd-kit tracks the drag through that element.
  const rangeExtractor = useCallback(
    (range: Range) => {
      const rows = defaultRangeExtractor(range);
      return sourceRow === null || rows.includes(sourceRow) ? rows : [...rows, sourceRow].sort((a, b) => a - b);
    },
    [sourceRow],
  );

  const rows = rowCount(cuts.length, g);
  const virtualizer = useVirtualizer({
    count: rows,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => rowStride(g),
    overscan: 2,
    paddingStart: g.padding,
    paddingEnd: g.padding,
    rangeExtractor,
  });
  // Row height changes with the size control and the window width.
  useLayoutEffect(() => virtualizer.measure(), [virtualizer, g.cellHeight, g.columns]);

  const activeIndex = active === null ? -1 : order.indexOf(active);
  useEffect(() => {
    if (revealRef.current && activeIndex >= 0) virtualizer.scrollToIndex(Math.floor(activeIndex / g.columns), { align: "auto" });
  }, [virtualizer, activeIndex, g.columns]);

  // Only for a step that runs while the grid is shown, not for the last one of an earlier visit.
  const shownDone = useRef(done);
  useEffect(() => {
    const back = done?.back[0];
    // The cuts of this render can still be those from before the step.
    if (done === shownDone.current || (back !== undefined && !order.includes(back))) return;
    shownDone.current = done;
    if (!done) return;
    setAnnouncement(done.text);
    if (back === undefined) return;
    revealRef.current = true;
    setActive(back);
    virtualizer.scrollToIndex(Math.floor(order.indexOf(back) / g.columns), { align: "auto" });
  }, [done, order, virtualizer, g.columns]);

  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 6 } }));

  const clientPoint = (event: DragMoveEvent | DragEndEvent): { x: number; y: number } | null => {
    const start = event.activatorEvent as PointerEvent | null;
    return start ? { x: start.clientX + event.delta.x, y: start.clientY + event.delta.y } : null;
  };
  const toContentPoint = (p: { x: number; y: number } | null, scrollTop = scrollRef.current?.scrollTop ?? 0): { x: number; y: number } | null => {
    const el = scrollRef.current;
    if (!el || !p) return null;
    const rect = el.getBoundingClientRect();
    return { x: p.x - rect.left + el.scrollLeft, y: p.y - rect.top + scrollTop };
  };

  // Cells are not focusable: the listbox keeps focus while cells come and go with scrolling, and
  // points at the active cut with `aria-activedescendant`. A click or a drag puts focus there.
  const focusGrid = () => {
    if (document.activeElement !== scrollRef.current) scrollRef.current?.focus({ preventScroll: true });
  };

  const onDragStart = (event: DragStartEvent) => {
    const id = String(event.active.id);
    revealRef.current = false;
    setActive(id);
    focusGrid();
    const ids = dragged(order, selection, id);
    if (!selection.ids.has(id)) setSelection({ ids: new Set([id]), anchor: id });
    const row = Math.floor(order.indexOf(id) / g.columns);
    dragRef.current = { ids, sourceRow: row };
    pointerRef.current = null;
    setDrag({ ids, index: null, order, scrollTop: scrollRef.current?.scrollTop ?? 0, sourceRow: row, pointer: null });
  };
  const onDragMove = (event: DragMoveEvent) => {
    if (!dragRef.current) return;
    const pointer = pointerRef.current ?? clientPoint(event);
    const scrollTop = scrollRef.current?.scrollTop ?? 0;
    const p = toContentPoint(pointer, scrollTop);
    if (!p) return;
    const index = dropIndex(p.x, p.y, cuts.length, g);
    setDrag((prev) =>
      prev && dragRef.current ? { ...prev, index: changesOrder(order, prev.ids, index) ? index : null, order, scrollTop, pointer } : null,
    );
  };
  const onDragEnd = (event: DragEndEvent) => {
    const ids = dragRef.current?.ids ?? [];
    const pointer = pointerRef.current ?? clientPoint(event);
    dragRef.current = null;
    pointerRef.current = null;
    setDrag(null);
    // `drag` is the state of the last render, so its scroll position is that of the line on screen: an
    // auto-scroll since then does not move the drop away from the line.
    const current = scrollRef.current?.scrollTop ?? 0;
    const scrollTop = releaseScrollTop(drag, order, current);
    const p = toContentPoint(pointer, scrollTop);
    if (!p || ids.length === 0) return;
    const index = dropIndex(p.x, p.y, cuts.length, g);
    if (scrollTop !== current) {
      console.info(`arrange: the grid scrolled from ${scrollTop} to ${current} after the drop line was drawn; dropped at ${index} as before the scroll`);
    }
    if (changesOrder(order, ids, index)) onMove(ids, index);
  };
  const onDragCancel = () => {
    dragRef.current = null;
    pointerRef.current = null;
    setDrag(null);
  };

  const onClickCell = (event: MouseEvent, id: string) => {
    revealRef.current = false;
    setActive(id);
    focusGrid();
    setSelection(select(selection, order, id, { toggle: isMac ? event.metaKey : event.ctrlKey, range: event.shiftKey }));
  };
  const name = (id: string): string => {
    const cut = cuts.find((c) => c.id === id);
    return cut?.name ?? id;
  };
  /** Moves the selection as a drag and drop would: the same `onMove` call, so the same core request. */
  const moveSelection = (key: string): boolean => {
    const step = moveStep(key, order.length, g.columns);
    if (step === null) return false;
    const ids = order.filter((id) => selection.ids.has(id));
    const index = keyboardMoveIndex(order, ids, step);
    if (index === null) {
      if (ids.length > 0) setAnnouncement(ids.length === 1 ? `${name(ids[0]!)} cannot move further.` : "The selected cuts cannot move further.");
      return true;
    }
    revealRef.current = true;
    if (active === null || !selection.ids.has(active)) setActive(step < 0 ? ids[0]! : ids[ids.length - 1]!);
    onMove(ids, index);
    setAnnouncement(moveAnnouncement(moved(order, ids, index), ids, name));
    return true;
  };
  const onKeyDown = (event: KeyboardEvent) => {
    const mod = isMac ? event.metaKey : event.ctrlKey;
    if (event.altKey && !mod) {
      if (moveSelection(event.key)) event.preventDefault();
      return;
    }
    const from = activeIndex >= 0 ? activeIndex : selection.anchor !== null ? order.indexOf(selection.anchor) : -1;
    const step = navigate(event.key, Math.max(0, from), order.length, g.columns);
    // With no cut active yet, the first key lands on the first cut (End on the last).
    const target = from < 0 && step !== null && event.key !== "End" ? 0 : step;
    if (target !== null && !mod) {
      event.preventDefault();
      const id = order[target]!;
      revealRef.current = true;
      setActive(id);
      setSelection(select(selection, order, id, { toggle: false, range: event.shiftKey }));
      return;
    }
    if (mod && event.key.toLowerCase() === "a") {
      event.preventDefault();
      setSelection({ ids: new Set(order), anchor: order[0] ?? null });
    } else if (event.key === "Escape") {
      setSelection({ ids: new Set(), anchor: null });
    } else if ((event.key === "Delete" || event.key === "Backspace") && selection.ids.size > 0) {
      event.preventDefault();
      onDelete(order.filter((id) => selection.ids.has(id)));
    }
  };

  const activeRendered = activeIndex >= 0 && virtualizer.getVirtualItems().some((row) => row.index === Math.floor(activeIndex / g.columns));
  const line = drag?.index != null ? dropLine(drag.index, cuts.length, g) : null;
  const first = drag ? cuts.find((c) => c.id === drag.ids[0]) : undefined;

  return (
    <DndContext
      sensors={sensors}
      accessibility={{ screenReaderInstructions: { draggable: INSTRUCTIONS } }}
      onDragStart={onDragStart}
      onDragMove={onDragMove}
      onDragEnd={onDragEnd}
      onDragCancel={onDragCancel}
    >
      <div
        ref={scrollRef}
        className="cut-grid"
        data-testid="cut-grid"
        tabIndex={0}
        role="listbox"
        aria-multiselectable="true"
        aria-label="Cuts"
        aria-activedescendant={activeRendered ? optionId(active!) : undefined}
        aria-keyshortcuts="Alt+ArrowLeft Alt+ArrowRight Alt+ArrowUp Alt+ArrowDown Alt+Home Alt+End"
        onKeyDown={onKeyDown}
        onClick={(e) => {
          if (e.target === e.currentTarget) setSelection({ ids: new Set(), anchor: null });
        }}
      >
        <div className="cut-grid-content" style={{ height: virtualizer.getTotalSize() }}>
          {virtualizer.getVirtualItems().map((row) => (
            <div key={row.key} className="cut-row" style={{ top: row.start, height: g.cellHeight, left: g.padding, gap: g.gap }}>
              {cuts.slice(row.index * g.columns, (row.index + 1) * g.columns).map((cut, i) => (
                <CutCell
                  key={cut.id}
                  cut={cut}
                  index={row.index * g.columns + i}
                  total={cuts.length}
                  g={g}
                  selected={selection.ids.has(cut.id)}
                  active={cut.id === active}
                  dragging={drag?.ids.includes(cut.id) ?? false}
                  onClick={onClickCell}
                />
              ))}
            </div>
          ))}
          {line ? <div className="drop-line" data-testid="drop-line" style={{ left: line.x - 1.5, top: line.y, height: line.height }} /> : null}
        </div>
      </div>
      <div className="visually-hidden" role="status" aria-live="polite" data-testid="cut-grid-status">
        {announcement}
      </div>
      {drag?.pointer && first ? (
        // Drawn at the pointer rather than with dnd-kit's DragOverlay, which positions itself from the
        // dragged element and goes astray when the virtual grid scrolls under it.
        <div className="drag-preview" data-testid="drag-preview" style={{ left: drag.pointer.x + 12, top: drag.pointer.y + 12, width: g.cellWidth * 0.6 }}>
          <div className="thumb-box" style={{ height: (g.cellHeight - 22) * 0.6 }}>
            <Thumb cutId={first.id} cssWidth={g.cellWidth} derived={first.derived !== null} revision={first.derived} />
          </div>
          {drag.ids.length > 1 ? <span className="badge count">{drag.ids.length}</span> : null}
        </div>
      ) : null}
    </DndContext>
  );
}

function CutCell(props: {
  cut: Cut;
  index: number;
  total: number;
  g: GridLayout;
  selected: boolean;
  active: boolean;
  dragging: boolean;
  onClick(e: MouseEvent, id: string): void;
}) {
  const { cut, index, total, g, selected, active, dragging, onClick } = props;
  const { attributes, listeners, setNodeRef } = useDraggable({ id: cut.id });
  return (
    <div
      ref={setNodeRef}
      {...attributes}
      {...listeners}
      id={optionId(cut.id)}
      role="option"
      aria-roledescription={undefined}
      aria-selected={selected}
      aria-posinset={index + 1}
      aria-setsize={total}
      tabIndex={undefined}
      className={`cut-cell${selected ? " selected" : ""}${active ? " active" : ""}${dragging ? " dragging" : ""}`}
      data-testid="cut-cell"
      data-cut-id={cut.id}
      data-index={index}
      style={{ width: g.cellWidth, height: g.cellHeight }}
      onClick={(e) => onClick(e, cut.id)}
    >
      <div className="thumb-box" style={{ height: g.cellHeight - 22 }}>
        <Thumb cutId={cut.id} cssWidth={g.cellWidth} derived={cut.derived !== null} revision={cut.derived} />
      </div>
      <div className="caption">
        <span className="cut-name">
          {cut.name ?? cut.id}
          {cut.derived ? (
            <span className="pill ok" data-testid="cut-derived-badge">
              cleaned
            </span>
          ) : null}
        </span>
        <span className="muted">{index + 1}</span>
      </div>
    </div>
  );
}
