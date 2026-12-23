"""Tests of the status page's script: the real script from www/index.html, run
in V8 with a stand-in for the document and for fetch.

Needs `pip install mini-racer`; skipped without it.
"""

import json
import os
import re
import unittest

try:
    from py_mini_racer import MiniRacer
except ImportError:
    MiniRacer = None

PAGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "www", "index.html")

STUBS = """
const els = {};
const document = { getElementById: id => els[id] ??= { innerHTML: "", src: "" } };
const setInterval = () => 0;
const fetch = async url => {
  const body = FILES[url.split("?")[0]];
  return { ok: body !== undefined, status: body !== undefined ? 200 : 404,
           headers: { get: () => NOW }, json: async () => body };
};
"""

WINDOW = {"start": "2026-12-18T15:27:00+01:00", "end": "2026-12-19T01:00:00+01:00"}


def reading(checked_at, status="clear", **extra):
    return {"checked_at": checked_at, "locations": {
        "Amsterdam": {"status": status, "reason": "Schiphol: x", "stations": {"Schiphol": None}}}, **extra}


def beat(run_at, **extra):
    return {"run_at": run_at, "window": WINDOW, **extra}


@unittest.skipUnless(MiniRacer, "mini-racer is not installed")
class PageTests(unittest.TestCase):
    def render(self, now_utc, latest=None, run=None):
        """The html of the verdict cards at `now_utc` (HTTP date time part)."""
        files = {k: v for k, v in (("latest.json", latest), ("run.json", run)) if v is not None}
        with open(PAGE, encoding="utf-8") as f:
            script = re.search(r"<script>(.*?)</script>", f.read(), re.S).group(1)
        js = MiniRacer()
        js.eval(f"const FILES = {json.dumps(files)}; const NOW = {json.dumps(now_utc)};" + STUBS + script)
        return js.eval("els.locations.innerHTML")

    def test_fresh_reading_in_the_window(self):
        out = self.render("Fri, 18 Dec 2026 19:05:00 GMT", reading("2026-12-18T20:00:01+01:00"),
                          beat("2026-12-18T20:00:01+01:00"))
        self.assertIn('class="verdict clear">Amsterdam: Clear sky<', out)
        self.assertNotIn("No check since", out)

    def test_last_night_is_not_shown_as_current_by_day(self):
        out = self.render("Fri, 18 Dec 2026 11:05:00 GMT", reading("2026-12-18T00:50:01+01:00"),
                          beat("2026-12-18T12:00:01+01:00"))
        self.assertIn('class="verdict none">Amsterdam: last reading', out)
        self.assertNotIn('class="verdict clear"', out)
        self.assertNotIn("No check since", out)  # nothing is wrong by day

    def test_stopped_checks(self):
        for now in ("Fri, 18 Dec 2026 19:26:00 GMT", "Sun, 20 Dec 2026 11:00:00 GMT"):
            out = self.render(now, reading("2026-12-18T20:00:00+01:00"), beat("2026-12-18T20:00:00+01:00"))
            self.assertIn("No check since", out)
            self.assertNotIn('class="verdict clear"', out)

    def test_two_missed_runs_are_tolerated(self):
        out = self.render("Fri, 18 Dec 2026 19:24:00 GMT", reading("2026-12-18T20:00:00+01:00"),
                          beat("2026-12-18T20:00:00+01:00"))
        self.assertNotIn("No check since", out)

    def test_runs_without_readings_in_the_window(self):
        out = self.render("Fri, 18 Dec 2026 19:05:00 GMT", reading("2026-12-18T19:20:00+01:00"),
                          beat("2026-12-18T20:00:00+01:00"))
        self.assertIn("The sky checks are failing", out)
        self.assertNotIn('class="verdict clear"', out)

    def test_start_of_the_window_waits_for_the_first_run(self):
        out = self.render("Fri, 18 Dec 2026 14:29:00 GMT", reading("2026-12-18T00:50:00+01:00"),
                          beat("2026-12-18T15:20:00+01:00"))
        self.assertNotIn("No check since", out)
        self.assertIn("last reading", out)

    def test_configuration_error(self):
        out = self.render("Fri, 18 Dec 2026 19:05:00 GMT", reading("2026-12-18T20:00:00+01:00"),
                          beat("2026-12-18T20:00:00+01:00", error="config <broken>"))
        self.assertIn("config &lt;broken&gt;", out)
        self.assertNotIn('class="verdict clear"', out)

    def test_missing_files(self):
        self.assertIn("No check since", self.render("Fri, 18 Dec 2026 19:05:00 GMT", reading("2026-12-18T20:00:00+01:00")))
        out = self.render("Fri, 18 Dec 2026 11:00:00 GMT", None, beat("2026-12-18T11:55:00+01:00"))
        self.assertIn("No reading yet", out)
        self.assertNotIn("No check since", out)

    def test_station_problems_and_no_data(self):
        out = self.render("Fri, 18 Dec 2026 19:05:00 GMT",
                          reading("2026-12-18T20:00:00+01:00", "no_data", problems=["Not in the table: <x>."]),
                          beat("2026-12-18T20:00:00+01:00"))
        self.assertIn("Station data missing", out)
        self.assertIn("&lt;x&gt;", out)
        self.assertIn('class="verdict no_data">Amsterdam: No data<', out)
        self.assertIn("not in KNMI's table", out)


if __name__ == "__main__":
    unittest.main()
