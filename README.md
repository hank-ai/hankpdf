# HankPDF

HankPDF compresses PDFs locally. It separates ink from photos on scanned pages and can recompress images in place on pages with native text or graphics. Add `--ocr` for a searchable layer or `--verify` to check the result against the source. The compression engine runs offline.

**Status:** v0.4.0 is the latest release; `main` carries unreleased changes (see [CHANGELOG.md](CHANGELOG.md)). The unit tests run on Linux, macOS and Windows CI. Available via PyPI (`pip install hankpdf`), GHCR (`docker pull ghcr.io/hank-ai/hankpdf:0.4.0`), or from the repo (see **Setup** below).

> **v0.2.0 rename note:** the PyPI distribution and import package were renamed from `pdf-smasher` to `hankpdf` so the install name matches the CLI command, GHCR image, and product brand. The legacy `pdf_smasher` import package worked for one cycle and was removed in v0.3.0. The yanked `pdf-smasher 0.1.0` on PyPI continues to install at the exact pin (PEP 592) but bare `pip install pdf-smasher` no longer resolves.

> ## ⚠️ Required: native binaries (`pip install` is NOT enough)
>
> The v0.4.0 release checks the three tools below. A source checkout checks the libqpdf loaded by pikepdf for repair and linearization. Its wheel supplies that library. **`pip install hankpdf` does NOT install them: you have to do it via your system package manager BEFORE the wrapper works**, or use the Docker image which has them baked in.
>
> | Binary | Why | Without it |
> |---|---|---|
> | **Tesseract** | OCR text-layer extraction + verifier | `hankpdf` refuses to run: exit code 17 (`E-ENV-MISSING`) with `tesseract: not found on PATH` |
> | **qpdf CLI** | v0.4.0 startup check | v0.4.0 raises `EnvironmentError`. A source checkout requires libqpdf 11.6.3 or newer inside pikepdf. |
> | **jbig2enc** | text-region encoder for the MRC pipeline | the engine uses lossless Flate for masks |
>
> Install them via your OS package manager (`brew install tesseract qpdf` on macOS, `apt install tesseract-ocr qpdf jbig2enc-tools` on Debian/Ubuntu, `choco install tesseract qpdf` on Windows). Build jbig2enc from source where it isn't packaged: see [docs/INSTALL.md](docs/INSTALL.md) for full per-OS instructions including the Windows `jbig2.exe` installer.
>
> **After install, run `hankpdf --doctor`**: it prints the version of every binary it can find and `NOT FOUND` for any that's missing. Run it before you trust any other output.
>
> **Want zero setup?** Use the Docker image (`docker pull ghcr.io/hank-ai/hankpdf:0.4.0`): Tesseract, qpdf, and jbig2enc are all baked in. See **Setup → Docker** below.

## What it does

Two ways to run the same engine locally:

1. **Python package**: `pip install hankpdf` (gives you the `compress()` API and the `hankpdf` console script) **plus** Tesseract + qpdf + jbig2enc via your system package manager. See the loud callout above and [docs/INSTALL.md](docs/INSTALL.md) for one-line per-OS install instructions.
2. **Docker image**: `ghcr.io/hank-ai/hankpdf:latest`. All native deps baked in; zero host setup. Ideal for CI/CD, SFTP upload wrappers, batch jobs, and any environment where installing Tesseract on the host is inconvenient.

**Not a service, not a GUI, not a signed installer.** HankPDF is a command-line tool. It runs entirely on the user's machine, never uploads PDFs anywhere, never phones home, writes no analytics, stores no persistent state beyond what the user asks (the output PDF and a small `{output_stem}_correlation.json` sidecar next to it).

## What makes it different

- **Permissive license throughout**: no AGPL, no commercial SDK dependency. Built entirely on Apache-2.0 / BSD / MPL-2.0 components. We can ship, modify, and redistribute freely.
- **Content-preservation checks**: every JPEG that the engine writes into a page must hold per-image SSIM floors against its source, and a page that does not get smaller stays as it was. With `--verify`, every output is also gated by an OCR-text diff, tile-level SSIM and a structural audit, and a drifting output is refused rather than written. The verifier is off by default because it is slow.
- **Document structure**: the engine preserves supported links, annotations and bookmarks and reports removed structures. Signed inputs require an explicit choice.
- **Per-page choices**: scanned pages, native text and already compressed images have different trade-offs. The default ratio floor is 1.5. Check the output size, page strategy and verification status in the JSON report. See [the measurement method](docs/PERFORMANCE.md).

