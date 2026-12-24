#!/usr/bin/env python3
"""Build a small public JSON snapshot from the CompaniesMarketCap CSV export."""

from __future__ import annotations

import csv
from html.parser import HTMLParser
import io
import json
import re
import sys
import unicodedata
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "index.html"
OUTPUT = ROOT / "data" / "latest.json"
CSV_URL = "https://companiesmarketcap.com/?download=csv"
TOP_COUNT = 100
MIN_SOURCE_ROWS = 80


def key(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).casefold()
    value = "".join(char for char in value if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "", value)


def number(value: str, *, market_cap: bool = False) -> float:
    text = value.strip().replace(",", "").replace("−", "-")
    match = re.search(r"[-+]?\d+(?:\.\d+)?\s*([TMBK])?", text, re.I)
    if not match:
        raise ValueError(f"Could not parse numeric value: {value!r}")
    amount = float(re.search(r"[-+]?\d+(?:\.\d+)?", match.group(0)).group(0))
    suffix = (match.group(1) or "").upper()
    if market_cap:
        if suffix:
            amount *= {"T": 1000, "B": 1, "M": 0.001, "K": 0.000001}.get(suffix, 1)
        else:
            # Unsuffixed market-cap values in this export are full USD.
            amount /= 1_000_000_000
    elif suffix == "T":
        amount *= 1000
    return amount


def first_column(fieldnames: list[str], aliases: set[str]) -> str | None:
    indexed = {key(field): field for field in fieldnames}
    for alias in aliases:
        if key(alias) in indexed:
            return indexed[key(alias)]
    return None


def normalize_country(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z ]", " ", value).strip()
    folded = key(cleaned)
    aliases = {
        "usa": "United States", "us": "United States", "unitedstates": "United States",
        "uk": "United Kingdom", "unitedkingdom": "United Kingdom",
        "southkorea": "South Korea", "republicofkorea": "South Korea",
        "taiwan": "Taiwan", "china": "China", "japan": "Japan",
        "switzerland": "Switzerland", "france": "France", "canada": "Canada",
        "australia": "Australia", "netherlands": "Netherlands", "ireland": "Ireland",
        "germany": "Germany", "spain": "Spain", "saudiarabia": "Saudi Arabia",
        "unitedarabemirates": "United Arab Emirates",
    }
    return aliases.get(folded, fallback)


def read_existing() -> list[dict]:
    html = INDEX.read_text(encoding="utf-8")
    match = re.search(r"const raw=`(.*?)`;", html, re.S)
    if not match:
        raise RuntimeError("Could not locate the embedded company list in index.html")
    records = []
    for line in match.group(1).strip().splitlines():
        parts = line.strip().split("|")
        if len(parts) != 7:
            continue
        rank, name, ticker, cap, country, sector, change = parts
        records.append({
            "rank": int(rank), "name": name, "ticker": ticker,
            "cap": float(cap), "country": country, "sector": sector,
            "change": float(change),
        })
    if len(records) < 80:
        raise RuntimeError(f"Embedded list looks incomplete ({len(records)} companies)")
    return records


def download_csv() -> list[dict[str, str]]:
    request = urllib.request.Request(CSV_URL, headers={"User-Agent": "MarketAtlasUpdater/1.0"})
    with urllib.request.urlopen(request, timeout=45) as response:
        payload = response.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(payload))
    if not reader.fieldnames:
        raise RuntimeError("CSV export had no header row")
    name_col = first_column(reader.fieldnames, {"Name", "Company", "Company Name"})
    cap_col = first_column(reader.fieldnames, {"Market Cap", "Market Capitalization", "Market Cap M. Cap"})
    change_col = first_column(reader.fieldnames, {"Today", "Today 1d", "Today (1d)", "1d", "Daily Change", "Change"})
    country_col = first_column(reader.fieldnames, {"Country", "Country C."})
    ticker_col = first_column(reader.fieldnames, {"Ticker", "Symbol", "Stock Symbol"})
    if not name_col or not cap_col:
        raise RuntimeError(f"CSV columns were not recognized: {reader.fieldnames!r}")
    rows = []
    for row in reader:
        if not row.get(name_col) or not row.get(cap_col):
            continue
        rows.append({
            "name": row[name_col].strip(),
            "ticker": (row.get(ticker_col) or "").strip() if ticker_col else "",
            "cap": number(row[cap_col], market_cap=True),
            "country": (row.get(country_col) or "").strip() if country_col else "",
            "change": number(row[change_col]) if change_col and row.get(change_col) else None,
        })
    if len(rows) < MIN_SOURCE_ROWS:
        raise RuntimeError(f"CSV export contained only {len(rows)} usable companies")
    return rows


