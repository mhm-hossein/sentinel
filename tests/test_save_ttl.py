"""Load the module under test directly from its file path.

``save/`` in this repository is a package with heavy imports, so the tests load
``save/ttl.py`` by path with the project packages stubbed in ``sys.modules``.
This keeps the suite runnable without a Telegram session or a database.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
from typing import Optional

import pytest


def _install_stubs() -> None:
    """Stub the project packages that ``save/ttl.py`` imports."""
    if "core.store" in sys.modules:
        return

    core = types.ModuleType("core")
    core_store = types.ModuleType("core.store")

    class _SharedStore:  # pragma: no cover - typing stub only
        pass

    core_store.SharedStore = _SharedStore
    core.store = core_store

    save_pkg = types.ModuleType("save")
    save_pkg.__path__ = []

    saver_mod = types.ModuleType("save.saver")

    class _MessageSaver:  # pragma: no cover - typing stub only
        pass

    class _SaveResult:
        def __init__(self, saved: int = 0, failed: int = 0, note: str = "") -> None:
            self.saved, self.failed, self.note = saved, failed, note

    saver_mod.MessageSaver = _MessageSaver
    saver_mod.SaveResult = _SaveResult

    sys.modules["core"] = core
    sys.modules["core.store"] = core_store
    sys.modules["save"] = save_pkg
    sys.modules["save.saver"] = saver_mod


_install_stubs()

_SPEC = importlib.util.spec_from_file_location(
    "save.ttl", str(pathlib.Path(__file__).parent / "save" / "ttl.py")
)
ttl = importlib.util.module_from_spec(_SPEC)
sys.modules["save.ttl"] = ttl
_SPEC.loader.exec_module(ttl)

COUNTER_TTL_SAVED = ttl.COUNTER_TTL_SAVED
SETTING_TTL_AUTOSAVE = ttl.SETTING_TTL_AUTOSAVE
TtlAutoSaver = ttl.TtlAutoSaver
media_ttl = ttl.media_ttl


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class FakeMedia:
    def __init__(self, ttl: Optional[int]) -> None:
        if ttl is not None:
            self.ttl_seconds = ttl


class FakeMessage:
    def __init__(self, *, ttl: Optional[int] = 30, grouped_id: int = 0, mid: int = 1) -> None:
        self.media = FakeMedia(ttl)
        self.grouped_id = grouped_id
        self.id = mid


class FakeResult:
    def __init__(self, saved: int = 1, failed: int = 0, note: str = "") -> None:
        self.saved, self.failed, self.note = saved, failed, note


class FakeSaver:
    def __init__(self, result: Optional[FakeResult] = None) -> None:
        self.saved: list = []
        self._result = result or FakeResult()

    async def save_single(self, message):
        self.saved.append(message)
        return self._result


class FakeStore:
    def __init__(self, values: Optional[dict] = None) -> None:
        self.values: dict = dict(values or {})
        self.counters: dict = {}

    async def get_bool(self, key, default=False):
        return bool(self.values.get(key, default))

    async def set_bool(self, key, value):
        self.values[key] = bool(value)

    async def incr(self, key, amount=1):
        self.counters[key] = self.counters.get(key, 0) + amount


class FakeClient:
    def __init__(self) -> None:
        self.handlers: list = []

    def add_event_handler(self, handler, event_builder=None) -> None:
        self.handlers.append((handler, event_builder))


class FakeEvent:
    def __init__(self, message=None, *, out=False, match=None) -> None:
        self.message = message
        self.out = out
        self.edits: list = []
        self.pattern_match = types.SimpleNamespace(group=lambda i: match)

    async def edit(self, text, link_preview=False):
        self.edits.append(text)


def _build(store=None, saver=None):
    client = FakeClient()
    saver = saver or FakeSaver()
    store = store or FakeStore()
    return TtlAutoSaver(client, saver, store), client, saver, store


# --------------------------------------------------------------------------- #
# media_ttl
# --------------------------------------------------------------------------- #
def test_media_ttl_reads_media_value():
    assert media_ttl(FakeMessage(ttl=45)) == 45


def test_media_ttl_zero_for_plain_message():
    assert media_ttl(FakeMessage(ttl=None)) == 0


def test_media_ttl_tolerates_garbage():
    message = FakeMessage(ttl=None)
    message.media.ttl_seconds = "not-a-number"
    assert media_ttl(message) == 0


def test_media_ttl_without_media():
    message = FakeMessage(ttl=None)
    message.media = None
    assert media_ttl(message) == 0


# --------------------------------------------------------------------------- #
# Capture behaviour
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_enabled_by_default_and_saves_ttl_media():
    autosaver, _, saver, store = _build()
    await autosaver.start()

    await autosaver._on_ttl_media(FakeEvent(FakeMessage(ttl=30)))

    assert len(saver.saved) == 1
    assert store.counters[COUNTER_TTL_SAVED] == 1


@pytest.mark.asyncio
async def test_plain_media_is_ignored():
    autosaver, _, saver, store = _build()
    await autosaver.start()

    await autosaver._on_ttl_media(FakeEvent(FakeMessage(ttl=None)))

    assert saver.saved == []
    assert COUNTER_TTL_SAVED not in store.counters


@pytest.mark.asyncio
async def test_disabled_skips_everything():
    autosaver, _, saver, _ = _build(FakeStore({SETTING_TTL_AUTOSAVE: False}))
    await autosaver.start()

    await autosaver._on_ttl_media(FakeEvent(FakeMessage(ttl=30)))

    assert saver.saved == []


@pytest.mark.asyncio
async def test_album_is_saved_once():
    autosaver, _, saver, _ = _build()
    await autosaver.start()

    for mid in (10, 11, 12):
        await autosaver._on_ttl_media(
            FakeEvent(FakeMessage(ttl=30, grouped_id=777, mid=mid))
        )

    assert len(saver.saved) == 1


@pytest.mark.asyncio
async def test_saver_failure_is_not_counted():
    autosaver, _, _, store = _build(saver=FakeSaver(FakeResult(saved=0, note="gone")))
    await autosaver.start()

    await autosaver._on_ttl_media(FakeEvent(FakeMessage(ttl=30)))

    assert COUNTER_TTL_SAVED not in store.counters


# --------------------------------------------------------------------------- #
# Toggle command
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_toggle_off_persists_and_stops_saving():
    autosaver, _, saver, store = _build()
    await autosaver.start()

    await autosaver._on_toggle(FakeEvent(out=True, match="off"))
    assert store.values[SETTING_TTL_AUTOSAVE] is False

    await autosaver._on_ttl_media(FakeEvent(FakeMessage(ttl=30)))
    assert saver.saved == []


@pytest.mark.asyncio
async def test_toggle_on_resumes_saving():
    autosaver, _, saver, store = _build(FakeStore({SETTING_TTL_AUTOSAVE: False}))
    await autosaver.start()

    await autosaver._on_toggle(FakeEvent(out=True, match="on"))
    assert store.values[SETTING_TTL_AUTOSAVE] is True

    await autosaver._on_ttl_media(FakeEvent(FakeMessage(ttl=30)))
    assert len(saver.saved) == 1


@pytest.mark.asyncio
async def test_status_reports_state():
    autosaver, _, _, _ = _build()
    await autosaver.start()

    event = FakeEvent(out=True, match=None)
    await autosaver._on_toggle(event)

    assert event.edits and "on" in event.edits[0]


def test_register_attaches_both_handlers():
    autosaver, client, _, _ = _build()
    autosaver.register()
    assert len(client.handlers) == 2