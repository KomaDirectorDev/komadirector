// The OS encryption behind the Electron shell's secret store (secrets.ts).
// `safeStorage` is read on every call, not captured: tests replace its methods from outside.
import { safeStorage } from "electron";
import type { Encryptor } from "./secrets.ts";

const USE_ENV = "Set it as an environment variable instead.";

/** Encrypts saved secrets with Electron's OS-backed storage and reports unavailable backends. */
export const safeStorageEncryptor: Encryptor = {
  unavailableReason() {
    if (!safeStorage.isEncryptionAvailable()) {
      return `This computer offers no encrypted storage for secrets, so KomaDirector does not save them. ${USE_ENV}`;
    }
    // Without a secret service Linux falls back to a fixed key: that is plain text in all but name.
    if (process.platform === "linux" && safeStorage.getSelectedStorageBackend() === "basic_text") {
      return `No secret service (keyring) is running, so KomaDirector does not save secrets. ${USE_ENV}`;
    }
    return null;
  },
  encrypt: (plain) => safeStorage.encryptString(plain),
  decrypt: (data) => safeStorage.decryptString(data),
};
