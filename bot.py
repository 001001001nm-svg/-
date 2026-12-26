"""
Telegram-игра «Империя».
Установка:  pip install "aiogram>=3.7,<4"
Запуск:     BOT_TOKEN=токен_от_BotFather ADMIN_ID=ваш_id python bot.py
"""
import asyncio
import html
import logging
import os
import random
import sqlite3
import time

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "empire.db")

# ---------- БАЛАНС (меняйте под себя) ----------
MAX_OFFLINE = 3           # часов дохода накапливается максимум
SLAVE_PRICE = 100         # базовая цена раба
SLAVE_GOLD = 1            # золота В МИНУТУ от одного раба
SLAVE_FOOD = 2            # еды в час на одного раба
FARM_FOOD = 40            # еды в час за уровень фермы
ATTACK_COOLDOWN = 600     # секунд между атаками
SHIELD = 3600             # защита после нападения
ALLIANCE_PRICE = 1000     # цена создания союза
ALLIANCE_LIMIT = 20       # максимум участников

QUESTS = {  # код: (название, поле, цель, золото, алмазы)
    "s5": ("Купить 5 рабов", "slaves", 5, 200, 1),
    "s20": ("Иметь 20 рабов", "slaves", 20, 800, 3),
    "a30": ("Нанять 30 воинов", "soldiers", 30, 500, 2),
    "w1": ("Первая победа", "wins", 1, 300, 2),
    "w10": ("10 побед", "wins", 10, 2000, 10),
    "l5": ("Достичь 5 уровня", "level", 5, 1000, 5),
}

UNITS = {  # код: (название, цена, сила, нужный уровень казармы)
    "soldiers": ("🗡 Воины", 50, 10, 1),
    "archers": ("🏹 Лучники", 90, 16, 2),
    "knights": ("🐎 Всадники", 220, 40, 3),
}
BUILDINGS = {  # код: (название, базовая цена, описание)
    "farm": ("🌾 Ферма", 200, "еда каждый час"),
    "mine": ("⛏ Шахта", 300, "+15% к доходу рабов"),
    "barracks": ("🏰 Казарма", 400, "новые войска"),
    "wall": ("🧱 Стена", 350, "+10% к защите"),
    "house": ("🛖 Бараки рабов", 250, "+10 мест для рабов"),
}

# ---------- БАЗА ----------
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("""CREATE TABLE IF NOT EXISTS players(
    id INTEGER PRIMARY KEY, name TEXT,
    level INTEGER DEFAULT 1, xp INTEGER DEFAULT 0,
    gold INTEGER DEFAULT 500, gems INTEGER DEFAULT 5, food REAL DEFAULT 200,
    slaves INTEGER DEFAULT 0, pending REAL DEFAULT 0,
    soldiers INTEGER DEFAULT 5, archers INTEGER DEFAULT 0, knights INTEGER DEFAULT 0,
    farm INTEGER DEFAULT 1, mine INTEGER DEFAULT 0, barracks INTEGER DEFAULT 1,
    wall INTEGER DEFAULT 0, house INTEGER DEFAULT 1,
    wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0,
    last_tick REAL, last_attack REAL DEFAULT 0, shield REAL DEFAULT 0,
    last_daily REAL DEFAULT 0)""")
db.execute("""CREATE TABLE IF NOT EXISTS alliances(
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, owner INTEGER)""")
columns = [c["name"] for c in db.execute("PRAGMA table_info(players)")]
for column, kind in (("alliance", "INTEGER DEFAULT 0"), ("quests", "TEXT DEFAULT ''")):
    if column not in columns:
        db.execute(f"ALTER TABLE players ADD COLUMN {column} {kind}")
db.commit()


def save(uid, **fields):
    keys = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE players SET {keys} WHERE id=?", (*fields.values(), uid))
    db.commit()


