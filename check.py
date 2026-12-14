#!/usr/bin/env python3
"""WAPA outage watch: read WAPA's public outage map, alert on watched feeders, publish a status page.

Every run:
  1. Reads the two JSON endpoints behind WAPA's Web Outage Viewer (outageviewer.viwapa.vi).
  2. Works out which feeders are out (whole feeder, or part of one) and on which island.
  3. Sends an ntfy push when a watched feeder (default 7A) goes down, gets worse,
     gets a restoration estimate, or comes back on.
  4. Writes site/status.json for the phone page and state/state.json for the next run.

Standard library only, so the GitHub runner needs no installs.
"""
import email.utils
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = os.environ.get("WAPA_BASE", "http://outageviewer.viwapa.vi:7575/data")
WATCH = [f.strip().upper() for f in (os.environ.get("WATCH_FEEDERS") or "7A").split(",") if f.strip()]
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
PAGE_URL = os.environ.get("PAGE_URL", "").strip()
STATE_FILE = Path(os.environ.get("STATE_FILE", "state/state.json"))
SITE_DIR = Path(os.environ.get("SITE_DIR", "site"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"
FIXTURE = os.environ.get("FIXTURE")  # a saved {"summary":..., "outages":...} file, for testing

TZ = ZoneInfo("America/St_Thomas")
CLEAR_AFTER = 2            # polls a feeder must be missing before we call it restored (map records flicker)
STALE_MINUTES = 45         # WAPA's own update time older than this = the map has stopped updating
FAIL_ALERT_AFTER = 3       # failed reads in a row before we warn that the map can't be reached
HISTORY_DAYS = 14
GAP_MINUTES = 15           # checks further apart than this: a restore time in between is unknown
# One-off: before the 2-minute trigger existed, no checks ran 4:52 PM Dec 3 to 6:25 AM Dec 4,
# so that 7A outage was recorded as lasting all night. Its real end is somewhere in that gap.
# Before the 2-minute trigger, checks ran only 4:35-4:52 PM Dec 3 and then from 8:28 AM Dec 4.
# A rotation window with no checks during it can't be judged "skipped", so the stats leave it out.
COVERAGE_SEED = {"since": "2026-12-03T20:35:00Z", "gaps": [["2026-12-03T20:52:40Z", "2026-12-04T12:28:13Z"]]}
HISTORY_REPAIRS = {
    ("7A", "2026-12-03T20:16:42Z", "2026-12-04T10:25:48Z"): {"end": "2026-12-03T20:52:40Z", "end_by": "2026-12-04T10:25:48Z"},
    # WAPA reused its 6:08 PM record when 7A went out again at 10:02 PM Dec 4.
    ("7A", "2026-12-04T22:08:40Z", "2026-12-05T04:08:23Z"): {"start": "2026-12-05T02:02:00Z"},
}
STTJ_SERVED = 30500        # approx. customers on the St. Thomas-St. John grid (WAPA's map reports both districts together)
DISTRICT_WIDE_PCT = 80     # STT-STJ share out that counts as an island-wide outage

# Rotational outage schedule (a PDF WAPA replaces in place; see schedule.py)
ALERTS_PAGE = "https://www.viwapa.vi/news-information/advisory-details"
SCHEDULE_CHECK_MINUTES = int(os.environ.get("SCHEDULE_CHECK_MINUTES") or 5)
HEADS_UP_MINUTES = int(os.environ.get("HEADS_UP_MINUTES") or 30)   # 0 turns heads-up pushes off
SCHEDULE_SLACK_MINUTES = 30   # an outage this close to a scheduled window still counts as "on schedule"
# WAPA's rotation alert emails, newest few, as JSON [{id, sent, subject, text}]. A Gmail Apps
# Script (apps-script/Code.gs) keeps this repo variable up to date; see email_schedule.py.
WAPA_EMAILS = os.environ.get("WAPA_EMAILS", "").strip()

# The house itself, through the range and microwave on SmartThings (appliance-clock-sync,
# checked every 2 minutes). When that check is running it is the main power signal: it sends
# "Power OUT / back at home", so this app's own 7A down/back and map-trouble alerts stay quiet
# and come back only as a fallback. Encrypted with HOME_KEY; the page decrypts it itself.
HOME_KEY = os.environ.get("HOME_KEY", "")
HOME_URL = "https://api.github.com/repos/tmckague-Antilles/appliance-clock-sync/contents/home.enc?ref=status"
HOME_FRESH_MINUTES = 20
FROZEN_HOURS = 6          # outage records unchanged this long = WAPA's map is frozen
HOME, HOME_BLOB, HOME_WATCHING = None, None, False


# ---------------------------------------------------------------- names and places

FEEDER_WHOLE = re.compile(r"^(?:STT |STX )?Feeder\s*0*(\d{1,2}[A-Z])\b", re.I)
FEEDER_TOKEN = re.compile(r"(?<![0-9A-Z])0*(\d{1,2}[A-Z])(?![0-9A-Z])")
TRANSFORMER = re.compile(r"^(T-[TCJ]-|FUS[TCJ]-|STT\d|STX_?\d)", re.I)
# Equipment-style names are shown as-is. Anything else on WAPA's map can be free text
# (sometimes a street address or a person's name), so it is shown only when it names a feeder.
EQUIPMENT = re.compile(
    r"(T-[TCJ]-\d+[A-Z]?(_\d+)?|(STX |STT )?Feeder [0-9A-Z]{1,4}|(STX|STT)_?\d+(_\d+)?"
    r"|FUS[TCJ]-\d+[A-Z]?|(TSW|ISW|REC|RECC|UGS)-[0-9A-Z-]+|OCD\d+)", re.I)


def norm_feeder(f):
    return re.sub(r"^0+", "", f.strip().upper())


def place_of(o):
    """District and island from the map point, falling back to the name's prefix."""
    pt = o.get("outagePoint") or {}
    lat, lng = pt.get("lat"), pt.get("lng")
    name = (o.get("outageName") or "").upper()
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)) and lat and lng:
        if lat < 18.0:
            return "STX", "St. Croix"
        if lng > -64.815:
            return "STTJ", "St. John"
        return "STTJ", "St. Thomas"
    if name.startswith(("T-C-", "STX", "FUSC")):
        return "STX", "St. Croix"
    if name.startswith(("T-J-", "FUSJ")):
        return "STTJ", "St. John"
    if name.startswith(("T-T-", "STT", "FUST")):
        return "STTJ", "St. Thomas"
    return "STTJ", "St. Thomas"   # unlabelled feeder records are almost all STT-STJ


