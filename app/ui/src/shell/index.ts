/**
 * The UI's single entry point to a desktop shell (app/AGENTS.md, "Shell boundary" rule 3).
 * Nothing outside this folder may touch `electron`, `@tauri-apps/*`, the injected bridge or Node globals;
 * ESLint enforces it (app/eslint.config.ts). The rest of the UI imports `getShell` and the contract types from here.
 *
 * Without a native bridge (a plain browser) the UI runs on the mock shell. Its core comes from
 * `globalThis.__komaDirectorMock` (set by UI tests before the page loads) or, in `vite dev`, from
 * `VITE_KOMADIRECTOR_CORE_URL` and `VITE_KOMADIRECTOR_CORE_TOKEN`. Tests reach the mock's driver
 * (dialogs, drops, menus) at `globalThis.__komaDirectorMockDriver`.
 */
import { BRIDGE_KEY, type Shell, type ShellBridge, createShell } from "@komadirector/shell-contract";
import { type MockDriver, type MockShellOptions, createMockShell } from "@komadirector/shell-mock";

export {
  type AppInfo,
  type CoreEndpoint,
  type CoreStatus,
  type EventName,
  type EventPayload,
  type MenuCommand,
  type RenderedProject,
  type SecretName,
  type SecretsStatus,
  type Shell,
  ShellError,
  type ShellKind,
  type Theme,
  type Unsubscribe,
  type UpdateStatus,
  MENU_DISABLED_AT_START,
  UPDATE_CHECK_ON_LAUNCH,
} from "@komadirector/shell-contract";

type MockGlobals = { __komaDirectorMock?: MockShellOptions; __komaDirectorMockDriver?: MockDriver };

function mockOptions(): MockShellOptions {
  const fromTest = (globalThis as MockGlobals).__komaDirectorMock;
  if (fromTest) return fromTest;
  const baseUrl = import.meta.env.VITE_KOMADIRECTOR_CORE_URL as string | undefined;
  const token = import.meta.env.VITE_KOMADIRECTOR_CORE_TOKEN as string | undefined;
  return baseUrl && token ? { core: { baseUrl, token } } : {};
}

let shell: Shell | undefined;

/** The running shell: the native bridge when there is one, otherwise the browser mock. */
export function getShell(): Shell {
  if (!shell) {
    const bridge = (globalThis as { [BRIDGE_KEY]?: ShellBridge })[BRIDGE_KEY];
    if (bridge) {
      shell = createShell(bridge);
    } else {
      const mock = createMockShell(mockOptions());
      (globalThis as MockGlobals).__komaDirectorMockDriver = mock.driver;
      shell = createShell(mock.bridge);
    }
  }
  return shell;
}
