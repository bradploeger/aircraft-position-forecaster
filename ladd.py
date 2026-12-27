#!/usr/bin/env python3
"""
Keeps aircraft on the FAA's LADD list (Limiting Aircraft Data Displayed) out of the FAA data.

LaddGate is the one door FAA (SWIM) data comes through: swim_ingest.FlightPlanStore asks it about every flight
in every message before anything is kept, and flights of listed aircraft are dropped there. It knows an
aircraft is listed from
- the FAA's IndustryLADD list (registrations and call signs; the ICAO address of a US registration is worked
  out from it), and
- the LADD flags in the community aircraft database (tar1090-db) and in adsb.lol's answers.
Some FAA messages carry only a call sign, such as an airline-style one. So the call sign a listed aircraft is
using, learned from its own ADS-B or from an FAA message that did name the aircraft, is dropped as well.

What is learned from FAA messages is used only to drop more FAA messages. It never affects how ADS-B data is
handled: listed() answers from the lists and from ADS-B alone.

It fails closed. All FAA data is dropped unread while the FAA's list is out of date, unreadable or has gone
missing, or while there is no list of any kind. Until the FAA's list has been installed for the first time, the
community flags are enough, unless LADD_REQUIRED=1 is set.

Files
  industry_ladd.txt   read only: the FAA's list. Never commit it. A new one is picked up within a minute.
  ladd_log.jsonl      one line an hour: FAA flight messages checked and dropped, which list was in use, how many
                      aircraft had FAA data before anything showed they are listed (linked_late; it's removed at once), and
                      how many an hourly search still found on the FAA side (always 0). No aircraft are named.
  ladd_stats.json     how many different aircraft were dropped from the FAA data in the last 24 hours: one number. Which
                      ones they were is only ever in Bloom filters in memory (DropCounter), so it starts over after a restart.
                      Also how many listed aircraft were on ADS-B, hour by hour for 400 days: counts only.

Run:  python3 ladd.py          prints the figures and the latest log lines
"""
from __future__ import annotations
import os, re, json, time, hashlib, logging, sqlite3, argparse, threading

LIST_MAX_AGE_S = 45 * 86400        # a new list comes out on the first Thursday of the month (at most 35 days apart) and
                                   # has to be in use within five business days
MIN_REGISTRATIONS = 1000           # fewer than this in the file: cut short, or not the list at all
CALL_KEEP_S = 3 * 3600             # a call sign counts as a listed aircraft's this long after it was last seen using it
FLIGHT_KEEP_S = 24 * 3600          # ... and an FAA flight id this long
ADSB_HISTORY_H = 400 * 24           # hours of the count of listed aircraft on ADS-B that are kept
CHECK_EVERY_S = 60.0               # how often the list files are checked for changes
LOG_EVERY_S = 3600.0
SAVE_EVERY_S = 600.0
LADD_FLAG = 8                      # in dbFlags

N_NUMBER = re.compile(r"N[1-9](?:[0-9]{0,4}|[0-9]{0,3}[A-HJ-NP-Z]|[0-9]{0,2}[A-HJ-NP-Z]{2})")
_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"                   # no I or O
_LAST = _LETTERS + "0123456789"


def n_number_hex(reg: str) -> str:
    """ICAO address of a US registration, or "". The FAA assigns them in order: N1 is a00001, N1A a00002, ...
    (Checked against 397,000 US aircraft in tar1090-db: all but 161, which look mistyped, agree.)"""
    if not reg or not N_NUMBER.fullmatch(reg):
        return ""
    s = reg[1:]
    v = 0xA00001 + (int(s[0]) - 1) * 101711
    for i, block in enumerate((10111, 951, 35), 1):     # registrations that start with one more given digit
        if i == len(s):
            return f"{v:06x}"
        if s[i] in _LETTERS:                            # one or two letters
            v += 25 * _LETTERS.index(s[i]) + 1
            return f"{v + _LETTERS.index(s[i + 1]) + 1 if i + 1 < len(s) else v:06x}"
        v += 601 + int(s[i]) * block
    return f"{v + 1 + _LAST.index(s[4]) if len(s) == 5 else v:06x}"


def _ident(s) -> str:
    """A registration or call sign as it is compared: capitals, no hyphens or spaces."""
    return (s or "").replace("-", "").strip().upper()


