# AI actions: say what you want, Koli does it

*Design spec, 2026-10-14. Decisions made in conversation; implementation plan
in `docs/plans/2026-10-14-voice-agent-implementation.md`. Builds on
`docs/design/ai-providers.md` and `docs/design/wake-word.md`.*

## Goal

Work with the computer by speaking: "Hey Via, move today's photos from
Downloads to Pictures", "open the newest PDF in Documents". When no fixed voice
command matches, an AI model writes a short plan, Koli rehearses it, and runs
it. Everyday actions just happen, with Undo. Only dangerous ones stop and ask
for your spoken password. Requests you repeat become voice commands that run
with no AI at all.

## What was agreed

| Question | Decision |
|----------|----------|
| How it starts | The same way as voice commands: your own wake word, or the command hotkey. Fixed commands match first and run as today. No match: the AI takes it. |
| Who may start it | Only your own wake word (checked against your voiceprint) and the command hotkey. The generic "Hey Koli" works for any voice, so it never reaches the AI: unmatched sentences get "Sorry, I didn't understand". |
| Nonsense | Whisper unsure, or the AI says it isn't a request it can do: the bubble says "Sorry, I didn't understand" and what it heard. |
| What the AI writes | A short script that can call only Koli's own actions (below). It never touches files or the system directly. |
| Checks | Code check of the script (no AI involved), a rehearsal that lists exactly what would happen, a second AI call that checks the list against what you said, and a danger level computed from the list. |
| Approval | Your spoken password, in your voice (the words and your voiceprint). The bubble always has Cancel. |
| Undo | Every run is logged. Moves, copies, renames and new folders can be undone from the bubble, by saying "undo last action", or from the Activity list. |
| Repeats | The third run of the same plan in 14 days offers "Save it as a command?" with a phrase the AI suggests. The saved command runs the script fresh each time, through the same checks, without the AI. |
| First version | Files and folders, opening files, folders, apps and websites, your existing voice commands, and system commands the AI writes from its own knowledge of Windows or macOS (2026-10-15: "it should know how, not be taught each command"). Mail and reading aloud come later. |

## Flow

```
your word / command hotkey ──► Whisper ──► unsure? ──► "Sorry, I didn't understand"
                                   │
                         fixed command? ──yes──► runs as today
                                   │ no (and the source is yours, not generic "Hey Koli")
                                   ▼
                writer model ──► understood: false ──► "Sorry, I didn't understand" + what it heard
                                   │ script
                                   ▼
                code check (AST allow-list) ──fails──► "I couldn't do that safely"
                                   │
                                   ▼
                rehearsal: run the script with recording actions ──► list of operations
                                   │
                    changes anything? ──► reviewer model: "is this what was asked?"
                                   │
                    danger level of the list ──► approval needed? ──► bubble + your password
                                   │
                                   ▼
                replay the list for real (each source checked again), log it ──► "Moved 37 files · Undo"
                                   │
                    3rd same plan in 14 days ──► "Save it as a command?"
```

The script runs only once, in rehearsal. What runs for real is the list of
operations the rehearsal produced and the policy, the reviewer and your
approval judged. Each operation checks its source still exists; a missing one
is skipped and reported, never replaced by another file.

## Three speeds

Every request ends at one of three speeds, shown in the chat and in the
timing line of the log (`agent/stopwatch.py`):

- **Reflex**: the same request worked before. Its stored script
  (`agent/known.py`, `<data>/agent/known.json`, keyed by the sentence in
  lower case, words only) is rehearsed again, on the windows read anew, and
  run with no AI call. When it
  no longer fits (its window is gone, nothing to do) it is forgotten and the
  writer takes the request; nothing was done.
