/**
 * The top bar's job queue and plugin status indicators, each opening its drawer, and the assistant
 * button, which opens and closes the assistant dock beside them.
 */
import { stateLabel } from "../assistant/model.ts";
import type { Dock } from "../assistant/useDock.ts";
import { useAssistant, useJobs, usePlugins } from "../core/queries.ts";
import { countJobs } from "../jobs/model.ts";
import { countPlugins } from "../plugins/model.ts";
import { useUi } from "../state/ui.ts";

/** The top bar's Jobs (running, queued, failed, not saved), Plugins and Assistant buttons. */
export function Indicators({ dock }: { dock: Dock }) {
  const drawer = useUi((s) => s.drawer);
  const toggle = useUi((s) => s.toggleDrawer);
  const jobs = useJobs().data;
  const plugins = usePlugins().data;
  const j = jobs ? countJobs(jobs.jobs) : null;
  const p = plugins ? countPlugins(plugins) : null;
  const assistant = stateLabel(useAssistant().data);
  return (
    <>
      <button type="button" className="indicator" aria-pressed={drawer === "jobs"} data-testid="jobs-indicator" onClick={() => toggle("jobs")}>
        Jobs
        {j && j.running > 0 ? <span className="pill run" data-testid="jobs-running">{j.running} running</span> : null}
        {j && j.queued > 0 ? <span className="pill" data-testid="jobs-queued">{j.queued} queued</span> : null}
        {j && j.failed > 0 ? <span className="pill bad" data-testid="jobs-failed">{j.failed} failed</span> : null}
        {j && j.unsaved > 0 ? <span className="pill bad" data-testid="jobs-unsaved">{j.unsaved} not saved</span> : null}
        {jobs?.paused ? <span className="pill warn" data-testid="jobs-paused">paused</span> : null}
      </button>
      <button type="button" className="indicator" aria-pressed={drawer === "plugins"} data-testid="plugins-indicator" onClick={() => toggle("plugins")}>
        Plugins
        {p ? <span className="pill ok" data-testid="plugins-ready">● {p.ready} ready</span> : null}
        {p && p.offline > 0 ? <span className="pill warn" data-testid="plugins-offline">{p.offline} offline</span> : null}
        {p && p.broken > 0 ? <span className="pill bad" data-testid="plugins-broken">{p.broken} failed to load</span> : null}
      </button>
      <button type="button" className="indicator" aria-pressed={dock.open} data-testid="assistant-indicator" title="Assistant (Ctrl+Shift+A)" onClick={dock.toggle}>
        Assistant
        {assistant ? <span className={`pill ${assistant === "needs you" ? "warn" : assistant === "error" ? "bad" : "run"}`} data-testid="assistant-pill">{assistant}</span> : null}
      </button>
    </>
  );
}
