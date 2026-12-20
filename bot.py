
import os
import re
import time
import threading
import html
import requests
import psycopg

from flask import Flask, request, jsonify
from psycopg.rows import dict_row


# ================= CONFIG =================

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]
BASE_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
WEBHOOK_PATH = "/telegram-webhook"
WEBHOOK_SECRET = BOT_TOKEN.replace(":", "")

BACKUP_LINK = "https://t.me/+1ayebiUkHWg2MmI1"

app = Flask(__name__)
BOT_USERNAME = None


# ================= DATABASE =================

def db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS movies (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                file_id TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_size BIGINT DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)


def save_movie(title, file_id, file_type, file_size):
    with db() as conn:
        row = conn.execute("""
            INSERT INTO movies
            (title, file_id, file_type, file_size)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        """, (title, file_id, file_type, file_size)).fetchone()

        return row["id"]


def get_movie(movie_id):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM movies WHERE id = %s",
            (movie_id,)
        ).fetchone()


def get_channel():
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'channel_id'"
        ).fetchone()

        return row["value"] if row else None


def set_channel(chat_id):
    with db() as conn:
        conn.execute("""
            INSERT INTO settings (key, value)
            VALUES ('channel_id', %s)
            ON CONFLICT (key)
            DO UPDATE SET value = EXCLUDED.value
        """, (str(chat_id),))


# ================= TELEGRAM API =================

def tg(method, data=None):
    try:
        response = requests.post(
            f"{API}/{method}",
            json=data or {},
            timeout=30
        )

        result = response.json()

        if not result.get("ok"):
            print("Telegram API error:", result)

        return result

    except Exception as e:
        print("Telegram API error:", e)
        return {}


def send_text(
    chat_id,
    text,
    keyboard=None,
    reply_to_message_id=None,
    parse_mode=None
):
    data = {
        "chat_id": chat_id,
        "text": text
    }

    if keyboard:
        data["reply_markup"] = keyboard

    if reply_to_message_id:
        data["reply_to_message_id"] = reply_to_message_id
        data["allow_sending_without_reply"] = True

    if parse_mode:
        data["parse_mode"] = parse_mode

    return tg("sendMessage", data)


def format_size(size):
    if not size:
        return "Unknown size"

    if size >= 1024 ** 3:
        return f"{size / (1024 ** 3):.2f} GB"

    if size >= 1024 ** 2:
        return f"{size / (1024 ** 2):.2f} MB"

    if size >= 1024:
        return f"{size / 1024:.2f} KB"

    return f"{size} Bytes"


def clean_name(name):
    name = name.lower()
    name = re.sub(r"[^a-z0-9]+", " ", name)
    return " ".join(name.split())


def search_movies(query):
    q = clean_name(query)

    if len(q) < 2:
        return []

    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM movies ORDER BY id DESC LIMIT 500"
        ).fetchall()

    results = []

    for movie in rows:
        title = clean_name(movie["title"])

        if q == title or q in title or title in q:
            results.append(movie)

    return results[:10]


# ================= BOT USERNAME =================

def get_bot_username():
    global BOT_USERNAME

    if not BOT_USERNAME:
        info = tg("getMe").get("result", {})
        BOT_USERNAME = info.get("username", "LoopsTv_Bot")

    return BOT_USERNAME


# ================= SEARCH RESULT DESIGN =================

def create_search_result(query, results, user, elapsed):

    safe_query = html.escape(query)

    first_name = user.get("first_name", "User")
    last_name = user.get("last_name", "")
    username = user.get("username")

    requested_by = f"{first_name} {last_name}".strip()

    if username:
        requested_by = username

    requested_by = html.escape(requested_by)

    lines = [
        f"🏷️ <b>TITLE:</b> {safe_query}",
        f"⏱️ <b>RESULT IN:</b> {elapsed:.2f} Seconds",
        f"📝 <b>REQUESTED BY:</b> {requested_by}",
        "⚜️ <b>POWERED BY:</b> ⚡ LoopsTV",
        "",
        "<b>Your Requested Files Are Here</b>",
        ""
    ]

    bot_username = get_bot_username()
    movie_links = []

    for index, movie in enumerate(results, start=1):

        movie_id = movie["id"]
        title = html.escape(movie["title"])
        size = format_size(movie["file_size"])

        link = (
            f"https://t.me/{bot_username}"
            f"?start={movie_id}"
        )

        movie_link = (
            f'<a href="{link}"><b>'
            f'{index}. [{size}] {title}'
            f'</b></a>'
        )

        movie_links.append(movie_link)

    return "\n".join(lines) + "\n\n".join(movie_links)


# ================= FOOTER BUTTONS =================

