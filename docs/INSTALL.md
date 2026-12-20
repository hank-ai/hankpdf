# Install

The host setup below supports the v0.4.0 package and source checkouts. Both use Tesseract 5 and jbig2enc. v0.4.0 also checks the qpdf command. Source installations check the libqpdf version inside pikepdf, which its wheel supplies.

> **Shortcut**: if you don't want to manage host deps, just use the Docker image, everything is baked in. See the Docker section below.

## macOS

```bash
brew install tesseract qpdf
# jbig2enc: build from source (we vendor a pinned commit)
brew install autoconf automake libtool leptonica
git clone --depth=1 https://github.com/agl/jbig2enc.git /tmp/jbig2enc
cd /tmp/jbig2enc && ./autogen.sh && ./configure && make && sudo make install

pip install hankpdf
hankpdf --doctor
```

## Debian / Ubuntu

```bash
sudo apt update
sudo apt install -y tesseract-ocr libtesseract-dev qpdf jbig2enc-tools

pip install hankpdf
hankpdf --doctor
```

## Fedora / RHEL

```bash
sudo dnf install -y tesseract qpdf leptonica-devel
# jbig2enc: build from source (most RPM distros don't package it)
sudo dnf install -y autoconf automake libtool gcc-c++ make
git clone --depth=1 https://github.com/agl/jbig2enc.git /tmp/jbig2enc
cd /tmp/jbig2enc && ./autogen.sh && ./configure && make && sudo make install

pip install hankpdf
hankpdf --doctor
```

## Windows

Option A, Chocolatey + winget + our prebuilt jbig2:

```powershell
winget install Python.Python.3.14
choco install tesseract qpdf -y

# Prebuilt jbig2.exe (no apt/brew on Windows, so we publish our own).
# Installs to %LOCALAPPDATA%\hankpdf\bin and adds to user PATH.
# No administrator required. Open a new terminal after it runs.
#
# IMPORTANT: pin to a tagged release, `main` is a mutable branch and
# anyone with push access could swap the script between now and when
# you `iex` it. The installer auto-verifies SHA-256 sidecars on every
# asset, but the installer itself must come from an immutable URL.
$tag = "jbig2-windows-v0.1.0"
irm "https://github.com/hank-ai/hankpdf/releases/download/$tag/install_jbig2_windows.ps1" | iex

pip install hankpdf
hankpdf --doctor
```

If the jbig2 installer fails (no release published yet, API rate-limit,
corporate proxy blocking github.com), HankPDF still works, the MRC
pipeline falls back to CCITT G4 for the text layer. Outputs are
typically 10-20% larger than with jbig2enc, but every other feature
works identically and all tests pass. You can re-run the installer
later, or install `jbig2.exe` manually by downloading
`jbig2-windows-x64.zip` from the
[hankpdf Releases](https://github.com/hank-ai/hankpdf/releases) page
and placing the extracted directory on your PATH.

Option B, **use Docker Desktop instead**. Simpler on Windows.

## Optional: mozjpeg (smaller JPEG layers)

mozjpeg is an optional JPEG encoder. When it is installed, HankPDF uses it for the JPEG layers (backgrounds, picture crops and photo pages). HankPDF accepts the optional encoding only if it saves bytes and meets the image quality checks. Without mozjpeg it uses Pillow.

On macOS:

```bash
brew install mozjpeg
```

Homebrew installs mozjpeg "keg-only": its `cjpeg` is in `$(brew --prefix mozjpeg)/bin`, not on PATH. HankPDF looks there. The `cjpeg` on PATH is usually the libjpeg-turbo program; HankPDF does not use it, because its version line does not name mozjpeg.

On Linux, build mozjpeg from https://github.com/mozilla/mozjpeg and put its `cjpeg` on PATH. Make sure that `cjpeg -version` prints "mozjpeg".

To keep mozjpeg out of a run, pass `--jpeg-encoder pillow` (Python: `CompressOptions(jpeg_encoder="pillow")`). This pins the JPEG encoder when comparing runs.

Run `hankpdf --doctor` to see which encoder HankPDF uses. The `mozjpeg` line gives the version and the path, or "not found".

The Docker image does not contain mozjpeg.

## Docker (every OS)

Zero host setup. All native deps baked in.

```bash
docker pull ghcr.io/hank-ai/hankpdf:latest

docker run --rm \
  -v "$PWD:/data" \
  --user "$(id -u):$(id -g)" \
  ghcr.io/hank-ai/hankpdf:latest \
  /data/input.pdf -o /data/output.pdf
```

For stricter isolation (no network, read-only rootfs):

```bash
docker run --rm \
  --network none \
  --read-only \
  --tmpfs /tmp:rw,size=4g \
  -v "$PWD:/data" \
  --user "$(id -u):$(id -g)" \
  ghcr.io/hank-ai/hankpdf:latest \
  /data/input.pdf -o /data/output.pdf
```

## Verify

```bash
hankpdf --doctor
```

The diagnostic prints Python, HankPDF, engine and native dependency versions. For a source checkout it identifies libqpdf inside pikepdf. Exit 0 means the environment checks passed, including libqpdf ≥ 11.6.3, OpenJPEG ≥ 2.5.4 and the Pillow pixel limit. See `docs/ARCHITECTURE.md` §3.

If a required dependency fails its check, `--doctor` reports the failure and exits 41. A missing optional encoder does not change the exit code.

## Upgrading

```bash
pip install -U hankpdf
# or for Docker:
docker pull ghcr.io/hank-ai/hankpdf:latest
```

No auto-update mechanism. You control when to upgrade.
