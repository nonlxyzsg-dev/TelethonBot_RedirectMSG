"""Точка входа приложения.

Поддерживает два способа запуска:
    python -m bot                # из исходников
    ./TelethonBot.exe            # после сборки PyInstaller
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import logging
import sys

from telethon import TelegramClient
from telethon.errors import (
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)
from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate

from bot.config import Settings, load_settings
from bot.handler import register_handler
from bot.healthcheck import (
    HealthState,
    probe_once,
    register_healthcheck,
    resolve_monitored,
    run_healthcheck,
)
from bot.logging_setup import prompt_log_level, setup_logging
from bot.media import cleanup_temp_dir
from bot.paths import LOG_FILE, PROXIES_FILE, app_dir, path_for
from bot.proxy import MTProxy, connect_with_fallback, load_proxies
from bot.session import migrate_legacy_session, session_path

log = logging.getLogger(__name__)

STARTUP_HELP = """\
TelethonBot_RedirectMSG — пересылка сообщений Telegram.

Все пользовательские файлы (.env, proxies.txt, *.session, temp_files/, лог)
располагаются рядом с этим исполняемым файлом — его можно свободно переносить.

Если это первый запуск:
  1. Получите api_id и api_hash на https://my.telegram.org
  2. Узнайте id чатов через @userinfobot в Telegram
  3. Ответьте на запрошенные поля — будет создан .env рядом с программой
  4. При первом логине Telegram пришлёт код — введите его в консоль

