# Native Dependencies

HankPDF depends on a handful of native libraries. This doc tracks (a) where each comes from at runtime, (b) how we build / bundle it for tests and CI, and (c) what changes between supported platforms.

User-facing install instructions live in `INSTALL.md`. This doc is for contributors.

## Runtime deps by category

### Bundled via Python wheel (no user action)
These arrive automatically with `pip install hankpdf`:

| Dep | Provider wheel | Notes |
|---|---|---|
| pdfium | `pypdfium2` | bblanchon/pdfium-binaries bundled inside the wheel; weekly upstream cadence |
| libqpdf | `pikepdf` | structural repair and linearization. The source checkout checks this library against the 11.6.3 floor. |
| OpenJPEG | `Pillow` (libjpeg2000 via jpeg2k plugin) | bundled; we don't install OpenJPEG separately |
| libjpeg-turbo | `Pillow` | bundled |
| Leptonica | transitively via Tesseract at runtime, via `opencv-python-headless` for some paths |  |
| zlib | system or `Pillow` | always available |

### User-installed (system package manager)
These must exist in an absolute directory on PATH. HankPDF never runs a program from the current directory or from an empty or relative PATH entry. On Windows it runs only `<name>.exe`:

| Dep | Floor | Reason for floor |
|---|---|---|
| Tesseract | 5.0 | LSTM engine; legacy engine optional. HankPDF starts the `tesseract` program itself (`hankpdf/engine/ocr.py`); the `pytesseract` package is not a run-time dependency |
| qpdf command (v0.4.0 package) | **11.6.3** | The v0.4.0 boot check reads the command on PATH. The source checkout reads the loaded libqpdf instead. |
| jbig2enc | pinned commit (vendored build) | upstream unmaintained; we vendor for reproducibility |

### Optional (detected at run time)
The engine uses these when it finds them, and works without them:

| Dep | Where the engine looks | Without it |
|---|---|---|
| mozjpeg `cjpeg` | On macOS only: `/opt/homebrew/opt/mozjpeg/bin/cjpeg`, `/usr/local/opt/mozjpeg/bin/cjpeg` (Homebrew keg-only). Then `cjpeg` on PATH. A binary counts only when `cjpeg -version` names mozjpeg. | The JPEG layers use Pillow (libjpeg-turbo). |

mozjpeg rules (`hankpdf/engine/codecs/mozjpeg.py`):

- It is never a `pyproject.toml` dependency and the Docker image does not contain it. Its licence is BSD-style (IJG, BSD-3-Clause, zlib).
- Each invocation uses a private temporary directory and a time limit. The engine checks the decoded dimensions, colour, quality and size before accepting the stream.
- On a failure (timeout, exit code, bad output) the layer uses Pillow, and the report gets the warning `page-<n>-mozjpeg-fallback-to-pillow`.
- The output is a baseline Huffman JPEG in YCbCr (`-baseline`; mozjpeg's defaults give trellis quantization and optimized Huffman tables). It is byte-deterministic for one mozjpeg version.
- The Pillow quality option maps to a mozjpeg quality through a measured table (`QUALITY_MAP`). Measure it again with `scripts/bench_encoders.py --calibrate` when the mozjpeg version changes.

### Build from source

The Docker and Windows workflows build jbig2enc from [the upstream source](https://github.com/agl/jbig2enc).
Both use the revision in [versions.json](../.github/versions.json).
The unit tests can run without this binary. Tests that need the binary report a skip if it is missing.

## Platform notes

### Linux
- Debian / Ubuntu: apt packages work for Tesseract + qpdf; jbig2enc we ship via `jbig2enc-tools` if available else vendored build.
- RHEL / Fedora: dnf packages work for Tesseract + qpdf; jbig2enc we always vendor.
- Alpine: glibc-free; not a primary target. Use the `debian-slim` Docker image.

### macOS
- Homebrew provides Tesseract + qpdf. jbig2enc we vendor and build from source.
- Apple Silicon: all our wheels ship arm64 variants.

### Windows
- Chocolatey / Scoop / winget provide Tesseract + qpdf.
- jbig2enc has no reliable Windows package manager source. We ship a prebuilt `jbig2.exe` as a GitHub Release asset; `INSTALL.md` points users to download it.
- Alternatively: tell users to use Docker Desktop. Simpler.

### Docker image
All deps baked in, including jbig2enc from our vendored source. `docker run` requires nothing on the host.

## `--doctor` verification

`hankpdf --doctor` locates every dep at startup and prints:

- Dep name, version, resolution path
- Our floor version (if any)
- PASS / FAIL per dep
- Remediation hint on FAIL

Exits 0 on all-pass; 41 on any floor violation.

## Dependency-upgrade policy

- Critical CVEs (remote code execution in a parser), upgrade ASAP, release patch.
- Non-critical CVEs, upgrade on the next scheduled release.
- Feature / minor upgrades, Dependabot PR; weekly CI corpus run catches rendering-fidelity regressions before merge.
- Major-version bumps (API break), manual review, documented migration.
