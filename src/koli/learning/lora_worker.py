# learning/lora_worker.py
# Standalone subprocess worker run inside the dedicated LoRA training venv
# (%APPDATA%\koli\learning\lora_venv). Keeps PyTorch, PEFT and Transformers
# completely isolated from Koli's lightweight runtime venv and guarantees all
# GPU memory is freed when the worker exits.
#
# Usage:
#   lora_venv/Scripts/python.exe -m koli.learning.lora_worker \
#       --train train.jsonl --holdout holdout.jsonl --out models/voice-20261216 \
#       --base openai/whisper-large-v3-turbo --epochs 2 --device-index 0
#
# Streams one JSON object per line to stdout for live progress tracking.

import argparse
import collections
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path


def emit(stage: str, pct: float = 0.0, message: str = '', **extra):
    payload = {'stage': stage, 'pct': round(float(pct), 1), 'message': message, **extra}
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def load_jsonl(path: str) -> list:
    rows = []
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


# Decodes FLAC/WAV audio directly to 16 kHz mono float32 via PyAV.
def decode_audio(path: str, target_sr: int = 16000):
    import av
    import numpy as np

    chunks = []
    with av.open(path) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format='fltp', layout='mono', rate=target_sr)
        for frame in container.decode(stream):
            for resampled in resampler.resample(frame):
                chunks.append(resampled.to_ndarray().reshape(-1))
        for resampled in resampler.resample(None):
            chunks.append(resampled.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32)


def word_errors(reference: str, hypothesis: str) -> tuple:
    import re
    norm = lambda s: re.sub(r'[^\w\s]', '', (s or '').lower()).split()
    ref, hyp = norm(reference), norm(hypothesis)
    if not ref:
        return len(hyp), 0
    prev = list(range(len(hyp) + 1))
    for i, r_tok in enumerate(ref, 1):
        curr = [i] + [0] * len(hyp)
        for j, h_tok in enumerate(hyp, 1):
            cost = 0 if r_tok == h_tok else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[-1], len(ref)


def evaluate_ct2(model_source: str, holdout_rows: list, device: str, device_index: int, compute_type: str) -> dict:
    from faster_whisper import WhisperModel

    model = WhisperModel(model_source, device=device, device_index=device_index, compute_type=compute_type)
    total_err, total_words = 0, 0
    by_lang = collections.defaultdict(lambda: [0, 0])
    try:
        for row in holdout_rows:
            audio = decode_audio(row['audio'])
            if len(audio) == 0:
                continue
            lang = row.get('language') or None
            segments, _ = model.transcribe(audio, language=lang, beam_size=5,
                                           condition_on_previous_text=False, vad_filter=True)
            hyp = ''.join(s.text for s in segments).strip()
            err, words = word_errors(row['text'], hyp)
            total_err += err
            total_words += words
            by_lang[lang or '?'][0] += err
            by_lang[lang or '?'][1] += words
    finally:
        try:
            model.model.unload_model()
        except Exception:
            pass
    overall = round(total_err / total_words, 4) if total_words else 0.0
    per_lang = {lang: round(e / w, 4) if w else 0.0 for lang, (e, w) in sorted(by_lang.items())}
    return {'wer': overall, 'errors': total_err, 'words': total_words, 'by_language': per_lang}


