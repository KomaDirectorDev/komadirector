<#
.SYNOPSIS
Builds the core sidecar bundle for Windows x64: an embedded Python runtime with the core and
the bundled plugins installed, so the core runs on a machine without Python.

.DESCRIPTION
The bundle is a relocatable python-build-standalone CPython (pinned below by release and SHA-256)
with the core's locked runtime dependencies (hash-pinned from core/uv.lock, wheels only), the core
in its own folder `core-lib` (on sys.path through a .pth file, so a process plugin's PYTHONPATH
gets the core and nothing else), and the plugins named by -Plugins. pip is removed from the bundle
afterwards; `ensurepip` stays so the bundle can create plugin environments
(`python -m komadirector plugins install`). All modules are precompiled (unchecked-hash .pyc), so a
read-only install folder never needs a write.

The shell starts it as `<bundle>\python.exe -I -m komadirector serve ...` (app/shell-electron,
`bundledCore`). See core/AGENTS.md ("Bundle") for the layout and rationale.

Requires: Windows 10 or later (tar.exe), network access to GitHub and PyPI on the first build.
Needs no Python on the build machine: the runtime it downloads builds everything. Never uses uv.

.PARAMETER Out
Output folder. The bundle is written to <Out>\komadirector-core. Default: <repo>\build\core-bundle.