def income(p):
    """Золота в минуту."""
    return p["slaves"] * SLAVE_GOLD * (1 + 0.15 * p["mine"])


def get(uid):
    """Возвращает игрока, предварительно начислив доход и еду."""
    p = db.execute("SELECT * FROM players WHERE id=?", (uid,)).fetchone()
    if not p:
        return None
    now = time.time()
    hours = min((now - p["last_tick"]) / 3600, MAX_OFFLINE)
    need = p["slaves"] * SLAVE_FOOD * hours
    available = p["food"] + p["farm"] * FARM_FOOD * hours
    fed = min(1, available / need) if need else 1
    earned = income(p) * hours * 60 * (0.5 + 0.5 * fed)  # голодные работают хуже
    pending = min(p["pending"] + earned, income(p) * MAX_OFFLINE * 60)
    save(uid, food=max(0, available - need), pending=pending, last_tick=now)
    return db.execute("SELECT * FROM players WHERE id=?", (uid,)).fetchone()


def power(p):
    return sum(p[k] * u[2] for k, u in UNITS.items())


def defense(p):
    bonus = 0.1 * p["wall"] + ally_bonus(p)
    return int(power(p) * (1 + bonus)) + 50


def members(aid):
    return db.execute("SELECT * FROM players WHERE alliance=? ORDER BY level DESC, xp DESC",
                      (aid,)).fetchall()


def ally_bonus(p):
    """+3% защиты за каждого союзника, максимум 30%."""
    if not p["alliance"]:
        return 0
    return min(0.3, 0.03 * (len(members(p["alliance"])) - 1))


def get_alliance(aid):
    return db.execute("SELECT * FROM alliances WHERE id=?", (aid,)).fetchone()


def add_xp(uid, amount):
    p = get(uid)
    level, xp, gems = p["level"], p["xp"] + amount, p["gems"]
    text = ""
    while xp >= level * 100:
        xp -= level * 100
        level += 1
        gems += 3
        text = f"\n🎉 Новый уровень: {level}! +3 💎"
    save(uid, level=level, xp=xp, gems=gems)
    return text


def slave_price(p):
    return SLAVE_PRICE + p["slaves"] * 5


def build_price(p, code):
    return int(BUILDINGS[code][1] * 1.7 ** p[code])


# ---------- КЛАВИАТУРЫ И ЭКРАНЫ ----------
def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


BACK = ("⬅️ Меню", "menu")
MAIN = kb(
    [("👑 Моя империя", "menu"), ("💰 Собрать доход", "collect")],
    [("⛓ Рабы", "slaves"), ("🏗 Стройка", "build")],
    [("⚔️ Армия", "army"), ("🔥 Война", "war")],
    [("🏪 Рынок", "market"), ("🎁 Бонус дня", "daily")],
    [("🤝 Союзы", "ally"), ("📜 Список империй", "list:0")],
    [("🎯 Задания", "quests"), ("🏆 Панель лидеров", "top:power")],
)


def profile(p):
    return (
        f"👑 <b>Империя «{html.escape(p['name'])}»</b>\n"
        f"Уровень {p['level']} · опыт {p['xp']}/{p['level'] * 100}\n\n"
        f"💰 Золото: {p['gold']}\n💎 Алмазы: {p['gems']}\n🍞 Еда: {int(p['food'])}\n"
        f"⛓ Рабы: {p['slaves']}/{p['house'] * 10}\n"
        f"📦 Накоплено: {int(p['pending'])} 💰 ({int(income(p))}/мин)\n\n"
        f"⚔️ Атака: {power(p)} · 🛡 Защита: {defense(p)}\n"
        f"Победы: {p['wins']} · Поражения: {p['losses']}"
    )


