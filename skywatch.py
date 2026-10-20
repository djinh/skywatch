#!/usr/bin/env python3
"""Amsterdam and Kootwijk clear-sky watch.

Run by cron every 10 minutes. Between 1 hour before Amsterdam sunset and
01:00 Europe/Amsterdam it reads the latest KNMI station observations, decides
whether the sky over each location is clear, records the result, and sends at
most one ntfy alert per location per evening. Every alert reports both
locations. Every run, inside the window or not, also mirrors KNMI's latest
satellite image for the status page. Python standard library only.
"""

import argparse
import datetime as dt
import email.utils
import html
import json
import math
import os
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.request
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

# --- configuration ---------------------------------------------------------

TZ = ZoneInfo("Europe/Amsterdam")
LAT, LON = 52.3676, 4.9041  # Amsterdam; the window is shared (Kootwijk's sunset is ~4 min earlier)
KNMI_URL = "https://www.knmi.nl/nederland-nu/weer/waarnemingen"
SAT_PAGE = "https://www.knmi.nl/nederland-nu/weer/actueel-weer/satellietbeelden"
# The image shown on SAT_PAGE. KNMI overwrites it under this name with each new picture.
SAT_URL = "https://cdn.knmi.nl/knmi/map/page/weer/actueel-weer/satelliet/satlast.jpg"
SAT_MAX_BYTES = 5_000_000
NTFY_URL = "https://ntfy.sh/djinh-skywatch-7k3q9x"
NTFY_TITLE = "Amsterdam & Kootwijk Sky Watch"
TOKEN_FILE = os.environ.get("SKYWATCH_TOKEN_FILE", "/etc/skywatch/ntfy.env")
STATE_DIR = os.environ.get("SKYWATCH_STATE_DIR", "/var/lib/skywatch")
WWW_DIR = os.environ.get("SKYWATCH_WWW_DIR", "/var/lib/skywatch/www")

# Each location is decided by its primary station; if that has no Weer value,
# a strict majority of `others` decides. Kootwijk has no fallback stations.
LOCATIONS = {
    "Amsterdam": {"primary": "Schiphol",
                  "others": ["Voorschoten", "Lelystad", "De Bilt", "Den Helder"]},
    "Kootwijk": {"primary": "Deelen", "others": []},
}
CLEAR_WEER = {"onbewolkt", "licht bewolkt"}
MIN_ZICHT_M = 20000
MAX_AGE_MIN = 40
WINDOW_BEFORE_SUNSET = dt.timedelta(hours=1)
WINDOW_END = dt.time(1, 0)  # 01:00 local, the night after sunset

MONTHS = {m: i + 1 for i, m in enumerate(
    "januari februari maart april mei juni juli augustus september oktober "
    "november december".split())}


# --- sunset (NOAA solar position algorithm) ---------------------------------

def sunset(day: dt.date) -> dt.datetime:
    """Sunset (zenith 90.833 deg) at LAT/LON on `day`, as an aware local datetime."""
    jd = day.toordinal() + 1721424.5 + 0.5  # Julian day at 12:00 UTC
    t = (jd - 2451545.0) / 36525.0
    l0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    mr = math.radians(m)
    c = (math.sin(mr) * (1.914602 - t * (0.004817 + 0.000014 * t))
         + math.sin(2 * mr) * (0.019993 - 0.000101 * t)
         + math.sin(3 * mr) * 0.000289)
    omega = 125.04 - 1934.136 * t
    lam = l0 + c - 0.00569 - 0.00478 * math.sin(math.radians(omega))
    eps0 = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    eps = eps0 + 0.00256 * math.cos(math.radians(omega))
    decl = math.asin(math.sin(math.radians(eps)) * math.sin(math.radians(lam)))
    y = math.tan(math.radians(eps / 2)) ** 2
    l0r = math.radians(l0)
    eqtime = 4 * math.degrees(
        y * math.sin(2 * l0r) - 2 * e * math.sin(mr)
        + 4 * e * y * math.sin(mr) * math.cos(2 * l0r)
        - 0.5 * y * y * math.sin(4 * l0r) - 1.25 * e * e * math.sin(2 * mr))
    latr = math.radians(LAT)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(latr) * math.cos(decl))
              - math.tan(latr) * math.tan(decl))
    ha = math.degrees(math.acos(max(-1.0, min(1.0, cos_ha))))
    minutes_utc = 720 - 4 * (LON - ha) - eqtime
    midnight = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    return (midnight + dt.timedelta(minutes=minutes_utc)).astimezone(TZ)


