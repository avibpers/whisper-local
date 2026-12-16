# agent/policy.py
# Which folders are yours, and how dangerous a list of operations is. Opening
# and finding run at once; copying, moving, renaming and new folders inside your
# folders run at once with Undo, up to MAX_FREE_FILES; deleting, more files, or
# anything outside your folders needs your password. Computed from the list
# the rehearsal produced, so it judges what would really happen. A system
# command the AI wrote runs at once only when it reads something, or changes
# a setting it can put back, and nothing on the danger list (agent/system.py)
# is in it; the reviewer's rating ('risk') is on the operation. A step in
# another app (agent/desktop.py) is weighed the same way, with Koli's own
# list of words that mean sending, paying or removing. An Enter after text
# written into a window you named runs at once only when the text is your own
# words; a command line or text of several lines always asks.

import os
import re
from pathlib import PureWindowsPath
from typing import Iterable, List, Optional

MAX_FREE_FILES = 50
CHANGES = ('copy', 'move', 'rename', 'make_folder', 'delete')

RUN, PASSWORD = 'run', 'password'


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _under(path: str, root: str) -> bool:
    path, root = _norm(path), _norm(root)
    return path == root or path.startswith(root.rstrip('\\/') + os.sep)


class Folders:
    # `home`: your home folder; `known`: the real paths of Desktop, Documents,
    # Downloads, Pictures, Music, Videos (they may live on another drive);
    # `system_drive`: the Windows drive ("C:"). Your folders are the known ones,
    # your home folder except AppData, and every drive but the Windows one.
    def __init__(self, home: str, known: Iterable[str] = (), system_drive: Optional[str] = 'C:'):
        self.home = str(home)
        self.known = [str(k) for k in known if k]
        self.system_drive = (system_drive or '').rstrip('\\/').upper()

    def own(self, path: str) -> bool:
        if not path:
            return False
        if any(_under(path, k) for k in self.known):
            return True
        if _under(path, self.home):
            return not _under(path, os.path.join(self.home, 'AppData'))
        drive = PureWindowsPath(_norm(path)).drive.upper() if os.name == 'nt' else ''
        # A drive letter other than Windows' own; never a network share (\\server\share).
        return len(drive) == 2 and drive[1] == ':' and bool(self.system_drive) and drive != self.system_drive

    @classmethod
    def from_platform(cls) -> 'Folders':
        from pathlib import Path
        try:
            from ..platform import files
            known = [files.known_folder(n) for n in ('desktop', 'documents', 'downloads', 'pictures', 'music', 'videos')]
            return cls(str(Path.home()), known, files.system_drive())
        except (ImportError, AttributeError):
            return cls(str(Path.home()), (), None)


# The paths an operation touches.
def paths_of(op: dict) -> List[str]:
    return [op[k] for k in ('source', 'target_dir', 'path') if op.get(k)]


# (level, reasons): RUN, or PASSWORD with what made it so. `mismatch` is the
# reviewer's reason when it said the list isn't what you asked for.
def level(ops: List[dict], folders: Folders, mismatch: str = '') -> tuple:
    reasons = []
    changes = [op for op in ops if op.get('op') in CHANGES]
    deletes = sum(op.get('weight', 1) for op in changes if op['op'] == 'delete')
    if deletes:
        reasons.append(f"deletes {deletes} item{'s' if deletes != 1 else ''}")
    files = sum(op.get('weight', 1) for op in changes if op['op'] != 'make_folder')   # a new folder isn't a file
    if files > MAX_FREE_FILES:
        reasons.append(f"changes {files} files (more than {MAX_FREE_FILES})")
    outside = sorted({p for op in changes for p in paths_of(op) if not folders.own(p)})
    if outside:
        reasons.append(f"works outside your folders ({outside[0]}{' and more' if len(outside) > 1 else ''})")
    for op in ops:
        if op.get('op') == 'send':
            reasons.extend(send_reasons(op))
        elif op.get('op') == 'window':
            reasons.extend(window_reasons(op))
        elif op.get('op') == 'paste':
            reasons.extend(write_reasons(op))
        elif op.get('op') == 'system':
            reasons.extend(system_reasons(op))
        elif op.get('op') == 'ui':
            reasons.extend(ui_reasons(op))
        elif op.get('op') == 'drive':
            reasons.extend(drive_reasons(op, folders))
    if mismatch:
        reasons.append(f"may not be what you asked: {mismatch}")
    reasons = list(dict.fromkeys(reasons))      # "types into a command line" once, not per step
    return (PASSWORD if reasons else RUN), reasons


