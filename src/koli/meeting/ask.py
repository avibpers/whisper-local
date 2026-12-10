# meeting/ask.py
# "Ask all meetings": the AI plans what to look at (phrases to search by meaning, words to find as
# written, meetings to open whole), the code gathers that material under a size limit, and the AI
# answers with references that are checked here, so a made-up meeting or second never reaches the
# page (docs/design/meeting-search.md). Word search works without Ollama; meaning search needs it.

import json
import logging
import re
from typing import Callable, Optional

from ..usage.ledger import for_meeting
from .index import cap
from .summarize import SummaryError

logger = logging.getLogger(__name__)

# ── Limits ───────────────────────────────────────────────────────────────────

MAX_MATERIAL = 60000      # characters of material the answering model gets
MAX_SEARCH = 3            # search phrases, words and meetings to open, from the plan
MAX_WORDS = 4
MAX_OPEN = 3
OPEN_PIECES = 12          # a meeting too long to open whole gives its best pieces
PER_MEETING = 4           # pieces of one meeting among the search results
TOTAL_PIECES = 30
WORD_HITS = 12            # meetings one word search may give
WORD_BEFORE_S = 15        # a word hit gives the talk from this long before it ...
WORD_AFTER_S = 60         # ... to this long after it
HISTORY = 10              # earlier questions (with their answers) the model sees again
LIST_MAX_CHARS = 20000    # the planner's list of meetings, newest first, the oldest lines dropped
TITLE_MAX = 80            # a title or the people in one list line are cut to this many characters
PEOPLE_MAX = 120
UNAVAILABLE_NOTE = ('(Search by meaning is unavailable right now; only places with the exact words and whole '
                    'meetings were read.)')
REPLY_KEYS = ('reply', 'answer', 'text', 'response', 'content', 'message')   # where a model may put its answer
EMPTY_REPLY = '…'

PLAN_SYSTEM = (
    "You help the user with their past meetings. You get the list of all meetings and the question. "
    "You have three tools; use any of them together. "
    "\"search\": up to 3 short phrases to find passages by meaning, for topics (add a Hebrew and an English "
    "phrasing when useful). "
    "\"words\": up to 4 single words or short names that would be said as written in the talk (a product, a "
    "person, a term like OTP); each is found exactly, in every meeting, also when the meaning search is down. "
    "Give the form people say, in the language they speak it, and not common words. "
    "\"open\": up to 3 meeting ids to read whole, when the question points at meetings by date, person or title. "
    "When the question follows up on the conversation (\"?\", \"and?\", \"more\"), plan for what it follows up on. "
    "Answer with JSON only: {\"task\": \"<what the user wants, one line>\", \"search\": [...], "
    "\"words\": [...], \"open\": [...]}")

ANSWER_SYSTEM = (
    "You answer questions about the user's past meetings from the material only: pieces of many meetings "
    "and/or whole transcripts, each headed [title | date | id | where m:ss]. Say so when the material doesn't "
    "tell. Mark each fact with [n] and list n in refs as {\"id\": \"<meeting id>\", \"at\": <second>}. "
    "Answer in the language of the question, short and concrete. JSON only: {\"reply\": \"...\", \"refs\": [...]}")


# ── The plan ─────────────────────────────────────────────────────────────────

# m:ss, as the transcripts and the page show times.
def _clock(seconds: float) -> str:
    seconds = int(seconds)
    return f'{seconds // 60}:{seconds % 60:02d}'


# One line per meeting, newest first: id | start | title | app | people | turns | summary or not. Title and
# people are cut short and the list stops at `max_chars`, so the oldest meetings fall off a long list.
def meeting_list(heads: list, max_chars: int = LIST_MAX_CHARS) -> str:
    lines, used = [], 0
    for head in heads:
        start = str(head.get('started_at') or '')[:16].replace('T', ' ')
        people = ', '.join(str(name) for name in head.get('speakers') or [])
        line = ' | '.join([str(head.get('id') or ''), start, str(head.get('title') or '')[:TITLE_MAX],
                           str(head.get('source') or ''), people[:PEOPLE_MAX], str(head.get('turns') or 0),
                           'summary' if head.get('brief') else 'no summary'])
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return '\n'.join(lines)


