"""Morning Telegram offer, selection loop and briefing for YouTube summaries (host only).

User request 2026-11-19: every morning the user picks which subscription videos to summarize,
then receives one briefing: the market summary, the picked videos' summaries and what is worth
remembering from the TrillionStack dashboard.

At 08:00 KST the conversation bot sends the offer in two groups: new uploads of the subscription
channels (config/channels.yaml, published in the last morning_offer.subscription_days days and
not offered on an earlier day), then the backlog of the NarrativeRadar queue and the playback
queue (caption-blocked videos), under the queue's rules (keyword-search rows excluded, 30-day age
cap). A video the user neither picked nor excluded returns on the next day's list (user request
2026-11-21: a morning without an answer loses nothing); '제외 2,5' drops videos from every later
list and '제외취소 2' undoes it. The user answers with numbers and processing starts at once. For each chosen video the bot
reads the official visible transcript and writes the daily summary; a subscription video gets
only the daily summary (user decision 2026-11-19), a NarrativeRadar video both outputs. If there
is no visible transcript, the video is marked as a playback request, and the app's scheduled
task (youtube-supervised-playback, daily at PLAYBACK_RUN_TIME) plays it in the desktop app's
browser pane through realtime_worker.py record, delivers the summary and sends it with
``playback_bot.py digest``. Automated Chrome playback runs only if
transcript_fallback.automated_playback is on (off: YouTube stops it at ~40 s).

The briefing goes out once a day when the chosen videos are done, at once when the user answers
'없음' or the offer is empty, and at BRIEF_DEADLINE_HOUR with whatever is done by then (a list
sent at or after that hour gets two hours; no list at all, BRIEF_FALLBACK_HOUR). Videos
finished after it follow in one more message when the session ends. '브리핑' sends it again.
The market and dashboard parts come from ~/TrillionStack/scripts/morning_brief.py, the video
part from ``main.py --brief-digest`` in the Airflow container.

User request 2026-11-22: market and macro views of 박종훈 and 월가아재 (Valley AI 분석팀 left out
since 2026-11-24) go into a ledger (~/PersonalAgent/macro_views) and the briefing gets a fourth
message, '[새 매크로 견해]', with at most three new views, only on a day when there is one.

User request 2026-11-28 (tidy chat, no missed questions; bot_chat.py): every message the bot
starts has a header (❓ 답장 필요, 📰 브리핑, ⏳ 진행, ✅ 완료, ℹ️ 알림). Each question (the video
list and '계속/중단' after three hours) is a row
of the question ledger with buttons for its fixed answers; a Telegram reply to a question message
answers that question, and a reply to a superseded list is refused instead of read with
today's numbers. Unreadable text gets the list of open questions instead of a guess. One
progress message is edited in place while videos are processed (with a [중단] button) instead of
a message per video. After the briefing, open questions are listed once; an unanswered
'계속/중단' is asked again after an hour. At 23:00 unfinished picks wait in the queue and
resume at 08:00 with a fresh daily allowance. An explicit stop pauses until '계속'.
"""
import argparse
import http.client
import json
import logging
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from autoplay import AutoPlayer, CaptureBusy, PlaybackStopped
from bot_chat import LABELS, Questions, headed
from channel_priority import prioritize_channels
from realtime_fallback import PlaybackQueue, get_project_root, load_config
from state_manager import StateManager

KST = ZoneInfo('Asia/Seoul')
OFFER_HOUR = 8
# Processing starts as soon as the user picks after the offer (user decision 2026-11-19).
WINDOW_START, WINDOW_END = OFFER_HOUR, 23
BRIEF_DEADLINE_HOUR = 10
# 2026-11-28: the Mac was shut down overnight and logged in at 10:39, so the bot first ran then.
# Docker and the network were not up yet, the list waited 15 minutes for its retry, and the
# 10:00 deadline sent an empty briefing before the list. Now the first lookups after a boot
# retry every minute, and a list sent late gets its own two hours before the briefing deadline.
OFFER_QUICK_RETRIES, OFFER_QUICK_RETRY_SECONDS, OFFER_RETRY_SECONDS = 10, 60, 900
LATE_OFFER_GRACE_SECONDS = (BRIEF_DEADLINE_HOUR - OFFER_HOUR) * 3600
# With no list at all (Docker down all morning) the briefing still goes out, without videos.
BRIEF_FALLBACK_HOUR = 12
BUDGET_SECONDS = 3 * 3600
OFFER_SIZE = 30
MAX_AGE_DAYS = 30
OFFERED_KEEP_DAYS = 30
EXCLUDED_KEEP_DAYS = 90
PLAYBACK_RUN_TIME = '10:00'  # user request 2026-11-28 (was 13:00)
STOP_POLL_SECONDS = 15
TELEGRAM_CHUNK = 3500
CONTAINER = 'devenv-airflow-scheduler'
ENV_FILE = Path.home() / 'PersonalAgent' / '.env'
MORNING_BRIEF = Path.home() / 'TrillionStack' / 'scripts' / 'morning_brief.py'
VALUATION_CYCLE = Path.home() / 'TrillionStack' / 'scripts' / 'valuation_cycle.py'
VALUATION_PYTHON = Path.home() / 'TrillionStack' / 'services' / 'foxhound' / 'crash_agent' / '.venv' / 'bin' / 'python'
# An answer to TrillionStack's valuation-cycle notice (user request 2026-11-23); no video command uses these.
VALUATION_WORDS = re.compile(r'승인|보류|거절|반려')
PERSONAL_AGENT = Path.home() / 'PersonalAgent'
WEEKDAYS = '월화수목금토일'
CONTINUE_WORDS = {'계속', '예', '네', '응', '진행', 'yes', 'y'}
STOP_WORDS = {'중단', '그만', '정지', '아니오', '아니요', 'stop', 'no', 'n'}
STATUS_WORDS = {'상태', 'status'}
LIST_WORDS = {'목록', 'list'}
BRIEF_WORDS = {'브리핑', 'brief'}
QUESTION_WORDS = {'질문', '대기', '할일', '할 일', 'questions'}
HELP_WORDS = {'도움말', '도움', 'help', '?'}
EXCLUDE_WORD, UNDO_WORD = '제외', '취소'
REST_WORDS = {'나머지', '전체', '모두', 'all'}
# Plain-words exclusions ('나머지는 빼줘', '2,4 제외'): the 2026-11-22 chat needed three tries.
# The verb must end the sentence: '나머지 빼고 전부' (all but the rest) is not an exclusion.
_EXCLUDE_TAIL = r'(제외|빼|없애)(해\s*줘|해\s*주세요|줘|주세요|해|요)?\s*[.!]?$'
EXCLUDE_REST_TEXT = re.compile(r'^(나머지|남은\s*것|남은)\s*(은|는|도)?\s*(전부|다|모두)?\s*(처리\s*대상에서\s*)?'
                               + _EXCLUDE_TAIL)
EXCLUDE_NUMBERS_TEXT = re.compile(r'^([\d\s,~-]+?)\s*번?\s*(은|는|도)?\s*' + _EXCLUDE_TAIL)
COMMANDS = "그 밖에 '상태', '목록', '질문', '중단', '브리핑'을 쓸 수 있습니다."
HELP = ("번호로 답해 주세요. 예: 1,3,5-8 · '전체' · '없음'\n"
        "받지 않을 영상은 '제외 2,4' 또는 '제외 나머지'(고르지 않은 전부), 되돌리기는 '제외취소 2'.\n"
        + COMMANDS)
# Fixed answers of each question kind, shown as buttons: (choice, label).
OFFER_CHOICES = (('all', '전체 처리'), ('none', '오늘은 없음'))
CONTINUE_CHOICES = (('more', '3시간 더'), ('stop', '중단'))
VALUATION_CHOICES = (('approve_all', '전부 승인'), ('decline_all', '전부 보류'))
ASK_CHOICES = {'valuation': VALUATION_CHOICES}
PROGRESS_BUTTONS = [[('중단', 'p:stop')]]
CONTINUE_REMIND_SECONDS = 3600
ASK_FOOTER = {'valuation': '\n\n버튼으로 한 번에 정하거나, 종목별로는 위 예처럼 글로 답해 주세요. '
                           '이 메시지에 답장해도 됩니다.'}

logger = logging.getLogger('playback_bot')


def load_settings(path=ENV_FILE, *, bot='daily'):
    """Load each bot's token and the owner's existing private chat and user IDs."""
    values = {}
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        key, sep, value = line.partition('=')
        key = key.strip().removeprefix('export ').strip()
        if sep and key.startswith('TELEGRAM_'):
            values[key] = value.strip().strip('"\'')
    token_key = {'daily': 'TELEGRAM_HERMES_BOT_TOKEN', 'report': 'TELEGRAM_REPORT_BOT_TOKEN',
                 'valuation': 'TELEGRAM_VALUATION_BOT_TOKEN'}[bot]
    names = (token_key, 'TELEGRAM_HERMES_CHAT_ID', 'TELEGRAM_HERMES_USER_ID')
    missing = [name for name in names if not values.get(name)]
    if missing:
        raise SystemExit(f'Missing in {path}: {", ".join(missing)}')
    if bot != 'daily':
        bot_id = values[token_key].partition(':')[0]
        other_keys = ('TELEGRAM_HERMES_BOT_TOKEN', 'TELEGRAM_REPORT_BOT_TOKEN',
                      'TELEGRAM_VALUATION_BOT_TOKEN', 'TELEGRAM_APPROVAL_BOT_TOKEN')
        for key in other_keys:
            if key != token_key and values.get(key, '').partition(':')[0] == bot_id:
                raise SystemExit(f'{token_key} must identify a different bot from {key}')
    return tuple(values[name] for name in names)


