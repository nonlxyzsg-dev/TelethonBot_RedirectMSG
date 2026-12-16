"""Детектор «глухоты» потока обновлений (процесс жив — пересылка стоит).

Режим отказа, от которого защищаемся: RPC и соединение живы, но события
обновлений перестают диспетчироваться — обработчик молчит, получатель не
получает ничего. Наблюдался в бою 14.12.2026: GetChannelDifference падал
с ValueError после серверного сбоя Telegram, и до рестарта (2.5 суток)
ни одно сообщение источников не доходило до пересылки.

Детектор БЕЗ отправки сообщений. Два источника правды:
- слушатель событий (ставится РАНЬШЕ боевого хэндлера) поднимает планку
  plan[chat] = id последнего ДИСПЕТЧИРОВАННОГО сообщения;
- проба раз в интервал читает историю источника RPC-ом и сверяет планку.

Ключевой приём против «частого источника маскирует глухоту»: для каждого
источника запоминается ЯКОРЬ — минимальный замеченный id выше планки и
момент (монотонные часы), когда он был впервые замечен. Более свежие
посты якорь не двигают; глухота = якорь жив выше планки дольше
stale_after_s. Ключи — канонические маркированные id (отрицательные для
каналов): event.chat_id Telethon отдаёт именно их, даже если в конфиге
положительные. Планка «неизвестна» до первой успешной читки: старая
история не считается глухотой.

fail_limit провалов ПОДРЯД => exit(HEALTH_EXIT_CODE); systemd
(Restart=on-failure) перезапускает процесс. Переработано по итогам двух
раундов верификации (астра) и живого теста 16.12.2026: Telethon 1.46 НЕ
диспетчеризует события о сообщениях, отправленных самим клиентом, —
поэтому проба «маркер себе в Избранное» неприменима.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from telethon import TelegramClient, events, utils
from telethon.tl.types import MessageService

log = logging.getLogger(__name__)

HEALTH_EXIT_CODE = 70
RPC_TIMEOUT_S = 60.0
HISTORY_DEPTH = 5


@dataclass
class HealthState:
    """Общее состояние детектора между слушателем и пробами.

    plan: chat_id -> id последнего диспетчеризованного сообщения; ключ
    отсутствует, пока планка не установлена первой успешной читкой.
    pending: chat_id -> (якорь-id выше планки, monotonic-время замечен).
    """

    plan: dict[int, int] = field(default_factory=dict)
    pending: dict[int, tuple[int, float]] = field(default_factory=dict)


async def resolve_monitored(
    client: TelegramClient, monitored: Iterable[int], timeout_s: float = RPC_TIMEOUT_S
) -> list[int]:
    """Канонические маркированные id источников (event.chat_id такими бывают).

    Строгий режим: ошибка канонизации поднимает исключение — вызывающий
    код обязан выключить детектор, а не подставлять сырые id (иначе ключи
    слушателя и пробы разъезжаются и планка застывает: раунд 2/3).
    """
    canonical: list[int] = []
    for chat_id in monitored:
        entity = await asyncio.wait_for(client.get_entity(chat_id), timeout=timeout_s)
        canonical.append(utils.get_peer_id(entity))
    return canonical


async def _read_history(
    client: TelegramClient, chat_id: int, rpc_timeout_s: float
) -> list:
    try:
        return await asyncio.wait_for(
            client.get_messages(chat_id, limit=HISTORY_DEPTH), timeout=rpc_timeout_s
        )
    except Exception as exc:  # noqa: BLE001 — RPC недоступен это тоже нездоровье
        log.warning("Healthcheck: чтение истории %s упало: %r", chat_id, exc)
        raise


def register_healthcheck(
    client: TelegramClient, monitored: list[int], state: HealthState
) -> None:
    """Слушатель событий: ДИСПЕТЧИРОВАННОЕ сообщение поднимает планку id.

    Регистрируется ДО боевого хэндлера (порядок обхода хэндлеров в
    Telethon — порядок регистрации), чтобы планка поднималась в момент
    диспетчеризации, а не после долгой пересылки медиа. Боевой хэндлер
    не трогается.
    """

    @client.on(events.NewMessage(chats=list(monitored)))
    async def on_processed(event) -> None:
        chat_id = event.chat_id
        message_id = event.message.id
        current = state.plan.get(chat_id)
        if current is None or message_id > current:
            state.plan[chat_id] = message_id
        anchor = state.pending.get(chat_id)
        if anchor is not None and anchor[0] <= message_id:
            state.pending.pop(chat_id, None)


async def probe_once(
    client: TelegramClient,
    monitored: list[int],
    state: HealthState,
    stale_after_s: float,
    rpc_timeout_s: float = RPC_TIMEOUT_S,
) -> bool:
    """Одна проба. False — RPC недоступен или есть якорь выше планки,
    живущий дольше stale_after_s без диспетчеризации."""
    for chat_id in monitored:
        try:
            messages = await _read_history(client, chat_id, rpc_timeout_s)
        except Exception:
            return False
        if not messages:
            # Пустая история: планка известна (0) — будущий первый пост не
            # спутается со «стартовой историей».
            state.plan.setdefault(chat_id, 0)
            state.pending.pop(chat_id, None)
            continue
        top_id = messages[0].id  # верх истории (включая сервисные) — граница старого
        if chat_id not in state.plan:
            # Первая успешная читка: всё, что ниже top_id — старая история,
            # она не должна считаться глухотой.
            state.plan[chat_id] = top_id
            state.pending.pop(chat_id, None)
            continue
        plan = state.plan[chat_id]
        if top_id <= plan:
            state.pending.pop(chat_id, None)
            continue
        anchor = state.pending.get(chat_id)
        if anchor is not None:
            fetched_ids = [m.id for m in messages]
            present = anchor[0] in fetched_ids
            covered = min(fetched_ids) <= anchor[0] <= max(fetched_ids)
            if not present and (covered or anchor[0] > max(fetched_ids)):
                # Записи с якорем нет, хотя история покрывает его позицию или он
                # был выше верха выборки — пост удалён: переанкер на актуальную
                # выборку со свежим временем. Если вся выборка НОВЕЕ якоря, его
                # существование проверить нельзя — таймер сохраняем (раунд 3).
                state.pending.pop(chat_id, None)
                anchor = None
        if anchor is None:
            # Якорь — только НЕ-сервисное сообщение: MessageService не
            # диспетчеризуется событием NewMessage, планка по нему не растёт.
            unseen = [
                m.id for m in messages
                if m.id > plan and not isinstance(m, MessageService)
            ]
            if not unseen:
                continue
            anchor = (min(unseen), time.monotonic())
            state.pending[chat_id] = anchor
        anchor_id, since = anchor
        if anchor_id <= plan:
            state.pending.pop(chat_id, None)
            continue
        if time.monotonic() - since > stale_after_s:
            log.warning(
                "Healthcheck: в %s сообщение id=%s держится выше планки %s дольше %.0fs "
                "— события обновлений не диспетчируются",
                chat_id, anchor_id, plan, stale_after_s,
            )
            return False
    return True


async def run_healthcheck(
    client: TelegramClient,
    monitored: list[int],
    state: HealthState,
    interval_s: float,
    fail_limit: int,
    stale_after_s: float,
    rpc_timeout_s: float = RPC_TIMEOUT_S,
    exit_fn: Callable[[int], None] = os._exit,
) -> None:
    """Цикл проб: fail_limit провалов ПОДРЯД => выход с кодом HEALTH_EXIT_CODE.

    exit_fn инъекцируется для тестов; в бою это os._exit — самый надёжный
    способ погасить «полуживой» event loop, откуда бы проба ни висела.
    """
    log.warning(
        "Healthcheck включён: интервал %ss, лимит подряд %s, порог %ss, источников %d",
        interval_s, fail_limit, stale_after_s, len(monitored),
    )
    fails = 0
    while True:
        await asyncio.sleep(interval_s)
        try:
            healthy = await probe_once(
                client, monitored, state, stale_after_s, rpc_timeout_s
            )
        except Exception:  # noqa: BLE001 — любая ошибка пробы это НЕЗДОРОВЬЕ потока
            log.exception("Healthcheck: проба упала с исключением")
            healthy = False
        if healthy:
            if fails:
                log.info("Healthcheck: поток обновлений восстановился")
            fails = 0
            continue
        fails += 1
        log.warning("Healthcheck: проба не прошла (%d/%d подряд)", fails, fail_limit)
        if fails >= fail_limit:
            log.critical(
                "Healthcheck: поток обновлений глух (%d проб подряд) — "
                "exit %d, systemd перезапустит процесс",
                fails, HEALTH_EXIT_CODE,
            )
            exit_fn(HEALTH_EXIT_CODE)
            return
