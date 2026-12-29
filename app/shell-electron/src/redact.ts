/**
 * Log redaction for the shell: the same rules as the core's `komadirector/logs.py`, tested with
 * the same cases (core/tests/fixtures/redaction-cases.json). Plain Node, no Electron.
 *
 * `redact()` removes
 * 1. every registered secret value (`registerSecret`), with its URL- and JSON-escaped forms: the
 *    secrets in the shell's encrypted store, secret environment variables, the core's API token;
 * 2. anything that looks like a credential whatever its value: credential headers (Authorization,
 *    Cookie, Set-Cookie, X-Api-Key; also in escaped quotes and `(name, value)` tuples) to the end
 *    of their value with folded continuation lines, `Bearer` / `Basic` credentials,
 *    `name=value` / `"name": "value"` pairs and `--name value` flags whose name looks like a secret
 *    (any length; quoted values whole), URL user info (an authority longer than 512 characters
 *    whole), `?key=` / `?sig=` query parameters, common API key shapes.
 *
 * Every pattern is linear: each name token is tried once and no repeat nests an ambiguous one.
 * `childText()` applies the core's child-line policy to child process output before it is logged.
 * When in doubt it redacts too much rather than too little.
 */

export const REDACTED = "[REDACTED]";
/** Registered values shorter than this are replaced only as a whole token (not inside other words). */
export const SHORT_SECRET_CHARS = 4;

const KEYWORDS =
  String.raw`(?:api[_-]?key|apikey|token|secret|passw(?:or)?d|pwd|credential|private[_-]?key` +
  String.raw`|access[_-]?key|client[_-]?secret|session[_-]?key|cookie)`;

/** An environment variable or field name whose value is treated as a secret. */
export const SECRET_NAME = new RegExp(KEYWORDS, "i");

// A quoted string to its closing quote (escapes honoured; unterminated runs to the end of the line).
const QUOTED = String.raw`"(?:[^"\\\r\n]|\\.)*"?|'(?:[^'\\\r\n]|\\.)*'?`;
// A string in escaped quotes (`\"…\"`, JSON inside JSON); the repeat's alternatives start differently.
const ESCAPED_QUOTED = String.raw`\\["'](?:[^\\\r\n]|\\(?!["']))*(?:\\["'])?`;
// A value after a secret name: quoted, in escaped quotes, or an unquoted run.
const VALUE = String.raw`(?:${QUOTED}|${ESCAPED_QUOTED}|(?!\[REDACTED\])[^\s"'&,;}\]]+)`;
// A name token that holds a secret keyword anywhere: it starts where no name character precedes it,
// so each token is tried once, and the lookahead and the run each scan it once (any length).
const NAME = String.raw`(?<![\w.-])(?=[\w.-]*?${KEYWORDS})[\w.-]+`;
// Between a name and its value: an optional (escaped) closing quote, then `:` or `=`.
const SEP = String.raw`(?:\\?["'])?[ \t]*[:=][ \t]*`;
const HEADER_NAMES = String.raw`((?:proxy-)?authorization|set-cookie|cookie|x-api-key|api-key)`;
// Between a header name and its value: as SEP, or `,` before a quote (`('authorization', '…')`).
const HEADER_SEP = String.raw`((?:\\?["'])?[ \t]*(?:[:=]|,(?=[ \t]*b?\\?["']))[ \t]*)`;

