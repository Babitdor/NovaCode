# v1.2.158 — Quiet memory recall and a learning gate that can pass

**Released 2026-12-28** · PyPI `novacode-cli==1.2.158` · tag `v1.2.158`

Memory lookups no longer print their internal JSON into replies, and learned skills can be approved automatically again.

## Fixed

- **Memory recall JSON in replies.** When the agent searched its memory, the lookup plan (`{"queries":…,"topics":…}`) and the ranking (`{"order":["m0","m1"]}`) could appear in the reply as if Nova had written them. Both internal calls are now kept out of the streamed answer.
- **Learning candidates almost never passed evaluation.** A review cites every failure from the work it reviewed, but the judge treated them all as failures the candidate had to fix. A skill that fixed one of six failures scored about 0.2 and failed. As a result, no proposal had been applied since 2026-11-29. The judge now scores a candidate on the failures it addresses. A pass still needs at least one addressed failure and no high-severity risk.

## Changed

- **`/evolution` says what auto approval covers.** The summary now notes that auto approval applies only to skills that pass evaluation, and that lessons always wait for `/learning review`.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,computer]"
```
