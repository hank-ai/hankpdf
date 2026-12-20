"""_atomic_write_bytes refuses to follow a pre-placed symlink."""

from __future__ import annotations

import os

import pytest

from hankpdf.utils.atomic import PARTIAL_SUFFIX, _atomic_write_bytes


@pytest.mark.skipif(os.name == "nt", reason="O_NOFOLLOW is POSIX-only")
def test_atomic_write_refuses_symlinked_partial_path(tmp_path) -> None:
    final = tmp_path / "out.pdf"
    partial = tmp_path / f"out.pdf{PARTIAL_SUFFIX}"
    bait = tmp_path / "bait.txt"
    bait.write_text("untouched")
    partial.symlink_to(bait)
    with pytest.raises(OSError):
        _atomic_write_bytes(final, b"hello")
    assert partial.is_symlink()
    assert bait.read_text() == "untouched"


def test_atomic_write_preserves_another_writers_partial(tmp_path) -> None:
    final = tmp_path / "out.pdf"
    partial = tmp_path / f"out.pdf{PARTIAL_SUFFIX}"
    final.write_bytes(b"complete")
    partial.write_bytes(b"busy")
    with pytest.raises(FileExistsError):
        _atomic_write_bytes(final, b"fresh")
    assert partial.read_bytes() == b"busy"
    assert final.read_bytes() == b"complete"
