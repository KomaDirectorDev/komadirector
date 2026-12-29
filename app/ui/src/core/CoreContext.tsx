import type { CoreClient } from "@komadirector/core-client";
import { createContext, useContext } from "react";

export const CoreContext = createContext<CoreClient | null>(null);

/** The client for the running core. Only used below the gate that waits for a ready core. */
export function useCoreClient(): CoreClient {
  const client = useContext(CoreContext);
  if (!client) throw new Error("useCoreClient outside a ready core");
  return client;
}
