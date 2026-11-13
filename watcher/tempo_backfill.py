"""Daily Tempo check-and-backfill for Nat's own time (rule set by Nat on 2026-11-12).

Tempo lives as Trello comments on the Items board: one comment per card per work day, edited in
place, line 1 exactly "[date: YYYY-MM-DD] <summary> - <N> minutes". The existing Claude-time
entries (20-second cap) stay as they are. On top of them this script adds Nat's personal timeline:

  1. Meetings: calendar events Nat attended (not declined) with another attendee, at their actual
     length (Savvy Minutes recording duration when one matches, else the scheduled length).
     Skipped: Nat's deploy notification / PLACEHOLDER / maintenance blocks, all-day, focus and
     out-of-office events. Credited to the client's "Meetings - <Month YYYY>" card, else the
     client's card worked that day, else its most recently active card. Internal (Reid/515)
     meetings go to "[SAVVYOTTER] Internal meetings (Reid, 515) - <Month YYYY>".
  2. Nat active: real messages Nat typed in any Claude session (~/.claude/projects/*/*.jsonl),
     merged into one timeline. Each gap between consecutive Nat messages counts at most 5 minutes
     and is credited to the session of the later message, on the card that session logs Tempo to
     (nearest in time), else a card shortlink in its prompts, else the WATCHER coordination card.
  3. Email: each email Nat sent counts 5 minutes ending at its send time, on the client's card by
     recipient domain, else the WATCHER coordination card. Teams is skipped (it cannot be read
     without opening chats, which marks them read).
  4. Union: meetings win over Nat active, which wins over email, so no wall-clock minute counts twice.
  5. Top-up (weekdays only): if the day's total logged minutes is under 480, the shortfall is split
     across that day's cards in proportion to their minutes and marked "top-up to 8h: +N". This is
     not evidence-based (Nat's call, 2026-11-12) and is kept on its own line.

Writes: edits the existing comment for card+date in place (same action id, keeps author and date),
creates one only when none exists. Line 1 gets the new total; lines 2+ keep any notes and get
  breakdown: claude 22m, meetings 45m, Nat active 31m, email 10m
  top-up to 8h: +12
  <one line per meeting / email / active source>
Idempotent: the Claude part is recovered as line-1 minutes minus the components in our own
breakdown line (state/tempo_backfill.json is the fallback when the line was removed), so a re-run
recomputes instead of adding twice.

Inputs the script cannot fetch itself (no Google credentials here), refreshed by WATCHER first:
  state/tempo_calendar_raw.json  Calendar list_events (primary, timeZone America/Chicago,
                                 startTime <first day>T00:00:00, endTime <day after last>T00:00:00,
                                 orderBy startTime, pageSize 250), saved as returned.
  state/gmail_sent_raw.json      Gmail search_threads "in:sent after:<first> before:<day after last>"
                                 (view THREAD_VIEW_METADATA_ONLY, pageSize 50, every page) saved as
                                 {"threads": [...]}. For every thread whose messageCount is larger
                                 than its messages list, also run get_thread (METADATA_ONLY) and
                                 append that result to "threads". The script refuses to run when a
                                 thread is still incomplete.

Usage (PYTHONPATH = this folder):
  python tempo_backfill.py --date 2026-11-11 [--dry-run]
  python tempo_backfill.py --from 2026-11-02 --to 2026-11-11 [--dry-run]
  python tempo_backfill.py --previous-workday [--dry-run]   # Mon: Fri..Sun, else yesterday
Options: --verbose (per-card lines), --allow-stale (skip the 12 h freshness check on the raw files).
"""
import argparse
import bisect
import datetime as dt
import glob
import json
import os
import re
import sys
import urllib.request

from _trello import STATE, ITEMS, call, get, assert_clean

try:
    from zoneinfo import ZoneInfo
    CT = ZoneInfo("America/Chicago")
except Exception:  # no tzdata: this box runs on CT
    CT = dt.datetime.now().astimezone().tzinfo

