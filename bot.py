import asyncio
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(level=logging.WARNING)

MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]

SYSTEM_PROMPT = (
    "You are Mahim AI Agent, a helpful Telegram assistant. "
    "Reply in the user's language. Keep answers short and clear."
)

CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()
POST_INTERVAL_HOURS = int(os.getenv("POST_INTERVAL_HOURS", "6"))


class HealthHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()
        self.wfile.write(b"Bot is running")

    def log_message(self, format, *args):
        pass


def run_web_server():
    port = int(os.getenv("PORT", "10000"))
    ThreadingHTTPServer(
        ("0.0.0.0", port), HealthHandler
    ).serve_forever()


async def ask_gemini(text):
    key = os.getenv("GEMINI_API_KEY", "").strip()

    if not key:
        return "GEMINI_API_KEY পাওয়া যায়নি।"

    body = {
        "system_instruction": {
            "parts": [{"text": SYSTEM_PROMPT}]
        },
        "contents": [
            {"role": "user", "parts": [{"text": text}]}
        ],
    }

    async with httpx.AsyncClient(timeout=60) as client:
        for model in MODELS:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/"
                f"models/{model}:generateContent"
            )

            try:
                response = await client.post(
                    url,
                    json=body,
                    headers={"x-goog-api-key": key},
                )
                response.raise_for_status()

                data = response.json()
                parts = data["candidates"][0]["content"]["parts"]

                answer = "".join(
                    p.get("text", "")
                    for p in parts
                    if not p.get("thought")
                )

                if answer.strip():
                    return answer.strip()

            except httpx.HTTPStatusError as error:
                logging.warning(
                    "%s returned HTTP %s",
                    model,
                    error.response.status_code,
                )
            except Exception as error:
                logging.warning("%s failed: %r", model, error)

    return "দুঃখিত, এখন উত্তর দিতে পারছি না।"


async def generate_channel_post():
    prompt = """
Create one original English Telegram channel post.

Topic: Crypto, blockchain, NFT, airdrop education,
Web3 security, and responsible earning awareness.

Rules:
- Write in clear, engaging English.
- Keep it around 150-250 words.
- Use a catchy title and suitable emojis.
- Include useful educational information.
- Never promise guaranteed profit or income.
- Never invent breaking news, token prices, partnerships,
  airdrop deadlines, or project announcements.
- Never promote unverified airdrops or suspicious links.
- Never ask for seed phrases, private keys, or deposits.
- If discussing an airdrop, explain that users must
  verify it through the project's official channels.
- Do not pretend that you have verified live news.
- End with relevant hashtags.
- Return only the post, without explanations.
"""

    return await ask_gemini(prompt)


async def publish_post(app, post):
    if not CHANNEL_ID:
        logging.warning("CHANNEL_ID is missing.")
        return False

    if not post or post.startswith("দুঃখিত"):
        logging.warning("Post generation failed.")
        return False

    try:
        await app.bot.send_message(
            chat_id=CHANNEL_ID,
            text=post[:4000],
            disable_web_page_preview=True,
        )
        logging.warning("Channel post published successfully.")
        return True

    except Exception as error:
        logging.warning("Channel publishing failed: %r", error)
        return False


def is_admin(update):
    user = update.effective_user

    return (
        user is not None
        and ADMIN_USER_ID
        and str(user.id) == ADMIN_USER_ID
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Assalamu Alaikum! I am Mahim AI Agent.\n\n"
        "Ask me anything!\n"
        "/aipost - Generate and publish an AI post\n"
        "/post Your text - Publish your own post\n"
        "/status - Check bot status"
    )


async def reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_chat.send_action("typing")

    answer = await ask_gemini(update.message.text)

    await update.message.reply_text(answer[:4000])


async def aipost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.effective_message.reply_text(
            "You are not authorized to use this command."
        )
        return

    await update.effective_message.reply_text(
        "Generating your AI post..."
    )

    post = await generate_channel_post()

    if await publish_post(context.application, post):
        await update.effective_message.reply_text(
            "Successfully published to your Telegram channel."
        )
    else:
        await update.effective_message.reply_text(
            "Post failed. Check Render logs and Gemini API."
        )


async def manual_post(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not is_admin(update):
        await update.effective_message.reply_text(
            "You are not authorized to use this command."
        )
        return

    post = " ".join(context.args).strip()

    if not post:
        await update.effective_message.reply_text(
            "Usage:\n/post Your message here"
        )
        return

    if await publish_post(context.application, post):
        await update.effective_message.reply_text(
            "Your post was published successfully."
        )
    else:
        await update.effective_message.reply_text(
            "Publishing failed. Check Render logs."
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.effective_message.reply_text(
            "You are not authorized."
        )
        return

    await update.effective_message.reply_text(
        "Mahim AI Agent is running.\n"
        f"Channel: {CHANNEL_ID or 'Not configured'}\n"
        f"Auto-post interval: {POST_INTERVAL_HOURS} hours"
    )


async def auto_publisher(app):
    await asyncio.sleep(60)

    while True:
        try:
            post = await generate_channel_post()
            await publish_post(app, post)

        except Exception as error:
            logging.warning("Auto publisher error: %r", error)

        await asyncio.sleep(POST_INTERVAL_HOURS * 3600)


async def post_init(app):
    app.bot_data["auto_task"] = asyncio.create_task(
        auto_publisher(app)
    )


async def post_shutdown(app):
    task = app.bot_data.get("auto_task")

    if task:
        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass


def main():
    token = os.getenv("BOT_TOKEN", "").strip()

    if not token:
        raise ValueError("BOT_TOKEN is missing!")

    if not CHANNEL_ID:
        raise ValueError("CHANNEL_ID is missing!")

    if not ADMIN_USER_ID:
        raise ValueError("ADMIN_USER_ID is missing!")

    threading.Thread(
        target=run_web_server,
        daemon=True,
    ).start()

    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("aipost", aipost))
    app.add_handler(CommandHandler("post", manual_post))
    app.add_handler(CommandHandler("status", status))

    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE
            & filters.TEXT
            & ~filters.COMMAND,
            reply,
        )
    )

    print("Mahim AI Agent is running!", flush=True)

    app.run_polling()


if __name__ == "__main__":
    main()