class LaddList:
    """The FAA's IndustryLADD list: registrations and call signs. Any text or CSV layout: every word in the file
    counts as an entry, since a heading or an owner's name can't be mistaken for an aircraft."""
    WORD = re.compile(r"[A-Z0-9][A-Z0-9\-]{1,8}")

    def __init__(self, path=None, min_regs=MIN_REGISTRATIONS):
        self.min_regs = min_regs
        self.idents: set[str] = set()
        self.hexes: set[str] = set()
        self.regs = 0
        self.mtime = None                  # None = no usable list
        self.sha = ""
        self.problem = "not found"
        if path:
            self.load(path)

    def load(self, path):
        try:
            mtime = os.path.getmtime(path)
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return
        self.idents = {_ident(w) for w in self.WORD.findall(raw.decode("utf-8", "replace").upper())}
        self.hexes = {h for h in map(n_number_hex, self.idents) if h}
        self.regs, self.sha = len(self.hexes), hashlib.sha256(raw).hexdigest()[:16]
        if self.regs < self.min_regs:      # what is in it still counts, but it can't be relied on
            self.problem = f"has only {self.regs} registrations"
            return
        self.mtime, self.problem = mtime, ""
        logging.info("LADD list: %d registrations from %s", self.regs, path)

    def blocked(self, reg=None, callsign=None, hx=None):
        return bool((hx and hx in self.hexes) or (reg and _ident(reg) in self.idents)
                    or (callsign and _ident(callsign) in self.idents))