def classify(o):
    name = (o.get("outageName") or "").strip()
    whole = FEEDER_WHOLE.match(name)
    if whole:
        return name, "feeder", [norm_feeder(whole.group(1))]
    if TRANSFORMER.match(name):
        return name, "transformer", []
    mentions = []
    for m in FEEDER_TOKEN.finditer(name.upper()):
        f = norm_feeder(m.group(1))
        if f not in mentions:
            mentions.append(f)
    # A recloser or in-line switch (REC-7A-1B-NSTR) sits on one feeder: the first code is the
    # feeder and the rest is the device's own label. A tie switch (TSW-7B-9C) joins two feeders.
    if mentions and re.match(r"^(REC|RECC|ISW|UGS|OCD)\b", name, re.I):
        mentions = mentions[:1]
    if mentions:
        return name, "part", mentions
    shown = name if EQUIPMENT.fullmatch(name) else "Unlabelled outage"
    return shown, "device", []


def clean_cause(c):
    if not c:
        return None
    c = re.sub(r"^\d+\s*", "", str(c)).strip()
    return c or None


# ---------------------------------------------------------------- time helpers

def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse(ts):
    if not ts:
        return None
    try:
        ts = re.sub(r"(\.\d{6})\d+", r"\1", ts)   # WAPA sends 7-digit fractions
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
    except ValueError:
        return None


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def clock(dt):
    """'2:03 PM' today, 'Tue 2:03 PM' otherwise (St. Thomas time)."""
    local = dt.astimezone(TZ)
    today = now_utc().astimezone(TZ).date()
    text = local.strftime("%-I:%M %p")
    return text if local.date() == today else local.strftime("%a ") + text


def span(seconds):
    m = max(0, int(round(seconds / 60)))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h}h {m:02d}m"
    return f"{h // 24}d {h % 24}h"


# ---------------------------------------------------------------- network

def read_home():
    """(encrypted blob, decrypted dict) of the house's power status, or (None, None)."""
    if not HOME_KEY:
        return None, None
    try:
        headers = {"Accept": "application/vnd.github.raw+json", "User-Agent": "wapa-outage-watch/1.0"}
        if os.environ.get("GH_TOKEN"):
            headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
        with urllib.request.urlopen(urllib.request.Request(HOME_URL, headers=headers), timeout=20) as r:
            blob = r.read().strip()
        import subprocess
        out = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-md", "sha256",
                              "-a", "-A", "-d", "-pass", "env:HOME_KEY"], input=blob, capture_output=True, check=True).stdout
        return blob.decode(), json.loads(out)
    except Exception as e:
        print(f"Home status not read: {e}", file=sys.stderr)
        return None, None


def backup_notify(title, message, **kw):
    """A 7A or map alert that the house check makes redundant while it's running."""
    if HOME_WATCHING:
        print(f"[quiet: house check is running] {title}")
        return
    notify(title, message, **kw)


