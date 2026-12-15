import asyncio
import logging
import os
import re
from html import escape

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import BotCommand, CallbackQuery, ErrorEvent, Message

import config
import db
import keyboards
from catalog import Catalog, fetch_xlsx_bytes
from pricing import fmt_price, price_for

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

catalog = Catalog()
bot: Bot
dp = Dispatcher()

ui_msg: dict[int, int] = {}  # chat_id -> id единственного сообщения бота в чате

BOT_COMMANDS = [
    BotCommand(command="start", description="Запустить бота"),
    BotCommand(command="menu", description="Главное меню"),
    BotCommand(command="profile", description="Мой профиль"),
    BotCommand(command="wholesale", description="Стать оптовиком"),
    BotCommand(command="admin", description="Админ-панель"),
]


async def delete_message(chat_id: int, message_id: int):
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass


async def render(chat_id: int, text: str, markup=None, parse_mode=None):
    """Показывает содержимое в единственном сообщении чата (правит его, либо создаёт)."""
    mid = ui_msg.get(chat_id)
    if mid is not None:
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=mid, reply_markup=markup, parse_mode=parse_mode)
            return
        except Exception:
            pass
        await delete_message(chat_id, mid)
    msg = await bot.send_message(chat_id, text, reply_markup=markup, parse_mode=parse_mode)
    ui_msg[chat_id] = msg.message_id


async def render_call(call: CallbackQuery, text: str, markup=None, parse_mode=None):
    """Редактирует сообщение, на котором нажата кнопка (оно же — единственное сообщение чата)."""
    try:
        await call.message.edit_text(text, reply_markup=markup, parse_mode=parse_mode)
    except Exception:
        mid = ui_msg.get(call.message.chat.id)
        if mid:
            await delete_message(call.message.chat.id, mid)
        msg = await bot.send_message(call.message.chat.id, text, reply_markup=markup, parse_mode=parse_mode)
        ui_msg[call.message.chat.id] = msg.message_id
        return
    ui_msg[call.message.chat.id] = call.message.message_id


async def show_main_menu(chat_id: int, text: str = "Главное меню:"):
    await render(chat_id, text, keyboards.main_menu(catalog, config.is_admin(chat_id)).as_markup())