# Earlier messages as the model sees them: the last HISTORY questions with their answers, text only.
# An empty answer ("…") is left out, so the model never reads it as something it said.
def _history_messages(history: list) -> list:
    return [{'role': h['role'], 'content': str(h['text'])} for h in history[-2 * HISTORY:]
            if h.get('role') in ('user', 'assistant') and h.get('text') and str(h['text']).strip() != EMPTY_REPLY]


# What the planner reads: earlier conversation, then the list of meetings with the question.
def plan_messages(listing: str, history: list, question: str) -> list:
    context = f'All meetings (id | start | title | app | people | turns | summary):\n{listing or "(none)"}\n\nQuestion: {question}'
    return [{'role': 'system', 'content': PLAN_SYSTEM}, *_history_messages(history),
            {'role': 'user', 'content': context}]


# Non-empty strings of a plan field, each once, in order.
def _strings(values) -> list:
    out = []
    for value in values if isinstance(values, list) else []:
        if isinstance(value, str) and value.strip() and value.strip() not in out:
            out.append(value.strip())
    return out


# The plan as the code uses it: a task line, at most 3 phrases, 4 words and 3 meeting ids that exist.
def clean_plan(plan: dict, known_ids: set) -> dict:
    plan = plan if isinstance(plan, dict) else {}
    phrases = _strings(plan.get('search'))
    opened = []
    for meeting_id in plan.get('open') or []:
        if isinstance(meeting_id, str) and meeting_id in known_ids and meeting_id not in opened:
            opened.append(meeting_id)
    return {'task': str(plan.get('task') or '').strip(), 'search': phrases[:MAX_SEARCH],
            'words': _strings(plan.get('words'))[:MAX_WORDS], 'open': opened[:MAX_OPEN]}


# ── The material ─────────────────────────────────────────────────────────────

# How long a meeting ran, as far as its turns and screenshots say: references past it are made up.
def _duration(meeting: dict) -> float:
    ends = [t.get('end', t.get('start')) for t in meeting.get('turns', [])]
    ends += [s.get('at') for s in meeting.get('screenshots', [])]
    return max((float(end) for end in ends if _is_number(end)), default=0.0)


# True for a real number of seconds (a bool is not one).
def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _heading(title, started_at, meeting_id, where: str) -> str:
    return f'[{title or "Meeting"} | {str(started_at or "")[:10]} | {meeting_id} | {where}]'


# One line per turn, "m:ss Name: text", in time order, for the turns that start between `start_s` and
# `end_s`. A turn without a numeric start can't be placed or referenced, so it is left out (as pieces.py does).
def _turn_lines(meeting: dict, start_s: float = float('-inf'), end_s: float = float('inf')) -> list:
    names = {s['id']: s.get('name') or s['id'] for s in meeting.get('speakers', [])}
    turns = sorted((t for t in meeting.get('turns', [])
                    if _is_number(t.get('start')) and start_s <= float(t['start']) <= end_s),
                   key=lambda t: float(t['start']))
    return [f"{_clock(t['start'])} {names.get(t.get('speaker'), t.get('speaker'))}: {t.get('text', '')}"
            for t in turns]


# A whole meeting: its heading, then every turn.
def _full_text(meeting: dict) -> str:
    head = _heading(meeting.get('title'), meeting.get('started_at'), meeting['id'], 'full transcript')
    return '\n'.join([head, *_turn_lines(meeting)])


# As much of a whole meeting as fits in `room` characters, cut at a line; '' when not even the heading fits.
def _head_of(meeting: dict, room: int) -> str:
    lines = _full_text(meeting).split('\n')
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > room:
            break
        kept.append(line)
        used += len(line) + 1
    return '\n'.join(kept) if len(kept) > 1 else ''


# One found piece with its heading: [title | date | id | kind m:ss] and the text.
def _piece_text(piece: dict) -> str:
    where = str(piece.get('kind') or 'transcript')
    if piece.get('at') is not None:
        where += f' {_clock(piece["at"])}'
    return f'{_heading(piece.get("title"), piece.get("started_at"), piece["id"], where)}\n{piece["text"]}'


