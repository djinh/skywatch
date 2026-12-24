# Amsterdam & Kootwijk clear-sky watch

Checks KNMI's live station observations on evenings and sends an ntfy push when
the sky over Amsterdam or Kootwijk is clear: at most one per location per
evening. The status page also shows KNMI's latest satellite image.
Code: <https://github.com/djinh/skywatch>.

## What it does

`skywatch.py` (Python 3 standard library only) runs from cron every 10 minutes.

0. **Satellite image (every run, all day).** It mirrors the image from
   <https://www.knmi.nl/nederland-nu/weer/actueel-weer/satellietbeelden>
   (KNMI overwrites `satlast.jpg` on its CDN with each new picture, roughly
   every 15 minutes) to `/var/lib/skywatch/www/satellite.jpg`. It sends the last
   ETag, so an unchanged image is a 304 with no download. A response that isn't
   a JPEG is rejected and the previous image stays. `satellite.json` next to
   it records KNMI's Last-Modified time, the last check, and the last error if
   any. The page swaps the image only when the ETag changes and flags it when
   KNMI's copy is over an hour old. `--no-satellite` skips this step.
1. **Window.** It only checks the sky from 1 hour before Amsterdam sunset
   (52.3676 N, 4.9041 E, computed with the NOAA solar formula) until 01:00
   Europe/Amsterdam. Outside that it exits after step 0.
2. **Fetch.** It reads <https://www.knmi.nl/nederland-nu/weer/waarnemingen>, takes the
   timestamp from the "Waarnemingen &lt;date&gt; &lt;time&gt; uur" heading, and reads
   *Weer* and *Zicht* for Schiphol, Voorschoten, Lelystad, De Bilt, Den Helder
   and Deelen.
   Columns are located by header name, and Zicht must be in metres. A row with fewer cells than the header
   may have shifted columns, so nothing in it is trusted: that station counts
   as having no data.
3. **Freshness.** If the observation is more than 40 minutes old, the reading
   is recorded as `stale` and nothing else happens.
4. **Decision.** Clear when Schiphol's Weer is `onbewolkt` or `licht bewolkt`
   **and** Schiphol's Zicht is at least 20000 m. If Schiphol has no Weer value,
   the other four stations vote, each applying the same test to its own
   values. It counts as clear when at least 3 of the 4 pass; a station with
   missing data never counts as passing.

   When the data needed to tell is missing, the result is `no_data`, not "not
   clear": stations without data could have made the majority, or Weer is clear
   but Zicht is empty.

   Any other Weer text counts as "not clear". That includes texts such as
   `droog na regen` (dry after rain), which say nothing about the clouds, so an
   alert for a sky that clears after rain can be up to about an hour late. This
   is deliberate.

   **Kootwijk** uses Deelen (about 15 km away) with the same test. It has no
   fallback stations: if Deelen has no Weer value, the result is `no_data`. The
   window is Amsterdam's for both (Kootwijk's sunset is about 4 minutes earlier).
   **Missing stations.** An empty cell is an ordinary gap. A station whose row
   is gone (renamed or dropped by KNMI), or a primary station without a usable
   reading for 18 checks in a row (3 hours), is a fault: it is logged
   (`STATION DATA MISSING …`), shown on the status page and makes the run exit
   with status 1. The checks and the vote carry on with what is left.
5. **Record.** Writes `/var/lib/skywatch/www/latest.json` and appends the same
   record to `/var/lib/skywatch/history.jsonl`, with one entry per location
   under `locations`.
   **Heartbeat.** Every run, all day, first writes
   `/var/lib/skywatch/www/run.json`: when it started, the window it is in or
   that comes next, and an `error` if the ntfy configuration kept it from
   checking anything. The page compares it with the clock: no run for 25
   minutes, a configuration error, or no new reading for 25 minutes inside the
   window shows a red "No check since …". The last reading is only shown as
   the current state inside the window while it is fresh; otherwise it is
   greyed and labelled with its time. An outside monitor can watch the same
   file: alarm when `run_at` is over 25 minutes old or `error` is set.
6. **Alert.** When a location is clear and has had no alert yet this evening,
   POSTs to the ntfy topic configured in `/etc/skywatch/ntfy.env` on
   `https://ntfy.sh`, with the bearer token and the title "Amsterdam & Kootwijk
   Sky Watch". The message names the newly clear location(s) and gives the
   status of both. The evening is recorded per location under `alerts` in
   `/var/lib/skywatch/state.json` only after a successful POST. A failed send
   is logged (`ALERT FAILED …`), shown on the status page, makes the run exit
   with status 1, and is retried on the next run. An evening runs from its
   window start until 01:00 the next night.

The topic name is not in this repository: anyone who knows a topic can
subscribe to it, and the repository is public. Pick a long random name, put it
in the config file, and subscribe to it in the ntfy app.

### Errors and exit status

| Exit | Meaning |
|---|---|
| 0 | ran normally (including outside the window) |
| 1 | the KNMI page couldn't be fetched or read, station data is missing (see *Missing stations*), an alert failed, a result couldn't be saved, the state couldn't be read or saved, or another run still held the lock (one run at a time, so overlapping runs can't alert twice) |
| 2 | the ntfy configuration is missing or invalid; nothing was checked |

If `state.json` can't be saved after an alert (a full disk), the alert is noted
in `/run/skywatch/state.json` instead, so later runs don't repeat it. Only when
both fail (`STATE NOT SAVED …`) do they send it again.

