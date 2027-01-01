import os
import re
import time
import uuid
import secrets
import html
import threading
from difflib import SequenceMatcher
import requests
import psycopg
from urllib.parse import quote_plus

from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request, jsonify
from psycopg.rows import dict_row


# ==================================================
# CONFIG
# ==================================================

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])  # Owner
SECOND_ADMIN_ID = 8841461681  # Upload/delete/delete-latest only
DATABASE_URL = os.environ["DATABASE_URL"]
BASE_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
WEBHOOK_PATH = "/telegram-webhook"
WEBHOOK_SECRET = BOT_TOKEN.replace(":", "")

BACKUP_LINK = "https://t.me/+1ayebiUkHWg2MmI1"
HOW_TO_VERIFY_LINK = "https://t.me/How_opens/5"
VPLINK_API_TOKEN = os.environ.get("VPLINK_API_TOKEN", "").strip()
VPLINK_API_URL = "https://vplink.in/api"
VERIFY_TOKEN_MINUTES = 10

BOT_USERNAME = None
IST = ZoneInfo("Asia/Kolkata")

PAGE_SIZE = 10
DELETE_AFTER_SECONDS = 300
GROUP_MESSAGE_DELETE_SECONDS = 30 * 60
GROUP_DELETE_LOCK_ID = 782341906


def is_upload_admin(user_id):
    return user_id in (ADMIN_ID, SECOND_ADMIN_ID)

app = Flask(__name__)


# ==================================================
# DATABASE
# ==================================================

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

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_verifications (
                user_id BIGINT PRIMARY KEY,
                verified_date DATE NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS verification_tokens (
                token TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                movie_id INTEGER NULL,
                session_token TEXT NULL,
                expires_at TIMESTAMP NOT NULL,
                used_at TIMESTAMP NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
                requester TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            ALTER TABLE search_sessions
            ADD COLUMN IF NOT EXISTS requester TEXT DEFAULT ''
        """)

        conn.execute("""
            ALTER TABLE search_sessions
            ADD COLUMN IF NOT EXISTS elapsed REAL DEFAULT 0
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS movies_title_idx
            ON movies (id DESC)
        """)

        # Optional PostgreSQL trigram index: accelerates title substring/fuzzy lookup.
        # If the database role cannot install the extension, normal search still works
        # through the safe full-scan fallback in search_movies().
        try:
            with conn.transaction():
                conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS movies_title_trgm_idx
                    ON movies USING GIN (lower(title) gin_trgm_ops)
                """)
        except Exception as exc:
            print(f"Trigram search index unavailable; fallback search will be used: {exc}")

        conn.execute("""
            CREATE INDEX IF NOT EXISTS search_sessions_created_idx
            ON search_sessions (created_at)
        """)

        # Persistent per-message deletion queue for group requests/results.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS group_message_deletions (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                delete_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS group_message_deletions_due_idx
            ON group_message_deletions (delete_at)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS protected_group_messages (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                protected_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, message_id)
            )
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
        """, (title, file_id, file_type, file_size)).fetchone()
        return row["id"]


def find_movie_by_normalized_title(title):
    """Exact cleaned-title duplicate check; quality/resolution remains part of title."""
    wanted = clean_name(clean_movie_title(title))
    if not wanted:
        return None
    with db() as conn:
        rows = conn.execute("SELECT id, title, file_id FROM movies ORDER BY id ASC").fetchall()
    for row in rows:
        existing = clean_name(clean_movie_title(row["title"]))
        if existing == wanted:
            return row
    return None


def get_movie(movie_id):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM movies WHERE id = %s",
            (movie_id,)
        ).fetchone()


def delete_movie(movie_id):
    """Delete only the database record; Telegram/channel copies remain."""
    with db() as conn:
        return conn.execute(
            "DELETE FROM movies WHERE id = %s RETURNING id, title",
            (movie_id,)
        ).fetchone()



def count_latest_movies(limit):
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM ("
            "SELECT id FROM movies ORDER BY id DESC LIMIT %s"
            ") AS latest",
            (limit,)
        ).fetchone()
        return row["total"]


def delete_latest_movies(limit):
    """Remove the newest database records only; Telegram/channel copies remain."""
    with db() as conn:
        return conn.execute(
            """
            DELETE FROM movies
            WHERE id IN (
                SELECT id FROM movies
                ORDER BY id DESC
                LIMIT %s
            )
            RETURNING id, title
            """,
            (limit,)
        ).fetchall()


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

    return bool(row and row["verified_date"] == today_ist())


def save_user_verification(user_id):
    with db() as conn:
        conn.execute("""
            INSERT INTO user_verifications
            (user_id, verified_date)
            VALUES (%s, %s)
            ON CONFLICT (user_id)
            DO UPDATE SET verified_date = EXCLUDED.verified_date
        """, (user_id, today_ist()))


# ==================================================
# SEARCH SESSION
# ==================================================

def create_search_session(chat_id, user_id, query, requester="", elapsed=0):
    token = uuid.uuid4().hex[:10]

    with db() as conn:
        conn.execute("""
            INSERT INTO search_sessions
            (token, chat_id, user_id, query, requester, elapsed)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (token, chat_id, user_id, query, requester, elapsed))

    return token


def get_search_session(token):
    with db() as conn:
        return conn.execute("""
            SELECT *
            FROM search_sessions
            WHERE token = %s
        """, (token,)).fetchone()


