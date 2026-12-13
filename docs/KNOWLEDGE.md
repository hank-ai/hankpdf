# HankPDF codec and reader reference

## 1. Choosing a page representation

A scanned page can contain fine ink, shaded paper and photographs. Each responds differently to resampling and quantization. Keeping a chart's original drawing commands also preserves sharp text at zoom levels above the scan resolution. The engine compares eligible representations per page and records its choice.

See [scan preparation and comparison references](research/scan-compression.html) for the source literature.

## 2. Mixed Raster Content

### 2.1 Ink, pictures and paper

Binary ink masks can retain fine line detail while the continuous-tone background uses fewer samples. The engine separates distinct ink colours when possible, and can encode photographs as local crops at a higher resolution than the surrounding paper. A fully photographic page may use one continuous-tone image. For page routing and selection see [the architecture](ARCHITECTURE.md).

### 2.2 Standards and foundational work

- **ITU-T T.44** (1999): Mixed Raster Content standard. Public spec, free to download from ITU. Defines the layered model: Foreground, Background, Mask, each with independent codec.
- **DjVu** (1998, AT&T Labs): Léon Bottou, Patrick Haffner, Yann LeCun. Papers describe pixel-level foreground/background decomposition, lossy-bitonal layer refinement, wavelet background encoding (IW44). The DjVu libraries are GPL, but the published techniques are fair game.
  - Bottou et al., "High Quality Document Image Compression with DjVu," Journal of Electronic Imaging, 1998.
  - Haffner et al., "Browsing through High Quality Document Images with DjVu," IEEE Forum on Research and Technology Advances in Digital Libraries, 1998.
- **JPEG2000 Part 6 (JPM)** (ISO/IEC 15444-6): file format profile for MRC using JPEG2000 codec. Less commonly implemented; PDF/MRC compatibility is easier.
- **Lossy MRC in PDF**: PDF 1.4 added the `/SMask` (Soft Mask) construct to image XObjects. Two image XObjects + a soft mask = a readable MRC page in any PDF reader dating to 2001.

## 3. Codecs

### 3.1 JBIG2

The engine uses lossless generic-region coding for bitonal masks. Without jbig2enc, it uses Flate for those masks and records the fallback.

### 3.2 JPEG 2000

Applications can request JPEG 2000 for continuous-tone layers. The engine compares it against the JPEG candidate. Fast mode uses JPEG.

### 3.3 JPEG and Indexed colour

Pillow provides the default JPEG implementation. Exact Indexed colour can represent suitable lossless artwork using a palette. Quantised Indexed and JPEG candidates must pass the image quality checks. The engine can retain the source stream.

### 3.4 Reader matrix

The variant catalog describes page structures the engine can emit. Synthetic fixtures exercise lossless masks, colour images, palettes, soft masks, text overlays, page rotation and crop geometry. The tests render fixtures and compare the pixels with an expected image. PDFium is the portable renderer. macOS also supports Quartz checks; a separate loopback browser walk exercises pdf.js. None of those checks establishes compatibility with Acrobat or an untested reader. See [the reader tools](../scripts/README.md).

### 3.6 Optional JPEG encoder

A developer can compare mozjpeg and Pillow on the same input layers with `scripts/bench_encoders.py`. Match quality before comparing bytes; numerical quality settings are specific to the encoder. The engine keeps eligible mozjpeg results only when they save bytes at the required quality. The report includes encoder counts and the detected version.

## 4. PDF internals crash-course

Just enough to understand the edge cases in [SPEC.md §4](SPEC.md).

### 4.1 Structure

A PDF is a sequence of objects (dicts, streams, arrays, numbers, strings). Objects are referenced by `(object_number, generation)` tuples. A **cross-reference table** (xref) at the end of the file maps references to byte offsets. A **trailer** points to the root `/Catalog` dict.

Corrupt xref → recoverable by scanning the file from the start and rebuilding the object table. qpdf does this automatically.

### 4.2 Content streams and XObjects

A page `/Contents` is a stream of PDF operators (text, paths, images). Images are stored as `/XObject /Subtype /Image` referenced from the content stream via `Do` operator.

Form XObjects (`/Subtype /Form`) are sub-page content streams: vector drawings, diagrams, logos. We must **not** rasterize them in Recompress, or we lose the vector fidelity.

### 4.3 Filters

Streams are compressed with `/Filter` (can chain):
- `/FlateDecode`: zlib
- `/DCTDecode`: JPEG
- `/JPXDecode`: JPEG2000
- `/CCITTFaxDecode`: CCITT G4
- `/JBIG2Decode`: JBIG2
- `/LZWDecode`: legacy
- `/ASCII85Decode`, `/ASCIIHexDecode`: escaping

