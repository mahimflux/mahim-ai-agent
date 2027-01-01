"""Run with: python agent.py  (bot.py stays unchanged, next to this file)."""
import asyncio
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import httpx

import bot

DHAKA = timezone(timedelta(hours=6))
YES = {"হ্যাঁ", "হ্যা", "ha", "haa", "yes", "ok", "post koro", "পোস্ট করো"}
NO = {"না", "na", "no", "বাদ", "cancel"}

original_reply = bot.reply
original_post_init = bot.post_init
original_post_shutdown = bot.post_shutdown

ROUTER = """You convert the channel owner's message (Bangla, Banglish or English) into JSON.
Current time in Dhaka: {now}.
Reply with ONLY one JSON object:
{{"action": "chat" | "draft" | "schedule" | "remind" | "read" | "news" | "list" | "cancel_all",
"topic": "", "url": "", "text": "", "times": ["YYYY-MM-DD HH:MM"], "review": false}}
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
            rows = conn.execute(query, args).fetchall()
            conn.commit()
    return rows


def parse_json(text):
    match = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(match.group(0)) if match else {}
    except ValueError:
        return {}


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


async def make_draft(topic):
    if not topic:
        return await bot.generate_channel_post()
    items = [x for x in await google_news(topic) if not bot.was_published(x[1])]
    if not items:
        return None
    listing = "\n".join(f"{i}. {x[0]}" for i, x in enumerate(items, 1))
    answer = await bot.ask_gemini(
        f"Pick ONE reliable, non-advertising headline about: {topic}. "
        "Output its number on the first line, then a short Bangla channel post "
        "using only facts in that headline. Output 0 if none fits.\n" + listing
    )
    first, _, text = answer.partition("\n")
    number = first.strip().strip(".*#")
    if not number.isdecimal() or not 1 <= int(number) <= len(items) or not text.strip():
        return None
    return text.strip().replace("*", ""), items[int(number) - 1][1], ""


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


async def act(update, context, plan):
    """Return True if the message was handled."""
    message = update.effective_message
    app, chat_id = context.application, update.effective_chat.id
    action = plan.get("action")
    topic = str(plan.get("topic") or "")

    if action == "draft":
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
        await message.reply_text(
            "\n\n".join(f"{x[0]}\n{x[1]}" for x in items[:5])[:4000] or "কিছু পাওয়া যায়নি।"
        )
    elif action == "read" and str(plan.get("url", "")).startswith(("http://", "https://")):
        page = await read_page(plan["url"])
        if not page.strip():
            await message.reply_text("পেজটার লেখা পড়া গেল না।")
        else:
            answer = await bot.ask_gemini(
                "বাংলায় সংক্ষেপে সারাংশ করো।", extra_context=page
            )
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
    if not message or not message.text or not bot.is_admin(update):
        await original_reply(update, context)
        return

    text = message.text.strip()
    draft = context.bot_data.get("draft")
    word = text.lower().strip(" .!।")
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


bot.reply = smart_reply
bot.post_init = post_init
bot.post_shutdown = post_shutdown

if __name__ == "__main__":
    bot.main()
