import { ShellError, type UpdateStatus } from "@komadirector/shell-contract";

/** Release discovery and download, independent of the shell contract and the restart guard. */
export interface UpdateProvider {
  check(): Promise<string | null>;
  download(): Promise<void>;
}

export class Updates {
  private current: UpdateStatus;
  private readonly provider: UpdateProvider | null;
  private readonly onStatus: (status: UpdateStatus) => void;
  private readonly install: (opening?: string) => Promise<void>;

  /** `install(opening)` stops the app for the update, naming the opening the user confirmed it in. */
  constructor(
    provider: UpdateProvider | null,
    onStatus: (status: UpdateStatus) => void,
    install: (opening?: string) => Promise<void>,
  ) {
    this.provider = provider;
    this.onStatus = onStatus;
    this.install = install;
    this.current = { state: provider ? "idle" : "unsupported", version: null, message: null };
  }

  get status(): UpdateStatus {
    return this.current;
  }

  async check(): Promise<UpdateStatus> {
    const provider = this.provider;
    if (!provider || !["idle", "none", "available", "failed"].includes(this.current.state)) return this.current;
    this.set("checking");
    try {
      const version = await provider.check();
      this.set(version ? "available" : "none", version);
    } catch {
      this.set("failed", null, "Could not check for updates. Try again later.");
    }
    return this.current;
  }

  async download(): Promise<UpdateStatus> {
    const provider = this.provider;
    const { state, version } = this.current;
    if (state === "downloading" || state === "downloaded") return this.current;
    if (!provider || state !== "available") throw new ShellError("NotSupported", "No update is available to download.");
    this.set("downloading", version);
    try {
      await provider.download();
      this.set("downloaded", version);
    } catch {
      this.set("available", version, "Could not download the update. Try again later.");
    }
    return this.current;
  }

  /**
   * Installs the downloaded update. `opening`: the project opening on screen when the user confirmed; the
   * install refuses if another one is open by then.
   */
  async apply(hasUnsavedChanges = false, opening?: string): Promise<null> {
    const { state, version } = this.current;
    if (state !== "downloaded") throw new ShellError("NotSupported", "No downloaded update is ready to install.");
    if (hasUnsavedChanges) throw new ShellError("Failed", "Save or discard project changes before restarting.");
    this.set("installing", version);
    try {
      await this.install(opening);
    } catch (error) {
      this.set("downloaded", version, error instanceof Error ? error.message : "Could not install the update.");
      throw error;
    }
    return null;
  }

  private set(state: UpdateStatus["state"], version: string | null = null, message: string | null = null): void {
    this.current = { state, version, message };
    this.onStatus(this.current);
  }
}
