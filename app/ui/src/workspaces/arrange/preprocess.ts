/**
 * Pure domain helpers for per-cut preprocessing pipelines (FR-11), kept free of React/DOM
 * so they can be unit-tested in Node.
 */
import type { Schema } from "@komadirector/core-client";
import type { Job } from "../../jobs/model.ts";

export type PreprocessStep = Schema<"PreprocessStep">;
export type PreprocessStepInput = Schema<"PreprocessStepInput">;

export interface StepStatus {
  label: string;
  tone: "idle" | "run" | "ok" | "bad";
}

export function toStepInput(step: PreprocessStep): PreprocessStepInput {
  return {
    id: step.id,
    pluginId: step.pluginId,
    settings: { ...step.settings },
    enabled: step.enabled,
  };
}

export function addStep(
  steps: readonly PreprocessStep[],
  pluginId: string,
  defaultSettings: Record<string, unknown> = {},
): PreprocessStepInput[] {
  return [
    ...steps.map(toStepInput),
    {
      id: null,
      pluginId,
      settings: { ...defaultSettings },
      enabled: true,
    },
  ];
}

export function removeStep(steps: readonly PreprocessStep[], index: number): PreprocessStepInput[] {
  return steps.filter((_, i) => i !== index).map(toStepInput);
}

export function moveStep(steps: readonly PreprocessStep[], fromIndex: number, toIndex: number): PreprocessStepInput[] {
  if (fromIndex < 0 || fromIndex >= steps.length || toIndex < 0 || toIndex >= steps.length || fromIndex === toIndex) {
    return steps.map(toStepInput);
  }
  const next = steps.map(toStepInput);
  const [moved] = next.splice(fromIndex, 1);
  if (moved) next.splice(toIndex, 0, moved);
  return next;
}

export function toggleStep(steps: readonly PreprocessStep[], index: number, enabled: boolean): PreprocessStepInput[] {
  return steps.map((step, i) => ({
    ...toStepInput(step),
    enabled: i === index ? enabled : step.enabled,
  }));
}

export function updateStepSettings(
  steps: readonly PreprocessStep[],
  index: number,
  settings: Record<string, unknown>,
): PreprocessStepInput[] {
  return steps.map((step, i) => ({
    ...toStepInput(step),
    settings: i === index ? { ...settings } : { ...step.settings },
  }));
}

/** The steps with the one at `index` saved by the user: its key variable names may be used on this computer. */
export function saveStepSettings(
  steps: readonly PreprocessStep[],
  index: number,
  settings: Record<string, unknown>,
): PreprocessStepInput[] {
  return updateStepSettings(steps, index, settings).map((step, i) => (i === index ? { ...step, settingsSaved: true } : step));
}

/** Preprocess jobs belonging to `cutId`, matched by structured `cutId` when present or the legacy tag. */
export function cutPreprocessJobs<J extends Pick<Job, "role" | "tag"> & { cutId?: string | null }>(jobs: readonly J[], cutId: string): J[] {
  const prefix = `preprocess ${cutId} `;
  const exact = `preprocess ${cutId}`;
  return jobs.filter(
    (job) => job.role === "preprocess" && (job.cutId != null ? job.cutId === cutId : job.tag === exact || job.tag.startsWith(prefix)),
  );
}

/** Whether a preprocess job of `cutId` has not finished. */
export function isCutPreprocessRunning(jobs: readonly (Pick<Job, "role" | "state" | "tag"> & { cutId?: string | null })[], cutId: string): boolean {
  return cutPreprocessJobs(jobs, cutId).some((j) => j.state === "queued" || j.state === "running");
}

/** Error message of the latest preprocess job for `cutId`, if that latest job failed. */
export function latestCutPreprocessError(jobs: readonly Job[], cutId: string): string | null {
  const cutJobs = cutPreprocessJobs(jobs, cutId);
  const last = cutJobs[cutJobs.length - 1];
  if (!last || last.state !== "failed") return null;
  return last.error ?? `${last.pluginId} failed`;
}

export function stepStatus(step: PreprocessStep, jobs: readonly Job[], cutId: string): StepStatus {
  if (!step.enabled) return { label: "off", tone: "idle" };
  const cutJobs = cutPreprocessJobs(jobs, cutId);
  const active = cutJobs.find(
    (j) => (j.state === "running" || j.state === "queued") && j.pluginId === step.pluginId && step.output === null,
  );
  if (active) {
    return { label: active.state === "running" ? `${Math.round(active.progress * 100)}%` : "queued", tone: "run" };
  }
  if (step.output !== null) return { label: "done", tone: "ok" };
  for (let i = cutJobs.length - 1; i >= 0; i--) {
    const j = cutJobs[i]!;
    if (j.pluginId === step.pluginId && j.state === "failed") {
      return { label: "failed", tone: "bad" };
    }
    if (j.pluginId === step.pluginId && j.state === "succeeded") break;
  }
  return { label: "pending", tone: "idle" };
}
