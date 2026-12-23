import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import playback_bot
from autoplay import PlaybackStopped
from bot_chat import headed
from playback_bot import KST, PlaybackBot, Store, parse_selection


def item(number, seconds=600, published='2026-11-05T06:00:00Z'):
    return {'video_id': f'video{number:06d}', 'title': f'영상 {number}', 'channel_title': '채널',
            'channel_id': 'UC', 'published_at': published, 'url': f'https://youtu.be/video{number:06d}',
            'duration_seconds': seconds}


class FakeTelegram:
    def __init__(self):
        self.inbox, self.sent, self.next_id = [], [], 1
        self.ids, self.buttons, self.edits, self.cleared, self.answers, self.replies = [], {}, [], [], [], {}
        self.message_id = 100

    def push(self, text, reply_to=None):
        self.inbox.append(playback_bot.event(self.next_id, text, reply_to=reply_to))
        self.next_id += 1

    def press(self, data, message_id=None):
        self.inbox.append(playback_bot.event(self.next_id, callback=f'cb{self.next_id}', data=data,
                                             message_id=message_id))
        self.next_id += 1

    def latest_offset(self):
        return self.next_id

    def messages(self, offset, timeout):
        found = [m for m in self.inbox if m['update_id'] >= offset]
        self.inbox = []
        return found

    def send(self, text, buttons=None, reply_to=None):
        self.message_id += 1
        self.sent.append(text)
        self.ids.append(self.message_id)
        if buttons:
            self.buttons[self.message_id] = buttons
        if reply_to:
            self.replies[self.message_id] = reply_to
        return [self.message_id]

    def edit(self, message_id, text, buttons=None):
        self.edits.append((message_id, text))

    def clear_buttons(self, message_id):
        self.cleared.append(message_id)

    def answer(self, callback_id, text=''):
        self.answers.append(text)

    def id_of(self, text):
        return self.ids[self.sent.index(text)]

    def data(self, message_id, label):
        return next(data for row in self.buttons[message_id] for shown, data in row if shown == label)

    def text(self):
        return '\n'.join(self.sent + [text for _, text in self.edits])


class ParseSelectionTest(unittest.TestCase):
    def test_numbers_ranges_all_and_none(self):
        self.assertEqual(parse_selection('3, 1 5-6', 8), [3, 1, 5, 6])
        self.assertEqual(parse_selection('2~3,2', 8), [2, 3])
        self.assertEqual(parse_selection('전체', 3), [1, 2, 3])
        self.assertEqual(parse_selection('없음', 3), [])
        for text in ('9', '0', '3-1', '안녕', ''):
            with self.subTest(text=text):
                self.assertIsNone(parse_selection(text, 8))


class PlaybackBotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.telegram = FakeTelegram()
        self.store = Store(Path(tmp.name) / 'bot.sqlite3')
        self.store.set('offset', 1)
        self.at(2026, 11, 6, 7, 59)
        self.items = [item(1, 7200), item(2, 7200), item(3, 7200)]
        self.played, self.processed, self.outcomes = [], set(), []
        self.bot = PlaybackBot(
            self.telegram, self.store,
            fetch_candidates=lambda: {'in_window': 40, 'items': list(self.items)},
            play=self.play, deliver=lambda vid: {'narrative_written': 1, 'daily_written': 1, 'errors': 0},
            is_processed=lambda chosen: chosen['video_id'] in self.processed, clock=lambda: self.now)

    def at(self, *parts):
        self.now = datetime(*parts, tzinfo=KST).timestamp()

    def play(self, chosen, stop_requested):
        self.played.append(chosen['video_id'])
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if callable(outcome):
                return outcome(stop_requested)
            return outcome
        self.now += chosen['duration_seconds']
        return {'status': 'ready', 'chars': 1000}

    def reply(self, text):
        self.telegram.push(text)
        self.bot.step(poll_timeout=0)

    def test_a_valuation_answer_goes_to_the_valuation_cycle_not_the_video_list(self):
        answers = []
        self.bot.valuation = lambda text: (answers.append(text), '가치평가 순환 결정을 기록했습니다.')[1]
        self.store.set('offer', {'date': '2026-11-06', 'items': self.items, 'in_window': 3})
        self.reply('대한해운·LF 승인, 나머지 보류')
        self.assertEqual(answers, ['대한해운·LF 승인, 나머지 보류'])
        self.assertEqual(self.telegram.sent, ['가치평가 순환 결정을 기록했습니다.'])
        self.assertIsNone(self.store.get('session'))
        self.bot.valuation = lambda text: 1 / 0
        self.reply('전부 승인')
        self.assertIn('기록하지 못했습니다', self.telegram.sent[-1])
        self.reply('1,2')
        self.assertIn('2건을 처리합니다', self.telegram.sent[-2])
        self.assertTrue(self.telegram.sent[-1].startswith('⏳ 진행 · 영상 처리 0/2 완료'))

    def test_offer_is_sent_once_a_day_from_eight(self):
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.telegram.sent, [])
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn('1. [채널] 영상 1 · 120분', self.telegram.sent[0])
        self.assertIn('기한 내 미처리 40건', self.telegram.sent[0])

    def test_selection_after_the_offer_plays_at_once_in_order(self):
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.items = [item(1), item(2)]
        self.store.set('offer', {'date': '2026-11-06', 'items': self.items, 'in_window': 2})
        self.reply('2,1')
        started = next(text for text in self.telegram.sent if '2건을 처리합니다' in text)
        self.assertNotIn('부터 시작합니다', started)
        for _ in range(3):
            self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000002', 'video000001'])
        self.assertIn('선택한 영상 처리를 마쳤습니다. 완료 2건', self.telegram.sent[-1])
        self.assertIsNone(self.store.get('session'))

    def test_legacy_carry_runs_and_priority_applies_to_new_picks(self):
        self.store.set('carry', [item(1)])
        self.items = [item(2), dict(item(3), channel_id='UCpriority')]
        self.at(2026, 11, 6, 8, 0)
        config = {'youtube': {'priority_channel_ids': ['UCpriority']}}
        with patch.object(playback_bot, 'load_config', return_value=config):
            self.bot.step(poll_timeout=0)
            offer = self.store.get('offer')
            self.assertEqual([entry['video_id'] for entry in offer['items']],
                             ['video000003', 'video000002'])
            self.reply('2,1')
            self.at(2026, 11, 6, 9, 0)
            for _ in range(3):
                self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001', 'video000003', 'video000002'])

    def test_explicit_stop_stays_paused_until_continue(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)
        self.reply('전체')
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001', 'video000002'])
        self.bot.step(poll_timeout=0)
        self.assertIn('3시간 더 진행할까요?', self.telegram.sent[-1])
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.played), 2)
        self.reply('중단')
        self.assertIn("남은 1건은 '계속'으로 재개", self.telegram.sent[-1])
        self.items = [item(3), item(4)]
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        offer = self.store.get('offer')
        self.assertEqual([i['video_id'] for i in offer['items']], ['video000004'])
        self.assertEqual(len(self.played), 2)
        self.reply('계속')
        self.assertEqual(self.played[-1], 'video000003')

    def test_continue_adds_three_more_hours(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)
        self.reply('전체')
        self.bot.step(poll_timeout=0)
        self.bot.step(poll_timeout=0)
        self.reply('계속')
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.played), 3)
        self.assertIn('3시간 더 진행합니다', ''.join(self.telegram.sent))

    def test_video_that_cannot_end_before_23_resumes_at_eight(self):
        self.at(2026, 11, 6, 22, 0)
        self.bot.step(poll_timeout=0)
        self.store.set('offer', {'date': '2026-11-06', 'items': [item(1, 3600)], 'in_window': 1})
        self.reply('1')
        self.assertEqual(self.played, [])
        self.assertIn('23:00 전에 끝낼 수 없어', self.telegram.sent[-1])
        self.assertEqual(len(self.store.get('session')['queue']), 1)
        self.at(2026, 11, 7, 7, 59)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, [])
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001'])
        self.assertNotIn('video000001', [i['video_id'] for i in self.store.get('offer')['items']])

    def test_late_selection_survives_the_new_offer_and_runs_without_a_reply(self):
        self.items = [item(1), item(2), item(3)]
        self.at(2026, 11, 6, 23, 34)
        self.bot.step(poll_timeout=0)
        self.reply('1,2')
        self.reply('제외 나머지')
        self.assertEqual(self.played, [])
        # The next fetch may return picked videos as fresh backlog rows.
        self.items.append(item(4))
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001'])
        self.assertEqual([i['video_id'] for i in self.store.get('offer')['items']], ['video000004'])
        self.reply('없음')
        self.assertEqual(self.played, ['video000001', 'video000002'])

    def test_a_legacy_session_awaiting_an_answer_resumes_after_an_overnight_shutdown(self):
        question, _ = self.three_hours_in()
        session = self.store.get('session')
        del session['work_date']
        self.store.set('session', session)
        self.items = [item(3, 7200), item(4)]
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.bot.questions.get(question['id'])['status'], 'expired')
        self.assertEqual(self.played, ['video000001', 'video000002', 'video000003'])
        self.assertEqual(self.store.get('offer')['items'], [item(4)])

    def test_stop_message_during_playback_interrupts_the_video(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)

        def interrupted_play(stop_requested):
            self.telegram.push('중단')
            for _ in range(5):
                self.now += 20
                if stop_requested():
                    return {'status': 'stopped'}
            return {'status': 'ready'}

        # The selection is handled and the first video starts in the same step.
        self.outcomes.append(interrupted_play)
        self.reply('1')
        session = self.store.get('session')
        self.assertTrue(session['paused'])
        self.assertEqual([i['video_id'] for i in session['queue']], ['video000001'])

    def test_busy_recorder_retries_later_without_dropping_the_video(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)
        self.outcomes.append({'status': 'busy'})
        self.reply('1')
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001'])
        self.now += 601
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001', 'video000001'])

    def test_bot_check_waits_until_morning_and_keeps_the_video(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)

        def blocked(_stop):
            raise PlaybackStopped('YouTube asked for a bot check')

        self.outcomes.append(blocked)
        self.reply('1')
        self.assertIn('재생을 멈췄습니다: YouTube asked for a bot check', self.telegram.sent[-1])
        session = self.store.get('session')
        self.assertEqual(len(session['queue']), 1)
        self.assertEqual(datetime.fromtimestamp(session['retry_at'], KST), datetime(2026, 11, 7, 8, tzinfo=KST))

    def test_supervised_playback_is_deferred_and_carried_not_failed_or_delivered(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)
        self.outcomes.append({'status': 'deferred', 'next_action': 'playback'})
        self.reply('1')
        session = self.store.get('session')
        self.assertEqual(session['failed'], [])
        self.assertEqual(session['done'], [])
        self.assertEqual(session['deferred'], ['video000001'])
        self.assertEqual(self.store.get('carry')[0]['video_id'], 'video000001')
        self.bot.step(poll_timeout=0)
        self.assertIn('재생·전사 대기 1건', self.telegram.sent[-1])
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001'])
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001', 'video000001'])
        self.assertNotIn('video000001', [i['video_id'] for i in self.store.get('offer')['items']])

    def test_playback_request_is_reported_and_not_carried(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)
        self.outcomes.append({'status': 'requested'})
        self.reply('1')
        session = self.store.get('session')
        self.assertEqual(session['requested'], ['video000001'])
        self.assertIn('↻ [채널] 영상 1 — 재생 요청: 화면 자막 없음', self.telegram.text())
        self.assertIn(playback_bot.PLAYBACK_RUN_TIME, self.telegram.text())
        self.assertEqual(self.store.get('carry') or [], [])

    def test_keyword_and_expired_carryover_is_dropped_like_the_queue(self):
        keyword = dict(item(8), discovery={'mode': 'keyword', 'query': 'HBM'})
        expired = item(9, published='2020-01-01T00:00:00Z')
        self.store.set('carry', [keyword, expired, item(7)])
        with patch.object(playback_bot, 'load_config',
                          return_value={'narrative_queue': {'excluded_discovery_modes': ['keyword']}}):
            self.at(2026, 11, 6, 8, 0)
            for _ in range(3):
                self.bot.step(poll_timeout=0)
        offered = [entry['video_id'] for entry in self.store.get('offer')['items']]
        self.assertEqual(self.played, ['video000007'])
        self.assertNotIn('video000007', offered)
        self.assertNotIn('video000008', offered)
        self.assertNotIn('video000009', offered)

    def test_subscription_uploads_come_first_and_unanswered_ones_return_next_day(self):
        sub = dict(item(5), source='subscription', channel_title='구독')
        backlog = dict(item(6), source='queue')
        self.items = [backlog, sub]
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        offer = self.store.get('offer')
        self.assertEqual([entry['video_id'] for entry in offer['items']], ['video000005', 'video000006'])
        text = self.telegram.sent[-1]
        self.assertLess(text.index('[구독 채널 새 영상]'), text.index('[수집 대기 영상'))
        self.assertIn('구독 채널 새 영상 1건, 수집 대기 1건', text)
        self.reply('없음')
        self.assertIn('고르지 않은 2건은 내일 목록에 다시 올립니다', self.telegram.sent[-1])
        # Next morning the subscription upload is no longer a candidate, but it was not picked: it returns.
        new = dict(item(7), source='subscription')
        self.items = [backlog, new]
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual([entry['video_id'] for entry in self.store.get('offer')['items']],
                         ['video000007', 'video000005', 'video000006'])
        text = self.telegram.sent[-1]
        self.assertIn('이전 목록에서 이월 2건', text)
        self.assertIn('2. [구독] 영상 5 · 10분 · 이월', text)
        self.assertIn('1. [채널] 영상 7 · 10분\n', text)

    def test_a_morning_without_an_answer_keeps_the_whole_list(self):
        self.items = [dict(item(n), source='subscription') for n in (1, 2)]
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.items = []
        for day in (7, 8):
            self.at(2026, 11, day, 8, 0)
            self.bot.step(poll_timeout=0)
            self.assertEqual([entry['video_id'] for entry in self.store.get('offer')['items']],
                             ['video000001', 'video000002'])

    def test_picked_videos_do_not_return_and_the_others_do(self):
        self.items = [dict(item(n, 60), source='subscription') for n in (1, 2, 3)]
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)
        self.outcomes += [{'status': 'requested'}]
        self.reply('1')
        self.assertIn('고르지 않은 2건은 내일 목록에 다시 올립니다', '\n'.join(self.telegram.sent))
        for _ in range(2):
            self.bot.step(poll_timeout=0)
        self.items = []
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        # Video 1 waits for the playback run, not processed yet, and still does not return.
        self.assertEqual([entry['video_id'] for entry in self.store.get('offer')['items']],
                         ['video000002', 'video000003'])

    def test_excluded_videos_never_return_and_the_exclusion_can_be_undone(self):
        backlog = [dict(item(n), source='queue') for n in (1, 2, 3, 4)]
        self.items = list(backlog)
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.reply('제외 2,4')
        self.assertIn('2건을 제외했습니다. 앞으로 추천하지 않습니다.', self.telegram.sent[-1])
        self.assertIn('- [채널] 영상 2', self.telegram.sent[-1])
        self.reply('제외취소 4')
        self.assertIn('1건의 제외를 취소했습니다', self.telegram.sent[-1])
        self.reply('목록')
        self.assertIn('2. [채널] 영상 2 · 10분 · 제외', self.telegram.sent[-1])
        self.assertNotIn('영상 4 · 10분 · 제외', self.telegram.sent[-1])
        # The backlog is a candidate again the next day; the excluded video still stays out.
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual([entry['video_id'] for entry in self.store.get('offer')['items']],
                         ['video000001', 'video000003', 'video000004'])

    def test_exclude_the_rest_leaves_picked_videos_alone(self):
        self.items = [dict(item(n, 60), source='subscription') for n in (1, 2, 3)]
        self.at(2026, 11, 6, 7, 30)
        self.store.set('offer_date', '2026-11-06')
        self.store.set('offer', {'date': '2026-11-06', 'items': list(self.items), 'in_window': 3, 'picked': []})
        self.reply('1')
        self.reply('제외 나머지')
        self.assertIn('2건을 제외했습니다', self.telegram.sent[-1])
        self.reply('제외 1')
        self.assertIn('처리 요청한 1건은 제외하지 않았습니다', self.telegram.sent[-1])
        self.assertEqual([entry['video_id'] for entry in self.store.get('session')['queue']], ['video000001'])
        self.at(2026, 11, 7, 8, 0)
        self.items = []
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.store.get('offer')['items'], [])
        self.assertEqual(self.played, ['video000001'])

    def test_picking_an_excluded_video_undoes_the_exclusion(self):
        self.items = [dict(item(n), source='queue') for n in (1, 2)]
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.reply('제외 2')
        self.reply('2')
        self.assertEqual(self.store.get('excluded'), {})
        self.assertEqual(self.played[-1], 'video000002')

    def test_exclude_needs_numbers_from_the_list(self):
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        for text in ('제외', '제외 9', '제외 없음'):
            with self.subTest(text=text):
                self.reply(text)
                self.assertIn("제외할 번호를 적어 주세요", self.telegram.sent[-1])
        self.assertEqual(self.store.get('excluded') or {}, {})

    def test_videos_beyond_the_list_size_wait_for_the_next_list(self):
        self.items = [dict(item(n), source='subscription') for n in range(1, playback_bot.OFFER_SIZE + 3)]
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertIn('목록에 다 싣지 못한 2건은 다음 목록으로 넘깁니다', self.telegram.sent[-1])
        self.reply(f'제외 1-{playback_bot.OFFER_SIZE}')
        self.items = []
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual([entry['video_id'] for entry in self.store.get('offer')['items']],
                         [f'video{n:06d}' for n in (31, 32)])

    def test_old_exclusions_are_forgotten(self):
        self.store.set('excluded', {'video000001': '2026-01-01', 'video000002': '2026-11-01'})
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.store.get('excluded'), {'video000002': '2026-11-01'})

    # -- questions, buttons and replies (2026-11-28) ------------------------------------

    def offer_message(self):
        offer = next(text for text in self.telegram.sent if 'YouTube 요약 후보' in text)
        return self.telegram.id_of(offer)

    def test_the_list_is_a_question_and_a_button_answers_it(self):
        self.at(2026, 11, 6, 7, 0)
        self.store.set('offer_date', None)
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        message = self.offer_message()
        self.assertTrue(self.telegram.sent[0].startswith('❓ 답장 필요 · YouTube 요약 후보 · 11-06(금)'))
        self.telegram.press(self.telegram.data(message, '전체 처리'), message)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.telegram.answers, ['받았습니다.'])
        self.assertIn(message, self.telegram.cleared)
        self.assertEqual(self.bot.questions.open(), [])
        self.assertEqual(len(self.store.get('session')['queue']) + len(self.played), 3)
        # A second press on the answered list does nothing but say so.
        self.telegram.press(self.telegram.data(message, '오늘은 없음'), message)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.telegram.answers[-1], '이미 끝난 질문입니다.')

    def test_a_reply_to_an_old_list_is_refused_not_read_with_todays_numbers(self):
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        old = self.offer_message()
        self.items = [item(4), item(5)]
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.bot.questions.get(self.bot.questions.by_message(old)['id'])['status'], 'superseded')
        self.assertIn(old, self.telegram.cleared)
        self.telegram.push('1', reply_to=old)
        self.bot.step(poll_timeout=0)
        self.assertIn('지난 목록에 답하셨습니다', self.telegram.sent[-1])
        self.assertIsNone(self.store.get('session'))
        # A reply to today's list is read as an answer to it.
        today = self.telegram.ids[-2]
        self.telegram.push('1', reply_to=today)
        self.bot.step(poll_timeout=0)
        self.assertIn('1건을 처리합니다', '\n'.join(self.telegram.sent))

    def test_unreadable_text_lists_the_open_questions(self):
        self.at(2026, 11, 6, 8, 0)
        self.bot.step(poll_timeout=0)
        self.reply('오늘 재생 목록 처리 요청한 것들 말고 나머지는 처리대상에서 없애줘')
        text = self.telegram.sent[-1]
        self.assertTrue(text.startswith('알아듣지 못했습니다.'))
        self.assertIn('답을 기다리는 질문 1개\n1. 영상 선택 · 11-06(금) 목록', text)
        self.assertIn("'제외 나머지'", text)
        self.reply('질문')
        self.assertTrue(self.telegram.sent[-1].startswith('답을 기다리는 질문 1개'))

    def test_plain_words_exclusions_and_their_limits(self):
        self.items = [dict(item(n), source='queue') for n in (1, 2, 3, 4)]
        self.at(2026, 11, 6, 7, 30)
        self.store.set('offer_date', '2026-11-06')
        self.store.set('offer', {'date': '2026-11-06', 'items': list(self.items), 'in_window': 4, 'picked': []})
        self.reply('2,3 빼줘')
        self.assertEqual(sorted(self.store.get('excluded')), ['video000002', 'video000003'])
        self.reply('1')
        self.reply('나머지는 처리대상에서 없애줘')
        self.assertEqual(sorted(self.store.get('excluded')), ['video000002', 'video000003', 'video000004'])
        # '빼고' means 'except': read neither as an exclusion nor as a guess.
        self.reply('1 빼고 전부')
        self.assertTrue(self.telegram.sent[-1].startswith('알아듣지 못했습니다.'))

    def three_hours_in(self):
        """Videos 1 and 2 (two hours each) done at 13:00; the third waits for '계속/중단'."""
        self.at(2026, 11, 6, 9, 0)
        self.items = [item(1, 7200), item(2, 7200), item(3, 7200), item(4, 600)]
        self.bot.step(poll_timeout=0)
        self.reply('1-3')
        for _ in range(2):
            self.bot.step(poll_timeout=0)
        question = self.bot.questions.open('continue')[0]
        return question, question['message_ids'][-1]

    def test_waiting_for_continue_does_not_block_picking_more_videos(self):
        _, message = self.three_hours_in()
        self.reply('4')
        self.assertIn('1건을 추가했습니다. 남은 2건.', self.telegram.text())
        self.telegram.press(self.telegram.data(message, '3시간 더'), message)
        self.bot.step(poll_timeout=0)
        self.assertIn('3시간 더 진행합니다. 남은 2건.', self.telegram.text())
        self.assertEqual(self.bot.questions.open('continue'), [])

    def test_an_unanswered_continue_is_asked_once_more_and_resumes_next_morning(self):
        question, message = self.three_hours_in()
        self.assertIn('3시간 더 진행할까요?', self.telegram.sent[-1])
        self.now += playback_bot.CONTINUE_REMIND_SECONDS
        self.bot.step(poll_timeout=0)
        reminder = self.telegram.sent[-1]
        self.assertTrue(reminder.startswith('⏰ 다시 알림 · 영상 처리 계속 여부에 아직 답이 없습니다'))
        self.assertEqual(self.telegram.replies[self.telegram.ids[-1]], message)
        self.now += 600
        self.bot.step(poll_timeout=0)
        self.assertEqual(sum(text.startswith('⏰') for text in self.telegram.sent), 1)
        self.at(2026, 11, 6, 23, 0)
        self.bot.step(poll_timeout=0)
        self.assertIn('계속 여부에 답이 없어 23:00에 멈췄습니다', self.telegram.sent[-1])
        self.assertEqual(self.bot.questions.get(question['id'])['status'], 'expired')
        self.assertEqual([entry['video_id'] for entry in self.store.get('session')['queue']], ['video000003'])
        self.items = [item(3), item(4)]
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.played, ['video000001', 'video000002', 'video000003'])
        self.assertEqual(self.store.get('session')['budget'], playback_bot.BUDGET_SECONDS)
        self.assertEqual(self.store.get('offer')['items'], [item(4)])

    def test_progress_is_one_message_edited_in_place(self):
        self.at(2026, 11, 6, 9, 0)
        self.items = [item(1), item(2)]
        self.bot.step(poll_timeout=0)
        self.reply('1,2')
        for _ in range(3):
            self.bot.step(poll_timeout=0)
        boards = [text for text in self.telegram.sent if text.startswith('⏳ 진행')]
        self.assertEqual(len(boards), 1)
        board = self.telegram.id_of(boards[0])
        self.assertEqual(self.telegram.buttons[board], playback_bot.PROGRESS_BUTTONS)
        edits = [text for message, text in self.telegram.edits if message == board]
        self.assertIn('▶ [채널] 영상 1 (처리 중)', edits[0])
        self.assertTrue(edits[-1].startswith('✅ 완료 · 선택한 영상 처리 마침'))
        self.assertIn('✓ [채널] 영상 1\n✓ [채널] 영상 2', edits[-1])
        self.assertTrue(self.telegram.sent[-1].startswith('✅ 완료 · 선택한 영상 처리를 마쳤습니다. 완료 2건'))

    def test_the_stop_button_during_playback_interrupts_the_video(self):
        self.at(2026, 11, 6, 9, 0)
        self.bot.step(poll_timeout=0)

        def interrupted_play(stop_requested):
            self.telegram.press('p:stop')
            for _ in range(5):
                self.now += 20
                if stop_requested():
                    return {'status': 'stopped'}
            return {'status': 'ready'}

        self.outcomes.append(interrupted_play)
        self.reply('1')
        self.assertTrue(self.store.get('session')['paused'])
        self.assertIn('중단합니다.', self.telegram.answers)
        self.assertIn('현재 영상을 멈추고 중단했습니다', self.telegram.sent[-1])

    def test_the_valuation_notice_is_a_question_with_buttons_and_replies(self):
        answers, waiting = [], [{'ticker': '093050', 'company': 'LF', 'noticed_on': '2026-11-26',
                                 'lapse_on': '2026-12-26'}]
        self.bot.valuation = lambda text: (answers.append(text), '가치평가 순환 결정을 기록했습니다.')[1]
        self.bot.valuation_waiting = lambda: list(waiting)
        question_id = self.bot.ask_external('valuation', '가치평가 순환 고지 2026-11-28 (KST)\n• LF(093050) …')
        message = self.telegram.ids[-1]
        self.assertTrue(self.telegram.sent[-1].startswith('❓ 답장 필요 · 가치평가 순환 고지 2026-11-28 (KST)'))
        self.assertIn('이 메시지에 답장해도 됩니다', self.telegram.sent[-1])
        # A reply to the notice goes to the valuation cycle even without a decision word.
        self.telegram.push('LF는 다음에', reply_to=message)
        self.bot.step(poll_timeout=0)
        self.assertEqual(answers, ['LF는 다음에'])
        self.assertEqual(self.bot.questions.get(question_id)['status'], 'open')
        self.reply('질문')
        self.assertIn('가치평가 후보 승인 · 대기 1종목(LF)', self.telegram.sent[-1])
        self.assertIn('12-26부터 차례로 보류로 넘어갑니다', self.telegram.sent[-1])
        waiting.clear()
        self.telegram.press(self.telegram.data(message, '전부 승인'), message)
        self.bot.step(poll_timeout=0)
        self.assertEqual(answers[-1], '전부 승인')
        self.assertEqual(self.bot.questions.get(question_id)['status'], 'answered')
        self.assertIn(message, self.telegram.cleared)
        # A newer notice supersedes an open one.
        waiting.append({'ticker': '000001', 'company': 'A', 'noticed_on': None, 'lapse_on': None})
        first = self.bot.ask_external('valuation', '가치평가 순환 고지 1')
        second = self.bot.ask_external('valuation', '가치평가 순환 고지 2')
        self.assertEqual(self.bot.questions.get(first)['status'], 'superseded')
        self.assertEqual([q['id'] for q in self.bot.questions.open('valuation')], [second])

    def test_settings_are_read_without_other_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / '.env'
            env.write_text('OTHER=1\nTELEGRAM_HERMES_BOT_TOKEN="tok"\n'
                           'export TELEGRAM_HERMES_CHAT_ID=5\nTELEGRAM_HERMES_USER_ID=7\n', encoding='utf-8')
            self.assertEqual(playback_bot.load_settings(env), ('tok', '5', '7'))

    def test_report_and_valuation_require_distinct_bot_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / '.env'
            daily = ('TELEGRAM_HERMES_BOT_TOKEN=100:daily\n'
                     'TELEGRAM_HERMES_CHAT_ID=5\nTELEGRAM_HERMES_USER_ID=7\n')
            env.write_text(daily + 'TELEGRAM_REPORT_BOT_TOKEN=200:report\n')
            self.assertEqual(playback_bot.load_settings(env, bot='report'), ('200:report', '5', '7'))
            with self.assertRaisesRegex(SystemExit, 'TELEGRAM_VALUATION_BOT_TOKEN'):
                playback_bot.load_settings(env, bot='valuation')
            env.write_text(daily + 'TELEGRAM_VALUATION_BOT_TOKEN=100:rotated\n')
            with self.assertRaisesRegex(SystemExit, 'different bot'):
                playback_bot.load_settings(env, bot='valuation')

    def test_legacy_valuation_question_cannot_record_decisions_in_video_chat(self):
        question = self.bot.ask_external('valuation', '기존 가치평가 순환 고지')
        message = self.telegram.ids[-1]
        self.assertNotIn('가치평가', self.bot._open_summary())
        self.telegram.push('전체', reply_to=message)
        self.telegram.press(self.telegram.data(message, '전부 승인'), message)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.bot.questions.get(question)['status'], 'superseded')
        self.assertIsNone(self.store.get('session'))
        self.assertIn('새 가치평가 봇', self.telegram.answers[-1])

    def test_valuation_bot_only_processes_valuation_updates_in_its_own_store(self):
        approval_store = Store(self.store.path.with_name('valuation.sqlite3'))
        answers = []
        waiting = [{'ticker': '093050', 'company': 'LF', 'lapse_on': '2026-12-26'}]
        approval_bot = playback_bot.ValuationBot(
            self.telegram, approval_store, valuation=lambda text: answers.append(text) or '기록했습니다.',
            valuation_waiting=lambda: waiting)
        self.telegram.push('/start')
        approval_bot.step(poll_timeout=0)
        self.assertIn('대기 1종목(LF)', self.telegram.sent[-1])
        approval_bot.ask_external('valuation', '순환 고지')
        message = self.telegram.ids[-1]
        self.telegram.push('1,2')
        self.telegram.press(self.telegram.data(message, '전부 승인'), message)
        approval_bot.step(poll_timeout=0)
        self.assertEqual(answers, ['전부 승인'])
        self.assertGreater(approval_store.get('offset'), self.store.get('offset'))
        self.assertEqual(self.bot.questions.open(), [])
        self.assertIsNone(approval_store.get('offer_date'))


class MorningBriefTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.telegram = FakeTelegram()
        self.store = Store(Path(tmp.name) / 'bot.sqlite3')
        self.store.set('offset', 1)
        self.at(2026, 11, 6, 8, 0)
        self.items = [dict(item(n, 600), source='subscription') for n in (1, 2, 3)]
        self.digested, self.brief_error, self.digest_error = [], None, None
        self.outcomes = []
        self.bot = PlaybackBot(
            self.telegram, self.store,
            fetch_candidates=lambda: {'in_window': len(self.items), 'items': list(self.items)},
            play=self.play, deliver=lambda vid: {'narrative_written': 0, 'daily_written': 1, 'errors': 0},
            is_processed=lambda chosen: False, brief=self.brief, digest=self.digest, clock=lambda: self.now)

    def at(self, *parts):
        self.now = datetime(*parts, tzinfo=KST).timestamp()

    def play(self, chosen, stop_requested):
        if self.outcomes:
            return self.outcomes.pop(0)
        self.now += chosen['duration_seconds']
        return {'status': 'ready', 'chars': 1000}

    def brief(self):
        if self.brief_error:
            raise RuntimeError(self.brief_error)
        return {'market': '코스피 5,000.00 (+1.00%)', 'dashboard': '[위험 신호]\n• 코스피 급락 위험: 경계', 'errors': []}

    def digest(self, ids):
        if self.digest_error:
            raise RuntimeError(self.digest_error)
        self.digested.append(list(ids))
        return {'videos': [{'video_id': vid, 'channel': '채널', 'title': f'제목 {vid}', 'overview': '개요',
                            'points': ['핵심'], 'url': f'https://youtu.be/{vid}'} for vid in ids],
                'missing': [], 'synthesis': '공통 주제: 반도체' if len(ids) > 1 else None}

    def reply(self, text):
        self.telegram.push(text)
        self.bot.step(poll_timeout=0)

    def briefs(self):
        return [text for text in self.telegram.sent if text.startswith('📰 브리핑 · 아침 브리핑 1/')]

    def test_brief_follows_the_chosen_videos_in_three_messages(self):
        self.bot.step(poll_timeout=0)
        self.reply('1,2')
        for _ in range(3):
            self.bot.step(poll_timeout=0)
        self.assertEqual(self.digested, [['video000001', 'video000002']])
        start = self.telegram.sent.index(self.briefs()[0])
        market, videos, dashboard = self.telegram.sent[start:start + 3]
        self.assertTrue(market.startswith('📰 브리핑 · 아침 브리핑 1/3 · 11-06(금)\n\n[증시]\n코스피 5,000.00'))
        self.assertIn('2/3', videos.split('\n')[0])
        self.assertIn('[구독 영상 정리] 2건', videos)
        self.assertIn('종합\n공통 주제: 반도체', videos)
        self.assertIn('3/3', dashboard.split('\n')[0])
        self.assertIn('\n\n[기억해 둘 것]', dashboard)
        self.assertEqual(self.telegram.sent[-1], dashboard)      # no open question to list
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.briefs()), 1)

    def test_none_and_an_empty_offer_brief_at_once_without_videos(self):
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.briefs(), [])
        self.reply('없음')
        self.assertEqual(len(self.briefs()), 1)
        self.assertIn('오늘 요약한 구독 영상이 없습니다', '\n'.join(self.telegram.sent))
        # Unpicked videos return the next day unless excluded; excluding all leaves an empty offer.
        self.reply('제외 전체')
        self.items = []
        self.at(2026, 11, 7, 8, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.briefs()), 2)

    def test_deadline_sends_what_is_done_and_the_rest_follows(self):
        self.items = [dict(item(n, 2400), source='subscription') for n in (1, 2, 3)]
        self.at(2026, 11, 6, 9, 20)
        self.bot.step(poll_timeout=0)
        self.reply('전체')          # video 1 ends 10:00
        self.bot.step(poll_timeout=0)  # 10:00: brief before video 2
        self.assertEqual(len(self.briefs()), 1)
        self.assertEqual(self.digested[0], ['video000001'])
        self.assertIn('처리 중인 2건은 끝나면 추가로 보냅니다', '\n'.join(self.telegram.sent))
        for _ in range(4):
            self.bot.step(poll_timeout=0)
        self.assertEqual(self.digested[-1], ['video000002', 'video000003'])
        self.assertTrue(self.telegram.sent[-1].startswith('📰 브리핑 · 추가 영상 정리 · 2건'))

    def test_no_answer_by_the_deadline_still_briefs(self):
        self.bot.step(poll_timeout=0)
        self.at(2026, 11, 6, 9, 59)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.briefs(), [])
        self.at(2026, 11, 6, 10, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.briefs()), 1)
        # The briefing says the list is still open, and the open questions follow it once.
        self.assertIn('오늘 영상 목록에 아직 답이 없습니다', self.telegram.text())
        self.assertTrue(self.telegram.sent[-1].startswith('❓ 답장 필요 · 답을 기다리는 질문 1개\n1. 영상 선택'))
        self.bot.step(poll_timeout=0)
        self.assertEqual(sum('답을 기다리는 질문' in text for text in self.telegram.sent), 1)

    def test_a_late_boot_retries_the_list_every_minute_and_briefs_after_it(self):
        # 2026-11-28: logged in at 10:39, Docker and the network not up yet.
        up = []

        def candidates():
            if not up:
                raise RuntimeError('Cannot connect to the Docker daemon')
            return {'in_window': len(self.items), 'items': list(self.items)}
        self.bot.fetch_candidates = candidates
        self.at(2026, 11, 28, 10, 40)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.telegram.sent, [])       # neither an error notice nor an empty briefing
        up.append(True)
        self.now += 59
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.telegram.sent, [])
        self.now += 1
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertTrue(self.telegram.sent[0].startswith('❓ 답장 필요 · YouTube 요약 후보'))
        self.assertIn('내일 10:00 예약 작업', self.telegram.sent[0])
        self.now += 2 * 3600 - 1
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.briefs(), [])
        self.now += 1
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.briefs()), 1)

    def test_a_lasting_lookup_failure_is_told_once_and_the_brief_goes_at_noon(self):
        self.bot.fetch_candidates = lambda: 1 / 0
        for _ in range(playback_bot.OFFER_QUICK_RETRIES):
            self.bot.step(poll_timeout=0)
            self.now += playback_bot.OFFER_QUICK_RETRY_SECONDS
        notices = [text for text in self.telegram.sent if '목록을 만들지 못했습니다' in text]
        self.assertEqual(len(notices), 1)
        self.assertEqual(self.store.get('offer_retry_at') - self.now + playback_bot.OFFER_QUICK_RETRY_SECONDS,
                         playback_bot.OFFER_RETRY_SECONDS)
        self.at(2026, 11, 6, 11, 59)
        self.bot.step(poll_timeout=0)
        self.assertEqual(self.briefs(), [])
        self.at(2026, 11, 6, 12, 0)
        self.bot.step(poll_timeout=0)
        self.assertEqual(len(self.briefs()), 1)

    def test_requested_and_failed_videos_are_noted_and_failures_do_not_stop_the_brief(self):
        self.bot.step(poll_timeout=0)
        self.outcomes += [{'status': 'requested'}, {'status': 'failed', 'error': 'x'}]
        self.brief_error, self.digest_error = 'gateway down', 'container down'
        self.reply('전체')
        for _ in range(3):
            self.bot.step(poll_timeout=0)
        text = '\n'.join(self.telegram.sent)
        self.assertIn('자료를 만들지 못했습니다(gateway down)', text)
        self.assertIn('영상 정리를 만들지 못했습니다(container down)', text)
        self.assertIn(f'화면 자막이 없는 1건은 {playback_bot.PLAYBACK_RUN_TIME} 재생 작업이', text)
        self.assertIn('요약하지 못한 영상 1건', text)

    def test_new_macro_views_come_as_a_fourth_message_only_when_present(self):
        calls = []
        answers = ['[새 매크로 견해] 1건\n• 박종훈 (11/5 팬딩) 코스피 ↓ · 외국인 매도 지속', None]
        self.bot.views = lambda consume: calls.append(consume) or answers.pop(0)
        self.bot.step(poll_timeout=0)
        self.reply('없음')
        start = self.telegram.sent.index(self.briefs()[0])
        sent = self.telegram.sent[start:]
        self.assertEqual(len(sent), 4)
        self.assertIn('3/4 · 11-06(금)\n\n[새 매크로 견해] 1건', sent[2])
        self.assertIn('4/4 · 11-06(금)\n\n[기억해 둘 것]', sent[3])
        self.reply('브리핑')                    # a resend does not consume and adds nothing new
        self.assertEqual(calls, [True, False])
        self.assertIn('3/3 · 11-06(금)\n\n[기억해 둘 것]', self.telegram.sent[-1])
        self.assertNotIn('[새 매크로 견해]', self.telegram.sent[-2])

    def test_a_failing_view_ledger_does_not_stop_the_brief(self):
        def broken(consume):
            raise RuntimeError('DataDrive missing')
        self.bot.views = broken
        self.bot.step(poll_timeout=0)
        self.reply('없음')
        self.assertIn('\n\n[기억해 둘 것]', self.telegram.sent[-1])
        self.assertNotIn('DataDrive', '\n'.join(self.telegram.sent))

    def test_brief_word_resends_with_every_video_of_the_day(self):
        self.bot.step(poll_timeout=0)
        self.reply('1')
        for _ in range(2):
            self.bot.step(poll_timeout=0)
        self.reply('브리핑')
        self.assertEqual(len(self.briefs()), 2)
        self.assertEqual(self.digested, [['video000001'], ['video000001']])


