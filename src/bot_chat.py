"""Message headers and the open-question ledger of the conversation chat (user request 2026-11-28).

Every message the bot starts carries one header on its first line, so the chat reads at a glance:
what needs an answer (❓), what is a briefing (📰) or a report (📊), what is progress (⏳), what
finished (✅) and what is only a notice (ℹ️). Alerts (⚠️) go to the separate alert bot.

Every question the bot asks is a row in ``questions``: which messages carry it, when it was asked,
whether it was answered, superseded by a newer one or ended without an answer, and whether a
reminder went out. The serve loop and the ``ask`` command (another process) share the table, so
each change is one SQL statement instead of a read-modify-write of a JSON blob.
"""
import json
import re
import sqlite3
import uuid
from pathlib import Path

LABELS = {
    'ask': '❓ 답장 필요',
    'remind': '⏰ 다시 알림',
    'progress': '⏳ 진행',
    'done': '✅ 완료',
    'brief': '📰 브리핑',
    'report': '📊 리포트',
    'info': 'ℹ️ 알림',
    'alert': '⚠️ 경보',
}
_BRACKET = re.compile(r'^\[([^\]\n]{1,30})\][ \t]*')


def headed(kind, text):
    """``LABEL · first line`` + the rest. A leading ``[제목]`` becomes ``제목 ·``; a text that
    already starts with a label keeps it."""
    label = LABELS[kind]
    if any(text.startswith(value) for value in LABELS.values()):
        return text
    match = _BRACKET.match(text)
    if match:
        rest = text[match.end():]
        text = match[1] + (' · ' + rest if rest and not rest.startswith('\n') else rest)
    return f'{label} · {text}'


class Questions:
    """Questions asked in the conversation chat. Status: open, answered, superseded, expired."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS questions ('
                       'id TEXT PRIMARY KEY, kind TEXT NOT NULL, message_ids TEXT NOT NULL, '
                       'asked_at REAL NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, '
                       'reminded_at REAL, closed_at REAL, outcome TEXT)')

    @staticmethod
    def new_id():
        return uuid.uuid4().hex[:10]

    def add(self, kind, message_ids, asked_at, data=None, question_id=None):
        question_id = question_id or self.new_id()
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT INTO questions(id, kind, message_ids, asked_at, status, data) VALUES(?,?,?,?,?,?)',
                       (question_id, kind, json.dumps([int(m) for m in message_ids]), asked_at, 'open',
                        json.dumps(data or {}, ensure_ascii=False)))
        return question_id

    def get(self, question_id):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM questions WHERE id=?', (question_id,)).fetchone()
        return self._row(row)

    def by_message(self, message_id):
        """The question one of whose messages is ``message_id`` (the newest when several match)."""
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('SELECT * FROM questions ORDER BY asked_at DESC').fetchall()
        for row in rows:
            question = self._row(row)
            if int(message_id) in question['message_ids']:
                return question
        return None

    def open(self, kind=None):
        query, args = 'SELECT * FROM questions WHERE status=?', ['open']
        if kind:
            query, args = query + ' AND kind=?', args + [kind]
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query + ' ORDER BY asked_at', args).fetchall()
        return [self._row(row) for row in rows]

    def latest(self, kind):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM questions WHERE kind=? ORDER BY asked_at DESC LIMIT 1',
                             (kind,)).fetchone()
        return self._row(row)

    def close(self, question_id, status, at, outcome=''):
        """Ends an open question; False when it had already ended."""
        with sqlite3.connect(self.path) as db:
            changed = db.execute("UPDATE questions SET status=?, closed_at=?, outcome=? WHERE id=? AND status='open'",
                                 (status, at, outcome[:200], question_id)).rowcount
        return bool(changed)

    def reminded(self, question_id, at):
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE questions SET reminded_at=? WHERE id=?', (at, question_id))

    @staticmethod
    def _row(row):
        if row is None:
            return None
        question = dict(row)
        question['message_ids'] = json.loads(question['message_ids'])
        question['data'] = json.loads(question['data'])
        return question
