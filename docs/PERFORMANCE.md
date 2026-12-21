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

To reproduce the public comparison on every page, install the external tools and run this command from the same checkout. The `hankpdf-main` comparator uses the local `main` revision. The December comparison used `a71faaf9aa53` as the reference and `a8dfbbe` for the final fast mode. If your local `main` has advanced, the reference results will change.

```sh
PYTHON_CPU_COUNT=3 OMP_THREAD_LIMIT=1 OMP_NUM_THREADS=1 \
  uv run python scripts/run_capped.py --max-gb 10 -- \
  uv run python scripts/bench_corpus.py --manifest tests/corpus/manifest.json \
    --label public --sample-pages 0 --opts max_workers=3 \
    --competitors hankpdf-main,qpdf,ocrmypdf,ghostscript-ebook,ghostscript-screen \
    --out bench/
```

### Compare one fixed output per document

Save the fixture manifest before the run. Use that copy for both commands below.
Use a new output directory for each revision. Keep the report and the manifest private.
Give each fixture a public ID. Without an ID, the benchmark uses the filename stem.

```sh
uv run --frozen python scripts/run_capped.py --max-gb 4 -- \
  uv run --frozen python scripts/bench_corpus.py --manifest "$MANIFEST" \
    --label fixed --sample-pages 0 --out "$OUT" \
    --competitors qpdf,ocrmypdf,ghostscript-ebook,ghostscript-screen
uv run --frozen python -m scripts.bench_fixed "$OUT/fixed.json" --manifest "$MANIFEST"
```

The second command reads a trusted report from the same checkout.
It checks each fixture ID, input SHA-256, byte count, page count and certification tag.
It counts each distinct input once. It rejects conflicting byte counts and page scores on repeats.
It reports certified copies separately because their runs permit signature changes.

The comparison uses only the selected mode for all four rivals.
The `HEAD2HEAD` lines can use a different mode for each rival.
`settings` distinguishes the default options from a worker override and other diagnostic settings.
The full-page example above with three workers has a worker override.
An explicit worker count is a maximum. The engine also limits the number of workers to the CPU count that Python reports, if known. The page count and available memory can reduce it further.

Each rival score must be at least the corresponding HankPDF score minus 0.002.
Use the smallest rival that meets both requirements for the paired byte count.
If HankPDF beats every rival at matched quality, use the smallest rival overall.
A potential win requires a rewrite more than 1% smaller than the selected rival.
Each HankPDF score must also be at least the corresponding rival score minus 0.002.
A loss to any rival prevents a win. Unchanged files cannot win.
Check `relations` for lower-quality undercuts and losses on unchanged files.

Exit code 2 indicates incomplete or inconsistent evidence. Use partial totals only for the reported pairs.
Divide the paired byte totals after summing. Check the ordinary input count before reporting a rate.
Exit code 0 indicates complete measurements. Check text, marks, forms and reader behavior before claiming a win.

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

