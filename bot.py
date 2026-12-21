
import os
import re
import time
import uuid
import html
import threading
import requests
import psycopg

from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request, jsonify
from psycopg.rows import dict_row


# ==================================================
# CONFIG
# ==================================================

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]
BASE_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
WEBHOOK_PATH = "/telegram-webhook"
WEBHOOK_SECRET = BOT_TOKEN.replace(":", "")

BACKUP_LINK = "https://t.me/+1ayebiUkHWg2MmI1"
HOW_TO_VERIFY_LINK = "https://t.me/How_opens/3"

BOT_USERNAME = None
IST = ZoneInfo("Asia/Kolkata")

PAGE_SIZE = 10
DELETE_AFTER_SECONDS = 300

app = Flask(__name__)


# ==================================================
# DATABASE
# ==================================================

def db():
    return psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row
    )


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

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_verifications (
                user_id BIGINT PRIMARY KEY,
                verified_date DATE NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS search_sessions (
                token TEXT PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                query TEXT NOT NULL,
                language TEXT DEFAULT '',
                quality TEXT DEFAULT '',
                season TEXT DEFAULT '',
                page INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS movies_title_idx
            ON movies (id DESC)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS search_sessions_created_idx
            ON search_sessions (created_at)
        """)

    print("Database initialized successfully.")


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
        """, (
            title,
            file_id,
            file_type,
            file_size
        )).fetchone()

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


# ==================================================
# DAILY VERIFICATION
# ==================================================

def today_ist():
    return datetime.now(IST).date()


def is_user_verified(user_id):
    with db() as conn:
        row = conn.execute("""
            SELECT verified_date
            FROM user_verifications
            WHERE user_id = %s
        """, (user_id,)).fetchone()

    if not row:
        return False

    return row["verified_date"] == today_ist()


def save_user_verification(user_id):
    with db() as conn:
        conn.execute("""
            INSERT INTO user_verifications
            (user_id, verified_date)
            VALUES (%s, %s)
            ON CONFLICT (user_id)
            DO UPDATE SET verified_date = EXCLUDED.verified_date
        """, (
            user_id,
            today_ist()
        ))


# ==================================================
# SEARCH SESSION
# ==================================================

def create_search_session(chat_id, user_id, query):
    token = uuid.uuid4().hex[:10]

    with db() as conn:
        conn.execute("""
            INSERT INTO search_sessions
            (token, chat_id, user_id, query)
            VALUES (%s, %s, %s, %s)
        """, (
            token,
            chat_id,
            user_id,
            query
        ))

    return token


def get_search_session(token):
    with db() as conn:
        return conn.execute("""
            SELECT *
            FROM search_sessions
            WHERE token = %s
        """, (token,)).fetchone()


def update_search_session(token, **fields):
    allowed = {
        "language",
        "quality",
        "season",
        "page"
    }

    fields = {
        key: value
        for key, value in fields.items()
        if key in allowed
    }

    if not fields:
        return

    assignments = ", ".join(
        f"{key} = %s" for key in fields
    )

    values = list(fields.values())
    values.append(token)

    with db() as conn:
        conn.execute(
            f"""
            UPDATE search_sessions
            SET {assignments}
            WHERE token = %s
            """,
            values
        )


# ==================================================
# TELEGRAM API
# ==================================================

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


def answer_callback(callback_id, text=""):
    return tg("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text
    })


def edit_search_message(chat_id, message_id, text, keyboard):
    return tg("editMessageText", {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": keyboard
    })


# ==================================================
# BASIC HELPERS
# ==================================================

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


def get_bot_username():
    global BOT_USERNAME

    if not BOT_USERNAME:
        info = tg("getMe").get("result", {})
        BOT_USERNAME = info.get(
            "username",
            "LoopsTv_Bot"
        )

    return BOT_USERNAME


def get_user_name(user):
    name = user.get("first_name") or "User"

    if user.get("last_name"):
        name += " " + user["last_name"]

    return html.escape(name)


def user_mention(user):
    name = get_user_name(user)
    user_id = user.get("id")

    return f'<a href="tg://user?id={user_id}">{name}</a>'


# ==================================================
# LANGUAGE DETECTION
# ==================================================

