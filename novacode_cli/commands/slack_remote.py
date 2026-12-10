"""``/remote start slack``: connect a Slack app over Socket Mode."""

from __future__ import annotations

import os
import re
import shlex

USAGE = (
    "Usage: /remote start slack --bot-token xoxb-… --app-token xapp-… "
    "--channel CHANNEL_ID [--user-id YOUR_SLACK_USER_ID]"
)


def valid_slack_id(value: object) -> bool:
    """Slack channel and user IDs (C…, D…, G…, U…, W…); never command fragments."""
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Z][A-Z0-9]{2,20}", value))


async def handle_slack_remote(args: str, state, manager, console) -> bool:  # noqa: ANN001, ARG001
    """Handle ``start slack``; False when ``args`` is something else."""
    from novacode_cli.remote.config import async_load_remote_config, async_save_remote_config

    if not re.match(r"start\s+slack(?:\s|$)", args, re.IGNORECASE):
        return False
    try:
        tokens = shlex.split(args)[2:]
    except ValueError:
        console.print("Invalid Slack options; check quoted values.")
        return True
    options = {}
    while tokens:
        key = tokens.pop(0)
        if key not in {"--bot-token", "--app-token", "--channel", "--user-id"} or not tokens:
            console.print(USAGE, markup=False)
            return True
        options[key] = tokens.pop(0)
    saved = (await async_load_remote_config()).get("slack", {})
    saved = saved if isinstance(saved, dict) else {}
    bot_token = (
        options.get("--bot-token") or saved.get("token") or os.environ.get("SLACK_BOT_TOKEN", "")
    )
    app_token = (
        options.get("--app-token")
        or saved.get("app_token")
        or os.environ.get("SLACK_APP_TOKEN", "")
    )
    channel = options.get("--channel") or saved.get("channel_id", "")
    if not bot_token or not app_token or not valid_slack_id(channel):
        console.print(USAGE, markup=False)
        console.print(
            "Create the app at https://api.slack.com/apps: enable Socket Mode, add bot scopes "
            "chat:write, channels:history, groups:history, im:history, and subscribe to "
            "message.channels, message.groups, message.im.",
            markup=False,
        )
        return True
    values: dict = {"token": bot_token, "app_token": app_token, "channel_id": channel}
    user = options.get("--user-id")
    if user is not None:
        if not valid_slack_id(user):
            console.print("Enter your Slack member ID (profile → ⋮ → Copy member ID).")
            return True
        stored = saved.get("allowed_user_ids", [])
        users = {str(u) for u in stored} if isinstance(stored, list) else set()
        values["allowed_user_ids"] = sorted(users | {user})
    await async_save_remote_config({"slack": values})
    console.print("Connecting to Slack…")
    ok, error = await manager.start_slack(bot_token, app_token, channel)
    if not ok:
        console.print("Slack error: " + error, markup=False)
        return True
    console.print(
        "Slack connected. Nova answers your messages in that channel and in DMs; "
        "use !stop, !approve … (Slack keeps / for itself).",
        markup=False,
    )
    if not values.get("allowed_user_ids") and not saved.get("allowed_user_ids"):
        console.print(
            "Nova answers only you: /remote start slack --user-id YOUR_MEMBER_ID", markup=False
        )
    return True
