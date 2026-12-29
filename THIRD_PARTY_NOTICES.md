# Third-party notices

KomaDirector © 2026 wruwami. All rights reserved ([LICENSE](LICENSE)). Only the standalone examples use the [MIT License](examples/LICENSE). Most dependencies use permissive licences (MIT, BSD, Apache-2.0, ISC). The components below use other licences or terms and are recorded in `docs/plan.md` §8.

## Mediabunny (MPL-2.0)
- Used by: `app/render-webcodecs/` (the `render.webcodecs` render runtime) to write MP4 and WebM files.
- Version: 1.66.5, used unmodified from npm (`mediabunny`).
- Copyright: Vanilagy and contributors.
- Licence: Mozilla Public License 2.0, <https://www.mozilla.org/en-US/MPL/2.0/>. The full text ships in the package (`node_modules/mediabunny/LICENSE`), and `npm run build` copies it next to the bundled page as `app/render-webcodecs/dist/mediabunny.LICENSE.txt`; installers (Phase 8) ship it with `dist/`.
- Source code: <https://github.com/Vanilagy/mediabunny>.
- KomaDirector does not change Mediabunny's files. Any change to them would have to stay under MPL-2.0 and be published as source.

## FFmpeg in Electron (LGPL-2.1-or-later)
- Electron ships Chromium's media library as a dynamically linked `ffmpeg.dll` (Windows), `libffmpeg.so` (Linux) or `libffmpeg.dylib` (macOS). KomaDirector uses it through Chromium's WebCodecs API; it is not changed or rebuilt.
- Licence: GNU Lesser General Public License 2.1 or later, <https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html>. Upstream: <https://ffmpeg.org/> and Chromium's `third_party/ffmpeg`.
- The source code: the exact corresponding FFmpeg source and its build configuration are published beside each binary release of KomaDirector, on the same release page as the installer (`docs/release.md`, "Before every release"). No binary has been released yet.
- Electron's own licence and notices (`LICENSE`, `LICENSES.chromium.html`) ship with every Electron build and installer.
- GPL builds of ffmpeg are never bundled. The planned `render.ffmpeg` plugin uses an ffmpeg that the user installs.

## FFmpeg in OpenCV (LGPL-2.1-or-later)

The built-in plugins use the Windows wheel of `opencv-python-headless`. OpenCV dynamically loads its FFmpeg library (`cv2/opencv_videoio_ffmpeg*.dll`), which can be replaced with a compatible build. The installer includes its licence in `core/licenses/opencv-python-headless/LICENSE-3RD-PARTY.txt`. See the [LGPL](https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html). OpenCV publishes the library as a prebuilt file ([opencv_3rdparty](https://github.com/opencv/opencv_3rdparty), branches under `ffmpeg/`), which is not its source. The exact corresponding FFmpeg source and its build configuration are therefore published beside each binary release of KomaDirector, on the same release page as the installer.

## certifi (MPL-2.0)

- Used by: the core bundle, as a dependency of its HTTP client (Mozilla's list of root certificates).
- Version: 2026.11.20, used unmodified from PyPI (`certifi`).
- Licence: Mozilla Public License 2.0, <https://www.mozilla.org/en-US/MPL/2.0/>. The package's licence text ships in the installer in `core/licenses/certifi/`.
- Source code: <https://github.com/certifi/python-certifi>.

## GCC runtime library in NumPy (GPL-3.0-or-later with the GCC Runtime Library Exception 3.1)

The OpenBLAS library in the `numpy` wheel contains parts of the GCC runtime. The exception allows distributing them in a program under any terms. The texts ship in `core/licenses/numpy/`.

## Microsoft runtime libraries

The Python runtime and the `numpy` wheel include Microsoft Visual C++ runtime files (`vcruntime140*.dll`, `msvcp140*.dll`), and Electron includes `d3dcompiler_47.dll`. They are not open source; they are shipped unmodified under Microsoft's terms for redistributable files.
