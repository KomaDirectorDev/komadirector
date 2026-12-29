# Installers, signing and auto-update

- **Windows (`x64`):** NSIS installer (`KomaDirector-<version>-win-x64-setup.exe`) with an embedded Python 3.12 core sidecar bundle. Unsigned builds can be produced and smoke-tested locally or via `.github/workflows/release.yml`. No signed binary has been released yet.
- **macOS (`arm64`):** Target platform without a working installer yet. A macOS core bundle script (`core/packaging/build-bundle.sh`) has not been implemented, and macOS cannot be selected in `.github/workflows/release.yml`. Intel Macs (`x64`) are out of scope.

## What is built (Windows)

| System | Target | Architecture | Signing | Output |
|---|---|---|---|---|
| Windows 10/11 | NSIS installer (`KomaDirector-<version>-win-x64-setup.exe`) | x64 | Authenticode (`.pfx` certificate or Azure Trusted Signing) on `main` in the protected `release` environment; unsigned otherwise | `build/installer/out/` |

- The app is staged in `build/installer/app` with the repository layout (`shell-electron/dist`, `ui/dist`, `render-webcodecs/dist`) and packed into `app.asar`. It has no `node_modules`: esbuild bundles main and preload, Vite bundles the UI.
- The `render.webcodecs` runtime ships unpacked (`resources/app.asar.unpacked/render-webcodecs/`), so the core can check it exists. Electron fuses restrict loading to `app.asar`, so `shell-electron/dist/entry.cjs` runs the renderer when the core's render plugin launches the executable with the renderer's path as its first argument; the shell passes both paths via `KOMADIRECTOR_WEBCODECS_ELECTRON` and `KOMADIRECTOR_WEBCODECS_ENTRY`.
- The core sidecar bundle ships as `resources/core` (outside `app.asar`), using a relocatable `python-build-standalone` CPython 3.12 runtime with precompiled `.pyc` files and hash-pinned runtime wheels. A packaged app always starts it (`chooseCore` in `app/shell-electron/src/core.ts`).
- Electron fuses: no `ELECTRON_RUN_AS_NODE`, no `NODE_OPTIONS`, no `--inspect`, asar integrity checked, app loaded only from `app.asar`, cookie encryption enabled.
- Windows installs per user by default (no administrator rights), lets the user choose the folder or all users, and the uninstaller keeps user data (projects, settings, plugin environments).
- Licence material in `resources/`: `LICENSE` (all rights reserved; `examples/` MIT; third-party notices preserved), `THIRD_PARTY_NOTICES.md` (generated every build: runtime npm packages with licence texts, the LGPL notices for Electron's dynamically linked FFmpeg and for OpenCV's bundled FFmpeg library stating that corresponding source is published beside the release), `electron/LICENSE`, `electron/LICENSES.chromium.html`, and `core/licenses/INVENTORY.md`. The build fails if an npm runtime dependency has an unapproved licence (`app/shell-electron/installer/notices.ts`). No model weights and no GPL programs are included.

## Before every release: the FFmpeg source

**No binary release is published without this step.** Every binary release contains two LGPL builds of FFmpeg, and the notices in the installer state that the exact corresponding source is published beside the release. Before publishing any binary release:

1. **Electron's FFmpeg** (`ffmpeg.dll`): read the Chromium version of the shipped Electron (`process.versions.chrome`) and pack the revision of `chromium/third_party/ffmpeg` named in its `DEPS`, together with Electron's FFmpeg patches (`patches/ffmpeg`, if any) and the build configuration.
2. **OpenCV's FFmpeg** (`cv2/opencv_videoio_ffmpeg*.dll` in the `opencv-python-headless` wheel pinned by `core/uv.lock`): find the OpenCV version of the wheel, the `opencv_3rdparty` commit named in `3rdparty/ffmpeg/ffmpeg.cmake`, and pack the FFmpeg source of that version, the sources of libraries linked into it, and the build scripts and configuration. Prebuilt files alone are not the source.
3. Verify both archives match the shipped binaries (versions and hashes).
4. Attach both source archives to the same release as the installers, with a text file listing versions, commits, and SHA-256 digests, and keep them available as long as the installers can be downloaded.
5. Publish the release only after both source archives are attached and verified.

This step is performed manually; `release.yml` does not automate it.

## Setting up connections in the installed app

