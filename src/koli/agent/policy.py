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
# words; a command line or text of several lines always asks. What the code
# rates alone needs no reviewer (harmless), and a plan's fingerprint says
# when a stored rating still fits (agent/known.py).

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

# ── Which sentences send freely: a closed grammar ──
# A send is free only when the WHOLE sentence is one of the shapes below, with
# the window's name (NAME, window()'s argument) in a recipient or destination
# slot and the text as MESSAGE. Nothing may come before a shape, so "don't",
# "never", "did you", "אל" in front make it ask. Anything else asks: lists of
# words that turn a meaning around kept leaking; a closed grammar fails closed.
#
#   A  [go to|switch to|open|bring up NAME (and)?] VERB RECIPIENT (to|that)? MESSAGE TAIL
#        VERB: tell, say to, write to, type to, message, reply to, answer
#        RECIPIENT: it, him, her, them, NAME          TAIL: -, and send (it), and press enter
#   B  [go to NAME and] (write|type|say) MESSAGE (in|to) NAME [and send (it)]
#   C  [(לך|עבור|תעבור|פתח|תפתח) ל?NAME ו?] ו?VERB RECIPIENT :? MESSAGE [ושלח|שלח|ותשלח]
#        VERB: תגיד, תכתוב, כתוב, תאמר, תענה          RECIPIENT: לו, לה, להם, לNAME
#   D  (תכתוב|כתוב) MESSAGE בNAME [ושלח]
# NAME needs a slot in every shape (in A or C: the opening or the recipient).

EN_OPENERS = (('go', 'to'), ('switch', 'to'), ('open',), ('bring', 'up'))
EN_TELL = (('tell',), ('say', 'to'), ('write', 'to'), ('type', 'to'), ('message',), ('reply', 'to'), ('answer',))
EN_PRONOUNS = frozenset({'it', 'him', 'her', 'them'})
EN_TAILS = ((), ('and', 'send'), ('and', 'send', 'it'), ('and', 'press', 'enter'))
EN_WRITE = frozenset({'write', 'type', 'say'})
HE_OPENERS = frozenset({'לך', 'עבור', 'תעבור', 'פתח', 'תפתח'})
HE_TELL = frozenset({'תגיד', 'תכתוב', 'כתוב', 'תאמר', 'תענה'})
HE_PRONOUNS = frozenset({'לו', 'לה', 'להם'})
HE_TAILS = ((), ('ושלח',), ('שלח',), ('ותשלח',))
HE_WRITE = frozenset({'תכתוב', 'כתוב'})
# A window called by one of the grammar's own words ("it", "send") could fill a
# slot without being named: never free.
GRAMMAR_WORDS = frozenset({w for group in (EN_OPENERS, EN_TELL, EN_TAILS) for words in group for w in words}
                          | EN_PRONOUNS | EN_WRITE | HE_OPENERS | HE_TELL | HE_PRONOUNS | HE_WRITE
                          | {w for tail in HE_TAILS for w in tail} | {'and', 'that', 'in', 'to', 'ו'})
# Punctuation your own words may carry, each only where you said it.
SPOKEN_PUNCTUATION = set(".,?!'\":-׳״־")
# A sentence token that is punctuation alone ("לו :"): left out of the words.
LONE_PUNCTUATION = set('.,:?!')
# Why a send whose words were yours still asks: the window was a weak match.
WEAK_WINDOW = 'the window was found by part of its title'
# Text typed into a command line runs there: always your password.
CONSOLE = 'types into a command line'
MULTI_LINE = 'writes more than one line'


# The sentence as (raw token, its plain word) pairs, or None when a token is
# something speech isn't (a lone dash, a symbol).
def _sentence_tokens(sentence: str) -> Optional[list]:
    from ..utils import normalize_spoken
    tokens = []
    for raw in (sentence or '').split():
        word = normalize_spoken(raw)
        if word and ' ' not in word:
            tokens.append((raw, word))
        elif not set(raw) <= LONE_PUNCTUATION:
            return None
    return tokens


