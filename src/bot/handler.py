"""Обработчик входящих сообщений и логика пересылки.

Поддерживает:
- Несколько источников (events.NewMessage(chats=[...]))
- Маршрутизацию в темы форума по правилам tags_for_topics
  (use_topics=True) — копия отправляется в каждую тему, чьи правила
  пропустили сообщение
- Простую 1→1 пересылку (use_topics=False)
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Iterable
from pathlib import Path

from telethon import TelegramClient, events
from telethon.errors import ChatForwardsRestrictedError, FloodWaitError, RPCError
from telethon.tl.functions.messages import ForwardMessagesRequest
from telethon.tl.types import MessageMediaWebPage

from bot.media import (
    cleanup,
    download_message_media,
    media_send_kwargs,
    pick_caption,
)
from bot.routing import (
    TopicRule,
    collect_hashtags,
    extract_hashtags,
    matching_topics,
    reply_to_for_topic,
)
from bot.ttlset import TTLSet

log = logging.getLogger(__name__)

_processed_groups: TTLSet[int] = TTLSet(maxsize=1024, ttl_seconds=600.0)

RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY = 2.0


async def _with_retry(coro_factory, description: str):
    last_exc: Exception | None = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return await coro_factory()
        except FloodWaitError as exc:
            wait = exc.seconds + 1
            log.warning("FloodWait %d с на '%s', ждём...", wait, description)
            await asyncio.sleep(wait)
        except (RPCError, ConnectionError, OSError) as exc:
            last_exc = exc
            delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
            log.warning(
                "Попытка %d/%d '%s' упала: %s. Повтор через %.1f с",
                attempt, RETRY_ATTEMPTS, description, exc, delay,
            )
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _random_id() -> int:
    return random.randint(-(2**63), 2**63 - 1)


async def _forward_request(
    client: TelegramClient,
    from_peer,
    to_peer,
    msg_ids: list[int],
    top_msg_id: int | None,
    description: str,
) -> bool:
    """Один вызов raw ForwardMessagesRequest с опциональным top_msg_id
    (для доставки в конкретную тему форума). Возвращает True при успехе,
    False — если источник защищён (ChatForwardsRestrictedError). Остальные
    ошибки пробрасываются после исчерпания ретраев."""
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            request = ForwardMessagesRequest(
                from_peer=from_peer,
                to_peer=to_peer,
                id=list(msg_ids),
                random_id=[_random_id() for _ in msg_ids],
                drop_author=True,
                top_msg_id=top_msg_id,
            )
            await client(request)
            return True
        except ChatForwardsRestrictedError:
            log.info("Источник защищён от пересылки — fallback на download для %s", description)
            return False
        except FloodWaitError as exc:
            wait = exc.seconds + 1
            log.warning("FloodWait %d с на '%s', ждём...", wait, description)
            await asyncio.sleep(wait)
        except (RPCError, ConnectionError, OSError) as exc:
            if attempt == RETRY_ATTEMPTS:
                raise
            delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
            log.warning(
                "forward %d/%d '%s' упал: %s. Повтор через %.1f с",
                attempt, RETRY_ATTEMPTS, description, exc, delay,
            )
            await asyncio.sleep(delay)
    return False


def register_handler(
    client: TelegramClient,
    monitored_chat_ids: Iterable[int],
    redirect_chat_id: int,
    temp_dir: Path,
    use_topics: bool = False,
    topic_rules: Iterable[TopicRule] = (),
    forward_first: bool = False,
) -> None:
    """Регистрирует NewMessage-хэндлер на список источников.

    Если use_topics=True и есть правила — сообщение копируется во все
    темы, чьи правила сработали по хэштегам сообщения.
    Иначе — обычная пересылка одного сообщения в redirect_chat_id.

    forward_first=True включает экспериментальный режим: бот сначала
    пробует Telegram-форвард через raw ForwardMessagesRequest с
    top_msg_id (работает в т.ч. при доставке в темы форума), и только
    при ошибке или защите источника скачивает медиа и шлёт от себя.
    По умолчанию выключен — поведение как раньше (всегда download+upload).
    """
    monitored = list(monitored_chat_ids)
    rules = list(topic_rules) if use_topics else []

    @client.on(events.NewMessage(chats=monitored))
    async def handler(event):
        message = event.message
        kind = _message_kind(message)
        log.info(
            "Сообщение id=%s из chat=%s — %s (grouped_id=%s)",
            message.id, event.chat_id, kind, message.grouped_id,
        )
        try:
            if message.grouped_id:
                await _handle_album(
                    client, event, redirect_chat_id, temp_dir, rules, use_topics, forward_first
                )
            elif isinstance(message.media, MessageMediaWebPage):
                await _handle_webpage(
                    client, message, redirect_chat_id, rules, use_topics, forward_first
                )
            elif message.media:
                await _handle_media(
                    client, message, redirect_chat_id, temp_dir, rules, use_topics, forward_first
                )
            elif message.text:
                await _handle_text(
                    client, message, redirect_chat_id, rules, use_topics, forward_first
                )
        except Exception:
            log.exception("Ошибка при обработке сообщения id=%s", message.id)


def _message_kind(message) -> str:
    """Грубо классифицирует сообщение для логов: text / album / webpage / photo / video / voice / ..."""
    if message.grouped_id:
        return "album"
    if isinstance(message.media, MessageMediaWebPage):
        return "webpage"
    if message.media:
        for attr in ("photo", "voice", "video_note", "sticker", "gif", "video", "audio"):
            if getattr(message, attr, None):
                return attr
        return "media"
    if message.text:
        return "text"
    return "empty"


async def _maybe_forward(
    enabled: bool,
    targets: list[int | None],
    client: TelegramClient,
    target_chat_id: int,
    messages,
    description: str,
) -> bool:
    """Экспериментальный гейт перед download-путём.

    Если включён, шлёт ForwardMessagesRequest по каждому target (None ←→
    основной чат / General, число ←→ тема форума через top_msg_id). На
    защищённый источник или любую другую ошибку возвращает False, и
    вызывающий код продолжает по привычному download+re-upload пути.
    Сообщение не теряется ни в каком сценарии.

    Чтобы не получить дубли (часть target уже доставлена форвардом, а
    остальные пойдут через fallback), при защищённом источнике падаем
    до отправки первого форварда — `noforwards` это свойство канала-
    источника, а не отдельных target'ов."""
    if not enabled:
        log.info("%s: forward-first выкл, идём в download-путь", description)
        return False

    msgs = list(messages) if isinstance(messages, (list, tuple)) else [messages]
    if not msgs:
        return True

    first = msgs[0]
    if getattr(getattr(first, "chat", None), "noforwards", False):
        log.info("%s: источник защищён (noforwards), идём в download-путь", description)
        return False

    try:
        from_peer = await client.get_input_entity(first.chat_id)
        to_peer = await client.get_input_entity(target_chat_id)
        msg_ids = [m.id for m in msgs]
        log.info(
            "%s: forward-first попытка, %d target(ов): %s",
            description, len(targets),
            [("General" if t is None else f"topic={t}") for t in targets],
        )
        for top_msg_id in targets:
            label = "General" if top_msg_id is None else f"topic={top_msg_id}"
            ok = await _forward_request(
                client, from_peer, to_peer, msg_ids,
                top_msg_id=top_msg_id,
                description=f"{description} → {label}",
            )
            if not ok:
                return False
            log.info("%s: forward → %s OK", description, label)
        return True
    except Exception:
        log.exception("%s: forward-first упал, fallback на download", description)
        return False


