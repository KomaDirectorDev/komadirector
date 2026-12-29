import { type ReactNode } from "react";
import { INTENT_FIELD_NAMES, type IntentField } from "./intentEdits.ts";
import { type GapPositions, type IntentDraft, keyFraction } from "./model.ts";
import type { GapSuggestions } from "./stepSuggestions.ts";

type Step = IntentDraft["steps"][number];

/**
 * The intent of one gap: description, steps, camera and what to keep or avoid. The changes and the suggested steps
 * are kept by the inspector, because this card goes away with its gap and with Advanced. A changed field that was
 * saved elsewhere meanwhile has a line to choose between the two, and Save intent is off until then.
 */
export function IntentCard({
  draft, savedChanged, positions, onChange, onKeepField, onTakeField, onSave, suggestions, onSuggest, onEditSuggestion, onRemoveSuggestion, onDiscardSuggestions,
  onKeepSuggestions, onDropSuggestions, proposalUsesGemini, proposalUnavailable, dirty, saving,
}: {
  /** What is on screen: the saved intent with the user's changes. */
  draft: IntentDraft;
  /** The changed fields that were saved elsewhere meanwhile, with the saved value to show. */
  savedChanged: Readonly<Partial<Record<IntentField, string>>>;
  positions: GapPositions;
  /** The user changed these fields. */
  onChange: (changed: Partial<IntentDraft>) => void;
  /** The user keeps their own value of the field over the saved one. */
  onKeepField: (field: IntentField) => void;
  /** The user takes the saved value of the field. */
  onTakeField: (field: IntentField) => void;
  onSave: () => void;
  /** Steps suggested for this description, or edited ones kept after the description changed elsewhere. */
  suggestions: GapSuggestions | undefined;
  onSuggest: () => void;
  onEditSuggestion: (id: number, text: string) => void;
  onRemoveSuggestion: (id: number) => void;
  /** The description changes: suggestions made for the old one are void. */
  onDiscardSuggestions: () => void;
  /** The user keeps their edited suggestions over a description that changed elsewhere. */
  onKeepSuggestions: () => void;
  /** The user drops their edited suggestions after the description changed elsewhere. */
  onDropSuggestions: () => void;
  proposalUsesGemini: boolean;
  proposalUnavailable: boolean;
  dirty: boolean;
  saving: boolean;
}) {
  const { items = [], suggesting = false, message = "", descriptionChanged = false } = suggestions ?? {};

  function changeStep(index: number, patch: Partial<Step>) {
    onChange({ steps: draft.steps.map((step, i) => i === index ? { ...step, ...patch } : step) });
  }

  const choosing = Object.keys(savedChanged).length > 0;
  const question = (field: IntentField): ReactNode => savedChanged[field] === undefined ? null : (
    <div className="banner row" role="status" data-testid="saved-intent-changed" data-field={field}>
      <span>
        The saved {INTENT_FIELD_NAMES[field]} changed while you were editing (now: {savedChanged[field]}). Yours {field === "steps" ? "are" : "is"} kept and not applied.
      </span>
      <button type="button" disabled={saving} onClick={() => onKeepField(field)}>Keep mine</button>
      <button type="button" disabled={saving} onClick={() => onTakeField(field)}>
        {field === "steps" ? "Take the saved ones" : "Take the saved one"}
      </button>
    </div>
  );

  return (
    <section className="inspector-block intent-card" aria-label="Intent" data-testid="intent-card">
      <label className="intent-field">
        Description
        <textarea
          rows={3}
          placeholder="What happens between these cuts?"
          value={draft.description}
          onChange={(event) => {
            onDiscardSuggestions();
            onChange({ description: event.target.value });
          }}
        />
      </label>
      {question("description")}

      <div className="block-head">
        <strong>Steps</strong>
        <span className="spacer" />
        <button type="button" className="mini" onClick={() => onChange({
          steps: [...draft.steps, { text: "", at: 0.5, keyId: null }],
        })}>Add step</button>
        <button
          type="button"
          className="mini"
          disabled={proposalUnavailable || suggesting || descriptionChanged || !draft.description.trim()}
          title={proposalUnavailable ? "A prompt plugin with step suggestions is required" :
            descriptionChanged ? "Choose whether to keep or drop your edited suggestions first" :
            proposalUsesGemini ? "Send the description to Gemini to suggest steps" : undefined}
          onClick={onSuggest}
        >{suggesting ? "Suggesting…" : proposalUsesGemini ? "Suggest with Gemini" : "Suggest steps"}</button>
      </div>
      {message ? <p className="muted meta-line" role="status">{message}</p> : null}
      {draft.steps.map((step, index) => {
        const number = index + 1;
        const key = positions.keys.find((item) => item.id === step.keyId);
        const linkedFraction = key && keyFraction(key, positions);
        return (
          <div className="intent-step" key={index}>
            <div className="intent-step-edit">
              <input type="text" aria-label={`Step ${number}`} placeholder="What happens?" value={step.text}
                onChange={(event) => changeStep(index, { text: event.target.value })} />
              <button type="button" className="mini" aria-label={`Remove step ${number}`}
                onClick={() => onChange({ steps: draft.steps.filter((_, i) => i !== index) })}>×</button>
            </div>
            <div className="intent-step-edit">
              <select aria-label={`Key for step ${number}`} value={key?.id ?? ""} onChange={(event) => {
                const selected = positions.keys.find((item) => item.id === event.target.value);
                changeStep(index, { keyId: selected?.id ?? null, at: (selected && keyFraction(selected, positions)) ?? linkedFraction ?? step.at });
              }}>
                <option value="">No linked key</option>
                {positions.keys.map((item) => <option key={item.id} value={item.id}>{item.id} (frame {item.frameInGap})</option>)}
              </select>
              {key ? (
                <output aria-label={`Time for step ${number}`}>
                  Frame {key.frameInGap}
                  {linkedFraction !== undefined ? ` · ${Math.round(linkedFraction * 100)}%` : ""}
                </output>
              ) : (
                <label className="inline-field">
                  <input type="number" min={0} max={100} aria-label={`Time for step ${number} (%)`}
                    value={Math.round(step.at * 100)}
                    onChange={(event) => changeStep(index, { at: Math.min(100, Math.max(0, Number(event.target.value))) / 100 })} />%
                </label>
              )}
            </div>
          </div>
        );
      })}

      {question("steps")}
      {descriptionChanged ? (
        <div className="banner row" role="status" data-testid="saved-description-changed">
          <span>
            The saved description changed while you were editing. Your edited{" "}
            {items.length === 1 ? "suggestion is" : "suggestions are"} kept and not applied.
          </span>
          <button type="button" onClick={onKeepSuggestions}>Keep mine</button>
          <button type="button" onClick={onDropSuggestions}>
            {items.length === 1 ? "Drop it" : "Drop them"}
          </button>
        </div>
      ) : null}
      {items.map((step, index) => (
        <div className="intent-step suggestion" key={step.id}>
          <label className="intent-field">
            Suggested step {index + 1} · {Math.round(step.at * 100)}%
            <input type="text" value={step.text} onChange={(event) => onEditSuggestion(step.id, event.target.value)} />
          </label>
          <div className="row">
            <button type="button" className="mini" disabled={descriptionChanged || !step.text.trim()} onClick={() => {
              onChange({ steps: [...draft.steps, { text: step.text, at: step.at, keyId: null }] });
              onRemoveSuggestion(step.id);
            }}>Add suggestion</button>
            <button type="button" className="mini" onClick={() => onRemoveSuggestion(step.id)}>Dismiss</button>
          </div>
        </div>
      ))}
      <label className="intent-field">
        Camera
        <input type="text" value={draft.camera} onChange={(event) => onChange({ camera: event.target.value })} />
      </label>
      {question("camera")}
      <div className="intent-lists">
        <label className="intent-field">
          Keep
          <textarea rows={2} placeholder="One item per line" value={draft.keep}
            onChange={(event) => onChange({ keep: event.target.value })} />
        </label>
        <label className="intent-field">
          Avoid
          <textarea rows={2} placeholder="One item per line" value={draft.avoid}
            onChange={(event) => onChange({ avoid: event.target.value })} />
        </label>
      </div>
      {question("keep")}
      {question("avoid")}
      <button type="button" disabled={!dirty || saving || choosing}
        title={choosing ? "Choose which value to keep first" : undefined} onClick={onSave}>Save intent</button>
    </section>
  );
}
