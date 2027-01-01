import { call } from "@komadirector/core-client";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { coreKey } from "../../core/coreLaunch.ts";
import { openingOf } from "../../core/projectScope.ts";
import { inOpening, keys, type ProjectView, useJobActions, useJobs, usePlugins, useRenderRuns } from "../../core/queries.ts";
import { canCancel, type JobList, jobDetail, upsert } from "../../jobs/model.ts";
import { useDefaultPlugin } from "../../settings/useDefaultPlugin.ts";
import { missingPluginText } from "../../plugins/model.ts";
import { PluginUnavailable } from "../../plugins/PluginUnavailable.tsx";
import { SettingsForm } from "../../plugins/SettingsForm.tsx";
import { getShell } from "../../shell/index.ts";
import { useUi } from "../../state/ui.ts";
import {
  defaultRenderPlugin,
  lastDestination,
  outputPath,
  parentFolder,
  rememberDestination,
  resolveExportEntry,
  sizeLabel,
  sizeOptions,
  suggestedVideoName,
  videoExtension,
} from "./export.ts";

/**
 * Export (FR-17; wireframe "Export (role: render)"): plugin, size, fps and the plugin's own
 * settings, then "Render video", which the core runs as a job. Progress, cancel and the result
 * show here and in the job drawer. An out-of-date timeline says so here with Rebuild, and
 * "Render video" asks before rendering it as it is. "Save video as…" chooses where the video is
 * saved, using the finished render's actual extension. The render's job and saved video live
 * in the UI store, so leaving the Timeline workspace during or after a render loses neither.
 * Render, cancel and save name `opening`, the opening rendered when the user clicked.
 */
