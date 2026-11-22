import json
import gzip
import base64
import asyncio
import logging
import urllib.parse
from aiogram import Router, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, MenuButtonWebApp, WebAppInfo, ReplyKeyboardMarkup, KeyboardButton
from aiogram.exceptions import TelegramForbiddenError
from parser.schedule import get_cached_month_schedule
from database.db import add_absence, get_user_absences, register_user, get_all_user_ids, delete_absence, get_month_absence_hours, remove_user, get_notify_replacements, set_notify_replacements
from config import WEB_APP_URL, ADMIN_USER_ID

router = Router()


def _gzip_b64(text: str) -> str:
    """Сжимает строку через gzip и кодирует в url-safe base64 без '='."""
    compressed = gzip.compress(text.encode("utf-8"))
    return base64.urlsafe_b64encode(compressed).decode("utf-8").rstrip("=")


def _as_str(value) -> str:
    """Безопасно приводит значение к str (иначе — пустая строка)."""
    return value if isinstance(value, str) else ""


def _as_int(value) -> int:
    """Безопасно приводит значение к int (иначе — 0)."""
    return value if (isinstance(value, int) and not isinstance(value, bool)) else 0


def compress_history(history_records: list[tuple]) -> str:
    """Сжимает историю пропусков в компактную строку Base64."""
    if not history_records:
        return ""

    # Формат строк: ID|YYYY-MM-DD|номер_пары|Предмет
    # rec: (id, date, pair_number, subject, reason)
    raw_lines = [f"{rec[0]}|{rec[1]}|{rec[2]}|{rec[3]}" for rec in history_records]
    text_data = "\n".join(raw_lines)
    return _gzip_b64(text_data)


async def get_dynamic_webapp_url(user_id: int) -> str:
    """Формирует URL со сжатым расписанием и историей."""
    from datetime import date
    month_schedule = await get_cached_month_schedule()
    history_records = await get_user_absences(user_id)

    # Первое число месяца — чтобы WebApp знал границу навигации
    today = date.today()
    month_start = date(today.year, today.month, 1).isoformat()

    # Сжимаем оба параметра, чтобы влезть в лимит Telegram WebApp URL
    compressed_week = _gzip_b64(json.dumps(month_schedule, ensure_ascii=False))
    compressed_history = compress_history(history_records)

    encoded_week = urllib.parse.quote(compressed_week)
    encoded_history = urllib.parse.quote(compressed_history) if compressed_history else ""
    encoded_month_start = urllib.parse.quote(month_start)

    return f"{WEB_APP_URL}?v=13&week={encoded_week}&h={encoded_history}&ms={encoded_month_start}"


async def safe_send_message(
    bot, chat_id: int, text: str, parse_mode: str | None = None, reply_markup=None
) -> bool:
    """
    Отправляет сообщение пользователю, не падая при «мёртвых» юзерах.

    Если пользователь заблокировал бота или его аккаунт деактивирован
    (Telegram отвечает 403 Forbidden) — удаляем его из базы, чтобы не
    тратить на него запросы в будущих рассылках.

    reply_markup (необязательно) прикладывается к сообщению — так вместе
    с уведомлением можно молча обновить reply-клавиатуру пользователя.

    Возвращает True, если сообщение отправлено.
    """
    try:
        await bot.send_message(
            chat_id, text, parse_mode=parse_mode, reply_markup=reply_markup
        )
        return True
    except TelegramForbiddenError:
        logging.info(
            "Пользователь %s заблокировал бота или деактивирован — удаляю из базы",
            chat_id,
        )
        await remove_user(chat_id)
        return False


async def safe_set_menu_button(bot, chat_id: int, target_url: str) -> bool:
    """
    Обновляет WebApp-кнопку пользователя, удаляя его из базы при блокировке.

    Возвращает True, если кнопка обновлена.
    """
    try:
        await bot.set_chat_menu_button(
            chat_id=chat_id,
            menu_button=MenuButtonWebApp(
                text="Открыть приложение",
                web_app=WebAppInfo(url=target_url),
            ),
        )
        return True
    except TelegramForbiddenError:
        logging.info(
            "Пользователь %s заблокировал бота или деактивирован — удаляю из базы",
            chat_id,
        )
        await remove_user(chat_id)
        return False


