"""The diagnostic code reference must stay searchable as the CLI evolves."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from hankpdf.cli.warning_codes import CliErrorCode, CliWarningCode


def test_spec_lists_every_supported_cli_diagnostic() -> None:
    spec = Path(__file__).resolve().parents[2] / "docs" / "SPEC.md"
    documented = set(re.findall(r"^- `([EW]-[A-Z0-9-]+)`$", spec.read_text(), re.MULTILINE))
    assert documented == set(get_args(CliErrorCode)) | set(get_args(CliWarningCode))
