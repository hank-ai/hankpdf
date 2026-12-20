"""The catalog of page structures that the engine can write.

The reader matrix (``tests/integration/test_variant_matrix.py``) renders
one fixture for each variant in this catalog with two independent PDF
renderers. The catalog comes from the code, not from a list typed by hand:

- The routes are the values of :class:`hankpdf.engine.strategy.PageStrategy`.
  :func:`hankpdf.engine.strategy.classify_page` tells which routes have
  pictures, and the route sets of that module tell which routes have a
  background image or a flat paper rectangle. ``ALREADY_OPTIMIZED`` is the
  verbatim route: the page goes to the output as it is.
- The codecs and the colour modes are the values of the composer types
  :data:`hankpdf.engine.compose.BgCodec` and
  :data:`hankpdf.engine.compose.BgColorMode`.
- The JPEG storage forms are the values of
  :data:`hankpdf.engine.compose.JpegStorage`: the plain ``/DCTDecode``
  stream, and the same stream under Flate (``[/FlateDecode /DCTDecode]``).
  The axis applies only to the JPEG codec.
- The background resolutions are the full layer and the divisors in
  :data:`hankpdf.engine.background.COARSE_BACKGROUND_DIVISORS`.
- The mask codings are the two filters of the composer mask writer: JBIG2,
  and the Flate fallback that it uses when the JBIG2 encoder is not
  available.
- The ink styles cover the mask XObject names of
  :data:`hankpdf.engine.compose.COMPOSED_NAME_FAMILIES`: one ``MASK``, one
  ``MASK`` in a colour that is not black, ``MASK`` with several ``INK<k>``
  masks stacked over it, and ``MASK`` with one small cropped ``INK<k>``.
- The placements are the four ``/Rotate`` values that
  :func:`hankpdf.engine.assembly.recompose_matrix` handles, each without and
  with a crop box that has a non-zero origin.

Not every combination exists (a blank page has no codec, a photo-only page
has no mask). :func:`possible_variants` lists every combination that the
code can produce. That product is too large to render in a few minutes,
so :func:`catalog` keeps a pruned set of LANES. Each lane crosses one
group of axes and keeps the default value on the other axes. The unit
tests prove that each value of each axis is in at least one catalog
variant.

EXTENSION POINT. A new family of page structures (for example the in-place
image path, which re-encodes the existing images where they are) adds its
variants with :func:`register_family`, and adds a fixture builder for the
family in ``scripts/make_variant_fixtures.py`` (``BUILDERS``). The guard
test fails when a family has no builder or a builder has no family.
"""

from __future__ import annotations

import ast
import inspect
import itertools
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, get_args

from hankpdf.engine.background import COARSE_BACKGROUND_DIVISORS
from hankpdf.engine.compose import BgCodec, BgColorMode, JpegStorage
from hankpdf.engine.strategy import (
    BACKGROUND_ROUTES,
    FLAT_PAPER_ROUTES,
    PageStrategy,
    classify_page,
)

MaskCoding = Literal["jbig2", "flate"]
InkStyle = Literal["single", "colour", "stacked", "cropped"]

#: The family of every structure that the composer and the assembly write.
COMPOSED_FAMILY: Final = "composed"

#: The route of a page that goes to the output as it is.
VERBATIM_ROUTE: Final = PageStrategy.ALREADY_OPTIMIZED

CODECS: Final[tuple[BgCodec, ...]] = get_args(BgCodec)
COLOUR_MODES: Final[tuple[BgColorMode, ...]] = get_args(BgColorMode)
JPEG_STORAGES: Final[tuple[JpegStorage, ...]] = get_args(JpegStorage)
#: 1 is the full background layer; the others are the coarse divisors.
BACKGROUND_DIVISORS: Final[tuple[int, ...]] = (1, *COARSE_BACKGROUND_DIVISORS)
MASK_CODINGS: Final[tuple[MaskCoding, ...]] = get_args(MaskCoding)
INK_STYLES: Final[tuple[InkStyle, ...]] = get_args(InkStyle)
#: The number of ink masks that each style writes (``MASK`` plus ``INK<k>``).
INK_LAYER_COUNTS: Final[dict[InkStyle, int]] = {
    "single": 1,
    "colour": 1,
    "stacked": 3,
    "cropped": 2,
}
#: Picture crops on a route with pictures: one, or several (``PIC<k>``).
PICTURE_COUNTS: Final[tuple[int, ...]] = (1, 2)
ROTATIONS: Final[tuple[int, ...]] = (0, 90, 180, 270)


