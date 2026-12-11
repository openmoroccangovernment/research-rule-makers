# research-rule-makers

Who actually makes Moroccan law: dahirs, laws, decrees and orders over a century, measured from
the Bulletin officiel indexes of the open Moroccan legal corpus. Research project #3 of
[journal.omg.ma](https://journal.omg.ma); partners: Moroccan law faculties.

See [BRIEF.md](BRIEF.md) for the question and method, and [report.md](report.md) for the findings.

## Run

Python 3.12, standard library only:

```sh
python sync.py
```

It fetches the corpus, computes the study and rewrites `data/*.csv` and `report.md`.

Environment variables:

- `CORPUS_API` — API base URL (default `https://api.journal.openmoroccangovernment.site`).
- `CORPUS_CACHE` — optional directory to cache fetched pages; a second run on unchanged data is
  then fast and produces no diff.
- `CORPUS_SNAPSHOT` — optional JSON snapshot (`{"entries": [...], "issues": [...]}`) to compute
  from instead of the network.

`.github/workflows/sync.yml` re-syncs daily and commits only when `data/` or `report.md` changed.

## Data source

The open Moroccan legal corpus, <https://api.journal.openmoroccangovernment.site> (JSON:API 1.1,
read-only): `/entries`, `/issues`, and `/registry/counts` when available. The pipeline is still
running, so counts are a snapshot and may grow.

## Layout

```
sync.py                 fetch, normalize, deduplicate, compute, write
data/                   generated tables (entries, by-year, by-issuer, delegation, ...)
report.md               generated findings
BRIEF.md                question, method, data, outputs, partners, limits
backoffice.json         JSON:API payload for the journal.omg.ma research entry
.github/workflows/      daily sync
```
