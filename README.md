# Track Lineup Optimizer

A local Python web app that scrapes Athletic.net event-record pages, estimates scoring against optional opponent teams, and builds a high school track and field lineup.

Each team can be entered as an Athletic.net link or as an uploaded PDF of its Event Records page, and the two can be mixed in one lineup. To make the PDF, sign in to Athletic.net in Chrome or Edge, open the team's Event Records page, press Ctrl+P, and choose Save as PDF. One PDF holds both divisions. Uploads are kept in saved lineup projects, not on the server.

The Division selector supports `Mens`, `Womens`, and `Both`. Both mode generates two independent lineups and displays them in separate Mens and Womens result tabs.

The Season selector supports outdoor and indoor lineups. Indoor mode lets the coach choose a 55m/55m hurdles or 60m/60m hurdles meet program; when an athlete only has a mark at the other distance, the optimizer applies the configured conversion factor as a fallback and labels it `Predicted` instead of `Historical`. Indoor lineups omit discus, and school and opponent Athletic.net links must match the selected season.

List unavailable athletes in the `Injured athletes` box, one exact athlete name per line. Matching is case-insensitive, and injured athletes are removed from individual events, relay splits, and historic relay teams.

The team-wide event-limit selector can cap every athlete on the coach's school at two or three events for development-focused meets, while the standard setting remains four. Opponent projections continue to use their strongest valid lineups, and any stricter athlete-specific limit still takes precedence.

The team tabs above the event cards switch between the school's lineup and the lineup projected for each opponent. Opponents can be edited with the same tools as the school, for coaches who know something the records do not show. Click an athlete to add, move, or remove an event. A removed athlete can be replaced or the spot left open, and `Fill open spot` adds someone to an individual event with fewer than three entries. Edits are kept in saved projects, and generating a lineup again starts over from the records.

After a coach manually moves, removes, or adds an athlete on any team, the interface immediately rescores the meet and shows the previous team score, new team score, and signed net point change. This feedback is retained when a lineup project is saved and reopened.

Field marks are all shown in one unit. `Feet/inches` and `Meters` switch the whole page, whichever unit each mark was recorded in, and the browser remembers the choice.

## Run

```powershell
cd C:\Users\jayde\Documents\Codex\2026-06-07\create-a-web-app-that-generates\outputs\track-lineup-app
.\restart.ps1
```

Then open:

```text
http://127.0.0.1:8000
```

`restart.ps1` stops stale Python app servers on port `8000` before starting the current build. You can select another port:

```powershell
.\restart.ps1 -Port 8001
```

Check the running build at `http://127.0.0.1:8000/api/health`.

## Code Layout

- `app.py`: HTTP routes, server startup, and compatibility exports for existing imports.
- `lineup/domain.py`: event definitions, meet profiles, data models, and shared rules.
- `lineup/records.py`: Athletic.net fetching and record parsing.
- `lineup/pdf_records.py`: reading uploaded event-records PDFs and serving them to the optimizer in place of links.
- `lineup/optimizer.py`: individual/relay selection and lineup improvements.
- `lineup/scoring.py`: fatigue, projected places, and team scoring.
- `lineup/edits.py`: manual-edit context and rescoring.
- `lineup/service.py`: request validation and division-level orchestration.
- `ui/index.html`, `ui/styles.css`, `ui/app.js`, `ui/pdf.js`: page structure, styles, and interactions. The server assembles these into the existing page response.

Place new code in the module that owns its behavior; `app.py` should remain a small entry point. Run `python -m unittest` after changes. `test_data/sample_event_records.pdf` is a made-up team for testing; do not commit real team PDFs.

## Test

```powershell
cd C:\Users\jayde\Documents\Codex\2026-06-07\create-a-web-app-that-generates\outputs\track-lineup-app
python -m unittest
```

## Deploy Beta

The app is ready to run as a Python web service on hosts such as Render, Railway, or Fly.io.

For Render:

1. Push this folder to a GitHub repository.
2. Create a new Render Web Service from that repository.
3. Use `outputs/track-lineup-app` as the root directory if the full Codex workspace is pushed.
4. Use the included `render.yaml`, or configure manually:
   - Build command: `pip install -r requirements.txt`
   - Start command: `python app.py`
5. Render will set `PORT`; the app automatically binds to `0.0.0.0` in production.

The generated Render URL can stay unadvertised and shared only with beta testers.

## Notes

- The app uses only Python's standard library for the server. `pypdf` (in `requirements.txt`) reads uploaded PDFs; `restart.ps1` installs it when it is missing.
- PDF results are matched to athletes by the athlete ID in each name's link, because Athletic.net shortens long names on the page. A shortened name is completed when Athletic.net shows it publicly; coaches can type in the rest under `Review shortened names`. Injured-athlete and event-limit entries can use the full name when only one athlete fits it.
- Results that Athletic.net hides or that cannot be read are left out of an uploaded PDF, and the page says how many.
- Links are read as a signed-out visitor, whatever Athletic.net account the coach has.
- The scraper normalizes standard and Reader-prefixed Athletic.net event-records URLs, then uses Athletic.net's first-party event-records JSON endpoint.
- When Athletic.net returns a signed-out preview, only visible results are used. A warning identifies affected schools because missing records can change the lineup and projected scores.
- If the API is unavailable, the app can still fall back to HTML/text parsing and Reader URL variants.
- If `beautifulsoup4` is installed, fallback HTML parsing uses it for cleaner table extraction. If not, it uses the standard library.
- The optimizer enforces the selected two-, three-, or four-event cap for the user's school and avoids consecutive running races.
- Before assigning individual races, the optimizer reserves the earliest sprint relay's fully stacked team, preferring the fastest historical team unless a synthetic team is faster.
- Each opponent gets a standalone lineup with no other teams, using the selected meet program, unavailable list, and standard four-event cap. Your school is then optimized against their selected individual entries and fatigue-adjusted marks.
- Opponents' standalone relay assignments count toward workload. For head-to-head relay scoring, each opponent contributes only its fastest available historical time per event, with no adjustment or synthetic fallback. Its lineup lists the four who ran that time, so an athlete can appear in more than four events; the page names them.
- Once a coach edits an opponent's relay, the four listed on it count toward workload, and its time changes by the difference between the two athletes' legs. A runner known only from a recorded relay is given that team's average leg.
- For opponents, the edit tools stop at four events per athlete. The school's planning rules, such as no back-to-back races, appear there as warnings and do not block a change.
- Field marks in meters are converted the way Athletic.net prints them in feet and inches, so 1.68m ties with 5' 6". A link lists some marks in meters that were measured in feet, and those keep their exact measurement.
- Teams with the same name, such as one school in two seasons, are numbered to keep their scores apart.
- Finalization checks every event in the selected outdoor or indoor meet program. Relays below five projected points use depth runners instead of being omitted.
- Individual scoring is `10 8 6 5 4 3 2 1`; relay scoring is `10 8 6 4 2`.
