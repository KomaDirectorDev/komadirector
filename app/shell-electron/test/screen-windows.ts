// What the user can see of a process: its windows that are really on the screen, asked of Windows itself,
// so a native dialog counts although Electron does not list it.
import { spawn } from "node:child_process";

export interface SeenWindow {
  title: string;
  className: string;
  /** Left, top, right, bottom in screen pixels. */
  rect: [number, number, number, number];
  /** Any part of it lies on a monitor. */
  onScreen: boolean;
  /** It had the keyboard focus. */
  foreground: boolean;
}

/** Looks every 25 ms from its first line until a line arrives on stdin, then prints each window once as JSON. */
const WATCH = String.raw`
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System; using System.Collections.Generic; using System.Runtime.InteropServices; using System.Text;
public static class Seen {
  delegate bool Each(IntPtr w, IntPtr l);
  [StructLayout(LayoutKind.Sequential)] struct Rect { public int L, T, R, B; }
  [DllImport("user32.dll")] static extern bool EnumWindows(Each e, IntPtr l);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr w);
  [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr w, out Rect r);
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr w, out uint p);
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern IntPtr MonitorFromRect(ref Rect r, uint f);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr w, StringBuilder s, int n);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr w, StringBuilder s, int n);
  public static void Look(uint pid, HashSet<string> found) {
    IntPtr front = GetForegroundWindow();
    EnumWindows((w, l) => {
      uint p; GetWindowThreadProcessId(w, out p); Rect r;
      if (p != pid || !IsWindowVisible(w) || !GetWindowRect(w, out r) || r.R <= r.L || r.B <= r.T) return true;
      var t = new StringBuilder(256); var c = new StringBuilder(256); GetWindowText(w, t, 256); GetClassName(w, c, 256);
      found.Add(string.Join("\t", new object[] { r.L, r.T, r.R, r.B, MonitorFromRect(ref r, 0) != IntPtr.Zero, w == front, c, t }));
      return true;
    }, IntPtr.Zero);
  }
}
'@
$found = New-Object 'System.Collections.Generic.HashSet[string]'
# [Console]::In reads synchronously even when asked not to.
$stop = (New-Object IO.StreamReader([Console]::OpenStandardInput())).ReadLineAsync()
[Seen]::Look(PID, $found)
[Console]::Out.WriteLine('watching ' + [Environment]::UserInteractive)
while (-not $stop.IsCompleted) { [Seen]::Look(PID, $found); Start-Sleep -Milliseconds 25 }
$found | ForEach-Object { [Console]::Out.WriteLine($_) }
`;

export interface WindowWatch {
  /**
   * Whether these processes run on a desktop someone can see. A service, such as the local CI runner, does
   * not: nothing it opens reaches a screen, and Windows lists no windows for it.
   */
  interactive: boolean;
  /** Ends the watch and returns every window seen since it began. */
  stop(): Promise<SeenWindow[]>;
}

/** Watches the windows of a process (Windows only). Resolves once it looks. */
export async function watchWindows(pid: number): Promise<WindowWatch> {
  const script = Buffer.from(WATCH.replaceAll("(PID,", `(${pid},`), "utf16le").toString("base64");
  const child = spawn("powershell.exe", ["-NoProfile", "-NonInteractive", "-EncodedCommand", script], { windowsHide: true, stdio: ["pipe", "pipe", "pipe"] });
  let out = "";
  let err = "";
  child.stderr.on("data", (chunk: Buffer) => (err += chunk.toString()));
  const ended = new Promise<void>((resolve) => child.once("close", () => resolve()));
  const watching = new Promise<void>((resolve) => child.stdout.on("data", (chunk: Buffer) => {
    out += chunk.toString();
    if (/^watching \w+\r?$/m.test(out)) resolve();
  }));
  await Promise.race([watching, ended.then(() => Promise.reject(new Error(`the window watcher ended: ${err}`)))]);
  return {
    interactive: /^watching True/m.test(out),
    async stop() {
      child.stdin.end("\n");
      await ended;
      return out.split(/\r?\n/).filter((line) => line.includes("\t")).map((line) => {
        const [l, t, r, b, on, front, className = "", ...title] = line.split("\t");
        return { rect: [Number(l), Number(t), Number(r), Number(b)], onScreen: on === "True", foreground: front === "True", className, title: title.join("\t") };
      });
    },
  };
}
