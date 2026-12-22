"""The CLI rejects invalid timeout values with exit code 40 before it reads the input."""

from __future__ import annotations

import pytest

from hankpdf.cli.main import main


@pytest.mark.parametrize(
    "flag",
    ["--per-page-timeout-seconds", "--total-timeout-seconds"],
)
@pytest.mark.parametrize("bad", ["0", "-1", "-100", "1" + "0" * 400])
def test_timeout_flag_rejects_invalid_seconds(flag: str, bad: str) -> None:
    """The parser rejects an integer that cannot represent a positive finite timeout."""
    with pytest.raises(SystemExit) as ex:
        main(["-", "-o", "-", flag, bad])
    # CLI usage errors exit with 40
    assert ex.value.code == 40


@pytest.mark.parametrize(
    "flag",
    ["--per-page-timeout-seconds", "--total-timeout-seconds"],
)
def test_timeout_flag_rejects_non_integer(flag: str) -> None:
    """Argparse must reject non-integer values (e.g., floats) with SystemExit(40)."""
    with pytest.raises(SystemExit) as ex:
        main(["/dev/null", "-o", "/tmp/nope.pdf", flag, "not-a-number"])
    assert ex.value.code == 40


def test_timeout_flags_accept_positive_int() -> None:
    """Positive int must pass parse-time validation.

    We probe the argparse layer directly via ``_parser().parse_args``
    so the test stays hermetic (no filesystem, no pipeline) and any
    downstream failure can't mask a regression in the parser.
    """
    from hankpdf.cli.main import _parser

    ns = _parser().parse_args(
        [
            "/dev/null",
            "-o",
            "/tmp/nope.pdf",
            "--per-page-timeout-seconds",
            "60",
            "--total-timeout-seconds",
            "600",
        ]
    )
    assert ns.per_page_timeout_seconds == 60
    assert ns.total_timeout_seconds == 600
