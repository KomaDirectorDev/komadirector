import { CoreError, type Schema, call } from "@komadirector/core-client";
import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { askAfterSwitch } from "../../core/afterSwitch.ts";
import { type GapRun, INTENT_CONFLICT, useGapActions, useGapEvaluations, usePlugins, useProject, useRevertWorkflow, useValidatePluginSettings, useWorkflowPack, useOpeningNow, useProjectNow, useShownOpening } from "../../core/queries.ts";
import { ModelLicence } from "../../plugins/ModelLicence.tsx";
import { PluginUnavailable } from "../../plugins/PluginUnavailable.tsx";
import { SettingsForm } from "../../plugins/SettingsForm.tsx";
import { missingPluginText, type Plugin } from "../../plugins/model.ts";
import { normalizeSettingsSchema, pruneHiddenValues, reusedRunSettings, type SettingsIssue } from "../../plugins/settingsSchema.ts";
import { useTrustQuestion } from "../../plugins/useTrustQuestion.ts";
import { LEAVE_TIMEOUT_MS } from "../../frame/leaving.ts";
import { useUi } from "../../state/ui.ts";
import { applyTracker, usePluginWork, useProjectDraft } from "../../state/projectDrafts.ts";
import { useDefaultPlugin } from "../../settings/useDefaultPlugin.ts";
import { ClipPanel } from "./ClipPanel.tsx";
import { DraftOffer } from "./DraftOffer.tsx";
import { type DraftMeta, type DraftedTexts, type FieldOffer, type OfferText, PROMPT_FIELDS, type PromptField, afterNewDraft, dismissedIn, draftLines, endUse, hasTexts, keepReplaced } from "./draftedTexts.ts";
import { goneIntents, goneSuggestions } from "./droppedInputs.ts";
import { reportDropped } from "./useDroppedWithGap.ts";
import { IntentCard } from "./IntentCard.tsx";
import {
  type IntentEdit, type IntentEdits, askedFields, fieldsToSave, intentClicked, intentNotSaved, intentQueued, intentRefused, intentReleased, intentRequest, intentSaved, intentSent, intentTurn, keepField, liveIntent,
  savedFieldText, shownIntent, takeSavedField, typeIntent, unsavedFields, withEdit,
} from "./intentEdits.ts";
import { type IntentClick, intentOrderOf } from "./intentOrder.ts";
import { type PromptFields, wroteNothing } from "./promptFields.ts";
import { type GapSuggestions, type SuggestionsByGap, suggestionsFor, useStepSuggestions } from "./stepSuggestions.ts";
import {
  GAP_CLASSES, GAP_CLASS_HINTS, GAP_CLASS_LABELS, GAP_TRANSITIONS, type GapClass, type GapPair, type IntentDraft, type ProjectView,
  activeGapList, candidatesToEvaluate, enginePlugins, gapClassifier, gapEnds, gapPositions, gapRecord, gapTag, generationInput, preferredPlugin, proposedSteps, readIntent,
  routedEngine, splitPluginRef, stagingCandidates, suggestRoute, waitForJobResult, writeIntent,
} from "./model.ts";
import { revertTargets, settingsSchemaSignature, workflowRevisionLabel } from "./workflow-model.ts";

const DEFAULT_GENERATE = ["generate.fake-blend"];

function defaultSettingsOf(plugin: Plugin | null): Record<string, unknown> {
  if (!plugin) return {};
  const normalized = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities);
  return pruneHiddenValues((plugin.defaultSettings ?? {}) as Record<string, unknown>, normalized.hiddenFields);
}

/** How often one save of an intent is sent while other clients keep changing its fields; then the user gets the reason. */
const INTENT_SAVE_ATTEMPTS = 3;
/** What the user is told when the core refused each of these attempts. */
const INTENT_NOT_SAVED = "The intent was not saved: it was changed elsewhere at the same time. What you typed is kept. Save it again.";

/**
 * Fill inspector: manual + plugin-drafted prompts, auto-generated plugin
 * settings form, single-gap generation, batch generation across selected gaps, run history, and
 * evaluation of the gap's candidates with an evaluate plugin (FR-13), and a motion clip for the gap
 * (FR-15, `ClipPanel`).
 */
