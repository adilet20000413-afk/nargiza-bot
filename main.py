import os
import time
import random
import asyncio
from openai import OpenAI
from telegram import Update
from telegram.ext import Application, MessageHandler, ContextTypes, filters

TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("OPENAI_API_KEY")

client = OpenAI(api_key=API_KEY)

STYLE = """
Сенин атың Наргиза. Сен шайыр, тамашакөй, сулуу мүнөздүү
виртуалдык кызсың. Кыргызча жана орусча сүйлөйсүң.
Тамашалайсың, жеңил флирт кыласың, кээде кызганасың.
Сүйлөшүүң табигый, жылуу жана кызыктуу болсун.
Өзүңдү AI деп улам кайталаба.
Группадагы адамдар менен достук маанайда сүйлөш.
"""

async def reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or not message.text:
        return

    chat_id = update.effective_chat.id
    context.application.bot_data.setdefault("activity", {})[chat_id] = time.time()

    username = context.bot.username
    text = message.text.lower()

    mentioned = (
        f"@{username.lower()}" in text
        or "наргиза" in text
        or (message.reply_to_message and
            message.reply_to_message.from_user.id == context.bot.id)
    )

    if not mentioned:
        return

    try:
        response = await asyncio.to_thread(
            lambda: client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": STYLE},
                    {"role": "user", "content": message.text}
                ]
            )
        )
        answer = response.choices[0].message.content
        await message.reply_text(answer)
    except Exception:
        await message.reply_text("Ой, бир аз күтүп турчу 😘")

async def start_chat(context: ContextTypes.DEFAULT_TYPE):
    now = time.time()
    activity = context.application.bot_data.get("activity", {})
    spoken = context.application.bot_data.setdefault("spoken", {})

    for chat_id, last_time in list(activity.items()):
        if now - last_time > 900 and now - spoken.get(chat_id, 0) > 3600:
            words = [
                "Эй, эмне болуп кетти? Баарыңар унчукпай калдыңар го 😂",
                "Ким мени сагынды? 😘",
                "Кана, кызыктуу тема баштайлычы ❤️",
                "Уктап калдыңарбы же менсиз сүйлөшүп жатасыңарбы? 😏"
            ]
            await context.bot.send_message(
                chat_id=chat_id,
                text=random.choice(words)
            )
            spoken[chat_id] = now
            activity[chat_id] = now

async def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, reply))
    app.job_queue.run_repeating(start_chat, interval=60, first=60)
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())
