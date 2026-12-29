# What a stuck Electron app is doing, read from outside before it is killed: the app may be unable to
# say anything itself. For each -ProcessId (an Electron main process) it prints
# - its child processes: Electron's by type (gpu-process, renderer, ...) and the core, with their age and the
#   CPU time they used in all and in the last second (waiting or busy);
# - the stack of its main thread (CrBrowserMain), then one line for every other thread: where each one waits;
# and with -Logs (the app's log folder) the last lines of its newest core and shell log.
#
# Nothing is installed or downloaded: the stacks come from Windows' own dbghelp.dll, and functions are named from
# the export tables of the loaded files. Electron exports libuv, Node and V8, so `uv_run` has a name; a name with a
# large offset (+0x12345) is only the nearest export before an unnamed function.
#
# No secret can get into the output: no memory dump is made, no argument, command line or memory content is
# printed, and the logs are redacted when they are written (docs/logging.md).
#
# Each thread is paused for a moment while it is read. The pause belongs to a handle of this script (a "thread state
# change", Windows 11), so Windows itself lets the thread run again however this script ends, also when it is killed
# at a caller's time limit: an app that was only slow goes on. On an older Windows no thread is paused or read.
# It never fails: a problem is a line of output, and without the stacks the rest is still printed.
#
# -StartedBy (yyyyMMdd-HHmmss, local time; the time in the name of the app's shell log): the ID is only used if it is
# an electron.exe that already ran then, never a later process that got the same ID. -Kill: ends the app and its
# children instead of reading them, after the same check.
# -HoldMs: for app-record.test.ts, keeps the first thread paused this long.
param(
  [int[]] $ProcessId = @(),
  [string] $StartedBy = '',
  [switch] $Kill,
  [string] $Logs = '',
  [int] $LogLines = 12,
  [int] $HoldMs = 0
)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { } # not allowed where scripts are restricted

