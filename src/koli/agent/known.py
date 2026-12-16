# agent/known.py
# Requests that worked, rated once: what you said (normalized as app memory
# does), the script, its end check, the plan's fingerprint and the reviewer's
# ratings. The same request again runs this script with no AI call at all,
# as long as its operations still have the same fingerprint (agent/runner.py).

import json
import logging
import threading
import time
from pathlib import Path
from typing import List, Optional

from .app_memory import normalize

logger = logging.getLogger(__name__)

MAX_ENTRIES = 300            # oldest dropped first
# What is kept of each rating the reviewer gave, per rated operation in order.
RATING_KEYS = ('risk', 'explain', 'done', 'risk_reason')


class Known:
    def __init__(self, folder: Optional[Path] = None):
        if folder is None:
            from ..utils import get_user_app_data_path
            folder = Path(get_user_app_data_path()) / 'agent'
        self.path = Path(folder) / 'known.json'
        self._lock = threading.Lock()

    # ── Reading ──

    def entries(self) -> List[dict]:
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    # The entry for this request ("What day is it?" is "what day is it"), or None.
    def get(self, sentence: str) -> Optional[dict]:
        key = normalize(sentence)
        if not key:
            return None
        return next((e for e in reversed(self.entries()) if isinstance(e, dict) and e.get('key') == key), None)

    # ── Writing ──

    # One request that worked; the newest replaces an older one of the same words.
    def add(self, sentence: str, script: str, check: dict, fingerprint: str, ratings: List[dict]):
        key = normalize(sentence)
        if not key:
            return
        entry = {'key': key, 'said': sentence, 'script': script, 'check': dict(check or {}),
                 'fingerprint': fingerprint, 'ratings': [{k: r.get(k) or '' for k in RATING_KEYS} for r in ratings],
                 'at': time.time()}
        with self._lock:
            entries = [e for e in self.entries() if isinstance(e, dict) and e.get('key') != key] + [entry]
            self._write(entries[-MAX_ENTRIES:])

    # Drops the request: it failed, was undone, or its words now mean something else.
    def forget(self, sentence: str):
        key = normalize(sentence)
        with self._lock:
            entries = self.entries()
            kept = [e for e in entries if isinstance(e, dict) and e.get('key') != key]
            if len(kept) != len(entries):
                self._write(kept)

    # Written whole to a temporary file first, so a crash never leaves half a file.
    def _write(self, entries: List[dict]):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding='utf-8')
            tmp.replace(self.path)
        except OSError as e:
            logger.warning(f"Known requests not saved: {e}")
