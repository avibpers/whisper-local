# Koli's agent, near real time

Status: design approved by the owner 2026-12-16 ("all as proposed"). Built on `feat/agent-fast`, all 13 tasks.
Starting early, item 1 (the wake word refreshes the picture and loads the reflex model) is built:
`AgentRunner.prepare()`, called from the wake word only; it does not start the first look of the app in front.
Items 2 and 3 are not built. Whether a look taken beside the writer would pay is decided from five of the owner's
own requests compared with the 2026-12-16 baseline (live check, still to do).

## Why

The owner wants to tell Koli anything on the PC and have it happen at once, hands free. One use among many: he
works across many windows and virtual desktops, mostly AI agents waiting for his next instruction, and wants to
say "go to Soul, last active session, tell it: continue with the plan" and move on to the next window without
touching the mouse or keyboard.

Today a simple request can take a minute or fail. Measured on 2026-12-16 ("open Chrome and open Sketch"):

| Part of one round | Time |
|---|---|
| Looking at the app (controls 4–6 s, then open menus 2.7 s, picture in parallel) | about 8 s |
| The AI deciding one step (5,700 tokens in, about 80 out) | about 3 s |
| Doing the step | about 1.5 s |

Every request that names an open app gets this treatment, one step per round, up to 8 rounds. In his words: "for
simple questions she is doing research how to, instead of doing." Before the agent even starts, hearing the end
of the sentence and transcribing it takes about 3 s; that part is outside this design.

## Goals

- A request Koli already knows how to do starts within about 1 second of the transcription and needs no look at
  the screen.
- A new request made of known pieces is done with one AI call, about 3–5 seconds.
- Only a request that is really unknown inside an app goes through the look-and-step loop, and a round of that
  loop costs about half of today's.
