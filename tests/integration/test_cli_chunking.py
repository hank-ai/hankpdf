"""CLI-level integration tests for --max-output-mb."""

from __future__ import annotations

import pytest

from hankpdf.cli.main import main


def _make_big_pdf(tmp_path, n_pages: int = 4):  # type: ignore[no-untyped-def]
    from tests.product_fixtures import native_document

    path = tmp_path / "big.pdf"
    path.write_bytes(native_document(n_pages))
    return path


@pytest.mark.integration
def test_chunked_output_uses_zero_padded_1_indexed_names(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """With --max-output-mb triggering chunking, output files must be
    named {base}_NNN{ext} (zero-padded, 1-indexed). DCR Wave 1 flagged
    the 0-indexed no-pad form as sort-breaking past 9 chunks.

    Uses a tiny 0.0005 MB (about 500 bytes) cap to force chunking — each page
    serializes to several KB after compression, so we get one chunk
    per page.
    """
    in_path = _make_big_pdf(tmp_path, n_pages=4)
    out_path = tmp_path / "smol.pdf"
    rc = main(
        [
            str(in_path),
            "-o",
            str(out_path),
            "--max-output-mb",
            "0.0005",
            "--accept-drift",
            "--min-ratio",
            "0",  # blank-PDF test fixtures compress <1.5x
        ]
    )
    assert rc == 0, f"expected EXIT_OK=0, got {rc}"
    chunks = sorted(tmp_path.glob("smol_*.pdf"))
    assert len(chunks) >= 2, f"expected chunking; got {chunks}"
    for p in chunks:
        stem = p.stem
        suffix_chunk = stem.rsplit("_", 1)[-1]
        assert suffix_chunk.isdigit(), f"expected numeric suffix, got {stem}"
        assert len(suffix_chunk) == 3, f"expected 3-digit zero-pad, got {stem}"
    first_chunks = [p for p in chunks if p.stem.endswith("_001")]
    assert len(first_chunks) == 1, f"expected one _001 chunk; got chunks={chunks}"


@pytest.mark.integration
def test_chunked_output_warns_on_stale_siblings(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    """If a chunked write would leave stale _099 files from a prior run,
    warn the user. DCR Wave 1: silent stomp on pre-existing chunks is a
    correctness risk."""
    in_path = _make_big_pdf(tmp_path, n_pages=3)
    (tmp_path / "smol_099.pdf").write_bytes(b"stale data")
    out_path = tmp_path / "smol.pdf"
    rc = main(
        [
            str(in_path),
            "-o",
            str(out_path),
            "--max-output-mb",
            "0.0005",
            "--accept-drift",
            "--min-ratio",
            "0",  # blank-PDF test fixtures compress <1.5x
        ]
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "stale" in err.lower(), f"expected 'stale' in stderr warning; got: {err!r}"


@pytest.mark.integration
def test_max_output_mb_zero_rejected_at_parse_time(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    """--max-output-mb 0 is nonsense. argparse must reject at parse time
    via the _positive_float type validator (exits SystemExit(40)) rather
    than crashing at the end of a full pipeline run when
    split_pdf_by_size tries to build chunks for max_bytes=0.
    """
    in_path = _make_big_pdf(tmp_path, n_pages=1)
    out_path = tmp_path / "out.pdf"
    with pytest.raises(SystemExit) as exc_info:
        main([str(in_path), "-o", str(out_path), "--max-output-mb", "0"])
    assert exc_info.value.code == 40, (
        f"expected SystemExit(40) from argparse, got {exc_info.value.code}"
    )
    err = capsys.readouterr().err
    assert "--max-output-mb" in err


@pytest.mark.integration
def test_max_output_mb_negative_rejected(tmp_path) -> None:  # type: ignore[no-untyped-def]
    in_path = _make_big_pdf(tmp_path, n_pages=1)
    out_path = tmp_path / "out.pdf"
    with pytest.raises(SystemExit) as exc_info:
        main([str(in_path), "-o", str(out_path), "--max-output-mb", "-5"])
    assert exc_info.value.code == 40


@pytest.mark.integration
@pytest.mark.parametrize("value", ["1e-10", "0.0000001"])
def test_max_output_mb_rejects_tiny_values_at_parse_time(tmp_path, value: str) -> None:  # type: ignore[no-untyped-def]
    """Values where int(value * 1024 * 1024) == 0 must be rejected at parse time,
    not fail inside the pipeline.

    _positive_float accepts 1e-10 (> 0), then max_bytes = int(1e-10 * 1024**2)
    rounds to 0, and split_pdf_by_size raises a bare ValueError deep in the
    pipeline — the user got an EXIT_ENGINE_ERROR for a flag value that
    should have been rejected at the CLI.
    """
    in_path = _make_big_pdf(tmp_path, n_pages=1)
    out_path = tmp_path / "out.pdf"
    with pytest.raises(SystemExit) as ex:
        main([str(in_path), "-o", str(out_path), "--max-output-mb", value])
    assert ex.value.code == 40


@pytest.mark.integration
def test_chunk_pad_width_scales_beyond_999(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Streaming a four-digit chunk count gives every file the same sortable width."""
    from hankpdf.cli.main import _ChunkWriter
    from hankpdf.engine.chunking import Chunk
    from tests.product_fixtures import native_document

    page = native_document(1)
    chunks = (Chunk(page, (number,), ()) for number in range(1200))
    writer = _ChunkWriter(tmp_path / "smol.pdf", label=None, staged=True)
    try:
        assert writer.run([], chunks, n_pages=1200) is None
    finally:
        writer.cleanup()
    assert sorted(path.name for path in tmp_path.glob("*.pdf")) == [
        f"smol_{number:04}.pdf" for number in range(1, 1201)
    ]
    assert (tmp_path / "smol_0001.pdf").read_bytes() == page
    assert (tmp_path / "smol_1200.pdf").read_bytes() == page


@pytest.mark.integration
def test_single_chunk_oversize_warns(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    """When --max-output-mb is smaller than the compressed single page,
    the splitter returns 1 chunk but that chunk still exceeds the cap.
    The multi-chunk branch already warns about oversize chunks; the
    single-chunk branch silently honored neither the cap nor the
    warning. DCR Wave 2 flagged this — add a stderr warning."""
    in_path = _make_big_pdf(tmp_path, n_pages=1)
    out_path = tmp_path / "smol.pdf"
    # The cap is smaller than one serialized native page.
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
    assert rc == 0, f"expected EXIT_OK=0, got {rc}"
    err = capsys.readouterr().err
    assert "--max-output-mb" in err, f"expected --max-output-mb in warning; got: {err!r}"
    assert "exceed" in err.lower() or "over" in err.lower(), (
        f"expected 'exceed' or 'over' in warning; got: {err!r}"
    )


@pytest.mark.integration
def test_empty_pages_spec_on_pdf_returns_usage_exit(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    """Empty --pages in PDF output mode must return EXIT_USAGE=40,
    matching the image-export path. Previously this reached compress()
    which raised CompressError and routed to EXIT_ENGINE_ERROR=30."""
    in_path = _make_big_pdf(tmp_path, n_pages=2)
    out_path = tmp_path / "out.pdf"
    rc = main([str(in_path), "-o", str(out_path), "--pages", ""])
    assert rc == 40, f"expected EXIT_USAGE=40, got {rc}"
    err = capsys.readouterr().err
    assert "--pages" in err


@pytest.mark.integration
def test_first_staged_failure_counts_the_prefetched_chunk(tmp_path, capsys, monkeypatch) -> None:
    from hankpdf.cli.main import _ChunkWriter
    from hankpdf.engine.chunking import Chunk

    def fail(*args):
        msg = "storage unavailable"
        raise OSError(msg)

    monkeypatch.setattr("hankpdf.cli.main._atomic_write_bytes", fail)
    writer = _ChunkWriter(tmp_path / "doc.pdf", label=None, staged=True)
    chunks = (Chunk(b"pdf", (i,), ()) for i in range(1000))
    try:
        assert writer.run([next(chunks), next(chunks)], chunks, 1000) == 30
    finally:
        writer.cleanup()
    assert "0/1000" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


@pytest.mark.integration
def test_termination_unwinds_staged_files_and_restores_handler(tmp_path, monkeypatch) -> None:
    import os
    import signal

    from hankpdf.cli.main import _ChunkWriter, _finish_split_on_termination

    if os.name != "posix":
        pytest.skip("POSIX SIGTERM")
    previous = signal.getsignal(signal.SIGTERM)
    delivered = []
    monkeypatch.setattr(signal, "raise_signal", delivered.append)

    def stage_and_interrupt():
        with _finish_split_on_termination():
            writer = _ChunkWriter(tmp_path / "doc.pdf", None, staged=True)
            try:
                (writer.stage_dir / "1.pdf").write_bytes(b"staged")
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            finally:
                writer.cleanup()

    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with pytest.raises(SystemExit):
            stage_and_interrupt()
        assert not list(tmp_path.iterdir())
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        assert delivered == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, previous)


@pytest.mark.integration
@pytest.mark.parametrize("staged", [False, True])
def test_termination_at_first_rename_counts_only_published_chunk(
    tmp_path, monkeypatch, staged
) -> None:
    import signal
    from pathlib import Path

    from hankpdf.cli.main import _ChunkWriter
    from hankpdf.engine.chunking import Chunk

    writer = _ChunkWriter(tmp_path / "out.pdf", None, staged=staged)
    original = Path.replace

    def interrupt(path, target):
        result = original(path, target)
        if target.parent == tmp_path:
            writer.termination.terminate(signal.SIGTERM, None)
        return result

    monkeypatch.setattr(Path, "replace", interrupt)
    stream = (Chunk(b"complete", (i,), ()) for i in range(2))
    try:
        with pytest.raises(SystemExit):
            writer.run([], stream, 2)
    finally:
        writer.cleanup()
    assert writer.published == 1
    assert (tmp_path / "out_001.pdf").read_bytes() == b"complete"
    assert not (tmp_path / "out_002.pdf").exists()
