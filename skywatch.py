#!/usr/bin/env python3
"""Amsterdam and Kootwijk clear-sky watch.

Run by cron every 10 minutes. Between 1 hour before Amsterdam sunset and
01:00 Europe/Amsterdam it reads the latest KNMI station observations, decides
whether the sky over each location is clear, records the result, and sends at
most one ntfy alert per location per evening. Every alert reports both
locations. Every run, inside the window or not, also mirrors KNMI's latest
satellite image for the status page. Python standard library only.

The ntfy topic and access token come from the config file (TOKEN_FILE), never
from this code: the repository is public, and anyone who knows a topic can
read it.
"""

import argparse
import contextlib
import datetime as dt
import email.utils
import fcntl
import http.client
import json
import math
import os
import re
import signal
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
PAGE_MAX_BYTES = 5_000_000  # the observations page is under 100 kB
REQUEST_MAX_S = 60  # for one whole request; urllib's own timeout only limits each wait for data
NTFY_SERVER = "https://ntfy.sh"
NTFY_TITLE = "Amsterdam & Kootwijk Sky Watch"
# KEY=value lines: NTFY_TOPIC (the channel) and NTFY_TOKEN. Root-only, not in git.
TOKEN_FILE = os.environ.get("SKYWATCH_TOKEN_FILE", "/etc/skywatch/ntfy.env")
TOPIC_ENV = "SKYWATCH_NTFY_TOPIC"  # overrides NTFY_TOPIC from TOKEN_FILE
TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")  # what ntfy accepts as a topic name
STATE_DIR = os.environ.get("SKYWATCH_STATE_DIR", "/var/lib/skywatch")
WWW_DIR = os.environ.get("SKYWATCH_WWW_DIR", "/var/lib/skywatch/www")
RUN_DIR = os.environ.get("SKYWATCH_RUN_DIR", "/run/skywatch")  # in memory: works with a full disk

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
NO_DATA_RUNS = 18  # so many checks in a row without a usable primary reading (3 h) is a fault, not a gap
MAX_FUTURE_MIN = 5  # an observation further ahead of our clock than this is not trusted
WINDOW_BEFORE_SUNSET = dt.timedelta(hours=1)
WINDOW_END = dt.time(1, 0)  # 01:00 local, the night after sunset


def _now() -> dt.datetime:
    """The current time; the tests replace this."""
    return dt.datetime.now(TZ)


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

class PageFormatError(ValueError):
    """The KNMI page doesn't have the heading or table we expect."""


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
        raise PageFormatError(f"unrecognised heading: {heading!r}")
    d, mon, y, hh, mm = m.groups()
    if mon.lower() not in MONTHS:
        raise PageFormatError(f"unknown month in heading: {heading!r}")
    try:
        return dt.datetime(int(y), MONTHS[mon.lower()], int(d), int(hh), int(mm), tzinfo=TZ)
    except ValueError:
        raise PageFormatError(f"impossible date in heading: {heading!r}") from None


def _to_int(s):
    s = (s or "").strip().replace(".", "").replace(" ", "")
    return int(s) if s.isdigit() else None


def parse_page(text: str):
    p = _TableParser()
    p.feed(text)
    if not p.heading:
        raise PageFormatError("no 'Waarnemingen <date> <time> uur' heading found")
    if not p.rows:
        raise PageFormatError("no observations table found")
    header = [h.split(" ")[0].lower() for h in p.rows[0]]
    try:
        i_station, i_weer, i_zicht = (header.index(k) for k in ("station", "weer", "zicht"))
    except ValueError:
        raise PageFormatError(f"unexpected table header: {p.rows[0]!r}") from None
    if not re.search(r"\(m\)$", p.rows[0][i_zicht]):  # in km, every reading would look like fog
        raise PageFormatError(f"visibility is not in metres: {p.rows[0][i_zicht]!r}")
    stations = {}
    for row in p.rows[1:]:
        if len(row) <= i_station:
            continue
        name = row[i_station]
        if len(row) != len(header):
            # Cells are missing, so the columns may be shifted (a wind direction
            # like "ZZO 4" could land under Weer): trust nothing in this row.
            stations[name] = {"weer": None, "zicht_m": None}
            continue
        weer = row[i_weer].strip().lower()
        if weer and (re.fullmatch(r"[\d.\s()-]+", weer)):
            weer = ""  # a number where text belongs: ignore
        stations[name] = {"weer": weer or None, "zicht_m": _to_int(row[i_zicht])}
    return parse_timestamp(p.heading), stations


