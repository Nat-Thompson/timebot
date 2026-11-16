"""Changes-requested watch (Nat, 2026-11-16): every pass, look at Dev Ops cards in "Reviewing PR" that
carry the red "Changes requested" label and report anything new since the last pass:
  - a new comment on the card (from anyone), and
  - new commits on any GitHub PR linked in the card description or comments.

Usage (PYTHONPATH = this folder):
  python review_watch.py            # report and remember what was seen
  python review_watch.py --dry-run  # report without updating state
  python review_watch.py --baseline # remember everything now, report nothing (first run / reset)

Output lines:
  NEW COMMENT <card> <author> <time> | <first 160 chars>
  NEW COMMITS <card> <owner/repo#n> head <sha7> (was <sha7>)
WATCHER then decides: if the author says fixes are pushed (or there are new commits), swap red ->
blue and start a re-review (its own session, never a background agent). Comments that only ask a
question go to Nat.
"""
import json
import os
import re
import subprocess
import sys
from _trello import DEVOPS, STATE, get

DRY = "--dry-run" in sys.argv
BASE = "--baseline" in sys.argv
STATE_FILE = os.path.join(STATE, "review_watch.json")
PR = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")

seen = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
lists = {l["id"]: l["name"].strip().lower() for l in get(f"boards/{DEVOPS}/lists?fields=name")}
labels = {l["name"]: l["id"] for l in get(f"boards/{DEVOPS}/labels?fields=name") if l["name"]}
red = labels.get("Changes requested")


def pr_head(repo, n):
    r = subprocess.run(["gh", "api", f"repos/{repo}/pulls/{n}", "--jq", ".head.sha"],
                       capture_output=True, text=True)
    return r.stdout.strip() or None


new_state, out = {}, []
for c in get(f"boards/{DEVOPS}/cards?fields=name,shortLink,idList,idLabels,desc"):
    if lists.get(c["idList"]) != "reviewing pr" or red not in c["idLabels"]:
        continue
    sl = c["shortLink"]
    prev = seen.get(sl, {})
    acts = get(f"cards/{sl}/actions?filter=commentCard&limit=50")
    ids = [a["id"] for a in acts]
    text = (c.get("desc") or "") + " ".join(a["data"]["text"] for a in acts)
    prs = sorted({f"{m[0]}#{m[1]}" for m in PR.findall(text)})
    heads = {}
    for p in prs:
        repo, n = p.split("#")
        heads[p] = pr_head(repo, n)
    if prev and not BASE:
        for a in reversed(acts):
            if a["id"] not in prev.get("comments", []):
                who = a.get("memberCreator", {}).get("username", "?")
                body = " ".join(a["data"]["text"].split())[:160]
                out.append(f"NEW COMMENT {sl} {who} {a['date'][:16]} | {body}")
        for p, h in heads.items():
            old = prev.get("heads", {}).get(p)
            if h and old and h != old:
                out.append(f"NEW COMMITS {sl} {p} head {h[:7]} (was {old[:7]})")
    elif not prev and not BASE:
        out.append(f"NOW WATCHING {sl} {c['name'][:70]} ({len(ids)} comments, PRs {', '.join(prs) or 'none'})")
    new_state[sl] = {"comments": ids, "heads": heads}

for line in out:
    print(line)
if not DRY:
    json.dump(new_state, open(STATE_FILE, "w"), indent=1)
print(f"watched: {len(new_state)} red card(s), events: {len(out)}")
