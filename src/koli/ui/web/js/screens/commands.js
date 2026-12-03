// screens/commands.js
// Commands & AI: the wake word ("Hey Koli" or your own recorded word, which
// starts a command with no shortcut), voice commands (say a trigger after the
// command shortcut and it presses keys, types text, runs a program or
// rewrites the selection, with optional follow-up steps, in as many phrases
// and languages as you like), AI actions (any request no command matches,
// with the approval password and the activity list) and AI transforms
// (rewrite the selection with a model, from a shortcut). Shipped entries can be changed, switched off
// or reset; your own are kept as-is across updates.

import { html, useEffect, useState } from '../../vendor/preact-htm.module.js';
import { call } from '../api.js';
import { app, closeModal, confirmModal, openModal, saveSetting, toast, useSetting } from '../store.js';
import { HotkeyCapture, Icon, Keys, Toggle } from '../ui.js';
import { KindBadge, SettingRow, splitModel, TaskProgress, useAiCatalog, useRunningTasks } from './shared.js';

const ACTIONS = [['hotkey', 'Press keys', 'KEYS', 'acc'], ['type', 'Type text', 'TYPE', 'ok'], ['run', 'Run a program', 'RUN', 'warn'], ['rephrase', 'AI rewrite of the selection', 'AI', ''],
  ['script', 'AI script (saved AI action)', 'SCRIPT', 'purple'], ['agent', 'AI actions', 'AI', 'purple']];
const ACTION = Object.fromEntries(ACTIONS.map(([k, label, tag, tone]) => [k, { label, tag, tone }]));
// What a step can be set to in the editor: "undo last action" ships, it isn't made here.
const EDITABLE = ACTIONS.filter(([k]) => k !== 'agent');
const ORIGIN = { shipped: '', changed: 'changed by you', yours: 'yours' };

function TypeTag({ action }) {
  const a = ACTION[action] || { tag: '?', tone: '' };
  const style = a.tone ? `background:var(--${a.tone}-soft);color:var(--${a.tone})` : 'background:var(--sunk);color:var(--ink2)';
  return html`<span class="typ" style=${style}>${a.tag}</span>`;
}

// ── Spoken numbers in keys ────────────────────────────────────────────────
// "d {n}" hears a number 0-9; keys ending in {n} press that number.

const NUMBER = '{n}';
const MODIFIER_KEYS = ['ctrl', 'alt', 'shift', 'win'];
const lastKey = (hotkey) => String(hotkey || '').split('+').pop();

// Keys with their last key swapped for the spoken number, or back to "1".
function withNumberKey(hotkey, on) {
  const parts = String(hotkey || '').split('+').filter(Boolean);
  if (!on) return parts.map((k) => (k === NUMBER ? '1' : k)).join('+');
  if (parts.length && !MODIFIER_KEYS.includes(parts[parts.length - 1])) parts.pop();
  return [...parts, NUMBER].join('+');
}

// ── Where the keys go ─────────────────────────────────────────────────────

const SEND_TO_HELP = {
  windows: 'No app gets the keys, so only Windows and other programs’ shortcuts react. You stay where you are.',
  app: 'Koli switches to the app, presses the keys, and brings you back. Nothing is pressed if it isn’t open.',
};

// The "Send to" choice for keys: the app in front (send_to left out),
// "windows", or an app's .exe picked from the apps open now or typed.
function SendToPicker({ step, onChange }) {
  const target = step.send_to || '';
  const [pickingApp, setPickingApp] = useState(!!target && target !== 'windows');
  const [apps, setApps] = useState([]);
  const [listId] = useState(() => `open-apps-${Math.random().toString(36).slice(2)}`);
  const mode = target === 'windows' ? 'windows' : pickingApp ? 'app' : '';
  useEffect(() => { if (mode === 'app') call('command_open_apps').then(setApps).catch(() => setApps([])); }, [mode]);
  const choose = (next) => {
    setPickingApp(next === 'app');
    const send_to = next === 'windows' ? 'windows' : next === 'app' && target !== 'windows' ? target : undefined;
    onChange({ ...step, send_to });
  };
  return html`<label class="row-flex"><span class="muted">Send to</span>
      <select class="sel" aria-label="Send the keys to" onChange=${(e) => choose(e.currentTarget.value)}>
        <option value="" selected=${mode === ''}>The app you’re in</option>
        <option value="windows" selected=${mode === 'windows'}>Windows (no app)</option>
        <option value="app" selected=${mode === 'app'}>A specific app…</option>
      </select></label>
    ${mode === 'app' && html`<input class="inp mono" style="width:180px" list=${listId} placeholder="chrome.exe" value=${target}
      aria-label="App to send the keys to" onChange=${(e) => onChange({ ...step, send_to: e.currentTarget.value.trim().toLowerCase() || undefined })} />
      <datalist id=${listId}>${apps.map((a) => html`<option value=${a.exe}>${a.title}</option>`)}</datalist>`}
    ${mode && html`<span class="small muted" style="flex-basis:100%">${SEND_TO_HELP[mode]}</span>`}`;
}