def footer_keyboard():
    return {
        "inline_keyboard": [
            [
                {
                    "text": "REMOVE ADS",
                    "callback_data": "coming_soon"
                },
                {
                    "text": "SEND ALL",
                    "callback_data": "coming_soon"
                }
            ],
            [
                {
                    "text": "QUALITY",
                    "callback_data": "coming_soon"
                },
                {
                    "text": "LANGUAGE",
                    "callback_data": "coming_soon"
                },
                {
                    "text": "SEASON",
                    "callback_data": "coming_soon"
                }
            ],
            [
                {
                    "text": "≪ BACK",
                    "callback_data": "coming_soon"
                },
                {
                    "text": "1",
                    "callback_data": "coming_soon"
                },
                {
                    "text": "NEXT ≫",
                    "callback_data": "coming_soon"
                }
            ]
        ]
    }


# ================= FILE DELIVERY =================

def delete_later(chat_id, message_id):

    time.sleep(300)

    result = tg("deleteMessage", {
        "chat_id": chat_id,
        "message_id": message_id
    })

    if result.get("ok"):

        send_text(
            chat_id,
            (
                "ʏᴏᴜʀ ᴀʟʟ ᴠɪᴅᴇᴏꜱ/ꜰɪʟᴇꜱ "
                "ᴀʀᴇ ᴅᴇʟᴇᴛᴇᴅ ꜱᴜᴄᴄᴇꜱꜱꜰᴜʟʟʏ !\n"
                "ᴋɪɴᴅʟʏ ꜱᴇᴀʀᴄʜ ᴀɢᴀɪɴ"
            )
        )

    else:
        print("File deletion failed:", result)


def deliver_file(chat_id, movie):

    file_type = movie["file_type"]
    file_id = movie["file_id"]

    methods = {
        "document": "sendDocument",
        "video": "sendVideo",
        "audio": "sendAudio",
        "photo": "sendPhoto"
    }

    method = methods.get(file_type, "sendDocument")

    # Movie title is bold, including .mkv.
    # No blank line between .mkv and -LoopsTv.
    safe_title = html.escape(movie["title"])

    caption = (
        f"🎬 <b>{safe_title}</b>\n"
        "<b>-LoopsTv</b>\n"
        "<b>⚡️Join Backup channel 💪🏼</b>\n"
        f'<a href="{BACKUP_LINK}"><b>{BACKUP_LINK}</b></a>\n'
        f'<a href="{BACKUP_LINK}"><b>{BACKUP_LINK}</b></a>'
    )

    result = tg(method, {
        "chat_id": chat_id,
        file_type: file_id,
        "caption": caption,
        "parse_mode": "HTML"
    })

    if result.get("ok"):

        message_id = result["result"]["message_id"]

        # Warning message replies to the delivered video.
        warning_text = (
            "⚠️ ᴛʜɪꜱ ᴍᴏᴠɪᴇ ꜰɪʟᴇ/ᴠɪᴅᴇᴏ "
            "ᴡɪʟʟ ʙᴇ ᴅᴇʟᴇᴛᴇᴅ ɪɴ 5 ᴍɪɴᴜᴛᴇ\n\n"
            "ᴘʟᴇᴀꜱᴇ ꜰᴏʀᴡᴀʀᴅ ᴛʜɪꜱ ꜰɪʟᴇ "
            "ᴛᴏ ꜱᴏᴍᴇᴡʜᴇʀᴇ ᴇʟꜱᴇ & "
            "ꜱᴛᴀʀᴛ ᴅᴏᴡɴʟᴏᴀᴅɪɴɢ ᴛʜᴇʀᴇ"
        )

        send_text(
            chat_id,
            warning_text,
            reply_to_message_id=message_id
        )

        # Delete the delivered file after 5 minutes.
        threading.Thread(
            target=delete_later,
            args=(chat_id, message_id),
            daemon=True
        ).start()

    else:
        send_text(
            chat_id,
            "Sorry, file delivery failed. Please try again."
        )


# ================= ADMIN UPLOAD =================

def receive_upload(message):

    user = message.get("from", {})
    chat = message.get("chat", {})
    chat_id = chat.get("id")

    if user.get("id") != ADMIN_ID:
        return

    if chat.get("type") != "private":
        return

    media = None
    file_type = None
    title = None
    file_size = 0

    if message.get("document"):
        media = message["document"]
        file_type = "document"
        title = media.get("file_name", "Movie")
        file_size = media.get("file_size", 0)

    elif message.get("video"):
        media = message["video"]
        file_type = "video"
        title = media.get("file_name") or "Video"
        file_size = media.get("file_size", 0)

    elif message.get("audio"):
        media = message["audio"]
        file_type = "audio"
        title = media.get("file_name") or "Audio"
        file_size = media.get("file_size", 0)

    elif message.get("photo"):
        media = message["photo"][-1]
        file_type = "photo"
        title = "Photo"
        file_size = media.get("file_size", 0)

    if not media:
        return

    movie_id = save_movie(
        title,
        media["file_id"],
        file_type,
        file_size
    )

    bot_username = get_bot_username()
    link = f"https://t.me/{bot_username}?start={movie_id}"

    channel_id = get_channel()

    if channel_id:
        send_text(
            channel_id,
            (
                f"🎬 {html.escape(title)}\n"
                f"📦 Size: {format_size(file_size)}"
            ),
            {
                "inline_keyboard": [[
                    {
                        "text": "📥 GET FILE",
                        "url": link
                    }
                ]]
            },
            parse_mode="HTML"
        )

    send_text(
        chat_id,
        (
            "✅ FILE SAVED SUCCESSFULLY\n\n"
            f"🎬 {title}\n"
            f"🆔 ID: {movie_id}\n"
            f"📦 Size: {format_size(file_size)}"
        )
    )


