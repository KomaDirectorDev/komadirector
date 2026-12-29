/**
 * The assistant's thread (modelled on Zed's agent panel): compact user messages, agent replies as
 * Markdown, tool calls as collapsed one-line rows (click for arguments and result), the agent's plan
 * collapsed when it writes one, and only approvals that wait for the user standing out as cards. It
 * follows new entries while the user is at the bottom and stops when they scroll up.
 */
import { CoreError } from "@komadirector/core-client";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useAssistantActions, useProjectActions, useShownOpening } from "../core/queries.ts";
import { ModelLicence } from "../plugins/ModelLicence.tsx";
import { noteCutCount } from "../workspaces/arrange/imports.ts";
import { type Block, type Inline, parseMarkdown } from "./markdown.ts";
import { type AssistantEntry, approvalLabel, isAtBottom, planItems, statusMark, toolTitle } from "./model.ts";
import {
  type WorkflowApproval,
  customNodeBadgeLabel,
  workflowAgentText,
  workflowApprovalHeading,
  workflowRawDiffJson,
  workflowValidationStatus,
} from "./workflow-approval.ts";

export function ThreadView({ entries, empty }: { entries: readonly AssistantEntry[]; empty: ReactNode }) {
  const listRef = useRef<HTMLOListElement>(null);
  // Whether new entries scroll into view: true until the user scrolls up, again once they are back down.
  const stick = useRef(true);
  const [atBottom, setAtBottom] = useState(true);
  const last = entries.at(-1);

  useEffect(() => {
    const list = listRef.current;
    if (list && stick.current) list.scrollTop = list.scrollHeight;
  }, [entries.length, last?.text, last?.status]);

  const onScroll = () => {
    const list = listRef.current;
    if (!list) return;
    stick.current = isAtBottom(list);
    setAtBottom(stick.current);
  };
  const jump = () => {
    const list = listRef.current;
    if (!list) return;
    stick.current = true;
    list.scrollTop = list.scrollHeight;
    setAtBottom(true);
  };

  return (
    <div className="assistant-thread">
      <ol className="assistant-log" ref={listRef} data-testid="assistant-log" onScroll={onScroll}>
        {entries.length === 0 ? <li className="muted">{empty}</li> : null}
        {entries.map((e) => (
          <Entry key={e.id} entry={e} />
        ))}
      </ol>
      {atBottom ? null : (
        <button type="button" className="assistant-jump" data-testid="assistant-jump" onClick={jump}>
          ↓ Latest
        </button>
      )}
    </div>
  );
}

function Entry({ entry }: { entry: AssistantEntry }) {
  const base = { "data-testid": "assistant-entry", "data-kind": entry.kind, "data-status": entry.status } as const;
  switch (entry.kind) {
    case "user":
      return (
        <li className="msg user" {...base}>
          {entry.mentions.length > 0 ? (
            <span className="chips" data-testid="assistant-entry-mentions">
              {entry.mentions.map((label, i) => (
                <span key={i} className="chip">{label}</span>
              ))}
            </span>
          ) : null}
          {entry.text}
          {entry.attachments.length > 0 ? (
            <span className="attached" data-testid="assistant-entry-attachments">
              {entry.attachments.map((name) => `📎 ${name}`).join("  ")}
            </span>
          ) : null}
          {entry.attachmentPaths.length > 0 ? <AddAsCuts paths={entry.attachmentPaths} /> : null}
        </li>
      );
    case "agent":
      return (
        <li className="msg agent" {...base}>
          <Markdown text={entry.text} />
        </li>
      );
    case "thought":
      return (
        <li className="row thought" {...base}>
          <details>
            <summary>Thinking</summary>
            <div className="row-body">{entry.text}</div>
          </details>
        </li>
      );
    case "tool":
      return (
        <li className={`row tool ${entry.status}`} {...base}>
          <details>
            <summary title={entry.title}>
              <span className="mark" aria-label={entry.status.replace("_", " ")}>{statusMark(entry)}</span>
              <span className="row-title">{toolTitle(entry.title)}</span>
            </summary>
            {entry.detail ? <pre className="row-body">{entry.detail}</pre> : <div className="row-body muted">No arguments or result</div>}
          </details>
        </li>
      );
    case "approval":
      return entry.status === "pending" ? <ApprovalCard entry={entry} base={base} /> : (
        <li className={`row approval ${entry.status}`} {...base}>
          <details>
            <summary>
              <span className="mark">{statusMark(entry)}</span>
              <span className="row-title">{toolTitle(entry.title)}</span>
              <span className="muted row-note">{approvalLabel(entry.status)}</span>
            </summary>
            <ApprovalWrites writes={entry.writes} />
            {entry.workflowApproval ? (
              <div className="row-body">
                <WorkflowApprovalDetails approval={entry.workflowApproval} />
              </div>
            ) : entry.detail ? (
              <pre className="row-body">{entry.detail}</pre>
            ) : null}
          </details>
        </li>
      );
    case "plan": {
      const items = planItems(entry.text);
      const done = items.filter((i) => i.status === "completed").length;
      return (
        <li className="row plan" {...base}>
          <details>
            <summary>
              <span className="row-title">Plan</span>
              <span className="muted row-note">
                written by the agent · {done}/{items.length} done
              </span>
            </summary>
            <ul className="plan-items row-body">
              {items.map((item, i) => (
                <li key={i} data-status={item.status}>
                  <span className="mark">{item.status === "completed" ? "✓" : item.status === "in_progress" ? "⟳" : "○"}</span> {item.content}
                </li>
              ))}
            </ul>
          </details>
        </li>
      );
    }
    default:
      return (
        <li className="row notice" {...base}>
          {entry.title ? <strong>{entry.title}: </strong> : null}
          {entry.text}
        </li>
      );
  }
}