# --- decision ---------------------------------------------------------------

def _clear(st):
    """True/False for one station, None if it has no usable cloud+visibility data."""
    if not st or not st.get("weer") or st.get("zicht_m") is None:
        return None
    return st["weer"] in CLEAR_WEER and st["zicht_m"] >= MIN_ZICHT_M


def decide(stations, primary, others):
    """Return (is_clear, basis, explanation). is_clear is None when the data
    needed to tell is missing: "don't know" must not read as "not clear"."""
    s = stations.get(primary)
    if s and s.get("weer"):
        if s.get("zicht_m") is None:
            # Clouds alone settle "not clear"; a clear sky also needs the visibility.
            return (None if s["weer"] in CLEAR_WEER else False), primary, \
                f"{primary}: '{s['weer']}' but no visibility value"
        ok = _clear(s)
        return ok, primary, f"{primary}: {s['weer']}, zicht {s['zicht_m']} m"
    lacking = f"{primary} has no cloud value" if s else f"{primary} is not in KNMI's table"
    if not others:
        return None, primary, lacking
    votes = {n: _clear(stations.get(n)) for n in others}
    usable = {n: v for n, v in votes.items() if v is not None}
    yes = sum(usable.values())
    detail = ", ".join(f"{n}={'clear' if v else 'not clear' if v is False else 'n/a'}"
                       for n, v in votes.items())
    half = len(others) / 2
    ok = yes > half  # strict majority of all of them, so 3 of 4
    if not ok and yes + len(others) - len(usable) > half:
        ok = None  # the stations without data could have made the majority
    return ok, "majority", f"{lacking}; {yes}/{len(others)} others clear ({detail})"


def missing_stations(stations):
    """The configured stations that have no row at all in KNMI's table: renamed
    or dropped, which doesn't pass by itself the way an empty cell does."""
    wanted = [n for cfg in LOCATIONS.values() for n in [cfg["primary"]] + cfg["others"]]
    return [n for n in wanted if n not in stations]


def count_no_data(state, stations):
    """Count, per primary station, the checks in a row without a usable reading.
    Returns (whether `state` changed, [stations at or over NO_DATA_RUNS])."""
    old = state.get("no_data_runs")
    old = old if isinstance(old, dict) else {}
    new = {}
    for cfg in LOCATIONS.values():
        n = cfg["primary"]
        if _clear(stations.get(n)) is None:
            new[n] = (old[n] if isinstance(old.get(n), int) else 0) + 1
    state["no_data_runs"] = new
    return new != old, [n for n, runs in new.items() if runs >= NO_DATA_RUNS]


# --- I/O helpers ------------------------------------------------------------

USER_AGENT = f"skywatch/1.0 ({socket.gethostname()})"

# What a fetch can raise: URLError, HTTPError and timeouts are OSErrors;
# IncompleteRead and BadStatusLine are HTTPExceptions; ValueError covers bad
# data (PageFormatError, BadImage, UnicodeDecodeError).
FETCH_ERRORS = (OSError, ValueError, http.client.HTTPException)


class ConfigError(Exception):
    """The ntfy configuration is missing or invalid. The message never contains
    the topic or the token."""


class BadImage(ValueError):
    """The satellite download is not a JPEG of acceptable size."""


