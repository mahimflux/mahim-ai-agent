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
    filters
)

# WARNING level রাখা হয়েছে যাতে log-এ bot token না আসে
logging.basicConfig(level=logging.WARNING)

MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
SYSTEM_PROMPT = (
    "You are Mahim AI Agent, a helpful Telegram assistant. "
    "Reply in the user's language. Keep answers short and clear."
)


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
                    url, json=body, headers={"x-goog-api-key": key}
                )
                response.raise_for_status()
                parts = response.json()["candidates"][0]["content"]["parts"]
                answer = "".join(
                    p.get("text", "") for p in parts if not p.get("thought")
                )
                if answer:
                    return answer
            except httpx.HTTPStatusError as error:
                logging.warning(
                    "%s error %s: %s",
                    model,
                    error.response.status_code,
                    error.response.text[:500],
                )
            except Exception as error:
                logging.warning("%s failed: %r", model, error)

    return "দুঃখিত, এখন উত্তর দিতে পারছি না। একটু পরে আবার চেষ্টা করুন।"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalamu Alaikum! I am Mahim AI Agent. আমাকে যেকোনো প্রশ্ন করুন।"
    )


async def reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_chat.send_action("typing")
    answer = await ask_gemini(update.message.text)
    # Telegram-এর এক message-এ সর্বোচ্চ ৪০৯৬ অক্ষর
    await update.message.reply_text(answer[:4000])


def main():
    token = os.getenv("BOT_TOKEN")

    if not token:
        raise ValueError("BOT_TOKEN is missing!")

    threading.Thread(target=run_web_server, daemon=True).start()

    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND,
            reply,
        )
    )

    print("Mahim AI Agent is running!", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()