def chunks(text, size=TELEGRAM_CHUNK):
    """Pieces of at most `size` characters, cut at line ends where a line allows it."""
    pieces, current = [], ''
    for line in text.split('\n'):
        while len(line) > size:
            if current:
                pieces.append(current)
                current = ''
            pieces.append(line[:size])
            line = line[size:]
        candidate = f'{current}\n{line}' if current else line
        if len(candidate) > size:
            pieces.append(current)
            current = line
        else:
            current = candidate
    if current.strip():
        pieces.append(current)
    return pieces


def keyboard(buttons):
    """Inline keyboard JSON from rows of (label, callback data)."""
    return json.dumps({'inline_keyboard': [[{'text': label, 'callback_data': data} for label, data in row]
                                           for row in buttons]}, ensure_ascii=False)


def button_rows(question_id, choices):
    return [[(label, f'q:{question_id}:{choice}') for choice, label in choices]]


def event(update_id, text='', reply_to=None, callback=None, data=None, message_id=None):
    """One update as the bot reads it: a text (maybe a reply to `reply_to`) or a button press."""
    return {'update_id': int(update_id), 'text': text, 'reply_to': reply_to, 'callback': callback,
            'data': data, 'message_id': message_id}


class Telegram:
    def __init__(self, token, chat_id, user_id, timeout=40):
        self._base = f'https://api.telegram.org/bot{token}'
        self.chat_id, self.user_id, self.timeout = str(chat_id), str(user_id), timeout

    def send(self, text, buttons=None, reply_to=None):
        """Sends `text` in pieces; buttons go on the last piece. Returns the message ids."""
        pieces = chunks(text)
        ids = []
        for index, piece in enumerate(pieces):
            params = {'chat_id': self.chat_id, 'text': piece, 'disable_web_page_preview': 'true'}
            if buttons and index == len(pieces) - 1:
                params['reply_markup'] = keyboard(buttons)
            if reply_to and index == 0:
                params['reply_parameters'] = json.dumps({'message_id': int(reply_to),
                                                         'allow_sending_without_reply': True})
            result = self._call('sendMessage', params)
            ids.append(int(result['message_id']))
        return ids

    def edit(self, message_id, text, buttons=None):
        params = {'chat_id': self.chat_id, 'message_id': str(message_id), 'text': text[:4000],
                  'disable_web_page_preview': 'true'}
        if buttons:
            params['reply_markup'] = keyboard(buttons)
        try:
            self._call('editMessageText', params)
        except RuntimeError as error:
            if 'not modified' not in str(error):
                raise

    def clear_buttons(self, message_id):
        try:
            self._call('editMessageReplyMarkup', {'chat_id': self.chat_id, 'message_id': str(message_id),
                                                  'reply_markup': json.dumps({'inline_keyboard': []})})
        except RuntimeError as error:
            if 'not modified' not in str(error):
                raise

    def answer(self, callback_id, text=''):
        self._call('answerCallbackQuery', {'callback_query_id': callback_id, 'text': text[:200]})

    def latest_offset(self):
        """Offset just past whatever is already waiting, so old messages are not replayed."""
        updates = self._call('getUpdates', {'offset': '-1', 'timeout': '0'})
        return (int(updates[-1]['update_id']) + 1) if updates else 0

    def messages(self, offset, timeout):
        """Events (see `event`) from the allowed user in the allowed chat; others come back empty."""
        updates = self._call('getUpdates', {'offset': str(offset), 'timeout': str(timeout),
                                            'allowed_updates': json.dumps(['message', 'callback_query'])},
                             timeout=timeout + 10)
        found = []
        for update in updates or []:
            callback = update.get('callback_query')
            if callback:
                message = callback.get('message') or {}
                chat_ok = str((message.get('chat') or {}).get('id')) == self.chat_id
                user_ok = str((callback.get('from') or {}).get('id')) == self.user_id
                if chat_ok and user_ok:
                    found.append(event(update['update_id'], callback=str(callback.get('id')),
                                       data=str(callback.get('data') or ''), message_id=message.get('message_id')))
                else:
                    logger.info('ignored button %s: chat_ok=%s user_ok=%s', update.get('update_id'), chat_ok, user_ok)
                    found.append(event(update['update_id']))
                continue
            message = update.get('message') or {}
            chat_ok = str((message.get('chat') or {}).get('id')) == self.chat_id
            user_ok = str((message.get('from') or {}).get('id')) == self.user_id
            if not (chat_ok and user_ok and message.get('text')):
                # Why it was ignored, without the content or the ids.
                kinds = sorted(set(message) - {'message_id', 'from', 'chat', 'date', 'text'})
                logger.info('ignored update %s: chat_ok=%s user_ok=%s has_text=%s kinds=%s',
                            update.get('update_id'), chat_ok, user_ok, bool(message.get('text')), kinds[:6])
                found.append(event(update['update_id']))
                continue
            found.append(event(update['update_id'], message.get('text', ''),
                               reply_to=(message.get('reply_to_message') or {}).get('message_id'),
                               message_id=message.get('message_id')))
        return found

    def _call(self, method, params, timeout=None):
        request = urllib.request.Request(f'{self._base}/{method}',
                                         data=urllib.parse.urlencode(params).encode())
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            # Telegram explains a 400 in the body ("message is not modified", "message to edit not found").
            try:
                description = json.loads(error.read().decode()).get('description', '')
            except Exception:
                description = ''
            raise RuntimeError(f'Telegram {method} HTTP {error.code}'
                               + (f': {description[:160]}' if description else '')) from None
        except urllib.error.URLError as error:
            raise RuntimeError(f'Telegram {method} network failure ({type(error.reason).__name__})') from None
        except (http.client.HTTPException, OSError) as error:
            raise RuntimeError(f'Telegram {method} network failure ({type(error).__name__})') from None
        if not payload.get('ok'):
            raise RuntimeError(f"Telegram {method} failed: {payload.get('description', 'unknown')}")
        return payload.get('result')


