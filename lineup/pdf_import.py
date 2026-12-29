"""Read an Athletic.net event-records page that a coach saved as a PDF.

The browser's "Save as PDF" keeps the page text, its position, and its links. The
links matter: Athletic.net shortens long names on screen ("Andrew Sampl…"), but every
name links to the athlete's ID, so one athlete is recognized across all events.

`import_event_records_pdf` turns the file into a small JSON-friendly payload that the
browser keeps and sends back with each lineup request. `scrape_result_from_import`
converts that payload into the same `ScrapeResult` that a link produces.
"""

from __future__ import annotations

import io
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from .domain import (
    RELAY_EVENTS,
    Performance,
    RelayPerformance,
    ScrapeResult,
    clean_text,
)
from .records import (
    athletic_api_url,
    clean_team_name,
    dedupe_performances,
    dedupe_relay_performances,
    detect_event,
    fetch_text_url,
    parse_mark,
    relay_split_base_event,
)

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_PDF_PAGES = 150
NAME_LOOKUP_TIMEOUT = 8
DIVISION_LABELS = {
    "mens": "mens", "men's": "mens", "men": "mens", "boys": "mens",
    "womens": "womens", "women's": "womens", "women": "womens", "girls": "womens",
}
HOW_TO_SAVE = (
    "Open the team's Event Records page on Athletic.net in Chrome or Edge, press Ctrl+P, "
    "choose Save as PDF, and upload that file."
)
MARK_PATTERN = re.compile(
    r"\d+\s*'\s*(?:\d+(?:\.\d+)?\s*\"?)?"  # 21' 10.25"
    r"|\d+(?::\d{2})+(?:\.\d+)?[a-z]?"  # 4:07.65 or 1:59.8h
    r"|\d+(?:\.\d+)?[a-z]?",  # 10.86, 49.4h, or 16.93m
    flags=re.I,
)


class PdfImportError(ValueError):
    """A problem with the uploaded file that the coach can act on."""


@dataclass(frozen=True)
class PdfText:
    """One run of text; x is its left edge and y its vertical center."""

    x: float
    y: float
    size: float
    text: str


@dataclass(frozen=True)
class PdfLink:
    x0: float
    y0: float
    x1: float
    y1: float
    url: str

    @property
    def y(self) -> float:
        return (self.y0 + self.y1) / 2


@dataclass
class PdfPage:
    texts: list[PdfText]
    links: list[PdfLink]


@dataclass
class _Row:
    """Everything printed on one line of one division's column."""

    texts: list[PdfText] = field(default_factory=list)
    links: list[PdfLink] = field(default_factory=list)


@dataclass
class _Entry:
    """One result; relays keep collecting athletes from the lines below it."""

    event: str
    is_split: bool
    mark: str
    athlete_ids: list[str]


def import_event_records_pdf(data: bytes, *, fetch_text=None) -> dict[str, Any]:
    """Convert an uploaded PDF into the payload used by lineup requests."""
    title, pages = extract_pdf_pages(data)
    payload = parse_event_record_pages(title, pages)
    return fill_public_names(payload, fetch_text=fetch_text)


def extract_pdf_pages(data: bytes) -> tuple[str, list[PdfPage]]:
    """Pull positioned text and links out of a PDF."""
    if not data.lstrip()[:5] == b"%PDF-":
        raise PdfImportError(f"That file is not a PDF. {HOW_TO_SAVE}")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise PdfImportError(
            "PDF uploads need one extra package on the server. "
            "Run: python -m pip install -r requirements.txt"
        ) from exc
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise PdfImportError(f"That PDF is password protected. {HOW_TO_SAVE}")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise PdfImportError(
                f"That PDF has {len(reader.pages)} pages; the limit is {MAX_PDF_PAGES}. "
                "Upload one team's event records at a time."
            )
        title = clean_text(str((reader.metadata or {}).get("/Title") or ""))
        return title, [_extract_page(page) for page in reader.pages]
    except PdfImportError:
        raise
    except Exception as exc:
        raise PdfImportError(f"That PDF could not be read ({exc}). {HOW_TO_SAVE}") from exc