/**
 * "Add these as cuts": imports the images attached to a message, after the last cut. The user's own
 * action through the core API, like an import from Arrange, so nothing asks for approval and the agent
 * plays no part in it.
 */
function AddAsCuts({ paths }: { paths: readonly string[] }) {
  const importCuts = useProjectActions().importCuts;
  const opening = useShownOpening(); // the import goes to the opening the user clicked in
  const [added, setAdded] = useState<number | null>(null);
  const add = () =>
    importCuts.mutate(
      { files: [...paths], opening },
      {
        onSuccess: (result) => {
          setAdded(result.cuts.length);
          noteCutCount(result.project);
        },
      },
    );
  return (
    <span className="attached-actions">
      <button type="button" data-testid="assistant-add-cuts" disabled={importCuts.isPending || added !== null}
        title="Import the images attached to this message as cuts, after the last cut" onClick={add}>
        {added === null ? "Add these as cuts" : `Added ${added} ${added === 1 ? "cut" : "cuts"}`}
      </button>
      {importCuts.error ? <span className="error" data-testid="assistant-add-cuts-error">{importCuts.error.message}</span> : null}
    </span>
  );
}

/**
 * Why an answer to an approval card did not take, in the user's words. While Save as copies the project
 * the core answers busy and keeps the card waiting: nothing was spent, so the user answers again
 * once the copy has finished.
 */
function approvalRefusal(error: unknown): string | null {
  if (!error) return null;
  if (error instanceof CoreError && error.type === "ProjectSavingError") {
    return "The project is being saved to a new folder. Answer again when Save as has finished.";
  }
  return error instanceof Error ? error.message : String(error);
}

/** What the change writes, in the core's words: outside the agent's arguments, which can be long. */
function ApprovalWrites({ writes }: { writes: string }) {
  return writes ? <p data-testid="approval-writes"><strong>It can change:</strong> {writes}</p> : null;
}

/**
 * A change that waits for the user: the exact call in full (approvals are bound to what the user saw),
 * and Allow once / Always allow / Deny. "Always allow" is offered for the app's own tools only: the core
 * refuses it for the agent's own requests, whose next call it cannot judge from a title. An answer the
 * core refused (such as during Save as) is shown on the card, which stays to answer again.
 */
function ApprovalCard({ entry, base }: { entry: AssistantEntry; base: Record<string, string> }) {
  const decide = useAssistantActions().decide;
  // Changes name the opening rendered when the user acts.
  const opening = useShownOpening();
  const refusal = approvalRefusal(decide.error);
  const app = entry.source === "app";
  const workflow = entry.workflowApproval;
  return (
    <li className="approval-card" {...base}>
      <div>
        <strong>{app ? "Change the project" : "The agent asks to run"}:</strong> {toolTitle(entry.title)}
      </div>
      <ApprovalWrites writes={entry.writes} />
      {workflow ? (
        <WorkflowApprovalDetails approval={workflow} />
      ) : entry.detail ? (
        <pre>{entry.detail}</pre>
      ) : null}
      {entry.external ? (
        <p className="muted" data-testid="approval-external">
          {workflow
            ? "This workflow change requires approval each time."
            : "This job may reach outside this computer or use a key, so it is asked every time, in every mode."}
        </p>
      ) : null}
      <div className="approval-actions">
        <button type="button" className="primary" data-testid="approval-allow" disabled={decide.isPending}
          onClick={() => decide.mutate({ opening, id: entry.id, threadInstance: entry.threadInstance, allow: true })}>
          Allow once
        </button>
        {app && !entry.external ? (
          <button type="button" data-testid="approval-always" disabled={decide.isPending}
            title={`Allow ${toolTitle(entry.title)} without asking for the rest of this thread`}
            onClick={() => decide.mutate({ opening, id: entry.id, threadInstance: entry.threadInstance, allow: true, always: true })}>
            Always allow
          </button>
        ) : null}
        <button type="button" data-testid="approval-deny" disabled={decide.isPending}
          onClick={() => decide.mutate({ opening, id: entry.id, threadInstance: entry.threadInstance, allow: false })}>
          Deny
        </button>
      </div>
      {refusal ? <p className="error" role="alert" data-testid="approval-refused">{refusal}</p> : null}
    </li>
  );
}