def _picture_routes() -> frozenset[PageStrategy]:
    """Return the routes that the router gives to a page with picture regions."""
    return frozenset(
        classify_page(pictures_dominate=False, has_pictures=True, has_ink=ink, flat_paper=flat)
        for ink, flat in itertools.product((False, True), repeat=2)
    )


#: Routes that draw cropped picture images.
PICTURE_ROUTES: Final = _picture_routes()
#: Routes that paint one or more 1-bit ink masks.
MASK_ROUTES: Final = BACKGROUND_ROUTES | FLAT_PAPER_ROUTES
#: Routes that draw one continuous-tone image of the full page.
FULL_IMAGE_ROUTES: Final = frozenset({PageStrategy.PHOTO_ONLY})
#: Routes that the composer builds (all routes but the verbatim one).
COMPOSED_ROUTES: Final = frozenset(PageStrategy) - {VERBATIM_ROUTE}


@dataclass(frozen=True)
class Variant:
    """One page structure that the engine can write.

    ``None`` on an axis means that the axis does not apply to the route.
    ``family`` selects the fixture builder. ``lane`` names the pruning lane
    that put the variant in the catalog. ``detail`` is free for a family
    whose structures need an axis that this class does not have (for
    example the source image kind of the in-place path); it goes into the
    id when it is set.
    """

    route: PageStrategy
    codec: BgCodec | None = None
    #: Set only for the JPEG codec.
    jpeg_storage: JpegStorage | None = None
    colour: BgColorMode | None = None
    bg_divisor: int | None = None
    mask_coding: MaskCoding | None = None
    ink: InkStyle | None = None
    pictures: int = 0
    text_layer: bool = False
    rotate: int = 0
    crop: bool = False
    family: str = COMPOSED_FAMILY
    lane: str = ""
    detail: str = ""
    #: The stream form of an in-place variant (``INPLACE_FAMILY`` only).
    inplace: InplaceForm | None = None

    @property
    def id(self) -> str:
        """Return the stable id: the route and each axis that applies, in a fixed order.

        The id of a variant outside the composed family starts with its
        family. Such a variant names its route only when it is not the
        verbatim route.
        """
        parts = self._head_parts()
        parts.extend(self._codec_parts())
        if self.colour is not None:
            parts.append("grey" if self.colour == "grayscale" else self.colour)
        if self.bg_divisor is not None:
            parts.append("bgfull" if self.bg_divisor == 1 else f"bg1of{self.bg_divisor}")
        if self.mask_coding is not None:
            parts.append(self.mask_coding)
        if self.ink is not None:
            parts.append(f"ink{self.ink}")
        if self.route in PICTURE_ROUTES:
            parts.append(f"pic{self.pictures}")
        if self.route is not VERBATIM_ROUTE:
            parts.append("text" if self.text_layer else "notext")
        parts.append(f"rot{self.rotate}")
        if self.crop:
            parts.append("crop")
        return "-".join(parts)

    def _head_parts(self) -> list[str]:
        """Return the id parts of the family, the route and the detail."""
        if self.family == COMPOSED_FAMILY:
            parts = ["verbatim" if self.route is VERBATIM_ROUTE else self.route.value]
        else:
            parts = [self.family]
            if self.route is not VERBATIM_ROUTE:
                parts.append(self.route.value)
        if self.detail:
            parts.append(self.detail)
        return parts

    def _codec_parts(self) -> list[str]:
        """Return the id parts of the codec and the JPEG storage form."""
        if self.codec is None:
            return []
        # The plain JPEG form adds no part, so the ids of the plain variants stay.
        return [self.codec, "flatewrap"] if self.jpeg_storage == "flate-dct" else [self.codec]

    @property
    def probes(self) -> tuple[str, ...]:
        """Return the reader differences that this variant exercises."""
        checks = (
            ("jpeg2000-decoder", self.codec == "jpeg2000"),
            ("flate-over-dct-filter-chain", self.jpeg_storage == "flate-dct"),
            ("imagemask-colour-fill", self.ink in {"colour", "stacked", "cropped"}),
            ("stacked-masks", self.ink == "stacked"),
            ("cropped-mask-placement", self.ink in {"stacked", "cropped"}),
            ("jbig2-decoder", self.mask_coding == "jbig2"),
            ("coarse-background-interpolation", (self.bg_divisor or 1) > 1),
            (
                "upsampled-image-interpolation",
                self.route in PICTURE_ROUTES or self.route in FULL_IMAGE_ROUTES,
            ),
            ("rotation", self.rotate != 0),
            ("crop-box-origin", self.crop),
            ("invisible-text", self.text_layer),
        )
        found = tuple(name for name, hit in checks if hit)
        return found + (self.inplace.probes if self.inplace is not None else ())


