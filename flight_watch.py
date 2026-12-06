#!/usr/bin/env python3
"""
flight_watch.py - early-warning monitor for irregular aircraft activity on flights
to/from an airport (default: TLV / LLBG, Ben Gurion), near AND far.

Three data layers, polled every --interval seconds:
  local     every aircraft within --radius nm of the airport
  follow    flights known to be TLV arrivals/departures, tracked anywhere in the world
            by their ICAO hex id (identified via the TLV flight board or callsign->route DB)
  discover  scheduled TLV flights (Israel Airports Authority open data, data.gov.il)
            searched globally by callsign, so inbound flights are caught long before
            they reach the local radius

Alerts:
  LOST_CONTACT      airborne aircraft silent too long (separate limit for remote flights)
  VERTICAL_RATE     |climb/descent| above --vrate ft/min (confirmed by altitude history)
  COURSE_CHANGE     track change above --turn degrees within --turn-window seconds, new track
                    held --turn-confirm seconds (S-turns and holding patterns are not reversals)
  HOLDING           an airliner circling longer than --holding-minutes (not military)
  EMERGENCY         squawk 7500/7600/7700 or an ADS-B emergency status
  POSITION_JUMP     physically impossible position jump (typical of GPS spoofing), reappearing
                    too far away after a gap, or one position off the track and back
  DIVERSION         a TLV arrival lands somewhere else (incl. return to origin)
  RETURNED          a TLV departure lands back at TLV after leaving
"""
from __future__ import annotations

import argparse
import bisect
import csv
import glob
import hashlib
import html
import io
import json
import logging
import math
import os
import random
import re
import signal
import subprocess
import sys
import time
import collections
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("flight_watch")

# IATA -> (ICAO, lat, lon)
AIRPORTS = {
    "TLV": ("LLBG", 32.0114, 34.8867),
    "ETM": ("LLER", 29.7236, 35.0114),
    "HFA": ("LLHA", 32.8094, 35.0431),
    "LCA": ("LCLK", 34.8751, 33.6249),
    "AMM": ("OJAI", 31.7226, 35.9932),
}

# readsb / ADSBExchange-v2 compatible feeds. Free, no key. Rate limits are undocumented and much
# stricter than 1 req/s from shared (cloud) IPs, hence the adaptive Budget.
# hex and callsign endpoints take comma-separated lists (verified for adsb.lol).
# airplanes.live is feeder-only now (HTTP 403 for everyone else).
PROVIDERS = {
    "airplanes.live": {"base": "https://api.airplanes.live/v2",
                       "point": "/point/{lat}/{lon}/{radius}",
                       "hex": "/hex/{ids}", "callsign": "/callsign/{ids}"},
    "adsb.lol": {"base": "https://api.adsb.lol/v2",
                 "point": "/point/{lat}/{lon}/{radius}",
                 "hex": "/hex/{ids}", "callsign": "/callsign/{ids}", "sqk": "/sqk/{code}"},
    # personal, non-commercial use, 1 request/s, credit adsb.fi with a link (github.com/adsbfi/opendata);
    # no dbFlags in its answers: military aircraft come from its /v2/mil list. 19 Oct 2026: same readsb
    # fields as adsb.lol, several hex ids / callsigns per request.
    "adsb.fi": {"base": "https://opendata.adsb.fi/api",
                "point": "/v3/lat/{lat}/lon/{lon}/dist/{radius}",
                "hex": "/v2/hex/{ids}", "callsign": "/v2/callsign/{ids}", "mil": "/v2/mil", "sqk": "/v2/sqk/{code}",
                "rate_max": 30},
}
MIL_LIST_S = 600  # a feed's list of military aircraft (PROVIDERS "mil") is read this often
# Is the squawk search alive? An empty answer is what a quiet sky and a broken filter both look like, so a code that is
# always in the air is asked for this often (s). 3 Nov 2026: 95-102 aircraft on 2000 from both feeds.
SQUAWK_LIVE_S, SQUAWK_LIVE_CODE = 600, "2000"
SQUAWK_RETRY_S = 20  # a code no feed answered for is asked for again this soon, not after --squawk-interval
# Callsign -> route and airport positions: Virtual Radar Server standing data (CC0, crowd-sourced;
# adsb.lol's own route API now redirects to it). Per-airline CSV files, fetched on first use and
# kept in memory only. A local checkout of the repository can be used instead (--standing-data).
STANDING_DATA = "https://raw.githubusercontent.com/vradarserver/standing-data/main"
# The last ~10-20 min of one aircraft's reports (readsb trace: every change, sub-second in a dive), on
# another host than the API: answered 12 of 12 quick requests from a home IP on 10 Oct 2026 while
# api.adsb.lol allowed ~3.5 req/min. Rows: [dt, lat, lon, alt|"ground", gs, track, flags, vrate,
# {details}|None, source, geometric alt, ...]; flags 1 stale position, 8 alt is GPS altitude.
TRACE_RECENT = "https://adsb.lol/data/traces/{xx}/trace_recent_{hex}.json"
TRACE_REFUSED_S, TRACE_REFUSED_MAX_S = 1800, 6 * 3600  # pause after HTTP 401/403 on a trace or a provider, doubling
ROUTE_TTL = 6 * 3600
RELAY_URL = "https://flight-watch-relay.yuvharpaz.workers.dev"  # tools/cors_worker.js (Cloudflare)
VIEWER_URL = "https://yuval-harpaz.github.io/flight-watch/flight_map.html"  # docs/ on GitHub Pages
ROUTE_FILES_PER_CYCLE = 3  # new standing-data files per poll (a cold start needs ~60)
FLYDATA_URL = "https://data.gov.il/api/3/action/datastore_search"
FLYDATA_RESOURCE = "e83f763b-b7d7-479e-b172-ae981ddc6de5"  # Ben Gurion flight board
# the board columns we use: operator, flight number, scheduled / updated time, arrival or departure,
# other airport code and name, status (asking for these only halves the download)
FLYDATA_FIELDS = "CHOPER,CHFLTN,CHSTOL,CHPTOL,CHAORD,CHLOC1,CHLOC1D,CHRMINE"
# a local checkout used instead of STANDING_DATA when present (git clone, then git pull daily)
LOCAL_STANDING_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "standing-data")

# IATA airline code -> ICAO callsign prefix, for carriers commonly seen at TLV.
# Extend with --airline-map file.json ({"XX": "XXX"}).
AIRLINE_ICAO = {
    "LY": "ELY", "6H": "ISR", "IZ": "AIZ", "5C": "ICL", "W6": "WZZ", "W4": "WMT",
    "W9": "WUK", "U2": "EZY", "EC": "EJU", "DS": "EZS", "FR": "RYR", "LH": "DLH",
    "LX": "SWR", "OS": "AUA", "SN": "BEL", "AF": "AFR", "KL": "KLM", "BA": "BAW",
    "IB": "IBE", "UX": "AEA", "VY": "VLG", "AZ": "ITY", "LO": "LOT", "TP": "TAP",
    "UA": "UAL", "DL": "DAL", "AA": "AAL", "AC": "ACA", "TK": "THY", "PC": "PGT",
    "A3": "AEE", "OA": "OAL", "CY": "CYP", "FZ": "FDB", "EK": "UAE", "EY": "ETD",
    "GF": "GFA", "J2": "AHY", "ET": "ETH", "AI": "AIC", "6E": "IGO", "HU": "CHH",
    "CA": "CCA", "RO": "ROT", "FB": "LZB", "OU": "CTN", "JU": "ASL", "9U": "MLD",
    "PS": "AUI", "B2": "BRU", "HY": "UZB", "KC": "KZR", "BT": "BTI", "EW": "EWG",
    "HV": "TRA", "TO": "TVF", "LS": "EXS", "XQ": "SXS", "BY": "TOM", "QS": "TVS",
    "MS": "MSR", "RJ": "RJA", "SU": "AFL", "4Y": "OCN", "EN": "DLA", "XC": "CAI",
    "AM": "AMX", "AR": "ARG", "MU": "CES", "QF": "QFA", "SK": "SAS", "TG": "THA",
    "UL": "ALK", "VN": "HVN", "VS": "VIR", "DE": "CFG", "BZ": "BBG", "5F": "FIA",
    "GQ": "SEH", "WZ": "RWZ",
}

ICAO_TO_IATA = {v: k for k, v in AIRLINE_ICAO.items()}

EMERGENCY_SQUAWKS = {"7500": "HIJACK", "7600": "RADIO FAILURE", "7700": "GENERAL EMERGENCY"}
AIRPORT_TRAFFIC = {"ARR", "DEP", "VIA", "ARR?", "DEP?"}
CONFIRMED = {"ARR", "DEP", "VIA"}
# ADS-B emitter categories never followed on a guess: light, rotorcraft, glider, balloon,
# parachutist, ultralight, UAV
LIGHT_CATEGORIES = {"A1", "A7", "B1", "B2", "B3", "B4", "B6"}
PRIORITY = {"EMERGENCY": 5, "LOST_CONTACT": 5, "DIVERSION": 5, "TOWARD_ISRAEL": 5, "OFF_COURSE": 5,
            "RETURNED": 4, "TURNING_BACK": 4, "VERTICAL_RATE": 4, "SHARP_TURN": 4,
            "COURSE_CHANGE": 4, "HOLDING": 4, "POSITION_JUMP": 3, "GPS_SPOOFING": 3, "MASS_SILENCE": 3,
            "GPS_DEGRADED": 3, "SKYDIVE_PATTERN": 5, "ALTITUDE_WOBBLE": 5, "EARLY_DESCENT": 5, "ABORTED_LANDING": 4,
            "CONTACT_RESTORED": 2, "MEDICAL_FLIGHT": 3, "SQUAWK_CLEARED": 2}
# kinds that describe abnormal flying; two different ones on one flight within --hot-minutes
# are reported as a pattern (priority 5)
ANOMALIES = {"EMERGENCY", "LOST_CONTACT", "DIVERSION", "TOWARD_ISRAEL", "OFF_COURSE", "TURNING_BACK",
             "VERTICAL_RATE", "SHARP_TURN", "COURSE_CHANGE", "HOLDING", "POSITION_JUMP",
             "SKYDIVE_PATTERN", "ALTITUDE_WOBBLE", "EARLY_DESCENT"}

# Airports in and around the watch area: terminal areas (normal turns, steep-but-normal climbs),
# "probably landing there" for aircraft going silent low nearby. IATA -> (lat, lon, Israeli)
REGION_AIRPORTS = {
    "TLV": (32.0114, 34.8867, True), "HFA": (32.8094, 35.0431, True), "ETM": (29.7236, 35.0114, True),
    "VDA": (29.9403, 34.9358, True), "AMM": (31.7226, 35.9932, False), "ADJ": (31.9727, 35.9916, False),
    "AQJ": (29.6116, 35.0181, False), "BEY": (33.8209, 35.4884, False), "DAM": (33.4115, 36.5156, False),
    "LCA": (34.8751, 33.6249, False), "PFO": (34.7180, 32.4857, False), "ECN": (35.1547, 33.4961, False),
    "AAC": (31.0733, 33.8358, False), "CAI": (30.1219, 31.4056, False), "SSH": (27.9773, 34.3950, False),
    "TCP": (29.5878, 34.7781, False), "TUU": (28.3654, 36.6189, False), "ULH": (26.4834, 38.1171, False),
    "AJF": (29.7851, 40.1000, False), "MED": (24.5534, 39.7051, False), "ALP": (36.1807, 37.2244, False),
    "LTK": (35.4011, 35.9487, False), "AYT": (36.8987, 30.8005, False), "ADA": (36.9822, 35.2804, False),
}
# a departure that climbed this high and landed back home is RETURNED however close it stayed
RETURN_MIN_ALT = 10000
# ALTITUDE_WOBBLE: an airliner's altitude up and down WOBBLE_TURNS times (each leg >= WOBBLE_FT) within
# WOBBLE_S, below WOBBLE_MAX_ALT, its own vertical rate swinging both ways by >= WOBBLE_RATE (a lone bad
# altitude is two reversals, with a steady rate). The 737 MAX crashes: JT610 (29 Oct 2018) 5-6 reversals
# for 8 min, ET302 (10 Mar 2019) 4 before its data ended; FZ1073 (30 Sep 2026) 4. No other large aircraft
# of the incident fixtures (619; ADS-B Exchange traces) reached 3, sampled every 10 s or from the trace.
# A spread of the altitude's second difference ranked single glitches first (an A20N at FL380).
# WOBBLE_RATE 500 until 5 Nov 2026: ET404 levelling off at 10,000 ft, 150 ft up and down at +-640 ft/min. FZ1073 reached
# -768 / +832 (the lowest of the real ones). WOBBLE_FT cannot rise: ET302 reaches 3 only at 150 ft.
WOBBLE_TURNS, WOBBLE_FT, WOBBLE_S, WOBBLE_MAX_ALT, WOBBLE_RATE = 3, 150, 180, 25000, 700
# EARLY_DESCENT: an airliner descending EARLY_DROP ft below the height it climbed to (held on two
# reports) within EARLY_MIN minutes of take-off. AS1282 (door plug, 6 Jan 2024) turned down at 16,300 ft
# 7 min after take-off at ~2,000 ft/min, neither steep nor fast; the first descent of the other 184
# large-aircraft take-offs in the fixtures came later (a 400 ft step by an E75L at 9.6 min).
EARLY_DROP, EARLY_MIN = 1000, 10
# A track heard again after MISSED_LANDING_S having moved less than MISSED_LANDING_KT on average landed
# in between: 18 Oct 2026, ELY353 (TLV -> MUC) unheard 100 min, then 70 nm on climbing out of Munich, and
# HYS236 (TLV -> OTP) unheard 3.7 h, then 145 nm on, back toward TLV: both "TLV departure heading back".
MISSED_LANDING_S, MISSED_LANDING_KT = 2400, 150
# A DIVERSION's words when nothing else was wrong (landing_words): these kinds say nothing about the flight itself
NOT_TROUBLE = {"LOST_CONTACT", "CONTACT_RESTORED", "POSITION_JUMP", "GPS_DEGRADED", "GPS_SPOOFING", "MASS_SILENCE", "DIVERSION"}
FLEW_BACK_NM = 50  # ... nor had it flown back this far toward where it came from
LANDED_LOW_ALT = 5000  # ... or last heard descending below this near its own destination (was_landing)
AMM_LOCAL_NM, AMM_LOCAL_S = 40, 1200  # around_amman: within 40 nm of Amman for 20 min
HOLDING_LOCAL_ALT = 10000  # circling lower with no route is training, not holding (check_holding)
TURN_LOOP_S = 360  # within TURN_LOOP_NM of its own destination a reversal's new track must hold this long before it is
#                    reported: a holding pattern's outbound leg holds its track for minutes, then turns back (6 Dec 2026:
#                    18 course reversals on Telegram, mostly TLV arrivals 40-90 nm NW onto a hold's outbound leg, reported
#                    after 120 s, most with an OFF_COURSE beside them; LX252 flew ~5 min outbound at FL230, 89 nm out).
#                    Not elsewhere: AA77, UA93, QX2059 would turn back 4 min later
TURN_LOOP_NM = 150
HOLDING_LANDING_ALT = 3000  # circling that reaches its period descending below this is a landing approach
# airlines that fly scheduled flights only, many on numbers the route data lacks and off the TLV board (Haifa's own):
# their low circling with no route is holding, not training (HFA762, 6 Dec 2026)
SCHEDULED_ONLY = {"HFA"}
# Restarts (the 03:00 UTC one, the dashboard's) keep each aircraft's leg in --state: KL463 climbing out of its stop at
# Bucharest was a "course reversal" (its take-off unseen), BZ131 landing at Rome, its origin, a DIVERSION (where it came
# from unseen), both after the restart of 24 Oct 2026 21:45 IDT
STATE_FIELDS = ("callsign", "reg", "actype", "category", "military", "last_msg", "followed", "follow_why", "was_airborne",
                "max_dist", "max_alt", "alerted", "squawk", "status_at", "status_seen", "hot_until", "israeli", "route_dir",
                "leg_start", "amm_dep", "region_dep", "takeoff", "left_at", "takeoff_pos", "climb_peak",
                "flown_cs", "elsewhere_at", "feed", "left_home", "rose_home", "orig_first", "orig_max", "orig_left", "came_from", "sent",
                "stop_wait", "prev_from")
TG_RETRY_S = 3  # a Telegram message that failed to connect is sent once more after this
LEG_OVER_S = 1800  # a board departure heard far away this long after it should have landed: another leg (leg_over)
OWN_TURN_NM = 50  # below FL250 a reversal this near the flight's own far origin / destination is routing (routine_turn_place)
AWAY_CLIMB_NM = 300  # our departure first heard climbing (below FL250) farther than this: another leg on its callsign
TAKEOFF_POS_NM = 40  # on the ground, then airborne this near after a gap of any length: took off there (takeoff_pos)
STATE_MAX_AGE_S = 3 * 3600  # aircraft heard longer ago are not kept
STATE_SAVE_S = 600          # also written this often while running (a crash keeps the state of a few minutes ago)
STATUS_HOLD_S = 20  # an ADS-B emergency status is alerted (lifeguard: MEDICAL_FLIGHT) when on reports this far apart
STATUS_NOTE_S = 6 * 3600  # ... and a lone report noted, with its time, on the flight's other alerts this long after
STATUS_NAMES = {"general": "emergency", "lifeguard": "medical", "minfuel": "minimum fuel", "nordo": "radio failure",
                "unlawful": "unlawful interference", "downed": "downed aircraft"}
TAG_DETOUR = 1.25  # a board tag stop counts when on the way: origin -> stop -> TLV at most this x the straight line
TAG_STOP_TOL = 30  # deg: an arrival heading for the route data's tag stop (tag_stop_ahead) is not OFF_COURSE
STOP_KT, STOP_TURN_S = 420, 1200  # an arrival's time from a stop on its way: block speed, and on the ground there
STOP_APPROACH_ALT, STOP_APPROACH_NM = 10000, 30  # below this, this near an airfield: on approach to a stop (approaching_stop)
STOP_DESCENT_ALT = 25000  # descending below this near an airfield (STOP_APPROACH_NM), in time: its arrival to a stop too
DEST_TURN_TOL, DEST_TURN_GAIN = 35, 30  # a board departure's reversal to within this of its destination, this much nearer it
APPROACH_NM, APPROACH_ALT = 20, 15000  # a descent here, into its own destination, is judged by its altitude history
STOP_FRESH_S = 300  # "still at its stop" needs a report this recent (s): ground coverage is thin
# A departure that has flown this share of the way and is this near its destination is not TURNING_BACK (check_destination):
# ENT369 (SP-ENG, TLV -> KTW) holding at FL240 ~67 nm E of Katowice, its inbound leg "heading back to TLV, 1,248 nm out
# and closing" (12 Nov 2026)
NEAR_DEST_SHARE, NEAR_DEST_NM = 0.9, 100
DIVERTED_NM = 30  # a departure on the ground this far from its destination landed elsewhere (check_landing)
BLIND_S = 180  # no answered local poll for this long after an aircraft's last report: we did not see it go
TAKEOFF_MAX_GAP_S, TAKEOFF_MAX_ALT = 180, 10000  # a take-off is seen: ground, then airborne within 3 min, low
# conditions that last while a flight keeps flying the same way: repeated every --repeat-minutes, not
# every --cooldown (6 Oct 2026: one tanker over Israel for 75 min gave 15 TOWARD_ISRAEL alerts)
PERSISTING = {"TOWARD_ISRAEL", "OFF_COURSE", "TURNING_BACK"}
TURN_KINDS = {"COURSE_CHANGE", "SHARP_TURN"}
# What is sent, by class of flight (Monitor.flight_class, checked in Monitor.alert): every check runs for every flight, and
# what is not sent is logged. A class not listed gets everything. 3 Nov 2026, the owner: no military nor private flights
# "unless for some extreme circumstances". FALL: a fall at --vrate or faster, or contact lost during one.
EXTREME = {"EMERGENCY", "MEDICAL_FLIGHT", "FALL", "SQUAWK_CLEARED"}  # (the last: the reply to an EMERGENCY sent)
PUBLISH = {"military": EXTREME, "private": EXTREME}
# ... and no VERTICAL_RATE fall on such a flight whose altitude stepped up this much within a minute in the last
# ALT_JUMP_SPAN_S (Track.alt_jump_up): bad altitude data. BEDLM21 (military B703, MLAT) orbiting at 23,600 ft read
# 54,500 ft, then "-27,447 ft/min at 1,100 ft" 12 min later and 23,600 again 90 s after: a FALL on Telegram (9 Nov 2026)
ALT_JUMP_UP_FT, ALT_JUMP_SPAN_S = 10000, 1800
# ... and one VERTICAL_RATE fall in this long on such a flight, whatever its severity (CHLE1B, CHLE1D: Jordanian PC21
# trainers at -16,000 to -18,800 ft/min in aerobatics, 18 Oct and 2 Nov 2026). Its lost contact while falling still goes.
QUIET_FALL_S = 7200
STATUS_ONCE_S = 7200  # an ADS-B status alert: not again on this flight (Monitor.check_emergency)
STATUS_CONSPICUITY_SQ = "1000"  # a status other than lifeguard held at this squawk (Europe's Mode S code) is only noted
# An emergency squawk back to a normal code this soon (s, from our first report of it to our first of the normal code,
# held STATUS_HOLD_S): SQUAWK_CLEARED, a reply to its EMERGENCY (Monitor.squawk_back). BDK27 (5 Nov 2026) squawked 7700,
# then 7600, then 2245 within ~1-2 min. None of 259 AeroSignals cases went back within 2 min (trace squawk marks: shortest
# 121 s), while ATC gave AAL383, SWA139 and IGO74F codes of their own after 4-8 min, before they diverted / returned.
SQUAWK_BRIEF_S = 90
# GPS spoofing (Monitor.spoofed): an aircraft reported motionless at altitude is spoofed unless it
# climbs / descends at least this fast (a stall or spin falls 10,000+ ft/min) - then it is checked.
SPOOF_MAX_RATE = 6000
# alerts that rest on GPS positions / velocities: logged under a spoofing episode, not alerted
SPOOF_KINDS = {"POSITION_JUMP", "COURSE_CHANGE", "SHARP_TURN", "OFF_COURSE", "TURNING_BACK",
               "TOWARD_ISRAEL", "LOST_CONTACT", "HOLDING", "SKYDIVE_PATTERN", "ABORTED_LANDING"}
# ABORTED_LANDING (Monitor.check_aborted_landing): a go-around from very near the ground. It comes down to
# ABORT_AGL ft above an airfield's listed height (pressure altitude corrected by its GPS altitude when it has one), or
# touches at speed, within ABORT_NM of the field, having lost ABORT_DESCENT ft in the ABORT_BEFORE_S before, then climbs
# ABORT_CLIMB ft within ABORT_WINDOW_S without stopping. Not an anomaly: no hot flight, its circuit's turns are normal.
ABORT_AGL = 300
ABORT_FLOOR = -600       # far below the listed field: a level-off, not this field (CKS704 at 4,000 ft "at" LLJR)
ABORT_NM = 3.0
ABORT_DESCENT = 500
ABORT_CLIMB = 800
ABORT_BEFORE_S = 150
ABORT_WINDOW_S = 300
ABORT_MAX_GAP_S = 90     # a longer gap may hide a landing and a new take-off
ABORT_TOUCH_S = 90       # longer on the ground, or slower than ABORT_TOUCH_KT, is a landing
ABORT_TOUCH_KT = 60
ABORT_MAX_ALT = 15000    # nothing to look at above this
# Skydiving lift (Monitor.check_skydive): a jump run - slow (<= SKYDIVE_RUN_KT) at height for a
# while - then a steep descent. 4XDAN (P750) over the Dead Sea, 10 Oct 2026: climb to ~12,000 ft
# every 20-40 min, ~50 kt while jumpers exit, then -5,600 ft/min at 150 kt out of coverage.
SKYDIVE_RUN_KT, SKYDIVE_RUN_ALT, SKYDIVE_DESCENT = 80, 6000, 3000
# a jump-plane type (JUMP_PLANES) may run in faster: 4XDAN, 17 Oct 2026, 87-104 kt at ~11,900 ft (one report
# at 74), then -4,800 ft/min - its first lift went out as a plain steep descent and lost contact
SKYDIVE_RUN_KT_JUMP_PLANE = 110
# Telegram gets one GPS_SPOOFING start in this long (s) and no GPS_DEGRADED (--telegram-skip): on
# 16 Oct 2026 a NIC-0 episode near Amman went out twice (start, end) with nothing to see on the map
TG_SPOOF_S = 6 * 3600
# AeroSignals (Bluesky bot spotterintel.bsky.social, since 11 Apr 2026) posts each 7700 / 7600 / 7500 a few minutes
# after it starts; read as a second source so a squawk our polls missed is not lost (OS82 TLV -> VIE squawked 7700
# on 18 Oct 2026 while adsb.lol refused nearly every poll; nothing alerted). Posts of a flight to / from Israel.
AEROSIGNALS = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
AEROSIGNALS_ACTOR = "spotterintel.bsky.social"
AERO_MAX_AGE_S = 3 * 3600  # older posts (after a restart or an outage) are not announced
AERO_FIND_S = 600          # look this long for the aircraft in the feeds, then announce the post without it
# Squawk Alert (the bot of x.com/Squawk_Alert) on Mastodon: every 7700 / 7600 / 7500 it hears, ~15-20 a day, with the ICAO hex
SQUAWKALERT = "https://mstdn.social/api/v1/accounts/109592083124171009/statuses"  # @SquawkAlert@mstdn.social
SQUAWKALERT_PAGE = "https://mstdn.social/@SquawkAlert"
ISRAEL_IATA = {"TLV", "HFA", "ETM", "VDA", "SDV", "EIL"}
# Telegram follow-up of a flight's messages (Monitor.telegram_followups): when it lands, else this long after its
# last message - for a flight with several messages, or an emergency / diversion / return
# A flight's update waits for its end: on the ground, silent this long (s; coverage gaps at cruise last 20-40 min), or
# TG_FOLLOWUP_MAX_S after its last message (3 Nov 2026, the owner: no "flying at FL389" with a partial map).
TG_FOLLOWUP_S, TG_FOLLOWUP_MAX_S = 45 * 60, 16 * 3600
FOLLOWUP_KINDS = {"EMERGENCY", "DIVERSION", "RETURNED", "SKYDIVE_PATTERN", "ABORTED_LANDING"}
# common jump aircraft (ICAO type -> model, for the alert text)
JUMP_PLANES = {
    "P750": "PAC 750XL", "C208": "Cessna 208 Caravan", "PC6P": "Pilatus PC-6 Porter",
    "PC6T": "Pilatus PC-6 Turbo Porter", "DHC6": "DHC-6 Twin Otter", "DHC2": "DHC-2 Beaver",
    "DHC3": "DHC-3 Otter", "SC7": "Shorts Skyvan", "L410": "Let L-410", "AN2": "Antonov An-2",
    "AN28": "Antonov An-28", "C212": "CASA C-212", "KODI": "Kodiak 100", "BE99": "Beech 99",
    "C182": "Cessna 182", "C206": "Cessna 206", "C210": "Cessna 210", "GA8": "GippsAero Airvan",
}
# emitter categories of large aircraft (A3 large, A4 B757-class, A5 heavy) and airliner type codes:
# such an aircraft flying a jump run is not skydiving (slow flight near the stall at height)
LARGE_CATEGORIES = {"A3", "A4", "A5"}
# (Embraer airliners only: E135 / E145 / E170 ... E195, E75L / E75S, E2s. "E[0-9]{2}[05LS]" also took the business jets
# E35L (Legacy 600 / 650), E545 / E550 (Legacy 450 / 500): H5763, VistaJet's D-AAHO, was "airliner" and its approach turn
# at Malta went out as a course reversal, 6 Nov 2026)
LARGE_TYPES = re.compile(r"A[0-9]{2}[0-9K]|A[23][0-9]N|B7[0-9][0-9A-Z]|B[37][0-9X]M|BCS[13]|E1[2-9][05]|E7[05][LS]|"
                         r"E2[0-9]{2}|CRJ[0-9X]|AT[47][0-9]|DH8[A-D]|MD[0-9]{2}")
# Rough outline of Israeli-controlled airspace over land (incl. West Bank, Golan), lat/lon.
# Israeli airlines (ICAO): El Al, Israir, Arkia, CAL Cargo, Sun d'Or, Challenge Airlines IL, Air Haifa
ISRAELI_AIRLINES = {"ELY", "ISR", "AIZ", "ICL", "ERO", "CHG", "HFA"}
# Cargo airlines (ICAO) seen at TLV or common in the region. Their route data is wrong again and again (MFX673-676 all
# listed for Tashkent, flying to Dubai, Ostrava and Tashkent; FDX4393 listed for Cologne at CDG; DHL's BCS995 listed for
# Brussels at Leipzig): off the board, route data only, a departure's DIVERSION is only logged (Monitor.diversion; the
# owner, 25 Nov 2026)
CARGO_AIRLINES = {"FDX", "UPS", "MFX", "BCS", "DHK", "DHX", "DAE", "GEC", "BOX", "CLX", "CKS", "ABW", "TAY", "ICL", "CHG",
                  "MPH", "GTI", "ABX", "ATN", "NCA", "CAO", "CKK", "SQC", "CLU", "AZG", "RCF", "CTJ", "TPA", "QAC", "SWN",
                  "EIA", "WGN", "NPT", "MSX", "FCX", "TUA", "UPA"}
ISRAELI_CODES = {c for c, v in REGION_AIRPORTS.items() if v[2]} | {"LLBG", "LLHA", "LLER", "LLOV"}
# A changed callsign is taken up after it has been sent this long (s): adsb.lol gave 4X-ABG the
# callsign of its sister 4X-ABF for 55 s and of another for 100 s (12 Oct 2026, see new_callsign)
CALLSIGN_HOLD = 120
SMALL_MAX_KT = 600   # faster over the ground than a bizjet / light aircraft flies: a bad speed (check_sharp_turn)
# Business jets by type (their wake category may be A3, "large"): faster than this over the ground is a bad speed for the
# bank too. 679 (military GLF5) "343 -> 305 deg in 28 s at 599 kt (~37 deg bank)" at FL370 15 nm W of TLV, 28 Oct 2026;
# a GLF5 cruises at ~510 kt TAS (the owner's choice, 29 Oct 2026: by type, not size)
BIZJET_TYPES = re.compile(r"GLF[2-6]|GA[5-8]C|GLEX|GL[5-8]T|CL[36]0|CL35|H25[ABC]|HA4T|FA[5-8]X|F900|F2TH|FA50|"
                          r"C25[ABCM]|C5[0-6][0-9X]|C680|C68A|C700|C750|LJ[2-7][0-9]|E5[05]P|E35L|E545|E550|G150|G280|"
                          r"GALX|ASTR|PRM1")
BIZJET_MAX_KT = 560
# Turboprop airliners (ATR, Dash 8) cruise at ~250-300 kt TAS; faster than this over the ground is a bad speed for the bank.
# HFA951 (4X-IHB, AT76) "291 -> 336 deg in 29 s at 620 kt (~41 deg bank)" at 7,725 ft in GPS jamming / spoofing, 11 Nov 2026
TURBOPROP_TYPES = re.compile(r"AT[4-7][0-9]|DH8[A-D]|SF34|SB20|D328|J328|AT[4-7]T|F50|JS41|BE20|B350|PC12")
TURBOPROP_MAX_KT = 450
# A SHARP_TURN waits this long (s, data time) for a report back on its old course where it would have been without
# the turn - a velocity / position glitch (settle_turn); sent when a trusted report after it is not, or nothing is
# heard for TURN_HOLD_MAX_S
TURN_HOLD_S = 40
TURN_HOLD_MAX_S = 120
CLIMB_OUT_S = 20 * 60  # an arrival on its way to its own origin, this soon after take-off: in its departure routing
# The aircraft of our departure, landed at its destination, is often the board's next arrival from there, on a callsign
# the board's number does not give (Monitor.watch_rotation). EY599 AUH -> TLV flew as ETD3QF (A6-AEB, which had flown
# EY608 TLV -> AUH), turned back twice far out and returned to Abu Dhabi, unseen: never searched (24 Nov 2026).
ROTATION_WATCH_S = 12 * 3600  # asked for by hex this long after landing there (data time)
ROTATION_ASK_S = 60           # every (s, monotonic)
ROTATION_TOL = 45             # heading within this of the way to our airport, airborne above ROTATION_MIN_ALT
ROTATION_MIN_ALT = 3000
ROTATION_ETA_S = 3 * 3600     # its arrival at ROTATION_KT within this of the board row's time
ROTATION_KT = 450
# A rotation match (rotation_match) is a guess until the aircraft comes within --radius of our airport, and only then
# learned; a match on a learned callsign is re-checked the same way (Monitor.check_guess). Either is dropped, with no
# alert, once origin -> aircraft -> our airport is longer than this x the straight line, or the board's own callsign is
# found on another aircraft. A6-BLT flew ETD75C TLV -> AUH, then ETD90Y AUH -> MUC (no route data), heading 319 deg with
# TLV at 298: taken for EY609, learned at once, 4 OFF_COURSE and a DIVERSION at Munich on Telegram, while discovery no
# longer searched the real ETD609 (27 Nov 2026). Out of Mosul it was at 1.24, at the first OFF_COURSE 1.58. On a detour
# route the ratio at any point is at most the route's own: a route within 1.25 x the straight line is never dropped.
ROTATION_DETOUR = 1.25
# Learned at our airport too (Monitor.learn_at_home): an arrival heard on a callsign the board does not give, landing within
# LEARN_TOL_S of the board's one landed arrival of its airline then, the only one of that airline: on two days, learned.
LEARN_TOL_S = 10 * 60
LEARN_WAIT_S = 25 * 60  # after the board's landing time: the board (refreshed every 10 min) and our landings around it are in
LEARNED_KEEP_S = 14 * 24 * 3600  # a board flight's learned callsign (Schedule.learned) kept this long since it last flew it
# no aircraft rolls on the ground faster (kt): AIZ282 "on the ground" at 575 kt, 11 Oct 2026
GROUND_MAX_KT = 250
ROLLOUT_KT = 100  # a large aircraft slower than this over the ground is on the ground (silent-low DIVERSION)
# a landing elsewhere is at an airport: at most this far (nm) from one of the standing data
LANDING_AIRPORT_NM = 5
# Silent this close to an airport of the local checkout and this low above its height: named as where it is probably landing
# (BZ217 BUD -> TLV, 8 Nov 2026, last heard at -500 ft pressure altitude 1 nm from Thessaloniki: "Probably landing elsewhere")
SILENT_AT_NM, SILENT_AT_FT = 3, 1000
# a landing or a silence this close (nm) to a confirmed spoofing point says nothing about the aircraft
SPOOF_PLACE_NM = 30
# TOWARD_ISRAEL does not count the southern tip: airways pass Taba / Aqaba a few km from Eilat and
# a straight line from them clips it (5 alerts on 11-12 Oct 2026, none entered). 50 km, the owner's choice
# (25 km first: NMA445, Jordan -> Sinai, pointed 14-27 nm north of Eilat and still alerted).
EILAT, EILAT_ALLOW_NM = (29.5577, 34.9519), 27
ISRAEL = [(33.09, 35.10), (33.28, 35.58), (33.33, 35.82), (32.70, 35.87), (32.30, 35.57), (31.50, 35.48),
          (30.90, 35.40), (29.55, 34.98), (29.50, 34.90), (30.88, 34.40), (31.22, 34.25), (31.60, 34.48),
          (32.10, 34.77), (32.83, 34.95)]


# --------------------------------------------------------------------------- helpers
def haversine_nm(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 3440.065 * math.asin(math.sqrt(a))


def heading_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


def bearing(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    return math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                   math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) % 360


def destination(lat, lon, track, nm) -> tuple[float, float]:
    """Point `nm` nautical miles from lat/lon along `track` (great circle)."""
    d, b = nm / 3440.065, math.radians(track)
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), math.degrees(l2)


def in_polygon(lat, lon, poly) -> bool:
    inside = False
    for i in range(len(poly)):
        (y1, x1), (y2, x2) = poly[i], poly[i - 1]
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def minutes_to(poly, lat, lon, track, gs, horizon_min, inside=None) -> float | None:
    """Minutes until the current track enters `poly` (0 = inside), None if not within the horizon.
    `inside(lat, lon)` replaces the plain polygon test."""
    inside = inside or (lambda la, lo: in_polygon(la, lo, poly))
    if inside(lat, lon):
        return 0.0
    if not gs or track is None:
        return None
    steps = max(1, int(horizon_min * 2))  # check every 30 s of flight
    for k in range(1, steps + 1):
        m = horizon_min * k / steps
        if inside(*destination(lat, lon, track, gs * m / 60)):
            return m
    return None


def over_israel(lat, lon) -> bool:
    """Inside the rough outline, the surroundings of Eilat left out (see EILAT)."""
    return in_polygon(lat, lon, ISRAEL) and haversine_nm(lat, lon, *EILAT) > EILAT_ALLOW_NM


def code_version() -> str:
    """The code a run started with, for the log (the nightly review tells which alerts came after a fix): the git
    commit, "+changes" when flight_watch.py differs from it, and the file's own sha256 (8 hex)."""
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.abspath(__file__), "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()[:8]
    try:
        run = lambda *c: subprocess.run(["git", *c], cwd=here, capture_output=True, text=True, timeout=5).stdout.strip()
        commit = run("rev-parse", "--short", "HEAD") or "?"
        changed = "+changes" if run("status", "--porcelain", "--", "flight_watch.py") else ""
    except (OSError, subprocess.SubprocessError):
        commit, changed = "?", ""
    return f"{commit}{changed} (flight_watch.py {sha})"


def nearest_airport(lat, lon, israeli: bool | None = None, exclude=()) -> tuple[str | None, float]:
    best = (None, 1e9)
    for code, (alat, alon, isr) in REGION_AIRPORTS.items():
        if code in exclude or (israeli is not None and isr != israeli):
            continue
        d = haversine_nm(lat, lon, alat, alon)
        if d < best[1]:
            best = (code, d)
    return best


def path_angle(vrate: float, gs: float) -> float:
    """Climb (+) / descent (-) angle in degrees from ft/min and knots."""
    return math.degrees(math.atan2(vrate, gs * 101.27))


class TurnZones:
    """Grid cells where many aircraft routinely turn onto a given heading (tools/learn_turn_zones.py)."""

    def __init__(self, path: str | None, tolerance: float = 20):
        self.cells: dict[tuple, list[int]] = {}
        self.size, self.tol = 0.5, tolerance
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            log.warning("turn zones not loaded (%s) - every large course change will alert", e)
            return
        self.size = data.get("cell", 0.5)
        for z in data.get("zones", []):
            key = (math.floor(z["lat"] / self.size), math.floor(z["lon"] / self.size))
            self.cells.setdefault(key, []).append(z["out"])
        log.info("turn zones: %d learned headings in %d cells", sum(map(len, self.cells.values())),
                 len(self.cells))

    def expected(self, lat, lon, track) -> bool:
        """A turn ending on `track` here is routine (route corner / detour)."""
        if track is None:
            return False
        i, j = math.floor(lat / self.size), math.floor(lon / self.size)
        return any(heading_diff(track, out) <= self.tol
                   for di in (-1, 0, 1) for dj in (-1, 0, 1) for out in self.cells.get((i + di, j + dj), ()))


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def airline_like(t: "Track") -> bool:
    """Airline-style callsign (ELY315, WZZ5TL) rather than local GA (4XHSC, light aircraft)."""
    if t.category in LIGHT_CATEGORIES:
        return False
    cs = (t.callsign or "").upper()
    return (re.fullmatch(r"[A-Z]{3}\d[0-9A-Z]{0,3}", cs) is not None
            and cs != t.reg.replace("-", "").upper())


def reversals(alts: list, h: float) -> int:
    """Changes of direction in a series, each leg at least h (smaller wiggles ignored)."""
    n, ext, d = 0, alts[0], 0
    for x in alts[1:]:
        if d == 0:
            d, ext = (1, x) if x >= ext + h else (-1, x) if x <= ext - h else (0, ext)
        elif (x - ext) * d > 0:
            ext = x  # further the same way
        elif abs(x - ext) >= h:
            d, ext, n = -d, x, n + 1
    return n


def iata_flight(callsign: str) -> str | None:
    """Callsign -> IATA flight number where the airline is known, e.g. FDB1073 -> FZ1073."""
    m = re.fullmatch(r"([A-Z]{3})0*(\d{1,4})", callsign or "")
    return ICAO_TO_IATA[m.group(1)] + m.group(2) if m and m.group(1) in ICAO_TO_IATA else None


def aero_case(text: str) -> dict | None:
    """An AeroSignals squawk post's fields, or None for its other posts (outcomes, deliveries, news):

        Austrian Airlines flight squawks 7700.          (headline: varies)
        Austrian Airlines OS82 | A320
        Tel-aviv (TLV) → Vienna (VIE)
        Squawked 7700. Monitoring.
    (tools/squawk_cases.py parses the same template.)"""
    m = re.search(r"Squawked (7[567]00)", text or "")
    if not m:
        return None
    code = lambda x: (re.search(r"\(([A-Z0-9]{3})\)", x) or [None, None])[1]  # noqa: E731
    c = {"squawk": m.group(1)}
    for line in (x.strip() for x in text.splitlines()[1:] if x.strip()):
        if "|" in line and "airline" not in c:
            who, c["type_name"] = (x.strip() for x in line.split("|", 1))
            fm = re.search(r"\s([A-Z0-9]{2})\s?(\d{1,4}[A-Z]?)$", who)
            if fm:
                c["airline"], c["iata"], c["number"] = who[:fm.start()].strip(), fm.group(1), fm.group(2)
            else:
                c["airline"] = who
        elif "→" in line:
            a, b = line.split("→", 1)
            c.update({"from": code(a), "to": code(b), "from_name": a.strip(), "to_name": b.strip()})
    return c


def squawkalert_case(content: str) -> dict | None:
    """A Squawk Alert post's fields (Mastodon HTML), or None for anything else:

        SK2749 / SAS2749 / E195 (SE-RSR) has squawked 7700. Photo: .. Track (FR24): .. Track (ADSBx): ..?icao=4ACA72
        4XDAV / C172 (4X-DAV) has squawked 7700. ...
    Everything before the type: the flight's names (IATA number, callsign); no route."""
    text = html.unescape(re.sub(r"<[^>]+>", "", content or ""))
    m = re.match(r"\s*(.+?) has squawked (7[567]00)\b", text)
    h = re.search(r"adsbexchange\.com/\?icao=([0-9A-Fa-f]{6})\b", content or "")
    if not (m and h):
        return None
    parts = [x.strip() for x in m.group(1).split(" / ") if x.strip()]
    kind = re.fullmatch(r"(\S+)(?: \((.+)\))?", parts[-1]) if len(parts) > 1 else None
    names = [x for x in parts[:-1] if re.fullmatch(r"[A-Z0-9-]{2,8}", x) and x.strip("0")] if kind else parts
    # an airline flight is named twice, IATA then ICAO (SK2749 / SAS2749); a lone name is a callsign or registration (N79584)
    flight = names[0] if len(names) > 1 and re.fullmatch(r"[A-Z0-9]{2}\d{1,4}[A-Z]?", names[0]) else ""
    return {"squawk": m.group(2), "hex": h.group(1).lower(), "callsigns": [x.replace("-", "") for x in names],
            "type_name": kind.group(1) if kind else "?", "reg": (kind.group(2) or "") if kind else "", "flight": flight,
            "source": "Squawk Alert"}


def same_flight(flight: str, iata: str, number: str) -> bool:
    """Board flight "LY2" / "LY002" is iata "LY" + number "002"?"""
    m = re.fullmatch(r"([A-Z0-9]{2})0*(\d+[A-Z]?)", flight or "")
    return bool(m) and m.group(1) == iata and m.group(2) == number.lstrip("0")


def sent_kind(kind: str, key: str) -> str:
    """How a sent alert is listed (Track.sent: the map's a=, the follow-up, its picture): an emergency squawk with its code,
    EMERGENCY_7700 - BDK27 squawked 7700 and then 7600 (5 Nov 2026), and its update read "emergency 09:23, emergency 09:23"."""
    return f"EMERGENCY_{key.split(':', 1)[1]}" if kind == "EMERGENCY" and key.startswith("EMERGENCY:") else kind


def base_kind(kind: str) -> str:
    """The alert kind of a sent_kind: EMERGENCY_7700 -> EMERGENCY."""
    return re.sub(r"_\d{4}$", "", kind)


def alert_name(kind: str) -> str:
    """A sent_kind in words: "emergency 7700", "radio failure 7600", "course reversal"."""
    m = re.fullmatch(r"EMERGENCY_(\d{4})", kind)
    if m:
        return {"7500": "hijack", "7600": "radio failure"}.get(m.group(1), "emergency") + " " + m.group(1)
    return Announcer.NAMES.get(kind, kind.lower())


def map_alerts(alerts, t: float) -> str:
    """The map link's `a=`: alerts (kind, data time) as KIND~seconds after t, joined by "." (characters a
    URL keeps as they are), e.g. VERTICAL_RATE~-560.EMERGENCY~0. The page draws a marker for each."""
    return ".".join(f"{k}~{round(x - t)}" for k, x in alerts)


def external_links(t: "Track", when: float, viewer: str = "", kind: str = "") -> dict:
    """Links to the flight on existing sites (nothing is stored locally), and to our map page
    (docs/flight_map.html) when `viewer` is its address (`kind`: this alert's, listed in `a=` with the
    flight's earlier ones)."""
    day = time.strftime("%Y-%m-%d", time.gmtime(when))
    links = {}
    if viewer:
        q = {"hex": t.hex}
        if t.sched:  # the page then shows the board's data too
            q.update(f=t.sched.flight, d=t.sched.direction[0])
        q["t"] = int(when)  # the page shows the flight of this moment: live, or its replay once it ended
        shown = sorted([(t.shown_kind(k, x), x) for k, x in t.sent if when - x <= MAP_ALERTS_S], key=lambda a: a[1]) + (
            [(t.shown_kind(kind, when), when)] if kind else [])
        if shown:  # this alert and the flight's earlier ones, drawn on the map
            q["a"] = map_alerts(shown[-MAP_ALERTS:], when)
        links["map"] = viewer + "?" + urlencode(q, safe="~")
    flight = t.sched.flight if t.sched else iata_flight(t.callsign)
    if flight:
        links["fr24_flight"] = f"https://www.flightradar24.com/data/flights/{flight.lower()}"
    if t.reg:
        links["fr24_aircraft"] = f"https://www.flightradar24.com/data/aircraft/{t.reg.lower()}"
    links["live_adsbx"] = f"https://globe.adsbexchange.com/?icao={t.hex}"
    links["live"] = f"https://globe.airplanes.live/?icao={t.hex}"
    # showTrace = that UTC day's whole track; timestamp puts the aircraft where it was at the alert
    at = f"showTrace={day}&timestamp={int(when)}"
    links["replay_adsbx"] = f"https://globe.adsbexchange.com/?icao={t.hex}&{at}"
    links["replay"] = f"https://globe.airplanes.live/?icao={t.hex}&{at}"
    return links


# map links carry the flight's earlier alerts (`a=`): at most this many, of the last 12 h
MAP_ALERTS, MAP_ALERTS_S = 20, 12 * 3600

HIGH, LOW = "high", "low"   # request priority: local poll / everything that can wait


class Throttled(requests.RequestException):
    """Request not sent: the host is cooling down after HTTP 429, or the budget is spent."""


class Budget:
    """Adaptive per-host request budget (token bucket, additive increase / multiplicative decrease).

    The rate creeps up after every success and halves on HTTP 429, so it settles just under
    whatever the host (or a shared cloud IP) tolerates. HIGH requests (the local poll) are only
    held back during a 429 cooldown and may overdraw the bucket; LOW requests (follow, discovery,
    routes) need a spare token and always leave one for the next local poll.
    """

    def __init__(self, rate: float, rate_max: float, burst: float = 4, rate_min: float = 3,
                 clock=time.monotonic, rng=random.random):
        self.rate, self.rate_min, self.rate_max = rate, rate_min, rate_max  # requests/minute
        self.burst, self.tokens = burst, burst
        self.clock, self.rng = clock, rng
        self.t = clock()
        self.cool_until = 0.0
        self.strikes = 0  # consecutive 429s

    def _refill(self) -> None:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.t) * self.rate / 60)
        self.t = now

    def cooling(self) -> float:
        return max(0.0, self.cool_until - self.clock())

    def take(self, priority: str) -> bool:
        self._refill()
        if self.cooling() or (priority == LOW and self.tokens < 2):
            return False
        self.tokens = max(-self.burst, self.tokens - 1)
        return True

    def ok(self) -> None:
        self.strikes = 0
        self.rate = min(self.rate_max, self.rate + 0.5)

    def limited(self) -> float:
        """HTTP 429: halve the rate and cool down with jitter. Returns the cooldown in seconds."""
        self.strikes += 1
        self.rate = max(self.rate_min, self.rate / 2)
        self.tokens = min(self.tokens, 0)
        cool = min(120.0, 10.0 * 2 ** (self.strikes - 1)) * (0.5 + self.rng())
        self.cool_until = self.clock() + cool
        return cool


class Http:
    """requests.Session with a per-host minimum gap and an adaptive per-host Budget."""

    def __init__(self, min_gap: float = 1.1, rate: float = 8, rate_max: float = 60,
                 clock=time.monotonic, rng=random.random):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "flight-watch/0.3"
        self.min_gap, self.last = min_gap, {}
        self.rate, self.rate_max, self.clock, self.rng = rate, rate_max, clock, rng
        self.budgets: dict[str, Budget] = {}

    def budget(self, host: str) -> Budget:
        if host not in self.budgets:
            self.budgets[host] = Budget(self.rate, self.rate_max, clock=self.clock, rng=self.rng)
        return self.budgets[host]

    def _wait(self, host: str) -> None:
        gap = self.clock() - self.last.get(host, -1e9)
        if gap < self.min_gap:
            time.sleep(self.min_gap - gap)
        self.last[host] = self.clock()

    def request(self, method: str, url: str, priority: str = HIGH, timeout: float = 10, **kw):
        host = url.split("/")[2]
        b = self.budget(host)
        if not b.take(priority):
            raise Throttled(f"{host}: " + (f"cooling down {b.cooling():.0f}s after HTTP 429"
                                           if b.cooling() else "request budget spent"))
        self._wait(host)
        r = self.s.request(method, url, timeout=timeout, **kw)
        if r.status_code == 429:
            cool = b.limited()
            log.warning("HTTP 429 from %s - cooling down %.0fs, budget now %.1f req/min",
                        host, cool, b.rate)
        elif r.ok:
            b.ok()
        r.raise_for_status()
        return r

    def get_text(self, url: str, priority: str = HIGH, **kw) -> str:
        r = self.request("GET", url, priority, **kw)
        r.encoding = "utf-8-sig"
        return r.text

    def get_json(self, url: str, priority: str = HIGH, **kw):
        return self.request("GET", url, priority, **kw).json()

    def post(self, url: str, priority: str = HIGH, **kw):
        return self.request("POST", url, priority, timeout=8, **kw)


class StandingData:
    """Routes by callsign and airport positions from VRS standing data, cached per file.

    `source` is the repository's base URL or a local checkout; `preload` (tests, replays) gives
    {"routes": {callsign: "LHBP-LLBG"}, "airports": {icao: [lat, lon]}} and disables fetching."""

    def __init__(self, http: "Http | None", source: str = STANDING_DATA, preload: dict | None = None,
                 ttl: float = 24 * 3600, clock=time.monotonic):
        self.http, self.source, self.ttl, self.clock = http, source.rstrip("/"), ttl, clock
        self.files: dict[str, tuple[float, dict]] = {}
        self.fields: list | None = None  # every airport (lat, lon, ICAO), see all_fields
        self.elev: dict = {}             # ICAO -> height ft, from the same files
        self.iata: dict = {}             # IATA -> the same tuple (airport_by_iata)
        self.preload = preload
        self.remote = self.source.startswith(("http://", "https://"))  # else a local checkout
        if http and self.source.startswith(("http://", "https://")):
            # static files on a CDN: a far larger budget than the feed's, still backing off on 429
            b = http.budget(self.source.split("/")[2])
            b.rate, b.rate_max, b.burst = max(b.rate, 60), max(b.rate_max, 300), 10

    def _file(self, path: str) -> dict:
        """Rows keyed by their first column; {} when the file does not exist.
        Raises Throttled / RequestException when it could not be fetched (try again later)."""
        hit = self.files.get(path)
        if hit and self.clock() - hit[0] < self.ttl:
            return hit[1]
        if self.source.startswith(("http://", "https://")):
            try:
                text = self.http.get_text(f"{self.source}/{path}", LOW)
            except requests.HTTPError as e:
                if e.response is None or e.response.status_code != 404:
                    raise
                text = ""
        else:
            try:
                with open(os.path.join(self.source, path), encoding="utf-8-sig") as f:
                    text = f.read()
            except FileNotFoundError:
                text = ""
        rows = {}
        for row in csv.reader(io.StringIO(text)):
            if row and row[0] not in ("Callsign", "Code"):
                rows[row[0]] = row
        self.files[path] = (self.clock(), rows)
        return rows

    def route(self, callsign: str) -> list[str] | None:
        """ICAO airport codes along the route (["LHBP", "LLBG"]), or None when not in the data."""
        if self.preload is not None:
            r = self.preload.get("routes", {}).get(callsign)
            return r.split("-") if r else None
        m = re.fullmatch(r"([A-Z]{3})([0-9][0-9A-Z]*)", callsign or "")
        if not m:
            return None
        code, num = m.groups()
        for name in (f"{code}-{num[0]}.csv", f"{code}-all.csv"):  # big airlines are split by digit
            rows = self._file(f"routes/schema-01/{code[0]}/{name}")
            if rows:
                row = rows.get(callsign)
                return row[4].split("-") if row and len(row) > 4 and row[4] else None
        return None

    AIRLINES = "airlines/schema-01/airlines.csv"  # Code,Name,ICAO,IATA,...

    def airline(self, code: str, fetch: bool = False) -> tuple[str, str] | None:
        """(name, IATA) of an ICAO airline code, e.g. FDB -> ("Flydubai", "FZ"). Reads only the
        loaded file unless `fetch` (alerting never waits for it)."""
        if self.preload is not None:
            row = self.preload.get("airlines", {}).get(code)
            return tuple(row[:2]) if row else None
        if fetch:
            self._file(self.AIRLINES)
        hit = self.files.get(self.AIRLINES)
        row = hit[1].get(code) if hit and code else None
        return (row[1], row[3]) if row and len(row) > 3 and row[1] else None

    def airline_by_iata(self, iata: str, airport: str) -> str | None:
        """ICAO code of the airline behind a board's IATA code. IATA codes are reused (NO is Neos
        and Aus-Air), so with several candidates the one with routes through `airport` wins.
        None when unknown or still ambiguous. Raises Throttled / RequestException (try later)."""
        if self.preload is not None:
            return None
        cands = sorted({r[2] for r in self._file(self.AIRLINES).values()
                        if len(r) > 3 and r[3] == iata and re.fullmatch(r"[A-Z]{3}", r[2] or "")})
        if len(cands) <= 1:
            return cands[0] if cands else None
        serving = [c for c in cands if self.serves(c, airport)]
        return serving[0] if len(serving) == 1 else None

    def serves(self, code: str, airport: str) -> bool:
        """Any route of airline `code` through `airport` (ICAO)? Big airlines' routes are split
        by the flight number's first digit."""
        for name in [f"{code}-all.csv"] + [f"{code}-{d}.csv" for d in "123456789"]:
            rows = self._file(f"routes/schema-01/{code[0]}/{name}")
            if any(airport in (r[4] if len(r) > 4 else "").split("-") for r in rows.values()):
                return True
            if name.endswith("-all.csv") and rows:
                return False  # not split: that was all of it
        return False

    def airport_info(self, icao: str) -> tuple[str, str] | None:
        """(IATA, city) from files already loaded - never fetches (used while alerting)."""
        if self.preload is not None:
            pos = self.preload.get("airports", {}).get(icao)
            return (pos[2], pos[3]) if pos and len(pos) >= 4 else None
        hit = self.files.get(f"airports/schema-01/{(icao or 'X')[0]}/{(icao or 'XX')[:2]}.csv")
        row = hit[1].get(icao) if hit else None
        return (row[3], row[4]) if row and len(row) > 4 else None

    def airfield_near(self, lat: float, lon: float) -> tuple[str, float] | None:
        """(ICAO, nm) of the nearest airport, from a local checkout only (all its airport files are
        read once, ~35,000 rows); None when the list is not at hand (a URL source, tests, replays)."""
        if not self.all_fields():
            return None
        near = [(haversine_nm(lat, lon, la, lo), code) for la, lo, code in self.fields
                if abs(la - lat) < 1 and abs(lo - lon) < 2]
        d, code = min(near, default=(1e9, ""))
        return code, d

    def all_fields(self) -> list:
        """Every airport of a local checkout as (lat, lon, ICAO), read once (~35,000 rows); [] without one."""
        if self.preload is not None or self.remote:
            return []
        if self.fields is None:
            self.fields = []
            for name in glob.glob(os.path.join(self.source, "airports", "schema-01", "*", "*.csv")):
                try:
                    with open(name, encoding="utf-8-sig") as f:
                        for row in csv.reader(f):
                            try:
                                self.fields.append((float(row[6]), float(row[7]), row[2] or row[0]))
                            except (ValueError, IndexError):
                                continue
                            try:
                                self.elev[row[2] or row[0]] = float(row[8])
                            except (ValueError, IndexError):
                                pass
                            if row[3]:
                                self.iata.setdefault(row[3], self.fields[-1])
                except OSError:
                    continue
        return self.fields

    def airport_by_iata(self, iata: str) -> tuple[str, float, float] | None:
        """(ICAO, lat, lon) of the airport with this IATA code (the flight board's), from the airport files
        already read or the local checkout's list; never fetches. IATA codes are unique in the list."""
        if not re.fullmatch(r"[A-Z0-9]{3}", iata or ""):
            return None
        if self.preload is not None:
            return next(((icao, pos[0], pos[1]) for icao, pos in self.preload.get("airports", {}).items()
                         if len(pos) >= 3 and pos[2] == iata), None)
        if iata not in self.iata:
            for path, (_, rows) in list(self.files.items()):
                if path.startswith("airports/"):
                    for row in rows.values():
                        if len(row) > 7 and row[3] == iata:
                            try:
                                self.iata[iata] = (float(row[6]), float(row[7]), row[2] or row[0])
                            except ValueError:
                                pass
            if iata not in self.iata:
                self.all_fields()
        hit = self.iata.get(iata)
        return (hit[2], hit[0], hit[1]) if hit else None

    def airport(self, icao: str) -> tuple[float, float] | None:
        if self.preload is not None:
            pos = self.preload.get("airports", {}).get(icao)
            return tuple(pos[:2]) if pos else None
        if not re.fullmatch(r"[A-Z0-9]{4}", icao or ""):
            return None
        row = self._file(f"airports/schema-01/{icao[0]}/{icao[:2]}.csv").get(icao)
        try:
            return float(row[6]), float(row[7])
        except (TypeError, ValueError, IndexError):
            return None


@dataclass
class Sample:
    t: float               # epoch seconds of this position
    lat: float
    lon: float
    alt: int | None        # baro altitude, ft (0 on ground)
    track: float | None    # degrees true
    gs: float | None       # knots
    vrate: int | None      # ft/min
    on_ground: bool
    mlat: bool = False     # position from multilateration (ground receivers' timing), not the aircraft's GPS
    nic: int | None = None  # the aircraft's own position-integrity category (0 = it does not trust it)
    geo: bool = False      # alt is GPS (geometric) altitude: the feed had no barometric one


@dataclass
class SchedFlight:
    flight: str            # e.g. "LY001"
    direction: str         # "ARR" / "DEP"
    other: str             # IATA of the other airport
    other_name: str
    when: str              # scheduled/estimated local time
    status: str
    ts: float = 0.0        # same time as epoch seconds
    codeshares: tuple = ()         # other flight numbers on the same physical flight
    callsigns: tuple = ()          # searched first (operating carrier, best guess)
    alt_callsigns: tuple = ()      # codeshare callsigns, searched only as a fallback
    stop: str = ""                 # an arrival's probable stop on the way (IATA; Schedule.tag_stops)

    def route(self, home: str) -> str:
        return (f"{self.flight} {self.other}->{home}" if self.direction == "ARR"
                else f"{self.flight} {home}->{self.other}")


FEEDER = "feeder1"   # the private feeder's name as a feed (Track.feed, ok_polls)
FEEDER_FRESH_S = 5   # its report is merged only when its position is at most this old (seen_pos): SEY022, 25 Nov 2026,
#                      at the edge of its range, came with an 18,975 ft altitude decoded 48 s after its last position
FEEDER_ONLY_S = 120  # a track not heard by an aggregator this long, silent after the feeder's reports: its horizon
FEEDER_DB_PER_READ = 1  # aircraft-database files (/db/<prefix>.json) fetched per read at most


class Feeder:
    """A private receiver's own aircraft.json (dump1090-fa: what its antenna decodes, 1 s refresh), read once per local
    poll. A PiAware ~7 nm SW of TLV behind Cloudflare Access: ~50 nm low down, ~120 nm at cruise, down to the runways.
    Host and keys from the environment only (FEEDER1_URL, a bare host; FEEDER1_ID / FEEDER1_KEY), never logged.
    No traces, no search, no r / t / dbFlags in aircraft.json; its /db/ (dump1090-fa's aircraft database, files by hex
    prefix) gives registration and type. With --feeder its reports join the local poll as the feed FEEDER (26 Nov 2026,
    the owner, after the shadow: 25 Nov, 349 reports paired with adsb.fi's within 3 s: positions 0.011 nm apart (median,
    max 0.16), clocks within 0.5 s, altitudes within 75 ft but one, no callsign / squawk differing)."""

    TIMEOUT_S = 3
    REFUSED_S = 1800

    def __init__(self):
        host, cid, key = (os.environ.get(n, "").strip() for n in ("FEEDER1_URL", "FEEDER1_ID", "FEEDER1_KEY"))
        self.on = bool(host and cid and key)
        if not self.on:
            return
        self.host = host.split("://")[-1].strip("/")
        self.session = requests.Session()
        self.session.headers.update({"CF-Access-Client-Id": cid, "CF-Access-Client-Secret": key})
        self.paused_until = 0.0
        self.errors = 0
        self.db: dict[str, dict] = {}  # /db/ file name (hex prefix) -> its records

    def read(self) -> tuple[float, list] | None:
        """(the receiver's time, its aircraft), or None (no answer: never raises)."""
        if not self.on or time.time() < self.paused_until:
            return None
        try:
            r = self.session.get(f"https://{self.host}/data/aircraft.json", timeout=self.TIMEOUT_S)
            if r.status_code in (401, 403):
                self.paused_until = time.time() + self.REFUSED_S
                log.warning("feeder: HTTP %s, paused %d min", r.status_code, self.REFUSED_S // 60)
                return None
            r.raise_for_status()
            d = r.json()
        except (requests.RequestException, ValueError) as e:
            self.errors += 1
            log.debug("feeder: %s", type(e).__name__)
            return None
        return float(d.get("now") or time.time()), d.get("aircraft") or []

    def fresh(self, got: tuple[float, list], need_ident=lambda h: False) -> list:
        """Its reports to merge: a position <= FEEDER_FRESH_S old, its own (not MLAT / TIS-B, which come from FlightAware's
        network: its terms), as copies marked `_feed` FEEDER; registration / type from its database where `need_ident`."""
        now, acs = got
        out, fetches = [], FEEDER_DB_PER_READ
        for ac in acs:
            h = (ac.get("hex") or "").lower()
            sp = ac.get("seen_pos")
            if (not h or h.startswith("~") or "lat" not in ac or sp is None or float(sp) > FEEDER_FRESH_S
                    or "lat" in (ac.get("mlat") or []) or "lat" in (ac.get("tisb") or [])):
                continue
            ac = dict(ac, hex=h, _feed=FEEDER)
            if need_ident(h):
                got_id, fetches = self.ident(h, fetches)
                if got_id:
                    ac["r"], ac["t"] = got_id
            out.append(ac)
        return out

    def ident(self, h: str, fetches: int) -> tuple[tuple | None, int]:
        """(registration, type) from the receiver's aircraft database, and the fetches left: files by hex prefix, each
        record keyed by the rest of the hex; a prefix with "children" has its longer prefixes in files of their own."""
        h, level = h.upper(), 1
        while level <= len(h):
            name = h[:level]
            if name not in self.db:
                if fetches <= 0:
                    return None, fetches
                fetches -= 1
                try:
                    r = self.session.get(f"https://{self.host}/db/{name}.json", timeout=self.TIMEOUT_S)
                    if r.status_code == 404:
                        self.db[name] = {}
                    else:
                        r.raise_for_status()
                        self.db[name] = r.json()
                except (requests.RequestException, ValueError) as e:
                    log.debug("feeder db %s: %s", name, type(e).__name__)
                    return None, 0
            d = self.db[name]
            rec = d.get(h[level:])
            if isinstance(rec, dict) and (rec.get("r") or rec.get("t")):
                return (rec.get("r") or "", rec.get("t") or ""), fetches
            if h[:level + 1] not in (d.get("children") or []):
                return None, fetches
            level += 1
        return None, fetches


AVSTACK_URL = "https://api.aviationstack.com/v1/flights"
AVSTACK_AIRLINES = ("W4", "W6", "W9")  # one request each a day: Wizz Air Malta / Hungary / UK (AvStack)
AVSTACK_HOUR_UTC = 2   # asked at the first poll after this hour (UTC) of each day: the day's aircraft assigned
AVSTACK_MONTH_MAX = 90  # requests a calendar month at most (the free plan: 100)
AVSTACK_TOL_S = 3 * 3600  # its scheduled arrival within this of the board row's time: the same flight
TAIL_AHEAD_S = 8 * 3600   # its aircraft asked for by hex from this long before the board's time ...
TAIL_AFTER_S = 3600       # ... until this long after it
TAIL_ETA_S = 5400         # its arrival at ROTATION_KT within this of the board row's time (estimated: the board's
#                           latest), tighter than a rotation's ROTATION_ETA_S - it is in the air, the board is current


class AvStack:
    """The aircraft (ICAO hex) each of our board's Wizz arrivals is planned on, from aviationstack's free API (AVSTACK_KEY;
    100 requests a month). Its answers carry no ATC callsign, but the hex, before the flight leaves (26 Nov 2026, the owner):
    Wizz flies on callsigns its numbers do not give (W46403 as WMT4XQ / WMT5012), and 9 of the 16 board arrivals not found on
    their callsign on 25 Nov were Wizz. 4 of 4 checked then were right (W43263 HA-LGV as WMT7302, ...), and 24 hexes of
    other airlines were each the aircraft of that airline's flight before. One request per airline in AVSTACK_AIRLINES a day
    (an airline list in one request answers nothing), counted in the state file, at most AVSTACK_MONTH_MAX a month. The key
    goes in the URL (the API's way) and is never logged."""

    def __init__(self, http: "Http", key: str):
        self.http, self.key = http, key
        self.day, self.month, self.used = "", "", 0   # last UTC day asked, its month, requests that month
        self.flights: list[dict] = []  # {"flight", "sched" (epoch), "hex", "reg"}

    def state(self) -> dict:
        return {"day": self.day, "month": self.month, "used": self.used, "flights": self.flights}

    def load(self, d: dict) -> None:
        self.day, self.month, self.used = d.get("day", ""), d.get("month", ""), int(d.get("used", 0))
        self.flights = list(d.get("flights", []))

    def due(self, now: float) -> bool:
        g = time.gmtime(now)
        return g.tm_hour >= AVSTACK_HOUR_UTC and time.strftime("%Y-%m-%d", g) != self.day

    def refresh(self, now: float, airport: str, tz) -> bool:
        """Once a UTC day: each airline's arrivals here (yesterday's and today's) with their aircraft. True when asked."""
        if not self.due(now):
            return False
        g = time.gmtime(now)
        self.day, month = time.strftime("%Y-%m-%d", g), time.strftime("%Y-%m", g)
        if month != self.month:
            self.month, self.used = month, 0
        flights = []
        for code in AVSTACK_AIRLINES:
            if self.used >= AVSTACK_MONTH_MAX:
                log.warning("aviationstack: %d requests this month, no more until the next", self.used)
                break
            self.used += 1
            try:
                r = self.http.s.request("GET", AVSTACK_URL, params={"access_key": self.key, "arr_iata": airport,
                                                         "airline_iata": code, "limit": 100}, timeout=15)
                d = r.json()
            except (requests.RequestException, ValueError) as e:
                log.warning("aviationstack %s: %s", code, type(e).__name__)
                continue
            if r.status_code != 200 or d.get("error"):
                log.warning("aviationstack %s: HTTP %s %s", code, r.status_code, (d.get("error") or {}).get("code", ""))
                continue
            n = 0
            for x in d.get("data") or []:
                hexid = ((x.get("aircraft") or {}).get("icao24") or "").lower()
                num = (x.get("flight") or {}).get("iata") or ""
                sched = (x.get("arrival") or {}).get("scheduled") or ""
                if not (re.fullmatch(r"[0-9a-f]{6}", hexid) and num and sched) or (x.get("flight") or {}).get("codeshared"):
                    continue
                try:  # local time at the arrival airport, though marked +00:00
                    ts = datetime.fromisoformat(sched[:19]).replace(tzinfo=tz).timestamp()
                except ValueError:
                    continue
                if ts < now - 6 * 3600:
                    continue
                flights.append({"flight": num, "sched": ts, "hex": hexid,
                                "reg": (x.get("aircraft") or {}).get("registration") or ""})
                n += 1
            log.info("aviationstack: %d %s arrivals with their aircraft (%d requests this month)", n, code, self.used)
        self.flights = flights
        return True


def redact_keys(record: logging.LogRecord) -> bool:
    """A log filter: an `access_key=` in a record's text blanked out (AvStack's key in a URL)."""
    msg = record.getMessage()
    if "access_key=" in msg:
        record.msg, record.args = re.sub(r"access_key=[^&\s\"']+", "access_key=***", msg), ()
    return True


def flight_key(flight: str) -> str:
    """A flight number without the zeros after its airline code: W4 06403 / W46403 -> W46403."""
    m = re.fullmatch(r"([A-Z0-9]{2})\s*0*(\d+[A-Z]?)", (flight or "").upper())
    return m.group(1) + m.group(2) if m else (flight or "").upper()


class FeederShadow:
    """A private receiver's own aircraft.json, read beside the aggregator in shadow: it changes no track and no
    alert, and records only what it heard that our feeds did not (24 Nov 2026, the owner: see what it would have
    rescued before it goes into production). A PiAware (dump1090-fa 10.2) ~7 nm SW of TLV behind Cloudflare
    Access: range ~50 nm, down to the runways; no traces, no aircraft database. Host and keys come from the
    environment only (FEEDER1_URL, a bare host; FEEDER1_ID / FEEDER1_KEY) and are never logged.
    Since 26 Nov 2026 the feeder's reports join the poll (--feeder, Feeder): the shadow goes on, against the aggregators'
    answer alone (`Monitor.local_seen`), on the poll's own read of the feeder.

    One line per aircraft episode in `path` (heard, then unheard by the feeder SHADOW_GONE_S), only when it added
    something: `failed` polls of ours it was heard on (refused / no answer), `missing` from an answered local poll,
    `fresher` (its position >= SHADOW_FRESHER_S newer than the aggregator's), `silent` (our track unheard >= 60 s),
    `lost` (our track marked lost), `lead` (s it heard a new aircraft before our first report). And one line per
    LOST_CONTACT / DIVERSION alert on an aircraft the feeder heard after our last report."""

    FRESH_S = 15  # a feeder report older than this (seen_pos) is not counted
    GONE_S = 300
    FRESHER_S = 10
    SILENT_S = 60
    TIMEOUT_S = 3
    REFUSED_S = 1800

    def __init__(self, path: str, lat: float, lon: float, feeder: Feeder | None = None):
        self.feeder = feeder or Feeder()
        self.path, self.lat, self.lon = path, lat, lon
        self.on = bool(path and self.feeder.on)
        if not self.on:
            if path:
                log.info("feeder shadow off: FEEDER1_URL / FEEDER1_ID / FEEDER1_KEY not in the environment")
            return
        self.eps: dict[str, dict] = {}     # hex -> episode
        self.heard: dict[str, float] = {}  # hex -> feeder's last position time
        self.hour = {"polls": 0, "errors": 0, "failed_polls": 0, "missing": 0, "fresher": 0, "silent": 0, "new": 0}
        self.hour_at = time.time()
        log.info("feeder shadow on (feeder 1), episodes in %s", path)

    def _write(self, rec: dict) -> None:
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        except OSError as e:
            log.warning("feeder shadow: %s", e)

    def fetch(self) -> tuple[float, list] | None:
        errors = self.feeder.errors
        got = self.feeder.read()
        self.hour["errors"] += self.feeder.errors - errors
        return got

    def tick(self, monitor: "Monitor", ok: bool) -> None:
        """After each local poll of ours, answered (`ok`) or not. Never raises: the poll loop comes first."""
        if not self.on:
            return
        try:
            self._tick(monitor, ok)
        except Exception as e:  # noqa: BLE001 (a shadow must not stop the monitor)
            log.warning("feeder shadow: %s: %s", type(e).__name__, e)

    def _tick(self, monitor: "Monitor", ok: bool) -> None:
        if monitor.feeder is not None:  # merged: the poll's own read (None: no answer), against the aggregators alone
            got = monitor.feeder_got
            if got is None:
                self.hour["errors"] += 1
            ok = ok and monitor.local_feed != FEEDER
        else:
            got = self.fetch()
        h = self.hour
        if not ok:
            h["failed_polls"] += 1
        if got is not None:
            h["polls"] += 1
            now, acs = got
            agg = monitor.local_seen if ok else {}
            for ac in acs:
                hexid, sp = (ac.get("hex") or "").lower(), ac.get("seen_pos")
                if not hexid or hexid.startswith("~") or sp is None or float(sp) > self.FRESH_S or "lat" not in ac:
                    continue
                pos_t = now - float(sp)
                self.heard[hexid] = pos_t
                ep = self.eps.get(hexid)
                t = monitor.tracks.get(hexid)
                if ep is None:
                    ep = self.eps[hexid] = {"hex": hexid, "first": pos_t, "polls": 0, "failed": 0, "missing": 0,
                                            "fresher": 0, "fresher_max_s": 0, "silent": 0, "lost": 0,
                                            "min_alt": None, "max_nm": 0.0,
                                            "new": None if t is not None and t.samples else pos_t}
                    if ep["new"] is not None:
                        h["new"] += 1
                ep["last"], ep["polls"] = pos_t, ep["polls"] + 1
                ep["callsign"] = (ac.get("flight") or "").strip() or ep.get("callsign")
                alt = 0 if ac.get("alt_baro") == "ground" else ac.get("alt_baro")
                if isinstance(alt, (int, float)) and (ep["min_alt"] is None or alt < ep["min_alt"]):
                    ep["min_alt"] = int(alt)
                ep["max_nm"] = max(ep["max_nm"], round(haversine_nm(self.lat, self.lon, ac["lat"], ac["lon"]), 1))
                if not ok:
                    ep["failed"] += 1
                elif hexid not in agg:
                    ep["missing"] += 1
                    h["missing"] += 1
                elif pos_t - agg[hexid] >= self.FRESHER_S:
                    ep["fresher"] += 1
                    ep["fresher_max_s"] = max(ep["fresher_max_s"], round(pos_t - agg[hexid]))
                    h["fresher"] += 1
                if t is not None and t.samples:
                    if pos_t - t.last_msg >= self.SILENT_S:
                        ep["silent"] += 1
                        h["silent"] += 1
                    if t.lost:
                        ep["lost"] += 1
                    traffic, route = monitor.classify(t)
                    ep["traffic"], ep["route"] = traffic, route or ep.get("route")
                    if ep["new"] is not None and "lead_s" not in ep:
                        ep["lead_s"] = round(t.samples[0].t - ep["new"])
            for hexid, ep in list(self.eps.items()):
                if now - ep["last"] >= self.GONE_S:
                    self.flush(self.eps.pop(hexid))
            self.heard = {k: v for k, v in self.heard.items() if now - v < 3 * 3600}
        if time.time() - self.hour_at >= 3600:
            log.info("feeder shadow, last hour: %d reads (%d failed), %d of our local polls failed; reports missing "
                     "from our answer %d, fresher by >= %ds %d, of aircraft unheard by us >= %ds %d; %d aircraft "
                     "heard before us", h["polls"], h["errors"], h["failed_polls"], h["missing"], self.FRESHER_S,
                     h["fresher"], self.SILENT_S, h["silent"], h["new"])
            self.hour, self.hour_at = dict.fromkeys(h, 0), time.time()

    def flush(self, ep: dict) -> None:
        if not (ep["failed"] or ep["missing"] or ep["fresher"] or ep["silent"] or ep["lost"]
                or (ep.get("lead_s") or 0) > 0):
            return
        iso = lambda x: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(x))  # noqa: E731
        self._write({"type": "episode", **ep, "first": iso(ep["first"]), "last": iso(ep["last"]),
                     "new": iso(ep["new"]) if ep["new"] is not None else None})

    def on_alert(self, t: "Track", kind: str, now: float) -> None:
        """An alert of silence on an aircraft the feeder heard after our last report: it might not have been."""
        if not self.on or kind not in ("LOST_CONTACT", "DIVERSION"):
            return
        heard = self.heard.get(t.hex)
        if heard is not None and heard > t.last_msg + 1:
            self._write({"type": "alert", "kind": kind, "hex": t.hex, "callsign": t.callsign,
                         "alert": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                         "our_last": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t.last_msg)),
                         "feeder_last": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(heard))})
            log.info("feeder shadow: %s %s - the feeder heard it %.0fs after our last report",
                     t.label(), kind, heard - t.last_msg)

    def close(self) -> None:
        if self.on:
            for ep in self.eps.values():
                self.flush(ep)
            self.eps = {}


@dataclass
class Track:
    hex: str
    callsign: str = ""
    reg: str = ""
    actype: str = ""
    samples: deque = field(default_factory=lambda: deque(maxlen=120))
    last_msg: float = 0.0
    lost: bool = False
    followed: bool = False
    follow_why: str = ""     # "airport" (a TLV arrival / departure), or the kind of its first alert
    was_airborne: bool = False
    max_dist: float = 0.0
    max_alt: int = 0         # highest altitude of the leg, ft (RETURNED after a climb, not a circuit)
    sched: SchedFlight | None = None
    guess: str = ""          # sched from "rotation" (rotation_match) or a "learned" callsign: not yet near us (check_guess)
    guess_from: tuple | None = None  # (lat, lon) where a rotation's aircraft had landed, for check_guess
    alerted: dict = field(default_factory=dict)      # key -> (time, severity)
    squawk: str = ""
    em_status: str = ""      # the last ADS-B emergency status (check_emergency)
    em_since: float = 0.0    # data time it began
    em_run: list = field(default_factory=list)  # emergency squawks set, [(code, data time first heard)] (squawk_back)
    sq_back: float | None = None  # data time a normal code was first heard again after them (held: STATUS_HOLD_S)
    status_at: float = 0.0   # data time this flight first reported an ADS-B emergency status (noted on its alerts)
    status_seen: str = ""    # ... which one
    category: str = ""     # ADS-B emitter category, e.g. A1 = light aircraft
    last_query: float = 0.0  # server time we last asked a remote feed for this hex and got an answer
    hot_until: float = 0.0   # data time until which the flight is "hot" (alerted recently)
    lost_alerted: bool = False  # the current loss of contact was alerted (not just noted)
    lost_pending: float = 0.0   # time its silence reached the limit; alerted --lost-confirm s later
    israeli: bool = False    # seen low at an Israeli airport (so it is Israel traffic)
    route_dir: int = 0       # +1 flying the route as listed, -1 the reverse leg, 0 not known yet
    military: bool = False   # readsb aircraft database flag (dbFlags bit 0)
    pending_turn: dict | None = None  # a reversal waiting to show whether it is one (see check_turn)
    spoof: str = ""          # label of the GPS-spoofing episode it was caught in (spoof-YYYYMMDDTHHMMZ)
    gps_free_until: float = 0.0  # hot from an alert that does not rest on GPS (squawk, baro altitude)
    spoof_last: float = 0.0  # data time of its last spoofed (frozen) report
    spoof_prev: Sample | None = None  # its last spoofed report
    nic_last: int | None = None  # integrity of its previous ADS-B report (to see drops to 0)
    gps: str = ""            # label of the GPS-degraded episode it was caught in (gps-YYYYMMDDTHHMMZ)
    gps_last: float = 0.0    # data time of its last NIC-0 report in that episode
    turn_ref: tuple | None = None     # (track before a manoeuvre found not to be a reversal, until)
    hold_since: float = 0.0  # data time the current circling (holding pattern / orbit) began
    hold_last: float = 0.0   # last data time it was circling
    hold_alerted: int = 0    # --holding-minutes periods of this hold already alerted
    geo_offset: float | None = None  # its GPS altitude minus barometric (weather: a few hundred ft)
    skydive: dict | None = None  # its last skydiving lift (see check_skydive)
    skydive_lifts: int = 0   # lifts seen since we first heard it
    trace_end: float = 0.0   # data time of the newest report in its last recent trace (see recent_trace)
    cs_pending: tuple | None = None  # (callsign, since): a changed callsign not yet taken up (new_callsign)
    leg_start: float = 0.0   # data time its callsign last changed: course checks use only what came after
    nic_bad: Sample | None = None  # its last NIC-0 report dropped as out of reach (see integrity)
    amm_dep: float = 0.0     # data time it was last on the ground at Amman / first heard climbing out of it
    region_dep: tuple | None = None  # (data time, IATA) the same at any non-Israeli airport of REGION_AIRPORTS
    amm_near: float = 0.0    # data time since which it has stayed within AMM_LOCAL_NM of Amman
    ground_far: tuple | None = None  # (lat, lon): our departure first heard on the ground > AWAY_CLIMB_NM out
    takeoff: float = 0.0     # data time of its take-off (left the ground, or first heard climbing low)
    left_at: float = 0.0     # the same, kept on the ground until the leg ends (beyond_leg)
    elsewhere_at: float = 0.0  # data time of its DIVERSION worded as a landing elsewhere (landing_words)
    stop_wait: tuple | None = None  # (its board time, ICAO, lat, lon, landed): an arrival on the ground on its way early
    turn_held: tuple | None = None  # (report before, turn report, message, bank): a SHARP_TURN waiting (settle_turn)
    turn_glitch: float = 0.0  # data time of the report that showed a held SHARP_TURN was a glitch (settle_turn)
    takeoff_pos: tuple | None = None  # (lat, lon) of its take-off in this leg: its departure routing (check_turn)
    climb_peak: int = 0      # highest altitude since take-off held on two reports in a row (EARLY_DESCENT)
    abort_low: float = 0.0   # time of the last low point judged by check_aborted_landing
    flown_cs: str = ""       # a callsign whose flight to / from our airport it has completed (end_leg)
    feed: str = ""           # the provider of its newest report
    agg_heard: float = 0.0   # time of its newest report from an aggregator (not the private feeder): FEEDER_ONLY_S
    left_home: bool = False  # seen on the ground or low at our airport in this leg (a departure, not just by route)
    rose_home: bool = False  # seen taking off from our airport in this leg: not an arrival, whatever its callsign says
    orig_first: float = -1.0  # an arrival: nm from its origin when first heard in this leg (-1: not yet)
    orig_max: float = 0.0     # the farthest it has been from its origin in this leg (at_own_origin)
    orig_left: bool = False   # seen on the ground or climbing out within 30 nm of its origin in this leg
    came_from: bool = False   # where it came from is seen: on the ground away from its origin before take-off, or
                              # its callsign changed in the air (the previous flight's) - at_own_origin / positioning
    sent: deque = field(default_factory=lambda: deque(maxlen=MAP_ALERTS))  # (kind, data time) of its alerts, for map links
    prev_from: tuple | None = None  # (ICAO, lat, lon): the origin of its last arrival at our airport (end_leg)

    @property
    def last(self) -> Sample | None:
        return self.samples[-1] if self.samples else None

    def label(self) -> str:
        parts = [self.callsign or self.hex.upper()]
        if self.sched and self.sched.flight != self.callsign:
            parts.append(self.sched.flight)
        parts += [p for p in (self.reg, self.actype) if p]
        return " / ".join(parts)

    @property
    def large(self) -> bool:
        return self.category in LARGE_CATEGORIES or bool(LARGE_TYPES.fullmatch(self.actype or ""))

    def shown_kind(self, kind: str, at: float) -> str:
        """The name a sent alert goes by in links and summaries: a DIVERSION worded as a landing elsewhere is not called
        one, nor the one before it (silent coming down, then on the ground): trouble after it would have ended the words."""
        return "LANDED_ELSEWHERE" if kind == "DIVERSION" and at <= self.elsewhere_at else kind

    def position_only(self, span: float = 600) -> bool:
        """No speed nor track of its own for `span` s: positions only (MLAT, ground receivers' timing; no
        ADS-B velocity). Their solutions jump 10-56 nm and drop out for minutes: on 14 Oct 2026 such tracks
        (an Israeli military GLF5 "676" at FL350, Jordanian military trainers over the Jordan valley) gave
        59 of 63 POSITION_JUMPs and 46 of 82 LOST_CONTACTs."""
        s = self.last
        return bool(s) and all(x.gs is None and x.track is None for x in self.samples if s.t - x.t <= span)

    def sample_ago(self, seconds: float) -> Sample | None:
        """Most recent sample at least `seconds` old (but not much older)."""
        if not self.samples:
            return None
        target = self.samples[-1].t - seconds
        for s in reversed(self.samples):
            if s.t <= target:
                return s if self.samples[-1].t - s.t <= seconds * 1.5 else None
        return None

    def course_into(self, x: Sample) -> float | None:
        """Direction of travel from the positions (not the reported track) arriving at sample x:
        from the latest earlier sample 2-60 s before it, if it moved at least 0.1 nm."""
        path = self.path_into(x)
        return path[0] if path else None

    def path_into(self, x: Sample) -> tuple[float, float] | None:
        """(course, data time it held: halfway between the two positions) of `course_into`."""
        prev = None
        for y in self.samples:
            if y.t > x.t - 2:
                break
            prev = y
        if prev is None or x.t - prev.t > 60 or haversine_nm(prev.lat, prev.lon, x.lat, x.lon) < 0.1:
            return None
        return bearing(prev.lat, prev.lon, x.lat, x.lon), (prev.t + x.t) / 2

    def track_ok(self, x: Sample) -> bool:
        """The reported track agrees with the path into x (when known). The path's direction is the
        track halfway between the two positions, so a real turn may differ by its rate (up to
        ~3 deg/s) times half the time between them."""
        c = self.course_into(x)
        if c is None or x.track is None:
            return True
        prev = max((y.t for y in self.samples if y.t <= x.t - 2), default=x.t)
        return heading_diff(x.track, c) <= 20 + 1.5 * (x.t - prev)

    def turned(self, since: float) -> float:
        """Signed track change summed over the samples since `since` (+ right, - left): circling
        adds up, S-turns cancel out."""
        total, prev = 0.0, None
        for s in self.samples:
            if s.t < since or s.track is None:
                continue
            if prev is not None:
                total += (s.track - prev + 540) % 360 - 180
            prev = s.track
        return total

    def circling(self, window: float = 720) -> float | None:
        """Radius (nm) of the area it has circled in over the last `window` s - a holding pattern
        or an orbit: >= 330 deg of turn one way, staying within 25 nm. None when not circling."""
        s = self.last
        recent = [x for x in self.samples if x.t >= s.t - window and not x.on_ground]
        if len(recent) < 6 or recent[-1].t - recent[0].t < 240 or abs(self.turned(s.t - window)) < 330:
            return None
        lat = sum(x.lat for x in recent) / len(recent)
        lon = sum(x.lon for x in recent) / len(recent)
        radius = max(haversine_nm(lat, lon, x.lat, x.lon) for x in recent)
        return radius if radius <= 25 else None

    def alt_jump_up(self, now: float, span: float = ALT_JUMP_SPAN_S) -> tuple | None:
        """(feet, seconds, data time) of a step up of ALT_JUMP_UP_FT within a minute in the last `span`: no aircraft
        climbs like that, so its altitude data is bad (see ALT_JUMP_UP_FT)."""
        prev = None
        for x in self.samples:
            if x.on_ground or x.alt is None:
                prev = None
                continue
            if prev is not None and 0 < x.t - prev.t <= 60 and x.alt - prev.alt >= ALT_JUMP_UP_FT and now - x.t <= span:
                return x.alt - prev.alt, x.t - prev.t, x.t
            prev = x
        return None

    def computed_vrate(self, span: float = 30) -> float | None:
        now, old = self.last, self.sample_ago(span)
        if not now or not old or now.alt is None or old.alt is None or now.t == old.t:
            return None
        return (now.alt - old.alt) / ((now.t - old.t) / 60)

    def computed_vrate_near(self, span: float = 30, lo: float = 15, hi: float = 90) -> float | None:
        """As computed_vrate, from the report nearest `span` s old within lo..hi s (gaps in polls or
        reception: 4XDAN, 10 Oct 2026 08:55 IDT, had none 30-45 s before its dive was seen)."""
        now = self.last
        if not now or now.alt is None:
            return None
        old = min((x for x in self.samples if x.alt is not None and lo <= now.t - x.t <= hi),
                  key=lambda x: abs(now.t - x.t - span), default=None)
        return None if old is None else (now.alt - old.alt) / ((now.t - old.t) / 60)


def parse_aircraft(ac: dict, server_now: float):
    hexid = (ac.get("hex") or "").lower()
    lat, lon = ac.get("lat"), ac.get("lon")
    if not hexid or lat is None or lon is None:
        return None
    alt_raw = ac.get("alt_baro")
    on_ground = alt_raw == "ground"
    alt = 0 if on_ground else (alt_raw if isinstance(alt_raw, (int, float)) else ac.get("alt_geom"))
    vrate = ac.get("baro_rate", ac.get("geom_rate"))
    seen = float(ac.get("seen", 0) or 0)
    seen_pos = ac.get("seen_pos")
    pos_t = server_now - float(seen_pos) if seen_pos is not None else server_now - seen
    track, gs = ac.get("track", ac.get("true_heading")), ac.get("gs")
    mlat_fields = ac.get("mlat") or []
    mlat = ac.get("type") == "mlat" or "lat" in mlat_fields
    if mlat:  # speed / track are the aircraft's own (GNSS) unless MLAT computed them too
        gs = gs if "gs" in mlat_fields else None
        track = track if "track" in mlat_fields else None
    nic = ac.get("nic")  # (an MLAT record's nic is the feed's, not the aircraft's: ignored)
    sample = Sample(pos_t, float(lat), float(lon),
                    int(alt) if alt is not None else None,
                    track, gs, int(vrate) if vrate is not None else None, on_ground, mlat,
                    None if mlat or not isinstance(nic, int) else nic,
                    geo=not on_ground and not isinstance(alt_raw, (int, float)) and alt is not None)
    return hexid, server_now - seen, sample


# --------------------------------------------------------------------------- schedule
class Schedule:
    """Ben Gurion flight board (data.gov.il) -> expected callsigns of active flights."""

    def __init__(self, http: Http, airline_map: dict, refresh: float, window_h: float):
        self.http, self.airline_map = http, airline_map
        self.refresh, self.window = refresh, timedelta(hours=window_h)
        self.by_callsign: dict[str, SchedFlight] = {}
        self.flights: list[SchedFlight] = []
        self.resolve = None  # IATA airline code -> ICAO callsign prefix, for codes not in airline_map
        # board flight -> [callsign, wall time]: learned from the aircraft's rotation (Monitor.rotation_match). They
        # stick: ETD3QF was EY599 every night of 19-25 Nov 2026, on five aircraft. Searched with the board's own.
        self.learned: dict[str, list] = {}
        self.sightings: dict[str, list] = {}  # board flight -> [callsign, Israel date, wall time]: matched once (learn_at_home)
        self.landed: list[SchedFlight] = []  # arrivals the board shows landed in the last 3 h
        self.fetched = -1e9
        self.tz = ZoneInfo("Asia/Jerusalem")

    def fetch_records(self) -> list[dict]:
        """All board rows, paging until `total` (one page of 3000 is not always enough)."""
        records: list[dict] = []
        for _ in range(20):
            data = self.http.get_json(FLYDATA_URL, params={"resource_id": FLYDATA_RESOURCE,
                                                           "fields": FLYDATA_FIELDS,
                                                           "limit": 3000, "offset": len(records)})
            page = data["result"]["records"]
            records += page
            if not page or len(records) >= int(data["result"].get("total") or 0):
                break
        return records

    def refresh_if_due(self) -> None:
        if time.monotonic() - self.fetched < self.refresh:
            return
        self.fetched = time.monotonic()
        try:
            records = self.fetch_records()
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            log.warning("flight board fetch failed (%s) - keeping %d known flights",
                        e, len(self.flights))
            return
        self.load(records, datetime.now(self.tz))

    def load(self, records: list[dict], now: datetime) -> None:
        # The board has one row per marketing flight number. Rows sharing direction, scheduled
        # time and other airport are one physical flight (e.g. LY25 / DL7441) - unless an airline
        # is there with two numbers: ENT238 and ENT368 from KTW, both due 04:00 on 14 Oct 2026, were two aircraft.
        # A cancelled row is not its neighbour's flight: U8 103 (cancelled) and BZ112, both TLV -> LCA at 10:30 on 4 Nov
        # 2026, were one slot read by its first row, so BZ112 had no board row all day.
        slots: dict[tuple, list[list[dict]]] = {}
        for r in records:
            key = (str(r.get("CHAORD", "")).upper()[:1], r.get("CHSTOL"), r.get("CHLOC1"),
                   "CANCEL" in str(r.get("CHRMINE") or "").upper())
            op = str(r.get("CHOPER") or "").strip().upper()
            num = str(r.get("CHFLTN") or "").strip().lstrip("0")
            groups = slots.setdefault(key, [])
            g = next((g for g in groups if all(str(x.get("CHOPER") or "").strip().upper() != op
                                               or str(x.get("CHFLTN") or "").strip().lstrip("0") == num for x in g)), None)
            if g is None:
                groups.append(g := [])
            g.append(r)
        out, flights, unmapped, landed = {}, [], set(), []
        for rows in (g for groups in slots.values() for g in groups):
            r = rows[0]
            status = str(r.get("CHRMINE") or "").upper()
            direction = "ARR" if str(r.get("CHAORD", "")).upper().startswith("A") else "DEP"
            is_landed = direction == "ARR" and status == "LANDED"
            if "CANCEL" in status:
                continue
            try:
                when = datetime.fromisoformat(str(r.get("CHPTOL") or r.get("CHSTOL")))
                when = when if when.tzinfo else when.replace(tzinfo=self.tz)
            except ValueError:
                continue
            if not (now - (timedelta(hours=3) if is_landed else self.window) <= when
                    <= (now if is_landed else now + self.window)):
                continue
            numbers = []  # (iata, num, icao)
            for row in rows:
                iata = str(row.get("CHOPER") or "").strip().upper()
                num = str(row.get("CHFLTN") or "").strip().lstrip("0") or "0"
                icao = self.airline_map.get(iata) or (iata if len(iata) == 3 else None)
                if not icao and iata and iata not in unmapped and self.resolve:
                    icao = self.resolve(iata)
                    if icao:
                        self.airline_map[iata] = icao
                        log.info("airline %s -> %s (from route data: the one flying to TLV)", iata, icao)
                if icao:
                    numbers.append((iata, num, icao))
                else:
                    unmapped.add(iata)
            if not numbers:
                continue
            # Codeshare numbers are usually long (DL7441, SK3161, LY9613): the lowest number
            # is the best guess for the operating carrier, whose callsign the aircraft sends.
            numbers.sort(key=lambda n: (len(n[1]), n[1]))

            def variants(n):  # ELY1 / ELY001
                return tuple(dict.fromkeys((f"{n[2]}{n[1]}", f"{n[2]}{n[1].zfill(3)}")))
            sf = SchedFlight(f"{numbers[0][0]}{numbers[0][1]}", direction, str(r.get("CHLOC1") or "?"),
                             str(r.get("CHLOC1D") or ""), when.strftime("%Y-%m-%d %H:%M"), status,
                             when.timestamp(),
                             codeshares=tuple(f"{n[0]}{n[1]}" for n in numbers[1:]),
                             callsigns=variants(numbers[0]),
                             alt_callsigns=tuple(cs for n in numbers[1:] for cs in variants(n)))
            if is_landed:
                landed.append(sf)
                continue
            flights.append(sf)
            for cs in sf.callsigns + sf.alt_callsigns:
                out[cs] = sf
        for sf in flights:
            cs = (self.learned.get(sf.flight) or [""])[0]
            if cs and cs not in out:
                sf.callsigns += (cs,)
                out[cs] = sf
        self.tag_stops(records, flights)
        self.by_callsign, self.flights, self.landed = out, flights, landed
        log.info("flight board: %d active flights (%d with codeshares, %d callsign variants)%s",
                 len(flights), sum(bool(f.codeshares) for f in flights), len(out),
                 f"; unmapped airlines: {', '.join(sorted(unmapped))}" if unmapped else "")

    def learn(self, sf: SchedFlight, cs: str, when: float) -> None:
        """`cs` flies board flight `sf`: searched and matched with its own callsigns, now and on the next days."""
        self.learned[sf.flight] = [cs, when]
        if cs not in sf.callsigns:
            sf.callsigns += (cs,)
        self.by_callsign[cs] = sf

    def unlearn(self, sf: SchedFlight, cs: str) -> None:
        """`cs` does not fly `sf` after all (Monitor.check_guess)."""
        if (self.learned.get(sf.flight) or [""])[0] == cs:
            del self.learned[sf.flight]
        sf.callsigns = tuple(c for c in sf.callsigns if c != cs)
        if self.by_callsign.get(cs) is sf:
            del self.by_callsign[cs]

    def sighting(self, flight: str, cs: str, when: float) -> str:
        """`cs` landed as board flight `flight` (Monitor.learn_at_home): learned when seen on two days."""
        day = datetime.fromtimestamp(when, self.tz).date().isoformat()
        got = self.sightings.get(flight)
        if got and got[0] == cs and got[1] != day:
            del self.sightings[flight]
            self.learned[flight] = [cs, when]
            for sf in self.flights:
                if sf.flight == flight and cs not in sf.callsigns:
                    sf.callsigns += (cs,)
                    self.by_callsign.setdefault(cs, sf)
            return f"learned {cs} (also seen {got[1]})"
        if not (got and got[0] == cs):
            self.sightings[flight] = [cs, day, when]
        return f"{cs} landed then, seen once (learned on another day)"

    def tag_stops(self, records: list[dict], flights: list[SchedFlight]) -> None:
        """An arrival's next number leaving within 6 h for an airport the airline never flies in from names its
        stop on the way: KL463 AMS -> TLV, KL464 TLV -> OTP, and KL463 landed at Bucharest - a DIVERSION
        (24 Oct 2026); KL461 / KL462 -> LCA the week before, when it stopped at Larnaca. The route data lists
        only the stop it had once (EHAM-LCLK-LLBG). An ordinary rotation (LY318 from LHR, LY319 to CDG) is not
        one: El Al flies in from Paris too. `Monitor.planned_stop` also wants the stop on the way."""
        def num(r):
            return str(r.get("CHFLTN") or "").strip().lstrip("0")
        inbound, out = set(), {}
        for r in records:
            op, loc = str(r.get("CHOPER") or "").strip().upper(), str(r.get("CHLOC1") or "")
            if str(r.get("CHAORD", "")).upper().startswith("A"):
                inbound.add((op, loc))
            else:
                out.setdefault((op, num(r)), []).append((str(r.get("CHSTOL") or ""), loc))
        for sf in flights:
            m = re.fullmatch(r"([A-Z0-9]{2,3}?)(\d+)", sf.flight)
            if sf.direction != "ARR" or not m:
                continue
            op, n = m.group(1), int(m.group(2))
            try:
                due = datetime.fromtimestamp(sf.ts, self.tz).replace(tzinfo=None)
                sf.stop = next((loc for when, loc in out.get((op, str(n + 1)), [])
                                if loc != sf.other and (op, loc) not in inbound
                                and 0 < (datetime.fromisoformat(when) - due).total_seconds() <= 6 * 3600), "")
            except ValueError:
                continue

    def search_order(self, now: float, exclude: set, departed_max_h: float) -> list[str]:
        """Callsigns worth a global search, most likely airborne first.

        Arrivals due within -1..+6 h and departures that left within 3 h come first. Departures
        not yet gone are on the ground at TLV (the local poll sees them) and departures older than
        `departed_max_h` have landed or are long since followed, so both are skipped. Codeshare
        callsigns of the first group go last, as a fallback for a wrong operator guess.
        """
        ranked = []
        for sf in self.flights:
            if id(sf) in exclude:
                continue
            dt = sf.ts - now
            if sf.direction == "ARR":
                tier = 0 if -3600 <= dt <= 6 * 3600 else 1
            elif dt > 0 and sf.status != "DEPARTED":
                continue
            elif -dt > departed_max_h * 3600:
                continue
            else:
                tier = 0 if -dt <= 3 * 3600 else 1
            ranked.append((tier, abs(dt), sf))
        ranked.sort(key=lambda x: x[:2])
        out = [cs for _, _, sf in ranked for cs in sf.callsigns]
        out += [cs for tier, _, sf in ranked if tier == 0 for cs in sf.alt_callsigns]
        return list(dict.fromkeys(out))


# --------------------------------------------------------------------------- announcements
def compass(brg: float) -> str:
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[int((brg % 360 + 22.5) // 45) % 8]


class Announcer:
    """Alerts as short social-media posts, one thread per flight.

    Written locally for now (console + --posts JSON lines). A post is a list of segments - plain
    text, or {"link": label, "url": url} - which maps one-to-one onto atproto's TextBuilder
    (.text / .link), and replies carry the thread's root and parent ids (atproto ReplyRef)."""

    LIMIT = 280  # Bluesky allows 300 graphemes; keep a margin (emoji, combining characters)
    HEADLINES = {"TOWARD_ISRAEL": ("⚠️", "Not bound for Israel, turned toward it"),
                 "OFF_COURSE": ("↩️", "Flying away from its destination"),
                 "TURNING_BACK": ("↩️", "Turning back"),
                 "RETURNED": ("\U0001f6ec", "Landed back"),
                 "DIVERSION": ("\U0001f6ec", "Diversion"),
                 "LOST_CONTACT": ("\U0001f4e1", "Lost contact"),
                 "CONTACT_RESTORED": ("\U0001f4e1", "Contact restored"),
                 "SHARP_TURN": ("\U0001f504", "Sharp turn"),
                 "COURSE_CHANGE": ("\U0001f504", "Course reversal"),
                 "HOLDING": ("⏳", "Holding unusually long"),
                 "ALTITUDE_WOBBLE": ("〰️", "Altitude going up and down"),
                 "EARLY_DESCENT": ("⬇️", "Descending soon after take-off"),
                 "ABORTED_LANDING": ("↩️", "Aborted landing"),
                 "POSITION_JUMP": ("\U0001f6f0️", "Position jump (GPS spoofing?)"),
                 "GPS_SPOOFING": ("\U0001f6f0️", "GPS spoofing"),
                 "MASS_SILENCE": ("\U0001f4e1", "Many aircraft silent at once"),
                 "GPS_DEGRADED": ("\U0001f6f0️", "GPS jamming / spoofing"),
                 "SKYDIVE_PATTERN": ("\U0001fa82", "Large aircraft flying like a jump plane"),
                 "MEDICAL_FLIGHT": ("⚕️", "Medical flight (ADS-B lifeguard status)"),
                 "SQUAWK_CLEARED": ("ℹ️", "Squawk back to normal")}

    def __init__(self, args, out=None):
        self.args = args
        self.out = out or (print if args.verbose else (lambda text: None))  # quiet: posts.jsonl only
        self.threads: dict[str, dict] = {}   # hex -> {"root", "parent", "t"}
        self.sent: deque = deque()           # data times of recent posts (hourly cap)
        self.count = 0
        self.tz = ZoneInfo("Asia/Jerusalem")

    def headline(self, rec: dict) -> tuple[str, str]:
        kind, msg = rec["kind"], rec["message"]
        words = rec.get("landing")
        if words:
            verb = "Landed" if words["landed"] else "Probably landing"
            return "\U0001f6ec", f"{verb} {'at ' + words['at'] if words['at'] else 'elsewhere'}; listed for {words['listed']}"
        if kind == "EMERGENCY":
            for code, text in (("7500", "Hijack code 7500"), ("7600", "Radio failure code 7600"),
                               ("7700", "Emergency code 7700")):
                if f"squawk {code}" in msg:
                    return "\U0001f6a8", text
            return "\U0001f6a8", "Emergency status"
        if kind == "VERTICAL_RATE":
            return ("⬇️", "Steep descent") if "DESCENT" in msg else ("⬆️", "Steep climb")
        return self.HEADLINES.get(kind, ("ℹ️", kind.replace("_", " ").title()))

    def compose(self, rec: dict, reply: bool) -> list:
        a = self.args
        emoji, head = self.headline(rec)
        ident = rec.get("flight") or rec["callsign"] or rec["hex"].upper()
        if not reply:
            ident += f" {rec['airline']}" if rec.get("airline") else ""
            extra = ", ".join(x for x in ("military" if rec.get("military") else None,
                                          rec.get("reg"), rec.get("type")) if x)
            ident += f" ({extra})" if extra else ""
            ident += f" {rec['route_text']}" if rec.get("route_text") else ", route unknown"
        alt = rec.get("alt")
        level = ("" if (rec.get("landing") or {}).get("landed") else  # (the headline says so)
                 "on the ground" if alt == 0 and rec["kind"] in ("DIVERSION", "RETURNED") else
                 f"FL{alt // 100:03d}" if isinstance(alt, int) and alt >= 10000 else
                 f"{alt} ft" if isinstance(alt, int) else "")
        where = f"{rec['dist_nm']:.0f} nm {compass(rec.get('bearing', 0))} of {a.airport}"
        if rec.get("near_airport") and rec["near_airport"] != a.airport and rec.get("near_nm", 99) <= 40:
            where += f", near {rec['near_airport']}"
        when = datetime.fromisoformat(rec["time"].replace("Z", "+00:00")).astimezone(self.tz)
        stamp = f"{when:%H:%M} {when.tzname()}"
        detail = self.detail(rec)
        our = rec["links"].get("map")  # our page shows the flight live while it flies: no separate Live link
        links = [("Map", our), ("Live", None if our else rec["links"].get("live_adsbx")),
                 ("Replay", rec["links"].get("replay_adsbx")),
                 ("FR24", rec["links"].get("fr24_flight"))]
        links = [(k, v) for k, v in links if v]
        lead = f"{emoji} {head}: {ident} - {', '.join(x for x in (level, where) if x)}. "
        tail = f" {stamp}\n"
        room = self.LIMIT - len(lead) - len(tail) - sum(len(k) + 3 for k, _ in links)
        if room < len(detail):
            detail = detail[:max(0, room - 1)].rstrip(" ,;") + "…" if room > 10 else ""
        segments = [{"text": (lead + detail).rstrip() + tail}]
        for i, (label, url) in enumerate(links):
            if i:
                segments.append({"text": " · "})
            segments.append({"link": label, "url": url})
        return segments

    NAMES = {"EMERGENCY": "emergency", "LOST_CONTACT": "lost contact", "DIVERSION": "diversion",
             "LANDED_ELSEWHERE": "landed elsewhere",
             "TOWARD_ISRAEL": "turn toward Israel", "OFF_COURSE": "off course", "TURNING_BACK": "turning back",
             "VERTICAL_RATE": "steep climb/descent", "SHARP_TURN": "sharp turn",
             "COURSE_CHANGE": "course reversal", "HOLDING": "long holding", "POSITION_JUMP": "position jump",
             "SKYDIVE_PATTERN": "skydiving pattern", "ALTITUDE_WOBBLE": "altitude up and down",
             "EARLY_DESCENT": "early descent", "ABORTED_LANDING": "aborted landing",
             "CONTACT_RESTORED": "contact restored",
             "MEDICAL_FLIGHT": "medical flight", "SQUAWK_CLEARED": "squawk back to normal"}
    DETAILS = {  # kind -> (pattern in the alert message, compact wording)
        "LOST_CONTACT": (r"silent (\d+)s.*?track (\S+) deg", "silent {0} s, last track {1}°"),
        "VERTICAL_RATE": (r"([+-]\d+) ft/min, (-?[\d.]+) deg", "{0} ft/min ({1}°)"),
        "COURSE_CHANGE": (r"track (\d+) -> (\d+) deg \(\d+ deg in (\d+)s", "track {0}° → {1}° in {2} s"),
        "SHARP_TURN": (r"(\d+) -> (\d+) deg in (\d+)s at (\d+) kt \(~(\d+) deg bank",
                       "{0}° → {1}° in {2} s at {3} kt (~{4}° bank)"),
        "POSITION_JUMP": (r"([\d.]+) nm in (\d+)s \(~(\d+) kt", "{0} nm in {1} s (~{2} kt)"),
        "OFF_COURSE": (r"heading (\d+) deg, (\d+) deg away from (\S+)", "heading {0}°, {1}° away from {2}"),
        "TURNING_BACK": (r"track (\d+) deg\) for (\d+)s", "track {0}° for {1} s"),
    }

    def detail(self, rec: dict) -> str:
        """The facts the headline and position don't already say, compactly."""
        kind, msg = rec["kind"], re.sub(r" \[(also|skydiving pattern|from the feed's recent trace|military aircraft|light / private|MLAT position|lifeguard status)[^\]]*\]", "", rec["message"])
        words = rec.get("landing")
        if words:
            out = f"{words['nm']:.0f} nm from {words['listed']}" if words.get("nm") else ""
        elif kind in self.DETAILS:
            m = re.search(self.DETAILS[kind][0], msg)
            out = self.DETAILS[kind][1].format(*m.groups()) if m else msg
        elif kind == "CONTACT_RESTORED" or (kind == "EMERGENCY" and "squawk" in msg):
            out = ""
        elif kind == "SQUAWK_CLEARED":
            m = re.search(r"squawk (\d{4}) from \S+ UTC, (\d+) s after ([\d, ]+) \(", msg)
            out = (f"{m.group(1)} after {m.group(2)} s of {m.group(3)}. Often a code set by mistake; ATC can also give an "
                   "aircraft in an emergency a code of its own. Still followed") if m else msg
        else:
            out = msg
        k = rec.get("skydive")
        if k and kind != "SKYDIVE_PATTERN":
            out = (out + ". " if out else "") + f"Skydiving lift {k['lift']} ({k['model']})"
        status = re.search(r"\[(\w+) status at (\S+)\]", rec["message"])
        if status:
            em, at = status.group(1), datetime.fromisoformat(status.group(2).replace("Z", "+00:00")).astimezone(self.tz)
            # first: a long detail is cut at the post's end
            out = ("⚕️ ADS-B lifeguard (medical) status at" if em == "lifeguard" else
                   f"ADS-B {em} ({STATUS_NAMES.get(em, em)}) status, one unconfirmed report at") + f" {at:%H:%M}" + (
                ". " + out if out else "")
        also = re.search(r"\[also: ([^\]]+)\]", rec["message"])
        if also:
            names = [self.NAMES.get(k.strip(), k.strip().lower()) for k in also.group(1).split(",")]
            out = (out + ". " if out else "") + "Also: " + ", ".join(names)
        return out

    @staticmethod
    def rank(rec: dict) -> int:
        """Seriousness for threading: a hijack code outranks everything."""
        if rec["kind"] == "EMERGENCY" and "squawk 7500" in rec["message"]:
            return 6
        return PRIORITY.get(rec["kind"], 3)  # the kind's own priority, not a pattern bump

    def announce(self, rec: dict) -> dict | None:
        a = self.args
        t = datetime.fromisoformat(rec["time"].replace("Z", "+00:00")).timestamp()
        thread = self.threads.get(rec["hex"])
        if thread and t - thread["t"] > a.thread_hours * 3600:
            thread = None
        if rec["priority"] < a.announce_min_priority and not thread:
            return None  # e.g. CONTACT_RESTORED only as a reply to an announced loss
        if thread and self.rank(rec) >= 5 and self.rank(rec) > thread["rank"]:
            thread = None  # serious, and more so than what the thread started with: a new top-level post
        while self.sent and t - self.sent[0] > 3600:
            self.sent.popleft()
        if len(self.sent) >= a.announce_max_per_hour and rec["priority"] < 5:
            log.info("announcement suppressed (%d posts in the last hour): %s %s",
                     len(self.sent), rec["kind"], rec["aircraft"])
            return None
        self.count += 1
        post = {"id": f"p{self.count}", "time": rec["time"], "kind": rec["kind"],
                "priority": rec["priority"], "hex": rec["hex"],
                "root": thread["root"] if thread else None, "reply_to": thread["parent"] if thread else None,
                "segments": self.compose(rec, reply=bool(thread))}
        post["text"] = "".join(s.get("text") or s["link"] for s in post["segments"])
        self.threads[rec["hex"]] = {"root": thread["root"] if thread else post["id"], "parent": post["id"],
                                    "t": t, "rank": thread["rank"] if thread else self.rank(rec)}
        self.sent.append(t)
        if a.posts:
            with open(a.posts, "a", encoding="utf-8") as f:
                f.write(json.dumps(post, ensure_ascii=False) + "\n")
        self.out(self.render(post))
        return post

    @staticmethod
    def render(post: dict) -> str:
        """Console view: the post as it would read, links spelled out underneath."""
        mark = "  ↳ " if post["reply_to"] else "━━ "
        body = "".join(s["text"] if "text" in s else s["link"] for s in post["segments"]).rstrip()
        urls = "  ".join(f"{s['link']}: {s['url']}" for s in post["segments"] if "link" in s)
        indent = "     " if post["reply_to"] else "   "
        return f"{mark}{body.replace(chr(10), chr(10) + indent)}\n{indent}{urls}"


class Bluesky:
    """The announcements on Bluesky, threaded as the Announcer threads them (AGENTS.md "next step").

    On when the account is in the environment: BLUESKY_HANDLE + BLUESKY_APP_PASSWORD (an app password, never the
    account's; never the astro bots' Bluehandle / Blueword: the owner keeps that account off aviation). `atproto` is
    imported only then (pip install atproto). Posts go through a queue to one worker thread, so a slow or failing Bluesky never holds up the poll;
    a failure is logged and the next post goes on (a reply whose parent never made it is posted top-level). The map
    local post id -> the returned strong ref threads the replies; it lives as long as the run, like the Announcer's
    threads. `--bluesky-skip` leaves kinds out as `--telegram-skip` does; each post sent is appended to
    `--bluesky-posts` with its bsky.app link."""

    def __init__(self, args, client_factory=None):
        import queue
        import threading
        self.args = args
        self.handle = os.getenv("BLUESKY_HANDLE")
        self.password = os.getenv("BLUESKY_APP_PASSWORD")
        self.enabled = bool(self.handle and self.password)
        self.skip = {k.strip().upper() for k in (args.bluesky_skip or "").split(",") if k.strip()}
        self.client_factory = client_factory   # tests: a fake atproto client
        self.client = None
        self.refs: dict[str, object] = {}       # local post id -> its strong ref
        self.roots: dict[str, str] = {}         # local post id -> the local id its thread starts with on Bluesky
        self.queue: "queue.Queue" = queue.Queue()
        self.next_try = 0.0                     # after a failed login: not before this
        self.worker = None
        if self.enabled and client_factory is None:
            self.worker = threading.Thread(target=self._run, name="bluesky", daemon=True)
            self.worker.start()

    def wanted(self, rec: dict, post: dict) -> bool:
        if not self.enabled or not post:
            return False
        # a skipped kind still goes out when the flight also has another anomaly not resting on its positions, as on
        # Telegram (Notifier.telegram_wanted)
        return rec["kind"] not in self.skip or bool(set(rec.get("recent") or []) - self.skip - SPOOF_KINDS)

    def enqueue(self, post: dict) -> None:
        self.queue.put(post)
        if self.worker is None:   # (tests: no thread - sent now)
            self.drain()

    def drain(self) -> None:
        while not self.queue.empty():
            self.send(self.queue.get())

    def _run(self) -> None:
        while True:
            self.send(self.queue.get())

    def _login(self):
        if self.client is not None:
            return self.client
        if time.time() < self.next_try:
            return None
        try:
            if self.client_factory:
                c = self.client_factory()
            else:
                from atproto import Client
                c = Client()
            c.login(self.handle, self.password)
            self.client = c
            return c
        except Exception as e:  # (no atproto installed, wrong password, Bluesky down): try again in 10 min
            self.next_try = time.time() + 600
            log.error("Bluesky login failed (%s); next try in 10 min", e)
            return None

    def builder(self, segments: list):
        if self.client_factory:
            return segments   # the fake client takes the segments as they are
        from atproto import client_utils
        tb = client_utils.TextBuilder()
        for s in segments:
            if "link" in s:
                tb.link(s["link"], s["url"])
            else:
                tb.text(s["text"])
        return tb

    def send(self, post: dict) -> str | None:
        """Post one announcement; its bsky.app url, or None."""
        c = self._login()
        if c is None:
            self.log_post(post, None)
            return None
        parent = self.refs.get(post.get("reply_to") or "")
        root_id = self.roots.get(post.get("reply_to") or "")
        try:
            kw = {}
            if parent is not None:
                if self.client_factory:
                    kw["reply_to"] = {"parent": parent, "root": self.refs.get(root_id, parent)}
                else:
                    from atproto import models
                    kw["reply_to"] = models.AppBskyFeedPost.ReplyRef(parent=parent, root=self.refs.get(root_id, parent))
            resp = c.send_post(self.builder(post["segments"]), **kw)
        except Exception as e:
            log.warning("Bluesky post failed (%s): %s %s", e, post["kind"], post["hex"])
            self.log_post(post, None)
            return None
        if self.client_factory:
            ref = resp
        else:
            from atproto import models
            ref = models.create_strong_ref(resp)
        self.refs[post["id"]] = ref
        self.roots[post["id"]] = root_id if parent is not None else post["id"]
        url = (getattr(resp, "url", None) or str(resp)) if self.client_factory else \
            f"https://bsky.app/profile/{self.handle}/post/{resp.uri.split('/')[-1]}"
        self.log_post(post, url)
        return url

    def log_post(self, post: dict, url: str | None) -> None:
        if not self.args.bluesky_posts:
            return
        with open(self.args.bluesky_posts, "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": post["time"], "id": post["id"], "kind": post["kind"], "hex": post["hex"],
                                "reply_to": post.get("reply_to"), "sent": bool(url), "url": url, "text": post["text"]},
                               ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------- notifier
class Notifier:
    def __init__(self, args, http: Http, announcer: Announcer | None = None, console=None, bluesky: Bluesky | None = None):
        self.args, self.http = args, http
        # without --verbose the console shows one line per alert (the log is off below ERROR)
        self.console = console or (print if not args.verbose else (lambda text: None))
        self.announcer = announcer or Announcer(args)
        self.bluesky = bluesky or Bluesky(args)
        self.tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
        self.tg_var = "TELEGRAM_CHANNEL_ID" if args.telegram_to == "channel" else "TELEGRAM_CHAT_ID"
        self.tg_chat = os.getenv(self.tg_var)
        self.tg_skip = {k.strip().upper() for k in args.telegram_skip.split(",") if k.strip()}
        # alerts for the flight board (docs/flights.html "show warnings"), sent with the next callsign share to the
        # relay (Monitor.share_callsigns): [hex, flight, callsign, kind, epoch]. Only the kinds Telegram gets - the
        # rest are mostly coverage gaps; alerts the monitor holds back (PUBLISH) never get here.
        self.board_alerts: list = []
        self.tg_spoof_t = -1e12  # data time of the last GPS_SPOOFING sent to Telegram
        # hex -> its Telegram thread: {"id": first message's id, "t": its data time, "last": the last message's,
        # "done": the follow-up was sent}. Later messages on the flight reply to the first; the monitor's
        # follow-up (Monitor.telegram_followups) sums them up with the whole flight's map (IZ992, 20 Oct 2026: 7700,
        # off course and lost contact in three messages, each map with only the track flown so far)
        self.tg_threads: dict[str, dict] = self.past_threads()

    LINK_NAMES = {"map": "Map (flight-watch)", "fr24_flight": "FR24 flight", "fr24_aircraft": "FR24 aircraft",
                  "live_adsbx": "Live (ADSBx)", "live": "Live (airplanes.live)",
                  "replay_adsbx": "Replay (ADSBx)", "replay": "Replay (airplanes.live)"}

    def send(self, rec: dict) -> None:
        where = " [REMOTE]" if rec["remote"] else ""
        text = (f"[{rec['kind']}]{where} {rec['aircraft']} {rec['traffic']}"
                f"{' ' + rec['route'] if rec['route'] else ''} - {rec['message']}")
        log.info("%s | %s", text, rec["links"]["live_adsbx"])
        self.console(self.row(rec))
        post = self.announcer.announce(rec)
        if rec["kind"] != "GPS_SPOOFING" and self.telegram_wanted(rec):   # the board's warnings: what Telegram gets, per flight
            t =datetime.fromisoformat(rec["time"].replace("Z", "+00:00")).timestamp()
            self.board_alerts.append([rec["hex"], rec.get("flight") or "", (rec.get("callsign") or "").strip(),
                                      "LANDED_ELSEWHERE" if rec.get("landing") else rec["kind"], round(t)])
            del self.board_alerts[:-200]
        if self.bluesky.wanted(rec, post):
            self.bluesky.enqueue(post)
        if self.args.jsonl:
            with open(self.args.jsonl, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        links = rec["links"]
        main = links["live_adsbx"]  # tapping an alert shows the aircraft right now
        if self.args.ntfy_topic:
            actions = "; ".join(f"view, {self.LINK_NAMES[k]}, {links[k]}"
                                for k in ("live_adsbx", "replay_adsbx", "fr24_flight") if k in links)
            self._post(f"{self.args.ntfy_server.rstrip('/')}/{self.args.ntfy_topic}",
                       data=text.encode(),
                       headers={"Title": f"{rec['kind']} {rec['aircraft']}",
                                "Priority": str(rec["priority"]), "Tags": "airplane",
                                "Click": main, "Actions": actions})
        if self.tg_token and self.tg_chat and self.telegram_wanted(rec):
            t = datetime.fromisoformat(rec["time"].replace("Z", "+00:00")).timestamp()
            thread = self.tg_threads.get(rec["hex"])
            if thread and t - thread["last"] > self.args.thread_hours * 3600:
                thread = None
            segments = self.announcer.compose(rec, reply=bool(thread))
            mid = self.telegram(segments, thread["id"] if thread else None)
            if mid and mid > 0 and not thread:
                self.tg_threads[rec["hex"]] = thread = {"id": mid, "t": t, "last": t, "n": 0,
                                                        "route": rec.get("route_text")}
            if thread:
                thread["last"], thread["done"] = max(thread["last"], t), False
                thread["n"] = thread.get("n", 0) + 1
            self.log_telegram(rec["time"], rec["kind"], rec["priority"], rec["hex"], mid, segments,
                              thread["id"] if thread and thread["id"] != mid else None)

    def telegram(self, segments: list, reply_to: int | None = None) -> int | None:
        """Send one message (a reply to `reply_to`); its message_id, or None when it failed."""
        body = {"chat_id": self.tg_chat, "text": self.telegram_text(segments), "parse_mode": "HTML",
                "disable_web_page_preview": True}
        if reply_to:  # (the first message deleted: sent anyway, not as a reply)
            body["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        for attempt in (1, 2):
            try:
                r = self.http.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage", json=body)
                break
            except requests.RequestException as e:
                # (some errors carry the URL, which holds the token: never logged)
                why = str(e).replace(self.tg_token, "<token>") if self.tg_token else str(e)
                if attempt == 1 and isinstance(e, (requests.ConnectionError, requests.Timeout)):
                    # once more: N143's follow-up was lost to "Connection reset by peer" (25 Oct 2026)
                    log.warning("Telegram send failed (%s) - trying again", why)
                    time.sleep(TG_RETRY_S)
                    continue
                log.error("notification failed (api.telegram.org): %s", why)
                return None
        try:
            return int(r.json()["result"]["message_id"])
        except (AttributeError, ValueError, KeyError, TypeError):
            return -1  # sent, without its id: no thread

    def log_telegram(self, when: str, kind: str, priority: int, hexid: str | None, mid: int | None, segments: list,
                     reply_to: int | None = None) -> None:
        """--telegram-posts: exactly what went to Telegram, one line per message."""
        if self.args.telegram_posts:
            post = {"time": when, "kind": kind, "priority": priority, "hex": hexid, "sent": bool(mid),
                    "message_id": mid if mid and mid > 0 else None, "reply_to": reply_to, "segments": segments,
                    "text": "".join(s.get("text") or s["link"] for s in segments)}
            with open(self.args.telegram_posts, "a", encoding="utf-8") as f:
                f.write(json.dumps(post, ensure_ascii=False) + "\n")

    def past_threads(self) -> dict:
        """The Telegram threads in --telegram-posts (a restart replies to them, and does not repeat a follow-up)."""
        out = {}
        try:
            with open(self.args.telegram_posts, encoding="utf-8") as f:
                for line in f:
                    try:
                        p = json.loads(line)
                        t = datetime.fromisoformat(p["time"].replace("Z", "+00:00")).timestamp()
                    except (ValueError, KeyError):
                        continue
                    h = p.get("hex")
                    if not h or not p.get("message_id") and p.get("kind") not in ("FOLLOW_UP", "THREAD_END"):
                        continue
                    th = out.get(h)
                    if p.get("kind") in ("FOLLOW_UP", "THREAD_END"):
                        if th:
                            th["done"] = True
                    elif th and p.get("reply_to") == th["id"]:
                        th["last"], th["done"], th["n"] = max(th["last"], t), False, th["n"] + 1
                    elif not p.get("reply_to"):
                        out[h] = {"id": p["message_id"], "t": t, "last": t, "n": 1}
        except (OSError, TypeError):
            pass  # no file yet, or ''
        for th in out.values():
            if time.time() - th["last"] > TG_FOLLOWUP_MAX_S:
                th["done"] = True
        return out

    def follow_up(self, hexid: str, when: float, segments: list, image: dict | None = None, image_only: bool = False) -> None:
        """The flight's follow-up, as a reply to its first Telegram message (Monitor.telegram_followups). With `image`
        (tools/flight_image.py) a picture of the flight with this text as its caption, on a thread of its own: reading the
        track and drawing it must not hold up the poll. `image_only`: nothing without the picture (the last message said it)."""
        thread = self.tg_threads.get(hexid)
        if not thread or thread.get("done"):
            return
        thread["done"] = True
        text = "".join(s.get("text") or s["link"] for s in segments)
        log.info("[FOLLOW_UP] %s", text.replace("\n", " "))
        self.console(text.split("\n")[0])
        if image and self.tg_token and self.tg_chat:
            import threading
            threading.Thread(target=self.follow_up_image, args=(hexid, when, segments, image, image_only, thread["id"]),
                             name="flight-image", daemon=True).start()
            return
        mid = self.telegram(segments, thread["id"]) if self.tg_token and self.tg_chat else None
        self.log_telegram(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)), "FOLLOW_UP", 3, hexid, mid,
                          segments, thread["id"])

    def close_thread(self, hexid: str, when: float) -> None:
        """Nothing more to say on this thread, recorded: a restart must not reopen it (past_threads). UX1301 turned back and
        landed at Madrid (DIVERSION, 3 Nov 2026), and the restart 6 h later sent its update from the next leg, in the air."""
        thread = self.tg_threads.get(hexid)
        if thread:
            thread["done"] = True
        self.log_telegram(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)), "THREAD_END", 3, hexid, None, [],
                          thread["id"] if thread else None)

    def follow_up_image(self, hexid: str, when: float, segments: list, image: dict, image_only: bool, reply_to: int) -> None:
        """On its own thread. The picture, with the text as its caption; no picture: the text alone."""
        mid = None
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
            import flight_image
            jpeg = flight_image.flight_jpeg(image["hex"], image["t"], image["alerts"], image["title"], image["sub"],
                                            flight_image.http_get)
            if jpeg:
                mid = self.telegram_photo(jpeg, segments, reply_to)
            else:
                log.info("%s no picture: the flight is not in the feed's trace", hexid)
        except Exception as e:  # a follow-up without its picture, whatever went wrong (never the token: not in these)
            log.warning("%s no picture: %s", hexid, str(e).replace(self.tg_token or "\0", "<token>"))
        if not mid and not image_only:
            mid = self.telegram_direct("sendMessage", self.tg_body(segments, reply_to))
        when_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
        if mid or not image_only:
            self.log_telegram(when_s, "FOLLOW_UP", 3, hexid, mid, segments, reply_to)
        else:
            self.log_telegram(when_s, "THREAD_END", 3, hexid, None, [], reply_to)

    def telegram_photo(self, jpeg: bytes, segments: list, reply_to: int) -> int | None:
        """A picture with the text as its caption (Telegram's limit: 1,024 characters, else the text follows it)."""
        body = self.tg_body(segments, reply_to)
        text = body.pop("text")
        body.pop("disable_web_page_preview", None)
        short = len("".join(s.get("text") or s["link"] for s in segments)) <= 1024
        if short:
            body["caption"] = text
        else:
            body.pop("parse_mode", None)
        body["reply_parameters"] = json.dumps(body["reply_parameters"])
        mid = self.telegram_direct("sendPhoto", body, files={"photo": ("flight.jpg", jpeg, "image/jpeg")})
        if mid and not short:
            self.telegram_direct("sendMessage", self.tg_body(segments, reply_to))
        return mid

    def tg_body(self, segments: list, reply_to: int) -> dict:
        return {"chat_id": self.tg_chat, "text": self.telegram_text(segments), "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}}

    def telegram_direct(self, method: str, body: dict, files: dict | None = None) -> int | None:
        """For the picture's thread: not through self.http, which the poll loop is using. Its message_id, or None."""
        for attempt in (1, 2):
            try:
                r = requests.post(f"https://api.telegram.org/bot{self.tg_token}/{method}", timeout=60, files=files,
                                  **({"data": body} if files else {"json": body}))
                r.raise_for_status()
                return int(r.json()["result"]["message_id"])
            except (requests.RequestException, ValueError, KeyError, TypeError) as e:
                why = str(e).replace(self.tg_token, "<token>")
                if attempt == 1 and isinstance(e, (requests.ConnectionError, requests.Timeout)):
                    time.sleep(TG_RETRY_S)
                    continue
                log.error("notification failed (api.telegram.org): %s", why)
                return None

    def send_post(self, c: dict) -> None:
        """A squawk post (AeroSignals, Squawk Alert) whose aircraft is not in our feeds (Monitor.aero_alerts): the log,
        the console and Telegram, with the post and FR24's page of the flight. Not in --jsonl (no position)."""
        when = datetime.fromtimestamp(c["t"], ZoneInfo("Asia/Jerusalem")).strftime("%H:%M")
        src = c.get("source", "AeroSignals")
        if "from_name" in c or "airline" in c:
            what = (f"{c.get('airline', '')} {c.get('flight', '')} ({c.get('type_name', '?')}) {c.get('from_name', '?')} "
                    f"\u2192 {c.get('to_name', '?')}")
        else:  # Squawk Alert: no route
            what = " / ".join(dict.fromkeys(x for x in [c.get("flight"), *c.get("callsigns", [])] if x)) + (
                f" ({c.get('type_name', '?')}{', ' + c['reg'] if c.get('reg') else ''})")
        text = (f"\U0001f198 Squawk {c['squawk']} ({EMERGENCY_SQUAWKS[c['squawk']].lower()}) reported by {src}: "
                f"{what}, {when} Israel time. Not in our feeds (yet).\n")
        segments = [{"text": text}, {"link": f"{src} post", "url": c["url"]}]
        if c.get("flight"):
            segments += [{"text": " \u00b7 "}, {"link": "FR24 flight",
                                                  "url": f"https://www.flightradar24.com/data/flights/{c['flight'].lower()}"}]
        log.info("[EMERGENCY] (%s) %s| %s", src, text.strip(), c["url"])
        self.console(text.strip())
        if self.tg_token and self.tg_chat:
            mid = self.telegram(segments)
            self.log_telegram(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(c["t"])), "EMERGENCY", 5, None, mid,
                              segments)

    def telegram_wanted(self, rec: dict) -> bool:
        """--telegram-skip kinds are left out, unless the flight also did something not skipped and not resting on its
        positions ("[also: ...]": lost contact after a dive is sent; after a position jump or a course change it is not:
        GPS jamming makes both - N143's position jump and LY844's lost contact went out after a course change, 25 Oct
        2026)."""
        if rec["kind"] == "GPS_SPOOFING":
            # jamming / spoofing is an every-day condition here, not news: the start of an episode,
            # at most one in TG_SPOOF_S, and never the summary at its end
            t = datetime.fromisoformat(rec["time"].replace("Z", "+00:00")).timestamp()
            if " ended: " in rec["message"] or t - self.tg_spoof_t < TG_SPOOF_S:
                return False
            self.tg_spoof_t = t
            return True
        if rec["kind"] not in self.tg_skip:
            return True
        also = re.search(r"\[also: ([^\]]+)\]", rec["message"])
        return bool(also and {k.strip() for k in also.group(1).split(",")} - self.tg_skip - SPOOF_KINDS)

    @staticmethod
    def telegram_text(segments: list) -> str:
        """The announcement's wording (a top-level post) as Telegram HTML, links as labels."""
        return "".join(f'<a href="{html.escape(s["url"])}">{html.escape(s["link"])}</a>' if "link" in s
                       else html.escape(s["text"], quote=False) for s in segments)

    @staticmethod
    def row(rec: dict) -> str:
        """One console line per alert: time (Israel), flight, route if known, alert type."""
        when = datetime.fromisoformat(rec["time"].replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Jerusalem"))
        ident = rec.get("flight") or rec.get("callsign") or rec["hex"].upper()
        ident += f" {rec['airline']}" if rec.get("airline") else ""
        ident += " (military)" if rec.get("military") else ""
        route = f"  {rec['route_text']}" if rec.get("route_text") else ""
        spoof = "".join(f"  [{rec[k]}]" for k in ("spoof", "gps") if rec.get(k))
        return f"{when:%H:%M:%S}  {ident}{route}  {rec['kind']}{spoof}"

    def _post(self, url, **kw) -> bool:
        try:
            self.http.post(url, **kw)
            return True
        except requests.RequestException as e:
            log.error("notification failed (%s): %s", url.split("/")[2], e)
            return False


# --------------------------------------------------------------------------- monitor
class Monitor:
    def __init__(self, args, notifier: Notifier, http: Http, schedule: Schedule | None):
        self.args, self.notifier, self.http, self.schedule = args, notifier, http, schedule
        self.clock = time.monotonic  # cadence (tests and replays substitute their own clocks)
        self.wall = time.time
        self.tracks: dict[str, Track] = {}
        self.state_saved = -1e12  # wall time --state was last written
        self.squawk_due = dict.fromkeys(("7700", "7600", "7500"), -1e12)  # code -> wall time to ask the feeds for it next
        self.squawk_live_at = -1e12      # wall time of the search's liveness check
        self.squawk_dead = False         # the liveness check failed, and that is logged
        self.squawk_elsewhere: dict = {}  # (hex, code) -> wall time logged: squawks that are not ours, once per 3 h
        self.aero_at = -1e12             # wall time AeroSignals' posts were last read
        self.aero_pending: dict = {}     # post uri -> its squawk case, while we look for the aircraft
        self.aero_seen = self.past_aero()  # post ids already announced, or post uris read
        self.sa_at = -1e12               # wall time Squawk Alert's posts were last read
        self.sa_pending: dict = {}       # Squawk Alert post id -> its squawk case, while we look for the aircraft
        self.routes: dict[str, tuple[float, str | None]] = {}
        self.route_failures = 0
        self.routes_off = args.no_routes
        self.standing = None if args.no_routes else StandingData(http, args.standing_data)
        if schedule and self.standing:
            schedule.resolve = self.resolve_airline
        self.last_ok: float | None = None
        self.ok_polls: deque = deque(maxlen=2000)  # (data time, provider) of the local polls answered
        self.local_feed = args.provider  # the provider of the last answered local poll
        self.mil_hexes: set[str] = set()  # military aircraft from feeds without dbFlags (PROVIDERS "mil")
        self.mil_at = -1e9
        for prov in {args.provider, args.fallback_provider, *args.remote_providers, *args.squawk_providers} - {""}:
            cap = PROVIDERS[prov].get("rate_max")
            if cap:  # a feed's own published limit
                http.budgets[PROVIDERS[prov]["base"].split("/")[2]] = Budget(
                    min(args.rate, cap), cap, clock=http.clock, rng=http.rng)
        self.shared_at = 0.0  # data time of the last callsign push to the relay (share_callsigns)
        self.last_count = 0
        self.stats = {}
        self.multi: dict[tuple, bool] = {}   # (provider, kind) -> accepts comma-separated ids
        self.cursor: dict[str, int] = {}     # follow rotation per provider (when > 1 request)
        self.refused: dict[str, tuple] = {}  # provider -> (paused until, pause) after HTTP 401/403 (note_refusal)
        self.last_follow = -1e9
        self.started = self.clock()
        self.starved_warned = -1e9
        self.zones = TurnZones(args.turn_zones)
        self.spoofs: list[dict] = []  # GPS-spoofing episodes (see spoofed())
        self.silent: dict[str, float] = {}  # hex -> last message, aircraft whose silence reached the limit
        self.silences: list[dict] = []      # group silences (see check_lost)
        self.nic_drops: list[dict] = []     # GPS-degraded episodes (see integrity())
        self.protect = args.protect == "israel"
        self.disc_queue: dict[str, list[str]] = {}  # discovery round in progress, per provider
        self.disc_round = -1e9
        self.rotations: dict[str, dict] = {}  # hex -> its next flight from where our departure landed (watch_rotation)
        self.rotation_at = -1e9
        self.home_landings: list[dict] = []  # landings at our airport, for learn_at_home
        self.landed_done: set[str] = set()   # board arrivals learn_at_home has judged
        self.watch_from = 0.0                # data time of the first poll: board landings before it are not judged
        self.traces: dict[str, tuple[float, list]] = {}  # hex -> (clock, parsed recent trace)
        self.trace_left = 0       # trace requests still allowed this cycle
        self.trace_refused = (0.0, 0.0)  # (clock until which the trace host is not asked, last pause s)
        self.noted: dict[tuple, float] = {}  # (hex, key) -> clock of the last log remark (see note)
        self.from_trace = False   # checks are running on reports read from a trace (alert() says so)
        self.gs_from = ""         # where trusted_gs took an MLAT report's speed from
        self.local_seen: dict[str, float] = {}  # the last answered local poll: hex -> position time
        self.shadow: FeederShadow | None = None  # set by main() (--feeder-shadow)
        self.feeder: Feeder | None = None  # set by main() (--feeder): its reports join the local poll
        self.feeder_got: tuple | None = None  # its answer in this poll (FeederShadow reads it too)
        self.feeder_count = 0  # aircraft in its last answer (a sudden drop: its glitch, see poll)
        self.tails: dict[str, dict] = {}  # hex -> the board arrival aviationstack names its aircraft for (AvStack)
        self.tail_found: set = set()  # "<flight>@<board time>" found by its aircraft (tail_match): learn_at_home's line
        self.avstack: AvStack | None = None  # set by main() (AVSTACK_KEY)
        self.avstack_state: dict = {}  # its part of the --state file as read

    # ---- remote queries
    def multi_supported(self, prov: str, kind: str, local: list) -> bool | None:
        """Probe once whether `prov` accepts several ids per request, using 2 live local aircraft.

        Only a clean answer is cached: a 429 or other error says nothing about the API, so the
        probe is retried later (None = not known yet, skip this layer for now)."""
        key = (prov, kind)
        if key in self.multi:
            return self.multi[key]
        vals = []
        for ac in local:
            v = (ac.get("hex") or "").lower() if kind == "hex" else (ac.get("flight") or "").strip()
            if v and v not in vals:
                vals.append(v)
            if len(vals) == 2:
                break
        if len(vals) < 2:
            return True  # nothing to probe with; these readsb APIs normally take lists
        try:
            _, acs = self.fetch(kind, prov, LOW, ids=",".join(vals))
        except requests.HTTPError as e:
            self.note_refusal(prov, e)
            log.debug("%s %s probe failed (%s) - will retry", prov, kind, e)
            return None
        except (requests.RequestException, ValueError) as e:
            log.debug("%s %s probe not sent/failed (%s) - will retry", prov, kind, e)
            return None
        got = {(x.get("hex") or "").lower() if kind == "hex" else (x.get("flight") or "").strip()
               for x in acs}
        ok = all(v in got for v in vals)
        self.multi[key] = ok
        log.info("%s %s lookups: %s", prov, kind,
                 "many ids per request" if ok else "one id per request")
        return ok

    def second_feed(self, err: Exception) -> tuple | None:
        """The local circle from --fallback-provider when --provider did not answer (HTTP 429, cooling
        down, an error): (server time, aircraft, provider), else None. 18 Oct 2026: adsb.lol answered ~110
        of 360 local polls an hour, then none for 2 h twice."""
        prov, a = self.args.fallback_provider, self.args
        if not prov or prov in self.disabled:
            return None
        try:
            server_now, local = self.fetch("point", prov, HIGH, lat=a.lat, lon=a.lon, radius=int(a.radius))
        except requests.HTTPError as e:
            self.note_refusal(prov, e)
            log.info("local poll: %s failed too (%s)", prov, e)
            return None
        except requests.RequestException as e:
            log.info("local poll: %s failed too (%s)", prov, e)
            return None
        if self.local_feed != prov:
            log.info("local poll from %s (%s: %s)", prov, a.provider, err)
        return server_now, local, prov

    def read_mil_list(self) -> None:
        """Military aircraft of the feeds whose answers carry no dbFlags (their "mil" list), every
        MIL_LIST_S: without it a tanker over Israel heard only through adsb.fi is a TOWARD_ISRAEL."""
        if self.clock() - self.mil_at < MIL_LIST_S:
            return
        provs = [p for p in {self.args.fallback_provider, *self.args.remote_providers} - {""}
                 if "mil" in PROVIDERS[p] and p not in self.disabled]
        if not provs:
            return
        self.mil_at = self.clock()
        for prov in provs:
            try:
                _, acs = self.fetch("mil", prov, LOW)
            except requests.HTTPError as e:
                self.note_refusal(prov, e)
                log.debug("%s military list: %s", prov, e)
                continue
            except requests.RequestException as e:
                log.debug("%s military list: %s", prov, e)
                continue
            self.mil_hexes |= {(x.get("hex") or "").lower() for x in acs}
            for t in self.tracks.values():
                t.military = t.military or t.hex in self.mil_hexes

    @property
    def disabled(self) -> set[str]:
        """Providers paused now because they refused us."""
        now = self.clock()
        return {p for p, (until, _) in self.refused.items() if now < until}

    def note_refusal(self, prov: str, e: requests.HTTPError) -> None:
        """HTTP 401 / 403: no lookups on it for TRACE_REFUSED_S, doubling up to TRACE_REFUSED_MAX_S while it goes on
        refusing. It used to be dropped until the restart, from when a 403 meant airplanes.live's permanent refusal:
        api.adsb.lol's 403 3 s after the start of 2 Nov 2026 left followed flights on adsb.fi alone for 22 h."""
        code = e.response.status_code if e.response is not None else 0
        if code in (401, 403) and prov not in self.disabled:
            pause = min(max(2 * self.refused.get(prov, (0, 0))[1], TRACE_REFUSED_S), TRACE_REFUSED_MAX_S)
            self.refused[prov] = (self.clock() + pause, pause)
            log.error("%s refused access (HTTP %s) - no lookups on it for %.0f min", prov, code, pause / 60)

    def remote_query(self, prov: str, kind: str, ids: list[str], local: list,
                     max_requests: int) -> tuple[list, list]:
        """Look up ids (in order) on one provider, while its budget allows.

        Returns (batches, done): [(server_now, aircraft)] and [(server_now, ids answered)].
        Stops at the first 429, refusal or spent budget; the caller resumes later."""
        if not ids or prov in self.disabled:
            return [], []
        multi = self.multi_supported(prov, kind, local)
        if multi is None:
            return [], []
        size = (150 if kind == "hex" else 120) if multi else 1
        out, done = [], []
        for g in list(chunks(ids, size))[:max_requests]:
            try:
                now_r, acs = self.fetch(kind, prov, LOW, ids=",".join(g))
            except Throttled as e:
                log.debug("%s %s lookup deferred: %s", prov, kind, e)
                break
            except requests.HTTPError as e:
                self.note_refusal(prov, e)
                if prov not in self.disabled and (e.response is None or e.response.status_code != 429):
                    log.error("%s query failed (%s): %s", kind, prov, e)
                break
            except (requests.RequestException, ValueError) as e:
                log.error("%s query failed (%s): %s", kind, prov, e)
                break
            out += [(now_r, ac) for ac in acs]
            done.append((now_r, g))
            self.refused.pop(prov, None)
        return out, done

    def watch_rotation(self, t: Track) -> None:
        """Our departure landed at its destination: its aircraft is asked for by hex (rotation_query) while the board
        has an arrival of its airline from there that no aircraft has been found for. A6-AEB flew EY608 TLV -> AUH and
        came back as EY599 on the callsign ETD3QF, which the board's number does not give (24 Nov 2026)."""
        s = t.last
        if not (s and t.callsign and airline_like(t) and self.schedule):
            return
        at = t.sched.other if t.sched and t.sched.direction == "DEP" else ""
        try:
            if not at:
                end = self.destination(t)
                at = ((self.standing.airport_info(end[0]) if end else None) or ("",))[0]
            pos = self.standing.airport_by_iata(at) if self.standing else None
        except requests.RequestException:
            return
        if not re.fullmatch(r"[A-Z0-9]{3}", at or "") or pos and haversine_nm(s.lat, s.lon, pos[1], pos[2]) > DIVERTED_NM:
            return  # (landed elsewhere: its next flight is not the board's from there)
        self.rotations[t.hex] = {"at": at, "airline": t.callsign[:3], "cs": t.callsign,
                                 "until": s.t + ROTATION_WATCH_S, "up": 0.0, "pos": [s.lat, s.lon]}
        log.info("%s landed at %s: watching its next flight for one of the board's arrivals from there", t.label(), at)

    def learn_at_home(self, now: float) -> None:
        """Each board arrival LEARN_WAIT_S after it landed: found on a callsign of the board's (or a learned one), else the one
        landing of its airline within LEARN_TOL_S on a callsign of its own is its callsign - when it is the only one of that
        airline either way (2 x LEARN_TOL_S), and the route data, if it lists one, has the board's origin. Seen on two days,
        learned (Schedule.sighting). One line per arrival ("board arrival ..."): tools/callsign_coverage.py counts them."""
        if not self.schedule:
            return
        self.watch_from = self.watch_from or now
        self.home_landings = [p for p in self.home_landings if now - p["t"] <= 4 * 3600]
        for sf in self.schedule.landed:
            key = f"{sf.flight}@{sf.ts:.0f}"
            if key in self.landed_done or now - sf.ts < LEARN_WAIT_S:
                continue
            self.landed_done.add(key)
            if sf.ts < self.watch_from + LEARN_TOL_S:
                continue  # (landed before we watched)
            when = datetime.fromtimestamp(sf.ts, self.schedule.tz).strftime("%d %b %H:%M")
            mine = [p for p in self.home_landings if p["flight"] == sf.flight and abs(p["t"] - sf.ts) <= 3 * LEARN_TOL_S]
            if mine:
                log.info("board arrival %s from %s, landed %s: found as %s (%s)", sf.flight, sf.other, when,
                         mine[0]["cs"], "learned callsign" if mine[0]["learned"] else
                         "aviationstack's aircraft" if mine[0].get("tail") else "board callsign")
                continue
            air = sf.callsigns[0][:3] if sf.callsigns else ""
            near = [p for p in self.home_landings if not p["flight"] and p["cs"][:3] == air
                    and abs(p["t"] - sf.ts) <= 2 * LEARN_TOL_S]
            rows = [x for x in self.schedule.landed if x.callsigns and x.callsigns[0][:3] == air
                    and abs(x.ts - sf.ts) <= 2 * LEARN_TOL_S]
            try:
                board_origin = (self.standing.airport_by_iata(sf.other) or ("",))[0] if self.standing else ""
            except requests.RequestException:
                board_origin = ""
            if len(near) == 1 and len(rows) == 1 and abs(near[0]["t"] - sf.ts) <= LEARN_TOL_S:
                p = near[0]
                if p["origin"] and board_origin and p["origin"] != board_origin:
                    how = f"{p['cs']} landed then, listed from {p['origin']}: not learned"
                else:
                    how = self.schedule.sighting(sf.flight, p["cs"], sf.ts)
            else:
                how = (f"{len(near)} unknown {air} landings and {len(rows)} board arrivals of it then: not learned"
                       if near else "no landing of its airline heard then")
            log.info("board arrival %s from %s, landed %s: not found on its callsign; %s", sf.flight, sf.other, when, how)

    def rotation_flights(self, r: dict, now: float) -> list:
        """The board's arrivals of `r`'s airline from its airport, due soon, that no aircraft has been found for."""
        if not self.schedule:
            return []
        found = {id(t.sched) for t in self.tracks.values() if t.sched}
        return [sf for sf in self.schedule.flights
                if sf.direction == "ARR" and sf.other == r["at"] and sf.callsigns and sf.callsigns[0][:3] == r["airline"]
                and id(sf) not in found and -3600 <= sf.ts - now <= ROTATION_WATCH_S]

    def refresh_tails(self) -> None:
        """aviationstack's answer of the day (AvStack.refresh): hex -> the board arrivals it names that aircraft for."""
        if not (self.avstack and self.schedule):
            return
        if self.avstack.refresh(self.wall(), self.args.airport, self.schedule.tz) or not self.tails:
            self.tails = {}
            for e in self.avstack.flights:
                self.tails.setdefault(e["hex"], []).append(e)

    def tail_flight(self, e: dict, now: float) -> SchedFlight | None:
        """The board's arrival an aviationstack record names, while its aircraft is worth asking for (TAIL_AHEAD_S before
        its time to TAIL_AFTER_S after) and no aircraft has been found for it."""
        if not self.schedule or not -TAIL_AFTER_S <= e["sched"] - now <= TAIL_AHEAD_S + AVSTACK_TOL_S:
            return None
        key = flight_key(e["flight"])
        for sf in self.schedule.flights:
            if (sf.direction == "ARR" and key in {flight_key(f) for f in (sf.flight, *sf.codeshares)}
                    and abs(sf.ts - e["sched"]) <= AVSTACK_TOL_S
                    and -TAIL_AFTER_S <= sf.ts - now <= TAIL_AHEAD_S):
                if any(t.sched is not None and t.sched.flight == sf.flight and abs(t.sched.ts - sf.ts) < 60
                       for t in self.tracks.values()):
                    return None  # (found: on the board's callsign, a learned one, or by its aircraft)
                return sf
        return None

    def tail_match(self, t: Track, s: Sample) -> None:
        """An aircraft aviationstack names for a board arrival (refresh_tails), in the air on a callsign the board does not
        give, listed to our airport or heading for it, due within TAIL_ETA_S of that row's time at ROTATION_KT: that
        flight. Not learned (Wizz's callsigns change from day to day); its earlier legs of the day are left alone.
        Not when this leg took off more than DIVERTED_NM from the board's origin: another leg, or another aircraft
        flies the row. aviationstack named 9H-WDN for W61559 WAW -> TLV (26 Nov 2026), which flew Warsaw - Tallinn -
        Warsaw: out of Tallinn heading 180 deg it was "toward TLV", 2.7 h late at 450 kt (then within ROTATION_ETA_S),
        and its landing back at Warsaw a DIVERSION on Telegram; W61559 landed at TLV on another aircraft.
        Route data listing the callsign elsewhere is not used: Wizz reuses its callsigns from day to day. On 26 Nov 2026
        4 of the 9 aircraft aviationstack named right were left alone for it - WMT389 (W43257 OTP -> TLV) listed
        LIMJ-LATI, WZZ2SQ LRCV-LIRA, WZZ314 EHEH-LWSK, WUK79 LRBC-EGGW."""
        a = self.args
        if t.sched is not None or s.on_ground or not t.callsign:
            return
        rows = [sf for sf in (self.tail_flight(e, s.t) for e in self.tails.get(t.hex, [])) if sf]
        if not rows:
            return
        prev = t.last
        dep = t.takeoff_pos or ((prev.lat, prev.lon) if prev is not None and prev.on_ground
                                and haversine_nm(prev.lat, prev.lon, s.lat, s.lon) <= TAKEOFF_POS_NM else None)
        if dep and self.standing:
            def elsewhere(sf):
                orig = self.standing.airport_by_iata(sf.other)
                return bool(orig) and haversine_nm(dep[0], dep[1], orig[1], orig[2]) > DIVERTED_NM
            rows = [sf for sf in rows if not elsewhere(sf)]
            if not rows:
                log.debug("%s took off away from the origin of the board's arrival aviationstack names it for",
                          t.label())
                return
        try:
            route = self.standing.route(t.callsign) if self.standing else None
        except requests.RequestException:
            route = None
        route = route if route and route[-1] in (a.airport, a.icao) else None
        toward = s.track is not None and (s.alt or 0) >= ROTATION_MIN_ALT and heading_diff(
            s.track, bearing(s.lat, s.lon, a.lat, a.lon)) <= ROTATION_TOL
        if not (route or toward):
            return
        eta = s.t + self.dist(s) / ROTATION_KT * 3600
        sf = min(rows, key=lambda x: abs(x.ts - eta))
        if abs(sf.ts - eta) > TAIL_ETA_S:
            return
        t.sched = sf
        self.tail_found.add(f"{sf.flight}@{sf.ts:.0f}")
        reg = next((e["reg"] for e in self.tails[t.hex] if flight_key(e["flight"]) == flight_key(sf.flight)), "")
        log.info("%s is %s: the aircraft aviationstack names for it%s (%s)", t.label(), sf.route(a.airport),
                 f" ({reg})" if reg else "", "listed to " + a.airport if route else
                 f"heading {s.track:.0f} deg, toward {a.airport}")

    def rotation_query(self, local_hexes: set, local: list) -> list:
        """One hex request every ROTATION_ASK_S for the aircraft of watch_rotation that may fly an arrival of ours, and
        those aviationstack names for the board's arrivals not found yet (refresh_tails)."""
        now = self.wall()
        for h in [h for h, r in self.rotations.items() if now > r["until"]]:
            log.debug("%s: rotation watch over", h)
            del self.rotations[h]
        self.refresh_tails()
        if not (self.rotations or self.tails) or self.clock() - self.rotation_at < ROTATION_ASK_S:
            return []
        ids = [h for h, r in self.rotations.items() if h not in local_hexes
               and not (h in self.tracks and self.tracks[h].followed) and self.rotation_flights(r, now)]
        ids += [h for h, es in self.tails.items() if h not in local_hexes and h not in ids
                and not (h in self.tracks and self.tracks[h].followed) and any(self.tail_flight(e, now) for e in es)]
        if not ids:
            return []
        self.rotation_at = self.clock()
        for prov in self.args.remote_providers:
            got, done = self.remote_query(prov, "hex", ids, local, 1)
            if done:
                return got
        return []

    def rotation_match(self, t: Track, s: Sample) -> None:
        """A watched aircraft (watch_rotation) in the air on a new callsign, listed to our airport or heading for it:
        the board's arrival of its airline from there due nearest its arrival time. The callsign is learned for that
        board flight (Schedule.learn). Listed elsewhere, or not heading here within CLIMB_OUT_S: another flight."""
        r, a = self.rotations[t.hex], self.args
        cs = t.callsign
        if not cs or cs == r["cs"] or s.on_ground:
            return
        if t.sched or (self.schedule and cs in self.schedule.by_callsign):
            del self.rotations[t.hex]  # the board's own callsign: found as usual
            return
        try:
            route = self.standing.route(cs) if self.standing else None
        except requests.RequestException:
            route = None
        r["up"] = r["up"] or s.t
        if route and route[-1] not in (a.airport, a.icao):
            log.info("%s left %s listed %s: not our arrival", t.label(), r["at"], "-".join(route))
            del self.rotations[t.hex]
            return
        toward = s.track is not None and (s.alt or 0) >= ROTATION_MIN_ALT and heading_diff(
            s.track, bearing(s.lat, s.lon, a.lat, a.lon)) <= ROTATION_TOL
        if not (route or toward):
            if s.t - r["up"] > CLIMB_OUT_S:
                log.info("%s left %s not heading for %s: not our arrival", t.label(), r["at"], a.airport)
                del self.rotations[t.hex]
            return
        eta = s.t + self.dist(s) / ROTATION_KT * 3600
        cands = sorted(self.rotation_flights(r, s.t), key=lambda sf: abs(sf.ts - eta))
        if not cands or abs(cands[0].ts - eta) > ROTATION_ETA_S:
            return
        sf = cands[0]
        t.sched, t.guess = sf, "rotation"  # (learned once near us: check_guess)
        t.guess_from = tuple(r["pos"]) if r.get("pos") else None
        del self.rotations[t.hex]
        log.info("%s is %s: the aircraft of %s, back on a callsign of its own (%s)", t.label(), sf.route(a.airport),
                 r["cs"], "listed to " + a.airport if route else f"heading {s.track:.0f} deg, toward {a.airport}")

    def check_guess(self, t: Track, s: Sample) -> None:
        """A board arrival taken from the aircraft's rotation or a learned callsign (`t.guess`; see ROTATION_DETOUR):
        within --radius of our airport it is that flight (a rotation's callsign learned then); off the way from the board's
        origin (or from where it took off, without the airport's place), or with the board's own callsign heard on another
        aircraft, it is not: dropped, and the callsign unlearned.
        Not in an emergency."""
        sf, a = t.sched, self.args
        if not (t.guess and sf and self.schedule) or s.on_ground:
            return
        d = self.dist(s)
        if d <= a.radius:
            if t.guess == "rotation":
                self.schedule.learn(sf, t.callsign, self.wall())
                log.info("%s within %.0f nm of %s: %s learned for %s", t.label(), d, a.airport, t.callsign, sf.flight)
            t.guess = ""
            return
        if self.in_emergency(t):
            return
        why = ""
        if any(o is not t and o.sched is sf and not o.guess for o in self.tracks.values()):
            why = "the board's callsign is heard on another aircraft"
        else:
            try:
                orig = self.standing.airport_by_iata(sf.other) if self.standing else None
            except requests.RequestException:
                orig = None
            orig = orig[1:] if orig else t.guess_from or t.takeoff_pos  # (else where it landed / took off)
            if orig:
                line = haversine_nm(orig[0], orig[1], a.lat, a.lon)
                way = haversine_nm(orig[0], orig[1], s.lat, s.lon) + d
                if line > 0 and way > ROTATION_DETOUR * line:
                    why = f"off the way from {sf.other} ({way / line:.2f} x the straight line)"
        if not why:
            return
        log.info("%s is not %s: %s%s", t.label(), sf.route(a.airport), why,
                 f"; {t.callsign} unlearned" if t.guess == "learned" else "")
        self.schedule.unlearn(sf, t.callsign)
        t.sched, t.guess = None, ""
        self.unfollow(t, "not ours")

    def follow(self, local_hexes: set, local: list) -> list:
        """One combined hex request per --follow-interval for followed flights not in the local circle.

        Hot flights (alerted within --hot-minutes) are asked for every cycle, so the critical
        minutes of an incident are seen at the local poll's resolution."""
        a = self.args
        ids = [h for h, t in self.tracks.items() if t.followed and h not in local_hexes][:a.follow_max]
        hot = [h for h in ids if self.hot(self.tracks[h])]
        due = self.clock() - self.last_follow >= a.follow_interval
        if not ids or not (due or hot):
            return []
        batches, sent = [], False
        for prov in a.remote_providers:
            if due:
                rest = [h for h in ids if h not in hot]
                start = self.cursor.get(prov, 0) % len(rest) if rest else 0
                order = hot + rest[start:] + rest[:start]
            else:
                order = hot
            got, done = self.remote_query(prov, "hex", order, local, a.remote_budget)
            batches += got
            for now_r, g in done:
                sent = True
                self.cursor[prov] = self.cursor.get(prov, 0) + len([h for h in g if h not in hot])
                for h in g:
                    if h in self.tracks:
                        self.tracks[h].last_query = max(self.tracks[h].last_query, now_r)
        if sent and due:
            self.last_follow = self.clock()
        elif due and not sent and (self.clock() - max(self.last_follow, self.starved_warned) > 10 * a.follow_interval
              and self.clock() - self.started > 10 * a.follow_interval):
            self.starved_warned = self.clock()
            log.warning("follow requests starved for %.0fs: the feed allows only ~%.1f req/min "
                        "from this IP and the local poll comes first",
                        self.clock() - max(self.last_follow, self.started),
                        self.http.budget(PROVIDERS[a.remote_providers[0]]["base"].split("/")[2]).rate)
        return batches

    def discover(self, local: list) -> list:
        """Search scheduled flights globally by callsign.

        A round (every --discovery-interval) queues the whole search list per provider, and is
        worked off as fast as the request budget allows: in one cycle with a generous budget,
        over several cycles after 429s."""
        a = self.args
        if not self.schedule:
            return []
        if not any(self.disc_queue.values()):
            if self.clock() - self.disc_round < a.discovery_interval:
                return []
            exclude = {id(t.sched) for t in self.tracks.values() if t.followed and t.sched and not t.guess}
            wanted = self.schedule.search_order(self.wall(), exclude, a.departed_max_h)
            self.disc_round = self.clock()
            self.disc_queue = {p: list(wanted) for p in a.remote_providers if p not in self.disabled}
            log.debug("discovery round: %d callsigns", len(wanted))
        batches = []
        for prov, queue in self.disc_queue.items():
            if prov in self.disabled:
                queue.clear()
                continue
            got, done = self.remote_query(prov, "callsign", queue, local, a.remote_budget)
            batches += got
            del queue[:sum(len(g) for _, g in done)]
        return batches

    # ---- data
    def fetch(self, kind: str, provider: str | None = None, priority: str = HIGH, **fmt):
        name = provider or self.args.provider
        p = PROVIDERS[name]
        data = self.http.get_json(p["base"] + p[kind].format(**fmt), priority)
        now = data.get("now")
        server_now = now / 1000 if now and now > 1e11 else (now or self.wall())
        acs = data.get("ac") or data.get("aircraft") or []
        for ac in acs:
            ac["_feed"] = name
        return float(server_now), acs

    def lookup_routes(self, tracks: list[Track]) -> None:
        """Route (origin..destination) per callsign, from the standing data; at most a few new
        files per cycle, on spare request budget."""
        if self.routes_off or not self.standing:
            return
        now = self.wall()
        loaded = len(self.standing.files)
        for t in tracks:
            cs = t.callsign
            if not cs or (cs in self.routes and now - self.routes[cs][0] < ROUTE_TTL):
                continue
            if self.standing.remote and len(self.standing.files) - loaded >= ROUTE_FILES_PER_CYCLE:
                return  # the rest next cycle: downloads are 1.1 s apart and must not hold up the poll
            try:
                if airline_like(t):  # airline names / IATA codes for alerts: one file, first
                    self.standing.airline(cs[:3], fetch=True)
                codes = self.standing.route(cs)
                for icao in codes or []:
                    self.standing.airport(icao)  # warm the position cache for both ends and any stop
                self.route_failures = 0
            except Throttled:
                return  # try again next cycle
            except requests.RequestException as e:
                self.route_failures += 1
                log.debug("route lookup failed: %s", e)
                if self.route_failures >= 3:
                    self.routes_off = True
                    log.info("route lookups failed %d times in a row - disabled for this run "
                             "(flight board and heuristics still classify traffic)", self.route_failures)
                return
            self.routes[cs] = (now, "-".join(codes) if codes else None)

    def resolve_airline(self, iata: str) -> str | None:
        try:
            return self.standing.airline_by_iata(iata, self.args.icao)
        except requests.RequestException as e:  # incl. Throttled: tried again at the next board refresh
            log.debug("airline %s not resolved: %s", iata, e)
            return None

    def airline_name(self, t: Track) -> str | None:
        info = self.standing.airline(t.callsign[:3]) if self.standing and airline_like(t) else None
        return info[0] if info else None

    def flight_number(self, t: Track) -> str | None:
        """IATA flight number: from the board, the built-in airline map, or the airline list."""
        if t.sched:
            return t.sched.flight
        flight = iata_flight(t.callsign)
        m = re.fullmatch(r"([A-Z]{3})0*(\d{1,4})", t.callsign or "")
        if not flight and m and self.standing:
            info = self.standing.airline(m.group(1))
            flight = info[1] + m.group(2) if info and re.fullmatch(r"[A-Z0-9]{2}", info[1] or "") else None
        return flight

    def route_text(self, t: Track, traffic: str, route: str | None) -> str | None:
        """Readable route for announcements: "Dubai (DXB) -> TLV", "Budapest -> Tel Aviv"."""
        known = (t.callsign in self.routes and self.routes[t.callsign][1]) or None
        if t.sched and t.sched.other not in ("", "?"):
            name = t.sched.other_name.title() if t.sched.other_name else ""
            other = f"{name} ({t.sched.other})" if name and name.upper() != t.sched.other else t.sched.other
            return (f"{other} → {self.args.airport}" if t.sched.direction == "ARR"
                    else f"{self.args.airport} → {other}")
        route = known if t.sched else (route or known)
        if not route:
            return None
        names = []
        for code in route.split("-"):
            info = self.standing.airport_info(code) if self.standing else None
            names.append(info[1] or info[0] or code if info else code)
        return " → ".join(names)

    def route_ends(self, t: Track) -> list[tuple[str, float, float]]:
        """[(icao, lat, lon)] for the first and last airport of the flight's known route, if the
        flight is plausibly on it: crowd-sourced routes can be stale or belong to another leg, so a
        route is ignored while the aircraft is far off the corridor between its ends."""
        route = self.routes.get(t.callsign, (0, None))[1]
        if not route or not self.standing:
            return []
        out = []
        for icao in dict.fromkeys(route.split("-")[:1] + route.split("-")[-1:]):
            try:
                pos = self.standing.airport(icao)
            except requests.RequestException:
                pos = None
            if pos:
                out.append((icao, *pos))
        s = t.last
        if len(out) == 2 and s:
            (_, olat, olon), (_, dlat, dlon) = out
            length = haversine_nm(olat, olon, dlat, dlon)
            detour = haversine_nm(olat, olon, s.lat, s.lon) + haversine_nm(s.lat, s.lon, dlat, dlon) - length
            if detour > max(250, 0.3 * length):
                return []
        return out

    def dist(self, s: Sample) -> float:
        return haversine_nm(self.args.lat, self.args.lon, s.lat, s.lon)

    def classify(self, t: Track) -> tuple[str, str | None]:
        a = self.args
        if t.rose_home and self.arriving(t):
            # it took off from here still sending its arrival's callsign (or one listed inbound): 4X-AGY landed
            # at TLV as AIZ804, became AIZ802 (route LLER-LLBG) on the ground and left for Ramon with it - "TLV
            # arrival heading 185 deg, 151 deg away from TLV" over the Dead Sea (20 Oct 2026); AIZ807 26 min later
            return "DEP?", None
        if t.sched:
            return t.sched.direction, t.sched.route(a.airport)
        route = self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None
        codes = {a.airport, a.icao}
        if route:
            parts = route.split("-")
            if parts[-1] in codes:
                return "ARR", route
            if parts[0] in codes:
                return "DEP", route
            return ("VIA" if codes & set(parts) else "OVR"), route
        s = t.last  # no route known: crude heuristic near the airport
        if s and s.vrate is not None and s.alt is not None and s.alt < 15000 and self.dist(s) < 40:
            if s.vrate < -300:
                return "ARR?", None
            if s.vrate > 300:
                return "DEP?", None
        return "?", None

    def arriving(self, t: Track) -> bool:
        """Board or route data say it arrives here."""
        if t.sched:
            return t.sched.direction == "ARR"
        route = self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None
        return bool(route) and route.split("-")[-1] in (self.args.airport, self.args.icao)

    # ---- main step
    def poll(self) -> None:
        a = self.args
        if self.schedule:
            self.schedule.refresh_if_due()

        self.trace_left = a.trace_per_cycle
        # the private feeder (--feeder): its own reception, merged into the local circle; it carries the cycle alone
        # when neither aggregator answers (adsb.lol refused ~2 of 3 polls an hour on 18 Oct 2026, none for 2 h twice)
        self.feeder_got = self.feeder.read() if self.feeder is not None else None
        # 1) local circle every cycle, top priority - failure here aborts the cycle (after the fallback)
        try:
            server_now, local = self.fetch("point", priority=HIGH, lat=a.lat, lon=a.lon,
                                           radius=int(a.radius))
            feed = a.provider
        except requests.RequestException as e:
            got = self.second_feed(e)
            if got is None and self.feeder_got is None:
                self.fallback(self.watch_list())
                raise
            if got is None:
                if self.local_feed != FEEDER:
                    log.info("local poll from the private feeder alone (%s: %s)", a.provider, e)
                got = (self.feeder_got[0], [], FEEDER)
            server_now, local, feed = got
        if feed != self.local_feed and feed == a.provider:
            log.info("local poll from %s again", feed)
        self.local_feed = feed
        self.local_seen = {}  # hex -> position time in the aggregator's answer (FeederShadow compares)
        for ac in local:
            if ac.get("lat") is not None and ac.get("hex"):
                self.local_seen[ac["hex"].lower()] = server_now - float(ac.get("seen_pos", ac.get("seen", 0)) or 0)
        agg_count = len(local)
        mine = []
        if self.feeder_got is not None:
            mine = self.feeder.fresh(self.feeder_got, lambda h: h not in self.local_seen and not (
                h in self.tracks and self.tracks[h].actype))
            local = local + mine
        self.read_mil_list()
        batches = [(server_now, ac) for ac in local if ac.get("_feed") != FEEDER]
        batches += [(self.feeder_got[0], ac) for ac in mine]
        local_hexes = {(ac.get("hex") or "").lower() for ac in local}

        # 2) follow known TLV flights wherever they are (own, slower cadence)
        # 3) discover scheduled flights not seen yet (searched globally by callsign)
        # Remote layers may ask several networks: coverage differs a lot outside Israel.
        batches += self.follow(local_hexes, local)
        batches += self.discover(local)
        batches += self.rotation_query(local_hexes, local)  # our departures' aircraft, for their way back
        batches += self.aerosignals(local)  # a squawk reported on Bluesky: its aircraft
        batches += self.squawk_search(local_hexes)  # a squawk anywhere, from the feeds themselves
        batches += self.squawkalert(local, local_hexes)  # a squawk reported on Mastodon: its aircraft, if ours

        # merge (same aircraft may come from several queries) and update tracks
        latest: dict[str, tuple] = {}
        agg_heard: dict[str, float] = {}
        for now_r, ac in batches:
            parsed = parse_aircraft(ac, now_r)
            if not parsed:
                continue
            if ac.get("_feed") != FEEDER:
                agg_heard[parsed[0]] = max(agg_heard.get(parsed[0], 0.0), parsed[1])
            prev = latest.get(parsed[0])
            if prev is None:
                latest[parsed[0]] = (parsed, ac)
            elif FEEDER in (ac.get("_feed"), prev[1].get("_feed")) and ac.get("_feed") != prev[1].get("_feed"):
                # the feeder and an aggregator: the newer position, heard at the later of the two (a message after
                # a position may carry nothing but the time it was heard)
                heard = max(parsed[1], prev[0][1])
                parsed, ac = (parsed, ac) if parsed[2].t > prev[0][2].t else (prev[0], prev[1])
                latest[parsed[0]] = ((parsed[0], heard, parsed[2]), ac)
            elif parsed[1] > prev[0][1]:
                latest[parsed[0]] = (parsed, ac)

        updated: list[tuple[Track, Sample | None, dict]] = []
        for (hexid, msg_t, sample), ac in latest.values():
            t = self.tracks.get(hexid)
            if t is None:
                t = self.tracks[hexid] = Track(hexid)
            self.new_callsign(t, (ac.get("flight") or "").strip(), msg_t)
            t.reg = ac.get("r") or t.reg
            t.actype = ac.get("t") or t.actype
            t.category = ac.get("category") or t.category
            t.military = t.military or bool(int(ac.get("dbFlags") or 0) & 1) or hexid in self.mil_hexes
            t.feed = ac.get("_feed", "")
            t.agg_heard = max(t.agg_heard, agg_heard.get(hexid, 0.0))
            t.last_msg = max(t.last_msg, msg_t)
            if self.schedule and t.callsign in self.schedule.by_callsign:
                was = t.sched
                t.sched = None if t.callsign == t.flown_cs else self.schedule.by_callsign[t.callsign]
                got = self.schedule.learned.get(t.sched.flight) if t.sched else None
                if got and got[0] == t.callsign:
                    got[1] = self.wall()  # (still flying it: kept LEARNED_KEEP_S from now)
                    t.guess = t.guess if t.sched is was else "learned"
                else:
                    t.guess = ""
            if hexid in self.rotations:
                self.rotation_match(t, sample)
            self.check_guess(t, sample)
            if hexid in self.tails:
                self.tail_match(t, sample)
            prev = t.last
            # GPS and barometric altitude differ by hundreds of feet (4XDAN, 10 Oct 2026: +500-600):
            # a GPS value among barometric ones is a fake step. Converted with this aircraft's offset.
            geom, baro = ac.get("alt_geom"), ac.get("alt_baro")
            if isinstance(geom, (int, float)) and isinstance(baro, (int, float)):
                t.geo_offset = geom - baro
            if sample.geo and t.geo_offset is not None:
                sample.alt = int(sample.alt - t.geo_offset)
            label = (self.spoofed(t, sample) or self.integrity(t, sample)  # a fake / untrustworthy
                     or self.unreal_ground(t, sample))
            self.settle_turn(t, sample, label)
            if not label and (prev is None or sample.t > prev.t + 0.5):  # position is kept out of the track
                t.samples.append(sample)
            updated.append((t, prev, ac, label))

        self.lookup_routes([t for t, *_ in updated])
        # hot flights outside the circle: the follow request gives one report per --follow-interval at
        # best (FZ1073's 5-s wobble fell between them); their trace has every report
        self.fallback([t for t in self.tracks.values() if self.hot(t) and t.hex not in local_hexes
                       and not t.lost and self.clock() - self.traces.get(t.hex, (-1e9,))[0] >= 30])

        for t, prev, ac, spoofed in updated:
            if (t.hex in self.rotations or t.hex in self.tails and t.sched is None) and not t.followed \
                    and t.hex not in local_hexes:
                continue  # asked for only to see its next callsign: no checks on a flight that may not be ours
            self.check_track(t, prev, ac, spoofed, server_now)
        self.aero_alerts()
        self.squawkalert_alerts()
        self.check_stops(server_now)
        self.learn_at_home(server_now)
        for t in self.tracks.values():
            if t.turn_held and server_now - t.turn_held[1].t > TURN_HOLD_MAX_S:
                self.settle_turn(t, None, "")  # nothing heard since: sent
        self.telegram_followups(server_now)

        # Don't declare mass "lost contact" after a feed glitch; after our own outage, see check_lost.
        # Each feed against its own last answer (the feeder hears a fraction of the aggregator's circle).
        feed_ok = True
        if feed != FEEDER:
            if self.last_count > 10 and agg_count < 0.5 * self.last_count:
                feed_ok = False
                log.warning("feed returned %d aircraft (was %d) - skipping lost-contact check",
                            agg_count, self.last_count)
            self.ok_polls.append((server_now, feed))
            self.last_count = agg_count
        if self.feeder_got is not None:
            if self.feeder_count > 10 and len(mine) < 0.5 * self.feeder_count:
                feed_ok = False
                log.warning("the private feeder returned %d aircraft (was %d) - skipping lost-contact check",
                            len(mine), self.feeder_count)
            self.ok_polls.append((self.feeder_got[0], FEEDER))
            self.feeder_count = len(mine)
        if feed_ok:
            self.check_lost(server_now)
        self.end_spoofs(server_now)

        self.last_ok = server_now
        self.share_callsigns(server_now)
        # (one that has flown its callsign's leg is kept as long: KL462 TLV -> OTP landed at Bucharest, was dropped
        # 30 min later, then found again on its way on to Amsterdam as KL462 bound for OTP - a DIVERSION, 27 Oct 2026)
        self.tracks = {h: t for h, t in self.tracks.items()
                       if server_now - t.last_msg < (3 * 3600 if t.followed or t.flown_cs else 1800)}
        b = self.http.budget(PROVIDERS[a.provider]["base"].split("/")[2])
        self.stats = {"local": len(local_hexes - {""}), "followed": sum(t.followed for t in self.tracks.values()),
                      "hot": sum(t.followed and self.hot(t) for t in self.tracks.values()),
                      "followed_lost": sum(t.followed and t.follow_why == "LOST_CONTACT" for t in self.tracks.values()),
                      "scheduled": len(self.schedule.flights) if self.schedule else 0,
                      "rate": b.rate}

    def end_leg(self, t: Track, d: float, unseen: bool = False) -> None:
        """A landing (seen at taxi speed, or `unseen`: see MISSED_LANDING_S) `d` nm from our airport ends
        the leg: its next flight must not inherit it - an arrival turning around as a departure was
        reported as RETURNED (LOT7MA -> LOT4CG at TLV, 6 Oct 2026). A board departure that landed away
        from our airport (an arrival at it) has flown: the same callsign later is its next flight -
        ELY353 (TLV -> MUC, 18 Oct 2026) climbed out of Munich still as ELY353 and was "heading back to TLV"."""
        kind = self.classify(t)[0]
        if kind == "DEP" and d > 15:
            self.watch_rotation(t)
        if d <= 15 and kind not in ("DEP", "DEP?") and t.callsign and t.last and airline_like(t):
            sf = t.sched if t.sched and t.sched.direction == "ARR" else None
            route = self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None
            self.home_landings.append({
                "cs": t.callsign, "t": t.last.t, "flight": sf.flight if sf else "",
                "learned": bool(sf and self.schedule and (self.schedule.learned.get(sf.flight) or [""])[0] == t.callsign),
                "tail": bool(sf) and f"{sf.flight}@{sf.ts:.0f}" in self.tail_found,
                "origin": route.split("-")[0] if route else ""})
        if kind == "ARR" and d <= 15:  # (where its next flight may well go back to: back_to_prev)
            t.prev_from = self.other_end(t, "ARR")
        if kind in ("DEP", "ARR") and (kind == "DEP") == (d > 15):
            t.flown_cs, t.sched = t.callsign, None  # (the board row, or the route data's direction)
        t.was_airborne, t.max_dist, t.route_dir, t.max_alt, t.left_home = False, 0.0, 0, 0, d < 15
        t.rose_home = False
        t.orig_first, t.orig_max, t.orig_left, t.came_from = -1.0, 0.0, False, False
        t.takeoff_pos, t.status_at, t.status_seen = None, 0.0, ""
        if unseen:
            t.takeoff, t.leg_start = 0.0, t.last.t
        t.left_at = 0.0
        if not t.stop_wait:  # (an early stop: still followed, to see it leave - check_stops)
            self.unfollow(t, "landed")

    def was_landing(self, t: Track, p: Sample) -> bool:
        """Our departure last heard (`p`) descending low near its own destination. BBG112 TLV -> LCA (4 Nov 2026): last heard
        at 1,425 ft 7 nm from Larnaca, heard again 2.4 h later at FL380 flying on to Vienna on the same callsign. With the
        monitor down for part of that it had averaged 156 kt, over MISSED_LANDING_KT, and Vienna was a DIVERSION."""
        if (p.alt or 0) >= LANDED_LOW_ALT or (p.vrate or 0) > 0 or self.classify(t)[0] != "DEP":
            return False
        dest = self.destination(t)
        return bool(dest) and haversine_nm(p.lat, p.lon, dest[1], dest[2]) <= DIVERTED_NM

    def light(self, t: Track, route: str | None = None) -> bool:
        """Light / private aircraft: not military (their own class), not an airliner's type, not on the board, no route
        data - bizjets, survey and training flights, air taxis, jump planes, whatever their callsign looks like (BDK12
        and HEZ652 have airline-style ones). By type only, not the wake category: A3 covers big bizjets (G550, Global)
        too, and BDK12 / BDK04 (738685, survey lines west of Israel at FL350-440, no type in the feed) sent A3 - 16
        Telegram messages on 22 Oct 2026 and 19 on 28 Oct, the rule never applied."""
        return not (t.military or LARGE_TYPES.fullmatch(t.actype or "") or t.sched or route)

    def flight_class(self, t: Track, route: str | None = None) -> str:
        """The row of PUBLISH this flight reads."""
        return "military" if t.military else "private" if self.light(t, route) else "airliner"

    def unfollow(self, t: Track, why: str) -> None:
        """Its flight is over (landed, or a new callsign on the ground): no longer followed, unless hot. It is
        followed again when the board or the route data make its next leg ours (check_track). A6-AEO flew EY596
        TLV -> AUH, then ETD238 to Bangalore still followed: its approach turn there was a "course reversal
        2,594 nm E of TLV" (22 Oct 2026); 156 aircraft were followed that afternoon."""
        if t.followed and not self.hot(t):
            t.followed, t.follow_why = False, ""
            log.info("%s %s: no longer followed", t.label(), why)

    def new_callsign(self, t: Track, new: str, now: float) -> None:
        """Take up the callsign the feed reports. A changed one waits CALLSIGN_HOLD s, and is refused
        while another aircraft heard now sends it: on 12 Oct 2026 adsb.lol gave 4X-ABG (ISR046, Eilat
        -> TLV) the callsign ISR723 for 55 s - 4X-ABF's, the Budapest departure, tracked at that
        moment - and the arrival was a "departure turning back"; earlier ISR050 for 100 s (OFF_COURSE).
        A change starts a new leg: the board flight, the learned route direction, how far it had been
        and the course history belong to the old callsign. ELY5120 landed unseen, was ELY5101 on the
        ground 2 h later and "returned" (147 nm from the arrival); QTR79Q -> QTR52X and MEA305 ->
        MEA312 at Beirut kept the old leg's direction; TVF3452 left TLV as TVF55BJ still bound to
        the arrival's board row, "flying away from TLV" (all 12 Oct 2026)."""
        if not new or new == t.callsign:
            t.cs_pending = None
            return
        if t.callsign:
            if any(o is not t and o.callsign == new and abs(now - o.last_msg) < CALLSIGN_HOLD
                   for o in self.tracks.values()):
                if not t.cs_pending:
                    log.info("%s reported as %s, which another aircraft is sending - ignored", t.label(), new)
                t.cs_pending = (new, 1e18)
                return
            if not t.cs_pending or t.cs_pending[0] != new or t.cs_pending[1] > now:
                t.cs_pending = (new, now)
                return
            if now - t.cs_pending[1] < CALLSIGN_HOLD:
                return
            log.info("%s is now %s: a new leg", t.label(), new)
            t.flown_cs = ""
            t.left_home = t.left_home and bool(t.last) and not t.last.on_ground  # (same flight: LOT6ME -> LOT6212)
            t.rose_home = t.rose_home and bool(t.last) and not t.last.on_ground
            t.sched, t.route_dir, t.was_airborne, t.max_dist, t.leg_start = None, 0, False, 0.0, now
            t.max_alt, t.orig_first, t.orig_max, t.orig_left = 0, -1.0, 0.0, False
            t.came_from = bool(t.last) and not t.last.on_ground  # (its previous flight, under another callsign)
            t.takeoff_pos = t.takeoff_pos if t.last and not t.last.on_ground else None
            t.stop_wait = None  # a stop's deadline is the old callsign's board row: IB1873 at Athens became IBS18AB
            #                     there, then "too late to land by its scheduled ?" 6 min later (2 Nov 2026)
            if t.last and t.last.on_ground:  # (a change in the air is the same flight: LOT6ME -> LOT6212)
                self.unfollow(t, f"is {new} on the ground")
        t.callsign, t.cs_pending = new, None

    def check_track(self, t: Track, prev: Sample | None, ac: dict, spoofed: str, server_now: float) -> None:
        """Every check on a track's newest report (from a poll, or one our polls missed - backfill)."""
        a = self.args
        s = t.last
        if t.lost_pending and server_now - t.last_msg < a.lost_after:
            log.info("%s heard again within --lost-confirm: not lost", t.label())
            t.lost_pending = 0.0
            self.silent.pop(t.hex, None)
        if spoofed:
            # Squawks are not GPS: still checked. Barometric altitude is not GPS either, but a
            # report is only "spoofed" while that altitude is steady (see spoofed()), so a real
            # dive or climb never lands here and goes through the vertical-rate check.
            if t.lost and server_now - t.last_msg < a.lost_after:
                t.lost = False
                if t.lost_alerted:
                    self.alert(t, "CONTACT_RESTORED", f"heard again ({spoofed})")
            self.check_emergency(t, ac)
            return
        if s is None:
            return
        d = self.dist(s)
        if prev is not None and not prev.on_ground and s.t - prev.t >= MISSED_LANDING_S:
            moved = haversine_nm(prev.lat, prev.lon, s.lat, s.lon)
            if moved / ((s.t - prev.t) / 3600) < MISSED_LANDING_KT or self.was_landing(t, prev):
                log.info("%s heard again after %.0f min, %.0f nm on: it landed in between - a new leg",
                         t.label(), (s.t - prev.t) / 60, moved)
                self.landed_unseen(t, prev, s)
                self.end_leg(t, min(self.dist(prev), d), unseen=True)
        kind, route = self.classify(t)
        if kind == "ARR":
            orig = self.other_end(t, "ARR")
            if orig:
                od = haversine_nm(s.lat, s.lon, orig[1], orig[2])
                t.orig_first = od if t.orig_first < 0 else t.orig_first
                t.orig_max = max(t.orig_max, od)
                # (on the ground before its take-off, not its landing there: 4X-ABT flew Madrid -> Malaga as ISR152
                # (6H152 AGP -> TLV) and its touch-down at Malaga was "seen leaving it" - a DIVERSION, 20 Oct 2026)
                t.orig_left = t.orig_left or od <= 30 and (s.on_ground and not t.was_airborne
                                                           or (s.alt or 0) < 10000 and (s.vrate or 0) > 300)
                t.came_from = t.came_from or od > 30 and s.on_ground and not t.was_airborne  # (ISR152 at Madrid)
        if not t.followed and (kind in CONFIRMED or (kind == "DEP?" and d < 15 and airline_like(t))):
            t.followed = True
            t.follow_why = "airport"
            log.info("following %s (%s %s)", t.label(), kind, route or "")
        if t.lost and server_now - t.last_msg < a.lost_after:
            t.lost = False
            if t.lost_alerted:
                self.alert(t, "CONTACT_RESTORED", f"heard again at {s.alt} ft")
        if (t.followed and not t.lost and d > a.radius and kind not in CONFIRMED
                and t.alerted and {k.split(":")[0] for k in t.alerted} <= {"LOST_CONTACT", "CONTACT_RESTORED"}):
            # followed only for a lost contact, heard again and gone from our circle, not ours: QR1436 (no route) lost
            # over Sinai, then its approach turn at Doha was a "course reversal 979 nm E of TLV"; NJE417A's at
            # Rotterdam the same (25 Oct 2026)
            self.unfollow(t, "back in contact and out of the circle, not our airport's")
        if (s.on_ground or (s.alt or 0) < 3000) and nearest_airport(s.lat, s.lon, israeli=True)[1] < 8:
            t.israeli = True
        if ((s.on_ground or (s.alt or 0) < 3000) and d < 8
                or len(t.samples) <= 2 and d < 30 and (s.alt or 0) < 10000 and (s.vrate or 0) > 300):
            t.left_home = True  # (or first heard climbing out: RYR6VV at 5,600 ft 6 nm from Nador)
        elif (len(t.samples) <= 2 and not t.left_home and d > AWAY_CLIMB_NM and self.classify(t)[0] == "DEP"
              and (not s.on_ground and (s.alt or 0) < 25000 and (s.vrate or 0) > 300 or self.leg_over(t, s)
                   or self.heard_heading_home(t, s, ac))):
            # first heard climbing far from our airport: it took off there, another leg on our departure's callsign.
            # W46404 (9H-WZR, board TLV -> MXP) first heard after a restart climbing out near Rome at FL197, flying on
            # to Romania: two TURNING_BACK "1,223 nm out and closing" (26 Oct 2026). (At cruise it may be ours: the
            # squawk replay's departures are often first heard far out at cruise, SWA512 362 nm from Honolulu)
            how = ("after its board leg should have landed" if self.leg_over(t, s) else
                   "heading back after its board leg could have been flown" if self.heard_heading_home(t, s, ac) else "climbing")
            t.flown_cs, t.sched = t.callsign, None
            t.takeoff_pos = t.takeoff_pos or (s.lat, s.lon)
            log.info("%s first heard %s at %s ft %.0f nm from %s: another leg on our departure's callsign",
                     t.label(), how, s.alt, d, self.args.airport)
        elif (len(t.samples) <= 2 and not t.left_home and d > AWAY_CLIMB_NM and s.on_ground and not t.was_airborne
              and self.classify(t)[0] == "DEP"):
            t.ground_far = (s.lat, s.lon)
        elif t.ground_far and not s.on_ground:
            if (t.sched and self.classify(t)[0] == "DEP" and haversine_nm(s.lat, s.lon, *t.ground_far) <= TAKEOFF_POS_NM
                    and self.leg_over(t, s, 0)):
                # first heard on the ground far away, it takes off there after its whole board leg could have been
                # flown (at STOP_KT; leg_over's LEG_OVER_S is for one first heard in the air): another leg. W46404
                # (9H-WBB, TLV -> MXP due 18:58 IST) on the ground at Rome at 22:29, out at 22:34 heading NE, 22 min
                # before leg_over: TURNING_BACK "1,212 nm out and closing" (6 Nov 2026)
                t.flown_cs, t.sched = t.callsign, None
                t.takeoff_pos = t.takeoff_pos or t.ground_far
                log.info("%s took off %.0f nm from %s, where it was first heard, after its board leg: another leg on "
                         "our departure's callsign", t.label(), d, self.args.airport)
            t.ground_far = None
        amm = haversine_nm(s.lat, s.lon, *REGION_AIRPORTS["AMM"][:2])
        if (s.on_ground and amm < 5) or (len(t.samples) <= 2 and amm < 15 and (s.alt or 0) < 8000
                                         and (s.vrate or 0) > 300):
            t.amm_dep = s.t  # (first heard climbing out: the ground at Amman is often not covered)
        if s.on_ground or (len(t.samples) <= 2 and (s.alt or 0) < 8000 and (s.vrate or 0) > 300):
            for code, (alat, alon, israeli) in REGION_AIRPORTS.items():
                if not israeli and haversine_nm(s.lat, s.lon, alat, alon) < (5 if s.on_ground else 15):
                    t.region_dep = (s.t, code)
                    break
        t.amm_near = (t.amm_near or s.t) if amm <= AMM_LOCAL_NM else 0.0
        if s.on_ground and (s.gs is None or s.gs < 50):
            t.takeoff = 0.0
        elif not s.on_ground and not t.takeoff and not t.was_airborne and (s.alt or 0) < TAKEOFF_MAX_ALT and (
                (prev is not None and prev.on_ground and s.t - prev.t <= TAKEOFF_MAX_GAP_S)
                or (prev is None and (s.alt or 0) < 2000 and (s.vrate or 0) > 0)):
            # (on the ground before a gap in our polls and high after it: when it took off is unknown -
            # 18 Oct 2026, 11 EARLY_DESCENTs on arrivals descending into their destinations, "1-8 min after
            # take-off", after the API refused our polls for up to 2 h)
            # (the peak only as held on two reports, the first airborne one too: ELY5137 (4X-EKR, TLV -> PFO) was first
            # heard in the air at "7,425 ft" and a minute later at 2,750 ft, -2,752 ft/min, then flew on to Paphos -
            # EARLY_DESCENT "4,675 ft below the 7,425 ft it climbed to, 1 min after take-off" on Telegram, 12 Nov 2026)
            t.takeoff, t.climb_peak, t.left_at = s.t, 0, s.t
            t.rose_home = d < 15
            t.takeoff_pos = (prev.lat, prev.lon) if prev is not None and prev.on_ground else (s.lat, s.lon)
        elif (not s.on_ground and not t.takeoff_pos and prev is not None and prev.on_ground
              and haversine_nm(prev.lat, prev.lon, s.lat, s.lon) <= TAKEOFF_POS_NM):
            # took off there, when is unknown (a gap in our polls, a restart): its departure routing all the same
            t.takeoff_pos = (prev.lat, prev.lon)
        self.check_emergency(t, ac)
        self.check_skydive(t)  # before check_vrate, so the dive's alert says what it is
        self.check_vrate(t)
        self.check_wobble(t)
        self.check_early_descent(t)
        self.check_aborted_landing(t)
        self.check_turn(t)
        self.check_sharp_turn(t)
        self.check_holding(t)
        self.check_jump(t, prev)
        self.check_landing(t, kind, d)
        self.check_destination(t, kind, d)
        self.check_protected(t, kind, route)
        if not s.on_ground:
            t.was_airborne = True
            t.max_dist = max(t.max_dist, d)
            t.max_alt = max(t.max_alt, s.alt or 0)
        elif t.was_airborne and (s.gs is None or s.gs < 50):
            # Landed (at taxi speed, so not a stray "ground" reading in flight): the leg is
            # over. Otherwise its next flight inherits it - an arrival turning around as a
            # departure was reported as RETURNED (LOT7MA -> LOT4CG at TLV, 6 Oct 2026).
            self.end_leg(t, d)

    # ---- an aircraft's recent trace: what our polls missed
    def recent_trace(self, t: Track) -> list[tuple[Sample, dict]] | None:
        """The aircraft's last ~10-20 min of reports from the feed's trace file, oldest first, as
        (sample, {"squawk", "emergency"}); None if not available. At most --trace-per-cycle requests
        per poll, cached 5 s (one read per aircraft per poll), never at the expense of the local poll (another
        host, LOW priority). 4XDAN, 10 Oct 2026: the API refused half the polls (HTTP 429) and dives
        went unseen or unconfirmed; the trace had every report."""
        a = self.args
        hit = self.traces.get(t.hex)
        if hit and self.clock() - hit[0] < 5:  # (asked already this cycle)
            return hit[1]
        if not a.trace_url or self.trace_left <= 0 or self.clock() < self.trace_refused[0]:
            return None
        self.trace_left -= 1
        try:
            data = self.http.get_json(a.trace_url.format(xx=t.hex[-2:], hex=t.hex), LOW)
            rows, base = data["trace"], float(data["timestamp"])
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (401, 403):
                # Refused, not busy: from 18 Oct 2026 15:30 IDT adsb.lol answered every trace file with
                # 403 and a browser check ("Verification", a proof-of-work page), and the fallback asked
                # 3 a poll (~1,000 an hour) while the API refused our polls. Not asked again for a while.
                pause = min(max(2 * self.trace_refused[1], TRACE_REFUSED_S), TRACE_REFUSED_MAX_S)
                self.trace_refused = (self.clock() + pause, pause)
                log.warning("trace files refused (HTTP %s) - not asked for %.0f min", code, pause / 60)
                return None
            log.info("%s: no recent trace (%s)", t.label(), e)
            return None
        self.trace_refused = (0.0, 0.0)
        out, info, offset = [], {}, t.geo_offset
        for r in rows:
            try:
                flags = r[6] if isinstance(r[6], int) else 0
                alt = r[3]
                det = r[8] if len(r) > 8 and isinstance(r[8], dict) else {}
                for k in ("squawk", "emergency"):
                    if det.get(k):
                        info[k] = str(det[k])
                if len(r) > 10 and isinstance(r[10], (int, float)) and isinstance(alt, (int, float)) and not flags & 8:
                    offset = r[10] - alt  # GPS minus barometric, for rows that carry only GPS altitude
                if flags & 1:
                    continue  # stale position
                ground = alt == "ground"
                if flags & 8 and isinstance(alt, (int, float)):
                    alt = alt - offset if offset is not None else None
                mlat = "mlat" in str(r[9] if len(r) > 9 else "")
                out.append((Sample(t=base + r[0], lat=r[1], lon=r[2], alt=0 if ground else
                                   (int(alt) if isinstance(alt, (int, float)) else None),
                                   track=None if mlat else r[5], gs=None if mlat else r[4],
                                   vrate=r[7] if isinstance(r[7], int) else None, on_ground=ground,
                                   mlat=mlat), dict(info)))
            except (IndexError, TypeError):
                continue
        self.traces = {h: v for h, v in self.traces.items() if self.clock() - v[0] < 60}
        self.traces[t.hex] = (self.clock(), out)
        if out:
            t.trace_end = out[-1][0].t
        return out

    def watch_list(self) -> list[Track]:
        """Aircraft worth reading from their trace while the API refuses us, most urgent first: hot,
        emergency squawk, a steep climb / descent or slow flight at height (a jump run: 4XDAN at
        10:17:04 IDT, 10 Oct 2026, 40 s before a dive no poll saw) at the last report, a skydiving lift."""
        def rank(t):
            s = t.last
            if not s or t.lost or s.on_ground or self.clock() - self.traces.get(t.hex, (-1e9,))[0] < 5:
                return None
            if self.hot(t) or t.squawk in EMERGENCY_SQUAWKS:
                return 0
            steep = s.vrate is not None and (abs(s.vrate) >= 4000 or s.gs and s.gs >= 120
                                             and abs(path_angle(s.vrate, s.gs)) >= 6)
            slow = (s.alt or 0) >= SKYDIVE_RUN_ALT and s.gs is not None and s.gs <= 90
            lift = t.skydive and s.t - t.skydive["t"] <= 600
            return 1 if steep else 2 if slow or lift else None
        ranked = sorted((r, -t.last_msg, t.hex) for t in self.tracks.values() if (r := rank(t)) is not None)
        return [self.tracks[h] for _, _, h in ranked]

    def fallback(self, tracks: list[Track]) -> None:
        """Read the recent trace of these aircraft (at most --trace-per-cycle) and run what our polls
        did not get through every check."""
        for t in tracks:
            if self.trace_left <= 0:
                break
            self.backfill(t)

    @staticmethod
    def thin(rows: list, gap: float) -> list:
        """Rows at least `gap` s apart (the last always kept): a dive has a report every second."""
        kept = []
        for i, x in enumerate(rows):
            if not kept or x[0].t - kept[-1][0].t >= gap or i == len(rows) - 1:
                kept.append(x)
        return kept

    def fill_history(self, t: Track) -> bool:
        """Reports from the trace in the 90 s before the newest one, to back a vertical rate when our
        polls have none from 30-45 s earlier (4XDAN, 10 Oct 2026, 10:17:54 IDT: -15 deg, but the last
        poll that got through was 50 s earlier; then contact was lost - no alert)."""
        last = t.last
        if not last or t.spoof_last and last.t - t.spoof_last < 1800:
            return False  # in a spoofing episode: the trace has its fake reports too
        rows = self.recent_trace(t)
        if not rows:
            return False
        have = [x.t for x in t.samples]
        older = [x for x in self.thin([r for r in rows if last.t - 90 <= r[0].t < last.t - 0.5], 5)
                 if x[0].alt is not None and all(abs(x[0].t - h) > 0.5 for h in have)]
        if not older:
            return False
        t.samples = deque(sorted(list(t.samples) + [x for x, _ in older], key=lambda x: x.t),
                          maxlen=t.samples.maxlen)
        log.info("%s: %d reports from its recent trace fill the altitude history", t.label(), len(older))
        return True

    def backfill(self, t: Track) -> bool | None:
        """Run the reports our polls missed (newer than the last we heard) through every check, from
        the trace. True: it had some (we were blind, it was not silent); False: the trace ends where
        we lost it too; None: no trace."""
        rows = self.recent_trace(t)
        if rows is None:
            return None
        newer = [r for r in rows if r[0].t > t.last_msg + 0.5]
        if not newer:
            return False
        log.info("%s: %d reports our polls missed, from its recent trace (%s-%s)", t.label(), len(newer),
                 time.strftime("%H:%M:%S", time.gmtime(newer[0][0].t)),
                 time.strftime("%H:%M:%S", time.gmtime(newer[-1][0].t)))
        self.from_trace = True
        try:
            for x, info in self.thin(newer, 2):
                prev = t.last
                label = self.spoofed(t, x) or self.integrity(t, x) or self.unreal_ground(t, x)
                self.settle_turn(t, x, label)
                if not label and (prev is None or x.t > prev.t + 0.5):
                    t.samples.append(x)
                t.last_msg = max(t.last_msg, x.t)
                self.check_track(t, prev, info, label, x.t)
        finally:
            self.from_trace = False
        return True

    def share_callsigns(self, now: float) -> None:
        """Every --share-interval, send the relay (tools/cors_worker.js /learn) callsign -> hex of the
        aircraft heard since the last send. The flight board does not name the aircraft, so the map
        page finds a landed flight's track this way; the worker cannot ask adsb.lol itself (429 to
        Cloudflare). One small POST at LOW priority; a failure is logged and never stops the poll."""
        a, token = self.args, os.getenv("RELAY_TOKEN")
        if not (a.share_url and token) or now - self.shared_at < a.share_interval:
            return
        # (as an aggregator heard them: the private feeder's reception is not passed on)
        pairs = {t.callsign.strip().upper(): [t.hex, round(t.agg_heard)] for t in self.tracks.values()
                 if t.callsign.strip() and t.agg_heard > self.shared_at}
        self.shared_at = now
        # the flight board's alerts ride on the same POST: no KV write of their own (worker 0.7 keeps a day of them;
        # an older worker skips the "_alerts" key like any non-callsign). Kept for the next try when the POST fails.
        alerts = list(self.notifier.board_alerts)
        if alerts:
            pairs["_alerts"] = alerts
        if not pairs:
            return
        try:
            r = self.http.post(a.share_url, LOW, json=pairs, headers={"Authorization": f"Bearer {token}"})
            del self.notifier.board_alerts[:len(alerts)]
            log.debug("shared %d callsigns and %d alerts with the relay: %s", len(pairs) - bool(alerts), len(alerts), r.text[:80])
        except requests.RequestException as e:  # Throttled included
            log.warning("could not share callsigns with the relay: %s", e)

    # ---- checks
    def check_emergency(self, t: Track, ac: dict) -> None:
        sq = str(ac.get("squawk") or "")
        em = ac.get("emergency")
        changed, t.squawk = sq != t.squawk, sq or t.squawk
        if sq in EMERGENCY_SQUAWKS:
            if not t.em_run or t.em_run[-1][0] != sq:
                t.em_run.append((sq, t.last.t if t.last else 0))
            t.sq_back = None  # (a lone normal report in between: not back)
        elif sq and t.em_run:
            self.squawk_back(t, sq)
        if sq in EMERGENCY_SQUAWKS:
            at = t.alerted.get(f"EMERGENCY:{sq}", (-1e12,))[0]
            if changed and t.last and t.last.t - at <= AERO_MAX_AGE_S:
                # the same emergency, alerted already (AeroSignals' post before our feed had the code: IZ992,
                # 20 Oct 2026, 05:24 from the post and again at 05:47 when our follow request saw 7700)
                log.info("%s squawk %s - alerted already at %s", t.label(), sq, time.strftime("%H:%M:%S", time.gmtime(at)))
            elif changed:  # alert when the code is set or changes, not every cooldown
                self.alert(t, "EMERGENCY", f"squawk {sq} ({EMERGENCY_SQUAWKS[sq]})",
                           key=f"EMERGENCY:{sq}", force=True)
        elif em and em != "none":
            # alerted when held on reports STATUS_HOLD_S apart (lifeguard, a medical / priority flight: its own kind,
            # not an emergency); a lone report is noted on the flight's other alerts. All three statuses alerted by
            # 26 Oct 2026 came from one 30 s follow report over Bavaria at squawk 1000, none in ADS-B Exchange's trace
            # (a bad receiver?): NJE417A "lifeguard" (25 Oct), ELY323 and BEL1UG "nordo". A real emergency squawks
            # 7700 / 7600 / 7500 (alerted at once above), which sets the status by itself.
            now = t.last.t if t.last else 0
            if t.em_status != em:
                t.em_since = now
                if t.status_seen != em or now - t.status_at > STATUS_NOTE_S:
                    t.status_at, t.status_seen = now, em
                log.info("%s ADS-B emergency status %s (%s)", t.label(), em, STATUS_NAMES.get(em, em))
            elif em != "lifeguard" and t.squawk == STATUS_CONSPICUITY_SQ:
                # held, but at Europe's Mode S conspicuity code: LY327 (B738, TLV -> CDG) "downed" at FL380, 425 kt
                # over Geneva on two reports 40 s apart (12 Nov 2026), as the lone ones over Bavaria of 26 Oct - only noted
                self.note(t, "status", f"ADS-B emergency status {em} held at squawk {t.squawk}: a bad status, not "
                          "alerted (a real emergency squawks 7700 / 7600 / 7500)", every=STATUS_ONCE_S)
            elif now - t.em_since >= STATUS_HOLD_S:
                since = time.strftime("%H:%M:%S", time.gmtime(t.em_since))
                kind, key = ("MEDICAL_FLIGHT", "MEDICAL_FLIGHT") if em == "lifeguard" else ("EMERGENCY", f"EMERGENCY:{em}")
                if now - t.alerted.get(key, (-1e12,))[0] > STATUS_ONCE_S:  # (once a flight)
                    text = ("ADS-B status lifeguard (medical / priority flight)" if em == "lifeguard" else
                            f"ADS-B emergency status: {em} ({STATUS_NAMES.get(em, em)})")
                    self.alert(t, kind, f"{text} since {since} UTC", key=key, force=True)
        t.em_status = em or ""

    def squawk_back(self, t: Track, sq: str) -> None:
        """Emergency squawks (t.em_run) back to a normal code, held on reports STATUS_HOLD_S apart: SQUAWK_CLEARED, a reply
        to the EMERGENCY sent, when it came SQUAWK_BRIEF_S or sooner after the first of them. The owner (6 Nov 2026): alert
        at once, then say when it went off - BDK27 squawked 7700, 7600, then 2245 in ~1-2 min (5 Nov). Its words do not
        say the emergency is over: ATC can give an aircraft in one a code of its own (AAL383 after 4 min, then a return).
        Later than that: logged; the flight's follow-up tells where it ended."""
        now = t.last.t if t.last else 0
        if t.sq_back is None:
            t.sq_back = now
            return
        if now - t.sq_back < STATUS_HOLD_S:
            return
        run, back, t.em_run, t.sq_back = t.em_run, t.sq_back, [], None
        secs, codes = back - run[0][1], ", ".join(c for c, _ in run)
        hms = lambda x: time.strftime("%H:%M:%S", time.gmtime(x))
        sent = any(now - t.alerted.get(f"EMERGENCY:{c}", (-1e12,))[0] <= AERO_MAX_AGE_S for c, _ in run)
        if secs > SQUAWK_BRIEF_S or not sent:
            log.info("%s squawk %s from %s UTC, %.0f s after %s%s", t.label(), sq, hms(back), secs, codes,
                     "" if sent else " (not alerted)")
            return
        self.alert(t, "SQUAWK_CLEARED", f"squawk {sq} from {hms(back)} UTC, {secs:.0f} s after {codes} "
                   f"({hms(run[0][1])} UTC): a code this brief is often set by mistake; ATC can also give an "
                   "aircraft in an emergency a code of its own", force=True)

    def check_vrate(self, t: Track) -> None:
        """Too steep a climb or descent, as a flight-path angle (rate alone flags every fast jet).

        Terminal areas allow steeper climbs (light jets, initial climb), but are still checked;
        an extreme rate (--vrate) alerts whatever the speed."""
        a, s = self.args, t.last
        if s.on_ground or s.vrate is None or s.alt is None or s.alt < 1000:
            return
        gs = self.trusted_gs(t)
        angle = path_angle(s.vrate, gs) if gs else None
        if t.military and s.mlat:
            # a military aircraft on MLAT positions: only --vrate. USAF tankers (K35R x2, KC-46) descending into TLV
            # at -3,800 to -4,900 ft/min were "-15 to -20 deg" from MLAT speeds, 3 Telegram messages (24-25 Oct 2026)
            angle = None
        apt, ad = nearest_airport(s.lat, s.lon)
        terminal = ad <= a.terminal_radius and s.alt < a.terminal_alt
        if (not terminal and s.alt < a.terminal_alt and s.vrate > 0 and angle is not None
                and a.climb_angle <= angle < a.terminal_climb_angle and abs(s.vrate) < a.vrate and self.standing):
            # far from the region's airports: any airport (ELY353 climbing out of Munich at 12.1 deg,
            # 18 Oct 2026, judged by the en-route limit)
            field = self.standing.airfield_near(s.lat, s.lon)
            if field and field[1] <= a.terminal_radius:
                (apt, ad), terminal = field, True
        limit =(a.terminal_climb_angle if terminal else a.climb_angle) if s.vrate > 0 else a.descent_angle
        if not ((angle is not None and abs(angle) >= limit) or abs(s.vrate) >= a.vrate):
            return
        computed = t.computed_vrate(30)
        if computed is None and self.fill_history(t):
            computed = t.computed_vrate(30)
        if computed is None:
            computed = t.computed_vrate_near(30)  # (a longer span only averages a real dive down)
        if computed is None:
            return  # nothing to back the reported rate yet (just heard, e.g. back from a spoofing
            #         gap - QTR94R "+12,224 ft/min" on 6 Oct): judged on the next reports
        c_angle = path_angle(computed, gs) if gs else 0.0
        if computed * s.vrate <= 0:
            # backed only by a history of the other sign: APX11 (military PC21) "-17,792 ft/min" 20 s after "+17,792",
            # history +4,676, 425 ft lost in between (16 Nov 2026) - a sign-flipped value, a glitch
            log.info("%s %+d ft/min at %s ft, history %+.0f ft/min the other way: a glitch",
                     t.label(), s.vrate, s.alt, computed)
            return
        if abs(computed) < 0.5 * a.vrate and abs(c_angle) < 0.5 * limit:
            return  # reported rate not backed by actual altitude change -> likely a glitch
        if 0 < s.vrate < a.vrate and angle is not None and abs(c_angle) < limit:
            # a climb judged by its altitude history: VJT495 (CL35) "+5,312 ft/min, +18.7 deg" at 1,725 ft out of TLV,
            # history +2,574 ft/min (~9 deg), 30 Oct 2026. Descents keep the half-backed rule (dives come fast)
            log.debug("%s climb %+d ft/min (%+.1f deg), history %+.0f ft/min (%+.1f deg): not steep enough",
                      t.label(), s.vrate, angle, computed, c_angle)
            return
        if (-a.vrate < s.vrate < 0 and angle is not None and abs(c_angle) < limit and s.alt < APPROACH_ALT
                and (self.approaching(t, s) or self.unknown_near_field(t, s))):
            # RB516 DXB -> DAM "-4,288 ft/min, -10.9 deg" at 10,000 ft 12 nm from Damascus, history -2,831 (~7 deg), 31 Oct 2026
            log.info("%s descent %+d ft/min (%+.1f deg) into its destination, history %+.0f ft/min (%+.1f deg): not "
                     "steep enough", t.label(), s.vrate, angle, computed, c_angle)
            return
        direction = "DESCENT" if s.vrate < 0 else "CLIMB"
        extra = f" (history: {computed:+.0f} ft/min)" if computed is not None else ""
        ang = f", {angle:+.1f} deg" if angle is not None else ""
        near = f", {ad:.0f} nm from {apt}" if terminal else ""
        # the limits are an airliner's: said, not changed, for those that fly steeper as a matter of course
        large = t.large
        who = (" [military aircraft: steep profiles are routine]" if t.military else
               " [light / private aircraft: steeper than an airliner is common]"
               if not airline_like(t) and not large else "")
        if s.mlat:
            who += f" [MLAT position: speed {self.gs_from or 'unknown'}, the angle is less certain]"
        self.alert(t, "VERTICAL_RATE", f"{direction} {s.vrate:+d} ft/min{ang} at {s.alt} ft{near}{extra}{who}",
                   key=f"VERTICAL_RATE:{direction}", severity=abs(s.vrate))

    def approaching(self, t: Track, s: Sample) -> bool:
        """Within APPROACH_NM of its own destination: board, else the route data, flown the way it is listed."""
        kind, ends = self.classify(t)[0], self.route_ends(t)
        if kind == "ARR":
            return self.dist(s) <= APPROACH_NM
        dest = (self.other_end(t, "DEP") if kind == "DEP" else None) or (ends[-1] if len(ends) == 2 and t.route_dir >= 0 else None)
        return bool(dest) and haversine_nm(s.lat, s.lon, dest[1], dest[2]) <= APPROACH_NM

    def unknown_near_field(self, t: Track, s: Sample) -> str | None:
        """An airfield of the local checkout within APPROACH_NM of a flight with no board row nor route data (where it lands
        is not known): AYT1260 (Ayeet E145) "-4,480 ft/min (-10.3 deg) at 3,875 ft", history ~5 deg, ~6 nm from Hatzor
        AB, on Telegram (23 Nov 2026). MFO692 (military BE20, -10.1 deg at 1,425 ft, 1 Nov) is the same."""
        if t.sched or (self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None) or not self.standing:
            return None
        field = self.standing.airfield_near(s.lat, s.lon)
        return field[0] if field and field[1] <= APPROACH_NM else None

    def check_wobble(self, t: Track) -> None:
        """An airliner's altitude going up and down again and again: a fight with the flight controls
        (see WOBBLE_TURNS)."""
        s = t.last
        if (s.on_ground or s.alt is None or not 500 <= s.alt <= WOBBLE_MAX_ALT or t.military
                or not airline_like(t) or not t.large):
            return
        # (an airborne 0 is a take-off roll's reading: ET302's at Addis Ababa, 2,300 m up)
        win = [x for x in t.samples if s.t - x.t <= WOBBLE_S and not x.on_ground and x.alt]
        rates = [x.vrate for x in win if x.vrate is not None]
        if len(win) < 5 or max(rates, default=0) < WOBBLE_RATE or min(rates, default=0) > -WOBBLE_RATE:
            return
        turns = reversals([x.alt for x in win], WOBBLE_FT)
        lo, hi = min(x.alt for x in win), max(x.alt for x in win)
        if turns >= WOBBLE_TURNS:
            self.alert(t, "ALTITUDE_WOBBLE", f"altitude up and down {turns} times in {s.t - win[0].t:.0f}s "
                       f"({lo}-{hi} ft, vertical rate {min(rates):+d} to {max(rates):+d} ft/min) at {s.alt} ft "
                       "- unsteady flight (JT610, ET302 before their crashes)", severity=turns)

    def check_early_descent(self, t: Track) -> None:
        """An airliner descending soon after take-off, before any cruise (see EARLY_DROP)."""
        s = t.last
        if not t.takeoff or s.on_ground or s.alt is None or s.t - t.takeoff > EARLY_MIN * 60 or len(t.samples) < 2:
            return
        p = t.samples[-2]
        if p.on_ground or p.alt is None:
            return
        drop = t.climb_peak - s.alt
        t.climb_peak = max(t.climb_peak, min(s.alt, p.alt))
        if drop >= EARLY_DROP and s.alt <= p.alt and airline_like(t) and t.large and not t.military:
            why = self.not_our_route(t, s)
            if why:
                self.note(t, "early", f"{drop} ft below its climb's peak {(s.t - t.takeoff) / 60:.0f} min after "
                          f"take-off, {why}: not alerted")
                return
            self.alert(t, "EARLY_DESCENT", f"descending {s.vrate if s.vrate is not None else '?'} ft/min, "
                       f"{drop} ft below the {t.climb_peak} ft it climbed to, {(s.t - t.takeoff) / 60:.0f} min "
                       "after take-off - departures do not turn down this early (AS1282)")

    def check_aborted_landing(self, t: Track) -> None:
        """A flight that came down to the runway, or touched it, and climbed away without stopping (see ABORT_AGL).
        Each low point is judged once. Military aircraft and flights neither on the board nor in the route data are
        only logged: they practise this (a go-around from higher up is not looked at: UAE9648 at Amsterdam, 1,286 ft)."""
        s = t.last
        if s.on_ground or s.alt is None or s.alt > ABORT_MAX_ALT:
            return
        win = [x for x in t.samples if s.t - x.t <= ABORT_WINDOW_S + ABORT_BEFORE_S and (x.on_ground or x.alt is not None)]
        recent = [i for i, x in enumerate(win) if s.t - x.t <= ABORT_WINDOW_S]
        if len(recent) < 4:
            return
        ground = [i for i in recent if win[i].on_ground]
        touch = bool(ground)
        if touch:
            first = last = ground[-1]
            while first and win[first - 1].on_ground:
                first -= 1
        else:
            first = last = min(recent, key=lambda i: (win[i].alt, -i))
        low, after = win[last], win[last + 1:]
        if low.t <= t.abort_low or len(after) < 3:
            return
        base = min(x.alt for x in after) if touch else low.alt
        if s.alt - base < ABORT_CLIMB or any(x.alt < base + ABORT_CLIMB - 200 for x in after[-3:]):
            return  # (three reports up there: one bad altitude is no climb)
        before = [x for x in win[:first] if win[first].t - x.t <= ABORT_BEFORE_S]
        if (not before or win[first].t - before[0].t < 45 or any(x.on_ground for x in before)
                or max(x.alt for x in before) - (min(x.alt for x in before) if touch else low.alt) < ABORT_DESCENT):
            return  # not coming down into it
        path = before + win[first:]
        if any(b.t - a.t > ABORT_MAX_GAP_S for a, b in zip(path, path[1:])):
            return
        t.abort_low = low.t
        if touch:
            if low.t - win[first].t > ABORT_TOUCH_S or any((x.gs or 0) < ABORT_TOUCH_KT for x in win[first:last + 1]):
                return
        elif before[-1].alt - low.alt > (low.t - before[-1].t) * 100 or after[0].alt - low.alt > (after[0].t - low.t) * 100:
            return  # > 6,000 ft/min into or out of it: a bad altitude
        field = self.standing.airfield_near(low.lat, low.lon) if self.standing else None
        code, dist = field or nearest_airport(low.lat, low.lon)
        if not code or dist > ABORT_NM:
            return
        if touch:
            how = f"touched the ground at {code} at {win[last].gs:.0f} kt"
        else:
            elev = self.standing.elev.get(code) if field else None
            if elev is None:
                return  # the field's height is not known (no local checkout): only a touch can be judged
            off = t.geo_offset if t.geo_offset is not None and abs(t.geo_offset) <= 1000 else 0
            height = low.alt + off - elev
            if not ABORT_FLOOR <= height <= ABORT_AGL:
                return
            how = f"came down to ~{max(height, 0):.0f} ft above {code}, {dist:.1f} nm from it,"
        msg = f"{how} and climbed back to {s.alt} ft without landing - a go-around from very near the ground"
        if t.military or not (t.sched or self.route_ends(t)):
            self.note(t, "aborted", f"{msg}: {'military' if t.military else 'not on the board, no route'}, not alerted")
            return
        self.alert(t, "ABORTED_LANDING", msg)

    def not_our_route(self, t: Track, s: Sample) -> str | None:
        """Why an early descent says nothing (else None): a flight off the board needs a route and to be nearer its
        destination than its origin is - a flight the data does not describe may be a short hop, a test or a training
        flight. AYT253 (Ayeet E145, no route, 25 Oct 2026) descended into Ramon AB 9 min after take-off; 6H999 (A332,
        not on the board, route data ISR999 LLBG-LCLK) flew out over the Dead Sea at 9,900 ft and back to TLV
        (30 Oct 2026). Both EARLY_DESCENT on Telegram."""
        if t.sched:
            return None
        ends = self.route_ends(t)
        if len(ends) < 2:
            return "not on the board, no route"
        org, dest = ends if t.route_dir >= 0 else ends[::-1]
        if haversine_nm(s.lat, s.lon, dest[1], dest[2]) >= haversine_nm(org[1], org[2], dest[1], dest[2]):
            return f"not on the board, no nearer {dest[0]} (its route's destination) than {org[0]} is"
        return None

    def trusted_gs(self, t: Track) -> float | None:
        """Ground speed fit for judging a climb / descent angle, else None (then only the --vrate
        rate limit applies). Spoofed / corrupted velocity made normal climbs look like 40-60 deg
        dives on 6 Oct 2026 (B789s at FL380 "at" 117-147 kt, a B738 at FL190 "at" 82 kt), and for
        slow light aircraft an angle limit means little."""
        s = t.last
        gs, self.gs_from = s.gs, ""
        if s.mlat:
            # An MLAT report's speed is the receivers' estimate, not the aircraft's: the military
            # GLF5 "684", 12 Oct 2026, descending 5,115 ft/min at 455 kt (6.4 deg) was given 257 kt
            # on one poll (11.1 deg - alerted). Use the last speed the aircraft itself reported
            # (<= 5 min), else the speed between its positions over 1-3 min.
            own = next((y for y in reversed(t.samples) if not y.mlat and y.gs and s.t - y.t <= 300), None)
            far = next((y for y in t.samples if 60 <= s.t - y.t <= 180), None)
            if own:
                gs, self.gs_from = own.gs, "from its last own report"
            elif far:
                gs = haversine_nm(far.lat, far.lon, s.lat, s.lon) / ((s.t - far.t) / 3600)
                self.gs_from = "from its positions"
            else:
                return None
        if gs is None or gs < 120:
            return None
        if airline_like(t) and (s.alt or 0) >= 10000 and gs < 150:
            return None  # an airliner up there cannot be that slow over the ground
        prev = next((y for y in reversed(t.samples) if 20 <= s.t - y.t <= 120), None)
        if prev is not None:
            moved = haversine_nm(prev.lat, prev.lon, s.lat, s.lon) / ((s.t - prev.t) / 3600)
            # the average lies between the speeds at both ends: 4XDAN (P750) sped up from 55 to
            # 138 kt into a dive, 67 kt on average, and its alert came 30 s late
            speeds = [gs] + ([prev.gs] if prev.gs and not prev.mlat else [])
            if not min(speeds) / 1.6 <= moved <= max(speeds) * 1.6:
                return None  # positions disagree with the reported speed
        return gs

    def check_turn(self, t: Track) -> None:
        """Large course change (e.g. a U-turn). Routine turns are skipped: in terminal areas and at
        learned route corners (--turn-zones). A flight that already alerted is always reported."""
        a, s = self.args, t.last
        if s.on_ground or s.track is None:
            return
        if t.pending_turn:
            self.confirm_turn(t)
        if ((s.alt or 0) < a.turn_min_alt or self.dist(s) < a.turn_ignore_radius or t.pending_turn):
            return
        old = t.sample_ago(a.turn_window)
        if not old or old.track is None:
            return
        d = heading_diff(s.track, old.track)
        if d < a.turn:
            return
        if not (t.track_ok(old) and t.track_ok(s)):
            return  # a corrupted track reading (THY6685: 255 deg while flying 23)
        c_old, c_new = t.course_into(old), t.course_into(s)
        if c_old is not None and c_new is not None and heading_diff(c_new, c_old) < a.turn / 2:
            return  # the path barely bent
        msg = f"track {old.track:.0f} -> {s.track:.0f} deg ({d:.0f} deg in {s.t - old.t:.0f}s) at {s.alt} ft"
        if t.circling():
            return  # holding pattern / orbit, also when hot: check_holding reports it if unusually long
        if self.hot(t):
            self.alert(t, "COURSE_CHANGE", msg)
            return
        if self.routine_turn_place(t, s):
            return
        before = t.sample_ago(2 * a.turn_window)
        if before and before.track is not None and heading_diff(s.track, before.track) < a.turn:
            return  # back near the course it had before: the second half of an S-turn
        if t.turn_ref and s.t < t.turn_ref[1] and heading_diff(s.track, t.turn_ref[0]) < a.turn:
            return  # rolling out of an orbit / S-turn near the course it had before it (BBG251)
        # Not yet: S-turns (vectoring) and the first half of a holding pattern look the same
        # as a reversal for a minute or two (6 Oct 2026: 4 of 5 alerts overnight).
        t.pending_turn = {"t": s.t, "old_t": old.t, "from": old.track, "msg": msg}

    def routine_turn_place(self, t: Track, s: Sample, done: bool = False, began: float = 0.0) -> str | None:
        """Where turns are routine, so a reversal is not reported (unless hot): departure / arrival routing below
        FL250 near the region's airports, its own origin / destination, or where it took off in this leg, and
        learned route corners. Judged when the turn starts; when it is reported (`done`) only its destination is
        judged again: ETD238 (OMAA-VOBL) began its approach turn at Bangalore just over 35 nm out and was reported
        at 17 nm (22 Oct 2026), while AA1009 (ORD -> LAX, 6 Oct 2026) turning back to Chicago ended its turn within
        35 nm of it, 12 min before squawking 7700 (squawk replay)."""
        a = self.args
        near = a.terminal_radius + 5
        stop = self.approaching_stop(t, s)
        if stop:
            return f"a stop at {stop}"  # an arrival coming down on its way, in time for a stop (IB1873 at Athens, 14 Nov 2026)
        if done:
            # climbing: now, or 1,000 ft since the turn began (reported TURN_LOOP_S after it, it may have levelled off)
            low = min((x.alt for x in t.samples if x.t >= began and x.alt is not None and not x.on_ground), default=None)
            climbing = (s.vrate or 0) >= 500 or (low is not None and s.alt is not None and s.alt - low >= 1000)
            if (t.takeoff and t.takeoff_pos and s.t - t.takeoff <= CLIMB_OUT_S + a.turn_confirm + TURN_LOOP_S
                    and climbing and s.track is not None):
                lat0, lon0 = t.takeoff_pos
                origin = self.own_airport_near(t, Sample(s.t, lat0, lon0, None, None, None, None, True), near)
                if origin and heading_diff(s.track, bearing(s.lat, s.lon, lat0, lon0)) > 90:
                    return f"climbing out of {origin}"  # seen taking off at its own origin far away, any height, its new
                    #   track not back toward it: UA167 (EWR -> TLV, B789) 176 -> 93 deg from 23,000 ft, reported at FL255
                    #   ~55 nm SE of Newark onto its way over the Atlantic (17 Nov 2026). A turn back is still reported
            if (t.rose_home and t.takeoff and s.t - t.takeoff <= CLIMB_OUT_S + a.turn_confirm + TURN_LOOP_S
                    and climbing and not t.sched
                    and not (t.callsign and self.routes.get(t.callsign, (0, None))[1])
                    and heading_diff(s.track, bearing(s.lat, s.lon, a.lat, a.lon)) > 90):
                return f"climbing out of {a.airport}"  # nothing names its ends, any height, its new track not back
                #   toward us: WZZ46KE (A21N, no route) 13 min out of TLV, 295 -> 18 deg at FL285 65 nm NW onto its
                #   way north (7 Nov 2026). A turn back toward TLV is still reported
            if s.alt >= 25000:
                return None
            top = max((x.alt for x in t.samples if x.t >= began and x.alt is not None and not x.on_ground), default=None)
            if (top is not None and top - s.alt >= 1000 and not t.sched and self.standing
                    and not (t.callsign and self.routes.get(t.callsign, (0, None))[1])):
                field = self.standing.airfield_near(s.lat, s.lon)
                if field and field[1] <= near:
                    return field[0]  # nothing names its ends: any airport, descending by the time the turn is reported
                    #   (level when it began): TVF35KJ (B738, no route) 255 -> 330 deg from 12,000 ft to 10,600 ft
                    #   ~21 nm SE of Lyon onto its arrival (17 Nov 2026)
            ends = self.route_ends(t)
            dest = (self.other_end(t, "DEP") if self.classify(t)[0] == "DEP" else None) or (
                ends[-1] if len(ends) == 2 and t.route_dir >= 0 else None)
            reach = near if dest and dest[0] == a.icao else OWN_TURN_NM
            return dest[0] if dest and haversine_nm(s.lat, s.lon, dest[1], dest[2]) <= reach else None
        if s.alt < 25000:
            apt, ad = nearest_airport(s.lat, s.lon)
            if ad <= near:
                return apt  # departure / arrival routing
            own = self.own_airport_near(t, s, OWN_TURN_NM)
            if own:
                return own  # the same at its own airport far away: 19 Oct 2026, ELY552 out of Sofia, ELY386 /
                #             ISR362 out of Rome, ELY318 out of Heathrow, SWR5MP into Zurich, WMT3PH into Milan;
                #             THY6DW onto Istanbul's arrival 35.4 nm out (30 Oct 2026: 35 nm then)
            if t.takeoff_pos and haversine_nm(s.lat, s.lon, *t.takeoff_pos) <= near:
                return "its take-off"  # where it took off, whatever its callsign says: ISR178 (6H178 TIV -> TLV)
                #                         climbing out of Budapest to Tivat, ISR174 out of Rome (22 Oct 2026)
            if ((s.vrate or 0) <= -500 and not t.sched
                    and not (t.callsign and self.routes.get(t.callsign, (0, None))[1]) and self.standing):
                field = self.standing.airfield_near(s.lat, s.lon)
                if field and field[1] <= near:
                    return field[0]  # nothing names its ends: any airport while descending. RJ872 (E290, no route)
                    #                  onto Sabiha Gokcen's arrival 26 nm out at FL168 (29 Oct 2026)
        if (t.amm_dep and s.t - t.amm_dep <= CLIMB_OUT_S and (s.vrate or 0) >= 500 and not t.sched
                and not (t.callsign and self.routes.get(t.callsign, (0, None))[1])):
            return "climbing out of Amman"  # nothing names its ends, any height: RJA874 (A20N, no route) 11 min out of
            #                                  Amman turned 221 -> 348 deg at FL295 over the Negev onto its way west (6 Nov 2026)
        dep = t.region_dep
        if (dep and s.t - dep[0] <= CLIMB_OUT_S and (s.vrate or 0) > -500 and not t.sched
                and not (t.callsign and self.routes.get(t.callsign, (0, None))[1]) and s.track is not None
                and heading_diff(s.track, bearing(s.lat, s.lon, *REGION_AIRPORTS[dep[1]][:2])) > 90):
            return f"climbing out of {dep[1]}"  # the same out of the region's other airports, not descending (it levels
            #   off in the turn), its new track not back toward it: PER002 (SU-CBY, CRJ9, no route) 15 min out of Beirut
            #   westbound, 276 -> 204 deg at FL290 114 nm NW of TLV onto its way to Egypt (9 Nov 2026). A turn back
            #   toward Beirut is still reported
        if self.zones.expected(s.lat, s.lon, s.track):
            return "a route corner"  # seen on many flights
        return None

    def confirm_turn(self, t: Track) -> None:
        """A reversal is reported once the new heading has held (--turn-confirm s) and has gone on for TURN_LOOP_S
        without turning back; dropped if it turns back (S-turn, the second turn of a holding pattern) or keeps
        circling. A flight that alerted meanwhile: at once."""
        a, s, p = self.args, t.last, t.pending_turn
        held = [x for x in t.samples if x.t >= s.t - a.turn_confirm and x.track is not None]
        if self.hot(t):
            t.pending_turn = None
            self.alert(t, "COURSE_CHANGE", p["msg"])
        elif abs(t.turned(p["old_t"])) >= 300 or t.circling():
            t.pending_turn, t.turn_ref = None, (p["from"], s.t + 600)
            log.info("%s circling, not a reversal (%s)", t.label(), p["msg"])
        elif heading_diff(s.track, p["from"]) < a.turn:
            t.pending_turn, t.turn_ref = None, (p["from"], s.t + 600)
            log.debug("%s turned back, not a reversal (%s)", t.label(), p["msg"])
        elif p.get("held") or (s.t - p["t"] >= a.turn_confirm and held and held[0].t <= s.t - a.turn_confirm * 0.8
                               and all(heading_diff(x.track, s.track) <= 20 for x in held)):
            p.setdefault("held", held[0].t if held else s.t)
            if s.t - p["held"] < TURN_LOOP_S and self.near_destination(t, s, TURN_LOOP_NM):
                return  # held, but a holding pattern's outbound leg holds too: wait for its turn back
            t.pending_turn = None
            dest = self.turned_to_destination(t) or self.turned_nearer_destination(t, p["from"])
            if dest:  # MEA312 Beirut - Amman, 16 Oct 2026: east past Damascus, then south to Amman
                log.info("%s turned toward its destination %s, not alerted (%s)", t.label(), dest, p["msg"])
                return
            place = self.routine_turn_place(t, s, done=True, began=p["old_t"])
            if place:
                log.info("%s turn completed near %s, not alerted (%s)", t.label(), place, p["msg"])
                return
            self.alert(t, "COURSE_CHANGE", f"{p['msg']}; new track {s.track:.0f} held {s.t - p['held']:.0f}s")
        elif s.t - p["t"] > 600:
            t.pending_turn = None  # neither: no clear reversal

    def check_skydive(self, t: Track) -> None:
        """A skydiving lift: a jump run (slow at height, positions agreeing) and then a steep
        descent. A jump plane's alerts (the dive, going silent low) then say so, with its model.
        An airliner (airline callsign) or a large aircraft doing it is alerted at priority 5:
        that is near-stall flight at height and a dive, not skydiving. Military transports drop
        paratroopers: only described."""
        s = t.last
        if s.on_ground or s.alt is None:
            return
        if t.military and not t.large and t.actype not in JUMP_PLANES:
            return  # aerobatics: CHLE1B (PC21, Jordan, 18 Oct 2026) "40 kt at 16,500 ft then a dive", 3 times
        computed = t.computed_vrate(30)
        if not ((s.vrate or 0) <= -SKYDIVE_DESCENT or (computed or 0) <= -SKYDIVE_DESCENT):
            return
        if t.skydive and s.t - t.skydive["t"] < 600:
            return  # the same lift
        slow_kt = SKYDIVE_RUN_KT_JUMP_PLANE if t.actype in JUMP_PLANES else SKYDIVE_RUN_KT
        run = [x for x in t.samples if s.t - 300 <= x.t < s.t and not x.on_ground and x.gs is not None
               and x.gs <= slow_kt and (x.alt or 0) >= SKYDIVE_RUN_ALT]
        if len(run) < 2 or run[-1].t - run[0].t < 15:
            return
        moved = haversine_nm(run[0].lat, run[0].lon, run[-1].lat, run[-1].lon) / ((run[-1].t - run[0].t) / 3600)
        if moved > slow_kt * 1.3:
            return  # positions say it was not slow: corrupted / spoofed speeds (QTR94R "117 kt" at FL390)
        top = max(x.alt for x in run)
        if top - s.alt < 1000:
            return
        t.skydive_lifts += 1
        slow = min(x.gs for x in run)
        model = JUMP_PLANES.get(t.actype, t.actype or "unknown type")
        rate = min(s.vrate or 0, computed or 0)
        large = t.large
        why = ("an airliner" if airline_like(t) else "a large aircraft") if (airline_like(t) or large) else ""
        t.skydive = {"t": s.t, "top": top, "gs": round(slow), "lift": t.skydive_lifts, "model": model}
        if why and not t.military:
            self.alert(t, "SKYDIVE_PATTERN", f"{why} ({model}) flew a skydiving pattern: {slow:.0f} kt at "
                       f"{top} ft, then descending {rate:+.0f} ft/min at {s.alt} ft")
        else:
            log.info("%s skydiving lift %d: %s, %.0f kt at %d ft, descending at %d ft",
                     t.label(), t.skydive_lifts, model, slow, top, s.alt)

    def save_state(self, periodic: bool = False) -> None:
        """Each aircraft heard within STATE_MAX_AGE_S: its leg (STATE_FIELDS) and last report, for the next start.
        A few KB, overwritten each time; nothing kept once the aircraft is that old."""
        now = self.wall()
        if not self.args.state or periodic and now - self.state_saved < STATE_SAVE_S:
            return
        self.state_saved = now
        tracks = {}
        for h, t in self.tracks.items():
            if t.last is None or now - t.last_msg > STATE_MAX_AGE_S:
                continue
            rec = {f: getattr(t, f) for f in STATE_FIELDS}
            rec["alerted"] = {k: list(v) for k, v in t.alerted.items()}
            rec["sent"] = list(t.sent)
            rec["last"] = asdict(t.last)
            tracks[h] = rec
        try:
            tmp = self.args.state + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"saved": now, "tracks": tracks, "rotations": self.rotations,
                           "learned": {k: v for k, v in (self.schedule.learned if self.schedule else {}).items()
                                       if now - v[1] <= LEARNED_KEEP_S},
                           "sightings": {k: v for k, v in (self.schedule.sightings if self.schedule else {}).items()
                                         if now - v[2] <= LEARNED_KEEP_S},
                           "avstack": self.avstack.state() if self.avstack else self.avstack_state}, f)
            os.replace(tmp, self.args.state)
            log.debug("state of %d aircraft written to %s", len(tracks), self.args.state)
        except OSError as e:
            log.warning("could not write %s: %s", self.args.state, e)

    def load_state(self) -> None:
        """The legs the last run saved (save_state). The aircraft start as lost (silent through the restart: its
        silence was not seen to begin, so it is not alerted) and keep their leg, follows, cooldowns and map alerts."""
        if not self.args.state or not os.path.exists(self.args.state):
            return
        try:
            with open(self.args.state, encoding="utf-8") as f:
                data = json.load(f)
            now, n = self.wall(), 0
            for h, rec in data.get("tracks", {}).items():
                if now - rec.get("last_msg", 0) > STATE_MAX_AGE_S or h in self.tracks:
                    continue
                t = Track(h)
                for f in STATE_FIELDS:
                    if f in rec:
                        setattr(t, f, rec[f])
                t.alerted = {k: tuple(v) for k, v in rec.get("alerted", {}).items()}
                t.sent = deque((tuple(x) for x in rec.get("sent", [])), maxlen=MAP_ALERTS)
                t.takeoff_pos = tuple(t.takeoff_pos) if t.takeoff_pos else None
                t.stop_wait = tuple(t.stop_wait) if t.stop_wait else None
                t.samples.append(Sample(**rec["last"]))
                t.lost = True
                self.tracks[h] = t
                n += 1
            self.rotations.update(data.get("rotations", {}))
            self.avstack_state = data.get("avstack") or {}  # (kept when run without the key: its count this month)
            if self.avstack:
                self.avstack.load(self.avstack_state)
            if self.schedule:
                self.schedule.learned.update({k: v for k, v in data.get("learned", {}).items()
                                              if now - v[1] <= LEARNED_KEEP_S})
                self.schedule.sightings.update({k: v for k, v in data.get("sightings", {}).items()
                                                if now - v[2] <= LEARNED_KEEP_S})
            log.info("state of %d aircraft read from %s (saved %.0f min ago)", n, self.args.state,
                     (now - data.get("saved", now)) / 60)
        except (OSError, ValueError, TypeError, KeyError) as e:
            log.warning("could not read %s: %s - starting without it", self.args.state, e)

    def past_aero(self) -> set:
        """Ids of the AeroSignals (and "sa:" Squawk Alert) posts already announced in --jsonl / --telegram-posts (a restart
        does not repeat them), and the callsigns already alerted EMERGENCY there (as "cs:<callsign>")."""
        out = set()
        for name in (self.args.jsonl, getattr(self.args, "telegram_posts", "")):
            try:
                with open(name, encoding="utf-8") as f:
                    for line in f:
                        out.update(re.findall(r"spotterintel\.bsky\.social/post/([a-z0-9]+)", line))
                        out.update("sa:" + x for x in re.findall(r"mstdn\.social/@SquawkAlert/(\d+)", line))
                        if '"kind": "EMERGENCY"' in line:
                            try:
                                out.add("cs:" + (json.loads(line).get("callsign") or ""))
                            except ValueError:
                                pass
            except (OSError, TypeError):
                pass
        return out

    def squawk_ask(self, code: str) -> tuple | None:
        """(server time, aircraft sending `code`) from the first of --squawk-providers that answers, else None."""
        for prov in self.args.squawk_providers:
            if prov in self.disabled:
                continue
            try:
                now_r, acs = self.fetch("sqk", prov, LOW, code=code)
            except requests.HTTPError as e:
                self.note_refusal(prov, e)
                log.debug("%s squawk %s: %s", prov, code, e)
            except (requests.RequestException, ValueError) as e:  # Throttled included
                log.debug("%s squawk %s: %s", prov, code, e)
            else:
                return now_r, acs
        return None

    def squawk_live(self, now: float) -> None:
        """An empty search says nothing unless the same search finds a code that is always in the air."""
        if now - self.squawk_live_at < SQUAWK_LIVE_S:
            return
        self.squawk_live_at = now
        got = self.squawk_ask(SQUAWK_LIVE_CODE)
        if got is None:
            return  # no answer: not the filter's fault, and logged as failures of the feed
        match = sum(str(ac.get("squawk")) == SQUAWK_LIVE_CODE for ac in got[1])
        dead = not match or match < len(got[1])
        if dead and not self.squawk_dead:
            log.error("squawk search not to be trusted: %d aircraft answered for %s, %d of them sending it",
                      len(got[1]), SQUAWK_LIVE_CODE, match)
        elif self.squawk_dead and not dead:
            log.info("squawk search works again: %d aircraft on %s", match, SQUAWK_LIVE_CODE)
        self.squawk_dead = dead

    def squawk_ours(self, hexid: str, cs: str, ac: dict | None = None) -> bool:
        """A flight of ours, as AeroSignals' posts are judged: tracked as ours, on the board, or routed through Israel; or
        inside --radius (`ac`'s position): the local poll alerts any squawk there it hears, and 4XDAV (C172, 7700 at 7,100 ft
        21 nm E of TLV, 5 Nov 2026) was missing from it while adsb.fi's search had it - "not ours"."""
        lat, lon = (ac or {}).get("lat"), (ac or {}).get("lon")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and haversine_nm(
                self.args.lat, self.args.lon, lat, lon) <= self.args.radius:
            return True
        t = self.tracks.get(hexid)
        if t and (t.followed or t.sched):
            return True
        if self.schedule and cs in self.schedule.by_callsign and not (t and cs == t.flown_cs):
            return True
        try:
            codes = self.standing.route(cs) if cs and self.standing and not self.routes_off else None
        except requests.RequestException:  # (Throttled too: asked again on the next search)
            return False
        return any(c.startswith("LL") for c in codes or [])

    def squawk_search(self, local_hexes: set) -> list:
        """Aircraft squawking 7700 / 7600 / 7500 anywhere, from the feeds' own search, every --squawk-interval, LOW priority.
        The owner did not want a squawk to rest on one Bluesky account (3 Nov 2026). One of ours joins the poll's batches and
        check_emergency alerts it as any other (same code within 3 h: not twice); the rest of the world is only logged."""
        a, now = self.args, self.wall()
        if a.squawk_interval <= 0:
            return []
        out = []
        # each code has its own time: the budget can refuse a LOW request halfway through, and the same code must not be
        # the one left out every time
        for code in sorted(self.squawk_due, key=self.squawk_due.get):
            if now < self.squawk_due[code]:
                continue
            got = self.squawk_ask(code)
            self.squawk_due[code] = now + (a.squawk_interval if got else min(SQUAWK_RETRY_S, a.squawk_interval))
            for ac in (got[1] if got else ()):
                hexid, cs = (ac.get("hex") or "").lower(), (ac.get("flight") or "").strip()
                if str(ac.get("squawk")) != code or not hexid or hexid in local_hexes:
                    continue  # (not what we asked for: a filter gone wrong must not alert the world's aircraft)
                if self.squawk_ours(hexid, cs, ac):
                    log.info("squawk %s on %s (%s), from %s's squawk search", code, cs or hexid, hexid, ac.get("_feed"))
                    out.append((got[0], ac))
                elif now - self.squawk_elsewhere.get((hexid, code), -1e12) > AERO_MAX_AGE_S:
                    self.squawk_elsewhere[(hexid, code)] = now
                    log.info("squawk elsewhere: %s on %s (%s, %s) at %s,%s %s ft, not ours", code, cs or "?", hexid,
                             ac.get("t") or "?", ac.get("lat"), ac.get("lon"), ac.get("alt_baro"))
        self.squawk_live(now)
        return out

    def aerosignals(self, local: list) -> list:
        """Read AeroSignals' posts every --aerosignals-interval (LOW priority, another host); a squawk of a flight
        to / from Israel is looked for in the remote feeds by its callsigns. Returns their answers, to be
        merged with the poll's (the aircraft then gets a track, is followed, and aero_alerts announces it)."""
        a = self.args
        if a.aerosignals_interval <= 0:
            return []
        now = self.wall()
        if now - self.aero_at >= a.aerosignals_interval:
            self.aero_at = now
            self.read_aerosignals(now)
        batches = []
        for c in self.aero_pending.values():
            if self.aero_track(c) is None and c["callsigns"] and now - c.get("asked", -1e12) >= 60:
                c["asked"] = now
                for prov in a.remote_providers:
                    batches += self.remote_query(prov, "callsign", c["callsigns"], local, 1)[0]
        return batches

    def read_aerosignals(self, now: float) -> None:
        q = urlencode({"actor": AEROSIGNALS_ACTOR, "limit": 30, "filter": "posts_no_replies"})
        try:
            data = self.http.get_json(f"{AEROSIGNALS}?{q}", LOW)
        except (requests.RequestException, ValueError) as e:  # Throttled included
            log.warning("AeroSignals (Bluesky) not read: %s", e)
            return
        for item in data.get("feed") or []:
            post = item.get("post") or {}
            uri, rec = post.get("uri") or "", post.get("record") or {}
            pid = uri.rsplit("/", 1)[-1]
            if not uri or uri in self.aero_seen or pid in self.aero_seen or rec.get("reply"):
                continue
            self.aero_seen.add(uri)
            c = aero_case(rec.get("text", ""))
            if not c:
                continue
            try:
                c["t"] = datetime.fromisoformat(rec["createdAt"].replace("Z", "+00:00")).timestamp()
            except (KeyError, ValueError):
                continue
            if now - c["t"] > AERO_MAX_AGE_S:
                continue
            if not {c.get("from"), c.get("to")} & ISRAEL_IATA:
                log.debug("AeroSignals: squawk %s of %s%s %s -> %s, not ours", c["squawk"], c.get("iata", ""),
                          c.get("number", ""), c.get("from"), c.get("to"))
                continue
            c.update(uri=uri, pid=pid, url=f"https://bsky.app/profile/{AEROSIGNALS_ACTOR}/post/{pid}",
                     callsigns=self.aero_callsigns(c), flight=c.get("iata", "") + c.get("number", ""))
            log.info("AeroSignals: squawk %s on %s %s -> %s (%s) - looking for it: %s", c["squawk"],
                     c["flight"] or c.get("airline"), c.get("from"), c.get("to"), c["url"], ",".join(c["callsigns"]))
            self.aero_pending[uri] = c

    def aero_callsigns(self, c: dict) -> list[str]:
        """Callsigns a squawk post's flight may send: the board's for that flight, else airline ICAO + number."""
        iata, num = c.get("iata"), c.get("number") or ""
        if not (iata and num):
            return []
        out = []
        for f in (self.schedule.flights if self.schedule else []):
            if same_flight(f.flight, iata, num):
                out += list(f.callsigns) + list(f.alt_callsigns)
        try:
            icao = AIRLINE_ICAO.get(iata) or self.resolve_airline(iata)
        except requests.RequestException:
            icao = None
        if icao:
            n = num.lstrip("0") or "0"
            out += [icao + n] + ([f"{icao}{int(n):03d}"] if n.isdigit() and len(n) < 3 else [])
        return list(dict.fromkeys(out))

    def aero_track(self, c: dict) -> Track | None:
        """The aircraft of a squawk post among our tracks (by callsign, or the board flight), heard near its time."""
        hits = [t for t in self.tracks.values() if t.last and abs(t.last_msg - c["t"]) <= AERO_MAX_AGE_S
                and (t.callsign in c["callsigns"] or (t.sched and c.get("iata") and same_flight(
                    t.sched.flight, c["iata"], c.get("number") or "")))]
        return max(hits, key=lambda t: t.last_msg, default=None)

    def aero_alerts(self) -> None:
        """Announce each pending AeroSignals squawk once: as EMERGENCY on its aircraft when we have it (unless
        the monitor alerted its emergency already), else after AERO_FIND_S as the post alone."""
        for uri, c in list(self.aero_pending.items()):
            t = self.aero_track(c)
            sq = c["squawk"]
            told = ("cs:" + t.callsign in self.aero_seen) if t else any("cs:" + x in self.aero_seen for x in c["callsigns"])
            if t and any(k.startswith("EMERGENCY") and abs(at - c["t"]) <= AERO_MAX_AGE_S
                         for k, (at, _) in t.alerted.items()) or told:
                log.info("AeroSignals: squawk %s on %s - our own EMERGENCY alert was sent already", sq, c["flight"])
            elif t:
                # at the post's time when our last report of it is older (IZ992: heard last an hour before, over
                # the Atlantic): the map link then shows the flight around the squawk, not an hour before it
                at = t.last if t.last.t >= c["t"] else Sample(**{**t.last.__dict__, "t": c["t"]})
                self.alert(t, "EMERGENCY", f"squawk {sq} ({EMERGENCY_SQUAWKS[sq]}) reported by AeroSignals at "
                           f"{time.strftime('%H:%M', time.gmtime(c['t']))} UTC, {c['url']} - not seen in our feed's "
                           f"reports", key=f"EMERGENCY:{sq}", force=True, sample=at)
            elif self.wall() - c["t"] > AERO_FIND_S:
                log.warning("AeroSignals: squawk %s on %s - the aircraft is not in our feeds (%s)", sq, c["flight"],
                            ",".join(c["callsigns"]) or "no callsign")
                self.notifier.send_post(c)
            else:
                continue
            del self.aero_pending[uri]
            self.aero_seen.add(c["pid"])

    def squawkalert(self, local: list, local_hexes: set) -> list:
        """Read Squawk Alert's posts on Mastodon every --squawkalert-interval (LOW priority, another host; public API, no
        login). Its posts name no route but give the aircraft's hex: the remote feeds are asked for it, and an aircraft of
        ours (`squawk_ours`, with its position) joins the poll's batches; squawkalert_alerts then announces it. It posts
        ~15-20 squawks a day, light aircraft too: 4XDAV (5 Nov 2026) and OS82 (18 Oct) were among them."""
        a = self.args
        if a.squawkalert_interval <= 0:
            return []
        now = self.wall()
        if now - self.sa_at >= a.squawkalert_interval:
            self.sa_at = now
            self.read_squawkalert(now)
        ask = [c for c in self.sa_pending.values() if c.get("ours") is None and c["hex"] not in local_hexes
               and now - c.get("asked", -1e12) >= 60]
        if not ask:
            return []
        for c in ask:
            c["asked"] = now
        batches, answered = [], set()
        for prov in a.remote_providers:
            got = self.remote_query(prov, "hex", [c["hex"] for c in ask if c["hex"] not in answered], local, 1)[0]
            for now_r, ac in got:
                hexid = (ac.get("hex") or "").lower()
                c = next((c for c in ask if c["hex"] == hexid), None)
                if c is None or hexid in answered:
                    continue
                answered.add(hexid)
                c["ours"] = self.squawk_ours(hexid, (ac.get("flight") or "").strip(), ac)
                if c["ours"]:
                    batches.append((now_r, ac))
            if len(answered) == len(ask):
                break
        return batches

    def read_squawkalert(self, now: float) -> None:
        q = urlencode({"limit": 20, "exclude_replies": "true", "exclude_reblogs": "true"})
        try:
            data = self.http.get_json(f"{SQUAWKALERT}?{q}", LOW)
        except (requests.RequestException, ValueError) as e:  # Throttled included
            log.warning("Squawk Alert (Mastodon) not read: %s", e)
            return
        for post in data if isinstance(data, list) else []:
            pid = str(post.get("id") or "")
            if not pid or "sa:" + pid in self.aero_seen:
                continue
            self.aero_seen.add("sa:" + pid)
            c = squawkalert_case(post.get("content", ""))
            if not c:
                continue
            try:
                c["t"] = datetime.fromisoformat(post["created_at"].replace("Z", "+00:00")).timestamp()
            except (KeyError, ValueError, AttributeError):
                continue
            if now - c["t"] > AERO_MAX_AGE_S:
                continue
            c.update(pid="sa:" + pid, url=post.get("url") or f"{SQUAWKALERT_PAGE}/{pid}")
            t = self.tracks.get(c["hex"])
            if t and t.last and abs(t.last_msg - c["t"]) <= AERO_MAX_AGE_S:  # (heard: judged by its track)
                c["ours"] = self.squawk_ours(c["hex"], t.callsign, {"lat": t.last.lat, "lon": t.last.lon})
            log.info("Squawk Alert: squawk %s on %s (%s) - %s", c["squawk"], " / ".join(c["callsigns"]) or "?", c["hex"],
                     {True: "ours", False: "not ours"}.get(c.get("ours"), "looking for it"))
            if c.get("ours") is False:
                continue
            self.sa_pending[pid] = c

    def squawkalert_alerts(self) -> None:
        """Each pending Squawk Alert post once: EMERGENCY on its aircraft when it is ours (unless an EMERGENCY of the flight
        was alerted already: our feed's, AeroSignals'), logged when it is not; not found within AERO_FIND_S: the post alone,
        when its callsign is ours by the board or the route data."""
        for pid, c in list(self.sa_pending.items()):
            sq, t = c["squawk"], self.tracks.get(c["hex"])
            if t and not (t.last and abs(t.last_msg - c["t"]) <= AERO_MAX_AGE_S):
                t = None
            if t and c.get("ours") is None:
                c["ours"] = self.squawk_ours(t.hex, t.callsign, {"lat": t.last.lat, "lon": t.last.lon})
            name = " / ".join(c["callsigns"]) or c["hex"]
            if c.get("ours") is False:
                log.info("Squawk Alert: squawk %s on %s (%s), not ours", sq, name, c["hex"])
            elif t and (any(k.startswith("EMERGENCY") and abs(at - c["t"]) <= AERO_MAX_AGE_S
                            for k, (at, _) in t.alerted.items()) or "cs:" + t.callsign in self.aero_seen):
                log.info("Squawk Alert: squawk %s on %s - our own EMERGENCY alert was sent already", sq, name)
            elif t:
                at = t.last if t.last.t >= c["t"] else Sample(**{**t.last.__dict__, "t": c["t"]})
                self.alert(t, "EMERGENCY", f"squawk {sq} ({EMERGENCY_SQUAWKS[sq]}) reported by Squawk Alert at "
                           f"{time.strftime('%H:%M', time.gmtime(c['t']))} UTC, {c['url']} - not seen in our feed's "
                           f"reports", key=f"EMERGENCY:{sq}", force=True, sample=at)
            elif self.wall() - c["t"] > AERO_FIND_S:
                if any(self.squawk_ours(c["hex"], cs) for cs in c["callsigns"]) and not any(
                        "cs:" + cs in self.aero_seen for cs in c["callsigns"]):
                    log.warning("Squawk Alert: squawk %s on %s - the aircraft is not in our feeds", sq, name)
                    self.notifier.send_post(c)
                else:
                    log.info("Squawk Alert: squawk %s on %s (%s) not found in our feeds, not ours by callsign", sq, name,
                             c["hex"])
            else:
                continue
            del self.sa_pending[pid]
            self.aero_seen.add(c["pid"])

    def telegram_followups(self, now: float) -> None:
        """One follow-up per Telegram thread (Notifier.tg_threads), as a reply to its first message: how the flight
        ended or where it is, its alerts, and the map of the whole flight (the map of each message showed only the
        track flown by then). Sent when it lands, else TG_FOLLOWUP_S after the thread's last message; only for a
        flight with several messages or an emergency / diversion / return (FOLLOWUP_KINDS)."""
        n = self.notifier
        for hexid, th in list(n.tg_threads.items()):
            if th.get("done"):
                continue
            t = self.tracks.get(hexid)
            if t is None or t.last is None:
                if now - th["last"] > 2 * TG_FOLLOWUP_S:
                    n.close_thread(hexid, now)  # forgotten (out of our feeds for hours): nothing to add
                continue
            s = t.last
            sent = [(k, x) for k, x in t.sent if x >= th["t"] - 60]
            landed = s.on_ground and (s.gs is None or s.gs < 50) and max(s.t, now) - th["last"] >= 120
            # its last message was the landing (LY353 TLV -> MUC on the ground at Athens, 21 Oct 2026: the follow-up 2 min
            # later said the same): no text, only the picture of the flight when there is one
            closing = bool(landed and sent and sent[-1][0] in ("DIVERSION", "RETURNED") and t.alerted.get(
                sent[-1][0], (0, 0))[0] == sent[-1][1] and self.landed_at(t, sent[-1][1]))
            if closing and not self.args.telegram_images:
                n.close_thread(hexid, s.t)
                continue
            if not closing and not (th.get("n", 1) >= 2 or any(base_kind(k) in FOLLOWUP_KINDS for k, _ in sent)):
                if now - th["last"] > TG_FOLLOWUP_S:
                    th["done"] = True
                continue
            if not (landed or now - s.t >= TG_FOLLOWUP_S or now - th["last"] >= TG_FOLLOWUP_MAX_S):
                continue
            tz = ZoneInfo("Asia/Jerusalem")
            hm = lambda x: datetime.fromtimestamp(x, tz).strftime("%H:%M")  # noqa: E731
            if landed:
                field = self.standing.airfield_near(s.lat, s.lon) if self.standing else None
                apt, ad = (field if field and field[1] <= LANDING_AIRPORT_NM else nearest_airport(s.lat, s.lon))
                if field and field[1] <= LANDING_AIRPORT_NM:
                    apt = " ".join(x for x in (self.standing.airport_info(apt) or ()) if x) or apt
                outcome = f"on the ground {'at ' + apt if ad <= LANDING_AIRPORT_NM else f'{self.dist(s):.0f} nm from {self.args.airport}'} {hm(s.t)}"
            elif t.lost or now - s.t > self.args.lost_after_remote:
                level = f"FL{s.alt // 100:03d}" if (s.alt or 0) >= 10000 else f"{s.alt} ft"
                outcome = f"last heard {hm(s.t)} at {level}, {self.dist(s):.0f} nm from {self.args.airport}"
            else:
                level = f"FL{s.alt // 100:03d}" if (s.alt or 0) >= 10000 else f"{s.alt} ft"
                outcome = f"flying at {level} {hm(s.t)}, {self.dist(s):.0f} nm from {self.args.airport}"
            named = [(t.shown_kind(k, x), x) for k, x in sent]
            names = ", ".join(f"{alert_name(k)} {hm(x)}" for k, x in named)
            links = external_links(t, s.t, self.args.viewer_url)
            ident = self.flight_number(t) or t.callsign or hexid.upper()
            # (the route its first message named: after a landing the leg is flown and the board row dropped, and the
            #  route data may be another leg's - LH697 TLV -> FRA landed at Athens, its update read "LH697 Arbil ->
            #  Frankfurt" from DLH697 ORER-EDDF, 7 Nov 2026)
            route = th.get("route") or self.route_text(t, *self.classify(t))
            segments = [{"text": f"\U0001f9fe Update: {ident}{' ' + route if route else ''} - {outcome}. "
                                 f"Alerts: {names or '-'}.\n"}]
            for i, (label, key) in enumerate((("Map of the flight", "map"), ("Replay", "replay_adsbx"),
                                              ("FR24", "fr24_flight"))):
                if links.get(key):
                    segments += ([{"text": " \u00b7 "}] if i else []) + [{"link": label, "url": links[key]}]
            image = None
            if self.args.telegram_images:
                when = datetime.fromtimestamp(s.t, tz)
                image = {"hex": hexid, "t": sent[-1][1] if sent else th["t"],
                         "alerts": [(alert_name(k), x) for k, x in named],
                         "title": f"{ident}  {route}" if route else ident,
                         "sub": " \u00b7 ".join(x for x in (self.airline_name(t), " ".join(y for y in (t.actype, t.reg) if y),
                                                            f"{when.day} {when:%b %Y}", outcome) if x)}
            n.follow_up(hexid, s.t, segments, image=image, image_only=closing)
            th["done"] = True

    @staticmethod
    def landed_at(t: Track, when: float) -> bool:
        """It was on the ground at `when` (its report then): an alert at that time was about the landing."""
        at = [x for x in t.samples if abs(x.t - when) < 1]
        return bool(at) and at[-1].on_ground

    def skydive_note(self, t: Track, now: float) -> str:
        """' [skydiving pattern: ...]' for alerts within 30 min of a lift, else ''."""
        k = t.skydive
        if not k or now - k["t"] > 1800:
            return ""
        return (f" [skydiving pattern, {k['model']}: {k['gs']} kt at {k['top']} ft then a dive; "
                f"lift {k['lift']}]")

    def check_holding(self, t: Track) -> None:
        """An airliner circling (holding pattern / orbit) for unusually long instead of landing:
        reported after --holding-minutes, and again after each further period. Military aircraft
        and non-airline traffic (training, patrols, survey) circle as their job: not reported."""
        a, s = self.args, t.last
        if s.on_ground or t.military or not airline_like(t):
            return
        radius = t.circling()
        if radius is None:
            if t.hold_since and s.t - t.hold_last > 300:
                t.hold_since, t.hold_alerted = 0.0, 0
            return
        if not t.hold_since:  # began about when the circling window did
            t.hold_since = min(x.t for x in t.samples if x.t >= s.t - 720)
        t.hold_last = s.t
        minutes = (s.t - t.hold_since) / 60
        periods = int(minutes // a.holding_minutes)
        if periods > t.hold_alerted:
            t.hold_alerted = periods
            back = t.sample_ago(120)
            if (s.alt or 0) < HOLDING_LANDING_ALT and ((s.vrate or 0) < 0
                                                       or back and (back.alt or 0) >= (s.alt or 0) + 500):
                # on final: the circling is ending in a landing (FR6789, 17 Oct 2026, "circling for 30 min ...
                # at 275 ft" on short final at Venice, in the AeroSignals squawk replay). Or level a moment on the way
                # down (500 ft lost in 2 min): ETD5SM held over Jerusalem at 9,850 ft, then at the period was level at
                # 2,475 ft intercepting the glide slope 11 nm from TLV - "circling for 30 min" on Telegram (8 Nov 2026)
                log.info("%s circled %.0f min, now descending through %s ft at %.4f,%.4f: landing - not alerted as "
                         "holding", t.label(), minutes, s.alt, s.lat, s.lon)
                return
            if ((s.alt or 0) < HOLDING_LOCAL_ALT and not t.sched and not self.routes.get(t.callsign, (0, None))[1]
                    and (t.callsign or "")[:3] not in SCHEDULED_ONLY):
                # no route and low: circuits / training (RJA017 at 4,300 ft near Amman, 18 Oct 2026); a
                # flight that can't land is a scheduled one, holding higher. Not Air Haifa: HFA762 (4X-IHD, AT76),
                # no board row (Haifa's flights are not on TLV's) nor route, circled 60 min at ~2,900 ft (6 Dec 2026)
                log.info("%s circling for %.0f min within ~%.0f nm at %s ft at %.4f,%.4f with no route - training / "
                         "circuits, not alerted", t.label(), minutes, radius, s.alt, s.lat, s.lon)
                return
            self.alert(t, "HOLDING", f"circling for {minutes:.0f} min within ~{radius:.0f} nm at {s.alt} ft "
                       f"({self.dist(s):.0f} nm from {a.airport})", severity=minutes, force=True)

    def check_sharp_turn(self, t: Track) -> None:
        """Turn tighter than airliners fly (implied bank angle), anywhere - also near airports."""
        a, s = self.args, t.last
        if (s.on_ground or s.track is None or not s.gs or s.gs < 150 or (s.alt or 0) < 1500
                or s.gs > (BIZJET_MAX_KT if BIZJET_TYPES.fullmatch(t.actype or "")
                           else TURBOPROP_MAX_KT if TURBOPROP_TYPES.fullmatch(t.actype or "")
                           else a.max_gap_speed if t.large or t.military else SMALL_MAX_KT)):
            return  # (faster than any airliner flies: a bad speed - THY6219 "843 kt" at 8,700 ft, 14 Oct 2026;
            #          HEZ652, a Hawker 800 "at 728 kt" at FL190 in GPS jamming, 22 Oct 2026; 679, a GLF5 "at 599 kt")
        if self.trusted_gs(t) is None or t.turn_held:
            return  # a speed its positions do not back (the check the climb / descent angle uses); one waiting
        old = t.sample_ago(25)
        if not old or old.track is None or not old.gs or old.t < t.turn_glitch:
            return  # (from a glitch's report: its way back is no turn either)
        dt = s.t - old.t
        dtrk = heading_diff(s.track, old.track)
        if dt <= 0 or dtrk < 20:
            return
        # positions must agree with the speeds, or the "turn" is a GNSS/position glitch
        moved = haversine_nm(old.lat, old.lon, s.lat, s.lon)
        expect = (s.gs + old.gs) / 2 * dt / 3600
        if not 0.6 <= moved / expect <= 1.4 or not 0.6 <= moved / (s.gs * dt / 3600) <= 1.4:
            return  # (the bank uses the new speed: IZ98, an A321 at FL123 in GPS jamming, 300 then "675 kt" while
            #          its positions moved at ~320, was "~53 deg bank", 25 Oct 2026)
        # ...and the path must bend like the reported tracks: a corrupted velocity message (4X-CZF,
        # 6 Oct 2026: straight on 131 deg, one reading 262 deg / 3,571 kt) is a "turn" otherwise
        p_old, p_new = t.path_into(old), t.path_into(s)
        if p_old is None or p_new is None or p_new[1] <= p_old[1]:
            return
        by_track = (s.track - old.track + 540) % 360 - 180
        by_path = (p_new[0] - p_old[0] + 540) % 360 - 180
        if by_track * by_path <= 0 or abs(by_path) < abs(by_track) / 2:
            return
        # the turn rate the positions show counts too, the lower one: LY316 (B789, FL146, 26 Oct 2026) "7 -> 116 deg
        # in 28 s (~48 deg bank)" from its reported tracks, a steady 23-30 deg turn of 60 s in ADS-B Exchange's trace;
        # VPCMV (GLEX) out of Amman "39 deg", 24-29 in the trace
        rate = min(math.radians(dtrk) / dt, math.radians(abs(by_path)) / (p_new[1] - p_old[1]))
        bank = math.degrees(math.atan(rate * s.gs * 0.5144 / 9.81))
        if bank >= a.max_bank:
            base = next((y for y in reversed(t.samples) if old.t <= y.t < s.t and y.track is not None and y.gs
                         and heading_diff(y.track, old.track) <= 10), old)  # its last report on the old course
            t.turn_held = (base, s, f"{old.track:.0f} -> {s.track:.0f} deg in {dt:.0f}s at {s.gs:.0f} kt "
                           f"(~{bank:.0f} deg bank) at {s.alt} ft", bank)

    def settle_turn(self, t: Track, x: Sample | None, label: str) -> None:
        """A held SHARP_TURN (check_sharp_turn) against a later report x, trusted or not (`label`): back on the old
        course within 30 deg, where the report before the turn would have flown to (1.5 nm, or 10% of the way), is a
        glitch - dropped; a trusted report TURN_HOLD_S after the turn that is not, or x None (nothing heard), sends it.
        4X-CZF (H25B, FL240, 27 Oct 2026): straight on 349 deg at 388 kt, it reported 58 deg at 551 kt for 22 s, its
        positions running off ENE, then 349 deg again where it would have been: "~48 deg bank" on Telegram. Turning
        aircraft draw an arc; a velocity / position glitch zig-zags back. Cost: a SHARP_TURN is sent ~40 s later."""
        held = t.turn_held
        if not held or (x is not None and x.t <= held[1].t):
            return
        base, turn, msg, bank = held
        if x is not None:
            way = (base.gs or 0) * (x.t - base.t) / 3600
            there = destination(base.lat, base.lon, base.track, way)
            if (x.track is not None and heading_diff(x.track, base.track) <= 30
                    and haversine_nm(x.lat, x.lon, *there) <= max(1.5, 0.1 * way)):
                t.turn_held, t.turn_glitch = None, x.t
                log.info("%s SHARP_TURN %s not alerted: %.0f s later on %.0f deg where it would have been "
                         "without it - a velocity / position glitch", t.label(), msg, x.t - turn.t, x.track)
                return
            if label or x.t - turn.t < TURN_HOLD_S:
                return
        t.turn_held = None
        self.alert(t, "SHARP_TURN", msg, severity=bank, sample=turn)

    def check_jump(self, t: Track, prev: Sample | None) -> None:
        s = t.last
        if prev is None or s is prev:
            return
        dt = s.t - prev.t
        d = haversine_nm(prev.lat, prev.lon, s.lat, s.lon)
        if dt <= 0 or d < 2:
            return
        kt = d / (dt / 3600)
        if t.position_only() and not self.hot(t):
            log.info("%s position-only track (MLAT) moved %.1f nm in %.0fs - receiver geometry, not alerted",
                     t.label(), d, dt)
            return
        # Over a long gap position noise is negligible, so the limit is what an aircraft can
        # average (airliner ground-speed record ~700 kt); military jets keep the looser limit.
        gap_limit = self.args.max_speed if t.military else self.args.max_gap_speed
        if dt <= 120 and kt > self.args.max_speed:
            self.alert(t, "POSITION_JUMP", f"{d:.1f} nm in {dt:.0f}s (~{kt:.0f} kt) - "
                       "possible GPS spoofing or bad data")
        elif dt > 120 and kt > gap_limit:  # shorter gaps: noise; a plausible distance: just unheard
            self.alert(t, "POSITION_JUMP", f"reappeared {d:.1f} nm away after {dt:.0f}s without "
                       f"position (~{kt:.0f} kt average) - possible GPS spoofing or bad data")
        elif len(t.samples) >= 3 and t.samples[-2] is prev:
            # one position off the track and the next back on it: A -> B -> C would need an
            # impossible speed, A -> C directly is ordinary (spoofing / MLAT outlier)
            a, b = t.samples[-3], prev
            span = s.t - a.t
            ab, ac = haversine_nm(a.lat, a.lon, b.lat, b.lon), haversine_nm(a.lat, a.lon, s.lat, s.lon)
            if span > 0 and min(ab, d) >= 5 and (ab + d) / (span / 3600) > gap_limit \
                    and ac / (span / 3600) <= gap_limit:
                self.alert(t, "POSITION_JUMP", f"one position {min(ab, d):.1f} nm off the track, then back "
                           f"({ab + d:.0f} nm in {span:.0f}s via it, ~{(ab + d) / (span / 3600):.0f} kt) - "
                           "possible GPS spoofing or bad data")

    def check_stops(self, now: float) -> None:
        """An arrival waiting at a stop on its way (`early_stop`): airborne again = a stop; heard on the ground there
        at its board time = a DIVERSION. On a report older than STOP_FRESH_S it may have left unheard: only logged."""
        for t in self.tracks.values():
            if not t.stop_wait or not t.last:
                continue
            late, apt, lat, lon, landed = t.stop_wait
            if not t.last.on_ground:
                t.stop_wait = None
                log.info("%s airborne again after its stop at %s", t.label(), apt)
            elif now > late:
                t.stop_wait = None
                if now - t.last.t > STOP_FRESH_S:
                    log.info("%s at its board time last heard on the ground at %s %.0f min ago: not known to be still "
                             "there, not alerted", t.label(), apt, (now - t.last.t) / 60)
                elif haversine_nm(t.last.lat, t.last.lon, lat, lon) <= DIVERTED_NM:
                    t.followed = True
                    self.diversion(t, "ARR", f"{self.args.airport} arrival on the ground {self.dist(t.last):.0f} "
                               f"nm away at {apt} since {time.strftime('%H:%M', time.gmtime(landed))}"
                               f"Z, still there at its scheduled {t.sched.when if t.sched else 'time'}")

    def check_landing(self, t: Track, kind: str, d: float) -> None:
        s = t.last
        if not (s.on_ground and t.was_airborne):
            return
        if kind == "ARR" and d > 15:
            orig = self.at_own_origin(t, s)
            if orig:
                log.info("%s on the ground at its origin %s, never seen leaving it: its previous flight, "
                         "not a diversion", t.label(), orig)
                return
            orig = self.other_end(t, "ARR")
            if (orig and 0 <= t.orig_first and t.orig_max <= DIVERTED_NM and t.max_alt < RETURN_MIN_ALT
                    and not self.in_emergency(t)):
                # never farther than this from its origin nor up at 10,000 ft in this leg: it has not left yet. 6H762
                # (OK-TST, PRG -> TLV) found by the board's callsign at Prague 3 h before its board time, one airborne
                # report while it taxied out, then "Landed at Prague" on Telegram and its departure turn a reversal
                # (12 Nov 2026)
                log.info("%s on the ground at its origin %s, never more than %.0f nm from it nor at %d ft: not left "
                         "yet, not a diversion", t.label(), orig[0], t.orig_max, RETURN_MIN_ALT)
                return
            stop = self.planned_stop(t, s, kind)
            if stop:
                log.info("%s on the ground at %s, a stop on its route - not a diversion", t.label(), stop)
                return
            stop = self.early_stop(t, s) if self.landing_place(t, d) is not None else None
            if stop:
                log.info("%s on the ground at %s on its way, in time to land by %s: probably a stop - a "
                         "DIVERSION if heard still there at %s", t.label(), stop, t.sched.when,
                         time.strftime("%H:%M:%SZ", time.gmtime(t.stop_wait[0])))
                return
            place = self.landing_place(t, d)
            if place is not None:
                self.diversion(t, "ARR", f"{self.args.airport} arrival on the ground "
                           f"{d:.0f} nm away at {s.lat:.4f},{s.lon:.4f}{place}")
        elif kind == "DEP" and d > 15:
            # a departure landing short of its destination: LY357 (TLV -> FRA, 7700) landed at Belgrade, and 14 of
            # the 74 AeroSignals squawk cases whose replay raised only EMERGENCY landed elsewhere (19 Oct 2026)
            # (seen leaving, or the board's: the route data alone gave four "PDX departures" landing at Seattle
            # in the QX2059 replay - today's routes on 2023 callsigns)
            dest = self.destination(t) if (t.sched or t.left_home) else None
            stop = self.planned_stop(t, s, kind) if dest else None
            if stop:
                log.info("%s on the ground at %s, a stop on its route - not a diversion", t.label(), stop)
            elif dest and haversine_nm(s.lat, s.lon, dest[1], dest[2]) > DIVERTED_NM:
                place = self.landing_place(t, d)
                if place is not None and self.beyond_leg(t, s, dest):
                    log.info("%s on the ground %.0f nm from %s, long after that leg should have ended: another leg on "
                             "its callsign, not a diversion", t.label(), haversine_nm(s.lat, s.lon, dest[1], dest[2]), dest[0])
                elif place is not None and self.back_to_prev(t, s):
                    log.info("%s on the ground at %s, where its arrival at %s came from, off the board: the route data's %s "
                             "is stale - not a diversion", t.label(), t.prev_from[0], self.args.airport, dest[0])
                elif place is not None:
                    self.diversion(t, "DEP", f"{self.args.airport} departure bound for {dest[0]} on the ground "
                               f"{haversine_nm(s.lat, s.lon, dest[1], dest[2]):.0f} nm from it at "
                               f"{s.lat:.4f},{s.lon:.4f}{place}")
        elif kind == "DEP" and d < 15 and (t.max_dist > 40 or t.max_alt >= RETURN_MIN_ALT
                                           or t.max_alt >= 1500 and self.in_emergency(t)):
            # Far out, or high: AS1282 (door plug, 6 Jan 2024) climbed to 16,000 ft and landed back
            # 29 nm out at most - too close for TURNING_BACK (--off-course-min-dist) and for 40 nm. Or
            # squawking an emergency: DL2692 (MSP -> JFK, 7700) landed back from 3,775 ft.
            self.alert(t, "RETURNED", f"{self.args.airport} departure landed back at "
                       f"{self.args.airport} (had reached {t.max_dist:.0f} nm, {t.max_alt} ft)")

    def landing_place(self, t: Track, d: float) -> str | None:
        """For a landing away from our airport: " (N nm from XXX)" (or "") when believable, None when not
        (logged). A landing is at an airport. On 11-12 Oct 2026 three arrivals touched down at TLV while
        their GPS still gave a fake place ("on the ground" 92, 95 and 108 nm away, 33-63 nm from any
        airport). Without the list of airports: not during a GPS episode."""
        s = t.last
        apt, ad = nearest_airport(s.lat, s.lon)
        field = self.standing.airfield_near(s.lat, s.lon) if self.standing else None
        episode = ((t.spoof and s.t - t.spoof_last <= 1800 and t.spoof)
                   or (t.gps and s.t - t.gps_last <= 1800 and t.gps))
        fake = self.fake_place(t, s)
        if fake:  # (the spoofer's place is an airport: Amman)
            self.note(t, "ground", f"reported on the ground {d:.0f} nm from {self.args.airport} at "
                      f"{s.lat:.4f},{s.lon:.4f} during {fake} - not taken as a landing")
            return None
        if (field[1] > LANDING_AIRPORT_NM) if field else (episode and ad > LANDING_AIRPORT_NM):
            self.note(t, "ground", f"reported on the ground {d:.0f} nm from {self.args.airport} at "
                      f"{s.lat:.4f},{s.lon:.4f}, " + (f"{field[1]:.0f} nm from the nearest airport ({field[0]})"
                                                      if field else f"during {episode}")
                      + " - not taken as a landing")
            return None
        if field and ad >= 20:
            apt, ad = field
        return f" ({ad:.0f} nm from {apt})" if ad < 20 else ""

    def destination(self, t: Track) -> tuple[str, float, float] | None:
        """(ICAO, lat, lon) of a departure's destination, from the route data when it starts at our airport."""
        return self.other_end(t, "DEP")

    def back_to_prev(self, t: Track, s: Sample) -> bool:
        """A departure off the board (route data only) on the ground within DIVERTED_NM of where the aircraft's last
        arrival at our airport came from, not hot, no emergency: the rotation home. AIZ301 (LZ-EAG, 13 Nov 2026 nightly
        review) came in as IZ302 KTW -> TLV, left as AIZ301 (listed LLBG-EGFF; the board's IZ301 is to Lodz) and landed
        at Katowice: "Landed at Katowice; listed for Cardiff" on Telegram."""
        return bool(t.prev_from and not t.sched and not self.hot(t) and not self.in_emergency(t)
                    and haversine_nm(s.lat, s.lon, t.prev_from[1], t.prev_from[2]) <= DIVERTED_NM)

    def other_end(self, t: Track, kind: str) -> tuple[str, float, float] | None:
        """(ICAO, lat, lon) of the far end of our airport's flight - a departure's destination ("DEP"), an
        arrival's origin ("ARR") - from the board, else the route data when it has our airport at the other
        end. The route data is not used where it disagrees with the board: ELY5417 TLV -> TBS (board), listed
        LLBG-LCLK, landed at Tbilisi and was a "departure bound for LCLK on the ground 671 nm from it" (19 Oct 2026)."""
        if not self.standing:
            return None
        board = t.sched.other if t.sched and t.sched.direction == kind else ""
        board = board if re.fullmatch(r"[A-Z0-9]{3}", board or "") else ""
        route = self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None
        parts = route.split("-") if route else []
        home = (self.args.airport, self.args.icao)
        far = None
        if len(parts) >= 2 and (parts[0] if kind == "DEP" else parts[-1]) in home:
            far = parts[-1] if kind == "DEP" else parts[0]
        try:
            pos = self.standing.airport(far) if far else None
            if board and not (pos and (self.standing.airport_info(far) or ("",))[0] == board):
                return self.standing.airport_by_iata(board)
        except requests.RequestException:
            return None
        return (far, *pos) if pos else None

    @staticmethod
    def in_emergency(t: Track) -> bool:
        """Squawking an emergency, or alerted one in the last 3 h."""
        now = t.last.t if t.last else 0
        return t.squawk in EMERGENCY_SQUAWKS or any(k.startswith("EMERGENCY") and now - at <= 3 * 3600
                                                    for k, (at, _) in t.alerted.items())

    def positioning(self, t: Track, orig: tuple) -> bool:
        """An arrival on its way to its own origin, not back from it: never seen leaving it nor farther from it
        than when first heard, where it came from seen (on the ground elsewhere, or its previous callsign in the
        air), no emergency. ISR152 Madrid -> Malaga before 6H152 AGP -> TLV (20 Oct 2026); ISR193 -> ISR182 in
        the air before Madrid. SWA512 (HNL -> SAN, 7700), watched from San Diego, was first heard at FL360 on its
        way back to Honolulu: a return."""
        return (t.orig_first > 60 and not t.orig_left and t.orig_max <= t.orig_first + 20 and t.came_from
                and not self.in_emergency(t))

    def at_own_origin(self, t: Track, s: Sample) -> str | None:
        """An arrival coming down at its own origin without having been seen leaving it (first heard over 60 nm
        from it, never farther than that, never on the ground or climbing near it): its previous flight, already
        under this one's callsign, not a diversion.
        9A-BTH changed ISR193 -> ISR182 in the air and was the "MAD -> TLV arrival going silent at 2,000 ft,
        probably landing elsewhere" on approach to Madrid (19 Oct 2026). A return flew away from it (QS1286 back
        at Prague), climbed out of it (SWA512 back at Honolulu) or was first heard near it (LAN454, 46 nm from
        Buenos Aires descending, its departure unseen)."""
        orig = self.other_end(t, "ARR")
        if orig and self.positioning(t, orig) and haversine_nm(s.lat, s.lon, orig[1], orig[2]) <= DIVERTED_NM:
            return orig[0]
        return None

    def planned_stop(self, t: Track, s: Sample, kind: str) -> str | None:
        """A stop on the way listed in its route (ICAO) within DIVERTED_NM, when the route's far end is the one
        `other_end` takes (board or route data, agreeing). KLM461 is EHAM-LCLK-LLBG: it lands at Larnaca on the
        way to TLV and was a DIVERSION "probably landing at LCA" (20 Oct 2026)."""
        route = self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None
        parts = route.split("-") if route else []
        home = (self.args.airport, self.args.icao)
        far = self.other_end(t, kind) if len(parts) >= 2 else None
        if not far:
            return self.board_stop(t, s, kind)
        stops = parts[1:-1] if far[0] == (parts[0] if kind == "ARR" else parts[-1]) else []
        if (t.sched and t.sched.direction == kind and len(parts) == 2 and far[0] != (parts[0] if kind == "ARR" else parts[-1])
                and (parts[-1] if kind == "ARR" else parts[0]) in home):
            # the board names the first origin (last destination), the route data the leg into (out of) our
            # airport: a tag flight. BZ131 BGY -> TLV (board), BBG131 LIRF-LLBG, landed at Rome; BZ703 AMS ->
            # TLV, BBG703 LGAV-LLBG, landed at Athens: two DIVERSIONs each (20 Oct 2026)
            stops = [parts[0] if kind == "ARR" else parts[-1]]
        for icao in stops:
            try:
                pos = self.standing.airport(icao)
            except requests.RequestException:
                pos = None
            if pos and haversine_nm(s.lat, s.lon, *pos) <= DIVERTED_NM:
                return icao
        if len(parts) > 2 and stops and self.on_the_way(s, far):  # (listed: not a tag the board implies)
            # a route with stops: wherever it stops on the way. KLM462 LLBG-LCLK-EHAM landed at Bucharest (KLM's
            # stop since KL463 of 24 Oct; the crowd-sourced route keeps the old one), a DIVERSION (26 Oct 2026)
            return self.field_name(s)
        return self.board_stop(t, s, kind)

    def tag_stop_ahead(self, t: Track, s: Sample) -> str | None:
        """A board arrival whose route data's leg into our airport starts elsewhere than the board's origin (a tag
        flight, as in `planned_stop`), heading for that stop (within TAG_STOP_TOL deg): IZ902 VAR -> TLV (board), AIZ902
        LBSF-LLBG, left Varna westbound for Sofia: OFF_COURSE "121 deg away from TLV, 781 nm out" (6 Nov 2026)."""
        route = self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None
        parts = route.split("-") if route else []
        if not (t.sched and t.sched.direction == "ARR" and len(parts) == 2 and parts[-1] == self.args.icao
                and self.standing and s.track is not None):
            return None
        far = self.other_end(t, "ARR")
        if not far or far[0] == parts[0]:
            return None
        try:
            pos = self.standing.airport(parts[0])
        except requests.RequestException:
            return None
        return parts[0] if pos and heading_diff(s.track, bearing(s.lat, s.lon, *pos)) <= TAG_STOP_TOL else None

    def on_the_way(self, s: Sample, far: tuple) -> bool:
        """`s` on the way between our airport and `far` (ICAO, lat, lon): at most TAG_DETOUR longer than flying straight."""
        home = (self.args.lat, self.args.lon)
        straight = haversine_nm(far[1], far[2], *home)
        return bool(straight) and (haversine_nm(far[1], far[2], s.lat, s.lon)
                                   + haversine_nm(s.lat, s.lon, *home)) <= TAG_DETOUR * straight

    def field_name(self, s: Sample) -> str:
        """The airport at `s`: the standing data's nearest (a local checkout), else the region's list, else its position."""
        field = self.standing.airfield_near(s.lat, s.lon) if self.standing else None
        apt, ad = field if field and field[1] <= LANDING_AIRPORT_NM else nearest_airport(s.lat, s.lon)
        return apt if ad <= LANDING_AIRPORT_NM else f"{s.lat:.4f},{s.lon:.4f}"

    def early_stop(self, t: Track, s: Sample) -> str | None:
        """An arrival on the ground on its way, early enough to fly on and still land by its board time: a stop
        the board and route data do not name (IB1873 MAD -> TLV on the ground at Athens 01:41, landed at TLV 04:16,
        due 04:30; 26 Oct 2026). Waits in `Track.stop_wait` until the board time itself (check_stops): the flight on at
        STOP_KT + STOP_TURN_S was too tight a deadline, IB1873 at Athens on 1-3 Nov 2026 left after it and landed early."""
        orig = self.other_end(t, "ARR")
        if not (self.stop_in_time(t, s) or self.stop_in_time(t, s, flight_on=False) and not self.hot(t)
                and not self.in_emergency(t) and orig and haversine_nm(s.lat, s.lon, orig[1], orig[2]) > DIVERTED_NM):
            return None  # (or, not hot, no emergency, not back at its origin, before its board time at all: IB1873 landed
            #             at Athens 17 min after "in time" at STOP_KT and was a DIVERSION on Telegram, 19 Nov 2026; it
            #             waits now, judged at the board time all the same)
        t.stop_wait = (t.sched.ts, self.field_name(s), s.lat, s.lon, s.t)
        return t.stop_wait[1]

    def stop_in_time(self, t: Track, s: Sample, flight_on: bool = True) -> bool:
        """A board arrival at `s`, on its way, early enough to stop here and still land by its board time (`flight_on`:
        the flight on at STOP_KT + STOP_TURN_S; else only before the board time itself)."""
        far = self.other_end(t, "ARR")
        need = self.dist(s) / STOP_KT * 3600 + STOP_TURN_S if flight_on else 0
        return bool(far and t.sched and t.sched.direction == "ARR" and t.sched.ts and self.on_the_way(s, far)
                    and s.t <= t.sched.ts - need)

    def approaching_stop(self, t: Track, s: Sample) -> str | None:
        """The airfield an arrival is low near, on its way and in time for a stop there (`stop_in_time`): IB1873 MAD ->
        TLV on its approach to Athens, 15 nm out at 5,275 ft heading 337 deg, was OFF_COURSE "637 nm out and opening",
        7 min before it landed for its nightly stop (3 Nov 2026). Needs the local checkout's airports."""
        back = t.sample_ago(120)
        descending = (s.vrate or 0) <= -500 or bool(back and (back.alt or 0) >= (s.alt or 0) + 1000)
        if ((s.alt or 0) >= (STOP_DESCENT_ALT if descending else STOP_APPROACH_ALT) or not self.standing
                or not self.stop_in_time(t, s)):
            return None  # higher while coming down (STOP_DESCENT_ALT): IB1873 turned 114 -> 31 -> 243 deg onto Athens's
            #              arrival at 16,025 ft ~50 nm out and was a course reversal and OFF_COURSE on Telegram (14 Nov 2026)
        field = self.standing.airfield_near(s.lat, s.lon)
        return field[0] if field and field[1] <= STOP_APPROACH_NM else None

    def board_stop(self, t: Track, s: Sample, kind: str) -> str | None:
        """The board's tag stop (`Schedule.tag_stops`) within DIVERTED_NM, on the way: at most TAG_DETOUR
        longer than flying straight in (Bucharest adds 2% to Amsterdam - TLV)."""
        if kind != "ARR" or not (t.sched and t.sched.direction == "ARR" and t.sched.stop) or not self.standing:
            return None
        try:
            stop, org = self.standing.airport_by_iata(t.sched.stop), self.standing.airport_by_iata(t.sched.other)
        except requests.RequestException:
            return None
        if not stop or not org or haversine_nm(s.lat, s.lon, stop[1], stop[2]) > DIVERTED_NM:
            return None
        home = (self.args.lat, self.args.lon)
        straight = haversine_nm(org[1], org[2], *home)
        via = haversine_nm(org[1], org[2], stop[1], stop[2]) + haversine_nm(stop[1], stop[2], *home)
        return stop[0] if straight and via <= TAG_DETOUR * straight else None

    def leg_over(self, t: Track, s: Sample, extra: float = LEG_OVER_S) -> bool:
        """A board departure whose leg should have landed by `s` (its board time, the flight to the board's destination
        at STOP_KT, LEG_OVER_S more): heard now far away, it flies another leg on the callsign. W46404 (9H-WBY, TLV ->
        MXP due 19:18 IST, ~3 h) was first found at 22:55 near Rome, then climbing out heading NE: TURNING_BACK
        "1,209 nm out and closing" (30 Oct 2026). Earlier, a diversion that landed unseen (OS82 at Sofia, 18 Oct) still
        counts as ours."""
        if not (t.sched and t.sched.direction == "DEP" and t.sched.ts):
            return False
        far = self.other_end(t, "DEP")
        return bool(far) and s.t > t.sched.ts + haversine_nm(self.args.lat, self.args.lon, far[1], far[2]) / STOP_KT * 3600 + extra

    def heard_heading_home(self, t: Track, s: Sample, ac: dict) -> bool:
        """First heard flying toward our airport (within --turn-back) once its whole board leg could have been flown at
        STOP_KT, no emergency: another leg. W46404 (9H-WAV, TLV -> MXP due 19:03 IST, 1,461 nm) first found at 22:56
        at FL350 over the Adriatic heading 62 deg, 6 min before leg_over: TURNING_BACK "1,130 nm out and closing" (11
        Nov 2026)."""
        return (not s.on_ground and s.track is not None and not self.in_emergency(t) and self.leg_over(t, s, 0)
                and str(ac.get("squawk") or "") not in EMERGENCY_SQUAWKS
                and heading_diff(s.track, bearing(s.lat, s.lon, self.args.lat, self.args.lon)) <= self.args.turn_back)

    def diversion(self, t: Track, kind: str, msg: str, landed: bool = True) -> bool:
        """A DIVERSION, worded as a plain fact when nothing else was wrong with the flight (`landing_words`)."""
        if (kind == "DEP" and not t.sched and (t.callsign or "")[:3] in CARGO_AIRLINES and not self.hot(t)
                and not self.in_emergency(t)):
            # (route data only, and wrong for these operators again and again: 4 of 7 Telegram messages on 21 Nov 2026)
            log.info("[DIVERSION, not sent: a cargo departure off the board, route data only] %s %s", t.label(), msg)
            return False
        words, before = self.landing_words(t, kind, landed), t.elsewhere_at
        t.elsewhere_at = t.last.t if words else before
        sent = self.alert(t, "DIVERSION", msg, fields={"landing": words} if words else None)
        if not sent:
            t.elsewhere_at = before
        return sent

    def landing_words(self, t: Track, kind: str, landed: bool) -> dict | None:
        """{landed, at, listed, nm} when the flight landed away from where it is listed and nothing shows trouble: no alert in
        this leg but those of NOT_TROUBLE, no emergency, not flown FLEW_BACK_NM back toward where it came from. The owner (4
        Nov 2026): "Landed at Vienna; listed for Larnaca" is what we know; 17 of the 27 DIVERSIONs sent since 18 Oct were stops
        on a callsign flying on, and "Diversion" claims more than the data says. The kind stays DIVERSION (cooldown, threads,
        follow-up, files). A turn too routine to alert, or a smaller way back, leaves these words."""
        s = t.last
        since = max(t.left_at, s.t - MAP_ALERTS_S)
        if (self.in_emergency(t) or (t.status_at and s.t - t.status_at <= STATUS_NOTE_S)
                or any(k.split(":")[0] not in NOT_TROUBLE and at >= since for k, (at, _) in t.alerted.items())):
            return None
        far = self.other_end(t, kind)
        if kind == "DEP":
            if t.max_dist - self.dist(s) > FLEW_BACK_NM:
                return None
            listed, nm = self.city(far[0]) if far else None, haversine_nm(s.lat, s.lon, far[1], far[2]) if far else None
        else:
            if not far or t.orig_max - haversine_nm(s.lat, s.lon, far[1], far[2]) > FLEW_BACK_NM:
                return None
            listed, nm = self.city(self.args.icao, self.args.airport), None
        if not listed:
            return None
        at = None
        field = self.standing.airfield_near(s.lat, s.lon) if self.standing else None
        if field and not landed and not (field[1] <= SILENT_AT_NM and (s.alt or 0) <= self.standing.elev.get(field[0], 0)
                                         + SILENT_AT_FT):
            field = None  # (only coming down: the nearest of ~35,000 may be an airstrip it is passing over)
        if field and field[1] <= LANDING_AIRPORT_NM:
            try:
                self.standing.airport(field[0])  # (its file, for the city: a local checkout, as `field` says, so no request)
            except requests.RequestException:
                pass
            at = self.city(field[0])
        else:
            apt, ad = nearest_airport(s.lat, s.lon, exclude=(self.args.airport,))
            at = apt if ad <= (LANDING_AIRPORT_NM if landed else 30) else None
        return {"landed": landed, "at": at, "listed": listed, "nm": nm}

    def city(self, icao: str, default: str = "") -> str:
        """An airport's city (a file already loaded), else `default` or the code."""
        info = self.standing.airport_info(icao) if self.standing else None
        return (info[1] or info[0]) if info and (info[1] or info[0]) else (default or icao)

    def beyond_leg(self, t: Track, s: Sample, dest: tuple) -> bool:
        """A departure on the ground more than AWAY_CLIMB_NM from its destination, after that leg should have ended (its
        board time or take-off, the flight at STOP_KT, LEG_OVER_S more), with no alert to explain it: another leg. BBG112 TLV
        -> LCA (185 nm) on the ground at Vienna 5 h after take-off, 1,099 nm from Larnaca (4 Nov 2026). A diversion lands
        on the way (LY353 TLV -> MUC at Athens), or near the destination it could not reach (BZ272 at Prague, 138 nm from Berlin)."""
        start = t.sched.ts if t.sched and t.sched.direction == "DEP" and t.sched.ts else t.left_at
        if not start or self.hot(t) or self.in_emergency(t) or haversine_nm(s.lat, s.lon, dest[1], dest[2]) <= AWAY_CLIMB_NM:
            return False
        return s.t > start + haversine_nm(self.args.lat, self.args.lon, dest[1], dest[2]) / STOP_KT * 3600 + LEG_OVER_S

    def near_destination(self, t: Track, s: Sample, nm: float) -> str | None:
        """The flight's own destination when within `nm` of it: our airport for an arrival (board, route data), a
        departure's destination, or the end of its route it is learned to fly toward."""
        a = self.args
        if self.arriving(t) and not t.rose_home:
            return a.airport if self.dist(s) <= nm else None
        dest = self.destination(t)
        if not dest and t.route_dir:
            ends = self.route_ends(t)
            dest = (ends[-1] if t.route_dir > 0 else ends[0]) if len(ends) == 2 else None
        return dest[0] if dest and haversine_nm(s.lat, s.lon, dest[1], dest[2]) <= nm else None

    def own_airport_near(self, t: Track, s: Sample, nm: float) -> str | None:
        """Its own origin or destination (board, route data) within `nm`, not our airport (the region's airports have
        their own radius there)."""
        ends = [e for e in (self.other_end(t, "ARR"), self.other_end(t, "DEP")) if e] + self.route_ends(t)
        return next((e[0] for e in ends if e[0] != self.args.icao and haversine_nm(s.lat, s.lon, e[1], e[2]) <= nm), None)

    def check_destination(self, t: Track, kind: str, d: float) -> None:
        """Long before landing: an arrival flying away from the airport, or a departure flying back.

        The deviation must hold over --course-hold seconds while the distance opens (arrival) or
        closes (departure); route bends on the way (e.g. via Saudi Arabia and Jordan) stay below it."""
        a, s = self.args, t.last
        if not self.hot(t) and (t.pending_turn or t.circling()):
            return  # a turn not yet known to be a reversal, or a holding pattern / orbit (BBG251)
        if kind not in ("ARR", "DEP"):
            return self.check_route_course(t)
        if s.on_ground or s.track is None or (s.alt or 0) < 5000 or d < a.off_course_min_dist:
            return
        far = self.other_end(t, kind)
        if far and haversine_nm(s.lat, s.lon, far[1], far[2]) < a.off_course_min_dist:
            return  # climbing out of an arrival's origin, on approach to a departure's destination (AeroSignals
            #         squawk replay: TO4755 out of Barcelona "heading away from ORY", AA2045 near SFO "back to PHL")
        if (kind == "ARR" and far and t.orig_first > a.off_course_min_dist and self.positioning(t, far)
                and (heading_diff(s.track, bearing(s.lat, s.lon, far[1], far[2])) <= 30
                     or t.takeoff and s.t - t.takeoff <= CLIMB_OUT_S)):
            # (or still in its departure routing: ISR178, 6H178 TIV -> TLV, climbing out of Budapest heading 290 deg
            #  with Tivat to the south-west, "1,174 nm out and opening"; ISR174 out of Rome - 22 Oct 2026)
            return  # never seen leaving its origin nor farther from it than when first heard, flying to it: getting
            #         there (ISR152 Madrid -> Malaga before 6H152 AGP -> TLV, "heading 210 deg, 119 deg away from
            #         TLV", 20 Oct 2026). FZ1073 turning back to Dubai had flown away from it for hours: alerted
        old = t.sample_ago(a.course_hold)
        if not old or old.t < t.leg_start:
            return
        window = [x for x in t.samples if x.t >= old.t and x.track is not None]
        if len(window) < 3:
            return
        devs = [heading_diff(x.track, bearing(x.lat, x.lon, a.lat, a.lon)) for x in window]
        was = haversine_nm(a.lat, a.lon, old.lat, old.lon)
        if kind == "ARR" and min(devs) >= a.off_course and d > was + 3:
            field = self.approaching_stop(t, s) if not self.hot(t) else None
            if field:
                self.note(t, "route", f"low near {field} on its way, in time for a stop there: not off course", every=1800)
                return
            stop = self.tag_stop_ahead(t, s) if not (self.hot(t) or self.in_emergency(t)) else None
            if stop:
                self.note(t, "route", f"flying to {stop}, the route data's origin of its leg into "
                          f"{a.airport} (a stop): not off course", every=1800)
                return
            self.alert(t, "OFF_COURSE", f"{a.airport} arrival heading {s.track:.0f} deg, "
                       f"{devs[-1]:.0f} deg away from {a.airport} for {s.t - old.t:.0f}s, "
                       f"{d:.0f} nm out and opening ({was:.0f} -> {d:.0f} nm)")
        elif kind == "DEP" and max(devs) <= a.turn_back and d < was - 5:
            if (far and not self.in_emergency(t) and haversine_nm(s.lat, s.lon, far[1], far[2]) <= NEAR_DEST_NM
                    and d >= NEAR_DEST_SHARE * haversine_nm(a.lat, a.lon, far[1], far[2])):
                # nearly there: a hold or its arrival routing (ENT369 holding 67 nm E of Katowice, 12 Nov 2026); a flight
                # in trouble this near its destination lands there or nearby, a DIVERSION if elsewhere
                self.note(t, "route", f"{haversine_nm(s.lat, s.lon, far[1], far[2]):.0f} nm from its destination "
                          f"{far[0]}, heading {s.track:.0f} deg: not turning back", every=1800)
                return
            self.alert(t, "TURNING_BACK", f"{a.airport} departure heading back to {a.airport} "
                       f"(track {s.track:.0f} deg) for {s.t - old.t:.0f}s, {d:.0f} nm out and "
                       f"closing ({was:.0f} -> {d:.0f} nm)")

    def check_route_course(self, t: Track) -> None:
        """Any flight with a known route flying away from its destination, long before landing.

        Crowd-sourced routes are sometimes stored the wrong way round (a return leg under the
        outbound callsign), so the direction is first learned from the flight itself: closing on
        the listed destination confirms it, closing on the listed origin swaps the two."""
        a, s = self.args, t.last
        if s.on_ground or s.track is None or (s.alt or 0) < 10000:
            return
        ends = self.route_ends(t)
        if len(ends) < 2:
            return
        old = t.sample_ago(a.course_hold)
        if not old or old.t < t.leg_start:
            return
        (o, olat, olon), (dst, dlat, dlon) = ends[0], ends[-1]
        d_dest, d_orig = haversine_nm(s.lat, s.lon, dlat, dlon), haversine_nm(s.lat, s.lon, olat, olon)
        was_dest, was_orig = haversine_nm(old.lat, old.lon, dlat, dlon), haversine_nm(old.lat, old.lon, olat, olon)
        if not t.route_dir:
            # learned away from both ends (departure loops and approaches mislead) while heading
            # roughly toward the end it is closing on
            if min(d_dest, d_orig) < a.off_course_min_dist:
                return
            if (t.amm_dep and s.t - t.amm_dep <= CLIMB_OUT_S
                    or t.region_dep and s.t - t.region_dep[0] <= CLIMB_OUT_S
                    or t.takeoff_pos and haversine_nm(s.lat, s.lon, *t.takeoff_pos) < a.off_course_min_dist):
                # (out of any of the region's airports too: QTR9L, listed LSZH-OTHH, is Beirut - Doha; it climbed out
                # of Beirut westbound, learned "bound for LSZH" and OFF_COURSE "164 deg away" twice on Telegram, 12 Nov)
                # nor in the departure routing out of an airport that is not one of its ends (a stop): QTR79G, listed
                # EGLL-OTHH, left Amman westbound, learned "bound for EGLL" climbing through FL110, then turned SE for
                # Doha - OFF_COURSE "148 deg away from it" twice on Telegram (8 Nov 2026)
                return
            if (d_dest < was_dest - 5 and d_orig > was_orig
                    and heading_diff(s.track, bearing(s.lat, s.lon, dlat, dlon)) <= 60):
                t.route_dir = 1
            elif (d_orig < was_orig - 5 and d_dest > was_dest
                    and heading_diff(s.track, bearing(s.lat, s.lon, olat, olon)) <= 60):
                stop = self.nearer_stop(t, s, d_orig)
                if stop:
                    # backwards only on the leg it flies: LH8290 (EDDF-LLBG-HECA) left TLV westbound for Cairo and learned
                    # "bound for EDDF", OFF_COURSE 171 nm W of TLV; UAE110 (LMML-LCLK-OMDB) Larnaca -> Dubai learned "bound
                    # for LMML", 3 OFF_COURSE (22, 25 Nov 2026)
                    self.note(t, "route_dir", f"closing on {o}, the origin of its route ({self.routes[t.callsign][1]}), "
                              f"but {stop} listed on the way is nearer: direction not learned", every=1800)
                    return
                t.route_dir = -1
            if t.route_dir:  # (so a wrong direction can be judged from the log)
                log.info("%s learned its route %s %s at %s ft %.4f,%.4f heading %.0f deg: bound for %s", t.label(),
                         self.routes[t.callsign][1], "as listed" if t.route_dir > 0 else "backwards", s.alt, s.lat, s.lon,
                         s.track, dst if t.route_dir > 0 else o)
            return
        if t.route_dir < 0:
            (o, olat, olon), (dst, dlat, dlon) = (dst, dlat, dlon), (o, olat, olon)
            d_dest, was_dest = d_orig, was_orig
        if d_dest < a.off_course_min_dist:
            return
        window = [x for x in t.samples if x.t >= old.t and x.track is not None]
        if len(window) < 3:
            return
        devs = [heading_diff(x.track, bearing(x.lat, x.lon, dlat, dlon)) for x in window]
        if min(devs) >= a.off_course and d_dest > was_dest + 3:
            apt = self.descending_toward(t)
            if apt:  # THY6264 "LTBA-WSSS" was Istanbul - Amman that night (14 Oct 2026)
                self.note(t, "route", f"leaves its listed route ({self.routes[t.callsign][1]}) descending toward "
                          f"{apt} - taken as landing there, the route data is not always right", every=1800)
                return
            apt = None if self.hot(t) or self.in_emergency(t) else self.route_stop_here(t, s, (olat, olon), (dst, dlat, dlon))
            if apt:
                self.note(t, "route", f"leaves its listed route ({self.routes[t.callsign][1]}) at {apt}, on its way: "
                          f"a stop, not alerted", every=1800)
                return
            if (self.classify(t)[0] == "OVR"
                    and haversine_nm(s.lat, s.lon, olat, olon) > haversine_nm(old.lat, old.lon, olat, olon) + 3
                    and min(heading_diff(x.track, bearing(x.lat, x.lon, olat, olon)) for x in window) > 90):
                # an over-flight flying away from both ends: the route is not this flight's. RJA6501 (E290, OJAQ-LOWL,
                # learned "bound for OJAQ") flew SE into Saudi Arabia at FL350, 29 Oct 2026 - a charter on a stale route.
                # A turn back heads for the origin (FZ1073), and our own flights are never OVR.
                self.note(t, "route", f"flies away from both ends of its listed route ({self.routes[t.callsign][1]}) - "
                          f"another flight on that callsign, not alerted", every=1800)
                return
            if self.classify(t)[0] == "OVR" and not (self.hot(t) or self.in_emergency(t)):
                apt = self.heading_for_region(t, [(olat, olon), (dlat, dlon)])
                if apt:  # an over-flight pointing at another of the region's airports, before its descent there would
                    #      begin: wait for it. BAW4TH (A20N, listed EGLL-HECA) came down over Sinai, turned NE at Aqaba at
                    #      FL370 and landed at Amman (BA's London - Amman), OFF_COURSE "104 deg away" 135 nm out, 2 min
                    #      before its descent (9 Nov 2026)
                    self.note(t, "route", f"leaves its listed route ({self.routes[t.callsign][1]}) heading for {apt}, "
                              f"not yet descending - waiting for its descent", every=1800)
                    return
            self.alert(t, "OFF_COURSE", f"bound for {dst} (route {self.routes[t.callsign][1]}) but heading "
                       f"{s.track:.0f} deg, {devs[-1]:.0f} deg away from it for {s.t - old.t:.0f}s, "
                       f"{d_dest:.0f} nm out and opening ({was_dest:.0f} -> {d_dest:.0f} nm)")

    def nearer_stop(self, t: Track, s: Sample, nm: float) -> str | None:
        """A stop listed in the flight's route (between its ends) nearer to `s` than `nm`, else None."""
        route = (self.routes.get(t.callsign, (0, None))[1] or "").split("-")
        for icao in route[1:-1]:
            try:
                pos = self.standing.airport(icao) if self.standing else None
            except requests.RequestException:
                pos = None
            if pos and haversine_nm(s.lat, s.lon, *pos) < nm:
                return icao
        return None

    def route_stop_here(self, t: Track, s: Sample, orig: tuple, far: tuple) -> str | None:
        """A stop on the way between a route's ends (`orig` lat, lon; `far` ICAO, lat, lon, in its learned direction):
        - coming down (rate <= -500 ft/min or 1,000 ft lost in 2 min) below FL250 within the routine-turn radius of a
          regional airport on the way (TAG_DETOUR): QTR79R, listed EGLL-OTHH, flies Doha -> Amman; on its downwind 30 nm
          SE of Amman at FL216 it was OFF_COURSE "bound for EGLL ... 108 deg away", hot, and its turn onto final a
          course reversal (17 Nov 2026);
        - heading (within TAG_STOP_TOL) for a stop the route lists, nearer than its far end: UAE17K (B77W, OMDB-LCLK-LMML)
          at FL320 105 nm S of Larnaca heading for it, OFF_COURSE "bound for LMML ... 121 deg away" (18 Nov 2026)."""
        back = t.sample_ago(120)
        descending = (s.vrate or 0) <= -500 or bool(back and (back.alt or 0) >= (s.alt or 0) + 1000)
        if descending and (s.alt or 0) < 25000:
            apt, ad = nearest_airport(s.lat, s.lon)
            if ad <= self.args.terminal_radius + 5:
                lat, lon = REGION_AIRPORTS[apt][:2]
                straight = haversine_nm(*orig, far[1], far[2])
                if straight and (haversine_nm(*orig, lat, lon) + haversine_nm(lat, lon, far[1], far[2])
                                 <= TAG_DETOUR * straight):
                    return apt
        route = self.routes.get(t.callsign, (0, None))[1] if t.callsign != t.flown_cs else None
        parts = route.split("-") if route else []
        if len(parts) < 3 or s.track is None or not self.standing:
            return None
        d_far = haversine_nm(s.lat, s.lon, far[1], far[2])
        for icao in parts[1:-1]:
            try:
                pos = self.standing.airport(icao)
            except requests.RequestException:
                pos = None
            if (pos and haversine_nm(s.lat, s.lon, *pos) < d_far
                    and heading_diff(s.track, bearing(s.lat, s.lon, *pos)) <= TAG_STOP_TOL):
                return icao
        return None

    def turned_to_destination(self, t: Track) -> str | None:
        """ICAO of the route's destination when the flight now points at it (--toward-dest-tol): a
        route's turn, not a reversal. Not after the flight was seen flying the route backwards."""
        ends, s = self.route_ends(t), t.last
        if len(ends) < 2 and t.sched and t.sched.direction == "DEP":
            # the board's destination when the route data has none for the callsign: LY91 TLV -> NRT flew as
            # ELY091 (listed as ELY91) and its turn onto Narita's arrival, 58 nm N at FL155, went out (29 Oct 2026)
            far = self.other_end(t, "DEP")
            ends = [far] * 2 if far else []
        elif len(ends) < 2 and t.sched and t.sched.direction == "ARR":
            # our own airport for a board arrival with no route data: IZ690 HAN -> TLV out of Hanoi, 30 -> 316 deg at
            # FL180, 60 nm out with TLV at 296 (1 Nov 2026)
            ends = [(self.args.icao, self.args.lat, self.args.lon)] * 2
        if len(ends) < 2 or t.route_dir < 0:
            return None
        icao, lat, lon = ends[-1]
        if (haversine_nm(s.lat, s.lon, lat, lon) > 20
                and heading_diff(s.track, bearing(s.lat, s.lon, lat, lon)) <= self.args.toward_dest_tol):
            return icao
        return None

    def turned_nearer_destination(self, t: Track, was: float) -> str | None:
        """The board's destination of a departure whose reversal took it from well off that bearing to near it, though
        not within --toward-dest-tol. EY608 TLV -> AUH at FL277 over Jordan, 180 -> 78 deg with Abu Dhabi at 109, then
        116 and on to land there: on Telegram (3 Nov 2026). A turn back only moves away from the destination."""
        s = t.last
        far = self.other_end(t, "DEP") if t.sched and t.sched.direction == "DEP" else None
        if not far or haversine_nm(s.lat, s.lon, far[1], far[2]) <= 20:
            return None
        to = bearing(s.lat, s.lon, far[1], far[2])
        now = heading_diff(s.track, to)
        return far[0] if now <= DEST_TURN_TOL and heading_diff(was, to) - now >= DEST_TURN_GAIN else None

    def descending_toward(self, t: Track) -> str | None:
        """A regional airport <= 150 nm ahead (within --toward-dest-tol) of a flight descending
        (<= -500 ft/min) below FL300: where it is landing, whatever its listed route says."""
        s = t.last
        if (s.vrate or 0) > -500 or (s.alt or 0) >= 30000 or s.track is None:
            return None
        for code, (lat, lon, _) in REGION_AIRPORTS.items():
            if (10 < haversine_nm(s.lat, s.lon, lat, lon) <= 150
                    and heading_diff(s.track, bearing(s.lat, s.lon, lat, lon)) <= self.args.toward_dest_tol):
                return code
        return None

    def heading_for_region(self, t: Track, ends: list) -> str | None:
        """A non-Israeli airport of the region ahead (within --toward-dest-tol), not within 30 nm of one of the route's
        `ends` [(lat, lon)], too far for the flight to have begun its descent there (3 nm a 1,000 ft + 10) and <= 200 nm:
        wait for that descent (descending_toward), as level flight on past it is a turn back after all."""
        s = t.last
        if s.track is None:
            return None
        far = 3 * (s.alt or 0) / 1000 + 10
        for code, (lat, lon, israeli) in REGION_AIRPORTS.items():
            if (not israeli and all(haversine_nm(lat, lon, *e) > 30 for e in ends)
                    and far < haversine_nm(s.lat, s.lon, lat, lon) <= 200
                    and heading_diff(s.track, bearing(s.lat, s.lon, lat, lon)) <= self.args.toward_dest_tol):
                return code
        return None

    def toward_own_airport(self, t: Track) -> str | None:
        """ICAO of the route's origin/destination the flight is pointing at, if any."""
        s = t.last
        for icao, lat, lon in self.route_ends(t):
            if (haversine_nm(s.lat, s.lon, lat, lon) > 20
                    and heading_diff(s.track, bearing(s.lat, s.lon, lat, lon)) <= self.args.toward_dest_tol):
                return icao
        return None

    def arrival_guess(self, t: Track) -> bool:
        """Looks like an Israeli-airport arrival the board/route DB did not identify."""
        s = t.last
        apt, ad = nearest_airport(s.lat, s.lon, israeli=True)
        alat, alon, _ = REGION_AIRPORTS[apt]
        return (ad < 150 and heading_diff(s.track, bearing(s.lat, s.lon, alat, alon)) <= 20
                and ((s.vrate or 0) <= -300 or (s.alt or 0) < 20000))

    def amman_traffic(self, t: Track) -> str:
        """Amman's own traffic over Israel, else "". Royal Jordanian crosses Israel between Amman and
        the west every day (5 TOWARD_ISRAEL alerts in each of the runs of 10-11 and 11-12 Oct 2026).
        Not alerted: inbound from the west and pointing at Amman; on approach to it from the east
        (near, low or descending); climbing out of it in the last 20 min. Still alerted: coming
        from the east and flying on past Amman, and a departure that turns down toward Israel."""
        s = t.last
        alat, alon, _ = REGION_AIRPORTS["AMM"]
        d = haversine_nm(s.lat, s.lon, alat, alon)
        if t.amm_dep and s.t - t.amm_dep <= 1200 and (s.vrate or 0) > -500:
            return "climbing out of Amman"
        if d < 15 or heading_diff(s.track, bearing(s.lat, s.lon, alat, alon)) > self.args.toward_dest_tol:
            return ""
        if s.lon < 35.6 and d <= 150:  # over or west of Israel
            return "inbound to Amman from the west"
        if d <= 60 and ((s.vrate or 0) < -300 or (s.alt or 0) < 15000):
            return "on approach to Amman"
        return ""

    def around_amman(self, t: Track) -> str:
        """Flying around Amman with no route (training, circuits, air work), else "": RJA017 (A321 JY-AYV,
        18 Oct 2026) took off from Amman and was still within 15 nm of it 2 h 15 min later, circling at 4,300 ft;
        a turn at 13,300 ft pointed it at Israel 12 min away (TOWARD_ISRAEL) and its circling was HOLDING. Its
        turns toward Israel are not alerted; about to enter Israeli airspace still is."""
        s = t.last
        if (not t.amm_near or s.t - t.amm_near < AMM_LOCAL_S or (s.alt or 0) >= 15000 or t.sched
                or self.routes.get(t.callsign, (0, None))[1]):
            return ""
        return f"flying around Amman for {(s.t - t.amm_near) / 60:.0f} min with no route (training?)"

    def check_protected(self, t: Track, kind: str, route: str | None) -> None:
        """A flight not bound for Israel turning toward it, or about to enter its airspace."""
        a, s = self.args, t.last
        if (not self.protect or s.on_ground or (s.alt or 0) < a.toward_min_alt or not s.gs
                or s.gs < 150 or s.track is None):
            return
        if t.military:
            return  # tankers, transports, patrols over Israel are routine (29 of 33 alerts, 6 Oct 2026)
        if (kind in CONFIRMED or t.sched or t.israeli or t.reg.upper().startswith("4X")
                or t.callsign[:3] in ISRAELI_AIRLINES
                or (route and ISRAELI_CODES & set(route.split("-")))
                or (s.alt < 15000 and nearest_airport(s.lat, s.lon, israeli=True)[1] < 60)):
            return  # Israel traffic (incl. low near an Israeli airport: just left / about to land)
        eta = minutes_to(ISRAEL, s.lat, s.lon, s.track, s.gs, a.toward_eta, over_israel)
        if eta is None:
            return
        apt, ad = nearest_airport(s.lat, s.lon, israeli=False)
        if ad < 40 and (s.vrate or 0) < -300:
            return  # descending into its own (non-Israeli) airport
        if ad < 15 and s.alt < 10000:
            return  # manoeuvring in a (non-Israeli) airport's terminal area: DNA541 (route unknown), 14 Oct 2026,
            #         level at 8,925 ft turning onto its approach 11 nm from Damascus, landed 3 min later
        if self.amman_traffic(t):
            return
        local = self.around_amman(t)
        if self.toward_own_airport(t):
            return  # pointing at its own destination (or origin) beyond Israel
        prev = t.samples[-2] if len(t.samples) > 1 else None
        if (not prev or prev.track is None
                or minutes_to(ISRAEL, prev.lat, prev.lon, prev.track, prev.gs or s.gs, a.toward_eta,
                              over_israel) is None):
            return  # must point there on two samples in a row
        old = t.sample_ago(240)
        turned = (old is not None and old.track is not None
                  and heading_diff(s.track, old.track) >= a.toward_turn
                  and minutes_to(ISRAEL, old.lat, old.lon, old.track, old.gs or s.gs, 30, over_israel) is None)
        what = f"not bound for Israel ({kind}{' ' + route if route else ''})"
        if turned and local:
            self.note(t, "around-amman", f"turned toward Israeli airspace, {local} - not alerted")
            return
        if turned and not self.zones.expected(s.lat, s.lon, s.track):
            msg = (f"{what} - turned {old.track:.0f} -> {s.track:.0f} deg toward Israeli airspace, "
                   f"~{eta:.0f} min away, at {s.alt} ft")
        elif eta <= 3 and kind != "OVR" and not self.arrival_guess(t):
            msg = (f"{what} - {'over' if eta == 0 else 'about to enter'} Israeli airspace"
                   f"{'' if eta == 0 else f' in ~{eta:.0f} min'}, track {s.track:.0f} deg at {s.alt} ft")
        else:
            return
        self.alert(t, "TOWARD_ISRAEL", msg)

    def check_lost(self, now: float) -> None:
        a = self.args
        by_feed: dict[str, list[float]] = {}
        for pt, pf in self.ok_polls:
            by_feed.setdefault(pf, []).append(pt)
        every = sorted(pt for pt, pf in self.ok_polls if pf != FEEDER)  # (the feeder: inside the circle only)
        for t in self.tracks.values():
            s = t.last
            if t.lost or not s or s.on_ground or len(t.samples) < 3:
                continue
            # Its silence counts only if we saw it begin: an answered poll soon after its last report. After
            # our own outage (the API refusing or not answering; 18 Oct 2026, 13:48-15:30 IDT) whatever was
            # last heard before it may have landed or flown on meanwhile: 6 false LOST_CONTACTs "silent
            # 6182s" when polls came back. (Formerly no check at all after any poll more than 45 s after
            # the previous one, so while the API refused half our polls losses waited for two in a row.)
            # inside the circle: a poll of the feed that last heard it (the other feed's coverage differs;
            # none since it was heard = not judged yet). Outside: its follow requests (last_query, below).
            inside = self.dist(s) <= a.radius - a.edge_margin
            polls = by_feed.get(t.feed, every) if inside else every
            i = bisect.bisect_right(polls, t.last_msg)
            if inside and i == len(polls):
                continue
            seen = polls[i] if i < len(polls) else now
            if seen - t.last_msg > BLIND_S:
                t.lost, t.lost_alerted = True, False
                log.info("%s last heard %s, before our own outage (next answered poll %s) - its fate unknown, "
                         "not alerted", t.label(), time.strftime("%H:%M:%S", time.gmtime(t.last_msg)),
                         time.strftime("%H:%M:%S", time.gmtime(seen)))
                continue
            d = self.dist(s)
            remote = d > a.radius - a.edge_margin
            # Silence only counts up to the last time someone actually answered for this aircraft:
            # the local poll (this cycle) inside the circle, the last follow request outside it.
            # A throttled or failed follow therefore never turns into a false LOST_CONTACT.
            silent = (t.last_query if remote else now) - t.last_msg
            kind = self.classify(t)[0]
            apt, ad = nearest_airport(s.lat, s.lon, exclude=(a.airport,))
            plunging = self.plunging(t)
            if (t.feed == FEEDER and silent >= a.lost_after and t.last_msg - t.agg_heard > FEEDER_ONLY_S
                    and not plunging and not self.hot(t)):
                # heard lately by the private feeder alone (low near TLV, or far): its silence is that one
                # antenna's horizon, as an unfollowed aircraft leaving the circle is the aggregators'
                t.lost, t.lost_alerted = True, False
                log.info("%s silent %.0fs, last heard by the private feeder alone (%s) - its horizon, not alerted",
                         t.label(), silent, f"an aggregator {t.last_msg - t.agg_heard:.0f}s before"
                         if t.agg_heard else "never by an aggregator")
                continue
            if (s.alt or 0) < a.lost_min_alt and not plunging:
                # A TLV arrival vanishing low and far from TLV is most likely landing elsewhere
                # (low-altitude coverage is poor, so we may never see it on the ground).
                if (t.followed and d > 30 and (s.vrate or 0) <= 0
                        and kind == "ARR" and silent >= 3 * a.lost_after):
                    t.lost = t.lost_alerted = True
                    orig = self.at_own_origin(t, s)
                    if orig:
                        t.lost_alerted = False
                        log.info("%s silent low near its origin %s, never seen leaving it: its previous flight "
                                 "landing there, not a diversion", t.label(), orig)
                        continue
                    stop = self.planned_stop(t, s, kind)
                    if stop:
                        t.lost_alerted = False
                        log.info("%s silent low near %s, a stop on its route - not a diversion", t.label(), stop)
                        continue
                    fake = self.fake_place(t, s)
                    if fake:
                        t.lost_alerted = False
                        log.info("%s silent low at %.4f,%.4f during %s - a fake place, not taken as a landing",
                                 t.label(), s.lat, s.lon, fake)
                        continue
                    if (s.gs or 0) > a.max_gap_speed:
                        # OS83 (A321, VIE -> TLV) "went silent descending through -50 ft" at 975 kt in Jordan, 41 nm
                        # S of the Amman spoofing point after its episode had ended; it landed at TLV (16 Nov 2026)
                        t.lost_alerted = False
                        log.info("%s silent low at %.4f,%.4f, last reported at %.0f kt - a fake position, not taken "
                                 "as a landing", t.label(), s.lat, s.lon, s.gs)
                        continue
                    slow = self.rollout_away(t, s)
                    if slow:
                        t.lost_alerted = False
                        log.info("%s silent low at %.4f,%.4f - %s", t.label(), s.lat, s.lon, slow)
                        continue
                    near = f", {ad:.0f} nm from {apt}" if ad <= 30 else ""
                    self.diversion(t, "ARR", f"{a.airport} arrival went silent descending through "
                               f"{s.alt} ft, {d:.0f} nm from {a.airport} at {s.lat:.4f},{s.lon:.4f}"
                               f"{near} - probably landing {'at ' + apt if near else 'elsewhere'}", landed=False)
                elif (t.followed and d > 30 and (s.vrate or 0) <= 0 and kind == "DEP"
                        and silent >= 3 * a.lost_after):
                    t.lost = True
                    t.lost_alerted = self.silent_low_departure(t, s)
                continue
            if remote:
                if not t.followed:
                    continue  # unfollowed aircraft simply leaving the local circle
                limit = a.lost_after_remote
            else:
                if d < a.lost_ignore_radius and not plunging:
                    continue  # landing at the airport
                limit = a.lost_after
            if silent < limit:
                continue
            if not self.hot(t) and a.lost_confirm > 0 and self.wait_or_group(t, now):
                continue
            # Our polls may have missed its last reports (HTTP 429, a dive between polls): the trace
            # tells our blindness from its silence, and its missed reports go through every check.
            heard = self.backfill(t)
            if heard:
                log.info("%s was not silent: its trace goes on to %s - judged on that", t.label(),
                         time.strftime("%H:%M:%S", time.gmtime(t.last_msg)))
                continue
            t.lost, t.lost_alerted = True, False
            trk = f"{s.track:.0f}" if s.track is not None else "?"
            where = (f"last {s.alt} ft, {d:.0f} nm from {a.airport}, track {trk} deg, "
                     f"at {s.lat:.4f},{s.lon:.4f}")
            descending = (s.vrate or 0) <= 0 and not plunging  # a landing descent, not a fall
            if plunging:
                where += f", falling {s.vrate} ft/min"
            fake = self.fake_place(t, s)
            if (s.alt or 0) < 12000 and descending and ad <= 30 and fake:
                t.lost_alerted = False
                log.info("%s silent %.0fs at %.4f,%.4f during %s - a fake place, not taken as a landing",
                         t.label(), silent, s.lat, s.lon, fake)
                continue
            dest = self.destination(t) if kind == "DEP" and descending and (s.alt or 0) < 15000 else None
            if dest and haversine_nm(s.lat, s.lon, dest[1], dest[2]) <= 50:
                # IZ807 TLV -> Ramon, silent at 12,900 ft 37 nm out (low coverage near Eilat, 20 Oct 2026)
                log.info("%s silent %.0fs descending %.0f nm from its destination %s - probably landing there",
                         t.label(), silent, haversine_nm(s.lat, s.lon, dest[1], dest[2]), dest[0])
                continue
            if (s.alt or 0) < 12000 and descending and ad <= 30:
                orig = self.at_own_origin(t, s) if kind == "ARR" else None
                stop = self.planned_stop(t, s, kind) if kind == "ARR" else None
                if orig:
                    log.info("%s silent %.0fs descending near its origin %s, never seen leaving it: its previous "
                             "flight landing there, not a diversion", t.label(), silent, orig)
                elif stop:
                    log.info("%s silent %.0fs descending near %s, a stop on its route - not a diversion",
                             t.label(), silent, stop)
                elif kind == "ARR" and t.position_only() and not self.hot(t):
                    # MLAT coverage, as for LOST_CONTACT below: IZ598 (D-AUSC, A343, positions only) went silent
                    # at 10,225 ft over Amman 47 nm from TLV and landed at TLV 10 min later (27 Oct 2026)
                    log.info("%s silent %.0fs, %s, %.0f nm from %s - position-only track (MLAT coverage), not "
                             "taken as a landing", t.label(), silent, where, ad, apt)
                elif kind == "ARR":  # a TLV arrival descending into another airport
                    t.lost_alerted = True
                    self.diversion(t, "ARR", f"{a.airport} arrival went silent {silent:.0f}s, "
                                   f"{where}, {ad:.0f} nm from {apt} - probably landing at {apt}", landed=False)
                else:
                    log.info("%s silent %.0fs descending near %s - probably landing there",
                             t.label(), silent, apt)
                continue
            if remote and not self.hot(t) and (kind == "DEP" and descending
                                               or (s.vrate or 0) > -500 and (s.alt or 0) >= 20000):
                # cruising far away (or a departure descending into its destination): coverage gap
                log.info("%s silent %.0fs, %s - remote coverage gap, not alerted",
                         t.label(), silent, where)
                continue
            if t.position_only() and not plunging and not self.hot(t):
                log.info("%s silent %.0fs, %s - position-only track (MLAT coverage), not alerted",
                         t.label(), silent, where)
                continue
            # (not alerted - e.g. part of a spoofing episode - means no "restored" later either)
            also = "; the feed's own trace ends there too" if heard is False else ""
            t.lost_alerted = self.alert(t, "LOST_CONTACT", f"silent {silent:.0f}s; {where}{also}")

    def departure_away(self, t: Track, s: Sample, what: str) -> tuple | None:
        """(destination, nm from it, airport, nm from that) for a departure of ours (the board's, or seen leaving) coming
        down at `s` more than DIVERTED_NM from its destination, near an airport (the local checkout's, else the region's;
        30 nm), and none of: a stop on its route, a fake place, a fake speed, another leg, the rotation home. Else None
        (logged, as `what`)."""
        a = self.args
        dest = self.destination(t) if (t.sched or t.left_home) else None
        if not dest:
            return None
        dd = haversine_nm(s.lat, s.lon, dest[1], dest[2])
        if dd <= DIVERTED_NM:
            return None
        field = self.standing.airfield_near(s.lat, s.lon) if self.standing else None
        apt, ad = field if field else nearest_airport(s.lat, s.lon, exclude=(a.airport,))
        why = ("a stop on its route" if self.planned_stop(t, s, "DEP") else
               f"during {self.fake_place(t, s)}, a fake place" if self.fake_place(t, s) else
               f"last reported at {s.gs:.0f} kt, a fake position" if (s.gs or 0) > a.max_gap_speed else
               self.rollout_away(t, s) if self.rollout_away(t, s) else
               "long after that leg should have ended: another leg" if self.beyond_leg(t, s, dest) else
               "where its arrival came from: the rotation home" if self.back_to_prev(t, s) else
               f"{ad:.0f} nm from the nearest airport" if ad > 30 else "")
        if why:
            log.info("%s %s %.0f nm from its destination %s at %.4f,%.4f - %s, not a diversion",
                     t.label(), what, dd, dest[0], s.lat, s.lon, why)
            return None
        return dest, dd, apt, ad

    def rollout_away(self, t: Track, s: Sample) -> str:
        """For a large aircraft last heard below ROLLOUT_KT: it is on the ground (no airliner flies that slow), so a place more
        than LANDING_AIRPORT_NM from any airfield of the local checkout is a fake one - a reason, else "". Without the checkout
        (replays, the map), as `landing_place`: only during a GPS episode, by the region's list (U28099 back at Gatwick at
        -150 ft, squawk replay, is no airport of the region's).
        ETD75C (A6-BLX, B789, TLV -> AUH) "went silent descending through 100 ft, 67 nm from OMAA" at 48 kt over the sea in a
        GPS episode, a ground report 4 min before dropped as out of reach: its rollout at Abu Dhabi (20 Nov 2026), the twin of
        the --max-gap-speed rule (OS83)."""
        if not t.large or s.gs is None or s.gs >= ROLLOUT_KT:
            return ""
        field = self.standing.airfield_near(s.lat, s.lon) if self.standing else None
        episode = ((t.spoof and s.t - t.spoof_last <= 1800) or (t.gps and s.t - t.gps_last <= 1800))
        if not field and not episode:
            return ""
        apt, ad = field if field else nearest_airport(s.lat, s.lon)
        if ad <= LANDING_AIRPORT_NM:
            return ""
        return f"last reported at {s.gs:.0f} kt, {ad:.0f} nm from the nearest airport ({apt}): a fake position"

    def silent_low_departure(self, t: Track, s: Sample) -> bool:
        """A departure of ours silent low and descending far from its destination, near an airport: probably landing
        there (low-altitude coverage is poor), as for an arrival. LY221 (4X-EKP, TLV -> CDG) turned back near Turin and
        was last heard at 1,325 ft 300 nm short of Paris, an emergency landing in Italy; Telegram had only its turns and
        an update "last heard at 1,325 ft" (18 Nov 2026)."""
        far = self.departure_away(t, s, f"silent descending through {s.alt} ft")
        if not far:
            return False
        dest, dd, apt, ad = far
        return self.diversion(t, "DEP", f"{self.args.airport} departure bound for {dest[0]} went silent descending "
                              f"through {s.alt} ft, {dd:.0f} nm from it at {s.lat:.4f},{s.lon:.4f}, {ad:.0f} nm from "
                              f"{apt} - probably landing at {apt}", landed=False)

    def landed_unseen(self, t: Track, prev: Sample, s: Sample) -> None:
        """A departure of ours heard again near where it went silent coming down (within DIVERTED_NM, below 10,000 ft),
        after a landing we did not see, far from its destination: a DIVERSION there, unless this leg already had one
        (`silent_low_departure`). LY221 near Turin, heard again 100 min later 3 nm on (18 Nov 2026). Heard again far
        from where it went silent tells nothing of where it landed (HYS236 TLV -> OTP, 18 Oct 2026, unheard 3.7 h)."""
        if (self.classify(t)[0] != "DEP" or (prev.alt or 0) >= 10000 or (prev.vrate or 0) > 0
                or haversine_nm(prev.lat, prev.lon, s.lat, s.lon) > DIVERTED_NM
                or any(k.startswith("DIVERSION") and at >= max(t.left_at, prev.t - 6 * 3600)
                       for k, (at, _) in t.alerted.items())):
            return
        dest = self.destination(t)
        if dest and (prev.alt or 0) < 15000 and haversine_nm(prev.lat, prev.lon, dest[1], dest[2]) <= 50:
            # its silence was "probably landing there" (check_lost): its turnaround at its destination, unheard low. 6H55 /
            # ISR055 and IZ807 TLV -> Ramon, silent 40-44 nm out, heard again 60-80 min later on their way back to TLV:
            # "Probably landing at VDA" on Telegram (22, 24 Nov 2026)
            log.info("%s heard again after %.0f min: went silent coming down %.0f nm from its destination %s - its "
                     "turnaround there", t.label(), (s.t - prev.t) / 60,
                     haversine_nm(prev.lat, prev.lon, dest[1], dest[2]), dest[0])
            return
        far = self.departure_away(t, prev, f"landed unseen near {prev.lat:.4f},{prev.lon:.4f}")
        if not far:
            return
        dest, dd, apt, ad = far
        self.diversion(t, "DEP", f"{self.args.airport} departure bound for {dest[0]} heard again after "
                       f"{(s.t - prev.t) / 60:.0f} min {haversine_nm(prev.lat, prev.lon, s.lat, s.lon):.0f} nm from where "
                       f"it went silent at {prev.alt} ft, {ad:.0f} nm from {apt}, {dd:.0f} nm from {dest[0]}: it "
                       f"landed in between, probably at {apt}", landed=s.on_ground)

    def plunging(self, t: Track) -> bool:
        """Last heard falling at --vrate or faster, backed by the altitude lost since the report before:
        silence then is a crash, not a landing nor low-level coverage (MU5735, 21 Mar 2022: last report
        3,225 ft at -31,000 ft/min, below --lost-min-alt and so never a LOST_CONTACT)."""
        s, a = t.last, self.args
        if s.vrate is None or s.vrate > -a.vrate or s.alt is None or len(t.samples) < 2:
            return False
        p = t.samples[-2]
        dt = s.t - p.t
        return p.alt is not None and 0 < dt <= 90 and (s.alt - p.alt) / dt * 60 <= -a.vrate / 2

    def wait_or_group(self, t: Track, now: float) -> bool:
        """True when a loss of contact is not (yet) alerted: within --lost-confirm of reaching the
        limit, or one of a group - 3+ aircraft silent within 2 min of each other (reception,
        jamming, the onset of spoofing: on 6 Oct 2026 aircraft went silent ~1 min before showing
        up frozen at the spoofing point). A group gets one alert, labelled silence-YYYYMMDDTHHMMZ."""
        if not t.lost_pending:
            t.lost_pending = now
            self.silent[t.hex] = t.last_msg
            return True
        for h, lm in list(self.silent.items()):
            if now - lm > 900:
                del self.silent[h]
        group = {h for h, lm in self.silent.items() if abs(lm - t.last_msg) <= 120}
        if len(group | {t.hex}) >= 3:
            g = next((g for g in self.silences if abs(g["start"] - t.last_msg) <= 300), None)
            if g is None:
                g = {"label": self.episode_label("silence", t.last_msg),
                     "start": t.last_msg, "hexes": set(), "alerted": False}
                self.silences = [x for x in self.silences if now - x["start"] <= 3600] + [g]
            g["hexes"] |= group | {t.hex}
            t.lost, t.lost_alerted, t.lost_pending = True, False, 0.0
            log.info("%s silent with %d other aircraft - %s, not alerted alone", t.label(),
                     len(g["hexes"]) - 1, g["label"])
            if not g["alerted"]:
                g["alerted"] = True
                self.alert(t, "MASS_SILENCE", f"{g['label']}: {len(g['hexes'])} aircraft went silent within "
                           f"2 min - reception, jamming or spoofing; not alerted one by one",
                           key=g["label"], force=True)
            return True
        if now - t.lost_pending < self.args.lost_confirm:
            return True
        t.lost_pending = 0.0
        self.silent.pop(t.hex, None)
        return False

    # ---- GPS spoofing
    def spoof_part(self, t: Track, kind: str, s: Sample) -> str:
        """Label of the spoofing episode an alert of this kind on t would be part of, else "".
        Position-based alerts on a flight caught in an episode (for 30 min after its last fake
        report), and jumps landing within 100 nm of an active spoofing point (fake positions there
        also drift at believable speeds), are logged under the episode instead of alerted -
        unless the flight is hot from an alert that does not rest on GPS (emergency squawk,
        vertical rate, diversion)."""
        if kind not in SPOOF_KINDS or (t.last and t.last.t < t.gps_free_until):
            return ""  # (hot from GPS-based alerts - e.g. this spoofing's own onset - does not count)
        if t.spoof and s.t - t.spoof_last <= 1800:
            return t.spoof
        if kind == "POSITION_JUMP":
            for ep in self.spoofs:
                if ep["alerted"] and s.t - ep["last"] <= 900 and haversine_nm(ep["lat"], ep["lon"], s.lat, s.lon) <= 100:
                    t.spoof, t.spoof_last = ep["label"], s.t
                    ep["hexes"].add(t.hex)
                    return ep["label"]
        return ""

    def fake_place(self, t: Track, s: Sample) -> str:
        """Label of the spoofing that makes s no evidence of where t is, else "": the flight is in an
        episode (30 min after its last fake report) or s is within SPOOF_PLACE_NM of a confirmed
        spoofing point. The point of 6 and 13 Oct 2026 is Amman airport itself: TLV arrivals on final,
        too low for the motionless-at-height test, were put there "on the ground" or went silent
        there - 10 DIVERSIONs "landing at AMM" in 75 min (14 Oct 2026, 02:18-03:42 IDT)."""
        if t.spoof and s.t - t.spoof_last <= 1800:
            return t.spoof
        for ep in self.spoofs:
            if (ep["alerted"] and s.t - ep["last"] <= 1800
                    and haversine_nm(ep["lat"], ep["lon"], s.lat, s.lon) <= SPOOF_PLACE_NM):
                return ep["label"]
        return ""

    def episode_label(self, prefix: str, when: float) -> str:
        """prefix-YYYYMMDDTHHMMZ, with -2, -3... when another episode started the same minute
        (on 6 Oct two areas 300 km apart lost GPS integrity at once)."""
        base = f"{prefix}-{time.strftime('%Y%m%dT%H%MZ', time.gmtime(when))}"
        taken = {e["label"] for e in self.spoofs + self.silences + self.nic_drops}
        label, n = base, 1
        while label in taken:
            n += 1
            label = f"{base}-{n}"
        return label

    def integrity(self, t: Track, x: Sample) -> str:
        """The aircraft's own integrity flag. NIC 0 means its avionics do not trust the position:
        GPS jammed (it then navigates on inertial, positions roughly right) or a spoof it noticed
        (AEE925 on 6 Oct: NIC 0 / NACp 0 / SIL 0 on every fake position, 8 again a minute after).
        Such a report is used only if the flight could have flown there since its last trusted
        position; else it is dropped (returns a label) - no jump alert for it. Healthy NIC proves
        nothing: 61% of the reports frozen at the Amman spoofing point still said NIC 8.
        Drops to NIC 0 by 3+ aircraft within 2 min and 100 nm form a GPS-degraded episode (one
        alert, label gps-YYYYMMDDTHHMMZ; one more when 15 min pass without NIC-0 reports)."""
        if x.mlat or x.nic is None or x.on_ground:
            return ""
        dropped = x.nic == 0 and t.nic_last not in (0, None)
        t.nic_last = x.nic
        if x.nic != 0:
            bad, last = t.nic_bad, t.last
            if (bad is not None and 0 <= x.t - bad.t <= 300
                    and haversine_nm(bad.lat, bad.lon, x.lat, x.lon) <= 3 + 650 * (x.t - bad.t) / 3600
                    and last is not None and x.t > last.t
                    and haversine_nm(last.lat, last.lon, x.lat, x.lon) > 3 + 650 * (x.t - last.t) / 3600):
                # healthy NIC proves nothing: J221 (GYD -> TLV) had six NIC-0 positions dropped in 13 min, then one at the
                # same fake place with NIC > 0 entered the track, and its silence there on final into TLV was "Probably
                # landing at BEY" on Telegram (23 Nov 2026)
                log.info("%s NIC %d position %.4f,%.4f continues dropped NIC-0 ones, out of reach of its last trusted "
                         "one - dropped", t.label(), x.nic, x.lat, x.lon)
                t.nic_bad = x
                return t.gps or "nic0"
            return ""
        ep = next((e for e in self.nic_drops if x.t - e["last"] <= 900
                   and haversine_nm(e["lat"], e["lon"], x.lat if t.last is None else t.last.lat,
                                    x.lon if t.last is None else t.last.lon) <= 100), None)
        if dropped:
            ref = t.last or x
            if ep is None or x.t - ep["last_drop"] > 120 and len(ep["hexes"]) < 3:
                ep = {"label": self.episode_label("gps", x.t), "lat": ref.lat,
                      "lon": ref.lon, "start": x.t, "last": x.t, "last_drop": x.t, "hexes": set(),
                      "alerted": False, "track": t}
                self.nic_drops = [e for e in self.nic_drops if x.t - e["last"] <= 3600] + [ep]
            ep["hexes"].add(t.hex)
            ep["last_drop"] = x.t
            if len(ep["hexes"]) >= 3 and not ep["alerted"]:
                ep["alerted"] = True
                apt, ad = nearest_airport(ep["lat"], ep["lon"])
                self.alert(t, "GPS_DEGRADED", f"{ep['label']}: {len(ep['hexes'])} aircraft report they no "
                           f"longer trust their GPS position (NIC 0) within 2 min, around {ep['lat']:.2f},"
                           f"{ep['lon']:.2f} ({ad:.0f} nm from {apt}) - jamming or spoofing",
                           key=ep["label"], force=True, sample=t.last or x)
        if ep is not None:
            ep["last"], ep["track"] = x.t, t
            t.gps, t.gps_last = ep["label"], x.t
        last, bad = t.last, t.nic_bad
        # The reach grows with the time since the last trusted report, so a fake place repeated for
        # minutes came within it: ISR972 on approach to TLV, 12 Oct 2026, "at" 33.08,35.56 (73 nm
        # away) was dropped for 3 min, then taken, and its silence there read as a diversion. A
        # report that continues the dropped ones (reachable from the last of them) is dropped too.
        follows = (bad is not None and 0 <= x.t - bad.t <= 300 and haversine_nm(bad.lat, bad.lon, x.lat, x.lon)
                   <= 3 + 650 * (x.t - bad.t) / 3600)
        if not follows and (last is None or (x.t > last.t and haversine_nm(last.lat, last.lon, x.lat, x.lon)
                                             <= 3 + 650 * (x.t - last.t) / 3600)):
            t.nic_bad = None
            return ""  # untrusted by the aircraft, but where it could be: keep watching it
        if not (follows and bad.t == x.t):  # (the same stale position again: said once)
            log.info("%s NIC 0 position %.4f,%.4f out of reach of its last trusted one - dropped",
                     t.label(), x.lat, x.lon)
        t.nic_bad = x
        return t.gps or "nic0"

    def unreal_ground(self, t: Track, x: Sample) -> str:
        """A label when an "on the ground" report cannot be: rolling faster than GROUND_MAX_KT, or
        farther from the last trusted position than the flight could have gone. The aircraft's
        air / ground switch is right while its GPS is not: three arrivals touching down at TLV on
        11-12 Oct 2026 were "on the ground" 92-108 nm away (DIVERSION), one of them at 575 kt.
        Ground reports are judged by neither spoofed() nor integrity()."""
        if not x.on_ground or x.mlat:
            return ""
        last = t.last
        if x.gs is not None and x.gs > GROUND_MAX_KT:
            why = f"at {x.gs:.0f} kt"
        elif last is not None and x.t > last.t and (haversine_nm(last.lat, last.lon, x.lat, x.lon)
                                                    > 3 + 650 * (x.t - last.t) / 3600):
            why = "out of reach of its last trusted position"
        else:
            return ""
        self.note(t, "unreal", f"reported on the ground at {x.lat:.4f},{x.lon:.4f} {why} - dropped")
        return t.spoof or t.gps or "fake ground position"

    def note(self, t: Track, key: str, text: str, every: float = 600) -> None:
        """Log a remark about a track at most once per `every` s (a condition seen on every poll)."""
        now = self.clock()
        if now - self.noted.get((t.hex, key), -1e12) >= every:
            self.noted = {k: v for k, v in self.noted.items() if now - v < 3600}
            self.noted[(t.hex, key)] = now
            log.info("%s %s", t.label(), text)

    def off_mlat(self, t: Track, x: Sample) -> bool:
        """A GPS report farther from the flight's latest MLAT fix (<= 3 min old) than it could have
        flown: fake. On 6 Oct 2026 MLAT and clean GPS positions agreed to a median 0.2 km, and while
        GPS was spoofed MLAT followed the real path (AEE925 climbing out of TLV)."""
        if x.mlat:
            return False
        i = next((k for k in range(len(t.samples) - 1, -1, -1) if t.samples[k].mlat), None)
        if i is None or not 0 <= x.t - t.samples[i].t <= 180:
            return False
        fix = t.samples[i]
        # A fix out of reach of the report before it is no reference: BDK27, 5 Nov 2026, at FL199 55 nm W
        # of TLV, had one MLAT fix 1 nm from TLV (42.7 nm in 129 s), and its true GPS reports were dropped
        # against it for 3 min - its 7700 / 7600 went out "1 nm NW of TLV".
        prev = t.samples[i - 1] if i > 0 else None
        if prev is not None and (haversine_nm(prev.lat, prev.lon, fix.lat, fix.lon)
                                 > 3 + 650 * max(0.0, fix.t - prev.t) / 3600):
            return False
        return haversine_nm(fix.lat, fix.lon, x.lat, x.lon) > 3 + 650 * (x.t - fix.t) / 3600

    def spoofed(self, t: Track, x: Sample) -> str:
        """Label of the spoofing episode when report x is a fake position, else "".

        Only what a fixed-wing aircraft physically cannot do counts: hanging motionless in the air,
        i.e. under 50 kt at 5,000 ft or more while its barometric altitude (from its own air data,
        not GPS) is steady. A real upset - a stall, a spin, a near-vertical dive - can also show a
        very low ground speed, but its altitude changes fast, so it is still checked as usual.
        Helicopters and balloons can hover and are never judged. On 6 Oct 2026 (12:42-14:25Z) at
        least 43 aircraft were reported motionless at 31.717 N 35.999 E (Amman airport) at cruise
        and then reappeared 100+ nm away: ~190 of 562 alerts that day.
        Episodes are spoofing points (within 2 km) shared by aircraft; labelled by start time."""
        if x.mlat:
            return ""  # computed on the ground from signal timing, not by the aircraft's GPS
        if t.spoof and x.t - t.spoof_last <= 1800 and self.off_mlat(t, x):
            t.spoof_last = x.t  # a flight in an episode, its GPS report far from its MLAT fix
            log.info("%s GPS position at %.4f,%.4f, far from its MLAT fix - spoofed (%s)", t.label(),
                     x.lat, x.lon, t.spoof)
            return t.spoof
        if (x.on_ground or (x.alt or 0) < 5000 or x.gs is None or x.gs >= 50
                or t.category in LIGHT_CATEGORIES or t.military):  # (some military aircraft can hover)
            return ""
        # A stall / spin falls 10,000+ ft/min; zero headway while climbing or descending at a
        # normal rate (spoofed aircraft keep flying their real profile) is impossible.
        rate = x.vrate
        ref = t.spoof_prev if t.spoof_prev and x.t - t.spoof_prev.t <= 120 else t.last
        if rate is None and ref is not None and ref.alt is not None and 0 < x.t - ref.t <= 120:
            rate = (x.alt - ref.alt) / (x.t - ref.t) * 60
        if rate is not None and abs(rate) >= SPOOF_MAX_RATE:
            return ""
        ep = next((e for e in self.spoofs if x.t - e["last"] <= 900
                   and haversine_nm(e["lat"], e["lon"], x.lat, x.lon) <= 1.1), None)
        if ep is None:
            ep = {"label": self.episode_label("spoof", x.t), "lat": x.lat, "lon": x.lon,
                  "start": x.t, "last": x.t, "hexes": set(), "alerted": False, "track": t}
            self.spoofs.append(ep)
        ep["last"], ep["track"] = max(ep["last"], x.t), t
        t.spoof, t.spoof_last, t.spoof_prev = ep["label"], x.t, x
        if t.hex not in ep["hexes"]:
            ep["hexes"].add(t.hex)
            log.info("%s reported motionless at %s ft, %.4f,%.4f - GPS spoofing (%s, %d aircraft)",
                     t.label(), x.alt, x.lat, x.lon, ep["label"], len(ep["hexes"]))
        if len(ep["hexes"]) >= 2 and not ep["alerted"]:
            ep["alerted"] = True
            apt, ad = nearest_airport(ep["lat"], ep["lon"])
            self.alert(t, "GPS_SPOOFING", f"{ep['label']}: {len(ep['hexes'])} aircraft reported motionless in "
                       f"the air at {ep['lat']:.4f},{ep['lon']:.4f} ({ad:.0f} nm from {apt}) - positions, "
                       f"speeds and tracks there are fake", key=ep["label"], force=True, sample=x)
        return ep["label"]

    def end_spoofs(self, now: float) -> None:
        """An episode with no spoofed (or NIC-0) report for 15 min is over: one summary alert."""
        for ep in list(self.nic_drops):
            if now - ep["last"] > 900:
                self.nic_drops.remove(ep)
                if ep["alerted"]:
                    t = ep["track"]
                    self.alert(t, "GPS_DEGRADED", f"{ep['label']} ended: {len(ep['hexes'])} aircraft reported "
                               f"untrusted GPS (NIC 0) from {time.strftime('%H:%M', time.gmtime(ep['start']))} "
                               f"to {time.strftime('%H:%M', time.gmtime(ep['last']))} UTC",
                               key=ep["label"] + ":end", force=True)
        for ep in list(self.spoofs):
            if now - ep["last"] <= 900:
                continue
            self.spoofs.remove(ep)
            if ep["alerted"]:
                t = ep["track"]
                self.alert(t, "GPS_SPOOFING", f"{ep['label']} ended: {len(ep['hexes'])} aircraft reported "
                           f"motionless at {ep['lat']:.4f},{ep['lon']:.4f} from "
                           f"{time.strftime('%H:%M', time.gmtime(ep['start']))} to "
                           f"{time.strftime('%H:%M', time.gmtime(ep['last']))} UTC",
                           key=ep["label"] + ":end", force=True, sample=t.spoof_prev)

    # ---- output
    def hot(self, t: Track) -> bool:
        """Alerted within --hot-minutes (data time): followed every cycle, every anomaly reported."""
        return bool(t.last) and t.last.t < t.hot_until

    def alert(self, t: Track, kind: str, msg: str, key: str | None = None, severity: float = 0, force: bool = False,
              sample: Sample | None = None, fields: dict | None = None) -> bool:
        """Cooldown per key; a clearly worse reading (1.5x severity) or force bypasses it.
        `sample`: where / when, if not the track's last (trusted) report (a spoofed report). `fields`: more of the record."""
        a = self.args
        s = sample or t.last
        if s is None:
            return False
        now = s.t  # time of the data, not of the poll
        part = self.spoof_part(t, kind, s)
        if part:
            if kind == "POSITION_JUMP":
                t.spoof_last = now  # still being spoofed
            log.info("%s %s - part of GPS spoofing %s, not alerted: %s", t.label(), kind, part, msg)
            return False
        key = key or kind
        last_t, last_sev = t.alerted.get(key, (-1e12, 0))
        escalated = severity and severity >= 1.5 * last_sev
        cooldown = a.repeat_minutes * 60 if kind in PERSISTING else a.cooldown
        if not (force or escalated or kind == "CONTACT_RESTORED") and now - last_t < cooldown:
            return False
        traffic, route = self.classify(t)
        cls = self.flight_class(t, route)
        if cls in PUBLISH:
            fall = (kind == "VERTICAL_RATE" and key.endswith("DESCENT") and severity >= a.vrate
                    or kind == "LOST_CONTACT" and "falling" in msg)
            if ("FALL" if fall else kind) not in PUBLISH[cls] or (kind == "VERTICAL_RATE" and now - last_t < QUIET_FALL_S):
                log.info("%s %s - %s aircraft, not alerted: %s", t.label(), kind, cls, msg)
                return False
            jump = t.alt_jump_up(now) if kind == "VERTICAL_RATE" else None
            if jump:
                log.info("%s %s - %s aircraft, not alerted: %s; its altitude stepped up %d ft in %.0fs at %s UTC: bad "
                         "altitude data", t.label(), kind, cls, msg, jump[0], jump[1],
                         time.strftime("%H:%M:%S", time.gmtime(jump[2])))
                return False
        if (kind == "COURSE_CHANGE" and not (t.callsign or "").strip("@ ") and t.sched is None and not route
                and now - last_t < QUIET_FALL_S and not self.in_emergency(t)):
            # 9XR-WR (B738, no flight ID, squawk 1104) climbed to FL410 and down over southern Jordan for an hour
            # before landing at Amman, probably a check flight: 5 reversals on Telegram (15 Nov 2026 nightly review)
            log.info("%s %s - no flight ID, reversed already at %s UTC: a pattern (check / training flight), not "
                     "alerted: %s", t.label(), kind, time.strftime("%H:%M", time.gmtime(last_t)), msg)
            return False
        if a.airport_traffic_only and traffic not in AIRPORT_TRAFFIC:
            return False
        recent = sorted({k.split(":")[0] for k, (tt, _) in t.alerted.items()
                         if now - tt <= a.hot_minutes * 60 and k.split(":")[0] in ANOMALIES} - {kind})
        pattern = kind in ANOMALIES and bool(recent)
        t.alerted[key] = (now, max(severity, last_sev if now - last_t < a.cooldown else 0))
        if not t.followed:
            t.follow_why = kind
            log.info("following %s (alerted: %s)", t.label(), kind)
        t.followed = True  # keep its fate visible wherever it goes
        # Silence alone is mostly a coverage gap (157 of 429 alerts, 10-11 Oct 2026) and asking for a
        # silent aircraft every cycle finds nothing: followed at --follow-interval, hot only with
        # another anomaly within --hot-minutes. A kind Telegram skips makes no flight hot (that lifts the turn
        # exemptions): RJ302, holding near Ovda / Aqaba after a logged TOWARD_ISRAEL, sent each leg of the hold as
        # a course reversal, 25 Oct 2026.
        # Nor a SHARP_TURN (a bank worked out from ~30 s of track): VPCMV out of Amman and LY316 turned back toward
        # TLV then sent their departure / approach turns as course reversals too (26 Oct 2026).
        skip = self.notifier.tg_skip | {"SHARP_TURN"}
        if kind in ANOMALIES and (kind not in skip or kind == "LOST_CONTACT" and set(recent) - skip):
            t.hot_until = max(t.hot_until, now + a.hot_minutes * 60)
            if kind not in SPOOF_KINDS:
                t.gps_free_until = max(t.gps_free_until, now + a.hot_minutes * 60)
        d = self.dist(s)
        apt, ad = nearest_airport(s.lat, s.lon)
        if kind != "SKYDIVE_PATTERN":
            msg += self.skydive_note(t, now)
        if (t.status_at and now - t.status_at <= STATUS_NOTE_S
                and key not in ("MEDICAL_FLIGHT", f"EMERGENCY:{t.status_seen}")):
            # also a lone report, not alerted itself: the owner wants it on whatever else happens (a diversion)
            msg += (f" [{t.status_seen} status at "
                    f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t.status_at))}]")
        if self.from_trace:  # raised on a report our polls missed (backfill), at that report's time
            msg += " [from the feed's recent trace: missed by our polls]"
        self.notifier.send({
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "kind": kind, "priority": 5 if pattern else PRIORITY.get(kind, 3),
            "message": msg + (f" [also: {', '.join(recent)}]" if pattern else ""),
            "hex": t.hex, "aircraft": t.label(), "callsign": t.callsign,
            "traffic": traffic, "route": route, "remote": d > a.radius,
            "scheduled": t.sched.when if t.sched else None,
            "lat": s.lat, "lon": s.lon, "alt": s.alt, "track": s.track, "gs": s.gs,
            "dist_nm": round(d, 1), "near": f"{apt} {ad:.0f} nm", "near_airport": apt,
            "near_nm": round(ad, 1), "bearing": round(bearing(a.lat, a.lon, s.lat, s.lon)),
            "flight": self.flight_number(t), "airline": self.airline_name(t),
            "military": t.military, "reg": t.reg, "type": t.actype, "squawk": t.squawk, "route_text": self.route_text(t, traffic, route),
            "recent": recent, "links": external_links(t, now, self.args.viewer_url, sent_kind(kind, key)),
            # the spoofing episode this flight was caught in (same label on every flight in it)
            "spoof": t.spoof if t.spoof and now - t.spoof_last <= 1800 else None,
            "gps": t.gps if t.gps and now - t.gps_last <= 1800 else None,  # its GPS-degraded episode
            "skydive": t.skydive if t.skydive and now - t.skydive["t"] <= 1800 else None,
            "from_trace": self.from_trace,
            **(fields or {}),
        })
        t.sent.append((sent_kind(kind, key), now))
        if self.shadow is not None:
            self.shadow.on_alert(t, kind, now)
        return True


# --------------------------------------------------------------------------- cli
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Alert on irregular aircraft activity for an airport.",
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    g = p.add_argument_group("area")
    g.add_argument("--airport", default="TLV", help="IATA code (known: %s)" % ", ".join(AIRPORTS))
    g.add_argument("--icao", help="ICAO code (needed with --lat/--lon for unknown airports)")
    g.add_argument("--lat", type=float, help="override airport latitude")
    g.add_argument("--lon", type=float, help="override airport longitude")
    g.add_argument("--radius", type=float, default=150, help="local watch radius, nm (max 250)")
    g = p.add_argument_group("polling")
    g.add_argument("--interval", type=float, default=10, help="seconds between polls")
    g.add_argument("--provider", choices=PROVIDERS, default="adsb.lol",
                   help="feed for the local circle")
    g.add_argument("--fallback-provider", default="adsb.fi",
                   help="feed for the local circle when --provider does not answer (HTTP 429, an error); '' = none")
    g.add_argument("--remote-providers", default="adsb.lol,adsb.fi",
                   help="comma-separated feeds for following/discovering distant flights "
                        "(e.g. adsb.lol,adsb.fi; a feed answering 401/403 is dropped)")
    g.add_argument("--rate", type=float, default=8,
                   help="starting request budget per feed host, requests/min (adapts: +0.5 per "
                        "success, halved on HTTP 429)")
    g.add_argument("--rate-max", type=float, default=60, help="upper limit for the adaptive budget")
    g.add_argument("--no-routes", action="store_true", help="skip callsign->route lookups")
    g.add_argument("--trace-url", default=TRACE_RECENT,
                   help="an aircraft's recent reports ({xx}: last 2 hex digits), read to fill altitude "
                        "history and reports our polls missed; '' = never")
    g.add_argument("--feeder-shadow", default="",
                   help="read the private feeder (FEEDER1_URL / _ID / _KEY in the environment) after each local poll, "
                        "in shadow: append what it heard that our feeds did not to this JSONL file; changes no alert")
    g.add_argument("--feeder", action="store_true",
                   help="merge the private feeder's reports (FEEDER1_URL / _ID / _KEY in the environment) into the local "
                        "poll; it carries the cycle alone when the aggregators do not answer")
    g.add_argument("--trace-per-cycle", type=int, default=3, help="at most this many trace requests per poll")
    g.add_argument("--standing-data",
                   help="VRS standing-data repository (URL or local checkout) for routes and airports "
                        f"(default: {LOCAL_STANDING_DATA} if it exists, else {STANDING_DATA})")
    g.add_argument("--airport-traffic-only", action="store_true",
                   help="only alert for flights arriving/departing the airport")
    g.add_argument("--once", action="store_true", help="single poll then exit")
    g = p.add_argument_group("distant flights")
    g.add_argument("--no-schedule", action="store_true", help="don't use the TLV flight board")
    g.add_argument("--schedule-refresh", type=float, default=600, help="flight board refresh, s")
    g.add_argument("--schedule-window", type=float, default=16, help="+/- hours of flights to track")
    g.add_argument("--follow-interval", type=float, default=30,
                   help="seconds between follow requests (all followed hex ids in one request)")
    g.add_argument("--discovery-interval", type=float, default=180,
                   help="seconds between rounds of global callsign searches for scheduled flights")
    g.add_argument("--departed-max-h", type=float, default=6,
                   help="stop searching for departures that left more than this many hours ago")
    g.add_argument("--follow-max", type=int, default=600, help="max flights followed globally")
    g.add_argument("--remote-budget", type=int, default=4,
                   help="max requests per provider per layer per cycle (follow / discover)")
    g.add_argument("--airline-map", help="JSON file of extra IATA->ICAO airline codes")
    g = p.add_argument_group("thresholds")
    g.add_argument("--climb-angle", type=float, default=12,
                   help="alert on climbs steeper than this, degrees (normal traffic stays below ~9.5)")
    g.add_argument("--descent-angle", type=float, default=10,
                   help="alert on descents steeper than this, degrees, also near airports "
                        "(glide slope 3, steep approaches ~6, normal maximum seen ~8)")
    g.add_argument("--terminal-climb-angle", type=float, default=18,
                   help="climb angle limit within --terminal-radius of an airport, below --terminal-alt")
    g.add_argument("--terminal-radius", type=float, default=30, help="nm around airports for terminal rules")
    g.add_argument("--terminal-alt", type=int, default=15000, help="ft; terminal rules apply below this")
    g.add_argument("--vrate", type=int, default=8000,
                   help="alert above this |ft/min| whatever the angle")
    g.add_argument("--max-bank", type=float, default=35,
                   help="SHARP_TURN above this implied bank angle, degrees (airliners turn at <= 25-30)")
    g.add_argument("--lost-after", type=float, default=60, help="seconds of silence = lost (local)")
    g.add_argument("--lost-confirm", type=float, default=60,
                   help="then wait this long: heard again = nothing; 2+ other aircraft silent within "
                        "2 min = one group-silence alert (reception / jamming); else LOST_CONTACT")
    g.add_argument("--lost-after-remote", type=float, default=600,
                   help="seconds of silence = lost for followed flights outside the local circle")
    g.add_argument("--lost-min-alt", type=int, default=5000, help="ignore losses below this ft")
    g.add_argument("--lost-ignore-radius", type=float, default=8, help="nm around airport to ignore")
    g.add_argument("--edge-margin", type=float, default=20, help="nm inside radius edge to ignore")
    g.add_argument("--turn", type=float, default=70, help="course change alert, degrees")
    g.add_argument("--turn-window", type=float, default=120, help="seconds for course change")
    g.add_argument("--turn-confirm", type=float, default=120,
                   help="a course change is reported once the new track has held this long (s); "
                        "S-turns and holding patterns are not (flights already alerted: at once)")
    g.add_argument("--holding-minutes", type=float, default=30,
                   help="HOLDING: an airliner circling this long (again after each further period); "
                        "military and non-airline traffic are not reported")
    g.add_argument("--turn-min-alt", type=int, default=12000, help="ignore turns below this ft")
    g.add_argument("--turn-ignore-radius", type=float, default=25, help="nm around airport to ignore")
    g.add_argument("--max-speed", type=float, default=1200, help="kt; faster jumps are flagged")
    g.add_argument("--max-gap-speed", type=float, default=750,
                   help="kt; reappearing after > 120 s without position farther than this average speed "
                        "allows, or one position off the track and back, is a POSITION_JUMP")
    g.add_argument("--turn-zones", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                         "turn_zones.json"),
                   help="learned route corners where large turns are routine ('' to disable)")
    g.add_argument("--off-course", type=float, default=100,
                   help="OFF_COURSE when an arrival's track stays this many degrees away from the airport")
    g.add_argument("--turn-back", type=float, default=60,
                   help="TURNING_BACK when a departure's track stays within this many degrees of the airport")
    g.add_argument("--course-hold", type=float, default=150, help="seconds OFF_COURSE / TURNING_BACK must hold")
    g.add_argument("--off-course-min-dist", type=float, default=60, help="nm; closer in, vectors are normal")
    g.add_argument("--protect", choices=("israel", "none"), default=None,
                   help="warn about flights not bound for Israel heading into it (default: israel "
                        "for Israeli airports)")
    g.add_argument("--toward-eta", type=float, default=12,
                   help="TOWARD_ISRAEL when a turn brings Israeli airspace within this many minutes")
    g.add_argument("--toward-turn", type=float, default=45, help="degrees of turn for TOWARD_ISRAEL")
    g.add_argument("--toward-dest-tol", type=float, default=25,
                   help="no TOWARD_ISRAEL while the track is within this many degrees of the "
                        "flight's own destination (or origin) from the route data")
    g.add_argument("--toward-min-alt", type=int, default=8000, help="ft; ignore lower traffic")
    g.add_argument("--hot-minutes", type=float, default=20,
                   help="after an alert, follow the flight every cycle and report every anomaly")
    g.add_argument("--cooldown", type=float, default=300, help="seconds between repeat alerts")
    g.add_argument("--repeat-minutes", type=float, default=30,
                   help="a condition that persists (toward Israel, off course, turning back) is "
                        "repeated this rarely instead of every --cooldown")
    g = p.add_argument_group("notifications")
    g.add_argument("--jsonl", default="alerts.jsonl", help="append alerts here ('' to disable)")
    g.add_argument("--state", default="", help="keep each aircraft's leg here across restarts (written at exit and "
                   "every 10 min, read at start; '' = off)")
    g.add_argument("--posts", default="posts.jsonl",
                   help="append announcements (social-media style posts, threaded per flight) here")
    g.add_argument("--announce-min-priority", type=int, default=3,
                   help="announce alerts from this priority; lower ones only as replies in a thread")
    g.add_argument("--announce-max-per-hour", type=int, default=20,
                   help="cap on announcements per hour (priority 5 is never held back)")
    g.add_argument("--share-url", default=os.getenv("RELAY_LEARN_URL", RELAY_URL + "/learn"),
                   help="send the map page's relay callsign -> aircraft pairs heard near the airport "
                        "(only with RELAY_TOKEN set in the environment; '' to disable)")
    g.add_argument("--share-interval", type=float, default=300, help="seconds between those sends")
    g.add_argument("--squawk-interval", type=float, default=60,
                   help="seconds between searches of the feeds for squawks 7700 / 7600 / 7500 anywhere, 0 = off")
    g.add_argument("--squawk-providers", default="adsb.fi,adsb.lol",
                   help="feeds for that search, in order: the next only when one does not answer")
    g.add_argument("--aerosignals-interval", type=float, default=120,
                   help="seconds between reads of AeroSignals' squawk posts on Bluesky (a second source of "
                        "emergency squawks on flights to / from Israel); 0 = never")
    g.add_argument("--squawkalert-interval", type=float, default=120,
                   help="seconds between reads of Squawk Alert's posts on Mastodon (every emergency squawk it hears, "
                        "with the aircraft's hex; those of our flights are alerted); 0 = never")
    g.add_argument("--viewer-url", default=os.getenv("VIEWER_URL", VIEWER_URL),
                   help="our flight map page, linked from alerts and posts as 'Map' ('' to leave out)")
    g.add_argument("--thread-hours", type=float, default=6,
                   help="later alerts on a flight reply to its thread for this long")
    g.add_argument("--telegram-skip", default=os.getenv("TELEGRAM_SKIP", "LOST_CONTACT,CONTACT_RESTORED,POSITION_JUMP,GPS_DEGRADED,MASS_SILENCE,TOWARD_ISRAEL"),
                   help="alert kinds not sent to Telegram (still in the files and ntfy), unless the "
                        "flight also has an alert of another kind ('' sends everything)")
    g.add_argument("--telegram-to", choices=("chat", "channel"), default="chat",
                   help="chat: TELEGRAM_CHAT_ID (a chat with the bot); channel: TELEGRAM_CHANNEL_ID (the public channel)")
    g.add_argument("--telegram-images", action="store_true",
                   help="a picture of the flight with its update (tools/flight_image.py, needs Pillow; one trace request)")
    g.add_argument("--telegram-posts", default="posts_telegram.jsonl",
                   help="append each message sent to Telegram here ('' to disable)")
    g.add_argument("--bluesky-skip", default=os.getenv("BLUESKY_SKIP", "LOST_CONTACT,CONTACT_RESTORED,POSITION_JUMP,GPS_DEGRADED,MASS_SILENCE,TOWARD_ISRAEL"),
                   help="alert kinds not posted to Bluesky (as --telegram-skip). Posting is on when BLUESKY_HANDLE and "
                        "BLUESKY_APP_PASSWORD (an app password) are in the environment; needs pip install atproto")
    g.add_argument("--bluesky-posts", default="posts_bluesky.jsonl",
                   help="append each post sent to Bluesky (with its bsky.app link, or sent: false) here ('' to disable)")
    g.add_argument("--ntfy-topic", default=os.getenv("NTFY_TOPIC"), help="ntfy topic name")
    g.add_argument("--ntfy-server", default=os.getenv("NTFY_SERVER", "https://ntfy.sh"))
    g.add_argument("--log-file", help="also write the full log (as with -v) to this file")
    g.add_argument("--lock-file", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".flight_watch.lock"),
                   help="refuse to start while another monitor holds this file (two ran by mistake, 20 Oct 2026: "
                        "every alert twice, and half the request budget each); '' = no check. Not with --once")
    g.add_argument("-v", "--verbose", action="count", default=0,
                   help="-v: the full log and the announcement feed; -vv: also debug detail. "
                        "Without it: the first aircraft count, then one line per alert (and errors)")
    a = p.parse_args(argv)
    if not a.standing_data:
        a.standing_data = LOCAL_STANDING_DATA if os.path.isdir(LOCAL_STANDING_DATA) else STANDING_DATA

    a.airport = a.airport.upper()
    known = AIRPORTS.get(a.airport)
    if known:
        a.icao = a.icao or known[0]
        a.lat = a.lat if a.lat is not None else known[1]
        a.lon = a.lon if a.lon is not None else known[2]
    elif a.lat is None or a.lon is None:
        p.error(f"unknown airport {a.airport}: pass --lat and --lon (and --icao)")
    a.icao = (a.icao or a.airport).upper()
    if a.protect is None:
        a.protect = "israel" if REGION_AIRPORTS.get(a.airport, (0, 0, False))[2] else "none"
    a.radius = min(a.radius, 250)
    a.remote_providers = [x.strip() for x in a.remote_providers.split(",") if x.strip()]
    a.squawk_providers = [x.strip() for x in a.squawk_providers.split(",") if x.strip()]
    if a.fallback_provider == a.provider:
        a.fallback_provider = ""
    bad = [x for x in a.remote_providers + a.squawk_providers + [a.fallback_provider] if x and x not in PROVIDERS]
    if bad:
        p.error(f"unknown provider(s): {', '.join(bad)}")
    return a


def single_instance(path: str):
    """Hold an exclusive lock on `path` while this process runs (released by the OS when it ends, also on a
    crash); exit with an error when another monitor holds it. The open file is returned: keep it."""
    try:
        import fcntl
    except ImportError:  # Windows: msvcrt's byte-range lock, also released by the OS when the process ends
        fcntl = None
        import msvcrt
    f = open(path, "a+")
    try:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            # a byte far past the pid: a Windows lock also blocks reading, and the refused monitor reads the pid
            f.seek(1 << 20)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.seek(0)
        pid = f.read().strip() or "?"
        sys.exit(f"flight_watch: another monitor is already running (pid {pid}, lock {path}). "
                 f"Stop it first (Ctrl+C in its terminal, or kill {pid}), or pass --lock-file '' to run both.")
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


def main(argv=None) -> None:
    args = parse_args(argv)
    lock = single_instance(args.lock_file) if args.lock_file and not args.once else None  # noqa: F841 (held)
    console = {0: logging.ERROR, 1: logging.INFO}.get(args.verbose, logging.DEBUG)
    logging.basicConfig(level=min(console, logging.INFO if args.log_file else console),
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger().handlers[0].setLevel(console)
    # urllib3's debug lines (-vv) carry each request's URL: aviationstack's key is in its query string
    logging.getLogger("urllib3.connectionpool").addFilter(redact_keys)
    if args.log_file:
        fh = logging.FileHandler(args.log_file, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(fh)
    log.info("standing data (routes, airports, airlines): %s", args.standing_data)
    http = Http(rate=args.rate, rate_max=args.rate_max)
    schedule = None
    if args.no_schedule:
        pass
    elif args.airport != "TLV":
        log.info("flight board is TLV-only; distant %s flights are followed via route DB only",
                 args.airport)
    else:
        airline_map = dict(AIRLINE_ICAO)
        if args.airline_map:
            with open(args.airline_map, encoding="utf-8") as f:
                airline_map.update({k.upper(): v.upper() for k, v in json.load(f).items()})
        schedule = Schedule(http, airline_map, args.schedule_refresh, args.schedule_window)
    monitor = Monitor(args, Notifier(args, http), http, schedule)
    if os.environ.get("AVSTACK_KEY", "").strip() and schedule:
        monitor.avstack = AvStack(http, os.environ["AVSTACK_KEY"].strip())
        log.info("aviationstack on: the aircraft of the board's %s arrivals, once a day", "/".join(AVSTACK_AIRLINES))
    monitor.load_state()
    feeder = Feeder() if args.feeder or args.feeder_shadow else None
    if args.feeder:
        if feeder.on:
            monitor.feeder = feeder
            log.info("private feeder on: merged into the local poll")
        else:
            log.info("private feeder off: FEEDER1_URL / FEEDER1_ID / FEEDER1_KEY not in the environment")
    if args.feeder_shadow:
        monitor.shadow = FeederShadow(args.feeder_shadow, args.lat, args.lon, feeder)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log.info("watching %s (%s) r=%.0fnm every %.0fs via %s, code %s",
             args.airport, args.icao, args.radius, args.interval, args.provider, code_version())
    tg = monitor.notifier  # said at the start: unset (not exported) variables otherwise fail silently
    missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", tg.tg_token), (tg.tg_var, tg.tg_chat)) if not v]
    telegram = ("Telegram off (" + ", ".join(missing) + " not in the environment)" if missing else
                "Telegram on" + (", without " + ", ".join(sorted(tg.tg_skip)) if tg.tg_skip else ""))
    log.info(telegram)
    local_host = PROVIDERS[args.provider]["base"].split("/")[2]
    try:
        run(args, monitor, http, local_host, telegram)
    finally:
        monitor.save_state()
        if monitor.shadow:
            monitor.shadow.close()


def run(args, monitor: "Monitor", http: Http, local_host: str, telegram: str) -> None:
    """The poll loop (main)."""
    backoff, counted = 0.0, False
    while True:
        started, ok = time.monotonic(), False
        wait = http.budget(local_host).cooling()
        if 0 < wait < args.interval / 2:  # cooldown ends just after this tick: wait, don't skip it
            time.sleep(wait)
        try:
            monitor.poll()
            st = monitor.stats
            log.info("%d local | %d followed globally (%d hot, %d only for lost contact) | %d scheduled flights | "
                     "budget %.1f req/min", st["local"], st["followed"], st["hot"], st["followed_lost"],
                     st["scheduled"], st["rate"])
            if not args.verbose and not counted:
                counted = True
                print(f"{time.strftime('%H:%M:%S')}  watching {args.airport}: {st['local']} aircraft within "
                      f"{args.radius:.0f} nm, {st['scheduled']} scheduled flights; {telegram}", flush=True)
            backoff, ok = 0.0, True
            monitor.save_state(periodic=True)
        except Throttled as e:
            # Cooling down after a 429: skip this cycle's local poll but keep the --interval
            # cadence; the Budget's jittered cooldown decides when requests resume.
            log.info("local poll skipped - %s", e)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else "?"
            if code != 429:  # on 429 the Budget has already set a jittered cooldown
                backoff = min(max(backoff * 2, args.interval), 300)
                log.error("HTTP %s from %s - backing off %.0fs", code, args.provider, backoff)
            if code in (401, 403):
                others = [p for p in PROVIDERS if p != args.provider]
                log.error("%s refuses access (some feeds are now feeder-only). "
                          "Try --provider %s", args.provider, " or --provider ".join(others))
        except (requests.RequestException, ValueError) as e:
            backoff = min(max(backoff * 2, args.interval), 300)
            log.error("fetch failed: %s - backing off %.0fs", e, backoff)
        if monitor.shadow:  # after the poll's own work: never delays an alert
            monitor.shadow.tick(monitor, ok)
        if args.once:
            break
        time.sleep(max(0.0, args.interval - (time.monotonic() - started)) + backoff)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
