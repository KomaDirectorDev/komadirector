import type { Schema } from "@komadirector/core-client";
import { type KeyboardEvent, type PointerEvent, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { applyTracker, useProjectDraft } from "../../state/projectDrafts.ts";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { useGapActions, usePlugins, useValidatePluginSettings, useOpeningNow, useShownOpening } from "../../core/queries.ts";
import { SettingsForm } from "../../plugins/SettingsForm.tsx";
import type { Plugin } from "../../plugins/model.ts";
import { normalizeSettingsSchema, pruneHiddenValues, type SettingsIssue } from "../../plugins/settingsSchema.ts";
import { useTrustQuestion } from "../../plugins/useTrustQuestion.ts";
import { useDefaultPlugin } from "../../settings/useDefaultPlugin.ts";
import type { DroppedInput } from "./droppedInputs.ts";
import { useDroppedWithGap } from "./useDroppedWithGap.ts";
import {
  type Mask,
  MaskHistory,
  type Point,
  type Rect,
  clear,
  coverage,
  createMask,
  feather,
  fillPolygon,
  floodFill,
  fullRect,
  invert,
  overlayRgba,
  stampLine,
  toGreyRgba,
  unionRect,
} from "./mask.ts";
import { type GapEndpoint, type GapPair, gapEnds, gapTag, preferredPlugin } from "./model.ts";
import type { PromptFields } from "./promptFields.ts";

export type MaskTool = "brush" | "eraser" | "lasso" | "fill";
type View = "candidate" | "a" | "b";

const TOOLS: readonly [MaskTool, string][] = [
  ["brush", "Brush"],
  ["eraser", "Eraser"],
  ["lasso", "Lasso"],
  ["fill", "Fill"],
];
const TINT = [220, 50, 50, 140] as const;

/** Generate plugins that can regenerate a masked area. */
export function maskPlugins(plugins: readonly Plugin[]): Plugin[] {
  return plugins.filter((p) => p.role === "generate" && p.capabilities.includes("mask"));
}

function defaultSettingsOf(plugin: Plugin | null): Record<string, unknown> {
  if (!plugin) return {};
  const normalized = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities);
  return pruneHiddenValues((plugin.defaultSettings ?? {}) as Record<string, unknown>, normalized.hiddenFields);
}

/** Encode single-channel mask values as a PNG (grey, opaque); the core stores it as one channel. */
async function encodeMask(width: number, height: number, values: Uint8Array): Promise<Blob> {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  try {
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("no 2D canvas");
    ctx.putImageData(new ImageData(toGreyRgba(values) as Uint8ClampedArray<ArrayBuffer>, width, height), 0, 0);
    return await new Promise<Blob>((resolve, reject) =>
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("could not encode the mask"))), "image/png"),
    );
  } finally {
    canvas.width = 0; // release the pixels now, not at garbage collection
    canvas.height = 0;
  }
}

/**
 * Mask editor (FR-10): an overlay on the Fill screen. One full-size image (the candidate, or A
 * or B for reference) under one plain `<canvas>` that shows an off-screen single-channel mask;
 * brush, eraser, lasso, fill, invert, clear; undo keeps changed regions only. Regenerate uploads the
 * mask and queues a job with the candidate as `base`; its results arrive in the gap's staging tray as
 * a new run. Everything is released when the editor closes.
 */
