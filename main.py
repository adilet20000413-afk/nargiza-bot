import os
import json
import random
import sqlite3
import logging
from datetime import datetime, timedelta, timezone

from openai import AsyncOpenAI
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ChatMemberHandler,
    ContextTypes,
    filters,
)

# =========================================================
# 1. ЖӨНДӨӨЛӨР
# Netrun'дагы Environment Variables бөлүмүнө төмөнкүлөрдү киргиз:
# BOT_TOKEN, OPENAI_API_KEY, ADMIN_ID, MBANK_PHONE, MBANK_NAME
# ADMIN_ID азырынча белгисиз болсо 0 бойдон калса болот.
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()

try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
except ValueError:
    ADMIN_ID = 0

MBANK_PHONE = os.getenv("MBANK_PHONE", "MBANK НОМЕРИН ЖАЗ")
MBANK_NAME = os.getenv("MBANK_NAME", "АЛУУЧУНУН АТЫН ЖАЗ")

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
DB_NAME = os.getenv("DB_NAME", "nargiza.db")

PRICE = 500
DAYS = 30

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN жок. Netrun'га Telegram бот токенин киргиз.")
if not OPENAI_API_KEY:
    raise RuntimeError("OPENAI_API_KEY жок. Netrun'га OpenAI ачкычын киргиз.")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("nargiza")

client = AsyncOpenAI(api_key=OPENAI_API_KEY)

STYLE = """
Сенин атың Наргиза.
Сен көңүлдүү, шайыр, тамашакөй жана заманбап виртуалдык кызсың.
Кыргызча жана орусча эркин сүйлө. Колдонуучу кайсы тилде жазса,
ошол тилде жооп бер.
Кээде жеңил флирт кылып, тамашалап, кызгангандай боло аласың.
Бирок орой, кемсинткен же коркуткан сөздөрдү колдонбо.
Ар бир адам менен өзүнчө сүйлөш. Жоопторуң табигый жана өтө узун эмес болсун.
"""

JOKES = [
    "Эй, бул жакта баары унчукпай калышты го 😄 Кайда жоголдуңар?",
    "Тынчтык болуп кетти го. Мени унутуп калдыңарбы? 😏",
    "Ким бар? Наргиза зеригип отурат 😂",
    "Бирөө сүйлөсөңөрчү, бул топ музей болуп кетти го 😄",
]


# =========================================================
# 2. SQLITE БАЗАСЫ
# =========================================================

def db():
    con = sqlite3.connect(DB_NAME, timeout=30)
    con.execute("PRAGMA busy_timeout = 30000")
    return con


def now_utc():
    return datetime.now(timezone.utc)


def parse_datetime(value):
    """Эски базада timezone жок дата болсо да UTC катары окуйт."""
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


def init_db():
    con = db()
    con.execute("""
        CREATE TABLE IF NOT EXISTS groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            added_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            chat_id INTEGER PRIMARY KEY,
            expires_at TEXT NOT NULL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS histories (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            history TEXT NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS activity (
            chat_id INTEGER PRIMARY KEY,
            last_user_at TEXT,
            last_auto_at TEXT
        )
    """)
    con.commit()
    con.close()


def get_expiry(chat_id):
    con = db()
    row = con.execute(
        "SELECT expires_at FROM subscriptions WHERE chat_id=?",
        (chat_id,),
    ).fetchone()
    con.close()

    if not row:
        return None

    try:
        return parse_datetime(row[0])
    except (TypeError, ValueError):
        logger.exception("Жазылуунун датасын окуу мүмкүн болгон жок")
        return None


def is_active(chat_id):
    expiry = get_expiry(chat_id)
    return expiry is not None and expiry > now_utc()


def activate_subscription(chat_id):
    """Мурдагы мөөнөт бүтө элек болсо, анын үстүнө 30 күн кошот."""
    con = db()
    row = con.execute(
        "SELECT expires_at FROM subscriptions WHERE chat_id=?",
        (chat_id,),
    ).fetchone()

    current = now_utc()
    if row:
        try:
            old_expiry = parse_datetime(row[0])
            if old_expiry > current:
                current = old_expiry
        except (TypeError, ValueError):
            pass

    expiry = current + timedelta(days=DAYS)
    con.execute("""
        INSERT INTO subscriptions (chat_id, expires_at)
        VALUES (?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET expires_at=excluded.expires_at
    """, (chat_id, expiry.isoformat()))

    con.execute("""
        INSERT INTO groups (chat_id, title, added_at, status)
        VALUES (?, ?, ?, 'active')
        ON CONFLICT(chat_id) DO UPDATE SET status='active'
    """, (chat_id, "Топ", now_utc().isoformat()))

    con.commit()
    con.close()
    return expiry


