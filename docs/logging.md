# Logging

Application logs exist so that problems in the field can be diagnosed from files a user sends.
**New or changed code adds logs following this guide.** Existing code gets logs only where an issue
touches it; there is no sweep.

Logs are meant to be shared, so by default they hold only **structured data the app itself
produces**: lifecycle events, failure categories (error type names, plugin health states, HTTP status
codes), and correlation ids (project name, job id, plugin id). Raw text from outside the app's own
code is left out unless the user turns on [diagnostic mode](#diagnostic-mode). That covers plugin,
agent and render process output, renderer console text and free renderer text, remote response
bodies, validation input, exception messages, library and plugin logs, paths and tracebacks.

What the default mode guarantees, by writer:
- **Core:** the handlers admit only records from the core's own loggers (`komadirector` and
  `komadirector.*`) that are not marked raw. Records from any other logger are dropped: libraries
  (`httpx`, `httpcore`, `uvicorn`, `py.warnings`) and in-process plugins (`komadirector_webcodecs`, …).
  An exception passed as a `%s` argument is written as its type name. A traceback is written as one
  `file.py:line` per frame and the exception type: no folders, function names, source lines or
  message. Typed runtime events (`logs.log_event`, below) are the core's records too, so a built-in
  plugin's runtime start, exit and spawn failure are kept with their numbers and type names. The
  core's own messages are written as the code formats them, so code review keeps them free of paths
  and outside text (below).
- **Shell:** its own messages; the core's status as its state and a fixed failure category with an
  OS or exit code (`core failed (spawn-error, ENOENT)`), never the path or OS message; renderer
  console errors as `console error at <file name>:<line>`; a renderer `log.write` record as its
  closed event and typed fields in the shell's own words
  (`renderer project.command-failed: a project command failed (TypeError)`), never the renderer's
  module, message, project or job.

## Where logs go

All logs sit in one folder, the **app log folder**. Each run of each writer has its own file:

| File | Written by | Sources in it |
|---|---|---|
| `shell-<YYYYMMDD-HHMMSS>-<pid>.log` | Electron main process (`app/shell-electron/src/log.ts`) | `shell-main`, `renderer` |
| `core-<YYYYMMDD-HHMMSS>-<pid>.log` | Python core (`core/src/komadirector/logs.py`) | `core`, `plugin:<id>`, `render`, `acp:<agent>`, `acp-agent` |

- Desktop app: `<Electron user data>/logs` (Windows: `%APPDATA%\<app>\logs`). The shell passes the folder to the core as
  `KOMADIRECTOR_LOG_DIR`, so the files sit side by side.
