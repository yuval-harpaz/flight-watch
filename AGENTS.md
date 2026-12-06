# AGENTS.md — guidance for AI coding agents

Read this before changing code. It records *why* the project works the way it does;
several choices were learned the hard way and should not be undone without asking.

## Purpose

Early warning for irregular activity on flights to/from an airport (default TLV / LLBG):
lost contact, extreme vertical rate, sharp course change, emergency squawks, GPS-spoofing
position jumps, diversions. Speed of warning matters more than completeness of data.

## Owner's preferences

- Runs from a terminal in a Python **venv**, not Docker. Later as a systemd service on a VPS.
- **Store almost nothing.** No flight tracks, no web pages. Each alert is one JSON line in
  `alerts.jsonl` with **links to existing sites** (FR24, ADS-B Exchange, airplanes.live), and
  one announcement in `posts.jsonl`.
- Report findings and proposals **before** large changes; deliver changes as pull requests.
  The unattended nightly review (3 Nov 2026: it implemented its recommendations, pushed) was **stopped on 25 Nov 2026**: false
  alarms are acceptable. What stays: the 03:00 UTC restart (new day's files) and `tools/health_check.py` every 15 min (systemd
  timer, `tools/nightly.sh health`), which tells the owner's private chat (`TELEGRAM_CHAT_ID`) only when something is badly
  wrong - the monitor stopped or its log silent, no local poll answered, empty answers, the board unread, adsb.lol gone from the
  local poll for 6 h, a feed refusing us, route data off, the squawk search or AeroSignals / Squawk Alert / the relay / Telegram /
  the private feeder failing for hours, the local poll on the private feeder alone 20 min, aviationstack's day failing, repeated restarts, a full disk. Told when it starts, every 12 h while it lasts, once when
  over (`health_state.json`, git-ignored). It reads only the log and the process list. Add a check there when a new source or
  failure mode appears.
- Never commit secrets (ntfy topic, Telegram token) or `alerts.jsonl` / `posts.jsonl`; they come from CLI
  args or environment variables.

## Architecture (single file: `flight_watch.py`)

Three data layers per cycle, in priority order:

1. **local**: all aircraft within `--radius` nm of the airport (`/v2/point`). Every
   `--interval` (10 s). This is the early warning and must stay first and fast.
2. **follow**: flights confirmed as TLV arrivals/departures, tracked anywhere by ICAO hex
   (`/v2/hex/a,b,c`). Slower cadence is acceptable (remote lost-contact limit is 600 s).
3. **discover**: the Ben Gurion flight board (data.gov.il, resource
   `e83f763b-b7d7-479e-b172-ae981ddc6de5`) → expected callsigns → global search
   (`/v2/callsign/A,B,C`), so inbound flights are found far from TLV. Slowest cadence.