- **Reflex, by the small model**: a short request ("go to Soul and tell it
  continue") goes first to a small model on this PC (`agent/reflex.py`). It is
  **on by default** (`ai.reflex.model: ollama/gemma4:e4b`); to turn it off,
  empty Settings › AI › AI actions › "Quick actions with" (`ai.reflex.model:
  ''`). Warm, it answers in about 0.3–0.6 s; a cold model can take up to the
  2 s limit (`ai.reflex.timeout`) and then the writer takes the request, which
  is why the wake word loads it ahead (below). It is asked only for a sentence
  of at most 25 words that names an open window (a word of its program or
  title), a desktop, an address to open, or has the exact shape of one of your
  recipes (`reflex.worth_asking`); anything else goes straight to the writer.
  It answers a few calls (`window`, `desktop`, `write`, `send`, `open`,
  `recipe`), turned into a script of Koli's own actions and run with no writer
  and no reviewer. Unsure, slow, an unreadable answer, a window that isn't
  listed, anything the reviewer would look at or the password guards: nothing
  runs and the writer takes the request. Its text is only the words you said.
  Calls that only bring something up (`window`, `desktop`, `open`, no `write`
  or `send`) settle the request only when every word of it is a routing word
  (go, to, switch, bring up, open, show, desktop, next, a number, the, please,
  and their Hebrew: לך, עבור, פתח, שולחן העבודה, הבא...) or a word of the
  window or address named, and the window's name was said
  (`policy.routing_only`): "go to Soul and close it" answered with only
  `window("Soul")` goes to the writer, and so does "switch to desktop 2"
  answered with `desktop(3)`: a number said must be the desktop a call goes to.
- **Plan**: the writer's one script, with the open windows' titles, run as a
  batch, then the plan's own check (a window in front, a text in an app).
- **Explore**: step by step in an app (`agent/app_steps.py`), only when the
  plan hands an app over, a step in an app didn't happen, or the check failed
  and nothing was written, sent or changed.

**Ready at the wake word.** When "Hey Koli" is heard (not on the command
hotkey: there the sentence is already spoken) `AgentRunner.prepare()` starts a
daemon thread that reads the windows (`World.prepare()`) and loads the reflex
model without waiting (`llm.warm` with the reflex call's own options, so
Ollama keeps one loaded copy; a model already loaded answers in milliseconds).
The request's first read of the windows takes that picture even when it is
older than 2 s, if it is under 15 s old (`world.PREPARED_S`), and reads them
again in the background. Nothing happens while a request runs, with no reflex
model set no model is touched, and a failure is logged and never reaches the
wake word.

**What the reviewer rates.** The policy code rates these alone
(`policy.harmless(op, sentence)`), so a plan made only of them needs no
reviewer: an `https://` address whose site your request names and whose
query words are all yours, an app started, a window brought up (not a
command line), a desktop, your own words written into the window you named
and their Enter (`own_words`), and a named control seen in the rehearsal
with no danger word (nor a word like unsubscribe, archive, leave:
`NOT_HARMLESS_LABELS`) in its name, option, drop target or what lies under
it, whose action is a focus, hover, scroll, wait or window move, or a
click, expand or collapse on a control your request names a word of (rated
"read"). Anything else, an address or a press your request didn't name
included, is reviewed as before. The reviewer is shown the harmless steps
as "checked" and rates the others. A control planned unseen whose real name
differs is not pressed when that name is on either list.

**Rated once.** A request is stored after a run where every step was done and
confirmed, the check held, the reviewer agreed (or wasn't needed), no
question was asked, the writer's model didn't search the web (the provider
says so: Codex's `web_search_call`, Gemini's grounding; one that can't tell
counts as having searched), the sentence doesn't point back at earlier turns
the writer saw ("do that again", "the same", "שוב", `runner.BACK_REFERENCES`;
"it" doesn't count, for "tell it …"), and there was no action to follow on
from: a script written from those holds what was true then. With it go the
plan's fingerprint (`policy.fingerprint`: each operation's kind and what it
acts on: a command, a control, a window's program and title, whether written
words were yours, and a hash of a text the reviewer judged (a write not your
own words, typing in a control); never your own words or the files touched)
and the reviewer's rating of each rated step. Ratings are applied only when
the reviewer gives exactly one per rated step; otherwise none is applied
(the password decides) and the run isn't kept. The same request again whose operations have the same
fingerprint gets those ratings and no reviewer; a different fingerprint is
reviewed again and replaces the entry. The danger level and the password run
on the operations every time: a step rated "danger" asks every time. A run
from the store that fails, skips a step or fails its check is forgotten, and
so is any request you Undo. Saved commands use the same store, by their
phrase. At most 300 requests, oldest out.

## Koli's actions (what a script can call)

Paths are plain strings or the file and folder records the actions return.
Records have `.name`, `.path`, `.ext`, `.size`, `.modified` (ISO date),
`.age_days` and `.folder`; nothing else.

| Action | Does |
|--------|------|
| `folder(name)` | A known folder: `downloads`, `desktop`, `documents`, `pictures`, `music`, `videos`, `home`, or a drive like `"D:"` |
| `find_files(where, kind=, name_contains=, ext=, newer_than_days=, older_than_days=, subfolders=False)` | Files, at most 500, three folders deep, 3 seconds. `kind`: image, video, audio, document, archive |
| `find_folders(where, name_contains=, subfolders=False)` | Folders, same caps |
| `newest(items, count=1)`, `oldest`, `largest` | Sorted picks |
| `last()` | What the previous action made, moved or renamed, where it is now (empty after 5 minutes, after Undo, or when it's gone) |
| `open(target)` | A file, folder or `https://` link. Refuses programs and scripts (`.exe`, `.bat`, `.cmd`, `.ps1`, `.vbs`, `.js`, `.msi`, `.lnk`, `.scr`, `.com`, `.reg`) |
| `open_app(name)` | An app by name, found among Start-menu shortcuts. Never a path |
| `copy(items, to)`, `move(items, to)` | Never overwrites: a taken name gets " (2)" |
| `rename(item, new_name)` | A name only, no folders in it |
| `make_folder(where, name, new=False)` | Returns the folder. One already there is reused and noted (the bubble says so); `new=True` always makes one, at a free name like "New folder (2)" |
| `delete(items)` | To the Recycle Bin, never permanent |
| `system(command, undo="", before="")` | A command the AI writes itself (PowerShell 5.1 on Windows, zsh or AppleScript on a Mac) for everything that isn't files: sound, screen, network, settings pages, questions about the computer. Its output is the answer in the bubble. `undo` reverses it; `before` prints the value it changes, which fills `{before}` in `undo` (a plain value only). At most 5 per request |
| `run_command(phrase)` | One of your fixed voice commands (not an AI-made one) |
| `say(text)` | A short answer shown in the bubble |
| `apps_open()`, `ui(app, name, role=)`, `ui_find(app, text=, role=)` | Other apps' controls (see [Other apps](#other-apps)) |
| `ui_click`, `ui_set_text`, `ui_toggle`, `ui_select`, `close_app` | Steps in other apps |
| `window(name)` | Brings up an open window by its title or app name; never a guess between two alike |
| `desktop(which)` | Goes to a virtual desktop: a number, "next" or "previous" |
| `write(text)`, `send()` | Writes text in the window from `window()` and presses Enter there; your own words run freely, other text is reviewed |

Built-ins: `len`, `range` (up to 1000), `str`, `int`, `min`, `max`, `abs`,
`round`.

## The code check

An allow-list over the script's syntax tree, the only thing that decides
whether it may run:

- Allowed: assignments, `for` (over lists from the actions, or `range`),
  `if`/`elif`/`else`, `break`/`continue`, calls of the actions and built-ins by
  name, comparisons, `and`/`or`/`not`, `+ - * /`, f-strings, lists, constants.
- Rejected: imports, attribute access other than the record fields above,
  any name or string containing `__`, `lambda`, comprehensions, `while`,
  `with`, `try`, function or class definitions, `global`, `**`, numbers over
  one million.
- It runs with only the actions and built-ins as globals, no `__builtins__`,
  at most 20000 line steps, 1000 operations (above the 500 files a search
  finds, so "move all 495 pictures" is one request; it needs the password as
  more than 50 files) and 10 seconds.

## Danger levels (from the operation list)

| Operations | Level |
|------------|-------|
| open, open_app, run_command, say, finding | runs |
| copy, move, rename, make_folder inside your folders, 50 files or fewer | runs, with Undo |
| delete | password |
| more than 50 files in one run | password |
| anything outside your folders | password |
| the reviewer says it doesn't match what you said | password, with its reason |
| a system command rated "read" (reads, shows, opens a window or settings page) | runs |
| a system command rated "setting" with an undo (volume, brightness, dark mode, Wi-Fi) | runs, with Undo |
| a system command rated "setting" without an undo, "change", "danger", or not rated | password |
| a system command (or its undo or `before`) on the danger list | password, whatever the rating |
| a stored rating (rated once) | weighed the same, every run |

**The danger list** (`agent/system.py`) is Koli's own, checked with no AI:
deleting; writing, moving or copying files (the file actions do that, with
the Recycle Bin and Undo); erasing disks; saving downloaded files; sending
data to the internet (POST, a body, or a web address built from `$`
variables); hidden or encoded code; installing or removing software; closing
programs; shutting down; security, firewall and permission changes;
scheduled tasks and services; running as administrator; another shell
(`cmd`, `powershell`, `wscript`…); a program from a folder, a script or an
installer; the machine registry (`HKLM`) and startup keys; .NET file,
environment and registry calls; `DllImport`; `wmic`; any `Remove-`,
`Disable-` or `Clear-` command. Reading a little text from a fixed web
address ("what's my public IP") is not on it. A system command runs in PowerShell with no
profile and no prompts, without a window, for at most 20 s.

Your folders: Desktop, Documents, Downloads, Pictures, Music, Videos, OneDrive
folders and the rest of your home folder except AppData, and every drive other
than the Windows drive.

## The models

`llm.complete('commands', …)`, its own route in Settings › AI (`ai.commands`).

**Writer** gets: the sentence, the action catalog, your system ("Windows 11,
PowerShell 5.1"), your folders' names, today's date, your fixed command
phrases, and the last five runs' summaries. Never file names: discovery
happens in the rehearsal. It answers
`{"understood", "reply", "summary", "command_name", "script"}`. When it doesn't
know a reliable way, it says so in `reply`, in one sentence: the bubble shows
it, and Activity keeps it as "couldn't do", so what's missing is visible.

**Reviewer** gets the sentence and the operation list (file names included,
marked as data) and answers `{"matches": bool, "reason", "commands"}`, where
`commands` explains and rates each system command in order: `explain`, `done`
(the bubble's words before and after), `risk` (read, setting, change, danger)
and `why`. It is called for every plan with a system command, saved commands
included. An instruction hidden in a file name can't make anything run,
because what runs is the list it was shown and the policy judged; a rating
can't let a command on the danger list through.

## Approval

The password is recorded on the Commands screen like the wake word: typed,
then said three times. Koli keeps the phrase, the ways Whisper wrote it (it
may never write it as typed: "Cooley approve blue"), and a voiceprint of you
saying it per microphone, all encrypted with the AI keys
(`llm/credentials.py`), never in the settings file. Recording the same phrase
on another microphone adds to it; a new phrase starts over. On a microphone
without a recording, the wake word's voiceprint is used instead.

When an action needs it, the bubble shows what will happen ("Delete 12 files
from Downloads") and "Say your password". Koli listens once (8 seconds): every
word must match the phrase or one of Whisper's recorded spellings (0.7 alike
each, so a spelling Whisper varies passes but "approve green" for "approve
blue" doesn't; joined words compare at 0.9), and the voice must match your
recordings of the password on this microphone at your wake word's "Sounds
like you" level, never below 0.45. Whisper isn't told the phrase. Two tries.
The log has the voice score and, when approval is needed, the reasons.

Also protected: your known folders, your home folder and drive roots are
never moved, renamed or deleted; open() opens only documents, pictures,
music, videos, web pages and folders (an allow-list: `.py` would run); delete
refuses drives without a Recycle Bin (USB, network shares, which count as
outside your folders).

No voiceprint on this microphone (you use the hotkey and never recorded a
word): the bubble shows an **Approve** button and says why. No password set:
nothing runs, and the bubble offers to set one.

## Undo

`%APPDATA%\koli\agent\history.jsonl` keeps the last 500 runs: sentence, script,
operations, what each did, the outcome. Undo reverses a run's operations in
reverse order: a move goes back (to a free name if the old one was taken), a
copy goes to the Recycle Bin, a rename goes back, a new empty folder is
removed. A delete can't be restored automatically: undo opens the Recycle Bin
and says which files to restore.

A follow-up is one action with what it followed: undoing either undoes both,
newest first (the rename goes back, then the folder it renamed is removed).

"Undo" alone stays Ctrl+Z (a shipped command). The agent's undo is "undo last
action" (also in Hebrew), which wins over "undo" because longer phrases match
first.

## Follow-ups

"Make a new folder in Downloads", then "call it Invoices": within 5 minutes
of an action that made, moved or renamed something, the writer is told what
you said, what it did, and how many files and folders `last()` returns (no
names or paths), and the reviewer sees the earlier request too, so "it" makes
sense. A script that calls `last()` is saved with `follows` (the earlier
run's id), never offered as a command, and undone together with it.

## Questions

The writer may ask one short question instead of guessing when something
it needs is missing or could mean two things ("Which file should I rename,
and to what?"), with `question` in its answer and no script. Koli shows it
in the bubble (`ask`, with Cancel) and listens for the answer at once, with
no wake word: up to 10 s, ended by a 1.2 s pause, and in your voice when your
wake voiceprint is on this microphone. The answer goes back to the writer as
`conversation` with the request.

The rehearsal asks too: when a script got nowhere because a folder name
wasn't found and a real one is close ("API" for `avi`, 0.5 alike), Koli asks
"There's no folder “API” in ~\Downloads. Did you mean “avi”?" itself. A yes
rehearses again with that name (the writer never sees it); any other answer
goes to the writer with the question. At most two questions per request; no
answer, or Cancel, does nothing. The history keeps the questions and answers.

## Other apps

*Added 2026-11-02.* With [agent-desktop](https://github.com/vercel-labs/agent-desktop)
installed (`npm install -g agent-desktop`) and "Use other apps" on
(`ai.commands.desktop`, Commands › AI actions), Koli works inside your open
apps: "play Daily Mix 6 on Spotify", "write this in Notepad", "turn on word
wrap". agent-desktop reads each app through Windows UI Automation (the
accessibility tree on macOS and Linux), the way a screen reader does, and
presses controls by their accessibility calls: the mouse never moves, nothing
takes focus, no keys are typed. With "Keyboard and mouse fallback" on
(`headed_enabled`), keys, a real mouse and steps at a point of the screen are
used too (below). Koli runs the native program inside the npm package
(`agent/desktop.py`), or `agent-desktop` from the PATH.

**Every control the program has** (*2026-12-16*, after "sketch a house" on
sketch.io failed: the canvas has no name, so it was never in her list, and she
had no mouse). Whatever agent-desktop can do, she can, minus its plumbing
(`status`, `skills`, `trace`, `session`, `cursor-overlay`):

| On a control (by number) | At a point of the picture | No control |
|---|---|---|
| click, double/triple click, right click, hover, write (replace), type (insert), clear, focus, choose, switch, turn on/off, expand, collapse, scroll, scroll to, drag onto another control | `click_at` (button, count, ctrl/shift/alt held), `move_mouse`, `wheel`, `drag` from/to, `draw` (strokes of points) | press keys, wait (seconds or a text), read the clipboard, copy text, minimize, maximize, restore, focus, move and resize the window, open an app, open the Start menu / taskbar / action center, read, dismiss and answer notifications |

What stays out, and why: `key-down`, `key-up`, `mouse-down` and `mouse-up`
are reserved by agent-desktop and never deliver input (its own guide, version
2.5), in a session or not; `get` and `is` are already in what she sees (a
field's text, on, selected, open, has the cursor); unnamed controls aren't
listed (Chrome's empty groups would fill the 150), points reach them. So a
held key is a click's `--modifiers`, and a held button is a drag: `draw` joins a
stroke's points with short straight drags (a curve is many close points), sent
16 at a time in one `batch` (0.6 s a line; a line under 200 ms lost its release
on a Chrome canvas and joined the next).

**Points.** The picture is the window without Windows' invisible resize border
(7 px left, right and bottom at 100%; 9 px on every side of a maximized window
at 125%), in real screen pixels, the ones mouse input takes, and is sent at most
1280 wide. `desktop._geometry` keeps where it sits and its scale, so a point of
the picture is a point of the screen (`to_screen`) and each listed control is
shown with its middle ("9 button: Pen @ 14,24"). Points are offered only with a
picture and the fallback on. Raw points name no window, so before each point
step the window is brought to the front and must be where it was when Koli
looked (within 3 px), or the step is skipped and she looks again. Checked live
2026-12-16: a house and a 24-line circle drawn on a canvas, a point click on a
button.

**Step by step, like a person.** A script is written before anything runs,
blind to what the next screen will hold: it can't know that opening Daily Mix 6
shows a "Play Daily Mix 6" button. So work inside an app is a loop
(`agent/app_steps.py`), the way agent-desktop's own guide tells an AI to work
("the observe, act and verify loop runs in you"):

1. Koli reads the app's controls and takes a picture of its window, side by
   side (1.5-3 s each in a Chromium app such as Spotify).
2. The AI gets the request, the picture, the controls numbered ("12 button:
   Play Daily Mix 6"), the steps done so far with what happened, and what
   worked before in this app (below). It answers one step, or a few on the same
   screen (fill two fields, then a button), by number or at a point (the
   table above). Or `done` (with the answer, for a
   question about what the app shows), `stuck` (why), or `not_here` (not about
   this app).
3. Koli does the steps in order. A click may change the screen, so steps
   planned after a click that need a control number or a point wait for a new
   look; steps that need neither (`press`, `wait`, `open_address`, window
   steps: `planner.CHAINABLE`) go on in the same round, with a `wait` for a
   text between them when the screen must change first. The AI may mark its steps
   `final`: when they all happen, the request ends without another look
   ("write hello in Notepad" is one round).
4. Up to 8 looks and 120 s per request.

**Open this address** (*2026-12-16*, after "open Chrome and open Sketch" typed
into the address bar for 8 rounds). The step `open_address` ("text": an
`http://` or `https://` address; anything else is dropped when the answer is
read) is done with the system's own way of opening a link (`backend.open_path`),
never through agent-desktop. Afterwards the loop forgets the window it had
pinned, waits 1.5 s and looks again. Because the loop's AI reads pages, which
could ask it to open an address that carries what it sees, an address opens only
for a site the request names (`app_steps.site_named`: the host's own name, such
as `sketch` of `sketch.io`, is a whole word of the sentence), with no query
string, no fragment and a path of at most 40 characters (`MAX_ADDRESS_PATH`), so
nothing a page put in the AI's mind can travel in the address; otherwise nothing
opens and the trail says so. The address is rebuilt from its parsed parts
(`planner.web_address`: lowercase IDNA host of letters, digits, dots and hyphens;
no backslash, `@`, user name or `%` in the host), so the host that was checked is
the host the browser opens, and the bubble shows the whole address. Only the usual
subdomains may stand before the site's name (`KNOWN_SUBDOMAINS`: `www`, `m`, `app`,
`docs`, `drive`, `mail`, `web`, `en`, `he`), since a subdomain can carry data as a
path does. The site's name must be a real word: at least 3 characters, not a common
word such as "in" or "open" (`NOT_A_SITE_NAME`), and not the name of the app she works
in; only the usual port (none, 443 for https, 80 for http) opens. The danger words
judge the path's words too, so `/delete-account` asks for your password. What stays accepted: the loop can still open a path of at most 40
characters on a domain whose name the person spoke (for example a look-alike domain
with another ending). The step is named after its host alone, so words in
a path (`/order`) never reach the danger list, and it is never kept as a recipe.
Every request logs its time by stage (`agent/stopwatch.py`).

**Which requests.** One whose words name an open app ("…on Spotify",
"WhatsApp", "edge" for msedge; the app's whole name or first word, not any
word of it, so "write a note to Dana" names nothing) goes to the loop first;
the loop's `not_here` gives it to the script writer. Otherwise the writer may
answer `"app"`: the rest is done in that app step by step, after its script
opened it when it wasn't open. Once each way, never back and forth.

**What the AI sees.** Controls on screen, up to 150. One scrolled out of view
is listed only when its label holds two words of the request ("Daily Mix 5"
for "play daily mix 5", not every card's hidden "Play"); a greyed-out one never.
Buttons that show only under the mouse, and rows some apps draw without labels
(Spotify's search results), aren't in the tree at all: with points she reaches
them by where they are in the picture, without points another way (the item's
own page, Home, Back). A menu, pop-up or dialog the app opens as a surface of
its own (`list-surfaces`: menu, popover, alert, sheet) is read too and listed
first, marked "(in the menu)". States shown: on, selected, open, closed, has
the cursor, out of view. The picture is made at most
1280 px wide, as JPEG. With "Show the AI the app's screen"
(`ai.commands.screenshots`, on) the picture and the fields' text go to your AI
model each round, so it sees song names, chats and documents in that window;
off, it gets the controls' labels only, as before. A model that refuses
pictures is asked again without, and gets none for the rest of the session
(`llm.takes_pictures`).

**Danger.** No reviewer call per step: it would double each round. Your
password, whatever the AI says, for: closing an app (unsaved work); a control
labelled like sending, paying, deleting, confirming, installing, signing in or
out or starting a call (`policy.UI_DANGERS`, English and Hebrew, whole words);
writing over a field holding more than 200 letters. The AI rates each step
too (`read`, `setting`, `change`, `danger`), and its `danger` asks as well.
Everything else runs, clicks included: you asked not to be asked for every
action, only for critical ones (2026-11-02). Labels, field text and the
picture are data: the AI is told to ignore instructions in them, and the
danger words catch a "Send" it was talked into. What's left is a click a page
talked the AI into on a control whose label has no danger word (an arrow icon
named "Go" after writing a message); a stricter gate (a click it calls a
change asks too) was tried and taken back the same day. A step at a point is
named after the smallest named control under it (`desktop.control_at`), and
the danger words are checked against every named control under it
(`controls_at`), so a click on "Delete all" by its spot asks like a click on it
by number. On nothing named (a canvas) it is "a spot" and runs: asking there
would ask for every line of a drawing.

**Undo.** A run keeps each step with its result, like file changes. A switch
is switched again; a checked one goes back to the state it had when the control
said what that was; a field gets its old text back (an empty field reports no
value, which counts as empty). A click or a choice has no undo.

**Memory.** `%APPDATA%\koli\agent\app_memory.json` (`agent/app_memory.py`)
keeps, per app, what you said and the steps that worked, by label and role
(never the program's refs, which die with the screen), or where it got stuck;
the newest of the same request replaces the old, 200 at most. A new request in
that app starts with the three most alike (by their words) in front of the AI.
The very same request again (same words) is first replayed by label without
asking the AI; a step that doesn't happen hands over to the loop, which knows
from the steps so far what did. A run with any step at a point is no recipe
(points of one picture mean nothing on the next): the next "draw a house" looks
again.

**Skills.** How an app works ("a new tab is ctrl+t") is written once in a
short Markdown file (`agent/skills/*.md`, yours in `<data>/agent/skills/`;
`agent/skills.py`) and given to the writer and the step loop whenever the
request names that app, so neither researches it again.

**Recipes with a blank.** When a run that worked typed or chose something the
sentence itself says, the memory also keeps it with a blank: "write hello
world in notepad" is kept as `write {1} in notepad` with the step "write
`{1}` in Text editor" (`app_memory.with_slots`). A step's text or option of
three characters or more, a whole-word part of the sentence, becomes a blank;
a control's name never does, and a run where a fixed step holds a word of a
blank (search "Dana", then click "Dana Cohen") makes no recipe: that click
depends on the value. A blank always sits between fixed words: "type good
night" or "good night in notepad" makes no recipe, since nothing would end the
value when it is read back. Only a run that did the whole request from the start
becomes one (no plan's steps before the loop, no app a script opened; the
entry is marked `whole_request`), since a replay would leave those steps out.
The small model is shown these ("3: notepad · write {1} in notepad", the 10
newest worked ones of at most 80 characters, one per pattern) and may answer
`{"do": "recipe", "id": 3}` as its only call: it only picks the recipe. The
values are read off the sentence, which must have the pattern's exact shape
(`app_memory.values_from_pattern`: the fixed words all there, in place,
nothing before or after, only one way to split the blanks, and no value
holding one of the pattern's own words or a joining or negating word such as
"and", "then", "don't", "never", "וגם" or "לא", listed in
`policy.JOINING_WORDS`), or the writer takes the request: "don't write
shopping list in notepad", "write X in notepad and email it to Dana", "send hi
to Avi" and "send good morning to Avi and to Dana" for `send {1} to Dana`
don't fit. The steps then replay with your words in the blanks, no model call
after the first, each through the same gate as a step of the loop (the
window in front, the danger list, your password; text you said that is on the
danger list, or typed into a command line, asks too, with that reason, and the
recipe keeps its own risk for the next value). The bubble says "Doing it the
way that worked last time…" only once the first step happened. A replay that does not complete goes to the writer
only when nothing was typed or clicked yet; after a change it stops and says
it couldn't finish, never redoing it (as for a plan). A replay that worked is
remembered like any run.

**Windows.** Koli works in one window of the app for the whole request: the
focused one, else the one on top (`desktop._main_window`), chosen before the
first look, so the controls and the picture always come from the same window
(with fifteen Chrome windows, reading each by the app's name could read one and
photograph another).

**You at the computer.** The loop looks again before each round, so what you
did meanwhile is what the AI sees; it is told to go on from there.

**Scripts.** The script actions for apps (`ui()`, `ui_click()`, `ui_set_text()`,
`ui_check()`, `ui_type()`, `ui_triple_click()`, `ui_drag()`, `ui_wait()`,
`close_app()`…) stay for scripts written by hand in `commands.yaml`; the writer
isn't shown them. Steps at a point are the loop's only: a script sees no
picture. `open_app()` (a script's, or the loop's "open_app" step) of a name
the Start menu doesn't have starts it with agent-desktop's `launch` only when
it is one of a few harmless built-in apps (`desktop.LAUNCHABLE`: Notepad,
Paint, Calculator, Character Map, Magnifier, On-Screen Keyboard, WordPad,
Snipping Tool). `launch` takes a bare name only from System32 or the Windows
folder, which is where the shells and admin tools are, so an allow-list, not a
block list: a name a page talked the AI into reaches nothing else.

**Private reads.** "read_clipboard" and "read_notifications" run only when the
request's own words ask for them (clipboard, copied, paste, notification;
לוח, העתק, הודעה, התראה): a page can't talk the AI into reading a code off your
clipboard and typing it into a chat. What they read reaches the AI's next round
only, never the history or the log.

**Not installed or off.** The writer is told (`other_apps` in its context);
a script that uses an app anyway gets "install agent-desktop" or "turned off"
in the bubble.

## Listening to a sentence

A first command after your own word, with AI actions on, may be a whole
sentence: it isn't cut at 4 s (up to 20 s while you talk), and only a 2 s
pause ends it. At each short pause (0.45 s, at most two), Koli checks quietly
whether what you said so far is exactly one of your fixed commands' phrases;
if it is, the command runs then, as fast as before. "Open downloads and move
the pictures there" doesn't run "open downloads" at the pause, because the
check needs the whole phrase, not one inside it. "Hey Koli", follow-ups and
AI actions turned off keep the short limits.

## Repeats become commands

Each run has a signature: the sequence of actions called with their literal
arguments, file lists left out. On the third run with the same signature in
14 days (not already saved, not declined) the bubble offers to save it, with
the writer's `command_name`. Saving adds a command with a `script:` action to
`commands.yaml`, marked `made_by: ai`. Running it skips the writer only: code
check, rehearsal, policy and approval run every time; the reviewer rates it
once (see [Three speeds](#three-speeds)).

## Bubble

A new `agent` event: `thinking`, `approve` (summary, password or click),
`working`, `done` (what was really done, from the results, in the past
tense, with Show and Undo), `nothing` (nothing matched, or what was already
there), `failed`, `not_understood` (what it heard), `offer_save` (phrase;
Save, Not now, Never).

A message of up to 7 words (48 letters) is one row: badge, words, buttons.
A longer one is a 380 px card: the words wrap 7-8 a line, a small icon sits
in the first line, and the buttons go underneath. The bubble window follows
its size. A message stays up 4 s plus about 90 ms a letter (never less than
its phase's minimum, 12 s for done), and longer while the mouse is on it.
When the model says why it can't do something, that sentence is the message.

The bubble's text comes from what ran, never from the script's `say()`: a
script writes its `say()` before anything happens, so it may claim a change
that didn't happen. `say()` is shown only for answers with no change. **Show**
opens Explorer at the last thing the run made, moved or renamed, with it
selected; the place comes from the run's own results in the history, never
from the page.

## Commands screen

An **AI actions** card: on/off, the model, the approval password (set, change,
test), and **Activity**: the last 20 runs with what they did and Undo. Saved AI
commands appear among the voice commands as "AI script".

## Settings

`ai.commands.enabled` (on), `ai.commands.model` ('' = default),
`ai.commands.timeout` (40 s), `ai.commands.desktop` (on: use other apps),
`ai.commands.screenshots` (on: show the AI the app's screen).

## Code

- `agent/actions.py`: the actions, records, caps, rehearsal and real modes, undo.
- `agent/sandbox.py`: the code check and the run.
- `agent/policy.py`: your folders, danger levels.
- `agent/system.py`: the danger list, running a system command, your system's name.
- `agent/planner.py`: writer and reviewer prompts and parsing.
- `agent/journal.py`: history, undo, signatures, repeat offers.
- `agent/approval.py`: password setup and check.
- `agent/runner.py`: the flow above, events to the bubble.
- `agent/desktop.py`: other apps through agent-desktop (finding the program,
  matching app names, finding controls, a step for real, seeing an app).
- `agent/app_steps.py`: the step-by-step loop in an app.
- `agent/app_memory.py`: what worked in each app, replaying it, and recipes with a blank.
- `agent/reflex.py`: the small model's calls for a short request, with recipes.
- `agent/skills.py` and `agent/skills/`: how each app works, written once.
- `agent/known.py`: requests rated once, run again with no AI call.
- `llm/images.py`: pictures in a request, for every provider.
- `platform/*/files.py`: Recycle Bin (`SHFileOperationW` on Windows), Start-menu
  apps, opening the Recycle Bin; macOS stubs.
- Hooks: `state_manager` (sources, hand-off, no retry when the AI takes it),
  `voice_commands` and `services/commands` (`script` and `agent` actions),
  `commands.defaults.yaml` ("undo last action"), bridge, `bar.js`, the
  Commands screen, schema and defaults.

## Testing

Unit tests on a temporary folder with canned scripts and no model: every
action in rehearsal and for real, never overwriting, caps, executables
refused; the code check with escape attempts (`__class__`, `getattr`, `open`,
`eval`, `import`, a ten-million-step loop); danger levels; replay skipping a
vanished file; undo of each operation; signatures and the third-time offer;
the runner with fake models (not understood, mismatch, approval granted,
refused, timed out); the hook (generic "Hey Koli" never reaches the AI, a
fixed command still wins). Then a live run with Luna, then your real test.
