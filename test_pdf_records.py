"""Regression tests for PDF sources, without network access or student fixtures."""

import io
import unittest
from importlib.util import find_spec
from unittest.mock import Mock

from lineup import service
from lineup.domain import ScrapeResult
from lineup.pdf_records import (
    _read_division, division_records, parse_records_pdf, prepare_pdf_sources,
)


def sample_team():
    """One runner in a dash, a split and a recorded relay."""
    division = {"records": [], "athletes": {}}
    _read_division([
        ("400 Meters", None, None),
        (None, ("1", "Alex Sa\u2026"), ("r1", "51.00")),
        ("400 Meters - Relay Split", None, None),
        (None, ("1", "Alex Sample"), ("r2", "49.5h")),
        ("4x400 Relay", None, None),
        (None, ("1", "Alex S\u2026"), ("r3", "3:32.14")),
        (None, ("2", "Robin Test"), None),
        ("https://www.athletic.net/team/123/track-and-field-outdoor/2026/event-records", None, None),
        (None, ("3", "Pat Test"), None),
        (None, ("4", "Sam Test"), None),
        ("1 Mile", None, None),
        (None, ("5", "Not An Event"), ("r4", "4:35.00")),
    ], division)
    return {"teamId": "123", "name": "Sample HS", "season": "outdoor", "year": "2026",
            "divisions": {"mens": division}}


class PdfTests(unittest.TestCase):
    def test_mark_split_and_relay_linked_by_id(self):
        data = sample_team()["divisions"]["mens"]
        self.assertEqual(data["athletes"]["1"], "Alex Sample")
        data["athletes"]["1"] = "Alex Reviewed"
        records = division_records("Sample HS", data, "school")
        self.assertEqual([p.value for p in records.performances], [51])
        self.assertEqual(records.relay_splits[0].value, 49.5)
        self.assertEqual(records.relay_history[0].athletes,
                         ("Alex Reviewed", "Robin Test", "Pat Test", "Sam Test"))
        self.assertAlmostEqual(records.relay_history[0].value, 212.14)
        filtered = service.filter_injured_athletes(records, ["Alex Reviewed"])
        self.assertEqual(filtered, ScrapeResult([], []))

    def test_separate_identical_printed_names(self):
        division = {"records": [], "athletes": {}}
        _read_division([
            ("55 Meters", None, None),
            (None, ("1", "Alex Sa\u2026"), ("a", "6.50")),
            (None, ("2", "Alex Sa\u2026"), ("b", "6.60")),
        ], division)
        self.assertEqual(len(division_records("HS", division, "school").performances), 2)
        division["athletes"]["2"] = division["athletes"]["1"]
        with self.assertRaisesRegex(ValueError, "unique"):
            division_records("HS", division, "school")

    def test_url_school_and_pdf_opponent_only_fetch_school(self):
        fetch = Mock(return_value=ScrapeResult([], []))
        url = "https://www.athletic.net/team/456/track-and-field-outdoor/2026/event-records"
        school, opponents, read = prepare_pdf_sources(
            {"schoolUrl": url, "opponentPdfs": [sample_team()]}, "outdoor", "mens", fetch
        )
        self.assertEqual(school, url)
        data = read(opponents[0], "opponent", "Opponent 1", "mens")
        self.assertEqual(data.performances[0].team_role, "opponent")
        self.assertEqual(data.relay_history[0].source, "Sample HS")
        read(school, "school", "Home", "mens")
        fetch.assert_called_once_with(url, "school", "Home", "mens")

    def test_indoor_pdf_uses_existing_conversion_and_limits(self):
        team = sample_team()
        team["season"] = "indoor"
        data = team["divisions"]["mens"]
        data["records"] = [{"event": "55m", "mark": "6.51", "athletes": ["1"], "split": False}]
        fetch = Mock()
        school, opponents, read = prepare_pdf_sources({"schoolPdf": team}, "indoor", "mens", fetch)
        lineup = service.run_optimizer(school, opponents, season_type="indoor",
                                       indoor_sprint_distance="60", team_event_limit=2,
                                       scrape_team_data_fn=read)
        self.assertEqual(lineup.lineup["60m"][0]["athlete"], "Alex Sample")
        self.assertEqual(lineup.scraped["team_event_limit"], 2)
        fetch.assert_not_called()

    def test_missing_division_wrong_season_and_duplicates(self):
        payload = {"schoolPdf": sample_team()}
        for season, gender, message in [("outdoor", "both", "Womens"), ("indoor", "mens", "Outdoor")]:
            with self.assertRaisesRegex(ValueError, message):
                prepare_pdf_sources(payload, season, gender, Mock())
        payload["opponentUrls"] = ["https://www.athletic.net/team/123/track-and-field-outdoor/2026"]
        with self.assertRaisesRegex(ValueError, "already entered"):
            prepare_pdf_sources(payload, "outdoor", "mens", Mock())

    def test_invalid_pdf_placeholder_and_incomplete_relay(self):
        for content in (b"not a pdf", b"%PDF-1.7\ninvalid"):
            with self.assertRaises(ValueError):
                parse_records_pdf(content)
        data = sample_team()["divisions"]["mens"]
        data["records"][2]["athletes"].pop()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            division_records("HS", data, "school")
        data["records"][0]["mark"] = "22.22x"
        with self.assertRaisesRegex(ValueError, "invalid"):
            division_records("HS", data, "school")

    @unittest.skipUnless(find_spec("reportlab"), "Optional PDF fixture generator not installed")
    def test_two_column_pdf_with_athlete_and_result_links(self):
        from reportlab.pdfgen.canvas import Canvas

        stream = io.BytesIO()
        page = Canvas(stream, pagesize=(612, 792))

        def linked(x, y, text, path):
            page.drawString(x, y, text)
            page.linkURL("https://www.athletic.net/" + path, (x, y - 3, x + 110, y + 13))

        linked(30, 750, "Sample HS", "team/123/track-and-field-outdoor")
        page.drawString(30, 700, "2026 Outdoor Event Records")
        page.drawString(30, 670, "Mens")
        page.drawString(330, 670, "Womens")
        page.drawString(30, 630, "100 Meters")
        page.drawString(330, 630, "Long Jump")
        linked(40, 610, "Alex Test", "athlete/4/track-and-field")
        linked(160, 610, "11.09 (1.3)", "result/a")
        linked(340, 610, "Kim Test", "athlete/5/track-and-field")
        linked(460, 610, "16' 2.5\"", "result/b")
        page.save()
        team = parse_records_pdf(stream.getvalue())
        self.assertEqual(team["name"], "Sample HS")
        self.assertEqual(team["divisions"]["mens"]["records"][0]["mark"], "11.09")
        women = division_records("Sample HS", team["divisions"]["womens"], "school")
        self.assertEqual(women.performances[0].value, 194.5)