# The pieces every search phrase found, each piece once at its best score, best first.
def _search_pieces(phrases: list, question: str, hits_for: Callable) -> list:
    best: dict = {}
    for phrase in phrases:
        for piece in hits_for(phrase, None, PER_MEETING, TOTAL_PIECES):
            key = (piece['id'], piece.get('field'), piece.get('at'), piece.get('text'))
            if key not in best or piece['score'] > best[key]['score']:
                best[key] = piece
    return sorted(best.values(), key=lambda p: -p['score'])


# A word hit as a piece the model can read and cite: the talk around the second the word was said, or the
# short place it was found (title, summary, screenshot captions). None when the meeting can't be read.
def _word_piece(hit: dict, load: Callable[[str], dict]) -> Optional[dict]:
    piece = {'id': hit['id'], 'title': hit.get('title'), 'started_at': hit.get('started_at'),
             'kind': str(hit.get('where') or 'transcript'), 'at': hit.get('at'), 'text': str(hit.get('snippet') or '')}
    if _is_number(hit.get('at')):
        try:
            lines = _turn_lines(load(hit['id']), float(hit['at']) - WORD_BEFORE_S, float(hit['at']) + WORD_AFTER_S)
        except Exception as e:
            logger.warning(f"Ask could not read {hit['id']} for a word hit: {e}")
            return None
        if lines:
            piece.update(kind='transcript', text='\n'.join(lines))
    return piece if piece['text'].strip() else None


# The places where the plan's words (and phrases, which rarely match as written) were said, best first:
# the first hit of every word, then every word's second, and so on, so one common word can't crowd out the rest.
def _word_pieces(terms: list, word_hits_for: Callable, load: Callable[[str], dict]) -> list:
    lists = []
    for term in terms:
        try:
            lists.append(word_hits_for(term)[:WORD_HITS])
        except Exception as e:
            logger.warning(f'Ask word search failed for {term!r}: {e}')
    pieces, seen = [], set()
    for rank in range(max((len(hits) for hits in lists), default=0)):
        for hits in lists:
            if rank < len(hits) and (hits[rank]['id'], hits[rank].get('at')) not in seen:
                seen.add((hits[rank]['id'], hits[rank].get('at')))
                piece = _word_piece(hits[rank], load)
                if piece is not None:
                    pieces.append(piece)
    return pieces


# True when a word piece shows talk a meaning piece already gives (same meeting, close in time).
def _covered(word: dict, meaning_pieces: list) -> bool:
    if not _is_number(word.get('at')):
        return False
    return any(p['id'] == word['id'] and _is_number(p.get('at')) and abs(float(p['at']) - float(word['at'])) < WORD_AFTER_S
               for p in meaning_pieces)


# Both rankings in one list, taking turns: the best meaning piece, the best word piece, the second of each...
# A word piece the meaning search already gave is left out.
def _mixed(meaning_pieces: list, word_pieces: list) -> list:
    words = [w for w in word_pieces if not _covered(w, meaning_pieces)]
    mixed = []
    for rank in range(max(len(meaning_pieces), len(words))):
        mixed += [ranked[rank] for ranked in (meaning_pieces, words) if rank < len(ranked)]
    return mixed


