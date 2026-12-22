"""CLI entry point smoke tests."""

from __future__ import annotations

import io

import pytest

from hankpdf import CompressOptions, __version__
from hankpdf.cli.main import EXIT_USAGE, _parser, _read_capped, main


def test_cli_version_flag(capsys) -> None:  # type: ignore[no-untyped-def]
    rc = main(["--version"])
    assert rc == 0
    out = capsys.readouterr().out
    assert __version__ in out


def test_cli_no_args_is_usage_error(capsys) -> None:  # type: ignore[no-untyped-def]
    """Invoking without INPUT + -o must return exit 40 (usage)."""
    rc = main([])
    assert rc == 40
    err = capsys.readouterr().err
    assert "required" in err.lower()


def test_cli_doctor_exits_0_and_prints_env(capsys) -> None:  # type: ignore[no-untyped-def]
    rc = main(["--doctor"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "hankpdf" in out
    assert "python" in out.lower()


@pytest.mark.parametrize(
    ("field", "flag"),
    [
        ("min_ratio", "--min-ratio"),
        ("min_image_byte_fraction", "--per-page-min-image-fraction"),
        ("min_input_mb", "--min-input-mb"),
        ("max_input_mb", "--max-input-mb"),
        (None, "--max-output-mb"),
    ],
)
def test_nonfinite_limits_fail_before_reading_input(field, flag, capsys):
    if field:
        with pytest.raises(ValueError, match=field):
            CompressOptions(**{field: 10**400})
    for raw in ("nan", "inf", "-inf", "1e400"):
        if field:
            with pytest.raises(ValueError, match=field):
                CompressOptions(**{field: float(raw)})
        with pytest.raises(SystemExit) as error:
            main(["-", "-o", "-", f"{flag}={raw}"])
        assert error.value.code == EXIT_USAGE
        message = capsys.readouterr().err
        assert flag in message
        assert "finite" in message


def test_large_finite_input_limit_does_not_request_a_buffer_of_that_size():
    from hankpdf.cli.main import _mb_to_bytes

    args = _parser().parse_args(["--max-input-mb", "1e308", "--max-output-mb", "1e308"])
    assert _read_capped(io.BytesIO(b"x"), _mb_to_bytes(args.max_input_mb)) == b"x"
    assert _mb_to_bytes(args.max_output_mb) > 1e308
    assert _mb_to_bytes(1 / 1024**2) == 1
    assert _read_capped(io.BytesIO(b"ab"), 0) == b"a"


def test_unrepresentable_integer_gives_an_option_error():
    from hankpdf import compress

    huge = 10**400
    with pytest.raises(ValueError, match="inplace_ssim_floor"):
        CompressOptions(inplace_ssim_floor=huge)
    for field in ("per_page_timeout_seconds", "total_timeout_seconds"):
        with pytest.raises(ValueError, match=field):
            compress(b"", CompressOptions(**{field: huge}))


def test_interruption_stays_an_exception_until_the_console(monkeypatch, capsys):
    import sys

    from hankpdf.cli import main as cli

    sentinel = "sensitive context"

    def stop(*args):
        raise KeyboardInterrupt(sentinel)

    monkeypatch.setattr(cli, "_main", stop)
    with pytest.raises(KeyboardInterrupt):
        cli.main([])
    assert cli.console() == 130
    captured = capsys.readouterr()
    assert not captured.out
    assert "[E-INTERRUPTED]" in captured.err
    assert sentinel not in captured.err
    assert "Traceback" not in captured.err
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", None)
        assert cli.console() == 130
    assert not capsys.readouterr().out


@pytest.mark.parametrize("payload", [b"0123456789", "ab\u00e9defg"])
def test_stdout_keeps_writing_and_refuses_stalled_output(monkeypatch, payload):
    import sys

    from hankpdf.cli.main import _write_stdout

    class ShortWriter:
        def __init__(self):
            self.buffer = self
            self.saved = payload[:0]
            self.stalled = False

        def flush(self):
            pass

        def write(self, data):
            if self.stalled:
                return None
            self.saved += data[:2]
            return min(2, len(data))

    stream = ShortWriter()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", stream)
        patch.setattr("hankpdf.cli.main._stdout_closed", lambda: None)
        assert _write_stdout(payload) is None
        assert stream.saved == payload
        stream.stalled = True
        assert isinstance(_write_stdout(payload), OSError)


def test_split_warnings_do_not_mask_an_interrupt_or_reach_stdout(monkeypatch, capsys):
    import sys

    from hankpdf.cli.main import _print_split_warnings
    from hankpdf.engine.chunking import Chunk

    meta = [Chunk(b"", (0,), ("link-destination-removed-1", "acroform-1"), pages_kept_whole=1)]

    def interrupt_during_split():
        try:
            raise KeyboardInterrupt
        finally:
            _print_split_warnings(meta, None)

    closed = io.StringIO()
    closed.close()
    with monkeypatch.context() as patch:
        for sink in (closed, None):
            patch.setattr(sys, "stderr", sink)
            with pytest.raises(KeyboardInterrupt):
                interrupt_during_split()
    assert not capsys.readouterr().out


def test_unbuffered_stdout_reports_the_bytes_delivered(monkeypatch):
    import sys

    from hankpdf.cli.main import _write_stdout

    received = bytearray()

    class ShortSink(io.RawIOBase):
        def writable(self):
            return True

        def write(self, data):
            received.extend(data[:2])
            return min(2, len(data))

    # Python uses a write-through text wrapper over a raw file with -u.
    with (
        io.TextIOWrapper(ShortSink(), encoding="utf-8", write_through=True) as output,
        monkeypatch.context() as patch,
    ):
        patch.setattr(sys, "stdout", output)
        text = '{"status":"ok","word":"caf\u00e9"}'
        assert _write_stdout(text) is None
        assert received == text.encode("utf-8")


def test_page_progress_can_close_after_interruption_at_first_write(monkeypatch):
    from tqdm import tqdm

    from hankpdf.cli.main import _page_progress

    bars = []

    def interrupt(bar, *args, **kwargs):
        if not bars:
            bars.append(bar)
            raise KeyboardInterrupt
        return True

    monkeypatch.setattr(tqdm, "display", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _page_progress("pages", 1)
    # The progress bar also calls close() from its destructor.
    bars[0].close()
