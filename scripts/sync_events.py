"""Sync upcoming events from _data/events.yml to ocgroups.dev and Meetup.

`_data/events.yml` is the single source of truth.

* OCG (ocgroups.dev) has no public API, but its organizer dashboard is plain
  form posts, so `ocg` creates and updates events there as a bot account.
* Meetup only offers an API on Pro, so `meetup-issues` opens one GitHub issue
  per event that needs creating or editing on Meetup. The `/sync-meetup`
  Claude Code skill fills in Meetup's form in the organizer's own browser and
  records the result with `meetup-done`.

`.github/event-sync-state.json` remembers what was last pushed to each
platform, so unchanged events are never re-sent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

EVENTS_FILE = Path("_data/events.yml")
STATE_FILE = Path(".github/event-sync-state.json")
SITE_URL = "https://cloudnativelinz.at"
TIMEZONE = "Europe/Vienna"
DEFAULT_START = "18:00"
DEFAULT_DURATION = timedelta(hours=3)

OCG_URL = "https://ocgroups.dev"
OCG_GROUP_PATH = "/cncf/group/cloud-native-linz"
OCG_GROUP_ID = "ee51bb85-ad5a-551a-ae67-77e6b165d9a0"
OCG_CATEGORY = "Meetup"
OCG_SESSION_COOKIE = "id"
SESSION_EXPIRED = (
    "The OCG session expired or was signed out. Sign in to ocgroups.dev, copy the "
    "'id' cookie, and update the OCG_SESSION repository secret (see README)."
)

MEETUP_GROUP_URL = "https://www.meetup.com/cloud-native-linz"
MEETUP_LABEL = "meetup-sync"
ISSUE_TITLE = re.compile(r"Meetup sync: #(\d+)\b")


class SyncError(RuntimeError):
    """Raised when a platform rejects a sync request."""


# --- Event data --------------------------------------------------------------


def load_events(path: Path = EVENTS_FILE) -> list[dict]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or []


def today_in_linz() -> date:
    return datetime.now(ZoneInfo(TIMEZONE)).date()


def upcoming(events: list[dict], platform: str, today: date) -> list[dict]:
    """Events on or after `today` that are not opted out of `platform`."""
    return [
        event
        for event in events
        if date.fromisoformat(str(event["date"])) >= today
        and platform not in (event.get("sync_skip") or [])
    ]


def schedule(event: dict) -> tuple[datetime, datetime]:
    """Start and end in local time; `ends_at` (HH:MM) is optional."""
    day = date.fromisoformat(str(event["date"]))
    start_hm = str(event.get("doors_open") or DEFAULT_START)
    start = datetime.combine(day, datetime.strptime(start_hm, "%H:%M").time())
    if event.get("ends_at"):
        end = datetime.combine(day, datetime.strptime(str(event["ends_at"]), "%H:%M").time())
    else:
        end = start + DEFAULT_DURATION
    return start, end


def parse_address(address: str, host: str) -> dict[str, str]:
    """Split 'Venue, Street 1, 4020 Linz' into OCG venue fields."""
    parts = [part.strip() for part in (address or "").split(",") if part.strip()]
    venue = {"venue_name": host or "", "venue_address": "", "venue_zip_code": "", "venue_city": ""}
    if not parts:
        return venue
    match = re.fullmatch(r"(\d{4,5})\s+(.+)", parts[-1])
    if match:
        venue["venue_zip_code"], venue["venue_city"] = match.groups()
        parts = parts[:-1]
    if len(parts) >= 2:
        venue["venue_name"] = parts[0]
        parts = parts[1:]
    venue["venue_address"] = ", ".join(parts)
    return venue


def page_url(event: dict) -> str:
    return f"{SITE_URL}/events/meetup/{event['slug']}/"


def image_url(event: dict) -> str:
    return f"{SITE_URL}/images/events/{event['id']}.jpg"


def meetup_link(event: dict) -> str:
    link = str(event.get("event_link") or "").strip()
    url = urllib.parse.urlparse(link)
    is_meetup = url.scheme == "https" and url.hostname in ("www.meetup.com", "meetup.com")
    return link if is_meetup else ""


def describe(event: dict) -> str:
    """Markdown description shared by OCG and Meetup."""
    start, _ = schedule(event)
    blocks = []
    if event.get("abstract"):
        blocks.append(str(event["abstract"]).strip())

    talks = event.get("talks") or []
    if talks:
        lines = ["## Talks"]
        for talk in talks:
            lines.append(f"\n### {talk.get('title', '').strip()}")
            if talk.get("speaker"):
                lines.append(f"**{talk['speaker'].strip()}**")
            if talk.get("abstract"):
                lines.append(f"\n{str(talk['abstract']).strip()}")
        blocks.append("\n".join(lines))
    else:
        blocks.append("Talks will be announced soon.")

    logistics = [f"Doors open at {start:%H:%M}."]
    if event.get("host"):
        logistics.append(f"Hosted by {event['host']}.")
    if event.get("address"):
        logistics.append(f"Venue: {event['address']}")
    blocks.append("\n".join(logistics))
    blocks.append(f"More details: {page_url(event)}")
    return "\n\n".join(blocks)


def fingerprint(payload: object) -> str:
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


# --- State and YAML write-back -----------------------------------------------


def load_state(path: Path = STATE_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    ordered = {key: state[key] for key in sorted(state, key=int)}
    path.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")


def set_event_field(text: str, event_id: int, key: str, value: str) -> str:
    """Set `key: 'value'` inside one event's block, preserving the rest of the file."""
    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, line in enumerate(lines) if re.fullmatch(rf"- id: {event_id}\s*", line)),
        None,
    )
    if start is None:
        raise SyncError(f"Event {event_id} not found in {EVENTS_FILE}")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("- id:")),
        len(lines),
    )
    new_line = f"  {key}: '{value}'\n"
    for i in range(start, end):
        if re.match(rf"  {re.escape(key)}:", lines[i]):
            lines[i] = new_line
            return "".join(lines)
    anchor = next(
        (i for i in range(start, end) if lines[i].startswith("  event_link:")),
        start,
    )
    lines.insert(anchor + 1, new_line)
    return "".join(lines)


