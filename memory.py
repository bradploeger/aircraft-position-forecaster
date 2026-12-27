"""Keeps feed_server.py's memory small enough for a 1 GB server that also runs the forecaster.

- BUILD: the products (radar, clouds, maps, winds, forecast, rainfall) each need a lot of memory for a few seconds while
  they're made. They take turns with this lock, so those peaks don't add up. Downloads don't hold it. Never take it while
  holding a product's own lock.
- tune(): makes the C library hand freed memory straight back to the system. By default it keeps blocks of up to 32 MB
  for later, separately for every few threads, and this server has many threads.
"""
from __future__ import annotations
import ctypes, logging, threading

BUILD = threading.RLock()
_TRIM_THRESHOLD, _MMAP_THRESHOLD, _ARENA_MAX = -1, -3, -8     # mallopt() options, from glibc's malloc.h


def tune():
    """Call once, before any threads start. Does nothing where the C library isn't glibc."""
    try:
        libc = ctypes.CDLL("libc.so.6")
        for option, value in ((_MMAP_THRESHOLD, 256 * 1024), (_TRIM_THRESHOLD, 1024 * 1024), (_ARENA_MAX, 2)):
            libc.mallopt(option, value)
    except (OSError, AttributeError) as e:
        logging.info("memory: allocator left as it is (%s)", type(e).__name__)