def _resolve_targets(
    tags: set[str], rules: list[TopicRule], use_topics: bool
) -> list[int | None]:
    """Возвращает список reply_to для каждой целевой темы.

    Если use_topics=False — один None (просто отправка в чат без темы).
    Если use_topics=True — по reply_to для каждой совпавшей темы;
    если ни одно правило не сработало — None (всё равно отправляем
    в General, чтобы сообщение не потерялось).
    """
    if not use_topics or not rules:
        return [None]

    topic_ids = matching_topics(tags, rules)
    if not topic_ids:
        log.warning("Ни одно правило не сработало для тегов %s — шлю в General", tags)
        return [None]
    targets = [reply_to_for_topic(t) for t in topic_ids]
    log.info("Теги %s → темы %s", sorted(tags) or "<нет>", topic_ids)
    return targets


async def _handle_album(
    client, event, redirect_chat_id, temp_dir, rules, use_topics, forward_first
) -> None:
    grouped_id = event.message.grouped_id
    if not await _processed_groups.add_if_absent(grouped_id):
        return

    log.info("Обработка альбома grouped_id=%s", grouped_id)

    collected = []
    async for msg in client.iter_messages(event.chat_id, limit=20):
        if msg.grouped_id == grouped_id:
            collected.append(msg)
    collected.reverse()

    caption = pick_caption(collected)
    tags = collect_hashtags(collected)
    targets = _resolve_targets(tags, rules, use_topics)

    if await _maybe_forward(
        forward_first, targets, client, redirect_chat_id, collected,
        f"album(grouped_id={grouped_id})",
    ):
        return

    files: list[Path] = []
    try:
        for msg in collected:
            path = await _with_retry(
                lambda m=msg: download_message_media(m, temp_dir),
                f"download_media(id={msg.id})",
            )
            if path is not None:
                files.append(path)
        if not files:
            return
        for reply_to in targets:
            label = "General" if reply_to is None else f"topic={reply_to}"
            await _with_retry(
                lambda rt=reply_to: client.send_file(
                    redirect_chat_id,
                    [str(p) for p in files],
                    caption=caption,
                    reply_to=rt,
                ),
                f"send_file(album, reply_to={reply_to})",
            )
            log.info("album(grouped_id=%s): download+upload → %s OK", grouped_id, label)
    finally:
        cleanup(files)


