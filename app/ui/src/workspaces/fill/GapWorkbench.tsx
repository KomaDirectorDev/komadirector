import { useState } from "react";
import { type ProjectView, useGapActions, useGapEvaluations, usePlugins, useShownOpening } from "../../core/queries.ts";
import { useUi } from "../../state/ui.ts";
import { KeyPositionStrip } from "./KeyPositionStrip.tsx";
import { MaskEditor, maskPlugins } from "./MaskEditor.tsx";
import type { PromptFields } from "./promptFields.ts";
import { type ImageSource, StageImage } from "./StageImage.tsx";
import {
  type CandidateEvaluation,
  type CandidateSort,
  type GapPair,
  type GapPositions,
  acceptCandidate,
  candidateScore,
  evaluationsByCandidate,
  formatScore,
  isClipCandidate,
  isKeyFrame,
  keyFrameHint,
  moveChosen,
  removeChosen,
  sortCandidates,
  stagingCandidates,
} from "./model.ts";

type FlipSlot = "a" | "candidate" | "b";
type OnionBase = "a" | "b";

/**
 * Gap workbench: A | candidate | B stage (side-by-side, flip, onion skin), non-blocking
 * staging tray (accept / discard / keep), ordered chosen sequence (FR-6, FR-9), and the mask
 * editor overlay for regenerating part of a candidate (FR-10). Evaluate
 * plugins' scores and comments show on the candidates, which can be sorted by score (FR-13).
 * `project` is the project shown, which `pair` and `positions` come from.
 */
