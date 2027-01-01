"""Run with: python agent.py  (bot.py stays next to this file)."""
import asyncio
import html
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

import httpx

import bot

DHAKA = timezone(timedelta(hours=6))
YES = {"হ্যাঁ", "হ্যা", "ha", "haa", "yes", "ok", "post koro", "পোস্ট করো"}
NO = {"না", "na", "no", "বাদ", "cancel"}
COINS = {"btc": "bitcoin", "eth": "ethereum", "sol": "solana", "bnb": "binancecoin"}
AUTO_DEFAULT = bot.AUTO_PUBLISH_ENABLED

original_reply = bot.reply
original_post_init = bot.post_init
original_post_shutdown = bot.post_shutdown
original_fetch_notion = bot.fetch_notion_context
allow_notion = ContextVar("allow_notion", default=False)


async def admin_only_notion(query):
    """Notion পড়া যাবে শুধু অ্যাডমিনের মেসেজে।"""
    return await original_fetch_notion(query) if allow_notion.get() else ""

ROUTER = """You convert the channel owner's message (Bangla, Banglish or English) into JSON.
Current time in Dhaka: {now}.
Reply with ONLY one JSON object:
{{"action": "chat" | "note" | "draft" | "schedule" | "remind" | "read" | "news" | "list" | "cancel_all",
"topic": "", "url": "", "text": "", "times": ["YYYY-MM-DD HH:MM"], "review": false}}
note = save a note to Notion (text = the note).
draft = find or write a channel post now (any request mentioning a post without a time). schedule = post at given times.
review = true only if the owner wants to see scheduled posts before publishing.
remind = remind the owner (text, times). read = read the link in url.
news = show latest news about topic. list / cancel_all = scheduled jobs.
If a time is missing or AM/PM is unclear, use chat. Anything else is chat.
Message: {message}"""


def db(query, args=()):
    with bot.db_lock:
        with bot.db_connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, "
                "run_at REAL, kind TEXT, chat_id INTEGER, data TEXT, review INTEGER)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)"
            )
            rows = conn.execute(query, args).fetchall()
            conn.commit()
    return rows


def parse_json(text):
    match = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(match.group(0)) if match else {}
    except ValueError:
        return {}


async def save_note(message, text):
    title = text.strip()[:2000]
    if not title:
        await message.reply_text("কী লিখে রাখব?")
        return
    token = os.environ.get("NOTION_TOKEN")
    page_id = os.environ.get("NOTION_PAGE_ID")
    if not token or not page_id:
        await message.reply_text("Render-এ NOTION_TOKEN বা NOTION_PAGE_ID সেট করা নেই।")
        return
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            "https://api.notion.com/v1/pages",
            headers={
                "Authorization": f"Bearer {token}",
                "Notion-Version": "2022-06-28",
            },
            json={
                "parent": {"page_id": page_id},
                "properties": {"title": {"title": [{"text": {"content": title}}]}},
            },
        )
    if response.is_success:
        await message.reply_text("Notion-এ সেভ হয়েছে ✅")
    else:
        bot.log.error("Notion save failed: %s", response.text)
        await message.reply_text(f"সেভ হলো না (কোড {response.status_code})।")


async def google_news(topic):
    bangla = re.search(r"[\u0980-\u09ff]", topic)
    lang = "bn" if bangla else "en"
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        for query in (f"{topic} when:7d", topic):
            url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
                {"q": query, "hl": lang, "gl": "BD", "ceid": f"BD:{lang}"}
            )
            response = await client.get(url)
            response.raise_for_status()
            items = bot.extract_rss_items(ET.fromstring(response.content))[:8]
            if items:
                return items
    return []


async def read_page(url):
    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers=bot.HTTP_HEADERS
    ) as client:
        response = await client.get(url)
        response.raise_for_status()
    paragraphs = re.findall(r"<p[\s>].*?</p>", response.text, re.S | re.I)
    return re.sub(r"<[^>]+>", " ", " ".join(paragraphs))[:10000]