class RankingTableParser(HTMLParser):
    """Read signed daily changes from the public CompaniesMarketCap table."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[dict]] = []
        self.row: list[dict] | None = None
        self.cell: dict | None = None
        self.in_link = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = {"attrs": attributes, "text": ""}
        elif tag == "a" and self.cell is not None:
            self.in_link = True

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self.in_link = False
        elif tag in {"td", "th"} and self.cell is not None and self.row is not None:
            self.row.append(self.cell)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def download_daily_changes() -> dict[str, float]:
    request = urllib.request.Request("https://companiesmarketcap.com/", headers={
        "User-Agent": "MarketAtlasUpdater/1.0",
    })
    with urllib.request.urlopen(request, timeout=45) as response:
        page = response.read().decode("utf-8", errors="replace")

    parser = RankingTableParser()
    parser.feed(page)
    header = next((row for row in parser.rows if any(
        key(cell["text"]) == "today" for cell in row
    )), None)
    if not header:
        raise RuntimeError("Could not find the daily-change column in the source table")
    daily_index = next(index for index, cell in enumerate(header) if key(cell["text"]) == "today")

    changes: dict[str, float] = {}
    for row in parser.rows:
        if daily_index >= len(row):
            continue
        ticker = ""
        for cell in row:
            if "name-td" in (cell["attrs"].get("class") or ""):
                match = re.search(r"([A-Z0-9][A-Z0-9.-]{0,12})\s*$", cell["text"].upper())
                ticker = match.group(1) if match else ""
                break
        sort_value = row[daily_index]["attrs"].get("data-sort")
        if ticker and sort_value is not None:
            changes[ticker] = float(sort_value) / 100
    if len(changes) < MIN_SOURCE_ROWS:
        raise RuntimeError(f"Source table contained only {len(changes)} daily changes")
    return changes


def source_ticker(source: dict) -> str:
    ticker = source["ticker"].strip().upper()
    return ticker or key(source["name"])[:12].upper()


def main() -> None:
    companies = read_existing()
    by_ticker = {company["ticker"].upper(): company for company in companies}
    by_name = {key(company["name"]): company for company in companies}
    name_aliases = {
        "alphabetgoogle": "GOOG", "alphabetinc": "GOOG", "metaplatforms": "META",
        "taiwansemiconductor": "TSM", "taiwansemiconductormanufacturing": "TSM",
        "berkshirehathawayinc": "BRK-B", "saudiaramco": "2222.SR",
        "aramco": "2222.SR", "spacex": "SPCX",
    }
    source_rows = sorted(download_csv(), key=lambda item: item["cap"], reverse=True)[:TOP_COUNT]
    daily_changes = download_daily_changes()
    if len(source_rows) < 80:
        raise RuntimeError(f"Source returned only {len(source_rows)} companies; refusing to publish partial data")

    refreshed = []
    for source in source_rows:
        ticker = source_ticker(source)
        cleaned_name = re.sub(r"\s+\d+\s+[A-Z0-9.-]+\s*$", "", source["name"], flags=re.I)
        alias_ticker = name_aliases.get(key(cleaned_name)) or name_aliases.get(key(source["name"]))
        known = by_ticker.get(ticker) or (by_ticker.get(alias_ticker) if alias_ticker else None)
        if known is None:
            known = by_name.get(key(cleaned_name)) or by_name.get(key(source["name"]))
        sector = known["sector"] if known else ("Technology" if any(term in source["name"].casefold() for term in ("anthropic", "openai", "technology", "software")) else "Other")
        fallback_country = known["country"] if known else "Unknown"
        refreshed.append({
            "rank": 0,
            "name": known["name"] if known else source["name"],
            "ticker": known["ticker"] if known else ticker,
            "cap": source["cap"],
            "country": normalize_country(source["country"], fallback_country) if source["country"] else fallback_country,
            "sector": sector,
            "change": daily_changes.get(ticker, source["change"]),
        })
    missing_changes = [company["ticker"] for company in refreshed if company["change"] is None]
    if missing_changes:
        raise RuntimeError(f"Missing daily changes for {len(missing_changes)} ranked companies; refusing to publish")
    companies = refreshed
    for index, company in enumerate(companies, start=1):
        company["rank"] = index
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {
        "source": CSV_URL,
        "updatedAt": stamp,
        "matchedCompanies": len(companies),
        "companies": [
            {"rank": item["rank"], "name": item["name"], "ticker": item["ticker"],
             "cap": item["cap"], "country": item["country"], "sector": item["sector"],
             "change": item["change"]}
            for item in companies
        ],
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Wrote {len(companies)} companies ({len(companies)} matched) at {stamp}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Market data update failed: {error}", file=sys.stderr)
        raise