export function FillInspector({
  pair: drawnPair,
  allGaps: drawnGaps,
  project: drawnProject,
  projectFolder,
  prompts,
}: {
  pair: GapPair;
  allGaps: readonly GapPair[];
  project: ProjectView["project"];
  projectFolder: string;
  /** The prompt and negative prompt fields of `allGaps`, shared with the mask editor. */
  prompts: PromptFields;
}) {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  // The workspace is drawn with a saved change only a timer later than the answer arrives. An intent edit goes at
  // once (`flushSync` in `sendIntent`), so until then the gap would show its old intent and its suggested steps
  // would count as made for another description: leaving in that moment lost them unsaid.
  const saved = useProject().data;
  const latest = saved?.folder === projectFolder ? saved : null;
  const project = latest?.project ?? drawnProject;
  const latestGaps = useMemo(() => latest && activeGapList(latest), [latest]);
  const allGaps = latestGaps ?? drawnGaps;
  const pair = allGaps.find((gap) => gap.key === drawnPair.key) ?? drawnPair;
  const pluginsQuery = usePlugins();
  const gapActions = useGapActions();
  const validateSettings = useValidatePluginSettings();
  const selectedGaps = useUi((s) => s.selectedGaps);
  const clearSelectedGaps = useUi((s) => s.clearSelectedGaps);
  const setActiveGap = useUi((s) => s.setActiveGap);
  const openTrustDialog = useUi((s) => s.openTrustDialog);
  const trust = useTrustQuestion();
  const revertWorkflow = useRevertWorkflow();
  // Every change names the opening rendered when the user acted: one action's steps (validation, saves,
  // submissions, a batch's loop) share it through their closure, and a chain stops once another opening is
  // shown.
  const opening = useShownOpening();
  const openingNow = useOpeningNow();
  const projectNow = useProjectNow();

  const mountedRef = useRef(true);
  /** Ends the waits for drafts, one per gap, when Fill or this opening of the project is left. Save as keeps both. */
  const draftAborts = useRef(new Set<AbortController>());
  useLayoutEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const plugins = useMemo(() => pluginsQuery.data?.plugins ?? [], [pluginsQuery.data]);
  const promptPlugins = useMemo(() => plugins.filter((p) => p.role === "prompt"), [plugins]);
  const generatePlugins = useMemo(() => enginePlugins(plugins), [plugins]);
  const evaluatePlugins = useMemo(() => plugins.filter((p) => p.role === "evaluate"), [plugins]);
  const evaluations = useGapEvaluations(pair.after.id, pair.before.id).data ?? [];

  const [selectedPromptId, setSelectedPromptId] = useState<string>("");
  /** The author's engine per gap; a gap without one makes stills with the default generate plugin. */
  const defaultPrompt = useDefaultPlugin("prompt");
  const defaultGenerate = useDefaultPlugin("generate");
  const defaultEvaluate = useDefaultPlugin("evaluate");
  const [engineOverrides, setEngineOverrides] = useState<Record<string, string>>({});
  const setSelectedGenId = (id: string) => setEngineOverrides((prev) => ({ ...prev, [pair.key]: id }));
  const [settingsByPlugin, setSettingsByPlugin] = useState<Record<string, Record<string, unknown>>>({});
  const [genIssues, setGenIssues] = useState<readonly SettingsIssue[]>([]);
  const [selectedEvalId, setSelectedEvalId] = useState<string>("");
  const [evalIssues, setEvalIssues] = useState<readonly SettingsIssue[]>([]);
  const [count, setCount] = useState<number>(4);
  const [seedText, setSeedText] = useState<string>("");
  const [actionError, setActionError] = useState<string | null>(null);
  /** What a draft or a Put back of a gap said, by gap: it can end while another gap is on screen, and shows at its own only. */
  const [gapErrors, setGapErrors] = useState<Readonly<Record<string, string>>>({});
  const sayAt = (key: string, message: string) => setGapErrors((now) => ({ ...now, [key]: message }));
  /** Ends what the gap says; with `only`, just that message. */
  const unsayAt = (key: string, only?: string) =>
    setGapErrors((now) => (now[key] === undefined || (only !== undefined && now[key] !== only) ? now : Object.fromEntries(Object.entries(now).filter(([other]) => other !== key))));
  const clearErrors = () => {
    setActionError(null);
    unsayAt(pair.key);
  };
  const [advanced, setAdvanced] = useState(false);
  const [typedIntents, setTypedIntents] = useState<IntentEdits>({});
  /**
   * The last intent request per gap that this screen sent, for its own changes: whether they are being saved, and by which
   * request. Which request waits for which is `intentOrder`'s: that also knows the ones of an earlier visit to Fill.
   */
  const intentRequests = useRef(new Map<string, { values: string; done: Promise<void> }>());
  /** Counts the intent requests that are over: `intentRequests` alone draws nothing. */
  const [intentsOver, setIntentsOver] = useState(0);
  /** Which save of an intent the user asked for last. A batch goes on after Fill is left, so it outlives this screen. */
  const intentOrder = useMemo(() => intentOrderOf(opening), [opening]);
  const [intentSaves] = useState(applyTracker);
  /** The input as last drawn, for when the inspector goes away; what the user was told about is taken out. */
  const drawnInput = useRef<{ edits: Record<string, IntentEdit>; suggestions: Record<string, GapSuggestions>; gaps: readonly GapPair[]; project: ProjectView["project"] }>(
    { edits: {}, suggestions: {}, gaps: [], project });
  const positions = useMemo(() => gapPositions(project, pair), [project, pair]);
  // The changed fields over what is saved now: one saved elsewhere meanwhile waits for the user's choice.
  const intentEdits = Object.entries(typedIntents).reduce((all, [key, edit]) => {
    const gap = allGaps.find((candidate) => candidate.key === key);
    const live = gap ? liveIntent(edit, readIntent(gap.gap), gapPositions(project, gap)) : edit;
    return live === edit ? all : withEdit(all, key, live);
  }, typedIntents);
  if (intentEdits !== typedIntents) {
    // Kept in the state, not only worked out: a change that is over must not come back with a later saved intent.
    const asked = Object.values(intentEdits).flatMap(askedFields).length;
    console.info(`fill: a saved intent changed or its changes are over; ${asked} field(s) wait for the user's choice`);
    setTypedIntents(intentEdits);
  }
  /** The whole intent of every gap with changes, by gap key: what is on screen, but for what a save trimmed. */
  const intentDrafts = useMemo(() => Object.fromEntries(Object.entries(intentEdits).map(([key, edit]) => {
    const gap = allGaps.find((candidate) => candidate.key === key);
    return [key, shownIntent(readIntent(gap ? gap.gap : gapRecord(project.gaps, key)), unsavedFields(edit))];
  })), [intentEdits, allGaps, project.gaps]);
  const savedIntent = readIntent(pair.gap);
  const activeEdit = intentEdits[pair.key] ?? {};
  const intentDraft = shownIntent(savedIntent, activeEdit);
  const askedIntentFields = askedFields(activeEdit);
  const changeIntent = (key: string, change: (edit: IntentEdit) => IntentEdit) =>
    setTypedIntents((now) => withEdit(now, key, change(now[key] ?? {})));

  useEffect(() => {
    const toggleAdvanced = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.isComposing || !event.altKey ||
          event.ctrlKey || event.metaKey || event.shiftKey || event.code !== "KeyA") return;
      event.preventDefault();
      useUi.getState().settleView(); // the key can be pressed with nothing in the workspace in focus
      setAdvanced((open) => !open);
    };
    window.addEventListener("keydown", toggleAdvanced);
    return () => window.removeEventListener("keydown", toggleAdvanced);
  }, []);

  const savedPrompt = pair.gap?.prompt.text ?? "";
  const savedBy = pair.gap?.prompt.by ?? null;

  /** The gaps of this opening whose prompt is being drafted, by key. */
  const [draftingGaps, setDraftingGaps] = useState<ReadonlySet<string>>(new Set());
  // A prompt being drafted is a running job, not something typed: only the updater asks about it.
  usePluginWork([...draftingGaps].flatMap(gapEnds));
  // An intent whose gap is gone has nothing to be saved to: the user is told and gets its text to copy. One being
  // saved waits for the end of that.
  useEffect(() => {
    const { keys, inputs } = goneIntents(intentDrafts, { gaps: allGaps, records: project.gaps }, (key) => intentRequests.current.has(key));
    if (keys.length === 0) return;
    reportDropped(inputs);
    for (const key of keys) delete drawnInput.current.edits[key];
    setTypedIntents((now) => keys.reduce((left, key) => withEdit(left, key, {}), now));
  }, [intentDrafts, allGaps, project.gaps, intentsOver]);
  // Typed back to what is saved, a field is no change: leaving must not stop for it.
  const notSaved = Object.entries(intentEdits).flatMap(([key, edit]) =>
    Object.entries(unsavedFields(edit)).flatMap(([field, { value }]) => [key, field, value]));
  useProjectDraft(notSaved.length > 0, {
    label: "the intent (Save intent)", content: notSaved, applying: intentSaves.pending,
    about: Object.entries(intentEdits).flatMap(([key, edit]) => (Object.keys(unsavedFields(edit)).length > 0 ? gapEnds(key) : [])),
  });
  // Suggested steps are kept per gap like the intent, so only leaving Fill or the project stops for them.
  const suggestions = useStepSuggestions();
  const { all: allSuggestions, discard: discardSuggestions, reconcile: reconcileSuggestions } = suggestions;
  const descriptionOf = useCallback((gap: GapPair) => (intentDrafts[gap.key] ?? readIntent(gap.gap)).description, [intentDrafts]);
  // Clear stale `editedWhileAsked` flags once a gap's description matches its suggestions again.
  useEffect(() => {
    reconcileSuggestions((key) => {
      const gap = allGaps.find((candidate) => candidate.key === key);
      return gap ? descriptionOf(gap) : undefined;
    });
  }, [allSuggestions, reconcileSuggestions, allGaps, descriptionOf]);
  // Previous gap records so `goneSuggestions` still sees the description of a gap whose cut was deleted.
  const lastGapRecords = useRef(project.gaps);
  // Suggested steps whose gap is gone have nothing to be added to: the user is told and gets their text to copy.
  useEffect(() => {
    const { keys, inputs } = goneSuggestions(allSuggestions, intentDrafts, { gaps: allGaps, records: project.gaps }, lastGapRecords.current);
    lastGapRecords.current = project.gaps;
    if (keys.length === 0) return;
    reportDropped(inputs);
    for (const key of keys) {
      delete drawnInput.current.suggestions[key];
      discardSuggestions(key);
    }
  }, [allSuggestions, discardSuggestions, intentDrafts, allGaps, project.gaps]);
  // With one cut left there is no gap to show, and the inspector goes away before the effects above see that.
  useLayoutEffect(() => {
    drawnInput.current = { edits: { ...intentEdits }, suggestions: { ...allSuggestions }, gaps: allGaps, project };
  });
  useLayoutEffect(() => () => {
    const { edits, suggestions: steps, gaps, project: drawn } = drawnInput.current;
    /** Names the intents (`own`) and steps (`suggested`) whose gap is not in the newest project; nothing once another one is open. */
    const report = (own: IntentEdits, suggested: SuggestionsByGap, saving: (key: string) => boolean) => {
      const newest = projectNow();
      if (newest?.opening !== opening) return;
      const now = { gaps: activeGapList(newest), records: newest.project.gaps };
      const drafts = Object.fromEntries(Object.entries(own).map(([key, edit]) => {
        const savedNow = readIntent(gapRecord(now.records, key));
        const gap = gaps.find((candidate) => candidate.key === key);
        return [key, shownIntent(savedNow, unsavedFields(gap ? liveIntent(edit, savedNow, gapPositions(drawn, gap)) : edit))];
      }));
      reportDropped([...goneIntents(drafts, now, saving).inputs, ...goneSuggestions(suggested, drafts, now, drawn.gaps).inputs]);
    };
    const requests = new Map(intentRequests.current);
    report(edits, steps, (key) => requests.has(key));
    // One being saved is named once that is over, if it was refused or edited on.
    for (const [key, { done }] of requests) {
      const edit = edits[key];
      if (!edit) continue;
      const over = () => report({ [key]: edit }, {}, () => false);
      done.then(over, over);
    }
  }, [opening, projectNow]);
  usePluginWork(allGaps.flatMap((gap) => (suggestionsFor(suggestions.all, gap.key, descriptionOf(gap))?.suggesting ? gapEnds(gap.key) : [])), true);
  const stepsOf = (gap: GapPair) => suggestionsFor(suggestions.all, gap.key, descriptionOf(gap))?.items ?? [];
  const notAdded = allGaps.flatMap(stepsOf);
  useProjectDraft(notAdded.length > 0, {
    label: "the suggested steps (Add suggestion)", content: notAdded,
    about: allGaps.flatMap((gap) => (stepsOf(gap).length > 0 ? gapEnds(gap.key) : [])),
  });
  const draftMeta = useUi((s) => s.draftMetadata.get(pair.key));
  const setDraftMeta = useUi((s) => s.setDraftMeta);
  const offers = useUi((s) => s.offeredDrafts.get(pair.key)) ?? {};
  const changeOffers = useUi((s) => s.changeOffers);
  const dismissed = useUi((s) => s.dismissedOffers);
  const startOfferUse = useUi((s) => s.startOfferUse);
  const dismissOffer = useUi((s) => s.dismissOffer);
  const undoDismissOffer = useUi((s) => s.undoDismissOffer);
  const promptFieldRef = useRef<HTMLTextAreaElement | null>(null);
  const negativeFieldRef = useRef<HTMLInputElement | null>(null);

  useLayoutEffect(() => {
    const aborts = draftAborts.current;
    return () => {
      for (const controller of aborts) controller.abort();
      aborts.clear();
      setDraftingGaps(new Set());
      setGapErrors({});
    };
  }, [opening]);

  const promptPlugin = useMemo(() => {
    const chosen = promptPlugins.find((p) => p.id === selectedPromptId);
    return chosen ?? preferredPlugin(plugins, "prompt", ["prompt.template", "prompt.fake-template"], defaultPrompt);
  }, [promptPlugins, plugins, selectedPromptId, defaultPrompt]);

  const waitForPrompt = (jobId: string, signal: AbortSignal) =>
    waitForJobResult(
      (id) => call(client.api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } })),
      (onEvent, onOpen) => client.events(onEvent, { onState: (state) => { if (state === "open") onOpen(); } }),
      jobId,
      { signal },
    );

  const gapClass = pair.gap?.gapClass ?? null;
  const suggestion = useMemo(() => suggestRoute(gapClass?.value, plugins), [gapClass, plugins]);
  const genPlugin = useMemo(
    () => routedEngine(plugins, engineOverrides[pair.key], DEFAULT_GENERATE, defaultGenerate),
    [plugins, engineOverrides, pair.key, defaultGenerate],
  );
  const workflowPackQuery = useWorkflowPack(genPlugin?.workflowEditable ? genPlugin.id : null);
  const workflowPack = workflowPackQuery.data ?? null;
  const workflowRevertOptions = useMemo(
    () => (workflowPack && genPlugin ? revertTargets(workflowPack, genPlugin.overridesBase) : []),
    [workflowPack, genPlugin],
  );
  const [revertTargetByPlugin, setRevertTargetByPlugin] = useState<Record<string, string>>({});
  const selectedRevertValue = useMemo(() => {
    if (!genPlugin || workflowRevertOptions.length === 0) return "";
    const saved = revertTargetByPlugin[genPlugin.id];
    if (saved !== undefined && workflowRevertOptions.some((t) => (t.id ?? "") === saved)) return saved;
    return workflowRevertOptions[0]?.id ?? "";
  }, [genPlugin, workflowRevertOptions, revertTargetByPlugin]);
  const handleRevertWorkflow = () => {
    if (!genPlugin || workflowRevertOptions.length === 0) return;
    clearErrors();
    const revisionId = selectedRevertValue === "" ? null : selectedRevertValue;
    revertWorkflow.mutate(
      { opening, pluginId: genPlugin.id, revisionId },
      { onError: (error) => setActionError(error.message) },
    );
  };
  const suggestedFor = (target: GapPair) => suggestRoute(target.gap?.gapClass?.value, plugins).engine?.id ?? null;

  /** Gap classification: a prompt plugin with `gap_class` runs once per unclassified gap; the core stores its answer. */
  const classifier = useMemo(() => gapClassifier(plugins, ["prompt.template", "prompt.fake-template"]), [plugins]);
  const classifyTried = useRef(new Set<string>());
  /** One try per gap and pair of images: a new cut image (preprocess, re-split) makes the core drop a
   * computed class, and the gap is classified again from the new image. */
  const classifyMarkerOf = (target: GapPair) =>
    [projectFolder, target.key, target.after.imagePath, target.before.imagePath].join("|");
  /** Every gap being classified: one that was left and is shown again can still be. */
  const [classifying, setClassifying] = useState<ReadonlySet<string>>(new Set());
  /** Why the last classification of a gap gave no class, by `folder|gap key`; the author can try again. */
  const [classifyErrors, setClassifyErrors] = useState<Record<string, string>>({});
  const classifyAbortRef = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => classifyAbortRef.current?.abort(), []);
  const classifyMarker = classifyMarkerOf(pair);
  /** The gap on screen while it has no class, and what ends the wait for a switch when that is over. */
  const unclassified = useRef<{ marker: string; left: AbortController } | null>(null);
  useLayoutEffect(() => {
    if (gapClass) return;
    const left = new AbortController();
    unclassified.current = { marker: classifyMarker, left };
    return () => {
      unclassified.current = null;
      left.abort();
    };
  }, [classifyMarker, gapClass]);
  /** `automatic`: not asked for by the user. One the core did not run because of a project switch is asked for again after it. */
  const classify = async (target: GapPair, automatic = false) => {
    if (!classifier) return;
    const marker = classifyMarkerOf(target);
    classifyTried.current.add(marker);
    setClassifying((prev) => new Set(prev).add(marker));
    setClassifyErrors((prev) => Object.fromEntries(Object.entries(prev).filter(([key]) => key !== marker)));
    const controller = new AbortController();
    classifyAbortRef.current = controller;
    let failure: string | null = null;
    let jobId: string | null = null;
    try {
      const submit = () => gapActions.submitJob.mutateAsync({
        opening,
        pluginId: classifier.id,
        gap: [target.after.id, target.before.id],
        input: { cut_a: target.after.imagePath, cut_b: target.before.imagePath },
        settings: defaultSettingsOf(classifier) as Record<string, Schema<"JsonValue">>,
        tag: gapTag(target.after.id, target.before.id),
        useCache: true,
      });
      const stillShown = () => {
        const shown = unclassified.current;
        return shown?.marker === marker ? shown.left.signal : AbortSignal.abort();
      };
      const submitted = await (automatic ? askAfterSwitch(queryClient, submit, stillShown) : submit());
      jobId = submitted.id;
      const finished = await waitForPrompt(jobId, controller.signal);
      if (finished.state !== "succeeded") {
        failure = `Classification ${finished.state}${finished.error ? `: ${finished.error}` : ""}.`;
      } else if (!GAP_CLASSES.some((c) => c === finished.data.gap_class)) {
        failure = `${classifier.id} returned no valid gap class.`;
      }
    } catch (err) {
      if (controller.signal.aborted || (err instanceof Error && err.name === "AbortError")) {
        // Nothing was run for a gap that was left during a switch: it is asked for when the gap is shown again.
        if (jobId === null) classifyTried.current.delete(marker);
        return;
      }
      failure = err instanceof Error ? err.message : String(err);
    } finally {
      if (mountedRef.current) {
        setClassifying((prev) => new Set([...prev].filter((key) => key !== marker)));
        if (failure !== null) setClassifyErrors((prev) => ({ ...prev, [marker]: failure ?? "" }));
      }
    }
  };
  /**
   * Whether the remembered view can no longer replace this Fill or its gap. Watched from this inspector's start, not
   * read from the store as it is drawn: opening another project clears and sets it again before the next drawing, so
   * that shows no change.
   */
  const [viewSettled, setViewSettled] = useState(false);
  useEffect(() => {
    const look = () => setViewSettled(useUi.getState().viewSettled);
    look();
    return useUi.subscribe(look);
  }, []);
  useEffect(() => {
    if (!viewSettled || !classifier || gapClass || classifyTried.current.has(classifyMarkerOf(pair))) return;
    void classify(pair, true);
    // `classify` is recreated every render; the guard above keeps this to one run per gap.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [classifier, gapClass, pair, projectFolder, viewSettled]);

  const setClass = (value: GapClass | "") => {
    clearErrors();
    if (value === "") classifyTried.current.delete(classifyMarker);
    gapActions.setGapClass.mutate(
      { opening, after: pair.after.id, before: pair.before.id, gapClass: value === "" ? null : value },
      { onError: (error) => setActionError(error.message) },
    );
  };
  const setTransition = (value: string) => {
    clearErrors();
    const transition = GAP_TRANSITIONS.find((t) => t === value) ?? null;
    gapActions.setTransition.mutate(
      { opening, after: pair.after.id, before: pair.before.id, transition },
      { onError: (error) => setActionError(error.message) },
    );
  };

  const evalPlugin = useMemo(() => {
    const chosen = evaluatePlugins.find((p) => p.id === selectedEvalId);
    return chosen ?? preferredPlugin(plugins, "evaluate", [], defaultEvaluate);
  }, [evaluatePlugins, plugins, selectedEvalId, defaultEvaluate]);

  const evalSettingsKey = useMemo(() => (evalPlugin ? settingsSchemaSignature(evalPlugin) : ""), [evalPlugin]);
  const currentEvalSettings = useMemo(() => {
    if (!evalPlugin) return {};
    return settingsByPlugin[evalSettingsKey] ?? defaultSettingsOf(evalPlugin);
  }, [evalPlugin, evalSettingsKey, settingsByPlugin]);

  const genHiddenFields = useMemo(
    () => (genPlugin ? normalizeSettingsSchema(genPlugin.settingsSchema, genPlugin.capabilities).hiddenFields : []),
    [genPlugin],
  );

  const genSettingsKey = useMemo(() => (genPlugin ? settingsSchemaSignature(genPlugin) : ""), [genPlugin]);
  const currentGenSettings = useMemo(() => {
    if (!genPlugin) return {};
    return settingsByPlugin[genSettingsKey] ?? defaultSettingsOf(genPlugin);
  }, [genPlugin, genSettingsKey, settingsByPlugin]);

  /** Leaving a field, or Save prompt: nobody waits for it, and a refusal is shown by `prompts.refusals`. */
  const saveTyped = (fields?: readonly PromptField[]) => void prompts.save(pair, fields).catch(() => undefined);
  const promptText = prompts.valueOf(pair, "text");
  const negativePrompt = prompts.valueOf(pair, "negative");

  const proposalPlugin = preferredPlugin(
    promptPlugins.filter((plugin) => plugin.capabilities.includes("intent_steps")),
    "prompt",
    [selectedPromptId, "prompt.gemini-steps", "prompt.fake-template"],
    selectedPromptId ? null : defaultPrompt,
  );

  /** The gap in the newest project the page has, which can be newer than the one drawn, and whether it is still a gap there. */
  const newestOf = (target: GapPair) => {
    const newest = projectNow();
    const latestView = newest?.opening === opening ? newest : null;
    const found = latestView && activeGapList(latestView).find((gap) => gap.key === target.key);
    const now = found ?? target;
    return { now, nowPositions: gapPositions(latestView?.project ?? project, now), shown: Boolean(found) };
  };
  /** The description of a gap at the time of the call, for an answer that comes long after its request. */
  const latestDescription = useRef<(target: GapPair) => string>(() => "");
  useLayoutEffect(() => {
    latestDescription.current = (target) => {
      const { now, nowPositions } = newestOf(target);
      const savedNow = readIntent(now.gap);
      return shownIntent(savedNow, liveIntent(intentEdits[target.key] ?? {}, savedNow, nowPositions)).description;
    };
  });

  const intentInput = (target: GapPair) =>
    writeIntent(intentDrafts[target.key] ?? readIntent(target.gap), gapPositions(project, target));

  /** What the user changed in the gap's intent and has not saved, as it was drawn at the click. */
  const changesOf = (target: GapPair) => {
    const edit = unsavedFields(intentEdits[target.key] ?? {});
    return { edit, asked: Object.fromEntries(Object.entries(edit).map(([field, { value }]) => [field, value])) as Partial<IntentDraft> };
  };

  /**
   * Marks the changes of `targets` as about to be saved by the action of `click`, which has to wait first. From then on
   * they are unapplied, whatever the user makes of them. Returns what ends that; to be called however the action ends,
   * because one that is refused, fails or finds another project saves nothing.
   */
  const holdIntents = (targets: readonly GapPair[], click: IntentClick) => {
    const held = targets.filter((target) => Object.keys(changesOf(target).edit).length > 0);
    for (const target of held) {
      changeIntent(target.key, (current) => intentClicked(current, readIntent(newestOf(target).now.gap), changesOf(target).asked, click.number));
    }
    if (held.length > 0) console.info(`fill: the intents of ${held.length} gap(s) stay unapplied until the action saves them or ends`);
    return () => {
      if (held.length > 0) flushSync(() => held.forEach(({ key }) => changeIntent(key, (current) => intentReleased(current, click.number))));
    };
  };

  /**
   * Saves the changed fields of the gap's intent as they were when the user asked, at `click`. Unless the user saved a
   * newer intent since, or one whose answer is missing: a batch comes to its later gaps after a while, Generate and
   * Evaluate wait for the prompt first, and none of them may write the old one over it. So they take `click` when they
   * start, before any wait. What was edited since and not saved is not applied for the user: it stays a change, also when
   * it is put back to what was saved, from the moment the save is asked for until it is answered. A field that something
   * else saved meanwhile is not written either; it waits for the user's choice.
   */
  const saveIntent = async (target: GapPair, click: IntentClick, dropEmpty = false): Promise<void> => {
    const { edit, asked } = changesOf(target);
    if (Object.keys(edit).length === 0) return;
    // Save intent and a batch can ask for the same changes: the second joins the first request.
    const values = JSON.stringify(Object.entries(edit).map(([field, { value }]) => [field, value]));
    const last = intentRequests.current.get(target.key);
    if (last?.values === values) {
      const joined = () => flushSync(() => changeIntent(target.key, (current) => intentReleased(current, click.number)));
      return last.done.finally(joined);
    }
    // Marked before any wait: until the save is answered, what it changes is unapplied, whatever the user makes of it.
    changeIntent(target.key, (current) => intentQueued(current, readIntent(newestOf(target).now.gap), asked, click.number));
    const done = intentSaves.track(intentOrder.inTurn(target.key, click, LEAVE_TIMEOUT_MS, () => sendIntent(target, edit, click, dropEmpty)));
    const entry = { values, done };
    intentRequests.current.set(target.key, entry);
    const forget = () => {
      if (intentRequests.current.get(target.key) === entry) intentRequests.current.delete(target.key);
      setIntentsOver((n) => n + 1);
    };
    done.then(forget, forget);
    await done;
  };

  const sendIntent = async (target: GapPair, edit: IntentEdit, click: IntentClick, dropEmpty: boolean) => {
    const wroteSince = intentOrder.wroteSince(target.key, click);
    /** Nothing goes out: a field that is no change without this save is none again, before whoever waits looks. */
    const notSent = () => flushSync(() => changeIntent(target.key, (current) => intentTurn(current, click.number)));
    for (let attempt = 1; ; attempt += 1) {
      // Asked before every attempt: a request that was not answered in time is not waited for any longer.
      if (intentOrder.newerSaved(target.key, click)) {
        console.info("fill: a newer intent of the gap was saved meanwhile; the older one is not written");
        return notSent();
      }
      if (intentOrder.newerUnanswered(target.key, click)) {
        console.info("fill: a newer intent of the gap has no answer and may be saved; the older one is not written");
        return notSent();
      }
      const { now, nowPositions } = newestOf(target);
      const savedNow = readIntent(now.gap);
      const { values, left } = fieldsToSave(edit, savedNow, wroteSince, nowPositions);
      if (left.length > 0) console.info(`fill: ${left.length} intent field(s) changed elsewhere are not written; the user chooses`);
      if (Object.keys(values).length === 0) return notSent();
      changeIntent(target.key, (current) => intentSent(intentTurn(current, click.number), savedNow, values, dropEmpty));
      try {
        await gapActions.setIntent.mutateAsync({
          opening, after: target.after.id, before: target.before.id, ...intentRequest(now.gap, values, nowPositions),
        });
      } catch (error) {
        if (!(error instanceof CoreError && error.type === INTENT_CONFLICT)) {
          flushSync(() => changeIntent(target.key, (current) => intentNotSaved(current, values)));
          throw error;
        }
        // Something else saved a field after the page read it, so the core wrote nothing. The page has read the project
        // again by now: the question about that field shows, and the fields without one are saved like in any save.
        console.info("fill: the intent was changed elsewhere before this save; nothing of it was written");
        flushSync(() => changeIntent(target.key, (current) => intentRefused(current, values, nowPositions)));
        if (!newestOf(target).shown) throw error;
        if (attempt >= INTENT_SAVE_ATTEMPTS) throw new Error(INTENT_NOT_SAVED, { cause: error });
        continue;
      }
      intentOrder.saved(target.key, click, values);
      // Drawn at once: leaving looks for drafts as soon as this resolves. What was edited on is not saved yet, and stays.
      flushSync(() => changeIntent(target.key, (current) => intentSaved(current, values, click.number)));
      return;
    }
  };

  const propose = async (signal: AbortSignal) => {
    if (!proposalPlugin) return [];
    const submitted = await gapActions.submitJob.mutateAsync({
      opening,
      pluginId: proposalPlugin.id,
      input: {
        cut_a: pair.after.imagePath,
        cut_b: pair.before.imagePath,
        intent: intentInput(pair).intent,
      },
      settings: defaultSettingsOf(proposalPlugin) as Record<string, Schema<"JsonValue">>,
      tag: gapTag(pair.after.id, pair.before.id),
      useCache: true,
    });
    const finished = await waitForPrompt(submitted.id, signal);
    if (finished.state !== "succeeded") throw new Error(finished.error ?? `Step suggestion job ${finished.state}`);
    return proposedSteps(finished.data.steps);
  };

  const handleDraftPrompt = async () => {
    if (!promptPlugin) return;
    const targetAfter = pair.after.id;
    const targetBefore = pair.before.id;
    const targetKey = pair.key;
    // The draft may replace only these: what is typed or saved while the job runs stays.
    const started = prompts.textsNow(pair);
    const controller = new AbortController();
    draftAborts.current.add(controller);
    clearErrors();
    setDraftingGaps((now) => new Set(now).add(targetKey));
    try {
      const submitted = await gapActions.submitJob.mutateAsync({
        opening,
        pluginId: promptPlugin.id,
        input: {
          cut_a: pair.after.imagePath,
          cut_b: pair.before.imagePath,
          intent: intentInput(pair).intent,
        },
        settings: defaultSettingsOf(promptPlugin) as Record<string, Schema<"JsonValue">>,
        tag: gapTag(targetAfter, targetBefore),
        useCache: true,
      });
      const finished = await waitForPrompt(submitted.id, controller.signal);
      if (controller.signal.aborted) return;
      if (finished.state !== "succeeded") {
        sayAt(targetKey, finished.error ?? `Prompt job ${finished.state}`);
        return;
      }

      const data = finished.data as Record<string, unknown>;
      const negative = typeof data.negative_prompt === "string" ? data.negative_prompt : "";
      const hasNegative = negative.trim() !== "";
      if (!hasNegative) console.info("fill: the draft has no negative prompt; the gap keeps the one it has");
      const text = typeof data.prompt === "string" ? data.prompt : "";
      const hasText = text.trim() !== "";
      if (!hasText) {
        // An empty draft is no draft: it must not clear the user's prompt, nor end what is offered beside it.
        console.info(`fill: the draft has no prompt${hasNegative ? "" : " and no negative prompt"}; the gap keeps the one it has`);
        sayAt(targetKey, hasNegative ? "The draft has no prompt. Yours stays as it is." : "The draft is empty. Your texts stay as they are.");
        if (!hasNegative) return;
      }
      const drafted: DraftedTexts = { ...(hasText && { text }), ...(hasNegative && { negative }) };
      const draftedFields = PROMPT_FIELDS.filter((field) => field === "negative" || hasText);
      const meta: DraftMeta = {
        ...(typeof data.category === "string" ? { category: data.category } : {}),
        ...(typeof data.style === "string" ? { style: data.style } : {}),
        ...(typeof data.similarity === "number" ? { similarity: data.similarity } : {}),
      };

      const by = `${finished.pluginId}@${finished.pluginVersion}`;
      const write = Symbol("draft");
      const startedUses = new Set<PromptField>();
      let written: DraftedTexts = {};
      let shownError: string | undefined;
      /** An old draft beside each of `fields` goes; the new one is offered where it is in `fresh`. */
      const endOldDrafts = (fields: readonly PromptField[], fresh: DraftedTexts) => {
        const lines = draftLines(fresh, by, meta);
        for (const field of fields) changeOffers(targetKey, field, (now) => afterNewDraft(now, lines[field]));
      };
      const { offer, failed } = await prompts.saveDrafted(pair, drafted, by, started, {
        onWrite: (before) => {
          written = before.replace;
          if (openingNow() !== opening) return;
          for (const field of PROMPT_FIELDS) {
            const next = before.replace[field];
            if (next === undefined) continue;
            const replaced: OfferText = {
              value: before.texts[field],
              by: before.by[field],
              meta: field === "text" ? (useUi.getState().draftMetadata.get(targetKey) ?? {}) : {},
            };
            if (!keepReplaced(replaced, next)) continue;
            const draft: OfferText = { value: next, by, meta };
            startOfferUse(targetKey, field, { used: { text: draft, draft }, replaced, write });
            startedUses.add(field);
          }
          if (startedUses.size > 0) console.info(`fill: the draft replaces ${[...startedUses].join(" and ")}; Put back is offered`);
        },
        onIn: ({ replace, offer: typedOver, typedOn }) => {
          if (openingNow() !== opening) return;
          for (const field of startedUses) changeOffers(targetKey, field, (now) => endUse(now, write, true, prompts.textsNow(pair)[field]));
          // The texts that were not written are offered below, once.
          endOldDrafts(draftedFields.filter((field) => written[field] !== undefined || drafted[field] === undefined), typedOver);
          if (replace.text !== undefined || typedOn.includes("text")) setDraftMeta(targetKey, meta);
          if (shownError !== undefined) unsayAt(targetKey, shownError);
        },
      });

      if (openingNow() === opening && wroteNothing(failed)) {
        for (const field of startedUses) changeOffers(targetKey, field, (now) => endUse(now, write, false, prompts.textsNow(pair)[field]));
      }

      if (controller.signal.aborted) return;
      // Without a write there was no answer either: then every old draft ends here.
      endOldDrafts(draftedFields.filter((field) => offer[field] || (!failed && offer[field] !== undefined) || !hasTexts(written)), offer);
      if (failed) {
        shownError = failed.message;
        sayAt(targetKey, failed.message);
      }
    } catch (err) {
      if (controller.signal.aborted || (err instanceof Error && err.name === "AbortError")) {
        return;
      }
      sayAt(targetKey, err instanceof Error ? err.message : String(err));
    } finally {
      draftAborts.current.delete(controller);
      // Once it is aborted, the gaps being drafted are those of another opening.
      if (!controller.signal.aborted) setDraftingGaps((now) => new Set([...now].filter((key) => key !== targetKey)));
    }
  };

  /**
   * Puts the text of a line beside a field in it and in the project: the draft, or one that was replaced. What it
   * replaces is offered in its place, from right before the write on, so also when the answer is late or lost. A text
   * typed on after the click stays, and so does the line.
   */
  const handleUseOffer = async (field: PromptField, used: FieldOffer) => {
    const { value, by, meta } = used.text;
    const { key } = pair;
    const write = Symbol(field);
    clearErrors();
    let shownError: string | undefined;
    const { failed } = await prompts.saveDrafted(pair, { [field]: value }, by, prompts.textsNow(pair), {
      pressed: true,
      onWrite: (before) => {
        // A second press finds the text in the field already: it replaces nothing.
        if (openingNow() !== opening || before.texts[field] === value) return;
        const replaced = {
          value: before.texts[field],
          by: before.by[field],
          meta: field === "text" ? (useUi.getState().draftMetadata.get(key) ?? {}) : {},
        };
        startOfferUse(key, field, { used, replaced, write });
      },
      onIn: ({ replace, typedOn }) => {
        if (openingNow() !== opening) return;
        changeOffers(key, field, (now) => endUse(now, write, true, prompts.textsNow(pair)[field]));
        if (field === "text" && (replace.text !== undefined || typedOn.includes("text"))) setDraftMeta(key, meta);
        if (shownError !== undefined) unsayAt(key, shownError);
      },
    });
    if (openingNow() !== opening) return;
    // Without an answer the use stays open, and the field tells until a version of the project names the write.
    if (wroteNothing(failed)) changeOffers(key, field, (now) => endUse(now, write, false, prompts.textsNow(pair)[field]));
    if (failed) {
      shownError = failed.message;
      sayAt(key, failed.message);
    }
  };
  const offerLines = (field: PromptField, shown: string) => (
    <DraftOffer
      field={field}
      offers={offers[field]}
      shown={shown}
      onUse={(line) => void handleUseOffer(field, line)}
      dismissed={dismissedIn(dismissed, pair.key, field)}
      onDismiss={(line) => dismissOffer(pair.key, field, shown, line)}
      onUndo={(one) => undoDismissOffer(one, shown)}
      onFocusField={() => {
        const box = (field === "text" ? promptFieldRef : negativeFieldRef).current;
        if (!box) return;
        box.focus();
        // A key still held down from pressing Dismiss writes nothing into the field; the next real press works at once.
        const held = (event: Event) => {
          if (event instanceof KeyboardEvent && event.type === "keydown" && event.repeat) event.preventDefault();
          else for (const type of ["keydown", "keyup", "blur"] as const) box.removeEventListener(type, held);
        };
        for (const type of ["keydown", "keyup", "blur"] as const) box.addEventListener(type, held);
      }}
    />
  );

  const parseSeed = (): number | null => {
    const trimmed = seedText.trim();
    if (!trimmed) return null;
    const num = Number(trimmed);
    if (!Number.isInteger(num) || num < 0 || num >= 2 ** 32) {
      throw new Error("Seed must be an integer between 0 and 4294967295.");
    }
    return num;
  };

  const validateAndPruneGen = async (): Promise<Record<string, Schema<"JsonValue">> | null> => {
    if (!genPlugin) return null;
    const pruned = pruneHiddenValues(currentGenSettings, genHiddenFields) as Record<string, Schema<"JsonValue">>;
    const check = await validateSettings.mutateAsync({ pluginId: genPlugin.id, values: pruned });
    if (!check.ok) {
      setGenIssues(check.issues);
      setActionError("Check the generation settings in Advanced.");
      return null;
    }
    setGenIssues([]);
    return (check.settings ?? pruned) as Record<string, Schema<"JsonValue">>;
  };

  const inputFor = (target: GapPair, prompt: string, negative: string) =>
    generationInput(project, target, intentDrafts[target.key] ?? readIntent(target.gap), {
      prompt, negative, count, role: genPlugin?.role, usesIntent: genPlugin?.capabilities.includes("intent") ?? false,
    });

  const handleGenerate = async (stage: "preview" | "final" = "final") => {
    if (!genPlugin) return;
    clearErrors();
    const click = intentOrder.click();
    const release = holdIntents([pair], click);
    try {
      const seed = parseSeed();
      const validated = await validateAndPruneGen();
      if (!validated || openingNow() !== opening) return; // validation is app-wide; the chain is not
      await prompts.save(pair);
      await saveIntent(pair, click);
      await gapActions.submitJob.mutateAsync({
        opening,
        pluginId: genPlugin.id,
        gap: [pair.after.id, pair.before.id],
        suggestedPlugin: suggestedFor(pair),
        input: inputFor(pair, promptText, negativePrompt),
        settings: validated,
        // A preview needs a seed its final can share; the core picks one when none is typed.
        seed,
        stage,
        tag: gapTag(pair.after.id, pair.before.id),
        useCache: true,
      });
    } catch (err) {
      if (openingNow() !== opening) return;
      trust.ask(err, genPlugin.id);
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      release();
    }
  };

  const selectedPairs = useMemo(
    () => allGaps.filter((g) => selectedGaps.has(g.key)),
    [allGaps, selectedGaps],
  );

  const handleBatchGenerate = async () => {
    if (!genPlugin || selectedPairs.length === 0) return;
    clearErrors();
    const click = intentOrder.click();
    const release = holdIntents(selectedPairs, click);
    try {
      const seed = parseSeed();
      const validated = await validateAndPruneGen();
      if (!validated || openingNow() !== opening) return; // validation is app-wide; the chain is not
      await prompts.save(pair);
      for (const target of selectedPairs) {
        if (openingNow() !== opening) {
          console.info("fill: the project changed; the rest of the batch is not submitted");
          return;
        }
        // A text whose save was refused earlier is saved first. The job gets the texts and the intent of the click,
        // also when the user edited on since.
        await prompts.save(target);
        await saveIntent(target, click);
        await gapActions.submitJob.mutateAsync({
          opening,
          pluginId: genPlugin.id,
          gap: [target.after.id, target.before.id],
          suggestedPlugin: suggestedFor(target),
          input: inputFor(target, prompts.valueOf(target, "text"), prompts.valueOf(target, "negative")),
          settings: validated,
          seed,
          tag: gapTag(target.after.id, target.before.id),
          useCache: true,
        });
      }
    } catch (err) {
      if (openingNow() !== opening) return;
      trust.ask(err, genPlugin.id);
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      release();
    }
  };

  const evalTargets = evalPlugin
    ? candidatesToEvaluate(stagingCandidates(pair.gap), evaluations, evalPlugin.id)
    : { paths: [], rerun: false };

  /** One evaluate job per candidate; the core lists their verdicts per gap from the run records. */
  const handleEvaluate = async () => {
    if (!evalPlugin || evalTargets.paths.length === 0) return;
    clearErrors();
    const click = intentOrder.click();
    const release = holdIntents([pair], click);
    try {
      const hidden = normalizeSettingsSchema(evalPlugin.settingsSchema, evalPlugin.capabilities).hiddenFields;
      const pruned = pruneHiddenValues(currentEvalSettings, hidden) as Record<string, Schema<"JsonValue">>;
      const check = await validateSettings.mutateAsync({ pluginId: evalPlugin.id, values: pruned });
      if (!check.ok) {
        setEvalIssues(check.issues);
        return;
      }
      setEvalIssues([]);
      if (openingNow() !== opening) return;
      const settings = (check.settings ?? pruned) as Record<string, Schema<"JsonValue">>;
      await prompts.save(pair);
      await saveIntent(pair, click);
      // The same intent and key timing the candidates were generated for, so the checklist matches.
      const { cut_a, cut_b, intent, timing } = inputFor(pair, promptText, negativePrompt);
      for (const candidate of evalTargets.paths) {
        if (openingNow() !== opening) {
          console.info("fill: the project changed; the remaining evaluations are not submitted");
          return;
        }
        await gapActions.submitJob.mutateAsync({
          opening,
          pluginId: evalPlugin.id,
          gap: [pair.after.id, pair.before.id],
          input: {
            cut_a,
            cut_b,
            candidate,
            prompt: promptText,
            ...(intent ? { intent: intent as Schema<"JsonValue"> } : {}),
            ...(timing ? { timing: timing as Schema<"JsonValue"> } : {}),
          },
          settings,
          tag: gapTag(pair.after.id, pair.before.id),
          useCache: true,
        });
      }
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      release();
    }
  };

  const reuseRun = (run: GapRun) => {
    const { id } = splitPluginRef(run.plugin);
    const matched = generatePlugins.find((p) => p.id === id);
    const targetPlugin = matched ?? genPlugin;
    if (matched) setSelectedGenId(matched.id);
    if (targetPlugin) {
      const normalized = normalizeSettingsSchema(targetPlugin.settingsSchema, targetPlugin.capabilities);
      const key = settingsSchemaSignature(targetPlugin);
      setSettingsByPlugin((prev) => ({
        ...prev,
        [key]: reusedRunSettings(run.settings, prev[key] ?? defaultSettingsOf(targetPlugin), normalized),
      }));
    }
    if (run.seed !== null) setSeedText(String(run.seed));
    setGenIssues([]);
  };

  const runsNewestFirst = useMemo(() => [...(pair.gap?.runs ?? [])].reverse(), [pair.gap]);
  const drafting = draftingGaps.has(pair.key);
  const submitting = gapActions.submitJob.isPending || gapActions.setIntent.isPending || validateSettings.isPending;

  const refusals = prompts.refusals(pair);

  return (
    <aside className="fill-inspector" aria-label="Gap inspector" data-testid="fill-inspector">
      {[gapErrors[pair.key], trust.answered(actionError) ? null : actionError].map((message, place) => (message ? (
        <p key={place} className="error banner" data-testid="inspector-error">
          {message}
        </p>
      ) : null))}

      <div className="inspector-block block-head fill-view-heading">
        <strong>{advanced ? "Advanced" : "Intent"}</strong>
        <span className="spacer" />
        <button type="button" aria-keyshortcuts="Alt+A" aria-pressed={advanced} data-testid="fill-advanced-toggle"
          onClick={() => setAdvanced((open) => !open)}>{advanced ? "Back to intent" : "Advanced"}</button>
      </div>
      {!advanced ? (
        <IntentCard key={pair.key} draft={intentDraft} positions={positions}
          savedChanged={Object.fromEntries(askedIntentFields.map((field) => [field, savedFieldText(field, savedIntent)]))}
          onChange={(changed) => changeIntent(pair.key, (edit) => typeIntent(edit, savedIntent, changed))}
          onKeepField={(field) => {
            console.info(`fill: the user keeps their intent field (${field}) over the saved one`);
            changeIntent(pair.key, (edit) => keepField(edit, field, savedIntent));
          }}
          onTakeField={(field) => {
            console.info(`fill: the user takes the saved intent field (${field})`);
            changeIntent(pair.key, (edit) => takeSavedField(edit, field));
            // Their own choice: edited suggestions stay without a second question about the same change.
            if (field === "description") suggestions.keep(pair.key, savedIntent.description);
          }}
          onSave={() => {
            clearErrors();
            void saveIntent(pair, intentOrder.click(), true).catch((error: unknown) => setActionError(error instanceof Error ? error.message : String(error)));
          }}
          suggestions={suggestionsFor(suggestions.all, pair.key, intentDraft.description)}
          onSuggest={() => void suggestions.suggest(pair.key, intentDraft.description, propose, () => latestDescription.current(pair))}
          onEditSuggestion={(id, text) => suggestions.edit(pair.key, id, text, intentDraft.description)}
          onRemoveSuggestion={(id) => suggestions.remove(pair.key, id)}
          onDiscardSuggestions={() => suggestions.discard(pair.key)}
          onKeepSuggestions={() => suggestions.keep(pair.key, intentDraft.description)}
          onDropSuggestions={() => {
            console.info("fill: the user drops edited suggested steps after the description changed");
            suggestions.discard(pair.key);
          }}
          proposalUsesGemini={proposalPlugin?.id === "prompt.gemini-steps"} proposalUnavailable={!proposalPlugin || proposalPlugin.unavailableReason !== null}
          dirty={Object.keys(unsavedFields(activeEdit)).length > 0} saving={submitting}
        />
      ) : null}

      <div hidden={!advanced} data-testid="fill-advanced-settings">
      <section className="inspector-block">
        <div className="block-head">
          <span className="label">Prompt</span>
          {savedBy ? (
            <span className="pill" data-testid="gap-prompt-by">
              {savedBy}
            </span>
          ) : savedPrompt ? (
            <span className="pill" data-testid="gap-prompt-by">
              manual
            </span>
          ) : null}
        </div>
        <div className="row">
          <select
            aria-label="Prompt plugin"
            data-testid="prompt-plugin-select"
            value={promptPlugin?.id ?? ""}
            disabled={promptPlugins.length === 0}
            onChange={(e) => setSelectedPromptId(e.target.value)}
          >
            {promptPlugins.length === 0 ? <option value="">{missingPluginText(pluginsQuery, "No prompt plugins")}</option> : null}
            {promptPlugins.map((p) => (
              <option key={p.id} value={p.id}>
                {p.id}
              </option>
            ))}
          </select>
          <button
            type="button"
            data-testid="draft-prompt"
            disabled={!promptPlugin || promptPlugin.unavailableReason !== null || drafting || gapActions.submitJob.isPending}
            onClick={() => void handleDraftPrompt()}
          >
            {drafting ? "Drafting…" : "Draft prompt"}
          </button>
        </div>
        {draftMeta && (draftMeta.category || draftMeta.style || draftMeta.similarity !== undefined) ? (
          <p className="muted meta-line" data-testid="prompt-meta">
            {[draftMeta.category, draftMeta.style, draftMeta.similarity !== undefined ? `pHash ${draftMeta.similarity}` : null]
              .filter(Boolean)
              .join(" · ")}
          </p>
        ) : null}
        {/* Keyed: a field left by its gap loses the focus, so what is typed on does not go into the next gap. */}
        <textarea
          ref={promptFieldRef}
          key={`text ${pair.key}`}
          rows={4}
          data-testid="gap-prompt"
          aria-label="Gap prompt"
          placeholder="Describe the in-between moment between A and B…"
          value={promptText}
          onChange={(e) => prompts.type(pair, "text", e.target.value)}
          onBlur={() => saveTyped(["text"])}
        />
        {offerLines("text", promptText)}
        <input
          ref={negativeFieldRef}
          key={`negative ${pair.key}`}
          type="text"
          data-testid="gap-negative-prompt"
          aria-label="Negative prompt"
          placeholder="Negative prompt (optional)"
          value={negativePrompt}
          onChange={(e) => prompts.type(pair, "negative", e.target.value)}
          onBlur={() => saveTyped(["negative"])}
        />
        {offerLines("negative", negativePrompt)}
        <div className="row">
          <button
            type="button"
            data-testid="save-prompt"
            disabled={!prompts.isTyped(pair) || prompts.saving}
            onClick={() => saveTyped()}
          >
            Save prompt
          </button>
        </div>
      </section>

      <section className="inspector-block">
        <div className="block-head">
          <span className="label">Generate</span>
        </div>
        {genPlugin && <ModelLicence licence={genPlugin.modelLicence} className="muted" />}
        <div className="row gen-params">
          <label className="inline-field">
            Count
            <input
              type="number"
              min={1}
              max={16}
              data-testid="generate-count"
              value={count}
              onChange={(e) => setCount(Number(e.target.value))}
            />
          </label>
          <label className="inline-field">
            Seed
            <input
              type="number"
              min={0}
              placeholder="Random"
              data-testid="generate-seed"
              value={seedText}
              onChange={(e) => setSeedText(e.target.value)}
            />
          </label>
        </div>
        {genPlugin ? (
          <SettingsForm
            plugin={genPlugin}
            value={currentGenSettings}
            onChange={(next) => {
              setSettingsByPlugin((prev) => ({ ...prev, [genSettingsKey]: next }));
              setGenIssues([]);
            }}
            issues={genIssues}
            disabled={submitting}
          />
        ) : null}
      </section>
      </div>
      <section className="inspector-block" data-testid="gap-route">
        <div className="block-head">
          <span className="label">Gap class</span>
          <span className="spacer" />
          {gapClass ? (
            <span className="pill" data-testid="gap-class-by" title={gapClass.runId ? `run ${gapClass.runId}` : undefined}>
              {gapClass.by === null ? "set by you" : `computed · ${gapClass.by}`}
            </span>
          ) : null}
        </div>
        <div className="row">
          <select
            aria-label="Gap class"
            data-testid="gap-class-select"
            value={gapClass?.value ?? ""}
            disabled={gapActions.setGapClass.isPending}
            onChange={(e) => setClass(GAP_CLASSES.find((c) => c === e.target.value) ?? "")}
          >
            <option value="">
              {classifying.has(classifyMarker) ? "Classifying…" : gapClass ? "Auto (compute again)" : "Not classified"}
            </option>
            {GAP_CLASSES.map((c) => (
              <option key={c} value={c}>
                {GAP_CLASS_LABELS[c]}
              </option>
            ))}
          </select>
          {!classifier && !gapClass ? <span className="muted">{missingPluginText(pluginsQuery, "No classifier plugin")}</span> : null}
          {classifier && !gapClass && !classifying.has(classifyMarker) ? (
            <button type="button" className="mini" data-testid="gap-classify" onClick={() => void classify(pair)}>
              Classify
            </button>
          ) : null}
        </div>
        {classifyErrors[classifyMarker] ? (
          <p className="error meta-line" role="alert" data-testid="gap-classify-error">
            {classifyErrors[classifyMarker]}
          </p>
        ) : null}
        {gapClass ? <p className="muted meta-line" data-testid="gap-class-hint">{GAP_CLASS_HINTS[gapClass.value]}</p> : null}
        <div className="row">
          <select
            aria-label="Engine"
            data-testid="generate-plugin-select"
            value={genPlugin?.id ?? ""}
            disabled={generatePlugins.length === 0}
            onChange={(e) => {
              setSelectedGenId(e.target.value);
              setGenIssues([]);
            }}
          >
            {generatePlugins.length === 0 ? <option value="">{missingPluginText(pluginsQuery, "No generation plugins")}</option> : null}
            {generatePlugins.map((p) => (
              <option key={p.id} value={p.id}>
                {p.id}
                {p.role === "motion" ? " (clip)" : ""}
                {p.id === suggestion.engine?.id ? " (suggested)" : ""}
                {p.unavailableReason ? " (offline)" : ""}
              </option>
            ))}
          </select>
          {suggestion.engine && genPlugin?.id !== suggestion.engine.id ? (
            <button
              type="button"
              className="mini"
              data-testid="use-suggested-engine"
              onClick={() => {
                setSelectedGenId(suggestion.engine?.id ?? "");
                setGenIssues([]);
              }}
            >
              Use suggested
            </button>
          ) : null}
        </div>
        {gapClass && suggestion.engine ? (
          <p className="muted meta-line" data-testid="suggested-engine">
            Suggested for {GAP_CLASS_LABELS[gapClass.value].toLowerCase()} gaps: {suggestion.engine.id}
            {suggestion.engine.role === "motion" ? " (a clip)" : ""}
            {genPlugin?.id === suggestion.engine.id ? " · in use" : ""}
          </p>
        ) : null}
        {gapClass && pluginsQuery.data && !suggestion.engine ? (
          <p className="muted meta-line" data-testid="no-suggested-engine">
            No installed engine declares that it suits {GAP_CLASS_LABELS[gapClass.value].toLowerCase()} gaps.
          </p>
        ) : null}
        {genPlugin?.workflowEditable ? (
          <div className="workflow-revision-bar" data-testid="workflow-revision-bar">
            <span className="pill" data-testid="workflow-revision-badge">
              {workflowPack ? workflowRevisionLabel(workflowPack, genPlugin.overridesBase) : "Workflow"}
            </span>
            {genPlugin.projectTrusted === false ? (
              <button
                type="button"
                className="mini warn-btn"
                data-testid="fill-untrusted-review"
                onClick={() => openTrustDialog(genPlugin.id)}
              >
                Unconfirmed · Review
              </button>
            ) : null}
            {workflowRevertOptions.length > 1 ? (
              <select
                aria-label="Revert workflow target"
                data-testid="workflow-revert-select"
                value={selectedRevertValue}
                disabled={revertWorkflow.isPending}
                onChange={(e) =>
                  setRevertTargetByPlugin((prev) => ({ ...prev, [genPlugin.id]: e.target.value }))
                }
              >
                {workflowRevertOptions.map((target) => (
                  <option key={target.id ?? "__base__"} value={target.id ?? ""}>
                    {target.label}
                  </option>
                ))}
              </select>
            ) : null}
            {workflowRevertOptions.length > 0 ? (
              <button
                type="button"
                className="mini"
                data-testid="workflow-revert-btn"
                disabled={revertWorkflow.isPending}
                title={workflowRevertOptions.find((t) => (t.id ?? "") === selectedRevertValue)?.label}
                onClick={handleRevertWorkflow}
              >
                {revertWorkflow.isPending ? "Reverting…" : "Revert workflow"}
              </button>
            ) : null}
          </div>
        ) : null}
        {pair.depth === 0 ? (
          <>
            <div className="row">
              <label className="inline-field">
                Transition instead
                <select
                  aria-label="Transition instead of generated frames"
                  data-testid="gap-transition-select"
                  value={pair.gap?.transition ?? ""}
                  disabled={gapActions.setTransition.isPending}
                  onChange={(e) => setTransition(e.target.value)}
                >
                  <option value="">None (play the chosen frames)</option>
                  {GAP_TRANSITIONS.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            {pair.gap?.transition ? (
              <p className="muted meta-line" data-testid="gap-transition-note">
                The timeline plays a {pair.gap.transition} transition into {pair.before.id}; chosen frames
                {pair.gap.children.length > 0 ? " and the accepted keys inside this gap" : ""} are kept but not played.
              </p>
            ) : suggestion.transition ? (
              <p className="muted meta-line" data-testid="gap-transition-hint">
                Cut gaps often read best as a plain transition (cut, fade or zoom) instead of generated frames.
              </p>
            ) : null}
          </>
        ) : null}
      </section>

      <div className="inspector-block">
        <button
          type="button"
          className="primary generate-cta"
          data-testid="generate-btn"
          disabled={!genPlugin || genPlugin.unavailableReason !== null || submitting}
          onClick={() => void handleGenerate("final")}
        >
          {genPlugin?.role === "motion" ? "Generate clip" : `Generate ×${Math.min(16, Math.max(1, Math.round(count) || 1))}`}
        </button>
        <button
          type="button"
          data-testid="preview-btn"
          title="Quick low-cost run with the same seed; make it final from the Jobs drawer"
          disabled={!genPlugin || genPlugin.unavailableReason !== null || submitting}
          onClick={() => void handleGenerate("preview")}
        >
          Preview
        </button>
        {genPlugin?.unavailableReason ? <PluginUnavailable reason={genPlugin.unavailableReason} /> : null}
        {!genPlugin ? <p className="muted meta-line">{missingPluginText(pluginsQuery, "No generation plugin is installed.")}</p> : null}
      </div>

      {evaluatePlugins.length > 0 ? (
        <section className="inspector-block" data-testid="evaluate-panel">
          <div className="block-head">
            <span className="label">Evaluate</span>
          </div>
          <div className="row">
            <select
              aria-label="Evaluation plugin"
              data-testid="evaluate-plugin-select"
              value={evalPlugin?.id ?? ""}
              onChange={(e) => {
                setSelectedEvalId(e.target.value);
                setEvalIssues([]);
              }}
            >
              {evaluatePlugins.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.id}
                  {p.unavailableReason ? " (offline)" : ""}
                </option>
              ))}
            </select>
          </div>
          {evalPlugin ? (
            <SettingsForm
              plugin={evalPlugin}
              value={currentEvalSettings}
              onChange={(next) => {
                setSettingsByPlugin((prev) => ({ ...prev, [evalSettingsKey]: next }));
                setEvalIssues([]);
              }}
              issues={evalIssues}
              disabled={submitting}
            />
          ) : null}
          <button
            type="button"
            data-testid="evaluate-btn"
            title="Score every candidate of this gap; scores and comments show on the candidates"
            disabled={!evalPlugin || evalPlugin.unavailableReason !== null || submitting || evalTargets.paths.length === 0}
            onClick={() => void handleEvaluate()}
          >
            {evalTargets.paths.length === 0
              ? "No candidates to evaluate"
              : `${evalTargets.rerun ? "Re-evaluate" : "Evaluate"} ${evalTargets.paths.length} ${
                  evalTargets.paths.length === 1 ? "candidate" : "candidates"
                }`}
          </button>
        </section>
      ) : null}

      <ClipPanel key={`clip:${pair.key}`} pair={pair} project={project} />

      <div hidden={!advanced}>
      {selectedPairs.length > 0 ? (
        <section className="inspector-block batch-box" data-testid="batch-panel">
          <div className="block-head">
            <span className="label">Batch ({selectedPairs.length} selected)</span>
            <span className="spacer" />
            <button type="button" className="mini" data-testid="batch-clear-btn" onClick={clearSelectedGaps}>
              Clear
            </button>
          </div>
          <button
            type="button"
            className="primary generate-cta"
            data-testid="batch-generate-btn"
            disabled={!genPlugin || genPlugin.unavailableReason !== null || submitting}
            onClick={() => void handleBatchGenerate()}
          >
            Generate {selectedPairs.length} selected {selectedPairs.length === 1 ? "gap" : "gaps"}
          </button>
          <p className="muted meta-line" data-testid="batch-engine-note">
            Every selected gap runs {genPlugin?.id ?? "the current engine"} with these settings, whatever engine
            each gap has selected or is suggested.
          </p>
          <div className="batch-links">
            {selectedPairs.map((g) => (
              <button
                key={g.key}
                type="button"
                className="mini"
                onClick={() => setActiveGap([g.after.id, g.before.id])}
              >
                {g.after.id}→{g.before.id}
              </button>
            ))}
          </div>
        </section>
      ) : null}

      <section className="inspector-block" data-testid="gap-runs">
        <div className="block-head">
          <span className="label">Run history ({runsNewestFirst.length})</span>
        </div>
        {runsNewestFirst.length === 0 ? (
          <p className="muted">No runs recorded for this gap yet.</p>
        ) : (
          <ul className="run-list">
            {runsNewestFirst.map((run, idx) => (
              <li key={`${run.plugin}-${run.seed ?? "none"}-${idx}`} className="run-row" data-testid="gap-run-item">
                <div className="run-summary">
                  <b>{run.plugin}</b>
                  <span className="muted">
                    seed {run.seed ?? "—"} · {run.outputs.length} out
                    {run.elapsedSec !== null ? ` · ${run.elapsedSec.toFixed(1)} s` : ""}
                  </span>
                </div>
                <button
                  type="button"
                  className="mini"
                  data-testid="reuse-run-settings"
                  onClick={() => reuseRun(run)}
                >
                  Reuse settings
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>
      </div>
      {refusals.length > 0 ? (
        <div className="error prompt-refused" role="alert" data-testid="prompt-refused">
          {refusals.map((text) => <p key={text}>{text}</p>)}
        </div>
      ) : null}
    </aside>
  );
}