def get_json(endpoint, tries=3):
    """WAPA's map server answers in a second or two when it's up. Short timeouts and a couple of
    retries ride out blips without letting a run outlast the 2-minute schedule."""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(f"{BASE}/{endpoint}", headers={"User-Agent": "wapa-outage-watch/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            last = e
            if i + 1 < tries:
                time.sleep(3 + 4 * i)
    raise RuntimeError(f"{endpoint}: {last}")


def http_get(url, headers=None, timeout=60):
    """(status, body bytes, response headers); a 304 comes back as a status, not an error."""
    req = urllib.request.Request(url, headers={"User-Agent": "wapa-outage-watch/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, b"", e.headers
        raise


def notify(title, message, priority=3, tags="zap"):
    if not NTFY_TOPIC or DRY_RUN:
        print(f"[alert{' (dry run)' if DRY_RUN else ' (no NTFY_TOPIC)'}] P{priority} {title} | {message}")
        return
    # HTTP headers must be Latin-1, so titles stay plain ASCII; the message body is UTF-8.
    headers = {"Title": title, "Priority": str(priority), "Tags": tags}
    if PAGE_URL:
        headers["Click"] = PAGE_URL
    try:
        req = urllib.request.Request(f"{NTFY_SERVER}/{NTFY_TOPIC}", data=message.encode("utf-8"),
                                     method="POST", headers=headers)
        urllib.request.urlopen(req, timeout=20).read()
        print(f"Sent alert: {title}")
    except Exception as e:   # an alert failure must not stop the page update
        print(f"Alert failed: {e}", file=sys.stderr)


# ---------------------------------------------------------------- state

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1))


def is_watched(key):
    district, feeder = key.split(":", 1)
    return district == "STTJ" and feeder in WATCH


# ---------------------------------------------------------------- rotation schedule

def hm(text):
    """'16:00' -> '4 PM', '24:00' -> '12 AM', '06:30' -> '6:30 AM'."""
    h, m = map(int, text.split(":"))
    h %= 24
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {suffix}" if m else f"{h12} {suffix}"


def window_label(w):
    return f"{hm(w['start'])}-{hm(w['end'])}"


def window_times(day, w):
    d = datetime.fromisoformat(day).replace(tzinfo=TZ)
    sh, sm = map(int, w["start"].split(":"))
    eh, em = map(int, w["end"].split(":"))
    return d + timedelta(hours=sh, minutes=sm), d + timedelta(hours=eh, minutes=em)


def watched_windows(day_sched):
    """{feeder: [window, ...]} for the watched feeders."""
    out = {}
    for w in day_sched.get("windows", []):
        for f in w["feeders"]:
            if f["feeder"] in WATCH:
                out.setdefault(f["feeder"], []).append(w)
    return out


def entry_for(w, feeder):
    return next(x for x in w["feeders"] if x["feeder"] == feeder)


def watched_sig(day_sched):
    """What matters to us about a day's schedule: the watched feeders' windows and flags."""
    if not day_sched:
        return None
    return {f: [(w["start"], w["end"], entry_for(w, f).get("if_needed", False))
                for w in wins] for f, wins in watched_windows(day_sched).items()}


def describe_day(day, day_sched):
    label = datetime.fromisoformat(day).strftime("%a %b %-d")
    ww = watched_windows(day_sched)
    parts = []
    for f in WATCH:
        if f in ww:
            labels = []
            for w in ww[f]:
                labels.append(window_label(w) + (" (if needed)" if entry_for(w, f).get("if_needed") else ""))
            parts.append(f"Feeder {f} out " + ", ".join(labels))
        else:
            parts.append(f"Feeder {f} is not on it")
    return label, "; ".join(parts)


def store_day(state, now, day, windows, source, posted):
    """Save one day's schedule unless we already hold a newer one. Returns True if saved.

    An email can be a mid-day update that only lists the windows from now on, so it replaces
    the day's windows from its first one onward and keeps the earlier ones.
    """
    sch = state.setdefault("schedule", {"days": {}})
    old = sch["days"].get(day)
    old_posted = parse(old.get("posted_at")) if old else None
    if old_posted and posted and old_posted > posted:
        return False
    if source == "email" and old and windows:
        windows = [w for w in old["windows"] if w["start"] < windows[0]["start"]] + windows
    sch["days"][day] = {"windows": windows, "source": source, "posted_at": iso(posted), "fetched": iso(now)}
    keep_from = (now.astimezone(TZ) - timedelta(days=1)).date().isoformat()
    sch["days"] = {d: v for d, v in sorted(sch["days"].items()) if d >= keep_from}
    return True


def announce(state, now, day, old_sig, source, posted):
    """Push the day's watched windows if they changed (and the day isn't over)."""
    new = state.get("schedule", {}).get("days", {}).get(day)
    if not new or day < now.astimezone(TZ).date().isoformat() or watched_sig(new) == old_sig:
        return
    label, text = describe_day(day, new)
    origin = f"From WAPA's {clock(posted)} alert email." if source == "email" else "From WAPA's schedule PDF."
    notify(f"Rotation schedule {'updated' if old_sig is not None else 'posted'} for {label}",
           f"{text}.\n{origin} WAPA only uses it if needed, and not every listed feeder may go out."
           + (f"\n{PAGE_URL}" if PAGE_URL else ""), priority=3, tags="calendar")


def apply_emails(state, now):
    """Read WAPA rotation emails passed in by the Gmail script. Never raises."""
    if not WAPA_EMAILS:
        return
    try:
        emails = json.loads(WAPA_EMAILS)
        import email_schedule
    except Exception as e:
        print(f"WAPA_EMAILS not read: {e}", file=sys.stderr)
        return
    seen = state.setdefault("emails_seen", [])
    days = state.setdefault("schedule", {"days": {}})["days"]
    before, touched = {}, {}
    for e in sorted((e for e in emails if isinstance(e, dict)), key=lambda e: e.get("sent") or ""):
        if not e.get("id") or e["id"] in seen:
            continue
        seen.append(e["id"])
        sent = parse(e.get("sent"))
        if not sent:
            continue
        try:
            parsed = email_schedule.parse(e.get("text") or "", sent, TZ)
        except Exception as err:
            print(f"Email {e['id']} not read: {err}", file=sys.stderr)
            continue
        for d in parsed:
            before.setdefault(d["date"], watched_sig(days.get(d["date"])))
            if store_day(state, now, d["date"], d["windows"], "email", sent):
                touched[d["date"]] = sent
                days = state["schedule"]["days"]
        print(f"Email {clock(sent)} '{(e.get('subject') or '')[:60]}': "
              + (", ".join(f"{d['date']} {len(d['windows'])} windows" for d in parsed) or "no rotation in it"))
    state["emails_seen"] = seen[-50:]
    for day, sent in touched.items():   # one push per day, after all new emails are applied
        announce(state, now, day, before.get(day), "email", sent)


def refresh_schedule(state, now):
    """Fetch WAPA's rotation schedule PDF when it changes. Never raises."""
    sch = state.setdefault("schedule", {"days": {}})
    last = parse(sch.get("checked"))
    if last and now - last < timedelta(minutes=SCHEDULE_CHECK_MINUTES):
        return
    sch["checked"] = iso(now)
    try:
        import schedule as wapa_schedule
    except ImportError:
        sch["error"] = "PyMuPDF is not installed, so the schedule can't be read"
        return
    url = wapa_schedule.URL
    try:   # the Alerts page links the current version (…pdf?sfvrsn=…), which dodges stale caches
        page = http_get(ALERTS_PAGE, timeout=30)[1].decode("utf-8", "ignore")
        links = re.findall(r'href="(/docs/default-source/outage-schedule/[^"]*?\.pdf(?:\?[^"]*)?)"', page, re.I)
        links = [l for l in links if "stt" in l.lower()] or links
        if links:
            url = "https://www.viwapa.vi" + links[0].replace("&amp;", "&")
    except Exception as e:
        print(f"Alerts page not read ({e}); using the fixed schedule address")
    fetched = parse(sch.get("fetched"))
    if url == sch.get("url") and fetched and now - fetched < timedelta(minutes=60):
        return
    try:
        headers = {"If-Modified-Since": sch["modified"]} if url == sch.get("url") and sch.get("modified") else {}
        status, blob, resp = http_get(url, headers)
        sch["fetched"], sch["url"] = iso(now), url
        if status == 304:
            sch.pop("error", None)
            return
        parsed = wapa_schedule.parse(blob)
        if not parsed["date"] or not parsed["windows"]:
            raise ValueError("no date or time windows found in the PDF")
    except Exception as e:
        sch["error"] = f"Couldn't read WAPA's rotation schedule: {e}"[:200]
        print(sch["error"], file=sys.stderr)
        return
    sch.pop("error", None)
    sch["modified"] = resp.get("Last-Modified")
    try:
        posted = email.utils.parsedate_to_datetime(sch["modified"])
    except (TypeError, ValueError):
        posted = now
    day = parsed["date"]
    old_sig = watched_sig(sch["days"].get(day))
    print(f"Rotation schedule PDF for {day}: {len(parsed['windows'])} windows")
    # A newer alert email for the same day wins over the PDF.
    if store_day(state, now, day, parsed["windows"], "pdf", posted):
        announce(state, now, day, old_sig, "pdf", posted)


def schedule_heads_up(state, now):
    if HEADS_UP_MINUTES <= 0:
        return
    sent = state.setdefault("heads_up_sent", [])
    for day, ds in state.get("schedule", {}).get("days", {}).items():
        for f, wins in watched_windows(ds).items():
            for w in wins:
                start, end = window_times(day, w)
                key = f"{day}T{w['start']}:{f}"
                if key in sent or not (now < start <= now + timedelta(minutes=HEADS_UP_MINUTES)):
                    continue
                if f"STTJ:{f}" in state.get("open", {}) or (HOME_WATCHING and not HOME.get("on", True)):
                    continue   # out right now; warn later if it comes back before this window
                e = entry_for(w, f)
                area, if_needed = e["area"], e.get("if_needed")
                notify(f"Feeder {f}: {'possible' if if_needed else 'scheduled'} outage at {hm(w['start'])}",
                       f"WAPA's rotation has Feeder {f}"
                       f"{f' ({area})' if area else ''} out {window_label(w)}"
                       + (" if needed, based on load demand." if if_needed else ". It's only used if needed, so it may not happen.")
                       + " You'll get another alert if it does go out.", priority=3, tags="calendar,hourglass")
                sent.append(key)
    state["heads_up_sent"] = sent[-60:]


def note_coverage(state, now):
    """Remember when checks weren't running (gaps of GAP_MINUTES+), for the rotation stats."""
    cov = state.setdefault("coverage", json.loads(json.dumps(COVERAGE_SEED)))
    last = parse(state.get("last_check"))
    if last and now - last > timedelta(minutes=GAP_MINUTES):
        cov["gaps"].append([iso(last), iso(now)])
    state["last_check"] = iso(now)
    cutoff = iso(now - timedelta(days=HISTORY_DAYS))
    cov["gaps"] = [g for g in cov["gaps"] if g[1] >= cutoff]


def keep_schedule_history(state, now):
    """Each day's watched-feeder windows (latest version seen), kept HISTORY_DAYS for the 7-day view.
    A day with {} had a schedule without our feeders on it; a missing day had no schedule."""
    hist = state.setdefault("sched_history", {})
    for day, ds in state.get("schedule", {}).get("days", {}).items():
        hist[day] = {f: [{"start": w["start"], "end": w["end"], "partial": entry_for(w, f)["partial"],
                          "if_needed": bool(entry_for(w, f).get("if_needed"))} for w in wins]
                     for f, wins in watched_windows(ds).items()}
    cutoff = (now.astimezone(TZ) - timedelta(days=HISTORY_DAYS)).date().isoformat()
    state["sched_history"] = {d: v for d, v in sorted(hist.items()) if d >= cutoff}


def _median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    mid = len(xs) // 2
    return round(xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2)


def rotation_stats(state, now):
    """How WAPA's rotation played out for each watched feeder over the kept days.

    A finished window counts as used if an outage on the feeder overlaps it (with
    SCHEDULE_SLACK_MINUTES either side). Unused windows count only if checks were running
    throughout, since otherwise we can't know. Lateness uses WAPA's own start time; overrun
    only uses outages whose end we saw.
    """
    cov = state.get("coverage") or COVERAGE_SEED
    since = parse(cov["since"])
    gaps = [(parse(a), parse(b)) for a, b in cov["gaps"]]
    if HOME and HOME.get("since"):   # the house's own record: exact, and checked all along
        since, gaps = parse(HOME["since"]), []
    slack = timedelta(minutes=SCHEDULE_SLACK_MINUTES)
    out = {}
    for f in WATCH:
        if HOME and HOME.get("since"):
            outs = [(parse(h["start"]), parse(h["end"]), "end_by" in h) for h in HOME.get("history", [])]
            if HOME.get("out_since"):
                outs.append((parse(HOME["out_since"]), now, True))
        else:
            outs = [(parse(h["start"]), parse(h["end"]), "end_by" in h)
                    for h in state.get("history", []) if h["district"] == "STTJ" and h["feeder"] == f]
            ev = state.get("open", {}).get(f"STTJ:{f}")
            if ev:
                outs.append((parse(ev["start"]), now, True))
        st = {"planned": 0, "planned_used": 0, "maybe": 0, "maybe_used": 0, "late": [], "over": []}
        for day, fw in state.get("sched_history", {}).items():
            for w in fw.get(f, []):
                ws, we = window_times(day, w)
                if we > now:
                    continue
                hit = [o for o in outs if o[0] < we + slack and o[1] > ws - slack]
                watched = ws >= since and not any(a < we + slack and b > ws - slack for a, b in gaps)
                if not hit and not watched:
                    continue
                kind = "maybe" if w["if_needed"] else "planned"
                st[kind] += 1
                if hit:
                    st[kind + "_used"] += 1
                    o = min(hit, key=lambda o: abs(o[0] - ws))
                    if not w["if_needed"]:
                        st["late"].append((o[0] - ws).total_seconds() / 60)
                        if not o[2]:
                            st["over"].append((o[1] - we).total_seconds() / 60)
        out[f] = {"planned": st["planned"], "used": st["planned_used"], "maybe": st["maybe"], "maybe_used": st["maybe_used"],
                  "late_min": _median(st["late"]), "late_n": len(st["late"]),
                  "over_min": _median(st["over"]), "over_n": len(st["over"])}
    return out


def schedule_note(feeder, state, when):
    """How an outage that started at `when` lines up with today's rotation schedule."""
    days = state.get("schedule", {}).get("days", {})
    day = when.astimezone(TZ).date().isoformat()
    if day not in days:
        return ""
    slack = timedelta(minutes=SCHEDULE_SLACK_MINUTES)
    for w in days[day]["windows"]:
        if any(x["feeder"] == feeder for x in w["feeders"]):
            start, end = window_times(day, w)
            if start - slack <= when <= end:
                return f"Scheduled rotation ({window_label(w)})"
    return "Not on today's rotation schedule"


# ---------------------------------------------------------------- main

def build(summary, outages, now):
    records, feeders = [], {}
    sttj_out = 0
    for o in outages or []:
        shown, kind, fdrs = classify(o)
        district, island = place_of(o)
        if district == "STX":
            continue   # St. Thomas-St. John only
        cust = int(o.get("customersOutNow") or 0)
        sttj_out += cust
        start = parse(o.get("outageStartTime"))
        rec = {
            "name": shown, "kind": kind, "feeders": fdrs, "district": district, "island": island,
            "customers": cust, "start": iso(start), "eta": iso(parse(o.get("estimatedTimeOfRestoral"))),
            "cause": clean_cause(o.get("cause")), "crew": bool(o.get("crewAssigned")),
            "verified": bool(o.get("verified")), "work_status": (o.get("outageWorkStatus") or "").strip() or None,
            "streets": len(o.get("streetsAffected") or []),
        }
        records.append(rec)
        for f in fdrs:
            key = f"{district}:{f}"
            fd = feeders.setdefault(key, {"key": key, "feeder": f, "district": district, "island": island,
                                          "kind": "part", "customers": 0, "shared": 0, "since": None, "eta": None,
                                          "cause": None, "crew": False, "records": []})
            if kind == "feeder":
                fd["kind"] = "whole"
            # A record naming two feeders (a tie switch like TSW-7B-9C) can't be split, so it is
            # reported apart instead of being counted in both feeders' totals.
            fd["shared" if len(fdrs) > 1 else "customers"] += cust
            if start and (not fd["since"] or iso(start) < fd["since"]):
                fd["since"] = iso(start)
            if rec["eta"] and (not fd["eta"] or rec["eta"] > fd["eta"]):
                fd["eta"] = rec["eta"]
            fd["cause"] = fd["cause"] or rec["cause"]
            fd["crew"] = fd["crew"] or rec["crew"]
            if island == "St. John":
                fd["island"] = "St. John"
            fd["records"].append(shown)
    records.sort(key=lambda r: -r["customers"])
    flist = sorted(feeders.values(), key=lambda f: (f["kind"] != "whole", -(f["customers"] or f["shared"])))
    upd = parse((summary or {}).get("updateTime"))
    return {
        "records": records, "feeders": flist, "wapa_updated": iso(upd),
        "stale": bool(upd and (now - upd) > timedelta(minutes=STALE_MINUTES)),
        "totals": {"sttj_out": sttj_out, "sttj_served": STTJ_SERVED, "sttj_pct": round(100 * sttj_out / STTJ_SERVED)},
    }


def track(state, data, now):
    """Open/close feeder outage events and send alerts for watched feeders."""
    open_ = state.setdefault("open", {})
    history = state.setdefault("history", [])
    current = {f["key"]: f for f in data["feeders"]}
    link = f"\n{PAGE_URL}" if PAGE_URL else ""

    for key, f in current.items():
        ev = open_.get(key)
        since = parse(f["since"]) or now
        if not ev:
            # WAPA sometimes reuses an old record (and its start time) when a feeder goes out
            # again. A start before the feeder's last recorded restore can't be right: use now.
            last_end = max((h.get("end_by") or h["end"] for h in history
                            if h["feeder"] == f["feeder"] and h["district"] == f["district"]), default=None)
            if last_end and since < parse(last_end):
                since = now
            ev = open_[key] = {"feeder": f["feeder"], "district": f["district"], "start": iso(min(since, now)),
                               "first_seen": iso(now), "kind": f["kind"], "peak": 0, "missing": 0, "eta": None,
                               "alerted": None}
        since = parse(ev["start"])
        ev["missing"] = 0
        ev.pop("first_missing", None)
        ev["last_seen"] = iso(now)
        ev["peak"] = max(ev.get("peak", 0), f["customers"] or f["shared"])
        if f["kind"] == "whole":
            ev["kind"] = "whole"

        if not is_watched(key):
            continue
        name = f"Feeder {f['feeder']}"
        details = [f"{f['customers']:,} customers out" if f["customers"] else None,
                   f"{f['shared']:,} more on a shared switch" if f["shared"] else None,
                   f"since {clock(since)}",
                   f"cause: {f['cause']}" if f["cause"] else None,
                   f"WAPA estimate: back by {clock(parse(f['eta']))}" if f["eta"] else None,
                   "crew assigned" if f["crew"] else None,
                   schedule_note(f["feeder"], state, since) or None]
        body = " · ".join(d for d in details if d)
        if f["kind"] == "part":
            body += f"\nOn the map as: {', '.join(f['records'][:3])}"
        # Part of a watched feeder out (a switch or recloser) means our power is out too, so
        # it gets the same DOWN alert as the whole feeder.
        if ev.get("alerted") is None:
            backup_notify(f"{name} is DOWN", body + link, priority=5, tags="rotating_light,zap")
            if not HOME_WATCHING:
                ev["alerted"] = "down"
        elif f["eta"] and f["eta"] != ev.get("eta"):
            backup_notify(f"{name}: WAPA estimate", f"Power expected back by {clock(parse(f['eta']))}.{link}",
                   priority=3, tags="hourglass")
        ev["eta"] = f["eta"] or ev.get("eta")   # the down alert above already carried any estimate

    for key in list(open_):
        if key in current:
            continue
        ev = open_[key]
        ev["missing"] = ev.get("missing", 0) + 1
        ev.setdefault("first_missing", iso(now))
        if ev["missing"] < CLEAR_AFTER:
            continue
        start, end = parse(ev["start"]), parse(ev["first_missing"])
        seen = parse(ev.get("last_seen")) or start
        rec = {"feeder": ev["feeder"], "district": ev["district"], "kind": ev["kind"],
               "start": ev["start"], "end": ev["first_missing"], "peak": ev.get("peak", 0)}
        unsure = end - seen > timedelta(minutes=GAP_MINUTES)
        if unsure:   # no checks ran for a while, so it came back somewhere in that gap
            rec.update(end=iso(seen), end_by=ev["first_missing"])
            end = seen
        rec["minutes"] = round((end - start).total_seconds() / 60)
        history.append(rec)
        del open_[key]
        if is_watched(key) and ev.get("alerted"):
            when = (f"Back sometime between {clock(seen)} and {clock(parse(rec['end_by']))} (no checks ran in between), "
                    f"after going out at {clock(start)}." if unsure else
                    f"Off the outage map as of {clock(end)}, about {span((end - start).total_seconds())} "
                    f"after it went out at {clock(start)}.")
            backup_notify(f"Feeder {ev['feeder']} power is back", when + link, priority=3, tags="white_check_mark,bulb")

    for h in history:
        fix = HISTORY_REPAIRS.get((h["feeder"], h["start"], h["end"])) or HISTORY_REPAIRS.get((h["feeder"], h["start"], h.get("end_by")))
        if fix and not all(h.get(k) == v for k, v in fix.items()):
            h.update(fix)
            h["minutes"] = round((parse(h["end"]) - parse(h["start"])).total_seconds() / 60)
    cutoff = iso(now - timedelta(days=HISTORY_DAYS))
    state["history"] = [h for h in history if h["end"] >= cutoff][-400:]

    # Island-wide outage on St. Thomas-St. John, even if WAPA doesn't list 7A by name.
    pct = data["totals"]["sttj_pct"]
    if pct >= DISTRICT_WIDE_PCT and not state.get("district_alerted"):
        if not any(is_watched(k) for k in current):
            backup_notify("Island-wide outage on St. Thomas", f"About {pct}% of St. Thomas-St. John customers are out "
                   f"({data['totals']['sttj_out']:,}). {', '.join(WATCH)} is very likely affected.{link}",
                   priority=5, tags="rotating_light,zap")
        state["district_alerted"] = iso(now)
    elif pct < 50 and state.get("district_alerted"):
        state.pop("district_alerted")

    # WAPA's map has stopped updating (common when the grid itself is down).
    if data["stale"] and not state.get("stale_alerted"):
        what = (f"WAPA's outage list hasn't changed since {clock(parse(data['frozen_since']))}, so the map looks frozen. "
                if data.get("frozen_since") else f"WAPA last updated its map at {clock(parse(data['wapa_updated']))}. ")
        backup_notify("WAPA outage map is not updating", what + f"Alerts can't be trusted until it updates again.{link}",
                      priority=3, tags="warning")
        state["stale_alerted"] = iso(now)
    elif not data["stale"] and state.get("stale_alerted"):
        state.pop("stale_alerted")
        backup_notify("WAPA outage map is updating again", "Outage alerts are working normally.", priority=2, tags="ok")


def watch_home(state, now):
    """Decide whether the house check is running, and say so when it stops or starts again."""
    global HOME, HOME_BLOB, HOME_WATCHING
    HOME_BLOB, HOME = read_home()
    checked = parse((HOME or {}).get("checked"))
    HOME_WATCHING = bool(checked and now - checked <= timedelta(minutes=HOME_FRESH_MINUTES))
    if HOME_WATCHING:
        state["home_seen"] = iso(now)
        if state.pop("home_stale_alerted", None):
            notify("House power check is running again", "Power alerts come from the house again.",
                   priority=2, tags="ok")
    elif HOME_KEY and state.get("home_seen") and not state.get("home_stale_alerted"):
        notify("House power check stopped",
               (f"The range/microwave check last ran at {clock(checked)}. " if checked else "")
               + "Until it's back, 7A alerts come from WAPA's outage map.", priority=3, tags="warning")
        state["home_stale_alerted"] = iso(now)


def frozen_check(state, status, now):
    """WAPA's map can keep its timestamp fresh while its outage list stops changing."""
    sig = json.dumps(sorted([r["name"], r["customers"], r["start"]] for r in status.get("records", [])))
    if sig != state.get("map_sig"):
        state["map_sig"], state["map_sig_since"] = sig, iso(now)
        return None
    since = parse(state.get("map_sig_since"))
    return iso(since) if since and now - since > timedelta(hours=FROZEN_HOURS) else None


def main():
    now = now_utc()
    state = load_state()
    watch_home(state, now)
    apply_emails(state, now)   # WAPA's alert emails come first: they're hours ahead of the PDF
    if not FIXTURE or os.environ.get("SCHEDULE_IN_TESTS"):
        refresh_schedule(state, now)
    error = None
    try:
        if FIXTURE:
            fx = json.loads(Path(FIXTURE).read_text())
            summary, outages = fx["summary"], fx["outages"]
        else:
            # Once WAPA's map has been down a while, try once per run so runs stay short.
            tries = 1 if state.get("fails", 0) >= FAIL_ALERT_AFTER else 3
            summary, outages = get_json("outageSummary", tries), get_json("outages", tries)
        if not isinstance(outages, list):
            raise RuntimeError("outages: unexpected response")
    except Exception as e:
        error = str(e)
        print(f"Could not read WAPA's map: {error}", file=sys.stderr)

    if error:
        state["fails"] = state.get("fails", 0) + 1
        state.setdefault("fail_since", iso(now))
        if state["fails"] == FAIL_ALERT_AFTER:
            backup_notify("Can't reach WAPA's outage map", f"WAPA's outage map server hasn't answered since "
                   f"{clock(parse(state['fail_since']))} ({error[:100]}). That's on WAPA's end. Feeder alerts "
                   "are paused until it's back; you'll get a note when it is.", priority=3, tags="warning")
        status = state.get("last_status") or {"records": [], "feeders": [], "totals": {}}
    else:
        if state.get("fails", 0) >= FAIL_ALERT_AFTER:
            down = parse(state.get("fail_since"))
            backup_notify("WAPA's outage map is back", (f"It was unreachable for {span((now - down).total_seconds())}. " if down else "")
                   + "Feeder alerts are working again.", priority=2, tags="ok")
        state["fails"] = 0
        state.pop("fail_since", None)
        status = build(summary, outages, now)
        status["frozen_since"] = frozen_check(state, status, now)
        if status["frozen_since"]:
            status["stale"] = True   # treat a frozen map like one that stopped updating
        track(state, status, now)
        schedule_heads_up(state, now)
        state["last_status"] = status
        state["last_ok"] = iso(now)
        note_coverage(state, now)
    keep_schedule_history(state, now)

    page = dict(status)
    page.update({
        "generated": iso(now), "last_ok": state.get("last_ok"), "error": error, "fail_since": state.get("fail_since"), "watch": WATCH,
        "open": {k: {"start": v["start"], "kind": v["kind"]} for k, v in state.get("open", {}).items()},
        "history": state.get("history", []),
        "sched_history": state.get("sched_history", {}),
        "coverage": state.get("coverage", COVERAGE_SEED),
        "stats": rotation_stats(state, now),
        "home_enc": HOME_BLOB,   # encrypted; only a page that has HOME_KEY can read it
        "schedule": {k: v for k, v in state.get("schedule", {}).items() if k in ("days", "error", "url", "checked")},
    })
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "status.json").write_text(json.dumps(page, separators=(",", ":")))
    save_state(state)

    watched = [f for f in status.get("feeders", []) if is_watched(f["key"])]
    print(f"{now.astimezone(TZ):%Y-%m-%d %H:%M} AST · {len(status.get('records', []))} outage records · "
          f"{len(status.get('feeders', []))} feeders affected · watched: "
          + (", ".join(f"{f['feeder']} {f['kind'].upper()} ({f['customers']})" for f in watched) or "all on"))


if __name__ == "__main__":
    main()
