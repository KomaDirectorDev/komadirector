/**
 * Subscribes to browser `online`/`offline` events for the active core and re-checks unavailable
 * plugins once through the same `/plugins/{id}/health` endpoint that Check health uses.
 */
import { call } from "@komadirector/core-client";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { useCoreClient } from "../core/CoreContext.tsx";
import { coreKey } from "../core/coreLaunch.ts";
import { keys } from "../core/queries.ts";
import type { PluginsView } from "./model.ts";
import { createOnlineHealthController } from "./onlineHealth.ts";

/**
 * Mounts the `online`/`offline` listener for the current core connection. Unmounting (core restart
 * or app close) cancels any pending debounce timer and aborts in-flight health requests.
 */
export function useOnlinePluginHealth(): void {
  const client = useCoreClient();
  const queryClient = useQueryClient();

  useEffect(() => {
    const core = coreKey(client);
    const pluginsHash = JSON.stringify(keys.plugins(core));
    const controller = createOnlineHealthController({
      getPlugins: () => queryClient.getQueryData<PluginsView>(keys.plugins(core)),
      isPluginsFetching: () => queryClient.getQueryState(keys.plugins(core))?.fetchStatus === "fetching",
      checkHealth: (id, signal) =>
        call(client.api.GET("/plugins/{plugin_id}/health", { params: { path: { plugin_id: id } }, signal })),
      onSettled: () => {
        void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
      },
      onStart: (ids) => {
        console.info(`plugins: checking health of ${ids.length} unavailable plugin(s) after online`);
      },
      onError: (_id, error) => {
        const kind = error instanceof Error ? error.name : "Error";
        console.warn(`plugins: online health check failed (${kind})`);
      },
    });

    const onOnline = () => controller.onOnline();
    const onOffline = () => controller.onOffline();
    const unsubscribeCache = queryClient.getQueryCache().subscribe((event) => {
      if (event.type === "updated" && event.action.type === "success" && event.query.queryHash === pluginsHash) {
        controller.onPluginsLoaded();
      }
    });
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    return () => {
      unsubscribeCache();
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
      controller.dispose();
    };
  }, [client, queryClient]);
}