def build_main_keyboard(target_url: str) -> ReplyKeyboardMarkup:
    """
    Главная reply-клавиатура с WebApp-кнопкой «Отметить пропуски».

    reply-клавиатуру нельзя обновить «молча» через API — она меняется
    только вместе с новым сообщением. Поэтому /start, подтверждение
    сохранения и уведомления о заменах прикладывают эту клавиатуру
    к сообщению, обновляя кнопку у пользователя.
    """
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Отметить пропуски", web_app=WebAppInfo(url=target_url))]
        ],
        resize_keyboard=True,
    )


@router.message(CommandStart())
async def cmd_start(message: Message):
    """Настраивает кнопку вызова Web App в меню и клавиатуре."""
    user_id = message.from_user.id
    target_url = await get_dynamic_webapp_url(user_id)

    # Регистрируем пользователя для будущих рассылок
    await register_user(user_id)

    keyboard = build_main_keyboard(target_url)

    await message.bot.set_chat_menu_button(
        chat_id=message.chat.id,
        menu_button=MenuButtonWebApp(
            text="Открыть приложение",
            web_app=WebAppInfo(url=target_url)
        )
    )

    await message.answer(
        "👋 Привет! Это бот для отметки пропусков группы <b>ВЕБ-42</b>.\n\n"
        "Что здесь можно:\n"
        "📅 — открыть актуальное расписание с заменами и аудиториями\n"
        "✍️ — отметить пропуски и сохранить их в личную историю\n"
        "🔔 — получать уведомления о новых заменах\n\n"
        "Как отметить пропуск:\n"
        "1️⃣ Нажмите кнопку <b>«Отметить пропуски»</b> под чатом.\n"
        "2️⃣ Выберите пары, на которых вас не будет.\n"
        "3️⃣ Нажмите «Сохранить пропуски» внутри приложения.\n\n"
        "Готово — пропуск появится в вашей истории. Начните с кнопки ниже 👇\n\n"
        "🔕 Уведомления о новых заменах можно отключить командой /notify\n\n"
        "<i>⏳ Бот может отвечать с задержкой в несколько секунд — "
        "он подгружает свежее расписание прямо с сайта колледжа.</i>",
        reply_markup=keyboard,
        parse_mode="HTML"
    )


@router.message(Command("about"))
async def cmd_about(message: Message):
    """Выводит информацию о проекте и авторах."""
    about_text = (
        "<b>MiraiBot — Расписание и учет пропусков</b>\n\n"
        "Проект создан для удобного отслеживания актуального учебного расписания, "
        "замен и ведения личного учета посещаемости.\n\n"
        "<b>Основные возможности:</b>\n"
        "— Автоматическое получение расписания и замен с сайта колледжа\n"
        "— Удобная система отметки и просмотра пропусков через Web App\n"
        "— Полная конфиденциальность и персональное хранение данных\n\n"
        "<b>Как пользоваться:</b>\n"
        "— Чтобы отметить пропуск, нажмите кнопку «Отметить пропуски» под чатом\n"
        "— Чтобы посмотреть расписание и историю пропусков, нажмите синюю кнопку слева от поля ввода\n\n"
        "<b>Разработка и реализация:</b> @LuCike_mew\n"
        "<b>Вдохновитель и соавтор:</b> @a_korop (за оригинальную концепцию парсинга расписания)\n"
        "<b>Тестировщик:</b> @wwmordecaii\n\n"
        "<b>Исходный код:</b> <a href=\"https://github.com/LuCike-mew/absence-tg-bot\">github.com/LuCike-mew/absence-tg-bot</a>\n\n"
        "<i>⏳ Бот подгружает расписание с сайта колледжа каждые 60 минут — "
        "при первом запуске или после долгого перерыва ответ может занять несколько секунд.</i>\n\n"
        "Проект распространяется бесплатно для студентов группы ВЕБ-42."
    )
    await message.answer(about_text, parse_mode="HTML")