def slaves_screen(p):
    price = slave_price(p)
    text = (f"⛓ <b>Рабы: {p['slaves']}/{p['house'] * 10}</b>\n"
            f"Доход: {int(income(p))} 💰/мин\n"
            f"Едят: {p['slaves'] * SLAVE_FOOD}/час, ферма даёт {p['farm'] * FARM_FOOD}/час\n"
            f"Без еды доход падает вдвое.\n\nЦена раба: от {price} 💰\nУ вас: {p['gold']} 💰")
    return text, kb([("Купить 1", "slave:1"), ("Купить 5", "slave:5")], [BACK])


def build_screen(p):
    text = f"🏗 <b>Постройки</b>\nЗолото: {p['gold']} 💰\n\n"
    rows = []
    for code, (name, _, about) in BUILDINGS.items():
        text += f"{name}: ур. {p[code]} ({about})\n"
        rows.append([(f"{name} — {build_price(p, code)} 💰", f"up:{code}")])
    return text, kb(*rows, [BACK])


def army_screen(p):
    text = f"⚔️ <b>Армия</b>\nЗолото: {p['gold']} 💰 · Казарма ур. {p['barracks']}\n\n"
    rows = []
    for code, (name, price, strength, need) in UNITS.items():
        text += f"{name}: {p[code]} (сила {strength}, казарма {need}+)\n"
        rows.append([(f"{name} +1 ({price})", f"unit:{code}:1"),
                     (f"+10 ({price * 10})", f"unit:{code}:10")])
    return text, kb(*rows, [BACK])


def market_screen(p):
    text = (f"🏪 <b>Рынок</b>\n💰 {p['gold']} · 💎 {p['gems']} · 🍞 {int(p['food'])}\n\n"
            "1 💎 = 200 💰\n300 💰 = 1 💎\n100 🍞 = 60 💰\n80 💰 = 100 🍞")
    return text, kb([("💎→💰", "trade:sellgem"), ("💰→💎", "trade:buygem")],
                    [("Продать еду", "trade:sellfood"), ("Купить еду", "trade:buyfood")],
                    [BACK])


def top_screen(uid, mode):
    orders = {
        "power": ("по силе", "soldiers*10+archers*16+knights*40", "⚔️"),
        "gold": ("по золоту", "gold", "💰"),
        "level": ("по уровню", "level", "⭐"),
    }
    title, expr, icon = orders.get(mode, orders["power"])
    rows = db.execute(f"SELECT id, name, {expr} AS v FROM players ORDER BY v DESC, xp DESC").fetchall()
    text = f"🏆 <b>Лидеры {title}</b>\n\n"
    for i, r in enumerate(rows[:10], 1):
        text += f"{i}. {html.escape(r['name'])} — {r['v']} {icon}\n"
    place = next((i for i, r in enumerate(rows, 1) if r["id"] == uid), "-")
    text += f"\nВаше место: {place}"
    return text, kb([("⚔️ Сила", "top:power"), ("💰 Золото", "top:gold"), ("⭐ Уровень", "top:level")], [BACK])


