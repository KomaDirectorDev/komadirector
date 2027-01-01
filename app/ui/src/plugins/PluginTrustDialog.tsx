/**
 * Confirmation dialog for received project-local workflow packs.
 *
 * Shown when a run is refused as untrusted (`ProjectPluginUntrustedError`) or when the user clicks
 * the Project override / Project pack badge in the Plugins drawer. Displays the core-computed
 * summary, everything in the pack, node safety tiers, whether the pack replaces a base plugin, model licence status and
 * the exact hashes being confirmed via `POST /plugins/{plugin_id}/trust`.
 *
 * The user confirms only what the dialog showed: it keeps the first view read after it opened. When the pack
 * changes meanwhile it says so, and nothing can be confirmed until the user asked for the new one.
 */
import { useEffect, useRef, useState } from "react";
import { customNodeBadgeLabel } from "../assistant/workflow-approval.ts";
import { useConfirmPluginTrust, usePluginTrust, useShownOpening } from "../core/queries.ts";
import { ModelLicence } from "./ModelLicence.tsx";
import { canConfirmTrust, type ProjectPluginTrustView, samePack, shortHash, trustSafetyStatus } from "./trust-model.ts";

/** Asks the user to trust a plugin for the project shown; the trust names that project's opening. Give it the plugin as `key`. */
export function PluginTrustDialog({ pluginId, onClose }: { pluginId: string; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const trustQuery = usePluginTrust(pluginId);
  const confirmTrust = useConfirmPluginTrust();
  // Changes name the opening rendered when the user acts.
  const opening = useShownOpening();
  // Data the cache had from an earlier opening of the dialog may be of an older pack.
  const latest = trustQuery.isFetchedAfterMount ? (trustQuery.data ?? null) : null;
  const [view, setView] = useState<ProjectPluginTrustView | null>(null);
  if (view === null && latest !== null) setView(latest);
  const changed = view !== null && latest !== null && !samePack(view, latest);

  useEffect(() => {
    const dialog = ref.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);

  const handleConfirm = () => {
    if (!view || changed || !canConfirmTrust(view)) return;
    confirmTrust.mutate(
      {
        opening,
        pluginId: view.pluginId,
        workflowHash: view.workflowHash,
        mappingHash: view.mappingHash,
      },
      // Refused: perhaps the pack changed before this page heard of it.
      { onSuccess: () => onClose(), onError: () => void trustQuery.refetch() },
    );
  };

  const showNew = () => {
    confirmTrust.reset();
    setView(latest);
  };

  const safetyStatus = view ? trustSafetyStatus(view.safety) : null;

  return (
    <dialog
      ref={ref}
      className="trust-dialog"
      data-testid="plugin-trust-dialog"
      aria-labelledby="plugin-trust-title"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="trust-dialog-body">
        <header className="trust-dialog-head">
          <h2 id="plugin-trust-title">Review project workflow pack</h2>
          <span className="spacer" />
          <button type="button" aria-label="Close" onClick={onClose}>
            ✕
          </button>
        </header>

        <p className="trust-plugin-id" data-testid="trust-plugin-id">
          <strong>{pluginId}</strong>
        </p>

        {view === null && !trustQuery.error ? <p className="muted">Inspecting workflow pack…</p> : null}
        {trustQuery.error && view === null ? (
          <p className="error banner" role="alert" data-testid="trust-error">
            {trustQuery.error.message}
          </p>
        ) : null}

        {view ? (
          <div className="trust-details">
            {view.overridesBase ? (
              <div className="settings-callout" data-testid="trust-overrides-base">
                <strong>Replaces base plugin:</strong> this project-local pack overrides the built-in or user{" "}
                <code>{view.pluginId}</code> plugin while this project is open.
              </div>
            ) : (
              <p className="muted" data-testid="trust-project-only">
                Project-local workflow pack (does not replace a base plugin).
              </p>
            )}

            <section className="trust-section">
              <h3>Contents</h3>
              <p data-testid="trust-summary">{view.safety.summary || `${view.safety.nodeCount} nodes`}</p>
              {view.safety.contents.length > 0 ? (
                <details className="trust-contents" data-testid="trust-contents">
                  <summary>Show everything in this pack ({view.safety.contents.length} lines)</summary>
                  <ul className="workflow-diff-lines">
                    {view.safety.contents.map((line, idx) => (
                      <li key={idx}>{line}</li>
                    ))}
                  </ul>
                </details>
              ) : null}
              <div className="trust-tier-row" data-testid="trust-safety-tiers">
                {safetyStatus === "builtin" ? (
                  <span className="settings-badge ok" data-testid="trust-tier-builtin">
                    Built-in nodes only
                  </span>
                ) : null}
                {safetyStatus === "custom" ? (
                  <span className="settings-badge env" data-testid="trust-tier-custom">
                    Uses custom nodes
                  </span>
                ) : null}
                {safetyStatus === "blocked" ? (
                  <span className="settings-badge error" data-testid="trust-tier-blocked">
                    Blocked nodes present
                  </span>
                ) : null}
                <span className={`settings-badge ${view.safety.liveChecked ? "ok" : "env"}`} data-testid="trust-live-check">
                  {view.safety.liveChecked
                    ? "Checked against server"
                    : view.safety.liveSkippedReason
                      ? `Offline check (${view.safety.liveSkippedReason})`
                      : "Offline check only"}
                </span>
                {view.trusted ? (
                  <span className="settings-badge ok" data-testid="trust-confirmed-badge">
                    Confirmed on this machine
                  </span>
                ) : null}
              </div>

              {view.safety.blockedNodes.length > 0 ? (
                <div className="workflow-error-box" data-testid="trust-blocked-nodes">
                  <div className="workflow-warning-title">Blocked nodes (cannot be confirmed)</div>
                  <div className="workflow-node-badges">
                    {view.safety.blockedNodes.map((node) => (
                      <span key={node.classType} className="settings-badge error" title={node.reason || undefined}>
                        ✕ {node.classType}
                        {node.reason ? ` — ${node.reason}` : ""}
                      </span>
                    ))}
                  </div>
                </div>
              ) : null}

              {view.safety.customNodes.length > 0 ? (
                <div className="workflow-warning-box" data-testid="trust-custom-nodes">
                  <div className="workflow-warning-title">Custom nodes</div>
                  <div className="workflow-node-badges">
                    {view.safety.customNodes.map((node) => (
                      <span
                        key={`${node.classType}:${node.package ?? ""}`}
                        className="settings-badge env"
                        title={node.reason || node.pythonModule || undefined}
                      >
                        ⚠ {customNodeBadgeLabel(node)}
                      </span>
                    ))}
                  </div>
                </div>
              ) : null}
            </section>

            <section className="trust-section">
              <h3>Model licence</h3>
              <ModelLicence licence={view.safety.modelLicence} className="muted" />
            </section>

            <section className="trust-section" data-testid="trust-hashes">
              <h3>Pack hashes</h3>
              <dl className="trust-hash-list">
                <dt>Workflow</dt>
                <dd title={view.workflowHash}>
                  <code data-testid="trust-workflow-hash">{shortHash(view.workflowHash)}</code>
                </dd>
                <dt>Mapping</dt>
                <dd title={view.mappingHash}>
                  <code data-testid="trust-mapping-hash">{shortHash(view.mappingHash)}</code>
                </dd>
              </dl>
              <p className="muted settings-note">
                Trust is saved in your user configuration on this machine for these exact hashes, never inside the
                project folder.
              </p>
            </section>
          </div>
        ) : null}

        <footer className="settings-actions trust-dialog-actions">
          {/* Above the buttons and over the contents, so that no button moves under the pointer. */}
          <div className="trust-dialog-notices">
            {trustQuery.error && view !== null ? (
              <p className="error banner" role="alert" data-testid="trust-error">
                {trustQuery.error.message}
              </p>
            ) : null}
            {confirmTrust.error ? (
              <p className="error banner" role="alert" data-testid="trust-confirm-error">
                {confirmTrust.error.message}
              </p>
            ) : null}
            {changed ? (
              <div className="banner" role="alert" data-testid="trust-changed">
                This pack was changed while the dialog was open. What you see is the pack before that change.{" "}
                <button type="button" data-testid="trust-show-new" onClick={showNew}>
                  Show the pack as it is now
                </button>
              </div>
            ) : null}
          </div>
          <button type="button" data-testid="trust-cancel-btn" onClick={onClose}>
            {view?.trusted ? "Close" : "Cancel"}
          </button>
          {view && !view.trusted ? (
            <button
              type="button"
              className="primary"
              data-testid="trust-confirm-btn"
              disabled={changed || !canConfirmTrust(view) || confirmTrust.isPending}
              onClick={handleConfirm}
            >
              {confirmTrust.isPending ? "Confirming…" : "Confirm pack"}
            </button>
          ) : null}
        </footer>
      </div>
    </dialog>
  );
}
