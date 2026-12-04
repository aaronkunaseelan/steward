"""Deterministic checks that a Today message does not restate a fact the state contradicts.

Only the six shapes the owner has seen go wrong are checked; each is a short regex over
the visible text, so a wording the model invents is never guessed at.
"""
from calendar import monthrange
from datetime import date, datetime, time, timedelta
import json
import re

from . import messages
from .calendar_b import deadlines
from .memory import local_day
from .settings import local_zone
from .timing import planning_end

WEEKDAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')

NO_FINDS = re.compile(r'\bno (?:new )?finds\b', re.I)
FINDS_COUNT = re.compile(r'\b(\d+) finds? tonight\b', re.I)
AHEAD = re.compile(r"Can['’]t see: calendar after (" + '|'.join(WEEKDAYS) + r')\b')
AHEAD_DATED = re.compile(r"Can['’]t see: calendar after (\d{4}-\d{2}-\d{2}|\d{1,2} (?:"
                         + '|'.join(MONTHS) + r')(?: \d{4})?)\b')
NO_MEETINGS = re.compile(r'no[- ]meetings', re.I)
DUE = re.compile(r'\bdue (' + '|'.join(WEEKDAYS) + r')(?: (\d{1,2}))?\b')
PAST_TENSE = re.compile(r'\b(?:was|were|overdue|past)\b', re.I)
NOT_ON_CALENDAR = re.compile(r'\bnot (?:yet )?on (?:your |the )?calendar\b', re.I)
ACTIVITY_NEARBY = timedelta(minutes=30)
SEE = re.compile(r"^Can['’]t see")
LIMIT = re.compile(r"^(?:Can['’]t see|Not placed)")
DAY_TIME = re.compile(r'\b(' + '|'.join(WEEKDAYS) + r') (\d{1,2}):(\d{2})\b')
TODAY_TIME = re.compile(r'\b(\d{1,2}):(\d{2}) today\b|\btoday (\d{1,2}):(\d{2})\b', re.I)
LINKED_END = re.compile(r'\]\([^)\s]+\)\s*$')


def refusals(db, text, now):
    """Every contradiction the message contains, in the order the owner reads them."""
    from .notify import render
    _, visible = render(db, text, now)
    groups = [[line.strip() for line in block.split('\n') if line.strip()]
              for block in re.split(r'\n[ \t]*\n', visible)]
    groups = [group for group in groups if group]
    found = (finds(db, visible, now) + coverage(db, visible, now) + meetings(db, groups, now)
             + due_tense(db, groups, now) + timed(db, visible, now) + limits(text, groups))
    return list(dict.fromkeys(found))


def sense(db, name):
    """The latest reading only: an old row is not what the message would have said."""
    row = db.execute('SELECT status, payload FROM senses WHERE name=? ORDER BY id DESC LIMIT 1',
                     (name,)).fetchone()
    if row is None:
        return None
    return dict(status=row[0], data=json.loads(row[1]).get('data') or {})


def at(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=local_zone())


def day_of(value):
    parsed = at(value)
    return local_day(parsed) if parsed is not None else None


def weekday_date(now, name):
    today = local_day(now)
    return today + timedelta(days=(WEEKDAYS.index(name) - today.weekday()) % 7)


def month_date(today, number, name):
    """The day number in this, last or next month whose weekday is the one named; None if none is."""
    for months in (0, -1, 1):
        year, month = divmod(today.year * 12 + today.month - 1 + months, 12)
        if number <= monthrange(year, month + 1)[1]:
            found = date(year, month + 1, number)
            if found.weekday() == WEEKDAYS.index(name):
                return found
    return None


def stated_date(today, text):
    """'2028-11-27', '27 Nov 2028' or '27 Nov' (its next occurrence); None when it is no real date."""
    try:
        if '-' in text:
            return date.fromisoformat(text)
        number, name, *year = text.split()
        month = MONTHS.index(name) + 1
        if year:
            return date(int(year[0]), month, int(number))
        found = date(today.year, month, int(number))
        return found if found >= today else date(today.year + 1, month, int(number))
    except ValueError:
        return None


def finds(db, visible, now):
    sent = messages.finds_since(db, messages.evening_cutoff(now))
    waiting = messages.queued(db)
    say = f'finds: {len(sent)} sent since 18:00 yesterday, {waiting} waiting; say that'
    if NO_FINDS.search(visible) and (sent or waiting):
        return [say]
    if any(int(count) not in (waiting, waiting + len(sent)) for count in FINDS_COUNT.findall(visible)):
        return [say]
    return []


def coverage(db, visible, now):
    days = [weekday_date(now, name) for name in AHEAD.findall(visible)]
    found = []
    dated = [day for day in (stated_date(local_day(now), text) for text in AHEAD_DATED.findall(visible))
             if day is not None]
    if dated:
        end = planning_end(now, local_zone(), deadlines(db, now))
        found = [f'coverage: the calendar beyond the planning window (ends {end:%a %d %b %Y}) '
                 'is not an unknown; drop the line' for day in dated if day > end.date()]
        days += [day for day in dated if day <= end.date()]
    reading = sense(db, 'calendars')
    if reading is None or reading['status'] != 'ok':
        return found
    ahead = reading['data'].get('ahead') or {}
    until = day_of(ahead.get('to')) if ahead.get('status') == 'ok' else None
    if until is None:
        return found
    return found + [f"coverage: Ahead already covers the calendar through {ahead['to']}; "
                    'say what it covers instead'
                    for day in days if until > day + timedelta(days=1)]


