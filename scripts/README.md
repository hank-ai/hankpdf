# scripts/

Utility scripts used during development and installation.

## `install_jbig2_windows.ps1`

PowerShell installer that fetches a prebuilt `jbig2.exe` (with all
required DLLs) from the hankpdf GitHub Releases, extracts it to
`%LOCALAPPDATA%\hankpdf\bin`, and adds that directory to the current
user's PATH. Runs without administrator.

Invoke directly from a tagged release (recommended: `main` is mutable):

```powershell
$tag = "jbig2-windows-v0.1.0"
irm "https://github.com/hank-ai/hankpdf/releases/download/$tag/install_jbig2_windows.ps1" | iex
```

Every release also ships an `install_jbig2_windows.ps1.sha256` sidecar
alongside the script itself, so you can verify the script locally
before running `iex` if you want maximum paranoia:

```powershell
Invoke-WebRequest "https://github.com/hank-ai/hankpdf/releases/download/$tag/install_jbig2_windows.ps1" -OutFile installer.ps1
Invoke-WebRequest "https://github.com/hank-ai/hankpdf/releases/download/$tag/install_jbig2_windows.ps1.sha256" -OutFile installer.ps1.sha256
$expected = (Get-Content installer.ps1.sha256) -split '\s+' | Select-Object -First 1
$actual = (Get-FileHash installer.ps1 -Algorithm SHA256).Hash.ToLower()
if ($actual -ne $expected) { throw "installer sha mismatch" }
.\installer.ps1
```

Or offline, with custom install location:

```powershell
.\install_jbig2_windows.ps1 -Destination C:\Tools\hankpdf\bin
```

Or pin to a specific release tag:

```powershell
.\install_jbig2_windows.ps1 -Version jbig2-windows-v0.1.0
```

See the script's embedded `Get-Help` documentation for full parameter
and example coverage.

## `bench_corpus.py`

Benchmark harness for compression. It compresses named sets of PDFs and
prints one markdown table row per set. It measures size, routes, SSIM,
digit OCR match, colour, layer bytes and vector-page loss.

```bash
uv run python scripts/bench_corpus.py --manifest sets.json --label base --out bench/
uv run python scripts/bench_corpus.py --manifest sets.json --label cand --out bench/ \
    --compare bench/base.json --assert "*:ssim_delta>=-0.01"
```

- `--manifest` accepts the local shape (`{"sets": [{"id", "class", "paths", "glob"}]}`)
  or the corpus shape of `tests/corpus/manifest.json`.
- `--sample-pages N` (default 12) compresses a slice of N evenly spaced pages.
  Use `--sample-pages 0` to compress whole files. Then `--ssim-pages N` picks
  the quality pages with the same rule.
- `--opts "k=v,k=v"` changes `CompressOptions` fields. The harness uses the
  field type to read each value.
- `--assert "<set|*>:<metric><op><number>"` checks a metric. The op is `>=` or `<=`.
  A failed assert makes the exit code non-zero.

The last line is `BENCH OK sets=<n> pages=<n>` on success. The harness never
prints an input path or a raw file name. The module docstring defines each
metric.

## `bench_competitors.py`

This module compares hankpdf to other PDF tools. `bench_corpus.py` loads it
when you give `--competitors`. Run the public corpus head to head:

```bash
uv run python scripts/fetch_corpus.py
uv run python scripts/bench_corpus.py --manifest tests/corpus/manifest.json \
    --label public --sample-pages 0 \
    --competitors hankpdf-main,qpdf,ocrmypdf,ghostscript-ebook,ghostscript-screen \
    --out bench/
```

- External comparators run one at a time. OCRmyPDF uses one job. Each tool runs in a
  subprocess with a timeout (`--competitor-timeout`, default 1800 s). The
  harness does not import Ghostscript or OCRmyPDF code.
- Each tool runs in its own session. At the timeout the harness kills the
  whole process group of the tool, so a helper process of the tool does not
  run on.
- `hankpdf-main` is the engine at git ref `main`. The harness builds it
  from `git archive main` in `tests/corpus/_cache/competitors/_env/`. The
  working tree does not change.
- A tool that is not installed gives a `not run: <reason>` row. The run
  continues.
- The harness measures each output on the same pages as hankpdf. It
  records four numbers: `ssim` (luma), `ssim_colour` (the lowest of R, G
  and B), and `tile_min` and `tile_min_colour` (the lowest 50 px tile).
- Byte-identical outputs share one measurement for the same source and
  scored pages. The largest page render determines how many scoring workers
  can run together. A render larger than eight megapixels runs alone at its
  original scoring resolution. The workers exit when that file is scored.
