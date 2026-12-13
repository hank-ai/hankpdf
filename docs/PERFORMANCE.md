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