Reaching 7.67× on this deck requires another 1,169,949 bytes of savings under the same image fidelity checks. [Deck compression target #75i](https://github.com/hank-ai/hankpdf/issues/75)

### Why the older deck ratio needs a quality comparison

An older engine compressed the same 23,516,580-byte deck to 2,873,995 bytes (8.18×). Repeating that run reproduced the recorded output size. We matched all 59 displayed images by page, placement and geometry, then checked the old output with the current PDFium image-quality rules. Twenty-four passed. The other 35 accounted for 2.41 MB of the 2.68 MB of stored image data. Across those 35 images, 28 missed the mean similarity floor and 16 missed the local luminance floor. Some missed both. A full-document size and a page-average score alone can conceal those differences.

The comparison below scored all 30 deck pages with the optional 1.0 minimum ratio. Standard mode produced the same 4,235,995 bytes as the default. Fast mode preserved every vector page and produced 2,924,923 bytes (8.04×). It scored lower on both similarity measures than standard mode. Ghostscript's screen preset produced the smallest file and had the lowest similarity scores.

| Deck output | MB | Mean luma SSIM | Mean colour SSIM | Vector pages rasterized |
| --- | ---: | ---: | ---: | ---: |
| HankPDF standard | 4.236 | 0.9930 | 0.9831 | 0 |
| HankPDF fast | 2.925 | 0.9871 | 0.9755 | 0 |
| HankPDF safe | 7.425 | 0.9952 | 0.9894 | 0 |
| Ghostscript ebook | 3.066 | 0.9800 | 0.9685 | 0 |
| Ghostscript screen | 2.336 | 0.9678 | 0.9555 | 0 |

### Which external optimizations preserved image detail

On three native exports where OCRmyPDF produced a smaller document at matched page quality, we compared individual images at the same placement and dimensions. All 670 placements matched, covering 312 distinct images. Among the smaller external JPEG-to-JPEG substitutions, 11 of 89 passed both HankPDF image checks. Among smaller lossless RGB images converted to indexed colour, 87 of 95 passed. These three files were selected to investigate compression losses. Their proportions apply to that subset.

Trying additional palette methods on flat-colour illustrations reduced the selected streams for 180 eligible images from 1,907,476 to 1,692,518 bytes. Fifty-six got smaller and none grew. The isolated standard-mode traversal took 85 seconds versus 46 seconds with the original search. Fast mode retains the original search. These timings cover the image comparisons only.

Across those three complete documents (13,645,736 input bytes), the standard-mode palette and JPEG changes together reduced output from 8,639,261 to 8,323,211 bytes. The 316,050-byte saving includes the PDF structures and all images written by the compressor.

### Native exports

Both standard-mode runs compressed the same 31 entries (72,329,386 input bytes) and scored all 1,187 pages. Both used three workers and `min_ratio=1.0`. The group includes the deck and one duplicate input. The December standard run used `d9d26cf`.

| Run | Output MB | Ratio | Mean luma SSIM | Mean colour SSIM | OCR digit agreement | Compression time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| November | 39.358 | 1.84× | 0.9984 | 0.9961 | 0.9542 | 324 s |
| December | 35.510 | 2.04× | 0.9985 | 0.9943 | 0.9455 | 1,169 s |

The December run saved a further 3,847,957 bytes. Every file compressed successfully, with zero annotations lost and zero vector pages rasterized. The targets for the group were a ratio of at least 1.585× and mean luminance SSIM of at least 0.98. Digit agreement measures how consistently OCR read the source and output. The times sum the compression calls, exclude scoring, and were recorded under different host loads.

The default minimum ratio is 1.5. Eleven of the 31 standard outputs fell below it. Substituting the original bytes for those outputs gives a projected total of 38,777,708 bytes (1.87×). This calculation uses the measured sizes from the 1.0 run. Fast mode also uses this setting to select pages, so the same calculation does not apply.

With `min_ratio=1.0`, fast mode at `a8dfbbe` compressed all 31 entries to 33,143,589 bytes (2.18×), with mean luma SSIM of 0.9977, mean colour SSIM of 0.9949 and digit agreement of 0.9409. It preserved every vector page and annotation counted by the harness. The earlier fast implementation used 26,193,685 bytes and rasterized 98 vector pages.

Across all four external configurations, HankPDF finished ahead on four entries and behind on six at matched quality. On 21 entries a competitor produced a smaller file with lower measured quality. The table shows each comparison separately.

For each external output, the harness selected the smallest HankPDF mode reaching its measured luma and colour quality. We scored the updated fast output on every page and compared it to the existing standard, safe and external measurements for the same inputs. The original verdicts were reproduced before substituting the fast measurements.

| External tool | HankPDF ahead | Level | Behind | Smaller external file at lower quality | Other trade-off | Unscorable |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| qpdf | 27 | 0 | 0 | 0 | 4 | 0 |
| OCRmyPDF | 20 | 5 | 2 | 3 | 1 | 0 |
| Ghostscript ebook | 24 | 1 | 4 | 0 | 1 | 1 |
| Ghostscript screen | 4 | 1 | 2 | 23 | 0 | 1 |

At matched quality, OCRmyPDF finished ahead on two entries, down from seven with the earlier fast implementation. Its combined advantage on those two entries was 190,900 bytes. [Native image compression follow-up #76i](https://github.com/hank-ai/hankpdf/issues/76)

Ghostscript's screen preset was frequently smaller at lower measured quality. On one input both Ghostscript presets wrote a file that the scorer could not render.

### Public documents

The seven public fixtures contain 302 pages and 61,888,012 input bytes. At the default 1.5 minimum, standard mode produced 30,089,130 bytes across three rewrites and four passthroughs. Fast mode produced 21,723,317 bytes across four rewrites and three passthroughs. Every quality comparison used all pages.

| Fixture | Pages | Standard MB | Standard luma / colour SSIM | Fast MB | Matched-quality verdict across tools |
| --- | ---: | ---: | ---: | ---: | --- |
| NASA airship scan | 63 | 2.804 | 1.0000 / 1.0000 | 2.804 | Behind |
| NASA serrations scan | 38 | 2.927 | 1.0000 / 1.0000 | 2.927 | Ahead by passthrough |
| Capitol greyscale scan | 58 | 3.625 | 0.9150 / 0.9150 | 2.862 | Ahead |
| NASA AFTI colour scan | 36 | 2.653 | 0.9707 / 0.9639 | 2.499 | Undercut at lower quality |
| Federal Register scan | 32 | 6.541 | 1.0000 / 1.0000 | 6.541 | Behind |
| USGS native publication | 16 | 10.905 | 1.0000 / 1.0000 | 3.606 | Behind |
| GAO mixed publication | 59 | 0.635 | 1.0000 / 1.0000 | 0.484 | Ahead |

HankPDF finished ahead of the previous main branch on three public fixtures and level on three. The previous main branch refused the GAO input, so its result was unscored. Against qpdf, HankPDF finished ahead once, level once, behind three times and with a size/quality trade-off twice. The minimum-ratio comparison below examines all three losses.

At the default ratio, fast mode rasterized 17 of the 107 pages with native marks. These included 10 of 16 pages in the USGS publication and 7 of 59 in the GAO publication. Standard mode preserved native marks on all 107 pages. On the USGS publication, fast mode reduced 10.91 MB to 3.61 MB. Its mean SSIM scores were 0.9588 for luma and 0.9482 for colour.

We ran the final fast mode on all seven files. Five outputs matched the previous output bytes by SHA-256. We scored all pages of the other two outputs again.

### What the public minimum ratio changes

At the default 1.5 minimum, standard mode returned the input on three public documents where a competitor achieved a smaller quality-matched result. We repeated standard mode with `min_ratio=1.0` and scored every page against the same source.

| Public fixture | Input MB | Standard MB at 1.0 | Mean luma SSIM | Mean colour SSIM | Comparison with the earlier winner |
| --- | ---: | ---: | ---: | ---: | --- |
| NASA airship scan | 2.804 | 2.080 | 1.0000 | 1.0000 | Smaller than qpdf and OCRmyPDF at equal rendered quality |
| Federal Register scan | 6.541 | 5.883 | 0.9871 | 0.9627 | Smaller than qpdf at lower rendered quality |
| USGS native publication | 10.905 | 9.846 | 0.9991 | 0.9987 | Smaller than qpdf at matched quality |

The airship scan saved 724,321 bytes and scored 1.0 for mean luma and colour over all 63 pages. That yields 1.35× compression, below the default 1.5× minimum. [Minimum ratio follow-up #69i](https://github.com/hank-ai/hankpdf/issues/69)
