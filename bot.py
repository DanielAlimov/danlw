import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import AsyncExitStack
from dataclasses import asdict
from statistics import median
from urllib.parse import parse_qsl, urlencode, urlsplit

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile
from dotenv import load_dotenv
from telethon import TelegramClient, events

from listings import Ad, fetch_lalafo, parse, telegram


def database(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ads (
            id TEXT PRIMARY KEY, model TEXT, currency TEXT, price INTEGER,
            seen INTEGER, payload TEXT, sent INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS deliveries (
            ad_id TEXT, chat_id TEXT, PRIMARY KEY(ad_id, chat_id));
        CREATE TABLE IF NOT EXISTS prices (
            id TEXT PRIMARY KEY, model TEXT, currency TEXT, price INTEGER, seen INTEGER);
        CREATE INDEX IF NOT EXISTS price_peers ON prices(model, currency, seen);
        INSERT OR IGNORE INTO prices SELECT id, model, currency, price, seen FROM ads;
    """)
    return db


def record(db, batch, *, background=False):
    now = int(time.time())
    with db:
        db.executemany("""
            INSERT INTO prices VALUES (?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET model=excluded.model, currency=excluded.currency,
                price=excluded.price, seen=excluded.seen
        """, [(a.key, a.model, a.currency, a.price, now) for a in batch])
        if not background:
            db.executemany("""
                INSERT INTO ads VALUES (?,?,?,?,?,?,0)
                ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, price=excluded.price
                WHERE ads.sent=0
            """, [(a.key, a.model, a.currency, a.price, now, json.dumps(asdict(a))) for a in batch])


def deals(db, batch, discount, minimum):
    now = int(time.time())
    record(db, batch)
    pending = db.execute('SELECT payload FROM ads WHERE sent=0 AND seen>=?', (now-86400,)).fetchall()
    for payload, in pending:
        ad = Ad(**json.loads(payload))
        prices = [row[0] for row in db.execute(
            'SELECT price FROM prices WHERE model=? AND currency=? AND id!=? AND seen>=?',
            (ad.model, ad.currency, ad.key, now-30*86400))]
        if len(prices) >= minimum:
            typical = median(prices)
            if ad.price * 100 <= typical * (100-discount):
                yield ad, typical
            else:
                with db:
                    db.execute('UPDATE ads SET sent=-1 WHERE id=?', (ad.key,))


async def send(bot, chat, client, ad, typical):
    caption = (f'{ad.title}\nЦена: {ad.price} {ad.currency}\nМедиана: {typical:g} {ad.currency}'
               f' (−{100*(1-ad.price/typical):.1f}%)\n{ad.published}\n{ad.url}')
    photo = ad.photo
    if photo and ad.key.startswith('https://t.me/'):
        photo = None
        if client:
            channel, mid = ad.url.split('/')[-2:]
            msg = await client.get_messages(channel, ids=int(mid))
            if msg and msg.photo:
                data = await client.download_media(msg, file=bytes)
                if data:
                    photo = BufferedInputFile(data, filename='photo.jpg')
    if photo and len(caption) <= 1000:
        try:
            await bot.send_photo(chat, photo, caption=caption)
            return
        except TelegramBadRequest:
            logging.warning('Telegram отклонил фото, отправляю текст')
    await bot.send_message(chat, caption)


async def web(http, source, url):
    async with http.get(url, headers={'Accept':'application/json,text/html'}) as response:
        response.raise_for_status()
        raw = await response.text()
        base = str(response.url)
    return list(parse(source, base, raw))


def page_url(base, number):
    url = urlsplit(base)
    sort = parse_qsl(os.getenv('LALAFO_SORT', 'sort_by=newest'))
    keys = {'page', 'sort', 'sort_by', *dict(sort)}
    query = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True) if k not in keys]
    return url._replace(query=urlencode(query + sort + [('page', number)])).geturl()


async def scan(base, submit, *, background=False):
    for number in (range(1, 6) if background else (1,)):
        try:
            batch = await asyncio.to_thread(fetch_lalafo, page_url(base, number))
        except Exception as exc:
            logging.error('Lalafo, страница %d: %s', number, type(exc).__name__)
            continue
        logging.info('Lalafo, страница %d: %d объявлений', number, len(batch))
        submit(batch, background=background)


async def periodic(seconds, job):
    while True:
        start = time.monotonic()
        try:
            await job()
        except Exception as exc:
            logging.error('Ошибка цикла: %s', type(exc).__name__)
        await asyncio.sleep(max(1, seconds - (time.monotonic() - start)))


def subscribe(client, channel, submit):
    async def on_message(event):
        ad = telegram(event.message, channel)
        if ad:
            submit([ad])

    client.add_event_handler(on_message, events.NewMessage(chats=channel))
    return on_message


def chat_ids(value):
    parts = (part.strip() for part in value.split(','))
    return tuple(dict.fromkeys(part for part in parts if part))


async def deliver(db, bot, chats, client, discount, minimum):
    for ad, typical in deals(db, [], discount, minimum):
        delivered = {row[0] for row in db.execute(
            'SELECT chat_id FROM deliveries WHERE ad_id=?', (ad.key,))}
        for chat in chats:
            if chat in delivered:
                continue
            try:
                await send(bot, chat, client, ad, typical)
            except Exception as exc:
                logging.error('Ошибка уведомления: %s', type(exc).__name__)
                continue
            with db:
                db.execute('INSERT INTO deliveries VALUES (?,?)', (ad.key, chat))
            delivered.add(chat)
        if delivered.issuperset(chats):
            with db:
                db.execute('UPDATE ads SET sent=1 WHERE id=?', (ad.key,))
                db.execute('DELETE FROM deliveries WHERE ad_id=?', (ad.key,))
        await asyncio.sleep(1)


async def main():
    load_dotenv()
    interval = int(os.getenv('INTERVAL', '120')) if os.getenv('TRENDS_URL') else 120
    discount = int(os.getenv('DISCOUNT', '25'))
    minimum = int(os.getenv('MIN_PEERS', '5'))
    if not (60 <= interval <= 180 and 25 <= discount <= 30 and minimum >= 1):
        raise SystemExit('INTERVAL: 60–180, DISCOUNT: 25–30, MIN_PEERS >= 1')
    chats = chat_ids(os.getenv('CHAT_ID', ''))
    if not chats or not os.getenv('BOT_TOKEN'):
        raise SystemExit('Укажите BOT_TOKEN и CHAT_ID в .env')
    async with AsyncExitStack() as stack:
        bot = await stack.enter_async_context(Bot(os.environ['BOT_TOKEN']))
        http = await stack.enter_async_context(aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=25), trust_env=True))
        base = os.getenv('LALAFO_PAGE') or os.getenv('LALAFO_JSON_URL')
        trends = os.getenv('TRENDS_URL')
        channel = (os.getenv('TG_CHANNEL') or '').rstrip('/').split('/')[-1].lstrip('@')
        client = None
        if channel:
            if not os.getenv('TG_API_ID') or not os.getenv('TG_API_HASH'):
                raise SystemExit('Укажите TG_API_ID и TG_API_HASH для Telethon')
            client = await stack.enter_async_context(TelegramClient(
                'reader', int(os.environ['TG_API_ID']), os.environ['TG_API_HASH']))
        if not (base or trends or channel):
            raise SystemExit('Настройте хотя бы один источник')
        db = database('ads.sqlite')
        stack.callback(db.close)
        ready = asyncio.Event()

        def submit(batch, *, background=False):
            record(db, batch, background=background)
            if not background:
                ready.set()

        async def refresh():
            await scan(base, submit, background=True)
            ready.set()  # Recheck pending candidates after the initial price sample.

        async def check_trends():
            submit(await web(http, 'trends', trends))

        async def notifications():
            while True:
                ready.clear()
                await deliver(db, bot, chats, client, discount, minimum)
                try:
                    await asyncio.wait_for(ready.wait(), timeout=30)
                except TimeoutError:
                    pass  # Retry failed deliveries even if the channel is quiet.

        if client:
            handler = subscribe(client, channel, submit)
            stack.callback(client.remove_event_handler, handler)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(notifications())
            if base:
                tasks.create_task(periodic(30, lambda: scan(base, submit)))
                tasks.create_task(periodic(1800, refresh))
            if trends:
                tasks.create_task(periodic(interval, check_trends))


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