@router.message(Command("notify"))
async def cmd_notify(message: Message):
    """Включает/выключает персональные уведомления о новых заменах."""
    user_id = message.from_user.id
    # На случай, если пользователь ещё не выполнял /start — гарантируем строку в БД.
    await register_user(user_id)
    current = await get_notify_replacements(user_id)
    new_state = not current
    await set_notify_replacements(user_id, new_state)

    if new_state:
        await message.answer(
            "🔔 Уведомления о новых заменах <b>включены</b>.\n"
            "Буду присылать сообщение, когда в расписании появится новая замена."
        , parse_mode="HTML")
    else:
        await message.answer(
            "🔕 Уведомления о новых заменах <b>выключены</b>.\n"
            "Больше не буду присылать сообщения о заменах."
        , parse_mode="HTML")


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    """Показывает количество зарегистрированных пользователей (только для админа)."""
    if message.from_user.id != ADMIN_USER_ID:
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    all_users = await get_all_user_ids()
    total = len(all_users)

    await message.answer(
        f"📊 <b>Статистика бота</b>\n\n"
        f"👥 Всего пользователей: <b>{total}</b>",
        parse_mode="HTML"
    )


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message):
    """Рассылает сообщение всем пользователям бота (только для админа)."""
    user_id = message.from_user.id

    if user_id != ADMIN_USER_ID:
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    # Извлекаем текст после команды
    text = message.text or ""
    # Удаляем команду /broadcast и возможное упоминание бота
    if text.startswith("/broadcast"):
        text = text[len("/broadcast"):].strip()
        # Если команда написана как /broadcast@bot_username — обрабатываем и этот случай
        if text.startswith("@"):
            space_idx = text.find(" ")
            if space_idx != -1:
                text = text[space_idx:].strip()
            else:
                text = ""

    if not text:
        await message.answer(
            "📝 <b>Использование:</b>\n"
            "<code>/broadcast ваше сообщение</code>\n\n"
            "Сообщение будет отправлено всем пользователям бота.",
            parse_mode="HTML"
        )
        return

    # Получаем всех пользователей
    all_users = await get_all_user_ids()
    total = len(all_users)

    if total == 0:
        await message.answer("📭 Нет зарегистрированных пользователей для рассылки.")
        return

    # Отправляем сообщение каждому пользователю
    sent = 0
    removed = 0
    failed = 0
    for uid in all_users:
        try:
            await message.bot.send_message(uid, text)
            sent += 1
        except TelegramForbiddenError:
            # Пользователь заблокировал бота или деактивирован — удаляем из базы
            removed += 1
            await remove_user(uid)
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # не упираемся в лимиты Telegram

    # Отчёт админу
    await message.answer(
        f"📊 <b>Рассылка завершена</b>\n\n"
        f"✅ Отправлено: {sent}\n"
        f"❌ Не удалось: {failed}\n"
        f"🗑 Удалено заблокировавших: {removed}\n"
        f"👥 Всего пользователей: {total}",
        parse_mode="HTML"
    )


