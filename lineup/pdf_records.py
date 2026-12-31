"""Read linked Athletic.net Event Records printouts, without visiting any PDF links."""

from __future__ import annotations

import io
import re
from collections import Counter, defaultdict

from .domain import (
    FIELD_EVENTS, RELAY_EVENTS, TRACK_EVENTS, Performance, RelayPerformance,
    ScrapeResult, clean_text, normalize_athlete_name,
)
from .records import (
    dedupe_performances, dedupe_relay_performances, detect_event, parse_athletic_team_url, parse_mark,
    relay_split_base_event,
)

MAX_PDF_BYTES = 16 * 1024 * 1024
MAX_PAGES = 80
_LINK = re.compile(r"^https?://(?:www\.)?athletic\.net/(athlete|result)/([^/?#]+)", re.I)
_TEAM = re.compile(r"athletic\.net/team/(\d+)/track-and-field-(indoor|outdoor)", re.I)
_PRINT_HELP = "Use Print > Save as PDF on the Athletic.net Event Records page with links and all pages included."
_TIME = re.compile(r"(?:\d+:)?\d{1,3}\.\d{1,3}(?:ht|h|a|c|fat)?", re.I)
_FIELD = re.compile(r"""(?:\d{1,3}'\s*\d{1,2}(?:\.\d+)?"?|\d{1,3}(?:\.\d+)?\s*m)""", re.I)


def _page_columns(page, two_columns):
    """Join each printed name and mark to its link rectangle, not to grades, wind or dates."""
    from pdfplumber.utils import cluster_objects

    columns = [[], []] if two_columns else [[]]
    for char in page.chars:
        columns[int(two_columns and char["x0"] >= page.width / 2)].append(char)
    links = [[] for _ in columns]
    for box in page.hyperlinks:
        match = _LINK.match(box["uri"])
        if match:
            links[int(two_columns and box["x0"] >= page.width / 2)].append(
                (box, match[1].lower(), match[2])
            )
    for side, chars in enumerate(columns):
        for line in cluster_objects(chars, "top", 3):
            line.sort(key=lambda c: c["x0"])
            center = (line[0]["top"] + line[0]["bottom"]) / 2
            cells = defaultdict(list)
            for box, kind, key in links[side]:
                if box["top"] <= center < box["bottom"]:
                    cells[kind, key].append(box)
            if not cells:
                yield side, clean_text("".join(c["text"] for c in line)), None, None
                continue
            row = {}
            for (kind, key), boxes in cells.items():
                # Chrome can give the ellipsis its own link with the same athlete ID.
                left = min(b["x0"] for b in boxes)
                right = max(b["x1"] for b in boxes)
                text = "".join(c["text"] for c in line if left <= (c["x0"] + c["x1"]) / 2 < right)
                row[kind] = (key, clean_text(text))
            yield side, None, row.get("athlete"), row.get("result")


def _team_info(first):
    """Read the printed team header, season and division labels."""
    lines = first.extract_text_lines(return_chars=False)
    text = "\n".join(line["text"] for line in lines)
    season = re.search(r"\b(\d{4}) (Indoor|Outdoor) Event Records\b", text, re.I)
    link = next((b for b in first.hyperlinks if _TEAM.search(b["uri"])), None)
    if not season or not link:
        raise ValueError("Missing team or season. " + _PRINT_HELP)
    team = _TEAM.search(link["uri"])
    name = next((line["text"] for line in lines
                 if link["top"] <= (line["top"] + line["bottom"]) / 2 <= link["bottom"]), "")
    genders = [match.lower() for match in re.findall(r"\b(?:Mens|Womens)\b", text, re.I)]
    if not name or team[2].lower() != season[2].lower() or genders not in (
        ["mens", "womens"], ["mens"], ["womens"]
    ):
        raise ValueError("Unrecognized team or division layout. " + _PRINT_HELP)
    return {
        "name": name, "teamId": team[1], "season": season[2].lower(), "year": season[1],
        "divisions": {gender: {"athletes": {}, "records": []} for gender in genders},
    }