ME = "nat.thompson@savvyotter.com"
STATE_FILE = os.path.join(STATE, "tempo_backfill.json")
CAL_RAW = os.path.join(STATE, "tempo_calendar_raw.json")
MAIL_RAW = os.path.join(STATE, "gmail_sent_raw.json")
PROJECTS = os.path.join(os.path.expanduser("~"), ".claude", "projects")
MINUTES_API = "http://127.0.0.1:8765"
WATCHER_CARD = "P0dNemNL"           # fallback: [SAVVYOTTER] WATCHER coordination - November 2026
TARGET_MIN = 480
ACTIVE_GAP = 5 * 60                 # seconds, cap per gap between Nat messages
EMAIL_SEC = 5 * 60
COORDINATOR_CARDS = 4               # a session logging Tempo to more cards than this in a day is WATCHER-like
REC_MATCH = dt.timedelta(minutes=15)

# Client groups: card prefixes (first is canonical), email/attendee domains, title keywords.
CLIENTS = [
    (["SCHOEL"], ["schoel.com"], ["schoel", "vgauge"]),
    (["IKON-HALSTEAD", "IKON", "HALSTEAD", "IKON/HALSTEAD"], ["halsteadmedia.com"], ["ikon", "halstead"]),
    (["ATLASRFID"], ["atlasrfidstore.com"], ["atlas rfid", "acumatica"]),
    (["ATLASCRE", "ATLAS"], ["hughkaulperkins.com"], ["atlas cre"]),
    (["GBM", "GYMBUSINESSMANAGER", "GYMMANAGER"],
     ["moneymovers.com", "gymbusinessmanager.com", "logicaldevelopers.com"], ["gbm", "gym business"]),
    (["ALANHORT"], ["alanhort.com"], ["alan hort"]),
    (["NEXTLEVEL"], [], ["next level"]),
    (["FOCALPOINTE", "FOCAL POINTE"], ["yourfocalpointe.com"], ["focal pointe"]),
    (["CATALEST"], ["catalest.com"], ["catalest"]),
    (["SMARTLINK", "WEATHERMATIC"], ["weathermatic.com"], ["smartlink", "weathermatic"]),
    (["LW", "LANDSCAPE WORKSHOP"], ["landscapeworkshop.com"], ["landscape workshop"]),
]
INTERNAL_DOMAINS = {"savvyotter.com", "codeoptimalsolutions.com", "515solutions.com"}
EMAIL_ALIASES = {"cmisom@gmail.com": "ATLASCRE"}  # Clint Isom, Atlas CRE
SKIP_TITLE = re.compile(r"^\s*(placeholder\b|staging\s*:)|\bdeploy|\bprod\b.*\b(fix|phase|upgrade|release)|"
                        r"\bphase [a-z0-9]+ on prod|\bmaintenance\b|\bpatch(ing)?\b", re.I)
NOTIFICATION = re.compile(r"this invite is a notification", re.I)
TEMPO_LINE = re.compile(r"^\s*\[date:\s*(\d{4}-\d{2}-\d{2})\]\s*(.*)$", re.I)
TEMPO_MINS = re.compile(r"-\s*(\d+(?:\.\d+)?)\s*min(?:ute)?s?\b", re.I)
OUR_LINE = re.compile(r"^\s*(breakdown:|top-up to 8h:|meeting:|nat active:|email:)", re.I)
RECONSTRUCTED = re.compile(r"Reconstructed .{0,40}engaged time", re.I)
MEETINGS_CARD = re.compile(r"\bMeetings\s*-\s*[A-Z][a-z]+ \d{4}|Internal meetings", re.I)
BREAKDOWN = re.compile(r"^\s*breakdown:\s*(.*)$", re.I)
SHORTLINK = re.compile(r"trello\.com/c/([A-Za-z0-9]{8})")
TEMPO_WRITE = re.compile(r"(?:post_comment|edit_comment)\.py\W+([A-Za-z0-9]{8})\b|cards/([A-Za-z0-9]{8})/actions/")
SR = re.compile(r"(?s)<system-reminder>.*?</system-reminder>")


# ---------- helpers ----------
def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(CT)


def day_bounds(d):
    a = dt.datetime.combine(d, dt.time(0), CT)
    return a, a + dt.timedelta(days=1)


def hm(x):
    return x.strftime("%I:%M %p").lstrip("0")


