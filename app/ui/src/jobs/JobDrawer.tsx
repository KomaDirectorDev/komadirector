/**
 * The job queue drawer (wireframe "5. Job queue"): every core job with progress, cancel and
 * retry; failures show the plugin's own error. Pausing the queue holds queued jobs; running ones go on.
 */
import { useJobActions, useJobs, useOpeningNow, useShownOpening } from "../core/queries.ts";
import { useTrustQuestion } from "../plugins/useTrustQuestion.ts";
import { type Job, canCancel, canFinalize, canRetry, drawerOrder, isFinished, isUnsaved, jobDetail, jobTitle, keptUnsavedText } from "./model.ts";

/** The Jobs drawer: every job of the open project with cancel, retry, finalize and "Save results again". */
export function JobDrawer({ onClose }: { onClose: () => void }) {
  const jobs = useJobs();
  const actions = useJobActions();
  // Every control names the opening on screen when it is clicked.
  const opening = useShownOpening();
  const openingNow = useOpeningNow();
  const trust = useTrustQuestion();
  // A retry or a final runs the pack as it is now, which may have been edited since the job ran.
  const askTrust = (job: Job) => ({
    onError: (err: unknown) => {
      if (openingNow() === opening) trust.ask(err, job.pluginId);
    },
  });
  const list = jobs.data;
  const finished = list?.jobs.filter(isFinished).length ?? 0;
  const unfinished = list?.jobs.filter((j) => !isFinished(j)).length ?? 0;
  const error = [actions.cancel, actions.retry, actions.pause, actions.resume, actions.clear, actions.finalize, actions.cancelMany, actions.saveAgain].find((m) => m.error && !trust.answered(m.error))?.error;
  // The last "Clear finished" speaks only for the project it was clicked in.
  const kept = actions.clear.data && actions.clear.variables?.opening === opening ? keptUnsavedText(actions.clear.data.keptUnsaved, list?.jobs ?? []) : null;
  return (
    <aside className="drawer" aria-label="Jobs" data-testid="job-drawer">
      <header className="drawer-head">
        <h2>Jobs</h2>
        <span className="spacer" />
        {list?.paused ? (
          <button type="button" data-testid="queue-resume" onClick={() => actions.resume.mutate({ opening })}>
            Resume queue
          </button>
        ) : (
          <button type="button" data-testid="queue-pause" onClick={() => actions.pause.mutate({ opening })}>
            Pause queue
          </button>
        )}
        <button type="button" data-testid="queue-stop-after-current" disabled={unfinished === 0} onClick={() => actions.cancelMany.mutate({ queuedOnly: true, opening })}>
          Stop after current
        </button>
        <button type="button" data-testid="queue-cancel-all" disabled={unfinished === 0} onClick={() => actions.cancelMany.mutate({ queuedOnly: false, opening })}>
          Cancel all
        </button>
        <button type="button" data-testid="jobs-clear" disabled={finished === 0} onClick={() => actions.clear.mutate({ opening })}>
          Clear finished
        </button>
        <button type="button" aria-label="Close" onClick={onClose}>
          ✕
        </button>
      </header>
      {list?.paused ? (
        <p className="banner" data-testid="queue-paused">
          The queue is paused: queued jobs wait until it is resumed. Running jobs go on.
        </p>
      ) : null}
      {kept ? (
        <p className="banner" role="status" data-testid="jobs-kept-unsaved">
          {kept}
        </p>
      ) : null}
      {error ? <p className="banner error">{error.message}</p> : null}
      {jobs.isPending ? <p className="muted pad">Loading…</p> : null}
      {jobs.error ? <p className="error pad">{jobs.error.message}</p> : null}
      {list && list.jobs.length === 0 ? (
        <p className="muted pad" data-testid="jobs-empty">
          No jobs. Generation, preprocessing and rendering run here in the background.
        </p>
      ) : null}
      <ul className="jobs">
        {list ? drawerOrder(list.jobs).map((job) => (
              <JobRow
                key={job.id}
                job={job}
                onCancel={() => actions.cancel.mutate({ id: job.id, opening })}
                onRetry={() => actions.retry.mutate({ id: job.id, opening }, askTrust(job))}
                onFinalize={() => actions.finalize.mutate({ id: job.id, opening }, askTrust(job))}
                onSaveAgain={() => actions.saveAgain.mutate({ id: job.id, opening })}
                saving={actions.saveAgain.isPending && actions.saveAgain.variables?.id === job.id}
              />
            )) : null}
      </ul>
    </aside>
  );
}

function JobRow({
  job,
  onCancel,
  onRetry,
  onFinalize,
  onSaveAgain,
  saving,
}: {
  job: Job;
  onCancel: () => void;
  onRetry: () => void;
  onFinalize: () => void;
  onSaveAgain: () => void;
  saving: boolean;
}) {
  const unsaved = isUnsaved(job);
  const percent = Math.round(job.progress * 100);
  return (
    <li className={`job ${job.state}${unsaved ? " unsaved" : ""}`} data-testid="job" data-job-id={job.id} data-state={job.state} data-unsaved={unsaved ? "true" : undefined}>
      <b className="job-title" title={job.tag || job.pluginId}>
        {jobTitle(job)}
        {job.retryOf ? <span className="pill">retry</span> : null}
        {job.stage === "preview" ? <span className="pill" data-testid="job-stage">preview</span> : null}
        {job.follows ? <span className="pill" data-testid="job-stage">final</span> : null}
      </b>
      <span className="job-actions">
        {canCancel(job) ? (
          <button type="button" data-testid="job-cancel" onClick={onCancel}>
            {job.state === "queued" ? "Remove" : "Cancel"}
          </button>
        ) : null}
        {canRetry(job) ? (
          <button type="button" data-testid="job-retry" onClick={onRetry}>
            Retry
          </button>
        ) : null}
        {canFinalize(job) ? (
          <button type="button" data-testid="job-finalize" onClick={onFinalize}>
            Make final
          </button>
        ) : null}
        {unsaved ? (
          <button type="button" data-testid="job-save-again" disabled={saving} onClick={onSaveAgain}>
            Save results again
          </button>
        ) : null}
        {job.state === "succeeded" && !unsaved ? <span className="pill ok">done</span> : null}
        {unsaved ? <span className="pill bad">not saved</span> : null}
      </span>
      <span className="muted job-detail" data-testid="job-detail">
        {jobDetail(job)}
      </span>
      <span className="muted">{job.state === "running" ? `${percent}%` : ""}</span>
      {job.state === "running" ? (
        <progress className="bar" max={1} value={job.progress} aria-label={`${jobTitle(job)} progress`} data-testid="job-progress" />
      ) : null}
      {unsaved ? (
        <p className="job-error error" role="alert" data-testid="job-save-error">
          {job.saveError} The files it made are kept: free some space, then save the results again.
        </p>
      ) : null}
      {job.state === "failed" ? (
        <details className="job-error" data-testid="job-error">
          <summary>Failed: {firstLine(job.error)}</summary>
          <pre>{job.error ?? "no error message"}</pre>
          <p className="muted">
            seed {job.seed} · {job.pluginId}@{job.pluginVersion}
          </p>
        </details>
      ) : null}
    </li>
  );
}

function firstLine(text: string | null): string {
  return (text ?? "no error message").split("\n", 1)[0]!;
}