def _read_division(lines, division):
    """Keep event and relay state across page breaks within one division only."""
    names, records = division["athletes"], division["records"]
    event = pending = None
    split = False
    for heading, athlete, result in lines:
        if heading is not None:
            if re.fullmatch(r"\d+/\d+", heading) or "Event Records" in heading or "athletic.net" in heading:
                continue
            if re.match(r"^(?:\d+\s*(?:m|x)|[a-z]+ (?:Jump|Vault|Put)|Discus)", heading, re.I):
                split = bool(relay_split_base_event(heading))
                event = detect_event(heading)
                pending = None
            continue
        if not event:
            continue
        if not athlete or not athlete[1]:
            raise ValueError(f"Missing athlete in {event}. " + _PRINT_HELP)
        key, name = athlete
        previous = names.get(key, "")
        if not previous or previous.endswith("\u2026") and (
            not name.endswith("\u2026") or len(name) > len(previous)
        ):
            names[key] = name
        if result:
            mark = result[1].split("(")[0].strip()
            if not (_FIELD if event in FIELD_EVENTS else _TIME).fullmatch(mark):
                raise ValueError(f"Missing or unreadable mark for {name} in {event}. Check for a limited preview.")
            pending = {"event": event, "mark": mark, "athletes": [key], "split": split}
            records.append(pending)
        elif pending and event in RELAY_EVENTS:
            pending["athletes"].append(key)
        else:
            raise ValueError(f"Missing result for {name} in {event}. " + _PRINT_HELP)
    # The optimizer uses names as keys. Never merge different IDs with the same printed label.
    counts = Counter(normalize_athlete_name(name) for name in names.values())
    for key, name in names.items():
        if counts[normalize_athlete_name(name)] > 1:
            names[key] = f"{name} #{key}"


def parse_records_pdf(content: bytes) -> dict:
    """Extract only the records required for the optimizer; never save the uploaded PDF."""
    if not content.startswith(b"%PDF-") or len(content) > MAX_PDF_BYTES:
        raise ValueError("Choose a PDF file of up to 16 MB.")
    try:
        import pdfplumber
    except ImportError as exc:
        raise ValueError("PDF support requires the server's requirements.txt dependencies.") from exc
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            if not 1 <= len(pdf.pages) <= MAX_PAGES:
                raise ValueError(f"Choose a PDF with 1 to {MAX_PAGES} pages.")
            team = _team_info(pdf.pages[0])
            columns = [[] for _ in team["divisions"]]
            for number, pg in enumerate(pdf.pages, 1):
                footer = pg.crop((0, pg.height * 0.95, pg.width, pg.height)).extract_text()
                pages = re.search(r"/event-records\s+(\d+)/(\d+)\s*$", footer)
                if pages and (int(pages[1]) != number or int(pages[2]) != len(pdf.pages)):
                    raise ValueError("The PDF is missing pages or out of order. " + _PRINT_HELP)
                for side, heading, athlete, result in _page_columns(pg, len(columns) == 2):
                    columns[side].append((heading, athlete, result))
                pg.close()
        for lines, division in zip(columns, team["divisions"].values()):
            _read_division(lines, division)
            if division["records"]:
                parsed = division_records(team["name"], division, "school")
                division["counts"] = {
                    "marks": len(parsed.performances), "relays": len(parsed.relay_history),
                    "splits": len(parsed.relay_splits),
                }
        if not any(d["records"] for d in team["divisions"].values()):
            raise ValueError("No linked event records found. " + _PRINT_HELP)
        return team
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Cannot read this PDF. " + _PRINT_HELP) from exc


def division_records(source, division, role):
    """Validate the browser's reviewed records and construct the normal optimizer input."""
    names = {key: clean_text(name) for key, name in division["athletes"].items()}
    keys = {normalize_athlete_name(name) for name in names.values()}
    if "" in keys or len(keys) != len(names):
        raise ValueError(f"{source}: each athlete needs a unique name.")
    individual, relays, splits = [], [], []
    for row in division["records"]:
        event, mark = row["event"], row["mark"]
        if event not in FIELD_EVENTS | TRACK_EVENTS or not (
            _FIELD if event in FIELD_EVENTS else _TIME
        ).fullmatch(mark):
            raise ValueError(f"{source}: invalid PDF event or mark.")
        value, timed = parse_mark(mark, event)
        athletes = tuple(names[key] for key in row["athletes"])
        if event in RELAY_EVENTS:
            if len(athletes) != 4 or len(set(athletes)) != 4:
                raise ValueError(f"{source}: incomplete {event} team at {mark}. " + _PRINT_HELP)
            relays.append(RelayPerformance(event, athletes, mark, value, source, role))
        else:
            (athlete,) = athletes
            target = splits if row["split"] else individual
            target.append(Performance(athlete, event, mark, value, timed, source, role))
    return ScrapeResult(
        dedupe_performances(individual), dedupe_relay_performances(relays),
        dedupe_performances(splits),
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
        uploads[url] = {}
        for division in (("mens", "womens") if gender in {"both", "all"} else (gender,)):
            data = team["divisions"].get(division)
            if not data or not data["records"]:
                raise ValueError(f"{name}: no {division.title()} records in this PDF. Check the division.")
            uploads[url][division] = division_records(name, data, role)
        return url

    if home:
        school = register(home, "school")
    for team in payload.get("opponentPdfs", []):
        opponents.append(register(team, "opponent"))

    def read_team(url, role, fallback, division):
        if url in uploads:
            return uploads[url][division]
        return fetch_team(url, role, fallback, division)

    return school, opponents, read_team