Triage enumerates filter chains to detect `/JBIG2Decode` (don't re-decode; see §7.5 JBIG2 decoders) and `/DCTDecode` with visible low quality (already optimized, pass through).

### 4.4 Encryption

PDF supports RC4-40, RC4-128, AES-128, AES-256. Handled via `/Encrypt` dict in the trailer. Two keys: **user** (opens the file) and **owner** (removes restrictions). If opening without a password succeeds but operations are restricted, the file is owner-encrypted only: we proceed.

Certificate-based encryption (`/Filter /Adobe.PPKLite`) uses X.509 certificates. We refuse these.

### 4.5 Signatures

Digital signatures (`/Type /Sig`) cover a byte range of the file via PKCS#7. Any modification to those bytes invalidates the signature. Re-compressing always invalidates.

**Pass-through gotcha**: pikepdf's default `Pdf.save()` rewrites the whole file (reorders objects, regenerates `/ID`), which invalidates signatures even when we didn't touch content. So a signed PDF that must stay valid is not saved at all: with `preserve_signatures`, `compress()` returns the input bytes as they are, and the signature validates.

**Certifying signatures** (`/Perms /DocMDP`) have a separate permission flag.

Our policy:
- Regular signature detected, no opt-in → refuse (`SignedPDFError`, exit 11).
- Regular signature, `--preserve-signatures` → the input bytes come back unchanged (`status="passed_through"`, `signature_state="passthrough-preserved"`).
- Regular signature, `--allow-signed-invalidation` → recompress (`signature_state="invalidated-allowed"`, `signature_invalidated=True`).
- Certifying signature, no opt-in → refuse (`CertifiedSignatureError`, exit 15).
- The report records every invalidation in `signature_state` and `signature_invalidated`.

### 4.6 Linearization ("web optimization")

A linearized PDF can be incrementally loaded by a reader over the web. It has specific byte-ordering constraints. We delinearize, recompress, then re-linearize via `qpdf --linearize`.

### 4.7 PDF/A

Archive-grade PDF profile. PDF/A-1b, A-2b/2u, A-3, A-4 are distinct levels with different constraints.

- **PDF/A-2u** is our planned output target: allows JPEG2000, allows Unicode OCR text, disallows embedded files, disallows transparency beyond simple cases. The output is not PDF/A today: `target_pdf_a` is not built, and setting it stops the run.
- **PDF/A-3** allows arbitrary embedded files, which re-opens the "embedded-Trojan" attack surface: we don't target this as output.

Conformance validation: **veraPDF** (Mozilla Public License 2.0, permissive). A CI smoke test with it is planned and not built.

### 4.8 Tagged PDFs (accessibility)

`/StructTreeRoot` + `/MarkInfo /Marked true` means the PDF has a logical structure tree for screen readers. Screen-reader users navigate these tags. The tags stay when every changed page takes the in-place path, because an in-place page keeps its content stream and marked content. One rebuilt (MRC) page removes `/StructTreeRoot` and `/MarkInfo` (strip codes `struct-tree`, `mark-info`), because a rebuilt page has no marked content. Rebuilding the tag geometry from Tesseract word bounds is future work.

## 5. License rationale

Every dep was chosen for a shipping-compatible license. Summary of each:

| License | Examples | Effect on us |
|---|---|---|
| Apache-2.0 | pdfium, pypdfium2, qpdf, Tesseract, OpenCV, scikit-image (deps via BSD-3 elsewhere) | Permissive. Must include license + NOTICE file. Patent grant. Compatible with closed-source. |
| BSD-2-Clause / BSD-3-Clause | OpenJPEG, NumPy, scikit-image, Leptonica | Permissive. Attribution required. No patent grant (lower but non-zero risk). |
| MPL-2.0 | pikepdf | Weak copyleft at **file** granularity. Modifications to pikepdf source must be published, but our code linking to pikepdf does not need to be. Compatible with closed-source products. |
| MIT / HPND | Pillow | Fully permissive. |

**Banned:** GPL (any variant). LGPL needs legal review (dynamic linking may be OK; static is not). AGPL is strictly excluded.

## 6. Comparison with other tools

The benchmark can run qpdf, OCRmyPDF and Ghostscript locally when installed. These independent programs exercise different compression strategies. For a controlled comparison, use the same source bytes and page selections and compare the resulting render as well as its size. See [the benchmark procedure](PERFORMANCE.md).
