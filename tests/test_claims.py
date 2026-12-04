"""A Today message may not restate structured facts the state contradicts."""
from fixture_mind import use_settings
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from steward import jobs, senses
from steward.notify import notify
from steward.state import StateError, writer

LIST = '[Your list](https://finds.example.test/your-list)'


class ClaimTests(unittest.TestCase):
    def setUp(self):
        use_settings(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = datetime(2026, 10, 20, 4, tzinfo=timezone.utc)  # Tue 07:00 Athens

    def store(self, name):
        return writer(Path(self.tmp.name) / name, initialize=True)

    def seed(self, db, name, data, at=None):
        at = at or self.now
        senses.save(db, {name: dict(status='ok', data=data)}, at, jobs.change(db, 'tick', at, 'tick'))

    def sent_find(self, db):
        cid = jobs.change(db, 'notify', self.now, 'model')
        db.execute("INSERT INTO outbox(id,change_id,topic,text,state,message_id,sent_at,delivery) "
                   "VALUES ('find-1',?,'Finds','Synthetic find one','sent',1,?,'immediate')",
                   (cid, self.now.isoformat()))

    def pending_finds(self, db, count):
        cid = jobs.change(db, 'notify', self.now, 'model')
        for number in range(count):
            db.execute("INSERT INTO outbox(id,change_id,topic,text,state,delivery) "
                       "VALUES (?,?,'Finds','Synthetic find','pending','digest')",
                       (f'pending-{number}', cid))

    def today_rows(self, db):
        return db.execute("SELECT count(*) FROM outbox WHERE topic='Today'").fetchone()[0]

    def refused(self, db, text, **options):
        options.setdefault('actor', 'model')
        options.setdefault('moment', 'orientation')
        with self.assertRaises(StateError) as caught:
            notify(db, 'Today', text, sender=lambda *a, **k: 1, now=self.now, **options)
        return str(caught.exception)

    def accepted(self, db, text, **options):
        options.setdefault('actor', 'model')
        notify(db, 'Today', text, sender=lambda *a, **k: 1, now=self.now, **options)

    def test_no_finds_refused_after_a_sent_find(self):
        text = 'Synopsis\n\nNo finds tonight · ' + LIST
        with self.store('sent') as st:
            self.sent_find(st.db)
            reason = self.refused(st.db, text)
            self.assertIn('claim check: finds', reason)
            self.assertEqual(self.today_rows(st.db), 0)
        with self.store('empty') as st:
            self.accepted(st.db, text, moment='orientation')
            self.assertEqual(self.today_rows(st.db), 1)

    def test_finds_count_must_match(self):
        with self.store('waiting') as st:
            self.pending_finds(st.db, 2)
            self.assertIn('claim check: finds', self.refused(st.db, 'Synopsis\n\n3 finds tonight'))
            self.assertEqual(self.today_rows(st.db), 0)
            self.accepted(st.db, 'Synopsis\n\n2 finds tonight')
            self.assertEqual(self.today_rows(st.db), 1)
            # Counts that are not tonight's finds (a job's history, another day) are not this claim.
            self.accepted(st.db, 'Removed the live-events job: 0 finds in 9 runs\n\n4 finds Mon, from your saves')
            self.assertEqual(self.today_rows(st.db), 2)

    def test_cant_see_calendar_refused_when_ahead_covers_it(self):
        events = []
        with self.store('covered') as st:
            self.seed(st.db, 'calendars', dict(events=events, ahead=dict(
                status='ok', day='2026-10-20', **{'from': '2026-10-23T00:00:00+03:00',
                'to': '2028-10-01T00:00:00+03:00'})))
            reason = self.refused(st.db, "Can't see: calendar after Mon.")
            self.assertIn('claim check: coverage', reason)
            self.assertIn('2028-10-01', reason)
            self.assertEqual(self.today_rows(st.db), 0)
        with self.store('failed_ahead') as st:
            self.seed(st.db, 'calendars', dict(events=events, ahead=dict(
                status='failed', day='2026-10-20', reason='read failed')))
            self.accepted(st.db, "Can't see: calendar after Mon.")
            self.assertEqual(self.today_rows(st.db), 1)

    def test_cant_see_calendar_refused_beyond_the_planning_window(self):
        # The 24-month sync horizon is not an unknown (F-181: day close 28 Nov 2026).
        with self.store('horizon') as st:
            self.seed(st.db, 'calendars', dict(events=[], ahead=dict(
                status='ok', day='2026-10-20', **{'from': '2026-10-23T00:00:00+03:00',
                'to': '2028-10-20T00:00:00+03:00'})))
            for stated in ('27 Nov 2028', '2028-11-27', '27 Sep'):
                reason = self.refused(st.db, f"Can't see: calendar after {stated}.")
                self.assertIn('claim check: coverage: the calendar beyond the planning window (ends ', reason)
                self.assertIn(') is not an unknown; drop the line', reason)
            self.assertEqual(self.today_rows(st.db), 0)
        with self.store('no_sense') as st:
            self.assertIn('beyond the planning window',
                          self.refused(st.db, "Can't see: calendar after 27 Nov 2028."))

    def test_cant_see_calendar_dated_inside_the_planning_window(self):
        inside = (self.now + timedelta(days=1)).strftime('%d %b %Y')  # 21 Oct 2026
        with self.store('failed_ahead') as st:
            self.seed(st.db, 'calendars', dict(events=[], ahead=dict(
                status='failed', day='2026-10-20', reason='read failed')))
            self.accepted(st.db, f"Can't see: calendar after {inside}.")
            self.accepted(st.db, "Can't see: calendar after 2026-10-21.")
            self.accepted(st.db, "Can't see: calendar after 31 Feb 2030.")  # not a date: not this claim
            self.assertEqual(self.today_rows(st.db), 3)
        with self.store('covered') as st:
            self.seed(st.db, 'calendars', dict(events=[], ahead=dict(
                status='ok', day='2026-10-20', **{'from': '2026-10-23T00:00:00+03:00',
                'to': '2028-10-01T00:00:00+03:00'})))
            self.assertIn('2028-10-01', self.refused(st.db, f"Can't see: calendar after {inside}."))

    def event(self, start, summary, transparency=None, event_key=None, all_day=False):
        moment = dict(dateTime=start) if not all_day else dict(date=start)
        end = (datetime.fromisoformat(start) + timedelta(hours=1)).isoformat()
        return dict(calendar='schedule', id=start + summary, start=moment,
                    end=dict(dateTime=end) if not all_day else dict(date=start),
                    all_day=all_day, transparency=transparency, summary=summary,
                    status='confirmed', eventType='default', event_key=event_key)

    def test_no_meetings_day_refused_over_an_opaque_meeting(self):
        monday = '2026-10-26T'
        marker = self.event(monday + '09:00:00+02:00', 'No meetings', all_day=False)
        opaque = self.event(monday + '14:30:00+02:00', 'Synthetic appointment')
        block = self.event(monday + '11:00:00+02:00', 'movement', transparency='transparent', event_key='block-key')
        text = 'Mon · no-meetings day\n\nClosing line'
        with self.store('busy') as st:
            self.seed(st.db, 'calendars', dict(events=[marker, opaque, block]))
            reason = self.refused(st.db, text)
            self.assertIn('claim check: no meetings', reason)
            self.assertIn('1', reason)
            self.assertEqual(self.today_rows(st.db), 0)
        with self.store('clear') as st:
            self.seed(st.db, 'calendars', dict(events=[marker, block]))
            cid = jobs.change(st.db, 'block choose', self.now, 'owner')
            st.db.execute("INSERT INTO blocks(event_key,version,change_id,demand,state,payload) "
                          "VALUES ('block-key',1,?,'movement','applied','{}')", (cid,))
            self.accepted(st.db, text)

    def test_bare_weekday_due_refused_for_past_deadline(self):
        saturday = datetime(2026, 10, 24, 9, tzinfo=timezone.utc)
        self.now = saturday
        with self.store('due') as st:
            self.seed(st.db, 'gsd', dict(deadlines=[dict(id='dcr', title='DCR comments', state='ready',
                                                        next_actor='me', due_at='2026-10-22T02:00:00+03:00')],
                                        horizon_deadlines=[]))
            reason = self.refused(st.db, 'DCR comments: due Thu, still open')
            self.assertIn('claim check: due Thu', reason)
            self.assertIn('Thu 22 Oct', reason)
            self.assertEqual(self.today_rows(st.db), 0)
            self.accepted(st.db, 'DCR comments: was due Thu 19')
            self.assertEqual(self.today_rows(st.db), 1)
            self.refused(st.db, 'DCR comments: due Thu 22, still open')
            self.assertEqual(self.today_rows(st.db), 1)
            # A day number still ahead this month (or next) is a future deadline: 19 Nov is a Thursday.
            self.accepted(st.db, 'AWS review: due Thu 19, still open')
            self.assertEqual(self.today_rows(st.db), 2)

    def test_stated_time_must_be_an_event_or_item(self):
        # F-181: the 1 Dec 2026 day close said 'Fievos Thu 11:15'; the time was an emailed offer,
        # not on the calendar.
        text = 'Hiring: Fievos Thu 11:15'
        other = self.event('2026-10-22T16:15:00+03:00', 'Synthetic interview')
        with self.store('none') as st:
            self.seed(st.db, 'calendars', dict(events=[other]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.assertIn('claim check: timed: Thu 22 Oct 11:15 matches no calendar event or gsd item; '
                          'drop or correct it', self.refused(st.db, text))
            self.assertEqual(self.today_rows(st.db), 0)
            # A bare time and a limit line are not this claim.
            self.accepted(st.db, "Lunch at 12:30\n\nNot placed: writing Thu 11:15")
            # A past event resolves to the next weekday; past tense is not checked.
            self.accepted(st.db, "Fievos was Thu 11:15")
        with self.store('event') as st:
            block = self.event('2026-10-22T08:15:00+00:00', 'Synthetic interview',
                               transparency='transparent', event_key='block-key')
            self.seed(st.db, 'calendars', dict(events=[other, block]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.accepted(st.db, text)
        with self.store('item') as st:
            self.seed(st.db, 'calendars', dict(events=[other]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[dict(
                id='hire', title='Synthetic call', state='ready', next_actor='me',
                due_at='2026-10-22T11:15:00+03:00')]))
            self.accepted(st.db, text)

    def test_stated_time_grounded_by_a_logged_activity(self):
        # F-181: the 1 Dec day close said 'strength + cycling ~15:00 today'; Garmin logged 15:01 EET.
        text = 'Movement: strength + cycling ~15:00 today'
        session = dict(start='2026-10-20T12:01:00+00:00', type='strength_training', duration_s=1800)
        with self.store('logged') as st:
            self.seed(st.db, 'calendars', dict(events=[]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.seed(st.db, 'health', dict(week=[session], last_activity=session))
            self.accepted(st.db, text)
            self.assertIn('claim check: timed: Tue 20 Oct 17:00',
                          self.refused(st.db, 'Movement: strength ~15:00 today\n\nCycling ~17:00 today'))
        with self.store('last_only') as st:
            self.seed(st.db, 'calendars', dict(events=[]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.seed(st.db, 'health', dict(week=[], last_activity=session))
            self.accepted(st.db, text)
        with self.store('no_activity') as st:
            self.seed(st.db, 'calendars', dict(events=[]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.seed(st.db, 'health', dict(week=[], last_activity=None))
            self.assertIn('claim check: timed: Tue 20 Oct 15:00', self.refused(st.db, text))
            self.assertEqual(self.today_rows(st.db), 0)
            # 16:00 local is over 30 minutes from 15:00: not a grounding.
            far = dict(session, start='2026-10-20T13:00:00+00:00')
            self.seed(st.db, 'health', dict(week=[far], last_activity=far))
            self.assertIn('claim check: timed: Tue 20 Oct 15:00', self.refused(st.db, text))

    def test_stated_time_checked_when_health_is_unknown(self):
        activity = dict(start='2026-10-20T12:01:00+00:00', type='strength_training', duration_s=1800)
        with self.store('unknown') as st:
            self.seed(st.db, 'calendars', dict(events=[]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.seed(st.db, 'health', dict(week=[activity], last_activity=activity))
            senses.save(st.db, {'health': dict(status='unknown', reason='read failed')}, self.now,
                        jobs.change(st.db, 'tick', self.now, 'tick'))
            self.assertIn('claim check: timed: Tue 20 Oct 15:00',
                          self.refused(st.db, 'Movement: strength ~15:00 today'))
        with self.store('calendar') as st:
            # The calendar still grounds it.
            self.seed(st.db, 'calendars', dict(events=[self.event('2026-10-20T12:00:00+00:00',
                                                                  'Synthetic session')]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            senses.save(st.db, {'health': dict(status='unknown', reason='read failed')}, self.now,
                        jobs.change(st.db, 'tick', self.now, 'tick'))
            self.accepted(st.db, 'Movement: strength ~15:00 today')

    def test_stated_time_skipped_when_the_line_says_not_on_the_calendar(self):
        # F-181: 'Fievos Thu 11:15: not on your calendar yet' (an emailed offer) is not a contradiction.
        with self.store('offer') as st:
            self.seed(st.db, 'calendars', dict(events=[]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.accepted(st.db, 'Fievos Thu 11:15: not on your calendar yet')
            self.accepted(st.db, 'Fievos Thu 11:15: not on the calendar')
            self.assertIn('claim check: timed: Thu 22 Oct 11:15',
                          self.refused(st.db, 'Fievos Thu 11:15: nothing booked yet'))

    def test_stated_time_today(self):
        today = self.event('2026-10-20T13:15:00+03:00', 'Synthetic interview')
        with self.store('today') as st:
            self.seed(st.db, 'calendars', dict(events=[today]))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.accepted(st.db, 'Hiring: Kamto 13:15 today')
            self.accepted(st.db, 'Hiring: Kamto today 13:15')
            self.assertIn('timed: Tue 20 Oct 13:45', self.refused(st.db, 'Hiring: Kamto 13:45 today'))

    def test_stated_time_skipped_without_both_senses(self):
        with self.store('failed') as st:
            senses.save(st.db, {'calendars': dict(status='unknown', reason='read failed')}, self.now,
                        jobs.change(st.db, 'tick', self.now, 'tick'))
            self.seed(st.db, 'gsd', dict(deadlines=[], horizon_deadlines=[]))
            self.accepted(st.db, 'Hiring: Fievos Thu 11:15')
        with self.store('no_gsd') as st:
            self.seed(st.db, 'calendars', dict(events=[]))
            self.accepted(st.db, 'Hiring: Fievos Thu 11:15')

    def test_limits_only_in_last_group(self):
        with self.store('middle') as st:
            reason = self.refused(st.db, 'Headline\n\nNot placed: two blocks\n\nClosing line')
            self.assertIn('claim check: limits', reason)
            self.assertEqual(self.today_rows(st.db), 0)
        with self.store('last') as st:
            self.accepted(st.db, 'Headline\n\nNot placed: two blocks\n\nNo finds tonight · ' + LIST)
            self.assertEqual(self.today_rows(st.db), 1)
        with self.store('two') as st:
            reason = self.refused(st.db, "Can't see: calendar after Mon.\nCan't see: gsd is stale")
            self.assertIn('claim check: limits', reason)
            self.assertEqual(self.today_rows(st.db), 0)

    def test_tick_messages_are_not_checked(self):
        with self.store('tick') as st:
            self.sent_find(st.db)
            self.accepted(st.db, 'No finds tonight', actor='tick')
            self.assertEqual(self.today_rows(st.db), 1)

    def test_invalid_plan_reason_is_kept(self):
        from steward.errors import safe_reason
        from steward.scheduler import InvalidPlan
        self.assertEqual(safe_reason(InvalidPlan('invalid object schema')),
                         'InvalidPlan: invalid object schema')
        self.assertEqual(len(safe_reason(InvalidPlan('x' * 500))), 200)