def default_variant(route: PageStrategy) -> Variant:
    """Return the variant of ``route`` with the default value on every axis that applies."""
    image = route in BACKGROUND_ROUTES or route in PICTURE_ROUTES or route in FULL_IMAGE_ROUTES
    return Variant(
        route=route,
        codec="jpeg" if image else None,
        jpeg_storage="dct" if image else None,
        colour="rgb" if route in BACKGROUND_ROUTES or route in FULL_IMAGE_ROUTES else None,
        bg_divisor=1 if route in BACKGROUND_ROUTES else None,
        mask_coding="jbig2" if route in MASK_ROUTES else None,
        ink="single" if route in MASK_ROUTES else None,
        pictures=PICTURE_COUNTS[0] if route in PICTURE_ROUTES else 0,
    )


def _axis_values(route: PageStrategy) -> dict[str, tuple[Any, ...]]:
    """Return the values of each axis that ``route`` can take."""
    base = default_variant(route)
    composed = route in COMPOSED_ROUTES
    return {
        "codec": CODECS if base.codec is not None else (None,),
        "jpeg_storage": JPEG_STORAGES if base.jpeg_storage is not None else (None,),
        "colour": COLOUR_MODES if base.colour is not None else (None,),
        "bg_divisor": BACKGROUND_DIVISORS if base.bg_divisor is not None else (None,),
        "mask_coding": MASK_CODINGS if base.mask_coding is not None else (None,),
        "ink": INK_STYLES if base.ink is not None else (None,),
        "pictures": PICTURE_COUNTS if route in PICTURE_ROUTES else (0,),
        "text_layer": (False, True) if composed else (False,),
        "rotate": ROTATIONS,
        "crop": (False, True),
    }


def possible_variants() -> Iterator[Variant]:
    """Yield every combination of axis values that the code can produce."""
    for route in PageStrategy:
        axes = _axis_values(route)
        names = list(axes)
        for values in itertools.product(*(axes[n] for n in names)):
            fields: dict[str, Any] = dict(zip(names, values, strict=True))
            if fields["codec"] not in {"jpeg", None} and fields["jpeg_storage"] is not None:
                # The storage axis applies only to JPEG: one variant per codec.
                if fields["jpeg_storage"] != JPEG_STORAGES[0]:
                    continue
                fields["jpeg_storage"] = None
            yield replace(default_variant(route), **fields)


# ── The pruned catalog ───────────────────────────────────────────────────


def _lane(name: str, variants: Iterable[Variant]) -> Iterator[Variant]:
    for v in variants:
        yield replace(v, lane=name)


def _with_codec(variant: Variant, codec: BgCodec | None) -> Variant:
    """Return ``variant`` with ``codec``; the JPEG storage axis applies only to JPEG."""
    storage = (variant.jpeg_storage or JPEG_STORAGES[0]) if codec == "jpeg" else None
    return replace(variant, codec=codec, jpeg_storage=storage)


def _route_lane() -> Iterator[Variant]:
    """Each route with each codec that it uses (the defaults on the other axes)."""
    for route in sorted(PageStrategy, key=lambda r: r.value):
        for codec in _axis_values(route)["codec"]:
            yield _with_codec(default_variant(route), codec)


def _background_lane() -> Iterator[Variant]:
    """The background routes: codec x colour x background resolution."""
    for route in sorted(BACKGROUND_ROUTES - PICTURE_ROUTES, key=lambda r: r.value):
        for codec, colour, divisor in itertools.product(CODECS, COLOUR_MODES, BACKGROUND_DIVISORS):
            yield replace(
                _with_codec(default_variant(route), codec), colour=colour, bg_divisor=divisor
            )