export function GapWorkbench({ pair, positions, project, prompts }: {
  pair: GapPair;
  positions: GapPositions;
  project: ProjectView;
  /** For the mask editor, which sends the gap's negative prompt. */
  prompts: PromptFields;
}) {
  const actions = useGapActions();
  // Changes name the opening rendered when the user acts.
  const opening = useShownOpening();
  const keptCandidates = useUi((s) => s.keptCandidates);
  const toggleKeptCandidate = useUi((s) => s.toggleKeptCandidate);

  // In the shared store, so an assistant agent can switch it too.
  const mode = useUi((s) => s.compareMode);
  const setMode = useUi((s) => s.setCompareMode);
  const [flipSlot, setFlipSlot] = useState<FlipSlot>("candidate");
  const [onionBase, setOnionBase] = useState<OnionBase>("a");
  const [onionOpacity, setOnionOpacity] = useState(50);
  const [focusedByGap, setFocusedByGap] = useState<Record<string, string>>({});
  const [frameByGap, setFrameByGap] = useState<Record<string, string>>({});
  const [sort, setSort] = useState<CandidateSort>("generated");
  const evaluations = useGapEvaluations(pair.after.id, pair.before.id).data ?? [];
  const verdicts = evaluationsByCandidate(evaluations);
  const [maskTarget, setMaskTarget] = useState<{ gap: string; path: string } | null>(null);
  // The mask went away with its gap, so its editor is closed: coming back must not open an empty one.
  if (maskTarget && maskTarget.gap !== pair.key) {
    console.info("fill: the mask editor is closed, another gap is shown");
    setMaskTarget(null);
  }
  // The mask button shows only when some plugin can use a mask.
  const canMask = maskPlugins(usePlugins().data?.plugins ?? []).length > 0;

  const candidates = stagingCandidates(pair.gap);
  const generatedNumber = new Map(candidates.map((c, i) => [c.path, i + 1]));
  const trayCandidates = sortCandidates(candidates, verdicts, sort);
  const chosen = pair.gap?.chosen ?? [];
  const gapId = pair.gap?.id;
  const middleKey = gapId ? positions.keys.find((key) => key.parentGapId === gapId) : undefined;
  const requestedFocus = focusedByGap[pair.key] ?? null;
  const focusedPath =
    (requestedFocus && (candidates.some((c) => c.path === requestedFocus) || chosen.includes(requestedFocus))
      ? requestedFocus
      : null) ??
    middleKey?.source ??
    chosen[0] ??
    candidates[0]?.path ??
    null;

  const setFocus = (path: string) => setFocusedByGap((prev) => ({ ...prev, [pair.key]: path }));

  const cutASource: ImageSource = pair.after.imageSource;
  const cutBSource: ImageSource = pair.before.imageSource;
  const candidateSource: ImageSource | null = focusedPath ? { kind: "file", relPath: focusedPath } : null;
  const displayedKey = positions.keys.find((key) => key.source === focusedPath);
  // A motion output is a clip: it cannot be chosen or made a key until clips go on the timeline.
  const focusedIsClip = candidates.some((c) => c.path === focusedPath && isClipCandidate(c));
  const isSplit = Boolean(pair.gap?.children.length);
  const canMakeKey = focusedPath !== null && chosen.includes(focusedPath) && !isSplit && !displayedKey && !focusedIsClip;
  const duration = positions.span;
  const frameText = frameByGap[pair.key] ?? (duration === undefined ? "" : String(Math.max(1, Math.floor(duration / 2))));
  const frame = Number(frameText);
  const validFrame = isKeyFrame(frame, duration);

  const isChosen = focusedPath !== null && chosen.includes(focusedPath);
  const isKept = focusedPath !== null && keptCandidates.has(focusedPath);
  const isStagingCandidate = focusedPath !== null && candidates.some((c) => c.path === focusedPath);
  const busy = actions.setChosen.isPending || actions.discardCandidate.isPending || actions.acceptKey.isPending;

  const handleAccept = () => {
    if (!focusedPath || isChosen) return;
    actions.setChosen.mutate({
      opening,
      after: pair.after.id,
      before: pair.before.id,
      chosen: acceptCandidate(chosen, focusedPath),
    });
  };

  const handleDiscard = () => {
    if (!focusedPath) return;
    actions.discardCandidate.mutate({
      opening,
      after: pair.after.id,
      before: pair.before.id,
      path: focusedPath,
    });
  };

  const error = actions.setChosen.error ?? actions.discardCandidate.error ?? actions.acceptKey.error;

  return (
    <section className="fill-workbench" data-testid="gap-workbench">
      <header className="workbench-head">
        <div className="workbench-title">
          <strong data-testid="active-gap-title">
            {pair.after.name ?? pair.after.id} → {pair.before.name ?? pair.before.id}
          </strong>
          <span className="muted">
            {" "}
            · {pair.after.id} → {pair.before.id}
          </span>
        </div>
        <div className="segmented" role="group" aria-label="Compare mode" data-testid="compare-mode">
          {(
            [
              ["side-by-side", "Side by side"],
              ["flip", "Flip"],
              ["onion", "Onion skin"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              aria-pressed={mode === id}
              data-testid={`compare-${id}`}
              onClick={() => setMode(id)}
            >
              {label}
            </button>
          ))}
        </div>
      </header>

      {error ? <p className="error banner">{error.message}</p> : null}

      <div className="compare-stage" data-testid="compare-stage" data-mode={mode}>
        {mode === "side-by-side" ? (
          <div className="side-by-side">
            <div className="stage-pane">
              <span className="pane-label">A · {pair.after.id}</span>
              <div className="pane-frame">
                <StageImage
                  source={cutASource}
                  cssWidth={220}
                  maxTier={512}
                  alt={`${pair.after.kind === "key" ? "Key" : "Cut"} ${pair.after.id}`}
                />
              </div>
            </div>
            <div className="stage-pane">
              <span className="pane-label" data-testid="middle-stage-label">
                {displayedKey ? `Key ${displayedKey.id} · frame ${displayedKey.frameInGap}` : focusedPath ? "Candidate" : "Gap"}
              </span>
              <div className="pane-frame" data-testid="stage-candidate-frame">
                {candidateSource ? (
                  <StageImage source={candidateSource} cssWidth={220} maxTier={512} alt="Focused candidate" />
                ) : (
                  <span className="muted" data-testid="stage-empty-candidate">
                    No key or candidate yet
                  </span>
                )}
              </div>
            </div>
            <div className="stage-pane">
              <span className="pane-label">B · {pair.before.id}</span>
              <div className="pane-frame">
                <StageImage
                  source={cutBSource}
                  cssWidth={220}
                  maxTier={512}
                  alt={`${pair.before.kind === "key" ? "Key" : "Cut"} ${pair.before.id}`}
                />
              </div>
            </div>
          </div>
        ) : null}

        {mode === "flip" ? (
          <div className="single-compare">
            <div className="compare-controls">
              <div className="segmented" role="group" aria-label="Flip frame">
                <button type="button" aria-pressed={flipSlot === "a"} data-testid="flip-a" onClick={() => setFlipSlot("a")}>
                  A ({pair.after.id})
                </button>
                <button
                  type="button"
                  aria-pressed={flipSlot === "candidate"}
                  data-testid="flip-candidate"
                  onClick={() => setFlipSlot("candidate")}
                >
                  Candidate
                </button>
                <button type="button" aria-pressed={flipSlot === "b"} data-testid="flip-b" onClick={() => setFlipSlot("b")}>
                  B ({pair.before.id})
                </button>
              </div>
            </div>
            <div className="pane-frame single" data-testid="flip-frame" data-slot={flipSlot}>
              {flipSlot === "a" ? (
                <StageImage
                  source={cutASource}
                  cssWidth={640}
                  maxTier={1024}
                  alt={`${pair.after.kind === "key" ? "Key" : "Cut"} ${pair.after.id}`}
                />
              ) : flipSlot === "b" ? (
                <StageImage
                  source={cutBSource}
                  cssWidth={640}
                  maxTier={1024}
                  alt={`${pair.before.kind === "key" ? "Key" : "Cut"} ${pair.before.id}`}
                />
              ) : candidateSource ? (
                <StageImage source={candidateSource} cssWidth={640} maxTier={1024} alt="Focused candidate" />
              ) : (
                <span className="muted">No candidate yet</span>
              )}
            </div>
          </div>
        ) : null}

        {mode === "onion" ? (
          <div className="single-compare">
            <div className="compare-controls">
              <div className="segmented" role="group" aria-label="Onion base">
                <button type="button" aria-pressed={onionBase === "a"} data-testid="onion-base-a" onClick={() => setOnionBase("a")}>
                  Base A
                </button>
                <button type="button" aria-pressed={onionBase === "b"} data-testid="onion-base-b" onClick={() => setOnionBase("b")}>
                  Base B
                </button>
              </div>
              <label className="onion-slider">
                Opacity {onionOpacity}%
                <input
                  type="range"
                  min={0}
                  max={100}
                  value={onionOpacity}
                  data-testid="onion-opacity"
                  onChange={(e) => setOnionOpacity(Number(e.target.value))}
                />
              </label>
            </div>
            <div className="pane-frame single" data-testid="onion-frame">
              <StageImage
                source={onionBase === "a" ? cutASource : cutBSource}
                cssWidth={640}
                maxTier={1024}
                alt={`Base cut ${onionBase}`}
              />
              {candidateSource ? (
                <StageImage
                  source={candidateSource}
                  cssWidth={640}
                  maxTier={1024}
                  alt="Candidate overlay"
                  className="thumb onion-overlay"
                  style={{ opacity: onionOpacity / 100 }}
                />
              ) : null}
            </div>
          </div>
        ) : null}
      </div>

      <KeyPositionStrip key={pair.key} pair={pair} project={project} />

      {focusedPath && verdicts.has(focusedPath) ? <CandidateVerdicts evaluations={verdicts.get(focusedPath)!} /> : null}

      <section className="staging-section" data-testid="staging-tray">
        <div className="section-head">
          <span className="label">Staging ({candidates.length})</span>
          {evaluations.length > 0 ? (
            <label className="inline-field">
              Sort
              <select
                aria-label="Sort candidates"
                data-testid="candidate-sort"
                value={sort}
                onChange={(e) => setSort(e.target.value as CandidateSort)}
              >
                <option value="generated">Newest first</option>
                <option value="score">Best score first</option>
              </select>
            </label>
          ) : null}
          <span className="spacer" />
          <button
            type="button"
            className="primary"
            data-testid="candidate-accept"
            disabled={!focusedPath || isChosen || busy || focusedIsClip}
            title={focusedIsClip ? "Clips cannot be accepted yet: the timeline places still images only" : undefined}
            onClick={handleAccept}
          >
            {isChosen ? "✓ Accepted" : "✓ Accept"}
          </button>
          <button
            type="button"
            data-testid="candidate-keep"
            aria-pressed={isKept}
            disabled={!focusedPath}
            onClick={() => focusedPath && toggleKeptCandidate(focusedPath)}
          >
            {isKept ? "★ Kept" : "★ Keep"}
          </button>
          {canMask ? (
            <button
              type="button"
              data-testid="candidate-mask"
              disabled={!focusedPath}
              title="Paint the area of this candidate to regenerate"
              onClick={() => focusedPath && setMaskTarget({ gap: pair.key, path: focusedPath })}
            >
              ✎ Mask
            </button>
          ) : null}
          <button
            type="button"
            data-testid="candidate-discard"
            disabled={!isStagingCandidate || busy}
            onClick={handleDiscard}
          >
            ✗ Discard
          </button>
        </div>
        {candidates.length === 0 ? (
          <p className="muted empty-tray" data-testid="staging-empty">
            No candidates in staging. Generate candidates for this gap.
          </p>
        ) : (
          <div className="tray-list">
            {trayCandidates.map((cand) => {
              const selected = focusedPath === cand.path;
              const candChosen = chosen.includes(cand.path);
              const candKept = keptCandidates.has(cand.path);
              const candVerdicts = verdicts.get(cand.path);
              const score = candidateScore(candVerdicts);
              return (
                <button
                  key={cand.path}
                  type="button"
                  className={`cand-chip${selected ? " selected" : ""}`}
                  data-testid="candidate-item"
                  data-path={cand.path}
                  aria-pressed={selected}
                  title={candVerdicts ? verdictTitle(candVerdicts) : undefined}
                  onClick={() => setFocus(cand.path)}
                >
                  <div className="cand-thumb">
                    <StageImage source={{ kind: "file", relPath: cand.path }} cssWidth={88} maxTier={256} />
                    {candVerdicts ? (
                      <span className="cand-score" data-testid="candidate-score">
                        {formatScore(score)}
                      </span>
                    ) : null}
                  </div>
                  <div className="cand-meta">
                    <span>#{generatedNumber.get(cand.path)}</span>
                    {candChosen ? <span className="pill ok">✓</span> : null}
                    {candKept ? <span className="pill warn">★</span> : null}
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </section>

      <section className="chosen-section" data-testid="chosen-sequence">
        <div className="section-head">
          <span className="label">Chosen sequence ({chosen.length})</span>
          {canMakeKey ? (
            <div className="key-creation">
              <label className="inline-field">
                Key frame
                <input
                  type="number"
                  min={1}
                  max={duration !== undefined ? Math.max(1, duration - 1) : undefined}
                  value={frameText}
                  aria-describedby="key-frame-hint"
                  onChange={(event) =>
                    setFrameByGap((prev) => ({ ...prev, [pair.key]: event.target.value }))}
                />
              </label>
              <button type="button" className="mini" disabled={busy || !validFrame} onClick={() =>
                actions.acceptKey.mutate({ opening, after: pair.after.id, before: pair.before.id, path: focusedPath, timeFrames: frame })
              }>Make key</button>
            </div>
          ) : null}
        </div>
        {canMakeKey ? (
          <p id="key-frame-hint" className="muted meta-line key-frame-hint" role="status" data-testid="key-frame-hint">
            {keyFrameHint(project, pair, duration, focusedPath, frame)}
          </p>
        ) : null}
        {chosen.length === 0 ? (
          <p className="muted empty-tray" data-testid="chosen-empty">
            No candidate chosen for this gap yet.
          </p>
        ) : (
          <div className="tray-list">
            {chosen.map((path, index) => (
              <div key={path} className="chosen-card" data-testid="chosen-item" data-path={path}>
                <button type="button" className="chosen-preview" onClick={() => setFocus(path)}>
                  <StageImage source={{ kind: "file", relPath: path }} cssWidth={76} maxTier={256} />
                </button>
                <div className="chosen-controls">
                  <span className="muted">#{index + 1}</span>
                  <button
                    type="button"
                    className="mini"
                    aria-label="Move earlier"
                    data-testid="chosen-move-left"
                    disabled={index === 0 || busy}
                    onClick={() =>
                      actions.setChosen.mutate({
                        opening,
                        after: pair.after.id,
                        before: pair.before.id,
                        chosen: moveChosen(chosen, index, -1),
                      })
                    }
                  >
                    ←
                  </button>
                  <button
                    type="button"
                    className="mini"
                    aria-label="Move later"
                    data-testid="chosen-move-right"
                    disabled={index === chosen.length - 1 || busy}
                    onClick={() =>
                      actions.setChosen.mutate({
                        opening,
                        after: pair.after.id,
                        before: pair.before.id,
                        chosen: moveChosen(chosen, index, 1),
                      })
                    }
                  >
                    →
                  </button>
                  <button
                    type="button"
                    className="mini"
                    aria-label="Remove from chosen"
                    data-testid="chosen-remove"
                    disabled={busy}
                    onClick={() =>
                      actions.setChosen.mutate({
                        opening,
                        after: pair.after.id,
                        before: pair.before.id,
                        chosen: removeChosen(chosen, path),
                      })
                    }
                  >
                    ×
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {maskTarget && maskTarget.gap === pair.key ? (
        <MaskEditor pair={pair} prompts={prompts} candidate={maskTarget.path} onClose={() => setMaskTarget(null)} />
      ) : null}
    </section>
  );
}

/** Tooltip on a staging chip: each plugin's score and comment. */
function verdictTitle(evaluations: readonly CandidateEvaluation[]): string {
  return evaluations.map((e) => `${e.plugin}: ${formatScore(e.score)}${e.comment ? ` · ${e.comment}` : ""}`).join("\n");
}

const CHECK_MARK: Record<string, string> = { satisfied: "✓", missed: "✗", unsure: "?" };

/** The focused candidate's verdicts: score, comment and intent checklist per evaluate plugin (FR-13). */
function CandidateVerdicts({ evaluations }: { evaluations: readonly CandidateEvaluation[] }) {
  return (
    <section className="candidate-verdicts" data-testid="candidate-evaluation" aria-label="Evaluation">
      {evaluations.map((e) => (
        <div key={e.plugin} className="verdict" data-testid="candidate-verdict" data-plugin={e.plugin}>
          <div className="verdict-head">
            <b className="verdict-score" data-testid="verdict-score">
              {formatScore(e.score)}
            </b>
            <span className="muted">{e.plugin}</span>
          </div>
          {e.comment ? (
            <p className="verdict-comment" data-testid="verdict-comment">
              {e.comment}
            </p>
          ) : null}
          {e.checklist.length > 0 ? (
            <ul className="verdict-checklist" data-testid="verdict-checklist">
              {e.checklist.map((item) => (
                <li key={item.id} data-status={item.status}>
                  <span className={`check ${item.status}`}>{CHECK_MARK[item.status] ?? "?"}</span> {item.id}
                  {item.reason ? <span className="muted"> · {item.reason}</span> : null}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ))}
    </section>
  );
}