def train_and_convert(args):
    import torch
    from peft import LoraConfig, get_peft_model
    from torch.utils.data import DataLoader, Dataset
    from transformers import WhisperForConditionalGeneration, WhisperProcessor

    started = time.monotonic()
    use_cuda = torch.cuda.is_available() and not args.cpu
    device = torch.device(f'cuda:{args.device_index}' if use_cuda else 'cpu')
    dtype = (torch.bfloat16 if use_cuda and torch.cuda.is_bf16_supported()
             else (torch.float16 if use_cuda else torch.float32))

    train_rows = load_jsonl(args.train)
    holdout_rows = load_jsonl(args.holdout) if args.holdout and os.path.exists(args.holdout) else []
    if not train_rows:
        raise ValueError('No training clips found in train.jsonl')

    emit('loading', 5, f'Loading {args.base} on {device} ({len(train_rows)} train clips)...')
    processor = WhisperProcessor.from_pretrained(args.base)
    model = WhisperForConditionalGeneration.from_pretrained(args.base, torch_dtype=dtype)
    model.config.use_cache = False

    lora_cfg = LoraConfig(
        r=args.lora_r,
        lora_alpha=args.lora_r * 2,
        target_modules=['q_proj', 'v_proj'],
        lora_dropout=0.05,
        bias='none',
    )
    model = get_peft_model(model, lora_cfg)
    model.to(device)

    class ClipDataset(Dataset):
        def __init__(self, rows):
            self.rows = rows

        def __len__(self):
            return len(self.rows)

        def __getitem__(self, idx):
            row = self.rows[idx]
            audio = decode_audio(row['audio'])
            feats = processor.feature_extractor(audio, sampling_rate=16000, return_tensors='pt').input_features[0]
            lang = row.get('language') or 'en'
            processor.tokenizer.set_prefix_tokens(language=lang, task='transcribe')
            labels = processor.tokenizer(row['text']).input_ids
            return {'input_features': feats, 'labels': labels}

    pad_id = processor.tokenizer.pad_token_id

    def collate(batch):
        feats = torch.stack([b['input_features'] for b in batch])
        max_len = max(len(b['labels']) for b in batch)
        labels = torch.full((len(batch), max_len), -100, dtype=torch.long)
        for i, b in enumerate(batch):
            seq = b['labels']
            labels[i, :len(seq)] = torch.tensor(seq, dtype=torch.long)
        labels[labels == pad_id] = -100
        return {'input_features': feats, 'labels': labels}

    loader = DataLoader(ClipDataset(train_rows), batch_size=args.batch_size, shuffle=True,
                        collate_fn=collate, num_workers=0)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.01)
    total_steps = max(1, (len(loader) * args.epochs + args.grad_accum - 1) // args.grad_accum)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=total_steps)

    emit('training', 10, f'Training LoRA for {args.epochs} epoch(s) ({total_steps} steps)...')
    model.train()
    step = 0
    running_loss = 0.0
    optimizer.zero_grad()

    for epoch in range(args.epochs):
        for batch_idx, batch in enumerate(loader):
            feats = batch['input_features'].to(device=device, dtype=dtype)
            labels = batch['labels'].to(device=device)
            out = model(input_features=feats, labels=labels)
            loss = out.loss / args.grad_accum
            loss.backward()
            running_loss += float(out.loss.detach().cpu())

            if (batch_idx + 1) % args.grad_accum == 0 or (batch_idx + 1) == len(loader):
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad()
                step += 1
                if step == 1 or step % 10 == 0 or step == total_steps:
                    pct = 10 + 60 * (step / total_steps)
                    avg_loss = round(running_loss / max(1, (batch_idx + 1)), 4)
                    emit('training', pct, f'Epoch {epoch + 1}/{args.epochs} · step {step}/{total_steps} · loss {avg_loss}',
                         epoch=epoch + 1, step=step, total_steps=total_steps, loss=avg_loss)
        running_loss = 0.0

    # Merge LoRA into base weights and convert to CTranslate2.
    emit('merging', 72, 'Merging LoRA weights into base model...')
    merged = model.merge_and_unload()
    out_dir = Path(args.out)
    out_dir.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='koli-lora-merge-') as tmp_hf:
        merged.save_pretrained(tmp_hf)
        processor.save_pretrained(tmp_hf)
        del merged, model
        if use_cuda:
            torch.cuda.empty_cache()

        emit('converting', 78, 'Converting merged model to CTranslate2...')
        import ctranslate2
        if out_dir.exists():
            shutil.rmtree(out_dir)
        converter = ctranslate2.converters.TransformersConverter(
            tmp_hf,
            copy_files=['tokenizer.json', 'preprocessor_config.json'],
        )
        converter.convert(str(out_dir), quantization='float16' if use_cuda else 'int8', force=True)

    # Holdout WER gate: compare base model vs fine-tuned CT2 model on holdout clips.
    base_eval, lora_eval = None, None
    passed_gate = True
    if holdout_rows:
        ct2_device = 'cuda' if use_cuda else 'cpu'
        ct2_compute = 'float16' if use_cuda else 'int8'
        emit('evaluating', 85, f'Evaluating base model on {len(holdout_rows)} holdout clips...')
        base_eval = evaluate_ct2(args.base_ct2, holdout_rows, ct2_device, args.device_index, ct2_compute)
        emit('evaluating', 93, f'Evaluating your voice model on {len(holdout_rows)} holdout clips...')
        lora_eval = evaluate_ct2(str(out_dir), holdout_rows, ct2_device, args.device_index, ct2_compute)
        passed_gate = lora_eval['wer'] < base_eval['wer']

    elapsed = round(time.monotonic() - started, 1)
    result = {
        'model_dir': str(out_dir),
        'base_model': args.base,
        'train_clips': len(train_rows),
        'holdout_clips': len(holdout_rows),
        'epochs': args.epochs,
        'seconds': elapsed,
        'base_eval': base_eval,
        'lora_eval': lora_eval,
        'passed_gate': passed_gate,
    }
    emit('done', 100, 'Voice model ready' if passed_gate else 'Holdout WER did not beat the base model', result=result)


def main():
    p = argparse.ArgumentParser(description='Koli Phase 5 LoRA voice model trainer')
    p.add_argument('--train', required=True)
    p.add_argument('--holdout', default='')
    p.add_argument('--out', required=True)
    p.add_argument('--base', default='openai/whisper-large-v3-turbo')
    p.add_argument('--base-ct2', default='large-v3-turbo')
    p.add_argument('--epochs', type=int, default=2)
    p.add_argument('--batch-size', type=int, default=4)
    p.add_argument('--grad-accum', type=int, default=4)
    p.add_argument('--lr', type=float, default=1e-4)
    p.add_argument('--lora-r', type=int, default=16)
    p.add_argument('--device-index', type=int, default=0)
    p.add_argument('--cpu', action='store_true')
    args = p.parse_args()
    try:
        train_and_convert(args)
    except Exception as e:
        emit('error', 0, str(e))
        sys.exit(1)


if __name__ == '__main__':
    main()