- The harness also compresses each file in the two other hankpdf modes
  (`fast`, `standard`, `safe`). A file with the tag `certified-signature`
  uses `allow_certified_invalidation=true` in each HankPDF run and
  `--invalidate-digital-signatures` in OCRmyPDF. Both process a temporary copy.
- The matched-quality rule compares each competitor output with the
  smallest hankpdf output that reaches its `ssim` and its `ssim_colour`
  (within 0.002). Sizes within 1% are equal. Each file gets `AHEAD`,
  `LEVEL`, `BEHIND`, `UNDERCUT` or `TRADE`. `UNDERCUT` means that a
  competitor output is smaller and lower in quality than the smallest
  hankpdf output that reaches its quality. The module docstring of
  `bench_competitors.py` gives the full rule.
- The summary lines start with `HEAD2HEAD matched quality`. They count
  files over all classes, per class and per competitor. Use
  `--assert "*:h2h_behind<=0"` to fail a run that is behind on a file.
- A file that is `AHEAD` or `LEVEL` only through a mode that passed the
  input through is "by pass-through": the summary lines count it in
  brackets, and `h2h_ahead_worked` does not count it.
- Public fixture outputs stay in `tests/corpus/_cache/competitors/`. The cache key includes the input SHA-256, tool, version and arguments. For a local manifest with `sets`, the harness puts competitor PDFs in a temporary directory and removes them when the run exits.

## Other scripts

- `fetch_corpus.py`: fetch the public test corpus in `tests/corpus/manifest.json`.
  The script checks the SHA-256 of each file before it moves the file into
  the cache. It refuses an entry whose `filename` is not a plain file name
  (a directory part, an absolute path, `.` or `..`) and writes nothing for
  it. A download that passes the `bytes` value of its entry stops, and the
  entry fails.
- `generate_corpus`: generate synthetic test PDFs.
- `make_smoke_fixture.py`: make the minimal smoke-test PDF for Docker CI
  and the local quickstart.
- `measure_ratios.py`: measure compression ratios across a corpus.
- `spike_mrc.py`: experimental MRC layer spike utility.

## Publishing the first Windows jbig2 release

The PowerShell installer resolves the download URL via the GitHub
Releases API. Until a release exists under the `jbig2-windows-v*` tag
pattern, `irm | iex` will fail with a helpful message. To publish the
first release after this branch merges to `main`:

