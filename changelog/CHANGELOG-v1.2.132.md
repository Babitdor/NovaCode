# v1.2.132 — The /remote dialog's QR code pairs

**Released 2026-12-11** · PyPI `novacode-cli==1.2.132` · tag `v1.2.132`

## Fixed

- **Starting the phone from the `/remote` dialog now gives a QR code that pairs.** The dialog draws its QR code from the pairing link it reads back out of the command's printed text, and a long link was folded across several lines there, so the code held only the first piece and the NovaConnect app could not pair with it. The link is now printed as one line (your terminal still wraps it on screen). `/remote start mobile` typed as a command was never affected.

## Install

```bash
uv tool upgrade novacode-cli
```