def wholesaler_file_entries() -> list[tuple[int, str]]:
    """Пары (ID, подпись) из wholesalers.txt — подпись берётся из комментария над ID."""
    entries: list[tuple[int, str]] = []
    name = ""
    try:
        with open(config.WHOLESALERS_FILE, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("#"):
                    name = line.lstrip("#").strip()
                    continue
                try:
                    entries.append((int(line), name))
                except ValueError:
                    pass
                name = ""
    except OSError:
        return []
    return entries


def admin_panel_data():
    requests = db.pending_requests()
    file_entries = wholesaler_file_entries()
    in_base = len(db.wholesalers())
    header = (
        "⚙️ Админ-панель\n\n"
        f"👥 Оптовики: в файле {len(file_entries)}, в базе {in_base}"
    )
    storage_names = {
        "google": "Google Таблица",
        "postgresql": "PostgreSQL",
        "sqlite": "SQLite (локальный файл)",
    }
    if db.DB_ERROR:
        header += (
            f"\n❌ Хранилище недоступно: {db.DB_ERROR}\n"
            "Работаю на SQLite — роли сбрасываются при рестарте."
        )
    elif db.STORAGE == "sqlite":
        header += (
            "\n⚠️ База SQLite: после деплоя/рестарта роли сбрасываются. "
            "Подключите Google Таблицу (GOOGLE_SHEETS_ID) или PostgreSQL."
        )
    else:
        header += f"\n🗄 Хранилище: {storage_names.get(db.STORAGE, db.STORAGE)}"
    if not requests:
        return header + "\n\nНет заявок на оптовый доступ.", keyboards.admin_menu().as_markup()
    return header + "\n\nЗаявки на оптовый доступ:", keyboards.admin_panel(requests).as_markup()


_wh_ids_cache: tuple[float, set[int]] | None = None


def wholesaler_ids_from_file() -> set[int]:
    """ID оптовиков из wholesalers.txt (с кэшем по времени изменения файла)."""
    global _wh_ids_cache
    try:
        mtime = config.WHOLESALERS_FILE.stat().st_mtime
    except OSError:
        return set()
    if _wh_ids_cache is None or _wh_ids_cache[0] != mtime:
        _wh_ids_cache = (mtime, db.read_wholesaler_ids(str(config.WHOLESALERS_FILE)))
    return _wh_ids_cache[1]


async def ensure_user(message: Message) -> dict:
    user_id = message.from_user.id
    user = db.upsert_user(
        user_id,
        message.from_user.username or "",
        message.from_user.full_name or "",
    )
    # Оптовик из wholesalers.txt получает роль сразу при первом же действии в боте,
    # не дожидаясь фоновой проверки файла.
    if user.get("role") != "wholesaler" and user_id in wholesaler_ids_from_file():
        db.set_role(user_id, "wholesaler")
        user = db.get_user(user_id) or user
        logger.info("Оптовый доступ выдан сразу по файлу: %s", user_id)
        await safe_send(user_id, "✅ Оптовый доступ активирован: цены показываются по прайсу.")
    return user


async def safe_send(chat_id, text, reply_markup=None):
    try:
        await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except Exception as e:
        logger.warning("send to %s failed: %s", chat_id, e)


async def refresh_catalog():
    try:
        data = fetch_xlsx_bytes()
        catalog.rebuild(data)
        logger.info("Каталог обновлён: %d корневых категорий, %d товаров", len(catalog.roots), len(catalog.all_products))
    except Exception as e:
        logger.error("Не удалось обновить каталог: %s", e)


async def catalog_updater():
    while True:
        await asyncio.sleep(config.UPDATE_INTERVAL_SECONDS)
        await refresh_catalog()


async def wholesalers_file_checker():
    while True:
        try:
            granted = db.sync_wholesalers_from_file(str(config.WHOLESALERS_FILE))
            for uid in granted:
                await safe_send(
                    uid,
                    "✅ Ваш оптовый доступ подтверждён.\nТеперь цены отображаются по прайсу.",
                )
                logger.info("Оптовый доступ выдан по файлу: %s", uid)
        except Exception as e:
            logger.error("Ошибка проверки файла оптовиков: %s", e)
        await asyncio.sleep(config.WHOLESALERS_CHECK_SECONDS)


# ---------------- Команды ----------------

@dp.message(Command("start"))
async def cmd_start(message: Message):
    user = await ensure_user(message)
    role_name = "оптовик" if user.get("role") == "wholesaler" else "покупатель"
    await delete_message(message.chat.id, message.message_id)
    await show_main_menu(
        message.chat.id,
        f"🛒 Каталог товаров\n\n"
        f"Добро пожаловать, {message.from_user.first_name}! Ваш статус: {role_name}.\n"
        "Выберите категорию или воспользуйтесь поиском.",
    )


@dp.message(Command("menu"))
async def cmd_menu(message: Message):
    await ensure_user(message)
    await delete_message(message.chat.id, message.message_id)
    await show_main_menu(message.chat.id)


@dp.message(Command("profile"))
async def cmd_profile(message: Message):
    user = await ensure_user(message)
    role_name = "Оптовый покупатель" if user.get("role") == "wholesaler" else "Розничный покупатель"
    await delete_message(message.chat.id, message.message_id)
    await render(
        message.chat.id,
        f"👤 Ваш профиль\n\n"
        f"ID: {user['user_id']}\nИмя: {user['full_name'] or '-'}\nСтатус: {role_name}",
        keyboards.profile_menu().as_markup(),
    )


@dp.message(Command("sync"))
async def cmd_sync(message: Message):
    if not config.is_admin(message.from_user.id):
        await delete_message(message.chat.id, message.message_id)
        await render(message.chat.id, "⛔️ Нет доступа.")
        return
    await ensure_user(message)
    await delete_message(message.chat.id, message.message_id)
    await render(message.chat.id, "🔄 Обновляю каталог из Google Sheets…")
    await refresh_catalog()
    try:
        granted = db.sync_wholesalers_from_file(str(config.WHOLESALERS_FILE))
        report = db.wholesaler_file_report(str(config.WHOLESALERS_FILE))
        storage_names = {"google": "Google Таблица", "postgresql": "PostgreSQL"}
        db_line = storage_names.get(db.STORAGE, "SQLite (роли сбрасываются при рестарте)")
        if db.DB_ERROR:
            db_line = f"SQLite, ошибка хранилища: {db.DB_ERROR}"
        tail = (
            f"\n\nℹ️ {report['missing']} ID из файла ещё ни разу не открывали бота — "
            "доступ выдастся автоматически при первом /start."
            if report["missing"]
            else ""
        )
        text = (
            "✅ Готово.\n"
            f"БД: {db_line}\n"
            f"Категорий: {len(catalog.roots)}, товаров: {len(catalog.all_products)}.\n"
            f"Оптовиков в файле: {report['total']}, из них в базе: {report['known']}"
            + (f", выдано сейчас: {len(granted)}" if granted else "")
            + tail
        )
    except Exception as e:
        logger.error("Ошибка /sync: %s", e)
        text = f"⚠️ Каталог обновлён, но проверка оптовиков упала:\n{type(e).__name__}: {e}"
    await render(message.chat.id, text)


@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if not config.is_admin(message.from_user.id):
        await delete_message(message.chat.id, message.message_id)
        await render(message.chat.id, "⛔️ Нет доступа.")
        return
    await ensure_user(message)
    await delete_message(message.chat.id, message.message_id)
    try:
        text, markup = admin_panel_data()
    except Exception as e:
        logger.error("Ошибка админ-панели: %s", e)
        text, markup = f"⚠️ Ошибка базы данных:\n{type(e).__name__}: {e}", keyboards.admin_menu().as_markup()
    await render(message.chat.id, text, markup)


@dp.message(Command("wholesale"))
async def cmd_wholesale(message: Message):
    user = await ensure_user(message)
    await delete_message(message.chat.id, message.message_id)
    if user.get("role") == "wholesaler":
        await render(message.chat.id, "✅ Вы уже оптовик.")
        return
    if user.get("opt_requested"):
        await render(message.chat.id, "⏳ Ваша заявка уже отправлена и ожидает подтверждения.")
        return
    await render(
        message.chat.id,
        "🤝 Хотите получить оптовый доступ?\nОтправьте заявку, администратор её рассмотрит.",
        keyboards.wholesale_menu().as_markup(),
    )


# ---------------- Поиск ----------------

def search_products(query: str, limit: int = 200):
    q = re.sub(r"\s+", " ", query.strip().lower())
    results = []
    for p in catalog.all_products:
        if q in p.name.lower() or q in p.code.lower():
            results.append(p)
            if len(results) >= limit:
                break
    return results


@dp.message(F.text)
async def on_text(message: Message):
    if message.text.startswith("/"):
        return
    user = await ensure_user(message)
    query = message.text.strip()
    if not query:
        return
    await delete_message(message.chat.id, message.message_id)
    results = search_products(query)
    if not results:
        await render(
            message.chat.id,
            f"🔍 По запросу «{query}» ничего не найдено.\nПопробуйте изменить запрос.",
        )
        return
    await show_search_results(message.chat.id, results, query, user)


async def show_search_results(chat_id, results, query, user, page: int = 0):
    markup = keyboards.search_results(results, page, config.SEARCH_PER_PAGE, query, user)
    total = len(results)
    start = page * config.SEARCH_PER_PAGE
    end = min(start + config.SEARCH_PER_PAGE, total)
    text = f"🔍 Результаты по запросу «{query}»\nНайдено: {total}"
    if start < total:
        text += f"\nСтраница {page + 1}/{max(1, (total + config.SEARCH_PER_PAGE - 1) // config.SEARCH_PER_PAGE)}"
    await render(chat_id, text, markup.as_markup())


# ---------------- Навигация по каталогу ----------------

@dp.callback_query(F.data.startswith("cmd:"))
async def cb_menu(call: CallbackQuery):
    cmd = call.data.split(":", 1)[1]
    if cmd == "menu":
        # Редактируем текущее сообщение, а не создаём новое
        await render_call(
            call,
            "Главное меню:",
            keyboards.main_menu(catalog, config.is_admin(call.from_user.id)).as_markup(),
        )
    elif cmd == "admin":
        if not config.is_admin(call.from_user.id):
            await call.answer("⛔️ Нет доступа", show_alert=True)
            return
        text, markup = admin_panel_data()
        await render_call(call, text, markup)
    elif cmd == "search":
        await render_call(call, "🔍 Введите название товара\n(например: 5060, RTX 4060, i5-12400):")
    elif cmd == "profile":
        user = db.get_user(call.from_user.id)
        role_name = "Оптовый покупатель" if user and user["role"] == "wholesaler" else "Розничный покупатель"
        await render_call(
            call,
            f"👤 Ваш профиль\n\n"
            f"ID: {call.from_user.id}\nИмя: {user['full_name'] if user else '-'}\nСтатус: {role_name}",
            keyboards.profile_menu().as_markup(),
        )
    elif cmd == "wholesale":
        user = db.get_user(call.from_user.id)
        if user and user["role"] == "wholesaler":
            await render_call(call, "✅ Вы уже оптовик.")
            return
        if user and user["opt_requested"]:
            await render_call(call, "⏳ Ваша заявка уже отправлена и ожидает подтверждения.")
            return
        await render_call(
            call,
            "🤝 Хотите получить оптовый доступ?\nОтправьте заявку, администратор её рассмотрит.",
            keyboards.wholesale_menu().as_markup(),
        )
    elif cmd == "request_opt":
        db.request_opt(call.from_user.id)
        await render_call(call, "📨 Заявка на оптовый доступ отправлена. Ожидайте подтверждения.")
        if config.ADMIN_IDS:
            uid = call.from_user.id
            kb = keyboards.InlineKeyboardBuilder()
            kb.row(
                keyboards.InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"opt:approve:{uid}"),
                keyboards.InlineKeyboardButton(text="❌ Отклонить", callback_data=f"opt:reject:{uid}"),
            )
            for admin_id in sorted(config.ADMIN_IDS):
                await safe_send(
                    admin_id,
                    f"🆕 Новая заявка на оптовый доступ!\n"
                    f"Пользователь: @{call.from_user.username or '-'}\n"
                    f"Имя: {call.from_user.full_name or '-'}\nID: {call.from_user.id}",
                    kb.as_markup(),
                )
    await call.answer()