def update_search_session(token, **fields):
    allowed = {"language", "quality", "season", "page"}
    fields = {k: v for k, v in fields.items() if k in allowed}

    if not fields:
        return

    assignments = ", ".join(f"{key} = %s" for key in fields)
    values = list(fields.values()) + [token]

    with db() as conn:
        conn.execute(
            f"UPDATE search_sessions SET {assignments} WHERE token = %s",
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
        print("Telegram API error:", repr(e))
        return {}


def schedule_group_message_delete(chat_id, message_id, delay=GROUP_MESSAGE_DELETE_SECONDS):
    """Schedule one group message for deletion relative to its own arrival time."""
    if not chat_id or not message_id:
        return
    with db() as conn:
        conn.execute("""
            INSERT INTO group_message_deletions (chat_id, message_id, delete_at)
            VALUES (%s, %s, CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'))
            ON CONFLICT (chat_id, message_id)
            DO UPDATE SET delete_at = EXCLUDED.delete_at
        """, (chat_id, message_id, int(delay)))


def protect_pinned_group_message(chat_id, message_id):
    if not chat_id or not message_id:
        return
    with db() as conn:
        conn.execute("""
            INSERT INTO protected_group_messages (chat_id, message_id)
            VALUES (%s, %s) ON CONFLICT DO NOTHING
        """, (chat_id, message_id))
        conn.execute("""
            DELETE FROM group_message_deletions
            WHERE chat_id = %s AND message_id = %s
        """, (chat_id, message_id))


def is_group_admin_or_owner(chat_id, user):
    """Fail closed: if Telegram status cannot be checked, do not delete the message."""
    user_id = user.get("id") if user else None
    if not user_id:
        return True
    if int(user_id) == ADMIN_ID:
        return True
    result = tg("getChatMember", {"chat_id": chat_id, "user_id": user_id})
    if not result.get("ok"):
        print("Could not verify group member status; protecting message:", result)
        return True
    status = (result.get("result") or {}).get("status", "")
    return status in ("creator", "administrator")


def group_deletion_worker():
    """One PostgreSQL-advisory-locked worker handles durable deletion deadlines."""
    lock_conn = None
    try:
        lock_conn = psycopg.connect(DATABASE_URL, autocommit=True)
        locked = lock_conn.execute(
            "SELECT pg_try_advisory_lock(%s)", (GROUP_DELETE_LOCK_ID,)
        ).fetchone()[0]
        if not locked:
            print("Group deletion worker already running in another process.")
            return

        print("Group message deletion worker started (30 minutes per message).")
        while True:
            try:
                with db() as conn:
                    due = conn.execute("""
                        SELECT q.chat_id, q.message_id
                        FROM group_message_deletions q
                        WHERE q.delete_at <= CURRENT_TIMESTAMP
                        ORDER BY q.delete_at
                        LIMIT 50
                    """).fetchall()

                for item in due:
                    chat_id = item["chat_id"]
                    message_id = item["message_id"]
                    with db() as conn:
                        protected = conn.execute("""
                            SELECT 1 FROM protected_group_messages
                            WHERE chat_id = %s AND message_id = %s
                        """, (chat_id, message_id)).fetchone()

                    if not protected:
                        # Also protect the currently pinned message if Telegram exposes it.
                        chat_info = tg("getChat", {"chat_id": chat_id})
                        pinned = (chat_info.get("result") or {}).get("pinned_message") or {}
                        if pinned.get("message_id") == message_id:
                            protect_pinned_group_message(chat_id, message_id)
                            protected = True

                    if not protected:
                        result = tg("deleteMessage", {
                            "chat_id": chat_id,
                            "message_id": message_id
                        })
                        if not result.get("ok"):
                            print("Scheduled group deletion failed:", result)

                    with db() as conn:
                        conn.execute("""
                            DELETE FROM group_message_deletions
                            WHERE chat_id = %s AND message_id = %s
                        """, (chat_id, message_id))
            except Exception as e:
                print("Group deletion worker error:", repr(e))
            time.sleep(5)
    except Exception as e:
        print("Could not start group deletion worker:", repr(e))
    finally:
        if lock_conn:
            try:
                lock_conn.close()
            except Exception:
                pass


def send_text(
    chat_id,
    text,
    keyboard=None,
    reply_to_message_id=None,
    parse_mode=None,
    auto_delete_seconds=None
):
    data = {"chat_id": chat_id, "text": text}

    if keyboard:
        data["reply_markup"] = keyboard

    if reply_to_message_id:
        data["reply_to_message_id"] = reply_to_message_id
        data["allow_sending_without_reply"] = True

    if parse_mode:
        data["parse_mode"] = parse_mode

    result = tg("sendMessage", data)
    if auto_delete_seconds and result.get("ok"):
        sent_message = result.get("result") or {}
        if (sent_message.get("chat") or {}).get("type") in ("group", "supergroup"):
            schedule_group_message_delete(
                sent_message["chat"]["id"],
                sent_message["message_id"],
                auto_delete_seconds
            )
    return result


def answer_callback(callback_id, text="", show_alert=False):
    return tg("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text,
        "show_alert": show_alert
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


def clean_movie_title(raw_title):
    """Keep only the movie/show title; remove Join and branding footer lines."""
    if not raw_title:
        return ""

    kept_lines = []
    for line in str(raw_title).replace("\r", "").splitlines():
        value = line.strip()
        if not value:
            continue

        # Remove either Join footer form (including emoji + Markdown links):
        #   ⚡️Join: https://t.me/...
        #   ♻️ Join: [https://t.me/](https://t.me/...)
        #   [**⚡️Join: https://t.me/**](https://t.me/...?start=...)
        #   ⚜ Join:-[https://t.me/...](https://t.me/...)
        # If Join appears after title text on the same line, keep only the title.
        join_marker = re.search(
            r"(?:&#x20;)?(?:\[)?(?:\*\*)?(?:⚡️|♻️|⚜️?)?\s*join\s*[:-]?",
            value,
            flags=re.IGNORECASE
        )
        if join_marker:
            value = value[:join_marker.start()].rstrip(" -_|•")

        if not value:
            continue

        # Stop at LoopsTv/AapkaFreeTv branding markers.
        marker = re.search(
            r"(?:AapkaFreeTv|LoopsTv|@LoopsTv_Bot|@App_Zone2)",
            value,
            flags=re.IGNORECASE
        )
        if marker:
            value = value[:marker.start()].rstrip(" -_|•")

        # Remove leftover Markdown bold wrappers from truncated footer lines.
        value = value.replace("**", "").strip()
        if not value or not re.search(r"[A-Za-z0-9]", value):
            continue

        lower = value.lower()
        if "powered by" in lower:
            continue
        if re.fullmatch(r"[-\s⚡️♻️]*join\s+backup\s+channel.*", lower):
            continue

        # Remove unrelated Telegram links and bot identifiers from the title.
        value = re.sub(r"https?://t\.me/\+?[A-Za-z0-9_/?=&-]+", "", value, flags=re.IGNORECASE)
        value = re.sub(r"@LoopsTv_Bot", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\bLoopsTv_bot\.py\b", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\s*[|•]+\s*", " ", value)
        value = re.sub(r"\s{2,}", " ", value).strip(" -|•_\t")

        if value:
            kept_lines.append(value)

    return "\n".join(kept_lines).strip()


def count_titles_to_clean():
    with db() as conn:
        rows = conn.execute("SELECT title FROM movies").fetchall()
    return sum(
        1 for row in rows
        if clean_movie_title(row["title"]) != row["title"]
    )


def clean_all_movie_titles():
    updated = 0
    with db() as conn:
        rows = conn.execute("SELECT id, title FROM movies").fetchall()
        for row in rows:
            cleaned = clean_movie_title(row["title"])
            if cleaned and cleaned != row["title"]:
                conn.execute(
                    "UPDATE movies SET title = %s WHERE id = %s",
                    (cleaned, row["id"])
                )
                updated += 1
    return updated


def get_bot_username():
    global BOT_USERNAME

    if not BOT_USERNAME:
        info = tg("getMe").get("result", {})
        BOT_USERNAME = info.get("username", "LoopsTv_Bot")

    return BOT_USERNAME


def get_user_name(user):
    name = user.get("first_name") or "User"
    if user.get("last_name"):
        name += " " + user["last_name"]
    return html.escape(name)


def user_mention(user):
    return (
        f'<a href="tg://user?id={user.get("id")}">'
        f'{get_user_name(user)}</a>'
    )


def requested_by_name(user):
    if user.get("username"):
        return "@" + user["username"]

    return (
        (user.get("first_name") or "User")
        + (" " + user["last_name"] if user.get("last_name") else "")
    )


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
    words = set(name.split())

    if "dual" in words or "dualaudio" in name:
        return "dual"

    language_words = {
        "hindi": ["hindi", "hin"],
        "english": ["english", "eng"],
        "bengali": ["bengali", "bangla"],
        "tamil": ["tamil", "tam"],
        "telugu": ["telugu", "tel"],
        "marathi": ["marathi", "mar"],
        "malayalam": ["malayalam", "mal"],
        "kannada": ["kannada", "kan"]
    }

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

    if "2160p" in name or re.search(r"\b4k\b", name):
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

    return f"S{int(match.group(1)):02d}"


# ==================================================
# MOVIE SEARCH
# ==================================================

def title_match_score(query, raw_title):
    """Match complete titles, partial word searches, and small spelling mistakes."""
    q = clean_name(query)
    title = clean_name(clean_movie_title(raw_title) or raw_title)

    if not q or not title:
        return 0.0

    # Exact phrase or a continuous part of the saved title.
    if q == title or q in title:
        return 1.0

    ignored_query_words = {"the", "and", "a", "an", "of", "movie", "movies", "film", "films", "web", "series", "show", "shows"}
    query_words = [word for word in q.split() if word not in ignored_query_words]
    title_words = title.split()

    if not query_words:
        return 0.0

    matched = 0
    fuzzy_total = 0.0

    for query_word in query_words:
        best = 0.0
        for title_word in title_words:
            if title_word == query_word:
                best = 1.0
                break

            # A user may enter only the beginning of a title word.
            if len(query_word) >= 3 and title_word.startswith(query_word):
                best = max(best, 0.97)
                continue

            # Allow small typos, but avoid fuzzy matches for very short words.
            if len(query_word) >= 4:
                ratio = SequenceMatcher(None, query_word, title_word).ratio()
                minimum = 0.78 if len(query_word) >= 5 else 0.84
                if ratio >= minimum:
                    best = max(best, ratio)

        if best:
            matched += 1
            fuzzy_total += best

    # For one-word searches, that word must match. For longer searches,
    # allow one or two extra/incorrect words while requiring most of the
    # meaningful title words to match.
    required_matches = 1 if len(query_words) == 1 else (2 * len(query_words) + 2) // 3
    if matched < required_matches:
        return 0.0

    return fuzzy_total / len(query_words)


def title_match_position(query, raw_title):
    """Return the earliest word position where the search query appears."""
    q = clean_name(query)
    title = clean_name(clean_movie_title(raw_title) or raw_title)
    ignored = {"the", "and", "a", "an", "of", "movie", "movies", "film", "films", "web", "series", "show", "shows"}
    query_words = [word for word in q.split() if word not in ignored]
    title_words = title.split()

    if not query_words or not title_words:
        return 10**6

    # Prefer the earliest exact phrase position.
    phrase = " ".join(query_words)
    title_text = " ".join(title_words)
    phrase_words = phrase.split()
    for index in range(len(title_words) - len(phrase_words) + 1):
        if title_words[index:index + len(phrase_words)] == phrase_words:
            return index

    # For one-word/partial searches, rank by the first matching title word.
    positions = []
    for query_word in query_words:
        for index, title_word in enumerate(title_words):
            if title_word == query_word or (len(query_word) >= 3 and title_word.startswith(query_word)):
                positions.append(index)
                break
            if len(query_word) >= 4 and SequenceMatcher(None, query_word, title_word).ratio() >= (0.78 if len(query_word) >= 5 else 0.84):
                positions.append(index)
                break
    return min(positions) if positions else 10**6


def search_movies(query, language="", quality="", season=""):
    q = clean_name(query)

    if len(q) < 2:
        return []

    # Build a broad SQL candidate filter first. The trigram index handles typos;
    # ILIKE handles exact/partial words (including underscores in stored titles).
    words = q.split()
    phrase_pattern = "%" + "%".join(words) + "%"
    word_patterns = [f"%{word}%" for word in words]

    where_parts = ["lower(title) LIKE %s", "lower(title) %% %s"]
    params = [phrase_pattern, q]
    if len(word_patterns) > 1:
        where_parts.append("(" + " AND ".join("lower(title) LIKE %s" for _ in word_patterns) + ")")
        params.extend(word_patterns)

    with db() as conn:
        try:
            # Lower threshold catches small spelling mistakes; the GIN index
            # prevents Python from comparing every one of the 100,000 rows.
            with conn.transaction():
                conn.execute("SET LOCAL pg_trgm.similarity_threshold = '0.08'")
                rows = conn.execute(f"""
                    SELECT *
                    FROM movies
                    WHERE {' OR '.join(where_parts)}
                    ORDER BY id DESC
                    LIMIT 100000
                """, tuple(params)).fetchall()
        except Exception as exc:
            # Older PostgreSQL setups may not have pg_trgm permissions/extension.
            # Keep the bot functional rather than failing the user's search.
            print(f"Optimized search unavailable; using fallback scan: {exc}")
            with conn.transaction():
                rows = conn.execute("""
                    SELECT *
                    FROM movies
                    ORDER BY id DESC
                    LIMIT 100000
                """).fetchall()

    results = []

    for movie in rows:
        score = title_match_score(query, movie["title"])
        if score == 0.0:
            continue

        if language and detect_language(movie["title"]) != language:
            continue

        if quality and detect_quality(movie["title"]) != quality:
            continue

        if season and detect_season(movie["title"]) != season:
            continue

        position = title_match_position(query, movie["title"])
        results.append((score, position, movie))

    # Best match first, then the query word closest to the beginning of the title,
    # then newer uploads when both match quality and position are equal.
    results.sort(key=lambda item: (item[0], -item[1], item[2]["id"]), reverse=True)
    return [movie for _, _, movie in results]


# ==================================================
# NO FILES FOUND MESSAGE
# ==================================================

def no_files_message(query):
    safe_query = html.escape(query)
    return (
        f"sᴏʀʀʏ ɴᴏ ꜰɪʟᴇs ᴡᴇʀᴇ ꜰᴏᴜɴᴅ ꜰᴏʀ ʏᴏᴜʀ ʀᴇǫᴜᴇꜱᴛ {safe_query} 😕\n\n"
        "ᴄʜᴇᴄᴋ ʏᴏᴜʀ sᴘᴇʟʟɪɴɢ ɪɴ ɢᴏᴏɢʟᴇ ᴀɴᴅ ᴛʀʏ ᴀɢᴀɪɴ 😃\n\n"
        "📝 ᴍᴏᴠɪᴇ ʀᴇǫᴜᴇsᴛ ꜰᴏʀᴍᴀᴛ 👇\n\n"
        "⚜️ ᴇxᴀᴍᴘʟᴇ : Jawan or Jawan 2023\n\n"
        "📝 ꜱᴇʀɪᴇs ʀᴇǫᴜᴇsᴛ ꜰᴏʀᴍᴀᴛ 👇\n\n"
        "⚜️ ᴇxᴀᴍᴘʟᴇ : Loki S01 or Loki S01E04 or Lucifer S03E24\n\n"
        "🚯 ᴅᴏɴᴛ ᴜꜱᴇ ➠ ':(!,./)"
    )


def no_files_keyboard(query):
    google_url = "https://www.google.com/search?q=" + quote_plus(query)
    return {
        "inline_keyboard": [[{
            "text": "🔎 CHECK SPELLING ON GOOGLE 🔎",
            "url": google_url
        }]]
    }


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
    # Branded search header plus numbered, clickable file titles.
    bot_username = get_bot_username()
    movie_links = []
    try:
        first_number = (max(1, int(page)) - 1) * PAGE_SIZE + 1
    except (TypeError, ValueError):
        first_number = 1

    requester = (user or {}).get("first_name") or "User"
    requester = html.escape(str(requester))
    safe_query = html.escape(str(query))

    for number, movie in enumerate(results, start=first_number):
        link = f"https://t.me/{bot_username}?start={movie['id']}"
        title = html.escape(clean_movie_title(movie["title"]) or movie["title"])
        size = format_size(movie.get("file_size", 0))
        movie_links.append(
            f'{number}. <a href="{link}"><b>[{html.escape(size)}] {title}</b></a>'
        )

    if not movie_links:
        return "❌ NO FILES FOUND"

    try:
        elapsed_text = f"{max(0, float(elapsed)):.2f} Seconds"
    except (TypeError, ValueError):
        elapsed_text = "—"

    header = (
        f"🏷 <b>ᴛɪᴛʟᴇ :</b> {safe_query}\n"
        f"⏰ <b>ʀᴇsᴜʟᴛ ɪɴ :</b> {elapsed_text}\n\n"
        f"📝 <b>ʀᴇǫᴜᴇsᴛᴇᴅ ʙʏ :</b> {requester}\n"
        f"⚜️ <b>ᴘᴏᴡᴇʀᴇᴅ ʙʏ :</b> ⚡ LoopsTv\n\n"
        f"<u><b>ʏᴏᴜʀ ʀᴇǫᴜᴇsᴛᴇᴅ ꜰɪʟᴇs ᴀʀᴇ ʜᴇʀᴇ</b></u>"
    )
    return header + "\n\n" + "\n\n".join(movie_links)


# ==================================================
# FOOTER KEYBOARD
# ==================================================

def footer_keyboard(token, page=1, total_pages=1):
    bot_username = get_bot_username()

    rows = [
        [
            {
                "text": "REMOVE ADS",
                "url": f"https://t.me/{bot_username}?start=removeads"
            },
            {
                "text": "SEND ALL",
                "url": f"https://t.me/{bot_username}?start=all_{token}"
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
        ]
    ]

    if page < total_pages:
        rows.append([
            {
                "text": "≪ BACK",
                "callback_data": f"page:{token}:{max(1, page - 1)}"
            },
            {
                "text": f"{page}/{total_pages}",
                "callback_data": f"page:{token}:{page}"
            },
            {
                "text": "NEXT ≫",
                "callback_data": f"page:{token}:{min(total_pages, page + 1)}"
            }
        ])
    else:
        if total_pages > 1:
            rows.append([
                {
                    "text": "≪ BACK",
                    "callback_data": f"page:{token}:{max(1, page - 1)}"
                },
                {
                    "text": f"{page}/{total_pages}",
                    "callback_data": f"page:{token}:{page}"
                }
            ])
        rows.append([{
            "text": "↞  NO MORE PAGES AVAILABLE  ↠",
            "callback_data": f"nomore:{token}"
        }])

    return {"inline_keyboard": rows}


# ==================================================
# RENDER SEARCH SESSION
# ==================================================

def render_search_session(token, callback_message=None):
    session = get_search_session(token)

    if not session:
        return None

    all_results = search_movies(
        session["query"],
        session["language"] or "",
        session["quality"] or "",
        session["season"] or ""
    )

    total_results = len(all_results)

    if total_results == 0:
        result_text = no_files_message(session["query"])
        keyboard = no_files_keyboard(session["query"])
        if callback_message:
            edit_search_message(
                callback_message["chat"]["id"],
                callback_message["message_id"],
                result_text,
                keyboard
            )
        return result_text, keyboard

    total_pages = max(
        1,
        (total_results + PAGE_SIZE - 1) // PAGE_SIZE
    )

    page = min(max(1, int(session["page"])), total_pages)

    results = all_results[
        (page - 1) * PAGE_SIZE: page * PAGE_SIZE
    ]

    update_search_session(token, page=page)

    requester = session["requester"] or "User"

    if requester.startswith("@"):
        user = {
            "first_name": requester,
            "username": None
        }
    else:
        user = {
            "first_name": requester,
            "username": None
        }

    result_text = create_search_result(
        session["query"],
        results,
        user,
        session.get("elapsed", 0),
        page,
        total_pages
    )

    keyboard = footer_keyboard(token, page, total_pages)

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
    buttons = [
        [{
            "text": name,
            "callback_data": f"lang:{token}:{value}"
        }]
        for name, value in LANGUAGE_OPTIONS
    ]

    buttons.append([{
        "text": "CLEAR LANGUAGE",
        "callback_data": f"lang:{token}:clear"
    }])

    buttons.append([{
        "text": "≪ BACK TO RESULTS",
        "callback_data": f"back:{token}"
    }])

    return {"inline_keyboard": buttons}


def quality_keyboard(token):
    buttons = [
        [{
            "text": name,
            "callback_data": f"quality:{token}:{value}"
        }]
        for name, value in QUALITY_OPTIONS
    ]

    buttons.append([{
        "text": "CLEAR QUALITY",
        "callback_data": f"quality:{token}:clear"
    }])

    buttons.append([{
        "text": "≪ BACK TO RESULTS",
        "callback_data": f"back:{token}"
    }])

    return {"inline_keyboard": buttons}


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

    return {"inline_keyboard": buttons}


# ==================================================
# ONE-TIME VERIFICATION TOKENS
# ==================================================

def create_verification_token(user_id, movie_id=None, session_token=None):
    token = secrets.token_urlsafe(15).replace("-", "").replace("_", "")[:20]
    with db() as conn:
        conn.execute("""
            INSERT INTO verification_tokens
            (token, user_id, movie_id, session_token, expires_at)
            VALUES (%s, %s, %s, %s, NOW() + (%s * INTERVAL '1 minute'))
        """, (token, user_id, movie_id, session_token, VERIFY_TOKEN_MINUTES))
    return token


def consume_verification_token(token, user_id):
    # Atomic one-time consume: wrong user, expired, or already-used tokens fail.
    with db() as conn:
        row = conn.execute("""
            UPDATE verification_tokens
            SET used_at = NOW()
            WHERE token = %s AND user_id = %s
              AND used_at IS NULL AND expires_at > NOW()
            RETURNING movie_id, session_token
        """, (token, user_id)).fetchone()
    return row


def make_vplink_url(user_id, movie_id=None, session_token=None):
    if not VPLINK_API_TOKEN:
        raise RuntimeError("Render environment variable VPLINK_API_TOKEN is missing")

    token = create_verification_token(user_id, movie_id, session_token)
    destination = f"https://t.me/{get_bot_username()}?start=v_{token}"

    try:
        # VPLINK Developers API: GET /api?api=TOKEN&url=DESTINATION
        response = requests.get(
            VPLINK_API_URL,
            params={"api": VPLINK_API_TOKEN, "url": destination},
            timeout=20
        )
        response.raise_for_status()

        body = response.text.strip()
        short_url = ""
        try:
            data = response.json()
            if isinstance(data, str):
                short_url = data.strip()
            elif isinstance(data, dict):
                if str(data.get("status", "")).lower() == "success":
                    for key in ("shortenedUrl", "shortened_url", "short_url", "shorturl", "short", "url", "link"):
                        value = data.get(key)
                        if isinstance(value, str) and value.startswith("http"):
                            short_url = value
                            break
                elif data.get("message"):
                    raise RuntimeError(f"VPLINK API error: {data.get('message')}")
        except ValueError:
            pass

        if not short_url and body.startswith("http"):
            short_url = body.split()[0].strip("\"'")
        if not short_url:
            raise RuntimeError("VPLINK API response did not contain a short URL: " + body[:300])
        return short_url
    except Exception:
        # Do not leave a live one-time return token if short-link creation failed.
        with db() as conn:
            conn.execute("DELETE FROM verification_tokens WHERE token = %s AND used_at IS NULL", (token,))
        raise


def verification_keyboard(short_url):
    return {
        "inline_keyboard": [
            [{"text": "♻️ CLICK HERE TO VERIFY ♻️", "url": short_url}],
            [{"text": "⁉️ HOW TO VERIFY ⁉️", "url": HOW_TO_VERIFY_LINK}]
        ]
    }


def verification_all_keyboard(short_url):
    return verification_keyboard(short_url)


# ==================================================
# SEND VERIFICATION
# ==================================================

def schedule_message_delete(chat_id, message_id, delay=DELETE_AFTER_SECONDS):
    """Delete a temporary bot message after the configured delay."""
    if not message_id:
        return

    def worker():
        time.sleep(delay)
        result = tg("deleteMessage", {
            "chat_id": chat_id,
            "message_id": message_id
        })
        if not result.get("ok"):
            print("Temporary message delete failed:", result)

    threading.Thread(target=worker, daemon=True).start()


def send_verification(chat_id, movie_id, user):
    mention = user_mention(user)
    short_url = None
    try:
        short_url = make_vplink_url(user["id"], movie_id=int(movie_id))
    except Exception as e:
        print("VPLINK link error:", repr(e))

    message = (
        f"👋 <b><i>ʜᴇʟʟᴏ {mention},</i></b>\n\n"
        "<b><i>"
        "ʏᴏᴜʀ ᴅᴀɪʟʏ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ɪꜱ ᴘᴇɴᴅɪɴɢ. "
        "ᴄʟɪᴄᴋ ᴠᴇʀɪꜰʏ ʙᴇʟᴏᴡ ᴛᴏ ᴜɴʟᴏᴄᴋ "
        "ᴜɴʟɪᴍɪᴛᴇᴅ ᴀᴄᴄᴇꜱꜱ ᴜɴᴛɪʟ ʏᴏᴜʀ "
        "ɴᴇxᴛ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ᴄʏᴄʟᴇ."
        "</i></b>\n\n"
        '<a href="https://t.me/LoopsTv_Bot">'
        "<b><i>#ᴘʀᴏɢʀᴇꜱꜱ</i></b></a>"
        " <b><i>1/3 ✓</i></b>\n\n"
        "<b><i>🚀 ᴡᴀɴᴛ ɪɴꜱᴛᴀɴᴛ ᴀᴄᴄᴇꜱꜱ ᴛᴏ "
        "ᴅɪʀᴇᴄᴛ ꜰɪʟᴇꜱ ᴡɪᴛʜᴏᴜᴛ ᴠᴇʀɪꜰʏɪɴɢ? "
        "ᴜᴘɢʀᴀᴅᴇ ᴛᴏ ᴏᴜʀ ᴘʀᴇᴍɪᴜᴍ ꜱᴇʀᴠɪᴄᴇ ᴛᴏᴅᴀʏ.</i></b>"
    )
    keyboard = verification_keyboard(short_url) if short_url else {
        "inline_keyboard": [[{"text": "⁉️ HOW TO VERIFY ⁉️", "url": HOW_TO_VERIFY_LINK}]]
    }
    result = send_text(chat_id, message, keyboard, parse_mode="HTML")
    if result.get("ok"):
        schedule_message_delete(chat_id, result.get("result", {}).get("message_id"))
    return result


def send_verification_all(chat_id, token, user):
    mention = user_mention(user)
    short_url = None
    try:
        short_url = make_vplink_url(user["id"], session_token=token)
    except Exception as e:
        print("VPLINK link error:", repr(e))

    message = (
        f"👋 <b><i>ʜᴇʟʟᴏ {mention},</i></b>\n\n"
        "<b><i>ʏᴏᴜʀ ᴅᴀɪʟʏ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ɪꜱ ᴘᴇɴᴅɪɴɢ. "
        "ᴄʟɪᴄᴋ ᴠᴇʀɪꜰʏ ʙᴇʟᴏᴡ ᴛᴏ ᴜɴʟᴏᴄᴋ ʏᴏᴜʀ ʀᴇQᴜᴇꜱᴛᴇᴅ ꜰɪʟᴇꜱ.</i></b>\n\n"
        '<a href="https://t.me/LoopsTv_Bot"><b><i>#ᴘʀᴏɢʀᴇꜱꜱ</i></b></a>'
        " <b><i>1/3 ✓</i></b>\n\n"
        "<b><i>🚀 ᴄᴏᴍᴘʟᴇᴛᴇ ᴅᴀɪʟʏ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ᴛᴏ ɢᴇᴛ ʏᴏᴜʀ ꜰɪʟᴇꜱ.</i></b>"
    )
    keyboard = verification_all_keyboard(short_url) if short_url else {
        "inline_keyboard": [[{"text": "⁉️ HOW TO VERIFY ⁉️", "url": HOW_TO_VERIFY_LINK}]]
    }
    result = send_text(chat_id, message, keyboard, parse_mode="HTML")
    if result.get("ok"):
        schedule_message_delete(chat_id, result.get("result", {}).get("message_id"))
    return result


def complete_vplink_return(chat_id, user, token):
    row = consume_verification_token(token, user["id"])
    if not row:
        send_text(chat_id, "❌ Verification link invalid, expired, ya pehle use ho chuka hai. Movie link dobara open karke verify karein.")
        return

    # Daily access is still valid until midnight IST. The 10-minute expiry
    # applies only to this one-time return token.
    save_user_verification(user["id"])
    if row["movie_id"] is not None:
        send_verified_message(chat_id, movie_id=row["movie_id"], user_id=user["id"])
    elif row["session_token"]:
        if not get_search_session(row["session_token"]):
            send_text(chat_id, "❌ Search session expired. Search again.")
            return
        send_verified_message(chat_id, token=row["session_token"], user_id=user["id"])
    else:
        send_text(chat_id, "❌ Invalid verification request. Search again.")


# ==================================================
# VERIFIED MESSAGE
# ==================================================

def send_verified_message(chat_id, movie_id=None, token=None, user_id=None):
    message = (
        "<b>ʏᴏᴜ ʜᴀᴠᴇ ᴄᴏᴍᴘʟᴇᴛᴇᴅ ᴛʜᴇ "
        "1ꜱᴛ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ ✓</b>\n\n"
        "<b>ɴᴏᴡ ʏᴏᴜ ʜᴀᴠᴇ ᴜɴʟɪᴍɪᴛᴇᴅ ᴀᴄᴄᴇꜱꜱ "
        "ᴜɴᴛɪʟ ɴᴇxᴛ ᴠᴇʀɪꜰɪᴄᴀᴛɪᴏɴ.</b>"
    )

    if movie_id is not None:
        callback_data = f"get:{movie_id}:{user_id}" if user_id else f"get:{movie_id}"
        button_text = "✅ CLICK HERE TO GET FILE ✅"
    elif token:
        callback_data = f"getall:{token}"
        button_text = "✅ CLICK HERE TO GET FILES ✅"
    else:
        return send_text(chat_id, "❌ Invalid request.")

    keyboard = {
        "inline_keyboard": [[{
            "text": button_text,
            "callback_data": callback_data
        }]]
    }

    image_id = get_setting("verified_image")

    if image_id:
        return tg("sendPhoto", {
            "chat_id": chat_id,
            "photo": image_id,
            "caption": message,
            "parse_mode": "HTML",
            "reply_markup": keyboard
        })

    return send_text(
        chat_id,
        message,
        keyboard,
        parse_mode="HTML"
    )


# ==================================================

# ==================================================

def delete_later(chat_id, message_ids):
    time.sleep(DELETE_AFTER_SECONDS)

    deleted_any = False

    for message_id in message_ids:
        result = tg("deleteMessage", {
            "chat_id": chat_id,
            "message_id": message_id
        })

        if result.get("ok"):
            deleted_any = True

    if deleted_any:
        send_text(
            chat_id,
            "ʏᴏᴜʀ ᴀʟʟ ᴠɪᴅᴇᴏꜱ/ꜰɪʟᴇꜱ ᴀʀᴇ "
            "ᴅᴇʟᴇᴛᴇᴅ ꜱᴜᴄᴄᴇꜱꜱꜰᴜʟʟʏ !\n"
            "ᴋɪɴᴅʟʏ ꜱᴇᴀʀᴄʜ ᴀɢᴀɪɴ"
        )


# ==================================================
# FILE DELIVERY
# ==================================================

def send_one_file(chat_id, movie):
    methods = {
        "document": "sendDocument",
        "video": "sendVideo",
        "audio": "sendAudio",
        "photo": "sendPhoto"
    }

    method = methods.get(movie["file_type"], "sendDocument")

    clean_title = clean_movie_title(movie["title"]) or "Untitled"
    caption = (
        '<a href="https://t.me/LoopsTv"><b>'
        + html.escape(clean_title)
        + "</b></a>\n\n"
        '⚡️Join: <a href="https://t.me/LoopsTv">LoopsTv</a>'
    )

    media_key = {
        "sendDocument": "document",
        "sendVideo": "video",
        "sendAudio": "audio",
        "sendPhoto": "photo"
    }[method]

    result = tg(method, {
        "chat_id": chat_id,
        media_key: movie["file_id"],
        "caption": caption,
        "parse_mode": "HTML"
    })

    if not result.get("ok"):
        return None

    return result.get("result", {}).get("message_id")


def deliver_file(chat_id, movie, verified_message_id=None):
    file_message_id = send_one_file(chat_id, movie)

    if not file_message_id:
        send_text(chat_id, "❌ File send nahi ho payi. Please try again.")
        return

    warning_result = send_text(
        chat_id,
        "⚠️ ᴛʜɪꜱ ᴍᴏᴠɪᴇ ꜰɪʟᴇ/ᴠɪᴅᴇᴏ "
        "ᴡɪʟʟ ʙᴇ ᴅᴇʟᴇᴛᴇᴅ ɪɴ 5 ᴍɪɴᴜᴛᴇꜱ.\n\n"
        "ᴘʟᴇᴀꜱᴇ ꜰᴏʀᴡᴀʀᴅ ᴛʜɪꜱ ꜰɪʟᴇ ᴛᴏ "
        "ꜱᴏᴍᴇᴡʜᴇʀᴇ ᴇʟꜱᴇ & ꜱᴛᴀʀᴛ "
        "ᴅᴏᴡɴʟᴏᴀᴅɪɴɢ ᴛʜᴇʀᴇ"
    )

    ids = [file_message_id]
    warning_id = warning_result.get("result", {}).get("message_id")

    if warning_id:
        ids.append(warning_id)

    if verified_message_id:
        ids.append(verified_message_id)

    threading.Thread(
        target=delete_later,
        args=(chat_id, ids),
        daemon=True
    ).start()


def deliver_all_files(chat_id, movies, verified_message_id=None):
    message_ids = []

    for movie in movies:
        message_id = send_one_file(chat_id, movie)

        if message_id:
            message_ids.append(message_id)

        time.sleep(0.3)

    if not message_ids:
        send_text(chat_id, "❌ No files could be sent.")
        return

    warning_result = send_text(
        chat_id,
        "⚠️ ᴛʜᴇꜱᴇ ꜰɪʟᴇꜱ ᴡɪʟʟ ʙᴇ ᴅᴇʟᴇᴛᴇᴅ "
        "ɪɴ 5 ᴍɪɴᴜᴛᴇꜱ.\n\n"
        "ᴘʟᴇᴀꜱᴇ ꜱᴀᴠᴇ ᴏʀ ꜰᴏʀᴡᴀʀᴅ ᴛʜᴇᴍ."
    )

    warning_id = warning_result.get("result", {}).get("message_id")

    if warning_id:
        message_ids.append(warning_id)

    if verified_message_id:
        message_ids.append(verified_message_id)

    threading.Thread(
        target=delete_later,
        args=(chat_id, message_ids),
        daemon=True
    ).start()


# ==================================================
# ADMIN UPLOAD
# ==================================================

def receive_upload(message):
    user = message.get("from", {})
    chat = message.get("chat", {})
    chat_id = chat.get("id")

    if not is_upload_admin(user.get("id")):
        return

    if chat.get("type") != "private":
        send_text(chat_id, "Please upload files in the bot's private chat.")
        return

    caption = message.get("caption", "") or ""

    if "/setverifiedimage" in caption:
        if not is_owner(user.get("id")):
            send_text(chat_id, "❌ Only the owner can change the verification image.")
            return
        photos = message.get("photo", [])

        if photos:
            save_setting("verified_image", photos[-1]["file_id"])
            send_text(chat_id, "✅ Verification image saved.")
        else:
            send_text(
                chat_id,
                "Please send a photo with /setverifiedimage caption."
            )
        return

    file_id = None
    file_type = None
    file_size = 0
    title = clean_movie_title(caption)

    if message.get("document"):
        media = message["document"]
        file_id = media["file_id"]
        file_type = "document"
        file_size = media.get("file_size", 0)
        title = title or clean_movie_title(media.get("file_name", "Unknown File"))

    elif message.get("video"):
        media = message["video"]
        file_id = media["file_id"]
        file_type = "video"
        file_size = media.get("file_size", 0)
        title = title or "Video"

    elif message.get("audio"):
        media = message["audio"]
        file_id = media["file_id"]
        file_type = "audio"
        file_size = media.get("file_size", 0)
        title = title or clean_movie_title(media.get("title", "Audio"))

    elif message.get("photo"):
        media = message["photo"][-1]
        file_id = media["file_id"]
        file_type = "photo"
        file_size = media.get("file_size", 0)
        title = title or "Photo"

    if not file_id:
        return

    # Duplicate means the exact same cleaned title. Resolution/quality stays in
    # the title, so 720p and 480p are treated as different files.
    duplicate = find_movie_by_normalized_title(title)
    if duplicate:
        send_text(
            chat_id,
            "⚠️ <b>DUPLICATE FILE — NOT SAVED</b>\n\n"
            f"📁 {html.escape(title)}\n"
            f"🆔 Existing File ID: <code>{duplicate['id']}</code>\n\n"
            "A file with the same cleaned title is already in the database."
            ,
            parse_mode="HTML"
        )
        return

    movie_id = save_movie(title, file_id, file_type, file_size)

    bot_username = get_bot_username()
    file_link = f"https://t.me/{bot_username}?start={movie_id}"

    channel_id = get_channel()

    if channel_id:
        tg("sendMessage", {
            "chat_id": channel_id,
            "text": (
                f"🎬 <b>{html.escape(title)}</b>\n"
                f"📦 <b>Size:</b> {format_size(file_size)}\n\n"
                f'<a href="{file_link}">📥 GET FILE</a>'
            ),
            "parse_mode": "HTML"
        })

    send_text(
        chat_id,
        "✅ <b>FILE SAVED SUCCESSFULLY</b>\n\n"
        f"🆔 ID: <code>{movie_id}</code>\n"
        f"📁 {html.escape(title)}\n"
        f"📦 {format_size(file_size)}\n\n"
        f'<a href="{file_link}">GET FILE LINK</a>',
        parse_mode="HTML"
    )


# ==================================================
# SEND ALL HELPER
# ==================================================

def get_session_page_movies(session):
    all_results = search_movies(
        session["query"],
        session["language"] or "",
        session["quality"] or "",
        session["season"] or ""
    )

    page = max(1, int(session["page"]))
    start = (page - 1) * PAGE_SIZE

    return all_results[start:start + PAGE_SIZE]


# ==================================================
# CALLBACK HANDLER
# ==================================================

def handle_callback(callback):
    callback_id = callback.get("id")
    data = callback.get("data", "")
    user = callback.get("from", {})
    user_id = user.get("id")
    message = callback.get("message", {})
    chat_id = message.get("chat", {}).get("id")

    # ADMIN TITLE CLEANUP CONFIRMATION
    if data in ("cleantitlesconfirm", "cleantitlescancel"):
        if user_id != ADMIN_ID:
            answer_callback(callback_id, "Admin only.")
            return

        if data == "cleantitlescancel":
            answer_callback(callback_id, "Cancelled.")
            tg("editMessageText", {
                "chat_id": chat_id,
                "message_id": message.get("message_id"),
                "text": "❌ Title cleanup cancelled."
            })
            return

        updated = clean_all_movie_titles()
        answer_callback(callback_id, f"Cleaned {updated} titles.")
        tg("editMessageText", {
            "chat_id": chat_id,
            "message_id": message.get("message_id"),
            "text": (
                "✅ <b>TITLE CLEANUP COMPLETE</b>\n\n"
                f"Updated titles: <code>{updated}</code>\n"
                "Movie files and file IDs were not deleted."
            ),
            "parse_mode": "HTML"
        })
        return

    # ADMIN BULK DELETE CONFIRMATION
    if data.startswith("dellatestconfirm:") or data.startswith("dellatestcancel:"):
        action, raw_limit = data.split(":", 1)
        if not is_upload_admin(user_id):
            answer_callback(callback_id, "Admin only.")
            return
        if not raw_limit.isdigit() or int(raw_limit) < 1 or int(raw_limit) > 10000:
            answer_callback(callback_id, "Invalid number.")
            return

        limit = int(raw_limit)
        if action == "dellatestcancel":
            answer_callback(callback_id, "Cancelled.")
            tg("editMessageText", {
                "chat_id": chat_id,
                "message_id": message.get("message_id"),
                "text": "❌ Latest-file deletion cancelled."
            })
            return

        deleted_rows = delete_latest_movies(limit)
        answer_callback(callback_id, f"Deleted {len(deleted_rows)} file records.")
        result_text = (
            "✅ <b>LATEST FILES REMOVED FROM SEARCH</b>\\n\\n"
            f"🗑️ Requested: <code>{limit}</code>\\n"
            f"✅ Deleted: <code>{len(deleted_rows)}</code>\\n\\n"
            "Only database records were removed. Telegram/channel copies remain."
        )
        tg("editMessageText", {
            "chat_id": chat_id,
            "message_id": message.get("message_id"),
            "text": result_text,
            "parse_mode": "HTML"
        })
        return

    # ADMIN DELETE CONFIRMATION
    if data.startswith("delconfirm:") or data.startswith("delcancel:"):
        action, raw_id = data.split(":", 1)
        if not is_upload_admin(user_id):
            answer_callback(callback_id, "Admin only.")
            return
        if not raw_id.isdigit():
            answer_callback(callback_id, "Invalid file ID.")
            return
        movie_id = int(raw_id)
        if action == "delcancel":
            answer_callback(callback_id, "Cancelled.")
            tg("editMessageText", {
                "chat_id": chat_id,
                "message_id": message.get("message_id"),
                "text": "❌ File deletion cancelled."
            })
            return
        deleted = delete_movie(movie_id)
        answer_callback(callback_id, "Deleted." if deleted else "File not found.")
        if deleted:
            result_text = (
                "✅ <b>FILE DELETED FROM DATABASE</b>\n\n"
                f"🆔 ID: <code>{movie_id}</code>\n"
                f"📁 {html.escape(deleted['title'])}\n\n"
                "Telegram/channel copies, if any, were not deleted."
            )
        else:
            result_text = "❌ File record was not found."
        tg("editMessageText", {
            "chat_id": chat_id,
            "message_id": message.get("message_id"),
            "text": result_text,
            "parse_mode": "HTML"
        })
        return

    # Old verification callbacks are rejected; verification now goes through VPLINK.
    if data.startswith("verify:") or data.startswith("verifyall:"):
        answer_callback(callback_id, "Please use the VPLINK verification link.")
        return

    # SINGLE FILE GET
    if data.startswith("get:"):
        parts = data.split(":")

        if len(parts) not in (2, 3):
            answer_callback(callback_id, "Invalid request.")
            return

        movie_id = parts[1]

        # New verified-message buttons are user-specific.
        if len(parts) == 3:
            try:
                owner_id = int(parts[2])
            except ValueError:
                answer_callback(callback_id, "Invalid user.")
                return

            if owner_id != user_id:
                answer_callback(callback_id, "This button is not for you.")
                return

        answer_callback(callback_id)

        if not is_user_verified(user_id):
            send_verification(chat_id, movie_id, user)
            return

        try:
            movie = get_movie(int(movie_id))
        except ValueError:
            movie = None

        if movie:
            deliver_file(chat_id, movie, message.get("message_id"))
        else:
            send_text(chat_id, "❌ File not found.")

        return

    # SEND ALL FILES
    if data.startswith("getall:"):
        token = data.split(":", 1)[1]
        session = get_search_session(token)

        # Any user can use this search session.
        if not session:
            answer_callback(callback_id, "Search session expired.")
            return

        answer_callback(callback_id)

        # But each user must have their own verification.
        if not is_user_verified(user_id):
            send_verification_all(chat_id, token, user)
            return

        movies = get_session_page_movies(session)

        deliver_all_files(
            chat_id,
            movies,
            message.get("message_id")
        )
        return

    # SEARCH SESSION BUTTONS
    if ":" in data:
        action, token, *values = data.split(":")
        session = get_search_session(token)

        if not session:
            answer_callback(callback_id, "Search session expired.")
            return

        # Only the user who created this group search can operate its
        # pagination and filter controls. The movie title links above remain
        # ordinary Telegram deep links and are still clickable by other users.
        if int(session["user_id"]) != int(user_id):
            answer_callback(
                callback_id,
                "❌ You haven't searched for this. It's not your file.",
                show_alert=True
            )
            return

        answer_callback(callback_id)

        if action == "page":
            try:
                page = int(values[0])
            except (ValueError, IndexError):
                return

            update_search_session(token, page=max(1, page))
            render_search_session(token, message)
            return

        if action == "nomore":
            return

        if action == "qualitymenu":
            tg("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message["message_id"],
                "reply_markup": quality_keyboard(token)
            })
            return

        if action == "langmenu":
            tg("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message["message_id"],
                "reply_markup": language_keyboard(token)
            })
            return

        if action == "seasonmenu":
            tg("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message["message_id"],
                "reply_markup": season_keyboard(token)
            })
            return

        if action == "back":
            render_search_session(token, message)
            return

        if action == "lang":
            value = values[0] if values else ""

            update_search_session(
                token,
                language="" if value == "clear" else value,
                page=1
            )

            render_search_session(token, message)
            return

        if action == "quality":
            value = values[0] if values else ""

            update_search_session(
                token,
                quality="" if value == "clear" else value,
                page=1
            )

            render_search_session(token, message)
            return

        if action == "season":
            value = values[0] if values else ""

            update_search_session(
                token,
                season="" if value == "clear" else value,
                page=1
            )

            render_search_session(token, message)
            return