const PATTERNS: readonly (readonly [RegExp, string])[] = [
  // Credential headers: the whole value (quoted, or to the end of the line), whatever its scheme,
  // with folded continuation lines (a line break followed by a space or tab).
  [
    new RegExp(String.raw`(?<![\w-])${HEADER_NAMES}${HEADER_SEP}(?:${QUOTED}|[^\r\n]*)(?:\r?\n[ \t][^\r\n]*)*`, "gi"),
    `$1$2${REDACTED}`,
  ],
  // A bearer or basic credential anywhere.
  [/\b(bearer|basic)([ \t]+)[A-Za-z0-9._~+/=-]{6,}/gi, `$1$2${REDACTED}`],
  // Everything between scheme:// and @ in a URL (user names too).
  [/\b([a-z][a-z0-9+.-]{0,30}:\/\/)[^/\s@?#]{1,512}@/gi, `$1${REDACTED}@`],
  // An authority longer than any host name (user info past the bound above): all of it.
  [/\b([a-z][a-z0-9+.-]{0,30}:\/\/)[^/\s@?#]{513,}/gi, `$1${REDACTED}`],
  // name=value, name: value, "name": "value", \"name\": \"value\" when the name looks like a secret.
  [new RegExp(String.raw`(${NAME})(${SEP})${VALUE}`, "gi"), `$1$2${REDACTED}`],
  // A command-line flag whose name looks like a secret: --api-key VALUE, -token "VALUE". The start
  // boundary excludes the same characters the name consumes, so a hyphen inside a token (`a.-b`)
  // never starts a new match: each token is scanned once (linear).
  [
    new RegExp(String.raw`(?<![\w.-])(--?(?=[\w.-]*?${KEYWORDS})[\w.-]+)([ \t]+)${VALUE}`, "gi"),
    `$1$2${REDACTED}`,
  ],
  // Query parameters some services take their key or signature in.
  [/([?&](?:key|sig|signature)=)[^&\s"'#]+/gi, `$1${REDACTED}`],
  // Common API key and token shapes, whatever surrounds them.
  [
    new RegExp(
      String.raw`\b(?:AIza[0-9A-Za-z_-]{30,}` +
        String.raw`|sk-[A-Za-z0-9_-]{16,}` +
        String.raw`|gh[pousr]_[A-Za-z0-9]{30,}` +
        String.raw`|github_pat_[A-Za-z0-9_]{20,}` +
        String.raw`|xox[abprs]-[A-Za-z0-9-]{10,}` +
        String.raw`|hf_[A-Za-z0-9]{30,}` +
        String.raw`|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})`,
      "g",
    ),
    REDACTED,
  ],
];

const secrets = new Set<string>();
let secretPattern: RegExp | null = null;

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Python's `urllib.parse.quote(value, safe="")`: encodeURIComponent plus `!'()*`. */
function quote(value: string): string {
  return encodeURIComponent(value).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
}

/** Each line of a multi-line registered value this long or longer is registered on its own. */
export const SECRET_LINE_CHARS = 4;
/** CR, LF and CRLF: where child output is split into lines as it is read. */
const LINE_BREAK = /\r\n|\r|\n/;
/** Every boundary Python's `str.splitlines` splits at, which the core also registers at (H-1). */
// eslint-disable-next-line no-control-regex -- the file, group and record separators are line boundaries
const STRUCTURED_LINE_BREAK = /\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]/;
/** Forms this long or longer are also registered base64-encoded (shorter ones would match by chance). */
export const BASE64_MIN_CHARS = 8;

/**
 * The value and the forms it takes in logs, as the core registers them: the value, the value
 * without trailing white space and each line of 4+ characters of a multi-line value, split at CR/LF
 * and at every `str.splitlines` boundary (U+2028, U+2029, NEL, VT, FF, FS, GS, RS); each of those
 * URL-encoded (`%20` and `+`, upper- and lower-case escapes), JSON-escaped (ASCII and not) and (8+
 * characters) base64-encoded as a whole, standard and URL-safe, with and without padding. The core
 * also registers Python `repr` forms, which only Python prints.
 */
function variants(value: string): string[] {
  const forms = new Set([value, value.trimEnd()]);
  const lines = new Set([...value.split(LINE_BREAK), ...value.split(STRUCTURED_LINE_BREAK)]);
  if (lines.size > 1) {
    for (const line of lines) if (line.trim().length >= SECRET_LINE_CHARS) forms.add(line.trim());
  }
  const out: string[] = [];
  for (const form of forms) {
    if (!form) continue;
    const json = JSON.stringify(form).slice(1, -1);
    const ascii = json.replace(/[\u0080-\uffff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
    const encoded = [quote(form), quote(form).replaceAll("%20", "+")];
    const lower = encoded.map((e) => e.replace(/%[0-9A-F]{2}/g, (m) => m.toLowerCase()));
    out.push(form, ...encoded, ...lower, json, ascii);
    if (form.length >= BASE64_MIN_CHARS) {
      const b64 = Buffer.from(form, "utf8").toString("base64");
      const url = b64.replaceAll("+", "-").replaceAll("/", "_");
      out.push(b64, b64.replace(/=+$/, ""), url, url.replace(/=+$/, ""));
    }
  }
  return out;
}

/** Never log `value` (nor the forms `variants` lists): `redact()` replaces it from now on. */
export function registerSecret(value: string | null | undefined): void {
  if (!value) return;
  let added = false;
  for (const v of variants(value)) {
    if (v && !secrets.has(v)) {
      secrets.add(v);
      added = true;
    }
  }
  if (!added) return;
  // Longest first, so a secret that contains another is replaced whole; short ones only as a token.
  const byLength = (a: string, b: string): number => b.length - a.length;
  const long = [...secrets].filter((s) => s.length >= SHORT_SECRET_CHARS).sort(byLength);
  const short = [...secrets].filter((s) => s.length < SHORT_SECRET_CHARS).sort(byLength);
  const parts = long.map(escapeRegExp);
  if (short.length) parts.push(`(?<![A-Za-z0-9])(?:${short.map(escapeRegExp).join("|")})(?![A-Za-z0-9])`);
  secretPattern = new RegExp(parts.join("|"), "g");
}

/** Registers `names` and every variable whose name looks like a secret. */
export function registerEnvSecrets(env: NodeJS.ProcessEnv, names: readonly string[] = []): void {
  const wanted = new Set(names.map((n) => n.toUpperCase()));
  for (const [name, value] of Object.entries(env)) {
    if (value && (wanted.has(name.toUpperCase()) || SECRET_NAME.test(name))) registerSecret(value);
  }
}

/** `text` without registered secrets or anything that looks like a credential. */
export function redact(text: string): string {
  if (secretPattern) text = text.replace(secretPattern, REDACTED);
  for (const [rule, replacement] of PATTERNS) text = text.replace(rule, replacement);
  return text;
}

// eslint-disable-next-line no-control-regex -- matching control characters is the point
const CONTROL = /[\u0000-\u001f\u007f-\u009f\u2028\u2029]/g;
const NAMED: Record<string, string> = { "\n": "\\n", "\r": "\\r", "\t": "\\t" };

/** Control characters and line separators escaped (`\n`, `\x1b`, `\u2028`): one physical line. */
export function oneLine(text: string): string {
  return text.replace(CONTROL, (c) => {
    const code = c.charCodeAt(0);
    return NAMED[c] ?? (code < 0x100 ? `\\x${code.toString(16).padStart(2, "0")}` : `\\u${code.toString(16).padStart(4, "0")}`);
  });
}

/** A child stderr line longer than this is replaced by its length (the core's `MAX_CHILD_LINE_CHARS`). */
export const MAX_CHILD_LINE_CHARS = 16_000;
export const CONTINUATION_NOTE = "(a continuation line, not logged)";
export const NESTED_ESCAPE_NOTE = "(a line with nested escaped quotes, not logged)";

/**
 * Child process output (the core's stderr) as diagnostic logs may keep it, line by line, by the
 * core's rule (`logs.child_line_text`): a line the redactor cannot parse confidently is replaced by
 * a note, never redacted in part. That is a line longer than `MAX_CHILD_LINE_CHARS`, a continuation
 * line (it starts with a space or tab, or has a carriage return before one: a folded header value)
 * and a line with nested escaped quotes (two or more backslashes before a quote). Blank lines go.
 */
export function childText(text: string): string {
  const out: string[] = [];
  for (const raw of text.split("\n")) {
    const line = raw.trimEnd();
    if (!line) continue;
    const kept =
      line.length > MAX_CHILD_LINE_CHARS
        ? `(a line of ${line.length} characters, not logged)`
        : /^[ \t]|\r[ \t]/.test(line)
          ? CONTINUATION_NOTE
          : /\\{2,}["']/.test(line)
            ? NESTED_ESCAPE_NOTE
            : line;
    if (!(kept.startsWith("(") && out.at(-1) === kept)) out.push(kept);
  }
  return out.join("\n");
}

/** `text` cut to `limit` characters, marked. Call only on text that is already redacted. */
export function cap(text: string, limit: number): string {
  return text.length <= limit ? text : `${text.slice(0, limit)}… (truncated)`;
}