@dp.callback_query(F.data.startswith("cat:"))
async def cb_category(call: CallbackQuery):
    key = call.data.split(":", 1)[1]
    cat = catalog.get(key)
    if cat is None:
        await call.answer("Категория не найдена", show_alert=True)
        return
    try:
        if cat.children:
            await render_call(
                call,
                f"📁 {cat.path}\n\nВыберите подкатегорию:",
                keyboards.category_menu(cat).as_markup(),
            )
        elif cat.products:
            await show_products(call, cat)
        else:
            await call.answer("Здесь пока нет товаров", show_alert=True)
            return
        await call.answer()
    except Exception as e:
        logger.exception("Не удалось открыть категорию %s (%s): %s", key, cat.name, e)
        try:
            await call.answer(f"Ошибка при открытии категории: {type(e).__name__}", show_alert=True)
        except Exception:
            pass


def _common_prefix_tokens(names: list[str]) -> list[str]:
    """Общее начало названий товаров (напр. «Видеокарта»), чтобы убрать повтор."""
    tokens = [n.split() for n in names if n.strip()]
    if len(tokens) < 3:
        return []
    common = []
    for parts in zip(*tokens):
        if all(p == parts[0] for p in parts):
            common.append(parts[0])
        else:
            break
    return common[:3]