class ChunksTest(unittest.TestCase):
    def test_pieces_end_at_lines_and_long_lines_are_cut(self):
        text = '\n'.join(['a' * 40] * 5 + ['b' * 130])
        pieces = playback_bot.chunks(text, size=100)
        self.assertTrue(all(len(piece) <= 100 for piece in pieces))
        self.assertEqual(pieces[0], '\n'.join(['a' * 40] * 2))
        self.assertEqual(''.join(pieces).replace('\n', ''), text.replace('\n', ''))


if __name__ == '__main__':
    unittest.main()


class PlayRequestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        from realtime_fallback import PlaybackQueue
        from test_state_manager import state_at
        self.queue = PlaybackQueue(Path(tmp.name) / 'realtime.sqlite3')
        self.state = state_at(Path(tmp.name))

    def _play(self, chosen, automated=False):
        with (patch.object(playback_bot, 'PlaybackQueue', return_value=self.queue),
              patch.object(playback_bot, 'StateManager', return_value=self.state),
              patch.object(playback_bot, 'load_config',
                           return_value={'transcript_fallback': {'automated_playback': automated}}),
              patch.object(playback_bot, 'AutoPlayer', side_effect=AssertionError('no browser'))):
            return playback_bot.play(chosen, lambda: False)

    def test_waiting_job_needing_playback_becomes_a_request_with_its_own_destinations(self):
        waiting = item(1, 140)
        self.queue.enqueue({k: waiting[k] for k in ('video_id', 'published_at')}, 'captions_blocked', 'daily')
        self.queue.ui_unavailable('video000001', 'ui_incomplete_or_loading')
        result = self._play(dict(waiting, source='waiting'))
        self.assertEqual(result, {'status': 'requested'})
        self.assertIsNone(self.queue.delivery_output('video000001', 'narrative'))
        self.assertFalse(self.queue.needs_delivery('video000001', 'narrative'))
        requested = self.queue.requested_jobs()
        self.assertEqual([job['video_id'] for job in requested], ['video000001'])
        self.assertEqual(requested[0]['requested']['duration_seconds'], 140)

    def test_subscription_pick_is_queued_for_the_daily_summary_only(self):
        chosen = dict(item(2, 300), source='subscription', channel_handle='@sosumonkey')
        self.queue.enqueue({k: chosen[k] for k in ('video_id', 'published_at')}, 'seed', 'daily')
        self.queue.ui_unavailable('video000002', 'ui_incomplete_or_loading')
        self.queue.forget('video000002')
        with patch.object(playback_bot, 'AutoPlayer') as player:
            player.return_value.__enter__.return_value.play.return_value = {'status': 'ready'}
            with (patch.object(playback_bot, 'PlaybackQueue', return_value=self.queue),
                  patch.object(playback_bot, 'StateManager', return_value=self.state),
                  patch.object(playback_bot, 'load_config', return_value={})):
                self.assertEqual(playback_bot.play(chosen, lambda: False), {'status': 'ready'})
        self.assertEqual(self.queue.destinations('video000002'), ['daily'])
        self.assertEqual(self.queue.get('video000002')['payload']['channel_handle'], '@sosumonkey')

    def test_destinations_follow_the_source(self):
        self.queue.enqueue({'video_id': 'video000003', 'published_at': '2026-11-05T06:00:00Z'}, 'x', 'narrative')
        self.assertEqual(playback_bot.destinations({'video_id': 'video000009', 'source': 'subscription'}), ('daily',))
        self.assertEqual(playback_bot.destinations({'video_id': 'video000003', 'source': 'waiting'}, self.queue),
                         ('narrative',))
        self.assertEqual(playback_bot.destinations({'video_id': 'video000004', 'source': 'queue'}),
                         ('narrative', 'daily'))