def write_event_field(event_id: int, key: str, value: str, path: Path = EVENTS_FILE) -> None:
    path.write_text(
        set_event_field(path.read_text(encoding="utf-8"), event_id, key, value),
        encoding="utf-8",
    )


# --- OCG -----------------------------------------------------------------------


def ocg_form(event: dict, category_id: str) -> list[tuple[str, str]]:
    start, end = schedule(event)
    fields = {
        "name": str(event["title"]),
        "description": describe(event),
        "category_id": category_id,
        "kind_id": "virtual" if event.get("host") == "online" else "in-person",
        "timezone": TIMEZONE,
        "starts_at": start.strftime("%Y-%m-%dT%H:%M:%S"),
        "ends_at": end.strftime("%Y-%m-%dT%H:%M:%S"),
        "banner_url": image_url(event),
        "meetup_url": meetup_link(event),
    }
    if event.get("host") != "online":
        fields.update(parse_address(str(event.get("address") or ""), str(event.get("host") or "")))
        fields["venue_country_code"] = "AT"
        fields["venue_country_name"] = "Austria"
    return [(key, value) for key, value in fields.items() if value]


class OcgClient:
    """Minimal session client for the OCG organizer dashboard."""

    def __init__(self, session: str, base_url: str = OCG_URL):
        # ocgroups.dev only offers Linux Foundation SSO, so the workflow reuses a
        # browser session. OCG expires sessions after 7 idle days; every run renews it.
        value = session.strip().removeprefix(f"{OCG_SESSION_COOKIE}=").strip()
        if not re.fullmatch(r"[\w.~+/=-]+", value):
            raise SyncError("OCG_SESSION does not look like an OCG session cookie value.")
        self.cookie = f"{OCG_SESSION_COOKIE}={value}"
        self.base_url = base_url

    def request(self, method: str, path: str, form=None) -> tuple[int, dict, bytes]:
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("Origin", self.base_url)
        req.add_header("Referer", self.base_url + "/dashboard/group")
        req.add_header("User-Agent", "cloudnativelinz-event-sync")
        req.add_header("Cookie", self.cookie)
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if urllib.parse.urlparse(resp.geturl()).path == "/log-in":
                    raise SyncError(SESSION_EXPIRED)
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as err:
            body = err.read().decode(errors="replace")[:500]
            raise SyncError(f"OCG {method} {path} failed with {err.code}: {body}") from err

    def select_group(self, group_id: str = OCG_GROUP_ID) -> None:
        """Check the session is still signed in and pick the Cloud Native Linz group."""
        self.request("GET", "/dashboard/group")
        self.request("PUT", f"/dashboard/group/{group_id}/select")

    def category_id(self, name: str = OCG_CATEGORY) -> str:
        _, _, body = self.request("GET", "/dashboard/group/events/add")
        options = re.findall(
            r'<option value="([0-9a-f-]{36})"[^>]*>\s*([^<]+?)\s*</option>', body.decode()
        )
        for option_id, option_name in options:
            if option_name.lower() == name.lower():
                return option_id
        if options:
            return options[0][0]
        raise SyncError("Could not find an event category on the OCG add-event form.")

    def create(self, form: list[tuple[str, str]]) -> str:
        _, headers, _ = self.request("POST", "/dashboard/group/events/add", form)
        location = headers.get("hx-location") or headers.get("HX-Location") or ""
        match = re.search(r"/events/([0-9a-f-]{36})/update", location)
        if not match:
            raise SyncError(f"OCG did not return the new event id (HX-Location: {location!r}).")
        return match.group(1)

    def update(self, event_id: str, form: list[tuple[str, str]]) -> None:
        self.request("PUT", f"/dashboard/group/events/{event_id}/update", form)

    def publish(self, event_id: str) -> None:
        self.request("PUT", f"/dashboard/group/events/{event_id}/publish")

    def public_url(self, event_id: str) -> str:
        _, _, body = self.request("GET", f"/dashboard/group/events/{event_id}/details")
        slug = json.loads(body).get("slug")
        if not slug:
            raise SyncError(f"OCG event {event_id} has no public slug yet.")
        return f"{self.base_url}{OCG_GROUP_PATH}/event/{slug}"


