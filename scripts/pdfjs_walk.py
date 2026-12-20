#!/usr/bin/env python3
"""Render each variant fixture with pdf.js in a browser, and score the renders.

The reader matrix (``scripts/make_variant_fixtures.py``) proves each page
structure in pdfium and in macOS Quartz. This script adds pdf.js, the PDF
reader of Firefox and of many web applications.

How it works:

1. ``build`` makes the fixture of each catalog variant and a manifest.
2. ``serve`` starts an HTTP server on 127.0.0.1. It serves the fixtures and
   one page, ``walk.html``. It makes a random token for the run and prints
   the page address with the token in the fragment:
   ``http://127.0.0.1:<port>/walk.html#token=<token>``. A person (or a
   browser automation tool) opens that address in a browser.
3. The page loads the pdf.js library from the build that Mozilla hosts
   (``https://mozilla.github.io/pdf.js/build``). This is the code that the
   Mozilla-hosted viewer runs. The page renders page 1 of each fixture at
   the resolution of the reader matrix and sends each PNG to the server.
   Each POST carries the token in the ``X-Walk-Token`` header.
   pdf.js decodes in a worker, as in the viewer. The worker sends each
   warning and error to the page, and the page records them.
4. ``score`` compares each pdf.js render with the pdfium render and with
   the expected image. It uses the SSIM function and the floor of the
   reader matrix (see "Checks").

Checks
------
Two readers do not give the same pixels for the same stream: pdf.js
rebuilds the subsampled colour of a JPEG with a simpler filter than
libjpeg, and each reader converts CMYK to RGB in its own way. Measured
with pdf.js 7.0.88 (2026-11-12): on the 4:2:0 RGB photo page, pdfium is at
0.962 against the expected image and pdf.js at 0.949, while the two
renders agree at 0.988; the grey and the JPEG 2000 photo pages show no
such difference. So the checks compare the readers with each other, and
they hold pdf.js to what pdfium reaches, with the tolerance that the
reader matrix uses between Quartz and pdfium (``AGREEMENT_TOLERANCE``):

* A composed variant: pdf.js against pdfium must reach the floor. pdf.js
  against the expected image must reach the floor, or the value that
  pdfium reaches minus the tolerance when that is lower.
* An in-place variant (it has an input page): the pdf.js render of the
  output against the pdf.js render of the input must reach the floor.
  pdf.js against pdfium on the output must reach the floor, or their
  agreement on the INPUT minus the tolerance when that is lower. The two
  image-region checks of the reader matrix apply as they do for Quartz.

The fixtures are generated images. They hold no private data. The server
listens on the loopback address only, serves only the files of the
manifest and accepts only the renders of those files. Other pages in the
same browser can send requests to the loopback address, so:

* The server refuses a request whose ``Host`` is not ``127.0.0.1:<port>``
  or ``localhost:<port>`` (400). This stops DNS rebinding.
* The server refuses a POST without the token of the run, or with an
  ``Origin`` that is not its own (403). The token compare is constant time.
* The page loads only a pdf.js build of ``ALLOWED_BUILDS``. The server
  refuses the page address with another ``build`` value (400).
* The server accepts a render only when its PNG header states the size of
  the fixture. ``score`` reads the PNG header before it decodes a render,
  and prints no control character from the result file.

Usage::

    uv run python scripts/run_capped.py --max-gb 4 -- \\
        uv run python scripts/pdfjs_walk.py build [--out DIR] [--only ID]
    uv run python scripts/pdfjs_walk.py serve [--out DIR] [--port 8765]
    # open the address that serve prints (it has #token=...) and wait for
    # the title "walk done"
    uv run python scripts/run_capped.py --max-gb 4 -- \\
        uv run python scripts/pdfjs_walk.py score [--out DIR]

``score`` prints one ``PDFJS`` line for each variant and one summary line.
It exits 0 only when each variant passed each check, each fixture has a
render, the page proved that it records warnings, and no warning or error
was recorded.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import re
import secrets
import struct
import sys
import unicodedata
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, Final, cast

import pikepdf
from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent
MANIFEST_NAME: Final = "walk-manifest.json"
RESULT_NAME: Final = "pdfjs-walk.json"
MATRIX_NAME: Final = "pdfjs-matrix.json"
PAGE_NAME: Final = "walk.html"
#: A PDF with a damaged cross-reference offset. pdf.js repairs it and logs a
#: warning. The page loads it first to prove that it records warnings.
SELFTEST_NAME: Final = "selftest-broken.pdf"
RENDER_SUFFIX: Final = ".pdfjs.png"
PNG_MAGIC: Final = b"\x89PNG\r\n\x1a\n"
#: The signature, the IHDR length and type, the width and the height.
_PNG_HEADER_BYTES: Final = 24
#: Largest request body that the server reads. A render of a letter page at
#: 100 DPI is under 3 MB.
MAX_RENDER_BYTES: Final = 64 * 1024 * 1024
MAX_RESULT_BYTES: Final = 8 * 1024 * 1024
#: Largest render that ``score`` decodes. The PNG header gives the size, so
#: the check comes before the decode. A letter page at 300 DPI is 8.4 MP.
MAX_RENDER_PIXELS: Final = 100_000_000
DEFAULT_PORT: Final = 8765
#: The pdf.js builds that the page may load (``?build=``). The first is the
#: default. The server refuses the page address with another value (400).
ALLOWED_BUILDS: Final = ("https://mozilla.github.io/pdf.js/build",)
#: The page sends the token of the run in this header on each POST.
TOKEN_HEADER: Final = "X-Walk-Token"

WALK_HTML: Final = """<!doctype html>
<meta charset="utf-8">
<title>walk loading</title>
<pre id="log">hankpdf pdf.js walk</pre>
<script type="module">
// The token of this run is in the fragment of the page address. A fragment
// never goes to a server and never goes into a Referer header.
const TOKEN = new URLSearchParams(location.hash.slice(1)).get("token") || "";
const BUILDS = __BUILDS__;
const BUILD = new URLSearchParams(location.search).get("build") || BUILDS[0];
const WEB = BUILD.replace(/build$/, "web");
const logEl = document.getElementById("log");
const say = (s) => { logEl.textContent += "\\n" + s; };
const messages = [];
let current = null;
const record = (level, text) => messages.push(
  { file: current, level, text: String(text).slice(0, 300) });
