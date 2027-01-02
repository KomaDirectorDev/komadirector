# Takes the GPU process away from an app that starts (gpu-loss.ts). Prints "waiting" when it is ready, then reads
# the process ID of the app's main process from standard input: PowerShell needs seconds to start, the app does not wait.
# It waits for that app's first gpu-process child, until that is -DelayMs old, then
#   kill    ends it at once;
#   hold    pauses it for -HoldMs, so that a call to it stays unanswered, and ends it;
#   resume  pauses it for -HoldMs and lets it go on (the control for hold).
# Output, one line each: "done: ..." or "failed: ..." once, then "seen: ..." with its age and exit code when that process
# has ended. Then this script ends too. In a session without a screen many GPU processes end by themselves within a
# second or two (run 51473638520), so the search is quick: a look at all processes took 19 ms on average (1017 of them).
# It finds the process some tens of ms after it started; the line tells its real age. Afterwards it only waits.
#
# Only a child of the given process is touched: other apps run on the same machine and Windows gives the ID of an ended
# process to a new one. So the parent, the start time and the command line are read through the same handle that is used
# to pause or end the process; a handle never moves to another process.
param(
  [ValidateSet('kill', 'hold', 'resume')] [string] $Action = 'hold',
  [int] $DelayMs = 0,
  [int] $HoldMs = 2000,
  # For unit/gpu-loss.test.ts, as if the ID of the app had been given to it later: it seems to have started this much later.
  [int] $ParentLaterMs = 0,
  [int] $SearchMs = 15000
)
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System; using System.Collections.Generic; using System.Runtime.InteropServices;
public static class Gpu {
  const uint LIMITED = 0x1000 | 0x100000;     // query limited information, wait
  const uint CONTROL = LIMITED | 0x1 | 0x800; // also end, pause and resume
  [DllImport("ntdll.dll")] static extern int NtQuerySystemInformation(int what, IntPtr buffer, int size, out int used);
  [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, int id);
  [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
  [DllImport("kernel32.dll")] static extern bool GetProcessTimes(IntPtr h, out long created, out long ended, out long kernel, out long user);
  [DllImport("kernel32.dll")] static extern bool GetExitCodeProcess(IntPtr h, out uint code);
  [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr h, uint ms);
  [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr h, uint code);
  [DllImport("ntdll.dll")] static extern int NtSuspendProcess(IntPtr h);
  [DllImport("ntdll.dll")] static extern int NtResumeProcess(IntPtr h);
  [DllImport("ntdll.dll")] static extern int NtQueryInformationProcess(IntPtr h, int what, IntPtr buffer, int size, out int used);

  public class Found { public int Id; public IntPtr Handle; public long Start; }
  static int parent; static long parentStart; static IntPtr parentHandle;
  static IntPtr list; static int size;
  static readonly HashSet<string> others = new HashSet<string>(); // children of another kind, by ID and start

  /// Remembers the app. False when it does not run.
  public static bool App(int id, int laterMs) {
    parentHandle = OpenProcess(LIMITED, false, id); // held until the end, so the ID stays with this process
    if (parentHandle == IntPtr.Zero || WaitForSingleObject(parentHandle, 0) == 0) return false;
    parent = id; parentStart = Started(parentHandle) + laterMs * 10000L;
    return true;
  }
  public static bool AppEnded() { return WaitForSingleObject(parentHandle, 0) == 0; }

  static long Started(IntPtr h) { long a, b, c, d; return GetProcessTimes(h, out a, out b, out c, out d) ? a : 0; }

  /// The IDs of all processes that name the app as their parent, from one call.
  static List<int> Children() {
    int used, status;
    while ((status = NtQuerySystemInformation(5, list, size, out used)) == unchecked((int)0xC0000004)) { // too small
      Marshal.FreeHGlobal(list); size = used + 262144; list = Marshal.AllocHGlobal(size);
    }
    var ids = new List<int>();
    if (status < 0) return ids;
    for (IntPtr p = list; ; p = IntPtr.Add(p, Marshal.ReadInt32(p))) { // SYSTEM_PROCESS_INFORMATION (x64)
      if ((int)Marshal.ReadInt64(p, 88) == parent) ids.Add((int)Marshal.ReadInt64(p, 80));
      if (Marshal.ReadInt32(p) == 0) return ids;
    }
  }

  /// The app's GPU process, or null when it has none yet.
  public static Found Look() {
    foreach (int id in Children()) {
      IntPtr h = OpenProcess(CONTROL, false, id);
      if (h == IntPtr.Zero) continue;
      long start = Started(h);
      string key = id + " " + start;
      if (!others.Contains(key)) {
        string line = CommandLine(h);
        if (line != null && ParentOf(h) == parent && start >= parentStart && line.Contains("--type=gpu-process")) {
          return new Found { Id = id, Handle = h, Start = start };
        }
        if (line != null) others.Add(key); // no command line yet: look again
      }
      CloseHandle(h);
    }
    return null;
  }

  static int ParentOf(IntPtr h) {
    IntPtr b = Marshal.AllocHGlobal(48); int used; // PROCESS_BASIC_INFORMATION (x64)
    try { return NtQueryInformationProcess(h, 0, b, 48, out used) < 0 ? 0 : (int)Marshal.ReadInt64(b, 40); } finally { Marshal.FreeHGlobal(b); }
  }
  static string CommandLine(IntPtr h) {
    IntPtr b = Marshal.AllocHGlobal(66000); int used; // UNICODE_STRING and its text; read only here, never printed
    try { return NtQueryInformationProcess(h, 60, b, 66000, out used) < 0 ? null : Marshal.PtrToStringUni(Marshal.ReadIntPtr(b, 8), Marshal.ReadInt16(b, 0) / 2); } finally { Marshal.FreeHGlobal(b); }
  }

  public static double Age(Found f) { return (DateTime.UtcNow.ToFileTimeUtc() - f.Start) / 10000.0; }
  public static bool Ended(Found f, int waitMs) { return WaitForSingleObject(f.Handle, (uint)waitMs) == 0; }
  public static int Pause(Found f) { return NtSuspendProcess(f.Handle); }
  public static int Resume(Found f) { return NtResumeProcess(f.Handle); }
  public static bool Kill(Found f) { return TerminateProcess(f.Handle, 1); }

  /// How one that has ended went away.
  public static string How(Found f) {
    long a, b, c, d; uint code; GetProcessTimes(f.Handle, out a, out b, out c, out d); GetExitCodeProcess(f.Handle, out code);
    return "gpu-process " + f.Id + " ended " + ((b - a) / 10000) + " ms after it started, exit code " + (int)code;
  }
}
'@
function Write-Now([string] $line) { [Console]::Out.WriteLine($line); [Console]::Out.Flush() }

# What was done to the process, as one line.
function Invoke-Loss($gpu) {
  $wait = [int][Math]::Max(0, $DelayMs - [Gpu]::Age($gpu))
  if ([Gpu]::Ended($gpu, $wait)) { return "failed: by itself, before its turn: $([Gpu]::How($gpu))" }
  $age = [Gpu]::Age($gpu)
  if ($Action -eq 'kill') {
    $worked = [Gpu]::Kill($gpu)
  } else {
    $status = [Gpu]::Pause($gpu)
    $worked = $status -ge 0
    if ($worked) {
      Start-Sleep -Milliseconds $HoldMs
      if ($Action -eq 'resume') {
        $status = [Gpu]::Resume($gpu)
        $worked = $status -ge 0
      } else { $worked = [Gpu]::Kill($gpu) }
      # The app can end its paused GPU process first: this start was changed all the same.
      if (-not $worked -and [Gpu]::Ended($gpu, 1000)) { return 'done: {0}: gpu-process {1}, paused {2:n0} ms after it started, was ended by something else meanwhile' -f $Action, $gpu.Id, $age }
      if (-not $worked) { return "failed: gpu-process $($gpu.Id) is still paused: Windows refused to $(if ($Action -eq 'resume') { 'resume' } else { 'end' }) it" }
    }
  }
  if ($worked) { return 'done: {0}: gpu-process {1}, {2:n0} ms after it started' -f $Action, $gpu.Id, $age }
  # Windows refuses both for a process that is about to end.
  if ([Gpu]::Ended($gpu, 1000)) { return "failed: by itself, just before its turn: $([Gpu]::How($gpu))" }
  return "failed: Windows refused to $Action gpu-process $($gpu.Id)"
}

$null = [Gpu]::App($PID, 0); $null = [Gpu]::Look() # the first calls are slow
Write-Now 'waiting'
$id = [int][Console]::In.ReadLine()
if (-not [Gpu]::App($id, $ParentLaterMs)) { Write-Now "failed: the app $id is not running"; exit 1 }
$until = (Get-Date).AddMilliseconds($SearchMs)
while (-not ($gpu = [Gpu]::Look())) {
  if ([Gpu]::AppEnded()) { Write-Now 'failed: the app ended, no gpu-process was seen'; exit }
  if ((Get-Date) -gt $until) { Write-Now 'failed: no gpu-process'; exit }
  Start-Sleep -Milliseconds 5
}
Write-Now (Invoke-Loss $gpu)
$null = [Gpu]::Ended($gpu, -1) # no time limit: gpu-loss.ts stops this script
Write-Now "seen: $([Gpu]::How($gpu))"