# ── Sending your own words ───────────────────────────────────────────────────
# Owner's decision (2026-12-16): writing the words you just said into the
# window you named, and Enter, runs at once, as dictation with auto-send does.
# Any other text that would go out with the Enter waits for your password.

# Your words start right where you hand them over: after the FIRST of these
# verbs ("tell it …", "ותגיד לו …"), and one object word after it. No other
# start is tried: "tell it I don't think it works" never yields "works".
TELL_VERBS = frozenset({'tell', 'say', 'write', 'type', 'ask', 'answer', 'reply',
                        'תגיד', 'תאמר', 'תכתוב', 'כתוב', 'תרשום', 'תענה', 'תשאל', 'שלח', 'תשלח'})
TELL_OBJECTS = frozenset({'it', 'him', 'her', 'them', 'that', 'לו', 'לה', 'להם'})
# Words that may follow your words, after an "and" (or a ו word): they only route them.
ROUTING_WORDS = frozenset({'and', 'send', 'it', 'then', 'press', 'enter', 'please', 'now',
                           'ו', 'שלח', 'ושלח', 'תשלח', 'ותשלח', 'עכשיו', 'בבקשה'})
# "… in Soul", "… בסול": a place word, then the window's name you said.
PLACE_WORDS = frozenset({'in', 'to', 'on', 'at', 'ב', 'ל'})
# Hebrew letters that attach to the front of a word (and, in, to, the, that).
HEBREW_PREFIXES = 'ובלהש'
# Punctuation your own words may carry: anything else (/, --, $, tabs, line
# breaks, invisible characters) is not something said, and in a terminal or a
# chat box it can run a command.
SPOKEN_PUNCTUATION = set(".,?!'\":-׳״־")
# Why a send whose words were yours still asks: the window was a weak match.
WEAK_WINDOW = 'the window was found by part of its title'
# Text typed into a command line runs there: always your password.
CONSOLE = 'types into a command line'
MULTI_LINE = 'writes more than one line'


# A word with one attached Hebrew prefix letter taken off ("לסול" → "סול"),
# when `letters` allow it; the word itself otherwise.
def _unprefixed(word: str, letters: str = HEBREW_PREFIXES) -> str:
    return word[1:] if len(word) > 1 and word[0] in letters else word


# Whether two words are the same, give or take one Hebrew prefix on either.
def _same_word(a: str, b: str) -> bool:
    return bool({a, _unprefixed(a)} & {b, _unprefixed(b)})


# Whether raw text looks like speech: letters, digits, single spaces and the
# spoken punctuation only, not starting a command ("!git", "/clear").
def _speech_like(text: str) -> bool:
    if not text or text[0] in '!/' or '  ' in text or text != text.strip():
        return False
    return all(ch.isalnum() or ch == ' ' or ch in SPOKEN_PUNCTUATION for ch in text)


# Whether `text` is exactly words you said in `sentence`, to the window you
# named (`said_name`, window()'s argument, itself said in the sentence): they
# start right after the first tell-verb (and one object word: "it", "לו",
# the name) and run to the end, but for "and send it" or "in Soul".
def own_words(text: str, sentence: str, said_name: str = '') -> bool:
    from ..utils import normalize_spoken
    if not _speech_like(text or ''):
        return False
    said = normalize_spoken(text).split()
    heard = normalize_spoken(sentence).split()
    name = normalize_spoken(str(said_name or '')).split()
    if not said or not name:
        return False
    is_name = lambda word: any(_same_word(word, part) for part in name)
    if not all(any(_same_word(word, part) for word in heard) for part in name):
        return False                                  # the window wasn't one you named
    verb = next((i for i, word in enumerate(heard)
                 if word in TELL_VERBS or _unprefixed(word, 'וש') in TELL_VERBS), None)
    if verb is None:
        return False
    start = verb + 1
    if start < len(heard) and (heard[start] in TELL_OBJECTS or is_name(heard[start])):
        start += 1
    if heard[start:start + len(said)] != said:
        return False
    tail = heard[start + len(said):]
    if not tail:
        return True
    first = tail[0]
    if first == 'and' or (first[0] == 'ו'):
        return all(word in ROUTING_WORDS for word in tail)
    if first in PLACE_WORDS:
        rest = tail[1:]
    elif len(first) > 1 and first[0] in 'בל':
        rest = [first[1:]] + tail[1:]
    else:
        return False
    return bool(rest) and all(is_name(word) for word in rest)


