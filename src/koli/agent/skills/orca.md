---
name: Orca
apps: [orca]
---
Orca is the app where the person works with coding agents. Each agent is a chat or a terminal in its own tab, inside
a workspace (a git worktree). The tab carries the name of its session and its workspace.
- To tell an agent something, use the screen: window("Orca"), then write(the person's words), then send().
  The message goes to the tab that is open. To reach a different agent, bring up that tab first, by its name in the
  tab strip or the list on the side, and look at the window before writing.
- The message box of a chat is the text field at the bottom of the chat tab. When write() goes nowhere, click the
  field first.
- Orca's command line can send a message (orca agent send), but only with a session id like
  "orca_session_id:<uuid>", which only "orca agent list" shows. Koli can't know that id and a script can't read the
  list, so don't use the command line to send. Terminal agents are refused by it anyway.
- Never write into a terminal tab unless the person says to: a line there runs as a command.
