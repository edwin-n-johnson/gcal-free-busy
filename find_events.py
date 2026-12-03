#!/usr/bin/env python3
"""
Search your Google Calendar for events whose title matches a given string,
then step through each match and apply a command to it, asking you first:

  free-busy        show the event's Busy/Free flag and offer to flip it
  move             offer to move the event to a different calendar
  color            offer to change the event's color (e.g. Blueberry, Flamingo)
  list-calendars   just list the calendars you can see (takes no title)

Setup:
  1. pip install google-api-python-client google-auth-httplib2 google-auth-oauthlib
  2. Enable the Google Calendar API in Google Cloud Console, create an OAuth
     client ID of type "Desktop app", and save it as credentials.json next to
     this script.
  3. Run the script. The first run opens a browser to authorize access and
     saves token.json. The script needs permission to edit events; if an
     older read-only token.json exists, it is replaced and you will be asked
     to authorize again.

Usage:  python find_events.py COMMAND TITLE [options]

  python find_events.py free-busy "Team Standup"
  python find_events.py free-busy "standup" --exact
  python find_events.py move "standup" --to "Work"
  python find_events.py move "standup"              # pick the destination from a list
  python find_events.py color "standup" --color Blueberry
  python find_events.py color "standup" --color default   # back to the calendar's color
  python find_events.py free-busy "dentist" --days-back 30 --days-ahead 90
  python find_events.py free-busy "review" --calendar work@example.com
  python find_events.py free-busy "standup" --all-calendars
  python find_events.py free-busy "standup" --debug   # verbose diagnostics (stderr)
  python find_events.py list-calendars                # no title needed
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

# Full calendar scope: lets us list calendars (for list-calendars /
# --all-calendars) AND edit events (to change Busy/Free).
SCOPES = ["https://www.googleapis.com/auth/calendar"]

# Google Calendar's named event colors (the API only exposes these as colorId 1-11).
EVENT_COLORS = {
    "Lavender": "1",
    "Sage": "2",
    "Grape": "3",
    "Flamingo": "4",
    "Banana": "5",
    "Tangerine": "6",
    "Peacock": "7",
    "Graphite": "8",
    "Blueberry": "9",
    "Basil": "10",
    "Tomato": "11",
}
COLOR_NAMES_BY_ID = {v: k for k, v in EVENT_COLORS.items()}
DEFAULT_COLOR_LABEL = "Calendar default"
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
    """Return every calendar the account can see (including hidden/unselected), sorted by name."""
    calendars, page_token = [], None
    while True:
        resp = service.calendarList().list(
            pageToken=page_token, showHidden=True
        ).execute()
        calendars.extend(resp.get("items", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            # Alphabetical (case-insensitive) by name, so every listing is sorted.
            calendars.sort(key=lambda c: c.get("summary", c["id"]).casefold())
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
            "different calendar (try --all-calendars or the list-calendars command).")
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


def color_label(event):
    """Human-readable name of the event's color."""
    color_id = event.get("colorId")
    if not color_id:
        return DEFAULT_COLOR_LABEL
    return COLOR_NAMES_BY_ID.get(color_id, f"Unknown (colorId {color_id})")


def resolve_color(name):
    """Map a user-supplied color name to (display_name, colorId or None)."""
    wanted = name.strip().casefold()
    if wanted == "default":
        return DEFAULT_COLOR_LABEL, None
    for display, color_id in EVENT_COLORS.items():
        if display.casefold() == wanted:
            return display, color_id
    return None


def set_busy_free(service, calendar_id, event, new_label):
    """Patch the event's transparency and return the updated event."""
    new_value = "transparent" if new_label == "Free" else "opaque"
    dbg(f"Patching event {event['id']} on {calendar_id!r}: transparency={new_value}")
    return service.events().patch(
        calendarId=calendar_id,
        eventId=event["id"],
        body={"transparency": new_value},
    ).execute()


def cmd_free_busy(service, event, cal_id, label, ctx):
    """Command: flip Busy/Free. Returns (prompt, apply_fn) or (None, skip_reason)."""
    current = busy_label(event)
    other = "Free" if current == "Busy" else "Busy"

    def apply():
        updated = set_busy_free(service, cal_id, event, other)
        return f"Updated: now {busy_label(updated)}"

    return f"Currently {current}. Change to {other}?", apply


def cmd_move(service, event, cal_id, label, ctx):
    """Command: move the event to the chosen destination calendar."""
    dest = ctx["destination"]
    if cal_id == dest["id"]:
        return None, f"already on '{dest['summary']}'"
    event_type = event.get("eventType", "default")
    if event_type != "default":
        return None, f"'{event_type}' events can't be moved between calendars"

    notes = []
    if event.get("recurringEventId"):
        notes.append("recurring instance")
    if event.get("organizer") and not event["organizer"].get("self"):
        notes.append("you're not the organizer; this may fail")
    note_str = f" ({'; '.join(notes)})" if notes else ""

    def apply():
        dbg(f"Moving event {event['id']} from {cal_id!r} to {dest['id']!r}")
        service.events().move(
            calendarId=cal_id, eventId=event["id"], destination=dest["id"]
        ).execute()
        return f"Moved to '{dest['summary']}'"

    return f"Move from '{label}' to '{dest['summary']}'?{note_str}", apply


def cmd_color(service, event, cal_id, label, ctx):
    """Command: change the event's color to the chosen named color."""
    target_name, target_id = ctx["color"]
    if (event.get("colorId") or None) == target_id:
        return None, f"already {target_name}"

    def apply():
        dbg(f"Patching event {event['id']} on {cal_id!r}: colorId={target_id}")
        # colorId=None sends JSON null, which clears the color back to default.
        updated = service.events().patch(
            calendarId=cal_id, eventId=event["id"], body={"colorId": target_id}
        ).execute()
        return f"Updated: now {color_label(updated)}"

    return f"Currently {color_label(event)}. Change to {target_name}?", apply