# Whether this op's app is a command line (cmd, PowerShell, a terminal).
def _console(op: dict) -> bool:
    from .actions import is_console
    return is_console(op.get('app') or op.get('exe') or '')


# Why bringing up a window needs your password: only a command line.
def window_reasons(op: dict) -> List[str]:
    return [CONSOLE] if _console(op) else []


# Why text write() puts in a window needs your password ([] for one line in
# an app that isn't a command line).
def write_reasons(op: dict) -> List[str]:
    if 'own_words' not in op:
        return []                 # paste(): as today
    reasons = [CONSOLE] if _console(op) else []
    text = op.get('text') or ''
    if '\n' in text or '\r' in text:
        reasons.append(MULTI_LINE)
    if reviewed_write(op):
        reasons.extend(_typed_reasons(op))
    return reasons


# A write() of text that isn't your own words into a window you named: the
# reviewer rates it, as it rates typing into a control (ui_type).
def reviewed_write(op: dict) -> bool:
    return op.get('op') == 'paste' and op.get('named_window') and not op.get('own_words')


# Typing text the reviewer rated: reading or a setting runs, anything more or
# unrated asks (a typed text can't be put back).
def _typed_reasons(op: dict) -> List[str]:
    what = op.get('explain') or 'Write text in the app'
    risk = op.get('risk')
    if risk in ('read', 'setting'):
        return []
    if risk in ('change', 'danger'):
        return [f"{what}: {op.get('risk_reason') or 'writes in the app'}"]
    return [f"{what}: it couldn't be checked"]


# Why one Enter needs your password ([] when it sends only your own words).
def send_reasons(op: dict) -> List[str]:
    if _console(op):
        return [CONSOLE]
    if op.get('own_words'):
        return []
    return [op.get('ask_reason') or "sends text you didn't say yourself"]


# Why one Google Drive step needs your password ([] when it may just run).
# A share link opens the file to anyone who has the link, so it always asks;
# an upload or a download asks when the file on this PC is outside your folders.
def drive_reasons(op: dict, folders: Folders) -> List[str]:
    name = op.get('name') or op.get('file_id') or 'a file'
    action = op.get('action')
    if action == 'share':
        return [f"shares “{name}” on Drive with anyone who has the link"]
    if action == 'upload' and op.get('source') and not folders.own(op['source']):
        return [f"uploads “{name}” from outside your folders to Drive"]
    if action == 'download' and op.get('target_dir') and not folders.own(op['target_dir']):
        return [f"downloads “{name}” to a folder outside yours ({op['target_dir']})"]
    return []


# Why one system command needs your password ([] when it may just run).
def system_reasons(op: dict) -> List[str]:
    from .system import dangers
    what = op.get('explain') or 'a system command'
    found = dangers(op.get('command', '')) + [f"its undo {d}" for d in dangers(op.get('undo', ''))] \
        + [f"its first step {d}" for d in dangers(op.get('before', ''))]
    if found:
        return [f"{what}: {', '.join(found)}"]
    risk = op.get('risk')
    if risk == 'read':
        return []
    if risk == 'setting':
        return [] if op.get('undo') else [f"{what}: can't be undone"]
    if risk in ('change', 'danger'):
        return [f"{what}: {op.get('risk_reason') or 'changes your computer'}"]
    return [f"{what}: it couldn't be checked"]


# ── Steps in other apps ──────────────────────────────────────────────────────

# A control whose name means one of these needs your password, whatever the
# reviewer says: it sends, pays, removes, confirms or starts something that
# can't be taken back. Checked on the control's name and the option chosen,
# with no AI (Hebrew too).
UI_DANGERS = [
    (r'\b(send|submit|post|publish|share|reply|forward|tweet)\b', 'sends something'),
    (r'\b(pay|buy|purchase|order|checkout|check out|subscribe|donate|transfer)\b', 'spends money'),
    (r'\b(delete|remove|erase|discard|trash|clear all|empty|uninstall|reset|format|wipe)\b', 'removes something'),
    (r'\b(confirm|accept|agree|approve|allow|grant|ok|yes|continue|proceed|replace|overwrite)\b',
     'confirms something'),
    (r'\b(install|update now|restart|shut ?down|sign out|log ?out|sign in|log ?in|block|report)\b',
     'changes your account or computer'),
    (r'\b(call|video call|dial|join|start meeting)\b', 'starts a call'),
]


