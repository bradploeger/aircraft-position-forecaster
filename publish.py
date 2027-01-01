"""Publishes MSCLO's national pictures to object storage, so viewers read them from the bucket and not from this server.

What's published (all public, all gzipped with Content-Encoding: gzip, so browsers unpack them themselves):

  msclo/storms-us.bin.gz         the newest /v2/storms/us                      Cache-Control max-age=60
  msclo/clouds-us.bin.gz         the newest /v2/clouds/us                      max-age=60
  msclo/frames.json              the loop's list and motion (/v2/clouds/us/frames)   max-age=30
  msclo/frames/{id}.bin.gz       one past picture (/v2/clouds/us/at/{id})      max-age=86400, immutable
  msclo/maps/{name}.bin.gz       the newest /v2/maps/us/{name} (maps.py every 30 minutes; winds-aloft from aloft.py, water-vapor from vapor.py)   max-age=300

Uploads run one at a time on their own thread. A file that changes often (frames.json, the newest pictures) is only
sent in its newest form: if it changes again before its turn, the older copy is never sent.
"""
from __future__ import annotations
import gzip, json, logging, threading
from collections import OrderedDict

PREFIX = "msclo/"
LIVE_S, LIST_S, PAST_S, MAPS_S = 60, 30, 86400, 300


class Publisher:
    def __init__(self, store):
        self.store = store
        self._pending = OrderedDict()       # key -> ("put", data, options) or ("delete", None, None)
        self._cv = threading.Condition()
        self._saved = set()                 # past pictures whose upload has finished
        self.sent = 0

    def url(self, key=""):
        return self.store.public_url(PREFIX + key)

    # ---- what to publish

    def put(self, key, gz, max_age, immutable=False, content_type="application/octet-stream"):
        """gz: data already gzipped."""
        cc = f"public, max-age={max_age}" + (", immutable" if immutable else "")
        self._queue(key, ("put", gz, {"content_type": content_type, "public": True, "cache_control": cc, "content_encoding": "gzip"}))

    def put_json(self, key, doc, max_age):
        self.put(key, gzip.compress(json.dumps(doc, separators=(",", ":")).encode(), 6), max_age, content_type="application/json")

    def delete(self, key):
        self._queue(key, ("delete", None, None))

    def storms(self, gz):
        self.put("storms-us.bin.gz", gz, LIVE_S)

    def clouds(self, gz):
        self.put("clouds-us.bin.gz", gz, LIVE_S)

    def map(self, name, gz):
        self.put(f"maps/{name}.bin.gz", gz, MAPS_S)

    def frame(self, frame_id, gz):
        self.put(f"frames/{frame_id}.bin.gz", gz, PAST_S, immutable=True)

    def drop_frame(self, frame_id):
        self.delete(f"frames/{frame_id}.bin.gz")

    def frames(self, doc):
        self.put_json("frames.json", doc, LIST_S)

    def saved(self, frame_id):
        """Whether the newest copy of a past picture has reached object storage since this started."""
        with self._cv:
            return f"frames/{frame_id}.bin.gz" in self._saved

    # ---- sending

    def _queue(self, key, job):
        with self._cv:
            self._pending.pop(key, None)            # an older copy still waiting is replaced, and goes to the back
            self._pending[key] = job
            self._saved.discard(key)
            self._cv.notify()

    def take(self, block=True):
        """The next (key, job), or None if nothing waits and block is False."""
        with self._cv:
            while not self._pending:
                if not block:
                    return None
                self._cv.wait()
            return self._pending.popitem(last=False)

    def send(self, key, job):
        op, data, opts = job
        if op == "put":
            self.store.put(PREFIX + key, data, **opts)
            with self._cv:
                if key.startswith("frames/") and key not in self._pending:
                    self._saved.add(key)
        else:
            self.store.delete(PREFIX + key)
        self.sent += 1

    def run(self):
        fails = 0
        while True:
            key, job = self.take()
            try:
                self.send(key, job)
                fails = 0
            except Exception as e:
                fails += 1
                if fails in (1, 20):
                    logging.warning("publish: %s %s: %s: %s", job[0], key, type(e).__name__, e)

    def start(self):
        try:
            self.store.allow_browsers()
        except Exception as e:                      # some stores manage CORS only from their own console
            logging.warning("publish: couldn't let browsers read the bucket (CORS): %s: %s; set CORS on the bucket by hand", type(e).__name__, e)
        threading.Thread(target=self.run, daemon=True).start()
        logging.info("publish: national pictures go to %s", self.url())
        return self