for (const level of ["log", "info", "warn", "error"]) {
  const orig = console[level].bind(console);
  console[level] = (...args) => {
    const text = args.map(String).join(" ");
    if (level === "warn" || level === "error"
        || /^(Warning|Error|Deprecated API usage):/.test(text)) {
      record(level, text);
    }
    orig(...args);
  };
}
addEventListener("error", (e) => record("error", e.message));
addEventListener("unhandledrejection", (e) => record("error", e.reason));
// pdf.js parses and decodes in a worker. The worker sends its warnings and
// errors to this page through a broadcast channel.
const relay = new BroadcastChannel("hankpdf-walk");
let workerReady = null;
const whenWorkerReady = new Promise((done) => { workerReady = done; });
relay.onmessage = (e) => {
  if (e.data.ready) { workerReady(); } else { record(e.data.level, e.data.text); }
};
const settle = () => new Promise((done) => setTimeout(done, 25));

async function renderFile(pdfjsLib, file, dpi, size) {
  const row = { file, posted: false };
  let task = null;
  try {
    const data = new Uint8Array(await (await fetch(file)).arrayBuffer());
    task = pdfjsLib.getDocument({
      data,
      cMapUrl: WEB + "/cmaps/",
      cMapPacked: true,
      standardFontDataUrl: WEB + "/standard_fonts/",
      wasmUrl: WEB + "/wasm/",
      iccUrl: WEB + "/iccs/",
    });
    const doc = await task.promise;
    row.pages = doc.numPages;
    const page = await doc.getPage(1);
    const viewport = page.getViewport({ scale: dpi / 72 });
    row.viewport = [viewport.width, viewport.height];
    const canvas = document.createElement("canvas");
    canvas.width = size ? size[0] : Math.round(viewport.width);
    canvas.height = size ? size[1] : Math.round(viewport.height);
    const ctx = canvas.getContext("2d", { alpha: false });
    await page.render({ canvasContext: ctx, canvas, viewport }).promise;
    const blob = await new Promise((done) => canvas.toBlob(done, "image/png"));
    row.bytes = blob.size;
    if (size) {
      const r = await fetch("render/" + file + ".png",
        { method: "POST", headers: { "X-Walk-Token": TOKEN }, body: blob });
      row.posted = r.ok;
    }
  } catch (e) {
    row.error = String(e).slice(0, 300);
  }
  // The worker is shared: the document is closed, the worker stays.
  if (task) { await task.destroy(); }
  return row;
}

