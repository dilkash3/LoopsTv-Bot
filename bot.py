
import os
import logging
import psycopg

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# DATABASE

def db():
    return psycopg.connect(DATABASE_URL)


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS movies (
                id BIGSERIAL PRIMARY KEY,
                file_id TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_size BIGINT DEFAULT 0
            )
        """)


def save_movie(file_id, file_type, file_name, file_size):
    with db() as conn:
        row = conn.execute("""
            INSERT INTO movies
            (file_id, file_type, file_name, file_size)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        """, (file_id, file_type, file_name, file_size)).fetchone()
        return row[0]


def get_movie(movie_id):
    with db() as conn:
        return conn.execute("""
            SELECT file_id, file_type, file_name
            FROM movies WHERE id = %s
        """, (movie_id,)).fetchone()


# HELPERS

def size_text(size):
    return f"{size / (1024 * 1024):.2f} MB" if size else "Unknown"


# START

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        try:
            movie_id = int(context.args[0])
            movie = get_movie(movie_id)
        except (ValueError, TypeError):
            movie = None

        if not movie:
            await update.message.reply_text("❌ File not found.")
            return

        file_id, file_type, file_name = movie
        caption = (
            f"🎬 {file_name}\n\n"
            "⚠️ This file will be automatically deleted "
            "after 5 minutes. Please save it in time."
        )

        try:
            if file_type == "document":
                sent = await update.message.reply_document(
                    file_id, caption=caption
                )
            elif file_type == "video":
                sent = await update.message.reply_video(
                    file_id, caption=caption
                )
            elif file_type == "audio":
                sent = await update.message.reply_audio(
                    file_id, caption=caption
                )
            elif file_type == "photo":
                sent = await update.message.reply_photo(
                    file_id, caption=caption
                )
            else:
                await update.message.reply_text("Unsupported file type.")
                return

            context.job_queue.run_once(
                delete_file,
                when=300,
                data={
                    "chat_id": sent.chat_id,
                    "message_id": sent.message_id
                }
            )

        except Exception:
            logger.exception("File delivery failed")
            await update.message.reply_text(
                "❌ File delivery failed. Please try again later."
            )
        return

    await update.message.reply_text(
        "👋 Welcome to LoopsTV!\n\n"
        "🔎 Find Movies and Web Series in our private channel.\n"
        "Click the movie link to receive your file here."
    )


# DELETE AFTER 5 MINUTES

async def delete_file(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    try:
        await context.bot.delete_message(
            chat_id=data["chat_id"],
            message_id=data["message_id"]
        )
    except Exception:
        logger.exception("Automatic deletion failed")


# ADMIN UPLOAD

async def upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Admin only.")
        return

    context.user_data["waiting_upload"] = True
    await update.message.reply_text(
        "📤 Send your Movie or Web Series file now."
    )


async def receive_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("waiting_upload"):
        return

    if update.effective_user.id != ADMIN_ID:
        return

    msg = update.message

    media = (
        msg.document or msg.video or msg.audio
        or (msg.photo[-1] if msg.photo else None)
    )

    if not media:
        await msg.reply_text("Please send a document, video, audio or photo.")
        return

    if msg.document:
        file_type = "document"
    elif msg.video:
        file_type = "video"
    elif msg.audio:
        file_type = "audio"
    else:
        file_type = "photo"

    file_name = (
        getattr(media, "file_name", None)
        or msg.caption
        or f"Movie_{media.file_unique_id}"
    )

    try:
        movie_id = save_movie(
            media.file_id,
            file_type,
            file_name,
            media.file_size or 0
        )

        bot_username = context.bot.username
        link = f"https://t.me/{bot_username}?start={movie_id}"

        channel_text = (
            f"🎬 <b>{file_name}</b>\n\n"
            f"📦 Size: {size_text(media.file_size or 0)}\n\n"
            "👇 Click below to get your file."
        )

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "📥 GET FILE",
                url=link
            )
        ]])

        await context.bot.send_message(
            chat_id=CHANNEL_ID,
            text=channel_text,
            parse_mode="HTML",
            reply_markup=keyboard
        )

        context.user_data["waiting_upload"] = False

        await msg.reply_text(
            "✅ FILE SAVED SUCCESSFULLY!\n\n"
            f"📁 {file_name}\n"
            f"📦 {size_text(media.file_size or 0)}\n"
            "📢 Link posted in your private channel."
        )

    except Exception:
        logger.exception("Upload failed")
        await msg.reply_text(
            "❌ Upload failed. Check Render logs and settings."
        )


# MAIN

def main():
    if not BOT_TOKEN or not ADMIN_ID or not CHANNEL_ID or not DATABASE_URL:
        raise RuntimeError("Missing Render environment variables.")

    init_db()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("upload", upload))

    app.add_handler(MessageHandler(
        filters.Document.ALL | filters.VIDEO |
        filters.AUDIO | filters.PHOTO,
        receive_file
    ))

    logger.info("LoopsTV Bot started.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

