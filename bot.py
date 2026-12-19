import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import AsyncExitStack
from dataclasses import asdict
from statistics import median
from urllib.parse import urlsplit

import aiohttp
from bs4 import BeautifulSoup
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile
from dotenv import load_dotenv
from telethon import TelegramClient

from listings import Ad, parse, telegram


def database(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ads (
            id TEXT PRIMARY KEY, model TEXT, currency TEXT, price INTEGER,
            seen INTEGER, payload TEXT, sent INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS peers ON ads(model, currency, seen);
    """)
    return db


def deals(db, batch, discount, minimum):
    now = int(time.time())
    with db:
        db.executemany('INSERT OR IGNORE INTO ads VALUES (?,?,?,?,?,?,0)',
                       [(a.key, a.model, a.currency, a.price, now, json.dumps(asdict(a))) for a in batch])
    pending = db.execute('SELECT payload FROM ads WHERE sent=0 AND seen>=?', (now-86400,)).fetchall()
    for payload, in pending:
        ad = Ad(**json.loads(payload))
        prices = [row[0] for row in db.execute(
            'SELECT price FROM ads WHERE model=? AND currency=? AND id!=? AND seen>=?',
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
    if source == 'lalafo' and raw.lstrip().startswith('<'):
        script = BeautifulSoup(raw, 'html.parser').select_one('script#__NEXT_DATA__')
        if script:
            state = json.loads(script.get_text())
            build = state.get('buildId')
            if build:
                path = urlsplit(base).path.rstrip('/')
                endpoint = f'https://lalafo.kg/_next/data/{build}{path}.json'
                try:
                    async with http.get(endpoint) as data:
                        data.raise_for_status()
                        return list(parse(source, base, await data.text()))
                except (aiohttp.ClientError, ValueError):
                    logging.info('Читаю встроенный JSON категории')
    return list(parse(source, base, raw))


async def messages(client, channel):
    return [ad async for msg in client.iter_messages(channel, limit=100)
            if (ad := telegram(msg, channel))]


async def cycle(db, sources, bot, chat, client, discount, minimum):
    results = await asyncio.gather(*(fetch() for fetch in sources.values()), return_exceptions=True)
    batch = []
    for name, result in zip(sources, results):
        if isinstance(result, Exception):
            logging.error('%s: %s %s', name, type(result).__name__, getattr(result, 'status', ''))
        else:
            logging.info('%s: %d объявлений после фильтрации', name, len(result))
            batch.extend(result)
    for ad, typical in deals(db, batch, discount, minimum):
        try:
            await send(bot, chat, client, ad, typical)
        except Exception as exc:
            logging.error('Ошибка уведомления: %s', type(exc).__name__)
            continue
        with db:
            db.execute('UPDATE ads SET sent=1 WHERE id=?', (ad.key,))
        await asyncio.sleep(1)


async def main():
    load_dotenv()
    interval = int(os.getenv('INTERVAL', '120'))
    discount = int(os.getenv('DISCOUNT', '25'))
    minimum = int(os.getenv('MIN_PEERS', '5'))
    if not (60 <= interval <= 180 and 25 <= discount <= 30 and minimum >= 1):
        raise SystemExit('INTERVAL: 60–180, DISCOUNT: 25–30, MIN_PEERS >= 1')
    chat = os.getenv('CHAT_ID')
    if not chat or not os.getenv('BOT_TOKEN'):
        raise SystemExit('Укажите BOT_TOKEN и CHAT_ID в .env')
    async with AsyncExitStack() as stack:
        bot = await stack.enter_async_context(Bot(os.environ['BOT_TOKEN']))
        http = await stack.enter_async_context(aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=25), trust_env=True))
        sources = {}
        page = os.getenv('LALAFO_PAGE')
        lala = os.getenv('LALAFO_JSON_URL')
        if lala:
            sources['Lalafo'] = lambda: web(http, 'lalafo', lala)
        elif page:
            async def search():
                try:
                    return await web(http, 'lalafo', page)
                except (ValueError, aiohttp.ClientError):
                    origin = urlsplit(page)
                    url = f'{origin.scheme}://{origin.netloc}/api/search/v3/feed/search?expand=url&per-page=50&q=iphone'
                    return await web(http, 'lalafo', url)
            sources['Lalafo'] = search
        trends = os.getenv('TRENDS_URL')
        if trends:
            sources['Trends'] = lambda: web(http, 'trends', trends)
        channel = (os.getenv('TG_CHANNEL') or '').rstrip('/').split('/')[-1].lstrip('@')
        client = None
        if channel:
            if not os.getenv('TG_API_ID') or not os.getenv('TG_API_HASH'):
                raise SystemExit('Укажите TG_API_ID и TG_API_HASH для Telethon')
            client = await stack.enter_async_context(TelegramClient(
                'reader', int(os.environ['TG_API_ID']), os.environ['TG_API_HASH']))
            sources['Telegram'] = lambda: messages(client, channel)
        if not sources:
            raise SystemExit('Настройте хотя бы один источник')
        db = database('ads.sqlite')
        stack.callback(db.close)
        while True:
            start = time.monotonic()
            await cycle(db, sources, bot, chat, client, discount, minimum)
            await asyncio.sleep(max(1, interval - (time.monotonic()-start)))


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