def _ink_lane() -> Iterator[Variant]:
    """The flat-paper text route: ink style x mask coding. The background route: stacked masks."""
    for route in sorted(FLAT_PAPER_ROUTES - PICTURE_ROUTES, key=lambda r: r.value):
        for ink, coding in itertools.product(INK_STYLES, MASK_CODINGS):
            yield replace(default_variant(route), ink=ink, mask_coding=coding)
    for route in sorted(BACKGROUND_ROUTES - PICTURE_ROUTES, key=lambda r: r.value):
        for coding in MASK_CODINGS:
            yield replace(default_variant(route), ink="stacked", mask_coding=coding)


def _picture_lane() -> Iterator[Variant]:
    """The picture routes: picture count x codec."""
    for route in sorted(PICTURE_ROUTES, key=lambda r: r.value):
        for count, codec in itertools.product(PICTURE_COUNTS, CODECS):
            yield replace(_with_codec(default_variant(route), codec), pictures=count)


def _storage_lane() -> Iterator[Variant]:
    """Each route that draws a JPEG image, with each JPEG storage form."""
    for route in sorted(PageStrategy, key=lambda r: r.value):
        base = default_variant(route)
        if base.jpeg_storage is None:
            continue
        for storage in JPEG_STORAGES:
            yield replace(base, jpeg_storage=storage)


def _photo_lane() -> Iterator[Variant]:
    """The full-image routes: codec x colour."""
    for route in sorted(FULL_IMAGE_ROUTES, key=lambda r: r.value):
        for codec, colour in itertools.product(CODECS, COLOUR_MODES):
            yield replace(_with_codec(default_variant(route), codec), colour=colour)


def _text_layer_lane() -> Iterator[Variant]:
    """Each composed route with the invisible text layer."""
    for route in sorted(COMPOSED_ROUTES, key=lambda r: r.value):
        yield replace(default_variant(route), text_layer=True)


#: The routes that the placement lane crosses with each placement: the
#: flat-paper text route, the richest background route, and the verbatim route.
_PLACEMENT_ROUTES: Final = (
    PageStrategy.TEXT_ONLY,
    PageStrategy.MIXED_AND_PICTURES,
    VERBATIM_ROUTE,
)


def _placement_lane() -> Iterator[Variant]:
    """Three routes x each rotation, without and with a crop box (stacked ink, two pictures)."""
    for route in _PLACEMENT_ROUTES:
        base = default_variant(route)
        if route in MASK_ROUTES:
            base = replace(base, ink="stacked")
        if route in PICTURE_ROUTES:
            base = replace(base, pictures=PICTURE_COUNTS[-1])
        for rotate, crop in itertools.product(ROTATIONS, (False, True)):
            yield replace(base, rotate=rotate, crop=crop)


#: The lanes of the composed family, in catalog order.
_COMPOSED_LANES: Final[tuple[tuple[str, Callable[[], Iterator[Variant]]], ...]] = (
    ("route", _route_lane),
    ("background", _background_lane),
    ("ink", _ink_lane),
    ("pictures", _picture_lane),
    ("storage", _storage_lane),
    ("photo", _photo_lane),
    ("text-layer", _text_layer_lane),
    ("placement", _placement_lane),
)


def _composed_family() -> Iterator[Variant]:
    for name, lane in _COMPOSED_LANES:
        yield from _lane(name, lane())


# ── The in-place family ──────────────────────────────────────────────────
#
# The in-place path (hankpdf.engine.inplace) keeps the page and writes new
# streams for its images. The forms that a reader must decode come from that
# module:
#
# - the replace reasons are its ``REPLACE_*`` constants;
# - the output filter chains and the predictors are the literal values of
#   the ``StreamEdit(filter=...)`` calls and of the ``("/Predictor", n)``
#   entries in its source (read with ``ast``, see
#   :func:`inplace_output_filter_chains`);
# - the colour forms are the values of ``inplace._PIL_MODES``, and for RGB
#   the chroma subsamplings that ``inplace.settings_from_options`` lets a
#   mode search;
# - the JPEG scan forms are the baseline and the progressive stream that
#   ``inplace._jpeg_edit`` compares;
# - the bitonal sources are the inputs of ``inplace._decide_bitonal``: a
#   1-bit image through a lossless filter, a CCITT image, and an
#   ``/ImageMask`` stencil;
# - an image in a Form XObject (the edit follows its resource path), and two
#   images that the path keeps as they are and that must still render
#   (``KEEP_INDEXED`` and ``KEEP_INLINE``). Every in-place page also draws
#   vector text and paths over its image.
#
# Each variant is a small input page that ``compress()`` takes in place.
# The fixture builder asserts that the output holds the claimed form.