.PARAMETER Plugins
Plugin folders under plugins/ to bundle, comma-separated. Default: gemini,comfyui,webcodecs,builtin
(webcodecs renders with the app's own Electron; builtin brings numpy and
opencv-python-headless, locked in uv.lock like the core's dependencies). Other plugins with their
own dependencies (model plugins) are installed outside the bundle. Pass '' for none.

.PARAMETER Cache
Download and pip cache. Default: %LOCALAPPDATA%\komadirector-build.
#>
[CmdletBinding()]
param(
  [string]$Out = '',
  [string[]]$Plugins = @('gemini', 'comfyui', 'webcodecs', 'builtin'),
  [string]$Cache = ''
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# python-build-standalone, CPython 3.12 (the core's version), install_only_stripped for Windows x64.
$Runtime = @{
  Release = '20261124'
  Python  = '3.12.16'
  Asset   = 'cpython-3.12.16+20261124-x86_64-pc-windows-msvc-install_only_stripped.tar.gz'
  Sha256  = '96694b50dcfde13d56e40346ddaa552a9cd650290e9b933cecf83c1d82226960'
}

$coreDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$repoDir = (Resolve-Path (Join-Path $coreDir '..')).Path
if (-not $Out) { $Out = Join-Path $repoDir 'build\core-bundle' }
if (-not $Cache) { $Cache = Join-Path $env:LOCALAPPDATA 'komadirector-build' }
# `-File` passes "a,b" as one string.
$Plugins = @($Plugins | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
foreach ($p in $Plugins) {
  if (-not (Test-Path -LiteralPath (Join-Path $repoDir "plugins\$p\pyproject.toml"))) { throw "no plugin folder plugins\$p" }
}

function Invoke-Checked([string]$what, [scriptblock]$block) {
  & $block
  if ($LASTEXITCODE -ne 0) { throw "$what failed (exit $LASTEXITCODE)" }
}

# The build must not pick up a Python environment of the machine.
foreach ($name in 'PYTHONPATH', 'PYTHONHOME', 'PYTHONSTARTUP', 'VIRTUAL_ENV', 'PIP_REQUIRE_VIRTUALENV', 'PIP_USER') {
  Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
}
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
$env:PIP_NO_INPUT = '1'
$env:PIP_CACHE_DIR = Join-Path $Cache 'pip'

$started = Get-Date
$Out = [IO.Path]::GetFullPath($Out)
$bundle = Join-Path $Out 'komadirector-core'
$work = Join-Path $Out 'work'
if ((Test-Path -LiteralPath $bundle) -and -not (Test-Path -LiteralPath (Join-Path $bundle 'bundle.json'))) {
  throw "$bundle exists and is not a core bundle; not deleting it"
}
foreach ($dir in $bundle, $work) {
  if (Test-Path -LiteralPath $dir) { Remove-Item -LiteralPath $dir -Recurse -Force }
}
New-Item -ItemType Directory -Force -Path $work, (Join-Path $Cache 'downloads') | Out-Null

# 1. The runtime, downloaded once and checked on every build.
$archive = Join-Path $Cache "downloads\$($Runtime.Asset)"
if (-not (Test-Path -LiteralPath $archive) -or (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $Runtime.Sha256) {
  $url = "https://github.com/astral-sh/python-build-standalone/releases/download/$($Runtime.Release)/$([Uri]::EscapeDataString($Runtime.Asset))"
  Write-Host "Downloading $url"
  Invoke-WebRequest -Uri $url -OutFile "$archive.part" -UseBasicParsing
  Move-Item -LiteralPath "$archive.part" -Destination $archive -Force
}
$hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
if ($hash -ne $Runtime.Sha256) { throw "runtime archive hash mismatch: $hash" }

$extract = Join-Path $work 'extract'
New-Item -ItemType Directory -Path $extract | Out-Null
Invoke-Checked 'tar' { & (Join-Path $env:SystemRoot 'System32\tar.exe') -xzf $archive -C $extract }
Move-Item -LiteralPath (Join-Path $extract 'python') -Destination $bundle
$py = Join-Path $bundle 'python.exe'
$version = (& $py -I -c "import platform; print(platform.python_version())").Trim()
if ($version -ne $Runtime.Python) { throw "unexpected runtime version $version" }

# 2. Leave out what a headless server never uses (Tk, IDLE, turtle, the test suite).
$drop = @('Lib\test', 'Lib\idlelib', 'Lib\tkinter', 'Lib\turtledemo', 'Lib\turtle.py', 'tcl',
  'DLLs\_tkinter.pyd', 'DLLs\tcl86t.dll', 'DLLs\tk86t.dll', 'DLLs\zlib1.dll.tk')
foreach ($rel in $drop) {
  $path = Join-Path $bundle $rel
  if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
}

# 3. Locked runtime dependencies (wheels only, every file checked against its hash).
$pluginPackages = @($Plugins | ForEach-Object { "komadirector-$_" })
$requirements = Join-Path $work 'requirements.txt'
$exportArgs = @((Join-Path $coreDir 'packaging\export_requirements.py'), (Join-Path $coreDir 'uv.lock'), $requirements)
foreach ($p in $pluginPackages) { $exportArgs += @('--plugin', $p) }
Invoke-Checked 'export requirements' { & $py -I @exportArgs }
Invoke-Checked 'install requirements' { & $py -I -m pip install --require-hashes --no-deps --only-binary=:all: -r $requirements }

# 4. Wheels of the core and the bundled plugins, built in a throwaway venv with a pinned backend.
$buildVenv = Join-Path $work 'build-venv'
$wheels = Join-Path $work 'wheels'
Invoke-Checked 'build venv' { & $py -I -m venv $buildVenv }
$bpy = Join-Path $buildVenv 'Scripts\python.exe'
Invoke-Checked 'build backend' { & $bpy -I -m pip install --require-hashes --only-binary=:all: -r (Join-Path $coreDir 'packaging\build-requirements.txt') }
$sources = @($coreDir) + @($Plugins | ForEach-Object { Join-Path $repoDir "plugins\$_" })
Invoke-Checked 'build wheels' { & $bpy -I -m pip wheel --no-build-isolation --no-deps -w $wheels @sources }

# 5. The core goes to core-lib (alone, so it can be put on a plugin process's PYTHONPATH); plugins
#    go to site-packages, where the core discovers them by their entry points.
$coreWheel = Get-ChildItem -LiteralPath $wheels -Filter 'komadirector_core-*.whl' | Select-Object -First 1
Invoke-Checked 'install core' { & $py -I -m pip install --no-deps --no-index --target (Join-Path $bundle 'core-lib') $coreWheel.FullName }
$site = (& $py -I -c "import sysconfig; print(sysconfig.get_path('purelib'))").Trim()
Set-Content -LiteralPath (Join-Path $site 'komadirector-core.pth') -Value '../../core-lib' -Encoding ascii
$pluginWheels = @(Get-ChildItem -LiteralPath $wheels -Filter 'komadirector_*.whl' | Where-Object { $_.Name -notlike 'komadirector_core-*' } | ForEach-Object { $_.FullName })
if ($pluginWheels.Count) {
  Invoke-Checked 'install plugins' { & $py -I -m pip install --no-deps --no-index @pluginWheels }
}
Invoke-Checked 'pip check' { & $py -I -m pip check }

# pywin32 (an MCP dependency on Windows, which uses win32api, win32con, win32job and pywintypes):
# leave out its GUI, COM, demos, tests and help, and adodbapi, which needs COM and is under the LGPL;
# and the console launchers of every package.
$siteDrop = @('pythonwin', 'PyWin32.chm', 'win32com', 'win32comext', 'adodbapi', 'win32\Demos', 'win32\test', 'win32\scripts')
foreach ($rel in $siteDrop) {
  $path = Join-Path $site $rel
  if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
}

# 6. pip leaves the bundle (ensurepip stays for plugin environments); licence inventory and notices.
Invoke-Checked 'remove pip' { & $py -I -m pip uninstall -y -q pip }
Invoke-Checked 'notices' { & $py -I (Join-Path $coreDir 'packaging\notices.py') $bundle }
$runtimeLicences = Join-Path $bundle 'licenses\python'
New-Item -ItemType Directory -Force -Path $runtimeLicences | Out-Null
Get-ChildItem -LiteralPath $bundle -File | Where-Object { $_.Name -match '^(LICENSE|COPYING|NOTICE)' } |
  ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $runtimeLicences }
Copy-Item -LiteralPath (Join-Path $repoDir 'LICENSE') -Destination (Join-Path $bundle 'licenses\komadirector-LICENSE.txt')
Remove-Item -LiteralPath (Join-Path $bundle 'Scripts') -Recurse -Force -ErrorAction SilentlyContinue

# 7. Precompile everything once; unchecked-hash .pyc never go stale by timestamp after a copy.
Get-ChildItem -LiteralPath $bundle -Directory -Recurse -Filter '__pycache__' | Remove-Item -Recurse -Force
Invoke-Checked 'compileall' { & $py -I -m compileall -q -j 0 --invalidation-mode unchecked-hash (Join-Path $bundle 'Lib') (Join-Path $bundle 'core-lib') }

# 8. What was built.
Copy-Item -LiteralPath $requirements -Destination (Join-Path $bundle 'requirements.lock.txt')
$commit = ''
try { $commit = (& git -C $repoDir rev-parse HEAD 2>$null) } catch { }
$info = [ordered]@{
  bundleFormat = 1
  platform     = 'windows-x86_64'
  runtime      = [ordered]@{ source = 'python-build-standalone'; release = $Runtime.Release; python = $Runtime.Python; asset = $Runtime.Asset; sha256 = $Runtime.Sha256 }
  command      = @('python.exe', '-I', '-m', 'komadirector')
  plugins      = $pluginPackages
  commit       = "$commit".Trim()
  built        = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
}
$info | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $bundle 'bundle.json') -Encoding utf8
Remove-Item -LiteralPath $work -Recurse -Force

# 9. Smoke check: the bundle imports the core and its server stack.
$smoke = "import komadirector.api, komadirector.assistant.mcp_server, uvicorn, PIL.Image; import win32api, win32job, pywintypes; print('core ok')"
Invoke-Checked 'smoke check' { & $py -I -c $smoke }
# The bundled plugins import (builtin's numpy and OpenCV are native wheels).
$pluginModules = @($Plugins | ForEach-Object { "komadirector_$_" })
if ($Plugins -contains 'builtin') { $pluginModules += @('numpy', 'cv2') }
if ($pluginModules.Count) {
  Invoke-Checked 'plugin import check' { & $py -I -c "import $($pluginModules -join ', '); print('plugins ok')" }
}
$files = Get-ChildItem -LiteralPath $bundle -Recurse -File
$mib = [math]::Round(($files | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
Write-Host ("Built {0}: {1} MiB, {2} files, in {3:n0} s" -f $bundle, $mib, $files.Count, ((Get-Date) - $started).TotalSeconds)
