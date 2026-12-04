import asyncio
import csv
import html
import http.server
import io
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request

import openpyxl
import psycopg2
import psycopg2.extras
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

# ---------------------------------------------------------------------------
# РќР°СЃС‚СЂРѕР№РєРё
# ---------------------------------------------------------------------------
TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("РќРµ Р·Р°РґР°РЅР° РїРµСЂРµРјРµРЅРЅР°СЏ РѕРєСЂСѓР¶РµРЅРёСЏ BOT_TOKEN")

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise SystemExit("РќРµ Р·Р°РґР°РЅР° РїРµСЂРµРјРµРЅРЅР°СЏ РѕРєСЂСѓР¶РµРЅРёСЏ DATABASE_URL")

MIN_CODE_LEN = 5
CAPTION_LIMIT = 1024

DEFAULT_PROMO = "РђРљР¦Р†Р™РќРђ РџР РћРџРћР—РР¦Р†РЇ"
DEFAULT_DISCOUNT = 6.0

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


def esc(text) -> str:
    return html.escape(str(text), quote=False)


# ---------------------------------------------------------------------------
# РҐСЂР°РЅРёР»РёС‰Рµ (PostgreSQL / Supabase)
# ---------------------------------------------------------------------------
class Database:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self.lock = threading.RLock()
        self._init_db()

    def _get_conn(self):
        conn = psycopg2.connect(self.dsn, cursor_factory=psycopg2.extras.DictCursor)
        conn.autocommit = True
        return conn

    def _init_db(self):
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS posts (
                            user_id   BIGINT NOT NULL,
                            code      TEXT    NOT NULL,
                            photo     TEXT    NOT NULL,
                            caption   TEXT    NOT NULL DEFAULT '',
                            updated_at DOUBLE PRECISION NOT NULL,
                            PRIMARY KEY (user_id, code)
                        );
                        CREATE TABLE IF NOT EXISTS settings (
                            user_id   BIGINT PRIMARY KEY,
                            promo     TEXT    NOT NULL,
                            discount  DOUBLE PRECISION NOT NULL,
                            sheet_url TEXT    NOT NULL DEFAULT ''
                        );
                        ALTER TABLE settings ADD COLUMN IF NOT EXISTS sheet_url TEXT NOT NULL DEFAULT '';
                    """)
            finally:
                conn.close()

    # -- РїРѕСЃС‚С‹ --
    def upsert_post(self, user_id: int, code: str, photo: str, caption: str) -> bool:
        """Р’РѕР·РІСЂР°С‰Р°РµС‚ True, РµСЃР»Рё РїРѕСЃС‚ СѓР¶Рµ СЃСѓС‰РµСЃС‚РІРѕРІР°Р» (РѕР±РЅРѕРІР»РµРЅРёРµ)."""
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM posts WHERE user_id=%s AND code=%s", (user_id, code)
                    )
                    exists = cur.fetchone() is not None

                    cur.execute(
                        """
                        INSERT INTO posts(user_id, code, photo, caption, updated_at) 
                        VALUES(%s, %s, %s, %s, %s)
                        ON CONFLICT (user_id, code) DO UPDATE SET 
                        photo = EXCLUDED.photo, 
                        caption = EXCLUDED.caption, 
                        updated_at = EXCLUDED.updated_at
                        """,
                        (user_id, code, photo, caption, time.time()),
                    )
                return exists
            finally:
                conn.close()

    def count_posts(self, user_id: int) -> int:
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) AS c FROM posts WHERE user_id=%s", (user_id,))
                    row = cur.fetchone()
                return int(row["c"]) if row else 0
            finally:
                conn.close()

    def get_posts(self, user_id: int) -> dict:
        """dict: code -> {"photo": ..., "caption": ...}"""
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT code, photo, caption FROM posts WHERE user_id=%s", (user_id,))
                    rows = cur.fetchall()
                return {r["code"]: {"photo": r["photo"], "caption": r["caption"]} for r in rows}
            finally:
                conn.close()

    def replace_posts(self, user_id: int, posts: dict):
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM posts WHERE user_id=%s", (user_id,))
                    data = [
                        (user_id, code, post["photo"], post.get("caption", ""), time.time())
                        for code, post in posts.items()
                    ]
                    if data:
                        psycopg2.extras.execute_values(
                            cur,
                            "INSERT INTO posts(user_id, code, photo, caption, updated_at) VALUES %s",
                            data
                        )
            finally:
                conn.close()

    def clear_posts(self, user_id: int):
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM posts WHERE user_id=%s", (user_id,))
            finally:
                conn.close()

    # -- РЅР°СЃС‚СЂРѕР№РєРё --
    def get_settings(self, user_id: int):
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT promo, discount, COALESCE(sheet_url, '') AS sheet_url FROM settings WHERE user_id=%s",
                        (user_id,),
                    )
                    row = cur.fetchone()
                if row is None:
                    return None
                return {
                    "promo": row["promo"],
                    "discount": float(row["discount"]),
                    "sheet_url": row["sheet_url"] or "",
                }
            finally:
                conn.close()

    def set_settings(self, user_id: int, promo: str, discount: float, sheet_url: str | None = None):
        with self.lock:
            conn = self._get_conn()
            try:
                with conn.cursor() as cur:
                    if sheet_url is None:
                        cur.execute(
                            """
                            INSERT INTO settings(user_id, promo, discount, sheet_url) VALUES(%s, %s, %s, '')
                            ON CONFLICT (user_id) DO UPDATE SET
                            promo = EXCLUDED.promo,
                            discount = EXCLUDED.discount
                            """,
                            (user_id, promo, discount),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO settings(user_id, promo, discount, sheet_url) VALUES(%s, %s, %s, %s)
                            ON CONFLICT (user_id) DO UPDATE SET
                            promo = EXCLUDED.promo,
                            discount = EXCLUDED.discount,
                            sheet_url = EXCLUDED.sheet_url
                            """,
                            (user_id, promo, discount, sheet_url),
                        )
            finally:
                conn.close()

    def backup(self, dest_path: str):
        pass


db = Database(DATABASE_URL)
promo_batches: dict[int, list] = {}
last_nocode_posts: dict[int, list] = {}


def get_user_settings(user_id: int) -> dict:
    s = db.get_settings(user_id)
    if s is None:
        s = {"promo": DEFAULT_PROMO, "discount": DEFAULT_DISCOUNT, "sheet_url": ""}
        db.set_settings(user_id, s["promo"], s["discount"], s["sheet_url"])
    return s


def get_user_total_count(user_id: int) -> int:
    return db.count_posts(user_id)


# ---------------------------------------------------------------------------
# Р’РµР±-СЃРµСЂРІРµСЂ РґР»СЏ Render
# ---------------------------------------------------------------------------
def run_dummy_web_server():
    port = int(os.environ.get("PORT", 10000))

    class FastHealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-type", "text/plain; charset=utf-8")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    httpd = http.server.HTTPServer(("0.0.0.0", port), FastHealthHandler)
    httpd.serve_forever()


# ---------------------------------------------------------------------------
# РЎРѕСЃС‚РѕСЏРЅРёСЏ Рё РєР»Р°РІРёР°С‚СѓСЂС‹
# ---------------------------------------------------------------------------
class AdminStates(StatesGroup):
    waiting_for_custom_promo = State()
    waiting_for_custom_discount = State()
    waiting_for_group_table = State()
    waiting_for_sync_confirm = State()
    waiting_for_promo_photos = State()
    waiting_for_clear_confirm = State()
    waiting_for_edit_caption = State()
    waiting_for_sheet_url = State()


BTN_SYNC = "рџ”„ РћС‚СЂРёРјР°С‚Рё РѕРЅРѕРІР»РµРЅС– РїРѕСЃС‚Рё Р·Р° С‚Р°Р±Р»РёС†РµСЋ"
BTN_PROMO = "рџ”Ґ РђРєС†С–СЏ"
BTN_SHEET_SETUP = "рџ”— РџС–РґРєР»СЋС‡РёС‚Рё Google РўР°Р±Р»РёС†СЋ"
BTN_PROMO_TEXT = "вњЌпёЏ Р’РІРµСЃС‚Рё СЃРІС–Р№ С‚РµРєСЃС‚ Р°РєС†С–С—"
BTN_DISCOUNT = "рџ”ў Р’РІРµСЃС‚Рё СЃРІС–Р№ % Р·РЅРёР¶РєРё"
BTN_SETTINGS = "вљ™пёЏ РџРѕС‚РѕС‡РЅС– РЅР°Р»Р°С€С‚СѓРІР°РЅРЅСЏ"
BTN_STATS = "рџ“Љ РЎС‚Р°С‚РёСЃС‚РёРєР° Р±Р°Р·Рё"
BTN_CLEAR = "рџ—‘ РћС‡РёСЃС‚РёС‚Рё Р±Р°Р·Сѓ"
BTN_PROMO_DONE = "вњ… Р“РѕС‚РѕРІРѕ, Р·Р°СЃС‚РѕСЃСѓРІР°С‚Рё Р·РЅРёР¶РєСѓ"
BTN_PROMO_ALL_DB = "рџ”Ґ Р—Р°СЃС‚РѕСЃСѓРІР°С‚Рё РґРѕ РІСЃС–С… РїРѕСЃС‚С–РІ"
BTN_BACK = "рџ”™ РџРѕРІРµСЂРЅСѓС‚РёСЃСЏ РІ РіРѕР»РѕРІРЅРµ РјРµРЅСЋ"
BTN_SYNC_CONFIRM = "вњ… РўР°Рє, РѕРЅРѕРІРёС‚Рё Р±Р°Р·Сѓ"
BTN_CLEAR_CONFIRM = "вњ… РўР°Рє, РѕС‡РёСЃС‚РёС‚Рё Р±Р°Р·Сѓ"
BTN_EDIT_CANCEL = "вќЊ РЎРєР°СЃСѓРІР°С‚Рё СЂРµРґР°РіСѓРІР°РЅРЅСЏ"
BTN_SYNC_FROM_SHEET = "вЃпёЏ Р’Р·СЏС‚Рё РґР°РЅС– Р· РјРѕС”С— Google РўР°Р±Р»РёС†С–"
BTN_SHEET_CLEAR = "рџ—‘ Р’С–РґРІ'СЏР·Р°С‚Рё Google РўР°Р±Р»РёС†СЋ"

