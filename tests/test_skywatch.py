"""Offline tests for skywatch.py: saved KNMI page, mocked HTTP and clock.

Run from the repository root:  python3 -m unittest discover -s tests -v
Nothing here touches the network, /etc, /var or a real ntfy topic.
"""

import contextlib
import datetime as dt
import http.client
import http.server
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import skywatch  # noqa: E402

TZ = skywatch.TZ
FIXTURE = os.path.join(HERE, "fixtures", "waarnemingen.html")
FIXTURE_TIME = "18 december 2026 09:30 uur"
TOPIC = "example-topic-for-tests"
TOKEN = "tk_example_token_for_tests"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 100


def load_fixture():
    with open(FIXTURE, encoding="utf-8") as f:
        return f.read()


def set_station(page, name, weer=None, zicht=None, drop_cells=0):
    """Change one station's row in the saved page: Weer (cell 1), Zicht (cell 9),
    or drop cells after the station name to make the row incomplete."""
    m = re.search(r"<tr>\s*<td[^>]*>" + re.escape(name) + r"</td>.*?</tr>", page, re.S)
    assert m, name
    cells = re.findall(r"<td[^>]*>(.*?)</td>", m.group(0), re.S)
    if weer is not None:
        cells[1] = weer
    if zicht is not None:
        cells[9] = str(zicht)
    if drop_cells:
        del cells[1:1 + drop_cells]
    row = "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
    return page[:m.start()] + row + page[m.end():]


def page_at(local_time, **stations):
    """The saved page with its heading moved to `local_time` (HH:MM, 18 Dec) and
    the given stations set to (weer, zicht)."""
    page = load_fixture().replace(FIXTURE_TIME, f"18 december 2026 {local_time} uur")
    for name, (weer, zicht) in stations.items():
        page = set_station(page, name.replace("_", " "), weer, zicht)
    return page


def at(hh, mm, day=18):
    return dt.datetime(2026, 12, day, hh, mm, tzinfo=TZ)


class FakeResponse:
    def __init__(self, body=b"", status=200, headers=None):
        self._body, self.status = body, status
        self.headers = http.client.HTTPMessage()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self, n=-1):
        return self._body if n is None or n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeNet:
    """Stands in for urllib.request.urlopen. Each URL maps to a response or an
    exception; every request is recorded."""

    def __init__(self, knmi=None, sat=None, ntfy=None):
        self.routes = {
            skywatch.KNMI_URL: knmi,
            skywatch.SAT_URL: sat if sat is not None else FakeResponse(
                JPEG, headers={"ETag": '"e1"', "Last-Modified": "Fri, 18 Dec 2026 15:21:36 GMT"}),
            f"{skywatch.NTFY_SERVER}/{TOPIC}": ntfy if ntfy is not None else FakeResponse(b"{}"),
        }
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        if req.full_url not in self.routes:
            raise AssertionError(f"unexpected request to {req.full_url}")
        r = self.routes[req.full_url]
        if isinstance(r, BaseException):
            raise r
        if callable(r):
            return r(req)
        return r

    def calls(self, url):
        return [r for r in self.requests if r.full_url == url]

    @property
    def ntfy_calls(self):
        return self.calls(f"{skywatch.NTFY_SERVER}/{TOPIC}")


