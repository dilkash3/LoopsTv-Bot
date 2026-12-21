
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
HOW_TO_VERIFY_LINK = "https://t.me/How_opens/3"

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


def save_setting(key, value):
    with db() as conn:
        conn.execute("""
            INSERT INTO settings (key, value)
            VALUES (%s, %s)
            ON CONFLICT (key)
            DO UPDATE SET value = EXCLUDED.value
        """, (key, str(value)))


def get_setting(key):
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = %s",
            (key,)
        ).fetchone()

        return row["value"] if row else None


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
    return get_setting("channel_id")


def set_channel(chat_id):
    save_setting("channel_id", chat_id)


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
        link = f"https://t.me/{bot_username}?start={movie['id']}"
        title = html.escape(movie["title"])
        size = format_size(movie["file_size"])

        movie_links.append(
            f'<a href="{link}"><b>'
            f'{index}. [{size}] {title}'
            f'</b></a>'
        )

    return "\n".join(lines) + "\n\n".join(movie_links)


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


# ================= USER NAME =================

def get_user_name(user):
    name = user.get("first_name") or "User"

    if user.get("last_name"):
        name += " " + user["last_name"]

    return html.escape(name)


def user_mention(user):
    name = get_user_name(user)
    user_id = user.get("id")

    return f'<a href="tg://user?id={user_id}">{name}</a>'


# ================= VERIFICATION =================

def verification_keyboard(movie_id, user_id):
    return {
        "inline_keyboard": [
            [{
                "text": "♻️ CLICK HERE TO VERIFY ♻️",
                "callback_data": f"verify:{movie_id}:{user_id}"
            }],
            [{
                "text": "⁉️ HOW TO VERIFY ⁉️",
                "url": HOW_TO_VERIFY_LINK
            }]
        ]
    }


def send_verification(chat_id, movie_id, user):
    mention = user_mention(user)

    message = (
        f"👋 <b><i>ʜᴇʟʟᴏ {mention},</i></b>\n\n"

        "<b><i>"
        "ʏᴏᴜʀ ᴅᴀɪʟʏ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ɪꜱ ᴘᴇɴᴅɪɴɢ. "
        "ᴄʟɪᴄᴋ ᴠᴇʀɪꜰʏ ʙᴇʟᴏᴡ ᴛᴏ ᴜɴʟᴏᴄᴋ "
        "ᴜɴʟɪᴍɪᴛᴇᴅ ᴀᴄᴄᴇꜱꜱ ᴜɴᴛɪʟ ʏᴏᴜʀ "
        "ɴᴇxᴛ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ᴄʏᴄʟᴇ."
        "</i></b>\n\n"

        '<a href="https://t.me/LoopsTv_Bot">'
        "<b><i>#ᴘʀᴏɢʀᴇꜱꜱ</i></b>"
        "</a>"
        " <b><i>1/3 ✓</i></b>\n\n"

        "<b><i>"
        "🚀 ᴡᴀɴᴛ ɪɴꜱᴛᴀɴᴛ ᴀᴄᴄᴇꜱꜱ ᴛᴏ "
        "ᴅɪʀᴇᴄᴛ ꜰɪʟᴇꜱ ᴡɪᴛʜᴏᴜᴛ ᴠᴇʀɪꜰʏɪɴɢ? "
        "ᴜᴘɢʀᴀᴅᴇ ᴛᴏ ᴏᴜʀ ᴘʀᴇᴍɪᴜᴍ "
        "ꜱᴇʀᴠɪᴄᴇ ᴛᴏᴅᴀʏ."
        "</i></b>"
    )

    return send_text(
        chat_id,
        message,
        verification_keyboard(movie_id, user["id"]),
        parse_mode="HTML"
    )


def send_verified_message(chat_id, movie_id, user):
    verified_image = get_setting("verified_image")

    user_id = user["id"]
    mention = user_mention(user)

    message = (
        f"👋 <b><i>ʜᴇʏ {mention},</i></b>\n\n"

        "<b><i>"
        "ʏᴏᴜ ʜᴀᴠᴇ ᴄᴏᴍᴘʟᴇᴛᴇᴅ "
        "ᴛʜᴇ 1ꜱᴛ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ✓"
        "</i></b>\n\n"

        "<b><i>"
        "ɴᴏᴡ ʏᴏᴜ ʜᴀᴠᴇ ᴜɴʟɪᴍɪᴛᴇᴅ "
        "ᴀᴄᴄᴇꜱꜱ ꜰᴏʀ ɴᴇxᴛ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ."
        "</i></b>"
    )

    keyboard = {
        "inline_keyboard": [[{
            "text": "✅ CLICK HERE TO GET FILE ✅",
            "callback_data": f"get:{movie_id}:{user_id}"
        }]]
    }

    if verified_image:
        return tg("sendPhoto", {
            "chat_id": chat_id,
            "photo": verified_image,
            "caption": message,
            "parse_mode": "HTML",
            "reply_markup": keyboard
        })

    return send_text(
        chat_id,
        "⚠️ Verified image not configured yet.\n\n" + message,
        keyboard,
        parse_mode="HTML"
    )


# ================= AUTO DELETE =================