> Existing searchable text is retained where possible. Use `--ocr` to recognize missing or poor-quality text, `--re-ocr` to regenerate it, or `--strip-text-layer` to produce text-free output. Warnings identify pages where requested text could not be added.

## Output modes

HankPDF produces three output shapes out of the same `hankpdf` command:

**PDF (default):**

```bash
hankpdf in.pdf -o out.pdf
```

**Chunked PDF (for email attachment limits):**

```bash
hankpdf in.pdf -o out.pdf --max-output-mb 25
# writes out_001.pdf, out_002.pdf, ... if the merged output exceeds 25 MB
```

Chunk filenames are zero-padded, 1-indexed, and preserve page order. A single page that's already larger than the cap is emitted alone (you'll see a stderr warning).

> **Scheme change in schema v2:** chunk filenames are now `{base}_{NNN}{ext}` (1-indexed, min 3-digit zero-pad). The previous scheme was `{base}_{idx}{ext}` (0-indexed, unpadded). Automation pinned to `out_0.pdf` should migrate to `out_001.pdf` or glob `out_*.pdf` with a lexical sort.

**Per-page image export (JPEG, PNG, or WebP):**

```bash
hankpdf in.pdf -o page.jpg --pages 1 --image-dpi 150 --jpeg-quality 80
hankpdf in.pdf -o dump.png --image-dpi 200
hankpdf in.pdf -o small.webp --pages 1-5 --webp-quality 70
```

Image export skips the MRC compression pipeline; each requested page is rendered and saved as a standalone image. The output format is inferred from the `-o` extension (or set explicitly via `--output-format`). Use `--pages` to restrict to a subset: without it, every page is exported.

## Modes and options

`--mode` picks a set of defaults. An explicit option wins over its mode default in every mode.

| Mode | Render DPI (cap) | Background | In-place image floor (mean SSIM) | Use it for |
|---|---|---|---|---|
| `fast` | 200 | 100 DPI, 4:2:0 chroma, always JPEG | 0.975 | speed: a lower render DPI |
| `standard` (default) | 300 | 100 DPI, 4:2:0 chroma | 0.985 | most scans |
| `safe` | 300 | 150 DPI, 4:4:4 chroma, no coarse background | 0.99 | fine coloured detail, stricter verifier floors |

The full table, with every floor, is in [docs/SPEC.md](docs/SPEC.md) section 1.3. `hankpdf --help` lists every flag, and [docs/SPEC.md](docs/SPEC.md) section 2.1 explains each one, with its default.

## Passthrough on low compressibility

By default HankPDF returns the input **unchanged** if the achieved ratio
is below **1.5×**: producing an output larger than the input serves
no one. The report then has `status="passed_through"`, `exit_code` 2 and
the warning code `passthrough-ratio-floor`; `report.output_sha256`
equals `report.input_sha256` and the verifier is marked `"skipped"` with
fail-closed sentinels so downstream gates can't mistake passthrough for
a clean verified run. Known defect: the CLI process exits 0, not 2, on a
passthrough (docs/SPEC.md section 2.2). Read `status` in the
`--report json` output to detect it.

Overrides:

```bash
hankpdf in.pdf -o out.pdf --min-ratio 1.0   # keep any output that is smaller than the input
hankpdf in.pdf -o out.pdf --min-ratio 0     # disable the floor entirely
hankpdf in.pdf -o out.pdf --min-input-mb 5  # also passthrough if input < 5 MB
```

`--min-input-mb` can skip compression below a chosen input size; it emits
warning code `passthrough-min-input-mb`.

The engine uses the page's image fraction and native marks to choose whether to recompress images in place or rebuild a scan. The default image fraction threshold is 0.30. A page with no suitable smaller candidate can keep its original content. Use the report's page strategies and warnings to distinguish these outcomes. See [the page selection rules](docs/ARCHITECTURE.md).

The additional page similarity threshold applies during verification. With `--verify`, an
image-only page whose rebuilt (MRC) page has a verifier SSIM below 0.92
takes the in-place result, or stays unchanged. Without `--verify` (the
default), there is no page quality floor. See [the page selection rules](docs/ARCHITECTURE.md).

## JPEG encoder (optional mozjpeg)