function StepEditor({ step, onChange, onRemove, first, phrase }) {
  const kind = step.delay != null ? 'delay' : ACTIONS.map(([k]) => k).find((k) => step[k] != null) || 'hotkey';
  const setKind = (k) => onChange(k === 'delay' ? { delay: 0.2 } : { [k]: '' });
  const value = kind === 'delay' ? step.delay : step[kind];
  const usesNumber = kind === 'hotkey' && lastKey(value) === NUMBER;
  // A new recording keeps "last key = the number" when it ends in a digit.
  const commitKeys = (keys) => onChange({ ...step, hotkey: usesNumber && /^\d$/.test(lastKey(keys)) ? withNumberKey(keys, true) : keys });
  return html`<div class="row-flex" style="padding:10px 12px;border:1px solid var(--line);border-radius:10px">
    <select class="sel" aria-label="Step type" onChange=${(e) => setKind(e.currentTarget.value)}>
      ${[...(kind === 'agent' ? ACTIONS : EDITABLE).filter(([k]) => first || k !== 'script').map(([k, l]) => [k, l]), ...(first ? [] : [['delay', 'Wait']])]
        .map(([k, l]) => html`<option value=${k} selected=${k === kind}>${l}</option>`)}
    </select>
    ${kind === 'hotkey' && html`<${HotkeyCapture} value=${value} label="Keys" sendsKeys=${true} onCommit=${commitKeys} />
      ${(usesNumber || (phrase || '').includes(NUMBER)) && html`<label class="row-flex small">Last key = the number you said
        <${Toggle} checked=${usesNumber} label="Last key is the number you said" onChange=${(on) => onChange({ ...step, hotkey: withNumberKey(value, on) })} /></label>`}
      <${SendToPicker} step=${step} onChange=${onChange} />`}
    ${kind === 'delay' && html`<input class="inp num mono" value=${value} aria-label="Seconds" onBlur=${(e) => onChange({ delay: Number(e.currentTarget.value) || 0 })} /><span class="muted">seconds (max 60)</span>`}
    ${kind === 'script' && html`<textarea class="inp mono" rows="6" style="flex:1;min-width:260px" aria-label="AI script" value=${value || ''}
      onBlur=${(e) => onChange({ script: e.currentTarget.value })}></textarea>
      <span class="small muted" style="flex-basis:100%">Only Koli's actions. Checked and rehearsed every time it runs; deleting and big changes still ask for your password.</span>`}
    ${(kind === 'type' || kind === 'run' || kind === 'rephrase') && html`<input class=${'inp' + (kind === 'run' ? ' mono' : '')} style="flex:1;min-width:200px" dir="auto"
      aria-label=${ACTION[kind].label} value=${value || ''} placeholder=${kind === 'run' ? 'notepad.exe' : kind === 'rephrase' ? 'Rewrite this to be more concise' : 'Text to type'}
      onBlur=${(e) => onChange({ [kind]: e.currentTarget.value })} />`}
    ${onRemove && html`<button type="button" class="btn ghost icon" aria-label="Remove step" onClick=${onRemove}><${Icon} name="x" /></button>`}
  </div>`;
}

function openCommandEditor(item, reload) {
  const entry = item ? { ...item.entry } : { trigger: '', hotkey: '' };
  const action = ACTIONS.map(([k]) => k).find((k) => entry[k] != null) || 'hotkey';
  let main = { [action]: entry[action] };
  let steps = (entry.then || []).map((s) => ({ ...s }));
  let trigger = entry.trigger || '';
  let otherTriggers = [...(entry.other_triggers || [])];
  let pattern = entry.match_regex || '';
  let confirmRun = !!entry.confirm;
  const Editor = () => {
    const [, force] = useState(0);
    const rerender = () => force((x) => x + 1);
    const hasRun = main.run != null || steps.some((s) => s.run != null);
    return html`<div class="modal wide" role="dialog" aria-modal="true"><div class="modal-head"><h2>${item ? `Edit “${item.id}”` : 'New voice command'}</h2></div>
      <div class="modal-body">
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px">
          <label class="stack" style="gap:6px"><span class="eyebrow">Say</span><input class="inp" dir="auto" value=${trigger} aria-label="Trigger phrase"
            onInput=${(e) => { trigger = e.currentTarget.value; rerender(); }} placeholder="open downloads" />
            <span class="small muted">Put {n} where you say a number 0–9: “d {n}” hears “D 1” and “D two”.</span></label>
          <label class="stack" style="gap:6px"><span class="eyebrow">Or match a pattern (advanced)</span><input class="inp mono" value=${pattern} aria-label="Pattern"
            onInput=${(e) => { pattern = e.currentTarget.value; }} placeholder="regular expression" /></label>
        </div>
        <div class="stack" style="gap:6px"><span class="eyebrow">Also say</span>
          ${otherTriggers.map((p, i) => html`<div class="row-flex"><input class="inp" style="flex:1;min-width:200px" dir="auto" value=${p} aria-label=${`Other phrase ${i + 1}`}
            onInput=${(e) => { otherTriggers[i] = e.currentTarget.value; }} placeholder="תפעיל ספוטיפיי" />
            <button type="button" class="btn ghost icon" aria-label="Remove phrase" onClick=${() => { otherTriggers.splice(i, 1); rerender(); }}><${Icon} name="x" /></button></div>`)}
          <button type="button" class="btn ghost" style="align-self:flex-start" onClick=${() => { otherTriggers.push(''); rerender(); }}><${Icon} name="plus" />Another way to say it</button>
          <span class="small muted">Any language. Each phrase runs the same command.</span></div>
        <span class="eyebrow">Does</span>
        <${StepEditor} first=${true} phrase=${trigger} step=${main} onChange=${(s) => { main = s; rerender(); }} />
        ${steps.map((s, i) => html`<${StepEditor} phrase=${trigger} step=${s} onChange=${(n) => { steps[i] = n; rerender(); }} onRemove=${() => { steps.splice(i, 1); rerender(); }} />`)}
        <button type="button" class="btn ghost" style="align-self:flex-start" onClick=${() => { steps.push({ delay: 0.2 }); rerender(); }}><${Icon} name="plus" />Add a step</button>
        ${hasRun && html`<div class="notice warn" style="align-items:center"><span class="grow">Run steps execute with your user rights. A run step that uses ${'${clipboard}'} or ${'${selection}'} always asks first.</span>
          <label class="row-flex" style="color:var(--ink)">Always ask<${Toggle} checked=${confirmRun} label="Always ask before running" onChange=${(v) => { confirmRun = v; rerender(); }} /></label></div>`}
      </div>
      <div class="modal-foot"><button type="button" class="btn" onClick=${closeModal}>Cancel</button>
        <button type="button" class="btn pri" onClick=${() => {
          const others = otherTriggers.map((p) => p.trim()).filter(Boolean);
          const out = { trigger: trigger.trim(), other_triggers: others.length ? others : undefined, match_regex: pattern.trim() || undefined, ...main, then: steps.length ? steps : undefined, confirm: confirmRun || undefined };
          call('command_save', out, item ? item.id : null).then(() => { closeModal(); toast('Command saved'); reload(); }).catch((e) => toast(e.message, { kind: 'err' }));
        }}>Save</button></div></div>`;
  };
  openModal(() => html`<${Editor} />`);
}

function VoiceCommands() {
  const enabled = useSetting('voice_commands.enabled');
  const schema = app.use((s) => s.schema);
  const languageRow = schema && schema.settings.find((x) => x.path === 'voice_commands.language');
  const openAppsRow = schema && schema.settings.find((x) => x.path === 'voice_commands.open_apps_by_name');
  const cmdKey = useSetting('hotkey.command_hotkey');
  const [items, setItems] = useState([]);
  const [phrase, setPhrase] = useState('');
  const [test, setTest] = useState(null);
  const reload = () => call('commands_list').then(setItems).catch((e) => toast(e.message, { kind: 'err' }));
  useEffect(() => { reload(); }, []);
  useEffect(() => {
    if (!phrase.trim()) { setTest(null); return undefined; }
    const t = setTimeout(() => call('command_test', phrase).then(setTest).catch(() => {}), 200);
    return () => clearTimeout(t);
  }, [phrase, items]);
  const remove = async (it) => {
    const shipped = it.origin !== 'yours';
    if (!(await confirmModal({ title: shipped ? `Reset “${it.id}”?` : `Delete “${it.id}”?`, body: shipped ? 'Your changes are removed and it works as it ships.' : 'This command is removed.', confirm: shipped ? 'Reset' : 'Delete', danger: !shipped }))) return;
    call('command_delete', it.id).then(reload);
  };
  return html`<section class="card" style="overflow:hidden" aria-labelledby="h-cmd">
    <div class="card-head"><div><h2 id="h-cmd">Voice commands</h2><p>Hold <${Keys} hotkey=${cmdKey} empty="(no shortcut)" />, say a trigger, and it runs. Triggers match anywhere in what you say, longest first.</p></div>
      <div class="row-flex"><label class="row-flex" style="font-weight:500">On<${Toggle} checked=${enabled} label="Voice commands" onChange=${(v) => saveSetting('voice_commands.enabled', v)} /></label>
        <button type="button" class="btn" onClick=${() => openCommandEditor(null, reload)}><${Icon} name="plus" />New command</button></div></div>
    ${openAppsRow && html`<${SettingRow} s=${openAppsRow} />`}
    ${languageRow && html`<${SettingRow} s=${languageRow} />`}
    <div class="row-flex" style="padding:0 18px 14px"><input class="inp" style="width:260px" dir="auto" aria-label="Try a phrase" placeholder="Try a phrase…" value=${phrase} onInput=${(e) => setPhrase(e.currentTarget.value)} />
      ${test && html`<span class=${'chip ' + (test.matched ? 'ok' : '')}>${test.matched ? `Runs “${test.trigger}”${test.phrase && test.phrase !== test.trigger ? ` (said as “${test.phrase}”)` : ''} (${ACTION[test.action] ? ACTION[test.action].label.toLowerCase() : test.action})` : test.reason || 'No command matches'}</span>`}</div>
    <div class="tbl-wrap"><table class="tbl"><thead><tr><th scope="col">Say</th><th scope="col">Does</th><th scope="col">Details</th><th scope="col">On</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead>
      <tbody>${ACTIONS.map(([k, label]) => {
        const rows = items.filter((it) => it.action === k);
        if (!rows.length) return null;
        return html`<tr class="grp"><td colspan="5">${label}</td></tr>
          ${rows.map((it) => html`<tr class=${it.disabled ? 'off' : ''}>
            <td dir="auto">${it.entry.trigger || html`<span class="mono">${it.entry.match_regex}</span>`} ${ORIGIN[it.origin] && html`<span class="chip sm">${ORIGIN[it.origin]}</span>`}
              ${(it.entry.other_triggers || []).length > 0 && html`<div class="small muted" dir="auto">also: ${it.entry.other_triggers.join(' · ')}</div>`}</td>
            <td><${TypeTag} action=${it.action} />${it.entry.then && html` <span class="small muted">+${it.entry.then.length} steps</span>`}</td>
            <td>${k === 'hotkey' ? html`<${Keys} hotkey=${it.entry.hotkey} />${it.entry.send_to && html` <span class="small muted">to ${it.entry.send_to === 'windows' ? 'Windows' : it.entry.send_to}</span>`}`
              : k === 'agent' ? html`<span class="small" style="color:var(--ink2)">Undo the last AI action</span>`
              : html`<span class=${k === 'run' || k === 'script' ? 'mono small' : 'small'} style="color:var(--ink2)" dir="auto">${String(it.entry[k]).slice(0, 80)}</span>`}</td>
            <td><${Toggle} checked=${!it.disabled} label=${`Enable ${it.id}`} onChange=${(v) => call('command_enable', it.id, v).then(reload)} /></td>
            <td class="end"><button type="button" class="btn ghost sm" onClick=${() => openCommandEditor(it, reload)}>Edit</button>
              ${it.origin !== 'shipped' && html`<button type="button" class="btn ghost sm" onClick=${() => remove(it)}>${it.origin === 'yours' ? 'Delete' : 'Reset'}</button>`}</td></tr>`)}`;
      })}</tbody></table></div>
  </section>`;
}

// ── Wake word ─────────────────────────────────────────────────────────────
// "Hey Koli" for anyone, or your own word: recorded three times, it wakes
// Koli only in your voice. "Add recordings" teaches a saved word more (in
// noise, from further away); Test says whether a try would have woken it.

// What one added recording showed: a new way Whisper wrote it, your voice score.
function addedNote(r) {
  return [r.new_spelling && 'new spelling', r.similarity != null && `voice ${r.similarity}`].filter(Boolean).join(' · ');
}

// After adding recordings: how many, which spellings joined, which didn't and why.
function addedSummary(s) {
  const parts = [`Added ${s.added_recordings} recording${s.added_recordings === 1 ? '' : 's'}`];
  if (s.added_spellings.length) parts.push(`new spellings: ${s.added_spellings.join(', ')}`);
  s.skipped_spellings.forEach((x) => parts.push(`“${x.spelling}” not kept: ${x.why}`));
  return parts.join(' · ');
}

// `more`: add recordings to your saved word instead of recording a new one.
function openWakeRecorder(onSaved, more = false) {
  const Recorder = () => {
    const [ready, setReady] = useState(false);
    const [heard, setHeard] = useState([]);     // per recording: {heard, new_spelling?, similarity?}
    const [busy, setBusy] = useState('');       // 'listening' | 'saving'
    const [error, setError] = useState('');
    const [needed, setNeeded] = useState(more ? 1 : 3);
    const [most, setMost] = useState(3);
    const [spelling, setSpelling] = useState('');   // how you write it, so Whisper expects it
    const tasks = useRunningTasks('meeting');
    const prepare = (typed = '') => call('wake_word_prepare', typed, more);
    // Fresh recordings; waits while the voice model gets ready (downloaded once).
    const start = () => {
      setHeard([]); setError('');
      prepare().then((r) => { setReady(r.ready); setNeeded(r.needed); setMost(r.most); }).catch((e) => setError(e.message));
    };
    useEffect(() => { start(); }, []);
    useEffect(() => {
      if (ready) return undefined;
      const t = setInterval(() => prepare().then((r) => r.ready && setReady(true)).catch(() => {}), 1500);
      return () => clearInterval(t);
    }, [ready]);
    const record = () => {
      setBusy('listening'); setError('');
      // The first recording starts the set with the spelling as typed now.
      (heard.length ? Promise.resolve() : prepare(spelling))
        .then(() => call('wake_word_record'))
        .then((r) => { setHeard((h) => [...h, r]); setNeeded(r.needed); })
        .catch((e) => setError(e.message)).finally(() => setBusy(''));
    };
    const save = () => {
      setBusy('saving');
      call('wake_word_save').then((s) => {
        closeModal();
        if (more) toast(addedSummary(s), s.skipped_spellings.length ? { kind: 'warn', timeout: 9000 } : {});
        else toast(`Your wake word is “${s.word}”`);
        onSaved();
      }).catch((e) => { setError(e.message); setHeard([]); }).finally(() => setBusy(''));
    };
    const done = heard.length >= needed;
    const full = heard.length >= most;
    // A new word shows its fixed slots; added recordings grow one at a time.
    const slots = more ? heard.length + (busy === 'listening' ? 1 : 0) : needed;
    const recordButton = html`<button type="button" class=${'btn' + (more && done ? '' : ' pri')} disabled=${!ready || !!busy || full} onClick=${record}>
      <${Icon} name="mic" />${busy === 'listening' ? 'Listening…' : 'Record'}</button>`;
    return html`<div class="modal" role="dialog" aria-modal="true"><div class="modal-head"><h2>${more ? 'Add recordings of your word' : 'Record your wake word'}</h2></div>
      <div class="modal-body">
        ${more
          ? html`<p>Press Record and say your word, as many times as you like (up to ${most}). Say it the ways that miss today: with the noise around, from further away, quickly. Each one joins your voice on this microphone. When Whisper writes it a new way, that spelling is kept too, if the recording sounds like your others.</p>`
          : html`<p>Press Record and say your word once, in any language. ${needed} times in all, the way you'll say it. After that it wakes Koli only in your voice, on this microphone. Two or three syllables work best (“Hey Avia”).</p>
        <label class="stack" style="gap:6px"><span class="eyebrow">How do you spell it? (optional)</span>
          <input class="inp" dir="auto" value=${spelling} placeholder="Hey Avia" aria-label="How you spell your wake word" disabled=${heard.length > 0}
            onInput=${(e) => setSpelling(e.currentTarget.value)} />
          <span class="small muted">For a made-up word: Whisper writes it the way you type it here instead of a real word that sounds close (“hey yeah”).</span></label>`}
        ${!ready && html`<div class="notice"><span class="grow">Getting the voice model ready…</span></div>${tasks.map((t) => html`<${TaskProgress} task=${t} cancel=${false} />`)}`}
        ${slots > 0 && html`<ol class="stack" style="gap:6px;margin:0;padding-inline-start:20px">
          ${Array.from({ length: slots }, (_, i) => html`<li dir="auto">${heard[i] ? html`<span class="chip ok">Heard “${heard[i].heard}”</span>
              ${addedNote(heard[i]) && html` <span class="small muted">${addedNote(heard[i])}</span>`}`
            : i === heard.length && busy === 'listening' ? html`<span class="chip">Say it now…</span>` : html`<span class="muted">—</span>`}</li>`)}
        </ol>`}
        ${error && html`<div class="notice warn" role="alert"><span class="grow">${error}</span></div>`}
      </div>
      <div class="modal-foot"><button type="button" class="btn" onClick=${closeModal}>Cancel</button>
        ${heard.length > 0 && html`<button type="button" class="btn" disabled=${!!busy} onClick=${start}>Start over</button>`}
        ${more ? html`${recordButton}${done && html`<button type="button" class="btn pri" disabled=${!!busy} onClick=${save}>Save</button>`}`
          : done ? html`<button type="button" class="btn pri" disabled=${!!busy} onClick=${save}>Save</button>` : recordButton}</div></div>`;
  };
  openModal(() => html`<${Recorder} />`);
}

function WakeWord() {
  const enabled = useSetting('wake_word.enabled');
  const commandsOn = useSetting('voice_commands.enabled');
  const phrases = useSetting('wake_word.phrases');
  const schema = app.use((s) => s.schema);
  const [status, setStatus] = useState(null);
  const [testing, setTesting] = useState(false);
  const [test, setTest] = useState(null);
  const reload = () => call('wake_word_status').then(setStatus).catch(() => setStatus(null));
  useEffect(() => { reload(); }, [JSON.stringify(phrases || [])]);
  const runTest = () => {
    setTesting(true); setTest(null);
    call('wake_word_test').then(setTest).catch((e) => setTest({ error: e.message })).finally(() => setTesting(false));
  };
  const reset = async () => {
    if (!(await confirmModal({ title: 'Back to “Hey Koli”?', body: 'Your word and your voice recordings are removed. “Hey Koli” then works for any voice.', confirm: 'Reset' }))) return;
    call('wake_word_reset').then(() => { setTest(null); reload(); }).catch((e) => toast(e.message, { kind: 'err' }));
  };
  const rows = ['wake_word.sensitivity', 'wake_word.voice_match', 'wake_word.command_timeout_seconds', 'wake_word.follow_up_seconds']
    .filter((p) => p !== 'wake_word.voice_match' || (status && status.personal))
    .map((p) => schema && schema.settings.find((x) => x.path === p)).filter(Boolean);
  const testText = test && (test.error || [
    test.woke ? 'Woke Koli' : 'Wouldn’t wake Koli',
    test.heard ? `heard “${test.heard}”` : 'heard nothing',
    test.similarity != null ? `voice ${test.similarity} (needs ${test.needs})` : test.needs != null ? 'voice unknown on this microphone' : '',
    test.sure ? `Whisper ${test.sure}` : '',
  ].filter(Boolean).join(' · '));
  return html`<section class="card" style="overflow:hidden" aria-labelledby="h-wake">
    <div class="card-head"><div><h2 id="h-wake">Wake word</h2><p>Say “Hey Koli, next song”, or “Hey Koli”, a pause, and the command. No shortcut.</p></div>
      <div class="row-flex"><label class="row-flex" style="font-weight:500">On<${Toggle} checked=${enabled} label="Wake word" onChange=${(v) => saveSetting('wake_word.enabled', v)} /></label></div></div>
    <div class="stack" style="padding:0 18px 14px;gap:10px">
      ${enabled && !commandsOn && html`<div class="notice warn"><span class="grow">Voice commands are off, so the wake word has nothing to run. Turn them on below.</span></div>`}
      ${status && html`<div class="row-flex" style="flex-wrap:wrap">
        <span class="chip ok" dir="auto">${status.personal ? `Wakes on “${status.word}” · only your voice` : 'Wakes on “Hey Koli” · any voice'}</span>
        ${status.can_record && status.personal && (status.recorded_on || []).length > 0 && html`<button type="button" class="btn" onClick=${() => openWakeRecorder(reload, true)}><${Icon} name="mic" />Add recordings</button>`}
        ${status.can_record && html`<button type="button" class="btn" onClick=${() => openWakeRecorder(reload)}>${status.personal ? 'Record again' : html`<${Icon} name="mic" />Record your own word`}</button>`}
        <button type="button" class="btn" disabled=${testing} onClick=${runTest}>${testing ? 'Say it now…' : 'Test'}</button>
        ${status.personal && html`<button type="button" class="btn ghost" onClick=${reset}>Back to “Hey Koli”</button>`}
      </div>`}
      ${testText && html`<span class=${'chip ' + (test.woke ? 'ok' : '')} style="align-self:flex-start" dir="auto" role="status">${testText}</span>`}
      ${status && status.personal && !status.recorded_here && html`<span class="small muted">No recording on this microphone (${status.mic}): it is checked against your recordings on ${(status.recorded_on || []).join(', ')}. If it misses you here, add recordings with this microphone.</span>`}
      ${status && status.personal && status.recorded_here && html`<span class="small muted">${status.samples} recording${status.samples === 1 ? '' : 's'} of your voice on this microphone. If it often misses you, add recordings the way it misses.</span>`}
      ${status && status.personal && status.spellings.length > 1 && html`<div class="row-flex" style="flex-wrap:wrap;gap:4px">
        <span class="small muted">Also matches:</span>
        ${status.spellings.slice(1).map((sp) => html`<span class="row-flex" style="gap:0"><span class="chip" dir="auto">${sp}</span>
          <button type="button" class="btn ghost icon" aria-label=${`Remove ${sp}`} title="Remove: if it wakes Koli when you didn't call it"
            onClick=${() => saveSetting('wake_word.phrases', status.spellings.filter((x) => x !== sp)).catch(() => {})}><${Icon} name="x" /></button></span>`)}
      </div>`}
      <span class="small muted">It doesn't listen while you dictate, during a meeting, while Koli is paused or while the PC is locked.</span>
    </div>
    ${rows.map((s) => html`<${SettingRow} s=${s} />`)}
  </section>`;
}

// ── AI actions ────────────────────────────────────────────────────────────
// A request no command matches is done by the AI, with your own wake word or
// the command shortcut. Your approval password guards deleting and big
// changes; Activity lists what was done, with Undo.

// Your approval password, recorded like the wake word: typed once, then said
// three times, so Koli learns how Whisper writes it and how your voice
// sounds saying it, on this microphone.
function openPasswordRecorder(onSaved) {
  const Recorder = () => {
    const [phrase, setPhrase] = useState('');
    const [ready, setReady] = useState(false);
    const [heard, setHeard] = useState([]);
    const [busy, setBusy] = useState('');       // 'listening' | 'saving'
    const [error, setError] = useState('');
    const [needed, setNeeded] = useState(3);
    const tasks = useRunningTasks('meeting');
    // Waits while the voice model gets ready (downloaded once).
    useEffect(() => {
      if (ready) return undefined;
      const check = () => call('agent_password_ready').then((r) => r && setReady(true)).catch((e) => setError(e.message));
      check();
      const t = setInterval(check, 1500);
      return () => clearInterval(t);
    }, [ready]);
    const record = () => {
      setBusy('listening'); setError('');
      // The first recording starts the set with the phrase as typed now.
      (heard.length ? Promise.resolve() : call('agent_password_begin', phrase))
        .then(() => call('agent_password_record'))
        .then((r) => { setHeard((h) => [...h, r.heard]); setNeeded(r.needed); })
        .catch((e) => setError(e.message)).finally(() => setBusy(''));
    };
    const save = () => {
      setBusy('saving');
      call('agent_password_save').then(() => { closeModal(); toast('Password saved. It is checked in your voice on this microphone.'); onSaved(); })
        .catch((e) => setError(e.message)).finally(() => setBusy(''));
    };
    const startOver = () => { setHeard([]); setError(''); };
    const done = heard.length >= needed;
    return html`<div class="modal" role="dialog" aria-modal="true"><div class="modal-head"><h2>Record your approval password</h2></div>
      <div class="modal-body">
        <p>Type a phrase you'll say to approve deleting and other risky actions, then say it ${needed} times the way you'll say it. Koli learns how Whisper writes it and how your voice sounds saying it, on this microphone. Stored encrypted on this computer.</p>
        <label class="stack" style="gap:6px"><span class="eyebrow">Your password</span>
          <input class="inp" dir="auto" value=${phrase} placeholder="Koli approve blue" aria-label="Your approval password" disabled=${heard.length > 0}
            onInput=${(e) => setPhrase(e.currentTarget.value)} /></label>
        ${!ready && html`<div class="notice"><span class="grow">Getting the voice model ready…</span></div>${tasks.map((t) => html`<${TaskProgress} task=${t} cancel=${false} />`)}`}
        <ol class="stack" style="gap:6px;margin:0;padding-inline-start:20px">
          ${Array.from({ length: needed }, (_, i) => html`<li dir="auto">${heard[i] ? html`<span class="chip ok">Heard “${heard[i]}”</span>`
            : i === heard.length && busy === 'listening' ? html`<span class="chip">Say it now…</span>` : html`<span class="muted">—</span>`}</li>`)}
        </ol>
        ${error && html`<div class="notice warn" role="alert"><span class="grow">${error}</span></div>`}
      </div>
      <div class="modal-foot"><button type="button" class="btn" onClick=${closeModal}>Cancel</button>
        ${heard.length > 0 && html`<button type="button" class="btn" disabled=${!!busy} onClick=${startOver}>Start over</button>`}
        ${done ? html`<button type="button" class="btn pri" disabled=${!!busy} onClick=${save}>Save</button>`
          : html`<button type="button" class="btn pri" disabled=${!ready || !!busy || phrase.trim().length < 6} onClick=${record}><${Icon} name="mic" />${busy === 'listening' ? 'Listening…' : 'Record'}</button>`}</div></div>`;
  };
  openModal(() => html`<${Recorder} />`);
}

function AiActions() {
  const enabled = useSetting('ai.commands.enabled');
  const useApps = useSetting('ai.commands.desktop');
  const screens = useSetting('ai.commands.screenshots');
  const [desktop, setDesktop] = useState(null);
  const own = useSetting('ai.commands.model');
  const fallback = useSetting('ai.model');
  const model = own || fallback;
  const catalog = useAiCatalog();
  const kind = (catalog.find((p) => p.id === splitModel(model)[0]) || {}).kind;
  const [pw, setPw] = useState(null);
  const [history, setHistory] = useState([]);
  const [testing, setTesting] = useState(false);
  const reloadPw = () => call('agent_password_status').then(setPw).catch(() => setPw(null));
  const reloadHistory = () => call('agent_history', 20).then(setHistory).catch(() => setHistory([]));
  useEffect(() => { reloadPw(); reloadHistory(); call('agent_desktop_status').then(setDesktop).catch(() => setDesktop(null)); }, []);
  const setPassword = () => openPasswordRecorder(reloadPw);
  const test = () => {
    setTesting(true);
    call('agent_password_test').then((r) => toast(r.ok ? 'That would approve' : `Wouldn't approve: ${r.why}`, { kind: r.ok ? 'info' : 'err' }))
      .catch((e) => toast(e.message, { kind: 'err' })).finally(() => setTesting(false));
  };
  const remove = async () => {
    if (!(await confirmModal({ title: 'Remove the password?', body: 'Actions that need approval won’t run until you set one again.', confirm: 'Remove', danger: true }))) return;
    call('agent_password_clear').then(reloadPw);
  };
  const undo = (id) => call('agent_undo', id).then(() => { toast('Undone'); reloadHistory(); }).catch((e) => toast(e.message, { kind: 'err' }));
  const when = (t) => new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  // "Couldn't do" rows are what the AI doesn't know how to do yet: the reason is its own words.
  const OUTCOME = { not_understood: 'couldn’t do', failed: 'failed', partial: 'partly done' };
  return html`<section class="card" style="overflow:hidden" aria-labelledby="h-ai-act">
    <div class="card-head"><div><h2 id="h-ai-act">AI actions</h2><p>Say what you want when no command matches: “move today’s photos to Pictures”, “turn the volume up 20%”, “what’s my battery”. The AI writes the command itself; risky ones wait for your password. Only with your own wake word or the command shortcut.</p></div>
      <div class="row-flex"><label class="row-flex" style="font-weight:500">On<${Toggle} checked=${enabled} label="AI actions" onChange=${(v) => saveSetting('ai.commands.enabled', v)} /></label>
        ${model ? html`<span class="chip"><span class="mono">${model}</span></span><${KindBadge} kind=${kind} />` : html`<span class="chip rec"><span class="dot"></span>No AI model chosen</span>`}
        <a class="btn" href="#/settings/ai">AI settings</a></div></div>
    <div class="srow"><div class="slabel"><b>Approval password</b>
      <small>${!pw ? '…' : !pw.set ? 'Not set: deleting and big changes can’t run until you set one.'
        : pw.recorded ? 'Set and recorded: checked in your voice saying it, on this microphone.'
        : pw.voice ? 'Set, not recorded on this microphone: checked against your wake word’s voice. Record it for a surer match.'
        : 'Set. Your voice isn’t recorded on this microphone, so the bubble asks for a click instead. Record it to use your voice.'}</small></div>
      <div class="sctl"><button type="button" class="btn" onClick=${setPassword}><${Icon} name="mic" />${!pw || !pw.set ? 'Set' : pw.recorded ? 'Record again' : 'Record'}</button>
        ${pw && pw.set && pw.voice && html`<button type="button" class="btn" disabled=${testing} onClick=${test}>${testing ? 'Say it now…' : 'Test'}</button>`}
        ${pw && pw.set && html`<button type="button" class="btn ghost" onClick=${remove}>Remove</button>`}</div></div>
    <div class="srow"><div class="slabel"><b>Use other apps</b>
      <small>${!desktop ? 'Press buttons, fill fields and switch settings in your open apps: “pause Spotify”, “write this in Notepad”. No mouse moves.'
        : desktop.installed ? 'Press buttons, fill fields and switch settings in your open apps: “pause Spotify”, “write this in Notepad”. No mouse moves. Sending, paying, deleting and closing an app wait for your password.'
        : html`Needs agent-desktop. Install it once in a terminal: <span class="mono">${desktop.install}</span>`}</small></div>
      <div class="sctl"><${Toggle} checked=${useApps !== false} label="Use other apps" onChange=${(v) => saveSetting('ai.commands.desktop', v)} /></div></div>
    ${useApps !== false && html`<div class="srow"><div class="slabel"><b>Show the AI the app’s screen</b>
      <small>A picture of the app you named goes to your AI model each step, so it sees what you see. It may show song names, chats or documents. Off: button names only.</small></div>
      <div class="sctl"><${Toggle} checked=${screens !== false} label="Show the AI the app’s screen" onChange=${(v) => saveSetting('ai.commands.screenshots', v)} /></div></div>`}
    <div class="subhead"><div class="eyebrow">Activity</div></div>
    ${history.length === 0 ? html`<div class="empty">Nothing yet. Say your wake word and a request.</div>`
      : html`<div class="tbl-wrap"><table class="tbl"><thead><tr><th scope="col">When</th><th scope="col">You said</th><th scope="col">Did</th><th scope="col"><span class="sr-only">Undo</span></th></tr></thead>
        <tbody>${history.map((r) => html`<tr class=${r.undone ? 'off' : ''}>
          <td class="small muted" style="white-space:nowrap">${when(r.at)}</td>
          <td dir="auto">${r.sentence}${r.saved_command && html` <span class="chip sm">saved command</span>`}</td>
          <td class="small" dir="auto">${(r.lines || []).join(' · ') || r.summary}${r.outcome !== 'done' && r.outcome !== 'answered' && html` <span class="chip sm warn">${OUTCOME[r.outcome] || r.outcome}</span>`}${r.undone && html` <span class="chip sm">undone</span>`}</td>
          <td class="end">${r.undoable && !r.undone && html`<button type="button" class="btn ghost sm" onClick=${() => undo(r.id)}>Undo</button>`}</td></tr>`)}
        </tbody></table></div>`}
  </section>`;
}