- She stops "researching": what an app needs (how to open an address in Chrome, where Orca's message box is) is
  written down once, as a skill, and what worked once is reused.
- Room is left for a second engine (project B, a live stream like OpenAI's Skydive) and a switch between the two.

## Not goals (this project)

- The live-stream engine itself and its switch: project B, designed after this one works.
- Faster speech recognition or end-of-speech detection.
- Interrupting her by voice while she works. Today she does not listen while a request runs; cancel stays the
  bubble's button and Esc. Voice interruption belongs with project B.
- macOS. The new platform calls get no-op mirrors, as the platform contract asks.

## What would make this a failure even if it is fast

- A key press or click landing in the wrong window. Speed never removes this check: no input is sent unless the
  target window is confirmed in front.
- Any change to when the spoken password is asked. Critical steps ask exactly as today.
- A fast path that guesses. When the quick route is not sure which window or which action is meant, it hands the
  request to the next slower route; it does not act on a guess.

## Approaches considered

**A. Three speeds, chosen per request (picked).** Reflex, one plan, explore; described below. Fits the
complaint directly, and builds on what exists (the script writer, app memory, window by name, agent-desktop).

**B. A live stream, like Skydive.** A realtime model session that sees the screen continuously and acts while you
speak. The most alive, but a large rewrite tied to one provider's live API, the whole screen leaving the PC all
the time, clicks by picture (less exact than by control name), and a cost per minute. The owner wants it as a
second engine after A, with a toggle.

**C. Only speed up today's loop.** Least work, but simple requests would still cost 10 seconds or more, because
everything is still explored. Its improvements are kept as the third speed of A.

## The design

### The three speeds

`runner._handle` becomes a router. Each speed either finishes the request or hands it to the next one with what
it learned.

| Speed | Takes a request when | What it does | AI calls |
|---|---|---|---|
| **Reflex** | it matches something known | runs the commands at once | none, or one small local call |
| **One plan** | everything else, first | one call writes the whole script; it runs as a batch; one cheap check at the end | 1 (plus the reviewer when needed) |
| **Explore** | the plan says "I must look inside this app", or a planned step failed | today's look-and-step loop, faster | 1 per round |

The rule that sends every request naming an open app straight to the loop is removed. That rule is why "open a
site in Chrome" went exploring.

### Reflex

Two sources:

1. **The same request again.** The normalized sentence is a key (as app memory does today) to the script that
   worked. No model at all.
2. **A known action with different words.** A small set of built-in reflexes, each a function with slots:
   bring a window up by title or app name, switch desktop, write text in the focused field, send (Enter), open
   a web address, plus every learned recipe that has slots (below). The local small model (the one that already
   polishes dictation, 0.2–0.6 s) gets the sentence, the live window list and the reflex list, and answers with
   one call and its slots, or "none". Reflexes may be chained in one answer ("go to Soul, write this, send").

Only actions the policy rates as not dangerous can be reflexes. "None", an unknown window, or two windows that
fit equally well hand the request to One plan.

### One plan

The writer already writes a script from one call. Three changes make it enough for most requests:

- **It is given the live picture** (below), so it never has to ask for a look: the windows by title, which
  desktop each is on, what is in front, and whether a text field has focus.
- **It is given the skills** of the apps the request names or that are in front.
- **New script actions** for what the reflexes do: `window(name)`, `desktop(which)`, `write(text)`, `send()`,
  next to the existing `open(url)`, `open_app(name)` and the `ui_*` actions that press a control by name.

A `ui_*` action finds its control by name when it runs (a search, about 1 s), not through a full look.

After the batch, **one cheap check**: the plan states what should be true ("the window titled … is in front",
"the text … shows in the app"), checked with a title read or agent-desktop's `wait --text`. If a step fails or
the check does not hold, Explore takes over with the list of what was already done, so nothing is repeated.

**The reviewer** (a second AI call that rates a plan before it runs) costs about 3 s. Approved by the owner: it is skipped when every operation in the plan is one the policy code already rates as harmless on
its own (bringing a window up, switching desktop, opening a web address, pressing a named control that carries no
danger word). Writing text into another app and sending it, and everything else, are reviewed as today. The
spoken-password gate does not change either way.

### Explore

Today's loop (`agent/app_steps.py`) with its waste removed:

- **The right window.** It works in the app's top visible window, brings it to the front and checks that it is
  there. If Windows refuses, the step is not done and she says so. Today a refused focus is ignored and the keys
  go to whatever app is in front; this is a bug fixed first, whatever else is decided.
- **Cheaper looks.** The menu check runs beside the control read instead of after it (saves about 2.7 s), on
  every look, so a popup is never missing from what the danger check sees. The picture stays in every look, because it is taken beside the control
  read (1.6 s inside a 4–6 s read), so dropping it saves no time.
- **More than one step per round.** Steps may follow each other with a short `wait` for a text or a window
  between them, instead of a full look after every click.
- **An "open this address" step,** so a browser never has to be driven through its address bar.
- **A first look that is already there.** For the app in front, the look starts when the wake word is heard.

### The live picture of the PC

A new `agent/world.py`. It holds, without agent-desktop (plain Windows
calls, a few milliseconds):

- every app window on every desktop: app, title, which desktop, minimized or not, in most-recently-used order;
- the window in front and whether a text field has focus (the focus watcher Koli already runs for
  auto-dictation);
- for apps that hold several sessions in one window (Orca), what a skill says how to list them.

It is read on demand and refreshed when older than 2 seconds, and at the wake word, and read by all three speeds. (Deviation from the first design: no background thread and no focus-change hook. Listing every window takes milliseconds, so a thread would only add a race.) Which desktop a window is on
comes from Windows' virtual desktop manager; this goes in `platform/windows/window_focus.py` with a macOS stub.

### Skills

A skill is a short Markdown file about one app: its names, how to do the common things, and what to avoid.
Shipped ones live in `src/koli/agent/skills/` (Chrome, File Explorer, Orca to start), the owner's own in
`<data>/agent/skills/`, his file winning over a shipped one with the same name. Layout as the summary templates:
YAML on top (app names, title words), instructions below, at most about 40 lines so the prompt stays small.

Only the skills of the apps in the request or in front are put in a prompt. A skill may name a faster road than
the screen, for example a command-line tool an app ships (Orca has one that can send text to a session).

**Learning.** When Explore finishes a request, the steps that worked are saved as today, and in addition as a
recipe with slots where the request's own words were used (the text typed, the name clicked). A recipe is a
reflex the next time. Runs that used points of the picture stay out, as now.

### Starting early

In order of value; the last two may be dropped if they do not pay:

1. At the wake word: refresh the live picture, and start the first look of the app in front.
2. The reviewer, when it is needed, runs beside the rehearsal instead of after it.
3. Running the first commands while the AI is still writing the rest of the list. Needs streamed answers from
   the AI providers, which `llm.complete` does not have today.

### Seeing what happened

Every request logs one line with the time of each stage (route, AI, look, act, check) and which speed finished
it. The agent chat shows the speed used. Without this the targets above cannot be checked.

### Room for project B

The router sits behind one interface, `handle(sentence)`, chosen by a setting `agent.engine` with one value for
now. Project B adds the live-stream engine as a second value and the toggle in the agent chat and Settings.

## Order of work

1. **Fixes and the stopwatch:** the right window, no keys without confirmed focus, the menu check in parallel,
   the open-address step, the per-stage timing line.
2. **The live picture and One plan:** `world.py`, the new script actions, the cheap check, the routing change,
   the reviewer rule (if approved).
3. **Skills and Reflex:** skill files and their loading, recipes with slots, the local reflex call.
4. **Starting early.**

Each step is merged and usable on its own.

## Files

New: `agent/world.py`, `agent/reflex.py`, `agent/skills.py`, `agent/skills/*.md`. Changed: `agent/runner.py`
(router), `agent/planner.py` (prompts), `agent/actions.py` (new actions), `agent/app_steps.py` and
`agent/desktop.py` (Explore), `agent/app_memory.py` (recipes with slots), `agent/policy.py` (the harmless set),
`platform/*/window_focus.py` (desktop of a window), `docs/design/voice-agent.md`, `docs/project-index.md`,
`CHANGELOG.md`.

## Left to the builder

The exact reflex list and its prompt, the wording of the skill files, how slots are found in a recipe, how the
cheap check is written in a plan, test layout, and the thresholds for "two windows fit equally well".

## Calls made in this design (not the owner's words; correct any)

- **The focus rule covers keys and points only.** A step that presses or fills a control by its name works in a
  background window today without taking the front, and stays so. Keys and mouse points need the window
  confirmed in front. (`desktop.perform` discards the `focus-window` result under `press`; point steps already
  check it.)
- **A skill is instructions, never trust.** A command a skill names (Orca's command-line tool) runs through the
  same `system()` road and the same reviewer as any command the AI writes. A text file cannot make a command
  run unreviewed, shipped or the owner's own.
- **The reflex call has its own route,** `reflex`, a local model by default. When no local model answers, Reflex
  keeps only "the same request again" and everything else goes to One plan.
- **`window(name)` wraps what exists:** `window_focus.find_window` / `open_window` already bring a window up
  from any desktop, most recently used first, and raise when Windows refuses. Numbering the desktops and
  `desktop(which)` are new work.
- **A planned `ui_*` step is no longer looked up at rehearsal** (today `Recorder.ui()` fails the plan when the
  control is not there yet); it is found when it runs, and a miss hands the rest to Explore.
- **Exact-repeat replay moves up** from inside the loop (`app_memory.recipe`, per app) to the router, for
  scripts as well as loop recipes.

## Decided by the owner (2026-12-16): every proposal below is approved as written

1. **Your own words into a window you named.** "Go to Soul, tell it …, send" writes and sends text in another
   app. Today the three roads disagree: a script's paste is free, a scripted key press is reviewed and may ask
   for the password, and the loop treats "send" as a danger word. Proposal: writing the words you just said into
   the window you named, and Enter, is free on every road (it is what dictation with auto-send already does);
   anything else that sends stays as today.
2. **Rated once.** Today the reviewer rates a plan's system and app steps on every run, even a saved one.
   Proposal: the rating is kept with the script, so the same request again runs without the second AI call; a
   step rated dangerous still asks for the password every time.
3. **The reviewer skipped for harmless plans** (bringing a window up, switching desktop, opening a web address,
   pressing a named control with no danger word): yes or no.
4. **Window titles to the AI model.** Today only app names are sent, on purpose: a title can hold a document's
   or a chat's name. One plan needs the titles to pick a window. Proposal: all titles go to the model of the
   Commands route (pictures of windows already do); the other choice is titles only for the apps the request
   names, picked locally.
5. **Reflexes through the small local model** (about half a second, hands a request on when unsure) rather than
   fixed phrases said exactly.