window.__walk = { state: "loading" };
try {
  if (!TOKEN) {
    throw new Error("no token in the page address: open the address that serve printed");
  }
  if (!BUILDS.includes(BUILD)) { throw new Error("unknown pdf.js build: " + BUILD); }
  const pdfjsLib = await import(BUILD + "/pdf.mjs");
  const workerSource = `
    import ${JSON.stringify(BUILD + "/pdf.worker.mjs")};
    const relay = new BroadcastChannel("hankpdf-walk");
    for (const level of ["log", "info", "warn", "error"]) {
      const orig = console[level].bind(console);
      console[level] = (...args) => {
        const text = args.map(String).join(" ");
        if (level === "warn" || level === "error"
            || /^(Warning|Error|Deprecated API usage):/.test(text)) {
          relay.postMessage({ level, text: text.slice(0, 300) });
        }
        orig(...args);
      };
    }
    relay.postMessage({ ready: true });
  `;
  const workerUrl = URL.createObjectURL(new Blob([workerSource], { type: "text/javascript" }));
  pdfjsLib.GlobalWorkerOptions.workerPort = new Worker(workerUrl, { type: "module" });
  await whenWorkerReady;
  const manifest = await (await fetch("__MANIFEST__")).json();

  current = "__selftest__";
  const selfRow = await renderFile(pdfjsLib, manifest.selftest, 72, null);
  await settle();
  const selfMessages = messages.filter((m) => m.file === "__selftest__");
  const selfTest = selfMessages.length > 0;
  messages.length = 0;
  say("warning capture self-test: " + (selfTest ? "ok" : "FAILED"));

  const rows = [];
  for (const v of manifest.variants) {
    for (const file of v.files) {
      current = file;
      const row = await renderFile(pdfjsLib, file, v.dpi, v.size);
      await settle();
      rows.push(row);
      say(file + (row.posted ? " ok" : " FAILED " + (row.error || "")));
    }
  }
  current = null;
  const result = {
    userAgent: navigator.userAgent,
    pdfjs: { version: pdfjsLib.version, build: pdfjsLib.build },
    buildUrl: BUILD,
    selfTest,
    selfTestRow: selfRow,
    selfTestMessages: selfMessages,
    rows,
    messages,
  };
  const posted = await fetch("result",
    { method: "POST", headers: { "X-Walk-Token": TOKEN }, body: JSON.stringify(result) });
  window.__walk = {
    state: posted.ok ? "done" : "error",
    files: rows.length,
    notPosted: rows.filter((r) => !r.posted).length,
    messages: messages.length,
    selfTest,
    version: pdfjsLib.version,
  };
} catch (e) {
  window.__walk = { state: "error", error: String(e).slice(0, 300) };
}
document.title = "walk " + window.__walk.state;
say(JSON.stringify(window.__walk));
</script>
""".replace("__MANIFEST__", MANIFEST_NAME).replace("__BUILDS__", json.dumps(list(ALLOWED_BUILDS)))


def load_tools() -> ModuleType:
    """Return the ``make_variant_fixtures`` module (loaded by path)."""
    name = "make_variant_fixtures"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / f"{name}.py")
    if spec is None or spec.loader is None:
        msg = "cannot load scripts/make_variant_fixtures.py"
        raise RuntimeError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def broken_pdf() -> bytes:
    """Return a one-page PDF whose ``startxref`` offset is wrong."""
    with pikepdf.new() as pdf:
        pdf.add_blank_page(page_size=(72, 72))
        buf = io.BytesIO()
        pdf.save(buf, deterministic_id=True)
    damaged, count = re.subn(rb"startxref\s+\d+", b"startxref\n7", buf.getvalue())
    if count != 1:
        msg = "the self-test PDF has no startxref entry to damage"
        raise RuntimeError(msg)
    return damaged


def build(out_dir: Path, only: list[str]) -> dict[str, Any]:
    """Build the fixtures, the manifest, the self-test file and the page."""
    tools = load_tools()
    from hankpdf.engine.variants import catalog  # noqa: PLC0415 - after the tools load

    variants = [v for v in catalog() if not only or v.id in only]
    store = tools.FixtureStore(out_dir)
    store.build_all(variants)
    entries = []
    for variant in variants:
        fixture = store.fixture(variant)
        files = [store.pdf_path(variant).name]
        if fixture.source is not None:
            files.append(store.input_path(variant).name)
        entries.append(
            {
                "id": variant.id,
                "family": variant.family,
                "dpi": tools.render_dpi(variant),
                "size": list(fixture.expected.size),
                "files": files,
                "region": list(fixture.region) if fixture.region is not None else None,
            }
        )
    manifest = {"selftest": SELFTEST_NAME, "variants": entries}
    (out_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    (out_dir / SELFTEST_NAME).write_bytes(broken_pdf())
    (out_dir / PAGE_NAME).write_text(WALK_HTML)
    for stale in (RESULT_NAME, MATRIX_NAME):
        (out_dir / stale).unlink(missing_ok=True)
    for stale_png in out_dir.glob(f"*{RENDER_SUFFIX}"):
        stale_png.unlink()
    return manifest


def read_manifest(out_dir: Path) -> dict[str, Any]:
    """Return the manifest that ``build`` wrote."""
    data: dict[str, Any] = json.loads((out_dir / MANIFEST_NAME).read_text())
    return data


def served_files(manifest: dict[str, Any]) -> frozenset[str]:
    """Return the names that the server may send."""
    names = {PAGE_NAME, MANIFEST_NAME, str(manifest["selftest"])}
    for entry in manifest["variants"]:
        names.update(entry["files"])
    return frozenset(names)


def render_sizes(manifest: dict[str, Any]) -> dict[str, tuple[int, int]]:
    """Return the fixtures for which the server accepts a render, with the render size.

    The size is (width, height): the page renders each file of a variant at it.
    """
    return {
        name: (int(entry["size"][0]), int(entry["size"][1]))
        for entry in manifest["variants"]
        for name in entry["files"]
    }


def png_header_size(head: bytes) -> tuple[int, int] | None:
    """Return the width and height that a PNG header states, or None.

    This reads only the signature and the IHDR chunk, and decodes nothing.
    """
    if len(head) < _PNG_HEADER_BYTES or not head.startswith(PNG_MAGIC):
        return None
    if head[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", head[16:24])
    return (width, height) if width > 0 and height > 0 else None


def png_size(path: Path) -> tuple[int, int] | None:
    """Return the size that the PNG header of ``path`` states, or None."""
    with path.open("rb") as f:
        return png_header_size(f.read(_PNG_HEADER_BYTES))


def size_allowed(size: tuple[int, int] | None, expected: tuple[int, int]) -> bool:
    """Return True when ``size`` is the expected size and under the pixel limit."""
    return size == expected and size[0] * size[1] <= MAX_RENDER_PIXELS


def printable(value: object, limit: int = 80) -> str:
    """Return ``value`` as text with no control or format character, for a terminal."""
    text = "".join(ch for ch in str(value) if not unicodedata.category(ch).startswith("C"))
    return text[:limit]


def render_path(out_dir: Path, pdf_name: str) -> Path:
    """Return where the pdf.js render of ``pdf_name`` is kept."""
    return out_dir / (pdf_name.removesuffix(".pdf") + RENDER_SUFFIX)


def body_length(header: str, limit: int) -> int | None:
    """Return the body length that ``header`` states, or None when it is not allowed."""
    try:
        length = int(header)
    except ValueError:
        return None
    return length if 0 <= length <= limit else None


def render_name(path: str) -> str | None:
    """Return the fixture name of a ``render/<name>.png`` path, or None."""
    prefix, suffix = "render/", ".png"
    if not (path.startswith(prefix) and path.endswith(suffix)):
        return None
    return path[len(prefix) : -len(suffix)]


def accept_result(out_dir: Path, body: bytes | None) -> HTTPStatus:
    """Store the result of the page when ``body`` is a JSON object."""
    try:
        parsed = json.loads(body) if body is not None else None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return HTTPStatus.BAD_REQUEST
    (out_dir / RESULT_NAME).write_text(json.dumps(parsed, indent=2) + "\n")
    return HTTPStatus.OK


def accept_render(
    out_dir: Path, name: str, body: bytes | None, size: tuple[int, int] | None = None
) -> HTTPStatus:
    """Store the render of fixture ``name`` when ``body`` is a PNG of ``size``."""
    if body is None or not body.startswith(PNG_MAGIC):
        return HTTPStatus.BAD_REQUEST
    if size is not None and not size_allowed(png_header_size(body[:_PNG_HEADER_BYTES]), size):
        return HTTPStatus.BAD_REQUEST
    render_path(out_dir, name).write_bytes(body)
    return HTTPStatus.OK


def build_allowed(query: str) -> bool:
    """Return True when the ``build`` value of a page query is absent or known."""
    values = urllib.parse.parse_qs(query, keep_blank_values=True).get("build")
    return values is None or (len(values) == 1 and values[0] in ALLOWED_BUILDS)


class WalkServer(ThreadingHTTPServer):
    """The walk server. ``token`` is the secret of this run."""

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        token: str,
    ) -> None:
        super().__init__(address, handler)
        self.token = token

    @property
    def port(self) -> int:
        """Return the port that the server listens on."""
        return int(self.server_address[1])


def request_refusal(headers: Message, port: int, token: str, *, post: bool) -> HTTPStatus | None:
    """Return the status that refuses a request, or None when it may go on.

    Each request must have one ``Host`` header that names this server (400
    otherwise). A POST must not have a foreign ``Origin``, and must carry
    ``token`` in ``TOKEN_HEADER`` (403 otherwise).
    """
    own = {f"127.0.0.1:{port}", f"localhost:{port}"}
    hosts = headers.get_all("Host") or []
    if len(hosts) != 1 or hosts[0].strip().lower() not in own:
        return HTTPStatus.BAD_REQUEST
    if not post:
        return None
    origin = headers.get("Origin")
    if origin is not None and origin.strip().lower() not in {f"http://{n}" for n in own}:
        return HTTPStatus.FORBIDDEN
    given = str(headers.get(TOKEN_HEADER, "")).encode("latin-1", "replace")
    if not secrets.compare_digest(given, token.encode("ascii")):
        return HTTPStatus.FORBIDDEN
    return None


def page_url(server: WalkServer) -> str:
    """Return the page address with the token of the run in its fragment."""
    return f"http://127.0.0.1:{server.port}/{PAGE_NAME}#token={server.token}"


_CONTENT_TYPES: Final = {
    ".pdf": "application/pdf",
    ".html": "text/html",
    ".json": "application/json",
}


def get_response(
    out_dir: Path, allowed: frozenset[str], request_path: str
) -> tuple[HTTPStatus, bytes, str]:
    """Return the status, the body and the content type of a GET."""
    name, _, query = request_path.partition("?")
    name = name.lstrip("/")
    if name not in allowed:
        return HTTPStatus.NOT_FOUND, b"", "text/plain"
    if name == PAGE_NAME and not build_allowed(query):
        return HTTPStatus.BAD_REQUEST, b"unknown pdf.js build", "text/plain"
    ctype = _CONTENT_TYPES.get(Path(name).suffix, "text/plain")
    return HTTPStatus.OK, (out_dir / name).read_bytes(), ctype


def post_response(
    out_dir: Path,
    sizes: dict[str, tuple[int, int]],
    request_path: str,
    read_body: Callable[[int], bytes | None],
) -> HTTPStatus:
    """Store the result or one render, and return the status of the POST.

    ``sizes`` holds the render targets (``render_sizes``). ``read_body``
    reads the request body up to a limit, or gives None.
    """
    path = request_path.split("?", 1)[0].lstrip("/")
    if path == "result":
        return accept_result(out_dir, read_body(MAX_RESULT_BYTES))
    name = render_name(path)
    if name is None or name not in sizes:
        return HTTPStatus.NOT_FOUND
    return accept_render(out_dir, name, read_body(MAX_RENDER_BYTES), sizes[name])


def make_handler(out_dir: Path, manifest: dict[str, Any]) -> type[BaseHTTPRequestHandler]:
    """Return the request handler class of the walk server.

    Each request must name the server in its ``Host`` header, so a page that
    reaches the loopback address through DNS rebinding gets nothing. Each
    POST must carry the token of the run in ``TOKEN_HEADER``, and its
    ``Origin`` (when the browser sends one) must be the server's own.
    """
    allowed_get = served_files(manifest)
    sizes = render_sizes(manifest)

    class Handler(BaseHTTPRequestHandler):
        server_version = "hankpdf-walk"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args  # quiet: the page shows its own progress

        def _send(self, status: HTTPStatus, body: bytes = b"", ctype: str = "text/plain") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self, limit: int) -> bytes | None:
            length = body_length(self.headers.get("Content-Length", ""), limit)
            return None if length is None else self.rfile.read(length)

        def _refuse(self, *, post: bool) -> bool:
            """Send the refusal of this request and return True, or return False."""
            server = cast("WalkServer", self.server)
            refusal = request_refusal(self.headers, server.port, server.token, post=post)
            if refusal is None:
                return False
            # The body is not read, so the connection cannot be reused.
            self.close_connection = True
            self._send(refusal)
            return True

        def do_GET(self) -> None:
            if not self._refuse(post=False):
                self._send(*get_response(out_dir, allowed_get, self.path))

        def do_POST(self) -> None:
            if self._refuse(post=True):
                return
            self._send(post_response(out_dir, sizes, self.path, self._body))

    return Handler


def make_server(out_dir: Path, port: int, token: str | None = None) -> WalkServer:
    """Return the walk server, bound to the loopback address only.

    ``token`` is the secret of the run. A new random token is made when it is
    None. ``page_url`` gives the page address that carries it.
    """
    (out_dir / PAGE_NAME).write_text(WALK_HTML)
    handler = make_handler(out_dir, read_manifest(out_dir))
    return WalkServer(("127.0.0.1", port), handler, token or secrets.token_urlsafe(32))


@dataclass(frozen=True)
class Check:
    """One comparison: a value and the minimum that it must reach."""

    name: str
    value: float
    minimum: float

    @property
    def passed(self) -> bool:
        """Return True when the value reaches the minimum."""
        return self.value >= self.minimum


def _read_render(path: Path, size: tuple[int, int], label: str) -> Image.Image | Check:
    """Return the decoded render at ``path``, or the failed check that stops it.

    The size in the PNG header must be ``size`` before the decode starts.
    """
    if not path.is_file():
        return Check(f"{label} exists", 0.0, 1.0)
    if not size_allowed(png_size(path), size):
        return Check(f"{label} has the expected size", 0.0, 1.0)
    with Image.open(path, formats=["PNG"]) as raw:
        return raw.convert("RGB")


def variant_checks(tools: ModuleType, out_dir: Path, entry: dict[str, Any]) -> list[Check]:
    """Return the pdf.js checks of one variant (module docstring, "Checks").

    A missing render, or a render of another size, fails. The size comes
    from the PNG header, before any decode, so a render that states a huge
    size is never decoded.
    """
    floor = float(tools.SSIM_FLOOR)
    tolerance = float(tools.AGREEMENT_TOLERANCE)
    size = (int(entry["size"][0]), int(entry["size"][1]))
    pdf_name = entry["files"][0]
    rendered = _read_render(render_path(out_dir, pdf_name), size, "pdf.js render")
    if isinstance(rendered, Check):
        return [rendered]
    expected = Image.open(out_dir / f"{entry['id']}.expected.png").convert("RGB")
    if rendered.size != expected.size:
        return [Check("pdf.js render has the expected size", 0.0, 1.0)]
    pdfium = tools.render_pdfium(out_dir / pdf_name, float(entry["dpi"]))
    if len(entry["files"]) == 1:
        reached = tools.ssim_rgb(pdfium, expected)
        return [
            Check("pdf.js vs pdfium", tools.ssim_rgb(rendered, pdfium), floor),
            Check(
                "pdf.js vs expected, against what pdfium reaches",
                tools.ssim_rgb(rendered, expected),
                min(floor, reached - tolerance),
            ),
        ]
    rendered_in = _read_render(render_path(out_dir, entry["files"][1]), size, "pdf.js input render")
    if isinstance(rendered_in, Check):
        return [rendered_in]
    if rendered_in.size != expected.size:
        return [Check("pdf.js input render has the expected size", 0.0, 1.0)]
    # The expected image of an in-place variant is the pdfium render of the input.
    agree_in_page = tools.ssim_rgb(rendered_in, expected)
    checks = [
        Check("pdf.js vs pdf.js input", tools.ssim_rgb(rendered, rendered_in), floor),
        Check(
            "pdf.js vs pdfium, against their input agreement",
            tools.ssim_rgb(rendered, pdfium),
            min(floor, agree_in_page - tolerance),
        ),
    ]
    box = entry.get("region")
    if box is not None:
        region = tuple(box)
        p_out, p_in = pdfium.crop(region), expected.crop(region)
        j_out, j_in = rendered.crop(region), rendered_in.crop(region)
        loss_pdfium, loss_pdfjs = tools.ssim_rgb(p_out, p_in), tools.ssim_rgb(j_out, j_in)
        agree_in = tools.ssim_rgb(j_in, p_in)
        checks.append(
            Check(
                "loss parity (image): 1 - |pdf.js loss - pdfium loss|",
                1.0 - abs(loss_pdfjs - loss_pdfium),
                1.0 - float(tools.LOSS_PARITY_TOLERANCE),
            )
        )
        checks.append(
            Check(
                "pdf.js vs pdfium (image), against their input agreement",
                tools.ssim_rgb(j_out, p_out),
                min(floor, agree_in) - tolerance,
            )
        )
    return checks


def score(out_dir: Path) -> int:
    """Score the renders. Print the table. Return the exit code."""
    tools = load_tools()
    manifest = read_manifest(out_dir)
    result_path = out_dir / RESULT_NAME
    loaded = json.loads(result_path.read_text()) if result_path.is_file() else {}
    result: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
    raw_messages = result.get("messages", [])
    # A message that is not an object still counts: it is not a clean run.
    messages = [
        m if isinstance(m, dict) else {"file": None, "text": str(m)}
        for m in (raw_messages if isinstance(raw_messages, list) else [raw_messages])
    ]
    by_file: dict[str, int] = {}
    for message in messages:
        by_file[str(message.get("file"))] = by_file.get(str(message.get("file")), 0) + 1
    self_test = bool(result.get("selfTest"))
    rows = []
    passed = 0
    for entry in manifest["variants"]:
        checks = variant_checks(tools, out_dir, entry)
        console = sum(by_file.get(name, 0) for name in entry["files"])
        failed = [c.name for c in checks if not c.passed]
        ok = not failed and console == 0
        passed += ok
        lowest = min(c.value for c in checks)
        rows.append(
            {
                "id": entry["id"],
                "result": "PASS" if ok else "FAIL",
                "checks": {c.name: [round(c.value, 4), round(c.minimum, 4)] for c in checks},
                "failed": failed,
                "console": console,
            }
        )
        word = "PASS" if ok else "FAIL"
        print(
            f"PDFJS {printable(entry['id']):<72} {word} lowest {lowest:.4f} console {console}",
            flush=True,
        )
        for name in failed:
            print(f"      failed: {name}")
    total = len(manifest["variants"])
    pdfjs = result.get("pdfjs", {})
    if not isinstance(pdfjs, dict):
        pdfjs = {}
    report = {
        "pdfjs": pdfjs,
        "build_url": result.get("buildUrl"),
        "user_agent": result.get("userAgent"),
        "tools": tools.tool_versions(),
        "ssim_floor": tools.SSIM_FLOOR,
        "warning_capture_proven": self_test,
        "console_messages": messages,
        "variants": total,
        "passed": passed,
        "rows": rows,
    }
    (out_dir / MATRIX_NAME).write_text(json.dumps(report, indent=2) + "\n")
    if not self_test:
        print("PDFJS warning capture was NOT proven: the console count means nothing")
    print(
        f"PDFJS WALK: {passed}/{total} variants PASS, console messages {len(messages)}, "
        f"warning capture {'proven' if self_test else 'NOT proven'}, "
        # The version strings come from the page: no control character reaches the terminal.
        f"pdf.js {printable(pdfjs.get('version', '?'))} (build {printable(pdfjs.get('build', '?'))})"
    )
    return 0 if (passed == total and total > 0 and self_test and not messages) else 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    tools = load_tools()
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "serve", "score"):
        p = sub.add_parser(name)
        p.add_argument("--out", type=Path, default=tools.OUT_DIR, help="fixture directory")
        if name == "build":
            p.add_argument("--only", action="append", default=[], help="build only this variant")
        if name == "serve":
            p.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    if args.command == "build":
        manifest = build(args.out, args.only)
        print(f"built {len(manifest['variants'])} variants: {args.out}")
        return 0
    if args.command == "serve":
        server = make_server(args.out, args.port)
        print(
            f"open {page_url(server)} (Ctrl-C stops the server; the token is new on each run)",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    return score(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
