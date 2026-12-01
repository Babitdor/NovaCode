# v1.2.114 — /update downloads first, no hang after a reboot, and a launch animation

**Released 2026-12-01** · PyPI `novacode-cli==1.2.114` · tag `v1.2.114`

## /update downloads first, then asks to restart

`/update` now works the way OpenCode's does:

1. It checks for a release and, if there is one, downloads it in the background.
   Keep working; a notice says when it starts.
2. When the download is done it asks: **Restart now** (install it and reopen
   this session), **What's new**, or **Later**. "Later" keeps the download, and
   the next `/update` goes straight to the question.
3. The restart saves the session, installs from the download and reopens the
   session where it was, continuing a turn it had to stop.

The download installs the release into a throwaway uv tool folder, with the
same extras and Python as yours, which fills uv's cache; the running Nova is
not touched. On the test machine the restart then took about 13–20 seconds,
almost all of it compiling bytecode, with no download. Installations that
are not uv tools (a checkout, pip, a Git requirement) download at the restart
as before.

## No more hang on the first launch after a reboot

On the first `nova` after restarting the PC, the launch could stop at the
boot screen and never continue, until it was run again in a new terminal.

The cause: while building the agent, Nova asks `ollama` about the model. Right
after a reboot the Ollama server is not running yet, so the Ollama CLI starts
the Ollama app, which inherits the CLI's output. On Windows,
`subprocess.run(timeout=3)` then waits for that output to close, which means
until the Ollama app exits: in a test, a 2-second timeout returned after 40
seconds, and with the Ollama app it never returns. A second launch worked
because the server was up by then.

- Every `ollama` call now goes through `run_bounded`, which sends output to
  temporary files instead of pipes and kills the command at its timeout.
- If the agent build ever runs past 30 seconds again, every thread's stack is
  written to `~/.nova/logs/startup-stall.log`, so the cause has a name.

## A launch animation

While the runtime loads, `nova` now shows two comets orbiting the **N O V A**
wordmark on a faint track, a shimmer across the letters and the elapsed time,
then hands over to the boot screen. Only on an interactive terminal; never in
headless, pipe or `--print` runs.

## Verified

- New tests: the bounded helper (a grandchild holding the output can no longer
  stretch the timeout), the stall dump and its cancellation, the animation's
  frames, the download (receipt extras and Python, scratch folders, failures,
  other installation kinds), and `/update`'s download-then-ask flow.
- Real uv: installing 1.2.113 into scratch tool folders worked; an upgrade from
  1.2.112 with the cache filled prepared the package in 6 ms and spent 9.8 s
  compiling bytecode.
- The Ollama, update, startup and remote test files pass.

Not verified: a real reboot. The hang was reproduced with a stand-in for the
Ollama CLI, and the startup log of the hung launch stops exactly at the agent
build.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
