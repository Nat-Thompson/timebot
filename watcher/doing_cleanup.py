"""Doing-column cleanup (Nat, 2026-11-16): every ~30 min, find Items cards sitting in Doing (Client or
Internal) that are finished and can move to Done.

Usage (PYTHONPATH = this folder):
  python doing_cleanup.py            # move the AUTO cards, list the REVIEW cards
  python doing_cleanup.py --dry-run  # move nothing, print both lists

AUTO (moved to the matching Done list, with a [WATCHER] comment):
  every Dev Ops card linked in the Items card's description is in "Deployed to Prod" or "Done",
  and the Items card has had no activity for at least 2 hours (so the deploy session has had time to
  post its Tempo and records).
REVIEW (never moved by the script; WATCHER reads the latest comments and decides, or asks Nat):
  no Dev Ops link and no activity for 3+ days, or a linked Dev Ops card that is finished while
  another linked one is not.
Cards in Blocked or With Client are not touched. Cards whose name says "Meetings - <Month>" or
"WATCHER coordination" are standing time cards and are never moved.
"""
import datetime as dt
import re
import sys
from _trello import DEVOPS, DOING, DONE, LISTS, call, get

DRY = "--dry-run" in sys.argv
NOW = dt.datetime.now(dt.timezone.utc)
FINISHED = {"deployed to prod", "done"}
SHORT = re.compile(r"trello\.com/c/([A-Za-z0-9]{8})")
STANDING = re.compile(r"Meetings - |WATCHER coordination|Internal meetings", re.I)


def age_h(iso):
    return (NOW - dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 3600


devops_lists = {l["id"]: l["name"].strip().lower() for l in get(f"boards/{DEVOPS}/lists?fields=name")}
devops = {c["shortLink"]: devops_lists.get(c["idList"], "?")
          for c in get(f"boards/{DEVOPS}/cards?fields=shortLink,idList")}
done_for = {LISTS["doing_client"]: LISTS["done_client"], LISTS["doing_internal"]: LISTS["done_internal"]}

auto, review = [], []
for lid, side in DOING.items():
    for c in get(f"lists/{lid}/cards?fields=name,desc,shortLink,idList,dateLastActivity"):
        if STANDING.search(c["name"]):
            continue
        links = [s for s in SHORT.findall(c.get("desc") or "") if s in devops]
        idle = age_h(c["dateLastActivity"])
        states = [devops[s] for s in links]
        if links and all(st in FINISHED for st in states):
            (auto if idle >= 2 else review).append((c, side, f"Dev Ops {', '.join(links)} finished ({', '.join(states)}), idle {idle:.0f} h"))
        elif links and any(st in FINISHED for st in states):
            review.append((c, side, f"mixed Dev Ops states {dict(zip(links, states))}"))
        elif not links and idle >= 72:
            review.append((c, side, f"no Dev Ops link, idle {idle / 24:.1f} days"))

for c, side, why in auto:
    if DRY:
        print(f"WOULD MOVE TO DONE ({side})", c["shortLink"], c["name"][:80], "|", why)
        continue
    r = call("PUT", f"cards/{c['shortLink']}", {"idList": done_for[c["idList"]], "pos": "top"})
    assert r["idList"] == done_for[c["idList"]]
    call("POST", f"cards/{c['shortLink']}/actions/comments",
         {"text": f"[WATCHER] Doing cleanup: moved to Done. {why}."})
    print(f"MOVED TO DONE ({side})", c["shortLink"], c["name"][:80], "|", why)
for c, side, why in review:
    print(f"REVIEW ({side})", c["shortLink"], c["name"][:80], "|", why)
print(f"auto: {len(auto)} review: {len(review)}")
