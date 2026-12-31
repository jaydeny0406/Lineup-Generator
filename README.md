# Track Lineup Optimizer

A local Python web app that scrapes Athletic.net event-record pages, estimates scoring against optional opponent teams, and builds a high school track and field lineup.

The Division selector supports `Mens`, `Womens`, and `Both`. Both mode generates two independent lineups and displays them in separate Mens and Womens result tabs.

The Season selector supports outdoor and indoor lineups. Indoor mode lets the coach choose a 55m/55m hurdles or 60m/60m hurdles meet program; when an athlete only has a mark at the other distance, the optimizer applies the configured conversion factor as a fallback and labels it `Predicted` instead of `Historical`. Indoor lineups omit discus, and school and opponent Athletic.net links must match the selected season.

List unavailable athletes in the `Injured athletes` box, one exact athlete name per line. Matching is case-insensitive, and injured athletes are removed from individual events, relay splits, and historic relay teams.

The team-wide event-limit selector can cap every athlete on the coach's school at two or three events for development-focused meets, while the standard setting remains four. Opponent projections continue to use their strongest valid lineups, and any stricter athlete-specific limit still takes precedence.

After a coach manually moves, removes, or adds an athlete, the interface immediately rescores the lineup and shows the previous team score, new team score, and signed net point change. This feedback is retained when a lineup project is saved and reopened.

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
- `lineup/optimizer.py`: individual/relay selection and lineup improvements.
- `lineup/scoring.py`: fatigue, projected places, and team scoring.
- `lineup/edits.py`: manual-edit context and rescoring.
- `lineup/service.py`: request validation and division-level orchestration.
- `ui/index.html`, `ui/styles.css`, `ui/app.js`: page structure, styles, and interactions. The server assembles these into the existing page response.

Place new code in the module that owns its behavior; `app.py` should remain a small entry point. Run `python -m unittest` after changes.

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

- The app uses only Python's standard library for the server.
- The scraper normalizes standard and Reader-prefixed Athletic.net event-records URLs, then uses Athletic.net's first-party event-records JSON endpoint.
- When Athletic.net returns a signed-out preview, only visible results are used. A warning identifies affected schools because missing records can change the lineup and projected scores.
- If the API is unavailable, the app can still fall back to HTML/text parsing and Reader URL variants.
- If `beautifulsoup4` is installed, fallback HTML parsing uses it for cleaner table extraction. If not, it uses the standard library.
- The optimizer enforces the selected two-, three-, or four-event cap for the user's school and avoids consecutive running races.
- Before assigning individual races, the optimizer reserves the earliest sprint relay's fully stacked team, preferring the fastest historical team unless a synthetic team is faster.
- Each opponent gets a standalone lineup with no other teams, using the selected meet program, unavailable list, and standard four-event cap. Your school is then optimized against their selected individual entries and fatigue-adjusted marks.
- Opponents' standalone relay assignments count toward workload. For head-to-head relay scoring, each opponent contributes only its fastest available historical time per event, with no adjustment or synthetic fallback.
- Finalization checks every event in the selected outdoor or indoor meet program. Relays below five projected points use depth runners instead of being omitted.
- Individual scoring is `10 8 6 5 4 3 2 1`; relay scoring is `10 8 6 4 2`.
