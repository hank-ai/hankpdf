"""Regression: partial writes must land at .partial suffix first.

Reviewers C + D: SIGINT mid-`write_bytes` used to leave truncated files
at the final name. Downstream automation that globs `{base}_*.pdf` or
`page_*.jpg` would then ingest a partial file. The stale-chunk regex
can't detect truncation within the *new* chunk index range.

Fix: route every CLI output write through _atomic_write_bytes(), which
writes to `path.partial` first then `replace()`-es into place. On crash
mid-write the final path never exists; only the `.partial` sibling may
remain.
"""

from __future__ import annotations

import pathlib

import pikepdf
import pytest

from hankpdf.cli.main import main


def _install_flaky_partial_writer(
    monkeypatch,  # type: ignore[no-untyped-def]
    tmp_path: pathlib.Path,
    fail_after_n: int,
    msg: str,
) -> None:
    """Inject a storage failure while the atomic writer still owns the partial file."""
    from hankpdf.utils import atomic

    original = atomic._check_size
    attempts = 0

    def check(fd, partial, expected):
        nonlocal attempts
        if partial.parent == tmp_path:
            attempts += 1
            if attempts == fail_after_n:
                raise OSError(msg)
        return original(fd, partial, expected)

    monkeypatch.setattr(atomic, "_check_size", check)


def _make_pdf_with_payload(tmp_path, n: int = 3):  # type: ignore[no-untyped-def]
    from tests.product_fixtures import native_document

    path = tmp_path / "in.pdf"
    path.write_bytes(native_document(n))
    return path