LANGUAGE_OPTIONS = [
    ("Hindi", "hindi"),
    ("English", "english"),
    ("Bengali", "bengali"),
    ("Tamil", "tamil"),
    ("Telugu", "telugu"),
    ("Marathi", "marathi"),
    ("Malayalam", "malayalam"),
    ("Kannada", "kannada"),
    ("Dual Audio", "dual")
]


def detect_language(title):
    name = clean_name(title)

    if (
        "dual audio" in name
        or "dualaudio" in name
        or "dual" in name
    ):
        return "dual"

    language_words = {
        "hindi": [
            "hindi", "hin"
        ],
        "english": [
            "english", "eng"
        ],
        "bengali": [
            "bengali", "bangla"
        ],
        "tamil": [
            "tamil", "tam"
        ],
        "telugu": [
            "telugu", "tel"
        ],
        "marathi": [
            "marathi", "mar"
        ],
        "malayalam": [
            "malayalam", "mal"
        ],
        "kannada": [
            "kannada", "kan"
        ]
    }

    words = set(name.split())

    for language, aliases in language_words.items():
        if any(alias in words for alias in aliases):
            return language

    return ""


# ==================================================
# QUALITY DETECTION
# ==================================================

QUALITY_OPTIONS = [
    ("480p", "480p"),
    ("720p", "720p"),
    ("1080p", "1080p"),
    ("2160p / 4K", "2160p")
]


def detect_quality(title):
    name = title.lower()

    if "2160p" in name or "4k" in name:
        return "2160p"

    if "1080p" in name:
        return "1080p"

    if "720p" in name:
        return "720p"

    if "480p" in name:
        return "480p"

    return ""


# ==================================================
# SEASON DETECTION
# ==================================================

def detect_season(title):
    match = re.search(
        r"(?:season[\s._-]*|s)(0?[1-9]|1[0-2])",
        title,
        re.IGNORECASE
    )

    if not match:
        return ""

    number = int(match.group(1))

    return f"S{number:02d}"


# ==================================================
# MOVIE SEARCH
# ==================================================

def search_movies(query, language="", quality="", season=""):
    q = clean_name(query)

    if len(q) < 2:
        return []

    with db() as conn:
        rows = conn.execute("""
            SELECT *
            FROM movies
            ORDER BY id DESC
            LIMIT 1000
        """).fetchall()

    results = []

    for movie in rows:
        title = clean_name(movie["title"])

        if not (
            q == title
            or q in title
            or title in q
        ):
            continue

        if language:
            if detect_language(movie["title"]) != language:
                continue

        if quality:
            if detect_quality(movie["title"]) != quality:
                continue

        if season:
            if detect_season(movie["title"]) != season:
                continue

        results.append(movie)

    return results


# ==================================================
# SEARCH RESULT DESIGN
# ==================================================

def create_search_result(
    query,
    results,
    user,
    elapsed,
    page=1,
    total_pages=1
):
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

    for index, movie in enumerate(
        results,
        start=((page - 1) * PAGE_SIZE) + 1
    ):
        link = (
            f"https://t.me/{bot_username}"
            f"?start={movie['id']}"
        )

        title = html.escape(movie["title"])
        size = format_size(movie["file_size"])

        movie_links.append(
            f'<a href="{link}"><b>'
            f'{index}. [{size}] {title}'
            f'</b></a>'
        )

    if movie_links:
        lines.append("\n\n".join(movie_links))
    else:
        lines.append("❌ NO FILES FOUND")

    lines.extend([
        "",
        f"<b>Page {page}/{total_pages}</b>"
    ])

    return "\n".join(lines)


# ==================================================
# FOOTER KEYBOARD
# ==================================================

