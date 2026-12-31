"""Read Athletic.net Event Records pages saved as PDFs, without visiting their links.

The browser's "Save as PDF" keeps the page text, its position, and its links. The links
matter: Athletic.net shortens long names on screen ("Andrew Sampl…"), but every name
links to the athlete's ID, so one athlete is recognized across all events.

`parse_records_pdf` turns a file into the team data that the browser reviews and keeps.
`prepare_pdf_sources` checks that data on each lineup request and serves it to the
optimizer in place of a scraped link.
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
    FIELD_EVENTS, RELAY_EVENTS, TRACK_EVENTS, Performance, RelayPerformance,
    ScrapeResult, clean_text, normalize_athlete_name,
)
from .records import (
    athletic_api_url, dedupe_performances, dedupe_relay_performances, detect_event,
    fetch_text_url, parse_athletic_team_url, parse_mark, relay_split_base_event,
)

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_PAGES = 150
NAME_LOOKUP_TIMEOUT = 8
_DIVISIONS = {
    "mens": "mens", "men's": "mens", "men": "mens", "boys": "mens",
    "womens": "womens", "women's": "womens", "women": "womens", "girls": "womens",
}
_PRINT_HELP = (
    "Open the team's Event Records page on Athletic.net in Chrome or Edge, press Ctrl+P, "
    "choose Save as PDF with all pages included, and upload that file."
)
_ATHLETE = re.compile(r"athletic\.net/athlete/(\d+)(?:/|$)", re.I)
_RESULT = re.compile(r"athletic\.net/result(?:/([^/?#]*)|(?=[?#]|$))", re.I)
_TEAM = re.compile(r"athletic\.net/team/(\d+)/track-and-field-(indoor|outdoor)", re.I)
_TIME = re.compile(r"(?:\d+:)?\d{1,3}(?:\.\d{1,3})?(?:ht|h|a|c|fat)?", re.I)
_FIELD = re.compile(r"""(?:\d{1,3}'\s*\d{1,2}(?:\.\d+)?"?|\d{1,3}(?:\.\d+)?\s*m)""", re.I)
_PLACEHOLDER = re.compile(r"[\d:.'\" ]*\d[\d:.'\" ]*x", re.I)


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


def parse_records_pdf(content: bytes) -> dict[str, Any]:
    """Extract only the records required for the optimizer; never save the uploaded PDF."""
    title, pages = _read_pages(content)
    return _parse_pages(title, pages)


def _read_pages(content: bytes) -> tuple[str, list[PdfPage]]:
    """Pull positioned text and links out of a PDF."""
    if len(content) > MAX_PDF_BYTES:
        raise ValueError(f"Choose a PDF file of up to {MAX_PDF_BYTES // (1024 * 1024)} MB.")
    if not content.startswith(b"%PDF-"):
        raise ValueError(f"That file is not a PDF. {_PRINT_HELP}")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError(
            "PDF uploads need one extra package on the server. "
            "Run: python -m pip install -r requirements.txt"
        ) from exc
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            raise ValueError(f"That PDF is password protected. {_PRINT_HELP}")
        if not 1 <= len(reader.pages) <= MAX_PAGES:
            raise ValueError(f"Choose a PDF with 1 to {MAX_PAGES} pages.")
        title = clean_text(str((reader.metadata or {}).get("/Title") or ""))
        pages = [_read_page(page) for page in reader.pages]
    except ValueError as exc:
        if str(exc).endswith((_PRINT_HELP, " pages.")):
            raise
        raise ValueError(f"Cannot read this PDF. {_PRINT_HELP}") from exc
    except Exception as exc:
        raise ValueError(f"Cannot read this PDF. {_PRINT_HELP}") from exc
    _require_all_pages(pages)
    return title, pages


def _read_page(page: Any) -> PdfPage:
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


def _require_all_pages(pages: list[PdfPage]) -> None:
    """Use the printed "3/19" footer, when present, to catch a partial printout."""
    for number, page in enumerate(pages, 1):
        if not page.texts:
            continue
        bottom = min(text.y for text in page.texts)
        footer = "".join(
            text.text
            for text in sorted(page.texts, key=lambda text: text.x)
            if text.y - bottom < 2
        )
        printed = re.search(r"/event-records\D*?(\d+)/(\d+)$", footer.replace(" ", ""))
        if printed and (int(printed[1]) != number or int(printed[2]) != len(pages)):
            raise ValueError(f"The PDF is missing pages or out of order. {_PRINT_HELP}")


def _parse_pages(title: str, pages: list[PdfPage]) -> dict[str, Any]:
    """Interpret positioned page content as one team's event records."""
    team = _team_info(title, pages)
    columns = _division_rows(pages)
    if not any(_athlete_id(link) for rows in columns.values() for row in rows for link in row.links):
        raise ValueError(f"No linked event records found. {_PRINT_HELP}")
    heading_size = _event_heading_size(columns)
    team["divisions"] = {
        gender: _read_division(columns[gender], heading_size)
        for gender in ("mens", "womens")
        if gender in columns
    }
    for division in team["divisions"].values():
        if division["records"]:
            parsed = division_records(team["name"], division, "school")
            division["counts"] = {
                "marks": len(parsed.performances), "relays": len(parsed.relay_history),
                "splits": len(parsed.relay_splits),
            }
    if not any(division["records"] for division in team["divisions"].values()):
        if any(division["hidden"] for division in team["divisions"].values()):
            raise ValueError(
                "Athletic.net hid every result in this PDF. Sign in to an account that can see "
                "this team's results, then save the page again."
            )
        raise ValueError(f"No event results were found in that PDF. {_PRINT_HELP}")
    return team


def _team_info(title: str, pages: list[PdfPage]) -> dict[str, Any]:
    """Read the team, season, and year that the page describes."""
    ordered = " ".join(
        text.text for text in sorted(pages[0].texts, key=lambda text: (-round(text.y), text.x))
    )
    season = re.search(r"\b(\d{4})\s+(Indoor|Outdoor)\s+Event\s+Records\b", ordered, re.I)
    link = next((link for link in pages[0].links if _TEAM.search(link.url)), None)
    if not season or not link:
        raise ValueError(f"That PDF is not an Athletic.net Event Records page. {_PRINT_HELP}")
    printed_title = re.search(r"Event Records:\s*(.+?)\s+-\s+", title)
    name = printed_title[1] if printed_title else _text_in_links(pages[0].texts, [link])
    return {
        "name": clean_text(name) or "Unnamed team",
        "teamId": _TEAM.search(link.url)[1],
        "season": season[2].lower(),
        "year": season[1],
    }


def _division_rows(pages: list[PdfPage]) -> dict[str, list[_Row]]:
    """Split the page into one top-to-bottom list of rows per division."""
    headings: list[tuple[int, float, float, str]] = []
    for number, page in enumerate(pages):
        for text in page.texts:
            division = _DIVISIONS.get(text.text.lower())
            if division and division not in {heading[3] for heading in headings}:
                headings.append((number, -text.y, text.x, division))
    if not headings:
        raise ValueError(f"The Mens and Womens headings were not found. {_PRINT_HELP}")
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


def _read_division(rows: list[_Row], heading_size: float) -> dict[str, Any]:
    """Attach each result to its event and athletes, across page breaks."""
    names: dict[str, str] = {}
    grades: dict[str, str] = {}
    found: list[dict[str, Any]] = []
    event: str | None = None
    split = False
    pending: dict[str, Any] | None = None
    hidden = unread = 0
    for row in rows:
        athletes: dict[str, list[PdfLink]] = defaultdict(list)
        for link in row.links:
            if _athlete_id(link):
                athletes[_athlete_id(link)].append(link)
        results = [link for link in row.links if _RESULT.search(link.url)]

        if not athletes and not results:
            heading = " ".join(
                text.text for text in row.texts if _same_size(text.size, heading_size)
            )
            if heading:
                split = bool(relay_split_base_event(heading))
                event = relay_split_base_event(heading) or detect_event(heading)
                pending = None
            continue

        result_x = min((link.x0 for link in results), default=float("inf"))
        for athlete_id, links in athletes.items():
            name = _text_in_links(row.texts, links, before=result_x).replace(" …", "…")
            if name.strip("…") and not re.search(r"\d", name):
                names[athlete_id] = max(
                    names.get(athlete_id, ""), name,
                    key=lambda value: (not value.endswith("…"), len(value)) if value else (False, 0),
                )
            grade = [
                text.text
                for text in row.texts
                if text.x < min(link.x0 for link in links) and re.fullmatch(r"\d{1,2}", text.text)
            ]
            if grade:
                grades[athlete_id] = grade[-1]
        if not event:
            continue

        if not results and not any(re.fullmatch(r"\d+\.", text.text) for text in row.texts):
            if pending and event in RELAY_EVENTS:
                pending["athletes"].extend(athletes)
            continue
        pending = None
        mark = _text_in_links(row.texts, results).split("(")[0].strip(" *") if results else ""
        if _is_hidden(row, results, mark):
            hidden += 1
        elif not athletes or not _valid_mark(event, mark):
            unread += 1
        else:
            pending = {"event": event, "mark": mark, "athletes": list(athletes), "split": split}
            found.append(pending)

    records = []
    for record in found:
        if record["event"] in RELAY_EVENTS:
            record["athletes"] = record["athletes"][:4]
        needed = 4 if record["event"] in RELAY_EVENTS else 1
        if len(set(record["athletes"])) == needed and all(names.get(key) for key in record["athletes"]):
            records.append(record)
        else:
            unread += 1
    used = {key for record in records for key in record["athletes"]}
    return {
        "athletes": _distinct_names({key: names[key] for key in names if key in used}, grades),
        "records": records,
        "hidden": hidden,
        "unread": unread,
    }


def _is_hidden(row: _Row, results: list[PdfLink], mark: str) -> bool:
    """Spot results that Athletic.net withholds and fills with placeholder marks.

    Most end in "x" (22.22x), but some look real (2' 2"). None has a real result code.
    """
    if any(_PLACEHOLDER.fullmatch(text) for text in [mark, *(text.text for text in row.texts)]):
        return True
    codes = [_RESULT.search(link.url)[1] for link in results]
    return bool(codes) and all(
        not code or code.lower() in {"0", "null", "none", "undefined"} for code in codes
    )


def _valid_mark(event: str, mark: str) -> bool:
    pattern = _FIELD if event in FIELD_EVENTS else _TIME
    return bool(pattern.fullmatch(mark)) and parse_mark(mark, event) is not None


def _distinct_names(names: dict[str, str], grades: dict[str, str]) -> dict[str, str]:
    """Label athletes who share a printed name. The optimizer uses names as keys."""
    shared = Counter(normalize_athlete_name(name) for name in names.values())
    labels: Counter[str] = Counter()
    distinct = {}
    for key, name in names.items():
        if shared[normalize_athlete_name(name)] > 1:
            label = f"{name} (grade {grades.get(key, '?')}"
            labels[label.lower()] += 1
            repeat = labels[label.lower()]
            name = f"{label}{f', #{repeat}' if repeat > 1 else ''})"
        distinct[key] = name
    return distinct


def fill_public_names(team: dict[str, Any], fetch_text=None) -> dict[str, Any]:
    """Complete shortened names from results that Athletic.net shows publicly.

    This is optional polish: coaches can type the names themselves, so failures are ignored.
    """
    if not any(
        name.endswith("…")
        for division in team["divisions"].values()
        for name in division["athletes"].values()
    ):
        return team
    fetch = fetch_text or (lambda url: fetch_text_url(url, timeout=NAME_LOOKUP_TIMEOUT))
    season_id = int(team["year"]) + (10000 if team["season"] == "indoor" else 0)
    try:
        public = _public_athlete_names(json.loads(fetch(athletic_api_url(team["teamId"], season_id))))
    except Exception:
        return team
    for division in team["divisions"].values():
        names = division["athletes"]
        taken = {normalize_athlete_name(name) for name in names.values()}
        for key, name in names.items():
            full = public.get(key, "")
            if (
                name.endswith("…")
                and full.lower().startswith(name[:-1].strip().lower())
                and normalize_athlete_name(full) not in taken
            ):
                taken.add(normalize_athlete_name(full))
                names[key] = full
    return team


def _public_athlete_names(response: dict[str, Any]) -> dict[str, str]:
    """Map athlete IDs to full names, ignoring results that Athletic.net hides."""
    names: dict[str, str] = {}
    visible = set()
    for record in response.get("eventRecords") or []:
        if record.get("blurred") or record.get("IDResult") in (None, 0, "0"):
            continue
        visible.add(record["IDResult"])
        if record.get("PersonalEvent") and record.get("LastName"):
            names[str(record.get("IDAthlete"))] = clean_text(
                f"{record.get('FirstName') or ''} {record['LastName']}"
            )
    for member in response.get("relayMembers") or []:
        if member.get("IDResult") in visible and member.get("Name"):
            names.setdefault(str(member.get("IDAthlete")), clean_text(str(member["Name"])))
    return names


def _athlete_id(link: PdfLink) -> str | None:
    match = _ATHLETE.search(link.url)
    return match[1] if match else None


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


def division_records(source: str, division: dict[str, Any], role: str) -> ScrapeResult:
    """Validate the browser's reviewed records and construct the normal optimizer input."""
    names = {key: clean_text(name) for key, name in division["athletes"].items()}
    keys = {normalize_athlete_name(name) for name in names.values()}
    if "" in keys or len(keys) != len(names):
        raise ValueError(f"{source}: each athlete needs a unique name.")
    individual, relays, splits = [], [], []
    for row in division["records"]:
        event, mark = row["event"], row["mark"]
        if event not in FIELD_EVENTS | TRACK_EVENTS or not _valid_mark(event, mark):
            raise ValueError(f"{source}: invalid PDF event or mark.")
        value, timed = parse_mark(mark, event)
        athletes = tuple(names[key] for key in row["athletes"])
        if event in RELAY_EVENTS:
            if len(athletes) != 4 or len(set(athletes)) != 4:
                raise ValueError(f"{source}: incomplete {event} team at {mark}. {_PRINT_HELP}")
            relays.append(RelayPerformance(event, athletes, mark, value, source, role))
        else:
            (athlete,) = athletes
            target = splits if row["split"] else individual
            target.append(Performance(athlete, event, mark, value, timed, source, role))
    return ScrapeResult(
        dedupe_performances(individual), dedupe_relay_performances(relays),
        dedupe_performances(splits), is_preview=bool(division.get("hidden")),
    )


def prepare_pdf_sources(payload, season, gender, fetch_team):
    """Bind each upload to its own team URL for this request, without a shared cache."""
    school = clean_text(payload.get("schoolUrl", ""))
    opponents = [clean_text(url) for url in payload.get("opponentUrls", []) if clean_text(url)]
    home = payload.get("schoolPdf")
    if home and school:
        raise ValueError("Choose either a school URL or a school PDF, not both.")
    if not home and not school:
        raise ValueError("Enter a school Athletic.net event records URL or upload its PDF.")
    wanted = ("mens", "womens") if gender in {"both", "all"} else (gender,)
    uploads = {}
    seen = set()
    for url in ([school] if school else []) + opponents:
        team_id, _, _ = parse_athletic_team_url(url)
        seen.add(team_id)

    def register(team, role):
        name = clean_text(team["name"])
        team_id = team["teamId"]
        if not name or not re.fullmatch(r"\d+", team_id) or not re.fullmatch(r"\d{4}", team["year"]):
            raise ValueError("Invalid team information. Upload the Event Records PDF again.")
        if team["season"] != season:
            raise ValueError(f"{name}: select {team['season'].title()} season to use this PDF.")
        if team_id in seen:
            raise ValueError(f"{name} is already entered. Use only one link or PDF per school.")
        seen.add(team_id)
        url = f"https://www.athletic.net/team/{team_id}/track-and-field-{season}/{team['year']}/event-records"
        available = {
            division: division_records(name, team["divisions"][division], role)
            for division in wanted
            if (team["divisions"].get(division) or {}).get("records")
        }
        missing = [division for division in wanted if division not in available]
        # An opponent without one division can still compete in the other.
        if missing and (role == "school" or not available):
            raise ValueError(f"{name}: no {missing[0].title()} records in this PDF. Check the division.")
        uploads[url] = name, available
        return url

    if home:
        school = register(home, "school")
    for team in payload.get("opponentPdfs", []):
        opponents.append(register(team, "opponent"))

    def read_team(url, role, fallback, division):
        if url not in uploads:
            return fetch_team(url, role, fallback, division)
        name, available = uploads[url]
        if division not in available:
            raise ValueError(f"{name}: no {division.title()} records in this PDF.")
        return available[division]

    return school, opponents, read_team
