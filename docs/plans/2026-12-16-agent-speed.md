# Koli's Agent, Near Real Time: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A request Koli knows runs in about 1 s, a new request made of known pieces in 3–5 s with one AI call, and only a really unknown job inside an app goes through the look-and-step loop, at about half of today's cost per round.

**Architecture:** `AgentRunner._handle` becomes a router over three speeds: Reflex (a known script, or a small local model turning the sentence into a script), One plan (the writer, given a live list of windows and the apps' skills, writes one script that runs as a batch and is checked once), Explore (today's `AppSteps` loop, cheaper). Reflex and One plan both end in `_run_script`, so every existing check (sandbox, policy, password, Undo, history) is shared.

**Tech Stack:** Python 3.13, `unittest`, agent-desktop 2.5 CLI, ctypes/comtypes (Windows), Koli's `llm.complete`, Preact + htm for the one UI label.

**Spec:** `docs/design/agent-speed.md` (approved 2026-12-16). Read it with this plan. Existing behaviour: `docs/design/voice-agent.md`.

## Global Constraints

- Work only in `S:\Koli-agent-fast` on `feat/agent-fast`. Never edit, switch or restart anything in `S:\Koli`.
- Run tests from the worktree root with the main folder's interpreter:
  `$env:PYTHONUTF8=1; S:\Koli\.venv\Scripts\python.exe -m unittest tests.test_agent tests.test_agent_tools tests.test_agent_chat` (full suite: `-m unittest discover -s tests`). Baseline before Task 1: all pass.
