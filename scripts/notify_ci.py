#!/usr/bin/env python3
# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Send the CI status notice as a rich message through Kurigram."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from dotenv import find_dotenv, load_dotenv  # noqa: E402
from pyrogram import Client  # noqa: E402

from tcbot.modules.helper.rich.block import html_message  # noqa: E402
from tcbot.modules.helper.rich.formats import heading, paragraph  # noqa: E402
from tcbot.modules.helper.rich.link import link  # noqa: E402
from tcbot.modules.helper.rich.send_msg import send_rich  # noqa: E402

# * Local runs keep their credentials in config.env like the other operator
# * scripts. CI injects the same names as real environment variables, which
# * load_dotenv leaves untouched.
load_dotenv(find_dotenv("config.env") or find_dotenv(".env"))


async def _notify() -> int:
    """Send one rich status message to the configured owner.

    Returns 0 when the notice was sent or deliberately skipped because
    credentials are absent (fork runs), and 1 when credentials exist but
    sending failed, so a broken secret cannot hide behind a green step.
    """
    token = os.getenv("BOT_TOKEN", "")
    owner = os.getenv("OWNER_ID", "")
    api_id = os.getenv("API_ID", "")
    api_hash = os.getenv("API_HASH", "")
    run_url = os.getenv("CI_RUN_URL", "")
    if not all((token, owner, api_id, api_hash)) or token.startswith("test:"):
        missing = [
            name
            for name, value in (
                ("BOT_TOKEN", token),
                ("OWNER_ID", owner),
                ("API_ID", api_id),
                ("API_HASH", api_hash),
            )
            if not value
        ]
        if missing:
            print(
                f"::warning::CI notification skipped; missing {', '.join(missing)}",
                file=sys.stderr,
            )
        return 0
    try:
        receiver = int(owner)
        payload = html_message(
            heading("Dependency Update"),
            paragraph("Dependencies updated"),
            paragraph("Result: PR created"),
            link("View workflow", run_url) if run_url else "",
        )
        async with Client(
            "tcbot-ci-notify",
            api_id=int(api_id),
            api_hash=api_hash,
            bot_token=token,
            in_memory=True,
            no_updates=True,
        ) as client:
            await send_rich(client, receiver, payload)
    except Exception as exc:
        # * Never print the token or the raw exception text: either can carry
        # * a credential-bearing URL from the transport.
        print(f"CI notification failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_notify()))
