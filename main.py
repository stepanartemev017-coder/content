
import asyncio
import logging
import os
import re
from datetime import datetime, timezone

import aiosqlite

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder


# ==================================================
# НАСТРОЙКИ
# ==================================================

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в переменных окружения")

TARGET_GROUP_ID = os.getenv("TARGET_GROUP_ID")
if not TARGET_GROUP_ID:
    raise RuntimeError("TARGET_GROUP_ID не задан в переменных окружения")
TARGET_GROUP_ID = int(TARGET_GROUP_ID)

from pathlib import Path
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_NAME = str(DATA_DIR / "content_bot.sqlite3")
CATEGORIES = {
    "nude_photo": "Nude Photo",
    "nude_video": "Nude Video",
    "posts": "Posts",
    "fups": "FUPs",
}


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger(__name__)


# ==================================================
# КЛАВИАТУРЫ
# ==================================================

def main_menu():

    builder = InlineKeyboardBuilder()

    builder.row(
        InlineKeyboardButton(
            text="Nude Photo",
            callback_data="cat:nude_photo"
        ),
        InlineKeyboardButton(
            text="Nude Video",
            callback_data="cat:nude_video"
        )
    )

    builder.row(
        InlineKeyboardButton(
            text="Posts",
            callback_data="cat:posts"
        ),
        InlineKeyboardButton(
            text="FUPs",
            callback_data="cat:fups"
        )
    )

    return builder.as_markup()


def upload_menu():

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Готово",
                    callback_data="done"
                )
            ],
            [
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data="cancel"
                )
            ]
        ]
    )


def cancel_menu():

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data="cancel"
                )
            ]
        ]
    )


# ==================================================
# БАЗА ДАННЫХ
# ==================================================

