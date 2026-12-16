// screens/training.js
// Training: Koli learns your voice from the dictations you already make, with
// nothing for you to do. This screen is the switch and the disk cap, what is
// kept and how much space it takes, what Koli noticed this week, what the night
// pass found, the recent clips (play one, or Test how the night model hears it,
// without learning anything), and the delete buttons. The work happens in
// learning/ and services/learning.py.
// Design: docs/design/self-learning.md.

import { html, useEffect, useState } from '../../vendor/preact-htm.module.js';
import { call } from '../api.js';
import { app, confirmModal, fmtBytes, textDir, toast, useSetting } from '../store.js';
import { Icon, Segmented } from '../ui.js';
import { SettingRow, TaskProgress, settingsBySection, useRunningTasks } from './shared.js';

const size = (n) => (n ? fmtBytes(n) : '0 MB');
const fmtDate = (ts) => (ts ? new Date(ts).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }) : '—');
const fmtTime = (ts) => (ts ? new Date(ts).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '');
const LANGUAGE = { en: 'English', he: 'Hebrew', ar: 'Arabic', '?': 'Unknown' };

// ── The switch and the cap ──────────────────────────────────────────────────

function Settings() {
  const schema = app.use((s) => s.schema);
  const rows = settingsBySection(schema, 'learning');
  return html`<section class="card" aria-labelledby="h-learn-on">
    <div class="card-head"><div><h2 id="h-learn-on">Learn from my dictations</h2>
      <p>Koli keeps your clips on this computer and learns from them at night. You never have to train it.</p></div></div>
    ${rows.map((s) => html`<${SettingRow} s=${s} />`)}
  </section>`;
}

// ── Disk ────────────────────────────────────────────────────────────────────

function Storage({ st, onOpen }) {
  const share = st.cap_bytes ? Math.min(1, st.used_bytes / st.cap_bytes) : 0;
  return html`<section class="card pad stack" aria-labelledby="h-learn-disk">
    <div class="row-flex" style="justify-content:space-between"><span class="card-title" id="h-learn-disk">Disk</span>
      <button type="button" class="btn ghost sm" onClick=${onOpen}><${Icon} name="folder" size="sm" />Open folder</button></div>
    <div><span class="stat">${size(st.used_bytes)}</span> <span class="muted">of ${size(st.cap_bytes)}</span></div>
    <div class="bar-meter" role="meter" aria-label="Disk used" aria-valuemin="0" aria-valuemax="100" aria-valuenow=${Math.round(share * 100)}>
      <span style=${`transform:scaleX(${share});background:${share > 0.9 ? 'var(--warn)' : 'var(--acc)'}`}></span></div>
    <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px">
      ${[[st.clips.toLocaleString(), 'clips with audio'], [`${st.audio_hours} h`, 'of your speech'],
        [fmtDate(st.oldest), 'oldest clip'], [Object.entries(st.by_language).map(([l, n]) => `${LANGUAGE[l] || l} ${n}`).join(' · ') || '—', 'by language']]
        .map(([v, l]) => html`<div style="min-width:0"><div class="stat" style="font-size:17px;overflow-wrap:anywhere">${v}</div><div class="small muted">${l}</div></div>`)}
    </div>
    <p class="small muted" style="margin:0">When the space is full, the clips Koli needs least go first. What it learned from them stays.</p>
  </section>`;
}

// ── What Koli noticed this week ─────────────────────────────────────────────
// Free signals: nobody checks anything, they come from how you use Koli.

function Week({ w }) {
  return html`<section class="card pad stack" aria-labelledby="h-learn-week">
    <span class="card-title" id="h-learn-week">This week</span>
    <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px">
      ${[[w.typed, 'typed'], [w.dropped, 'dropped as noise'],
        [w.said_again, 'you said again'], [w.after_drop, 'said again after a drop']]
        .map(([v, l]) => html`<div><div class="stat">${v}</div><div class="small muted">${l}</div></div>`)}
    </div>
    <p class="small muted" style="margin:0">“Said again” means you repeated a dictation within half a minute in the same window: a hint that Koli got the first one wrong.</p>
  </section>`;
}

// ── The night pass ──────────────────────────────────────────────────────────
// Bigger models hear the clips again while nobody uses the PC. Only labels so
// far: what they agree on will be what Koli learns from in a later update.

