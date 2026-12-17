import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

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
    def __init__(self):
        self.created, self.updated, self.published = [], [], []

    def category_id(self):
        return "11111111-1111-1111-1111-111111111111"

    def create(self, form):
        self.created.append(dict(form))
        return f"00000000-0000-0000-0000-00000000000{len(self.created)}"

    def update(self, event_id, form):
        self.updated.append((event_id, dict(form)))

    def publish(self, event_id):
        self.published.append(event_id)

    def public_url(self, event_id):
        return f"https://ocgroups.dev/cncf/group/cloud-native-linz/event/slug{event_id[-1]}"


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
                      "http://www.meetup.com/cloud-native-linz/events/1/", ""):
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

    def test_meetup_pending_follows_the_recorded_fingerprint(self):
        pending = sync_events.meetup_pending(sync_events.load_events(), {}, TODAY)
        self.assertEqual([(b["id"], b["action"]) for b in pending], [(2, "create")])

        sync_events.mark_meetup_done(2, "https://www.meetup.com/cloud-native-linz/events/123/")
        events = sync_events.load_events()
        self.assertEqual(sync_events.meetup_pending(events, sync_events.load_state(), TODAY), [])

        events[1]["doors_open"] = "18:00"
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
