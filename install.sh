#!/bin/bash
# Install or update the Amsterdam clear-sky watch on this server.
# Run as root from a git clone (github.com/djinh/skywatch):   sudo bash install.sh
# Safe to re-run: it copies the committed code to /opt/skywatch, records the
# deployed commit in /opt/skywatch/VERSION and reinstalls the system files.
# /opt/skywatch is a plain installed copy, not a repo; history lives on GitHub.
# It never sends an ntfy message unless SKYWATCH_TEST_NTFY=1 is set.
# Everything is checked with the clone's own code first (configuration, unit
# tests, a live run, nginx); if a check fails, the installed version stays.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
ROOT="${SKYWATCH_INSTALL_ROOT:-}"  # only for tests/test_install.py: a directory to install into
REPO=$ROOT/opt/skywatch
STATE=$ROOT/var/lib/skywatch
ETC=$ROOT/etc/skywatch
NGINX=$ROOT/etc/nginx
# nginx site to hook the status page into: $SKYWATCH_NGINX_SITE if set, else
# the enabled site that already includes it, else "default".
SITE_NAME="${SKYWATCH_NGINX_SITE:-}"
if [ -z "$SITE_NAME" ]; then
  # grep finds nothing on a fresh server: `|| true` keeps pipefail from ending the script here.
  SITE_NAME="$( { grep -l '^[[:space:]]*include snippets/skywatch.conf;' "$NGINX"/sites-enabled/* 2>/dev/null || true; } | head -n 1 | xargs -r basename)"
  SITE_NAME="${SITE_NAME:-default}"
fi

step() { printf '\n== %s\n' "$*"; }
# The clone belongs to a normal user: trust it for these calls only, and never
# let root rewrite its index (GIT_OPTIONAL_LOCKS=0 stops status refreshing it).
srcgit() { GIT_OPTIONAL_LOCKS=0 git -c safe.directory="$SRC" -C "$SRC" "$@"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo bash $0)"

step "Preflight"
command -v python3 >/dev/null || die "python3 not found"
command -v git     >/dev/null || die "git not found"
systemctl is-active --quiet nginx || die "nginx is not running"
if ! command -v cron >/dev/null && ! systemctl list-unit-files cron.service cronie.service 2>/dev/null | grep -q '^cron'; then
  die "no cron daemon installed. Nothing has been changed; tell Claude and decide whether to install cron (apt install cron) or use a systemd timer."
fi
python3 -c 'import zoneinfo; zoneinfo.ZoneInfo("Europe/Amsterdam")' || die "Europe/Amsterdam time zone data missing (apt install tzdata)"
echo "ok: python3 $(python3 -c 'import platform;print(platform.python_version())'), git, nginx, cron, tzdata"

step "ntfy topic and token in $ETC/ntfy.env"
# Checked before any code is copied, so a missing topic or token can't leave
# new code in place that fails every cron run. The topic is the alert
# channel's name and works like a password: it lives only in this root-only
# file, never in the repo. Neither value is printed.
install -d -m 700 -o root -g root "$ETC"
config_has() {  # config_has KEY: is KEY set in ntfy.env, read exactly as skywatch.py reads it?
  [ -s "$ETC/ntfy.env" ] || return 1
  local rc=0
  PYTHONDONTWRITEBYTECODE=1 python3 - "$SRC" "$ETC/ntfy.env" "$1" <<'PY' || rc=$?
import sys
sys.path.insert(0, sys.argv[1])
import skywatch
try:
    values = skywatch.read_env_file(sys.argv[2])
except (OSError, ValueError) as e:  # messages name the line and key, never a value
    print(f"ERROR: cannot read {sys.argv[2]}: {e}", file=sys.stderr)
    sys.exit(2)
sys.exit(0 if values.get(sys.argv[3]) else 1)
PY
  [ "$rc" -le 1 ] || die "fix $ETC/ntfy.env by hand (see above), then re-run; nothing installed"
  return "$rc"
}
ask_secret() {  # ask_secret KEY PROMPT: append KEY=<hidden input> to ntfy.env
  local value
  read -rsp "$2 (input hidden): " value; echo
  [ -n "$value" ] || die "empty $1"
  # A last line without a newline would swallow the new key.
  if [ -s "$ETC/ntfy.env" ] && [ -n "$(tail -c 1 "$ETC/ntfy.env")" ]; then echo >> "$ETC/ntfy.env"; fi
  ( umask 077; printf '%s=%s\n' "$1" "$value" >> "$ETC/ntfy.env" )
  echo "$1 saved"
}
for key in NTFY_TOKEN NTFY_TOPIC; do
  if config_has "$key"; then
    echo "$key already set, leaving it alone"
  elif [ -t 0 ]; then
    case $key in
      NTFY_TOKEN) ask_secret NTFY_TOKEN "Paste the ntfy access token" ;;
      NTFY_TOPIC) ask_secret NTFY_TOPIC "Type the ntfy topic (letters, digits, - and _; make it long and random)" ;;
    esac
  else
    echo "WARNING: $key missing from $ETC/ntfy.env and no terminal to ask on. Add it there by hand, or re-run in a terminal: sudo bash $SRC/install.sh"
  fi