# What the answering model reads and which meetings it came from: opened meetings first (whole when they
# fit, else their best pieces, else as much of their start as fits), then the pieces the search phrases
# found by meaning mixed with the places the words were said (`word_hits_for(text)`: the store's word
# search), never more than MAX_MATERIAL. `search_unavailable()` says the meaning search couldn't run;
# the material then tells the model so. Returns (text, {meeting_id: duration_s}) for every meeting that
# put something in.
def material(plan: dict, question: str, load: Callable[[str], dict], hits_for: Callable,
             search_unavailable: Optional[Callable[[], bool]] = None,
             word_hits_for: Optional[Callable[[str], list]] = None) -> tuple:
    blocks: list = []
    given: dict = {}
    used = [0]

    # Adds a block when it fits, and notes where it came from; False when it does not fit.
    def add(block: str, meeting_id: str, duration: Optional[float]) -> bool:
        if used[0] + len(block) + 2 > MAX_MATERIAL:
            return False
        blocks.append(block)
        used[0] += len(block) + 2
        if meeting_id not in given:
            given[meeting_id] = duration if duration is not None else _duration_of(meeting_id)
        return True

    durations: dict = {}

    def _duration_of(meeting_id: str) -> float:
        if meeting_id not in durations:
            try:
                durations[meeting_id] = _duration(load(meeting_id))
            except Exception as e:                      # a meeting that can't be read gives no references
                logger.warning(f'Ask could not read {meeting_id}: {e}')
                durations[meeting_id] = 0.0
        return durations[meeting_id]

    opened = []
    for meeting_id in plan.get('open', []):
        try:
            meeting = load(meeting_id)
        except Exception as e:
            logger.warning(f'Ask could not open {meeting_id}: {e}')
            continue
        durations[meeting_id] = _duration(meeting)
        opened.append(meeting_id)
        if add(_full_text(meeting), meeting_id, durations[meeting_id]):
            continue
        best = hits_for(question, meeting_id, OPEN_PIECES, OPEN_PIECES)              # too long: its best pieces
        for piece in best:
            if not add(_piece_text(piece), meeting_id, durations[meeting_id]):
                break
        if not best:                                     # no meaning search: as much of its start as fits
            head = _head_of(meeting, min(MAX_MATERIAL // 2, MAX_MATERIAL - used[0] - 2))
            if head:
                add(head, meeting_id, durations[meeting_id])
    pieces = _search_pieces(plan.get('search', []), question, hits_for)
    if word_hits_for is not None:
        terms = plan.get('words', []) + plan.get('search', [])
        pieces = _mixed(pieces, _word_pieces(terms, word_hits_for, load))
    for piece in cap([p for p in pieces if p['id'] not in opened], PER_MEETING, TOTAL_PIECES):
        if not add(_piece_text(piece), piece['id'], None):
            break
    if plan.get('search') and search_unavailable is not None and search_unavailable() \
            and used[0] + len(UNAVAILABLE_NOTE) + 2 <= MAX_MATERIAL:
        blocks.append(UNAVAILABLE_NOTE)
    return '\n\n'.join(blocks), given


# ── The answer ───────────────────────────────────────────────────────────────

# What the answering model reads: earlier conversation, then the task, the material and the question.
def answer_messages(task: str, material_text: str, history: list, question: str) -> list:
    body = (f'The task: {task or question}\n\nThe material:\n'
            f'{material_text or "(Nothing was found in the meetings for this question.)"}\n\nQuestion: {question}')
    return [{'role': 'system', 'content': ANSWER_SYSTEM}, *_history_messages(history),
            {'role': 'user', 'content': body}]


# The answer with only references that can be true: a meeting that gave material and a second inside it.
# Dropped references take their [n] marker (with the space before it) out of the reply; the rest keep
# their numbers. Each kept reference is {'n', 'id', 'title', 'at'}.
def clean_answer(answer: dict, given: dict, titles: Optional[dict] = None) -> dict:
    answer = answer if isinstance(answer, dict) else {}
    reply = _reply_of(answer) or EMPTY_REPLY
    raw = answer.get('refs') if isinstance(answer.get('refs'), list) else []
    refs = []
    for n, ref in enumerate(raw, 1):
        if not isinstance(ref, dict) or not isinstance(ref.get('id'), str) or ref['id'] not in given \
                or isinstance(ref.get('at'), bool):
            continue
        try:
            at = float(ref['at'])
        except (KeyError, TypeError, ValueError):
            continue
        if not 0 <= at <= given[ref['id']]:            # also false for NaN
            continue
        refs.append({'n': n, 'id': ref['id'], 'title': (titles or {}).get(ref['id'], ''), 'at': int(at)})
    kept = {r['n'] for r in refs}
    reply = re.sub(r' ?\[(\d{1,3})\]', lambda m: m.group(0) if int(m.group(1)) in kept else '', reply)
    return {'reply': reply, 'refs': refs}


# The answer's text, wherever the model put it: "reply" or a key like it, or one level down
# ({"result": {"reply": ...}}); '' when there is none.
def _reply_of(answer: dict) -> str:
    for key in REPLY_KEYS:
        if isinstance(answer.get(key), str) and answer[key].strip():
            return answer[key].strip()
    for value in answer.values():
        if isinstance(value, dict):
            found = _reply_of(value)
            if found:
                return found
    return ''


# ── One question ─────────────────────────────────────────────────────────────

# One call to the model: (the JSON it answered, its raw text). Raises SummaryError when the AI fails.
def _call(complete: Callable, parse: Callable, msgs: list) -> tuple:
    result = complete('meetings', msgs, json=True)
    if not result.ok:
        raise SummaryError(result.error or 'The AI did not answer')
    try:
        parsed = parse(result.text)
    except Exception:
        parsed = None                                     # llm.parse_json gives None, not an error, for prose
    parsed = parsed if isinstance(parsed, dict) else {'reply': result.text}     # prose is still an answer
    return parsed, str(result.text or '')


_RAW_REPLY = re.compile(r'"reply"\s*:\s*"(.*?)"\s*,\s*"refs"\s*:', re.S)
_RAW_REF = re.compile(r'\{\s*"id"\s*:\s*"([^"]+)"\s*,\s*"at"\s*:\s*(\d+(?:\.\d+)?)\s*\}')


# The answer read straight from the raw text, for JSON that doesn't parse as a whole (a stray quote in
# the reply): the text between "reply": " and ", "refs":, and every {"id", "at"} after it. {} when not there.
def _salvage(raw: str) -> dict:
    found = _RAW_REPLY.search(raw)
    if not found:
        return {}
    try:
        reply = json.loads(f'"{found.group(1)}"', strict=False)
    except ValueError:
        reply = found.group(1).replace('\\n', '\n')
    refs = [{'id': ref_id, 'at': float(at)} for ref_id, at in _RAW_REF.findall(raw[found.end():])]
    return {'reply': reply, 'refs': refs}


# What to search for when the plan gives nothing: the question, or, for a follow-up without words
# of its own ("?"), the last question that had some.
def _fallback_topic(question: str, history: list) -> str:
    if re.search(r'\w{2,}', question):
        return question
    for message in reversed(history):
        text = str(message.get('text') or '')
        if message.get('role') == 'user' and re.search(r'\w{2,}', text):
            return text
    return question


# Plans, gathers, answers: {'reply', 'refs'}. The cost is recorded for no meeting (feature "meeting_ask").
# Raises SummaryError when the question is empty or the AI fails.
def ask(question: str, history: list, heads: list, load: Callable[[str], dict], hits_for: Callable,
        complete: Callable, parse: Optional[Callable] = None,
        search_unavailable: Optional[Callable[[], bool]] = None,
        word_hits_for: Optional[Callable[[str], list]] = None) -> dict:
    question = str(question or '').strip()
    if not question:
        raise SummaryError('Write a question first')
    parse = parse or json.loads
    with for_meeting(None, 'meeting_ask'):
        plan = clean_plan(_call(complete, parse, plan_messages(meeting_list(heads), history, question))[0],
                          {h['id'] for h in heads})
        if not plan['search'] and not plan['words'] and not plan['open']:   # no usable plan: search the topic
            plan['search'] = [_fallback_topic(question, history)]
        text, given = material(plan, question, load, hits_for, search_unavailable, word_hits_for)
        answer, raw = _call(complete, parse, answer_messages(plan['task'], text, history, question))
    if not _reply_of(answer):                             # the page would show "…": read the raw text, keep it
        answer = _salvage(raw) or answer
        logger.warning(f"Ask: the answer's JSON had no reply ({'read from the raw text' if _reply_of(answer) else 'lost'}): "
                       f'{raw[:1500]}')
    return clean_answer(answer, given, {h['id']: h.get('title') or '' for h in heads})


__all__ = ['HISTORY', 'MAX_MATERIAL', 'WORD_HITS', 'ask', 'answer_messages', 'clean_answer', 'clean_plan', 'material',
           'meeting_list', 'plan_messages']