const NIGHT_WAIT = {
  off: 'Off.',
  battery: 'Waiting for mains power.',
  busy: 'Waiting for the dictation or meeting to end.',
  model: 'Waiting for the speech model to be ready on this computer.',
  in_use: 'Waiting until the PC is locked or left alone for 10 minutes.',
};

function Night({ n }) {
  const c = n.counts;
  const line = n.running ? 'Listening now. It stops the moment you come back.'
    : n.needs.length ? `Needs these models on this computer: ${n.needs.join(', ')}.`
    : n.left === 0 && n.heard ? 'Every clip has been heard. New ones wait for the next quiet time.'
    : NIGHT_WAIT[n.waiting] || 'Starting within a minute.';
  return html`<section class="card pad stack" aria-labelledby="h-learn-night">
    <span class="card-title" id="h-learn-night">At night</span>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:12px">
      ${[[n.heard.toLocaleString(), `heard, ${n.left.toLocaleString()} left`],
        ...(c.cloud_trusted ? [[c.cloud_trusted.toLocaleString(), 'trusted from Cloud AI']] : []),
        [c.same, 'Koli had it right'], [c.differs, 'two models agree on other words'],
        [c.disagree, 'models disagree: skipped'], [c.speech, 'real speech Koli dropped'], [c.wrong_language, 'in the wrong language']]
        .map(([v, l]) => html`<div><div class="stat">${v}</div><div class="small muted">${l}</div></div>`)}
    </div>
    <p class="small muted" style="margin:0">${line} Cloud AI dictations are trusted directly without re-listening.
      ${n.last_run ? ` Last run: ${fmtTime(n.last_run)}.` : ''}</p>
  </section>`;
}

// ── Phase 3: Auto-learn ─────────────────────────────────────────────────────
// Mines trusted clips, gates on the 30% holdout set, applies winners for a
// 7-day trial, and rolls them back automatically if your fix rate rises.

function AutoLearn({ al, onChanged }) {
  const [busy, setBusy] = useState(false);
  const runNow = async () => {
    setBusy(true);
    try {
      const res = await call('learning_run_auto_learn');
      if (res.skipped) toast(res.reason === 'trial_active' ? 'A 7-day trial is already running' : 'Auto-learn skipped');
      else if (res.applied) toast(`Started a 7-day trial with ${res.applied} new item${res.applied === 1 ? '' : 's'}`);
      else toast(`Checked ${res.candidates} candidate${res.candidates === 1 ? '' : 's'} — none passed the holdout gate`);
      onChanged();
    } catch (e) { toast(e.message, { kind: 'err' }); }
    finally { setBusy(false); }
  };
  const undo = async (id) => {
    if (!(await confirmModal({ title: 'Undo this learned batch?',
      body: 'Every word or correction added in this trial will be removed and will not be re-added.', confirm: 'Undo', danger: true }))) return;
    try {
      await call('learning_rollback_trial', id);
      toast('Trial undone');
      onChanged();
    } catch (e) { toast(e.message, { kind: 'err' }); }
  };
  const active = al.active_trial;
  const warnedMics = (al.mics || []).filter((m) => m.warn);
  return html`<section class="card pad stack" aria-labelledby="h-learn-auto">
    <div class="row-flex" style="justify-content:space-between;align-items:center">
      <div><span class="card-title" id="h-learn-auto">Auto-learn</span>
        <p class="small muted" style="margin:2px 0 0">New words and fixes must pass your 30% holdout set and a 7-day trial.</p></div>
      <button type="button" class="btn sm" disabled=${busy || Boolean(active)} onClick=${runNow}>
        ${busy ? 'Checking…' : 'Check now'}</button>
    </div>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:12px">
      ${[[al.promoted_items || 0, 'learned & kept'],
        [active ? `${active.items.length} (${active.days_left}d left)` : 'None', 'in 7-day trial'],
        [al.rejected_count || 0, 'rolled back']]
        .map(([v, l]) => html`<div><div class="stat" style="font-size:17px">${v}</div><div class="small muted">${l}</div></div>`)}
    </div>
    ${active && html`<div class="notice info" style="flex-direction:column;align-items:stretch;gap:8px">
      <div class="row-flex" style="justify-content:space-between;align-items:center">
        <strong>Active trial · ${active.days_left} day${active.days_left === 1 ? '' : 's'} left</strong>
        <button type="button" class="btn ghost sm" onClick=${() => undo(active.id)}>Undo</button>
      </div>
      <div class="small muted">Fix rate: ${active.trial_fix_rate ?? 0} / 100 (${active.trial_clips} clips) vs baseline ${active.baseline_fix_rate} / 100.</div>
      <div class="row-flex" style="flex-wrap:wrap;gap:6px">
        ${(active.items || []).map((it) => html`<span class="chip">${it.kind === 'correction' ? `${(it.heard || []).join('/')} → ${it.term}` : it.term}</span>`)}
      </div>
    </div>`}
    ${(al.recent_trials || []).length > 0 && html`<div class="stack" style="gap:6px">
      ${al.recent_trials.slice(0, 3).map((t) => html`<div class="row-flex small" style="justify-content:space-between;gap:8px">
        <span><strong>${t.status === 'promoted' ? 'Kept' : 'Rolled back'}</strong> · ${(t.items || []).map((i) => i.term).join(', ')}</span>
        <span class="muted">${t.reason || fmtDate(t.resolved_at)}</span>
      </div>`)}
    </div>`}
    ${warnedMics.map((m) => html`<div class="notice warn"><${Icon} name="alert" />
      <span>${m.mic}: ${m.false_drop_pct}% false drops (${m.false_drops} of ${m.total} clips in the last 30 days).</span></div>`)}
    ${al.last_run && html`<p class="small muted" style="margin:0">Last checked: ${fmtTime(al.last_run)}.</p>`}
  </section>`;
}