# Where the window's name ends when it starts at `i` (its first word may carry
# one of `prefixes`: "לסול"), else None.
def _name_end(words: list, i: int, name: list, prefixes: str = '') -> Optional[int]:
    found = words[i:i + len(name)]
    if len(found) != len(name) or found[1:] != name[1:]:
        return None
    first = found[0]
    if first == name[0] or (len(first) > 1 and first[0] in prefixes and first[1:] == name[0]):
        return i + len(name)
    return None


# Every way the sentence fits a shape: (where MESSAGE starts, the endings
# allowed after it). Only parses where NAME fills a slot.
def _parses(words: list, name: list) -> list:
    at = lambda i, seq: tuple(words[i:i + len(seq)]) == tuple(seq)
    parses = []
    # Openings: none, or "go to NAME (and)" / "לך לסול (ו)"; (index after it, named).
    en_open, he_open = [(0, False)], [(0, False)]
    for opener in EN_OPENERS:
        if at(0, opener):
            end = _name_end(words, len(opener), name)
            if end is not None:
                en_open += [(end, True)] + ([(end + 1, True)] if at(end, ('and',)) else [])
    if words and words[0] in HE_OPENERS:
        end = _name_end(words, 1, name, 'ל')
        if end is not None:
            he_open += [(end, True)] + ([(end + 1, True)] if at(end, ('ו',)) else [])
    # A: VERB RECIPIENT (to|that)? MESSAGE TAIL
    for start, named in en_open:
        for verb in EN_TELL:
            if not at(start, verb):
                continue
            i = start + len(verb)
            ends = [(i + 1, named)] if i < len(words) and words[i] in EN_PRONOUNS else []
            end = _name_end(words, i, name)
            if end is not None:
                ends.append((end, True))
            for j, has_name in ends:
                if has_name:
                    parses.append((j, EN_TAILS))
                    if j < len(words) and words[j] in ('to', 'that'):
                        parses.append((j + 1, EN_TAILS))
    # B: (write|type|say) MESSAGE (in|to) NAME [and send (it)]
    for start, _ in en_open:
        if start == 0 or at(start - 1, ('and',)):
            if start < len(words) and words[start] in EN_WRITE:
                endings = tuple((where, *name, *tail) for where in ('in', 'to')
                                for tail in ((), ('and', 'send'), ('and', 'send', 'it')))
                parses.append((start + 1, endings))
    # C: ו?VERB RECIPIENT MESSAGE [ושלח|שלח|ותשלח]
    for start, named in he_open:
        if start >= len(words):
            continue
        verb = words[start]
        if verb not in HE_TELL and not (verb[:1] == 'ו' and verb[1:] in HE_TELL):
            continue
        i = start + 1
        if i < len(words) and words[i] in HE_PRONOUNS and named:
            parses.append((i + 1, HE_TAILS))
        end = _name_end(words, i, name, 'ל')
        if end is not None:
            parses.append((end, HE_TAILS))
    # D: (תכתוב|כתוב) MESSAGE בNAME [ושלח]
    if words and words[0] in HE_WRITE:
        in_name = (f'ב{name[0]}', *name[1:])
        parses.append((1, (in_name, (*in_name, 'ושלח'))))
    return parses


# Whether the text's tokens are the sentence's tokens from `start`: the same
# letters word for word, each token's punctuation exactly as you said it (a
# dropped comma flips "no, push" into "no push"; only a final '.' on the last
# word may go, never a '?' or '!'), a dash only between letters, nothing that
# starts a command (- ! /).
def _same_text(text: str, tokens: list, start: int) -> bool:
    from ..utils import normalize_spoken
    marks = lambda token: ''.join(ch for ch in token if not ch.isalnum())
    parts = text.split(' ')
    if start + len(parts) > len(tokens):
        return False
    for i, part in enumerate(parts):
        raw, word = tokens[start + i]
        if not part or part[0] in '-!/' or normalize_spoken(part) != word:
            return False
        if any(ch == '-' and not (0 < k < len(part) - 1 and part[k - 1].isalpha() and part[k + 1].isalpha())
               for k, ch in enumerate(part)):
            return False
        said, written = marks(raw), marks(part)
        last = i == len(parts) - 1
        if written != said and not (last and said.endswith('.') and written == said[:-1]):
            return False
    return True