# ==================================================
# UPDATE HANDLER
# ==================================================

def handle_update(update):
    if update.get("channel_post"):
        message = update["channel_post"]
        text = message.get("text", "")

        if text.strip() == "/setchannel":
            set_channel(message["chat"]["id"])
            print("Channel saved:", message["chat"]["id"])

        return

    if update.get("callback_query"):
        handle_callback(update["callback_query"])
        return

    message = update.get("message")

    if not message:
        return

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type")
    user = message.get("from", {})
    text = (message.get("text") or "").strip()

    # PRIVATE CHAT
    if chat_type == "private":

        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            payload = parts[1] if len(parts) > 1 else ""

            # One-time VPLINK return deep link.
            if payload.startswith("v_"):
                complete_vplink_return(chat_id, user, payload[2:])
                return

            if payload == "removeads":
                send_text(
                    chat_id,
                    "This Plan is not working right Now 🙎"
                )
                return

            # SEND ALL DEEP LINK
            if payload.startswith("all_"):
                token = payload[4:]
                session = get_search_session(token)

                # Any user can open this session.
                if not session:
                    send_text(chat_id, "❌ Search session expired.")
                    return

                # Verification belongs to this user only.
                if is_user_verified(user["id"]):
                    movies = get_session_page_movies(session)
                    deliver_all_files(chat_id, movies)
                else:
                    send_verification_all(chat_id, token, user)

                return

            # SINGLE FILE DEEP LINK
            if payload.isdigit():
                movie_id = int(payload)
                movie = get_movie(movie_id)

                if not movie:
                    send_text(chat_id, "❌ File not found.")
                    return

                if is_user_verified(user["id"]):
                    deliver_file(chat_id, movie)
                else:
                    send_verification(chat_id, movie_id, user)

                return

            send_text(
                chat_id,
                "👋 Welcome to LoopsTV!\n\n"
                "Please open a movie file link from the search results."
            )
            return

        # ADMIN: clean branding/footer text from existing database titles.
        if text == "/clean_titles" and user.get("id") == ADMIN_ID:
            dirty_count = count_titles_to_clean()
            if dirty_count == 0:
                send_text(chat_id, "✅ No extra branding text found in saved titles.")
                return

            keyboard = {
                "inline_keyboard": [[
                    {"text": "✅ YES, CLEAN TITLES", "callback_data": "cleantitlesconfirm"},
                    {"text": "❌ CANCEL", "callback_data": "cleantitlescancel"}
                ]]
            }
            send_text(
                chat_id,
                "⚠️ <b>CONFIRM TITLE CLEANUP</b>\n\n"
                f"Titles to update: <code>{dirty_count}</code>\n\n"
                "This removes old Powered By / LoopsTv / Join footer lines "
                "from database titles only. Movie files and file IDs will remain.",
                keyboard,
                parse_mode="HTML"
            )
            return

        # ADMIN: safely delete an incorrect movie record from PostgreSQL.
        if text.startswith("/deletefile") and is_upload_admin(user.get("id")):
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit():
                send_text(
                    chat_id,
                    "Usage: <code>/deletefile ID</code>\n"
                    "Example: <code>/deletefile 1279</code>",
                    parse_mode="HTML"
                )
                return

            movie_id = int(parts[1])
            movie = get_movie(movie_id)
            if not movie:
                send_text(chat_id, f"❌ File ID <code>{movie_id}</code> not found.", parse_mode="HTML")
                return

            keyboard = {
                "inline_keyboard": [[
                    {"text": "🗑️ YES, DELETE", "callback_data": f"delconfirm:{movie_id}"},
                    {"text": "❌ CANCEL", "callback_data": f"delcancel:{movie_id}"}
                ]]
            }
            send_text(
                chat_id,
                "⚠️ <b>Confirm file deletion</b>\n\n"
                f"🆔 ID: <code>{movie_id}</code>\n"
                f"📁 {html.escape(movie['title'])}\n\n"
                "This removes the record from the bot database. Existing Telegram/channel copies are not deleted.",
                keyboard,
                parse_mode="HTML"
            )
            return

        # ADMIN: remove the newest N movie records from search, with confirmation.
        if text.startswith("/delete_latest") and is_upload_admin(user.get("id")):
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit():
                send_text(
                    chat_id,
                    "Usage: <code>/delete_latest 130</code>\\n"
                    "This removes the newest uploaded records from bot search only.",
                    parse_mode="HTML"
                )
                return

            limit = int(parts[1])
            if limit < 1 or limit > 10000:
                send_text(chat_id, "❌ Number must be between 1 and 10000.")
                return

            available = count_latest_movies(limit)
            if available == 0:
                send_text(chat_id, "❌ No file records found in the database.")
                return

            keyboard = {
                "inline_keyboard": [[
                    {"text": "🗑️ YES, DELETE", "callback_data": f"dellatestconfirm:{limit}"},
                    {"text": "❌ CANCEL", "callback_data": f"dellatestcancel:{limit}"}
                ]]
            }
            send_text(
                chat_id,
                "⚠️ <b>CONFIRM LATEST FILE DELETION</b>\\n\\n"
                f"Requested: <code>{limit}</code>\\n"
                f"Available to delete: <code>{available}</code>\\n\\n"
                "The newest records (highest IDs) will be removed from bot search. "
                "Old records will remain. Telegram/channel copies will NOT be deleted.",
                keyboard,
                parse_mode="HTML"
            )
            return

        if text == "/setchannel" and user.get("id") == ADMIN_ID:
            send_text(
                chat_id,
                "Run /setchannel inside your private channel as a channel post."
            )
            return

        if text == "/upload" and is_upload_admin(user.get("id")):
            send_text(chat_id, "📤 Please send the movie or file now.")
            return

        if message.get("caption", "").strip() == "/setverifiedimage":
            receive_upload(message)
            return

        if is_upload_admin(user.get("id")) and any(
            key in message
            for key in ("document", "video", "audio", "photo")
        ):
            receive_upload(message)
            return

        return

    # GROUP: preserve owner/admin messages; schedule every ordinary member message
    # independently, including misspellings and non-text messages.
    if chat_type in ("group", "supergroup"):
        # Telegram sends a service message containing pinned_message when a message is pinned.
        pinned_message = message.get("pinned_message")
        if pinned_message:
            protect_pinned_group_message(chat_id, pinned_message.get("message_id"))

        # Anonymous-admin/channel-sender messages have sender_chat and are protected.
        if message.get("sender_chat"):
            return

        if is_group_admin_or_owner(chat_id, user):
            return

        # Every ordinary user's message gets its own 30-minute deadline.
        schedule_group_message_delete(chat_id, message.get("message_id"))

        # Only text messages are used as movie/show search requests.
        if not text or text.startswith("/"):
            return

        started = time.time()
        results = search_movies(text)
        elapsed = time.time() - started

        if not results:
            send_text(
                chat_id,
                no_files_message(text),
                no_files_keyboard(text),
                reply_to_message_id=message.get("message_id"),
                parse_mode="HTML",
                auto_delete_seconds=GROUP_MESSAGE_DELETE_SECONDS
            )
            return

        token = create_search_session(
            chat_id,
            user["id"],
            text,
            requested_by_name(user),
            elapsed
        )

        total_pages = max(
            1,
            (len(results) + PAGE_SIZE - 1) // PAGE_SIZE
        )

        result_text = create_search_result(
            text,
            results[:PAGE_SIZE],
            user,
            elapsed,
            1,
            total_pages
        )

        keyboard = footer_keyboard(token, 1, total_pages)

        send_text(
            chat_id,
            result_text,
            keyboard,
            reply_to_message_id=message.get("message_id"),
            parse_mode="HTML",
            auto_delete_seconds=GROUP_MESSAGE_DELETE_SECONDS
        )
        return


# ==================================================
# HOME / HEALTH
# ==================================================

@app.route("/", methods=["GET"])
def home():
    return "LoopsTV Bot is running.", 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


# ==================================================
# WEBHOOK
# ==================================================

@app.route(WEBHOOK_PATH, methods=["POST"])
def webhook():
    secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token", ""
    )

    if secret != WEBHOOK_SECRET:
        return jsonify({
            "ok": False,
            "error": "Unauthorized"
        }), 403

    update = request.get_json(silent=True) or {}

    try:
        handle_update(update)
    except Exception as e:
        print("Update error:", repr(e))

    return jsonify({"ok": True})


# ==================================================
# STARTUP
# ==================================================

init_db()

threading.Thread(
    target=group_deletion_worker,
    daemon=True,
    name="group-message-deletion-worker"
).start()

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
