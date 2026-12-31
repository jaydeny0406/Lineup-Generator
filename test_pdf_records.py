"""Regression tests for PDF sources, without network access or real students.

test_data/sample_event_records.pdf is a made-up team whose page copies the layout of an
Athletic.net Event Records page saved from Chrome.
"""

import copy
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app
from lineup import pdf_records, service
from lineup.domain import Performance, ScrapeResult
from lineup.pdf_records import (
    PdfLink, PdfPage, PdfText, division_records, fill_public_names, parse_records_pdf,
    prepare_pdf_sources,
)

SAMPLE_PDF = (Path(__file__).resolve().parent / "test_data" / "sample_event_records.pdf").read_bytes()
SAMPLE_TEAM = parse_records_pdf(SAMPLE_PDF)
RIVAL_URL = "https://www.athletic.net/team/456/track-and-field-outdoor/2026/event-records"


def sample_team():
    return copy.deepcopy(SAMPLE_TEAM)


def named_records(division):
    """List results with athlete names instead of IDs."""
    return [
        (row["event"], row["mark"], [division["athletes"][key] for key in row["athletes"]], row["split"])
        for row in division["records"]
    ]


def optimize(payload, gender="mens", season="outdoor", fetch=None, **options):
    school, opponents, read = prepare_pdf_sources(payload, season, gender, fetch or Mock())
    return service.run_optimizer(
        school, opponents, gender, season_type=season, scrape_team_data_fn=read, **options
    )


class PdfReadingTests(unittest.TestCase):
    def test_team_season_and_both_divisions(self):
        team = sample_team()
        self.assertEqual(
            (team["name"], team["teamId"], team["season"], team["year"]),
            ("Sample Valley (East)", "900001", "outdoor", "2026"),
        )
        self.assertEqual(sorted(team["divisions"]), ["mens", "womens"])
        self.assertEqual(
            [len(team["divisions"][key]["records"]) for key in ("mens", "womens")], [41, 4]
        )
        self.assertIn(
            ("high jump", "5' 1.75\"", ["Hope Lane"], False),
            named_records(team["divisions"]["womens"]),
        )

    def test_marks_are_converted_like_a_link_does(self):
        data = division_records("Sample HS", sample_team()["divisions"]["mens"], "school")
        marks = {(perf.athlete, perf.event): perf for perf in data.performances}
        self.assertAlmostEqual(marks["Evan Hill", "1600m"].value, 260.15)
        self.assertAlmostEqual(marks["Carl Woods", "shot put"].value, 442.25)
        self.assertFalse(marks["Carl Woods", "shot put"].is_time)
        self.assertEqual({perf.source for perf in data.performances}, {"Sample HS"})
        self.assertEqual(
            [(split.athlete, split.event, split.value) for split in data.relay_splits],
            [("Andrew Samplin…", "400m", 49.4)],
        )

    def test_unused_event_is_not_credited_to_the_event_above_it(self):
        records = named_records(sample_team()["divisions"]["mens"])
        self.assertEqual(
            [mark for event, mark, names, _split in records if (event, names) == ("1600m", ["Evan Hill"])],
            ["4:20.15"],
        )

    def test_relay_that_crosses_a_page_keeps_its_team(self):
        records = named_records(sample_team()["divisions"]["mens"])
        relays = [row for row in records if row[0] == "4x100 relay"]
        self.assertEqual(
            relays[0],
            ("4x100 relay", "42.63", ["Ben Stone", "Carl Woods", "Dan Reed", "Andrew Samplin…"], False),
        )

    def test_hidden_and_incomplete_results_are_left_out_and_counted(self):
        team = sample_team()
        self.assertNotIn("22.22", json.dumps(team["divisions"]))
        self.assertEqual(sum(d["hidden"] for d in team["divisions"].values()), 3)
        self.assertEqual(sum(d["unread"] for d in team["divisions"].values()), 1)

    def test_athletes_with_the_same_printed_name_stay_separate(self):
        records = named_records(sample_team()["divisions"]["mens"])
        self.assertEqual(
            {names[0]: mark for _event, mark, names, _split in records if names[0].startswith("Samuel")},
            {"Samuel Longfell… (grade 11)": "12.10", "Samuel Longfell… (grade 10)": "12.20"},
        )

    def test_unusable_files_explain_what_to_do(self):
        for content in (b"", b"not a pdf", b"%PDF-1.7\ninvalid"):
            with self.assertRaisesRegex(ValueError, "Save as PDF"):
                parse_records_pdf(content)

    def test_missing_pages_are_rejected(self):
        page = lambda printed: PdfPage(
            [PdfText(20, 700, 12, "Mens"),
             PdfText(20, 10, 8, "https://www.athletic.net/team/1/track-and-field-outdoor/2026/event-records"),
             PdfText(560, 10, 8, printed)], [],
        )
        pdf_records._require_all_pages([page("1/2"), page("2/2")])
        for pages in (["1/3", "2/3"], ["2/2", "1/2"]):
            with self.assertRaisesRegex(ValueError, "missing pages or out of order"):
                pdf_records._require_all_pages([page(printed) for printed in pages])

    def test_hidden_marks_that_look_real_are_recognized(self):
        def row(mark, code):
            url = f"https://www.athletic.net/result{code}"
            return pdf_records._Row([PdfText(100, 5, 10, mark)], [PdfLink(99, 0, 130, 10, url)])

        for mark, code, hidden in [
            ("22.22x", "/abc123", True), ("2:22.22x", "/abc123", True), ("2' 2\"", "/", True),
            ("2:22.22", "/null", True), ("22.22a", "/abc123", False), ("2' 2\"", "/abc123", False),
        ]:
            with self.subTest(mark=mark, code=code):
                printed = row(mark, code)
                self.assertEqual(pdf_records._is_hidden(printed, printed.links, mark), hidden)

    def test_public_results_complete_shortened_names(self):
        response = {
            "eventRecords": [
                {"IDAthlete": 101, "FirstName": "Andrew", "LastName": "Samplingtonworth",
                 "PersonalEvent": True, "IDResult": 1},
                {"IDAthlete": 203, "FirstName": "Isabella", "LastName": "Montgomeryshire",
                 "PersonalEvent": True, "IDResult": 0, "blurred": True},
            ],
            "relayMembers": [],
        }
        team = fill_public_names(sample_team(), lambda _url: json.dumps(response))
        self.assertEqual(team["divisions"]["mens"]["athletes"]["101"], "Andrew Samplingtonworth")
        self.assertEqual(team["divisions"]["womens"]["athletes"]["203"], "Isabella Montgo…")

    def test_names_stay_shortened_when_athletic_net_is_unavailable(self):
        self.assertEqual(
            fill_public_names(sample_team(), Mock(side_effect=RuntimeError("offline"))), SAMPLE_TEAM
        )