/** What the agent says about its workflow change: the core did not check it, so it is labelled as the agent's. */
function WorkflowAgentText({ approval }: { approval: WorkflowApproval }) {
  const said = workflowAgentText(approval);
  if (said.length === 0) return null;
  return (
    <div className="workflow-approval-agent" data-testid="workflow-approval-agent">
      <p className="muted">Written by the agent, not checked:</p>
      <pre>{said.map(([label, text]) => `${label}: ${text}`).join("\n")}</pre>
    </div>
  );
}

function WorkflowApprovalDetails({ approval }: { approval: WorkflowApproval }) {
  if (approval.action === "revert") {
    return <p data-testid="workflow-approval">{approval.diff.summary}</p>;
  }
  const validation = workflowValidationStatus(approval);
  return (
    <div className="workflow-approval" data-testid="workflow-approval">
      <div className="workflow-approval-head">
        <span className="workflow-approval-target" data-testid="workflow-approval-target">
          {workflowApprovalHeading(approval)}
        </span>
        <span
          className={`settings-badge ${validation.kind === "ok" ? "ok" : "env"}`}
          data-testid="workflow-approval-validation"
          data-kind={validation.kind}
        >
          {validation.label}
        </span>
      </div>
      <div className="workflow-approval-diff" data-testid="workflow-approval-diff">
        <p className="workflow-approval-summary">{approval.diff.summary}</p>
        {approval.diff.lines.length > 0 ? (
          <ul className="workflow-diff-lines">
            {approval.diff.lines.map((line, idx) => (
              <li key={idx}>{line}</li>
            ))}
          </ul>
        ) : null}
      </div>
      {approval.customNodes.length > 0 ? (
        <div className="workflow-warning-box" data-testid="workflow-approval-custom-nodes">
          <div className="workflow-warning-title">Custom nodes used</div>
          <div className="workflow-node-badges">
            {approval.customNodes.map((node) => (
              <span
                key={`${node.classType}:${node.package ?? ""}`}
                className="settings-badge env"
                data-testid="custom-node-badge"
                title={node.reason || node.pythonModule || undefined}
              >
                ⚠ {customNodeBadgeLabel(node)}
              </span>
            ))}
          </div>
        </div>
      ) : null}
      {approval.blockedNodes.length > 0 ? (
        <div className="workflow-error-box" data-testid="workflow-approval-blocked-nodes">
          <div className="workflow-warning-title">Blocked nodes</div>
          <div className="workflow-node-badges">
            {approval.blockedNodes.map((node) => (
              <span
                key={node.classType}
                className="settings-badge error"
                data-testid="blocked-node-badge"
                title={node.reason || undefined}
              >
                ✕ {node.classType}
                {node.reason ? ` — ${node.reason}` : ""}
              </span>
            ))}
          </div>
        </div>
      ) : null}
      <div className="workflow-approval-licence" data-testid="workflow-approval-licence">
        <ModelLicence licence={approval.modelLicence} className="muted" />
        {approval.addsUnknownLicenceModel ? (
          <p className="workflow-licence-warn" data-testid="workflow-licence-unknown-warn">
            Adds or changes a model with an unknown licence — verify terms before commercial export.
          </p>
        ) : null}
      </div>
      <WorkflowAgentText approval={approval} />
      <details className="workflow-raw-diff" data-testid="workflow-approval-raw-diff">
        <summary>Show raw JSON diff</summary>
        <pre>{workflowRawDiffJson(approval)}</pre>
      </details>
    </div>
  );
}

function Markdown({ text }: { text: string }) {
  return <>{parseMarkdown(text).map((block, i) => <MarkdownBlock key={i} block={block} />)}</>;
}

function MarkdownBlock({ block }: { block: Block }) {
  switch (block.kind) {
    case "p":
      return <p><Inlines inlines={block.inlines} /></p>;
    case "heading":
      return <p className={`md-h md-h${Math.min(block.level, 3)}`}><Inlines inlines={block.inlines} /></p>;
    case "code":
      return <pre className="md-code" data-lang={block.lang || undefined}><code>{block.text}</code></pre>;
    case "list": {
      const items = block.items.map((item, i) => <li key={i}><Inlines inlines={item} /></li>);
      return block.ordered ? <ol>{items}</ol> : <ul>{items}</ul>;
    }
  }
}

function Inlines({ inlines }: { inlines: readonly Inline[] }) {
  return (
    <>
      {inlines.map((t, i) => {
        switch (t.kind) {
          case "code":
            return <code key={i}>{t.text}</code>;
          case "strong":
            return <strong key={i}>{t.text}</strong>;
          case "em":
            return <em key={i}>{t.text}</em>;
          case "link":
            return <span key={i} className="md-link" title={t.href}>{t.text}</span>;
          default:
            return <span key={i}>{t.text}</span>;
        }
      })}
    </>
  );
}