Each alert goes through `Monitor.alert()` (cooldowns, hot flights) to `Notifier`: a console row
(the only output besides the first aircraft count and errors, unless `-v`), a log line,
`alerts.jsonl`, the `Announcer` (social-media-style post, threaded per flight, printed as a feed
and appended to `posts.jsonl`), and ntfy / Telegram when configured. `tests/replay.py` and
`tools/` (incident capture, turn-zone learning, `plot_alert.py`
3D replay of an alert, `squawk_cases.py`, `dashboard.py` - the owner's local control page, 24 Oct 2026: start / stop
`monitor.sh` - Telegram told only when it stays stopped > 10 s, so a restart for a code change sends nothing (25 Oct 2026), and "running again" only after a "stopped": the pending stop is kept in `tmp_dashboard_down.json`, as Ctrl+C on the page within the 10 s lost it and the next page's start said "running again" alone (28 Oct 2026) -, a run's alerts by kind, a map of one; stdlib only, 127.0.0.1, other sites' requests refused; `nightly.sh` + `daily_digest.py` + `nightly_prompt.md` -
the 03:00 UTC restart and unattended review, which ends by implementing its recommendations on a `nightly/<date>` branch; `nightly_publish.py` (not the review, which cannot push) then
pushes them to main and restarts the monitor on them (the owner, 3 Nov 2026). Held back, with a message to the owner's private chat (`TELEGRAM_CHAT_ID`, never the channel), when the review writes `HOLD:` in `reviews/<date>.owner` (it
suspects a new category of issue), or by the script's own checks: tests fail, the tests from before that night's commits fail on the new code, the squawk replay's kinds differ before / after, a commit touches
a path it may not (this cycle's scripts, the worker, workflows, `monitor.sh`), the owner's unpushed commits on main. `NOTE:` lines (a fix reverted because it would lose an alert) are told too, the rest still goes out; each start logs its code -
commit, `+changes` when `flight_watch.py` differs from it, the file's sha256 - so the review judges an alert by the code that raised it; 4 Nov 2026: the review runs `tools/nightly_replay.py` and `tools/read_trace.py` under its Python permission, as Claude Code refuses `cp` with flags even when allowed and no general `curl` is given it) are support code,
not part of the monitor.
`tools/squawk_cases.py` (17 Oct 2026): the owner wanted real emergencies to measure the checks against,
without keeping our own list. The AeroSignals bot on Bluesky (spotterintel.bsky.social, since 11 Apr 2026,
~2 squawks a day; public API, no login) posts each 7700 / 7600 / 7500 a few minutes after it starts, and the
outcome as a reply. Each post -> callsign (airline ICAO + number, or a route-data callsign with the post's
route) -> hex from ADS-B Exchange's heatmap -> its trace, which must squawk the code -> the leg replayed
from the origin, the destination and the squawk point (`tools/track_alerts.py`; away from TLV there is no
board, so the replay follows the aircraft from the start, fixture meta `follow`, as the monitor follows TLV's
board flights anywhere - `--radius` is capped at 250 nm). Results in `squawks/` (git-ignored), including
`squawk_cases.xlsx`. Never asks adsb.lol (the monitor's feed); ADS-B Exchange one request at a time.

`docs/` is published with GitHub Pages (e.g. `docs/fz1073_map.html`, made by `tools/plot_alert.py
--map`); `examples/` holds the FZ1073 alerts and 3D plot. Plot pages are stand-alone (data embedded,
libraries from CDNs), metric, Israel time with a UTC / viewer-zone switch, alerts drawn by group (`GROUPS`: colour, marker),
a "show" menu per alert kind (marker, text; contact labels start hidden when there are many) and for the
steep changes / altitude data glitches (shown unless switched off), an "alerts at" switch between the alert
time and the first detection (the monitor's VERTICAL_RATE check run on every trace report: when it could
first have alerted; the lag is in the tooltip; dives that pass it with no alert are drawn as "not alerted", or
"no monitor" (another marker) outside the alert file's span - 4XDAN 10 Oct 2026: 4 dives while the monitor
ran, 2 alerted, polls refused with HTTP 429 half the time). The map is flat at the height of the airfield nearest the alert (within 40 nm, else sea level) and
darkened so the yellow track shows; "show terrain" / `terrain=1` draws the ground's heights (AWS terrarium tiles,
slower: off at first, 16 Oct 2026). Heights are exaggerated above that airfield, not sea level (ET302: Addis
Ababa at 2,326 m), and a track lower than its own airfield (pressure altitude) is raised to it (`on_terrain`).
Map pages take link options (`view=lat,lon,zoom,pitch,bearing,height` (m above sea level),
`x=` altitude ×, `terrain=1`, `go=alerts|first|top`, `zone=UTC|local`, `embed=1`: the map and credits only, for iframes) and a "link to
this view" button that copies them; `docs/incidents.html` (Hebrew, 14 Oct 2026, by date) embeds the incident maps that way, with each flight's data source
and a share image (`incidents_preview.png`, 1200x630, og / twitter tags; absolute Pages URLs). Map labels are HTML laid out on screen after
every frame (beside their marker, moved apart with a line back where they would overlap), and must keep the credits:
"Powered by Esri" + the tile service's sources, the flight-data source, the route sources.

ADS-B carries no origin/destination. Arrival/departure comes from the flight board first,
then the callsign's route in the VRS standing data, then a heuristic near the airport
(`ARR?` / `DEP?`).

**Rotations** (`Monitor.watch_rotation`, `rotation_query`, `rotation_match`; 25 Nov 2026, the owner's choice): about 1 board
flight in 5 is never heard on a callsign its number gives (24 Nov 2026: 28 of 131 arrivals - Wizz, Transavia, Eurowings,
Etihad, Swiss ...), so discovery cannot search it. EY599 AUH -> TLV flew as ETD3QF (A6-AEB, which had flown EY608 TLV -> AUH),
turned back twice 180 nm and more out of Abu Dhabi and landed there again: unseen, nothing alerted. Now our departure landing
within `DIVERTED_NM` of its destination has its aircraft asked for by hex (one request every `ROTATION_ASK_S`, LOW, only while
the board has an arrival of that airline from there that no aircraft was found for; `ROTATION_WATCH_S` 12 h). Not checked
meanwhile (it may not be ours). Airborne on a new callsign listed to our airport, or heading within `ROTATION_TOL` (45 deg) of
it above 3,000 ft, it is the board's arrival due nearest its time at 450 kt (within 3 h); listed elsewhere, or not heading here
`CLIMB_OUT_S` after take-off, it is dropped (A6-AEO: EY596 TLV -> AUH, then ETD238 to Bangalore). The callsign is learned for
that board flight (`Schedule.learned`, in `--state`, kept `LEARNED_KEEP_S` 14 days since last flown) and searched with the
board's own: they stick (ETD3QF was EY599 every night of 19-25 Nov 2026, on five aircraft).
**A guess until near** (`Track.guess`, `Monitor.check_guess`, `ROTATION_DETOUR`; 27 Nov 2026, the owner's choice): A6-BLT flew ETD75C
TLV -> AUH, then ETD90Y AUH -> MUC (no route data) heading 319 deg with TLV at 298: taken for EY609 and learned at once, 4 OFF_COURSE
and a DIVERSION at Munich on Telegram, while discovery no longer searched the real ETD609 (it landed at TLV unseen by us). Now a
rotation's callsign is learned only once the aircraft is within `--radius` of our airport; until then, and for a match on a learned
callsign, it is dropped with no alert (the callsign unlearned) once board origin -> aircraft -> our airport is longer than 1.25 x the
straight line (ETD90Y: 1.24 at Mosul, 1.58 at its first OFF_COURSE) or the board's own callsign is found on another aircraft, unless in
an emergency; discovery goes on searching the board's callsign meanwhile. On a detour route the ratio at any point is at most the
route's own, so a real arrival within 1.25 x is never dropped; EY599's turn-backs stay near 1.0 and still alert. Cost: a real arrival on
such a callsign flying a wider detour (or a far diversion off its way) is no longer taken for the board's flight; one that turns away
while still within 1.25 is OFF_COURSE as before.
**Learned at TLV too** (`Monitor.learn_at_home`, `Schedule.sighting`; the owner's choice, 25 Nov 2026: in the git-ignored state
file, no worker): `LEARN_WAIT_S` (25 min) after a board arrival landed (the board keeps 3 h of landed rows, `Schedule.landed`), an
airline-callsign aircraft that landed here within `LEARN_TOL_S` (10 min) on a callsign of its own is that flight's, when it is the
only such landing of that airline and the only landed board arrival of it within 20 min, and the route data, if it lists the
callsign, has the board's origin. Learned when seen so on two days (a wrong pair would carry the wrong origin every night).
Each board arrival logs one line, "board arrival <flight> from <IATA>, landed ..: found as <cs> (board | learned callsign)" or
"not found on its callsign; ..": `tools/callsign_coverage.py` counts them per day (before: ~1 in 5 not found).

**The flight of an alert** (`flight_map.html?hex=..&t=<unix time>`, `alertView`): the owner wants links that
show the same flight whenever they are opened, live while it flies and a replay afterwards (11 Oct 2026). The page
reads the aircraft's trace (`/data/traces` reaches back about a day; older: adsb.lol's free
`/globe_history/YYYY/MM/DD/traces/<xx>/trace_full_<hex>.json`, relayed by the worker from 0.5 and by `serve.py`),
takes the leg around `t` (`FB.flightAt`; the title adds the callsign the aircraft sent when it is not the board's, and the
ICAO hex, so our map and ADS-B Exchange's can be compared; an aircraft off the board takes its ends from the route data
by that callsign) and shows it live (heard in the last 15 min, nothing after it) or as a
drawn track with the alert's point; the "ADS-B Exchange ↗" button opens ADS-B Exchange's map on its own page, live or `FB.replayURL`
(until 29 Oct 2026 an "our map / ADS-B Exchange / both" switch put it in an iframe; ADS-B Exchange then put its data behind
a Cloudflare check that needs a SameSite=Lax cookie, never kept in another site's frame: "Flight data could not be verified"):
`showTrace` + `timestamp`, with `startTime` / `endTime` only at ends known to be real (ground, or < 200 kt),
because adsb.lol's coverage is thinner than ADS-B Exchange's (ET-AWJ, 10 Oct 2026: 15 KB against 104 KB for the
day; adsb.lol heard 2 min of the Amman departure, then nothing for 7 h, and `FB.legs` joins that gap). Without
a trace: live for 20 min after the alert, then the replay. A replay shows one UTC day. Since 18 Oct 2026 adsb.lol answers its trace files with a browser check (403), also through the worker. So when adsb.lol
gives no flight the page reads ADS-B Exchange's last ~24 h of the aircraft (`/data/traces/<xx>/trace_{full,recent}_<hex>.json`,
relayed as `/adsbx/data/traces/...` by worker 0.8 and `serve.py`, with its Referer; `FB.traceADSBX`), else its history file of that UTC day (today's too; and the day before for a leg over
midnight) through the relay's `/adsbx/globe_history/...` (`FB.traceDayADSBX`; worker 0.6, `tools/serve.py`): it answers 403
without ADS-B Exchange's own Referer and sends no CORS header. The owner chose this (19 Oct 2026) knowing ADS-B Exchange sells
its data and may block it; credited on the page when used. **Since 29 Oct 2026 the history files answer 403 "Historical data
requires a verified session"** (its Cloudflare check; not to be worked around): an alert older than ~24 h has no track
of ours, only the ADS-B Exchange ↗ replay. Its heatmaps too (31 Oct 2026), so `tools/learn_turn_zones.py` cannot relearn
`turn_zones.json` from new days.

**Flight pages** (`docs/flights.html`, `docs/flight_map.html`, shared `docs/flightboard.js`;
local helper `tools/serve.py`): the board table and a live map of one flight, processed in the
browser. `flight_map.html` is not the incident pages' viewer (`plot_alert.py`), but draws the track at its
height the same way (x 3 above sea level, `x=` / slider), tilts to 85 deg, and has "show terrain" (`terrain=1`,
the same terrarium tiles and decoding; 16 Oct 2026: the owner missed tilting low to see heights). It draws the link's
`a=` alerts (orange) and, with `analyze` or "analyse track", the alerts our checks raise on the drawn trace (teal
rings, labelled only where they add to `a=`; the button hides / shows them) and the track's position jumps (orange),
steep altitude changes (purple), altitude data glitches (light purple) and gaps > 2 min (grey), the blue line broken
at jumps and gaps: `tools/track_segments.py`, shared with `plot_alert.py` (its incident maps draw the same; 21 Oct
2026, DNA541 over Lebanon: 4 jumps, the monitor had dropped the NIC-0 positions). Opened from an alert (`t=`) the
analysis starts by itself once the track is drawn, except on a phone (<= 600 px or touch), with Save-Data, or
`analyze=0` (the owner: optional there, the button stays); started by itself it does not put `analyze` in the
address (a copied link would start it on a phone). The page and the Python files reach Pages / raw.githubusercontent
with the same push: a new Python file must be committed with the page that loads it. The owner wanted one procedure, not a
JS copy of the checks (17 Oct 2026): the page runs `tools/track_alerts.py` - the trace replayed through
`flight_watch.Monitor` by `tests/replay.py`, watched from the origin, the destination and the point at `t` - under
Pyodide (CDN, in a worker; `requests` replaced by a stub, the replay never reaches the network). The Python files
come from raw.githubusercontent.com (main), locally from `tools/serve.py`'s `/src/`: a change to the checks
reaches the map with the next push. `tools/squawk_cases.py` uses the same module. adsb.lol's trace is not what
the monitor received live (thinner coverage, or denser in a dive than our polls), so the two layers can differ:
FR6789 17 Oct 2026, ADS-B Exchange's trace: the same 5 alerts, 2-4 s in Chrome. The owner wants the browser (JS) and the monitor (Python) to process alike: the JS
board logic is a port of `Schedule.load` (slot grouping - one airline with two numbers in a slot is two flights:
ENT238 and ENT368 from KTW were both due 04:00 on 14 Oct 2026, and SP-ESD flying ENT368 was taken as ENT238 -, lowest flight number = operating carrier,
callsign variants), `FB.AIRLINE_ICAO` is a copy of `AIRLINE_ICAO`, `FB.israelEpoch` reads board
times as Python does (fold=0 at DST changes), and `tests/test_pages.py` runs the JS under node on
the same rows and fails when they differ - change both together. `FB.resolveAirlines` is `Schedule.resolve`
(airline codes missing from the table, via the standing data; 19 Oct 2026, the same 9 codes as the monitor on
that day's board, ~10 s, so `flights.html` shows the board first and redraws, the map waits at most 4 s); its CSV
reading is quote-aware like Python's. The alert checks are not ported: the map runs the Python (see below). The pages load
`flightboard.js?v=<first 8 hex of its sha256>`: GitHub Pages lets browsers cache files for 10 min, and a
new page with the old script failed ("FB.blocked is not a function"); a test fails until `v` is updated.

## Data sources: decisions and history

- **adsb.lol** is the default feed (free, no key *for now*; it plans feeder-issued keys).
- **adsb.fi** (opendata.adsb.fi, 19 Oct 2026) is the second feed: the local circle when adsb.lol does not
  answer (`--fallback-provider`, `Monitor.second_feed`; 18 Oct 2026 adsb.lol answered ~110 of 360 polls an
  hour, then none for 2 h twice) and a remote provider (`--remote-providers adsb.lol,adsb.fi`). Same readsb
  fields, several ids per request; the circle is `/api/v3/lat/../lon/../dist/..` (v2's is deprecated, max
  250 nm). Terms: personal, non-commercial, 1 request/s (`PROVIDERS` `rate_max` 30/min), credit adsb.fi with a
  link; many invalid requests (400-429) can get the IP blocked for a while. No `dbFlags`: military aircraft
  from its `/v2/mil` list (~140 worldwide, 16 KB) every `MIL_LIST_S` (10 min). The two feeds' coverage differs,
  so an aircraft's silence inside the circle is judged only on polls of the feed that last heard it
  (`Track.feed`; see LOST_CONTACT). No trace files there: backfill stays adsb.lol's (refused since 18 Oct).
  Tests and replays pin one feed (`--fallback-provider '' --remote-providers adsb.lol`).
- **A private feeder** (`Feeder`, `--feeder`; in shadow from 24 Nov 2026, `FeederShadow`, `--feeder-shadow`; merged 26 Nov 2026, the
  owner: "since this is free, I suggest integrating it". The shadow's day: 253 aircraft adsb.lol never gave us - 222 beyond the circle,
  ~25 Israeli 738xxx / 739xxx with no callsign 40-50 nm out at 4,000-10,000 ft -, 44 below 3,000 ft near TLV, 23 heard first (median
  90 s), no LOST_CONTACT on an aircraft it still heard. Against adsb.fi, 20 min, 349 reports of 10 aircraft within 3 s: 0.011 nm apart
  (median; max 0.16), clocks within 0.5 s, altitudes within 75 ft but one, no callsign or squawk differing.) Its fresh reports join
  each local poll as the feed `FEEDER` ("feeder1"): only a position <= `FEEDER_FRESH_S` (5 s) old (SEY022 at the edge of its range came
  with 18,975 ft decoded 48 s after its last position, the aggregators had 15,225 descending), never its MLAT / TIS-B positions
  (FlightAware's network, its terms). Per aircraft the newer *position* of the feeder's and an aggregator's (a message may carry
  only the time heard), heard at the later. No `r` / `t` in its aircraft.json: from its `/db/` (dump1090-fa's aircraft database, files
  by hex prefix with "children"), at most `FEEDER_DB_PER_READ` file a poll, for aircraft no aggregator named. When neither adsb.lol
  nor adsb.fi answers, the cycle runs on it alone ("local poll from the private feeder alone"; `ok_polls` has its own polls, the
  sudden-drop check is per feed). An aircraft heard by it alone for `FEEDER_ONLY_S` (`Track.agg_heard`) that goes silent is at that
  antenna's horizon: marked lost, not alerted, unless hot or falling. Its pairs are not shared with the relay (`share_callsigns`
  takes `agg_heard`). Cost: a real loss of an aircraft only it heard, with no fall nor earlier alert, is only logged; a single
  receiver's garbled altitude on a fresh position goes in like any (the checks' own glitch rules apply).
  The shadow record goes on beside it, against the aggregators' answer alone. Someone's PiAware (dump1090-fa 10.2) ~7 nm SW of TLV behind Cloudflare Access; `FEEDER1_URL` (a bare
  host) / `FEEDER1_ID` / `FEEDER1_KEY` from the environment, never logged nor committed. Only `data/aircraft.json` (1 s refresh),
  `receiver.json`, `stats.json`, `history_0..119.json` (30 s snapshots, 1 h); no traces, no search, no `r` / `t` / `dbFlags`.
  Heard FL320 at 117 nm, and down to 500 ft near TLV. Read after each local poll (answered or not), 3 s timeout, never raising;
  changes no track nor alert. `monitor.sh` writes `feeder_shadow_<date>.jsonl` (git-ignored): one line per aircraft episode
  only when it added something (missing from our answer, heard while our poll failed, fresher by >= 10 s, heard while our track
  was silent / lost, heard first) and one per LOST_CONTACT / DIVERSION on an aircraft it heard after our last report; an hourly
  summary in the log. `tools/feeder_shadow_report.py` sums the files. First read: Israeli 738xxx aircraft with no callsign at
  ~10,000 ft 30-48 nm out, absent from adsb.lol's answer.
- **aviationstack** (`AvStack`, `AVSTACK_KEY`; 26 Nov 2026, the owner's free plan: 100 requests a month). Its flights carry no ATC
  callsign but the aircraft's hex (`icao24`) and registration, before take-off. Of the 16 board arrivals not found on their callsign
  on 25 Nov, 9 were Wizz (W4 / W6 / W9, alphanumeric callsigns that change: 9H-WAJ came in as WMT4XQ, due out as WMT5012); 4 of 4
  checked were the right aircraft, and 24 hexes of other airlines were each the aircraft of that airline's flight before. One request
  per airline of `AVSTACK_AIRLINES` (`arr_iata=TLV&airline_iata=..`: yesterday's and today's; a list of airlines answers nothing) at
  the first poll after `AVSTACK_HOUR_UTC` (02:00) each day, counted in `--state` (`avstack`: day, month, used), at most
  `AVSTACK_MONTH_MAX` (90) a calendar month; the key in the URL (the API's way), never logged. `Monitor.tails`: hex -> those board
  arrivals; asked for by hex with the rotations (`rotation_query`) from `TAIL_AHEAD_S` (8 h) before the row's time to
  `TAIL_AFTER_S` after, while no aircraft was found for it; in the air on a callsign the board does not give, listed to TLV or heading
  for it, due within `TAIL_ETA_S` (90 min; `tail_match`): that flight (`t.sched`), not learned (Wizz's callsigns change daily). Not when this leg took off more than `DIVERTED_NM` from the board's origin (26 Nov 2026): 9H-WDN, named for W61559 WAW -> TLV, flew Warsaw - Tallinn - Warsaw; out of Tallinn heading 180 deg it was "toward TLV" (2.7 h late at 450 kt, inside the 3 h then allowed) and its landing back at Warsaw a DIVERSION on Telegram, while W61559 landed at TLV on another aircraft. Route data listing its callsign elsewhere is not used (Wizz reuses callsigns daily): on 26 Nov, of 11 aircraft named, 9 were right, 5 matched, and the other 4 were left alone for it (WMT389 listed LIMJ-LATI, WZZ2SQ, WZZ314, WUK79). Such a find logs "found as <cs> (aviationstack's aircraft)", counted by `tools/callsign_coverage.py`. Its
  earlier legs of the day are left alone, unchecked. Cost: an aircraft swap after 02:00 UTC is not seen (the wrong hex never matches).
  The other misses are left to `learn_at_home` (airlines that keep their callsigns).
- **AeroDataBox** through api.market (`APIMARKETKEY`; tried 6 Dec 2026, a one-week trial of 400 units, not built in: the owner may
  get the same from the private feeder). `GET https://prod.api.market/api/v1/aedbx/aerodatabox/flights/airports/icao/<ICAO>/<from>/<to>`
  (local `YYYY-MM-DDTHH:mm`, 12 h per call answered; `direction=Both&withLeg=true&withCodeshared=false`), header `x-api-market-key`
  (`x-magicapi-key` sent too, not tested which one counts), 2 units a call (TIER 2), 1 request/s. Each flight: `number`, `callSign`, `status`,
  `aircraft.reg` / `modeS` (hex) / `model`, airline IATA / ICAO, scheduled / revised / runway times. TLV 10:00-22:00 of 6 Dec: callsign + hex
  for 133 of 140 arrivals and 123 of 132 departures; of the 125 board arrivals we matched, 116 the same, 2 without, 1 wrong (6H582 given
  6H998's 4X-ABS); of our 6 arrivals not found on their callsign it named 4 (TO3456 TVF85AD, TO3458 TVF45QT, W62329 WZZ4284, U8465 CYF465),
  not BZ443 nor 4L101. Callsign and hex appear about at take-off (live tracking): 17 of 120 of the next day's arrivals had one, no Wizz
  flight; nearly all due within 2 h. So it finds missed arrivals in the air, not the board ahead (polling TLV every 2 h + Haifa every 4 h
  would be ~250 units a week). It also gives Haifa's board (LLHA), which data.gov.il does not: HFA762 is E2 762 Thessaloniki -> Haifa,
  4X-IHD 739603, due 17:10, landed 17:38 after its 60 min of circling.
- **airplanes.live** became feeder-only in 2026 and returns **HTTP 403**. Do not make it a
  default or add it as a provider unless the owner becomes a feeder.
- **HTTP 401 / 403 from a provider** pauses its lookups `TRACE_REFUSED_S` (30 min), doubling up to 6 h while it goes on
  refusing, reset when it answers (`Monitor.refused`, `note_refusal`; 3 Nov 2026, the owner's choice). It used to drop the
  provider until the restart: api.adsb.lol's 403 3 s after the start of 2 Nov left followed flights on adsb.fi alone for 22 h,
  though it answered the local poll again and again that day.
- **OpenSky** was rejected: its daily credit budget can't cover 10-second polling.
- **ADS-B Exchange API** is paid; not used for data. Its *website* is used for links.
- **Rate limits are the main constraint.** adsb.lol returns 429 (plain nginx page, no
  `Retry-After`). The limit observed from Claude's cloud sandbox (shared IP) was only a few
  requests per minute; a home/VPS IP is likely more generous. Design adaptively: react to
  429 with backoff and jitter, never hammer, protect the local poll's budget first.
- Batch endpoints (`/v2/hex/a,b`, `/v2/callsign/A,B`) work on adsb.lol. A probe failing with
  429 or another error is **not** evidence that batching is unsupported.
- **Recent trace** (`TRACE_RECENT`, `--trace-url`): `adsb.lol/data/traces/<last 2 hex>/trace_recent_<hex>.json`,
  one aircraft's last ~10-20 min (~90 rows, ~19 KB; every change, sub-second in a dive; newest 4-16 s
  old). Another host than the API: 12 of 12 quick requests answered from a home IP on 10 Oct 2026 while
  api.adsb.lol allowed ~3.5 req/min (half the polls refused, follow requests starved for 9 h). Read with
  LOW priority, at most `--trace-per-cycle` (3) per poll, once per aircraft per poll (`Monitor.recent_trace`):
  to fill a vertical rate's missing history and before a lost-contact alert (see those), and as the
  **fallback**: when the local poll fails (HTTP 429, cooling down) the traces of a watch list (`watch_list`:
  hot, emergency squawk, a steep climb / descent or slow flight at height at the last report, a skydiving
  lift) are read and their new reports run through every check (`backfill`); hot flights outside the
  circle are read every 30 s (the follow request gives one report per `--follow-interval`). 4XDAN,
  10 Oct 2026, replayed with the live run's polls (276 successful, the rest refused) and the trace 8 s
  behind: dives raised at 08:55:25, 09:37:34 (from the trace, during refusals), 10:17:54, 10:58:04
  (live: none, 09:37:47, none, 10:58:38); ~1 trace request a minute. Trace 16 s behind: 09:37:47.
  **Answering again since 2 Nov 2026** (last 403 at 09:07 IST, read from 13:11; 3 Nov from here and through the worker: `trace_recent`, `trace_full`, `/globe_history`, no browser check; `globe.adsb.lol` only redirects to `adsb.lol`). Why it stopped is not known and it may return.
  **Blocked again since 11 Nov 2026** (403 to the monitor and the worker; to curl from here an "access blocked" page: "This network is
  blocked from adsb.lol because it was used for automated scraping ... Automated clients belong on the keyed API"). The owner is asking adsb.lol
  for a key (16 Nov). Until adsb.lol allows it, `monitor.sh`'s `ADSBLOL_TRACES` (default `off`) passes `--trace-url ''` and no
  `--telegram-images`, and `tools/read_trace.py` asks nothing (it reads that default): no backfill, no pictures, no trace for the nightly review,
  which then does not implement a fix for an alert it judged false from the log alone (`[needs owner]` instead; the owner, 16 Nov 2026).
  The pause after a 403 (30 min doubling to 6 h) restarted at 30 min after each restart, so the block was asked ~5 times a day. Not to be worked around.
  **Refused 18 Oct - 2 Nov 2026**: adsb.lol answered its trace files (`/data/traces/*` and
  `/globe_history/*`) with HTTP 403 and a browser check ("Verification", a proof-of-work page; not to be
  worked around). The fallback then asked 3 a poll, ~1,000 an hour, while the API refused our polls. After a
  401 / 403 trace requests pause `TRACE_REFUSED_S` (30 min), doubling up to 6 h. Without the trace: no
  backfill, and the map (`docs/flight_map.html`) cannot draw or analyse past flights (it says so).
- **Routes**: adsb.lol's `routeset` POST now answers 201 with no body and its per-callsign route
  endpoint redirects to `vrs-standing-data.adsb.lol`; the same Virtual Radar Server standing
  data (CC0) is on GitHub as `vradarserver/standing-data` (`routes/schema-01/W/WZZ-3.csv`:
  `Callsign,Code,Number,AirlineCode,AirportCodes`; airports in `airports/schema-01/L/LL.csv`).
  It is the only source that identifies alphanumeric callsigns (Wizz `WZZ3W` = LHBP-LLBG;
  the board's W6 number cannot be mapped). Crowd-sourced: in the FZ1073 replay RJA810 was
  listed OJAI-ORBI while flying into Amman, and THY6685 LTBA-LEMD while departing Beirut for
  Saudi Arabia. Hence: ignore a route while the aircraft is far off its corridor, and learn the
  direction of travel from the flight (> 60 nm from both ends) before using the destination.
  Never treat a route as proof that a flight is harmless beyond those checks.
- The board is fetched with only the columns used (`FLYDATA_FIELDS`), half the size.
- **CORS** (what a page on another site may read in the browser): data.gov.il and
  raw.githubusercontent.com answer `Access-Control-Allow-Origin: *`; **api.adsb.lol does not**
  (no header, OPTIONS -> 405, Oct 2026). Hence `tools/serve.py`: it serves `docs/` and relays
  `/v2/*` (api.adsb.lol) and `/data/traces/*` (adsb.lol) on the same origin, through
  `flight_watch.Http` (budget, 429 cooldown) with a short cache. The pages use the relay when
  served from localhost, otherwise try adsb.lol directly (`?feed=` overrides).
- A cancelled row is its own flight, not its slot's (`Schedule.load`, `FB.flights`; 4 Nov 2026): U8 103 (cancelled) and BZ112, both
  TLV -> LCA at 10:30, were read by the first row, and BZ112 had no board row all day. 3 of 1,184 slots on that board mix the two.
- Flight-board quirks: codeshare rows (e.g. DAL7441 on an El Al flight) never transmit, so
  search one callsign per physical flight. Departures stay "DEPARTED" long after landing.
  The board has >3000 rows, so paginate.
- **Board history**: over.org.il ("גרסאות לעם", github.com/zomer-g/ckan-version-tracker) archives
  the board every ~15 min since 2026-04-10T22:08Z. Its append table `append_flydata_31c812a6`
  holds each distinct row state with `first_seen`; the board at time T is
  `SELECT DISTINCT ON (CHOPER,CHFLTN,CHAORD,CHSTOL) ... WHERE first_seen <= T ORDER BY ...,
  first_seen DESC` via `/api/append/31c812a6-9b0c-4f32-8317-e5f268c28f60/datastore_search_sql`
  (CORS `*`, at most 1,000 rows per answer, so page with LIMIT/OFFSET; ~2 s each, an occasional
  failure is retried once). Removed rows are not marked, hence the CHSTOL window T-1 d ... T+3 d
  (`FB.snapshotSQL`). In it FZ1073 on 30 Sep read FINAL est 09:24 at 05:45Z, then DELAYED from
  07:03Z (13:00, 14:00, 18:15) and LANDED 18:34 with the replacement aircraft: the board showed
  the diversion only as a delay.

## Alert logic and why
 **Since at most 3 Nov 2026 that table reaches back only to 14 Oct 2026** (~337,000 rows on 15 Oct, ~41,000 on 3 Nov), so `FB.fetchBoardAt` likely finds nothing older (not tested on the page). Each version since 10 Apr is listed by `/api/datasets/31c812a6-9b0c-4f32-8317-e5f268c28f60/versions` and read from `/api/versions/<id>/download/e83f763b-b7d7-479e-b172-ae981ddc6de5` (CSV, ~500 KB; 885 rows on 20 Jun, ~3,200 in September).
- **LOST_CONTACT**: silent ≥ `--lost-after` (60 s) locally, `--lost-after-remote` (600 s)
  for followed flights outside the circle, where coverage has large gaps. Ignored below
  `--lost-min-alt`, near the airport (landing), and near the circle edge for unfollowed
  aircraft (simply leaving coverage) - except when last heard falling (`Monitor.plunging`: reported
  rate <= -`--vrate`, backed by the altitude lost since the report before): that is a crash, not a
  landing nor low coverage, and none of the landing rules apply. MU5735 (21 Mar 2022, replay) was
  last heard at 3,225 ft falling 31,000 ft/min and gave no LOST_CONTACT before.
  Skipped when the feed suddenly returns far fewer aircraft (feed glitch, not mass disappearance), and for an
  aircraft whose silence we did not see begin: no answered local poll (of the feed that last heard it, inside the
  circle) within `BLIND_S` (180 s) after its last report (`Monitor.ok_polls`; it is marked lost, not alerted). 18 Oct 2026: no poll answered 13:48-15:30 IDT, and 6
  aircraft heard before it were "silent 6182s" at once. This replaced "no check after a poll > 45 s after the
  previous one", which with half the polls refused (HTTP 429) skipped the check most of the time.
  Before alerting, the aircraft's recent trace is read (`backfill`): reports our polls missed (HTTP 429,
  between polls) go through every check at their own time (alerts marked `from_trace`, "[from the feed's
  recent trace: missed by our polls]") and the silence is judged again from its last report; a trace that
  ends where we lost it too is said in the alert ("the feed's own trace ends there too").
  Silence while descending below 12,000 ft within 30 nm of another airport is a probable
  landing there (DIVERSION for a TLV arrival, otherwise only logged). Remote silence at
  cruise (or a departure descending into its destination) is a coverage gap and only
  logged, unless the flight is hot (see below): in the FZ1073 replay all 6 such alerts on
  other flights were 20-40 min gaps over the Saudi/Iraqi desert and the sea.
- **DIVERSION**: a TLV arrival on the ground far from TLV, **or** going silent while
  descending low and far away (low-altitude coverage is poor, so the landing is often
  never seen). **RETURNED**: a TLV departure landing back at TLV after reaching 40 nm or
  `RETURN_MIN_ALT` (10,000 ft): AS1282 (door plug, 6 Jan 2024, replay) climbed to 16,000 ft and landed
  back at Portland never more than 29 nm out, inside `--off-course-min-dist` (60 nm), so neither
  TURNING_BACK nor the 40 nm rule saw it, and it squawked nothing. Under an emergency squawk (or an EMERGENCY
  alert in the last 3 h) any return after a climb above 1,500 ft counts (DL2692, MSP -> JFK, 7700 at 3,775 ft).
  A TLV **departure** landing more than `DIVERTED_NM` (30) from its destination (route data) is a DIVERSION too
  (`Monitor.destination` / `other_end`; LY357 TLV -> FRA, 7700, landed at Belgrade: only EMERGENCY before). It
  must be seen leaving (`Track.left_home`: on the ground or low within 8 nm, or first heard climbing within 30 nm;
  kept across a callsign change in the air - LOT6ME -> LOT6212) or be on the board: today's routes on 2023
  callsigns made four "PDX departures" land at Seattle in the QX2059 replay.
  So is such a departure going silent below `--lost-min-alt`, descending, more than `DIVERTED_NM` from its destination and within
  30 nm of an airport (the local checkout's; without it the region's) - "probably landing at <apt>", as for arrivals
  (`silent_low_departure`) - or heard again within `DIVERTED_NM` of where it went silent coming down below 10,000 ft, after a
  landing we did not see (`landed_unseen`; none if this leg had a DIVERSION). The same exceptions as on the ground (`departure_away`:
  a listed stop, a fake place or speed, `beyond_leg`, `back_to_prev`). LY221 (4X-EKP, TLV -> CDG) turned back near Turin, last heard
  at 1,325 ft 300 nm short of Paris: an emergency landing in Italy, and Telegram had only its turns and an update "last heard at
  1,325 ft" (18 Nov 2026; the owner). Squawk replay: 0 of 354 changed (its cases are rarely watched as our departures).
  Not `landed_unseen` when the silence began below 15,000 ft within 50 nm of its destination (logged "probably landing there";
  25 Nov 2026, the owner): 6H55 and IZ807 TLV -> Ramon, silent 40-44 nm out and heard again 60-80 min later on their way back,
  were "Probably landing at VDA" (22, 24 Nov). Cost: an unseen diversion to an airport that near its destination is only logged.
  Nor any DIVERSION of a cargo airline's departure off the board, route data only (`CARGO_AIRLINES`, `Monitor.diversion`; not hot,
  no emergency; 25 Nov 2026, the owner): MFX674 listed for Tashkent at Ostrava, FDX4393 listed for Cologne at CDG, DHL's BCS995
  listed for Brussels at Leipzig (21-23 Nov), MFX676 at Jebel Ali (12 Nov). Cost: a real diversion of such a freighter, with no
  squawk, is only logged.
  Found with the AeroSignals squawk cases (19 Oct 2026): of 251 replayed, 74 had only EMERGENCY; 15 diversions and
  2 returns among them, now alerted. The other 54: 53 landed at their destination (nothing to see beyond the
  squawk; descents <= ~5,500 ft/min) and one left coverage at cruise.
  A landing (on the ground at taxi speed) ends the leg: `was_airborne`, `max_dist` and the
  learned route direction reset. Before this, an arrival parked overnight and given its morning
  departure's callsign (LOT7MA -> LOT4CG) was RETURNED: 70 false alarms in one night (6 Oct 2026),
  and an aircraft on the ground repeated DIVERSION / RETURNED after every cooldown.
  A landing we did not see ends it too (`MISSED_LANDING_S` / `_KT`: heard again after 40 min having averaged
  < 150 kt; 18 Oct 2026, API refusals for hours: ELY353 TLV -> MUC unheard 100 min, then climbing out of Munich
  still as ELY353, and HYS236 TLV -> OTP unheard 3.7 h, back on its way to TLV - both "TLV departure heading
  back"). So does a departure last heard descending below `LANDED_LOW_ALT` (5,000 ft) within `DIVERTED_NM` of its own destination and
  heard again after those 40 min at any speed (`was_landing`; 4 Nov 2026): BBG112, TLV -> LCA on the board, last heard at 1,425 ft 7 nm from
  Larnaca and flying on to Vienna on the same callsign. The monitor was down 12:43 - 14:18 IST, so it was next heard at FL380, 156 kt on
  average: a DIVERSION at Vienna, "1,099 nm from" LCLK. Cost: a go-around unheard for 40 min and landing elsewhere is not a DIVERSION.
  A departure on the ground more than `AWAY_CLIMB_NM` (300) from its destination after that leg should have ended (board time or
  take-off, `left_at`; the flight at `STOP_KT`; `LEG_OVER_S` 30 min), not hot, no emergency, is another leg, only logged (`beyond_leg`; 4 Nov
  2026, the same flight had its approach not been heard). KL462 TLV -> LCA at Amsterdam (20 Oct) and TLV -> OTP at Amsterdam (27, 28 Oct) read the
  same. Real ones stay: BZ272 at Prague (138 nm from Berlin), X7501 at Amsterdam (106 nm from Liege), LY353 at Athens (hours of its leg
  left). Cost: a real diversion with a stale short route and nothing else to show is only logged. Squawk replay: 0 of 354 changed, though
  its cases are single legs and hardly reach this.
  `Monitor.end_leg`: a departure landing away from TLV, or an arrival at it, has flown that callsign
  (`Track.flown_cs`): neither the board row nor the route data's direction applies to it again until the
  callsign changes. Such a track is kept 3 h after it was last heard, as a followed one (others: 30 min; 28 Oct 2026
  nightly review): KL462 TLV -> OTP landed at Bucharest, unfollowed and unheard on the ground, was dropped with its
  flown leg and found again by the board's callsign on its way on to Amsterdam - DIVERSION "bound for LROP" at EHAM.
  The far end comes from the board's airport first (`Monitor.other_end`, IATA -> ICAO by `StandingData.airport_by_iata`), the
  route data only where it agrees: ELY5417 TLV -> TBS, listed LLBG-LCLK, landed at Tbilisi as "bound for LCLK" (19 Oct 2026).
  A departure off the board (route data only) landing within `DIVERTED_NM` of where the aircraft's last arrival at our airport
  came from (`Track.prev_from`, set by `end_leg`; `back_to_prev`), not hot, no emergency, is its rotation home, only logged (14 Nov
  2026 nightly review): LZ-EAG came in as IZ302 KTW -> TLV, left as AIZ301 (listed LLBG-EGFF; the board's IZ301 is to Lodz) and
  "Landed at Katowice; listed for Cardiff" on Telegram. Cost: a real diversion back to the previous origin by such a flight, with
  nothing else to show, is only logged.
  An arrival coming down at its own origin is its previous flight, not a DIVERSION, when it was first heard > 60 nm from it, never
  farther, and never on the ground before take-off or climbing near it (`at_own_origin`; 9A-BTH changed ISR193 -> ISR182 in the air and "went
  silent probably landing elsewhere" on approach to Madrid, 19 Oct 2026). Squawk replay: the real returns (SWA512 to Honolulu,
  LAN454 to Buenos Aires, first heard 46 nm out with its departure unseen) still alert.
  An arrival on the ground at its origin never more than `DIVERTED_NM` from it nor up at `RETURN_MIN_ALT` in this leg, no emergency,
  has not left yet (13 Nov 2026 nightly review): 6H762 (OK-TST, PRG -> TLV) found taxiing at Prague 3.5 h before its board time, one
  airborne report, then "Landed at Prague" and its departure turn (hot) a course reversal on Telegram. Cost: an arrival that returns
  to its origin from within 30 nm below 10,000 ft with no squawk is only logged.
  Its own landing there does not count as "seen leaving" (4X-ABT, 20 Oct 2026: TLV -> Madrid as 6H183, then Madrid
  -> Malaga already as ISR152, 6H152 AGP -> TLV on time: OFF_COURSE "heading away from TLV, 1,928 nm out" and
  DIVERSION on the ground at Malaga). Such an arrival flying toward its origin is not OFF_COURSE either. Both need
  where it came from to be seen (`Track.came_from`: on the ground away from its origin before take-off, or its
  callsign changed in the air) and no emergency (`Monitor.positioning`): SWA512 (HNL -> SAN, 7700) watched from San
  Diego is first heard at FL360 on its way back to Honolulu - a return, alerted (the squawk replay relied on the
  landing being "seen leaving" before; 352 cases unchanged). One that flew away from its origin first and turns back
  still alerts (FZ1073 toward Dubai). Nor in its departure routing, `CLIMB_OUT_S` (20 min) after take-off, whatever
  its heading: 9A-BTM flew 6H717 TLV -> BUD, then left Budapest for Tivat as ISR178 (6H178 TIV -> TLV) heading 290 deg,
  "1,174 nm out and opening", and 9A-BTI as ISR174 out of Rome (22 Oct 2026).
  Our departure first heard climbing below FL250 more than `AWAY_CLIMB_NM` (300) out took off there: another leg on its
  callsign (`flown_cs`, the board row dropped, `takeoff_pos` there; 27 Oct 2026, the owner's choice). W46404 (9H-WZR, board
  TLV -> MXP) was first heard after a restart climbing out near Rome at FL197 and flew on to Romania: two TURNING_BACK
  "1,223 nm out and closing". Requiring every departure to be seen leaving (as DIVERSION does off the board) was tried
  first: 12 squawk-replay turn-backs lost their TURNING_BACK, departures first heard far out at cruise (SWA512 362 nm from
  Honolulu at FL360) - ADS-B Exchange's coverage, as a TLV departure after our polls were refused.
  So is one first heard that far out in any state once its board leg should have landed (`leg_over`: board time + the
  flight to the board's destination at `STOP_KT` + `LEG_OVER_S` 30 min; 31 Oct 2026, the owner's choice): W46404 again
  (9H-WBY), found by the board's callsign near Rome at 22:55 IST, due out of TLV for MXP at 19:18, not climbing at first,
  then TURNING_BACK "1,209 nm out". Earlier it is ours (a diversion that landed unseen: OS82 at Sofia).
  So is one first heard on the ground that far out and taking off there once its whole board leg could have been flown at `STOP_KT`
  (`Track.ground_far`, `leg_over(.., 0)`; 7 Nov 2026 nightly review): W46404 (9H-WBB, due 18:58 IST) on the ground at Rome at 22:29, out
  at 22:34 heading NE, TURNING_BACK at 22:44, 12 min before `leg_over`. Cost: a departure that diverted unseen, first heard on the ground
  there and flying back to TLV after that time, is not TURNING_BACK.
  So is one first heard in the air that far out flying toward our airport (within `--turn-back`) once its whole board leg could have
  been flown at `STOP_KT`, no emergency squawk (`heard_heading_home`; 12 Nov 2026 nightly review): W46404 (9H-WAV, due 19:03 IST, TLV -
  MXP 1,461 nm) first found at 22:56 at FL350 over the Adriatic heading 62 deg, TURNING_BACK at 23:01, a minute before `leg_over`. Cost: a
  departure that diverted unseen and is first heard flying back toward TLV after that time, with no squawk, is not TURNING_BACK.
  A landing within `DIVERTED_NM` of a stop listed in the route data (`planned_stop`: an airport between the ends,
  when the route's far end agrees with the board) is logged, not a DIVERSION: KLM461 AMS -> TLV is EHAM-LCLK-LLBG
  and "went silent ... probably landing at LCA" (20 Oct 2026). 113 routes through TLV list stops (crowd-sourced,
  some stale); cost: a real diversion to a listed stop is only logged.
  A tag flight is a stop too: when the board's origin (destination) differs from the route data's and the route data's
  leg ends (starts) at our airport, the route data's other end is the stop. BZ131 BGY -> TLV (board), BBG131 LIRF-LLBG,
  and BZ703 AMS -> TLV, BBG703 LGAV-LLBG, landed at Rome and Athens: two DIVERSIONs each (20 Oct 2026).
  So is the board's own tag (`Schedule.tag_stops`, `Monitor.board_stop`, 25 Oct 2026): an arrival's next number leaving within
  6 h for an airport the airline never flies in from, when that airport is on the way (`TAG_DETOUR` 1.25). KL463 AMS -> TLV
  landed at Bucharest (DIVERSION, 24 Oct) with KL464 TLV -> OTP an hour later; the week before KL462 left for LCA while KL461
  stopped at Larnaca (over.org.il). The route data keeps only the old stop. On the board of 25 Oct this names KLM's stop only;
  LY318 from LHR / LY319 to CDG and LY382 / LY383 (MXP / FCO) are rotations, El Al flies in from both.
  A route that lists a stop stops anywhere on the way (`TAG_DETOUR`; 26 Oct 2026): KLM462 LLBG-LCLK-EHAM landed at Bucharest,
  KLM's stop since 24 Oct, a DIVERSION. An arrival on the ground on its way early enough to fly on and land by its board time
  (`early_stop`: the distance at `STOP_KT` 420 + `STOP_TURN_S` 20 min) is logged and still followed; a DIVERSION only if heard
  still there at its board time, on a report <= `STOP_FRESH_S` (5 min) old (`Track.stop_wait`, `check_stops`): IB1873 MAD -> TLV on
  the ground at Athens 01:41, at TLV 04:16, due 04:30. Until 3 Nov 2026 the deadline was the board time less the flight on: IB1873 was
  a DIVERSION on Telegram on 1, 2 and 3 Nov (the owner's choice; neither the board nor the route data names this stop, so it holds for
  every early stop). Cost: a real diversion to an airport on the way is alerted up to its board time late, not at all when unheard
  on the ground by then.
  Since 20 Nov 2026 (the owner's choice) any arrival on the ground on its way before its board time waits, not only one in time
  to fly on at `STOP_KT`, unless hot, in an emergency or back within `DIVERTED_NM` of its origin: IB1873 landed at Athens 17 min
  after that deadline (03:25 IST, board 05:00) and was "Landed at Athens; listed for Tel Aviv" on Telegram (19 Nov).
  A new callsign during the wait ends it (`new_callsign`; 2 Nov 2026 nightly review): IB1873 became IBS18AB on the ground at
  Athens, a new leg with no board row, and the old row's deadline still gave DIVERSION "too late to land by its scheduled ?", then
  its departure turn (hot) and a follow-up. Cost: a real diversion that takes a new callsign there is not alerted.
  **The words** (`landing_words`, `Monitor.diversion`; 4 Nov 2026, the owner: "Landed at Vienna; listed for Larnaca" looks good, presuming no sharp
  turns, going back 180 deg etc.): with no alert in this leg but `NOT_TROUBLE` (coverage and GPS), no emergency, no lone status report, and not
  `FLEW_BACK_NM` (50) back toward where it came from (`max_dist`, `orig_max`), the post reads "Landed at <city>; listed for <city>" (silent coming down:
  "Probably landing at / elsewhere; listed for ..."). Silent within `SILENT_AT_NM` (3) of an airport of the local checkout at most `SILENT_AT_FT` (1,000) above its height names it (9 Nov 2026: BZ217 last heard at -500 ft 1 nm from Thessaloniki read "Probably landing elsewhere"); higher, coming down, only the region's list (the nearest of ~35,000 may be an airstrip it passes over). 17 of the 27 DIVERSIONs sent 18 Oct - 4 Nov were stops on a callsign flying on. The kind stays
  DIVERSION (cooldown, threads, follow-up, files, log; record `landing`), but links and summaries call it `LANDED_ELSEWHERE` (`Track.shown_kind`:
  the map's `a=`, the follow-up, the picture, the board's warnings). Cost: a real diversion with nothing else to show reads more mildly
  (LY353 at Athens), and a turn back near its origin that was too routine to alert does not change the words.
  A landing elsewhere must be believable (13 Oct 2026; all 4 DIVERSIONs of the run of 11-12 Oct were
  arrivals on approach to TLV with spoofed GPS - ETD3QF, AIZ282, ISR972, ELY5462): "on the ground" within
  `LANDING_AIRPORT_NM` (5) of an airport of the local `standing-data/` checkout (`StandingData.airfield_near`;
  the three fake places were 16-41 nm from any; without the checkout: not during a spoofing / GPS episode), and
  ground reports are dropped when faster than `GROUND_MAX_KT` (250; AIZ282 "on the ground" at 575 kt) or out of
  reach of the last trusted position (`unreal_ground`: the air / ground switch is right while the GPS is not,
  and `spoofed()` / `integrity()` never judged ground reports). The list lacks some military fields (nothing
  near Azraq): a real landing at one is only logged ("not taken as a landing").
  The spoofer's place is itself an airport (Amman, 6 and 13-14 Oct 2026), and arrivals on final are too low for the
  motionless-at-height test: 10 DIVERSIONs "landing at AMM" in 75 min on 14 Oct, all landed at TLV (ET404 passed
  Amman at 15,750 ft; its GPS then gave the Amman point at 0.7 kt while MLAT had it over Israel). So no DIVERSION
  (on the ground, or silent low) for a flight in an episode or within `SPOOF_PLACE_NM` (30) of a confirmed spoofing
  point (`fake_place`); logged instead. Cost: a real landing at Amman during an episode is only logged.
  Nor going silent low when the last report's ground speed is above `--max-gap-speed` (750 kt; 16 Nov 2026 nightly review): OS83
  VIE -> TLV "went silent descending through -50 ft" at 975 kt 41 nm S of the Amman spoofing point after its episode ended, and
  landed at TLV. Cost: none expected (nothing descends low at that speed).
  Nor, for a large aircraft, when the last report is slower than `ROLLOUT_KT` (100 kt: on the ground) more than
  `LANDING_AIRPORT_NM` from any airfield of the local checkout (without it: only in a GPS episode, by the region's list), arrival
  or departure (`rollout_away`; 21 Nov 2026, the owner's choice): ETD75C (B789, TLV -> AUH) "went silent descending through 100
  ft, 67 nm from OMAA ... probably landing at OMDB" at 48 kt over the sea in a GPS episode - its rollout at Abu Dhabi. Cost: none
  expected. Squawk replay: 0 of 354 changed.
- **Callsign changes** (`Monitor.new_callsign`, 13 Oct 2026; 9 false alerts in the run of 11-12 Oct): a changed
  callsign is taken up after `CALLSIGN_HOLD` (120 s) and refused while another tracked aircraft sends it -
  adsb.lol gave 4X-ABG the callsign ISR723 for 55 s (4X-ABF's; ADS-B Exchange's trace never had it) and ISR050
  for 100 s, turning an Eilat arrival into a "departure turning back" and a departure into an arrival flying
  away. A change starts a new leg: `sched` (it used to stay when the new callsign was not on the board:
  TVF3452 left TLV as TVF55BJ still an "arrival"), `route_dir` (QTR79Q -> QTR52X, MEA305 -> MEA312 at Beirut),
  `was_airborne` / `max_dist` (ELY5120 landed unseen, ELY5101 on the ground 2 h later: RETURNED) are reset
  and OFF_COURSE / TURNING_BACK use only the track flown since (`leg_start`).
- **VERTICAL_RATE**: judged as a **flight-path angle** (rate vs ground speed), because a
  rate threshold flagged every normal jet climb-out (+4000-4800 ft/min at 8000 ft) and
  speed-brake descent. Limits: descent 10 deg everywhere (normal max seen ~8, glide slope 3),
  climb 12 deg en route and 18 deg within 30 nm of an airport below 15,000 ft (bizjets reach
  ~13; "an airport": the region's list, or any of the standing data's within 30 nm - ELY353 climbing out
  of Munich at 12.1 deg alerted, 18 Oct 2026). Near-airport traffic is still checked - a too-steep approach alerts. `--vrate`
  (8000 ft/min) alerts whatever the angle. The reported rate must be backed by the altitude
  history (rejects single bad values): the report nearest 30 s old within 15-90 s (a longer span only
  averages a real dive down), else reports 90 s back from the recent trace (`fill_history`); with none
  it waits for the next reports - FZ1073's dive now alerts at 05:22:13 instead of 05:22:04, when the
  history (-8,065 ft/min) confirms it. 4XDAN, 10 Oct 2026, replayed with the live run's successful polls:
  4 of 4 dives alerted (live: 2, 25-32 s late; the 30-45 s window found no report after refused polls). The angle uses only a credible ground speed (`trusted_gs`: >= 120 kt,
  >= 150 kt for an airliner above 10,000 ft, within x1.6 of the speed from positions, taken between the speeds reported at both ends - 4XDAN, a
  P750 speeding up from 55 to 138 kt into a dive, 10 Oct 2026, alerted 30 s late without that); otherwise
  only the rate limit applies. On 6 Oct spoofed speeds (B789s at FL380 "at" 117-147 kt) made
  normal climbs read as 40-60 deg and also "confirmed" glitched rates: 10 alerts, 0 now. Climb and descent have separate cooldowns, and a reading ≥1.5× the
  last alerted severity bypasses the cooldown. Without this, a small wobble suppressed the
  real 14,000 ft dive in the FZ1073 test.
  A climb under `--vrate` alerts only when the history's angle reaches the limit too (31 Oct 2026, the owner's choice):
  VJT495 (CL35) "+18.7 deg" at 1,725 ft out of TLV, history +2,574 ft/min (~9 deg). Descents keep the half-backed rule
  (a dive comes fast). Squawk replay: 10 initial-climb alerts at 12-15 deg gone (history ~7 deg), and 3 departure-routing
  COURSE_CHANGEs that went out only because those made the flight hot.
  So does a descent under `--vrate` within `APPROACH_NM` (20) of the flight's own destination below `APPROACH_ALT` (FL150)
  (`approaching`; 3 Nov 2026, the owner's choice): RB516 DXB -> DAM "-10.9 deg" at 10,000 ft 12 nm out, history ~7 deg. Cost: a
  sudden steep descent there, before the history shows it, is alerted only once it does. MFO692 (military BE20, no destination,
  -10.1 deg at 1,425 ft, 1 Nov) was not covered.
  Nor for a flight with no board row nor route within `APPROACH_NM` of an airfield of the local checkout (`unknown_near_field`; 25 Nov
  2026, the owner): AYT1260 (Ayeet E145) "-10.3 deg" at 3,875 ft near Hatzor AB, history ~5 deg (23 Nov). Cost: as above.
  A rate backed only by a history of the other sign is a glitch (20 Nov 2026, the owner's choice): APX11 (military PC21) "-17,792
  ft/min at 15,425 ft (history: +4,676)" 20 s after +17,792, 425 ft lower, on Telegram (16 Nov). Cost: none expected (a real dive
  makes the 30 s history negative).
  An MLAT report's speed is the receivers' estimate: the military GLF5 "684", 12 Oct 2026, descending
  5,115 ft/min at ~455 kt (6.4 deg) was given 257 kt on one poll and alerted at 11.1 deg. For MLAT reports
  `trusted_gs` takes the last speed the aircraft itself reported (<= 5 min), else the speed between its
  positions over 1-3 min, and the alert says so. One set of limits for all (the owner: the simpler the
  better); alerts on military and on light / private aircraft carry a note that steep profiles are common
  there (4 of the 15 VERTICAL_RATE alerts on disk: GLF5 x2, C295, P750).
  A military aircraft on an MLAT position is judged by `--vrate` only (no angle; 25 Oct 2026, the owner's choice): USAF
  tankers (K35R x2, KC-46) descending into TLV at -3,800 to -4,900 ft/min were "-15 to -20 deg", 3 Telegram messages.
- **What is sent, by class of flight** (`PUBLISH`, `Monitor.flight_class`, read in `Monitor.alert`; 3 Nov 2026, the owner: no private
  or military flights "unless for some extreme circumstances"). Every check still runs on every flight; what is not sent is only
  logged. `military` (large too) and `private` (`Monitor.light`: not military, not an airliner type - `LARGE_TYPES`, not the wake
  category: A3 covers big bizjets, and BDK12 / BDK04 send it with no type in the feed - not on the board, no route data, whatever
  the callsign looks like; jump planes too) get only `EXTREME`: EMERGENCY, MEDICAL_FLIGHT, and FALL = a descent at `--vrate` or
  faster, or contact lost during one (`plunging`). One VERTICAL_RATE fall in `QUIET_FALL_S` (2 h) a flight, past the usual
  escalation: Jordanian PC21 trainers fall at -16,000 to -18,800 ft/min in aerobatics (CHLE1B, CHLE1D). Follow-ups as for any flight
  (FOLLOWUP_KINDS, or 2+ messages). Replaced: a military aircraft's one alert then quiet with an update (18 - 20 Oct, no SHARP_TURN from
  3 Nov), the jump plane's one check-in dive (16 Oct; 4XDAN still sent 4 dives with follow-ups on 31 Oct, cause not looked for, gone
  with it), and the survey-line rule (14 Oct; no such flight left to reach it). Cost: an accident on such a flight that shows only as
  a turn, a normal descent or a TOWARD_ISRAEL, with no squawk, is only logged, and the alerts no longer show that the monitor sees them.
  No FALL on such a flight whose altitude stepped up >= `ALT_JUMP_UP_FT` (10,000 ft) within a minute in the last 30 min
  (`Track.alt_jump_up`: bad altitude data; 10 Nov 2026 nightly review): BEDLM21 (military B703, MLAT) orbiting at 23,600 ft read
  54,500 ft, 12 min later "-27,447 ft/min at 1,100 ft" and 23,600 again 90 s after, on Telegram. Cost: a real fall soon after
  such a glitch is only logged (its silence while falling still alerts).
  `LARGE_TYPES` names Embraer's airliners only (E120 - E195, E75L / E75S, E2s; 7 Nov 2026 nightly review): its `E[0-9]{2}[05LS]` also took
  the business jets E35L (Legacy 600 / 650), E545 / E550 (Legacy 450 / 500), now in `BIZJET_TYPES`. H5763 (VistaJet D-AAHO, E35L, no
  route) was an "airliner" and its approach turn at Malta, FL111 descending, went out as a course reversal.
- **ALTITUDE_WOBBLE / EARLY_DESCENT** (16 Oct 2026, from the incident fixtures; airline callsign and large
  aircraft only). Wobble: the altitude reverses 3+ times (each leg >= 150 ft, `reversals`) within 3 min below
  FL250, with the aircraft's own vertical rate both >= +500 and <= -500 (a lone bad altitude is 2 reversals with a
  steady rate). JT610 23:25:05 UTC (crash 23:31), ET302 05:40:06 (data ends 05:41:02), FZ1073, AA77, UA93; no
  other of 619 large aircraft reached 3 at 10 s polls or at trace resolution. The owner suggested the spread of
  the altitude's second difference: it ranked single glitches first (an A20N at FL380) and missed ET302. A 30 s
  window is too short (only JT610 reaches 3 in 60 s); the check uses the track's own samples, no extra requests.
  Early descent: 1,000 ft below the climb's peak (held on two reports) within 10 min of take-off
  (`Track.takeoff`: ground -> air within `TAKEOFF_MAX_GAP_S` (3 min) below 10,000 ft, or first heard climbing
  below 2,000 ft; 18 Oct 2026: on the ground before hours of refused polls and descending into its destination
  after them was "1-8 min after take-off", 11 EARLY_DESCENTs). AS1282 01:14:24, 13 min before
  RETURNED; of 184 large-aircraft take-offs the nearest was a 400 ft step by an E75L at 9.6 min.
  The first airborne report's altitude is held like any other (13 Nov 2026 nightly review): ELY5137 (4X-EKR, TLV -> PFO) was first
  heard in the air at "7,425 ft", a minute later at 2,750 ft (-2,752 ft/min), and flew on to Paphos: EARLY_DESCENT "1 min after
  take-off" on Telegram. Cost: a real early descent whose peak was heard on one report only is not alerted.
  The rate limit was +-500 ft/min until 5 Nov 2026 (nightly review): ET404 (ET-BAL, B38M) levelling off at 10,000 ft 36 nm E of TLV, slowing to
  250 kt, went 150 ft up and down at +-640 ft/min and landed normally: "JT610, ET302 before their crashes" on Telegram. Now 700: FZ1073, the
  lowest real one, reached -768 / +832. The 150 ft leg stays, as ET302 reaches 3 reversals only at that. Cost: a real wobble that stays under
  700 ft/min both ways is not alerted, and the margin to FZ1073 is small (68 ft/min).
  Only for a board flight, or one with route data nearer its destination than its origin is (`not_our_route`; 31 Oct 2026,
  the owner's choice): AYT253 (Ayeet E145, no route) into Ramon AB (26 Oct 2026); 6H999 (A332, off the board, ISR999
  listed LLBG-LCLK) out over the Dead Sea and back to TLV, probably a test flight (30 Oct).
- **ABORTED_LANDING** (`check_aborted_landing`; 3 Nov 2026, the owner: a go-around only from very near the ground, "aborted landing" the term): down to `ABORT_AGL` (300) ft above an airfield's height within `ABORT_NM` (3), or a touch (<= 90 s, never below 60 kt), after losing 500 ft in the 150 s before, then 800 ft climbed within 300 s on three reports, no gap > 90 s. Height: pressure altitude + the aircraft's GPS-baro offset (`Track.geo_offset`, weather), less the local checkout's `AltitudeFeet` (`StandingData.elev`); without the checkout (replays, the map's Pyodide) only a touch can be judged, so the squawk replay does not exercise the airborne case: with heights supplied, 0 of 354 cases alerted. Telegram, with a follow-up on where it ended (`FOLLOWUP_KINDS`); not in `ANOMALIES`: no hot flight, its circuit's turns are normal. Military and flights with no board row nor route are only logged (practice). In `SPOOF_KINDS` (the field comes from the position). UAE9648 (Amsterdam, 1,286 ft, gear) is not one. TO3458 (TLV -> Larnaca in a storm, 1 Jan 2026, replay): 53 s after the low point, 17 min before OFF_COURSE. Cost: at a very low pressure with no GPS altitude, a go-around from low may read above the limit.
- **EMERGENCY**: alerts on squawk *transition* into 7500/7600/7700, not every cooldown. The ADS-B emergency status
  "lifeguard" (a medical / priority flight) is its own kind, **MEDICAL_FLIGHT** (⚕️, priority 3; the owner wants it, not
  as an emergency), once a flight; it passes a light / military aircraft's quiet. Every other status (nordo, minfuel,
  general, unlawful, downed) is an EMERGENCY, once a flight. Either only when held on reports `STATUS_HOLD_S` (20 s) apart:
  all three statuses alerted by 26 Oct 2026 came from one 30 s follow report over Bavaria at squawk 1000 (Europe's Mode S
  conspicuity code), none in ADS-B Exchange's trace (emergency "none", absent while squawking 1000) - NJE417A (CL35,
  TLV -> Rotterdam) "lifeguard" 25 Oct, ELY323 (B788, TLV -> CDG) and BEL1UG (A20N, TLV -> BRU) "nordo" 26 Oct, both on
  Telegram as EMERGENCY. A real emergency squawks 7700 / 7600 / 7500, alerted at once, and that sets the status itself.
  A lone report is not alerted, but noted with its time on the flight's other alerts for `STATUS_NOTE_S` (6 h, until it
  lands): `[<status> status at <UTC>]`, (A status other than lifeguard held while squawking 1000 is only noted, `STATUS_CONSPICUITY_SQ`;
  13 Nov 2026 nightly review: LY327 (B738, TLV -> CDG) "downed" at FL380, 425 kt over Geneva on two reports 40 s apart, on Telegram.
  Cost: a real emergency status at 1000 with no emergency squawk is only noted.) first in the post's detail ("⚕️ ADS-B lifeguard (medical) status at HH:MM",
  "ADS-B nordo (radio failure) status, one unconfirmed report at HH:MM") - the owner: "if anything else happens like
  divert alert, it should be reported too".
  An emergency squawk back to a normal code within `SQUAWK_BRIEF_S` (90 s, our first report of the code to our first of the
  normal one, held `STATUS_HOLD_S`) gets a reply, **SQUAWK_CLEARED** ("Squawk back to normal: 2245 after 50 s of 7700, 7600.
  Often a code set by mistake; ATC can also give an aircraft in an emergency a code of its own"; `Monitor.squawk_back`, 6 Nov
  2026, the owner: alert at once, then say it went off). BDK27 (5 Nov) squawked 7700, 7600 12 s later, 2245 within ~1-2 min
  (adsb.lol's trace marks the squawk every 20-60 s). Not "over": of 259 AeroSignals cases none went back within 2 min (shortest
  121 s by the trace's marks, an upper bound), and AAL383, SWA139 and IGO74F were given codes of their own after 4-8 min, then
  diverted or returned. Later: logged; the follow-up tells where it ended. Priority 2 (a reply only), not an anomaly, sent
  for private / military flights too (in `EXTREME`). Cost: a real emergency given its own code within 90 s reads milder.
- **COURSE_CHANGE**: a large reversal (>= 70 deg in 2 min) above `--turn-min-alt`. Not
  reported within ~35 nm of a regional airport below FL250 (all 10 replay false alarms were
  departure/arrival routings at Beirut, Amman, Damascus, TLV) nor at learned route corners
  (`turn_zones.json`: cells where >= 4 aircraft turned onto that heading, e.g. detours around
  closed airspace; two added by hand, 3 Nov 2026, the owner's choice, `by_hand`, kept only if a relearn keeps them: S of Amman
  onto Sinai, MSR720 121 -> 220, RJA503, MSC942; W of TLV, AXY591R 215 -> 143; a third 16 Nov 2026 (nightly review): 115 nm W of TLV, southbound onto Egypt (~262 deg), VSV459 (B738, no route) 191 -> 264 at FL350 on Telegram, RRR9915 the same turn 11, 23, 26 Oct - cost: a real reversal onto ~262 deg there, not hot, is only logged; relearned 28 Oct 2026 from 26-27 Oct, >= 8 aircraft in the two days, the box widened to the Gulf: 5 of 9 reversals of 27 Oct were arrival routing - A3926 and T7STAR 60-75 nm NW of TLV, EY9702 x2 and ETD7QB onto Abu Dhabi's arrival at FL290. Called routine within 150 nm of TLV: 42% of place x heading (40% before; >= 4 in two days: 63%, too loose)) - unless the flight is already hot. Otherwise a reversal is reported only once
  the new track has held `--turn-confirm` (120 s): 4 of the 5 overnight alerts on 6 Oct 2026 were an
  S-turn (6H254, 148 -> 76 -> 175 deg, vectoring) and holding / delay orbits of three TLV arrivals at
  02:01-02:06 (BBG251 flew one 360). Dropped: turning back near the old course (also compared with
  4 min ago, and with the pre-manoeuvre course for 10 min after a drop) and >= 300 deg one way
  (circling). Circling is never a reversal, also when hot. OFF_COURSE / TURNING_BACK wait while a
  turn is pending and skip circling (the outbound half of an orbit flies away from TLV), unless hot.
  Cost: a real reversal on a flight that has not alerted yet is reported ~2 min later.
  Within `TURN_LOOP_NM` (150) of its own destination (`near_destination`: our airport for an arrival, a departure's, the
  learned end of a route) the new track must hold `TURN_LOOP_S` (6 min), and OFF_COURSE / TURNING_BACK wait with it (6 Dec
  2026, the owner: wait and see whether it turns into a loop): 18 course reversals on Telegram that evening, mostly TLV arrivals
  40-90 nm NW turning onto a hold's outbound leg, most with an OFF_COURSE beside them; LX252 flew ~5 min outbound at FL230 89 nm
  out. Not elsewhere: AA77, UA93 and QX2059 would turn back 4 min later. Cost: a real reversal or turn-away near the flight's
  destination, not hot, is reported ~4 min later; an outbound leg longer than 6 min still alerts.
  Nor below FL250 within `OWN_TURN_NM` (50) of the flight's own origin / destination far away (`own_airport_near`: board,
  route data; 19 Oct 2026: ELY552 out of Sofia, ELY386 / ISR362 out of Rome, ELY318 out of Heathrow, SWR5MP into Zurich,
  WMT3PH into Milan; 35 nm until 31 Oct 2026: THY6DW onto Istanbul's arrival 35.4 nm out. Not our airport: the region's
  radius stays. Squawk replay: AA1009's turn back to Chicago is now routine when watched from elsewhere, still alerted from ORD),
  nor within 35 nm of where it took off in this leg (`Track.takeoff_pos`; ISR178 out of Budapest, above),
  nor, for a flight seen taking off at its own origin far away (`takeoff_pos` within 35 nm of it), climbing within `CLIMB_OUT_S`
  (+ the 2 min hold) of take-off at any height, when the held new track is > 90 deg from the way back (judged when reported; 20 Nov
  2026, the owner's choice): UA167 (EWR -> TLV) 176 -> 93 deg from 23,000 ft, reported at FL255 ~55 nm SE of Newark. Cost: a real
  reversal there that does not head back is only logged while it climbs,
  nor, for a flight with no board row nor route, descending (<= -500 ft/min) within 40 nm of any airport of the
  standing data (`airfield_near`; 30 Oct 2026, the owner's choice: RJ872, E290 `DEP?`, onto Sabiha Gokcen's arrival at
  FL168 26 nm out; cost: a real reversal descending near any airport on such a flight is only logged),
  nor, for such a flight, 1,000 ft lower by the time the turn is reported than at its start (level when it began; 20 Nov 2026, the
  owner's choice): TVF35KJ (B738) 255 -> 330 deg from 12,000 ft to 10,600 ft ~21 nm SE of Lyon onto its arrival. Cost: a real
  reversal of such a flight that starts descending within 2 min near an airport is only logged,
  nor, for such a flight, climbing (>= 500 ft/min) at any height within `CLIMB_OUT_S` (20 min) of leaving Amman (`Track.amm_dep`; 7 Nov 2026
  nightly review: RJA874, A20N, 221 -> 348 deg at FL295 over the Negev 11 min out of Amman, its way west over Israel; cost: a real
  reversal on such a departure while it still climbs is only logged).
  Nor, for such a flight seen taking off from our airport (`rose_home`), climbing within `CLIMB_OUT_S` (+ the 2 min hold) of take-off,
  when the held new track is > 90 deg from the way back to us (judged when reported; 8 Nov 2026 nightly review): WZZ46KE (A21N, Wizz's
  alphanumeric callsign, no route) 13 min out of TLV turned 295 -> 18 deg at FL285 65 nm NW onto its way north. Cost: a real reversal of
  such a departure that does not head back toward TLV is only logged while it still climbs.
  The same out of any non-Israeli airport of `REGION_AIRPORTS` (`Track.region_dep`: on the ground within 5 nm, or first heard
  climbing below 8,000 ft within 15 nm), within `CLIMB_OUT_S`, not descending (it levels off in the turn), the new track > 90 deg
  from the way back (judged when the turn starts; 10 Nov 2026 nightly review): PER002 (SU-CBY, CRJ9, no route) 15 min out of
  Beirut, 276 -> 204 deg at FL290 114 nm NW of TLV onto its way to Egypt. Cost: a real reversal of such a departure that does
  not head back is only logged for 20 min after take-off.
  A flight with no flight ID (callsign blank or `@@@@@@@@`), no board row nor route, sends one COURSE_CHANGE in `QUIET_FALL_S`
  (2 h), hot or not, unless in an emergency (16 Nov 2026 nightly review): 9XR-WR (B738, squawk 1104) climbed to FL410 and down
  to FL160 in patterns over southern Jordan for an hour, then landed at Amman (probably a check flight): 5 reversals on Telegram.
  Cost: a second real reversal of such a flight within 2 h is only logged (the follow-up still lists it).
  `routine_turn_place` judges these when the turn starts; when it is reported, 2 min later, the destination is judged
  again (ETD238, OMAA-VOBL, began its approach turn at Bangalore just over 35 nm out and was reported at 17 nm, 22 Oct
  2026) - not the origin: AA1009 (ORD -> LAX, 6 Oct 2026) turning back to Chicago ended its turn within 35 nm of it,
  12 min before squawking 7700 (squawk replay: the only case of 354 that changed with both).
  Not reported either when the held new track points at the route's destination (`turned_to_destination`,
  `--toward-dest-tol`; MEA312 Beirut - Amman, 16 Oct 2026: east past Damascus, then 186 deg with Amman at 193).
  Not after the flight was seen flying its route backwards (`route_dir` -1); a route stored the wrong way round
  and not yet learned would hide a turn back to the origin.
  A board departure with no usable route data points at the board's destination (`other_end`; 30 Oct 2026 nightly
  review): LY91 TLV -> NRT flew as ELY091 (route data: ELY91) and its turn onto Narita's arrival, 82 -> 188 deg 58 nm
  N of it at FL155, went out on Telegram.
  A board arrival with no route data points at our airport the same way (2 Nov 2026 nightly review): IZ690 HAN -> TLV, 30 -> 316
  deg at FL180 climbing out 60 nm from Hanoi (`OWN_TURN_NM` 50), TLV at 296 deg, on Telegram. Route-data arrivals already had this.
  Nor a board departure's reversal that brings it within `DEST_TURN_TOL` (35 deg) of its destination and at least `DEST_TURN_GAIN` (30)
  nearer than before (`turned_nearer_destination`; 4 Nov 2026 nightly review): EY608 TLV -> AUH, 180 -> 78 deg at FL277 over Jordan with
  Abu Dhabi at 109, then 116, on Telegram. Cost: a real diversion on such a turn, with no squawk, shows only when it lands.
- **SKYDIVE_PATTERN**: a jump run (>= 2 reports <= 80 kt at >= 6,000 ft over >= 15 s, positions
  agreeing) followed within 5 min by a descent of >= 3,000 ft/min and >= 1,000 ft. 4XDAN (P750) over
  the Dead Sea, 10 Oct 2026: a lift every ~40 min (climb to ~12,000 ft, ~50 kt while jumpers exit,
  -5,600 ft/min at 150 kt, silent below ~7,000 ft), each giving VERTICAL_RATE + LOST_CONTACT. Only logged since 3 Nov 2026 (private, see above; an
  extreme on one carries `[skydiving pattern, <model>: ...; lift N]` and the record's `skydive` for 30 min).
  A jump-plane type (`JUMP_PLANES`) may run in at up to 110 kt (`SKYDIVE_RUN_KT_JUMP_PLANE`; others 80): on 17 Oct
  4XDAN ran in at 87-104 kt and its first lift went out as a plain steep descent + lost contact. A large
  aircraft (category A3-A5 or `LARGE_TYPES`, or an airline callsign with a route) flying it is alerted at priority 5 (near-stall flight at
  height, then a dive); military transports drop paratroopers and are only described.
- **HOLDING**: an airliner (airline callsign, not military) circling - >= 330 deg of turn one way
  in 12 min within 25 nm - for `--holding-minutes` (30), again after each further 30 min. Military
  aircraft and non-airline traffic orbit as their job (tankers, patrols, training) and are silent, and so is
  circling below `HOLDING_LOCAL_ALT` (10,000 ft) with no board row nor route (circuits, training: RJA017, A321
  JY-AYV, 18 Oct 2026, 4,300 ft 15 nm east of Amman 2 h after taking off there; a flight that can't land is a
  scheduled one, holding higher). Not for Air Haifa (`SCHEDULED_ONLY`; 6 Dec 2026, the owner): HFA762 (4X-IHD, AT76), no board row
  (Haifa's flights are not on TLV's board; the IAA's Haifa board is behind reCAPTCHA) nor route, circled 60 min at ~2,900 ft and was
  "training". Cost: an Air Haifa training flight circling low alerts. Nor circling that reaches its period descending below `HOLDING_LANDING_ALT`
  (3,000 ft): the approach (FR6789 "circling for 30 min ... at 275 ft" on final at Venice, squawk replay). Descending means
  its rate, or 500 ft lost in the 2 min before (9 Nov 2026 nightly review): ETD5SM held over Jerusalem at 9,850 ft and at its
  30-min mark was level at 2,475 ft intercepting the glide slope 11 nm from TLV - on Telegram. Cost: none expected; a hold
  that steps down below 3,000 ft at the mark is not reported then (the next period is).
- **SHARP_TURN**: implied bank angle from the turn rate and speed >= `--max-bank` (35 deg),
  everywhere including near airports. Airliners stay below ~25-30; FZ1073's U-turn was a
  normal-rate turn (~25 deg), which is why reversals and sharpness are separate alerts.
  Positions must agree with the speeds, so GNSS glitches don't count as turns, and the speed must be one the
  climb / descent angle would trust (`trusted_gs`). A light aircraft (not large, not military) faster than
  `SMALL_MAX_KT` (600) over the ground has a bad speed: HEZ652, a Hawker 800, "134 -> 50 deg in 30 s at 728 kt
  (~62 deg bank)" at FL190 in GPS jamming (22 Oct 2026; the same aircraft had a corrupted velocity on 6 Oct).
  The positions must back the new speed itself, not only the average of both ends (the bank uses it): IZ98, an A321 at
  FL123 at the onset of GPS jamming, reported 300 then "675 kt" while its positions moved at ~320: "~53 deg bank" (25 Oct 2026).
  The turn rate is the lower of the reported tracks' and the positions' (`Track.path_into`: the course between two positions,
  at the time halfway; 27 Oct 2026, the owner's choice): 4 of 4 SHARP_TURNs on Telegram on 26 Oct were routine turns, LY316
  (B789, FL146) "7 -> 116 deg in 28 s (~48 deg)" and VPCMV (GLEX) out of Amman "39 deg", 23-30 deg in ADS-B Exchange's traces.
  Squawk replay: AZG5512's two SHARP_TURNs (35, 38 deg) in its hold before diverting are gone; its other alerts stay.
  A business-jet type (`BIZJET_TYPES`: GLF*, GLEX, CL*, H25B, FA*X ...; their wake category may be A3) faster than
  `BIZJET_MAX_KT` (560) over the ground has a bad speed too (29 Oct 2026, the owner's choice - by type, not size): 679, a
  military GLF5 (cruise ~510 kt TAS), "343 -> 305 deg in 28 s at 599 kt (~37 deg bank)" at FL370, no report back on its
  old course for the 40 s hold below to catch.
  A turboprop type (`TURBOPROP_TYPES`: ATR, Dash 8, Saab 340 ...) faster than `TURBOPROP_MAX_KT` (450) over the ground has a bad speed
  too (12 Nov 2026 nightly review): HFA951 (4X-IHB, AT76) "291 -> 336 deg in 29 s at 620 kt (~41 deg bank)" at 7,725 ft in GPS jamming /
  spoofing off Haifa. Cost: none expected (an ATR cruises at ~275 kt TAS; 450 leaves ~170 kt of tailwind).
  A SHARP_TURN makes no flight hot (see Hot flights).
  A turning aircraft draws an arc; a velocity / position glitch zig-zags back. So a SHARP_TURN waits `TURN_HOLD_S` (40 s)
  for a report - trusted or not - back on its old course (30 deg) where it would have been without the turn (1.5 nm, or
  10% of the way): then it was a glitch and is only logged; sent at the first trusted report after that, or after
  `TURN_HOLD_MAX_S` (120 s) unheard (`Track.turn_held`, `settle_turn`; 28 Oct 2026, the owner: "were the aircraft to turn we
  would have seen a circle"). 4X-CZF (H25B, FL240, 27 Oct 2026) flew straight on 349 deg at 388 kt and reported 58 deg at
  551 kt for 22 s, its positions running off ENE, then 349 again on its line: "~48 deg bank" on Telegram (the monitor then
  dropped its true positions as NIC 0 out of reach of the fake ones). Not aircraft size: the same speed ceiling would not
  catch it. Turns measured from a glitch's reports are skipped (its way back). Replayed from ADS-B Exchange's traces, the
  43 live SHARP_TURNs of 6-27 Oct: only that one changes. Cost: a SHARP_TURN is sent ~40 s later.
- **OFF_COURSE / TURNING_BACK**: long before landing, an arrival > 60 nm out flying >= 100 deg
  away from TLV for 150 s while the distance opens, or a departure flying back toward TLV
  (within 60 deg) while closing. OFF_COURSE also covers any flight with a plausible route
  flying away from its (learned-direction) destination; without the direction and corridor
  checks this gave 20 false alarms on Beirut departures in the replay. Route bends (Gulf flights via Saudi Arabia and Jordan) stayed
  below 65 deg in the replay; FZ1073 reached 165 deg. A route-based OFF_COURSE is not raised while the flight descends
  (<= -500 ft/min, below FL300) toward a regional airport <= 150 nm ahead (`descending_toward`): THY6264, listed LTBA-WSSS,
  flew Istanbul - Amman on 14 Oct 2026 and alerted at FL254 descending, 90 nm from Amman.
  An aircraft seen taking off from our airport in this leg (`Track.rose_home`, kept across a callsign change in the
  air) is not an arrival, whatever the board or route data say of its callsign (`Monitor.arriving`; classified `DEP?`):
  4X-AGY landed at TLV as AIZ804, became AIZ802 (route LLER-LLBG) on the ground and flew to Ramon over the Dead Sea
  with it, "TLV arrival ... 151 deg away from TLV" (20 Oct 2026; AIZ807 26 min later). Then, as AIZ807, it went
  silent at 12,900 ft 37 nm from Ramon (LOST_CONTACT): a departure silent while descending below 15,000 ft within
  50 nm of its destination is logged as probably landing there.
  Nor for an over-flight (classified `OVR`: no board row, a route not through our airport) flying away from both ends
  of its route (> 90 deg from the origin too, opening): the route is another flight's. RJA6501 (E290, OJAQ-LOWL, learned
  "bound for OJAQ") flew SE into Saudi Arabia at FL350, OFF_COURSE on Telegram (29 Oct 2026; the owner's choice). A turn
  back heads for the origin (FZ1073) and still alerts.
  Nor, while it is not yet where its descent would begin (3 nm a 1,000 ft + 10), an over-flight pointing at a non-Israeli
  airport of the region <= 200 nm ahead, not within 30 nm of its route's ends, not hot, no emergency (`heading_for_region`;
  10 Nov 2026 nightly review): BAW4TH (A20N, listed EGLL-HECA, BA's London - Amman) turned NE at Aqaba at FL370, OFF_COURSE
  "104 deg away" 135 nm from Amman, 2 min before its descent (then `descending_toward`). Level on past that point it alerts.
  Cost: a real turn back at cruise that happens to point at a regional airport alerts up to a few minutes later.
  Nor an arrival below `STOP_APPROACH_ALT` (10,000 ft) within `STOP_APPROACH_NM` (30) of an airfield, on its way and in time for a stop
  there (`approaching_stop`, `stop_in_time`, as `early_stop`; not when hot; 4 Nov 2026 nightly review): IB1873 MAD -> TLV 15 nm from Athens
  at 5,275 ft heading 337 deg, "637 nm out and opening", 7 min before its nightly stop, on Telegram. Needs the local checkout's airports.
  Cost: a real diversion low on the way shows as a DIVERSION at its board time (`check_stops`), not as OFF_COURSE first.
  Coming down (rate <= -500 ft/min, or 1,000 ft lost in 2 min) this holds below `STOP_DESCENT_ALT` (FL250), and such a turn is not
  a COURSE_CHANGE either (`routine_turn_place`; 15 Nov 2026 nightly review): IB1873 turned 114 -> 31 -> 243 deg onto Athens's arrival
  at 16,025 ft ~50 nm out, 3 h before its board time: a course reversal and OFF_COURSE on Telegram. Cost: a real reversal of an
  arrival descending near an airfield on its way, in time for a stop, with no squawk, shows only at its board time.
  Nor a board arrival heading (within `TAG_STOP_TOL`, 30 deg) for the route data's origin when that differs from the board's and its leg
  ends at our airport - the tag stop `planned_stop` already knows (`tag_stop_ahead`; not hot, no emergency; 7 Nov 2026 nightly review):
  IZ902 VAR -> TLV, AIZ902 LBSF-LLBG, left Varna westbound for Sofia, "121 deg away from TLV, 781 nm out". Cost: an arrival that turns
  back toward such a stop is not OFF_COURSE.
  Nor a route-based OFF_COURSE at a stop on the route's way (`route_stop_here`; not hot, no emergency; 20 Nov 2026, the owner's
  choice): coming down (rate <= -500 ft/min or 1,000 ft lost in 2 min) below FL250 within 35 nm of a regional airport on the way
  between the route's ends (`TAG_DETOUR`) - QTR79R, listed EGLL-OTHH, flies Doha -> Amman, on its downwind SE of Amman at FL216
  "bound for EGLL ... 108 deg away", hot, and its turn onto final a course reversal (17 Nov); or heading (within `TAG_STOP_TOL`) for
  a stop the route lists, nearer than its far end - UAE17K (OMDB-LCLK-LMML) at FL320 105 nm S of Larnaca, "bound for LMML ... 121
  deg away" (18 Nov). Cost: a real turn-away descending near such an airport, or a turn back that points at a listed stop, is not
  OFF_COURSE.
  The route's direction is not learned in the departure routing out of an airport that is not one of its ends (within
  `--off-course-min-dist` of `takeoff_pos`, or `CLIMB_OUT_S` after leaving Amman, `amm_dep`; 9 Nov 2026 nightly review): QTR79G, listed
  EGLL-OTHH, left Amman (it had come down there as QTR79R) westbound, learned "bound for EGLL" climbing through FL110 and turned SE for
  Doha: OFF_COURSE "148 deg away from it" twice on Telegram. Cost: a turn back during that climb-out is not a route-based OFF_COURSE.
  Nor within `CLIMB_OUT_S` of leaving any non-Israeli airport of the region (`region_dep`; 13 Nov 2026 nightly review): QTR9L, listed
  LSZH-OTHH, is Beirut - Doha; out of Beirut westbound it learned "bound for LSZH", OFF_COURSE "164 deg away" twice on Telegram.
  Nor backwards (closing on the listed origin) while a stop the route lists is nearer than that origin (`nearer_stop`; 25 Nov 2026,
  the owner): LH8290 (GEC8290, EDDF-LLBG-HECA) left TLV westbound for Cairo and learned "bound for EDDF", OFF_COURSE 171 nm W of
  TLV; UAE110 (LMML-LCLK-OMDB) Larnaca -> Dubai learned "bound for LMML", 3 OFF_COURSE (22 Nov). Each learned direction is logged
  ("learned its route ..."). Cost: a route stored backwards with stops is learned only once past halfway from its stop.
  Neither within `--off-course-min-dist` of the far end (route data: an arrival's origin, a departure's
  destination): climbing out "away from" the destination and approach turns "back" (squawk replay: TO4755 out of
  Barcelona, AA2045 on approach to SFO "heading back to PHL, 2175 nm out").
  Nor TURNING_BACK for a departure that has flown `NEAR_DEST_SHARE` (90%) of the way and is within `NEAR_DEST_NM` (100) of its
  destination, no emergency (13 Nov 2026, the owner's choice): ENT369 (SP-ENG, TLV -> KTW) holding at FL240 ~67 nm E of Katowice,
  its inbound leg "heading back to TLV, 1,248 nm out and closing"; hot from it, two hold turns went out as course reversals.
  Cost: a real turn back to TLV from near the destination (rare: it would land nearby, a DIVERSION) is not TURNING_BACK.
- **TOWARD_ISRAEL**: the hijack scenario of a flight *not* bound for Israel turned toward it.
  Military aircraft (readsb dbFlags) are exempt: on 6 Oct 29 of 33 alerts were USAF KC-135
  tankers, a military Gulfstream (IRON) and a Canadian C-130 operating over Israel for hours.
  Above 8000 ft, a turn of >= 45 deg after which Israeli airspace (rough polygon) is <= 12 min
  ahead on two samples in a row, from a track that did not point there; or about to enter it
  within 3 min without looking like an arrival. Israel traffic is exempt: board/route-DB
  TLV traffic, 4X- registrations, Israeli airline callsigns, aircraft seen low at an Israeli
  airport, low traffic near one, a route through an Israeli airport. Also exempt: descending
  into its own non-Israeli airport, pointing (within 25 deg) at its own route destination or
  origin beyond Israel, and learned route corners. The main false-alarm risk is TLV arrivals
  not recognised as such (Wizz-style callsigns, private jets): they fly straight in, so the
  turn requirement keeps them quiet; route data now recognises most of them. Jordan is ~40 nm from the border, so a looser rule (30 min,
  30 deg) flagged 12 routine Amman/Damascus movements in the replay.
  Amman's own traffic over Israel is exempt (`amman_traffic`, 13 Oct 2026: Royal Jordanian crosses at
  31.8-32.1 N daily, 5 alerts in each of two runs): inbound from the west pointing at Amman, on approach from
  the east (<= 60 nm, low or descending), or climbing out in the 20 min after being on the ground there /
  first heard low and climbing. Not either: a turn toward Israel by an aircraft with no route that has stayed
  within 40 nm of Amman below 15,000 ft for 20 min (`around_amman`; RJA017 above), though about to enter still
  is. Kept on the owner's wish: a flight from the east flying on past Amman, and
  anything else about to cross. The surroundings of Eilat (`EILAT_ALLOW_NM`, 50 km = 27 nm) are not counted
  (`over_israel`): the airways over Taba / Aqaba pass a few km south and a straight line from them clipped the
  tip (5 alerts, none entered). 25 km at first; widened because NMA445 from Jordan toward Sinai pointed 14-27 nm
  north of Eilat. The owner may drop this alert kind altogether.
- **Hot flights**: any alert makes a flight followed, and any anomaly except a lone LOST_CONTACT makes it hot
  (silence alone is mostly a coverage gap and asking for a silent aircraft every cycle finds nothing; it is hot
  when another anomaly came within `--hot-minutes`; 11 Oct 2026. Refusals do not come from this: in the run of
  10-11 Oct each hour had ~120 answered and ~240 refused local polls whatever the alerts - the 10 s poll against
  ~2 req/min allowed; the status line now counts hot flights and those followed only for lost contact).
  A kind Telegram skips (`--telegram-skip`) makes no flight hot, nor counts as the other anomaly of a lost contact (26 Oct
  2026, the owner's choice): RJ302, holding near Ovda / Aqaba after a logged TOWARD_ISRAEL, sent each leg of the hold as a
  course reversal, 5 messages; N720LE a 74 deg turn. Squawk replay: UA915's ocean coverage gaps after a POSITION_JUMP no
  longer alert. Nor does a SHARP_TURN (27 Oct 2026): VPCMV's departure turn out of Amman and LY316's turn toward TLV then
  went out as course reversals too.
  Hot lasts `--hot-minutes` (20): queried
  every cycle instead of every `--follow-interval`, every anomaly reported (no terminal or
  route-corner exemptions), and two different anomalies within that time are sent at
  priority 5 with `[also: ...]`.
- **Position-only tracks** (`Track.position_only`: no speed nor track of its own for 10 min - MLAT): no
  POSITION_JUMP and no LOST_CONTACT (unless hot or falling), only logged. On 14 Oct 2026 an Israeli military
  GLF5 ("676", callsign "@@@@@@@@") at FL350 and Jordanian military trainers (hex 7434xx, callsigns "BK", "DE",
  "0") over the Jordan valley jumped 10-56 nm and dropped out: 59 of 63 POSITION_JUMPs, 46 of 82 LOST_CONTACTs.
  Nor a DIVERSION for going silent low near another airport (28 Oct 2026 nightly review): IZ598 HKT -> TLV (D-AUSC,
  A343, positions only) went silent at 10,225 ft over Amman, 47 nm from TLV, "probably landing at ADJ", and landed at
  TLV 10 min later. Cost: a real diversion of a position-only arrival is only logged.
- **Speeds and places**: SHARP_TURN ignores speeds above `--max-gap-speed` (THY6219 "843 kt"). TOWARD_ISRAEL skips aircraft below 10,000 ft
  within 15 nm of a non-Israeli airport (DNA541 turning onto its approach at Damascus, route unknown).
- **POSITION_JUMP**: implausible speed between consecutive positions **within 120 s**
  (`--max-speed` 1200 kt, loose because of position noise). After a longer gap the plane may
  just have moved while unheard, so only an impossible *average* counts: reappearing farther than
  `--max-gap-speed` (750 kt; airliner ground-speed record ~700) allows. Also one position off the
  track and the next back on it (A -> B -> C needs > 750 kt, A -> C does not; >= 5 nm off).
  Military aircraft (readsb dbFlags) keep 1200 kt for both. Seen live: THY1KG 5 Oct 2026
  reappeared 94 nm after 408 s (833 kt) then three MLAT jumps of ~90 nm; LY5134 6 Oct reappeared
  139 nm away after 3.4 min. The FZ1073 replay gave no new alerts with these rules. The Eastern
  Mediterranean has heavy GNSS jamming and spoofing, which causes jumps, fake turns and position
  dropouts.
- **GPS_SPOOFING**: only physically impossible reports count as fake: a fixed-wing aircraft (not
  rotorcraft / balloon / light / military, which can hover) at >= 5,000 ft under 50 kt over the
  ground while its reported (barometric, air-data) vertical rate is under 6,000 ft/min
  (`SPOOF_MAX_RATE`; a stall or spin falls 10,000+ ft/min and stays fully checked). Such a report
  never enters the track. Reports within 2 km of each other form an episode labelled by its start,
  `spoof-YYYYMMDDTHHMMZ`; a second aircraft confirms it (one alert), 15 min without fake reports
  ends it (one summary alert). Position-based alerts (`SPOOF_KINDS`: jumps, turns, off-course,
  toward Israel, lost contact, holding) on a flight in an episode, for 30 min after its last fake
  report, and jumps landing within 100 nm of an active spoofing point, are logged under the label
  instead of alerted - unless the flight is hot from an alert that does not rest on GPS (emergency
  squawk, vertical rate, diversion). Squawk and barometric altitude are never suppressed. Every
  alert record carries `spoof` (the label) when the flight was in an episode.
  6 Oct 2026, 15:42-17:25 IDT: three bursts (~12 min each, ~30 min apart) placed 43 aircraft at
  31.717 N 35.999 E (Amman airport) at cruise with ~0.7 kt, track 0; ~190 of that day's 562 alerts.
  Replaying those 43 aircraft together: 171 alerts -> 71 (6 of them the episodes). Left: lost
  contact at each burst's onset (aircraft go silent ~1 min before showing up frozen, before a
  second aircraft confirms the point) and their "restored" follow-ups.
  Barometric altitude (`alt_baro`, `baro_rate`) comes from the aircraft's air data and survives
  GPS spoofing. GPS altitude (`alt_geom`) differs from it by hundreds of feet (weather; 4XDAN +500-600
  ft on 10 Oct 2026), so a report with only `alt_geom` is converted with that aircraft's last offset
  (`Track.geo_offset`); readsb traces do the same swap (flag 8), and `plot_alert.py` converts them too
  and draws altitude steps that the aircraft's own vertical rate does not back as a data glitch; lat/lon, ground speed and track are GNSS. **MLAT** positions (ground receivers'
  timing; the feed's `type: mlat` / `mlat: [fields]`) are independent of the aircraft's GPS: never
  judged spoofed, and their gs / track are dropped unless MLAT computed them too (MLAT records
  often carry the aircraft's spoofed 0.7 kt / 0 deg). For a flight in an episode, a GPS report
  farther from its latest MLAT fix (<= 3 min) than it could have flown is fake - unless that fix is itself out of reach
  of the report before it (`off_mlat`; 6 Nov 2026 nightly review): BDK27 (5 Nov) at FL199 55 nm W of TLV, one report "under
  50 kt" (an episode of its own), then one MLAT fix 1 nm from TLV (42.7 nm in 129 s); its true GPS reports were dropped for
  3 min and its 7700 / 7600 went out "1 nm NW of TLV". Cost: a fake GPS track that moves at a believable speed is taken
  when the only MLAT fix near it arrived as a jump (MLAT's zig-zags near TLV). Measured 6 Oct:
  MLAT vs clean GPS median 0.2 km (78% within 1 km); while GPS was spoofed MLAT followed the real
  path (AEE925 climbing out of TLV), but MLAT zig-zags up to ~20 km low near TLV (poor geometry),
  and the feed gives one position per aircraft (GPS preferred), so MLAT appears only intermittently.
  `tools/plot_alert.py --sources` draws both.
- **GPS_DEGRADED / NIC**: `nic` is the aircraft's own position integrity (0 = it does not trust
  its position: GPS jammed, then it flies on inertial and positions stay roughly right, or a spoof
  it noticed - AEE925: NIC 0 / NACp 0 / SIL 0 on every fake position, 8 again a minute after).
  A NIC-0 report is used only if reachable from the last trusted position (3 nm + 650 kt), else
  dropped without a jump alert. The reach grows with time, so a report that continues the dropped ones
  (reachable from the last of them, `Track.nic_bad`) is dropped too: ISR972's fake place 73 nm away came
  within reach after 3 min and its silence there was a DIVERSION (12 Oct 2026). So is a report with NIC > 0 that continues
  them (within 300 s, in reach of the last dropped one) while out of reach of the last trusted position (25 Nov 2026, the owner):
  J221 (GYD -> TLV) had six NIC-0 positions dropped, then one at the same fake place with NIC > 0 entered the track, and its
  silence there on final into TLV was "Probably landing at BEY" (23 Nov). Healthy NIC proves nothing: on 6 Oct 61% of the reports frozen
  at the Amman point said NIC 8 (only 34% NIC 0), and 5.5% of ordinary reports were NIC 0. Drops
  to NIC 0 by 3+ aircraft within 2 min and 100 nm = one alert labelled `gps-YYYYMMDDTHHMMZ`
  (labels get -2, -3 when episodes start the same minute) and one when it ends (15 min without
  NIC 0). Joint replay of the 43 spoofed aircraft: 38 alerts without NIC -> 36 with it (jumps
  13 -> 8); the second burst's GPS_DEGRADED came 2 min before its spoofing was confirmed. An
  MLAT position on an ADS-B aircraft also means its GPS report was rejected (low NIC), but no
  MLAT means nothing (most fake reports kept NIC 8; MLAT needs receiver coverage).
- **MASS_SILENCE / lost-contact wait**: a loss waits `--lost-confirm` (60 s) after `--lost-after`;
  heard again = nothing; 3+ aircraft silent within 2 min of each other = one alert labelled
  `silence-YYYYMMDDTHHMMZ` (reception, jamming, spoofing onset: on 6 Oct aircraft went silent ~1 min
  before showing up frozen). Hot flights are not delayed. The owner accepted the minute's delay.
  Joint replay of the 43 spoofed aircraft: 171 alerts -> 38 (9 of them episode / silence alerts).
- Conditions that persist (`PERSISTING`: TOWARD_ISRAEL, OFF_COURSE, TURNING_BACK) repeat every
  `--repeat-minutes` (30), not every `--cooldown` (5 min); a clearly worse reading still escalates.
  (One tanker over Israel for 75 min gave 15 alerts.) The FZ1073 replay now has one OFF_COURSE.
- Cooldowns and link dates use the **data timestamp**, not wall-clock time.
- Any flight that alerts becomes **followed**, so its fate stays visible - until its flight is over: a landing
  (seen, or missed: `end_leg`) or a new callsign on the ground ends the following unless the flight is hot
  (`Monitor.unfollow`); the board or the route data follow its next leg again if it is ours. Before, nothing ended it
  but 3 h of silence: A6-AEO flew EY596 TLV -> AUH, then ETD238 to Bangalore still followed, and its approach turn
  there was a "course reversal 2,594 nm E of TLV" (22 Oct 2026); 156 aircraft were followed that afternoon.
  Nor does an aircraft followed only for a lost contact (its alerts LOST_CONTACT / CONTACT_RESTORED, not ours by board or
  route) stay followed once heard again outside `--radius`: QR1436 (no route), lost over Sinai, made a "course reversal
  979 nm E of TLV" on approach to Doha 2 h later, NJE417A another at Rotterdam (25 Oct 2026).
- **Restarts** keep each aircraft's leg (`--state`, `STATE_FIELDS`; monitor.sh: `flight_watch_state.json`, git-ignored):
  written at exit and every `STATE_SAVE_S` (10 min), aircraft heard within `STATE_MAX_AGE_S` (3 h), read at start as lost
  (silent through the restart: not alerted). The owner chose this small, overwritten file (25 Oct 2026): the restart of 24
  Oct 21:45 IDT lost KL463's take-off from its stop at Bucharest (its departure turn a "course reversal") and where BZ131
  came from (its landing at Rome, its origin, a DIVERSION). Also: on the ground, then airborne within `TAKEOFF_POS_NM` (40)
  after a gap of any length, sets `takeoff_pos` (its departure routing) but not `takeoff` (when is unknown).

## Links in alerts (no local storage)

`map` (our `docs/flight_map.html?hex=<hex>&f=<flight>&d=<A|D>&t=<alert time>` on GitHub Pages, `--viewer-url`; first
link in posts, which then leave out Live; with `t` the page shows the flight of the alert whenever it is opened, see Flight pages;
`a=KIND~<s after t>.KIND~..`: this alert and the flight's earlier ones of the last 12 h, `Track.sent`, `map_alerts` - 17 Oct 2026, the owner
wanted every alert on the map, not just the one marker at `t`), `fr24_flight` (`/data/flights/fz1073`, flight number from the board or callsign → IATA),
`fr24_aircraft` (by registration), `live_adsbx` / `live`, `replay_adsbx` / `replay`
(`?icao=<hex>&showTrace=<UTC date>&timestamp=<alert time>`: that day's whole track with the aircraft
placed at the alert; a live link opened later shows whatever the aircraft flies then). ADS-B Exchange replays proved more reliable for older
days than airplanes.live, which showed "No data". Tapping an ntfy notification opens live ADSBx.
Telegram gets the post's wording as HTML (`Notifier.telegram_text`), without `--telegram-skip` kinds
(LOST_CONTACT, CONTACT_RESTORED, POSITION_JUMP: 355 of 429 alerts in the run of 10-11 Oct 2026; GPS_DEGRADED) unless
the message's `[also: ...]` names another kind - not one resting on positions (`SPOOF_KINDS`; 25 Oct 2026, GPS jamming:
N143's position jump and LY844's lost contact went out after a course change); 83 of the 429 would have been sent. Jamming / spoofing is daily here:
NIC 0 is the aircraft saying it does not trust its GPS, while it flies on inertial and its track looks normal (16 Oct
2026: an episode near Amman went out as a start and an end with nothing to see on the map). So GPS_DEGRADED is skipped,
and GPS_SPOOFING sends one start in `TG_SPOOF_S` (6 h) and never an end; all stay in the files. MASS_SILENCE is
skipped too (18 Oct 2026: 9 of 66 messages, nothing to see on a map, mostly while the API refused our polls), and
TOWARD_ISRAEL (19 Oct 2026, the owner's wish; still checked, logged and in the files).
`--telegram-to chat|channel` picks `TELEGRAM_CHAT_ID` (default) or `TELEGRAM_CHANNEL_ID` (the public, read-only
channel); `monitor.sh` sets it from `SENDTO` (channel).
A send that fails to connect is tried once more after `TG_RETRY_S` (3 s; N143's follow-up was lost to a connection
reset, 25 Oct 2026); the token is never logged. Each message is also appended to `--telegram-posts` (`posts_telegram.jsonl`, with `sent`), apart from `posts.jsonl`. **Threads** (20 Oct 2026, IZ992 JFK -> TLV, 7700: three
messages in two minutes, each map showing only the track flown by then; the owner: post early, then integrate): a flight's
later messages reply to its first (`Notifier.tg_threads`, rebuilt from `--telegram-posts` at start: `message_id`, `reply_to`),
and `Monitor.telegram_followups` sends one reply, `FOLLOW_UP`, when the flight has ended (3 Nov 2026, the owner: it used to go 45 min after the last message, "flying at FL389" with a partial map): on the ground, silent `TG_FOLLOWUP_S` (45 min; gaps at cruise last 20-40), or at the latest `TG_FOLLOWUP_MAX_S` (16 h) after its last message - for a flight with 2+ messages or an emergency / diversion / return: where it ended (or is), its alerts with times,
and the map of the whole flight (`t` = its last report). None after a landing alert (DIVERSION / RETURNED raised on the ground): LY353 TLV -> MUC landed at Athens on 21 Oct 2026, and the follow-up 2 min later repeated it. A thread closed that way, or forgotten, is recorded (`THREAD_END` in `--telegram-posts`, `sent` false), or a restart reopens it (`past_threads`): UX1301 turned back and landed at Madrid (DIVERSION, 3 Nov 2026), and the restart 6 h later sent its update from the next leg, in the air, with that leg's map.
The update names the route its thread's first message named (`tg_threads[..]["route"]`; 7 Nov 2026 nightly review): after a landing the
leg is flown and the board row dropped, and LH697 TLV -> FRA, landed at Athens, read "LH697 Arbil -> Frankfurt" from the route data's
DLH697 ORER-EDDF. A thread rebuilt at a restart has none and reads the route as before.
**The picture** (`--telegram-images`, set in monitor.sh; `tools/flight_image.py`, Pillow, 3 Nov 2026, the owner: a record that does not depend on a site's history): the update is a photo with its text as caption, the flight's whole leg, coloured by altitude with a colour key, alerts marked, an altitude strip in km; stretches unheard > 2 min dashed. A gap ends the flight (the map's `FB.legs` alike) only when it was slow and long enough to come down, stop 10 min and climb back at 2,000 ft/min (`FB.stopped`, `flight_image.stopped`; BDK27, 5 Nov 2026: unheard 15 min between 18,000 and 10,625 ft cut its flight in three, so its picture showed 20 min and its map left out its 7700 / 7600). A position out of reach of the last good one (3 nm + 750 kt; a run lasting over 10 min is where it went) is drawn orange ("bad position", the map's position jump) and left out of the picture's extent and the map's first view (`flight_image.off_track`, `FB.offTrack`, a node test keeps them alike; 9 Nov 2026: LY859 TLV -> FRA, 30 s at Lima, Peru, between two reports over Romania, zoomed both out to half the globe, and in the picture the line looked like a track). An emergency squawk is listed with its code (`sent_kind`: `a=EMERGENCY_7700`, "emergency 7700, radio failure 7600" in the update). A close-up in a corner when the alerts' part of the flight (`region_of_interest`: 10 min around them; of several groups, the one with an emergency, else the most alerts) is under a quarter of the map's width and height (the owner: on a long flight the region of interest cannot be seen; FZ1073's dive and turn, BAW4LV's emergency on an 8.9 h flight); the corner hiding the least of the track. After a landing alert, the picture alone. On a thread of its own, not through `Http` (two trace requests to adsb.lol: full + recent; 0.5 s to draw); no picture, for any reason: the text alone. Only adsb.lol's track, ODbL, credited: ADS-B Exchange sells its data. The map is Natural Earth (public domain; `tools/basemap.json.gz`, 730 KB, `tools/make_basemap.py`), no tiles: Esri's static-map terms do not speak of automated pictures in a public channel and its service says tiles may not be exported; OpenStreetMap's tile policy is for people viewing a map. The owner asked about a data file with it (xlsx) and left it out for now. The same squawk alerted within 3 h is not alerted again (AeroSignals'
post, then our feed's 7700), and an AeroSignals EMERGENCY on an aircraft last heard before the post is placed at the post's time.

**The feeds' squawk search** (`Monitor.squawk_search`, 3 Nov 2026, the owner: not to rest on one Bluesky account): `/v2/sqk/<code>` for
7700, 7600, 7500 every `--squawk-interval` (60 s; 3 requests, LOW priority; each code has its own due time, 20 s after no answer, as the budget refuses LOW requests that come together), adsb.fi first, adsb.lol only when it does not answer (adsb.lol's budget is
the local poll's; `--squawk-providers`). A flight of ours - followed, on the board, routed through an Israeli airport, or inside `--radius` (`squawk_ours`; 7 Nov 2026: 4XDAV, a C172 squawking 7700 21 nm E of TLV on 5 Nov, was missing from adsb.lol's local answer and logged "not ours") - joins the poll's batches and
`check_emergency` alerts it (`aero_alerts` and it do not alert the same code twice); others are only logged, once per 3 h (`squawk elsewhere:`, to compare with
AeroSignals). No real emergency could be tested through it: 0 aircraft on the three codes when tried. An answer's aircraft not sending the code asked are dropped, and every `SQUAWK_LIVE_S` (10 min) code 2000 is asked for: an empty
search is also what a broken filter looks like (`log.error` once, the idea from github.com/guspzanetti/flight-alerts). Looked at and left out, the owner's choice: OARC's log
(adsb.oarc.uk/emergencies/emergencies.json; 11 Jul - 2 Nov 2026: 510 entries, 58 of AeroSignals' 230 posts, 0 of the 4 TLV squawks in that time). Nothing else on GitHub offers more than these endpoints.

**AeroSignals as a second source of squawks** (19 Oct 2026, the owner: "so we won't miss a squawk"). OS82 TLV -> VIE squawked
7700 on 18 Oct over Bulgaria and diverted to Sofia while adsb.lol refused nearly every poll: nothing alerted. The monitor reads
the bot's posts (`Monitor.aerosignals`, `--aerosignals-interval` 120 s, LOW priority, public Bluesky API; it answers 504 now and
then: logged, read again next time). A post (`aero_case`, the template `tools/squawk_cases.py` parses) of a flight from / to
an Israeli airport (`ISRAEL_IATA`) is looked for by callsign (the board's for that flight, else airline ICAO + number, also
zero-padded: AUA082) in the remote feeds; the answers join the poll's batches, so the aircraft gets a normal track. Then
`aero_alerts`: our own EMERGENCY within 3 h -> only logged; the aircraft found -> EMERGENCY on it "reported by AeroSignals"
(map, links, Telegram as usual); not found within `AERO_FIND_S` (10 min) -> `Notifier.send_post` (log, console, Telegram with
the post and FR24, `--telegram-posts`; not in `--jsonl`, no position). Posts > `AERO_MAX_AGE_S` (3 h) old are skipped; the post
ids and EMERGENCY callsigns in the day's files are read at start (`past_aero`), so a restart does not repeat one. Tests and
replays pass `--aerosignals-interval 0`. Not announced: squawks elsewhere (the bot posts ~2 a day) and its "Update:" replies.

**Squawk Alert as a third source** (7 Nov 2026, the owner: "they can catch extra squawks if we are blocked"). The bot behind
x.com/Squawk_Alert posts the same on Mastodon (@SquawkAlert@mstdn.social; public API, no login - X itself needs a login or its paid
API): every 7700 / 7600 / 7500 it hears, ~15-20 a day, light and military aircraft too, as "SK2749 / SAS2749 / E195 (SE-RSR) has
squawked 7700" with an ADS-B Exchange link carrying the hex; no route, no outcome replies. It had 4XDAV (above) and OS82 (18 Oct, a
minute before AeroSignals), not AIZ992, BDK04, BDK27. The monitor reads it every `--squawkalert-interval` (120 s, LOW;
`Monitor.squawkalert`, `squawkalert_case`) and asks the remote feeds for each post's hex once a minute; an answer that is ours
(`squawk_ours` with its position, as the squawk search) joins the poll's batches, then `squawkalert_alerts` as `aero_alerts`: our own
EMERGENCY within 3 h -> logged; else EMERGENCY "reported by Squawk Alert" (the squawk may be over by the post: 4XDAV's 7700 at 11:10:46
UTC, the post at 11:14); not ours -> logged; not found within `AERO_FIND_S` -> the post (`send_post`) only when a callsign of it is ours
by the board or the route data. Post ids (`sa:<id>`) in the day's files are not repeated after a restart. Tests and replays pass
`--squawkalert-interval 0`. Looked at and left out: t.me/s/FlightEmergency (last post Dec 2022).

## Testing

No network access is assumed in tests: `tests/test_flight_watch.py` replaces the HTTP session
with a fake feed (`/point`, `/hex`, `/callsign`, standing-data files, scripted 429s) and the
clocks with a fake clock, then feeds physically consistent paths (`path()` / `fly()`).
Incident replays (`tests/replay.py`) serve captured real traffic the same way. Keep or create at least these scenarios:

- **Basic**: course reversal, steep descent, a position jump, squawk 7700, loss of contact
  away from the edge. Each must alert exactly once.
- **Distant arrival**: a scheduled `ELY002` arrival found by global callsign search,
  followed by hex, lost remotely, restored, then on the ground ~1200 nm away → DIVERSION.
  No POSITION_JUMP after the long gap.
- **FZ1073 reconstruction** (flydubai DXB→TLV, 30 Sep 2026, A6-FKF, hex `8965d1`, diverted
  to Tabuk). Altitude wobble 05:21Z, drop of >14,000 ft in <30 s at 05:22Z, squawk 7700
  05:31Z then 7500 05:38Z, turn toward Tabuk, silent while descending near Tabuk.
  Expected: VERTICAL_RATE (wobble), VERTICAL_RATE (dive, not suppressed), COURSE_CHANGE,
  EMERGENCY 7700, EMERGENCY 7500, DIVERSION.
  The real-traffic replay (`tests/test_replay_fz1073.py`, ADS-B Exchange data) differs: 7500
  from 05:35:20, the trace ends at 05:53:33 at 15,025 ft ~155 nm north of Tabuk (so LOST_CONTACT
  instead of DIVERSION), and the 5-second wobble is seen only at the 30 s follow cadence, where
  it reads as a glitch. It does yield the dive, 7700, 7500, the U-turn, OFF_COURSE ~141 nm out
  at 05:45 and LOST_CONTACT. The dive-not-suppressed property has a synthetic unit test.
- **429 handling**: rate-limited responses back off without stopping the local poll and
  without permanently marking a provider or endpoint as unsupported.
- **Incidents elsewhere** (`tests/test_replay_incidents.py`): FR4978 forced to Minsk (2021, ADS-B
  Exchange, 56 aircraft), AS1282 door plug (2024, 76 aircraft), MU5735 dive (2022, Flightradar24's
  published data, the aircraft alone), AA77 / UA93 (11 Sep 2001, `tools/import_911.py` from the 11-septembre.com
  Google Earth file `911maps.kmz`, not committed: the flight recorder path, 1 point a second, timed by the radar
  returns, whose times are EDT although marked Z; kept as if the transponder stayed on; the switch-off is the
  fixture's meta `events`, drawn by `plot_alert.py` as ⊘ TRANSPONDER_OFF). Watched from a point near each (`airport_coords` -> `--lat` /
  `--lon`; the Israel-only checks are off). ADS-B Exchange's history starts in May 2020 (404 before)
  and had nothing of MU5735 over China nor of AZAL 8243 after 04:16 UTC over Dagestan; older or
  uncovered incidents come in through `tools/import_track.py` (one aircraft from a CSV / KML; no
  surrounding traffic, so detection only; 0,0 "no position" rows and exact earlier positions re-sent later are dropped:
  FR24's JT610 CSV had 37 + 93, drawn as jumps across the world and as spikes). Route data is today's and callsigns are reused: a captured
  incident keeps its flight's route of the day in `meta.route_overrides`. Pre-ADS-B incidents (e.g.
  9/11: NTSB flight path studies and FAA radar records at the National Archives) would be radar
  plots without speeds, and transponders switched off show as the end of the points.

**Measuring a change on past alerts** (`tools/archive_replay.py`, 21 Oct 2026, PR by daniel24ka): the alerts of an
`alerts.jsonl` replayed on the checkout, per alert kind "then" (in the file) and "now". The traces come from adsb.lol's
daily archive on GitHub (`adsblol/globe_history_YYYY` releases, ~3.5 GB of tar parts a day, ODbL; plain HTTPS after the
18 Oct browser check on the trace files), streamed once per day with only the alerted aircraft kept (`archive_traces/`,
git-ignored); a day is published the next day. One-aircraft replays: MASS_SILENCE, GPS_* and the board-based kinds are not
judged. Measured on the channel's posts of 16-20 Oct 2026: 84 replayable alerts then, 37 with the code of 21 Oct.

Quick live check: `python flight_watch.py --once -v`. Keep live experiments short.
A local `standing-data/` checkout is used when present (tests pin `--standing-data` to the URL so
they keep using the fake feed). Otherwise route/airline files are fetched at most `ROUTE_FILES_PER_CYCLE` (3) per poll: they are 1.1 s apart,
and fetching a cold start's ~60 files in one cycle held up the local poll for over a minute.

## Open issues

- **Short events between polls (the FZ1073 altitude wobble, 05:21:44-49Z).** It lasted ~5 s
  while FZ1073 was 224 nm out, so it was sampled only by the 30 s follow request; `/v2/hex`
  returns only the latest state, and the flight became hot only at its first alert (the dive
  after the wobble). Detection currently works without it. The recent trace (see Data sources)
  now covers hot flights every 30 s, but a flight that has not alerted yet is still sampled only by
  the follow request.

- **Bluesky** (`Bluesky`, 21 Oct 2026, PR by daniel24ka): on when `BLUESKY_HANDLE` + `BLUESKY_APP_PASSWORD` are in the
  environment (only these: the astro bots' `Bluehandle` / `Blueword` are set in the owner's shell, and that account must not
  post aviation; 21 Oct 2026 the owner only reads Bluesky - AeroSignals - and posts nothing); `atproto` is imported only then. The Announcer's posts go through
  a queue to one worker thread (never the poll loop); a failed login waits 10 min, a failed post is logged and the next one
  goes on (a reply whose parent never made it is posted top-level). Local post id -> strong ref threads the replies for the
  run. `--bluesky-skip` (default as `--telegram-skip`), `--bluesky-posts` (`posts_bluesky.jsonl`, with the bsky.app link or
  `sent: false`). Tests: `BlueskyTests` with a fake client. The pattern it follows, from the owner's
  `yuval-harpaz/astro` bots:
  `from atproto import Client, client_utils, models`; `Client().login(os.environ['Bluehandle'],
  os.environ['Blueword'])` (app password from env, never committed); `client_utils.TextBuilder()`
  with `.text()` / `.link(label, url)`; `send_post(builder)` (or `send_post(text=builder,
  reply_to=models.AppBskyFeedPost.ReplyRef(parent=models.create_strong_ref(parent_post),
  root=models.create_strong_ref(root_post)))` for thread replies); post URL
  `https://bsky.app/profile/<handle>/post/<uri.split('/')[-1]>`. astro keeps text to ~250 chars
  ("300 limit but failed once"); posts here are <= 280 incl. link labels. Keep a map of local
  post id -> returned post refs to thread replies, log failures, and never let posting block
  the poll loop.

- **Board airline codes missing from `AIRLINE_ICAO`** are resolved from the standing data's
  airline list (`StandingData.airline_by_iata`). IATA codes are reused (NO = Neos and Aus-Air, about
  a third of codes have several airlines), so the candidate with routes through TLV wins; still
  ambiguous means unmapped. Oct 2026: 3F = FIE, H4 = HYS, H7 = HYM, NO = NOS, U8 = CYF. The list
  disagrees with two built-in entries: GQ listed as `BSY` (a defunct US airline), but GQ720 / 721 fly as SEH720 / 721
  (Sky Express, SX- A20Ns; logs of 10-18 Oct 2026), so `SEH` is right; 9U `MLD` (Air Moldova) is absent and was never seen.

- **Alerts on the board** (`flights.html`, issue #26, 21 Oct 2026): the owner's conditions - no store of anyone
  else's, hidden by default ("show warnings", `?alerts=true`: naive users must not take an amateur system's warnings
  for news), the time of the last update and "not available" when the monitor is not sharing. The monitor's alerts
  of the kinds Telegram gets (`Notifier.telegram_wanted`, not GPS_SPOOFING: no flight) ride on its `/learn` POST as
  `"_alerts"` ([hex, flight, callsign, kind, epoch]; kept for the next POST when one fails), and the worker (0.7)
  keeps 24 h of them in the callsign map's KV value - no write of its own - and serves them at `/alerts` with
  `updated` (the monitor's last share). `FB.alertsFor` puts them on a row by flight number (any codeshare) or
  callsign within 12 h of its time. Older than 15 min: "not available since". GitHub Actions' share sends none.
- **Flight pages, next steps.** **Live data on GitHub
  Pages needs a relay with CORS** (posts link the Pages map): adsb.lol sends no CORS header on any
  endpoint (`/v2/*`, `/data/traces/*`, Oct 2026), so a page there can't read it whatever it tries.
  `FB.RELAY` is the owner's Cloudflare Worker (https://flight-watch-relay.yuvharpaz.workers.dev, code
  `tools/cors_worker.js`; redeploy by pasting it after changes; workers.dev is not reachable from the
  cloud sandbox). It relays only `/v2/hex|callsign/*` and `/data/traces/*`, only for the Pages /
  localhost origins, with a 5-30 s cache (tested under node in `tests/test_pages.py`). adsb.lol does
  answer 429 to Cloudflare's shared addresses (seen 8 Oct 2026 on `/v2/callsign/CFG4308`), so the
  worker serves its last answer of up to 2 min on an upstream error and the map retries a 429 after
  20 s. Fallback if that is not enough: an HTTPS `tools/serve.py` on the VPS.
  **Callsign map** (`/hexof/<cs,...>`): the board does not name the aircraft and the feed finds a
  callsign only while it flies, so a landed flight had no track. The worker keeps callsign -> [hex,
  last seen] for 36 h in one KV value (binding `CALLSIGNS`). Its Cron Trigger (`/v2/point/<TLV>/250`
  every 5 min) got 429 on every run from Cloudflare (8 Oct 2026). It is filled through `POST /learn`
  (`Authorization: Bearer <token>`; the worker's secret `LEARN_TOKEN`, `RELAY_TOKEN` elsewhere):
  - **GitHub Actions** `.github/workflows/share_callsigns.yml` every 10 min runs
    `tools/share_callsigns.py` (stdlib only): one `/v2/point/<TLV>/250` request, then `/learn`.
    The owner did not want the map to depend on a local Python process (8 Oct 2026). Scheduled runs
    can start late or be skipped; an arrival is within 250 nm for ~35-40 min, so it is usually seen.
    adsb.lol busy = warning only; a refused `/learn` = red run. GitHub disables schedules after 60
    days without commits. 144 KV writes a day.
  - **The monitor**, while it runs with `RELAY_TOKEN` set: `Monitor.share_callsigns` POSTs the pairs
    heard since the last send every `--share-interval` (300 s), LOW priority, never stopping the poll.
  The Cron Trigger was removed (it only got 429 and cost 288 writes a day of the free 1,000). The owner agreed to this small,
  expiring store (8 Oct 2026). The map then draws that aircraft's leg to / from TLV from today's
  trace (`FB.legs` / `FB.legAt`). The route database is ignored when it disagrees with the board's
  airport (ELY5064 listed BCN, board HER). opendata.adsb.fi sends no CORS
  header either (checked Oct 2026: 200 without `Access-Control-Allow-Origin`, OPTIONS -> 405).
  The worker's `/status` shows its version, whether KV is bound, the number of callsigns and the
  last cron run's upstream HTTP status (kept as `_run` in the same KV value, so still one write per
  run): a run answered 429 changes no callsigns. Without a relay the map skips
  pointless lookups (`FB.liveUseful`: landed, cancelled, far from its time) and turns a refused
  feed (`FB.blocked`, a fetch TypeError) into a quiet note with ADSBx / FR24 links. Past boards come from the
  over.org.il archive (nothing stored here); past tracks from adsb.lol's `/globe_history` files (see "The
  flight of an alert"; ADS-B Exchange's fuller history is not free to read from a page - its replay is embedded).

- **Aborted landings: finding them** (3 Nov 2026, the owner's request; the alert: ABORTED_LANDING above). `tools/find_go_arounds.py` scans adsb.lol's daily archive, `tools/go_around_maps.py` draws one (`docs/ga_*_map.html`; results and other maps in `goarounds/`, git-ignored). 4 days scanned at the current limits (<= 300 ft, <= 3 nm), airliner types only: 673 (~170 a day), which still includes training; 2 at LLBG (ETD5SM, ELY834, kept in `docs/`, neither in the press). In `docs/incidents.html`: TO3458 (TVF98VR). AAY4413 (off the runway at Greenville, go-around from the grass) is not found: the feed hears nothing below 1,175 ft there for 2 min. No track, so no map: RAM968C (CN-COE, Valencia, 4 Nov 2023; adsb.lol's track, in both archive variants, ends over southern Spain) and Austrian at TLV (May 2018, Kan: before any archive we can read).

## Out of scope unless asked

Web pages or dashboards, databases, storing tracks, Docker-first deployment, paid APIs.