- No input (keys, mouse points) is sent unless the target window is confirmed in front. A step that presses or fills a control by its name keeps working in a background window.
- The spoken-password gate changes only in the three ways the owner approved (spec, "Decided by the owner", items 1–3). Nothing else that asks today stops asking.
- A fast path never acts on a guess: no window, or two windows that fit equally well, hands the request to the next speed.
- Tests never call a real model, agent-desktop, or Windows: use `FakeBackend`, `FakeDesktop`, `FakeResult` in `tests/test_agent.py` and inject callables.
- Do not call Koli's Codex model from a second process (its token rotates; it can log Koli out). Live checks with a model use `ollama/gemma4:e4b` and feature `'test'`.
- Live checks that move the real mouse or keyboard run only against a test window you opened, and only after telling the owner.
- Project rules: every module starts with a 2–4 line header comment; non-trivial functions get a one-line comment of intent; explicit names; no backward compatibility (old formats are simply replaced).
- New platform functions get a mirror in `platform/macos/window_focus.py` that returns the empty value.
- Commit after each task: `git -C S:\Koli-agent-fast add <files>` (never `add .`), message ending with
  `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.
- After every edit add the file to task `agent-fast` in `<git-common-dir>/info/claude-tasks.json`. `tests/test_agent_tools.py` and `src/koli/agent/*` are free now (task `agent-controls` is merged); re-read the registry before each task.

## Deviations from the spec (decided while planning; each is in a task)

- **The picture stays in every look.** It is taken beside the control read (1.6 s inside a 4–6 s read), so dropping it saves no time. Task 3 updates the spec.
- **No background thread for the live picture.** Listing every window takes a few milliseconds, so `World` reads on demand and at the wake word. Task 6 updates the spec.
- **The reviewer cannot run beside the rehearsal:** it rates the operations the rehearsal produces. Dropped; the approved rules in Task 9 remove the call instead.
- **No `agent.engine` setting yet.** A setting with one value shows nothing. `AgentRunner.handle(sentence)` is already the one interface; project B adds the setting with its second value.
- **Streamed execution is not in this plan** (the spec lists it as droppable).
- **No first look at the wake word.** In the log the wake word came 10 s before the sentence, and the writer now runs before Explore, so a look taken then is stale when it is needed. Part 4 keeps the window list and the local model ready instead; a look taken beside the writer can be judged later from the stopwatch's numbers.
- **A planned control is still looked up in the rehearsal when its app is open.** Looking it up only when it runs would let the AI's own word for a control ("Place") pass the danger check and then press "Place order". Only a control that an earlier step makes appear stays unseen, and it is checked again by its real name before it is pressed (Task 8).
- **Two files the spec did not list:** `agent/stopwatch.py` and `agent/known.py` (the owner's rule is to be asked before files are added; they are named in the hand-over).

## Review Focus

1. Two windows that fit a name equally (two Chrome windows titled "Dave's Studio"): nothing is brought up or typed; the request goes on to the next speed or the writer asks. (Task 7)
2. Windows refuses to bring the window to the front, or the user clicks elsewhere between the write and the send: the text is not typed, Enter is not pressed, and she says so. (Tasks 2, 7)
3. Text to send that is not the user's own words (the AI translated or composed it): the send asks as today. Hebrew with attached prefixes and punctuation still counts as his words. (Task 7)
4. A remembered script whose operations differ now (another window answers to the name, a system command prints differently): it is reviewed again, not run on the old rating. (Task 9)
5. The local reflex model is off, slow or answers nonsense: within 2 s the request is with One plan, and nothing ran. (Task 11)

## File map

| File | Responsibility |
|---|---|
| `src/koli/agent/stopwatch.py` (new) | Time per stage of one request, one log line |
| `src/koli/agent/world.py` (new) | The live list of windows, in front, desktops; finding a window by spoken name |
| `src/koli/agent/known.py` (new) | Scripts that worked, by request, with their ratings ("rated once") |
| `src/koli/agent/reflex.py` (new) | Sentence → script through the small local model |
| `src/koli/agent/skills.py` + `skills/*.md` (new) | Per-app instruction files and which ones a request gets |
| `agent/runner.py` | The router |
| `agent/planner.py` | Prompts: writer gets windows and skills; loop gets the new step and rule |
| `agent/actions.py` | `window`, `desktop`, `write`, `send`; a control a step makes appear stays unseen |
| `agent/policy.py` | `harmless`, `fingerprint`, own-words send |
| `agent/desktop.py`, `agent/app_steps.py` | Explore: right window, confirmed focus, cheaper looks, chained steps, the gated open-address step |
| `agent/app_memory.py` | Recipes with slots |
| `platform/{windows,macos}/window_focus.py` | Window list with desktops, desktop number, switch |

---

## Part 1: Fixes and the stopwatch (merge when green)

### Task 1: Stopwatch

**Files:** Create `src/koli/agent/stopwatch.py`; modify `agent/runner.py`, `agent/app_steps.py`, `ui/web/agent.html` (or its script: find where an `agent` event's text is drawn); test `tests/test_agent.py`.

**Interfaces — Produces:**
- `class Stopwatch(clock=time.monotonic)`; `stage(name)` context manager adding to that stage (`'route' | 'ai' | 'look' | 'act' | 'check'`); `add(name, seconds)`; `line(speed: str) -> str`.
- `AgentRunner.watch` (a new `Stopwatch` per `handle`), `AgentRunner.speed` (`'reflex' | 'plan' | 'explore'`, set by whichever finished).
- `AppSteps(..., watch: Stopwatch = None)`.
- Every final `_say` payload carries `speed`.

- [ ] **Step 1: Failing test** in `RunnerTests`:

```python
def test_stopwatch_line(self):
    from koli.agent.stopwatch import Stopwatch
    ticks = iter([0.0, 0.0, 3.4, 3.4, 4.9, 5.0])
    watch = Stopwatch(clock=lambda: next(ticks))
    with watch.stage('ai'):
        pass
    with watch.stage('act'):
        pass
    self.assertEqual(watch.line('plan'), 'AI action timing: plan · ai 3.4s · act 1.5s · total 5.0s')
```
Stages with 0 s are left out of the line; `total` is from creation to `line()`.

- [ ] **Step 2:** Run it; expect `ModuleNotFoundError`.
- [ ] **Step 3:** Implement `Stopwatch`. In `runner.handle` create it, wrap every `complete` call in `stage('ai')`, `actions.replay` in `stage('act')`; in `AppSteps.run` wrap `desktop.see` in `stage('look')`, the model call in `stage('ai')`, `_round` in `stage('act')`. Log `watch.line(self.speed)` at INFO in `handle`'s `finally`.
- [ ] **Step 4:** Test that a writer-only run (existing fake model in `RunnerTests`) publishes a final payload with `speed == 'plan'`.
- [ ] **Step 5:** In the agent chat, show the speed after the answer as a small muted label ("reflex", "one plan", "explored"). Check for an existing muted-label CSS class before adding one.
- [ ] **Step 6:** Run the three agent test modules; commit `feat(agent): time every stage of a request`.

### Task 2: Keys only into a confirmed window

**Files:** Modify `agent/desktop.py` (`perform`, the `press` branch near line 816; reuse `_point_window_ready`); test `tests/test_agent_tools.py`.

**Interfaces — Produces:**
- `desktop.perform(op, call, sleep=time.sleep, headed=False, bring_front: Callable[[int], bool] = None)`. Every caller in `actions.py` and `app_steps.py` passes `backend.bring_front`.
- `Backend.bring_front(hwnd: int) -> bool`: `window_focus.show_window(hwnd)` (Task 5 moves it out of `open_window`; for this task call `window_focus._bring_to_front` between `_begin_move()`/`_end_move()`), False when Windows refuses. This is the road "app Soul" already uses; it claims the last input first, which a background process needs. `FakeBackend.bring_front` returns what the test sets.
- `desktop._window_in_front(op, call, bring_front) -> Optional[str]`: `None` when the op's window is in front, else the sentence to report. The handle is the number in the window id (`w-<hwnd>`); with only an app name, the id comes from `_main_window`. Without `bring_front` (tests, macOS) it falls back to agent-desktop's `focus-window` and its answer. `_point_window_ready` uses it for its focus part.

- [ ] **Step 1: Failing tests** in `TestEveryControl`:

```python
def test_key_not_pressed_when_focus_refused(self):
    calls = []
    def call(args):
        calls.append(args)
        return {'ok': True}
    status, detail = desktop.perform({'op': 'ui', 'action': 'press', 'app': 'chrome', 'window': 'w-1', 'keys': 'ctrl+t'},
                                     call, headed=True, bring_front=lambda hwnd: False)
    self.assertEqual(status, 'skipped')
    self.assertIn("didn't let Koli", detail)
    self.assertFalse([a for a in calls if a[0] == 'press'])

def test_key_to_current_focus_still_pressed(self):
    # No app and no window named: the keys go where the user is, as before.
    calls = []
    status, _ = desktop.perform({'op': 'ui', 'action': 'press', 'app': '', 'keys': 'return'},
                                lambda args: calls.append(args) or {'ok': True}, headed=True)
    self.assertEqual(status, 'done')
    self.assertEqual([a[0] for a in calls], ['press'])
```
- [ ] **Step 2:** Run; first test fails (`press` is called).
- [ ] **Step 3:** Implement. Message: `Windows didn't let Koli bring {app} to the front: no key was pressed`.
- [ ] **Step 4: Live check (owner told first):** open a Notepad window of your own, put another window over it, and from a background process call `bring_front` on it, then agent-desktop's `focus-window` on it. Record which of the two Windows allows. If Koli's own is also refused from a script, stop and report: every key press in Explore depends on it.
- [ ] **Step 5:** Run agent test modules; commit `fix(agent): no key press unless its window is in front`.

### Task 3: Explore works in the window you see, and looks cost less

**Files:** Modify `agent/desktop.py` (`_main_window`, `see`, `_surfaces`), `agent/app_steps.py` (`run`), `platform/windows/window_focus.py`, `platform/macos/window_focus.py`, `docs/design/agent-speed.md`; tests in `tests/test_agent_tools.py`.

**Facts (checked 2026-12-16):** agent-desktop's window id is `w-<hwnd>` with Windows' own handle in decimal. `window_focus._app_windows(every_desktop=True)` lists `(hwnd, exe, title)` most recently used first. A Chrome window hidden behind others reports its address bar with zero size.

**Interfaces — Produces:**
- `window_focus.window_order(exe: str) -> List[int]`: that app's window handles, the current desktop's first, each group most recently used first (`[]` on macOS).
- `desktop._main_window(call, app, order: Callable[[str], List[int]] = None) -> Optional[str]`: the focused window, else the first id in `order(app)` that `list-windows` also lists and is not minimized, else today's choice.
- `desktop.see(call, app, words=(), picture=True, window=None, surfaces=True, order=None) -> dict` (same keys as today).
- `Backend.window_order(exe)` (delegates to the platform; `FakeBackend` returns `[]`).

- [ ] **Step 1: Failing tests:**
  - `_main_window` with windows `w-1` (not focused), `w-2` (not focused) and `order` giving `[2, 1]` returns `'w-2'`; with one focused it returns that one whatever the order.
  - `see(..., surfaces=False)` makes no `list-surfaces` call.
  - With `surfaces=True`, `list-surfaces` is called from a second thread while `snapshot` runs: the fake `call` records `threading.get_ident()` per command; assert the two idents differ.
  - `AppSteps.run`: round 1 calls `backend.bring_front(<picked handle>)` before the first `snapshot`; when it fails the run ends `FAILED` with "Windows didn't let Koli bring chrome to the front" and no model call was made.
  - `AppSteps.run`: round 2 asks for surfaces only when round 1's last step was one of `MENU_OPENERS`.
- [ ] **Step 2:** Run; all fail.
- [ ] **Step 3:** Implement. `MENU_OPENERS = {'click', 'right_click', 'press', 'mouse_click', 'expand', 'select'}` in `app_steps.py`; round 1 always asks. The surfaces thread is started with the painter thread and joined with `RUN_SECONDS`.
- [ ] **Step 4:** In the spec, replace the sentence about taking the picture only sometimes with the deviation above.
- [ ] **Step 5:** Run agent test modules; commit `fix(agent): explore in the window you see; menus read beside the controls`.

### Task 4: "Open this address" and chained steps in the loop

**Files:** Modify `agent/planner.py` (`STEP_RULES`, `STEP_ACTIONS`, `NO_CONTROL_ACTIONS`, `_step_fields`), `agent/app_steps.py` (`_op`, `_do`, `_round`, `NOT_REMEMBERED`), `agent/actions.py` (`ui_line`, `PAST`); tests in `tests/test_agent_tools.py`.

**Interfaces — Produces:**
- Step `{"action": "open_address", "text": "https://…"}` → internal action `open_url`, op `{'op': 'ui', 'action': 'open_url', 'app', 'url', 'name': <host only>, 'live': True}`. Only `http://` or `https://`; anything else is dropped in `parse_step`. Done with `backend.open_path(url)`, never through agent-desktop. After it the loop forgets its pinned window (`window = None`) and waits 1.5 s. In `NOT_REMEMBERED`.
- **Only a site the person named.** The loop's model reads the page every round, so a page could ask it to open an address that carries what it sees. `app_steps.site_named(url: str, sentence: str) -> bool`: the host's own name (the label before the public suffix: `sketch` of `sketch.io`, `google` of `docs.google.com`) is a whole word of the sentence after `normalize_spoken`. When False nothing opens and the trail says `open address only for a site the request names: nothing was opened` (the same shape as the private reads' gate, `ASKED_FOR`). The op's `name` is the host alone, so words in a path (`/order`, `/share`) do not reach the danger list.
- `CHAINABLE = NO_CONTROL_ACTIONS - POINT_STEPS - {'close_app'}`: after a `LOOK_AGAIN` step the round goes on while the next steps are in `CHAINABLE`; the first step on a control number or a point ends the round as today.

- [ ] **Step 1: Failing tests:**
  - `parse_step` keeps `open_address` with `https://sketch.io/sketchpad/` and drops one with `file:///C:/x` and one with `javascript:alert(1)`.
  - A round `[click 3, wait text "Saved", press "ctrl+w"]` runs all three with one look; `[click 3, click 5]` runs one and the trail says the rest waits for a new look.
  - Sentence "open sketch in chrome": `open_address` with `https://sketch.io/sketchpad/` calls `backend.open_path` once and makes no agent-desktop call; the next round's `see` gets `window=None`.
  - Same sentence, `open_address` with `https://evil.example/?q=secret`: `open_path` is not called and the trail holds the refusal.
  - `site_named('https://docs.google.com/x', 'open google docs')` is True; `site_named('https://sketch.io.evil.com/', 'open sketch')` is False.
- [ ] **Step 2:** Run; fail.
- [ ] **Step 3:** Implement; add two lines to `STEP_RULES`: a web address is opened with `open_address`, never by typing in the address bar; steps that need no control number may follow a click in the same round, with a `wait` for a text between them when the screen must change first.
- [ ] **Step 4:** Run agent test modules, then the full suite; commit `feat(agent): open an address and chain steps in one round`.
- [ ] **Step 5: Live check (owner told first):** with `scratchpad` test page in its own Chrome window and the local model, run the loop on "open example.com": one round, no key presses. Report the timing line.
- [ ] **Step 6:** Update `CHANGELOG.md` (Fixed: keys into the wrong window; Added: open address, timing) and `docs/design/voice-agent.md` (Other apps section). Commit, merge `feat/agent-fast` into `master` in `S:\Koli` only if `S:\Koli` has no uncommitted tracked changes, push `master`, keep the task `in_progress` (work continues on the branch). Ask the owner before restarting Koli.

---

## Part 2: The live picture and One plan

### Task 5: Windows with their desktops

**Files:** Modify `platform/windows/window_focus.py`, `platform/macos/window_focus.py`; test `tests/test_window_focus.py` if it exists (else add the tests to `tests/test_agent_tools.py`), with `_app_windows`, the desktop manager and the registry read patched.

**Interfaces — Produces:**
- `windows() -> List[dict]`: `{'hwnd': int, 'exe': 'chrome.exe', 'title': str, 'desktop': int | None, 'minimized': bool, 'front': bool}`, most recently used first, every desktop, Koli's own windows left out. `desktop` is 1-based, `None` when Windows can't say.
- `desktops() -> tuple`: `(current: int, count: int)`, `(1, 1)` when unknown.
- `switch_desktop(number: int) -> bool`: Ctrl+Win+Left/Right the needed times, then True when `desktops()[0] == number`.
- `show_window(hwnd: int) -> None`: restores if minimized, brings to front, raises `LookupError` with the user's sentence when Windows refuses (the body of `open_window` after its lookup; `open_window` calls it).
- macOS: `[]`, `(1, 1)`, `False`, `raise LookupError`.

**Approach:** the desktop of a window is `IVirtualDesktopManager.GetWindowDesktopId` (add the method to the existing interface definition; vtable order is `IsWindowOnCurrentVirtualDesktop`, `GetWindowDesktopId`, `MoveWindowToDesktop`). The order of desktops is the registry value `HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops\VirtualDesktopIDs` (16 bytes per desktop), the current one `CurrentVirtualDesktop` in the same key.

- [ ] **Step 1: Failing tests:** with three fake windows on GUIDs B, A, B and a registry order A, B: `windows()` gives desktops `2, 1, 2`; a window whose GUID is unknown gives `None`; `desktops()` gives `(2, 2)` when current is B; `switch_desktop(1)` presses Ctrl+Win+Left once (patched key sender) and returns what the re-read says.
- [ ] **Step 2:** Run; fail. **Step 3:** Implement. **Step 4:** Run; pass.
- [ ] **Step 5: Live check, read only:** print `windows()` and `desktops()` on the owner's PC and compare three windows with what agent-desktop's `list-windows` shows. No switching.
- [ ] **Step 6:** Commit `feat(platform): windows with their desktop, desktop number, switch`.

### Task 6: `World`, the live picture

**Files:** Create `src/koli/agent/world.py`; modify `agent/actions.py` (`Backend`), `docs/design/agent-speed.md` (the no-thread deviation); test `tests/test_agent_tools.py` (new `class TestWorld`).

**Interfaces — Consumes:** Task 5's `windows()`, `desktops()`; `input_watch.probe_focused()`.

**Produces:**
- `class World(list_windows, list_desktops, probe=lambda: {}, clock=time.monotonic)`.
- `refresh() -> None`; `snapshot() -> dict` `{'windows': [...], 'desktop': int, 'desktops': int, 'text_field': bool, 'at': float}`; a snapshot older than `STALE_S = 2.0` is refreshed first.
- `lines(limit: int = 40) -> List[str]`, one per window: `chrome · “Sketchpad - Draw, Create, Share!” · desktop 2 · in front`; `· minimized` when so; the desktop part left out when there is one desktop.
- `find(name: str) -> List[dict]`: the windows that answer to `name`, each with its `score`, best first. Score: 4 when the name equals the program's name (`soul` for `soul.exe`), 3 when it equals the main name or the app name in the title (`window_focus._names_of` rules), 2 when every word of the name starts a word of the title, 0 otherwise (not returned). Among equal scores, most recently used first.
- `pick(name: str) -> tuple`: `(window, '')` only when one window alone has the best score. No window: `(None, 'no window is called “x”')`. Two or more share the best score: `(None, '3 windows are called “x”: “title a”, “title b”, “title c”')` (at most three titles), so the writer can use more of a title's words or ask. It never chooses among equals: text may be written and sent into what it returns.
- `Backend.world` (a `World` built from the platform; `FakeBackend.world` built from a list the test sets).

- [ ] **Step 1: Failing tests:**
  - With `soul.exe` titled "Soul" and a Chrome window titled "Soul - Via · Inbox": `pick('soul')` returns the `soul.exe` window (score 4 against 3).
  - With three Chrome windows "Dave's Studio - 🔴 2 things wait for you", "Dave's Studio - (2) Step review · Dave's Studio", "Dave's Studio - (2) slideshow from for organizations": `pick("dave's studio")` returns `(None, reason)` and the reason holds "3 windows" and the three titles; `pick("dave's studio step review")` returns the second.
  - `pick('nothing')` returns `(None, 'no window is called “nothing”')`.
  - `find('sketchpad draw')` returns the window titled "Sketchpad - Draw, Create, Share!" with score 2.
  - `lines()` formats as above.
  - A second `snapshot()` within 2 s does not call `list_windows` again; one after 2.1 s does.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Commit `feat(agent): the live list of windows`.

### Task 7: Script actions `window`, `desktop`, `write`, `send`

**Files:** Modify `agent/actions.py` (`Recorder.__init__`, `functions`, new methods, `describe`/`PAST`, `replay`), `agent/policy.py`, `agent/runner.py` (pass the sentence to `Recorder`); tests in `tests/test_agent.py` (`RehearsalTests`, `PolicyTests`, `ReplayTests`).

**Interfaces — Consumes:** `Backend.world.pick`, `window_focus.show_window`, `switch_desktop` (through `Backend.bring_front(hwnd)` from Task 2, new `Backend.switch_desktop(n)` and `Backend.press_enter() -> bool`; the window in front is today's `Backend.foreground()`).

**Produces (Recorder, all in `functions()`):**
- `Recorder(..., sentence: str = '')`.
- `window(name) -> None`: op `{'op': 'window', 'name', 'hwnd', 'title', 'exe'}`. `pick` giving no window raises `ActionError(reason)`. Remembers the handle as the script's target window.
- `desktop(which) -> None`: `which` is a number, `'next'` or `'previous'`; op `{'op': 'desktop', 'number'}`; out of range raises `ActionError`.
- `write(text) -> None`: today's `paste` op with `window` = the target set by `window()` (else your window, as `paste`), plus `own_words: bool`.
- `send() -> None`: op `{'op': 'send', 'window', 'own_words': bool}`; `own_words` is True only when the op right before it is a `paste` into the same window with `own_words` True.
- `policy.own_words(text: str, sentence: str) -> bool`: the words of `text` are one unbroken run of the sentence's words, after `utils.normalize_spoken` on both (punctuation and case gone). Not a looser match: from "tell it don't push to main" the text "push to main" must fail, since dropping a word can turn the meaning around. At least 1 word; an empty text is False.
- `policy.level`: a `send` op with `own_words` False adds the reason `sends text you didn't say yourself`; with True, nothing. `window`, `desktop` ops add nothing.
- Replay: `window` → `show_window`, failed with the `LookupError` text; `desktop` → `switch_desktop`. `paste` keeps today's check unchanged (`backend.foreground()`'s `hwnd or pid` against `op['window']`, then the password-field check); `write()` sets `op['window']` to the handle `window()` found, which is what `foreground()` reports. `send` runs the same two checks before Enter, else `skipped` with `you moved to another window` / `the cursor is in a password field`. A failed or skipped op stops the ops after it (they are `skipped`, "the step before it didn't happen").

- [ ] **Step 1: Failing tests** (names fix the behaviour):
  - `test_window_then_write_and_send_is_free`: sentence "go to Soul and tell it continue with the plan", script `window("Soul"); write("continue with the plan"); send()` → three ops, `policy.level(...) == (RUN, [])`.
  - `test_send_of_text_you_did_not_say_asks`: same with `write("Please proceed with the roadmap")` → `PASSWORD`, reason contains "didn't say".
  - `test_own_words_hebrew`: `own_words('תמשיך עם התוכנית', 'לך לסול ותגיד לו: תמשיך עם התוכנית.')` is True; `own_words('המשך', 'תגיד לו תמשיך')` is False.
  - `test_own_words_must_be_one_run`: `own_words('push to main', "tell it don't push to main")` is True (it is a run) but `own_words('tell it push to main', "tell it don't push to main")` is False, and `own_words('do push to main', "tell it don't push to main")` is False.
  - `test_write_must_carry_the_whole_message`: sentence "go to Soul and tell it don't push to main", script writing "push to main" then `send()` → the ops are built, and this stays the reviewer's to catch: `policy.harmless` is True for them, so add to `WRITER_RULES` and the reflex prompt that the text is everything the person said after "tell it", unchanged. (Recorded here so the reviewer of this task weighs it.)
  - `test_two_windows_same_title_is_an_error`: `window("Dave's Studio")` raises `ActionError` containing "2 windows".
  - `test_write_skipped_when_window_left_the_front`: replay with `foreground()` reporting another handle → paste `skipped`, send `skipped`, `press_enter` never called.
  - `test_window_refused_stops_the_rest`: `show_window` raising `LookupError` → window `failed`, the two after it `skipped`.
  - `test_send_alone_has_no_own_words`: `send()` with no write before it → `own_words` False → `PASSWORD`.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5:** Lines for the bubble and history: `Bring up “{title}”`, `Go to desktop {n}`, `Write “…” in {exe}`, `Press Enter in {exe}` (past forms in `PAST`). Commit `feat(agent): window, desktop, write and send as script actions`.

### Task 8: The router and the one plan

**Files:** Modify `agent/planner.py` (`ACTIONS_DOC`, `WRITER_RULES`, `writer_messages`, `parse_plan`), `agent/runner.py` (`_handle`, `_in_app`, new `_check`), `agent/actions.py` (`_changed_app_before`), `agent/desktop.py` (`perform`: the real-name check), `agent/app_steps.py` (`run(..., done=())`); tests in `tests/test_agent.py` (`RunnerTests`, `HandOffTests`).

**Interfaces — Consumes:** `World.lines()`, Task 7's actions, `Stopwatch`.

**Produces:**
- `planner.writer_messages(..., windows: List[str] = (), skills: str = '')`: the window lines under "Open windows (most recent first):", the skills text under "How these apps work:".
- `parse_plan` returns also `check`: `{'window': str}` or `{'text': str, 'app': str}` or `{}`.
- `Recorder.ui()` keeps looking the control up in the rehearsal whenever its app is open: the op then carries the control's real name, which is what the danger list judges. What changes: `_changed_app_before(app)` also counts a `window`, `open` or `desktop` op earlier in the script, so a control that such a step makes appear is accepted unseen (`seen: False`) instead of failing the plan.
- **An unseen control is judged by its real name before it is pressed.** In `desktop.perform`, when an op with `seen: False` is found at run time, `policy.ui_dangers` runs on the name found; a hit, or a found name that differs from the planned one for an op that was not rated by the reviewer, gives `skipped` with `it is called “{found name}”: not pressed without a check`. (`policy.harmless` in Task 9 is False for every `seen: False` op, so they are also rated by the reviewer as today.)
- `AgentRunner._check(check: dict) -> bool`: `window` → the front window's title contains the words (through `backend.world`, refreshed); `text` → `backend.desktop(['wait', '--text', text, '--app', app, '--timeout', '3000'])` is ok; `{}` → True. Timed as `'check'`.
- `_in_app(sentence, spoken, opened=False, done: List[str] = ())` → `AppSteps.run(sentence, app, recent, done=done)`: `done` seeds the trail as "already done: …".
- `_handle` order: (Reflex, Part 3) → writer → `_run_script` → `_check` → Explore when: the plan names `app` (as today), a `ui` op ended `failed`/`skipped`, or the check is False. The block that sent a request naming an open app straight to the loop (`in_app = desktop.named_app(...)`) is deleted; `other_apps` stays `'available'`.
- `self.speed = 'plan'` unless Explore ran (`'explore'`).

`WRITER_RULES` additions (exact intent; wording is the builder's): a web address is opened with `open()`; a window is brought up with `window()` using a name from the list, never guessed; to tell another window something: `window()`, `write()`, `send()`; set `"check"` to what should be true after; name `"app"` only when the request needs looking inside an app.

- [ ] **Step 1: Failing tests:**
  - `test_open_site_in_chrome_is_one_plan`: sentence "open Chrome and open Sketch in the Chrome", Chrome open, fake writer answers `open("https://sketch.io/sketchpad/")` → one model call, `backend.opened == ['https://sketch.io/sketchpad/']`, no agent-desktop `snapshot`, speed `'plan'`.
  - `test_writer_sees_window_titles`: the writer's messages contain `“Soul - Via · Inbox”`.
  - `test_missing_control_hands_the_rest_to_explore`: script `window("Soul"); ui_click(ui("soul", "Continue"))`, the control not there in the rehearsal nor at replay → the plan is accepted, the click is `skipped`, and `AppSteps.run` is called with `done` holding the window line.
  - `test_unseen_control_with_a_dangerous_real_name_is_not_pressed`: script `window("Shop"); ui_click(ui("shop", "Place"))`, at replay the only match is “Place order” → `skipped`, no `click` call was made.
  - `test_failed_check_goes_to_explore`, `test_passed_check_ends_the_request`.
  - Update `HandOffTests` that assert the old "named app goes to the loop first" order: the new expected order is writer first.
- [ ] **Step 2–4:** Run, implement, run agent modules and the full suite.
- [ ] **Step 5:** Commit `feat(agent): one plan first; explore only when needed`.

### Task 9: The reviewer only where it decides something, and rated once

**Files:** Create `src/koli/agent/known.py`; modify `agent/policy.py`, `agent/runner.py` (`_run_script`, `_handle`, `run_saved`); tests in `tests/test_agent.py` (`PolicyTests`, `RunnerTests`, `SavedCommandTests`).

**Interfaces — Produces:**
- `policy.HARMLESS_UI = {'click', 'focus', 'hover', 'scroll', 'scroll_to', 'expand', 'collapse', 'wait', 'window_focus', 'window_minimize', 'window_maximize', 'window_restore', 'window_move', 'window_resize'}`.
- `policy.harmless(op: dict) -> bool`: `open` with a `url`; `open_app`; `window`; `desktop`; `paste` and `send` with `own_words`; a `ui` op that was seen in the rehearsal (`seen` True), whose action is in `HARMLESS_UI` and for which `ui_dangers` over name, option, `to_name`, `under` finds nothing. Everything else False (every `system` op, `close_app`, `set_text`, `type`, `press`, points).
- In `_run_script`: harmless `ui` ops get `risk='read'`; `commands` (what the reviewer rates) is the system and ui ops that are not harmless; the reviewer is called only when `commands` is non-empty or `review and policy.changes_anything([op for op in ops if not policy.harmless(op)])`.
- `policy.fingerprint(ops) -> str`: sha1 over each op's kind and what it acts on (`command`; ui `action`, `app`, `name`, `role`; `window` exe and title; file ops' kind only). Texts written are not in it.
- `class Known(folder: Path = None)` at `<data>/agent/known.json`: `get(sentence) -> Optional[dict]` by `app_memory.normalize`; `add(sentence, script, check, fingerprint, ratings)`; `forget(sentence)`; at most 300, oldest out. `ratings`: for each rated op in order, `{'risk', 'explain', 'risk_reason', 'undo'}` as the reviewer gave them.
- `_run_script(..., known: dict = None)`: when the rehearsal's `fingerprint` equals `known['fingerprint']`, the stored ratings are put on the ops and the reviewer is not called; when it differs, the reviewer runs as usual and the entry is replaced. A stored rating never skips the password: `policy.level` runs on the ops every time.
- Saved after a run when: every result is `done`, the check held, the reviewer said it matches (or was not needed), no question was asked, the writer was given no earlier conversation and no follow-on action for this request, the writer's call could not search the web, and there is at least one op. (A script written from a web search or from the conversation holds what was true then; the bare sentence must not bring it back.)
- Forgotten (`forget`) when a run from the store fails, skips a step or fails its check, and when the owner presses Undo on a run that came from it.
- `run_saved` uses the same store with the command's phrase as the key.

- [ ] **Step 1: Failing tests:**
  - `test_harmless`: table of ops → expected booleans, including `ui click “Send”` False, `ui click “Play”` True, `send` own words True / not own False, `system` False.
  - `test_harmless_plan_skips_the_reviewer`: script `window("Soul")` + `ui_click` on "Play" → exactly one model call (the writer).
  - `test_rated_once`: a script with a `system` read command: first run calls writer + reviewer; the same sentence again makes **no** model call and runs; the bubble lines are the same.
  - `test_changed_operations_are_reviewed_again`: second rehearsal yields a different command → the reviewer is called; the stored entry is replaced.
  - `test_dangerous_rating_asks_every_time`: stored rating `danger` → the approval is asked on the repeat too.
  - `test_failed_run_is_not_kept`; `test_run_after_a_web_search_is_not_kept`; `test_run_inside_a_conversation_is_not_kept`.
  - `test_known_script_that_fails_is_forgotten`: a stored script whose window is gone → the request goes on to the writer and `Known.get` is None after.
  - `test_undo_forgets`.
- [ ] **Step 2–4:** Run, implement (the lookup happens at the top of `_handle`: a `Known` hit goes straight to `_run_script(known=…)` with `self.speed = 'reflex'`), run agent modules and the full suite.
- [ ] **Step 5:** Update `docs/design/voice-agent.md` (the three speeds, what is reviewed, rated once, the new actions), `docs/project-index.md` (AI Actions row), `CHANGELOG.md`. Commit `feat(agent): reviewer only where it decides; a request rated once`.
- [ ] **Step 6: Live check with the owner** (he restarts Koli): "open sketch.io in Chrome", "go to Soul" and a write-and-send into a test window. Report the three timing lines. Merge to `master` and push as in Task 4 Step 6.

---

## Part 3: Skills and Reflex

### Task 10: Skills

**Files:** Create `src/koli/agent/skills.py`, `src/koli/agent/skills/chrome.md`, `explorer.md`, `orca.md`; modify `pyproject.toml` (package data, next to the meeting templates' pattern), `agent/runner.py`, `agent/planner.py` (`step_messages` gets `skills: str = ''`), `agent/app_steps.py`; tests in `tests/test_agent_tools.py` (`class TestSkills`).

**Interfaces — Produces:**
- File layout (as `meeting/templates/*.md`): YAML between `---` lines with `name`, `apps` (process names without `.exe`), optional `titles` (words in a window title); then the instructions. `MAX_LINES = 40`: more are cut and a warning is logged.
- `skills.load(shipped: Path = None, own: Path = None) -> List[Skill]`; `own` (`<data>/agent/skills/`) replaces a shipped skill with the same file name. `Skill(name, apps, titles, text)`.
- `skills.for_request(all_skills, sentence, front_exe, window_names: List[str], limit=3) -> str`: the skills whose app is named in the sentence (same word rule as `desktop.named_app`), is in front, or belongs to a window picked by name; joined under `## {name}` headings; `''` when none.
- The writer and the loop get that text.

**Content of the shipped files** (short, tested against the real apps by the builder):
- `chrome.md` (apps `chrome`, `msedge`, `brave`): open an address with `open()`; a new tab is `ctrl+t`; never type in the address bar; a web page's own controls are found by name; a drawing canvas needs points.
- `explorer.md` (app `explorer`): prefer file actions over clicking; right-click menus are a surface.
- `orca.md` (app `orca`): where the message box is and how sessions are named. Read `orca --help` on the owner's PC for what its command line can do; a command goes through `system()` like any other (no special trust). If the CLI's send needs a session id the model can't know, say so in the file and leave the screen road.

- [ ] **Step 1: Failing tests:** parsing a file; own file wins; a 60-line file is cut to 40; `for_request` picks Chrome for "open sketch in chrome", picks the front app's skill for "press play", returns `''` for "what time is it" with no skilled app in front; a file with broken YAML is skipped with a warning, not an exception.
- [ ] **Step 2–4:** Run, implement, run. **Step 5:** Commit `feat(agent): skills, how each app works written down once`.

### Task 11: Reflex through the small local model

**Files:** Create `src/koli/agent/reflex.py`; modify `agent/runner.py`, `src/koli/config.defaults.yaml` (`ai.reflex`), `llm/routing.py` if routes are listed there, `settings/schema.py` (the model picker beside the other AI routes); tests in `tests/test_agent.py` (`class ReflexTests`).

**Interfaces — Produces:**
- Config: `ai.reflex: {model: 'ollama/gemma4:e4b', timeout: 2}`; an empty model turns the reflex call off. The call is `complete('reflex', messages, json=True, fallbacks=False)`.
- `reflex.messages(sentence: str, window_lines: List[str], recipes: List[str]) -> list`.
- `reflex.parse(text: str) -> Optional[List[dict]]`: `{"calls": [{"do": "window", "name": "Soul"}, {"do": "write", "text": "…"}, {"do": "send"}]}` → the list; `{"calls": []}`, an unknown `do`, a missing field or unreadable text → `None`. Allowed `do`: `window(name)`, `desktop(which)`, `write(text)`, `send`, `open(url)`, `recipe(id, values)`. At most 6 calls.
- `reflex.to_script(calls) -> str`: one script line per call, arguments written with `repr()`. `open` only for `http(s)://`.
- `_handle`: after the `Known` lookup and before the writer: when a reflex model is set, ask it; a parsed answer runs through `_run_script(review=False)`. If the rehearsal raises (no such window, two windows) or the policy says `PASSWORD`, nothing runs and the request goes to the writer with no message shown. `self.speed = 'reflex'`.

The prompt (the builder writes it) must say: answer `{"calls": []}` unless the whole request is covered by these calls; a window name must come from the list; the text of `write` is the person's own words, unchanged.

- [ ] **Step 1: Failing tests:**
  - `test_parse`: the example above; nonsense → None; 7 calls → None; `{"do": "open", "url": "file:///x"}` → None.
  - `test_reflex_runs_without_the_writer`: fake reflex model answers window+write+send for "go to Soul and tell it continue" → the writer's model is never called; three ops ran.
  - `test_unsure_reflex_goes_to_the_writer`: `{"calls": []}` → the writer is called.
  - `test_reflex_that_would_need_the_password_goes_to_the_writer`: reflex writes text that isn't the person's words and sends → no approval is asked by the reflex; the writer is called.
  - `test_reflex_model_error_or_timeout`: `FakeResult(ok=False)` → the writer is called; nothing ran.
  - `test_no_reflex_model_set`: no call with feature `'reflex'`.
- [ ] **Step 2–4:** Run, implement, run.
- [ ] **Step 5: Live check, read only:** with the real local model and feature `'test'`, send ten sentences (five that are reflexes, five that are not, two of them in Hebrew) and print the parsed answers and the time of each. Report hits, misses and the slowest. If fewer than 8 of 10 are right, stop and tell the owner before going on: the prompt or the model needs another look.
- [ ] **Step 6:** Commit `feat(agent): reflexes through the small local model`.

### Task 12: Recipes with slots

**Files:** Modify `agent/app_memory.py`, `agent/app_steps.py` (`_end` where it calls `memory.add`, `_replay`), `agent/reflex.py` (the `recipe` call), `agent/runner.py`; tests in `tests/test_agent_tools.py`.

**Interfaces — Produces:**
- `app_memory.with_slots(sentence: str, steps: List[dict]) -> Optional[dict]`: for each step whose `text` or `option` (3 characters or more) appears in the sentence, ignoring case, that part of the sentence and of the step becomes `{1}`, `{2}`…; returns `{'pattern': 'write {1} in notepad', 'steps': [...]}` or `None` when no step text is in the sentence. A step's `name` is never a slot (a control's name is the path, not the input).
- `AppMemory.add(...)` stores `pattern` and the slotted `steps` under `'slots'` when there are any.
- `AppMemory.slotted(limit: int = 20) -> List[dict]`: `{'id': int, 'app', 'pattern'}` of entries that worked and have slots, newest first.
- `app_memory.fill(entry: dict, values: List[str]) -> List[dict]`: the steps with the values in.
- `reflex` call `{"do": "recipe", "id": 3, "values": ["hello"]}` → `runner._in_app_recipe(app, steps)` → `AppSteps._replay` with the filled steps; a replay that doesn't complete hands on to the writer.

- [ ] **Step 1: Failing tests:** `with_slots('write hello world in notepad', [set_text 'hello world' in “Text editor”])` gives pattern `write {1} in notepad`; a click-only recipe gives `None`; `fill` puts a new value in; the reflex model choosing the recipe with `["shopping list"]` replays it with that text and no other model call; `values` of the wrong length → the writer.
- [ ] **Step 2–4:** Run, implement, run agent modules and the full suite.
- [ ] **Step 5:** Docs as in Task 9 Step 5 (skills, reflexes, recipes; the `ai.reflex` setting). Commit; live check with the owner ("go to Soul, tell it …" and one recipe); merge and push as before.

---

## Part 4: Starting early

### Task 13: Ready at the wake word

**Files:** Modify `agent/runner.py`, `state_manager.py` (where the wake word is reported heard, near the `Wake word heard` log; the runner is built near line 2076); tests in `tests/test_agent.py`.

**Interfaces — Produces:**
- `AgentRunner.prepare() -> None`: returns at once; on a daemon thread refreshes `backend.world` and, when a reflex model is set, makes sure it is loaded (use the call smart correction uses to load its local model without waiting; read `smart_correction.py` for it. If there is none, one `complete('reflex', …)` with a one-word message and `timeout=10`).
- `World.STALE_S` does not apply to a snapshot `prepare()` took less than `PREPARED_S = 15.0` ago: the first read in `_handle` uses it, then refreshes in the background.
- `prepare()` does nothing while `self.busy`, and never raises.

- [ ] **Step 1: Failing tests:** `prepare()` then `handle()` 9 s later lists the windows once in total before the first model call; `prepare()` while busy starts no thread; an exception inside the prepared work is swallowed and logged; with no reflex model set, no `'reflex'` call is made.
- [ ] **Step 2–4:** Run, implement, run the full suite.
- [ ] **Step 5:** Call `runner.prepare()` from the wake-word path in `state_manager.py` (not from the command hotkey: there the sentence is already spoken).
- [ ] **Step 6:** Docs, commit `feat(agent): ready when the wake word is heard`, final live check with the owner: the timing lines of five of his own requests, compared with the 2026-12-16 baseline in the spec. From those numbers, say whether a look taken beside the writer would pay. Merge, push, set the task `merged`, update the memory files (`agent-desktop.md` or a new `agent-speed.md`, and `MEMORY.md`).

---

## After this plan

Project B (the live-stream engine and the switch) gets its own design. What it will meet here: `AgentRunner.handle(sentence)` as the one entry, `World` for what is on screen, the skills, and the policy functions, all usable by a second engine.