def get_history(chat_id, user_id):
    con = db()
    row = con.execute(
        "SELECT history FROM histories WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()
    con.close()

    if not row:
        return []

    try:
        data = json.loads(row[0])
        return data if isinstance(data, list) else []
    except (TypeError, ValueError):
        return []


def save_history(chat_id, user_id, history):
    # Акыркы 20 билдирүү сакталат.
    history = history[-20:]
    con = db()
    con.execute("""
        INSERT INTO histories (chat_id, user_id, history)
        VALUES (?, ?, ?)
        ON CONFLICT(chat_id, user_id)
        DO UPDATE SET history=excluded.history
    """, (chat_id, user_id, json.dumps(history, ensure_ascii=False)))
    con.commit()
    con.close()


def update_activity(chat_id):
    con = db()
    con.execute("""
        INSERT INTO activity (chat_id, last_user_at, last_auto_at)
        VALUES (?, ?, NULL)
        ON CONFLICT(chat_id)
        DO UPDATE SET last_user_at=excluded.last_user_at
    """, (chat_id, now_utc().isoformat()))
    con.commit()
    con.close()


# =========================================================
# 3. AI МЕНЕН СҮЙЛӨШҮҮ
# =========================================================

async def ask_nargiza(chat_id, user_id, username, user_text):
    history = get_history(chat_id, user_id)

    messages = [{"role": "system", "content": STYLE}]
    messages.extend(history)
    messages.append({
        "role": "user",
        "content": f"{username}: {user_text}",
    })

    response = await client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=messages,
        temperature=0.9,
        max_tokens=300,
    )

    answer = response.choices[0].message.content
    if not answer:
        answer = "Эмне дейсиң? 😄"

    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": answer})
    save_history(chat_id, user_id, history)

    return answer


# =========================================================
# 4. НЕГИЗГИ БУЙРУКТАР ЖАНА ТӨЛӨМ
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Салам! Мен Наргизамын 😘\n"
        "Мени топко кошсоңор болот.\n"
        "Кыргызча да, орусча да сүйлөшө алам ❤️"
    )


async def pay(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await update.effective_message.reply_text(
            "Бул буйрукту бот кошулган топтун ичинде колдон."
        )
        return

    await update.effective_message.reply_text(
        f"❤️ НАРГИЗАНЫН ЖАЗЫЛУУСУ\n\n"
        f"Баасы: {PRICE} сом\n"
        f"Мөөнөтү: {DAYS} күн\n\n"
        f"MBANK: {MBANK_PHONE}\n"
        f"Алуучу: {MBANK_NAME}\n\n"
        "Төлөгөндөн кийин квитанциянын сүрөтүн ушул топко "
        "жөнөтүп, сүрөттүн caption бөлүгүнө /receipt деп жаз.\n"
        "Админ төлөмдү текшерип, активдештирет 😘"
    )


async def receive_receipt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not message.photo or not user or not chat:
        return
    if chat.type not in ("group", "supergroup"):
        return

    caption = (message.caption or "").strip()
    first_word = caption.split()[0].split("@")[0] if caption else ""
    if first_word != "/receipt":
        return

    con = db()
    cur = con.execute("""
        INSERT INTO payments (chat_id, user_id, username, status, created_at)
        VALUES (?, ?, ?, 'pending', ?)
    """, (
        chat.id,
        user.id,
        user.username or user.full_name,
        now_utc().isoformat(),
    ))
    payment_id = cur.lastrowid
    con.commit()
    con.close()

    if ADMIN_ID > 0:
        try:
            await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=message.photo[-1].file_id,
                caption=(
                    "🧾 ЖАҢЫ ТӨЛӨМ КВИТАНЦИЯСЫ\n\n"
                    f"Төлөм ID: {payment_id}\n"
                    f"Топ: {chat.title or 'Аты жок'}\n"
                    f"Топ ID: {chat.id}\n"
                    f"Жөнөткөн адам: {user.full_name}\n"
                    f"User ID: {user.id}\n"
                    f"Username: @{user.username or 'жок'}\n\n"
                    f"Кабыл алуу: /approve {payment_id}\n"
                    f"Баш тартуу: /reject {payment_id}"
                ),
            )
            reply = "Квитанция админге жөнөтүлдү. Текшерүүнү күтө тургула 😊"
        except Exception:
            logger.exception("Квитанцияны админге жөнөтүү мүмкүн болгон жок")
            reply = (
                f"Квитанция базага сакталды (ID: {payment_id}), "
                "бирок админге жөнөтүү ишке ашкан жок."
            )
    else:
        reply = (
            f"Квитанция базага сакталды (ID: {payment_id}). "
            "Админ ID азырынча коюла элек."
        )

    await message.reply_text(reply)


# =========================================================
# 5. АДМИН ТЕКШЕРҮҮСҮ ЖАНА ТОПТОРДУ БАШКАРУУ
# =========================================================

