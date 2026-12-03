"""Read WAPA's St. Thomas-St. John rotational outage schedule PDF.

WAPA posts the schedule as a designed graphic (one card per time window, feeders listed in
each card) at a fixed address, replacing it whenever the schedule changes. The PDF has a
text layer, but in no useful order, so this reads it by position: each white time-window
heading starts a column, and every "Feeder ..." line below it, in the same column, belongs
to that window. Text that is off the page, or covered by a shape drawn on top of it (WAPA
has edited old feeder labels out that way), is ignored.

Needs PyMuPDF (pip install pymupdf).
"""
import re
from datetime import date

import pymupdf

URL = "https://www.viwapa.vi/docs/default-source/outage-schedule/sttstj-rotational-outage-schedule-doc.pdf"

MONTHS = ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST",
          "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"]
DATE = re.compile(r"(" + "|".join(MONTHS) + r")(\d{1,2}),?(\d{4})")
WINDOW = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*([AP])\.?\s*M\.?\s*[-–—]\s*(\d{1,2})(?::(\d{2}))?\s*([AP])\.?\s*M\.?$", re.I)
FEEDER = re.compile(r"^Feeders?\s+0*(\d{1,2}[A-Z])\b\s*(Partial)?", re.I)


def _minutes(h, m, ap):
    return (int(h) % 12 + (12 if ap.upper() == "P" else 0)) * 60 + int(m or 0)


def _hhmm(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _spans(page):
    """Visible text spans: (text, bbox, white?) in drawing order, hidden ones dropped."""
    # A cover-up is a plain, solid box. The design tool also lays invisible (opacity 0) link
    # boxes over everything, and decorative shapes only have a bounding box, so skip those.
    covers = [(d["seqno"], d["rect"]) for d in page.get_drawings()
              if d.get("fill") is not None and (d.get("fill_opacity") or 0) > 0.5
              and len(d["items"]) == 1 and d["items"][0][0] in ("re", "qu")]
    out = []
    for s in page.get_texttrace():
        text = "".join(chr(c[0]) for c in s["chars"]).strip()
        if not text:
            continue
        box = pymupdf.Rect(s["bbox"])
        if not box.intersects(page.rect) or box.x0 < page.rect.x0 - 1 or box.x1 > page.rect.x1 + 1:
            continue
        mid = pymupdf.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
        if any(seq > s["seqno"] and r.contains(mid) for seq, r in covers):
            continue   # something was drawn over it
        color = s.get("color") or (0, 0, 0)
        white = all(c > 0.9 for c in color[:3])
        out.append((text, box, white))
    return out


def _merge_lines(spans):
    """Texttrace splits a line into several spans; glue neighbours on the same baseline."""
    spans = sorted(spans, key=lambda s: (round(s[1].y1), s[1].x0))
    lines = []
    for text, box, white in spans:
        last = lines[-1] if lines else None
        if last and last[2] == white and abs(last[1].y1 - box.y1) < 3 and 0 <= box.x0 - last[1].x1 < 12:
            lines[-1] = (last[0] + ("" if last[0].endswith(" ") else " ") + text, last[1] | box, white)
        else:
            lines.append((text, pymupdf.Rect(box), white))
    return lines


def parse(blob):
    """Return {"date": "YYYY-MM-DD" | None, "windows": [{start, end, feeders: [{feeder, partial, area}]}]}."""
    doc = pymupdf.open(stream=blob, filetype="pdf")
    sched_date, windows = None, {}
    for page in doc:
        lines = _merge_lines(_spans(page))
        heads = []
        for text, box, white in lines:
            compact = re.sub(r"\s+", "", text).upper()
            m = DATE.search(compact)
            if m and not sched_date:
                sched_date = date(int(m.group(3)), MONTHS.index(m.group(1)) + 1, int(m.group(2))).isoformat()
            w = WINDOW.match(text.strip())
            if w:
                start = _minutes(w.group(1), w.group(2), w.group(3))
                end = _minutes(w.group(4), w.group(5), w.group(6))
                if end <= start:
                    end += 24 * 60          # "10 PM - 12 AM" ends at midnight
                heads.append({"x": (box.x0 + box.x1) / 2, "y": box.y1, "start": start, "end": end})
        if not heads:
            continue
        # Column edges: halfway between neighbouring headings.
        heads.sort(key=lambda h: h["x"])
        for i, h in enumerate(heads):
            h["lo"] = (heads[i - 1]["x"] + h["x"]) / 2 if i else -1e9
            h["hi"] = (h["x"] + heads[i + 1]["x"]) / 2 if i + 1 < len(heads) else 1e9
            h["items"] = []
        for text, box, white in lines:
            if white:
                continue
            cx = (box.x0 + box.x1) / 2
            col = next((h for h in heads if h["lo"] <= cx < h["hi"] and box.y0 > h["y"]), None)
            if col:
                col["items"].append((box.y0, text))
        for h in heads:
            feeders, current = [], None
            for _, text in sorted(h["items"]):
                m = FEEDER.match(text)
                if m:
                    current = {"feeder": m.group(1).upper(), "partial": bool(m.group(2)), "area": ""}
                    rest = text[m.end():].strip(" -()")
                    if rest:
                        current["area"] = rest
                    feeders.append(current)
                elif current is not None and not text.lower().startswith("outage"):
                    current["area"] = (current["area"] + " " + text).strip()
            for f in feeders:
                f["area"] = re.sub(r"\s+", " ", f["area"].replace("(", "").replace(")", "")).strip()
            key = (h["start"], h["end"])
            windows.setdefault(key, [])
            for f in feeders:
                if f["feeder"] not in [x["feeder"] for x in windows[key]]:
                    windows[key].append(f)
    return {
        "date": sched_date,
        "windows": [{"start": _hhmm(s), "end": _hhmm(e), "feeders": fs} for (s, e), fs in sorted(windows.items())],
    }


if __name__ == "__main__":
    import json
    import sys
    print(json.dumps(parse(open(sys.argv[1], "rb").read()), indent=1))