async def send_price(message, coin):
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": COINS[coin], "vs_currencies": "usd",
                        "include_24hr_change": "true"},
            )
            response.raise_for_status()
        data = response.json()[COINS[coin]]
        await message.reply_text(
            f"{coin.upper()}: ${data['usd']:,}\n"
            f"২৪ ঘণ্টায়: {data['usd_24h_change']:+.2f}%\n"
            "সূত্র: CoinGecko"
        )
    except Exception:
        bot.log.exception("Price failed")
        await message.reply_text("এখন দাম আনা গেল না।")


async def make_draft(topic):
    found = await bot.fetch_telegram()
    items = []
    for name in bot.TG_CHANNELS:
        items += [x for x in found if x[0] == name][-5:]
    if not items:
        return None
    listing = "\n\n".join(f"{i}. {x[2][:400]}" for i, x in enumerate(items, 1))
    answer = await bot.ask_gemini(
        f"Today is {datetime.now(DHAKA):%d %B %Y %H:%M} (Dhaka). "
        "Pick ONE post about earning, airdrop, NFT or a crypto project. "
        "Never pick or mention a deadline that has passed. "
        "If a post lists several projects, write about only one that is still open. "
        "Do not number the post text. "
        f"Owner's topic (may be empty): {topic}. "
        "Reject ads, referral spam, guaranteed profit and seed phrase requests. "
        "Output its number on the first line, then a short Bangla post "
        "using only facts from it. Output 0 if none fits.",
        extra_context=listing,
    )
    first, _, text = answer.partition("\n")
    number = first.strip().strip(".*#")
    if not number.isdecimal() or not 1 <= int(number) <= len(items) or not text.strip():
        return None
    _, link, _, image = items[int(number) - 1]
    return text.strip().replace("*", ""), link, image


async def send_draft(app, chat_id, topic):
    draft = await make_draft(topic)
    if not draft:
        await app.bot.send_message(chat_id, "উপযুক্ত পোস্ট পাওয়া গেল না।")
        return
    app.bot_data["draft"] = draft
    await app.bot.send_message(
        chat_id,
        f"খসড়া:\n\n{draft[0]}\n\n{draft[1]}\n\nচ্যানেলে দেব? হ্যাঁ / না",
    )


async def publish(app, draft):
    text, link, image = draft
    async with bot.publish_lock:
        if link and bot.was_published(link):
            return False
        done = await bot.publish_post(app, text, link, image)
        if done and link:
            bot.mark_published(link)
    return done


async def run_job(app, kind, chat_id, data, review):
    if kind == "remind":
        await app.bot.send_message(chat_id, f"⏰ রিমাইন্ডার: {data}")
    elif review:
        await send_draft(app, chat_id, data)
    else:
        draft = await make_draft(data)
        done = bool(draft) and await publish(app, draft)
        await app.bot.send_message(
            chat_id, "শিডিউল পোস্ট হয়ে গেছে ✅" if done else "শিডিউল পোস্ট করা গেল না।"
        )


async def scheduler(app):
    while True:
        try:
            now = datetime.now(timezone.utc).timestamp()
            for job_id, kind, chat_id, data, review in db(
                "SELECT id, kind, chat_id, data, review FROM jobs WHERE run_at <= ?", (now,)
            ):
                db("DELETE FROM jobs WHERE id = ?", (job_id,))
                await run_job(app, kind, chat_id, data, review)
        except Exception:
            bot.log.exception("Scheduler failed")
        await asyncio.sleep(30)


def auto_is_on():
    rows = db("SELECT value FROM settings WHERE key = 'auto'")
    return rows[0][0] == "on" if rows else AUTO_DEFAULT


async def auto_publisher(app):
    await asyncio.sleep(60)
    while True:
        try:
            if auto_is_on():
                await bot.make_and_publish(app)
        except Exception:
            bot.log.exception("Auto publisher failed")
        await asyncio.sleep(bot.POST_INTERVAL_HOURS * 3600)