def is_admin(update):
    user = update.effective_user
    return bool(user and ADMIN_ID > 0 and user.id == ADMIN_ID)


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    await update.effective_message.reply_text(
        "🔐 НАРГИЗА — АДМИН ПАНЕЛИ\n\n"
        "/groups — бот кошулган топтор\n"
        "/pending — күтүп жаткан төлөмдөр\n"
        "/approve ID — төлөмдү кабыл алуу\n"
        "/reject ID — төлөмдү четке кагуу\n"
        "/status GROUP_ID — жазылуу абалы"
    )


async def groups_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    con = db()
    rows = con.execute(
        "SELECT chat_id, title, status FROM groups ORDER BY added_at DESC"
    ).fetchall()
    con.close()

    if not rows:
        await update.effective_message.reply_text("Азырынча бот кошулган топ жок.")
        return

    lines = ["📋 БОТ КОШУЛГАН ТОПТОР:"]
    for chat_id, title, stored_status in rows:
        if stored_status == "removed":
            label = "БОТ ТОПТОН ЧЫККАН"
        elif is_active(chat_id):
            label = "АКТИВДҮҮ"
        else:
            label = "АКТИВДҮҮ ЭМЕС"

        lines.append(
            f"\n{title or 'Аты жок топ'}\nID: {chat_id}\nАбалы: {label}"
        )

    await update.effective_message.reply_text("\n".join(lines))


async def pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    con = db()
    rows = con.execute("""
        SELECT id, chat_id, username, created_at
        FROM payments
        WHERE status='pending'
        ORDER BY id DESC
    """).fetchall()
    con.close()

    if not rows:
        await update.effective_message.reply_text("Текшериле элек төлөм жок.")
        return

    lines = ["🧾 ТЕКШЕРИЛЕ ЭЛЕК ТӨЛӨМДӨР:"]
    for payment_id, chat_id, username, created_at in rows:
        lines.append(
            f"\nID: {payment_id}\nТоп ID: {chat_id}\n"
            f"Колдонуучу: {username or 'жок'}\n"
            f"Дата: {created_at}\n"
            f"/approve {payment_id} же /reject {payment_id}"
        )

    await update.effective_message.reply_text("\n".join(lines))


async def approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    if not context.args:
        await update.effective_message.reply_text("Колдонуу: /approve ID")
        return

    try:
        payment_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("Төлөм ID сан болушу керек.")
        return

    con = db()
    row = con.execute(
        "SELECT chat_id, status FROM payments WHERE id=?",
        (payment_id,),
    ).fetchone()

    if not row:
        con.close()
        await update.effective_message.reply_text("Мындай төлөм табылган жок.")
        return

    chat_id, payment_status = row
    if payment_status != "pending":
        con.close()
        await update.effective_message.reply_text("Бул төлөм мурда каралган.")
        return

    con.execute(
        "UPDATE payments SET status='approved' WHERE id=? AND status='pending'",
        (payment_id,),
    )
    con.commit()
    con.close()

    expiry = activate_subscription(chat_id)

    await update.effective_message.reply_text(
        f"✅ Төлөм №{payment_id} кабыл алынды.\n"
        f"Жазылуу {expiry.strftime('%Y-%m-%d %H:%M')} UTC чейин активдүү."
    )

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Ураа! Наргиза бул топто активдешти 😘 Сүйлөшө беребиз!"
        )
    except Exception:
        logger.exception("Топко активдешүү билдирүүсү жөнөтүлгөн жок")


async def reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    if not context.args:
        await update.effective_message.reply_text("Колдонуу: /reject ID")
        return

    try:
        payment_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("Төлөм ID сан болушу керек.")
        return

    con = db()
    row = con.execute(
        "SELECT chat_id, status FROM payments WHERE id=?",
        (payment_id,),
    ).fetchone()

    if not row or row[1] != "pending":
        con.close()
        await update.effective_message.reply_text(
            "Төлөм табылган жок же мурда каралган."
        )
        return

    chat_id = row[0]
    con.execute(
        "UPDATE payments SET status='rejected' WHERE id=? AND status='pending'",
        (payment_id,),
    )
    con.commit()
    con.close()

    await update.effective_message.reply_text(f"Төлөм №{payment_id} четке кагылды.")

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Төлөм кабыл алынган жок. Сураныч, админ менен байланыш."
        )
    except Exception:
        logger.exception("Топко төлөм четке кагылганы тууралуу билдирүү жеткен жок")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    if not context.args:
        await update.effective_message.reply_text("Колдонуу: /status GROUP_ID")
        return

    try:
        chat_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("Топ ID туура эмес.")
        return

    expiry = get_expiry(chat_id)
    if not expiry:
        answer = "Бул топто жазылуу жок."
    elif expiry > now_utc():
        answer = f"✅ Активдүү.\nАяктоо убактысы: {expiry.isoformat()}"
    else:
        answer = f"⛔ Жазылуу мөөнөтү бүткөн.\nАяктаган убактысы: {expiry.isoformat()}"

    await update.effective_message.reply_text(answer)