class Store:
    """Small JSON key-value state that survives restarts."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)')

    def get(self, key, default=None):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.set_many({key: value})

    def set_many(self, values):
        with sqlite3.connect(self.path) as db:
            db.executemany('INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)',
                           [(key, json.dumps(value, ensure_ascii=False)) for key, value in values.items()])


def parse_selection(text, count):
    """Numbers, ranges, '전체' or '없음' → sorted unique item numbers; None if unreadable."""
    text = text.strip()
    if text in ('전체', '모두', 'all'):
        return list(range(1, count + 1))
    if text in ('없음', '안함', 'none', 'skip'):
        return []
    picked = []
    for part in re.split(r'[\s,]+', text):
        if not part:
            continue
        match = re.fullmatch(r'(\d+)(?:[-~](\d+))?', part)
        if not match:
            return None
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= count:
            return None
        picked += [n for n in range(first, last + 1) if n not in picked]
    return picked or None


def minutes(seconds):
    return max(1, round(seconds / 60))


def hours_text(seconds):
    total = round(seconds / 60)
    return f'{total // 60}시간 {total % 60}분' if total >= 60 else f'{total}분'


def day_label(day):
    day = date.fromisoformat(day) if isinstance(day, str) else day
    return f'{day:%m-%d}({WEEKDAYS[day.weekday()]})'


def is_subscription(item):
    return item.get('source') == 'subscription'


def playback_run_label(now):
    """When the supervised playback task next runs: today at PLAYBACK_RUN_TIME, or tomorrow once it has passed."""
    hour, minute = map(int, PLAYBACK_RUN_TIME.split(':'))
    return PLAYBACK_RUN_TIME if (now.hour, now.minute) < (hour, minute) else f'내일 {PLAYBACK_RUN_TIME}'


def format_offer(day, items, in_window, carried, note=None, picked=(), excluded_ids=(),
                 playback=PLAYBACK_RUN_TIME):
    carried_ids = {item['video_id'] for item in carried}
    subscribed = sum(is_subscription(item) for item in items)
    lines = [f'YouTube 요약 후보 · {day_label(day)}',
             f'구독 채널 새 영상 {subscribed}건, 수집 대기 {len(items) - subscribed}건'
             f' (기한 내 미처리 {in_window}건 중)'
             + (f', 이전 목록에서 이월 {len(carried)}건' if carried else '')]
    if note:
        lines.append(note)
    group = None
    for number, item in enumerate(items, start=1):
        current = 'subscription' if is_subscription(item) else 'backlog'
        if current != group:
            group = current
            lines += ['', '[구독 채널 새 영상]' if current == 'subscription'
                      else '[수집 대기 영상 · 내러티브·재생 대기]']
        title = item['title'] if len(item['title']) <= 70 else item['title'][:69] + '…'
        vid = item['video_id']
        marks = [mark for mark, on in (('이월', vid in carried_ids), ('처리 요청', vid in picked),
                                       ('제외', vid in excluded_ids)) if on]
        lines.append(f"{number}. [{item['channel_title']}] {title} · {minutes(item['duration_seconds'])}분"
                     + ''.join(f' · {mark}' for mark in marks))
    if not items:
        lines += ['', '오늘은 새 후보가 없습니다. 아침 브리핑만 보냅니다.']
        return '\n'.join(lines)
    total = sum(item['duration_seconds'] for item in items)
    lines += ['', f'전체 재생 시간 약 {hours_text(total)}', HELP,
              '고른 영상은 바로 화면 자막으로 요약하고, 다 끝나면 아침 브리핑(증시·영상 정리·대시보드)을 '
              f'보냅니다. {BRIEF_DEADLINE_HOUR}:00까지 끝나지 않으면 그때까지 된 것만 담아 보냅니다. '
              f'화면 자막이 없는 영상은 {playback} 예약 작업이 재생·요약해 따로 보냅니다. '
              '고르지도 제외하지도 않은 영상은 다음 날 목록에 다시 올립니다.']
    return '\n'.join(lines)


def format_videos(digest, title):
    """Synthesis first, then each video in a few lines."""
    lines = [f"{title} {len(digest['videos'])}건"]
    if digest.get('synthesis'):
        lines += ['', '종합', digest['synthesis']]
    for number, video in enumerate(digest['videos'], start=1):
        lines += ['', f"{number}. [{video.get('channel') or ''}] {video.get('title') or video['video_id']}"]
        if video.get('overview'):
            lines.append(video['overview'])
        lines += [f'- {point}' for point in video.get('points') or []]
        lines.append(video.get('url') or f"https://youtu.be/{video['video_id']}")
    if digest.get('missing'):
        lines += ['', f"요약 파일을 찾지 못한 영상 {len(digest['missing'])}건: {', '.join(digest['missing'])}"]
    return '\n'.join(lines)


def too_old(item, now):
    """Same rule as queue_consumer._too_old: naive timestamps are UTC."""
    try:
        published = datetime.fromisoformat((item.get('published_at') or '').replace('Z', '+00:00'))
    except ValueError:
        return False
    if published.tzinfo is None:
        published = published.replace(tzinfo=ZoneInfo('UTC'))
    return published < now - timedelta(days=MAX_AGE_DAYS)


def excluded(item):
    """Discovery modes the queue does not process (config.yaml narrative_queue)."""
    modes = (load_config().get('narrative_queue') or {}).get('excluded_discovery_modes') or []
    return (item.get('discovery') or {}).get('mode') in modes


class PlaybackBot:
    def __init__(self, telegram, store, *, fetch_candidates, play, deliver, is_processed,
                 brief=None, digest=None, views=None, valuation=None, valuation_waiting=None,
                 questions=None, clock=time.time):
        self.telegram, self.store = telegram, store
        self.fetch_candidates, self.play, self.deliver = fetch_candidates, play, deliver
        self.is_processed, self.clock = is_processed, clock
        # brief() -> {'market', 'dashboard', 'errors'}; digest(ids) -> {'videos', 'missing', 'synthesis'}
        # views(consume) -> text of the new macro views or None
        self.brief, self.digest, self.views = brief, digest, views
        # valuation(text) -> reply text: the valuation cycle records an approve / decline answer
        # valuation_waiting() -> [{'ticker', 'company', 'noticed_on', 'lapse_on'}] still waiting for one
        self.valuation, self.valuation_waiting = valuation, valuation_waiting
        self.questions = questions or Questions(store.path)

    def now(self):
        return datetime.fromtimestamp(self.clock(), KST)

    def serve(self):
        while True:
            try:
                self.step()
            except RuntimeError as error:
                logger.warning('step failed: %s', error)
                time.sleep(30)
            except Exception:
                logger.exception('step failed')
                time.sleep(30)

    def step(self, poll_timeout=30):
        now = self.now()
        self._prepare_session(now)
        self._maybe_offer(now)
        waiting = not self._runnable(self.store.get('session'))
        updates = self._fetch(poll_timeout if waiting else 0)
        if not self._in_window(now):
            self._prepare_session(self.now())
        for update in updates:
            self._handle(update)
            self.store.set('offset', update['update_id'] + 1)
        session = self.store.get('session')
        if session and not session['queue']:
            self._finish(session)
        elif self._runnable(session):
            self._run_next(session)
        self._maybe_remind(self.now())
        self._maybe_brief(self.now())

    # -- Telegram ---------------------------------------------------------

    def _fetch(self, timeout):
        offset = self.store.get('offset')
        if offset is None:
            offset = self.telegram.latest_offset()
            self.store.set('offset', offset)
        return self.telegram.messages(offset, timeout)

    def _handle(self, update):
        if update.get('callback'):
            logger.info('received button %s: %r', update['update_id'], (update.get('data') or '')[:40])
            self._on_button(update)
        elif update.get('text'):
            logger.info('received update %s: %r%s', update['update_id'], update['text'][:40],
                        ' (reply)' if update.get('reply_to') else '')
            self._on_text(update['text'], reply_to=update.get('reply_to'))

    def _say(self, text, buttons=None, reply_to=None):
        """Sends a message; the message ids, or [] when it could not be sent."""
        try:
            return self.telegram.send(text, buttons=buttons, reply_to=reply_to) or []
        except Exception:
            logger.exception('could not send a Telegram message')
            return []

    def _ack(self, update, text):
        try:
            self.telegram.answer(update['callback'], text)
        except Exception:
            logger.warning('could not answer a button press', exc_info=True)

    def _clear_buttons(self, message_id):
        try:
            self.telegram.clear_buttons(message_id)
        except Exception:
            logger.warning('could not clear buttons of %s', message_id, exc_info=True)

    # -- questions ------------------------------------------------------------

    def _ask(self, kind, text, choices, data=None):
        """Sends a question with buttons for its fixed answers and records it; the id, or None."""
        question_id = self.questions.new_id()
        ids = self._say(headed('ask', text), buttons=button_rows(question_id, choices))
        if not ids:
            return None
        self._end_kind(kind, 'superseded', '새 질문으로 바뀜')
        self.questions.add(kind, ids, self.clock(), data, question_id=question_id)
        return question_id

    def ask_external(self, kind, text):
        """`ask KIND TEXT` from another program (TrillionStack's valuation cycle)."""
        return self._ask(kind, text + ASK_FOOTER.get(kind, ''), ASK_CHOICES[kind])

    def _end(self, question, status, outcome=''):
        """Ends an open question and takes its buttons away so it reads as finished."""
        if question and self.questions.close(question['id'], status, self.clock(), outcome):
            self._clear_buttons(question['message_ids'][-1])

    def _end_kind(self, kind, status, outcome=''):
        for question in self.questions.open(kind):
            self._end(question, status, outcome)

    def _on_button(self, update):
        data = update.get('data') or ''
        if data == 'p:stop':
            session = self.store.get('session')
            self._ack(update, '중단합니다.' if session else '진행 중인 작업이 없습니다.')
            if session:
                self._stop(session, '중단했습니다.')
            elif update.get('message_id'):
                self._clear_buttons(update['message_id'])
            return
        parts = data.split(':')
        question = self.questions.get(parts[1]) if len(parts) == 3 and parts[0] == 'q' else None
        if question is None:
            self._ack(update, '알 수 없는 버튼입니다.')
            return
        if question['kind'] == 'valuation' and self.valuation is None:
            self._ack(update, '가치평가 결정을 새 가치평가 봇에서 보내 주세요.')
            self._end(question, 'superseded', '가치평가 봇으로 이동')
            return
        if question['status'] != 'open':
            self._ack(update, '이미 끝난 질문입니다.')
            if update.get('message_id'):
                self._clear_buttons(update['message_id'])
            return
        choice = parts[2]
        self._ack(update, '받았습니다.')
        if question['kind'] == 'offer':
            self._offer_text({'all': '전체', 'none': '없음'}.get(choice, ''))
        elif question['kind'] == 'continue':
            session = self.store.get('session')
            if session and session.get('awaiting'):
                self._continue_answer(session, choice == 'more')
            else:
                self._end(question, 'superseded', '진행 중인 작업 없음')
        elif question['kind'] == 'valuation':
            self._valuation_answer({'approve_all': '전부 승인', 'decline_all': '전부 보류'}.get(choice, ''))

    def _answer_reply(self, question, text):
        """A Telegram reply to a question message goes to that question; True when handled."""
        kind = question['kind']
        if kind == 'offer':
            offer = self.store.get('offer') or {}
            if question['data'].get('date') != offer.get('date'):
                self._say('지난 목록에 답하셨습니다. 번호가 바뀌었으니 가장 최근 목록의 번호로 답해 주세요. '
                          "'목록'을 보내면 다시 보여 드립니다.")
                return True
            self._offer_text(text)
            return True
        if kind == 'continue':
            session = self.store.get('session')
            if question['status'] != 'open' or not (session and session.get('awaiting')):
                self._say('이미 끝난 질문입니다. ' + self._open_summary())
            elif text.lower() in CONTINUE_WORDS | STOP_WORDS:
                self._continue_answer(session, text.lower() in CONTINUE_WORDS)
            else:
                self._say("'계속' 또는 '중단'으로 답해 주세요.")
            return True
        if kind == 'valuation':
            if self.valuation is None:
                self._say('가치평가 결정을 새 가치평가 봇에서 보내 주세요.')
            elif question['status'] == 'open':
                self._valuation_answer(text)
            else:
                self._say('이 질문은 끝났습니다. ' + self._open_summary())
            return True
        return False

    def _continue_answer(self, session, more):
        question = (self.questions.open('continue') or [None])[-1]
        if more:
            session['budget'] += BUDGET_SECONDS
            session['awaiting'] = False
            self.store.set('session', session)
            self._end(question, 'answered', '계속')
            self._say(f"3시간 더 진행합니다. 남은 {len(session['queue'])}건.")
        else:
            self._end(question, 'answered', '중단')
            self._stop(session, '중단했습니다.')

    def _valuation_answer(self, text):
        self._say(self._valuation_part(text))
        self._valuation_open()

    def _valuation_open(self):
        """Companies still waiting for a valuation decision, or None when that cannot be read.
        A known empty list ends the valuation question (decided here or on the dashboard)."""
        if self.valuation_waiting is None:
            return None
        try:
            waiting = list(self.valuation_waiting() or [])
        except Exception:
            logger.warning('valuation waiting list failed', exc_info=True)
            return None
        if not waiting:
            self._end_kind('valuation', 'answered', '대기 종목 없음')
        return waiting

    def _open_questions(self):
        """[(title, how to answer, what happens without an answer)] for each question still open."""
        found = []
        for question in self.questions.open():
            asked = datetime.fromtimestamp(question['asked_at'], KST)
            if question['kind'] == 'offer':
                found.append((f"영상 선택 · {day_label(question['data'].get('date') or asked.date())} 목록",
                              "번호(예: 1,3,5-8) · '전체' · '없음'",
                              '고르지 않은 영상은 다음 목록에 다시 올립니다'))
            elif question['kind'] == 'continue':
                found.append((f'영상 처리 계속 여부 · {asked:%H:%M}', "'계속' · '중단' (질문의 버튼)",
                              f'{WINDOW_END}:00에 멈추고 다음 날 {WINDOW_START:02d}:00에 자동 재개합니다'))
        if self.valuation is None:
            return found
        waiting = self._valuation_open()
        if waiting:
            names = ', '.join(entry.get('company') or entry['ticker'] for entry in waiting[:5])
            more = f' 외 {len(waiting) - 5}' if len(waiting) > 5 else ''
            lapse = min((entry['lapse_on'] for entry in waiting if entry.get('lapse_on')), default=None)
            found.append((f'가치평가 후보 승인 · 대기 {len(waiting)}종목({names}{more})',
                          "'전부 승인' · '○○ 승인, 나머지 보류' · '전부 보류'",
                          f'{lapse[5:]}부터 차례로 보류로 넘어갑니다' if lapse else '정해진 기한 뒤 보류로 넘어갑니다'))
        elif waiting is None:
            for question in self.questions.open('valuation'):
                asked = datetime.fromtimestamp(question['asked_at'], KST)
                found.append((f'가치평가 후보 승인 · {asked:%m-%d} 고지', "'전부 승인' · '○○ 승인, 나머지 보류'",
                              '정해진 기한 뒤 보류로 넘어갑니다'))
        return found

    def _open_text(self, found=None):
        found = self._open_questions() if found is None else found
        if not found:
            return '답을 기다리는 질문이 없습니다.'
        lines = [f'답을 기다리는 질문 {len(found)}개']
        for number, (title, how, otherwise) in enumerate(found, start=1):
            lines += [f'{number}. {title}', f'   답: {how}', f'   답이 없으면: {otherwise}']
        lines.append("질문 메시지에 '답장'하면 그 질문의 답으로 받습니다.")
        return '\n'.join(lines)

    def _open_summary(self):
        found = self._open_questions()
        return self._open_text(found) if found else '지금 답을 기다리는 질문은 없습니다.'

    def _not_understood(self):
        found = self._open_questions()
        if not found:
            return '알아듣지 못했습니다. 지금 답을 기다리는 질문은 없습니다.\n' + COMMANDS
        return '알아듣지 못했습니다.\n\n' + self._open_text(found) + '\n\n' + HELP

    def _maybe_remind(self, now):
        """Remind once, then hold an unanswered queue until the next processing window."""
        session = self.store.get('session')
        if session and session.get('awaiting') and not self._in_window(now):
            self._end_kind('continue', 'expired', '답 없음')
            self._wait_until_morning(session, f'계속 여부에 답이 없어 {WINDOW_END}:00에 멈췄습니다.')
            return
        for question in self.questions.open('continue'):
            if not (session and session.get('awaiting')):
                self._end(question, 'superseded', '진행 중인 작업 없음')
                continue
            if not question.get('reminded_at') and self.clock() - question['asked_at'] >= CONTINUE_REMIND_SECONDS:
                self.questions.reminded(question['id'], self.clock())
                self._say(headed('remind', "영상 처리 계속 여부에 아직 답이 없습니다. 위 질문의 버튼을 누르거나 "
                                           f"'계속'·'중단'으로 답해 주세요. {WINDOW_END}:00까지 답이 없으면 "
                                           f'다음 날 {WINDOW_START:02d}:00에 재개합니다.'),
                          reply_to=question['message_ids'][-1])

    # -- the day's record ---------------------------------------------------

    def _day(self, now=None):
        """Today's videos and briefing state; a new day starts empty."""
        today = (now or self.now()).date().isoformat()
        day = self.store.get('day')
        if not day or day.get('date') != today:
            day = {'date': today, 'done': [], 'requested': [], 'failed': [], 'briefed': [],
                   'brief_due': False, 'brief_sent': False}
            self.store.set('day', day)
        return day

    def _note(self, key, video_id):
        day = self._day()
        if video_id not in day[key]:
            day[key].append(video_id)
            self.store.set('day', day)

    def _brief_due(self):
        day = self._day()
        day['brief_due'] = True
        self.store.set('day', day)

    # -- daily offer --------------------------------------------------------

    def _maybe_offer(self, now):
        day = now.date().isoformat()
        if now.hour < OFFER_HOUR or self.store.get('offer_date') == day:
            return
        if self.store.get('offer_retry_at', 0) > self.clock():
            return
        try:
            offer = self.fetch_candidates()
        except Exception as error:
            logger.exception('candidate lookup failed')
            failures = self.store.get('offer_failures') or {}
            count = (failures.get('count', 0) if failures.get('date') == day else 0) + 1
            self.store.set('offer_failures', {'date': day, 'count': count})
            quick = count < OFFER_QUICK_RETRIES
            self.store.set('offer_retry_at',
                           self.clock() + (OFFER_QUICK_RETRY_SECONDS if quick else OFFER_RETRY_SECONDS))
            # Right after a boot Docker and the network need a few minutes: tell the user only if it lasts.
            if not quick and self.store.get('offer_error_day') != day:
                self.store.set('offer_error_day', day)
                self._say(headed('info', f'오늘 후보 목록을 만들지 못했습니다. 15분마다 다시 시도합니다. ({error})'))
            return
        user_excluded = self._excluded(now)
        session = self.store.get('session') or {}
        queued = {item['video_id'] for item in session.get('queue', []) + self.store.get('carry', [])}

        # Videos of an earlier list the user neither picked nor excluded follow the new ones:
        # a morning without an answer loses nothing (user request 2026-11-21).
        previous = self.store.get('offer') or {}
        earlier = (previous.get('items') or []) + (previous.get('overflow') or [])
        if previous.get('date') == day:
            # Today's list sent again ('offer' command): today's new videos come back as fresh ones.
            carried_before = set(previous.get('carried') or [])
            earlier = [item for item in earlier if item['video_id'] in carried_before]
        handled = set(previous.get('picked') or [])
        hidden = queued | user_excluded.keys()
        carried = list({item['video_id']: item for item in earlier
                        if item['video_id'] not in hidden and item['video_id'] not in handled
                        and not self.is_processed(item) and not too_old(item, now) and not excluded(item)}.values())
        seen = hidden | {item['video_id'] for item in carried}
        # A subscription upload enters the list on one day; after that only the carry-over brings it back.
        offered = {vid: when for vid, when in (self.store.get('offered') or {}).items()
                   if (now.date() - date.fromisoformat(when)).days <= OFFERED_KEEP_DAYS}
        fresh = [item for item in offer['items'] if item['video_id'] not in seen
                 and not (is_subscription(item) and offered.get(item['video_id'], day) != day)]
        config = load_config()
        pool = fresh + carried
        items = (prioritize_channels([i for i in pool if is_subscription(i)], lambda item: item.get('channel_id'), config)
                 + prioritize_channels([i for i in pool if not is_subscription(i)],
                                       lambda item: item.get('channel_id'), config))[:OFFER_SIZE]
        shown = {item['video_id'] for item in items}
        # Beyond OFFER_SIZE: kept for the next list instead of being dropped.
        overflow = [item for item in pool if item['video_id'] not in shown]
        offered.update({item['video_id']: day for item in items if is_subscription(item)})
        note = ('구독 채널 목록을 읽지 못해 수집 대기 영상만 보냅니다: ' + offer['subscription_error']
                if offer.get('subscription_error') else None)
        if overflow:
            note = (note + '\n' if note else '') + f'목록에 다 싣지 못한 {len(overflow)}건은 다음 목록으로 넘깁니다.'
        self._day(now)
        text = format_offer(day, items, offer['in_window'], carried, note, playback=playback_run_label(now))
        if items:
            self._ask('offer', text, OFFER_CHOICES, {'date': day})
        else:
            self._end_kind('offer', 'superseded', '새 목록으로 넘어감')
            self._say(headed('info', text))
        logger.info('offer sent for %s: %s items, %s carried, %s overflow', day, len(items), len(carried), len(overflow))
        self.store.set('offer', {'date': day, 'items': items, 'in_window': offer['in_window'], 'picked': [],
                                 'carried': [item['video_id'] for item in carried], 'overflow': overflow,
                                 'sent_at': self.clock()})
        self.store.set('offer_date', day)
        self.store.set('offered', offered)
        if not items and (not session.get('queue') or session.get('paused')):
            self._brief_due()

    # -- user messages ------------------------------------------------------

    def _on_text(self, text, reply_to=None):
        text = text.strip()
        question = self.questions.by_message(reply_to) if reply_to else None
        if question and self._answer_reply(question, text):
            return
        if text.lower() in QUESTION_WORDS:
            self._say(self._open_summary())
            return
        if text.lower() in HELP_WORDS:
            self._say(HELP + '\n\n' + self._open_summary())
            return
        if self.valuation is not None and VALUATION_WORDS.search(text):
            self._valuation_answer(text)
            return
        session = self.store.get('session')
        if text.lower() in STATUS_WORDS:
            self._say(self._status(session))
            return
        if text.lower() in LIST_WORDS:
            offer = self.store.get('offer')
            if offer:
                carried = [item for item in offer['items'] if item['video_id'] in (offer.get('carried') or [])]
                self._say(format_offer(offer['date'], offer['items'], offer['in_window'], carried,
                                       picked=offer.get('picked') or [], excluded_ids=self._excluded(),
                                       playback=playback_run_label(self.now())))
            else:
                self._say('아직 오늘 후보 목록이 없습니다. 08:00에 보내 드립니다.')
            return
        if text.lower() in BRIEF_WORDS:
            self._send_brief(again=True)
            return
        if session and session.get('awaiting') and text.lower() in CONTINUE_WORDS | STOP_WORDS:
            self._continue_answer(session, text.lower() in CONTINUE_WORDS)
            return
        if session and session.get('paused') and text.lower() in CONTINUE_WORDS:
            session.update(paused=False, retry_at=0, note='')
            if session['elapsed'] >= session['budget']:
                session['budget'] += BUDGET_SECONDS
            self.store.set('session', session)
            self._say(f"남은 {len(session['queue'])}건의 처리를 재개합니다.")
            self._update_progress(session)
            return
        if text.lower() in STOP_WORDS:
            if session:
                self._stop(session, '중단했습니다.')
            else:
                self._say('진행 중인 작업이 없습니다.')
            return
        self._offer_text(text)

    def _offer_text(self, text):
        """An answer to the video list: numbers, '전체', '없음' or an exclusion."""
        if text.startswith(EXCLUDE_WORD):
            self._exclude(text[len(EXCLUDE_WORD):].strip())
            return
        if EXCLUDE_REST_TEXT.match(text):
            self._exclude('나머지')
            return
        numbers = EXCLUDE_NUMBERS_TEXT.match(text)
        if numbers:
            self._exclude(numbers[1].strip())
            return
        offer = self.store.get('offer')
        if not offer:
            self._say('아직 오늘 후보 목록이 없습니다. 08:00에 보내 드립니다.')
            return
        picked = parse_selection(text, len(offer['items']))
        if picked is None:
            self._say(self._not_understood())
            return
        session = self.store.get('session')
        if not picked:
            self._end_kind('offer', 'answered', '없음')
            self._say('오늘 목록에서 영상을 추가하지 않습니다.' + self._leftover_hint(offer))
            if not session or not session['queue'] or session.get('paused'):
                self._brief_due()
            return
        previous_picks = offer.get('picked') or []
        selected_items = [offer['items'][number - 1] for number in picked]
        chosen = [item for item in selected_items if item['video_id'] not in previous_picks]
        if not chosen:
            self._say('이미 처리 요청한 영상입니다.')
            return
        # Picking a video undoes its exclusion; preserve the selection across retries.
        offer['picked'] = previous_picks + [item['video_id'] for item in chosen]
        user_excluded = self._excluded()
        for item in chosen:
            user_excluded.pop(item['video_id'], None)
        existing_session = bool(session)
        if session:
            queued = {item['video_id'] for item in session['queue']}
            chosen = [item for item in chosen if item['video_id'] not in queued]
            session['queue'].extend(chosen)
        else:
            session = self._new_session(chosen, self.now())
        self.store.set_many({'offer': offer, 'session': session, 'excluded': user_excluded})
        self._end_kind('offer', 'answered', f'{len(picked)}건 선택')
        logger.info('selected %s', [item['video_id'] for item in chosen])
        if existing_session:
            self._say(f"{len(chosen)}건을 추가했습니다. 남은 {len(session['queue'])}건." + self._leftover_hint(offer))
        else:
            total = sum(item['duration_seconds'] for item in chosen)
            start = '' if self._in_window(self.now()) else f' {WINDOW_START:02d}:00부터 시작합니다.'
            self._say(f'{len(chosen)}건을 처리합니다. 재생 시간 약 {hours_text(total)}.{start}' + self._leftover_hint(offer))
        self._update_progress(session)

    # -- the progress message -------------------------------------------------

    def _progress_text(self, session, playing=None, final=None):
        """One message for the whole session, edited after each video (no message per video)."""
        log = session.get('log') or []
        total = len(log) + len(session['queue'])
        finished = sum(entry['mark'] == '✓' for entry in log)
        head = final or f'영상 처리 {finished}/{total} 완료'
        lines = [f"{LABELS['done' if final else 'progress']} · {head} · 처리 시간 {hours_text(session['elapsed'])}"]
        rows = [f"{entry['mark']} [{entry['channel']}] {entry['title']}" + (f" — {entry['note']}" if entry.get('note') else '')
                for entry in log]
        for item in session['queue']:
            mark = '▶' if playing and item['video_id'] == playing else '·'
            rows.append(f"{mark} [{item['channel_title']}] {item['title'][:40]}"
                        + (' (처리 중)' if mark == '▶' else ''))
        if len(rows) > 24:
            hidden = len(rows) - 24
            rows = [f'… 앞의 {hidden}건 생략'] + rows[hidden:]
        lines += rows
        if session.get('note') and not final:
            lines.append(session['note'])
        if session.get('paused') and not final:
            lines.append("재개하려면 '계속'.")
        elif not final:
            lines.append("멈추려면 [중단] 버튼이나 '중단'.")
        return '\n'.join(lines)

    def _update_progress(self, session, playing=None, final=None):
        text = self._progress_text(session, playing, final)
        if text == session.get('progress_text'):
            return
        buttons = None if final or session.get('paused') else PROGRESS_BUTTONS
        message_id = session.get('progress_id')
        try:
            if not message_id:
                raise RuntimeError('no progress message yet')
            self.telegram.edit(message_id, text, buttons=buttons)
        except Exception as error:
            if message_id:
                logger.warning('progress edit failed, sending a new message: %s', error)
            ids = self._say(text, buttons=buttons)
            session['progress_id'] = ids[-1] if ids else None
        session['progress_text'] = text
        if not final:      # a finished session is already gone from the store
            self.store.set('session', session)

    def _log(self, session, item, mark, note=''):
        session.setdefault('log', []).append({'video_id': item['video_id'], 'mark': mark, 'note': note,
                                              'channel': item['channel_title'], 'title': item['title'][:40]})

    # -- exclusions ---------------------------------------------------------

    def _excluded(self, now=None):
        """{video_id: day excluded}; entries older than EXCLUDED_KEEP_DAYS are forgotten."""
        today = (now or self.now()).date()
        stored = self.store.get('excluded') or {}
        kept = {vid: when for vid, when in stored.items()
                if (today - date.fromisoformat(when)).days <= EXCLUDED_KEEP_DAYS}
        if len(kept) != len(stored):
            self.store.set('excluded', kept)
        return kept

    def _leftover_hint(self, offer):
        """Tells how many listed videos will return tomorrow and how to drop them."""
        handled = set(offer.get('picked') or []) | set(self._excluded())
        left = sum(item['video_id'] not in handled for item in offer['items'])
        if not left:
            return ''
        return (f"\n고르지 않은 {left}건은 내일 목록에 다시 올립니다. "
                "받지 않을 영상은 '제외 번호' 또는 '제외 나머지'로 빼 주세요.")

    def _exclude(self, rest):
        """'제외 2,5' / '제외 나머지' drops listed videos from later lists; '제외취소 2' undoes it."""
        offer = self.store.get('offer')
        if not offer:
            self._say('아직 오늘 후보 목록이 없습니다. 08:00에 보내 드립니다.')
            return
        items = offer['items']
        undo = rest.startswith(UNDO_WORD)
        if undo:
            rest = rest[len(UNDO_WORD):].strip()
        picked = set(offer.get('picked') or [])
        user_excluded = self._excluded()
        if rest in REST_WORDS:
            numbers = list(range(1, len(items) + 1))
        else:
            numbers = parse_selection(rest, len(items)) if rest not in ('없음', '안함', 'none', 'skip') else None
        if not numbers:
            self._say("제외할 번호를 적어 주세요. 예: '제외 2,4', '제외 3-6', '제외 나머지'. "
                      "되돌리기는 '제외취소 2'.")
            return
        targets = [items[number - 1] for number in numbers]
        if undo:
            undone = [item for item in targets if user_excluded.pop(item['video_id'], None)]
            self.store.set('excluded', user_excluded)
            self._say(f'{len(undone)}건의 제외를 취소했습니다. 고르지 않으면 다음 목록에 다시 올립니다.'
                      if undone else '제외한 영상이 아닙니다.')
            return
        # Picked videos are being processed: '중단' stops them, '제외' leaves them alone.
        skipped = [item for item in targets if item['video_id'] in picked]
        added = [item for item in targets if item['video_id'] not in picked and item['video_id'] not in user_excluded]
        today = self.now().date().isoformat()
        user_excluded.update({item['video_id']: today for item in added})
        self.store.set('excluded', user_excluded)
        logger.info('excluded %s', [item['video_id'] for item in added])
        lines = [f'{len(added)}건을 제외했습니다. 앞으로 추천하지 않습니다.' if added
                 else '새로 제외한 영상이 없습니다.']
        lines += [f"- [{item['channel_title']}] {item['title'][:50]}" for item in added[:10]]
        if len(added) > 10:
            lines.append(f'- 외 {len(added) - 10}건')
        if skipped:
            lines.append(f'처리 요청한 {len(skipped)}건은 제외하지 않았습니다.')
        if added:
            lines.append("되돌리려면 '제외취소 번호'(오늘 목록 번호).")
        self._say('\n'.join(lines))

    # -- processing ---------------------------------------------------------

    def _new_session(self, items, now):
        return {'queue': items, 'work_date': now.date().isoformat(), 'done': [], 'failed': [],
                'elapsed': 0, 'budget': BUDGET_SECONDS, 'awaiting': False, 'retry_at': 0,
                'deferred': [], 'log': []}

    def _in_window(self, now):
        return WINDOW_START <= now.hour < WINDOW_END

    def _next_opening(self, now):
        opening = now.replace(hour=WINDOW_START, minute=0, second=0, microsecond=0)
        return opening if now < opening else opening + timedelta(days=1)

    def _prepare_session(self, now):
        if not self._in_window(now):
            return
        session = self.store.get('session')
        today = now.date().isoformat()
        if session:
            work_date = session.get('work_date')
            if not work_date:
                work_date = (self.store.get('day') or self.store.get('offer') or {}).get('date')
            if work_date != today:
                session.update(work_date=today, elapsed=0, budget=BUDGET_SECONDS, awaiting=False, retry_at=0)
                session.pop('note', None)
                self.store.set('session', session)
                self._end_kind('continue', 'expired', '새 처리 시간 시작')
            elif 'work_date' not in session:
                session['work_date'] = today
                self.store.set('session', session)
        carry = self.store.get('carry', [])
        if carry and self.store.get('carry_after', 0) <= now.timestamp():
            session = session or self._new_session([], now)
            queued = {item['video_id'] for item in session['queue']}
            session['queue'].extend(item for vid, item in {item['video_id']: item for item in carry}.items()
                                    if vid not in queued)
            self.store.set_many({'session': session, 'carry': [], 'carry_after': 0})

    def _runnable(self, session):
        return bool(session and session['queue'] and not session.get('awaiting')
                    and not session.get('paused')
                    and session.get('retry_at', 0) <= self.clock() and self._in_window(self.now()))

    def _run_next(self, session):
        if session['elapsed'] >= session['budget']:
            left = sum(item['duration_seconds'] for item in session['queue'])
            question = self._ask(
                'continue', f"영상 처리 계속 여부\n처리 시간이 {hours_text(session['elapsed'])}가 되어 멈췄습니다. "
                f"{self._counts(session)}. 남은 {len(session['queue'])}건(재생 약 {hours_text(left)}).\n"
                "3시간 더 진행할까요? 버튼을 누르거나 '계속' 또는 '중단'으로 답해 주세요.\n"
                f'답이 없으면 1시간 뒤 한 번 더 묻고, 남은 영상은 다음 날 {WINDOW_START:02d}:00에 재개합니다.',
                CONTINUE_CHOICES)
            if question:
                session['awaiting'] = True
                self.store.set('session', session)
            return
        ordered = prioritize_channels(session['queue'], lambda item: item.get('channel_id'), load_config())
        if ordered != session['queue']:
            session['queue'] = ordered
            self.store.set('session', session)
        item = ordered[0]
        now = self.now()
        if self.is_processed(item) or too_old(item, now) or excluded(item):
            session['queue'].pop(0)
            self.store.set('session', session)
            return
        window_end = now.replace(hour=WINDOW_END, minute=0, second=0, microsecond=0)
        reserved = timedelta(seconds=item['duration_seconds'] * 1.15 + 300)
        if reserved > timedelta(hours=WINDOW_END - WINDOW_START):
            session['queue'].pop(0)
            session['failed'].append(item['video_id'])
            self._note('failed', item['video_id'])
            self._log(session, item, '✕', '하루 처리 시간 안에 끝낼 수 없는 길이')
            self.store.set('session', session)
            self._update_progress(session)
            return
        if now + reserved > window_end:
            self._wait_until_morning(session, f"다음 영상({minutes(item['duration_seconds'])}분)을 "
                                     f'{WINDOW_END}:00 전에 끝낼 수 없어 오늘은 여기까지 합니다.')
            return
        started = self.clock()
        stop = self._stop_watch()
        self._update_progress(session, playing=item['video_id'])
        logger.info('playing %s (%ss)', item['video_id'], item['duration_seconds'])
        try:
            outcome = self.play(item, stop)
        except PlaybackStopped as error:
            logger.warning('session stopped on %s: %s', item['video_id'], error)
            session = self.store.get('session') or session
            session['elapsed'] += self.clock() - started
            self._wait_until_morning(session, f'재생을 멈췄습니다: {error}.')
            return
        if outcome['status'] == 'ready':
            try:
                outcome = dict(outcome, **self.deliver(item['video_id']))
                if outcome.get('busy'):
                    outcome['status'] = 'busy'
            except Exception as error:
                outcome = {'status': 'failed', 'error': f'summary: {error}'}
        session = self.store.get('session') or session
        session['elapsed'] += self.clock() - started
        logger.info('outcome %s %s', item['video_id'], outcome)
        if outcome['status'] == 'busy':
            session['retry_at'] = self.clock() + 600
            self.store.set('session', session)
            reason = '해당 영상의 요약이 진행 중' if outcome.get('busy') else '다른 녹음(강의 등)이 진행 중'
            session['note'] = f'잠시 대기: {reason}이라 10분 뒤 다시 시도합니다.'
            self._update_progress(session)
            return
        if outcome['status'] == 'stopped':
            self._stop(session, '현재 영상을 멈추고 중단했습니다.')
            return
        session['queue'].pop(0)
        session['note'] = ''
        updates = {'session': session}
        if outcome['status'] == 'ready':
            session['done'].append(item['video_id'])
            self._note('done', item['video_id'])
            self._log(session, item, '✓')
        elif outcome['status'] == 'requested':
            session.setdefault('requested', []).append(item['video_id'])
            self._note('requested', item['video_id'])
            self._log(session, item, '↻', f'재생 요청: 화면 자막 없음, {playback_run_label(self.now())} 예약 작업이 재생합니다')
        elif outcome['status'] == 'deferred':
            session.setdefault('deferred', []).append(item['video_id'])
            updates.update(carry=self.store.get('carry', []) + [item],
                           carry_after=self._next_opening(self.now()).timestamp())
            self._log(session, item, '…', '재생·전사 대기: 일반 브라우저에서 재생 후 요약을 재개합니다')
        else:
            session['failed'].append(item['video_id'])
            self._note('failed', item['video_id'])
            self._log(session, item, '✕', f"실패: {outcome.get('error', '')[:120]}")
        self.store.set_many(updates)
        self._update_progress(session)

    def _stop_watch(self):
        """Callback for the player: answers '상태' and returns True once '중단' (text or button) arrives."""
        state = {'polled': self.clock(), 'stop': False}

        def stop_requested():
            if state['stop'] or self.clock() - state['polled'] < STOP_POLL_SECONDS:
                return state['stop']
            state['polled'] = self.clock()
            try:
                updates = self._fetch(0)
            except Exception:
                logger.warning('Telegram poll during playback failed', exc_info=True)
                return False
            for update in updates:
                text = (update.get('text') or '').strip()
                if update.get('data') == 'p:stop':
                    self._ack(update, '중단합니다.')
                    state['stop'] = True
                elif text.lower() in STOP_WORDS:
                    state['stop'] = True
                else:
                    self._handle(update)
                self.store.set('offset', update['update_id'] + 1)
            return state['stop']

        return stop_requested

    def _counts(self, session):
        return (f"완료 {len(session['done'])}건, 실패 {len(session['failed'])}건, "
                f"재생 요청 {len(session.get('requested', []))}건, 재생·전사 대기 {len(session.get('deferred', []))}건, "
                f"처리 시간 {hours_text(session['elapsed'])}")

    def _stop(self, session, message):
        # Include deferred picks so a manual stop also covers tomorrow's retries.
        queued = {item['video_id']: item for item in self.store.get('carry', []) + session['queue']}
        session.update(queue=list(queued.values()), paused=True, awaiting=False, note='사용자 요청으로 중단됨')
        self.store.set_many({'session': session, 'carry': [], 'carry_after': 0})
        self._end_kind('continue', 'superseded', '사용자 중단')
        self._update_progress(session)
        self._say(headed('info', f"{message} {self._counts(session)}. 남은 {len(session['queue'])}건은 "
                                 "'계속'으로 재개할 수 있습니다."))
        self._session_ended()

    def _wait_until_morning(self, session, message):
        opening = self._next_opening(self.now())
        note = f'{opening:%m-%d %H:%M}에 자동으로 재개합니다.'
        session.update(awaiting=False, retry_at=opening.timestamp(), note=note)
        self.store.set('session', session)
        self._update_progress(session)
        self._say(headed('info', f"{message} {self._counts(session)}. 남은 {len(session['queue'])}건은 {note}"))
        self._session_ended()

    def _finish(self, session):
        self.store.set('session', None)
        self._end_kind('continue', 'superseded', '작업 종료')
        self._update_progress(session, final='선택한 영상 처리 마침')
        self._say(headed('done', f'선택한 영상 처리를 마쳤습니다. {self._counts(session)}.'))
        self._session_ended()

    def _session_ended(self):
        """Brief now, or follow a brief already sent with the videos finished after it."""
        day = self._day()
        if not day['brief_sent']:
            self._brief_due()
            return
        later = [vid for vid in day['done'] if vid not in day['briefed']]
        if later:
            self._say(headed('brief', self._video_part(later, '[추가 영상 정리]')))
            day = self._day()
            day['briefed'] += later
            self.store.set('day', day)

    def _status(self, session):
        if not session:
            carry = self.store.get('carry', [])
            if carry:
                return f'재생·전사 대기 {len(carry)}건. 처리 시간에 자동으로 다시 시도합니다.'
            return '진행 중인 작업이 없습니다.'
        if session.get('paused'):
            state = "중단됨 · '계속'으로 재개"
        elif session.get('awaiting'):
            state = '계속 여부 답변 대기'
        elif session.get('retry_at', 0) > self.clock():
            state = '처리 대기 · ' + (session.get('note') or '')
        elif not self._in_window(self.now()):
            state = f'처리 대기 · {self._next_opening(self.now()):%m-%d %H:%M} 자동 시작'
        else:
            state = '처리 중'
        return (f"{state}: 완료 {len(session['done'])}건, 실패 {len(session['failed'])}건, "
                f"재생 요청 {len(session.get('requested', []))}건, 재생·전사 대기 {len(session.get('deferred', []))}건, "
                f"남은 {len(session['queue'])}건, 처리 시간 {hours_text(session['elapsed'])} "
                f"/ 확인 시점 {hours_text(session['budget'])}")

    # -- morning briefing ---------------------------------------------------

    def _maybe_brief(self, now):
        if self.brief is None or now.hour < OFFER_HOUR:
            return
        today = now.date().isoformat()
        day = self.store.get('day')
        if day and day.get('date') == today and day.get('brief_sent'):
            return
        offered = self.store.get('offer_date') == today
        if (offered and day and day.get('date') == today and day.get('brief_due')) \
                or now.timestamp() >= self._brief_deadline(now, offered):
            self._send_brief()

    def _brief_deadline(self, now, offered):
        """10:00, or two hours after a list sent at or after 10:00; 12:00 when no list went out."""
        if not offered:
            return now.replace(hour=BRIEF_FALLBACK_HOUR, minute=0, second=0, microsecond=0).timestamp()
        deadline = now.replace(hour=BRIEF_DEADLINE_HOUR, minute=0, second=0, microsecond=0).timestamp()
        sent_at = (self.store.get('offer') or {}).get('sent_at')
        if sent_at is not None and sent_at >= deadline:
            deadline = sent_at + LATE_OFFER_GRACE_SECONDS
        return deadline

    def _video_part(self, video_ids, title):
        if not video_ids:
            return f'{title}\n오늘 요약한 구독 영상이 없습니다.'
        try:
            return format_videos(self.digest(video_ids), title)
        except Exception as error:
            logger.exception('video digest failed')
            return (f'{title}\n영상 정리를 만들지 못했습니다({str(error)[:160]}). '
                    f'요약 {len(video_ids)}건은 Youtube_summary/summaries 폴더에 있습니다.')

    def _valuation_part(self, text):
        try:
            return self.valuation(text)
        except Exception as error:
            logger.exception('valuation reply failed')
            return f'가치평가 순환 결정을 기록하지 못했습니다({str(error)[:160]}). 포털 화면에서 승인해 주세요.'

    def _views_part(self, consume):
        """New macro views since the last briefing; nothing when there are none or the ledger fails."""
        if self.views is None:
            return None
        try:
            return self.views(consume)
        except Exception:
            logger.exception('macro views failed')
            return None

    def _send_brief(self, again=False):
        """The briefing messages, numbered: market, videos, new macro views (when any), dashboard;
        then the questions still waiting for an answer, once."""
        if self.brief is None:
            self._say('브리핑 구성 요소가 연결되지 않았습니다.')
            return
        now = self.now()
        day = self._day(now)
        videos = list(day['done']) if again else [vid for vid in day['done'] if vid not in day['briefed']]
        try:
            data = self.brief()
            market, dashboard = data['market'], data['dashboard']
            if data.get('errors'):
                logger.warning('brief errors: %s', data['errors'])
        except Exception as error:
            logger.exception('morning brief failed')
            market = dashboard = f'자료를 만들지 못했습니다({str(error)[:160]}).'
        notes = []
        session = self.store.get('session')
        if session and session['queue'] and session.get('paused'):
            notes.append(f"사용자 요청으로 남은 {len(session['queue'])}건의 처리를 멈췄습니다.")
        elif session and session['queue']:
            notes.append(f"처리 중인 {len(session['queue'])}건은 끝나면 추가로 보냅니다.")
        waiting = [vid for vid in day['requested'] if vid not in day['done']]
        if waiting:
            notes.append(f'화면 자막이 없는 {len(waiting)}건은 {playback_run_label(now)} 재생 작업이 요약해 따로 보냅니다.')
        if day['failed']:
            notes.append(f"요약하지 못한 영상 {len(day['failed'])}건.")
        if self.questions.open('offer'):
            notes.append('오늘 영상 목록에 아직 답이 없습니다. 지금 번호로 답해도 처리하고 정리를 따로 보냅니다.')
        parts = [f'[증시]\n{market}',
                 self._video_part(videos, '[구독 영상 정리]') + ('\n\n' + '\n'.join(notes) if notes else '')]
        views = self._views_part(consume=not again)
        if views:
            parts.append(views)
        parts.append(f'[기억해 둘 것]\n\n{dashboard}')
        for number, part in enumerate(parts, start=1):
            self._say(f"{LABELS['brief']} · 아침 브리핑 {number}/{len(parts)} · {day_label(now.date())}\n\n{part}")
        found = self._open_questions()
        if found:
            self._say(headed('ask', self._open_text(found)))
        day = self._day(now)
        day['briefed'] = sorted(set(day['briefed']) | set(videos))
        day['brief_sent'] = True
        self.store.set('day', day)
        logger.info('brief sent for %s with %s videos', day['date'], len(videos))


# -- real collaborators ------------------------------------------------------

def _container(*args, timeout):
    result = subprocess.run(['docker', 'exec', '-w', '/opt/airflow/src', CONTAINER, 'python', 'main.py', *args],
                            capture_output=True, text=True, timeout=timeout)
    lines = [line for line in result.stdout.splitlines() if line.startswith('{')]
    if not lines:
        raise RuntimeError(f'main.py {args[0]} exit {result.returncode}: {result.stderr[-300:]}')
    return json.loads(lines[-1])


def fetch_candidates():
    # A margin beyond the offer: subscription uploads offered on an earlier day drop out here.
    return _container('--candidates', str(OFFER_SIZE * 2), timeout=300)


def fetch_brief():
    result = subprocess.run([sys.executable, str(MORNING_BRIEF), '--json'], capture_output=True, text=True,
                            timeout=240, cwd=str(MORNING_BRIEF.parents[1]))
    lines = [line for line in result.stdout.splitlines() if line.startswith('{')]
    if not lines:
        raise RuntimeError(f'morning_brief exit {result.returncode}: {result.stderr[-300:]}')
    return json.loads(lines[-1])


def record_valuation(text):
    """TrillionStack's valuation cycle reads the answer and records it; its stdout is the chat reply."""
    python = VALUATION_PYTHON if VALUATION_PYTHON.exists() else Path(sys.executable)
    result = subprocess.run([str(python), str(VALUATION_CYCLE), 'reply', '--text', text], capture_output=True,
                            text=True, timeout=600, cwd=str(VALUATION_CYCLE.parents[1]))
    if result.stderr.strip():
        logger.info('valuation reply exit %s: %s', result.returncode, result.stderr[-500:])
    if result.stdout.strip():
        return result.stdout.strip()
    raise RuntimeError(f'valuation_cycle exit {result.returncode}: {result.stderr[-200:]}')


def fetch_valuation_waiting():
    """Companies told about and still waiting for a decision (`valuation_cycle.py waiting --json`)."""
    python = VALUATION_PYTHON if VALUATION_PYTHON.exists() else Path(sys.executable)
    result = subprocess.run([str(python), str(VALUATION_CYCLE), 'waiting', '--json'], capture_output=True,
                            text=True, timeout=120, cwd=str(VALUATION_CYCLE.parents[1]))
    lines = [line for line in result.stdout.splitlines() if line.startswith('{')]
    if result.returncode != 0 or not lines:
        raise RuntimeError(f'valuation_cycle waiting exit {result.returncode}: {result.stderr[-200:]}')
    return json.loads(lines[-1]).get('waiting') or []


def fetch_views(consume=True):
    """'[새 매크로 견해]' lines from the PersonalAgent ledger; consume marks them as briefed."""
    python = PERSONAL_AGENT / '.venv' / 'bin' / 'python'
    args = [str(python if python.exists() else 'python3'), '-m', 'macro_views', 'morning', '--json']
    result = subprocess.run(args + (['--consume'] if consume else []), capture_output=True, text=True,
                            timeout=60, cwd=str(PERSONAL_AGENT))
    lines = [line for line in result.stdout.splitlines() if line.startswith('{')]
    if not lines:
        raise RuntimeError(f'macro_views exit {result.returncode}: {result.stderr[-300:]}')
    payload = json.loads(lines[-1])
    if payload.get('error'):
        logger.warning('macro views: %s', payload['error'])
    return payload.get('text')


def fetch_digest(video_ids):
    ids = ','.join(video_ids)
    return _container(f'--brief-digest={ids}', timeout=600)


def deliver(video_id):
    # Zero written without errors means NAR-08 delivered the same transcript first.
    result = _container(f'--deliver-ready={video_id}', timeout=900)
    if result['errors']:
        raise RuntimeError(f'summaries not written: {result}')
    return result


def destinations(item, queue=None):
    """Outputs a picked video gets: subscription → daily; waiting job → its own; NarrativeRadar → both."""
    if is_subscription(item):
        return ('daily',)
    if item.get('source') == 'waiting':
        own = (queue or PlaybackQueue()).destinations(item['video_id'])
        if own:
            return tuple(own)
    return ('narrative', 'daily')


def is_processed(item):
    state = StateManager()
    queue = PlaybackQueue()
    video_id = item['video_id']
    return all(state.is_video_processed(video_id, destination) or queue.delivery_output(video_id, destination)
               for destination in destinations(item, queue))


def play(item, stop_requested):
    queue = PlaybackQueue()
    state = StateManager()
    payload = {key: item.get(key) for key in ('video_id', 'title', 'channel_title', 'channel_id',
                                              'channel_handle', 'published_at', 'url', 'discovery')}
    # A waiting playback job keeps its own destinations.
    if item.get('source') != 'waiting':
        for destination in destinations(item, queue):
            if not state.is_video_processed(item['video_id'], destination):
                queue.enqueue(payload, 'user_selected', destination)
    job = queue.get(item['video_id'])
    if job is None or job['status'] == 'ready':
        return {'status': 'ready', 'chars': 0}
    automated = (load_config().get('transcript_fallback') or {}).get('automated_playback') is True
    if job['next_action'] == 'playback' and not automated:
        outcome = {'status': 'deferred', 'next_action': 'playback'}
    else:
        try:
            with AutoPlayer(queue) as player:
                outcome = player.play(item, stop_requested)
        except CaptureBusy as error:
            # A course recording holds the lock: retry later instead of ending the session.
            return {'status': 'busy', 'error': str(error)}
    if outcome['status'] == 'deferred' and outcome.get('next_action') == 'playback':
        queue.request_playback(item['video_id'], item)
        return {'status': 'requested'}
    return outcome


class ValuationBot(PlaybackBot):
    """Process valuation questions in a private chat with its own SQLite ledger and update offset."""

    def __init__(self, telegram, store, *, valuation=record_valuation, valuation_waiting=fetch_valuation_waiting):
        super().__init__(telegram, store, fetch_candidates=None, play=None, deliver=None, is_processed=None,
                         valuation=valuation, valuation_waiting=valuation_waiting)

    def step(self, poll_timeout=30):
        # Read the initial /start even when the owner sent it before launching the worker.
        for update in self.telegram.messages(self.store.get('offset', 0), poll_timeout):
            self._handle(update)
            self.store.set('offset', update['update_id'] + 1)

    def _on_text(self, text, reply_to=None):
        text = text.strip()
        question = self.questions.by_message(reply_to) if reply_to else None
        if question and self._answer_reply(question, text):
            return
        if VALUATION_WORDS.search(text):
            self._valuation_answer(text)
            return
        self._say("'질문'을 보내면 대기 종목을 볼 수 있습니다. 예: '○○ 승인, 나머지 보류'\n\n"
                  + self._open_summary())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', choices=('serve', 'offer', 'notify', 'brief', 'digest', 'questions',
                                            'valuation-serve', 'valuation-notify', 'ask'),
                        help="serve: run forever; offer: send today's offer now; notify: send TEXT; "
                             "brief: send today's briefing now; digest: send the summaries of IDS; "
                             "valuation-serve: read the valuation bot; valuation-notify: send valuation information; "
                             "ask: send a valuation question with buttons; "
                             "questions: print the questions waiting for an answer")
    parser.add_argument('args', nargs='*', help='notify: TEXT; digest: comma-separated IDS; ask: KIND TEXT')
    parser.add_argument('--kind', default='info', choices=sorted(LABELS),
                        help='notify: header of the message (info, report, done, brief, ...)')
    args = parser.parse_args()
    if args.command in {'notify', 'valuation-notify'}:
        if not args.args:
            parser.error(f'{args.command} needs TEXT')
        if args.command == 'valuation-notify':
            kind, send_bot = 'info', 'valuation'
        else:
            kind = args.kind
            send_bot = 'report' if kind == 'report' else 'daily'
        Telegram(*load_settings(bot=send_bot)).send(headed(kind, ' '.join(args.args)))
        return
    if args.command == 'digest':
        # Used by the supervised playback task: the afternoon summaries of the played videos.
        ids = [vid for vid in (args.args[0] if args.args else '').split(',') if vid]
        if not ids:
            parser.error('digest needs IDS')
        Telegram(*load_settings()).send(headed('brief', format_videos(fetch_digest(ids), '[오후 영상 정리]')))
        return
    valuation = args.command in {'ask', 'valuation-serve'}
    if valuation:
        telegram = Telegram(*load_settings(bot='valuation'))
        store = Store(get_project_root() / 'data' / 'valuation_bot.sqlite3')
        bot = ValuationBot(telegram, store)
    else:
        store = Store(get_project_root() / 'data' / 'playback_bot.sqlite3')
        bot = PlaybackBot(Telegram(*load_settings()), store,
                          fetch_candidates=fetch_candidates, play=play, deliver=deliver, is_processed=is_processed,
                          brief=fetch_brief, digest=fetch_digest, views=fetch_views)
    if args.command == 'ask':
        # The valuation cycle only marks a candidate as notified after this succeeds.
        if len(args.args) < 2 or args.args[0] not in ASK_CHOICES:
            parser.error(f"ask needs KIND TEXT, KIND one of {', '.join(ASK_CHOICES)}")
        question_id = bot.ask_external(args.args[0], ' '.join(args.args[1:]))
        if not question_id:
            sys.exit(1)
        question = bot.questions.get(question_id)
        print(json.dumps({'sent': True, 'question_id': question_id, 'message_id': question['message_ids'][-1]}))
        return
    if args.command == 'questions':
        print(bot._open_text())
        return
    log_dir = get_project_root() / 'logs'
    log_dir.mkdir(exist_ok=True)
    log_name = 'valuation_bot.log' if valuation else 'playback_bot.log'
    handler = RotatingFileHandler(log_dir / log_name, maxBytes=5_000_000, backupCount=3)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler()])
    if args.command == 'offer':
        bot.store.set('offer_date', None)
        bot.store.set('offer_retry_at', 0)
        bot._maybe_offer(bot.now().replace(hour=max(OFFER_HOUR, bot.now().hour)))
    elif args.command == 'brief':
        bot._send_brief(again=True)
    else:
        bot.serve()


if __name__ == '__main__':
    main()