def list_screen(page):
    total = db.execute("SELECT COUNT(*) FROM players").fetchone()[0]
    pages = max(1, (total + 7) // 8)
    page = max(0, min(page, pages - 1))
    rows = db.execute("SELECT * FROM players ORDER BY level DESC, xp DESC, id LIMIT 8 OFFSET ?",
                      (page * 8,)).fetchall()
    text = f"📜 <b>Все империи: {total}</b> (стр. {page + 1}/{pages})\n\n"
    for i, r in enumerate(rows, page * 8 + 1):
        a = get_alliance(r["alliance"])
        tag = f" · 🤝 {html.escape(a['name'])}" if a else ""
        text += (f"{i}. <b>{html.escape(r['name'])}</b>\n"
                 f"    ур. {r['level']} · ⚔️ {power(r)}{tag}\n")
    nav = []
    if page > 0:
        nav.append(("◀️", f"list:{page - 1}"))
    if page < pages - 1:
        nav.append(("▶️", f"list:{page + 1}"))
    return text, kb(*([nav] if nav else []), [BACK])


def ally_screen(p):
    a = get_alliance(p["alliance"])
    if a:
        team = members(a["id"])
        text = (f"🤝 <b>Союз «{html.escape(a['name'])}»</b>\n"
                f"Участники: {len(team)}/{ALLIANCE_LIMIT}\n"
                f"Бонус защиты: +{round(ally_bonus(p) * 100)}%\n\n")
        rows = []
        for r in team:
            crown = "👑 " if r["id"] == a["owner"] else ""
            text += f"{crown}{html.escape(r['name'])} — ур. {r['level']}\n"
            if p["id"] == a["owner"] and r["id"] != p["id"]:
                rows.append([(f"❌ Исключить {r['name']}", f"kick:{r['id']}")])
        return text, kb(*rows, [("🚪 Выйти из союза", "leave")], [BACK])
    text = (f"🤝 <b>Союзы</b>\nСоюзники не воюют друг с другом и усиливают защиту.\n\n"
            f"Создать свой: /union Название ({ALLIANCE_PRICE} 💰)\n\nВступить:")
    rows = db.execute("""SELECT a.id, a.name, COUNT(p.id) AS n FROM alliances a
                         JOIN players p ON p.alliance=a.id GROUP BY a.id
                         HAVING n<? ORDER BY n DESC LIMIT 10""", (ALLIANCE_LIMIT,)).fetchall()
    if not rows:
        text += "\nпока нет ни одного союза."
    return text, kb(*[[(f"{r['name']} ({r['n']})", f"join:{r['id']}")] for r in rows], [BACK])


def join_alliance(p, aid):
    if p["alliance"]:
        return "Вы уже в союзе"
    if not get_alliance(aid) or len(members(aid)) >= ALLIANCE_LIMIT:
        return "Союз недоступен"
    save(p["id"], alliance=aid)
    return "Вы вступили в союз!"


def leave_alliance(p):
    a = get_alliance(p["alliance"])
    if not a:
        return "Вы не в союзе"
    save(p["id"], alliance=0)
    team = members(a["id"])
    if not team:
        db.execute("DELETE FROM alliances WHERE id=?", (a["id"],))
    elif a["owner"] == p["id"]:
        db.execute("UPDATE alliances SET owner=? WHERE id=?", (team[0]["id"], a["id"]))
    db.commit()
    return "Вы вышли из союза"


def kick(p, target):
    a = get_alliance(p["alliance"])
    t = get(target)
    if not a or a["owner"] != p["id"] or not t or t["alliance"] != a["id"] or target == p["id"]:
        return "Нельзя исключить"
    save(target, alliance=0)
    return "Игрок исключён"


def quests_screen(p):
    text = "🎯 <b>Задания</b>\n\n"
    rows = []
    done = p["quests"].split(",")
    for code, (title, field, goal, gold, gems) in QUESTS.items():
        if code in done:
            text += f"✅ {title}\n"
            continue
        text += f"▫️ {title}: {min(p[field], goal)}/{goal} (+{gold} 💰, +{gems} 💎)\n"
        if p[field] >= goal:
            rows.append([(f"🎁 Забрать: {title}", f"claim:{code}")])
    return text, kb(*rows, [BACK])


def claim(p, code):
    _, field, goal, gold, gems = QUESTS[code]
    if code in p["quests"].split(",") or p[field] < goal:
        return "Награда недоступна"
    save(p["id"], gold=p["gold"] + gold, gems=p["gems"] + gems, quests=p["quests"] + code + ",")
    return f"Награда: +{gold} 💰, +{gems} 💎"


# ---------- ДЕЙСТВИЯ ----------
def buy_slaves(p, count):
    if p["slaves"] + count > p["house"] * 10:
        return "Нет мест. Улучшите бараки рабов."
    cost = sum(slave_price(p) + i * 5 for i in range(count))
    if p["gold"] < cost:
        return f"Нужно {cost} 💰"
    save(p["id"], gold=p["gold"] - cost, slaves=p["slaves"] + count)
    add_xp(p["id"], 10 * count)
    return f"Куплено: {count} за {cost} 💰"


def upgrade(p, code):
    cost = build_price(p, code)
    if p["gold"] < cost:
        return f"Нужно {cost} 💰"
    save(p["id"], gold=p["gold"] - cost, **{code: p[code] + 1})
    return "Построено!" + add_xp(p["id"], 50)


def hire(p, code, count):
    name, price, _, need = UNITS[code]
    if p["barracks"] < need:
        return f"Нужна казарма {need} уровня"
    if p["gold"] < price * count:
        return f"Нужно {price * count} 💰"
    save(p["id"], gold=p["gold"] - price * count, **{code: p[code] + count})
    add_xp(p["id"], 3 * count)
    return f"Нанято: {name} ×{count}"


def trade(p, kind):
    deals = {  # что отдаём, сколько, что получаем, сколько
        "sellgem": ("gems", 1, "gold", 200),
        "buygem": ("gold", 300, "gems", 1),
        "sellfood": ("food", 100, "gold", 60),
        "buyfood": ("gold", 80, "food", 100),
    }
    give, a, take, b = deals[kind]
    if p[give] < a:
        return "Недостаточно ресурсов"
    save(p["id"], **{give: p[give] - a, take: p[take] + b})
    return "Сделка совершена"


def allies(a, b):
    return bool(a["alliance"]) and a["alliance"] == b["alliance"]


def find_enemy(p):
    now = time.time()
    rows = db.execute("SELECT id FROM players WHERE id!=? AND shield<? AND level BETWEEN ? AND ?",
                      (p["id"], now, p["level"] - 3, p["level"] + 3)).fetchall()
    enemies = [e for e in (get(r["id"]) for r in rows) if not allies(p, e)]
    return random.choice(enemies) if enemies else None


def fight(a, d):
    """Бой. Возвращает (отчёт нападавшему, отчёт защитнику)."""
    win = power(a) * random.uniform(0.85, 1.15) > defense(d) * random.uniform(0.85, 1.15)
    a_loss = random.uniform(0.1, 0.2) if win else random.uniform(0.3, 0.4)
    d_loss = random.uniform(0.2, 0.3) if win else random.uniform(0.05, 0.15)
    a_new = {k: a[k] - int(a[k] * a_loss) for k in UNITS}
    d_new = {k: d[k] - int(d[k] * d_loss) for k in UNITS}
    now = time.time()
    if win:
        loot = int(d["gold"] * 0.2)
        free = a["house"] * 10 - a["slaves"]
        captured = max(0, min(int(d["slaves"] * 0.1), free))
        save(a["id"], gold=a["gold"] + loot, slaves=a["slaves"] + captured,
             wins=a["wins"] + 1, last_attack=now, shield=0, **a_new)
        save(d["id"], gold=d["gold"] - loot, slaves=d["slaves"] - captured,
             losses=d["losses"] + 1, shield=now + SHIELD, **d_new)
        mine = f"🏆 <b>Победа!</b>\nДобыча: {loot} 💰, пленных рабов: {captured}"
        theirs = f"Вы проиграли. Потеряно: {loot} 💰, рабов: {captured}"
        mine += add_xp(a["id"], 80)
    else:
        save(a["id"], losses=a["losses"] + 1, last_attack=now, shield=0, **a_new)
        save(d["id"], wins=d["wins"] + 1, shield=now + SHIELD, **d_new)
        mine = "💀 <b>Поражение.</b> Армия отступила."
        theirs = "Вы отбили нападение!"
        mine += add_xp(a["id"], 20)
        add_xp(d["id"], 40)
    mine += f"\nПотери армии: {int(a_loss * 100)}%"
    theirs = f"🔥 На вас напала империя «{html.escape(a['name'])}».\n{theirs}"
    return mine, theirs


# ---------- ОБРАБОТЧИКИ ----------
router = Router()
router.message.filter(F.chat.type == "private")


async def show(call, text, markup):
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


def clean_name(text):
    return " ".join(text.split())[:24]


@router.message(CommandStart())
async def start(m: Message):
    p = get(m.from_user.id)
    if p:
        await m.answer(profile(p), reply_markup=MAIN)
    else:
        await m.answer("👑 Добро пожаловать!\nНапишите название своей империи (3–24 символа).")


@router.message(Command("rename"))
async def rename(m: Message, command: CommandObject):
    p = get(m.from_user.id)
    name = clean_name(command.args or "")
    if not p or len(name) < 3:
        return await m.answer("Формат: /rename Новое название (сначала /start)")
    if p["gems"] < 10:
        return await m.answer("Переименование стоит 10 💎")
    save(p["id"], name=name, gems=p["gems"] - 10)
    await m.answer("Название изменено", reply_markup=MAIN)


@router.message(Command("union"))
async def union(m: Message, command: CommandObject):
    p = get(m.from_user.id)
    name = clean_name(command.args or "")
    if not p or len(name) < 3:
        return await m.answer("Формат: /union Название (сначала /start)")
    if p["alliance"]:
        return await m.answer("Вы уже в союзе")
    if p["gold"] < ALLIANCE_PRICE:
        return await m.answer(f"Нужно {ALLIANCE_PRICE} 💰")
    taken = [r["name"].casefold() for r in db.execute("SELECT name FROM alliances")]
    if name.casefold() in taken:
        return await m.answer("Такое название уже занято")
    aid = db.execute("INSERT INTO alliances(name, owner) VALUES(?,?)", (name, p["id"])).lastrowid
    save(p["id"], alliance=aid, gold=p["gold"] - ALLIANCE_PRICE)
    text, markup = ally_screen(get(p["id"]))
    await m.answer(text, reply_markup=markup)


@router.message(Command("give"))
async def give(m: Message, command: CommandObject):
    """Админ: /give ID gold|gems|food КОЛИЧЕСТВО"""
    if m.from_user.id != ADMIN_ID:
        return
    try:
        uid, res, amount = command.args.split()
        uid, amount = int(uid), int(amount)
        p = get(uid)
        assert p and res in ("gold", "gems", "food")
    except (AttributeError, ValueError, AssertionError):
        return await m.answer("Формат: /give ID gold|gems|food количество")
    save(uid, **{res: max(0, p[res] + amount)})
    await m.answer("Готово")


@router.message(Command("id"))
async def my_id(m: Message):
    await m.answer(f"Ваш ID: <code>{m.from_user.id}</code>")


@router.message(F.text)
async def text_message(m: Message):
    if get(m.from_user.id):
        return await m.answer("Выберите действие:", reply_markup=MAIN)
    name = clean_name(m.text)
    if len(name) < 3 or name.startswith("/"):
        return await m.answer("Название должно быть от 3 до 24 символов.")
    db.execute("INSERT INTO players(id, name, last_tick) VALUES(?,?,?)",
               (m.from_user.id, name, time.time()))
    db.commit()
    await m.answer("🏰 Империя основана!\n\n" + profile(get(m.from_user.id)), reply_markup=MAIN)


@router.callback_query()
async def buttons(call: CallbackQuery, bot: Bot):
    p = get(call.from_user.id)
    if not p:
        return await call.answer("Сначала напишите /start", show_alert=True)
    uid = p["id"]
    action, *args = call.data.split(":")
    note = None

    if action == "menu":
        await show(call, profile(p), MAIN)
    elif action == "collect":
        amount = int(p["pending"])
        save(uid, gold=p["gold"] + amount, pending=p["pending"] - amount)
        note = f"Собрано: {amount} 💰"
        await show(call, profile(get(uid)), MAIN)
    elif action == "slaves":
        await show(call, *slaves_screen(p))
    elif action == "slave":
        note = buy_slaves(p, int(args[0]))
        await show(call, *slaves_screen(get(uid)))
    elif action == "build":
        await show(call, *build_screen(p))
    elif action == "up":
        note = upgrade(p, args[0])
        await show(call, *build_screen(get(uid)))
    elif action == "army":
        await show(call, *army_screen(p))
    elif action == "unit":
        note = hire(p, args[0], int(args[1]))
        await show(call, *army_screen(get(uid)))
    elif action == "market":
        await show(call, *market_screen(p))
    elif action == "trade":
        note = trade(p, args[0])
        await show(call, *market_screen(get(uid)))
    elif action == "daily":
        left = 86400 - (time.time() - p["last_daily"])
        if left > 0:
            note = f"Бонус будет через {int(left // 3600)} ч {int(left % 3600 // 60)} мин"
        else:
            gold = 200 + p["level"] * 50
            save(uid, gold=p["gold"] + gold, gems=p["gems"] + 2,
                 food=p["food"] + 100, last_daily=time.time())
            note = f"🎁 +{gold} 💰, +2 💎, +100 🍞"
            await show(call, profile(get(uid)), MAIN)
    elif action == "list":
        await show(call, *list_screen(int(args[0])))
    elif action == "ally":
        await show(call, *ally_screen(p))
    elif action in ("join", "leave", "kick"):
        if action == "join":
            note = join_alliance(p, int(args[0]))
        elif action == "leave":
            note = leave_alliance(p)
        else:
            note = kick(p, int(args[0]))
        await show(call, *ally_screen(get(uid)))
    elif action == "quests":
        await show(call, *quests_screen(p))
    elif action == "claim":
        note = claim(p, args[0])
        await show(call, *quests_screen(get(uid)))
    elif action == "top":
        await show(call, *top_screen(uid, args[0]))
    elif action == "war":
        wait = ATTACK_COOLDOWN - (time.time() - p["last_attack"])
        enemy = None if wait > 0 else find_enemy(p)
        if wait > 0:
            note = f"Армия отдыхает ещё {int(wait // 60) + 1} мин"
        elif not enemy:
            note = "Сейчас нет подходящих противников"
        else:
            await show(call,
                       f"🎯 <b>{html.escape(enemy['name'])}</b> (ур. {enemy['level']})\n"
                       f"🛡 Защита: {defense(enemy)}\n💰 Золото: {enemy['gold']}\n\n"
                       f"⚔️ Ваша атака: {power(p)}",
                       kb([("⚔️ Атаковать", f"attack:{enemy['id']}"), ("🔄 Другой", "war")], [BACK]))
    elif action == "attack":
        enemy = get(int(args[0]))
        if time.time() - p["last_attack"] < ATTACK_COOLDOWN:
            note = "Армия ещё отдыхает"
        elif not enemy or enemy["id"] == uid or enemy["shield"] > time.time():
            note = "Противник под защитой"
        elif allies(p, enemy):
            note = "Это ваш союзник"
        elif power(p) == 0:
            note = "У вас нет армии"
        else:
            mine, theirs = fight(p, enemy)
            await show(call, mine, kb([BACK]))
            try:
                await bot.send_message(enemy["id"], theirs, reply_markup=MAIN)
            except TelegramAPIError:
                pass  # игрок заблокировал бота

    await call.answer(note, show_alert=bool(note))


async def health_server():
    """Нужен для Render Web Service: отвечает на порту PORT."""
    app = web.Application()
    app.router.add_get("/", lambda request: ping())
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()


async def ping():
    return web.Response(text="OK")


async def main():
    if not TOKEN:
        raise SystemExit("Задайте переменную окружения BOT_TOKEN")
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    await health_server()
    await bot.delete_webhook()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
