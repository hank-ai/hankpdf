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

On December 13, 2026, all 115 synthetic page variants passed the three reader checks. The catalog contained 68 composed pages and 47 in-place variants. Each in-place case also supplied its original page for comparison. The release engine at `27abff6` generated 162 PDFs and 115 reference PNGs with the updated synthetic RGB JPEG inputs. Of these, 156 PDFs and 113 reference PNGs matched the previous native and browser runs by SHA-256. We repeated the native checks for every changed variant and for the paired bare and Flate-wrapped RGB 4:4:4 JPEGs with baseline and progressive scans. The six rerun variants all passed. One hosted pdf.js run rendered all 162 files on the same viewer build.

| Reader | Version tested | Result |
|---|---|---|
| PDFium | 149.0.7802.0 via pypdfium2 5.7.1 | 115/115 variants met the reference-image checks. |
| Quartz | PDFKit on macOS 27.2.1, build 26B131 | 115/115 met the reference and PDFium checks. The 94 variants with applicable geometry also passed the `sips` comparison. |
| pdf.js | Mozilla-hosted 7.0.435, build `d141fc19c`, in headless Chrome 158.0.8127.108 | 115/115 passed. All 162 files rendered. The warning-capture control registered messages, and the catalog produced zero console warnings or errors. |
| Adobe Acrobat | Pending | [Acrobat validation tracking](https://github.com/hank-ai/hankpdf/issues/70) |

Scores use the lowest SSIM across the red, green and blue channels. The base full-page floor is 0.95. Where the readers already differ on the input, the applicable comparison uses the measured baseline and a 0.02 allowance. For the image region of each in-place variant, the difference between the two readers' measured losses must be at most 0.02. [Reader tools and commands](../scripts/README.md).

<details>
<summary>Scores for all 115 catalog variants</summary>

The PDFium column compares its render with the reference image. The Quartz and pdf.js columns compare each reader with PDFium. The pdf.js column also gives the applicable floor. The outcome includes the additional within-reader, input and image-region comparisons where applicable.

| Variant | PDFium vs reference | Quartz vs PDFium | pdf.js vs PDFium (floor) | All checks |
|---|---:|---:|---:|---|
| `verbatim-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `blank-notext-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg-rgb-bgfull-jbig2-inksingle-notext-rot0` | 0.9927 | 0.9986 | 0.9966 (0.9500) | Pass |
| `mixed-jpeg2000-rgb-bgfull-jbig2-inksingle-notext-rot0` | 0.9906 | 0.9970 | 0.9961 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inksingle-pic1-notext-rot0` | 0.9897 | 0.9981 | 0.9954 (0.9500) | Pass |
| `mixed_and_pictures-jpeg2000-rgb-bgfull-jbig2-inksingle-pic1-notext-rot0` | 0.9890 | 0.9969 | 0.9955 (0.9500) | Pass |
| `photo_only-jpeg-rgb-notext-rot0` | 0.9623 | 0.9934 | 0.9884 (0.9500) | Pass |
| `photo_only-jpeg2000-rgb-notext-rot0` | 0.9951 | 0.9941 | 0.9917 (0.9500) | Pass |
| `text_and_pictures-jpeg-jbig2-inksingle-pic1-notext-rot0` | 0.9970 | 0.9994 | 0.9988 (0.9500) | Pass |
| `text_and_pictures-jpeg2000-jbig2-inksingle-pic1-notext-rot0` | 0.9989 | 0.9996 | 0.9991 (0.9500) | Pass |
| `text_only-jbig2-inksingle-notext-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg-rgb-bg1of2-jbig2-inksingle-notext-rot0` | 0.9767 | 0.9941 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg-rgb-bg1of3-jbig2-inksingle-notext-rot0` | 0.9718 | 0.9934 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg-grey-bgfull-jbig2-inksingle-notext-rot0` | 0.9968 | 0.9991 | 0.9988 (0.9500) | Pass |
| `mixed-jpeg-grey-bg1of2-jbig2-inksingle-notext-rot0` | 0.9944 | 0.9982 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg-grey-bg1of3-jbig2-inksingle-notext-rot0` | 0.9932 | 0.9980 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg2000-rgb-bg1of2-jbig2-inksingle-notext-rot0` | 0.9855 | 0.9941 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg2000-rgb-bg1of3-jbig2-inksingle-notext-rot0` | 0.9824 | 0.9935 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg2000-grey-bgfull-jbig2-inksingle-notext-rot0` | 0.9962 | 0.9981 | 0.9982 (0.9500) | Pass |
| `mixed-jpeg2000-grey-bg1of2-jbig2-inksingle-notext-rot0` | 0.9954 | 0.9978 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg2000-grey-bg1of3-jbig2-inksingle-notext-rot0` | 0.9947 | 0.9975 | 1.0000 (0.9500) | Pass |
| `text_only-flate-inksingle-notext-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `text_only-jbig2-inkcolour-notext-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `text_only-flate-inkcolour-notext-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot0` | 0.9958 | 0.9958 | 0.9958 (0.9500) | Pass |
| `text_only-flate-inkstacked-notext-rot0` | 0.9958 | 0.9958 | 0.9958 (0.9500) | Pass |
| `text_only-jbig2-inkcropped-notext-rot0` | 0.9995 | 0.9995 | 0.9995 (0.9500) | Pass |
| `text_only-flate-inkcropped-notext-rot0` | 0.9995 | 0.9995 | 0.9995 (0.9500) | Pass |
| `mixed-jpeg-rgb-bgfull-jbig2-inkstacked-notext-rot0` | 0.9904 | 0.9949 | 0.9943 (0.9500) | Pass |
| `mixed-jpeg-rgb-bgfull-flate-inkstacked-notext-rot0` | 0.9904 | 0.9949 | 0.9943 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inksingle-pic2-notext-rot0` | 0.9885 | 0.9976 | 0.9945 (0.9500) | Pass |
| `mixed_and_pictures-jpeg2000-rgb-bgfull-jbig2-inksingle-pic2-notext-rot0` | 0.9885 | 0.9966 | 0.9947 (0.9500) | Pass |
| `text_and_pictures-jpeg-jbig2-inksingle-pic2-notext-rot0` | 0.9958 | 0.9990 | 0.9979 (0.9500) | Pass |
| `text_and_pictures-jpeg2000-jbig2-inksingle-pic2-notext-rot0` | 0.9983 | 0.9992 | 0.9983 (0.9500) | Pass |
| `mixed-jpeg-flatewrap-rgb-bgfull-jbig2-inksingle-notext-rot0` | 0.9927 | 0.9986 | 0.9966 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-flatewrap-rgb-bgfull-jbig2-inksingle-pic1-notext-rot0` | 0.9897 | 0.9981 | 0.9954 (0.9500) | Pass |
| `photo_only-jpeg-flatewrap-rgb-notext-rot0` | 0.9623 | 0.9934 | 0.9884 (0.9500) | Pass |
| `text_and_pictures-jpeg-flatewrap-jbig2-inksingle-pic1-notext-rot0` | 0.9970 | 0.9994 | 0.9988 (0.9500) | Pass |
| `photo_only-jpeg-grey-notext-rot0` | 0.9895 | 0.9947 | 0.9940 (0.9500) | Pass |
| `photo_only-jpeg2000-grey-notext-rot0` | 0.9928 | 0.9945 | 0.9940 (0.9500) | Pass |
| `blank-text-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `mixed-jpeg-rgb-bgfull-jbig2-inksingle-text-rot0` | 0.9927 | 0.9986 | 0.9966 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inksingle-pic1-text-rot0` | 0.9897 | 0.9981 | 0.9954 (0.9500) | Pass |
| `photo_only-jpeg-rgb-text-rot0` | 0.9623 | 0.9934 | 0.9884 (0.9500) | Pass |
| `text_and_pictures-jpeg-jbig2-inksingle-pic1-text-rot0` | 0.9970 | 0.9994 | 0.9988 (0.9500) | Pass |
| `text_only-jbig2-inksingle-text-rot0` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot0-crop` | 0.9982 | 0.9982 | 0.9982 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot90` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot90-crop` | 0.9957 | 0.9957 | 0.9957 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot180` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot180-crop` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot270` | 0.9956 | 0.9956 | 0.9956 (0.9500) | Pass |
| `text_only-jbig2-inkstacked-notext-rot270-crop` | 0.9919 | 0.9919 | 0.9919 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot0` | 0.9867 | 0.9939 | 0.9923 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot0-crop` | 0.9864 | 0.9946 | 0.9923 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot90` | 0.9847 | 0.9939 | 0.9911 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot90-crop` | 0.9801 | 0.9887 | 0.9861 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot180` | 0.9870 | 0.9959 | 0.9931 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot180-crop` | 0.9870 | 0.9959 | 0.9931 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot270` | 0.9824 | 0.9919 | 0.9893 (0.9500) | Pass |
| `mixed_and_pictures-jpeg-rgb-bgfull-jbig2-inkstacked-pic2-notext-rot270-crop` | 0.9798 | 0.9883 | 0.9866 (0.9500) | Pass |
| `verbatim-rot0-crop` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `verbatim-rot90` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `verbatim-rot90-crop` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `verbatim-rot180` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `verbatim-rot180-crop` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `verbatim-rot270` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `verbatim-rot270-crop` | 1.0000 | 1.0000 | 1.0000 (0.9500) | Pass |
| `inplace-jpeg-requantised-grey-baseline-dct-rot0` | 0.9999 | 0.9993 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-grey-baseline-flatedct-rot0` | 0.9999 | 0.9993 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-grey-progressive-dct-rot0` | 0.9996 | 0.9993 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-grey-progressive-flatedct-rot0` | 0.9922 | 0.9991 | 0.9991 (0.9500) | Pass |
| `inplace-jpeg-requantised-rgb420-baseline-flatedct-rot0` | 0.9997 | 0.9992 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-rgb420-progressive-dct-rot0` | 0.9797 | 0.9985 | 0.9984 (0.9500) | Pass |
| `inplace-jpeg-requantised-rgb420-progressive-flatedct-rot0` | 0.9979 | 0.9990 | 0.9988 (0.9500) | Pass |
| `inplace-jpeg-requantised-rgb444-baseline-dct-rot0` | 0.9999 | 0.9993 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-rgb444-baseline-flatedct-rot0` | 0.9985 | 0.9993 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-rgb444-progressive-dct-rot0` | 0.9995 | 0.9993 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-rgb444-progressive-flatedct-rot0` | 0.9945 | 0.9992 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-cmyk-baseline-dct-rot0` | 0.9999 | 0.9991 | 0.9990 (0.9500) | Pass |
| `inplace-jpeg-requantised-cmyk-baseline-flatedct-rot0` | 0.9913 | 0.9657 | 0.9712 (0.9500) | Pass |
| `inplace-jpeg-requantised-cmyk-progressive-dct-rot0` | 0.9994 | 0.9973 | 0.9970 (0.9500) | Pass |
| `inplace-jpeg-downsampled-rgb-rot0` | 0.9963 | 0.9985 | 0.9989 (0.9500) | Pass |
| `inplace-lossless-to-jpeg-rgb-rot0` | 0.9804 | 0.9952 | 0.9957 (0.9500) | Pass |
| `inplace-lossless-redeflated-grey-none-rot0` | 1.0000 | 0.9994 | 0.9993 (0.9500) | Pass |
| `inplace-lossless-redeflated-grey-png-rot0` | 1.0000 | 0.9993 | 0.9991 (0.9500) | Pass |
| `inplace-lossless-redeflated-rgb-none-rot0` | 1.0000 | 0.9994 | 0.9993 (0.9500) | Pass |
| `inplace-lossless-redeflated-rgb-png-rot0` | 1.0000 | 0.9993 | 0.9991 (0.9500) | Pass |
| `inplace-lossless-redeflated-cmyk-none-rot0` | 1.0000 | 0.9976 | 0.9987 (0.9500) | Pass |
| `inplace-bitonal-to-jbig2-flate-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-bitonal-to-jbig2-ccitt-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-bitonal-to-jbig2-imagemask-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-smask-pair-downsampled-rot0` | 0.9980 | 0.9982 | 0.9982 (0.9500) | Pass |
| `inplace-form-xobject-rot0` | 0.9804 | 0.9952 | 0.9957 (0.9500) | Pass |
| `inplace-kept-indexed-colour-space-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-kept-inline-image-rot0` | 1.0000 | 0.9993 | 0.9990 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-1bit-none-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-1bit-png-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-2bit-none-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-2bit-png-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-4bit-none-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-4bit-png-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-8bit-none-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-8bit-png-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-grey-2bit-none-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-lossless-to-indexed-icc1-2bit-none-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-lossless-to-indexed-icc3-2bit-none-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-1bit-none-oddwidth-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-2bit-none-oddwidth-rot0` | 1.0000 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-4bit-none-oddwidth-rot0` | 1.0000 | 0.9995 | 0.9994 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-smask-rot0` | 1.0000 | 0.9982 | 0.9980 (0.9500) | Pass |
| `inplace-lossless-to-indexed-rgb-downsampled-rot0` | 0.9999 | 0.9952 | 0.9946 (0.9500) | Pass |
| `inplace-lossless-to-quantised-indexed-rgb-rot0` | 0.9841 | 0.9994 | 0.9992 (0.9500) | Pass |
| `inplace-lossless-to-quantised-indexed-rgb-smask-rot0` | 0.9853 | 0.9989 | 0.9987 (0.9500) | Pass |
| `inplace-lossless-to-quantised-indexed-icc3-rot0` | 0.9841 | 0.9994 | 0.9992 (0.9500) | Pass |

</details>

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