def _extract_page(page: Any) -> PdfPage:
    texts: list[PdfText] = []

    def visit(text: str, cm: list[float], tm: list[float], _font: Any, size: float) -> None:
        value = clean_text(text)
        if not value:
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        baseline = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        height = float(size) * abs(tm[3] * cm[3])
        texts.append(PdfText(x, baseline + 0.3 * height, height, value))

    page.extract_text(visitor_text=visit)
    links: list[PdfLink] = []
    for reference in page.get("/Annots") or []:
        annotation = reference.get_object()
        action = annotation.get("/A")
        url = str(action.get_object().get("/URI") or "") if action else ""
        if not url:
            continue
        x0, y0, x1, y1 = (float(value) for value in annotation["/Rect"])
        links.append(PdfLink(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1), url))
    return PdfPage(texts, links)


def parse_event_record_pages(title: str, pages: list[PdfPage]) -> dict[str, Any]:
    """Interpret positioned page content as one team's event records."""
    team = _team_details(title, pages)
    columns = _division_rows(pages)
    if not any(_athlete_id(link) for rows in columns.values() for row in rows for link in row.links):
        raise PdfImportError(
            f"That PDF has no athlete links, so results cannot be matched to athletes. {HOW_TO_SAVE}"
        )
    heading_size = _event_heading_size(columns)
    seen_names: dict[str, set[str]] = defaultdict(set)
    grades: dict[str, str] = {}
    entries: dict[str, list[_Entry]] = {}
    hidden = unread = 0
    for division, rows in columns.items():
        entries[division], division_hidden, division_unread = _read_division(
            rows, heading_size, seen_names, grades
        )
        hidden += division_hidden
        unread += division_unread

    names = _display_names(seen_names, grades)
    divisions = {
        division: _division_payload(division_entries, names)
        for division, division_entries in entries.items()
    }
    counts = {
        division: len(data["performances"]) + len(data["relays"]) + len(data["splits"])
        for division, data in divisions.items()
    }
    if not sum(counts.values()):
        raise PdfImportError(
            "Every result in that PDF is hidden by Athletic.net. Sign in to an account that can "
            "see this team's results, then save the page again."
            if hidden
            else f"No event results were found in that PDF. {HOW_TO_SAVE}"
        )
    warnings = []
    if hidden:
        warnings.append(
            f"Athletic.net hid {_result_count(hidden)} on this page, which this lineup leaves out. "
            "Sign in to an account that can see them and save the page again."
        )
    if unread:
        warnings.append(f"Left out {_result_count(unread)} that could not be read.")
    return {
        "kind": "athletic-net-pdf",
        **team,
        "counts": counts,
        "divisions": divisions,
        "athleteIds": {names[athlete_id]: athlete_id for athlete_id in names},
        "warnings": warnings,
    }


def _result_count(count: int) -> str:
    return f"{count} result{'' if count == 1 else 's'}"


def _team_details(title: str, pages: list[PdfPage]) -> dict[str, Any]:
    """Find the team, season, and year that the page describes."""
    texts = [text for page in pages[:1] for text in page.texts]
    ordered = " ".join(text.text for text in sorted(texts, key=lambda text: (-round(text.y), text.x)))
    season = re.search(r"\b(\d{4})\s+(Outdoor|Indoor)\s+Event\s+Records\b", ordered, flags=re.I)
    if season:
        year, season_type = season.group(1), season.group(2)
    else:
        season = re.search(r"\b(Outdoor|Indoor)\s+Track.*?\b(\d{4})\b", title, flags=re.I)
        if not season or "event records" not in title.lower():
            raise PdfImportError(
                f"That PDF does not look like an Athletic.net Event Records page. {HOW_TO_SAVE}"
            )
        year, season_type = season.group(2), season.group(1)

    team_id = team_name = ""
    for page in pages:
        for link in page.links:
            match = re.search(r"/team/(\d+)/track-and-field-(?:outdoor|indoor)", link.url, flags=re.I)
            if match:
                team_id = match.group(1)
                team_name = _text_in_links(page.texts, [link])
                break
        if team_id:
            break
    title_name = re.search(r"Event Records:\s*(.+?)\s+-\s+", title)
    return {
        "teamName": clean_team_name(title_name.group(1) if title_name else team_name) or "",
        "teamId": team_id,
        "seasonType": season_type.lower(),
        "year": int(year),
    }


