import asyncio
import html
import logging
import os
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters,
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
TG_CHANNELS = ["injectiveann", "airdrops_io"]
AGENT = {"User-Agent": "Mozilla/5.0"}

CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()
POST_INTERVAL_HOURS = int(os.getenv("POST_INTERVAL_HOURS", "6"))

posted_links = set()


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
    ThreadingHTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def web_client():
    return httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers=AGENT
    )


async def ask_gemini(text):
    key = os.getenv("GEMINI_API_KEY", "").strip()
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
                    url, json=body, headers={"x-goog-api-key": key}
                )
                response.raise_for_status()
                parts = response.json()["candidates"][0]["content"]["parts"]
                answer = "".join(
                    p.get("text", "") for p in parts if not p.get("thought")
                )
                if answer.strip():
                    return answer.strip()
            except Exception as error:
                logging.warning("%s failed: %s", model, type(error).__name__)
    return "Sorry, I can't answer right now."


async def fetch_telegram():
    items = []
    limit = datetime.now(timezone.utc) - timedelta(hours=48)
    async with web_client() as client:
        for name in TG_CHANNELS:
            try:
                page = (await client.get(f"https://t.me/s/{name}")).text
                for block in page.split('data-post="')[1:]:
                    link = "https://t.me/" + block.split('"')[0]
                    text = re.search(
                        r'js-message_text"[^>]*>(.*?)</div>', block, re.S
                    )
                    date = re.search(r'<time datetime="([^"]+)"', block)
                    if not text or not date or link in posted_links:
                        continue
                    when = datetime.fromisoformat(date.group(1))
                    if when < limit:
                        continue
                    clean = html.unescape(
                        re.sub(r"<[^>]+>", " ", text.group(1))
                    )
                    photo = re.search(
                        r"message_photo_wrap[^>]*"
                        r"background-image:url\('([^']+)'", block
                    )
                    info = f"Posted {when:%d %B}. {clean[:700]}"
                    image = photo.group(1) if photo else ""
                    items.append((name, link, info, image))
            except Exception as error:
                logging.warning("Channel failed: %s %r", name, error)
    return items


async def fetch_news():
    items = []
    async with web_client() as client:
        for feed in FEEDS:
            try:
                response = await client.get(feed)
                response.raise_for_status()
                root = ET.fromstring(response.content)
                for item in root.findall("./channel/item")[:5]:
                    title = item.findtext("title", "").strip()
                    link = item.findtext("link", "").strip()
                    info = item.findtext("description", "")[:400]
                    image = ""
                    for child in item:
                        tag = child.tag.split("}")[-1]
                        if tag in ("enclosure", "content", "thumbnail"):
                            image = image or child.get("url", "")
                    if title and link and link not in posted_links:
                        items.append((title, link, info, image))
            except Exception as error:
                logging.warning("Feed failed: %s %r", feed, error)
    return await fetch_telegram() + items


async def find_image(link):
    if link.startswith("https://t.me/"):
        return ""
    try:
        async with web_client() as client:
            page = (await client.get(link)).text
        found = re.search(r'property="og:image"\s+content="([^"]+)"', page)
        return html.unescape(found.group(1)) if found else ""
    except Exception:
        return ""


async def generate_channel_post():
    items = await fetch_news()
    if not items:
        return None

    listing = "\n\n".join(
        f"{n}. {t}\n{i}" for n, (t, _, i, _) in enumerate(items, 1)
    )
    prompt = (
        "Pick the ONE most useful item about crypto, NFT, airdrops or "
        "earning. Skip ads, price predictions, risky offers, and anything "
        "expired or ending within 24 hours. If none qualifies, reply 0. "
        "Line 1: only the item number. Then write in simple English:\n"
        "an emoji and a short title\n"
        "then up to 3 short lines: 'Step 1:', 'Step 2:' if the item has "
        "real steps, otherwise key points starting with an emoji.\n"
        "Under 60 words, no * or # symbols. Use only facts from the item. "
        "Never invent steps, dates or rewards.\n"
        f"Now: {datetime.now(timezone.utc):%d %B %Y %H:%M} UTC.\n\n"
        + listing
    )
    answer = await ask_gemini(prompt)
    first, _, text = answer.partition("\n")
    number = first.strip(" .*#")
    if not number.isdecimal() or not 1 <= int(number) <= len(items):
        return None
    if not text.strip():
        return None

    _, link, _, image = items[int(number) - 1]
    posted_links.add(link)
    text = text.replace("*", "").strip()
    return text, link, image or await find_image(link)


def format_post(text, link):
    head, _, rest = text[:800].partition("\n")
    result = f"<b>{html.escape(head)}</b>\n{html.escape(rest)}"
    if link:
        result += (
            f'\n\n🔗 <a href="{html.escape(link)}">Source</a>'
            "\n⚠️ DYOR. Not financial advice."
        )
    return result


async def download_image(url):
    if url:
        try:
            async with web_client() as client:
                response = await client.get(url)
                response.raise_for_status()
                return response.content
        except Exception as error:
            logging.warning("Image download failed: %r", error)
    if os.path.exists("banner.jpg"):
        with open("banner.jpg", "rb") as file:
            return file.read()
    return None


async def publish_post(app, text, link="", image=""):
    caption = format_post(text, link)
    photo = await download_image(image)
    if photo:
        try:
            await app.bot.send_photo(
                CHANNEL_ID, photo, caption=caption, parse_mode="HTML"
            )
            return True
        except Exception as error:
            logging.warning("Photo failed: %r", error)
    try:
        await app.bot.send_message(
            CHANNEL_ID, caption, parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return True
    except Exception as error:
        logging.warning("Publishing failed: %r", error)
        return False


async def make_and_publish(app):
    post = await generate_channel_post()
    return bool(post) and await publish_post(app, *post)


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
    await update.effective_message.reply_text("Searching...")
    ok = await make_and_publish(context.application)
    await update.effective_message.reply_text(
        "Published ✅" if ok else "No suitable post. Check Render logs."
    )


async def manual_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.effective_message.reply_text("Not authorized.")
        return
    parts = update.effective_message.text.split(maxsplit=1)
    if len(parts) < 2:
        await update.effective_message.reply_text("Usage: /post Your message")
        return
    ok = await publish_post(context.application, parts[1])
    await update.effective_message.reply_text(
        "Published ✅" if ok else "Publishing failed."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.effective_message.reply_text("Not authorized.")
        return
    await update.effective_message.reply_text(
        "Ask Mahim is running.\n"
        f"Auto-post every {POST_INTERVAL_HOURS} hours"
    )


async def auto_publisher(app):
    await asyncio.sleep(60)
    while True:
        try:
            await make_and_publish(app)
        except Exception as error:
            logging.warning("Auto publisher error: %r", error)
        await asyncio.sleep(POST_INTERVAL_HOURS * 3600)


async def post_init(app):
    app.bot_data["auto_task"] = asyncio.create_task(auto_publisher(app))


async def post_shutdown(app):
    task = app.bot_data.get("auto_task")
    if task:
        task.cancel()


def main():
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or not CHANNEL_ID or not ADMIN_USER_ID:
        raise ValueError("Set BOT_TOKEN, CHANNEL_ID and ADMIN_USER_ID")

    threading.Thread(target=run_web_server, daemon=True).start()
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
    app.add_handler(MessageHandler(
        filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, reply
    ))
    print("Ask Mahim is running!", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()