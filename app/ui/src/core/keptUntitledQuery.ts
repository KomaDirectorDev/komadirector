/** How the list of kept untitled projects is read, apart from React for its tests. */
import { queryOptions } from "@tanstack/react-query";

/**
 * One read per opening. "No project open" is the same opening (`none`) every time, so nothing is kept for
 * a later visit: a project may have been left or discarded since. Until an answer comes, a component that
 * stays through the switch keeps the list it had last.
 */
export function keptUntitledQuery<T>(key: readonly unknown[], opening: string | undefined, read: () => Promise<T[]>) {
  return queryOptions({
    queryKey: [...key, "of", opening],
    queryFn: read,
    enabled: opening !== undefined,
    placeholderData: (last: T[] | undefined) => last,
    staleTime: 0,
    gcTime: 0,
  });
}