def _is_article_token(t: str) -> bool:
    """Артикул: есть цифра и (дефис ИЛИ длинный капс-код)."""
    if not any(c.isdigit() for c in t) or not any(c.isalpha() for c in t):
        return False
    if "-" in t:
        return True
    return t.isupper() and len(t) >= 6


def _is_filler_token(t: str) -> bool:
    """Короткое слово-капс внутри артикула (OC, ICE, SFF...)."""
    return not any(c.isdigit() for c in t) and t.isupper() and len(t) <= 5


def _strip_article(name: str) -> str:
    """Убирает артикул в конце названия, если он есть."""
    toks = name.split()
    n = len(toks)
    idx = n
    seen_article = False
    for i in range(n - 1, -1, -1):
        t = toks[i]
        if _is_article_token(t):
            seen_article = True
            idx = i
        elif seen_article and _is_filler_token(t):
            # включаем слово-капс только если слева есть ещё артикул (сэндвич)
            if any(_is_article_token(x) for x in toks[:i]):
                idx = i
            else:
                break
        else:
            break
    if idx == n:
        return name
    return " ".join(toks[:idx])


async def show_products(call: CallbackQuery, cat, page: int = 0):
    user = db.get_user(call.from_user.id)
    total = len(cat.products)

    if not cat.products:
        await call.answer("Здесь пока нет товаров", show_alert=True)
        return

    common = _common_prefix_tokens([p.name for p in cat.products])

    def format_item(p) -> str:
        name = p.name
        toks = name.split()
        if common and len(toks) > len(common):
            name = " ".join(toks[len(common):])
        price = fmt_price(price_for(user, p.price))
        # Максимальная ширина строки с учётом цены, чтобы не переносилось
        max_line = 52
        budget = max_line - len("🔹 ") - len(" — ") - len(price) - len(" ₽")
        # Убираем артикул ТОЛЬКО если без него название укладывается в строку
        stripped = _strip_article(name)
        if len(name) > budget and len(stripped) <= budget:
            name = stripped
        name = escape(name)
        return f"🔹 {name} — <code>{price}\u00A0₽</code>"

    def build(chunk, extra: str | None = None):
        lines = [f"🎮 <b>{escape(cat.name)}</b> · {total}"]
        if extra:
            lines.append(extra)
        lines.append("")
        for p in chunk:
            lines.append(format_item(p))
            lines.append("")
        return "\n".join(lines).rstrip()

    full_text = build(cat.products)

    # Полный список, если влезает в лимит сообщения
    if len(full_text) <= 4000:
        markup = keyboards.products_menu(cat, page=0, per_page=0, user=user)
        await render_call(call, full_text, markup.as_markup(), parse_mode="HTML")
        return

    # Очень большая подгруппа — постранично
    per_page = config.PRICE_PER_PAGE
    pages = max(1, (total + per_page - 1) // per_page)
    start = page * per_page
    chunk = cat.products[start : start + per_page]
    text = build(chunk, f"Страница {page + 1}/{pages}")
    markup = keyboards.products_menu(cat, page, per_page, user)
    await render_call(call, text, markup.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data.startswith("pg:"))
async def cb_page(call: CallbackQuery):
    _, key, page = call.data.split(":")
    cat = catalog.get(key)
    if cat is None:
        await call.answer("Категория не найдена", show_alert=True)
        return
    await show_products(call, cat, int(page))
    await call.answer()


@dp.callback_query(F.data.startswith("info:"))
async def cb_info(call: CallbackQuery):
    await call.answer()


@dp.callback_query(F.data.startswith("prod:"))
async def cb_product(call: CallbackQuery):
    code = call.data.split(":", 1)[1]
    user = db.get_user(call.from_user.id)
    product = None
    for p in catalog.all_products:
        if p.code == code:
            product = p
            break
    if product is None:
        await call.answer("Товар не найден", show_alert=True)
        return
    price = price_for(user, product.price)
    text = f"📦 {product.name}\n\nАртикул: {product.code}\nЦена: {fmt_price(price)} ₽"
    if product.link:
        from urllib.parse import urlencode

        tg_url = "https://t.me/share/url?" + urlencode(
            {"url": product.link, "text": f"{product.name} — {fmt_price(price)} ₽"}
        )
        text += f"\n\n⬇️ [Открыть ссылку]({tg_url})"
    kb = keyboards.InlineKeyboardBuilder()
    cat = catalog.category_for(product.code)
    back_cb = f"cat:{cat.key}" if cat is not None else "cmd:menu"
    kb.row(keyboards.InlineKeyboardButton(text="🏠 Меню", callback_data="cmd:menu"))
    kb.row(keyboards.InlineKeyboardButton(text="← Назад", callback_data=back_cb))
    await render_call(call, text, kb.as_markup())
    await call.answer()


@dp.callback_query(F.data.startswith("spg:"))
async def cb_search_page(call: CallbackQuery):
    parts = call.data.split(":")
    page = int(parts[1])
    query = parts[2]
    user = db.get_user(call.from_user.id)
    results = search_products(query)
    if not results:
        await call.answer("Ничего не найдено", show_alert=True)
        return
    await show_search_results(call.message.chat.id, results, query, user, page)
    await call.answer()


# ---------------- Оптовые заявки (для админа) ----------------

@dp.callback_query(F.data.startswith("opt:"))
async def cb_opt(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer("⛔️ Нет доступа", show_alert=True)
        return
    _, action, user_id = call.data.split(":")
    user_id = int(user_id)
    user = db.get_user(user_id)
    if user is None:
        # Записи нет в этой БД (устаревшая кнопка / пересоздана база) — создаём запись и продолжаем.
        logger.warning("opt:%s: пользователя %s нет в БД, создаю запись автоматически", action, user_id)
        db.upsert_user(user_id, "", "")
    if action == "approve":
        db.set_role(user_id, "wholesaler")
        await safe_send(
            user_id,
            "✅ Поздравляем! Ваш оптовый доступ подтверждён.\nТеперь цены отображаются по прайсу.",
        )
        await call.answer("Заявка подтверждена")
    elif action == "reject":
        db.set_role(user_id, "buyer")
        db.clear_opt_request(user_id)
        await safe_send(user_id, "К сожалению, ваша заявка на оптовый доступ была отклонена.")
    text, markup = admin_panel_data()
    await render_call(call, text, markup)
    await call.answer()


def admin_wholesalers_text() -> str:
    """Список оптовиков: и из wholesalers.txt (с прогрессом), и выданных вручную."""
    entries = wholesaler_file_entries()
    db_users = {u["user_id"]: u for u in db.wholesalers()}
    file_ids = {uid for uid, _ in entries}
    lines = [f"🧾 Оптовики: в файле {len(entries)}, в базе {len(db_users)}", ""]
    if entries:
        lines.append("📄 Из wholesalers.txt:")
        for user_id, label in entries:
            user = db_users.get(user_id)
            mark = "✅ доступ выдан" if user is not None else "⏳ ещё не заходил в бота"
            name = label or (user["full_name"] if user else "") or "-"
            lines.append(f"• {name}\n  ID: {user_id} — {mark}")
        lines.append("")
    manual = [u for uid, u in db_users.items() if uid not in file_ids]
    if manual:
        lines.append("👤 Доступ выдан вручную:")
        for u in manual:
            name = u["full_name"] or u["username"] or "-"
            uname = f"@{u['username']}" if u["username"] else ""
            lines.append(f"• {name} {uname}\n  ID: {u['user_id']}")
    if not entries and not manual:
        lines.append("Оптовиков пока нет.")
    return "\n".join(lines)


@dp.callback_query(F.data.startswith("admin:list"))
async def cb_admin_list(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer("⛔️ Нет доступа", show_alert=True)
        return
    try:
        text = admin_wholesalers_text()
    except Exception as e:
        logger.error("Ошибка списка оптовиков: %s", e)
        text = f"⚠️ Ошибка базы данных:\n{type(e).__name__}: {e}"
    await render_call(call, text, keyboards.wholesalers_menu().as_markup())
    await call.answer()


@dp.errors()
async def on_error(event: ErrorEvent):
    logger.exception("Необработанная ошибка при обработке обновления: %s", event.exception)
    return True


async def on_startup():
    try:
        storage_names = {"google": "Google Таблица", "postgresql": "PostgreSQL", "sqlite": "SQLite (файл data/bot.db)"}
        logger.info("БД: %s", storage_names.get(db.STORAGE, db.STORAGE))
        if db.DB_ERROR:
            logger.error("Основное хранилище недоступно, временно используется SQLite: %s", db.DB_ERROR)
        report = db.wholesaler_file_report(str(config.WHOLESALERS_FILE))
        if report["total"] == 0:
            logger.warning("Файл %s не найден или пуст — оптовые роли из файла не выдаются", config.WHOLESALERS_FILE)
        logger.info(
            "Оптовики: в файле %s ID, из них уже в базе %s (остальные получат доступ при первом /start)",
            report["total"],
            report["known"],
        )
    except Exception as e:
        logger.error("Ошибка диагностики при старте: %s", e)
    await refresh_catalog()
    asyncio.create_task(catalog_updater())
    asyncio.create_task(wholesalers_file_checker())


async def _health(request):
    return web.Response(text="OK")


async def _status(request):
    """Короткая диагностика без секретов: какая БД и сколько оптовиков видит бот."""
    return web.json_response(
        {
            "db": "sqlite" if db.DB_ERROR else db.STORAGE,
            "db_error": db.DB_ERROR or None,
            "wholesalers_in_file": len(wholesaler_file_entries()),
            "wholesalers_in_db": len(db.wholesalers()),
            "users_in_db": db.users_count(),
        }
    )


async def _run_http_server():
    app = web.Application()
    app.router.add_get("/", _health)
    app.router.add_get("/status", _status)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP-сервер запущен на порту %s", port)


async def main():
    global bot
    if not config.BOT_TOKEN:
        logger.error("BOT_TOKEN не задан. Создайте файл .env рядом с ботом или укажите переменные окружения.")
        return
    bot = Bot(token=config.BOT_TOKEN)
    await bot.set_my_commands(BOT_COMMANDS)
    dp.startup.register(on_startup)
    await asyncio.gather(_run_http_server(), dp.start_polling(bot))


if __name__ == "__main__":
    asyncio.run(main())