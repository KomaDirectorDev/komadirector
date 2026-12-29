/**
 * The Electron shell's secret store: each secret encrypted with the OS (`safeStorage`: DPAPI on
 * Windows, the Keychain on macOS, the secret service on Linux) in one file in the user data folder,
 * never in a project, `settings.json` or a log. When encryption is not available the store refuses
 * to save (`NotSupported`) instead of writing plain text; the user sets environment variables instead.
 *
 * Plain Node: the encryption comes in as an {@link Encryptor}, so tests run without Electron.
 */
import { SecretName, ShellError } from "@komadirector/shell-contract";
import { mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";

export const SECRETS_FILE = "secrets.json";
const VERSION = 1;

/** A refused read or change is tried this often, `RETRY_MS` apart: another program may have the file open for a moment. */
const TRIES = 21;
const RETRY_MS = 50;

const UNREADABLE = "The stored secrets cannot be read right now. Another program may be using their file; try again later.";
const UNCHANGED = "Nothing was changed: the stored secrets cannot be read right now. Another program may be using their file; try again later.";

/** `secrets.json` is there, but the system refuses to open it. Holds no path and no system message. */
class UnreadableError extends Error {}

/** What the store asks of the system; tests pass a file that is refused and a pause that does not wait. */
export interface SecretsIo {
  /** The file's text; throws like `readFileSync`. */
  readText(file: string): string;
  /** Resolves after `ms` milliseconds. */
  pause(ms: number): Promise<void>;
}

const SYSTEM_IO: SecretsIo = {
  readText: (file) => readFileSync(file, "utf8"),
  pause: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
};

export interface Encryptor {
  /** Why secrets cannot be stored on this computer, or null when they can. */
  unavailableReason(): string | null;
  encrypt(plain: string): Buffer;
  /** Throws when the data was not encrypted by this user on this computer. */
  decrypt(data: Buffer): string;
}

type SecretsFile = { version: number; secrets: Partial<Record<SecretName, string>> };

/**
 * The secrets in one encrypted file. A file that cannot be read right now is not an empty one: it is
 * never written over or deleted, a change is refused, and reading fails unless this store has read or written
 * the file before (only the shell writes it, so what it held then still counts).
 */
export class SecretStore {
  private readonly file: string;
  private readonly encryptor: Encryptor;
  private readonly io: SecretsIo;
  /** What the file held when it was last read or written here, still encrypted. */
  private known: SecretsFile | null = null;
  /** Settles when the last change asked for is done, whether it worked or not. */
  private changes: Promise<void> = Promise.resolve();

  constructor(file: string, encryptor: Encryptor, io: SecretsIo = SYSTEM_IO) {
    this.file = file;
    this.encryptor = encryptor;
    this.io = io;
  }

  get available(): boolean {
    return this.encryptor.unavailableReason() === null;
  }

  /**
   * The stored secrets that decrypt. One that does not (copied from another computer or user, or the
   * OS key is gone) counts as not set; setting it again replaces it. Rejects with a `ShellError` while the
   * file cannot be read and was not read before.
   */
  async values(): Promise<Partial<Record<SecretName, string>>> {
    const out: Partial<Record<SecretName, string>> = {};
    if (!this.available) return out;
    let contents: SecretsFile;
    try {
      contents = await this.retried(() => this.read());
    } catch (e) {
      if (!(e instanceof UnreadableError)) throw e;
      if (this.known === null) throw new ShellError("Failed", UNREADABLE);
      contents = this.known;
    }
    for (const [name, data] of Object.entries(contents.secrets)) {
      if (!SecretName.safeParse(name).success || typeof data !== "string") continue;
      try {
        out[name as SecretName] = this.encryptor.decrypt(Buffer.from(data, "base64"));
      } catch {
        // not readable here: reported as not set
      }
    }
    return out;
  }

  /** The names of the secrets in {@link values}; rejects like it. */
  async stored(): Promise<SecretName[]> {
    return Object.keys(await this.values()) as SecretName[];
  }

  /** Stores one secret; rejects with a `ShellError`, and stores nothing, while the others cannot be read. */
  async set(name: SecretName, value: string): Promise<void> {
    const reason = this.encryptor.unavailableReason();
    if (reason !== null) throw new ShellError("NotSupported", reason);
    await this.change((contents) => {
      contents.secrets[name] = this.encryptor.encrypt(value.trim()).toString("base64");
      this.write(contents);
    });
  }

  /** Removes one secret; rejects with a `ShellError`, and removes nothing, while the file cannot be read. */
  async clear(name: SecretName): Promise<void> {
    await this.change((contents) => {
      if (!(name in contents.secrets)) return;
      delete contents.secrets[name];
      if (Object.keys(contents.secrets).length === 0) rmSync(this.file, { force: true });
      else this.write(contents);
    });
  }

  /** Changes are made one after the other in the order they were asked for, also while one waits for the file. */
  private change(apply: (contents: SecretsFile) => void): Promise<void> {
    const run = this.changes.then(() => this.changeNow(apply));
    this.changes = run.catch(() => undefined);
    return run;
  }

  private async changeNow(apply: (contents: SecretsFile) => void): Promise<void> {
    try {
      await this.retried(() => {
        const contents = this.read();
        apply(contents);
        this.known = contents;
      });
    } catch (e) {
      throw e instanceof UnreadableError ? new ShellError("Failed", UNCHANGED) : e;
    }
  }

  private async retried<T>(action: () => T): Promise<T> {
    for (let left = TRIES - 1; ; left -= 1) {
      try {
        return action();
      } catch (e) {
        if (!(e instanceof UnreadableError) || left === 0) throw e;
      }
      await this.io.pause(RETRY_MS);
    }
  }

  /** The file's contents, none when it is missing or damaged. Throws `UnreadableError` when it is refused. */
  private read(): SecretsFile {
    const contents = this.parse();
    this.known = { version: contents.version, secrets: { ...contents.secrets } };
    return contents;
  }

  private parse(): SecretsFile {
    let text: string;
    try {
      text = this.io.readText(this.file);
    } catch (e) {
      const code = (e as NodeJS.ErrnoException).code;
      if (code !== "ENOENT" && code !== "ENOTDIR") throw new UnreadableError();
      return { version: VERSION, secrets: {} };
    }
    try {
      const parsed = JSON.parse(text) as Partial<SecretsFile>;
      const secrets = parsed && typeof parsed.secrets === "object" && parsed.secrets !== null ? parsed.secrets : {};
      return { version: VERSION, secrets: { ...secrets } };
    } catch {
      return { version: VERSION, secrets: {} }; // a damaged file is replaced by the next set
    }
  }

  /** Written to a temporary file first and moved over the old one, readable by this user only. */
  private write(contents: SecretsFile): void {
    mkdirSync(path.dirname(this.file), { recursive: true });
    const temp = `${this.file}.${process.pid}.tmp`;
    writeFileSync(temp, `${JSON.stringify(contents, null, 2)}\n`, { encoding: "utf8", mode: 0o600 });
    try {
      renameSync(temp, this.file);
    } catch (e) {
      rmSync(temp, { force: true });
      throw e;
    }
  }
}
