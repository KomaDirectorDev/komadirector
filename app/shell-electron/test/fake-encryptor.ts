// A stand-in for the OS encryption, for tests of the secret store that run without Electron.
import type { Encryptor } from "../src/secrets.ts";

/** A reversible stand-in for safeStorage: tests can see that the file holds no plain text. */
export function fakeEncryptor(available = true): Encryptor & { available: boolean } {
  return {
    available,
    unavailableReason() {
      return this.available ? null : "no encryption here";
    },
    encrypt: (plain) => Buffer.from(`enc:${[...plain].reverse().join("")}`),
    decrypt(data) {
      const text = data.toString();
      if (!text.startsWith("enc:")) throw new Error("not ours");
      return [...text.slice(4)].reverse().join("");
    },
  };
}
