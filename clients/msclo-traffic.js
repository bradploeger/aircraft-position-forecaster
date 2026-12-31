/* Where aircraft are, from /v2/traffic (https://msclo.arkturis.com/apidocs#msclo-traffic). The reference client: no dependencies, runs in a browser or Node.

     const traffic = new Traffic();
     traffic.load(await (await fetch(base + "/v2/traffic/40.7/-73.9/40")).json());     // every 15 s or so
     for (const a of traffic.at(Date.now() / 1000)) draw(a);                          // every frame, with no request

   https://msclo.arkturis.com/assets/msclo-traffic-vectors.json has worked answers, to check a port to another language against. */

const R = 3440.065, RAD = Math.PI / 180, ACCEL_TAU = 60, EASE = 300, COURSE_NM = 1, MAX_AHEAD = 2700, GRACE = 120, MAX_ALT = 51000;
const [T, LAT, LON, ALT, GS, TRK, ACC, VR, SEL, GROUND] = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9];

function distance(la1, lo1, la2, lo2) {
  const p1 = la1 * RAD, p2 = la2 * RAD;
  const a = Math.sin((p2 - p1) / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin((lo2 - lo1) * RAD / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(a)));
}

function bearing(la1, lo1, la2, lo2) {
  const p1 = la1 * RAD, p2 = la2 * RAD, dl = (lo2 - lo1) * RAD;
  return (Math.atan2(Math.sin(dl) * Math.cos(p2), Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl)) / RAD + 360) % 360;
}

function ahead(la, lo, brg, nm) {
  const p1 = la * RAD, b = brg * RAD, d = nm / R;
  const p2 = Math.asin(Math.sin(p1) * Math.cos(d) + Math.cos(p1) * Math.sin(d) * Math.cos(b));
  const l2 = lo * RAD + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(p1), Math.cos(d) - Math.sin(p1) * Math.sin(p2));
  return [p2 / RAD, (l2 / RAD + 540) % 360 - 180];
}

/** The point a fraction f of the way from 1 to 2 along the great circle. */
function between(la1, lo1, la2, lo2, f) {
  const d = distance(la1, lo1, la2, lo2) / R;
  if (d < 1e-9) return [la1, lo1];
  const p1 = la1 * RAD, l1 = lo1 * RAD, p2 = la2 * RAD, l2 = lo2 * RAD;
  const a = Math.sin((1 - f) * d) / Math.sin(d), b = Math.sin(f * d) / Math.sin(d);
  const x = a * Math.cos(p1) * Math.cos(l1) + b * Math.cos(p2) * Math.cos(l2);
  const y = a * Math.cos(p1) * Math.sin(l1) + b * Math.cos(p2) * Math.sin(l2);
  const z = a * Math.sin(p1) + b * Math.sin(p2);
  return [Math.atan2(z, Math.hypot(x, y)) / RAD, Math.atan2(y, x) / RAD];
}

/** The way ahead: the fix, then the rest of the route, with the distance to each point. Work it out once per fix. */
export function wayAhead(fix, points, next) {
  const way = [[fix[LAT], fix[LON], 0]];
  for (let i = next; i < points.length; i++) {
    const [la, lo, d] = way[way.length - 1];
    way.push([points[i][0], points[i][1], d + distance(la, lo, points[i][0], points[i][1])]);
  }
  return way;
}

/** Position at time t (seconds since 1970): {lat, lon, alt, track}. way: from wayAhead, or null for a straight line. */
export function position(fix, t, way = null, land = null, end = null) {
  const h = Math.min(Math.max(t - fix[T], 0), MAX_AHEAD);
  if (fix[GROUND]) return { lat: fix[LAT], lon: fix[LON], alt: fix[ALT], track: fix[TRK] };
  if (way && land && end != null) {                       // lined up with a runway: down to it, then stopped on it
    const f = Math.min(Math.max((t - fix[T]) / Math.max(end - fix[T], 1e-3), 0), 1), mix = (a, b) => a + (b - a) * f;
    return { lat: mix(fix[LAT], land[0]), lon: mix(fix[LON], land[1]), alt: mix(fix[ALT], land[2]), track: fix[TRK] };
  }
  let alt = fix[ALT] + fix[VR] * h / 60;
  const sel = fix[SEL];                                   // it levels off at the altitude it's cleared or set to
  if (sel != null && ((fix[VR] > 0 && fix[ALT] <= sel && alt > sel) || (fix[VR] < 0 && fix[ALT] >= sel && alt < sel))) alt = sel;
  alt = Math.min(Math.max(alt, 0), Math.max(fix[ALT], MAX_ALT));
  if (!way) {                                             // no route: straight ahead at the last ground speed
    const [lat, lon] = ahead(fix[LAT], fix[LON], fix[TRK], fix[GS] * h / 3600);
    return { lat, lon, alt, track: fix[TRK] };
  }
  const [lat, lon] = onRoute(fix, way, h), next = onRoute(fix, way, h + 1);
  const still = distance(lat, lon, next[0], next[1]) < 1e-4;
  return { lat, lon, alt, track: still ? fix[TRK] : bearing(lat, lon, next[0], next[1]) };
}