def _division_rows(pages: list[PdfPage]) -> dict[str, list[_Row]]:
    """Split the page into one top-to-bottom list of rows per division."""
    headings: list[tuple[int, float, float, str]] = []
    for number, page in enumerate(pages):
        for text in page.texts:
            division = DIVISION_LABELS.get(text.text.lower())
            if division and division not in {heading[3] for heading in headings}:
                headings.append((number, -text.y, text.x, division))
    if not headings:
        raise PdfImportError(
            f"The Mens and Womens headings were not found in that PDF. {HOW_TO_SAVE}"
        )
    headings.sort(key=lambda heading: heading[2])
    gap = headings[-1][2] - headings[0][2]
    side_by_side = len(headings) > 1 and gap > 100
    # Rows start slightly left of their heading, which follows an icon.
    boundary = headings[-1][2] - 0.1 * gap

    def division_at(number: int, x: float, y: float) -> str | None:
        if side_by_side:
            return headings[-1][3] if x >= boundary else headings[0][3]
        above = [heading for heading in headings if heading[:2] <= (number, -y)]
        return max(above)[3] if above else None

    columns: dict[str, list[_Row]] = {heading[3]: [] for heading in headings}
    for number, page in enumerate(pages):
        link_heights = sorted(link.y1 - link.y0 for link in page.links if _athlete_id(link))
        tolerance = 0.4 * link_heights[len(link_heights) // 2] if link_heights else 5.0
        items: dict[str, list[tuple[float, PdfText | PdfLink]]] = defaultdict(list)
        for item in [*page.texts, *page.links]:
            division = division_at(
                number, item.x if isinstance(item, PdfText) else item.x0, item.y
            )
            if division:
                items[division].append((item.y, item))
        for division, positioned in items.items():
            row_y: float | None = None
            for y, item in sorted(positioned, key=lambda pair: -pair[0]):
                if row_y is None or row_y - y > tolerance:
                    columns[division].append(_Row())
                    row_y = y
                row = columns[division][-1]
                (row.texts if isinstance(item, PdfText) else row.links).append(item)
    for rows in columns.values():
        for row in rows:
            row.texts.sort(key=lambda text: text.x)
    return columns


def _read_division(
    rows: list[_Row],
    heading_size: float,
    seen_names: dict[str, set[str]],
    grades: dict[str, str],
) -> tuple[list[_Entry], int, int]:
    """Walk one division's rows, attaching each result to its event and athletes."""
    entries: list[_Entry] = []
    event: str | None = None
    is_split = False
    current: _Entry | None = None
    hidden = unread = 0
    for row in rows:
        athlete_links: dict[str, list[PdfLink]] = defaultdict(list)
        for link in row.links:
            athlete_id = _athlete_id(link)
            if athlete_id:
                athlete_links[athlete_id].append(link)
        result_links = [link for link in row.links if "/result/" in link.url]

        if not athlete_links and not result_links:
            heading = " ".join(
                text.text for text in row.texts if _same_size(text.size, heading_size)
            )
            if heading:
                split_event = relay_split_base_event(heading)
                event, is_split = split_event or detect_event(heading), bool(split_event)
                current = None
            continue

        result_x = min((link.x0 for link in result_links), default=float("inf"))
        for athlete_id, links in athlete_links.items():
            name = _text_in_links(row.texts, links, before=result_x).replace(" …", "…")
            if name.strip("…") and not re.search(r"\d", name):
                seen_names[athlete_id].add(name)
            grade = [
                text.text
                for text in row.texts
                if text.x < min(link.x0 for link in links) and re.fullmatch(r"\d{1,2}", text.text)
            ]
            if grade:
                grades[athlete_id] = grade[-1]
        if not event:
            continue

        starts_result = bool(result_links) or any(
            re.fullmatch(r"\d+\.", text.text) for text in row.texts
        )
        if not starts_result:
            if current and event in RELAY_EVENTS:
                current.athlete_ids.extend(athlete_links)
            continue
        current = None
        printed = _text_in_links(row.texts, result_links) if result_links else ""
        match = MARK_PATTERN.match(printed)
        mark = clean_text(match.group(0)) if match else ""
        if mark.lower().endswith("x"):
            # Athletic.net prints placeholders such as 22.22x for results it will not show.
            hidden += 1
            continue
        if not mark or not athlete_links or not parse_mark(mark, event):
            unread += 1
            continue
        current = _Entry(event, is_split, mark, list(athlete_links))
        entries.append(current)

    complete = [
        entry
        for entry in entries
        if all(seen_names.get(athlete_id) for athlete_id in entry.athlete_ids)
        and (entry.event not in RELAY_EVENTS or len(entry.athlete_ids) >= 4)
    ]
    return complete, hidden, unread + len(entries) - len(complete)


def _division_payload(entries: list[_Entry], names: dict[str, str]) -> dict[str, list[Any]]:
    data: dict[str, list[Any]] = {"performances": [], "relays": [], "splits": []}
    for entry in entries:
        athletes = [names[athlete_id] for athlete_id in entry.athlete_ids]
        if entry.event in RELAY_EVENTS:
            data["relays"].append([entry.event, entry.mark, athletes[:4]])
        else:
            key = "splits" if entry.is_split else "performances"
            data[key].append([athletes[0], entry.event, entry.mark])
    return data


def _display_names(seen_names: dict[str, set[str]], grades: dict[str, str]) -> dict[str, str]:
    """Give every athlete ID one distinct name, preferring a complete one."""
    chosen = {
        athlete_id: max(variants, key=lambda name: (not name.endswith("…"), len(name), name))
        for athlete_id, variants in seen_names.items()
    }
    return _distinct_names(chosen, grades)


def _distinct_names(chosen: dict[str, str], grades: dict[str, str]) -> dict[str, str]:
    """Label athletes who share a name so their results are never combined."""
    shared = {name for name, count in Counter(map(str.lower, chosen.values())).items() if count > 1}
    names: dict[str, str] = {}
    used: Counter[str] = Counter()
    for athlete_id, name in sorted(chosen.items()):
        if name.lower() in shared:
            label = f"{name} (grade {grades.get(athlete_id, '?')}"
            used[label.lower()] += 1
            repeat = used[label.lower()]
            name = f"{label}{f', #{repeat}' if repeat > 1 else ''})"
        names[athlete_id] = name
    return names


def fill_public_names(payload: dict[str, Any], *, fetch_text=None) -> dict[str, Any]:
    """Complete shortened names from results Athletic.net shows publicly, when it can.

    This is optional polish: the import is already usable, so any failure is ignored.
    """
    athlete_ids: dict[str, str] = payload.pop("athleteIds", {})
    shortened = {
        athlete_id: name for name, athlete_id in athlete_ids.items() if name.endswith("…")
    }
    if not shortened or not payload["teamId"]:
        return payload
    fetch = fetch_text or (lambda url: fetch_text_url(url, timeout=NAME_LOOKUP_TIMEOUT))
    season_id = payload["year"] + (10000 if payload["seasonType"] == "indoor" else 0)
    try:
        public = _public_athlete_names(json.loads(fetch(athletic_api_url(payload["teamId"], season_id))))
    except Exception:
        return payload
    taken = {name.lower() for name in athlete_ids}
    renamed: dict[str, str] = {}
    for athlete_id, name in shortened.items():
        full_name = public.get(athlete_id, "")
        if full_name.lower().startswith(name[:-1].strip().lower()) and full_name.lower() not in taken:
            taken.add(full_name.lower())
            renamed[name] = full_name
    for data in payload["divisions"].values():
        for key in ("performances", "splits"):
            data[key] = [[renamed.get(row[0], row[0]), *row[1:]] for row in data[key]]
        data["relays"] = [
            [event, mark, [renamed.get(name, name) for name in athletes]]
            for event, mark, athletes in data["relays"]
        ]
    return payload


def _public_athlete_names(response: dict[str, Any]) -> dict[str, str]:
    """Map athlete IDs to full names, ignoring results that Athletic.net hides."""
    names: dict[str, str] = {}
    visible_results = set()
    for record in response.get("eventRecords") or []:
        if record.get("blurred"):
            continue
        visible_results.add(record.get("IDResult"))
        if record.get("PersonalEvent") and record.get("LastName"):
            names[str(record.get("IDAthlete"))] = clean_text(
                f"{record.get('FirstName') or ''} {record['LastName']}"
            )
    for member in response.get("relayMembers") or []:
        if member.get("IDResult") in visible_results and member.get("Name"):
            names.setdefault(str(member.get("IDAthlete")), clean_text(str(member["Name"])))
    return names


def scrape_result_from_import(
    payload: dict[str, Any], team_role: str = "school", source: str = "", gender: str = "mens"
) -> ScrapeResult:
    """Build one division's records from an uploaded file's payload."""
    team_name = clean_text(str(payload.get("teamName") or "")) or source
    division = (payload.get("divisions") or {}).get(gender) or {}

    def performances(key: str) -> list[Performance]:
        found = []
        for athlete, event, mark in division.get(key) or []:
            parsed = parse_mark(str(mark), event)
            if parsed:
                found.append(
                    Performance(
                        clean_text(athlete), event, str(mark), parsed[0], parsed[1], team_name, team_role
                    )
                )
        return dedupe_performances(found)

    relays = []
    for event, mark, athletes in division.get("relays") or []:
        parsed = parse_mark(str(mark), event)
        if parsed and event in RELAY_EVENTS and len(athletes) == 4:
            relays.append(
                RelayPerformance(
                    event,
                    tuple(clean_text(name) for name in athletes),  # type: ignore[arg-type]
                    str(mark),
                    parsed[0],
                    team_name,
                    team_role,
                )
            )
    result = ScrapeResult(
        performances("performances"), dedupe_relay_performances(relays), performances("splits")
    )
    if not result.performances:
        raise RuntimeError(f"The {team_name} PDF has no {gender.title()} individual results.")
    return result


def _athlete_id(link: PdfLink) -> str | None:
    match = re.search(r"/athlete/(\d+)(?:/|$)", link.url)
    return match.group(1) if match else None


def _text_in_links(
    texts: list[PdfText], links: list[PdfLink], before: float = float("inf")
) -> str:
    """Join the text that sits on top of a link; one name can span several link boxes."""
    left = min(link.x0 for link in links) - 1
    # The next cell can start exactly where this link ends, so stop just short of it.
    right = min(max(link.x1 for link in links), before) - 0.5
    bottom = min(link.y0 for link in links)
    top = max(link.y1 for link in links)
    inside = [text for text in texts if left <= text.x < right and bottom <= text.y <= top]
    return clean_text(" ".join(text.text for text in sorted(inside, key=lambda text: text.x)))


def _event_heading_size(columns: dict[str, list[_Row]]) -> float:
    """Learn the text size of event headings from the ones that name a known event.

    Matching on size also catches headings for events this app does not use, whose results
    must not be credited to the event above them. It skips the browser's page headers.
    """
    sizes = Counter(
        round(row.texts[0].size, 2)
        for rows in columns.values()
        for row in rows
        if row.texts and not row.links and detect_event(" ".join(text.text for text in row.texts))
    )
    return sizes.most_common(1)[0][0] if sizes else 0.0


def _same_size(size: float, other: float) -> bool:
    return abs(size - other) <= 0.03 * other


__all__ = [
    "MAX_PDF_BYTES",
    "PdfImportError",
    "PdfLink",
    "PdfPage",
    "PdfText",
    "extract_pdf_pages",
    "fill_public_names",
    "import_event_records_pdf",
    "parse_event_record_pages",
    "scrape_result_from_import",
]