# Hebrew words as whole words, with the one-letter prefixes that attach to
# them ("ושלח"): "כן" (yes) must not match inside "תוכן" (content).
def _hebrew(*words: str) -> str:
    return r'(?<![֐-׿])[והלבשמכ]?(?:' + '|'.join(words) + r')(?![֐-׿])'


UI_DANGERS += [
    (_hebrew('שלח', 'שליחה', 'פרסם', 'פרסום', 'שתף', 'שיתוף', 'השב', 'העבר'), 'sends something'),
    (_hebrew('שלם', 'תשלום', 'קנה', 'קנייה', 'רכוש', 'רכישה', 'הזמן', 'הזמנה', 'הירשם', 'העברה'), 'spends money'),
    (_hebrew('מחק', 'מחיקה', 'הסר', 'הסרה', 'רוקן', 'אפס', 'איפוס', 'נקה הכל'), 'removes something'),
    (_hebrew('אשר', 'אישור', 'אני מסכים', 'מסכים', 'אפשר', 'כן', 'המשך', 'החלף'), 'confirms something'),
    (_hebrew('התקן', 'התקנה', 'עדכן עכשיו', 'הפעל מחדש', 'כבה', 'התנתק', 'התחבר', 'חסום', 'דווח'),
     'changes your account or computer'),
    (_hebrew('התקשר', 'חייג', 'שיחה', 'שיחת וידאו', 'הצטרף'), 'starts a call'),
]
_UI_DANGERS = [(re.compile(p, re.IGNORECASE), why) for p, why in UI_DANGERS]
# A field holding more than this is a document or a long message: writing
# over it needs your password.
UI_LONG_TEXT = 200


def ui_dangers(words: str) -> List[str]:
    found = []
    for pattern, why in _UI_DANGERS:
        if pattern.search(words or '') and why not in found:
            found.append(why)
    return found


# Why one step in another app needs your password ([] when it may just run).
# Closing an app always does (unsaved work); a control named like sending,
# paying or removing does; writing over a long text does; then the
# reviewer's rating: reading or a setting runs, a change Undo can put back
# runs, anything more asks. A loop step (`live`) asks only for the critical
# ones above and the AI's own "danger": you chose not to be asked for every
# click (2026-11-02), so a step the AI was talked into by a page runs unless
# it is one of those.
def ui_reasons(op: dict) -> List[str]:
    from .actions import ui_line
    what = op.get('explain') or ui_line(op)
    if op.get('action') == 'close_app':
        return [f"{what}: unsaved work there may be lost"]
    # A drag is judged by where it drops too: a file onto "Delete", a card onto
    # "Send"; a step at a point by every named control under it (`under`).
    found = ui_dangers(f"{op.get('name', '')} {op.get('option', '')} {op.get('to_name', '')} {op.get('under', '')}")
    if op.get('action') == 'set_text' and (op.get('old_length') or 0) > UI_LONG_TEXT:
        found.append('writes over the text already there')
    if found:
        return [f"{what}: {', '.join(found)}"]
    risk = op.get('risk')
    if op.get('live'):
        return [f"{what}: the AI rated it risky"] if risk == 'danger' else []
    # A switch, or a field whose old text Koli kept, can be put back: like a
    # move in your folders, it runs with Undo even when it changes something.
    undoable = op.get('action') == 'toggle' \
        or (op.get('action') == 'set_text' and isinstance(op.get('old_value'), str)) \
        or (op.get('action') in ('check', 'uncheck') and isinstance(op.get('was_checked'), bool))
    if risk in ('read', 'setting') or (risk == 'change' and undoable):
        return []
    if risk in ('change', 'danger'):
        return [f"{what}: {op.get('risk_reason') or 'changes something in the app'}"]
    return [f"{what}: it couldn't be checked"]


# Whether the reviewer must look: anything that changes files, and every
# system command and step in another app (its rating decides the level).
def changes_anything(ops: List[dict]) -> bool:
    return any(op.get('op') in CHANGES or op.get('op') in ('system', 'ui', 'drive') or reviewed_write(op)
               for op in ops)
