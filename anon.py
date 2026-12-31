"""What the public may see of who an aircraft is: an MSCLO id that is worth nothing after a day.

Nothing MSCLO publishes has a registration or an ICAO address in it. Each aircraft gets an id made by hashing its internal
identifier (ICAO address, registration and type; Forecaster.uid) with a secret random salt. The salt is replaced with a new random one at
4 am Eastern every day and the old one is overwritten, so ids from different days can't be matched to each other, and nobody, this
server included, can work out afterwards which aircraft an old id was.

The salt has to stay secret while it's in use: there are few enough aircraft to try them all. It is only in memory and in
id_salt.json (readable by the forecaster's user alone; never commit it or back it up), which is there so a restart doesn't change the ids.

The same rules for the other fields that say who an aircraft is:
  call sign   only an airline-style one (DAL1482). A private aircraft's is usually its registration, so it's left out.
              For aircraft on the LADD list it's always left out (AdsbOnly.public_call).
  squawk      only the emergency codes. Any other could be looked up on a site that shows registrations.
"""
from __future__ import annotations
import datetime, hashlib, json, logging, os, re, threading, time
from zoneinfo import ZoneInfo

ROTATE_HOUR = 4
EASTERN = ZoneInfo("America/New_York")
EMERGENCY_SQUAWKS = ("7500", "7600", "7700")
AIRLINE_CALL = re.compile(r"[A-Z]{3}[0-9][0-9A-Z]{0,4}")


def salt_day(now) -> str:
    """The day a salt belongs to: it starts at 4 am Eastern."""
    local = datetime.datetime.fromtimestamp(now, EASTERN).replace(tzinfo=None)
    return (local - datetime.timedelta(hours=ROTATE_HOUR)).date().isoformat()


def public_call(call, reg=None):
    """A call sign as published, or None if it is, or could be, a registration."""
    call = (call or "").strip().upper()
    if not AIRLINE_CALL.fullmatch(call) or call == re.sub(r"[^A-Z0-9]", "", (reg or "").upper()):
        return None
    return call


def public_squawk(squawk):
    return squawk if squawk in EMERGENCY_SQUAWKS else None


class Anonymizer:
    def __init__(self, path=None, clock=time.time):
        """path: where the salt is kept across restarts; None = memory only."""
        self.path = path
        self.lock = threading.Lock()
        self.version = 0                     # goes up with every new salt: whatever was made with the old one has to be made again
        self.day, self.salt = "", b""
        if path:
            self._load()
        self.roll(clock())

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            salt = bytes.fromhex(d["salt"])
            if len(salt) == 32:
                self.day, self.salt = str(d["day"]), salt
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            logging.warning("ids: could not read %s (%s): starting with a new salt", self.path, type(e).__name__)

    def roll(self, now) -> int:
        """Change the salt if it's time to. Call before writing anything public. Returns the version."""
        day = salt_day(now)
        with self.lock:
            if day != self.day:
                self.day, self.salt = day, os.urandom(32)
                self.version += 1
                self._save()
                logging.info("ids: new salt for %s", day)
            return self.version

    def _save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        try:
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump({"day": self.day, "salt": self.salt.hex()}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            logging.warning("ids: could not save %s (%s): ids will change at the next restart", self.path, e)
            try:
                os.remove(self.path)         # yesterday's must not stay
            except OSError:
                pass

    def id(self, uid: str) -> str:
        """16 hex digits, so it can't be taken for an ICAO address (6)."""
        return hashlib.blake2b(uid.encode(), key=self.salt, digest_size=8).hexdigest()