# Whether raw text looks like speech: letters, digits, single spaces and the
# spoken punctuation only; no tabs, line breaks or invisible characters.
def _speech_like(text: str) -> bool:
    if not text or '  ' in text or text != text.strip():
        return False
    return all(ch.isalnum() or ch == ' ' or ch in SPOKEN_PUNCTUATION for ch in text)


# Whether `text` is exactly the MESSAGE of a sentence of a known shape (see
# the grammar above), sent to the window you named there (`said_name`).
def own_words(text: str, sentence: str, said_name: str = '') -> bool:
    from ..utils import normalize_spoken
    if not _speech_like(text or ''):
        return False
    name = normalize_spoken(str(said_name or '')).split()
    tokens = _sentence_tokens(sentence)
    if not name or set(name) <= GRAMMAR_WORDS or not tokens:
        return False
    words = [word for _, word in tokens]
    length = len(text.split(' '))
    for start, endings in _parses(words, name):
        if tuple(words[start + length:]) in {tuple(e) for e in endings} and _same_text(text, tokens, start):
            return True
    return False


# Whether this op's app is a command line (cmd, PowerShell, a terminal).
def _console(op: dict) -> bool:
    from .actions import is_console
    return is_console(op.get('app') or op.get('exe') or '') or op.get('window_class') in CONSOLE_CLASSES


# Window classes of command lines, whatever program hosts them.
CONSOLE_CLASSES = frozenset({'ConsoleWindowClass', 'CASCADIA_HOSTING_WINDOW_CLASS', 'mintty'})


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
        # A recipe's value on the danger list, or typed into a command line,
        # carries its own reason (`danger_reason`); else the AI rated it.
        return [f"{what}: {op.get('danger_reason') or 'the AI rated it risky'}"] if risk == 'danger' else []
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


# ── What the code rates alone (owner's decision 2026-12-16) ─────────────────
# The reviewer is a second AI call (about 3 s). It is skipped for a step the
# rules above already judge on their own; everything else is reviewed as before.

# Steps in an app that press, show or move nothing that sends or removes: with
# a seen control and no danger word they are rated 'read' by the code.
HARMLESS_UI = {'click', 'focus', 'hover', 'scroll', 'scroll_to', 'expand', 'collapse', 'wait', 'window_focus',
               'window_minimize', 'window_maximize', 'window_restore', 'window_move', 'window_resize'}

# Labels that remove, leave or cut something off but aren't on the danger list
# above (which asks for the password, also in the step-by-step loop): a
# control named so is never a harmless click, so the reviewer rates it.
# Those already on the list ("Block", "Reset", "Sign out", "חסום"...) are
# caught by ui_dangers.
NOT_HARMLESS_LABELS = [re.compile(p, re.IGNORECASE) for p in (
    r'\b(unsubscribe|archive|mark all as read|leave|exit group|disconnect|revoke)\b',
    _hebrew('בטל מינוי', 'ביטול מינוי', 'עזוב', 'צא מהקבוצה', 'יציאה מהקבוצה', 'ארכב', 'ארכוב'),
)]


# Whether one operation needs no reviewer: an address opened, an app started,
# a window brought up (not a command line), a desktop, your own words written
# and their Enter, or a control seen in the rehearsal whose action is harmless
# and whose name, option, drop target and what lies under it carry no danger
# word. A control planned unseen is judged by its real name only when it runs,
# and one with no name can't be judged by it: never harmless here.
# `sentence`: what you said. A press (click, expand, collapse) is harmless only
# on a control your request names a word of, and an address only on a site you
# named whose query words are all yours: a page or a plan can't slip a
# button or an address carrying data past the reviewer. No sentence: neither.
PRESSES = ('click', 'expand', 'collapse')


