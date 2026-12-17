# The conversation with the agent

*2026-11-06. `agent/chat.py`, `agent/inbox.py`, the wake listener's `CHAT` state, the window
`ui/web/agent.html` and `js/agent.js`. The owner described the flow and left the
rest to these decisions.*

## Why

After a command ran, the bubble said "Anything else?" and listened 5 seconds,
but what you said then could only run a fixed command: it never reached the AI,
and a miss said nothing. On 2026-11-06 "music" ran, then "open download folder"
matched no command (the command is "open downloads") and was dropped without a
word.

## How it goes

| You say | What happens |
|---|---|
| Your wake word and a fixed command ("music") | It runs, as before. "Anything else?" for `follow_up_seconds` |
| Anything in those seconds | The conversation opens: a floating window, bottom right |
| Your wake word and something no command matches | The AI takes it, and the conversation opens |
| The command hotkey and something the AI takes | The conversation opens too |
| In the conversation, anything | No wake word: a fixed command if one matches, otherwise the AI |
| Quiet for `wake_word.chat_silence_seconds` (20) | It closes. The time doesn't run while the AI works or waits for your answer |
| × in the window, or saying only a stop phrase: "stop", "stop doing that", "wait", "hold on", "enough", "never mind", "that's all" (or עצור, תעצרי, די, מספיק, חכי, בטל) | It closes, and an AI action still running stops at once. "Stop the music" is a command, not a stop |
| Esc (the Cancel hotkey) while the AI works | Her request stops at once, as the window's Cancel does; the conversation stays open |
| Anything else while the AI works | Her request stops, and yours runs; joined with hers when she had changed nothing yet |

## Decisions

- **Only with your own wake word.** The conversation hears whoever talks, so each
  sentence must sound like you, checked like your wake word. With "Hey Koli",
  which anyone can say, follow-ups stay media keys only and no conversation opens
  by voice.
- **A sentence ends at a 1.5 s pause** (`CHAT_END_S`), shorter than a first
  command's 2 s: you're replying.
- **The window keeps the time**, not the listener: the listener follows
  `ChatSession.is_open()`. Dictating meanwhile pauses the listening; it comes back
  while the window is open.
- **It shows** what you said, what Koli did (done, failed, didn't understand),
  the AI's questions, a status line while it works, and Approve and Cancel. The
  bubble stays quiet meanwhile. The window is hidden from screen sharing.
- **Command phrases ignore plurals**: "open download folder" runs "open downloads".
- **The music goes down while it is open**, to your dictation level
  (`audio.lower_volume`), never paused, and back up when it closes. On 2026-11-08 a
  song playing on Spotify reached the AI as "Scabibar" and "A Morte".
- **You can talk while she works** (2026-12-16, `agent/inbox.py`). A request
  runs on a worker thread of its own, so the listener goes straight back to
  hearing you (same rules: your voice, no wake word while the window is open).
  What you say then:
  - only a stop phrase (`STOP_PHRASES` in `agent/chat.py`: "stop", "stop doing
    that", "wait", "hold on", "enough", "never mind", עצור, תעצרי, די, מספיק,
    חכי, בטל…): the request stops at once, and nothing you said meanwhile
    starts. The whole message must be the phrase, with only filler ("please",
    "the task") and your wake word around it, so "stop the music" stays a
    request. On 2026-12-17 "Viaset, stop doing that" was taken as a new request
    and waited 113 s behind a drawing;
  - a fixed command ("music"): it runs, and she goes on with her request; a
    saved AI command (or "undo last action") stops her request and runs after
    it, alone, since it needs the agent she is using;
  - anything else: the request is stopped, then your message runs. When the
    stopped request had changed nothing yet (bringing up a window or opening an
    address doesn't count), the two become one request, "open sketch in
    chrome. no, in edge", so you can correct or extend it. When it had already
    written, sent or changed something, your message is a request of its own;
    her 30-minute memory of the conversation gives it the context. The window
    says "Stopped: … · now: …", and the log has one line saying what was
    stopped, whether it had done anything, and what runs next;
  - several messages before the next request starts are joined in order.
  Two requests never run at once: the next waits for the stopped one to end,
  and after 5 s the window says "Still stopping the last request…" (rare now,
  see the next point).
- **A stop lands at once** (2026-12-17). The Cancel no longer waits for what is
  running:
  - a model call (the writer, the reviewer, the quick-actions model, each round
    in an app) runs on a thread of its own; at a Cancel it is left to finish in
    the background, its answer unused (`runner.cancellable`);
  - the agent-desktop program running a step is killed where it is, a drawing
    mid-line too, and no call starts after it. A killed call that sent real
    mouse input lets go of any mouse button still down
    (`platform/*/keyboard.py release_mouse_buttons`), so your next move doesn't
    draw. The step ends "cancelled" with what it managed ("8 of 40 lines
    drawn"), counts as a change (never redone or joined), and the window says
    "Stopped after: …";
  - in a plan's real run, no step starts after the Cancel.
- **Esc stops her** when there is no recording, bubble or waiting send for it
  to cancel first. Her own key presses through agent-desktop are real keys to
  the hotkey library, which reads the keyboard's state and can't tell who
  pressed them: while she is pressing keys and 0.5 s after, Esc is taken for
  hers and ignored (`desktop.keys_sent_recently`). Drawing and typing don't
  count, so an Esc during a drawing always stops it.
- **Her question or password comes first.** From the moment she asks until she
  has your answer, your password (between its tries too) or your click, the
  listener hears nothing for the conversation (`AgentRunner.waiting_for_you`):
  what you say is that answer, never a new message. Cancel in the window still
  stops her.
- **Dictation waits while she works**, as before: a dictation would type into
  the app she is working in. Noise Whisper wasn't sure of never stops her.
- **Not in this version:** typing in the window, moving it to a remembered place,
  and a conversation in a meeting (the wake word doesn't listen during one).
