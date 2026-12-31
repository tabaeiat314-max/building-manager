"""Bale polling alternative to the webhook (no public HTTPS needed).

Run beside the app, e.g. as a second process / systemd service:

    .venv/bin/python -m scripts.bale_poll

It long-polls getUpdates with the bot token from env or in-app DB settings and
feeds every update to the same handler as POST /api/bale/webhook
(link-code `/start <code>` binding). Use EITHER webhook OR polling,
not both (Bale delivers each update once).
"""
import asyncio
import logging

from app.core.database import SessionLocal
from app.services import bale_service, otp_delivery

log = logging.getLogger("building.bale_poll")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    offset = None
    log.info("Bale polling started (Ctrl+C to stop)")
    while True:
        try:
            async with SessionLocal() as db:
                updates = await otp_delivery.bale_get_updates(
                    offset=offset, db=db)
        except Exception:
            log.exception("getUpdates failed; retrying in 5s")
            await asyncio.sleep(5)
            continue
        for update in updates:
            offset = update.get("update_id", offset)
            if offset is not None:
                offset += 1
            try:
                async with SessionLocal() as db:
                    result = await bale_service.handle_update(db, update)
                log.info("update handled: %s", result.get("action"))
            except Exception:
                log.exception("handling Bale update failed")


if __name__ == "__main__":
    asyncio.run(main())
