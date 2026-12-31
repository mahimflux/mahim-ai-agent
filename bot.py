import asyncio
import logging
import os
import threading
import xml.etree.ElementTree as ET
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
    "You are Ask Mahim, a helpful Telegram assistant. "
    "Reply in the user's language. Keep answers short and clear."
)

FEEDS = [
    "https://cointelegraph.com/rss",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://decrypt.co/feed",
    "https://blog.ethereum.org/feed.xml",
]
posted_links = set()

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
        return "GEMINI_API_KEY পাওয়া যায়নি।"

    body = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": text}]}],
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


async def fetch_news():
    items = []
    async with httpx.AsyncClient(
        timeout=20,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0"},
    ) as client:
        for feed in FEEDS:
            try:
                response = await client.get(feed)
                response.raise_for_status()
                root = ET.fromstring(response.content)
                for item in root.findall("./channel/item")[:5]:
                    title = item.findtext("title", "").strip()
                    link = item.findtext("link", "").strip()
                    info = item.findtext("description", "")[:400]
                    if title and link and link not in posted_links:
                        items.append((title, link, info))
            except Exception as error:
                logging.warning("Feed failed: %s %r", feed, error)
    return items


async def generate_channel_post():
    items = await fetch_news()
    if not items:
        return ""

    listing = "\n\n".join(
        f"{n}. {title}\n{info}"
        for n, (title, link, info) in enumerate(items, 1)
    )
    prompt = (
        "Pick the ONE most useful item about crypto, NFT, airdrops "
        "or earning. Skip ads, price predictions and anything risky. "
        "Line 1: only the item number. Then write an English Telegram "
        "post under 150 words using only facts from that item. "
        "Never promise profit.\n\n" + listing
    )

    answer = await ask_gemini(prompt)
    first, _, post = answer.partition("\n")
    number = first.strip(" .*#")

    if not number.isdecimal() or not 1 <= int(number) <= len(items):
        return ""
    if not post.strip():
        return ""

    link = items[int(number) - 1][1]
    posted_links.add(link)
    return f"{post.strip()}\n\n🔗 {link}\n⚠️ Not financial advice. DYOR."


async def publish_post(app, post):
    if not CHANNEL_ID:
        logging.warning("CHANNEL_ID is missing.")
        return False

    if not post:
        logging.warning("Post generation failed.")
        return False

    try:
        await app.bot.send_message(
            chat_id=CHANNEL_ID,
            text=post[:4000],
        )
        return True
    except Exception as error:
        logging.warning("Channel publishing failed: %r", error)
        return False


def is_admin(update):
    user = update.effective_user
    return user is not None and str(user.id) == ADMIN_USER_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "I'm Ask Mahim, your personal AI agent 👾\n\n"
        "💬 Ask me anything\n"
        "📚 Learn about tech and Web3\n\n"
        "Let's get started! 🚀"
    )


async def reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_chat.send_action("typing")
    answer = await ask_gemini(update.message.text)
    await update.message.reply_text(answer[:4000])


async def aipost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.effective_message.reply_text("Not authorized.")
        return

    await update.effective_message.reply_text("Searching news...")
    post = await generate_channel_post()

    if await publish_post(context.application, post):
        await update.effective_message.reply_text("Published ✅")
    else:
        await update.effective_message.reply_text(
            "Post failed. Check Render logs."
        )


async def manual_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.effective_message.reply_text("Not authorized.")
        return

    parts = update.effective_message.text.split(maxsplit=1)

    if len(parts) < 2:
        await update.effective_message.reply_text(
            "Usage:\n/post Your message here"
        )
        return

    if await publish_post(context.application, parts[1]):
        await update.effective_message.reply_text("Published ✅")
    else:
        await update.effective_message.reply_text(
            "Publishing failed. Check Render logs."
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.effective_message.reply_text("Not authorized.")
        return

    await update.effective_message.reply_text(
        "Ask Mahim is running.\n"
        f"Channel: {CHANNEL_ID}\n"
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
    app.bot_data["auto_task"] = asyncio.create_task(auto_publisher(app))


async def post_shutdown(app):
    task = app.bot_data.g