If `state.json` or its spare copy is there but can't be read, the run logs which
file and why (`STATE NOT READ …`) and exits 1, but still checks the sky. Alerts
already sent this evening may then go out once more. The next alert writes a good
file; until then every check in the window says it again, unless you delete the
bad one.

Details go to stderr (cron appends them to `/var/log/skywatch.log`). The
web-served `latest.json` and `satellite.json` only get a short description,
never raw exception text, and the topic and token are never logged. A failing
satellite download never stops the sky check.

Each request gets 60 seconds in total and each download has a size limit; a
download that ends early is refused. A redirect from the ntfy server counts as
a failed alert: following it would send the access token elsewhere.

## Files on the server

| Path | What |
|---|---|
| `/opt/skywatch/` | installed copy of this repo (code, page, deploy files), written by `install.sh`; not a git repo |
| `/opt/skywatch/VERSION` | deployed commit and time, e.g. `5ea4e8e deployed 2026-10-20T21:00:00+02:00` |
| `/etc/cron.d/skywatch` | copy of `deploy/skywatch.cron` |
| `/etc/nginx/snippets/skywatch.conf` | copy of `deploy/nginx-skywatch.conf`, included from the nginx site that serves the status page |
| `/etc/logrotate.d/skywatch` | copy of `deploy/logrotate-skywatch`: rotates the log and `history.jsonl` monthly and keeps 12 months, so older readings are deleted |
| `/etc/skywatch/ntfy.env` | `NTFY_TOPIC=…` and `NTFY_TOKEN=…` (root:root, mode 600, **not** in git). Shell-style: `KEY=value`, optional `export`, matching quotes, ` # comments`. `SKYWATCH_NTFY_TOPIC` in the environment overrides the topic; `SKYWATCH_TOKEN_FILE` points to another file |
| `/var/lib/skywatch/` | `state.json`, `history.jsonl`, `run.lock`, `www/` (served at `/skywatch/`: `index.html`, `latest.json`, `run.json`, `satellite.jpg`, `satellite.json`) |
| `/run/skywatch/state.json` | only after an alert that `state.json` couldn't record; the script creates the directory when it needs it |
| `/var/log/skywatch.log` | cron output (normally only errors) |

The status page is served at `/skywatch/`. It shows `latest.json` and
the satellite image, and refreshes every minute.

## Commands

```sh
sudo python3 /opt/skywatch/skywatch.py --window             # tonight's sunset and window
sudo python3 /opt/skywatch/skywatch.py --force-window --dry-run   # live check now, write/send nothing
sudo python3 /opt/skywatch/skywatch.py --force-window --no-alert -v  # live check now, update the page
sudo python3 /opt/skywatch/skywatch.py --check-config       # topic and token set? sends nothing
sudo python3 /opt/skywatch/skywatch.py --test-ntfy          # send a test push to the real topic
tail -n 5 /var/lib/skywatch/history.jsonl
```

`--html FILE` (parse a saved page) never sends an alert, and `--force-window`
sends none outside the window, so neither can use up tonight's. Inside the
window `--force-window` is an ordinary run; add `--no-alert` to be sure.
To allow more alerts tonight, delete `/var/lib/skywatch/state.json` and, if it
exists, `/run/skywatch/state.json`.

## Changing it

GitHub is the source of truth; don't edit `/opt/skywatch` directly, since the
next install overwrites it. Work in a clone of the repository on the server, then:

```sh
python3 -m unittest discover -s tests   # offline: saved KNMI page, mocked network and clock
# the tests of the page's script need `pip install mini-racer`; they are skipped without it
git commit -am "..." && git push
sudo bash install.sh        # from the clone
cat /opt/skywatch/VERSION   # what is running now
```

The installer is safe to re-run. Before it installs anything it checks, with
the clone's own code, the configuration, the unit tests, a live run on KNMI's
page (alerts off; this updates the page's data) and `nginx -t`. If one fails, the
installed version stays and the previous nginx files are put back. It refuses to deploy uncommitted changes
(override with `SKYWATCH_ALLOW_DIRTY=1`, which marks `VERSION` as `-dirty`) and
warns when the commit isn't pushed yet. It then copies the files into
`/opt/skywatch`, the script before the page, writes `VERSION` and reinstalls
the cron and logrotate files. With `SKYWATCH_PUBLIC_URL` set to the page's
address it also checks that the page answers. It asks for the ntfy token and topic (hidden input)
only when they are missing from `/etc/skywatch/ntfy.env`, and stops before
copying anything if the configuration is still incomplete. It sends no ntfy message unless
`SKYWATCH_TEST_NTFY=1` is set. It hooks the status page into the enabled
nginx site that already includes it, else `default`; set `SKYWATCH_NGINX_SITE`
to choose another.

Running `sudo bash /opt/skywatch/install.sh` reinstalls the system files and
repeats the live checks without changing the code. It doesn't run the unit
tests, which aren't installed.

To roll back, check out the earlier commit in the clone and run the installer
(it deploys whatever `HEAD` is):
`git checkout <commit> && sudo bash install.sh && git checkout main`.

To stop it: `sudo rm /etc/cron.d/skywatch`.

To remove the status page: delete the `include snippets/skywatch.conf;` line
from the nginx site that has it, then run `sudo nginx -t && sudo systemctl reload nginx`. The
installer keeps a backup of the original file as `/root/nginx-<site>.bak.*`.
