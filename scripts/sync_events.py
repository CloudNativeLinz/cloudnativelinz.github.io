"""Sync upcoming events from _data/events.yml to ocgroups.dev and Meetup.

`_data/events.yml` is the single source of truth.

* OCG (ocgroups.dev) has no public API, but its organizer dashboard is plain
  form posts, so `ocg` creates and updates events there with an organizer's
  session. Updates send back what organizers manage in OCG (sessions, hosts,
  speakers, sponsors, ...), because OCG empties whatever an update leaves out.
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
OCG_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
# Organizers can change the seats (or add more ticket types) in OCG; updates keep them
OCG_TICKET_TITLE = "General admission"
OCG_TICKET_SEATS = 40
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
    # Browsers treat a backslash like a slash, so `host\@www.meetup.com` leaves for `host`
    is_meetup = (
        url.scheme == "https"
        and url.hostname in ("www.meetup.com", "meetup.com")
        and "\\" not in link
        and url.username is None
    )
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
    """The fields this sync owns; its fingerprint decides when to update OCG."""
    start, end = schedule(event)
    fields = {
        "name": str(event["title"]),
        "description": describe(event),
        "category_id": category_id,
        "kind_id": "virtual" if event.get("host") == "online" else "in-person",
        "timezone": TIMEZONE,
        "starts_at": start.strftime(OCG_TIME_FORMAT),
        "ends_at": end.strftime(OCG_TIME_FORMAT),
        "banner_url": image_url(event),
        "meetup_url": meetup_link(event),
    }
    if event.get("host") != "online":
        fields.update(parse_address(str(event.get("address") or ""), str(event.get("host") or "")))
        fields["venue_country_code"] = "AT"
        fields["venue_country_name"] = "Austria"
    return [(key, value) for key, value in fields.items() if value]


def ocg_ticket_fields() -> list[tuple[str, str]]:
    """One free ticket type: OCG keeps registration closed for events without one."""
    prefix = "ticket_types[0]"
    return [
        ("ticket_types_present", "true"),
        (f"{prefix}[title]", OCG_TICKET_TITLE),
        (f"{prefix}[active]", "true"),
        (f"{prefix}[order]", "1"),
        (f"{prefix}[seats_total]", str(OCG_TICKET_SEATS)),
        (f"{prefix}[price_windows][0][amount_minor]", "0"),
    ]


# Fields of an existing OCG event that organizers manage in OCG. OCG's update
# replaces them with the payload, and empties them when they are missing, so an
# update sends them back unchanged. Ticket types, labels, organizers and
# registration questions are kept by OCG on its own when they are left out.
OCG_KEPT_FIELDS = (
    "attendee_approval_required", "banner_dark_url", "banner_mobile_dark_url",
    "banner_mobile_url", "cfs_description", "cfs_enabled", "description_short",
    "event_reminder_enabled", "latitude", "logo_dark_url", "logo_url", "longitude",
    "luma_url", "meeting_join_instructions", "meeting_join_url", "meeting_recording_published",
    "meeting_recording_requested", "meeting_recording_url", "meeting_requested",
    "test_event", "venue_state_name", "waitlist_enabled",
)
OCG_KEPT_TIMES = ("cfs_ends_at", "cfs_starts_at", "registration_ends_at", "registration_starts_at")
OCG_KEPT_LISTS = ("meeting_hosts", "photos_urls", "tags")
OCG_SESSION_FIELDS = (
    "cfs_submission_id", "description", "kind", "location", "meeting_join_instructions",
    "meeting_join_url", "meeting_recording_published", "meeting_recording_url",
    "meeting_requested", "name", "session_id",
)


def form_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def ocg_kept_fields(details: dict) -> list[tuple[str, str]]:
    """Turn an OCG event's `/details` JSON back into the form fields it was saved from."""
    zone = ZoneInfo(details.get("timezone") or TIMEZONE)

    def local(seconds: int) -> str:
        return datetime.fromtimestamp(seconds, zone).strftime(OCG_TIME_FORMAT)

    details = details | {
        "logo_url": details.get("custom_logo_url"),
        "logo_dark_url": details.get("custom_logo_dark_url"),
    }
    fields = [(key, form_value(details[key])) for key in OCG_KEPT_FIELDS
              if details.get(key) is not None and details[key] != ""]
    fields += [(key, local(details[key])) for key in OCG_KEPT_TIMES if details.get(key)]
    if details.get("meeting_provider"):
        fields.append(("meeting_provider_id", form_value(details["meeting_provider"])))
    for key in OCG_KEPT_LISTS:
        fields += [(f"{key}[{i}]", value) for i, value in enumerate(details.get(key) or [])]

    fields += [(f"hosts[{i}]", host["user_id"]) for i, host in enumerate(details.get("hosts") or [])]
    for i, speaker in enumerate(details.get("speakers") or []):
        fields += [(f"speakers[{i}][user_id]", speaker["user_id"]),
                   (f"speakers[{i}][featured]", form_value(bool(speaker.get("featured"))))]
    for i, sponsor in enumerate(details.get("sponsors") or []):
        fields += [(f"sponsors[{i}][group_sponsor_id]", sponsor["group_sponsor_id"]),
                   (f"sponsors[{i}][level]", sponsor["level"])]

    sessions = sorted(
        (session for day in (details.get("sessions") or {}).values() for session in day),
        key=lambda session: session["starts_at"],
    )
    for i, session in enumerate(sessions):
        prefix = f"sessions[{i}]"
        fields += [(f"{prefix}[{key}]", form_value(session[key])) for key in OCG_SESSION_FIELDS
                   if session.get(key) is not None and session[key] != ""]
        fields += [(f"{prefix}[{key}]", local(session[key]))
                   for key in ("starts_at", "ends_at") if session.get(key)]
        if session.get("meeting_provider"):
            fields.append((f"{prefix}[meeting_provider_id]", form_value(session["meeting_provider"])))
        fields += [(f"{prefix}[meeting_hosts][{j}]", host)
                   for j, host in enumerate(session.get("meeting_hosts") or [])]
        fields.append((f"{prefix}[label_ids_present]", "true"))
        fields += [(f"{prefix}[label_ids][{j}]", label["event_label_id"])
                   for j, label in enumerate(session.get("labels") or [])]
        if not session.get("cfs_submission_id"):
            for j, speaker in enumerate(session.get("speakers") or []):
                fields += [(f"{prefix}[speakers][{j}][user_id]", speaker["user_id"]),
                           (f"{prefix}[speakers][{j}][featured]",
                            form_value(bool(speaker.get("featured"))))]
    return fields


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
        self._details: dict[str, dict] = {}

    def request(self, method: str, path: str, form=None, expect: int = 200) -> tuple[dict, bytes]:
        """Send one request; any status other than `expect` raises a SyncError."""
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
                status, url = resp.status, resp.geturl()
                headers = {key.lower(): value for key, value in resp.headers.items()}
                body = resp.read()
        except urllib.error.HTTPError as err:
            location = urllib.parse.urlparse(err.headers.get("Location") or "").path
            if location == "/log-in":
                raise SyncError(SESSION_EXPIRED) from err
            text = err.read().decode(errors="replace")[:500]
            raise SyncError(f"OCG {method} {path} failed with {err.code}: {text}") from err
        if urllib.parse.urlparse(url).path == "/log-in":
            raise SyncError(SESSION_EXPIRED)
        if status != expect:
            text = body.decode(errors="replace")[:500]
            raise SyncError(f"OCG {method} {path} returned {status}, expected {expect}: {text}")
        return headers, body

    def json(self, path: str):
        headers, body = self.request("GET", path)
        if "application/json" not in headers.get("content-type", ""):
            raise SyncError(f"OCG GET {path} did not return JSON.")
        try:
            return json.loads(body)
        except ValueError as err:
            raise SyncError(f"OCG GET {path} returned invalid JSON: {err}") from err

    def select_group(self, group_id: str = OCG_GROUP_ID) -> None:
        """Check the session is still signed in and pick the Cloud Native Linz group."""
        self.request("GET", "/dashboard/group")
        self.request("PUT", f"/dashboard/group/{group_id}/select", expect=204)

    def category_id(self, name: str = OCG_CATEGORY) -> str:
        _, body = self.request("GET", "/dashboard/group/events/add")
        options = re.findall(
            r'<option value="([0-9a-f-]{36})"[^>]*>\s*([^<]+?)\s*</option>', body.decode()
        )
        for option_id, option_name in options:
            if option_name.lower() == name.lower():
                return option_id
        found = ", ".join(option_name for _, option_name in options) or "none"
        raise SyncError(
            f"OCG has no {name!r} event category (found: {found}). "
            f"Update OCG_CATEGORY in {Path(__file__).name} if it was renamed."
        )

    def details(self, event_id: str) -> dict:
        if event_id not in self._details:
            self._details[event_id] = self.json(f"/dashboard/group/events/{event_id}/details")
        return self._details[event_id]

    def find_event(self, marker: str) -> str | None:
        """Id of an upcoming OCG event (draft or published) whose description has `marker`.

        Finds an event created by a run whose state never reached `main`, so a
        retry updates it instead of creating a second one.
        """
        _, body = self.request("GET", "/dashboard/group/events?events_tab=upcoming&limit=100")
        ids = dict.fromkeys(re.findall(r"/dashboard/group/events/([0-9a-f-]{36})/update", body.decode()))
        for event_id in ids:
            details = self.details(event_id)
            if not details.get("canceled") and marker in (details.get("description") or ""):
                return event_id
        return None

    def create(self, form: list[tuple[str, str]]) -> str:
        headers, _ = self.request("POST", "/dashboard/group/events/add", form, expect=201)
        location = headers.get("hx-location", "")
        match = re.search(r"/events/([0-9a-f-]{36})/update", location)
        if not match:
            raise SyncError(f"OCG did not return the new event id (HX-Location: {location!r}).")
        return match.group(1)

    def update(self, event_id: str, form: list[tuple[str, str]]) -> None:
        self.request("PUT", f"/dashboard/group/events/{event_id}/update", form, expect=204)
        self._details.pop(event_id, None)

    def publish(self, event_id: str) -> None:
        self.request("PUT", f"/dashboard/group/events/{event_id}/publish", expect=204)
        self._details.pop(event_id, None)

    def public_url(self, event_id: str) -> str:
        slug = self.details(event_id).get("slug")
        if not slug:
            raise SyncError(f"OCG event {event_id} has no public slug yet.")
        return f"{self.base_url}{OCG_GROUP_PATH}/event/{slug}"