def harmless(op: dict, sentence: str = '') -> bool:
    kind = op.get('op')
    if kind == 'open':
        return _named_address(str(op.get('url') or ''), sentence)
    if kind in ('open_app', 'desktop'):
        return True
    if kind == 'window':
        return not _console(op)
    if kind in ('paste', 'send'):
        return op.get('own_words') is True
    if kind == 'ui':
        words = f"{op.get('name', '')} {op.get('option', '')} {op.get('to_name', '')} {op.get('under', '')}"
        return (op.get('seen') is True and bool(str(op.get('name') or '').strip())
                and op.get('action') in HARMLESS_UI and not ui_dangers(words)
                and not any(label.search(words) for label in NOT_HARMLESS_LABELS)
                and (op.get('action') not in PRESSES or _shares_a_word(op.get('name') or '', sentence)))
    return False


# Hebrew one-letter prefixes stripped once when words are compared ("לסול").
WORD_PREFIXES = 'והבלש'

# ── Requests that only go somewhere ──

# Words that ask only to bring a window, a desktop or an address up: the
# grammar's openers, then "show me the next desktop" and its Hebrew ("עבור
# לשולחן העבודה הבא"). "and", "it" and "close" are left out on purpose: they
# start another part of the request; so is "אל", which also means "don't".
ROUTING_WORDS = (frozenset({w for opener in EN_OPENERS for w in opener}) | HE_OPENERS
                 | frozenset({'show', 'me', 'the', 'a', 'my', 'please', 'window', 'app', 'desktop', 'virtual',
                              'number', 'next', 'previous', 'one', 'two', 'three', 'four', 'five', 'six', 'seven',
                              'eight', 'nine', 'ten', 'first', 'second', 'third', 'fourth', 'fifth',
                              'תביא', 'הבא', 'הקודם', 'שולחן', 'עבודה', 'מספר', 'בבקשה', 'תראה', 'לי', 'את',
                              'חלון', 'אחד', 'אחת', 'שתיים', 'שניים', 'שתים', 'שלוש', 'ארבע', 'חמש'}))

# Words that join another part to a request or turn it around ("and email it",
# "don't write"): a value read into a recipe's blank never holds one
# (app_memory.values_from_pattern). Whole words, as spoken text is compared
# after normalize_spoken ("don't" → "dont"); Hebrew ones whole too, since a
# ו- prefix alone is on too many plain words.
JOINING_WORDS = frozenset({'and', 'then', 'but', 'also', 'plus', 'dont', 'not', 'never',
                           'וגם', 'ואז', 'אבל', 'אל', 'לא'})

# The number words of ROUTING_WORDS and their numbers, so "desktop two" can be
# checked against the desktop a call goes to.
NUMBER_WORDS = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8,
                'nine': 9, 'ten': 10, 'first': 1, 'second': 2, 'third': 3, 'fourth': 4, 'fifth': 5,
                'אחד': 1, 'אחת': 1, 'שתיים': 2, 'שניים': 2, 'שתים': 2, 'שלוש': 3, 'ארבע': 4, 'חמש': 5}


# A spoken word and the word under its Hebrew prefix ("לשולחן" → "שולחן").
def _with_prefix_cut(word: str) -> set:
    return {word, word[1:]} if len(word) > 1 and word[0] in WORD_PREFIXES else {word}


# Whether every number said (a digit, or a number word when a desktop call
# goes to a number) is the number of a desktop call. Numbers that are part of
# a named window or address ("Notepad 2") don't count. No desktop call: True.
def _numbers_said_match_desktops(calls: List[dict], said: List[set], named: set) -> bool:
    desktops = [call.get('which') for call in calls if call.get('do') == 'desktop']
    if not desktops:
        return True
    numbered = {int(str(which).strip()) for which in desktops
                if not isinstance(which, bool) and str(which).strip().isdecimal()}
    for forms in said:
        if forms & named:
            continue
        for form in forms:
            if form.isdecimal():
                number = int(form)
            elif numbered and form in NUMBER_WORDS:
                number = NUMBER_WORDS[form]
            else:
                continue
            if number not in numbered:
                return False
    return True