def sync_ocg(client: OcgClient, events: list[dict], state: dict, today: date) -> list[str]:
    """Create or update every changed upcoming event. Returns a change log."""
    changes = []
    category_id = None
    for event in upcoming(events, "ocg", today):
        key = str(event["id"])
        entry = state.setdefault(key, {})
        category_id = category_id or client.category_id()
        form = ocg_form(event, category_id)
        digest = fingerprint(form)
        if entry.get("ocg_hash") == digest and event.get("ocg_link"):
            continue

        if entry.get("ocg_event_id"):
            client.update(entry["ocg_event_id"], form)
            changes.append(f"Updated OCG event for #{key}")
        else:
            # Record the id before anything else can fail, so a retry never duplicates
            entry["ocg_event_id"] = client.create(form)
            changes.append(f"Created OCG event for #{key}")
        if not entry.get("ocg_published"):
            client.publish(entry["ocg_event_id"])
            entry["ocg_published"] = True
        entry["ocg_hash"] = digest

        link = client.public_url(entry["ocg_event_id"])
        if event.get("ocg_link") != link:
            write_event_field(event["id"], "ocg_link", link)
            event["ocg_link"] = link
    return changes


# --- Meetup ----------------------------------------------------------------------


def meetup_brief(event: dict) -> dict:
    start, end = schedule(event)
    return {
        "id": event["id"],
        "title": str(event["title"]),
        "date": start.strftime("%Y-%m-%d"),
        "start_time": start.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "venue": parse_address(str(event.get("address") or ""), str(event.get("host") or "")),
        "online": event.get("host") == "online",
        "description": describe(event),
        "image": f"images/events/{event['id']}.jpg",
        "meetup_url": meetup_link(event),
    }


def meetup_pending(events: list[dict], state: dict, today: date) -> list[dict]:
    pending = []
    for event in upcoming(events, "meetup", today):
        brief = meetup_brief(event)
        recorded = state.get(str(event["id"]), {}).get("meetup_hash")
        if brief["meetup_url"] and recorded == fingerprint(brief | {"meetup_url": ""}):
            continue
        brief["action"] = "update" if brief["meetup_url"] else "create"
        pending.append(brief)
    return pending


def mark_meetup_done(event_id: int, url: str, events_path: Path = EVENTS_FILE) -> None:
    if not re.fullmatch(r"https://www\.meetup\.com/cloud-native-linz/events/\d+/?", url):
        raise SyncError(f"Not a Cloud Native Linz Meetup event URL: {url}")
    url = url.rstrip("/") + "/"
    write_event_field(event_id, "event_link", url, events_path)
    event = next(e for e in load_events(events_path) if e["id"] == event_id)
    state = load_state()
    state.setdefault(str(event_id), {})["meetup_hash"] = fingerprint(
        meetup_brief(event) | {"meetup_url": ""}
    )
    save_state(state)


