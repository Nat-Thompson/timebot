"""Watch both Blocked lists on the Items board (Nat, 2026-12-10).

Every pass, for each card in Blocked (Client) and Blocked (Internal):
  NEW / GONE        card entered or left Blocked since the last run
  NO WAITING_ON     no entry in state/blocked_waits.json (who or what it waits on)
  UNBLOCKED?        the linked Dev Ops card moved after the wait began, or sits in a finished list
  STALE             blocked longer than STALE_DAYS with no comment in that time (nudge the blocker)
  COMMENT           new comment on a Blocked card since the last run
  ORPHAN WAIT       a blocked_waits.json entry whose card is no longer Blocked (remove it)

Read-only on Trello. Refreshes state/blocked_baseline.json unless --dry-run.
Usage: python blocked_watch.py [--dry-run]
"""
import datetime as dt
import json
import os
import re
import sys

from _trello import STATE, LISTS, get

DRY = "--dry-run" in sys.argv
STALE_DAYS = 7
BASE = os.path.join(STATE, "blocked_baseline.json")
WAITS = os.path.join(STATE, "blocked_waits.json")
FINISHED = {"Deployed to Prod", "Done"}
NOW = dt.datetime.now(dt.timezone.utc)


def parse(ts):
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def main():
    base = json.load(open(BASE)) if os.path.exists(BASE) else {"cards": {}, "at": None}
    waits = json.load(open(WAITS, encoding="utf-8")) if os.path.exists(WAITS) else {}
    since = base.get("at")
    devops_lists = {l["id"]: l["name"] for l in get("boards/5cIqQD15/lists?fields=name")}

    cards = {}
    for col in ("client", "internal"):
        for c in get(f"lists/{LISTS['blocked_' + col]}/cards?fields=name,desc,shortLink,dateLastActivity"):
            cards[c["shortLink"]] = {"name": c["name"], "col": col, "desc": c.get("desc", ""),
                                     "id": c["id"]}

    for s in sorted(set(cards) - set(base["cards"])):
        print("NEW", s, f"[{cards[s]['col']}]", cards[s]["name"][:90])
    for s in sorted(set(base["cards"]) - set(cards)):
        print("GONE", s, base["cards"][s][:90])

    for s, c in sorted(cards.items()):
        w = waits.get(s)
        tag = f"{s} [{c['col']}] {c['name'][:70]}"
        if not w:
            print("NO WAITING_ON", tag)
        comments = get(f"cards/{s}/actions?filter=commentCard&limit=20&fields=data,date")
        last_comment = parse(comments[0]["date"]) if comments else None
        if since:
            for a in reversed(comments):
                if a["date"] > since:
                    print("COMMENT", s, a["date"][5:16], "|", a["data"]["text"].split("\n")[0][:110])
        wait_since = None
        if w and w.get("since"):
            try:
                wait_since = dt.datetime.fromisoformat(w["since"][:10]).replace(tzinfo=dt.timezone.utc)
            except ValueError:
                pass
        for dv in re.findall(r"trello\.com/c/([A-Za-z0-9]{8})", c["desc"]):
            try:
                d = get(f"cards/{dv}?fields=idList,dateLastActivity,name")
            except Exception:
                continue
            lname = devops_lists.get(d["idList"])
            if not lname:
                continue  # an Items card or other link, not a Dev Ops card
            moved_after = wait_since is None or parse(d["dateLastActivity"]) > wait_since
            if moved_after and (lname in FINISHED or since is None or d["dateLastActivity"] > since):
                print("UNBLOCKED?", tag, f"| dev ops {dv} now in {lname}, active {d['dateLastActivity'][:10]}")
        ref = max([t for t in (last_comment, wait_since) if t], default=None)
        if ref and (NOW - ref).days >= STALE_DAYS:
            who = (w or {}).get("waiting_on", "?")
            print("STALE", tag, f"| waiting on {who}, quiet {(NOW - ref).days} days")

    for s in sorted(set(waits) - set(cards)):
        print("ORPHAN WAIT", s, "| remove from blocked_waits.json")

    print(f"blocked: {len(cards)} cards, checked at {NOW.isoformat(timespec='seconds')}"
          + (" (dry run, baseline not refreshed)" if DRY else ""))
    if not DRY:
        json.dump({"at": NOW.isoformat(timespec="seconds").replace("+00:00", "Z"),
                   "cards": {s: c["name"] for s, c in cards.items()}}, open(BASE, "w"))


if __name__ == "__main__":
    main()