INPLACE_FAMILY: Final = "inplace"

InplaceCodec = Literal["jpeg", "flate", "jbig2", "indexed"]
JpegScan = Literal["baseline", "progressive"]
Predictor = Literal["none", "png"]
BitonalSource = Literal["flate", "ccitt", "imagemask"]
InplacePlacement = Literal["page", "form"]

JPEG_SCANS: Final[tuple[JpegScan, ...]] = get_args(JpegScan)
PREDICTORS: Final[tuple[Predictor, ...]] = get_args(Predictor)
BITONAL_SOURCES: Final[tuple[BitonalSource, ...]] = get_args(BitonalSource)
#: The PNG predictor value that ``Predictor = "png"`` stands for.
PNG_PREDICTOR: Final = 15
_STORAGE_CHAINS: Final[dict[JpegStorage, tuple[str, ...]]] = {
    "dct": ("/DCTDecode",),
    "flate-dct": ("/FlateDecode", "/DCTDecode"),
}
_CHROMA_NAMES: Final[dict[int, str]] = {0: "444", 1: "422", 2: "420"}
_GREY_RGB_CMYK: Final[dict[str, str]] = {"L": "grey", "RGB": "rgb", "CMYK": "cmyk"}

#: JPEG forms (colour, scan, storage) that no generated input reached through
#: compress(). The engine stores the smallest of four forms, so the input
#: content decides the form. Measured 2026-11-12 with JPEG sources of
#: quality 95: about 170 grey and RGB inputs (32 x 24 to 450 x 390 samples,
#: noise sigma 0 to 20, with and without 2-pixel colour stripes) gave no
#: plain 4:2:0 baseline stream; 17 CMYK inputs gave no progressive stream
#: under Flate (10 of the 16 that varied size and noise were kept by the
#: CMYK render check).
INPLACE_JPEG_UNREACHED: Final[frozenset[tuple[str, str, str]]] = frozenset(
    {("rgb420", "baseline", "dct"), ("cmyk", "progressive", "flate-dct")}
)


@dataclass(frozen=True)
class InplaceForm:
    """One stream form that the in-place path writes, or one image that it keeps.

    ``reason`` is the ``REPLACE_*`` or ``KEEP_*`` code of the image. ``None``
    on another field means that the variant does not claim that axis.
    """

    slug: str
    reason: str
    codec: InplaceCodec | None = None
    colour: str | None = None  # grey, rgb420, rgb444, rgb (lossless), cmyk
    scan: JpegScan | None = None
    storage: JpegStorage | None = None
    predictor: Predictor | None = None
    bitonal: BitonalSource | None = None
    smask: bool = False
    placement: InplacePlacement = "page"
    #: Indexed forms: the bits per index, the base colour space (grey, rgb,
    #: icc1, icc3), an image width whose rows end inside a byte, a
    #: downsample before the palette.
    bits: int | None = None
    base: str | None = None
    odd_width: bool = False
    downsampled: bool = False

    @property
    def filters(self) -> tuple[str, ...] | None:
        """Return the claimed output filter chain, or None when the variant does not claim one."""
        if self.codec == "jpeg":
            return None if self.storage is None else _STORAGE_CHAINS[self.storage]
        if self.codec in {"flate", "indexed"}:
            return ("/FlateDecode",)
        if self.codec == "jbig2":
            return ("/JBIG2Decode",)
        return None

    @property
    def probes(self) -> tuple[str, ...]:
        """Return the reader differences that this form exercises."""
        checks = (
            ("inplace-jpeg-decoder", self.codec == "jpeg"),
            ("progressive-jpeg", self.scan == "progressive"),
            ("flate-over-dct-filter-chain", self.storage == "flate-dct"),
            ("cmyk-jpeg-decode-array", self.codec == "jpeg" and self.colour == "cmyk"),
            ("png-predictor", self.predictor == "png"),
            ("jbig2-decoder", self.codec == "jbig2"),
            ("imagemask-colour-fill", self.bitonal == "imagemask"),
            ("matched-soft-mask", self.smask),
            ("form-xobject-image", self.placement == "form"),
            ("indexed-lookup", self.codec == "indexed"),
            ("index-bits-below-8", self.bits is not None and self.bits < 8),  # noqa: PLR2004
            ("index-row-padding", self.odd_width),
            ("icc-based-indexed-base", (self.base or "").startswith("icc")),
            ("kept-image", self.codec is None),
        )
        return tuple(name for name, hit in checks if hit)


