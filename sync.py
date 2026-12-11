#!/usr/bin/env python3
"""Who actually makes Moroccan law?

Pulls the Bulletin officiel entries and issues from the open Moroccan legal
corpus API, normalizes types and issuers, removes bilingual duplicates, and
writes the study to data/*.csv and report.md.

Standard library only. Run `python sync.py`; set CORPUS_API to point at another
instance, CORPUS_CACHE to a directory to reuse fetched pages, or
CORPUS_SNAPSHOT to read a saved snapshot instead of the network.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"

API = os.environ.get("CORPUS_API", "https://api.journal.openmoroccangovernment.site").rstrip("/")
CACHE = os.environ.get("CORPUS_CACHE") or None
SNAPSHOT = os.environ.get("CORPUS_SNAPSHOT") or None
# A pinned corpus dataset (services/datasets of journal.omg.ma): a published directory
# (DATASET_DIR, its latest.json) or a version served at /dataset/{version} (DATASET_VERSION).
DATASET_DIR = os.environ.get("DATASET_DIR") or None
DATASET_VERSION = os.environ.get("DATASET_VERSION") or None

PAGE_SIZE = 100
RETRIES = 12
TIMEOUT = 90
USER_AGENT = "research-rule-makers/1.0 (journal.omg.ma)"

CATEGORIES = [
    "royal",
    "parliamentary",
    "governmental",
    "ministerial",
    "regulatory",
    "judicial",
    "other",
]

CONSTITUTION_2011 = "2011-07-29"

# Government terms, as calendar spans: the 2012, 2016 and 2021 cabinets.
PERIODS = [
    ("pre-2011", None, "2011-07-28"),
    ("2011 transition", "2011-07-29", "2011-12-31"),
    ("term 2012-2015", "2012-01-01", "2015-12-31"),
    ("term 2016-2020", "2016-01-01", "2020-12-31"),
    ("term 2021-", "2021-01-01", None),
    ("undated", None, None),
]

# Presentation order for labelled keys (periods, the 2011 split).
LABEL_ORDER = {
    "pre-2011": 0,
    "2011 transition": 1,
    "term 2012-2015": 2,
    "term 2016-2020": 3,
    "term 2021-": 4,
    "post-2011": 5,
}


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------


def resolve(href: str | None) -> str | None:
    if not href:
        return None
    if href.startswith("http://") or href.startswith("https://"):
        return href
    return API + ("" if href.startswith("/") else "/") + href


def http_json(url: str, retries: int = RETRIES) -> dict:
    cache_path = None
    if CACHE:
        cache_path = Path(CACHE) / (hashlib.sha256(url.encode("utf-8")).hexdigest() + ".json")
        if cache_path.exists():
            return json.loads(cache_path.read_text("utf-8"))

    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.api+json", "User-Agent": USER_AGENT},
    )
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                document = json.load(response)
            if cache_path is not None:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(document, ensure_ascii=False), "utf-8")
            return document
        except urllib.error.HTTPError as exc:
            last = exc
            # A 404 is normally final, but this API also answers 404 while it is
            # unhealthy (a bad backend behind the load balancer), so retry it too
            # and only believe it once the budget is spent.
            if exc.code == 404 and attempt >= retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
            last = exc
        if isinstance(last, urllib.error.HTTPError) and last.code == 404:
            wait = 2.0 * (attempt + 1)
        elif isinstance(last, urllib.error.HTTPError) and last.code == 429:
            # Throttled: wait longer, and honour Retry-After when the API sends it.
            retry_after = last.headers.get("Retry-After") if last.headers else None
            try:
                wait = max(10.0, min(120.0, float(retry_after)))
            except (TypeError, ValueError):
                wait = min(60.0, 10.0 * (attempt + 1))
        else:
            wait = min(60.0, 1.5 ** attempt)
        print(f"  retry {attempt + 1}/{retries} in {wait:.0f}s: {url} ({last})", file=sys.stderr)
        time.sleep(wait)
    raise RuntimeError(f"giving up on {url}: {last}")


def collection(path: str, retries: int = RETRIES) -> tuple[list[dict], int | None]:
    """Follow a JSON:API collection's links.next and return every resource."""
    url = resolve(path)
    seen: set[str] = set()
    rows: list[dict] = []
    total: int | None = None
    while url and url not in seen:
        seen.add(url)
        document = http_json(url, retries)
        if total is None:
            total = (document.get("meta") or {}).get("total")
        rows.extend(document.get("data") or [])
        if len(rows) and len(rows) % 5000 == 0:
            print(f"  {len(rows)} rows ...", flush=True)
        url = resolve((document.get("links") or {}).get("next"))
    return rows, total


