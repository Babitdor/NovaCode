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

## Tests

`tests/test_dispatch_failure_hints.py`: ten cases covering five
pending-resource phrasings, the side-effect hint still applying to ordinary
failures, and both halves of the bridge guard — an undefined argument produces
**zero dispatches** with the argument named, while a defined one still goes
through.