The JPEG image layers use Pillow's encoder. When the optional mozjpeg
binary is installed (`brew install mozjpeg`), HankPDF also tries mozjpeg
on each layer and keeps its stream only when it is smaller at the same
quality (luma and colour SSIM). See [the codec reference](docs/KNOWLEDGE.md).

Use Pillow explicitly to keep encoder selection consistent across runs:

```bash
hankpdf in.pdf -o out.pdf --jpeg-encoder pillow
```

`report.jpeg_layer_encoders` counts the JPEG layers of the output by
encoder (`{"pillow": n, "mozjpeg": m}`), and
`report.build_info.mozjpeg_version` names the mozjpeg version of a run
that looked for it.

## In-place image tuning

The in-place path keeps the content stream of a page and recompresses its
images. A lossless chart, screenshot or logo can become an Indexed
(palette) image: exactly, when it has at most 256 colours, or quantised
under the same quality guard as JPEG. Two options set how far it goes. Each default comes from `--mode`;
an explicit value wins in every mode.

Use standard mode to keep native text and graphics editable during ordinary compression.
With the default minimum ratio of 1.5, fast mode can convert native pages to images.
Use `--mode fast --min-ratio 1.0` to keep visible native text and graphics in fast mode.
Options that force a page rebuild override this behavior.
See the [size, quality and editability measurements](docs/PERFORMANCE.md).

```bash
hankpdf in.pdf -o out.pdf --inplace-target-dpi 150     # downsample images placed above 225 DPI to 150 DPI
hankpdf in.pdf -o out.pdf --inplace-ssim-floor 0.97    # accept more JPEG loss per image
```

- `--inplace-target-dpi` (50 to 600; default 200): the resolution that a
  downsampled image gets. An image is downsampled when it is placed above
  1.5 x this value.
- `--inplace-ssim-floor` (above 0.5, at most 1.0; default 0.975 in fast,
  0.985 in standard, 0.99 in safe): the per-image quality floor, the
  greyscale mean SSIM of a re-encoded image against its source at the size
  of the result. Two more floors guard each image and stay at the mode's
  values: the worst 32 x 32 tile of the luma, and the worst tile of the
  worst colour channel, so local damage and colour damage are caught.

## Setup

### Install via Claude Code / Codex / any coding agent (easiest, no clone needed)

The fastest path on a fresh machine: Windows, macOS, or Linux. **You don't need to clone the repo.** Open Claude Code (or Cursor, Codex, Copilot, Aider, any agent that can run shell commands) in any directory and paste the entire prompt below as your first message. The agent will detect your OS, install Python 3.14 and the three native binaries HankPDF needs, set up an isolated environment, install `hankpdf` from PyPI, and verify the install: stopping to ask you for input only when it genuinely needs to (sudo password, GitHub auth, WSL activation).

````
You are installing the `hankpdf` PDF compression CLI on this machine. End state: I can open a terminal and run `hankpdf in.pdf -o out.pdf` against any PDF on disk and get a smaller, searchable PDF out. Detect my OS first, then install everything `hankpdf` needs from scratch. Read https://github.com/hank-ai/hankpdf/blob/main/docs/INSTALL.md and https://github.com/hank-ai/hankpdf/blob/main/README.md for the canonical per-OS instructions; the steps below are the high-level plan.

## Steps

1. **Detect my OS and Python version.** Note whether I'm on macOS (Intel vs Apple Silicon), Linux (which distro), or Windows (native vs WSL2). Print a one-line summary so I know what you saw.

