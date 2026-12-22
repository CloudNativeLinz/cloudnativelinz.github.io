---
name: sync-meetup
description: Create or update Cloud Native Linz events on Meetup from _data/events.yml, using Claude in Chrome in the organizer's own logged-in browser. Use for "/sync-meetup", "sync meetup", a "Meetup sync" GitHub issue, or after adding/editing an event in _data/events.yml.
---

# Sync events to Meetup

Meetup has no API on our plan, so this skill fills in Meetup's event form in the
organizer's own Chrome session. `_data/events.yml` is the source of truth; never
invent event details that are not in it.

## 1. Find what needs syncing

The sync bot commits `ocg_link` and `.github/event-sync-state.json` to `main` in
the same run that opens the Meetup issue. Start from a fresh `main`, so the
briefs are current and the files don't conflict later:

```bash
git fetch origin && git switch -c sync-meetup-<ID> origin/main
```

```bash
python scripts/sync_events.py meetup-pending [ID ...]
```

It prints a JSON list of briefs (`action` is `create` or `update`). If the user
passed event ids (for example `/sync-meetup 53`), pass them through. An empty
list means Meetup is already in sync: say so and stop.

If `.venv` exists, use `.venv/bin/python`; otherwise run `make setup-python` first.

## 2. Fill in Meetup, one event at a time

Use Claude in Chrome (load its tools in one ToolSearch call, including
`file_upload` and `form_input`). The user must already be signed in to
meetup.com as a Cloud Native Linz organizer; if a sign-in page appears, ask them
to sign in and wait.

- **create:** open `https://www.meetup.com/cloud-native-linz/events/create/`.
- **update:** open the brief's `meetup_url` and choose *Edit event*.

Set, from the brief:

| Meetup field | Brief field |
|---|---|
| Title | `title` |
| Date, start and end time | `date`, `start_time`, `end_time` (Europe/Vienna) |
| Location | `venue` (search for the venue name or street address and pick the match in Linz area), or *Online* when `online` is true |
| Details | `description` (Markdown; keep headings and bold as Meetup formatting) |
| Featured photo | upload the file at `image` from this repository, on every create and update (replace the current photo); the banner is regenerated when the speakers change, and the brief can't tell whether it did |

Also set these on every event, on create and update. They are not in the brief:

| Meetup field | Value |
|---|---|
| Hosts | the signed-in organizer, plus the co-organizers **Jürgen Etzlstorfer** and **Katharina Sick**. Search by name and pick the result marked *Co-organizer*: a second Katharina Sick is listed as *Member* |
| Topics | always **Cloud Computing**. Once the talks are announced, add the topics that match them (for example *Kubernetes*, *Open Source* or *DevOps*), up to Meetup's maximum of 5. While the talks are still to be announced, select only *Cloud Computing* |
| Attendee limit | on, set to **40** |

Leave every other Meetup setting (guests, questions, fees) as it is.

## 3. Confirm before publishing

Publishing posts publicly and notifies group members. Before clicking
*Publish* or *Save*, show the user a short summary of what you entered and ask
for an explicit yes. Only then click it.

## 4. Record the result

Copy the event URL (`https://www.meetup.com/cloud-native-linz/events/<number>/`)
and run:

```bash
python scripts/sync_events.py meetup-done <ID> <URL>
```

This writes `event_link` into `_data/events.yml` and the Meetup fingerprint into
`.github/event-sync-state.json`.

## 5. Ship it

Commit both files on the `sync-meetup-<ID>` branch and open a pull request titled
`Sync Meetup for event <ID>`. Once it merges, the deploy runs, the OCG sync
picks up the Meetup link, and the "Meetup sync" issue closes on its own.
