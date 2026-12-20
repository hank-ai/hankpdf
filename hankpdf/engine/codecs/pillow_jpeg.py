"""The one Pillow JPEG encode of the engine, with an output buffer that is large enough.

Pillow encodes a JPEG with ``optimize=True`` or ``progressive=True`` in one
pass into one buffer: libjpeg cannot suspend there. Pillow sizes that
buffer at ``width x height`` bytes for a quality under 95 (``2 x width x
height`` at 95 and above). For an RGB image that is 0.33 (0.67) bytes per
sample. A detailed RGB image needs more. Measured on 450 x 390 RGB images
at 4:4:4 (2026-11-12, Pillow 12.2): noise of sigma 20 needs 0.45 bytes per
sample at quality 95; random 4-level, 16-level and 256-level images need
0.69 to 0.73 at quality 95 and up to 1.04 at quality 100. With the Pillow
buffer the save fails with ``OSError: broken data stream when writing
image file`` (libjpeg: "Suspension not allowed here"): the noise image at
quality 93 and 94, the random images from quality 80.

:func:`encode_jpeg` sets ``PIL.ImageFile.MAXBLOCK`` (the minimum buffer of
every Pillow save) to ``2 x`` the raw sample bytes plus 64 KiB for the one
save, and restores it after. 2 x is above every measured case (worst 1.04
at quality 100). The buffer is freed when the save returns.

Concurrency: ``MAXBLOCK`` is a module value of Pillow. A module lock holds
it for the whole save, so two threads of one process cannot restore it
under each other. A worker process compresses one page at a time and the
serial in-process path runs the pages one after the other, so the lock is
not contended in the engine; it only matters when a library caller runs
``compress`` from several threads. Each worker process has its own Pillow
module, so the value never crosses a process.
"""

from __future__ import annotations

import io
import threading
from functools import lru_cache
from typing import Final

from PIL import Image, ImageFile, JpegImagePlugin

#: The buffer of one save: this many times the raw sample bytes, plus slack.
BUFFER_SAMPLE_FACTOR: Final = 2
BUFFER_SLACK: Final = 65536

_MAXBLOCK_LOCK: Final = threading.Lock()


def jpeg_buffer_size(image: Image.Image) -> int:
    """Return the output buffer of one save of ``image``: 2 x its raw samples + 64 KiB."""
    channels = len(image.getbands())
    return BUFFER_SAMPLE_FACTOR * image.size[0] * image.size[1] * channels + BUFFER_SLACK


@lru_cache(maxsize=100)
def _standard_tables(quality: int) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Read this Pillow build's standard luminance and chrominance tables once per quality."""
    with Image.new("RGB", (8, 8)) as sample:
        data = encode_jpeg(sample, quality=quality, subsampling=0, optimize=False)
    with JpegImagePlugin.JpegImageFile(io.BytesIO(data)) as jpeg:
        return tuple(jpeg.quantization[0]), tuple(jpeg.quantization[1])


def encode_jpeg(
    image: Image.Image,
    *,
    quality: int | tuple[int, int],
    subsampling: int,
    optimize: bool = True,
    progressive: bool = False,
) -> bytes:
    """Encode ``image`` as a JPEG with Pillow and return the stream.

    The output buffer is :func:`jpeg_buffer_size` (see the module text).
    An encoder error still raises ``OSError``: the caller decides.
    """
    # Pillow interprets a numeric quality alongside explicit tables as a second
    # scaling factor. Its default (-1) writes our two standard tables verbatim.
    tables = None
    if isinstance(quality, tuple):
        tables = (_standard_tables(quality[0])[0], _standard_tables(quality[1])[1])
        quality = -1
    buf = io.BytesIO()
    with _MAXBLOCK_LOCK:
        previous = ImageFile.MAXBLOCK
        ImageFile.MAXBLOCK = max(previous, jpeg_buffer_size(image))
        try:
            image.save(
                buf,
                format="JPEG",
                quality=quality,
                qtables=tables,
                subsampling=subsampling,
                optimize=optimize,
                progressive=progressive,
            )
        finally:
            ImageFile.MAXBLOCK = previous
    return buf.getvalue()