function openTransformEditor(item, reload) {
  const e = item ? { ...item.entry } : { name: '', description: '', prompt: '', hotkey: '' };
  openModal(() => html`<div class="modal wide"><div class="modal-head"><h2>${item ? `Edit “${item.id}”` : 'New transform'}</h2></div>
    <div class="modal-body">
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px">
        <label class="stack" style="gap:6px"><span class="eyebrow">Name</span><input class="inp" value=${e.name} onInput=${(ev) => { e.name = ev.currentTarget.value; }} /></label>
        <label class="stack" style="gap:6px"><span class="eyebrow">What it does</span><input class="inp" value=${e.description || ''} onInput=${(ev) => { e.description = ev.currentTarget.value; }} /></label>
        <label class="stack" style="gap:6px"><span class="eyebrow">Model override</span><input class="inp mono" placeholder="provider/model, e.g. lmstudio/qwen3-8b" value=${e.model || ''} onInput=${(ev) => { e.model = ev.currentTarget.value; }} /></label>
        <label class="stack" style="gap:6px"><span class="eyebrow">Timeout (seconds)</span><input class="inp mono" placeholder="the Rewrite limit" value=${e.timeout ?? ''} onInput=${(ev) => { e.timeout = ev.currentTarget.value; }} /></label>
      </div>
      <label class="stack" style="gap:6px"><span class="eyebrow">Instruction</span><textarea class="inp" rows="4" value=${e.prompt} onInput=${(ev) => { e.prompt = ev.currentTarget.value; }}></textarea></label>
    </div>
    <div class="modal-foot"><button type="button" class="btn" onClick=${closeModal}>Cancel</button>
      <button type="button" class="btn pri" onClick=${() => call('transform_save', e, item ? item.id : null).then(() => { closeModal(); toast('Transform saved'); reload(); }).catch((err) => toast(err.message, { kind: 'err' }))}>Save</button></div></div>`);
}

