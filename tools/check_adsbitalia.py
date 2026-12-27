#!/usr/bin/env python3
"""
What ADSBItalia sends, and how much of the US it covers, next to our own feed.

  sudo python3 -B tools/check_adsbitalia.py --env /etc/adsb-forecaster.env

Asks about seven circles around the country (--all for all 21), one every 10 seconds, and counts the aircraft in each
answer that our feed doesn't have. Aircraft on the LADD list are left out of our feed, so they count as missing from it.
Prints field names and counts only, never the key or a position. Asks nothing of adsb.lol.
"""
import argparse, json, os, statistics, sys, time, urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import adsbitalia
from circles import CIRCLES

SAMPLE = {"C1": "Northwest", "C13": "Southern California", "C9": "Colorado", "C20": "Texas", "C11": "Great Lakes",
          "C18": "Southeast", "C12": "Mid-Atlantic"}


def read_env(path):
    """KEY=value lines, as systemd reads them."""
    with open(path) as f:
        for line in f:
            k, eq, v = line.strip().partition("=")
            if eq and not k.startswith(("#", ";")):
                os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def ours(server, lat, lon):
    """Addresses in our own feed there, or None if it can't be read."""
    try:
        with urllib.request.urlopen(f"{server}/v2/point/{lat}/{lon}/{adsbitalia.RADIUS_NM}", timeout=20) as r:
            return {a["hex"] for a in json.load(r)["ac"] if a.get("hex")}
    except Exception as e:
        print(f"  our feed at {server} didn't answer: {e}")
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", help="file with ADSBITALIA_API_KEY=...")
    ap.add_argument("--server", default="http://127.0.0.1:8090", help="our feed (default %(default)s)")
    ap.add_argument("--all", action="store_true", help="all 21 circles (about 3.5 minutes)")
    args = ap.parse_args()
    if args.env:
        read_env(args.env)
    key = (os.environ.get("ADSBITALIA_API_KEY") or "").strip()
    if not key:
        sys.exit("ADSBITALIA_API_KEY isn't set")
    names = list(CIRCLES) if args.all else list(SAMPLE)
    shown, seen, missing = False, set(), set()
    print(f"{'circle':<26}{'aircraft':>9}{'with position':>15}{'median age':>12}{'not in ours':>13}")
    for i, name in enumerate(names):
        if i:
            time.sleep(adsbitalia.DEFAULT_INTERVAL_S)
        label = f"{name} {SAMPLE.get(name, '')}".strip()
        try:
            doc = adsbitalia.fetch(key, *CIRCLES[name])
        except Exception as e:
            print(f"{label:<26} failed: {type(e).__name__} {getattr(e, 'code', '')}")
            if getattr(e, "code", None) in (401, 403, 429):
                break
            continue
        if not shown:
            shown = True
            print("  fields of the answer:", ", ".join(sorted(doc)) if isinstance(doc, dict) else type(doc).__name__)
            rows = next((v for v in doc.values() if isinstance(v, list) and v), []) if isinstance(doc, dict) else doc
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                print("  fields of an aircraft:", ", ".join(sorted({k for a in rows[:200] if isinstance(a, dict) for k in a})))
        try:
            ac = adsbitalia.parse(doc, time.time())["ac"]
        except ValueError as e:
            print(f"{label:<26} not usable: {e}")
            continue
        pos = [a for a in ac if adsbitalia.usable(a) and a["seen_pos"] <= 60]
        have = ours(args.server, *CIRCLES[name])
        hexes = {a["hex"] for a in pos}
        seen |= hexes
        if have is not None:
            missing |= hexes - have
        age = f"{statistics.median(a['seen_pos'] for a in pos):.0f} s" if pos else "-"
        print(f"{label:<26}{len(ac):>9}{len(pos):>15}{age:>12}{'-' if have is None else len(hexes - have):>13}")
    print(f"Different aircraft with a position under a minute old: {len(seen)}, of which {len(missing)} weren't in our feed.")


if __name__ == "__main__":
    main()