@pytest.mark.integration
def test_chunk_write_failure_leaves_no_partial_final_file(
    tmp_path,  # type: ignore[no-untyped-def]
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """If a chunk write fails mid-way, the final-named file must not
    exist — only a ``.partial`` sibling may remain. Invariant: every
    file matching the final pattern must be a complete chunk.
    """
    in_path = _make_pdf_with_payload(tmp_path, n=3)
    out_path = tmp_path / "smol.pdf"

    # Succeed on chunk 1, fail on chunk 2+. Covers both POSIX and Windows
    # branches inside _atomic_write_bytes.
    _install_flaky_partial_writer(monkeypatch, tmp_path, fail_after_n=2, msg="synthetic disk-full")

    rc = main(
        [
            str(in_path),
            "-o",
            str(out_path),
            "--max-output-mb",
            "0.0005",
            "--accept-drift",
            "--min-ratio",
            "0",
        ]
    )
    # We forced an OSError → CLI returns EXIT_ENGINE_ERROR.
    assert rc == 30

    assert sorted(path.name for path in tmp_path.glob("smol_*.pdf")) == ["smol_001.pdf"]
    assert not list(tmp_path.glob("*.partial"))
    with pikepdf.open(tmp_path / "smol_001.pdf") as first:
        assert len(first.pages) == 1


@pytest.mark.integration
def test_image_export_partial_write_is_atomic(
    tmp_path,  # type: ignore[no-untyped-def]
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Same invariant for the image-export loop: a failed partial write
    never leaves a partial final-named .jpg."""
    in_path = _make_pdf_with_payload(tmp_path, n=3)
    out_path = tmp_path / "page.jpg"

    _install_flaky_partial_writer(
        monkeypatch, tmp_path, fail_after_n=2, msg="synthetic image-export disk-full"
    )

    # Force multi-page so the helper is hit multiple times.
    rc = main([str(in_path), "-o", str(out_path), "--output-format", "jpeg", "--image-dpi", "72"])
    assert rc == 30
    assert sorted(path.name for path in tmp_path.glob("page_*.jpg")) == ["page_001.jpg"]
    assert not list(tmp_path.glob("*.partial"))

    from PIL import Image

    with Image.open(tmp_path / "page_001.jpg") as first:
        first.verify()


@pytest.mark.integration
@pytest.mark.parametrize(("failed_write", "pages"), [(1, []), (2, []), (2, ["--pages", "1,2"])])
def test_failed_encrypted_split_warns_for_retained_files_only(
    tmp_path, monkeypatch, capsys, failed_write, pages
) -> None:
    source = _make_pdf_with_payload(tmp_path)
    locked = tmp_path / "locked.pdf"
    with pikepdf.open(source) as pdf:
        pdf.save(locked, encryption=pikepdf.Encryption(owner="owner", user="read"))
    args = [str(locked), "-o", str(tmp_path / "out.pdf"), "--quiet", "--min-input-mb", "10"]
    assert main([*args, "--pages", "1"]) == 10
    capsys.readouterr()
    monkeypatch.setenv("HANKPDF_PASSWORD", "read")
    _install_flaky_partial_writer(monkeypatch, tmp_path, failed_write, "storage failure")
    assert main([*args, *pages, "--max-output-mb", "0.0005", "--use-report-exit-code"]) == 30
    assert capsys.readouterr().err.count("W-OUTPUT-NOT-ENCRYPTED") == failed_write - 1
    assert len(list(tmp_path.glob("out_*.pdf"))) == failed_write - 1


@pytest.mark.integration
def test_quiet_stdout_warns_only_when_the_pdf_loses_protection(tmp_path, monkeypatch, capsysbinary):
    import io

    locked = tmp_path / "locked.pdf"
    with pikepdf.open(_make_pdf_with_payload(tmp_path)) as pdf:
        pdf.save(locked, encryption=pikepdf.Encryption(owner="owner", user="read"))
    original = locked.read_bytes()
    args = [str(locked), "-o", "-", "--quiet", "--min-input-mb", "10"]
    monkeypatch.setenv("HANKPDF_PASSWORD", "read")
    assert main(args) == 0
    copy = capsysbinary.readouterr()
    assert copy.out == original
    assert b"W-OUTPUT-NOT-ENCRYPTED" not in copy.err

    monkeypatch.setenv("HANKPDF_PASSWORD", "read")
    assert main([*args, "--pages", "1"]) == 0
    subset = capsysbinary.readouterr()
    assert subset.out.startswith(b"%PDF-")
    assert b"W-OUTPUT-NOT-ENCRYPTED" not in subset.out
    with pikepdf.open(io.BytesIO(subset.out), attempt_recovery=False) as pdf:
        assert len(pdf.pages) == 1
        assert not pdf.is_encrypted
    assert subset.err.count(b"W-OUTPUT-NOT-ENCRYPTED") == 1
    assert locked.read_bytes() == original


def _interrupt_staged_cleanup(monkeypatch):
    import signal

    from hankpdf.cli.main import _ChunkWriter

    cleanup = _ChunkWriter.cleanup

    def interrupt_cleanup(writer):
        cleanup(writer)
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)

    monkeypatch.setattr(_ChunkWriter, "cleanup", interrupt_cleanup)


@pytest.mark.integration
@pytest.mark.parametrize("delivery", ["whole", "split", "staged", "cleanup"])
def test_interrupt_after_decrypted_rename_warns_before_exit(
    tmp_path, monkeypatch, capsys, delivery
):
    import signal

    from hankpdf.cli import main as cli

    locked = tmp_path / "locked.pdf"
    with pikepdf.open(_make_pdf_with_payload(tmp_path)) as pdf:
        pdf.save(locked, encryption=pikepdf.Encryption(owner="owner", user="read"))
    original = locked.read_bytes()
    monkeypatch.setenv("HANKPDF_PASSWORD", "read")
    args = [str(locked), "-o", str(tmp_path / "out.pdf"), "--quiet", "--min-input-mb", "10"]
    if delivery == "whole":
        args.extend(["--pages", "1"])
    else:
        args.extend(["--max-output-mb", "0.0005"])
    if delivery in ("staged", "cleanup"):
        monkeypatch.setattr(cli, "_chunk_pad", lambda n: 4)

    replace = pathlib.Path.replace
    retained = []
    handlers = []
    write_line = cli._write_stderr

    def observe_warning(line):
        if "W-OUTPUT-NOT-ENCRYPTED" in line:
            handlers.append(signal.getsignal(signal.SIGINT))
        return write_line(line)

    monkeypatch.setattr(cli, "_write_stderr", observe_warning)

    if delivery == "cleanup":
        _interrupt_staged_cleanup(monkeypatch)

    def interrupt(path, target):
        result = replace(path, target)
        if target.parent == tmp_path and target.suffix == ".pdf":
            retained.append(target)
            if delivery != "cleanup":
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        return result

    monkeypatch.setattr(pathlib.Path, "replace", interrupt)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            main(args)
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, previous)
    assert capsys.readouterr().err.count("W-OUTPUT-NOT-ENCRYPTED") == 1
    # A full stderr pipe must still be interruptible.
    assert handlers == [signal.default_int_handler]
    assert locked.read_bytes() == original
    assert len(retained) == (3 if delivery == "cleanup" else 1)
    assert not list(tmp_path.glob("*.partial"))
    for path in retained:
        with pikepdf.open(path) as pdf:
            assert not pdf.is_encrypted
            assert len(pdf.pages) == 1
