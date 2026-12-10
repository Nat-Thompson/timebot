"""Build Nat's Meeting Briefs web page (Nat, 2026-12-10).

Collects C:\\minions\\neave\\*-brief-YYYY-MM-DD.html from the last DAYS days, copies each into
state/briefs_site/briefs/<date>/<file> with Zoom/Meet passcodes stripped, and writes
state/briefs_site/index.html: today first, then upcoming, then past days, each brief linked.
Meeting times and attendees come from state/calendar_seen.json / meetings_today.json when known.
Publish with claude-artifacts publish_files (slug in state/briefs_artifact.txt).

Usage: python briefs_page.py [--days 21]
"""
import datetime as dt
import glob
import html
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
SRC = r"C:\minions\neave"
OUT = os.path.join(STATE, "briefs_site")
DAYS = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 21
TODAY = dt.date.today()

SECRET = [
    (re.compile(r"([?&](?:pwd|pin|passcode)=)[^\"'&<\s]+", re.I), r"\1REMOVED"),
    (re.compile(r"(Passcode:?\s*)[A-Za-z0-9]{4,}", re.I), r"\1(see invite)"),
    (re.compile(r"(\*)\d{4,}#"), r"\1(see invite)#"),
]


def scrub(text):
    for rx, rep in SECRET:
        text = rx.sub(rep, text)
    return text


def title_of(text, fallback):
    m = re.search(r"<h1[^>]*>(.*?)</h1>", text, re.S | re.I) or re.search(r"<title>(.*?)</title>", text, re.S | re.I)
    t = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else fallback
    return html.unescape(re.sub(r"\s+", " ", t))


def times():
    """Map brief file name -> (start text, attendees) from the meetings state, when known."""
    out = {}
    mt = os.path.join(STATE, "meetings_today.json")
    if os.path.exists(mt):
        d = json.load(open(mt, encoding="utf-8"))
        for m in d.get("meetings", []):
            if m.get("brief"):
                out[os.path.basename(m["brief"])] = (m.get("start", ""), ", ".join(m.get("attendees", [])))
    return out


def main():
    if os.path.exists(OUT):
        shutil.rmtree(OUT)
    os.makedirs(OUT)
    known = times()
    by_day = {}
    for p in glob.glob(os.path.join(SRC, "*-brief-????-??-??.html")):
        name = os.path.basename(p)
        day = dt.date.fromisoformat(name[-15:-5])
        if (TODAY - day).days > DAYS:
            continue
        text = scrub(open(p, encoding="utf-8", errors="replace").read())
        rel = f"briefs/{day.isoformat()}/{name}"
        os.makedirs(os.path.join(OUT, os.path.dirname(rel)), exist_ok=True)
        open(os.path.join(OUT, rel), "w", encoding="utf-8").write(text)
        start, who = known.get(name, ("", ""))
        by_day.setdefault(day, []).append({"rel": rel, "title": title_of(text, name), "start": start, "who": who})

    def section(day, items, label):
        rows = "".join(
            f'<li><a href="{html.escape(i["rel"])}">{html.escape(i["title"])}</a>'
            + (f' <span class="t">{html.escape(i["start"])}</span>' if i["start"] else "")
            + (f'<div class="w">{html.escape(i["who"])}</div>' if i["who"] else "")
            + "</li>"
            for i in sorted(items, key=lambda x: (x["start"] or "~", x["title"]))
        )
        return f'<section><h2>{label}</h2><ul>{rows}</ul></section>'

    parts = []
    days = sorted(by_day)
    if TODAY in by_day:
        parts.append(section(TODAY, by_day[TODAY], "Today, " + TODAY.strftime("%a %b %-d") if os.name != "nt" else "Today, " + TODAY.strftime("%a %b ") + str(TODAY.day)))
    else:
        parts.append('<section><h2>Today</h2><p class="none">No briefs for today yet.</p></section>')
    for d in [d for d in days if d > TODAY]:
        parts.append(section(d, by_day[d], d.strftime("%a %b ") + str(d.day)))
    for d in sorted([d for d in days if d < TODAY], reverse=True):
        parts.append(section(d, by_day[d], d.strftime("%a %b ") + str(d.day)))

    stamp = dt.datetime.now().strftime("%a %b %d, %I:%M %p").replace(" 0", " ")
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Meeting Briefs</title>
<style>
:root {{ color-scheme: light dark; --fg:#1f2328; --mut:#656d76; --bd:#d0d7de; --acc:#0969da; --bg:#fff; --card:#f6f8fa; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg:#e6edf3; --mut:#9198a1; --bd:#30363d; --acc:#4493f8; --bg:#0d1117; --card:#161b22; }} }}
body {{ font: 15px/1.5 system-ui, -apple-system, Segoe UI, sans-serif; color: var(--fg); background: var(--bg); max-width: 760px; margin: 0 auto; padding: 24px 16px 48px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }} .sub {{ color: var(--mut); margin: 0 0 20px; font-size: 13px; }}
section {{ background: var(--card); border: 1px solid var(--bd); border-radius: 8px; padding: 10px 16px; margin: 0 0 12px; }}
h2 {{ font-size: 15px; margin: 4px 0 6px; }} ul {{ list-style: none; padding: 0; margin: 0; }}
li {{ padding: 6px 0; border-top: 1px solid var(--bd); }} li:first-child {{ border-top: 0; }}
a {{ color: var(--acc); text-decoration: none; font-weight: 600; }} a:hover {{ text-decoration: underline; }}
.t {{ color: var(--mut); font-size: 13px; margin-left: 6px; }} .w {{ color: var(--mut); font-size: 13px; }} .none {{ color: var(--mut); margin: 4px 0; }}
</style></head><body>
<h1>Meeting Briefs</h1><p class="sub">Updated {stamp} CT. Times in CT. Last {DAYS} days plus upcoming.</p>
{''.join(parts)}
</body></html>"""
    open(os.path.join(OUT, "index.html"), "w", encoding="utf-8").write(page)
    n = sum(len(v) for v in by_day.values())
    print(f"OK {OUT} | {n} briefs over {len(by_day)} days | today {len(by_day.get(TODAY, []))}")
    for d in days:
        for i in by_day[d]:
            print("FILE", i["rel"])


if __name__ == "__main__":
    main()