# ================= UPDATE HANDLER =================

def handle_update(update):

    channel_post = update.get("channel_post")

    if channel_post:

        text = channel_post.get("text", "").strip()

        if text == "/setchannel":
            set_channel(channel_post["chat"]["id"])

            send_text(
                channel_post["chat"]["id"],
                "✅ LoopsTV Channel Connected Successfully!"
            )

        return

    callback = update.get("callback_query")

    if callback:
        tg("answerCallbackQuery", {
            "callback_query_id": callback["id"],
            "text": "Coming soon!"
        })
        return

    message = update.get("message")

    if not message:
        return

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type")

    user = message.get("from", {})
    user_id = user.get("id")

    text = message.get("text", "").strip()

    # PRIVATE BOT CHAT

    if chat_type == "private":

        if text.startswith("/start"):

            parts = text.split(maxsplit=1)

            if len(parts) == 2 and parts[1].isdigit():

                movie = get_movie(int(parts[1]))

                if movie:
                    deliver_file(chat_id, movie)
                else:
                    send_text(chat_id, "❌ File not found.")

            else:
                send_text(
                    chat_id,
                    "👋 Welcome to LoopsTV!\n\n"
                    "Send a movie file here to upload it (Admin only)."
                )

            return

        if user_id == ADMIN_ID and (
            message.get("document")
            or message.get("video")
            or message.get("audio")
            or message.get("photo")
        ):
            receive_upload(message)

        return

    # GROUP SEARCH

    if chat_type in ("group", "supergroup"):

        if not text or text.startswith("/"):
            return

        start_time = time.time()

        results = search_movies(text)

        elapsed = time.time() - start_time

        reply_id = message.get("message_id")

        if results:

            result_text = create_search_result(
                text,
                results,
                user,
                elapsed
            )

            send_text(
                chat_id,
                result_text,
                footer_keyboard(),
                reply_to_message_id=reply_id,
                parse_mode="HTML"
            )

        else:

            no_match_text = (
                f"😔 ꜱᴏʀʀʏ, ɴᴏ ᴍᴀᴛᴄʜ ꜰᴏᴜɴᴅ ꜰᴏʀ: "
                f"{html.escape(text)}\n\n"
                "🔎 ᴘʟᴇᴀꜱᴇ ᴠᴇʀɪꜰʏ ᴛʜᴇ ꜱᴘᴇʟʟɪɴɢ "
                "ᴏɴ ɢᴏᴏɢʟᴇ & ꜱᴇɴᴅ ᴀɢᴀɪɴ!\n\n"
                "✨ ʜᴏᴡ ᴛᴏ ʀᴇǫᴜᴇꜱᴛ:\n"
                "➡️ ᴍᴏᴠɪᴇ ➔ Jawan or Jawan 2023\n"
                "➡️ ꜱᴇʀɪᴇꜱ ➔ Loki S01 or Lucifer S03E24\n\n"
                "🚸 ᴀᴠᴏɪᴅ ꜱʏᴍʙᴏʟꜱ ➔ ' : ( ! , . / )"
            )

            send_text(
                chat_id,
                no_match_text,
                reply_to_message_id=reply_id,
                parse_mode="HTML"
            )


# ================= WEBHOOK =================

@app.route("/", methods=["GET"])
def home():
    return "LoopsTV Bot is running!", 200


@app.route(WEBHOOK_PATH, methods=["POST"])
def webhook():

    secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token", ""
    )

    if secret != WEBHOOK_SECRET:
        return jsonify({"ok": False}), 403

    update = request.get_json(silent=True) or {}

    try:
        handle_update(update)
    except Exception as e:
        print("Update error:", e)

    return jsonify({"ok": True})


# ================= STARTUP =================

init_db()

webhook_result = tg("setWebhook", {
    "url": BASE_URL + WEBHOOK_PATH,
    "secret_token": WEBHOOK_SECRET,
    "drop_pending_updates": True,
    "allowed_updates": [
        "message",
        "channel_post",
        "callback_query"
    ]
})

print("Webhook setup:", webhook_result)
