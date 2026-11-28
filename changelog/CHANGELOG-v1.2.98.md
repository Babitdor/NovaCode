# v1.2.98 — Fewer blind retries: undefined arguments and pending resources

**Released 2026-11-28** · PyPI `novacode-cli==1.2.98` · tag `v1.2.98`

Two failure classes from a live session, each fixed at the source rather than
by rewording the prompt.

## Fix: undefined tool arguments are refused at the bridge

`JSON.stringify` **silently drops** undefined values, so

```js
const missing = undefined;
await tools.call('read_file', {file_path: missing, offset: 0});
```

reached the host as `{offset: 0}`. The key vanished *before* schema
validation, so nothing flagged it and the tool later crashed deep inside with
`TypeError: cannot read property 'trim' of undefined` — an error that points at
the tool's internals, not at the model's mistake.

`tools.call` and `mcp.call` now check their argument object at the call site
and refuse it by name:

```
tools.call was called with undefined argument: file_path.
The value is probably a variable from an earlier eval; read it first
or pass it inline.
```

The call never reaches the host, so there is nothing to undo.

## Fix: recovery hints that match the failure

Every tool failure previously landed in one `tool_error` bucket and returned
the same "completed side effects remain in place" boilerplate — misleading for
a read-only mistake and useless for deciding what to do next. Two classes now
get a specific hint:

- **A result that does not exist yet** — a CI run, job, deployment or build
  still in progress. Retrying immediately fails identically, so the hint says
  to use the platform's wait/`--watch` form, or poll with a bounded
  `await sleep(ms)`, and only fetch logs after completion.
- **An undefined argument** — usually a variable from a previous eval. The hint
  says to read the value first or pass it inline, and not to retry the
  identical call.

Both match on the error text, so they work whichever CLI produced it.

## Fix: a failed edit explains itself

A live `edit_file` failed on a long single-line `old_string` for an inline
arrow function that the file wraps across several lines. Two things went wrong:

- The upstream error echoes the **entire** `old_string` back — 111 characters
  of one line with no indication of what to change.
- Nova's recovery hint required one file line to contain the whole first line
  of `old_string`, which a flattened multi-line fragment can never satisfy, so
  the hint **never fired**.

The hint now distinguishes the actual causes:

| Situation | What the model is told |
|---|---|
| `old_string` contains `…` or `...` | it was copied from **truncated output** — re-read the region and copy it verbatim |
| Long/reformatted fragment | the **actual line** where the edit region starts, with the byte-for-byte reminder and "edit a shorter unique fragment" |
| Nothing similar in the file | say so, and suggest `grep` for a distinctive fragment — rather than pointing at a generic word like `function` |

Escape sequences are not mistaken for truncation: spread (`[...a, ...b]`),
optional access (`obj?.value`) and `join(".")` all still rank as normal text.

## Tests

`tests/test_dispatch_failure_hints.py` and
`tests/test_edit_failure_feedback.py`: pending-resource phrasings, the bridge
guard (undefined argument → zero dispatches, defined → dispatch), the three
edit-miss shapes above, and the ellipsis false-positive cases.
