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

/** One count or state in an indicator. */
interface Mark {
  testId: string;
  text: string;
  tone?: "run" | "ok" | "warn" | "bad";
}

/** The marks as the top bar shows them; each is cut off when the bar has no room for it. */
function Marks({ marks }: { marks: readonly Mark[] }) {
  return marks.map(({ testId, text, tone }) => (
    <span key={testId} className={tone ? `pill ${tone}` : "pill"} data-testid={testId}>{text}</span>
  ));
}

/** All marks in full, for the tooltip; undefined without any. */
const inFull = (marks: readonly Mark[]): string | undefined => marks.map((mark) => mark.text).join(", ") || undefined;

/**
 * The top bar's Jobs (running, queued, failed, not saved), Plugins and Assistant buttons. They share one room of a
 * fixed smallest width, so marks that come and go do not change how the bar breaks into rows.
 */
export function Indicators({ dock }: { dock: Dock }) {
  const drawer = useUi((s) => s.drawer);
  const toggle = useUi((s) => s.toggleDrawer);
  const jobs = useJobs().data;
  const plugins = usePlugins().data;
  const j = jobs ? countJobs(jobs.jobs) : null;
  const p = plugins ? countPlugins(plugins) : null;
  const assistant = stateLabel(useAssistant().data);
  const jobMarks: Mark[] = [];
  if (j && j.running > 0) jobMarks.push({ testId: "jobs-running", text: `${j.running} running`, tone: "run" });
  if (j && j.queued > 0) jobMarks.push({ testId: "jobs-queued", text: `${j.queued} queued` });
  if (j && j.failed > 0) jobMarks.push({ testId: "jobs-failed", text: `${j.failed} failed`, tone: "bad" });
  if (j && j.unsaved > 0) jobMarks.push({ testId: "jobs-unsaved", text: `${j.unsaved} not saved`, tone: "bad" });
  if (jobs?.paused) jobMarks.push({ testId: "jobs-paused", text: "paused", tone: "warn" });
  const pluginMarks: Mark[] = [];
  if (p) pluginMarks.push({ testId: "plugins-ready", text: `● ${p.ready} ready`, tone: "ok" });
  if (p && p.offline > 0) pluginMarks.push({ testId: "plugins-offline", text: `${p.offline} offline`, tone: "warn" });
  if (p && p.broken > 0) pluginMarks.push({ testId: "plugins-broken", text: `${p.broken} failed to load`, tone: "bad" });
  return (
    <div className="indicators">
      <button type="button" className="indicator" aria-pressed={drawer === "jobs"} data-testid="jobs-indicator" title={inFull(jobMarks)} onClick={() => toggle("jobs")}>
        Jobs
        <Marks marks={jobMarks} />
      </button>
      <button type="button" className="indicator" aria-pressed={drawer === "plugins"} data-testid="plugins-indicator" title={inFull(pluginMarks)} onClick={() => toggle("plugins")}>
        Plugins
        <Marks marks={pluginMarks} />
      </button>
      <button type="button" className="indicator" aria-pressed={dock.open} data-testid="assistant-indicator" title="Assistant (Ctrl+Shift+A)" onClick={dock.toggle}>
        Assistant
        {assistant ? <span className={`pill ${assistant === "needs you" ? "warn" : assistant === "error" ? "bad" : "run"}`} data-testid="assistant-pill">{assistant}</span> : null}
      </button>
    </div>
  );
}