1. Trigger `.github/workflows/windows-jbig2enc.yml` via
   **Actions → Windows jbig2.exe build → Run workflow** (uses the
   workflow's `workflow_dispatch` trigger).
2. Download the `jbig2-windows-x64` artifact from the workflow run
   (a zip containing `jbig2.exe` plus its runtime DLLs, built from
   [agl/jbig2enc](https://github.com/agl/jbig2enc) at the pinned commit
   in the workflow file; it must match `docker/Dockerfile`'s
   `JBIG2ENC_COMMIT`).
3. Create a GitHub Release tagged `jbig2-windows-v0.1.0` and upload
   the zip as a release asset. (The tag name prefix is what makes
   subsequent builds auto-publish on push; see the workflow's
   `push: tags` trigger.)

Subsequent releases can skip the manual upload: push a
`jbig2-windows-v*` tag to `main` and the workflow creates the release
and attaches the zip automatically via `softprops/action-gh-release`.

## `run_capped.py`

This script runs a command with a ceiling on the memory of its whole process
tree. Use it for every heavy measurement on a developer machine.

```bash
uv run python scripts/run_capped.py --max-gb 8 -- uv run python scripts/bench_corpus.py ...
```

- The command runs in its own session. The script adds up the memory
  footprint of every process in that session once at the start and then
  once each second (`--interval`).
- When the sum passes the ceiling, the script sends SIGKILL to each process
  that it measures, and to no other process. It checks that each one is
  gone, prints one `CAPPED` line and exits with code 137. If a process is
  still alive, the line gives its pid.
- Otherwise it exits with the exit code of the command and prints the peak.
- The peak is a 1 Hz sample, so a short spike between two samples does not
  show. The script also reads the largest resident size of a reaped child
  and prints the larger of the two values.
- When the script gets SIGTERM or SIGHUP (a job runner timeout, a closed
  terminal, `timeout`), it stops each process of the session: SIGTERM
  first, then SIGKILL after 2 s. It exits with code 128 plus the signal
  number (143 for SIGTERM, 129 for SIGHUP).
- If the command exits and a process of its session still runs, the script
  prints a `WARNING` line with the pid. That process has no ceiling.
- On macOS the footprint is the physical footprint of the kernel (resident,
  compressed and swapped memory). Resident size falls when the system starts
  to swap, so it does not show the growth.

## `make_variant_fixtures.py`

This script builds one PDF for each page structure in the catalog of
`hankpdf/engine/variants.py`, and the image that each page must show. The
real composer and assembly functions build each PDF. The reader matrix test
can render and score the generated structures.

```bash
uv run python scripts/run_capped.py --max-gb 4 -- \
    uv run python scripts/make_variant_fixtures.py --matrix
```

- The default output directory is `tests/corpus/_generated/variants/`.
  Git ignores it.
- `--matrix` renders each PDF with pdfium and with macOS Quartz, and writes
  the SSIM values and the renderer versions to `matrix.json`.
- Quartz renders through PDFKit for every page. It also renders through
  `sips` for a page without `/Rotate` and without a crop box: `sips` does
  not apply the page transform.
- The in-place family is different. The script gives a generated input page
  to `compress()`, and the engine keeps the page and writes new image
  streams. The script then checks the stream form that the engine wrote.
  The expected image is the pdfium render of the input page at 72 DPI.
  The family has the JPEG, lossless, Indexed (exact and quantised) and
  JBIG2 forms that the in-place path writes.
- To add a family of page structures, register it with
  `variants.register_family` and add its builder to `BUILDERS` in the script.

## `pdfjs_walk.py`

This script adds pdf.js (the reader of Firefox) to the reader matrix. It
builds the fixtures of `make_variant_fixtures.py`, serves them on the
loopback address with one page, and scores the renders that the page sends
back.

```bash
uv run python scripts/run_capped.py --max-gb 4 -- \
    uv run python scripts/pdfjs_walk.py build --out /tmp/variants
uv run python scripts/pdfjs_walk.py serve --out /tmp/variants
# Open the address that serve prints in a browser. Wait for the title "walk done".
uv run python scripts/run_capped.py --max-gb 4 -- \
    uv run python scripts/pdfjs_walk.py score --out /tmp/variants
```

- `serve` prints the page address with a token for the run in the fragment:
  `http://127.0.0.1:8765/walk.html#token=<token>`. Open that address. The
  token is new each time `serve` starts. The page sends the token in the
  `X-Walk-Token` header of each POST. Without the token the page stops with
  the state `error`.
- The server refuses a POST without the token, or with an `Origin` that is
  not its own (403). It refuses each request whose `Host` is not
  `127.0.0.1:<port>` or `localhost:<port>` (400). Thus another page in the
  same browser cannot change the result or the renders.
- The page loads the pdf.js library from `https://mozilla.github.io/pdf.js/build`.
  The page and the server accept only a build of `ALLOWED_BUILDS` in the
  script. To test another build, add it to `ALLOWED_BUILDS`, then add
  `?build=<url>` before the fragment of the page address.
- The server sends only the files of its manifest and accepts only the
  renders of those files, at the size of the fixture. The fixtures are
  generated images.
- `score` reads the PNG header of each render before it decodes the render.
  It prints only fixed text, numbers, and version text without control
  characters.
- `score` prints one `PDFJS` line for each variant. It exits 0 only when
  each variant passes, the page proved that it records warnings, and no
  warning or error was recorded.
- The result is in `docs/KNOWLEDGE.md` section 3.4.

## `local-ci.sh`

This script runs the hosted CI pipeline (`.github/workflows/ci.yml`) on a
developer machine, step for step. Run it before you push a batch of work.

```bash
bash scripts/local-ci.sh --lint-only   # lint, workflow audit, version check
bash scripts/local-ci.sh               # every step
```

- The script prints one `PASS` or `FAIL` line for each step. It stops at the
  first step that fails. The exit code is 0 only when every step passed.
- The full output of each step is in `.local-ci/` (change it with
  `LOCAL_CI_LOG_DIR`). Git ignores that directory.
- The test steps run through `run_capped.py` with a ceiling of
  `LOCAL_CI_MAX_GB` (default 10). Do not run other heavy work at the same
  time.
- The Linux step needs Docker. It tests the committed tree (`git archive
  HEAD`), not the working tree. `--no-linux` leaves it out.
- `--no-integration` leaves out `tests/integration`. Hosted CI does not run
  that directory.
- The script needs `zizmor` and `actionlint` on the `PATH`.
- The script cannot run the Windows job. Only hosted CI runs it.