def evening_window(now: dt.datetime):
    """Return (evening_date, start, end) if `now` is inside a watch window, else None.

    The window runs from sunset-1h on evening_date until 01:00 the next day.
    """
    local = now.astimezone(TZ)
    for day in (local.date(), local.date() - dt.timedelta(days=1)):
        start = sunset(day) - WINDOW_BEFORE_SUNSET
        end = dt.datetime.combine(day + dt.timedelta(days=1), WINDOW_END, TZ)
        if start <= local < end:
            return day, start, end
    return None


# --- KNMI page parsing ------------------------------------------------------

class _TableParser(HTMLParser):
    """Collects the <h2> texts and the cell texts of the first table after
    the 'Waarnemingen ...' heading."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.heading = None
        self.rows = []
        self._in_h2 = False
        self._h2 = []
        self._state = "seek"  # seek -> armed -> table -> done
        self._cell = None
        self._row = None

    def handle_starttag(self, tag, attrs):
        if tag == "h2" and self._state == "seek":
            self._in_h2, self._h2 = True, []
        elif tag == "table" and self._state == "armed":
            self._state = "table"
        elif self._state == "table":
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th"):
                self._cell = []
            elif tag == "br" and self._cell is not None:
                self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "h2" and self._in_h2:
            self._in_h2 = False
            text = " ".join("".join(self._h2).split())
            if re.match(r"waarnemingen\s+\d", text, re.I):
                self.heading = text
                self._state = "armed"
        elif self._state == "table":
            if tag in ("td", "th") and self._cell is not None and self._row is not None:
                self._row.append(" ".join("".join(self._cell).split()))
                self._cell = None
            elif tag == "tr" and self._row is not None:
                self.rows.append(self._row)
                self._row = None
            elif tag == "table":
                self._state = "done"

    def handle_data(self, data):
        if self._in_h2:
            self._h2.append(data)
        elif self._cell is not None:
            self._cell.append(data)


def parse_timestamp(heading: str) -> dt.datetime:
    m = re.search(r"Waarnemingen\s+(\d{1,2})\s+([a-z]+)\s+(\d{4})\s+(\d{1,2}):(\d{2})\s+uur",
                  heading, re.I)
    if not m:
        raise ValueError(f"unrecognised heading: {heading!r}")
    d, mon, y, hh, mm = m.groups()
    return dt.datetime(int(y), MONTHS[mon.lower()], int(d), int(hh), int(mm), tzinfo=TZ)


def _to_int(s):
    s = (s or "").strip().replace(".", "").replace(" ", "")
    return int(s) if s.isdigit() else None


def parse_page(text: str):
    p = _TableParser()
    p.feed(text)
    if not p.heading:
        raise ValueError("no 'Waarnemingen <date> <time> uur' heading found")
    if not p.rows:
        raise ValueError("no observations table found")
    header = [h.split(" ")[0].lower() for h in p.rows[0]]
    try:
        i_station, i_weer, i_zicht = (header.index(k) for k in ("station", "weer", "zicht"))
    except ValueError:
        raise ValueError(f"unexpected table header: {p.rows[0]!r}")
    stations = {}
    for row in p.rows[1:]:
        if len(row) <= i_station:
            continue
        name = row[i_station]
        full = len(row) == len(header)  # only trust column positions on complete rows
        weer = row[i_weer].strip().lower() if len(row) > i_weer else ""
        if weer and (re.fullmatch(r"[\d.\s()-]+", weer)):
            weer = ""  # a number where text belongs: row is shifted, ignore
        zicht = _to_int(row[i_zicht]) if full and len(row) > i_zicht else None
        stations[name] = {"weer": weer or None, "zicht_m": zicht}
    return parse_timestamp(p.heading), stations


# --- decision ---------------------------------------------------------------

def _clear(st):
    """True/False for one station, None if it has no usable cloud+visibility data."""
    if not st or not st.get("weer") or st.get("zicht_m") is None:
        return None
    return st["weer"] in CLEAR_WEER and st["zicht_m"] >= MIN_ZICHT_M


def decide(stations, primary, others):
    """Return (is_clear, basis, explanation)."""
    s = stations.get(primary)
    if s and s.get("weer"):
        if s.get("zicht_m") is None:
            return False, primary, f"{primary}: '{s['weer']}' but no visibility value"
        ok = _clear(s)
        return ok, primary, f"{primary}: {s['weer']}, zicht {s['zicht_m']} m"
    if not others:
        return False, primary, f"{primary} has no cloud value"
    votes = {n: _clear(stations.get(n)) for n in others}
    usable = {n: v for n, v in votes.items() if v is not None}
    yes = sum(usable.values())
    detail = ", ".join(f"{n}={'clear' if v else 'not clear' if v is False else 'n/a'}"
                       for n, v in votes.items())
    ok = yes > len(others) / 2  # strict majority of all of them, so 3 of 4
    return ok, "majority", f"{primary} has no cloud value; {yes}/{len(others)} others clear ({detail})"


# --- I/O helpers ------------------------------------------------------------

USER_AGENT = f"skywatch/1.0 ({socket.gethostname()})"


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")


def read_token():
    with open(TOKEN_FILE) as f:
        for line in f:
            line = line.strip()
            if line.startswith("NTFY_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError(f"NTFY_TOKEN not set in {TOKEN_FILE}")


def ntfy(message, tags="star2"):
    req = urllib.request.Request(
        NTFY_URL, data=message.encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {read_token()}",
                 "Title": NTFY_TITLE, "Tags": tags})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def write_atomic(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def write_json_atomic(path, obj):
    write_atomic(path, (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def mirror_satellite(now):
    """Copy KNMI's latest satellite image to WWW_DIR/satellite.jpg.

    Sends the previous ETag, so an unchanged image costs a 304 and no download.
    On failure the previous image stays and satellite.json records the error.
    Returns a one-line status.
    """
    img_path = os.path.join(WWW_DIR, "satellite.jpg")
    meta_path = os.path.join(WWW_DIR, "satellite.json")
    try:
        with open(meta_path) as f:
            meta = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        meta = {}
    meta.update(source=SAT_PAGE, checked_at=now.isoformat(timespec="seconds"))
    headers = {"User-Agent": USER_AGENT}
    if meta.get("etag") and os.path.exists(img_path):
        headers["If-None-Match"] = meta["etag"]
    try:
        try:
            with urllib.request.urlopen(urllib.request.Request(SAT_URL, headers=headers), timeout=30) as r:
                data = r.read(SAT_MAX_BYTES + 1)
                etag, modified = r.headers.get("ETag"), r.headers.get("Last-Modified")
        except urllib.error.HTTPError as e:
            if e.code != 304:
                raise
            meta.pop("error", None)
            status = "unchanged"
        else:
            if not data.startswith(b"\xff\xd8") or len(data) > SAT_MAX_BYTES:
                raise ValueError(f"not a JPEG of acceptable size ({len(data)} bytes)")
            write_atomic(img_path, data)
            meta.pop("error", None)
            meta.update(etag=etag, fetched_at=now.isoformat(timespec="seconds"), bytes=len(data),
                        modified=(email.utils.parsedate_to_datetime(modified).astimezone(TZ)
                                  .isoformat(timespec="seconds") if modified else None))
            status = f"updated ({len(data)} bytes, KNMI modified {meta['modified']})"
    except (OSError, urllib.error.URLError, ValueError) as e:
        meta["error"] = str(e)
        status = f"error: {e}"
    write_json_atomic(meta_path, meta)
    return status


def load_state():
    try:
        with open(os.path.join(STATE_DIR, "state.json")) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def record(result):
    write_json_atomic(os.path.join(WWW_DIR, "latest.json"), result)
    with open(os.path.join(STATE_DIR, "history.jsonl"), "a") as f:
        f.write(json.dumps(result, ensure_ascii=False) + "\n")


# --- main -------------------------------------------------------------------

def run(args):
    now = dt.datetime.now(TZ)
    if not (args.dry_run or args.html or args.no_satellite):
        sat = mirror_satellite(now)
        if sat.startswith("error"):
            print(f"{now:%F %T} satellite {sat}", file=sys.stderr)
        elif args.verbose:
            print(f"satellite: {sat}")
    win = evening_window(now)
    if win is None and not args.force_window:
        if args.verbose:
            nxt = sunset(now.date()) - WINDOW_BEFORE_SUNSET
            print(f"{now:%F %T} outside window; next window starts {nxt:%F %H:%M %Z}")
        return 0
    evening = win[0] if win else now.date()

    result = {
        "checked_at": now.isoformat(timespec="seconds"),
        "evening": evening.isoformat(),
        "window": ({"start": win[1].isoformat(timespec="minutes"),
                    "end": win[2].isoformat(timespec="minutes"),
                    "sunset": (win[1] + WINDOW_BEFORE_SUNSET).isoformat(timespec="minutes")}
                   if win else None),
        "source": KNMI_URL,
    }
    try:
        page = open(args.html).read() if args.html else fetch(KNMI_URL)
        obs_time, stations = parse_page(page)
    except (OSError, urllib.error.URLError, ValueError) as e:
        result.update(status="error", clear=None, error=str(e))
        if not args.dry_run:
            record(result)
        print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
        return 1

    age = (now - obs_time).total_seconds() / 60
    result.update(observed_at=obs_time.isoformat(timespec="minutes"), age_min=round(age, 1))
    state = load_state()
    alerts = state.setdefault("alerts", {})
    if "last_alert_evening" in state:  # pre-Kootwijk state: that alert was Amsterdam's
        alerts.setdefault("Amsterdam", state.pop("last_alert_evening"))
    stale = age > MAX_AGE_MIN and not args.ignore_age
    locations = {}
    for name, cfg in LOCATIONS.items():
        loc = {"stations": {n: stations.get(n) for n in [cfg["primary"]] + cfg["others"]}}
        if stale:
            loc.update(status="stale", clear=None,
                       reason=f"observation is {age:.0f} min old (> {MAX_AGE_MIN})")
        else:
            ok, basis, why = decide(stations, cfg["primary"], cfg["others"])
            loc.update(status="clear" if ok else "not_clear", clear=ok, basis=basis, reason=why)
        loc["alerted_this_evening"] = alerts.get(name) == evening.isoformat()
        locations[name] = loc
    result["locations"] = locations

    # Alerts only inside the real window, so a manual --force-window test can
    # never use up tonight's alerts.
    newly = [n for n, loc in locations.items() if loc["clear"] and not loc["alerted_this_evening"]]
    if newly and win and not args.no_alert and not args.dry_run:
        label = {"clear": "clear", "not_clear": "not clear", "stale": "no fresh data"}
        msg = "\n".join(
            [f"Clear sky over {' and '.join(newly)}."]
            + [f"{n}: {label[loc['status']]} ({loc['reason']})" for n, loc in locations.items()]
            + [f"KNMI observation {obs_time:%H:%M}."])
        try:
            ntfy(msg)
            for n in newly:
                alerts[n] = evening.isoformat()
                locations[n]["alerted_this_evening"] = True
            state["last_alert_at"] = now.isoformat(timespec="seconds")
            write_json_atomic(os.path.join(STATE_DIR, "state.json"), state)
            result["alert_sent"] = newly
        except Exception as e:  # leave state alone so the next run retries
            result["alert_error"] = str(e)

    if not args.dry_run:
        record(result)
    if args.verbose or args.dry_run:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force-window", action="store_true", help="run even outside the evening window")
    ap.add_argument("--no-alert", action="store_true", help="never send an ntfy alert")
    ap.add_argument("--dry-run", action="store_true", help="print the result; write nothing, send nothing")
    ap.add_argument("--ignore-age", action="store_true", help="don't skip old observations (for --html)")
    ap.add_argument("--html", help="parse this saved KNMI page instead of fetching")
    ap.add_argument("--no-satellite", action="store_true", help="don't mirror the KNMI satellite image")
    ap.add_argument("--test-ntfy", action="store_true", help="send a test notification and exit")
    ap.add_argument("--window", action="store_true", help="print today's window and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if args.test_ntfy:
        status = ntfy(f"Test message from skywatch on {socket.gethostname()} — alerts are set up.",
                      tags="white_check_mark")
        print(f"ntfy responded HTTP {status}")
        return 0
    if args.window:
        today = dt.datetime.now(TZ).date()
        ss = sunset(today)
        print(f"sunset {ss:%F %H:%M %Z}; window {ss - WINDOW_BEFORE_SUNSET:%H:%M} – 01:00")
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
