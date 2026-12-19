import json
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import chat_ids, database, deals, deliver, record, scan, subscribe
from listings import parse, telegram


def ads():
    rows = [dict(id=i, title='Apple iPhone 14 Pro Max 256GB', price=p, currency='KGS',
                 url=f'/ad/{i}', images=[{'original_url':'/pic.jpg'}])
            for i, p in enumerate([30000, 38000, 39000, 40000, 41000, 42000])]
    return list(parse('lalafo', 'https://lalafo.kg', json.dumps({'items':rows})))


class Tests(unittest.IsolatedAsyncioTestCase):
    def test_threshold(self):
        db = database(':memory:')
        self.addCleanup(db.close)
        batch = ads()
        self.assertEqual(list(deals(db, batch, 25, 5)), [(batch[0], 40000)])
        self.assertEqual(list(deals(db, batch, 30, 5)), [])

    def test_groups(self):
        db = database(':memory:')
        self.addCleanup(db.close)
        batch = ads()
        batch[1].currency = 'USD'
        batch[2].model = 'iphone 13'
        self.assertFalse(list(deals(db, batch, 25, 4)))

    def test_channel(self):
        msg = SimpleNamespace(id=42, photo=True, date=datetime.now(timezone.utc),
                              raw_text='Айфон 14 Про Макс\nЦена 30 000 сом')
        ad = telegram(msg, 'test')
        self.assertEqual((ad.price, ad.model), (30000, ads()[0].model))
        for stop in ['В залоге', 'на запчасти', 'разбитый', 'iCloud']:
            msg.raw_text = 'iPhone 14 30000 сом ' + stop
            self.assertIsNone(telegram(msg, 'test'))

    def test_trends(self):
        raw = '<script type="application/ld+json">{"name":"iPhone 13","offers":{"price":500,"priceCurrency":"USD","url":"/1"}}</script>'
        ad, = parse('trends', 'https://example.org', raw)
        self.assertEqual(ad.url, 'https://example.org/1')
        self.assertEqual(ad.currency, 'USD')

    @patch('bot.asyncio.sleep', new_callable=AsyncMock)
    async def test_retry_and_restart(self, sleep):
        bot = AsyncMock()
        bot.send_photo.side_effect = [TimeoutError(), None]
        with tempfile.TemporaryDirectory() as directory:
            for _ in range(3):
                db = database(directory+'/db')
                record(db, ads()*2)
                await deliver(db, bot, chat_ids('123'), None, 25, 5)
                self.assertEqual(db.execute('select count(*) from ads').fetchone()[0], 6)
                db.close()
        self.assertEqual(bot.send_photo.await_count, 2)
        self.assertIn('40000 KGS', bot.send_photo.await_args.kwargs['caption'])


class LalafoTests(unittest.TestCase):
    page = 'https://lalafo.kg/kyrgyzstan/apple-iphone'
    item = dict(id=119265307, title='IPhone 14 Pro, Б/у, 256 ГБ', city='Бишкек',
                price=19999, old_price=1999, currency='KGS', url='/bishkek/ads/iphone-id-119265307',
                images=[{'url': '/small.jpg'}, {'is_main': True, 'original_url': '/main.jpg'}],
                created_time=1700000000)

    @patch('listings.requests.get')
    def test_page(self, get):
        from listings import fetch_lalafo
        data = json.dumps({'props': {'pageProps': {'feed': [self.item, self.item]}}}, ensure_ascii=False)
        get.return_value.content = f'<script id="__NEXT_DATA__">{data}</script>'.encode()
        get.return_value.url = self.page
        ad, = fetch_lalafo(self.page)
        self.assertIn('Mozilla', get.call_args.kwargs['headers']['User-Agent'])
        self.assertEqual((ad.id, ad.title, ad.price, ad.currency, ad.city),
                         (119265307, self.item['title'], 19999, 'KGS', 'Бишкек'))
        self.assertEqual(ad.url, 'https://lalafo.kg' + self.item['url'])
        self.assertEqual(ad.photo, 'https://lalafo.kg/main.jpg')
        self.assertEqual(ad.published, '2023-11-14T22:13:20+00:00')

    def test_other_scripts(self):
        for prefix in ('', 'window.state = '):
            html = ('<script id="__NEXT_DATA__">{bad}</script><script>' +
                    prefix + json.dumps([self.item]) + ';</script>')
            ad, = parse('lalafo', self.page, html)
            self.assertEqual(ad.price, 19999)

    def test_missing_data(self):
        for body, message in [('<html></html>', 'JSON не найден'),
                              ('<script>{}</script>', 'нет объявлений')]:
            with self.assertLogs(level='ERROR') as log:
                self.assertEqual(list(parse('lalafo', self.page, body)), [])
            self.assertIn(message, log.output[0])


class MonitoringTests(unittest.IsolatedAsyncioTestCase):
    @patch('bot.fetch_lalafo')
    async def test_fast_and_background(self, fetch):
        from urllib.parse import urlsplit, parse_qs
        db = database(':memory:')
        self.addCleanup(db.close)
        base = 'https://lalafo.kg/test?page=8&sort_by=old&city=1'
        batch = ads()
        fetch.return_value = batch

        def submit(items, **kwargs):
            record(db, items, **kwargs)

        await scan(base, submit, background=True)
        queries = [parse_qs(urlsplit(c.args[0]).query) for c in fetch.call_args_list]
        self.assertEqual([q['page'][0] for q in queries], list('12345'))
        self.assertEqual(list(deals(db, [], 25, 5)), [])
        batch[1].price = 45000
        record(db, batch, background=True)
        fetch.reset_mock()
        fetch.return_value = batch[:1]
        await scan(base, submit)
        fetch.assert_called_once_with('https://lalafo.kg/test?city=1&sort_by=newest&page=1')
        self.assertEqual(list(deals(db, [], 25, 5)), [(batch[0], 41000)])

    async def test_channel_event(self):
        from unittest.mock import Mock
        from telethon import events
        client, submit = Mock(), Mock()
        subscribe(client, 'phones', submit)
        handler, builder = client.add_event_handler.call_args.args
        self.assertIsInstance(builder, events.NewMessage)
        self.assertEqual(builder.chats, 'phones')
        msg = SimpleNamespace(id=15, photo=False, date=datetime.now(timezone.utc),
                              raw_text='iPhone 14 Pro Max — 30 000 сом')
        await handler(SimpleNamespace(message=msg))
        self.assertEqual(submit.call_args.args[0][0].url, 'https://t.me/phones/15')
        client.iter_messages.assert_not_called()

    @patch('bot.asyncio.sleep', new_callable=AsyncMock)
    async def test_multiple_chats(self, sleep):
        chats = chat_ids('123, 456,123, ,-10077,')
        self.assertEqual(chats, ('123', '456', '-10077'))
        self.assertEqual(chat_ids(' , '), ())
        bot = AsyncMock()
        bot.send_photo.side_effect = [None, TimeoutError(), None, None]
        with tempfile.TemporaryDirectory() as directory:
            for _ in range(3):
                db = database(directory+'/db')
                record(db, ads())
                await deliver(db, bot, chats, None, 25, 5)
                db.close()
        self.assertEqual([c.args[0] for c in bot.send_photo.await_args_list],
                         ['123', '456', '-10077', '456'])
