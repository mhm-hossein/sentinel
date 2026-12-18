"""Auto-save self-destructing (TTL) media into Saved Messages.

Telegram's disappearing photos and videos carry a ``ttl_seconds`` value on
their media. Once that timer runs out the media is gone for good: a normal
``.save`` cannot help because the message has to be saved *while it is alive*.

This module watches incoming messages and, when the owner has auto-save
enabled, hands every TTL message to the existing :class:`MessageSaver` so it is
downloaded, re-uploaded to Saved Messages and annotated with the usual source
footer. The toggle is persisted in the shared store, so a restart does not
silently turn the feature off.

Control it with::

    .save ttl on      enable auto-save for self-destructing media
    .save ttl off     disable it
    .save ttl         show the current state (same as ``.save ttl status``)
"""

from __future__ import annotations

import logging
import re

from telethon import TelegramClient, events
from telethon.tl.custom import Message

from core.store import SharedStore

from .saver import MessageSaver, SaveResult

logger = logging.getLogger("sentinel.save.ttl")

#: Shared-store key holding the persisted on/off flag.
SETTING_TTL_AUTOSAVE = "save_ttl_autosave"

#: Shared-store counter incremented for every auto-saved TTL message.
COUNTER_TTL_SAVED = "ttl_media_saved"

#: How many album ids to remember so a media group is saved only once.
_MAX_SEEN_GROUPS = 64


def media_ttl(message: Message) -> int:
    """Return the self-destruct timer of a message in seconds.

    Telethon exposes the timer on the media object (``MessageMediaPhoto`` /
    ``MessageMediaDocument``). Some layers also surface it on the message, so
    both are checked.

    Args:
        message: The message to inspect.

    Returns:
        The TTL in seconds, or ``0`` when the message is not self-destructing.
    """
    media = getattr(message, "media", None)
    ttl = getattr(media, "ttl_seconds", None)
    if ttl is None:
        ttl = getattr(message, "ttl_seconds", None)
    try:
        return int(ttl or 0)
    except (TypeError, ValueError):
        return 0


class TtlAutoSaver:
    """Watch incoming messages and save self-destructing media.

    The class owns both the capture handler and the ``.save ttl`` command, and
    keeps the enabled flag in :class:`SharedStore` so it survives restarts.
    """

    def __init__(
        self,
        client: TelegramClient,
        saver: MessageSaver,
        store: SharedStore,
        *,
        prefix: str = ".",
    ) -> None:
        """Initialise the auto-saver.

        Args:
            client: The Telethon client.
            saver: The message saver used to re-upload media.
            store: Shared store (persisted toggle and counter).
            prefix: Command prefix (default ``"."``).
        """
        self._client = client
        self._saver = saver
        self._store = store
        self._prefix = prefix
        self._enabled = False
        self._seen_groups: list[int] = []

    async def start(self) -> None:
        """Load the persisted toggle from the shared store."""
        self._enabled = await self._store.get_bool(SETTING_TTL_AUTOSAVE, True)
        logger.info(
            "TTL auto-save %s", "enabled" if self._enabled else "disabled"
        )

    def register(self) -> None:
        """Attach the capture handler and the ``.save ttl`` command."""
        self._client.add_event_handler(
            self._on_ttl_media, events.NewMessage(incoming=True)
        )
        p = re.escape(self._prefix)
        self._client.add_event_handler(
            self._on_toggle,
            events.NewMessage(
                outgoing=True, pattern=rf"(?i)^{p}save\s+ttl(?:\s+(on|off|status))?$"
            ),
        )
        logger.info("TTL auto-save handler registered (prefix=%r)", self._prefix)

    # ------------------------------------------------------------------ #
    # Capture
    # ------------------------------------------------------------------ #
    async def _on_ttl_media(self, event: events.NewMessage.Event) -> None:
        """Save an incoming message when it is self-destructing media."""
        try:
            if not self._enabled:
                return
            message = event.message
            if media_ttl(message) <= 0:
                return

            # An album arrives as one event per item; the saver re-uploads the
            # whole group in a single pass, so only act on the first item seen.
            group = int(getattr(message, "grouped_id", 0) or 0)
            if group:
                if group in self._seen_groups:
                    return
                self._seen_groups.append(group)
                if len(self._seen_groups) > _MAX_SEEN_GROUPS:
                    del self._seen_groups[0]

            result: SaveResult = await self._saver.save_single(message)
            if result.saved:
                await self._store.incr(COUNTER_TTL_SAVED, result.saved)
                logger.info(
                    "Auto-saved %d TTL item(s) from message %s",
                    result.saved,
                    getattr(message, "id", "?"),
                )
            elif result.note:
                logger.debug("TTL save skipped: %s", result.note)
        except Exception:  # noqa: BLE001 - a capture must never crash the bot
            logger.exception("TTL auto-save failed")

    # ------------------------------------------------------------------ #
    # Toggle command
    # ------------------------------------------------------------------ #
    async def _on_toggle(self, event: events.NewMessage.Event) -> None:
        """Handle ``.save ttl [on|off|status]``."""
        if not event.out:
            return
        try:
            action = (event.pattern_match.group(1) or "status").lower()
            if action == "on":
                await self._set_enabled(True)
                await self._edit(event, "✓ TTL auto-save enabled")
            elif action == "off":
                await self._set_enabled(False)
                await self._edit(event, "✓ TTL auto-save disabled")
            else:
                await self._edit(event, self._status_text())
        except Exception:  # noqa: BLE001 - the command must never crash the bot
            logger.exception("TTL toggle failed")

    async def _set_enabled(self, value: bool) -> None:
        """Persist and apply a new toggle value."""
        self._enabled = value
        await self._store.set_bool(SETTING_TTL_AUTOSAVE, value)

    def _status_text(self) -> str:
        """Render the current state as a one-line status message."""
        saved = "on" if self._enabled else "off"
        return (
            f"TTL auto-save: {saved}\n"
            ".save ttl on    enable\n"
            ".save ttl off   disable"
        )

    async def _edit(self, event: events.NewMessage.Event, text: str) -> None:
        """Edit the command message, swallowing edit errors."""
        try:
            await event.edit(text, link_preview=False)
        except Exception:  # noqa: BLE001 - editing is best-effort
            logger.debug("Failed to edit .save ttl message")