/** Along the route for h seconds, eased in: it starts off the way the aircraft was really going, and settles onto the route. */
function onRoute(fix, way, h) {
  const d = (fix[GS] * h + fix[ACC] * ACCEL_TAU * (h - ACCEL_TAU * (1 - Math.exp(-h / ACCEL_TAU)))) / 3600;
  const last = way[way.length - 1];
  let k = 0, lat = last[0], lon = last[1];
  if (d < last[2] && d >= 0) {
    while (k < way.length - 2 && way[k + 1][2] <= d) k++;
    const [a, b] = [way[k], way[k + 1]], leg = b[2] - a[2];
    [lat, lon] = between(a[0], a[1], b[0], b[1], leg > 0 ? (d - a[2]) / leg : 0);
  }
  const ahead = way.find(p => p[2] >= COURSE_NM) ?? last, course = bearing(fix[LAT], fix[LON], ahead[0], ahead[1]) * RAD;
  const nm = fix[GS] * h * Math.exp(-((h / EASE) ** 2)) / 3600, trk = fix[TRK] * RAD;
  return [lat + (Math.cos(trk) - Math.cos(course)) * nm / 60, lon + (Math.sin(trk) - Math.sin(course)) * nm / 60 / Math.cos(lat * RAD)];
}

export class Traffic {
  constructor() {
    this.routes = new Map();     // id -> points. They never change
    this.list = [];
    this.doc = null;
  }

  /** Ids of the routes an answer needs and that aren't here yet, when it was asked for with ?routes=0. */
  missing(doc) {
    const ids = new Set([...doc.faa, ...Object.values(doc.links)].map(x => x.route).filter(Boolean));
    return [...ids].filter(id => !this.routes.has(id));
  }

  addRoutes(routes) { for (const [id, pts] of Object.entries(routes ?? {})) this.routes.set(id, pts); }

  /** Take in an answer. This is the one place where FAA and ADS-B records meet. */
  load(doc) {
    this.addRoutes(doc.routes);
    this.doc = doc;
    const track = (rec, fix, src, c) => {
      const pts = c?.route && this.routes.get(c.route);
      return { rec, fix, src, course: c, phase: c?.phase ?? rec.phase, way: pts ? wayAhead(fix, pts, c.next) : null };
    };
    const flights = new Map(doc.faa.map(f => [f.flight, track(f, f.fix, "radar", f)]));
    this.list = doc.adsb.map(a => {
      const link = doc.links[a.hex], fix = [...a.fix];
      if (link?.on && fix[SEL] == null && link.sel != null) fix[SEL] = link.sel;      // the FAA's assigned altitude
      const mine = track(a, fix, "adsb", link?.on ? link : null), radar = link && flights.get(link.flight);
      if (link) flights.delete(link.flight);              // one aircraft, not two
      return { rec: a, link, mine, radar };
    });
    for (const f of flights.values()) this.list.push({ rec: f.rec, link: null, mine: null, radar: f });
  }

  /** A fix's age, with a radar fix counted as an older ADS-B fix, since it's less exact. */
  _age(k, t) { return t - k.fix[T] + (k.src === "radar" ? this.doc.radar_age_s[k.phase] ?? 15 : 0); }

  _shown(k, t) {
    if (!k) return false;
    const end = k.course?.end;
    return t - k.fix[T] <= (k.way ? this.doc.max_age_s : this.doc.line_max_s) && !(k.way && end != null && t > end + GRACE);
  }

  _sigma(k, t) {
    const s = this.doc.sigma[k.phase], age = this._age(k, t);
    return s[Math.min(Math.max(Math.floor(age / this.doc.sigma_step_s), 0), s.length - 1)] * Math.max(age / this.doc.max_age_s, 1);
  }

  /** The fix to go by: the fresher one, but one on a route before one that isn't. */
  _pick(e, t) {
    const a = this._shown(e.mine, t) ? e.mine : null, r = this._shown(e.radar, t) && (!e.link || e.link.on || !a) ? e.radar : null;
    if (!a || !r) return a ?? r;
    if (!a.way !== !r.way) return a.way ? a : r;
    return this._age(a, t) <= this._age(r, t) ? a : r;
  }

  /** Every aircraft at time t (seconds since 1970). kind: "route" (moved along its flight plan) or "line" (straight ahead). */
  at(t) {
    const out = [];
    for (const e of this.list) {
      const k = this._pick(e, t);
      if (!k) continue;
      const c = k.course ?? {};
      out.push({ ...e.rec, fix: undefined, flight: e.rec.flight ?? e.link?.flight, dep: c.dep ?? e.rec.dep, arr: c.arr ?? e.rec.arr,
        kind: k.way ? "route" : "line", source: k.src, age: t - k.fix[T], gs: k.fix[GS], sigma: this._sigma(k, t),
        ...position(k.fix, t, k.way, c.land, c.end) });
    }
    return out;
  }
}