def fmt(m):
    h, mm = divmod(int(m), 60)
    return f"{h}h {mm:02d}m" if h else f"{mm}m"


def subtract(iv, taken):
    """iv minus the union of taken intervals -> list of (a, b)."""
    out = [iv]
    for t0, t1 in taken:
        nxt = []
        for a, b in out:
            if t1 <= a or t0 >= b:
                nxt.append((a, b))
                continue
            if a < t0:
                nxt.append((a, t0))
            if t1 < b:
                nxt.append((t1, b))
        out = nxt
    return out


def dur(ivs):
    return sum((b - a).total_seconds() for a, b in ivs)


# ---------- Trello ----------
class Board:
    def __init__(self):
        self.cards = {c["shortLink"]: c for c in get(
            f"boards/{ITEMS}/cards/all?fields=name,shortLink,labels,closed,dateLastActivity,idList")}
        self.by_id = {c["id"]: c for c in self.cards.values()}

    def prefix(self, link):
        m = re.match(r"\s*\[([^\]]+)\]", self.cards.get(link, {}).get("name", ""))
        return m.group(1).strip().upper() if m else None

    def named(self, pattern):
        rx = re.compile(pattern, re.I)
        hits = [c for c in self.cards.values() if rx.search(c["name"])]
        hits.sort(key=lambda c: c.get("dateLastActivity", ""), reverse=True)
        hits.sort(key=lambda c: c["closed"])  # stable: open first, then most recently active
        return hits[0]["shortLink"] if hits else None


def tempo_comments(since):
    """All Tempo comments on the board posted since `since` (date), as list of actions."""
    since_utc = dt.datetime.combine(since - dt.timedelta(days=1), dt.time(0), CT).astimezone(dt.timezone.utc)
    out, before = [], None
    while True:
        q = f"boards/{ITEMS}/actions?filter=commentCard&limit=1000&since={since_utc:%Y-%m-%dT%H:%M:%SZ}"
        page = get(q + (f"&before={before}" if before else ""))
        out += page
        if len(page) < 1000:
            return out
        before = page[-1]["id"]


def parse_comment(text):
    lines = (text or "").strip().splitlines()
    if not lines:
        return None
    m = TEMPO_LINE.match(lines[0])
    if not m:
        return None
    rest = m.group(2)
    hits = list(TEMPO_MINS.finditer(rest))
    mins = round(float(hits[-1].group(1))) if hits else 0
    summary = rest[:hits[-1].start()].strip() if hits else rest.strip()
    comp = None
    for ln in lines[1:]:
        b = BREAKDOWN.match(ln)
        if b:
            comp = {k: int(v) for k, v in re.findall(r"(meetings|nat active|email)\s+(\d+)m", b.group(1), re.I)}
            comp = {k.lower(): v for k, v in comp.items()}
    topup = 0
    for ln in lines[1:]:
        t = re.match(r"^\s*top-up to 8h:\s*\+(\d+)", ln, re.I)
        if t:
            topup = int(t.group(1))
    notes = [ln for ln in lines[1:] if not OUR_LINE.match(ln)]
    return {"date": m.group(1), "summary": summary, "minutes": mins, "ours": comp, "topup": topup, "notes": notes}


# ---------- Source 1: meetings ----------
def minutes_recordings(log):
    try:
        html = urllib.request.urlopen(MINUTES_API + "/", timeout=10).read().decode("utf-8", "replace")
        m = re.search(r"token[\"']?\s*[:=]\s*[\"']([^\"']+)", html, re.I)
        req = urllib.request.Request(MINUTES_API + "/api/meetings", headers={"x-savvyminutes-token": m.group(1)})
        rows = json.load(urllib.request.urlopen(req, timeout=10))
    except Exception as e:  # never print the token; the error text does not contain it
        log.append(f"Savvy Minutes API unavailable ({type(e).__name__}): scheduled lengths used")
        return []
    recs = []
    for r in rows:
        if r.get("started_at") and r.get("duration"):
            a = dt.datetime.fromtimestamp(float(r["started_at"]), CT)
            recs.append({"id": r["id"], "title": r.get("title", ""), "start": a,
                         "end": a + dt.timedelta(seconds=float(r["duration"]))})
    return recs


