# Measuring compression

The ratio is input bytes divided by output bytes. A ratio near one may be the correct result for an already compressed scan or a page of vector text. Check the page count, visual quality, text, annotations and elapsed time alongside bytes. A passthrough is a separate outcome from a successful rewrite.

## Run a public comparison

From a source checkout with the development dependencies installed, fetch the fixtures listed in [the public manifest](../tests/corpus/manifest.json). The download verifies each file against its recorded size and SHA-256.

```sh
uv run python scripts/fetch_corpus.py
uv run python scripts/run_capped.py --max-gb 8 -- \
  uv run python scripts/bench_corpus.py --manifest tests/corpus/manifest.json \
    --label standard --sample-pages 0 --ssim-pages 3 --opts max_workers=1 --out bench/
```

The benchmark compresses each entire document. Here it scores up to three evenly spaced pages per document. Set the same selection for both builds and record the mode, options, engine revision, tool versions and platform. Use a representative full-document run before making an operational claim about time or memory. A reported peak is sampled and can miss a short spike.

## Read the result

| Field | Interpretation |
|---|---|
| Input bytes, output bytes, ratio | Aggregate bytes across files before dividing. Small files otherwise distort an average of ratios. |
| Luma and colour SSIM | Compare renders of the same pages at the same scale. Lower tile scores can expose local detail that a full-page mean misses. |
| OCR and page structure | Look for lost digits, annotations and vector pages as well as a favourable visual score. A blank page can have excellent SSIM. |
| Page strategies | Separate rebuilt scans, in-place image changes, unchanged pages and whole-document passthroughs. |
| Elapsed time and peak memory | Report the worker count, installed encoders and hardware alongside the measurement. |

The JSON records per-file and per-page details. Use `--compare bench/standard.json` with a second run to compare the same fixture set. To include external tools, add `--competitors hankpdf-main,qpdf,ocrmypdf,ghostscript-ebook,ghostscript-screen`. The comparison reports unavailable tools and separates passthroughs from rewrites. See [the benchmark harness](../scripts/README.md) for its quality-matching rule.

## Memory on documents with shared resources

Six fonts were shared across the pages of three generated PDFs, each 2.4 to 2.5 MiB. Two workers compressed each complete document. Preparing page slices only as workers needed them reduced the peak physical footprint of the parent process.

| Pages | Prepare all slices first | Prepare slices as needed |
| ---: | ---: | ---: |
| 100 | 318 MiB | 89 MiB |
| 200 | 556 MiB | 83 MiB |
| 400 | 1,042 MiB | 86 MiB |

Worker memory was measured separately. On a 100-page synthetic document with detailed raster content, one worker reached a peak resident size of 897 MiB by page 20 and stayed below 898 MiB through page 100. Memory planning accounts for the dimensions of the rendered page. The parent figures above exclude the workers.

The December measurements used an Apple M5 running macOS 27.2.1. Darwin rejected the workers' address-space limit on this host, so the parent monitored resident memory. The corpus runs also used a separate 10 GiB process-tree guard. The external tools were qpdf 12.4.2, OCRmyPDF 17.14.1, Ghostscript 10.08.0 and Tesseract 5.5.4.

## Corpus coverage

The local benchmark has 35 entries and 33 byte-distinct documents. The native-export group contains 31 entries, including one repeated input. The deck also appears in that group. Ratios use the original group membership for comparison with past runs. Each of the four scan and deck results describes one complete document. Read those results as examples of the measured workloads.

### Whole-document scans and deck

The December 13 run used engine `27abff6`, standard mode, the default 1.5 minimum ratio and three workers. Both runs compressed each whole document. The December run scored 12 evenly spaced pages per document against the original. MB means one million bytes.

| Document | Pages | Input MB | December output MB | November ratio | December ratio | Target | Luma SSIM | Colour SSIM |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Phone photographs | 244 | 775.479 | 36.802 | 21.71× | 21.07× | 15× | 0.9548 | 0.9424 |
| Office scan | 105 | 46.705 | 5.181 | 9.02× | 9.02× | 8× | 0.9682 | 0.9660 |
| Book scan | 118 | 25.357 | 3.652 | 6.94× | 6.94× | 5× | 0.9509 | 0.9479 |
| Slide deck | 30 | 23.517 | 4.236 | 8.18× | 5.55× | 7.67× | 0.9913 | 0.9810 |

The three scan documents met their size targets. The deck met its 0.98 luma SSIM floor and missed its size target. All four met their digit-agreement limits relative to the archived reference on the same pages. Across the 497 pages, the harness recorded zero annotations lost and zero vector pages rasterized. All four files compressed successfully and none grew. Compression took 461, 40, 99 and 100 seconds respectively on the test host. The monitored process tree peaked at 3.59 GiB during the benchmark.

### Why the older deck ratio needs a quality comparison

An older engine compressed the same 23,516,580-byte deck to 2,873,995 bytes (8.18×). Repeating that run reproduced the recorded output size. We matched all 59 displayed images by page, placement and geometry, then checked the old output with the current PDFium image-quality rules. Twenty-four passed. The other 35 accounted for 2.41 MB of the 2.68 MB of stored image data. Across those 35 images, 28 missed the mean similarity floor and 16 missed the local luminance floor. Some missed both. A full-document size and a page-average score alone can conceal those differences.

### Which external optimizations preserved image detail

On three native exports where OCRmyPDF produced a smaller document at matched page quality, we compared individual images at the same placement and dimensions. All 670 placements matched, covering 312 distinct images. Among the smaller external JPEG-to-JPEG substitutions, 11 of 89 passed both HankPDF image checks. Among smaller lossless RGB images converted to indexed colour, 87 of 95 passed. These three files were selected to investigate compression losses. Their proportions apply to that subset.

Trying additional palette methods on flat-colour illustrations reduced the selected streams for 180 eligible images from 1,907,476 to 1,692,518 bytes. Fifty-six got smaller and none grew. The isolated standard-mode traversal took 85 seconds versus 46 seconds with the original search. Fast mode retains the original search. These timings cover the image comparisons only.