No environment variable is needed to start using the app. Open Settings (the gear button in the top bar, the app menu's "Settings…", or Ctrl+, / Cmd+,) and select Connections:

- **Gemini:** paste the API key under Gemini. It is encrypted with the OS credential store (Windows DPAPI, macOS Keychain) and stored locally, never displayed again. "Check connection" tests it against the Gemini plugin.
- **ComfyUI:** enter the server URL (default `http://127.0.0.1:8188`), optional token, and workflow-pack folder. Changing the folder offers a "Restart core" button.
- **Agents:** built-in ACP presets require a working agent executable or Node/`npx`, network/service access, and whatever login the agent requires. A custom agent command runs a local program and asks for confirmation before saving.
- **Default plugins:** choose the default plugin per role ("Auto" keeps the built-in order; workspace selection still wins).
- **Precedence:** environment variables (`GEMINI_API_KEY`, `KOMADIRECTOR_COMFYUI_URL`, `KOMADIRECTOR_COMFYUI_TOKEN`, `KOMADIRECTOR_COMFYUI_PACKS_DIR`, `KOMADIRECTOR_ACP_AGENT_COMMAND`) override saved values and lock the field.
- **When encryption is unavailable:** key and token fields are disabled; secrets are never written in plain text.

## Building locally

Windows (PowerShell, from the repository root; Node 24.15+; no Python required for the bundle build):

```powershell
cd app; npm ci; node node_modules/electron/install.js; cd ..
core/packaging/build-bundle.ps1                                          # -> build/core-bundle/komadirector-core
npm run package -w @komadirector/shell-electron --prefix app             # NSIS installer
npm run package -w @komadirector/shell-electron --prefix app -- --dir    # unpacked app only
node app/shell-electron/scripts/smoke-installed.mts "build/installer/out/win-unpacked/KomaDirector.exe"
```

`KOMADIRECTOR_CORE_BUNDLE` points packaging at an existing bundle. The smoke test launches the app off screen without focus (`KOMADIRECTOR_TEST=1`) with a temporary profile and verifies that the UI loads from `komadirector://ui`, the bundled core reports `ready`, and `render.webcodecs`, `segment.opencv`, `preprocess.bubbles-heuristic`, and `prompt.template` are healthy.

In CI (`ci.yml`), the Windows unpacked app smoke test runs with `--compositing=cpu` (Chromium's `--disable-gpu-compositing`, `#17`) on nightly (public) runs and manual runs with `installer: true`. In `release.yml` and local smoke runs, the app starts with default GPU compositing.

## Signing and protected environment policy

`.github/workflows/release.yml` is manual (`workflow_dispatch`) only and uploads installers as workflow artifacts without publishing releases automatically:

- **Unsigned builds (`require_signing: false`, `update_feed: false`):** run in `windows-unsigned` with no access to signing secrets.
- **Signed builds (`require_signing: true` or `update_feed: true`):** run in `windows-signed`, which requires **`refs/heads/main`** and the protected GitHub **`release`** environment (configure deployment branch protection for `main` only and required reviewers on the `release` environment before adding signing secrets). Triggering a signed build from any other ref fails explicitly via `reject-invalid-signed`. `KOMADIRECTOR_REQUIRE_SIGNING=1` fails the build if signing credentials are missing. Secrets are never written into config files or logs (`installer/config.ts`, tested).

### Windows signing credentials (configure in the `release` environment)

| Secret / variable | Meaning |
|---|---|
| `WIN_CSC_LINK` (secret) | Code-signing `.pfx` certificate (base64-encoded) |
| `WIN_CSC_KEY_PASSWORD` (secret) | Certificate password |
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET` (secrets) | Azure Trusted Signing Entra ID app with the "Trusted Signing Certificate Profile Signer" role |
| `AZURE_SIGN_ENDPOINT`, `AZURE_SIGN_ACCOUNT`, `AZURE_SIGN_PROFILE`, `AZURE_SIGN_PUBLISHER` (variables) | Trusted Signing endpoint URL, account name, certificate profile name, and exact publisher name |

Signed binaries include `KomaDirector.exe`, the installer/uninstaller, and every `.exe`, `.dll`, and `.pyd` in the app and core bundle. Bundle identifier: `io.github.komadirectordev.komadirector` (`APP_ID` in `app/shell-electron/installer/config.ts`).

## Auto-update (`#2`)

Installed release builds check GitHub Releases in `KomaDirectorDev/komadirector-releases` (`UPDATE_RELEASES` in `app/shell-electron/installer/config.ts`). `release.yml` with `update_feed: true` builds signed installers and `latest.yml`; `package.mts --release` refuses unsigned builds, non-stable versions, or a Windows `app-update.yml` without `publisherName`. The app checks on launch (unless disabled), downloads only when requested, and restarts only when the core accepts an idle shutdown (`shutdown-if-idle`) and no project change is unsaved.

Public release-repository verification is tracked in `#2` (no signed release exists yet).

### Local update test (Windows, unsigned)

`app/shell-electron/scripts/update-local-test.mts` tests multi-hop updates (`N -> N+1 -> N+2`) against a local loopback feed (`127.0.0.1`) using a separate test product (`KomaDirector Update Test`, app ID `io.github.komadirectordev.komadirector.updatetest`):

```powershell
core/packaging/build-bundle.ps1
npm run test:update-local -w @komadirector/shell-electron --prefix app
npm run test:update-local -w @komadirector/shell-electron --prefix app -- --hops=1
```

Loopback feeds are accepted only when `KOMADIRECTOR_TEST=1`; release builds use only the configured GitHub release feed (`app/shell-electron/src/update-feed.ts`). The test installs silently into a temporary folder, exercises `update.check`, `update.download`, and `update.apply`, verifies the restarted executable version and `--update-shutdown` handshake, then uninstalls and verifies no registry entries or real KomaDirector folders were left behind.
