// Which update feed a packaged app may use, decided from its embedded app-update.yml.
//
// Release builds embed the public GitHub feed (`KomaDirectorDev/komadirector-releases`) and update only
// outside test mode. The local update test (scripts/update-local-test.mts, docs/release.md) builds
// throwaway installers whose app-update.yml names a generic feed on the loopback interface; those
// builds update only in test mode (KOMADIRECTOR_TEST=1). Neither kind of build ever uses the other's
// feed, and no environment variable can redirect a feed.

/** True for an http(s) URL on 127.0.0.1, [::1] or localhost: the only hosts a test feed may use. */
export function isLoopbackFeedUrl(url: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  return ["http:", "https:"].includes(parsed.protocol) && ["127.0.0.1", "[::1]", "localhost"].includes(parsed.hostname);
}

/** The top-level `key: value` pairs of electron-builder's app-update.yml (flat, generated). */
function topLevel(yaml: string): Map<string, string> {
  const values = new Map<string, string>();
  for (const line of yaml.split(/\r?\n/)) {
    const match = /^([A-Za-z][\w-]*):\s*(.*?)\s*$/.exec(line);
    if (match?.[1] && match[2] !== undefined) values.set(match[1], match[2].replace(/^(['"])(.*)\1$/, "$2"));
  }
  return values;
}

/** True when app-update.yml names a generic feed on the loopback interface (a local test build). */
export function isLocalTestFeed(appUpdateYml: string): boolean {
  const values = topLevel(appUpdateYml);
  return values.get("provider") === "generic" && isLoopbackFeedUrl(values.get("url") ?? "");
}