def describe_error(e) -> str:
    """A short description of a failure that is safe to publish on the status
    page: no URLs, no topic, no raw exception text."""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return "timed out" if isinstance(e.reason, TimeoutError) else "network error"
    if isinstance(e, TimeoutError):
        return "timed out"
    if isinstance(e, http.client.HTTPException):
        return "incomplete or malformed HTTP response"
    if isinstance(e, PageFormatError):
        return "page format not recognised"
    if isinstance(e, BadImage):
        return "not a JPEG of acceptable size"
    if isinstance(e, UnicodeDecodeError):
        return "undecodable response"
    if isinstance(e, ConfigError):
        return "alert configuration missing or invalid"
    if isinstance(e, OSError):
        return "network or file error"
    return "unexpected error"


def log(message):
    """One line on stderr, which cron appends to the log file."""
    print(f"{_now():%F %T} skywatch: {message}", file=sys.stderr)


@contextlib.contextmanager
def deadline(seconds):
    """Raise TimeoutError in the block after `seconds`, whatever it is waiting
    for. A server that keeps sending a few bytes would otherwise hold a run,
    and with it the run lock, for as long as it likes."""
    def expired(signum, frame):
        raise TimeoutError(f"not finished within {seconds} s")
    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def read_body(r, limit):
    """The response body, or limit + 1 bytes of a longer one. Raises
    IncompleteRead when the connection ended early, which read(n) doesn't."""
    data = r.read(limit + 1)
    promised = r.headers.get("Content-Length") or ""
    if promised.isdigit() and len(data) < min(int(promised), limit + 1):
        raise http.client.IncompleteRead(data, int(promised) - len(data))
    return data


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn a redirect into an HTTPError. Following one would hand the access
    token to another server, and turn the POST into a GET that looks sent."""

    def redirect_request(self, *args, **kwargs):
        return None


NTFY_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with deadline(REQUEST_MAX_S), urllib.request.urlopen(req, timeout=timeout) as r:
        body = read_body(r, PAGE_MAX_BYTES)
        if len(body) > PAGE_MAX_BYTES:
            raise PageFormatError(f"page is larger than {PAGE_MAX_BYTES} bytes")
        charset = r.headers.get_content_charset() or "utf-8"
    try:
        return body.decode(charset, "replace")
    except LookupError:  # a charset Python doesn't know
        return body.decode("utf-8", "replace")


class EnvSyntaxError(ValueError):
    """A line of the config file can't be read. The message names the line
    number and key, never the value."""


def _env_value(raw, where):
    """The value part of KEY=value, shell-like: "quoted" or 'quoted' (anything
    after the closing quote must be a # comment), or bare (a whitespace-led
    # starts a comment)."""
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        end = raw.find(raw[0], 1)
        if end < 0:
            raise EnvSyntaxError(f"{where}: opening quote without a closing one")
        rest = raw[end + 1:].strip()
        if rest and not rest.startswith("#"):
            raise EnvSyntaxError(f"{where}: unexpected text after the closing quote")
        return raw[1:end]
    return re.split(r"\s#", raw, maxsplit=1)[0].strip()


def read_env_file(path) -> dict:
    """KEY=value lines (`export KEY=value` and `KEY = value` too); blank
    lines and # comments skipped; a UTF-8 byte order mark is ignored.
    Raises EnvSyntaxError for a line it can't read."""
    values = {}
    with open(path, encoding="utf-8-sig") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, raw = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            values[key] = _env_value(raw, f"line {n} ({key})")
    return values


def load_ntfy_config():
    """Return (topic, token) from TOKEN_FILE, with TOPIC_ENV overriding the topic.

    Raises ConfigError, whose message names the file and key but never a value.
    """
    try:
        values = read_env_file(TOKEN_FILE)
    except OSError as e:
        raise ConfigError(f"cannot read {TOKEN_FILE} ({e.strerror or type(e).__name__})") from None
    except EnvSyntaxError as e:
        raise ConfigError(f"cannot read {TOKEN_FILE}: {e}") from None
    except ValueError:
        raise ConfigError(f"cannot read {TOKEN_FILE} (not UTF-8 text)") from None
    if os.environ.get(TOPIC_ENV):
        topic, where = os.environ[TOPIC_ENV], f"${TOPIC_ENV}"
    else:
        topic, where = values.get("NTFY_TOPIC", ""), f"NTFY_TOPIC in {TOKEN_FILE}"
    if not topic:
        raise ConfigError(f"NTFY_TOPIC is not set in {TOKEN_FILE} (nor ${TOPIC_ENV})")
    if not TOPIC_RE.fullmatch(topic):
        raise ConfigError(f"{where} is not a valid ntfy topic name "
                          "(letters, digits, '-' and '_' only, at most 64 characters)")
    if not values.get("NTFY_TOKEN"):
        raise ConfigError(f"NTFY_TOKEN is not set in {TOKEN_FILE}")
    return topic, values["NTFY_TOKEN"]


def ntfy(message, config, tags="star2"):
    topic, token = config
    req = urllib.request.Request(
        f"{NTFY_SERVER}/{topic}", data=message.encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT,
                 "Title": NTFY_TITLE, "Tags": tags})
    with deadline(REQUEST_MAX_S), NTFY_OPENER.open(req, timeout=30) as r:
        return r.status


