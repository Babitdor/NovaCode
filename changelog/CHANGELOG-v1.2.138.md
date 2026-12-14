# v1.2.138 — Phone notifications say what kind of request it is

**Released 2026-12-14** · PyPI `novacode-cli==1.2.138` · tag `v1.2.138`

## Changed

- **A notification on the NovaConnect app names the request.** An approval used to arrive as "Approval needed". It now says what kind of action is asked for: "Approve: run a command", "Approve: change files", "Approve: open a web page" or, for several at once, "Approve: run a command, change files +2 more". A plan says "Plan ready for review", a question "Question for you", and a finished or failed session "Task finished" or "Task failed". The body names the session and where it runs ("Fix login · NovaCode").
- **Updates are quieter than requests.** A finished or failed session now goes to its own Android channel ("Task updates") at normal priority, while approvals, questions and plans stay on the loud one ("Needs you"). You can mute one in the phone's notification settings and keep the other. Needs NovaConnect 1.6.0 on the phone; an older app puts updates on its default channel.
- **Nothing about the request itself is sent.** A notification crosses Expo's push servers, so it carries the type and the kind of action, never the command, the file path, the plan or the question.

## Install

```bash
uv tool upgrade novacode-cli
```
