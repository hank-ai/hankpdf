# HankPDF architecture

HankPDF exposes one compression engine through the Python API and CLI. It chooses a representation for each page, then assembles the selected pages into one PDF. Its inputs, reports and temporary files stay on the host.

## 1. Input and output

The library accepts PDF bytes, a `CompressOptions` value and an optional selection of 1-based page numbers. It returns the output bytes and a typed report. The CLI also exports images or splits a PDF into chunks. See [the functional specification](SPEC.md).

## 2. Components

pikepdf and its libqpdf manipulate document structure. PDFium renders pages, Pillow handles image formats, and OpenCV and NumPy process image samples. Tesseract recognizes text when requested. jbig2enc can compress bitonal masks losslessly. The optional mozjpeg encoder supplies another candidate for continuous-tone layers.

## 3. Runtime and native libraries

`hankpdf --doctor` identifies native tool and library versions. Source builds check the libqpdf loaded by pikepdf. Dev and deployment environments can use the Python package directly or the container image. See [native dependencies](NATIVE_DEPS.md).

## 4. Processing pipeline

### 4.1 Triage and input policy

The structure probe identifies page count, encryption, signature state and structural features before page work begins. A signed document can pass through intact when requested. Rewriting a signed or certified file requires explicit permission. A selected page subset cannot retain a whole-document signature.

### 4.2 Page selection and assembly

The engine estimates image coverage and identifies visible page marks, page geometry and shared resources. Assembly preserves supported annotations, navigation and structure where they still describe the output. The strip log records removed structures. A page subset changes the visible pages and is unsuitable for redaction.

### 4.3 Recompression

- **In-place image changes** preserve native drawing commands and text. The worker compares eligible existing images with lossless or lossy alternatives. For lossy encodings it checks mean luminance and worst-tile luminance and colour scores. Shared resources are replaced only when every affected page can use the replacement.
- **Rebuilt scans** may use separate masks for distinct ink colours, a continuous-tone background and local picture regions. Pages made mostly of photographs can use a single image. Resolution planning and fine-detail checks limit background downsampling.
- **Kept pages** preserve the input page when candidates fail quality checks or do not save bytes. Comparisons account for shared objects so a font or image used elsewhere is not counted as a saving on every page.
- **OCR** preserves good native text when possible. With `--ocr`, eligible image-only or poor-text pages can receive an invisible searchable layer, including on pages whose visual content is kept. `--re-ocr` requests fresh recognition. Reports expose pages where an overlay could not be added.
- **Image exports** render the selected pages directly to JPEG, PNG or WebP. They do not create PDF layers.

## 5. Verification

Local image and page checks guide encoding decisions. The optional `--verify` compares the candidate with the source using OCR text, digit counts and rendered similarity. A failed verification stops the run unless the caller accepts drift. The report distinguishes passed, failed and skipped verification.

## 6. Workers and resource limits

The default worker pool runs page jobs in child processes, including a single-worker job. Worker memory and timeout limits constrain expensive page work. Parallelism can be reduced according to available memory. The report identifies the worker cap, observed peak and protection warnings. The caller also needs memory for the source, output and assembly.

## 7. Reports and output

The report records decisions, warnings, byte counts, hashes and tool versions. The CLI writes a correlation sidecar for file outputs. With `-o -`, the PDF uses stdout and diagnostics use stderr. See [the report schema](SPEC.md) and [troubleshooting](TROUBLESHOOTING.md).
