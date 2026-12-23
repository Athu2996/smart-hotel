#!/usr/bin/env python3
"""Smart Hotel autopilot.

Runs a 20-room hotel by itself through the hotel API:
  - gives every arriving guest a free, clean, suitable room
  - follows booking comments (floor, accessibility, bigger room, ...)
  - keeps rooms clean with 2 cleaners
  - answers guest messages and sends the repair person
  - handles the mid-day notice (vacate / clean / block rooms by a deadline)

Run:  python hotel.py        (key is read from .env or the HOTEL_KEY variable)
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

from brain import classify_message, parse_comment, parse_notice, to_min, hhmm

ROOT = Path(__file__).resolve().parent
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)


def load_env():
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
BASE = os.environ.get("HOTEL_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1")
KEY = os.environ.get("HOTEL_KEY", "")
RANK = {"single": 0, "double": 1, "family": 2}
MIN_GAP = 0.24          # seconds between requests (limit is 5 per second)
PREASSIGN_LEAD = 60     # hotel minutes before arrival that we fix a room
MSG_HOLD = 75           # hotel minutes an ordinary message may wait for a reviewed answer
RUN_ID = time.strftime("%Y%m%d_%H%M%S")


def truthy(v):
    return v is True or str(v).strip().lower() in ("true", "1", "yes", "y")


def room_id(v):
    if isinstance(v, dict):
        v = v.get("room") or v.get("id") or v.get("number")
    if v in (None, "", 0, "0", "null", "None"):
        return None
    return str(v).strip()


def as_list(data, key):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get(key), list):
            return data[key]
        for v in data.values():
            if isinstance(v, list):
                return v
    return []


class Log:
    def __init__(self):
        self.f = open(LOGS / f"run_{RUN_ID}.log", "a", encoding="utf-8")
        self.raw = open(LOGS / f"raw_{RUN_ID}.jsonl", "a", encoding="utf-8")
        self.now = None

    def __call__(self, *parts):
        line = f"[{hhmm(self.now)}] " + " ".join(str(p) for p in parts)
        try:
            print(line, flush=True)
        except Exception:
            print(line.encode("ascii", "replace").decode(), flush=True)
        self.f.write(line + "\n")
        self.f.flush()

    def dump(self, kind, obj):
        self.raw.write(json.dumps({"kind": kind, "at": hhmm(self.now), "data": obj}, default=str) + "\n")
        self.raw.flush()


class Api:
    """Careful client for an old, flaky system: rate limit, retries, timeouts."""

    def __init__(self, log):
        self.log = log
        self.s = requests.Session()
        self.s.headers.update({"Authorization": "Bearer " + KEY, "Accept": "application/json"})
        self.last = 0.0
        self.now = None      # hotel time in minutes
        self.today = None

    def call(self, method, path, body=None, tries=4):
        for attempt in range(tries):
            gap = MIN_GAP - (time.time() - self.last)
            if gap > 0:
                time.sleep(gap)
            self.last = time.time()
            try:
                r = self.s.request(method, BASE + path, json=body, timeout=10)
            except requests.RequestException as e:
                self.log(f"  ! {method} {path} network error: {type(e).__name__}; retry {attempt + 1}")
                time.sleep(0.4 * (attempt + 1))
                continue
            try:
                data = r.json()
            except ValueError:
                data = {"_text": r.text[:300]}
            if isinstance(data, dict) and data.get("hotel_time") is not None:
                m = to_min(data["hotel_time"])
                if m is not None:
                    self.now = m
                    self.log.now = m
                d = re.search(r"\d{4}-\d{2}-\d{2}", str(data["hotel_time"]))
                if d:
                    self.today = d[0]
            if r.status_code == 429:
                wait = 1.0
                try:
                    wait = min(3.0, float(r.headers.get("Retry-After", 1)))
                except ValueError:
                    pass
                self.log(f"  ! rate limited on {path}; waiting {wait}s")
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                self.log(f"  ! {method} {path} -> {r.status_code}; retry {attempt + 1}")
                time.sleep(0.4 * (attempt + 1))
                continue
            return r.status_code, data
        return None, None

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body):
        code, data = self.call("POST", path, body)
        self.log.dump("post", {"path": path, "body": body, "code": code, "resp": data})
        return code, data


class Hotel:
    def __init__(self):
        self.log = Log()
        self.api = Api(self.log)
        self.rooms = {}          # room -> {floor,type,occ,clean,cleaner}
        self.bk = {}             # booking_id -> booking
        self.cursor = 0
        self.seen = set()
        self.msgs = []           # messages waiting for a reply
        self.repairs = []        # rooms waiting for the repair person
        self.repair_active = None
        self.repair_started = 0
        self.directives = []     # active notices: rooms to vacate/clean/block
        self.manual_mtime = 0
        self.manual = []
        self.clean_req = {}      # room -> hotel minute we sent a cleaner
        self.dirty_since = {}
        self.cool = {}           # action cooldowns (real time)
        self.need_bookings = False
        self.last_bookings = -999
        self.samples = set()
        self.warned = set()
        self.human = {}          # message_id -> reviewed reply (replies.json)
        self.human_mtime = 0
        self.overrides = {}      # booking_id -> room wishes typed in by a human (overrides.json)
        self.over_mtime = 0
        self.handled = set()     # message ids already answered (survives a restart)
        hf = LOGS / "handled.json"
        if hf.exists() and time.time() - hf.stat().st_mtime < 45 * 60:
            try:
                self.handled = set(json.loads(hf.read_text(encoding="utf-8")))
            except ValueError:
                pass

    def load_human_replies(self):
        f = ROOT / "replies.json"
        try:
            mt = f.stat().st_mtime
        except OSError:
            return
        if mt == self.human_mtime:
            return
        self.human_mtime = mt
        try:
            self.human = {str(k): v for k, v in json.loads(f.read_text(encoding="utf-8")).items()}
        except Exception as ex:
            self.log(f"  ! replies.json is not valid: {ex!r}")

    def load_overrides(self):
        f = ROOT / "overrides.json"
        try:
            mt = f.stat().st_mtime
        except OSError:
            return
        if mt == self.over_mtime:
            return
        self.over_mtime = mt
        try:
            self.overrides = {str(k): v for k, v in json.loads(f.read_text(encoding="utf-8")).items()}
            self.log(f"overrides loaded: {self.overrides}")
        except Exception as ex:
            self.log(f"  ! overrides.json is not valid: {ex!r}")

    # ------------------------------------------------------------ helpers
    @property
    def now(self):
        return self.api.now if self.api.now is not None else 6 * 60

    def sample(self, name, data):
        if name not in self.samples:
            self.samples.add(name)
            (LOGS / f"sample_{name}.json").write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")

    def warn_once(self, key, *msg):
        if key not in self.warned:
            self.warned.add(key)
            self.log(*msg)

    def cooling(self, key, secs):
        if time.time() < self.cool.get(key, 0):
            return True
        self.cool[key] = time.time() + secs
        return False

    def find_booking(self, occ):
        if occ is None:
            return None
        if isinstance(occ, dict):
            occ = occ.get("booking_id") or occ.get("guest") or occ.get("name")
        key = str(occ).strip()
        if key in self.bk:
            return self.bk[key]
        for b in self.bk.values():
            if b["st"] in ("staying", "waiting", "expected") and str(b.get("guest", "")).strip().lower() == key.lower():
                return b
        return None

    def cons(self, b):
        ov = self.overrides.get(b["id"])
        key = (b.get("comment"), json.dumps(ov, sort_keys=True))
        if b.get("_cons_for") != key:
            c = parse_comment(b.get("comment"))
            if isinstance(ov, dict):          # a human read this comment and decided
                c = parse_comment("")
                c["floors"] = {int(x) for x in ov["floors"]} if ov.get("floors") else None
                c["not_floors"] = {int(x) for x in ov.get("not_floors", [])}
                c["room"] = str(ov["room"]) if ov.get("room") else None
                c["min_rank"] = int(ov.get("min_rank", 0))
                c["min_up"] = bool(ov.get("min_up"))
                c["prefer"] = ov.get("prefer")
                c["together"] = bool(ov.get("together"))
            b["_cons"] = c
            b["_cons_for"] = key
            if any([c["floors"], c["not_floors"], c["room"], c["not_rooms"], c["min_up"], c["min_rank"], c["prefer"], c["together"]]):
                shown = {k: (sorted(v) if isinstance(v, set) else v) for k, v in c.items() if v}
                self.log(f"  comment {b['id']} {b.get('guest')}: \"{b.get('comment')}\" -> {shown}")
        return b["_cons"]

    def mates(self, b):
        """Other bookings this guest wants to be near (same surname or named in the comment)."""
        text = str(b.get("comment") or "").lower()
        last = str(b.get("guest") or "").lower().split()[-1:] or [""]
        out = []
        for o in self.bk.values():
            if o is b or o["st"] in ("gone", "cancelled") or not o.get("room"):
                continue
            names = [n for n in str(o.get("guest") or "").lower().split() if len(n) > 2]
            if (names and names[-1] == last[0]) or any(re.search(r"\b" + re.escape(n) + r"\b", text) for n in names) \
                    or str(o["id"]).lower() in text:
                out.append(o)
        return out

    def blocked(self, r):
        return any(r in d["rooms"] and self.now < d["until"] for d in self.directives + self.manual)

    def score(self, b, r, relax=False):
        """Lower is better. None means the room does not suit this booking."""
        room = self.rooms[r]
        rk = RANK.get(room["type"], 0)
        need = RANK.get(b.get("type"), 0)
        if rk < need:
            return None
        if b.get("step_free") and room["floor"] != 1:
            return None
        c = self.cons(b)
        viol = 0
        if c["floors"] and room["floor"] not in c["floors"]:
            viol += 1
        if room["floor"] in c["not_floors"]:
            viol += 1
        if c["room"] and c["room"] != r and c["room"] in self.rooms:
            viol += 1
        if r in c["not_rooms"]:
            viol += 1
        want = max(c["min_rank"], min(2, need + 1) if c["min_up"] else 0)
        if rk < want:
            viol += 1
        if viol and not relax:
            return None
        s = viol * 50 + max(0, rk - max(need, want)) * 10
        wants_f1 = b.get("step_free") or (c["floors"] and 1 in c["floors"])
        if room["floor"] == 1 and not wants_f1:
            s += 4          # keep floor 1 for guests who need it
        if c["prefer"] == "high":
            s += (4 - room["floor"]) * 3
        elif c["prefer"] == "low":
            s += (room["floor"] - 1) * 3
        if c["together"]:
            ms = self.mates(b)
            if ms:
                s += 8
                for o in ms:
                    orr = self.rooms.get(o["room"])
                    if orr and orr["floor"] == room["floor"]:
                        s -= 8
                        if abs(int(o["room"]) - int(r)) == 1:
                            s -= 3
                        break
        return s

    def pick(self, b, max_over=2, relax=False, dirty=False, skip=()):
        """Best room for a booking. dirty=True looks at dirty free rooms (to plan cleaning)."""
        best, best_s = None, None
        for r, room in self.rooms.items():
            if r in skip or r == b.get("room") or self.blocked(r):
                continue
            if room["occ"] is not None or room["cleaner"]:
                if not (dirty and room["cleaner"] and room["occ"] is None):
                    continue
            if bool(room["clean"]) == dirty:
                continue
            holder = self.reserved.get(r)
            if holder and holder != b["id"]:
                continue
            s = self.score(b, r, relax)
            if s is None:
                continue
            if RANK.get(room["type"], 0) - RANK.get(b.get("type"), 0) > max_over and not self.cons(b)["min_up"] \
                    and not self.cons(b)["min_rank"]:
                continue
            s = s * 1000 - int(r)      # tie-break: higher room number first
            if best_s is None or s < best_s:
                best, best_s = r, s
        return best

    # ------------------------------------------------------------ reading
    def refresh_rooms(self):
        code, data = self.api.get("/rooms")
        if code != 200:
            return False
        self.sample("rooms", data)
        for x in as_list(data, "rooms"):
            r = room_id(x.get("room"))
            if not r:
                continue
            typ = str(x.get("type") or "").lower()
            if typ not in RANK:
                typ = {"1": "single", "2": "single", "3": "double", "4": "double", "5": "family"}.get(r[-1], "single")
            try:
                floor = int(x.get("floor"))
            except (TypeError, ValueError):
                floor = int(r[0])
            occ = x.get("occupied_by")
            if occ in ("", False, 0):
                occ = None
            room = {"floor": floor, "type": typ, "occ": occ, "clean": truthy(x.get("clean")),
                    "cleaner": truthy(x.get("cleaner_inside"))}
            self.rooms[r] = room
            if room["clean"]:
                self.dirty_since.pop(r, None)
                self.clean_req.pop(r, None)
            else:
                self.dirty_since.setdefault(r, self.now)
        # the room list is the truth about who is where
        for r, room in self.rooms.items():
            if room["occ"] is None:
                continue
            b = self.find_booking(room["occ"])
            if not b:
                self.need_bookings = True
                continue
            if time.time() - b.get("_assigned_real", 0) < 2.5:
                continue
            if b["st"] in ("gone", "cancelled"):
                continue
            if b.get("room") != r:
                b["room"] = r
            if b["st"] == "waiting" or (b["st"] == "expected" and not self.started):
                b["st"] = "staying"
        return True

    def st_from(self, status):
        s = str(status or "").lower().replace("-", "_").replace(" ", "_")
        if "cancel" in s:
            return "cancelled"
        if any(k in s for k in ("checked_out", "depart", "left", "no_show", "gone", "complete")):
            return "gone"
        if any(k in s for k in ("checked_in", "staying", "in_house", "arrived", "occup", "current", "inhouse")):
            return "staying"
        return "expected"

    def upsert(self, raw, source):
        if not isinstance(raw, dict):
            return None
        bid = raw.get("booking_id", raw.get("id"))
        if bid is None:
            return None
        bid = str(bid)
        b = self.bk.get(bid)
        new = b is None
        if new:
            b = {"id": bid, "guest": None, "type": "single", "children": 0, "step_free": False, "nights": 1,
                 "status": None, "room": None, "comment": None, "arrival": None, "checkout": None,
                 "st": "expected", "arrived_at": None}
            self.bk[bid] = b
        fresh = new or source == "event" or b.get("_stub")
        b.pop("_stub", None) if raw.get("guest") else None

        def put(key, val):
            if fresh or b.get(key) is None:
                b[key] = val

        if "guest" in raw:
            put("guest", raw["guest"])
        if "room_type" in raw and str(raw["room_type"]).lower() in RANK:
            put("type", str(raw["room_type"]).lower())
        if "children" in raw:
            put("children", raw["children"])
        if "step_free" in raw and fresh:
            b["step_free"] = truthy(raw["step_free"])
        if "nights" in raw:
            put("nights", raw["nights"])
        if "comment" in raw and fresh:
            b["comment"] = raw["comment"]
        if "arrival_time" in raw and raw["arrival_time"] is not None and fresh:
            b["arrival"] = to_min(raw["arrival_time"])
        if "checkout_due" in raw and raw["checkout_due"] is not None and fresh:
            m = to_min(raw["checkout_due"])
            d = re.search(r"\d{4}-\d{2}-\d{2}", str(raw["checkout_due"]))
            if d and self.api.today and d[0] != self.api.today:
                m = None      # leaves on another day
            b["checkout"] = m
        if "room" in raw and fresh and b["st"] not in ("staying",):
            b["room"] = room_id(raw["room"])
        if "status" in raw:
            b["status"] = raw["status"]
            st = self.st_from(raw["status"])
            if new:
                b["st"] = st
                if st == "staying" and not b["room"]:
                    b["st"] = "waiting"
                    b["arrived_at"] = self.now
            elif st == "cancelled" and source == "event":
                b["st"] = "cancelled"
        return b

    def refresh_bookings(self):
        code, data = self.api.get("/bookings")
        if code != 200:
            return
        self.sample("bookings", data)
        self.last_bookings = self.now
        self.need_bookings = False
        for raw in as_list(data, "bookings"):
            self.upsert(raw, "report")
        # the report comes in pages
        pages = data.get("pages", 1) if isinstance(data, dict) else 1
        try:
            pages = int(pages)
        except (TypeError, ValueError):
            pages = 1
        for p in range(2, min(pages, 20) + 1):
            code, more = self.api.get(f"/bookings?page={p}")
            if code != 200:
                self.need_bookings = True
                continue
            self.sample(f"bookings_p{p}", more)
            for raw in as_list(more, "bookings"):
                self.upsert(raw, "report")

    def poll_events(self):
        for _ in range(6):       # drain a backlog, 50 at a time
            code, data = self.api.get(f"/events?after={self.cursor}")
            if code != 200:
                return
            self.sample("events", data)
            evs = as_list(data, "events")
            for e in evs:
                eid = e.get("event_id")
                if eid in self.seen:
                    continue
                self.seen.add(eid)
                self.log.dump("event", e)
                try:
                    self.on_event(e)
                except Exception as ex:          # one odd event must not stop the hotel
                    self.log(f"  ! event {eid} failed: {ex!r}")
            nxt = data.get("next") if isinstance(data, dict) else None
            if nxt is None and evs:
                try:
                    nxt = max(int(e.get("event_id")) for e in evs)
                except (TypeError, ValueError):
                    nxt = None
            if nxt is not None and nxt != self.cursor:
                self.cursor = nxt
            if len(evs) < 50:
                return

    def on_event(self, e):
        t = str(e.get("type") or "")
        d = e.get("data") or {}
        if not isinstance(d, dict):
            d = {"value": d}
        at = to_min(e.get("occurred_at"))
        bid = d.get("booking_id")
        b = self.bk.get(str(bid)) if bid is not None else None
        if bid is not None and b is None and t != "booking.created":
            b = self.upsert({"booking_id": bid}, "event")
            b["_stub"] = True
            self.need_bookings = True

        if t == "booking.created":
            b = self.upsert(d.get("booking") if isinstance(d.get("booking"), dict) else d, "event")
            if b:
                self.log(f"booking  {b['id']} {b['guest']} {b['type']} arr {hhmm(b['arrival'])}"
                         f"{' step-free' if b['step_free'] else ''}{' | ' + str(b['comment']) if b['comment'] else ''}")
        elif t == "booking.changed":
            ch = {}
            for k, v in d.items():
                if k == "booking_id":
                    continue
                if isinstance(v, dict) and k in ("changes", "changed", "what_changed", "fields", "booking", "new"):
                    for k2, v2 in v.items():
                        if isinstance(v2, dict) and ("to" in v2 or "new" in v2):
                            v2 = v2.get("to", v2.get("new"))
                        ch[k2] = v2
                else:
                    ch[k] = v
            ch["booking_id"] = bid
            self.upsert(ch, "event")
            self.log(f"changed  {bid} {b.get('guest') if b else ''}: { {k: v for k, v in ch.items() if k != 'booking_id'} }")
        elif t == "booking.cancelled":
            if b:
                b["st"] = "cancelled"
                b["room"] = None
            self.log(f"cancel   {bid} {b.get('guest') if b else ''}")
        elif t == "guest.arrived":
            if b and b["st"] not in ("gone", "cancelled", "staying"):
                b["arrived_at"] = at if at is not None else self.now
                b["st"] = "staying" if b.get("room") else "waiting"
            self.log(f"ARRIVED  {bid} {b.get('guest') if b else ''} -> {b.get('room') or 'needs a room' if b else '?'}")
        elif t == "guest.checked_out":
            r = room_id(d.get("room")) or (b.get("room") if b else None)
            if b:
                b["st"] = "gone"
                b["room"] = None
            if r:
                self.dirty_since.setdefault(r, at if at is not None else self.now)
            self.log(f"checkout {bid} {b.get('guest') if b else ''} left room {r}")
        elif t == "message.received":
            if str(d.get("message_id")) in self.handled:
                return
            self.msgs.append({"id": d.get("message_id"), "bid": str(bid) if bid is not None else None,
                              "text": str(d.get("text") or ""), "at": at, "tries": 0})
        elif t == "cleaning.finished":
            r = room_id(d.get("room"))
            self.clean_req.pop(r, None)
            self.log(f"cleaned  {r}")
        elif t == "repair.finished":
            r = room_id(d.get("room"))
            if self.repair_active == r:
                self.repair_active = None
            self.log(f"repaired {r}")
        elif t == "notice":
            text = str(d.get("text") or d)
            self.log("=" * 70)
            self.log(f"NOTICE: {text}")
            nd = parse_notice(text, at if at is not None else self.now, list(self.rooms) or None)
            if nd:
                self.directives.append(nd)
                self.log(f"NOTICE PLAN: rooms {nd['rooms']} empty={nd['empty']} clean={nd['clean']} "
                         f"by {hhmm(nd['deadline'])} until {hhmm(nd['until'])}")
            else:
                self.log("NOTICE NOT UNDERSTOOD - needs a human: write directives.json or call the API by hand")
            self.log("=" * 70)
        else:
            if b and re.search(r"left|gave_up|walk|no_show|departed", t):
                b["st"] = "gone"
                b["room"] = None
            self.log(f"event    {t} {d}")

    # ------------------------------------------------------------ acting
    def assign(self, b, r, why):
        code, data = self.api.post("/assign", {"booking_id": self.raw_id(b["id"]), "room": self.raw_room(r)})
        if code is not None and 200 <= code < 300:
            self.log(f"ASSIGN   {b['id']} {b['guest']} ({b['type']}) -> room {r}  [{why}]")
            b["room"] = r
            b["_assigned_real"] = time.time()
            self.reserved[r] = b["id"]
            return True
        self.log(f"  ! assign {b['id']} -> {r} failed: {code} {data}")
        return False

    def raw_id(self, bid):
        return int(bid) if self.int_ids and str(bid).isdigit() else bid

    def raw_room(self, r):
        return int(r) if self.int_rooms else r

    def load_manual(self):
        f = ROOT / "directives.json"
        try:
            mt = f.stat().st_mtime
        except OSError:
            self.manual = []
            return
        if mt == self.manual_mtime:
            return
        self.manual_mtime = mt
        try:
            out = []
            for d in json.loads(f.read_text(encoding="utf-8")):
                dl = to_min(d.get("deadline")) or self.now
                out.append({"rooms": [str(r) for r in d.get("rooms", [])], "deadline": dl,
                            "until": to_min(d.get("until")) or 22 * 60, "empty": d.get("empty", True),
                            "clean": d.get("clean", True), "text": "manual"})
            self.manual = out
            self.log(f"manual directives loaded: {out}")
        except Exception as ex:
            self.log(f"  ! directives.json is not valid: {ex!r}")

    def tick_directives(self):
        self.load_manual()
        self.urgent_clean = []
        self.move_need = []
        for d in self.directives + self.manual:
            if self.now >= d["until"]:
                continue
            for r in d["rooms"]:
                room = self.rooms.get(r)
                if not room:
                    continue
                for b in self.bk.values():        # bookings not yet in the room go elsewhere
                    if b.get("room") == r and b["st"] in ("expected", "waiting"):
                        b["room"] = None
                if room["occ"] is not None and d["empty"]:
                    b = self.find_booking(room["occ"])
                    if not b:
                        self.warn_once(("nob", r), f"  ! room {r} occupied by unknown '{room['occ']}'")
                        self.need_bookings = True
                        continue
                    co = b.get("checkout")
                    if co is not None and co + 10 <= d["deadline"] - 45 and self.now < co + 15:
                        self.warn_once(("co", r), f"  notice: {b['guest']} in {r} checks out at {hhmm(co)}, no move needed")
                        continue
                    tgt = self.pick(b) or self.pick(b, relax=True)
                    if tgt:
                        if self.assign(b, tgt, f"MOVE out of {r} for notice"):
                            b["st"] = "staying"
                            room["occ"] = None
                            room["clean"] = False
                            self.rooms[tgt]["occ"] = b["id"]
                            self.dirty_since.setdefault(r, self.now)
                    else:
                        self.move_need.append(b)
                        self.warn_once(("nomove", r, self.now // 10), f"  notice: no clean room yet to move {b['guest']} out of {r}")
                if room["occ"] is None and not room["clean"] and d["clean"]:
                    self.urgent_clean.append(r)

    def tick_assign(self):
        self.clean_need = list(self.move_need)
        cands = []
        for b in self.bk.values():
            if b["st"] == "waiting":
                cands.append(b)
            elif b["st"] == "expected" and b.get("arrival") is not None and b["arrival"] - self.now <= PREASSIGN_LEAD:
                cands.append(b)
        cands.sort(key=lambda b: (b["st"] != "waiting", b.get("arrival") or 0, not b.get("step_free"),
                                  -RANK.get(b["type"], 0)))
        for b in cands:
            r = b.get("room")
            if r:
                room = self.rooms.get(r)
                ok = room and room["clean"] and not room["cleaner"] and not self.blocked(r) \
                    and (room["occ"] is None or self.find_booking(room["occ"]) is b) \
                    and self.score(b, r, relax=bool(b.get("_relaxed"))) is not None
                if ok:
                    if b["st"] == "waiting":
                        b["st"] = "staying"
                    continue
                self.log(f"  room {r} no longer fits {b['id']} {b['guest']}; choosing again")
                b["room"] = None
                self.reserved.pop(r, None)
            waiting = b["st"] == "waiting"
            waited = self.now - (b.get("arrived_at") or self.now) if waiting else 0
            if waiting and waited > 31:          # they have given up and left
                b["st"] = "gone"
                self.log(f"  {b['guest']} waited too long and left")
                continue
            lead = (b.get("arrival") or self.now) - self.now
            over = 2 if (waiting and waited >= 8) else 1 if (waiting or lead <= 10) else 0
            r = self.pick(b, max_over=over)
            relaxed = False
            if not r and waiting and waited >= 15:
                r = self.pick(b, max_over=2, relax=True)
                relaxed = bool(r)
            if r and self.assign(b, r, "waiting guest" if waiting else f"arrives {hhmm(b.get('arrival'))}"):
                b["_relaxed"] = relaxed
                if waiting:
                    b["st"] = "staying"
                    self.rooms[r]["occ"] = b["id"]
            elif not r:
                self.clean_need.append(b)
                if waiting:
                    self.warn_once(("wait", b["id"], self.now // 5),
                                   f"  {b['guest']} ({b['type']}) is waiting {waited} min: no suitable clean room yet")
        # look further ahead so the right rooms get cleaned first
        later = [b for b in self.bk.values() if b["st"] == "expected" and not b.get("room") and b not in self.clean_need
                 and b.get("arrival") is not None and b["arrival"] - self.now <= 180]
        later.sort(key=lambda b: b["arrival"])
        self.clean_need += later

    def tick_clean(self):
        busy = sum(1 for r, room in self.rooms.items()
                   if room["cleaner"] or (r in self.clean_req and not room["clean"] and self.now - self.clean_req[r] < 40))
        slots = 2 - busy
        if slots <= 0:
            return

        def cleanable(r):
            room = self.rooms[r]
            return room["occ"] is None and not room["clean"] and not room["cleaner"] and \
                not (r in self.clean_req and self.now - self.clean_req[r] < 40)

        order = [r for r in self.urgent_clean if cleanable(r)]
        claimed = set(order)
        # clean rooms that are free for waiting / soon-arriving guests; spare ones in the pipeline count
        spare = [r for r, room in self.rooms.items() if room["occ"] is None and not self.blocked(r)
                 and r not in self.reserved and (room["clean"] or room["cleaner"] or r in self.clean_req)]
        for b in self.clean_need:
            fit = [r for r in spare if self.score(b, r) is not None]
            if fit and b["st"] != "waiting" and b not in self.move_need:
                fit.sort(key=lambda r: self.score(b, r))
                spare.remove(fit[0])
                continue
            r = self.pick(b, dirty=True, skip=claimed) or self.pick(b, dirty=True, relax=True, skip=claimed)
            if r:
                if cleanable(r):
                    order.append(r)
                claimed.add(r)
        rest = [r for r in self.rooms if cleanable(r) and r not in claimed]
        rest.sort(key=lambda r: self.dirty_since.get(r, self.now))
        order += rest
        for r in order:
            if slots <= 0:
                break
            if self.cooling(("clean", r), 1.5):
                continue
            code, data = self.api.post("/clean", {"room": self.raw_room(r)})
            if code is not None and 200 <= code < 300:
                self.clean_req[r] = self.now
                self.rooms[r]["cleaner"] = True
                slots -= 1
                self.log(f"CLEAN    room {r}" + ("  [notice]" if r in self.urgent_clean else ""))
            else:
                self.log(f"  ! clean {r} refused: {code} {data}")
                if code == 409 or (isinstance(data, dict) and re.search(r"cleaner|busy|available", str(data).lower())):
                    break

    def tick_messages(self):
        if not self.msgs:
            return
        for m in self.msgs:
            if "cls" not in m:
                b = self.bk.get(m["bid"]) if m["bid"] else None
                m["cls"] = classify_message(m["text"], b, self.now)
        # A human (or an AI helper) may put a reviewed answer in replies.json; ordinary messages
        # wait a short while for that, urgent ones are answered at once.
        self.load_human_replies()
        ready = [m for m in self.msgs if str(m["id"]) in self.human or m["cls"]["safety"]
                 or self.now - (m["at"] if m["at"] is not None else self.now) >= MSG_HOLD]
        for m in self.msgs:
            if not m.get("shown"):
                m["shown"] = True
                bb = self.bk.get(m["bid"]) if m["bid"] else None
                self.log(f"PENDING  {m['id']} from {bb.get('guest') if bb else m['bid']} (room {bb.get('room') if bb else None}, "
                         f"{bb.get('st') if bb else '?'}): \"{m['text']}\" | rules: {m['cls']['topics']} "
                         f"esc={m['cls']['escalate']} repair={m['cls']['repair']}")
        if not ready:
            return
        ready.sort(key=lambda m: (not m["cls"]["safety"], m["at"] or 0))
        m = ready[0]
        self.msgs.remove(m)
        cls = m["cls"]
        b = self.bk.get(m["bid"]) if m["bid"] else None
        room = b.get("room") if b and b["st"] == "staying" else None
        h = self.human.get(str(m["id"]))
        if h:
            topics, escalate, repair = list(h["topics"]), bool(h["escalate"]), bool(h.get("repair"))
            text = h.get("text") or cls["reply"](room)
        else:
            topics, escalate, repair = cls["topics"], cls["escalate"], cls["repair"]
            text = cls["reply"](room)
        code, data = self.api.post("/reply", {"message_id": m["id"], "text": text, "topics": topics,
                                              "escalate": escalate})
        ok = code is not None and 200 <= code < 300
        self.log(f"MESSAGE  {m['id']} from {b.get('guest') if b else m['bid']} (room {room}): \"{m['text']}\"")
        self.log(f"   reply{' (reviewed)' if h else ''} topics={topics} escalate={escalate} repair={repair} -> {code}")
        if code is None and m["tries"] < 3:
            m["tries"] += 1
            self.msgs.append(m)
            return
        self.handled.add(str(m["id"]))
        (LOGS / "handled.json").write_text(json.dumps(sorted(self.handled)), encoding="utf-8")
        if not ok:
            self.log(f"  ! reply refused: {data}")
            return
        if repair and room and room not in self.repairs and room != self.repair_active:
            self.repairs.append(room)

    def tick_repairs(self):
        if self.repair_active and self.now - self.repair_started > 50:
            self.repair_active = None        # finished event was missed
        if not self.repairs or self.repair_active or self.cooling("repair", 1.5):
            return
        r = self.repairs[0]
        code, data = self.api.post("/repair", {"room": self.raw_room(r)})
        if code is not None and 200 <= code < 300:
            self.repairs.pop(0)
            self.repair_active = r
            self.repair_started = self.now
            self.log(f"REPAIR   room {r}")
        else:
            self.log(f"  ! repair {r} refused: {code} {data}")

    # ------------------------------------------------------------ main loop
    def finished(self, code, data):
        if not isinstance(data, dict):
            return False
        s = str(data.get("status", data.get("state", ""))).lower()
        return truthy(data.get("finished")) or s in ("finished", "ended", "closed", "done", "complete", "completed")

    def run(self):
        if not KEY:
            sys.exit("No key. Put HOTEL_KEY=... in the .env file.")
        self.started = False
        self.reserved = {}
        self.urgent_clean, self.move_need, self.clean_need = [], [], []
        self.int_rooms = self.int_ids = False
        self.log("waiting for a hotel day to start (start one on the interview page) ...")
        while True:
            code, data = self.api.get("/status")
            if code == 200:
                self.sample("status", data)
                if self.finished(code, data):
                    self.log(f"this day is already finished: {data}")
                    time.sleep(3)
                    continue
                break
            if code not in (409, None):
                self.log(f"status -> {code} {data}")
            time.sleep(2)
        self.log(f"day is running: {data}")

        self.refresh_bookings()
        self.refresh_rooms()
        raw_rooms = as_list(json.loads((LOGS / "sample_rooms.json").read_text(encoding="utf-8")), "rooms")
        self.int_rooms = bool(raw_rooms) and isinstance(raw_rooms[0].get("room"), int)
        raw_bk = as_list(json.loads((LOGS / "sample_bookings.json").read_text(encoding="utf-8")), "bookings") \
            if (LOGS / "sample_bookings.json").exists() else []
        self.int_ids = bool(raw_bk) and isinstance(raw_bk[0].get("booking_id"), int)
        self.log(f"{len(self.rooms)} rooms, {len(self.bk)} bookings loaded")
        self.poll_events()
        self.refresh_rooms()
        self.started = True

        tick = 0
        while True:
            t0 = time.time()
            tick += 1
            try:
                self.poll_events()
                if not self.refresh_rooms():
                    code, data = self.api.get("/status")
                    if code == 409 or self.finished(code, data):
                        self.log(f"day finished: {data}")
                        return
                if self.need_bookings or self.now - self.last_bookings >= 60:
                    self.refresh_bookings()
                self.reserved = {b["room"]: b["id"] for b in self.bk.values()
                                 if b.get("room") and b["st"] in ("expected", "waiting", "staying")}
                self.load_overrides()
                self.tick_messages()
                self.tick_directives()
                self.tick_assign()
                self.tick_clean()
                self.tick_repairs()
                if tick % 20 == 0:
                    code, data = self.api.get("/status")
                    if code == 409 or self.finished(code, data):
                        self.log(f"day finished: {data}")
                        return
                    occ = sum(1 for r in self.rooms.values() if r["occ"] is not None)
                    dirty = sum(1 for r in self.rooms.values() if not r["clean"])
                    self.log(f"-- {occ} occupied, {dirty} dirty, {len(self.msgs)} msgs queued, "
                             f"{len(self.repairs)} repairs queued")
            except Exception as ex:
                import traceback
                self.log(f"  ! loop error: {ex!r}\n{traceback.format_exc()}")
            spare = 0.45 - (time.time() - t0)
            if spare > 0:
                time.sleep(spare)


if __name__ == "__main__":
    Hotel().run()
