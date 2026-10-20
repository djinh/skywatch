# Amsterdam clear-sky watch

Checks KNMI's live station observations on evenings and sends one ntfy push per
evening when the sky over Amsterdam is clear. Runs on black.funk.org.

## What it does

`skywatch.py` (Python 3 standard library only) runs from cron every 10 minutes.

1. **Window.** It only acts from 1 hour before Amsterdam sunset
   (52.3676 N, 4.9041 E, computed with the NOAA solar formula) until 01:00
   Europe/Amsterdam. Outside that it exits without fetching anything.
2. **Fetch.** It reads <https://www.knmi.nl/nederland-nu/weer/waarnemingen>, takes the
   timestamp from the "Waarnemingen &lt;date&gt; &lt;time&gt; uur" heading, and reads
   *Weer* and *Zicht* for Schiphol, Voorschoten, Lelystad, De Bilt and Den Helder.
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
5. **Record.** Writes `/var/lib/skywatch/www/latest.json` and appends the same
   record to `/var/lib/skywatch/history.jsonl`.
6. **Alert.** When clear and no alert has gone out yet for this evening, POSTs
   to `https://ntfy.sh/djinh-skywatch-7k3q9x` with the bearer token and the title
   "Amsterdam Sky Watch". The evening is recorded in
   `/var/lib/skywatch/state.json` only after a successful POST, so a failed
   send is retried on the next run. An evening runs from its window start
   until 01:00 the next night.

## Files on the server

| Path | What |
|---|---|
| `/opt/skywatch/` | this git repo (code, page, deploy files) |
| `/etc/cron.d/skywatch` | copy of `deploy/skywatch.cron` |
| `/etc/nginx/snippets/skywatch.conf` | copy of `deploy/nginx-skywatch.conf`, included from the port-80 server block of `/etc/nginx/sites-available/fuji-remote` |
| `/etc/logrotate.d/skywatch` | copy of `deploy/logrotate-skywatch` |
| `/etc/skywatch/ntfy.env` | `NTFY_TOKEN=…` (root:root, mode 600, **not** in git) |
| `/var/lib/skywatch/` | `state.json`, `history.jsonl`, `www/` (served at `/skywatch/`) |
| `/var/log/skywatch.log` | cron output (normally only errors) |

Status page: <http://black.funk.org/skywatch/>. It shows `latest.json` and
refreshes every minute.

## Commands

```sh
sudo python3 /opt/skywatch/skywatch.py --window             # tonight's sunset and window
sudo python3 /opt/skywatch/skywatch.py --force-window --dry-run   # live check now, write/send nothing
sudo python3 /opt/skywatch/skywatch.py --force-window --no-alert -v  # live check now, update the page
sudo python3 /opt/skywatch/skywatch.py --test-ntfy          # send a test push
tail -n 5 /var/lib/skywatch/history.jsonl
```

`--force-window` never sends a real alert, so it can't use up tonight's one alert.
To allow another alert tonight, delete `/var/lib/skywatch/state.json`.

## Changing it

Edit the files in `/opt/skywatch` (or in a copy), then run `sudo bash install.sh`
from that directory. The installer is safe to re-run: it copies the files into
`/opt/skywatch`, commits any changes, reinstalls the cron/nginx/logrotate files,
and runs the tests. It asks for the ntfy token only when `/etc/skywatch/ntfy.env`
is missing.

To stop it: `sudo rm /etc/cron.d/skywatch`.

To remove the status page: delete the `include snippets/skywatch.conf;` line
from `fuji-remote`, then run `sudo nginx -t && sudo systemctl reload nginx`. The
installer keeps a backup of the original file as `/root/nginx-fuji-remote.bak.*`.
