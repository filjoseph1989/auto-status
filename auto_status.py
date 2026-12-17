#!/usr/bin/env python3
"""auto-status: watch my Jira tickets and my own GitHub PRs, and notify when something changes.

Read-only: it never writes to Jira or GitHub, and it doesn't run Claude.

    auto_status.py            one cycle (what launchd runs): fetch, compare with state.json, notify
    auto_status.py status     print my tickets and PRs now (live; falls back to state.json if offline)
    auto_status.py status --local   print from state.json only, no network
"""

from __future__ import annotations

import base64
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path(__file__).resolve().parent
STATE_FILE = HOME / "state.json"
CONFIG: dict = {}
JIRA_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b", re.IGNORECASE)
FAILED_CHECKS = {"FAILURE", "ERROR"}


# ---------- basics ----------

def log(msg: str) -> None:
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    (HOME / "logs").mkdir(exist_ok=True)
    with open(HOME / "logs" / f"{dt.date.today()}.log", "a") as fh:
        fh.write(line + "\n")


def notify(title: str, message: str, *, url: str | None = None, group: str | None = None) -> None:
    """macOS notification. With terminal-notifier, clicking it opens `url`, and a newer alert
    for the same `group` replaces the older one."""
    log(f"NOTIFY {title}: {message}")
    full_title = "Work status: " + title
    notifier = shutil.which("terminal-notifier") or "/opt/homebrew/bin/terminal-notifier"
    if Path(notifier).exists():
        args = [notifier, "-title", full_title, "-message", message]
        if url:
            args += ["-open", url]
        if group:
            args += ["-group", f"auto-status:{group}"]
        if subprocess.run(args, capture_output=True).returncode == 0:
            return
    script = f"display notification {json.dumps(message)} with title {json.dumps(full_title)}"
    subprocess.run(["osascript", "-e", script], capture_output=True)


def run(args: list[str], *, timeout: int = 120) -> str:
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])}… exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def load_config() -> None:
    CONFIG.clear()
    CONFIG.update(tomllib.loads((HOME / "config.toml").read_text()))
    if not CONFIG.get("jira_login"):
        cfg = Path.home() / ".config" / ".jira" / ".config.yml"
        if cfg.exists():
            for line in cfg.read_text().splitlines():
                if line.startswith("login:"):
                    CONFIG["jira_login"] = line.split(":", 1)[1].strip()


def ago(iso: str | None) -> str:
    if not iso:
        return "-"
    try:
        then = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    secs = (dt.datetime.now(dt.timezone.utc) - then).total_seconds()
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} ago"
    return "just now"


def short(text: str, n: int = 90) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


# ---------- Jira ----------