class HeaderAndClientTest(unittest.TestCase):
    def test_headers_turn_a_bracket_title_into_the_first_line_once(self):
        self.assertEqual(headed('report', '[유튜브 주간] 11/23–11/29 · 경제 1편\n본문'),
                         '📊 리포트 · 유튜브 주간 · 11/23–11/29 · 경제 1편\n본문')
        self.assertEqual(headed('brief', '[추가 영상 정리] 2건\n…'), '📰 브리핑 · 추가 영상 정리 · 2건\n…')
        self.assertEqual(headed('info', '[TRASS]\n본문'), 'ℹ️ 알림 · TRASS\n본문')
        self.assertEqual(headed('info', '재생 작업 끝'), 'ℹ️ 알림 · 재생 작업 끝')
        self.assertEqual(headed('info', headed('ask', '질문')), '❓ 답장 필요 · 질문')

    def test_client_reads_replies_and_button_presses_of_the_allowed_user_only(self):
        client = playback_bot.Telegram('token', '5', '7')
        updates = [
            {'update_id': 1, 'message': {'message_id': 30, 'chat': {'id': 5}, 'from': {'id': 7}, 'text': '1,3',
                                         'reply_to_message': {'message_id': 21}}},
            {'update_id': 2, 'callback_query': {'id': 'c1', 'from': {'id': 7}, 'data': 'q:ab:all',
                                                'message': {'message_id': 21, 'chat': {'id': 5}}}},
            {'update_id': 3, 'callback_query': {'id': 'c2', 'from': {'id': 8}, 'data': 'q:ab:all',
                                                'message': {'message_id': 21, 'chat': {'id': 5}}}},
            {'update_id': 4, 'message': {'message_id': 31, 'chat': {'id': 6}, 'from': {'id': 7}, 'text': 'x'}},
        ]
        calls = []
        with patch.object(client, '_call', side_effect=lambda method, params, timeout=None:
                          calls.append((method, params)) or updates):
            found = client.messages(1, 0)
        self.assertIn('callback_query', calls[0][1]['allowed_updates'])
        self.assertEqual([(e['update_id'], e['text'], e['reply_to'], e['data']) for e in found],
                         [(1, '1,3', 21, None), (2, '', None, 'q:ab:all'), (3, '', None, None), (4, '', None, None)])
        self.assertEqual(found[1]['callback'], 'c1')

    def test_send_puts_buttons_on_the_last_piece_and_returns_the_ids(self):
        client = playback_bot.Telegram('token', '5', '7')
        sent = []

        def call(method, params, timeout=None):
            sent.append(params)
            return {'message_id': 40 + len(sent)}
        with patch.object(client, '_call', side_effect=call):
            ids = client.send('a' * 3000 + '\n' + 'b' * 3000, buttons=[[('예', 'q:x:yes')]], reply_to=9)
        self.assertEqual(ids, [41, 42])
        self.assertNotIn('reply_markup', sent[0])
        self.assertIn('q:x:yes', sent[1]['reply_markup'])
        self.assertIn('"message_id": 9', sent[0]['reply_parameters'])