done
[ -e "$ETC/ntfy.env" ] && chown root:root "$ETC/ntfy.env" && chmod 600 "$ETC/ntfy.env"
ls -l "$ETC/ntfy.env" 2>/dev/null || true
PYTHONDONTWRITEBYTECODE=1 python3 "$SRC/skywatch.py" --check-config \
  || die "ntfy configuration incomplete (see above). Nothing installed; fix $ETC/ntfy.env and re-run"

step "Source in $SRC"
if [ "$SRC" = "$REPO" ]; then
  echo "running from the installed copy: reinstalling system files only, code unchanged ($(cat "$REPO/VERSION" 2>/dev/null || echo 'version unknown'))"
else
  srcgit rev-parse --git-dir >/dev/null 2>&1 || die "$SRC is not a git clone. Run this from a clone of github.com/djinh/skywatch."
  VERSION="$(srcgit rev-parse --short HEAD)"
  if [ -n "$(srcgit status --porcelain --untracked-files=no)" ]; then
    VERSION="$VERSION-dirty"
    [ "${SKYWATCH_ALLOW_DIRTY:-}" = 1 ] || die "uncommitted changes in $SRC. Commit them first, or set SKYWATCH_ALLOW_DIRTY=1 to deploy them anyway."
    echo "WARNING: deploying uncommitted changes (VERSION will say -dirty)"
  fi
  [ -n "$(srcgit branch -r --contains HEAD --list 'origin/*' 2>/dev/null)" ] || echo "WARNING: commit ${VERSION%-dirty} is not pushed to GitHub yet"

  # Offline tests (saved KNMI page, mocked network): nothing is installed if they fail.
  ( cd "$SRC" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests ) \
    || die "unit tests failed in $SRC; nothing installed"
fi

step "Live check (forced run on KNMI's page, alerts off)"
# With the new code, before it is installed. This also writes run.json, which
# the new status page needs from the start.
python3 "$SRC/skywatch.py" --force-window --no-alert -v || die "live check failed (see above); nothing installed"

step "nginx: /skywatch/ on the port-80 server block of $SITE_NAME"
[ -e "$NGINX/sites-enabled/$SITE_NAME" ] || die "nginx site $SITE_NAME not found in $NGINX/sites-enabled; set SKYWATCH_NGINX_SITE. Nothing installed"
SITE="$(readlink -f "$NGINX/sites-enabled/$SITE_NAME")"
SNIPPET=$NGINX/snippets/skywatch.conf
OLD_SNIPPET=""
BACKUP=""
if [ -e "$SNIPPET" ]; then OLD_SNIPPET="$(mktemp)"; cp -p "$SNIPPET" "$OLD_SNIPPET"; fi
restore_nginx() {
  if [ -n "$OLD_SNIPPET" ]; then cp -p "$OLD_SNIPPET" "$SNIPPET"; rm -f "$OLD_SNIPPET"; else rm -f "$SNIPPET"; fi
  if [ -n "$BACKUP" ]; then cp -p "$BACKUP" "$SITE"; fi
}
install -D -m 644 "$SRC/deploy/nginx-skywatch.conf" "$SNIPPET"
if grep -q 'include snippets/skywatch.conf;' "$SITE"; then
  echo "include already present in $SITE"
else
  BACKUP="$ROOT/root/nginx-$SITE_NAME.bak.$(date +%Y%m%d%H%M%S)"   # outside sites-enabled on purpose
  cp -p "$SITE" "$BACKUP"
  python3 - "$SITE" <<'PY' || { restore_nginx; die "left $SITE unchanged, nothing installed. Add 'include snippets/skywatch.conf;' to the right server block by hand, then re-run."; }
import re, sys
path = sys.argv[1]
lines = open(path).read().split("\n")
depth, blocks, cur = 0, [], None
for i, raw in enumerate(lines):
    code = raw.split("#", 1)[0]
    if depth == 0 and re.match(r"\s*server\s*(\{|$)", code):
        cur = {"start": i, "listen": [], "port80": False}
    if cur is not None and depth == 1 and re.match(r"\s*return\s", code):
        cur["returns"] = True
    if cur is not None and depth >= 1 and re.match(r"\s*listen\s", code):
        cur["listen"].append(i)
        ports = re.findall(r"(?:^|:|\s)(\d+)(?=[\s;])", code.split("listen", 1)[1])
        if "80" in ports:
            cur["port80"] = True
    depth += code.count("{") - code.count("}")
    if cur is not None and depth == 0 and "}" in code:
        if not cur["listen"]:
            cur["port80"] = True  # no listen directive means *:80
        blocks.append(cur); cur = None
