"""Independently runnable notification processor.

The API lifespan starts the same loop in-process. Run this module when the
processor should live apart from the HTTP API:

    python -m src.app.domain_events.worker

On Render Free the web service sleeps after inactivity, which pauses an
in-process worker and delays delivery until the next request wakes the API.
Use an always-on process when that delay is unacceptable.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal

from src.app.database import engine, init_db
from src.app.domain_events import dispatch

log = logging.getLogger(__name__)


async def run(stop=None):
    init_db()
    stop = stop or asyncio.Event()
    domain = asyncio.create_task(dispatch.run(stop, dispatch.make_engine(engine.url)))
    slack = None
    if os.getenv("FLOCKI_SLACK_KEY"):
        from src.app.slack import run_outbox
        slack = asyncio.create_task(run_outbox(stop))
    from src.app.telegram.processor import run as run_telegram_updates
    telegram = asyncio.create_task(run_telegram_updates(stop))
    from src.app.trello.worker import run as run_trello_sync
    trello = asyncio.create_task(run_trello_sync(stop))
    try:
        await stop.wait()
    finally:
        stop.set()
        await domain
        if slack:
            await slack
        await telegram
        await trello


def main():
    logging.basicConfig(level=logging.INFO)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop = asyncio.Event()

    def halt(*_):
        loop.call_soon_threadsafe(stop.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, halt)
    try:
        loop.run_until_complete(run(stop))
    finally:
        loop.close()


if __name__ == "__main__":
    main()
