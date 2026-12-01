#!/usr/bin/env python3
"""
Asana Widget Dashboard.

A self-contained local app. Starts a small web server that serves a single-page
dashboard of project "widgets". Click a widget to drill into a detail view with a
per-assignee estimated-hours bar chart, a Refresh button, and a "last updated" time.

Run:  python creative_asana_app.py     (opens http://localhost:8765)

Add more widgets by appending to PROJECTS below.
Token: the signed-in user's, posted by the page to /api/token (from Firestore). ASANA_PAT
(env var, or the Windows User env var in the registry) is optional and only used until then.
"""

import gzip
import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Each entry becomes a clickable widget on the dashboard.
# "cap" (optional) is the project's monthly hour capacity, shown on the widgets.
# "kind" (optional) classifies the engagement (e.g. "Support"); it tags the project's card on
# MSA Project Capacity. "Hourly" projects (billed by the hour) get their own section there.
PROJECTS = [
    {"gid": "1214228966572515", "name": "Georgia Grown Market MSA", "cap": 70},
    {"gid": "1214228966572497", "name": "Mid Eastern MSA", "cap": 38},
    {"gid": "1214228966572546", "name": "Cohen's Retreat MSA", "cap": 40},
    {"gid": "1216989200658405", "name": "My Pest Solutions SEO"},
    {"gid": "1214228966572508", "name": "Firebird MSA"},
    {"gid": "1214228966572503", "name": "Myrick Marine"},
    {"gid": "1214229029715234", "name": "Savannah Bee Company", "cap": 40, "kind": "Support"},
    {"gid": "1214228966572536", "name": "CMD: Concierge Clinics"},
    {"gid": "1214228966572531", "name": "CMD: Pathologic"},
    {"gid": "1214228966572526", "name": "CMD: Products"},
    {"gid": "1214228966572521", "name": "Georgia Skin & Cancer Clinic", "cap": 5},
    {"gid": "1214228966572541", "name": "DocSmith.md MSA", "cap": 24},
    {"gid": "1214228966572551", "name": "Savannah Camellia Fest 2027"},
    {"gid": "1214755322546416", "name": "Project Twilight"},
    {"gid": "1214228966572578", "name": "Claude: Discovery and Engineering"},
    {"gid": "1214228966572573", "name": "Autotask Reporting"},
    {"gid": "1214228966572568", "name": "Brain Dump"},
    {"gid": "1214228966572563", "name": "Internal IIT Backlog"},
    {"gid": "1216154609521581", "name": "NuNu"},
    {"gid": "1216640931651593", "name": "Ross Wood Website Redesign"},   # archived; no further hours budgeted
    {"gid": "1216208009045309", "name": "Marsh and Main"},
    {"gid": "1217239377209835", "name": "Sales"},
    {"gid": "1217194342869306", "name": "St. Patrick's Day"},
    {"gid": "1219066223453162", "name": "The Recreational Group: Thatch", "kind": "Hourly"},
    {"gid": "1219254406444525", "name": "Slimothy the Slug", "kind": "Hourly"},
    {"gid": "1219099033687412", "name": "Transformed Testimony", "kind": "Estimate"},
    {"gid": "1220217758251082", "name": "CMD: POC"},
    {"gid": "1220217758251087", "name": "CMD: Features"},
]

# Budget groups: several projects that share ONE combined monthly capacity.
# Each member project still appears individually in every other tab; the group only
# adds a single combined bucket to the Monthly Capacity tab (summing its members'
# logged hours against `cap`). Members are referenced by project gid. A group's card is
# a normal grid card unless `"wide": True`, which stretches it across the whole row.
# `"carves"` (optional) lists CARVE_OUTS names whose logged hours also count against the
# group's cap on MSA Project Capacity; those carve-outs then get no card of their own.
# `"kind"` (optional) tags the card, as on PROJECTS.
GROUPS = [
    {"name": "CMD", "cap": 244, "gids": [
        "1214228966572536",   # CMD: Concierge Clinics
        "1214228966572531",   # CMD: Pathologic
        "1214228966572526",   # CMD: Products
        "1216154609521581",   # NuNu
        "1220217758251082",   # CMD: POC
        "1220217758251087",   # CMD: Features
    ]},
    {"name": "Support Tickets", "cap": 40, "kind": "Support", "gids": [
        "1214229029715234",   # Savannah Bee Company
    ], "carves": ["Support Tickets"]},   # + Support Tickets tasks on Internal IIT Backlog
]

# Carve-outs: a budget cut out of another board by task name. Each one takes the `source`
# project's tasks whose name contains `match` (case-insensitive) and adds a card to MSA Project
# Capacity whose capacity is those tasks' estimated hours (skipping EXCLUDE_SECTIONS) and whose
# usage is the time logged to them and their subtasks in the selected range. The source project
# still reports the same tasks everywhere else — a carve-out only adds the card. An optional
# "kind" tags the card, as on PROJECTS. A carve-out named in a GROUPS entry's "carves" rolls
# into that group's card instead of getting its own.
# An optional "budget" replaces the estimate with a fixed LIFETIME hour budget (not monthly): the
# card's capacity for a range is then `budget` less every hour ever logged before the range
# starts, so it counts down month by month. Such a carve-out reads its board's whole history.
CARVE_OUTS = [
    # "capacity": "due" — MSA Project Capacity sets this card's capacity to the estimated hours of
    # its open tasks due in the selected date range (the page's due-date rule). Every carve-out
    # of kind "Estimate" gets this automatically; its kind lists it under the "Estimate" section.
    # "total" is information only: the whole engagement's hours, shown as a tag on the card so
    # nobody reads the monthly capacity as the full budget.
    {"name": "Savannah Camellia Fest 2027", "source": "1214228966572551", "match": "",
     "kind": "Estimate", "capacity": "due", "total": 120},

    {"name": "Update Tuesday", "source": "1214228966572563", "match": "Update Tuesday",   # Internal IIT Backlog
     "billable": False, "kind": "Support"},
    {"name": "Support Tickets", "source": "1214228966572563", "match": "Support Tickets",   # Internal IIT Backlog
     "kind": "Support"},
    # An empty match claims the whole board: its budget is every open task's estimate. Such a
    # project leaves "Other projects" and shows only as this card.
    {"name": "The Recreational Group: Thatch", "source": "1219066223453162", "match": "",
     "kind": "Hourly"},
    {"name": "Slimothy the Slug", "source": "1219254406444525", "match": "",
     "kind": "Hourly"},
    {"name": "Transformed Testimony", "source": "1219099033687412", "match": "",
     "kind": "Estimate"},
    {"name": "St. Patrick's Day", "source": "1217194342869306", "match": "",
     "kind": "Estimate"},
]

# Projects whose logged time is unbillable (internal work); everything else is billable. A
# CARVE_OUTS budget drawn from one of these is the exception — time logged to its matching
# tasks and their subtasks stays billable, unless the carve-out sets "billable": False.
# Team Capacity · Logged splits each bar on this.
UNBILLABLE_GIDS = {
    "1214228966572563",   # Internal IIT Backlog
}

# Archived projects: dormant or internal work that shouldn't shape the headline numbers.
# They are still reported everywhere, just separately — MSA Project Capacity puts them under their own "Archived projects" section, below the
# active work, and they are left out of the summary stats above it. They ARE excluded from
# the aggregate estimated views (Team Capacity · Estimated and Bar Chart · Estimated), where
# a dormant project would distort per-person load and there is no section to put it in.
# Referenced by gid, so a rename can't silently un-archive one.
ARCHIVED_GIDS = {
    "1214228966572508",   # Firebird MSA
    "1214228966572503",   # Myrick Marine
    "1214228966572568",   # Brain Dump
    "1214755322546416",   # Project Twilight
    "1214228966572573",   # Autotask Reporting
    "1214228966572578",   # Claude: Discovery and Engineering
    "1216640931651593",   # Ross Wood Website Redesign
}
# The project list the aggregate estimated views (get_assignee_load) work over. Every other
# endpoint keeps all of PROJECTS and lets the UI split off the archived section.
EST_PROJECTS = [p for p in PROJECTS if p["gid"] not in ARCHIVED_GIDS]

# Projects left out of BOTH Team Capacity views (Estimated and Logged) — boards whose hours
# shouldn't count toward anyone's monthly load. Everything else (Bar Charts, Task List, Daily
# Log, cards) still reports them. Each entry is a project gid or a project name (matched
# case-insensitively, so a portfolio project works without looking its gid up); prefer the gid
# once known, so a rename can't silently bring the project back.
TEAM_CAPACITY_EXCLUDE = {
    "archive board",
}


def team_capacity_excluded(gid, name):
    """True if a project is left out of the Team Capacity views (TEAM_CAPACITY_EXCLUDE)."""
    return gid in TEAM_CAPACITY_EXCLUDE or (name or "").strip().lower() in TEAM_CAPACITY_EXCLUDE

# The project list also comes from this Asana portfolio, read on each load (and on Refresh), so
# a new project shows up without a code change. PROJECTS above then only needs entries that
# carry settings (cap, kind) or that aren't in the portfolio; a portfolio project with no entry
# gets the defaults (no budget). Projects Asana marks archived join ARCHIVED_GIDS automatically.
# None turns the sync off.
PORTFOLIO_GID = "1214229029715231"

EST_FIELD = "Estimated time"             # stored in minutes
STATUS_FIELD = "Status"                  # enum custom field shown as a task's status; boards without it fall back to the section
EXCLUDE_SECTIONS = {"completed"}         # statuses / status columns excluded from hour totals (case-insensitive)
DEFAULT_START = "2026-06-01"             # default date range (inclusive) for the "Hours logged" view
DEFAULT_END = "2026-06-30"               #   entries with start <= entered_on <= end are counted
# A load asks Asana only for open tasks plus those completed or modified within this many days
# before the selected range starts (see fetch_tasks). Old finished work is never read unless an
# older range asks for it. The slack covers time logged to a SUBTASK of an already-finished
# task: that bumps the subtask's modified_at but not always the parent's.
HISTORY_SLACK_DAYS = 30
BUDGET_HISTORY = "2000-01-01"            # tree cutoff for a lifetime-budget carve-out: everything
ASSIGNEE_HOURS_CAP = 128                 # estimated hours each assignee is expected to fill (all projects)
# Team Capacity chart shows only these people (sorted by remaining), with Unassigned pinned far right.
TEAM_MEMBERS = ["Miranda Osborn", "Linh Trinh", "Julia Reeves", "Grant Roach"]

# MSA Project Capacity's "Not this month" planning: cards dragged out of a month's capacity are
# shared live through Firestore (doc capacity/{YYYY-MM}). This web config is public by design;
# access is enforced by the Firestore rules, which only admit signed-in Google accounts on
# PLANNING_DOMAINS. Both deploy paths inject these into the page.
FIREBASE_CONFIG = {
    "apiKey": "AIzaSyBkzlPD3VdRN6t3cUbAy2XiPUeu--MiImc",
    "authDomain": "calm-seeker-473214-q2.firebaseapp.com",
    "projectId": "calm-seeker-473214-q2",
    "storageBucket": "calm-seeker-473214-q2.firebasestorage.app",
    "messagingSenderId": "681192461133",
    "appId": "1:681192461133:web:065b6403c9eb29ee3c9d04",
}
PLANNING_DOMAINS = ["inventureit.com", "complete.md"]   # keep the Firestore rules in step
PORT = 8765
API = "https://app.asana.com/api/1.0"
PROJECT_NAMES = {p["gid"]: p["name"] for p in PROJECTS}
PROJECT_CAPS = {p["gid"]: p.get("cap") for p in PROJECTS}   # monthly hour capacity, or None
PROJECT_KINDS = {p["gid"]: p.get("kind") for p in PROJECTS}  # classification, or None

# The configured lists, kept so each portfolio sync rebuilds from them (a project dropped from
# the portfolio, or un-archived, doesn't linger). The live lists above are updated in place —
# every reader holds the same objects.
_CONFIG_PROJECTS = [dict(p) for p in PROJECTS]
_CONFIG_ARCHIVED = set(ARCHIVED_GIDS)
_PORTFOLIO_LOCK = threading.Lock()
_PORTFOLIO_SYNCED = [False]
_PORTFOLIO_AT = [0.0]
# Gids of the projects actually in PORTFOLIO_GID (archived ones included), from the last good
# read; None until one succeeds. Project Cards lists only these (summary rows carry
# `in_portfolio`); None means unknown, and then every project shows rather than none.
_PORTFOLIO_MEMBERS = [None]


def sync_portfolio(refresh=False):
    """Fold PORTFOLIO_GID's projects into PROJECTS (once per session, and again on Refresh).

    Configured projects keep their order, name and settings; portfolio projects not configured
    are appended in portfolio order. Archived-in-Asana projects are added to ARCHIVED_GIDS.
    One paginated Asana read. A failure keeps whatever list is current and is reported once.
    """
    if not PORTFOLIO_GID:
        return
    with _PORTFOLIO_LOCK:
        # A Refresh fires the estimated and logged loads together; one read serves both.
        if _PORTFOLIO_SYNCED[0] and (not refresh or time.time() - _PORTFOLIO_AT[0] < REFRESH_SHARE_WINDOW):
            return
        try:
            items = api_pages(f"/portfolios/{PORTFOLIO_GID}/items"
                              f"?opt_fields=name,archived,resource_type&limit=100")
        except urllib.error.HTTPError as e:
            print(f"WARNING: could not read portfolio {PORTFOLIO_GID} (Asana {e.code}) — "
                  f"using the configured project list.")
            _PORTFOLIO_SYNCED[0] = True
            return
        configured = {p["gid"]: p for p in _CONFIG_PROJECTS}
        merged = [dict(p) for p in _CONFIG_PROJECTS]
        archived = set(_CONFIG_ARCHIVED)
        added, members = [], set()
        for it in items:
            if it.get("resource_type") != "project" or not it.get("gid"):
                continue   # a nested portfolio isn't a project
            members.add(it["gid"])
            if it.get("archived"):
                archived.add(it["gid"])
            if it["gid"] not in configured:
                merged.append({"gid": it["gid"], "name": it.get("name") or it["gid"]})
                added.append(it.get("name") or it["gid"])
        PROJECTS[:] = merged
        _PORTFOLIO_MEMBERS[0] = members
        ARCHIVED_GIDS.clear()
        ARCHIVED_GIDS.update(archived)
        EST_PROJECTS[:] = [p for p in PROJECTS if p["gid"] not in ARCHIVED_GIDS]
        for d, key in ((PROJECT_NAMES, "name"), (PROJECT_CAPS, "cap"), (PROJECT_KINDS, "kind")):
            d.clear()
            d.update({p["gid"]: p.get(key) for p in PROJECTS})
        if added and not _PORTFOLIO_SYNCED[0]:
            print(f"Portfolio: {len(added)} project(s) not in PROJECTS were added — "
                  + ", ".join(added[:8]) + (" …" if len(added) > 8 else ""))
        _PORTFOLIO_SYNCED[0] = True
        _PORTFOLIO_AT[0] = time.time()

# In-memory cache so navigating between pages never re-hits the Asana API.
# Data is fetched once and reused until the user explicitly clicks Refresh.
# The "hours logged" caches are keyed by month: {month: ...}.
CACHE = {"summaries": None, "detail": {}, "logged_summaries": {}, "logged_detail": {}, "me": None,
         "carve_outs": {},   # {"start:end": [...]}
         "notes": {},        # {time entry gid: description}, filled only by carve-out pages
         # Raw Asana reads, shared by both halves of the app so nothing is fetched twice:
         #   tree    = {project gid: {tasks, subs, at}}   entries = {task gid: {rows, at}}
         "tree": {}, "entries": {}}
CACHE_LOCK = threading.Lock()


def get_token():
    tok = os.environ.get("ASANA_PAT")
    if tok:
        return tok.strip()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            val, _ = winreg.QueryValueEx(k, "ASANA_PAT")
            if val:
                return val.strip()
    except (ImportError, FileNotFoundError, OSError):
        pass
    return None   # fine: the page's sign-in posts the user's token to /api/token


TOKEN = get_token()


def set_token(tok):
    """Switch the token every Asana call uses — the page's sign-in posts the signed-in user's
    (from Firestore) to /api/token. A different token drops the computed caches; the raw task
    trees and time entries are workspace data and are kept."""
    global TOKEN
    with CACHE_LOCK:
        if tok == TOKEN:
            return
        TOKEN = tok
        CACHE.update({"summaries": None, "detail": {}, "logged_summaries": {}, "logged_detail": {},
                      "me": None, "carve_outs": {}})

# Two long-lived, bounded thread pools shared across all requests.
#  - LEAF_POOL runs the many small API calls (subtasks, time entries). The binding limit is
#    Asana's per-token rate limit, not connections, and a load is hundreds of small reads, so
#    it is sized wide; api_get halves it on the first 429 rather than crawling by default.
#  - PROJECT_POOL drives whole projects concurrently; its workers only ever block
#    waiting on LEAF_POOL futures, so the two pools can't deadlock each other.
LEAF_POOL = ThreadPoolExecutor(max_workers=24)
PROJECT_POOL = ThreadPoolExecutor(max_workers=8)
# Test
# ---- HTTP layer: every Asana call goes through here ----
#
# Startup makes hundreds of small GETs to one host, so the per-call TLS handshake — not the
# response body — used to dominate the wall clock. One connection per worker thread, kept
# alive and reused, removes that round trip; the pools above are long-lived, so this is in
# effect a connection pool sized to them. gzip cuts the task-list payloads several-fold.
_LOCAL = threading.local()
_ASANA_HOST = urllib.parse.urlsplit(API).netloc


# The real ceiling is Asana's per-token rate limit (1500 requests/minute on paid plans, 150 on
# free), not connection count — so pace every call through a token bucket. A whole load is now a
# few hundred calls, well inside one minute's allowance, so the bucket holds a BURST that lets a
# load go out as fast as the pools allow, refilling at RATE. BURST + 60 × RATE = 1500, so even
# a burst followed by a full minute at the steady rate stays inside any rolling minute. A 429
# halves the rate and drops the burst to it, so a free-tier token settles instead of thrashing.
_RATE = [20.0]                    # steady requests/second (1200/min)
_BURST = [300.0]                  # bucket size: calls that can go out back to back
_BUCKET = [300.0, time.time()]    # [tokens, last refill] — starts full
_BUCKET_LOCK = threading.Lock()


def _take_token():
    while True:
        with _BUCKET_LOCK:
            now = time.time()
            rate = _RATE[0]
            _BUCKET[0] = min(_BURST[0], _BUCKET[0] + (now - _BUCKET[1]) * rate)
            _BUCKET[1] = now
            if _BUCKET[0] >= 1:
                _BUCKET[0] -= 1
                return
            wait = (1 - _BUCKET[0]) / rate
        time.sleep(wait)


def _rate_back_off():
    with _BUCKET_LOCK:
        if _RATE[0] > 2:
            _RATE[0] = max(2.0, _RATE[0] / 2)
            _BURST[0] = _RATE[0]                       # no more bursts this session
            _BUCKET[0] = min(_BUCKET[0], _BURST[0])
            print(f"WARNING: Asana rate-limited this token (429) — pacing reduced to "
                  f"{_RATE[0]:.0f} requests/sec.")


def _drop_conn():
    c = getattr(_LOCAL, "conn", None)
    if c is not None:
        try:
            c.close()
        except OSError:
            pass
    _LOCAL.conn = None


# Every Asana round trip is counted by kind, so the console can report what a load actually
# cost ("/api/projects  71 Asana calls") instead of leaving it a mystery.
REQ_COUNTS = {}
REQ_LOCK = threading.Lock()


def _count(target):
    kind = ("batch" if "batch_requests" in target else
            "project-entries" if "attributable_to=" in target else
            "entries" if "time_tracking_entries" in target else
            "subtasks" if "/subtasks" in target else
            "tasks" if "/tasks?" in target else "other")
    with REQ_LOCK:
        REQ_COUNTS[kind] = REQ_COUNTS.get(kind, 0) + 1


def req_snapshot():
    with REQ_LOCK:
        return dict(REQ_COUNTS)


def api_get(path_or_url, tries=4):
    """GET one Asana URL (path or absolute) and return its decoded JSON body."""
    return _api_call("GET", path_or_url, None, tries)


def api_post(path, body, tries=4):
    """POST a JSON body to one Asana path and return its decoded JSON response."""
    return _api_call("POST", path, json.dumps(body).encode(), tries)


def _api_call(method, path_or_url, payload, tries=4, token=None):
    """One Asana request over the thread's keep-alive connection.

    Retries a rate limit (429), a 5xx, and a connection the server closed between calls —
    an idle keep-alive connection can go away at any time, which is not an error worth
    surfacing. Anything else raises urllib.error.HTTPError, so the request handler's existing
    502 path still reports it unchanged.
    """
    url = path_or_url if path_or_url.startswith("http") else API + path_or_url
    parts = urllib.parse.urlsplit(url)
    target = parts.path + (("?" + parts.query) if parts.query else "")
    headers = {"Authorization": f"Bearer {token or TOKEN}", "Accept": "application/json",
               "Accept-Encoding": "gzip"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    _count(target)
    for attempt in range(tries):
        last = attempt == tries - 1
        _take_token()
        try:
            conn = getattr(_LOCAL, "conn", None)
            if conn is None:
                conn = _LOCAL.conn = http.client.HTTPSConnection(_ASANA_HOST, timeout=60)
            conn.request(method, target, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()          # drain in full, or the connection can't be reused
        except (http.client.HTTPException, OSError):
            _drop_conn()               # stale or broken: reconnect and try again
            if last:
                raise
            time.sleep(0.3 * (attempt + 1))
            continue
        if resp.status == 429 or resp.status >= 500:
            if resp.status == 429:
                _rate_back_off()
            if (resp.getheader("Connection") or "").lower() == "close":
                _drop_conn()
            if last:
                raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, None)
            time.sleep(float(resp.getheader("Retry-After") or (attempt + 1)))
            continue
        if resp.status >= 400:
            raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, None)
        if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw)


def api_pages(path):
    """GET a paginated Asana collection, following next_page. Returns the concatenated data."""
    out, url = [], path
    while url:
        page = api_get(url)
        out.extend(page.get("data", []))
        nxt = page.get("next_page")
        url = nxt["uri"] if nxt and nxt.get("uri") else None
    return out


# Asana's /batch_requests runs up to 10 reads in one HTTP request. Startup is dominated by
# hundreds of tiny per-task reads (time entries, subtasks), so batching them cuts the round
# trips — the thing that actually costs seconds — by ~10x.
BATCH_MAX = 10
# Asana accepts two shapes for a batch action: the query string inline in relative_path, or the
# path bare with `options` alongside. Workspaces differ in what they accept, so try the inline
# form, fall back to the structured form, and only then give up on batching for this process —
# escalating once, not once per chunk, so a rejection can't cost hundreds of wasted POSTs.
BATCH_MODES = ["path", "options", "off"]
# This workspace has no /batch_requests (Asana answers 404), so batching starts switched off:
# the probe only ever cost a wasted request and a red console error per load. Set True to try
# it again (e.g. after a plan change) — a 404 still switches it off for the session.
BATCH_ENABLED = False
_BATCH_MODE = [0 if BATCH_ENABLED else len(BATCH_MODES) - 1]


def _batch_action(path, mode):
    if mode == "path":
        return {"method": "get", "relative_path": path}
    base, _, qs = path.partition("?")
    q = urllib.parse.parse_qs(qs)
    options = {}
    if q.get("opt_fields"):
        options["fields"] = q["opt_fields"][0].split(",")
    if q.get("limit"):
        options["limit"] = int(q["limit"][0])
    return {"method": "get", "relative_path": base, "options": options}


def _batch_off(why):
    """Say once, loudly, that batching isn't working. The load still completes — every read
    falls back to its own request — but at ~10x the requests, i.e. a slow start."""
    if _BATCH_MODE[0] == len(BATCH_MODES) - 1:
        return
    _BATCH_MODE[0] = len(BATCH_MODES) - 1
    print(f"WARNING: Asana /batch_requests unavailable ({why}) — falling back to one request "
          f"per read, so this load will be slow. Data is unaffected.")


def _batch_try(paths, mode):
    """(results, problem) for one batch attempt. results is None when this shape didn't work."""
    actions = [_batch_action(p, mode) for p in paths]
    try:
        results = api_post("/batch_requests", {"data": {"actions": actions}}).get("data")
    except urllib.error.HTTPError as e:
        # Some accounts have no /batch_requests endpoint at all (404) or can't reach it (403).
        # No action shape can fix that, so stop trying immediately.
        if e.code in (403, 404):
            _batch_off(f"Asana {e.code} on /batch_requests")
        return None, f"Asana {e.code}"
    except (http.client.HTTPException, OSError, json.JSONDecodeError) as e:
        return None, e
    if not isinstance(results, list) or len(results) != len(paths):
        return None, "unexpected /batch_requests response"
    # Every action failing points at the request shape — but only if there were several. A
    # small batch can fail outright for ordinary reasons (a deleted task), and that must not
    # be read as "batching is broken"; those paths just fall back individually below.
    if len(paths) >= 3 and all(not r or r.get("status_code") != 200 for r in results):
        first = results[0] or {}
        errs = (first.get("body") or {}).get("errors") or [{}]
        return None, errs[0].get("message") or f"status {first.get('status_code')}"
    return results, None


def _batch_chunk(paths):
    """One /batch_requests call covering up to BATCH_MAX paths -> {path: data list}.

    Any batch Asana rejects, any action that failed, and any first page that says there is more
    falls back to a plain GET. Batching is an optimization only: it can cost requests, never data.
    """
    results = None
    while True:
        mode_i = _BATCH_MODE[0]
        mode = BATCH_MODES[mode_i]
        if mode == "off":
            break
        results, problem = _batch_try(paths, mode)
        if results is not None:
            break
        if _BATCH_MODE[0] != mode_i:
            break               # _batch_try already gave up for good (e.g. a 404 endpoint)
        # Every action failed: this shape isn't supported here. Try the next one, then stop.
        if BATCH_MODES[mode_i + 1] == "off":
            _batch_off(problem)
            break
        print(f'Asana batch shape "{mode}" rejected ({problem}) — trying the next shape.')
        _BATCH_MODE[0] = mode_i + 1
    if results is None:
        return {p: api_pages(p) for p in paths}
    out = {}
    for path, res in zip(paths, results):
        body = (res or {}).get("body") or {}
        # A per-action failure, or a first page that says there are more: fetch that one
        # directly rather than dropping rows. Batch actions return only their first page.
        if (res or {}).get("status_code") != 200 or "data" not in body or body.get("next_page"):
            out[path] = api_pages(path)
        else:
            out[path] = body["data"]
    return out


_BATCH_PROBED = [False]
_BATCH_PROBE_LOCK = threading.Lock()


def api_batch(paths):
    """GET many small collections, BATCH_MAX per HTTP request. Returns {path: data list}."""
    paths = list(paths)
    if not paths:
        return {}
    chunks = [paths[i:i + BATCH_MAX] for i in range(0, len(paths), BATCH_MAX)]
    out = {}
    # Send the very first chunk on its own and wait for it. If this account has no
    # /batch_requests endpoint, that costs exactly one wasted request to find out, instead of a
    # whole parallel wave of them discovering it at the same time.
    if not _BATCH_PROBED[0]:
        with _BATCH_PROBE_LOCK:
            if not _BATCH_PROBED[0]:
                out.update(_batch_chunk(chunks[0]))
                _BATCH_PROBED[0] = True
                chunks = chunks[1:]
    for part in LEAF_POOL.map(_batch_chunk, chunks):
        out.update(part)
    return out


# One field set for both halves of the app. `num_subtasks` lets fetch_tree skip the subtask
# call for a leaf task (most tasks are leaves), and `completed_at` is what the logged-hours
# path needs — asking for it here means that path no longer re-fetches the same lists.
# `modified_at` gates the time-entry reads: logging time always bumps the item's own modified_at,
# so an item untouched since a range started has no entries in that range (see is_touched).
TASK_FIELDS = ("name,assignee.name,completed,completed_at,modified_at,due_on,actual_time_minutes,num_subtasks,"
               "custom_fields.name,custom_fields.number_value,custom_fields.display_value,"
               "memberships.section.name,memberships.project.gid")
# A subtask carries its own memberships, so it gets its own status column when it has been
# added to the project — never inherit the parent's section for it.
SUBTASK_FIELDS = ("name,assignee.name,completed,completed_at,modified_at,due_on,actual_time_minutes,"
                  "custom_fields.name,custom_fields.number_value,custom_fields.display_value,"
                  "memberships.section.name,memberships.project.gid")
# The task-list read asks for each task's subtasks nested inside it, so a project's whole tree
# comes back in its task-list pages instead of one extra call per task that has subtasks.
TREE_FIELDS = TASK_FIELDS + "," + ",".join("subtasks." + f for f in SUBTASK_FIELDS.split(","))


def tree_since(start):
    """The task-list cutoff for a range starting `start`: HISTORY_SLACK_DAYS before it."""
    return (date.fromisoformat(start) - timedelta(days=HISTORY_SLACK_DAYS)).isoformat()


def default_since():
    """The cutoff for the page's default range (this month) — what the estimated side loads with."""
    return tree_since(date.today().replace(day=1).isoformat())


def touched_cutoff(start):
    """Items whose modified_at is before this can't have time entries dated in a range starting
    `start`: logging time bumps the item's own modified_at (verified on live data). Whether
    deleting or re-dating an entry does is NOT verified — deleting / editing an entry dated in the
    range is still caught (creating it touched the item), but re-dating an older entry INTO the
    range relies on it. A day of slack covers modified_at being UTC while entered_on is the
    logger's local date."""
    return (date.fromisoformat(start) - timedelta(days=1)).isoformat()


def is_touched(item, cutoff):
    return (item.get("modified_at") or "9999") >= cutoff   # unknown -> read it, to be safe


def fetch_tasks(gid, since):
    """A project's tasks that are open, or completed / modified on or after `since` (YYYY-MM-DD).

    Two filtered reads instead of the whole history: most of a board is long-finished work that
    no view needs. completed_since keeps every open task (the estimated side) and recent
    completions; modified_since adds older finished tasks that were touched since — e.g. time
    logged after the task was checked off, which bumps modified_at. Run side by side.

    Each task carries its subtasks nested (TREE_FIELDS), so fetch_tree needs no per-parent
    subtask call; verified identical to /tasks/{gid}/subtasks on live data."""
    q = f"opt_fields={TREE_FIELDS}&limit=100"
    ts = f"{since}T00:00:00Z"
    touched = LEAF_POOL.submit(api_pages, f"/tasks?project={gid}&modified_since={ts}&{q}")
    tasks = api_pages(f"/projects/{gid}/tasks?completed_since={ts}&{q}")
    have = {t["gid"] for t in tasks}
    return tasks + [t for t in touched.result() if t["gid"] not in have]


def subtasks_path(task_gid):
    return f"/tasks/{task_gid}/subtasks?opt_fields={SUBTASK_FIELDS}&limit=100"


def entries_path(task_gid):
    fields = "duration_minutes,entered_on,created_by.name"
    return f"/tasks/{task_gid}/time_tracking_entries?opt_fields={fields}&limit=100"


# A cold load reads time entries one task at a time — hundreds of calls. Asana can also list a
# whole project's entries (/time_tracking_entries?attributable_to=…, 100 per page), so when a
# project has at least PROJECT_ENTRIES_MIN tasks to read, read the project instead. It's only a
# shortcut: a task's rows are kept only if they add up to exactly its actual_time_minutes (the
# same invariant the entry cache trusts); any task that doesn't — time attributed to another
# project, a subtask outside the project — is read on its own as before. So it can cost calls
# but never lose rows. If the endpoint isn't available it's switched off for the session.
PROJECT_ENTRIES_MIN = 8
_PROJECT_ENTRIES_OK = [True]


def project_entries_path(project_gid):
    fields = "duration_minutes,entered_on,created_by.name,task"
    return (f"/time_tracking_entries?attributable_to={project_gid}"
            f"&opt_fields={fields}&limit=100")


def project_entries(project_gid, minutes_by_gid):
    """{task gid: rows} for the tasks in minutes_by_gid whose rows in the project-wide entry
    list add up to their tracked minutes. Tasks it can't vouch for are simply left out."""
    if not _PROJECT_ENTRIES_OK[0]:
        return {}
    try:
        rows = api_pages(project_entries_path(project_gid))
    except urllib.error.HTTPError as e:
        if e.code in (400, 402, 403, 404) and _PROJECT_ENTRIES_OK[0]:
            _PROJECT_ENTRIES_OK[0] = False
            print(f"NOTE: project-wide time-entry reads unavailable (Asana {e.code}) — reading "
                  f"entries task by task. Data is unaffected.")
        return {}
    by_task, seen = {}, set()
    for r in rows:
        g = (r.pop("task", None) or {}).get("gid")
        if not g or g not in minutes_by_gid or (r.get("gid") and r["gid"] in seen):
            continue
        if r.get("gid"):
            seen.add(r["gid"])
        by_task.setdefault(g, []).append(r)
    return {g: rs for g, rs in by_task.items()
            if sum(x.get("duration_minutes") or 0 for x in rs) == minutes_by_gid[g]}


# A refresh landing within this many seconds of the last one reuses the fetched tree. The
# dashboard refreshes estimated and logged hours as two concurrent requests, and they must not
# pull the same project twice; a real refresh minutes later still re-reads Asana.
REFRESH_SHARE_WINDOW = 30
_TREE_LOCKS = {}


def _tree_lock(gid):
    with CACHE_LOCK:
        lk = _TREE_LOCKS.get(gid)
        if lk is None:
            lk = _TREE_LOCKS[gid] = threading.Lock()
        return lk


def fetch_tree(gid, refresh=False, since=None):
    """A project's tasks (see fetch_tasks) and their subtasks, fetched once and shared by both
    halves of the app.

    `since` is the history the caller needs (tree_since of its range start). None = any cached
    tree will do — the estimated side only needs open tasks — fetching with default_since() if
    nothing is cached. A cached tree serves any caller needing no deeper history; an older range
    fetches a deeper one, reusing the subtask lists already read for parents it knows.

    The estimated and logged-hours paths need the same two lists; they used to fetch them
    separately, so every project's tasks were pulled twice and every parent's subtasks twice.
    Returns {"tasks": [...], "subs": {parent_gid: [...]}, "at": <fetch time>}.

    Single-flighted per project: the two concurrent startup requests share one fetch instead
    of racing to make the same calls. The per-gid lock is held across the network work, which
    is the point — the second caller waits for the first's result — and it never holds
    CACHE_LOCK or a PROJECT_POOL slot while doing so.
    """
    def usable():
        with CACHE_LOCK:
            e = CACHE["tree"].get(gid)
        if e and (since is None or e["since"] <= since) \
                and (not refresh or time.time() - e["at"] < REFRESH_SHARE_WINDOW):
            return e
        return None

    hit = usable()
    if hit:
        return hit
    with _tree_lock(gid):
        hit = usable()          # another thread may have fetched it while we waited
        if hit:
            return hit
        want = since or default_since()
        with CACHE_LOCK:
            prev = None if refresh else CACHE["tree"].get(gid)
        known = prev["subs"] if prev else {}
        tasks = fetch_tasks(gid, want)
        # Subtasks arrive nested in each task (TREE_FIELDS). A nested list shorter than the
        # task's num_subtasks (or missing) falls back to the per-parent read, so it can cost a
        # call but never drop a subtask.
        subs, need = {}, []
        for t in tasks:
            nested = t.pop("subtasks", None)
            n = t.get("num_subtasks") or 0
            if not n:
                continue
            if nested is not None and len(nested) >= n:
                subs[t["gid"]] = nested
            elif t["gid"] in known:
                subs[t["gid"]] = known[t["gid"]]
            else:
                need.append(t["gid"])
        by_path = api_batch(subtasks_path(g) for g in need)
        subs.update({g: by_path[subtasks_path(g)] for g in need})
        entry = {"tasks": tasks, "subs": subs, "at": time.time(), "since": want}
        with CACHE_LOCK:
            CACHE["tree"][gid] = entry
        return entry


def get_me(refresh=False):
    """The Asana display name that owns the PAT, so the UI can default a filter to "you".

    One tiny call, cached for the life of the process — the token can't change under us.
    """
    if not refresh:
        with CACHE_LOCK:
            cached = CACHE["me"]
        if cached is not None:
            return cached
    data = api_get("/users/me?opt_fields=name").get("data") or {}
    me = {"name": data.get("name") or ""}
    with CACHE_LOCK:
        CACHE["me"] = me
    return me


def task_minutes(t):
    for cf in t.get("custom_fields", []):
        if cf.get("name") == EST_FIELD and cf.get("number_value") is not None:
            return cf["number_value"]
    return 0


def actual_minutes(t):
    """Total tracked time on a task/subtask, in minutes."""
    return t.get("actual_time_minutes") or 0


def section_name(t, gid):
    """The task's section (status column) within project `gid`, or ''."""
    fallback = ""
    for m in t.get("memberships", []):
        sec = (m.get("section") or {}).get("name")
        if not sec:
            continue
        if (m.get("project") or {}).get("gid") == gid:
            return sec
        fallback = fallback or sec
    return fallback


def status_name(t, gid):
    """The task's status: its STATUS_FIELD custom-field value ('' when unset). A board that
    doesn't have the field at all falls back to the task's section."""
    for cf in t.get("custom_fields", []):
        if cf.get("name") == STATUS_FIELD:
            return (cf.get("display_value") or "").strip()
    return section_name(t, gid)


def is_excluded(t, gid):
    """True if the task's status, or its status column, is excluded (e.g. Completed)."""
    return (section_name(t, gid).strip().lower() in EXCLUDE_SECTIONS
            or status_name(t, gid).strip().lower() in EXCLUDE_SECTIONS)


def build_task(t, gid, children):
    """Shape one task plus its (incomplete) subtasks for the drill-down list.

    `children` comes from the shared project tree, so this makes no API calls of its own.

    A completed subtask (checked off or parked in an excluded column) that carried no
    estimate of its own was work covered by the parent's estimate, so it stays on the
    list — flagged `done` so it renders greyed out — and its logged hours burn the parent
    down, exactly like an unestimated live subtask does via sub_burn(). A separately
    estimated subtask is its own closed budget: once it's done, both of its halves drop
    out entirely and it isn't listed.
    """
    parent_min = task_minutes(t)
    subs, sub_min = [], 0
    for s in children:
        m = task_minutes(s)
        done = bool(s.get("completed")) or is_excluded(s, gid)
        if done and m:
            continue
        if not done:
            sub_min += m
        subs.append({
            "gid": s["gid"],
            "name": s.get("name", "(untitled)"),
            "assignee": (s.get("assignee") or {}).get("name") or "Unassigned",
            "hours": round(m / 60, 2),
            "actual": round(actual_minutes(s) / 60, 2),
            # the subtask's OWN status column; '' when it isn't a member of the project
            "section": status_name(s, gid),
            "due": s.get("due_on") or "",     # YYYY-MM-DD, '' when unset
            "done": done,
        })
    return {
        "gid": t["gid"],
        "name": t.get("name", "(untitled)"),
        "assignee": (t.get("assignee") or {}).get("name") or "Unassigned",
        "hours": round(parent_min / 60, 2),   # parent's own estimate (attributed to parent assignee)
        "actual": round(actual_minutes(t) / 60, 2),   # parent's own tracked time
        "section": status_name(t, gid),
        "due": t.get("due_on") or "",         # YYYY-MM-DD, '' when unset
        "subtasks": subs,                     # each subtask attributed to its own assignee
    }


def project_detail(gid, refresh=False):
    tree = fetch_tree(gid, refresh=refresh)
    # Drop checked-off tasks and anything in an excluded (e.g. Completed) section.
    tasks = [t for t in tree["tasks"] if not t.get("completed") and not is_excluded(t, gid)]
    # Pure shaping now — the tree already holds every subtask, so this makes no API calls.
    detailed = [build_task(t, gid, tree["subs"].get(t["gid"], [])) for t in tasks]

    # Attribute each task's own hours to its assignee, and each subtask's hours to
    # the subtask's assignee (not the parent owner). Estimated and actual time are
    # attributed the same way so remaining = estimated - actual lines up per person.
    # counts = work items per assignee.
    totals, actuals, counts = {}, {}, {}
    for d in detailed:
        totals[d["assignee"]] = totals.get(d["assignee"], 0) + d["hours"]
        actuals[d["assignee"]] = actuals.get(d["assignee"], 0) + d["actual"]
        counts[d["assignee"]] = counts.get(d["assignee"], 0) + 1
        for s in d["subtasks"]:
            totals[s["assignee"]] = totals.get(s["assignee"], 0) + s["hours"]
            actuals[s["assignee"]] = actuals.get(s["assignee"], 0) + s["actual"]
            counts[s["assignee"]] = counts.get(s["assignee"], 0) + 1
    ordered = sorted(totals, key=lambda n: totals[n], reverse=True)
    return {
        "gid": gid,
        "name": PROJECT_NAMES.get(gid, gid),
        "labels": ordered,
        "hours": [round(totals[n], 2) for n in ordered],
        "actual_hours": [round(actuals[n], 2) for n in ordered],
        "counts": [counts[n] for n in ordered],
        "ntasks": len(detailed),
        "tasks": detailed,
        "updated": datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
    }


# ---- Cache layer: only hits Asana when refresh=True; otherwise serves cached data ----

def summary_from_detail(d):
    # in_portfolio: Project Cards shows only portfolio projects. True/False once the portfolio
    # has been read; None (no portfolio, or the read failed) tells the page to show everything.
    members = _PORTFOLIO_MEMBERS[0]
    return {
        "gid": d["gid"],
        "in_portfolio": None if members is None else d["gid"] in members,
        "name": d["name"],
        "ntasks": d["ntasks"],
        "hours": round(sum(d["hours"]), 2),
        "cap": PROJECT_CAPS.get(d["gid"]),
        "archived": d["gid"] in ARCHIVED_GIDS,
        "updated": d["updated"],
    }


def get_detail(gid, refresh=False):
    """Cached project detail. Hits Asana only when refresh or not yet cached."""
    if not refresh:
        with CACHE_LOCK:
            cached = CACHE["detail"].get(gid)
        if cached is not None:
            return cached
    data = project_detail(gid, refresh=refresh)
    with CACHE_LOCK:
        CACHE["detail"][gid] = data
        # Keep any cached dashboard summary in sync with this fresh detail.
        if CACHE["summaries"] is not None:
            CACHE["summaries"] = [
                summary_from_detail(data) if s["gid"] == gid else s
                for s in CACHE["summaries"]
            ]
    return data


def get_summaries(refresh=False):
    """Cached dashboard widgets. Builds from (cached) per-project detail."""
    if not refresh:
        with CACHE_LOCK:
            cached = CACHE["summaries"]
        if cached is not None:
            return cached
    sync_portfolio(refresh)
    # Build every project's detail concurrently instead of one-at-a-time.
    details = PROJECT_POOL.map(lambda p: get_detail(p["gid"], refresh=refresh), PROJECTS)
    out = [summary_from_detail(d) for d in details]
    with CACHE_LOCK:
        CACHE["summaries"] = out
    return out


def sub_burn(t, name):
    """Time logged on `name`'s subtasks of `t` that carry no estimate of their own.
    An unestimated subtask is work covered by the parent's estimate, so its logged
    hours burn the parent task down instead of showing as a negative remainder on
    the subtask's own row — completed ones very much included, since finished work
    is exactly what should come off the parent's remaining hours. Subtasks that were
    estimated separately stay their own bucket. Either way the rows still sum to
    (estimated − actual) for the person."""
    return sum(s["actual"] for s in t["subtasks"]
               if s["assignee"] == name and not s["hours"])


def assignee_project_tasks(d, name):
    """The task/subtask rows assigned to `name` within one project detail `d`,
    each with estimated / actual / remaining hours and status (section)."""
    rows = []
    for t in d["tasks"]:
        if t["assignee"] == name:
            rows.append({
                "gid": t["gid"], "name": t["name"], "type": "task", "status": t["section"],
                "estimated": t["hours"], "actual": t["actual"],
                "remaining": round(t["hours"] - t["actual"] - sub_burn(t, name), 2),
                "context": "", "done": False,   # completed parents never reach here
                "due": t.get("due", ""),
            })
        for s in t["subtasks"]:
            if s["assignee"] == name:
                rows.append({
                    "gid": s["gid"], "name": s["name"], "type": "subtask", "status": s["section"],
                    "estimated": s["hours"], "actual": s["actual"],
                    # zero when it has no estimate of its own AND the parent row above is
                    # this person's, i.e. its hours were burned down against that estimate
                    "remaining": 0.0 if (not s["hours"] and t["assignee"] == name)
                                 else round(s["hours"] - s["actual"], 2),
                    "done": s["done"],   # finished work, kept on the list but greyed out
                    # its own due date, else the parent's (the Team Capacity due-date filter)
                    "due": s.get("due") or t.get("due", ""),
                    # note the parent when this subtask lives under someone else's task
                    "context": "" if t["assignee"] == name else f'under "{t["name"]}" · {t["assignee"]}',
                })
    return rows


def carve_splits(d):
    """[(carve-out name, its tasks)] for the name-matched CARVE_OUTS on project detail `d`, using
    MSA Project Capacity's rule (carve_out_hits: a top-level task whose name contains `match`,
    subtasks included). A task claimed by one carve-out isn't claimed again; whole-board
    carve-outs (empty match) are the board itself and aren't split out."""
    out, taken = [], set()
    for c in CARVE_OUTS:
        if c["source"] != d["gid"] or not c["match"]:
            continue
        hits = [t for t in carve_out_hits(c, d) if id(t) not in taken]
        taken.update(id(t) for t in hits)
        if hits:
            out.append((c["name"], hits))
    return out


def breakdown_entry(label, e, a, tasks, board):
    # `project` is what Team Capacity shows (a carve-out's own name, or the board); `board` is
    # the Asana project it lives on, which per-project views (Bar Chart · Estimated) group by.
    return {"project": label, "board": board, "estimated": round(e, 2), "actual": round(a, 2),
            "remaining": round(e - a, 2), "tasks": tasks}


def get_assignee_load(refresh=False):
    """Remaining hours (estimated - actual) per assignee across ALL projects, vs. the cap.

    Estimated and actual are both attributed to each item's assignee, so the chart's
    `hours` is the work each person still has left to do. Reuses the cached per-project
    detail, so it adds no Asana calls when the projects are already loaded.
    """
    sync_portfolio()
    projects = [p for p in EST_PROJECTS if not team_capacity_excluded(p["gid"], p["name"])]
    details = list(PROJECT_POOL.map(lambda p: get_detail(p["gid"], refresh=refresh), projects))
    est, act, counts, breakdown = {}, {}, {}, {}
    for d in details:
        splits = carve_splits(d)
        claimed = {id(t) for _, ts in splits for t in ts}
        for name, e, a, cnt in zip(d["labels"], d["hours"], d["actual_hours"], d["counts"]):
            est[name] = est.get(name, 0) + e
            act[name] = act.get(name, 0) + a
            counts[name] = counts.get(name, 0) + cnt
            if not (e or a):
                continue
            # A carve-out (e.g. Support Tickets, Update Tuesday) is its own entry, apart from the
            # board it lives on — as on MSA Project Capacity. Its share is what its task rows add
            # up to; the board keeps the rest, so the person's totals are unchanged.
            rows = breakdown.setdefault(name, [])
            ce = ca = 0.0
            for label, ts in splits:
                trows = assignee_project_tasks({"tasks": ts}, name)
                if not trows:
                    continue
                te = sum(r["estimated"] for r in trows)
                ta = sum(r["actual"] for r in trows)
                ce += te
                ca += ta
                rows.append(breakdown_entry(label, te, ta, trows, d["name"]))
            rest = [t for t in d["tasks"] if id(t) not in claimed]
            if splits and not assignee_project_tasks({"tasks": rest}, name) and abs(e - ce) < 0.005 \
                    and abs(a - ca) < 0.005:
                continue   # everything this person has on the board sits in its carve-outs
            rows.append(breakdown_entry(d["name"], e - ce, a - ca,
                                        assignee_project_tasks({"tasks": rest}, name), d["name"]))
    # Only the named team members (sorted by remaining), with Unassigned pinned far right.
    ordered = sorted((n for n in TEAM_MEMBERS if n in est),
                     key=lambda n: est[n] - act[n], reverse=True)
    if "Unassigned" in est:
        ordered.append("Unassigned")
    return {
        "cap": ASSIGNEE_HOURS_CAP,
        "labels": ordered,
        "hours": [round(est[n] - act[n], 2) for n in ordered],   # remaining = estimated - actual
        "estimated": [round(est[n], 2) for n in ordered],
        "actual": [round(act[n], 2) for n in ordered],
        "counts": [counts[n] for n in ordered],
        "breakdown": {n: breakdown.get(n, []) for n in ordered},
        "updated": datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
    }


# ---- "Hours logged": actual time-tracking entries dated in a given month (YYYY-MM) ----

# The entry cache is the one thing worth keeping across restarts: it is the bulk of a load, and
# it self-invalidates on the tracked-minutes total (see entries_for_tasks). Kept next to the
# script, gitignored, and holding nothing secret — task gids, durations, dates, author names.
ENTRY_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".entries_cache.json")
ENTRY_CACHE_VERSION = 1
ENTRY_CACHE_MAX = 8000           # tasks; oldest fetches are dropped past this
ENTRY_RECHECK_DAYS = 14          # a cached task with an entry this recent is always re-read
_ENTRY_CACHE_DIRTY = [False]
_ENTRY_CACHE_IO = threading.Lock()


def load_entry_cache():
    """Warm CACHE["entries"] from disk. Any problem is ignored — it's only a cache."""
    try:
        with open(ENTRY_CACHE_PATH, "r", encoding="utf-8") as f:
            blob = json.load(f)
    except (OSError, ValueError):
        return 0
    if not isinstance(blob, dict) or blob.get("v") != ENTRY_CACHE_VERSION:
        return 0
    entries = blob.get("entries")
    if not isinstance(entries, dict):
        return 0
    with CACHE_LOCK:
        # `at` is deliberately not restored: a fresh process must not think it just fetched
        # these, or the REFRESH_SHARE_WINDOW would suppress a genuine Refresh.
        for gid, e in entries.items():
            if isinstance(e, dict) and isinstance(e.get("rows"), list):
                CACHE["entries"][gid] = {"rows": e["rows"], "minutes": e.get("minutes"), "at": 0}
        return len(CACHE["entries"])


def save_entry_cache():
    """Write the entry cache out if it changed. Best-effort: a failure just costs speed."""
    if not _ENTRY_CACHE_DIRTY[0]:
        return
    with _ENTRY_CACHE_IO:
        _ENTRY_CACHE_DIRTY[0] = False
        with CACHE_LOCK:
            items = sorted(CACHE["entries"].items(), key=lambda kv: -(kv[1].get("at") or 0))
            keep = {g: {"rows": e["rows"], "minutes": e.get("minutes")}
                    for g, e in items[:ENTRY_CACHE_MAX]}
        tmp = ENTRY_CACHE_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"v": ENTRY_CACHE_VERSION, "entries": keep}, f)
            os.replace(tmp, ENTRY_CACHE_PATH)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _has_recent(rows, cutoff):
    """True if any cached entry is dated on/after `cutoff` — i.e. still open to being edited."""
    return any((r.get("entered_on") or "") >= cutoff for r in rows)


def entries_for_tasks(minutes_by_gid, refresh=False, project=None):
    """Time entries for many tasks -> {task gid: rows}. Input is {task gid: tracked minutes}.

    This is the call that dominates a load — one request per task that has tracked time, and
    Asana's rate limit puts a hard floor under a few hundred of those. So entries are cached and
    only re-read when they can have changed:

    a task's `actual_time_minutes` IS the sum of its time entries, so an unchanged total means
    no entry was added or deleted. That invariant is what makes the cache safe to keep across a
    restart — any task whose total moved is always re-fetched, and Refresh re-reads everything
    regardless. Entries also don't depend on the selected date range, so changing the range only
    re-filters.

    The total does NOT move when an existing entry is *edited*, though, and its date is the
    field that gets edited — Asana's log-time dialog defaults to today, so time logged a day
    late is routinely corrected afterwards. A stale row would keep reporting the old day
    forever. So the total is only trusted for tasks whose entries are all older than
    ENTRY_RECHECK_DAYS; anything with a recent entry is re-read every load. That bounds the
    extra calls to the tasks actually being worked on.
    """
    out, missing, now = {}, [], time.time()
    cutoff = (date.today() - timedelta(days=ENTRY_RECHECK_DAYS)).isoformat()
    with CACHE_LOCK:
        for g, minutes in minutes_by_gid.items():
            e = CACHE["entries"].get(g)
            if not e:
                missing.append(g)
            elif now - e.get("at", 0) < REFRESH_SHARE_WINDOW:
                out[g] = e["rows"]      # just fetched; don't re-read for a concurrent request
            elif not refresh and e.get("minutes") == minutes and not _has_recent(e["rows"], cutoff):
                out[g] = e["rows"]      # total unchanged, nothing recent -> entries unchanged
            else:
                missing.append(g)
    if missing:
        # Many to read on one project (a cold load or Refresh): try the project-wide list first.
        found = (project_entries(project, {g: minutes_by_gid[g] for g in missing})
                 if project and len(missing) >= PROJECT_ENTRIES_MIN else {})
        rest = [g for g in missing if g not in found]
        by_path = api_batch(entries_path(g) for g in rest) if rest else {}
        fetched = time.time()
        with CACHE_LOCK:
            for g in missing:
                rows = found[g] if g in found else by_path[entries_path(g)]
                CACHE["entries"][g] = {"rows": rows, "minutes": minutes_by_gid[g], "at": fetched}
                out[g] = rows
        _ENTRY_CACHE_DIRTY[0] = True
    return out


def logged_detail(gid, start=DEFAULT_START, end=DEFAULT_END, refresh=False):
    """Per-person hours logged in [start, end] for one project (tasks + subtasks).

    Reads the shared project tree, so on a normal load the only calls this makes are the
    per-item time-entry lookups — the task and subtask lists come from the estimated side's
    fetch (or vice versa, whichever got there first).
    """
    tree = fetch_tree(gid, refresh=refresh, since=tree_since(start))
    tasks = tree["tasks"]
    touched = touched_cutoff(start)

    # Tasks/subtasks completed within the date range (by completed_at), deduped by gid.
    completed_dates = {}
    def note_completed(item):
        if item.get("completed") and item.get("completed_at"):
            day = item["completed_at"][:10]
            if start <= day <= end:
                completed_dates[item["gid"]] = day

    # Only query time entries for items that have logged time AND were modified since the range
    # began — an item untouched since then can't have entries in it (see is_touched).
    # Dedupe by task gid: a subtask added directly to the project would otherwise be
    # reached twice (project task list + parent's subtasks) and double-counted.
    # {gid: (name, tracked minutes)} — the minutes are what the entry cache validates against.
    cand_by_gid = {}
    for item in list(tasks) + [s for subs in tree["subs"].values() for s in subs]:
        note_completed(item)
        minutes = item.get("actual_time_minutes") or 0
        if minutes > 0 and is_touched(item, touched):
            cand_by_gid[item["gid"]] = (item.get("name", "(untitled)"), minutes)
    # Only tasks whose tracked total moved are read from Asana; the rest come from cache.
    by_gid = entries_for_tasks({g: m for g, (_, m) in cand_by_gid.items()}, refresh=refresh,
                               project=gid)
    # On an unbillable board, only a carve-out's tasks (and their subtasks) are billable —
    # unless that carve-out is itself marked "billable": False.
    carved = set()
    # {task/subtask gid: carve-out name} for every name-matched carve-out on this board, so an
    # entry can say which carve-out it belongs to (Team Capacity · Logged shows e.g. Support
    # Tickets as its own slice, apart from the rest of Internal IIT Backlog). A whole-board
    # carve-out (empty match) IS the board, so it isn't tagged.
    carve_of = {}
    for c in CARVE_OUTS:
        if c["source"] != gid:
            continue
        for t in carve_out_hits(c, tree):
            items = [t["gid"]] + [s["gid"] for s in tree["subs"].get(t["gid"], [])]
            if c.get("billable", True):
                carved.update(items)
            if c["match"]:
                for g in items:
                    carve_of.setdefault(g, c["name"])
    unbillable = gid in UNBILLABLE_GIDS

    # Collect entries, deduping by entry gid as a final guard against any double-pull.
    seen, entries = set(), []
    for tgid, (name, _minutes) in cand_by_gid.items():
        for e in by_gid.get(tgid, []):
            entered = e.get("entered_on") or ""
            if not entered or not (start <= entered <= end):
                continue
            egid = e.get("gid")
            if egid and egid in seen:
                continue
            if egid:
                seen.add(egid)
            entries.append({
                "tgid": tgid,   # the task/subtask the time was logged to (for its Asana link)
                "task": name,
                "by": (e.get("created_by") or {}).get("name") or "Unknown",
                "date": entered,
                # Every logged entry counts the same, regardless of Asana's billable flag.
                "minutes": e.get("duration_minutes") or 0,
                "billable": not unbillable or tgid in carved,
                "carve": carve_of.get(tgid),
            })

    # Per person: total minutes logged. All logged time counts toward project budgets.
    totals, counts = {}, {}
    for e in entries:
        totals[e["by"]] = totals.get(e["by"], 0) + e["minutes"]
        counts[e["by"]] = counts.get(e["by"], 0) + 1
    ordered = sorted(totals, key=lambda n: totals[n], reverse=True)
    entries.sort(key=lambda e: e["date"])
    return {
        "gid": gid,
        "name": PROJECT_NAMES.get(gid, gid),
        "start": start,
        "end": end,
        "labels": ordered,
        "hours": [round(totals[n] / 60, 2) for n in ordered],
        "counts": [counts[n] for n in ordered],
        "total_hours": round(sum(totals.values()) / 60, 2),
        "completed": len(completed_dates),
        "nentries": len(entries),
        "entries": [
            {"tgid": e["tgid"], "task": e["task"], "by": e["by"], "date": e["date"],
             "hours": round(e["minutes"] / 60, 2), "billable": e["billable"], "carve": e["carve"]}
            for e in entries
        ],
        "updated": datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
    }


def logged_summary_from_detail(d):
    return {
        "gid": d["gid"],
        "name": d["name"],
        "start": d["start"],
        "end": d["end"],
        "hours": d["total_hours"],
        "completed": d["completed"],
        "nentries": d["nentries"],
        "cap": PROJECT_CAPS.get(d["gid"]),
        "kind": PROJECT_KINDS.get(d["gid"]),
        "archived": d["gid"] in ARCHIVED_GIDS,
        "updated": d["updated"],
    }


def get_logged_detail(gid, refresh=False, start=DEFAULT_START, end=DEFAULT_END):
    """Cached per-project logged-hours detail for a date range. Cache key = 'start:end'."""
    key = f"{start}:{end}"
    if not refresh:
        with CACHE_LOCK:
            cached = CACHE["logged_detail"].get(key, {}).get(gid)
        if cached is not None:
            return cached
    data = logged_detail(gid, start, end, refresh=refresh)
    with CACHE_LOCK:
        CACHE["logged_detail"].setdefault(key, {})[gid] = data
        # Keep this range's cached summary in sync with the fresh detail.
        rsum = CACHE["logged_summaries"].get(key)
        if rsum is not None:
            CACHE["logged_summaries"][key] = [
                logged_summary_from_detail(data) if s["gid"] == gid else s
                for s in rsum
            ]
    return data


def get_logged_summaries(refresh=False, start=DEFAULT_START, end=DEFAULT_END):
    key = f"{start}:{end}"
    if not refresh:
        with CACHE_LOCK:
            cached = CACHE["logged_summaries"].get(key)
        if cached is not None:
            return cached
    sync_portfolio(refresh)
    # Build every project's logged-hours detail concurrently instead of one-at-a-time.
    details = PROJECT_POOL.map(lambda p: get_logged_detail(p["gid"], refresh=refresh, start=start, end=end), PROJECTS)
    out = [logged_summary_from_detail(d) for d in details]
    with CACHE_LOCK:
        CACHE["logged_summaries"][key] = out
    save_entry_cache()      # end of a full load: persist whatever it just read
    return out


def carve_out_hits(c, tree):
    """The source-project tasks a CARVE_OUTS entry claims: name contains `match`, any case."""
    needle = c["match"].lower()
    return [t for t in tree["tasks"] if needle in (t.get("name") or "").lower()]


def carve_out_summary(c, start, end, refresh=False):
    """One CARVE_OUTS budget for [start, end].

    Capacity = the estimates of every matching task still open OR worked on in the range (a
    task finished this month still brought its estimate into the month), less the time already
    logged to those same items before the range started. Usage = the hours logged in the range.

    Reads the shared project tree and entry cache, so straight after /api/logged it makes no
    Asana calls of its own.
    """
    gid = c["source"]
    budget = c.get("budget")   # a fixed lifetime budget needs every hour ever logged: whole history
    total = c.get("total")     # so does an engagement total (display only: its progress bar)
    tree = fetch_tree(gid, refresh=refresh,
                      since=BUDGET_HISTORY if budget is not None or total else tree_since(start))
    hits = carve_out_hits(c, tree)
    touched = touched_cutoff(start)
    done = lambda x: bool(x.get("completed")) or is_excluded(x, gid)
    subs_of = lambda t: tree["subs"].get(t["gid"], [])

    # Logged time counts whether or not the task has since been finished. A subtask's time is
    # credited to its parent's row, so the task table adds up to the card.
    owner = {}
    for t in hits:
        owner[t["gid"]] = t["gid"]
        for s in subs_of(t):
            owner[s["gid"]] = t["gid"]
    minutes = {i["gid"]: i.get("actual_time_minutes") or 0 for t in hits for i in [t] + subs_of(t)}
    # Entries are read only for items touched since the range began (is_touched); an untouched
    # item has nothing in or after the range, so ALL its time is "before the range" (below).
    read = {i["gid"] for t in hits for i in [t] + subs_of(t) if is_touched(i, touched)}
    by_gid = entries_for_tasks({g: m for g, m in minutes.items() if m > 0 and g in read},
                               refresh=refresh)
    # What each entry row names: the task, or "task › subtask" for time logged to a subtask.
    label = {}
    for t in hits:
        tname = t.get("name") or "(untitled)"
        label[t["gid"]] = tname
        for s in subs_of(t):
            label[s["gid"]] = f"{tname} › {s.get('name') or '(untitled)'}"

    seen, logged, nentries, task_min, people, rows_out = set(), 0, 0, {}, {}, []
    item_min = {}    # minutes logged in the range per task / subtask (not rolled up to the parent)
    worked = set()   # task/subtask gids with time logged in the range
    for item_gid, rows in by_gid.items():
        for e in rows:
            entered = e.get("entered_on") or ""
            if not entered or not (start <= entered <= end):
                continue
            egid = e.get("gid")
            if egid and egid in seen:
                continue
            if egid:
                seen.add(egid)
            m = e.get("duration_minutes") or 0
            by = (e.get("created_by") or {}).get("name") or "Unknown"
            worked.add(item_gid)
            logged += m
            nentries += 1
            task_min[owner[item_gid]] = task_min.get(owner[item_gid], 0) + m
            item_min[item_gid] = item_min.get(item_gid, 0) + m
            people[by] = people.get(by, 0) + m
            rows_out.append({"gid": egid, "tgid": item_gid, "date": entered, "by": by,
                             "task": label.get(item_gid, ""), "hours": round(m / 60, 2)})
    rows_out.sort(key=lambda r: (r["date"], r["by"]), reverse=True)

    # Which tasks bring their estimate into the range: open ones, plus any worked on in it. Such a
    # task brings ALL of its subtasks — finished ones too — so capacity matches Asana: estimate
    # minus everything logged before the range, leaving remaining = estimated − actual. (Dropping
    # a finished subtask's estimate and its time used to forgive any overrun on it, overstating
    # what's left.)
    task_est, covered, open_n = {}, set(), 0
    for t in hits:
        if done(t) and not any(i["gid"] in worked for i in [t] + subs_of(t)):
            continue
        open_n += not done(t)
        keep = [t] + subs_of(t)
        covered.update(i["gid"] for i in keep)
        task_est[t["gid"]] = sum(task_minutes(i) for i in keep) / 60
    est = sum(task_est.values())
    # Estimated hours due in the range — finished work included, since a task done this month
    # still belongs to this month's capacity. A task counts its own estimate when it is due in
    # range; a subtask counts its own when it (or, undated, its parent) is. The Estimate section
    # of MSA Project Capacity uses this as the card's capacity.
    in_range = lambda d: bool(d) and start <= d <= end
    due_min = 0
    # Every task and subtask with its (effective) due date, estimate, hours logged in the range and
    # whether it counts toward that capacity — the carve-out page's "Tasks by due date" table.
    due_rows = []

    def due_row(i, parent, due):
        m = task_minutes(i)
        due_rows.append({
            "gid": i["gid"], "name": i.get("name") or "(untitled)",
            "parent": (parent.get("name") or "(untitled)") if parent else "",
            "due": due or "", "inherited": bool(parent) and not i.get("due_on") and bool(due),
            "est": round(m / 60, 2), "logged": round(item_min.get(i["gid"], 0) / 60, 2),
            "done": done(i), "status": status_name(i, gid),
            "counted": in_range(due) and m > 0,
        })
        return m if in_range(due) else 0

    # A subtask that was also added to the project appears as a task of its own too: list (and
    # count) it once, under its parent.
    sub_gids = {s["gid"] for t in hits for s in subs_of(t)}
    listed = set()
    for t in hits:
        if t["gid"] not in sub_gids and t["gid"] not in listed:
            listed.add(t["gid"])
            due_min += due_row(t, None, t.get("due_on"))
        for s in subs_of(t):
            if s["gid"] not in listed:
                listed.add(s["gid"])
                due_min += due_row(s, t, s.get("due_on") or t.get("due_on"))
    if budget is not None:
        # A lifetime budget is burned by everything ever logged to the board, finished work too.
        covered = {i["gid"] for t in hits for i in [t] + subs_of(t)}
    # Work logged to those items before the range already burned part of their estimate.
    prior_seen, prior_min = set(), 0
    # An item whose entries weren't read logged everything before the range: its tracked total.
    prior_min += sum(minutes.get(g, 0) for g in covered if g not in by_gid)
    for item_gid, rows in by_gid.items():
        if item_gid not in covered:
            continue
        for e in rows:
            entered, egid = e.get("entered_on") or "", e.get("gid")
            if not entered or entered >= start or (egid and egid in prior_seen):
                continue
            if egid:
                prior_seen.add(egid)
            prior_min += e.get("duration_minutes") or 0

    # One row per task that brought its estimate in (open, or worked on in the range).
    tasks = []
    for t in hits:
        g = t["gid"]
        if g not in task_est:
            continue
        tasks.append({
            "gid": g,
            "name": t.get("name", "(untitled)"),
            "assignee": (t.get("assignee") or {}).get("name") or "Unassigned",
            "section": status_name(t, gid),
            "done": done(t),
            "estimated": round(task_est[g], 2),
            "logged": round(task_min.get(g, 0) / 60, 2),
        })
    tasks.sort(key=lambda r: (r["done"], -r["estimated"], -r["logged"]))
    return {
        "name": c["name"],
        "source": gid,
        "source_name": PROJECT_NAMES.get(gid, gid),
        "match": c["match"],
        "kind": c.get("kind"),
        "capacity_mode": c.get("capacity"),   # "due" = the page uses the estimates due in range
        "total": total,                        # whole-engagement hours, display only
        # Every hour ever tracked to the matching tasks and subtasks (Asana's running totals,
        # finished work included) — the engagement's progress toward `total`.
        "lifetime": round(sum((i.get("actual_time_minutes") or 0)
                              for t in hits for i in [t] + subs_of(t)) / 60, 2) if total else None,
        "cap": round(max((est if budget is None else budget) - prior_min / 60, 0), 2),   # never below zero
        "estimated": round(est, 2),
        "due_est": round(due_min / 60, 2),   # estimates due in the range, finished work included
        "due_rows": due_rows,
        "budget": budget,   # fixed lifetime hours, or None (capacity comes from the estimates)
        "prior": round(prior_min / 60, 2),
        "ntasks": open_n,
        "hours": round(logged / 60, 2),
        "nentries": nentries,
        "tasks": tasks,
        "people": [{"name": n, "hours": round(m / 60, 2)}
                   for n, m in sorted(people.items(), key=lambda kv: -kv[1])],
        "entries": rows_out,   # newest first; notes come separately, from /api/notes
        "updated": datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
    }


def get_carve_outs(refresh=False, start=DEFAULT_START, end=DEFAULT_END):
    """Cached CARVE_OUTS summaries for a date range. Cache key = 'start:end'."""
    key = f"{start}:{end}"
    if not refresh:
        with CACHE_LOCK:
            cached = CACHE["carve_outs"].get(key)
        if cached is not None:
            return cached
    out = [carve_out_summary(c, start, end, refresh=refresh) for c in CARVE_OUTS]
    with CACHE_LOCK:
        CACHE["carve_outs"][key] = out
    save_entry_cache()
    return out


def get_entry_notes(gids, refresh=False):
    """{entry gid: the text the person typed when logging it} for the given time entries.

    Asana's per-task entry list has no description field — only the single-entry read does —
    so this costs one call per entry. It is only asked for by a carve-out page (a few dozen
    entries), and each note is cached until Refresh. Not batchable: api_batch reads collections.
    """
    gids = [g for g in dict.fromkeys(gids) if g.isdigit()]
    with CACHE_LOCK:
        have = {} if refresh else {g: CACHE["notes"][g] for g in gids if g in CACHE["notes"]}
    missing = [g for g in gids if g not in have]

    def one(g):
        try:
            d = api_get(f"/time_tracking_entries/{g}?opt_fields=description").get("data") or {}
            return g, d.get("description") or ""
        except urllib.error.HTTPError:
            return g, None   # deleted or not visible: say so rather than fail the whole list

    got = dict(LEAF_POOL.map(one, missing))
    with CACHE_LOCK:
        CACHE["notes"].update({g: v for g, v in got.items() if v is not None})
    return {**have, **got}


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="dark">
<title>Creative Hours Dashboard</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%236aa9e0' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='12' cy='12' r='10'/%3E%3Cpolyline points='12 6 12 12 16 14'/%3E%3C/svg%3E">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
  :root { --blue:#6aa9e0; --blue-d:#9cc7f0; --green:#4cc085; --green-d:#6cd49d; --red:#e26b66;
          --bg:#12151a; --panel:#2a2f38; --panel2:#353b45; --border:#3c4350;
          --text:#edeff2; --muted:#a3aab4; --faint:#737b86;
          /* capacity gold — the same reserved hue as C.amber; only ever used for
             "this budget is spent" signals, never as a data color. */
          --amber:#f0c674; --amber-line:#7d6a3c; --amber-tint:#2c281d;
          /* Unspent blocks on a budget bar. Deliberately lighter than --panel2, which is the
             background of the capacity cards the bar sits on — at --panel2 it disappeared. */
          --blk-off:#5b6474;
          /* Derived surface tones, so a theme can retint every grey (applyTheme sets them all). */
          --hover:#414854; --border-h:#4d5666; --sep:#5a616b; --cap-border:#5c6b86;
          --disabled:#434a56; --disabled-t:#8a929c; }
  body { font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif; margin:0; background:var(--bg); color:var(--text); }
  .wrap { max-width:1320px; margin:32px auto; padding:0 20px; }
  h1 { font-size:22px; margin:0 0 2px; }
  .sub { color:var(--muted); font-size:13px; margin:0 0 24px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:18px; }
  .card { background:var(--panel); border-radius:12px; padding:20px; box-shadow:0 1px 3px rgba(0,0,0,.4);
          cursor:pointer; transition:transform .08s, box-shadow .08s; border:1px solid var(--border); }
  .card:hover { transform:translateY(-2px); box-shadow:0 8px 22px rgba(0,0,0,.55); border-color:var(--blue); }
  .card h3 { margin:0 0 14px; font-size:16px; }
  .stats { display:flex; gap:24px; }
  .stat .n { font-size:24px; font-weight:600; color:var(--blue-d); }
  .stat .l { font-size:11px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }
  .card .go { margin-top:14px; font-size:12px; color:var(--blue-d); }
  .head-right { display:flex; align-items:center; gap:12px; }
  /* Presence: overlapping avatars of the other people on this page (presenceHtml). */
  .presence { display:flex; align-items:center; }
  .presence:empty { display:none; }
  .pr-av { position:relative; width:28px; height:28px; margin-left:-8px; border-radius:50%; overflow:hidden;
           display:grid; place-items:center; background:var(--panel2); color:var(--text);
           font-size:11px; font-weight:700; box-shadow:0 0 0 2px var(--bg); cursor:default; }
  .pr-av:first-child { margin-left:0; }
  .pr-av img { position:absolute; inset:0; width:100%; height:100%; object-fit:cover; }
  .pr-ini { font-weight:700; }
  .pr-av.has-photo .pr-ini { display:none; }
  .pr-more { color:var(--muted); font-weight:600; }
  /* Your own avatar: an accent ring, so you can pick yourself out of the row. */
  .pr-self { box-shadow:0 0 0 2px var(--bg), 0 0 0 3.5px var(--blue); margin-right:4px; }
  /* Loading / empty / "nothing matches the filter" states. One component everywhere, so
     every tab announces itself the same way. .box centers it inside a chart frame. */
  .note { color:var(--muted); font-size:13px; margin:14px 0; }
  .note.box { display:flex; align-items:center; justify-content:center; height:100%;
              margin:0; padding:24px; text-align:center; }
  /* A number that has gone the wrong way (over budget). Listed against the card/summary
     selectors too, so it wins over the blue/green accent those numbers normally take. */
  .neg, .card .stat .n.neg, .card.logged .stat .n.neg { color:var(--red); }
  .dash-updated { font-size:11px; color:var(--faint); white-space:nowrap; }
  /* Budget bar: 10 discrete blocks of 10% rather than one continuous fill, so a glance
     reads as a count ("7 of 10 blocks") instead of an eyeballed length. Green = room
     left, gold = exactly at capacity, red = over. */
  .cap-bar { margin-top:14px; }
  .cap-wide { margin:0 0 18px; }   /* the bucket page's budget bar, under the stat strip */
  .cap-bar .track { display:flex; gap:2px; }
  .cap-bar .blk { flex:1 1 0; height:9px; border-radius:2px; background:var(--blk-off); }
  .cap-bar .blk.on { background:var(--green); }
  .cap-bar.at .blk.on { background:var(--amber); }
  .cap-bar.over .blk.on { background:var(--red); }
  .cap-bar .lab { font-size:11px; color:var(--muted); margin-top:5px; display:flex; gap:12px;
                 justify-content:space-between; font-variant-numeric:tabular-nums; }
  .cap-bar .lab-r { color:var(--faint); white-space:nowrap; }
  /* A card's whole-engagement progress (carve-out "total"), set apart from the monthly bar. */
  .eng { margin-top:14px; padding-top:12px; border-top:1px solid var(--border); font-variant-numeric:tabular-nums; }
  .eng-head { display:flex; justify-content:space-between; align-items:baseline; gap:10px; margin-bottom:6px; }
  .eng-l { font-size:11px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
  .eng-v { font-size:12px; color:var(--muted); white-space:nowrap; }
  .eng-v b { font-size:14px; color:var(--text); font-weight:700; }
  .eng-bar { height:8px; border-radius:4px; background:var(--blk-off); overflow:hidden; }
  .eng-bar i { display:block; height:100%; background:var(--green); border-radius:4px; }
  .eng.over .eng-bar i { background:var(--red); }
  .eng.over .eng-v b { color:var(--red); }
  .eng-foot { font-size:11px; color:var(--faint); margin-top:5px; }
  /* Capacity card with a projection: each block fills continuously — green = logged, striped
     blue = estimated work due in the range still to burn (red stripes once that runs past the
     capacity). The headline reads the projected total. */
  .cap-bar.proj .blk { display:flex; overflow:hidden; }
  .cap-bar.proj .blk b { display:block; height:100%; }
  .cap-bar.proj .blk .u { background:var(--green); }
  .cap-bar.proj.over .blk .u { background:var(--red); }
  .cap-bar.proj .blk .e, .cap-bar.proj .sw.e {
    background:repeating-linear-gradient(135deg, var(--blue) 0 3px, var(--blue-d) 3px 6px); }
  .cap-bar.proj.p-over .blk .e, .cap-bar.proj.p-over .sw.e {
    background:repeating-linear-gradient(135deg, var(--red) 0 3px, var(--panel2) 3px 6px); }
  .cap-bar .proj-head { display:flex; justify-content:flex-end; align-items:baseline; gap:12px;
                        margin-bottom:6px; font-size:11px; font-variant-numeric:tabular-nums; }
  .cap-bar .proj-v { color:var(--muted); white-space:nowrap; }
  .cap-bar .proj-v b { color:var(--blue); font-size:15px; font-weight:700; }
  .cap-bar.p-over .proj-v, .cap-bar.p-over .proj-v b { color:var(--red); }
  .cap-bar .proj-key { display:inline-flex; align-items:center; gap:5px; white-space:nowrap; }
  .cap-bar .sw { width:9px; height:9px; border-radius:2px; display:inline-block; }
  .cap-bar .sw.u { background:var(--green); }
  .cap-bar.proj .lab { justify-content:flex-start; flex-wrap:wrap; row-gap:3px; }
  .cap-bar.proj .lab-r { margin-left:auto; }
  /* Task lists of work due in a range (capacity detail pages, Team Capacity · Estimated). */
  .due-late { color:var(--red); }
  .nowrap { white-space:nowrap; }
  /* Due-in-range task list (dueTable): urgency groups, two-line task cell, burn bar. */
  table.due-tasks td { vertical-align:middle; }
  table.due-tasks tr.dt-group td { padding:16px 10px 6px; border-bottom:1px solid var(--border); }
  .dt-gt { font-size:12px; font-weight:700; text-transform:uppercase; letter-spacing:.05em; color:var(--text); }
  .dt-group.late .dt-gt { color:var(--red); }
  .dt-gs { font-size:12px; color:var(--muted); margin-left:8px; font-variant-numeric:tabular-nums; }
  .dt-task { min-width:220px; }
  .dt-name { font-weight:500; line-height:1.35; }
  .dt-name a { color:var(--text); text-decoration:none; }
  .dt-name a:hover { color:var(--blue); text-decoration:underline; }
  .dt-meta { font-size:12px; color:var(--faint); margin-top:2px; line-height:1.35; }
  .dt-who { white-space:nowrap; }
  .dt-dot { display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:7px; vertical-align:1px; }
  .dt-due { white-space:nowrap; font-variant-numeric:tabular-nums; }
  .dt-rel { font-size:12px; color:var(--faint); }
  .dt-pill { display:inline-block; font-size:11px; padding:1px 7px; border-radius:9px; margin-top:2px;
             background:var(--panel2); color:var(--muted); white-space:nowrap; }
  .dt-pill.late { color:var(--red); }
  .dt-pill.soon { color:var(--blue); }
  .dt-status .badge { white-space:nowrap; }
  .dt-prog { width:150px; white-space:nowrap; }
  .dt-bar { height:6px; border-radius:3px; background:var(--blk-off); overflow:hidden; }
  .dt-bar i { display:block; height:100%; background:var(--green); }
  .dt-bar.over i { background:var(--red); }
  .dt-hrs { font-size:12px; color:var(--muted); margin-top:4px; font-variant-numeric:tabular-nums; }
  .dt-left { font-weight:700; color:var(--blue); white-space:nowrap; }
  tr.unest .dt-name a, tr.unest .dt-left { color:var(--muted); }
  .person-h { font-size:15px; margin:22px 0 8px; }
  /* Gantt (Estimated Hours › Gantt): one scroller; the label column sticks left, the date
     header sticks top. Bars take the project's color; the darker fill is time logged against
     the estimate, and the small diamond on a task row is its Asana due date. */
  .gantt { --g-label:520px; position:relative; overflow:auto; max-height:72vh; margin-top:10px;
           border:1px solid var(--border); border-radius:10px; background:var(--bg); }
  .g-row { display:flex; position:relative; z-index:1; min-height:36px; width:max-content; min-width:100%; }
  .g-label { position:sticky; left:0; z-index:3; flex:0 0 var(--g-label); width:var(--g-label);
             display:flex; align-items:center; gap:6px; padding:0 10px; box-sizing:border-box;
             background:var(--panel); border-right:1px solid var(--border); border-bottom:1px solid var(--sep);
             font-size:13px; min-width:0; }
  .g-label.lvl1 { padding-left:30px; }
  .g-label.lvl2 { padding-left:48px; }
  .g-name { flex:1 1 auto; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .g-proj .g-name { font-weight:700; }
  .g-proj.empty .g-name { color:var(--muted); font-weight:500; }
  .g-name a { color:var(--text); text-decoration:none; }
  .g-name a:hover { color:var(--blue); text-decoration:underline; }
  .g-who { font-size:11px; color:var(--faint); white-space:nowrap; max-width:95px; overflow:hidden; text-overflow:ellipsis; }
  .g-col { flex:0 0 52px; text-align:right; font-variant-numeric:tabular-nums; color:var(--muted); font-size:12px; }
  .g-col.g-left { color:var(--blue); font-weight:600; }
  .g-col.g-duecol { flex-basis:56px; }
  .g-col.g-duecol.neg { color:var(--red); }
  .g-tog { background:none; border:0; color:var(--muted); width:14px; padding:0; cursor:pointer; font-size:12px; }
  .g-act { background:var(--panel2); border:1px solid var(--border); color:var(--muted); border-radius:6px;
           font-size:11px; padding:2px 7px; cursor:pointer; opacity:0; white-space:nowrap; }
  .g-row:hover .g-act, .g-act:focus, .g-act.show { opacity:1; }
  .g-act:hover { color:var(--text); border-color:var(--border-h); }
  .g-track { position:relative; flex:0 0 auto; border-bottom:1px solid var(--sep); }
  .g-task-row.gone .g-name, .g-task-row.gone .g-name a { color:var(--faint); }
  .g-header { position:sticky; top:0; z-index:5; min-height:0; }
  .g-header .g-label { z-index:6; font-size:11px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
  .g-scale { flex:0 0 auto; position:relative; background:var(--panel); border-bottom:1px solid var(--border); }
  .g-weeks { position:relative; height:22px; border-bottom:1px solid var(--sep); }
  .g-wk { position:absolute; top:0; height:22px; line-height:22px; padding-left:6px; box-sizing:border-box;
          font-size:11px; font-weight:600; color:var(--text); border-left:1px solid var(--sep); white-space:nowrap; overflow:hidden; }
  .g-days { display:flex; height:22px; }
  .g-dy { flex:0 0 auto; text-align:center; font-size:10px; line-height:22px; color:var(--muted);
          font-variant-numeric:tabular-nums; box-sizing:border-box; border-left:1px solid var(--sep); }
  .g-dy.off { color:var(--faint); }
  .g-dy.today { color:var(--bg); background:var(--blue); font-weight:700; }
  .g-dy.wk { border-left-color:var(--border-h); }
  .g-body { position:relative; width:max-content; min-width:100%; }
  /* Work-day gridlines; each week's first day gets a stronger line (.g-wkline). */
  .g-grid { position:absolute; top:0; bottom:0; left:var(--g-label); pointer-events:none; z-index:0;
            background-image:repeating-linear-gradient(to right, var(--sep) 0 1px, transparent 1px var(--g-day)); }
  .g-off { position:absolute; top:0; bottom:0; background:var(--panel); opacity:.55; }
  /* Today: a tinted column, a solid line down the chart and a "Today" tag on the date header. */
  .g-now { position:absolute; top:0; bottom:0; width:2px; margin-left:-1px; background:var(--blue); z-index:4;
           box-shadow:0 0 6px var(--blue); }
  .g-today-col { position:absolute; top:0; bottom:0; background:var(--blue); opacity:.12; }
  .g-now-tag { position:absolute; bottom:24px; transform:translateX(-50%); z-index:2; pointer-events:none;
               font-size:10px; font-weight:700; text-transform:uppercase; letter-spacing:.05em; line-height:1;
               padding:3px 6px; border-radius:4px; background:var(--blue); color:var(--bg); white-space:nowrap; }
  .g-wkline { position:absolute; top:0; bottom:0; width:1px; background:var(--border-h); }
  /* Bars: solid, rounded, near full row height. The darker left part (.g-prog) is time logged
     against the estimate; the bright rest is what's left. */
  .g-bar { position:absolute; top:7px; height:22px; border-radius:5px; overflow:hidden; box-sizing:border-box;
           display:flex; align-items:center; user-select:none; touch-action:none; }
  .g-bar.g-t { top:8px; height:20px; }
  .g-bar:hover { filter:brightness(1.12); }
  .g-prog { position:absolute; left:0; top:0; bottom:0; background:var(--bg); opacity:.5; pointer-events:none;
            border-right:2px solid var(--text); box-sizing:border-box; }
  .g-prog[style^="width:0%"] { border-right:0; }
  .g-tb { display:inline-flex; align-items:center; gap:6px; }
  /* Availability (Gantt › View: Availability): people × weeks. Big number = hours free; the bar
     fills blue (planned work) as the week books up, red once it's over capacity. */
  .av-wrap { overflow-x:auto; margin-top:10px; border:1px solid var(--border); border-radius:10px; }
  table.av { border-collapse:separate; border-spacing:0; width:100%; min-width:max-content; }
  table.av th, table.av td { border-bottom:1px solid var(--sep); border-left:1px solid var(--sep); }
  table.av thead th { position:sticky; top:0; background:var(--panel); font-size:12px; font-weight:700;
                      text-align:left; padding:10px 12px; color:var(--text); white-space:nowrap; }
  table.av thead th span, .av-who span { display:block; font-size:11px; font-weight:400; color:var(--muted); margin-top:2px; }
  table.av thead th.now { color:var(--blue); box-shadow:inset 0 -2px 0 var(--blue); }
  .av-who { position:sticky; left:0; z-index:1; background:var(--panel); text-align:left; padding:10px 14px;
            font-size:13px; font-weight:600; white-space:nowrap; min-width:170px; }
  table.av .av-who { border-left:0; }
  .av-who .dt-dot { margin-right:8px; vertical-align:middle; }
  .av-c { padding:9px 12px; min-width:104px; vertical-align:top; }
  .av-n { font-size:16px; font-weight:700; font-variant-numeric:tabular-nums; line-height:1.1; }
  .av-n span { font-size:11px; font-weight:400; color:var(--muted); margin-left:5px; }
  .av-bar { height:6px; border-radius:3px; background:var(--panel2); margin:7px 0 5px; overflow:hidden; }
  .av-bar i { display:block; height:100%; border-radius:3px; background:var(--blue); }
  .av-s { font-size:11px; color:var(--faint); font-variant-numeric:tabular-nums; }
  .av-c.open .av-n { color:var(--text); }
  .av-c.open { background:var(--panel); }
  .av-c.mid .av-n { color:var(--text); }
  .av-c.full .av-n { color:var(--muted); }
  .av-c.full .av-bar i { background:var(--blue-d); }
  .av-c.over { background:var(--panel2); }
  .av-c.over .av-n { color:var(--red); }
  .av-c.over .av-bar i { background:var(--red); }
  .av-c.none .av-n { color:var(--faint); font-size:13px; }
  tr.av-team .av-who, tr.av-team .av-c { border-bottom:2px solid var(--border); }
  tr.av-team .av-n { font-size:18px; }
  tr.av-un .av-who { color:var(--muted); font-weight:500; }
  .av-key { display:flex; flex-wrap:wrap; align-items:center; gap:8px 16px; margin:12px 2px 0; font-size:12px; color:var(--muted); }
  .av-k { display:inline-flex; align-items:center; gap:6px; }
  .av-k i { width:22px; height:6px; border-radius:3px; background:var(--panel2); position:relative; overflow:hidden; }
  .av-k i::after { content:''; position:absolute; left:0; top:0; bottom:0; background:var(--blue); }
  .av-k.open i::after { width:25%; } .av-k.mid i::after { width:60%; }
  .av-k.full i::after { width:92%; background:var(--blue-d); } .av-k.over i::after { width:100%; background:var(--red); }
  .av-k-note { color:var(--faint); }
  .g-who .dt-dot { margin-right:4px; vertical-align:middle; }
  .g-legend { display:flex; flex-wrap:wrap; gap:6px 14px; margin:10px 2px 0; font-size:12px; color:var(--muted); }
  .g-leg { display:inline-flex; align-items:center; gap:6px; }
  .g-leg i { width:10px; height:10px; border-radius:3px; display:inline-block; }
  .g-tb.on { border-color:var(--blue); color:var(--blue); }
  .g-txt { position:relative; padding:0 8px; font-size:11px; font-weight:700; color:var(--text); white-space:nowrap;
           pointer-events:none; text-shadow:0 1px 2px var(--bg), 0 0 1px var(--bg); font-variant-numeric:tabular-nums; }
  .g-due { position:absolute; top:13px; width:9px; height:9px; margin-left:-4.5px; transform:rotate(45deg);
           background:var(--text); border:1px solid var(--bg); z-index:2; }
  .g-editable .g-bar { cursor:grab; }
  .g-editable .g-bar.dragging { cursor:grabbing; opacity:.9; box-shadow:0 0 0 2px var(--text); }
  .g-bar.g-t.nodue { opacity:.8; outline:1px dashed var(--text); outline-offset:-1px; }
  .g-bar.g-t.late { box-shadow:inset 0 0 0 2px var(--red); }
  /* People rows: scheduled work as project blocks, spare capacity as dashed "free" bars. */
  .g-person { min-height:48px; }
  .g-person .g-label { font-size:14px; }
  .g-blk { position:absolute; top:8px; height:32px; border-radius:6px; overflow:hidden; box-sizing:border-box;
           display:flex; align-items:center; box-shadow:inset 0 0 0 1px var(--border-h), 1px 0 0 var(--bg); }
  .g-blk span { padding:0 8px; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
                font-size:12px; font-weight:600; }
  .g-blk.late { box-shadow:inset 0 0 0 2px var(--red), 1px 0 0 var(--bg); }
  .g-free { position:absolute; top:8px; height:32px; border-radius:6px; box-sizing:border-box; overflow:hidden;
            border:1px dashed var(--muted); display:flex; align-items:center;
            color:var(--text); font-size:14px; font-weight:700; font-variant-numeric:tabular-nums; }
  .g-free span { padding:0 8px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .g-who.g-has-free { color:var(--text); max-width:none; font-size:13px; font-weight:600; }
  .g-leg i.g-leg-free { border:1px dashed var(--faint); background:none; box-sizing:border-box; }
  table.tasks tr.unest td { color:var(--muted); }
  /* Filter toolbar. Every tab that filters anything uses exactly one of these, directly
     under the stat strip, and it always opens with a bold .tb-label. It sits in its own
     panel so the controls read as one strip instead of floating on the page. */
  .toolbar { display:flex; align-items:center; flex-wrap:wrap; gap:10px 14px; margin:0 0 20px;
             background:var(--panel); border:1px solid var(--border); border-radius:10px;
             padding:11px 16px; font-size:13px; color:var(--muted); }
  .toolbar label { margin-left:6px; }
  .toolbar label:first-child { margin-left:0; }
  .toolbar select, .toolbar input[type=date] { background:var(--panel2); color:var(--text);
                    border:1px solid var(--border); border-radius:7px; padding:6px 9px; font-size:13px; cursor:pointer; }
  .toolbar select:hover, .toolbar input[type=date]:hover { border-color:var(--border-h); }
  .toolbar input[type=date]::-webkit-calendar-picker-indicator { filter:invert(.8); cursor:pointer; }
  /* The native calendar popup follows color-scheme, and dark made it hard to read. A light
     scheme on the input alone gives a white popup; the field keeps its explicit dark colors. */
  input[type=date] { color-scheme:light; }
  /* Search re-runs the range; Refresh (top right) is the page's primary action, so this
     one stays secondary and doesn't compete with it. */
  .toolbar .btn { background:var(--panel2); color:var(--text); border:1px solid var(--border);
                  padding:6px 14px; font-size:13px; }
  .toolbar .btn:hover { background:var(--hover); border-color:var(--border-h); }
  .toolbar .tb-label { font-weight:600; color:var(--text); margin-left:0; }
  /* A label and its control wrap as one unit, so a narrow window never strands a label
     on the end of a line with its <select> on the next. */
  .toolbar .tb-group { display:inline-flex; align-items:center; gap:8px; }
  .toolbar .chk { display:inline-flex; align-items:center; gap:5px; margin-left:0; cursor:pointer; }
  .toolbar .chk input { cursor:pointer; margin:0; }
  .toolbar .tb-sep { width:1px; align-self:stretch; background:var(--border); margin:2px 4px; }
  /* dashboard layout: left nav + content */
  .layout { display:flex; gap:24px; align-items:flex-start; }
  /* Left column: one panel — brand, the shared date range, then the nav sections. */
  .side-col { flex:0 0 236px; position:sticky; top:16px; max-height:calc(100vh - 32px); overflow-y:auto;
              scrollbar-width:none; border-radius:12px; display:flex; flex-direction:column; gap:8px; }
  .side-col::-webkit-scrollbar { display:none; }
  /* Account card under the nav: who's signed in, and Sign out. */
  .side-user { display:flex; align-items:center; gap:10px; padding:8px 10px 8px 12px; background:var(--panel);
               border:1px solid var(--border); border-radius:12px; box-shadow:0 1px 3px rgba(0,0,0,.4); }
  .su-av { flex:0 0 32px; width:32px; height:32px; border-radius:50%; display:grid; place-items:center;
           background:var(--panel2); border:1px solid var(--border); color:var(--text); font-size:12px; font-weight:700;
           position:relative; overflow:hidden; }
  .su-av img { position:absolute; inset:0; width:100%; height:100%; object-fit:cover; }
  .su-av.has-photo .pr-ini { display:none; }
  .su-t { flex:1 1 auto; min-width:0; display:flex; flex-direction:column; gap:1px; }
  .su-t b { font-size:13px; font-weight:600; color:var(--text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .su-t small { font-size:11px; color:var(--muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .su-out { flex:0 0 auto; display:grid; place-items:center; width:30px; height:30px; border-radius:8px; cursor:pointer;
            background:none; border:1px solid transparent; color:var(--muted); }
  .su-out:hover { background:var(--panel2); border-color:var(--border); color:var(--text); }
  .side-range { display:flex; flex-direction:column; gap:6px; padding:0 8px 12px; margin-bottom:4px;
                border-bottom:1px solid var(--border); }
  .side-range-top { display:flex; align-items:center; justify-content:space-between; gap:8px; }
  .side-range-h { font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:.06em;
                  color:var(--faint); padding:0 4px; }
  .side-range-row { display:grid; grid-template-columns:38px minmax(0, 1fr); align-items:center; gap:8px;
                    font-size:12px; color:var(--muted); padding-left:4px; }
  .side-range-row input { width:100%; box-sizing:border-box; min-width:0; height:30px; }
  /* Work days in the range: one big count, what it covers, and how far through it today is. */
  .side-wd { display:flex; flex-direction:column; gap:10px; margin-top:6px; padding:12px 12px 12px;
             background:var(--panel2); border:1px solid var(--border); border-radius:10px; }
  .side-wd:empty { display:none; }
  .side-wd-top { display:flex; align-items:baseline; justify-content:space-between; gap:8px; }
  .side-wd-top .side-range-h { padding:0; }
  .side-wd-span { font-size:12px; font-weight:600; color:var(--text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .side-wd-head { display:flex; align-items:baseline; gap:8px; }
  .side-wd-big { font-size:36px; font-weight:700; line-height:1; color:var(--text); font-variant-numeric:tabular-nums; }
  .side-wd-of { font-size:13px; color:var(--muted); font-variant-numeric:tabular-nums; }
  .side-wd-foot b.side-wd-pct { color:var(--blue); font-size:14px; font-weight:700; }
  .side-wd-bar { height:8px; border-radius:4px; background:var(--border); overflow:hidden; }
  .side-wd-bar i { display:block; height:100%; background:var(--blue); border-radius:4px; }
  .side-wd-foot { display:flex; justify-content:space-between; align-items:baseline; font-size:12px; color:var(--muted);
                  font-variant-numeric:tabular-nums; }
  .side-wd-foot b { color:var(--text); font-weight:600; }
  .side-wd-months { display:flex; flex-direction:column; gap:4px; padding-top:8px; border-top:1px solid var(--border); }
  .side-wd-row { display:flex; justify-content:space-between; gap:8px; font-size:12px; color:var(--muted); }
  .side-wd-n { color:var(--text); font-variant-numeric:tabular-nums; }
  .side-wd-left { color:var(--faint); }
  .side-range input[type=date] { background:var(--panel2); color:var(--text); border:1px solid var(--border);
                                 border-radius:8px; padding:0 10px; font-size:13px; cursor:pointer; font-family:inherit; }
  .side-range input[type=date]:hover { border-color:var(--border-h); }
  .side-range input[type=date]::-webkit-calendar-picker-indicator { filter:invert(.8); cursor:pointer; }
  .side-range .btn { height:26px; padding:0 12px; font-size:12px; }
  /* Settings: a segmented tab bar (shadcn Tabs) over the open section, which runs full width. */
  .set-bar { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap;
             margin-bottom:22px; }
  .set-tabs { display:inline-flex; gap:4px; padding:4px; background:var(--panel); border:1px solid var(--border);
              border-radius:10px; }
  .set-tab { display:inline-flex; align-items:center; gap:8px; padding:7px 14px; border-radius:7px; border:1px solid transparent;
             background:none; color:var(--muted); font:inherit; font-size:13px; font-weight:500; cursor:pointer; white-space:nowrap; }
  .set-tab:hover { color:var(--text); }
  .set-tab.on { background:var(--panel2); border-color:var(--border); color:var(--text); box-shadow:0 1px 2px rgba(0,0,0,.35); }
  .set-tab.on .ic { color:var(--blue); }
  .set-scope { font-size:11px; font-weight:600; padding:4px 10px; border-radius:999px; white-space:nowrap;
               background:var(--panel); border:1px solid var(--border); color:var(--muted); }
  .set-scope.shared { color:var(--green); }
  .set-body > .section-h:first-child, .set-body > .summary-bar:first-child { margin-top:0; }
  .sidebar { background:var(--panel); border-radius:12px;
             padding:12px 12px 8px; box-shadow:0 1px 3px rgba(0,0,0,.4); border:1px solid var(--border); }
  .sidebar .brand { font-size:15px; font-weight:700; padding:2px 12px 10px; color:var(--text); }
  /* Sidebar sections carry the same blue = estimated / green = logged semantics as the rest
     of the app, so the two halves of the nav are told apart at a glance: a colored dot and
     heading, a colored rail down the group, and an active item in that section's accent.
     A hairline between sections stops the eight items reading as one flat list. */
  .nav-sec + .nav-sec { margin-top:6px; padding-top:2px; border-top:1px solid var(--border); }
  .nav-sec.plain { padding-top:6px; }
  .nav-sec.plain .nav-group { border-left-color:transparent; }
  .nav-section { font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:.06em;
                 color:var(--faint); padding:10px 12px 4px; }
  .side-range + .nav-sec .nav-section { padding-top:8px; }
  .nav-section::before { content:''; display:inline-block; width:6px; height:6px; border-radius:50%;
                         margin-right:6px; vertical-align:middle; background:var(--faint); }
  .nav-sec.est .nav-section { color:var(--blue); }
  .nav-sec.est .nav-section::before { background:var(--blue); }
  .nav-sec.act .nav-section { color:var(--green); }
  .nav-sec.act .nav-section::before { background:var(--green); }
  .nav-group { border-left:2px solid var(--border); padding-left:7px; margin-left:3px; }
  .nav-sec.est .nav-group { border-left-color:var(--blue); }
  .nav-sec.act .nav-group { border-left-color:var(--green); }
  .ic { width:16px; height:16px; flex:0 0 auto; fill:none; stroke:currentColor; stroke-width:2;
        stroke-linecap:round; stroke-linejoin:round; }
  .nav-item { display:flex; align-items:center; gap:10px; padding:6px 12px; margin-bottom:1px; border-radius:8px;
              font-size:13.5px; color:var(--muted); text-decoration:none; cursor:pointer; }
  .nav-item:hover { background:var(--panel2); color:var(--text); }
  .nav-item.active { background:var(--blue); color:#10141a; font-weight:600; }
  .nav-sec.act .nav-item.active { background:var(--green); }
  /* Full-screen cover while the Refresh button's reload re-reads Asana (renderDashboard). */
  .refresh-cover { position:fixed; inset:0; z-index:1000; background:var(--bg);
                   display:flex; align-items:center; justify-content:center; }
  .nav-item .ic { opacity:.85; }
  .nav-item.active .ic { opacity:1; }
  .nav-l { flex:1 1 auto; min-width:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  /* Issue count on a nav item (Illegal Time): shadcn/ui's destructive Badge — solid red, bold,
     with a soft pulsing ring so it can't be missed. On the selected item a dark ring keeps it
     legible against the accent. The pulse stops for anyone who prefers reduced motion. */
  .nav-badge { display:inline-flex; align-items:center; justify-content:center; flex-shrink:0;
               min-width:22px; height:22px; padding:0 7px; box-sizing:border-box; border-radius:6px;
               font-size:12px; font-weight:800; font-variant-numeric:tabular-nums; line-height:1;
               color:var(--text); background:var(--red); box-shadow:0 0 0 0 var(--red);
               animation:nav-badge-pulse 2s ease-out infinite; }
  .nav-item.active .nav-badge { box-shadow:0 0 0 2px var(--bg); animation:none; }
  @keyframes nav-badge-pulse { 0% { box-shadow:0 0 0 0 var(--red); } 70%, 100% { box-shadow:0 0 0 6px transparent; } }
  @media (prefers-reduced-motion: reduce) { .nav-badge { animation:none; } }
  .content { flex:1; min-width:0; }
  .content .head { margin-bottom:4px; }
  .content h1 { font-size:20px; margin:0; }
  .content .sub { margin:3px 0 16px; }   /* tighter than the standalone .sub default */
  .section-h { font-size:16px; margin:30px 0 12px; padding-top:6px; border-top:1px solid var(--border); }
  /* Daily Log: a row per week, five columns (Mon–Fri); one card per day — date and total, a
     project-split bar, then one row per task. Weekend time adds cards after the five. */
  .dl-week { margin-bottom:18px; }
  .dl-week-h { display:flex; align-items:baseline; gap:8px; font-size:12px; font-weight:600; text-transform:uppercase;
               letter-spacing:.05em; color:var(--muted); margin:0 2px 8px; }
  .dl-week-h span { color:var(--green); font-variant-numeric:tabular-nums; }
  .dl-grid { display:grid; grid-template-columns:repeat(5, minmax(0, 1fr)); gap:10px; align-items:stretch; }   /* a week's cards share one height */
  @media (max-width:1100px) { .dl-grid { grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); } }
  .dl-day { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:11px 12px 6px; min-width:0; }
  .dl-day.off { border-style:dashed; }
  .dl-day.empty { background:transparent; padding-bottom:11px; }
  .dl-day.blank { border-color:var(--sep); opacity:.5; }
  .dl-none { font-size:12px; color:var(--faint); margin-top:8px; }
  .dl-head { display:flex; align-items:baseline; justify-content:space-between; gap:8px; }
  .dl-date { display:flex; align-items:baseline; gap:6px; min-width:0; }
  .dl-date b { font-size:14px; font-weight:700; color:var(--text); }
  .dl-date span { font-size:12px; color:var(--muted); white-space:nowrap; }
  .dl-tot { font-size:16px; font-weight:700; color:var(--green); font-variant-numeric:tabular-nums; white-space:nowrap; }
  .dl-split { display:flex; height:5px; border-radius:3px; overflow:hidden; background:var(--blk-off); margin:8px 0 4px; gap:2px; }
  .dl-split i { display:block; height:100%; min-width:3px; }
  .dl-row { display:flex; align-items:flex-start; gap:8px; padding:7px 0; border-top:1px solid var(--sep); }
  .dl-row:first-child { border-top:0; }
  .dl-dot { flex:0 0 7px; width:7px; height:7px; border-radius:50%; margin-top:5px; }
  .dl-task { flex:1 1 auto; min-width:0; }
  .dl-name { font-size:13px; line-height:1.3; overflow-wrap:anywhere; }
  .dl-name a { color:var(--text); text-decoration:none; }
  .dl-name a:hover { color:var(--blue); text-decoration:underline; }
  .dl-proj { font-size:11px; color:var(--muted); margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .dl-h { flex:0 0 auto; font-size:13px; font-weight:600; font-variant-numeric:tabular-nums; color:var(--text); }
  .section-h.with-ctl { display:flex; align-items:center; justify-content:space-between; gap:12px; padding-top:12px; }
  .sec-select { background:var(--panel2); color:var(--text); border:1px solid var(--border); border-radius:7px;
                padding:6px 9px; font-size:13px; font-weight:400; cursor:pointer; font-family:inherit; }
  .sec-select:hover { border-color:var(--border-h); }
  .section-aside { font-size:13px; font-weight:400; color:var(--muted); margin-left:4px; }
  /* A section's second line: how its capacity is worked out, read as a formula. */
  .section-h.has-formula { margin-bottom:6px; }
  .section-formula { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin:0 0 14px;
                     font-size:12px; color:var(--muted); }
  .section-formula .sf-term { padding:2px 8px; border-radius:6px; background:var(--panel2);
                              border:1px solid var(--border); color:var(--text); }
  .section-formula .sf-term.est { color:var(--blue); border-color:var(--blue-d); }
  .section-formula .sf-op { color:var(--faint); font-weight:600; }
  /* Sign-in screen + floating sign-out (both builds). */
  .login { min-height:100vh; display:flex; align-items:center; justify-content:center; padding:20px; }
  .login-card { background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:34px 32px;
                max-width:430px; width:100%; box-shadow:0 10px 34px rgba(0,0,0,.5); }
  .login-card h1 { font-size:22px; margin:0 0 6px; }
  .login-card .sub { margin:0 0 18px; }
  .login-card input[type=password] { width:100%; box-sizing:border-box; background:var(--panel2); color:var(--text);
                border:1px solid var(--border); border-radius:8px; padding:11px 12px; font-size:14px; margin-bottom:12px; }
  .login-card .remember { display:flex; align-items:center; gap:8px; font-size:13px; color:var(--muted); margin:0 0 16px; }
  .login-card .btn { width:100%; padding:11px; }
  .login-err { color:var(--red); font-size:13px; margin:0 0 12px; }
  .login-note { font-size:11px; color:var(--faint); margin-top:16px; line-height:1.55; }
  .login-note.center { text-align:center; }
  .login-note a { color:var(--blue-d); }
  .signout { position:fixed; top:16px; right:18px; z-index:50; background:var(--panel2); color:var(--text);
             border:1px solid var(--border); border-radius:8px; padding:7px 12px; font-size:12px; cursor:pointer; }
  .signout:hover { border-color:var(--muted); }
  /* "Not this month" planning on MSA Project Capacity: draggable capacity cards, drop zones
     outlined while dragging, moved-out cards dimmed. */
  [data-plan-id][draggable="true"] { cursor:grab; }
  [data-plan-id][draggable="true"]:active { cursor:grabbing; }
  body.plan-dragging [data-drop] { outline:2px dashed var(--border); outline-offset:6px; border-radius:12px; }
  body.plan-dragging [data-drop].drop-hot { outline-color:var(--blue); }
  .sec-drop-only { display:none; }
  body.plan-dragging .sec-drop-only { display:block; }
  .plan-out .card { opacity:.55; }
  /* Reorder marker: a blue bar on the side of the card the dragged one will land next to. */
  .card.drop-before { box-shadow:-4px 0 0 0 var(--blue); }
  .card.drop-after { box-shadow:4px 0 0 0 var(--blue); }
  .grp-card.wide.drop-before { box-shadow:0 -4px 0 0 var(--blue); }
  .grp-card.wide.drop-after { box-shadow:0 4px 0 0 var(--blue); }
  .plan-out .card:hover { opacity:.85; }
  .plan-by { font-size:11px; color:var(--faint); margin-top:10px; }
  .plan-empty { grid-column:1 / -1; border:1px dashed var(--border); border-radius:10px; padding:22px;
                color:var(--faint); text-align:center; font-size:13px; line-height:1.6; }
  .plan-empty.slim { padding:10px; }
  .plan-empty .btn { margin-top:10px; }
  .plan-who { font-size:13px; color:var(--muted); margin-right:8px; }
  .toolbar #cap-edit { margin-right:6px; }
  .cap-edit-help { font-size:13px; color:var(--muted); margin:-4px 0 12px; }
  table.tasks.cap-edit { max-width:760px; }
  table.tasks.cap-edit .cap-in { width:110px; background:var(--panel2); color:var(--text); text-align:right;
                                 border:1px solid var(--border); border-radius:6px; padding:6px 8px;
                                 font-variant-numeric:tabular-nums; }
  table.tasks.cap-edit .cap-in.bad { border-color:var(--red); }
  .cap-edit-actions { display:flex; gap:10px; margin:16px 0 0; }
  /* Settings › Theme: a preview card per theme, painted in that theme's own colors (inline);
     the current one is outlined in --text, not an accent, so it reads the same in any theme. */
  .ct-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(240px, 1fr)); gap:6px 24px; }
  .ct-row { display:flex; align-items:center; gap:12px; padding:8px 4px; border-radius:8px; cursor:pointer; }
  .ct-row:hover { background:var(--panel2); }
  .ct-text { display:flex; flex-direction:column; gap:1px; min-width:0; }
  .ct-label { font-size:14px; color:var(--text); }
  .ct-hint { font-size:12px; color:var(--faint); }
  .ct-actions { display:flex; align-items:center; flex-wrap:wrap; gap:10px; margin-top:18px; padding-top:16px;
                border-top:1px solid var(--border); }
  .ct-actions select { background:var(--panel2); color:var(--text); border:1px solid var(--border);
                       border-radius:7px; padding:6px 9px; font-size:13px; }
  .ct-actions .ct-btn { background:var(--panel2); color:var(--text); border:1px solid var(--border);
                        padding:6px 14px; font-size:13px; font-weight:500; }
  .ct-actions .ct-btn:hover { background:var(--hover); border-color:var(--border-h); }
  .th-mini { display:flex; gap:8px; padding:8px; border:1px solid; border-radius:8px; }
  .th-side { flex:0 0 46px; display:flex; flex-direction:column; gap:5px; padding:6px; border:1px solid; border-radius:6px; }
  .th-side i { display:block; height:6px; border-radius:3px; }
  .th-main { flex:1; min-width:0; padding:2px 10px 10px; border:1px solid; border-radius:6px; }
  .theme-card h3 { display:flex; align-items:center; justify-content:space-between; gap:8px; }
  .theme-card.on, .theme-card.on:hover { border-color:var(--text); box-shadow:0 0 0 1px var(--text); }
  .th-cur { font-size:10px; font-weight:700; text-transform:uppercase; letter-spacing:.05em;
            color:var(--bg); background:var(--text); padding:2px 8px; border-radius:999px; }
  .th-row { display:flex; align-items:center; gap:10px; font-size:12px; color:var(--muted); margin-top:10px; }
  .th-l { flex:0 0 66px; }
  .th-bar { flex:1; height:8px; border-radius:4px; background:var(--blk-off); overflow:hidden; }
  .th-bar i { display:block; height:100%; }
  .th-n { flex:0 0 46px; text-align:right; font-weight:600; font-variant-numeric:tabular-nums; }
  /* Settings › Holidays */
  .toolbar .hol-name { background:var(--panel2); color:var(--text); border:1px solid var(--border);
                       border-radius:6px; padding:6px 8px; min-width:220px; }
  table.tasks.hol-table { max-width:760px; }
  table.tasks.hol-table tr.past td { color:var(--faint); }
  table.tasks.hol-table td.hol-act { text-align:right; width:1%; }
  table.tasks.hol-table td.hol-act { white-space:nowrap; }
  table.tasks.hol-table .hol-btn, table.tasks.hol-table .hol-save { padding:4px 10px; font-size:12px; }
  table.tasks.hol-table .hol-btn { background:var(--panel2); color:var(--text); border:1px solid var(--border); font-weight:500; }
  table.tasks.hol-table .hol-btn:hover { background:var(--hover); border-color:var(--border-h); }
  table.tasks.hol-table tr.editing td { vertical-align:middle; background:var(--panel); }
  table.tasks.hol-table input { background:var(--panel2); color:var(--text); border:1px solid var(--border);
                                border-radius:6px; padding:6px 8px; font-size:13px; }
  table.tasks.hol-table .hol-e-name { width:100%; box-sizing:border-box; min-width:0; }
  .plan-err { color:var(--red); font-size:13px; margin:0 0 10px; }
  .section-h.flush { margin-top:8px; padding-top:0; border-top:0; }   /* first heading under the filter */
  /* Headline stat strip. Every tab opens with one so the top-line numbers are always in
     the same place. Deliberately quieter than the <h1> above it — it summarises the page,
     it isn't the page. Green numbers on Actual-Hours tabs, blue on Estimated (.est). */
  /* No box of its own — a boxed strip stacked above the boxed toolbar reads as clutter.
     A hairline underneath is enough to set it apart from the controls below. */
  .summary-bar { display:flex; flex-wrap:wrap; gap:12px 36px; padding:2px 2px 15px; margin:0 0 16px;
                 border-bottom:1px solid var(--border); }
  .summary-stat { display:flex; flex-direction:column; gap:2px; }
  .summary-stat .n { font-size:19px; font-weight:600; line-height:1.2; color:var(--green-d);
                     font-variant-numeric:tabular-nums; }
  .summary-stat .l { font-size:11px; color:var(--faint); text-transform:uppercase; letter-spacing:.05em; }
  .summary-bar.est .summary-stat .n { color:var(--blue-d); }
  .summary-stat .n.neg { color:var(--red); }
  /* Team availability (MSA Project Capacity): verdict badge + one-line headline, a labelled
     meter, then four aligned stats. Red accent when the remaining capacity is more than the
     team can physically work this month. */
  .avail { background:var(--panel); border:1px solid var(--border); border-left:4px solid var(--green);
           border-radius:10px; padding:16px 18px 14px; margin:0 0 18px; }
  .avail.over { border-left-color:var(--red); }
  .av-head { display:flex; align-items:center; flex-wrap:wrap; gap:8px 12px; margin-bottom:16px; }
  .av-badge { font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:.06em;
              padding:4px 10px; border-radius:999px; color:var(--bg); background:var(--green); }
  .avail.over .av-badge { background:var(--red); }
  .av-line { font-size:16px; color:var(--text); }
  .avail.over .av-line strong { color:var(--red); }
  .avail.ok .av-line strong { color:var(--green-d); }
  .av-meter-labels { display:flex; font-size:11px; color:var(--muted); margin-bottom:5px; white-space:nowrap; }
  .av-meter-labels span { overflow:hidden; text-overflow:ellipsis; padding-right:6px; }
  .av-meter-labels span.over { color:var(--red); padding-left:6px; }
  .avail-meter { position:relative; display:flex; height:12px; border-radius:6px; overflow:hidden;
                 background:var(--panel2); }
  .avail-meter .seg.ok { background:var(--green); }
  .avail-meter .seg.over { background:var(--red); }
  .avail-meter .mark { position:absolute; top:0; bottom:0; width:2px; margin-left:-1px; background:var(--text); }
  .avail-legend { display:flex; justify-content:space-between; font-size:11px; color:var(--faint);
                  margin:4px 0 16px; font-variant-numeric:tabular-nums; }
  .av-stats { display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:12px 20px;
              padding-top:14px; border-top:1px solid var(--border); }
  @media (max-width:760px) { .av-stats { grid-template-columns:repeat(2, minmax(0, 1fr)); } }
  .av-stat .n { font-size:19px; font-weight:600; line-height:1.2; color:var(--green-d);
                font-variant-numeric:tabular-nums; }
  .av-stat .n.neg { color:var(--red); }
  .av-stat .l { font-size:11px; color:var(--faint); text-transform:uppercase; letter-spacing:.05em; margin-top:2px; }
  .av-stat .s { font-size:11px; color:var(--muted); margin-top:2px; }
  .card.logged:hover { border-color:var(--green); }
  .card.logged .stat .n, .card.logged .go { color:var(--green-d); }
  /* Capacity cards: hours remaining is the headline; used / capacity is one quiet line under it. */
  .cap-hero { margin-top:2px; }
  .cap-big { display:flex; align-items:baseline; gap:8px; }
  .cap-big .n { font-size:34px; font-weight:700; line-height:1.1; letter-spacing:-.01em;
    color:var(--green-d); font-variant-numeric:tabular-nums; }
  .cap-big .u { font-size:13px; font-weight:500; color:var(--green-d); }
  .cap-hero.over .cap-big .n, .cap-hero.over .cap-big .u { color:var(--red); }
  .cap-of { margin-top:4px; font-size:13px; color:var(--muted); font-variant-numeric:tabular-nums; }
  .cap-of b { color:var(--text); font-weight:600; }
  .card.logged .cap-bar { margin-top:22px; }   /* extra space between the big numbers and the bar */
  /* MSA/capacity cards: lighter panel + brighter border so they stand out at the top of the list */
  .card.cap { background:var(--panel2); border-color:var(--cap-border); }
  /* Cards in a row are the same height (they stretch to the tallest), content top-aligned, with a
     bucket's "Open bucket" link pinned to the bottom. Combined buckets sit in a row of their own
     (see capSection), so a bucket's member list never stretches a project card. "Not this month"
     keeps natural heights. */
  .grid.cap-grid + .grid.cap-grid { margin-top:18px; }   /* bucket row, then project row */
  /* Combined buckets run two to a row; under the bar, their member list splits into two
     columns so the wider card doesn't get taller. */
  .grid.bucket-grid { grid-template-columns:repeat(2, minmax(0, 1fr)); }
  .grid.cap-grid.bucket-grid .grp-card > .grp-members { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr));
                                                         column-gap:24px; align-content:start; }
  .grid.cap-grid.bucket-grid .grp-row .grp-name { white-space:normal; }   /* wrap long names, don't cut them */
  @media (max-width:1100px) {
    .grid.bucket-grid { grid-template-columns:minmax(0, 1fr); }
  }
  .grid.cap-grid:not(.plan-out), .grid[data-drop="sort"] { align-items:stretch; }
  .grid.cap-grid.plan-out { align-items:start; }
  /* A lone bucket shares the project cards' grid; spanning two rows lets two rows of project
     cards sit beside it, instead of one row stretched to the bucket's member-list height. */
  .grid.cap-grid:not(.bucket-grid):not(.plan-out) > .grp-card { grid-row:span 2; }
  .grid.cap-grid .grp-card { display:flex; flex-direction:column; }
  .grid.cap-grid .grp-card .go { margin-top:auto; padding-top:14px; }
  /* A project (or bucket) that has spent its whole monthly budget: gold tint, so "no hours
     left" is visible from the grid without reading a single number. */
  .card.at-cap, .card.cap.at-cap { background:var(--amber-tint); border-color:var(--amber-line); }
  .card.at-cap:hover { border-color:var(--amber); }
  .card.at-cap .grp-row:hover { background:#3a3427; }
  .grp-card.wide { grid-column: 1 / -1; }   /* `wide` buckets (e.g. CMD) span the whole row */
  /* combined budget-group card: per-project breakdown rows */
  .grp-tag { font-size:10px; font-weight:600; text-transform:uppercase; letter-spacing:.05em;
             color:var(--muted); background:var(--panel2); border-radius:8px; padding:2px 7px; vertical-align:middle; }
  .grp-members { margin-top:16px; border-top:1px solid var(--border); padding-top:6px; }
  .grp-row { display:flex; justify-content:space-between; align-items:center; gap:10px;
             padding:7px 6px; border-radius:7px; font-size:13px; cursor:pointer; }
  .grp-row:hover { background:var(--panel2); }
  /* On highlighted (.cap) bucket cards the card bg is already --panel2, so member rows need a
     lighter hover to stay visible. */
  .card.cap .grp-row:hover { background:var(--hover); }
  .grp-row .grp-name { color:var(--muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .grp-row .grp-h { color:var(--green-d); font-variant-numeric:tabular-nums; white-space:nowrap; }
  /* detail */
  .head { display:flex; align-items:center; justify-content:space-between; gap:16px; }
  .left { display:flex; align-items:center; gap:14px; }
  /* Breadcrumbs sit above the page title on detail pages, so the <h1> stays the biggest
     thing on every page — dashboard and drill-in alike. */
  .crumbs { font-size:12px; display:flex; align-items:center; flex-wrap:wrap; gap:8px;
            margin:0 0 8px; color:var(--faint); }
  .crumb { color:var(--blue-d); text-decoration:none; cursor:pointer; }
  .crumb:hover { text-decoration:underline; }
  .crumb-sep { color:var(--sep); }
  .crumb-cur { font-weight:600; }
  button.btn { background:var(--blue); color:#10141a; border:0; border-radius:8px; padding:9px 16px; font-size:14px; font-weight:600; cursor:pointer; }
  button.btn:hover { background:var(--blue-d); }
  button.btn:disabled { background:var(--disabled); color:var(--disabled-t); cursor:default; }
  .back { background:var(--panel2); color:var(--text); }
  .back:hover { background:var(--hover); }
  .panel { background:var(--panel); border-radius:12px; padding:26px 30px 36px; box-shadow:0 1px 3px rgba(0,0,0,.4); border:1px solid var(--border); }
  #updated { font-size:12px; color:var(--muted); }
  .chart-box { position:relative; height:480px; margin-top:10px; }
  .chart-box.preview-box { height:300px; }   /* Graph Colors' sample chart */
  .color-panel { margin-top:14px; }
  /* Projects are many; two columns keep the list short on a wide screen. */
  .color-list.color-cols { display:grid; grid-template-columns:repeat(auto-fill, minmax(320px, 1fr)); column-gap:28px; }
  .color-list.color-cols .color-row:last-child { border-bottom:1px solid var(--border); }
  .muted { color:var(--muted); }
  .hint { font-size:12px; color:var(--muted); margin-top:8px; }
  /* Team Capacity: per-person project donuts under the bar chart */
  .donut-sub { margin:-4px 0 12px; }
  /* Chart.js paints its tooltip inside the canvas, so on the 170 px donut cards it was clipped
     at the card edge. Those charts use this DOM tooltip instead: fixed-position, above every
     card and the sticky sidebar, and clamped into the viewport. */
  .chart-tip { position:fixed; z-index:200; pointer-events:none; opacity:0; transition:opacity .08s;
               background:var(--panel2); border:1px solid var(--border); border-radius:8px;
               padding:8px 10px; font-size:12px; color:var(--text); max-width:270px;
               box-shadow:0 8px 22px rgba(0,0,0,.6); }
  .chart-tip .tip-h { display:flex; align-items:center; gap:7px; font-weight:600; margin-bottom:3px; }
  .chart-tip .tip-h i { width:10px; height:10px; border-radius:3px; flex:0 0 auto; }
  .chart-tip .tip-l { color:var(--muted); font-variant-numeric:tabular-nums; }
  .donut-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:16px; }
  .donut-card { background:var(--panel2); border:1px solid var(--border); border-radius:12px;
                padding:14px 12px 12px; cursor:pointer; transition:border-color .08s, transform .08s; }
  .donut-card:hover { border-color:var(--blue); transform:translateY(-2px); position:relative; z-index:2; }
  .donut-card h4 { font-size:13px; margin:0 0 8px; text-align:center; overflow:hidden;
                   text-overflow:ellipsis; white-space:nowrap; }
  .donut-box { position:relative; height:170px; }
  .donut-total { margin-top:10px; text-align:center; font-size:12px; color:var(--muted);
                 font-variant-numeric:tabular-nums; }
  /* drill-down task list */
  .drill-head { display:flex; align-items:center; gap:14px; margin-bottom:14px; }
  .drill-head h2 { font-size:16px; margin:0; }   /* same step as .section-h */
  .drill-total { font-size:13px; color:var(--muted); margin:0 0 16px; }
  table.tasks { width:100%; border-collapse:collapse; font-size:14px; }
  table.tasks th { text-align:left; font-size:11px; text-transform:uppercase; letter-spacing:.04em;
                   color:var(--muted); border-bottom:2px solid var(--border); padding:8px 10px; }
  table.tasks th.hours { text-align:right; }
  table.tasks td { padding:9px 10px; border-bottom:1px solid var(--border); vertical-align:top; }
  /* A time entry's own note keeps the line breaks the person typed. */
  table.tasks td.entry-note { white-space:pre-wrap; color:var(--muted); }
  table.tasks td.nowrap { white-space:nowrap; }
  /* Task names link out to Asana; they read as text until hovered. */
  a.tlink { color:inherit; text-decoration:none; }
  a.tlink:hover { color:var(--blue); text-decoration:underline; }
  table.tasks tr.parent td { font-weight:600; }
  table.tasks tr.sub td { font-weight:400; color:var(--muted); }
  /* Daily Log: the date cell spans its day's rows and carries that day's total. A rule
     above each new day's first row keeps the days visually separate without headings. */
  table.daylog td.day { white-space:nowrap; vertical-align:top; color:var(--muted); }
  table.daylog td.day .day-tot { display:block; margin-top:3px; font-size:12px; color:var(--faint);
                                 font-variant-numeric:tabular-nums; }
  /* Rule between days only, not between every row — each day reads as one block. */
  table.daylog tbody td { border-bottom:0; }
  table.daylog tbody tr.day-start td { border-top:1px solid var(--border); }
  table.daylog tbody tr:first-child td { border-top:0; }
  .proj-toggle { display:inline-flex; align-items:center; gap:8px; cursor:pointer; }
  .proj-toggle input { cursor:pointer; margin:0; flex:0 0 auto; }
  /* A finished subtask still on the list because its hours burn its parent down: struck
     through and dimmed, so it reads as "already done" and not as outstanding work. */
  table.tasks tr.done td { color:var(--faint); }
  table.tasks tr.done .sub-name { text-decoration:line-through; text-decoration-color:var(--border); }
  .badge { display:inline-block; font-size:11px; padding:2px 8px; border-radius:10px; background:var(--panel2); color:var(--text); }
  .badge.none { color:var(--faint); }   /* the "No status" placeholder badge */
  .badge.done { color:var(--green); }   /* the "Completed" marker on a finished subtask */
  .badge.cnt { color:var(--blue); }     /* "Counted" toward a due-date capacity (estimated = blue) */
  table.tasks tr.row-dim td { color:var(--muted); }   /* a task that doesn't count toward capacity */
  .sub-name { padding-left:22px; position:relative; }
  .sub-name::before { content:'↳'; position:absolute; left:6px; color:var(--sep); }
  /* Nesting steps for rows in the breakdown tables: .lvl1 is a task under its project
     heading row, .lvl2 a subtask under that task (keeps the ↳ aligned with the indent). */
  .lvl1 { padding-left:22px; }
  .sub-name.lvl2 { padding-left:34px; }
  .sub-name.lvl2::before { left:18px; }
  .hours { text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
  /* settings: per-person graph colors */
  .color-list { display:flex; flex-direction:column; gap:2px; }
  .color-row { display:flex; align-items:center; gap:12px; padding:9px 6px; border-bottom:1px solid var(--border); }
  .color-row:last-child { border-bottom:0; }
  .color-row .color-name { flex:1; font-size:14px; }
  .color-pick { width:40px; height:28px; padding:0; border:1px solid var(--border); border-radius:6px;
                background:var(--panel2); cursor:pointer; }
  .reset-one { background:none; border:0; color:var(--blue-d); font-size:12px; cursor:pointer; padding:4px 6px; }
  .reset-one:hover:not(:disabled) { text-decoration:underline; }
  .reset-one:disabled { color:var(--faint); cursor:default; }
  .color-actions { margin-top:18px; }
</style>
</head>
<body>
<div class="wrap" id="app"></div>
<script>
const app = document.getElementById('app');
let chart = null;
// Small per-person donuts drawn under the Team Capacity bar charts. Tracked as a set so
// every re-render tears all of them down alongside the main chart.
let donutCharts = [];
function destroyCharts(){
  if (chart) { chart.destroy(); chart = null; }
  donutCharts.forEach(c => c.destroy());
  donutCharts = [];
  hideChartTip();   // a chart can be torn down mid-hover, leaving its tooltip stranded
}

// One shared DOM tooltip for charts whose canvas is too small to hold Chart.js's own
// (the per-person donuts). Enable per-chart with:
//   tooltip: { enabled:false, external:externalTip, callbacks:{...} }
let _chartTip = null;
function chartTipEl(){
  if (!_chartTip) {
    _chartTip = document.createElement('div');
    _chartTip.className = 'chart-tip';
    document.body.appendChild(_chartTip);
  }
  return _chartTip;
}
function hideChartTip(){ if (_chartTip) _chartTip.style.opacity = 0; }
function externalTip(ctx){
  const tt = ctx.tooltip;
  if (!tt || !tt.opacity) { hideChartTip(); return; }
  const el = chartTipEl();
  const swatch = (tt.labelColors && tt.labelColors[0] && tt.labelColors[0].backgroundColor) || C.muted;
  const lines = [];
  (tt.body || []).forEach(b => lines.push(...(b.before || []), ...(b.lines || []), ...(b.after || [])));
  el.innerHTML =
    `<div class="tip-h"><i style="background:${swatch}"></i>${esc((tt.title || [])[0] || '')}</div>` +
    lines.filter(l => l !== '').map(l => `<div class="tip-l">${esc(l)}</div>`).join('');
  el.style.opacity = 1;
  // Sit to the right of the caret, flipping to the left and clamping vertically so a ring at
  // the edge of the grid can't push the tooltip off-screen.
  const r = ctx.chart.canvas.getBoundingClientRect(), w = el.offsetWidth, h = el.offsetHeight;
  let x = r.left + tt.caretX + 14;
  if (x + w > window.innerWidth - 8) x = r.left + tt.caretX - w - 14;
  el.style.left = Math.max(8, x) + 'px';
  el.style.top = Math.min(Math.max(8, r.top + tt.caretY - h / 2), window.innerHeight - h - 8) + 'px';
}

// The :root palette, mirrored for canvas drawing (Chart.js can't read CSS variables).
// Keep these in lockstep with the --blue/--green/... custom properties in <style>. applyTheme()
// rewrites both together, so read them at draw time — never copy one into a constant.
const C = {
  blue:'#6aa9e0', blueD:'#9cc7f0', green:'#4cc085', greenD:'#6cd49d', red:'#e26b66',
  panel:'#2a2f38', panel2:'#353b45', border:'#3c4350', muted:'#a3aab4', faint:'#737b86',
  sep:'#5a616b', disabled:'#434a56', tick:'#9aa0a8',
  amber:'#f0c674',   // reserved for capacity/budget markers only — never a data series
};

// Themes (Settings › Theme), chosen per person. Each one retints every surface — page, panels,
// inputs, borders, text greys — and swaps the two semantic accents: `est` (estimated/planned,
// the --blue pair) and `act` (actual/logged, the --green pair), each [base, light]. All stay
// dark, and none touch red (over budget) or amber/gold (the reserved pace/capacity marker), so
// every color still means the same thing. `surf` = { bg, panel, panel2, border, text, muted,
// faint }; the hover/separator/disabled tones are mixed from those (themeTones) unless a theme
// pins them. The first entry is the default and matches :root / C exactly.
const THEMES = [
  { id: 'classic', name: 'Classic', est: ['#6aa9e0', '#9cc7f0'], act: ['#4cc085', '#6cd49d'],
    surf: { bg:'#12151a', panel:'#2a2f38', panel2:'#353b45', border:'#3c4350', text:'#edeff2', muted:'#a3aab4', faint:'#737b86' },
    tones: { blkOff:'#5b6474', hover:'#414854', borderH:'#4d5666', sep:'#5a616b', capBorder:'#5c6b86',
             disabled:'#434a56', disabledT:'#8a929c', tick:'#9aa0a8' } },
  { id: 'midnight', name: 'Midnight', est: ['#6ab0ff', '#a1ccff'], act: ['#4cd18e', '#7ee0ac'],
    surf: { bg:'#0a0f1e', panel:'#151d33', panel2:'#1e2843', border:'#2a3656', text:'#eef2fb', muted:'#a3afcb', faint:'#6c7896' } },
  { id: 'violet', name: 'Violet & Mint', est: ['#a48cf0', '#c6b8fa'], act: ['#3fcfb4', '#74e3cd'],
    surf: { bg:'#13101b', panel:'#241f33', panel2:'#2f2942', border:'#3e3654', text:'#f1edf8', muted:'#b2a9c6', faint:'#7d7495' } },
  { id: 'indigo', name: 'Indigo & Lime', est: ['#7d8ff2', '#a9b5f8'], act: ['#9acd52', '#bde283'],
    surf: { bg:'#0f121e', panel:'#1e2337', panel2:'#282e46', border:'#353c57', text:'#eef0f8', muted:'#a7adc7', faint:'#737a97' } },
  { id: 'cyan', name: 'Deep Sea', est: ['#4fc3e8', '#8ad8f2'], act: ['#5ad48f', '#8be4b1'],
    surf: { bg:'#0b1618', panel:'#17282c', panel2:'#20353a', border:'#2d464c', text:'#eaf4f5', muted:'#9fb7ba', faint:'#6a868a' } },
  { id: 'orchid', name: 'Orchid & Sea', est: ['#cf8ce8', '#e3b5f3'], act: ['#45c4a0', '#7ad8bd'],
    surf: { bg:'#17101a', panel:'#2a1f2e', panel2:'#36293b', border:'#46364b', text:'#f6eef8', muted:'#bcaac1', faint:'#88748d' } },
  { id: 'graphite', name: 'Graphite', est: ['#8fb4d8', '#b8d0e8'], act: ['#7cc49c', '#a3d8ba'],
    surf: { bg:'#111111', panel:'#202020', panel2:'#2b2b2b', border:'#3a3a3a', text:'#ececec', muted:'#a8a8a8', faint:'#747474' } },
  { id: 'vivid', name: 'High contrast', est: ['#4da3ff', '#8cc4ff'], act: ['#2ee88a', '#7af2b4'],
    surf: { bg:'#000000', panel:'#14161a', panel2:'#1e2127', border:'#3b4049', text:'#ffffff', muted:'#c6cbd2', faint:'#8e959e' } },
  { id: 'pine', name: 'Pine', est: ['#7ab8f5', '#a8d1fa'], act: ['#9fe070', '#c0eb9e'],
    surf: { bg:'#0b140f', panel:'#172a20', panel2:'#1f362a', border:'#2b4a39', text:'#ebf5ee', muted:'#a3bdaf', faint:'#6d8a7a' } },
  { id: 'arctic', name: 'Arctic', est: ['#7cc6f2', '#a9daf7'], act: ['#64d6a4', '#93e4c1'],
    surf: { bg:'#0f1418', panel:'#222b33', panel2:'#2c3740', border:'#3b4853', text:'#eef4f8', muted:'#a9b8c4', faint:'#74838f' } },
  { id: 'sapphire', name: 'Sapphire', est: ['#8fb8ff', '#b8d2ff'], act: ['#5be0a0', '#8ceabd'],
    surf: { bg:'#061026', panel:'#0f1f45', panel2:'#172a57', border:'#24396e', text:'#eef3ff', muted:'#a6b5d9', faint:'#6e7ea6' } },
  { id: 'plum', name: 'Plum', est: ['#e08ef0', '#ecb6f6'], act: ['#5ed6b4', '#8ce3ca'],
    surf: { bg:'#160b16', panel:'#2b1630', panel2:'#381e3e', border:'#4a2a52', text:'#f7eef8', muted:'#c2a9c7', faint:'#8c7193' } },
  { id: 'rosewood', name: 'Rosewood', est: ['#f29ac0', '#f7bfd7'], act: ['#5fd0b5', '#8cdfcb'],
    surf: { bg:'#170d10', panel:'#2d1a20', panel2:'#3a222a', border:'#4c2e38', text:'#f8eef1', muted:'#c6abb3', faint:'#90747d' } },
  { id: 'mocha', name: 'Mocha', est: ['#7fb2e5', '#aacbee'], act: ['#6fcf97', '#9adfb6'],
    surf: { bg:'#16110c', panel:'#2c2219', panel2:'#382c21', border:'#4a3b2e', text:'#f5efe8', muted:'#c2b3a4', faint:'#8c7d6f' } },
];
// Mix two #rrggbb colors: t = 0 → a, 1 → b.
function mixHex(a, b, t){
  const p = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
  const x = p(a), y = p(b);
  return '#' + x.map((v, i) => Math.round(v + (y[i] - v) * t).toString(16).padStart(2, '0')).join('');
}
// The in-between tones a theme doesn't pin, mixed from its surfaces.
function themeTones(t){
  const s = t.surf;
  return Object.assign({
    blkOff: mixHex(s.panel2, s.text, .2), hover: mixHex(s.panel2, s.text, .07),
    borderH: mixHex(s.border, s.text, .12), sep: mixHex(s.border, s.text, .18),
    capBorder: mixHex(s.border, t.est[0], .4), disabled: mixHex(s.panel2, s.text, .06),
    disabledT: mixHex(s.faint, s.text, .15), tick: mixHex(s.muted, s.faint, .2),
  }, t.tones || {});
}
const THEME_STORE = 'creativeHours.accentTheme';   // key kept so earlier choices carry over
let theme = THEMES[0].id;
// The person's own theme (id 'custom'), built in Settings › Theme from eight picked colors:
// the six surfaces plus the estimated and logged accents. The light accent variants and the
// tertiary text are mixed from those, so picking stays to colors a person can reason about.
// Saved per person on users/{uid}.customTheme and cached in localStorage.
const CUSTOM_STORE = 'creativeHours.customTheme';
const CUSTOM_FIELDS = [
  { k: 'bg',     label: 'Page background',   hint: 'Behind everything' },
  { k: 'panel',  label: 'Panels & cards',    hint: 'Sidebar, cards, toolbar' },
  { k: 'panel2', label: 'Raised surfaces',   hint: 'Inputs, buttons, chart tracks' },
  { k: 'border', label: 'Borders',           hint: 'Card edges and dividers' },
  { k: 'text',   label: 'Text',              hint: 'Headings and numbers' },
  { k: 'muted',  label: 'Secondary text',    hint: 'Labels and notes' },
  { k: 'est',    label: 'Estimated accent',  hint: 'Planned hours, links, active nav' },
  { k: 'act',    label: 'Logged accent',     hint: 'Actual hours logged' },
];
const CUSTOM_DEFAULT = (t => Object.assign({}, t.surf, { est: t.est[0], act: t.act[0] }))(THEMES[0]);
const isHex = v => typeof v === 'string' && /^#[0-9a-f]{6}$/i.test(v);
// Keep only well-formed colors (they go into style attributes), filling gaps from the default.
function cleanCustom(c){
  const out = {};
  CUSTOM_FIELDS.forEach(f => { out[f.k] = c && isHex(c[f.k]) ? c[f.k].toLowerCase() : CUSTOM_DEFAULT[f.k]; });
  return out;
}
let customTheme = (() => { try { return cleanCustom(JSON.parse(localStorage.getItem(CUSTOM_STORE))); }
                           catch (e) { return cleanCustom(null); } })();
// The custom colors as a full THEMES-shaped entry.
function customThemeEntry(c){
  return { id: 'custom', name: 'Custom',
    est: [c.est, mixHex(c.est, '#ffffff', .35)], act: [c.act, mixHex(c.act, '#ffffff', .3)],
    surf: { bg: c.bg, panel: c.panel, panel2: c.panel2, border: c.border, text: c.text,
            muted: c.muted, faint: mixHex(c.muted, c.panel, .45) } };
}
function themeById(id){
  return id === 'custom' ? customThemeEntry(customTheme) : (THEMES.find(x => x.id === id) || THEMES[0]);
}
// Point every CSS variable and the chart palette at a theme. Charts pick it up on their next draw.
function applyTheme(id){
  const t = themeById(id), s = t.surf, k = themeTones(t);
  theme = t.id;
  const vars = { '--blue': t.est[0], '--blue-d': t.est[1], '--green': t.act[0], '--green-d': t.act[1],
    '--bg': s.bg, '--panel': s.panel, '--panel2': s.panel2, '--border': s.border,
    '--text': s.text, '--muted': s.muted, '--faint': s.faint,
    '--blk-off': k.blkOff, '--hover': k.hover, '--border-h': k.borderH, '--sep': k.sep,
    '--cap-border': k.capBorder, '--disabled': k.disabled, '--disabled-t': k.disabledT };
  const st = document.documentElement.style;
  Object.entries(vars).forEach(([n, v]) => st.setProperty(n, v));
  Object.assign(C, { blue: t.est[0], blueD: t.est[1], green: t.act[0], greenD: t.act[1],
    panel: s.panel, panel2: s.panel2, border: s.border, muted: s.muted, faint: s.faint,
    sep: k.sep, disabled: k.disabled, tick: k.tick });
  if (window.Chart) Chart.defaults.color = C.tick;
}
function cacheTheme(){ try { localStorage.setItem(THEME_STORE, theme); } catch (e) {} }
try { applyTheme(localStorage.getItem(THEME_STORE)); } catch (e) { applyTheme(null); }

// Per-person preferences live on the user's own Firestore doc, users/{uid} (the doc that holds
// their Asana token, readable and writable only by them): `accentTheme`, `customTheme` and `graphColors`
// ({ people: { name: hex }, projects: { name: hex } }). Each named field is replaced whole —
// updateDoc, not a deep merge, so a reset color really disappears — and the doc's other fields
// are left alone. Resolves to an error message, or null once saved; without a Google sign-in
// (token-only) the choice stays in this browser only.
const LOCAL_ONLY = 'Not signed in with Google — saved in this browser only.';
async function saveUserPrefs(fields){
  const u = plan.fb && plan.fb.auth && plan.fb.auth.currentUser;
  if (!u) return LOCAL_ONLY;
  const { F, db } = plan.fb, ref = F.doc(db, 'users', u.uid);
  try {
    try { await F.updateDoc(ref, fields); }
    catch (e) { if (e.code !== 'not-found') throw e; await F.setDoc(ref, fields, { merge: true }); }
    return null;
  } catch (e) { return 'Could not save to your account: ' + e.message; }
}
// Graph Colors (people + donut projects) go up to the user's doc a moment after the last
// change, so dragging the color wheel is one write, not hundreds.
let _graphSaveT = 0;
function queueGraphColorsSave(){
  clearTimeout(_graphSaveT);
  _graphSaveT = setTimeout(async () => {
    const m = await saveUserPrefs({ graphColors: { people: personColorConfig, projects: projectColorConfig } });
    if (m && m !== LOCAL_ONLY) console.warn(m);
  }, 600);
}
// Pick a theme: apply it now, cache it, and save it to the signed-in user's doc.
async function setTheme(id){
  applyTheme(id);
  cacheTheme();
  return saveUserPrefs(theme === 'custom' ? { accentTheme: theme, customTheme } : { accentTheme: theme });
}
// Change the custom colors (all of them, or one field): apply at once, cache, and save a moment
// after the last change — like Graph Colors, so dragging a picker is one write.
let _customSaveT = 0;
function updateCustomTheme(next, onSaved){
  customTheme = cleanCustom(Object.assign({}, customTheme, next));
  applyTheme('custom');
  cacheTheme();
  try { localStorage.setItem(CUSTOM_STORE, JSON.stringify(customTheme)); } catch (e) {}
  clearTimeout(_customSaveT);
  _customSaveT = setTimeout(async () => {
    const m = await saveUserPrefs({ accentTheme: 'custom', customTheme });
    if (onSaved) onSaved(m);
  }, 600);
}
// On sign-in: adopt the person's saved custom colors (before their theme is applied).
function adoptCustomTheme(saved){
  if (!saved) return;
  customTheme = cleanCustom(saved);
  try { localStorage.setItem(CUSTOM_STORE, JSON.stringify(customTheme)); } catch (e) {}
}

// Dark-mode chart defaults: themed tick/legend text and faint gridlines.
Chart.defaults.color = C.tick;
Chart.defaults.borderColor = 'rgba(255,255,255,.08)';

// Draws a dashed horizontal target line (e.g. the per-assignee monthly target) on a bar chart.
// Enable per-chart via options.plugins.capLine = { value: <hours> }.
// `pace` adds a second, amber line below the target: where a person should already be today,
// given how far through the work month the range is. Labels sit above their own line.
const capLinePlugin = {
  id: 'capLine',
  afterDatasetsDraw(c) {
    const cfg = c.options.plugins.capLine;
    if (!cfg) return;
    const { left, right } = c.chartArea, ctx = c.ctx;
    const rule = (value, color, label) => {
      const y = c.scales.y.getPixelForValue(value);
      ctx.save();
      ctx.beginPath(); ctx.setLineDash([6, 4]); ctx.lineWidth = 2; ctx.strokeStyle = color;
      ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
      ctx.setLineDash([]); ctx.fillStyle = color; ctx.font = '600 12px sans-serif'; ctx.textAlign = 'right';
      ctx.fillText(label, right - 6, y - 6);
      ctx.restore();
    };
    if (cfg.value != null) rule(cfg.value, C.blueD, h2(cfg.value) + ' h target');
    if (cfg.pace != null) rule(cfg.pace, C.amber, cfg.paceLabel || (h2(cfg.pace) + ' h by today'));
  }
};
Chart.register(capLinePlugin);

// Team Capacity · Logged bar color: measured against the PACE target (where a person should
// be by today), not the whole month's cap — that is the number a PM acts on mid-month. Green
// means keeping pace: at or above the target, or no more than PACE_TOLERANCE hours short of
// it. Red means far enough behind to need attention.
const PACE_TOLERANCE = 5;
const capColorPace = (h, paceTarget) => h >= paceTarget - PACE_TOLERANCE ? C.green : C.red;
// Workable hours per person per day, for MSA Project Capacity's "Team hours possible".
const TEAM_DAILY_HOURS = 6;
// Each person's monthly target on the Team Capacity tabs: TEAM_DAILY_HOURS × the work days in
// the current month (weekdays minus the shared holidays). Replaces the server's fixed
// ASSIGNEE_HOURS_CAP, so a short month or a holiday lowers the target for everyone.
function personTarget(){
  const [s, e] = monthRange();
  return TEAM_DAILY_HOURS * workdayProgress(s, e).total;
}
// Team Capacity · Estimated colors each bar against the amber "workable" line (what a person can
// still work this month): remaining hours at or above it fill the rest of the month (green);
// below it, that person will run out of work and needs more assigned (red).
const capColorEst = (h, workable) => h >= workable ? C.green : C.red;

// Label for task rows that sit in no status column; used by the status filters and shown
// as a muted badge wherever a status column would be.
const NO_STATUS = 'No status';
const r2 = v => Math.round(v * 100) / 100;

// Draws a per-bar monthly-budget marker: a short amber line across each bar that
// has a cap. Enable via options.plugins.capMarks = { caps: [<cap or null per bar>] }.
const capMarksPlugin = {
  id: 'capMarks',
  afterDatasetsDraw(c) {
    const cfg = c.options.plugins.capMarks;
    if (!cfg || !cfg.caps) return;
    const meta = c.getDatasetMeta(0), y = c.scales.y, ctx = c.ctx;
    ctx.save();
    cfg.caps.forEach((cap, i) => {
      const bar = meta.data[i];
      if (cap == null || !bar) return;
      const half = (bar.width || 18) / 2 + 2, py = y.getPixelForValue(cap);
      ctx.beginPath(); ctx.lineWidth = 2.5; ctx.strokeStyle = C.amber;
      ctx.moveTo(bar.x - half, py); ctx.lineTo(bar.x + half, py); ctx.stroke();
    });
    ctx.restore();
  }
};
Chart.register(capMarksPlugin);

// Load timing for troubleshooting: one "[dash]" console line per step, stamped with seconds since
// the page started loading, so a slow open can be copied out of DevTools (filter on [dash]).
function dbg(msg){ try { console.info(`[dash] ${(performance.now() / 1000).toFixed(2)}s  ${msg}`); } catch (e) {} }
async function timed(label, p){
  const t = performance.now();
  try { return await p; }
  finally { dbg(`${label} — ${((performance.now() - t) / 1000).toFixed(2)}s`); }
}
dbg('page script started');
function fmtErr(e){ return '<p class="note">Error: '+esc(String(e && e.message || e))+'</p>'; }
// fetch() + JSON that fails loudly: a non-2xx status or an {"error": …} body (e.g. Asana
// rejecting the token) throws, so a failed load shows an error instead of being rendered as data.
async function getJson(url){
  const r = await fetch(url);
  const j = await r.json().catch(() => null);
  if (!r.ok || (j && !Array.isArray(j) && j.error))
    throw new Error((j && j.error) ? (j.error === 'Asana 401'
      ? 'Asana rejected the token (401). It may have expired or been revoked — create a new one.' : j.error)
      : `${url} → ${r.status}`);
  return j;
}
function esc(s){ return (s||'').replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }
// A task/subtask name that opens the task in Asana (new tab). Plain escaped text when there's no
// gid; the gid is digits-only, so it is safe inside the href.
function taskLink(gid, name){
  const g = String(gid || '').replace(/\D/g, '');
  return g ? `<a class="tlink" href="https://app.asana.com/0/0/${g}" target="_blank" rel="noopener" title="Open in Asana">${esc(name)}</a>`
           : esc(name);
}
function h2(x){ return Number(x || 0).toFixed(2); }   // always two decimals: 40.00, 40.50, 40.75
// One phrasing for every loading / empty / nothing-matches state on every tab.
function note(text){ return `<p class="note">${esc(text)}</p>`; }
function noteBox(text){ return `<p class="note box">${esc(text)}</p>`; }
const LOADING = 'Loading…';
// "1 project" / "3 projects" — used anywhere a count is read out in prose.
function plural(n, word, wordPlural){ return `${n} ${n === 1 ? word : (wordPlural || word + 's')}`; }
// Headline stat banner shown at the top of every tab. stats: [{n, l, neg?}].
// kind 'est' paints the numbers blue (estimated hours), anything else green (logged hours).
function summaryBar(stats, kind){
  return `<div class="summary-bar${kind === 'est' ? ' est' : ''}">` +
    stats.map(s => `<div class="summary-stat"><span class="n${s.neg ? ' neg' : ''}">${esc(String(s.n))}</span>` +
      `<span class="l">${esc(s.l)}</span></div>`).join('') + '</div>';
}

// Stable per-person colors, shared across the estimated & actual per-person stacked charts,
// so the same employee keeps one color everywhere within a session.
// Well-separated categorical hues, one per color family, so stacked segments never blend.
// Deliberately NO orange/amber/gold — those get lost against the amber capacity marker (#f0c674).
const PERSON_PALETTE = [
  '#1f77b4', // blue
  '#d62728', // red
  '#2ca02c', // green
  '#9467bd', // purple
  '#17becf', // cyan
  '#e377c2', // pink
  '#8c564b', // brown
  '#7f7f7f', // gray
  '#393b79', // deep indigo
  '#a55194', // plum
];
// Unassigned is always grey — it isn't a person, so it shouldn't take a person's hue. Seeded
// into _personColors so the grey is reserved up front and auto-assignment can't hand it out.
// Per-person preferences live in the Graph Colors tab, not here.
const _personColors = { 'Unassigned': '#7f7f7f' };
let _personColorN = 0;
// User-picked colors (Graph Colors tab). These win over the built-in defaults/auto-assignment so
// a chosen color applies everywhere the same person is drawn. Saved per person on their
// Firestore doc (users/{uid}.graphColors, see queueGraphColorsSave) and cached in localStorage.
const PERSON_COLOR_STORE = 'personColors.v1';
function loadPersonColorConfig(){
  try { return JSON.parse(localStorage.getItem(PERSON_COLOR_STORE)) || {}; } catch (e) { return {}; }
}
function savePersonColorConfig(){
  try { localStorage.setItem(PERSON_COLOR_STORE, JSON.stringify(personColorConfig)); } catch (e) {}
  queueGraphColorsSave();
}
// On sign-in: adopt the person's saved Graph Colors (users/{uid}.graphColors). A first sign-in
// with none saved yet uploads whatever this browser already had, so nothing is lost.
function adoptGraphColors(saved){
  if (!saved) {
    if (Object.keys(personColorConfig).length || Object.keys(projectColorConfig).length) queueGraphColorsSave();
    return;
  }
  personColorConfig = Object.assign({}, saved.people || {});
  projectColorConfig = Object.assign({}, saved.projects || {});
  try {
    localStorage.setItem(PERSON_COLOR_STORE, JSON.stringify(personColorConfig));
    localStorage.setItem(PROJECT_COLOR_STORE, JSON.stringify(projectColorConfig));
  } catch (e) {}
}
let personColorConfig = loadPersonColorConfig();
// Every name we've been asked to color this session, so the Settings tab can list everyone
// (seeded with the known team + Unassigned so they always show even before any chart loads).
const _seenPeople = new Set([...TEAM_MEMBERS, 'Unassigned']);
function personColor(name){
  _seenPeople.add(name);
  if (name in personColorConfig) return personColorConfig[name];   // user choice wins
  if (name in _personColors) return _personColors[name];
  // Skip palette entries already taken (by an override, a user color, or an earlier person).
  const used = new Set([...Object.values(_personColors), ...Object.values(personColorConfig)]);
  while (used.size < PERSON_PALETTE.length && used.has(PERSON_PALETTE[_personColorN % PERSON_PALETTE.length])) _personColorN++;
  return (_personColors[name] = PERSON_PALETTE[_personColorN++ % PERSON_PALETTE.length]);
}
// Default color for a person, ignoring any user override (used by the Settings "Reset" action
// to show what they'd revert to).
function personDefaultColor(name){
  if (name in _personColors) return _personColors[name];
  const used = new Set([...Object.values(_personColors), ...Object.values(personColorConfig)]);
  while (used.size < PERSON_PALETTE.length && used.has(PERSON_PALETTE[_personColorN % PERSON_PALETTE.length])) _personColorN++;
  return (_personColors[name] = PERSON_PALETTE[_personColorN++ % PERSON_PALETTE.length]);
}
// Build stacked Chart.js datasets (one per person) from project rows. hoursOf(row) returns
// { person: hours } for that project; persons are ordered by grand total (biggest at the bottom).
function personStacks(rows, hoursOf){
  const maps = rows.map(hoursOf), totals = {};
  maps.forEach(m => Object.entries(m).forEach(([p, h]) => { totals[p] = (totals[p] || 0) + h; }));
  const persons = Object.keys(totals).sort((a, b) => totals[b] - totals[a]);
  // An over-run task leaves a person with negative remaining hours. Stacking that below zero
  // drags the axis into the negatives and shrinks every other bar, so segments floor at 0;
  // tooltips already skip zero-height segments.
  return persons.map(p => ({ label: p, data: maps.map(m => Math.max(0, Math.round((m[p] || 0) * 100) / 100)),
    backgroundColor: personColor(p), borderColor: personColor(p), borderWidth: 0 }));
}
// Donut slice colors get their own palette, not the 10-color person palette: there are more
// projects than people, and reusing PERSON_PALETTE meant the eleventh project wrapped around
// and repeated a color. This list is longer than the project roster so every project in a
// ring is a different color, ordered most-distinct-first because slices are colored in
// descending-hours order. No greys (the two synthetic slices below own those) and no near-
// duplicates of the fixed colors in PROJECT_COLORS.
const PROJECT_PALETTE = [
  '#1f77b4', // blue
  '#d62728', // red
  '#9467bd', // purple
  '#17becf', // cyan
  '#ff7f0e', // orange
  '#e377c2', // pink
  '#8c564b', // brown
  '#bcbd22', // olive
  '#393b79', // deep indigo
  '#66c2a5', // seafoam
  '#a55194', // plum
  '#e7969c', // salmon
  '#6b6ecf', // periwinkle
  '#8ca252', // moss
  '#ce6dbd', // orchid
  '#ad494a', // brick
  '#c49c94', // tan
  '#5254a3', // blue-violet
  '#b5cf6b', // pale olive
  '#e6550d', // burnt orange
  '#9c9ede', // pale periwinkle
  '#f7b6d2', // light pink
  '#843c39', // oxblood
  '#9edae5', // pale cyan
  '#756bb1', // muted violet
  '#fdae6b', // apricot
];
// Projects with a color chosen by hand rather than taken from the palette above. These are
// reserved: the auto-assignment skips them so nothing else can land on the same hue.
const PROJECT_COLORS = {
  'Georgia Grown Market MSA': '#2ca02c',   // green
};
// User-picked project colors, set on the Graph Colors tab and saved per person
// exactly like the per-person colors (Firestore users/{uid}.graphColors.projects + localStorage). A choice here wins over the pinned
// PROJECT_COLORS and over auto-assignment, so the project reads that color everywhere.
const PROJECT_COLOR_STORE = 'projectColors.v1';
function loadProjectColorConfig(){
  try { return JSON.parse(localStorage.getItem(PROJECT_COLOR_STORE)) || {}; } catch (e) { return {}; }
}
function saveProjectColorConfig(){
  try { localStorage.setItem(PROJECT_COLOR_STORE, JSON.stringify(projectColorConfig)); } catch (e) {}
  queueGraphColorsSave();
}
let projectColorConfig = loadProjectColorConfig();
// Stable per-project colors for the Team Capacity donuts, so one project reads as the same
// color in every person's ring.
const _projColors = {};
let _projColorN = 0;
// Every project name a ring has drawn this session (carve-outs such as Support Tickets aren't in
// PROJECT_ROSTER), so the Graph Colors tab can list them.
const _seenProjects = new Set();
function projectColor(name){
  _seenProjects.add(name);
  if (name in projectColorConfig) return projectColorConfig[name];   // user choice wins
  if (name in PROJECT_COLORS) return PROJECT_COLORS[name];
  if (name in _projColors) return _projColors[name];
  // Skip palette entries already spoken for (a fixed color, a user choice, or an earlier
  // project), so two projects never share a hue while any unused one is left.
  const used = new Set([...Object.values(_projColors), ...Object.values(PROJECT_COLORS),
                        ...Object.values(projectColorConfig)]);
  while (used.size < PROJECT_PALETTE.length && used.has(PROJECT_PALETTE[_projColorN % PROJECT_PALETTE.length])) _projColorN++;
  return (_projColors[name] = PROJECT_PALETTE[_projColorN++ % PROJECT_PALETTE.length]);
}
// Claim a color for every configured project up front, in config order, so the assignment
// never depends on which tab drew first: a project is the same color on the Estimated donuts
// and the Logged donuts, in every person's ring, for the whole session.
PROJECT_ROSTER.forEach(projectColor);

// Fold a { project: hours } map into donut slices: biggest first, with everything past the
// top DONUT_MAX_SLICES rolled into a single "Other projects" slice so small rings stay legible.
const DONUT_MAX_SLICES = 7;
const OTHER_SLICE = 'Other projects';
// Filler slice: the part of a person's monthly capacity no project has claimed yet, so the
// ring reads against the full monthly target instead of only against their own workload.
const FREE_SLICE = 'Unallocated capacity';
// The two synthetic slices get fixed greys and always sort last in the legend.
function sliceColor(label){
  if (label === OTHER_SLICE) return C.sep;
  if (label === FREE_SLICE) return C.disabled;
  return projectColor(label);
}
// Donut rings are drawn on .donut-card, whose background is --panel2 — the slice borders
// must match that surface, not the darker --panel used by the outer cards.
const DONUT_BORDER = C.panel2;
const sliceRank = label => label === FREE_SLICE ? 2 : label === OTHER_SLICE ? 1 : 0;
function donutSlices(map){
  const all = Object.entries(map).filter(([, h]) => h > 0).sort((a, b) => b[1] - a[1]);
  if (all.length <= DONUT_MAX_SLICES + 1) return all.map(([label, hours]) => ({ label, hours }));
  const top = all.slice(0, DONUT_MAX_SLICES).map(([label, hours]) => ({ label, hours }));
  top.push({ label: OTHER_SLICE, hours: all.slice(DONUT_MAX_SLICES).reduce((a, x) => a + x[1], 0) });
  return top;
}

// Repaint every live donut from the current project colors, so a color picked on the Graph
// Colors tab takes effect at once. A full update(): update('none') redraws with Chart.js's
// cached element colors, so the slices kept their old color.
function recolorDonuts(){
  donutCharts.forEach(c => {
    c.data.datasets[0].backgroundColor = c.data.labels.map(sliceColor);
    c.update();
  });
}

// A grid of one donut per person, showing how that person's hours split across projects.
// rows: [{ name, total, slices:[{label, hours}], caption? }] — total is what the ring adds up
// to (the capacity target when a FREE_SLICE is present), caption overrides the line beneath.
// Colors are shared across every ring and set per person on the Graph Colors tab (no legend
// here — hover a slice for its project). Clicking a ring calls onPick(row).
function donutGrid(container, rows, opts){
  const o = opts || {};
  rows = rows.filter(r => r.slices.length);
  if (!rows.length) return;
  container.insertAdjacentHTML('beforeend',
    `<h2 class="section-h">${esc(o.title || 'By project, per person')}</h2>
     ${o.sub ? `<p class="hint donut-sub">${esc(o.sub)}</p>` : ''}
     <div class="donut-grid">${rows.map((r, i) =>
       `<div class="donut-card" data-di="${i}">
          <h4>${esc(r.name)}</h4>
          <div class="donut-box"><canvas id="donut-${i}"></canvas></div>
          <div class="donut-total">${esc(r.caption || `${h2(r.total)} h · ${plural(r.slices.length, 'project')}`)}</div>
        </div>`).join('')}</div>`);
  rows.forEach((r, i) => {
    const el = document.getElementById('donut-' + i);
    if (!el) return;
    const colors = r.slices.map(s => sliceColor(s.label));
    donutCharts.push(new Chart(el, {
      type: 'doughnut',
      data: { labels: r.slices.map(s => s.label),
              datasets: [{ data: r.slices.map(s => r2(s.hours)), backgroundColor: colors,
                           borderColor: DONUT_BORDER, borderWidth: 2 }] },
      options: { responsive: true, maintainAspectRatio: false, cutout: '58%',
        plugins: { legend: { display: false },
          // DOM tooltip: the canvas is far too small to hold Chart.js's own without clipping it.
          tooltip: { enabled: false, external: externalTip, callbacks: {
            title: items => items.length ? items[0].label : '',
            label: ctx => `${h2(ctx.parsed)} h · ${(ctx.parsed / (r.total || 1) * 100).toFixed(0)}% of ${h2(r.total)} h` } } } }
    }));
  });
  // Clicking anywhere on a card opens that person's existing drill-in.
  if (o.onPick) container.querySelectorAll('.donut-card').forEach(c =>
    c.onclick = () => o.onPick(rows[+c.dataset.di]));
}

// The budget bar is drawn as CAP_BLOCKS discrete blocks (10% each): a block lights up for
// every whole 10% of the monthly capacity spent, so the bar can be read as a count.
const CAP_BLOCKS = 10, CAP_BLOCK_PCT = 100 / CAP_BLOCKS;
// True once a project/bucket has spent its whole monthly budget — the gold-tint trigger.
const atCapacity = (hours, cap) => cap > 0 && Number(hours || 0) >= cap;
function capBar(hours, cap){
  if (cap == null) return '';   // only projects with a monthly capacity get a bar
  const pct = cap > 0 ? (hours / cap) * 100 : 0;
  const over = pct > 100;
  const on = Math.max(0, Math.min(CAP_BLOCKS, Math.floor(pct / CAP_BLOCK_PCT)));
  let blocks = '';
  for (let i = 0; i < CAP_BLOCKS; i++) blocks += `<i class="blk${i < on ? ' on' : ''}"></i>`;
  const tone = over ? ' over' : (pct >= 100 ? ' at' : '');
  return `<div class="cap-bar${tone}">
      <div class="track">${blocks}</div>
      <div class="lab"><span>${h2(hours)} / ${h2(cap)} h used · ${pct.toFixed(0)}%${
        over ? ' — over capacity' : (pct >= 100 ? ' — at capacity' : '')}</span></div>
    </div>`;
}
// MSA Project Capacity: open work due in the selected range, per project gid
// ({ hours, left, n }). Built from the estimated project details (the Time Audit's auditDetails)
// by buildDueIndex before the tab renders; null until those details have loaded.
// A task counts when its due date is in range; an open subtask counts against its own due date,
// or its parent's when it has none. `hours` = the full estimates; `left` = what's still to burn
// (estimate less time already tracked on the item, never below 0; a task's unestimated subtasks
// burn it down, as on Team Capacity). `left` is what the projection adds to "hours used" — the
// tracked part of those estimates is already in it.
let dueIndex = null;
// Every open task / subtask on one estimated project detail that is due in [start, end], as
// table rows: { gid, name, context, project, assignee, due, status, est, act, left }. The one
// rule buildDueIndex (the cards) and dueTable (the task lists) both read, so they always agree.
// Unestimated items are included (est 0) so a list can flag them; the totals skip them.
function dueTaskRows(d, start, end) {
  const rows = [];
  const inRange = x => !!x && x >= start && x <= end;
  (d.tasks || []).forEach(t => {
    if (inRange(t.due)) {
      const burn = (t.subtasks || []).filter(s => !s.hours).reduce((a, s) => a + s.actual, 0);
      rows.push({ gid: t.gid, name: t.name, context: '', project: d.name, assignee: t.assignee,
                  due: t.due, status: t.section, est: t.hours, act: r2(t.actual + burn),
                  left: r2(Math.max(0, t.hours - t.actual - burn)) });
    }
    (t.subtasks || []).forEach(s => {
      const due = s.due || t.due;
      // An unestimated subtask's time burns its parent, so it only lists when the parent doesn't.
      if (s.done || !inRange(due) || (!s.hours && inRange(t.due))) return;
      rows.push({ gid: s.gid, name: s.name, context: '', parent: t.name, project: d.name,
                  assignee: s.assignee, due, status: s.section, est: s.hours, act: s.actual,
                  left: r2(Math.max(0, s.hours - s.actual)) });
    });
  });
  return rows.sort((a, b) => a.due.localeCompare(b.due) || a.name.localeCompare(b.name));
}
function buildDueIndex(details, start, end) {
  if (!details) return null;
  const idx = {};
  details.forEach(d => {
    const rows = dueTaskRows(d, start, end).filter(r => r.est > 0);
    idx[d.gid] = { hours: r2(rows.reduce((a, r) => a + r.est, 0)),
                   left: r2(rows.reduce((a, r) => a + r.left, 0)), n: rows.length };
  });
  return idx;
}
// Summed due-in-range work for a list of gids; null while unknown.
function dueFor(gids) {
  if (!dueIndex) return null;
  return gids.reduce((a, g) => {
    const r = dueIndex[g];
    return r ? { hours: r2(a.hours + r.hours), left: r2(a.left + r.left), n: a.n + r.n } : a;
  }, { hours: 0, left: 0, n: 0 });
}
// A capacity card's budget bar with the projection laid in: the same 10 blocks, green for hours
// logged, striped blue (estimated) for the open work due in the range still to burn. A headline
// reads the projected total as a % of capacity and the hours to spare / over (red when over).
// Falls back to the plain capBar until the estimated details have loaded, or with no capacity.
function capProjBar(used, cap, due) {
  if (!due || !(cap > 0)) return capBar(used, cap);
  const proj = r2(used + due.left), slack = r2(cap - proj);
  const usedPct = used / cap * 100, projPct = proj / cap * 100;
  const over = projPct > 100, usedOver = usedPct > 100;
  const fill = (pct, i) => Math.max(0, Math.min(1, (pct - i * CAP_BLOCK_PCT) / CAP_BLOCK_PCT));
  let blocks = '';
  for (let i = 0; i < CAP_BLOCKS; i++) {
    const u = fill(usedPct, i), e = Math.max(0, fill(projPct, i) - u);
    blocks += `<i class="blk"><b class="u" style="width:${(u * 100).toFixed(1)}%"></b>` +
              `<b class="e" style="width:${(e * 100).toFixed(1)}%"></b></i>`;
  }
  const tip = `Hours logged plus the estimated hours still to burn on open tasks and subtasks due in ` +
              `${rangeLabel(dateStart, dateEnd)} (${h2(due.hours)} h estimated in full).`;
  return `<div class="cap-bar proj${over ? ' p-over' : ''}${usedOver ? ' over' : ''}" title="${esc(tip)}">
      <div class="proj-head">
        <span class="proj-v"><b>${projPct.toFixed(0)}%</b> · ${over ? `${h2(-slack)} h over` : `${h2(slack)} h to spare`}</span>
      </div>
      <div class="track">${blocks}</div>
      <div class="lab">
        <span class="proj-key"><i class="sw u"></i>${h2(used)} h logged</span>
        <span class="proj-key"><i class="sw e"></i>${h2(due.left)} h est. due</span>
        <span class="lab-r">${h2(proj)} / ${h2(cap)} h</span>
      </div>
    </div>`;
}
// Today as YYYY-MM-DD in local time (due dates are local calendar days).
function isoToday() {
  const n = new Date();
  return `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, '0')}-${String(n.getDate()).padStart(2, '0')}`;
}
// Whole days from today to an ISO due date (negative = overdue).
function daysUntil(due) {
  return Math.round((Date.parse(due + 'T00:00:00Z') - Date.parse(isoToday() + 'T00:00:00Z')) / 864e5);
}
const shortDate = d => fmtDate(d).replace(/, \d{4}$/, '');
// A due-date cell: the date, in red with "overdue" once it has passed on still-open work.
function dueCell(due) {
  if (!due) return '<span class="muted">—</span>';
  const late = due < isoToday();
  return `<span class="nowrap${late ? ' due-late' : ''}">${esc(shortDate(due))}${late ? ' · overdue' : ''}</span>`;
}
const statusBadge = s => s ? `<span class="badge">${esc(s)}</span>` : `<span class="badge none">${NO_STATUS}</span>`;
// The open work due in a range as an easy-to-scan list (dueTaskRows' rows, or Team Capacity's
// task rows mapped to the same shape). Rows are grouped by urgency — Overdue, Next 7 days,
// Later — each group headed with its count and hours left. Per row: the task with its parent /
// project on a quiet second line, the assignee with their chart color, the due date with how far
// off it is, the status, a burn bar (actual against the estimate), and the hours left.
// opts: { project: show the project on the meta line, assignee: show the Assignee column
// (default on) }. Unestimated rows stay listed, muted, but add nothing to the group totals.
// opts.byDate: one group per due date (headed by the date and how far off it is) instead of the
// urgency groups; the Due column is then dropped, since the heading says it.
function dueTable(rows, opts) {
  const o = Object.assign({ project: false, assignee: true, byDate: false }, opts);
  if (!rows.length) return note(`No open tasks due in ${rangeLabel(dateStart, dateEnd)}.`);
  const cols = (o.assignee ? 6 : 5) - (o.byDate ? 1 : 0);
  const relOf = due => { const n = daysUntil(due);
    return n < 0 ? `<span class="dt-pill late">${-n} d overdue</span>`
      : n === 0 ? '<span class="dt-pill soon">today</span>' : `<span class="dt-rel">in ${plural(n, 'day')}</span>`; };
  const groups = o.byDate
    ? [...new Set(rows.map(r => r.due || ''))].sort((a, b) => (a || '9999').localeCompare(b || '9999')).map(d => ({
        key: d && daysUntil(d) < 0 ? 'late' : 'date',
        title: d ? new Date(d + 'T00:00:00').toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' }) : 'No due date',
        rel: d ? relOf(d) : '', test: (n, r) => (r.due || '') === d }))
    : [
    { key: 'late', title: 'Overdue', test: n => n != null && n < 0 },
    { key: 'soon', title: 'Next 7 days', test: n => n != null && n >= 0 && n < 7 },
    { key: 'later', title: 'Later', test: n => n != null && n >= 7 },
    { key: 'none', title: 'No due date', test: n => n == null },
  ];
  const rowHtml = r => {
    const n = r.due ? daysUntil(r.due) : null;
    const rel = n == null ? '' : n < 0 ? `<span class="dt-pill late">${-n} d overdue</span>`
      : n === 0 ? '<span class="dt-pill soon">today</span>'
      : `<span class="dt-rel">in ${plural(n, 'day')}</span>`;
    const meta = [o.project ? esc(r.project) : '', r.parent ? `↳ ${esc(r.parent)}` : '',
                  r.context ? esc(r.context) : ''].filter(Boolean).join(' · ');
    const est = r.est > 0, pct = est ? Math.min(100, r.act / r.est * 100) : 0, over = est && r.act > r.est;
    return `<tr class="dt-row${est ? '' : ' unest'}">
      <td class="dt-task"><div class="dt-name">${taskLink(r.gid, r.name)}</div>${meta ? `<div class="dt-meta">${meta}</div>` : ''}</td>
      ${o.assignee ? `<td class="dt-who"><i class="dt-dot" style="background:${personColor(r.assignee)}"></i>${esc(r.assignee)}</td>` : ''}
      ${o.byDate ? '' : `<td class="dt-due">${r.due ? `<div>${esc(shortDate(r.due))}</div>${rel}` : '<span class="muted">—</span>'}</td>`}
      <td class="dt-status">${statusBadge(r.status)}</td>
      <td class="dt-prog">${est
        ? `<div class="dt-bar${over ? ' over' : ''}"><i style="width:${pct.toFixed(0)}%"></i></div>
           <div class="dt-hrs">${h2(r.act)} / ${h2(r.est)} h</div>`
        : `<span class="dt-pill none">no estimate</span>${r.act ? `<div class="dt-hrs">${h2(r.act)} h logged</div>` : ''}`}</td>
      <td class="hours dt-left">${est ? h2(r.left) + ' h' : '—'}</td>
    </tr>`;
  };
  const body = groups.map(g => {
    const list = rows.filter(r => g.test(r.due ? daysUntil(r.due) : null, r));
    if (!list.length) return '';
    const left = r2(list.filter(r => r.est > 0).reduce((a, r) => a + r.left, 0));
    return `<tr class="dt-group ${g.key}"><td colspan="${cols}"><span class="dt-gt">${g.title}</span>${g.rel ? ` ${g.rel}` : ''}
        <span class="dt-gs">${plural(list.length, 'task')} · ${h2(left)} h left</span></td></tr>` +
      list.map(rowHtml).join('');
  }).join('');
  return `<table class="tasks due-tasks">
      <thead><tr><th>Task</th>${o.assignee ? '<th>Assignee</th>' : ''}${o.byDate ? '' : '<th>Due</th>'}<th>Status</th>
        <th>Progress</th><th class="hours">Left</th></tr></thead>
      <tbody>${body}</tbody>
    </table>`;
}
// The "due in range" block for a capacity detail page: the projected budget bar (when the
// project has a capacity) and the task list behind it.
function dueSection(rows, used, cap, opts) {
  const est = rows.filter(r => r.est > 0), unest = rows.length - est.length;
  const due = { hours: r2(est.reduce((a, r) => a + r.est, 0)),
                left: r2(est.reduce((a, r) => a + r.left, 0)), n: est.length };
  const people = new Set(est.map(r => r.assignee)).size;
  return `<h2 class="section-h">Due ${esc(rangeLabel(dateStart, dateEnd))} · work to hit capacity</h2>
    <p class="drill-total">${h2(due.left)} h still to burn across ${plural(due.n, 'task')}` +
      ` · ${plural(people, 'person', 'people')} · ${h2(due.hours)} h estimated in full` +
      `${unest ? ` · plus ${plural(unest, 'task')} due with no estimate` : ''}</p>
    ${cap != null ? `<div class="cap-wide">${capProjBar(used, cap, due)}</div>` : ''}
    ${dueTable(rows, opts)}`;
}
// "Updated …" stamps: the server's '2026-11-18 04:13:36 PM' read out as "Updated today at
// 4:13:36 PM" / "yesterday at …" / "Nov 18 at …" (with the year when it isn't this year).
// Anything that doesn't parse is shown as it came.
function fmtUpdated(u) {
  if (!u) return '';
  const [d, t, ap] = String(u).split(' ');
  const [y, mo, da] = (d || '').split('-').map(Number), [hh, mi, se] = (t || '').split(':').map(Number);
  if (!y || !mo || !da || isNaN(hh) || isNaN(mi) || isNaN(se) || !ap) return 'Updated ' + u;
  const time = `${hh % 12 || 12}:${String(mi).padStart(2, '0')}:${String(se).padStart(2, '0')} ${ap.toUpperCase()}`;
  const when = new Date(y, mo - 1, da), now = new Date();
  const day0 = x => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const ago = Math.round((day0(now) - day0(when)) / 864e5);
  const day = ago === 0 ? 'today' : ago === 1 ? 'yesterday'
    : when.toLocaleDateString('en-US', y === now.getFullYear() ? { month: 'short', day: 'numeric' }
                                                               : { month: 'short', day: 'numeric', year: 'numeric' });
  return `Updated ${day} at ${time}`;
}
// A page title's date-range suffix: " (November)" when the range is one whole calendar month
// (with the year when it isn't this year), else " (Nov 3, 2026 – Nov 20, 2026)". Tabs opt in
// with TABS[key].rangeTitle; Team Capacity · Estimated adds it through teamTitle().
function rangeTitle(start, end) {
  const [y, m] = start.split('-').map(Number);
  const last = new Date(y, m, 0).getDate();
  if (start.slice(8) === '01' && end === `${start.slice(0, 8)}${String(last).padStart(2, '0')}`) {
    const month = new Date(y, m - 1, 1).toLocaleDateString('en-US', { month: 'long' });
    return ` (${month}${y === new Date().getFullYear() ? '' : ' ' + y})`;
  }
  return ` (${rangeLabel(start, end)})`;
}
function setCrumbs(items) {
  // items: [{label, fn?}] — entries with fn render as links; the last/plain one is the current page.
  const el = document.getElementById('crumbs');
  if (!el) return;
  el.innerHTML = items.map((it, i) => {
    const last = i === items.length - 1;
    return (last || !it.fn)
      ? `<span class="crumb-cur">${esc(it.label)}</span>`
      : `<a href="#" class="crumb" data-ci="${i}">${esc(it.label)}</a>`;
  }).join('<span class="crumb-sep">›</span>');
  el.querySelectorAll('a.crumb').forEach(a => {
    a.onclick = (e) => { e.preventDefault(); items[+a.dataset.ci].fn(); };
  });
}

// Archived projects (injected by both deploy paths): still listed on the card/list tabs, but
// under their own section and out of the stats above it.
const ARCHIVED = new Set(ARCHIVED_GIDS);
// Rows also carry `archived` from the server, which covers projects archived in Asana
// (picked up from the portfolio after this page was built).
const isArchived = w => !!w.archived || ARCHIVED.has(w.gid);
// Projects left out of both Team Capacity views (TEAM_CAPACITY_EXCLUDE: gids or lower-cased
// names, injected by both deploy paths). Every other tab still reports them.
const TEAM_EXCLUDED = new Set(TEAM_CAPACITY_EXCLUDE);
const teamCapacityExcluded = (gid, name) =>
  TEAM_EXCLUDED.has(gid) || TEAM_EXCLUDED.has((name || '').trim().toLowerCase());

// Which dashboard tab is active; remembered across renders/drill-ins.
let dashTab = 'team';   // Team Capacity is the default tab
// Last Time Audit issue count, so a rebuilt sidebar (detail pages) keeps the nav badge.
let auditBadgeCount = 0;
function navBadge(k){
  if (k !== 'audit' || !auditBadgeCount) return '';
  return `<span class="nav-badge" title="${plural(auditBadgeCount, 'issue')} to review">` +
         `${auditBadgeCount > 99 ? '99+' : auditBadgeCount}</span>`;
}
// Estimated-hours Bar Chart filters, remembered across renders/tab switches.
let estStatusFilter = null;    // Set of enabled status columns; null = show all statuses
// Drop the Unassigned assignee from the chart — on by default (as on Team Capacity); the
// toolbar's "Include Unassigned" box turns it off.
let estHideUnassigned = true;
// Bar-chart drill-in: name of the budget group (e.g. "CMD") whose combined bucket has been
// clicked open into its member projects; null = show the combined bucket. One per chart.
let estDrillGroup = null;
let actualDrillGroup = null;
// Projects unchecked in the "By project" summary tables — hidden from the bar chart above only
// (the table still lists them so they can be re-checked). Keyed by the row's display name.
let estHiddenProjects = new Set();
let actualHiddenProjects = new Set();
// Team Capacity: hide the Unassigned bar by default; toggle remembered across renders.
let teamShowUnassigned = false;
// Team Capacity status-column filter; null = all statuses. Applies to the bars and the drill-in.
let teamStatusFilter = null;
// Team Capacity · Estimated due-date filter: 'range' (the default: due within the dashboard's
// shared date range, dateStart–dateEnd, the same one the Actual-Hours tabs use — so it follows
// the active month), 'any' (no filter) or 'none' (no due date set). A subtask with no due date
// of its own goes by its parent's.
let teamDueMode = 'range';
// Task List: filter to a single assignee (person who logged the time); null = show everyone.
let itemFilterPerson = null;
// Daily Log: filter to a single assignee; null = show everyone. Kept separate from the Task
// List filter so switching between the two tabs doesn't clobber either selection.
let dailyFilterPerson = null;
// Display name behind the PAT (/api/me), so a filter can default to "you". Stays null if the
// lookup fails, which just means the filters open on everyone.
let currentUser = null;
let meKnown = false;   // /api/me has answered (or failed), so currentUser is final
// Whether Daily Log has already applied its "you" default. Set once the tab first has data,
// and by the dropdown, so a deliberate choice is never overwritten later in the session.
let dailyFilterInit = false;
// Daily Log: newest day first by default (a PM reads today's work first); toggled by the
// Order control.
let dailyNewestFirst = true;
// Selected date range (YYYY-MM-DD) for the "Actual Hours" view; shared by the tab and drill-in.
// Defaults to the current calendar month so the dashboard opens on "this month" every time.
function monthRange(now){ const d = now || new Date(), p = n => String(n).padStart(2, '0'),
  y = d.getFullYear(), m = d.getMonth(),
  first = `${y}-${p(m+1)}-01`, last = `${y}-${p(m+1)}-${p(new Date(y, m+1, 0).getDate())}`;
  return [first, last]; }
let [dateStart, dateEnd] = monthRange();
function fmtDate(d){ const [y,m,day]=d.split('-').map(Number); return new Date(y, m-1, day).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}); }
function rangeLabel(s, e){ return fmtDate(s) + ' – ' + fmtDate(e); }
// Company holidays (YYYY-MM-DD) that fall on a weekday but are not worked, so they don't
// count toward the work month. A week with one in it is four days, not five, which pushes the
// pace target down for everyone instead of quietly marking the team behind. Read only by
// workdayProgress. A date on a weekend is harmless — it was never a work day.
// The list is shared and edited on the Holidays page (Settings), stored in Firestore at
// settings/holidays = { days: [{ date, name }] }. DEFAULT_HOLIDAYS is only the starting list,
// used until that doc exists (the first edit seeds it from here).
const DEFAULT_HOLIDAYS = [
  { date: '2025-09-01', name: 'Labor Day' },
  { date: '2026-05-25', name: 'Memorial Day' },
  { date: '2026-07-04', name: 'Independence Day' },
  { date: '2026-09-07', name: 'Labor Day' },
  { date: '2026-11-26', name: 'Thanksgiving' },
  { date: '2026-11-27', name: 'Day after Thanksgiving' },
  { date: '2026-12-24', name: 'Christmas Eve' },
  { date: '2026-12-25', name: 'Christmas Day' },
  { date: '2027-01-01', name: "New Year's Day" },
  { date: '2027-05-31', name: 'Memorial Day' },
  { date: '2027-07-04', name: 'Independence Day' },
  { date: '2027-09-06', name: 'Labor Day' },
  { date: '2027-11-25', name: 'Thanksgiving' },
  { date: '2027-11-26', name: 'Day after Thanksgiving' },
  { date: '2027-12-24', name: 'Christmas Eve' },
  { date: '2027-12-25', name: 'Christmas Day' },
  { date: '2028-01-01', name: "New Year's Day" },
];
// The live list (updated in place from Firestore) and the date set workdayProgress checks.
let holidayList = DEFAULT_HOLIDAYS.slice();
const HOLIDAYS = new Set(holidayList.map(h => h.date));
function setHolidays(list){
  holidayList = list.slice().sort((a, b) => a.date.localeCompare(b.date));
  HOLIDAYS.clear();
  holidayList.forEach(h => HOLIDAYS.add(h.date));
  if (typeof refreshRangeWorkdays === 'function') refreshRangeWorkdays();
}
// How far through the *working* part of the selected range today sits. Mon–Fri minus the
// HOLIDAYS above, so a month's 30 calendar days become ~22 billable ones and a holiday week
// counts four. Today counts as elapsed once it starts, which is the reading a PM wants at a
// glance ("we're 12 of 22 days in").
//   { total, elapsed, left, pct } — pct is 0 before the range opens, 100 once it has closed,
//   and doubles as the share of the monthly target that should already be logged.
function workdayProgress(start, end, today){
  const parse = s => { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d); };
  const iso = d => `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
  const isWork = d => d.getDay() !== 0 && d.getDay() !== 6 && !HOLIDAYS.has(iso(d));
  const s = parse(start), e = parse(end);
  const now = today || new Date();
  const t = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  let total = 0, elapsed = 0;
  for (const d = new Date(s); d <= e; d.setDate(d.getDate() + 1)) {
    if (!isWork(d)) continue;
    total++;
    if (d <= t) elapsed++;
  }
  return { total, elapsed, left: total - elapsed,
           pct: total ? elapsed / total * 100 : 0 };
}
// The date range lives in the sidebar (rangePanel), shared by every tab. A range-based tab's
// toolbar is just its own controls: rangePicker(extra) wraps them in the one .toolbar, and
// returns nothing when the tab has none.
function rangePicker(extra){
  return extra ? `<div class="toolbar">${extra}</div>` : '';
}
// The sidebar's date-range panel, under the nav on every page. The dashboard wires it through
// wireRangeSel (reloads the logged half); a detail page through wireSidebar (re-renders itself).
function rangePanel(){
  return `<div class="side-range">
      <div class="side-range-top"><span class="side-range-h">Date range</span>
        <button class="btn" id="range-go">Apply</button></div>
      <label class="side-range-row"><span>From</span><input type="date" id="d-start" value="${dateStart}"></label>
      <label class="side-range-row"><span>To</span><input type="date" id="d-end" value="${dateEnd}"></label>
      <div class="side-wd" id="side-wd">${rangeWorkdaysHtml(dateStart, dateEnd)}</div>
    </div>`;
}
// Work days (Mon–Fri less HOLIDAYS) in each month the range touches, clipped to the range, with
// how many are still ahead — the denominator behind every "workable" / target line.
function rangeWorkdaysHtml(start, end){
  if (!start || !end || start > end) return '';
  const rows = [], months = [];
  let [y, m] = start.split('-').map(Number);
  for (let guard = 0; guard < 24; guard++) {
    const mm = String(m).padStart(2, '0');
    const last = new Date(y, m, 0).getDate();
    const ms = `${y}-${mm}-01`, me = `${y}-${mm}-${String(last).padStart(2, '0')}`;
    if (ms > end) break;
    const s = ms < start ? start : ms, e = me > end ? end : me;
    const wp = workdayProgress(s, e);
    const name = new Date(y, m - 1, 1).toLocaleString('en-US', { month: 'short', year: 'numeric' });
    months.push({ name, short: new Date(y, m - 1, 1).toLocaleString('en-US', { month: 'short' }) });
    rows.push(`<div class="side-wd-row"><span>${name}</span>` +
      `<span class="side-wd-n">${wp.total}${wp.left && wp.left < wp.total ? ` <span class="side-wd-left">· ${wp.left} left</span>` : ''}</span></div>`);
    if (++m > 12) { m = 1; y++; }
  }
  const all = workdayProgress(start, end);
  const first = months[0], lastM = months[months.length - 1];
  const span = months.length === 1 ? first.name
             : `${first.name.slice(-4) === lastM.name.slice(-4) ? first.short : first.name} – ${lastM.name}`;
  const pct = all.pct.toFixed(0);
  return `<div class="side-wd-top"><span class="side-range-h">Work days left</span><span class="side-wd-span">${esc(span)}</span></div>
    <div class="side-wd-head">
      <span class="side-wd-big">${all.left}</span>
      <span class="side-wd-of">of ${all.total}</span>
    </div>
    <div class="side-wd-bar"><i style="width:${pct}%"></i></div>
    <div class="side-wd-foot"><span><b class="side-wd-pct">${pct}%</b> through</span><span><b>${all.elapsed}</b> ${all.elapsed === 1 ? 'workday' : 'workdays'} done</span></div>` +
    (months.length > 1 ? `<div class="side-wd-months">${rows.join('')}</div>` : '');
}
function refreshRangeWorkdays(){
  const el = document.getElementById('side-wd');
  if (!el) return;
  const s = document.getElementById('d-start'), e = document.getElementById('d-end');
  el.innerHTML = rangeWorkdaysHtml(s ? s.value : dateStart, e ? e.value : dateEnd);
}
document.addEventListener('input', ev => {
  if (ev.target && (ev.target.id === 'd-start' || ev.target.id === 'd-end')) refreshRangeWorkdays();
});
// Sidebar labels stay short (they read under their section heading); the page <h1> spells
// out which half of the dashboard you're on, because several tabs share a short label.
// Every tab carries a one-line `sub` so no page opens without saying what it shows.
const TABS = {
  team: { icon:'users', label:'Team Capacity', title:'Creative Team · Estimated Hours' },   // no sub line, by request
  estproj: { icon:'chart-column', label:'Bar Chart', title:'Projects · Estimated' },
  gantt: { icon:'chart-gantt', label:'Gantt (WIP)', title:'Gantt (WIP) · Estimated' },
  teamactual: { icon:'users', label:'Logged Time', title:'Logged Time', rangeTitle:true },
  capacity: { icon:'gauge', label:'MSA Project Capacity', title:'MSA Project Capacity · Logged' },
  actualproj: { icon:'chart-column', label:'Bar Chart', title:'Projects · Logged' },
  actualdaily: { icon:'calendar-days', label:'Daily Log', title:'Daily Log · Logged' },
  audit: { icon:'triangle-alert', label:'Illegal Time', title:'Illegal Time · Logged' },
  settings: { icon:'settings', label:'Settings', title:'Settings' },
};
// Sidebar groups: estimated/planned views vs. logged-hours & progress views. `tone` picks the
// section's accent — 'est' = blue, 'act' = green, omitted for neutral (Settings).
const NAV_SECTIONS = [
  { title: 'Estimated Hours', tone: 'est', tabs: ['team', 'estproj', 'gantt'] },
  { title: 'Actual Hours', tone: 'act', tabs: ['teamactual', 'capacity', 'actualproj', 'actualdaily', 'audit'] },
  { title: '', tabs: ['settings'] },   // untitled: one item, under a divider
];

// Lucide icons (https://lucide.dev, ISC license; the set shadcn/ui uses), inlined as SVG path data
// so there is no extra dependency. Draw one with icon(name): 24x24, stroke = currentColor, so it
// takes the color of the text around it. To add one, copy its inner SVG from lucide.dev.
const ICONS = {
  users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
  'chart-column': '<path d="M3 3v16a2 2 0 0 0 2 2h16"/><path d="M18 17V9"/><path d="M13 17V5"/><path d="M8 17v-3"/>',
  'chart-gantt': '<path d="M3 3v16a2 2 0 0 0 2 2h16"/><path d="M7 6h8"/><path d="M12 11h6"/><path d="M9 16h6"/>',
  gauge: '<path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/>',
  'list-checks': '<path d="m3 17 2 2 4-4"/><path d="m3 7 2 2 4-4"/><path d="M13 6h8"/><path d="M13 12h8"/><path d="M13 18h8"/>',
  'calendar-days': '<rect width="18" height="18" x="3" y="4" rx="2"/><path d="M8 2v4"/><path d="M16 2v4"/><path d="M3 10h18"/><path d="M8 14h.01"/><path d="M12 14h.01"/><path d="M16 14h.01"/><path d="M8 18h.01"/><path d="M12 18h.01"/><path d="M16 18h.01"/>',
  'triangle-alert': '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
  settings: '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
  palette: '<circle cx="13.5" cy="6.5" r=".5" fill="currentColor"/><circle cx="17.5" cy="10.5" r=".5" fill="currentColor"/><circle cx="8.5" cy="7.5" r=".5" fill="currentColor"/><circle cx="6.5" cy="12.5" r=".5" fill="currentColor"/><path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c.926 0 1.648-.746 1.648-1.688 0-.437-.18-.835-.437-1.125-.29-.289-.438-.652-.438-1.125a1.64 1.64 0 0 1 1.668-1.668h1.996c3.051 0 5.555-2.503 5.555-5.554C21.965 6.012 17.461 2 12 2z"/>',
  'log-out': '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" x2="9" y1="12" y2="12"/>',
  'zoom-in': '<circle cx="11" cy="11" r="8"/><line x1="21" x2="16.65" y1="21" y2="16.65"/><line x1="11" x2="11" y1="8" y2="14"/><line x1="8" x2="14" y1="11" y2="11"/>',
  'zoom-out': '<circle cx="11" cy="11" r="8"/><line x1="21" x2="16.65" y1="21" y2="16.65"/><line x1="8" x2="14" y1="11" y2="11"/>',
  scan: '<path d="M3 7V5a2 2 0 0 1 2-2h2"/><path d="M17 3h2a2 2 0 0 1 2 2v2"/><path d="M21 17v2a2 2 0 0 1-2 2h-2"/><path d="M7 21H5a2 2 0 0 1-2-2v-2"/>',
  'chevrons-up-down': '<path d="m7 15 5 5 5-5"/><path d="m7 9 5-5 5 5"/>',
  'chevrons-down-up': '<path d="m7 20 5-5 5 5"/><path d="m7 4 5 5 5-5"/>',
  'chart-pie': '<path d="M21 12c.552 0 1.005-.449.95-.998a10 10 0 0 0-8.953-8.951c-.55-.055-.998.398-.998.95v8a1 1 0 0 0 1 1z"/><path d="M21.21 15.89A10 10 0 1 1 8 2.83"/>',
};
function icon(name, cls) {
  return ICONS[name] ? `<svg class="ic${cls ? ' ' + cls : ''}" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]}</svg>` : '';
}
// Shared left nav, reused by the dashboard and the drill-in detail pages so the
// sidebar always stays put. The active item tracks the last-opened tab (dashTab).
function sidebarHtml() {
  return `<aside class="side-col"><nav class="sidebar">
      <div class="brand">Creative Hours</div>
      ${rangePanel()}
      ${NAV_SECTIONS.map(sec =>
        `<div class="nav-sec${sec.tone ? ' ' + sec.tone : ''}${sec.title ? '' : ' plain'}">` +
          (sec.title ? `<div class="nav-section">${sec.title}</div>` : '') + '<div class="nav-group">' +
          sec.tabs.map(k => `<a href="#" class="nav-item${k === dashTab ? ' active' : ''}" data-tab="${k}">${icon(TABS[k].icon)}<span class="nav-l">${TABS[k].label}</span>${navBadge(k)}</a>`).join('') +
        '</div></div>'
      ).join('')}
    </nav><div id="side-user-slot">${sideUserHtml()}</div></aside>`;
}
// Wire nav clicks. onSwitch (dashboard) switches tab in place; on a detail page we
// set the tab and navigate home, where the dashboard renders it.
function wireSidebar(onSwitch) {
  document.querySelectorAll('.nav-item').forEach(a => {
    a.onclick = (e) => {
      e.preventDefault();
      dashTab = a.dataset.tab;
      if (onSwitch) onSwitch(); else location.hash = '';
    };
  });
  // On a detail page, Apply re-renders the page for the new range (the dashboard rewires the
  // button itself in wireRangeSel). A reversed pair is swapped.
  if (!onSwitch) {
    const s0 = document.getElementById('d-start'), e0 = document.getElementById('d-end'),
          go = document.getElementById('range-go');
    if (!go) return;
    const apply = () => {
      if (!s0.value || !e0.value) return;
      [dateStart, dateEnd] = s0.value <= e0.value ? [s0.value, e0.value] : [e0.value, s0.value];
      route();
    };
    go.onclick = apply;
    [s0, e0].forEach(inp => inp.onkeydown = ev => { if (ev.key === 'Enter') apply(); });
  }
}

function loggedCard(w) {
  const c = document.createElement('div');
  c.className = 'card logged';
  c.innerHTML = `<h3>${esc(w.name)}</h3>
    <div class="stats">
      <div class="stat"><div class="n">${h2(w.hours)}</div><div class="l">Hours Logged</div></div>
      <div class="stat"><div class="n">${w.nentries}</div><div class="l">Time Entries</div></div>
      <div class="stat"><div class="n">${w.completed}</div><div class="l">Completed Tasks</div></div>
    </div>`;
  c.onclick = () => { location.hash = '#/logged/' + w.gid; };
  return c;
}

// The headline of a capacity card: hours remaining (or over) large, in the logged accent (red
// when over), with "used of capacity" as one quiet line under it.
function capHero(used, cap) {
  const left = cap - used, over = left < 0;
  return `<div class="cap-hero${over ? ' over' : ''}">
      <div class="cap-big"><span class="n">${h2(Math.abs(left))}</span><span class="u">h ${over ? 'over' : 'remaining'}</span></div>
      <div class="cap-of"><b>${h2(used)}</b> used of <b>${h2(cap)}</b> <span class="cap-l">h/mo capacity</span></div>
    </div>`;
}

function capCard(w) {
  // All logged hours count against a project's monthly capacity.
  const used = Number(w.hours || 0), cap = Number(w.cap || 0);
  const c = document.createElement('div');
  c.className = 'card logged' + (atCapacity(used, cap) ? ' at-cap' : '');
  c.innerHTML = `<h3>${esc(w.name)}${w.kind ? ` <span class="grp-tag">${esc(w.kind)}</span>` : ''}</h3>
    ${capHero(used, cap)}
    ${w.gid ? capProjBar(used, cap, dueFor([w.gid])) : capBar(used, cap)}`;
  c.onclick = () => { location.hash = '#/logged/' + w.gid; };
  return c;
}

// A CARVE_OUTS budget: capacity is the matching tasks' estimated hours, usage is what was
// logged to them. Opens its own page, which lists only the matching tasks.
function carveCard(w) {
  // Its section heading already says what kind it is, so no kind tag; a whole-board carve-out
  // (empty match) is its own source, so no "from" tag either.
  // gid: null — a carve-out is only some of a board's tasks, so no whole-board due-date line.
  const c = capCard(Object.assign({}, w, { kind: null, gid: null }));
  if (w.match) c.querySelector('h3').insertAdjacentHTML('beforeend',
    ` <span class="grp-tag">from ${esc(w.source_name)}</span>`);
  // A whole-engagement total (config "total", e.g. 120 h): its own progress block under the
  // monthly bar — every hour logged to date against the total. Not part of the capacity.
  if (w.total) {
    const done = Number(w.lifetime || 0), tot = Number(w.total), pct = tot > 0 ? done / tot * 100 : 0;
    const over = done > tot;
    c.insertAdjacentHTML('beforeend', `<div class="eng${over ? ' over' : ''}" title="All hours logged to date against the total budget — separate from the monthly capacity above">
        <div class="eng-head"><span class="eng-l">Total budget</span>
          <span class="eng-v"><b>${h2(done)}</b> / ${h2(tot)} h · ${pct.toFixed(0)}%</span></div>
        <div class="eng-bar"><i style="width:${Math.min(100, pct).toFixed(1)}%"></i></div>
        <div class="eng-foot">${over ? `${h2(done - tot)} h over the total budget` : `${h2(tot - done)} h left of the total budget`}</div>
      </div>`);
  }
  c.querySelector('.cap-l').textContent = 'h capacity';
  // Capacity is the estimate less time already logged before the range. Show that sum in the
  // bar's footer (right-aligned), so every card keeps the same shape.
  // A fixed lifetime budget ("budget") counts down instead: total less everything logged before.
  const lab = c.querySelector('.cap-bar .lab');
  const base = w.budget != null ? `${h2(w.budget)} total` : `${h2(w.estimated)} est${w.dueCap ? '. due' : ''}`;
  if (lab) lab.insertAdjacentHTML('beforeend', w.prior > 0
    ? `<span class="lab-r">${base} − ${h2(w.prior)} before ${fmtDate(dateStart).replace(/, \d{4}$/, '')}</span>`
    : `<span class="lab-r">${base}</span>`);
  c.onclick = () => { location.hash = '#/carve/' + encodeURIComponent(w.name); };
  return c;
}

// Roll up a budget group's member projects (from the current Hours-Logged data)
// into one combined bucket: summed hours, plus the per-member rows. Pass the carve-out
// summaries to also fold in the group's `carves` (MSA Project Capacity and the group page
// only — elsewhere those hours stay with their source board, so they'd count twice).
function buildGroupSummary(g, jd, carves) {
  const members = g.gids.map(gid => jd.find(w => w.gid === gid)).filter(Boolean);
  (g.carves || []).forEach(n => {
    const w = (carves || []).find(c => c.name === n);
    if (w) members.push({ gid: null, carve: w.name, name: `${w.name} · ${w.source_name}`,
                          hours: w.hours, nentries: w.nentries, updated: w.updated });
  });
  return {
    name: g.name, cap: g.cap, kind: g.kind, wide: !!g.wide, members,
    hours: members.reduce((a, w) => a + (w.hours || 0), 0),
    nentries: members.reduce((a, w) => a + (w.nentries || 0), 0),
    updated: members.length ? members[0].updated : '',
  };
}

function groupCard(g) {
  // Combined monthly bucket shared by several projects; all logged hours count.
  const used = Number(g.hours || 0), cap = Number(g.cap || 0);
  const c = document.createElement('div');
  c.className = 'card logged grp-card' + (g.wide ? ' wide' : '') + (atCapacity(used, cap) ? ' at-cap' : '');
  const rows = g.members.map(m =>
    `<div class="grp-row" data-href="${m.carve ? '#/carve/' + encodeURIComponent(m.carve) : '#/logged/' + m.gid}" title="Open ${esc(m.name)}">
       <span class="grp-name">${esc(m.name)}</span>
       <span class="grp-h">${h2(m.hours)} h</span>
     </div>`).join('') || '<div class="grp-row"><span class="grp-name muted">No member data in range.</span></div>';
  c.innerHTML = `<h3>${esc(g.name)} <span class="grp-tag">combined bucket</span></h3>
    ${capHero(used, cap)}
    ${capProjBar(used, cap, dueFor(g.members.filter(m => m.gid).map(m => m.gid)))}
    <div class="grp-members">${rows}</div>
    <div class="go">Open bucket · hours by project →</div>`;
  // Each member row opens that project's own Hours-Logged detail (or a carve-out's page); the
  // card itself opens the bucket's own page, where every member sits in one chart.
  c.querySelectorAll('.grp-row[data-href]').forEach(r =>
    r.onclick = (e) => { e.stopPropagation(); location.hash = r.dataset.href; });
  c.onclick = () => { location.hash = '#/grp/' + encodeURIComponent(g.name); };
  return c;
}

// ---- Sign-in (both builds) ----
// Google first, on PLANNING_DOMAINS. The user's Asana token is kept in Firestore at
// users/{uid}.asanaPat — readable only by that user (Firestore rules) — so it's entered once per
// person, not per browser. First sign-in, or a saved token Asana now rejects, prompts for it.
// The token then goes to the data layer: on GitHub Pages it stays in the browser
// (window.__useToken, defined by the static build); locally it's POSTed to the server's
// /api/token, which uses it for every Asana call. Signing in with Google here also signs the
// user in to "Not this month" planning (same Firebase app, see plan below).
const PAT_HELP = 'Create one in Asana → My Settings → Apps → Manage developer apps → Personal access tokens.';
async function useToken(tok){
  if (window.__useToken) return window.__useToken(tok);
  const r = await fetch('/api/token', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                        body: JSON.stringify({ token: tok }) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || ('Server ' + r.status));
  return j;
}
// Company Google accounts only (PLANNING_DOMAINS; the Firestore rules enforce the same list).
const domainOk = email => PLANNING_DOMAINS.some(d => (email || '').toLowerCase().endsWith('@' + d));
const onDomain = u => !!u && domainOk(u.email);
const DOMAIN_TEXT = PLANNING_DOMAINS.map(d => '@' + d).join(' or ');
// Google's account chooser can only be narrowed to one domain, so hint it only when there's one.
const signInParams = () => Object.assign({ prompt: 'select_account' },
  PLANNING_DOMAINS.length === 1 ? { hd: PLANNING_DOMAINS[0] } : {});
// The Google user once Firebase has restored any earlier sign-in (null if none).
function authUser(){
  const { A, auth } = plan.fb;
  return new Promise(res => {
    const off = A.onAuthStateChanged(auth, u => { off(); res(u); });
    setTimeout(() => res(auth.currentUser), 5000);
  });
}
async function savedPat(u){
  const { F, db } = plan.fb;
  const snap = await F.getDoc(F.doc(db, 'users', u.uid));
  const d = snap.exists() ? snap.data() : {};
  // Same doc carries the person's theme and Graph Colors; apply them as soon as we know who they are.
  adoptCustomTheme(d.customTheme);
  if (d.accentTheme) { applyTheme(d.accentTheme); cacheTheme(); }
  adoptGraphColors(d.graphColors);
  return d.asanaPat || null;
}
async function storePat(u, tok, me){
  const { F, db } = plan.fb;
  await F.setDoc(F.doc(db, 'users', u.uid),
    { asanaPat: tok, asanaName: me.name || '', email: u.email, updatedAt: F.serverTimestamp() },
    { merge: true });
}
// Who's signed in is shown in the sidebar's account card (sideUserHtml), which carries the one
// Sign out button. signedInAs is the name the sign-in reported (the Asana token owner).
let signedInAs = null;
function showSignout(who){ signedInAs = who || null; refreshSideUser(); }
function hideSignout(){ signedInAs = null; refreshSideUser(); }
// The account card under the sidebar: Google photo (else initials), name (the Google account's, else the Asana
// token owner's), email, and Sign out (doLogout: Google and the Asana token both).
function sideUserHtml(){
  const u = plan.user;
  const name = (u && (u.displayName || u.email)) || signedInAs || currentUser || '';
  if (!window.__authed || !name || name === 'Signed in') return '';
  const email = u && u.email && u.email !== name ? u.email : '';
  const initials = name.split(' ').filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join('');
  // The Google profile picture when there is one (initials only as the fallback).
  const photo = u && /^https:[/][/]/.test(u.photoURL || '') ? u.photoURL : '';
  return `<div class="side-user">
      <span class="su-av${photo ? ' has-photo' : ''}" aria-hidden="true"><b class="pr-ini">${esc(initials)}</b>${photo
        ? `<img src="${esc(photo)}" alt="" referrerpolicy="no-referrer" onerror="this.parentNode.classList.remove('has-photo');this.remove()">` : ''}</span>
      <span class="su-t"><b title="${esc(name)}">${esc(name)}</b>${email ? `<small title="${esc(email)}">${esc(email)}</small>` : ''}</span>
      <button class="su-out" data-signout title="Sign out" aria-label="Sign out">${icon('log-out')}</button>
    </div>`;
}
function refreshSideUser(){
  const el = document.getElementById('side-user-slot');
  if (el) el.innerHTML = sideUserHtml();
}
document.addEventListener('click', e => { if (e.target.closest('[data-signout]')) doLogout(); });
// The last load's data, kept in this browser so the dashboard opens instantly on it while a
// fresh load runs (renderDashboard). Per browser, never shared; cleared on sign-out.
const SNAP_KEY = 'dashSnapshot.v1';
const SNAP_MAX_AGE = 7 * 864e5;   // older than a week isn't worth showing, even briefly
// A browser reload (F5, Ctrl+R, the toolbar button, or the Refresh button, which just reloads)
// is a full refresh: renderDashboard re-reads Asana behind a cover. Read once per document and
// consumed by the first dashboard render, so hash navigation back to it doesn't re-trigger it.
let pageReloaded = (() => {
  try { const n = performance.getEntriesByType('navigation')[0]; return !!n && n.type === 'reload'; }
  catch (e) { return false; }
})();
function readSnapshot(){
  try {
    const s = JSON.parse(localStorage.getItem(SNAP_KEY) || 'null');
    return s && s.v === 1 && Date.now() - s.at < SNAP_MAX_AGE ? s : null;
  } catch (e) { return null; }
}
function dropSnapshot(){ try { localStorage.removeItem(SNAP_KEY); } catch (e) {} }
function doLogout(){
  dropSnapshot();
  if (window.__dropToken) window.__dropToken();
  // Remove this tab's presence doc while still signed in, then sign out.
  if (plan.fb) presenceStop().finally(() => plan.fb.A.signOut(plan.fb.auth));
  destroyCharts();
  location.hash = '';
  renderLogin();
}
function loginStart(me){
  window.__authed = true;
  showSignout(me && (me.name || me.email) || 'Signed in');
  route();
}
function loginCard(inner){
  window.__authed = false; hideSignout();
  app.innerHTML = `<div class="login"><div class="login-card"><h1>Asana Dashboard</h1>${inner}</div></div>`;
}
// step: 'google' (choose sign-in) · 'token' (signed in with Google, needs an Asana token) ·
// 'legacy' (token only: kept in this browser on Pages, in the server's memory locally).
function renderLogin(err, step){
  step = step || 'google';
  const errHtml = err ? `<p class="login-err">${esc(err)}</p>` : '';
  if (step === 'google') {
    loginCard(`<p class="sub">Sign in with your ${esc(DOMAIN_TEXT)} Google account.</p>${errHtml}
      <button class="btn" id="g-in">Sign in with Google</button>
      <p class="login-note center"><a href="#" id="use-pat">Use an Asana token without Google</a></p>`);
    document.getElementById('g-in').onclick = googleSignIn;
    document.getElementById('use-pat').onclick = ev => { ev.preventDefault(); renderLogin(null, 'legacy'); };
    return;
  }
  const u = step === 'token' && plan.fb ? plan.fb.auth.currentUser : null;
  const browser = !!window.__browserToken;
  loginCard(step === 'token'
    ? `<p class="sub">Signed in as <strong>${esc(u ? u.email : '')}</strong>. Paste your Asana Personal Access
         Token once — it's saved to your account, so you won't be asked again. ${PAT_HELP}</p>
       <input type="password" id="pat" placeholder="Paste your Asana PAT" autocomplete="off" spellcheck="false">
       ${errHtml}<button class="btn" id="connect">Save and connect</button>
       <p class="login-note">Stored in the dashboard's Firestore database, readable only by your Google account.
         <a href="#" id="switch">Use a different Google account</a></p>`
    : `<p class="sub">Connect with a Personal Access Token. ${PAT_HELP}</p>
       <input type="password" id="pat" placeholder="Paste your Asana PAT" autocomplete="off" spellcheck="false">
       ${browser ? '<label class="remember"><input type="checkbox" id="remember"> Remember on this device</label>' : ''}
       ${errHtml}<button class="btn" id="connect">Connect</button>
       <p class="login-note">${browser ? 'Your token is stored only in this browser and sent directly to Asana over HTTPS.'
                                       : 'Your token is kept in the local server\u2019s memory until it restarts.'}
         <a href="#" id="switch">Sign in with Google instead</a></p>`);
  const inp = document.getElementById('pat'), go = document.getElementById('connect');
  document.getElementById('switch').onclick = async ev => {
    ev.preventDefault();
    if (step === 'token' && plan.fb) await plan.fb.A.signOut(plan.fb.auth);
    renderLogin(null, 'google');
  };
  const submit = async () => {
    const tok = inp.value.trim(); if (!tok) return;
    go.disabled = true; go.textContent = 'Connecting…';
    let me;
    try { me = await useToken(tok); }
    catch (e) { return renderLogin(e && e.message || String(e), step); }
    if (step === 'token') {
      try { await storePat(plan.fb.auth.currentUser, tok, me); }
      catch (e) { return renderLogin('Could not save your token: ' + e.message, step); }
    } else if (browser) {
      window.__browserToken.save(tok, document.getElementById('remember').checked);
    }
    location.hash = ''; loginStart(me);
  };
  go.onclick = submit;
  inp.onkeydown = ev => { if (ev.key === 'Enter') submit(); };
  inp.focus();
}
// Signed in with Google: use the saved Asana token, or ask for one.
async function afterGoogle(u){
  loginCard('<p class="sub">Signing in…</p>');
  let tok;
  try { tok = await timed('sign-in: read saved Asana token (Firestore)', savedPat(u)); }
  catch (e) { return renderLogin('Could not read your saved token: ' + e.message, 'token'); }
  if (!tok) return renderLogin(null, 'token');
  try { loginStart(await timed('sign-in: Asana accepts the token', useToken(tok))); }
  catch (e) { renderLogin('Your saved Asana token no longer works — paste a new one.', 'token'); }
}
async function googleSignIn(){
  if (!plan.fb) { plan.status = 'off'; await planInit(); }
  if (!plan.fb) return renderLogin(plan.error || 'Google sign-in is unavailable.');
  const { A, auth } = plan.fb;
  const provider = new A.GoogleAuthProvider();
  provider.setCustomParameters(signInParams());
  try {
    const r = await A.signInWithPopup(auth, provider);
    if (!onDomain(r.user)) { await A.signOut(auth); return renderLogin(`Use your ${DOMAIN_TEXT} Google account.`); }
    afterGoogle(r.user);
  } catch (e) {
    if (e.code !== 'auth/popup-closed-by-user' && e.code !== 'auth/cancelled-popup-request')
      renderLogin('Google sign-in failed: ' + e.message);
  }
}
async function bootAuth(){
  loginCard('<p class="sub">Signing in…</p>');
  await timed('sign-in: load Google sign-in code', planInit());
  const u = plan.fb ? await timed('sign-in: restore Google session', authUser()) : null;
  dbg(u ? 'sign-in: Google session found' : 'sign-in: no Google session (login screen)');
  if (u && onDomain(u)) return afterGoogle(u);
  if (u) { await plan.fb.A.signOut(plan.fb.auth); return renderLogin(`Use your ${DOMAIN_TEXT} Google account.`); }
  // A token-only sign-in from an earlier visit (GitHub Pages) still works.
  const saved = window.__browserToken && window.__browserToken.load();
  if (saved) {
    try { return loginStart(await useToken(saved)); }
    catch (e) { if (window.__dropToken) window.__dropToken(); }
  }
  if (plan.fb) renderLogin();
  else renderLogin('Google sign-in is unavailable right now — connect with a token instead.', 'legacy');
}

// ---- "Not this month" planning (MSA Project Capacity) ----
// Capacity cards the team has dragged out of a month, shared live through Firestore:
// doc capacity/{YYYY-MM} = { out: { <card id>: { by, email, at } } }. Card ids are
// 'grp:<group name>', 'p:<project gid>' or 'carve:<carve-out name>'. Reading or writing needs a
// Google sign-in on PLANNING_DOMAINS — enforced by the Firestore rules, not just here. The SDK is
// imported lazily (ES modules from gstatic) the first time MSA Project Capacity opens.
const FIREBASE_SDK = 'https://www.gstatic.com/firebasejs/10.12.2/';
const plan = { status: 'off', fb: null, user: null, month: null, watching: null, unsub: null,
               out: {}, error: null, onChange: null,
               // Card order on MSA Project Capacity, shared by everyone and not per month:
               // doc layout/capacity = { order: [card id, …], by, at }.
               order: [], unsubOrder: null, dragId: null,
               // Capacity overrides, shared by everyone: doc settings/capacity =
               // { caps: { 'p:<gid>' | 'grp:<group>': hours }, by, at }. A card id missing from
               // caps uses the configured cap from PROJECTS / GROUPS.
               caps: {}, unsubCaps: null, editingCaps: false,
               // Section overrides, shared by everyone: doc settings/kinds = { kinds: { <card id>:
               // kind } } ('' = MSA projects). Dragging a budgeted card into another section of MSA
               // Project Capacity sets it; a card missing from kinds uses its configured kind.
               kinds: {}, unsubKinds: null,
               // Shared holiday list (settings/holidays). holidaysSaved = the doc exists yet.
               unsubHolidays: null, holidaysSaved: false,
               // Gantt plan (doc settings/gantt), see the gantt object below.
               unsubGantt: null };
// The monthly capacity for a card id: the shared override if there is one, else `fallback`.
function capOverride(id, fallback){ return id in plan.caps ? plan.caps[id] : fallback; }
function planChanged(){ refreshSideUser(); if (plan.onChange) plan.onChange(); }
async function planInit(){
  if (plan.fb || plan.status === 'loading') return;
  plan.status = 'loading';
  try {
    const [app, A, F] = await Promise.all(['firebase-app.js', 'firebase-auth.js', 'firebase-firestore.js']
      .map(f => import(FIREBASE_SDK + f)));
    // The static build's login may already have started Firebase; reuse that app.
    const fapp = app.getApps().length ? app.getApp() : app.initializeApp(FIREBASE_CONFIG);
    plan.fb = { A, F, auth: A.getAuth(fapp), db: F.getFirestore(fapp) };
    // If restoring a previous sign-in is slow, offer the button anyway rather than sit on
    // "Connecting…"; onAuthStateChanged still signs the user in when it lands.
    setTimeout(() => { if (plan.status === 'loading') { plan.status = 'out'; planChanged(); } }, 4000);
    A.onAuthStateChanged(plan.fb.auth, user => {
      if (user && !domainOk(user.email)) {
        plan.error = `Sign in with your ${DOMAIN_TEXT} Google account.`;
        A.signOut(plan.fb.auth);
        return;
      }
      plan.user = user;
      plan.status = user ? 'in' : 'out';
      if (user) plan.error = null;
      planWatch(plan.month);
      if (user) presenceStart(); else presenceStop();
      planChanged();
    });
  } catch (e) {
    plan.status = 'error';
    plan.error = 'Planning is unavailable: ' + (e && e.message || e);
    planChanged();
  }
}
// Follow one month's doc. Called on every capacity render; a no-op unless the month changed.
function planWatch(month){
  if (month) plan.month = month;
  month = plan.month;
  if (!plan.fb || plan.status !== 'in') {
    if (plan.unsub) plan.unsub();
    if (plan.unsubOrder) plan.unsubOrder();
    if (plan.unsubCaps) plan.unsubCaps();
    plan.unsub = null; plan.watching = null; plan.out = {};
    plan.unsubOrder = null; plan.order = [];
    plan.unsubCaps = null; plan.caps = {}; plan.editingCaps = false;
    if (plan.unsubKinds) plan.unsubKinds();
    plan.unsubKinds = null; plan.kinds = {};
    if (plan.unsubHolidays) plan.unsubHolidays();
    plan.unsubHolidays = null; plan.holidaysSaved = false;
    if (plan.unsubGantt) plan.unsubGantt();
    plan.unsubGantt = null; gantt.headings = {}; gantt.loose = {}; gantt.loaded = false;
    return;
  }
  if (!plan.unsubHolidays) {
    const { F, db } = plan.fb;
    plan.unsubHolidays = F.onSnapshot(F.doc(db, 'settings', 'holidays'), snap => {
      plan.holidaysSaved = snap.exists();
      setHolidays(plan.holidaysSaved ? (snap.data().days || []) : DEFAULT_HOLIDAYS);
      planChanged();
    }, err => {
      plan.error = 'Could not read holidays: ' + err.message;
      planChanged();
    });
  }
  if (!plan.unsubCaps) {
    const { F, db } = plan.fb;
    plan.unsubCaps = F.onSnapshot(F.doc(db, 'settings', 'capacity'), snap => {
      plan.caps = (snap.exists() && snap.data().caps) || {};
      planChanged();
    }, err => {
      plan.caps = {};
      plan.error = 'Could not read capacity settings: ' + err.message;
      planChanged();
    });
  }
  if (!plan.unsubKinds) {
    const { F, db } = plan.fb;
    plan.unsubKinds = F.onSnapshot(F.doc(db, 'settings', 'kinds'), snap => {
      plan.kinds = (snap.exists() && snap.data().kinds) || {};
      planChanged();
    }, err => {
      plan.kinds = {};
      plan.error = 'Could not read the card sections: ' + err.message;
      planChanged();
    });
  }
  if (!plan.unsubOrder) {
    const { F, db } = plan.fb;
    plan.unsubOrder = F.onSnapshot(F.doc(db, 'layout', 'capacity'), snap => {
      plan.order = (snap.exists() && snap.data().order) || [];
      planChanged();
    }, err => {
      plan.order = [];
      plan.error = 'Could not read the card order: ' + err.message;
      planChanged();
    });
  }
  if (!plan.unsubGantt) {
    const { F, db } = plan.fb;
    plan.unsubGantt = F.onSnapshot(F.doc(db, ...GANTT_DOC), snap => {
      gantt.headings = (snap.exists() && snap.data().headings) || {};
      gantt.loose = (snap.exists() && snap.data().loose) || {};
      gantt.loaded = true;
      planChanged();
    }, err => {
      gantt.headings = {}; gantt.loose = {}; gantt.loaded = true;
      plan.error = 'Could not read the Gantt plan: ' + err.message;
      planChanged();
    });
  }
  if (!month || plan.watching === month) return;
  if (plan.unsub) plan.unsub();
  plan.watching = month; plan.out = {};
  const { F, db } = plan.fb;
  plan.unsub = F.onSnapshot(F.doc(db, 'capacity', month), snap => {
    if (plan.watching !== month) return;
    plan.out = (snap.exists() && snap.data().out) || {};
    plan.error = null;
    planChanged();
  }, err => {
    plan.out = {};
    plan.error = 'Could not read planning data: ' + err.message;
    planChanged();
  });
}
async function planSignIn(){
  if (!plan.fb) {
    if (plan.status !== 'loading') plan.status = 'off';
    await planInit();
    for (let i = 0; i < 50 && !plan.fb && plan.status === 'loading'; i++) await new Promise(r => setTimeout(r, 100));
    if (!plan.fb) return;
  }
  const { A, auth } = plan.fb;
  const provider = new A.GoogleAuthProvider();
  provider.setCustomParameters(signInParams());
  try { await A.signInWithPopup(auth, provider); }
  catch (e) {
    if (e.code !== 'auth/popup-closed-by-user' && e.code !== 'auth/cancelled-popup-request') {
      plan.error = 'Sign-in failed: ' + e.message; planChanged();
    }
  }
}
function planSignOut(){ if (plan.fb) plan.fb.A.signOut(plan.fb.auth); }

// ---- Presence: who else is on this page (Google Docs-style avatars in the page header) ----
// One doc per open browser tab: presence/{session id} = { uid, name, email, photo, page, at }.
// The session id lives in sessionStorage, so a reload reuses its doc. `at` is bumped every
// PRESENCE_BEAT; a doc older than PRESENCE_STALE counts as gone (closing a tab can't always
// delete it). Docs older than a day are swept by whoever signs in next. Google sign-in only.
const PRESENCE_BEAT = 30e3, PRESENCE_STALE = 150e3, PRESENCE_MAX = 4;
const presence = { sid: null, unsub: null, timer: null, tick: null, page: null, docs: {}, uid: null };
function presenceSid(){
  if (presence.sid) return presence.sid;
  let s = null;
  try { s = sessionStorage.getItem('presenceSid'); } catch (e) {}
  if (!s) {
    s = Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    try { sessionStorage.setItem('presenceSid', s); } catch (e) {}
  }
  return presence.sid = s;
}
// The page a person is on: a detail route as-is, else the dashboard tab.
function presencePage(){
  return /^#\/(logged|p|grp|carve)\//.test(location.hash) ? location.hash : 'tab:' + dashTab;
}
function presenceWrite(){
  const u = plan.user;
  if (!plan.fb || plan.status !== 'in' || !u || !presence.unsub) return;
  const { F, db } = plan.fb;
  presence.page = presencePage();
  F.setDoc(F.doc(db, 'presence', presenceSid()), {
    uid: u.uid, name: u.displayName || u.email, email: u.email || '',
    photo: u.photoURL || '', page: presence.page, at: F.serverTimestamp(),
  }).catch(e => dbg('presence: write failed — ' + e.message));
}
function presenceStart(){
  const u = plan.user;
  if (!plan.fb || !u || presence.uid === u.uid) return;
  presenceStop();
  presence.uid = u.uid;
  const { F, db } = plan.fb;
  presence.unsub = F.onSnapshot(F.collection(db, 'presence'), snap => {
    const docs = {};
    snap.forEach(d => { docs[d.id] = d.data(); });
    presence.docs = docs;
    presenceRender();
  }, err => dbg('presence: read failed — ' + err.message));
  // Sweep docs left behind by tabs that closed without cleaning up.
  F.getDocs(F.query(F.collection(db, 'presence'),
      F.where('at', '<', F.Timestamp.fromMillis(Date.now() - 864e5))))
    .then(s => s.forEach(d => F.deleteDoc(d.ref).catch(() => {})))
    .catch(() => {});
  presenceWrite();
  presence.timer = setInterval(presenceWrite, PRESENCE_BEAT);
  presence.tick = setInterval(presenceRender, PRESENCE_BEAT / 2);   // let stale avatars drop off
}
// Stop watching; resolves once this tab's own doc is deleted (best effort).
function presenceStop(){
  clearInterval(presence.timer); clearInterval(presence.tick);
  if (presence.unsub) presence.unsub();
  const had = presence.uid && plan.fb && plan.user;
  presence.unsub = null; presence.timer = presence.tick = null;
  presence.uid = null; presence.docs = {}; presence.page = null;
  presenceRender();
  if (!had) return Promise.resolve();
  const { F, db } = plan.fb;
  return F.deleteDoc(F.doc(db, 'presence', presenceSid())).catch(() => {});
}
// Called whenever the page or tab changes: re-announce if it moved, and redraw the avatars.
function presenceUpdate(){
  if (presence.unsub && presencePage() !== presence.page) presenceWrite();
  presenceRender();
}
function presenceHtml(){
  if (!presence.unsub) return '';
  const page = presencePage(), now = Date.now(), seen = { [presence.uid]: true };
  const people = [];
  Object.entries(presence.docs).forEach(([id, d]) => {
    if (d.page !== page || seen[d.uid]) return;
    const at = d.at && d.at.toMillis ? d.at.toMillis() : 0;
    if (now - at > PRESENCE_STALE) return;
    seen[d.uid] = true;
    people.push(d);
  });
  people.sort((a, b) => String(a.name).localeCompare(String(b.name)));
  // You always come first (straight from the sign-in, so you show even before the first write lands).
  const u = plan.user;
  if (u) people.unshift({ uid: u.uid, name: u.displayName || u.email, email: u.email,
                          photo: u.photoURL || '', self: true });
  if (!people.length) return '';
  const shown = people.length > PRESENCE_MAX ? people.slice(0, PRESENCE_MAX - 1) : people;
  const av = d => {
    const name = String(d.name || d.email || '?');
    const initials = name.split(/[\s@.]+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join('');
    // A Google profile picture replaces the initials outright (they'd show through a transparent
    // photo); the initials come back only if the picture fails to load.
    const hasPhoto = /^https:\/\//.test(d.photo || '');
    const photo = hasPhoto
      ? `<img src="${esc(d.photo)}" alt="" referrerpolicy="no-referrer" onerror="this.parentNode.classList.remove('has-photo');this.remove()">` : '';
    const tip = d.self ? `You (${name})` : `${name} is viewing this page`;
    return `<span class="pr-av${d.self ? ' pr-self' : ''}${hasPhoto ? ' has-photo' : ''}" title="${esc(tip)}"><b class="pr-ini">${esc(initials)}</b>${photo}</span>`;
  };
  const rest = people.slice(shown.length);
  const more = rest.length
    ? `<span class="pr-av pr-more" title="${esc(rest.map(d => d.name).join(', '))}">+${rest.length}</span>` : '';
  return shown.map(av).join('') + more;
}
function presenceRender(){
  const el = document.getElementById('presence-slot');
  if (el) el.innerHTML = presenceHtml();
}
window.addEventListener('pagehide', () => { presenceStop(); });
// Move a card out of (out = true) or back into the watched month. Applied locally at once;
// Firestore's snapshot confirms it, and a failed write rolls it back.
async function planMove(id, out){
  if (plan.status !== 'in' || !plan.watching) return;
  const { F, db } = plan.fb, u = plan.user, who = u.displayName || u.email;
  const prev = plan.out;
  plan.out = Object.assign({}, prev);
  if (out) plan.out[id] = { by: who, at: null }; else delete plan.out[id];
  planChanged();
  try {
    await F.setDoc(F.doc(db, 'capacity', plan.watching),
      { out: { [id]: out ? { by: who, email: u.email, at: F.serverTimestamp() } : F.deleteField() } },
      { merge: true });
  } catch (e) {
    plan.out = prev;
    plan.error = 'Could not save that move: ' + e.message;
    planChanged();
  }
}
// Sort capacity cards by the shared order. Cards it doesn't list yet (new projects) keep their
// default position, after the ordered ones.
function planSort(cards){
  const pos = new Map(plan.order.map((id, i) => [id, i]));
  return cards.map((c, i) => [c, pos.has(c.dataset.planId) ? pos.get(c.dataset.planId) : 1e6 + i])
              .sort((a, b) => a[1] - b[1]).map(x => x[0]);
}
// Save a new order. Applied locally at once; a failed write rolls back.
async function planSaveOrder(order){
  if (plan.status !== 'in') return;
  const { F, db } = plan.fb, u = plan.user, prev = plan.order;
  plan.order = order;
  planChanged();
  try {
    await F.setDoc(F.doc(db, 'layout', 'capacity'),
      { order, by: u.displayName || u.email, at: F.serverTimestamp() });
  } catch (e) {
    plan.order = prev;
    plan.error = 'Could not save the card order: ' + e.message;
    planChanged();
  }
}
// Move card `id` into the section for `kind` ('' = MSA projects). Back in its configured section
// the override is dropped. Applied locally at once; a failed write rolls back.
async function planSaveKind(id, kind, cfgKind){
  if (plan.status !== 'in') return;
  const { F, db } = plan.fb, u = plan.user, prev = plan.kinds;
  const kinds = Object.assign({}, prev);
  if (kind === (cfgKind || '')) delete kinds[id]; else kinds[id] = kind;
  plan.kinds = kinds;
  planChanged();
  try {
    await F.setDoc(F.doc(db, 'settings', 'kinds'),
      { kinds, by: u.displayName || u.email, at: F.serverTimestamp() });
  } catch (e) {
    plan.kinds = prev;
    plan.error = 'Could not move the card: ' + e.message;
    planChanged();
  }
}
// Save the whole set of capacity overrides (replaces the doc). Applied locally at once; a failed
// write rolls back.
async function planSaveCaps(caps){
  if (plan.status !== 'in') return false;
  const { F, db } = plan.fb, u = plan.user, prev = plan.caps;
  plan.caps = caps;
  try {
    await F.setDoc(F.doc(db, 'settings', 'capacity'),
      { caps, by: u.displayName || u.email, at: F.serverTimestamp() });
    return true;
  } catch (e) {
    plan.caps = prev;
    plan.error = 'Could not save capacity: ' + e.message;
    return false;
  }
}
// Add or remove one holiday. Atomic array updates, so two people editing at once don't
// overwrite each other; the very first edit seeds the doc from the current (default) list.
async function planHoliday(day, add){
  if (plan.status !== 'in') return false;
  const { F, db } = plan.fb, u = plan.user, ref = F.doc(db, 'settings', 'holidays');
  try {
    if (!plan.holidaysSaved)
      await F.setDoc(ref, { days: holidayList.map(h => ({ date: h.date, name: h.name || '' })) });
    await F.updateDoc(ref, { days: add ? F.arrayUnion(day) : F.arrayRemove(day),
                             by: u.displayName || u.email, at: F.serverTimestamp() });
    return true;
  } catch (e) {
    plan.error = 'Could not save the holiday: ' + e.message;
    planChanged();
    return false;
  }
}
// Change one holiday (its date and/or name) in a single transaction: read the shared list, swap
// the old entry for the new one, write it back — so a concurrent add or edit by someone else
// isn't overwritten. Seeds the doc from the current list first, like planHoliday.
async function planHolidayReplace(oldDay, newDay){
  if (plan.status !== 'in') return false;
  const { F, db } = plan.fb, u = plan.user, ref = F.doc(db, 'settings', 'holidays');
  const same = (a, b) => a.date === b.date && (a.name || '') === (b.name || '');
  try {
    if (!plan.holidaysSaved)
      await F.setDoc(ref, { days: holidayList.map(h => ({ date: h.date, name: h.name || '' })) });
    await F.runTransaction(db, async tx => {
      const snap = await tx.get(ref);
      const days = ((snap.exists() && snap.data().days) || []).filter(d => !same(d, oldDay));
      tx.update(ref, { days: [...days, newDay], by: u.displayName || u.email, at: F.serverTimestamp() });
    });
    return true;
  } catch (e) {
    plan.error = 'Could not save the holiday: ' + e.message;
    planChanged();
    return false;
  }
}
// ---- Gantt plan (Estimated Hours › Gantt), shared through Firestore ----
// doc settings/gantt = { headings: { <hid>: { project: <project gid>, name, start, end,
//                         tasks: { <task gid>: { start, end, name } } } },
//                        loose: { <task gid>: { start, end } }, by, at }
// Every open estimated task shows on the Gantt by itself (the Team Capacity · Estimated data);
// the doc only holds what people changed: headings that group tasks, and bar dates someone has
// dragged (`loose` for tasks not under a heading). A task with no saved dates gets an automatic
// bar (ganttAutoSpan). Nothing here is written to Asana. `name` on a heading's task is a
// snapshot, so a task completed since still shows by name.
const gantt = { headings: {}, loose: {}, loaded: false,
                dragging: false,      // a bar is being dragged — hold re-renders until it lands
                zoom: 2,              // index into GANTT_ZOOM
                fit: false,           // "Zoom to fit": the whole timeline in the visible width
                view: 'timeline',  // Task timeline or Availability grid; always opens on the timeline
                openPeople: new Set(),  // people rows expanded to their tasks
                weeks: Number(ganttLoadPref('ganttWeeks', ['8', '12', '26'], '12')),  // Availability: weeks shown
                scrollLeft: null };   // timeline scroll, kept across re-renders
const GANTT_ZOOM = [12, 20, 32, 48];  // px per day
// A per-browser Gantt preference from localStorage, limited to `allowed` (else `fallback`).
function ganttLoadPref(key, allowed, fallback) {
  try { const v = localStorage.getItem(key); return allowed.includes(v) ? v : fallback; } catch (e) { return fallback; }
}
function ganttSavePref(key, v) { try { localStorage.setItem(key, String(v)); } catch (e) {} }
const GANTT_DOC = ['settings', 'gantt'];
function ganttDay(iso, n) {
  const d = new Date(iso + 'T00:00:00Z'); d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}
const ganttDiff = (a, b) => Math.round((Date.parse(b + 'T00:00:00Z') - Date.parse(a + 'T00:00:00Z')) / 864e5);
const ganttWorkday = iso => { const wd = new Date(iso + 'T00:00:00Z').getUTCDay();
                              return wd !== 0 && wd !== 6 && !HOLIDAYS.has(iso); };
// The n-th work day counting from `iso` (inclusive when it is one) in direction dir (±1).
function ganttWorkdays(iso, n, dir) {
  let d = iso, count = 0;
  for (let i = 0; i < 400; i++) {
    if (ganttWorkday(d) && ++count >= n) return d;
    d = ganttDay(d, dir);
  }
  return d;
}
// `iso` moved by n work days (±). The Gantt's columns are work days only, so a drag of n columns
// is n work days; a date on a weekend or holiday first snaps to the next work day.
function ganttShiftWork(iso, n) {
  let d = iso;
  while (!ganttWorkday(d)) d = ganttDay(d, 1);
  const dir = n < 0 ? -1 : 1;
  for (let k = Math.abs(n); k > 0;) { d = ganttDay(d, dir); if (ganttWorkday(d)) k--; }
  return d;
}
// Text color for a label on a filled bar: the page background (dark) on a light fill, the
// normal text color on a dark one. `fill` is a #rgb / #rrggbb hex; anything else gets --text.
function ganttInk(fill) {
  let h = String(fill || '').replace('#', '');
  if (h.length === 3) h = h.split('').map(c => c + c).join('');
  if (!/^[0-9a-f]{6}$/i.test(h)) return 'var(--text)';
  const [r, g, b] = [0, 2, 4].map(i => parseInt(h.slice(i, i + 2), 16) / 255)
    .map(c => c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.3 ? 'var(--bg)' : 'var(--text)';
}
// An automatic bar for a task nobody has dragged: as many work days as its remaining hours take
// at TEAM_DAILY_HOURS a day (at least one), ending on its Asana due date — or, with no due date,
// starting today. { start, end, auto: true, nodue }.
function ganttAutoSpan(it) {
  const n = Math.max(1, Math.ceil(it.left / TEAM_DAILY_HOURS));
  if (it.due) return { start: ganttWorkdays(it.due, n, -1), end: it.due, auto: true, nodue: false };
  const start = ganttWorkdays(isoToday(), 1, 1);
  return { start, end: ganttWorkdays(start, n, 1), auto: true, nodue: true };
}
// Apply a change locally at once (mut gets the headings and loose maps), then merge `patch`
// into the doc; a failed write rolls both back.
async function ganttApply(mut, patch) {
  if (plan.status !== 'in') return false;
  const { F, db } = plan.fb, u = plan.user;
  const prev = JSON.parse(JSON.stringify({ h: gantt.headings, l: gantt.loose }));
  mut(gantt.headings, gantt.loose);
  planChanged();
  try {
    await F.setDoc(F.doc(db, ...GANTT_DOC),
      Object.assign({ by: u.displayName || u.email, at: F.serverTimestamp() }, patch(F)), { merge: true });
    return true;
  } catch (e) {
    gantt.headings = prev.h; gantt.loose = prev.l;
    plan.error = 'Could not save the Gantt plan: ' + e.message;
    planChanged();
    return false;
  }
}
const ganttSetTask = (hid, gid, start, end) =>
  ganttApply(hs => { Object.assign(hs[hid].tasks[gid], { start, end }); },
             () => ({ headings: { [hid]: { tasks: { [gid]: { start, end } } } } }));
const ganttSetLoose = (gid, start, end) =>
  ganttApply((hs, lo) => { lo[gid] = { start, end }; }, () => ({ loose: { [gid]: { start, end } } }));
// Take a task out of its heading; it keeps its dates as a loose task.
function ganttDetach(hid, gid) {
  const t = gantt.headings[hid].tasks[gid], keep = { start: t.start, end: t.end };
  return ganttApply((hs, lo) => { delete hs[hid].tasks[gid]; lo[gid] = keep; },
                    F => ({ headings: { [hid]: { tasks: { [gid]: F.deleteField() } } }, loose: { [gid]: keep } }));
}

// Where a drop lands relative to a card: before or after it. Cards flow left-to-right, so it's
// the horizontal half — except a full-width card (e.g. CMD), where it's the vertical half.
function planDropSide(card, e){
  const r = card.getBoundingClientRect(), grid = card.parentElement.getBoundingClientRect();
  return (r.width > grid.width * 0.6 ? e.clientY < r.top + r.height / 2 : e.clientX < r.left + r.width / 2)
    ? 'before' : 'after';
}
// While a card is being dragged, holding it near the top or bottom of the window scrolls the
// page — faster the closer to the edge — so a card can be carried to a section off screen.
// (dragover keeps firing while the pointer is still, so the speed tracks the pointer.)
const DRAG_EDGE = 90;
let _dragScroll = 0, _dragRaf = 0;
document.addEventListener('dragover', e => {
  if (!plan.dragId) return;
  const h = window.innerHeight;
  _dragScroll = e.clientY < DRAG_EDGE ? -Math.ceil((DRAG_EDGE - e.clientY) / 3)
              : e.clientY > h - DRAG_EDGE ? Math.ceil((e.clientY - (h - DRAG_EDGE)) / 3) : 0;
  if (_dragScroll && !_dragRaf) _dragRaf = requestAnimationFrame(function step(){
    if (!plan.dragId || !_dragScroll) { _dragRaf = 0; return; }
    window.scrollBy(0, _dragScroll);
    _dragRaf = requestAnimationFrame(step);
  });
});
function planClearMarks(){
  document.querySelectorAll('.drop-before, .drop-after').forEach(el => el.classList.remove('drop-before', 'drop-after'));
}

// The toolbar control group: Edit capacity when signed in, else the sign-in button. (Who's
// signed in, and Sign out, are in the sidebar's account card.)
function planToolbar(){
  const ctl = plan.status === 'in'
    ? `<button class="btn" id="cap-edit">${plan.editingCaps ? 'Done editing' : 'Edit capacity'}</button>`
    : '<button class="btn plan-signin">Sign in with Google</button>';
  return `<span class="tb-group"><span class="tb-label">Planning</span>${ctl}</span>`;
}
function planMovedLine(id){
  const m = plan.out[id] || {};
  const when = m.at && m.at.toDate
    ? m.at.toDate().toLocaleDateString('en-US', { month: 'short', day: 'numeric' }) : 'just now';
  return `<div class="plan-by">Moved out by ${esc(m.by || 'someone')} · ${esc(when)}</div>`;
}
// Sign-in buttons, plus drag-and-drop between the capacity grids ([data-drop="in"]) and the
// "Not this month" grid ([data-drop="out"]). Cards carry their id in data-plan-id.
function planWire(root){
  root.querySelectorAll('.plan-signin').forEach(b => b.onclick = planSignIn);
  const ce = document.getElementById('cap-edit');
  if (ce) ce.onclick = () => { plan.editingCaps = !plan.editingCaps; plan.error = null; planChanged(); };
  if (plan.status !== 'in') return;
  root.querySelectorAll('[data-plan-id]').forEach(c => {
    c.draggable = true;
    c.addEventListener('dragstart', e => {
      e.dataTransfer.setData('text/plain', c.dataset.planId);
      e.dataTransfer.effectAllowed = 'move';
      plan.dragId = c.dataset.planId;
      document.body.classList.add('plan-dragging');
    });
    c.addEventListener('dragend', () => {
      plan.dragId = null; planClearMarks();
      document.body.classList.remove('plan-dragging');
    });
  });
  root.querySelectorAll('[data-drop]').forEach(z => {
    // Whether card `id` (default: the one being dragged) already sits in this grid — a reorder,
    // not a move. The drop handler passes the id explicitly: it has cleared plan.dragId by then.
    const sameGrid = (id = plan.dragId) => !!id &&
      [...z.querySelectorAll(':scope > [data-plan-id]')].some(c => c.dataset.planId === id);
    // The card a drop lands next to: the one under the pointer, or — dropped in a gap between
    // cards — the nearest card in this grid, so a near miss still reorders.
    const targetOf = (e, id) => {
      const hit = e.target.closest('[data-plan-id]');
      if (hit && hit.parentElement === z) return hit;
      let best = null, bestD = Infinity;
      z.querySelectorAll(':scope > [data-plan-id]').forEach(c => {
        if (c.dataset.planId === id) return;
        const r = c.getBoundingClientRect();
        const d = Math.hypot(e.clientX - (r.left + r.width / 2), e.clientY - (r.top + r.height / 2));
        if (d < bestD) { bestD = d; best = c; }
      });
      return best;
    };
    z.addEventListener('dragover', e => {
      e.preventDefault();
      z.classList.add('drop-hot');
      planClearMarks();
      const target = z.dataset.drop !== 'out' && sameGrid() ? targetOf(e, plan.dragId) : null;
      if (target && target.dataset.planId !== plan.dragId)
        target.classList.add('drop-' + planDropSide(target, e));
    });
    z.addEventListener('dragleave', e => {
      if (!z.contains(e.relatedTarget)) { z.classList.remove('drop-hot'); planClearMarks(); }
    });
    z.addEventListener('drop', e => {
      e.preventDefault();
      z.classList.remove('drop-hot');
      planClearMarks();
      plan.dragId = null;   // stops edge scrolling (dragend may not fire once the grid redraws)
      document.body.classList.remove('plan-dragging');
      const id = e.dataTransfer.getData('text/plain'), out = z.dataset.drop === 'out';
      if (!id) return;
      // A budgeted card (data-kind) dropped on another section's grid (data-kind) changes section.
      const card = [...root.querySelectorAll('[data-plan-id]')].find(c => c.dataset.planId === id);
      if (!out && card && card.dataset.kind != null && z.dataset.kind != null
          && card.dataset.kind !== z.dataset.kind)
        planSaveKind(id, z.dataset.kind, card.dataset.cfgKind);
      if (out !== !!plan.out[id]) return planMove(id, out);   // into / out of "Not this month"
      // Reorder within one section: rebuild the on-screen order with the card moved,
      // and keep any ids not on screen (moved out, or not in this range) after them.
      if (out || !sameGrid(id)) return;
      const target = targetOf(e, id);
      if (!target || target.dataset.planId === id) return;
      const ids = [...root.querySelectorAll('[data-drop="in"] > [data-plan-id], [data-drop="sort"] > [data-plan-id]')]
        .map(c => c.dataset.planId).filter(x => x !== id);
      ids.splice(ids.indexOf(target.dataset.planId) + (planDropSide(target, e) === 'after' ? 1 : 0), 0, id);
      planSaveOrder([...ids, ...plan.order.filter(x => !ids.includes(x))]);
    });
  });
}

async function renderDashboard() {
  destroyCharts();
  app.innerHTML = `
    <div class="layout">
      ${sidebarHtml()}
      <main class="content">
        <div class="head">
          <h1 id="tab-title"></h1>
          <div class="head-right">
            <span class="presence" id="presence-slot"></span>
            <span id="dash-updated" class="dash-updated"></span>
            <button class="btn" id="dash-refresh">Refresh</button>
          </div>
        </div>
        <p class="sub" id="tab-sub"></p>
        <div id="tabview"><p class="note">Loading…</p></div>
      </main>
    </div>`;
  const view = document.getElementById('tabview');
  const btn = document.getElementById('dash-refresh');
  let estData = null, loggedData = null, teamData = null;   // cached so switching tabs is instant
  let groupsConfig = null;   // budget-group definitions (loaded once); combined per current range
  let carveData = null;      // CARVE_OUTS budgets for the current range (MSA Project Capacity)
  let loadError = null;      // the last load's failure, if any — shown instead of the tab
  let personStatsCache = {};   // Actual Hours per-person totals, keyed by 'start:end'
  let projPersonCache = {};    // per-project person split { gid: { person: hours } }, keyed by 'start:end'
  // Team Capacity · Logged's slices { label: { person: hours } }, keyed by 'start:end': one per
  // project, except a carve-out's time (e.g. Support Tickets) is its own slice, apart from the
  // board it lives on. TEAM_CAPACITY_EXCLUDE projects are left out.
  let teamSliceCache = {};
  let itemStatsCache = {};     // Actual Hours per-item (task) totals, keyed by 'start:end'
  let dailyStatsCache = {};    // Actual Hours per-person/per-day task rows, keyed by 'start:end'
  // Time Audit: time entries whose length isn't a multiple of 15 minutes, keyed by 'start:end'.
  let oddEntryCache = {};
  // Time Audit: every active project's estimated detail (/api/project/<gid>, cached server-side,
  // so no Asana calls). Range-independent; dropped on Refresh.
  let auditDetails = null, auditLoading = false;
  let auditUnestimated = false;   // also list over-runs on tasks that carry no estimate
  let auditPerson = null;         // Assignee filter (null = everyone)
  // Saved-snapshot bookkeeping (see saveSnapshot). freshEst / freshLogged turn true as each half
  // of a live load lands; loggedGen bumps whenever loggedData is replaced, so a per-person load
  // started on the old data can't overwrite the new.
  let freshEst = false, freshLogged = false, loggedGen = 0;
  let loading = false;      // a load is in flight (the header says so)
  let savedAt = null;       // when the snapshot on screen was saved (null = live data)
  let personLoading = {};      // in-flight guard so the chart + summary don't double-fetch
  // A planning change (sign-in, a drag, someone else's move) redraws MSA Project Capacity from
  // the cached data — no Asana calls.
  plan.onChange = () => {
    if (!view.isConnected || loadError) return;
    // Holidays move the work-day clock, so the tabs that read it redraw too.
    if (['capacity', 'teamactual', 'team'].includes(dashTab)) renderTab();
    // Settings redraws only on its Holidays section (the Theme / Graph colors pickers would be
    // detached by a redraw mid-pick, and nothing shared feeds them).
    if (dashTab === 'settings' && settingsSection === 'holidays') renderTab();
    // The Gantt waits while a bar is mid-drag or an inline editor is open, then catches up.
    if (dashTab === 'gantt' && !gantt.dragging) renderTab();
  };

  // Wire the date-range Search button (if the current tab rendered one). Editing the date
  // fields does nothing until Search is clicked (or Enter is pressed in a field).
  function wireRangeSel() {
    const s = document.getElementById('d-start'), e = document.getElementById('d-end'),
          go = document.getElementById('range-go');
    if (!go) return;
    const apply = () => {
      if (!s.value || !e.value) return;
      [dateStart, dateEnd] = s.value <= e.value ? [s.value, e.value] : [e.value, s.value];
      s.value = dateStart; e.value = dateEnd;
      loggedData = null; renderTab(); loadLogged(false);
    };
    go.onclick = apply;
    [s, e].forEach(inp => inp.onkeydown = ev => { if (ev.key === 'Enter') apply(); });
  }

  function cardGrid(items, cardFn, empty, toolbar) {
    view.innerHTML = toolbar || '';
    if (!items.length) { view.insertAdjacentHTML('beforeend', note(empty)); }
    else {
      const grid = document.createElement('div');
      grid.className = 'grid';
      items.forEach(w => grid.appendChild(cardFn(w)));
      view.appendChild(grid);
    }
    wireRangeSel();
  }

  function renderEstProj() {
    // Stacked bar chart of REMAINING hours per project (estimated − actual, per task), split by
    // assignee, with filters for the status column and for hiding Unassigned. Caps/gids come from
    // estData; the per-person split and per-status breakdown are inverted out of teamData.breakdown's
    // task rows — the same estimated − actual math the Team Capacity chart uses.
    if (!estData || !teamData) { view.innerHTML = note(LOADING); return; }
    // Every status column seen in the data → drives the filter checkboxes.
    const statusList = statusColumns(), allStatuses = new Set(statusList);
    // Forget any remembered status that no longer exists; an empty set collapses back to "all".
    if (estStatusFilter) {
      estStatusFilter = new Set([...estStatusFilter].filter(s => allStatuses.has(s)));
      if (!estStatusFilter.size) estStatusFilter = null;
    }
    const statusOn = s => !estStatusFilter || estStatusFilter.has(s);

    // Toolbar: one checkbox per status column, then an "Include Unassigned" toggle (off by default).
    const toolbar =
      '<div class="toolbar est-toolbar">' +
        '<span class="tb-label">Status</span>' +
        statusList.map(s =>
          `<label class="chk"><input type="checkbox" class="est-status" value="${esc(s)}" ${statusOn(s) ? 'checked' : ''}>${esc(s)}</label>`
        ).join('') +
        '<span class="tb-sep"></span>' +
        `<label class="chk"><input type="checkbox" id="est-hide-unassigned" ${estHideUnassigned ? '' : 'checked'}>Include Unassigned</label>` +
      '</div>';
    const wireFilters = () => {
      view.querySelectorAll('.est-status').forEach(cb => cb.onchange = () => {
        const on = [...view.querySelectorAll('.est-status')].filter(c => c.checked).map(c => c.value);
        estStatusFilter = (on.length === statusList.length) ? null : new Set(on);
        renderEstProj();
      });
      const hu = view.querySelector('#est-hide-unassigned');
      if (hu) hu.onchange = () => { estHideUnassigned = !hu.checked; renderEstProj(); };
    };

    // Aggregate remaining hours per project from the filtered task rows: total, item count,
    // and the per-person split for the stacked bars.
    const capOf = Object.fromEntries(estData.map(w => [w.name, w.cap == null ? null : w.cap]));
    const gidOf = Object.fromEntries(estData.map(w => [w.name, w.gid]));
    const agg = {};
    Object.entries(teamData.breakdown).forEach(([person, projs]) => {
      if (estHideUnassigned && person === 'Unassigned') return;
      (projs || []).forEach(p => (p.tasks || []).forEach(t => {
        if (!statusOn(t.status || NO_STATUS)) return;
        // Per board: a carve-out's entry (e.g. Support Tickets) folds back into its project here.
        const key = p.board || p.project;
        const a = agg[key] || (agg[key] = { hours: 0, ntasks: 0, persons: {} });
        // Remaining work on this task: what was estimated, less the time already tracked
        // against it. An over-run task contributes a negative amount, as on Team Capacity.
        const rem = (t.estimated || 0) - (t.actual || 0);
        a.hours += rem;
        a.ntasks += 1;
        a.persons[person] = (a.persons[person] || 0) + rem;
      }));
    });
    const rows = Object.entries(agg)
      .map(([name, a]) => ({ name, gid: gidOf[name], cap: name in capOf ? capOf[name] : null,
        hours: Math.round(a.hours * 100) / 100, ntasks: a.ntasks, persons: a.persons }))
      .filter(w => w.hours > 0)
      .sort((a, b) => b.hours - a.hours);

    // Roll grouped projects (e.g. CMD) into one combined bucket; clicking that bucket drills in
    // and splits it back out into its member projects (each as its own bar). Non-grouped
    // projects always stay standalone.
    const groups = groupsConfig || [];
    const memberGids = new Set(groups.flatMap(g => g.gids));
    const drill = estDrillGroup ? groups.find(g => g.name === estDrillGroup) : null;
    let displayRows, backBar = '';
    if (drill) {
      const gset = new Set(drill.gids);
      displayRows = rows.filter(w => gset.has(w.gid)).sort((a, b) => b.hours - a.hours);
      if (!displayRows.length) { estDrillGroup = null; return renderEstProj(); }
      backBar = `<div class="drill-head"><button class="btn back" id="est-drill-back">← Back to all projects</button>` +
                `<h2>${esc(drill.name)} · split by project</h2></div>`;
    } else {
      const groupRows = groups.map(g => {
        const gset = new Set(g.gids);
        const members = rows.filter(w => gset.has(w.gid));
        const persons = {};
        members.forEach(m => Object.entries(m.persons).forEach(([p, v]) => { persons[p] = (persons[p] || 0) + v; }));
        return { name: g.name, gid: null, isGroup: true, group: g.name, cap: g.cap,
          hours: r2(members.reduce((a, m) => a + m.hours, 0)),
          ntasks: members.reduce((a, m) => a + m.ntasks, 0), persons, members };
      }).filter(g => g.hours > 0);
      const others = rows.filter(w => !memberGids.has(w.gid));
      displayRows = [...groupRows, ...others].sort((a, b) => b.hours - a.hours);
    }
    if (!displayRows.length) {
      view.innerHTML = toolbar + note('No remaining hours match the current filters.');
      wireFilters(); return;
    }
    // Headline stats for the rows currently in view, before the By-project checkboxes
    // narrow the chart down — so the banner always reads as "everything under the filters".
    const people = new Set();
    displayRows.forEach(w => Object.entries(w.persons).forEach(([p, v]) => { if (v > 0) people.add(p); }));
    const summary = summaryBar([
      { n: h2(displayRows.reduce((a, w) => a + w.hours, 0)) + ' h', l: 'Remaining estimated' },
      { n: displayRows.length, l: 'Projects' },
      { n: displayRows.reduce((a, w) => a + w.ntasks, 0), l: 'Tasks' },
      { n: people.size, l: 'People assigned' },
    ], 'est');
    view.innerHTML = summary + toolbar + backBar + '<div class="chart-box"><canvas id="chart"></canvas></div>' +
      '<div id="est-summary"></div>';
    wireFilters();
    const backBtn = document.getElementById('est-drill-back');
    if (backBtn) backBtn.onclick = () => { estDrillGroup = null; renderEstProj(); };
    destroyCharts();
    renderEstSummary(displayRows);
    // Projects unchecked in the By-project table drop out of the chart only (same behaviour
    // as the Actual Hours bar chart); the table below still lists them so they can come back.
    const chartRows = displayRows.filter(w => !estHiddenProjects.has(w.name));
    if (!chartRows.length) {
      const cb = view.querySelector('.chart-box');
      if (cb) cb.innerHTML = noteBox('All projects hidden — re-check a project below to show it in the chart.');
      return;
    }
    const labels = chartRows.map(w => w.name);
    const caps = chartRows.map(w => (w.cap == null ? null : w.cap));
    const datasets = personStacks(chartRows, w => w.persons);
    const top = Math.max(...chartRows.map(w => w.hours), ...caps.filter(c => c != null), 1);
    chart = new Chart(document.getElementById('chart'), {
      type: 'bar',
      data: { labels, datasets },
      options: { responsive: true, maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        // Combined buckets split into their projects; single projects open their detail.
        onClick: (evt, els) => { if (!els.length) return; const r = chartRows[els[0].index];
          if (r.isGroup) { estDrillGroup = r.group; renderEstProj(); }
          else if (r.gid) location.hash = '#/p/' + r.gid; },
        onHover: (evt, els) => { const r = els.length ? chartRows[els[0].index] : null;
          evt.native.target.style.cursor = (r && (r.isGroup || r.gid)) ? 'pointer' : 'default'; },
        scales: { x: { stacked: true, title: { display: true, text: 'Project' } },
                  y: { stacked: true, beginAtZero: true, suggestedMax: top * 1.05,
                       title: { display: true, text: 'Remaining hours' }, ticks: { callback: v => h2(v) } } },
        plugins: { legend: { display: true, position: 'bottom' }, capMarks: { caps },
          tooltip: { itemSort: (a, b) => b.parsed.y - a.parsed.y, filter: item => item.parsed.y > 0,
            callbacks: {
              label: ctx => `${ctx.dataset.label}: ${h2(ctx.parsed.y)} h`,
              afterBody: items => {
                const r = chartRows[items[0].dataIndex], lines = [`Remaining ${h2(r.hours)} h · ${plural(r.ntasks, 'task')}`];
                if (r.cap != null) lines.push(`Budget ${h2(r.cap)} h/mo (${(r.hours / r.cap * 100).toFixed(0)}% remaining)`);
                if (r.isGroup) {
                  lines.push('', 'By project:');
                  r.members.slice().sort((a, b) => b.hours - a.hours).forEach(m => {
                    lines.push(`  ${m.name} — ${h2(m.hours)} h`);
                    Object.entries(m.persons).filter(x => x[1] > 0).sort((a, b) => b[1] - a[1])
                      .forEach(([p, v]) => lines.push(`     ${p}: ${h2(v)} h`));
                  });
                  lines.push('', 'Click to split into projects');
                }
                return lines;
              } } } } }
    });
  }

  // Bottom-of-page summary table for the Estimated Hours bar chart: remaining hours per project.
  function renderEstSummary(rows) {
    const box = document.getElementById('est-summary');
    if (!box) return;
    const statRow = (name, hours, ntasks, cls) =>
      `<tr${cls ? ' class="' + cls + '"' : ''}><td>${esc(name)}</td>` +
      `<td class="hours">${h2(hours)} h</td><td class="hours">${ntasks}</td></tr>`;
    // Same as statRow but the Project cell leads with a checkbox that toggles the project's
    // visibility in the bar chart above (unchecking adds it to estHiddenProjects).
    const projStatRow = (name, hours, ntasks) => {
      const checked = estHiddenProjects.has(name) ? '' : ' checked';
      const attr = esc(name).replace(/"/g, '&quot;');
      return `<tr><td><label class="proj-toggle"><input type="checkbox" class="proj-check" data-proj="${attr}"${checked}> ${esc(name)}</label></td>` +
        `<td class="hours">${h2(hours)} h</td><td class="hours">${ntasks}</td></tr>`;
    };
    const totH = rows.reduce((a, w) => a + w.hours, 0);
    const totT = rows.reduce((a, w) => a + w.ntasks, 0);
    box.innerHTML =
      `<h2 class="section-h">By project</h2>
       <table class="tasks">
         <thead><tr><th>Project</th><th class="hours">Remaining</th><th class="hours">Tasks</th></tr></thead>
         <tbody>${rows.map(w => projStatRow(w.name, w.hours, w.ntasks)).join('')}
           ${statRow('All projects', totH, totT, 'parent')}</tbody>
       </table>`;
    // Wire the By-project checkboxes: toggling one hides/shows that project in the chart
    // (kept in estHiddenProjects) and re-renders the tab.
    box.querySelectorAll('.proj-check').forEach(cb => {
      cb.onchange = () => {
        const p = cb.getAttribute('data-proj');
        if (cb.checked) estHiddenProjects.delete(p); else estHiddenProjects.add(p);
        renderEstProj();
      };
    });
  }

  function renderActualProj() {
    // Stacked bar chart of logged hours per project for the selected date range, split by person.
    const picker = rangePicker();
    if (!loggedData) { view.innerHTML = picker + note(LOADING); wireRangeSel(); return; }
    // Roll grouped projects (e.g. CMD) into one combined bucket with the group's cap; clicking
    // that bucket drills in and splits it into its member projects. Every other project stays
    // on its own bar. Then drop anything with no hours.
    const memberGids = new Set((groupsConfig || []).flatMap(g => g.gids));
    const drill = actualDrillGroup ? (groupsConfig || []).find(g => g.name === actualDrillGroup) : null;
    let rows, backBar = '';
    if (drill) {
      const gset = new Set(drill.gids);
      rows = loggedData.filter(w => gset.has(w.gid) && w.hours > 0)
        .map(w => Object.assign({ isGroup: false }, w))
        .sort((a, b) => b.hours - a.hours);
      if (!rows.length) { actualDrillGroup = null; return renderActualProj(); }
      backBar = `<div class="drill-head"><button class="btn back" id="actual-drill-back">← Back to all projects</button>` +
                `<h2>${esc(drill.name)} · split by project</h2></div>`;
    } else {
      const groupItems = (groupsConfig || []).map(g => {
        const s = buildGroupSummary(g, loggedData);
        return { name: g.name, gid: null, isGroup: true, gids: g.gids, cap: g.cap, members: s.members,
          hours: s.hours, nentries: s.nentries };
      });
      const projItems = loggedData.filter(w => !memberGids.has(w.gid)).map(w => Object.assign({ isGroup: false }, w));
      rows = [...groupItems, ...projItems].filter(w => w.hours > 0).sort((a, b) => b.hours - a.hours);
    }
    if (!rows.length) {
      view.innerHTML = picker + note(`No hours logged in ${rangeLabel(dateStart, dateEnd)}.`);
      wireRangeSel(); return;
    }
    // Headline stats for everything in range, before the By-project checkboxes narrow the chart.
    const summary = summaryBar([
      { n: h2(rows.reduce((a, w) => a + w.hours, 0)) + ' h', l: 'Hours logged' },
      { n: rows.length, l: 'Projects' },
      { n: rows.reduce((a, w) => a + (w.nentries || 0), 0), l: 'Time entries' },
    ]);
    view.innerHTML = summary + picker + backBar + '<div class="chart-box"><canvas id="chart"></canvas></div>' +
      '<div id="actual-summary"></div>';
    wireRangeSel();
    const backBtn = document.getElementById('actual-drill-back');
    if (backBtn) backBtn.onclick = () => { actualDrillGroup = null; renderActualProj(); };
    destroyCharts();
    renderActualSummary(rows);
    // The per-person split needs each project's detail (loaded on demand). Show a placeholder
    // in the chart box until it lands, then re-render this whole tab.
    const key = dateStart + ':' + dateEnd, pcache = projPersonCache[key];
    if (!pcache) {
      const cb = view.querySelector('.chart-box');
      if (cb) cb.innerHTML = noteBox('Loading per-person breakdown…');
      loadPersonStats(key);
      return;
    }
    // Checkboxes in the By-project table hide projects from the chart only.
    const chartRows = rows.filter(w => !actualHiddenProjects.has(w.name));
    if (!chartRows.length) {
      const cbox = view.querySelector('.chart-box');
      if (cbox) cbox.innerHTML = noteBox('All projects hidden — re-check a project below to show it in the chart.');
      return;
    }
    const labels = chartRows.map(w => w.name);
    const caps = chartRows.map(w => (w.cap == null ? null : w.cap));
    // Total logged hours per person for a row; groups sum their members.
    const rowPersons = (w) => {
      const src = w.isGroup ? (w.gids || []) : [w.gid], out = {};
      src.forEach(g => { const m = pcache[g]; if (m) Object.entries(m).forEach(([p, v]) => { out[p] = (out[p] || 0) + v; }); });
      return out;
    };
    const datasets = personStacks(chartRows, rowPersons);
    // Keep every budget marker visible even if it sits above the tallest bar.
    const top = Math.max(...chartRows.map(w => w.hours), ...caps.filter(c => c != null), 1);
    chart = new Chart(document.getElementById('chart'), {
      type: 'bar',
      data: { labels, datasets },
      options: { responsive: true, maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        // Combined buckets split into their projects; single projects open their detail.
        onClick: (evt, els) => { if (!els.length) return; const r = chartRows[els[0].index];
          if (r.isGroup) { actualDrillGroup = r.name; renderActualProj(); }
          else if (r.gid) location.hash = '#/logged/' + r.gid; },
        onHover: (evt, els) => { const r = els.length ? chartRows[els[0].index] : null;
          evt.native.target.style.cursor = (r && (r.isGroup || r.gid)) ? 'pointer' : 'default'; },
        scales: { x: { stacked: true, title: { display: true, text: 'Project' } },
                  y: { stacked: true, beginAtZero: true, suggestedMax: top * 1.05,
                       title: { display: true, text: 'Hours logged' }, ticks: { callback: v => h2(v) } } },
        plugins: { legend: { display: true, position: 'bottom' }, capMarks: { caps },
          tooltip: { itemSort: (a, b) => b.parsed.y - a.parsed.y, filter: item => item.parsed.y > 0,
            callbacks: {
              label: ctx => `${ctx.dataset.label}: ${h2(ctx.parsed.y)} h`,
              afterBody: items => {
                const r = chartRows[items[0].dataIndex], lines = [`Total ${h2(r.hours)} h · ${plural(r.nentries, 'entry', 'entries')}`];
                if (r.cap != null) lines.push(`Budget ${h2(r.cap)} h`);
                if (r.isGroup) {
                  lines.push('', 'By project:');
                  (r.members || []).slice().sort((a, b) => b.hours - a.hours).forEach(m => {
                    lines.push(`  ${m.name} — ${h2(m.hours)} h`);
                    Object.entries(pcache[m.gid] || {})
                      .filter(x => x[1] > 0).sort((a, b) => b[1] - a[1])
                      .forEach(([p, v]) => lines.push(`     ${p}: ${h2(v)} h`));
                  });
                  lines.push('', 'Click to split into projects');
                }
                return lines;
              } } } } }
    });
  }

  // Bottom-of-page summary tables for Actual Hours: totals per project and per person.
  // rows_ mirrors the bar chart's rows (combined buckets when not drilled in, member projects
  // when drilled in) so the "By project" table matches whatever the chart is showing.
  function renderActualSummary(rows_) {
    const box = document.getElementById('actual-summary');
    if (!box) return;
    const statRow = (name, h, cls) =>
      `<tr${cls ? ' class="' + cls + '"' : ''}><td>${esc(name)}</td>` +
      `<td class="hours">${h2(h)} h</td></tr>`;
    // Same as statRow but the Project cell leads with a checkbox that toggles the project's
    // visibility in the bar chart above (unchecking adds it to actualHiddenProjects).
    const projStatRow = (name, h) => {
      const checked = actualHiddenProjects.has(name) ? '' : ' checked';
      const attr = esc(name).replace(/"/g, '&quot;');
      return `<tr><td><label class="proj-toggle"><input type="checkbox" class="proj-check" data-proj="${attr}"${checked}> ${esc(name)}</label></td>` +
        `<td class="hours">${h2(h)} h</td></tr>`;
    };

    // By project — mirrors the chart's rows (combined buckets / drilled-in members).
    const projRows = (rows_ || loggedData.filter(w => w.hours > 0)).slice().sort((a, b) => b.hours - a.hours);
    const pjTot = projRows.reduce((a, w) => a + w.hours, 0);
    const projTable =
      `<h2 class="section-h">By project</h2>
       <table class="tasks">
         <thead><tr><th>Project</th><th class="hours">Hours</th></tr></thead>
         <tbody>${projRows.map(w => projStatRow(w.name, w.hours)).join('')}
           ${statRow('All projects', pjTot, 'parent')}</tbody>
       </table>`;

    // By person — aggregated across every project's detail for this range (loaded on demand).
    // When drilled into a group, scope the per-person totals to that group's member projects.
    const key = dateStart + ':' + dateEnd;
    let people = personStatsCache[key];
    if (actualDrillGroup && projPersonCache[key]) {
      const pc = projPersonCache[key], g = (groupsConfig || []).find(x => x.name === actualDrillGroup), pa = {};
      (g ? g.gids : []).forEach(gid => Object.entries(pc[gid] || {}).forEach(([p, v]) => {
        pa[p] = (pa[p] || 0) + v; }));
      people = Object.keys(pa).map(name => ({ name, hours: pa[name] }))
        .sort((a, b) => b.hours - a.hours);
    }
    let personTable;
    if (!people) {
      personTable = '<h2 class="section-h">By person</h2><p class="note" id="person-loading">Loading per-person totals…</p>';
    } else {
      const ppTot = people.reduce((a, p) => a + p.hours, 0);
      personTable =
        `<h2 class="section-h">By person</h2>
         <table class="tasks">
           <thead><tr><th>Person</th><th class="hours">Hours</th></tr></thead>
           <tbody>${people.map(p => statRow(p.name, p.hours)).join('')}
             ${statRow('Everyone', ppTot, 'parent')}</tbody>
         </table>`;
    }
    box.innerHTML = projTable + personTable;
    // Wire the By-project checkboxes: toggling one hides/shows that project in the chart
    // (kept in actualHiddenProjects) and re-renders the tab.
    box.querySelectorAll('.proj-check').forEach(cb => {
      cb.onchange = () => {
        const p = cb.getAttribute('data-proj');
        if (cb.checked) actualHiddenProjects.delete(p); else actualHiddenProjects.add(p);
        renderActualProj();
      };
    });
    if (!people) loadPersonStats(key);
  }

  // Pull each logged project's detail and total the hours per person — both globally
  // (summary table) and per project (the stacked chart) — then cache + re-render.
  async function loadPersonStats(key) {
    if (personLoading[key] || personStatsCache[key]) return;   // already loading / loaded
    personLoading[key] = true;
    const gen = loggedGen;   // fresh logged data landing mid-flight makes this result stale
    const gids = loggedData.filter(w => w.hours > 0).map(w => w.gid);
    let details;
    try {
      details = await timed(`data: per-person splits (${gids.length} projects)`, Promise.all(gids.map(g =>
        fetch(`/api/logged/${g}?start=${dateStart}&end=${dateEnd}`).then(r => r.json()))));
    } catch (e) {
      if (gen !== loggedGen) return;
      const el = document.getElementById('person-loading');
      if (el) el.innerHTML = fmtErr(e);
      delete personLoading[key];
      return;
    }
    if (gen !== loggedGen) return;
    delete personLoading[key];
    if (key !== dateStart + ':' + dateEnd) return;   // range changed while loading
    const agg = {}, unbill = {}, byGid = {}, items = {}, daily = {}, odd = [];
    // The same per-person totals minus TEAM_CAPACITY_EXCLUDE projects, for Team Capacity · Logged.
    const teamAgg = {}, teamUnbill = {}, teamSlices = {};
    gids.forEach((g, idx) => {
      const d = details[idx], pm = byGid[g] = {};
      const forTeam = !teamCapacityExcluded(g, d.name || (loggedData.find(w => w.gid === g) || {}).name);
      (d.labels || []).forEach((name, i) => {
        agg[name] = (agg[name] || 0) + d.hours[i];
        pm[name] = (pm[name] || 0) + d.hours[i];
        if (forTeam) teamAgg[name] = (teamAgg[name] || 0) + d.hours[i];
      });
      // Roll each project's time entries up by task AND the person who logged them, so the
      // Items tab can list every worked-on item with who logged the time and how much. Key by
      // project + task + person so identically named tasks / multiple loggers stay separate.
      (d.entries || []).forEach(e => {
        const person = e.by || 'Unknown';
        // Hours arrive rounded to 2 decimals, which still pins the whole minute exactly.
        const minutes = Math.round(e.hours * 60);
        if (minutes % 15) odd.push({ person, date: e.date || '', tgid: e.tgid, task: e.task,
                                     project: d.name || '', hours: e.hours, minutes });
        if (e.billable === false) {
          unbill[person] = (unbill[person] || 0) + e.hours;
          if (forTeam) teamUnbill[person] = (teamUnbill[person] || 0) + e.hours;
        }
        // Team Capacity slice: the carve-out this entry belongs to (e.carve), else its board.
        const slice = e.carve || d.name || g;
        if (forTeam) { const sm = teamSlices[slice] || (teamSlices[slice] = {}); sm[person] = (sm[person] || 0) + e.hours; }
        const ikey = (d.name || '') + ' | ' + e.task + ' | ' + person;
        // `slice` lets Team Capacity's drill-in file the task under its carve-out; the Task List
        // keeps grouping by `project` (the board).
        const it = items[ikey] || (items[ikey] = { tgid: e.tgid, task: e.task, project: d.name || '', slice, person: person, hours: 0, entries: 0 });
        it.hours += e.hours;
        it.entries += 1;
        // Same rollup again, but keyed by person + day + task, so the Daily Log can show
        // one row per task worked on that day and total each day's logged hours.
        const dkey = person + ' | ' + (e.date || '') + ' | ' + (d.name || '') + ' | ' + e.task;
        const dr = daily[dkey] || (daily[dkey] =
          { person: person, date: e.date || '', tgid: e.tgid, task: e.task, project: d.name || '', hours: 0, entries: 0 });
        dr.hours += e.hours;
        dr.entries += 1;
      });
    });
    projPersonCache[key] = byGid;
    teamSliceCache[key] = teamSlices;
    personStatsCache[key] = Object.keys(agg)
      // `unbillable` is the share of `hours` logged to unbillable work (UNBILLABLE_GIDS).
      // `teamHours` / `teamUnbillable` are the same without TEAM_CAPACITY_EXCLUDE projects —
      // what Team Capacity · Logged charts.
      .map(name => ({ name, hours: agg[name], unbillable: Math.min(unbill[name] || 0, agg[name]),
                      teamHours: teamAgg[name] || 0,
                      teamUnbillable: Math.min(teamUnbill[name] || 0, teamAgg[name] || 0) }))
      .sort((a, b) => b.hours - a.hours);
    itemStatsCache[key] = Object.values(items)
      // Group by project (A→Z), then heaviest items first within each project.
      .sort((a, b) => a.project.localeCompare(b.project)
        || b.hours - a.hours
        || a.task.localeCompare(b.task));
    oddEntryCache[key] = odd.sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1 : 0)
      || a.person.localeCompare(b.person) || a.task.localeCompare(b.task));   // newest first
    dailyStatsCache[key] = Object.values(daily)
      // Person (A→Z), then day (oldest first — the tab flips this when newest-first is on),
      // then heaviest task first within the day.
      .sort((a, b) => a.person.localeCompare(b.person)
        || (a.date < b.date ? -1 : a.date > b.date ? 1 : 0)
        || b.hours - a.hours
        || a.task.localeCompare(b.task));
    // Re-render the whole tab so the chart (which needs the per-project split) draws too.
    if (dashTab === 'actualproj') renderActualProj();
    else if (dashTab === 'actualdaily') renderActualDaily();
    else if (dashTab === 'teamactual') renderTeamActual();
    else if (dashTab === 'audit') renderAudit();
    updateAuditBadge();
    saveSnapshot();
  }

  // Logged Time's "Task list" section, under the donuts: every task worked on in the range,
  // grouped by project (heaviest first), with who logged it. Its Assignee filter sits in the
  // section heading and redraws only this section (the charts above stay). Reuses the per-item
  // rollup loadPersonStats builds (itemStatsCache).
  function teamItemList(key) {
    const allItems = itemStatsCache[key];
    if (!allItems) return;
    view.insertAdjacentHTML('beforeend', '<div id="item-list"></div>');
    const box = document.getElementById('item-list');
    const people = [...new Set(allItems.map(it => it.person))].sort((a, b) => a.localeCompare(b));
    const draw = () => {
      if (itemFilterPerson && !people.includes(itemFilterPerson)) itemFilterPerson = null;
      const items = itemFilterPerson ? allItems.filter(it => it.person === itemFilterPerson) : allItems;
      const tot = items.reduce((a, it) => a + it.hours, 0);
      const byProject = {};
      items.forEach(it => (byProject[it.project] = byProject[it.project] || []).push(it));
      const sections = Object.keys(byProject).map(proj => {
        const list = byProject[proj];
        const pTot = list.reduce((a, it) => a + it.hours, 0);
        return `<h3 class="person-h">${esc(proj)} <span class="muted">· ${h2(pTot)} h</span></h3>
          <table class="tasks">
            <thead><tr><th>Task</th><th>Logged by</th><th class="hours">Hours</th></tr></thead>
            <tbody>${list.map(it => `<tr><td>${taskLink(it.tgid, it.task)}</td><td>${esc(it.person)}</td>` +
              `<td class="hours">${h2(it.hours)} h</td></tr>`).join('')}</tbody>
          </table>`;
      }).join('');
      box.innerHTML = `<h2 class="section-h with-ctl"><span>Task list <span class="section-aside">${h2(tot)} h · ${plural(items.length, 'task')}</span></span>
          <select id="item-assignee" class="sec-select" aria-label="Assignee">
            <option value="">All assignees</option>
            ${people.map(p => `<option value="${esc(p)}"${p === itemFilterPerson ? ' selected' : ''}>${esc(p)}</option>`).join('')}
          </select></h2>` +
        (items.length ? sections : note(`No hours logged by ${itemFilterPerson} in ${rangeLabel(dateStart, dateEnd)}.`));
      box.querySelector('#item-assignee').onchange = e => { itemFilterPerson = e.target.value || null; draw(); };
    };
    draw();
  }

  // Time Audit: fetch every active project's estimated detail (served from the server's cache,
  // which /api/projects just filled), then re-render / refresh the nav badge.
  // force: re-read even when details are held (fresh data replacing the saved snapshot's).
  async function loadAudit(force) {
    if (auditLoading || (auditDetails && !force) || !estData) return;
    auditLoading = true;
    const gids = estData.filter(w => !isArchived(w)).map(w => w.gid);
    let details;
    try {
      details = await timed(`data: Time Audit details (${gids.length} projects)`,
                            Promise.all(gids.map(g => getJson('/api/project/' + g))));
    } catch (e) {
      auditLoading = false;
      if (dashTab === 'audit') { view.innerHTML = rangePicker() + fmtErr(e); wireRangeSel(); }
      return;
    }
    auditLoading = false;
    auditDetails = details;
    updateAuditBadge();
    saveSnapshot();
    if (dashTab === 'audit') renderAudit();
    if (dashTab === 'capacity') renderTab();   // its due-in-range lines come from these details
    if (dashTab === 'gantt') renderTab();      // the Gantt's tasks and hours come from them too
  }

  // Open tasks / subtasks whose logged time exceeds their estimate, from the project details.
  // A task's remaining is its estimate less its own time AND the time on its unestimated
  // subtasks (that work is covered by the parent's estimate, as on Team Capacity). A subtask
  // with an estimate of its own is its own budget; an unestimated one never shows by itself.
  function auditOverruns() {
    const rows = [];
    (auditDetails || []).forEach(d => (d.tasks || []).forEach(t => {
      const burn = (t.subtasks || []).filter(s => !s.hours).reduce((a, s) => a + s.actual, 0);
      const act = r2(t.actual + burn), rem = r2(t.hours - act);
      if (rem < 0 && (t.hours > 0 || auditUnestimated))
        rows.push({ gid: t.gid, name: t.name, context: '', project: d.name, assignee: t.assignee,
                    status: t.section, est: t.hours, act, rem });
      (t.subtasks || []).forEach(s => {
        const srem = r2(s.hours - s.actual);
        if (s.hours > 0 && !s.done && srem < 0)
          rows.push({ gid: s.gid, name: s.name, context: `subtask of "${t.name}"`, project: d.name,
                      assignee: s.assignee, status: s.section, est: s.hours, act: s.actual, rem: srem });
      });
    }));
    return rows.sort((a, b) => a.rem - b.rem || a.name.localeCompare(b.name));   // worst first
  }

  // iPhone-style count on the Time Audit nav item: every issue the tab lists (over-estimate
  // items + off-quarter entries in the selected range), ignoring the Assignee filter. Hidden at
  // zero, and until both halves have loaded so it never shows a partial count.
  function updateAuditBadge() {
    const odd = oddEntryCache[dateStart + ':' + dateEnd];
    const loggedReady = loggedData && (odd || !loggedData.some(w => w.hours > 0));
    auditBadgeCount = auditDetails && loggedReady ? auditOverruns().length + (odd || []).length : 0;
    const a = document.querySelector('.nav-item[data-tab="audit"]');
    if (!a) return;
    const old = a.querySelector('.nav-badge');
    if (old) old.remove();
    a.insertAdjacentHTML('beforeend', navBadge('audit'));
  }

  // Actual Hours › Time Audit: two hygiene lists for the PM — work that has run past its
  // estimate (needs re-estimating or a conversation), and time entries that aren't in
  // quarter-hour increments (need correcting before billing).
  function renderAudit() {
    if (!estData || !loggedData) { view.innerHTML = rangePicker() + note(LOADING); wireRangeSel(); return; }
    const key = dateStart + ':' + dateEnd, odd = oddEntryCache[key];
    const hasLogged = loggedData.some(w => w.hours > 0);
    if (!auditDetails || (hasLogged && !odd)) {
      view.innerHTML = rangePicker() + note(LOADING);
      wireRangeSel();
      loadAudit();
      if (hasLogged) loadPersonStats(key);
      return;
    }
    const allOver = auditOverruns(), allOdd = odd || [];
    const people = [...new Set(allOver.map(r => r.assignee).concat(allOdd.map(r => r.person)))]
                     .sort((a, b) => a.localeCompare(b));
    if (auditPerson && !people.includes(auditPerson)) auditPerson = null;
    const over = auditPerson ? allOver.filter(r => r.assignee === auditPerson) : allOver;
    const offq = auditPerson ? allOdd.filter(r => r.person === auditPerson) : allOdd;
    const overHours = r2(over.reduce((a, r) => a - r.rem, 0));
    const offHours = r2(offq.reduce((a, r) => a + r.hours, 0));

    const summary = summaryBar([
      { n: over.length, l: 'Over estimate', neg: over.length > 0 },
      { n: h2(overHours) + ' h', l: 'Logged past estimate', neg: overHours > 0 },
      { n: offq.length, l: 'Off-quarter entries', neg: offq.length > 0 },
      { n: h2(offHours) + ' h', l: 'In off-quarter entries' },
    ]);
    const picker = rangePicker(`<span class="tb-group"><span class="tb-label">Assignee</span>
      <select id="audit-assignee">
        <option value="">All assignees</option>
        ${people.map(p => `<option value="${esc(p)}"${p === auditPerson ? ' selected' : ''}>${esc(p)}</option>`).join('')}
      </select></span>
      <span class="tb-sep"></span>
      <span class="tb-group"><span class="tb-label">Over estimate</span>
      <label class="chk"><input type="checkbox" id="audit-unest" ${auditUnestimated ? 'checked' : ''}>Include unestimated tasks</label></span>`);

    const who = auditPerson ? ` for ${auditPerson}` : '';
    const overTable = over.length ? `<table class="tasks">
        <thead><tr><th>Task</th><th>Project</th><th>Assignee</th><th>Status</th>
          <th class="hours">Estimated</th><th class="hours">Logged</th><th class="hours">Remaining</th></tr></thead>
        <tbody>${over.map(r => `<tr><td>${taskLink(r.gid, r.name)}${r.context ? ` <span class="muted">(${esc(r.context)})</span>` : ''}</td>
          <td>${esc(r.project)}</td><td>${esc(r.assignee)}</td>
          <td>${r.status ? esc(r.status) : `<span class="badge none">${NO_STATUS}</span>`}</td>
          <td class="hours">${h2(r.est)} h</td><td class="hours">${h2(r.act)} h</td>
          <td class="hours neg">${h2(r.rem)} h</td></tr>`).join('')}</tbody>
      </table>` : note(`No open tasks are over their estimate${who}.`);
    const offTable = !hasLogged ? note(`No hours logged in ${rangeLabel(dateStart, dateEnd)}.`)
      : offq.length ? `<table class="tasks">
        <thead><tr><th>Date</th><th>Task</th><th>Project</th><th>Logged by</th>
          <th class="hours">Minutes</th><th class="hours">Hours</th></tr></thead>
        <tbody>${offq.map(r => `<tr><td>${esc(r.date)}</td><td>${taskLink(r.tgid, r.task)}</td>
          <td>${esc(r.project)}</td><td>${esc(r.person)}</td>
          <td class="hours">${r.minutes}</td><td class="hours">${h2(r.hours)} h</td></tr>`).join('')}</tbody>
      </table>` : note(`Every time entry${who} in ${rangeLabel(dateStart, dateEnd)} is a multiple of 0.25 h.`);

    view.innerHTML = summary + picker +
      `<h2 class="section-h flush">Over estimate · ${plural(over.length, 'item')} · ${h2(overHours)} h over</h2>` + overTable +
      `<h2 class="section-h">Not in 0.25 h increments · ${plural(offq.length, 'entry', 'entries')}</h2>` + offTable;
    wireRangeSel();
    updateAuditBadge();
    const sel = document.getElementById('audit-assignee');
    if (sel) sel.onchange = () => { auditPerson = sel.value || null; renderAudit(); };
    const ue = document.getElementById('audit-unest');
    if (ue) ue.onchange = () => { auditUnestimated = ue.checked; renderAudit(); };
  }

  // Actual Hours › Daily Log: for each person, a day-by-day list of everything they logged
  // time to in the selected range — one table per day (task, project, hours) with that day's
  // total. Reuses the per-person/per-day rollup loadPersonStats builds from the time entries.
  function renderActualDaily() {
    if (!loggedData) { view.innerHTML = rangePicker() + note(LOADING); wireRangeSel(); return; }
    if (!loggedData.some(w => w.hours > 0)) {
      view.innerHTML = rangePicker() + note(`No hours logged in ${rangeLabel(dateStart, dateEnd)}.`);
      wireRangeSel(); return;
    }
    const key = dateStart + ':' + dateEnd, allRows = dailyStatsCache[key];
    if (!allRows) {
      view.innerHTML = rangePicker() + note(LOADING);
      wireRangeSel();
      loadPersonStats(key);
      return;
    }
    // Assignee filter: same behaviour as the Task List tab — a remembered person who logged
    // nothing in this range falls back to showing everyone.
    const people = [...new Set(allRows.map(r => r.person))].sort((a, b) => a.localeCompare(b));
    // First time this tab has data: open on whoever is signed in, so you land on your own log.
    // If the PAT owner logged nothing in this range (or /api/me failed), stay on all assignees.
    // Waits for /api/me (meKnown): a render from the saved snapshot can come before it answers.
    if (!dailyFilterInit && meKnown) {
      if (currentUser && people.includes(currentUser)) dailyFilterPerson = currentUser;
      dailyFilterInit = true;
    }
    if (dailyFilterPerson && !people.includes(dailyFilterPerson)) dailyFilterPerson = null;
    const rows = dailyFilterPerson ? allRows.filter(r => r.person === dailyFilterPerson) : allRows;
    // Range, assignee and day order all live in the one toolbar this tab shows.
    const picker = rangePicker(`<span class="tb-group"><span class="tb-label">Assignee</span>
      <select id="daily-assignee">
        <option value="">All assignees</option>
        ${people.map(p => `<option value="${esc(p)}"${p === dailyFilterPerson ? ' selected' : ''}>${esc(p)}</option>`).join('')}
      </select></span>
      <span class="tb-group"><span class="tb-label">Order</span>
      <select id="daily-order">
        <option value="old"${dailyNewestFirst ? '' : ' selected'}>Oldest day first</option>
        <option value="new"${dailyNewestFirst ? ' selected' : ''}>Newest day first</option>
      </select></span>`);
    // No headline stat strip here (by request): each person's heading carries their totals.
    // Group person → day. `rows` is already sorted person A→Z then date ascending, so the
    // key order holds; only the day order flips when "newest first" is selected.
    const byPerson = {};
    rows.forEach(r => {
      const p = byPerson[r.person] = byPerson[r.person] || {};
      (p[r.date] = p[r.date] || []).push(r);
    });
    // Per person: a heading (total, days worked, average per day), then one row per week laid out
    // as five columns, Monday to Friday. A day card heads with the weekday and date, the day's
    // total, and a thin bar split by project (each in its projectColor), over one row per task —
    // a project-colored dot, the task, its project underneath, and the hours. A weekday with no
    // time says so (or "Holiday"); days outside the range or still ahead stay blank. Time logged
    // on a weekend gets its own card after that week's five. Newest/oldest flips the week order.
    const isoOf = dt => `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`;
    const addDays = (iso, n) => { const dt = new Date(iso + 'T00:00:00'); dt.setDate(dt.getDate() + n); return isoOf(dt); };
    const mondayOf = iso => { const dt = new Date(iso + 'T00:00:00'); return addDays(iso, -((dt.getDay() + 6) % 7)); };
    const todayIso = isoToday();
    const dayCard = (d, list) => {
      const dt = new Date(d + 'T00:00:00');
      const wk = dt.toLocaleDateString('en-US', { weekday: 'short' });
      const md = dt.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
      const off = dt.getDay() === 0 || dt.getDay() === 6;
      if (!list) {
        const inRange = d >= dateStart && d <= dateEnd && d <= todayIso;
        const msg = !inRange ? '' : HOLIDAYS.has(d) ? 'Holiday' : 'No time logged';
        return `<div class="dl-day empty${inRange ? '' : ' blank'}">
            <div class="dl-head"><div class="dl-date"><b>${esc(wk)}</b><span>${esc(md)}</span></div></div>
            ${msg ? `<div class="dl-none">${msg}</div>` : ''}</div>`;
      }
      list = list.slice().sort((x, y) => y.hours - x.hours || x.task.localeCompare(y.task));
      const dTot = list.reduce((acc, r) => acc + r.hours, 0);
      const byProj = {};
      list.forEach(r => { byProj[r.project] = (byProj[r.project] || 0) + r.hours; });
      const split = Object.entries(byProj).sort((x, y) => y[1] - x[1]).map(([proj, h]) =>
        `<i style="width:${dTot ? (h / dTot * 100).toFixed(2) : 0}%;background:${projectColor(proj)}" title="${esc(proj)} · ${h2(h)} h"></i>`).join('');
      return `<div class="dl-day${off || HOLIDAYS.has(d) ? ' off' : ''}">
          <div class="dl-head">
            <div class="dl-date"><b>${esc(wk)}</b><span>${esc(md)}</span></div>
            <div class="dl-tot">${h2(dTot)} h</div>
          </div>
          <div class="dl-split">${split}</div>
          <div class="dl-rows">${list.map(r => `
            <div class="dl-row">
              <i class="dl-dot" style="background:${projectColor(r.project)}"></i>
              <div class="dl-task"><div class="dl-name">${taskLink(r.tgid, r.task)}</div><div class="dl-proj">${esc(r.project)}</div></div>
              <div class="dl-h">${h2(r.hours)}</div>
            </div>`).join('')}
          </div>
        </div>`;
    };
    const sections = Object.keys(byPerson).map((person, pi) => {
      const dayMap = byPerson[person];
      const dayKeys = Object.keys(dayMap).filter(Boolean);
      const pTot = Object.values(dayMap).reduce((acc, list) => acc + list.reduce((x, r) => x + r.hours, 0), 0);
      const weeks = [...new Set(dayKeys.map(mondayOf))].sort();
      if (dailyNewestFirst) weeks.reverse();
      const weekRows = weeks.map(mon => {
        const days = [0, 1, 2, 3, 4].map(i => addDays(mon, i));
        const weekend = [5, 6].map(i => addDays(mon, i)).filter(d => dayMap[d]);
        const wTot = [...days, ...weekend].reduce((acc, d) => acc + (dayMap[d] || []).reduce((x, r) => x + r.hours, 0), 0);
        return `<div class="dl-week">
            <div class="dl-week-h">Week of ${esc(new Date(mon + 'T00:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric' }))}
              <span>${h2(wTot)} h</span></div>
            <div class="dl-grid">${days.map(d => dayCard(d, dayMap[d])).join('')}${weekend.map(d => dayCard(d, dayMap[d])).join('')}</div>
          </div>`;
      }).join('');
      const nDays = dayKeys.length;
      return `<h2 class="section-h${pi ? '' : ' flush'}">${esc(person)} <span class="section-aside">${h2(pTot)} h · ${plural(nDays, 'day')} · ${h2(nDays ? pTot / nDays : 0)} h/day</span></h2>
        ${weekRows}`;
    }).join('');
    const noneMsg = rows.length ? '' : note(`No hours logged by ${dailyFilterPerson} in ${rangeLabel(dateStart, dateEnd)}.`);
    view.innerHTML = picker + (noneMsg || sections);
    wireRangeSel();
    const sel = document.getElementById('daily-assignee');
    if (sel) sel.onchange = () => { dailyFilterPerson = sel.value || null; dailyFilterInit = true; renderActualDaily(); };
    const ord = document.getElementById('daily-order');
    if (ord) ord.onchange = () => { dailyNewestFirst = ord.value === 'new'; renderActualDaily(); };
  }

  // Estimated Hours › Gantt. Rows: each project on Team Capacity · Estimated (active, not
  // TEAM_CAPACITY_EXCLUDE) that has open estimated work → its headings (shared Firestore plan),
  // each with the tasks put under it → then every other open, estimated, assigned task, filled
  // in automatically (Unassigned tasks are left out). Hours come from the estimated project details (auditDetails, server-cached —
  // no Asana calls): a task counts its own estimate plus its open subtasks'. A bar is the task's
  // saved plan dates, else an automatic span (ganttAutoSpan: remaining hours back from the Asana
  // due date). A heading's bar spans its tasks. Signed in, bars drag (and stretch from their
  // ends); moving a heading carries its tasks. Each task bar marks its Asana due date (◆).
  // Nothing here writes to Asana.
  function renderGantt() {
    planInit(); planWatch();
    // Availability: when the team is booked and when there's room to slot work in. Each open task's
  // remaining hours are spread evenly over the work days of its Gantt bar from today on (an overdue
  // task lands on the next work day), then summed per person per week against their capacity —
  // TEAM_DAILY_HOURS × the week's remaining work days (weekends and HOLIDAYS excluded). Built from
  // the same bars as the task timeline, so dragging a bar there moves the booking here.
  function renderAvailability(projects) {
    const today = isoToday(), nW = gantt.weeks;
    const mon0 = ganttDay(today, -((new Date(today + 'T00:00:00Z').getUTCDay() + 6) % 7));
    const weeks = Array.from({ length: nW }, (_, i) => ganttDay(mon0, 7 * i));
    const capDays = weeks.map(w => { let n = 0;
      for (let i = 0; i < 7; i++) { const d = ganttDay(w, i); if (d >= today && ganttWorkday(d)) n++; } return n; });
    const firstWork = ganttWorkdays(today, 1, 1);
    const book = {}, why = {};
    let later = 0;
    projects.forEach(p => [...p.heads.flatMap(x => x.rows), ...p.loose].forEach(r => {
      const it = r.item;
      if (!it || it.left <= 0) return;
      const who = it.assignee;
      book[who] = book[who] || weeks.map(() => 0);
      why[who] = why[who] || weeks.map(() => ({}));
      const key = `${p.name} · ${it.name}`;
      const add = (d, h) => {
        const w = Math.floor(ganttDiff(mon0, d) / 7);
        if (w < 0 || w >= nW) { later += h; return; }
        book[who][w] += h;
        why[who][w][key] = (why[who][w][key] || 0) + h;
      };
      // A scheduled task books exactly the hours the timeline packed into each day.
      if (r.alloc) { Object.entries(r.alloc).forEach(([d, h]) => add(d, h)); return; }
      const days = [];
      for (let d = r.span.start > today ? r.span.start : today, k = 0; d <= r.span.end && k < 800; d = ganttDay(d, 1), k++)
        if (ganttWorkday(d)) days.push(d);
      if (!days.length) days.push(firstWork);   // overdue: all of it is due now
      const per = it.left / days.length;
      days.forEach(d => add(d, per));
    }));
    const others = Object.keys(book).filter(n => n !== 'Unassigned' && !TEAM_MEMBERS.includes(n)).sort();
    const people = [...TEAM_MEMBERS, ...others];
    const capOf = (n, w) => TEAM_DAILY_HOURS * capDays[w];
    const teamBook = weeks.map((_, w) => people.reduce((a, n) => a + ((book[n] || [])[w] || 0), 0));
    const teamCap = weeks.map((_, w) => people.reduce((a, n) => a + capOf(n, w), 0));
    // A cell: hours free (or over) in big type, a bar of how booked it is, booked / capacity below.
    const cell = (h, cap, tip) => {
      const pct = cap ? h / cap : (h > 0 ? 2 : 0), free = cap - h;
      const cls = !cap ? 'none' : pct > 1.005 ? 'over' : pct >= .85 ? 'full' : pct >= .5 ? 'mid' : 'open';
      const big = !cap ? '—' : free >= 0 ? `${h2(free)} h` : `+${h2(-free)} h`;
      const lab = !cap ? 'no work days' : free >= 0 ? 'free' : 'over';
      return `<td class="av-c ${cls}" title="${escA(tip)}"><div class="av-n">${big}<span>${lab}</span></div>
        <div class="av-bar"><i style="width:${Math.min(100, pct * 100).toFixed(0)}%"></i></div>
        <div class="av-s">${h2(h)} / ${h2(cap)} h</div></td>`;
    };
    const tipOf = (n, w, h, cap) => {
      const list = Object.entries(((why[n] || [])[w]) || {}).sort((a, b) => b[1] - a[1]);
      return `${n} · week of ${shortDate(weeks[w])} · ${h2(h)} of ${h2(cap)} h booked` +
        (list.length ? '\n' + list.slice(0, 10).map(([k, v]) => `${h2(v)} h  ${k}`).join('\n') +
          (list.length > 10 ? `\n… and ${list.length - 10} more` : '') : '\nNothing booked');
    };
    const head = weeks.map((w, i) => `<th class="av-wk${i === 0 ? ' now' : ''}">${i === 0 ? 'This week' : esc(shortDate(w))}
        <span>${capDays[i]} work ${capDays[i] === 1 ? 'day' : 'days'}</span></th>`).join('');
    const teamRow = `<tr class="av-team"><th class="av-who">Team<span>${plural(people.length, 'person', 'people')}</span></th>` +
      weeks.map((_, w) => cell(teamBook[w], teamCap[w], `Team · week of ${shortDate(weeks[w])} · ${h2(teamBook[w])} of ${h2(teamCap[w])} h booked`)).join('') + '</tr>';
    const personRows = people.map(n => `<tr><th class="av-who"><i class="dt-dot" style="background:${personColor(n)}"></i>${esc(n)}</th>` +
      weeks.map((_, w) => { const h = (book[n] || [])[w] || 0, cap = capOf(n, w); return cell(h, cap, tipOf(n, w, h, cap)); }).join('') + '</tr>').join('');
    const un = book.Unassigned;
    const unRow = un ? `<tr class="av-un"><th class="av-who"><i class="dt-dot" style="background:${personColor('Unassigned')}"></i>Unassigned<span>not yet on anyone's plate</span></th>` +
      weeks.map((_, w) => `<td class="av-c none" title="${escA(tipOf('Unassigned', w, un[w], 0))}"><div class="av-n">${un[w] ? h2(un[w]) + ' h' : '—'}</div></td>`).join('') + '</tr>' : '';
    // Headline numbers: room this week, room over the next four, and the first week with real slack.
    const sumW = (arr, a, b) => arr.slice(a, b).reduce((x, y) => x + y, 0);
    const free4 = sumW(teamCap, 0, 4) - sumW(teamBook, 0, 4);
    const openIdx = weeks.findIndex((_, w) => teamCap[w] && (teamCap[w] - teamBook[w]) / teamCap[w] >= .25);
    const overCells = people.reduce((a, n) => a + weeks.filter((_, w) => ((book[n] || [])[w] || 0) > capOf(n, w) + .005).length, 0);
    const summary = summaryBar([
      { n: h2(teamCap[0] - teamBook[0]) + ' h', l: 'Free this week', neg: teamCap[0] - teamBook[0] < 0 },
      { n: h2(free4) + ' h', l: 'Free next 4 weeks', neg: free4 < 0 },
      { n: (sumW(teamCap, 0, 4) ? (sumW(teamBook, 0, 4) / sumW(teamCap, 0, 4) * 100).toFixed(0) : '0') + '%', l: 'Booked next 4 weeks' },
      { n: openIdx < 0 ? '—' : openIdx === 0 ? 'This week' : shortDate(weeks[openIdx]), l: 'First week 25%+ free' },
      { n: overCells, l: 'Overbooked person-weeks', neg: overCells > 0 },
    ], 'est');
    const key = `<div class="av-key">
        <span class="av-k open"><i></i>Open</span><span class="av-k mid"><i></i>Half booked</span>
        <span class="av-k full"><i></i>Nearly full</span><span class="av-k over"><i></i>Overbooked</span>
        <span class="av-k-note">Booked = each task's remaining hours as the timeline schedules them · capacity ${h2(TEAM_DAILY_HOURS)} h per work day${later > 0 ? ` · ${h2(later)} h booked beyond week ${nW}` : ''}</span>
      </div>`;
    view.innerHTML = summary + toolbar + (plan.error ? note(plan.error) : '') + key +
      `<div class="av-wrap"><table class="av">
        <thead><tr><th class="av-who"></th>${head}</tr></thead>
        <tbody>${teamRow}${personRows}${unRow}</tbody></table></div>`;
    planWire(view); wireView();
  }

    // esc() leaves quotes alone; attribute values (hover titles) need them escaped too.
    const escA = v => esc(v).replace(/"/g, '&quot;');
    const signedIn = plan.status === 'in';
    const toolbar = `<div class="toolbar">
        ${signedIn ? '' : `<span class="tb-group"><span class="tb-label">Planning</span>
          <button class="btn plan-signin">Sign in with Google</button></span><span class="tb-sep"></span>`}
        <span class="tb-group"><span class="tb-label">View</span>
          <select id="g-view">
            <option value="timeline"${gantt.view === 'timeline' ? ' selected' : ''}>Task timeline</option>
            <option value="avail"${gantt.view === 'avail' ? ' selected' : ''}>Availability</option>
          </select></span>
        <span class="tb-sep"></span>
        ${gantt.view === 'avail' ? `<span class="tb-group"><span class="tb-label">Weeks</span>
          <select id="g-weeks">${[8, 12, 26].map(n => `<option value="${n}"${gantt.weeks === n ? ' selected' : ''}>Next ${n}</option>`).join('')}</select></span>` : `
        <span class="tb-group"><span class="tb-label">Zoom</span>
          <button class="btn g-tb" id="g-zout" ${gantt.fit || gantt.zoom ? '' : 'disabled'}>${icon('zoom-out')}Zoom out</button>
          <button class="btn g-tb" id="g-zin" ${gantt.fit || gantt.zoom < GANTT_ZOOM.length - 1 ? '' : 'disabled'}>${icon('zoom-in')}Zoom in</button>
          <button class="btn g-tb${gantt.fit ? ' on' : ''}" id="g-fit">${icon('scan')}Zoom to fit</button>
          <button class="btn g-tb" id="g-today">${icon('calendar-days')}Today</button></span>
        <span class="tb-sep"></span>
        <span class="tb-group"><span class="tb-label">Rows</span>
          <button class="btn g-tb" id="g-expand">${icon('chevrons-up-down')}Expand all</button>
          <button class="btn g-tb" id="g-collapse">${icon('chevrons-down-up')}Collapse all</button></span>`}
      </div>`;
    // The View switch is wired on every render path (loading and signed-out included).
    const wireView = () => {
      const v = document.getElementById('g-view');
      if (v) v.onchange = () => { gantt.view = v.value === 'timeline' ? 'timeline' : 'avail'; renderGantt(); };
      const w = document.getElementById('g-weeks');
      if (w) w.onchange = () => { gantt.weeks = Number(w.value) || 12; ganttSavePref('ganttWeeks', gantt.weeks); renderGantt(); };
    };
    const errHtml = plan.error ? note(plan.error) : '';
    if (!estData || !auditDetails || (signedIn && !gantt.loaded)) {
      view.innerHTML = toolbar + errHtml + note(LOADING);
      planWire(view); wireView();
      if (estData && !auditDetails) loadAudit();
      return;
    }
    if (!signedIn) {
      view.innerHTML = toolbar + errHtml + note('Sign in with Google to see and edit the shared Gantt plan.');
      planWire(view); wireView();
      return;
    }

    // The work items are Team Capacity · Estimated's own rows (teamData.breakdown): every task AND
    // subtask under its own assignee, due in the sidebar's date range (a subtask with no due date
    // takes its parent's), through that tab's status filter — so each person's Left here is the
    // same "remaining" as their bar there (Σ estimated − Σ actual). Time logged past an estimate,
    // or on an unestimated item, has no hours left of its own; it's netted against the person's
    // other open items (same project first) so the totals still agree. Anything else open —
    // due outside the range, or with no due date — is left off the chart, grouped or not.
    const items = {}, outOfRange = new Set(), carveNames = new Set();
    const boardGid = {};
    (estData || []).forEach(w => { boardGid[w.name] = w.gid; });
    const inWin = due => !!due && due >= dateStart && due <= dateEnd;
    Object.entries((teamData && teamData.breakdown) || {}).forEach(([who, entries]) => {
      const rows = [];
      (entries || []).forEach(e => (e.tasks || []).forEach(t => {
        if (!inWin(t.due) || !teamStatusOn(t.status)) return;
        // A carve-out (Update Tuesday, Support Tickets, …) is its own project here, as on Team
        // Capacity: id 'carve:<name>'. Everything else stays under its Asana board.
        const board = e.project && e.project !== e.board ? 'carve:' + e.project : (boardGid[e.board] || '');
        if (board.startsWith('carve:')) carveNames.add(e.project);
        rows.push({ t, board, raw: (t.estimated || 0) - (t.actual || 0) });
      }));
      const pos = rows.filter(r => r.raw > 0);
      const payFrom = (list, amount) => {
        list.slice().sort((a, b) => b.raw - a.raw).forEach(r => {
          const k = Math.min(r.raw, amount); r.raw -= k; amount -= k; });
        return amount;
      };
      const debt = {};
      rows.forEach(r => { if (r.raw < 0) debt[r.board] = (debt[r.board] || 0) - r.raw; });
      const rest = Object.entries(debt).reduce((a, [b, amt]) => a + payFrom(pos.filter(r => r.board === b), amt), 0);
      if (rest > 0) payFrom(pos, rest);
      rows.forEach(({ t, board, raw }) => {
        if (!(t.estimated > 0)) return;
        items[t.gid] = { gid: t.gid, name: t.name, assignee: who, due: t.due, project: board,
                         est: r2(t.estimated), act: r2(t.actual || 0), left: r2(Math.max(0, raw)),
                         // Only assigned work is pulled in (listed, or offered under + Task).
                         assigned: who !== 'Unassigned' };
      });
    });
    // Open work the chart knows of but isn't showing (a group keeps it hidden, not "gone").
    auditDetails.forEach(d => (d.tasks || []).forEach(t => {
      if (!items[t.gid]) outOfRange.add(t.gid);
      (t.subtasks || []).forEach(s => { if (!items[s.gid]) outOfRange.add(s.gid); });
    }));
    const H = gantt.headings, L = gantt.loose || {};
    const inHeading = new Set(Object.values(H).flatMap(h => Object.keys(h.tasks || {})));
    const headingsOf = gid => Object.entries(H).filter(([, h]) => h.project === gid);
    // A loose task's bar: its dragged dates, else the automatic span.
    const looseSpan = it => L[it.gid] ? { start: L[it.gid].start, end: L[it.gid].end } : ganttAutoSpan(it);
    const nameOf = r => r.item ? r.item.name : (r.plan.name || 'Task');
    const byStart = (a, b) => a.span.start.localeCompare(b.span.start) || nameOf(a).localeCompare(nameOf(b));
    // due = the latest Asana due date among the rows (what a project / group row shows).
    const sumOf = rs => rs.reduce((a, r) => r.item
      ? { est: a.est + r.item.est, act: a.act + r.item.act, left: a.left + r.item.left,
          due: r.item.due && (!a.due || r.item.due > a.due) ? r.item.due : a.due } : a, { est: 0, act: 0, left: 0, due: '' });
    const spanOf = rs => rs.length ? { start: rs.map(r => r.span.start).sort()[0], end: rs.map(r => r.span.end).sort().pop() } : null;

    // Projects as Team Capacity · Estimated sees them — its carve-outs as projects of their own —
    // keeping those with open estimated work or a heading.
    const projSrc = [...estData.filter(w => !isArchived(w) && !teamCapacityExcluded(w.gid, w.name)),
                     ...[...carveNames].map(n => ({ gid: 'carve:' + n, name: n }))];
    const projects = projSrc.map(w => {
      const heads = headingsOf(w.gid).map(([hid, h]) => {
        const rows = Object.entries(h.tasks || {}).filter(([g]) => !outOfRange.has(g)).map(([g, t]) =>
          ({ gid: g, plan: t, item: items[g], span: { start: t.start, end: t.end } })).sort(byStart);
        const span = spanOf(rows) || { start: h.start, end: h.end };
        return { hid, h, rows, span, st: sumOf(rows), hiddenAll: !rows.length && Object.keys(h.tasks || {}).length > 0 };
      }).filter(x => !x.hiddenAll)   // a group whose tasks are all due outside the range
        .sort((a, b) => a.span.start.localeCompare(b.span.start) || a.h.name.localeCompare(b.h.name));
      const loose = Object.values(items).filter(it => it.project === w.gid && it.est > 0 && it.assigned && !inHeading.has(it.gid))
        .map(it => ({ gid: it.gid, plan: null, item: it, span: looseSpan(it) })).sort(byStart);
      const all = [...heads.map(x => ({ span: x.span })), ...loose];
      const st = sumOf([...heads.flatMap(x => x.rows), ...loose]);
      return { gid: w.gid, name: w.name, heads, loose, st, span: spanOf(all) };
    }).filter(p => p.heads.length || p.loose.length)
      .sort((a, b) => b.st.left - a.st.left || a.name.localeCompare(b.name));

    // What's physically possible: each person works TEAM_DAILY_HOURS a work day, one stretch of
    // work after another — never more. Their open tasks are packed into those hours from today on,
    // in order of the date they may start (a dragged bar's start; undragged = today), then pinned
    // before unpinned, then earliest due date. A task takes its remaining hours from whatever is
    // still free on each work day, so a bar's length comes from its hours, and dragging one only
    // sets the earliest it can start — the person's other work flows around it. `late` = it can't
    // finish by its Asana due date. `alloc` = { day: hours } (what Availability books).
    // Unassigned, fully-burned and no-longer-open tasks keep their plain bars.
    const schedOf = {};
    (() => {
      const first = ganttWorkdays(isoToday(), 1, 1), byWho = {};
      let seqN = 0;
      projects.forEach(p => [...p.heads.flatMap(x => x.rows), ...p.loose].forEach(r => {
        if (!r.item || r.item.left <= 0 || r.item.assignee === 'Unassigned') return;
        const pin = r.plan ? r.plan.start : (L[r.gid] && L[r.gid].start);
        r.pinned = !!pin;
        r.want = pin && pin > first ? ganttWorkdays(pin, 1, 1) : first;
        (byWho[r.item.assignee] = byWho[r.item.assignee] || []).push(r);
      }));
      Object.values(byWho).forEach(list => {
        // One project at a time: a person finishes their tasks on one project before starting the
        // next. Projects queue by their earliest allowed start, then earliest due date; tasks within
        // a project by the same rule.
        const blk = {};
        list.forEach(r => {
          const b = blk[r.item.project] = blk[r.item.project] || { want: r.want, due: r.item.due || '9999' };
          if (r.want < b.want) b.want = r.want;
          if ((r.item.due || '9999') < b.due) b.due = r.item.due || '9999';
        });
        const projName = g => (projects.find(p => p.gid === g) || {}).name || '';
        list.sort((a, b) => {
          const A = blk[a.item.project], B = blk[b.item.project];
          return A.want.localeCompare(B.want) || A.due.localeCompare(B.due) ||
            (a.item.project === b.item.project ? 0 : projName(a.item.project).localeCompare(projName(b.item.project))) ||
            a.want.localeCompare(b.want) || (b.pinned - a.pinned) ||
            (a.item.due || '9999').localeCompare(b.item.due || '9999') || a.item.name.localeCompare(b.item.name);
        });
        // Strictly in that order: a task starts where the previous one ended (sharing that day's
        // leftover hours), or later if it was dragged later — never back-filling an earlier gap,
        // which would put the person on two projects at once.
        const used = {};
        let cursor = first;
        list.forEach(r => {
          r.seq = seqN++;   // schedule order (People rows lay blocks out in it)
          let need = r.item.left, start = null, end = null;
          const alloc = {};
          for (let d = r.want > cursor ? r.want : cursor, k = 0; need > 1e-6 && k < 3000; d = ganttDay(d, 1), k++) {
            if (!ganttWorkday(d)) continue;
            const free = TEAM_DAILY_HOURS - (used[d] || 0);
            if (free <= 1e-6) continue;
            const take = Math.min(free, need);
            used[d] = (used[d] || 0) + take; alloc[d] = take; need -= take;
            if (!start) start = d;
            end = d;
          }
          r.span = { start, end, auto: !r.pinned, nodue: !r.item.due, late: !!r.item.due && end > r.item.due };
          r.alloc = alloc;
          schedOf[r.gid] = r.span;
          if (end) cursor = end;
        });
      });
      // Groups and projects span their (re-scheduled) tasks.
      projects.forEach(p => {
        p.heads.forEach(x => { x.rows.sort(byStart); x.span = spanOf(x.rows) || { start: x.h.start, end: x.h.end }; });
        p.heads.sort((a, b) => a.span.start.localeCompare(b.span.start) || a.h.name.localeCompare(b.h.name));
        p.loose.sort(byStart);
        p.span = spanOf([...p.heads.map(x => ({ span: x.span })), ...p.loose]);
        p.late = [...p.heads.flatMap(x => x.rows), ...p.loose].filter(r => r.span.late).length;
      });
    })();
    // A task's bar as drawn (scheduled, else its saved / automatic dates).
    const shownSpan = (gid, fallback) => schedOf[gid] || fallback;

    if (gantt.view === 'avail') { renderAvailability(projects); return; }

    // The timeline: a week before the earliest bar (or today), Monday-aligned, to at least ten
    // weeks out and two weeks past the last bar.
    const today = isoToday(), dates = [today];
    projects.forEach(p => { if (p.span) dates.push(p.span.start, p.span.end); });
    dates.push(dateEnd);   // the free stretches run to the end of the range
    const sorted = dates.filter(Boolean).sort();
    let t0 = ganttDay([sorted[0], ganttDay(today, -7)].sort()[0], -7);
    t0 = ganttDay(t0, -((new Date(t0 + 'T00:00:00Z').getUTCDay() + 6) % 7));   // back to Monday
    const t1 = [ganttDay(today, 70), ganttDay(sorted[sorted.length - 1], 14)].sort()[1];
    // Columns are work days only — weekends and HOLIDAYS are left out of the timeline. A date that
    // falls on one maps to the next work day (a bar's start) or the one before (its end).
    const workCols = [];
    for (let i = 0, n = ganttDiff(t0, t1); i <= n; i++) { const d = ganttDay(t0, i); if (ganttWorkday(d)) workCols.push(d); }
    const colIdx = new Map(workCols.map((d, i) => [d, i]));
    const colAt = (iso, dir) => {   // dir +1: next work day, -1: previous
      if (colIdx.has(iso)) return colIdx.get(iso);
      if (iso < workCols[0]) return 0;
      if (iso > workCols[workCols.length - 1]) return workCols.length - 1;
      let d = iso;
      for (let k = 0; k < 30 && !colIdx.has(d); k++) d = ganttDay(d, dir);
      return colIdx.has(d) ? colIdx.get(d) : 0;
    };
    const nDays = workCols.length;
    // Zoom to fit: the whole timeline across the visible width (less the label column).
    const fitW = Math.max(4, ((view.clientWidth || 1200) - 520 - 4) / nDays);
    const dayW = gantt.fit ? fitW : GANTT_ZOOM[gantt.zoom];
    const W = nDays * dayW;
    const X = iso => colAt(iso, 1) * dayW;
    const wid = s => Math.max(1, colAt(s.end, -1) - colAt(s.start, 1) + 1) * dayW;
    const pctOf = (a, b) => b > 0 ? Math.min(100, a / b * 100) : 0;

    // Header: a week label over its work days, then day numbers. Weeks start at their first work
    // day (a Monday holiday moves it to Tuesday); a stronger line marks each week in the grid.
    const weekOf = iso => ganttDay(iso, -((new Date(iso + 'T00:00:00Z').getUTCDay() + 6) % 7));
    const todayCol = colAt(today, 1);
    let weeks = '', days = '', shade = '';
    workCols.forEach((iso, i) => {
      const first = !i || weekOf(workCols[i - 1]) !== weekOf(iso);
      if (first) {
        let n = 1; while (i + n < nDays && weekOf(workCols[i + n]) === weekOf(iso)) n++;
        weeks += `<div class="g-wk" style="left:${i * dayW}px;width:${n * dayW}px">${dayW * n >= 48 ? esc(shortDate(iso)) : ''}</div>`;
        if (i) shade += `<i class="g-wkline" style="left:${i * dayW}px"></i>`;
      }
      days += `<div class="g-dy${first ? ' wk' : ''}${i === todayCol ? ' today' : ''}" style="width:${dayW}px">${dayW >= 18 ? Number(iso.slice(8)) : ''}</div>`;
    });
    // Today: its whole column is tinted and a labelled line runs down the middle (on a weekend
    // or holiday, the next work day).
    shade += `<i class="g-today-col" style="left:${todayCol * dayW}px;width:${dayW}px"></i>`;
    // Due shows red once it has passed on work that still has hours left.
    const dueCol = (due, left) => `<span class="g-col g-duecol${due && due < today && left > 0 ? ' neg' : ''}"${due ? ` title="Due ${escA(fmtDate(due))}"` : ''}>${due ? esc(shortDate(due)) : '—'}</span>`;
    const cols = (est, left, due) => `${dueCol(due, left)}<span class="g-col">${h2(est)}</span><span class="g-col g-left">${h2(left)}</span>`;
    const noCols = '<span class="g-col g-duecol"></span><span class="g-col"></span><span class="g-col"></span>';
    const track = inner => `<div class="g-track" style="width:${W}px">${inner || ''}</div>`;
    // One task row under a person: the project's color, the project as its sub-label. hid = the
    // group it was put in (older plans), which the ✕ takes it out of.
    const taskRow = (r, hid, color, sub) => {
      const { gid, item, span } = r, name = nameOf(r);
      const tip = `${name} · ${rangeLabel(span.start, span.end)}${span.auto ? ' (scheduled automatically)' : ' (dragged start)'}` +
        (item ? ` · ${h2(item.est)} h est · ${h2(item.left)} h left at ${h2(TEAM_DAILY_HOURS)} h/day` : '') +
        (span.late ? ` · finishes after its due date (${fmtDate(item.due)})` : '') + (span.nodue ? ' · no due date in Asana' : '');
      return `<div class="g-row g-task-row${item ? '' : ' gone'}">
        <div class="g-label lvl2"><span class="g-name" title="${escA(name)}">${taskLink(gid, name)}</span>
          <span class="g-who">${item ? esc(sub) : 'done or no longer open'}</span>
          ${hid ? `<button class="g-act" data-act="rm-t" data-hid="${hid}" data-gid="${gid}" title="Take out of its group">✕</button>` : ''}
          ${item ? cols(item.est, item.left, item.due) : noCols}</div>
        ${track(`<div class="g-bar g-t${span.auto ? ' auto' : ''}${span.nodue ? ' nodue' : ''}${span.late ? ' late' : ''}" data-gid="${gid}"${hid ? ` data-hid="${hid}"` : ''}
               style="left:${X(span.start)}px;width:${wid(span)}px;background:${color}" title="${escA(tip)}">
            ${item ? `<i class="g-prog" style="width:${pctOf(item.act, item.est).toFixed(0)}%"></i>` : ''}
            ${item && wid(span) >= 90 ? `<span class="g-txt">${h2(item.left)} h left</span>` : ''}</div>
          ${item && item.due && item.due !== span.end ? `<i class="g-due" style="left:${X(item.due) + dayW / 2}px" title="Asana due ${escA(fmtDate(item.due))}"></i>` : ''}`)}
        </div>`;
    };

    let rows = '';
    const totLeft = projects.reduce((a, p) => a + p.st.left, 0);
    const nLate = projects.reduce((a, p) => a + p.late, 0);

    // People rows — where there's room to slot work in. One row per person: their scheduled work as
    // project blocks (in the order they'll do it, one project at a time), then dashed "free" bars
    // over every stretch of work days, today → end of the date range, with hours to spare at
    // TEAM_DAILY_HOURS a day. Expanding a person lists their tasks (still draggable).
    let peopleStats;
    {
      const hidOf = {}, projOf = {};
      projects.forEach(p => {
        p.heads.forEach(x => x.rows.forEach(r => { hidOf[r.gid] = x.hid; projOf[r.gid] = p; }));
        p.loose.forEach(r => { projOf[r.gid] = p; });
      });
      const who = {};
      projects.flatMap(p => [...p.heads.flatMap(x => x.rows), ...p.loose]).filter(r => r.item)
        .forEach(r => (who[r.item.assignee] = who[r.item.assignee] || []).push(r));
      const names = [...TEAM_MEMBERS,
        ...Object.keys(who).filter(n => n !== 'Unassigned' && !TEAM_MEMBERS.includes(n)).sort(),
        ...(who.Unassigned ? ['Unassigned'] : [])];
      const first = ganttWorkdays(today, 1, 1), win = [];
      for (let d = first, k = 0; d <= dateEnd && k < 800; d = ganttDay(d, 1), k++) if (ganttWorkday(d)) win.push(d);
      let totCap = 0, totBooked = 0, earliest = null;
      names.forEach(n => {
        const rs = (who[n] || []).slice().sort(byStart), isUn = n === 'Unassigned';
        const used = {};
        rs.forEach(r => Object.entries(r.alloc || {}).forEach(([d, h]) => { used[d] = (used[d] || 0) + h; }));
        const st = sumOf(rs), spare = d => Math.max(0, TEAM_DAILY_HOURS - (used[d] || 0));
        const cap = isUn ? 0 : win.length * TEAM_DAILY_HOURS;
        const booked = win.reduce((a, d) => a + (used[d] || 0), 0), free = Math.max(0, cap - booked);
        // First work day with at least an hour spare (searching past the range if need be).
        let freeFrom = null;
        for (let d = first, k = 0; k < 800; d = ganttDay(d, 1), k++) if (ganttWorkday(d) && spare(d) >= 1) { freeFrom = d; break; }
        if (!isUn) { totCap += cap; totBooked += booked; if (freeFrom && (!earliest || freeFrom < earliest.d)) earliest = { d: freeFrom, n }; }
        // Bars are placed by the hour, not the whole day: a column is TEAM_DAILY_HOURS wide, so a
        // task that takes the last 2 h of a day fills the last third of it and the next task picks
        // up right where it ends — blocks sit end to end and never cover each other.
        const px = (d, h) => X(d) + h / TEAM_DAILY_HOURS * dayW;
        const fill = {};   // hours placed so far per day, walking the schedule in order
        const placed = rs.filter(r => r.alloc && Object.keys(r.alloc).length).sort((a, b) => a.seq - b.seq).map(r => {
          const days = Object.keys(r.alloc).sort(), d0 = days[0], d1 = days[days.length - 1];
          const x0 = px(d0, fill[d0] || 0);
          days.forEach(d => { fill[d] = (fill[d] || 0) + r.alloc[d]; });
          return { r, p: projOf[r.gid], x0, x1: px(d1, fill[d1]), start: d0, end: d1 };
        });
        // Blocks: consecutive scheduled tasks on the same project merge into one bar.
        const blocks = [];
        placed.forEach(({ r, p, x0, x1, start, end }) => {
          const last = blocks[blocks.length - 1];
          if (last && last.gid === p.gid && x0 - last.x1 < 1) {
            last.x1 = x1; last.end = end; last.left += r.item.left; last.n++; last.late = last.late || r.span.late;
          } else blocks.push({ gid: p.gid, name: p.name, x0, x1, start, end, left: r.item.left, n: 1, late: r.span.late });
        });
        // Free stretches: from where the booked hours stop on a day to the end of it, running on
        // through days that are wholly free; a day with work at its start begins a new stretch.
        const frees = [];
        if (!isUn) win.forEach(d => {
          const s = spare(d);
          if (s < 1) return;
          const last = frees[frees.length - 1], booked = used[d] || 0;
          if (last && !booked && ganttWorkdays(ganttDay(last.end, 1), 1, 1) === d) { last.end = d; last.h += s; last.x1 = X(d) + dayW; }
          else frees.push({ start: d, end: d, h: s, x0: px(d, booked), x1: X(d) + dayW });
        });
        const open = gantt.openPeople.has(n);
        const whoText = isUn ? 'not on anyone’s plate' : !win.length ? 'range has ended' : free < 1 ? 'fully booked' : `${h2(free)} h free · from ${shortDate(freeFrom)}`;
        rows += `<div class="g-row g-proj g-person">
          <div class="g-label"><button class="g-tog" data-act="tog-p" data-person="${escA(n)}" title="${open ? 'Collapse' : 'Show their tasks'}">${open ? '▾' : '▸'}</button>
            <i class="dt-dot" style="background:${personColor(n)}"></i><span class="g-name" title="${escA(n)}">${esc(n)}</span>
            <span class="g-who${!isUn && free >= 1 ? ' g-has-free' : ''}">${whoText}</span>${cols(st.est, st.left, st.due)}</div>
          ${track(   // free first, so a hand-off day's block sits on top of it
            frees.map(f => { const w = f.x1 - f.x0;
              return `<div class="g-free" style="left:${f.x0}px;width:${w}px"
                 title="${escA(`${n} · ${rangeLabel(f.start, f.end)} · ${h2(f.h)} h free`)}">
                 ${w >= 34 ? `<span>${w >= 70 ? h2(f.h) + ' h free' : h2(f.h)}</span>` : ''}</div>`; }).join('') +
            blocks.map(b => { const w = b.x1 - b.x0, bg = projectColor(b.name);
              return `<div class="g-blk${b.late ? ' late' : ''}" style="left:${b.x0}px;width:${w}px;background:${bg};color:${ganttInk(bg)}"
                 title="${escA(`${n} · ${b.name} · ${rangeLabel(b.start, b.end)} · ${plural(b.n, 'task')} · ${h2(b.left)} h left${b.late ? ' · finishes after a due date' : ''}`)}">
                 ${w >= 28 ? `<span>${esc(b.name)}</span>` : ''}</div>`; }).join(''))}
        </div>`;
        if (open) {
          rs.forEach(r => { const p = projOf[r.gid];
            rows += taskRow(r, hidOf[r.gid] || null, projectColor(p.name), p.name); });
          if (!rs.length) rows += `<div class="g-row g-task-row"><div class="g-label lvl2"><span class="g-name muted">No open tasks due in this range.</span></div>${track()}</div>`;
        }
      });
      peopleStats = { totCap, totBooked, earliest };
    }

    const summary = summaryBar([
      { n: h2(Math.max(0, peopleStats.totCap - peopleStats.totBooked)) + ' h', l: `Free by ${shortDate(dateEnd)}` },
      { n: peopleStats.earliest ? shortDate(peopleStats.earliest.d) : '—', l: peopleStats.earliest ? `Next opening · ${peopleStats.earliest.n}` : 'Next opening' },
      { n: (peopleStats.totCap ? (peopleStats.totBooked / peopleStats.totCap * 100).toFixed(0) : '0') + '%', l: 'Booked to range end' },
      { n: h2(totLeft) + ' h', l: 'Remaining' },
      { n: nLate, l: 'Finish after due', neg: nLate > 0 },
    ], 'est');
    const legend = `<div class="g-legend">${projects.slice().sort((a, b) => a.name.localeCompare(b.name))
        .map(p => `<span class="g-leg"><i style="background:${projectColor(p.name)}"></i>${esc(p.name)}</span>`).join('')}
        <span class="g-leg"><i class="g-leg-free"></i>Free</span></div>`;
    view.innerHTML = summary + toolbar + errHtml + legend +
      (projects.length ? `<div class="gantt g-editable" id="gantt">
        <div class="g-row g-header">
          <div class="g-label"><span class="g-name">Person / task</span><span class="g-col g-duecol">Due</span><span class="g-col">Est.</span><span class="g-col">Left</span></div>
          <div class="g-scale" style="width:${W}px"><div class="g-weeks">${weeks}</div><div class="g-days">${days}</div>
            <span class="g-now-tag" style="left:${todayCol * dayW + dayW / 2}px">Today</span></div>
        </div>
        <div class="g-body">
          <div class="g-grid" style="width:${W}px;--g-day:${dayW}px">${shade}<i class="g-now" style="left:${todayCol * dayW + dayW / 2}px"></i></div>
          ${rows}
        </div>
      </div>`
      : note(`No open estimated tasks due in ${rangeLabel(dateStart, dateEnd)}.`));
    planWire(view); wireView();
    const box = document.getElementById('gantt');
    if (!box) return;

    box.scrollLeft = gantt.scrollLeft != null ? gantt.scrollLeft : Math.max(0, X(today) - 5 * dayW);
    box.onscroll = () => { gantt.scrollLeft = box.scrollLeft; };
    const rezoom = z => {   // keep the same date at the left edge
      gantt.scrollLeft = box.scrollLeft / dayW * GANTT_ZOOM[z];
      gantt.zoom = z; gantt.fit = false; renderGantt();
    };
    // From "fit", step to the nearest fixed zoom on that side.
    const nearIn = () => { const i = GANTT_ZOOM.findIndex(z => z > dayW); return i < 0 ? GANTT_ZOOM.length - 1 : i; };
    const nearOut = () => Math.max(0, GANTT_ZOOM.map(z => z < dayW).lastIndexOf(true));
    document.getElementById('g-zout').onclick = () => rezoom(gantt.fit ? nearOut() : gantt.zoom - 1);
    document.getElementById('g-zin').onclick = () => rezoom(gantt.fit ? nearIn() : gantt.zoom + 1);
    document.getElementById('g-fit').onclick = () => { gantt.fit = !gantt.fit; gantt.scrollLeft = 0; renderGantt(); };
    document.getElementById('g-today').onclick = () => { box.scrollLeft = Math.max(0, X(today) - 5 * dayW); };
    document.getElementById('g-expand').onclick = () => {
      gantt.openPeople = new Set([...TEAM_MEMBERS, 'Unassigned',
        ...projects.flatMap(p => [...p.heads.flatMap(x => x.rows), ...p.loose]).filter(r => r.item).map(r => r.item.assignee)]);
      renderGantt();
    };
    document.getElementById('g-collapse').onclick = () => { gantt.openPeople = new Set(); renderGantt(); };

    box.onclick = e => {
      const b = e.target.closest('[data-act]');
      if (!b) return;
      const act = b.dataset.act, hid = b.dataset.hid;
      if (act === 'tog-p') {
        const n = b.dataset.person;
        if (gantt.openPeople.has(n)) gantt.openPeople.delete(n); else gantt.openPeople.add(n);
        renderGantt();
      } else if (act === 'rm-t') {
        ganttDetach(hid, b.dataset.gid);
      }
    };
    // Dragging a task bar moves it by whole work days; where it lands becomes the earliest it may
    // start (its length is its remaining hours, so it can't be stretched) and the person's queue
    // re-levels around it.
    box.querySelectorAll('.g-bar[data-gid]').forEach(bar => bar.onpointerdown = e => {
      if (e.button !== 0) return;
      const hid = bar.dataset.hid || null, gid = bar.dataset.gid;
      const h = hid ? H[hid] : null;
      // A task bar moves from where it's drawn (its scheduled dates).
      const cur = hid ? h && (h.tasks || {})[gid] && shownSpan(gid, h.tasks[gid])
                      : items[gid] && shownSpan(gid, looseSpan(items[gid]));
      if (!cur) return;
      const left0 = parseFloat(bar.style.left), x0 = e.clientX;
      let dd = 0;
      gantt.dragging = true;
      bar.classList.add('dragging');
      bar.setPointerCapture(e.pointerId);
      e.preventDefault();
      const move = ev => {
        const d = Math.round((ev.clientX - x0) / dayW);
        if (d === dd) return;
        dd = d; bar.style.left = left0 + d * dayW + 'px';
      };
      const done = () => {
        bar.removeEventListener('pointermove', move);
        bar.removeEventListener('pointerup', done);
        bar.removeEventListener('pointercancel', done);
        gantt.dragging = false;
        bar.classList.remove('dragging');
        if (!dd) { renderGantt(); return; }
        const ns = ganttShiftWork(cur.start, dd), ne = ganttShiftWork(cur.end, dd);
        if (hid) ganttSetTask(hid, gid, ns, ne); else ganttSetLoose(gid, ns, ne);
      };
      bar.addEventListener('pointermove', move);
      bar.addEventListener('pointerup', done);
      bar.addEventListener('pointercancel', done);
    });
  }

  // Every status column present in the Team Capacity task rows, in filter order
  // (alphabetical, with "no status" last).
  function statusColumns() {
    const seen = new Set();
    Object.values((teamData && teamData.breakdown) || {}).forEach(projs =>
      (projs || []).forEach(p => (p.tasks || []).forEach(t => seen.add(t.status || NO_STATUS))));
    return [...seen].sort((a, b) => a === NO_STATUS ? 1 : b === NO_STATUS ? -1 : a.localeCompare(b));
  }
  const teamStatusOn = s => !teamStatusFilter || teamStatusFilter.has(s || NO_STATUS);
  const teamDueOn = t => teamDueMode === 'any' ? true
    : teamDueMode === 'none' ? !t.due
    : !!t.due && t.due >= dateStart && t.due <= dateEnd;
  const teamFiltered = () => !!teamStatusFilter || teamDueMode !== 'any';
  // How the due-date filter reads in prose ('' when off).
  const teamDueNote = () => teamDueMode === 'range' ? `due ${rangeLabel(dateStart, dateEnd)}`
    : teamDueMode === 'none' ? 'no due date' : '';

  // One person's Team Capacity rollup under the current status filter: their projects with
  // only the matching task rows, and the totals those rows add up to. Recomputing from the
  // task rows (rather than teamData's per-person totals) is what makes the filter apply to
  // the bars, the tooltips and the drill-in table alike.
  function teamRollup(name) {
    const projects = [];
    let estimated = 0, actual = 0, count = 0;
    ((teamData.breakdown || {})[name] || []).forEach(p => {
      const tasks = (p.tasks || []).filter(t => teamStatusOn(t.status) && teamDueOn(t));
      if (teamFiltered() && !tasks.length) return;
      const e = tasks.reduce((a, t) => a + (t.estimated || 0), 0);
      const a_ = tasks.reduce((a, t) => a + (t.actual || 0), 0);
      projects.push({ project: p.project, estimated: r2(e), actual: r2(a_), remaining: r2(e - a_), tasks });
      estimated += e; actual += a_; count += tasks.length;
    });
    return { projects, estimated: r2(estimated), actual: r2(actual),
             remaining: r2(estimated - actual), count };
  }

  // Team Capacity · Estimated's page title names the due-date window: "(November)" when the
  // range is one whole calendar month (with the year when it isn't this year), the dates
  // otherwise, nothing for "Any due date", "(no due date)" for that filter.
  function teamTitle() {
    const base = TABS.team.title;
    if (teamDueMode === 'none') return base + ' (no due date)';
    if (teamDueMode !== 'range') return base;
    return base + rangeTitle(dateStart, dateEnd);
  }

  function renderTeam() {
    document.getElementById('tab-title').textContent = teamTitle();
    // Bar chart of estimated hours per assignee, with a dashed line at the monthly target
    // (personTarget: TEAM_DAILY_HOURS × this month's work days).
    // Bars can be filtered to a subset of status columns; Unassigned is hidden by default.
    const src = teamData, hasU = src.labels.includes('Unassigned');
    const statusList = statusColumns();
    // Forget any remembered status that no longer exists; an empty set collapses back to "all".
    if (teamStatusFilter) {
      teamStatusFilter = new Set([...teamStatusFilter].filter(s => statusList.includes(s)));
      if (!teamStatusFilter.size) teamStatusFilter = null;
    }
    // Re-sort by the filtered remaining hours (Unassigned stays pinned far right), so the
    // bars keep the same most-loaded-first reading under any status selection.
    const rolled = src.labels
      .filter(n => teamShowUnassigned || n !== 'Unassigned')
      .map(n => ({ name: n, roll: teamRollup(n) }))
      .sort((a, b) => a.name === 'Unassigned' ? 1 : b.name === 'Unassigned' ? -1
                      : b.roll.remaining - a.roll.remaining);
    const labels = rolled.map(x => x.name), stats = rolled.map(x => x.roll);
    const d = { cap: src.cap, labels,
      hours: stats.map(s => s.remaining), estimated: stats.map(s => s.estimated),
      actual: stats.map(s => s.actual), counts: stats.map(s => s.count) };
    const toolbar =
      // No status-column filter here (by request): every status counts.
      '<div class="toolbar team-toolbar">' +
        `<span class="tb-group"><span class="tb-label">Due date</span>
          <select id="team-due-mode">
            <option value="any"${teamDueMode === 'any' ? ' selected' : ''}>Any due date</option>
            <option value="range"${teamDueMode === 'range' ? ' selected' : ''}>Due in date range</option>
            <option value="none"${teamDueMode === 'none' ? ' selected' : ''}>No due date</option>
          </select></span>` +
        (hasU
          ? '<span class="tb-sep"></span>' +
            `<label class="chk"><input type="checkbox" id="team-show-unassigned" ${teamShowUnassigned ? 'checked' : ''}>Include Unassigned</label>`
          : '') +
      '</div>';
    // What each person can still work this month: TEAM_DAILY_HOURS × the work days left after
    // today (workdayProgress counts today as used, the same reading Team Capacity · Logged's
    // pace line takes). Drawn as the amber line — remaining hours above it won't fit this month.
    const [mStart, mEnd] = monthRange();
    const wpm = workdayProgress(mStart, mEnd);
    const leftCap = TEAM_DAILY_HOURS * wpm.left;
    // No headline stat strip on this tab: the chart, its two lines and the toolbar say it all.
    view.innerHTML = toolbar + '<div class="chart-box"><canvas id="chart"></canvas></div>';
    const cb = document.getElementById('team-show-unassigned');
    if (cb) cb.onchange = () => { teamShowUnassigned = cb.checked; renderTeam(); };
    // Due-date filter. "Due in date range" uses the sidebar's shared date range.
    document.getElementById('team-due-mode').onchange = e => { teamDueMode = e.target.value; renderTeam(); };
    destroyCharts();
    const colors = d.hours.map((h, i) => d.labels[i] === 'Unassigned' ? personColor('Unassigned') : capColorEst(h, leftCap));
    // Someone who has tracked more time than was estimated has negative remaining hours. That
    // is real, but drawing it pulls the axis below zero and squashes everyone else, so the bars
    // bottom out at 0 — the true est/actual split stays in the tooltip and the drill-in.
    const barHours = d.hours.map(h => Math.max(0, h));
    chart = new Chart(document.getElementById('chart'), {
      type: 'bar',
      data: { labels: d.labels, datasets: [{ label: 'Remaining hours', data: barHours,
        backgroundColor: colors, borderColor: colors, borderWidth: 1,
        _counts: d.counts, _est: d.estimated, _act: d.actual }] },
      options: { responsive: true, maintainAspectRatio: false,
        onClick: (evt, els) => { if (els.length) showBreakdown(d.labels[els[0].index]); },
        onHover: (evt, els) => { evt.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
        scales: { x: { title: { display: true, text: 'Assignee' },
                       ticks: { callback: (v, i) => [d.labels[i], h2(d.hours[i]) + ' h'] } },
                  y: { min: 0, suggestedMax: Math.max(d.cap * 1.1, ...barHours, 1),
                       title: { display: true, text: 'Remaining hours' }, ticks: { callback: v => h2(v) } } },
        plugins: { legend: { display: false },
          capLine: { value: d.cap, pace: leftCap,
            paceLabel: `${h2(leftCap)} h workable · ${plural(wpm.left, 'work day')} left` },
          tooltip: { callbacks: {
            label: ctx => `Remaining: ${h2(d.hours[ctx.dataIndex])} h of ${h2(d.cap)} (${(d.hours[ctx.dataIndex] / d.cap * 100).toFixed(0)}%)`,
            afterLabel: ctx => {
              const h = d.hours[ctx.dataIndex];
              return [`Est ${h2(ctx.dataset._est[ctx.dataIndex])} − actual ${h2(ctx.dataset._act[ctx.dataIndex])} · ${plural(ctx.dataset._counts[ctx.dataIndex], 'item')}`,
                      `Workable this month ${h2(leftCap)} h · ` +
                      (h > leftCap ? `${h2(h - leftCap)} h over` : `${h2(leftCap - h)} h free`)];
            } } } } }
    });
    // One donut per assignee under the bars: which projects their remaining hours sit in.
    // Projects already fully burned down (remaining ≤ 0) drop out, so the rings only show
    // work still ahead — the same measure the bars use. Each ring is padded out to the
    // capacity target with an "unallocated" slice, so a light week reads as a mostly empty
    // ring rather than a full one; anyone already past the target gets no filler.
    donutGrid(view, rolled.map(x => {
      const m = {};
      x.roll.projects.forEach(p => { if (p.remaining > 0) m[p.project] = (m[p.project] || 0) + p.remaining; });
      const slices = donutSlices(m);
      const used = slices.reduce((a, s) => a + s.hours, 0);
      const nproj = slices.length;
      const free = r2(d.cap - used);
      if (free > 0) slices.push({ label: FREE_SLICE, hours: free });
      return { name: x.name, slices, total: Math.max(used, d.cap),
        caption: `${h2(used)} of ${h2(d.cap)} h · ${plural(nproj, 'project')}` +
                 (free > 0 ? '' : ' · at capacity') };
    }), { title: 'Donut charts',
          onPick: r => showBreakdown(r.name) });
    teamTaskLists(rolled);
  }

  // Under the rings: every open task the people on the chart have under the current filters, in
  // one list grouped under each due date (dueTable byDate), soonest first, with who it's
  // assigned to. Only with a due-date filter on; unfiltered it would be every open task.
  function teamTaskLists(rolled) {
    if (teamDueMode === 'any') {
      view.insertAdjacentHTML('beforeend', '<h2 class="section-h">Tasks by due date</h2>' +
        note(`Set Due date to "Due in date range" in the toolbar to list the tasks due in the sidebar's dates.`));
      return;
    }
    const rows = rolled.flatMap(x => x.roll.projects.flatMap(p => p.tasks.filter(t => !t.done).map(t => ({
      gid: t.gid, name: t.name, context: t.context, project: p.project, assignee: x.name, due: t.due,
      status: t.status, est: t.estimated, act: t.actual, left: t.remaining }))))
      .sort((a, b) => (a.due || '9999').localeCompare(b.due || '9999') || a.name.localeCompare(b.name));
    const rem = r2(rows.reduce((a, r) => a + Math.max(0, r.left), 0));
    view.insertAdjacentHTML('beforeend',
      `<h2 class="section-h">Tasks by due date · ${esc(teamDueNote())} <span class="section-aside">${h2(rem)} h left · ${plural(rows.length, 'task')}</span></h2>` +
      dueTable(rows, { project: true, assignee: true, byDate: true }));
  }

  function showBreakdown(name, back) {
    destroyCharts();
    // Same status filter the chart is showing, so the drill-in adds up to the clicked bar.
    const roll = teamRollup(name);
    const rows_ = roll.projects.slice().sort((a, b) => b.remaining - a.remaining);
    const totEst = roll.estimated, totAct = roll.actual, totRem = roll.remaining;
    const pct = (totRem / teamData.cap * 100).toFixed(0);
    const filterNote = (teamStatusFilter ? ` · status: ${[...teamStatusFilter].join(', ')}` : '') +
      (teamDueMode !== 'any' ? ` · ${teamDueNote()}` : '');
    // Each project is a bold header row, with that person's tasks/subtasks listed beneath it.
    let rows = rows_.map(r => {
      let body = `<tr class="parent"><td>${esc(r.project)}</td><td></td><td></td>` +
        `<td class="hours">${h2(r.estimated)} h</td>` +
        `<td class="hours">${h2(r.actual)} h</td>` +
        `<td class="hours">${h2(r.remaining)} h</td></tr>`;
      const tasks = r.tasks || [];
      if (!tasks.length) {
        body += `<tr class="sub"><td class="sub-name" colspan="6">No tasks.</td></tr>`;
      } else {
        body += tasks.map(t => {
          const ctx = t.context ? ` <span class="muted">(${esc(t.context)})</span>` : '';
          const cls = t.type === 'subtask' ? 'sub-name lvl2' : 'lvl1';
          // A done row is finished work whose hours already came off the parent's remaining;
          // it says so in the status cell instead of its (now moot) column.
          return `<tr class="sub${t.done ? ' done' : ''}"><td class="${cls}">${taskLink(t.gid, t.name)}${ctx}</td>` +
            `<td>${t.done ? '<span class="badge done">Completed</span>'
                          : t.status ? `<span class="badge">${esc(t.status)}</span>`
                                     : `<span class="badge none">${NO_STATUS}</span>`}</td>` +
            `<td>${t.done ? '' : dueCell(t.due)}</td>` +
            `<td class="hours">${h2(t.estimated)} h</td>` +
            `<td class="hours">${h2(t.actual)} h</td>` +
            `<td class="hours">${h2(t.remaining)} h</td></tr>`;
        }).join('');
      }
      return body;
    }).join('');
    if (!rows_.length) rows = '<tr><td colspan="6" class="muted">No estimated or actual hours.</td></tr>';
    view.innerHTML =
      `<div class="drill-head">
         <button class="btn back" id="tochart">← Back to chart</button>
         <h2>${esc(name)}</h2>
       </div>
       <p class="drill-total">${h2(totRem)} h remaining of ${h2(teamData.cap)} (${pct}%) · ${h2(totEst)} est − ${h2(totAct)} actual · ${plural(rows_.length, 'project')}${esc(filterNote)}</p>
       <table class="tasks">
         <thead><tr><th>Project / Task</th><th>Status</th><th>Due</th><th class="hours">Est.</th><th class="hours">Actual</th><th class="hours">Remaining</th></tr></thead>
         <tbody>${rows}</tbody>
       </table>`;
    document.getElementById('tochart').onclick = back || renderTeam;
  }

  // Actual Hours copy of Team Capacity: bars show hours actually LOGGED per person (time
  // entries) in the selected range, vs. the monthly capacity target. Uses the same per-person
  // rollup as the By-person summary (personStatsCache), so it matches the rest of Actual Hours
  // (e.g. Grant's logged time on a project), not Asana's task tracked-time totals.
  function renderTeamActual() {
    if (!loggedData) { view.innerHTML = rangePicker() + note(LOADING); wireRangeSel(); return; }
    const key = dateStart + ':' + dateEnd, people = personStatsCache[key];
    if (!people) {
      view.innerHTML = rangePicker() + note(LOADING);
      wireRangeSel(); loadPersonStats(key); return;
    }
    const cap = (teamData && teamData.cap) || 128;
    // Team Capacity leaves TEAM_CAPACITY_EXCLUDE projects out (teamHours, see loadPersonStats).
    const rows = people.map(p => ({ name: p.name, total: p.teamHours, unbill: p.teamUnbillable || 0 }))
      .filter(p => p.total > 0)
      .sort((a, b) => b.total - a.total);
    // Headline stats: what the team actually booked against what it could have.
    const totLogged = rows.reduce((a, r) => a + r.total, 0);
    const totUnbill = rows.reduce((a, r) => a + r.unbill, 0);
    // How far through the work month (Mon–Fri, minus holidays) we are, and therefore how many hours each
    // person should already have logged if they are keeping pace with the monthly target.
    const wp = workdayProgress(dateStart, dateEnd);
    const paceTarget = r2(cap * wp.pct / 100);
    // "Team pace" is what the team has logged against what it should have by today — 100% is
    // on schedule, and anything short of it is flagged.
    const teamPaceTarget = paceTarget * rows.length;
    const teamPace = teamPaceTarget ? totLogged / teamPaceTarget * 100 : 0;
    const summary = summaryBar([
      { n: h2(totLogged) + ' h', l: 'Hours logged' },
      { n: h2(totLogged - totUnbill) + ' h', l: 'Billable' },
      { n: h2(totUnbill) + ' h', l: 'Unbillable' },
      { n: h2(rows.length ? totLogged / rows.length : 0) + ' h', l: 'Avg per person' },
      { n: wp.pct.toFixed(0) + '%', l: 'Of work month elapsed' },
      { n: `${wp.elapsed} of ${wp.total}`, l: 'Work days used' },
      { n: wp.left, l: 'Work days left' },
      { n: teamPaceTarget ? teamPace.toFixed(0) + '%' : '—', l: 'Team pace', neg: teamPaceTarget > 0 && teamPace < 100 },
    ]);
    view.innerHTML = summary +
      '<div class="chart-box"><canvas id="chart"></canvas></div>';
    wireRangeSel();
    if (!rows.length) {
      const cb = view.querySelector('.chart-box');
      if (cb) cb.innerHTML = noteBox(`No hours logged in ${rangeLabel(dateStart, dateEnd)}.`);
      return;
    }
    destroyCharts();
    const labels = rows.map(r => r.name), totals = rows.map(r => r.total);
    // Each bar is billable stacked under unbillable. The whole bar keeps its pace color (total
    // hours vs. target); the unbillable segment is the same hue faded, so status stays readable.
    const colors = totals.map(h => capColorPace(h, paceTarget));
    const faded = colors.map(c => c + '59');   // ~35% alpha
    const unbills = rows.map(r => r2(r.unbill)), bills = rows.map(r => r2(r.total - r.unbill));
    chart = new Chart(document.getElementById('chart'), {
      type: 'bar',
      data: { labels, datasets: [
        { label: 'Billable', data: bills, backgroundColor: colors, borderColor: colors, borderWidth: 1 },
        { label: 'Unbillable', data: unbills, backgroundColor: faded, borderColor: colors, borderWidth: 1 },
      ] },
      options: { responsive: true, maintainAspectRatio: false,
        onClick: (evt, els) => { if (els.length) showLoggedBreakdown(rows[els[0].index].name); },
        onHover: (evt, els) => { evt.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
        scales: { x: { stacked: true, title: { display: true, text: 'Logged by' },
                       // The figure under each name sums only the visible segments, so hiding
                       // Billable or Unbillable in the legend updates it (until the next render).
                       ticks: { callback: function (v, i) {
                         const ch = this.chart;
                         const shown = ch.data.datasets.reduce((a, ds, k) =>
                           a + (ch.isDatasetVisible(k) ? (ds.data[i] || 0) : 0), 0);
                         return [labels[i], h2(shown) + ' h'];
                       } } },
                  y: { stacked: true, beginAtZero: true, suggestedMax: Math.max(cap * 1.1, ...totals, 1),
                       title: { display: true, text: 'Hours logged' }, ticks: { callback: v => h2(v) } } },
        // The pace line only means something mid-range: before it opens there is nothing to
        // expect yet, and once it has closed the pace target is just the target.
        plugins: {
          // Swatches are neutral: bar color means pace, so only solid vs. faded is legend-worthy.
          legend: { labels: { generateLabels: ch => ch.data.datasets.map((ds, i) => ({
            text: ds.label, datasetIndex: i, hidden: !ch.isDatasetVisible(i),
            fillStyle: i ? C.muted + '59' : C.muted, strokeStyle: C.muted, lineWidth: 1,
            fontColor: Chart.defaults.color })) } },
          capLine: { value: cap,
            pace: (wp.pct > 0 && wp.pct < 100) ? paceTarget : null,
            paceLabel: `${h2(paceTarget)} h by today · ${wp.pct.toFixed(0)}% of work month` },
          tooltip: { mode: 'index', filter: item => item.parsed.y > 0, callbacks: {
            label: ctx => `${ctx.dataset.label}: ${h2(ctx.parsed.y)} h`,
            footer: items => {
              const t = totals[items[0].dataIndex];
              return [`Logged: ${h2(t)} h of ${h2(cap)} (${(t / cap * 100).toFixed(0)}%)`].concat(paceTarget
                ? [`Target by today ${h2(paceTarget)} h · ${(t / paceTarget * 100).toFixed(0)}% of pace` +
                   ` · ${t >= paceTarget - PACE_TOLERANCE ? 'on pace' : h2(paceTarget - t) + ' h behind'}`]
                : []);
            } } } } }
    });
    // One donut per person under the bars: which projects they logged their hours against.
    const nameOf = Object.fromEntries((loggedData || []).map(w => [w.gid, w.name]));
    // Per-slice split (a project, or a carve-out such as Support Tickets on its own), minus
    // TEAM_CAPACITY_EXCLUDE projects — keyed by label, so nameOf[k] || k below is the label.
    const pc = teamSliceCache[key] || {};
    donutGrid(view, rows.map(r => {
      const m = {};
      Object.entries(pc).forEach(([gid, pm]) => {
        const v = pm[r.name];
        if (v > 0) { const n = nameOf[gid] || gid; m[n] = (m[n] || 0) + v; }
      });
      const slices = donutSlices(m);
      return { name: r.name, slices, total: slices.reduce((a, s) => a + s.hours, 0) };
    }), { title: 'Donut charts',
          onPick: r => showLoggedBreakdown(r.name) });
    teamItemList(key);
  }

  // Per-project logged-hours breakdown for one person, opened from the Actual Hours Team
  // Capacity chart. Built from the per-project/person split (projPersonCache) for the range.
  function showLoggedBreakdown(person) {
    destroyCharts();
    const key = dateStart + ':' + dateEnd;
    const nameOf = Object.fromEntries((loggedData || []).map(w => [w.gid, w.name]));
    // Opened from Team Capacity, so the same slices (carve-outs apart from their board) and the
    // same TEAM_CAPACITY_EXCLUDE filter apply here too.
    const pc = teamSliceCache[key] || {};
    // Every task this person logged time to in the range, keyed by project — the same
    // per-item rollup the Items tab uses, so the numbers agree.
    const tasksByProject = {};
    (itemStatsCache[key] || []).forEach(it => {
      if (it.person !== person || !(it.hours > 0)) return;
      const k = it.slice || it.project;   // file carve-out tasks under the carve-out's row
      (tasksByProject[k] || (tasksByProject[k] = [])).push(it);
    });
    Object.values(tasksByProject).forEach(list =>
      list.sort((a, b) => b.hours - a.hours || a.task.localeCompare(b.task)));
    const rows_ = [];
    Object.entries(pc).forEach(([gid, pm]) => {
      const v = pm[person];
      if (v > 0) rows_.push({ project: nameOf[gid] || gid, hours: v });
    });
    rows_.sort((a, b) => b.hours - a.hours);
    const tot = rows_.reduce((a, r) => a + r.hours, 0);
    const nEntries = rows_.reduce((a, r) => a + (tasksByProject[r.project] || [])
      .reduce((x, t) => x + (t.entries || 0), 0), 0);
    const nTasks = rows_.reduce((a, r) => a + (tasksByProject[r.project] || []).length, 0);
    const cap = (teamData && teamData.cap) || 128;
    const pct = (tot / cap * 100).toFixed(0);
    const ps = (personStatsCache[key] || []).find(p => p.name === person);
    const unbill = ps ? ps.teamUnbillable || 0 : 0;
    const cell = (h) => `<td class="hours">${h2(h)} h</td>`;
    // Each project is a bold header row, with the tasks that person logged to it beneath it.
    let body = rows_.map(r => {
      const tasks = tasksByProject[r.project] || [];
      let out = `<tr class="parent"><td>${esc(r.project)}</td>${cell(r.hours)}` +
        `<td class="hours">${tasks.reduce((a, t) => a + (t.entries || 0), 0)}</td></tr>`;
      out += tasks.length
        ? tasks.map(t => `<tr class="sub"><td class="sub-name lvl2">${taskLink(t.tgid, t.task)}</td>` +
            `${cell(t.hours)}<td class="hours">${t.entries || 0}</td></tr>`).join('')
        : `<tr class="sub"><td class="sub-name lvl2" colspan="3">No task-level entries.</td></tr>`;
      return out;
    }).join('');
    if (!rows_.length) body = '<tr><td colspan="3" class="muted">No hours logged in this range.</td></tr>';
    view.innerHTML =
      `<div class="drill-head">
         <button class="btn back" id="tochart">← Back to chart</button>
         <h2>${esc(person)}</h2>
       </div>
       <p class="drill-total">${h2(tot)} h logged of ${h2(cap)} (${pct}%) · ${
         h2(tot - unbill)} h billable · ${h2(unbill)} h unbillable · ${
         plural(rows_.length, 'project')} · ${plural(nTasks, 'task')} · ${
         plural(nEntries, 'time entry', 'time entries')} in ${rangeLabel(dateStart, dateEnd)}</p>
       <table class="tasks">
         <thead><tr><th>Project / Task</th><th class="hours">Hours</th>
           <th class="hours">Entries</th></tr></thead>
         <tbody>${body}
           <tr class="parent"><td>All projects</td>${cell(tot)}<td class="hours">${nEntries}</td></tr></tbody>
       </table>`;
    document.getElementById('tochart').onclick = renderTeamActual;
  }

  // One central "Updated" label by the Refresh button, reflecting the data behind the
  // active tab (estimated pull for team/estimated; logged-hours pull for the rest).
  function setUpdatedLabel() {
    const el = document.getElementById('dash-updated');
    if (!el) return;
    let u = null;
    if (dashTab === 'settings') u = null;
    else if (dashTab === 'team') u = teamData && teamData.updated;
    else if (dashTab === 'estproj') u = estData && estData[0] && estData[0].updated;
    else u = loggedData && loggedData[0] && loggedData[0].updated;
    // While a load runs over saved data, say so — the numbers on screen may be a little old.
    const fresh = ['team', 'estproj'].includes(dashTab) ? freshEst : freshLogged;
    const pending = loading && savedAt && !fresh;
    el.textContent = u ? (fmtUpdated(u) + (pending ? ' · checking Asana for changes…' : '')) : '';
  }

  // Shared capacity overrides (plan.caps) replace the configured caps on the loaded rows, so
  // every tab that shows a budget agrees. The configured value is kept as cfgCap.
  function applyCapOverrides() {
    const fix = (row, id) => {
      if (!('cfgCap' in row)) row.cfgCap = row.cap == null ? null : row.cap;
      row.cap = capOverride(id, row.cfgCap);
    };
    (Array.isArray(estData) ? estData : []).forEach(w => fix(w, 'p:' + w.gid));
    (Array.isArray(loggedData) ? loggedData : []).forEach(w => fix(w, 'p:' + w.gid));
    (Array.isArray(groupsConfig) ? groupsConfig : []).forEach(g => fix(g, 'grp:' + g.name));
  }

  // "Edit capacity": one table of every budget a PM can set — combined buckets, then each
  // project not inside a bucket. Blank = use the configured default. Saved to Firestore for
  // everyone (planSaveCaps); carve-outs aren't listed, their capacity is computed from estimates.
  function renderCapEditor(memberGids) {
    const rows = [
      ...(groupsConfig || []).map(g => ({ id: 'grp:' + g.name, name: g.name, note: 'Combined bucket', def: g.cfgCap })),
      ...(loggedData || []).filter(w => !memberGids.has(w.gid) && !isArchived(w))
        .map(w => ({ id: 'p:' + w.gid, name: w.name, note: w.kind || '', def: w.cfgCap }))
        .sort((a, b) => (b.def != null) - (a.def != null) || a.name.localeCompare(b.name)),
    ];
    const val = id => id in plan.caps && plan.caps[id] != null ? plan.caps[id] : '';
    view.insertAdjacentHTML('beforeend', `
      <h2 class="section-h flush">Edit monthly capacity</h2>
      <p class="cap-edit-help">Hours per month. Leave a box blank to use the default from the code. Changes are saved for everyone.</p>
      ${plan.error ? `<p class="plan-err">${esc(plan.error)}</p>` : ''}
      <table class="tasks cap-edit">
        <thead><tr><th>Budget</th><th></th><th class="hours">Default</th><th class="hours">Capacity h/mo</th></tr></thead>
        <tbody>${rows.map(r => `<tr class="parent">
          <td>${esc(r.name)}</td><td>${r.note ? `<span class="badge">${esc(r.note)}</span>` : ''}</td>
          <td class="hours">${r.def != null ? h2(r.def) : '—'}</td>
          <td class="hours"><input type="number" min="0" step="0.25" class="cap-in" data-id="${esc(r.id)}"
               value="${val(r.id)}" placeholder="${r.def != null ? h2(r.def) : 'none'}"></td></tr>`).join('')}</tbody>
      </table>
      <div class="cap-edit-actions"><button class="btn" id="cap-save">Save</button>
        <button class="btn" id="cap-cancel">Cancel</button></div>`);
    document.getElementById('cap-cancel').onclick = () => { plan.editingCaps = false; plan.error = null; planChanged(); };
    document.getElementById('cap-save').onclick = async ev => {
      const b = ev.currentTarget, caps = {};
      let bad = null;
      view.querySelectorAll('.cap-in').forEach(inp => {
        const v = inp.value.trim();
        if (v === '') return;
        const n = Number(v);
        if (!isFinite(n) || n < 0) bad = bad || inp;
        else caps[inp.dataset.id] = Math.round(n * 100) / 100;
      });
      if (bad) { bad.focus(); bad.classList.add('bad'); return; }
      b.disabled = true; b.textContent = 'Saving…';
      if (await planSaveCaps(caps)) plan.editingCaps = false;
      planChanged();
    };
  }

  function renderTab() {
    wireRangeSel();   // the sidebar's date range applies from every tab
    applyCapOverrides();
    if (teamData) teamData.cap = personTarget();   // live: follows holiday edits
    destroyCharts();   // leaving any chart tab
    estDrillGroup = null; actualDrillGroup = null;   // switching tabs collapses any drilled-in bucket
    updateAuditBadge();   // e.g. clears while a newly picked range loads
    document.querySelectorAll('.nav-item').forEach(a =>
      a.classList.toggle('active', a.dataset.tab === dashTab));
    setUpdatedLabel();
    // Titles stay clean: the From/To filter under range-based tabs is the single
    // place that shows the selected date range.
    document.getElementById('tab-title').textContent =
      TABS[dashTab].title + (TABS[dashTab].rangeTitle ? rangeTitle(dateStart, dateEnd) : '');
    presenceUpdate();
    const sub = TABS[dashTab].sub || '', subEl = document.getElementById('tab-sub');
    // A tab with no sub line keeps the (empty) element, so its bottom margin still spaces the
    // header from the toolbar.
    subEl.textContent = sub;
    const loading = note(LOADING);

    if (dashTab === 'team') {
      teamData ? renderTeam() : (view.innerHTML = loading);
    } else if (dashTab === 'teamactual') {
      renderTeamActual();
    } else if (dashTab === 'estproj') {
      renderEstProj();
    } else if (dashTab === 'actualproj') {
      renderActualProj();
    } else if (dashTab === 'actualdaily') {
      renderActualDaily();
    } else if (dashTab === 'audit') {
      renderAudit();
    } else if (dashTab === 'gantt') {
      renderGantt();
    } else if (dashTab === 'capacity') {
      const month = dateStart.slice(0, 7);
      planInit();
      planWatch(month);
      const picker = rangePicker(planToolbar());
      if (!loggedData) { view.innerHTML = picker + loading; wireRangeSel(); planWire(view); }
      else {
        dueIndex = buildDueIndex(auditDetails, dateStart, dateEnd);
        // MSA projects with a monthly capacity lead the list and are highlighted: combined
        // budget buckets first, then any standalone capped project (group members roll into
        // their bucket). Everything else that logged hours follows as plain statistics cards.
        const memberGids = new Set((groupsConfig || []).flatMap(g => g.gids));
        // Section moves (plan.kinds) replace a budgeted card's configured kind; cfgKind keeps it.
        const kindIds = plan.status === 'in' ? plan.kinds : {};
        const withKind = (w, id) => Object.assign({}, w, { cfgKind: w.kind || '',
          kind: id in kindIds ? (kindIds[id] || null) : w.kind });
        // A carve-out with capacity_mode "due" or kind "Estimate" (e.g. Savannah Camellia Fest 2027): capacity = the
        // estimated hours of its open tasks (and subtasks) due in the range, from the estimated
        // details — the same rule as the cards' "est. due" projection.
        const dueCarve = w => {
          if (w.capacity_mode !== 'due' && w.kind !== 'Estimate') return w;
          // due_est (from the carve-out summary) counts finished tasks due in the range too, which
          // the estimated details (open tasks only) can't see.
          if (w.due_est != null)
            return Object.assign({}, w, { cap: w.due_est, estimated: w.due_est, prior: 0, budget: null, dueCap: true });
          if (!auditDetails) return w;
          const d = auditDetails.find(x => x.gid === w.source);
          if (!d) return w;
          const needle = (w.match || '').toLowerCase();
          const rows = dueTaskRows(d, dateStart, dateEnd).filter(r => r.est > 0 &&
            (!needle || (r.parent || r.name).toLowerCase().includes(needle)));
          const est = r2(rows.reduce((a, r) => a + r.est, 0));
          return Object.assign({}, w, { cap: est, estimated: est, prior: 0, budget: null, dueCap: true, ntasks: rows.length });
        };
        const allCarves = (Array.isArray(carveData) ? carveData : [])
                            .map(w => dueCarve(withKind(w, 'carve:' + w.name)));
        const groupsAll = (groupsConfig || []).map(g => withKind(buildGroupSummary(g, loggedData, allCarves), 'grp:' + g.name))
                            .filter(g => g.members.length);
        // A standalone project in the Estimate section: capacity = its estimated hours due in range.
        const dueProj = w => {
          if (w.kind !== 'Estimate') return w;
          const d = dueFor([w.gid]);
          return d ? Object.assign({}, w, { cap: d.hours }) : w;
        };
        const standaloneAll = loggedData.filter(w => w.cap != null && !memberGids.has(w.gid))
                                .map(w => dueProj(withKind(w, 'p:' + w.gid)))
                                .sort((a, b) => b.hours - a.hours);
        // Archived projects still show their logged hours, but in a section of their own at
        // the bottom rather than mixed in with the active work.
        // A carve-out with an empty match is the whole board, so that board shows only as its card.
        const wholeBoard = new Set((carveData || []).filter(w => !w.match).map(w => w.source));
        const others = loggedData.filter(w => w.cap == null && !memberGids.has(w.gid) && !isArchived(w)
                                              && !wholeBoard.has(w.gid))
                         .sort((a, b) => b.hours - a.hours);
        const archived = loggedData.filter(w => isArchived(w) && w.hours > 0)
                           .sort((a, b) => b.hours - a.hours);
        // A carve-out rolled into a group counts there, not on a card of its own.
        const groupedCarves = new Set((groupsConfig || []).flatMap(g => g.carves || []));
        const carvesAll = allCarves.filter(w => !groupedCarves.has(w.name));
        const hasCap = groupsAll.length || standaloneAll.length || carvesAll.length;
        // Cards dragged into "Not this month" (shared through Firestore) leave every total below.
        // Until the viewer signs in, no moves are known and every card counts.
        const planId = { grp: w => 'grp:' + w.name, p: w => 'p:' + w.gid, carve: w => 'carve:' + w.name };
        const outIds = plan.status === 'in' && plan.watching === month ? plan.out : {};
        const isOut = id => !!outIds[id];
        const groups = groupsAll.filter(w => !isOut(planId.grp(w)));
        const standalone = standaloneAll.filter(w => !isOut(planId.p(w)));
        const carves = carvesAll.filter(w => !isOut(planId.carve(w)));
        // Budgeted cards carry their section (data-kind) so a drop on another section moves them.
        const tag = (c, id, w) => { c.dataset.planId = id;
          if (w) { c.dataset.kind = w.kind || ''; c.dataset.cfgKind = w.cfgKind || ''; } return c; };
        const tagSort = w => { const c = loggedCard(w); c.dataset.planId = 'p:' + w.gid; return c; };
        const moved = [
          ...groupsAll.filter(w => isOut(planId.grp(w))).map(w => tag(groupCard(w), planId.grp(w), w)),
          ...standaloneAll.filter(w => isOut(planId.p(w))).map(w => tag(capCard(w), planId.p(w), w)),
          ...carvesAll.filter(w => isOut(planId.carve(w))).map(w => tag(carveCard(w), planId.carve(w), w)),
          // Cards outside capacity can be filed here too — it just moves them out of the way.
          ...others.filter(w => isOut('p:' + w.gid)).map(tagSort),
          ...archived.filter(w => isOut('p:' + w.gid)).map(tagSort),
        ];
        // Headline stats cover every card in the monthly-capacity grid (carve-outs included) —
        // the budget picture in one line.
        const budgeted = [...groups, ...standalone, ...carves];
        const totCap = budgeted.reduce((a, w) => a + (w.cap || 0), 0);
        const totUsed = budgeted.reduce((a, w) => a + (w.hours || 0), 0);
        const left = r2(totCap - totUsed);
        // Same work-month clock as Team Capacity · Logged, so "Budget used" can be read
        // against how much of the month has gone.
        const wp = workdayProgress(dateStart, dateEnd);
        // Estimated hours of open work due in the range, across the budgeted projects (carve-outs
        // excluded: they're only some of a board's tasks). Waits on the estimated details.
        const totDue = dueFor([...groups.flatMap(g => g.members.filter(m => m.gid).map(m => m.gid)),
                               ...standalone.map(w => w.gid)]);
        const summary = summaryBar([
          { n: h2(totCap) + ' h', l: 'Budgeted capacity' },
          { n: h2(totUsed) + ' h', l: 'Hours used' },
          ...(totDue ? [
            { n: h2(totDue.left) + ' h', l: 'Est. due remaining' },
            { n: (totCap ? ((totUsed + totDue.left) / totCap * 100).toFixed(0) : '0') + '%',
              l: 'Projected budget use', neg: totUsed + totDue.left > totCap },
          ] : []),
          { n: h2(left) + ' h', l: left < 0 ? 'Over budget' : 'Remaining', neg: left < 0 },
          { n: (totCap ? (totUsed / totCap * 100).toFixed(0) : '0') + '%', l: 'Budget used' },
          { n: wp.pct.toFixed(0) + '%', l: 'Of work month elapsed' },
          { n: `${wp.elapsed} of ${wp.total}`, l: 'Work days used' },
          { n: wp.left, l: 'Work days left' },
        ]);
        view.innerHTML = (hasCap ? summary : '') + picker;
        if (plan.editingCaps && plan.status === 'in') {
          renderCapEditor(memberGids);
        } else if (!hasCap && !others.length && !archived.length) {
          view.insertAdjacentHTML('beforeend', note(`No hours logged in ${rangeLabel(dateStart, dateEnd)}.`));
        } else {
          // Budgets split into sections by kind: plain MSA projects, then "Estimate" (budget = the
          // project's open task estimates), then "Support", then "Hourly". All of them count in the summary bar.
          const SECTION_KINDS = ['Estimate', 'Support', 'Hourly'];
          const secDropOnly = (title, kind) => `<div class="sec-drop-only">
              <h2 class="section-h">${esc(title)}</h2>
              <div class="grid cap-grid" data-drop="in" data-kind="${esc(kind)}">
                <div class="plan-empty">Drop a card here to move it to this section.</div></div></div>`;
          // A section's optional second line: how its capacity is worked out, as a small formula
          // (HTML — callers pass escaped text).
          const capSection = (title, kind, flush, formula) => {
            const pick = w => kind ? w.kind === kind : !SECTION_KINDS.includes(w.kind);
            // Combined buckets get a row of their own above the single-project cards, so a tall
            // bucket (member list) never stretches a short project card beside it.
            const buckets = groups.filter(pick).map(w => tag(groupCard(w), planId.grp(w), w));
            const cards = [...standalone.filter(pick).map(w => tag(capCard(w), planId.p(w), w)),
                           ...carves.filter(pick).map(w => tag(carveCard(w), planId.carve(w), w))];
            if (!buckets.length && !cards.length) {
              // Empty: shown only while a card is being dragged, so it can be moved here.
              if (plan.status === 'in') view.insertAdjacentHTML('beforeend', secDropOnly(title, kind || ''));
              return false;
            }
            view.insertAdjacentHTML('beforeend', `<h2 class="section-h${flush ? ' flush' : ''}${formula ? ' has-formula' : ''}">${esc(title)}</h2>` +
              (formula ? `<div class="section-formula">${formula}</div>` : ''));
            // Two or more buckets get the wide two-per-row layout; a lone bucket (e.g. Support
            // Tickets) is just a normal card among the section's others.
            const wide = buckets.length >= 2;
            (wide ? [buckets, cards] : [[...buckets, ...cards]]).forEach((list, i) => {
              if (!list.length) return;
              const capGrid = document.createElement('div');
              capGrid.className = 'grid cap-grid' + (wide && i === 0 ? ' bucket-grid' : '');
              capGrid.dataset.drop = 'in';
              capGrid.dataset.kind = kind || '';
              planSort(list).forEach(c => { c.classList.add('cap'); capGrid.appendChild(c); });
              view.appendChild(capGrid);
            });
            return true;
          };
          let hasCapShown = false;
          if (hasCap) {
            // Can the team actually burn the remaining budget? Workable hours left this month
            // (every team member at TEAM_DAILY_HOURS per remaining work day) against the
            // remaining capacity across every budgeted card above.
            const possible = r2(TEAM_MEMBERS.length * TEAM_DAILY_HOURS * wp.left);
            const remaining = Math.max(left, 0);
            const gap = r2(possible - remaining);
            const short = gap < 0;
            const people = TEAM_MEMBERS.length;
            // Pace each person would need to clear the remaining capacity by month end.
            const perDay = people && wp.left ? remaining / (people * wp.left) : null;
            const pctNeeded = possible ? remaining / possible * 100 : (remaining > 0 ? Infinity : 0);
            // One panel: verdict headline, a labelled meter, then four aligned stats. The verdict
            // leads so "can we physically do this?" is never a sum the reader has to work out.
            const scale = Math.max(possible, remaining) || 1;
            const pct = v => (v / scale * 100).toFixed(2) + '%';
            const covered = Math.min(possible, remaining);
            const stat = (n, l, sub, neg) => `<div class="av-stat"><div class="n${neg ? ' neg' : ''}">${esc(n)}</div>
                <div class="l">${esc(l)}</div>${sub ? `<div class="s">${esc(sub)}</div>` : ''}</div>`;
            const panel = `<div class="avail ${short ? 'over' : 'ok'}">
                <div class="av-head">
                  <span class="av-badge">${short ? 'Not achievable' : 'Achievable'}</span>
                  <span class="av-line">${short
                    ? `<strong>${h2(-gap)} h</strong> of remaining capacity can't be worked this month`
                    : `<strong>${h2(gap)} h</strong> of team time to spare this month`}</span>
                </div>
                <div class="av-meter-labels">
                  <span style="width:${pct(covered)}">${short ? 'Team can work' : 'Remaining capacity'} · ${h2(covered)} h</span>
                  ${short ? `<span class="over" style="width:${pct(-gap)}">Over limit · ${h2(-gap)} h</span>` : ''}
                </div>
                <div class="avail-meter" role="img" aria-label="Remaining capacity ${h2(remaining)} h against ${h2(possible)} h possible">
                  <div class="seg ok" style="width:${pct(covered)}"></div>
                  ${short ? `<div class="seg over" style="width:${pct(-gap)}"></div>` : ''}
                  <div class="mark" style="left:${pct(possible)}"></div>
                </div>
                <div class="avail-legend"><span>0 h</span><span>${short ? `${h2(remaining)} h needed` : `${h2(possible)} h possible`}</span></div>
                <div class="av-stats">
                  ${stat(h2(possible) + ' h', 'Team hours possible', `${people} people × ${h2(TEAM_DAILY_HOURS)} h × ${plural(wp.left, 'day')}`)}
                  ${stat(h2(remaining) + ' h', 'Remaining capacity', 'across every budget below', short)}
                  ${stat(perDay != null ? h2(perDay) + ' h' : '—', 'Hours/day each needed', `limit ${h2(TEAM_DAILY_HOURS)} h`, perDay != null && perDay > TEAM_DAILY_HOURS)}
                  ${stat((isFinite(pctNeeded) ? pctNeeded.toFixed(0) : '—') + '%', 'Of possible hours needed', 'over 100% = impossible', short)}
                </div>
              </div>`;
            view.insertAdjacentHTML('beforeend',
              '<h2 class="section-h flush">Team availability · rest of month</h2>' + panel);
            const msa = capSection('MSA projects · monthly retainers', null, false);
            const est = capSection('Estimate-based projects', 'Estimate', false,
              `<span class="sf-term">Capacity</span><span class="sf-op">=</span>` +
              `<span class="sf-term est">Estimated hours</span><span class="sf-txt">of tasks due</span>` +
              `<span class="sf-term">${esc(rangeLabel(dateStart, dateEnd))}</span>`);
            const sup = capSection('Support + Maintenance', 'Support', false);
            hasCapShown = msa || est || sup;
          }
          // Hourly engagements (billed by the hour): any budgeted card of kind "Hourly" (e.g. a
          // whole-board carve-out) followed by the uncapped hourly projects' logged-hours cards.
          const hourlyCap = [...groups.filter(w => w.kind === 'Hourly').map(w => tag(groupCard(w), planId.grp(w), w)),
                             ...standalone.filter(w => w.kind === 'Hourly').map(w => tag(capCard(w), planId.p(w), w)),
                             ...carves.filter(w => w.kind === 'Hourly').map(w => tag(carveCard(w), planId.carve(w), w))];
          const hourly = others.filter(w => w.kind === 'Hourly' && !isOut('p:' + w.gid));
          if (!hourlyCap.length && !hourly.length && hasCap && plan.status === 'in')
            view.insertAdjacentHTML('beforeend', secDropOnly('Hourly projects', 'Hourly'));
          if (hourlyCap.length || hourly.length) {
            view.insertAdjacentHTML('beforeend',
              `<h2 class="section-h${hasCapShown ? '' : ' flush'}">Hourly projects</h2>`);
            const grid = document.createElement('div');
            grid.className = 'grid cap-grid';
            grid.dataset.drop = 'in';
            grid.dataset.kind = 'Hourly';
            // One shared order for the whole section, so a budgeted card can be moved past an
            // uncapped one and stay there.
            hourlyCap.forEach(c => c.classList.add('cap'));
            planSort([...hourlyCap, ...hourly.map(tagSort)]).forEach(c => grid.appendChild(c));
            view.appendChild(grid);
          }
          const section = (title, rows, flush, aside) => {
            if (!rows.length) return;
            view.insertAdjacentHTML('beforeend',
              `<h2 class="section-h${flush ? ' flush' : ''}">${esc(title)}` +
              `${aside ? ` <span class="section-aside">${esc(aside)}</span>` : ''}</h2>`);
            const grid = document.createElement('div');
            grid.className = 'grid';
            grid.dataset.drop = 'sort';   // reorder only — these don't count toward capacity
            planSort(rows.map(tagSort)).forEach(c => grid.appendChild(c));
            view.appendChild(grid);
          };
          // "Not this month": the drop zone for cards taken out of this month's capacity.
          if (hasCap) {
            const monthName = new Date(dateStart + 'T00:00').toLocaleDateString('en-US', { month: 'long' });
            view.insertAdjacentHTML('beforeend', `<h2 class="section-h">Not this month ` +
              `<span class="section-aside">(not calculated into capacity)</span></h2>`);
            if (plan.error) view.insertAdjacentHTML('beforeend', `<p class="plan-err">${esc(plan.error)}</p>`);
            if (plan.status !== 'in') {
              view.insertAdjacentHTML('beforeend', `<div class="plan-empty">
                Sign in with your ${esc(DOMAIN_TEXT)} Google account to see and change which projects
                are out of ${esc(monthName)}. Until then every project counts toward capacity.
                <div><button class="btn plan-signin">Sign in with Google</button></div></div>`);
            } else {
              const grid = document.createElement('div');
              grid.className = 'grid cap-grid plan-out';
              grid.dataset.drop = 'out';
              moved.forEach(c => {
                c.classList.add('cap');
                c.insertAdjacentHTML('beforeend', planMovedLine(c.dataset.planId));
                grid.appendChild(c);
              });
              grid.insertAdjacentHTML('beforeend', `<div class="plan-empty${moved.length ? ' slim' : ''}">
                ${moved.length ? 'Drag a card back up to count it again.'
                               : `Drag a card here to take it out of ${esc(monthName)}'s capacity.`}</div>`);
              view.appendChild(grid);
            }
          }
          const rest = others.filter(w => w.kind !== 'Hourly' && !isOut('p:' + w.gid));
          const anyAbove = hasCap || hourlyCap.length || hourly.length;
          section('Other projects', rest, !anyAbove, '(not calculated into capacity)');
          section('Archived projects', archived.filter(w => !isOut('p:' + w.gid)), !anyAbove && !rest.length);
        }
        wireRangeSel();
        planWire(view);
      }
    } else if (dashTab === 'settings') {
      renderSettingsTab();
    }
  }

  // Settings: one tab, a settings page with its own section list (Theme, Graph colors,
  // Holidays) beside a pane. Each section keeps its own renderer, drawing into the pane through
  // settingsRoot(); settingsSection is the open one (kept across re-renders and tab switches).
  let settingsSection = 'theme';
  const SETTINGS_SECTIONS = [
    { group: 'Personal', items: [
      { key: 'theme', label: 'Theme', hint: 'How the dashboard looks to you', scope: 'Only you',
        desc: 'Backgrounds, panels and the two accents. Saved to your account, so it follows you to every browser and nobody else sees a change.',
        icon: 'palette' },
      { key: 'colors', label: 'Graph colors', hint: 'People and projects in charts', scope: 'Only you',
        desc: 'A color for each person (the stacked bars) and each project (the Team Capacity donuts). Saved to your account.',
        icon: 'chart-pie' },
    ] },
    { group: 'Team', items: [
      { key: 'holidays', label: 'Holidays', hint: 'Shared days off', scope: 'Shared with everyone',
        desc: 'Days that are not work days. Anyone signed in can add, edit or remove one, and every work-day count (pace, team availability, the Gantt) updates for the whole team.',
        icon: 'calendar-days' },
    ] },
  ];
  const settingsItem = k => SETTINGS_SECTIONS.flatMap(g => g.items).find(i => i.key === k);
  // Draw the settings tab bar (shadcn-style segmented tabs, scope tag on the right) and return
  // the body element the open section renders into, full width below it.
  function settingsRoot() {
    const cur = settingsItem(settingsSection) || settingsItem('theme');
    const items = SETTINGS_SECTIONS.flatMap(g => g.items);
    view.innerHTML = `<div class="set-bar">
        <div class="set-tabs" role="tablist" aria-label="Settings sections">${items.map(i => `
          <button class="set-tab${i.key === cur.key ? ' on' : ''}" role="tab" data-sec="${i.key}"
                  aria-selected="${i.key === cur.key}" title="${esc(i.hint)}">${icon(i.icon)}<span>${esc(i.label)}</span></button>`).join('')}
        </div>
        <span class="set-scope${cur.scope.startsWith('Shared') ? ' shared' : ''}">${esc(cur.scope)}</span>
      </div>
      <div class="set-body" id="set-body" role="tabpanel"></div>`;
    view.querySelectorAll('.set-tab').forEach(b => b.onclick = () => {
      if (b.dataset.sec === settingsSection) return;
      settingsSection = b.dataset.sec; plan.error = null; renderSettingsTab();
    });
    return document.getElementById('set-body');
  }
  function renderSettingsTab() {
    destroyCharts();
    if (settingsSection === 'colors') renderSettings();
    else if (settingsSection === 'holidays') renderHolidays();
    else renderTheme();
  }

  // Settings › Holidays: the shared list of days off. Summary, one toolbar (the add form),
  // then a table per year. Each add/remove is saved straight away (planHoliday); Edit turns a
  // row into inputs, saved with planHolidayReplace. holEdit = the date of the row being edited
  // (kept across the re-render a live snapshot triggers).
  let holEdit = null;
  function renderHolidays() {
    const root = settingsRoot();
    planInit();
    planWatch();
    const now = new Date(), pad = n => String(n).padStart(2, '0');
    const today = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`, year = today.slice(0, 4);
    const dow = d => new Date(d + 'T00:00').toLocaleDateString('en-US', { weekday: 'short' });
    const weekend = d => [0, 6].includes(new Date(d + 'T00:00').getDay());
    const [ms, me] = monthRange();
    const upcoming = holidayList.filter(h => h.date >= today && !weekend(h.date));
    const canEdit = plan.status === 'in';
    root.innerHTML = summaryBar([
      { n: holidayList.filter(h => h.date.startsWith(year) && !weekend(h.date)).length, l: `Weekday holidays in ${year}` },
      { n: upcoming.length ? fmtDate(upcoming[0].date) : '—', l: upcoming.length ? 'Next: ' + (upcoming[0].name || 'holiday') : 'Next holiday' },
      { n: workdayProgress(ms, me).total, l: 'Work days this month' },
      { n: workdayProgress(`${year}-01-01`, `${year}-12-31`).total, l: `Work days in ${year}` },
    ]) + (canEdit ? `<div class="toolbar">
        <span class="tb-group"><span class="tb-label">Add holiday</span>
          <input type="date" id="hol-date" aria-label="Date">
          <input type="text" id="hol-name" class="hol-name" placeholder="Name (e.g. Thanksgiving)" maxlength="60">
          <button class="btn" id="hol-add">Add</button></span>
      </div>` : `<div class="plan-empty">Sign in with your ${esc(DOMAIN_TEXT)} Google account to add or remove holidays.
        <div><button class="btn plan-signin">Sign in with Google</button></div></div>`)
      + (plan.error ? `<p class="plan-err">${esc(plan.error)}</p>` : '')
      + (!plan.holidaysSaved ? `<p class="cap-edit-help">Showing the starting list from the code — the first change saves it to the shared list.</p>` : '');
    const years = [...new Set(holidayList.map(h => h.date.slice(0, 4)))].sort().reverse();
    if (!years.length) root.insertAdjacentHTML('beforeend', note('No holidays yet.'));
    years.forEach((y, i) => {
      const rows = holidayList.filter(h => h.date.startsWith(y)).map(h => canEdit && h.date === holEdit ? `
        <tr class="parent editing">
          <td colspan="2"><input type="date" class="hol-e-date" value="${esc(h.date)}" aria-label="Date"></td>
          <td colspan="2"><input type="text" class="hol-name hol-e-name" value="${esc(h.name || '')}" maxlength="60"
                 placeholder="Name" aria-label="Holiday name"></td>
          <td class="hol-act"><button class="btn hol-save" data-date="${esc(h.date)}">Save</button>
            <button class="btn hol-btn hol-cancel">Cancel</button></td>
        </tr>` : `
        <tr class="parent${h.date < today ? ' past' : ''}">
          <td class="nowrap">${esc(fmtDate(h.date))}</td><td>${esc(dow(h.date))}</td>
          <td>${esc(h.name || '')}</td>
          <td>${weekend(h.date) ? '<span class="badge none">Weekend — not a work day anyway</span>' : ''}</td>
          <td class="hol-act">${canEdit ? `<button class="btn hol-btn hol-edit" data-date="${esc(h.date)}">Edit</button>
            <button class="btn hol-btn hol-del" data-date="${esc(h.date)}">Remove</button>` : ''}</td>
        </tr>`).join('');
      root.insertAdjacentHTML('beforeend', `<h2 class="section-h${i === 0 ? ' flush' : ''}">${esc(y)}</h2>
        <table class="tasks hol-table"><thead><tr><th>Date</th><th>Day</th><th>Holiday</th><th></th><th></th></tr></thead>
        <tbody>${rows}</tbody></table>`);
    });
    planWire(view);
    if (!canEdit) return;
    const add = document.getElementById('hol-add'), dIn = document.getElementById('hol-date'),
          nIn = document.getElementById('hol-name');
    const submit = async () => {
      if (!dIn.value) { dIn.focus(); return; }
      if (HOLIDAYS.has(dIn.value)) { plan.error = fmtDate(dIn.value) + ' is already on the list.'; renderHolidays(); return; }
      add.disabled = true; plan.error = null;
      await planHoliday({ date: dIn.value, name: nIn.value.trim() }, true);
    };
    add.onclick = submit;
    [dIn, nIn].forEach(el => el.onkeydown = ev => { if (ev.key === 'Enter') submit(); });
    root.querySelectorAll('.hol-del').forEach(b => b.onclick = async () => {
      const day = holidayList.find(h => h.date === b.dataset.date);
      if (!day || !confirm(`Remove ${day.name || 'the holiday'} on ${fmtDate(day.date)}?`)) return;
      b.disabled = true; plan.error = null;
      await planHoliday({ date: day.date, name: day.name || '' }, false);
    });
    root.querySelectorAll('.hol-edit').forEach(b => b.onclick = () => {
      holEdit = b.dataset.date; plan.error = null; renderHolidays();
      const n = root.querySelector('.hol-e-name');
      if (n) { n.focus(); n.select(); }
    });
    const cancel = root.querySelector('.hol-cancel');
    if (cancel) cancel.onclick = () => { holEdit = null; plan.error = null; renderHolidays(); };
    const save = root.querySelector('.hol-save');
    if (save) {
      const eDate = root.querySelector('.hol-e-date'), eName = root.querySelector('.hol-e-name');
      const doSave = async () => {
        const day = holidayList.find(h => h.date === save.dataset.date);
        if (!day) { holEdit = null; return renderHolidays(); }   // removed by someone else meanwhile
        if (!eDate.value) { eDate.focus(); return; }
        const next = { date: eDate.value, name: eName.value.trim() };
        if (next.date === day.date && next.name === (day.name || '')) { holEdit = null; return renderHolidays(); }
        if (next.date !== day.date && HOLIDAYS.has(next.date)) {
          plan.error = fmtDate(next.date) + ' is already on the list.'; return renderHolidays();
        }
        save.disabled = true; save.textContent = 'Saving…'; plan.error = null;
        if (await planHolidayReplace({ date: day.date, name: day.name || '' }, next)) holEdit = null;
        renderHolidays();
      };
      save.onclick = doSave;
      [eDate, eName].forEach(el => el.onkeydown = ev => {
        if (ev.key === 'Enter') doSave();
        if (ev.key === 'Escape') cancel.onclick();
      });
    }
  }

  // Settings › Graph Colors: two sections, People (the per-person stacked bars) and Projects
  // (the Team Capacity donut slices), each a live preview chart over a list of color pickers.
  // Every choice is saved per person (savePersonColorConfig / saveProjectColorConfig →
  // users/{uid}.graphColors) and recolors the preview as the picker moves.
  function renderSettings() {
    destroyCharts();
    const root = settingsRoot();
    const colorRow = (kind, i, name, color, custom) => `<div class="color-row" data-kind="${kind}" data-i="${i}">
        <input type="color" class="color-pick" value="${color}" aria-label="Color for ${esc(name)}">
        <span class="color-name">${esc(name)}</span>
        <button class="reset-one"${custom ? '' : ' disabled'}>Reset</button>
      </div>`;
    // Everyone we might color: known team + Unassigned, plus anyone seen in a chart this
    // session, plus anyone who already has a saved color.
    const people = [...new Set([...TEAM_MEMBERS, 'Unassigned', ..._seenPeople, ...Object.keys(personColorConfig)])];
    // Every project a ring can show: the roster, the carve-outs (their own slices on Team
    // Capacity), anything a ring drew this session, and anything already given a color.
    const projects = [...new Set([...PROJECT_ROSTER, ...(Array.isArray(carveData) ? carveData.map(c => c.name) : []),
                                  ..._seenProjects, ...Object.keys(projectColorConfig)])]
      .filter(n => n && n !== OTHER_SLICE && n !== FREE_SLICE);
    root.innerHTML = `<h2 class="section-h flush">People</h2>
      <div class="chart-box preview-box"><canvas id="chart"></canvas></div>
      <div class="panel color-panel">
        <div class="color-list">${people.map((p, i) => colorRow('person', i, p, personColor(p), p in personColorConfig)).join('')}</div>
        <div class="color-actions"><button class="btn back" id="reset-people">Reset people to defaults</button></div>
      </div>
      <h2 class="section-h">Projects</h2>
      <div class="chart-box preview-box"><canvas id="proj-preview"></canvas></div>
      <div class="panel color-panel">
        <div class="color-list color-cols">${projects.map((p, i) => colorRow('project', i, p, projectColor(p), p in projectColorConfig)).join('')}</div>
        <div class="color-actions"><button class="btn back" id="reset-projects">Reset projects to defaults</button></div>
      </div>`;
    // Sample data: stable made-up hours (same every render), so only the colors move as you pick.
    const sample = (p, j) => r2(4 + ((p.length * 7 + j * 13 + p.charCodeAt(0)) % 23) * 0.75);
    const barProjects = (PROJECT_ROSTER.length ? PROJECT_ROSTER : ['Project A', 'Project B', 'Project C']).slice(0, 5);
    chart = new Chart(document.getElementById('chart'), {
      type: 'bar',
      data: { labels: barProjects, datasets: people.map((p, i) => ({
        label: p, data: barProjects.map((_, j) => sample(p, j + i)),
        backgroundColor: personColor(p), borderColor: personColor(p), borderWidth: 0 })) },
      options: { responsive: true, maintainAspectRatio: false, animation: false,
        plugins: { legend: { position: 'bottom' },
                   tooltip: { callbacks: { label: c => `${c.dataset.label}: ${h2(c.parsed.y)} h` } } },
        scales: { x: { stacked: true, title: { display: true, text: 'Project' } },
                  y: { stacked: true, beginAtZero: true, title: { display: true, text: 'Hours logged' } } } },
    });
    // One ring with every project as a slice, legend beside it, so each color reads against
    // its neighbours the way it will on Team Capacity.
    const ring = new Chart(document.getElementById('proj-preview'), {
      type: 'doughnut',
      data: { labels: projects, datasets: [{ data: projects.map((p, j) => sample(p, j)),
        backgroundColor: projects.map(projectColor), borderColor: DONUT_BORDER, borderWidth: 2 }] },
      options: { responsive: true, maintainAspectRatio: false, animation: false, cutout: '58%',
        plugins: { legend: { position: 'right', labels: { boxWidth: 12, padding: 8 } },
                   tooltip: { callbacks: { label: c => `${c.label}: ${h2(c.parsed)} h` } } } },
    });
    donutCharts.push(ring);   // torn down by destroyCharts like any other ring
    // A full update(), not update('none'): 'none' redraws with Chart.js's cached element colors.
    const repaint = kind => {
      if (kind === 'person') chart.data.datasets.forEach(d => { d.backgroundColor = d.borderColor = personColor(d.label); });
      else ring.data.datasets[0].backgroundColor = projects.map(projectColor);
      (kind === 'person' ? chart : ring).update();
    };
    root.querySelectorAll('.color-row').forEach(row => {
      const kind = row.dataset.kind, person = kind === 'person';
      const name = (person ? people : projects)[+row.dataset.i];   // by index: names may hold any characters
      const cfg = () => person ? personColorConfig : projectColorConfig;
      const save = () => person ? savePersonColorConfig() : saveProjectColorConfig();
      const pick = row.querySelector('.color-pick'), reset = row.querySelector('.reset-one');
      pick.oninput = () => { cfg()[name] = pick.value; save(); reset.disabled = false; repaint(kind); };
      reset.onclick = () => {
        delete cfg()[name]; save(); reset.disabled = true;
        pick.value = person ? personDefaultColor(name) : projectColor(name);
        repaint(kind);
      };
    });
    document.getElementById('reset-people').onclick = () => { personColorConfig = {}; savePersonColorConfig(); renderSettings(); };
    document.getElementById('reset-projects').onclick = () => { projectColorConfig = {}; saveProjectColorConfig(); renderSettings(); };
  }

  // Settings › Theme: one card per theme, each painted in that theme's own colors — a miniature
  // of the page (background, a sidebar with the active item, a panel with an estimated and a
  // logged bar) — so it previews before it's picked. The inline colors are the theme's data, not
  // chrome. Clicking one applies it at once and saves it for this person (setTheme). `msg`
  // reports a save that didn't reach their account.
  // The cards run in order of their surface color, so similar shades sit together: neutral
  // greys/blacks first (darkest last), then tinted themes around the color wheel by hue
  // (green → teal → blue → violet → pink → brown). Custom is always last. Read off `panel`,
  // where a theme's tint shows most.
  function themeOrderKey(t){
    const [r, g, b] = [1, 3, 5].map(i => parseInt(t.surf.panel.slice(i, i + 2), 16) / 255);
    const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min, l = (max + min) / 2;
    const sat = d === 0 ? 0 : d / (1 - Math.abs(2 * l - 1));
    // Neutral: grouped first, lightest grey leading. 0.18, because dark colors read as more
    // saturated than they look (Classic's blue-grey ≈ .15, Orchid's faint plum ≈ .21).
    if (sat < 0.18) return [0, -l];
    let h = max === r ? ((g - b) / d) % 6 : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
    h = (h * 60 + 360) % 360;
    return [1, (h + 240) % 360];      // start the wheel at green (120°) so warm browns land at the end
  }
  const byShade = (a, b) => { const x = themeOrderKey(a), y = themeOrderKey(b); return x[0] - y[0] || x[1] - y[1]; };
  // One theme card, painted in that theme's own colors.
  function themeCardHtml(t){
    const on = t.id === theme, s = t.surf, k = themeTones(t);
    const bar = (label, pair, w, n) => `<div class="th-row" style="color:${s.muted}">
        <span class="th-l">${label}</span>
        <span class="th-bar" style="background:${k.blkOff}"><i style="width:${w}%;background:${pair[0]}"></i></span>
        <span class="th-n" style="color:${pair[1]}">${h2(n)}</span></div>`;
    return `<div class="card theme-card${on ? ' on' : ''}" data-theme="${t.id}" role="button" tabindex="0"
                 aria-pressed="${on}" style="background:${s.panel};border-color:${on ? '' : s.border};color:${s.text}">
      <h3>${esc(t.name)}${on ? '<span class="th-cur">Current</span>' : ''}</h3>
      <div class="th-mini" style="background:${s.bg};border-color:${s.border}">
        <div class="th-side" style="background:${s.panel};border-color:${s.border}">
          <i style="background:${t.est[0]}"></i><i style="background:${s.panel2}"></i>
          <i style="background:${t.act[0]}"></i><i style="background:${s.panel2}"></i></div>
        <div class="th-main" style="background:${s.panel2};border-color:${s.border}">
          ${bar('Estimated', t.est, 72, 96)}${bar('Logged', t.act, 54, 71.5)}</div>
      </div></div>`;
  }
  // Settings › Theme. Picking Custom opens its editor below the grid: one color picker per
  // CUSTOM_FIELDS entry, applied live as it moves (updateCustomTheme) and saved for this person.
  // "Start from" copies a preset's colors in as a starting point.
  function renderTheme(msg) {
    const root = settingsRoot();
    const ordered = THEMES.slice().sort(byShade);
    const editing = theme === 'custom';
    root.innerHTML = `<div class="grid">${ordered.map(themeCardHtml).join('')}${themeCardHtml(customThemeEntry(customTheme))}</div>
      <p class="note" id="theme-msg"${msg ? '' : ' hidden'}>${esc(msg || '')}</p>
      ${editing ? `<h2 class="section-h">Custom theme</h2>
        <div class="panel ct-panel">
          <div class="ct-grid">${CUSTOM_FIELDS.map(f => `<label class="ct-row">
              <input type="color" class="color-pick" data-k="${f.k}" value="${customTheme[f.k]}">
              <span class="ct-text"><span class="ct-label">${esc(f.label)}</span><span class="ct-hint">${esc(f.hint)}</span></span>
            </label>`).join('')}</div>
          <div class="ct-actions">
            <span class="ct-label">Start from</span>
            <select id="ct-base">${ordered.map(t => `<option value="${t.id}">${esc(t.name)}</option>`).join('')}</select>
            <button class="btn ct-btn" id="ct-copy">Copy its colors</button>
          </div>
          <p class="hint">Keep the two accents easy to tell apart, and steer clear of red and yellow — on this dashboard
            red means over budget and yellow marks pace.</p>
        </div>` : ''}`;
    root.querySelectorAll('.theme-card').forEach(c => {
      const pick = async () => { const m = await setTheme(c.dataset.theme); renderTheme(m); };
      c.onclick = pick;
      c.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } };
    });
    if (!editing) return;
    // Live edits repaint only the Custom card, never the whole tab — re-rendering would
    // detach the color input whose picker is open.
    const msgEl = document.getElementById('theme-msg');
    const saved = m => { msgEl.hidden = !m; msgEl.textContent = m || ''; };
    const repaintCard = () => {
      const old = root.querySelector('.theme-card[data-theme="custom"]');
      old.insertAdjacentHTML('afterend', themeCardHtml(customThemeEntry(customTheme)));
      const card = old.nextElementSibling;
      old.remove();
      card.onclick = () => {};   // already the current theme
    };
    root.querySelectorAll('.ct-row .color-pick').forEach(inp => inp.oninput = () => {
      updateCustomTheme({ [inp.dataset.k]: inp.value }, saved);
      repaintCard();
    });
    document.getElementById('ct-copy').onclick = () => {
      const t = THEMES.find(x => x.id === document.getElementById('ct-base').value);
      if (!t) return;
      updateCustomTheme(Object.assign({}, t.surf, { est: t.est[0], act: t.act[0] }), saved);
      renderTheme();
    };
  }

  wireSidebar(renderTab);

  // Loads the selected range's "Actual Hours" widgets (used on its own when the range changes).
  async function loadLogged(refresh) {
    const s = dateStart, e = dateEnd;   // capture so a fast re-pick doesn't paint stale data
    try {
      const url = `/api/logged?start=${s}&end=${e}` + (refresh ? '&refresh=1' : '');
      const j = await timed(`data: logged hours ${s}…${e}`, getJson(url));
      if (s !== dateStart || e !== dateEnd) return;   // a newer range was picked mid-flight
      // Carve-outs read the project trees and time entries /api/logged just loaded, so they
      // are fetched after it rather than alongside — that way they cost no Asana calls.
      const c = await timed('data: carve-outs', getJson(url.replace('/api/logged', '/api/carveouts')));
      if (s !== dateStart || e !== dateEnd) return;
      // Swap in the fresh data and drop the per-person/per-item splits built from the old (the
      // saved snapshot's, or the previous range's) only now, so they stay on screen until then.
      loggedData = j; carveData = c; loggedGen++; freshLogged = true;
      personStatsCache = {}; projPersonCache = {}; teamSliceCache = {}; itemStatsCache = {}; dailyStatsCache = {}; oddEntryCache = {}; personLoading = {};
    } catch (err) { loadError = err; view.innerHTML = fmtErr(err); return; }
    // Time Audit nav badge: tally this range's time entries in the background, whatever tab is
    // open. /api/logged/<gid> reads the entries /api/logged just cached — no Asana calls.
    if (loggedData.some(w => w.hours > 0)) loadPersonStats(s + ':' + e);
    updateAuditBadge();
    await mePromise;   // so Daily Log knows who "you" are before it picks its default assignee
    if (['capacity', 'actualproj', 'actualdaily', 'teamactual', 'audit'].includes(dashTab)) renderTab();
  }

  // Who owns the token, resolved once at startup and awaited before any render that could
  // apply a "you" default. A failure here is not worth an error banner — the filters simply
  // open on everyone — so it resolves to null instead of rejecting.
  const mePromise = fetch('/api/me').then(r => r.json())
    .then(j => { currentUser = (j && j.name) || null; refreshSideUser(); })
    .catch(() => { currentUser = null; })
    .finally(() => { meKnown = true; });

  async function loadAll(refresh) {
    btn.disabled = true; btn.textContent = refresh ? 'Refreshing…' : 'Refresh';
    const q = refresh ? '?refresh=1' : '';
    // Estimated and logged hours load together, but the estimated tabs paint as soon as their
    // half lands — logged hours (most of the Asana calls) keep loading behind them, and the
    // Actual Hours tabs show "Loading…" until loadLogged() paints them.
    loadError = null;
    loading = true; setUpdatedLabel();
    const t0 = performance.now();
    dbg(`data: load started${refresh ? ' (full refresh)' : ''}`);
    const loggedDone = loadLogged(refresh);
    try {
      const [e, grp] = await Promise.all([
        timed('data: projects (estimated)', getJson('/api/projects' + q)),
        groupsConfig ? Promise.resolve(groupsConfig) : getJson('/api/groups'),
      ]);
      // Team load derives from the per-project detail that /api/projects just (re)built,
      // so it reads the warm cache — no refresh flag, no duplicate Asana pulls.
      const t = await timed('data: team load', getJson('/api/assignees'));
      estData = e; groupsConfig = grp; teamData = t; freshEst = true;
    } catch (err) { loadError = err; }
    // A failed load shows its error rather than rendering half-loaded data.
    if (loadError) view.innerHTML = fmtErr(loadError); else renderTab();
    // Time Audit (and its nav badge): re-read the project details in the background, whatever
    // tab is open (served from the cache /api/projects just filled — no Asana calls).
    if (!loadError) loadAudit(true);
    await loggedDone;
    dbg(`data: ${loadError ? 'load FAILED: ' + (loadError.message || loadError) : 'load complete'} — ` +
        `${((performance.now() - t0) / 1000).toFixed(2)}s`);
    loading = false; setUpdatedLabel();
    saveSnapshot();
    btn.disabled = false; btn.textContent = 'Refresh';
  }

  // Save what's loaded so the next visit opens on it instantly. Only once both halves are fresh
  // (never re-save the snapshot we opened on), and only for the default range — the one a fresh
  // visit starts on. Large pieces are dropped first if the browser's storage is full.
  function saveSnapshot() {
    if (!freshEst || !freshLogged || loadError) return;
    const [s, e] = monthRange();
    if (dateStart !== s || dateEnd !== e) return;
    const key = s + ':' + e;
    const snap = { v: 1, at: Date.now(), start: s, end: e, estData, groupsConfig, teamData, loggedData, carveData,
      stats: personStatsCache[key] ? { person: personStatsCache[key], projPerson: projPersonCache[key],
        teamSlice: teamSliceCache[key], item: itemStatsCache[key], daily: dailyStatsCache[key],
        odd: oddEntryCache[key] } : null,
      auditDetails };
    for (const drop of [[], ['auditDetails'], ['auditDetails', 'stats']]) {
      drop.forEach(k => { snap[k] = null; });
      try { localStorage.setItem(SNAP_KEY, JSON.stringify(snap)); return; } catch (err) { /* full: shrink */ }
    }
  }

  // A reloaded page (see pageReloaded) skips the saved snapshot and hides behind a full-screen
  // cover until a full re-read of Asana has landed, so nothing old is on screen during a refresh.
  const refreshing = pageReloaded;
  pageReloaded = false;
  if (refreshing) {
    const cover = document.createElement('div');
    cover.id = 'refresh-cover'; cover.className = 'refresh-cover';
    cover.innerHTML = note('Refreshing from Asana…');
    document.body.appendChild(cover);
  }

  // Open on the saved snapshot, if there is one: every tab paints straight away from it, and
  // loadAll swaps the fresh data in as each half lands.
  const snap = refreshing ? null : readSnapshot();
  if (snap) {
    estData = snap.estData; groupsConfig = snap.groupsConfig; teamData = snap.teamData;
    auditDetails = snap.auditDetails || null;
    if (snap.start === dateStart && snap.end === dateEnd) {
      loggedData = snap.loggedData; carveData = snap.carveData;
      const key = dateStart + ':' + dateEnd, st = snap.stats;
      if (st) {
        personStatsCache[key] = st.person; projPersonCache[key] = st.projPerson;
        teamSliceCache[key] = st.teamSlice; itemStatsCache[key] = st.item;
        dailyStatsCache[key] = st.daily; oddEntryCache[key] = st.odd || [];
      }
    }
    savedAt = snap.at;
  }
  btn.onclick = () => location.reload();   // same as F5: a full refresh (pageReloaded)
  dbg('dashboard: ' + (refreshing ? 'page reload → full refresh behind the cover'
    : snap ? `opened on saved data from ${Math.round((Date.now() - snap.at) / 60000)} min ago`
    : 'no saved data — showing Loading…'));
  renderTab();        // paint sidebar + active tab immediately (saved data, or "Loading…")
  dbg('dashboard: first paint');
  // navigation = cached; a reload from the Refresh button re-reads Asana, then lifts the cover
  loadAll(refreshing).finally(() => { const c = document.getElementById('refresh-cover'); if (c) c.remove(); });
}

async function renderDetail(gid) {
  app.innerHTML = `
    <div class="layout">
      ${sidebarHtml()}
      <main class="content">
        <div id="crumbs" class="crumbs">Loading…</div>
        <div class="head">
          <h1 id="page-title"></h1>
          <div class="head-right">
            <span class="presence" id="presence-slot"></span>
            <span id="dash-updated" class="dash-updated"></span>
            <button class="btn" id="refresh">Refresh</button>
          </div>
        </div>
        <p class="sub" id="sub"></p>
        <div id="view"></div>
      </main>
    </div>`;
  wireSidebar(null);
  const toDash = () => { location.hash = ''; };
  const btn = document.getElementById('refresh');
  let detailData = null;

  // This page is a drill-in from Projects · Estimated, so it reads that tab's filters rather
  // than starting fresh: the status checkboxes and "Include Unassigned". Both are module-level
  // and hash routing never reloads the page, so they survive the navigation.
  const estStatusOn = s => !estStatusFilter || estStatusFilter.has(s);
  const estKept = t => estStatusOn(t.section || NO_STATUS);
  const estFilterNote = () =>
    (estStatusFilter ? ` · status: ${[...estStatusFilter].join(', ')}` : '') +
    (estHideUnassigned ? ' · Unassigned excluded' : '');

  function showChart() {
    const d = detailData;
    setCrumbs([{label:'Dashboard', fn:toDash}, {label:d.name}]);
    // Re-aggregate per assignee from the task rows rather than using the payload's precomputed
    // totals, so the status filter can be applied on the way — a filtered bar here then equals
    // that person's slice of the bar clicked on Projects · Estimated. A subtask takes its
    // parent's status column, exactly as the dashboard chart treats it.
    const agg = {};
    const add = (name, est, act) => {
      const a = agg[name] || (agg[name] = { est: 0, act: 0, count: 0 });
      a.est += est || 0; a.act += act || 0; a.count += 1;
    };
    d.tasks.filter(estKept).forEach(t => {
      add(t.assignee, t.hours, t.actual);
      t.subtasks.forEach(s => add(s.assignee, s.hours, s.actual));
    });
    // Bars are REMAINING hours (estimated − time already tracked), the same measure as the
    // Projects · Estimated chart this page is clicked from, sorted most-remaining-first.
    // Over-run people would push the axis below zero, so bars floor at 0 and the true numbers
    // stay in the tooltip and the task table.
    const people = Object.entries(agg)
      .filter(([name]) => !(estHideUnassigned && name === 'Unassigned'))
      .map(([name, a]) => ({ name, est: r2(a.est), act: r2(a.act), count: a.count, rem: r2(a.est - a.act) }))
      .sort((a, b) => b.rem - a.rem);
    const labels = people.map(p => p.name), rem = people.map(p => p.rem);
    const barHours = rem.map(h => Math.max(0, h));
    destroyCharts();
    if (!people.length) {
      document.getElementById('view').innerHTML =
        noteBox('No tasks match the filters carried over from the Bar Chart' + estFilterNote() + '.');
      return;
    }
    document.getElementById('view').innerHTML =
      '<div class="chart-box"><canvas id="chart"></canvas></div>';
    chart = new Chart(document.getElementById('chart'), {
      type:'bar',
      // Per-bar colors, not one flat blue: the same hue this person has on every other
      // per-person chart (and in the Graph Colors tab).
      data:{ labels, datasets:[{ label:'Remaining hours', data:barHours,
        backgroundColor:labels.map(personColor), borderColor:labels.map(personColor),
        borderWidth:1, _people:people }] },
      options:{ responsive:true, maintainAspectRatio:false,
        onClick:(evt, els) => { if (els.length) showTasks(labels[els[0].index]); },
        onHover:(evt, els) => { evt.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
        plugins:{ legend:{display:false}, tooltip:{ callbacks:{
          label: ctx => `Remaining: ${h2(ctx.dataset._people[ctx.dataIndex].rem)} h`,
          afterLabel: ctx => { const p = ctx.dataset._people[ctx.dataIndex];
            return `Est ${h2(p.est)} − actual ${h2(p.act)} · ${plural(p.count, 'item')}`; } } } },
        scales:{ x:{ title:{display:true,text:'Assignee'}, ticks:{ callback:(v,i) => [labels[i], h2(rem[i]) + ' h'] } },
                 y:{ min:0, title:{display:true,text:'Remaining hours'}, ticks:{ callback:v => h2(v) } } } }
    });
  }

  function showTasks(assignee) {
    destroyCharts();
    setCrumbs([{label:'Dashboard', fn:toDash}, {label:detailData.name, fn:showChart}, {label:assignee}]);
    // Same status filter the chart is showing, so this table adds up to the clicked bar.
    const all = detailData.tasks.filter(estKept);
    // Est / actual / remaining per row, so the column of remaining hours adds up to the bar.
    let rows = '', totEst = 0, totAct = 0, items = 0;
    const remCell = rem => `<td class="hours">${h2(r2(rem))} h</td>`;
    // Time on this assignee's unestimated subtasks of `t`: work covered by the parent's
    // estimate, so it burns the parent row down rather than showing as a negative remainder
    // on the subtask row (mirrors sub_burn() server-side).
    const subBurn = t => t.subtasks.filter(s => s.assignee === assignee && !s.hours)
                                   .reduce((a, s) => a + (s.actual || 0), 0);

    function subRow(s, context, burned) {
      totEst += s.hours; totAct += s.actual || 0; items++;
      // A subtask's own status column when it has one (never the parent's); otherwise the
      // cell falls back to stating what the row is.
      return `<tr class="sub${s.done ? ' done' : ''}"><td class="sub-name">${taskLink(s.gid, s.name)}${context}</td>` +
        `<td>${s.done ? '<span class="badge done">Completed</span>'
                      : s.section ? `<span class="badge">${esc(s.section)}</span>`
                                  : '<span class="badge none">Subtask</span>'}</td>` +
        `<td class="hours">${s.hours ? h2(s.hours) + ' h' : '—'}</td>` +
        `<td class="hours">${s.actual ? h2(s.actual) + ' h' : '—'}</td>` +
        remCell(burned ? 0 : s.hours - (s.actual || 0)) + '</tr>';
    }

    // 1. Tasks owned by this assignee, with only THEIR subtasks nested underneath.
    all.filter(t => t.assignee === assignee).forEach(t => {
      totEst += t.hours; totAct += t.actual || 0; items++;
      rows += `<tr class="parent"><td>${taskLink(t.gid, t.name)}</td>` +
        `<td>${t.section ? `<span class="badge">${esc(t.section)}</span>`
                         : `<span class="badge none">${NO_STATUS}</span>`}</td>` +
        `<td class="hours">${h2(t.hours)} h</td>` +
        `<td class="hours">${h2(t.actual || 0)} h</td>` +
        remCell(t.hours - (t.actual || 0) - subBurn(t)) + '</tr>';
      t.subtasks.filter(s => s.assignee === assignee)
                .forEach(s => { rows += subRow(s, '', !s.hours); });
    });

    // 2. This assignee's subtasks that live under someone else's task: no parent row of
    //    theirs to burn down, so these keep their own estimated − actual.
    all.filter(t => t.assignee !== assignee).forEach(t => {
      t.subtasks.filter(s => s.assignee === assignee).forEach(s => {
        rows += subRow(s, ` <span class="muted">(under "${esc(t.name)}" · ${esc(t.assignee)})</span>`, false);
      });
    });

    if (!items) rows = '<tr><td colspan="5" class="muted">No items.</td></tr>';
    document.getElementById('view').innerHTML =
      `<div class="drill-head">
         <button class="btn back" id="tochart">← Back to chart</button>
         <h2>${esc(assignee)}</h2>
       </div>
       <p class="drill-total">${plural(items, 'item')} · ${h2(r2(totEst - totAct))} h remaining · ${h2(totEst)} est − ${h2(totAct)} actual (excludes Completed tasks)${esc(estFilterNote())}</p>
       <table class="tasks">
         <thead><tr><th>Task / Subtask</th><th>Type / Status</th><th class="hours">Est.</th><th class="hours">Actual</th><th class="hours">Remaining</th></tr></thead>
         <tbody>${rows}</tbody>
       </table>`;
    document.getElementById('tochart').onclick = showChart;
  }

  async function load(refresh) {
    btn.disabled = true; btn.textContent = refresh ? 'Refreshing…' : 'Refresh';
    try {
      detailData = await (await fetch('/api/project/' + gid + (refresh ? '?refresh=1' : ''))).json();
      document.getElementById('page-title').textContent = detailData.name;
      document.getElementById('sub').textContent =
        `Remaining estimated hours per assignee (estimated − time tracked) · ${plural(detailData.ntasks, 'task')} (excludes Completed tasks)` +
        estFilterNote();
      document.getElementById('dash-updated').textContent = fmtUpdated(detailData.updated);
      showChart();
    } catch (e) { document.getElementById('view').innerHTML = fmtErr(e); }
    finally { btn.disabled = false; btn.textContent = 'Refresh'; }
  }
  btn.onclick = () => load(true);
  load(false);   // navigation = cached
}

async function renderLoggedDetail(gid) {
  app.innerHTML = `
    <div class="layout">
      ${sidebarHtml()}
      <main class="content">
        <div id="crumbs" class="crumbs">Loading…</div>
        <div class="head">
          <h1 id="page-title"></h1>
          <div class="head-right">
            <span class="presence" id="presence-slot"></span>
            <span id="dash-updated" class="dash-updated"></span>
            <button class="btn" id="refresh">Refresh</button>
          </div>
        </div>
        <p class="sub" id="sub"></p>
        <div id="view"></div>
      </main>
    </div>`;
  wireSidebar(null);
  const toDash = () => { location.hash = ''; };
  const btn = document.getElementById('refresh');
  let data = null;
  // The open work due in the range (from the estimated detail) and the project's capacity
  // (from the logged summary row, with any override); due stays null if that read fails.
  let due = null, cap = null;

  function showChart() {
    setCrumbs([{label:'Dashboard', fn:toDash}, {label:data.name}]);
    document.getElementById('view').innerHTML =
      (data.labels.length ? '<div class="chart-box"><canvas id="chart"></canvas></div>'
                          : noteBox(`No hours logged in ${rangeLabel(data.start, data.end)}.`)) +
      (due ? dueSection(due, data.total_hours, cap) : '');
    if (!data.labels.length) return;
    destroyCharts();
    chart = new Chart(document.getElementById('chart'), {
      type:'bar',
      // Per-bar colors, not one flat green: each person keeps the hue they carry on every
      // other per-person chart (and in the Graph Colors tab).
      data:{ labels:data.labels, datasets:[
        { label:'Hours logged', data:data.hours,
          backgroundColor:data.labels.map(personColor), borderColor:data.labels.map(personColor),
          borderWidth:1 } ] },
      options:{ responsive:true, maintainAspectRatio:false,
        onClick:(evt, els) => { if (els.length) showEntries(data.labels[els[0].index]); },
        onHover:(evt, els) => { evt.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
        plugins:{ legend:{display:false}, tooltip:{ callbacks:{
          label: ctx => `Logged: ${h2(ctx.parsed.y)} h`,
          afterLabel: ctx => plural(data.counts[ctx.dataIndex], 'entry', 'entries') } } },
        scales:{ x:{ title:{display:true,text:'Logged by'}, ticks:{ callback:(v,i) => [data.labels[i], h2(data.hours[i]) + ' h'] } },
                 y:{ beginAtZero:true, title:{display:true,text:'Hours logged'}, ticks:{ callback:v => h2(v) } } } }
    });
  }

  function showEntries(person) {
    destroyCharts();
    const ml = rangeLabel(data.start, data.end);
    setCrumbs([{label:'Dashboard', fn:toDash}, {label:data.name, fn:showChart}, {label:person}]);
    const rows_ = data.entries.filter(e => e.by === person);
    const total = rows_.reduce((a, e) => a + e.hours, 0);
    let rows = '';
    rows_.forEach(e => {
      rows += `<tr><td>${esc(e.date)}</td><td>${taskLink(e.tgid, e.task)}</td>` +
        `<td class="hours">${h2(e.hours)} h</td></tr>`;
    });
    if (!rows_.length) rows = '<tr><td colspan="3" class="muted">No entries.</td></tr>';
    document.getElementById('view').innerHTML =
      `<div class="drill-head">
         <button class="btn back" id="tochart">← Back to chart</button>
         <h2>${esc(person)}</h2>
       </div>
       <p class="drill-total">${plural(rows_.length, 'entry', 'entries')} · ${h2(total)} h logged in ${ml}</p>
       <table class="tasks">
         <thead><tr><th>Date</th><th>Task</th><th class="hours">Hours</th></tr></thead>
         <tbody>${rows}</tbody>
       </table>`;
    document.getElementById('tochart').onclick = showChart;
  }

  async function load(refresh) {
    btn.disabled = true; btn.textContent = refresh ? 'Refreshing…' : 'Refresh';
    try {
      const q = `?start=${dateStart}&end=${dateEnd}`;
      data = await (await fetch('/api/logged/' + gid + q + (refresh ? '&refresh=1' : ''))).json();
      // Both read the caches the load above just filled — no extra Asana calls.
      try {
        const [det, rows] = await Promise.all([
          fetch('/api/project/' + gid).then(r => r.json()),
          fetch('/api/logged' + q).then(r => r.json())]);
        const row = (rows || []).find(w => w.gid === gid);
        cap = row && row.cap != null ? capOverride('p:' + gid, row.cap) : null;
        due = det && det.tasks ? dueTaskRows(det, dateStart, dateEnd) : null;
      } catch (e) { due = null; }
      document.getElementById('page-title').textContent = data.name;
      document.getElementById('sub').textContent =
        `Hours logged ${rangeLabel(data.start, data.end)} per person · ${plural(data.nentries, 'time entry', 'time entries')} · ${h2(data.total_hours)} h total`;
      document.getElementById('dash-updated').textContent = fmtUpdated(data.updated);
      showChart();
    } catch (e) { document.getElementById('view').innerHTML = fmtErr(e); }
    finally { btn.disabled = false; btn.textContent = 'Refresh'; }
  }
  btn.onclick = () => load(true);
  load(false);
}

// A combined budget bucket (e.g. CMD) on its own page: every member project in one chart
// against the shared monthly cap, so a PM can see which member is eating the bucket.
// Reads the range the dashboard was left on (no picker here, same as the other detail pages).
async function renderGroupDetail(name) {
  app.innerHTML = `
    <div class="layout">
      ${sidebarHtml()}
      <main class="content">
        <div id="crumbs" class="crumbs">${LOADING}</div>
        <div class="head">
          <h1 id="page-title"></h1>
          <div class="head-right">
            <span class="presence" id="presence-slot"></span>
            <span id="dash-updated" class="dash-updated"></span>
            <button class="btn" id="refresh">Refresh</button>
          </div>
        </div>
        <p class="sub" id="sub"></p>
        <div id="view">${note(LOADING)}</div>
      </main>
    </div>`;
  wireSidebar(null);
  const toDash = () => { location.hash = ''; };
  const btn = document.getElementById('refresh');

  function show(g) {
    const view = document.getElementById('view');
    setCrumbs([{label:'Dashboard', fn:toDash}, {label:g.name}]);
    const used = Number(g.hours || 0), cap = Number(g.cap || 0), left = r2(cap - used);
    const members = [...g.members].sort((a, b) => (b.hours || 0) - (a.hours || 0));
    view.innerHTML = summaryBar([
      { n: h2(cap) + ' h', l: 'Capacity h/mo' },
      { n: h2(used) + ' h', l: 'Hours used' },
      { n: h2(left) + ' h', l: left < 0 ? 'Over budget' : 'Remaining', neg: left < 0 },
      { n: (cap ? (used / cap * 100).toFixed(0) : '0') + '%', l: 'Budget used' },
      { n: members.length, l: members.length === 1 ? 'Project' : 'Projects' },
    ]) + `<div class="cap-wide">${capBar(used, cap)}</div>`;
    // Open work due in the range across the member projects (carve-outs aside: they're only
    // some of a board's tasks), drawn after the chart and the member table.
    const dueHtml = dueRows ? dueSection(dueRows, used, cap, { project: true }) : '';
    if (!members.some(m => (m.hours || 0) > 0)) {
      view.insertAdjacentHTML('beforeend',
        noteBox(`No hours logged against ${g.name} in ${rangeLabel(dateStart, dateEnd)}.`) + dueHtml);
      return;
    }
    view.insertAdjacentHTML('beforeend', '<div class="chart-box"><canvas id="chart"></canvas></div>');
    const labels = members.map(m => m.name), hours = members.map(m => r2(m.hours || 0));
    destroyCharts();
    chart = new Chart(document.getElementById('chart'), {
      type:'bar',
      // Each bar keeps the project's own stable color, so a member reads the same here as in
      // the Team Capacity donuts.
      data:{ labels, datasets:[{ label:'Hours logged', data:hours,
        backgroundColor:labels.map(projectColor), borderColor:labels.map(projectColor),
        borderWidth:1, _m:members }] },
      options:{ responsive:true, maintainAspectRatio:false,
        onClick:(evt, els) => { if (els.length) location.hash = memberHref(members[els[0].index]); },
        onHover:(evt, els) => { evt.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
        plugins:{ legend:{display:false},
          tooltip:{ callbacks:{
            label: ctx => `Logged: ${h2(ctx.parsed.y)} h`,
            afterLabel: ctx => { const m = ctx.dataset._m[ctx.dataIndex];
              return `${plural(m.nentries || 0, 'time entry', 'time entries')} · ` +
                `${used ? (m.hours / used * 100).toFixed(0) : '0'}% of the bucket`; } } } },
        scales:{ x:{ title:{display:true,text:'Project'},
                     ticks:{ callback:(v,i) => [labels[i], h2(hours[i]) + ' h'] } },
                 y:{ beginAtZero:true, title:{display:true,text:'Hours logged'},
                     ticks:{ callback:v => h2(v) } } } }
    });
    const rows = members.map(m =>
      `<tr class="parent" data-href="${memberHref(m)}"><td>${esc(m.name)}</td>` +
      `<td class="hours">${h2(m.hours)} h</td>` +
      `<td class="hours">${used ? (m.hours / used * 100).toFixed(0) : '0'}%</td>` +
      `<td class="hours">${cap ? (m.hours / cap * 100).toFixed(0) : '0'}%</td>` +
      `<td class="hours">${m.nentries || 0}</td></tr>`).join('');
    view.insertAdjacentHTML('beforeend',
      `<h2 class="section-h">Member projects</h2>
       <table class="tasks">
         <thead><tr><th>Project</th><th class="hours">Hours logged</th>
           <th class="hours">Share of bucket</th><th class="hours">Of capacity</th>
           <th class="hours">Entries</th></tr></thead>
         <tbody>${rows}</tbody>
       </table>` + dueHtml);
    view.querySelectorAll('tr.parent[data-href]').forEach(r =>
      r.onclick = () => { location.hash = r.dataset.href; });
    showTime(used);
  }

  // Every hour used in the bucket: who logged it, then each time entry (newest first) with the
  // member project it counted against.
  function showTime(used) {
    if (!entries.length) return;
    const view = document.getElementById('view');
    const byPerson = {}, counts = {};
    entries.forEach(e => { byPerson[e.by] = (byPerson[e.by] || 0) + e.hours; counts[e.by] = (counts[e.by] || 0) + 1; });
    const people = Object.keys(byPerson).sort((a, b) => byPerson[b] - byPerson[a]);
    view.insertAdjacentHTML('beforeend',
      `<h2 class="section-h">By person</h2>
       <table class="tasks">
         <thead><tr><th>Logged by</th><th class="hours">Hours logged</th>
           <th class="hours">Share of bucket</th><th class="hours">Entries</th></tr></thead>
         <tbody>${people.map(p =>
           `<tr class="parent"><td>${esc(p)}</td><td class="hours">${h2(byPerson[p])} h</td>` +
           `<td class="hours">${used ? (byPerson[p] / used * 100).toFixed(0) : '0'}%</td>` +
           `<td class="hours">${counts[p]}</td></tr>`).join('')}</tbody>
       </table>
       <h2 class="section-h">Time entries</h2>
       <table class="tasks">
         <thead><tr><th>Date</th><th>Logged by</th><th>Task</th><th>Project</th><th class="hours">Hours</th></tr></thead>
         <tbody>${entries.map(e =>
           `<tr class="parent"><td class="nowrap">${esc(e.date)}</td><td>${esc(e.by)}</td>` +
           `<td>${taskLink(e.tgid, e.task)}</td><td>${esc(e.project)}</td>` +
           `<td class="hours">${h2(e.hours)} h</td></tr>`).join('')}</tbody>
       </table>`);
  }
  const memberHref = m => m.carve ? '#/carve/' + encodeURIComponent(m.carve) : '#/logged/' + m.gid;
  let dueRows = null, entries = [];

  async function load(refresh) {
    btn.disabled = true; btn.textContent = refresh ? 'Refreshing…' : 'Refresh';
    try {
      const q = `?start=${dateStart}&end=${dateEnd}` + (refresh ? '&refresh=1' : '');
      const [groups, logged] = await Promise.all([
        fetch('/api/groups').then(r => r.json()),
        fetch('/api/logged' + q).then(r => r.json()),
      ]);
      const cfg = (groups || []).find(g => g.name === name);
      // Carve-outs read the trees /api/logged just loaded, so they come after it (no extra calls).
      const carves = cfg && (cfg.carves || []).length
        ? await fetch('/api/carveouts' + q).then(r => r.json()) : [];
      if (!cfg) {
        setCrumbs([{label:'Dashboard', fn:toDash}, {label:name}]);
        document.getElementById('page-title').textContent = name;
        document.getElementById('view').innerHTML = note('No budget group named ' + name + '.');
        return;
      }
      const g = buildGroupSummary(Object.assign({}, cfg, { cap: capOverride('grp:' + cfg.name, cfg.cap) }),
                                  logged, carves);
      // Member projects' estimated details (server-cached — no Asana calls) → the due list.
      try {
        const dets = await Promise.all(g.members.filter(m => m.gid)
          .map(m => fetch('/api/project/' + m.gid).then(r => r.json())));
        dueRows = dets.filter(d => d && d.tasks).flatMap(d => dueTaskRows(d, dateStart, dateEnd))
          .sort((a, b) => a.due.localeCompare(b.due) || a.name.localeCompare(b.name));
      } catch (e) { dueRows = null; }
      // Every time entry behind the bucket's hours: member projects' details (server-cached by
      // /api/logged — no Asana calls) plus the carve-outs' own entries (only their tasks).
      try {
        const dq = `?start=${dateStart}&end=${dateEnd}`;
        const lds = await Promise.all(g.members.filter(m => m.gid)
          .map(m => fetch('/api/logged/' + m.gid + dq).then(r => r.json())));
        entries = lds.filter(d => d && d.entries).flatMap(d =>
          d.entries.map(e => Object.assign({}, e, { project: d.name })));
        (cfg.carves || []).forEach(n => {
          const w = (carves || []).find(c => c.name === n);
          if (w) (w.entries || []).forEach(e => entries.push(Object.assign({}, e, { project: `${w.name} · ${w.source_name}` })));
        });
        entries.sort((a, b) => b.date.localeCompare(a.date) || a.by.localeCompare(b.by));
      } catch (e) { entries = []; }
      document.getElementById('page-title').textContent = g.name;
      document.getElementById('sub').textContent =
        `Combined monthly bucket · ${plural(g.members.length, 'member')} · ` +
        `hours logged ${rangeLabel(dateStart, dateEnd)}`;
      document.getElementById('dash-updated').textContent = fmtUpdated(g.updated);
      show(g);
    } catch (e) { document.getElementById('view').innerHTML = fmtErr(e); }
    finally { btn.disabled = false; btn.textContent = 'Refresh'; }
  }
  btn.onclick = () => load(true);
  load(false);
}

// A CARVE_OUTS budget (e.g. Update Tuesday) on its own page: only the source-board tasks it
// matches, with their estimates (the capacity) and the hours logged to them in the range the
// dashboard was left on. Same skeleton as the group page; no picker here either.
// Whether a carve-out's capacity is its estimates due in the range: configured "capacity": "due",
// or in the Estimate section (its configured kind, or a shared section move from plan.kinds).
function carveDueMode(w) {
  const id = 'carve:' + w.name;
  const kind = plan.status === 'in' && id in plan.kinds ? plan.kinds[id] : w.kind;
  return w.capacity_mode === 'due' || kind === 'Estimate';
}

async function renderCarveDetail(name) {
  app.innerHTML = `
    <div class="layout">
      ${sidebarHtml()}
      <main class="content">
        <div id="crumbs" class="crumbs">${LOADING}</div>
        <div class="head">
          <h1 id="page-title"></h1>
          <div class="head-right">
            <span class="presence" id="presence-slot"></span>
            <span id="dash-updated" class="dash-updated"></span>
            <button class="btn" id="refresh">Refresh</button>
          </div>
        </div>
        <p class="sub" id="sub"></p>
        <div id="view">${note(LOADING)}</div>
      </main>
    </div>`;
  wireSidebar(null);
  const toDash = () => { location.hash = ''; };
  const btn = document.getElementById('refresh');

  function show(w) {
    const view = document.getElementById('view');
    setCrumbs([{label:'Dashboard', fn:toDash}, {label:w.name}]);
    if (carveDueMode(w)) return showDue(w);
    const used = Number(w.hours || 0), cap = Number(w.cap || 0), left = r2(cap - used);
    view.innerHTML = summaryBar([
      // Capacity = the tasks' estimates (or a fixed lifetime budget) less what was logged before the range.
      ...(w.budget != null ? [{ n: h2(w.budget) + ' h', l: 'Total budget' }] : []),
      { n: h2(w.estimated ?? cap) + ' h', l: 'Estimated hours' },
      ...(w.prior > 0 ? [{ n: h2(w.prior) + ' h', l: 'Logged before ' + fmtDate(dateStart) }] : []),
      { n: h2(cap) + ' h', l: 'Capacity' },
      { n: h2(used) + ' h', l: 'Hours used' },
      { n: h2(left) + ' h', l: left < 0 ? 'Over budget' : 'Remaining', neg: left < 0 },
      { n: (cap ? (used / cap * 100).toFixed(0) : '0') + '%', l: 'Budget used' },
      { n: w.ntasks, l: w.ntasks === 1 ? 'Open task' : 'Open tasks' },
      { n: w.nentries, l: w.nentries === 1 ? 'Time entry' : 'Time entries' },
    ]) + `<div class="cap-wide">${capBar(used, cap)}</div>`;
    const tasks = w.tasks || [], people = w.people || [];
    const taskRows = tasks.map(t =>
      `<tr class="parent"><td>${taskLink(t.gid, t.name)}</td>` +
      `<td>${t.done ? '<span class="badge done">Completed</span>'
                    : t.section ? `<span class="badge">${esc(t.section)}</span>`
                                : `<span class="badge none">${NO_STATUS}</span>`}</td>` +
      `<td>${esc(t.assignee)}</td>` +
      `<td class="hours">${t.estimated ? h2(t.estimated) + ' h' : '—'}</td>` +
      `<td class="hours">${t.logged ? h2(t.logged) + ' h' : '—'}</td></tr>`).join('')
      || '<tr><td colspan="5" class="muted">No matching tasks are open or had time logged in this range.</td></tr>';
    view.insertAdjacentHTML('beforeend',
      `<h2 class="section-h">Tasks</h2>
       <table class="tasks">
         <thead><tr><th>Task</th><th>Status</th><th>Assignee</th>
           <th class="hours">Est.</th><th class="hours">Logged</th></tr></thead>
         <tbody>${taskRows}
           <tr class="parent"><td colspan="3">All tasks</td><td class="hours">${h2(w.estimated ?? cap)} h</td>
             <td class="hours">${h2(used)} h</td></tr></tbody>
       </table>`);
    if (people.length) {
      view.insertAdjacentHTML('beforeend',
        `<h2 class="section-h">Hours logged by person</h2>
         <table class="tasks">
           <thead><tr><th>Logged by</th><th class="hours">Hours logged</th><th class="hours">Share</th></tr></thead>
           <tbody>${people.map(p =>
             `<tr class="parent"><td>${esc(p.name)}</td><td class="hours">${h2(p.hours)} h</td>` +
             `<td class="hours">${used ? (p.hours / used * 100).toFixed(0) : '0'}%</td></tr>`).join('')}</tbody>
         </table>`);
    }
    showEntries(w);
  }

  // Due-date capacity (an Estimate-section card): capacity = the estimates of every task and
  // subtask due in the range, finished or not. The table lists them all by due date and says
  // which ones count, and why the rest don't.
  function showDue(w) {
    const view = document.getElementById('view');
    const rows = w.due_rows || [];
    const used = Number(w.hours || 0), cap = Number(w.due_est || 0), left = r2(cap - used);
    const counted = rows.filter(r => r.counted);
    view.innerHTML = summaryBar([
      { n: h2(cap) + ' h', l: 'Capacity · est. due in range' },
      { n: h2(used) + ' h', l: 'Hours used' },
      { n: h2(left) + ' h', l: left < 0 ? 'Over budget' : 'Remaining', neg: left < 0 },
      { n: (cap ? (used / cap * 100).toFixed(0) : '0') + '%', l: 'Budget used' },
      { n: counted.length, l: counted.length === 1 ? 'Task counted' : 'Tasks counted' },
      { n: h2(r2(counted.reduce((a, r) => a + r.logged, 0))) + ' h', l: 'Logged to counted tasks' },
      { n: w.nentries, l: w.nentries === 1 ? 'Time entry' : 'Time entries' },
    ]) + `<div class="cap-wide">${capBar(used, cap)}</div>`;
    const why = r => r.counted ? '<span class="badge cnt">Counted</span>'
      : `<span class="badge none">${!r.due ? 'No due date' : r.due < dateStart ? 'Due before range'
          : r.due > dateEnd ? 'Due after range' : 'No estimate'}</span>`;
    // Completed work is listed only when it counts or had time logged in the range — finished
    // tasks from earlier months would only bury this month's.
    const shown = rows.filter(r => !r.done || r.counted || r.logged > 0);
    // Counted first, then by due date (undated last), so the capacity's tasks lead the table.
    const sorted = shown.slice().sort((a, b) => (b.counted - a.counted)
      || (a.due ? 0 : 1) - (b.due ? 0 : 1) || a.due.localeCompare(b.due)
      || (a.parent || a.name).localeCompare(b.parent || b.name) || a.name.localeCompare(b.name));
    const body = sorted.map(r =>
      `<tr class="parent${r.counted ? '' : ' row-dim'}">` +
      `<td>${r.parent ? `<span class="muted">${esc(r.parent)} › </span>` : ''}${taskLink(r.gid, r.name)}</td>` +
      `<td class="nowrap">${r.due ? esc(fmtDate(r.due)) + (r.inherited ? ' <span class="muted">(parent)</span>' : '') : '—'}</td>` +
      `<td>${r.done ? '<span class="badge done">Completed</span>'
                    : r.status ? `<span class="badge">${esc(r.status)}</span>` : `<span class="badge none">${NO_STATUS}</span>`}</td>` +
      `<td class="hours">${r.est ? h2(r.est) + ' h' : '—'}</td>` +
      `<td class="hours">${r.logged ? h2(r.logged) + ' h' : '—'}</td>` +
      `<td>${why(r)}</td></tr>`).join('')
      || '<tr><td colspan="6" class="muted">No open tasks, and nothing logged in this range.</td></tr>';
    view.insertAdjacentHTML('beforeend',
      `<h2 class="section-h">Tasks by due date</h2>
       <table class="tasks">
         <thead><tr><th>Task</th><th>Due</th><th>Status</th>
           <th class="hours">Est.</th><th class="hours">Logged</th><th>Capacity</th></tr></thead>
         <tbody>${body}
           <tr class="parent"><td colspan="3">Counted toward capacity</td>
             <td class="hours">${h2(cap)} h</td>
             <td class="hours">${h2(r2(counted.reduce((a, r) => a + r.logged, 0)))} h</td><td></td></tr>
           <tr class="parent"><td colspan="3">All listed tasks</td>
             <td class="hours">${h2(r2(shown.reduce((a, r) => a + r.est, 0)))} h</td>
             <td class="hours">${h2(used)} h</td><td></td></tr></tbody>
       </table>`);
    const people = w.people || [];
    if (people.length) {
      view.insertAdjacentHTML('beforeend',
        `<h2 class="section-h">Hours logged by person</h2>
         <table class="tasks">
           <thead><tr><th>Logged by</th><th class="hours">Hours logged</th><th class="hours">Share</th></tr></thead>
           <tbody>${people.map(p =>
             `<tr class="parent"><td>${esc(p.name)}</td><td class="hours">${h2(p.hours)} h</td>` +
             `<td class="hours">${used ? (p.hours / used * 100).toFixed(0) : '0'}%</td></tr>`).join('')}</tbody>
         </table>`);
    }
    showEntries(w);
  }

  function showEntries(w) {
    const view = document.getElementById('view');
    // Every time entry in the range, newest first, with the note the person typed when they
    // logged it. Asana only hands notes out one entry at a time, so they fill in after the table.
    const entries = w.entries || [];
    if (!entries.length) return;
    view.insertAdjacentHTML('beforeend',
      `<h2 class="section-h">Time entries</h2>
       <table class="tasks" id="carve-entries">
         <thead><tr><th>Date</th><th>Logged by</th><th>Task</th><th class="hours">Hours</th><th>Note</th></tr></thead>
         <tbody>${entries.map(e =>
           `<tr class="parent"><td class="nowrap">${esc(e.date)}</td><td>${esc(e.by)}</td><td>${taskLink(e.tgid, e.task)}</td>` +
           `<td class="hours">${h2(e.hours)} h</td>` +
           `<td class="entry-note" data-gid="${esc(e.gid || '')}">${LOADING}</td></tr>`).join('')}</tbody>
       </table>`);
    loadNotes(entries.map(e => e.gid).filter(Boolean));
  }

  async function loadNotes(gids) {
    let notes = {};
    try {
      notes = await fetch('/api/notes?gids=' + gids.join(',') + (notesRefresh ? '&refresh=1' : ''))
        .then(r => r.json());
    } catch (e) { notes = {}; }
    notesRefresh = false;
    document.querySelectorAll('#carve-entries td.entry-note').forEach(td => {
      const n = notes[td.dataset.gid];
      td.innerHTML = n ? esc(n) : `<span class="badge none">${n === '' ? 'No note' : 'Unavailable'}</span>`;
    });
  }
  let notesRefresh = false;

  async function load(refresh) {
    btn.disabled = true; btn.textContent = refresh ? 'Refreshing…' : 'Refresh';
    try {
      const q = `?start=${dateStart}&end=${dateEnd}` + (refresh ? '&refresh=1' : '');
      // Carve-outs read the trees /api/logged loads, so make sure that has run first (cached
      // on normal navigation, so this costs nothing when arriving from the dashboard).
      await fetch('/api/logged' + q).then(r => r.json());
      const all = await fetch('/api/carveouts' + q).then(r => r.json());
      const w = (Array.isArray(all) ? all : []).find(x => x.name === name);
      if (!w) {
        setCrumbs([{label:'Dashboard', fn:toDash}, {label:name}]);
        document.getElementById('page-title').textContent = name;
        document.getElementById('view').innerHTML = note('No carve-out named ' + name + '.');
        return;
      }
      document.getElementById('page-title').textContent = w.name;
      document.getElementById('sub').textContent =
        (w.match ? `Tasks on ${w.source_name} containing “${w.match}”` : `All tasks on ${w.source_name}`) +
        (carveDueMode(w) ? ` · capacity = estimates of tasks due in the range, `
                         : ` · estimates of tasks open or worked on in the range, less time logged before it, `) +
        `against hours logged ${rangeLabel(dateStart, dateEnd)}`;
      document.getElementById('dash-updated').textContent = fmtUpdated(w.updated);
      notesRefresh = refresh;
      show(w);
    } catch (e) { document.getElementById('view').innerHTML = fmtErr(e); }
    finally { btn.disabled = false; btn.textContent = 'Refresh'; }
  }
  btn.onclick = () => load(true);
  load(false);
}

function route() {
  const r = routeTo();
  presenceUpdate();   // the new page's header exists by now (each render paints it first)
  return r;
}
function routeTo() {
  destroyCharts();
  // A reload on a detail page is just that page's load; don't save the full refresh for later.
  if (/^#\/(logged|p|grp|carve)\//.test(location.hash)) pageReloaded = false;
  let m = location.hash.match(/^#\/logged\/(\d+)/);
  if (m) return renderLoggedDetail(m[1]);
  m = location.hash.match(/^#\/p\/(\d+)/);
  if (m) return renderDetail(m[1]);
  m = location.hash.match(/^#\/grp\/(.+)$/);
  if (m) return renderGroupDetail(decodeURIComponent(m[1]));
  m = location.hash.match(/^#\/carve\/(.+)$/);
  if (m) return renderCarveDetail(decodeURIComponent(m[1]));
  renderDashboard();
}
window.addEventListener('hashchange', () => { if (window.__authed) route(); });
bootAuth();
</script>
</body>
</html>
"""


# The shared UI script references a few constants that the static build (build_static.py)
# injects via its PREPEND. When serving the page ourselves we inject the same values here,
# in a <script> that runs before the UI script, so identifiers like TEAM_MEMBERS are defined.
def render_page():
    boot = ("<script>\nconst TEAM_MEMBERS = %s;\nconst PROJECT_ROSTER = %s;\n"
            "const ARCHIVED_GIDS = %s;\nconst FIREBASE_CONFIG = %s;\nconst PLANNING_DOMAINS = %s;\n"
            "const TEAM_CAPACITY_EXCLUDE = %s;\n</script>\n"
            % (json.dumps(TEAM_MEMBERS), json.dumps([p["name"] for p in PROJECTS]),
               json.dumps(sorted(ARCHIVED_GIDS)), json.dumps(FIREBASE_CONFIG),
               json.dumps(PLANNING_DOMAINS), json.dumps(sorted(TEAM_CAPACITY_EXCLUDE))))
    return PAGE.replace('<div class="wrap" id="app"></div>\n<script>',
                        '<div class="wrap" id="app"></div>\n' + boot + '<script>', 1)


PAGE_HTML = render_page()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._t0, self._c0 = time.time(), req_snapshot()
        parts = self.path.split("?")
        path = parts[0]
        query = urllib.parse.parse_qs(parts[1] if len(parts) > 1 else "")
        refresh = query.get("refresh", [""])[0] == "1"
        start = query.get("start", [DEFAULT_START])[0]
        end = query.get("end", [DEFAULT_END])[0]
        if start > end:                      # tolerate inverted ranges
            start, end = end, start
        try:
            if path == "/api/projects":
                return self._json(200, get_summaries(refresh=refresh))
            if path == "/api/logged":
                return self._json(200, get_logged_summaries(refresh=refresh, start=start, end=end))
            if path == "/api/assignees":
                return self._json(200, get_assignee_load(refresh=refresh))
            if path == "/api/groups":
                return self._json(200, GROUPS)
            if path == "/api/carveouts":
                return self._json(200, get_carve_outs(refresh=refresh, start=start, end=end))
            if path == "/api/notes":
                gids = query.get("gids", [""])[0].split(",")
                return self._json(200, get_entry_notes(gids, refresh=refresh))
            if path == "/api/me":
                return self._json(200, get_me(refresh=refresh))
            if path.startswith("/api/logged/"):
                gid = path.rsplit("/", 1)[-1]
                return self._json(200, get_logged_detail(gid, refresh=refresh, start=start, end=end))
            if path.startswith("/api/project/"):
                gid = path.rsplit("/", 1)[-1]
                return self._json(200, get_detail(gid, refresh=refresh))
            if path == "/" or path.startswith("/index"):
                return self._send(200, "text/html; charset=utf-8", PAGE_HTML.encode())
            self._send(404, "text/plain", b"Not found")
        except urllib.error.HTTPError as e:
            self._json(502, {"error": f"Asana {e.code}"})

    def do_POST(self):
        self._t0, self._c0 = time.time(), req_snapshot()
        path = self.path.split("?")[0]
        # Only this page may hand the server a token: refuse cross-site posts to localhost.
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).hostname not in ("localhost", "127.0.0.1"):
            return self._json(403, {"error": "Cross-site request refused"})
        if path != "/api/token":
            return self._send(404, "text/plain", b"Not found")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            tok = (json.loads(self.rfile.read(n) or b"{}").get("token") or "").strip()
        except (ValueError, AttributeError):
            return self._json(400, {"error": "Bad request"})
        if not tok:
            return self._json(400, {"error": "No token given"})
        try:
            me = _api_call("GET", "/users/me?opt_fields=name,email", None, token=tok).get("data") or {}
        except urllib.error.HTTPError as e:
            return self._json(401 if e.code == 401 else 502,
                              {"error": "Invalid token" if e.code == 401 else f"Asana {e.code}"})
        set_token(tok)
        return self._json(200, {"name": me.get("name"), "email": me.get("email")})

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        # What this route actually cost, by request kind — so a slow load can be read off the
        # console instead of guessed at ("/api/logged  48 Asana calls (batch 40, tasks 8)").
        after = req_snapshot()
        spent = {k: v - self._c0.get(k, 0) for k, v in after.items() if v - self._c0.get(k, 0)}
        total = sum(spent.values())
        detail = ", ".join(f"{k} {n}" for k, n in sorted(spent.items(), key=lambda x: -x[1]))
        print(f"{self.path.split('?')[0]:<22} {total:>4} Asana calls"
              f"  {time.time() - self._t0:5.1f}s  {len(body) / 1024:6.0f} KB"
              + (f"  ({detail})" if detail else ""))
        self._send(code, "application/json", body)

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass  # quiet


def main():
    url = f"http://localhost:{PORT}"
    warm = load_entry_cache()
    print(f"Asana dashboard running at {url}  (Ctrl+C to stop)")
    if warm:
        print(f"Time-entry cache warm for {warm} tasks — only tasks whose tracked time changed "
              f"will be re-read. Click Refresh to force a full re-read.")
    webbrowser.open(url)
    ThreadingHTTPServer(("localhost", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