// ── Phase 5: Your voice model (LoRA) ────────────────────────────────────────
// Fine-tunes Whisper on your hotkey clips in an isolated PyTorch venv, gates
// the converted CTranslate2 model on holdout WER, and activates or reverts it.

const fmtWer = (ev) => (ev && typeof ev.wer === 'number' ? `${(ev.wer * 100).toFixed(1)}%` : '—');

function Lora({ lora, onChanged }) {
  const tasks = useRunningTasks('lora');
  const busy = tasks.length > 0 || lora.running;
  const ds = lora.dataset || {};
  const setup = () => call('learning_lora_setup').then(() => toast('Installing LoRA trainer…'))
    .catch((e) => toast(e.message, { kind: 'err' }));
  const train = () => call('learning_lora_train', 2).then(() => toast('Voice model training started'))
    .catch((e) => toast(e.message, { kind: 'err' }));
  const activate = (id) => call('learning_lora_activate', id)
    .then(() => { toast('Switched to your voice model'); onChanged(); })
    .catch((e) => toast(e.message, { kind: 'err' }));
  const revert = () => call('learning_lora_revert')
    .then((m) => { toast(`Reverted to ${m}`); onChanged(); })
    .catch((e) => toast(e.message, { kind: 'err' }));
  const remove = async (id) => {
    if (!(await confirmModal({ title: 'Delete this voice model?',
      body: 'The converted model files on disk will be deleted.', confirm: 'Delete', danger: true }))) return;
    call('learning_lora_delete', id).then(() => { toast('Model deleted'); onChanged(); })
      .catch((e) => toast(e.message, { kind: 'err' }));
  };
  useEffect(() => { if (!busy) onChanged(); }, [tasks.length]);
  return html`<section class="card pad stack" aria-labelledby="h-learn-lora">
    <div class="row-flex" style="justify-content:space-between;align-items:center;gap:12px">
      <div><span class="card-title" id="h-learn-lora">Your voice model (LoRA)</span>
        <p class="small muted" style="margin:2px 0 0">Fine-tunes a local Whisper model on your hotkey clips and gates it on your 30% holdout set.</p></div>
      <div class="row-flex" style="gap:8px">
        ${!lora.venv_ready
          ? html`<button type="button" class="btn sm" disabled=${busy} onClick=${setup}>Set up trainer</button>`
          : html`<button type="button" class="btn sm" disabled=${busy || !ds.ready} onClick=${train}>Train voice model</button>`}
        ${lora.active_run && html`<button type="button" class="btn ghost sm" onClick=${revert}>Revert</button>`}
      </div>
    </div>
    ${tasks.map((t) => html`<${TaskProgress} key=${t.id} task=${t} />`)}
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:12px">
      ${[[`${(ds.train || 0).toLocaleString()} (${ds.train_minutes || 0}m)`, 'hotkey train clips'],
        [`${(ds.holdout || 0).toLocaleString()} (${ds.holdout_minutes || 0}m)`, 'holdout test clips'],
        [lora.venv_ready ? 'Ready' : 'Not installed', 'trainer env'],
        [lora.active_run ? 'Active' : 'Base model', 'speech model']]
        .map(([v, l]) => html`<div><div class="stat" style="font-size:17px">${v}</div><div class="small muted">${l}</div></div>`)}
    </div>
    ${!lora.venv_ready && html`<p class="small muted" style="margin:0">
      Trainer installs PyTorch CUDA + PEFT + Transformers in an isolated folder inside your learning directory (~3 GB once).</p>`}
    ${(lora.runs || []).length > 0 && html`<div class="stack" style="gap:8px">
      ${lora.runs.map((r) => html`<div class="row-flex small" style="justify-content:space-between;align-items:center;gap:8px;padding:8px 10px;border:1px solid var(--line);border-radius:8px">
        <div>
          <strong>${r.id}</strong> · ${r.status === 'passed' ? 'Passed holdout' : 'Did not beat base'}
          ${r.base_eval && r.lora_eval && html` · WER ${fmtWer(r.base_eval)} → <strong>${fmtWer(r.lora_eval)}</strong>`}
          <span class="muted"> (${r.train_clips} clips, ${Math.round((r.seconds || 0) / 60)}m)</span>
        </div>
        <div class="row-flex" style="gap:6px">
          ${lora.active_run === r.id
            ? html`<span class="chip">Active</span>`
            : html`<button type="button" class="btn sm" onClick=${() => activate(r.id)}>Use</button>
                   <button type="button" class="btn ghost sm" onClick=${() => remove(r.id)}>Delete</button>`}
        </div>
      </div>`)}
    </div>`}
  </section>`;
}

