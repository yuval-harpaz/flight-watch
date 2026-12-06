"""Offline simulation tests: a fake feed replaces the network, a fake clock replaces time.

Run with:  python -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock
import importlib.util
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import flight_image as fi  # noqa: E402
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import flight_watch as fw  # noqa: E402

for _name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_CHANNEL_ID", "TELEGRAM_SKIP"):
    os.environ.pop(_name, None)  # the owner's shell has them: tests must not use the real bot

TLV = (32.0114, 34.8867)


class Clock:
    def __init__(self, t=1_791_187_200.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeResponse:
    def __init__(self, status, payload=None, url=""):
        self.status_code, self.payload, self.url = status, payload, url
        self.ok = status < 400

    @property
    def text(self):
        return self.payload if isinstance(self.payload, str) else ""

    def json(self):
        if self.payload is None:
            raise ValueError("no JSON body")
        return self.payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"{self.status_code} for {self.url}", response=self)


class FakeFeed:
    """Answers readsb-style endpoints from a scripted list of aircraft; can return 429s."""

    def __init__(self, clock):
        self.clock = clock
        self.aircraft = {}        # hex -> dict (lat/lon/alt...); visible everywhere
        self.local = set()        # hexes inside the /point circle
        self.calls = []           # (method, path)
        self.limited = set()      # path prefixes answered with 429
        self.refused = set()      # path prefixes answered with 403 (adsb.lol's browser check, 18 Oct 2026)
        self.unseen_by = {}       # host -> hexes that feed does not have (coverage differs between feeds)
        self.mil = set()          # hexes in adsb.fi's military list (/v2/mil)
        self.route_status = 200   # standing-data host: 200 serves self.files, else this status
        self.files = {}           # standing-data path ("routes/schema-01/W/WZZ-3.csv") -> CSV text
        self.headers = {}
        self.learned = []         # (json body, Authorization header) of POSTs to the relay's /learn
        self.traces = {}          # hex -> rows of its recent trace, absolute times (see trace_rows)
        self.bsky = []            # AeroSignals' posts (Bluesky getAuthorFeed "feed" items)
        self.mastodon = []        # Squawk Alert's posts (Mastodon statuses)
        self.sqk_answer = {}      # squawk code -> the aircraft /sqk/ answers instead of the true ones
        self.avstack = {"data": []}  # aviationstack's /v1/flights answer
        self.avstack_params = []  # the params of each request to it

    def ac(self, hexid):
        a = dict(self.aircraft[hexid], hex=hexid)
        a.setdefault("seen", 0)
        a.setdefault("seen_pos", 0)
        return a

    def request(self, method, url, timeout=None, **kw):
        u = urlparse(url)
        path = u.path
        self.calls.append((method, path))
        if any(path.startswith(p) for p in self.limited):
            return FakeResponse(429, url=url)
        if any(path.startswith(p) for p in self.refused):
            return FakeResponse(403, "<title>Verification</title>", url=url)
        now_ms = self.clock() * 1000
        unseen = self.unseen_by.get(u.netloc, set())
        if "/point/" in path or "/v3/lat/" in path:
            return FakeResponse(200, {"now": now_ms, "ac": [self.ac(h) for h in sorted(self.local - unseen)]})
        if path.endswith("/v2/mil"):
            return FakeResponse(200, {"now": now_ms, "ac": [{"hex": h} for h in sorted(self.mil)]})
        if "/sqk/" in path:
            code = path.rsplit("/", 1)[1]
            sqk = self.sqk_answer.get(code)
            return FakeResponse(200, {"now": now_ms, "ac": sqk if sqk is not None else [
                self.ac(h) for h, a in self.aircraft.items() if str(a.get("squawk")) == code and h not in unseen]})
        if "/hex/" in path:
            ids = path.rsplit("/", 1)[1].split(",")
            return FakeResponse(200, {"now": now_ms, "ac": [self.ac(h) for h in ids if h in self.aircraft]})
        if "/callsign/" in path:
            ids = set(path.rsplit("/", 1)[1].split(","))
            return FakeResponse(200, {"now": now_ms, "ac": [
                self.ac(h) for h, a in self.aircraft.items() if a.get("flight", "").strip() in ids]})
        if path.startswith("/data/traces/"):  # readsb trace_recent_<hex>.json: what the clock has reached
            hexid = path.rsplit("_", 1)[1].split(".")[0]
            rows = [r for r in self.traces.get(hexid, []) if r[0] <= self.clock()]
            if not rows:
                return FakeResponse(404, url=url)
            return FakeResponse(200, {"icao": hexid, "timestamp": rows[0][0],
                                      "trace": [[r[0] - rows[0][0], *r[1:]] for r in rows]}, url=url)
        if path.startswith("/api/v1/accounts/") and path.endswith("/statuses"):
            return FakeResponse(200, self.mastodon, url=url)
        if path.endswith("/app.bsky.feed.getAuthorFeed"):
            return FakeResponse(200, {"feed": self.bsky}, url=url)
        if path == "/v1/flights":
            self.avstack_params.append(kw.get("params"))
            return FakeResponse(200, self.avstack, url=url)
        if path == "/learn" and method == "POST":
            self.learned.append((kw.get("json"), (kw.get("headers") or {}).get("Authorization")))
            return FakeResponse(200, {"stored": len(kw.get("json") or {})})
        if "/standing-data/" in path:
            rel = path.split("/standing-data/main/", 1)[1]
            if self.route_status != 200:
                return FakeResponse(self.route_status, url=url)
            return FakeResponse(200, self.files[rel], url=url) if rel in self.files else FakeResponse(404, url=url)
        return FakeResponse(404, url=url)


def make(argv=(), with_schedule=False):
    clock = Clock()
    args = fw.parse_args(["--jsonl", "", "--no-schedule", "--turn-zones", "", "--fallback-provider", "",
                          "--remote-providers", "adsb.lol",  # one feed unless a test asks for more
                          "--aerosignals-interval", "0",  # Bluesky: AeroSignalsTests switch it on
                          "--squawk-interval", "0",  # SquawkSearchTests switch it on
                          "--squawkalert-interval", "0",  # Mastodon: SquawkAlertTests switch it on
                          "--standing-data", fw.STANDING_DATA, *argv])  # the fake feed, never a local copy
    http = fw.Http(min_gap=0, rate=args.rate, rate_max=args.rate_max, clock=clock, rng=lambda: 0.5)
    feed = FakeFeed(clock)
    http.s = feed
    schedule = None
    if with_schedule:
        schedule = fw.Schedule(http, dict(fw.AIRLINE_ICAO), 1e9, 16)
        schedule.fetched = 1e18  # never refetch; tests load records directly
    mon = fw.Monitor(args, fw.Notifier(args, http, console=lambda text: None), http, schedule)
    mon.clock = mon.wall = clock
    mon.started = clock()
    alerts = []
    mon.notifier.send = alerts.append
    return mon, feed, clock, alerts


def step(mon, clock, seconds=10):
    """One main-loop cycle: poll, swallowing the errors main() would log."""
    try:
        mon.poll()
    except requests.RequestException:
        pass
    clock.t += seconds


def airborne(lat, lon, alt, track=90, gs=450, rate=0, flight="ELY315", **kw):
    return dict(lat=lat, lon=lon, alt_baro=alt, track=track, gs=gs, baro_rate=rate,
                flight=flight + "  ", r="4X-EDC", t="B789", **kw)


class AlertSimulation(unittest.TestCase):
    def test_vertical_rate_confirmed_by_history(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738001"}
        alt = 30000
        for _ in range(6):  # -12000 ft/min at 450 kt: ~15 deg, far steeper than any normal descent
            feed.aircraft["738001"] = airborne(32.5, 34.5, alt, rate=-12000)
            step(mon, clock)
            alt -= 2000
        kinds = [a["kind"] for a in alerts]
        self.assertIn("VERTICAL_RATE", kinds)
        self.assertEqual(kinds.count("VERTICAL_RATE"), 1, "cooldown should suppress repeats")

    def test_vertical_rate_glitch_ignored(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738001"}
        for i in range(8):  # level flight, then reported -6000 ft/min while altitude stays put
            feed.aircraft["738001"] = airborne(32.5, 34.5, 30000, rate=-6000 if i >= 4 else 0)
            step(mon, clock)
        self.assertNotIn("VERTICAL_RATE", [a["kind"] for a in alerts])

    def test_vertical_rate_backed_only_by_the_other_sign_is_a_glitch(self):
        """APX11 (PC21) "DESCENT -17,792 ft/min at 15,425 ft (history: +4,676 ft/min)", 20 s after +17,792 and 425 ft
        lower (16 Nov 2026). A dive of that rate, its altitude falling, still alerts."""
        got = {}
        for case in ("flipped", "dive"):
            mon, feed, clock, alerts = make(["--no-routes"])
            feed.local = {"738001"}
            alt = 14000
            for i in range(8):  # climbing ~+4,200 ft/min
                feed.aircraft["738001"] = airborne(32.5, 34.5, alt, rate=4200)
                step(mon, clock)
                alt += 700
            for i in range(3):
                alt -= 200 if case == "flipped" else 3000
                feed.aircraft["738001"] = airborne(32.5, 34.5, alt, rate=-17792)
                step(mon, clock)
            got[case] = "VERTICAL_RATE" in kinds(alerts)
        self.assertEqual(got, {"flipped": False, "dive": True})

    def test_emergency_squawk(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738001"}
        feed.aircraft["738001"] = airborne(32.5, 34.5, 30000, squawk="7700")
        step(mon, clock)
        step(mon, clock)
        em = [a for a in alerts if a["kind"] == "EMERGENCY"]
        self.assertEqual(len(em), 1)
        self.assertIn("7700", em[0]["message"])

    def squawks(self, codes):
        """One report every 10 s with each squawk of `codes`; the alerts' kinds and the records."""
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738685"}
        for i, sq in enumerate(codes):
            feed.aircraft["738685"] = airborne(32.2, 33.7 - i * 0.02, 19925, track=288, gs=313, flight="BDK27", squawk=sq)
            step(mon, clock)
        return [a["kind"] for a in alerts], alerts

    def test_a_brief_emergency_squawk_gets_a_reply(self):
        """BDK27 (5 Nov 2026): 7700, 7600 12 s later, 2245 again within ~1-2 min. The owner: alert at once, then reply."""
        kinds, alerts = self.squawks(["2245"] * 3 + ["7700"] + ["7600"] * 4 + ["2245"] * 5)
        self.assertEqual(kinds, ["EMERGENCY", "EMERGENCY", "SQUAWK_CLEARED"])
        self.assertRegex(alerts[-1]["message"], r"^squawk 2245 from \S+ UTC, 50 s after 7700, 7600 \(")
        post = "".join(s.get("text", "") for s in fw.Announcer(fw.parse_args([])).compose(alerts[-1], reply=True))
        self.assertIn("Squawk back to normal", post)
        self.assertIn("2245 after 50 s of 7700, 7600. Often a code set by mistake", post)
        self.assertLessEqual(len(post), fw.Announcer.LIMIT)

    def test_an_emergency_squawk_back_later_or_unheld_gets_no_reply(self):
        # back after 100 s: ATC can give an aircraft in an emergency a code of its own (AAL383 after 4 min, then a return)
        self.assertEqual(self.squawks(["7700"] * 10 + ["2245"] * 5)[0], ["EMERGENCY"])
        # one report of a normal code, then 7700 again: not back
        self.assertEqual(self.squawks(["7700"] * 3 + ["2245"] + ["7700"] * 3 + ["2245"] * 2)[0], ["EMERGENCY"])

    def test_local_lost_contact(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738001", "738002"}
        feed.aircraft["738002"] = airborne(31.0, 34.0, 20000, flight="ELY999")  # keeps feed alive
        for i in range(4):
            feed.aircraft["738001"] = airborne(32.6, 34.0 + i * 0.03, 20000)
            step(mon, clock)
        feed.local.discard("738001")
        for _ in range(14):  # 60 s silent, then --lost-confirm 60 s for others to go silent too
            step(mon, clock)
        lost = [a for a in alerts if a["kind"] == "LOST_CONTACT"]
        self.assertEqual(len(lost), 1)
        self.assertEqual(lost[0]["hex"], "738001")
        t = mon.tracks["738001"]  # silence alone: followed (why is kept for the log), but not hot
        self.assertTrue(t.followed)
        self.assertEqual(t.follow_why, "LOST_CONTACT")
        self.assertFalse(mon.hot(t))
        self.assertEqual((mon.stats["hot"], mon.stats["followed_lost"]), (0, 1))
        t.lost_alerted = False
        t.alerted["VERTICAL_RATE"] = (t.last.t, 1)   # with another anomaly it is a pattern: hot
        self.assertTrue(mon.alert(t, "LOST_CONTACT", "silent again", force=True))
        self.assertIn("[also: VERTICAL_RATE]", alerts[-1]["message"])
        self.assertGreater(t.hot_until, t.last.t)

    def test_kind_telegram_skips_makes_no_flight_hot(self):
        # RJ302 25 Oct 2026: a logged TOWARD_ISRAEL made it hot, and each leg of its hold went out as a reversal
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738001"}
        for i in range(3):
            feed.aircraft["738001"] = airborne(32.6, 34.0 + i * 0.03, 20000, flight="RJA302")
            step(mon, clock)
        t = mon.tracks["738001"]
        self.assertTrue(mon.alert(t, "TOWARD_ISRAEL", "turned toward Israel", force=True))
        self.assertTrue(t.followed)
        self.assertFalse(mon.hot(t))
        self.assertTrue(mon.alert(t, "COURSE_CHANGE", "reversal", force=True))
        self.assertTrue(mon.hot(t))

    def test_heard_again_within_lost_confirm_is_not_lost(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738001", "738002"}
        feed.aircraft["738002"] = airborne(31.0, 34.0, 20000, flight="ELY999")
        for i in range(4):
            feed.aircraft["738001"] = airborne(32.6, 34.0 + i * 0.03, 20000)
            step(mon, clock)
        feed.local.discard("738001")
        for _ in range(9):  # 90 s: past --lost-after, within --lost-confirm
            step(mon, clock)
        feed.aircraft["738001"] = airborne(32.6, 34.25, 20000)
        feed.local.add("738001")
        for _ in range(10):
            step(mon, clock)
        self.assertEqual(kinds(alerts), [])

    def test_group_silence_is_one_alert(self):
        """Three aircraft silent together (reception, jamming, spoofing onset): one MASS_SILENCE,
        no LOST_CONTACT each, and no CONTACT_RESTORED when they come back."""
        mon, feed, clock, alerts = make(["--no-routes"])
        hexes = ["738001", "738003", "738004"]
        feed.aircraft["738002"] = airborne(31.0, 34.0, 20000, flight="ELY999")  # keeps the feed alive
        for i in range(4):
            for k, h in enumerate(hexes):
                feed.aircraft[h] = airborne(32.4 + 0.2 * k, 34.0 + i * 0.03, 20000, flight=f"ELY31{k}")
            feed.local = set(hexes) | {"738002"}
            step(mon, clock)
        feed.local = {"738002"}
        for h in hexes:  # not heard at all (also not by a follow request)
            feed.aircraft.pop(h)
        for _ in range(16):
            step(mon, clock)
        for k, h in enumerate(hexes):
            feed.aircraft[h] = airborne(32.4 + 0.2 * k, 34.3, 20000, flight=f"ELY31{k}")
        feed.local = set(hexes) | {"738002"}
        for _ in range(3):
            step(mon, clock)
        self.assertEqual(kinds(alerts), ["MASS_SILENCE"], [a["message"] for a in alerts])
        self.assertRegex(alerts[0]["message"], r"^silence-\d{8}T\d{4}Z: 3 aircraft")

    def test_course_change(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        tracks = [90] * 8 + [200] * 12  # reported once the new track held 2 min
        fly(mon, feed, clock, "738001", path(33.0, 33.5, tracks, [30000] * len(tracks), dt=15), dt=15,
            flight="ELY315", r="4X-EDC", t="B789")
        self.assertIn("COURSE_CHANGE", [a["kind"] for a in alerts])

    def test_reversals_of_a_flight_with_no_flight_id_are_sent_once(self):
        """9XR-WR (B738, callsign @@@@@@@@) flew patterns over southern Jordan for an hour, probably a check flight
        out of Amman: 5 course reversals on Telegram (15 Nov 2026). A flight with a callsign still sends each."""
        got = {}
        for cs in ("@@@@@@@@", "ABC123"):
            mon, feed, clock, alerts = make(["--no-routes"])
            tracks = [90] * 8 + ([200] * 30 + [90] * 30) * 2
            fly(mon, feed, clock, "06e012", path(33.3, 34.0, tracks, [36000] * len(tracks), dt=15), dt=15,
                flight=cs, r="9XR-WR", t="B738")
            got[cs] = [a["kind"] for a in alerts].count("COURSE_CHANGE")
        self.assertEqual(got["@@@@@@@@"], 1)
        self.assertGreater(got["ABC123"], 1)

    def test_position_jump(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738001"}
        for lon in (33.0, 33.02, 34.5):  # last hop ~75 nm in 10 s
            feed.aircraft["738001"] = airborne(33.0, lon, 30000)
            step(mon, clock)
        self.assertIn("POSITION_JUMP", [a["kind"] for a in alerts])


def board_rows():
    """Flight board rows: LY25 with DL7441 codeshare, an old departure, a future departure."""
    def row(op, num, d, sched, loc, status="DEPARTED", est=None):
        return {"CHOPER": op, "CHFLTN": num, "CHAORD": d, "CHSTOL": sched, "CHPTOL": est or sched,
                "CHLOC1": loc, "CHLOC1D": loc, "CHRMINE": status}
    return [
        row("LY", "025", "D", "2026-10-05T10:00:00", "EWR"),
        row("DL", "7441", "D", "2026-10-05T10:00:00", "EWR"),
        row("LY", "5183", "D", "2026-10-04T19:10:00", "TIA"),               # left 15 h ago
        row("LY", "001", "D", "2026-10-05T18:00:00", "JFK", "ON TIME"),     # still at the gate
        row("6H", "662", "A", "2026-10-05T14:00:00", "DXB", "ON TIME"),     # inbound
    ]


class ScheduleTests(unittest.TestCase):
    NOW = datetime(2026, 10, 5, 11, 0, tzinfo=fw.ZoneInfo("Asia/Jerusalem"))

    def load(self):
        mon, feed, clock, alerts = make(with_schedule=True)
        mon.schedule.load(board_rows(), self.NOW)
        return mon, feed, clock, alerts

    def test_cancelled_row_does_not_hide_its_neighbour(self):
        """U8 103 (cancelled) and BZ112, both TLV -> LCA at 10:30 on 4 Nov 2026: BZ112 had no board row, whichever came first."""
        def row(op, num, status):
            return {"CHOPER": op, "CHFLTN": num, "CHAORD": "D", "CHSTOL": "2026-10-05T10:30:00", "CHPTOL": "2026-10-05T10:30:00",
                    "CHLOC1": "LCA", "CHLOC1D": "LARNACA", "CHRMINE": status}
        rows = [row("U8", "103", "CANCELED"), row("BZ", "112", "DEPARTED")]
        for records in (rows, rows[::-1]):
            mon, *_ = make(with_schedule=True)
            mon.schedule.load(records, self.NOW)
            self.assertEqual(mon.schedule.by_callsign["BBG112"].flight, "BZ112")
            self.assertEqual(mon.schedule.by_callsign["BBG112"].codeshares, ())
            self.assertNotIn("CYF103", mon.schedule.by_callsign)

    def test_codeshares_collapse_to_operating_flight(self):
        mon, *_ = self.load()
        sf = mon.schedule.by_callsign["DAL7441"]
        self.assertIs(sf, mon.schedule.by_callsign["ELY025"])
        self.assertEqual(sf.flight, "LY25")
        self.assertEqual(sf.codeshares, ("DL7441",))
        self.assertEqual(len(mon.schedule.flights), 4)

    def test_search_order_skips_old_and_future_departures(self):
        mon, *_ = self.load()
        order = mon.schedule.search_order(self.NOW.timestamp(), set(), 6)
        self.assertNotIn("ELY5183", order)     # landed long ago
        self.assertNotIn("ELY001", order)      # on the ground at TLV
        self.assertLess(order.index("ELY25"), order.index("DAL7441"))  # codeshare only as fallback
        self.assertIn("ISR662", order)

    def test_board_is_paged_until_total(self):
        mon, *_ = make(with_schedule=True)
        rows = board_rows()
        pages = []

        def get_json(url, priority=fw.HIGH, params=None):
            pages.append(params["offset"])
            chunk = rows[params["offset"]:params["offset"] + 2]
            return {"result": {"records": chunk, "total": len(rows)}}
        mon.schedule.http = type("H", (), {"get_json": staticmethod(get_json)})()
        self.assertEqual(len(mon.schedule.fetch_records()), len(rows))
        self.assertEqual(pages, [0, 2, 4])


class FollowAndDiscovery(unittest.TestCase):
    def test_light_aircraft_not_followed_on_guess(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local = {"738a00", "738b00"}
        for i in range(3):  # both climbing out of TLV
            feed.aircraft["738a00"] = dict(airborne(32.02, 34.9 + i * 0.01, 2000 + i * 500, rate=1500,
                                                    flight="4XHSC"), r="4X-HSC", t="EV97", category="A1")
            feed.aircraft["738b00"] = airborne(32.02, 34.88 + i * 0.01, 2000 + i * 500, rate=1500,
                                               flight="WZZ5TL")
            step(mon, clock)
        self.assertFalse(mon.tracks["738a00"].followed)
        self.assertTrue(mon.tracks["738b00"].followed)

    def test_follow_uses_one_combined_request_per_interval(self):
        mon, feed, clock, alerts = make(["--no-routes", "--rate", "60"])
        for h in ("738001", "738002", "738003"):
            feed.aircraft[h] = airborne(45.0, 10.0, 35000, flight="X" + h)
            t = mon.tracks.setdefault(h, fw.Track(h))
            t.followed, t.last_msg = True, clock()
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        for _ in range(6):  # 60 s
            step(mon, clock)
        hex_calls = [p for m, p in feed.calls if "/hex/" in p]
        point_calls = [p for m, p in feed.calls if "/point/" in p]
        self.assertEqual(len(point_calls), 6, "local poll runs every cycle")
        self.assertEqual(len(hex_calls), 2, "one combined follow request per 30 s")
        self.assertTrue(all(p.count(",") == 2 for p in hex_calls))

    def test_route_api_disabled_after_repeated_failures(self):
        mon, feed, clock, alerts = make(["--rate", "60"])
        feed.route_status = 500
        feed.local = {"738001"}
        for i in range(6):
            feed.aircraft["738001"] = airborne(32.5, 34.5, 30000, flight=f"ABC{i}")
            step(mon, clock)
        self.assertEqual(sum("/standing-data/" in p for m, p in feed.calls), 3)
        self.assertTrue(mon.routes_off)


class RateLimitTests(unittest.TestCase):
    def test_429_cools_down_with_jitter_and_halves_budget(self):
        mon, feed, clock, alerts = make(["--no-routes", "--rate", "20"])
        feed.local = {"738001"}
        feed.aircraft["738001"] = airborne(32.5, 34.5, 30000)
        step(mon, clock)
        host = "api.adsb.lol"
        b = mon.http.budget(host)
        rate_before = b.rate

        feed.limited = {"/v2/point"}
        step(mon, clock, 0)  # this cycle gets HTTP 429
        self.assertAlmostEqual(b.rate, rate_before / 2)
        self.assertAlmostEqual(b.cooling(), 10.0)  # 10 s base * jitter (0.5 + 0.5)

        feed.limited = set()
        n = len(feed.calls)
        clock.t += 5
        with self.assertRaises(fw.Throttled):  # still cooling: no request goes out at all
            mon.poll()
        self.assertEqual(len(feed.calls), n)

        clock.t += 6  # cooldown over: local poll resumes at the normal cadence
        mon.poll()
        self.assertEqual(feed.calls[-1][1].split("/")[2], "point")

    def test_repeated_429_backs_off_exponentially(self):
        clock = Clock()
        jit = iter([0.0, 1.0, 0.5])
        b = fw.Budget(8, 60, clock=clock, rng=lambda: next(jit))
        self.assertAlmostEqual(b.limited(), 5.0)    # 10 s * 0.5
        self.assertAlmostEqual(b.limited(), 30.0)   # 20 s * 1.5
        self.assertAlmostEqual(b.limited(), 40.0)   # 40 s * 1.0
        self.assertEqual(b.rate, 3)                 # 8 -> 4 -> 3 (floor)
        b.ok()
        self.assertEqual(b.strikes, 0)

    def test_budget_grows_without_429s(self):
        clock = Clock()
        b = fw.Budget(8, 12, clock=clock)
        for _ in range(20):
            b.ok()
        self.assertEqual(b.rate, 12)

    def test_429_on_remote_layer_stops_it_and_keeps_local_poll(self):
        mon, feed, clock, alerts = make(["--no-routes", "--rate", "60"])
        feed.local = {"999999", "999998"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        feed.aircraft["999998"] = airborne(32.4, 34.4, 10000, flight="LOC2")
        for h in ("738001", "738002"):
            feed.aircraft[h] = airborne(45.0, 10.0, 35000, flight="X" + h)
            t = mon.tracks.setdefault(h, fw.Track(h))
            t.followed, t.last_msg = True, clock()
            for k in range(3):
                t.samples.append(fw.Sample(clock() - 30 + k * 10, 45.0, 10.0, 35000, 90, 450, 0, False))
        mon.multi[("adsb.lol", "hex")] = True
        feed.limited = {"/v2/hex"}
        step(mon, clock)
        self.assertEqual(sum("/hex/" in p for m, p in feed.calls), 1, "no retries after a 429")
        # The 429 cooldown applies to the whole host: the next cycle sends nothing, then local
        # polling resumes on its normal cadence.
        feed.limited = set()
        for _ in range(4):
            step(mon, clock)
        self.assertGreaterEqual(sum("/point/" in p for m, p in feed.calls), 3)
        # Remote silence while follow was throttled never counts as lost contact.
        self.assertNotIn("LOST_CONTACT", [a["kind"] for a in alerts])

    def test_probe_429_is_not_cached_as_unsupported(self):
        mon, feed, clock, alerts = make(["--no-routes", "--rate", "60"])
        feed.local = {"999999", "999998"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        feed.aircraft["999998"] = airborne(32.4, 34.4, 10000, flight="LOC2")
        feed.limited = {"/v2/hex"}
        self.assertIsNone(mon.multi_supported("adsb.lol", "hex", [feed.ac("999999"), feed.ac("999998")]))
        self.assertNotIn(("adsb.lol", "hex"), mon.multi)
        feed.limited = set()
        clock.t += 60
        self.assertTrue(mon.multi_supported("adsb.lol", "hex", [feed.ac("999999"), feed.ac("999998")]))

    def test_refusing_extra_provider_is_paused_and_asked_again(self):
        mon, feed, clock, alerts = make(["--no-routes", "--rate", "60",
                                         "--remote-providers", "adsb.lol,adsb.fi"])
        orig = feed.request

        def request(method, url, **kw):
            if "adsb.fi" in url:
                feed.calls.append((method, url))
                return FakeResponse(403, url=url)
            return orig(method, url, **kw)
        feed.request = request
        feed.local = {"999999", "999998"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        feed.aircraft["999998"] = airborne(32.4, 34.4, 10000, flight="LOC2")
        t = mon.tracks.setdefault("738001", fw.Track("738001"))
        t.followed, t.last_msg = True, clock()
        feed.aircraft["738001"] = airborne(45.0, 10.0, 35000, flight="X1")
        for _ in range(7):
            step(mon, clock)
        self.assertIn("adsb.fi", mon.disabled)
        self.assertEqual(sum("adsb.fi" in p for m, p in feed.calls), 1)
        self.assertTrue(any("/hex/" in p for m, p in feed.calls if "adsb.fi" not in p))
        # api.adsb.lol's 403 of 2 Nov 2026 lasted seconds and cost 22 h: asked again after the pause, which doubles
        self.assertEqual(mon.refused["adsb.fi"][1], fw.TRACE_REFUSED_S)
        clock.t = mon.refused["adsb.fi"][0] + 1
        self.assertNotIn("adsb.fi", mon.disabled)
        err = fw.requests.HTTPError(response=FakeResponse(403, url="https://opendata.adsb.fi/x"))
        mon.note_refusal("adsb.fi", err)
        self.assertEqual(mon.refused["adsb.fi"][1], 2 * fw.TRACE_REFUSED_S)
        mon.note_refusal("adsb.fi", err)  # (while paused: the same refusal, no longer a pause)
        self.assertEqual(mon.refused["adsb.fi"][1], 2 * fw.TRACE_REFUSED_S)
        for _ in range(8):
            mon.note_refusal("adsb.fi", err)
            clock.t = mon.refused["adsb.fi"][0] + 1
        self.assertEqual(mon.refused["adsb.fi"][1], fw.TRACE_REFUSED_MAX_S)
        feed.request = orig
        mon.remote_query("adsb.fi", "hex", ["738001"], [], 1)
        self.assertNotIn("adsb.fi", mon.refused)  # it answers: the next refusal starts from the short pause


def path(lat, lon, tracks, alts, gs=450, dt=10, **kw):
    """Physically consistent states every `dt` s: positions follow the tracks at `gs` knots."""
    out = []
    for i, (trk, alt) in enumerate(zip(tracks, alts)):
        nxt = alts[i + 1] if i + 1 < len(alts) else alt
        out.append(dict(lat=lat, lon=lon, alt_baro=alt, track=trk % 360, gs=gs,
                        baro_rate=int((nxt - alt) * 60 / dt), **kw))
        lat, lon = fw.destination(lat, lon, trk, gs * dt / 3600)
    return out


def fly(mon, feed, clock, hexid, states, local=True, dt=10, **ident):
    ident = {"flight": "TST001", "r": "SX-ABC", "t": "A320", **ident}
    for st in states:
        feed.aircraft[hexid] = {**st, "flight": ident["flight"].ljust(8), "r": ident["r"], "t": ident["t"],
                                **{k: v for k, v in ident.items() if k not in ("flight", "r", "t")}}
        if local:
            feed.local.add(hexid)
        step(mon, clock, dt)


def kinds(alerts, hexid=None):
    return [a["kind"] for a in alerts if hexid is None or a["hex"] == hexid]


def racetrack(laps, start=(32.5, 33.8), alt=16000, gs=250):
    """Holding pattern every 10 s: 1-min legs, 180-deg turns at 3 deg/s (4 min a lap)."""
    tracks = []
    for _ in range(laps):
        for heading in (90, 270):
            tracks += [heading] * 6 + [heading + 30 * i for i in range(1, 7)]
    return path(*start, tracks, [alt] * len(tracks), gs=gs)


class ShareCallsigns(unittest.TestCase):
    """The monitor tells the map page's relay which aircraft flew which callsign (tools/cors_worker.js
    /learn): the board does not name the aircraft, and the worker gets 429 from adsb.lol itself."""
    def test_sends_new_pairs_every_interval_only_with_a_token(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"RELAY_TOKEN": "s3cret"}):
            mon, feed, clock, _ = make(["--share-interval", "60"])
            path_ = path(32.3, 34.5, [180] * 3, [9000] * 3)
            fly(mon, feed, clock, "738062", path_, flight="ELY5064")
            self.assertEqual(len(feed.learned), 1)                      # first cycle: what it heard
            body, auth = feed.learned[0]
            self.assertEqual(list(body), ["ELY5064"])
            self.assertEqual(body["ELY5064"][0], "738062")              # [hex, data time heard]
            self.assertLessEqual(body["ELY5064"][1], mon.tracks["738062"].last_msg)
            self.assertEqual(auth, "Bearer s3cret")
            feed.local.discard("738062")                                # ELY5064 no longer heard
            fly(mon, feed, clock, "4b1805", path(32.2, 34.6, [90] * 6, [5000] * 6), flight="CFG4308")
            self.assertEqual(len(feed.learned), 2)                      # 60 s later, only new hearings
            self.assertIn("CFG4308", feed.learned[1][0])
            feed.local.clear(); feed.aircraft.clear()                   # nothing heard any more:
            for _ in range(8):                                          # (the last hearings go out once)
                step(mon, clock)
            sent = len(feed.learned)
            for _ in range(8):
                step(mon, clock)
            self.assertEqual(len(feed.learned), sent)                   # nothing new, nothing sent
        with mock.patch.dict(os.environ, {"RELAY_TOKEN": ""}):
            mon, feed, clock, _ = make()
            fly(mon, feed, clock, "738062", path_, flight="ELY5064")
            self.assertEqual(feed.learned, [])                          # no token: nothing sent

    def test_board_alerts_ride_on_the_share(self):
        """The flight board's warnings go with the callsign share (no extra request, no extra KV write): only the
        kinds Telegram gets, sent once; when the POST fails they wait for the next one."""
        from unittest import mock
        with mock.patch.dict(os.environ, {"RELAY_TOKEN": "s3cret"}):
            mon, feed, clock, _ = make(["--share-interval", "60"])
            send = lambda rec: fw.Notifier.send(mon.notifier, rec)          # make() records instead of sending
            send(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", remote=False, traffic="ARR", route=None))
            send(alert_rec("LOST_CONTACT", "silent 90s, last track 120 deg", remote=False, traffic="ARR", route=None))
            fly(mon, feed, clock, "738062", path(32.3, 34.5, [180] * 3, [9000] * 3), flight="ELY5064")
            body = feed.learned[0][0]
            self.assertEqual([a[3] for a in body["_alerts"]], ["EMERGENCY"])   # LOST_CONTACT: a Telegram-skip kind
            self.assertEqual(body["_alerts"][0][:3], ["8965d1", "FZ1073", "FDB1073"])
            self.assertIn("ELY5064", body)                                       # the callsigns as before
            self.assertEqual(mon.notifier.board_alerts, [])                      # sent: not again
            feed.limited.add("/learn")
            send(alert_rec("SHARP_TURN", "x", minute=5, remote=False, traffic="ARR", route=None))
            for _ in range(8):
                step(mon, clock)
            self.assertEqual(len(mon.notifier.board_alerts), 1)                  # the relay refused: kept

    def test_a_failing_relay_does_not_stop_the_poll(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"RELAY_TOKEN": "s3cret"}):
            mon, feed, clock, alerts = make(["--share-interval", "10"])
            feed.limited.add("/learn")
            fly(mon, feed, clock, "738062", path(32.3, 34.5, [180] * 4, [9000] * 4), flight="ELY5064")
            self.assertIn("738062", mon.tracks)                         # still polled every cycle
            self.assertGreater(sum(1 for m, p in feed.calls if "/point/" in p), 3)


class WobbleTests(unittest.TestCase):
    """ET404 (ET-BAL, B38M) levelling off at 10,000 ft east of TLV, 5 Nov 2026: 150 ft up and down at +-640 ft/min, slowing to
    250 kt, was "altitude going up and down ... JT610, ET302 before their crashes" on Telegram. The readings every 10 s, from its trace."""
    ALT_RATE = [(10925, -2112), (10600, -1856), (10300, -1344), (10150, -384), (10075, -384), (10000, -448), (9950, -384),
                (9875, -640), (9825, 64), (9850, 640), (9950, 384), (9975, 128), (9960, -64), (9950, -64), (9950, -384),
                (9850, -576), (9825, -64), (9825, 0), (9850, 320), (9950, 448), (9975, -64)]

    def run_it(self, top):
        mon, feed, clock, alerts = with_routes()
        mon.routes["ETH404"] = (clock(), "HAAB-LLBG")
        rows = [(alt, top if rate == 640 else rate) for alt, rate in self.ALT_RATE]
        states = path(31.86, 35.82, [292] * len(rows), [alt for alt, _ in rows], gs=260)
        states = [{**st, "baro_rate": rate} for st, (_, rate) in zip(states, rows)]
        fly(mon, feed, clock, "040235", states, flight="ETH404", r="ET-BAL", t="B38M", category="A3")
        return kinds(alerts)

    def test_a_shallow_oscillation_at_a_level_off_is_not_a_wobble(self):
        self.assertNotIn("ALTITUDE_WOBBLE", self.run_it(640))

    def test_the_same_altitudes_at_fz1073s_rate_are(self):
        self.assertEqual(self.run_it(832).count("ALTITUDE_WOBBLE"), 1)


class AbortedLandingTests(unittest.TestCase):
    """A go-around from very near the ground: ELY834 and ETD5SM at TLV (2026). The start is 4 nm E of the field, flying W."""

    def run_it(self, low=150, ground=None, route="LHBP-LLBG", field=True, geo=None, **extra):
        mon, feed, clock, alerts = with_routes()
        if route:
            mon.routes["WZZ123"] = (clock(), route)
        if field:
            mon.standing.fields = [(32.0114, 34.8867, "LLBG")]
            mon.standing.elev = {"LLBG": 135}
            mon.standing.all_fields = lambda: mon.standing.fields
        ident = dict(flight="WZZ123", r="HA-LXA", t="A320", category="A3", **extra)
        start = fw.destination(32.0114, 34.8867, 90, 4)
        down = [low + 125 * (10 - i) for i in range(10)]
        states = path(start[0], start[1], [270] * 10, down, gs=150)
        if ground is not None:
            states += [dict(lat=32.0114, lon=34.87, alt_baro="ground", gs=gs, track=270) for gs in ground]
        states += path(32.0114, 34.86, [270] * 12, [(135 if ground is not None else low) + 300 * (i + 1) for i in range(12)],
                       gs=160)
        if geo is not None:
            states = [{**st, "alt_geom": st["alt_baro"] + geo} for st in states]
        fly(mon, feed, clock, "471234", states, **ident)
        return mon, alerts

    def test_from_very_near_the_ground_alerts_once_and_is_no_anomaly(self):
        mon, alerts = self.run_it()
        self.assertEqual(kinds(alerts).count("ABORTED_LANDING"), 1)
        self.assertFalse(mon.hot(mon.tracks["471234"]))
        self.assertTrue(mon.tracks["471234"].followed)

    def test_higher_up_it_does_not(self):
        """UAE9648 at Amsterdam came down to 1,286 ft above the field; 300 ft is the limit."""
        self.assertNotIn("ABORTED_LANDING", kinds(self.run_it(low=500)[1]))

    def test_a_touch_at_speed_alerts_a_stop_does_not(self):
        self.assertIn("ABORTED_LANDING", kinds(self.run_it(low=300, ground=[120, 110, 120])[1]))
        self.assertNotIn("ABORTED_LANDING", kinds(self.run_it(low=300, ground=[120, 50, 30, 50, 120])[1]))

    def test_a_flight_nobody_scheduled_is_only_logged(self):
        self.assertNotIn("ABORTED_LANDING", kinds(self.run_it(route=None)[1]))

    def test_a_military_aircraft_is_only_logged(self):
        self.assertNotIn("ABORTED_LANDING", kinds(self.run_it(dbFlags=1)[1]))

    def test_without_the_fields_heights_only_a_touch_counts(self):
        self.assertNotIn("ABORTED_LANDING", kinds(self.run_it(field=False)[1]))
        self.assertIn("ABORTED_LANDING", kinds(self.run_it(low=300, ground=[120, 110, 120], field=False)[1]))

    def test_gps_altitude_corrects_the_weather(self):
        """Low pressure: 500 ft by the standard setting is 150 ft above the field by GPS."""
        self.assertIn("ABORTED_LANDING", kinds(self.run_it(low=500, geo=-350)[1]))


class HoldingTests(unittest.TestCase):
    def test_s_turn_is_not_a_course_change(self):
        """6H254, 6 Oct 2026: 148 -> 76 -> 175 deg at FL320 approaching TLV (vectoring)."""
        mon, feed, clock, alerts = make(["--no-routes"])
        tracks = [148] * 8 + [148 - 6 * i for i in range(1, 13)] + [76 + 8 * i for i in range(1, 13)] + [172] * 20
        fly(mon, feed, clock, "4a0481", path(33.8, 32.9, tracks, [32000] * len(tracks)), flight="ISR254")
        self.assertNotIn("COURSE_CHANGE", kinds(alerts))

    def test_holding_pattern_is_not_a_course_change(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "4a0482", racetrack(4), flight="ISR724")
        self.assertEqual(kinds(alerts), [])

    def test_delay_orbit_of_an_arrival_is_quiet(self):
        """BBG251, 6 Oct 2026: a 360-deg orbit ~60 nm out, then on towards TLV (no COURSE_CHANGE,
        no OFF_COURSE for the outbound half)."""
        mon, feed, clock, alerts = with_board([board_row("BZ", "251", "A", local_time(Clock(), 1), "BCN")])
        tracks = ([143] * 8 + [143 + 12 * i for i in range(1, 15)] + [313] * 7    # out, away from TLV (70 s)
                  + [313 + 12 * i for i in range(1, 15)] + [120] * 20)                # and back in
        fly(mon, feed, clock, "4d2251", path(32.9, 33.5, tracks, [14000] * len(tracks), gs=300),
            flight="BBG251", r="9H-SHO", t="B738")
        self.assertEqual(kinds(alerts), [])

    def test_hold_entry_with_a_long_outbound_leg_is_quiet(self):
        """6 Dec 2026: 18 course reversals on Telegram, mostly TLV arrivals 40-90 nm NW at FL100-230 turning onto a
        hold's outbound leg (LY872 129 -> 200 deg, then "flying away from its destination" heading 315), reported once
        the new track held 2 min. Now a reversal waits TURN_LOOP_S from its start: the turn back inbound drops it."""
        got = {}
        for loop_s in (0, fw.TURN_LOOP_S):
            mon, feed, clock, alerts = with_board([board_row("LY", "872", "A", local_time(Clock(), 1), "FRA")])
            tracks = ([135] * 8 + [135 + 12 * i for i in range(1, 16)] + [315] * 15  # out, away from TLV (150 s)
                      + [315 + 12 * i for i in range(1, 16)] + [135] * 30)           # and back in
            with mock.patch.object(fw, "TURN_LOOP_S", loop_s):
                fly(mon, feed, clock, "4d2872", path(32.45, 33.95, tracks, [12000] * len(tracks), gs=280),
                    flight="ELY872", r="4X-EKO", t="B738")
            got[loop_s] = kinds(alerts)
        self.assertEqual(got[fw.TURN_LOOP_S], [])
        self.assertIn("COURSE_CHANGE", got[0])  # (as sent before)

    def test_airliner_holding_unusually_long(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "4a0483", racetrack(17), flight="ISR724")  # 68 min
        holds = [a["message"] for a in alerts if a["kind"] == "HOLDING"]
        self.assertEqual(len(holds), 2, holds)  # after 30 and 60 min
        self.assertRegex(holds[0], r"circling for 3\d min")
        self.assertNotIn("COURSE_CHANGE", kinds(alerts), "turns in a hold are never reversals, also when hot")

    def test_military_and_non_airline_holding_is_their_job(self):
        for ident in ({"flight": "SHUFL", "dbFlags": 1}, {"flight": "4XCJA"}):
            mon, feed, clock, alerts = make(["--no-routes"])
            fly(mon, feed, clock, "738bed", racetrack(10), **ident)
            self.assertNotIn("HOLDING", kinds(alerts), ident)


class LandingTests(unittest.TestCase):
    TLV = (32.0114, 34.8867)

    def on_ground(self, mon, feed, clock, flight, minutes, step_s=60):
        for _ in range(int(minutes * 60 / step_s)):
            fly(mon, feed, clock, "48af08", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=0,
                                                  track=90)], dt=step_s, flight=flight, r="SP-LVI", t="B38M")

    def test_departure_landing_back_alerts_once(self):
        mon, feed, clock, alerts = with_board([board_row("LO", "4", "D", local_time(Clock(), 0), "WAW")])
        self.on_ground(mon, feed, clock, "LOT4", 3)
        out = path(*self.TLV, [270] * 40 + [90] * 40, [20000] * 80)  # 50 nm out and back
        fly(mon, feed, clock, "48af08", out, flight="LOT4", r="SP-LVI", t="B38M")
        self.on_ground(mon, feed, clock, "LOT4", 20)
        self.assertEqual(kinds(alerts, "48af08").count("RETURNED"), 1, kinds(alerts))

    def test_arrival_turning_around_as_a_departure_is_not_returned(self):
        """LOT7MA landed at TLV; 1.5 h later the parked aircraft was LOT4CG, a departure."""
        mon, feed, clock, alerts = with_board([board_row("LO", "7", "A", local_time(Clock(), 0), "WAW"),
                                               board_row("LO", "4", "D", local_time(Clock(), 2), "WAW")])
        start = fw.destination(*self.TLV, 270, 60)
        fly(mon, feed, clock, "48af08", path(*start, [90] * 48, [20000] * 48), flight="LOT7",
            r="SP-LVI", t="B38M")
        self.on_ground(mon, feed, clock, "LOT7", 30)
        self.on_ground(mon, feed, clock, "LOT4", 60)
        self.assertNotIn("RETURNED", kinds(alerts, "48af08"))


AMMAN_SPOOF = (31.7171, 35.9993)  # 6 Oct 2026: aircraft at cruise reported motionless here


def frozen(alt=35000):
    return dict(lat=AMMAN_SPOOF[0], lon=AMMAN_SPOOF[1], alt_baro=alt, track=0, gs=0.7, baro_rate=0)


class SpoofingTests(unittest.TestCase):
    def run_flights(self, mon, feed, clock, flights, steps):
        """flights: hex -> (states per step or None when not heard, ident)."""
        for i in range(steps):
            feed.local = set()
            for hexid, (states, ident) in flights.items():
                st = states[i] if i < len(states) else None
                if st is None:
                    feed.aircraft.pop(hexid, None)
                    continue
                feed.aircraft[hexid] = {**st, "flight": ident.ljust(8), "r": "SX-" + hexid[-3:].upper(), "t": "A320"}
                feed.local.add(hexid)
            step(mon, clock)

    def test_mass_spoofing_is_one_labelled_episode(self):
        """Three airliners frozen at one point for 3 min, then on their real courses again."""
        mon, feed, clock, alerts = make(["--no-routes"])
        flights = {}
        for k, (hexid, start) in enumerate((("4ba001", 0), ("4ba002", 6), ("4ba003", 12))):
            states = path(32.6 + 0.1 * k, 33.9, [300] * 60, [35000] * 60)
            for i in range(12 + start, 30 + start):  # 3 min motionless, starting 0 / 1 / 2 min apart
                states[i] = frozen()
            flights[hexid] = (states, f"TST10{k}")
        self.run_flights(mon, feed, clock, flights, 60)
        spoof = [a for a in alerts if a["kind"] == "GPS_SPOOFING"]
        self.assertEqual(len(spoof), 1, [a["message"] for a in spoof])
        label = spoof[0]["message"].split(":")[0]
        self.assertRegex(label, r"^spoof-\d{8}T\d{4}Z$")
        self.assertEqual(spoof[0]["spoof"], label)
        noise = {"LOST_CONTACT", "POSITION_JUMP", "COURSE_CHANGE", "SHARP_TURN", "OFF_COURSE", "TOWARD_ISRAEL"}
        self.assertEqual([a for a in alerts if a["kind"] in noise], [])
        for _ in range(100):  # 16+ min without spoofed reports: the episode ends, once
            step(mon, clock)
        ended = [a for a in alerts if a["kind"] == "GPS_SPOOFING" and "ended" in a["message"]]
        self.assertEqual(len(ended), 1)
        self.assertIn(f"{label} ended: 3 aircraft", ended[0]["message"])

    def test_single_frozen_aircraft_raises_no_position_alerts(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(32.6, 33.9, [300] * 40, [35000] * 40)
        states[12:30] = [frozen()] * 18
        self.run_flights(mon, feed, clock, {"4ba004": (states, "TST104")}, 40)
        self.assertEqual(kinds(alerts), [], "one aircraft is not an episode; its fake reports are ignored")

    def test_upset_with_low_ground_speed_is_not_spoofing(self):
        """A deep stall: 40 kt over the ground but falling 15,000 ft/min - a real emergency."""
        mon, feed, clock, alerts = make(["--no-routes"])
        alts = [35000 - 2500 * i for i in range(9)]
        states = path(32.6, 33.9, [300] * 9, alts, gs=40)[:-1]  # (path()'s last point has no rate)
        self.run_flights(mon, feed, clock, {"4ba005": (path(32.6, 33.9, [300] * 6, [35000] * 6) + states, "TST105")}, 14)
        self.assertIn("VERTICAL_RATE", kinds(alerts))
        self.assertNotIn("GPS_SPOOFING", kinds(alerts))
        self.assertFalse(mon.tracks["4ba005"].spoof)

    def test_hovering_helicopter_is_not_spoofing(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        hover = [dict(lat=32.6, lon=34.6, alt_baro=6000, track=0, gs=0, baro_rate=0, category="A7")] * 20
        self.run_flights(mon, feed, clock, {"738a07": (hover, "4XBHA")}, 20)
        self.assertFalse(mon.tracks["738a07"].spoof)
        self.assertEqual(len(mon.tracks["738a07"].samples), 20)


class MlatTests(unittest.TestCase):
    def test_mlat_report_with_the_aircrafts_spoofed_velocity_is_not_frozen(self):
        """MLAT position, but gs / track copied from the aircraft (0.7 kt, 0 deg): not spoofed."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(32.0, 34.8, [270] * 10, [12000] * 10, gs=270)
        states = [{**st, "gs": 0.7, "track": 0, "type": "mlat", "mlat": ["lat", "lon"]} for st in states]
        fly(mon, feed, clock, "46b828", states, flight="AEE925", r="SX-NAE", t="A21N")
        t = mon.tracks["46b828"]
        self.assertFalse(t.spoof)
        self.assertTrue(all(x.mlat and x.gs is None and x.track is None for x in t.samples))

    def test_spoofed_flight_follows_its_mlat_fixes(self):
        """AEE925, 6 Oct 2026: climbing out of TLV with GPS spoofed (frozen at Amman, then drifting
        far away at believable speeds) while MLAT followed the real departure."""
        mon, feed, clock, alerts = make(["--no-routes"])
        real = path(32.0, 34.7, [287] * 30, [8000 + 300 * i for i in range(30)], gs=280)
        states = []
        for i, st in enumerate(real):
            if i < 4:
                states.append(st)
            elif i in (4, 5):
                states.append(frozen(st["alt_baro"]))                       # GPS: motionless at Amman
            elif i % 2 or i == 6:
                states.append({**st, "type": "mlat", "mlat": ["lat", "lon"]})  # MLAT: the real path
            else:
                states.append({**st, "lat": 31.7, "lon": 36.4 + 0.02 * i})      # GPS: drifting, 150 km off
        fly(mon, feed, clock, "46b828", states, flight="AEE925", r="SX-NAE", t="A21N")
        t = mon.tracks["46b828"]
        self.assertTrue(t.spoof)
        self.assertNotIn("POSITION_JUMP", kinds(alerts))
        self.assertTrue(all(x.lon < 35 for x in t.samples), "only real positions in the track")

    def test_an_mlat_fix_out_of_reach_is_no_reference(self):
        """BDK27, 5 Nov 2026: FL199 W-bound 55 nm W of TLV, one report at 'under 50 kt' (an episode of
        its own), then one MLAT fix 1 nm from TLV. Its true GPS reports were dropped against that fix
        for 3 min and its 7700 went out '1 nm NW of TLV'."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(32.069, 34.168, [288] * 20, [19925] * 20, gs=313)
        states[6] = {**states[6], "gs": 20}
        states[7] = {**states[7], "lat": 32.019, "lon": 34.870, "type": "mlat", "mlat": ["lat", "lon"]}
        for i in range(12, 20):
            states[i] = {**states[i], "squawk": "7700"}
        fly(mon, feed, clock, "738685", states, flight="BDK27", r="", t="")
        t = mon.tracks["738685"]
        self.assertTrue(t.spoof)
        em = [a for a in alerts if a["kind"] == "EMERGENCY"]
        self.assertEqual(len(em), 1)
        self.assertLess(em[0]["lon"], 34.2, "placed where the aircraft was, not at the MLAT fix")
        self.assertEqual(t.last.lon, states[-1]["lon"])


class FlightImageTests(unittest.TestCase):
    """tools/flight_image.py: which flight, what is drawn. No network."""
    @staticmethod
    def rows():
        air = [(1000.0 + 30 * i, 40.0, -3.0 + 0.05 * i, 30000) for i in range(100)]
        next_leg = [(20000.0 + 30 * i, 40.0, 2.0 - 0.05 * i, 31000) for i in range(100)]
        return air + [(4010.0, 40.0, 2.0, "ground")] + next_leg

    def test_the_leg_of_the_alert_with_its_landing(self):
        pts = fi.leg_at(self.rows(), 2000)
        self.assertEqual((pts[0][0], pts[-1][0], pts[-1][3]), (1000.0, 4010.0, 0))
        self.assertAlmostEqual(pts[0][3], 30000 * 0.3048)
        self.assertEqual(fi.leg_at(self.rows(), 21000)[0][0], 20000.0)  # (the next leg is another flight)
        self.assertEqual(fi.leg_at(self.rows(), 1e6), [])

    def test_a_gap_spent_flying_stays_in_the_leg_a_stop_does_not(self):
        fly_on = [(1000.0, 40.0, 0.0, 30000), (1030.0, 40.0, 0.1, 30000), (2000.0, 40.0, 1.8, 30000), (2030.0, 40.0, 1.9, 30000)]
        self.assertEqual(len(fi.leg_at(fly_on, 1000)), 4)
        stopped = fly_on[:2] + [(9000.0, 40.0, 0.2, 5000), (9030.0, 40.0, 0.3, 6000)]
        self.assertEqual(len(fi.leg_at(stopped, 1000)), 2)
        # BDK27, 5 Nov 2026: unheard 15 min between 18,000 and 10,625 ft, 13 nm: no time to land and climb back
        slow = [(1000.0, 32.46, 33.0, 18000), (1030.0, 32.46, 32.83, 18000), (1909.0, 32.41, 33.09, 10625),
                (1939.0, 32.41, 33.1, 10625)]
        self.assertEqual(len(fi.leg_at(slow, 1000)), 4)

    def test_full_and_recent_are_one_trace(self):
        traces = {"full": {"timestamp": 1000, "trace": [[0, 40, 3, 30000], [30, None, None, 30000], [60, 40, 3.1, 30000]]},
                  "recent": {"timestamp": 1050, "trace": [[10, 40, 3.1, 30000], [20, 40, 3.2, "ground"]]}}
        rows = fi.read_trace("347605", lambda url: traces["full" if "trace_full_347605" in url else "recent"])
        self.assertEqual([r[0] for r in rows], [1000, 1060, 1070])
        self.assertEqual(rows[-1][3], "ground")

    def test_alerts_together_are_one_label(self):
        got = fi.group_alerts([("off course", 1793694720), ("course reversal", 1793694720), ("diversion", 1793697086)])
        self.assertEqual(len(got), 2)
        self.assertIn("off course", got[0][1])
        self.assertIn("course reversal", got[0][1])

    def test_the_close_up_is_about_the_emergency_else_the_most_alerts(self):
        h = 3600
        self.assertIsNone(fi.region_of_interest([], []))
        al = [("course reversal", 0), ("off course", 60), ("emergency", 5 * h), ("sharp turn", 9 * h), ("off course", 9 * h + 60), ("diversion", 9 * h + 120)]
        self.assertEqual(fi.region_of_interest([], al), (5 * h - fi.ROI_PAD_S, 5 * h + fi.ROI_PAD_S))
        self.assertEqual(fi.region_of_interest([], [x for x in al if x[0] != "emergency"]), (9 * h - fi.ROI_PAD_S, 9 * h + 120 + fi.ROI_PAD_S))

    @staticmethod
    def ly859():
        """LY859 (4X-EKZ, TLV -> FRA, 9 Nov 2026) over Romania: 85 nm north for 19 s, then 30 s at Lima, Peru."""
        on = [(1000.0 + 10 * i, 46.5 + 0.012 * i, 24.3 - 0.01 * i, 11600) for i in range(8)]
        north = [(1090.0 + 2 * i, 47.95, 23.27, 11600) for i in range(5)]
        lima = [(1110.0 + 2 * i, -12.03, -77.05 + 0.001 * i, 11600) for i in range(10)]
        back = [(1180.0 + 10 * i, 46.65 + 0.012 * i, 24.13 - 0.01 * i, 11600) for i in range(8)]
        return on + north + [(1105.0, 46.62, 24.15, 11600)] + lima + back

    def test_positions_out_of_reach_are_bad(self):
        pts = self.ly859()
        self.assertEqual(sorted(fi.off_track(pts)), list(range(8, 13)) + list(range(14, 24)))
        # flying on from there for over 10 min: that is where it went (the reports before it were the bad ones)
        moved = pts[:8] + [(1100.0 + 60 * i, 48.5 + 0.125 * i, 23.0, 11600) for i in range(15)]
        self.assertEqual(fi.off_track(moved), set())
        self.assertEqual(fi.off_track([]), set())

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "needs Pillow")
    def test_bad_positions_are_drawn_and_left_out_of_the_map(self):
        self.assertEqual(fi.render(self.ly859(), [("landed elsewhere", 1250.0)], "LY859", "y")[:2], b"\xff\xd8")

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "needs Pillow")
    def test_a_long_flight_with_a_close_up_draws_too(self):
        pts = [(1000.0 + 60 * i, 40.0, -30.0 + 0.2 * i, 10000.0) for i in range(300)]
        self.assertEqual(fi.render(pts, [("emergency", 1000.0 + 60 * 250)], "x", "y")[:2], b"\xff\xd8")

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "needs Pillow")
    def test_it_draws_a_jpeg(self):
        pts = fi.leg_at(self.rows(), 2000)
        jpeg = fi.render(pts, [("diversion", 2000)], "UX1301  MAD \u2192 TLV", "sub")
        self.assertEqual(jpeg[:2], b"\xff\xd8")


class AllPublished(unittest.TestCase):
    """For tests of what a check detects, on flights whose alerts are otherwise only logged (fw.PUBLISH)."""
    def setUp(self):
        patcher = mock.patch.dict(fw.PUBLISH, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)


class TrustedSpeedTests(AllPublished):
    def test_spoofed_low_speed_does_not_make_a_climb_steep(self):
        """QTR94R, 6 Oct 2026: B789 at FL390 'at' 147 kt during spoofing, reporting +12,224 ft/min
        while climbing normally. The altitude history unmasks the rate as a glitch - but judged with
        the fake speed, even the real climb looked steep enough to confirm it."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(32.6, 33.9, [300] * 15, [37000 + 300 * i for i in range(15)], gs=480)
        # positions move at 480 kt, reported 117; reported rate +12,224 ft/min, real climb 1,800
        states = [{**st, "gs": 117, "baro_rate": 12224} for st in states]
        fly(mon, feed, clock, "4ba020", states, flight="QTR94R", r="A7-BHA", t="B789")
        self.assertNotIn("VERTICAL_RATE", kinds(alerts))

    def test_speeding_up_into_a_dive_is_trusted_at_once(self):
        """4XDAN (P750), 10 Oct 2026: ~55 kt at 11,500 ft, then a dive at 140-155 kt and -5,600
        ft/min. Averaged over the last minute, positions gave 67 kt against the reported 138 kt,
        so the speed was distrusted and the alert came 30 s late, on its last sample before going
        out of coverage. Speed changes: the average must lie between the speeds at both ends."""
        mon, feed, clock, alerts = make(["--no-routes"])
        slow = path(31.36, 35.387, [185] * 6, [11800 - 50 * i for i in range(6)], gs=55)
        lat, lon = fw.destination(slow[-1]["lat"], slow[-1]["lon"], 185, 55 * 20 / 3600)
        dive = path(lat, lon, [190] * 5, [10600 - 930 * i for i in range(5)], gs=140)
        fly(mon, feed, clock, "739215", slow, flight="4XDAN", r="4X-DAN", t="P750")
        clock.t += 10  # a poll lost to HTTP 429
        fly(mon, feed, clock, "739215", dive[:1], flight="4XDAN", r="4X-DAN", t="P750")
        self.assertEqual(kinds(alerts), ["VERTICAL_RATE"])


def lift(gs_run=55, gs_dive=150, run_reported=None):
    """A skydiving lift like 4XDAN's: a 2-min jump run at ~11,800 ft, then -5,600 ft/min."""
    run = path(31.36, 35.387, [185] * 12, [11800 - 40 * i for i in range(12)], gs=gs_run)
    if run_reported is not None:
        run = [{**st, "gs": run_reported} for st in run]
    lat, lon = fw.destination(run[-1]["lat"], run[-1]["lon"], 185, gs_run * 10 / 3600)
    return run + path(lat, lon, [190] * 4, [11300 - 930 * i for i in range(4)], gs=gs_dive)


def trace_rows(t0, states, dt=10, squawk=None):
    """path() states as readsb trace rows from time t0, `dt` s apart; the squawk in the details."""
    return [[t0 + i * dt, st["lat"], st["lon"], st["alt_baro"], st["gs"], st["track"], 0, st["baro_rate"],
             {"squawk": squawk} if squawk and i == 0 else None, "adsb_icao"] for i, st in enumerate(states)]


class RecentTraceTests(AllPublished):
    """The feed's recent trace (TRACE_RECENT) fills what our polls missed: 4XDAN, 10 Oct 2026, dives at
    08:55 and 10:17 IDT went unalerted while the API refused half the polls (HTTP 429)."""

    def dive_after_a_gap(self, argv=(), gap=100):
        """Polled on its jump run, then 100 s of refused polls, then one poll mid-dive (-17 deg): no
        report of ours 15-90 s before it to back the rate."""
        mon, feed, clock, alerts = make(["--no-routes", *argv])
        run = path(31.36, 35.387, [185] * 7, [11800 - 40 * i for i in range(7)], gs=55, dt=10)
        lat, lon = fw.destination(run[-1]["lat"], run[-1]["lon"], 185, 55 * 10 / 3600)
        dive = path(lat, lon, [190] * 47, [11500 - 150 * i for i in range(47)], gs=145, dt=2)
        t0 = clock()
        feed.traces["739215"] = trace_rows(t0, run) + trace_rows(t0 + 70, dive, dt=2)
        ident = dict(flight="4XDAN", r="4X-DAN", t="P750", category="A1")
        fly(mon, feed, clock, "739215", run[:6], **ident)   # polls up to t0+50 (clock: t0+60)
        clock.t += gap                                       # refused polls, t0+60 .. t0+150
        fly(mon, feed, clock, "739215", [dive[(gap - 10) // 2]], **ident)  # e.g. t0+160: -4,500 ft/min, 145 kt
        return alerts

    def test_missing_altitude_history_is_read_from_the_trace(self):
        alerts = self.dive_after_a_gap()
        self.assertEqual(kinds(alerts), ["VERTICAL_RATE"])
        self.assertRegex(alerts[0]["message"], r"DESCENT -4500 ft/min, -1\d\.\d deg .*\(history: -4\d{3} ft/min\)")

    def test_without_the_trace_it_waits_for_history(self):
        self.assertEqual(kinds(self.dive_after_a_gap(["--trace-url", ""])), [])

    def test_history_may_be_up_to_90_s_old(self):
        """No trace, last report 60 s old (08:55 IDT: the reports 30-45 s back were missing)."""
        self.assertEqual(kinds(self.dive_after_a_gap(["--trace-url", ""], gap=50)), ["VERTICAL_RATE"])

    def refused_after_the_jump_run(self, argv=()):
        """Polled on its jump run; then the API answers only 429 while it dives (in the trace)."""
        mon, feed, clock, alerts = make(["--no-routes", *argv])
        run = path(31.36, 35.387, [185] * 7, [11800 - 40 * i for i in range(7)], gs=55, dt=10)
        lat, lon = fw.destination(run[-1]["lat"], run[-1]["lon"], 185, 55 * 10 / 3600)
        dive = path(lat, lon, [190] * 30, [11500 - 150 * i for i in range(30)], gs=145, dt=2)
        t0 = clock()
        feed.traces["739215"] = trace_rows(t0, run) + trace_rows(t0 + 70, dive, dt=2)
        fly(mon, feed, clock, "739215", run[:6], flight="4XDAN", r="4X-DAN", t="P750", category="A1")
        feed.limited = {"/v2/point"}
        for _ in range(7):  # t0+60 .. t0+120: refused or skipped (cooling down)
            step(mon, clock)
        return alerts, t0

    def test_fallback_reads_the_watch_list_while_the_api_refuses_us(self):
        alerts, t0 = self.refused_after_the_jump_run()
        self.assertEqual(kinds(alerts), ["VERTICAL_RATE"])
        self.assertTrue(alerts[0]["from_trace"])
        when = datetime.fromisoformat(alerts[0]["time"].replace("Z", "+00:00")).timestamp()
        self.assertLessEqual(when, t0 + 100)  # data time, mid-dive, before the API answers again

    def test_no_fallback_without_the_trace(self):
        alerts, _ = self.refused_after_the_jump_run(["--trace-url", ""])
        self.assertEqual(kinds(alerts), [])

    def test_hot_flight_squawk_during_refusals(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(32.4, 34.4, [200] * 12, [20000] * 12, gs=300)
        t0 = clock()
        feed.traces["738001"] = trace_rows(t0, states[:6]) + trace_rows(t0 + 60, states[6:], squawk="7700")
        fly(mon, feed, clock, "738001", states[:6], flight="ELY315")
        mon.tracks["738001"].hot_until = clock() + 3600  # it alerted before
        feed.limited = {"/v2/point"}
        for _ in range(4):
            step(mon, clock)
        self.assertEqual(kinds(alerts), ["EMERGENCY"])
        self.assertIn("missed by our polls", alerts[0]["message"])

    def vanish(self, trace_more):
        """Cruising locally, then gone from the API; its trace has 30 s more (squawk 7700) or not."""
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local.add("999999")
        feed.aircraft["999999"] = airborne(31.0, 34.0, 20000, flight="KEEP1")
        states = path(32.4, 34.4, [200] * 10, [20000] * 10, gs=300)
        t0 = clock()
        feed.traces["738001"] = trace_rows(t0, states[:5]) + (trace_rows(t0 + 50, states[5:8], squawk="7700")
                                                              if trace_more else [])
        fly(mon, feed, clock, "738001", states[:5], flight="ELY315")
        feed.local.discard("738001")
        del feed.aircraft["738001"]
        for _ in range(30):
            step(mon, clock)
        return alerts

    def test_reports_missed_by_our_polls_go_through_the_checks(self):
        alerts = self.vanish(trace_more=True)
        self.assertEqual(kinds(alerts)[:2], ["EMERGENCY", "LOST_CONTACT"])
        self.assertTrue(alerts[0]["from_trace"])
        self.assertIn("missed by our polls", alerts[0]["message"])
        self.assertEqual(alerts[0]["time"], fw.time.strftime("%Y-%m-%dT%H:%M:%SZ", fw.time.gmtime(Clock().t + 50)))
        self.assertIn(f"{alerts[1]['lat']:.4f}", f"{fw.destination(32.4, 34.4, 200, 300 * 70 / 3600)[0]:.4f}")

    def test_silence_confirmed_by_the_trace(self):
        alerts = self.vanish(trace_more=False)
        self.assertEqual(kinds(alerts), ["LOST_CONTACT"])
        self.assertIn("the feed's own trace ends there too", alerts[0]["message"])
        self.assertFalse(alerts[0]["from_trace"])


class SkydiveTests(AllPublished):
    def test_jump_plane_dive_is_described(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "739215", lift(), flight="4XDAN", r="4X-DAN", t="P750", category="A1")
        self.assertEqual(kinds(alerts), ["VERTICAL_RATE"])
        self.assertIn("skydiving pattern, PAC 750XL: 55 kt at 11800 ft", alerts[0]["message"])
        self.assertEqual(alerts[0]["skydive"]["lift"], 1)

    def test_faster_jump_run_of_a_jump_plane(self):
        """4XDAN, 17 Oct 2026: a jump run at 87-104 kt, then -4,800 ft/min: a lift."""
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "739215", lift(gs_run=95), flight="4XDAN", r="4X-DAN", t="P750", category="A1")
        self.assertEqual(mon.tracks["739215"].skydive["lift"], 1)

    def test_airliner_flying_it_is_priority_5(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "738001", lift(), flight="ELY315", r="4X-EKT", t="B738")
        self.assertEqual(kinds(alerts)[0], "SKYDIVE_PATTERN")
        self.assertEqual(alerts[0]["priority"], 5)
        self.assertIn("an airliner (B738) flew a skydiving pattern", alerts[0]["message"])

    def test_large_aircraft_without_airline_callsign(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "738002", lift(), flight="4XABC", r="4X-ABC", t="E190")
        self.assertIn("a large aircraft (E190)", alerts[0]["message"])

    def test_military_paradrop_is_only_described(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "738003", lift(), flight="RCH123", r="", t="C30J", dbFlags=1)
        self.assertNotIn("SKYDIVE_PATTERN", kinds(alerts))

    def test_slow_speed_belied_by_positions_is_no_jump_run(self):
        """Spoofed / corrupted velocity: 'slow' while the positions move at 300 kt."""
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "738004", lift(gs_run=300, gs_dive=300, run_reported=70),
            flight="ELY316", r="4X-EKU", t="B738")
        self.assertNotIn("SKYDIVE_PATTERN", kinds(alerts))


class AltitudeSourceTests(unittest.TestCase):
    def test_gps_altitude_is_converted_to_barometric(self):
        """4XDAN, 10 Oct 2026: GPS altitude ~575 ft above barometric; one report with only the GPS
        value read as a 575-ft step within a second."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(31.36, 35.387, [190] * 6, [10000 - 100 * i for i in range(6)], gs=140)
        states = [{**st, "alt_geom": st["alt_baro"] + 575} for st in states]
        states[4] = {k: v for k, v in states[4].items() if k != "alt_baro"}
        fly(mon, feed, clock, "739215", states[:5], flight="4XDAN", r="4X-DAN", t="P750")
        self.assertEqual(mon.tracks["739215"].last.alt, 9600)


class IntegrityTests(unittest.TestCase):
    def test_jammed_but_on_track_is_still_watched(self):
        """GPS jammed: NIC 0, the aircraft navigates on inertial - positions roughly right."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = [{**st, "nic": 0, "nac_p": 0} for st in path(32.6, 33.9, [300] * 20, [35000] * 20)]
        fly(mon, feed, clock, "4ba010", states, flight="TST110")
        self.assertEqual(kinds(alerts), [])
        self.assertEqual(len(mon.tracks["4ba010"].samples), 20)

    def test_untrusted_position_out_of_reach_is_dropped(self):
        """AEE925: NIC 0 on a fake position 787 km away, NIC 8 again on the real track."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = [{**st, "nic": 8} for st in path(32.6, 33.9, [300] * 12, [35000] * 12)]
        states[6] = {**states[6], "lat": 31.73, "lon": 36.4, "nic": 0, "nac_p": 0}
        fly(mon, feed, clock, "4ba011", states, flight="TST111")
        self.assertNotIn("POSITION_JUMP", kinds(alerts))
        self.assertTrue(all(x.lon < 34 for x in mon.tracks["4ba011"].samples))

    def test_healthy_nic_at_the_fake_place_is_dropped_too(self):
        """J221 (GYD -> TLV, 23 Nov 2026): NIC-0 positions at a fake place 90 nm N of its approach were dropped, then one
        there with NIC > 0 entered the track ("Probably landing at BEY"). It continues the dropped ones, out of reach of
        the last trusted position: dropped. The real track afterwards is taken again."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = [{**st, "nic": 8} for st in path(32.6, 33.9, [300] * 16, [35000] * 16)]
        for i in (6, 7, 8):
            states[i] = {**states[i], "lat": 33.427, "lon": 35.446, "nic": 0 if i < 8 else 7}
        fly(mon, feed, clock, "4ba015", states, flight="TST115")
        self.assertTrue(all(x.lon < 34 for x in mon.tracks["4ba015"].samples))
        self.assertEqual(len(mon.tracks["4ba015"].samples), 13)

    def test_nic_drops_together_are_one_episode(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        hexes = ["4ba012", "4ba013", "4ba014"]
        tracks = {h: path(32.4 + 0.2 * k, 33.9, [300] * 160, [35000] * 160) for k, h in enumerate(hexes)}
        for i in range(160):
            feed.local = set(hexes)
            for k, h in enumerate(hexes):
                bad = 6 + 3 * k <= i < 40  # NIC 0 from 1 / 1.5 / 2 min to 6.5 min
                feed.aircraft[h] = {**tracks[h][i], "nic": 0 if bad else 8, "flight": f"TST11{k}  ",
                                    "r": "SX-" + h[-3:], "t": "A320"}
            step(mon, clock)
        gps = [a for a in alerts if a["kind"] == "GPS_DEGRADED"]
        self.assertEqual(len(gps), 2, [a["message"] for a in alerts])  # start, end
        self.assertRegex(gps[0]["message"], r"^gps-\d{8}T\d{4}Z: 3 aircraft")
        self.assertIn("ended", gps[1]["message"])
        self.assertEqual([k for k in kinds(alerts) if k != "GPS_DEGRADED"], [])


class SharpTurnGlitchTests(unittest.TestCase):
    def test_corrupted_velocity_reading_is_not_a_sharp_turn(self):
        """4X-CZF, 6 Oct 2026: straight on 131 deg at FL300, one reading 191 deg at a plausible
        449 kt (the live feed's copy of a corrupted message). Also THY6685 in the FZ1073 replay:
        a gentle climbing turn through 23 deg, one reading 255 deg."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(33.38, 32.87, [131] * 12, [30000] * 12, gs=450)
        states[6] = {**states[6], "track": 191}
        fly(mon, feed, clock, "73934e", states, flight="4XCZF", r="4X-CZF", t="H25B")
        self.assertNotIn("SHARP_TURN", kinds(alerts))

    def test_speed_its_positions_do_not_back_is_no_sharp_turn(self):
        """IZ98 (A321 LZ-EAM, HER -> TLV, 25 Oct 2026) at FL123 in GPS jamming: "128 -> 59 deg in 33 s at 675 kt
        (~53 deg bank)", NIC-0 positions next. Its positions moved at ~320 kt: ~34 deg, a normal turn."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = [{**s, "gs": 300} for s in path(32.4, 33.6, [128] * 6 + [105, 82, 59] + [59] * 5, [12350] * 14,
                                                 gs=320)]
        states[8] = {**states[8], "gs": 675}
        fly(mon, feed, clock, "452199", states, flight="AIZ098", r="LZ-EAM", t="A321")
        self.assertNotIn("SHARP_TURN", kinds(alerts))


    def test_turn_rate_its_positions_do_not_back_is_no_sharp_turn(self):
        """LY316 (B789, FL146, 26 Oct 2026): "7 -> 116 deg in 28 s at 316 kt (~48 deg bank)" from its reported tracks;
        ADS-B Exchange's trace has a steady 23-30 deg turn of 60 s. Here the track lags, then catches up; the
        positions turn at 2 deg/s (~30 deg). The same turn at 4 deg/s in both is a sharp turn."""
        got = {}
        for case, step in (("lagging track", 20), ("sharp", 40)):
            mon, feed, clock, alerts = make(["--no-routes"])
            heads = [7] * 4 + [7 + step * (i + 1) for i in range(5)] + [7 + step * 5] * 4
            states = path(32.4, 33.9, heads, [14600] * len(heads), gs=316)
            if case == "lagging track":
                for i in (4, 5, 6):
                    states[i] = {**states[i], "track": 7}
            fly(mon, feed, clock, "7380c4", states, flight="ELY316", r="4X-EDE", t="B789")
            got[case] = "SHARP_TURN" in kinds(alerts)
        self.assertEqual(got, {"lagging track": False, "sharp": True})

    def test_zig_zag_back_onto_its_course_is_no_sharp_turn(self):
        """4X-CZF (H25B, FL240, 27 Oct 2026): straight on 349 deg at 388 kt, it reported 58 deg at 551 kt for 22 s, the
        positions running off ENE, then 349 again where it would have been: "~48 deg bank". A real turn holds."""
        got = {}
        for case in ("glitch", "turned"):
            mon, feed, clock, alerts = make(["--no-routes"])
            if case == "glitch":
                states = path(32.33, 34.42, [349] * 14, [24000] * 14, gs=388)
                for i in (6, 7, 8):
                    lat, lon = fw.destination(states[5]["lat"], states[5]["lon"], 58, 551 * (i - 5) * 10 / 3600)
                    states[i] = {**states[i], "lat": lat, "lon": lon, "track": 58, "gs": 551}
            else:
                states = path(32.33, 34.42, [349] * 6 + [24, 58] + [58] * 6, [24000] * 14, gs=388)
            fly(mon, feed, clock, "73934e", states, flight="IZ98", r="4X-AGK", t="A321")  # (light ones: only logged)
            got[case] = kinds(alerts).count("SHARP_TURN")
        self.assertEqual(got, {"glitch": 0, "turned": 1})

    def test_a_sharp_turn_alone_makes_no_flight_hot(self):
        """VPCMV out of Amman, LY316 toward TLV (26 Oct 2026): hot from a SHARP_TURN, their routine turns went out as
        course reversals too."""
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "4002c5", path(31.9, 35.9, [250] * 3, [7000] * 3), flight="ELY316", r="4X-EDF", t="B789")
        t = mon.tracks["4002c5"]
        self.assertTrue(mon.alert(t, "SHARP_TURN", "339 -> 250 deg", force=True))
        self.assertFalse(mon.hot(t))

class GapAndDetourJumps(unittest.TestCase):
    """POSITION_JUMP beyond short hops: reappearing too far after a gap (THY1KG, 5 Oct 2026: 94 nm
    in 408 s, ~833 kt, over the Eastern Mediterranean) and one position off the track and back."""

    def reappear(self, nm, gap=300, **kw):
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(32.3, 34.0, [90] * 4, [30000] * 4)
        fly(mon, feed, clock, "4bb1e1", states, **kw)
        feed.local.discard("4bb1e1")
        last = feed.aircraft.pop("4bb1e1")
        for _ in range(gap // 10 - 1):
            step(mon, clock)
        lat, lon = fw.destination(last["lat"], last["lon"], 90, nm)
        fly(mon, feed, clock, "4bb1e1", path(lat, lon, [90] * 3, [30000] * 3), **kw)
        return [a["message"] for a in alerts if a["kind"] == "POSITION_JUMP"]

    def test_reappearing_too_far_after_a_gap(self):
        jumps = self.reappear(70)  # 70 nm in 300 s: ~840 kt average
        self.assertEqual(len(jumps), 1, jumps)
        self.assertIn("reappeared 70", jumps[0])

    def test_reappearing_where_it_could_have_flown_is_quiet(self):
        self.assertEqual(self.reappear(40), [])  # ~480 kt: just unheard

    def test_military_jets_keep_the_short_hop_limit(self):
        self.assertEqual(self.reappear(70, dbFlags=1), [])

    def test_one_position_off_the_track_and_back(self):
        """8 nm aside at 30 s samples: each hop ~1060 kt (under --max-speed), but via it the
        aircraft would average ~1060 kt while the direct track is 450 kt."""
        mon, feed, clock, alerts = make(["--no-routes"])
        states = path(32.3, 34.0, [90] * 8, [30000] * 8, dt=30)
        lat, lon = fw.destination(states[5]["lat"], states[5]["lon"], 0, 8)
        states[5] = {**states[5], "lat": lat, "lon": lon}
        fly(mon, feed, clock, "4bb1e1", states, dt=30)
        jumps = [a["message"] for a in alerts if a["kind"] == "POSITION_JUMP"]
        self.assertEqual(len(jumps), 1, jumps)
        self.assertIn("off the track, then back", jumps[0])


def board_row(callsign_iata, num, direction, when_local, other="?"):
    return {"CHOPER": callsign_iata, "CHFLTN": num, "CHAORD": direction, "CHSTOL": when_local,
            "CHPTOL": when_local, "CHLOC1": other, "CHLOC1D": other, "CHRMINE": "ON TIME"}


def with_board(rows, argv=()):
    mon, feed, clock, alerts = make(["--no-routes", "--rate", "60", *argv], with_schedule=True)
    mon.schedule.load(rows, datetime.fromtimestamp(clock(), mon.schedule.tz))
    return mon, feed, clock, alerts


def local_time(clock, hours):
    return datetime.fromtimestamp(clock() + hours * 3600, fw.ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%dT%H:%M")


class EmergencyStatusTests(unittest.TestCase):
    def test_lifeguard_is_a_medical_flight_not_an_emergency(self):
        """NJE417A set ADS-B status "lifeguard" (a medical / priority flight) over Germany: "Emergency status" on
        Telegram from one report (25 Oct 2026). Now MEDICAL_FLIGHT once, when held 20 s; a lone report only logged.
        The other statuses too, as EMERGENCY: ELY323 and BEL1UG "nordo" from one report each over Bavaria at squawk
        1000, nothing in ADS-B Exchange's trace (26 Oct 2026)."""
        got = {}
        for case, reports in (("held", 8), ("lone", 1), ("nordo", 1), ("nordo held", 8)):
            mon, feed, clock, alerts = make()
            em = "nordo" if case.startswith("nordo") else "lifeguard"
            states = [dict(st, emergency=em if i < reports else "none")
                      for i, st in enumerate(path(32.3, 34.3, [300] * 10, [35000] * 10))]
            fly(mon, feed, clock, "490d0b", states, flight="NJE417A", r="CS-CHK", t="CL35")
            got[case] = kinds(alerts, "490d0b")
        self.assertEqual(got, {"held": ["MEDICAL_FLIGHT"], "lone": [], "nordo": [], "nordo held": ["EMERGENCY"]})

    def test_status_held_at_squawk_1000_is_not_alerted(self):
        """LY327 (B738, TLV -> CDG) "downed" at FL380, 425 kt over Geneva on two reports 40 s apart, squawk 1000 (Europe's
        Mode S conspicuity code): EMERGENCY on Telegram (12 Nov 2026). At another code it still alerts; lifeguard too."""
        got = {}
        for em, sq in (("downed", "1000"), ("downed", "2245"), ("lifeguard", "1000")):
            mon, feed, clock, alerts = make()
            states = [dict(st, emergency=em, squawk=sq) for st in path(32.3, 34.3, [300] * 10, [38000] * 10)]
            fly(mon, feed, clock, "738058", states, flight="ELY327", r="4X-EKU", t="B738")
            got[(em, sq)] = kinds(alerts, "738058")
        self.assertEqual(got, {("downed", "1000"): [], ("downed", "2245"): ["EMERGENCY"],
                               ("lifeguard", "1000"): ["MEDICAL_FLIGHT"]})


class RestartStateTests(unittest.TestCase):
    """The restart of 24 Oct 2026 21:45 IDT: KL463 on the ground at Bucharest (its stop) climbed out after it and its
    departure turn was a "course reversal"; BZ131 landed at Rome, its origin, and was a DIVERSION (where it came from,
    seen before the restart, was lost). --state keeps each aircraft's leg."""

    def test_leg_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path_ = os.path.join(tmp, "state.json")
            mon, feed, clock, alerts = make(["--state", path_])
            fly(mon, feed, clock, "4d21e6", path(41.0, 13.0, [300] * 6, [20000] * 6),
                flight="BBG131", r="9H-KAR", t="B738")
            t = mon.tracks["4d21e6"]
            t.came_from, t.orig_first, t.followed = True, 120.0, True
            t.alerted["COURSE_CHANGE"] = (clock(), 80)
            mon.save_state()
            mon2, feed2, clock2, alerts2 = make(["--state", path_])
            clock2.t = clock.t + 300
            mon2.load_state()
            t2 = mon2.tracks["4d21e6"]
            self.assertEqual((t2.callsign, t2.came_from, t2.orig_first, t2.followed, t2.lost),
                             ("BBG131", True, 120.0, True, True))
            self.assertEqual(t2.alerted["COURSE_CHANGE"], t.alerted["COURSE_CHANGE"])
            self.assertEqual(t2.last, t.last)
            last = t.last  # heard again: no lost contact nor "restored" for the restart's silence
            fly(mon2, feed2, clock2, "4d21e6", path(last.lat, last.lon, [300] * 6, [20000] * 6),
                flight="BBG131", r="9H-KAR", t="B738")
            self.assertEqual(kinds(alerts2, "4d21e6"), [])
            clock2.t += fw.STATE_MAX_AGE_S + 3600  # too old: not read
            mon3 = make(["--state", path_])[0]
            mon3.clock = mon3.wall = clock2
            mon3.load_state()
            self.assertNotIn("4d21e6", mon3.tracks)

    def test_take_off_after_a_gap_is_its_departure_routing(self):
        """On the ground at Bucharest, then (after a restart or refused polls) first heard again climbing 15 nm out."""
        mon, feed, clock, alerts = make()
        ident = dict(flight="KLM463", r="PH-BXR", t="B739")
        fly(mon, feed, clock, "48418c", [dict(lat=44.5711, lon=26.0850, alt_baro="ground", gs=5, track=90)] * 3,
            **ident)
        clock.t += 1800
        fly(mon, feed, clock, "48418c", path(44.70, 25.80, [150] * 3, [12000, 12400, 12800]), **ident)
        self.assertEqual(mon.tracks["48418c"].takeoff_pos, (44.5711, 26.0850))
        self.assertEqual(mon.tracks["48418c"].takeoff, 0.0)  # when, unknown: no EARLY_DESCENT from it


class LostOnlyFollowTests(unittest.TestCase):
    def test_followed_for_a_lost_contact_only_ends_out_of_the_circle(self):
        """QR1436 (no route) lost contact over Sinai, stayed followed, and its approach turn at Doha 2 h later was a
        "course reversal 979 nm E of TLV" (25 Oct 2026). Followed for another alert: still followed."""
        got = {}
        for kinds_ in (("LOST_CONTACT", "CONTACT_RESTORED"), ("LOST_CONTACT", "COURSE_CHANGE")):
            mon, feed, clock, alerts = make(["--no-routes"])
            ident = dict(flight="QTR1436", r="A7-ALA", t="A359")
            fly(mon, feed, clock, "06a0a1", path(31.0, 33.0, [250] * 3, [37000] * 3, gs=480), **ident)
            t = mon.tracks["06a0a1"]
            t.followed, t.follow_why = True, "LOST_CONTACT"
            t.alerted = {k: (clock() - 600, 0) for k in kinds_}
            last = t.last
            feed.local.discard("06a0a1")
            fly(mon, feed, clock, "06a0a1", path(last.lat, last.lon, [250] * 100, [37000] * 100, gs=480),
                local=False, **ident)
            got[kinds_[1]] = (fw.haversine_nm(t.last.lat, t.last.lon, 32.0114, 34.8867) > 150, t.followed)
        self.assertEqual(got, {"CONTACT_RESTORED": (True, False), "COURSE_CHANGE": (True, True)})


class LifeguardNoteTests(unittest.TestCase):
    def test_lone_lifeguard_report_is_noted_on_a_later_alert(self):
        """The owner: a lone lifeguard report need not alert, but a later alert on the flight (a diversion) must say
        it, with its time. Here a steep descent 2 min after one report of the status; nordo the same."""
        for em, start in (("lifeguard", "⚕️ ADS-B lifeguard (medical) status at "),
                          ("nordo", "ADS-B nordo (radio failure) status, one unconfirmed report at ")):
            mon, feed, clock, alerts = make()
            ident = dict(flight="NJE417A", r="CS-CHK", t="CL35")
            states = [dict(st, emergency=em if i == 0 else "none")
                      for i, st in enumerate(path(32.3, 34.3, [300] * 12, [35000] * 12))]
            fly(mon, feed, clock, "490d0b", states, **ident)
            at = fw.time.strftime("%Y-%m-%dT%H:%M:%SZ", fw.time.gmtime(mon.tracks["490d0b"].status_at))
            last = states[-1]
            fly(mon, feed, clock, "490d0b", path(last["lat"], last["lon"], [300] * 12,
                                                 [35000 - 1500 * i for i in range(12)]), **ident)
            rec = next(r for r in alerts if r["hex"] == "490d0b")
            self.assertEqual(rec["kind"], "VERTICAL_RATE")
            self.assertIn(f"[{em} status at {at}]", rec["message"])
            text = fw.Announcer(mon.args).detail(rec)
            self.assertTrue(text.startswith(start), text)


class SteepnessTests(unittest.TestCase):
    def test_fast_but_shallow_descent_is_normal(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "738001", path(32.5, 33.0, [90] * 8, [30000 - 1000 * i for i in range(8)]))
        self.assertNotIn("VERTICAL_RATE", kinds(alerts))  # -6000 ft/min at 450 kt is ~7.5 deg

    def test_steep_approach_alerts_even_near_an_airport(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        # 15 nm west of Amman, 160 kt, -3600 ft/min: ~12.5 deg (glide slope 3, steep approach ~6)
        fly(mon, feed, clock, "740001", path(31.72, 35.70, [90] * 8, [7000 - 600 * i for i in range(8)], gs=160))
        hits = [a for a in alerts if a["kind"] == "VERTICAL_RATE"]
        self.assertEqual(len(hits), 1)
        self.assertIn("from AMM", hits[0]["message"])

    def test_normal_departure_climb_is_not_steep(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        # 10 nm from TLV, 250 kt, +4500 ft/min (~10 deg): normal initial climb
        fly(mon, feed, clock, "738001", path(32.1, 35.05, [40] * 8, [6000 + 750 * i for i in range(8)], gs=250))
        self.assertNotIn("VERTICAL_RATE", kinds(alerts))

    def test_dive_after_a_descent_alert_is_not_suppressed(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        alts = [34000] * 4 + [33000, 32000, 31000] + [27500, 24000, 20500, 17000]  # -6000 then -21000
        fly(mon, feed, clock, "8965d1", path(31.0, 33.5, [90] * len(alts), alts, gs=250))
        hits = [a for a in alerts if a["kind"] == "VERTICAL_RATE"]
        self.assertEqual(len(hits), 2, [a["message"] for a in hits])
        self.assertIn("-21000", hits[1]["message"])


class TurnTests(unittest.TestCase):
    def test_turn_onto_the_destination_is_not_a_reversal(self):
        """MEA312 Beirut - Amman, 16 Oct 2026: east past Damascus, then south to Amman."""
        tracks = [200] * 12 + [200 + 10 * i for i in range(1, 12)] + [310] * 16  # over Iraq, toward Istanbul
        for callsign, expect in (("UAE121", False), ("UAE122", True)):  # OMDB-LTFM / LTFM-OMDB
            mon, feed, clock, alerts = with_routes()
            fly(mon, feed, clock, "896121", path(33.0, 43.0, tracks, [37000] * len(tracks)), flight=callsign,
                r="A6-EUA")
            self.assertEqual("COURSE_CHANGE" in kinds(alerts), expect, callsign)

    def test_sharp_turn(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        tracks = [90] * 6 + [120, 150, 180] + [180] * 5  # 90 deg in 30 s at 450 kt: ~50 deg bank
        fly(mon, feed, clock, "738001", path(33.5, 31.5, tracks, [30000] * len(tracks)))
        self.assertEqual(kinds(alerts).count("SHARP_TURN"), 1)

    def test_regular_turn_is_a_course_change_not_sharp(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        tracks = [90] * 6 + [90 + 7.5 * i for i in range(1, 13)] + [180] * 16  # 90 deg in 2 min, then held
        fly(mon, feed, clock, "738001", path(33.5, 31.5, tracks, [30000] * len(tracks)))
        self.assertIn("COURSE_CHANGE", kinds(alerts))
        self.assertNotIn("SHARP_TURN", kinds(alerts))

    def routine_turn_near_beirut(self, **extra):
        mon, feed, clock, alerts = make(["--no-routes"])
        tracks = [270] * 6 + [270 + 7.5 * i for i in range(1, 13)] + [0] * 4
        fly(mon, feed, clock, "748001", path(33.75, 35.20, tracks, [15000] * len(tracks)), flight="MEA424",
            **extra)
        return kinds(alerts)

    def test_routine_turn_near_an_airport_is_not_reported(self):
        self.assertNotIn("COURSE_CHANGE", self.routine_turn_near_beirut())

    def test_same_turn_is_reported_for_a_flight_already_alerting(self):
        self.assertIn("COURSE_CHANGE", self.routine_turn_near_beirut(squawk="7700"))

    def test_learned_route_corner_is_not_reported(self):
        import tempfile
        tracks = [90] * 6 + [90 + 7.5 * i for i in range(1, 13)] + [180] * 16
        for out, expect in ((180, False), (0, True)):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump({"cell": 0.5, "zones": [{"lat": 33.25, "lon": 31.75, "out": out, "n": 9}]}, f)
            mon, feed, clock, alerts = make(["--no-routes", "--turn-zones", f.name])
            fly(mon, feed, clock, "738001", path(33.3, 31.6, tracks, [30000] * len(tracks)))
            os.unlink(f.name)
            self.assertEqual("COURSE_CHANGE" in kinds(alerts), expect, f"zone heading {out}")


class DestinationTests(unittest.TestCase):
    def test_arrival_turning_away_long_before_landing(self):
        mon, feed, clock, alerts = with_board([board_row("LY", "26", "A", local_time(mon_clock(), 1), "EWR")])
        # 150 nm west of TLV, inbound (track 80), then a U-turn and 4 min heading away
        tracks = [80] * 6 + [80 + 15 * i for i in range(1, 13)] + [260] * 24
        fly(mon, feed, clock, "738026", path(32.3, 32.0, tracks, [30000] * len(tracks)), flight="ELY026",
            r="4X-ECA")
        self.assertIn("OFF_COURSE", kinds(alerts))

    def test_off_course_repeats_every_repeat_minutes(self):
        """A persisting condition: once, then every --repeat-minutes (30), not every --cooldown (5)."""
        mon, feed, clock, alerts = with_board([board_row("LY", "26", "A", local_time(mon_clock(), 1), "EWR")])
        tracks = [80] * 6 + [80 + 15 * i for i in range(1, 13)] + [260] * 230  # ~40 min heading away (the first waits TURN_LOOP_S: within TURN_LOOP_NM)
        fly(mon, feed, clock, "738026", path(32.3, 33.0, tracks, [30000] * len(tracks)), flight="ELY026",
            r="4X-ECA")
        self.assertEqual(kinds(alerts).count("OFF_COURSE"), 2, kinds(alerts))

    def test_route_bend_is_not_off_course(self):
        mon, feed, clock, alerts = with_board([board_row("LY", "26", "A", local_time(mon_clock(), 1), "EWR")])
        fly(mon, feed, clock, "738026", path(32.3, 32.0, [20] * 30, [30000] * 30), flight="ELY026", r="4X-ECA")
        self.assertNotIn("OFF_COURSE", kinds(alerts))  # 60 deg off the direct line: a route bend

    def test_departure_turning_back(self):
        """Out at cruise, it turns back. First heard climbing far away: W46404 (9H-WZR, board TLV -> MXP) first heard
        after a restart climbing out near Rome at FL197, then flying on to Romania - two TURNING_BACK (26 Oct 2026):
        another leg on its callsign, not alerted."""
        got = {}
        for case in ("cruise", "climbing far away"):
            mon, feed, clock, alerts = with_board([board_row("LY", "315", "D", local_time(mon_clock(), -0.5), "LHR")])
            if case == "cruise":
                tracks = [255] * 6 + [255 + 15 * i for i in range(1, 13)] + [75] * 24
                states = path(32.45, 32.6, tracks, [33000] * len(tracks))
            else:
                states = path(41.6, 12.3, [110] * 40, [min(19700 + 1000 * i, 37000) for i in range(40)])
            fly(mon, feed, clock, "738315", states, flight="ELY315", r="4X-EDC")
            got[case] = "TURNING_BACK" in kinds(alerts)
        self.assertEqual(got, {"cruise": True, "climbing far away": False})

    def test_hold_near_the_destination_is_not_turning_back(self):
        """ENT369 (SP-ENG, TLV -> KTW) held at FL240 ~67 nm E of Katowice; its inbound leg pointed at TLV: TURNING_BACK
        "1,248 nm out and closing" (12 Nov 2026). Here ~70 nm E of Heathrow, a turn onto 105 deg. Under 7700 it still alerts."""
        got = {}
        for case in ("hold", "emergency"):
            mon, feed, clock, alerts = with_board([board_row("LY", "315", "D", local_time(mon_clock(), -4), "LHR")])
            tracks = [255] * 6 + [255 + 15 * i for i in range(1, 13)] + [105] * 24
            mon.other_end = lambda t, kind: ("EGLL", 51.47, -0.46) if kind == "DEP" else None  # (board LHR, no standing data)
            kw = {"squawk": "7700"} if case == "emergency" else {}
            fly(mon, feed, clock, "738315", path(51.45, 1.4, tracks, [24000] * len(tracks), **kw), flight="ELY315",
                r="4X-EDC")
            got[case] = "TURNING_BACK" in kinds(alerts)
        self.assertEqual(got, {"hold": False, "emergency": True})


class RotationTests(unittest.TestCase):
    """EY599 AUH -> TLV flew as ETD3QF (A6-AEB, which had flown EY608 TLV -> AUH), turned back far out and returned to
    Abu Dhabi: never searched, nothing alerted (24 Nov 2026). The aircraft of our departure is asked for by hex after it
    lands there; a new callsign heading for TLV is the board's arrival from there."""
    AUH = (24.433, 54.651)

    def run_case(self, out_track, then=None):
        mon, feed, clock, alerts = with_board([board_row("EY", "608", "D", local_time(mon_clock(), -3.2), "AUH"),
                                               board_row("EY", "599", "A", local_time(mon_clock(), 3), "AUH")])
        ident = dict(flight="ETD608", r="A6-AEB", t="A321")
        # on final into Abu Dhabi, then down and taxiing (found by the board's callsign, followed by hex)
        lat, lon = fw.destination(*self.AUH, 300, 12)
        fly(mon, feed, clock, "8963aa", path(lat, lon, [120] * 9, [3000 - 300 * i for i in range(9)], gs=150),
            local=False, **ident)
        ground = [dict(lat=self.AUH[0], lon=self.AUH[1], alt_baro="ground", gs=10, track=120)] * 90
        fly(mon, feed, clock, "8963aa", ground, local=False, **ident)
        self.assertIn("8963aa", mon.rotations)
        self.assertFalse(mon.tracks["8963aa"].followed)
        # out again on a callsign of its own: climbing NW toward TLV, or E for Bangalore
        ident["flight"] = "ETD3QF"
        ground = [dict(lat=self.AUH[0], lon=self.AUH[1], alt_baro="ground", gs=10, track=out_track)] * 18
        fly(mon, feed, clock, "8963aa", ground, local=False, **ident)
        n = 60 if out_track == 305 else 140  # (elsewhere: past CLIMB_OUT_S)
        climb = path(*self.AUH, [out_track] * n, [min(1000 + 400 * i, 29000) for i in range(n)])
        fly(mon, feed, clock, "8963aa", climb, local=False, **ident)
        t = mon.tracks["8963aa"]
        if out_track != 305:
            return mon, t, alerts
        lat, lon = climb[-1]["lat"], climb[-1]["lon"]
        if then:
            fly(mon, feed, clock, "8963aa", path(lat, lon, *then), local=False, **ident)
            return mon, t, alerts
        # 180 nm out it turns back to Abu Dhabi
        tracks = [305] * 60 + [305 - 15 * i for i in range(1, 12)] + [125] * 40
        fly(mon, feed, clock, "8963aa", path(lat, lon, tracks, [29000] * len(tracks)), local=False, **ident)
        return mon, t, alerts

    def test_return_flight_found_by_its_aircraft(self):
        mon, t, alerts = self.run_case(305)
        self.assertEqual(t.sched.flight, "EY599")
        self.assertTrue(t.followed)
        self.assertNotIn("8963aa", mon.rotations)
        self.assertIn("OFF_COURSE", kinds(alerts))
        self.assertNotIn("EY599", mon.schedule.learned)  # (never near TLV: a guess, not learned)

    def test_learned_once_near_us(self):
        n = 820  # (on to within --radius of TLV)
        mon, t, alerts = self.run_case(305, ([295] * n, [36000] * n))
        self.assertEqual(t.sched.flight, "EY599")
        self.assertEqual(t.guess, "")
        self.assertEqual(mon.schedule.learned["EY599"][0], "ETD3QF")
        self.assertEqual(mon.schedule.by_callsign["ETD3QF"].flight, "EY599")

    def test_toward_us_at_first_then_elsewhere(self):
        """A6-BLT flew ETD75C TLV -> AUH, then ETD90Y AUH -> MUC, heading 319 deg out of the Gulf with TLV at 298: taken
        for EY609, learned, 4 OFF_COURSE and a DIVERSION at Munich on Telegram (27 Nov 2026). Off the way from Abu Dhabi
        to TLV it is dropped before any alert, and nothing is learned."""
        n = 900
        mon, t, alerts = self.run_case(305, ([330] * n, [36000] * n))
        self.assertIsNone(t.sched)
        self.assertFalse(t.followed)
        self.assertNotIn("EY599", mon.schedule.learned)
        self.assertEqual(kinds(alerts), [])

    def test_wrong_learned_callsign_unlearned(self):
        """ETD90Y saved as EY609's callsign: flying off the way from Abu Dhabi it is unlearned, with no alert."""
        mon, feed, clock, alerts = with_board([board_row("EY", "599", "A", local_time(mon_clock(), 3), "AUH")])
        mon.schedule.learned["EY599"] = ["ETD90Y", clock()]
        mon.schedule.load([board_row("EY", "599", "A", local_time(clock, 3), "AUH")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        ident = dict(flight="ETD90Y", r="A6-BLT", t="B789")
        ground = [dict(lat=self.AUH[0], lon=self.AUH[1], alt_baro="ground", gs=10, track=320)] * 6
        fly(mon, feed, clock, "8964f9", ground, local=False, **ident)
        t = mon.tracks["8964f9"]
        self.assertEqual(t.sched.flight, "EY599")
        n = 900
        with self.assertLogs(fw.log, "INFO") as got:
            fly(mon, feed, clock, "8964f9", path(*self.AUH, [330] * n, [min(1000 + 400 * i, 36000) for i in range(n)]),
                local=False, **ident)
        self.assertTrue(any("is not EY599" in m and "ETD90Y unlearned" in m for m in got.output))
        self.assertIsNone(t.sched)
        self.assertNotIn("EY599", mon.schedule.learned)
        self.assertNotIn("ETD90Y", mon.schedule.by_callsign)
        self.assertEqual(kinds(alerts), [])

    def test_flying_elsewhere_is_not_ours(self):
        """A6-AEO flew EY596 TLV -> AUH, then ETD238 to Bangalore (22 Oct 2026): not an arrival of ours, no checks."""
        mon, t, alerts = self.run_case(100)
        self.assertIsNone(t.sched)
        self.assertNotIn("8963aa", mon.rotations)
        self.assertEqual(kinds(alerts), [])

    def test_learned_callsign_kept_at_board_reload(self):
        mon, feed, clock, alerts = with_board([board_row("EY", "599", "A", local_time(mon_clock(), 3), "AUH")])
        mon.schedule.learned["EY599"] = ["ETD3QF", clock()]
        mon.schedule.load([board_row("EY", "599", "A", local_time(clock, 3), "AUH")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        self.assertEqual(mon.schedule.by_callsign["ETD3QF"].flight, "EY599")
        self.assertIn("ETD3QF", mon.schedule.search_order(clock(), set(), 3))


class LearnAtHomeTests(unittest.TestCase):
    """An arrival heard on a callsign the board does not give, landing when the board's one arrival of its airline did:
    that callsign, learned when seen on two days (1 arrival in 5 was not found on its callsign, 24 Nov 2026)."""

    def land(self, mon, feed, clock, hexid, cs):
        lat, lon = fw.destination(*TLV, 270, 12)
        fly(mon, feed, clock, hexid, path(lat, lon, [90] * 30, [4000 - 130 * i for i in range(30)], gs=150),
            flight=cs, r="A6-" + hexid[-3:].upper(), t="A321")
        ground = [dict(lat=TLV[0], lon=TLV[1], alt_baro="ground", gs=10, track=90)] * 6
        fly(mon, feed, clock, hexid, ground, flight=cs, r="A6-" + hexid[-3:].upper(), t="A321")
        feed.local.discard(hexid)

    def day(self, mon, feed, clock, landings, rows):
        """`landings` [(hex, callsign)] at TLV now; the board then shows `rows` [(airline, number)] landed now."""
        t0 = clock()
        for hexid, cs in landings:
            self.land(mon, feed, clock, hexid, cs)
        mon.schedule.load([dict(board_row(a, n, "A", datetime.fromtimestamp(t0 + 300, fw.ZoneInfo("Asia/Jerusalem"))
                                          .strftime("%Y-%m-%dT%H:%M"), "AUH"), CHRMINE="LANDED") for a, n in rows],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        with self.assertLogs(fw.log, "INFO") as got:
            for _ in range(40):  # past LEARN_WAIT_S
                step(mon, clock, 60)
        return [m for m in got.output if "board arrival" in m]

    def start(self):
        mon, feed, clock, alerts = with_board([])
        step(mon, clock)  # (watching from here)
        clock.t += 600
        return mon, feed, clock

    def test_learned_on_the_second_day(self):
        mon, feed, clock = self.start()
        lines = self.day(mon, feed, clock, [("8963aa", "ETD3QF")], [("EY", "599")])
        self.assertIn("seen once", lines[0])
        self.assertNotIn("EY599", mon.schedule.learned)
        clock.t += 24 * 3600
        lines = self.day(mon, feed, clock, [("8963ab", "ETD3QF")], [("EY", "599")])
        self.assertIn("learned ETD3QF", lines[0])
        self.assertEqual(mon.schedule.learned["EY599"][0], "ETD3QF")
        clock.t += 24 * 3600 - 3600  # the next day the board row carries it, and the landing is found
        mon.schedule.load([board_row("EY", "599", "A", local_time(clock, 0.1), "AUH")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        lines = self.day(mon, feed, clock, [("8963ac", "ETD3QF")], [("EY", "599")])
        self.assertIn("found as ETD3QF (learned callsign)", lines[0])

    def test_board_callsign_found(self):
        mon, feed, clock = self.start()
        mon.schedule.load([board_row("EY", "599", "A", local_time(clock, 0.1), "AUH")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        lines = self.day(mon, feed, clock, [("8963aa", "ETD599")], [("EY", "599")])
        self.assertIn("found as ETD599 (board callsign)", lines[0])

    def test_two_of_an_airline_is_not_learned(self):
        mon, feed, clock = self.start()
        for _ in range(2):
            lines = self.day(mon, feed, clock, [("8963aa", "ETD3QF"), ("8963ab", "ETD8SA")], [("EY", "599")])
            clock.t += 24 * 3600
        self.assertIn("2 unknown ETD landings", lines[0])
        self.assertEqual(mon.schedule.learned, {})


def mon_clock():
    return Clock()


class TowardIsraelTests(unittest.TestCase):
    # Over Jordan at FL350 heading north (not toward Israel), then a turn west toward the Golan
    TRACKS = [0] * 30 + [360 - 12 * i for i in range(1, 8)] + [270] * 8

    def run_track(self, **ident):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "740111", path(32.2, 36.9, self.TRACKS, [35000] * len(self.TRACKS)), **ident)
        return alerts

    def test_foreign_flight_turning_toward_israel(self):
        alerts = self.run_track(flight="RJA111", r="JY-AYA")
        hits = [a for a in alerts if a["kind"] == "TOWARD_ISRAEL"]
        self.assertEqual(len(hits), 1, kinds(alerts))
        self.assertIn("turned", hits[0]["message"])
        self.assertEqual(hits[0]["priority"], 5)

    def test_military_aircraft_over_israel_is_routine(self):
        """6 Oct 2026: KC-135 tankers and a military Gulfstream over Israel for hours - 29 alerts."""
        self.assertNotIn("TOWARD_ISRAEL", kinds(self.run_track(flight="IRON", r="", dbFlags=1)))

    def test_israeli_flight_on_the_same_track_is_not_flagged(self):
        self.assertNotIn("TOWARD_ISRAEL", kinds(self.run_track(flight="ELY111", r="4X-EHA")))

    def test_straight_flight_past_israel_is_not_flagged(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "740112", path(31.0, 36.9, [0] * 40, [35000] * 40), flight="RJA112", r="JY-AYB")
        self.assertNotIn("TOWARD_ISRAEL", kinds(alerts))


class LostContactTests(unittest.TestCase):
    def descend_and_vanish(self, mon, feed, clock, **ident):
        feed.local.add("999999")
        feed.aircraft["999999"] = airborne(31.0, 34.0, 20000, flight="KEEP1")
        # 15 nm west of Amman, descending through 8000 ft, then silence
        fly(mon, feed, clock, "740200", path(31.72, 35.70, [90] * 5, [8000 - 250 * i for i in range(5)], gs=220),
            **ident)
        feed.local.discard("740200")
        del feed.aircraft["740200"]
        for _ in range(12):
            step(mon, clock)

    def test_silent_while_descending_into_another_airport_is_a_probable_landing(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        self.descend_and_vanish(mon, feed, clock, flight="RJA200", r="JY-AYC")
        self.assertNotIn("LOST_CONTACT", kinds(alerts))

    def test_tlv_arrival_doing_that_is_a_diversion(self):
        mon, feed, clock, alerts = with_board([board_row("LY", "200", "A", local_time(mon_clock(), 0.5))])
        self.descend_and_vanish(mon, feed, clock, flight="ELY200", r="4X-EKA")
        hits = [a for a in alerts if a["kind"] == "DIVERSION"]
        self.assertEqual(len(hits), 1, kinds(alerts))
        self.assertIn("landing at AMM", hits[0]["message"])

    def test_position_only_arrival_doing_that_is_not_a_diversion(self):
        """IZ598 (D-AUSC, A343, MLAT positions only) silent at 10,225 ft over Amman, then landed at TLV (27 Oct 2026)."""
        mon, feed, clock, alerts = with_board([board_row("IZ", "598", "A", local_time(mon_clock(), 0.5))])
        feed.local.add("999999")
        feed.aircraft["999999"] = airborne(31.0, 34.0, 20000, flight="KEEP1")
        states = path(31.72, 35.70, [270] * 5, [10000 - 250 * i for i in range(5)], gs=220)
        for st in states:
            st.pop("gs", None)
            st.pop("track", None)
        fly(mon, feed, clock, "3c0f0b", states, flight="AIZ598", r="D-AUSC", t="A343")
        feed.local.discard("3c0f0b")
        del feed.aircraft["3c0f0b"]
        for _ in range(12):
            step(mon, clock)
        self.assertNotIn("DIVERSION", kinds(alerts))
        self.assertNotIn("LOST_CONTACT", kinds(alerts))

    def plunge_and_vanish(self, alts, last_rate):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local.add("999999")
        feed.aircraft["999999"] = airborne(31.0, 34.0, 20000, flight="KEEP1")
        states = path(31.72, 35.70, [90] * len(alts), alts, gs=300)  # near Amman, as above
        states[-1]["baro_rate"] = last_rate
        fly(mon, feed, clock, "740200", states, flight="RJA200", r="JY-AYC")
        feed.local.discard("740200")
        del feed.aircraft["740200"]
        for _ in range(12):
            step(mon, clock)
        return alerts

    def test_silent_falling_low_is_lost_contact_not_a_landing(self):
        """MU5735 (21 Mar 2022): last heard at 3,225 ft falling 31,000 ft/min - below --lost-min-alt."""
        alerts = self.plunge_and_vanish([12000, 9500, 7000, 4500, 2500], -12000)
        hits = [a for a in alerts if a["kind"] == "LOST_CONTACT"]
        self.assertEqual(len(hits), 1, kinds(alerts))
        self.assertIn("falling -12000 ft/min", hits[0]["message"])

    def test_one_bad_rate_at_the_end_of_a_normal_descent_is_not_a_fall(self):
        alerts = self.plunge_and_vanish([4500, 4300, 4100, 3900, 3700], -12000)
        self.assertNotIn("LOST_CONTACT", kinds(alerts))

    def remote_silence(self, hot):
        mon, feed, clock, alerts = make(["--no-routes", "--rate", "60"])
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        t = mon.tracks.setdefault("738001", fw.Track("738001"))
        t.followed, t.last_msg, t.callsign, t.actype = True, clock(), "ELY001", "B789"
        for k in range(3):
            t.samples.append(fw.Sample(clock() - 20 + k * 10, 45.0, 10.0, 36000, 90, 450, 0, False))
        if hot:
            t.hot_until = clock() + 3600
        mon.multi[("adsb.lol", "hex")] = True
        for _ in range(70):  # ~12 min of silence, follow requests answered (aircraft absent)
            step(mon, clock)
        return kinds(alerts)

    def test_remote_cruise_gap_is_logged_not_alerted(self):
        self.assertNotIn("LOST_CONTACT", self.remote_silence(hot=False))

    def test_remote_silence_of_an_alerting_flight_is_alerted(self):
        self.assertIn("LOST_CONTACT", self.remote_silence(hot=True))


class FollowTests(unittest.TestCase):
    def test_alerting_flight_is_followed_every_cycle(self):
        mon, feed, clock, alerts = make(["--no-routes", "--rate", "60"])
        feed.local = {"999999", "740300"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        feed.aircraft["740300"] = dict(airborne(33.5, 33.0, 30000, flight="RJA300", squawk="7700"), r="JY-AYD")
        step(mon, clock)
        self.assertTrue(mon.tracks["740300"].followed)  # not TLV traffic, but it alerted
        feed.local.discard("740300")  # leaves the circle
        n = len(feed.calls)
        for _ in range(6):
            step(mon, clock)
        hex_calls = [p for m, p in feed.calls[n:] if "/hex/" in p and "740300" in p]
        self.assertGreaterEqual(len(hex_calls), 5, "hot flights are asked for every cycle, not every 30 s")


class DistantArrival(unittest.TestCase):
    def test_found_far_away_lost_restored_and_diverted(self):
        """ELY002 (JFK->TLV) found by callsign search over Italy, followed by hex, silent for 13 min
        at cruise (logged, not alerted), heard again and on the ground near Rome -> DIVERSION."""
        mon, feed, clock, alerts = with_board([board_row("LY", "002", "A", local_time(mon_clock(), 3), "JFK")])
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        cruise = path(42.5, 14.0, [100] * 12, [38000] * 12, dt=10)
        fly(mon, feed, clock, "738002", cruise, local=False, flight="ELY002", r="4X-EDH")
        self.assertTrue(mon.tracks["738002"].followed)
        self.assertEqual(mon.tracks["738002"].sched.flight, "LY2")
        del feed.aircraft["738002"]
        for _ in range(80):
            step(mon, clock)
        self.assertTrue(mon.tracks["738002"].lost)
        landing = path(41.85, 12.35, [160] * 6, [3000, 2000, 1200, 600, 200, 0], gs=150)
        landing[-1]["alt_baro"] = "ground"
        fly(mon, feed, clock, "738002", landing, local=False, flight="ELY002", r="4X-EDH")
        k = kinds(alerts, "738002")
        self.assertIn("DIVERSION", k)
        self.assertNotIn("POSITION_JUMP", k)
        self.assertNotIn("LOST_CONTACT", k)


ROUTE_FILES = {
    "routes/schema-01/W/WZZ-3.csv": "﻿Callsign,Code,Number,AirlineCode,AirportCodes\nWZZ3W,WZZ,3W,WZZ,LHBP-LLBG\n",
    "routes/schema-01/R/RJA-all.csv": ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                       "RJA111,RJA,111,RJA,OJAI-HEAL\nRJA112,RJA,112,RJA,OJAI-EGLL\n"),
    "routes/schema-01/U/UAE-all.csv": ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                       "UAE121,UAE,121,UAE,OMDB-LTFM\nUAE122,UAE,122,UAE,LTFM-OMDB\n"),
    "airports/schema-01/L/LH.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                   "LHBP,Budapest,LHBP,BUD,Budapest,HU,47.436901,19.255600,495\n",
    "airports/schema-01/L/LL.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                   "LLBG,Ben Gurion,LLBG,TLV,Tel Aviv,IL,32.011398,34.886700,135\n",
    "airports/schema-01/O/OJ.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                   "OJAI,Queen Alia,OJAI,AMM,Amman,JO,31.722601,35.993198,2395\n",
    # a made-up destination due west of the TOWARD_ISRAEL test track, beyond Israel
    "airports/schema-01/H/HE.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                   "HEAL,Test West,HEAL,,,EG,32.60,30.00,100\n",
    "airports/schema-01/E/EG.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                   "EGLL,Heathrow,EGLL,LHR,London,GB,51.4706,-0.461941,83\n",
    "airports/schema-01/O/OM.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                   "OMDB,Dubai,OMDB,DXB,Dubai,AE,25.2528,55.3644,62\n",
    "airports/schema-01/L/LT.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                   "LTFM,Istanbul,LTFM,IST,Istanbul,TR,41.2753,28.7519,325\n",
}


def with_routes(argv=()):
    mon, feed, clock, alerts = make(["--rate", "600", "--rate-max", "6000", *argv])
    feed.files = dict(ROUTE_FILES)
    return mon, feed, clock, alerts


class CallsignAndLegTests(unittest.TestCase):
    """12 Oct 2026: identity and leg state carried across a callsign change gave 9 false alerts."""
    TLV = (32.0114, 34.8867)
    BOARD = [("6H", "46", "A", 0.5, "ETM"), ("6H", "723", "D", -0.3, "BUD")]

    def board(self):
        return with_board([board_row(op, n, d, local_time(Clock(), h), other) for op, n, d, h, other in self.BOARD])

    def inbound(self, flip, other_aircraft):
        """ISR046 flying north to TLV from 110 nm; for `flip` polls the feed calls it ISR723."""
        mon, feed, clock, alerts = self.board()
        if other_aircraft:  # the real ISR723, climbing out to the north-west
            feed.local.add("738284")
            feed.aircraft["738284"] = {**airborne(32.6, 34.2, 24000, track=320, flight="ISR723"), "r": "4X-ABF"}
        states = path(30.2, 35.0, [5] * 60, [16000] * 60, gs=400)
        fly(mon, feed, clock, "738285", states[:30], flight="ISR046", r="4X-ABG")
        fly(mon, feed, clock, "738285", states[30:30 + flip], flight="ISR723", r="4X-ABG")
        fly(mon, feed, clock, "738285", states[30 + flip:], flight="ISR046", r="4X-ABG")
        return mon, alerts

    def test_callsign_of_another_aircraft_is_refused(self):
        mon, alerts = self.inbound(flip=20, other_aircraft=True)
        self.assertEqual(kinds(alerts, "738285"), [])
        self.assertEqual(mon.tracks["738285"].callsign, "ISR046")

    def test_short_wrong_callsign_is_not_taken_up(self):
        mon, alerts = self.inbound(flip=6, other_aircraft=False)
        self.assertEqual(kinds(alerts, "738285"), [])
        self.assertEqual(mon.tracks["738285"].sched.flight, "6H46")

    def test_lasting_change_is_taken_up_as_a_new_leg(self):
        mon, feed, clock, alerts = self.board()
        fly(mon, feed, clock, "738285", path(31.0, 34.9, [0] * 10, [16000] * 10, gs=300), flight="ISR046", r="4X-ABG")
        t = mon.tracks["738285"]
        self.assertTrue(t.was_airborne)
        fly(mon, feed, clock, "738285", path(31.2, 34.9, [0] * 16, [16000] * 16, gs=300), flight="ISR999", r="4X-ABG")
        self.assertEqual(t.callsign, "ISR999")
        self.assertIsNone(t.sched)  # (no longer the board's 6H46)
        self.assertGreater(t.leg_start, 0)

    def test_unseen_landing_then_the_next_flights_callsign_is_not_returned(self):
        """ELY5120 last heard at 4,025 ft 4 nm out; 2 h 20 min later on the ground as ELY5101."""
        mon, feed, clock, alerts = with_board([board_row("LY", "5120", "A", local_time(Clock(), 0.3), "KRK"),
                                               board_row("LY", "5101", "D", local_time(Clock(), 14), "WAW")])
        start = fw.destination(*self.TLV, 300, 145)
        n = 124
        fly(mon, feed, clock, "738060", path(*start, [120] * n, [30000 - 210 * i for i in range(n)]),
            flight="ELY5120", r="4X-EKM", t="B738")
        feed.local.discard("738060")
        del feed.aircraft["738060"]
        for _ in range(30):
            step(mon, clock, 60)
        for _ in range(20):
            fly(mon, feed, clock, "738060", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=3,
                                                  track=30)], dt=30, flight="ELY5101", r="4X-EKM", t="B738")
        self.assertNotIn("RETURNED", kinds(alerts, "738060"))
        self.assertEqual(mon.tracks["738060"].sched.flight, "LY5101")

    def test_departure_with_the_arrivals_board_row_is_not_off_course(self):
        """TVF3452 landed at TLV and left as TVF55BJ, still bound to the arrival's row."""
        mon, feed, clock, alerts = with_board([board_row("TO", "3452", "A", local_time(Clock(), 0.2), "ORY")])
        mon.schedule.airline_map["TO"] = "TVF"
        mon.schedule.load([board_row("TO", "3452", "A", local_time(Clock(), 0.2), "ORY")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        ground = [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=2, track=260)]
        fly(mon, feed, clock, "39dd03", ground * 3, flight="TVF3452", r="F-HXID", t="A20N")
        self.assertEqual(mon.tracks["39dd03"].sched.flight, "TO3452")
        fly(mon, feed, clock, "39dd03", ground * 14, flight="TVF55BJ", r="F-HXID", t="A20N")
        n = 90
        fly(mon, feed, clock, "39dd03", path(*self.TLV, [300] * n, [min(36000, 2000 + 500 * i) for i in range(n)],
                                             gs=400), flight="TVF55BJ", r="F-HXID", t="A20N")
        self.assertNotIn("OFF_COURSE", kinds(alerts, "39dd03"))


class FakeLandingTests(unittest.TestCase):
    """11-12 Oct 2026: four arrivals on approach to TLV with spoofed GPS were DIVERSIONs."""
    TLV = (32.0114, 34.8867)

    def approach(self, argv=()):
        mon, feed, clock, alerts = with_board([board_row("LY", "5462", "A", local_time(Clock(), 0.2), "RHO")], argv)
        start = fw.destination(*self.TLV, 300, 45)
        n = 20
        fly(mon, feed, clock, "452144", path(*start, [120] * n, [10000 - 150 * i for i in range(n)], gs=300),
            flight="ELY5462", r="LZ-EAI")
        return mon, feed, clock, alerts

    def ground_at(self, mon, feed, clock, lat, lon, polls, gs=6, dt=10):
        fly(mon, feed, clock, "452144", [dict(lat=lat, lon=lon, alt_baro="ground", gs=gs, track=298)] * polls,
            dt=dt, flight="ELY5462", r="LZ-EAI")

    def test_ground_report_out_of_reach_is_dropped(self):
        mon, feed, clock, alerts = self.approach()
        self.ground_at(mon, feed, clock, 30.4809, 35.9801, 12)   # 108 nm away, 10 s after 28 nm out
        self.ground_at(mon, feed, clock, *self.TLV, 12)
        self.assertNotIn("DIVERSION", kinds(alerts))
        self.assertTrue(all(fw.haversine_nm(x.lat, x.lon, *self.TLV) < 50 for x in mon.tracks["452144"].samples))

    def test_on_the_ground_at_575_kt_is_dropped(self):
        mon, feed, clock, alerts = self.approach()
        self.ground_at(mon, feed, clock, 32.25, 35.05, 6, gs=575)
        self.assertNotIn("DIVERSION", kinds(alerts))

    def test_a_landing_elsewhere_is_at_an_airport(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "airports", "schema-01", "O"))
            with open(os.path.join(d, "airports", "schema-01", "O", "OJ.csv"), "w") as f:
                f.write(ROUTE_FILES["airports/schema-01/O/OJ.csv"])
            for (lat, lon), expected in (((31.9994, 36.6858), 0), ((31.7226, 35.9932), 1)):  # desert / Amman
                mon, feed, clock, alerts = self.approach(["--standing-data", d])
                mon.standing = fw.StandingData(mon.http, d)
                feed.local.discard("452144")
                del feed.aircraft["452144"]
                for _ in range(15):   # unheard for 15 min: the place is within reach
                    step(mon, clock, 60)
                self.ground_at(mon, feed, clock, lat, lon, 4, dt=30)
                self.assertEqual(kinds(alerts).count("DIVERSION"), expected, (lat, lon, kinds(alerts)))

    def test_landing_at_the_spoofers_place_is_not_a_diversion(self):
        """14 Oct 2026: the fake place was Amman airport; 10 arrivals on final "landed" or went silent there."""
        for low in (False, True):
            mon, feed, clock, alerts = self.approach()
            for i in range(3):  # others still heard: not a feed glitch
                feed.aircraft[f"77777{i}"] = dict(lat=32.3 + i / 10, lon=34.2, alt_baro=30000, gs=450, track=90,
                                                  flight=f"TST00{i}  ", r="SX-ABC", t="A320")
                feed.local.add(f"77777{i}")
            mon.spoofs.append(dict(label="spoof-x", lat=31.7171, lon=35.9995, start=clock.t, last=clock.t + 1500, track=None,
                                   alerted=True, hexes={"aaaaaa", "bbbbbb"}, ended=False))
            feed.local.discard("452144")
            del feed.aircraft["452144"]
            for _ in range(15):
                step(mon, clock, 60)
            if low:   # heard low over the place, then silent
                fly(mon, feed, clock, "452144", [dict(lat=31.7171, lon=35.9995, alt_baro=1450, gs=140, track=298,
                                                      baro_rate=-700)] * 4, dt=30, flight="ELY5462", r="LZ-EAI")
                feed.local.discard("452144")
                del feed.aircraft["452144"]
                for _ in range(48):   # (polls 10 s apart: a longer gap is our own outage)
                    step(mon, clock, 10)
            else:
                self.ground_at(mon, feed, clock, 31.7172, 35.9993, 4, dt=30)
            self.assertNotIn("DIVERSION", kinds(alerts), low)

    def test_fake_position_repeated_for_minutes_stays_out(self):
        """ISR972: NIC-0 reports 73 nm away were dropped for 3 min and then came within reach."""
        mon, feed, clock, alerts = self.approach()
        fake = dict(lat=33.0777, lon=35.5611, alt_baro=1575, gs=474, track=62, baro_rate=-600, nic=0)
        t = mon.tracks["452144"]
        t.nic_last = 8
        fly(mon, feed, clock, "452144", [fake] * 60, flight="ELY5462", r="LZ-EAI")  # 10 min
        self.assertTrue(all(fw.haversine_nm(x.lat, x.lon, *self.TLV) < 50 for x in t.samples))
        feed.local.discard("452144")
        del feed.aircraft["452144"]
        for _ in range(30):
            step(mon, clock)
        self.assertNotIn("DIVERSION", kinds(alerts))


class AmmanAndEilatTests(unittest.TestCase):
    """TOWARD_ISRAEL, 11-12 Oct 2026: 5 Royal Jordanian flights on the daily corridor over Israel
    and 5 flights passing Taba / Aqaba whose straight line clipped Eilat."""
    AMM = (31.7226, 35.9932)

    def run_path(self, states, **ident):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "744824", states, **{"flight": "RJA873", "r": "JY-RAD", "t": "A20N", **ident})
        return kinds(alerts)

    def test_inbound_to_amman_from_the_west_is_quiet(self):
        start = (32.33, 33.6)
        trk = fw.bearing(*start, *self.AMM)
        self.assertNotIn("TOWARD_ISRAEL", self.run_path(path(*start, [trk] * 60, [26000] * 60, gs=430)))

    def test_climbing_out_of_amman_westward_is_quiet(self):
        n = 70
        alts = [min(30000, 3500 + 400 * i) for i in range(n)]
        self.assertNotIn("TOWARD_ISRAEL", self.run_path(path(31.74, 35.90, [285] * n, alts, gs=330), flight="RJA872"))

    def test_from_the_east_flying_on_past_amman_alerts(self):
        self.assertIn("TOWARD_ISRAEL", self.run_path(path(31.7226, 37.3, [270] * 110, [35000] * 110, gs=480),
                                                     flight="RJA555"))

    def test_passing_eilat_is_quiet_but_the_negev_is_not(self):
        east = lambda lat: path(lat, 33.6, [90] * 80, [39000] * 80, gs=480)  # noqa: E731
        self.assertNotIn("TOWARD_ISRAEL", self.run_path(east(29.60), flight="QTR536", r="A7-AHA", t="A320"))
        self.assertIn("TOWARD_ISRAEL", self.run_path(east(30.40), flight="QTR536", r="A7-AHA", t="A320"))

    def test_amman_departure_with_no_route_turning_in_its_climb_out(self):
        """RJA874 (A20N, no route) first heard climbing out of Amman at 5,300 ft, turned 221 -> 348 deg at FL295 over the
        Negev 11 min later, still climbing: a COURSE_CHANGE on Telegram. First heard high (not seen leaving Amman), the
        same turn still alerts."""
        got = {}
        for first_alt in (5300, 9000):
            mon, feed, clock, alerts = make(["--no-routes"])
            alts = [first_alt + 450 * i for i in range(50)]
            alts += [alts[-1] + 150 * i for i in range(1, 25)]
            tracks = [245] * 50 + [245 + 14 * i for i in range(1, 9)] + [357] * 16
            fly(mon, feed, clock, "74482e", path(31.75, 35.95, tracks, alts, gs=330), flight="RJA874", r="JY-RAN",
                t="A20N")
            got[first_alt] = "COURSE_CHANGE" in kinds(alerts, "74482e")
        self.assertEqual(got, {5300: False, 9000: True})

    def test_our_departure_with_no_route_turning_in_its_climb_out(self):
        """WZZ46KE (A21N, no board row nor route) took off from TLV westbound and 13 min later, still climbing at FL285
        65 nm NW, turned 295 -> 18 deg onto its way north: a COURSE_CHANGE on Telegram (7 Nov 2026). The same turn
        back toward TLV still alerts."""
        got = {}
        for new in (15, 115):
            mon, feed, clock, alerts = make(["--no-routes"])
            ground = [dict(lat=32.0114, lon=34.87, alt_baro="ground", gs=gs, track=260) for gs in (10, 60, 120)]
            alts = [1000 + 360 * i for i in range(76)]
            alts += [alts[-1] + 150 * i for i in range(1, 25)]
            turn = (new - 295) % 360 if new == 15 else -180
            tracks = [295] * 76 + [295 + turn * i / 8 for i in range(1, 9)] + [new] * 16
            fly(mon, feed, clock, "4d2427", ground + path(32.0, 34.84, tracks, alts, gs=330), flight="WZZ46KE",
                r="9H-WAS", t="A21N")
            got[new] = "COURSE_CHANGE" in kinds(alerts, "4d2427")
        self.assertEqual(got, {15: False, 115: True})

    def test_regional_departure_with_no_route_turning_in_its_climb_out(self):
        """PER002 (SU-CBY, CRJ9, no route) first heard climbing out of Beirut westbound, levelled at FL290 and 15 min out
        turned 276 -> 204 deg 114 nm NW of TLV onto its way to Egypt: a COURSE_CHANGE on Telegram (9 Nov 2026). The same
        turn back toward Beirut still alerts."""
        got = {}
        for new in (200, 95):
            mon, feed, clock, alerts = make(["--no-routes"])
            alts = [4000 + 300 * i for i in range(84)] + [29200] * 36
            turn = (new - 276 + 180) % 360 - 180
            tracks = [276] * 90 + [276 + turn * i / 8 for i in range(1, 9)] + [new] * 22
            fly(mon, feed, clock, "010169", path(33.73, 35.40, tracks, alts, gs=380), flight="PER002", r="SU-CBY",
                t="CRJ9")
            got[new] = "COURSE_CHANGE" in kinds(alerts, "010169")
        self.assertEqual(got, {200: False, 95: True})


class MlatSpeedTests(unittest.TestCase):
    def descent(self, mlat_gs, **ident):
        """A 5,300 ft/min descent at 400 kt (7.5 deg), every position MLAT."""
        mon, feed, clock, alerts = make(["--no-routes"])
        n = 30
        states = path(32.65, 34.45, [215] * n, [39000] * 12 + [39000 - 880 * i for i in range(n - 12)], gs=400)
        states = [{**st, "type": "mlat", "mlat": ["lat", "lon", "gs"], "gs": mlat_gs} for st in states]
        fly(mon, feed, clock, "738a4b", states, **ident)
        return alerts

    def test_mlat_speed_estimate_does_not_make_a_descent_steep(self):
        """GLF5 "684", 12 Oct 2026: MLAT said 257 kt on one poll (really 455) -> 11.1 deg."""
        self.assertNotIn("VERTICAL_RATE", kinds(self.descent(250, flight="GLF684", r="684", t="GLF5", dbFlags=1)))

    def test_military_and_mlat_are_said_in_the_alert(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        n = 30
        states = path(32.65, 34.45, [215] * n, [39000] * 12 + [39000 - 1500 * i for i in range(n - 12)], gs=300)
        states = [{**st, "type": "mlat", "mlat": ["lat", "lon", "gs"]} for st in states]
        fly(mon, feed, clock, "738a4b", states, flight="GLF684", r="684", t="GLF5", dbFlags=1)
        hits = [a for a in alerts if a["kind"] == "VERTICAL_RATE"]
        self.assertTrue(hits, kinds(alerts))
        self.assertIn("military aircraft", hits[0]["message"])
        self.assertIn("MLAT position: speed from its positions", hits[0]["message"])


    def test_military_on_mlat_is_judged_by_rate_only(self):
        """USAF tankers into TLV, -3,800 to -4,900 ft/min, were "-15 to -20 deg" from MLAT speeds (24-25 Oct 2026).
        A military aircraft on MLAT positions alerts only at --vrate; others keep the angle."""
        got = {}
        for mil in (1, 0):
            mon, feed, clock, alerts = make(["--no-routes"])
            n = 30
            states = path(32.65, 34.45, [215] * n, [30000] * 12 + [30000 - 850 * i for i in range(n - 12)], gs=250)
            states = [{**st, "type": "mlat", "mlat": ["lat", "lon", "gs"]} for st in states]
            fly(mon, feed, clock, "ae01ce", states, flight="QID61" if mil else "TST001", r="",
                t="K35R" if mil else "B763", dbFlags=mil)
            got[mil] = "VERTICAL_RATE" in kinds(alerts)
        self.assertEqual(got, {1: False, 0: True})

class StandingDataTests(unittest.TestCase):
    def test_airline_name_and_flight_number_in_alerts(self):
        """An airline missing from AIRLINE_ICAO still gets its name and IATA number from the list."""
        mon, feed, clock, alerts = with_routes()
        feed.files["airlines/schema-01/airlines.csv"] = ("﻿Code,Name,ICAO,IATA,PositioningFlightPattern,"
                                                         "CharterFlightPattern\nNOS,Neos,NOS,NO,,\n")
        feed.files["routes/schema-01/N/NOS-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                        "NOS123,NOS,123,NOS,LIMC-LLBG\n")
        feed.local = {"300001"}
        for _ in range(3):
            feed.aircraft["300001"] = airborne(32.5, 34.5, 30000, flight="NOS123", squawk="7700")
            step(mon, clock)
            clock.t += 10
        rec = [r for r in alerts if r["kind"] == "EMERGENCY"][0]
        self.assertEqual((rec["flight"], rec["airline"], rec["military"]), ("NO123", "Neos", False))

    def test_route_and_airport_lookup_with_one_request_per_file(self):
        mon, feed, clock, alerts = with_routes()
        sd = mon.standing

        def later(value):  # each new file is a low-priority request: let the budget refill
            clock.t += 10
            return value
        self.assertEqual(later(sd.route("WZZ3W")), ["LHBP", "LLBG"])     # airline split by first digit
        self.assertEqual(later(sd.route("RJA111")), ["OJAI", "HEAL"])    # small airline: one -all file
        self.assertIsNone(later(sd.route("WZZ3X")))
        self.assertIsNone(sd.route("4XHSC"))                            # not an airline callsign
        self.assertEqual(later(sd.airport("LLBG")), (32.011398, 34.8867))
        n = len(feed.calls)
        sd.route("WZZ3W"), sd.airport("LLBG")
        self.assertEqual(len(feed.calls), n, "files are cached")

    def test_board_airline_code_resolved_by_who_flies_to_tlv(self):
        """IATA codes are reused (NO = Neos and Aus-Air): the airline with TLV routes wins."""
        mon, feed, clock, alerts = make(["--rate", "600", "--rate-max", "6000"], with_schedule=True)
        feed.files = dict(ROUTE_FILES)
        feed.files["airlines/schema-01/airlines.csv"] = (
            "Code,Name,ICAO,IATA,PositioningFlightPattern,CharterFlightPattern\n"
            "AUS,Aus-Air,AUS,NO,,\nNOS,Neos,NOS,NO,,\nXYZ,Nowhere Air,XYZ,Q9,,\nXYW,Elsewhere,XYW,Q9,,\n")
        feed.files["routes/schema-01/A/AUS-all.csv"] = "Callsign,Code,Number,AirlineCode,AirportCodes\nAUS1,AUS,1,AUS,YMML-YSSY\n"
        feed.files["routes/schema-01/N/NOS-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                        "NOS1382,NOS,1382,NOS,LIMC-LLBG\n")
        mon.schedule.load([board_row("NO", "1382", "A", local_time(clock, 2), "MXP"),
                           board_row("Q9", "1", "A", local_time(clock, 2), "XXX")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        self.assertIn("NOS1382", mon.schedule.by_callsign)
        self.assertEqual(mon.schedule.airline_map["NO"], "NOS")
        self.assertNotIn("Q9", mon.schedule.airline_map, "neither candidate flies to TLV: left unmapped")

    def test_route_downloads_are_spread_over_cycles(self):
        """A cold start sees dozens of new callsigns; fetching all their files at once held up the
        first local poll for over a minute."""
        mon, feed, clock, alerts = with_routes()
        for i, cs in enumerate(("WZZ3W", "RJA111", "UAE121", "ABC12", "DEF34", "GHI56")):
            feed.aircraft[f"30000{i}"] = airborne(32.5, 34.0 + i / 10, 30000, flight=cs)
        feed.local = set(feed.aircraft)
        counts = []
        for _ in range(4):
            n = sum("/standing-data/" in p for m, p in feed.calls)
            step(mon, clock)
            counts.append(sum("/standing-data/" in p for m, p in feed.calls) - n)
        self.assertLessEqual(max(counts), 5, counts)  # the cap (3), and one callsign may overrun it
        self.assertGreater(counts[1], 0, "the rest follow in later cycles")

    def test_alphanumeric_callsign_classified_by_route(self):
        """Wizz-style callsigns never match the flight board; the route says it is a TLV arrival."""
        mon, feed, clock, alerts = with_routes()
        fly(mon, feed, clock, "471d61", path(34.0, 32.0, [130] * 4, [35000] * 4), flight="WZZ3W", r="HA-LDH")
        t = mon.tracks["471d61"]
        self.assertEqual(mon.classify(t), ("ARR", "LHBP-LLBG"))
        self.assertTrue(t.followed)

    def test_capture_attaches_routes_from_a_local_checkout(self):
        import tempfile
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        import capture_incident
        with tempfile.TemporaryDirectory() as d:
            for rel, text in ROUTE_FILES.items():
                os.makedirs(os.path.join(d, os.path.dirname(rel)), exist_ok=True)
                with open(os.path.join(d, rel), "w", encoding="utf-8") as f:
                    f.write(text)
            fixture = {"meta": {}, "aircraft": {"471d61": {"points": [[0, 0, 0, 0, 0, 0, 0, "WZZ3W", None, None, None]]},
                                                "738001": {"points": [[0, 0, 0, 0, 0, 0, 0, "ELY999", None, None, None]]}}}
            capture_incident.attach_routes(fixture, d)
        self.assertEqual(fixture["routes"], {"WZZ3W": "LHBP-LLBG"})
        self.assertEqual(set(fixture["airports"]), {"LHBP", "LLBG"})


class RouteAwareTowardIsrael(unittest.TestCase):
    def run_track(self, callsign):
        mon, feed, clock, alerts = with_routes()
        tracks = TowardIsraelTests.TRACKS
        fly(mon, feed, clock, "740111", path(32.2, 36.9, tracks, [35000] * len(tracks)), flight=callsign,
            r="JY-AYA")
        return kinds(alerts)

    def test_flight_pointing_at_its_own_destination_beyond_israel_is_not_flagged(self):
        self.assertNotIn("TOWARD_ISRAEL", self.run_track("RJA111"))   # OJAI-HEAL, HEAL due west

    def test_implausible_route_does_not_exempt(self):
        self.assertIn("TOWARD_ISRAEL", self.run_track("RJA112"))      # "OJAI-EGLL", but turning west


class RouteOffCourse(unittest.TestCase):
    # over Iraq at FL370 heading northwest toward Istanbul for 5 min, then a U-turn and 5 min southeast
    TRACKS = [315] * 30 + [315 - 15 * i for i in range(1, 13)] + [135] * 30

    def run_track(self, callsign):
        mon, feed, clock, alerts = with_routes()
        fly(mon, feed, clock, "896121", path(33.0, 43.0, self.TRACKS, [37000] * len(self.TRACKS)),
            flight=callsign, r="A6-EUA")
        return [a for a in alerts if a["kind"] == "OFF_COURSE"]

    def test_flight_turning_away_from_its_destination(self):
        hits = self.run_track("UAE121")
        self.assertTrue(hits)
        self.assertIn("bound for LTFM", hits[0]["message"])

    def test_climbing_out_of_a_stop_does_not_teach_the_direction(self):
        """QTR79G, listed EGLL-OTHH, left Amman (a stop) westbound, learned "bound for EGLL" climbing through FL110 and
        turned SE for Doha: OFF_COURSE twice on Telegram (8 Nov 2026). The same climb and turn away from any airport
        still teaches the direction and alerts."""
        alts = [3000 + 420 * i for i in range(82)]
        tracks = [300] * 24 + [300 - 20 * i for i in range(1, 10)] + [120] * 49
        got = {}
        for start in ((31.72, 35.98), (31.72, 38.6)):
            mon, feed, clock, alerts = with_routes()
            fly(mon, feed, clock, "06a063", path(*start, tracks, alts, gs=300), flight="UAE122", r="A7-BAI", t="B77W")
            got[start] = "OFF_COURSE" in kinds(alerts)
        self.assertEqual(got, {(31.72, 35.98): False, (31.72, 38.6): True})

    def test_climbing_out_of_a_regional_airport_does_not_teach_the_direction(self):
        """QTR9L, listed LSZH-OTHH, is Qatar's Beirut - Doha: out of Beirut westbound it learned "bound for LSZH" and
        turned SE for Doha, OFF_COURSE "164 deg away" twice on Telegram (12 Nov 2026). As QTR79G out of Amman."""
        alts = [3000 + 420 * i for i in range(82)]
        tracks = [300] * 24 + [300 - 20 * i for i in range(1, 10)] + [120] * 49
        mon, feed, clock, alerts = with_routes()
        fly(mon, feed, clock, "06a0c1", path(33.80, 35.45, tracks, alts, gs=300), flight="UAE122", r="A7-BDC", t="B788")
        self.assertNotIn("OFF_COURSE", kinds(alerts))
        self.assertEqual(mon.tracks["06a0c1"].region_dep[1], "BEY")

    def test_direction_is_not_learned_backwards_near_a_listed_stop(self):
        """LH8290 (GEC8290, B77L, listed EDDF-LLBG-HECA) left TLV westbound for Cairo, learned "bound for EDDF" and was
        OFF_COURSE "137 deg away from it" 171 nm W of TLV (25 Nov 2026); UAE110 (LMML-LCLK-OMDB) the same out of Larnaca.
        Closing on the origin with a listed stop nearer, the direction is not learned; with no stop listed it still is."""
        hdr = "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
        tracks = [320] * 30 + [320 - 15 * i for i in range(1, 9)] + [200] * 40
        got = {}
        for route in ("EDDF-LLBG-HECA", "EDDF-HECA"):
            mon, feed, clock, alerts = with_routes()
            feed.files.update({
                "routes/schema-01/G/GEC-all.csv": f"Callsign,Code,Number,AirlineCode,AirportCodes\nGEC8290,GEC,8290,GEC,{route}\n",
                "airports/schema-01/E/ED.csv": hdr + "EDDF,Frankfurt,EDDF,FRA,Frankfurt,DE,50.0333,8.5706,364\n",
                "airports/schema-01/H/HE.csv": hdr + "HECA,Cairo,HECA,CAI,Cairo,EG,30.1219,31.4056,382\n"})
            fly(mon, feed, clock, "3c4b2a", path(32.6, 33.4, tracks, [30000] * len(tracks)),
                flight="GEC8290", r="D-ALFD", t="B77L")
            got[route] = "OFF_COURSE" in kinds(alerts)
        self.assertEqual(got, {"EDDF-LLBG-HECA": False, "EDDF-HECA": True})

    def test_route_stored_the_wrong_way_round_is_learned_from_the_flight(self):
        hits = self.run_track("UAE122")       # listed LTFM-OMDB, flown toward Istanbul
        self.assertTrue(hits)
        self.assertIn("bound for LTFM", hits[0]["message"])

    def test_descending_toward_an_airport_is_landing_there(self):
        """THY6264, listed LTBA-WSSS, turned from its cruise to descend into Amman (14 Oct 2026)."""
        n = len(self.TRACKS)
        for alts, expected in (([33000] * n, True), ([33000] * 30 + [33000 - 300 * i for i in range(1, n - 28)], False)):
            mon, feed, clock, alerts = with_routes()   # turning back toward Al Jouf (AJF), ~120 nm ahead
            fly(mon, feed, clock, "896121", path(31.0, 39.0, self.TRACKS, alts), flight="UAE121", r="A6-EUA")
            self.assertEqual("OFF_COURSE" in kinds(alerts), expected, kinds(alerts))

    def test_over_flight_away_from_both_ends_is_another_flight(self):
        """RJA6501 (OJAQ-LOWL, learned "bound for OJAQ") flew SE into Saudi Arabia, away from both ends (29 Oct 2026)."""
        tracks = [300] * 30 + [(300 + 10 * i) % 360 for i in range(1, 10)] + [40] * 30
        for ours, expected in ((False, False), (True, True)):
            mon, feed, clock, alerts = with_routes()
            if ours:  # the same flight, were the route ours: alerted as before
                mon.classify = lambda t: ("VIA", None)
            fly(mon, feed, clock, "896121", path(35.0, 48.5, tracks, [37000] * len(tracks)), flight="UAE121", r="A6-EUA")
            self.assertEqual("OFF_COURSE" in kinds(alerts), expected, kinds(alerts))

    def test_over_flight_heading_for_a_regional_airport_waits_for_its_descent(self):
        """BAW4TH (A20N, listed EGLL-HECA) flew SE over Sinai, turned NE at Aqaba at FL370 for Amman (BA's London - Amman)
        and began its descent 2 min after OFF_COURSE "104 deg away" went out, 135 nm out (9 Nov 2026). Flying on level past
        where its descent would begin, it still alerts."""
        got = {}
        for name in ("descends", "level"):
            mon, feed, clock, alerts = make(["--no-routes"])
            mon.routes["BAW4TH"] = (clock(), "EGLL-HECA")
            mon.route_ends = lambda t: [("EGLL", 51.47, -0.46), ("HECA", 30.12, 31.41)]
            ident = dict(flight="BAW4TH", r="G-TTSG", t="A20N")
            fly(mon, feed, clock, "40822e", path(29.40, 34.30, [115] * 3, [37000] * 3, gs=480), **ident)
            mon.tracks["40822e"].route_dir = 1  # (learned "bound for HECA" on its way down from the Mediterranean)
            st = feed.aircraft["40822e"]
            turn = [115 - 4 * i for i in range(1, 25)] + [18] * 30  # (97 deg in 4 min: no reversal)
            n = len(turn)
            alts = [37000] * 38 + ([37000 - 160 * i for i in range(1, n - 37)] if name == "descends" else [37000] * (n - 38))
            fly(mon, feed, clock, "40822e", path(st["lat"], st["lon"], turn, alts, gs=480), **ident)
            got[name] = "OFF_COURSE" in kinds(alerts, "40822e")
        self.assertEqual(got, {"descends": False, "level": True})

    def test_route_stop_on_the_way_is_not_off_course(self):
        """QTR79R (A35K, listed EGLL-OTHH, flies Doha -> Amman) on its downwind 30 nm SE of Amman at FL216, descending,
        heading 65 deg: OFF_COURSE "bound for EGLL ... 108 deg away" (17 Nov 2026). UAE17K (B77W, OMDB-LCLK-LMML) at FL320
        105 nm S of Larnaca heading for it: OFF_COURSE "bound for LMML ... 121 deg away" (18 Nov 2026). Level there, or with
        no stop listed, they still alert."""
        got = {}
        for name in ("QTR79R descends", "QTR79R level", "UAE17K stop", "UAE17K no stop"):
            mon, feed, clock, alerts = make([])
            if name.startswith("QTR"):
                cs, route, start, trk, ends, rdir = ("QTR79R", "EGLL-OTHH", (31.40, 36.20), 65,
                                                     [("EGLL", 51.47, -0.46), ("OTHH", 25.27, 51.61)], -1)
            else:
                cs, route, start, trk, ends, rdir = ("UAE17K", "OMDB-LCLK-LMML" if "no" not in name else "OMDB-LMML",
                                                     fw.destination(33.24, 32.85, 226, 20), 46, [("OMDB", 25.25, 55.36), ("LMML", 35.857, 14.477)], 1)
            mon.routes[cs] = (clock(), route)
            mon.route_ends = lambda t, ends=ends: ends
            mon.heading_for_region = lambda t, e: None  # (UAE17K points at Latakia too: that rule is tested above)
            mon.standing.airport = lambda icao: (34.8751, 33.6249) if icao == "LCLK" else None
            ident = dict(flight=cs, r="A7-ANP", t="A35K")
            alts = ([21600 - 250 * i for i in range(30)] if name == "QTR79R descends" else
                    [21600] * 30 if name.startswith("QTR") else [32000] * 30)
            fly(mon, feed, clock, "06a1e1", path(*start, [trk] * 3, alts[:3], gs=300), **ident)
            mon.tracks["06a1e1"].route_dir = rdir
            st = feed.aircraft["06a1e1"]
            fly(mon, feed, clock, "06a1e1", path(st["lat"], st["lon"], [trk] * 27, alts[3:], gs=300), **ident)
            got[name] = "OFF_COURSE" in kinds(alerts, "06a1e1")
        self.assertEqual(got, {"QTR79R descends": False, "QTR79R level": True, "UAE17K stop": False,
                               "UAE17K no stop": True})

    def test_no_alert_while_flying_the_route(self):
        mon, feed, clock, alerts = with_routes()
        fly(mon, feed, clock, "896121", path(33.0, 43.0, [315] * 60, [37000] * 60),
            flight="UAE121", r="A6-EUA")
        self.assertNotIn("OFF_COURSE", kinds(alerts))


def alert_rec(kind, message, minute=0, hexid="8965d1", priority=None, **kw):
    rec = {"time": f"2026-09-30T05:{minute:02d}:00Z", "kind": kind, "message": message,
           "priority": priority or fw.PRIORITY.get(kind, 3), "hex": hexid, "callsign": "FDB1073",
           "aircraft": "FDB1073 / FZ1073 / A6-FKF / B38M", "flight": "FZ1073", "reg": "A6-FKF",
           "type": "B38M", "route_text": "Dubai (DXB) → TLV", "alt": 15000, "dist_nm": 163.0,
           "bearing": 120, "near_airport": "AMM", "near_nm": 70.0,
           "links": {"live_adsbx": f"https://globe.adsbexchange.com/?icao={hexid}",
                     "replay_adsbx": f"https://globe.adsbexchange.com/?icao={hexid}&showTrace=2026-09-30",
                     "fr24_flight": "https://www.flightradar24.com/data/flights/fz1073"}}
    rec.update(kw)
    return rec


class AnnouncerTests(unittest.TestCase):
    def make(self, *argv):
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", "", *argv])
        printed = []
        return fw.Announcer(args, out=printed.append), printed

    def test_post_reads_like_a_social_media_post(self):
        ann, printed = self.make()
        post = ann.announce(alert_rec("EMERGENCY", "squawk 7500 (HIJACK)"))
        self.assertTrue(post["text"].startswith("🚨 Hijack code 7500: FZ1073 (A6-FKF, B38M) Dubai (DXB) → TLV"))
        self.assertIn("FL150, 163 nm SE of TLV", post["text"])
        self.assertIn("08:00 IDT", post["text"])  # Israel time
        links = [s for s in post["segments"] if "link" in s]
        self.assertEqual([s["link"] for s in links], ["Live", "Replay", "FR24"])
        self.assertTrue(all(set(s) <= {"text", "link", "url"} for s in post["segments"]))  # TextBuilder-ready
        self.assertEqual(len(printed), 1)

    def test_post_links_our_map_page_first(self):
        t = fw.Track("8965d1", callsign="FDB1073",
                     sched=fw.SchedFlight("FZ1073", "ARR", "DXB", "DUBAI", "2026-09-30 09:24", "FINAL"))
        links = fw.external_links(t, 1790000000, fw.VIEWER_URL)
        self.assertEqual(links["map"], fw.VIEWER_URL + "?hex=8965d1&f=FZ1073&d=A&t=1790000000")
        self.assertEqual(fw.external_links(fw.Track("738bed"), 1790000000, fw.VIEWER_URL)["map"],
                         fw.VIEWER_URL + "?hex=738bed&t=1790000000")  # not on the board: the aircraft alone
        self.assertNotIn("map", fw.external_links(t, 1790000000, ""))  # --viewer-url ''
        # the alert's kind and the flight's earlier alerts (a=KIND~seconds after t), drawn on the map
        t.sent.extend([("VERTICAL_RATE", 1789999440), ("LOST_CONTACT", 1789999500)])
        self.assertEqual(fw.external_links(t, 1790000000, fw.VIEWER_URL, "EMERGENCY")["map"],
                         fw.VIEWER_URL + "?hex=8965d1&f=FZ1073&d=A&t=1790000000"
                         "&a=VERTICAL_RATE~-560.LOST_CONTACT~-500.EMERGENCY~0")
        ann, _ = self.make()
        rec = alert_rec("TOWARD_ISRAEL", "not bound for Israel " + "x" * 400)
        rec["links"] = {"map": links["map"], **rec["links"]}
        post = ann.announce(rec)
        self.assertEqual([s["link"] for s in post["segments"] if "link" in s], ["Map", "Replay", "FR24"])
        self.assertEqual([s["link"] for s in ann.compose(alert_rec("EMERGENCY", "squawk 7700"), False) if "link" in s],
                         ["Live", "Replay", "FR24"])  # no map page (--viewer-url ''): the live link stays
        self.assertLessEqual(len(post["text"]), fw.Announcer.LIMIT)

    def test_post_names_airline_military_and_unknown_route(self):
        ann, _ = self.make()
        post = ann.announce(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", airline="Flydubai"))
        self.assertIn("FZ1073 Flydubai (A6-FKF, B38M) Dubai (DXB) → TLV", post["text"])
        post = ann.announce(alert_rec("POSITION_JUMP", "14.4 nm in 38s (~1373 kt) - possible GPS spoofing",
                                      hexid="738bed", callsign="SHUFL", flight=None, reg="312", type="B762",
                                      route_text=None, military=True))
        self.assertIn("SHUFL (military, 312, B762), route unknown - FL150", post["text"])

    def test_quiet_console_shows_one_row_per_alert(self):
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", ""])
        rows, posts = [], []
        n = fw.Notifier(args, None, fw.Announcer(args, out=posts.append), console=rows.append)
        n.send(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", airline="Flydubai",
                         remote=True, traffic="ARR", route=None))
        self.assertEqual(rows, ["08:00:00  FZ1073 Flydubai  Dubai (DXB) → TLV  EMERGENCY"])
        self.assertEqual(fw.Notifier.row(alert_rec("POSITION_JUMP", "x", callsign="SHUFL", flight=None,
                                                    route_text=None, military=True)),
                         "08:00:00  SHUFL (military)  POSITION_JUMP")
        quiet = fw.Announcer(args)  # without -v the feed goes to posts.jsonl only
        self.assertIsNotNone(quiet.announce(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)")))

    def test_telegram_gets_one_spoofing_start_in_six_hours(self):
        class Sent:
            calls = []

            def post(self, url, **kw):
                self.calls.append(kw["json"])
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", "", "--telegram-posts", ""])
        http = Sent()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "@c"}):
            n = fw.Notifier(args, http, fw.Announcer(args, out=lambda text: None), console=lambda text: None)
        kw = dict(remote=False, traffic="ARR", route=None)
        n.send(alert_rec("GPS_DEGRADED", "gps-20260930T0500Z: 3 aircraft report ... (NIC 0)", **kw))
        n.send(alert_rec("GPS_SPOOFING", "spoof-20260930T0500Z: 2 aircraft reported motionless", **kw))
        n.send(alert_rec("GPS_SPOOFING", "spoof-20260930T0500Z ended: 2 aircraft reported", minute=20, **kw))
        n.send(alert_rec("GPS_SPOOFING", "spoof-20260930T0540Z: 2 aircraft reported motionless", minute=40, **kw))
        self.assertEqual(len(http.calls), 1)
        n.send(alert_rec("GPS_SPOOFING", "spoof-20260930T1200Z: 2 aircraft reported motionless",
                         time="2026-09-30T12:00:00Z", **kw))
        self.assertEqual(len(http.calls), 2)

    def test_telegram_send_is_tried_again_after_a_connection_reset(self):
        """N143's follow-up was lost to "Connection reset by peer" (25 Oct 2026). Tried once more; the token, which
        is in the URL, never reaches the log."""
        class Flaky:
            def __init__(self, fails):
                self.fails, self.calls = fails, 0

            def post(self, url, **kw):
                self.calls += 1
                if self.calls <= self.fails:
                    raise requests.ConnectionError(f"reset while sending to {url}")
                return FakeResponse(200, {"ok": True, "result": {"message_id": 7}})
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", "", "--telegram-posts", ""])
        got = {}
        for fails in (1, 2):
            http = Flaky(fails)
            with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:SECRET", "TELEGRAM_CHAT_ID": "@c"}):
                n = fw.Notifier(args, http, fw.Announcer(args, out=lambda text: None), console=lambda text: None)
            with mock.patch.object(fw.time, "sleep"), self.assertLogs(fw.log, "WARNING") as logs:
                got[fails] = (n.telegram([{"text": "hello"}]), http.calls)
            self.assertNotIn("SECRET", "\n".join(logs.output))
        self.assertEqual(got, {1: (7, 2), 2: (None, 2)})

    def test_telegram_skips_common_kinds_and_sends_the_post_wording(self):
        class Sent:
            def __init__(self):
                self.calls = []

            def post(self, url, **kw):
                self.calls.append(kw["json"])
        saved = os.path.join(tempfile.mkdtemp(), "posts_telegram.jsonl")
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", "", "--telegram-posts", saved,
                              "--telegram-skip", "LOST_CONTACT,CONTACT_RESTORED,POSITION_JUMP"])
        http = Sent()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "@c"}):
            n = fw.Notifier(args, http, fw.Announcer(args, out=lambda text: None), console=lambda text: None)
        kw = dict(remote=False, traffic="ARR", route=None)
        n.send(alert_rec("LOST_CONTACT", "silent 124s; last 5875 ft, 56 nm from TLV, track 165 deg", **kw))
        n.send(alert_rec("CONTACT_RESTORED", "heard again after 300s", **kw))
        n.send(alert_rec("POSITION_JUMP", "90.0 nm in 20s (~16200 kt) [also: LOST_CONTACT]", **kw))
        # a course change rests on positions too (GPS jamming: N143, LY844, 25 Oct 2026)
        n.send(alert_rec("LOST_CONTACT", "silent 61s; last 8000 ft, track 310 deg [also: COURSE_CHANGE]", **kw))
        n.send(alert_rec("POSITION_JUMP", "23.8 nm in 19s (~4500 kt) [also: COURSE_CHANGE]", **kw))
        self.assertEqual(http.calls, [])
        n.send(alert_rec("LOST_CONTACT", "silent 124s; last 5875 ft, track 165 deg [also: VERTICAL_RATE]",
                         route_text="A <-> B", **kw))
        n.send(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", **kw))
        self.assertEqual(len(http.calls), 2)
        text = http.calls[0]["text"]
        self.assertEqual(http.calls[0]["parse_mode"], "HTML")
        self.assertIn("Lost contact: FZ1073 (A6-FKF, B38M) A &lt;-&gt; B - FL150", text)
        self.assertIn('<a href="https://globe.adsbexchange.com/?icao=8965d1&amp;showTrace=2026-09-30">Replay</a>', text)
        with open(saved, encoding="utf-8") as f:
            lines = [json.loads(line) for line in f]
        self.assertEqual([(p["kind"], p["sent"]) for p in lines], [("LOST_CONTACT", True), ("EMERGENCY", True)])
        self.assertIn("Lost contact: FZ1073 (A6-FKF, B38M) A <-> B - FL150", lines[0]["text"])

    def test_long_details_are_cut_to_the_limit(self):
        ann, _ = self.make()
        post = ann.announce(alert_rec("TOWARD_ISRAEL", "not bound for Israel " + "x" * 400))
        self.assertLessEqual(len(post["text"]), fw.Announcer.LIMIT)
        self.assertIn("…", post["text"])

    def test_one_thread_per_flight_and_hijack_code_starts_a_new_post(self):
        ann, _ = self.make()
        first = ann.announce(alert_rec("VERTICAL_RATE", "DESCENT -19456 ft/min, -26.1 deg at 32325 ft", 22))
        turn = ann.announce(alert_rec("COURSE_CHANGE", "track 298 -> 213 deg (85 deg in 127s) at 15000 ft", 25))
        self.assertIsNone(first["reply_to"])
        self.assertEqual((turn["root"], turn["reply_to"]), (first["id"], first["id"]))
        self.assertNotIn("A6-FKF", turn["text"])  # replies don't repeat the identification
        hijack = ann.announce(alert_rec("EMERGENCY", "squawk 7500 (HIJACK)", 35))
        self.assertIsNone(hijack["reply_to"], "a hijack code is a top-level post, not a reply")
        later = ann.announce(alert_rec("OFF_COURSE", "TLV arrival heading 104 deg, 169 deg away from TLV", 45))
        self.assertEqual(later["root"], hijack["id"])
        other = ann.announce(alert_rec("LOST_CONTACT", "silent 64s; last 9125 ft, track 308 deg", 46, hexid="748051"))
        self.assertIsNone(other["reply_to"])

    def test_contact_restored_only_as_a_reply(self):
        ann, _ = self.make()
        self.assertIsNone(ann.announce(alert_rec("CONTACT_RESTORED", "heard again at 16175 ft")))
        ann.announce(alert_rec("LOST_CONTACT", "silent 64s; last 9125 ft, track 308 deg", 10))
        self.assertIsNotNone(ann.announce(alert_rec("CONTACT_RESTORED", "heard again at 16175 ft", 14)))

    def test_hourly_cap_never_holds_back_priority_5(self):
        ann, _ = self.make("--announce-max-per-hour", "2")
        for i in range(3):
            ann.announce(alert_rec("SHARP_TURN", "8 -> 90 deg in 28s at 356 kt (~53 deg bank)", i, hexid=f"a{i}"))
        self.assertEqual(ann.count, 2)
        self.assertIsNotNone(ann.announce(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", 5)))

    def test_posts_are_written_as_json_lines(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "posts.jsonl")
            ann, _ = self.make("--posts", path)
            ann.announce(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)"))
            with open(path, encoding="utf-8") as f:
                rows = [json.loads(line) for line in f]
        self.assertEqual(rows[0]["kind"], "EMERGENCY")
        self.assertIn("segments", rows[0])

    def test_monitor_alerts_reach_the_feed(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        printed = []
        mon.notifier = fw.Notifier(mon.args, mon.http, fw.Announcer(mon.args, out=printed.append),
                                  console=lambda text: None)
        mon.args.posts = ""
        feed.local = {"738001"}
        feed.aircraft["738001"] = airborne(32.5, 34.5, 30000, squawk="7700")
        step(mon, clock)
        self.assertEqual(len(printed), 1)
        self.assertIn("Emergency code 7700", printed[0])
        self.assertIn("LY315", printed[0])  # callsign ELY315 -> IATA flight number


if __name__ == "__main__":
    unittest.main()


class BlueskyTests(unittest.TestCase):
    """Announcements posted to Bluesky with a fake atproto client: threads as the Announcer threads them, a failed
    post never stops the next, skipped kinds stay off, and nothing happens without the account in the environment."""

    class FakeClient:
        def __init__(self, fail=()):
            self.posts, self.fail, self.logins = [], set(fail), []

        def login(self, handle, password):
            self.logins.append(handle)

        def send_post(self, segments, reply_to=None):
            n = len(self.posts) + 1
            if n in self.fail:
                self.posts.append(None)
                raise RuntimeError("Bluesky said no")
            text = "".join(s.get("text") or s["link"] for s in segments)
            self.posts.append({"n": n, "text": text, "reply_to": reply_to, "url": f"https://bsky.app/post/{n}"})
            return types.SimpleNamespace(url=f"https://bsky.app/post/{n}", n=n)

    def make(self, fail=(), env=True, *argv):
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", "", "--telegram-posts", "",
                              "--bluesky-posts", "", *argv])
        fake = self.FakeClient(fail)
        envs = {"BLUESKY_HANDLE": "fw.bsky.social", "BLUESKY_APP_PASSWORD": "app-pw"} if env else {}
        with mock.patch.dict(os.environ, envs, clear=False):
            for k in ("BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD", "Bluehandle", "Blueword"):
                if not env:
                    os.environ.pop(k, None)
            bsky = fw.Bluesky(args, client_factory=lambda: fake)
        n = fw.Notifier(args, None, fw.Announcer(args, out=lambda text: None), console=lambda text: None, bluesky=bsky)
        return n, fake

    def test_the_astro_bots_account_is_never_used(self):
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", "", "--bluesky-posts", ""])
        with mock.patch.dict(os.environ, {"Bluehandle": "astro.bsky.social", "Blueword": "pw"}, clear=False):
            for k in ("BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD"):
                os.environ.pop(k, None)
            self.assertFalse(fw.Bluesky(args, client_factory=lambda: None).enabled)

    def test_a_flight_is_one_thread(self):
        n, fake = self.make()
        n.send(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", airline="Flydubai", remote=True, traffic="ARR", route=None))
        n.send(alert_rec("VERTICAL_RATE", "DESCENT -8000 ft/min, -14.0 deg", minute=3, remote=True, traffic="ARR", route=None))
        self.assertEqual(len(fake.posts), 2)
        self.assertIsNone(fake.posts[0]["reply_to"])
        self.assertIn("Emergency code 7700: FZ1073 Flydubai", fake.posts[0]["text"])
        first = fake.posts[1]["reply_to"]
        self.assertEqual(first["parent"].n, 1)
        self.assertEqual(first["root"].n, 1)
        self.assertEqual(fake.logins, ["fw.bsky.social"])   # one login for the run

    def test_a_failed_post_does_not_stop_the_next(self):
        n, fake = self.make(fail={1})
        n.send(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", remote=True, traffic="ARR", route=None))
        n.send(alert_rec("VERTICAL_RATE", "DESCENT -8000 ft/min, -14.0 deg", minute=3, remote=True, traffic="ARR", route=None))
        self.assertIsNone(fake.posts[0])
        self.assertIsNone(fake.posts[1]["reply_to"])   # its parent never made it: top-level

    def test_skipped_kinds_and_no_account(self):
        n, fake = self.make()
        n.send(alert_rec("LOST_CONTACT", "silent 120s, last track 90 deg", remote=True, traffic="ARR", route=None))
        self.assertEqual(fake.posts, [])
        n, fake = self.make(env=False)
        self.assertFalse(n.bluesky.enabled)
        n.send(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", remote=True, traffic="ARR", route=None))
        self.assertEqual(fake.posts, [])


class PlotProbeTests(unittest.TestCase):
    """tools/plot_alert.py runs Monitor.check_vrate offline on every trace report ("first detection")."""
    def test_plot_finds_the_dive_offline(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        import plot_alert
        states = lift()
        air = [{"t": 1_791_187_200 + 10 * i, "lat": st["lat"], "lon": st["lon"], "alt": st["alt_baro"],
                "track": st["track"], "gs": st["gs"], "vrate": st["baro_rate"], "ground": False}
               for i, st in enumerate(states) if i not in (9, 10)]  # (no history 30-45 s before the dive)
        eps = plot_alert.vrate_episodes(air, {"hex": "739215", "callsign": "4XDAN", "type": "P750"})
        self.assertEqual([e["dir"] for e in eps], ["DESCENT"])


class Run18OctTests(unittest.TestCase):
    """False alarms of the run of 18 Oct 2026 (the API refused most polls for hours)."""

    def test_aircraft_last_heard_before_our_outage_is_not_lost(self):
        """13:48-15:30 IDT no poll answered; 6 aircraft heard before it were "silent 6182s" when polls came back."""
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local.add("999999")
        feed.aircraft["999999"] = airborne(31.0, 34.0, 20000, flight="KEEP1")
        fly(mon, feed, clock, "4a3122", path(31.9, 35.0, [300] * 6, [9000] * 6, gs=250), flight="AIZ1806")
        feed.local.discard("4a3122")
        del feed.aircraft["4a3122"]  # (landed meanwhile)
        feed.limited.add("/v2/")
        for _ in range(60):  # 10 min of refused polls
            step(mon, clock)
        feed.limited.clear()
        for _ in range(30):
            step(mon, clock)
        self.assertEqual(kinds(alerts), [])
        self.assertTrue(mon.tracks["4a3122"].lost)

    def test_silence_seen_to_begin_while_polls_are_sparse_is_still_lost_contact(self):
        """Answered polls 60 s apart (the rest refused): formerly no lost-contact check at all."""
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.local.add("999999")
        feed.aircraft["999999"] = airborne(31.0, 34.0, 20000, flight="KEEP1")
        fly(mon, feed, clock, "4a3122", path(32.4, 34.0, [300] * 4, [20000] * 4, gs=450, dt=60), dt=60,
            flight="AIZ1806")
        feed.local.discard("4a3122")
        del feed.aircraft["4a3122"]
        for _ in range(5):
            step(mon, clock, 60)
        self.assertEqual(kinds(alerts), ["LOST_CONTACT"])

    def test_refused_trace_files_are_not_asked_again_for_a_while(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.refused.add("/data/traces/")
        t = mon.tracks.setdefault("739215", fw.Track("739215"))
        for _ in range(5):
            mon.trace_left = 3
            self.assertIsNone(mon.recent_trace(t))
            clock.t += 10
        self.assertEqual(sum(p.startswith("/data/traces/") for _, p in feed.calls), 1)
        clock.t += fw.TRACE_REFUSED_S
        mon.trace_left = 3
        mon.recent_trace(t)
        self.assertEqual(sum(p.startswith("/data/traces/") for _, p in feed.calls), 2)
        self.assertEqual(mon.trace_refused[1], 2 * fw.TRACE_REFUSED_S)  # refused again: a longer pause

    def test_departure_heard_again_climbing_out_of_its_destination_is_its_next_flight(self):
        """ELY353 TLV -> MUC, unheard 100 min, then climbing out of Munich still as ELY353, turning toward
        TLV: "TLV departure heading back to TLV, 1427 nm out"."""
        mon, feed, clock, alerts = with_board([board_row("LY", "353", "D", local_time(mon_clock(), -3), "MUC")])
        ident = dict(flight="ELY353", r="4X-EKT", t="B738")
        fly(mon, feed, clock, "738061", path(47.24, 14.32, [306] * 6, [31250] * 6), **ident)
        t = mon.tracks["738061"]
        self.assertEqual(t.sched.direction, "DEP")
        feed.local.discard("738061")
        del feed.aircraft["738061"]
        clock.t += 6000
        out = path(48.35, 11.80, [80] * 6 + [114] * 30, [2750 + 300 * i for i in range(36)], gs=280)
        fly(mon, feed, clock, "738061", out, **ident)
        self.assertNotIn("TURNING_BACK", kinds(alerts))
        self.assertIsNone(t.sched)
        self.assertEqual(mon.classify(t)[0], "?")

    def test_on_the_ground_before_a_gap_is_no_take_off(self):
        """11 EARLY_DESCENTs on arrivals descending into their destinations "1-8 min after take-off", after
        2 h of refused polls."""
        mon, feed, clock, alerts = make(["--no-routes"])
        ident = dict(flight="ELY5115", r="4X-EKB", t="B738", category="A3")
        fly(mon, feed, clock, "738070", [dict(lat=32.0, lon=34.88, alt_baro="ground", gs=10, track=90)] * 3, **ident)
        clock.t += 2 * 3600
        fly(mon, feed, clock, "738070", path(41.5, 41.4, [90] * 30, [22800 - 200 * i for i in range(30)], gs=300),
            **ident)
        self.assertNotIn("EARLY_DESCENT", kinds(alerts))
        self.assertEqual(mon.tracks["738070"].takeoff, 0)

    def test_first_airborne_altitude_is_no_climb_peak(self):
        """ELY5137 (4X-EKR, B738, TLV -> PFO) was first heard in the air at "7,425 ft", a minute later at 2,750 ft
        (-2,752 ft/min), then climbed on to Paphos: EARLY_DESCENT "4,675 ft below the 7,425 ft it climbed to, 1 min after
        take-off" on Telegram (12 Nov 2026). The peak counts only held on two reports; a climb to 7,425 ft held, then
        down, still alerts."""
        got = {}
        for case in ("first", "held"):
            mon, feed, clock, alerts = with_routes()
            mon.routes["ELY5137"] = (clock(), "LLBG-LHBP")
            ident = dict(flight="ELY5137", r="4X-EKR", t="B738", category="A3")
            fly(mon, feed, clock, "738062", [dict(lat=32.0114, lon=34.8867, alt_baro="ground", gs=10, track=315)] * 3,
                **ident)
            alts = ([7425] + [2750 + 300 * i for i in range(20)] if case == "first"
                    else [1000 + 600 * i for i in range(12)] + [7425 - 400 * i for i in range(12)])
            fly(mon, feed, clock, "738062", path(32.0114, 34.8867, [315] * len(alts), alts, gs=220), **ident)
            got[case] = "EARLY_DESCENT" in kinds(alerts)
        self.assertEqual(got, {"first": False, "held": True})

    def test_early_descent_only_on_the_board_or_toward_its_route_destination(self):
        """AYT253 (Ayeet E145, no route, 25 Oct 2026) descended into Ramon AB 9 min after take-off; 6H999 (A332, off the
        board, route data LLBG-LCLK) flew out over the Dead Sea and back to TLV (30 Oct 2026). Both EARLY_DESCENT on
        Telegram. Here a route-data flight alerts only on its way toward its destination (Budapest, NW)."""
        got = {}
        for heading, route in ((270, None), (100, "LLBG-LHBP"), (315, "LLBG-LHBP")):
            mon, feed, clock, alerts = with_routes()
            if route:
                mon.routes["ISR999"] = (clock(), route)
            ident = dict(flight="ISR999", r="4X-BAK", t="A332", category="A5")
            fly(mon, feed, clock, "738208", [dict(lat=32.0114, lon=34.8867, alt_baro="ground", gs=10, track=heading)] * 3,
                **ident)
            fly(mon, feed, clock, "738208", path(32.0114, 34.8867, [heading] * 24,
                                                 [1000 + 600 * i for i in range(18)] + [11200 - 300 * i for i in range(6)],
                                                 gs=250), **ident)
            got[(heading, route)] = "EARLY_DESCENT" in kinds(alerts)
        self.assertEqual(got, {(270, None): False, (100, "LLBG-LHBP"): False, (315, "LLBG-LHBP"): True})

    def test_reversal_descending_near_any_airfield_without_route(self):
        """RJ872 (E290, no board row nor route) turned 14 -> 246 deg at FL168 descending, 26 nm E of Sabiha Gokcen
        (29 Oct 2026): a COURSE_CHANGE on Telegram. Level, the same turn still alerts."""
        got = {}
        for rate in (-1000, 0):
            mon, feed, clock, alerts = make([])
            mon.standing.fields = [(33.10, 33.45, "LTFJ")]  # (a local checkout's list; moved into our circle)
            mon.standing.all_fields = lambda: mon.standing.fields
            tracks = [14] * 8 + [14 + 29 * i for i in range(1, 9)] + [246] * 16
            fly(mon, feed, clock, "740123", path(32.90, 33.90, tracks,
                                                 [17000 + rate * i // 6 for i in range(len(tracks))], gs=300),
                flight="RJA872", r="JY-RED", t="E290")
            got[rate] = "COURSE_CHANGE" in kinds(alerts, "740123")
        self.assertEqual(got, {-1000: False, 0: True})

    def test_reversal_descending_by_the_time_it_is_reported_without_route(self):
        """TVF35KJ (B738, no board row nor route) turned 255 -> 330 deg ~21 nm SE of Lyon from 12,000 ft, reported at
        10,600 ft, onto its arrival (17 Nov 2026): level when the turn began. Level all through, it still alerts."""
        got = {}
        for case in ("descends after", "level"):
            mon, feed, clock, alerts = make([])
            mon.standing.fields = [(33.10, 33.45, "LFLL")]  # (a local checkout's list; moved into our circle)
            mon.standing.all_fields = lambda: mon.standing.fields
            tracks = [14] * 8 + [14 + 29 * i for i in range(1, 9)] + [246] * 16
            alts = [12000] * 16 + ([12000 - 100 * i for i in range(1, 17)] if case == "descends after" else [12000] * 16)
            fly(mon, feed, clock, "39e6a1", path(32.90, 33.90, tracks, alts, gs=300), flight="TVF35KJ", r="F-GZHX",
                t="B738")
            got[case] = "COURSE_CHANGE" in kinds(alerts, "39e6a1")
        self.assertEqual(got, {"descends after": False, "level": True})

    def test_reversal_on_its_own_far_airports_routing_within_50_nm(self):
        """THY6DW (OLBA-LTFM) turned 351 -> 281 deg at 9,025 ft 35.4 nm from Istanbul, onto its arrival (30 Oct 2026):
        a COURSE_CHANGE on Telegram, the radius was 35 nm. Farther out the same turn still alerts."""
        got = {}
        for nm in (45, 60):
            mon, feed, clock, alerts = with_routes()
            feed.files["airports/schema-01/H/HE.csv"] = feed.files["airports/schema-01/H/HE.csv"].replace(
                "32.60,30.00", "33.30,32.60")  # (moved into our circle)
            start = fw.destination(33.30, 32.60, 90, nm + 20 * 300 / 3600 * 10 + 2)
            tracks = [270] * 20 + [270 + 15 * i for i in range(1, 7)] + [0] * 38  # (near its destination: TURN_LOOP_S)
            fly(mon, feed, clock, "740111", path(*start, tracks, [20000 - 150 * i for i in range(len(tracks))], gs=300),
                flight="RJA111", r="JY-AYA", t="A320")
            got[nm] = "COURSE_CHANGE" in kinds(alerts, "740111")
        self.assertEqual(got, {45: False, 60: True})

    def test_climb_judged_by_its_altitude_history(self):
        """VJT495 (CL35) "+5,312 ft/min, +18.7 deg" at 1,725 ft out of TLV, history +2,574 ft/min (~9 deg), 30 Oct 2026.
        A climb as steep as reported still alerts."""
        got = {}
        for step_ft in (450, 900):
            mon, feed, clock, alerts = make(["--no-routes"])
            states = path(32.05, 34.80, [257] * 10, [1500 + step_ft * i for i in range(10)], gs=150)
            states = [{**st, "baro_rate": 5400} for st in states]
            fly(mon, feed, clock, "4d23dc", states, flight="ELY495", r="4X-EKA", t="B738")
            got[step_ft] = "VERTICAL_RATE" in kinds(alerts)
        self.assertEqual(got, {450: False, 900: True})

    def test_descent_into_its_destination_judged_by_its_altitude_history(self):
        """RB516 DXB -> DAM "-4,288 ft/min, -10.9 deg" at 10,000 ft 12 nm from Damascus, history -2,831 ft/min (~7 deg),
        31 Oct 2026. As steep as reported, or anywhere but its destination, it still alerts."""
        got = {}
        for name, step_ft, dest in (("approach", 470, (33.41, 36.52)), ("steep", 715, (33.41, 36.52)),
                                    ("elsewhere", 470, (41.0, 28.8))):
            mon, feed, clock, alerts = make(["--no-routes"])
            mon.routes["SYR516"] = (clock(), "OMDB-OSDI")
            mon.route_ends = lambda t, dest=dest: [("OMDB", 25.25, 55.36), ("OSDI", *dest)]
            states = path(33.48, 36.73, [250] * 10, [14000 - step_ft * i for i in range(10)], gs=219)
            states = [{**st, "baro_rate": -4288} for st in states]
            fly(mon, feed, clock, "778123", states, flight="SYR516", r="YK-AKA", t="A320")
            got[name] = "VERTICAL_RATE" in kinds(alerts)
        self.assertEqual(got, {"approach": False, "steep": True, "elsewhere": True})

    def test_unknown_flight_descending_near_an_airfield_judged_by_its_altitude_history(self):
        """AYT1260 (Ayeet E145, no board row nor route) "-4,480 ft/min (-10.3 deg) at 3,875 ft", history -2,344 ft/min
        (~5 deg), ~6 nm from Hatzor AB (23 Nov 2026). As steep as reported, or far from any airfield, it still alerts."""
        got = {}
        for name, step_ft, field_nm in (("near", 390, 6), ("steep", 750, 6), ("far", 390, 45)):
            mon, feed, clock, alerts = make([])
            mon.standing.airfield_near = lambda lat, lon, nm=field_nm: ("LLHS", nm)
            states = path(31.85, 34.85, [314] * 10, [7400 - step_ft * i for i in range(10)], gs=245)
            states = [{**st, "baro_rate": -4480} for st in states]
            fly(mon, feed, clock, "738a60", states, flight="AYT1260", r="4X-EMT", t="E145")
            got[name] = "VERTICAL_RATE" in kinds(alerts)
        self.assertEqual(got, {"near": False, "steep": True, "far": True})

    def test_board_departure_heard_far_away_after_its_leg_is_another_leg(self):
        """W46404 (9H-WBY, board TLV -> MXP due 19:18 IST) first found at 22:55 near Rome, then climbing out NE:
        TURNING_BACK "1,209 nm out and closing" (30 Oct 2026). Found there while its leg could still be on the way,
        it is ours (OS82 diverted to Sofia unseen, 18 Oct 2026)."""
        got = {}
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "airports", "schema-01", "L"))
            with open(os.path.join(d, "airports", "schema-01", "L", "LI.csv"), "w") as f:
                f.write("Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                        "LIMC,Malpensa,LIMC,MXP,Milan,IT,45.6306,8.7281,768\n")
            for hours in (-5, -1):
                mon, feed, clock, alerts = with_board([board_row("W4", "6404", "D", local_time(mon_clock(), hours),
                                                                 "MXP")])
                mon.standing = fw.StandingData(mon.http, d)
                ident = dict(flight="WMT6404", r="9H-WBY", t="A21N")
                fly(mon, feed, clock, "4d2405", [dict(lat=41.80, lon=12.24, alt_baro="ground", gs=8, track=160)] * 3,
                    **ident)
                fly(mon, feed, clock, "4d2405", path(41.80, 12.24, [100] * 10 + [55] * 30,
                                                     [1500 + 600 * i for i in range(40)], gs=280), **ident)
                got[hours] = ("TURNING_BACK" in kinds(alerts), mon.tracks["4d2405"].sched is None)
        self.assertEqual(got, {-5: (False, True), -1: (True, False)})

    def test_departure_first_heard_heading_home_after_its_leg_could_be_flown(self):
        """W46404 (9H-WAV, TLV -> MXP due 19:03 IST, 1,461 nm: 3.5 h at STOP_KT) first found at 22:56 at FL350 over the
        Adriatic heading 62 deg, 6 min before leg_over: TURNING_BACK "1,130 nm out and closing" (11 Nov 2026). Heading
        away from TLV then, or squawking 7700, it is still ours."""
        got = {}
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "airports", "schema-01", "L"))
            with open(os.path.join(d, "airports", "schema-01", "L", "LI.csv"), "w") as f:
                f.write("Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                        "LIMC,Malpensa,LIMC,MXP,Milan,IT,45.6306,8.7281,768\n")
            for name, track, squawk in (("home", 62, "1225"), ("away", 300, "1225"), ("7700", 62, "7700")):
                mon, feed, clock, alerts = with_board([board_row("W4", "6404", "D", local_time(mon_clock(), -3.87),
                                                                 "MXP")])
                mon.standing = fw.StandingData(mon.http, d)
                fly(mon, feed, clock, "4d242a", [{**st, "squawk": squawk} for st in
                                                 path(43.0, 15.2, [track] * 30, [35000] * 30, gs=470)],
                    flight="WMT6404", r="9H-WAV", t="A320")
                got[name] = mon.tracks["4d242a"].sched is None
        self.assertEqual(got, {"home": True, "away": False, "7700": False})

    def test_departure_first_heard_on_the_ground_far_away_takes_off_after_its_leg(self):
        """W46404 (9H-WBB, TLV -> MXP due 18:58 IST) first heard on the ground at Rome at 22:29, out at 22:34 heading NE:
        TURNING_BACK "1,212 nm out and closing" (6 Nov 2026), 22 min before leg_over. The leg's flight at STOP_KT is
        3.5 h; one hour after its board time it is still ours (test_board_departure_heard_far_away_after_its_leg...)."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "airports", "schema-01", "L"))
            with open(os.path.join(d, "airports", "schema-01", "L", "LI.csv"), "w") as f:
                f.write("Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                        "LIMC,Malpensa,LIMC,MXP,Milan,IT,45.6306,8.7281,768\n")
            mon, feed, clock, alerts = with_board([board_row("W4", "6404", "D", local_time(mon_clock(), -3.75), "MXP")])
            mon.standing = fw.StandingData(mon.http, d)
            ident = dict(flight="WMT6404", r="9H-WBB", t="A20N")
            fly(mon, feed, clock, "4d2430", [dict(lat=41.80, lon=12.24, alt_baro="ground", gs=8, track=160)] * 3, **ident)
            self.assertFalse(mon.leg_over(mon.tracks["4d2430"], mon.tracks["4d2430"].last))
            fly(mon, feed, clock, "4d2430", path(41.80, 12.24, [100] * 10 + [55] * 30,
                                                 [1500 + 600 * i for i in range(40)], gs=280), **ident)
            self.assertNotIn("TURNING_BACK", kinds(alerts))
            self.assertIsNone(mon.tracks["4d2430"].sched)

    def test_circuits_near_amman_with_no_route_are_not_holding(self):
        """RJA017 (A321 JY-AYV): took off from Amman and circled east of it at 4,300 ft 2 h later."""
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "740736", racetrack(10, start=(31.68, 36.20), alt=4300, gs=180), flight="RJA017",
            r="JY-AYV", t="A321")
        self.assertNotIn("HOLDING", kinds(alerts))

    def test_air_haifa_circling_low_with_no_route_is_holding(self):
        """HFA762 (4X-IHD, AT76): no board row (Haifa's flights are not on TLV's) nor route, circled 60 min at ~2,900 ft
        and was taken for training (6 Dec 2026). Air Haifa flies scheduled flights only."""
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "739603", racetrack(10, start=(32.9, 34.8), alt=2925, gs=180), flight="HFA762",
            r="4X-IHD", t="AT76")
        self.assertIn("HOLDING", kinds(alerts))

    def test_military_trainer_sends_one_fall_at_most(self):
        """CHLE1B (PC21, Jordan): 15 alerts in 31 min of aerobatics, falling up to -16,000 ft/min. Only logged, but for
        one fall in QUIET_FALL_S."""
        mon, feed, clock, alerts = make(["--no-routes"])
        ident = dict(flight="CHLE1B", r="1178", t="PC21", dbFlags=1)
        for k in range(3):  # three dives 10 min apart (beyond the 5-min cooldown)
            fly(mon, feed, clock, "743593", path(32.4, 36.0 + k / 10, [90] * 10, [16000] * 4 + [16000 - 2500 * i for i in
                                                                                       range(1, 7)], gs=250), **ident)
            fly(mon, feed, clock, "743593", path(32.4, 36.2, [270] * 50, [12000 + 80 * i for i in range(50)], gs=250),
                **ident)
        self.assertEqual(kinds(alerts), ["VERTICAL_RATE"])

    def test_military_fall_after_an_altitude_step_up_is_bad_data(self):
        """BEDLM21 (military B703, MLAT) at 23,600 ft read 54,500 ft for a moment, then 12 min later fell to 1,100 ft in
        27 s ("-27,447 ft/min") and read 23,600 again 90 s after: a FALL on Telegram (9 Nov 2026). The same fall with no
        step up before it is still sent."""
        got = {}
        for step in (True, False):
            mon, feed, clock, alerts = make(["--no-routes"])
            alts = [23600] * 20 + ([54500] if step else [23600]) + [23600] * 70 + [23600 - 5600 * i for i in range(1, 5)]
            alts += [1100] * 6
            fly(mon, feed, clock, "738a01", path(32.1, 34.5, [300] * len(alts), alts, gs=330), flight="BEDLM21",
                r="272", t="B703", dbFlags=1)
            got[step] = kinds(alerts, "738a01")
        self.assertEqual(got, {True: [], False: ["VERTICAL_RATE"]})

    def test_routing_corners_added_by_hand(self):
        """The heatmaps that taught turn_zones.json are refused since 31 Oct 2026. Where each turn was reported / began."""
        zones = fw.TurnZones(os.path.join(os.path.dirname(fw.__file__), "turn_zones.json"))
        for name, lat, lon, track in (("MSR720", 30.34, 36.20, 229), ("MSR720", 29.82, 35.51, 229), ("RJA503", 30.13, 35.93, 229),
                                      ("MSC942", 30.62, 36.71, 232), ("AXY591R", 32.60, 32.66, 135), ("AXY591R", 32.9, 32.9, 143),
                                      ("VSV459", 32.18, 32.63, 264), ("RRR9915", 32.17, 32.49, 251), ("RRR9915", 31.99, 32.68, 253)):
            self.assertTrue(zones.expected(lat, lon, track), name)
        # another heading there is still a reversal: back north from the Amman corner, back west from the other
        self.assertFalse(zones.expected(30.3, 36.2, 45))
        self.assertFalse(zones.expected(32.6, 32.7, 300))

    def test_military_sharp_turn_is_only_logged(self):
        """HMR11 / 12 / 13 (PC21, Jordan), 36-44 deg in one formation, and each a follow-up: 2 Nov 2026."""
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "743593", path(32.4, 36.0, [90] * 6, [12000] * 6, gs=250), flight="HMR11", t="PC21", dbFlags=1)
        t = mon.tracks["743593"]
        self.assertFalse(mon.alert(t, "SHARP_TURN", "39 -> 120 deg in 20s at 250 kt (~44 deg bank)", severity=44))
        self.assertEqual(alerts, [])

    def test_large_military_is_only_logged_with_no_follow_up(self):
        """IAM4188 (Italian Air Force AT76) patrolling west of Israel: 7 alerts in 70 min (20 Oct 2026)."""
        mon, feed, clock, alerts = make(["--no-routes"])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(seg)
        ident = dict(flight="IAM4188", r="MM62298", t="AT76", dbFlags=1)
        lap = [85] * 30 + [266] * 30  # (out and back on the same line: a reversal each way, 10 min a lap)
        fly(mon, feed, clock, "33fdd0", path(32.6, 33.2, lap * 4, [15000] * 240, gs=250), **ident)
        self.assertEqual((alerts, ups), ([], []))

    def test_extreme_circumstances_of_a_military_or_private_flight_are_sent(self):
        """The publish table: only the extremes, on each class; everything on an airliner."""
        idents = {"military": dict(flight="724", t="C295", dbFlags=1), "private": dict(flight="BDK12", t="GLF5"),
                  "airliner": dict(flight="TST001", t="A320")}
        for cls, ident in idents.items():
            mon, feed, clock, alerts = make(["--no-routes"])
            fly(mon, feed, clock, "738700", path(32.4, 35.0, [90] * 3, [9000] * 3, gs=200), **ident)
            t = mon.tracks["738700"]
            self.assertEqual(mon.flight_class(t), cls)
            quiet = cls != "airliner"
            for kind, msg, key, sev, sent in (("COURSE_CHANGE", "x", None, 0, not quiet), ("DIVERSION", "x", None, 0, not quiet),
                                              ("VERTICAL_RATE", "DESCENT -5000", "VERTICAL_RATE:DESCENT", 5000, not quiet),
                                              ("VERTICAL_RATE", "DESCENT -9000", "VERTICAL_RATE:DESCENT", 9000, True),
                                              ("LOST_CONTACT", "silent, last heard falling", None, 0, True),
                                              ("EMERGENCY", "7700", "EMERGENCY:7700", 0, True),
                                              ("MEDICAL_FLIGHT", "x", None, 0, True)):
                self.assertEqual(mon.alert(t, kind, msg, key=key, severity=sev), sent, (cls, kind, sev))

    def test_second_fall_of_a_quiet_flight_waits(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "738700", path(32.4, 35.0, [90] * 3, [9000] * 3, gs=200), flight="724", t="C295", dbFlags=1)
        t, key = mon.tracks["738700"], "VERTICAL_RATE:DESCENT"
        self.assertTrue(mon.alert(t, "VERTICAL_RATE", "a", key=key, severity=9000))
        self.assertFalse(mon.alert(t, "VERTICAL_RATE", "b", key=key, severity=18000))  # (no escalation past it)
        last = t.alerted[key]
        t.alerted[key] = (last[0] - fw.QUIET_FALL_S - 1, last[1])
        self.assertTrue(mon.alert(t, "VERTICAL_RATE", "c", key=key, severity=9000))

    def test_emergency_of_a_military_flight_gets_its_follow_up(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(seg)
        fly(mon, feed, clock, "738700", path(32.4, 35.0, [90] * 3, [9000] * 3, gs=200), flight="724", t="C295", dbFlags=1)
        t, now = mon.tracks["738700"], clock()
        t.sent.append(("EMERGENCY", now - 600))
        mon.notifier.tg_threads["738700"] = {"id": 3, "t": now - 600, "last": now - 600, "n": 1}
        mon.telegram_followups(t.last.t + fw.TG_FOLLOWUP_S + 1)
        self.assertEqual(len(ups), 1)

class SecondFeedTests(unittest.TestCase):
    """--fallback-provider (adsb.fi): the local circle when adsb.lol does not answer (18 Oct 2026: ~110 of
    360 polls an hour answered, then none for 2 h twice)."""

    def setUp(self):
        self.mon, self.feed, self.clock, self.alerts = make(["--no-routes", "--fallback-provider", "adsb.fi"])
        self.feed.local = {"999999", "999998", "999997"}
        for i, h in enumerate(sorted(self.feed.local)):
            self.feed.aircraft[h] = airborne(31.5 + i / 10, 34.0, 20000, flight=f"KEEP{i}")

    def test_local_poll_comes_from_the_second_feed_when_the_first_refuses(self):
        mon, feed, clock = self.mon, self.feed, self.clock
        feed.limited.add("/v2/point/")
        fly(mon, feed, clock, "4a3122", path(32.4, 34.0, [300] * 30, [20000] * 30), flight="AIZ1806")
        self.assertEqual(mon.local_feed, "adsb.fi")
        self.assertEqual(len(mon.tracks["4a3122"].samples), 30)
        self.assertTrue(any(p.startswith("/api/v3/lat/") for _, p in feed.calls))
        self.assertEqual(self.alerts, [])

    def test_silence_counts_only_on_the_feed_that_heard_it(self):
        """adsb.fi does not have it: while only adsb.fi answers, its silence is not judged."""
        mon, feed, clock = self.mon, self.feed, self.clock
        fly(mon, feed, clock, "4a3122", path(32.4, 34.0, [300] * 6, [20000] * 6), flight="AIZ1806")
        self.assertEqual(mon.tracks["4a3122"].feed, "adsb.lol")
        feed.unseen_by["opendata.adsb.fi"] = {"4a3122"}
        feed.limited.add("/v2/point/")
        fly(mon, feed, clock, "4a3122", path(32.5, 33.6, [300] * 60, [20000] * 60), flight="AIZ1806")  # 10 min
        self.assertNotIn("LOST_CONTACT", kinds(self.alerts))
        feed.limited.clear()  # adsb.lol back, and it does not have it either: silent now
        feed.local.discard("4a3122")
        for _ in range(30):
            step(mon, clock)
        self.assertNotIn("LOST_CONTACT", kinds(self.alerts))  # (we did not see it go)

    def test_military_list_marks_aircraft_without_db_flags(self):
        mon, feed, clock = self.mon, self.feed, self.clock
        feed.mil.add("ae1234")
        feed.limited.add("/v2/point/")
        fly(mon, feed, clock, "ae1234", path(32.6, 34.6, [90] * 3, [25000] * 3), flight="RCH123", t="C17")
        self.assertTrue(mon.tracks["ae1234"].military)



class FlownOnTests(unittest.TestCase):
    """BBG112 (5B-DEH), TLV -> LCA on the board, on 4 Nov 2026 flew on from Larnaca to Vienna on the same callsign:
    "TLV departure bound for LCLK on the ground 1099 nm from it"."""
    TLV = (32.0114, 34.8867)
    LCA = (34.8751, 33.6249)
    VIE = (48.1103, 16.5697)
    IDENT = dict(flight="BBG112", r="5B-DEH", t="A320")
    HEAD = "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"

    def setup(self, route="LLBG-LCLK"):
        mon, feed, clock, alerts = with_routes()
        feed.files.update({"airports/schema-01/L/LC.csv": self.HEAD + "LCLK,Larnaca,LCLK,LCA,Larnaca,CY,34.8751,33.6249,8\n",
                           "airports/schema-01/L/LO.csv": self.HEAD + "LOWW,Vienna,LOWW,VIE,Vienna,AT,48.1103,16.5697,600\n"})
        mon.routes["BBG112"] = (clock(), route)
        return mon, feed, clock, alerts

    def leave(self, mon, feed, clock, **extra):
        ident = {**self.IDENT, **extra}
        fly(mon, feed, clock, "4c80b8", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=5, track=270)] * 3, **ident)
        fly(mon, feed, clock, "4c80b8", path(*self.TLV, [300] * 6, [1500 + 800 * i for i in range(6)], gs=180), **ident)

    def to_vienna(self, mon, feed, clock, **extra):
        """Heard again at cruise off Rhodes, then down and on the ground at Vienna."""
        ident = {**self.IDENT, **extra}
        fly(mon, feed, clock, "4c80b8", path(36.71, 26.41, [320] * 6, [38000] * 6, gs=420), **ident)
        clock.t += 7200
        fly(mon, feed, clock, "4c80b8", path(48.0, 16.45, [40] * 6, [3000 - 400 * i for i in range(6)], gs=150), **ident)
        fly(mon, feed, clock, "4c80b8", [dict(lat=self.VIE[0], lon=self.VIE[1], alt_baro="ground", gs=12, track=120)] * 4, **ident)

    def test_last_heard_landing_at_its_destination_ends_the_leg(self):
        """156 kt on average over the gap: not "it landed" by speed alone, as the monitor was down for part of it."""
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock)
        fly(mon, feed, clock, "4c80b8", path(34.94, 33.75, [240] * 6, [3000 - 300 * i for i in range(6)], gs=150), **self.IDENT)
        clock.t += 8640
        self.to_vienna(mon, feed, clock)
        self.assertNotIn("DIVERSION", kinds(alerts))

    def test_go_around_heard_soon_is_still_our_leg(self):
        """Low near its destination, heard again 10 min later, landing elsewhere: a diversion."""
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock)
        fly(mon, feed, clock, "4c80b8", path(34.94, 33.75, [240] * 6, [3000 - 300 * i for i in range(6)], gs=150), **self.IDENT)
        clock.t += 600
        fly(mon, feed, clock, "4c80b8", path(34.75, 32.60, [260] * 6, [3000 - 400 * i for i in range(6)], gs=150), **self.IDENT)
        fly(mon, feed, clock, "4c80b8", [dict(lat=34.7180, lon=32.4857, alt_baro="ground", gs=12, track=120)] * 4, **self.IDENT)
        self.assertIn("DIVERSION", kinds(alerts))

    def unheard_near_larnaca(self, **extra):
        """Its approach never heard: last heard at cruise, heard again at 179 kt on average, on to Vienna."""
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock, **extra)
        fly(mon, feed, clock, "4c80b8", path(33.5, 34.2, [320] * 6, [26000] * 6, gs=420), **{**self.IDENT, **extra})
        clock.t += 8640
        self.to_vienna(mon, feed, clock, **extra)
        return alerts

    def test_landing_far_beyond_a_leg_that_should_be_over_is_another_leg(self):
        self.assertNotIn("DIVERSION", kinds(self.unheard_near_larnaca()))

    def test_under_an_emergency_squawk_it_is_still_a_diversion(self):
        self.assertIn("DIVERSION", kinds(self.unheard_near_larnaca(squawk="7700")))

    def test_board_time_counts_when_there_is_a_board_row(self):
        """Take-off unseen (left_at 0): the board's time says the leg is over."""
        mon, feed, clock, alerts = self.setup()
        mon.schedule = fw.Schedule(mon.http, dict(fw.AIRLINE_ICAO), 1e9, 16)
        mon.schedule.fetched = 1e18
        mon.schedule.load([board_row("BZ", "112", "D", local_time(Clock(), 0), "LCA")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        fly(mon, feed, clock, "4c80b8", path(33.5, 34.2, [320] * 6, [26000] * 6, gs=420), **self.IDENT)
        self.assertEqual(mon.tracks["4c80b8"].left_at, 0.0)
        clock.t += 8640
        self.to_vienna(mon, feed, clock)
        self.assertNotIn("DIVERSION", kinds(alerts))

    def test_far_from_its_destination_in_good_time_is_a_diversion(self):
        """TLV -> London landing at Istanbul after 2 h, with hours of that leg left."""
        mon, feed, clock, alerts = self.setup("LLBG-EGLL")
        self.leave(mon, feed, clock)
        clock.t += 7200
        fly(mon, feed, clock, "4c80b8", path(41.26, 28.77, [320] * 6, [3000 - 400 * i for i in range(6)], gs=150), **self.IDENT)
        fly(mon, feed, clock, "4c80b8", [dict(lat=41.2753, lon=28.7519, alt_baro="ground", gs=12, track=120)] * 4, **self.IDENT)
        self.assertIn("DIVERSION", kinds(alerts))

    def test_near_its_destination_late_is_a_diversion(self):
        """Within AWAY_CLIMB_NM of the destination, however late: holding, then an alternate (Paphos for Larnaca)."""
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock)
        fly(mon, feed, clock, "4c80b8", [dict(lat=34.6, lon=33.2, alt_baro=9000, gs=150, track=90)] * 13, dt=600, **self.IDENT)
        fly(mon, feed, clock, "4c80b8", path(34.75, 32.60, [260] * 6, [3000 - 400 * i for i in range(6)], gs=150), **self.IDENT)
        fly(mon, feed, clock, "4c80b8", [dict(lat=34.7180, lon=32.4857, alt_baro="ground", gs=12, track=120)] * 4, **self.IDENT)
        self.assertIn("DIVERSION", kinds(alerts))


class LandingWordsTests(unittest.TestCase):
    """The owner, 4 Nov 2026: "Landed at Vienna; listed for Larnaca", unless something else was wrong with the flight."""
    TLV = (32.0114, 34.8867)
    IST = (41.2753, 28.7519)
    IDENT = dict(flight="ELY357", r="4X-EKA", t="B738")

    def setup(self, route="LLBG-EGLL"):
        mon, feed, clock, alerts = with_routes()
        mon.routes["ELY357"] = (clock(), route)
        mon.standing.airfield_near = lambda lat, lon: ("LTFM", 1.0)
        return mon, feed, clock, alerts

    def leave(self, mon, feed, clock, **extra):
        ident = {**self.IDENT, **extra}
        fly(mon, feed, clock, "738357", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=5, track=270)] * 3, **ident)
        fly(mon, feed, clock, "738357", path(*self.TLV, [300] * 6, [1500 + 800 * i for i in range(6)], gs=180), **ident)

    def land(self, mon, feed, clock, **extra):
        ident = {**self.IDENT, **extra}
        clock.t += 7200
        fly(mon, feed, clock, "738357", path(41.26, 28.77, [320] * 6, [3000 - 400 * i for i in range(6)], gs=150), **ident)
        fly(mon, feed, clock, "738357", [dict(lat=self.IST[0], lon=self.IST[1], alt_baro="ground", gs=12, track=120)] * 4, **ident)

    def diversion(self, alerts):
        hits = [a for a in alerts if a["kind"] == "DIVERSION"]
        self.assertEqual(len(hits), 1, kinds(alerts))
        return hits[0]

    def test_nothing_else_wrong_says_where_it_landed(self):
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock)
        self.land(mon, feed, clock)
        rec = self.diversion(alerts)
        self.assertEqual({k: rec["landing"][k] for k in ("landed", "at", "listed")},
                         {"landed": True, "at": "Istanbul", "listed": "London"})
        self.assertAlmostEqual(rec["landing"]["nm"], fw.haversine_nm(*self.IST, 51.4706, -0.461941), delta=1)
        self.assertIn("departure bound for EGLL", rec["message"])  # (the file and the log keep the full message)
        text = fw.Announcer(mon.args).compose(rec, False)[0]["text"]
        self.assertTrue(text.startswith("\U0001f6ec Landed at Istanbul; listed for London: "), text)
        self.assertNotIn("Diversion", text)
        self.assertNotIn("on the ground", text)
        self.assertIn(f"{rec['landing']['nm']:.0f} nm from London", text)

    def test_cargo_departure_with_route_data_only_is_logged(self):
        """MFX674 (listed LLBG-UTTT, off the board) landed at Ostrava, FDX4393 (listed for Cologne) at CDG, DHL's BCS995
        (listed for Brussels) at Leipzig: "Landed at ...; listed for ..." on Telegram (21-23 Nov 2026). The route data is
        wrong for these operators again and again: only logged. The same flight as an airline's is still sent."""
        got = {}
        for cs in ("MFX674", "ELY357"):
            mon, feed, clock, alerts = self.setup()
            mon.routes[cs] = (clock(), "LLBG-EGLL")
            self.leave(mon, feed, clock, flight=cs)
            with self.assertLogs(fw.log, "INFO") as logs:
                fw.log.info("landing")
                self.land(mon, feed, clock, flight=cs)
            got[cs] = ("DIVERSION" in kinds(alerts), any("not sent: a cargo departure" in m for m in logs.output))
        self.assertEqual(got, {"MFX674": (False, True), "ELY357": (True, False)})

    def test_back_where_its_arrival_came_from_is_its_rotation(self):
        """AIZ301 (LZ-EAG, 13 Nov 2026) came in as IZ302 KTW -> TLV, left as AIZ301 (listed LLBG-EGFF, off the board) and
        landed at Katowice: "Landed at Katowice; listed for Cardiff" on Telegram."""
        mon, feed, clock, alerts = self.setup()
        mon.routes["ELY358"] = (clock(), "LTFM-LLBG")
        ident = {**self.IDENT, "flight": "ELY358"}
        fly(mon, feed, clock, "738357", path(32.1, 34.82, [150] * 6, [3000 - 400 * i for i in range(6)], gs=150), **ident)
        fly(mon, feed, clock, "738357", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=12, track=270)] * 4,
            **ident)
        self.assertEqual(mon.tracks["738357"].prev_from[0], "LTFM")
        clock.t += 3600
        self.leave(mon, feed, clock)
        with self.assertLogs(fw.log, "INFO") as logs:
            self.land(mon, feed, clock)
        self.assertNotIn("DIVERSION", kinds(alerts))
        self.assertTrue(any("where its arrival at TLV came from" in m for m in logs.output), logs.output)
        # elsewhere, it is one
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock)
        mon.tracks["738357"].prev_from = ("EPKT", 50.4743, 19.08)
        self.land(mon, feed, clock)
        self.diversion(alerts)

    def test_an_arrival_is_listed_for_our_airport(self):
        mon, feed, clock, alerts = self.setup("LHBP-LLBG")
        mon.standing.airport("LLBG")
        self.land(mon, feed, clock)
        rec = self.diversion(alerts)
        self.assertEqual(rec["landing"]["listed"], "Tel Aviv")
        self.assertIsNone(rec["landing"]["nm"])

    def test_a_turn_or_other_trouble_in_this_leg_keeps_diversion(self):
        for kind in ("SHARP_TURN", "COURSE_CHANGE", "TURNING_BACK", "OFF_COURSE", "VERTICAL_RATE:DESCENT", "EARLY_DESCENT",
                     "ALTITUDE_WOBBLE", "HOLDING", "ABORTED_LANDING", "TOWARD_ISRAEL", "MEDICAL_FLIGHT"):
            mon, feed, clock, alerts = self.setup()
            self.leave(mon, feed, clock)
            mon.tracks["738357"].alerted[kind] = (clock(), 0)
            self.land(mon, feed, clock)
            self.assertNotIn("landing", self.diversion(alerts), kind)

    def test_coverage_and_gps_alerts_are_not_trouble(self):
        for kind in ("LOST_CONTACT", "CONTACT_RESTORED", "POSITION_JUMP"):
            mon, feed, clock, alerts = self.setup()
            self.leave(mon, feed, clock)
            mon.tracks["738357"].alerted[kind] = (clock(), 0)
            self.land(mon, feed, clock)
            self.assertIn("landing", self.diversion(alerts), kind)

    def test_trouble_on_its_leg_before_does_not_count(self):
        mon, feed, clock, alerts = self.setup()
        mon.routes["ELY357"] = (clock(), "LLBG-EGLL")
        clock.t += 600
        fly(mon, feed, clock, "738357", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=5, track=270)], **self.IDENT)
        mon.tracks["738357"].alerted["SHARP_TURN"] = (clock() - 300, 0)
        clock.t += 60
        fly(mon, feed, clock, "738357", path(*self.TLV, [300] * 6, [1500 + 800 * i for i in range(6)], gs=180), **self.IDENT)
        self.land(mon, feed, clock)
        self.assertIn("landing", self.diversion(alerts))

    def test_an_emergency_keeps_diversion(self):
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock, squawk="7700")
        self.land(mon, feed, clock, squawk="7700")
        self.assertNotIn("landing", self.diversion(alerts))

    def test_a_lone_status_report_keeps_diversion(self):
        mon, feed, clock, alerts = self.setup()
        self.leave(mon, feed, clock)
        t = mon.tracks["738357"]
        t.status_at, t.status_seen = clock(), "nordo"
        self.land(mon, feed, clock)
        self.assertNotIn("landing", self.diversion(alerts))

    def test_flown_back_keeps_diversion(self):
        """No alert on the way, seen or not: farther out before than where it landed."""
        for dep in (True, False):
            mon, feed, clock, alerts = self.setup("LLBG-EGLL" if dep else "EGLL-LLBG")
            if dep:
                self.leave(mon, feed, clock)
            clock.t += 7200
            fly(mon, feed, clock, "738357", path(41.26, 28.77, [320] * 6, [3000 - 400 * i for i in range(6)], gs=150), **self.IDENT)
            t = mon.tracks["738357"]
            if dep:
                t.max_dist = mon.dist(t.last) + 60
            else:
                t.orig_max = fw.haversine_nm(t.last.lat, t.last.lon, 51.4706, -0.461941) + 60
            fly(mon, feed, clock, "738357", [dict(lat=self.IST[0], lon=self.IST[1], alt_baro="ground", gs=12, track=120)] * 4, **self.IDENT)
            self.assertNotIn("landing", self.diversion(alerts), dep)

    def test_silent_at_runway_height_by_an_airport_names_it(self):
        """BZ217 BUD -> TLV (8 Nov 2026): last heard at -500 ft 1 nm from Thessaloniki, "Probably landing elsewhere"."""
        mon = make()[0]
        t = fw.Track("4521bf")
        t.samples.append(fw.Sample(t=1000.0, lat=40.52, lon=22.96, alt=-500, gs=140, track=100, vrate=-700, on_ground=False))
        mon.args.icao, mon.args.airport = "LLBG", "TLV"
        with mock.patch.object(mon, "other_end", return_value=("LHBP", 47.43, 19.26)), \
                mock.patch.object(mon, "city", side_effect=lambda icao, default="": {"LGTS": "Thessaloniki"}.get(icao, icao)):
            mon.standing.airfield_near = lambda lat, lon: ("LGTS", 1.0)
            mon.standing.elev["LGTS"] = 22
            self.assertEqual(mon.landing_words(t, "ARR", False)["at"], "Thessaloniki")
            t.samples[-1].alt = 4000  # passing over it, coming down: not named from the full list
            self.assertIsNone(mon.landing_words(t, "ARR", False)["at"])

    def test_coming_down_unheard_is_not_said_to_have_landed(self):
        ann = fw.Announcer(make()[0].args)
        rec = alert_rec("DIVERSION", "TLV arrival went silent descending through 1475 ft", alt=1475,
                        landing={"landed": False, "at": "LCA", "listed": "Tel Aviv", "nm": None})
        self.assertEqual(ann.headline(rec)[1], "Probably landing at LCA; listed for Tel Aviv")
        self.assertIn("1475 ft", ann.compose(rec, False)[0]["text"])
        rec["landing"]["at"] = None
        self.assertEqual(ann.headline(rec)[1], "Probably landing elsewhere; listed for Tel Aviv")

    def test_not_called_a_diversion_in_links_and_summaries(self):
        """The map's a=, the follow-up's "Alerts:" and the picture, the board's warnings."""
        t = fw.Track("738357")
        t.sent.append(("DIVERSION", 100.0))
        t.sent.append(("DIVERSION", 200.0))
        t.elsewhere_at = 200.0
        self.assertIn("a=LANDED_ELSEWHERE~-100.LANDED_ELSEWHERE~0", fw.external_links(t, 200.0, "https://x/y")["map"])
        t.sent.append(("DIVERSION", 300.0))  # (trouble in between: called a diversion from then)
        self.assertEqual(t.shown_kind("DIVERSION", 300.0), "DIVERSION")
        self.assertEqual(t.shown_kind("RETURNED", 100.0), "RETURNED")
        self.assertEqual(fw.Announcer.NAMES[t.shown_kind("DIVERSION", 200.0)], "landed elsewhere")

    def test_restart_keeps_the_words(self):
        self.assertIn("elsewhere_at", fw.STATE_FIELDS)

    def test_follow_up_and_picture_say_landed_elsewhere(self):
        mon, feed, clock, alerts = make(["--telegram-images", "--no-routes"])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append((seg, kw))
        fly(mon, feed, clock, "4c80b8", path(48.11, 16.57, [90] * 3, [0] * 3, gs=10), flight="BBG112", on_ground=True)
        t = mon.tracks["4c80b8"]
        t.samples.append(fw.Sample(**{**fw.asdict(t.last), "on_ground": True, "gs": 10}))
        at = t.last.t
        t.sent.append(("DIVERSION", at))
        t.alerted["DIVERSION"] = (at, 0)
        t.elsewhere_at = at
        mon.notifier.tg_threads["4c80b8"] = {"id": 7, "t": at - 600, "last": at, "n": 1}
        mon.telegram_followups(at + 130)
        text = "".join(x.get("text") or x["link"] for x in ups[0][0])
        self.assertIn("landed elsewhere", text)
        self.assertNotIn("diversion", text)
        self.assertEqual([n for n, _ in ups[0][1]["image"]["alerts"]], ["landed elsewhere"])
        self.assertIn("a=LANDED_ELSEWHERE~0", "".join(x.get("url", "") for x in ups[0][0]))

    def test_board_warnings_say_landed_elsewhere(self):
        mon, *_ = make()
        rec = alert_rec("DIVERSION", "TLV departure bound for LCLK", remote=True, traffic="DEP", route="LLBG-LCLK",
                        landing={"landed": True, "at": "Vienna", "listed": "Larnaca", "nm": 1099})
        fw.Notifier.send(mon.notifier, rec)  # (make() records instead of sending)
        self.assertEqual([a[3] for a in mon.notifier.board_alerts], ["LANDED_ELSEWHERE"])


class SquawkCaseTests(unittest.TestCase):
    """Misses found by replaying the AeroSignals squawk cases (tools/squawk_cases.py, 19 Oct 2026)."""
    TLV = (32.0114, 34.8867)

    def test_departure_landing_short_of_its_destination_is_a_diversion(self):
        """LY357 TLV -> FRA (7700) landed at Belgrade: only EMERGENCY."""
        mon, feed, clock, alerts = with_routes()
        mon.routes["ELY357"] = (clock(), "LLBG-LHBP")
        ident = dict(flight="ELY357", r="4X-EKA", t="B738")
        fly(mon, feed, clock, "738357", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=5, track=270)] * 3,
            **ident)
        fly(mon, feed, clock, "738357", path(*self.TLV, [300] * 6, [1500 + 800 * i for i in range(6)], gs=180), **ident)
        clock.t += 5400
        fly(mon, feed, clock, "738357", path(44.95, 20.10, [130] * 6, [3000 - 400 * i for i in range(6)], gs=150),
            **ident)
        fly(mon, feed, clock, "738357", [dict(lat=44.8206, lon=20.3043, alt_baro="ground", gs=12, track=120)] * 4,
            **ident)
        hits = [a for a in alerts if a["kind"] == "DIVERSION"]
        self.assertEqual(len(hits), 1, kinds(alerts))
        self.assertIn("departure bound for LHBP", hits[0]["message"])

    def test_route_alone_does_not_make_a_departure(self):
        """The same landing by an aircraft never seen leaving TLV (stale route data): not a diversion."""
        mon, feed, clock, alerts = with_routes()
        mon.routes["ELY357"] = (clock(), "LLBG-LHBP")
        fly(mon, feed, clock, "738357", path(44.95, 20.10, [130] * 6, [3000 - 400 * i for i in range(6)], gs=150),
            flight="ELY357", r="4X-EKA", t="B738")
        fly(mon, feed, clock, "738357", [dict(lat=44.8206, lon=20.3043, alt_baro="ground", gs=12, track=120)] * 4,
            flight="ELY357", r="4X-EKA", t="B738")
        self.assertNotIn("DIVERSION", kinds(alerts))

    def test_low_return_under_an_emergency_squawk(self):
        """DL2692 MSP -> JFK squawked 7700 at 3,775 ft and landed back."""
        mon, feed, clock, alerts = with_board([board_row("LY", "5", "D", local_time(Clock(), 0), "ATH")])
        ident = dict(flight="ELY005", r="4X-EKA", t="B738")
        fly(mon, feed, clock, "738005", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=5, track=270)] * 3,
            **ident)
        out = path(*self.TLV, [270] * 12 + [90] * 12, [1000 + 250 * i for i in range(12)] + [3750 - 250 * i for i in range(12)],
                   gs=180, squawk="7700")
        fly(mon, feed, clock, "738005", out, **ident)
        fly(mon, feed, clock, "738005", [dict(lat=self.TLV[0], lon=self.TLV[1], alt_baro="ground", gs=5, track=270,
                                              squawk="7700")] * 3, **ident)
        self.assertIn("RETURNED", kinds(alerts))

    def test_circling_that_ends_on_final_is_not_holding(self):
        """FR6789 (diverting to Venice): "circling for 30 min ... at 275 ft"."""
        mon, feed, clock, alerts = with_routes()
        mon.routes["RYR6789"] = (clock(), "LIPQ-LFOB")
        states = racetrack(8, alt=0, gs=180)
        for i, st in enumerate(states):
            st["alt_baro"] = 9000 - 8000 * i // len(states)
            st["baro_rate"] = -230
        fly(mon, feed, clock, "4d225c", states, flight="RYR6789", r="9H-QDD", t="B738")
        self.assertNotIn("HOLDING", kinds(alerts))

    def test_circling_that_ends_level_on_the_way_down_is_not_holding(self):
        """ETD5SM held over Jerusalem at 9,850 ft, then at its 30-min mark was level at 2,475 ft intercepting the glide
        slope 11 nm from TLV: "circling for 30 min ... at 2475 ft" on Telegram (8 Nov 2026). Level there for long: alerted."""
        got = {}
        for down_at in (152, 100):
            mon, feed, clock, alerts = with_routes()
            mon.routes["ETD5SM"] = (clock(), "OMAA-LLBG")
            states = racetrack(8, start=(31.9, 35.15), alt=9850, gs=200)
            for i, st in enumerate(states):
                st["alt_baro"] = max(2475, 9850 - 275 * max(0, i - down_at))
                st["baro_rate"] = -1650 if down_at <= i < down_at + 27 else 0
            fly(mon, feed, clock, "89669a", states, flight="ETD5SM", r="A6-AEN", t="A21N")
            got[down_at] = "HOLDING" in kinds(alerts)
        self.assertEqual(got, {152: False, 100: True})


class FarEndTests(unittest.TestCase):
    """False alarms at the far end of TLV flights (19 Oct 2026): the board's airport over the route data, an
    arrival's previous flight landing at its origin under the arrival's callsign, turns out of / into it."""
    AIRPORTS = {
        "airports/schema-01/L/LC.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                       "LCLK,Larnaca,LCLK,LCA,Larnaca,CY,34.8751,33.6249,8\n",
        "airports/schema-01/U/UG.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                       "UGTB,Tbilisi,UGTB,TBS,Tbilisi,GE,41.6692,44.9547,1624\n"
                                       "UGSB,Batumi,UGSB,BUS,Batumi,GE,41.6103,41.5997,105\n",
        "airports/schema-01/L/LE.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                       "LEMD,Madrid,LEMD,MAD,Madrid,ES,40.4719,-3.5626,1998\n"
                                       "LEMG,Malaga,LEMG,AGP,Malaga,ES,36.6749,-4.4991,53\n",
        "airports/schema-01/L/LB.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                       "LBSF,Sofia,LBSF,SOF,Sofia,BG,42.6967,23.4114,1742\n",
        "airports/schema-01/L/LK.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                       "LKPR,Prague-Ruzyne,LKPR,PRG,Prague,CZ,50.1008,14.26,1247\n",
    }

    def setup(self, rows):
        mon, feed, clock, alerts = make(["--rate", "600", "--rate-max", "6000"], with_schedule=True)
        feed.files = {**ROUTE_FILES, **self.AIRPORTS, "routes/schema-01/E/ELY-5.csv":
                      "Callsign,Code,Number,AirlineCode,AirportCodes\nELY5417,ELY,5417,ELY,LLBG-LCLK\n"}
        mon.schedule.load(rows, datetime.fromtimestamp(clock(), mon.schedule.tz))
        for icao in ("UGTB", "LEMD", "LBSF", "LKPR"):  # (a local checkout has them all: StandingData.all_fields)
            mon.standing.airport(icao)
            clock.t += 10
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        return mon, feed, clock, alerts

    def test_board_destination_over_the_route_data(self):
        """ELY5417 TLV -> TBS (board), listed LLBG-LCLK: landed at Tbilisi, "bound for LCLK, 671 nm from it"."""
        mon, feed, clock, alerts = self.setup([board_row("LY", "5417", "D", local_time(Clock(), 0), "TBS")])
        ident = dict(flight="ELY5417", r="LY-LOC", t="B738")
        tlv = (32.0114, 34.8867)
        fly(mon, feed, clock, "503cc0", [dict(lat=tlv[0], lon=tlv[1], alt_baro="ground", gs=5, track=270)] * 3,
            **ident)
        fly(mon, feed, clock, "503cc0", path(*tlv, [10] * 6, [1500 + 800 * i for i in range(6)], gs=180), **ident)
        self.assertEqual(mon.other_end(mon.tracks["503cc0"], "DEP")[0], "UGTB")
        clock.t += 3 * 3600
        fly(mon, feed, clock, "503cc0", path(41.75, 44.70, [110] * 6, [3000 - 400 * i for i in range(6)], gs=150),
            local=False, **ident)
        fly(mon, feed, clock, "503cc0", [dict(lat=41.6692, lon=44.9547, alt_baro="ground", gs=12, track=120)] * 4,
            local=False, **ident)
        self.assertNotIn("DIVERSION", kinds(alerts, "503cc0"))

    def test_turn_onto_the_board_destination_without_route_data(self):
        """LY91 TLV -> NRT flew as ELY091 (route data: ELY91) and turned 82 -> 188 deg onto Narita's arrival 58 nm N of
        it at FL155: a COURSE_CHANGE on Telegram (29 Oct 2026). Here the route data's LLBG-LCLK is off the corridor."""
        for final, expect in ((185, False), (300, True)):
            mon, feed, clock, alerts = self.setup([board_row("LY", "5417", "D", local_time(Clock(), 0), "TBS")])
            ident = dict(flight="ELY5417", r="LY-LOC", t="B738")
            tlv = (32.0114, 34.8867)
            fly(mon, feed, clock, "503cc0", [dict(lat=tlv[0], lon=tlv[1], alt_baro="ground", gs=5, track=270)] * 3,
                **ident)
            fly(mon, feed, clock, "503cc0", path(*tlv, [10] * 6, [1500 + 800 * i for i in range(6)], gs=180), **ident)
            clock.t += 3 * 3600
            step = (final - 80) / 12
            tracks = [80] * 6 + [80 + step * i for i in range(1, 13)] + [final] * 36  # (near its destination: TURN_LOOP_S)
            fly(mon, feed, clock, "503cc0", path(42.6, 44.7, tracks, [17000 - 50 * i for i in range(len(tracks))],
                                                 gs=300), local=False, **ident)
            self.assertEqual("COURSE_CHANGE" in kinds(alerts, "503cc0"), expect, final)

    def test_flown_leg_outlasts_silence_on_the_ground(self):
        """KL462 TLV -> OTP landed at Bucharest, unheard there for over 30 min (its track dropped, the flown leg with
        it), then found again flying on to Amsterdam as KL462: "bound for LROP on the ground 966 nm from it" (27 Oct)."""
        mon, feed, clock, alerts = self.setup([board_row("LY", "5417", "D", local_time(Clock(), 0), "TBS")])
        ident = dict(flight="ELY5417", r="LY-LOC", t="B738")
        tlv = (32.0114, 34.8867)
        fly(mon, feed, clock, "503cc0", [dict(lat=tlv[0], lon=tlv[1], alt_baro="ground", gs=5, track=270)] * 3,
            **ident)
        fly(mon, feed, clock, "503cc0", path(*tlv, [10] * 6, [1500 + 800 * i for i in range(6)], gs=180), **ident)
        clock.t += 3 * 3600
        fly(mon, feed, clock, "503cc0", [dict(lat=41.6692, lon=44.9547, alt_baro="ground", gs=12, track=120)] * 4,
            local=False, **ident)
        feed.local.discard("503cc0")
        del feed.aircraft["503cc0"]
        for _ in range(45):
            step(mon, clock, 60)
        fly(mon, feed, clock, "503cc0", path(41.61, 41.68, [270] * 6, [3000 - 400 * i for i in range(6)], gs=150),
            local=False, **ident)
        fly(mon, feed, clock, "503cc0", [dict(lat=41.6103, lon=41.5997, alt_baro="ground", gs=12, track=120)] * 4,
            local=False, **ident)
        self.assertNotIn("DIVERSION", kinds(alerts, "503cc0"))

    def test_no_follow_up_after_a_landing_alert(self):
        """LY353 TLV -> MUC landed at Athens (21 Oct 2026): DIVERSION, then a follow-up 2 min later saying the same."""
        mon, feed, clock, alerts = self.setup([board_row("LY", "5417", "D", local_time(Clock(), 0), "TBS")])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(seg)
        ident = dict(flight="ELY5417", r="4X-EKH", t="B738")
        tlv = (32.0114, 34.8867)
        fly(mon, feed, clock, "73806d", [dict(lat=tlv[0], lon=tlv[1], alt_baro="ground", gs=5, track=270)] * 3, **ident)
        fly(mon, feed, clock, "73806d", path(*tlv, [10] * 6, [1500 + 800 * i for i in range(6)], gs=180), **ident)
        clock.t += 3 * 3600
        fly(mon, feed, clock, "73806d", path(41.63, 41.53, [110] * 6, [3000 - 400 * i for i in range(6)], gs=150),
            local=False, **ident)
        fly(mon, feed, clock, "73806d", [dict(lat=41.6103, lon=41.5997, alt_baro="ground", gs=12, track=120)] * 3,
            local=False, **ident)
        self.assertEqual(kinds(alerts, "73806d"), ["DIVERSION"])
        at = fw.datetime.fromisoformat(alerts[0]["time"].replace("Z", "+00:00")).timestamp()
        mon.notifier.tg_threads["73806d"] = {"id": 165, "t": at, "last": at, "n": 1}
        fly(mon, feed, clock, "73806d", [dict(lat=41.6103, lon=41.5997, alt_baro="ground", gs=3, track=120)] * 30,
            local=False, **ident)
        self.assertEqual(ups, [])
        self.assertTrue(mon.notifier.tg_threads["73806d"]["done"])

    def test_positioning_to_its_origin_under_its_callsign(self):
        """4X-ABT flew TLV -> Madrid (6H183), then Madrid -> Malaga as ISR152 (6H152 AGP -> TLV, on time): OFF_COURSE
        ("TLV arrival heading 210 deg, 119 deg away from TLV") and DIVERSION on the ground at Malaga (20 Oct 2026)."""
        got = {}
        for origin in ("AGP", "SOF"):
            mon, feed, clock, alerts = self.setup([board_row("6H", "152", "A", local_time(Clock(), 6), origin)])
            ident = dict(flight="ISR152", r="4X-ABT", t="A320")
            mad, agp = (40.4719, -3.5626), (36.6749, -4.4991)
            fly(mon, feed, clock, "738288", [dict(lat=mad[0], lon=mad[1], alt_baro="ground", gs=5, track=190)] * 3,
                local=False, **ident)
            brg = fw.bearing(*mad, *agp)
            n = 200  # ~233 nm at 420 kt
            alts = [min(1500 + 500 * i, 30000) for i in range(n)]
            alts = [min(a, 1500 + 500 * (n - 1 - i)) for i, a in enumerate(alts)]
            hop = path(*mad, [brg] * n, alts, gs=420)
            hop = hop[:next((i for i, st in enumerate(hop) if fw.haversine_nm(st["lat"], st["lon"], *agp) < 4), n)]
            fly(mon, feed, clock, "738288", hop, local=False, **ident)
            fly(mon, feed, clock, "738288", [dict(lat=agp[0], lon=agp[1], alt_baro="ground", gs=10, track=190)] * 4,
                local=False, **ident)
            got[origin] = kinds(alerts, "738288")
        self.assertEqual(got["AGP"], [])
        self.assertIn("DIVERSION", got["SOF"])  # (bound from Sofia, on the ground at Malaga)

    def test_positioning_flight_climbing_out_away_from_its_origin(self):
        """9A-BTM, 22 Oct 2026: 6H717 TLV -> BUD, then ISR178 (6H178 TIV -> TLV) out of Budapest heading 290 deg
        before turning for Tivat: OFF_COURSE "1,174 nm out and opening" and a course reversal at 12,150 ft."""
        mon, feed, clock, alerts = self.setup([board_row("6H", "152", "A", local_time(Clock(), 6), "AGP")])
        ident = dict(flight="ISR152", r="4X-ABT", t="A320")
        mad, agp = (40.4719, -3.5626), (36.6749, -4.4991)
        fly(mon, feed, clock, "738288", [dict(lat=mad[0], lon=mad[1], alt_baro="ground", gs=5, track=190)] * 3,
            local=False, **ident)
        out = path(*mad, [300] * 30, [1500 + 500 * i for i in range(30)], gs=300)  # departure routing: away
        fly(mon, feed, clock, "738288", out, local=False, **ident)
        last = mon.tracks["738288"].last
        brg = fw.bearing(last.lat, last.lon, *agp)
        fly(mon, feed, clock, "738288", path(last.lat, last.lon, [300 - 10 * i for i in range(1, 11)] + [brg] * 40,
                                             [16000] * 50, gs=300), local=False, **ident)
        self.assertEqual(kinds(alerts, "738288"), [])

    def arrival_at_madrid(self, leaves):
        """An aircraft flying the 6H182 MAD -> TLV callsign coming down at Madrid; `leaves`: first seen
        departing Madrid, flying out 80 nm and back."""
        mon, feed, clock, alerts = self.setup([board_row("6H", "182", "A", local_time(Clock(), 5), "MAD"),
                                               board_row("6H", "193", "D", local_time(Clock(), -4), "MAD")])
        ident = dict(flight="ISR182", r="9A-BTH", t="A320")
        if leaves:
            fly(mon, feed, clock, "501d0a", [dict(lat=40.4719, lon=-3.5626, alt_baro="ground", gs=5, track=90)] * 3,
                local=False, **ident)
            fly(mon, feed, clock, "501d0a", path(40.4719, -3.5626, [90] * 70, [2000 + 300 * i for i in range(70)],
                                                 gs=250), local=False, **ident)
            start = mon.tracks["501d0a"].last
            clock.t += 600
            lat, lon = start.lat, start.lon
        else:
            lat, lon = 40.45, -1.40  # first heard 100 nm out (60 nm or less: its departure may have gone unseen)
        top, rate = (14000, 200) if leaves else (30000, 220)  # 1,500 ft about 5 nm before Madrid
        approach = [st for st in path(lat, lon, [270] * 250, [max(top - rate * i, 1500) for i in range(250)],
                                      gs=250) if st["lon"] > -3.45]
        if not leaves:  # (its previous flight's callsign in the air, taken up after CALLSIGN_HOLD)
            fly(mon, feed, clock, "501d0a", approach[:20], local=False, **{**ident, "flight": "ISR193"})
            approach = approach[20:]
        fly(mon, feed, clock, "501d0a", approach, local=False, **ident)
        del feed.aircraft["501d0a"]
        for _ in range(60):
            step(mon, clock)
        return kinds(alerts, "501d0a")

    def test_airborne_blip_while_taxiing_at_its_origin_is_no_landing(self):
        """6H762 (OK-TST, PRG -> TLV) found by the board's callsign taxiing at Prague 3.5 h before its board time (too late for `early_stop`): one
        airborne report, then "Landed at Prague; listed for Tel Aviv" on Telegram and its departure turn a course
        reversal (12 Nov 2026). Up at 12,000 ft and back down there (a return, as AS1282's), still a DIVERSION."""
        got = {}
        prg = (50.1008, 14.26)
        for case in ("taxi", "return"):
            mon, feed, clock, alerts = self.setup([board_row("6H", "762", "A", local_time(Clock(), 2), "PRG")])
            ident = dict(flight="ISR762", r="OK-TST", t="B738")
            taxi = [dict(lat=prg[0], lon=prg[1], alt_baro="ground", gs=13, track=214)] * 3
            fly(mon, feed, clock, "49d403", taxi, local=False, **ident)
            if case == "taxi":
                fly(mon, feed, clock, "49d403", [dict(lat=prg[0], lon=prg[1] + 0.002, alt_baro=400, gs=13, track=214)] * 4,
                    local=False, **ident)  # (one follow report)
            else:
                up = path(*prg, [214] * 40, [1000 + 300 * i for i in range(40)], gs=200)
                fly(mon, feed, clock, "49d403", up, local=False, **ident)
                last = mon.tracks["49d403"].last
                brg = fw.bearing(last.lat, last.lon, *prg)
                n = int((fw.haversine_nm(last.lat, last.lon, *prg) - 1) / (200 * 10 / 3600))
                back = path(last.lat, last.lon, [brg] * n, [max(12000 - 300 * i, 1000) for i in range(n)], gs=200)
                fly(mon, feed, clock, "49d403", back, local=False, **ident)
            fly(mon, feed, clock, "49d403", taxi * 4, local=False, **ident)
            got[case] = "DIVERSION" in kinds(alerts, "49d403")
        self.assertEqual(got, {"taxi": False, "return": True})

    def test_return_first_heard_on_its_way_back_is_a_diversion(self):
        """SWA512 (HNL -> SAN, 7700) watched from San Diego: first heard at FL360 362 nm out, flying back to Honolulu.
        Nothing says where it came from: a return, not its previous flight (squawk replay, 21 Oct 2026)."""
        mon, feed, clock, alerts = self.setup([board_row("6H", "182", "A", local_time(Clock(), 5), "MAD")])
        ident = dict(flight="ISR182", r="9A-BTH", t="A320")
        approach = [st for st in path(40.45, -1.40, [270] * 250, [max(30000 - 220 * i, 1500) for i in range(250)],
                                      gs=250) if st["lon"] > -3.45]
        fly(mon, feed, clock, "501d0a", approach, local=False, **ident)
        fly(mon, feed, clock, "501d0a", [dict(lat=40.4719, lon=-3.5626, alt_baro="ground", gs=10, track=270)] * 4,
            local=False, **ident)
        self.assertIn("DIVERSION", kinds(alerts, "501d0a"))

    def test_previous_flight_landing_at_the_arrivals_origin(self):
        """9A-BTH changed ISR193 -> ISR182 in the air and went silent on approach to Madrid: "TLV arrival
        went silent descending through 2000 ft ... probably landing elsewhere" (19 Oct 2026)."""
        self.assertNotIn("DIVERSION", self.arrival_at_madrid(leaves=False))

    def test_return_to_the_arrivals_origin_is_still_a_diversion(self):
        """QS1286 PRG -> TLV (7700) went back to Prague."""
        self.assertIn("DIVERSION", self.arrival_at_madrid(leaves=True))

    def test_listed_stop_on_the_way_is_not_a_diversion(self):
        """KLM461 AMS -> TLV is EHAM-LCLK-LLBG: it lands at Larnaca on the way and was a DIVERSION "probably
        landing at LCA" (20 Oct 2026). The same descent with no stop listed still is one."""
        got = {}
        for route in ("EHAM-LCLK-LLBG", "EHAM-LLBG"):
            mon, feed, clock, alerts = self.setup([board_row("KL", "461", "A", local_time(Clock(), 1), "AMS")])
            feed.files.update({"routes/schema-01/K/KLM-all.csv": "Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                                  f"KLM461,KLM,461,KLM,{route}\n",
                               "airports/schema-01/E/EH.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,"
                                                              "Longitude,AltitudeFeet\nEHAM,Schiphol,EHAM,AMS,"
                                                              "Amsterdam,NL,52.3086,4.7639,-11\n"})
            ident = dict(flight="KLM461", r="PH-BXR", t="B739")
            start = (35.55, 33.15)
            brg = fw.bearing(*start, 34.8751, 33.6249)
            approach = [st for st in path(*start, [brg] * 120, [max(14000 - 150 * i, 1400) for i in range(120)],
                                          gs=220)]
            approach = approach[:next(i for i, st in enumerate(approach)
                                      if fw.haversine_nm(st["lat"], st["lon"], 34.8751, 33.6249) < 5)]
            fly(mon, feed, clock, "48418c", approach, local=False, **ident)
            del feed.aircraft["48418c"]
            for _ in range(60):
                step(mon, clock)
            got[route] = "DIVERSION" in kinds(alerts, "48418c")
        self.assertEqual(got, {"EHAM-LCLK-LLBG": False, "EHAM-LLBG": True})

    def test_departure_coming_down_far_from_its_destination_is_a_diversion(self):
        """LY221 TLV -> CDG turned back near Turin and was last heard at 1,325 ft 300 nm short of Paris, an emergency
        landing in Italy; heard again 100 min later 3 nm on. Telegram had its turns and "last heard at 1,325 ft" only
        (18 Nov 2026). Here TLV -> TBS coming down to Batumi: silent low, a DIVERSION (once, also when heard again);
        silent higher, a DIVERSION when heard again on the ground there; the same at Tbilisi, its destination: none."""
        batumi, tbilisi = (41.6103, 41.5997), (41.6692, 44.9547)
        got = {}
        for case in ("low", "higher", "destination"):
            mon, feed, clock, alerts = self.setup([board_row("LY", "5419", "D", local_time(Clock(), -1), "TBS")])
            mon.standing.fields = [(*batumi, "UGSB"), (*tbilisi, "UGTB")]  # (a local checkout's list)
            mon.standing.all_fields = lambda: mon.standing.fields
            ident = dict(flight="ELY5419", r="4X-EKP", t="B738")
            field = tbilisi if case == "destination" else batumi
            start = fw.destination(*field, 270, 30)
            floor = 6000 if case == "higher" else 1300
            approach = path(*start, [90] * 120, [max(8000 - 150 * i, floor) for i in range(120)], gs=220)
            approach = approach[:next(i for i, st in enumerate(approach)
                                      if fw.haversine_nm(st["lat"], st["lon"], *field) < 5)]
            fly(mon, feed, clock, "73806a", approach, local=False, **ident)
            del feed.aircraft["73806a"]
            for _ in range(90):
                step(mon, clock)
            before = kinds(alerts, "73806a").count("DIVERSION")
            clock.t += 100 * 60
            fly(mon, feed, clock, "73806a", [dict(lat=field[0], lon=field[1] + 0.05, alt_baro="ground", gs=10,
                                                  track=90)] * 3, local=False, **ident)
            got[case] = (before, kinds(alerts, "73806a").count("DIVERSION"))
        self.assertEqual(got, {"low": (1, 1), "higher": (0, 1), "destination": (0, 0)})

    def test_turnaround_unheard_at_its_destination_is_not_a_diversion(self):
        """6H55 / ISR055 and IZ807 TLV -> Ramon went silent coming down 40-44 nm from Ramon and were heard again 60-80 min
        later on their way back: "Probably landing at VDA" (22, 24 Nov 2026). Here TLV -> TBS silent at 9,000 ft 40 nm
        short of Tbilisi, an airfield 8 nm from there; 90 nm short it is still a DIVERSION."""
        tbilisi = (41.6692, 44.9547)
        got = {}
        for short in (40, 90):
            mon, feed, clock, alerts = self.setup([board_row("LY", "5419", "D", local_time(Clock(), -1), "TBS")])
            silent_at = fw.destination(*tbilisi, 270, short)
            mon.standing.fields = [(*fw.destination(*silent_at, 0, 8), "UGXX"), (*tbilisi, "UGTB")]
            mon.standing.all_fields = lambda: mon.standing.fields
            ident = dict(flight="ELY5419", r="4X-EKP", t="B738")
            start = fw.destination(*silent_at, 270, 30)
            approach = path(*start, [90] * 120, [max(11000 - 100 * i, 9000) for i in range(120)], gs=300)
            approach = approach[:next(i for i, st in enumerate(approach)
                                      if fw.haversine_nm(st["lat"], st["lon"], *silent_at) < 2)]
            fly(mon, feed, clock, "73806a", approach, local=False, **ident)
            del feed.aircraft["73806a"]
            for _ in range(90):
                step(mon, clock)
            clock.t += 70 * 60
            back = path(*fw.destination(*silent_at, 0, 5), [270] * 3, [12000, 12500, 13000], gs=300)
            fly(mon, feed, clock, "73806a", back, local=False, **ident)
            got[short] = "DIVERSION" in kinds(alerts, "73806a")
        self.assertEqual(got, {40: False, 90: True})

    def test_silent_low_at_an_impossible_speed_is_not_a_diversion(self):
        """OS83 VIE -> TLV "went silent descending through -50 ft" at 975 kt in Jordan, spoofed after an episode at
        Amman had ended; it landed at TLV (16 Nov 2026). The same descent at its own speed is still a DIVERSION."""
        got = {}
        for gs in (220, 975):
            mon, feed, clock, alerts = self.setup([board_row("KL", "461", "A", local_time(Clock(), 1), "AMS")])
            feed.files.update({"routes/schema-01/K/KLM-all.csv": "Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                                  "KLM461,KLM,461,KLM,EHAM-LLBG\n"})
            ident = dict(flight="KLM461", r="PH-BXR", t="B739")
            start = (35.55, 33.15)
            brg = fw.bearing(*start, 34.8751, 33.6249)
            approach = path(*start, [brg] * 120, [max(14000 - 150 * i, 1400) for i in range(120)], gs=220)
            approach = approach[:next(i for i, st in enumerate(approach)
                                      if fw.haversine_nm(st["lat"], st["lon"], 34.8751, 33.6249) < 5)]
            approach[-4:] = [dict(st, gs=gs) for st in approach[-4:]]  # (followed: one report each 30 s)
            fly(mon, feed, clock, "48418c", approach, local=False, **ident)
            del feed.aircraft["48418c"]
            for _ in range(60):
                step(mon, clock)
            got[gs] = "DIVERSION" in kinds(alerts, "48418c")
        self.assertEqual(got, {220: True, 975: False})

    def test_silent_low_at_rollout_speed_away_from_an_airfield_is_not_a_diversion(self):
        """ETD75C (B789, TLV -> AUH) "went silent descending through 100 ft, 67 nm from OMAA" at 48 kt over the sea, its GPS
        spoofed: its rollout at Abu Dhabi (20 Nov 2026). An airliner that slow is on the ground, and away from any airfield
        that place is fake. At its own speed, or that slow at an airfield, it is still a DIVERSION."""
        batumi = (41.6103, 41.5997)
        got = {}
        for case in ("220 kt", "48 kt at sea", "48 kt at the airfield"):
            mon, feed, clock, alerts = self.setup([board_row("LY", "5419", "D", local_time(Clock(), -1), "TBS")])
            mon.standing.fields = [(*batumi, "UGSB"), (41.6692, 44.9547, "UGTB")]
            mon.standing.all_fields = lambda: mon.standing.fields
            ident = dict(flight="ELY5419", r="4X-EKP", t="B738")
            start = fw.destination(*batumi, 270, 30)
            approach = path(*start, [90] * 120, [max(4000 - 150 * i, 1300) for i in range(120)], gs=220)
            stop = 1 if case.endswith("airfield") else 8
            approach = approach[:next(i for i, st in enumerate(approach)
                                      if fw.haversine_nm(st["lat"], st["lon"], *batumi) < stop)]
            if case != "220 kt":
                approach[-4:] = [dict(st, gs=48) for st in approach[-4:]]  # (followed: one report each 30 s)
            fly(mon, feed, clock, "73806a", approach, local=False, **ident)
            del feed.aircraft["73806a"]
            for _ in range(90):
                step(mon, clock)
            got[case] = "DIVERSION" in kinds(alerts, "73806a")
        self.assertEqual(got, {"220 kt": True, "48 kt at sea": False, "48 kt at the airfield": True})

    def test_board_tag_stop_is_not_a_diversion(self):
        """KL463 AMS -> TLV landed at Bucharest (DIVERSION, 24 Oct 2026): its route data is EHAM-LCLK-LLBG, but the
        board's KL464 leaves TLV for OTP an hour after it is due. Not when KLM flew in from Bucharest too (an ordinary
        rotation, as LY318 from LHR and LY319 to CDG), nor when the board's next number goes off the way. (The route
        here lists no stop and the flight is due too soon to stop on its way: those are stops too, StopOnTheWayTests.)"""
        got = {}
        for case in ("tag", "inbound", "off the way"):
            stop = "LIS" if case == "off the way" else "OTP"
            rows = [board_row("KL", "463", "A", local_time(Clock(), 1), "AMS"),
                    board_row("KL", "464", "D", local_time(Clock(), 4), stop)]
            if case == "inbound":
                rows.append(board_row("KL", "1234", "A", local_time(Clock(), 8), "OTP"))
            mon, feed, clock, alerts = self.setup(rows)
            feed.files.update({"routes/schema-01/K/KLM-all.csv": "Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                                  "KLM463,KLM,463,KLM,EHAM-LLBG\n",
                               "airports/schema-01/E/EH.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,"
                                                              "Longitude,AltitudeFeet\nEHAM,Schiphol,EHAM,AMS,"
                                                              "Amsterdam,NL,52.3086,4.7639,-11\n",
                               "airports/schema-01/L/LR.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,"
                                                              "Longitude,AltitudeFeet\nLROP,Henri Coanda,LROP,OTP,"
                                                              "Bucharest,RO,44.5711,26.0850,314\n",
                               "airports/schema-01/L/LP.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,"
                                                              "Longitude,AltitudeFeet\nLPPT,Humberto Delgado,LPPT,LIS,"
                                                              "Lisbon,PT,38.7742,-9.1342,374\n"})
            for icao in ("EHAM", "LROP", "LPPT"):
                mon.standing.airport(icao)
            ident = dict(flight="KLM463", r="PH-BXR", t="B739")
            start = (44.95, 25.55)  # ~30 nm NW of Bucharest
            brg = fw.bearing(*start, 44.5711, 26.0850)
            approach = path(*start, [brg] * 120, [max(14000 - 150 * i, 1400) for i in range(120)], gs=220)
            approach = approach[:next(i for i, st in enumerate(approach)
                                      if fw.haversine_nm(st["lat"], st["lon"], 44.5711, 26.0850) < 5)]
            fly(mon, feed, clock, "48418c", approach, local=False, **ident)
            fly(mon, feed, clock, "48418c", [dict(lat=44.5711, lon=26.0850, alt_baro="ground", gs=10, track=90)] * 4,
                local=False, **ident)
            clock.t += 2.5 * 3600  # (a landing on its way before its board time waits for it: IB1873, 19 Nov 2026)
            fly(mon, feed, clock, "48418c", [dict(lat=44.5711, lon=26.0850, alt_baro="ground", gs=0, track=90)] * 2,
                local=False, **ident)
            got[case] = (mon.schedule.by_callsign["KLM463"].stop, "DIVERSION" in kinds(alerts, "48418c"))
        self.assertEqual(got, {"tag": ("OTP", False), "inbound": ("", True), "off the way": ("LIS", True)})

    KLM_FILES = {"airports/schema-01/E/EH.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                                "EHAM,Schiphol,EHAM,AMS,Amsterdam,NL,52.3086,4.7639,-11\n",
                 "airports/schema-01/L/LR.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                                "LROP,Henri Coanda,LROP,OTP,Bucharest,RO,44.5711,26.0850,314\n",
                 "airports/schema-01/L/LC.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                                                "LCLK,Larnaca,LCLK,LCA,Larnaca,CY,34.8751,33.6249,8\n"}

    def land_at_otp(self, mon, feed, clock, hx, ident):
        start = (44.95, 25.55)  # ~30 nm NW of Bucharest
        approach = path(*start, [fw.bearing(*start, 44.5711, 26.0850)] * 120,
                        [max(14000 - 150 * i, 1400) for i in range(120)], gs=220)
        approach = approach[:next(i for i, st in enumerate(approach)
                                  if fw.haversine_nm(st["lat"], st["lon"], 44.5711, 26.0850) < 5)]
        fly(mon, feed, clock, hx, approach, local=False, **ident)
        fly(mon, feed, clock, hx, [dict(lat=44.5711, lon=26.0850, alt_baro="ground", gs=10, track=90)] * 4,
            local=False, **ident)

    def test_a_route_with_stops_stops_anywhere_on_the_way(self):
        """KLM462 TLV -> AMS, listed LLBG-LCLK-EHAM, landed at Bucharest: KLM's stop moved there (KL463, 24 Oct), the
        route data keeps Larnaca; a DIVERSION on 26 Oct 2026. A route with no stop listed still alerts."""
        got = {}
        for route in ("LLBG-LCLK-EHAM", "LLBG-EHAM"):
            mon, feed, clock, alerts = self.setup([])
            feed.files.update(self.KLM_FILES)
            feed.files["routes/schema-01/K/KLM-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                           f"KLM462,KLM,462,KLM,{route}\n")
            for icao in ("EHAM", "LROP", "LCLK"):
                mon.standing.airport(icao)
            ident = dict(flight="KLM462", r="PH-BXT", t="B739")
            tlv = (32.0114, 34.8867)
            fly(mon, feed, clock, "4841a6", [dict(lat=tlv[0], lon=tlv[1], alt_baro="ground", gs=5, track=320)] * 3,
                **ident)
            fly(mon, feed, clock, "4841a6", path(*tlv, [320] * 6, [1500 + 800 * i for i in range(6)], gs=200), **ident)
            clock.t += 2 * 3600
            self.land_at_otp(mon, feed, clock, "4841a6", ident)
            got[route] = "DIVERSION" in kinds(alerts, "4841a6")
        self.assertEqual(got, {"LLBG-LCLK-EHAM": False, "LLBG-EHAM": True})

    def test_an_early_arrival_on_its_way_waits_for_its_board_time(self):
        """IB1873 MAD -> TLV on the ground at Athens 01:41, landed at TLV 04:16, due 04:30 (26 Oct 2026): a stop
        neither the board nor the route data names. A DIVERSION only if heard still there at its board time."""
        got = {}
        for case in ("flies on", "stays", "due soon"):
            due = 1 if case == "due soon" else 4  # Bucharest - TLV ~870 nm: ~2.4 h with the turn-round
            mon, feed, clock, alerts = self.setup([board_row("KL", "463", "A", local_time(Clock(), due), "AMS")])
            feed.files.update(self.KLM_FILES)
            feed.files["routes/schema-01/K/KLM-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                           "KLM463,KLM,463,KLM,EHAM-LLBG\n")
            for icao in ("EHAM", "LROP"):
                mon.standing.airport(icao)
            ident = dict(flight="KLM463", r="PH-BXR", t="B739")
            self.land_at_otp(mon, feed, clock, "48418c", ident)
            first = "DIVERSION" in kinds(alerts, "48418c")
            if case == "flies on":
                fly(mon, feed, clock, "48418c", path(44.5711, 26.0850, [150] * 6, [1500 + 800 * i for i in range(6)],
                                                     gs=200), local=False, **ident)
            for hours in (2, 2.5):  # (past the old deadline, board time less the flight on; then past the board time)
                clock.t += hours * 3600
                fly(mon, feed, clock, "48418c", [dict(lat=44.5711, lon=26.0850, alt_baro="ground", gs=0, track=90)] * 2
                    if case != "flies on" else path(40.0, 30.0, [150] * 3, [30000] * 3, gs=450), local=False, **ident)
                if hours == 2 and case == "stays":
                    self.assertNotIn("DIVERSION", kinds(alerts, "48418c"))
            got[case] = (first, "DIVERSION" in kinds(alerts, "48418c"))
        # due soon: too late to fly on by its board time, it waits all the same (IB1873 at Athens, 19 Nov 2026)
        self.assertEqual(got, {"flies on": (False, False), "stays": (False, True), "due soon": (False, True)})

    def test_approach_to_a_stop_on_its_way_is_not_off_course(self):
        """IB1873 MAD -> TLV, 15 nm from Athens at 5,275 ft heading 337 deg: OFF_COURSE "637 nm out and opening", 7 min
        before its nightly stop (3 Nov 2026). Past its time for a stop, higher, or with no airfield near: alerted."""
        got = {}
        for case, due, alt, field in (("stop", 5, 5300, ("LROP", 15.0)), ("too late", 1, 5300, ("LROP", 15.0)),
                                      ("high", 5, 12000, ("LROP", 15.0)), ("no field", 5, 5300, ("LROP", 80.0))):
            mon, feed, clock, alerts = self.setup([board_row("KL", "463", "A", local_time(Clock(), due), "AMS")])
            feed.files.update(self.KLM_FILES)
            feed.files["routes/schema-01/K/KLM-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                           "KLM463,KLM,463,KLM,EHAM-LLBG\n")
            for icao in ("EHAM", "LROP"):
                mon.standing.airport(icao)
            mon.standing.airfield_near = lambda lat, lon, f=field: f
            fly(mon, feed, clock, "48418c", path(44.0, 27.0, [330] * 30, [alt] * 30, gs=230), local=False,
                flight="KLM463", r="PH-BXR", t="B739")
            got[case] = "OFF_COURSE" in kinds(alerts, "48418c")
        self.assertEqual(got, {"stop": False, "too late": True, "high": True, "no field": True})

    def test_descent_onto_a_stop_on_its_way_is_not_a_reversal(self):
        """IB1873 MAD -> TLV turned 114 -> 31 -> 243 deg onto Athens's arrival at 16,025 ft ~50 nm out, coming down for its
        nightly stop: COURSE_CHANGE and OFF_COURSE on Telegram (14 Nov 2026). Level at that height, or past its time for a
        stop: still alerted."""
        got = {}
        for case, due, rate in (("descending", 5, -100), ("level", 5, 0), ("too late", 1, -100)):
            mon, feed, clock, alerts = self.setup([board_row("KL", "463", "A", local_time(Clock(), due), "AMS")])
            feed.files.update(self.KLM_FILES)
            feed.files["routes/schema-01/K/KLM-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                           "KLM463,KLM,463,KLM,EHAM-LLBG\n")
            for icao in ("EHAM", "LROP"):
                mon.standing.airport(icao)
            mon.standing.airfield_near = lambda lat, lon: ("LROP", 15.0)
            tracks = [114] * 20 + [114 - 83 * i / 8 for i in range(1, 9)] + [31 - 91 * i / 10 for i in range(1, 11)] + [300] * 30
            alts = [17000 + rate * i for i in range(len(tracks))]
            fly(mon, feed, clock, "48418c", path(44.0, 27.0, tracks, alts, gs=260), local=False,
                flight="KLM463", r="PH-BXR", t="B739")
            got[case] = sorted({k for k in kinds(alerts, "48418c") if k in ("COURSE_CHANGE", "OFF_COURSE")})
        self.assertEqual(got, {"descending": [], "level": ["COURSE_CHANGE", "OFF_COURSE"],
                               "too late": ["COURSE_CHANGE", "OFF_COURSE"]})

    def test_departure_turned_nearer_its_destination_is_not_a_reversal(self):
        """EY608 TLV -> AUH at FL277 over Jordan, 180 -> 78 deg with Abu Dhabi at 109, on Telegram (3 Nov 2026).
        The same turn the other way, away from its destination, still alerts."""
        got = {}
        for case, new in (("nearer", 78), ("away", 282)):
            mon, feed, clock, alerts = self.setup([board_row("EY", "608", "D", local_time(Clock(), 0), "AUH")])
            feed.files["airports/schema-01/O/OM.csv"] = (
                "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n"
                "OMAA,Abu Dhabi,OMAA,AUH,Abu Dhabi,AE,24.4330,54.6511,88\n")
            mon.standing.airport("OMAA")
            start = (32.3, 36.47)
            tracks = [180] * 20 + [180 + (new - 180) * i / 9 for i in range(1, 10)] + [new] * 20
            fly(mon, feed, clock, "896678", path(*start, tracks, [27700] * len(tracks), gs=480), local=False,
                flight="ETD608", r="A6-AES", t="A21N")
            got[case] = "COURSE_CHANGE" in kinds(alerts, "896678")
        self.assertEqual(got, {"nearer": False, "away": True})

    def test_digest_does_not_count_a_closed_thread_as_a_message(self):
        """A THREAD_END record read as "1 refused" and an empty message in the digest of 3 Nov 2026."""
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
        import daily_digest
        posts = [dict(kind="DIVERSION", sent=True), dict(kind="THREAD_END", sent=False), dict(kind="OFF_COURSE", sent=False)]
        self.assertEqual([p["kind"] for p in daily_digest.telegram_posts(posts)], ["DIVERSION", "OFF_COURSE"])

    def test_a_stop_is_not_called_a_diversion_on_an_old_report(self):
        """IB1873 as IBS18AB: DIVERSION on a report 22 min old, while it had left unheard (3 Nov 2026)."""
        mon, feed, clock, alerts = self.setup([board_row("KL", "463", "A", local_time(Clock(), 4), "AMS")])
        feed.files.update(self.KLM_FILES)
        feed.files["routes/schema-01/K/KLM-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                       "KLM463,KLM,463,KLM,EHAM-LLBG\n")
        for icao in ("EHAM", "LROP"):
            mon.standing.airport(icao)
        self.land_at_otp(mon, feed, clock, "48418c", dict(flight="KLM463", r="PH-BXR", t="B739"))
        t = mon.tracks["48418c"]
        self.assertTrue(t.stop_wait)
        mon.check_stops(t.stop_wait[0] + 1)  # (its board time, 4 h after its last report)
        self.assertIsNone(t.stop_wait)
        self.assertNotIn("DIVERSION", kinds(alerts, "48418c"))

    def test_a_new_callsign_at_the_stop_ends_its_deadline(self):
        """IB1873 MAD -> TLV on the ground at Athens became IBS18AB there and left: DIVERSION "too late to land by its
        scheduled ?" at the old row's deadline, then its departure turn as a COURSE_CHANGE (2 Nov 2026)."""
        mon, feed, clock, alerts = self.setup([board_row("KL", "463", "A", local_time(Clock(), 4), "AMS")])
        feed.files.update(self.KLM_FILES)
        feed.files["routes/schema-01/K/KLM-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                       "KLM463,KLM,463,KLM,EHAM-LLBG\n")
        for icao in ("EHAM", "LROP"):
            mon.standing.airport(icao)
        self.land_at_otp(mon, feed, clock, "48418c", dict(flight="KLM463", r="PH-BXR", t="B739"))
        t = mon.tracks["48418c"]
        self.assertTrue(t.stop_wait)
        ground = dict(lat=44.5711, lon=26.0850, alt_baro="ground", gs=5, track=90)
        fly(mon, feed, clock, "48418c", [ground] * 20, local=False, flight="KLM18AB", r="PH-BXR", t="B739")
        self.assertEqual(t.callsign, "KLM18AB")
        self.assertIsNone(t.stop_wait)
        clock.t += 3 * 3600
        fly(mon, feed, clock, "48418c", [ground] * 2, local=False, flight="KLM18AB", r="PH-BXR", t="B739")
        self.assertNotIn("DIVERSION", kinds(alerts, "48418c"))

    def test_turn_onto_our_airport_by_a_board_arrival_without_route_data(self):
        """IZ690 HAN -> TLV (board; no route data) climbing out of Hanoi turned 30 -> 316 deg at FL180, 60 nm out, with
        TLV at 296: a COURSE_CHANGE on Telegram (1 Nov 2026). A turn that does not point at TLV still alerts."""
        for start, final, expect in ((350, 265, False), (175, 90, True)):
            mon, feed, clock, alerts = self.setup([board_row("LY", "5417", "A", local_time(Clock(), 6), "TBS")])
            step = (final - start) / 12
            tracks = [start] * 6 + [start + step * i for i in range(1, 13)] + [final] * 16
            fly(mon, feed, clock, "503cc0", path(38.0, 60.0, tracks, [18000] * len(tracks), gs=400), local=False,
                flight="ELY5417", r="LY-LOC", t="B738")
            self.assertEqual("COURSE_CHANGE" in kinds(alerts, "503cc0"), expect, final)

    def test_board_origin_before_the_routes_leg_is_a_stop(self):
        """BZ131 BGY -> TLV (board), BBG131 LIRF-LLBG: a tag flight via Rome, two DIVERSIONs on landing there."""
        got = {}
        for origin in ("LIRF", "LIME"):
            mon, feed, clock, alerts = self.setup([board_row("BZ", "131", "A", local_time(Clock(), 2), "BGY")])
            feed.files.update({"routes/schema-01/B/BBG-all.csv": "Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                                  f"BBG131,BBG,131,BBG,{origin}-LLBG\n",
                               "airports/schema-01/L/LI.csv": "Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,"
                                                              "Longitude,AltitudeFeet\nLIRF,Fiumicino,LIRF,FCO,Rome,IT,"
                                                              "41.8003,12.2389,13\nLIME,Orio al Serio,LIME,BGY,"
                                                              "Bergamo,IT,45.6739,9.7042,782\n"})
            mon.standing.airport("LIME")
            ident = dict(flight="BBG131", r="9H-SHO", t="B738")
            start = (42.6, 11.0)
            brg = fw.bearing(*start, 41.8003, 12.2389)
            approach = path(*start, [brg] * 120, [max(14000 - 150 * i, 1400) for i in range(120)], gs=220)
            approach = approach[:next(i for i, st in enumerate(approach)
                                      if fw.haversine_nm(st["lat"], st["lon"], 41.8003, 12.2389) < 5)]
            fly(mon, feed, clock, "4d21e6", approach, local=False, **ident)
            fly(mon, feed, clock, "4d21e6", [dict(lat=41.8003, lon=12.2389, alt_baro="ground", gs=10, track=90)] * 4,
                local=False, **ident)
            clock.t += 2.5 * 3600  # (a landing on its way before its board time waits for it: IB1873, 19 Nov 2026)
            fly(mon, feed, clock, "4d21e6", [dict(lat=41.8003, lon=12.2389, alt_baro="ground", gs=0, track=90)] * 2,
                local=False, **ident)
            got[origin] = "DIVERSION" in kinds(alerts, "4d21e6")
        self.assertEqual(got, {"LIRF": False, "LIME": True})

    def test_arrival_flying_to_the_routes_tag_stop_is_not_off_course(self):
        """IZ902 VAR -> TLV (board), AIZ902 LBSF-LLBG: left Varna westbound for Sofia, OFF_COURSE "121 deg away from TLV,
        781 nm out" on Telegram (6 Nov 2026). With a route that agrees with the board, the same flight still alerts."""
        varna = (43.2321, 27.8251)
        got = {}
        for origin in ("LBSF", "LBWN"):
            mon, feed, clock, alerts = self.setup([board_row("IZ", "902", "A", local_time(Clock(), 4), "VAR")])
            feed.files["airports/schema-01/L/LB.csv"] += f"LBWN,Varna,LBWN,VAR,Varna,BG,{varna[0]},{varna[1]},230\n"
            feed.files["routes/schema-01/A/AIZ-all.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                           f"AIZ902,AIZ,902,AIZ,{origin}-LLBG\n")
            mon.standing.files.pop("airports/schema-01/L/LB.csv", None)  # (read by setup without Varna)
            mon.standing.airport("LBWN")
            ident = dict(flight="AIZ902", r="LZ-EAO", t="A320")
            fly(mon, feed, clock, "4521ba", [dict(lat=varna[0], lon=varna[1], alt_baro="ground", gs=5, track=270)] * 3,
                local=False, **ident)
            fly(mon, feed, clock, "4521ba", path(*varna, [266] * 90, [min(1500 + 600 * i, 28000) for i in range(90)],
                                                 gs=430), local=False, **ident)
            self.assertEqual(mon.other_end(mon.tracks["4521ba"], "ARR")[0], "LBWN")
            got[origin] = "OFF_COURSE" in kinds(alerts, "4521ba")
        self.assertEqual(got, {"LBSF": False, "LBWN": True})

    def ramon(self):
        mon, feed, clock, alerts = self.setup([board_row("IZ", "807", "D", local_time(Clock(), 0.5), "ETM")])
        feed.files.update({"routes/schema-01/A/AIZ-all.csv": "Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                              "AIZ802,AIZ,802,AIZ,LLER-LLBG\nAIZ807,AIZ,807,AIZ,LLBG-LLER\n",
                           "airports/schema-01/L/LL.csv": ROUTE_FILES["airports/schema-01/L/LL.csv"]
                           + "LLER,Ramon,LLER,ETM,Eilat,IL,29.7236,35.0114,288\n"})
        return mon, feed, clock, alerts

    def test_arrival_callsign_taking_off_from_tlv_is_a_departure(self):
        """4X-AGY landed at TLV as AIZ804, became AIZ802 (LLER-LLBG) on the ground and flew to Ramon with it over
        the Dead Sea: "TLV arrival heading 185 deg, 151 deg away from TLV" (20 Oct 2026)."""
        got = {}
        for seen_leaving in (True, False):
            mon, feed, clock, alerts = self.ramon()
            ident = dict(flight="AIZ802", r="4X-AGY", t="A320")
            tlv = (32.0114, 34.8867)
            if seen_leaving:
                fly(mon, feed, clock, "738447", [dict(lat=tlv[0], lon=tlv[1], alt_baro="ground", gs=5, track=140)] * 3,
                    **ident)
            climb = path(*tlv, [140] * 40 + [180] * 80, [min(1500 + 400 * i, 17000) for i in range(120)], gs=300)
            fly(mon, feed, clock, "738447", climb if seen_leaving else climb[30:], **ident)
            got[seen_leaving] = (mon.classify(mon.tracks["738447"])[0], "OFF_COURSE" in kinds(alerts, "738447"))
        # first heard far out, nothing says where it came from: an arrival flying away (FarEndTests.positioning)
        self.assertEqual(got, {True: ("DEP?", False), False: ("ARR", True)})

    def test_departure_silent_descending_into_its_destination(self):
        """IZ807 TLV -> Ramon went silent at 12,900 ft 37 nm out (coverage near Eilat): LOST_CONTACT."""
        mon, feed, clock, alerts = self.ramon()
        ident = dict(flight="AIZ807", r="4X-AGY", t="A320")
        for i in range(6):  # (one of two aircraft going silent would look like a feed glitch)
            feed.local.add(f"99999{i}")
            feed.aircraft[f"99999{i}"] = airborne(32.5 + 0.1 * i, 34.5, 10000, flight=f"LOC{i}")
        fly(mon, feed, clock, "738447", path(30.95, 35.10, [185] * 40, [20000 - 180 * i for i in range(40)],
                                             gs=300), **ident)
        feed.local.discard("738447")
        del feed.aircraft["738447"]
        for _ in range(30):
            step(mon, clock)
        self.assertNotIn("LOST_CONTACT", kinds(alerts, "738447"))

    def test_turn_climbing_out_of_its_origin_beyond_50_nm(self):
        """UA167 (EWR -> TLV, B789) turned 176 -> 93 deg from 23,000 ft, reported at FL255 ~55 nm SE of Newark, onto its
        way over the Atlantic (17 Nov 2026): beyond OWN_TURN_NM, above FL250 when reported. Here out of Sofia south-west,
        turning north-west 52 nm out. First heard in the air (its take-off unseen), the same turn still alerts."""
        sofia = (42.6967, 23.4114)
        got = {}
        for case in ("take-off seen", "first heard high"):
            mon, feed, clock, alerts = self.setup([board_row("LY", "552", "A", local_time(Clock(), 3), "SOF")])
            ident = dict(flight="ELY552", r="4X-EHI", t="B739")
            if case == "take-off seen":
                fly(mon, feed, clock, "738057", [dict(lat=sofia[0], lon=sofia[1], alt_baro="ground", gs=10,
                                                      track=230)] * 3, local=False, **ident)
                start, alt0, n = sofia, 500, 78
            else:
                start, alt0, n = fw.destination(*sofia, 230, 20), 12000, 48
            tracks = [230] * n + [230 + 10 * i for i in range(1, 9)] + [310] * 16
            alts = [min(alt0 + 290 * i, 30000) for i in range(len(tracks))]
            fly(mon, feed, clock, "738057", path(*start, tracks, alts, gs=240), local=False, **ident)
            got[case] = "COURSE_CHANGE" in kinds(alerts, "738057")
        self.assertEqual(got, {"take-off seen": False, "first heard high": True})

    def test_turn_climbing_out_of_its_origin_far_away(self):
        """ELY552 SOF -> TLV, 19 Oct 2026: "track 359 -> 126 deg" at 17,825 ft, 10 nm from Sofia. Here it ends on 90 deg:
        126 points at TLV, not alerted from anywhere since 2 Nov 2026 (turned_to_destination), and the place is tested."""
        tracks = [0] * 6 + [7.5 * i for i in range(1, 13)] + [90] * 16
        alts = [12000 + 150 * i for i in range(len(tracks))]
        got = {}
        for other in ("SOF", "VIE"):
            mon, feed, clock, alerts = self.setup([board_row("LY", "552", "A", local_time(Clock(), 3), other)])
            fly(mon, feed, clock, "738057", path(42.45, 23.65, tracks, alts), local=False, flight="ELY552",
                r="4X-EHI", t="B739")
            got[other] = "COURSE_CHANGE" in kinds(alerts)
        self.assertEqual(got, {"SOF": False, "VIE": True})


def aero_post(clock, text, n=1, minutes_ago=3):
    created = datetime.fromtimestamp(clock() - 60 * minutes_ago, timezone.utc)
    return {"post": {"uri": f"at://did:plc:x/app.bsky.feed.post/3sq{n}", "author": {"handle": "spotterintel.bsky.social"},
                     "record": {"text": text, "createdAt": created.strftime("%Y-%m-%dT%H:%M:%S.000Z")}}}


OS82 = ("Emergency reported for Austrian flight.\nAustrian Airlines OS82 | A320\nTel-aviv (TLV) \u2192 Vienna (VIE)\n\n"
        "Squawked 7700. Monitoring.")


class LegEndAndLightAircraftTests(unittest.TestCase):
    def test_a_departure_landed_away_is_no_longer_followed(self):
        """A6-AEO flew EY596 TLV -> AUH, then ETD238 to Bangalore still followed: its approach turn there was a
        "course reversal 2,594 nm E of TLV" (22 Oct 2026)."""
        mon, feed, clock, alerts = with_board([board_row("LY", "541", "D", local_time(mon_clock(), 0), "ATH")])
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        ident = dict(flight="ELY541", r="4X-EKA", t="B738")
        start = fw.destination(37.936, 23.944, 120, 12)  # 12 nm out on final into Athens
        fly(mon, feed, clock, "738003", path(*start, [300] * 18, [4000 - 200 * i for i in range(18)], gs=180),
            local=False, **ident)
        self.assertTrue(mon.tracks["738003"].followed)
        fly(mon, feed, clock, "738003", [dict(lat=37.936, lon=23.944, alt_baro="ground", gs=10, track=0)] * 3,
            local=False, **ident)
        self.assertFalse(mon.tracks["738003"].followed)
        n = len(feed.calls)
        for _ in range(12):
            step(mon, clock)
        self.assertFalse([q for m, q in feed.calls[n:] if "/hex/" in q and "738003" in q])
        self.assertEqual(alerts, [])

    def test_light_jet_is_only_logged_but_an_emergency(self):
        """BDK12 (survey lines west of Israel, 21-22 Oct 2026): 18 Telegram messages in 3 h; its callsign looks like an
        airline's and its wake category is A3. Since 31 Oct 2026 (the owner) a light / private aircraft is only logged,
        but for an emergency squawk and a fast fall."""
        mon, feed, clock, alerts = make(["--no-routes"])
        lap = [115] * 30 + [296] * 30  # (out and back on the same line: a reversal each way, 10 min a lap)
        states = path(32.6, 33.2, lap * 2, [25000] * 120, gs=400)
        states[-3:] = [{**st, "squawk": "7700"} for st in states[-3:]]
        fly(mon, feed, clock, "738685", states, flight="BDK12", r="", t="", category="A3")
        self.assertEqual(kinds(alerts), ["EMERGENCY"])

    def test_widebody_types_with_letters_are_not_light(self):
        """UAE46 (A6-ENV, B77W) with no route yet: "light / private aircraft" in its GPS_SPOOFING alert, 28 Oct 2026 -
        the type pattern took only digits after B7 (B77W, B77L, B78X) and A3x (A35K)."""
        for actype in ("B77W", "B77L", "B78X", "B744", "A35K", "A388", "A20N", "B38M", "B3XM"):
            self.assertTrue(fw.LARGE_TYPES.fullmatch(actype), actype)
        for actype in ("GLF5", "H25B", "C172", "P750", "GLEX"):
            self.assertFalse(fw.LARGE_TYPES.fullmatch(actype), actype)
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "896318", path(31.7, 35.0, [100] * 4, [37000] * 4, gs=480), flight="UAE46", r="A6-ENV",
            t="B77W")
        self.assertFalse(mon.light(mon.tracks["896318"]))

    def test_speed_a_bizjet_type_cannot_fly_is_no_sharp_turn(self):
        """679 (military GLF5, category A3) "343 -> 305 deg in 28 s at 599 kt (~37 deg bank)" at FL370, 28 Oct 2026;
        here a sharper turn, raised at a speed a GLF5 flies (and only logged since 3 Nov 2026: it is military)."""
        for gs, expected in ((599, False), (480, True)):
            mon, feed, clock, alerts = make(["--no-routes"])
            raised, alert = [], mon.alert
            mon.alert = lambda t, kind, *a, **k: (raised.append(kind), alert(t, kind, *a, **k))[1]
            fly(mon, feed, clock, "738a4a", path(32.1, 34.5, [343] * 6 + [313, 283, 253] + [253] * 8, [37000] * 17, gs=gs),
                flight="679", r="", t="GLF5", category="A3", dbFlags=1)
            self.assertEqual("SHARP_TURN" in raised, expected, (gs, raised))

    def test_speed_a_turboprop_cannot_fly_is_no_sharp_turn(self):
        """HFA951 (4X-IHB, AT76) "291 -> 336 deg in 29 s at 620 kt (~41 deg bank)" at 7,725 ft in GPS jamming, 11 Nov
        2026; at a speed an ATR flies, the same turn is raised."""
        for gs, expected in ((620, False), (280, True)):
            mon, feed, clock, alerts = make(["--no-routes"])
            raised, alert = [], mon.alert
            mon.alert = lambda t, kind, *a, **k: (raised.append(kind), alert(t, kind, *a, **k))[1]
            turn = [291] * 6 + [306, 321, 336] + [336] * 8 if gs > 450 else [291] * 6 + [231, 171, 111] + [111] * 8
            fly(mon, feed, clock, "739601", path(32.8, 34.5, turn, [7725] * 17, gs=gs), flight="HFA951", r="4X-IHB",
                t="AT76", category="A2")
            self.assertEqual("SHARP_TURN" in raised, expected, (gs, raised))

    def test_a_jump_plane_is_private(self):
        """4XDAN: its lifts only logged (the owner dropped the check-in alert, 3 Nov 2026; 10 Telegram messages on 30-31
        Oct), a spin or an emergency sent."""
        mon, feed, clock, alerts = make(["--no-routes"])
        ident = dict(flight="4XDAN", r="4X-DAN", t="P750", category="A1")
        first = lift()
        end = first[-1]
        fly(mon, feed, clock, "739215", first, **ident)
        self.assertEqual(alerts, [])
        self.assertEqual(mon.tracks["739215"].skydive["lift"], 1)
        fall = path(end["lat"], end["lon"], [190] * 4, [end["alt_baro"] - 2000 * i for i in range(1, 5)], gs=150)
        fly(mon, feed, clock, "739215", [{**st, "baro_rate": -12000} for st in fall], **ident)
        self.assertEqual(kinds(alerts), ["VERTICAL_RATE"])
        self.assertIn("-12000", alerts[0]["message"])
        fly(mon, feed, clock, "739215", [{**fall[-1], "squawk": "7700"}] * 2, **ident)
        self.assertEqual(kinds(alerts), ["VERTICAL_RATE", "EMERGENCY"])

    def test_impossible_speed_of_a_bizjet_is_no_sharp_turn(self):
        """HEZ652 (4X-CZF, Hawker 800) "134 -> 50 deg in 30 s at 728 kt (~62 deg bank)" at FL190 in GPS jamming."""
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "73934e", path(32.87, 33.88, [134] * 6 + [106, 78, 50] + [50] * 6, [19000] * 15,
                                             gs=728), flight="HEZ652", r="4X-CZF", t="H25B")
        self.assertNotIn("SHARP_TURN", kinds(alerts))

    def test_embraer_business_jets_are_private(self):
        """H5763 (VistaJet D-AAHO, E35L, no route): its approach turn at Malta went out as a course reversal - E35L matched
        LARGE_TYPES' Embraer airliners."""
        self.assertEqual([t for t in ("E35L", "E545", "E550", "E55P") if fw.LARGE_TYPES.fullmatch(t)], [])
        self.assertEqual([t for t in ("E120", "E135", "E145", "E170", "E175", "E190", "E195", "E75L", "E75S", "E290")
                          if not fw.LARGE_TYPES.fullmatch(t)], [])
        mon, feed, clock, alerts = make(["--no-routes"])
        fly(mon, feed, clock, "3c450f", path(33.0, 33.0, [258] * 3, [14000] * 3, gs=270), flight="VJH763", r="D-AAHO",
            t="E35L")
        self.assertEqual(mon.flight_class(mon.tracks["3c450f"]), "private")


class SquawkSearchTests(unittest.TestCase):
    """The feeds' own search for squawks anywhere (--squawk-interval): no squawk rests on one Bluesky account."""

    FILES = {"routes/schema-01/W/WZZ-3.csv": "Callsign,Code,Number,AirlineCode,AirportCodes\nWZZ3W,WZZ,3W,WZZ,LHBP-LLBG\n"
                                            "WZZ4X,WZZ,4X,WZZ,LHBP-EGGW\n"}

    def setup(self, *argv):
        mon, feed, clock, alerts = make(["--squawk-interval", "60", "--remote-providers", "adsb.lol,adsb.fi",
                                         "--rate", "600", "--rate-max", "6000", *argv])
        feed.files.update(self.FILES)
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1", squawk="2000")
        return mon, feed, clock, alerts

    @staticmethod
    def asks(feed, host_path="/sqk/"):
        return [p for _, p in feed.calls if host_path in p]

    def test_our_flight_far_away_alerts_once_and_is_followed(self):
        """OS82 TLV -> VIE squawked 7700 over Bulgaria on 18 Oct 2026: nothing alerted."""
        mon, feed, clock, alerts = self.setup()
        feed.aircraft["471f8d"] = airborne(47.0, 19.0, 35000, flight="WZZ3W", squawk="7700")
        for _ in range(20):
            step(mon, clock)
        self.assertEqual(kinds(alerts, "471f8d"), ["EMERGENCY"])
        self.assertTrue(mon.tracks["471f8d"].followed)

    def test_a_squawk_inside_the_radius_is_ours_though_the_local_poll_missed_it(self):
        """4XDAV (C172, 7700 at 7,100 ft 21 nm E of TLV, 5 Nov 2026): not in adsb.lol's local answer, found by adsb.fi's
        search and logged "squawk elsewhere ... not ours"."""
        mon, feed, clock, alerts = self.setup("--no-routes")
        feed.aircraft["739210"] = dict(airborne(32.0537, 35.2737, 7100, gs=95, flight="4XDAV", squawk="7700"),
                                       r="4X-DAV", t="C172")
        for _ in range(8):
            step(mon, clock)
        self.assertEqual(kinds(alerts, "739210"), ["EMERGENCY"])

    def test_a_squawk_elsewhere_is_only_logged_once(self):
        mon, feed, clock, alerts = self.setup()
        feed.aircraft["471f8e"] = airborne(47.0, 19.0, 35000, flight="WZZ4X", squawk="7700")
        with self.assertLogs("flight_watch", "INFO") as logs:
            for _ in range(20):
                step(mon, clock)
        self.assertEqual(kinds(alerts, "471f8e"), [])
        self.assertNotIn("471f8e", mon.tracks)
        self.assertEqual(sum("squawk elsewhere: 7700 on WZZ4X" in m for m in logs.output), 1)

    def test_searched_about_once_a_minute_for_each_code_at_the_real_rates(self):
        """The budget refuses LOW requests when they come together; the search must not starve one code. Default --rate."""
        mon, feed, clock, alerts = make(["--squawk-interval", "60", "--remote-providers", "adsb.lol,adsb.fi", "--no-routes"])
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1", squawk="2000")
        for _ in range(61):  # 10 min at a 10 s poll
            step(mon, clock)
        codes = [p.rsplit("/", 1)[1] for p in self.asks(feed)]
        for code in ("7700", "7600", "7500"):
            self.assertGreaterEqual(codes.count(code), 8, codes)
            self.assertLessEqual(codes.count(code), 11, codes)
        self.assertIn("2000", codes)
        self.assertTrue(all("/v2/sqk/" in p for p in self.asks(feed)))

    def test_the_second_feed_only_when_the_first_does_not_answer(self):
        mon, feed, clock, alerts = self.setup()
        host = []
        orig = feed.request

        def request(method, url, **kw):
            if "/sqk/" in url:
                host.append(urlparse(url).netloc)
                if "adsb.fi" in url:
                    return FakeResponse(500, url=url)
            return orig(method, url, **kw)
        feed.request = request
        feed.aircraft["471f8d"] = airborne(47.0, 19.0, 35000, flight="WZZ3W", squawk="7600")
        for _ in range(4):  # (a code the budget refused is asked for again within 20 s)
            step(mon, clock)
        self.assertIn("api.adsb.lol", host)
        self.assertEqual(kinds(alerts, "471f8d"), ["EMERGENCY"])

    def test_a_filter_gone_wrong_alerts_no_one(self):
        """An answer of aircraft that do not send the code must not put the world's flights on Telegram."""
        mon, feed, clock, alerts = self.setup()
        feed.aircraft["471f8d"] = airborne(47.0, 19.0, 35000, flight="WZZ3W", squawk="1000")
        feed.sqk_answer["7700"] = [feed.ac("471f8d")]
        for _ in range(8):
            step(mon, clock)
        self.assertEqual(kinds(alerts, "471f8d"), [])

    def test_a_dead_search_is_said_once_and_its_return_too(self):
        mon, feed, clock, alerts = self.setup()
        feed.sqk_answer["2000"] = []
        with self.assertLogs("flight_watch", "INFO") as logs:
            step(mon, clock)
            clock.t += fw.SQUAWK_LIVE_S
            step(mon, clock)
        self.assertEqual(sum("not to be trusted" in m for m in logs.output), 1)
        self.assertTrue(mon.squawk_dead)
        del feed.sqk_answer["2000"]
        with self.assertLogs("flight_watch", "INFO") as logs:
            clock.t += fw.SQUAWK_LIVE_S
            step(mon, clock)
        self.assertEqual(sum("works again" in m for m in logs.output), 1)
        self.assertFalse(mon.squawk_dead)

    def test_a_refusal_pauses_the_feed_for_the_search_too(self):
        mon, feed, clock, alerts = self.setup()
        feed.refused = {"/api/v2/sqk/"}
        step(mon, clock)
        self.assertIn("adsb.fi", mon.disabled)
        n = len([p for p in self.asks(feed) if p.startswith("/api/")])
        clock.t += 70
        step(mon, clock)
        self.assertEqual(len([p for p in self.asks(feed) if p.startswith("/api/")]), n)


class AeroSignalsTests(unittest.TestCase):
    """A second source of emergency squawks: AeroSignals' posts on Bluesky (OS82, 18 Oct 2026: 7700 over Bulgaria
    while adsb.lol refused nearly every poll; nothing alerted)."""

    def setup(self):
        mon, feed, clock, alerts = make(["--aerosignals-interval", "120", "--rate", "600", "--rate-max", "6000"])
        posts = []
        mon.notifier.send_post = posts.append
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        return mon, feed, clock, alerts, posts

    def test_parses_the_template(self):
        c = fw.aero_case(OS82)
        self.assertEqual((c["squawk"], c["iata"], c["number"], c["from"], c["to"]), ("7700", "OS", "82", "TLV", "VIE"))
        self.assertIsNone(fw.aero_case("Update: Austrian Airlines OS82 has landed safely."))

    def test_squawk_our_polls_missed_is_alerted_once_on_its_aircraft(self):
        mon, feed, clock, alerts, posts = self.setup()
        feed.bsky = [aero_post(clock, OS82)]
        fly(mon, feed, clock, "440604", path(43.8, 24.9, [270] * 30, [37000] * 30), local=False, flight="AUA82",
            r="OE-LZE", t="A320")  # squawk 1000 in our reports: the 7700 fell between them
        hits = [a for a in alerts if a["kind"] == "EMERGENCY"]
        self.assertEqual(len(hits), 1, kinds(alerts))
        self.assertIn("reported by AeroSignals", hits[0]["message"])
        self.assertIn("bsky.app/profile/spotterintel.bsky.social/post/3sq1", hits[0]["message"])
        self.assertEqual(hits[0]["hex"], "440604")
        self.assertEqual(posts, [])

    def test_squawk_we_alerted_ourselves_is_not_repeated(self):
        mon, feed, clock, alerts, posts = self.setup()
        fly(mon, feed, clock, "440604", path(43.8, 24.9, [270] * 3, [37000] * 3, squawk="7700"), local=False,
            flight="AUA82", r="OE-LZE", t="A320")
        clock.t += 60  # (the post a few minutes later)
        feed.bsky = [aero_post(clock, OS82, minutes_ago=0)]
        fly(mon, feed, clock, "440604", path(43.8, 24.6, [270] * 20, [37000] * 20, squawk="7700"), local=False,
            flight="AUA82", r="OE-LZE", t="A320")
        self.assertEqual(kinds(alerts).count("EMERGENCY"), 1)
        self.assertNotIn("AeroSignals", " ".join(a["message"] for a in alerts))

    def test_aircraft_not_in_our_feeds_is_announced_as_the_post(self):
        mon, feed, clock, alerts, posts = self.setup()
        feed.bsky = [aero_post(clock, OS82)]
        for _ in range(80):  # 13 min
            step(mon, clock)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["flight"], "OS82")
        self.assertNotIn("EMERGENCY", kinds(alerts))

    def test_other_flights_and_old_posts_are_left_out(self):
        mon, feed, clock, alerts, posts = self.setup()
        other = OS82.replace("Tel-aviv (TLV)", "Dubai (DXB)")
        feed.bsky = [aero_post(clock, other, n=1), aero_post(clock, OS82, n=2, minutes_ago=4 * 60)]
        for _ in range(80):
            step(mon, clock)
        self.assertEqual((posts, kinds(alerts)), ([], []))
        self.assertEqual(mon.aero_pending, {})


def sa_post(clock, names, kind, hexid, squawk="7700", n=1, minutes_ago=3):
    """A Squawk Alert post as Mastodon serves it (HTML, the ADSBx link's hex split across spans)."""
    created = datetime.fromtimestamp(clock() - 60 * minutes_ago, timezone.utc)
    return {"id": str(117563540943227000 + n), "created_at": created.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "url": f"https://mstdn.social/@SquawkAlert/{117563540943227000 + n}", "in_reply_to_id": None,
            "content": f'<p>{names} / {kind} has squawked {squawk}. Track (FR24): <a href="https://www.flightradar24.com/'
                       f'4270489c/"><span class="invisible">https://www.</span><span class="">flightradar24.com/4270489c/'
                       f'</span></a> Track (ADSBx): <a href="https://globe.adsbexchange.com/?icao={hexid.upper()}" '
                       f'target="_blank"><span class="invisible">https://</span><span class="ellipsis">globe.adsbexchange'
                       f'.com/?icao={hexid[0].upper()}</span><span class="invisible">{hexid[1:].upper()}</span></a> <a href'
                       f'="https://mstdn.social/tags/Squawk{squawk}" class="mention hashtag" rel="tag">#<span>Squawk{squawk}'
                       f'</span></a></p>'}


class SquawkAlertTests(unittest.TestCase):
    """A third source of emergency squawks: Squawk Alert's posts on Mastodon (every squawk it hears, with the hex, no route).
    It posted 4XDAV's 7700 21 nm E of TLV (5 Nov 2026), which our squawk search logged as "not ours"."""

    FILES = SquawkSearchTests.FILES

    def setup(self, *argv):
        mon, feed, clock, alerts = make(["--squawkalert-interval", "120", "--rate", "600", "--rate-max", "6000", *argv])
        feed.files.update(self.FILES)
        posts = []
        mon.notifier.send_post = posts.append
        feed.local = {"999999"}
        feed.aircraft["999999"] = airborne(32.5, 34.5, 10000, flight="LOC1")
        return mon, feed, clock, alerts, posts

    def test_parses_the_template(self):
        c = fw.squawkalert_case(sa_post(lambda: 0, "SK2749 / SAS2749", "E195 (SE-RSR)", "4aca72")["content"])
        self.assertEqual((c["squawk"], c["hex"], c["callsigns"], c["flight"], c["type_name"], c["reg"]),
                         ("7700", "4aca72", ["SK2749", "SAS2749"], "SK2749", "E195", "SE-RSR"))
        c = fw.squawkalert_case(sa_post(lambda: 0, "4XDAV", "C172 (4X-DAV)", "739210")["content"])
        self.assertEqual((c["callsigns"], c["flight"], c["reg"]), (["4XDAV"], "", "4X-DAV"))
        self.assertEqual(fw.squawkalert_case(sa_post(lambda: 0, "0", "A21N (9H-XLC)", "4d213b", "7600")["content"])
                         ["callsigns"], [])
        self.assertIsNone(fw.squawkalert_case("<p>Squawk Alert is back after maintenance.</p>"))

    def test_squawk_inside_the_radius_our_polls_missed_is_alerted_once(self):
        """4XDAV: back on 2000 by the time of the post, so the feeds' squawk search would not find it either."""
        mon, feed, clock, alerts, posts = self.setup("--no-routes")
        feed.aircraft["739210"] = dict(airborne(32.0537, 35.2737, 7100, gs=95, flight="4XDAV", squawk="2000"),
                                       r="4X-DAV", t="C172")
        feed.mastodon = [sa_post(clock, "4XDAV", "C172 (4X-DAV)", "739210")]
        for _ in range(30):
            step(mon, clock)
        hits = [a for a in alerts if a["kind"] == "EMERGENCY"]
        self.assertEqual([a["hex"] for a in hits], ["739210"], kinds(alerts))
        self.assertIn("reported by Squawk Alert", hits[0]["message"])
        self.assertIn("mstdn.social/@SquawkAlert/117563540943227001", hits[0]["message"])
        self.assertEqual(posts, [])

    def test_our_route_far_away_is_alerted(self):
        mon, feed, clock, alerts, posts = self.setup()
        feed.aircraft["471f8d"] = airborne(47.0, 19.0, 35000, flight="WZZ3W", squawk="1000")
        feed.mastodon = [sa_post(clock, "W63W / WZZ3W", "A21N (HA-LVA)", "471f8d")]
        for _ in range(30):
            step(mon, clock)
        self.assertEqual(kinds(alerts, "471f8d"), ["EMERGENCY"])
        self.assertTrue(mon.tracks["471f8d"].followed)

    def test_a_squawk_elsewhere_is_only_logged(self):
        mon, feed, clock, alerts, posts = self.setup()
        feed.aircraft["a2d3b3"] = airborne(36.0, -97.0, 30000, flight="SWA3396", squawk="7700")
        feed.mastodon = [sa_post(clock, "WN3396 / SWA3396", "B737 (N281WN)", "a2d3b3")]
        with self.assertLogs("flight_watch", "INFO") as logs:
            for _ in range(80):  # 13 min
                step(mon, clock)
        self.assertEqual((kinds(alerts), posts), ([], []))
        self.assertNotIn("a2d3b3", mon.tracks)
        self.assertEqual(mon.sa_pending, {})
        self.assertEqual(sum("Squawk Alert: squawk 7700 on WN3396 / SWA3396 (a2d3b3), not ours" in m for m in logs.output), 1)
        self.assertEqual(sum("/hex/a2d3b3" in p for _, p in feed.calls), 1)  # asked once

    def test_not_in_our_feeds_is_the_post_if_ours_by_callsign(self):
        mon, feed, clock, alerts, posts = self.setup()
        feed.mastodon = [sa_post(clock, "W63W / WZZ3W", "A21N (HA-LVA)", "471f8d", n=1),
                         sa_post(clock, "N79584", "C172 (N79584)", "aace25", "7600", n=2)]
        for _ in range(80):
            step(mon, clock)
        self.assertEqual([p["hex"] for p in posts], ["471f8d"])
        self.assertEqual(posts[0]["flight"], "W63W")
        self.assertNotIn("EMERGENCY", kinds(alerts))
        self.assertEqual(mon.sa_pending, {})

    def test_squawk_we_alerted_ourselves_is_not_repeated(self):
        mon, feed, clock, alerts, posts = self.setup("--no-routes")
        feed.local = {"999999", "738001"}
        feed.aircraft["738001"] = airborne(32.2, 34.6, 12000, flight="ELY315", squawk="7700")
        step(mon, clock)
        feed.mastodon = [sa_post(clock, "LY315 / ELY315", "B789 (4X-EDC)", "738001", minutes_ago=0)]
        for _ in range(20):
            step(mon, clock)
        self.assertEqual(kinds(alerts, "738001"), ["EMERGENCY"])
        self.assertNotIn("Squawk Alert", " ".join(a["message"] for a in alerts))

    def test_old_posts_and_posts_announced_before_a_restart_are_left_out(self):
        with tempfile.TemporaryDirectory() as d:
            saved = os.path.join(d, "posts_telegram.jsonl")
            with open(saved, "w", encoding="utf-8") as f:
                f.write(json.dumps({"kind": "EMERGENCY", "text": "https://mstdn.social/@SquawkAlert/117563540943227001"})
                        + "\n")
            mon, feed, clock, alerts, posts = self.setup("--telegram-posts", saved)
        feed.mastodon = [sa_post(clock, "W63W / WZZ3W", "A21N (HA-LVA)", "471f8d", n=1),
                         sa_post(clock, "W64X / WZZ4X", "A21N (HA-LVB)", "471f8e", n=2, minutes_ago=4 * 60)]
        for _ in range(80):
            step(mon, clock)
        self.assertEqual((posts, kinds(alerts), mon.sa_pending), ([], [], {}))


class TelegramThreadTests(unittest.TestCase):
    """A flight's Telegram messages form one thread, closed by a follow-up with the map of the whole flight
    (IZ992, 20 Oct 2026: three messages, each map with the track flown by then)."""

    class Sent:
        def __init__(self):
            self.calls = []

        def post(self, url, **kw):
            self.calls.append(kw["json"])
            return mock.Mock(json=lambda: {"ok": True, "result": {"message_id": len(self.calls)}})

    def notifier(self, saved):
        args = fw.parse_args(["--jsonl", "", "--posts", "", "--turn-zones", "", "--telegram-posts", saved,
                              "--telegram-skip", "LOST_CONTACT"])
        http = self.Sent()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "@c"}):
            n = fw.Notifier(args, http, fw.Announcer(args, out=lambda text: None), console=lambda text: None)
        return n, http

    def test_a_restart_does_not_reopen_a_closed_thread(self):
        """UX1301, 3 Nov 2026: turned back, DIVERSION on landing at Madrid, no follow-up; the restart 6 h later sent the
        follow-up on its next leg, in the air, with that leg's map. An open one survives, for as long as a flight lasts."""
        for age, end, done in ((6 * 3600, True, True), (6 * 3600, False, False), (17 * 3600, False, True)):
            f = os.path.join(tempfile.mkdtemp(), "posts_telegram.jsonl")
            when = fw.time.strftime("%Y-%m-%dT%H:%M:%SZ", fw.time.gmtime(fw.time.time() - age))
            with open(f, "w", encoding="utf-8") as out:
                out.write(json.dumps({"time": when, "kind": "DIVERSION", "hex": "347605", "message_id": 437}) + "\n")
                if end:
                    out.write(json.dumps({"time": when, "kind": "THREAD_END", "hex": "347605", "sent": False}) + "\n")
            th = self.notifier(f)[0].tg_threads["347605"]
            self.assertEqual(bool(th.get("done")), done, (age, end))

    def test_picture_with_the_text_as_its_caption(self):
        n, http = self.notifier(os.path.join(tempfile.mkdtemp(), "posts_telegram.jsonl"))
        n.tg_token, n.tg_chat = "t", "@c"
        seg, image = [{"text": "Update"}], {"hex": "347605", "t": 1, "alerts": [], "title": "x", "sub": "y"}
        calls = []

        def post(url, **kw):
            calls.append((url.rsplit("/", 1)[1], kw))
            return mock.Mock(json=lambda: {"result": {"message_id": 9}})
        import flight_image
        for jpeg, only, expect in ((b"jpg", False, ["sendPhoto"]), (None, False, ["sendMessage"]), (None, True, [])):
            calls.clear()
            with mock.patch.object(fw.requests, "post", post), mock.patch.object(flight_image, "flight_jpeg", return_value=jpeg):
                n.follow_up_image("347605", 0, seg, image, only, 437)
            self.assertEqual([c[0] for c in calls], expect, (jpeg, only))
        with mock.patch.object(fw.requests, "post", post), mock.patch.object(flight_image, "flight_jpeg", return_value=b"jpg"):
            calls.clear()
            n.follow_up_image("347605", 0, seg, image, False, 437)
        self.assertEqual(calls[0][1]["data"]["caption"], "Update")
        self.assertEqual(json.loads(calls[0][1]["data"]["reply_parameters"])["message_id"], 437)
        self.assertIn("photo", calls[0][1]["files"])
        self.assertEqual(http.calls, [])  # (never the poll loop's session)

    def test_later_messages_reply_to_the_first_and_a_restart_keeps_the_thread(self):
        saved = os.path.join(tempfile.mkdtemp(), "posts_telegram.jsonl")
        n, http = self.notifier(saved)
        kw = dict(remote=False, traffic="ARR", route=None)
        n.send(alert_rec("EMERGENCY", "squawk 7700 (GENERAL EMERGENCY)", **kw))
        n.send(alert_rec("OFF_COURSE", "TLV arrival heading 104 deg, 169 deg away from TLV", minute=2, **kw))
        self.assertNotIn("reply_parameters", http.calls[0])
        self.assertEqual(http.calls[1]["reply_parameters"]["message_id"], 1)
        again, _ = self.notifier(saved)
        self.assertEqual((again.tg_threads["8965d1"]["id"], again.tg_threads["8965d1"]["n"]), (1, 2))
        n.follow_up("8965d1", 0, [{"text": "Update"}])
        n.follow_up("8965d1", 0, [{"text": "Update"}])
        self.assertEqual(len(http.calls), 3)
        self.assertEqual(http.calls[2]["reply_parameters"]["message_id"], 1)
        self.assertTrue(self.notifier(saved)[0].tg_threads["8965d1"]["done"])

    def test_follow_up_waits_for_the_end_of_the_flight(self):
        """No "flying at FL389" with a partial map (3 Nov 2026): on the ground, or silent TG_FOLLOWUP_S."""
        mon, feed, clock, alerts = make(["--viewer-url", "https://x/flight_map.html"])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append((h, when, seg, kw))
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.0, [90] * 3, [30000] * 3, squawk="7700"), flight="AIZ992")
        self.assertEqual(kinds(alerts), ["EMERGENCY"])
        mon.notifier.tg_threads["4d22a0"] = {"id": 7, "t": clock(), "last": clock(), "n": 1}
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.2, [90] * 360, [30000] * 360, squawk="7700"), flight="AIZ992")
        self.assertEqual(ups, [])  # 1 h, still flying: not yet
        feed.local.discard("4d22a0")
        del feed.aircraft["4d22a0"]
        for _ in range(300):  # silent 50 min
            step(mon, clock)
        self.assertEqual(len(ups), 1)
        text = "".join(s.get("text") or s["link"] for s in ups[0][2])
        self.assertIn("Update: ", text)
        self.assertIn("emergency", text)
        self.assertIn("last heard", text)
        url = next(s["url"] for s in ups[0][2] if s.get("link") == "Map of the flight")
        self.assertIn("a=EMERGENCY_7700~", url)
        self.assertIsNone(ups[0][3]["image"])

    def test_follow_up_names_each_squawk(self):
        """BDK27, 5 Nov 2026: 7700 then 7600, and the update read "emergency 09:23, emergency 09:23"."""
        mon, feed, clock, alerts = make(["--viewer-url", "https://x/flight_map.html"])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(seg)
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.0, [90] * 3, [30000] * 3, squawk="7700"), flight="AIZ992")
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.1, [90] * 3, [30000] * 3, squawk="7600"), flight="AIZ992")
        self.assertEqual(kinds(alerts), ["EMERGENCY", "EMERGENCY"])
        self.assertIn("a=EMERGENCY_7700~", alerts[1]["links"]["map"])
        self.assertIn(".EMERGENCY_7600~0", alerts[1]["links"]["map"])
        t = mon.tracks["4d22a0"]
        mon.notifier.tg_threads["4d22a0"] = {"id": 7, "t": t.sent[0][1], "last": t.sent[-1][1], "n": 2}
        mon.telegram_followups(t.last.t + fw.TG_FOLLOWUP_S + 1)
        text = "".join(x.get("text") or x["link"] for x in ups[0])
        self.assertRegex(text, r"Alerts: emergency 7700 \d\d:\d\d, radio failure 7600 \d\d:\d\d\.")

    def test_a_flight_still_flying_gets_its_update_at_the_limit(self):
        mon, feed, clock, alerts = make([])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(seg)
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.0, [90] * 3, [30000] * 3, squawk="7700"), flight="AIZ992")
        t, now = mon.tracks["4d22a0"], clock()
        mon.notifier.tg_threads["4d22a0"] = {"id": 7, "t": now, "last": now, "n": 1}
        mon.telegram_followups(t.last.t + 60)
        self.assertEqual(ups, [])
        mon.notifier.tg_threads["4d22a0"]["last"] = now - fw.TG_FOLLOWUP_MAX_S
        mon.telegram_followups(t.last.t + 60)
        self.assertEqual(len(ups), 1)
        self.assertIn("flying at", "".join(x.get("text") or x["link"] for x in ups[0]))

    def test_after_a_landing_alert_only_the_picture_and_a_record_without_one(self):
        for argv, expect in (([], 0), (["--telegram-images"], 1)):
            mon, feed, clock, alerts = make(["--no-routes", *argv])
            ups, ends = [], []
            mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(kw)
            mon.notifier.close_thread = lambda h, when: ends.append(h)
            fly(mon, feed, clock, "4d22a0", path(40.5, -3.5, [90] * 3, [0] * 3, gs=10), flight="AEA1301", on_ground=True)
            t = mon.tracks["4d22a0"]
            t.samples.append(fw.Sample(**{**fw.asdict(t.last), "on_ground": True, "gs": 10}))
            at = t.last.t
            t.sent.append(("DIVERSION", at))
            t.alerted["DIVERSION"] = (at, 0)
            mon.notifier.tg_threads["4d22a0"] = {"id": 7, "t": at - 600, "last": at, "n": 2}
            mon.telegram_followups(at + 130)
            self.assertEqual((len(ups), len(ends)), (expect, 1 - expect), argv)
            if expect:
                self.assertTrue(ups[0]["image_only"])

    def test_picture_of_the_flight_is_asked_for_with_its_alerts(self):
        mon, feed, clock, alerts = make(["--telegram-images", "--no-routes"])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(kw)
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.0, [90] * 3, [30000] * 3, squawk="7700"), flight="AIZ992", r="4X-ABC", t="A320")
        at = fw.datetime.fromisoformat(alerts[0]["time"].replace("Z", "+00:00")).timestamp()
        mon.notifier.tg_threads["4d22a0"] = {"id": 7, "t": at, "last": at, "n": 1}
        mon.telegram_followups(mon.tracks["4d22a0"].last.t + fw.TG_FOLLOWUP_S + 1)
        image = ups[0]["image"]
        self.assertEqual((image["hex"], image["t"], image["alerts"]), ("4d22a0", at, [("emergency 7700", at)]))
        self.assertIn("A320 4X-ABC", image["sub"])
        self.assertFalse(ups[0]["image_only"])

    def test_aerosignals_then_our_feed_is_one_emergency(self):
        mon, feed, clock, alerts = make()
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.0, [90] * 3, [30000] * 3), flight="AIZ992")
        t = mon.tracks["4d22a0"]
        mon.alert(t, "EMERGENCY", "squawk 7700 (GENERAL EMERGENCY) reported by AeroSignals", key="EMERGENCY:7700",
                  force=True)
        fly(mon, feed, clock, "4d22a0", path(32.5, 33.1, [90] * 3, [30000] * 3, squawk="7700"), flight="AIZ992")
        self.assertEqual(kinds(alerts), ["EMERGENCY"])

    def test_follow_up_names_the_route_of_its_first_message(self):
        """LH697 TLV -> FRA landed at Athens; its update read "LH697 Arbil -> Frankfurt" (DLH697 is ORER-EDDF in the route
        data, the board row dropped with the landing)."""
        mon, feed, clock, alerts = make(["--no-routes"])
        ups = []
        mon.notifier.follow_up = lambda h, when, seg, **kw: ups.append(seg)
        fly(mon, feed, clock, "3c64a2", path(37.937, 23.956, [37] * 3, [0] * 3, gs=10), flight="DLH697", on_ground=True)
        mon.routes["DLH697"] = (clock(), "ORER-EDDF")
        t = mon.tracks["3c64a2"]
        t.samples.append(fw.Sample(**{**fw.asdict(t.last), "on_ground": True, "gs": 10}))
        at = t.last.t
        t.sent.append(("DIVERSION", at - 300))
        mon.notifier.tg_threads["3c64a2"] = {"id": 7, "t": at - 300, "last": at - 300, "n": 1,
                                             "route": "TLV → Frankfurt (FRA)"}
        mon.telegram_followups(at + 130)
        text = "".join(x.get("text") or x["link"] for x in ups[0])
        self.assertIn("TLV → Frankfurt (FRA)", text)
        self.assertNotIn("ORER", text)


class SingleInstanceTests(unittest.TestCase):
    def test_second_monitor_is_refused_until_the_first_ends(self):
        path = os.path.join(tempfile.mkdtemp(), ".flight_watch.lock")
        first = fw.single_instance(path)
        with self.assertRaises(SystemExit) as e:
            fw.single_instance(path)
        self.assertIn(f"pid {os.getpid()}", str(e.exception.code))
        first.close()  # (the process ending)
        fw.single_instance(path).close()


class FeederShadowTests(unittest.TestCase):
    """The private feeder read in shadow (24 Nov 2026): it records what it heard that our feeds did not, and
    changes no track nor alert."""

    def shadow(self, feeder_acs, clock):
        tmp = tempfile.NamedTemporaryFile("r", suffix=".jsonl", delete=False)
        self.addCleanup(os.unlink, tmp.name)
        env = {"FEEDER1_URL": "feeder.example", "FEEDER1_ID": "id", "FEEDER1_KEY": "key"}
        with mock.patch.dict(os.environ, env):
            sh = fw.FeederShadow(tmp.name, *TLV)
        sh.feeder.session = types.SimpleNamespace(get=lambda url, timeout=None: FakeResponse(
            200, {"now": clock(), "aircraft": feeder_acs()}, url=url))
        return sh, tmp.name

    def test_it_records_aircraft_missing_from_our_answer_and_alters_nothing(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        feed.aircraft["4x0001"] = airborne(32.1, 34.9, 3000, flight="ELY001")
        feed.local = {"4x0001"}
        low = dict(airborne(32.0, 34.85, 600, flight="ISR777"), hex="4x0002", seen_pos=1)
        sh, path_ = self.shadow(lambda: [dict(feed.ac("4x0001"), hex="4x0001"), low], clock)
        mon.shadow = sh
        for _ in range(3):
            mon.poll()
            sh.tick(mon, True)
            clock.t += 10
        self.assertNotIn("4x0002", mon.tracks)  # shadow only
        self.assertEqual(alerts, [])
        sh.tick(mon, False)  # a poll of ours refused: the feeder still heard both
        sh.close()
        with open(path_) as f:
            eps = {r["hex"]: r for r in map(json.loads, f)}
        self.assertEqual(set(eps), {"4x0001", "4x0002"})
        self.assertEqual((eps["4x0002"]["missing"], eps["4x0002"]["failed"], eps["4x0002"]["min_alt"]), (3, 1, 600))
        self.assertEqual((eps["4x0001"]["missing"], eps["4x0001"]["failed"]), (0, 1))

    def test_off_without_the_environment(self):
        with mock.patch.dict(os.environ, {"FEEDER1_URL": ""}):
            self.assertFalse(fw.FeederShadow("x.jsonl", *TLV).on)


class FakeReceiver:
    """The private feeder's dump1090-fa: /data/aircraft.json (its own `now`, seconds) and its /db/ files."""

    def __init__(self, clock):
        self.clock = clock
        self.aircraft = {}  # hex -> its fields (seen_pos 0.3 unless given)
        self.db = {}        # /db/ file name -> records
        self.down = False
        self.calls = []

    def get(self, url, timeout=None):
        path = urlparse(url).path
        self.calls.append(path)
        if self.down:
            raise requests.ConnectionError("down")
        if path == "/data/aircraft.json":
            return FakeResponse(200, {"now": self.clock(), "aircraft": [
                {"seen": 0.2, "seen_pos": 0.3, **a, "hex": h} for h, a in self.aircraft.items()]}, url=url)
        name = path.rsplit("/", 1)[1].split(".")[0]
        return FakeResponse(200, self.db[name], url=url) if path.startswith("/db/") and name in self.db \
            else FakeResponse(404, url=url)


def with_feeder(mon, clock):
    with mock.patch.dict(os.environ, {"FEEDER1_URL": "feeder.example", "FEEDER1_ID": "id", "FEEDER1_KEY": "key"}):
        feeder = fw.Feeder()
    rx = FakeReceiver(clock)
    feeder.session = rx
    mon.feeder = feeder
    return rx


class FeederMergeTests(unittest.TestCase):
    """The private feeder merged into the local poll (26 Nov 2026, after a day in shadow: 253 aircraft and 44 below
    3,000 ft adsb.lol's answer did not have; positions 0.011 nm from adsb.fi's at the same time)."""

    def test_an_aircraft_only_the_feeder_hears_is_tracked_and_its_horizon_is_no_lost_contact(self):
        got = {}
        for src in ("feeder", "aggregator"):
            mon, feed, clock, alerts = make(["--no-routes"])
            rx = with_feeder(mon, clock)
            rx.db = {"7": {"children": ["73"]}, "73": {"94BC": {"r": "4X-EKA", "t": "B738"}, "8A5D": {"r": "", "t": ""}}}
            feed.aircraft["738002"] = airborne(31.0, 34.0, 20000, flight="ELY999")  # keeps the aggregator answering
            feed.local = {"738002"}
            for st in path(32.2, 33.9, [270] * 6, [9000] * 6):  # over the sea ~50 nm W of TLV, flying away
                ac = dict(st, flight="ISR777  ")
                if src == "feeder":
                    rx.aircraft["7394bc"] = ac
                else:
                    feed.aircraft["7394bc"], feed.local = dict(ac, r="4X-EKA", t="B738"), {"738002", "7394bc"}
                step(mon, clock)
            t = mon.tracks["7394bc"]
            if src == "feeder":
                self.assertEqual((t.feed, t.reg, t.actype), (fw.FEEDER, "4X-EKA", "B738"))
                rx.aircraft.pop("7394bc")
            else:
                feed.local = {"738002"}
                feed.aircraft.pop("7394bc")
            for _ in range(16):
                step(mon, clock)
            got[src] = kinds(alerts, "7394bc")
            self.assertTrue(mon.tracks["7394bc"].lost)
        self.assertEqual(got, {"feeder": [], "aggregator": ["LOST_CONTACT"]})

    def test_both_feeds_merge_into_one_track_without_jumps(self):
        """Each poll the newer position of the two; the aggregator's registration and type stay."""
        mon, feed, clock, alerts = make(["--no-routes"])
        rx = with_feeder(mon, clock)
        states = path(32.5, 34.0, [90] * 12, [12000 + 300 * i for i in range(12)])
        for i, st in enumerate(states):
            # the aggregator's position 6 s old, the feeder's at the time; on odd polls the feeder's is late
            feed.aircraft["738001"] = dict(airborne(st["lat"], st["lon"], st["alt_baro"]), seen=1, seen_pos=6)
            feed.local = {"738001"}
            rx.aircraft["738001"] = dict(st, flight="ELY315  ", seen_pos=0.2 if i % 2 == 0 else 8)
            step(mon, clock)
        t = mon.tracks["738001"]
        self.assertEqual(kinds(alerts), [])
        self.assertEqual((t.reg, t.actype), ("4X-EDC", "B789"))
        ts = [s.t for s in t.samples]
        self.assertEqual(ts, sorted(ts))
        self.assertEqual(len(ts), 12)
        self.assertGreater(t.agg_heard, 0)

    def test_the_feeder_carries_the_cycle_when_the_aggregators_refuse(self):
        mon, feed, clock, alerts = make(["--no-routes"])
        rx = with_feeder(mon, clock)
        feed.limited = {"/v2/point"}  # adsb.lol refuses every local poll (18 Oct 2026)
        for i, st in enumerate(path(32.2, 34.6, [90] * 6, [3000] * 6, gs=200)):
            rx.aircraft["4ca123"] = dict(st, flight="RYR1234 ", squawk="7700" if i >= 3 else "1000")
            mon.poll()  # does not raise
            clock.t += 10
        self.assertEqual(mon.local_feed, fw.FEEDER)
        self.assertEqual(kinds(alerts), ["EMERGENCY"])
        self.assertIn((clock.t - 10, fw.FEEDER), list(mon.ok_polls))
        rx.down = True
        with self.assertRaises(requests.RequestException):
            mon.poll()

    def test_stale_and_network_positions_are_not_merged(self):
        """SEY022 (25 Nov 2026) at the edge of the feeder's range: 18,975 ft decoded 48 s after its last position, the
        aggregators had 15,225 descending. MLAT / TIS-B positions are FlightAware's network's, not the receiver's."""
        mon, feed, clock, alerts = make(["--no-routes"])
        rx = with_feeder(mon, clock)
        base = airborne(31.3, 35.4, 15000)
        rx.aircraft = {"074045": dict(base, seen_pos=48), "074046": dict(base, mlat=["lat", "lon"]),
                       "074047": dict(base, tisb=["lat", "lon"]), "074048": dict(base, seen_pos=4)}
        step(mon, clock)
        self.assertEqual(sorted(mon.tracks), ["074048"])

    def test_feeder_only_pairs_are_not_shared_with_the_relay(self):
        with mock.patch.dict(os.environ, {"RELAY_TOKEN": "s3cret"}):
            mon, feed, clock, _ = make(["--share-interval", "60"])
            rx = with_feeder(mon, clock)
            rx.aircraft["7394bc"] = airborne(32.0, 34.8, 1000, flight="ISR777")
            fly(mon, feed, clock, "738062", path(32.3, 34.5, [180] * 3, [9000] * 3), flight="ELY5064")
        self.assertEqual(set(feed.learned[0][0]) - {"_alerts"}, {"ELY5064"})


class AvStackTests(unittest.TestCase):
    """aviationstack's free plan (100 requests a month): the aircraft of each of the board's Wizz arrivals, once a day
    (26 Nov 2026). W46403 MXP -> TLV flew as WMT4XQ on 9H-WAJ (25 Nov): never found by its callsign."""

    def setUp(self):
        self.mon, self.feed, self.clock, self.alerts = with_board(
            [board_row("W4", "6403", "A", local_time(mon_clock(), 1.5), "MXP")])
        self.mon.avstack = fw.AvStack(self.mon.http, "k3y")
        due = datetime.fromtimestamp(self.clock() + 1.5 * 3600, fw.ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%dT%H:%M")
        self.feed.avstack = {"data": [
            {"flight_date": "x", "flight": {"iata": "W46403", "icao": "WMT6403", "codeshared": None},
             "arrival": {"iata": "TLV", "scheduled": due + ":00+00:00"},
             "aircraft": {"registration": "9H-WAJ", "icao24": "4D241F"}},
            {"flight": {"iata": "W46405", "codeshared": None}, "arrival": {"scheduled": due + ":00+00:00"},
             "aircraft": None}]}

    def fly_in(self, track_offset=0):
        mon, feed, clock = self.mon, self.feed, self.clock
        lat, lon = 34.0, 28.5  # over the sea W of Cyprus, ~330 nm from TLV
        trk = fw.bearing(lat, lon, *TLV) + track_offset
        fly(mon, feed, clock, "4d241f", path(lat, lon, [trk] * 8, [35000] * 8), local=False,
            flight="WMT4XQ", r="9H-WAJ", t="A21N")
        return mon.tracks.get("4d241f")

    def test_the_board_arrival_is_found_by_its_aircraft(self):
        t = self.fly_in()
        self.assertEqual(t.sched.flight, "W46403")
        self.assertTrue(t.followed)
        self.assertNotIn("WMT4XQ", self.mon.schedule.learned.get("W46403", []))  # not learned: Wizz's change daily
        self.assertEqual(len(self.feed.avstack_params), 3)
        self.assertEqual([p["airline_iata"] for p in self.feed.avstack_params], ["W4", "W6", "W9"])
        self.assertEqual({p["arr_iata"] for p in self.feed.avstack_params}, {"TLV"})

    def test_its_aircraft_on_another_leg_is_left_alone(self):
        t = self.fly_in(track_offset=170)  # flying away from TLV: an earlier leg of its day
        self.assertIsNone(t.sched)
        self.assertEqual(kinds(self.alerts), [])
        self.assertIn("4d241f", self.mon.tails)

    def test_too_late_for_the_board_time_is_not_that_flight(self):
        """9H-WDN (named for W61559 WAW -> TLV, 26 Nov 2026) out of Tallinn heading 180 deg: 2.7 h late at 450 kt."""
        self.clock.t -= 2 * 3600  # the row is due 3.5 h from here; ~330 nm out arrives in 0.7 h
        t = self.fly_in()
        self.assertIsNone(t.sched)

    def with_origin_known(self, ground_at, listed=None):
        """W61559 BUD -> TLV due in 3 h (the test files' Budapest), its aircraft on the ground at `ground_at`,
        then climbing toward TLV; its callsign WZZ578L `listed` in the route data."""
        mon, feed, clock, alerts = make(["--rate", "600", "--rate-max", "6000"], with_schedule=True)
        feed.files = dict(ROUTE_FILES)
        if listed:
            feed.files["routes/schema-01/W/WZZ-5.csv"] = ("Callsign,Code,Number,AirlineCode,AirportCodes\n"
                                                          f"WZZ578L,WZZ,578L,WZZ,{listed}\n")
        mon.schedule.load([board_row("W6", "1559", "A", local_time(clock, 3), "BUD")],
                          datetime.fromtimestamp(clock(), mon.schedule.tz))
        mon.standing.airport("LHBP")  # (its airport file read, as the route data does in a run)
        mon.tails = {"4d24ab": [{"flight": "W61559", "sched": mon.schedule.flights[0].ts, "hex": "4d24ab", "reg": ""}]}
        lat, lon = ground_at
        trk = fw.bearing(lat, lon, *TLV)
        fly(mon, feed, clock, "4d24ab", [dict(lat=lat, lon=lon, alt_baro="ground", gs=5, track=trk)] * 3,
            local=False, flight="WZZ578L", r="9H-WDN", t="A21N")
        fly(mon, feed, clock, "4d24ab", path(lat, lon, [trk] * 6, list(range(4000, 16000, 2000)), gs=300),
            local=False, flight="WZZ578L", r="9H-WDN", t="A21N")
        return mon.tracks["4d24ab"]

    def test_taking_off_away_from_the_board_origin_is_not_that_flight(self):
        """9H-WDN took off at Tallinn, 340 nm from Warsaw, and its landing back at Warsaw was a DIVERSION."""
        self.assertEqual(self.with_origin_known((47.44, 19.26)).sched.flight, "W61559")  # out of Budapest: it is
        self.assertIsNone(self.with_origin_known((44.57, 26.09)).sched)  # out of Bucharest, 300 nm away: not

    def test_route_data_listing_its_callsign_elsewhere_is_not_used(self):
        """Wizz reuses callsigns daily: WMT389 (W43257 OTP -> TLV, 26 Nov 2026) was listed LIMJ-LATI and left alone."""
        mon_t = self.with_origin_known((47.44, 19.26), listed="LIMJ-LATI")
        self.assertEqual(mon_t.sched.flight, "W61559")

    def test_once_a_day_and_at_most_the_monthly_cap_and_the_key_is_never_logged(self):
        av = self.mon.avstack
        with self.assertLogs(fw.log, "INFO") as logs:
            self.mon.refresh_tails()
            self.mon.refresh_tails()  # the same day: not asked again
        self.assertEqual(len(self.feed.avstack_params), 3)
        self.assertNotIn("k3y", "\n".join(logs.output))
        self.assertEqual(self.mon.tails["4d241f"][0]["reg"], "9H-WAJ")
        self.clock.t += 86400
        av.used = fw.AVSTACK_MONTH_MAX - 1 if av.month == time_month(self.clock()) else 0
        self.mon.refresh_tails()
        self.assertLessEqual(av.used, fw.AVSTACK_MONTH_MAX)
        before = len(self.feed.avstack_params)
        self.clock.t += 86400
        if av.month == time_month(self.clock()):
            av.used = fw.AVSTACK_MONTH_MAX
            self.mon.refresh_tails()
            self.assertEqual(len(self.feed.avstack_params), before)

    def test_its_count_survives_a_restart(self):
        self.mon.refresh_tails()
        with tempfile.TemporaryDirectory() as d:
            self.mon.args.state = os.path.join(d, "state.json")
            self.mon.save_state()
            mon2, feed2, clock2, _ = with_board([], ["--state", self.mon.args.state])
            mon2.avstack = fw.AvStack(mon2.http, "k3y")
            mon2.load_state()
            mon2.refresh_tails()
        self.assertEqual(feed2.avstack_params, [])
        self.assertEqual(mon2.avstack.used, 3)
        self.assertIn("4d241f", mon2.tails)


class RedactTests(unittest.TestCase):
    def test_the_key_is_blanked_in_urllib3_lines(self):
        rec = fw.logging.LogRecord("urllib3.connectionpool", 10, "", 0, '%s://%s:%s "%s %s %s" %s %s',
                                   ("https", "api.aviationstack.com", 443, "GET",
                                    "/v1/flights?access_key=k3y&arr_iata=TLV", "HTTP/1.1", 200, None), None)
        self.assertTrue(fw.redact_keys(rec))
        self.assertNotIn("k3y", rec.getMessage())
        self.assertIn("access_key=***&arr_iata=TLV", rec.getMessage())


def time_month(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m")