def sync_ocg(client: OcgClient, events: list[dict], state: dict, today: date,
             dry_run: bool = False) -> list[str]:
    """Create or update every changed upcoming event. Returns a change log."""
    changes = []
    category_id = None
    for event in upcoming(events, "ocg", today):
        key = str(event["id"])
        entry = state.get(key, {})
        category_id = category_id or client.category_id()
        form = ocg_form(event, category_id)
        digest = fingerprint(form)
        if entry.get("ocg_hash") == digest and event.get("ocg_link"):
            continue

        event_id = entry.get("ocg_event_id") or client.find_event(page_url(event))
        if dry_run:
            action = f"update OCG event {event_id}" if event_id else "create an OCG event"
            changes.append(f"Would {action} for #{key}")
            continue

        entry = state.setdefault(key, {})
        if event_id:
            details = client.details(event_id)
            client.update(event_id, form + ocg_kept_fields(details))
            published = bool(details.get("published"))
            changes.append(f"Updated OCG event for #{key}")
        else:
            event_id = client.create(form + ocg_ticket_fields())
            published = False
            changes.append(f"Created OCG event for #{key}")
        entry["ocg_event_id"] = event_id
        if not published:
            client.publish(event_id)
        entry["ocg_hash"] = digest

        link = client.public_url(event_id)
        if event.get("ocg_link") != link:
            write_event_field(event["id"], "ocg_link", link)
            event["ocg_link"] = link
    return changes


# --- Meetup ----------------------------------------------------------------------


def image_digest(event: dict) -> str:
    path = Path("images/events") / f"{event['id']}.jpg"
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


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
        "image_sha256": image_digest(event),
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
    parser.add_argument("--dry-run", action="store_true",
                        help="report what `ocg` and `meetup-issues` would change, change nothing")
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
            if args.dry_run:
                changes = sync_ocg(client, load_events(), state, today, dry_run=True)
            else:
                try:
                    changes = sync_ocg(client, load_events(), state, today)
                finally:
                    save_state(state)
        elif args.command == "meetup-issues":
            pending = meetup_pending(load_events(), load_state(), today)
            if args.dry_run:
                changes = [f"Meetup still needs #{brief['id']} ({brief['action']})" for brief in pending]
            else:
                changes = sync_meetup_issues(pending)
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
