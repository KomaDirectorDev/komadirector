# Supported Platforms

This document is the **single source of truth** for supported operating systems, architectures, browser engines, and plugin-specific hardware requirements in KomaDirector. Update this file whenever platform support changes.

Status values: **Supported** · **Target (no installer yet)** · **Unsupported** · **Planned** · **Undecided**.

## Desktop OS and Server

| Platform / Architecture | Status | Basis / Notes |
|---|---|---|
| Windows (`x64`) | Supported | NSIS installer and embedded Python sidecar bundle target `x64`. |
| Windows minimum OS version | Undecided | Minimum Windows version has not been formally decided yet. |
| Windows (`ARM64`) | Undecided | Installers and sidecar bundle currently build `x64` only. |
| macOS (Apple Silicon / `arm64`) | Target (no installer yet) | Target platform for the desktop app; no macOS sidecar bundle or installer exists yet, and macOS cannot be selected in `release.yml`. Apple Silicon benchmark is tracked in `#1`. |
| macOS (Intel / `x64` / `x86_64`) | Unsupported | Explicitly out of scope. |
| macOS minimum OS version | Undecided | Not yet specified; deferred until a macOS installer is built. |
| Linux (CI) | Supported | Hosted CI (`ci.yml`) runs core and app suites on Linux. |
| Linux (self-hosted server, container) | Planned | Same UI and core in a user-managed container; public hosted SaaS is out of scope. |
| Linux (desktop app / installer) | Undecided | No Linux desktop installer exists. |

## Browser Engines

| Platform / Architecture | Status | Basis / Notes |
|---|---|---|
| Chromium | Supported | Electron renderer engine and Playwright UI test target. |
| Safari / WebKit | Supported | Playwright UI test target (`shell-mock`) for macOS and future Tauri compatibility. |
| Other browsers (e.g. Firefox) | Undecided | Not tested in CI; browser matrix for self-hosted server mode is not yet defined. |
| Browser minimum versions | Undecided | Not specified beyond current Playwright-pinned Chromium and WebKit builds. |

## Plugin Hardware Requirements

| Platform / Architecture | Status | Basis / Notes |
|---|---|---|
| `upscale.waifu2x-cunet` (`plugins/waifu2x/`): hardware Vulkan GPU | Supported (required) | Opt-in clip upscaler requires a hardware Vulkan device; reports unavailable without one, and the renderer's own scaling remains the fallback. |
| `upscale.waifu2x-cunet` (`plugins/waifu2x/`): CPU / software Vulkan (e.g. `llvmpipe`) | Unsupported | No CPU path. |
| `render.webcodecs` (`plugins/webcodecs/`): CPU software H.264 / VP9 | Supported | `prefer-software` is the default; `prefer-hardware` is optional and GPU/driver-dependent. |
| `render.ffmpeg` (optional external CLI, Linux server) | Planned | User-installed external `ffmpeg` over a process boundary; never bundled. |
| Local AI / GPU plugins (ComfyUI, future `diffusers` / `motion`): minimum GPU / VRAM | Undecided | External ComfyUI is user-managed; local AI memory and VRAM requirements depend on the chosen models. |