def classify(ev):
    if ev.get("status") == "cancelled":
        return "cancelled"
    if ev.get("eventType", "DEFAULT") not in ("DEFAULT", "FROM_GMAIL"):
        return ev.get("eventType", "").lower()
    if "dateTime" not in ev.get("start", {}):
        return "all-day"
    att = ev.get("attendees", [])
    me = next((a for a in att if a.get("self") or a.get("email") == ME), None)
    if me and me.get("responseStatus") == "declined":
        return "declined"
    others = [a for a in att if not (a.get("self") or a.get("email") == ME or a.get("resource"))]
    if not others:
        return "no other attendee"
    mine = (ev.get("organizer") or {}).get("self") or (ev.get("organizer") or {}).get("email") == ME
    if NOTIFICATION.search(ev.get("description", "") or ""):
        return "notification block"
    if mine and SKIP_TITLE.search(ev.get("summary", "")):
        return "deploy/placeholder block"
    if re.search(r"\bfocus\b|out of office|\booo\b", ev.get("summary", ""), re.I):
        return "focus/OOO"
    return None


def client_of(emails, text=""):
    """Canonical client prefix for a set of addresses (+ title text), 'INTERNAL', or None."""
    doms = []
    for e in emails:
        e = e.lower()
        if e in EMAIL_ALIASES:
            return EMAIL_ALIASES[e]
        doms.append(e.split("@")[-1])
    for prefixes, domains, _ in CLIENTS:
        if any(d in domains for d in doms):
            return prefixes[0]
    low = text.lower()
    for prefixes, _, kws in CLIENTS:
        if any(re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", low) for k in kws):
            return prefixes[0]
    if doms and all(d in INTERNAL_DOMAINS for d in doms):
        return "INTERNAL"
    return None


def group(prefix):
    for prefixes, _, _ in CLIENTS:
        if prefix in prefixes:
            return prefixes
    return [prefix]


def meetings_for(day, events, recs, log):
    a, b = day_bounds(day)
    out = []
    for ev in events:
        if "dateTime" not in ev.get("start", {}):
            continue
        s, e = ts(ev["start"]["dateTime"]), ts(ev["end"]["dateTime"])
        if not (a <= s < b):
            continue
        why = classify(ev)
        title = ev.get("summary", "")
        if why:
            log.append(f"{day} skip meeting {hm(s)} '{title}': {why}")
            continue
        rec = None
        best = 0
        for r in recs:
            if s - REC_MATCH <= r["start"] <= e:
                ov = (min(e, r["end"]) - max(s, r["start"])).total_seconds()
                if ov > best:
                    best, rec = ov, r
        if rec:
            iv, src = (rec["start"], rec["end"]), f"recording #{rec['id']}"
        else:
            iv, src = (s, e), "scheduled"
        emails = [x["email"] for x in ev.get("attendees", []) if not (x.get("self") or x.get("email") == ME)]
        out.append({"title": title, "iv": iv, "src": src, "client": client_of(emails, title + " " + (ev.get("description") or "")[:300])})
    out.sort(key=lambda m: m["iv"][0])
    return out


# ---------- Source 2: Nat active ----------
def nat_events(day_from, day_to, board, log):
    """All real Nat messages across sessions, plus per-session card hints.
    Returns (events [(t, session)], tempo_writes {session: [(t, card)]}, prompt_cards {session: [(t, card)]})."""
    lo = dt.datetime.combine(day_from - dt.timedelta(days=1), dt.time(0), CT)
    hi = dt.datetime.combine(day_to + dt.timedelta(days=1), dt.time(0), CT)
    events, writes, prompts = [], {}, {}
    for f in glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")):
        if dt.datetime.fromtimestamp(os.path.getmtime(f), CT) < lo:
            continue
        sess = os.path.splitext(os.path.basename(f))[0]
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"type":"user"' not in line and '"tool_use"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                t = d.get("timestamp")
                if not t:
                    continue
                t = ts(t)
                if d.get("type") == "assistant" and '[date:' in line:
                    for c in d.get("message", {}).get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "tool_use":
                            s = json.dumps(c.get("input"))
                            if "[date:" in s:
                                for m in TEMPO_WRITE.finditer(s):
                                    card = m.group(1) or m.group(2)
                                    if card in board.cards:
                                        writes.setdefault(sess, []).append((t, card))
                    continue
                if d.get("type") != "user" or (d.get("origin") or {}).get("kind") != "human":
                    continue
                c = d.get("message", {}).get("content")
                if isinstance(c, list):
                    if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
                        continue
                    has_img = any(isinstance(x, dict) and x.get("type") == "image" for x in c)
                    text = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
                else:
                    has_img, text = False, c or ""
                text = SR.sub("", text).strip()
                if not text and not has_img:
                    continue
                if text.startswith(("<task-notification", "<scheduled-task", "<command-name>/loop",
                                    "Another Claude session sent", "<cross-session")):
                    continue
                for m in SHORTLINK.finditer(text):
                    if m.group(1) in board.cards:
                        prompts.setdefault(sess, []).append((t, m.group(1)))
                if lo <= t < hi:
                    events.append((t, sess))
    events.sort()
    for v in list(writes.values()) + list(prompts.values()):
        v.sort()
    log.append(f"Nat messages read: {len(events)} across {len({s for _, s in events})} sessions")
    return events, writes, prompts


def session_card(sess, t, writes, prompts):
    w = writes.get(sess, [])
    day = t.date()
    if w:
        same_day = {c for x, c in w if x.date() == day}
        if len(same_day) > COORDINATOR_CARDS:
            return WATCHER_CARD, "coordinator session"
        best = min(w, key=lambda x: abs((x[0] - t).total_seconds()))
        return best[1], "session Tempo"
    p = [x for x in prompts.get(sess, []) if x[0] <= t] or prompts.get(sess, [])
    if p:
        return p[-1][1], "prompt card"
    return WATCHER_CARD, "no card found"


def active_for(day, events, writes, prompts):
    a, b = day_bounds(day)
    out = []
    for (t0, _), (t1, s1) in zip(events, events[1:]):
        if not (a < t1 <= b + dt.timedelta(seconds=ACTIVE_GAP)):
            continue
        start = max(t0, t1 - dt.timedelta(seconds=ACTIVE_GAP), a)
        end = min(t1, b)
        if end > start:
            card, how = session_card(s1, t1, writes, prompts)
            out.append({"iv": (start, end), "card": card, "how": how, "session": s1})
    return out


# ---------- Source 3: email ----------
def sent_mail(log):
    raw = load(MAIL_RAW, None)
    if raw is None:
        sys.exit(f"ERROR cannot read {MAIL_RAW}; save the Gmail search_threads result there first")
    msgs = {}
    incomplete = {}
    for th in raw.get("threads", []):
        got = th.get("messages", [])
        if th.get("messageCount", len(got)) > len(got):
            incomplete[th["id"]] = (th["messageCount"], len(got))
        else:
            incomplete.pop(th["id"], None)
        for m in got:
            if "SENT" in m.get("labelIds", []) and (m.get("sender") or "").lower() == ME:
                msgs[m["id"]] = {"id": m["id"], "date": m["date"], "to": m.get("toRecipients", []),
                                 "cc": m.get("ccRecipients", [])}
    full = {th["id"] for th in raw.get("threads", []) if th.get("messageCount", 0) <= len(th.get("messages", []))}
    incomplete = {k: v for k, v in incomplete.items() if k not in full}
    for m in raw.get("messages", []):   # normalized form
        msgs.setdefault(m["id"], m)
    if incomplete:
        sys.exit("ERROR Gmail threads still incomplete (run get_thread and append them): " + ", ".join(incomplete))
    return list(msgs.values())


def mail_for(day, msgs):
    a, b = day_bounds(day)
    out = []
    for m in msgs:
        t = ts(m["date"])
        if a <= t < b:
            to = [x for x in m.get("to", []) + m.get("cc", []) if x.lower() != ME]
            first = client_of(m.get("to", [])) if m.get("to") else None
            cl = first if first not in (None, "INTERNAL") else client_of(to)
            out.append({"iv": (max(a, t - dt.timedelta(seconds=EMAIL_SEC)), t), "client": cl,
                        "to": ",".join(sorted({x.split("@")[-1].lower() for x in to}))})
    return sorted(out, key=lambda m: m["iv"][1])


# ---------- card resolution ----------
def resolve(board, client, day, existing, kind):
    month = day.strftime("%B %Y")
    if client == "INTERNAL":
        if kind == "meeting":
            c = board.named(r"^\s*\[SAVVYOTTER\]\s*Internal meetings.*" + month)
            if c:
                return c
        return board.named(r"^\s*\[SAVVYOTTER\]\s*WATCHER coordination.*" + month) or WATCHER_CARD
    if not client:
        return board.named(r"^\s*\[SAVVYOTTER\]\s*WATCHER coordination.*" + month) or WATCHER_CARD
    pfx = group(client)
    meet = None
    for p in pfx:
        meet = meet or board.named(r"^\s*\[" + re.escape(p) + r"\]\s*Meetings\s*-\s*" + month)
    worked = sorted([(v["minutes"], k) for k, v in existing.items() if board.prefix(k) in pfx], reverse=True)
    if kind == "meeting" and meet:
        return meet
    if worked:
        return worked[0][1]
    if meet:
        return meet
    cands = [c for c in board.cards.values() if board.prefix(c["shortLink"]) in pfx]
    cands.sort(key=lambda c: (not c["closed"], c.get("dateLastActivity", "")), reverse=True)
    return cands[0]["shortLink"] if cands else WATCHER_CARD


# ---------- main per-day computation ----------
def compute_day(day, board, comments, events, writes, prompts, cal, recs, msgs, state, log):
    existing = {}
    for a in comments:
        p = parse_comment(a["data"].get("text", ""))
        if not p or p["date"] != day.isoformat():
            continue
        link = a["data"]["card"].get("shortLink")
        if link in existing:
            log.append(f"{day} WARN two Tempo comments on {link}; using the oldest ({existing[link]['action']})")
            if a["date"] > existing[link]["posted"]:
                continue
        existing[link] = {**p, "action": a["id"], "posted": a["date"], "text": a["data"]["text"]}

    rows = {}
    # A day whose Nat time was already reconstructed by hand (the 2026-11-05 rebuild of 11-04, same
    # 5-minute rule plus calendar and sent mail) keeps its entries: adding the sources again would
    # count Nat's time twice. Only the top-up still applies.
    reconstructed = any(RECONSTRUCTED.search(e["text"]) and e["ours"] is None for e in existing.values())
    if reconstructed:
        log.append(f"{day} Nat time already reconstructed in existing comments: sources 1 to 3 not added again")

    def row(card):
        if card not in rows:
            ex = existing.get(card)
            st = state.get(f"{day}|{card}", {})
            if ex is None:
                claude = 0
            elif ex["ours"] is not None:
                claude = ex["minutes"] - sum(ex["ours"].values()) - ex["topup"]
            elif st:
                prev_added = st.get("meetings", 0) + st.get("nat active", 0) + st.get("email", 0) + st.get("topup", 0)
                if ex["minutes"] >= st.get("written", 0):
                    claude = ex["minutes"] - prev_added
                else:
                    claude = ex["minutes"]
                    log.append(f"{day} WARN {card}: breakdown line gone and total dropped; Claude part taken as {claude}")
            else:
                claude = ex["minutes"]
            rows[card] = {"claude": max(0, claude), "sec": {"meetings": 0.0, "nat active": 0.0, "email": 0.0},
                          "detail": [], "existing": ex}
        return rows[card]

    for k in existing:
        row(k)
    # "Card worked that day" is ranked on the Claude part only, so our own additions never move
    # later email or meetings to a different card on a re-run.
    worked_min = {k: {"minutes": rows[k]["claude"]} for k in existing}

    taken = []
    for m in ([] if reconstructed else meetings_for(day, cal, recs, log)):
        part = subtract(m["iv"], taken)
        taken += part
        card = resolve(board, m["client"], day, worked_min, "meeting")
        r = row(card)
        r["sec"]["meetings"] += dur(part)
        r["detail"].append(f"meeting: {hm(m['iv'][0])}-{hm(m['iv'][1])} CT {m['title'][:70]} ({m['src']})")
    act_by_card = {}
    for x in ([] if reconstructed else active_for(day, events, writes, prompts)):
        part = subtract(x["iv"], taken)
        taken += part
        r = row(x["card"])
        r["sec"]["nat active"] += dur(part)
        act_by_card.setdefault(x["card"], set()).add(x["how"])
    for card, hows in act_by_card.items():
        rows[card]["detail"].append("nat active: Nat's messages in Claude sessions (" + ", ".join(sorted(hows)) + ")")
    mail_n = {}
    for m in ([] if reconstructed else mail_for(day, msgs)):
        part = subtract(m["iv"], taken)
        taken += part
        card = resolve(board, m["client"], day, worked_min, "email")
        row(card)["sec"]["email"] += dur(part)
        mail_n.setdefault(card, []).append(m["to"])
    for card, tos in mail_n.items():
        rows[card]["detail"].append(f"email: {len(tos)} sent ({', '.join(sorted(set(tos)))[:120]})")

    for card, r in rows.items():
        r["mins"] = {k: int(round(v / 60)) for k, v in r["sec"].items()}
        ex = r["existing"]
        # A meetings card's first-run entry is usually the meeting itself (logged from the recording),
        # not Claude time: only what exceeds the meeting we now count stays as the Claude part.
        if (ex and ex["ours"] is None and not state.get(f"{day}|{card}") and r["mins"]["meetings"]
                and MEETINGS_CARD.search(board.cards.get(card, {}).get("name", ""))):
            r["claude"] = max(0, r["claude"] - r["mins"]["meetings"])
            r["extra_notes"] = [f"(backfill: the earlier {ex['minutes']} min entry was the meeting itself; "
                                f"Claude part kept as {r['claude']}m)"]
        r["base"] = r["claude"] + sum(r["mins"].values())
        r["topup"] = 0
    total = sum(r["base"] for r in rows.values())
    if day.weekday() < 5 and total < TARGET_MIN:
        short = TARGET_MIN - total
        weights = {k: r["base"] for k, r in rows.items() if r["base"] > 0}
        if not weights:
            log.append(f"{day} no cards with time, top-up of {short} min not placed")
        else:
            wsum = sum(weights.values())
            shares = {k: short * w / wsum for k, w in weights.items()}
            alloc = {k: int(v) for k, v in shares.items()}
            left = short - sum(alloc.values())
            for k in sorted(shares, key=lambda k: shares[k] - alloc[k], reverse=True)[:left]:
                alloc[k] += 1
            for k, v in alloc.items():
                rows[k]["topup"] = v
    for r in rows.values():
        r["final"] = r["base"] + r["topup"]
    before = sum(e["minutes"] for e in existing.values())
    return rows, before


def build_text(day, card, r, board):
    ex = r["existing"]
    if ex:
        summary = ex["summary"] or "Work"
        notes = ex["notes"] + r.get("extra_notes", [])
    else:
        parts = [k for k in ("meetings", "nat active", "email") if r["mins"][k]]
        summary = "Nat's time: " + ", ".join(p.replace("nat active", "active in sessions") for p in parts) if parts else "Nat's time"
        notes = []
    m = r["mins"]
    lines = [f"[date: {day}] {summary} - {r['final']} minutes"]
    lines += notes
    lines.append(f"breakdown: claude {r['claude']}m, meetings {m['meetings']}m, Nat active {m['nat active']}m, email {m['email']}m")
    if r["topup"]:
        lines.append(f"top-up to 8h: +{r['topup']} (not evidence-based, Nat's rule 2026-11-12)")
    lines += r["detail"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date")
    ap.add_argument("--from", dest="dfrom")
    ap.add_argument("--to", dest="dto")
    ap.add_argument("--previous-workday", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--allow-stale", action="store_true")
    a = ap.parse_args()
    today = dt.datetime.now(CT).date()
    if a.date:
        d0 = d1 = dt.date.fromisoformat(a.date)
    elif a.dfrom and a.dto:
        d0, d1 = dt.date.fromisoformat(a.dfrom), dt.date.fromisoformat(a.dto)
    elif a.previous_workday:
        d1 = today - dt.timedelta(days=1)
        d0 = today - dt.timedelta(days=3) if today.weekday() == 0 else d1
    else:
        ap.error("give --date, --from/--to or --previous-workday")
    days = [d0 + dt.timedelta(days=i) for i in range((d1 - d0).days + 1)]

    if not a.allow_stale:
        for p in (CAL_RAW, MAIL_RAW):
            if not os.path.exists(p) or (dt.datetime.now().timestamp() - os.path.getmtime(p)) > 12 * 3600:
                sys.exit(f"ERROR {os.path.basename(p)} is missing or older than 12 h; refresh it first (see --help)")
    cal = load(CAL_RAW, None)
    if cal is None:
        sys.exit(f"ERROR cannot read {CAL_RAW}")
    cal = cal.get("events", []) if isinstance(cal, dict) else cal
    log = ["Teams: skipped (not readable without opening chats, which marks them read)"]
    board = Board()
    comments = tempo_comments(d0)
    recs = minutes_recordings(log)
    msgs = sent_mail(log)
    events, writes, prompts = nat_events(d0, d1, board, log)
    state = load(STATE_FILE, {})

    print(f"{'day':<14}{'before':>8}{'claude':>8}{'meet':>7}{'active':>8}{'email':>7}{'top-up':>8}{'after':>8}")
    plan = []
    for day in days:
        rows, before = compute_day(day, board, comments, events, writes, prompts, cal, recs, msgs, state, log)
        tot = lambda k: sum(r["mins"][k] for r in rows.values())
        claude = sum(r["claude"] for r in rows.values())
        topup = sum(r["topup"] for r in rows.values())
        after = sum(r["final"] for r in rows.values())
        print(f"{day:%a %m/%d}{'':5}{fmt(before):>8}{fmt(claude):>8}{fmt(tot('meetings')):>7}{fmt(tot('nat active')):>8}"
              f"{fmt(tot('email')):>7}{('+' + fmt(topup)) if topup else '-':>8}{fmt(after):>8}")
        for card, r in sorted(rows.items(), key=lambda kv: -kv[1]["final"]):
            text = build_text(day, card, r, board)
            ex = r["existing"]
            touched = any(r["mins"].values()) or r["topup"] or (ex and ex["ours"] is not None)
            changed = bool(touched) and (ex is None or ex["text"].strip() != text.strip())
            if a.verbose and (changed or ex):
                c = board.cards.get(card, {})
                print(f"    {card} {('NEW ' if ex is None else 'EDIT' if changed else 'same')} "
                      f"{(ex or {}).get('minutes', 0):>4} -> {r['final']:>4}  {c.get('name', '?')[:60]}")
            if changed and r["final"] > 0:
                plan.append((day, card, r, text))

    unlabeled = sorted({card for _, card, _, _ in plan
                        if not any(l.get("name", "").strip() in BILLING for l in board.cards.get(card, {}).get("labels", []))})
    for line in log:
        print("note:", line)
    if unlabeled:
        print("NO BILLING LABEL:", ", ".join(f"{c} {board.cards.get(c, {}).get('name', '?')}" for c in unlabeled))
    if a.dry_run:
        print(f"dry run: {len(plan)} comment(s) would be written, nothing changed")
        return
    for day, card, r, text in plan:
        ex = r["existing"]
        if ex:
            call("PUT", f"cards/{card}/actions/{ex['action']}/comments", {"text": text})
            action = ex["action"]
        else:
            action = call("POST", f"cards/{card}/actions/comments", {"text": text})["id"]
        back = get(f"actions/{action}?fields=data")["data"]["text"]
        assert_clean(back, text)
        state[f"{day}|{card}"] = {"action": action, "claude": r["claude"], **r["mins"], "topup": r["topup"],
                                  "written": r["final"], "at": dt.datetime.now(CT).isoformat(timespec="seconds")}
        save(STATE_FILE, state)
        print(f"OK {day} {card} {'edited' if ex else 'created'} {action} | {text.splitlines()[0]}")
    print(f"wrote {len(plan)} comment(s)")


BILLING = {"Project", "Support - Billable", "Support - Warranty", "Change Order", "Retainer",
           "Support - Non Billable", "Support - Non Warranty", "Operations"}

if __name__ == "__main__":
    main()
