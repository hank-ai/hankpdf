#!/usr/bin/env python3
"""Fetch the test corpus that tests/corpus/manifest.json describes.

The script downloads each fixture to tests/corpus/_cache/ and verifies its
SHA-256. It skips a file that is already in the cache with the correct hash.
A download goes to a temporary ``.part`` file first. The script renames the
file only after the byte count and the hash are correct, so an interrupted
download never leaves a bad file in the cache.

The script refuses an entry whose ``filename`` is not a plain file name (a
directory part, an absolute path, ``.`` or ``..``) and writes nothing for
it. A download stops when it passes the ``bytes`` value of its entry, and
the entry fails.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "tests" / "corpus" / "manifest.json"
CACHE_DIR = ROOT / "tests" / "corpus" / "_cache"

USER_AGENT = "hankpdf-corpus-fetch"
TIMEOUT_SECONDS = 120.0
CHUNK_BYTES = 1024 * 1024

Opener = Callable[..., Any]


def sha256_of(path: Path) -> str:
    """Return the hex SHA-256 of the file at ``path``."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_BYTES), b""):
            h.update(chunk)
    return h.hexdigest()


class FixtureError(ValueError):
    """A manifest entry that the script refuses."""


def plain_filename(fixture: dict[str, Any]) -> str:
    """Return the ``filename`` of an entry. It must be a plain file name.

    A plain name has no directory part, is not absolute, and is not ``.`` or
    ``..``. The manifest gives both the name and the SHA-256, so a changed
    manifest could otherwise write any file (a git hook) outside the cache.
    """
    name = fixture.get("filename")
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
        msg = f"filename {name!r} is not a plain file name"
        raise FixtureError(msg)
    # Path("a\\b").name is "a\\b" on POSIX, but Windows reads it as a directory.
    if "\\" in name or "\0" in name:
        msg = f"filename {name!r} is not a plain file name"
        raise FixtureError(msg)
    return name


def stated_bytes(fixture: dict[str, Any]) -> int | None:
    """Return the ``bytes`` value of an entry, or None when it has none."""
    value = fixture.get("bytes")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        msg = f"bytes {value!r} is not a byte count"
        raise FixtureError(msg)
    return int(value)


def _download(source: str, part: Path, opener: Opener, *, max_bytes: int | None = None) -> int:
    """Write ``source`` to ``part``. Return the byte count.

    Raise ``OSError`` when the server sends fewer bytes than its
    Content-Length header gives, or more bytes than ``max_bytes``. The
    download stops at the first chunk that passes ``max_bytes``.
    """
    request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    written = 0
    with opener(request, timeout=TIMEOUT_SECONDS) as response, part.open("wb") as out:
        declared = response.headers.get("Content-Length")
        while chunk := response.read(CHUNK_BYTES):
            written += len(chunk)
            if max_bytes is not None and written > max_bytes:
                msg = f"download is larger than the {max_bytes} bytes of the manifest"
                raise OSError(msg)
            out.write(chunk)
    if declared is not None and declared.isdigit() and int(declared) != written:
        msg = f"partial download: got {written} of {declared} bytes"
        raise OSError(msg)
    return written


def fetch_one(
    fixture: dict[str, Any],
    *,
    force: bool = False,
    cache_dir: Path = CACHE_DIR,
    opener: Opener = urllib.request.urlopen,
) -> bool:
    """Fetch one fixture into ``cache_dir``. Return True when the file is valid."""
    try:
        filename = plain_filename(fixture)
        max_bytes = stated_bytes(fixture)
    except FixtureError as e:
        print(f"refused  manifest entry: {e}; nothing written", file=sys.stderr)
        return False
    expected_sha = fixture["sha256"]
    # The mirror_url wins when it is present (anything urllib can fetch:
    # S3, HTTPS, file://). The upstream url is the fallback.
    source = fixture.get("mirror_url") or fixture["url"]

    target = cache_dir / filename
    cache_dir.mkdir(parents=True, exist_ok=True)

    if target.exists() and not force:
        if sha256_of(target) == expected_sha:
            print(f"ok       {filename} (cached)")
            return True
        print(f"stale    {filename}: sha mismatch, fetching again")

    part = target.with_name(target.name + ".part")
    print(f"fetching {filename} from {source}")
    try:
        _download(source, part, opener, max_bytes=max_bytes)
    except Exception as e:
        part.unlink(missing_ok=True)
        print(f"error    {filename}: {type(e).__name__}: {e}", file=sys.stderr)
        return False

    actual = sha256_of(part)
    if actual != expected_sha:
        part.unlink(missing_ok=True)
        print(
            f"fail     {filename}: sha256 mismatch "
            f"(expected {expected_sha[:12]}..., got {actual[:12]}...)",
            file=sys.stderr,
        )
        return False

    part.replace(target)
    print(f"ok       {filename} ({target.stat().st_size:,} bytes)")
    return True


def verify(fixtures: list[dict[str, Any]], cache_dir: Path = CACHE_DIR) -> int:
    """Check the hash of each cached fixture. Return the exit code."""
    all_ok = True
    for f in fixtures:
        try:
            name = plain_filename(f)
        except FixtureError as e:
            print(f"refused  manifest entry: {e}")
            all_ok = False
            continue
        target = cache_dir / name
        if not target.exists():
            print(f"missing  {name}")
            all_ok = False
            continue
        if sha256_of(target) == f["sha256"]:
            print(f"ok       {name}")
        else:
            print(f"fail     {name}: sha mismatch")
            all_ok = False
    return 0 if all_ok else 1


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="fetch only the fixtures with this tag")
    parser.add_argument(
        "--force",
        action="store_true",
        help="fetch again also when a cached file has the correct hash",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="verify the cached files only; do not fetch",
    )
    args = parser.parse_args()
    # Keep the progress lines and the stderr error lines in order in a log.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)

    if not MANIFEST_PATH.exists():
        print(f"manifest not found: {MANIFEST_PATH}", file=sys.stderr)
        return 2

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    fixtures = manifest.get("fixtures", [])

    if args.tag:
        fixtures = [f for f in fixtures if args.tag in f.get("tags", [])]

    if not fixtures:
        print("no fixtures in manifest (or none match the tag filter).")
        return 0

    if args.verify:
        return verify(fixtures)

    any_failed = False
    for f in fixtures:
        if not fetch_one(f, force=args.force):
            any_failed = True

    return 1 if any_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