async def _handle_media(
    client, message, redirect_chat_id, temp_dir, rules, use_topics, forward_first
) -> None:
    caption = message.text or None
    tags = extract_hashtags(caption)
    targets = _resolve_targets(tags, rules, use_topics)

    if await _maybe_forward(
        forward_first, targets, client, redirect_chat_id, message,
        f"media(id={message.id})",
    ):
        return

    send_kwargs = media_send_kwargs(message)
    path = await _with_retry(
        lambda: download_message_media(message, temp_dir),
        f"download_media(id={message.id})",
    )
    if path is None:
        return
    try:
        for reply_to in targets:
            label = "General" if reply_to is None else f"topic={reply_to}"
            await _with_retry(
                lambda rt=reply_to: client.send_file(
                    redirect_chat_id,
                    str(path),
                    caption=caption,
                    reply_to=rt,
                    **send_kwargs,
                ),
                f"send_file(media, reply_to={reply_to})",
            )
            log.info("media(id=%s): download+upload → %s OK", message.id, label)
    finally:
        cleanup([path])


async def _handle_webpage(
    client, message, redirect_chat_id, rules, use_topics, forward_first
) -> None:
    url = getattr(message.media.webpage, "url", None) if message.media.webpage else None
    text = message.text
    payload = f"{text}\n{url}" if text and url and url not in text else (text or url)
    if not payload:
        return
    tags = extract_hashtags(text)
    targets = _resolve_targets(tags, rules, use_topics)

    if await _maybe_forward(
        forward_first, targets, client, redirect_chat_id, message,
        f"webpage(id={message.id})",
    ):
        return

    for reply_to in targets:
        label = "General" if reply_to is None else f"topic={reply_to}"
        await _with_retry(
            lambda rt=reply_to: client.send_message(
                redirect_chat_id, payload, reply_to=rt
            ),
            f"send_message(webpage, reply_to={reply_to})",
        )
        log.info("webpage(id=%s): send_message → %s OK", message.id, label)


async def _handle_text(
    client, message, redirect_chat_id, rules, use_topics, forward_first
) -> None:
    tags = extract_hashtags(message.text)
    targets = _resolve_targets(tags, rules, use_topics)

    if await _maybe_forward(
        forward_first, targets, client, redirect_chat_id, message,
        f"text(id={message.id})",
    ):
        return

    for reply_to in targets:
        label = "General" if reply_to is None else f"topic={reply_to}"
        await _with_retry(
            lambda rt=reply_to: client.send_message(
                redirect_chat_id, message.text, reply_to=rt
            ),
            f"send_message(text, reply_to={reply_to})",
        )
        log.info("text(id=%s): send_message → %s OK", message.id, label)
