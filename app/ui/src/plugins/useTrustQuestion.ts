import { CoreError } from "@komadirector/core-client";
import { useState } from "react";
import { usePlugins } from "../core/queries.ts";
import { useUi } from "../state/ui.ts";

const messageOf = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/**
 * Asks the user to confirm a workflow pack of the project after the core refused to run it. Every control
 * that starts a run uses this one, so that a refusal always leads to the same dialog.
 */
export function useTrustQuestion() {
  const openTrustDialog = useUi((s) => s.openTrustDialog);
  const plugins = usePlugins().data?.plugins;
  const [asked, setAsked] = useState<{ pluginId: string; message: string } | null>(null);
  return {
    /** Opens the dialog for `pluginId` when `err` is the refusal of an unconfirmed pack; else nothing happens. */
    ask: (err: unknown, pluginId: string): void => {
      if (!(err instanceof CoreError) || err.type !== "ProjectPluginUntrustedError") return;
      setAsked({ pluginId, message: err.message });
      openTrustDialog(pluginId);
    },
    /** Whether `err` (or its message) is that refusal and the user has confirmed the pack since: it is no longer true. */
    answered: (err: unknown): boolean =>
      asked !== null && messageOf(err) === asked.message && plugins?.find((p) => p.id === asked.pluginId)?.projectTrusted === true,
  };
}
