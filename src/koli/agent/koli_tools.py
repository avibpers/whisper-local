# agent/koli_tools.py
# Koli's own internal tools exposed to the voice agent: searching and asking
# across past meetings, reading and writing Google Drive, querying dictation
# history and usage stats, and reading a web page headlessly through Koli's
# own Chrome for Testing instance (never touching the user's browser).

import logging
import os
import threading
import time
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

READ_WEB_TIMEOUT_S = 18.0
READ_WEB_SETTLE_S = 1.2
MAX_DRIVE_RESULTS = 30
MAX_HISTORY_LIMIT = 50


# ── Meetings ─────────────────────────────────────────────────────────────────

# Asks "Ask all meetings" a question and returns the AI's grounded answer text.
def ask_meetings(finder, question: str) -> str:
    if finder is None:
        raise RuntimeError("Meetings search isn't running right now")
    question = str(question or '').strip()
    if not question:
        raise ValueError("Ask a question about your meetings")
    result = finder.ask(question)
    if not isinstance(result, dict):
        return str(result or '')
    if result.get('error'):
        raise RuntimeError(str(result['error']))
    answer = str(result.get('answer') or '').strip()
    if not answer:
        return "I couldn't find an answer in your meetings."
    return answer


# Searches past meetings by words and meaning; returns a readable list of hits.
def search_meetings(finder, query: str, limit: int = 5) -> str:
    if finder is None:
        raise RuntimeError("Meetings search isn't running right now")
    query = str(query or '').strip()
    if not query:
        raise ValueError("Give words to search in your meetings")
    limit = max(1, min(20, int(limit or 5)))
    result = finder.search(query)
    hits = (result.get('hits') or result.get('meetings') or []) if isinstance(result, dict) else []
    if not hits:
        return f"No meetings matched “{query}”."
    lines = []
    for h in hits[:limit]:
        title = h.get('title') or h.get('meeting_title') or h.get('meeting_id') or 'Meeting'
        when = str(h.get('date') or h.get('started_at') or '')[:10]
        snippet = ' '.join(str(h.get('snippet') or h.get('text') or '').split())[:180]
        header = f"{title} ({when})" if when else str(title)
        lines.append(f"- {header}: {snippet}" if snippet else f"- {header}")
    return '\n'.join(lines)


# ── Google Drive ─────────────────────────────────────────────────────────────

def drive_connected() -> bool:
    try:
        from ..drive.auth import ACCOUNT
        return bool(ACCOUNT.connected())
    except Exception:
        return False


def _require_drive():
    if not drive_connected():
        raise RuntimeError("Google Drive isn't connected. Connect it in Settings › Google Drive.")


# Lists or searches files in Google Drive. Returns plain dicts for DriveItem wrapping.
def drive_search(query: str = '', folder: str = '', limit: int = 20) -> List[dict]:
    _require_drive()
    from ..drive import api
    limit = max(1, min(MAX_DRIVE_RESULTS, int(limit or 20)))
    folder = str(folder or '').strip()
    query = str(query or '').strip()
    if folder:
        folder_id = api.ensure_folder(folder)
        q = f"name contains '{api.escape_query(query)}'" if query else ''
        rows = api.list_files(folder_id, q)
    elif query:
        # Global search across My Drive and shared drives (non-trashed).
        q = f"name contains '{api.escape_query(query)}' and trashed=false"
        page = api._json('GET', '/files', params={
            'q': q, 'pageSize': limit, 'fields': f"files({api.FIELDS})",
            'includeItemsFromAllDrives': 'true', 'corpora': 'allDrives',
            'orderBy': 'modifiedTime desc',
        })
        rows = page.get('files') or []
    else:
        rows = api.list_files('root')
    return rows[:limit]


# Uploads a local file to Google Drive (root or a named path like "Koli/Notes").
def drive_upload(local_path: str, folder: str = '') -> dict:
    _require_drive()
    from ..drive import api
    folder_id = api.ensure_folder(folder) if str(folder or '').strip() else None
    return api.upload(local_path, folder_id=folder_id)


# Downloads a Drive file by ID into `target_dir`, returning the saved local path.
# A Drive file's name as a plain Windows file name: no folder parts, no drive
# ("C:x"), none of <>:"/\\|?* or control characters, no trailing dot or space.
def _safe_file_name(name: str, fallback: str) -> str:
    import re
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip().rstrip('. ')
    return cleaned if cleaned.strip('_') else (re.sub(r'[^\w.-]', '_', fallback) or 'drive-file')