COMMANDS = {"free-busy": cmd_free_busy, "move": cmd_move, "color": cmd_color}


def choose_destination(calendars, to_arg):
    """Resolve the destination calendar from --to, or ask the user to pick one."""
    writable = [c for c in calendars if c.get("accessRole") in ("owner", "writer")]
    if not writable:
        sys.exit("No writable calendars found to move events to.")

    if to_arg:
        wanted = to_arg.casefold()
        found = [c for c in writable if c["id"].casefold() == wanted]
        if not found:
            found = [c for c in writable if c.get("summary", "").casefold() == wanted]
        if not found:
            found = [c for c in writable
                     if wanted in c.get("summary", "").casefold()
                     or wanted in c["id"].casefold()]
        if len(found) == 1:
            return {"id": found[0]["id"], "summary": found[0].get("summary", found[0]["id"])}
        reason = "matches more than one calendar" if found else "matches no writable calendar"
        print(f"--to {to_arg!r} {reason}.", file=sys.stderr)
        print_calendars(found or writable, file=sys.stderr)
        sys.exit(1)

    if not sys.stdin.isatty():
        sys.exit("Specify a destination with --to when input is not interactive.")

    print("Move matching events to which calendar?")
    for i, c in enumerate(writable, 1):
        print(f"  {i}. {c.get('summary', c['id'])}  ({c['id']})")
    while True:
        try:
            choice = input("Enter a number (or q to cancel): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            sys.exit("\nCancelled.")
        if choice == "q":
            sys.exit("Cancelled.")
        if choice.isdigit() and 1 <= int(choice) <= len(writable):
            c = writable[int(choice) - 1]
            return {"id": c["id"], "summary": c.get("summary", c["id"])}
        print("Invalid choice.")


def review_events(service, results, show_calendar, command, ctx):
    """Step through every matching event, asking before applying the command."""
    interactive = sys.stdin.isatty()
    if not interactive:
        print("(stdin is not interactive; showing events without prompting.)\n")

    for i, (event, cal_id, label) in enumerate(results, 1):
        print(f"[{i}/{len(results)}]")
        print(format_event(event, label if show_calendar else None))

        if interactive:
            question, action = command(service, event, cal_id, label, ctx)
            if question is None:
                print(f"  (skipped: {action})")
            else:
                try:
                    answer = input(f"{question} [y/N/q to quit] ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print("\nStopped.")
                    return
                if answer == "q":
                    print("Stopped.")
                    return
                if answer in ("y", "yes"):
                    try:
                        print(f"  -> {action()}")
                    except HttpError as err:
                        print(f"  -> Could not update this event: {err}")
        print("-" * 40)


def format_event(event, calendar_label=None):
    lines = [
        f"Title:    {event.get('summary', '(no title)')}",
        f"Start:    {event['start'].get('dateTime', event['start'].get('date'))}",
        f"End:      {event['end'].get('dateTime', event['end'].get('date'))}",
        f"Show as:  {busy_label(event)}",
        f"Color:    {color_label(event)}",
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
    parser.add_argument("command", choices=sorted(COMMANDS) + ["list-calendars"],
                        help="What to do with each matching event "
                             "(or list-calendars to just show your calendars)")
    parser.add_argument("title", nargs="?",
                        help="Event title to search for (not needed for list-calendars)")
    parser.add_argument("--to",
                        help="Destination calendar (ID or name) for the move command")
    parser.add_argument("--color",
                        help="Color name for the color command: "
                             + ", ".join(EVENT_COLORS) + ", or default")
    parser.add_argument("--exact", action="store_true",
                        help="Require an exact (case-insensitive) title match")
    parser.add_argument("--calendar", default="primary",
                        help="Calendar ID (default: primary)")
    parser.add_argument("--all-calendars", action="store_true",
                        help="Search every calendar the account can see")
    parser.add_argument("--days-back", type=int, default=0,
                        help="Days in the past to search (default: 0, i.e. from now)")
    parser.add_argument("--days-ahead", type=int, default=365,
                        help="Days in the future to search (default: 365)")
    parser.add_argument("--debug", action="store_true",
                        help="Print verbose diagnostics to stderr")
    args = parser.parse_args()
    DEBUG = args.debug

    if args.command != "list-calendars" and not args.title:
        parser.error(f"a title is required for the {args.command} command")
    if args.to and args.command != "move":
        parser.error("--to only applies to the move command")
    if args.color and args.command != "color":
        parser.error("--color only applies to the color command")

    ctx = {}
    if args.command == "color":
        if not args.color:
            parser.error("the color command requires --color "
                         f"({', '.join(EVENT_COLORS)}, or default)")
        resolved = resolve_color(args.color)
        if not resolved:
            parser.error(f"unknown color {args.color!r}. Valid colors: "
                         f"{', '.join(EVENT_COLORS)}, default")
        ctx["color"] = resolved

    try:
        service = get_service()

        if args.command == "list-calendars":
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
                targets = [(info["id"], info.get("summary", args.calendar))]
            except HttpError as err:
                sys.exit(
                    f"Can't access calendar {args.calendar!r}: {err}\n"
                    "Run the list-calendars command to see valid IDs."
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

    if args.command == "move":
        ctx["destination"] = choose_destination(all_cals, args.to)
        dbg(f"Move destination: {ctx['destination']}")
        print()

    try:
        review_events(service, results, args.all_calendars,
                      COMMANDS[args.command], ctx)
    except HttpError as err:
        sys.exit(f"Google Calendar API error: {err}")


if __name__ == "__main__":
    main()
