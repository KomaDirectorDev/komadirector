import { CoreError, type Schema } from "@komadirector/core-client";
import { useMemo, useState } from "react";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { useGapActions, usePlugins, useValidatePluginSettings, useOpeningNow, useShownOpening } from "../../core/queries.ts";
import { SettingsForm } from "../../plugins/SettingsForm.tsx";
import type { Plugin } from "../../plugins/model.ts";
import { normalizeSettingsSchema, pruneHiddenValues, type SettingsIssue } from "../../plugins/settingsSchema.ts";
import { useDefaultPlugin } from "../../settings/useDefaultPlugin.ts";
import { useUi } from "../../state/ui.ts";
import {
  type ClipFit, type GapClip, type GapPair, type ProjectView, clampFrames, defaultClipFrames, describeClip, describeMotionLimits,
  fittedClipSize, gapClips, gapTag, gapUpscales, isVideoFile, preferredPlugin,
} from "./model.ts";

function defaultSettingsOf(plugin: Plugin): Record<string, unknown> {
  const normalized = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities);
  return pruneHiddenValues((plugin.defaultSettings ?? {}) as Record<string, unknown>, normalized.hiddenFields);
}

/** Plays a clip as it is: `<video>` for MP4/WebM, an animated `<img>` for GIF/WebP. */
function ClipPlayer({ path, label }: { path: string; label: string }) {
  const client = useCoreClient();
  const src = client.clipUrl(path);
  return isVideoFile(path) ? (
    <video className="clip-player" data-testid="clip-player" src={src} aria-label={label} controls loop muted playsInline />
  ) : (
    <img className="clip-player" data-testid="clip-player" src={src} alt={label} decoding="async" />
  );
}

/**
 * Fill a gap with a video clip from a `motion` plugin (FR-15): make a clip from A, the chosen stills and B,
 * play the gap's clips, and choose the one that fills the gap (`PUT /gaps/{after}/{before}/clip`).
 */