class DropCounter:
    """Counts the different aircraft dropped in the last 24 hours, without keeping which ones they were.

    One Bloom filter an hour remembers the aircraft seen in that hour, and the oldest of 24 is thrown away each hour.
    They are only ever in memory. Each has its own random key, and starts out with noise in it (a random quarter of its
    bits already set), so a filter can't be read back into a list of aircraft without its key, two filters can't be
    compared, and even with the key some of the aircraft found in it would be false.

    counts[hour] is how many aircraft were last seen in that hour: one seen again moves from the hour it was in to this
    one. So the counts add up to the different aircraft, and those not seen for 24 hours leave with their filter.

    A false match makes the count one too low. With 5,000 aircraft an hour that happens for fewer than 1 in 1,000, and
    for about 1 in 65 if all 30,000 listed aircraft flew in every hour."""
    BITS = 1 << 20                 # 128 KB each
    HASHES = 8
    HOURS = 24

    def __init__(self, now):
        self.since = now                       # after a restart it starts over
        self.filters: dict[int, tuple] = {}    # hour (since 1970) -> (key, bits)
        self.counts: dict[int, int] = {}

    def _roll(self, now) -> int:
        hour = int(now // 3600)
        if hour not in self.filters:
            n = self.BITS // 8
            a, b = (int.from_bytes(os.urandom(n), "little") for _ in range(2))
            self.filters[hour], self.counts[hour] = (os.urandom(16), bytearray((a & b).to_bytes(n, "little"))), 0
            for h in [h for h in self.filters if h <= hour - self.HOURS]:
                del self.filters[h], self.counts[h]
        return hour

    def _places(self, hour, aircraft):
        d = hashlib.blake2b(aircraft.encode(), key=self.filters[hour][0], digest_size=4 * self.HASHES).digest()
        return [int.from_bytes(d[i:i + 4], "little") % self.BITS for i in range(0, len(d), 4)]

    def _has(self, hour, aircraft) -> bool:
        bits = self.filters[hour][1]
        return all(bits[p >> 3] >> (p & 7) & 1 for p in self._places(hour, aircraft))

    def add(self, aircraft: str, now):
        hour = self._roll(now)
        if self._has(hour, aircraft):
            return
        before = next((h for h in sorted(self.filters, reverse=True) if h < hour and self._has(h, aircraft)), None)
        if before is not None:
            self.counts[before] = max(0, self.counts[before] - 1)
        self.counts[hour] += 1
        bits = self.filters[hour][1]
        for p in self._places(hour, aircraft):
            bits[p >> 3] |= 1 << (p & 7)

    def total(self, now) -> int:
        self._roll(now)
        return sum(self.counts.values())

    def hours(self, now) -> float:
        """How many hours the total covers."""
        return min(float(self.HOURS), (now - self.since) / 3600)


class LaddGate:
    def __init__(self, path="industry_ladd.txt", db_path="aircraft_db.sqlite", log_path="ladd_log.jsonl",
                 stats_path="ladd_stats.json", required=None, min_regs=MIN_REGISTRATIONS, clock=time.time):
        self.path, self.db_path, self.log_path, self.stats_path = path, db_path, log_path, stats_path
        self.required = os.environ.get("LADD_REQUIRED", "") in ("1", "true", "yes") if required is None else required
        self.min_regs, self.clock = min_regs, clock
        self.lock = threading.Lock()                   # taken inside FlightPlanStore.lock, never around it
        self.stores = []                               # FlightPlanStores to clean when another aircraft turns out to be listed
        self.version = 0                               # goes up whenever something new is listed, or open changes
        self.ladd = LaddList()
        self.db_hexes: set[str] = set()                # LADD flags in the aircraft database
        self.db_idents: set[str] = set()
        self._stamps = [None, None]                    # (mtime, size) of the two files when last read
        # from ADS-B
        self.flagged: dict[str, float] = {}            # ICAO address -> last seen, where adsb.lol said it's listed
        self.by_call: dict[str, float] = {}            # ... or its call sign is on the list
        # only for dropping FAA messages: call sign or flight id -> (last seen, whose)
        self.calls: dict[str, tuple] = {}
        self.flights: dict[str, tuple] = {}
        self.checked = self.dropped = self.unread = 0  # FAA flight messages since the last log line
        self.late = 0                                  # aircraft that had FAA data before anything showed they're listed
        self.found = 0                                 # listed aircraft the hourly search found on the FAA side
        self.installed = False                         # the FAA's list has been here at some time
        self.planes = DropCounter(clock())
        self.on_adsb: dict[int, list] = {}             # hour (since 1970) -> [sum, answers, most] of note_adsb's counts
        self.open, self.why = False, "starting"
        self._load_stats()
        self._last_log = self._last_save = clock()
        self._last_check = -1e18
        self.refresh(clock())

    # -- the lists
    @staticmethod
    def _stamp(path):
        try:
            st = os.stat(path)
            return st.st_mtime, st.st_size
        except OSError:
            return None

    def refresh(self, now):
        """Re-read a list that has changed, decide whether FAA data may be used, and forget what has expired."""
        changed = False
        s = self._stamp(self.path)
        if s != self._stamps[0]:
            self.ladd, self._stamps[0], changed = LaddList(self.path if s else None, self.min_regs), s, True
            if self.ladd.mtime is not None:
                if not self.installed:
                    self.installed = True
                    self.save_stats(now)               # at once, so a crash can't forget it
                self.write_log("list", now)
        s = self._stamp(self.db_path)
        if s and s != self._stamps[1]:
            try:
                con = sqlite3.connect(self.db_path)
                try:
                    rows = con.execute("SELECT hex, rkey FROM ac WHERE flags & ?", (LADD_FLAG,)).fetchall()
                finally:
                    con.close()
                self.db_hexes, self.db_idents = {r[0] for r in rows}, {r[1] for r in rows if r[1]}
                self._stamps[1], changed = s, True
            except sqlite3.Error as e:                 # being replaced: keep the flags already read
                logging.warning("LADD flags in %s not readable (%s)", self.db_path, e)
        was = self.open, self.why
        self.open, self.why = self._decide(now)
        if (self.open, self.why) != was:
            (logging.info if self.open else logging.error)("FAA data %s: %s", "in use" if self.open else "OFF", self.why)
        if self.open != was[0]:
            changed = True
            self.write_log("faa data on" if self.open else "faa data off", now)
        with self.lock:
            for d, keep in ((self.calls, CALL_KEEP_S), (self.flights, FLIGHT_KEEP_S)):
                for k in [k for k, v in d.items() if now - v[0] > keep]:
                    del d[k]
            for k in [k for k, t in self.by_call.items() if now - t > CALL_KEEP_S]:
                del self.by_call[k]
        if changed:
            with self.lock:
                self.version += 1
            for st in self.stores:
                st.purge()

    def _decide(self, now):
        """(whether FAA data may be used, why)"""
        if self.ladd.mtime is not None:
            days = (now - self.ladd.mtime) / 86400
            if days * 86400 > LIST_MAX_AGE_S:
                return False, "the FAA's LADD list is out of date: install the current one"
            return True, "the FAA's LADD list is current"
        if self.installed or self.required or self.ladd.idents:
            return False, f"the FAA's LADD list {self.path} " + ("was " if self.ladd.problem == "not found" else "") + self.ladd.problem
        if self.db_hexes:
            return True, "no FAA LADD list yet: using the community list's LADD flags"
        return False, "no LADD list of any kind yet"

    # -- who is listed: from the lists and ADS-B only
    def listed(self, hx=None, reg=None, callsign=None) -> bool:
        if hx and (hx in self.db_hexes or hx in self.flagged or hx in self.by_call):
            return True
        return (_ident(reg) in self.db_idents or _ident(callsign) in self.db_idents
                or self.ladd.blocked(reg, callsign, hx))

    def saw_adsb(self, a: dict, t: float) -> bool:
        """Whether an aircraft in adsb.lol's answer is listed. If it is, its call sign is dropped from FAA data too."""
        hx, reg, call = a.get("hex"), a.get("r"), _ident(a.get("flight"))
        if not hx:
            return False
        if int(a.get("dbFlags") or 0) & LADD_FLAG:
            new = hx not in self.flagged
            self.flagged[hx] = max(t, self.flagged.get(hx, 0))
        elif not self.listed(hx, reg):
            if not call or not self.listed(callsign=call):
                return False
            new = hx not in self.by_call               # remembered, as not every answer has the call sign
            self.by_call[hx] = t
        else:
            new = False
            if hx in self.by_call and call and self.listed(callsign=call):
                self.by_call[hx] = t
        if new:
            with self.lock:
                self.version += 1
        if call:
            with self.lock:                                # one that has expired counts as new: FAA data was let in again
                fresh = call not in self.calls or t - self.calls[call][0] > CALL_KEEP_S
                self.calls[call] = (t, hx)
                self.version += fresh
        if new or (call and fresh):
            for st in self.stores:
                st.forget(call, hx)
        return True

    # -- the door
    def refuse(self, callsign, hx="", flight_id="", reg="", active=False, now=None) -> bool:
        """Whether an FAA message about a flight has to be dropped. active: it has a position, so it's flying."""
        now = self.clock() if now is None else now
        call, reg = _ident(callsign), _ident(reg)
        with self.lock:
            known = self.flights.get(flight_id) if flight_id else None
            if self.listed(hx, reg, call) or known:
                whose = hx or n_number_hex(reg) or n_number_hex(call) or (known or ("", call))[1]
                fresh = call not in self.calls or now - self.calls[call][0] > CALL_KEEP_S
                self.calls[call] = (now, whose)
                self.version += fresh                      # after it's in: the Forecaster looks as soon as this changes
                if flight_id:
                    self.flights[flight_id] = (now, whose)
            elif call in self.calls and now - self.calls[call][0] <= CALL_KEEP_S:
                # Dropped even if the message gives some other aircraft's address: those can be wrong.
                whose = self.calls[call][1]
            elif self.open:
                return False
            else:
                self.unread += 1
                return True
            self.dropped += 1
            if active:
                self.planes.add(whose, now)
            return True

    def faa_listed(self, hx=None, callsign=None) -> bool:
        """listed(), or a call sign that a listed aircraft is using: for searching the FAA side."""
        return self.listed(hx, callsign=callsign) or _ident(callsign) in self.calls

    def count(self, checked=0, unread=0):
        with self.lock:
            self.checked += checked
            self.unread += unread

    # -- log and figures
    def note_adsb(self, n, now):
        """How many listed aircraft are in an adsb.lol answer for the whole country. Kept as a count per hour."""
        with self.lock:
            h = self.on_adsb.setdefault(int(now // 3600), [0, 0, 0])
            h[0] += n; h[1] += 1; h[2] = max(h[2], n)
            for k in [k for k in self.on_adsb if k <= now // 3600 - ADSB_HISTORY_H]:
                del self.on_adsb[k]

    def dropped_24h(self, now=None) -> int:
        """Aircraft dropped from the FAA data while flying, over 24 hours (or since the start)."""
        with self.lock:
            return self.planes.total(self.clock() if now is None else now)

    def write_log(self, event, now, **more):
        rec = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "event": event, **more,
               "faa_data": "on" if self.open else "off", "why": self.why,
               "list": {"sha256": self.ladd.sha, "registrations": self.ladd.regs,
                        "file_date": time.strftime("%Y-%m-%d", time.gmtime(self.ladd.mtime))} if self.ladd.mtime else None,
               "community_flags": len(self.db_hexes)}
        if not self.log_path:
            return
        try:
            with open(os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            logging.warning("could not write %s: %s", self.log_path, e)

    def _log_hour(self, now):
        with self.lock:
            c, d, u = self.checked, self.dropped, self.unread
            self.checked = self.dropped = self.unread = 0
        self.write_log("hour", now, messages_checked=c, messages_dropped=d, messages_not_read=u, linked_late=self.late, found_on_faa_side=self.found)
        self.found, self.late, self._last_log = 0, 0, now

    def housekeeping(self, now, search=None):
        """search() counts the listed aircraft on the FAA side; called before each hourly log line."""
        if now - self._last_check >= CHECK_EVERY_S:
            self.refresh(now)
            self._last_check = now
        if now - self._last_log >= LOG_EVERY_S:
            if search:
                self.found = search()
                if self.found:
                    logging.error("LADD: %d listed aircraft found on the FAA side", self.found)
            self._log_hour(now)
        if now - self._last_save >= SAVE_EVERY_S:
            self.save_stats(now)

    def close(self):
        now = self.clock()
        self._log_hour(now)
        self.save_stats(now)

    def stats(self) -> dict:
        with self.lock:
            return {"installed": self.installed, "on_adsb": {k: list(v) for k, v in self.on_adsb.items()},
                    "flagged": dict(self.flagged)}

    def save_stats(self, now):
        self._last_save = now
        if not self.stats_path:
            return
        tmp = self.stats_path + ".tmp"
        try:
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump({"saved": now, "dropped_24h": self.dropped_24h(now),
                           "dropped_hours": round(self.planes.hours(now), 1), **self.stats()}, f, separators=(",", ":"))
            os.replace(tmp, self.stats_path)
        except OSError as e:
            logging.warning("could not save %s: %s", self.stats_path, e)

    def _load_stats(self):
        try:
            with open(self.stats_path) as f:
                d = json.load(f)
            self.installed = bool(d.get("installed"))
            self.on_adsb = {int(k): [int(x) for x in v] for k, v in (d.get("on_adsb") or {}).items()}
            self.flagged = {str(k): float(t) for k, t in (d.get("flagged") or {}).items()}
            return d
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as e:
            logging.warning("could not read %s (%s)", self.stats_path, e)
        return {}


def report(stats_path="ladd_stats.json", log_path="ladd_log.jsonl", lines=24, now=None) -> str:
    now = time.time() if now is None else now
    out = []
    try:
        with open(stats_path) as f:
            d = json.load(f)
        out.append(f"Different listed aircraft dropped from the FAA data in the last {d['dropped_hours']:g} hours: "
                   f"{d['dropped_24h']:,}  (as of {(now - d['saved']) / 60:.0f} min ago)")
        out += ["", "Listed aircraft on ADS-B at one time:", f"  {'':17} {'Average':>8} {'Most':>6}"]
        hours = {int(k): v for k, v in d.get("on_adsb", {}).items()}
        days: dict = {}
        for h, v in hours.items():
            days.setdefault(h // 24, []).append(v)
        line = lambda t, fmt, vs: (f"  {time.strftime(fmt, time.gmtime(t)):17} "
                                   f"{sum(v[0] for v in vs) / sum(v[1] for v in vs):>8,.0f} {max(v[2] for v in vs):>6,}")
        out += [line(day * 86400, "%Y-%m-%d", days[day]) for day in sorted(days)[-14:]]
        out += [line(h * 3600, "%Y-%m-%d %H:00", [hours[h]]) for h in sorted(hours)[-24:]]
        out += [] if hours else ["  (none counted yet)"]
    except (OSError, ValueError, KeyError):
        out.append(f"No figures yet in {stats_path}")
    try:
        with open(log_path) as f:
            recs = [json.loads(x) for x in f.readlines()[-lines:]]
    except (OSError, ValueError):
        recs = []
    out += ["", f"{'Time (UTC)':17} {'Event':13} {'Checked':>10} {'Dropped':>9} {'Not read':>9} {'Late':>6} {'Found':>6}  FAA data"]
    for r in recs:
        nums = [r.get(k) for k in ("messages_checked", "messages_dropped", "messages_not_read", "linked_late", "found_on_faa_side")]
        a, b, c, l, e = ("" if v is None else f"{v:,}" for v in nums)
        out.append(f"{r['time'][:16].replace('T', ' '):17} {r['event']:13} {a:>10} {b:>9} {c:>9} {l:>6} {e:>6}  {r['faa_data']}: {r['why']}")
    return "\n".join(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Show how many listed aircraft were dropped from the FAA data, and the log")
    ap.add_argument("--stats", default="ladd_stats.json")
    ap.add_argument("--log", default="ladd_log.jsonl")
    ap.add_argument("--lines", type=int, default=24, help="log lines to show (default %(default)s)")
    args = ap.parse_args()
    print(report(args.stats, args.log, args.lines))
