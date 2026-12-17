"""Read the previous-clients list from .xlsx (standard library only) or .csv. Pure apart from file I/O.

Columns are found by their header, case-insensitive: name ("Clients"/"Client"/"Name"/"Business"),
website ("Website Links"/"Website"/"URL"), status ("Status"). Other columns are ignored.
"""

from __future__ import annotations

import csv
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from leadbeast.previous.keys import clean_name, clean_url, parse_status, site_key

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
NAME_COLS = ("clients", "client", "name", "business", "business name", "company")
SITE_COLS = ("website links", "website link", "website", "websites", "url", "site", "web")
STATUS_COLS = ("status",)


@dataclass(frozen=True)
class SheetRow:
    line: int  # row number in the sheet (1 = header)
    name: str
    website: str | None
    status: str | None  # on_hold | inactive | None (not understood)
    raw_status: str

    @property
    def key(self) -> str:
        return site_key(self.website) or "name:" + self.name.lower()


def _col(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):  # type: ignore[union-attr]
        n = n * 26 + ord(ch) - 64
    return n - 1


def _xlsx_rows(path: Path) -> list[list[str]]:
    """Cell text of the first sheet. Hyperlinks are kept only when the cell itself is empty."""
    z = zipfile.ZipFile(path)
    shared: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
            shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")))
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    first = wb.find("m:sheets", _NS)[0]  # type: ignore[index]
    target = str(rels[first.get(f"{{{_NS['r']}}}id")]).lstrip("/")
    target = target if target.startswith("xl/") else "xl/" + target
    root = ET.fromstring(z.read(target))
    links: dict[str, str] = {}
    relpath = target.replace("worksheets/", "worksheets/_rels/") + ".rels"
    if relpath in z.namelist():
        srels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read(relpath))}
        hl = root.find("m:hyperlinks", _NS)
        for h in hl if hl is not None else []:
            links[str(h.get("ref"))] = str(srels.get(h.get(f"{{{_NS['r']}}}id")) or "")
    rows: list[list[str]] = []
    for row in root.iter(f"{{{_NS['m']}}}row"):
        vals: dict[int, str] = {}
        for c in row.findall("m:c", _NS):
            ref, typ, v = str(c.get("r")), c.get("t"), c.find("m:v", _NS)
            if typ == "s" and v is not None:
                val = shared[int(v.text or 0)]
            elif typ == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(f"{{{_NS['m']}}}t"))
            elif typ == "b" and v is not None:
                val = "TRUE" if v.text == "1" else "FALSE"
            else:
                val = (v.text or "") if v is not None else ""
            vals[_col(ref)] = (val or links.get(ref, "")).strip()
        if vals:
            rows.append([vals.get(i, "") for i in range(max(vals) + 1)])
    return rows


def _csv_rows(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [list(r) for r in csv.reader(f)]


def read_rows(path: Path) -> list[list[str]]:
    return _xlsx_rows(path) if path.suffix.lower() in (".xlsx", ".xlsm") else _csv_rows(path)


def parse(rows: list[list[str]]) -> tuple[list[SheetRow], list[str]]:
    """Header row + data rows -> clean rows (one per client) and problems found. Pure."""
    if not rows:
        return [], ["the file is empty"]
    head = [h.strip().lower() for h in rows[0]]

    def find(names: tuple[str, ...]) -> int | None:
        return next((i for i, h in enumerate(head) if h in names), None)

    ci, wi, si = find(NAME_COLS), find(SITE_COLS), find(STATUS_COLS)
    if ci is None or si is None:
        return [], [f"could not find the client name and status columns in the header: {rows[0]}"]
    out: dict[str, SheetRow] = {}
    problems: list[str] = []
    def cell(r: list[str], i: int | None) -> str:
        return r[i] if i is not None and i < len(r) else ""

    for n, r in enumerate(rows[1:], start=2):
        name, raw_site, raw_status = clean_name(cell(r, ci)), cell(r, wi), cell(r, si).strip()
        if not name and not raw_site.strip():
            continue  # empty row
        if not name:
            problems.append(f"row {n}: no client name, skipped")
            continue
        row = SheetRow(n, name, clean_url(raw_site), parse_status(raw_status), raw_status)
        if row.status is None:
            problems.append(f"row {n} ({name}): status '{raw_status}' not understood, skipped")
            continue
        if raw_site.strip() and not row.website:
            problems.append(f"row {n} ({name}): website '{raw_site.strip()}' not understood")
        if row.key in out:
            first = out[row.key]
            problems.append(f"row {n} ({name}): same website as row {first.line} ({first.name}), merged")
            continue
        out[row.key] = row
    return list(out.values()), problems