function Transforms() {
  const [items, setItems] = useState([]);
  const rewriteModel = useSetting('ai.rewrite.model');
  const defaultModel = useSetting('ai.model');
  const model = rewriteModel || defaultModel;
  const catalog = useAiCatalog();
  const kind = (catalog.find((p) => p.id === splitModel(model)[0]) || {}).kind;
  const reload = () => call('transforms_list').then(setItems).catch((e) => toast(e.message, { kind: 'err' }));
  useEffect(() => { reload(); }, []);
  const setKey = (it, key) => call('transform_save', { ...it.entry, hotkey: key || '' }, it.id).then(() => { toast('Shortcut saved'); reload(); }).catch((e) => toast(e.message, { kind: 'err' }));
  return html`<section class="card" style="overflow:hidden" aria-labelledby="h-tr">
    <div class="card-head"><div><h2 id="h-tr">Transforms</h2><p>Select text anywhere, press a shortcut, and the AI rewrites it in place.</p></div>
      <div class="row-flex">${model ? html`<span class="chip"><span class="mono">${model}</span></span><${KindBadge} kind=${kind} />`
        : html`<span class="chip rec"><span class="dot"></span>No AI model chosen</span>`}
        <a class="btn" href="#/settings/ai">AI settings</a>
        <button type="button" class="btn" onClick=${() => openTransformEditor(null, reload)}><${Icon} name="plus" />New transform</button></div></div>
    <div class="tbl-wrap"><table class="tbl"><thead><tr><th scope="col">Name</th><th scope="col">What it does</th><th scope="col">Shortcut</th><th scope="col">Model</th><th scope="col">On</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead>
      <tbody>${items.map((it) => html`<tr class=${it.disabled ? 'off' : ''}>
        <td><b style="font-weight:500">${it.entry.name}</b> ${ORIGIN[it.origin] && html`<span class="chip sm">${ORIGIN[it.origin]}</span>`}</td>
        <td style="color:var(--ink2)">${it.entry.description || ''}</td>
        <td><${HotkeyCapture} value=${it.entry.hotkey} label=${`${it.entry.name} shortcut`} nullable=${true} onCommit=${(v) => setKey(it, v)} /></td>
        <td class="muted">${it.entry.model || 'default'}</td>
        <td><${Toggle} checked=${!it.disabled} label=${`Enable ${it.entry.name}`} onChange=${(v) => call('transform_enable', it.id, v).then(reload)} /></td>
        <td class="end"><button type="button" class="btn ghost sm" onClick=${() => call('transform_apply', it.id).then((ok) => toast(ok ? 'Applied to your selection' : 'Select some text in another app first')).catch((e) => toast(e.message, { kind: 'err' }))}>Run</button>
          <button type="button" class="btn ghost sm" onClick=${() => openTransformEditor(it, reload)}>Edit</button>
          ${it.origin !== 'shipped' && html`<button type="button" class="btn ghost sm" onClick=${() => call('transform_delete', it.id).then(reload)}>${it.origin === 'yours' ? 'Delete' : 'Reset'}</button>`}</td></tr>`)}
      </tbody></table></div>
  </section>`;
}

export function CommandsScreen() {
  return html`<div class="page">
    <div><h1 class="page-title">Commands & AI</h1><p class="page-sub">Shipped commands update with the app; yours are kept.</p></div>
    <${WakeWord} /><${AiActions} /><${VoiceCommands} /><${Transforms} />
  </div>`;
}