Для корректного завершения используйте Ctrl+C.
"""


def _make_client(settings: Settings, proxy: MTProxy | None) -> TelegramClient:
    kwargs = {
        "device_model": settings.device_model,
        "system_version": settings.system_version,
        "app_version": settings.app_version,
    }
    if proxy is not None:
        kwargs["proxy"] = proxy.as_tuple()
        kwargs["connection"] = ConnectionTcpMTProxyRandomizedIntermediate

    return TelegramClient(
        session_path(settings.session_name),
        settings.api_id,
        settings.api_hash,
        **kwargs,
    )


async def _factory_connect(settings: Settings, proxy: MTProxy | None) -> TelegramClient:
    """Создаёт TelegramClient и пытается установить соединение (без авторизации)."""
    client = _make_client(settings, proxy)
    await client.connect()
    return client


async def _start_client(settings: Settings) -> TelegramClient:
    """Устанавливает соединение — напрямую или через прокси из proxies.txt.

    Возвращает подключённый (но, возможно, ещё не авторизованный) клиент.
    """
    proxies = load_proxies(path_for(PROXIES_FILE))

    client = await connect_with_fallback(
        lambda proxy: _factory_connect(settings, proxy),
        proxies,
    )
    return client


async def _authorize_if_needed(client: TelegramClient, settings: Settings) -> None:
    """Интерактивный auth-flow для незавершённой сессии.

    Не используем client.start(): в Telethon он повторно зовёт sign_in
    при опечатке в коде, но phone_code_hash к этому моменту уже теряется
    и падает с 'You also need to provide a phone_code_hash'. Тут мы сами
    держим hash между попытками и обрабатываем 2FA и истёкший код."""
    if await client.is_user_authorized():
        return

    if not sys.stdin.isatty():
        raise SystemExit(
            "Нет сессии (telethon.session) и нет терминала для ввода кода. "
            "Запустите бот руками один раз: ./telethonbot — и пройдите вход "
            "по SMS-коду. Дальше systemd/cron подхватит готовую сессию."
        )

    log.warning("Требуется авторизация.")
    phone = input("Введите номер телефона (например +79991234567): ").strip()

    sent = await client.send_code_request(phone)
    code_hash = sent.phone_code_hash

    while True:
        code = input("Введите код из Telegram: ").strip()
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=code_hash)
            return
        except PhoneCodeInvalidError:
            print("Неверный код. Попробуйте снова.")
        except PhoneCodeExpiredError:
            print("Код истёк, запрашиваю новый...")
            sent = await client.send_code_request(phone)
            code_hash = sent.phone_code_hash
        except SessionPasswordNeededError:
            password = getpass.getpass("Введите 2FA пароль: ")
            await client.sign_in(password=password)
            return


async def _confirm_chats(
    client: TelegramClient, settings: Settings
) -> tuple[tuple[int, ...], int]:
    """Проверяет доступ ко всем источникам и получателю. Возвращает (sources, redirect).

    Под systemd/cron (stdin не TTY) человек ничего не подтверждает: либо все
    чаты резолвятся и бот стартует молча, либо хоть один не найден —
    падаем с явной ошибкой, чтобы systemd её увидел и не перезапускал в
    цикле без шансов."""
    monitored: tuple[int, ...] = settings.monitored_chat_ids
    redirect = settings.chat_id_to_redirect_messages

    await client.get_dialogs()

    if not sys.stdin.isatty():
        names: dict[int, str] = {}
        for chat_id in monitored:
            try:
                entity = await client.get_entity(chat_id)
            except ValueError as exc:
                raise SystemExit(f"Источник {chat_id} не найден: {exc}") from exc
            names[chat_id] = (
                getattr(entity, "title", None)
                or getattr(entity, "username", None)
                or str(chat_id)
            )
        try:
            r_entity = await client.get_entity(redirect)
        except ValueError as exc:
            raise SystemExit(f"Получатель {redirect} не найден: {exc}") from exc
        r_name = (
            getattr(r_entity, "title", None)
            or getattr(r_entity, "username", None)
            or str(redirect)
        )
        topics_desc = " с маршрутизацией по темам" if settings.use_topics else ""
        sources_desc = ", ".join(f"'{names[c]}' ({c})" for c in monitored)
        log.warning(
            "non-TTY: пересылаем из [%s] в '%s' (%s)%s",
            sources_desc, r_name, redirect, topics_desc,
        )
        return monitored, redirect

    while True:
        bad: list[int] = []
        names: dict[int, str] = {}
        try:
            for chat_id in monitored:
                entity = await client.get_entity(chat_id)
                names[chat_id] = (
                    getattr(entity, "title", None)
                    or getattr(entity, "username", None)
                    or str(chat_id)
                )
        except ValueError as exc:
            log.error("Не удалось найти источник: %s", exc)
            bad.append(chat_id)

        try:
            r_entity = await client.get_entity(redirect)
        except ValueError as exc:
            log.error("Не удалось найти получателя %s: %s", redirect, exc)
            new_id = input("Введите ID получателя или 'exit': ").strip()
            if new_id.lower() == "exit":
                raise SystemExit(0) from exc
            try:
                redirect = int(new_id)
            except ValueError:
                print("ID должен быть числом.")
            continue

        if bad:
            print(f"Не найдены источники: {bad}. Удалить из списка? [Y/n]: ", end="")
            if input().strip().lower() in ("", "y", "yes", "да"):
                monitored = tuple(c for c in monitored if c not in bad)
                if not monitored:
                    print("Не осталось ни одного источника. Введите id через запятую:")
                    raw = input().strip()
                    monitored = tuple(int(p.strip()) for p in raw.split(",") if p.strip())
                continue
            raise SystemExit(0)

        r_name = (
            getattr(r_entity, "title", None)
            or getattr(r_entity, "username", None)
            or str(redirect)
        )
        sources_desc = ", ".join(f"'{names[c]}' ({c})" for c in monitored)
        topics_desc = " с маршрутизацией по темам" if settings.use_topics else ""
        answer = input(
            f"Пересылать из [{sources_desc}] в '{r_name}' ({redirect}){topics_desc}? [Y/n]: "
        ).strip().lower()
        if answer in ("", "y", "yes", "да"):
            log.warning(
                "Мониторим %d источников → '%s' (%s)%s",
                len(monitored), r_name, r_entity.id, topics_desc,
            )
            return monitored, redirect
        if answer in ("exit", "выход"):
            raise SystemExit(0)
        try:
            raw = input("Введите id источников через запятую: ").strip()
            monitored = tuple(int(p.strip()) for p in raw.split(",") if p.strip())
            redirect = int(input("Введите id получателя: ").strip())
        except ValueError:
            print("Все id должны быть числами, повтор.")


async def run_async() -> None:
    print(STARTUP_HELP)

    settings = load_settings()

    log_file = path_for(LOG_FILE)
    log_level = prompt_log_level(default=settings.log_level)
    setup_logging(log_level, log_file)

    log.info("app_dir: %s", app_dir())
    log.info("log_file: %s", log_file)

    migrate_legacy_session(settings.session_name)

    temp_dir = app_dir() / settings.temp_files_dir
    temp_dir.mkdir(parents=True, exist_ok=True)
    cleanup_temp_dir(temp_dir)

    client: TelegramClient | None = None
    try:
        client = await _start_client(settings)
        await _authorize_if_needed(client, settings)
        monitored, redirect = await _confirm_chats(client, settings)
        health_state: HealthState | None = None
        monitored_canonical: list[int] = []
        if settings.healthcheck_enabled:
            try:
                monitored_canonical = await resolve_monitored(
                    client, monitored, timeout_s=settings.healthcheck_timeout
                )
            except Exception as exc:
                # Строгий отказ: без канонизации ключи слушателя и пробы
                # разъезжаются и детектор ронял бы исправный процесс.
                log.warning("Healthcheck отключён: канонизация источников не удалась: %r", exc)
            else:
                health_state = HealthState()
                # Слушатель ставится ДО боевого хэндлера: планка поднимается в момент
                # диспетчеризации, а не после долгой загрузки медиа (см. healthcheck.py).
                register_healthcheck(client, monitored_canonical, health_state)
        register_handler(
            client,
            monitored,
            redirect,
            temp_dir,
            use_topics=settings.use_topics,
            topic_rules=settings.topic_rules,
            forward_first=settings.forward_first,
        )
        log.warning(
            "Клиент запущен. Источников: %d, темы: %s, forward-first: %s. Ctrl+C для остановки.",
            len(monitored),
            "включены" if settings.use_topics else "выключены",
            "вкл (экспериментально)" if settings.forward_first else "выкл",
        )
        health_task: asyncio.Task | None = None
        if settings.healthcheck_enabled and health_state is not None:
            # Первая читка ставит планки: старая история не считается глухотой.
            await probe_once(
                client,
                monitored_canonical,
                health_state,
                settings.healthcheck_stale_after,
                rpc_timeout_s=settings.healthcheck_timeout,
            )
            health_task = asyncio.create_task(
                run_healthcheck(
                    client,
                    monitored_canonical,
                    health_state,
                    interval_s=settings.healthcheck_interval,
                    fail_limit=settings.healthcheck_fail_limit,
                    stale_after_s=settings.healthcheck_stale_after,
                    rpc_timeout_s=settings.healthcheck_timeout,
                )
            )
        try:
            await client.run_until_disconnected()
        finally:
            if health_task is not None:
                health_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await health_task
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                log.exception("Ошибка при disconnect()")
        log.warning("Клиент отключён.")


def run() -> None:
    try:
        asyncio.run(run_async())
    except KeyboardInterrupt:
        print("\nЗавершение по Ctrl+C.")


if __name__ == "__main__":
    run()
