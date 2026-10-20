# Amsterdam & Kootwijk clear-sky watch

Checks KNMI's live station observations on evenings and sends an ntfy push when
the sky over Amsterdam or Kootwijk is clear: at most one per location per
evening. The status page also shows KNMI's latest satellite image. Runs on krakow.funk.org (moved from black.funk.org on 2026-10-20).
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
   Columns are located by header name, and Zicht is only trusted on rows with
   the full number of cells.
3. **Freshness.** If the observation is more than 40 minutes old, the reading
   is recorded as `stale` and nothing else happens.
4. **Decision.** Clear when Schiphol's Weer is `onbewolkt` or `licht bewolkt`
   **and** Schiphol's Zicht is at least 20000 m. If Schiphol has no Weer value,
   the other four stations vote, each applying the same test to its own
   values. It counts as clear when at least 3 of the 4 pass, and a station with
   missing data counts as not passing. If Schiphol has a Weer value but no Zicht,
   the result is not clear.

   **Kootwijk** uses Deelen (about 15 km away) with the same test. It has no
   fallback stations: if Deelen has no Weer value, Kootwijk is not clear. The
   window is Amsterdam's for both (Kootwijk's sunset is about 4 minutes earlier).
5. **Record.** Writes `/var/lib/skywatch/www/latest.json` and appends the same
   record to `/var/lib/skywatch/history.jsonl`, with one entry per location
   under `locations`.
6. **Alert.** When a location is clear and has had no alert yet this evening,
   POSTs to `https://ntfy.sh/djinh-skywatch-7k3q9x` with the bearer token and the
   title "Amsterdam & Kootwijk Sky Watch". The message names the newly clear
   location(s) and gives the status of both. The evening is recorded per
   location under `alerts` in `/var/lib/skywatch/state.json` only after a
   successful POST, so a failed
   send is retried on the next run. An evening runs from its window start
   until 01:00 the next night.

## Files on the server

| Path | What |
|---|---|
| `/opt/skywatch/` | installed copy of this repo (code, page, deploy files), written by `install.sh`; not a git repo |
| `/opt/skywatch/VERSION` | deployed commit and time, e.g. `5ea4e8e deployed 2026-10-20T21:00:00+02:00` |
| `/etc/cron.d/skywatch` | copy of `deploy/skywatch.cron` |
| `/etc/nginx/snippets/skywatch.conf` | copy of `deploy/nginx-skywatch.conf`, included from the port-80 server block of `/etc/nginx/sites-available/default` |
| `/etc/logrotate.d/skywatch` | copy of `deploy/logrotate-skywatch` |
| `/etc/skywatch/ntfy.env` | `NTFY_TOKEN=…` (root:root, mode 600, **not** in git) |
| `/var/lib/skywatch/` | `state.json`, `history.jsonl`, `www/` (served at `/skywatch/`: `index.html`, `latest.json`, `satellite.jpg`, `satellite.json`) |
| `/var/log/skywatch.log` | cron output (normally only errors) |

Status page: <http://krakow.funk.org/skywatch/> (also <http://46.23.87.179/skywatch/>). It shows `latest.json` and
the satellite image, and refreshes every minute.

## Commands

```sh
sudo python3 /opt/skywatch/skywatch.py --window             # tonight's sunset and window
sudo python3 /opt/skywatch/skywatch.py --force-window --dry-run   # live check now, write/send nothing
sudo python3 /opt/skywatch/skywatch.py --force-window --no-alert -v  # live check now, update the page
sudo python3 /opt/skywatch/skywatch.py --test-ntfy          # send a test push
tail -n 5 /var/lib/skywatch/history.jsonl
```

`--force-window` never sends a real alert, so it can't use up tonight's one alert.
To allow more alerts tonight, delete `/var/lib/skywatch/state.json`.

## Changing it

GitHub is the source of truth; don't edit `/opt/skywatch` directly, since the
next install overwrites it. Work in a clone (on krakow:
`/home/alexlh/claude/skywatch`), then:

```sh
git commit -am "..." && git push
sudo bash install.sh        # from the clone
cat /opt/skywatch/VERSION   # what is running now
```

The installer is safe to re-run. It refuses to deploy uncommitted changes
(override with `SKYWATCH_ALLOW_DIRTY=1`, which marks `VERSION` as `-dirty`) and
warns when the commit isn't pushed yet. It copies the files into
`/opt/skywatch`, writes `VERSION`, reinstalls the cron/nginx/logrotate files,
and runs the tests. It asks for the ntfy token only when `/etc/skywatch/ntfy.env`
is missing. The nginx site defaults to `default`; set `SKYWATCH_NGINX_SITE` to
use another.

Running `sudo bash /opt/skywatch/install.sh` reinstalls the system files and
reruns the tests without changing the code.

To roll back, check out the earlier commit in the clone and run the installer
(it deploys whatever `HEAD` is):
`git checkout <commit> && sudo bash install.sh && git checkout main`.

To stop it: `sudo rm /etc/cron.d/skywatch`.

To remove the status page: delete the `include snippets/skywatch.conf;` line
from `/etc/nginx/sites-available/default`, then run `sudo nginx -t && sudo systemctl reload nginx`. The
installer keeps a backup of the original file as `/root/nginx-<site>.bak.*`.
