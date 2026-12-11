# Who Actually Makes the Rules

Research project #3 of [journal.omg.ma](https://journal.omg.ma), the open Moroccan legal corpus.
Partners: Moroccan law faculties.

## Question

Who actually makes Moroccan law? What share of norms comes from the king (dahir), parliament
(loi), the government (décret), ministers (arrêté), regulators and courts, and how did the mix
shift after the 2011 Constitution?

## Method

1. **Pull** every entry and issue from the corpus API (JSON:API 1.1, read-only), following
   `links.next` until null.
2. **Normalize** the type label (French whatever the edition: `dahir`, `loi`, `décret`,
   `arrêté`, `décision`, ...) by token into seven categories: royal, parliamentary,
   governmental, ministerial, regulatory, judicial, other. The issuer line is kept as read
   (Arabic in the Arabic edition, often prefixed with ل) and refines the category when it names
   the king, parliament, a court, the government, a minister or a regulator.
3. **Deduplicate bilingual editions.** The same text is published in the Arabic and French
   editions. A text is identified by `textNumber`+`date` when both exist; the Arabic edition is
   the representative. Entries without that key are counted from the Arabic edition only
   (French rows without a key are dropped as `unkeyed-fr`).
4. **Compute** counts and shares per year, decade, type, issuer and period; the pre/post-2011
   split (Constitution of 29 July 2011); the 2012-2015, 2016-2020 and 2021- government terms;
   and the delegation ratio (decrees + orders) / laws.
5. **Write** deterministic outputs: sorted rows, fixed float formatting, no wall-clock
   timestamps. Re-running on unchanged data produces no diff.

## Data used

- The open Moroccan legal corpus API at `https://api.journal.openmoroccangovernment.site`
  (read-only), endpoints `/entries` and `/issues`; `/registry/counts` when available.
- One entry is one text listed in a Bulletin officiel issue's index.
- The corpus pipeline is still running: the data may be empty, partial, or grow between runs,
  and `meta.total` is not final.

## Outputs

- `data/entries.csv` — every normalized entry row, marked `kept` or dropped for deduplication.
- `data/by-year.csv`, `data/by-decade.csv`, `data/by-period.csv`, `data/by-split-2011.csv` —
  counts and shares per category.
- `data/by-type.csv`, `data/by-issuer.csv` — counts and shares per raw label.
- `data/delegation.csv` — laws, decrees, orders and the delegation ratio per year and overall.
- `report.md` — findings, tables and limits, generated from the same run.

## Partners

Moroccan law faculties.

## Limits

- An entry is an index line, not a consolidated norm; a text can be republished and one line
  can cover several acts.
- Courts and regulators are under-represented in the Bulletin's indexes; their shares are
  lower bounds.
- The bilingual dedup is a heuristic: exact with `textNumber`+`date`, Arabic-edition fallback
  otherwise.
- Dates come from the index line with the issue's date as fallback; undated texts are reported
  separately.
- Categories are a small documented mapping, not a legal classification; raw labels stay in
  the CSVs.