- A core started without the shell (`python -m komadirector serve`, UI tests): `KOMADIRECTOR_LOG_DIR`, else `<config dir>/logs`
  (`KOMADIRECTOR_CONFIG_DIR` in tests, so tests never write to the user's folder).
- One file per run means two processes never write or rotate the same file, for example a core restarted while the old
  one is still exiting.
- Each file is capped at 5 MiB, counted in UTF-8 bytes, with one older copy (`….log.1`). Rotation renames the file over
  the older copy, so a rotation that fails keeps it.
- Each writer keeps the files of its last 10 runs and deletes older ones when it starts: runs ordered by the time in
  their name, runs started in the same second by their newest file's modification time. A copy left without its file
  counts as a run. Pruning is best effort: a file that cannot be deleted is left, and it never stops the app starting.
- When the file cannot be rotated (another program holds it open on Windows), the writer stops writing instead of
  growing past the cap. It tries again after a few seconds and then writes `N records dropped`. The notice is written
  together with the next record and counts towards the cap; a notice that cannot be written is counted again.
- Neither writer keeps its file open between lines, so the folder can be moved or removed while the app runs. A removed
  folder (or file) is created again on the next line. After a failed write the shell reads the file's size again.
- A handler that fails (disk full, file turned into a folder) never prints the record it was writing. It queues only
  `komadirector: E_LOG_WRITE log handler failed (<error type>)` for stderr, at most once a minute.
- The core writes WARNING and above to stderr through one bounded queue and one background thread for the process
  (setting up again starts no new thread). A parent that pipes stderr without reading it cannot block the core, the
  failure notice above included; lines that do not fit are dropped. The shell keeps the last part of that output to
  explain a core that fails to start.
- The shell queues its lines and writes them asynchronously through one serialized drain, one append or rotation at a
  time, so the main process never waits on the disk. Quit waits (at most 3 seconds) for that same drain: an append or
  rotation in flight finishes first and the lines queued after it follow in order; nothing is written beside it. A
  flood beyond 2000 queued lines is dropped and counted. In development it echoes warnings to stderr only while less
  than 64 KiB is waiting there.
- Users open the folder with **Help → Open Log Folder** (`help.openLogs` menu command → `log.openFolder` shell command).

## Line format

```
2026-01-01T10:00:00.123+00:00 INFO    core komadirector.jobs [project=my-book job=ab12]: job started: fake.generate (cpu)
2026-01-01T10:00:00.456+00:00 WARNING core komadirector.jobs [project=my-book job=ab12]: job failed: fake.generate (plugin failure)
```

The fields are:
- local time with milliseconds and UTC offset;
- level;
- source;
- module (the Python logger name, or the module string the caller gives);
- context ids in brackets, when known;
- then the message.

**One record is one physical line:** newlines, other control characters and the Unicode line separators are escaped
(`\n`, `\x1b`, ` `), so a message cannot forge a line of its own.

Each record is redacted whole, then escaped, then cut to 16,000 characters and marked `… (truncated)`. This order
means this cut never leaves part of a secret behind. Text is never cut *before* redaction: where a source has to
limit what it keeps, it leaves the text out and says how long it was:
- the UI replaces a message longer than the contract's 8000 characters with `(a message of N characters, not logged)`;
- a child stderr line (process plugins, agents, the render process, ACP job plugins) longer than 16,000 characters is
  logged as `(a line of N characters, not logged)`; other child lines the redactor cannot parse are left out too
  ([below](#child-output));
- a tail of child output kept to explain a failure (it becomes job-error or health text, which the API, the UI and
  run records carry) keeps the same notes and is **redacted as each line is kept** (`keep_child_line`), while
  the values it may hold are still registered. This covers the process plugins' tails (one per process, so a reader of
  an older process never writes into a newer one's message), the render runtime's stderr and Chromium stdout, the ACP
  job helpers, waifu2x, and the assistant agent's stderr (its "Agent stopped" notice, which the thread keeps);
- a child's own diagnostic text in a structured message is kept the same way (`retained_text`) as it is received: a
  process plugin's protocol `error` (failed request, run or load), progress `message`, health `message`, result
  `error` and validation issue `message` (`runners.sanitize_reply`, in the stdout reader), and the render runtime's
  `error` events in its probe and render. A diagnostic field of the wrong type (an object where text belongs) is
  replaced by a fixed note (`(a non-text message, not shown)`), and a health reply or result that fails validation is
  reported with a fixed message (`the plugin sent a result that is not valid`), never the validation error's text,
  which quotes the reply. Registered values are found in such text as a whole first, so one that holds CRLF,
  U+2028, NEL or another separator is found whole; then the text is split at every `str.splitlines` boundary and
  each original line is judged as a tail line is, before anything in it is masked (too long, a folded continuation
  or nested escaped quotes: its note, whatever a registered value covers in it). An admitted line has the parts the
  found values cover replaced, then is redacted whole, so a header's value ends at its own line's end. A process
  plugin's describe or validate reply value that is not a JSON object is refused with a fixed protocol error. A multi-line registered value has each component registered at CR/LF and at
  `str.splitlines` boundaries alike (the shell's redactor too). A validation issue keeps only `loc`, `message` and
  `type`: a location keeps list indices and plain field names that redaction leaves as they are, any other segment
  is written `<key>`; a type is kept if it is a bounded identifier (`custom-v2`) that redaction leaves as it is,
  else `value_error`. A progress `fraction` is a finite number clamped to 0..1, else 0, checked before conversion.
  A description with an id other than the manifest's or no wire version the core speaks is refused with a fixed
  reason that never quotes what the plugin sent;
- a process plugin manifest that fails validation is reported by field location and message only, never the
  rejected input (a value pasted where a name belongs). A location keeps known field names and list indices only:
  an `env` key or any deeper name is written `<key>`, an unknown top-level field `<field>`;
- a remote plugin's error body longer than 4096 bytes is left out (`(a body of more than 4096 bytes, not shown)`); a
  shorter one is redacted whole, then shortened to 300 characters;
- a process plugin's stdout line that is not protocol JSON, or a reply to no open request, is noted by its length or
  kind only, never its text.

## Levels

The level is `KOMADIRECTOR_LOG_LEVEL` (`debug`, `info`, `warning` or `warn`, `error`). If that is not set, the app
setting `logging.level` (settings.json `values`) is used, and otherwise `info`. It applies to the shell, the core,
and the plugin host processes: the core passes its resolved level to them.

| Level | Use for |
|---|---|
| `debug` | Detail useful only while chasing a bug: request shapes, decisions inside a loop. Off by default. |
| `info` | Lifecycle: app/core start and stop, project open/close/save as, job start/finish, plugin load, process start. |
| `warning` | Something went wrong but the app recovered: a job failed, a plugin is unavailable, a child exited. |
| `error` | The app could not do what was asked and the user will notice: core failed, uncaught exception. |

Keep `info` quiet enough to read: one line per lifecycle event, never one per frame, per image or per
progress tick.

## Diagnostic mode

Diagnostic mode is **off by default**. While it is on, the logs also keep the raw text that is otherwise left out:
- process plugin, render process and ACP agent stderr;
- renderer console messages and free renderer text;
- the core's status message in the shell's log (path, OS message, the core's error output; by default only its state
  and failure category);
- job error texts, plugin health messages, remote error bodies;
- plugin load errors, exception messages and whole tracebacks (paths and source lines);
- every library's and in-process plugin's own log records.

That text still passes through redaction, but redaction only catches values it knows or shapes it recognises. **With
diagnostic mode on, logs may contain private data or credentials.** Turn it on only to chase a problem, check the
files before sharing them, and turn it off afterwards.

- Turn it on or off in **Settings › General › Diagnostic logging**. The setting is `logging.diagnostic` (`true` or
  `false`, default `false`). The core stores and applies a change as one step, so concurrent changes never leave the
  stored setting and the core's mode apart, and `GET /settings` reads the stored setting and the mode under the same
  lock, so it never pairs an old preference with a new mode.
- The shell reads the stored setting again every two seconds without blocking (a change made elsewhere), and at once
  when asked through the `log.mode` shell command, which answers with the mode the shell writes with from then on. A
  read that started earlier never overwrites the result of a later one; a read that fails keeps the mode in effect.
- `KOMADIRECTOR_LOG_DIAGNOSTIC=1` (or `0`) overrides the setting for the shell, the core and the plugin host.
- The settings panel shows the mode in effect, which the core reports in `GET /settings` as `diagnosticLogging`
  (`on`, and `source`: `environment`, `setting` or `default`). When the environment variable decides, the checkbox shows
  its value, is locked, and says so.
- The warning shows while the checkbox is on or the core reports the mode on, and until both writers confirm the mode
  off: the core's `diagnosticLogging.on` is false once the change is applied, then `log.mode` reports the shell off.
  The panel asks the shell on mount as well as after a change, so after View › Reload it shows the unconfirmed state,
  with the warning, until the shell's mode is known and matches the core's. It is never cleared on the strength of a
  click or a fresh mount alone.
- The core writes a WARNING line when the mode turns on (`diagnostic mode on (<source>): logs may contain private data
  …`) and an INFO line when it turns off; the shell writes `diagnostic mode on|off (setting)` when a read changes it.

### Child output

Child process output is never redacted in part when the redactor cannot tell where a value ends. In diagnostic mode,
every child stderr source keeps a line only when it can parse it confidently, and replaces the others with a note:
the process plugins' stderr and the tail kept to explain a process death, the render runtime's stderr (and the
non-JSON lines it prints on stdout) and the tail that becomes its job error, the ACP job helpers' agent stderr, the
assistant agent's stderr, the waifu2x executable's stderr in its probe and job failure text, and the core's own stderr
in the shell's `core failed` line. Left out:
- a line longer than 16,000 characters: `(a line of N characters, not logged)`; one of the assistant agent over 64 KiB
  is not even held in memory, so its note has the bytes: `(a line of N bytes, not logged)`;
- a continuation line, whatever came before it: a line that starts with a space or a tab, or that has a carriage
  return followed by one (a folded header value whose header was on an earlier line):
  `(a continuation line, not logged)`. Python tracebacks' indented frame lines are left out with them; the exception
  line stays;
- a line with nested or ambiguous escaped quotes, two or more backslashes before a quote (JSON in JSON in JSON):
  `(a line with nested escaped quotes, not logged)`.

A tail does not repeat the same note twice in a row. The core's `logs.child_line_text()` / `keep_child_line()` /
`log_child_line()` and the shell's `childText()` apply these rules.

In code:
- **Python:** mark a record that carries raw outside text with `extra={"raw": True}`. The core's filter drops it unless
  diagnostic mode is on (it also drops every record not from a `komadirector.*` logger), deciding when the record is
  written, not when it was built. `logs.log_child_line()` does this for child stderr. `logs.describe_error(e)` gives the
  error type for the default record; `logs.log_error_detail(log, e)` writes the message as a separate raw record. Take
  a failure's category where it is caught (`type(e).__name__`), never by searching its message.
  `logs.outside(value)` makes a short value from outside (an id or role a remote store or a pack chose) safe to name in
  a message: redacted, quoted, escaped and cut to 80 characters, with printable text of any language kept readable. Use
  it in error texts and `debug` lines; at `info` and above only for the id the request itself is about.
- **Shell:** `DiagnosticMode` in `diagnostic.ts` (`diagnostic()` in `main.ts`); `rendererRecord()` and
  `consoleSource()` in `log.ts`; `childText()` in `redact.ts`; `CoreProcess.failure` in `core.ts` gives the core's
  failure category.

### Unexpected errors

An HTTP request that ends with an exception no handler knows is answered 500 with `see the core log`, unless its answer
has already begun: then the answer breaks off. The core's innermost error middleware writes one line at `error` for each
exception that reaches it, also for a WebSocket route and once the answer has begun. A failure in the outer layers (the
host check, CORS) has no such line. The form of the line, with made-up places:

```
unexpected error in GET /img/cut/{cut_id}: PermissionError at komadirector.images:210
unexpected error in PUT /connections: RuntimeError at komadirector.settings:90 (from OSError at komadirector.fileio:41)
```

- The route is its template (`(no route)` when none matched), never the path the client asked for. A method that HTTP
  does not define is written `(other method)`.
- A type is named only if Python, the core or an installed package has it under that name; any other (made at run time,
  or from a plugin's file) is written as its nearest base type that is.
- The place is the module and line of the innermost frame in a file of the core, or `outside the core's own code`. The
  cause follows in parentheses, the members of an exception group in brackets, at most 8 errors in all, then one `...`
  (`logs.describe_failure`).
- If the line cannot be made, a fixed one is written (`unexpected error in a request (its details could not be read)`).
  A failure of the logging changes neither the answer nor the exception.
- The text and the traceback come from the server library, which logs the same exception when it ends the request
  (`Exception in ASGI application`). That is a library's record, so it is written in diagnostic mode only, and the core
  adds none of its own.
- A client that went away is no error. If its disconnect ends the route as an exception, and the server reported it, there
  is one `debug` line; a route that handles the disconnect itself, or an answer that the server drops, has none. An error
  raised before the disconnect is still logged as one.
- An operation that logs its own failure and passes the exception on keeps its lines beside this one. Save as does, with
  two when the project cannot be opened again in its new folder.

## What to log

- Lifecycle points: start, stop, open, close, save, job start/finish/fail/cancel, plugin load and
  health changes, process start/exit, restarts.
- Failures with their **category**: an error type name, a health state, an HTTP status code:
  `log.warning("job failed: %s (%s)", plugin_id, kind)`. The failure's text goes in a separate `raw` record.
  Inside an `except` block, use `log.exception(...)` so the traceback (frames) is kept.
- Ids that let lines be correlated: job id, plugin id, project name (the context does this for you, below).
- File names (`path.name`), never absolute paths: a path names the user and their folders. The core's own records are
  written as formatted, so this rule is what keeps paths out of them.

## What never to log

- **Secret values**: API keys, tokens, passwords, Authorization headers, cookies, the core's API tokens,
  the values handed over by `PUT /runtime/env`. Log the *name* (`GEMINI_API_KEY is not set`), never the value.
- In default records, any raw outside text:
  - child output;
  - response bodies;
  - exception messages from libraries or services;
  - validation errors (they quote the input).
  Use a `raw` record for these instead.
- Environment dumps (`os.environ`, `process.env`), and the command lines of user-configured agents (they may carry
  `--api-key`).
- Image bytes or base64 data, prompt text, project content beyond ids and names.

Redaction (below) is a safety net, not a licence: write code that does not log secrets in the first place.

## Redaction

Every line passes through a central redactor right before it is written:
- in the core, `RedactingFormatter`, which is on every handler, so it also covers uvicorn's and plugins' records and
  tracebacks;
- in the shell, `FileLogger.write`.

Both apply the same rules and are tested with the same cases (`core/tests/fixtures/redaction-cases.json`).

1. **Known values** are replaced wherever they appear (`[REDACTED]`). Their URL-encoded (`%20` and `+`) and
   JSON-escaped forms are replaced too.
   - In the core:
     - the secrets the shell hands over, registered in `ConnectionsStore.set_secrets` before they are applied;
     - at startup, the values of `SECRET_ENV` and of every environment variable whose name looks like a secret
       (`*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*CREDENTIAL*` …);
     - the core's API token, registered by `serve` as soon as it is read;
     - the assistant's token;
     - a remote plugin's `tokenEnv` value, registered before each request;
     - a process plugin's manifest credentials, registered before each of its processes starts, against
       the final launch environment:
       - with `secretEnv`: the value of every listed name, whether set in `env` or inherited from the core's
         environment, and of every `env` name that looks like a secret. Short values count too. When the list is
         empty or has a name of the author's own, other `env` values (`MODE=fast`, `STATUS=starting`) are ordinary,
         whatever their length, and are not registered. A listed name
         that resolves to no value is registered itself (a value pasted where a name belongs), except the names in
         `SECRET_ENV`: a message must be able to say that `GEMINI_API_KEY` is not set;
       - without `secretEnv` (manifests written before it), or with only names of `SECRET_ENV` in it (listed to let
         the plugin have them), the earlier rule, kept for compatibility: values under
         secret-shaped names, and every `env` value of 8 characters or more.

       On Windows environment names ignore case: the launch environment holds each name once, upper case, and
       `secretEnv` names match whatever their case. Elsewhere names keep their case. The values are released when
       the plugin is closed (unloaded, reloaded, or the core stops), decided under its start lock: only when no
       process of it runs and every output reader of every process it started has ended (a program that
       left the plugin's process tree and holds a pipe keeps them registered). It registers them again when it
       starts on next use. A value also registered by another source stays registered when the plugin releases it.
   - In the shell:
     - the same environment variables;
     - every value in the encrypted secret store, registered each time the store is read for a hand-over;
     - each core's API token.

   Values shorter than 4 characters are replaced only where they stand as a whole token, not inside other words.

   The forms replaced for each value: the value; the value without trailing white space; each line of 4 or more
   characters of a multi-line value (child output is read line by line; shorter lines are not replaced on their own);
   each of these URL-encoded (`%20` and `+`, upper- and lower-case escapes), JSON-escaped (ASCII and not) and, from 8
   characters, base64-encoded as a whole (standard and URL-safe, with and without padding). The core also replaces the
   inside of their Python `str` and UTF-8 `bytes` reprs. **Not covered:** other escapings (HTML entities, partial
   escapes), base64 that does not start where the value starts (the value inside a longer encoded blob), a
   single-line value that whatever prints it splits over several lines, and lines of a multi-line value shorter than 4
   characters. Where output may carry such forms, failure messages keep typed notes instead of the text (the child
   output rules above).
2. **Shapes** are replaced whatever the value:
   - credential headers (`Authorization`, `Proxy-Authorization`, `Cookie`, `Set-Cookie`, `X-Api-Key`, `Api-Key`): the
     whole value, whatever its scheme (`Digest`, cookie lists), to its closing quote or the end of the line, with folded
     continuation lines (a line break then a space or tab). Also in escaped quotes (`{\"Authorization\": …}`, then to
     the end of the line) and as tuples (`('authorization', '…')`, `(b'cookie', b'…')`);
   - `Bearer …` / `Basic …`;
   - `name=value`, `name: value`, `"name": "value"`, `\"name\": \"value\"` and `--name value` where the name, of any
     length, looks like a secret (api key, token, secret, password, credential, private/access key, client secret,
     session key, cookie). A quoted value is replaced whole, spaces included;
   - URL user info (`scheme://user:password@` and `scheme://token@`), and the whole authority when it is longer than 512
     characters (no host name is);
   - the `?key=`, `?sig=` and `?signature=` query parameters;
   - common API key formats (`AIza…`, `sk-…`, `ghp_…`, `github_pat_…`, `xox?-…`, `hf_…`, JWTs).

Every pattern is linear: each name token is tried once from its start, and no repetition nests an ambiguous one. The
flag rule's start boundary excludes the same characters its name consumes, so a hyphen inside a token (`a.-b`) never
starts a second scan of the same token. Tests in both runtimes time hostile lines of 100,000+ characters, among them
tokens with many interior flag-like starts.

What redaction cannot promise: an opaque value with no recognisable shape that was never registered (a token a plugin
invents and prints on its own). That is why such text is written only in diagnostic mode.

The redactor prefers redacting too much: an innocent `max_tokens=4096` becomes `max_tokens=[REDACTED]`.

## The renderer's budget

The renderer is the least trusted writer. The shell's `RendererBudget` limits what it may log, through `log.write` and
its console together:
- per window: 200 records and 256 KiB in each 10 seconds;
- in total: 400 records and 512 KiB in each 10 seconds.

A `log.write` record is checked against the contract first (an invalid one is refused and not charged). A valid one and
a console error are each charged the exact UTF-8 bytes of the line the file gets for them: the formatted record
(time, level, source, module, context ids, message) after redaction, escaping and the cut, plus its newline.
A record below the log level is neither charged nor written. Records over the budget are dropped. The next record that fits is preceded by
`N renderer records dropped (over the log budget)`.

## Getting a logger

### Core and plugins (Python)

```python
import logging

log = logging.getLogger(__name__)

log.info("plugin process started: %s (pid %s)", plugin_id, pid)   # %-style arguments, not f-strings
log.warning("job error: %s", error_text, extra={"raw": True})     # raw text: diagnostic mode only
```

- `serve` calls `komadirector.logs.setup_logging()` once; do not add handlers or call `basicConfig` in core
  or plugin modules.
- Add context ids with `with logs.log_context(job=job_id): ...`; the open project is added automatically.
- A process that the core starts and reads stderr from logs with `logs.log_child_line(log, source, line)` (raw), and
  keeps a tail for its failure message with `logs.keep_child_line(tail, line)` ([child output](#child-output)).
- A lifecycle point that default logs should keep but that happens outside the core's own loggers (a built-in plugin's
  runtime start, exit, spawn failure) uses `logs.log_event(level, "render.runtime.exited", pid=…, code=…)`: the core
  formats the event name and typed fields (numbers, booleans, None, identifier-like strings such as a type name; other
  text is written as `(text)`) on the `komadirector.events` logger.
- A new kind of secret: call `logs.register_secret(value)` as soon as the value is known, before it is used.
- Plugins log with stdlib `logging` and mark raw text with `extra={"raw": True}`. In-process plugins share the core's
  handlers; their own loggers are written only in diagnostic mode. The built-in plugins that start a child process
  (`render.webcodecs`, the ACP job plugins) use `komadirector.logs` for its output and lifecycle (`keep_child_line`,
  `log_child_line`, `log_event`). Process plugins' records reach the core through the host's stderr, as raw child lines.

### Shell main process (TypeScript)

```ts
const log = logger.for("updates");          // logger: the FileLogger created in main.ts
log.info("update downloaded");
log.warning(`update failed (${error.name})`);
```

A new secret the shell learns: `registerSecret(value)` from `redact.ts` before anything logs it.

### Renderer (UI)

```ts
import { uiLog } from "../shell/log.ts";

const log = uiLog("frame/projectCommands");
log.warning("project.command-failed", { error: reason, message: reason.message });
```

`uiLog` sends `log.write` to the shell (fire and forget, never throws). A record is an event from the contract's closed
`UiLogEvent` list with typed fields: `error` is sent as its kind only (`UiErrorKind`: a built-in or the app's own error
class name, else `other`); `command` (a menu command id) and `reason` (`busy`, `repeated`, `project-changed`) say which
project command was not run and why (`project.command-not-run`). Outside diagnostic mode the shell writes only those, in its own words; the free fields
(`message`, `project`, `job` and the logger's module) are written only in diagnostic mode. A new event needs its entry
in `UiLogEvent` (shell contract) and its text in `log.ts` (shell). The main process also logs errors the page writes to
its console, uncaught exceptions included, as `renderer console`. By default such a line carries only the source file
name (no folders, query or fragment) and line number; with diagnostic mode on it also carries the text.

## Tests

- `core/tests/test_logs.py` covers:
  - setup, levels and per-run files; best-effort pruning (orphaned copies, same-second runs, undeletable files);
  - handler failures that never print the record and never wait on a blocked stderr;
  - the non-blocking stderr queue, one writer thread however often logging is set up;
  - byte caps, failed rotation and recovery, the drop notice within the cap;
  - one line per record, and redacting before cutting;
  - default mode: only the core's own records (no library, plugin or warning records), exception arguments as type
    names, tracebacks without paths or source;
  - diagnostic mode on and off (raw records, child lines, exception messages, job and health failures, load problems
    with their category taken at the source); an error detail admitted by the mode when it is written;
  - child output: continuation lines, carriage-return folds and nested escaped quotes left out, in records and tails;
  - typed events kept in default logs, free text in their fields never written;
  - the effective mode and its source in `/settings`, the environment override, concurrent changes, a coherent
    preference and mode while the setting changes;
  - credential registration (serve's token, manifest `env`, remote `tokenEnv`, handed-over secrets) and the registered
    forms (lines, trailing space, lower-case escapes, reprs); remote error bodies redacted whole or left out;
  - manifest credentials: short `secretEnv` values (anywhere from 4 characters, as a whole token below),
    inherited `secretEnv` names, ordinary `env` values never redacted, release when the plugin closes (a value also
    registered elsewhere stays), and a dying process plugin whose error text holds none of its credentials;
- `core/tests/test_unexpected_errors.py`: a request that ends with an unknown error, on a real server in both modes: one
  line of the core with nothing private in it, the text once and in diagnostic mode only; causes, groups, dependencies,
  threads, an answer that has begun, WebSocket routes, a client that went away (also during the handshake), names that
  are not trusted, a logging that fails.
- `core/tests/test_plugin_credentials.py`: a real process plugin's health, load failure,
  progress, result failure and raised error never carry a declared credential; close after a restart keeps the
  credentials while an older process's reader runs, and when another caller starts a process during close; Windows
  name case (POSIX kept); a rejected `secretEnv` entry never echoed, an unresolved name registered itself; the
  8-character rule kept without `secretEnv`; the assistant's agent stderr; the registered forms (encodings, base64,
  multi-line components);
  - child tails redacted as they are kept;
  - the shared redaction cases;
  - performance on hostile lines, flag-like starts inside one token included.
- `core/tests/test_plugin_secret_env.py`: a process plugin's start line names the managed credentials passed and
  withheld, never a value.
- `plugins/webcodecs/tests/test_webcodecs.py`: the render runtime's start and exit as typed events.
- `app/shell-electron/test/unit/log.test.ts`, `redact.test.ts`, `diagnostic.test.ts`: the shell logger (per-run files, caps,
  failed rotation, recovery near the cap, drop notices, asynchronous writing, quit during an append in flight,
  best-effort pruning, the queue, the renderer budget charged the exact bytes of each line in the file, renderer records with and without
  diagnostic mode, console sources), the redactor (shared cases, escaped forms, performance, child output) and the
  shell's mode (applied at once, stale reads, failed reads, the environment).
- `app/shell-electron/test/logging.test.ts`: the real app with a fake process plugin that prints a different marker per
  credential, run twice.
  - Diagnostic mode off: lifecycle lines from every part, none of the raw markers, a renderer record as its event and
    typed field only (none of its free fields), no secret.
  - Diagnostic mode on: each marker present with its credential redacted; the core's token, sent on a line of its own,
    comes out `[REDACTED]`. The stored-secret check is skipped explicitly where `safeStorage` is unavailable.
  - Both runs: `log.mode` reports the mode.
- `app/ui/test/e2e/resume.test.ts`: the diagnostic logging setting is off by default, warns while on, is applied by the
  core (`diagnosticLogging` from the setting), and turns off; the warning goes once the writers confirm.
- `app/ui/test/unit/ui-log.test.ts`: error kinds from a closed set; when the warning shows.
- The shell contract suite checks `log.write` (typed records, free text refused as an event or error kind), `log.mode`
  and `log.openFolder` in every shell.