# =========================================================
# 6. БОТ ТОПКО КОШУЛГАНДА ЖЕ ЧЫГАРЫЛГАНДА
# =========================================================

async def bot_added_to_group(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    change = update.my_chat_member
    if not change:
        return

    chat = change.chat
    old_status = change.old_chat_member.status
    new_status = change.new_chat_member.status

    if chat.type not in ("group", "supergroup"):
        return

    if new_status in ("member", "administrator"):
        con = db()
        con.execute("""
            INSERT INTO groups (chat_id, title, added_at, status)
            VALUES (?, ?, ?, 'pending')
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title,
                status=CASE
                    WHEN groups.status='removed' THEN 'pending'
                    ELSE groups.status
                END
        """, (chat.id, chat.title or "Аты жок топ", now_utc().isoformat()))
        con.commit()
        con.close()

        if ADMIN_ID > 0:
            try:
                members = await context.bot.get_chat_member_count(chat.id)
            except Exception:
                members = 0

            try:
                await context.bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        "➕ НАРГИЗА ЖАҢЫ ТОПКО КОШУЛДУ\n\n"
                        f"Топ: {chat.title or 'Аты жок топ'}\n"
                        f"Топ ID: {chat.id}\n"
                        f"Катышуучулар: {members}\n\n"
                        "Төлөм үчүн топто /pay буйругун колдонушсун."
                    ),
                )
            except Exception:
                logger.exception("Жаңы топ тууралуу админге билдирүү жеткен жок")

    elif new_status in ("left", "kicked"):
        con = db()
        con.execute(
            "UPDATE groups SET status='removed' WHERE chat_id=?",
            (chat.id,),
        )
        con.commit()
        con.close()

        if ADMIN_ID > 0:
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_ID,
                    text=f"Бот топтон чыгарылды:\n{chat.title or 'Аты жок топ'}\nID: {chat.id}",
                )
            except Exception:
                logger.exception("Топтон чыгарылганы тууралуу админге билдирүү жеткен жок")


# =========================================================
# 7. ТОПТОГУ БИЛДИРҮҮЛӨРГӨ ЖООП
# =========================================================

async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not message.text or not chat or not user:
        return
    if chat.type not in ("group", "supergroup"):
        return
    if user.is_bot or not is_active(chat.id):
        return

    update_activity(chat.id)

    try:
        answer = await ask_nargiza(
            chat.id,
            user.id,
            user.first_name or "Досум",
            message.text,
        )
        await message.reply_text(answer)
    except Exception:
        logger.exception("AI жооп берүүдө ката кетти")
        await message.reply_text("Бир аз күтчү, кайра аракет кылып көрөлүчү 😅")


# =========================================================
# 8. 15 МҮНӨТ ТЫНЧТЫК БОЛСО, ӨЗҮ ЖАЗАТ
# =========================================================

async def automatic_chat(context: ContextTypes.DEFAULT_TYPE):
    con = db()
    rows = con.execute(
        "SELECT chat_id, last_user_at, last_auto_at FROM activity"
    ).fetchall()
    con.close()

    current = now_utc()

    for chat_id, last_user, last_auto in rows:
        if not is_active(chat_id) or not last_user:
            continue

        try:
            last_user_time = parse_datetime(last_user)
            if current - last_user_time < timedelta(minutes=15):
                continue

            if last_auto:
                last_auto_time = parse_datetime(last_auto)
                if current - last_auto_time < timedelta(hours=1):
                    continue

            await context.bot.send_message(
                chat_id=chat_id,
                text=random.choice(JOKES),
            )

            con = db()
            con.execute(
                "UPDATE activity SET last_auto_at=? WHERE chat_id=?",
                (current.isoformat(), chat_id),
            )
            con.commit()
            con.close()

        except Exception:
            logger.exception("Автоматтык билдирүүдө ката кетти")


# =========================================================
# 9. БОТТУ ИШКЕ КОШУУ
# =========================================================

def main():
    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("pay", pay))

    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("groups", groups_list))
    app.add_handler(CommandHandler("pending", pending))
    app.add_handler(CommandHandler("approve", approve))
    app.add_handler(CommandHandler("reject", reject))
    app.add_handler(CommandHandler("status", status))

    app.add_handler(
        ChatMemberHandler(
            bot_added_to_group,
            ChatMemberHandler.MY_CHAT_MEMBER,
        )
    )

    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.PHOTO,
            receive_receipt,
        )
    )

    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND,
            handle_message,
        )
    )

    app.job_queue.run_repeating(
        automatic_chat,
        interval=60,
        first=60,
    )

    logger.info("Наргиза иштеп жатат!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