def footer_keyboard(token, page=1, total_pages=1):
    bot_username = get_bot_username()

    send_all_link = (
        f"https://t.me/{bot_username}"
        f"?start=all_{token}"
    )

    remove_ads_link = (
        f"https://t.me/{bot_username}"
        f"?start=removeads"
    )

    previous_page = max(1, page - 1)
    next_page = min(total_pages, page + 1)

    return {
        "inline_keyboard": [
            [
                {
                    "text": "REMOVE ADS",
                    "url": remove_ads_link
                },
                {
                    "text": "SEND ALL",
                    "url": send_all_link
                }
            ],
            [
                {
                    "text": "QUALITY",
                    "callback_data": f"qualitymenu:{token}"
                },
                {
                    "text": "LANGUAGE",
                    "callback_data": f"langmenu:{token}"
                },
                {
                    "text": "SEASON",
                    "callback_data": f"seasonmenu:{token}"
                }
            ],
            [
                {
                    "text": "≪ BACK",
                    "callback_data": f"page:{token}:{previous_page}"
                },
                {
                    "text": f"{page}/{total_pages}",
                    "callback_data": f"page:{token}:{page}"
                },
                {
                    "text": "NEXT ≫",
                    "callback_data": f"page:{token}:{next_page}"
                }
            ]
        ]
    }


# ==================================================
# RENDER SEARCH SESSION
# ==================================================

def render_search_session(token, callback_message=None):
    session = get_search_session(token)

    if not session:
        return

    query = session["query"]
    page = max(1, int(session["page"]))

    all_results = search_movies(
        query,
        session["language"],
        session["quality"],
        session["season"]
    )

    total_results = len(all_results)
    total_pages = max(
        1,
        (total_results + PAGE_SIZE - 1) // PAGE_SIZE
    )

    page = min(page, total_pages)

    start = (page - 1) * PAGE_SIZE
    results = all_results[start:start + PAGE_SIZE]

    update_search_session(
        token,
        page=page
    )

    user = {
        "id": session["user_id"],
        "first_name": "User"
    }

    elapsed = 0.00

    result_text = create_search_result(
        query,
        results,
        user,
        elapsed,
        page,
        total_pages
    )

    keyboard = footer_keyboard(
        token,
        page,
        total_pages
    )

    if callback_message:
        edit_search_message(
            callback_message["chat"]["id"],
            callback_message["message_id"],
            result_text,
            keyboard
        )

    return result_text, keyboard


# ==================================================
# FILTER MENUS
# ==================================================

def language_keyboard(token):
    buttons = []

    for name, value in LANGUAGE_OPTIONS:
        buttons.append([{
            "text": name,
            "callback_data": f"lang:{token}:{value}"
        }])

    buttons.append([{
        "text": "CLEAR LANGUAGE",
        "callback_data": f"lang:{token}:clear"
    }])

    buttons.append([{
        "text": "≪ BACK TO RESULTS",
        "callback_data": f"back:{token}"
    }])

    return {
        "inline_keyboard": buttons
    }


def quality_keyboard(token):
    buttons = []

    for name, value in QUALITY_OPTIONS:
        buttons.append([{
            "text": name,
            "callback_data": f"quality:{token}:{value}"
        }])

    buttons.append([{
        "text": "CLEAR QUALITY",
        "callback_data": f"quality:{token}:clear"
    }])

    buttons.append([{
        "text": "≪ BACK TO RESULTS",
        "callback_data": f"back:{token}"
    }])

    return {
        "inline_keyboard": buttons
    }


def season_keyboard(token):
    buttons = []

    for number in range(1, 13):
        season = f"S{number:02d}"

        buttons.append([{
            "text": f"Season {number:02d}",
            "callback_data": f"season:{token}:{season}"
        }])

    buttons.append([{
        "text": "CLEAR SEASON",
        "callback_data": f"season:{token}:clear"
    }])

    buttons.append([{
        "text": "≪ BACK TO RESULTS",
        "callback_data": f"back:{token}"
    }])

    return {
        "inline_keyboard": buttons
    }


# ==================================================
# VERIFICATION KEYBOARD
# ==================================================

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


def verification_all_keyboard(token, user_id):
    return {
        "inline_keyboard": [
            [{
                "text": "♻️ CLICK HERE TO VERIFY ♻️",
                "callback_data": f"verifyall:{token}:{user_id}"
            }],
            [{
                "text": "⁉️ HOW TO VERIFY ⁉️",
                "url": HOW_TO_VERIFY_LINK
            }]
        ]
    }


# ==================================================
# SEND VERIFICATION
# ==================================================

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


def send_verification_all(chat_id, token, user):
    mention = user_mention(user)

    message = (
        f"👋 <b><i>ʜᴇʟʟᴏ {mention},</i></b>\n\n"
        "<b><i>"
        "ʏᴏᴜʀ 