// ── Recent clips: play, and Test with the night model ───────────────────────

const KIND = { hotkey: 'hotkey', auto: 'text field', continuous: 'continuous' };
const VERDICT = {
  same: ['ok', 'The night model heard the same'],
  different: ['warn', 'The night model heard it differently'],
  differs: ['warn', 'Two models agree on these words, and Koli typed others. Not always better'],
  disagree: ['', 'The two models disagree, so this clip is skipped'],
  unsure: ['', 'Not sure enough to count, so this clip is skipped'],
  speech: ['warn', 'Real speech: Koli dropped it'],
  noise: ['ok', 'Noise: dropping it was right'],
};
const PAGE = 20;

// One clip player for the whole list: a second Play stops the first.
let player = null;
function usePlayer() {
  const [playing, setPlaying] = useState(null);
  const stop = () => { if (player) { player.pause(); player = null; } setPlaying(null); };
  const play = async (id) => {
    if (playing === id) { stop(); return; }
    stop();
    try {
      const { url } = await call('learning_audio', id);
      player = new Audio(url);
      player.onended = () => setPlaying(null);
      await player.play();
      setPlaying(id);
    } catch (e) { toast(e.message, { kind: 'err' }); setPlaying(null); }
  };
  useEffect(() => stop, []);
  return [playing, play];
}

function NightResult({ t }) {
  const [tone, label] = VERDICT[t.verdict] || ['', ''];
  return html`<div class="stack" style="gap:4px;padding:8px 10px;border-radius:10px;background:var(--sunk)">
    <div class="small"><span class="muted">Night:</span>${' '}
      <span dir=${textDir(t.text)}>${t.words.length ? t.words.map((w, i) => html`${i ? ' ' : ''}${w.changed
        ? html`<mark class="night-diff">${w.text}</mark>` : w.text}`)
        : html`<i class="muted">no words</i>`}</span></div>
    ${t.other && html`<div class="small"><span class="muted">Other model:</span>${' '}<span dir=${textDir(t.other)}>${t.other}</span></div>`}
    <div class="small" style=${`color:var(--${tone || 'mute'})`}>${label}
      <span class="muted"> · ${t.model}${t.seconds != null ? ` · ${t.seconds}s` : ''} · word confidence ${Math.round(t.mean_prob * 100)}%</span></div>
  </div>`;
}