def issue_body(brief: dict) -> str:
    venue = brief["venue"]
    where = "Online" if brief["online"] else ", ".join(
        part for part in (venue["venue_name"], venue["venue_address"],
                          f"{venue['venue_zip_code']} {venue['venue_city']}".strip()) if part
    )
    verb = "Create" if brief["action"] == "create" else "Update"
    target = brief["meetup_url"] or f"{MEETUP_GROUP_URL}/events/create/"
    return (
        f"{verb} this event on Meetup: {target}\n\n"
        f"Run `/sync-meetup {brief['id']}` in Claude Code to fill in the form in your browser. "
        "This issue closes on its own once Meetup matches `_data/events.yml`.\n\n"
        f"| Field | Value |\n|---|---|\n"
        f"| Title | {brief['title']} |\n"
        f"| Date | {brief['date']}, {brief['start_time']}–{brief['end_time']} |\n"
        f"| Venue | {where} |\n"
        f"| Image | `{brief['image']}` |\n\n"
        f"<details><summary>Description</summary>\n\n````markdown\n{brief['description']}\n````\n\n</details>\n"
    )


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def sync_meetup_issues(pending: list[dict]) -> list[str]:
    open_issues = json.loads(
        gh("issue", "list", "--label", MEETUP_LABEL, "--state", "open",
           "--json", "number,title,body", "--limit", "100")
    )
    by_event = {}
    for issue in open_issues:
        match = ISSUE_TITLE.match(issue["title"])
        if match:
            by_event[int(match.group(1))] = issue

    changes = []
    for brief in pending:
        title = f"Meetup sync: #{brief['id']} {brief['title']} ({brief['action']})"
        body = issue_body(brief)
        issue = by_event.pop(brief["id"], None)
        if issue is None:
            gh("label", "create", MEETUP_LABEL, "--force", "--color", "E51937",
               "--description", "Event needs a manual Meetup sync")
            gh("issue", "create", "--title", title, "--body", body, "--label", MEETUP_LABEL)
            changes.append(f"Opened Meetup issue for #{brief['id']}")
        elif issue["title"] != title or issue["body"].strip() != body.strip():
            gh("issue", "edit", str(issue["number"]), "--title", title, "--body", body)
            changes.append(f"Refreshed Meetup issue for #{brief['id']}")
    for event_id, issue in by_event.items():
        gh("issue", "close", str(issue["number"]), "--comment",
           "Meetup now matches `_data/events.yml`.")
        changes.append(f"Closed Meetup issue for #{event_id}")
    return changes


# --- CLI -------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--today", type=date.fromisoformat, default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ocg", help="create/update upcoming events on ocgroups.dev")
    sub.add_parser("meetup-issues", help="open/refresh/close Meetup sync issues")
    pending_cmd = sub.add_parser("meetup-pending", help="print events Meetup still needs")
    pending_cmd.add_argument("ids", nargs="*", type=int)
    done = sub.add_parser("meetup-done", help="record a created/updated Meetup event")
    done.add_argument("id", type=int)
    done.add_argument("url")
    args = parser.parse_args()
    today = args.today or today_in_linz()

    try:
        if args.command == "ocg":
            if not os.environ.get("OCG_SESSION"):
                raise SyncError("Set the OCG_SESSION repository secret (see README).")
            client = OcgClient(os.environ["OCG_SESSION"])
            client.select_group()
            state = load_state()
            try:
                changes = sync_ocg(client, load_events(), state, today)
            finally:
                save_state(state)
        elif args.command == "meetup-issues":
            changes = sync_meetup_issues(meetup_pending(load_events(), load_state(), today))
        elif args.command == "meetup-pending":
            pending = meetup_pending(load_events(), load_state(), today)
            if args.ids:
                pending = [brief for brief in pending if brief["id"] in args.ids]
            print(json.dumps(pending, indent=2, ensure_ascii=False))
            return 0
        else:
            mark_meetup_done(args.id, args.url)
            changes = [f"Recorded Meetup event for #{args.id}: {args.url}"]
    except SyncError as err:
        print(f"::error::{err}", file=sys.stderr)
        return 1

    print("\n".join(changes) or "Nothing to sync.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