def jira(method: str, path: str, body: dict | None = None):
    token = os.environ.get("JIRA_API_TOKEN")
    if not token:
        raise RuntimeError("JIRA_API_TOKEN is not set (put it in ~/.auto-status/env)")
    if not CONFIG.get("jira_login"):
        raise RuntimeError("no Jira login: set jira_login in config.toml or log in with the jira CLI")
    auth = base64.b64encode(f"{CONFIG['jira_login']}:{token}".encode()).decode()
    req = urllib.request.Request(
        CONFIG["jira_server"].rstrip("/") + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Basic {auth}", "Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Jira {method} {path.split('?')[0]} failed ({exc.code})") from None


def adf_text(node) -> str:
    """Plain text from an Atlassian Document Format body."""
    if isinstance(node, dict):
        if node.get("type") == "text":
            return node.get("text", "")
        if node.get("type") == "mention":
            return node.get("attrs", {}).get("text", "")
        return " ".join(adf_text(c) for c in node.get("content", []))
    if isinstance(node, list):
        return " ".join(adf_text(c) for c in node)
    return str(node or "")


def fetch_tickets(prev: dict) -> tuple[dict, str]:
    """{key: ticket} for the JQL, plus my Jira account id."""
    me = jira("GET", "/rest/api/3/myself")["accountId"]
    issues, token = [], None
    while True:
        body = {"jql": f"{CONFIG['jql']} ORDER BY updated DESC", "maxResults": 100,
                "fields": ["summary", "status", "assignee", "updated", "priority"]}
        if token:
            body["nextPageToken"] = token
        data = jira("POST", "/rest/api/3/search/jql", body)
        issues += data.get("issues", [])
        token = data.get("nextPageToken")
        if not token or data.get("isLast", True):
            break

    base = CONFIG["jira_server"].rstrip("/")
    tickets = {}
    for issue in issues:
        f, key = issue["fields"], issue["key"]
        old = prev.get(key) or {}
        ticket = {
            "summary": f.get("summary", ""),
            "status": (f.get("status") or {}).get("name", ""),
            "status_category": ((f.get("status") or {}).get("statusCategory") or {}).get("key", ""),
            "assignee_id": (f.get("assignee") or {}).get("accountId"),
            "priority": (f.get("priority") or {}).get("name", ""),
            "updated": f.get("updated"),
            "url": f"{base}/browse/{key}",
            "last_comment": old.get("last_comment"),
        }
        # The newest comment is only re-read when the ticket changed since last time.
        if ticket["updated"] != old.get("updated"):
            data = jira("GET", f"/rest/api/3/issue/{key}/comment?orderBy=-created&maxResults=1")
            comments = data.get("comments") or []
            if comments:
                c = comments[0]
                ticket["last_comment"] = {
                    "id": c["id"],
                    "author": (c.get("author") or {}).get("displayName", "someone"),
                    "author_id": (c.get("author") or {}).get("accountId"),
                    "created": c.get("created"),
                    "text": short(adf_text(c.get("body")), 140),
                }
        tickets[key] = ticket
    return tickets, me


def jira_events(prev: dict, cur: dict, me: str) -> list[tuple[str, str, str, str]]:
    """(title, message, url, group) for each change worth a notification."""
    events = []
    for key, t in cur.items():
        old = prev.get(key)
        label = f"{key} {short(t['summary'], 60)}"
        if old is None:
            if CONFIG.get("notify_jira_assignee", True) and t["status_category"] != "done":
                events.append(("Assigned to you", f"{label} ({t['status']})", t["url"], key))
            continue
        if CONFIG.get("notify_jira_status", True) and t["status"] != old["status"]:
            events.append(("Ticket moved", f"{label}: {old['status']} → {t['status']}", t["url"], key))
        c, oc = t.get("last_comment"), old.get("last_comment")
        if (CONFIG.get("notify_jira_comment", True) and c and c["id"] != (oc or {}).get("id")
                and c.get("author_id") != me):
            events.append((f"{c['author']} commented", f"{key}: {c['text']}", t["url"], key))

    for key, old in prev.items():
        if key in cur or not CONFIG.get("notify_jira_assignee", True):
            continue
        # Gone from the JQL: either taken off me, or Done for more than 3 days (no alert for that).
        try:
            f = jira("GET", f"/rest/api/3/issue/{key}?fields=assignee,status")["fields"]
        except RuntimeError:
            continue
        assignee = f.get("assignee") or {}
        if assignee.get("accountId") != me:
            who = assignee.get("displayName", "nobody")
            events.append(("Ticket taken off you", f"{key} {short(old['summary'], 60)} → {who}", old["url"], key))
    return events


# ---------- GitHub ----------

PR_FIELDS = """
  number title url state isDraft mergeable reviewDecision updatedAt headRefName
  repository { nameWithOwner }
  reviews(last: 30) { nodes { id state submittedAt url author { login } } }
  reviewThreads(first: 100) { nodes { isResolved } }
  commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
"""


def gh_setup() -> str:
    """Pin gh to github_account and return its login."""
    account = CONFIG.get("github_account")
    if account:
        os.environ["GH_TOKEN"] = run(["gh", "auth", "token", "-u", account]).strip()
    return run(["gh", "api", "user", "-q", ".login"]).strip()


def graphql(query: str, **variables) -> dict:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        args += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
    return json.loads(run(args))["data"]


def pr_record(node: dict, me: str) -> dict:
    commits = node["commits"]["nodes"]
    rollup = (commits[0]["commit"].get("statusCheckRollup") or {}) if commits else {}
    reviews = [r for r in node["reviews"]["nodes"] if (r.get("author") or {}).get("login") != me and r["state"] != "PENDING"]
    jira_key = JIRA_KEY_RE.search(f"{node['title']} {node['headRefName']}")
    return {
        "title": node["title"],
        "url": node["url"],
        "state": node["state"],
        "draft": node["isDraft"],
        "mergeable": node["mergeable"],
        "review_decision": node["reviewDecision"],
        "checks": rollup.get("state"),
        "unresolved": sum(1 for t in node["reviewThreads"]["nodes"] if not t["isResolved"]),
        "updated": node["updatedAt"],
        "jira": jira_key[1].upper() if jira_key else None,
        "reviews": [{"id": r["id"], "state": r["state"], "author": (r.get("author") or {}).get("login", "someone"),
                     "url": r["url"], "at": r["submittedAt"]} for r in reviews],
    }


def fetch_prs(me: str) -> dict:
    query = f"query {{ search(query: \"is:pr is:open archived:false author:{me}\", type: ISSUE, first: 100) {{ nodes {{ ... on PullRequest {{ {PR_FIELDS} }} }} }} }}"
    repos = set(CONFIG.get("repos") or [])
    prs = {}
    for node in graphql(query)["search"]["nodes"]:
        if not node:
            continue
        repo = node["repository"]["nameWithOwner"]
        if repos and repo not in repos:
            continue
        prs[f"{repo}#{node['number']}"] = pr_record(node, me)
    return prs


def fetch_pr(key: str, me: str) -> dict | None:
    repo, number = key.split("#")
    owner, name = repo.split("/")
    query = f"query($o: String!, $n: String!, $num: Int!) {{ repository(owner: $o, name: $n) {{ pullRequest(number: $num) {{ {PR_FIELDS} }} }} }}"
    try:
        node = graphql(query, o=owner, n=name, num=int(number))["repository"]["pullRequest"]
    except RuntimeError:
        return None
    return pr_record(node, me) if node else None


REVIEW_WORDS = {"APPROVED": "approved", "CHANGES_REQUESTED": "requested changes on",
                "COMMENTED": "commented on", "DISMISSED": "dismissed a review on"}


def pr_events(prev: dict, cur: dict, me: str) -> list[tuple[str, str, str, str]]:
    events = []
    for key, p in cur.items():
        old = prev.get(key)
        if old is None:
            continue  # a PR I just opened: nothing to tell me
        label = f"{key} {short(p['title'], 50)}"
        if CONFIG.get("notify_pr_review", True):
            seen = {r["id"] for r in old.get("reviews", [])}
            new = [r for r in p["reviews"] if r["id"] not in seen]
            # One alert per reviewer, newest state wins (thread replies arrive as COMMENTED reviews).
            latest: dict[str, dict] = {}
            for r in new:
                latest[r["author"]] = r
            for r in latest.values():
                verb = REVIEW_WORDS.get(r["state"], r["state"].lower())
                events.append((f"{r['author']} {verb} your PR", label, r["url"] or p["url"], key))
        if CONFIG.get("notify_pr_checks", True) and p["checks"] != old.get("checks"):
            if p["checks"] in FAILED_CHECKS:
                events.append(("Checks failing", label, p["url"] + "/checks", key))
            elif p["checks"] == "SUCCESS" and old.get("checks") in FAILED_CHECKS:
                events.append(("Checks green again", label, p["url"] + "/checks", key))
        if CONFIG.get("notify_pr_conflict", True) and p["mergeable"] == "CONFLICTING" and old.get("mergeable") != "CONFLICTING":
            events.append(("Merge conflict", label, p["url"], key))

    for key, old in prev.items():
        if key in cur or not CONFIG.get("notify_pr_closed", True):
            continue
        now = fetch_pr(key, me)
        if now is None:
            continue
        label = f"{key} {short(old['title'], 50)}"
        if now["state"] == "MERGED":
            events.append(("PR merged", label + (f" (ticket {now['jira']})" if now["jira"] else ""), now["url"], key))
        elif now["state"] == "CLOSED":
            events.append(("PR closed without merging", label, now["url"], key))
    return events


def pr_flags(p: dict) -> list[str]:
    flags = []
    if p["draft"]:
        flags.append("draft")
    decision = {"APPROVED": "approved", "CHANGES_REQUESTED": "CHANGES REQUESTED", "REVIEW_REQUIRED": "waiting for review"}
    if p["review_decision"]:
        flags.append(decision.get(p["review_decision"], p["review_decision"].lower()))
    checks = {"SUCCESS": "checks ok", "FAILURE": "CHECKS FAILING", "ERROR": "CHECKS ERROR", "PENDING": "checks running"}
    if p["checks"]:
        flags.append(checks.get(p["checks"], p["checks"].lower()))
    if p["mergeable"] == "CONFLICTING":
        flags.append("CONFLICT")
    if p["unresolved"]:
        flags.append(f"{p['unresolved']} open thread{'s' if p['unresolved'] > 1 else ''}")
    return flags


def pr_needs_me(p: dict) -> bool:
    return (p["review_decision"] == "CHANGES_REQUESTED" or p["checks"] in FAILED_CHECKS
            or p["mergeable"] == "CONFLICTING" or p["unresolved"] > 0)


# ---------- state ----------

def load_state() -> dict | None:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else None


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def report_error(state: dict, source: str, err: Exception) -> None:
    """Log every error; notify only when the error is new, so an outage gives one alert, not one per cycle."""
    msg = str(err)
    log(f"ERROR {source}: {msg}")
    errors = state.setdefault("errors", {})
    if errors.get(source) != msg:
        notify(f"{source} check failed", short(msg, 150), group=f"error:{source}")
    errors[source] = msg


def cleanup_logs() -> None:
    cutoff = dt.datetime.now().timestamp() - CONFIG.get("retention_days", 30) * 86400
    for f in (HOME / "logs").glob("*.log"):
        if f.name != "launchd.log" and f.stat().st_mtime < cutoff:
            f.unlink()


# ---------- commands ----------

def cycle() -> int:
    if (HOME / "PAUSE").exists():
        return 0
    lock = open(HOME / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another run is still going; skipping")
        return 0

    prev = load_state()
    first_run = prev is None
    state = prev or {"tickets": {}, "prs": {}, "errors": {}}
    events = []

    try:
        tickets, jira_me = fetch_tickets(state["tickets"])
        if not first_run:
            events += jira_events(state["tickets"], tickets, jira_me)
        state["tickets"] = tickets
        state["errors"].pop("Jira", None)
    except Exception as err:  # keep the old snapshot so nothing is lost or re-announced
        report_error(state, "Jira", err)

    try:
        gh_me = gh_setup()
        prs = fetch_prs(gh_me)
        if not first_run:
            events += pr_events(state["prs"], prs, gh_me)
        state["prs"] = prs
        state["errors"].pop("GitHub", None)
    except Exception as err:
        report_error(state, "GitHub", err)

    state["last_run"] = dt.datetime.now().isoformat(timespec="seconds")
    save_state(state)

    if first_run:
        notify("Watching", f"{len(state['tickets'])} Jira tickets and {len(state['prs'])} open PRs. Run work-status to see them.")
    for title, message, url, group in events:
        notify(title, message, url=url, group=group)
    log(f"cycle done: {len(state['tickets'])} tickets, {len(state['prs'])} PRs, {len(events)} alerts")
    cleanup_logs()
    return 0


def status(local: bool) -> int:
    state = load_state() or {"tickets": {}, "prs": {}}
    tickets, prs, note = state.get("tickets", {}), state.get("prs", {}), ""
    if local:
        note = f" (saved {state.get('last_run', 'never')})"
    else:
        try:
            tickets, _ = fetch_tickets(tickets)
        except Exception as err:
            note += f"  [Jira offline, saved data: {short(str(err), 60)}]"
        try:
            prs = fetch_prs(gh_setup())
        except Exception as err:
            note += f"  [GitHub offline, saved data: {short(str(err), 60)}]"

    paused = "  PAUSED" if (HOME / "PAUSE").exists() else ""
    print(f"auto-status{paused} · last cycle {state.get('last_run', 'never')}{note}\n")

    print(f"Jira tickets ({len(tickets)})")
    order = {"indeterminate": 0, "new": 1, "done": 2}
    for key, t in sorted(tickets.items(), key=lambda kv: (order.get(kv[1]["status_category"], 1), kv[0])):
        c = t.get("last_comment")
        comment = f"  💬 {c['author']} {ago(c['created'])}" if c else ""
        print(f"  {key:<12} {t['status'][:16]:<16} {short(t['summary'], 55):<55} {ago(t['updated'])}{comment}")
    if not tickets:
        print("  (none)")

    print(f"\nMy open PRs ({len(prs)})")
    for key, p in sorted(prs.items(), key=lambda kv: (not pr_needs_me(kv[1]), kv[0])):
        mark = "⚠️ " if pr_needs_me(p) else "  "
        ticket = f" [{p['jira']}]" if p.get("jira") else ""
        print(f"{mark}{key:<34} {short(p['title'], 45):<45}{ticket}")
        print(f"     {' · '.join(pr_flags(p)) or '-'} · updated {ago(p['updated'])}")
    if not prs:
        print("  (none)")
    return 0


def main(argv: list[str]) -> int:
    load_config()
    if argv[:1] == ["status"]:
        return status(local="--local" in argv)
    if argv:
        print(__doc__)
        return 2
    return cycle()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
