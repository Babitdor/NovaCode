# v1.2.99 — A refused write no longer claims completed side effects

**Released 2026-11-29** · PyPI `novacode-cli==1.2.99` · tag `v1.2.99`

## Fix: the recovery hint told the model to verify state it never changed

After a failed snippet, the Code Mode recovery hint asked whether any
dispatched call *could* write:

```python
any(step["tool_name"] in _SIDE_EFFECT_TOOLS for step in outcomes if step["dispatched"])
```

`edit_file` is a writing tool, so **any** failure of it produced:

> Completed side effects remain in place. Resume unstarted work. Skip completed
> steps and verify the state of any interrupted operation before repeating it.

That is wrong for the most common edit failure of all — a refused edit whose
`old_string` never matched. The file is byte-identical; nothing was written.
The model was being sent to re-read a file it had never touched, and invited to
re-apply work that had already failed.

Failures that provably wrote nothing are now recognized by their message, and
the hint distinguishes all three cases:

| Failure | Hint |
|---|---|
| `edit_file` refused — string not found / did not match / no changes to make | "the dispatched writes were refused before changing anything — no state changed. Fix the reported error and retry." |
| A write that may have landed — permission denied, I/O error mid-write | unchanged conservative warning: completed side effects remain in place |
| Reads only | "the dispatched calls were reads — no state changed" |

The conservative warning is kept wherever a write *could* have landed; only the
provably-refused cases are downgraded. Refused writes are also no longer
described as "reads".

## Tests

`tests/test_dispatch_failure_hints.py` — a refused edit must not claim side
effects, a write that may have landed must keep the warning, and the twelve
existing cases (pending-resource phrasings, undefined-argument hints, the JS
bridge guard) still pass.