@router.message(F.web_app_data)
async def process_web_app_data(message: Message):
    """Принимает данные от Web App: сохранение пропусков или их удаление."""
    raw_data = message.web_app_data.data

    try:
        data = json.loads(raw_data)
    except (ValueError, TypeError):
        logging.warning("Web App прислал некорректный JSON: %r", raw_data)
        await message.answer("⚠️ Не удалось разобрать данные, попробуйте ещё раз.")
        return

    if not isinstance(data, dict):
        logging.warning("Web App прислал JSON не-объект: %r", raw_data)
        return

    user_id = message.from_user.id
    response_text = None

    # ── Обработка удалений ──────────────────────────────────────────────
    deletions = data.get("deletions")
    if isinstance(deletions, list):
        deleted_count = 0
        details_info = []
        for item in deletions:
            if not isinstance(item, dict):
                continue
            absence_id = item.get("id")
            if isinstance(absence_id, bool) or not isinstance(absence_id, int):
                logging.warning("Web App: пропущено удаление с некорректным id: %r", item)
                continue
            success = await delete_absence(absence_id=absence_id, user_id=user_id)
            if success:
                deleted_count += 1
                date_iso = _as_str(item.get("date"))
                pair_num = _as_int(item.get("pair_num"))
                # Форматируем дату: YYYY-MM-DD → DD.MM
                date_str = date_iso
                if len(date_str) == 10 and date_str[4] == "-":
                    date_str = f"{date_str[8:10]}.{date_str[5:7]}"
                subject = _as_str(item.get("subject"))
                details_info.append((date_iso, pair_num, f"{date_str} {pair_num} пара — {subject}"))

        details_info.sort(key=lambda x: (x[0], x[1]))
        lines = "\n".join(f"• {d[2]}" for d in details_info)
        response_text = f"🗑 Удалено пропусков: {deleted_count}\n{lines}"

    # ── Обработка сохранения пропусков ──────────────────────────────────
    records = data.get("absences")
    if isinstance(records, list):
        saved = 0
        skipped = 0
        invalid = 0
        subjects_info = []
        for item in records:
            if not isinstance(item, dict):
                invalid += 1
                continue
            pair_number = item.get("pair_number")
            subject = item.get("subject")
            date_val = item.get("date")
            # Валидация типов: пара — целое число, предмет — строка,
            # дата — строка либо отсутствует.
            if isinstance(pair_number, bool) or not isinstance(pair_number, int):
                invalid += 1
                continue
            if not isinstance(subject, str):
                invalid += 1
                continue
            if date_val is not None and not isinstance(date_val, str):
                invalid += 1
                continue

            inserted = await add_absence(
                user_id=user_id,
                pair_number=pair_number,
                subject=subject,
                date=date_val
            )
            if inserted:
                saved += 1
                date_iso = date_val or ""
                # Форматируем дату: YYYY-MM-DD → DD.MM
                date_str = date_iso
                if len(date_str) == 10 and date_str[4] == "-":
                    date_str = f"{date_str[8:10]}.{date_str[5:7]}"
                subjects_info.append((date_iso, pair_number, f"{date_str} {pair_number} пара — {subject}"))
            else:
                skipped += 1

        subjects_info.sort(key=lambda x: (x[0], x[1]))
        lines = "\n".join(f"• {s[2]}" for s in subjects_info)
        response_text = f"✅ Сохранено пропусков: {saved}"
        if skipped > 0:
            response_text += f"\n⚠️ Пропущено дубликатов: {skipped}"
        if invalid > 0:
            response_text += f"\n⚠️ Отклонено некорректных записей: {invalid}"
        response_text += f"\n{lines}"

        # Проверка на превышение 30 часов за текущий месяц
        from datetime import date as dt_date
        today = dt_date.today()
        month_hours = await get_month_absence_hours(user_id, today.year, today.month)
        if month_hours >= 30:
            response_text += (
                f"\n\n⚠️ <b>Внимание!</b> У вас уже <b>{month_hours} часов</b> пропусков "
                f"за этот месяц. Это больше 30 часов — возможен выговор. "
                f"Не забудьте написать объяснительные и постарайтесь чаще посещать занятия."
            )

    if response_text is None:
        return

    # Формируем свежий URL и обновляем обе кнопки одним сообщением
    new_url = await get_dynamic_webapp_url(user_id)
    await message.bot.set_chat_menu_button(
        chat_id=message.chat.id,
        menu_button=MenuButtonWebApp(
            text="Открыть приложение",
            web_app=WebAppInfo(url=new_url)
        )
    )
    await message.answer(
        response_text,
        parse_mode="HTML",
        reply_markup=build_main_keyboard(new_url)
    )