2. **Install Python 3.14.** `hankpdf` requires Python 3.14+ exactly: it uses PEP 758 syntax that does not parse on 3.13 or earlier. Use the OS package manager:
   - macOS: `brew install python@3.14`
   - Debian/Ubuntu 24.04+: `sudo apt install -y python3.14 python3.14-venv python3.14-dev`. On Ubuntu 22.04, use the deadsnakes PPA. Ask before adding a third-party PPA.
   - Fedora/RHEL: `sudo dnf install -y python3.14 python3.14-devel`
   - Arch: `sudo pacman -S python` (Arch ships current Python; verify it's 3.14)
   - Windows: `winget install Python.Python.3.14`

   If 3.14 is unavailable on the package manager (some older LTS distros), fall back to uv's managed Python: `uv python install 3.14`. Don't compile from source unless I explicitly ask.

3. **Install uv** (the Python package manager that owns the venv): https://docs.astral.sh/uv/getting-started/installation/. One-liner per OS:
   - POSIX: `curl -LsSf https://astral.sh/uv/install.sh | sh`
   - Windows PowerShell: `irm https://astral.sh/uv/install.ps1 | iex`

4. **Install the native binaries** `hankpdf` shells out to. Without these, `pip install hankpdf` succeeds but `hankpdf` fails at runtime:
   - **tesseract**: OCR text-layer extraction + verifier. Without it, `hankpdf` refuses to run: it exits with code 17 (`E-ENV-MISSING`) and the line `tesseract: not found on PATH`. HankPDF starts the `tesseract` program itself; it does not need the `pytesseract` package.
   - **qpdf**: the v0.4.0 release checks the command on PATH. A checkout checks the version of libqpdf supplied by pikepdf.
   - **jbig2enc**: text-region encoder. Without it, text-only compression drops from ~50× to ~6× (flate fallback). Searchable PDFs still produced; not a hard dependency, but worth installing.

   Per-OS:
   - **macOS**: `brew install tesseract qpdf`. jbig2enc isn't in brew: clone, autogen, configure, make, sudo make install per `docs/INSTALL.md`. Ask me before `sudo make install` if you'd rather install to a user-prefix.
   - **Debian/Ubuntu**: `sudo apt install -y tesseract-ocr libtesseract-dev qpdf jbig2enc-tools`.
   - **Fedora/RHEL**: `sudo dnf install -y tesseract qpdf leptonica-devel`. jbig2enc still needs source build.
   - **Arch**: `sudo pacman -S tesseract qpdf jbig2enc`.
   - **Windows native**: `choco install tesseract qpdf -y` (Chocolatey). jbig2.exe is a separate prebuilt installer:
     ```powershell
     $tag = "jbig2-windows-v0.1.0"
     irm "https://github.com/hank-ai/hankpdf/releases/download/$tag/install_jbig2_windows.ps1" | iex
     ```
   - **Windows WSL2**: treat as Debian/Ubuntu inside the WSL distro.

5. **Create an isolated environment for hankpdf** so it doesn't tangle with the system Python:
   ```bash
   uv venv ~/.hankpdf-env --python 3.14    # POSIX
   # Windows PowerShell: uv venv $HOME\.hankpdf-env --python 3.14
   ```

   Activate it:
   ```bash
   source ~/.hankpdf-env/bin/activate         # POSIX
   . $HOME\.hankpdf-env\Scripts\Activate.ps1  # Windows PowerShell
   ```

6. **Install `hankpdf` from PyPI**:
   ```bash
   uv pip install hankpdf
   ```

7. **Verify the install end-to-end.** This is the success criterion:
   ```bash
   hankpdf --version
   # must print "hankpdf 0.2.0 ..." or higher

   hankpdf --doctor
   # must NOT print "NOT FOUND" for tesseract or qpdf.
   # "jbig2enc NOT FOUND" is acceptable but degrades text-only compression.
   ```

   If `--doctor` shows any required binary as `NOT FOUND`, that's a failure: go back to step 4 and fix.

## Rules of engagement

- If a step needs my **sudo password**, **GitHub auth**, or **WSL activation**, STOP and ask me before continuing.
- Don't compile Python from source unless I explicitly ask.
- Don't `sudo` outside the documented `apt`/`dnf`/`pacman`/`make install` cases above.
- Don't skip the `--doctor` verification. The console output is the success criterion; if it shows NOT FOUND for any required binary, fix that before declaring done.
- After success, print a one-screen summary: which Python version (`python --version`), which native deps with their version numbers (the output of `hankpdf --doctor`), the activated venv path (`echo $VIRTUAL_ENV`), and how to reactivate it next time (`source ~/.hankpdf-env/bin/activate` or the Windows equivalent).
- If anything fails that you can't fix without my input, tell me what went wrong and what I need to do: don't silently continue.

## Optional smoke test

If I have any PDF on disk, run a smoke compression to confirm the whole pipeline works:
```bash
hankpdf <my-pdf> -o /tmp/hankpdf-smoke.pdf
```
Expected: exits 0, prints an `ok ... ratio N.NNx` line on stdout, writes a valid PDF to `/tmp/hankpdf-smoke.pdf`. If `--min-ratio 1.5` (the default) refuses because my PDF was already efficient, that's also a successful run: the engine correctly chose passthrough. Just confirm `hankpdf --doctor` is green.

When done, tell me the activated venv path and the reactivation command so I can come back to it tomorrow.
````

Time: ~5–15 minutes depending on network and whether jbig2enc needs building from source.

### Hand this repo to Claude Code / Codex / any coding agent (for development)

If you've already cloned the repo and want to **develop on it** (run the test suite, contribute), open the cloned directory in an agent and paste this prompt instead:

> Read `README.md` and `docs/INSTALL.md`. Detect my operating system. Install every native dependency HankPDF needs (Python 3.14, uv, Tesseract, qpdf, jbig2enc), clone any missing binaries, run `uv sync --all-extras`, then run `uv run pytest -q` and report the result. If any step needs my input (sudo password, GitHub auth, WSL activation), stop and tell me.

The agent reads the OS-specific blocks below, runs the commands, reports test output.

### Docker (any OS)

Zero host setup. Works on macOS, Linux, and Windows with Docker Desktop.

```bash
docker pull ghcr.io/hank-ai/hankpdf:latest

# macOS / Windows (Docker Desktop handles uid mapping):
docker run --rm -v "$PWD:/data" ghcr.io/hank-ai/hankpdf:latest \
    /data/in.pdf -o /data/out.pdf

# Linux (pass -u so the container can write to your bind mount):
docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:/data" \
    ghcr.io/hank-ai/hankpdf:latest \
    /data/in.pdf -o /data/out.pdf
```

**For production use, pin to an immutable tag or digest:**

```bash
# Immutable: a specific release:
docker pull ghcr.io/hank-ai/hankpdf:<version-tag>

# Immutable: a specific commit SHA:
docker pull ghcr.io/hank-ai/hankpdf@sha256:<digest>

# `:latest` is MUTABLE: it floats with every main-branch merge.
# Fine for local dev; never for production batch jobs where you
# want to know exactly what bytes ran.
```

Every pushed image is signed with cosign (keyless, via GitHub OIDC)
and carries a SLSA v1 build-provenance attestation. Verify before
running in production:

```bash
cosign verify ghcr.io/hank-ai/hankpdf:<version-tag> \
    --certificate-identity-regexp 'https://github\.com/hank-ai/(hankpdf|pdf-smasher)/\.github/workflows/docker\.yml@refs/(heads|tags)/.+' \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

See [docker/README.md](docker/README.md) for tag semantics, uid
rationale, and local-build instructions.

### Manual setup: macOS

```bash
# 1. Python 3.14 + uv
brew install python@3.14
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Native deps (tesseract + qpdf via brew; jbig2enc from source)
brew install tesseract qpdf
git clone --depth=1 https://github.com/agl/jbig2enc.git /tmp/jbig2enc
cd /tmp/jbig2enc && ./autogen.sh && ./configure && make && sudo make install

# 3. HankPDF
git clone git@github.com:hank-ai/hankpdf.git
cd hankpdf
uv sync --all-extras
uv run hankpdf --version       # smoke test
uv run pytest -q               # full test suite
```

### Manual setup: Linux (Debian / Ubuntu)

```bash
# 1. Python 3.14 (deadsnakes PPA on Ubuntu <25.04)
sudo add-apt-repository -y ppa:deadsnakes/ppa
sudo apt update
sudo apt install -y python3.14 python3.14-venv python3.14-dev

# 2. uv
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"

# 3. Native deps
sudo apt install -y tesseract-ocr libtesseract-dev qpdf jbig2enc-tools

# 4. HankPDF
git clone git@github.com:hank-ai/hankpdf.git
cd hankpdf
uv sync --all-extras
uv run hankpdf --version
uv run pytest -q
```

(Fedora/RHEL: swap `apt install` for `dnf install -y tesseract qpdf leptonica-devel`; jbig2enc still needs building from source per `docs/INSTALL.md`.)

### Manual setup: Windows

Three paths. **Pick Docker unless you need a native Python install.**

**Option 0: Docker Desktop (easiest for non-developers):**

```powershell
# Install Docker Desktop from docker.com
docker pull ghcr.io/hank-ai/hankpdf:latest
docker run --rm -v "${PWD}:/data" ghcr.io/hank-ai/hankpdf:latest `
    /data/in.pdf -o /data/out.pdf
```

No Python, no native deps, no WSL needed. Works on Windows 10/11
Pro/Enterprise/Home with WSL2 backend enabled. Docker Desktop licensing
is free for personal use, education, and small businesses (<= 250 employees
and < $10M annual revenue). Larger orgs need a Docker Business license or
can install Docker Engine via WSL instead.

**Option A: WSL2 (recommended):** run the Linux instructions above inside WSL Ubuntu. From PowerShell (admin):

```powershell
wsl --install -d Ubuntu-24.04
```

Reboot, then follow the Linux block inside the Ubuntu shell. Your Windows files are at `/mnt/c/Users/<YourUser>/...`.

**Option B: Native Windows (PowerShell):**

```powershell
winget install Python.Python.3.14
choco install tesseract qpdf -y
irm https://astral.sh/uv/install.ps1 | iex

# Install jbig2.exe for full MRC compression (optional; without it the masks fall back to Flate).
# Tagged URL: main is a mutable branch, so we pin to a specific release.
# Replace the tag with whatever "jbig2-windows-v*" tag you want to install.
$tag = "jbig2-windows-v0.1.0"
irm "https://github.com/hank-ai/hankpdf/releases/download/$tag/install_jbig2_windows.ps1" | iex

git clone git@github.com:hank-ai/hankpdf.git
cd hankpdf
uv sync --all-extras
uv run hankpdf --version
uv run pytest -q
```

The jbig2 installer pulls a prebuilt `jbig2.exe` (plus its runtime
DLLs) from the hankpdf GitHub Releases, extracts it to
`%LOCALAPPDATA%\hankpdf\bin`, and registers that directory on your
user PATH. No administrator required. Open a new terminal after the
installer runs so the PATH update is picked up. Source and build
recipe live in `scripts/install_jbig2_windows.ps1` and
`.github/workflows/windows-jbig2enc.yml`.

Without the jbig2 installer, the MRC pipeline stores the 1-bit masks
with Flate (warning `jbig2enc-unavailable-using-flate-fallback`). Text
pages then compress much less (about 6× instead of about 50×), but every
other feature works identically.

### Put `hankpdf` on your PATH

After `uv sync` succeeds, you can either keep prefixing with `uv run hankpdf`, or install the console script system-wide:

```bash
uv tool install --from . hankpdf
hankpdf --version
```

### Running tests

```bash
uv run pytest -q                          # every test
uv run pytest tests/unit -v               # unit only
uv run pytest -m integration -v           # integration only
uv run pytest --cov=hankpdf           # with coverage
uv run ruff check hankpdf tests       # lint
uv run mypy hankpdf                   # type check
```

### Troubleshooting

- `hankpdf --doctor`: prints the Python version, the hankpdf version, and every native dep's version + path. If one is missing, that's your install problem.
- `uv run python -c "import hankpdf; print('OK')"`: import smoke test.
- OCR unit tests auto-skip when `tesseract` isn't on PATH. The rest of the suite should pass regardless.
- Still stuck? Open an issue with the `hankpdf --doctor` output attached.

## Documentation

| Doc | Purpose |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Page routing, worker isolation, verification and assembly. |
| [docs/SPEC.md](docs/SPEC.md) | Functional spec: CLI contract, API surface, behaviors, edge-case policies. The *what*. |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | How to compare output size, page quality and processing time. |
| [docs/KNOWLEDGE.md](docs/KNOWLEDGE.md) | Reference material: MRC algorithm, codec trade-offs, license notes, PDF internals, prior-art summaries. The *background*. |
| [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) | Attack surfaces and mitigations: hostile PDFs, the decoders and subprocesses, logs, releases. |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Phased implementation checklist. The *how and when*. |

## License

HankPDF is licensed under **Apache-2.0** ([LICENSE](LICENSE)).

### Commercial use

HankPDF is **cleared for commercial use**. The dependency tree was chosen
specifically to avoid the commercial-licensing blockers common in PDF/OCR
tooling (Ghostscript AGPL, Poppler GPL, ABBYY/Nuance per-seat licensing).

See [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) for the full
dependency audit: every Python package, native binary, and transitive
system library with its SPDX identifier and commercial-use status. That
file is the canonical reference for any licensing question; re-audit
before every release.

Attribution for bundled/runtime third-party code is in [NOTICE](NOTICE).