def write_atomic(path, data: bytes):
    """Replace `path` with `data` in one step; on failure no temp file is left."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json_atomic(path, obj):
    write_atomic(path, (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def _http_date(value):
    """An HTTP date header as a local ISO time, or None if missing or unparseable.

    HTTP dates are GMT; a "-0000" zone makes Python return a naive datetime,
    which is UTC too, not the server's local time.
    """
    if not value:
        return None
    try:
        d = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(TZ).isoformat(timespec="seconds")


def _load_json(path):
    """(the JSON object in `path`, None), or ({}, why it can't be used). A file
    that isn't there is an empty object, not a problem."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, None
    except OSError as e:
        return {}, e.strerror or type(e).__name__
    except ValueError:  # not JSON, or not even text
        return {}, "not valid JSON"
    if not isinstance(data, dict):
        return {}, "not a JSON object"
    return data, None


def _read_json(path):
    """The JSON object in `path`, or {} when there is none to be had."""
    return _load_json(path)[0]


def mirror_satellite(now):
    """Copy KNMI's latest satellite image to WWW_DIR/satellite.jpg.

    Sends the previous ETag, so an unchanged image costs a 304 and no download.
    Everything is checked before the image is replaced: on failure the previous
    image stays and satellite.json records a short error (no raw exception text:
    the file is public). Returns a one-line status for the log.
    """
    img_path = os.path.join(WWW_DIR, "satellite.jpg")
    meta_path = os.path.join(WWW_DIR, "satellite.json")
    meta = _read_json(meta_path)
    meta.update(source=SAT_PAGE, checked_at=now.isoformat(timespec="seconds"))
    headers = {"User-Agent": USER_AGENT}
    if meta.get("etag") and os.path.exists(img_path):
        headers["If-None-Match"] = meta["etag"]
    try:
        try:
            req = urllib.request.Request(SAT_URL, headers=headers)
            with deadline(REQUEST_MAX_S), urllib.request.urlopen(req, timeout=30) as r:
                data = read_body(r, SAT_MAX_BYTES)
                etag, modified = r.headers.get("ETag"), r.headers.get("Last-Modified")
        except urllib.error.HTTPError as e:
            if e.code != 304:
                raise
            meta.pop("error", None)
            status = "unchanged"
        else:
            if not data.startswith(b"\xff\xd8") or len(data) > SAT_MAX_BYTES:
                raise BadImage(f"not a JPEG of acceptable size ({len(data)} bytes)")
            modified = _http_date(modified)
            write_atomic(img_path, data)
            meta.pop("error", None)
            meta.update(etag=etag, fetched_at=now.isoformat(timespec="seconds"),
                        bytes=len(data), modified=modified)
            status = f"updated ({len(data)} bytes, KNMI modified {modified})"
    except FETCH_ERRORS as e:
        meta["error"] = describe_error(e)
        status = f"error: {type(e).__name__}: {e}"
    try:
        write_json_atomic(meta_path, meta)
    except OSError as e:
        status = f"error: cannot write {meta_path}: {e} (image check: {status})"
    return status


def load_state():
    """The saved state, plus any alerts that could only be noted in RUN_DIR, and
    [(path, why)] for a file that is there but can't be used."""
    paths = [os.path.join(d, "state.json") for d in (STATE_DIR, RUN_DIR)]
    (state, _), (spare, _) = files = [_load_json(p) for p in paths]
    problems = [(p, why) for p, (_, why) in zip(paths, files) if why]
    spare = spare.get("alerts")
    alerts = state.setdefault("alerts", {})
    if isinstance(spare, dict) and isinstance(alerts, dict):
        for name, evening in spare.items():
            if isinstance(evening, str) and evening > str(alerts.get(name) or ""):
                alerts[name] = evening
    return state, problems


def save_state(state):
    """Save the state in STATE_DIR or, when that fails (full disk), in RUN_DIR,
    so that an alert that went out isn't sent again. Returns None, or what went
    wrong in STATE_DIR; raises OSError only when neither place works."""
    spare = os.path.join(RUN_DIR, "state.json")
    try:
        write_json_atomic(os.path.join(STATE_DIR, "state.json"), state)
    except OSError as e:
        write_json_atomic(spare, state)
        return f"{type(e).__name__}: {e}"
    try:
        os.unlink(spare)
    except OSError:
        pass
    return None


def record(result):
    write_json_atomic(os.path.join(WWW_DIR, "latest.json"), result)
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "history.jsonl"), "a") as f:
        f.write(json.dumps(result, ensure_ascii=False) + "\n")