cands = [b for b in blocks if b["port80"]]
if len(cands) != 1:
    sys.exit(f"found {len(cands)} server blocks on port 80 in {path}; expected exactly 1. Not editing.")
b = cands[0]
if b.get("returns"):
    sys.exit(f"the port-80 server block in {path} has a server-level 'return' (e.g. an HTTPS redirect), so /skywatch/ would never be reached there. Not editing.")
at = b["listen"][-1] if b["listen"] else b["start"]
indent = re.match(r"\s*", lines[at + (0 if b["listen"] else 1)]).group(0) or "    "
lines.insert(at + 1, f"{indent}include snippets/skywatch.conf;  # Amsterdam clear-sky watch status page")
open(path, "w").write("\n".join(lines))
print(f"added include after line {at + 1} of {path}")
PY
  echo "backup of the original: $BACKUP"
fi
if ! nginx -t 2>&1; then
  restore_nginx
  die "nginx -t failed; put the previous nginx files back, nothing installed. If it still fails, the fault is elsewhere in nginx's configuration."
fi
if [ -n "$OLD_SNIPPET" ]; then rm -f "$OLD_SNIPPET"; fi
systemctl reload nginx
echo "nginx reloaded"

step "Code in $REPO"
if [ "$SRC" != "$REPO" ]; then
  mkdir -p "$REPO"
  # Script before page: the page relies on files the script writes.
  # The first installer kept a local repo here. Drop it once GitHub has its commits; otherwise keep a backup.
  if [ -d "$REPO/.git" ]; then
    OLD_HEAD="$(git -C "$REPO" rev-parse HEAD 2>/dev/null || true)"
    if [ -n "$OLD_HEAD" ] && srcgit merge-base --is-ancestor "$OLD_HEAD" HEAD 2>/dev/null; then
      rm -rf "$REPO/.git"
      echo "removed old $REPO/.git (its commits are in $SRC)"
    else
      BACKUP_GIT="$ROOT/root/skywatch-git.bak.$(date +%Y%m%d%H%M%S)"
      mv "$REPO/.git" "$BACKUP_GIT"
      echo "WARNING: old $REPO/.git has commits not in $SRC; moved it to $BACKUP_GIT"
    fi
  fi
  rm -f "$REPO/.gitignore"

  for f in skywatch.py install.sh README.md www/index.html \
           deploy/skywatch.cron deploy/nginx-skywatch.conf deploy/logrotate-skywatch; do
    install -D -m "$( [ "$f" = skywatch.py ] || [ "$f" = install.sh ] && echo 755 || echo 644 )" "$SRC/$f" "$REPO/$f"
  done
  printf '%s deployed %s\n' "$VERSION" "$(date -Is)" > "$REPO/VERSION"
  echo "installed $VERSION"
fi

step "State and web directories"
install -d -m 755 "$STATE" "$STATE/www"
ln -sfn "$REPO/www/index.html" "$STATE/www/index.html"
echo "$STATE (history, state), $STATE/www (served at /skywatch/)"

step "logrotate"
install -m 644 "$REPO/deploy/logrotate-skywatch" "$ROOT/etc/logrotate.d/skywatch"
echo "ok"

step "Test 1: tonight's window"
python3 "$REPO/skywatch.py" --window

step "Test 2: status page"
BASE="${SKYWATCH_PUBLIC_URL:-}"
if [ -n "$BASE" ]; then
  for f in "" latest.json run.json satellite.jpg; do
    printf '%s: %s\n' "/$f" "$(curl -sL -m 30 -o /dev/null -w '%{http_code}' "${BASE%/}/$f")"
  done
else echo "skipped: set SKYWATCH_PUBLIC_URL to the page's address to check it"; fi

step "Test 3: ntfy test message"
if [ "${SKYWATCH_TEST_NTFY:-}" = 1 ]; then python3 "$REPO/skywatch.py" --test-ntfy || echo "WARNING: ntfy test failed"
else echo "skipped (set SKYWATCH_TEST_NTFY=1 to send one; the configuration was checked above)"; fi

step "cron"
install -m 644 -o root -g root "$REPO/deploy/skywatch.cron" "$ROOT/etc/cron.d/skywatch"
touch "$ROOT/var/log/skywatch.log"
echo "installed /etc/cron.d/skywatch (every 10 min, log: /var/log/skywatch.log)"

step "Done"
echo "Deployed: $(cat "$REPO/VERSION" 2>/dev/null || echo 'version unknown')"