export function ExportPanel({
  folder,
  opening,
  project,
  untitled,
  outOfDate,
  building,
  onRebuild,
}: {
  folder: string;
  opening: string;
  project: ProjectView["project"];
  untitled: boolean;
  outOfDate: boolean;
  building: boolean;
  onRebuild: () => void;
}) {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const pluginsQuery = usePlugins();
  const plugins = pluginsQuery.data?.plugins ?? [];
  const renderPlugins = plugins.filter((p) => p.role === "render");
  const [chosenId, setChosenId] = useState<string | null>(null);
  const defaultRender = useDefaultPlugin("render");
  const plugin = renderPlugins.find((p) => p.id === chosenId) ?? defaultRenderPlugin(renderPlugins, defaultRender);
  const [settingsById, setSettingsById] = useState<Record<string, Record<string, unknown>>>({});
  const settings = plugin ? (settingsById[plugin.id] ?? ((plugin.defaultSettings ?? {}) as Record<string, unknown>)) : {};
  const sizes = sizeOptions(project.settings);
  const [sizeIndex, setSizeIndex] = useState(0);
  const size = sizes[sizeIndex] ?? sizes[0]!;
  const [fps, setFps] = useState<number | null>(null);
  const chosenFps = fps ?? project.settings.fps;
  const jobId = useUi((s) => s.exportState.jobId);
  const setJobId = useUi((s) => s.setExportJob);
  const jobs = useJobs().data?.jobs ?? [];
  const renderRuns = useRenderRuns(folder).data?.runs ?? [];
  const entry = resolveExportEntry(jobs, renderRuns, jobId);
  const { cancel, saveAgain } = useJobActions();
  const savedVideo = useUi((s) => s.exportState.saved);
  const setSavedVideo = useUi((s) => s.setExportSaved);
  const timelineLicences = useQuery({
    queryKey: [...keys.project(coreKey(client)), "timeline-model-licences", folder],
    queryFn: () => call(client.api.GET("/timeline/model-licences")),
    enabled: project.timeline.length > 0,
  });
  const restricted = [...new Set(timelineLicences.data
    ?.filter(({ licence }) => licence.nonCommercial)
    .map(({ model, licence, pluginId }) => model ?? licence.name ?? pluginId))];

  const shownOpening = () => openingOf(queryClient.getQueryData<ProjectView | null>(keys.project(coreKey(client))));
  const render = useMutation({
    mutationFn: ({ opening: origin }: { opening: string }) =>
      call(
        client.api.POST("/timeline/export", {
          body: {
            folder,
            pluginId: plugin!.id,
            settings,
            width: size.width,
            height: size.height,
            fps: chosenFps,
          },
          ...inOpening(origin),
        }),
      ),
    onSuccess: (submitted, { opening: origin }) => {
      // A render submitted for a project no longer on screen is not this panel's job.
      if (origin !== shownOpening()) {
        console.info("export: a render answered after a project switch; not shown");
        return;
      }
      setJobId(submitted.id);
      queryClient.setQueryData<JobList>(keys.jobs(coreKey(client)), (list) => (list ? upsert(list, submitted) : list));
      if (submitted.state === "succeeded") {
        void queryClient.invalidateQueries({ queryKey: keys.renderRuns(coreKey(client)) });
      }
    },
  });

  const running = entry !== null && (entry.state === "queued" || entry.state === "running");
  const output = entry?.state === "succeeded" ? entry.outputs[0] : undefined;
  const saved = savedVideo && entry && savedVideo.jobId === entry.id ? savedVideo.path : null;
  const video = saved ?? (output ? outputPath(folder, output) : null);

  const save = useMutation({
    // `opening`: captured at the click, before the picker opens; the video is saved for it, not for one
    // opened while the dialog was up: the core refuses it then.
    mutationFn: async ({ jobId, output, opening: origin }: { jobId: string; output: string; opening: string }) => {
      const last = lastDestination(folder);
      const name = suggestedVideoName(folder, untitled, output, last);
      const extension = videoExtension(output).slice(1);
      const { path } = await getShell().invoke("dialog.save", {
        title: "Save video as",
        defaultName: name,
        ...(last !== null && { defaultPath: parentFolder(last) }),
        ...(extension && { filters: [{ name: "Video", extensions: [extension] }] }),
      });
      if (path === null) return null;
      if (origin !== shownOpening()) {
        console.info("export: the project changed while Save video as was open; not saved");
        return null;
      }
      return call(client.api.POST("/timeline/export/{job_id}/save", {
        params: { path: { job_id: jobId } },
        body: { folder, destination: path },
        ...inOpening(origin),
      }));
    },
    onSuccess: (result, { jobId, opening: origin }) => {
      if (result !== null && origin === shownOpening()) {
        setSavedVideo({ jobId, path: result.destination });
        rememberDestination(folder, result.destination);
      }
    },
  });
  const disabled = project.timeline.length === 0 || !plugin || plugin.unavailableReason !== null
    || running || render.isPending || save.isPending || building;
  const stale = outOfDate && project.timeline.length > 0;
  const renderVideo = () => {
    if (stale && !window.confirm("The timeline is out of date: cuts, their order or the chosen images changed since the last build. Render it as it is?")) {
      return;
    }
    save.reset();
    render.mutate({ opening });
  };

  return (
    <section className="timeline-export" aria-labelledby="timeline-export-title" data-testid="timeline-export">
      <h3 id="timeline-export-title">Export</h3>
      {renderPlugins.length === 0 ? (
        <p className="muted">{missingPluginText(pluginsQuery, "No render plugin is installed.")}</p>
      ) : (
        <>
          <div className="timeline-export-fields">
            <label>
              Plugin
              <select
                data-testid="export-plugin"
                value={plugin?.id ?? ""}
                onChange={(e) => setChosenId(e.target.value)}
                disabled={running}
              >
                {renderPlugins.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.id}
                    {p.unavailableReason === null ? "" : " (offline)"}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Size
              <select data-testid="export-size" value={sizeIndex} onChange={(e) => setSizeIndex(Number(e.target.value))} disabled={running}>
                {sizes.map((s, i) => (
                  <option key={sizeLabel(s)} value={i}>
                    {sizeLabel(s)}
                    {i === 0 ? " (project)" : ""}
                  </option>
                ))}
              </select>
            </label>
            <label>
              FPS
              <input
                data-testid="export-fps"
                type="number"
                min={1}
                max={240}
                value={chosenFps}
                onChange={(e) => setFps(Math.max(1, Math.min(240, Math.round(Number(e.target.value)) || 1)))}
                disabled={running}
              />
            </label>
          </div>
          {chosenFps !== project.settings.fps ? (
            <p className="muted" data-testid="export-fps-note">
              The video keeps its length: durations are converted from {project.settings.fps} fps to whole frames at {chosenFps} fps.
            </p>
          ) : null}
          {plugin?.unavailableReason ? <PluginUnavailable reason={plugin.unavailableReason} alert /> : null}
          {plugin ? (
            <details className="timeline-export-settings">
              <summary>Settings</summary>
              <SettingsForm
                plugin={plugin}
                value={settings}
                disabled={running}
                onChange={(next) => setSettingsById((all) => ({ ...all, [plugin.id]: next }))}
              />
            </details>
          ) : null}
          {stale ? (
            <p className="timeline-out-of-date" data-testid="export-out-of-date">
              The timeline is out of date.{" "}
              <button type="button" disabled={building} onClick={onRebuild}>
                Rebuild
              </button>
            </p>
          ) : null}
          {project.timeline.length > 0 && restricted.length > 0 && (
            <p className="timeline-out-of-date" role="status" data-testid="export-model-licence-warning">
              This timeline includes media from models marked for non-commercial use ({restricted.join(", ")}).
            </p>
          )}
          <button type="button" className="primary" data-testid="export-render" disabled={disabled} onClick={renderVideo}>
            {running ? "Rendering…" : "Render video"}
          </button>
        </>
      )}
      {render.error ? (
        <p className="error" role="alert">
          {render.error.message}
        </p>
      ) : null}
      {save.error ? <p className="error" role="alert">{save.error.message}</p> : null}
      {entry ? (
        <div className="timeline-export-job" data-testid="export-job" data-state={entry.state}>
          {running ? <progress max={1} value={entry.state === "running" ? entry.progress : undefined} /> : null}
          <span className="muted">{jobDetail(entry)}</span>
          {canCancel(entry) ? (
            <button type="button" onClick={() => cancel.mutate({ id: entry.id, opening })}>
              Cancel
            </button>
          ) : null}
          {entry.state === "failed" ? (
            <p className="error" role="alert">
              {entry.error}
            </p>
          ) : null}
          {entry.saveError ? (
            <p className="error" role="alert" data-testid="export-save-error">
              {entry.saveError} The video is kept: free some space, then{" "}
              <button type="button" disabled={saveAgain.isPending} onClick={() => saveAgain.mutate({ id: entry.id, opening })}>
                Save results again
              </button>
            </p>
          ) : null}
          {saveAgain.error ? <p className="error" role="alert">{saveAgain.error.message}</p> : null}
          {output && video ? (
            <p>
              <span data-testid="export-output">{saved ?? output}</span>{" "}
              <button type="button" onClick={() => save.mutate({ jobId: entry.id, output, opening })} disabled={save.isPending || render.isPending}>
                Save video as…
              </button>{" "}
              <button type="button" onClick={() => void getShell().invoke("path.reveal", { path: video })}>
                Show in folder
              </button>{" "}
              <button type="button" onClick={() => void getShell().invoke("path.open", { path: video })}>
                Open
              </button>
            </p>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