# Whether reflex calls that only bring things up (window, desktop, open)
# cover the whole sentence: every word said is a routing word, a number, or
# a word of a window or address the calls name, and every named window's
# words were said. "go to Soul and close it" with only window("Soul") is
# more than the calls do: False, and the writer takes it. A number said
# must be the desktop a call goes to ("desktop 2" answered with desktop 3 is
# False too).
def routing_only(calls: List[dict], sentence: str) -> bool:
    from ..utils import normalize_spoken
    said = [_with_prefix_cut(word) for word in normalize_spoken(sentence).split()]
    said_forms = set().union(*said) if said else set()
    named = set()
    for call in calls:
        if call.get('do') == 'window':
            words = normalize_spoken(str(call.get('name') or '')).split()
            if not words or not set(words) <= said_forms:
                return False
            named |= set(words)
        elif call.get('do') == 'open':
            named |= set(re.findall(r'\w+', str(call.get('url') or '').lower()))
        elif call.get('do') != 'desktop':
            return False
    if not _numbers_said_match_desktops(calls, said, named):
        return False
    return bool(said) and all(forms & (ROUTING_WORDS | named) or any(form.isdigit() for form in forms)
                              for forms in said)
MIN_SHARED_WORD = 3            # letters
# Words every sentence has, so they never make a control "named": the function
# words of app_steps' NOT_A_SITE_NAME and _COMMON (kept here, as app_steps
# imports this module) and a few more. Words that name a control ("open",
# "search", "new", "tab") are left out on purpose: "press Open" names it.
STOP_WORDS = {
    'the', 'and', 'for', 'with', 'from', 'into', 'this', 'that', 'please', 'you', 'all', 'now', 'can', 'its',
    'your', 'my', 'our', 'ok', 'okay', 'yes', 'no', 'not', 'are', 'was', 'will', 'just', 'then', 'them', 'they',
    'there', 'here', 'what', 'some', 'out', 'too', 'also',
    'את', 'של', 'עם', 'על', 'לי', 'אל', 'זה', 'זו', 'גם', 'או', 'כל', 'הכל', 'אני', 'אתה', 'שלי', 'שלך',
    'בבקשה', 'עכשיו', 'כן', 'לא', 'אם',
}


# A text's words of MIN_SHARED_WORD letters or more, each also without one
# Hebrew prefix; a word that is a stop word, with its prefix or without, is dropped.
def _word_forms(text: str) -> set:
    from ..utils import normalize_spoken
    forms = set()
    for word in normalize_spoken(text or '').split():
        word_forms = {word}
        if len(word) > 1 and word[0] in WORD_PREFIXES:
            word_forms.add(word[1:])
        if not word_forms & STOP_WORDS:
            forms |= word_forms
    return {form for form in forms if len(form) >= MIN_SHARED_WORD}


# Whether a control's name and the request share a word ("Play" in "press play").
def _shares_a_word(name: str, sentence: str) -> bool:
    return bool(_word_forms(name) & _word_forms(sentence))


# Whether an address is one you asked for: https, its site named in what you
# said (app_steps.site_named), shaped as the loop's own addresses must be
# (app_steps.address_shape_allowed: usual port and subdomains, no fragment, a
# short path without "%"), and every word of every query value and of every
# query key left blank ("?SECRET") yours ("weather tel aviv" in "search google
# for weather tel aviv").
# Path parts and query keys of a search page, the only address words a person
# never says ("search google for weather" opens google.com/search?q=weather).
SEARCH_ADDRESS_WORDS = frozenset({'search', 'results', 'q', 'query', 'search_query', 'k', 'p', 'text'})