export function ClipPanel({ pair, project }: { pair: GapPair; project: ProjectView["project"] }) {
  const pluginsQuery = usePlugins();
  const gapActions = useGapActions();
  // Changes name the opening rendered when the user acted.
  const opening = useShownOpening();
  const openingNow = useOpeningNow();
  const validateSettings = useValidatePluginSettings();
  const openTrustDialog = useUi((s) => s.openTrustDialog);
  const motionPlugins = useMemo(
    () => (pluginsQuery.data?.plugins ?? []).filter((p) => p.role === "motion"),
    [pluginsQuery.data],
  );
  const [selectedId, setSelectedId] = useState("");
  const defaultMotion = useDefaultPlugin("motion");
  const plugin = motionPlugins.find((p) => p.id === selectedId) ?? preferredPlugin(motionPlugins, "motion", [], defaultMotion);
  const limits = plugin?.motionLimits ?? null;
  const [framesText, setFramesText] = useState<Record<string, string>>({});
  const frames = clampFrames(
    Number(framesText[plugin?.id ?? ""] ?? defaultClipFrames(limits, project.settings.fps)),
    limits,
  );
  const [settingsByPlugin, setSettingsByPlugin] = useState<Record<string, Record<string, unknown>>>({});
  const [issues, setIssues] = useState<readonly SettingsIssue[]>([]);
  const [throughChosen, setThroughChosen] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const chosen = pair.gap?.chosen ?? [];
  const clips = gapClips(pair.gap);
  const current = pair.gap?.clip ?? null;
  const settings = plugin ? (settingsByPlugin[plugin.id] ?? defaultSettingsOf(plugin)) : {};
  const busy = gapActions.submitJob.isPending || gapActions.setClip.isPending || gapActions.setClipUpscaled.isPending
    || validateSettings.isPending;

  const makeClip = async () => {
    if (!plugin) return;
    setError(null);
    try {
      const hidden = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities).hiddenFields;
      const pruned = pruneHiddenValues(settings, hidden) as Record<string, Schema<"JsonValue">>;
      const check = await validateSettings.mutateAsync({ pluginId: plugin.id, values: pruned });
      if (!check.ok) {
        setIssues(check.issues);
        return;
      }
      setIssues([]);
      if (openingNow() !== opening) return; // validation is app-wide; the project changed meanwhile
      await gapActions.submitJob.mutateAsync({
        opening,
        pluginId: plugin.id,
        gap: [pair.after.id, pair.before.id],
        input: {
          cut_a: pair.after.imagePath,
          cut_b: pair.before.imagePath,
          middle: throughChosen ? chosen : [],
          duration_frames: frames,
          fps: limits?.fps ?? project.settings.fps,
          prompt: pair.gap?.prompt.text ?? "",
        },
        settings: (check.settings ?? pruned) as Record<string, Schema<"JsonValue">>,
        tag: gapTag(pair.after.id, pair.before.id),
        useCache: true,
      });
    } catch (err) {
      if (openingNow() !== opening) return;
      if (err instanceof CoreError && err.type === "ProjectPluginUntrustedError") {
        openTrustDialog(plugin.id);
      }
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const setClip = (path: string | null) => {
    setError(null);
    gapActions.setClip.mutate(
      { opening, after: pair.after.id, before: pair.before.id, path },
      { onError: (err) => setError(err instanceof Error ? err.message : String(err)) },
    );
  };

  if (motionPlugins.length === 0 && clips.length === 0) return null;
  const limitsText = describeMotionLimits(limits);
  return (
    <section className="inspector-block clip-panel" data-testid="clip-panel">
      <div className="block-head">
        <span className="label">Clip</span>
        {current ? <span className="pill ok" data-testid="gap-clip">Filled with a clip</span> : null}
      </div>
      {error ? <p className="error banner" data-testid="clip-error">{error}</p> : null}
      {current ? (
        <div className="clip-current">
          <ClipPlayer path={current.path} label="Clip filling this gap" />
          <p className="muted meta-line" data-testid="gap-clip-meta">
            {[current.plugin, describeClip(current)].filter(Boolean).join(" · ")}
          </p>
          <button type="button" className="mini" data-testid="remove-clip-btn" disabled={busy} onClick={() => setClip(null)}>
            Remove clip
          </button>
          <UpscaleBlock pair={pair} project={project} clip={current} busy={busy} onError={setError} />
        </div>
      ) : null}
      {plugin ? (
        <>
          <div className="row">
            <select aria-label="Motion plugin" data-testid="motion-plugin-select" value={plugin.id} disabled={busy}
              onChange={(e) => { setSelectedId(e.target.value); setIssues([]); }}>
              {motionPlugins.map((p) => (
                <option key={p.id} value={p.id}>{p.id}{p.unavailableReason ? " (offline)" : ""}</option>
              ))}
            </select>
          </div>
          {limitsText ? (
            <p className="muted meta-line" data-testid="motion-limits" title="What this model makes; the clip is fitted into the timeline later">
              Native: {limitsText}
            </p>
          ) : null}
          <div className="row gen-params">
            <label className="inline-field">
              Frames
              <input type="number" data-testid="clip-frames" min={limits?.minFrames ?? 1} max={limits?.maxFrames ?? undefined}
                value={framesText[plugin.id] ?? String(frames)}
                onChange={(e) => setFramesText((prev) => ({ ...prev, [plugin.id]: e.target.value }))}
                onBlur={() => setFramesText((prev) => ({ ...prev, [plugin.id]: String(frames) }))} />
            </label>
            {chosen.length > 0 ? (
              <label className="inline-field">
                <input type="checkbox" data-testid="clip-through-chosen" checked={throughChosen}
                  onChange={(e) => setThroughChosen(e.target.checked)} />
                Through {chosen.length} chosen
              </label>
            ) : null}
          </div>
          <SettingsForm plugin={plugin} value={settings} issues={issues} disabled={busy}
            onChange={(next) => { setSettingsByPlugin((prev) => ({ ...prev, [plugin.id]: next })); setIssues([]); }} />
          <button type="button" data-testid="make-clip-btn" disabled={plugin.unavailableReason !== null || busy}
            onClick={() => void makeClip()}>
            Make clip ({frames} frames)
          </button>
          {plugin.unavailableReason ? <p className="muted meta-line">{plugin.unavailableReason}</p> : null}
        </>
      ) : null}
      {clips.length > 0 ? (
        <ul className="clip-list" data-testid="clip-list">
          {clips.map((clip) => {
            const inUse = current?.path === clip.path;
            return (
              <li key={clip.path} className="clip-item" data-testid="clip-item" data-path={clip.path}>
                {inUse ? null : <ClipPlayer path={clip.path} label={`Clip from ${clip.plugin}`} />}
                <div className="run-summary">
                  <b>{clip.plugin}</b>
                  {clip.elapsedSec !== null ? <span className="muted">{clip.elapsedSec.toFixed(1)} s</span> : null}
                </div>
                {inUse ? (
                  <span className="pill ok" data-testid="clip-in-use">Fills the gap</span>
                ) : (
                  <button type="button" className="mini" data-testid="use-clip-btn" disabled={busy}
                    onClick={() => setClip(clip.path)}>
                    Fill gap with this clip
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}

/**
 * Enlarge the gap's clip for the timeline with an `upscale` plugin, and choose which upscaled copy export plays.
 * The plugin is asked for the size the clip is drawn at: the project frame and the clip item's fit on the timeline.
 * Without a copy, the renderer scales the clip itself.
 */
function UpscaleBlock({ pair, project, clip, busy, onError }: {
  pair: GapPair;
  project: ProjectView["project"];
  clip: GapClip;
  busy: boolean;
  onError: (message: string | null) => void;
}) {
  const pluginsQuery = usePlugins();
  const gapActions = useGapActions();
  // Changes name the opening rendered when the user acted.
  const opening = useShownOpening();
  const upscalePlugins = useMemo(
    () => (pluginsQuery.data?.plugins ?? []).filter((p) => p.role === "upscale"),
    [pluginsQuery.data],
  );
  const [selectedId, setSelectedId] = useState("");
  const defaultUpscale = useDefaultPlugin("upscale");
  const plugin = upscalePlugins.find((p) => p.id === selectedId) ?? preferredPlugin(upscalePlugins, "upscale", [], defaultUpscale);
  const copies = gapUpscales(pair.gap).filter((copy) => copy.path !== clip.path);
  const inUse = clip.upscaled?.path ?? null;
  if (!plugin && copies.length === 0) return null;
  const item = project.timeline.find((entry) => entry.ref === clip.path);
  const fit: ClipFit = item?.fit ?? "contain";
  const target = clip.width && clip.height ? fittedClipSize({ width: clip.width, height: clip.height }, project.settings, fit) : null;
  const fail = (err: unknown) => onError(err instanceof Error ? err.message : String(err));
  const upscale = () => {
    if (!plugin || !target) return;
    onError(null);
    gapActions.submitJob.mutate(
      {
        opening,
        pluginId: plugin.id,
        gap: [pair.after.id, pair.before.id],
        input: { clip: clip.path, width: target.width, height: target.height },
        settings: defaultSettingsOf(plugin) as Record<string, Schema<"JsonValue">>,
        tag: gapTag(pair.after.id, pair.before.id),
        useCache: true,
      },
      { onError: fail },
    );
  };
  const use = (path: string | null) => {
    onError(null);
    gapActions.setClipUpscaled.mutate({ opening, after: pair.after.id, before: pair.before.id, path }, { onError: fail });
  };
  return (
    <div className="clip-upscale" data-testid="clip-upscale">
      {plugin ? (
        <div className="row">
          <select aria-label="Upscale plugin" data-testid="upscale-plugin-select" value={plugin.id} disabled={busy}
            onChange={(e) => setSelectedId(e.target.value)}>
            {upscalePlugins.map((p) => (
              <option key={p.id} value={p.id}>{p.id}{p.unavailableReason ? " (offline)" : ""}</option>
            ))}
          </select>
          <button type="button" className="mini" data-testid="upscale-clip-btn"
            disabled={busy || !target || plugin.unavailableReason !== null}
            title={target ? `${fit} in ${project.settings.width}×${project.settings.height}` : "The clip's size is unknown"}
            onClick={upscale}>
            {target ? `Upscale to ${target.width}×${target.height}` : "Upscale"}
          </button>
        </div>
      ) : null}
      {copies.length > 0 ? (
        <ul className="clip-list" data-testid="upscale-list">
          {copies.map((copy) => (
            <li key={copy.path} className="clip-item" data-testid="upscale-item" data-path={copy.path}>
              <div className="run-summary">
                <b>{copy.plugin}</b>
                {copy.elapsedSec !== null ? <span className="muted">{copy.elapsedSec.toFixed(1)} s</span> : null}
              </div>
              {copy.path === inUse ? (
                <>
                  <span className="pill ok" data-testid="upscale-in-use">Export plays this</span>
                  <button type="button" className="mini" data-testid="drop-upscale-btn" disabled={busy} onClick={() => use(null)}>
                    Use the original
                  </button>
                </>
              ) : (
                <button type="button" className="mini" data-testid="use-upscale-btn" disabled={busy} onClick={() => use(copy.path)}>
                  Export this upscale
                </button>
              )}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