async def init_db():

    async with aiosqlite.connect(DB_NAME) as db:

        await db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                user_id INTEGER PRIMARY KEY,
                category TEXT NOT NULL,
                stage TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                UNIQUE(user_id, chat_id, message_id)
            )
        """)

        await db.commit()


async def get_session(user_id):

    async with aiosqlite.connect(DB_NAME) as db:

        db.row_factory = aiosqlite.Row

        cursor = await db.execute(
            "SELECT * FROM sessions WHERE user_id = ?",
            (user_id,)
        )

        return await cursor.fetchone()


async def create_session(user_id, category, chat_id):

    async with aiosqlite.connect(DB_NAME) as db:

        await db.execute(
            "DELETE FROM uploads WHERE user_id = ?",
            (user_id,)
        )

        await db.execute("""
            INSERT INTO sessions (
                user_id,
                category,
                stage,
                chat_id,
                created_at
            )
            VALUES (?, ?, 'uploading', ?, ?)

            ON CONFLICT(user_id)
            DO UPDATE SET
                category = excluded.category,
                stage = 'uploading',
                chat_id = excluded.chat_id,
                created_at = excluded.created_at
        """, (
            user_id,
            category,
            chat_id,
            datetime.now(timezone.utc).isoformat()
        ))

        await db.commit()


async def add_upload(user_id, chat_id, message_id):

    async with aiosqlite.connect(DB_NAME) as db:

        await db.execute("""
            INSERT OR IGNORE INTO uploads (
                user_id,
                message_id,
                chat_id
            )
            VALUES (?, ?, ?)
        """, (
            user_id,
            message_id,
            chat_id
        ))

        await db.commit()


async def get_uploads(user_id):

    async with aiosqlite.connect(DB_NAME) as db:

        cursor = await db.execute("""
            SELECT message_id, chat_id
            FROM uploads
            WHERE user_id = ?
            ORDER BY id
        """, (user_id,))

        return await cursor.fetchall()


async def count_uploads(user_id):

    async with aiosqlite.connect(DB_NAME) as db:

        cursor = await db.execute(
            "SELECT COUNT(*) FROM uploads WHERE user_id = ?",
            (user_id,)
        )

        result = await cursor.fetchone()

        return result[0]


async def set_stage(user_id, stage):

    async with aiosqlite.connect(DB_NAME) as db:

        await db.execute(
            "UPDATE sessions SET stage = ? WHERE user_id = ?",
            (stage, user_id)
        )

        await db.commit()


async def delete_session(user_id):

    async with aiosqlite.connect(DB_NAME) as db:

        await db.execute(
            "DELETE FROM uploads WHERE user_id = ?",
            (user_id,)
        )

        await db.execute(
            "DELETE FROM sessions WHERE user_id = ?",
            (user_id,)
        )

        await db.commit()


# ==================================================
# ПРОВЕРКА УЧАСТНИКА ГРУППЫ
# ==================================================

async def is_allowed(bot, user_id):

    try:

        member = await bot.get_chat_member(
            TARGET_GROUP_ID,
            user_id
        )

        status = getattr(
            member.status,
            "value",
            member.status
        )

        if status in (
            "creator",
            "administrator",
            "member"
        ):
            return True

        if (
            status == "restricted"
            and getattr(member, "is_member", False)
        ):
            return True

        return False

    except Exception as error:

        logger.warning(
            "Membership check error for %s: %s",
            user_id,
            error
        )

        return False


async def access_denied(message):

    await message.answer(
        "⛔ Доступ закрыт.\n\n"
        "Пользоваться ботом могут только участники "
        "закрытой группы."
    )


# ==================================================
# ПОДДЕРЖКА ФАЙЛОВ
# ==================================================

def is_file_message(message):

    return any([
        message.document,
        message.photo,
        message.video,
        message.animation,
        message.audio,
        message.voice,
        message.video_note,
        message.sticker,
    ])


# ==================================================
# ОТПРАВКА В ГРУППУ
# ==================================================

async def send_content(
    bot,
    user,
    category,
    scenario_number,
    uploads
):

    username = (
        f"@{user.from_user.username}"
        if user.from_user.username
        else user.from_user.full_name
    )

    header = (
        f"📦 <b>{CATEGORIES[category]}</b>\n"
        f"🔢 <b>Scenario #{scenario_number}</b>\n"
        f"👤 {username}"
    )

    # Отправляем заголовок
    await bot.send_message(
        chat_id=TARGET_GROUP_ID,
        text=header
    )

    # Копируем файлы без скачивания на сервер
    message_ids = [
        int(row[0])
        for row in uploads
    ]

    source_chat_id = int(uploads[0][1])

    copied = 0

    # Telegram принимает до 100 сообщений за вызов
    for start in range(0, len(message_ids), 100):

        chunk = message_ids[start:start + 100]

        await bot.copy_messages(
            chat_id=TARGET_GROUP_ID,
            from_chat_id=source_chat_id,
            message_ids=chunk
        )

        copied += len(chunk)

    return copied


# ==================================================
# ЗАПУСК БОТА
# ==================================================

async def main():

    if (
        not BOT_TOKEN
        or BOT_TOKEN == "ВСТАВЬ_СЮДА_ТОКЕН_БОТА"
    ):
        raise RuntimeError("Укажи BOT_TOKEN в настройках.")

    await init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        )
    )

    dp = Dispatcher()

    # ------------------------------------------------
    # START
    # ------------------------------------------------

    @dp.message(CommandStart())
    async def start_handler(message: Message):

        if message.chat.type != ChatType.PRIVATE:
            return

        if not await is_allowed(
            bot,
            message.from_user.id
        ):
            await access_denied(message)
            return

        await message.answer(
            "Привет!\n\n"
            "Выбери категорию контента:",
            reply_markup=main_menu()
        )

    # ------------------------------------------------
    # CANCEL COMMAND
    # ------------------------------------------------

    @dp.message(Command("cancel"))
    async def cancel_command(message: Message):

        if message.chat.type != ChatType.PRIVATE:
            return

        if not await is_allowed(bot, message.from_user.id):
            await access_denied(message)
            return

        await delete_session(message.from_user.id)

        await message.answer(
            "Загрузка отменена.",
            reply_markup=main_menu()
        )

    # ------------------------------------------------
    # CATEGORY SELECTION
    # ------------------------------------------------

    @dp.callback_query(F.data.startswith("cat:"))
    async def category_handler(callback: CallbackQuery):

        if callback.message.chat.type != ChatType.PRIVATE:
            await callback.answer()
            return

        if not await is_allowed(
            bot,
            callback.from_user.id
        ):
            await callback.answer(
                "Доступ закрыт.",
                show_alert=True
            )
            return

        category = callback.data.split(":", 1)[1]

        if category not in CATEGORIES:
            await callback.answer(
                "Неизвестная категория.",
                show_alert=True
            )
            return

        await create_session(
            callback.from_user.id,
            category,
            callback.message.chat.id
        )

        await callback.message.edit_text(
            f"Категория: <b>{CATEGORIES[category]}</b>\n\n"
            "Отправляй сюда файлы.\n"
            "Можно отправлять несколько подряд.\n\n"
            "Когда закончишь, нажми «Готово».",
            reply_markup=upload_menu()
        )

        await callback.answer()

    # ------------------------------------------------
    # FINISH UPLOAD
    # ------------------------------------------------

    @dp.callback_query(F.data == "done")
    async def done_handler(callback: CallbackQuery):

        if callback.message.chat.type != ChatType.PRIVATE:
            await callback.answer()
            return

        if not await is_allowed(
            bot,
            callback.from_user.id
        ):
            await callback.answer(
                "Доступ закрыт.",
                show_alert=True
            )
            return

        session = await get_session(callback.from_user.id)

        if not session or session["stage"] != "uploading":
            await callback.answer(
                "Нет активной загрузки.",
                show_alert=True
            )
            return

        count = await count_uploads(callback.from_user.id)

        if count == 0:
            await callback.answer(
                "Сначала отправь файлы.",
                show_alert=True
            )
            return

        await set_stage(
            callback.from_user.id,
            "waiting_number"
        )

        await callback.message.edit_text(
            f"Загружено файлов: <b>{count}</b>\n\n"
            "Номер сценария:",
            reply_markup=cancel_menu()
        )

        await callback.answer()

    # ------------------------------------------------
    # CANCEL BUTTON
    # ------------------------------------------------

    @dp.callback_query(F.data == "cancel")
    async def cancel_handler(callback: CallbackQuery):

        if callback.message.chat.type != ChatType.PRIVATE:
            await callback.answer()
            return

        if not await is_allowed(
            bot,
            callback.from_user.id
        ):
            await callback.answer(
                "Доступ закрыт.",
                show_alert=True
            )
            return

        await delete_session(callback.from_user.id)

        await callback.message.edit_text(
            "Загрузка отменена.\n\n"
            "Выбери категорию:",
            reply_markup=main_menu()
        )

        await callback.answer()

    # ------------------------------------------------
    # RECEIVING FILES AND SCENARIO NUMBER
    # ------------------------------------------------

    @dp.message()
    async def message_handler(message: Message):

        if message.chat.type != ChatType.PRIVATE:
            return

        if not message.from_user:
            return

        if not await is_allowed(
            bot,
            message.from_user.id
        ):
            await access_denied(message)
            return

        session = await get_session(message.from_user.id)

        if not session:

            if message.text and not message.text.startswith("/"):
                await message.answer(
                    "Сначала выбери категорию:",
                    reply_markup=main_menu()
                )

            return

        # Получение файлов
        if session["stage"] == "uploading":

            if not is_file_message(message):

                await message.answer(
                    "Отправь фото, видео или файл.\n"
                    "Когда закончишь, нажми «Готово».",
                    reply_markup=upload_menu()
                )

                return

            await add_upload(
                message.from_user.id,
                message.chat.id,
                message.message_id
            )

            return

        # Получение номера сценария
        if session["stage"] == "waiting_number":

            if not message.text:

                await message.answer(
                    "Номер сценария:",
                    reply_markup=cancel_menu()
                )

                return

            scenario_number = message.text.strip()

            if not re.fullmatch(r"[0-9]{1,6}", scenario_number):
                await message.answer(
                    "Введи номер сценария цифрами.\n\n"
                    "Номер сценария:",
                    reply_markup=cancel_menu()
                )
                return

            if int(scenario_number) < 1:

                await message.answer(
                    "Номер должен быть больше нуля.\n\n"
                    "Номер сценария:",
                    reply_markup=cancel_menu()
                )

                return

            uploads = await get_uploads(message.from_user.id)

            if not uploads:

                await delete_session(message.from_user.id)

                await message.answer(
                    "Файлы не найдены.\n"
                    "Начни загрузку заново:",
                    reply_markup=main_menu()
                )

                return

            category = session["category"]

            try:

                copied = await send_content(
                    bot,
                    message,
                    category,
                    scenario_number,
                    uploads
                )

            except TelegramRetryAfter as error:

                await message.answer(
                    f"Telegram ограничил отправку.\n"
                    f"Подожди {error.retry_after} секунд "
                    "и повтори попытку."
                )

                return

            except Exception:

                logger.exception("Content sending error")

                await message.answer(
                    "Не удалось отправить материалы.\n\n"
                    "Проверь права бота в группе и попробуй ещё раз."
                )

                return

            await delete_session(message.from_user.id)

            await message.answer(
                "✅ <b>Готово!</b>\n\n"
                f"Отправлено файлов: <b>{copied}</b>\n"
                f"Категория: <b>{CATEGORIES[category]}</b>\n"
                f"Номер сценария: <b>#{scenario_number}</b>",
                reply_markup=main_menu()
            )

    # ------------------------------------------------
    # POLLING
    # ------------------------------------------------

    logger.info("Bot started successfully")

    try:

        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types()
        )

    finally:

        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        logger.exception("FATAL BOT ERROR")
        raise
