import { type CoreClient, call } from "@komadirector/core-client";
import { copyFile, mkdir } from "node:fs/promises";
import path from "node:path";

/** Seed three accepted keys through the public key-tree API using synthetic cut images. */
export async function seedFlipbook(client: CoreClient): Promise<{ after: string; before: string; keys: string[] }> {
  const { project, folder } = await call(client.api.GET("/project"));
  const [left, right, ...sources] = project.cuts;
  if (!left || !right || sources.length < 3) throw new Error("flipbook fixture requires five cuts");
  await mkdir(path.join(folder, "gaps", "flipbook"), { recursive: true });
  const keys = [];
  const before = right.id;
  let after = left.id;
  for (const [i, cut] of sources.slice(0, 3).entries()) {
    const candidate = `gaps/flipbook/${left.id}-${right.id}-key-${i}${path.extname(cut.src)}`;
    const existing = project.keys.find(({ source }) => source === candidate);
    if (existing) {
      keys.push(existing.id);
      after = existing.id;
      continue;
    }
    await copyFile(path.join(folder, cut.src), path.join(folder, candidate));
    const params = { path: { after, before } };
    // Root gaps are created on demand; descendant gaps already exist after the previous split.
    await call(client.api.PUT("/gaps/{after}/{before}/chosen", { params, body: { chosen: [candidate] } }));
    const accepted = await call(client.api.POST("/gaps/{after}/{before}/keys", {
      params, body: { path: candidate, timeFrames: 3 },
    }));
    const key = accepted.project.keys.find(({ source }) => source === candidate);
    if (!key) throw new Error(`missing accepted key for ${candidate}`);
    keys.push(key.id);
    after = key.id;
  }
  return { after: left.id, before, keys };
}