export function MaskEditor({ pair, prompts, candidate, onClose }: {
  pair: GapPair;
  /** The gap's prompt fields: the negative prompt of the inspector goes with the job. */
  prompts: PromptFields;
  candidate: string;
  onClose: () => void;
}) {
  const client = useCoreClient();
  const actions = useGapActions();
  // The mask and its job go to the opening rendered when the user clicked; the chain stops once another
  // one is shown.
  const opening = useShownOpening();
  const openingNow = useOpeningNow();
  const validateSettings = useValidatePluginSettings();
  const plugins = maskPlugins(usePlugins().data?.plugins ?? []);
  const negativePrompt = prompts.valueOf(pair, "negative");

  const [view, setView] = useState<View>("candidate");
  const [tool, setTool] = useState<MaskTool>("brush");
  const [size, setSize] = useState(24);
  const [featherPx, setFeatherPx] = useState(4);
  /** What the user typed here, if anything. Until then the gap's prompt shows, also one saved after the editor opened. */
  const [typedPrompt, setTypedPrompt] = useState<string | null>(null);
  const savedPrompt = pair.gap?.prompt.text ?? "";
  const prompt = typedPrompt ?? savedPrompt;
  const [pluginId, setPluginId] = useState("");
  const [settingsByPlugin, setSettingsByPlugin] = useState<Record<string, Record<string, unknown>>>({});
  const [issues, setIssues] = useState<readonly SettingsIssue[]>([]);
  const [count, setCount] = useState(4);
  const [seedText, setSeedText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const trust = useTrustQuestion();
  const [busy, setBusy] = useState(false);
  const [applies] = useState(applyTracker);
  const [natural, setNatural] = useState<{ width: number; height: number } | null>(null);
  const [lasso, setLasso] = useState<Point[] | null>(null);
  // What the render shows of the mask, refreshed after each edit; the mask itself lives in a ref.
  const [status, setStatus] = useState({ coverage: 0, canUndo: false, canRedo: false });
  useProjectDraft(status.coverage > 0 || status.canUndo || busy || prompt !== savedPrompt, {
    // `status` is a new object after every edit of the mask, so it stands for the pixels.
    label: "the mask (Regenerate)", content: [status, prompt], about: gapEnds(pair.key), gapOnly: true, applying: applies.pending,
  });
  const dropped = (): DroppedInput[] => [
    ...(status.coverage > 0 || status.canUndo ? [{ gap: pair.key, what: "the mask", text: null }] : []),
    ...(prompt !== savedPrompt ? [{ gap: pair.key, what: "the prompt of the masked area", text: prompt }] : []),
  ];
  // While Regenerate sends them they are named only if that fails.
  const reportDropped = useDroppedWithGap(pair, opening, () => (busy ? [] : dropped()));

  const rootRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const maskRef = useRef<Mask | null>(null);
  const historyRef = useRef(new MaskHistory());
  // Lasso points in a ref: pointer events can outrun renders, so state alone would lose the last ones.
  const lassoRef = useRef<Point[] | null>(null);
  const strokeRef = useRef<{ before: Uint8Array; last: Point; dirty: Rect | null; pointer: number } | null>(null);

  const defaultGenerate = useDefaultPlugin("generate");
  const plugin = useMemo(
    () => plugins.find((p) => p.id === pluginId) ?? preferredPlugin(plugins, "generate", ["generate.fake-blend"], defaultGenerate),
    [plugins, pluginId, defaultGenerate],
  );
  const settings = plugin ? (settingsByPlugin[plugin.id] ?? defaultSettingsOf(plugin)) : {};

  const candidateUrl = client.fileUrl(candidate, 0);
  const endpointUrl = (endpoint: GapEndpoint) =>
    endpoint.imageSource.kind === "cut"
      ? client.imageUrl(endpoint.imageSource.cutId, 0, { derived: Boolean(endpoint.imageSource.derived) })
      : client.fileUrl(endpoint.imageSource.relPath, 0);
  const imageUrl =
    view === "candidate"
      ? candidateUrl
      : endpointUrl(view === "a" ? pair.after : pair.before);

  // The candidate's size fixes the mask's size, whichever image is shown.
  useEffect(() => {
    let cancelled = false;
    const probe = new Image();
    probe.onload = () => {
      if (cancelled) return;
      maskRef.current = createMask(probe.naturalWidth, probe.naturalHeight);
      setNatural({ width: probe.naturalWidth, height: probe.naturalHeight });
      probe.removeAttribute("src");
    };
    probe.onerror = () => !cancelled && setError("Could not load the candidate.");
    probe.src = candidateUrl;
    return () => {
      cancelled = true;
      probe.removeAttribute("src");
    };
  }, [candidateUrl]);

  useLayoutEffect(() => {
    rootRef.current?.focus({ preventScroll: true });
    const canvas = canvasRef.current;
    return () => {
      // Memory rule: release the mask and the canvas pixels on close.
      maskRef.current = null;
      if (canvas) {
        canvas.width = 0;
        canvas.height = 0;
      }
    };
  }, []);

  const paint = (rect: Rect | null) => {
    const mask = maskRef.current;
    const ctx = canvasRef.current?.getContext("2d");
    if (!rect || !mask || !ctx) return;
    ctx.putImageData(new ImageData(overlayRgba(mask, rect, TINT) as Uint8ClampedArray<ArrayBuffer>, rect.w, rect.h), rect.x, rect.y);
  };

  // A fresh canvas (first load) gets the whole mask drawn.
  useLayoutEffect(() => {
    if (natural && maskRef.current) paint(fullRect(maskRef.current));
  }, [natural]);

  const refresh = () => {
    const mask = maskRef.current;
    const history = historyRef.current;
    setStatus({ coverage: mask ? coverage(mask) : 0, canUndo: history.canUndo, canRedo: history.canRedo });
  };

  const edit = (change: (mask: Mask) => Rect | null) => {
    const mask = maskRef.current;
    if (!mask) return;
    const before = mask.data.slice();
    const rect = change(mask);
    historyRef.current.record(mask, rect, before);
    paint(rect);
    refresh();
  };

  const toMask = (e: PointerEvent<HTMLCanvasElement>): Point => {
    const canvas = e.currentTarget;
    const box = canvas.getBoundingClientRect();
    return {
      x: ((e.clientX - box.left) / box.width) * canvas.width,
      y: ((e.clientY - box.top) / box.height) * canvas.height,
    };
  };

  const onPointerDown = (e: PointerEvent<HTMLCanvasElement>) => {
    const mask = maskRef.current;
    if (!mask || e.button !== 0 || busy) return;
    const at = toMask(e);
    if (tool === "fill") {
      edit((m) => floodFill(m, at, 255));
      return;
    }
    e.currentTarget.setPointerCapture?.(e.pointerId);
    if (tool === "lasso") {
      lassoRef.current = [at];
      setLasso([at]);
      return;
    }
    const value = tool === "eraser" ? 0 : 255;
    const before = mask.data.slice(); // dropped at pointer up; history keeps the changed region only
    const dirty = stampLine(mask, at, at, size / 2, value);
    strokeRef.current = { before, last: at, dirty, pointer: e.pointerId };
    paint(dirty);
  };

  const onPointerMove = (e: PointerEvent<HTMLCanvasElement>) => {
    const mask = maskRef.current;
    if (!mask) return;
    if (lassoRef.current) {
      const points = [...lassoRef.current, toMask(e)];
      lassoRef.current = points;
      setLasso(points);
      return;
    }
    const stroke = strokeRef.current;
    if (!stroke || stroke.pointer !== e.pointerId) return;
    const at = toMask(e);
    const rect = stampLine(mask, stroke.last, at, size / 2, tool === "eraser" ? 0 : 255);
    stroke.last = at;
    stroke.dirty = unionRect(stroke.dirty, rect);
    paint(rect);
  };

  const onPointerUp = () => {
    const mask = maskRef.current;
    if (lassoRef.current) {
      const points = lassoRef.current;
      lassoRef.current = null;
      setLasso(null);
      edit((m) => fillPolygon(m, points, 255));
      return;
    }
    const stroke = strokeRef.current;
    strokeRef.current = null;
    if (!stroke || !mask) return;
    historyRef.current.record(mask, stroke.dirty, stroke.before);
    refresh();
  };

  const undo = () => {
    const mask = maskRef.current;
    if (mask) paint(historyRef.current.undo(mask));
    refresh();
  };
  const redo = () => {
    const mask = maskRef.current;
    if (mask) paint(historyRef.current.redo(mask));
    refresh();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement;
    const typing = target.tagName === "TEXTAREA" || target.tagName === "INPUT" || target.tagName === "SELECT";
    if (e.key === "Escape") {
      e.preventDefault();
      if (!busy) onClose();
      return;
    }
    if (typing || busy) return; // what is being sent must stay what is on screen
    const mod = e.ctrlKey || e.metaKey;
    if (mod && e.key.toLowerCase() === "z") {
      e.preventDefault();
      if (e.shiftKey) redo();
      else undo();
    } else if (mod && e.key.toLowerCase() === "y") {
      e.preventDefault();
      redo();
    }
  };

  const maskCoverage = status.coverage;
  const clampedCount = Math.min(16, Math.max(1, Math.round(count) || 1));

  const regenerate = () => {
    // The reason of a failure shows in the editor; leaving meanwhile hears it from the tracker.
    applies.track(queue()).catch(() => {
      console.info("mask: Regenerate failed; the mask stays");
      reportDropped(dropped()); // unless its gap went away meanwhile
    });
  };

  const queue = async () => {
    const mask = maskRef.current;
    if (!mask || !plugin) return;
    setError(null);
    setBusy(true);
    try {
      const trimmed = seedText.trim();
      let seed: number | null = null;
      if (trimmed) {
        seed = Number(trimmed);
        if (!Number.isInteger(seed) || seed < 0 || seed >= 2 ** 32) throw new Error("Seed must be an integer between 0 and 4294967295.");
      }
      const hidden = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities).hiddenFields;
      const pruned = pruneHiddenValues(settings, hidden) as Record<string, Schema<"JsonValue">>;
      const check = await validateSettings.mutateAsync({ pluginId: plugin.id, values: pruned });
      if (!check.ok) {
        setIssues(check.issues);
        console.info("mask: settings validation failed; the mask stays");
        reportDropped(dropped()); // unless its gap went away meanwhile
        return;
      }
      setIssues([]);
      if (openingNow() !== opening) return;
      // Typed in the inspector and not saved yet (its save was refused, or is on its way): the job gets what is saved.
      await prompts.save(pair, ["negative"]);
      if (openingNow() !== opening) return;
      const png = await encodeMask(mask.width, mask.height, feather(mask, featherPx));
      const stored = await actions.uploadMask.mutateAsync({ opening, after: pair.after.id, before: pair.before.id, png });
      if (openingNow() !== opening) return;
      await actions.submitJob.mutateAsync({
        opening,
        pluginId: plugin.id,
        gap: [pair.after.id, pair.before.id],
        input: {
          cut_a: pair.after.imagePath,
          cut_b: pair.before.imagePath,
          prompt,
          negative_prompt: negativePrompt,
          count: clampedCount,
          mask: stored.path,
          base: candidate,
        },
        settings: (check.settings ?? pruned) as Record<string, Schema<"JsonValue">>,
        seed,
        tag: `${gapTag(pair.after.id, pair.before.id)} · mask`,
        useCache: true,
      });
      flushSync(onClose); // drawn at once: leaving looks for drafts as soon as this resolves
    } catch (err) {
      if (openingNow() !== opening) return;
      if (plugin) trust.ask(err, plugin.id);
      setError(err instanceof Error ? err.message : String(err));
      throw err;
    } finally {
      setBusy(false);
    }
  };

  // As large as the stage allows at the candidate's aspect ratio (the stage is a size container).
  const canvasStyle = natural
    ? {
        aspectRatio: `${natural.width} / ${natural.height}`,
        width: `min(100cqw, calc(100cqh * ${natural.width} / ${natural.height}))`,
      }
    : undefined;

  return (
    <div className="mask-backdrop" data-testid="mask-editor">
      <div
        className="mask-dialog"
        role="dialog"
        aria-modal="true"
        aria-label="Regenerate with mask"
        tabIndex={-1}
        ref={rootRef}
        onKeyDown={onKeyDown}
      >
        <header className="mask-top">
          <b>Regenerate with mask</b>
          <span className="muted">
            {candidate.split("/").pop()} · gap {pair.after.id} → {pair.before.id}
          </span>
          <span className="spacer" />
          <div className="segmented" role="group" aria-label="Shown image">
            {(
              [
                ["candidate", "Candidate"],
                ["a", "A"],
                ["b", "B"],
              ] as const
            ).map(([id, label]) => (
              <button key={id} type="button" aria-pressed={view === id} data-testid={`mask-view-${id}`} onClick={() => setView(id)}>
                {label}
              </button>
            ))}
          </div>
        </header>

        <div className="mask-body">
          <div className="mask-tools" role="toolbar" aria-label="Mask tools">
            {TOOLS.map(([id, label]) => (
              <button key={id} type="button" aria-pressed={tool === id} data-testid={`mask-tool-${id}`} onClick={() => setTool(id)}>
                {label}
              </button>
            ))}
            <button type="button" data-testid="mask-invert" disabled={!natural || busy} onClick={() => edit(invert)}>
              Invert
            </button>
            <button type="button" data-testid="mask-clear" disabled={!natural || busy} onClick={() => edit(clear)}>
              Clear
            </button>
            <button type="button" data-testid="mask-undo" disabled={!status.canUndo || busy} onClick={undo} title="Undo (Mod+Z)">
              Undo
            </button>
            <button type="button" data-testid="mask-redo" disabled={!status.canRedo || busy} onClick={redo} title="Redo (Mod+Shift+Z)">
              Redo
            </button>
            <label className="mask-size">
              Size {size}
              <input
                type="range"
                min={2}
                max={256}
                value={size}
                data-testid="mask-size"
                onChange={(e) => setSize(Number(e.target.value))}
              />
            </label>
          </div>

          <div className="mask-stage">
            {natural ? (
              <div className="mask-frame" style={canvasStyle} data-testid="mask-frame" data-view={view}>
                <img src={imageUrl} alt={view === "candidate" ? "Candidate" : `Cut ${view.toUpperCase()}`} draggable={false} ref={releaseOnUnmount} />
                <canvas
                  ref={canvasRef}
                  width={natural.width}
                  height={natural.height}
                  data-testid="mask-canvas"
                  data-tool={tool}
                  data-coverage={maskCoverage.toFixed(4)}
                  onPointerDown={onPointerDown}
                  onPointerMove={onPointerMove}
                  onPointerUp={onPointerUp}
                  onPointerCancel={onPointerUp}
                />
                {lasso && lasso.length > 1 ? (
                  <svg viewBox={`0 0 ${natural.width} ${natural.height}`} preserveAspectRatio="none" aria-hidden="true">
                    <polygon points={lasso.map((p) => `${p.x},${p.y}`).join(" ")} />
                  </svg>
                ) : null}
              </div>
            ) : (
              <span className="muted">{error ?? "Loading the candidate…"}</span>
            )}
          </div>

          <aside className="mask-panel" aria-label="Regenerate masked area">
            <span className="label">Regenerate masked area</span>
            <label className="field">
              Prompt (masked area)
              <textarea rows={3} data-testid="mask-prompt" value={prompt} readOnly={busy} onChange={(e) => setTypedPrompt(e.target.value)} />
            </label>
            <label className="field">
              Plugin
              <select
                data-testid="mask-plugin-select"
                value={plugin?.id ?? ""}
                disabled={plugins.length === 0}
                onChange={(e) => {
                  setPluginId(e.target.value);
                  setIssues([]);
                }}
              >
                {plugins.length === 0 ? <option value="">No plugin can use a mask</option> : null}
                {plugins.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.id}
                    {p.unavailableReason ? " (offline)" : ""}
                  </option>
                ))}
              </select>
            </label>
            <div className="row gen-params">
              <label className="inline-field">
                Count
                <input type="number" min={1} max={16} data-testid="mask-count" value={count} onChange={(e) => setCount(Number(e.target.value))} />
              </label>
              <label className="inline-field">
                Seed
                <input
                  type="number"
                  min={0}
                  placeholder="Random"
                  data-testid="mask-seed"
                  value={seedText}
                  onChange={(e) => setSeedText(e.target.value)}
                />
              </label>
            </div>
            <label className="field">
              Feather mask edge {featherPx} px
              <input
                type="range"
                min={0}
                max={32}
                value={featherPx}
                data-testid="mask-feather"
                onChange={(e) => setFeatherPx(Number(e.target.value))}
              />
            </label>
            {plugin ? (
              <SettingsForm
                plugin={plugin}
                value={settings}
                onChange={(next) => {
                  setSettingsByPlugin((prev) => ({ ...prev, [plugin.id]: next }));
                  setIssues([]);
                }}
                issues={issues}
                disabled={busy}
              />
            ) : null}
            <p className="muted hint">Only plugins with the mask capability are listed.</p>
            {error && natural && !trust.answered(error) ? (
              <p className="error banner" data-testid="mask-error">
                {error}
              </p>
            ) : null}
          </aside>
        </div>

        <footer className="mask-bottom">
          <span className="muted" data-testid="mask-status">
            {natural ? `${natural.width}×${natural.height} · ${(maskCoverage * 100).toFixed(1)}% masked` : ""} · undo keeps changed
            regions only
          </span>
          <span className="spacer" />
          <button type="button" data-testid="mask-cancel" disabled={busy} onClick={onClose}>
            Cancel (Esc)
          </button>
          <button
            type="button"
            className="primary"
            data-testid="mask-regenerate"
            disabled={!plugin || plugin.unavailableReason !== null || maskCoverage === 0 || busy}
            title={maskCoverage === 0 ? "Paint the area to regenerate first" : undefined}
            onClick={regenerate}
          >
            {busy ? "Queuing…" : `Regenerate ${clampedCount} → staging area`}
          </button>
        </footer>
      </div>
    </div>
  );
}

function releaseOnUnmount(img: HTMLImageElement | null) {
  return () => img?.removeAttribute("src");
}
