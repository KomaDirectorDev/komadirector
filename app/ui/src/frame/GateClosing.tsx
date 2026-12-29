import { useEffect, useEffectEvent, useRef, useState } from "react";
import { KeptDrafts } from "../assistant/useAssistantDraft.ts";
import { getShell } from "../shell/index.ts";
import { gateHoldsClose } from "./gateHold.ts";
import { useLeaving } from "./leaving.ts";
import type { SaveNotice } from "./saveCheck.ts";

/** Stands for the project of the core screen, which has none; it never changes, so a stop counts until the screen is gone. */
const GATE = "core-gate";

/**
 * On the core screen: quitting stops once for the assistant messages kept in memory and names them, as in the
 * workbench, and asked again it goes. Restart core does not stop, because they stay in memory.
 */
export function GateClosing() {
  const [notice, setNotice] = useState<SaveNotice | null>(null);
  /** The notice set last, before it is drawn: asking again counts only while its reason is up (leaving.ts). */
  const shown = useRef<SaveNotice | null>(null);
  const show = (next: SaveNotice | null) => {
    shown.current = next;
    setNotice(next);
  };
  const { leave } = useLeaving({
    // Without a core nothing can be saved, and nothing kept here is saved in a project: no wait.
    settle: () => Promise.resolve({ kind: "done", unapplied: [] }),
    shownOpening: () => GATE,
    setNotice: show,
    shownNotice: () => shown.current,
    onStale: () => undefined,
  });
  const onClosing = useEffectEvent((request: number) => {
    // Without `project`: which one is open is not known here, and a core would refuse a quit that says none is.
    const answer = (proceed: boolean) =>
      void getShell()
        .invoke("window.closeAnswer", { request, proceed })
        .catch(() => console.warn("leave: the shell did not take the answer to the close"));
    void leave({ kind: "quit", to: "quit", byUser: true, go: () => answer(true), stay: () => answer(false) });
  });
  useEffect(() => getShell().listen("window.closing", ({ request }) => onClosing(request)), []);
  useEffect(() => {
    const block = (event: BeforeUnloadEvent) => {
      if (gateHoldsClose()) event.preventDefault();
    };
    window.addEventListener("beforeunload", block);
    return () => window.removeEventListener("beforeunload", block);
  }, []);
  return (
    <>
      <KeptDrafts />
      {notice ? (
        <div className="banner row save-notice" role="alert" data-testid="save-notice" data-kind={notice.kind}>
          <span className="error">{notice.text}</span>
          <button type="button" data-testid="dismiss-save-notice" onClick={() => show(null)}>
            Dismiss
          </button>
        </div>
      ) : null}
    </>
  );
}
