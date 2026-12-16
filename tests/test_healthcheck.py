"""Тесты детектора «глухоты»: якорь, планка, канонизация, лимит подряд."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
from telethon.tl.types import MessageService, PeerChannel

from bot.healthcheck import (
    HEALTH_EXIT_CODE,
    HealthState,
    probe_once,
    register_healthcheck,
    resolve_monitored,
    run_healthcheck,
)


class FakeMessage:
    def __init__(self, msg_id: int):
        self.id = msg_id
        self.date = datetime.now(UTC) - timedelta(seconds=60)


class FakeServiceMessage(MessageService):
    """Сервисное сообщение для isinstance-проверки; TLObject-инициализация не нужна."""

    def __init__(self, msg_id: int):
        self.id = msg_id
        self.date = datetime.now(UTC) - timedelta(seconds=60)


class FakeEvent:
    def __init__(self, chat_id: int, message: FakeMessage):
        self.chat_id = chat_id
        self.message = message


class FakeClient:
    """get_messages отдаёт приготовленные сообщения; dispatch имитирует событие."""

    def __init__(self):
        self.inbox: dict[int, list] = {}
        self.handlers: list = []
        self.rpc_fail = False
        self.entities: dict[int, object] = {}

    def add_event_handler(self, cb, event=None):
        self.handlers.append(cb)
        return cb

    def on(self, event=None):
        def decorator(cb):
            self.handlers.append(cb)
            return cb
        return decorator

    def remove_event_handler(self, cb, event=None):
        self.handlers = [c for c in self.handlers if c is not cb]

    async def get_entity(self, peer):
        return self.entities[peer]

    async def get_messages(self, peer, limit=1):
        if self.rpc_fail:
            raise ConnectionError("RPC недоступен")
        return self.inbox.get(peer, [])[:limit]

    def dispatch(self, peer, message):
        """Имитация диспетчеризации события NewMessage хэндлерам."""
        for cb in list(self.handlers):
            asyncio.get_running_loop().create_task(cb(FakeEvent(peer, message)))


async def test_first_probe_seeds_plan_from_history_top():
    """Первая читка: планка = верх истории (включая сервисные), старое — не глухота."""
    client = FakeClient()
    client.inbox[11] = [
        FakeServiceMessage(60),
        FakeMessage(49),
        FakeMessage(48),
    ]
    state = HealthState()
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    assert state.plan[11] == 60


async def test_probe_false_on_rpc_failure_before_plan():
    """Срез упал при неизвестной планке -> проба провалена (планка остаётся неизвестной)."""
    client = FakeClient()
    client.rpc_fail = True
    state = HealthState()
    assert await probe_once(client, [11], state, stale_after_s=300) is False
    assert 11 not in state.plan
    # восстановление: первая успешная читка сеет планку, старая история не глухота
    client.rpc_fail = False
    client.inbox[11] = [FakeMessage(40)]
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    assert state.plan[11] == 40


async def test_anchor_created_and_survives_newer_posts():
    """Частый источник: свежие посты НЕ двигают якорь — глухота не маскируется."""
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 100
    client.inbox[11] = [FakeMessage(101)]
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    anchor_id, since = state.pending[11]
    assert anchor_id == 101

    # источник продолжает постить; 101 в выборке уже не виден, якорь неизменен
    client.inbox[11] = [FakeMessage(107), FakeMessage(106), FakeMessage(105),
                        FakeMessage(104), FakeMessage(103)]
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    assert state.pending[11] == (anchor_id, since)

    # якорь жив выше планки дольше порога -> глухота
    state.pending[11] = (anchor_id, time.monotonic() - 301)
    assert await probe_once(client, [11], state, stale_after_s=300) is False


async def test_service_only_unseen_does_not_anchor():
    """Сервисная запись выше планки не создаёт якорь: NewMessage её не диспетчерует."""
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 100
    client.inbox[11] = [FakeServiceMessage(101)]
    assert await probe_once(client, [11], state, stale_after_s=0.0) is True
    assert 11 not in state.pending


async def test_deleted_anchor_reanchors_with_fresh_time():
    """Якорь удалён из истории, планка уже поднята слушателем -> переанкер, не провал."""
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 105  # слушатель успел диспетчеризовать 105
    state.pending[11] = (110, time.monotonic() - 400)  # 110 удалён из истории
    client.inbox[11] = [FakeMessage(106)]
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    new_id, new_since = state.pending[11]
    assert new_id == 106
    assert time.monotonic() - new_since < 5  # время якоря свежее, старый таймер сброшен


async def test_deleted_anchor_reanchors_when_service_message_above():
    """Якорь 110 удалён, выборка [service(111), message(105)] покрывает позицию якоря:
    сервисная запись сверху не должна сохранять старый таймер (раунд 4)."""
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 105
    state.pending[11] = (110, time.monotonic() - 400)
    client.inbox[11] = [FakeServiceMessage(111), FakeMessage(105)]
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    assert 11 not in state.pending  # якорь мёртв: обычных сообщений выше планки нет


async def test_anchor_below_sample_window_keeps_timer():
    """Вся выборка новее якоря: таймер якоря сохраняется (не переанкеривается),
    поэтому провисевший выше планки якорь по-прежнему даёт провал."""
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 100
    aged = time.monotonic() - 400
    state.pending[11] = (101, aged)
    client.inbox[11] = [FakeMessage(107), FakeMessage(106), FakeMessage(105),
                        FakeMessage(104), FakeMessage(103)]
    assert await probe_once(client, [11], state, stale_after_s=300) is False
    assert state.pending[11] == (101, aged)  # таймер сохранён, а не сброшен


async def test_empty_history_sets_zero_plan_then_post_is_tracked():
    client = FakeClient()
    client.inbox[11] = []
    state = HealthState()
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    assert state.plan[11] == 0
    # появился первый пост, событие потеряно: якорь по нему, глухота после порога
    client.inbox[11] = [FakeMessage(50)]
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    assert state.pending[11][0] == 50  # якорь именно по посту 50, до состаривания
    state.pending[11] = (50, time.monotonic() - 301)
    assert await probe_once(client, [11], state, stale_after_s=300) is False


async def test_resolve_failure_raises_instead_of_raw_fallback():
    client = FakeClient()
    client.entities.clear()
    with pytest.raises(KeyError):
        await resolve_monitored(client, [738212658], timeout_s=1.0)


async def test_reset_counter_sequence_scripted(monkeypatch):
    """False,True,False,False при лимите 2: exit только на 4-й пробе (сброс работает)."""
    import bot.healthcheck as hc

    calls = {"n": 0}

    async def scripted(*args, **kwargs):
        calls["n"] += 1
        return [False, True, False, False][calls["n"] - 1]

    monkeypatch.setattr(hc, "probe_once", scripted)
    exits: list[int] = []
    await asyncio.wait_for(
        hc.run_healthcheck(
            FakeClient(), [11], HealthState(),
            interval_s=0.01, fail_limit=2, stale_after_s=300,
            rpc_timeout_s=1.0, exit_fn=exits.append,
        ),
        timeout=5.0,
    )
    assert calls["n"] == 4
    assert exits == [HEALTH_EXIT_CODE]


async def test_listener_raises_plan_and_clears_pending():
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 100
    state.pending[11] = (101, time.monotonic())
    register_healthcheck(client, [11], state)
    client.dispatch(11, FakeMessage(101))
    await asyncio.sleep(0.01)
    assert state.plan[11] == 101
    assert 11 not in state.pending
    assert await probe_once(client, [11], state, stale_after_s=300) is True


async def test_listener_ignores_lower_ids():
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 100
    register_healthcheck(client, [11], state)
    client.dispatch(11, FakeMessage(50))
    await asyncio.sleep(0.01)
    assert state.plan[11] == 100


async def test_canonical_resolution_marks_channel_ids():
    client = FakeClient()
    client.entities[738212658] = PeerChannel(channel_id=738212658)
    canonical = await resolve_monitored(client, [738212658])
    assert canonical == [-1000738212658]


async def test_rpc_failure_counts_as_failure():
    client = FakeClient()
    client.rpc_fail = True
    state = HealthState()
    state.plan[11] = 100
    assert await probe_once(client, [11], state, stale_after_s=300) is False


async def test_run_exits_after_fail_limit():
    client = FakeClient()
    client.inbox[11] = [FakeMessage(101)]
    state = HealthState()
    state.plan[11] = 100
    # якорь «заметили давно» — каждая проба проваливается
    state.pending[11] = (101, time.monotonic() - 400)
    exits: list[int] = []
    task = asyncio.create_task(
        run_healthcheck(
            client, [11], state,
            interval_s=0.02, fail_limit=3, stale_after_s=300,
            rpc_timeout_s=1.0, exit_fn=lambda code: exits.append(code),
        )
    )
    await asyncio.wait_for(task, timeout=5.0)
    assert exits == [HEALTH_EXIT_CODE]


async def test_sequence_fail_success_fail_fail_exits_only_on_last():
    """Лимит 2: успех -> успех -> провал -> провал => exit ровно на четвёртой."""
    client = FakeClient()
    client.inbox[11] = [FakeMessage(101)]
    state = HealthState()
    state.plan[11] = 100
    register_healthcheck(client, [11], state)
    exits: list[int] = []
    task = asyncio.create_task(
        run_healthcheck(
            client, [11], state,
            interval_s=0.05, fail_limit=2, stale_after_s=0.06,
            rpc_timeout_s=1.0, exit_fn=lambda code: exits.append(code),
        )
    )
    await asyncio.sleep(0.12)  # пробы 1-2: якорь ещё свежий -> успехи
    assert exits == []
    await asyncio.wait_for(task, timeout=5.0)  # пробы 3+: якорь старше порога -> exit
    assert exits == [HEALTH_EXIT_CODE]


async def test_empty_history_is_healthy_and_clears_pending():
    client = FakeClient()
    state = HealthState()
    state.plan[11] = 100
    state.pending[11] = (101, time.monotonic() - 400)
    client.inbox[11] = []
    assert await probe_once(client, [11], state, stale_after_s=300) is True
    assert 11 not in state.pending
    assert state.plan[11] == 100  # существующая планка пустой историей не тронута