class PdfSourceTests(unittest.TestCase):
    def test_reviewed_names_reach_marks_splits_and_relays(self):
        data = sample_team()["divisions"]["mens"]
        data["athletes"]["101"] = "Andrew Reviewed"
        records = division_records("Sample HS", data, "school")
        self.assertIn("Andrew Reviewed", {perf.athlete for perf in records.performances})
        self.assertEqual(records.relay_splits[0].athlete, "Andrew Reviewed")
        self.assertIn("Andrew Reviewed", records.relay_history[0].athletes)
        filtered = service.filter_injured_athletes(records, ["Andrew Reviewed"])
        self.assertNotIn("Andrew Reviewed", service.scrape_result_athletes(filtered))

    def test_reviewed_records_are_checked_again(self):
        for change, message in [
            (lambda data: data["athletes"].update({"101": "Ben Stone"}), "unique"),
            (lambda data: data["records"][0].update(mark="22.22x"), "invalid"),
            (lambda data: next(r for r in data["records"] if len(r["athletes"]) == 4)["athletes"].pop(),
             "incomplete"),
        ]:
            data = sample_team()["divisions"]["mens"]
            change(data)
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                division_records("HS", data, "school")

    def test_url_school_and_pdf_opponent_only_fetch_school(self):
        fetch = Mock(return_value=ScrapeResult([], []))
        school, opponents, read = prepare_pdf_sources(
            {"schoolUrl": RIVAL_URL, "opponentPdfs": [sample_team()]}, "outdoor", "mens", fetch
        )
        self.assertEqual(school, RIVAL_URL)
        data = read(opponents[0], "opponent", "Opponent 1", "mens")
        self.assertEqual(data.performances[0].team_role, "opponent")
        self.assertEqual(data.relay_history[0].source, "Sample Valley (East)")
        read(school, "school", "Home", "mens")
        fetch.assert_called_once_with(RIVAL_URL, "school", "Home", "mens")

    def test_pdf_school_can_face_a_linked_opponent(self):
        rival = ScrapeResult(
            [Performance("Fast Rival", "100m", "10.50", 10.5, True, "Rival", "opponent")], []
        )
        result = optimize(
            {"schoolPdf": sample_team(), "opponentUrls": [RIVAL_URL]}, fetch=Mock(return_value=rival)
        )
        self.assertEqual(result.scraped["school_name"], "Sample Valley (East)")
        self.assertEqual(result.scraped["opponent_teams"], ["Rival"])
        self.assertEqual(result.event_standings["100m"][0]["athlete"], "Fast Rival")

    def test_indoor_pdf_uses_existing_conversion_and_limits(self):
        team = sample_team()
        team["season"] = "indoor"
        team["divisions"]["mens"] = {
            "athletes": {"1": "Alex Sample"},
            "records": [{"event": "55m", "mark": "6.51", "athletes": ["1"], "split": False}],
        }
        fetch = Mock()
        lineup = optimize(
            {"schoolPdf": team}, season="indoor", fetch=fetch,
            indoor_sprint_distance="60", team_event_limit=2,
        )
        self.assertEqual(lineup.lineup["60m"][0]["athlete"], "Alex Sample")
        self.assertEqual(lineup.scraped["team_event_limit"], 2)
        fetch.assert_not_called()

    def test_missing_division_wrong_season_and_duplicates(self):
        team = sample_team()
        del team["divisions"]["womens"]
        payload = {"schoolPdf": team}
        for season, gender, message in [("outdoor", "both", "Womens"), ("indoor", "mens", "Outdoor")]:
            with self.assertRaisesRegex(ValueError, message):
                prepare_pdf_sources(payload, season, gender, Mock())
        payload["opponentUrls"] = ["https://www.athletic.net/team/900001/track-and-field-outdoor/2026"]
        with self.assertRaisesRegex(ValueError, "already entered"):
            prepare_pdf_sources(payload, "outdoor", "mens", Mock())

    def test_opponent_with_one_division_still_competes_in_it(self):
        rival = sample_team()
        rival.update(teamId="456", name="Rival HS")
        del rival["divisions"]["womens"]
        payload = {"schoolPdf": sample_team(), "opponentPdfs": [rival]}
        school, opponents, read = prepare_pdf_sources(payload, "outdoor", "both", Mock())
        mens, womens = (
            service.run_optimizer(school, opponents, gender, scrape_team_data_fn=read)
            for gender in ("mens", "womens")
        )
        self.assertEqual(mens.scraped["opponent_teams"], ["Rival HS"])
        self.assertEqual(womens.scraped["opponent_teams"], [])
        self.assertGreater(womens.total_points, 0)
        self.assertIn("Rival HS: no Womens records in this PDF.", womens.errors)

    def test_hidden_results_mark_the_team_as_incomplete(self):
        payload = {"schoolPdf": sample_team()}
        hidden = {key: data["hidden"] for key, data in payload["schoolPdf"]["divisions"].items()}
        self.assertEqual(hidden, {"mens": 0, "womens": 3})
        self.assertNotIn("preview_teams", optimize(payload, "mens").edit_context)
        self.assertEqual(
            optimize(payload, "womens").edit_context["preview_teams"], ["Sample Valley (East)"]
        )

    def test_full_names_reach_shortened_athletes(self):
        payload = {"schoolPdf": sample_team()}
        injured = optimize(payload, injured_athletes=["andrew samplingtonworth"])
        limited = optimize(
            payload, athlete_event_limits=[{"athlete": "Andrew Samplingtonworth", "maxEvents": 1}]
        )
        self.assertNotIn("Andrew", json.dumps([injured.lineup, injured.relays]))
        entered = [
            event for event, entries in limited.lineup.items()
            if any(entry["athlete"].startswith("Andrew") for entry in entries)
        ] + [
            event for event, relay in limited.relays.items()
            if any(name.startswith("Andrew") for name in relay["athletes"])
        ]
        self.assertEqual(len(entered), 1)

    def test_entered_name_prefers_an_exact_athlete(self):
        athletes = ["Andrew Samplin…", "Andrew Samplings", "Christopher …"]
        self.assertEqual(
            service.matching_athlete_keys("andrew samplings", athletes), {"andrew samplings"}
        )
        self.assertEqual(service.matching_athlete_keys("christopher adams", athletes), set())


class PdfServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.AppHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def post(self, path, body, content_type="application/json"):
        url = f"http://127.0.0.1:{self.server.server_port}{path}"
        request = Request(url, data=body, headers={"Content-Type": content_type})
        with patch.object(app.AppHandler, "log_message"):
            try:
                with urlopen(request, timeout=30) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                with error:
                    return error.code, json.load(error)

    def test_uploaded_records_generate_both_divisions(self):
        with patch("app.fill_public_names", side_effect=lambda team: team):
            status, team = self.post("/api/records-pdf", SAMPLE_PDF, "application/pdf")
        self.assertEqual((status, team), (200, SAMPLE_TEAM))
        body = json.dumps({"schoolPdf": team, "gender": "both"}).encode()
        status, result = self.post("/api/optimize", body)
        self.assertEqual(status, 200)
        for division in ("mens", "womens"):
            self.assertGreater(result["division_results"][division]["total_points"], 0)

    def test_bad_uploads_are_refused(self):
        for body, content_type, expected in [
            (b"hello", "application/pdf", 400), (SAMPLE_PDF, "text/plain", 415),
        ]:
            status, data = self.post("/api/records-pdf", body, content_type)
            self.assertEqual(status, expected)
            self.assertTrue(data["errors"][0])

    def test_page_offers_link_or_upload_for_both_sides(self):
        for element in ("school-url", "school-pdf", "opponents", "opponent-pdfs"):
            self.assertIn(f'id="{element}"', app.HTML_PAGE)
        self.assertNotIn("__INLINE_", app.HTML_PAGE)


if __name__ == "__main__":
    unittest.main()
