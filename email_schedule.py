"""Read WAPA's St. Thomas-St. John rotation schedule from a WAPA ALERT email.

WAPA's alert emails (no-reply@viwapa.vi) list the rotation as plain lines, usually hours
before the website's PDF changes:

    STT/STJ - Due to limited generation capacity, the following rotation is in effect:
    12 AM–3 AM
    Feeder 6A (Crown Mountain to Crown & Hawk /Subbase to Bordeaux)
    Feeder 10B Partial (Havensight to Bolongo)
    Feeder 7E (Cruz Bay to Zootenvaal) If Needed, Based on Load Demand
    3 AM–6 AM
    ...

The first window goes on the date the email names; if it names none, on the occurrence of its start time
nearest the time the email was sent, and each later window that starts earlier in the clock
than the one before it rolls over to the next day. Standard library only.
"""
import html
import re
from datetime import date, datetime, timedelta

_T = r"(\d{1,2})(?::(\d{2}))?\s*([AP])\.?\s*M\.?|(noon|midnight)"
WINDOW = re.compile(r"^(?:" + _T + r")\s*(?:[-–—]|to)\s*(?:" + _T + r")$", re.I)
FEEDER = re.compile(r"^Feeders?\s+0*(\d{1,2}[A-Z])\b\s*(Partial)?\s*(?:\(([^)]*)\))?\s*(.*)$", re.I)


def _minutes(h, m, ap, word):
    if word:
        return 12 * 60 if word.lower() == "noon" else 0
    return (int(h) % 12 + (12 if ap.upper() == "P" else 0)) * 60 + int(m or 0)


def _hhmm(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


def text_of(body):
    """Plain lines from an email body that may be HTML."""
    if "<" in body and re.search(r"<(br|p|div|td|span|html)\b", body, re.I):
        body = re.sub(r"(?is)<(script|style).*?</\1>", "", body)
        body = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>|</td>", "\n", body)
        body = html.unescape(re.sub(r"<[^>]+>", "", body))
    body = body.replace(" ", " ")
    return [re.sub(r"\s+", " ", line).strip() for line in body.splitlines() if line.strip()]


MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december"]
DATE = re.compile(r"\b(" + "|".join(MONTHS) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", re.I)


def stated_date(lines, sent_day):
    """The date named in the text before the first time window, if it's within 2 days of sending."""
    intro = []
    for line in lines:
        if WINDOW.match(line):
            break
        intro.append(line)
    m = DATE.search(" ".join(intro))   # plain-text bodies wrap mid-sentence ("December 3, / 2026")
    if not m:
        return None
    month, day = MONTHS.index(m.group(1).lower()) + 1, int(m.group(2))
    years = [int(m.group(3))] if m.group(3) else [sent_day.year - 1, sent_day.year, sent_day.year + 1]
    for y in years:
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if abs((d - sent_day).days) <= 2:
            return d
    return None


def is_sttj(lines):
    joined = " ".join(lines).upper()
    return "STT" in joined or "ST. THOMAS" in joined or "ST THOMAS" in joined


def parse(body, sent, tz):
    """Return [{"date": "YYYY-MM-DD", "windows": [{start, end, feeders: [...]}]}, ...] by day.

    `sent` is an aware datetime. Each feeder is {feeder, partial, area, if_needed}.
    Returns [] when the email has no St. Thomas-St. John rotation in it.
    """
    lines = text_of(body)
    if not is_sttj(lines):
        return []
    windows, current = [], None
    for line in lines:
        w = WINDOW.match(line)
        if w:
            start = _minutes(*w.group(1, 2, 3, 4))
            end = _minutes(*w.group(5, 6, 7, 8))
            current = {"start": start, "end": end, "feeders": []}
            windows.append(current)
            continue
        f = FEEDER.match(line)
        if f and current is not None:
            name = f.group(1).upper()
            if name in [x["feeder"] for x in current["feeders"]]:
                continue
            rest = f.group(4) or ""
            current["feeders"].append({
                "feeder": name,
                "partial": bool(f.group(2)) or bool(re.search(r"\bpartial\b", rest, re.I)),
                "area": re.sub(r"\s+", " ", (f.group(3) or "").strip()),
                "if_needed": bool(re.search(r"if\s+needed", rest, re.I)),
            })
        elif current is not None and current["feeders"] and re.match(r"(?i)to stop receiving|unsubscribe", line):
            break   # footer
    windows = [w for w in windows if w["feeders"]]
    if not windows:
        return []

    # Date the first window: the date the email names ("in effect on Thursday, December 3"),
    # else the occurrence of its start time nearest the send time.
    local = sent.astimezone(tz)
    first = windows[0]["start"]
    base = stated_date(lines, local.date()) or min(
        (local.date() + timedelta(days=d) for d in (-1, 0, 1)),
        key=lambda d: abs(datetime(d.year, d.month, d.day, tzinfo=tz) + timedelta(minutes=first) - local))
    days, day, prev = {}, base, None
    for w in windows:
        if prev is not None and w["start"] <= prev:
            day += timedelta(days=1)
        prev = w["start"]
        end = w["end"] if w["end"] > w["start"] else w["end"] + 24 * 60   # "10 PM–12 AM" ends at midnight
        days.setdefault(day.isoformat(), []).append(
            {"start": _hhmm(w["start"]), "end": _hhmm(end), "feeders": w["feeders"]})
    return [{"date": d, "windows": ws} for d, ws in sorted(days.items())]


if __name__ == "__main__":
    import email
    import json
    import sys
    from email import policy
    from zoneinfo import ZoneInfo
    msg = email.message_from_bytes(open(sys.argv[1], "rb").read(), policy=policy.default)
    part = msg.get_body(("plain", "html"))
    sent = email.utils.parsedate_to_datetime(msg["Date"])
    print(json.dumps(parse(part.get_content(), sent, ZoneInfo("America/St_Thomas")), indent=1))