def drive_download(file_id: str, target_dir: str) -> str:
    _require_drive()
    from ..drive import api
    meta = api.info(file_id)
    name = _safe_file_name(str(meta.get('name') or ''), file_id)
    mime = str(meta.get('mimeType') or '')
    if mime in api.EXPORT_AS and '.' not in name:
        name += '.csv' if api.EXPORT_AS[mime] == 'text/csv' else '.txt'
    dest = Path(target_dir) / name
    if dest.resolve().parent != Path(target_dir).resolve():
        raise ValueError(f"Won't save “{name}” outside {target_dir}")
    # Never overwrite an existing file.
    if dest.exists():
        stem, suffix = dest.stem, dest.suffix
        n = 2
        while (Path(target_dir) / f"{stem} ({n}){suffix}").exists():
            n += 1
        dest = Path(target_dir) / f"{stem} ({n}){suffix}"
    saved = api.download_to(file_id, dest)
    return str(saved)


# Grants anyone-with-link read access and returns the shareable URL.
def drive_share(file_id: str) -> str:
    _require_drive()
    from ..drive import api
    return api.share_link(file_id)


# ── Dictation history & usage insights ───────────────────────────────────────

# Recent dictations matching optional `text` and `period` (today|week|month|all).
def dictation_history(text: str = '', period: str = 'all', limit: int = 10) -> str:
    from ..services import history
    limit = max(1, min(MAX_HISTORY_LIMIT, int(limit or 10)))
    period = str(period or 'all').lower()
    if period not in ('today', 'week', 'month', 'all'):
        period = 'all'
    res = history.query(text=str(text or ''), period=period, limit=limit)
    items = res.get('items') or []
    if not items:
        return "No matching dictations found."
    lines = []
    for e in items:
        ts = str(e.get('timestamp') or '')[:16].replace('T', ' ')
        app = e.get('app') or ''
        body = ' '.join(str(e.get('text') or '').split())[:220]
        prefix = f"[{ts}{f', {app}' if app else ''}] " if ts else ''
        lines.append(f"{prefix}{body}")
    return '\n'.join(lines)


# Concise summary of dictation statistics (today, lifetime, streak, top apps).
def dictation_stats(days: int = 14) -> str:
    from ..services import insights
    days = max(1, min(90, int(days or 14)))
    s = insights.summary(days=days)
    today = s.get('today') or {}
    life = s.get('lifetime') or {}
    apps = ', '.join(f"{a['app']} ({a['count']})" for a in (s.get('apps') or [])[:4])
    parts = [
        f"Today: {today.get('count', 0)} dictations, {today.get('words', 0)} words "
        f"({today.get('minutes_saved', 0)} min saved, {today.get('wpm', 0)} wpm).",
        f"Lifetime: {life.get('count', 0)} dictations, {life.get('words', 0)} words "
        f"({life.get('minutes_saved', 0)} min saved). Streak: {s.get('streak', 0)} days "
        f"(longest {s.get('longest_streak', 0)}).",
    ]
    if apps:
        parts.append(f"Top apps (last 30d): {apps}.")
    return ' '.join(parts)


# ── Koli's own background headless browser ───────────────────────────────────

# Fetches and reads the visible text of an https:// web page using Koli's own
# isolated Chrome for Testing instance (headless, never touches user's browser).
def read_web(url: str, max_chars: int = 20000) -> str:
    url = str(url or '').strip()
    if not (url.startswith('https://') or url.startswith('http://')):
        raise ValueError("read_web() only opens http:// or https:// addresses")
    from ..browser import cdp, install, process
    exe = install.executable()
    if exe is None:
        raise RuntimeError("Koli's background browser isn't installed yet")
    # Dedicated profile so background fetches never lock or collide with Meet guest.
    profile = install.home() / 'agent-profile'
    proc = process.BrowserProcess()
    conn = None
    try:
        port = proc.start(exe, profile, headless=True)
        conn = cdp.connect(port, timeout=12.0)
        page = cdp.first_page(conn)
        loaded = threading.Event()

        def on_event(msg):
            if msg.get('method') in ('Page.loadEventFired', 'Page.frameStoppedLoading'):
                loaded.set()

        conn.on_event(on_event)
        page.navigate(url)
        loaded.wait(timeout=READ_WEB_TIMEOUT_S)
        # Brief settle for client-rendered JS text.
        time.sleep(READ_WEB_SETTLE_S)
        text = page.evaluate(
            "(() => { const t = document.title || ''; "
            "const b = (document.body && document.body.innerText) || ''; "
            "return (t ? t + '\\n\\n' : '') + b; })()",
            timeout=10.0,
        )
        text = str(text or '').strip()
        if not text:
            return "The page loaded but had no readable text."
        return text[:max_chars]
    finally:
        close_fn = (lambda: conn.send('Browser.close', timeout=2.0)) if conn is not None else None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        proc.stop(close_browser=close_fn)