function Clip({ c, playing, onPlay, onTested }) {
  const [busy, setBusy] = useState(false);
  const [needs, setNeeds] = useState(null);
  const downloads = useRunningTasks('download').filter((t) => needs && needs.some((n) => n.key === t.ref));
  const dropped = c.outcome.startsWith('dropped');
  const test = () => {
    setBusy(true);
    call('learning_test', c.id).then((r) => { if (r.needs) setNeeds(r.needs); else { setNeeds(null); onTested(c.id, r); } })
      .catch((e) => toast(e.message, { kind: 'err' })).finally(() => setBusy(false));
  };
  const download = () => needs.forEach((n) => call('model_download', n.key).catch((e) => toast(e.message, { kind: 'err' })));
  const tags = [fmtTime(c.ts), c.app.replace(/\.exe$/i, ''), `${c.seconds}s`, KIND[c.kind] || c.kind,
    c.signals.repeats && 'said again', c.signals.after_drop && 'after a drop'].filter(Boolean);
  return html`<div class="stack" style="gap:6px;padding:12px 18px;border-top:1px solid var(--line)">
    <div class="row-flex" style="gap:10px;align-items:center">
      <button type="button" class="btn ghost sm" disabled=${!c.has_audio} aria-label=${playing ? 'Stop' : 'Play the clip'}
        title=${c.has_audio ? '' : 'The audio was deleted to save space'} onClick=${() => onPlay(c.id)}>
        <${Icon} name=${playing ? 'pause' : 'play'} size="sm" /></button>
      <span class="small muted grow" style="min-width:0">${tags.join(' · ')}</span>
      ${dropped && html`<span class="chip" style="color:var(--warn)" title=${c.why}>dropped</span>`}
      <button type="button" class="btn sm" disabled=${busy || !c.has_audio} onClick=${test}>${busy ? 'Listening…' : 'Test'}</button>
    </div>
    <div class="small"><span class="muted">${dropped ? 'Heard:' : 'Typed:'}</span>${' '}
      <span dir=${textDir(c.typed || c.heard)}>${c.typed || c.heard || html`<i class="muted">nothing</i>`}</span>
      ${dropped && c.why && html`<span class="muted"> · ${c.why}</span>`}</div>
    ${c.test && html`<${NightResult} t=${c.test} />`}
    ${needs && html`<div class="notice info" style="align-items:center"><span class="grow">The night model isn't on this computer yet:
      ${needs.map((n) => n.label).join(', ')}. It downloads once.</span>
      ${downloads.length ? html`<${TaskProgress} task=${downloads[0]} />` : html`<button type="button" class="btn sm" onClick=${download}>Download</button>`}</div>`}
  </div>`;
}

function RecentClips({ refresh }) {
  const [show, setShow] = useState('all');
  const [data, setData] = useState({ total: 0, items: [] });
  const [limit, setLimit] = useState(PAGE);
  const [playing, play] = usePlayer();
  const load = () => call('learning_recent', limit, 0, show).then(setData).catch(() => {});
  useEffect(() => { load(); }, [show, limit, refresh]);
  const tested = (id, test) => setData((d) => ({ ...d, items: d.items.map((c) => (c.id === id ? { ...c, test } : c)) }));
  return html`<section class="card" aria-labelledby="h-learn-recent">
    <div class="card-head"><div><h2 id="h-learn-recent">Recent clips</h2>
      <p>Play what you said, and press Test to hear it with the night model. Nothing is learned from a test.</p></div>
      <${Segmented} label="Show" value=${show} onChange=${(v) => { setShow(v); setLimit(PAGE); }}
        options=${[['all', 'All'], ['typed', 'Typed'], ['dropped', 'Dropped'], ['again', 'Said again'], ['night', 'Night found']]} /></div>
    ${data.items.length === 0 ? html`<div class="empty">No clips here yet.</div>`
      : data.items.map((c) => html`<${Clip} key=${c.id} c=${c} playing=${playing === c.id} onPlay=${play} onTested=${tested} />`)}
    ${data.total > data.items.length && html`<div style="padding:10px 18px;border-top:1px solid var(--line)">
      <button type="button" class="btn ghost sm" onClick=${() => setLimit(limit + PAGE)}>Show more (${data.total - data.items.length} left)</button></div>`}
  </section>`;
}

