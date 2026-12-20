# Public test corpus

The manifest identifies seven public-source PDFs covering 302 pages. They include monochrome and colour scans, a native document with photographs, and a report mixing native pages with scanned letters. Each entry lists its source, rights information, byte and page counts, SHA-256 digest, and image characteristics. PDFs are cached locally under `_cache/`.

| Collection | Documents |
|---|---|
| NASA Technical Reports Server | [Airship traffic](https://ntrs.nasa.gov/citations/19930086910), [Airfoil serrations](https://ntrs.nasa.gov/citations/19720023342), [AFTI research](https://ntrs.nasa.gov/citations/19910014815) |
| U.S. Government Publishing Office | [Capitol photographs](https://www.govinfo.gov/app/details/SERIALSET-09520_00_00-004-0007-0000), [Federal Register](https://www.govinfo.gov/app/details/FR-1950-06-01), [GAO report](https://www.govinfo.gov/app/details/GAOREPORTS-GAO-06-788) |
| U.S. Geological Survey | [Grand Canyon publication](https://pubs.usgs.gov/publication/gip189) |

Fetch the corpus, verify the cache, or select fixtures by tag.

```sh
python scripts/fetch_corpus.py
python scripts/fetch_corpus.py --verify
python scripts/fetch_corpus.py --tag bitonal
```

The generators under `scripts/generate_corpus/` also create deterministic scans, vector pages, forms and outlines locally.
