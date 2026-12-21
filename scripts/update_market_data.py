#!/usr/bin/env python3
"""Build a small public JSON snapshot from the CompaniesMarketCap CSV export."""

from __future__ import annotations

import csv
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
MIN_MATCHED = 70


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
        elif amount >= 1_000_000_000:
            # Large unsuffixed values in the export are full USD.
            amount /= 1_000_000_000
        elif amount >= 1_000_000:
            # Smaller unsuffixed values in this export are in thousands of USD.
            amount /= 1_000_000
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
    if len(rows) < MIN_MATCHED:
        raise RuntimeError(f"CSV export contained only {len(rows)} usable companies")
    return rows


def source_ticker(source: dict, known_tickers: set[str]) -> str | None:
    if source["ticker"] and source["ticker"].upper() in known_tickers:
        return source["ticker"].upper()
    for token in re.findall(r"[A-Z][A-Z0-9.-]{0,11}", source["name"].upper()):
        if token in known_tickers:
            return token
    return None


def main() -> None:
    companies = read_existing()
    known_tickers = {company["ticker"].upper() for company in companies}
    by_ticker = {company["ticker"].upper(): company for company in companies}
    by_name = {key(company["name"]): company for company in companies}
    name_aliases = {
        "alphabetgoogle": "GOOG", "alphabetinc": "GOOG", "metaplatforms": "META",
        "taiwansemiconductor": "TSM", "taiwansemiconductormanufacturing": "TSM",
        "berkshirehathawayinc": "BRK-B", "saudiaramco": "2222.SR",
        "aramco": "2222.SR", "spacex": "SPCX",
    }
    updated = set()
    for source in download_csv():
        ticker = source_ticker(source, known_tickers)
        company = by_ticker.get(ticker) if ticker else None
        if company is None:
            cleaned_name = re.sub(r"\s+\d+\s+[A-Z0-9.-]+\s*$", "", source["name"], flags=re.I)
            company = by_name.get(key(cleaned_name)) or by_name.get(key(source["name"]))
            alias_ticker = name_aliases.get(key(cleaned_name)) or name_aliases.get(key(source["name"]))
            if company is None and alias_ticker:
                company = by_ticker.get(alias_ticker)
        if company is None:
            continue
        company["cap"] = source["cap"]
        if source["change"] is not None:
            company["change"] = source["change"]
        updated.add(company["ticker"])

    if len(updated) < MIN_MATCHED:
        raise RuntimeError(f"Matched only {len(updated)} existing tickers; refusing to publish partial data")

    companies.sort(key=lambda item: item["cap"], reverse=True)
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {
        "source": CSV_URL,
        "updatedAt": stamp,
        "matchedCompanies": len(updated),
        "companies": [
            {"rank": index, "ticker": item["ticker"], "cap": item["cap"],
             "country": item["country"], "change": item["change"]}
            for index, item in enumerate(companies, start=1)
        ],
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Wrote {len(companies)} companies ({len(updated)} matched) at {stamp}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Market data update failed: {error}", file=sys.stderr)
        raise
