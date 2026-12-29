import { useVirtualizer } from "@tanstack/react-virtual";
import { type CSSProperties, useMemo, useRef } from "react";
import { CUT_DRAG_TYPE } from "../../assistant/editor.ts";
import type { Cut } from "../../core/queries.ts";
import type { Job } from "../../jobs/model.ts";
import { useUi } from "../../state/ui.ts";
import { StageImage } from "./StageImage.tsx";
import { GAP_CLASS_LABELS, GAP_CLASS_SHORT, type GapPair, gapJobs, gapStatusSummary } from "./model.ts";

type StripRow =
  | { kind: "cut"; cut: Cut; index: number; nextPair: GapPair | null; prevPair: GapPair | null }
  | { kind: "gap"; pair: GapPair };

const CUT_ROW_HEIGHT = 76;
const GAP_ROW_HEIGHT = 48;

export interface CutStripProps {
  cuts: readonly Cut[];
  gaps: readonly GapPair[];
  active: GapPair | null;
  jobs: readonly Job[];
}

/**
 * Vertical virtualized cut + gap strip on the left of the Fill workspace.
 * Interleaves cuts with gap rows showing live status and batch-selection checkboxes.
 */
export function CutStrip({ cuts, gaps, active, jobs }: CutStripProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const setActiveGap = useUi((s) => s.setActiveGap);
  const selectedGaps = useUi((s) => s.selectedGaps);
  const toggleGapSelected = useUi((s) => s.toggleGapSelected);
  const setSelectedGaps = useUi((s) => s.setSelectedGaps);
  const clearSelectedGaps = useUi((s) => s.clearSelectedGaps);

  const rows = useMemo<StripRow[]>(() => {
    const byIndex = new Map<number, GapPair[]>();
    for (const pair of gaps) {
      const list = byIndex.get(pair.index);
      if (list) list.push(pair);
      else byIndex.set(pair.index, [pair]);
    }
    const out: StripRow[] = [];
    for (let i = 0; i < cuts.length; i++) {
      const cut = cuts[i]!;
      const owned = byIndex.get(i) ?? [];
      out.push({
        kind: "cut",
        cut,
        index: i,
        nextPair: owned[0] ?? null,
        prevPair: i > 0 ? (byIndex.get(i - 1)?.[0] ?? null) : null,
      });
      for (const pair of owned) {
        out.push({ kind: "gap", pair });
      }
    }
    return out;
  }, [cuts, gaps]);

  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: (i) => (rows[i]?.kind === "cut" ? CUT_ROW_HEIGHT : GAP_ROW_HEIGHT),
    overscan: 4,
    getItemKey: (i) => {
      const row = rows[i];
      if (!row) return i;
      return row.kind === "cut" ? `cut:${row.cut.id}` : `gap:${row.pair.key}`;
    },
  });

  const selectGap = (pair: GapPair) => setActiveGap([pair.after.id, pair.before.id]);

  return (
    <aside className="fill-strip" aria-label="Cuts and gaps" data-testid="cut-strip">
      <header className="strip-head">
        <span className="label">{gaps.length} gaps</span>
        <span className="spacer" />
        <button
          type="button"
          className="mini"
          data-testid="batch-select-all"
          disabled={gaps.length === 0}
          onClick={() => setSelectedGaps(gaps.map((g) => g.key))}
        >
          All
        </button>
        <button
          type="button"
          className="mini"
          data-testid="batch-clear"
          disabled={selectedGaps.size === 0}
          onClick={clearSelectedGaps}
        >
          None
        </button>
      </header>
      <div className="strip-scroll" ref={scrollRef} data-testid="cut-strip-scroll">
        <div className="strip-content" style={{ height: virtualizer.getTotalSize() }}>
          {virtualizer.getVirtualItems().map((item) => {
            const row = rows[item.index];
            if (!row) return null;
            if (row.kind === "cut") {
              const target = row.nextPair ?? row.prevPair;
              return (
                <div
                  key={item.key}
                  className="strip-cut"
                  data-testid="strip-cut"
                  data-cut-id={row.cut.id}
                  style={{ top: item.start, height: item.size }}
                  onClick={() => target && selectGap(target)}
                  // Dragged into the assistant dock, the cut becomes a chip in the message: its id only.
                  draggable
                  onDragStart={(e) => {
                    e.dataTransfer.setData(CUT_DRAG_TYPE, row.cut.id);
                    e.dataTransfer.effectAllowed = "copy";
                  }}
                >
                  <div className="strip-thumb">
                    <StageImage
                      source={{ kind: "cut", cutId: row.cut.id, derived: row.cut.derived !== null }}
                      cssWidth={52}
                      maxTier={128}
                    />
                  </div>
                  <div className="strip-meta">
                    <span className="strip-name">{row.cut.name ?? row.cut.id}</span>
                    <span className="muted">
                      #{row.index + 1} · {row.cut.id}
                    </span>
                  </div>
                </div>
              );
            }
            const pair = row.pair;
            const isActive = active?.key === pair.key;
            const isSelected = selectedGaps.has(pair.key);
            const summary = gapStatusSummary(pair, gapJobs(jobs, pair.after.id, pair.before.id));
            const rowStyle: CSSProperties = {
              top: item.start,
              height: item.size,
              ...(pair.depth > 0 ? ({ "--gap-depth": Math.min(pair.depth, 6) } as CSSProperties) : undefined),
            };
            return (
              <div
                key={item.key}
                className={`strip-gap${isActive ? " active" : ""}${pair.depth > 0 ? " nested" : ""}`}
                data-testid="gap-row"
                data-gap-key={pair.key}
                data-gap-depth={pair.depth}
                data-active={isActive ? "true" : "false"}
                style={rowStyle}
              >
                <input
                  type="checkbox"
                  data-testid="gap-batch-check"
                  aria-label={`Select gap ${pair.after.id} to ${pair.before.id}`}
                  checked={isSelected}
                  onChange={() => toggleGapSelected(pair.key)}
                />
                <button
                  type="button"
                  className="gap-select"
                  data-testid="gap-select"
                  aria-current={isActive ? "true" : undefined}
                  onClick={() => selectGap(pair)}
                >
                  <span className="gap-pair">
                    {pair.after.id} → {pair.before.id}
                  </span>
                  {pair.gap?.gapClass ? (
                    <span
                      className="pill gap-class"
                      data-testid="gap-class-badge"
                      data-gap-class={pair.gap.gapClass.value}
                      title={GAP_CLASS_LABELS[pair.gap.gapClass.value]}
                    >
                      {GAP_CLASS_SHORT[pair.gap.gapClass.value]}
                    </span>
                  ) : null}
                  <span className={`pill ${summary.tone}`} data-testid="gap-status">
                    {summary.text}
                  </span>
                </button>
              </div>
            );
          })}
        </div>
      </div>
    </aside>
  );
}
