# v1.2.95 — The eval tool self-heals parse failures

**Released 2026-11-27** · PyPI `novacode-cli==1.2.95` · tag `v1.2.95`

## Fix: eval parse failures retry once with a wrapper

Eval snippets run as bare QuickJS scripts, so two whole classes of model
errors are **parse-time failures that never executed anything** — safe to
retry mechanically:

- A `return` statement or a leading statement is illegal in a bare script but
  legal inside a function body (the trace's "Expected a semicolon",
  "Unexpected token", "Unexpected token 'const'" failures).
- A top-level declaration collides with one that persisted from an earlier
  eval in the same thread (the "redeclaration of 'r'" failure) — a block
  scopes it.

On either error the runtime now retries the snippet exactly once — wrapped in
an async IIFE for the first class, block-scoped for the second — and surfaces
the retry in the log (`eval_retry:iife` / `eval_retry:block-scoped`). Both
failures from the analyzed session now resolve into working calls instead of
failed evals.
