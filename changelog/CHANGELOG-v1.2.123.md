# v1.2.123 — bash on Windows is Git Bash, not WSL

**Released 2026-12-08** · PyPI `novacode-cli==1.2.123` · tag `v1.2.123`

## Fix

- **The `bash` tool now prefers Git Bash on Windows.** Nova used the first `bash` on `PATH`. On many machines System32 comes first, and `C:\Windows\System32\bash.exe` is the WSL launcher. There, `C:/Users/...` is a relative path, so a command that wrote to a Windows path created a folder named `C:` inside the working directory, and the agent reported a file that Windows could not find. WSL's `/tmp` is also cleared whenever WSL shuts down between commands, so files built in steps there lost their earlier parts. Commands also timed out (`HCS_E_CONNECTION_TIMEOUT`) and their output came back as UTF-16, spaced out letter by letter.
- Nova now looks for Git Bash next to `git` and in the standard Git install folders (`Program Files`, `Program Files (x86)`, `%LOCALAPPDATA%\Programs`). WSL is used only when no Git Bash is installed. This matters most in Freehand mode, where `bash` is the only tool, but it applies to the `bash` tool in every mode.

If an earlier session "created" a file that you can't find, look for a folder named `C` (shown as `C` followed by a private-use character, where WSL stored the `:`) in the folder Nova was started from.

## Verified

- `tests/test_shell_middleware.py`: a new test puts the WSL launcher first on `PATH` and checks that Git Bash is chosen, with WSL as the fallback when Git Bash is missing. The shell and Freehand suites pass (16).
- A live Freehand session on Windows wrote a page to an absolute `C:/...` path, building it in `/tmp` in two steps. The file landed at the Windows path, `uname -s` in it reads MINGW (Git Bash), and no stray `C:` folder was created.

## Not verified

- Machines where Git is installed somewhere other than next to `git` on `PATH` or in the standard folders.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