MENU_TEXTS = {
    BTN_SYNC,
    BTN_PROMO,
    BTN_SHEET_SETUP,
    BTN_PROMO_TEXT,
    BTN_DISCOUNT,
    BTN_SETTINGS,
    BTN_STATS,
    BTN_CLEAR,
    BTN_BACK,
}

NO_AUTOCOLLECT_STATES = {
    AdminStates.waiting_for_group_table.state,
    AdminStates.waiting_for_sync_confirm.state,
    AdminStates.waiting_for_promo_photos.state,
    AdminStates.waiting_for_clear_confirm.state,
    AdminStates.waiting_for_custom_promo.state,
    AdminStates.waiting_for_custom_discount.state,
    AdminStates.waiting_for_edit_caption.state,
    AdminStates.waiting_for_sheet_url.state,
}


def get_main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SYNC), KeyboardButton(text=BTN_PROMO)],
            [KeyboardButton(text=BTN_SHEET_SETUP)],
            [KeyboardButton(text=BTN_PROMO_TEXT), KeyboardButton(text=BTN_DISCOUNT)],
            [KeyboardButton(text=BTN_SETTINGS), KeyboardButton(text=BTN_STATS), KeyboardButton(text=BTN_CLEAR)],
        ],
        resize_keyboard=True,
    )


def get_promo_keyboard(has_db_posts: bool = True):
    rows = [[KeyboardButton(text=BTN_PROMO_DONE)]]
    if has_db_posts:
        rows.append([KeyboardButton(text=BTN_PROMO_ALL_DB)])
    rows.append([KeyboardButton(text=BTN_BACK)])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
    )


def get_cancel_keyboard():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_BACK)]], resize_keyboard=True)


def get_sync_source_keyboard(has_sheet: bool):
    rows = []
    if has_sheet:
        rows.append([KeyboardButton(text=BTN_SYNC_FROM_SHEET)])
    rows.append([KeyboardButton(text=BTN_BACK)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def get_sheet_setup_keyboard(has_sheet: bool):
    rows = []
    if has_sheet:
        rows.append([KeyboardButton(text=BTN_SHEET_CLEAR)])
    rows.append([KeyboardButton(text=BTN_BACK)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def get_confirm_keyboard(confirm_text: str):
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=confirm_text)], [KeyboardButton(text=BTN_BACK)]],
        resize_keyboard=True,
    )


def get_edit_cancel_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_EDIT_CANCEL)]],
        resize_keyboard=True,
    )


def get_edit_inline_keyboard(prefill_text: str = ""):
    buttons = [
        [InlineKeyboardButton(text="вњЏпёЏ Р РµРґР°РіСѓРІР°С‚Рё", callback_data="edit_caption")]
    ]
    if prefill_text and len(prefill_text) <= 250:
        buttons.append([
            InlineKeyboardButton(
                text="рџ“ќ Р”РѕРїРёСЃР°С‚Рё Сѓ РїРѕР»Рµ РІРІРѕРґСѓ",
                switch_inline_query_current_chat=prefill_text,
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_nocode_inline_keyboard(count: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text=f"рџ“¤ РќР°РґС–СЃР»Р°С‚Рё РїРѕСЃС‚Рё Р±РµР· С€С‚СЂРёС…РєРѕРґСѓ ({count} С€С‚.)",
                callback_data="show_nocode_posts"
            )
        ]]
    )


# ---------------------------------------------------------------------------
# РќР°РґС–Р№РЅР° С‡РµСЂРіР° РґР»СЏ РјР°СЃРѕРІРѕРіРѕ Р·Р±РµСЂРµР¶РµРЅРЅСЏ РїРѕСЃС‚С–РІ Р±РµР· РІС‚СЂР°С‚
# ---------------------------------------------------------------------------
_import_queues: dict[int, list] = {}
_import_tasks: dict[int, asyncio.Task] = {}


async def _process_queue(user_id: int, message: Message):
    await asyncio.sleep(1.5)
    queue = _import_queues.pop(user_id, None)
    _import_tasks.pop(user_id, None)

    if not queue:
        return

    added = 0
    updated_codes = []
    batch_dup_codes = []
    nocode_items = []

    seen_in_batch = set()

    for item in queue:
        caption = item["caption"]
        photo = item["photo"]
        code = extract_code_from_text(caption)

        if code:
            if code in seen_in_batch:
                batch_dup_codes.append(code)
                continue
            seen_in_batch.add(code)

            is_update = db.upsert_post(user_id, code, photo, caption)
            if is_update:
                updated_codes.append(code)
            else:
                added += 1
        else:
            nocode_items.append({"photo": photo, "caption": caption})

    total = get_user_total_count(user_id)
    lines = [
        "рџ“Љ <b>Р РµР·СѓР»СЊС‚Р°С‚ РјР°СЃРѕРІРѕРіРѕ С–РјРїРѕСЂС‚Сѓ:</b>",
        f"вЂў Р”РѕРґР°РЅРѕ РЅРѕРІРёС… С‚РѕРІР°СЂС–РІ: <b>{added}</b>",
    ]

    if batch_dup_codes:
        unique_batch_dups = list(dict.fromkeys(batch_dup_codes))
        codes_str = ", ".join(f"<code>{c}</code>" for c in unique_batch_dups)
        lines.append(
            f"вЂў рџ”„ Р”СѓР±Р»С–РєР°С‚Рё РІСЃРµСЂРµРґРёРЅС– РїР°С‡РєРё (РїСЂРѕРїСѓС‰РµРЅРѕ <b>{len(batch_dup_codes)}</b> С€С‚.):\n  {codes_str}"
        )

    if updated_codes:
        unique_updated = list(dict.fromkeys(updated_codes))
        codes_str = ", ".join(f"<code>{c}</code>" for c in unique_updated)
        lines.append(
            f"вЂў в™»пёЏ Р’Р¶Рµ Р±СѓР»Рё РІ Р±Р°Р·С– (РѕРЅРѕРІР»РµРЅРѕ <b>{len(updated_codes)}</b> С€С‚.):\n  {codes_str}"
        )

    if nocode_items:
        last_nocode_posts[user_id] = nocode_items
        lines.append(f"вЂў вљ пёЏ Р‘РµР· С€С‚СЂРёС…РєРѕРґСѓ (РЅРµ РґРѕРґР°РЅРѕ): <b>{len(nocode_items)} С€С‚.</b>")
    else:
        last_nocode_posts.pop(user_id, None)

    lines.append(f"\nрџ“¦ Р’СЃСЊРѕРіРѕ Сѓ Р±Р°Р·С–: <b>{total} С€С‚.</b>")

    try:
        if nocode_items:
            await message.answer(
                "\n".join(lines),
                reply_markup=get_nocode_inline_keyboard(len(nocode_items)),
            )
        else:
            await message.answer("\n".join(lines), reply_markup=get_main_keyboard())
    except Exception:
        logging.exception("РџРѕРјРёР»РєР° РІС–РґРїСЂР°РІРєРё Р·РІС–С‚Сѓ РїСЂРѕ С–РјРїРѕСЂС‚")


@dp.callback_query(F.data == "show_nocode_posts")
async def on_show_nocode_posts(callback: CallbackQuery):
    uid = callback.from_user.id
    items = last_nocode_posts.pop(uid, None)
    if not items:
        await callback.answer("РќРµРјР°С” Р·Р±РµСЂРµР¶РµРЅРёС… РїРѕСЃС‚С–РІ Р±РµР· С€С‚СЂРёС…РєРѕРґСѓ.", show_alert=True)
        return

    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        pass

    await callback.message.answer(f"рџ“¤ РќР°РґСЃРёР»Р°СЋ РїРѕСЃС‚Рё Р±РµР· С€С‚СЂРёС…РєРѕРґСѓ ({len(items)} С€С‚.):")
    for item in items:
        raw_cap = item["caption"]
        caption = esc(raw_cap) if raw_cap else "<i>(Р‘РµР· РїС–РґРїРёСЃСѓ)</i>"
        await send_post(uid, item["photo"], caption, raw_prefill=raw_cap)
        await asyncio.sleep(0.3)

    await callback.message.answer(
        "вњ… РЈСЃС– РїРѕСЃС‚Рё Р±РµР· С€С‚СЂРёС…РєРѕРґСѓ РЅР°РґС–СЃР»Р°РЅРѕ РІРёС‰Рµ.\n"
        "РќР°С‚РёСЃРЅС–С‚СЊ В«вњЏпёЏ Р РµРґР°РіСѓРІР°С‚РёВ» РїС–Рґ РїРѕСЃС‚РѕРј вЂ” Р±РѕС‚ РЅР°РґС–С€Р»Рµ РіРѕС‚РѕРІРёР№ С‚РµРєСЃС‚, СЏРєРёР№ РјРѕР¶РЅР° СЃРєРѕРїС–СЋРІР°С‚Рё РѕРґРЅРёРј РґРѕС‚РёРєРѕРј С– РґРѕРїРёСЃР°С‚Рё РєРѕРґ (Р°Р±Рѕ РІС–РґСЂР°Р·Сѓ РІРїРёС€С–С‚СЊ СЂСЏРґРѕРє <code>РљРѕРґ 123456...</code>, С‰РѕР± Р±РѕС‚ СЃР°Рј РґРѕРґР°РІ Р№РѕРіРѕ РІ РѕРїРёСЃ С– Р·Р±РµСЂС–Рі Сѓ Р±Р°Р·Сѓ!).",
        reply_markup=get_main_keyboard(),
    )