def write_heartbeat(now, error=None):
    """Write WWW_DIR/run.json: that a run started now, and the window it is in
    or that comes next. The status page compares it with the clock, so it can
    tell when the checks have stopped. `error` (public text) says why a run
    could check nothing."""
    day, start, end = evening_window(now) or (None, None, None)
    if day is None:
        day = now.astimezone(TZ).date()
        start = sunset(day) - WINDOW_BEFORE_SUNSET
        end = dt.datetime.combine(day + dt.timedelta(days=1), WINDOW_END, TZ)
    beat = {"run_at": now.isoformat(timespec="seconds"),
            "window": {"start": start.isoformat(timespec="seconds"),
                       "end": end.isoformat(timespec="seconds")}}
    if error:
        beat["error"] = error
    try:
        write_json_atomic(os.path.join(WWW_DIR, "run.json"), beat)
    except OSError as e:  # the page will say the checks stopped; the check itself can go on
        log(f"run.json could not be written: {type(e).__name__}: {e}")


def run_lock():
    """Take the run lock, or return None if another run holds it.

    One run at a time, so overlapping runs can't both read the state, both
    alert and both save. The lock goes away with the process.
    """
    os.makedirs(STATE_DIR, exist_ok=True)
    f = open(os.path.join(STATE_DIR, "run.lock"), "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


# --- main -------------------------------------------------------------------

def run(args, config=None):
    """One check. Returns the exit status: 0 fine, 1 KNMI unreadable, station
    data missing, alert failed or another run busy. `config` is (topic, token); None only for
    runs that send nothing."""
    now = _now()
    lock = None
    if not args.dry_run:
        lock = run_lock()
        if lock is None:
            log("another skywatch run is still going; skipped this one")
            return 1
    try:
        if not (args.dry_run or args.html):
            write_heartbeat(now)
        return _run(args, config, now)
    finally:
        if lock:
            lock.close()


def _run(args, config, now):
    if not (args.dry_run or args.html or args.no_satellite):
        try:
            sat = mirror_satellite(now)
        except Exception as e:  # the image is a side show: never let it stop the sky check
            sat = f"error: unexpected {type(e).__name__}: {e}"
        if sat.startswith("error"):
            log(f"satellite {sat}")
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
        if args.html:
            with open(args.html, encoding="utf-8", errors="replace") as f:
                page = f.read()
        else:
            page = fetch(KNMI_URL)
        obs_time, stations = parse_page(page)
    except FETCH_ERRORS as e:
        # latest.json is public: a short description there, the details in the log.
        result.update(status="error", clear=None,
                      error=f"KNMI observations could not be read: {describe_error(e)}")
        if not args.dry_run:
            record(result)
        log(f"KNMI observations could not be read: {type(e).__name__}: {e}")
        if args.verbose or args.dry_run:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return 1

    age = (now - obs_time).total_seconds() / 60
    result.update(observed_at=obs_time.isoformat(timespec="minutes"), age_min=round(age, 1))
    state, state_problems = load_state()
    for path, problem in state_problems:
        # Go on without it: one alert too many is better than none.
        log(f"STATE NOT READ: {path}: {problem}. The alerts already sent this evening may be "
            "forgotten, so they may go out again")
    alerts = state.setdefault("alerts", {})
    if not isinstance(alerts, dict):
        log("state.json: 'alerts' is not an object; reset to {}")
        alerts = state["alerts"] = {}
    if "last_alert_evening" in state:  # pre-Kootwijk state: that alert was Amsterdam's
        alerts.setdefault("Amsterdam", state.pop("last_alert_evening"))
    future = age < -MAX_FUTURE_MIN
    if future and not args.ignore_age:
        log(f"observation time {obs_time.isoformat(timespec='minutes')} is {-age:.0f} min ahead of the clock (> {MAX_FUTURE_MIN})")
    stale = (age > MAX_AGE_MIN or future) and not args.ignore_age
    status = 1 if state_problems else 0
    state_changed = False
    problems = []
    missing = missing_stations(stations)
    if missing:
        problems.append(f"Not in KNMI's table (renamed or removed?): {', '.join(missing)}.")
    if win and not stale and not args.html and not args.dry_run:
        state_changed, silent = count_no_data(state, stations)
        silent = [n for n in silent if n not in missing]
        if silent:
            problems.append(f"No usable reading for {NO_DATA_RUNS} checks in a row or more: {', '.join(silent)}.")
    if problems:
        result["problems"] = problems
        log(f"STATION DATA MISSING: {' '.join(problems)}")
        status = 1
    locations = {}
    for name, cfg in LOCATIONS.items():
        loc = {"stations": {n: stations.get(n) for n in [cfg["primary"]] + cfg["others"]}}
        if stale:
            reason = (f"observation time is {-age:.0f} min ahead of the clock (> {MAX_FUTURE_MIN})"
                      if future else f"observation is {age:.0f} min old (> {MAX_AGE_MIN})")
            loc.update(status="stale", clear=None, reason=reason)
        else:
            ok, basis, why = decide(stations, cfg["primary"], cfg["others"])
            loc.update(status={True: "clear", False: "not_clear", None: "no_data"}[ok],
                       clear=ok, basis=basis, reason=why)
        loc["alerted_this_evening"] = alerts.get(name) == evening.isoformat()
        locations[name] = loc
    result["locations"] = locations

    # Alerts only inside the real window and from the live page, so a test with
    # --html, or --force-window by day, can't send one or use up tonight's.
    newly = [n for n, loc in locations.items() if loc["clear"] and not loc["alerted_this_evening"]]
    if newly and win and not (args.no_alert or args.dry_run or args.html):
        label = {"clear": "clear", "not_clear": "not clear", "stale": "no fresh data", "no_data": "no usable data"}
        msg = "\n".join(
            [f"Clear sky over {' and '.join(newly)}."]
            + [f"{n}: {label[loc['status']]} ({loc['reason']})" for n, loc in locations.items()]
            + [f"KNMI observation {obs_time:%H:%M}."])
        try:
            if config is None:
                raise ConfigError("no ntfy configuration loaded")
            ntfy(msg, config)
        except Exception as e:  # leave state alone so the next run retries
            # Neither the topic nor raw exception text goes into the log or the page.
            what = describe_error(e)
            result["alert_error"] = (f"The alert for {' and '.join(newly)} could not be sent "
                                     f"({what}); the next run will try again.")
            log(f"ALERT FAILED for {', '.join(newly)}: {what} ({type(e).__name__}); "
                "state left unchanged, the next run retries")
            status = 1
        else:
            for n in newly:
                alerts[n] = evening.isoformat()
                locations[n]["alerted_this_evening"] = True
            state["last_alert_at"] = now.isoformat(timespec="seconds")
            result["alert_sent"] = newly
            state_changed = False  # saved here, with the alert
            try:
                failed = save_state(state)
                if failed:
                    log(f"state.json could not be saved ({failed}); the alert is noted in {RUN_DIR} instead")
                    status = 1
            except OSError as e:
                # The alert went out, but without the saved state the next run
                # would send it again (every 10 minutes until this is fixed).
                result["state_error"] = ("The alert was sent but could not be recorded; "
                                         "later runs may send it again.")
                log(f"STATE NOT SAVED after the alert for {', '.join(newly)} was sent: "
                    f"{type(e).__name__}: {e}. Later runs will repeat the alert until "
                    f"{STATE_DIR}/state.json can be written")
                status = 1
    if state_changed:  # only the count of checks without data: losing it delays a warning, no more
        try:
            failed = save_state(state)
        except OSError as e:
            failed = f"{type(e).__name__}: {e}"
        if failed:
            log(f"state.json could not be saved: {failed}")
            status = 1

    if not args.dry_run:
        try:
            record(result)
        except OSError as e:
            log(f"the result could not be saved: {type(e).__name__}: {e}")
            status = 1
    if args.verbose or args.dry_run:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    return status


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force-window", action="store_true", help="run even outside the evening window")
    ap.add_argument("--no-alert", action="store_true", help="never send an ntfy alert")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the result; write nothing, send nothing, need no ntfy config")
    ap.add_argument("--ignore-age", action="store_true", help="don't skip old observations (for --html)")
    ap.add_argument("--html", help="parse this saved KNMI page instead of fetching; sends no alert")
    ap.add_argument("--no-satellite", action="store_true", help="don't mirror the KNMI satellite image")
    ap.add_argument("--check-config", action="store_true",
                    help="check that the ntfy topic and token are configured, send nothing, and exit")
    ap.add_argument("--test-ntfy", action="store_true", help="send a test notification and exit")
    ap.add_argument("--window", action="store_true", help="print today's window and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    if args.window:
        today = _now().date()
        ss = sunset(today)
        print(f"sunset {ss:%F %H:%M %Z}; window {ss - WINDOW_BEFORE_SUNSET:%H:%M} – 01:00")
        return 0
    config = None
    if not args.dry_run or args.check_config or args.test_ntfy:
        # Every real run needs the alert channel, so a missing one shows up in
        # the log at once, not only on the first clear evening.
        try:
            config = load_ntfy_config()
        except ConfigError as e:
            log(f"configuration error: {e}. Nothing was checked and no alert can be sent until this is fixed.")
            if not (args.dry_run or args.html or args.check_config or args.test_ntfy):
                write_heartbeat(_now(), error="The alert configuration is missing or invalid, "
                                              "so the sky is not being checked.")
            return 2
    if args.check_config:
        print(f"ntfy configuration ok: topic and token set ({TOKEN_FILE})")
        return 0
    if args.test_ntfy:
        try:
            status = ntfy(f"Test message from skywatch on {socket.gethostname()} — alerts are set up.",
                          config, tags="white_check_mark")
        except Exception as e:
            print(f"ntfy test failed: {describe_error(e)}", file=sys.stderr)
            return 1
        print(f"ntfy responded HTTP {status}")
        return 0
    return run(args, config)


if __name__ == "__main__":
    sys.exit(main())