def delete_later(chat_id, message_ids):
    time.sleep(300)

    file_message_id = message_ids[0]
    file_deleted = False

    for message_id in set(message_ids):
        if not message_id:
            continue

        result = tg("deleteMessage", {
            "chat_id": chat_id,
            "message_id": message_id
        })

        if result.get("ok"):
            print(f"Message {message_id} deleted successfully.")

            if message_id == file_message_id:
                file_deleted = True

        else:
            print(
                f"Message {message_id} deletion failed:",
                result
            )

    if file_deleted:
        send_text(
            chat_id,
            "ʏᴏᴜʀ ᴀʟʟ ᴠɪᴅᴇᴏꜱ/ꜰɪʟᴇꜱ "
            "ᴀʀᴇ ᴅᴇʟᴇᴛᴇᴅ ꜱᴜᴄᴄᴇꜱꜱꜰᴜʟʟʏ !\n"
            "ᴋɪɴᴅʟʏ ꜱᴇᴀʀᴄʜ ᴀɢᴀɪɴ"
        )


# ================= FILE DELIVERY =================

def deliver_file(chat_id, movie, verified_message_id=None):
    file_type = movie["file_type"]
    file_id = movie["file_id"]

    methods = {
        "document": "sendDocument",
        "video": "sendVideo",
        "audio": "sendAudio",
        "photo": "sendPhoto"
    }

    method = methods.get(file_type, "sendDocument")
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
        file_message_id = result["result"]["message_id"]

        warning_text = (
            "⚠️ ᴛʜɪꜱ ᴍᴏᴠɪᴇ ꜰɪʟᴇ/ᴠɪᴅᴇᴏ "
            "ᴡɪʟʟ ʙᴇ ᴅᴇʟᴇᴛᴇᴅ ɪɴ 5 ᴍɪɴᴜᴛᴇ\n\n"
            "ᴘʟᴇᴀꜱᴇ ᴘᴏʀᴡᴀʀᴅ ᴛʜɪꜱ ꜰɪʟᴇ "
            "ᴛᴏ ꜱᴏᴍᴇᴡʜᴇʀᴇ ᴇʟꜱᴇ & "
            "ꜱᴛᴀʀᴛ ᴅᴏᴡɴʟᴏᴀᴅɪɴɢ ᴛʜᴇʀᴇ"
        )

        warning_result = send_text(
            chat_id,
            warning_text,
            reply_to_message_id=file_message_id
        )

        warning_message_id = None

        if warning_result.get("ok"):
            warning_message_id = warning_result["result"]["message_id"]

        messages_to_delete = [
            file_message_id,
            warning_message_id,
            verified_message_id
        ]

        threading.Thread(
            target=delete_later,
            args=(chat_id, messages_to_delete),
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

    if user.get("id") != ADMIN_ID or chat.get("type") != "private":
        return

    if (
        message.get("photo")
        and message.get("caption", "").strip() == "/setverifiedimage"
    ):
        image_file_id = message["photo"][-1]["file_id"]

        save_setting("verified_image", image_file_id)

        send_text(
            chat_id,
            "✅ Verified image saved successfully!"
        )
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

    link = f"https://t.me/{get_bot_username()}?start={movie_id}"
    channel_id = get_channel()

    if channel_id:
        send_text(
            channel_id,
            (
                f"🎬 {html.escape(title)}\n"
                f"📦 Size: {format_size(file_size)}"
            ),
            {
                "inline_keyboard": [[{
                    "text": "📥 GET FILE",
                    "url": link
                }]]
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


# ================= CALLBACK HANDLER =================

def handle_callback(callback):
    data = callback.get("data", "")
    user = callback.get("from", {})
    user_id = user.get("id")

    callback_message = callback.get("message", {})
    chat_id = callback_message.get("chat", {}).get("id")

    if data == "coming_soon":
        tg("answerCallbackQuery", {
            "callback_query_id": callback["id"],
            "text": "Coming soon!"
        })
        return

    parts = data.split(":")

    if len(parts) != 3:
        tg("answerCallbackQuery", {
            "callback_query_id": callback["id"],
            "text": "Invalid request."
        })
        return

    action, movie_id, owner_id = parts

    if not movie_id.isdigit() or not owner_id.isdigit():
        return

    movie_id = int(movie_id)
    owner_id = int(owner_id)

    if user_id != owner_id:
        tg("answerCallbackQuery", {
            "callback_query_id": callback["id"],
            "text": "This button is not for you."
        })
        return

    if action == "verify":
        tg("answerCallbackQuery", {
            "callback_query_id": callback["id"],
            "text": "Demo verification completed!"
        })

        send_verified_message(chat_id, movie_id, user)
        return

    if action == "get":
        tg("answerCallbackQuery", {
            "callback_query_id": callback["id"],
            "text": "Sending your file..."
        })

        movie = get_movie(movie_id)

        if movie:
            verified_message_id = callback_message.get("message_id")

            deliver_file(
                chat_id,
                movie,
                verified_message_id
            )
        else:
            send_text(chat_id, "❌ File not found.")

        return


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
        handle_callback(callback)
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

        if user_id == ADMIN_ID and message.get("photo"):
            if message.get("caption", "").strip() == "/setverifiedimage":
                receive_upload(message)
                return

        if text.startswith("/start"):
            parts = text.split(maxsplit=1)

            if len(parts) == 2 and parts[1].isdigit():
                movie_id = int(parts[1])
                movie = get_movie(movie_id)

                if movie:
                    send_verification(chat_id, movie_id, user)
                else:
                    send_text(chat_id, "❌ File not found.")

            else:
                send_text(
                    chat_id,
                    "👋 Welcome to LoopsTV!\n\n"
                    "Send a movie file here to upload it (Admin only).\n\n"
                    "To set verified image, send the image with caption:\n"
                    "/setverifiedimage"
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
        return jsonify({"ok": Fa