def html_response(page):
    return FakeResponse(page.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"})


def args(**kw):
    base = dict(force_window=False, no_alert=False, dry_run=False, ignore_age=False, html=None,
                no_satellite=False, check_config=False, test_ntfy=False, window=False, verbose=False)
    base.update(kw)
    return SimpleNamespace(**base)


class TempDirs(unittest.TestCase):
    """Each test gets its own state, web and config directories."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = os.path.join(self.tmp.name, "state")
        self.www_dir = os.path.join(self.tmp.name, "state", "www")
        self.config_file = os.path.join(self.tmp.name, "ntfy.env")
        self.write_config(f"NTFY_TOKEN={TOKEN}\nNTFY_TOPIC={TOPIC}\n")
        for name, value in (("STATE_DIR", self.state_dir), ("WWW_DIR", self.www_dir),
                            ("RUN_DIR", os.path.join(self.tmp.name, "run")),
                            ("TOKEN_FILE", self.config_file)):
            p = mock.patch.object(skywatch, name, value)
            p.start()
            self.addCleanup(p.stop)
        # ntfy has its own opener (no redirects); send it to the same fake as the rest.
        p = mock.patch.object(skywatch, "NTFY_OPENER", SimpleNamespace(
            open=lambda req, timeout: urllib.request.urlopen(req, timeout=timeout)))
        p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(skywatch.TOPIC_ENV, None)

    def write_config(self, text):
        with open(self.config_file, "w") as f:
            f.write(text)

    def run_skywatch(self, net, now, a=None, config=(TOPIC, TOKEN)):
        err = io.StringIO()
        with mock.patch.object(skywatch, "_now", return_value=now), \
                mock.patch("urllib.request.urlopen", net), contextlib.redirect_stderr(err):
            code = skywatch.run(a or args(), config)
        return code, err.getvalue()

    def beat(self):
        with open(os.path.join(self.www_dir, "run.json")) as f:
            return json.load(f)

    def latest(self):
        with open(os.path.join(self.www_dir, "latest.json")) as f:
            return json.load(f)

    def read(self, *parts):
        with open(os.path.join(*parts)) as f:
            return f.read()


# --- configuration -----------------------------------------------------------

class ConfigTests(TempDirs):
    def test_reads_topic_and_token(self):
        self.write_config(f'# ntfy\nNTFY_TOKEN="{TOKEN}"\n\nexport NTFY_TOPIC=\'{TOPIC}\'\n')
        self.assertEqual(skywatch.load_ntfy_config(), (TOPIC, TOKEN))

    def test_quoted_value_with_trailing_comment(self):
        self.write_config(f'NTFY_TOKEN="{TOKEN}"  # from the ntfy web app\nNTFY_TOPIC={TOPIC} # alerts\n')
        self.assertEqual(skywatch.load_ntfy_config(), (TOPIC, TOKEN))

    def test_single_quotes_and_spaces_around_equals(self):
        self.write_config(f"NTFY_TOKEN = '{TOKEN}'\nNTFY_TOPIC = {TOPIC}\n")
        self.assertEqual(skywatch.load_ntfy_config(), (TOPIC, TOKEN))

    def test_hash_inside_a_value_is_kept(self):
        self.write_config(f'NTFY_TOKEN=ab#cd\nNTFY_TOPIC={TOPIC}\nX="a # b"\n')
        self.assertEqual(skywatch.load_ntfy_config(), (TOPIC, "ab#cd"))
        self.assertEqual(skywatch.read_env_file(self.config_file)["X"], "a # b")

    def test_byte_order_mark_is_ignored(self):
        with open(self.config_file, "w", encoding="utf-8") as f:
            f.write(f"\ufeffNTFY_TOKEN={TOKEN}\nNTFY_TOPIC={TOPIC}\n")
        self.assertEqual(skywatch.load_ntfy_config(), (TOPIC, TOKEN))

    def test_unterminated_quote_is_an_error(self):
        self.write_config(f'NTFY_TOKEN="{TOKEN}\nNTFY_TOPIC={TOPIC}\n')
        with self.assertRaisesRegex(skywatch.ConfigError, "line 1 \\(NTFY_TOKEN\\).*closing") as cm:
            skywatch.load_ntfy_config()
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_text_after_closing_quote_is_an_error(self):
        self.write_config(f'NTFY_TOKEN="{TOKEN}"x\nNTFY_TOPIC={TOPIC}\n')
        with self.assertRaisesRegex(skywatch.ConfigError, "after the closing quote") as cm:
            skywatch.load_ntfy_config()
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_env_var_overrides_topic(self):
        os.environ[skywatch.TOPIC_ENV] = "other-topic"
        self.assertEqual(skywatch.load_ntfy_config(), ("other-topic", TOKEN))

    def test_missing_topic_is_an_error(self):
        self.write_config(f"NTFY_TOKEN={TOKEN}\n")
        with self.assertRaisesRegex(skywatch.ConfigError, "NTFY_TOPIC is not set") as cm:
            skywatch.load_ntfy_config()
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_invalid_topic_is_not_echoed(self):
        bad = "has space/and slash"
        self.write_config(f"NTFY_TOKEN={TOKEN}\nNTFY_TOPIC={bad}\n")
        with self.assertRaisesRegex(skywatch.ConfigError, "not a valid ntfy topic") as cm:
            skywatch.load_ntfy_config()
        self.assertNotIn(bad, str(cm.exception))

    def test_missing_token_is_an_error(self):
        self.write_config(f"NTFY_TOPIC={TOPIC}\n")
        with self.assertRaisesRegex(skywatch.ConfigError, "NTFY_TOKEN is not set") as cm:
            skywatch.load_ntfy_config()
        self.assertNotIn(TOPIC, str(cm.exception))

    def test_missing_file_is_an_error(self):
        os.unlink(self.config_file)
        with self.assertRaisesRegex(skywatch.ConfigError, "cannot read"):
            skywatch.load_ntfy_config()

    def test_no_topic_in_the_code(self):
        source = self.read(skywatch.__file__)
        self.assertNotRegex(source, r"ntfy\.sh/[A-Za-z0-9_-]")

    def test_main_without_topic_logs_and_exits_nonzero_without_checking(self):
        self.write_config(f"NTFY_TOKEN={TOKEN}\n")
        net = FakeNet(knmi=html_response(page_at("16:30")))
        err = io.StringIO()
        with mock.patch.object(skywatch, "_now", return_value=at(16, 35)), \
                mock.patch("urllib.request.urlopen", net), contextlib.redirect_stderr(err):
            code = skywatch.main([])
        self.assertEqual(code, 2)
        self.assertIn("configuration error: NTFY_TOPIC is not set", err.getvalue())
        self.assertEqual(net.requests, [])
        self.assertNotIn(TOKEN, err.getvalue())
        beat = self.beat()
        self.assertEqual(beat["run_at"], "2026-12-18T16:35:00+01:00")
        self.assertIn("configuration is missing or invalid", beat["error"])
        self.assertNotIn(self.config_file, json.dumps(beat))

    def test_dry_run_needs_no_config(self):
        os.unlink(self.config_file)
        out = io.StringIO()
        with mock.patch.object(skywatch, "_now", return_value=at(16, 35)), \
                contextlib.redirect_stdout(out):
            code = skywatch.main(["--dry-run", "--html", FIXTURE, "--ignore-age"])
        self.assertEqual(code, 0)
        self.assertIn('"Amsterdam"', out.getvalue())

    def test_check_config(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(skywatch.main(["--check-config"]), 0)
        self.assertNotIn(TOPIC, out.getvalue())
        self.assertNotIn(TOKEN, out.getvalue())

    def test_ntfy_posts_to_configured_topic(self):
        net = FakeNet()
        with mock.patch("urllib.request.urlopen", net):
            skywatch.ntfy("hello", (TOPIC, TOKEN))
        (req,) = net.ntfy_calls
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(req.data, b"hello")

    def test_test_ntfy_failure_is_one_line_and_nonzero(self):
        raw = "raw server detail that must stay private"
        failure = urllib.error.HTTPError(f"{skywatch.NTFY_SERVER}/{TOPIC}", 500, raw, None, None)
        net = FakeNet(ntfy=failure)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("urllib.request.urlopen", net), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = skywatch.main(["--test-ntfy"])
        self.assertEqual(code, 1)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertTrue(err.getvalue().startswith("ntfy test failed: HTTP 500"))
        for leak in (raw, TOPIC, TOKEN):
            self.assertNotIn(leak, err.getvalue())
            self.assertNotIn(leak, out.getvalue())

    def test_test_ntfy_success_still_prints_status(self):
        net = FakeNet()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("urllib.request.urlopen", net), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = skywatch.main(["--test-ntfy"])
        self.assertEqual(code, 0)
        self.assertIn("HTTP 200", out.getvalue())


# --- parsing -------------------------------------------------------------------

class ParseTests(unittest.TestCase):
    def test_saved_page(self):
        obs, stations = skywatch.parse_page(load_fixture())
        self.assertEqual(obs, at(9, 30))
        self.assertEqual(stations["Schiphol"], {"weer": "geheel bewolkt", "zicht_m": 40000})
        self.assertEqual(stations["Deelen"]["weer"], "droog na regen")
        for name in ("Voorschoten", "Lelystad", "De Bilt", "Den Helder"):
            self.assertIn(name, stations)
        # Empty Weer and Zicht cells read as missing, not as zero or "".
        self.assertEqual(stations["Lauwersoog"], {"weer": None, "zicht_m": None})

    def test_incomplete_row_is_not_trusted(self):
        # Two cells missing: the wind direction "ZZO 4" would land under Weer.
        page = set_station(load_fixture(), "Schiphol", drop_cells=2)
        _, stations = skywatch.parse_page(page)
        self.assertEqual(stations["Schiphol"], {"weer": None, "zicht_m": None})

    def test_incomplete_primary_row_falls_back_to_the_others(self):
        page = load_fixture()
        for n in ("Voorschoten", "Lelystad", "De Bilt"):
            page = set_station(page, n, "onbewolkt", 30000)
        page = set_station(page, "Schiphol", drop_cells=2)
        _, stations = skywatch.parse_page(page)
        ok, basis, _ = skywatch.decide(stations, "Schiphol", ["Voorschoten", "Lelystad", "De Bilt", "Den Helder"])
        self.assertEqual((ok, basis), (True, "majority"))

    def test_number_under_weer_is_ignored(self):
        _, stations = skywatch.parse_page(set_station(load_fixture(), "Schiphol", "7.2"))
        self.assertIsNone(stations["Schiphol"]["weer"])

    def test_unknown_month_is_a_format_error(self):
        page = load_fixture().replace("18 december", "18 decembre")
        with self.assertRaises(skywatch.PageFormatError):
            skywatch.parse_page(page)

    def test_impossible_date_is_a_format_error(self):
        page = load_fixture().replace("18 december", "31 februari")
        with self.assertRaises(skywatch.PageFormatError):
            skywatch.parse_page(page)

    def test_missing_heading(self):
        with self.assertRaisesRegex(skywatch.PageFormatError, "heading"):
            skywatch.parse_page(load_fixture().replace("Waarnemingen 18", "Metingen 18"))

    def test_missing_column(self):
        with self.assertRaisesRegex(skywatch.PageFormatError, "header"):
            skywatch.parse_page(load_fixture().replace(">Zicht<br>", ">Uitzicht<br>"))


    def test_visibility_in_another_unit_is_a_format_error(self):
        page = load_fixture()
        self.assertEqual(page.count(">Zicht<br>(m)<"), 1)
        for unit in ("(km)", ""):
            with self.subTest(unit=unit), self.assertRaisesRegex(skywatch.PageFormatError, "metres"):
                skywatch.parse_page(page.replace(">Zicht<br>(m)<", f">Zicht<br>{unit}<"))


class DecideTests(unittest.TestCase):
    OTHERS = ["Voorschoten", "Lelystad", "De Bilt", "Den Helder"]

    def st(self, weer, zicht):
        return {"weer": weer, "zicht_m": zicht}

    def test_primary_clear(self):
        ok, basis, _ = skywatch.decide({"Schiphol": self.st("onbewolkt", 25000)}, "Schiphol", self.OTHERS)
        self.assertEqual((ok, basis), (True, "Schiphol"))

    def test_primary_low_visibility(self):
        ok, _, _ = skywatch.decide({"Schiphol": self.st("licht bewolkt", 19999)}, "Schiphol", self.OTHERS)
        self.assertFalse(ok)

    def test_primary_clear_weer_without_zicht_is_unknown(self):
        ok, basis, why = skywatch.decide({"Schiphol": self.st("onbewolkt", None)}, "Schiphol", self.OTHERS)
        self.assertEqual((ok, basis), (None, "Schiphol"))
        self.assertIn("no visibility", why)

    def test_primary_cloudy_without_zicht_is_not_clear(self):
        ok, _, _ = skywatch.decide({"Schiphol": self.st("geheel bewolkt", None)}, "Schiphol", self.OTHERS)
        self.assertIs(ok, False)

    def test_majority_three_of_four(self):
        s = {n: self.st("onbewolkt", 30000) for n in self.OTHERS[:3]}
        s["Den Helder"] = self.st("geheel bewolkt", 30000)
        self.assertEqual(skywatch.decide(s, "Schiphol", self.OTHERS)[:2], (True, "majority"))

    def test_majority_undecided_when_missing_data_could_tip_it(self):
        s = {n: self.st("onbewolkt", 30000) for n in self.OTHERS[:2]}  # two have no data
        self.assertEqual(skywatch.decide(s, "Schiphol", self.OTHERS)[:2], (None, "majority"))

    def test_majority_not_clear_when_missing_data_cannot_tip_it(self):
        s = {n: self.st("geheel bewolkt", 30000) for n in self.OTHERS[:2]}
        self.assertEqual(skywatch.decide(s, "Schiphol", self.OTHERS)[:2], (False, "majority"))

    def test_no_fallback_for_kootwijk(self):
        ok, basis, why = skywatch.decide({}, "Deelen", [])
        self.assertEqual((ok, basis), (None, "Deelen"))
        self.assertIn("not in KNMI's table", why)
        _, _, why = skywatch.decide({"Deelen": self.st(None, 30000)}, "Deelen", [])
        self.assertIn("no cloud value", why)


class WindowTests(unittest.TestCase):
    def test_sunset_amsterdam_mid_december(self):
        ss = skywatch.sunset(dt.date(2026, 12, 18))
        self.assertLess(abs(ss - at(16, 28)), dt.timedelta(minutes=3))

    def test_window_edges(self):
        start = skywatch.sunset(dt.date(2026, 12, 18)) - skywatch.WINDOW_BEFORE_SUNSET
        self.assertIsNone(skywatch.evening_window(start - dt.timedelta(minutes=1)))
        self.assertEqual(skywatch.evening_window(start)[0], dt.date(2026, 12, 18))
        self.assertEqual(skywatch.evening_window(at(0, 59, day=19))[0], dt.date(2026, 12, 18))
        self.assertIsNone(skywatch.evening_window(at(1, 0, day=19)))
        self.assertIsNone(skywatch.evening_window(at(12, 0)))

    def test_window_from_utc_clock(self):
        self.assertEqual(skywatch.evening_window(
            dt.datetime(2026, 12, 18, 23, 30, tzinfo=dt.timezone.utc))[0], dt.date(2026, 12, 18))


# --- whole runs ---------------------------------------------------------------

CLEAR_PAGE = dict(Schiphol=("onbewolkt", 35000), Deelen=("geheel bewolkt", 20000))


class HeartbeatTests(TempDirs):
    def test_outside_window_names_the_next_window(self):
        self.run_skywatch(FakeNet(), at(12, 0))
        beat = self.beat()
        self.assertEqual(beat["run_at"], "2026-12-18T12:00:00+01:00")
        self.assertTrue(beat["window"]["start"].startswith("2026-12-18T15:2"), beat)
        self.assertEqual(beat["window"]["end"], "2026-12-19T01:00:00+01:00")
        self.assertNotIn("error", beat)

    def test_after_midnight_names_the_running_window(self):
        self.run_skywatch(FakeNet(knmi=http.client.BadStatusLine("x")), at(0, 30, day=19))
        self.assertEqual(self.beat()["window"]["end"], "2026-12-19T01:00:00+01:00")

    def test_good_run_clears_the_configuration_error(self):
        skywatch.write_heartbeat(at(11, 50), error="broken")
        self.run_skywatch(FakeNet(), at(12, 0))
        self.assertNotIn("error", self.beat())

    def test_skipped_run_leaves_no_heartbeat(self):
        held = skywatch.run_lock()
        self.addCleanup(held.close)
        self.run_skywatch(FakeNet(), at(12, 0))
        self.assertFalse(os.path.exists(os.path.join(self.www_dir, "run.json")))

    def test_write_failure_does_not_stop_the_alert(self):
        real = skywatch.write_json_atomic

        def failing(path, obj):
            if path.endswith("run.json"):
                raise OSError(28, "No space left on device")
            return real(path, obj)

        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        with mock.patch.object(skywatch, "write_json_atomic", failing):
            code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 0)
        self.assertIn("run.json could not be written", err)
        self.assertEqual(len(net.ntfy_calls), 1)

    def test_checking_the_configuration_is_not_a_run(self):
        self.write_config("")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(skywatch.main(["--check-config"]), 2)
        self.assertFalse(os.path.exists(os.path.join(self.www_dir, "run.json")))


class RunTests(TempDirs):
    def test_clear_evening_alerts_once(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual((code, err), (0, ""))
        (req,) = net.ntfy_calls
        self.assertIn(b"Clear sky over Amsterdam.", req.data)
        latest = self.latest()
        self.assertEqual(latest["alert_sent"], ["Amsterdam"])
        self.assertTrue(latest["locations"]["Amsterdam"]["alerted_this_evening"])
        state = json.loads(self.read(self.state_dir, "state.json"))
        self.assertEqual(state["alerts"], {"Amsterdam": "2026-12-18"})
        # Ten minutes later: still clear, no second alert.
        code, _ = self.run_skywatch(net, at(16, 45))
        self.assertEqual(code, 0)
        self.assertEqual(len(net.ntfy_calls), 1)
        self.assertEqual(len(self.read(self.state_dir, "history.jsonl").splitlines()), 2)

    def test_not_clear_sends_nothing(self):
        net = FakeNet(knmi=html_response(page_at("16:30")))
        self.assertEqual(self.run_skywatch(net, at(16, 35))[0], 0)
        self.assertEqual(net.ntfy_calls, [])
        self.assertEqual(self.latest()["locations"]["Amsterdam"]["status"], "not_clear")

    def test_outside_window_only_mirrors_satellite(self):
        net = FakeNet()
        code, _ = self.run_skywatch(net, at(12, 0))
        self.assertEqual(code, 0)
        self.assertEqual([r.full_url for r in net.requests], [skywatch.SAT_URL])
        self.assertFalse(os.path.exists(os.path.join(self.www_dir, "latest.json")))

    def test_stale_observation_sends_nothing(self):
        net = FakeNet(knmi=html_response(page_at("15:30", **CLEAR_PAGE)))
        self.assertEqual(self.run_skywatch(net, at(16, 35))[0], 0)
        self.assertEqual(net.ntfy_calls, [])
        self.assertEqual(self.latest()["locations"]["Amsterdam"]["status"], "stale")

    def test_future_observation_sends_nothing(self):
        net = FakeNet(knmi=html_response(page_at("16:45", **CLEAR_PAGE)))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 0)
        self.assertEqual(net.ntfy_calls, [])
        amsterdam = self.latest()["locations"]["Amsterdam"]
        self.assertEqual(amsterdam["status"], "stale")
        self.assertIn("ahead of the clock", amsterdam["reason"])
        self.assertIn("observation time 2026-12-18T16:45", err)
        self.assertIn("10 min ahead of the clock", err)

    def test_observation_slightly_ahead_is_decided(self):
        net = FakeNet(knmi=html_response(page_at("16:38", **CLEAR_PAGE)))
        code, _ = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 0)
        self.assertEqual(len(net.ntfy_calls), 1)
        self.assertEqual(self.latest()["locations"]["Amsterdam"]["status"], "clear")

    def test_bad_alerts_state_is_reset(self):
        os.makedirs(self.state_dir)
        with open(os.path.join(self.state_dir, "state.json"), "w") as f:
            json.dump({"alerts": []}, f)
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 0)
        self.assertEqual(len(net.ntfy_calls), 1)
        self.assertIn("state.json: 'alerts' is not an object; reset to {}", err)
        state = json.loads(self.read(self.state_dir, "state.json"))
        self.assertIsInstance(state["alerts"], dict)
        self.assertEqual(state["alerts"]["Amsterdam"], "2026-12-18")

    def test_unreadable_state_is_logged_and_alert_saved(self):
        path = os.path.join(self.state_dir, "state.json")
        os.makedirs(self.state_dir)
        for broken, reason in (("{\"alerts\":", "JSONDecodeError"), ("", "JSONDecodeError"),
                               ("[]", "not a JSON object")):
            with self.subTest(broken=broken):
                if os.path.exists(path):
                    os.unlink(path)
                spare = os.path.join(skywatch.RUN_DIR, "state.json")
                if os.path.exists(spare):
                    os.unlink(spare)
                net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
                with open(path, "w") as f:
                    f.write(broken)
                code, err = self.run_skywatch(net, at(16, 35))
                self.assertEqual(code, 1)
                self.assertIn(f"{path} can't be read: {reason}", err)
                self.assertIn("the record of alerts already sent may be lost", err)
                self.assertIn("this evening's alert may go out again", err)
                if broken:
                    self.assertNotIn(broken, err)
                self.assertEqual(len(net.ntfy_calls), 1)
                state = json.loads(self.read(self.state_dir, "state.json"))
                self.assertEqual(state["alerts"], {"Amsterdam": "2026-12-18"})
                code, err = self.run_skywatch(net, at(16, 45))
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(len(net.ntfy_calls), 1)

    def test_bad_state_on_not_clear_evening_is_logged_each_run(self):
        path = os.path.join(self.state_dir, "state.json")
        os.makedirs(self.state_dir)
        with open(path, "w") as f:
            f.write("")
        net = FakeNet(knmi=html_response(page_at("16:30")))
        for now in (at(16, 35), at(16, 45)):
            code, err = self.run_skywatch(net, now)
            self.assertEqual(code, 1)
            self.assertIn(f"{path} can't be read: JSONDecodeError", err)
            self.assertEqual(net.ntfy_calls, [])
            self.assertEqual(self.latest()["locations"]["Amsterdam"]["status"], "not_clear")
        self.assertEqual(len(self.read(self.state_dir, "history.jsonl").splitlines()), 2)

    def test_state_directory_read_error_still_sends_and_records_alert(self):
        path = os.path.join(self.state_dir, "state.json")
        os.makedirs(path)
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn(f"{path} can't be read: IsADirectoryError", err)
        self.assertEqual(len(net.ntfy_calls), 1)
        spare = json.loads(self.read(skywatch.RUN_DIR, "state.json"))
        self.assertEqual(spare["alerts"], {"Amsterdam": "2026-12-18"})
        code, err = self.run_skywatch(net, at(16, 45))
        self.assertEqual(code, 1)
        self.assertIn(f"{path} can't be read: IsADirectoryError", err)
        self.assertEqual(len(net.ntfy_calls), 1)

    def test_bad_state_file_does_not_hide_alerts_in_the_other_copy(self):
        state_path = os.path.join(self.state_dir, "state.json")
        spare_path = os.path.join(skywatch.RUN_DIR, "state.json")
        os.makedirs(self.state_dir)
        os.makedirs(skywatch.RUN_DIR)
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))

        skywatch.write_json_atomic(state_path, {"alerts": {"Amsterdam": "2026-12-18"}})
        with open(spare_path, "w") as f:
            f.write("[]")
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn(f"{spare_path} can't be read: not a JSON object", err)
        self.assertEqual(net.ntfy_calls, [])
        os.unlink(spare_path)
        os.makedirs(spare_path)
        code, err = self.run_skywatch(net, at(16, 40))
        self.assertEqual(code, 1)
        self.assertIn(f"{spare_path} can't be read: IsADirectoryError", err)
        self.assertEqual(net.ntfy_calls, [])
        os.rmdir(spare_path)

        os.unlink(state_path)
        with open(state_path, "w") as f:
            f.write("{")
        skywatch.write_json_atomic(spare_path, {"alerts": {"Amsterdam": "2026-12-18"}})
        code, err = self.run_skywatch(net, at(16, 45))
        self.assertEqual(code, 1)
        self.assertIn(f"{state_path} can't be read: JSONDecodeError", err)
        self.assertEqual(net.ntfy_calls, [])

    def test_bad_satellite_metadata_is_still_silent(self):
        os.makedirs(self.www_dir)
        with open(os.path.join(self.www_dir, "satellite.json"), "w") as f:
            f.write("[]")
        net = FakeNet(knmi=html_response(page_at("16:30")))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(net.ntfy_calls, [])

    def rename(self, page, *names):
        for n in names:
            self.assertIn(f">{n}<", page)
            page = page.replace(f">{n}<", f">{n} Nieuw<")
        return page

    def test_renamed_station_without_fallback_is_no_data_and_loud(self):
        page = self.rename(page_at("16:30", Deelen=("onbewolkt", 35000)), "Deelen")
        net = FakeNet(knmi=html_response(page))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("STATION DATA MISSING: Not in KNMI's table (renamed or removed?): Deelen.", err)
        latest = self.latest()
        self.assertEqual(latest["locations"]["Kootwijk"]["status"], "no_data")
        self.assertIsNone(latest["locations"]["Kootwijk"]["clear"])
        self.assertIn("Deelen", latest["problems"][0])
        self.assertEqual(latest["locations"]["Amsterdam"]["status"], "not_clear")
        self.assertEqual(net.ntfy_calls, [])

    def test_renamed_primary_still_votes_and_alerts_but_is_loud(self):
        clear = ("onbewolkt", 35000)
        page = self.rename(page_at("16:30", Voorschoten=clear, Lelystad=clear, De_Bilt=clear), "Schiphol")
        net = FakeNet(knmi=html_response(page))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("Schiphol", err)
        self.assertEqual(self.latest()["alert_sent"], ["Amsterdam"])
        self.assertEqual(len(net.ntfy_calls), 1)

    def test_renamed_fallback_station_is_loud_too(self):
        page = self.rename(page_at("16:30", **CLEAR_PAGE), "Den Helder")
        code, err = self.run_skywatch(FakeNet(knmi=html_response(page)), at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("Den Helder", err)
        self.assertEqual(self.latest()["alert_sent"], ["Amsterdam"])

    def test_empty_weer_everywhere_is_no_data(self):
        page = page_at("16:30", **{n.replace(" ", "_"): ("", 35000) for n in
                                   ("Schiphol", "Voorschoten", "Lelystad", "De Bilt", "Den Helder", "Deelen")})
        code, err = self.run_skywatch(FakeNet(knmi=html_response(page)), at(16, 35))
        self.assertEqual((code, err), (0, ""))  # one gap is no fault yet
        self.assertEqual({l["status"] for l in self.latest()["locations"].values()}, {"no_data"})

    def test_primary_without_data_for_hours_becomes_a_fault(self):
        gap = FakeNet(knmi=html_response(page_at("16:30", Deelen=("", 35000))))
        with mock.patch.object(skywatch, "NO_DATA_RUNS", 3):
            self.assertEqual(self.run_skywatch(gap, at(16, 35)), (0, ""))
            self.assertEqual(self.run_skywatch(gap, at(16, 45)), (0, ""))
            code, err = self.run_skywatch(gap, at(16, 55))
            self.assertEqual(code, 1)
            self.assertIn("No usable reading for 3 checks in a row or more: Deelen.", err)
            # One good reading ends it, and the count starts again.
            good = FakeNet(knmi=html_response(page_at("17:00")))
            self.assertEqual(self.run_skywatch(good, at(17, 5)), (0, ""))
            self.assertEqual(self.run_skywatch(FakeNet(knmi=html_response(
                page_at("17:10", Deelen=("", 35000)))), at(17, 15)), (0, ""))

    def test_counting_gaps_keeps_the_alert_record(self):
        page = page_at("16:30", Schiphol=("onbewolkt", 35000), Deelen=("", 35000))
        net = FakeNet(knmi=html_response(page))
        self.run_skywatch(net, at(16, 35))
        self.run_skywatch(net, at(16, 45))
        self.assertEqual(len(net.ntfy_calls), 1)
        state = json.loads(self.read(self.state_dir, "state.json"))
        self.assertEqual(state["no_data_runs"], {"Deelen": 2})
        self.assertEqual(state["alerts"], {"Amsterdam": "2026-12-18"})

    def test_good_readings_write_no_state(self):
        code, err = self.run_skywatch(FakeNet(knmi=html_response(page_at("16:30"))), at(16, 35))
        self.assertEqual(code, 0)
        self.assertNotIn("state.json can't be read", err)
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "state.json")))

    def test_force_window_never_alerts(self):
        net = FakeNet(knmi=html_response(page_at("11:55", **CLEAR_PAGE)))
        self.assertEqual(self.run_skywatch(net, at(12, 0), args(force_window=True))[0], 0)
        self.assertEqual(net.ntfy_calls, [])

    def test_alert_failure_is_logged_retried_and_not_raw(self):
        raw = "raw server detail that must stay private"
        failure = urllib.error.HTTPError(f"{skywatch.NTFY_SERVER}/{TOPIC}", 500, raw, None, None)
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)), ntfy=failure)
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("ALERT FAILED for Amsterdam: HTTP 500", err)
        latest_text = self.read(self.www_dir, "latest.json")
        self.assertIn("could not be sent (HTTP 500)", json.loads(latest_text)["alert_error"])
        for leak in (raw, TOPIC, TOKEN):
            self.assertNotIn(leak, latest_text)
            self.assertNotIn(leak, err)
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "state.json")))
        # The next run retries and succeeds.
        net.routes[f"{skywatch.NTFY_SERVER}/{TOPIC}"] = FakeResponse(b"{}")
        code, err = self.run_skywatch(net, at(16, 45))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(net.ntfy_calls), 2)
        self.assertNotIn("alert_error", self.latest())

    def test_state_write_failure_after_sent_alert_is_loud(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        real = skywatch.write_json_atomic

        def failing(path, obj):
            if path.endswith("state.json"):
                raise OSError(28, "No space left on device")
            return real(path, obj)

        with mock.patch.object(skywatch, "write_json_atomic", failing):
            code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertEqual(len(net.ntfy_calls), 1)
        self.assertIn("STATE NOT SAVED after the alert for Amsterdam was sent", err)
        latest_text = self.read(self.www_dir, "latest.json")
        latest = json.loads(latest_text)
        self.assertEqual(latest["alert_sent"], ["Amsterdam"])
        self.assertIn("could not be recorded", latest["state_error"])
        self.assertNotIn("No space left", latest_text)

    def full_disk(self, *also):
        """Writes below STATE_DIR (and `also`) fail as on a full disk."""
        real = skywatch.write_atomic

        def failing(path, data):
            if path.startswith((self.state_dir, *also)):
                raise OSError(28, "No space left on device")
            return real(path, data)
        return mock.patch.object(skywatch, "write_atomic", failing)

    def test_full_disk_alerts_once(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        self.assertFalse(os.path.exists(skywatch.RUN_DIR))  # as after a boot: made when needed
        with self.full_disk():
            for minute in (35, 45, 55):
                code, err = self.run_skywatch(net, at(16, minute))
                self.assertEqual(code, 1)
                self.assertIn("could not be saved", err)
        self.assertEqual(len(net.ntfy_calls), 1)
        # With room again the note moves into state.json at the next save.
        net.routes[skywatch.KNMI_URL] = html_response(page_at("17:00", Schiphol=("onbewolkt", 35000),
                                                              Deelen=("onbewolkt", 35000)))
        self.assertEqual(self.run_skywatch(net, at(17, 5)), (0, ""))
        self.assertEqual(self.latest()["alert_sent"], ["Kootwijk"])
        state = json.loads(self.read(self.state_dir, "state.json"))
        self.assertEqual(state["alerts"], {"Amsterdam": "2026-12-18", "Kootwijk": "2026-12-18"})
        self.assertFalse(os.path.exists(os.path.join(skywatch.RUN_DIR, "state.json")))

    def test_nowhere_to_save_the_state_is_loud(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        with self.full_disk(skywatch.RUN_DIR):
            code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("STATE NOT SAVED", err)

    def test_old_note_in_run_dir_changes_nothing(self):
        os.makedirs(self.state_dir)
        skywatch.write_json_atomic(os.path.join(self.state_dir, "state.json"), {"alerts": {"Amsterdam": "2026-12-18"}})
        for spare in ({"alerts": {"Amsterdam": "2026-12-10", "Kootwijk": 5}}, {"alerts": []}, []):
            skywatch.write_json_atomic(os.path.join(skywatch.RUN_DIR, "state.json"), spare)
            state, problems = skywatch.load_state()
            self.assertEqual(state["alerts"], {"Amsterdam": "2026-12-18"})
            self.assertEqual(len(problems), 0 if isinstance(spare, dict) else 1)
            if problems:
                self.assertEqual(problems[0][1], "not a JSON object")

    def test_saved_page_in_the_window_sends_no_alert(self):
        saved = os.path.join(self.tmp.name, "saved.html")
        with open(saved, "w", encoding="utf-8") as f:
            f.write(page_at("09:00", **CLEAR_PAGE))
        net = FakeNet()
        code, _ = self.run_skywatch(net, at(16, 35), args(html=saved, ignore_age=True))
        self.assertEqual(code, 0)
        self.assertEqual(self.latest()["locations"]["Amsterdam"]["status"], "clear")
        self.assertEqual(net.requests, [])
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "state.json")))

    def test_alert_network_error_is_not_silent(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)),
                      ntfy=urllib.error.URLError(OSError("Temporary failure in name resolution")))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("network error", err)
        self.assertNotIn("name resolution", self.read(self.www_dir, "latest.json"))

    def test_knmi_incomplete_read_is_caught(self):
        net = FakeNet(knmi=http.client.IncompleteRead(b"partial"))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("IncompleteRead", err)
        latest = self.latest()
        self.assertEqual(latest["status"], "error")
        self.assertEqual(latest["error"],
                         "KNMI observations could not be read: incomplete or malformed HTTP response")

    def test_knmi_bad_status_line_is_caught(self):
        net = FakeNet(knmi=http.client.BadStatusLine("garbage"))
        self.assertEqual(self.run_skywatch(net, at(16, 35))[0], 1)
        self.assertNotIn("garbage", self.read(self.www_dir, "latest.json"))

    def test_knmi_page_change_error_is_generic_on_the_page(self):
        net = FakeNet(knmi=html_response("<html><h2>Something else</h2></html>"))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("heading found", err)
        self.assertEqual(self.latest()["error"],
                         "KNMI observations could not be read: page format not recognised")

    def test_knmi_unknown_charset(self):
        page = page_at("16:30", **CLEAR_PAGE).encode("utf-8")
        net = FakeNet(knmi=FakeResponse(page, headers={"Content-Type": "text/html; charset=x-bogus"}))
        self.assertEqual(self.run_skywatch(net, at(16, 35))[0], 0)
        self.assertEqual(len(net.ntfy_calls), 1)

    def test_satellite_failure_does_not_stop_the_alert(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)),
                      sat=http.client.IncompleteRead(b"x"))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 0)
        self.assertIn("satellite error: IncompleteRead", err)
        self.assertEqual(len(net.ntfy_calls), 1)
        meta = json.loads(self.read(self.www_dir, "satellite.json"))
        self.assertEqual(meta["error"], "incomplete or malformed HTTP response")

    def test_satellite_metadata_write_failure_does_not_stop_the_alert(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        real = skywatch.write_json_atomic

        def failing(path, obj):
            if path.endswith("satellite.json"):
                raise OSError(28, "No space left on device")
            return real(path, obj)

        with mock.patch.object(skywatch, "write_json_atomic", failing):
            code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 0)
        self.assertIn("cannot write", err)
        self.assertEqual(len(net.ntfy_calls), 1)

    def test_satellite_unexpected_error_does_not_stop_the_run(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        with mock.patch.object(skywatch, "mirror_satellite", side_effect=KeyError("boom")):
            code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 0)
        self.assertIn("unexpected KeyError", err)
        self.assertEqual(len(net.ntfy_calls), 1)

    def test_state_dir_separate_from_www_dir(self):
        self.www_dir = os.path.join(self.tmp.name, "public")
        with mock.patch.object(skywatch, "WWW_DIR", self.www_dir), \
                mock.patch.object(skywatch, "STATE_DIR", os.path.join(self.tmp.name, "private", "state")):
            net = FakeNet(knmi=html_response(page_at("16:30")))
            self.assertEqual(self.run_skywatch(net, at(16, 35))[0], 0)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "private", "state", "history.jsonl")))

    def test_overlapping_run_is_skipped(self):
        held = skywatch.run_lock()
        self.addCleanup(held.close)
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        code, err = self.run_skywatch(net, at(16, 35))
        self.assertEqual(code, 1)
        self.assertIn("another skywatch run is still going", err)
        self.assertEqual(net.requests, [])
        held.close()
        self.assertEqual(self.run_skywatch(net, at(16, 35))[0], 0)
        self.assertEqual(len(net.ntfy_calls), 1)

    def test_dry_run_writes_and_sends_nothing(self):
        net = FakeNet(knmi=html_response(page_at("16:30", **CLEAR_PAGE)))
        with contextlib.redirect_stdout(io.StringIO()):
            code, _ = self.run_skywatch(net, at(16, 35), args(dry_run=True), config=None)
        self.assertEqual(code, 0)
        self.assertEqual(net.ntfy_calls, [])
        self.assertFalse(os.path.exists(self.state_dir))


class SatelliteTests(TempDirs):
    def mirror(self, net, now=None):
        with mock.patch("urllib.request.urlopen", net):
            return skywatch.mirror_satellite(now or at(12, 0))

    def meta(self):
        return json.loads(self.read(self.www_dir, "satellite.json"))

    def image(self):
        with open(os.path.join(self.www_dir, "satellite.jpg"), "rb") as f:
            return f.read()

    def test_new_image(self):
        status = self.mirror(FakeNet())
        self.assertTrue(status.startswith("updated"))
        self.assertEqual(self.image(), JPEG)
        self.assertEqual(self.meta()["modified"], "2026-12-18T16:21:36+01:00")
        self.assertEqual(self.meta()["etag"], '"e1"')

    def test_unchanged_image_sends_etag(self):
        self.mirror(FakeNet())
        not_modified = urllib.error.HTTPError(skywatch.SAT_URL, 304, "Not Modified", None, None)
        net = FakeNet(sat=not_modified)
        self.assertEqual(self.mirror(net), "unchanged")
        self.assertEqual(net.requests[0].get_header("If-none-match"), '"e1"')

    def test_not_a_jpeg_keeps_previous_image(self):
        self.mirror(FakeNet())
        status = self.mirror(FakeNet(sat=FakeResponse(b"<html>error</html>")))
        self.assertTrue(status.startswith("error"))
        self.assertEqual(self.image(), JPEG)
        self.assertEqual(self.meta()["error"], "not a JPEG of acceptable size")

    def test_too_large_keeps_previous_image(self):
        self.mirror(FakeNet())
        with mock.patch.object(skywatch, "SAT_MAX_BYTES", 50):
            self.mirror(FakeNet(sat=FakeResponse(b"\xff\xd8" + b"\x01" * 200)))
        self.assertEqual(self.image(), JPEG)

    def test_bad_last_modified_is_not_an_error(self):
        net = FakeNet(sat=FakeResponse(JPEG, headers={"ETag": '"e2"', "Last-Modified": "yesterday-ish"}))
        self.assertTrue(self.mirror(net).startswith("updated"))
        self.assertIsNone(self.meta()["modified"])
        self.assertEqual(self.meta()["etag"], '"e2"')

    def test_last_modified_without_zone_is_utc(self):
        net = FakeNet(sat=FakeResponse(JPEG, headers={"Last-Modified": "Fri, 18 Dec 2026 15:21:36 -0000"}))
        self.mirror(net)
        self.assertEqual(self.meta()["modified"], "2026-12-18T16:21:36+01:00")

    def test_corrupt_metadata_is_replaced(self):
        os.makedirs(self.www_dir)
        with open(os.path.join(self.www_dir, "satellite.json"), "w") as f:
            f.write("[1, 2")
        self.assertTrue(self.mirror(FakeNet()).startswith("updated"))


    def test_cut_off_download_keeps_previous_image_and_etag(self):
        self.mirror(FakeNet())
        cut = FakeResponse(JPEG[:50], headers={"ETag": '"e2"', "Content-Length": str(len(JPEG))})
        self.assertIn("IncompleteRead", self.mirror(FakeNet(sat=cut)))
        self.assertEqual(self.image(), JPEG)
        self.assertEqual(self.meta()["etag"], '"e1"')


class LocalServerTests(unittest.TestCase):
    """The real urllib code against a server on this machine."""

    def serve(self, do):
        class Handler(http.server.BaseHTTPRequestHandler):
            do_GET = do_POST = do

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("localhost", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://localhost:{srv.server_port}"

    @staticmethod
    def trickle(h):
        try:
            for _ in range(100):
                h.wfile.write(b"x")
                h.wfile.flush()
                time.sleep(0.05)
        except OSError:
            pass  # the client gave up, as it should

    def assert_gives_up(self, do):
        url = self.serve(do)
        start = time.monotonic()
        with mock.patch.object(skywatch, "REQUEST_MAX_S", 0.4), self.assertRaises(OSError) as cm:
            skywatch.fetch(url)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(skywatch.describe_error(cm.exception), "timed out")

    def test_trickling_body_hits_the_deadline(self):
        def do(h):
            h.send_response(200)
            h.end_headers()
            self.trickle(h)
        self.assert_gives_up(do)

    def test_trickling_headers_hit_the_deadline(self):
        self.assert_gives_up(self.trickle)

    def test_oversized_page_is_refused(self):
        def do(h):
            h.send_response(200)
            h.end_headers()
            h.wfile.write(b"x" * 2000)
        url = self.serve(do)
        with mock.patch.object(skywatch, "PAGE_MAX_BYTES", 1000), self.assertRaises(skywatch.PageFormatError):
            skywatch.fetch(url)

    def test_cut_off_page_is_refused(self):
        def do(h):
            h.send_response(200)
            h.send_header("Content-Length", "5000")
            h.end_headers()
            h.wfile.write(b"x" * 100)
        with self.assertRaises(http.client.IncompleteRead):
            skywatch.fetch(self.serve(do))

    def test_ntfy_redirect_is_a_failure_and_the_token_stays_home(self):
        seen = []

        def elsewhere(h):
            seen.append(h.headers.get("Authorization"))
            h.send_response(200)
            h.end_headers()

        for code in (301, 302, 303, 307, 308):
            target = self.serve(elsewhere)

            def redirect(h):
                h.rfile.read(int(h.headers["Content-Length"]))
                h.send_response(code)
                h.send_header("Location", target)
                h.end_headers()

            with self.subTest(code=code), mock.patch.object(skywatch, "NTFY_SERVER", self.serve(redirect)):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    skywatch.ntfy("hello", (TOPIC, TOKEN))
                self.assertEqual(cm.exception.code, code)
                cm.exception.close()
        self.assertEqual(seen, [])

    def test_ntfy_post_arrives(self):
        seen = []

        def do(h):
            seen.append((h.command, h.path, h.headers["Authorization"],
                         h.rfile.read(int(h.headers["Content-Length"]))))
            h.send_response(200)
            h.end_headers()

        with mock.patch.object(skywatch, "NTFY_SERVER", self.serve(do)):
            self.assertEqual(skywatch.ntfy("hello", (TOPIC, TOKEN)), 200)
        self.assertEqual(seen, [("POST", f"/{TOPIC}", f"Bearer {TOKEN}", b"hello")])


class WriteAtomicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_failure_leaves_no_temp_file(self):
        path = os.path.join(self.tmp.name, "x.json")
        with mock.patch("os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                skywatch.write_atomic(path, b"data")
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_bare_file_name(self):
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)
        skywatch.write_atomic("plain.txt", b"ok")
        with open(os.path.join(self.tmp.name, "plain.txt"), "rb") as f:
            self.assertEqual(f.read(), b"ok")


if __name__ == "__main__":
    unittest.main()