def load_snapshot(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


# --------------------------------------------------------------------------
# Dataset
# --------------------------------------------------------------------------


def dataset_manifest() -> dict | None:
    """The pinned dataset's manifest, from DATASET_DIR or DATASET_VERSION."""
    if DATASET_DIR:
        with open(os.path.join(DATASET_DIR, "latest.json"), encoding="utf-8") as handle:
            return json.load(handle)
    if DATASET_VERSION:
        return http_json(resolve("/dataset/" + urllib.parse.quote(DATASET_VERSION, safe="")))
    return None


def dataset_rows(manifest: dict, name: str) -> list[dict]:
    """One table of the pinned dataset, as the database rows it carries."""
    entry = next((table for table in manifest.get("tables") or [] if table["name"] == name), None)
    if entry is None:
        return []
    version = manifest["version"]
    if DATASET_DIR:
        path = os.path.join(DATASET_DIR, version, entry["file"])
        if not os.path.exists(path):
            return []
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    url = resolve(
        "/dataset/%s/%s"
        % (urllib.parse.quote(version, safe=""), urllib.parse.quote(entry["file"], safe=""))
    )
    request = urllib.request.Request(url, headers={"Accept": "application/gzip", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        body = response.read()
    return [json.loads(line) for line in body.decode("utf-8").splitlines() if line.strip()]


def entry_resource(row: dict) -> dict:
    """An Entry row as the api's entry resource (the shape the study reads)."""
    attributes = dict(row)
    attributes["issue"] = row.get("number")
    return {
        "type": "entries",
        "id": "%s/%s/%s" % (row.get("language"), row.get("number"), row.get("position")),
        "attributes": attributes,
    }


def issue_resource(row: dict) -> dict:
    """An Issue row as the api's issue resource."""
    return {
        "type": "issues",
        "id": "%s/%s" % (row.get("language"), row.get("number")),
        "attributes": dict(row),
    }


# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------


def fold(text: str | None) -> str:
    """Lowercase, strip accents and collapse whitespace, for matching only."""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKD", text)
    stripped = "".join(char for char in normalized if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", stripped).strip().lower()


def tidy(text: str | None) -> str:
    """Whitespace-normalized text, as read otherwise."""
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def iso_date(value: str | None) -> str | None:
    if not value:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", value.strip())
    return match.group(1) if match else None


def norm_number(value: str | None) -> str:
    """Text numbers compared across editions.

    The Arabic edition writes 2.13.718 where the French writes 2-13-718, and
    digits may be Arabic-Indic, so every separator becomes a dot and every
    digit an ASCII one.
    """
    if not value:
        return ""
    arabic = "٠١٢٣٤٥٦٧٨٩"
    eastern = "۰۱۲۳۴۵۶۷۸۹"
    text = value
    for index, digit in enumerate(arabic):
        text = text.replace(digit, str(index))
    for index, digit in enumerate(eastern):
        text = text.replace(digit, str(index))
    text = re.sub(r"[^0-9a-z]+", ".", text.lower()).strip(".")
    return re.sub(r"^n\.", "", text)


# Type labels are French whatever the edition. The mapping is by token, so
# "arrêté conjoint" stays an order while "arrêt" (a court judgment) does not.
def type_category(raw: str | None) -> str:
    key = fold(raw)
    if not key:
        return "other"
    tokens = set(re.findall(r"[a-z]+", key))
    if "dahir" in tokens:
        return "royal"
    if "decret" in tokens:
        return "governmental"
    if "arrete" in tokens:
        return "ministerial"
    if "loi" in tokens:
        return "parliamentary"
    if tokens & {"jugement", "arret", "ordonnance", "sentence"}:
        return "judicial"
    if tokens & {"decision", "avis", "circulaire", "deliberation", "resolution", "recommandation"}:
        return "regulatory"
    return "other"


# Issuer lines are Arabic in the Arabic edition (often prefixed with ل, "to"),
# French in the French one. A few keywords refine the type's category. The
# keywords are folded like the labels, so hamza and accents compare equal
# (رئيسة folds to رييسة, ministère to ministere).
def folded(words: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(fold(word) for word in words)


ROYAL_WORDS = folded(("الملك", "جلالة الملك", "palais royal", "cabinet royal", "souverain"))
PARLIAMENT_WORDS = folded(
    (
        "مجلس النواب",
        "مجلس المستشارين",
        "البرلمان",
        "parlement",
        "chambre des représentants",
        "chambre des conseillers",
    )
)
JUDICIAL_WORDS = folded(
    (
        "المحكمة",
        "محكمة",
        "القضاء",
        "المجلس الدستوري",
        "conseil constitutionnel",
        "tribunal",
        "cour d",
        "cour de",
        "cour suprême",
    )
)
GOVERNMENT_WORDS = folded(
    (
        "رئيس الحكومة",
        "رئيسة الحكومة",
        "امين العام",
        "chef du gouvernement",
        "premier ministre",
        "وزير أول",
        "الوزير الأول",
    )
)
MINISTER_WORDS = folded(("وزير", "وزارة", "ministre", "ministère", "ministre délégué"))
REGULATOR_WORDS = folded(
    (
        "مجلس المنافسة",
        "هيية",
        "وكالة",
        "بنك المغرب",
        "bank al-maghrib",
        "autorité",
        "agence",
        "conseil de la concurrence",
        "anrt",
        "ammc",
        "cnss",
        "مدير العام",
    )
)


def issuer_category(raw: str | None, fallback: str) -> str:
    key = fold(raw)
    if not key:
        return fallback
    if any(word in key for word in ROYAL_WORDS):
        return "royal"
    if any(word in key for word in PARLIAMENT_WORDS):
        return "parliamentary"
    if any(word in key for word in JUDICIAL_WORDS):
        return "judicial"
    if key == fold("الحكومة") or any(word in key for word in GOVERNMENT_WORDS):
        return "governmental"
    if any(word in key for word in MINISTER_WORDS):
        return "ministerial"
    if any(word in key for word in REGULATOR_WORDS):
        return "regulatory"
    return fallback


def issue_sort_key(issue: str) -> tuple[int, str]:
    match = re.match(r"^(\d+)", issue or "")
    return (int(match.group(1)) if match else 0, issue or "")


def period_of(day: str | None) -> str:
    if not day:
        return "undated"
    value = date.fromisoformat(day)
    for label, start, end in PERIODS:
        if label == "undated":
            continue
        if start and value < date.fromisoformat(start):
            continue
        if end and value > date.fromisoformat(end):
            continue
        return label
    return "undated"


def split_2011(day: str | None) -> str:
    if not day:
        return "undated"
    return "pre-2011" if day < CONSTITUTION_2011 else "post-2011"


# --------------------------------------------------------------------------
# The study
# --------------------------------------------------------------------------


def build_rows(entries: list[dict], issue_dates: dict[tuple[str, str], str]) -> list[dict]:
    rows: list[dict] = []
    seen_ids: set[str] = set()
    for resource in entries:
        entry_id = resource.get("id") or ""
        if entry_id in seen_ids:
            continue
        seen_ids.add(entry_id)
        attributes = resource.get("attributes") or {}
        language = attributes.get("language") or ""
        issue = str(attributes.get("issue") or "")
        own_date = iso_date(attributes.get("date"))
        issue_date = issue_dates.get((language, issue))
        effective = own_date or issue_date
        type_raw = tidy(attributes.get("type"))
        issuer_raw = tidy(attributes.get("issuer"))
        category = type_category(type_raw)
        title_key = fold(attributes.get("title"))
        rows.append(
            {
                "entry_id": entry_id,
                "language": language,
                "issue": issue,
                "position": attributes.get("position") or 0,
                "section": tidy(attributes.get("section")),
                "type_raw": type_raw,
                "type_key": fold(type_raw),
                "type_category": category,
                "issuer_raw": issuer_raw,
                "issuer_category": issuer_category(issuer_raw, category),
                "text_number": tidy(attributes.get("textNumber")),
                "date": own_date or "",
                "date_source": "entry" if own_date else ("issue" if issue_date else "none"),
                "effective_date": effective or "",
                "year": effective[:4] if effective else "",
                "decade": (effective[:3] + "0") if effective else "",
                "flags": ",".join(sorted(flag.get("code", "") for flag in attributes.get("flags") or [])),
                # A dahir that promulgates a law is the king's act publishing
                # parliament's text; it stays royal here but is counted apart.
                "promulgates_law": 1 if category == "royal" and "promulgation" in title_key and "loi" in title_key else 0,
            }
        )
    return rows


def deduplicate(rows: list[dict]) -> None:
    """Mark one row per distinct text.

    A text is identified by textNumber+date when both are present; within a
    group the Arabic edition wins, then the earliest issue. Rows without that
    key are only kept from the Arabic edition, which is the documented fallback
    against double counting bilingual editions.
    """
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        number = norm_number(row["text_number"])
        row["dedup_key"] = f"{number}|{row['date']}" if number and row["date"] else ""
        row["kept"] = 1
        row["drop_reason"] = ""
        row["editions"] = ""
        if row["dedup_key"]:
            groups[row["dedup_key"]].append(row)

    for key, group in groups.items():
        group.sort(key=lambda row: (0 if row["language"] == "ar" else 1, issue_sort_key(row["issue"]), row["position"], row["entry_id"]))
        editions = sorted({row["language"] for row in group if row["language"]})
        group[0]["editions"] = "+".join(editions)
        for row in group[1:]:
            row["kept"] = 0
            row["drop_reason"] = "duplicate"

    for row in rows:
        if not row["dedup_key"] and row["language"] != "ar":
            row["kept"] = 0
            row["drop_reason"] = "unkeyed-fr"


def counter_by(rows: list[dict], key_field: str) -> dict[str, Counter]:
    table: dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        table[row[key_field] or "undated"][row["type_category"]] += 1
    return table


def share(count: int, total: int) -> str:
    return f"{count / total:.4f}" if total else "0.0000"


def write_csv(name: str, header: list[str], rows: list[list]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with open(DATA / name, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def ordered_keys(keys) -> list[str]:
    def sort_key(value: str):
        if value.isdigit():
            return (0, int(value), "")
        if value == "undated":
            return (2, 0, value)
        if value in LABEL_ORDER:
            return (1, LABEL_ORDER[value], "")
        return (1, 0, value)

    return sorted(keys, key=sort_key)


def table_rows(table: dict[str, Counter]) -> list[list]:
    rows: list[list] = []
    for key in ordered_keys(table.keys()):
        counts = table[key]
        total = sum(counts.values())
        for category in CATEGORIES:
            rows.append([key, category, counts.get(category, 0), share(counts.get(category, 0), total), total])
    return rows


def pct(count: int, total: int) -> str:
    return f"{100 * count / total:.1f}%" if total else "0.0%"


def main() -> int:
    notes: list[str] = []
    entries: list[dict] = []
    issues: list[dict] = []
    entry_total: int | None = None
    issue_total: int | None = None
    registry_note: str | None = None
    dataset_version: str | None = None
    dataset_as_of: str | None = None

    if DATASET_DIR or DATASET_VERSION:
        manifest = dataset_manifest()
        if manifest is None:
            notes.append("dataset: no manifest")
        else:
            dataset_version = manifest.get("version")
            dataset_as_of = manifest.get("asOf")
            entries = [entry_resource(row) for row in dataset_rows(manifest, "entries")]
            issues = [issue_resource(row) for row in dataset_rows(manifest, "issues")]
            entry_total = len(entries)
            issue_total = len(issues)
            print(f"read dataset {dataset_version}: {len(entries)} entries, {len(issues)} issues")
    elif SNAPSHOT:
        snapshot = load_snapshot(SNAPSHOT)
        entries = snapshot.get("entries") or []
        issues = snapshot.get("issues") or []
        entry_total = snapshot.get("entry_total")
        issue_total = snapshot.get("issue_total")
        print(f"read snapshot {SNAPSHOT}: {len(entries)} entries, {len(issues)} issues")
    else:
        try:
            print(f"fetching entries from {API} ...")
            entries, entry_total = collection(f"/entries?page[size]={PAGE_SIZE}")
            print(f"  {len(entries)} entries (meta.total {entry_total})")
        except Exception as exc:  # noqa: BLE001 - degrade, do not crash
            notes.append(f"/entries could not be read: {exc}")
            print(f"  entries unavailable: {exc}", file=sys.stderr)
        try:
            print("fetching issues ...")
            issues, issue_total = collection(f"/issues?page[size]={PAGE_SIZE}")
            print(f"  {len(issues)} issues (meta.total {issue_total})")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"/issues could not be read: {exc}")
            print(f"  issues unavailable: {exc}", file=sys.stderr)

    issue_dates: dict[tuple[str, str], str] = {}
    for resource in issues:
        attributes = resource.get("attributes") or {}
        day = iso_date(attributes.get("date"))
        if day:
            issue_dates[(attributes.get("language") or "", str(attributes.get("number") or ""))] = day

    rows = build_rows(entries, issue_dates)
    entries = []  # the raw JSON:API resources are no longer needed
    deduplicate(rows)
    study = [row for row in rows if row["kept"]]

    # Entries, one row each, normalized and marked for deduplication.
    entries_sorted = sorted(rows, key=lambda row: (row["language"], issue_sort_key(row["issue"]), row["position"], row["entry_id"]))
    write_csv(
        "entries.csv",
        [
            "entry_id",
            "language",
            "issue",
            "position",
            "section",
            "type_raw",
            "type_key",
            "type_category",
            "issuer_raw",
            "issuer_category",
            "text_number",
            "date",
            "date_source",
            "year",
            "decade",
            "dedup_key",
            "kept",
            "drop_reason",
            "editions",
            "flags",
            "promulgates_law",
        ],
        [
            [
                row["entry_id"],
                row["language"],
                row["issue"],
                row["position"],
                row["section"],
                row["type_raw"],
                row["type_key"],
                row["type_category"],
                row["issuer_raw"],
                row["issuer_category"],
                row["text_number"],
                row["date"],
                row["date_source"],
                row["year"],
                row["decade"],
                row["dedup_key"],
                row["kept"],
                row["drop_reason"],
                row["editions"],
                row["flags"],
                row["promulgates_law"],
            ]
            for row in entries_sorted
        ],
    )

    by_year = counter_by(study, "year")
    by_decade = counter_by(study, "decade")
    by_period: dict[str, Counter] = defaultdict(Counter)
    by_split: dict[str, Counter] = defaultdict(Counter)
    by_type: dict[str, Counter] = defaultdict(Counter)
    by_issuer: dict[str, Counter] = defaultdict(Counter)
    for row in study:
        by_period[period_of(row["effective_date"] or None)][row["type_category"]] += 1
        by_split[split_2011(row["effective_date"] or None)][row["type_category"]] += 1
        by_type[row["type_raw"] or "(empty)"][row["type_category"]] += 1
        by_issuer[row["issuer_raw"] or "(none)"][row["issuer_category"]] += 1

    write_csv("by-year.csv", ["year", "category", "count", "share", "total"], table_rows(by_year))
    write_csv("by-decade.csv", ["decade", "category", "count", "share", "total"], table_rows(by_decade))
    write_csv("by-period.csv", ["period", "category", "count", "share", "total"], table_rows(by_period))
    write_csv("by-split-2011.csv", ["split", "category", "count", "share", "total"], table_rows(by_split))

    type_rows = []
    for label in sorted(by_type, key=lambda value: (-sum(by_type[value].values()), value)):
        counts = by_type[label]
        total = sum(counts.values())
        # An exact label normally has one category; keep the dominant one.
        category = max(CATEGORIES, key=lambda item: (counts.get(item, 0), -CATEGORIES.index(item)))
        type_rows.append([label, fold(label), category, total, share(total, len(study))])
    write_csv("by-type.csv", ["type", "type_key", "category", "count", "share"], type_rows)

    issuer_rows = []
    for label in sorted(by_issuer, key=lambda value: (-sum(by_issuer[value].values()), value)):
        counts = by_issuer[label]
        total = sum(counts.values())
        category = max(CATEGORIES, key=lambda item: (counts.get(item, 0), -CATEGORIES.index(item)))
        issuer_rows.append([label, category, total, share(total, len(study))])
    write_csv("by-issuer.csv", ["issuer", "category", "count", "share"], issuer_rows)

    # Delegation: decrees and orders per law, per year and overall.
    delegation_rows = []
    delegation_by_year: dict[str, Counter] = defaultdict(Counter)
    for row in study:
        year = row["year"] or "undated"
        delegation_by_year[year][row["type_category"]] += 1
    overall = Counter()
    for year in ordered_keys(delegation_by_year.keys()):
        counts = delegation_by_year[year]
        laws, decrees, orders = counts.get("parliamentary", 0), counts.get("governmental", 0), counts.get("ministerial", 0)
        overall.update(counts)
        ratio = f"{(decrees + orders) / laws:.4f}" if laws else ""
        delegation_rows.append([year, laws, decrees, orders, ratio])
    laws = overall.get("parliamentary", 0)
    decrees = overall.get("governmental", 0)
    orders = overall.get("ministerial", 0)
    delegation_rows.append(["all", laws, decrees, orders, f"{(decrees + orders) / laws:.4f}" if laws else ""])
    write_csv("delegation.csv", ["year", "laws", "decrees", "orders", "delegation_ratio"], delegation_rows)

    # Optional supplementary registry count; its rows are combinations, only
    # meta.total counts documents, so nothing is invented from them.
    if dataset_version:
        registry_note = f"Read from corpus dataset {dataset_version} (cut {dataset_as_of or 'unknown'})."
    elif not SNAPSHOT:
        try:
            counts = http_json(resolve("/registry/counts"), retries=3)
            meta = counts.get("meta") or {}
            spine = meta.get("spine") or {}
            registry_note = (
                f"The registry counted {meta.get('total', 0):,} documents "
                f"({spine.get('works', 0):,} works, {spine.get('expressions', 0):,} expressions, "
                f"{spine.get('manifestations', 0):,} manifestations) when this run read it."
            )
        except Exception as exc:  # noqa: BLE001 - optional
            notes.append(f"/registry/counts could not be read: {exc}")

    write_report(
        study=study,
        rows=rows,
        issues=issues,
        issue_dates=issue_dates,
        entry_total=entry_total,
        issue_total=issue_total,
        by_year=by_year,
        by_decade=by_decade,
        by_period=by_period,
        by_split=by_split,
        by_type=by_type,
        by_issuer=by_issuer,
        delegation=delegation_by_year,
        overall=overall,
        notes=notes,
        registry_note=registry_note,
        dataset_version=dataset_version,
        dataset_as_of=dataset_as_of,
    )
    return 0


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def md_table(header: list[str], rows: list[list]) -> list[str]:
    def cell(value) -> str:
        return str(value).replace("|", "\\|")

    lines = ["| " + " | ".join(cell(item) for item in header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(cell(item) for item in row) + " |")
    return lines


def category_table(table: dict[str, Counter]) -> list[list]:
    rows = []
    for key in ordered_keys(table.keys()):
        counts = table[key]
        rows.append([key, sum(counts.values())] + [counts.get(category, 0) for category in CATEGORIES])
    return rows


def write_report(**study) -> None:
    rows = study["rows"]
    kept = study["study"]
    issues = study["issues"]
    issue_dates = study["issue_dates"]
    by_year = study["by_year"]
    by_decade = study["by_decade"]
    by_period = study["by_period"]
    by_split = study["by_split"]
    by_type = study["by_type"]
    by_issuer = study["by_issuer"]
    delegation = study["delegation"]
    overall = study["overall"]
    notes = study["notes"]
    registry_note = study["registry_note"]
    dataset_version = study["dataset_version"]
    dataset_as_of = study["dataset_as_of"]

    total = len(kept)
    dates = [row["effective_date"] for row in kept if row["effective_date"]]
    latest_issue = max(issue_dates.values()) if issue_dates else None
    entry_total = study["entry_total"]
    issue_total = study["issue_total"]

    lines: list[str] = []

    def add(value) -> None:
        if isinstance(value, list):
            lines.extend(value)
        else:
            lines.append(value)

    add("# Who actually makes Moroccan law?")
    add("")
    add(
        "Research project #3 of [journal.omg.ma](https://journal.omg.ma), the open Moroccan legal "
        "corpus. Partners: Moroccan law faculties. Every figure below is generated by `sync.py` "
        "from the corpus API or a pinned corpus dataset; the CSVs under `data/` carry the full tables."
    )
    add("")

    add("## Question")
    add("")
    add(
        "What share of Moroccan norms comes from the king (dahir), parliament (loi), the government "
        "(décret), ministers (arrêté), regulators and courts, and how did the mix shift after the 2011 "
        "Constitution?"
    )
    add("")

    add("## Data")
    add("")
    if dataset_version:
        add(f"- Dataset: `{dataset_version}` (pinned; cut {dataset_as_of or 'unknown'}), read instead of the api.")
    else:
        add(f"- Source: the corpus API at `{API}` (JSON:API 1.1), read in this run.")
    origin = "the dataset carries" if dataset_version else "the API listed"
    add(f"- Entries read: {len(rows):,}" + (f" of {entry_total:,} {origin}" if entry_total else "") + ".")
    add(f"- Issues read: {len(issues):,}" + (f" of {issue_total:,} {origin}" if issue_total else "") + ".")
    if dates:
        add(f"- Texts span {min(dates)} to {max(dates)} by the text's own date (else the issue's).")
    if latest_issue:
        add(f"- Latest issue in the snapshot: {latest_issue}.")
    add(
        f"- Kept after deduplication: {total:,} distinct texts "
        f"({len(rows) - total:,} rows dropped, see `data/entries.csv`)."
    )
    sources = Counter(row["date_source"] for row in kept)
    add(
        f"- Dates: {sources.get('entry', 0):,} from the text itself, "
        f"{sources.get('issue', 0):,} from the issue's date, {sources.get('none', 0):,} undated."
    )
    if registry_note:
        add(f"- {registry_note}")
    add("")
    if notes:
        add("**Degraded this run:** " + " ".join(notes))
        add("")

    add("## Method")
    add("")
    add(
        "One row is one entry of a Bulletin officiel index, i.e. one text as announced in an issue. "
        "Type labels are French whatever the edition; they are matched by token to seven categories:"
    )
    add("")
    add("- **royal** — `dahir`")
    add("- **parliamentary** — `loi`, `loi organique`, `projet`/`proposition de loi`")
    add("- **governmental** — `décret`, `décret-loi`")
    add("- **ministerial** — `arrêté`, `arrêté conjoint`, `décision conjointe`")
    add("- **regulatory** — `décision`, `avis`, `circulaire`, `délibération`, `résolution`")
    add("- **judicial** — `jugement`, `arrêt`, `ordonnance`")
    add("- **other** — reports, accords, errata, empty or unknown labels")
    add("")
    add(
        "The issuer line (Arabic in the Arabic edition, often prefixed with ل, \"to\") refines the "
        "category when it names the king, parliament, a court, the government, a minister or a "
        "regulator. The label itself is kept as read."
    )
    add("")
    add(
        "Bilingual editions are deduplicated: a text is identified by `textNumber`+`date` when both "
        "exist, and the Arabic edition is kept as its representative. Entries lacking that key are "
        "counted only from the Arabic edition; French rows without a key are dropped and counted in "
        "`data/entries.csv` as `unkeyed-fr`. This is the documented fallback, not a claim that every "
        "French row is a translation."
    )
    add("")
    add(
        "The year is the text's own date, falling back to its issue's date. The 2011 split is the "
        "Constitution of 29 July 2011; government terms are 2012-2015, 2016-2020 and 2021-. The "
        "delegation ratio is (decrees + orders) / laws, empty when a year has no law."
    )
    add("")

    add("## Findings")
    add("")
    if not total:
        add("No entries were available, so no findings can be reported. The outputs are valid and empty.")
        add("")
    else:
        top = overall.most_common()
        leader = top[0][0] if top else "other"
        add("### The mix overall")
        add("")
        add(f"Over {total:,} distinct texts, the largest block is **{leader}**.")
        add("")
        add(
            md_table(
                ["category", "texts", "share"],
                [[category, f"{overall.get(category, 0):,}", pct(overall.get(category, 0), total)] for category in CATEGORIES],
            )
        )
        add("")
        royal = overall.get("royal", 0)
        parliamentary = overall.get("parliamentary", 0)
        governmental = overall.get("governmental", 0)
        ministerial = overall.get("ministerial", 0)
        add(
            f"The king's dahirs are {royal:,} texts ({pct(royal, total)}), laws {parliamentary:,} "
            f"({pct(parliamentary, total)}), government decrees {governmental:,} "
            f"({pct(governmental, total)}) and ministerial orders {ministerial:,} "
            f"({pct(ministerial, total)})."
        )
        add("")
        law_dahirs = sum(row["promulgates_law"] for row in rows)
        if law_dahirs:
            add(
                f"A further {law_dahirs:,} royal entries are titled “portant promulgation de la loi…” "
                "(French edition wording): the law is parliament's, but it reaches the Bulletin through "
                "a dahir and is counted as royal here, so the parliamentary share is a lower bound."
            )
            add("")

        add("### By decade")
        add("")
        add(
            md_table(
                ["decade", "texts", *CATEGORIES],
                [[f"{row[0]}s" if str(row[0]).isdigit() else row[0], *row[1:]] for row in category_table(by_decade)],
            )
        )
        add("")

        add("### Before and after the 2011 Constitution")
        add("")
        split_rows = []
        for label in ("pre-2011", "post-2011", "undated"):
            counts = by_split.get(label)
            if not counts:
                continue
            subtotal = sum(counts.values())
            split_rows.append([label, subtotal] + [pct(counts.get(category, 0), subtotal) for category in ("royal", "parliamentary", "governmental", "ministerial", "regulatory", "judicial")])
        add(md_table(["split", "texts", *("royal", "parliamentary", "governmental", "ministerial", "regulatory", "judicial")], split_rows))
        add("")
        add("Government terms:")
        add("")
        add(
            md_table(
                ["period", "texts", *CATEGORIES],
                category_table({key: by_period[key] for key in by_period if key != "undated"}),
            )
        )
        add("")

        add("### Delegation: decrees and orders per law")
        add("")
        laws = overall.get("parliamentary", 0)
        decrees = overall.get("governmental", 0)
        orders = overall.get("ministerial", 0)
        if laws:
            add(
                f"Overall {(decrees + orders) / laws:.1f} decrees and orders per law "
                f"({decrees + orders:,} against {laws:,}). Years with no law have no ratio."
            )
        else:
            add("No law was counted, so no delegation ratio can be computed.")
        add("")
        recent = [year for year in ordered_keys(delegation.keys()) if year.isdigit()][-12:]
        add(md_table(["year", "laws", "decrees", "orders", "ratio"], [[year, delegation[year].get("parliamentary", 0), delegation[year].get("governmental", 0), delegation[year].get("ministerial", 0), f"{(delegation[year].get('governmental', 0) + delegation[year].get('ministerial', 0)) / delegation[year]['parliamentary']:.1f}" if delegation[year].get("parliamentary") else ""] for year in recent]))
        add("")

        add("### Who signs")
        add("")
        issuer_total = sum(sum(counts.values()) for counts in by_issuer.values())
        issuer_top = sorted(by_issuer.items(), key=lambda item: (-sum(item[1].values()), item[0]))[:15]
        add(
            md_table(
                ["issuer (as read)", "category", "texts", "share"],
                [[label, max(CATEGORIES, key=lambda category: (counts.get(category, 0), -CATEGORIES.index(category))), f"{sum(counts.values()):,}", pct(sum(counts.values()), issuer_total)] for label, counts in issuer_top],
            )
        )
        add("")
        add(f"{sum(by_issuer.get('(none)', Counter()).values()):,} texts carry no issuer line at all; their category is the type's.")
        add("")

        add("### Types as read")
        add("")
        type_total = sum(sum(counts.values()) for counts in by_type.values())
        type_top = sorted(by_type.items(), key=lambda item: (-sum(item[1].values()), item[0]))[:12]
        add(
            md_table(
                ["type", "category", "texts", "share"],
                [[label or "(empty)", max(CATEGORIES, key=lambda category: (counts.get(category, 0), -CATEGORIES.index(category))), f"{sum(counts.values()):,}", pct(sum(counts.values()), type_total)] for label, counts in type_top],
            )
        )
        add("")

    add("## Limits")
    add("")
    add(
        "- The corpus pipeline is still running: this is a snapshot, and `meta.total` is not final. "
        "Counts may grow between runs."
    )
    add(
        "- An entry is an index line, not a consolidated norm: one text can be republished (erratum, "
        "amendment) and one index line can cover several acts."
    )
    add(
        "- Courts and regulators are under-represented in the Bulletin's indexes; the registry holds "
        "more of their documents than the entries do. Their shares here are lower bounds."
    )
    add(
        "- The bilingual dedup is a heuristic: `textNumber`+`date` is exact when present, and the "
        "Arabic-edition fallback may drop French-only unnumbered texts."
    )
    add(
        "- Dates come from the index line, with the issue's date as fallback; undated texts are "
        "reported separately rather than guessed."
    )
    add(
        "- Type and issuer categories are a small documented mapping, not a legal classification; "
        "the raw labels are in the CSVs for reclassification."
    )
    add("")

    (ROOT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