async def act(update, context, plan):
    """Return True if the message was handled."""
    message = update.effective_message
    app, chat_id = context.application, update.effective_chat.id
    action = plan.get("action")
    topic = str(plan.get("topic") or "")

    if action == "note":
        await save_note(message, str(plan.get("text") or ""))
    elif action == "draft":
        await send_draft(app, chat_id, topic)
    elif action in ("schedule", "remind"):
        kind = "remind" if action == "remind" else "post"
        data = str(plan.get("text") or "") if kind == "remind" else topic
        added = []
        for value in plan.get("times") or []:
            when = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=DHAKA)
            if when > datetime.now(DHAKA):
                db(
                    "INSERT INTO jobs(run_at, kind, chat_id, data, review) VALUES (?,?,?,?,?)",
                    (when.timestamp(), kind, chat_id, data, int(bool(plan.get("review")))),
                )
                added.append(when.strftime("%d/%m %I:%M %p"))
        await message.reply_text(
            "ঠিক করা হলো:\n" + "\n".join(added)
            if added else "সময়টা ভবিষ্যতের হতে হবে, AM/PM সহ লিখুন।"
        )
    elif action == "news":
        items = await google_news(topic or "crypto")
        lines = [
            f'• <a href="{html.escape(x[1])}">{html.escape(x[0])}</a>'
            for x in items[:5]
        ]
        await message.reply_text(
            "\n\n".join(lines) or "কিছু পাওয়া যায়নি।",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    elif action == "read" and str(plan.get("url", "")).startswith(("http://", "https://")):
        page = await read_page(plan["url"])
        if not page.strip():
            await message.reply_text("পেজটার লেখা পড়া গেল না।")
        else:
            answer = await bot.ask_gemini("বাংলায় সংক্ষেপে সারাংশ করো।", extra_context=page)
            await message.reply_text(answer[:4000])
    elif action == "list":
        rows = db("SELECT run_at, kind, data FROM jobs ORDER BY run_at")
        await message.reply_text(
            "\n".join(
                f"{datetime.fromtimestamp(t, DHAKA):%d/%m %I:%M %p} - {k} {d}"
                for t, k, d in rows
            )[:4000] or "কোনো শিডিউল নেই।"
        )
    elif action == "cancel_all":
        db("DELETE FROM jobs")
        await message.reply_text("সব শিডিউল বাতিল করা হলো।")
    else:
        return False
    return True


async def smart_reply(update, context):
    message = update.effective_message
    allow_notion.set(bool(bot.is_admin(update)))
    if not message or not message.text or not bot.is_admin(update):
        await original_reply(update, context)
        return

    text = message.text.strip()
    word = text.lower().strip(" .!।?")

    if re.search(r"(অটো|auto)[\s-]*(পোস্ট|post)", word):
        words = set(re.split(r"[\s.!?।,]+", word))
        off = words & {"বন্ধ", "off", "bondho", "stop"}
        on = words & {"চালু", "on", "chalu", "start"}
        if off or on:
            db("INSERT OR REPLACE INTO settings VALUES ('auto', ?)",
               ("off" if off else "on",))
            await message.reply_text(
                "অটো-পোস্ট বন্ধ করা হলো।" if off else "অটো-পোস্ট চালু করা হলো।"
            )
            return

    price = re.fullmatch(r"(btc|eth|sol|bnb)\s*(price|dam|দাম)", word)
    if price:
        await send_price(message, price.group(1))
        return

    draft = context.bot_data.get("draft")
    if draft and word in YES | NO:
        context.bot_data.pop("draft")
        if word in NO:
            await message.reply_text("বাদ দিলাম।")
        else:
            done = await publish(context.application, draft)
            await message.reply_text("Published ✅" if done else "Publish করা গেল না।")
        return

    try:
        answer = await bot.ask_gemini(
            ROUTER.format(now=f"{datetime.now(DHAKA):%Y-%m-%d %H:%M}", message=text[:2000])
        )
        handled = await act(update, context, parse_json(answer))
    except Exception:
        bot.log.exception("Agent action failed")
        await message.reply_text("কাজটা করা গেল না, আবার চেষ্টা করুন।")
        return
    if not handled:
        await original_reply(update, context)


async def post_init(app):
    await original_post_init(app)
    app.bot_data["agent_task"] = asyncio.create_task(scheduler(app))


async def post_shutdown(app):
    task = app.bot_data.get("agent_task")
    if task:
        task.cancel()
    await original_post_shutdown(app)


bot.AUTO_PUBLISH_ENABLED = True  # লুপ চলবে, পোস্ট হবে শুধু অন থাকলে
bot.auto_publisher = auto_publisher
bot.reply = smart_reply
bot.fetch_notion_context = admin_only_notion
bot.post_init = post_init
bot.post_shutdown = post_shutdown

if __name__ == "__main__":
    bot.main()