def _named_address(url: str, sentence: str) -> bool:
    import urllib.parse
    from ..utils import normalize_spoken
    from .app_steps import address_shape_allowed, site_named     # here: app_steps imports this module
    from .planner import web_address
    clean = web_address(url) if url.lower().startswith('https://') else None
    if not clean or not site_named(clean, sentence) or not address_shape_allowed(clean):
        return False
    parts = urllib.parse.urlsplit(clean)
    try:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return False
    # Every word the address carries past the site (path parts, query keys and
    # values) must be one the person said; otherwise the reviewer reads it, so
    # a page can't smuggle words out through a link the person never spoke.
    # The search pages' own fixed words (google.com/search?q=, youtube.com/results?search_query=)
    # are the only ones that need not be said.
    # Nothing the check would strip may ride along: keys, values and path
    # pieces hold only letters, digits and spaces; one query pair at most, a
    # search word never twice, never a blank search key.
    plain = re.compile(r'^[^\W_]+(?: [^\W_]+)*$')
    pieces = [piece for piece in re.split(r'[/.-]+', parts.path) if piece]
    if len(pairs) > 1 or any(not plain.match(key) or (value and not plain.match(value)) for key, value in pairs):
        return False
    if any(not plain.match(piece) for piece in pieces):
        return False
    if pairs and pairs[0][0].lower() in SEARCH_ADDRESS_WORDS and not pairs[0][1]:
        return False
    exempt = [piece.lower() for piece in pieces if piece.lower() in SEARCH_ADDRESS_WORDS]
    if len(exempt) != len(set(exempt)) or len(exempt) > 1:
        return False
    # Letter case is a channel too: past the site, the address is lower case.
    if any(text != text.lower() for text in [parts.path, *[k for k, _ in pairs], *[v for _, v in pairs]]):
        return False
    query_words = [word for key, value in pairs
                   for word in normalize_spoken(f"{'' if key in SEARCH_ADDRESS_WORDS else key} {value}").split()]
    path_words = [word for piece in re.split(r'[/._~-]+', parts.path)
                  if piece and piece not in SEARCH_ADDRESS_WORDS
                  for word in normalize_spoken(piece).split()]
    spoken = normalize_spoken(sentence).split()
    said = set(spoken)
    # Query words are one run of the sentence, in its order: nothing reordered
    # or repeated can spell anything out.
    if query_words and not any(spoken[start:start + len(query_words)] == query_words
                               for start in range(len(spoken))):
        return False
    if len(path_words) != len(set(path_words)):
        return False
    # One path word may grow by at most three letters from a said word of three
    # letters or more ("sketch" → sketch.io/sketchpad): too little to carry a
    # secret out. Every other path word must be said exactly.
    grown = [word for word in path_words if word not in said]
    if not grown:
        return True
    return len(grown) == 1 and any(len(spoken) >= 3 and grown[0].startswith(spoken)
                                   and len(grown[0]) <= len(spoken) + 3 for spoken in said)


# What a plan acts on, as one key: two runs with the same fingerprint would
# be rated the same. The text a step writes is left out, and so are the
# files a file step touches (its kind is enough), so "move today's photos"
# keeps its rating from day to day; a window's program and title, a
# command, a control and whether written words were yours are in. A text
# the reviewer judged (a write not your own words, typing in a control) is
# in it as a hash: a different text is rated again.
TYPED_UI = ('type', 'set_text')


def fingerprint(ops: List[dict]) -> str:
    import hashlib
    import json
    acts_on = {
        'system': ('command', 'undo', 'before'),
        'ui': ('action', 'app', 'name', 'role', 'option', 'to_name', 'seen'),
        'window': ('exe', 'title'),
        'paste': ('app', 'named_window', 'own_words'),
        'send': ('app', 'own_words'),
        'open': ('url',),
        'open_app': ('name',),
        'desktop': ('number',),
        'run_command': ('phrase',),
        'drive': ('action',),
    }
    digest = lambda text: hashlib.sha1(str(text or '').encode('utf-8')).hexdigest()
    parts = []
    for op in ops:
        part = [op.get('op')] + [op.get(key) for key in acts_on.get(op.get('op'), ())]
        if (op.get('op') == 'paste' and op.get('own_words') is not True) \
                or (op.get('op') == 'ui' and op.get('action') in TYPED_UI):
            part.append(digest(op.get('text')))
        parts.append(part)
    text = json.dumps(parts, ensure_ascii=False, default=str)
    return hashlib.sha1(text.encode('utf-8')).hexdigest()
