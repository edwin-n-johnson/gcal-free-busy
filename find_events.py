#!/usr/bin/env python3
"""
Search your Google Calendar for events whose title matches a given string,
show each event's Busy/Free status, and optionally change it.

Setup:
  1. pip install google-api-python-client google-auth-httplib2 google-auth-oauthlib
  2. Enable the Google Calendar API in Google Cloud Console, create an OAuth
     client ID of type "Desktop app", and save it as credentials.json next to
     this script.
  3. Run the script. The first run opens a browser to authorize access and
     saves token.json. The script needs permission to edit events (to change
     Busy/Free); if an older read-only token.json exists, it is replaced and
     you will be asked to authorize again.

Usage:
  python find_events.py "Team Standup"
  python find_events.py "standup" --exact
  python find_events.py "dentist" --days-back 30 --days-ahead 90   # include past events
  python find_events.py "review" --calendar work@example.com
  python find_events.py "standup" --all-calendars
  python find_events.py "standup" --debug          # verbose diagnostics (stderr)
  python find_events.py --list-calendars           # show calendars you can see
"""

import argparse
import datetime as dt
import json
import os
import sys
from collections import Counter

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Full calendar scope: lets us list calendars (for --list-calendars /
# --all-calendars) AND edit events (to change Busy/Free).
SCOPES = ["https://www.googleapis.com/auth/calendar"]
CREDENTIALS_FILE = "credentials.json"
TOKEN_FILE = "token.json"

DEBUG = False


def dbg(msg=""):
    """Print a diagnostic line to stderr when --debug is on."""
    if DEBUG:
        print(f"[debug] {msg}", file=sys.stderr)


def token_can_write():
    """True if the saved token already includes a scope that allows editing."""
    try:
        with open(TOKEN_FILE) as f:
            granted = json.load(f).get("scopes") or []
    except (OSError, ValueError):
        return False
    if isinstance(granted, str):
        granted = granted.split()
    return set(SCOPES).issubset(granted)


def get_service():
    """Authenticate and return a Google Calendar API service object."""
    creds = None
    if os.path.exists(TOKEN_FILE) and not token_can_write():
        print(f"Existing {TOKEN_FILE} lacks permission to edit events; "
              "re-authorizing...", file=sys.stderr)
        os.remove(TOKEN_FILE)
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
        dbg(f"Loaded {TOKEN_FILE}; scopes={creds.scopes}; valid={creds.valid}; "
            f"expired={creds.expired}; has_refresh_token={bool(creds.refresh_token)}")
    else:
        dbg(f"No {TOKEN_FILE} found; will run the OAuth flow.")

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            dbg("Refreshing expired token...")
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDENTIALS_FILE):
                sys.exit(
                    f"Missing {CREDENTIALS_FILE}. Download an OAuth desktop "
                    "client from Google Cloud Console (see script docstring)."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
        dbg(f"Saved new {TOKEN_FILE}.")

    return build("calendar", "v3", credentials=creds)


def list_calendars(service):
    """Return every calendar the account can see (including hidden/unselected)."""
    calendars, page_token = [], None
    while True:
        resp = service.calendarList().list(
            pageToken=page_token, showHidden=True
        ).execute()
        calendars.extend(resp.get("items", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            return calendars


def print_calendars(calendars, file=sys.stdout):
    print("Calendars visible to this account:", file=file)
    for c in calendars:
        flags = []
        if c.get("primary"):
            flags.append("primary")
        if c.get("selected") is False:
            flags.append("not selected in UI")
        if c.get("hidden"):
            flags.append("hidden")
        flag_str = f" ({', '.join(flags)})" if flags else ""
        print(
            f"  - {c.get('summary', '?')}{flag_str}\n"
            f"      id: {c['id']}  role: {c.get('accessRole')}  tz: {c.get('timeZone')}",
            file=file,
        )


def fetch_events(service, calendar_id, time_min, time_max):
    """Fetch ALL events in the window. Matching is done locally, not by the API."""
    events, page_token, pages = [], None, 0
    while True:
        resp = service.events().list(
            calendarId=calendar_id,
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,  # expand recurring events
            orderBy="startTime",
            maxResults=2500,
            pageToken=page_token,
        ).execute()
        pages += 1
        batch = resp.get("items", [])
        events.extend(batch)
        dbg(f"  page {pages}: {len(batch)} events (running total {len(events)})")
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return events


def normalize(s):
    """Case-fold and collapse whitespace so 'Team   Standup' == 'team standup'."""
    return " ".join(s.casefold().split())


def event_start(event):
    return event["start"].get("dateTime", event["start"].get("date", ""))


def matches(event, needle, exact):
    title = normalize(event.get("summary", ""))
    return title == needle if exact else needle in title


def diagnose(events, needle, title, calendar_label):
    """Explain what was fetched and why nothing (or something) matched."""
    dbg(f"--- Diagnostics for calendar: {calendar_label} ---")
    dbg(f"Total events fetched in window: {len(events)}")
    if not events:
        dbg("No events at all in this window. Check: the calendar ID, the date "
            "range (--days-back/--days-ahead), and that events aren't on a "
            "different calendar (try --all-calendars or --list-calendars).")
        return

    starts = sorted(event_start(e) for e in events)
    dbg(f"Earliest event start: {starts[0]}")
    dbg(f"Latest event start:   {starts[-1]}")

    statuses = Counter(e.get("status", "?") for e in events)
    dbg(f"Event statuses: {dict(statuses)}")
    untitled = sum(1 for e in events if not e.get("summary"))
    dbg(f"Events with no title: {untitled}")

    # Near misses: titles sharing any word (3+ chars) with the query.
    words = [w for w in needle.split() if len(w) >= 3]
    near = [
        e for e in events
        if any(w in normalize(e.get("summary", "")) for w in words)
        and not matches(e, needle, False)
    ]
    if near:
        dbg(f"Near misses (share a word with the query but don't contain "
            f"\"{title}\" as a whole): {len(near)}")
        for e in near[:15]:
            dbg(f"    {event_start(e)}  {e.get('summary')!r}")
    else:
        dbg("No near misses (no titles share a word with your query).")

    dbg("Sample of event titles actually fetched (first 25):")
    for e in events[:25]:
        dbg(f"    {event_start(e)}  {e.get('summary', '(no title)')!r}")
    if len(events) > 25:
        dbg(f"    ... and {len(events) - 25} more")


def busy_label(event):
    """Google stores this as 'transparency': 'opaque' = Busy, 'transparent' = Free."""
    return "Free" if event.get("transparency") == "transparent" else "Busy"


def set_busy_free(service, calendar_id, event, new_label):
    """Patch the event's transparency and return the updated event."""
    new_value = "transparent" if new_label == "Free" else "opaque"
    dbg(f"Patching event {event['id']} on {calendar_id!r}: transparency={new_value}")
    return service.events().patch(
        calendarId=calendar_id,
        eventId=event["id"],
        body={"transparency": new_value},
    ).execute()


def review_events(service, results, show_calendar):
    """Show each event with its Busy/Free flag and offer to change it."""
    interactive = sys.stdin.isatty()
    if not interactive:
        print("(stdin is not interactive; showing events without prompting.)\n")

    for i, (event, cal_id, label) in enumerate(results, 1):
        print(f"[{i}/{len(results)}]")
        print(format_event(event, label if show_calendar else None))

        if interactive:
            current = busy_label(event)
            other = "Free" if current == "Busy" else "Busy"
            try:
                answer = input(
                    f"Currently {current}. Change to {other}? [y/N/q to quit] "
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\nStopped.")
                return
            if answer == "q":
                print("Stopped.")
                return
            if answer in ("y", "yes"):
                try:
                    updated = set_busy_free(service, cal_id, event, other)
                    print(f"  -> Updated: now {busy_label(updated)}")
                except HttpError as err:
                    print(f"  -> Could not update this event: {err}")
        print("-" * 40)


def format_event(event, calendar_label=None):
    lines = [
        f"Title:    {event.get('summary', '(no title)')}",
        f"Start:    {event['start'].get('dateTime', event['start'].get('date'))}",
        f"End:      {event['end'].get('dateTime', event['end'].get('date'))}",
        f"Show as:  {busy_label(event)}",
    ]
    if calendar_label:
        lines.append(f"Calendar: {calendar_label}")
    if event.get("location"):
        lines.append(f"Location: {event['location']}")
    if event.get("htmlLink"):
        lines.append(f"Link:     {event['htmlLink']}")
    return "\n".join(lines)


def main():
    global DEBUG
    parser = argparse.ArgumentParser(
        description="Print Google Calendar events matching a title."
    )
    parser.add_argument("title", nargs="?", help="Event title to search for")
    parser.add_argument("--exact", action="store_true",
                        help="Require an exact (case-insensitive) title match")
    parser.add_argument("--calendar", default="primary",
                        help="Calendar ID (default: primary)")
    parser.add_argument("--all-calendars", action="store_true",
                        help="Search every calendar the account can see")
    parser.add_argument("--list-calendars", action="store_true",
                        help="List visible calendars and exit")
    parser.add_argument("--days-back", type=int, default=0,
                        help="Days in the past to search (default: 0, i.e. from now)")
    parser.add_argument("--days-ahead", type=int, default=365,
                        help="Days in the future to search (default: 365)")
    parser.add_argument("--debug", action="store_true",
                        help="Print verbose diagnostics to stderr")
    args = parser.parse_args()
    DEBUG = args.debug

    if not args.title and not args.list_calendars:
        parser.error("a title is required (or use --list-calendars)")

    try:
        service = get_service()

        if args.list_calendars:
            print_calendars(list_calendars(service))
            return

        now = dt.datetime.now(dt.timezone.utc)
        time_min = (now - dt.timedelta(days=args.days_back)).isoformat()
        time_max = (now + dt.timedelta(days=args.days_ahead)).isoformat()
        needle = normalize(args.title)

        dbg(f"Query: {args.title!r} -> normalized {needle!r}; exact={args.exact}")
        dbg(f"Time window: {time_min}  ->  {time_max}")

        all_cals = list_calendars(service)
        if DEBUG:
            print_calendars(all_cals, file=sys.stderr)

        if args.all_calendars:
            targets = [(c["id"], c.get("summary", c["id"])) for c in all_cals]
        else:
            targets = [(args.calendar, args.calendar)]
            try:
                info = service.calendars().get(calendarId=args.calendar).execute()
                dbg(f"Resolved calendar {args.calendar!r} -> id={info['id']!r}, "
                    f"summary={info.get('summary')!r}, tz={info.get('timeZone')}")
                targets = [(args.calendar, info.get("summary", args.calendar))]
            except HttpError as err:
                sys.exit(
                    f"Can't access calendar {args.calendar!r}: {err}\n"
                    "Run with --list-calendars to see valid IDs."
                )

        results = []  # (event, calendar_id, calendar_label)
        for cal_id, label in targets:
            dbg(f"Fetching events from {label!r} ({cal_id})...")
            try:
                events = fetch_events(service, cal_id, time_min, time_max)
            except HttpError as err:
                print(f"Skipping calendar {label!r}: {err}", file=sys.stderr)
                continue
            if DEBUG:
                diagnose(events, needle, args.title, label)
            for e in events:
                if matches(e, needle, args.exact):
                    results.append((e, cal_id, label))

    except HttpError as err:
        sys.exit(f"Google Calendar API error: {err}")

    results.sort(key=lambda r: event_start(r[0]))

    if not results:
        print(f'No events found matching "{args.title}".')
        if not DEBUG:
            print("Re-run with --debug for diagnostics, or try --all-calendars.")
        return

    print(f'Found {len(results)} event(s) matching "{args.title}":\n')
    review_events(service, results, args.all_calendars)


if __name__ == "__main__":
    main()
