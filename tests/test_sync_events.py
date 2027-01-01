import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import sync_events

TODAY = date(2027, 1, 1)

EVENTS_YAML = """---

- id: 1
  title: Past event
  date: '2026-11-25'
  doors_open: '17:30'
  host: Dynatrace
  address: Dynatrace, Am Fünfundzwanziger Turm 20, 4020 Linz
  event_link: 'https://www.meetup.com/cloud-native-linz/events/317302830'
  slug: past-event

- id: 2
  title: '17 February 2027 - Save the Date'
  date: '2027-02-17'
  doors_open: '17:30'
  host: TGW Logistics Group
  address: Ludwig Szinicz Straße 3, 4614 Marchtrenk
  event_link: ''
  talks:
  - title: A Talk
    speaker: Ada Example
    abstract: Something interesting.
  slug: february-2027-edition

- id: 3
  title: Pub quiz
  date: '2027-03-31'
  host: Some Boat
  event_link: 'https://docs.google.com/forms/example'
  sync_skip: [meetup]
  slug: pub-quiz
"""


class FakeOcg:
    """In-memory stand-in for OcgClient that remembers the events it holds."""

    def __init__(self):
        self.created, self.updated, self.published = [], [], []
        self.events = {}

    def category_id(self):
        return "11111111-1111-1111-1111-111111111111"

    def find_event(self, marker):
        return next((event_id for event_id, details in self.events.items()
                     if marker in details["description"]), None)

    def details(self, event_id):
        return self.events[event_id]

    def create(self, form):
        self.created.append(dict(form))
        event_id = f"00000000-0000-0000-0000-00000000000{len(self.created)}"
        self.events[event_id] = {"description": dict(form)["description"], "published": False,
                                 "slug": f"slug{len(self.created)}"}
        return event_id

    def update(self, event_id, form):
        self.updated.append((event_id, dict(form)))

    def publish(self, event_id):
        self.published.append(event_id)
        self.events[event_id]["published"] = True

    def public_url(self, event_id):
        return f"https://ocgroups.dev/cncf/group/cloud-native-linz/event/{self.events[event_id]['slug']}"


class FakeResponse:
    def __init__(self, status, body=b"", headers=None, url="https://ocgroups.dev/x"):
        self.status, self.body, self.url = status, body, url
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self.url

    def read(self):
        return self.body


class SyncEventsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)
        Path("_data").mkdir()
        Path(".github").mkdir()
        sync_events.EVENTS_FILE.write_text(EVENTS_YAML, encoding="utf-8")

    def test_parse_address_shapes(self):
        self.assertEqual(
            sync_events.parse_address("G+D Netcetera, Europaplatz 4, 4020 Linz", "Host"),
            {"venue_name": "G+D Netcetera", "venue_address": "Europaplatz 4",
             "venue_zip_code": "4020", "venue_city": "Linz"},
        )
        self.assertEqual(
            sync_events.parse_address("Poststraße 4, 4061 Pasching", "Tractive"),
            {"venue_name": "Tractive", "venue_address": "Poststraße 4",
             "venue_zip_code": "4061", "venue_city": "Pasching"},
        )

    def test_meetup_link_checks_the_host(self):
        link = "https://www.meetup.com/cloud-native-linz/events/1/"
        self.assertEqual(sync_events.meetup_link({"event_link": link}), link)
        for other in ("https://evil.example/meetup.com/x", "https://meetup.com.evil.example/",
                      "http://www.meetup.com/cloud-native-linz/events/1/",
                      "https://evil.example\\@www.meetup.com/cloud-native-linz/events/1/",
                      "https://user@www.meetup.com/cloud-native-linz/events/1/", ""):
            self.assertEqual(sync_events.meetup_link({"event_link": other}), "")

    def test_set_event_field_only_touches_one_event(self):
        text = sync_events.EVENTS_FILE.read_text(encoding="utf-8")
        updated = sync_events.set_event_field(text, 2, "ocg_link", "https://x/1")
        updated = sync_events.set_event_field(updated, 2, "ocg_link", "https://x/2")
        events = yaml.safe_load(updated)
        self.assertEqual(events[1]["ocg_link"], "https://x/2")
        self.assertNotIn("ocg_link", events[0])
        self.assertEqual(updated.count("ocg_link"), 1)
        self.assertEqual(len(updated.splitlines()), len(text.splitlines()) + 1)

    def test_ocg_sync_creates_once_then_updates_only_on_change(self):
        client, state = FakeOcg(), {}
        events = sync_events.load_events()
        sync_events.sync_ocg(client, events, state, TODAY)

        self.assertEqual([form["name"] for form in client.created],
                         ["17 February 2027 - Save the Date", "Pub quiz"])
        form = client.created[0]
        self.assertEqual(form["starts_at"], "2027-02-17T17:30:00")
        self.assertEqual(form["ends_at"], "2027-02-17T20:30:00")
        self.assertEqual(form["venue_city"], "Marchtrenk")
        self.assertIn("### A Talk", form["description"])
        self.assertEqual(len(client.published), 2)
        saved = sync_events.load_events()
        self.assertTrue(saved[1]["ocg_link"].startswith("https://ocgroups.dev/"))

        # Unchanged data: nothing is sent again
        sync_events.sync_ocg(client, sync_events.load_events(), state, TODAY)
        self.assertEqual((len(client.created), len(client.updated)), (2, 0))

        # Adding the Meetup link updates the existing OCG event
        sync_events.save_state(state)
        sync_events.mark_meetup_done(2, "https://www.meetup.com/cloud-native-linz/events/123")
        state = sync_events.load_state()
        sync_events.sync_ocg(client, sync_events.load_events(), state, TODAY)
        self.assertEqual(len(client.created), 2)
        self.assertEqual(client.updated[0][1]["meetup_url"],
                         "https://www.meetup.com/cloud-native-linz/events/123/")
        self.assertEqual(len(client.published), 2)

    def test_ocg_create_opens_registration_with_a_free_ticket(self):
        client = FakeOcg()
        sync_events.sync_ocg(client, sync_events.load_events(), {}, TODAY)
        form = client.created[0]
        self.assertEqual(form["ticket_types_present"], "true")
        self.assertEqual(form["ticket_types[0][price_windows][0][amount_minor]"], "0")
        self.assertEqual(form["ticket_types[0][seats_total]"], "40")

    def test_ocg_update_sends_back_what_organizers_manage_in_ocg(self):
        client, state = FakeOcg(), {}
        sync_events.sync_ocg(client, sync_events.load_events(), state, TODAY)
        event_id = state["2"]["ocg_event_id"]
        starts = int(datetime(2027, 2, 17, 17, 30, tzinfo=ZoneInfo("Europe/Vienna")).timestamp())
        client.events[event_id] |= {
            "timezone": "Europe/Vienna",
            "published": True,
            "waitlist_enabled": False,
            "event_reminder_enabled": False,
            "registration_starts_at": starts - 86400,
            "tags": ["kubernetes"],
            "hosts": [{"user_id": "h1", "name": "Host"}],
            "speakers": [{"user_id": "s1", "featured": True}],
            "sponsors": [{"group_sponsor_id": "g1", "level": "Gold", "name": "Sponsor"}],
            "sessions": {"2027-02-17": [{
                "session_id": "x1", "name": "Talk", "kind": "in-person", "starts_at": starts,
                "ends_at": starts + 1800, "labels": [{"event_label_id": "l1"}],
                "speakers": [{"user_id": "s2", "featured": False}],
            }]},
        }

        events = sync_events.load_events()
        events[1]["ends_at"] = "21:00"
        sync_events.sync_ocg(client, events, state, TODAY)

        sent = client.updated[0][1]
        self.assertEqual(sent["ends_at"], "2027-02-17T21:00:00")
        self.assertEqual(sent["hosts[0]"], "h1")
        self.assertEqual((sent["speakers[0][user_id]"], sent["speakers[0][featured]"]), ("s1", "true"))
        self.assertEqual(sent["sponsors[0][level]"], "Gold")
        self.assertEqual(sent["tags[0]"], "kubernetes")
        self.assertEqual(sent["event_reminder_enabled"], "false")
        self.assertEqual(sent["registration_starts_at"], "2027-02-16T17:30:00")
        self.assertEqual(sent["sessions[0][session_id]"], "x1")
        self.assertEqual(sent["sessions[0][starts_at]"], "2027-02-17T17:30:00")
        self.assertEqual(sent["sessions[0][ends_at]"], "2027-02-17T18:00:00")
        self.assertEqual(sent["sessions[0][label_ids][0]"], "l1")
        self.assertEqual(sent["sessions[0][speakers][0][user_id]"], "s2")
        self.assertNotIn("ticket_types_present", sent)
        self.assertEqual(len(client.published), 2)

    def test_ocg_retry_after_lost_state_updates_instead_of_duplicating(self):
        client = FakeOcg()
        sync_events.sync_ocg(client, sync_events.load_events(), {}, TODAY)
        # The commit with the state never reached main: the next run starts from {}
        sync_events.EVENTS_FILE.write_text(EVENTS_YAML, encoding="utf-8")
        state = {}
        sync_events.sync_ocg(client, sync_events.load_events(), state, TODAY)
        self.assertEqual((len(client.created), len(client.updated)), (2, 2))
        self.assertEqual(len(client.published), 2)
        self.assertEqual(state["2"]["ocg_event_id"], "00000000-0000-0000-0000-000000000001")

    def test_ocg_dry_run_changes_nothing(self):
        client, state = FakeOcg(), {}
        changes = sync_events.sync_ocg(client, sync_events.load_events(), state, TODAY,
                                       dry_run=True)
        self.assertEqual(changes, ["Would create an OCG event for #2",
                                   "Would create an OCG event for #3"])
        self.assertEqual((client.created, client.updated, client.published, state), ([], [], [], {}))
        self.assertEqual(sync_events.EVENTS_FILE.read_text(encoding="utf-8"), EVENTS_YAML)

    def test_ocg_client_rejects_unexpected_responses(self):
        client = sync_events.OcgClient("id=abc")
        cases = [
            (lambda: client.update("e", [("name", "x")]), FakeResponse(200, b"<html>error</html>")),
            (lambda: client.publish("e"), FakeResponse(200, b"<html>error</html>")),
            (lambda: client.create([("name", "x")]), FakeResponse(200)),
            (lambda: client.details("e"), FakeResponse(200, b"<html></html>",
                                                       {"Content-Type": "text/html"})),
            (lambda: client.category_id(), FakeResponse(
                200, b'<option value="11111111-1111-1111-1111-111111111111">Workshop</option>')),
            (lambda: client.select_group(), FakeResponse(200, url="https://ocgroups.dev/log-in")),
        ]
        for call, response in cases:
            with self.subTest(response=response.body), \
                    mock.patch("urllib.request.urlopen", return_value=response), \
                    self.assertRaises(sync_events.SyncError):
                call()

        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(204)):
            client.update("e", [("name", "x")])
            client.publish("e")
        created = FakeResponse(201, headers={
            "HX-Location": '{"path":"/dashboard/group/events/22222222-2222-2222-2222-222222222222/update"}'})
        with mock.patch("urllib.request.urlopen", return_value=created):
            self.assertEqual(client.create([("name", "x")]), "22222222-2222-2222-2222-222222222222")

    def test_ocg_kept_fields_skip_speakers_of_cfs_sessions(self):
        fields = dict(sync_events.ocg_kept_fields({"sessions": {"d": [{
            "session_id": "x1", "name": "Talk", "kind": "in-person", "starts_at": 0,
            "cfs_submission_id": "c1", "speakers": [{"user_id": "s2"}],
        }]}}))
        self.assertEqual(fields["sessions[0][cfs_submission_id]"], "c1")
        self.assertNotIn("sessions[0][speakers][0][user_id]", fields)

    def test_meetup_pending_follows_the_recorded_fingerprint(self):
        pending = sync_events.meetup_pending(sync_events.load_events(), {}, TODAY)
        self.assertEqual([(b["id"], b["action"]) for b in pending], [(2, "create")])

        sync_events.mark_meetup_done(2, "https://www.meetup.com/cloud-native-linz/events/123/")
        events = sync_events.load_events()
        self.assertEqual(sync_events.meetup_pending(events, sync_events.load_state(), TODAY), [])

        events[1]["doors_open"] = "18:00"
        pending = sync_events.meetup_pending(events, sync_events.load_state(), TODAY)
        self.assertEqual([(b["id"], b["action"]) for b in pending], [(2, "update")])

    def test_meetup_pending_notices_a_replaced_banner(self):
        Path("images/events").mkdir(parents=True)
        banner = Path("images/events/2.jpg")
        banner.write_bytes(b"old")
        sync_events.mark_meetup_done(2, "https://www.meetup.com/cloud-native-linz/events/123/")
        events = sync_events.load_events()
        self.assertEqual(sync_events.meetup_pending(events, sync_events.load_state(), TODAY), [])

        banner.write_bytes(b"new")
        pending = sync_events.meetup_pending(events, sync_events.load_state(), TODAY)
        self.assertEqual([(b["id"], b["action"]) for b in pending], [(2, "update")])

    def test_meetup_done_rejects_foreign_urls(self):
        with self.assertRaises(sync_events.SyncError):
            sync_events.mark_meetup_done(2, "https://www.meetup.com/other-group/events/1/")

    def test_meetup_issues_open_refresh_and_close(self):
        calls = []
        existing = ('[{"number": 7, "title": "Meetup sync: #9 Old (create)", "body": "x"}]')

        def fake_gh(*args):
            calls.append(args)
            return existing if args[:2] == ("issue", "list") else ""

        with mock.patch.object(sync_events, "gh", fake_gh):
            pending = sync_events.meetup_pending(sync_events.load_events(), {}, TODAY)
            sync_events.sync_meetup_issues(pending)

        created = [c for c in calls if c[:2] == ("issue", "create")]
        self.assertEqual(len(created), 1)
        self.assertIn("Meetup sync: #2 17 February 2027", created[0][3])
        self.assertIn(("issue", "close", "7"), [c[:3] for c in calls])


if __name__ == "__main__":
    unittest.main()
