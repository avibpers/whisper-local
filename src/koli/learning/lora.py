# learning/lora.py
# Phase 5 self-learning manager: sets up the isolated LoRA training venv
# (%APPDATA%\koli\learning\lora_venv), exports hotkey clips via lora_data.py,
# runs lora_worker.py as a subprocess with live progress, gates the converted
# CTranslate2 model on holdout WER, and activates or reverts it cleanly.
# Design: docs/design/self-learning.md › Phase 5.

import datetime
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Callable, Optional

from . import lora_data

logger = logging.getLogger(__name__)

STATE_FILE = 'lora.json'
VENV_DIR = 'lora_venv'
MODELS_DIR = 'models'
DATASETS_DIR = 'datasets'

# PyTorch CUDA 12.8 index supports RTX 30/40/50 (including Blackwell sm_120).
TORCH_CUDA_INDEX = 'https://download.pytorch.org/whl/cu128'
TRAINER_PACKAGES = (
    'transformers', 'peft', 'accelerate', 'ctranslate2', 'faster-whisper', 'av', 'numpy',
)


def _venv_python(venv_dir: Path) -> Path:
    if os.name == 'nt':
        return venv_dir / 'Scripts' / 'python.exe'
    return venv_dir / 'bin' / 'python'


class LoraManager:
    def __init__(self, recorder, on_switch_model: Optional[Callable[[str], None]] = None,
                 state_path: Optional[Path] = None,
                 clock: Callable[[], datetime.datetime] = datetime.datetime.now):
        self.recorder = recorder
        self.store = recorder.store
        self.root = self.store.folder
        self.venv_dir = self.root / VENV_DIR
        self.models_dir = self.root / MODELS_DIR
        self.datasets_dir = self.root / DATASETS_DIR
        self.state_path = Path(state_path) if state_path else (self.root / STATE_FILE)
        self._on_switch_model = on_switch_model
        self._clock = clock
        self._lock = threading.Lock()
        self._running = False
        self._progress: Optional[dict] = None
        self._proc: Optional[subprocess.Popen] = None

    # ── State persistence ───────────────────────────────────────────────────

    def _load(self) -> dict:
        default = {'version': 1, 'active_run': None, 'previous_model': None, 'runs': []}
        try:
            if self.state_path.exists():
                loaded = json.loads(self.state_path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    default.update({k: loaded[k] for k in default if k in loaded})
        except (OSError, ValueError) as e:
            logger.warning(f"Couldn't read {STATE_FILE}: {e}")
        return default

    def _save(self, state: dict):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, self.state_path)

    # ── Dedicated training venv ─────────────────────────────────────────────

    def venv_ready(self) -> bool:
        py = _venv_python(self.venv_dir)
        marker = self.venv_dir / '.koli-lora-ready'
        return py.exists() and marker.exists()

    # Creates the isolated training venv and installs PyTorch CUDA + PEFT +
    # Transformers + CTranslate2. Safe to call from a background task.
    def setup_venv(self, on_progress: Optional[Callable[[float, str], None]] = None) -> dict:
        def report(pct: float, msg: str):
            self._progress = {'stage': 'setup', 'pct': pct, 'message': msg}
            if on_progress:
                on_progress(pct, msg)

        with self._lock:
            if self._running:
                raise ValueError('Another LoRA operation is already running')
            self._running = True

        try:
            py = _venv_python(self.venv_dir)
            if not py.exists():
                report(5, 'Creating isolated training environment...')
                self.venv_dir.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run([sys.executable, '-m', 'venv', str(self.venv_dir)], check=True)

            report(15, 'Installing PyTorch with CUDA support (this downloads ~2.5 GB once)...')
            self._pip(py, ['install', '--upgrade', 'pip'])
            self._pip(py, ['install', 'torch', '--index-url', TORCH_CUDA_INDEX])

            report(65, 'Installing Transformers, PEFT, CTranslate2 and faster-whisper...')
            self._pip(py, ['install', *TRAINER_PACKAGES])

            (self.venv_dir / '.koli-lora-ready').write_text(self._clock().isoformat(), encoding='utf-8')
            report(100, 'Training environment ready')
            return {'ready': True, 'python': str(py)}
        finally:
            with self._lock:
                self._running = False
                self._progress = None

    @staticmethod
    def _pip(py: Path, args: list):
        kw = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
        res = subprocess.run([str(py), '-m', 'pip', *args], capture_output=True, text=True, **kw)
        if res.returncode != 0:
            tail = (res.stderr or res.stdout or '').strip().splitlines()[-8:]
            raise RuntimeError('pip failed: ' + ' | '.join(tail))

    # ── Training run ────────────────────────────────────────────────────────

    def train(self, epochs: int = 2, base_model: str = lora_data.DEFAULT_BASE_MODEL,
              base_ct2: str = 'large-v3-turbo',
              on_progress: Optional[Callable[[float, str], None]] = None) -> dict:
        if not self.venv_ready():
            raise ValueError('Training environment not installed yet — click Set up trainer first')

        with self._lock:
            if self._running:
                raise ValueError('A LoRA training run is already in progress')
            self._running = True

        now = self._clock()
        run_id = f"voice-{now.strftime('%Y%m%d-%H%M')}-{uuid.uuid4().hex[:4]}"
        run_data_dir = self.datasets_dir / run_id
        out_dir = self.models_dir / run_id
        worker_path = Path(__file__).with_name('lora_worker.py')

        try:
            self._progress = {'stage': 'exporting', 'pct': 2, 'message': 'Exporting hotkey clips...'}
            if on_progress:
                on_progress(2, 'Exporting hotkey clips...')

            cfg_langs = ((getattr(self.recorder.cm, 'config', None) or {}).get('whisper') or {}).get('languages') or None
            exported = lora_data.export_dataset(self.store, run_data_dir, languages=cfg_langs)
            if exported['train_count'] < lora_data.MIN_TRAIN_CLIPS:
                raise ValueError(f"Need at least {lora_data.MIN_TRAIN_CLIPS} trusted hotkey clips "
                                 f"(found {exported['train_count']})")

            cmd = [
                str(_venv_python(self.venv_dir)), str(worker_path),
                '--train', exported['train_path'],
                '--holdout', exported['holdout_path'],
                '--out', str(out_dir),
                '--base', base_model,
                '--base-ct2', base_ct2,
                '--epochs', str(int(epochs)),
            ]
            kw = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
            env = {**os.environ, 'PYTHONUNBUFFERED': '1', 'PYTHONIOENCODING': 'utf-8'}
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding='utf-8', errors='replace', env=env, **kw)
            self._proc = proc
            final_result = None
            last_error = ''

            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                stage = ev.get('stage', '')
                pct = float(ev.get('pct') or 0)
                msg = ev.get('message') or stage
                self._progress = ev
                if on_progress:
                    on_progress(pct, msg)
                if stage == 'done':
                    final_result = ev.get('result')
                elif stage == 'error':
                    last_error = msg

            proc.wait()
            stderr_tail = (proc.stderr.read() or '').strip().splitlines()[-6:] if proc.stderr else []
            if proc.returncode != 0 or final_result is None:
                raise RuntimeError(last_error or (' | '.join(stderr_tail) if stderr_tail else 'LoRA worker failed'))

            run_record = {
                'id': run_id,
                'created_at': now.isoformat(timespec='seconds'),
                'status': 'passed' if final_result.get('passed_gate') else 'rejected',
                **final_result,
            }
            state = self._load()
            state['runs'].append(run_record)
            self._save(state)
            logger.info(f"LoRA run {run_id} finished ({run_record['status']}): "
                        f"base WER={final_result.get('base_eval')} vs lora WER={final_result.get('lora_eval')}")
            return run_record
        finally:
            self._proc = None
            with self._lock:
                self._running = False
                self._progress = None

    def cancel(self) -> bool:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            return True
        return False

    # ── Activate / Revert ───────────────────────────────────────────────────

    def activate(self, run_id: str) -> dict:
        state = self._load()
        run = next((r for r in state['runs'] if r.get('id') == run_id), None)
        if run is None:
            raise ValueError(f"Unknown voice model run: {run_id}")
        model_dir = Path(run['model_dir'])
        if not (model_dir / 'model.bin').exists():
            raise ValueError('Converted model files are missing on disk')

        current = ((getattr(self.recorder.cm, 'config', None) or {}).get('whisper') or {}).get('model') or 'large-v3-turbo'
        if not state.get('active_run'):
            state['previous_model'] = current
        state['active_run'] = run_id
        self._save(state)

        if self._on_switch_model:
            self._on_switch_model(str(model_dir))
        logger.info(f"Activated LoRA voice model {run_id} ({model_dir})")
        return run

    def revert(self) -> str:
        state = self._load()
        prev = state.get('previous_model') or 'large-v3-turbo'
        state['active_run'] = None
        self._save(state)
        if self._on_switch_model:
            self._on_switch_model(prev)
        logger.info(f"Reverted speech model to {prev}")
        return prev

    def delete_run(self, run_id: str) -> bool:
        state = self._load()
        if state.get('active_run') == run_id:
            raise ValueError('Revert to the base model before deleting the active voice model')
        kept = []
        removed = None
        for r in state['runs']:
            if r.get('id') == run_id:
                removed = r
            else:
                kept.append(r)
        if removed is None:
            return False
        shutil.rmtree(removed.get('model_dir', ''), ignore_errors=True)
        shutil.rmtree(self.datasets_dir / run_id, ignore_errors=True)
        state['runs'] = kept
        self._save(state)
        return True

    # ── Status for the Training screen ──────────────────────────────────────

    def status(self) -> dict:
        state = self._load()
        cfg_langs = ((getattr(self.recorder.cm, 'config', None) or {}).get('whisper') or {}).get('languages') or None
        runs = list(reversed(state.get('runs') or []))
        return {
            'venv_ready': self.venv_ready(),
            'running': self._running,
            'progress': self._progress,
            'dataset': lora_data.dataset_stats(self.store, languages=cfg_langs),
            'active_run': state.get('active_run'),
            'previous_model': state.get('previous_model'),
            'runs': runs[:5],
        }
