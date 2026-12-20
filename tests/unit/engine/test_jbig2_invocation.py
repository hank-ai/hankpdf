"""Check the encoder working directory and the macOS temporary path."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from hankpdf.engine.codecs import jbig2


def test_encode_passes_a_relative_name_and_runs_in_the_temp_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leptonica rewrites absolute ``/tmp`` paths on macOS, so pass none."""
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen["argv"] = argv
        seen["cwd"] = kwargs.get("cwd")
        seen["file_exists"] = (Path(str(kwargs.get("cwd"))) / argv[-1]).is_file()
        return subprocess.CompletedProcess(argv, 0, stdout=b"JB2DATA", stderr=b"")

    monkeypatch.setattr(jbig2, "_resolve_jbig2_bin", lambda: "/opt/fake/jbig2")
    monkeypatch.setattr(jbig2, "run_child", fake_run)

    out = jbig2.encode_1bit_jbig2(Image.new("1", (40, 30), 0))

    assert out == b"JB2DATA"
    assert seen["argv"][0] == "/opt/fake/jbig2"
    assert seen["argv"][1] == "-p"
    name = seen["argv"][-1]
    assert not Path(name).is_absolute()
    assert Path(name).name == name
    assert seen["cwd"] is not None
    assert seen["file_exists"] is True


@pytest.mark.skipif(sys.platform != "darwin", reason="the /tmp path rewrite is macOS-only")
@pytest.mark.skipif(shutil.which("jbig2") is None, reason="jbig2enc not installed")
def test_encode_works_when_the_temp_dir_is_under_slash_tmp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The encoder must work in /tmp on macOS."""
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")
    out = jbig2.encode_1bit_jbig2(Image.new("1", (400, 300), 0))
    assert len(out) > 0
