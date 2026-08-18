"""Telegram-бот: правка фото через Nano Banana (Gemini).

У каждого пользователя: свой ключ Gemini, свои организации, у организации —
пачка референсов (автоматически прикладываются к каждому фото) и промпты-пресеты
(переключаются кнопками, можно добавить свой). Подпись к фото = доп. инструкция.
Текст после результата = итеративная доправка последнего результата.
"""
import asyncio
import logging
import os
import re
import sys
from pathlib import Path

if sys.platform == "win32":
    # aiodns (DNS-резолвер aiohttp) работает только на SelectorEventLoop
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from dotenv import load_dotenv
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, TelegramObject)

import db
from gemini_client import DEFAULT_MODEL, KNOWN_MODELS, edit_photo, validate_key

BASE = Path(__file__).resolve().parent
USERS = BASE / "storage" / "users"
LAST = BASE / "storage" / "last"

DEFAULT_PROMPT_NAME = "Стандарт"
DEFAULT_PROMPT_TEXT = "Отредактируй целевое фото в стиле референсных изображений."

SEM = asyncio.Semaphore(3)  # не больше 3 параллельных запросов к Gemini (Tier 1 = 10 img/min)
RETRIES = 5

IMG_DOC = F.document & F.document.mime_type.startswith("image/")

dp = Dispatcher(storage=MemoryStorage())
ALLOWED: set[int] = set()
GLOBAL_KEY: str = ""  # GEMINI_API_KEY из .env — общий ключ-фолбэк, если он задан


class St(StatesGroup):
    wait_org_name = State()
    wait_prompt_name = State()
    wait_prompt_text = State()
    wait_refs = State()
    wait_model = State()
    wait_api_key = State()


class AccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: TelegramObject, data: dict):
        if ALLOWED:
            user = getattr(event, "from_user", None)
            if user is None or user.id not in ALLOWED:
                return None
        return await handler(event, data)


def _safe_name(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", text.strip())[:60]


# ---------- пользователь: организации, ключ ----------

def user_orgs_root(uid: int) -> Path:
    d = USERS / str(uid) / "orgs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def org_list(uid: int) -> list[str]:
    return sorted(p.name for p in user_orgs_root(uid).iterdir() if p.is_dir())


def org_dir(uid: int, org: str) -> Path:
    return user_orgs_root(uid) / org


def current_org(uid: int) -> str | None:
    org = db.get_org(uid)
    if org and org_dir(uid, org).is_dir():
        return org
    return None


def api_key_for(uid: int) -> str | None:
    return db.get_key(uid) or (GLOBAL_KEY or None)


def org_model(d: Path) -> str:
    f = d / "model.txt"
    return f.read_text(encoding="utf-8").strip() if f.exists() else DEFAULT_MODEL


def refs_count(d: Path) -> int:
    r = d / "refs"
    return len(list(r.glob("*"))) if r.exists() else 0


# ---------- промпты-пресеты ----------

def prompt_names(d: Path) -> list[str]:
    p = d / "prompts"
    return sorted(f.stem for f in p.glob("*.txt")) if p.exists() else []


def active_prompt(d: Path) -> tuple[str, str]:
    """(имя активного пресета, его текст). Если пресетов нет — дефолт."""
    names = prompt_names(d)
    if not names:
        return DEFAULT_PROMPT_NAME, DEFAULT_PROMPT_TEXT
    marker = d / "active.txt"
    name = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
    if name not in names:
        name = names[0]
    return name, (d / "prompts" / f"{name}.txt").read_text(encoding="utf-8").strip()


def set_active_prompt(d: Path, name: str) -> None:
    (d / "active.txt").write_text(name, encoding="utf-8")


def save_prompt(d: Path, name: str, text: str) -> None:
    (d / "prompts").mkdir(parents=True, exist_ok=True)
    (d / "prompts" / f"{name}.txt").write_text(text.strip(), encoding="utf-8")
    set_active_prompt(d, name)


# ---------- клавиатуры ----------

def org_kb(uid: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"🏢 {o}", callback_data=f"org:{i}")]
            for i, o in enumerate(org_list(uid))]
    rows.append([InlineKeyboardButton(text="➕ Новая организация", callback_data="neworg")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Промпты", callback_data="prompts"),
         InlineKeyboardButton(text="🖼 Референсы", callback_data="editrefs")],
        [InlineKeyboardButton(text="🔑 Мой ключ Gemini", callback_data="apikey"),
         InlineKeyboardButton(text="🤖 Модель", callback_data="model")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="stats"),
         InlineKeyboardButton(text="🔄 Сменить организацию", callback_data="switch")],
    ])