# ---------------------------------------------------------------------------
# Р Р°Р±РѕС‚Р° СЃ РєРѕРґР°РјРё, С†РµРЅР°РјРё Рё РїРѕРґРїРёСЃСЏРјРё
# ---------------------------------------------------------------------------
def normalize_code(code_str) -> str:
    if not code_str:
        return ""
    return re.sub(r"\D", "", str(code_str)).lstrip("0")


CODE_RE = re.compile(r"(?:С€С‚СЂРёС…РєРѕРґ|РєРѕРґ)[ \t]*[:\-]?[ \t]*(\d[\d ]*)", re.IGNORECASE)
CODE_LINE_RE = re.compile(
    r"^[ \t]*(?:РєРѕРґ|С€С‚СЂРёС…РєРѕРґ)[ \t]*[:\-]?[ \t]*[\d ]+[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
PRICE_RE = re.compile(
    r"(Р¦С–РЅР°[ \t]*:?[ \t]*)"
    r"(\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?:[ \t]*(РіСЂРЅРЅ|РіСЂРЅ\.?|uah|в‚ґ))?",
    re.IGNORECASE,
)


def extract_code_from_text(text: str):
    if not text:
        return None
    m = CODE_RE.search(text)
    if not m:
        return None
    code = normalize_code(m.group(1))
    return code if len(code) >= MIN_CODE_LEN else None


def remove_code_line(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = CODE_LINE_RE.sub("", text)
    cleaned = re.sub(r"\n\s*\n\s*\n+", "\n\n", cleaned).strip()
    return cleaned


def fmt_price(value: float) -> str:
    return f"{round(value):,}".replace(",", " ")


def parse_price_number(raw: str) -> float:
    cleaned = raw.replace("\u00a0", "").replace(" ", "")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    else:
        cleaned = cleaned.replace(",", ".")
    return float(cleaned)


def update_price_and_clean_caption(caption: str, new_price: float) -> str:
    text = esc(caption or "")
    formatted = fmt_price(new_price)
    found = False

    def repl(m):
        nonlocal found
        found = True
        return f"{m.group(1)}{formatted} {m.group(3) or 'РіСЂРЅ'}"

    text = PRICE_RE.sub(repl, text, count=1)
    if not found:
        text += f"\n\nР¦С–РЅР° {formatted} РіСЂРЅ"
    return remove_code_line(text)


def apply_promo_logic(caption: str, promo_header: str, discount_percent: float) -> str:
    raw_caption = caption or ""
    if "рџ”Ґ РђРєС†С–Р№РЅР° С†С–РЅР°" in raw_caption or "<s>" in raw_caption:
        return remove_code_line(esc(raw_caption))

    text = esc(raw_caption)
    found = False

    def repl(m):
        nonlocal found
        try:
            price = parse_price_number(m.group(2))
        except ValueError:
            return m.group(0)
        if price <= 0:
            return m.group(0)
        found = True
        new_price = fmt_price(price * (1 - discount_percent / 100))
        currency = m.group(3) or "РіСЂРЅ"
        return f"<s>{m.group(0).rstrip()}</s>\n\nрџ”Ґ РђРєС†С–Р№РЅР° С†С–РЅР°: {new_price} {currency}"

    text = PRICE_RE.sub(repl, text, count=1)
    if not found:
        text += f"\n\nрџ”Ґ РђРєС†С–Р№РЅР° С†С–РЅР° Р·С– Р·РЅРёР¶РєРѕСЋ -{discount_percent:g}%"

    header = esc(promo_header or "")
    if header and header not in text:
        text = f"рџљЁ {header} рџљЁ\n\n{text}"
    return remove_code_line(text)


async def send_post(chat_id: int, photo: str, caption: str, raw_prefill: str = ""):
    kb = get_edit_inline_keyboard(raw_prefill)
    for _ in range(3):
        try:
            if len(caption) <= CAPTION_LIMIT:
                msg = await bot.send_photo(
                    chat_id=chat_id,
                    photo=photo,
                    caption=caption,
                    reply_markup=kb,
                )
            else:
                msg = await bot.send_photo(
                    chat_id=chat_id,
                    photo=photo,
                    reply_markup=kb,
                )
                try:
                    await bot.send_message(
                        chat_id=chat_id, text=caption, parse_mode=ParseMode.HTML
                    )
                except TelegramAPIError:
                    await bot.send_message(
                        chat_id=chat_id, text=caption[:4096], parse_mode=None
                    )
            return msg.message_id
        except TelegramRetryAfter as e:
            logging.warning(f"Flood control: retry after {e.retry_after}s")
            await asyncio.sleep(e.retry_after + 1)
        except TelegramAPIError as e:
            logging.error(f"РћС€РёР±РєР° РѕС‚РїСЂР°РІРєРё РїРѕСЃС‚Р°: {e}")
            return None
    return None


# ---------------------------------------------------------------------------
# Р Р°Р·Р±РѕСЂ С‚Р°Р±Р»РёС†С‹ 1РЎ Рё Google РўР°Р±Р»РёС†
# ---------------------------------------------------------------------------
def as_digits(cell):
    if isinstance(cell, bool) or cell is None:
        return None
    if isinstance(cell, int):
        return str(cell)
    if isinstance(cell, float):
        s = repr(cell)
        if re.fullmatch(r"\d+[eE]\+?\d+", s) or re.fullmatch(r"\d+\.0", s):
            return str(int(cell))
        return None
    s = str(cell).strip()
    if re.fullmatch(r"\d+(?:\.\d+)?[eE]\+?\d+", s):
        try:
            return str(int(float(s)))
        except ValueError:
            return None
    if re.fullmatch(r"\d[\d \u00a0]*", s):
        return re.sub(r"\D", "", s)
    return None


def to_number(cell):
    if isinstance(cell, bool) or cell is None:
        return None
    if isinstance(cell, (int, float)):
        n = float(cell)
    else:
        try:
            n = parse_price_number(str(cell))
        except ValueError:
            return None
    return n if math.isfinite(n) else None


def parse_row(cells):
    code, code_idx = None, None
    for i, c in enumerate(cells):
        digits = as_digits(c)
        if digits:
            norm = normalize_code(digits)
            if len(norm) >= MIN_CODE_LEN:
                code, code_idx = norm, i
                break
    if code is None:
        return None
    for c in reversed(cells[code_idx + 1:]):
        n = to_number(c)
        if n is not None and n > 0:
            return code, n
    return None


def parse_excel(data: bytes) -> dict:
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    prices = {}
    try:
        for row in wb.active.iter_rows(values_only=True):
            cells = [c for c in row if c is not None and str(c).strip() != ""]
            parsed = parse_row(cells)
            if parsed:
                prices[parsed[0]] = parsed[1]
    finally:
        wb.close()
    return prices


def parse_text_table(text: str) -> dict:
    prices = {}
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in re.split(r"[;\t]", line) if p.strip()]
        if len(parts) < 2:
            parts = line.split()
        parsed = parse_row(parts)
        if parsed:
            prices[parsed[0]] = parsed[1]
    return prices


def build_google_sheet_csv_url(raw_url: str) -> str:
    """РџСЂРµРІСЂР°С‰Р°РµС‚ Р»СЋР±СѓСЋ СЃСЃС‹Р»РєСѓ РЅР° Google РўР°Р±Р»РёС†Сѓ (РІРєР»СЋС‡Р°СЏ gid РєРѕРЅРєСЂРµС‚РЅРѕРіРѕ Р»РёСЃС‚Р°) РІ РїСЂСЏРјСѓСЋ CSV-СЃСЃС‹Р»РєСѓ."""
    url = raw_url.strip()
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if not m:
        if "output=csv" in url or "format=csv" in url:
            return url
        raise ValueError("РќРµРІС–СЂРЅРµ РїРѕСЃРёР»Р°РЅРЅСЏ. РЎРєРѕРїС–СЋР№С‚Рµ РїРѕСЃРёР»Р°РЅРЅСЏ Р· Р°РґСЂРµСЃРЅРѕРіРѕ СЂСЏРґРєР° Google РўР°Р±Р»РёС†С–.")

    sheet_id = m.group(1)
    gid_match = re.search(r"[#?&]gid=(\d+)", url)
    gid_part = f"&gid={gid_match.group(1)}" if gid_match else ""
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv{gid_part}"


def fetch_google_sheet_prices(raw_url: str) -> dict:
    csv_url = build_google_sheet_csv_url(raw_url)
    req = urllib.request.Request(csv_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        content_type = resp.headers.get("Content-Type", "")
        raw_bytes = resp.read()

    if "text/html" in content_type.lower():
        raise ValueError(
            "РўР°Р±Р»РёС†СЏ Р·Р°РєСЂРёС‚Р° РґР»СЏ РґРѕСЃС‚СѓРїСѓ! Р’С–РґРєСЂРёР№С‚Рµ РІ Google РўР°Р±Р»РёС†С– В«РќР°Р»Р°С€С‚СѓРІР°РЅРЅСЏ РґРѕСЃС‚СѓРїСѓВ» в†’ В«РЈСЃС–, С…С‚Рѕ РјР°С” РїРѕСЃРёР»Р°РЅРЅСЏВ» (Р§РёС‚Р°С‡)."
        )

    text = raw_bytes.decode("utf-8-sig", errors="replace")
    prices = {}
    reader = csv.reader(io.StringIO(text))
    for row in reader:
        cells = [c for c in row if c is not None and str(c).strip() != ""]
        parsed = parse_row(cells)
        if parsed:
            prices[parsed[0]] = parsed[1]
    return prices


# ---------------------------------------------------------------------------
# РҐСЌРЅРґР»РµСЂС‹
# ---------------------------------------------------------------------------
@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    promo_batches.pop(uid, None)
    s = get_user_settings(uid)
    sheet_status = "вњ… РїС–РґРєР»СЋС‡РµРЅР°" if s.get("sheet_url") else "вќЊ РЅРµ РїС–РґРєР»СЋС‡РµРЅР°"
    await message.answer(
        "РџСЂРёРІС–С‚! рџ‘‹ РЇ РІР°С€ РїРµСЂСЃРѕРЅР°Р»СЊРЅРёР№ РїРѕРјС–С‡РЅРёРє РґР»СЏ СЂРѕР±РѕС‚Рё Р· Р’С–С‚СЂРёРЅРѕСЋ.\n\n"
        f"рџ“‹ Р’Р°С€С– РїРѕС‚РѕС‡РЅС– РЅР°Р»Р°С€С‚СѓРІР°РЅРЅСЏ:\n"
        f"вЂў РђРєС†С–СЏ: {esc(s['promo'])}\n"
        f"вЂў Р—РЅРёР¶РєР°: {s['discount']:g}%\n"
        f"вЂў Google РўР°Р±Р»РёС†СЏ: {sheet_status}\n\n"
        "вЂў РџРµСЂРµСЃРёР»Р°Р№С‚Рµ Р·РІРёС‡Р°Р№РЅС– РїРѕСЃС‚Рё СЃСЋРґРё вЂ” Р±Р°Р·Р° Р·Р°С…РёС‰РµРЅР° РІС–Рґ РґСѓР±Р»С–РєР°С‚С–РІ.\n"
        "вЂў РќР°С‚РёСЃРєР°Р№С‚Рµ В«рџ”Ґ РђРєС†С–СЏВ», С‰РѕР± РїРµСЂРµСЃР»Р°С‚Рё С‚РѕРІР°СЂРё С– РЅР° Р»РµС‚Сѓ РѕС‚СЂРёРјР°С‚Рё СЂРѕР·СЂР°С…СѓРЅРѕРє Р·РЅРёР¶РєРё!\n"
        "вЂў РџС–Рґ РєРѕР¶РЅРёРј РІС–РґРїСЂР°РІР»РµРЅРёРј РїРѕСЃС‚РѕРј С” РєРЅРѕРїРєР° В«вњЏпёЏ Р РµРґР°РіСѓРІР°С‚РёВ».",
        reply_markup=get_main_keyboard(),
    )


@dp.message(F.text.in_({BTN_BACK, BTN_EDIT_CANCEL}))
async def cancel_to_main_menu(message: Message, state: FSMContext):
    uid = message.from_user.id
    await state.clear()
    promo_batches.pop(uid, None)
    await message.answer("рџЏ  Р’Рё РїРѕРІРµСЂРЅСѓР»РёСЃСЏ РґРѕ РіРѕР»РѕРІРЅРѕРіРѕ РјРµРЅСЋ.", reply_markup=get_main_keyboard())


@dp.message(AdminStates.waiting_for_promo_photos, F.photo)
async def collect_promo_photos(message: Message, state: FSMContext):
    uid = message.from_user.id
    batch = promo_batches.setdefault(uid, [])
    batch.append({"photo": message.photo[-1].file_id, "caption": message.caption or ""})
    count = len(batch)
    await message.answer(
        f"вњ… Р”РѕРґР°РЅРѕ С‚РѕРІР°СЂС–РІ РґР»СЏ Р°РєС†С–С—: <b>{count}</b>. РќР°РґСЃРёР»Р°Р№С‚Рµ С‰Рµ Р°Р±Рѕ РЅР°С‚РёСЃРЅС–С‚СЊ В«Р“РѕС‚РѕРІРѕВ».",
        reply_markup=get_promo_keyboard(),
    )


@dp.message(F.photo)
async def auto_collect_posts(message: Message, state: FSMContext):
    if await state.get_state() in NO_AUTOCOLLECT_STATES:
        return

    uid_int = message.from_user.id
    caption = message.caption or ""
    photo = message.photo[-1].file_id

    if uid_int not in _import_queues:
        _import_queues[uid_int] = []
    _import_queues[uid_int].append({"photo": photo, "caption": caption})

    if uid_int in _import_tasks:
        _import_tasks[uid_int].cancel()

    _import_tasks[uid_int] = asyncio.create_task(_process_queue(uid_int, message))


@dp.message(F.text.in_(MENU_TEXTS))
async def handle_menu_buttons(message: Message, state: FSMContext):
    uid_int = message.from_user.id
    text = message.text
    await state.clear()
    promo_batches.pop(uid_int, None)

    settings = get_user_settings(uid_int)
    total = get_user_total_count(uid_int)
    has_sheet = bool(settings.get("sheet_url"))

    if text == BTN_SYNC:
        if total == 0:
            await message.answer(
                "вљ пёЏ Р’Р°С€Р° Р±Р°Р·Р° РґР°РЅРёС… РїРѕСЂРѕР¶РЅСЏ! РџРµСЂРµС€Р»С–С‚СЊ РїРѕСЃС‚Рё Р· РіСЂСѓРїРё СЃСЋРґРё.",
                reply_markup=get_main_keyboard(),
            )
            return
        await state.set_state(AdminStates.waiting_for_group_table)
        hint_sheet = (
            "\n\nвЃпёЏ РђР±Рѕ РЅР°С‚РёСЃРЅС–С‚СЊ РєРЅРѕРїРєСѓ РЅРёР¶С‡Рµ, С‰РѕР± Р·Р°РІР°РЅС‚Р°Р¶РёС‚Рё РґР°РЅС– Р· РІР°С€РѕС— РїСЂРёРІ'СЏР·Р°РЅРѕС— Google РўР°Р±Р»РёС†С–!"
            if has_sheet
            else "\n\nрџ’Ў <i>РџРѕСЂР°РґР°: РІРё РјРѕР¶РµС‚Рµ РѕРґРёРЅ СЂР°Р· РїСЂРёРІ'СЏР·Р°С‚Рё СЃРІРѕСЋ Google РўР°Р±Р»РёС†СЋ С‡РµСЂРµР· РєРЅРѕРїРєСѓ В«рџ”— РџС–РґРєР»СЋС‡РёС‚Рё Google РўР°Р±Р»РёС†СЋВ», С‰РѕР± РЅРµ СЃРєРёРґР°С‚Рё С„Р°Р№Р» С‰РѕСЂР°Р·Сѓ.</i>"
        )
        await message.answer(
            f"рџ“Ґ РЈ РІР°С€С–Р№ Р±Р°Р·С– РґР°РЅРёС… Р·Р±РµСЂРµР¶РµРЅРѕ РІРёСЂРѕР±С–РІ: <b>{total} С€С‚.</b>\n\n"
            "РќР°РґС–С€Р»С–С‚СЊ С„Р°Р№Р» Excel (<code>.xlsx</code>) Р°Р±Рѕ СЃРєРѕРїС–СЋР№С‚Рµ С‚РµРєСЃС‚ С–Р· С‚Р°Р±Р»РёС†С– С†С–РЅРѕСѓС‚РІРѕСЂРµРЅРЅСЏ 1РЎ."
            f"{hint_sheet}\n"
            "<i>(РџС–СЃР»СЏ РїС–РґС‚РІРµСЂРґР¶РµРЅРЅСЏ РІСЃРµ, С‡РѕРіРѕ РЅРµРјР°С” РІ С†С–Р№ С‚Р°Р±Р»РёС†С–, Р±СѓРґРµ РІРёРґР°Р»РµРЅРѕ СЏРє РїСЂРѕРґР°РЅРµ)</i>",
            reply_markup=get_sync_source_keyboard(has_sheet),
        )

    elif text == BTN_SHEET_SETUP:
        await state.set_state(AdminStates.waiting_for_sheet_url)
        current_info = (
            f"рџ”— Р—Р°СЂР°Р· РїС–РґРєР»СЋС‡РµРЅР° С‚Р°Р±Р»РёС†СЏ:\n<code>{esc(settings['sheet_url'])}</code>\n\n"
            "Р©РѕР± Р·Р°РјС–РЅРёС‚Рё С—С—, РЅР°РґС–С€Р»С–С‚СЊ РЅРѕРІРµ РїРѕСЃРёР»Р°РЅРЅСЏ РЅР° Google РўР°Р±Р»РёС†СЋ (Р°Р±Рѕ РІС–РґРІ'СЏР¶С–С‚СЊ РїРѕС‚РѕС‡РЅСѓ РєРЅРѕРїРєРѕСЋ РЅРёР¶С‡Рµ):"
            if has_sheet
            else "рџ”— <b>РџС–РґРєР»СЋС‡РµРЅРЅСЏ РѕСЃРѕР±РёСЃС‚РѕС— Google РўР°Р±Р»РёС†С–</b>\n\n"
                 "1. Р’С–РґРєСЂРёР№С‚Рµ РІР°С€Сѓ Google РўР°Р±Р»РёС†СЋ Р· РєРѕРґР°РјРё С‚Р° С†С–РЅР°РјРё.\n"
                 "2. РќР°С‚РёСЃРЅС–С‚СЊ В«РџРѕРґС–Р»РёС‚РёСЃСЏВ» в†’ В«РЈСЃС–, С…С‚Рѕ РјР°С” РїРѕСЃРёР»Р°РЅРЅСЏВ» (СЂРѕР»СЊ: <b>Р§РёС‚Р°С‡</b>).\n"
                 "3. РЎРєРѕРїС–СЋР№С‚Рµ РїРѕСЃРёР»Р°РЅРЅСЏ Р· Р±СЂР°СѓР·РµСЂР° С‚Р° РЅР°РґС–С€Р»С–С‚СЊ Р№РѕРіРѕ СЃСЋРґРё.\n\n"
                 "<i>РџРѕСЃРёР»Р°РЅРЅСЏ Р·Р°РєСЂС–РїРёС‚СЊСЃСЏ Р»РёС€Рµ Р·Р° РІР°С€РёРј РѕР±Р»С–РєРѕРІРёРј Р·Р°РїРёСЃРѕРј Сѓ Р±Р°Р·С– РґР°РЅРёС….</i>"
        )
        await message.answer(
            current_info,
            reply_markup=get_sheet_setup_keyboard(has_sheet),
        )

    elif text == BTN_PROMO:
        promo_batches[uid_int] = []
        await state.set_state(AdminStates.waiting_for_promo_photos)
        db_hint = (
            f"\nвЂў РђР±Рѕ РЅР°С‚РёСЃРЅС–С‚СЊ В«<b>{BTN_PROMO_ALL_DB}</b>В», С‰РѕР± РјРёС‚С‚С”РІРѕ СЃС„РѕСЂРјСѓРІР°С‚Рё Р°РєС†С–Р№РЅС– РїРѕСЃС‚Рё РґР»СЏ РІСЃС–С… Р·Р±РµСЂРµР¶РµРЅРёС… С‚РѕРІР°СЂС–РІ Сѓ Р±Р°Р·С– (<b>{total} С€С‚.</b>) Р±РµР· РїРµСЂРµСЃРёР»Р°РЅРЅСЏ!"
            if total > 0
            else ""
        )
        await message.answer(
            f"рџ”Ґ <b>Р РµР¶РёРј Р°РєС†С–С— (РїРѕС‚РѕС‡РЅР° Р·РЅРёР¶РєР°: {settings['discount']:g}%)</b>\n\n"
            "вЂў РџРµСЂРµС€Р»С–С‚СЊ СЃСЋРґРё РѕРєСЂРµРјС– С‚РѕРІР°СЂРё (РЅС–СЏРєРёС… РєРѕРґС–РІ РЅРµ РїРѕС‚СЂС–Р±РЅРѕ!), Р° РїРѕС‚С–Рј РЅР°С‚РёСЃРЅС–С‚СЊ В«вњ… Р“РѕС‚РѕРІРѕ, Р·Р°СЃС‚РѕСЃСѓРІР°С‚Рё Р·РЅРёР¶РєСѓВ»."
            f"{db_hint}",
            reply_markup=get_promo_keyboard(has_db_posts=(total > 0)),
        )

    elif text == BTN_STATS:
        sheet_label = "вњ… РїС–РґРєР»СЋС‡РµРЅР°" if has_sheet else "вќЊ РЅРµ РїС–РґРєР»СЋС‡РµРЅР°"
        await message.answer(
            f"рџ“Љ РЎС‚Р°С‚РёСЃС‚РёРєР°:\n"
            f"вЂў Р—Р°РіР°Р»РѕРј Р·Р±РµСЂРµР¶РµРЅРёС… С‚РѕРІР°СЂС–РІ Сѓ РІР°С€С–Р№ Р±Р°Р·С–: <b>{total} С€С‚.</b>\n"
            f"вЂў Р’Р°С€Р° РїРѕС‚РѕС‡РЅР° Р°РєС†С–СЏ: {esc(settings['promo'])}\n"
            f"вЂў Р’Р°С€Р° РїРѕС‚РѕС‡РЅР° Р·РЅРёР¶РєР°: {settings['discount']:g}%\n"
            f"вЂў Google РўР°Р±Р»РёС†СЏ: {sheet_label}",
            reply_markup=get_main_keyboard(),
        )

    elif text == BTN_CLEAR:
        await state.set_state(AdminStates.waiting_for_clear_confirm)
        await message.answer(
            f"вљ пёЏ Р’Рё РІРїРµРІРЅРµРЅС–? Р‘СѓРґРµ РІРёРґР°Р»РµРЅРѕ РІСЃС– С‚РѕРІР°СЂРё Р· Р±Р°Р·Рё (<b>{total} С€С‚.</b>).",
            reply_markup=get_confirm_keyboard(BTN_CLEAR_CONFIRM),
        )

    elif text == BTN_PROMO_TEXT:
        await state.set_state(AdminStates.waiting_for_custom_promo)
        await message.answer(
            "вњЌпёЏ РќР°РґС–С€Р»С–С‚СЊ С‚РµРєСЃС‚РѕРј РЅРѕРІРёР№ Р·Р°РіРѕР»РѕРІРѕРє РґР»СЏ РІР°С€РѕС— Р°РєС†С–С—:",
            reply_markup=get_cancel_keyboard(),
        )

    elif text == BTN_DISCOUNT:
        await state.set_state(AdminStates.waiting_for_custom_discount)
        await message.answer(
            "рџ”ў Р’РІРµРґС–С‚СЊ С‡РёСЃР»РѕРј Р±Р°Р¶Р°РЅРёР№ РІС–РґСЃРѕС‚РѕРє Р·РЅРёР¶РєРё (РЅР°РїСЂРёРєР»Р°Рґ: 6 Р°Р±Рѕ 12):",
            reply_markup=get_cancel_keyboard(),
        )

    elif text == BTN_SETTINGS:
        sheet_line = (
            f"\nвЂў Google РўР°Р±Р»РёС†СЏ: <code>{esc(settings['sheet_url'])}</code>"
            if has_sheet
            else "\nвЂў Google РўР°Р±Р»РёС†СЏ: РЅРµ РїС–РґРєР»СЋС‡РµРЅР°"
        )
        await message.answer(
            f"рџ“‹ Р’Р°С€С– РїРѕС‚РѕС‡РЅС– РЅР°Р»Р°С€С‚СѓРІР°РЅРЅСЏ:\n"
            f"вЂў РђРєС†С–СЏ: {esc(settings['promo'])}\n"
            f"вЂў Р—РЅРёР¶РєР°: {settings['discount']:g}%"
            f"{sheet_line}",
            reply_markup=get_main_keyboard(),
        )


@dp.message(AdminStates.waiting_for_sheet_url, F.text == BTN_SHEET_CLEAR)
async def clear_user_sheet_url(message: Message, state: FSMContext):
    uid = message.from_user.id
    s = get_user_settings(uid)
    db.set_settings(uid, s["promo"], s["discount"], sheet_url="")
    await state.clear()
    await message.answer("рџ—‘ РџРѕСЃРёР»Р°РЅРЅСЏ РЅР° Google РўР°Р±Р»РёС†СЋ РІРёРґР°Р»РµРЅРѕ Р· РІР°С€РёС… РЅР°Р»Р°С€С‚СѓРІР°РЅСЊ.", reply_markup=get_main_keyboard())


@dp.message(AdminStates.waiting_for_sheet_url, F.text)
async def save_user_sheet_url(message: Message, state: FSMContext):
    uid = message.from_user.id
    raw_url = message.text.strip()
    has_sheet = bool(get_user_settings(uid).get("sheet_url"))

    await message.answer("вЏі РџРµСЂРµРІС–СЂСЏСЋ РґРѕСЃС‚СѓРї РґРѕ Google РўР°Р±Р»РёС†С–...")
    try:
        prices = await asyncio.to_thread(fetch_google_sheet_prices, raw_url)
    except Exception as e:
        await message.answer(
            f"вќЊ РќРµ РІРґР°Р»РѕСЃСЏ РїСЂРѕС‡РёС‚Р°С‚Рё С‚Р°Р±Р»РёС†СЋ: {esc(e)}\n\nРџРµСЂРµРІС–СЂС‚Рµ РїРѕСЃРёР»Р°РЅРЅСЏ С‚Р° РїСЂР°РІР° РґРѕСЃС‚СѓРїСѓ Р№ СЃРїСЂРѕР±СѓР№С‚Рµ С‰Рµ СЂР°Р·:",
            reply_markup=get_sheet_setup_keyboard(has_sheet),
        )
        return

    if not prices:
        await message.answer(
            "вљ пёЏ РўР°Р±Р»РёС†СЏ РІС–РґРєСЂРёР»Р°СЃСЏ, Р°Р»Рµ РІ РЅС–Р№ РЅРµ Р·РЅР°Р№РґРµРЅРѕ Р¶РѕРґРЅРѕРіРѕ С€С‚СЂРёС…РєРѕРґСѓ С‚Р° С†С–РЅРё.\n"
            "РџРµСЂРµРІС–СЂС‚Рµ, С‰Рѕ РІ С‚Р°Р±Р»РёС†С– С” СЃС‚РѕРІРїС†С– Р·С– С€С‚СЂРёС…РєРѕРґРѕРј С‚Р° С†С–РЅРѕСЋ, С– РЅР°РґС–С€Р»С–С‚СЊ РїРѕСЃРёР»Р°РЅРЅСЏ С‰Рµ СЂР°Р·:",
            reply_markup=get_sheet_setup_keyboard(has_sheet),
        )
        return

    s = get_user_settings(uid)
    db.set_settings(uid, s["promo"], s["discount"], sheet_url=raw_url)
    await state.clear()
    await message.answer(
        f"вњ… <b>Google РўР°Р±Р»РёС†СЋ СѓСЃРїС–С€РЅРѕ РїС–РґРєР»СЋС‡РµРЅРѕ РґРѕ РІР°С€РѕРіРѕ РїСЂРѕС„С–Р»СЋ!</b>\n"
        f"вЂў Р РѕР·РїС–Р·РЅР°РЅРѕ РїРѕР·РёС†С–Р№ Сѓ С‚Р°Р±Р»РёС†С–: <b>{len(prices)} С€С‚.</b>\n\n"
        "РўРµРїРµСЂ РїСЂРё РЅР°С‚РёСЃРєР°РЅРЅС– В«рџ”„ РћС‚СЂРёРјР°С‚Рё РѕРЅРѕРІР»РµРЅС– РїРѕСЃС‚Рё Р·Р° С‚Р°Р±Р»РёС†РµСЋВ» РІРё Р·РјРѕР¶РµС‚Рµ РѕРЅРѕРІР»СЋРІР°С‚Рё Р±Р°Р·Сѓ РІ РѕРґРёРЅ РєР»С–Рє РЅР°РїСЂСЏРјСѓ Р· РЅРµС—!",
        reply_markup=get_main_keyboard(),
    )


@dp.message(AdminStates.waiting_for_clear_confirm, F.text == BTN_CLEAR_CONFIRM)
async def confirm_clear(message: Message, state: FSMContext):
    uid = message.from_user.id
    db.clear_posts(uid)
    await state.clear()
    await message.answer("рџ—‘ Р’Р°С€Р° Р±Р°Р·Р° РґР°РЅРёС… РїРѕРІРЅС–СЃС‚СЋ РѕС‡РёС‰РµРЅР°.", reply_markup=get_main_keyboard())


@dp.message(AdminStates.waiting_for_promo_photos, F.text == BTN_PROMO_ALL_DB)
async def apply_promo_to_all_db_posts(message: Message, state: FSMContext):
    uid = message.from_user.id
    promo_batches.pop(uid, None)
    await state.clear()

    flat_posts = db.get_posts(uid)
    if not flat_posts:
        await message.answer(
            "вљ пёЏ Р’Р°С€Р° Р±Р°Р·Р° РґР°РЅРёС… РїРѕСЂРѕР¶РЅСЏ! РЎРїРѕС‡Р°С‚РєСѓ РґРѕРґР°Р№С‚Рµ Р°Р±Рѕ РїРµСЂРµС€Р»С–С‚СЊ С‚РѕРІР°СЂРё.",
            reply_markup=get_main_keyboard(),
        )
        return

    settings = get_user_settings(uid)
    await message.answer(
        f"рџ”„ Р¤РѕСЂРјСѓСЋ Р°РєС†С–Р№РЅС– РїРѕСЃС‚Рё РґР»СЏ РІСЃС–С”С— Р±Р°Р·Рё (<b>{len(flat_posts)} С€С‚.</b>, Р·РЅРёР¶РєР° -{settings['discount']:g}%)..."
    )

    sent, failed = 0, 0
    for code_key, post in flat_posts.items():
        caption = apply_promo_logic(post["caption"], settings["promo"], settings["discount"])
        msg_id = await send_post(uid, post["photo"], caption)
        if msg_id is not None:
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(0.3)

    report = (
        f"вњ… Р“РѕС‚РѕРІРѕ! РќР°РґС–СЃР»Р°РЅРѕ Р°РєС†С–Р№РЅРёС… РїРѕСЃС‚С–РІ С–Р· Р±Р°Р·Рё: <b>{sent} С€С‚.</b>\n"
        "РЈСЃС– С†С–РЅРё РїРµСЂРµСЂР°С…РѕРІР°РЅС– Р·С– Р·РЅРёР¶РєРѕСЋ, Р°РєС†С–Р№РЅРёР№ Р·Р°РіРѕР»РѕРІРѕРє РґРѕРґР°РЅРѕ, Р° С€С‚СЂРёС…РєРѕРґРё РїСЂРёС…РѕРІР°РЅС– вЂ” РјРѕР¶РµС‚Рµ РѕРґСЂР°Р·Сѓ РїРµСЂРµСЃРёР»Р°С‚Рё РІ РіСЂСѓРїСѓ!\n"
        "РџС–Рґ РєРѕР¶РЅРёРј РїРѕСЃС‚РѕРј С” РєРЅРѕРїРєР° В«вњЏпёЏ Р РµРґР°РіСѓРІР°С‚РёВ»."
    )
    if failed:
        report += f"\nвљ пёЏ РќРµ РІРґР°Р»РѕСЃСЏ РЅР°РґС–СЃР»Р°С‚Рё: <b>{failed}</b> (РґРµС‚Р°Р»С– РІ Р»РѕРіР°С…)"
    await message.answer(report, reply_markup=get_main_keyboard())


@dp.message(AdminStates.waiting_for_promo_photos, F.text == BTN_PROMO_DONE)
async def finish_promo_batch(message: Message, state: FSMContext):
    uid = message.from_user.id
    batch = promo_batches.pop(uid, [])
    await state.clear()

    if not batch:
        await message.answer("вќЊ Р’Рё РЅРµ РЅР°РґС–СЃР»Р°Р»Рё Р¶РѕРґРЅРѕРіРѕ С‚РѕРІР°СЂСѓ РґР»СЏ Р°РєС†С–С—!", reply_markup=get_main_keyboard())
        return

    settings = get_user_settings(uid)
    await message.answer(f"рџ”„ Р¤РѕСЂРјСѓСЋ Р°РєС†С–Р№РЅС– РїРѕСЃС‚Рё (Р·РЅРёР¶РєР° -{settings['discount']:g}%)...")

    sent, failed = 0, 0
    for item in batch:
        caption = apply_promo_logic(item["caption"], settings["promo"], settings["discount"])
        msg_id = await send_post(uid, item["photo"], caption)
        if msg_id is not None:
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(0.3)

    report = (
        f"вњ… Р“РѕС‚РѕРІРѕ! РќР°РґС–СЃР»Р°РЅРѕ Р°РєС†С–Р№РЅРёС… РїРѕСЃС‚С–РІ: <b>{sent}</b>\n"
        "РЈСЃС– С†С–РЅРё Р·С– Р·РЅРёР¶РєРѕСЋ, С€С‚СЂРёС…РєРѕРґРё РїСЂРёС…РѕРІР°РЅС– вЂ” РјРѕР¶РµС‚Рµ РїРµСЂРµСЃРёР»Р°С‚Рё Сѓ РіСЂСѓРїСѓ!\n"
        "РџС–Рґ РєРѕР¶РЅРёРј РїРѕСЃС‚РѕРј С” РєРЅРѕРїРєР° В«вњЏпёЏ Р РµРґР°РіСѓРІР°С‚РёВ»."
    )
    if failed:
        report += f"\nвљ пёЏ РќРµ РІРґР°Р»РѕСЃСЏ РЅР°РґС–СЃР»Р°С‚Рё: <b>{failed}</b> (РґРµС‚Р°Р»С– РІ Р»РѕРіР°С…)"
    await message.answer(report, reply_markup=get_main_keyboard())


@dp.callback_query(F.data == "edit_caption")
async def on_edit_caption(callback: CallbackQuery, state: FSMContext):
    msg = callback.message
    if msg is None or not msg.photo:
        await callback.answer("Р¦Рµ РїРѕРІС–РґРѕРјР»РµРЅРЅСЏ РЅРµ РјРѕР¶РЅР° СЂРµРґР°РіСѓРІР°С‚Рё.", show_alert=True)
        return

    old_caption = msg.caption or ""
    if old_caption == "(Р‘РµР· РїС–РґРїРёСЃСѓ)":
        old_caption = ""
    photo_id = msg.photo[-1].file_id

    await state.set_state(AdminStates.waiting_for_edit_caption)
    await state.update_data(
        edit_chat_id=msg.chat.id,
        edit_message_id=msg.message_id,
        edit_old_caption=old_caption,
        edit_photo_id=photo_id,
    )
    await callback.answer()

    if old_caption:
        await callback.message.answer(
            "вњЏпёЏ <b>РџРѕС‚РѕС‡РЅРёР№ С‚РµРєСЃС‚ РїРѕСЃС‚Р°</b> (РЅР°С‚РёСЃРЅС–С‚СЊ РЅР° Р±Р»РѕРє РЅРёР¶С‡Рµ, С‰РѕР± СЃРєРѕРїС–СЋРІР°С‚Рё, РІСЃС‚Р°РІС‚Рµ РІ РїРѕР»Рµ РІРІРѕРґСѓ Р№ РґРѕРїРёС€С–С‚СЊ РєРѕРґ):\n\n"
            f"<pre>{esc(old_caption)}</pre>\n"
            "рџ’Ў <b>РЁРІРёРґРєРёР№ СЃРїРѕСЃС–Р±:</b> СЏРєС‰Рѕ РїРѕС‚СЂС–Р±РЅРѕ Р»РёС€Рµ РґРѕРґР°С‚Рё РєРѕРґ РґРѕ С†СЊРѕРіРѕ РѕРїРёСЃСѓ вЂ” РїСЂРѕСЃС‚Рѕ РЅР°РґС–С€Р»С–С‚СЊ <code>РљРѕРґ 1000287002666</code> (Р°Р±Рѕ СЃР°РјС– С†РёС„СЂРё РєРѕРґСѓ), С– СЏ Р°РІС‚РѕРјР°С‚РёС‡РЅРѕ РІСЃС‚Р°РІР»СЋ Р№РѕРіРѕ РІ С‚РµРєСЃС‚ С– Р·Р±РµСЂРµР¶Сѓ РїРѕСЃС‚ РІ Р±Р°Р·Сѓ!",
            reply_markup=get_edit_cancel_keyboard(),
        )
    else:
        await callback.message.answer(
            "вњЏпёЏ РЈ С†СЊРѕРіРѕ РїРѕСЃС‚Р° РїРѕРєРё РЅРµРјР°С” РїС–РґРїРёСЃСѓ. РќР°РґС–С€Р»С–С‚СЊ РЅРѕРІРёР№ С‚РµРєСЃС‚ РґР»СЏ РЅСЊРѕРіРѕ (РЅР°РїСЂРёРєР»Р°Рґ, Р· СЂСЏРґРєРѕРј <code>РљРѕРґ 1000287002666</code>):",
            reply_markup=get_edit_cancel_keyboard(),
        )


def _insert_code_into_caption(old_caption: str, code_input: str) -> str:
    digits = normalize_code(code_input)
    code_line = f"РљРѕРґ {digits}"
    if not old_caption:
        return code_line

    lines = old_caption.splitlines()
    for i, line in enumerate(lines):
        if re.search(r"С†С–РЅР°", line, re.IGNORECASE):
            lines.insert(i, code_line)
            return "\n".join(lines)

    return f"{old_caption.rstrip()}\n{code_line}"


@dp.message(AdminStates.waiting_for_edit_caption, F.text)
async def save_edited_caption(message: Message, state: FSMContext):
    uid = message.from_user.id
    data = await state.get_data()
    chat_id = data.get("edit_chat_id")
    message_id = data.get("edit_message_id")
    old_caption = data.get("edit_old_caption") or ""
    photo_id = data.get("edit_photo_id")

    raw_input = re.sub(r"^@\w+\s*", "", message.text).strip()
    await state.clear()

    if not chat_id or not message_id:
        await message.answer("вќЊ РџРѕРјРёР»РєР° СЃРµСЃС–С— СЂРµРґР°РіСѓРІР°РЅРЅСЏ. РЎРїСЂРѕР±СѓР№С‚Рµ С‰Рµ СЂР°Р·.", reply_markup=get_main_keyboard())
        return

    is_only_code = bool(
        re.fullmatch(r"(?:(?:С€С‚СЂРёС…РєРѕРґ|РєРѕРґ)[ \t]*[:\-]?[ \t]*)?\d[\d ]*", raw_input, re.IGNORECASE)
        and len(normalize_code(raw_input)) >= MIN_CODE_LEN
    )

    if is_only_code and old_caption:
        new_caption = _insert_code_into_caption(old_caption, raw_input)
    else:
        new_caption = raw_input

    try:
        await bot.edit_message_caption(
            chat_id=chat_id,
            message_id=message_id,
            caption=new_caption,
            parse_mode=ParseMode.HTML,
            reply_markup=get_edit_inline_keyboard(),
        )
    except TelegramAPIError as e:
        logging.error(f"РџРѕРјРёР»РєР° СЂРµРґР°РіСѓРІР°РЅРЅСЏ caption: {e}")
        await message.answer(
            f"вќЊ РќРµ РІРґР°Р»РѕСЃСЏ РѕРЅРѕРІРёС‚Рё РїРѕСЃС‚ Сѓ Telegram: {esc(e)}\n"
            "РњРѕР¶Р»РёРІРѕ, С‚РµРєСЃС‚ Р·Р°РЅР°РґС‚Рѕ РґРѕРІРіРёР№ Р°Р±Рѕ РјС–СЃС‚РёС‚СЊ РЅРµРІР°Р»С–РґРЅС– HTML-С‚РµРіРё.",
            reply_markup=get_main_keyboard(),
        )
        return

    plain_caption = re.sub(r"<[^>]+>", "", new_caption)
    code = extract_code_from_text(plain_caption)
    if code and photo_id:
        is_update = db.upsert_post(uid, code, photo_id, plain_caption)
        total = get_user_total_count(uid)
        action_word = "РѕРЅРѕРІР»РµРЅРѕ РІ Р±Р°Р·С–" if is_update else "РґРѕРґР°РЅРѕ РІ Р±Р°Р·Сѓ"
        await message.answer(
            f"вњ… РџС–РґРїРёСЃ РѕРЅРѕРІР»РµРЅРѕ, Р° С‚РѕРІР°СЂ Р· РєРѕРґРѕРј <code>{code}</code> Р°РІС‚РѕРјР°С‚РёС‡РЅРѕ {action_word}!\n"
            f"рџ“¦ Р’СЃСЊРѕРіРѕ Сѓ Р±Р°Р·С–: <b>{total} С€С‚.</b>",
            reply_markup=get_main_keyboard(),
        )
    else:
        await message.answer("вњ… РџС–РґРїРёСЃ РґРѕ РїРѕСЃС‚Р° СѓСЃРїС–С€РЅРѕ РѕРЅРѕРІР»РµРЅРѕ!", reply_markup=get_main_keyboard())


async def _prepare_sync_confirmation(message: Message, state: FSMContext, uid: int, price_database: dict):
    flat_posts = db.get_posts(uid)
    matched = [c for c in flat_posts if c in price_database]
    to_remove = len(flat_posts) - len(matched)
    not_found = [c for c in price_database if c not in flat_posts]

    if not matched:
        await state.clear()
        await message.answer(
            f"вќЊ Р–РѕРґРµРЅ С‚РѕРІР°СЂ С–Р· Р±Р°Р·Рё РЅРµ Р·РЅР°Р№РґРµРЅРѕ РІ С‚Р°Р±Р»РёС†С– (СЂРѕР·РїС–Р·РЅР°РЅРѕ РїРѕР·РёС†С–Р№: {len(price_database)}).\n"
            "Р‘Р°Р·Сѓ РЅРµ Р·РјС–РЅРµРЅРѕ. РџРµСЂРµРІС–СЂС‚Рµ, С‰Рѕ РІ С‚Р°Р±Р»РёС†С– СЃР°РјРµ С€С‚СЂРёС…РєРѕРґРё.",
            reply_markup=get_main_keyboard(),
        )
        return

    await state.update_data(prices=price_database)
    await state.set_state(AdminStates.waiting_for_sync_confirm)
    await message.answer(
        f"рџ”Ћ Р РѕР·РїС–Р·РЅР°РЅРѕ РїРѕР·РёС†С–Р№ Сѓ С‚Р°Р±Р»РёС†С–: <b>{len(price_database)}</b>\n"
        f"вЂў РЈ Р±Р°Р·С–: <b>{len(flat_posts)}</b>\n"
        f"вЂў Р—Р±С–РіС–РІ (Р±СѓРґСѓС‚СЊ РѕРЅРѕРІР»РµРЅС–): <b>{len(matched)}</b>\n"
        f"вЂў Р‘СѓРґРµ РІРёРґР°Р»РµРЅРѕ Р· Р±Р°Р·Рё СЏРє РїСЂРѕРґР°РЅС–: <b>{to_remove}</b>\n"
        f"вЂў Р„ РІ С‚Р°Р±Р»РёС†С–, Р°Р»Рµ РЅРµРјР°С” РІ Р±Р°Р·С–: <b>{len(not_found)}</b>\n\n"
        "РџС–РґС‚РІРµСЂРґРёС‚Рё РѕРЅРѕРІР»РµРЅРЅСЏ?",
        reply_markup=get_confirm_keyboard(BTN_SYNC_CONFIRM),
    )


@dp.message(AdminStates.waiting_for_group_table, F.text == BTN_SYNC_FROM_SHEET)
async def process_google_sheet_sync(message: Message, state: FSMContext):
    uid = message.from_user.id
    settings = get_user_settings(uid)
    sheet_url = settings.get("sheet_url") or ""

    if not sheet_url:
        await message.answer(
            "вќЊ РЈ РІР°СЃ С‰Рµ РЅРµ РїС–РґРєР»СЋС‡РµРЅР° Google РўР°Р±Р»РёС†СЏ. РќР°С‚РёСЃРЅС–С‚СЊ В«рџ”— РџС–РґРєР»СЋС‡РёС‚Рё Google РўР°Р±Р»РёС†СЋВ» РІ РіРѕР»РѕРІРЅРѕРјСѓ РјРµРЅСЋ.",
            reply_markup=get_cancel_keyboard(),
        )
        return

    await message.answer("вЃпёЏ Р—Р°РІР°РЅС‚Р°Р¶СѓСЋ СЃРІС–Р¶С– РґР°РЅС– Р· РІР°С€РѕС— Google РўР°Р±Р»РёС†С–...")
    try:
        price_database = await asyncio.to_thread(fetch_google_sheet_prices, sheet_url)
    except Exception as e:
        await message.answer(
            f"вќЊ РџРѕРјРёР»РєР° Р·Р°РІР°РЅС‚Р°Р¶РµРЅРЅСЏ Google РўР°Р±Р»РёС†С–: {esc(e)}\n"
            "Р’Рё РјРѕР¶РµС‚Рµ РїРµСЂРµРІС–СЂРёС‚Рё РґРѕСЃС‚СѓРї РґРѕ С‚Р°Р±Р»РёС†С– Р°Р±Рѕ РЅР°РґС–СЃР»Р°С‚Рё С„Р°Р№Р» <code>.xlsx</code> РІСЂСѓС‡РЅСѓ.",
            reply_markup=get_sync_source_keyboard(True),
        )
        return

    if not price_database:
        await message.answer(
            "вќЊ РЈ Google РўР°Р±Р»РёС†С– РЅРµ РІРґР°Р»РѕСЃСЏ СЂРѕР·РїС–Р·РЅР°С‚Рё С€С‚СЂРёС…РєРѕРґРё С‚Р° С†С–РЅРё. РџРµСЂРµРІС–СЂС‚Рµ С‚Р°Р±Р»РёС†СЋ Р°Р±Рѕ РЅР°РґС–С€Р»С–С‚СЊ <code>.xlsx</code>.",
            reply_markup=get_sync_source_keyboard(True),
        )
        return

    await _prepare_sync_confirmation(message, state, uid, price_database)


@dp.message(
    AdminStates.waiting_for_group_table,
    F.document | (F.text & ~F.text.in_(MENU_TEXTS))
)
async def process_table(message: Message, state: FSMContext):
    uid = message.from_user.id
    settings = get_user_settings(uid)
    has_sheet = bool(settings.get("sheet_url"))
    price_database = {}

    if message.document:
        name = (message.document.file_name or "").lower()
        if not name.endswith(".xlsx"):
            await message.answer(
                "вќЊ РџС–РґС‚СЂРёРјСѓС”С‚СЊСЃСЏ Р»РёС€Рµ С„РѕСЂРјР°С‚ <code>.xlsx</code> (Р°Р±Рѕ РЅР°РґС–С€Р»С–С‚СЊ С‚РµРєСЃС‚ С‚Р°Р±Р»РёС†С–).",
                reply_markup=get_sync_source_keyboard(has_sheet),
            )
            return
        try:
            file_info = await bot.get_file(message.document.file_id)
            buf = await bot.download_file(file_info.file_path)
            price_database = await asyncio.to_thread(parse_excel, buf.read())
        except Exception as e:
            await message.answer(
                f"вќЊ РџРѕРјРёР»РєР° С‡РёС‚Р°РЅРЅСЏ С„Р°Р№Р»Сѓ: {esc(e)}",
                reply_markup=get_sync_source_keyboard(has_sheet),
            )
            return
    elif message.text:
        price_database = parse_text_table(message.text)

    if not price_database:
        await message.answer(
            "вќЊ РќРµ РІРґР°Р»РѕСЃСЏ СЂРѕР·РїС–Р·РЅР°С‚Рё С€С‚СЂРёС…РєРѕРґРё С‚Р° С†С–РЅРё. РџРµСЂРµРІС–СЂС‚Рµ С‚Р°Р±Р»РёС†СЋ Р№ СЃРїСЂРѕР±СѓР№С‚Рµ С‰Рµ СЂР°Р·.",
            reply_markup=get_sync_source_keyboard(has_sheet),
        )
        return

    await _prepare_sync_confirmation(message, state, uid, price_database)


@dp.message(AdminStates.waiting_for_sync_confirm, F.text == BTN_SYNC_CONFIRM)
async def confirm_sync(message: Message, state: FSMContext):
    uid_int = message.from_user.id
    data = await state.get_data()
    price_database = data.get("prices") or {}
    await state.clear()

    if not price_database:
        await message.answer("вќЊ Р”Р°РЅС– С‚Р°Р±Р»РёС†С– РІС‚СЂР°С‡РµРЅРѕ. РџРѕС‡РЅС–С‚СЊ СЃРїРѕС‡Р°С‚РєСѓ.", reply_markup=get_main_keyboard())
        return

    await message.answer("рџ”„ РћРЅРѕРІР»СЋСЋ С†С–РЅРё С‚Р° СЃРёРЅС…СЂРѕРЅС–Р·СѓСЋ Р±Р°Р·Сѓ Р· 1РЎ...")

    flat_posts = db.get_posts(uid_int)
    new_user_db = {}
    removed = 0
    sent, failed = 0, 0

    for code, post in flat_posts.items():
        if code in price_database:
            new_user_db[code] = post
            caption = update_price_and_clean_caption(post["caption"], price_database[code])
            msg_id = await send_post(uid_int, post["photo"], caption)
            if msg_id is not None:
                sent += 1
            else:
                failed += 1
            await asyncio.sleep(0.3)
        else:
            removed += 1

    not_found = [c for c in price_database if c not in flat_posts]

    db.replace_posts(uid_int, new_user_db)

    report = (
        f"вњ… Р“РѕС‚РѕРІРѕ!\n"
        f"вЂў РќР°РґС–СЃР»Р°РЅРѕ РѕРЅРѕРІР»РµРЅРёС… РїРѕСЃС‚С–РІ: <b>{sent}</b>\n"
        f"вЂў Р’РёРґР°Р»РµРЅРѕ Р· Р±Р°Р·Рё (РїСЂРѕРґР°РЅРѕ / РЅРµРјР°С” РІ 1РЎ): <b>{removed} С€С‚.</b>\n"
        f"вЂў РЈ РІР°С€С–Р№ Р±Р°Р·С– С‚РµРїРµСЂ Р°РєС‚СѓР°Р»СЊРЅРёС… С‚РѕРІР°СЂС–РІ: <b>{len(new_user_db)} С€С‚.</b>"
    )
    if failed:
        report += f"\nвЂў вљ пёЏ РќРµ РІРґР°Р»РѕСЃСЏ РЅР°РґС–СЃР»Р°С‚Рё: <b>{failed}</b> (РґРµС‚Р°Р»С– РІ Р»РѕРіР°С…)"
    if not_found:
        preview = ", ".join(not_found[:20])
        extra = f" (С– С‰Рµ {len(not_found) - 20} С€С‚.)" if len(not_found) > 20 else ""
        report += (
            f"\n\nвљ пёЏ <b>РЈ С‚Р°Р±Р»РёС†С– 1РЎ С” С‚РѕРІР°СЂРё, СЏРєРёС… РЅРµРјР°С” Сѓ РІР°С€С–Р№ Р±Р°Р·С– ({len(not_found)} С€С‚.):</b>\n"
            f"<code>{preview}{extra}</code>"
        )
    await message.answer(report, reply_markup=get_main_keyboard())


@dp.message(AdminStates.waiting_for_sync_confirm)
async def sync_confirm_reminder(message: Message):
    await message.answer(
        "РќР°С‚РёСЃРЅС–С‚СЊ В«вњ… РўР°Рє, РѕРЅРѕРІРёС‚Рё Р±Р°Р·СѓВ» Р°Р±Рѕ РїРѕРІРµСЂРЅС–С‚СЊСЃСЏ РІ РіРѕР»РѕРІРЅРµ РјРµРЅСЋ.",
        reply_markup=get_confirm_keyboard(BTN_SYNC_CONFIRM),
    )


@dp.message(AdminStates.waiting_for_custom_promo, F.text)
async def save_custom_promo(message: Message, state: FSMContext):
    s = get_user_settings(message.from_user.id)
    db.set_settings(message.from_user.id, message.text.strip(), s["discount"])
    await state.clear()
    await message.answer("вњ… РўРµРєСЃС‚ Р°РєС†С–С— Р·РјС–РЅРµРЅРѕ РґР»СЏ РІР°С€РѕРіРѕ Р°РєРєР°СѓРЅС‚Р°!", reply_markup=get_main_keyboard())


@dp.message(AdminStates.waiting_for_custom_discount, F.text)
async def save_custom_discount(message: Message, state: FSMContext):
    try:
        val = float(message.text.strip().replace("%", "").replace(",", "."))
    except ValueError:
        await message.answer("вќЊ Р’РІРµРґС–С‚СЊ С‡РёСЃР»Рѕ:", reply_markup=get_cancel_keyboard())
        return
    if not (0 < val < 100):
        await message.answer("вќЊ Р’С–РґСЃРѕС‚РѕРє РјР°С” Р±СѓС‚Рё Р±С–Р»СЊС€РёРј Р·Р° 0 С– РјРµРЅС€РёРј Р·Р° 100:", reply_markup=get_cancel_keyboard())
        return
    s = get_user_settings(message.from_user.id)
    db.set_settings(message.from_user.id, s["promo"], val)
    await state.clear()
    await message.answer(f"вњ… Р—РЅРёР¶РєСѓ Р·РјС–РЅРµРЅРѕ РЅР°: {val:g}% РґР»СЏ РІР°С€РѕРіРѕ Р°РєРєР°СѓРЅС‚Р°!", reply_markup=get_main_keyboard())


async def main():
    logging.basicConfig(level=logging.INFO)
    if os.environ.get("PORT"):
        threading.Thread(target=run_dummy_web_server, daemon=True).start()
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Р‘РѕС‚ Р·Р°РїСѓС‰РµРЅРѕ Р· PostgreSQL...")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