def meetings(db, groups, now):
    reading = sense(db, 'calendars')
    if reading is None or reading['status'] != 'ok':
        return []
    blocks = {row[0] for row in db.execute('SELECT DISTINCT event_key FROM blocks')}
    events = reading['data'].get('events') or []
    found = []
    for group in groups:
        label = group[0]
        if not NO_MEETINGS.search(label):
            continue
        named = next((name for name in WEEKDAYS if re.search(r'\b' + name + r'\b', label)), None)
        day = weekday_date(now, named) if named else (
            local_day(now) if re.search(r'\btoday\b', label, re.I) else None)
        if day is None:
            continue
        busy = [e for e in events
                if isinstance(e.get('start'), dict) and 'dateTime' in e['start']
                and day_of(e['start']['dateTime']) == day
                and e.get('transparency') != 'transparent'
                and (e.get('event_key') is None or e['event_key'] not in blocks)
                and not NO_MEETINGS.search(e.get('summary') or '')]
        if busy:
            found.append(f'no meetings: {len(busy)} timed event(s) on {day:%a %d %b}; name them')
    return found


def due_tense(db, groups, now):
    reading = sense(db, 'gsd')
    dues = ([item.get('due_at') for key in ('deadlines', 'horizon_deadlines')
             for item in (reading['data'].get(key) or [])]
            if reading is not None and reading['status'] == 'ok' else [])
    found = []
    for line in [line for group in groups for line in group]:
        match = DUE.search(line)
        if match is None or PAST_TENSE.search(line):
            continue
        name, number = match[1], match[2]
        if number:
            resolved = month_date(local_day(now), int(number), name)
            if resolved is not None and resolved < local_day(now):
                found.append(f"due {name}: the deadline was {resolved:%a %d %b}; "
                             "say 'was due' or 'overdue'")
            continue
        past = [due for due in (at(value) for value in dues)
                if due is not None and local_day(due).weekday() == WEEKDAYS.index(name) and due < now]
        upcoming = weekday_date(now, name)
        if past and not [due for due in (day_of(value) for value in dues) if due == upcoming]:
            found.append(f"due {name}: the deadline was {max(past):%a %d %b}; "
                         "say 'was due' or 'overdue'")
    return found


def timed(db, visible, now):
    """A stated '<Weekday> HH:MM' or 'HH:MM today' must be an event start, an item's due time
    or an activity Garmin logged nearby."""
    calendar, gsd, health = sense(db, 'calendars'), sense(db, 'gsd'), sense(db, 'health')
    if not (calendar and gsd and calendar['status'] == gsd['status'] == 'ok'):
        return []
    ahead = calendar['data'].get('ahead') or {}
    starts = [e['start'].get('dateTime') for e in (calendar['data'].get('events') or []) + (ahead.get('events') or [])
              if isinstance(e.get('start'), dict)]
    dues = [item.get('due_at') for key in ('deadlines', 'horizon_deadlines')
            for item in (gsd['data'].get(key) or [])]
    zone = local_zone()
    known = {(local.date(), local.hour, local.minute)
             for local in (moment.astimezone(zone)
                           for moment in (at(value) for value in starts + dues) if moment is not None)}
    # A logged session is a real time even though no calendar holds it. An unread health sense only
    # removes this grounding; the calendar and gsd match above still applies.
    logged = ((health['data'].get('week') or []) + [health['data'].get('last_activity')]
              if health and health['status'] == 'ok' else [])
    activities = [moment for moment in (at(entry.get('start')) for entry in logged
                                        if isinstance(entry, dict)) if moment is not None]
    activities = [moment.astimezone(zone) for moment in activities]

    def grounded(day, hour, minute):
        if (day, hour, minute) in known:
            return True
        stated_at = datetime.combine(day, time(hour, minute), zone)
        return any(activity.date() == day and abs(activity - stated_at) <= ACTIVITY_NEARBY
                   for activity in activities)

    found = []
    for line in [line.strip() for line in visible.split('\n') if not LIMIT.match(line.strip())]:
        if PAST_TENSE.search(line):  # a weekday resolves forward; a past event is not checked
            continue
        if NOT_ON_CALENDAR.search(line):  # the line itself says no sense carries that time
            continue
        stated = [(weekday_date(now, m[1]), int(m[2]), int(m[3])) for m in DAY_TIME.finditer(line)]
        stated += [(local_day(now), int(m[1] or m[3]), int(m[2] or m[4])) for m in TODAY_TIME.finditer(line)]
        found += [f'timed: {day:%a %d %b} {hour:02d}:{minute:02d} matches no calendar event or gsd item; '
                  'drop or correct it' for day, hour, minute in stated if not grounded(day, hour, minute)]
    return found


def limits(text, groups):
    if not groups:
        return []
    last = len(groups) - 1
    raw = [line for line in text.strip().split('\n') if line.strip()]
    if len(groups[last]) == 1 and raw and LINKED_END.search(raw[-1]):
        # The closing finds / Your list line is a link, not a limit.
        last -= 1
    found = []
    for index, group in enumerate(groups):
        for line in group:
            if LIMIT.match(line) and index != last:
                found.append(f'limits: "{line}" belongs only in the last group '
                             f'({index + 1} of {len(groups)})')
    unseen = [line for group in groups for line in group if SEE.match(line)]
    if len(unseen) > 1:
        found.append("limits: at most one \"Can't see\" line; merge them into one")
    return found