def key_kb(has_own_key: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="✏️ Ввести ключ", callback_data="keyset")]]
    if has_own_key:
        rows.append([InlineKeyboardButton(text="🗑 Удалить мой ключ", callback_data="keydel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def prompts_kb(d: Path) -> InlineKeyboardMarkup:
    act, _ = active_prompt(d)
    rows = [[InlineKeyboardButton(text=("✅ " if n == act else "") + n,
                                  callback_data=f"pset:{i}")]
            for i, n in enumerate(prompt_names(d))]
    rows.append([InlineKeyboardButton(text="➕ Добавить свой", callback_data="padd"),
                 InlineKeyboardButton(text="✏️ Править активный", callback_data="pedit")])
    if prompt_names(d):
        rows.append([InlineKeyboardButton(text="🗑 Удалить пресет", callback_data="pdelmenu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_org_card(m: Message, uid: int, org: str) -> None:
    d = org_dir(uid, org)
    pname, ptext = active_prompt(d)
    preview = (ptext[:150] + "…") if len(ptext) > 150 else ptext
    await m.answer(
        f"<b>{org}</b>\n"
        f"Референсов: {refs_count(d)} (прикладываются к каждому фото автоматически)\n"
        f"Модель: <code>{org_model(d)}</code>\n"
        f"Промпт [{pname}]: <i>{preview}</i>\n\n"
        f"Кидай фото — обработаю. Подпись к фото = доп. инструкция.\n"
        f"После результата напиши текстом, что поправить — доработаю его же.",
        parse_mode="HTML", reply_markup=main_kb())


async def show_prompts_menu(m: Message, uid: int, org: str) -> None:
    d = org_dir(uid, org)
    pname, ptext = active_prompt(d)
    preview = (ptext[:300] + "…") if len(ptext) > 300 else ptext
    await m.answer(
        f"📝 Промпты <b>{org}</b>\nАктивный: <b>{pname}</b>\n<i>{preview}</i>\n\n"
        f"Нажми пресет, чтобы сделать его активным:",
        parse_mode="HTML", reply_markup=prompts_kb(d))


# ---------- старт ----------

async def entry(m: Message, uid: int) -> None:
    """Куда вести пользователя: ключ → организация → карточка."""
    if not api_key_for(uid):
        await m.answer(
            "Привет! Я редактирую фото через Nano Banana (Gemini): запоминаю твои "
            "референсы и промпты и прикладываю их к каждому фото автоматически.\n\n"
            "Для работы нужен твой ключ Gemini API (платишь за генерации со своего "
            "ключа):\n1. Открой aistudio.google.com/apikey\n2. Create API key\n"
            "3. Нажми кнопку и пришли ключ — я его запомню.",
            reply_markup=key_kb(False))
        return
    org = current_org(uid)
    if org:
        await show_org_card(m, uid, org)
    else:
        await m.answer("Выбери организацию:", reply_markup=org_kb(uid))


@dp.message(Command("start"))
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await entry(m, m.from_user.id)


@dp.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(
        "Как пользоваться:\n"
        "1. /start → добавь свой ключ Gemini (кнопка 🔑).\n"
        "2. Создай организацию, задай промпт и загрузи референсы — бот их запомнит "
        "и будет прикладывать к каждому фото сам.\n"
        "3. Кидай фото — получишь обработанный результат. Подпись к фото = "
        "дополнительная инструкция.\n"
        "4. Не понравилось — напиши текстом, что поправить: доработаю последний "
        "результат.\n"
        "5. 📝 Промпты — пресеты кнопками, можно добавить свои.\n\n"
        "/cancel — сбросить текущий режим ввода."
    )


@dp.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    await entry(m, m.from_user.id)


# ---------- организации ----------

@dp.callback_query(F.data == "switch")
async def cb_switch(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.answer("Выбери организацию:", reply_markup=org_kb(c.from_user.id))
    await c.answer()


@dp.callback_query(F.data.startswith("org:"))
async def cb_pick_org(c: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = c.from_user.id
    orgs = org_list(uid)
    try:
        org = orgs[int(c.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        await c.message.answer("Список изменился, выбери заново:", reply_markup=org_kb(uid))
        await c.answer()
        return
    db.set_org(uid, org)
    await show_org_card(c.message, uid, org)
    await c.answer()


@dp.callback_query(F.data == "neworg")
async def cb_neworg(c: CallbackQuery, state: FSMContext):
    await state.set_state(St.wait_org_name)
    await c.message.answer("Название новой организации (одним сообщением):")
    await c.answer()


@dp.message(St.wait_org_name, F.text)
async def new_org_name(m: Message, state: FSMContext):
    uid = m.from_user.id
    name = _safe_name(m.text)
    if not name:
        await m.answer("Пустое название. Попробуй ещё раз:")
        return
    if org_dir(uid, name).exists():
        await m.answer("Такая организация уже есть. Другое название:")
        return
    d = org_dir(uid, name)
    (d / "refs").mkdir(parents=True, exist_ok=True)
    save_prompt(d, DEFAULT_PROMPT_NAME, DEFAULT_PROMPT_TEXT)
    db.set_org(uid, name)
    await state.set_state(St.wait_prompt_text)
    await state.update_data(pname=DEFAULT_PROMPT_NAME)
    await m.answer(
        f"✅ Создал <b>{name}</b>.\n\nТеперь пришли системный промпт одним сообщением "
        f"(что всегда делать с фото этой организации), или /skip — оставить стандартный.",
        parse_mode="HTML")


# ---------- ключ API ----------

@dp.callback_query(F.data == "apikey")
async def cb_apikey(c: CallbackQuery):
    uid = c.from_user.id
    own = db.get_key(uid)
    if own:
        status = f"Твой ключ: <code>…{own[-4:]}</code>"
    elif GLOBAL_KEY:
        status = "Свой ключ не задан — используется общий ключ бота."
    else:
        status = "Ключ не задан — без него обработка не работает."
    await c.message.answer(
        f"🔑 {status}\n\nКлюч берётся на aistudio.google.com/apikey "
        f"(для картинок нужен включённый биллинг Google Cloud).",
        parse_mode="HTML", reply_markup=key_kb(bool(own)))
    await c.answer()


@dp.callback_query(F.data == "keyset")
async def cb_keyset(c: CallbackQuery, state: FSMContext):
    await state.set_state(St.wait_api_key)
    await c.message.answer("Пришли ключ Gemini API одним сообщением (начинается на AIza…). "
                           "Сообщение с ключом я сразу удалю из чата.")
    await c.answer()


@dp.callback_query(F.data == "keydel")
async def cb_keydel(c: CallbackQuery):
    db.set_key(c.from_user.id, None)
    await c.message.answer("🗑 Твой ключ удалён." +
                           (" Работаю на общем ключе бота." if GLOBAL_KEY else
                            " Без ключа обработка не работает — добавь новый (🔑)."))
    await c.answer()


@dp.message(St.wait_api_key, F.text)
async def key_save(m: Message, state: FSMContext):
    uid = m.from_user.id
    key = m.text.strip()
    try:
        await m.delete()  # не оставляем ключ в переписке
    except Exception:
        pass
    status = await m.answer("⏳ Проверяю ключ…")
    err = await asyncio.to_thread(validate_key, key)
    if err:
        await status.edit_text(f"❌ Ключ не сработал: {err[:200]}\n\n"
                               f"Пришли другой ключ или /cancel.")
        return
    db.set_key(uid, key)
    await state.clear()
    await status.edit_text(f"✅ Ключ …{key[-4:]} проверен и сохранён.")
    await entry(m, uid)


# ---------- промпты ----------

@dp.callback_query(F.data == "prompts")
async def cb_prompts(c: CallbackQuery):
    uid = c.from_user.id
    org = current_org(uid)
    if not org:
        await c.message.answer("Сначала выбери организацию:", reply_markup=org_kb(uid))
        await c.answer()
        return
    await show_prompts_menu(c.message, uid, org)
    await c.answer()


@dp.callback_query(F.data.startswith("pset:"))
async def cb_pset(c: CallbackQuery):
    uid = c.from_user.id
    org = current_org(uid)
    d = org_dir(uid, org)
    names = prompt_names(d)
    try:
        name = names[int(c.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        await c.answer("Список изменился, открой промпты заново", show_alert=True)
        return
    set_active_prompt(d, name)
    await c.answer(f"Активный промпт: {name}")
    await show_prompts_menu(c.message, uid, org)


@dp.callback_query(F.data == "padd")
async def cb_padd(c: CallbackQuery, state: FSMContext):
    await state.set_state(St.wait_prompt_name)
    await c.message.answer("Название нового пресета (например «Под каталог»):")
    await c.answer()


@dp.message(St.wait_prompt_name, F.text)
async def prompt_name_input(m: Message, state: FSMContext):
    name = _safe_name(m.text)
    if not name:
        await m.answer("Пустое название. Попробуй ещё раз:")
        return
    await state.update_data(pname=name)
    await state.set_state(St.wait_prompt_text)
    await m.answer(f"Текст промпта для «{name}» (одним сообщением):")


@dp.callback_query(F.data == "pedit")
async def cb_pedit(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    org = current_org(uid)
    pname, ptext = active_prompt(org_dir(uid, org))
    await state.update_data(pname=pname)
    await state.set_state(St.wait_prompt_text)
    await c.message.answer(f"Текущий текст «{pname}»:\n<i>{ptext}</i>\n\n"
                           f"Пришли новый текст (или /cancel):", parse_mode="HTML")
    await c.answer()


@dp.message(St.wait_prompt_text, Command("skip"))
async def prompt_text_skip(m: Message, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    org = current_org(uid)
    if org:
        await show_org_card(m, uid, org)


@dp.message(St.wait_prompt_text, F.text)
async def prompt_text_save(m: Message, state: FSMContext):
    uid = m.from_user.id
    org = current_org(uid)
    if not org:
        await state.clear()
        await m.answer("Организация не выбрана. /start")
        return
    data = await state.get_data()
    name = data.get("pname") or DEFAULT_PROMPT_NAME
    save_prompt(org_dir(uid, org), name, m.text)
    await state.clear()
    await m.answer(f"✅ Промпт «{name}» сохранён и сделан активным.")
    await show_org_card(m, uid, org)


@dp.callback_query(F.data == "pdelmenu")
async def cb_pdelmenu(c: CallbackQuery):
    uid = c.from_user.id
    org = current_org(uid)
    names = prompt_names(org_dir(uid, org))
    rows = [[InlineKeyboardButton(text=f"🗑 {n}", callback_data=f"pdel:{i}")]
            for i, n in enumerate(names)]
    await c.message.answer("Какой пресет удалить?",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@dp.callback_query(F.data.startswith("pdel:"))
async def cb_pdel(c: CallbackQuery):
    uid = c.from_user.id
    org = current_org(uid)
    d = org_dir(uid, org)
    names = prompt_names(d)
    try:
        name = names[int(c.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        await c.answer("Список изменился", show_alert=True)
        return
    (d / "prompts" / f"{name}.txt").unlink(missing_ok=True)
    await c.answer(f"Удалил «{name}»")
    await show_prompts_menu(c.message, uid, org)


# ---------- референсы ----------

@dp.callback_query(F.data == "editrefs")
async def cb_editrefs(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    org = current_org(uid)
    if not org:
        await c.message.answer("Сначала выбери организацию:", reply_markup=org_kb(uid))
        await c.answer()
        return
    await state.set_state(St.wait_refs)
    await c.message.answer(
        f"Референсов сейчас: {refs_count(org_dir(uid, org))}.\n"
        f"Кидай картинки (можно альбомом, можно файлами без сжатия) — я их запомню "
        f"и буду прикладывать к каждому твоему фото автоматически.\n"
        f"/clear — стереть все старые, /done — закончить.\n\n"
        f"Совет: держи 3–5 референсов — каждый уходит в Gemini с каждым запросом.")
    await c.answer()


@dp.message(St.wait_refs, Command("clear"))
async def refs_clear(m: Message, state: FSMContext):
    uid = m.from_user.id
    org = current_org(uid)
    for p in (org_dir(uid, org) / "refs").glob("*"):
        p.unlink()
    await m.answer("🗑 Референсы очищены. Кидай новые, /done — закончить.")


@dp.message(St.wait_refs, Command("done"))
async def refs_done(m: Message, state: FSMContext):
    uid = m.from_user.id
    org = current_org(uid)
    await state.clear()
    await m.answer(f"✅ Референсов в базе: {refs_count(org_dir(uid, org))}")
    await show_org_card(m, uid, org)


@dp.message(St.wait_refs, F.photo)
@dp.message(St.wait_refs, IMG_DOC)
async def refs_add(m: Message, state: FSMContext):
    uid = m.from_user.id
    org = current_org(uid)
    if m.photo:
        file_id, funiq = m.photo[-1].file_id, m.photo[-1].file_unique_id
        ext = ".jpg"
    else:
        file_id, funiq = m.document.file_id, m.document.file_unique_id
        ext = Path(m.document.file_name or "x.png").suffix.lower() or ".png"
        if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
            ext = ".png"
    buf = await m.bot.download(file_id)
    d = org_dir(uid, org) / "refs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{funiq}{ext}").write_bytes(buf.read())
    await m.answer(f"+1 (всего {refs_count(org_dir(uid, org))})")


# ---------- модель ----------

@dp.callback_query(F.data == "model")
async def cb_model(c: CallbackQuery):
    uid = c.from_user.id
    org = current_org(uid)
    if not org:
        await c.message.answer("Сначала выбери организацию:", reply_markup=org_kb(uid))
        await c.answer()
        return
    cur = org_model(org_dir(uid, org))
    rows = [[InlineKeyboardButton(text=("✅ " if mdl == cur else "") + mdl,
                                  callback_data=f"setmodel:{i}")]
            for i, mdl in enumerate(KNOWN_MODELS)]
    rows.append([InlineKeyboardButton(text="✍️ Ввести имя модели вручную",
                                      callback_data="custommodel")])
    await c.message.answer("Модель для этой организации:",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@dp.callback_query(F.data.startswith("setmodel:"))
async def cb_setmodel(c: CallbackQuery):
    uid = c.from_user.id
    org = current_org(uid)
    try:
        mdl = KNOWN_MODELS[int(c.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        await c.answer("Не понял модель", show_alert=True)
        return
    (org_dir(uid, org) / "model.txt").write_text(mdl, encoding="utf-8")
    await c.answer(f"Модель: {mdl}")
    await show_org_card(c.message, uid, org)


@dp.callback_query(F.data == "custommodel")
async def cb_custommodel(c: CallbackQuery, state: FSMContext):
    await state.set_state(St.wait_model)
    await c.message.answer("Пришли точное имя модели (например gemini-2.5-flash-image):")
    await c.answer()


@dp.message(St.wait_model, F.text)
async def model_save(m: Message, state: FSMContext):
    uid = m.from_user.id
    org = current_org(uid)
    mdl = m.text.strip()
    (org_dir(uid, org) / "model.txt").write_text(mdl, encoding="utf-8")
    await state.clear()
    await m.answer(f"✅ Модель: <code>{mdl}</code>\n"
                   f"Если Gemini её не знает — увидишь ошибку на первом же фото.",
                   parse_mode="HTML")
    await show_org_card(m, uid, org)


# ---------- статистика ----------

@dp.callback_query(F.data == "stats")
async def cb_stats(c: CallbackQuery):
    uid = c.from_user.id
    org = current_org(uid)
    lines = []
    if org:
        ok_o, total_o, cost_o = db.stats(uid, org)
        lines.append(f"<b>{org}</b>: {ok_o} удачных из {total_o}, ≈ ${cost_o:.2f}")
    ok_a, total_a, cost_a = db.stats(uid)
    lines.append(f"Всего у тебя: {ok_a} из {total_a}, ≈ ${cost_a:.2f}")
    await c.message.answer("📊 " + "\n".join(lines), parse_mode="HTML")
    await c.answer()


# ---------- обработка фото ----------

async def call_gemini(d: Path, photo: bytes, system_prompt: str, text: str,
                      model: str, api_key: str) -> tuple[bytes | None, dict]:
    for attempt in range(RETRIES):
        try:
            async with SEM:
                return await asyncio.to_thread(
                    edit_photo, d, photo, system_prompt, text, model, api_key)
        except Exception as e:
            s = str(e)
            retryable = any(k in s for k in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE"))
            if retryable and attempt < RETRIES - 1:
                await asyncio.sleep(2 ** (attempt + 1))
                continue
            raise


async def process_image(m: Message, uid: int, org: str, photo: bytes, text: str):
    api_key = api_key_for(uid)
    if not api_key:
        await m.answer("🔑 Сначала добавь свой ключ Gemini:", reply_markup=key_kb(False))
        return
    d = org_dir(uid, org)
    model = org_model(d)
    _, system_prompt = active_prompt(d)
    status = await m.answer("⏳ Обрабатываю…")
    try:
        out, usage = await call_gemini(d, photo, system_prompt, text, model, api_key)
    except Exception as e:
        db.log_usage(uid, org, model, 0, 0, 0.0, False)
        await status.edit_text(f"❌ Не получилось: {type(e).__name__}: {str(e)[:300]}\n"
                               f"Попробуй ещё раз, смени модель (🤖) или проверь ключ (🔑).")
        return
    db.log_usage(uid, org, model, usage["in_tokens"], usage["out_tokens"],
                 usage["cost"], bool(out))
    if not out:
        await status.edit_text("❌ Модель не вернула изображение (сработал фильтр или "
                               "промпт непонятен). Переформулируй задачу.")
        return
    LAST.mkdir(parents=True, exist_ok=True)
    (LAST / f"{uid}.png").write_bytes(out)
    (LAST / f"{uid}.org").write_text(org, encoding="utf-8")
    await status.delete()
    await m.answer_photo(
        BufferedInputFile(out, "result.png"),
        caption=(f"✅ {org} · {model} · ≈${usage['cost']:.3f}\n"
                 f"Напиши текстом, что поправить — доработаю этот результат."))


@dp.message(StateFilter(None), F.photo)
@dp.message(StateFilter(None), IMG_DOC)
async def on_photo(m: Message):
    uid = m.from_user.id
    if not api_key_for(uid):
        await m.answer("🔑 Сначала добавь свой ключ Gemini:", reply_markup=key_kb(False))
        return
    org = current_org(uid)
    if not org:
        await m.answer("Сначала выбери организацию:", reply_markup=org_kb(uid))
        return
    file_id = m.photo[-1].file_id if m.photo else m.document.file_id
    buf = await m.bot.download(file_id)
    await process_image(m, uid, org, buf.read(), (m.caption or "").strip())


# ---------- итеративная доправка текстом ----------

@dp.message(StateFilter(None), F.text)
async def on_text(m: Message):
    if m.text.startswith("/"):
        await m.answer("Не знаю такую команду. /help")
        return
    uid = m.from_user.id
    last_img = LAST / f"{uid}.png"
    last_org = LAST / f"{uid}.org"
    if not (last_img.exists() and last_org.exists()):
        await m.answer("Кидай фото — обработаю. Текстом можно доправлять последний "
                       "результат, но его пока нет. /help")
        return
    org = last_org.read_text(encoding="utf-8").strip()
    if not org_dir(uid, org).is_dir():
        await m.answer("Организация последнего результата удалена. Кидай новое фото.")
        return
    await process_image(m, uid, org, last_img.read_bytes(), m.text.strip())


# ---------- запуск ----------

async def main():
    global GLOBAL_KEY
    logging.basicConfig(level=logging.INFO)
    load_dotenv(BASE / ".env")
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Заполни BOT_TOKEN в файле .env (образец — .env.example)")
    GLOBAL_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
    for uid in (os.environ.get("ALLOWED_USERS") or "").split(","):
        if uid.strip().isdigit():
            ALLOWED.add(int(uid.strip()))
    db.init()
    USERS.mkdir(parents=True, exist_ok=True)
    dp.message.middleware(AccessMiddleware())
    dp.callback_query.middleware(AccessMiddleware())
    bot = Bot(token)
    print("Бот запущен. Ctrl+C — остановить.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