def _inplace_module() -> Any:
    from hankpdf.engine import inplace  # noqa: PLC0415 - the module is large; load it on use

    return inplace


def inplace_replace_reasons() -> frozenset[str]:
    """Return every ``REPLACE_*`` code of :mod:`hankpdf.engine.inplace`."""
    module = _inplace_module()
    return frozenset(v for k, v in vars(module).items() if k.startswith("REPLACE_"))


def _literal(node: ast.expr, namespace: dict[str, Any]) -> Any:
    """Return the value of a string, a module name or a tuple of them; None for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and isinstance(namespace.get(node.id), str):
        return namespace[node.id]
    if isinstance(node, ast.Tuple):
        items = [_literal(e, namespace) for e in node.elts]
        return None if any(i is None for i in items) else tuple(items)
    return None


def _inplace_ast() -> tuple[ast.Module, dict[str, Any]]:
    module = _inplace_module()
    return ast.parse(inspect.getsource(module)), vars(module)


def inplace_output_filter_chains() -> frozenset[tuple[str, ...]]:
    """Return the output filter chains that the in-place module writes.

    They are the literal ``filter=`` values of its ``StreamEdit(...)`` calls.
    A call that copies the filter of another edit (``filter=edit.filter``)
    adds no new chain.
    """
    tree, namespace = _inplace_ast()
    chains: set[tuple[str, ...]] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "StreamEdit"):
            continue
        for kw in node.keywords:
            value = _literal(kw.value, namespace) if kw.arg == "filter" else None
            if isinstance(value, str):
                chains.add((value,))
            elif isinstance(value, tuple):
                chains.add(value)
    return frozenset(chains)


def inplace_predictors() -> frozenset[int]:
    """Return the ``/Predictor`` values that the in-place module writes."""
    tree, namespace = _inplace_ast()
    found: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Tuple)
            and len(node.elts) == 2  # noqa: PLR2004 - a (key, value) pair
            and _literal(node.elts[0], namespace) == "/Predictor"
            and isinstance(node.elts[1], ast.Constant)
            and isinstance(node.elts[1].value, int)
        ):
            found.add(node.elts[1].value)
    return frozenset(found)


def inplace_colours() -> tuple[str, ...]:
    """Return the colour forms of the in-place JPEG path: grey, each RGB chroma, CMYK.

    The modes come from ``inplace._PIL_MODES``. The RGB chroma subsamplings
    are those that ``inplace.settings_from_options`` lets each mode search.
    """
    from hankpdf import _CHROMA_TO_PIL  # noqa: PLC0415 - the package imports the engine
    from hankpdf.engine.profile import resolve_background_profile  # noqa: PLC0415
    from hankpdf.types import CompressOptions, Mode  # noqa: PLC0415

    module = _inplace_module()
    chroma: set[int] = set()
    for mode in get_args(Mode):
        options = CompressOptions(mode=mode)
        pil = _CHROMA_TO_PIL[resolve_background_profile(options)[1]]
        chroma.update(
            module.settings_from_options(options, chroma_subsampling=pil).chroma_candidates
        )
    out: list[str] = []
    for pil_mode in module._PIL_MODES.values():  # noqa: SLF001 - the module's own mode table
        name = _GREY_RGB_CMYK[pil_mode]
        if name == "rgb":
            out.extend(f"rgb{_CHROMA_NAMES[c]}" for c in sorted(chroma, reverse=True))
        else:
            out.append(name)
    return tuple(out)


def inplace_jpeg_storages() -> tuple[JpegStorage, ...]:
    """Return the JPEG storage forms that the in-place module writes (a chain that ends in DCT)."""
    chains = inplace_output_filter_chains()
    return tuple(s for s, chain in _STORAGE_CHAINS.items() if chain in chains)


def _inplace_jpeg_lane() -> Iterator[InplaceForm]:
    """Each colour x scan x storage form of a re-quantised JPEG, but the unreached ones."""
    reason = _inplace_module().REPLACE_JPEG_REQUANTISED
    for colour, scan, storage in itertools.product(
        inplace_colours(), JPEG_SCANS, inplace_jpeg_storages()
    ):
        if (colour, scan, storage) in INPLACE_JPEG_UNREACHED:
            continue
        slug = f"{reason}-{colour}-{scan}-{storage.replace('-', '')}"
        yield InplaceForm(
            slug=slug, reason=reason, codec="jpeg", colour=colour, scan=scan, storage=storage
        )


def _inplace_reason_lane() -> Iterator[InplaceForm]:
    """The JPEG replace reasons that the JPEG lane does not prove: a downsample, a lossless source."""
    module = _inplace_module()
    for reason in (module.REPLACE_JPEG_DOWNSAMPLED, module.REPLACE_LOSSLESS_TO_JPEG):
        yield InplaceForm(
            slug=f"{reason}-rgb",
            reason=reason,
            codec="jpeg",
            colour="rgb420",
            downsampled=reason == module.REPLACE_JPEG_DOWNSAMPLED,
        )


def _inplace_lossless_lane() -> Iterator[InplaceForm]:
    """Each colour x predictor form of a lossless re-encode."""
    reason = _inplace_module().REPLACE_LOSSLESS_REDEFLATED
    colours = dict.fromkeys(c.removesuffix("420").removesuffix("444") for c in inplace_colours())
    for colour, predictor in itertools.product(colours, PREDICTORS):
        if colour == "cmyk" and predictor == "png":
            continue  # the PNG form is for 8-bit grey and RGB only (inplace._png_idat)
        yield InplaceForm(
            slug=f"{reason}-{colour}-{predictor}",
            reason=reason,
            codec="flate",
            colour=colour,
            predictor=predictor,
        )


def _inplace_bitonal_lane() -> Iterator[InplaceForm]:
    """Each bitonal source re-encoded as lossless generic JBIG2."""
    reason = _inplace_module().REPLACE_JBIG2
    for source in BITONAL_SOURCES:
        yield InplaceForm(slug=f"{reason}-{source}", reason=reason, codec="jbig2", bitonal=source)


def _inplace_structure_lane() -> Iterator[InplaceForm]:
    """A downsampled image with its soft mask, an image in a form, two kept images."""
    module = _inplace_module()
    yield InplaceForm(
        slug="smask-pair-downsampled",
        reason=module.REPLACE_LOSSLESS_TO_JPEG,
        codec="jpeg",
        colour="rgb420",
        smask=True,
        downsampled=True,
    )
    yield InplaceForm(
        slug="form-xobject",
        reason=module.REPLACE_LOSSLESS_TO_JPEG,
        codec="jpeg",
        colour="rgb420",
        placement="form",
    )
    for keep in (module.KEEP_INDEXED, module.KEEP_INLINE):
        yield InplaceForm(slug=f"kept-{keep}", reason=keep)


def inplace_index_bits() -> tuple[int, ...]:
    """Return the bits per index that the in-place Indexed forms use (``inplace._index_bits``)."""
    index_bits = _inplace_module()._index_bits  # noqa: SLF001 - the module's own rule
    return tuple(sorted({index_bits(c) for c in range(1, 257)}))


def inplace_indexed_bases() -> tuple[str, ...]:
    """Return the base colour spaces of an in-place Indexed form.

    The lossless branch takes grey and RGB images (not CMYK): the device
    spaces DeviceGray and DeviceRGB, and an ICCBased space with N = 1 or 3.
    """
    module = _inplace_module()
    components = module._DEVICE_COMPONENTS  # noqa: SLF001 - the module's own table
    out = [n for n, c in (("grey", 1), ("rgb", 3)) if c in components.values()]
    out += [f"icc{n}" for n in (1, 3)]
    return tuple(out)


def _indexed(slug: str, **kwargs: Any) -> InplaceForm:
    reason = _inplace_module().REPLACE_LOSSLESS_TO_INDEXED
    return InplaceForm(slug=f"{reason}-{slug}", reason=reason, codec="indexed", **kwargs)


def _inplace_indexed_lane() -> Iterator[InplaceForm]:
    """The exact Indexed form: bits x predictor, each base, odd widths, a soft mask, a downsample."""
    bits_values = inplace_index_bits()
    for bits, predictor in itertools.product(bits_values, PREDICTORS):
        yield _indexed(f"rgb-{bits}bit-{predictor}", base="rgb", bits=bits, predictor=predictor)
    for base in inplace_indexed_bases():
        if base != "rgb":
            yield _indexed(f"{base}-2bit-none", base=base, bits=2, predictor="none")
    for bits in bits_values:
        if bits < 8:  # noqa: PLR2004 - an 8-bit row always ends on a byte
            yield _indexed(
                f"rgb-{bits}bit-none-oddwidth",
                base="rgb",
                bits=bits,
                predictor="none",
                odd_width=True,
            )
    yield _indexed("rgb-smask", base="rgb", smask=True)
    yield _indexed("rgb-downsampled", base="rgb", downsampled=True)


def _inplace_quantised_lane() -> Iterator[InplaceForm]:
    """The quantised Indexed form: an RGB source, with a soft mask, on an ICCBased base."""
    reason = _inplace_module().REPLACE_LOSSLESS_TO_QUANTISED
    for suffix, base, smask in (
        ("rgb", "rgb", False),
        ("rgb-smask", "rgb", True),
        ("icc3", "icc3", False),
    ):
        yield InplaceForm(
            slug=f"{reason}-{suffix}", reason=reason, codec="indexed", base=base, smask=smask
        )


_INPLACE_LANES: Final[tuple[tuple[str, Callable[[], Iterator[InplaceForm]]], ...]] = (
    ("inplace-jpeg", _inplace_jpeg_lane),
    ("inplace-reason", _inplace_reason_lane),
    ("inplace-lossless", _inplace_lossless_lane),
    ("inplace-bitonal", _inplace_bitonal_lane),
    ("inplace-structure", _inplace_structure_lane),
    ("inplace-indexed", _inplace_indexed_lane),
    ("inplace-quantised", _inplace_quantised_lane),
)


def _inplace_family() -> Iterator[Variant]:
    for name, lane in _INPLACE_LANES:
        for form in lane():
            yield Variant(
                route=VERBATIM_ROUTE,
                family=INPLACE_FAMILY,
                lane=name,
                detail=form.slug,
                inplace=form,
            )


# ── Families ─────────────────────────────────────────────────────────────

_FAMILIES: dict[str, Callable[[], Iterable[Variant]]] = {
    COMPOSED_FAMILY: _composed_family,
    INPLACE_FAMILY: _inplace_family,
}


def register_family(name: str, variants: Callable[[], Iterable[Variant]]) -> None:
    """Add a family of variants to the catalog (the EXTENSION POINT).

    ``variants`` returns the variants of the family; each must have
    ``family == name``. The family must also have a fixture builder in
    ``scripts/make_variant_fixtures.py``.
    """
    if name in _FAMILIES:
        msg = f"variant family {name!r} is already registered"
        raise ValueError(msg)
    _FAMILIES[name] = variants


def families() -> tuple[str, ...]:
    """Return the names of the registered families."""
    return tuple(_FAMILIES)


def catalog() -> tuple[Variant, ...]:
    """Return the pruned catalog: every lane of every family, each id once.

    A variant that two lanes of one family produce stays at its first
    place, with the name of its first lane. Two families must not produce
    the same id.
    """
    seen: dict[str, Variant] = {}
    for name, produce in _FAMILIES.items():
        for variant in produce():
            if variant.family != name:
                msg = f"variant {variant.id} is in family {name!r} but says {variant.family!r}"
                raise ValueError(msg)
            first = seen.setdefault(variant.id, variant)
            if first.family != name:
                msg = f"variant id {variant.id} is in families {first.family!r} and {name!r}"
                raise ValueError(msg)
    return tuple(seen.values())