# Add-Type can be blocked (a policy, a virus scanner); then only the stacks are missing.
$noStacks = $null
if (-not $Kill) { try {
Add-Type -TypeDefinition @'
using System; using System.Collections.Generic; using System.Diagnostics; using System.Runtime.InteropServices; using System.Text;
public static class Stacks {
  const uint THREAD_ACCESS = 0x0002 | 0x0008 | 0x0020 | 0x0040 | 0x0800; // suspend, get context, set information, query, query limited
  const uint PROCESS_ACCESS = 0x0010 | 0x0400;                       // read memory, query
  const uint SYM_OPTIONS = 0x2 | 0x4 | 0x200 | 0x1000 | 0x80000;     // undecorate, deferred, no error box, ignore _NT_SYMBOL_PATH, no prompts
  [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr OpenThread(uint a, bool i, int t);
  [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr OpenProcess(uint a, bool i, int p);
  // Not SuspendThread: a thread it paused stays paused when this process is killed.
  [DllImport("ntdll.dll")] static extern int NtCreateThreadStateChange(out IntPtr change, uint access, IntPtr attributes, IntPtr thread, ulong reserved);
  [DllImport("ntdll.dll")] static extern int NtChangeThreadState(IntPtr change, IntPtr thread, int action, IntPtr more, IntPtr size, ulong reserved);
  [DllImport("kernel32.dll")] static extern bool GetThreadContext(IntPtr t, IntPtr c);
  [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
  [DllImport("kernel32.dll")] static extern int GetThreadDescription(IntPtr t, out IntPtr name);
  [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr p);
  [DllImport("dbghelp.dll")] static extern uint SymSetOptions(uint o);
  [DllImport("dbghelp.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool SymInitializeW(IntPtr p, string path, bool invade);
  [DllImport("dbghelp.dll")] static extern bool SymCleanup(IntPtr p);
  [DllImport("dbghelp.dll", CharSet = CharSet.Ansi)] static extern bool SymFromAddr(IntPtr p, ulong a, out ulong off, IntPtr info);
  [DllImport("dbghelp.dll")] static extern IntPtr SymFunctionTableAccess64(IntPtr p, ulong a);
  [DllImport("dbghelp.dll")] static extern ulong SymGetModuleBase64(IntPtr p, ulong a);
  delegate IntPtr Table(IntPtr p, ulong a);
  delegate ulong Base(IntPtr p, ulong a);
  [DllImport("dbghelp.dll")] static extern bool StackWalk64(uint machine, IntPtr p, IntPtr t, IntPtr frame, IntPtr ctx, IntPtr read, Table table, Base mod, IntPtr xlate);

  /// One entry per thread, the main thread (the oldest) first: "id name", then its frames from the top.
  public static List<string[]> Of(int pid, int mainFrames, int otherFrames, int holdMs) {
    var result = new List<string[]>();
    if (IntPtr.Size != 8) { result.Add(new[] { "not read: this needs 64-bit PowerShell" }); return result; }
    var process = Process.GetProcessById(pid);
    var modules = new List<ProcessModule>();
    foreach (ProcessModule m in process.Modules) modules.Add(m);
    var threads = new List<ProcessThread>();
    foreach (ProcessThread t in process.Threads) threads.Add(t);
    var born = new Dictionary<int, DateTime>();
    foreach (var t in threads) { try { born[t.Id] = t.StartTime; } catch { born[t.Id] = DateTime.MaxValue; } }
    threads.Sort((a, b) => born[a.Id].CompareTo(born[b.Id]));
    IntPtr h = OpenProcess(PROCESS_ACCESS, false, pid);
    if (h == IntPtr.Zero) { result.Add(new[] { "not read: the process does not open (" + Marshal.GetLastWin32Error() + ")" }); return result; }
    SymSetOptions(SYM_OPTIONS);
    bool symbols = SymInitializeW(h, "", true);
    try {
      if (!symbols) { result.Add(new[] { "not read: dbghelp does not start (" + Marshal.GetLastWin32Error() + ")" }); return result; }
      for (int i = 0; i < threads.Count; i++) result.Add(Walk(h, threads[i].Id, modules, i == 0 ? mainFrames : otherFrames, i == 0 ? holdMs : 0));
    } finally { if (symbols) SymCleanup(h); CloseHandle(h); }
    return result;
  }

  static string[] Walk(IntPtr h, int tid, List<ProcessModule> modules, int max, int holdMs) {
    var lines = new List<string>();
    IntPtr t = OpenThread(THREAD_ACCESS, false, tid);
    if (t == IntPtr.Zero) return new[] { tid + " (gone)" };
    // CONTEXT (x64) is 1232 bytes on a 16-byte boundary; STACKFRAME64 is 264.
    IntPtr raw = Marshal.AllocHGlobal(1232 + 16), frame = Marshal.AllocHGlobal(264);
    IntPtr ctx = new IntPtr((raw.ToInt64() + 15) & ~15L);
    var addresses = new List<ulong>();
    try {
      IntPtr name; string label = "";
      if (GetThreadDescription(t, out name) >= 0) { label = Marshal.PtrToStringUni(name); LocalFree(name); }
      lines.Add((tid + " " + label).Trim());
      for (int i = 0; i < 1232; i++) Marshal.WriteByte(ctx, i, 0);
      for (int i = 0; i < 264; i++) Marshal.WriteByte(frame, i, 0);
      Marshal.WriteInt32(ctx, 0x30, 0x10000B); // CONTEXT_FULL
      IntPtr change;
      try {
        int made = NtCreateThreadStateChange(out change, 0x1F0001, IntPtr.Zero, t, 0);
        if (made < 0) { lines.Add("(not paused: 0x" + made.ToString("x8") + ")"); return lines.ToArray(); }
      } catch (EntryPointNotFoundException) { lines.Add("(not paused: needs Windows 11)"); return lines.ToArray(); }
      try {
        int paused = NtChangeThreadState(change, t, 0, IntPtr.Zero, IntPtr.Zero, 0);
        if (paused < 0) { lines.Add("(not paused: 0x" + paused.ToString("x8") + ")"); return lines.ToArray(); }
        if (holdMs > 0) System.Threading.Thread.Sleep(holdMs);
        if (GetThreadContext(t, ctx)) {
          Set(frame, 0, Marshal.ReadInt64(ctx, 0xF8));  // AddrPC = Rip
          Set(frame, 32, Marshal.ReadInt64(ctx, 0xA0)); // AddrFrame = Rbp
          Set(frame, 48, Marshal.ReadInt64(ctx, 0x98)); // AddrStack = Rsp
          while (addresses.Count < max && StackWalk64(0x8664, h, t, frame, ctx, IntPtr.Zero, SymFunctionTableAccess64, SymGetModuleBase64, IntPtr.Zero)) {
            ulong pc = (ulong)Marshal.ReadInt64(frame, 0);
            if (pc == 0) break;
            addresses.Add(pc);
          }
        }
      } finally { CloseHandle(change); } // the thread runs again
      foreach (ulong a in addresses) lines.Add(Name(h, a, modules)); // after the thread runs again: naming is slow
    } finally { Marshal.FreeHGlobal(raw); Marshal.FreeHGlobal(frame); CloseHandle(t); }
    return lines.ToArray();
  }

  // ADDRESS64 is { u64 offset; u16 segment; u32 mode }; mode 3 is flat. In STACKFRAME64: PC, Return, Frame, Stack.
  static void Set(IntPtr frame, int at, long value) { Marshal.WriteInt64(frame, at, value); Marshal.WriteInt32(frame, at + 12, 3); }

  static string Name(IntPtr h, ulong a, List<ProcessModule> modules) {
    string file = "?"; ulong start = 0;
    foreach (var m in modules) {
      ulong b = (ulong)m.BaseAddress.ToInt64();
      if (a >= b && a < b + (ulong)m.ModuleMemorySize) { file = System.IO.Path.GetFileNameWithoutExtension(m.ModuleName); start = b; break; }
    }
    if (start == 0) return "(generated code)"; // compiled JavaScript has no module; a run of it is printed once
    const int max = 512; ulong off;
    IntPtr info = Marshal.AllocHGlobal(88 + max); // SYMBOL_INFO
    try {
      for (int i = 0; i < 88 + max; i++) Marshal.WriteByte(info, i, 0);
      Marshal.WriteInt32(info, 0, 88); Marshal.WriteInt32(info, 80, max - 1);
      if (SymFromAddr(h, a, out off, info)) return file + "!" + Marshal.PtrToStringAnsi(new IntPtr(info.ToInt64() + 84)) + "+0x" + off.ToString("x");
    } finally { Marshal.FreeHGlobal(info); }
    return file + "+0x" + (a - start).ToString("x");
  }
}
'@
} catch {
  # A mistake in the code above is not "blocked": app-record.test.ts must fail then.
  $noStacks = if ($_.FullyQualifiedErrorId -like 'SOURCE_CODE_ERROR*') { "the code does not compile: $_" } else { "Add-Type is blocked: $_" }
} }

function Get-CpuSeconds([int] $id) {
  try { (Get-Process -Id $id -ErrorAction Stop).TotalProcessorTime.TotalSeconds } catch { $null }
}

# The end of the second that a log file is named after.
function Get-LogTime([string] $stamp) {
  $null = $stamp -match '^(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)(\d\d)$'
  (Get-Date -Year $Matches[1] -Month $Matches[2] -Day $Matches[3] -Hour $Matches[4] -Minute $Matches[5] -Second $Matches[6] -Millisecond 999)
}

foreach ($id in $ProcessId) {
  try {
    $all = @(Get-CimInstance Win32_Process)
    $tree = @($all | Where-Object { [int]$_.ProcessId -eq $id })
    if (-not $tree) { Write-Output "app ${id}: not running"; continue }
    # An electron.exe that ran when the log was named and has this ID now had it then too: it wrote the log.
    if ($StartedBy -and ($tree[0].Name -ne 'electron.exe' -or $tree[0].CreationDate -gt (Get-LogTime $StartedBy))) {
      Write-Output "app ${id}: ended; its ID belongs to another process now, which is left alone"
      continue
    }
    if ($Kill) {
      taskkill.exe /T /F /PID $id | Out-Null
      Write-Output "app ${id}: $(if ($LASTEXITCODE -eq 0) { 'killed' } else { "taskkill failed ($LASTEXITCODE)" })"
      continue
    }
    for ($i = 0; $i -lt $tree.Count; $i++) {
      $parent = $tree[$i]
      # A reused parent id may point at an older, unrelated process: a child is never older than its parent.
      $tree += @($all | Where-Object {
        [int]$_.ParentProcessId -eq [int]$parent.ProcessId -and $_.CreationDate -ge $parent.CreationDate -and $tree.ProcessId -notcontains $_.ProcessId
      })
    }
    $before = @{}; foreach ($p in $tree) { $before[[int]$p.ProcessId] = Get-CpuSeconds $p.ProcessId }
    $from = Get-Date
    Start-Sleep -Milliseconds 1000
    $seconds = ((Get-Date) - $from).TotalSeconds
    Write-Output "app ${id}: its processes, with CPU time in all and in the last second"
    foreach ($p in $tree) {
      # Only these words of a command line are ever printed.
      $what = if ([int]$p.ProcessId -eq $id) { 'main' }
        elseif ($p.CommandLine -match '--utility-sub-type=([\w.]+)') { "utility $($Matches[1])" }
        elseif ($p.CommandLine -match '--type=([\w-]+)') { $Matches[1] }
        elseif ($p.CommandLine -match '-m\s+komadirector\s+(\w+)') { "core $($Matches[1])" }
        else { '' }
      $was = $before[[int]$p.ProcessId]; $now = Get-CpuSeconds $p.ProcessId
      $cpu = if ($null -eq $was -or $null -eq $now) { 'ended' } else { '{0:n1} s, {1:n0} %' -f $now, (100 * ($now - $was) / $seconds) }
      Write-Output ('  {0,7} (parent {1,7}) {2,5:n0} s old  cpu {3,-14} {4} {5}' -f $p.ProcessId, $p.ParentProcessId, ((Get-Date) - $p.CreationDate).TotalSeconds, $cpu, $p.Name, $what)
    }
    if ($noStacks) { Write-Output "app ${id}: stacks not read: $noStacks"; continue }
    $first = $true
    foreach ($thread in [Stacks]::Of($id, 48, 7, $HoldMs)) {
      if ($first) {
        Write-Output "app ${id}: main thread $($thread[0])"
        $last = ''
        $thread | Select-Object -Skip 1 | ForEach-Object { if ($_ -ne $last) { Write-Output "    $_" }; $last = $_ }
        Write-Output "app ${id}: other threads, each from the innermost call"
        $first = $false
      } else {
        Write-Output "  $($thread[0]): $(($thread | Select-Object -Skip 1) -join ' < ')"
      }
    }
  } catch {
    Write-Output "app ${id}: not read: $($_.Exception.Message)"
  }
}

if ($Logs) {
  foreach ($kind in 'shell', 'core') {
    try {
      $newest = Get-ChildItem -LiteralPath $Logs -Filter "$kind-*.log" -File | Sort-Object Name | Select-Object -Last 1
      if (-not $newest) { Write-Output "--- no $kind log"; continue }
      Write-Output "--- $($newest.Name)"
      Get-Content -LiteralPath $newest.FullName -Tail $LogLines -Encoding UTF8 | ForEach-Object { Write-Output $_ }
    } catch {
      Write-Output "--- $kind log not read: $($_.Exception.Message)"
    }
  }
}
exit 0
