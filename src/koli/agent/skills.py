# agent/skills.py
# Skills: short Markdown files that say how one app works ("a new tab is ctrl+t"),
# so the writer and the step loop stop researching it. Shipped in agent/skills/,
# yours in <data>/agent/skills/ (a file of yours replaces a shipped one of the
# same file name). Same file layout as the meeting templates: YAML, then text.

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from ruamel.yaml import YAML

logger = logging.getLogger(__name__)

SHIPPED_DIR = Path(__file__).resolve().parent / 'skills'

# A skill is read by the AI on every request that names its app: a longer one is cut.
MAX_LINES = 40


@dataclass
class Skill:
    name: str
    apps: List[str]                                 # process names without .exe, lower case
    text: str                                       # the instructions to the AI
    titles: List[str] = field(default_factory=list)  # words in a window title that also mean this app


# ── Reading ──────────────────────────────────────────────────────────────────

# A list of words from a YAML value; ValueError when it isn't one.
def _words(value, key: str) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, (str, int)) for item in value):
        raise ValueError(f'"{key}" must be a list like [chrome, msedge]')
    return [str(item).strip().lower() for item in value if str(item).strip()]


# One file as a Skill; ValueError (with the reason) when it can't be one.
def _parse(text: str, file_name: str) -> Skill:
    found = re.match(r'^﻿?---\s*\n(.*?)\n---\s*\n?(.*)$', text.replace('\r\n', '\n'), re.S)
    if not found:
        raise ValueError('a skill starts with a header between two "---" lines')
    try:
        head = YAML(typ='safe').load(found.group(1)) or {}
    except Exception as e:
        raise ValueError(f'the header is not valid YAML: {e}')
    if not isinstance(head, dict):
        raise ValueError('the header must be "key: value" lines')
    name = str(head.get('name') or '').strip()
    apps = _words(head.get('apps'), 'apps')
    if not name or not apps:
        raise ValueError('the header needs "name" and "apps"')
    lines = found.group(2).strip().splitlines()
    if len(lines) > MAX_LINES:
        logger.warning(f"Skill {file_name}: {len(lines)} lines, only the first {MAX_LINES} are used")
        lines = lines[:MAX_LINES]
    return Skill(name=name, apps=apps, titles=_words(head.get('titles'), 'titles'), text='\n'.join(lines).strip())


# The skills of one folder by file name; a bad file is skipped with a warning.
def _read_folder(folder: Optional[Path]) -> dict:
    found = {}
    if not folder or not Path(folder).is_dir():
        return found
    for path in sorted(Path(folder).glob('*.md')):
        try:
            found[path.name] = _parse(path.read_text(encoding='utf-8'), path.name)
        except (OSError, ValueError) as e:
            logger.warning(f"Skill {path.name} skipped: {e}")
    return found


# The shipped skills with yours on top (same file name: yours wins), by file name.
def load(shipped: Optional[Path] = None, own: Optional[Path] = None) -> List[Skill]:
    if own is None:
        from ..utils import get_user_app_data_path
        own = Path(get_user_app_data_path()) / 'agent' / 'skills'
    merged = {**_read_folder(shipped or SHIPPED_DIR), **_read_folder(own)}
    return [merged[file_name] for file_name in sorted(merged)]


# ── Choosing ─────────────────────────────────────────────────────────────────

# A program name as skills write it: lower case, no ".exe".
def _stem(exe: str) -> str:
    exe = (exe or '').strip().lower()
    return exe[:-4] if exe.endswith('.exe') else exe


# The skills for this request as text under "## name" headings, '' when none
# apply. A skill applies when its app is named in the sentence (the word rule
# of desktop.named_app), is the window in front (`front_exe`), or is one of the
# windows picked by name (`window_names`: programs or titles).
def for_request(all_skills: List[Skill], sentence: str, front_exe: str, window_names: List[str],
                limit: int = 3) -> str:
    from .desktop import named_app
    front = _stem(front_exe)
    picked = [_stem(name) for name in window_names or []]
    parts = []
    for skill in all_skills:
        titled = any(word in name for word in skill.titles for name in picked)
        if (named_app(sentence, skill.apps) is not None or front in skill.apps
                or any(name in skill.apps for name in picked) or titled):
            parts.append(f"## {skill.name}\n{skill.text}")
        if len(parts) >= limit:
            break
    return '\n\n'.join(parts)


# The program of the window in front now ("chrome.exe"), '' when it can't be read.
def front_program(world) -> str:
    try:
        return next((window.get('exe') or '' for window in world.snapshot()['windows'] if window.get('front')), '')
    except Exception as e:
        logger.info(f"Skills: the window in front couldn't be read ({e})")
        return ''