// ── Deleting ────────────────────────────────────────────────────────────────

function Delete({ onDeleted }) {
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const run = async (title, body, action) => {
    if (!(await confirmModal({ title, body, confirm: 'Delete', danger: true }))) return;
    try {
      const n = await action();
      toast(n ? `Deleted ${n} clip${n === 1 ? '' : 's'}` : 'Nothing to delete');
      onDeleted();
    } catch (e) { toast(e.message, { kind: 'err' }); }
  };
  const recent = (span, label) => run(`Delete the ${label}?`, `Every clip kept in the ${label} goes, audio and record.`,
    () => call('learning_delete_recent', span));
  return html`<section class="card pad stack" aria-labelledby="h-learn-del">
    <span class="card-title" id="h-learn-del">Delete clips</span>
    <div class="row-flex" style="flex-wrap:wrap;gap:8px">
      <button type="button" class="btn" onClick=${() => recent('hour', 'last hour')}>Last hour</button>
      <button type="button" class="btn" onClick=${() => recent('day', 'last day')}>Last day</button>
      <button type="button" class="btn" onClick=${() => recent('week', 'last week')}>Last week</button>
    </div>
    <div class="row-flex" style="flex-wrap:wrap;gap:8px;align-items:center">
      <input class="inp" type="date" id="learn-from" aria-label="From" value=${from} onInput=${(e) => setFrom(e.currentTarget.value)} />
      <span class="muted">to</span>
      <input class="inp" type="date" id="learn-to" aria-label="To" value=${to} onInput=${(e) => setTo(e.currentTarget.value)} />
      <button type="button" class="btn" disabled=${!from || !to}
        onClick=${() => run('Delete these days?', `Every clip from ${from} to ${to} goes.`, () => call('learning_delete_range', from, to))}>Delete range</button>
    </div>
    <div><button type="button" class="btn danger" onClick=${() => run('Delete every clip?',
      'All clips and their records go. Turn off “Learn from my dictations” too if you want Koli to stop keeping new ones.',
      () => call('learning_delete_all'))}><${Icon} name="trash" size="sm" />Delete everything</button></div>
  </section>`;
}

// ── The screen ──────────────────────────────────────────────────────────────

export function TrainingScreen() {
  const [st, setSt] = useState(null);
  const [error, setError] = useState('');
  const on = useSetting('learning.enabled');
  const delivered = app.use((s) => s.pipeline.filter((p) => p.stage === 'delivered' || p.stage === 'empty').length);
  const [version, setVersion] = useState(0);   // bumps after a delete, so the list reloads too
  const load = () => call('learning_state').then((s) => { setSt(s); setError(''); }).catch((e) => setError(e.message));
  const deleted = () => { load(); setVersion((v) => v + 1); };
  useEffect(() => { load(); }, [on, delivered]);
  const open = () => call('learning_open_folder').catch((e) => toast(e.message, { kind: 'err' }));

  return html`<div class="page narrow">
    <div class="page-head"><div><h1 class="page-title">Training</h1>
      <p class="page-sub">You talk. Koli learns at night. Nothing for you to check or train.</p></div></div>
    <${Settings} />
    ${error && html`<div class="notice warn"><${Icon} name="alert" /><span>${error}</span></div>`}
    ${!on && st && st.records === 0 && html`<div class="notice info"><${Icon} name="lock" />
      <span>Off. Nothing is kept until you turn it on. Voice commands, meetings and apps you exclude on the Apps screen are never kept.</span></div>`}
    ${st && html`<div class="grid-cards"><${Storage} st=${st} onOpen=${open} /><${Week} w=${st.week} /></div>
      ${st.auto_learn && html`<${AutoLearn} al=${st.auto_learn} onChanged=${load} />`}
      ${st.lora && html`<${Lora} lora=${st.lora} onChanged=${load} />`}
      ${st.night && html`<${Night} n=${st.night} />`}
      <${RecentClips} refresh=${`${delivered}:${version}`} />
      <${Delete} onDeleted=${deleted} />`}
  </div>`;
}
