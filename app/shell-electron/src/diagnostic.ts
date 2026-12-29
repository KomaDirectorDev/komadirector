/**
 * The shell's diagnostic logging mode (docs/logging.md): raw text from outside the shell's
 * own code (renderer free text and console messages, the core's error output) is logged only while
 * it is on. `KOMADIRECTOR_LOG_DIAGNOSTIC` wins; else the `logging.diagnostic` app setting, which the
 * core stores. Plain Node, no Electron, so it is unit tested directly.
 *
 * The setting is read again by `refresh()`: on a timer (changes made elsewhere) and at once when the
 * UI asks (`log.mode`, after it changed the setting), so the UI can keep its warning up until the
 * shell has confirmed the mode off. Reads may overlap; a read that started earlier never overwrites
 * the result of one that started later. A read that fails keeps the current mode.
 */
import { readFile } from "node:fs/promises";

/** Values of `KOMADIRECTOR_LOG_DIAGNOSTIC` that turn the mode on (anything else set turns it off). */
const TRUE = new Set(["1", "true", "yes", "on"]);

/** A read of the stored setting: `found` false when the settings file could not be read. */
export interface SettingRead {
  found: boolean;
  value?: unknown;
}

/** Reads one value of the core's settings file (`settings.json`, `values`); never throws. */
export async function readStoredSetting(key: string, file: string): Promise<SettingRead> {
  try {
    const data = JSON.parse(await readFile(file, "utf8")) as { version?: unknown; values?: Record<string, unknown> };
    if (data?.version === 1 && data.values && typeof data.values === "object") return { found: true, value: data.values[key] };
  } catch {
    // A missing or unreadable file: keep the mode in effect.
  }
  return { found: false };
}

/** Startup inputs and callbacks for diagnostic logging. */
export interface DiagnosticModeOptions {
  /** `KOMADIRECTOR_LOG_DIAGNOSTIC`, when set: it decides, and the setting is never read. */
  env: string | undefined;
  /** The stored setting at startup (read synchronously before anything is logged). */
  initial: unknown;
  /** Reads the stored setting again. */
  read: () => Promise<SettingRead>;
  /** Called with the new mode when a read changes it. */
  onChange?: (on: boolean) => void;
}

/** The mode in effect for the shell's writers (module comment). */
export class DiagnosticMode {
  private current: boolean;
  private readonly fixed: boolean;
  private readonly read: () => Promise<SettingRead>;
  private readonly onChange: ((on: boolean) => void) | undefined;
  private started = 0;
  private applied = 0;

  constructor(options: DiagnosticModeOptions) {
    const env = options.env?.trim().toLowerCase();
    this.fixed = !!env;
    this.current = env ? TRUE.has(env) : options.initial === true;
    this.read = options.read;
    this.onChange = options.onChange;
  }

  /** Whether raw text is logged now. */
  get on(): boolean {
    return this.current;
  }

  /**
   * Reads the stored setting again and applies it; resolves with the mode in effect afterwards.
   * With the environment variable set, resolves with its value at once.
   */
  async refresh(): Promise<boolean> {
    if (this.fixed) return this.current;
    const seq = ++this.started;
    const result = await this.read();
    // Only the newest read that finished decides: an older one finishing late is stale.
    if (result.found && seq > this.applied) {
      this.applied = seq;
      const on = result.value === true;
      if (on !== this.current) {
        this.current = on;
        this.onChange?.(on);
      }
    }
    return this.current;
  }
}
