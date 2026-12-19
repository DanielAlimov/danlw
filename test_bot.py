import json
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import cycle, database, deals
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
        sources = {'lalafo':AsyncMock(return_value=ads()*2)}
        with tempfile.TemporaryDirectory() as directory:
            for _ in range(3):
                db = database(directory+'/db')
                await cycle(db, sources, bot, '1', None, 25, 5)
                self.assertEqual(db.execute('select count(*) from ads').fetchone()[0], 6)
                db.close()
        self.assertEqual(bot.send_photo.await_count, 2)
        self.assertIn('40000 KGS', bot.send_photo.await_args.kwargs['caption'])
