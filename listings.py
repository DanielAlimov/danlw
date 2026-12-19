import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

STOP = re.compile(r"в\s+залоге|на\s+запчасти|разбит|icloud|чехол|защитное стекло", re.I)
MODEL = re.compile(
    r"\b(?:iphone|айфон)\s*[- ]?(1[0-9]|[678]|xs|xr|x|se)"
    r"\s*(про\s*макс|pro\s*max|про|pro|mini|мини|plus|плюс|макс|max|air|[se+])?(?!\w)", re.I)
MONEY = re.compile(r"(?<!\d)(\d{1,3}(?:[ \xa0.,]\d{3})+|\d+)(?:[.,]00)?\s*(сом(?:ов|а)?|kgs|с|usd|\$)(?!\w)", re.I)


@dataclass
class Ad:
    key: str
    title: str
    model: str
    price: int
    currency: str
    url: str
    photo: str
    published: str


def stamp(value):
    if value and str(value).replace('.', '', 1).isdigit():
        n = float(value)
        return datetime.fromtimestamp(n / 1000 if n > 1e11 else n, timezone.utc).isoformat()
    return str(value or datetime.now(timezone.utc).isoformat())


def normalize(key, title, body, price, currency, url, photo='', published=None):
    text = f"{title} {body}"
    match = MODEL.search(text)
    if not match or STOP.search(text) or urlsplit(url).scheme not in ('https', 'http'):
        return
    base, variant = match.groups()
    variant = ''.join((variant or '').lower().split())
    variant = {'про':'pro', 'промакс':'promax', 'мини':'mini', 'макс':'max',
               'плюс':'plus', '+':'plus'}.get(variant, variant)
    unit = str(currency or 'KGS').lower()
    unit = {'сом':'KGS', 'сомов':'KGS', 'сома':'KGS', 'с':'KGS', '$':'USD'}.get(unit, unit.upper())
    if unit not in ('USD', 'KGS'):
        return
    number = re.sub(r'\s|[.,](?=\d{3}(?:\D|$))', '', str(price))
    if not re.fullmatch(r'\d+(?:[.,]00?)?', number):
        return
    amount = int(re.split('[.,]', number)[0])
    if amount > 0:
        return Ad(key, title[:180], 'iphone ' + base.lower() + variant,
                  amount, unit, url, photo, stamp(published))


def telegram(message, channel):
    content = message.raw_text or ''
    price = MONEY.search(content)
    if not price:
        price = re.search(r'\$\s*(\d+)()', content)
        if not price:
            return
    url = f'https://t.me/{channel}/{message.id}'
    return normalize(url, content.strip().splitlines()[0], content, price[1], price[2] or 'USD',
                     url, url if message.photo else '', message.date.isoformat())


def rows(data):
    if isinstance(data, list):
        for item in data:
            yield from rows(item)
    elif isinstance(data, dict):
        if ('title' in data or 'name' in data) and ('price' in data or 'offers' in data):
            yield data
        else:
            for child in data.values():
                yield from rows(child)


def parse(source, base, raw):
    if raw.lstrip().startswith('<'):
        soup = BeautifulSoup(raw, 'html.parser')
        data = [json.loads(s.get_text()) for s in soup.select('script[type="application/ld+json"],script#__NEXT_DATA__')]
    else:
        data = json.loads(raw)
    items = list(rows(data))
    if not items:
        raise ValueError('Нет карточек с ценой. Проверьте URL и формат выдачи')
    for item in items:
        offer = item.get('offers') or item
        if isinstance(offer, list):
            offer = offer[0]
        if not isinstance(offer, dict):
            continue
        link = item.get('url') or item.get('link') or offer.get('url')
        if not isinstance(link, str):
            continue
        url = urljoin(base, link)
        photo = item.get('images') or item.get('image') or item.get('photo') or ''
        if isinstance(photo, list):
            photo = photo[0]
        if isinstance(photo, dict):
            photo = photo.get('original_url') or photo.get('url') or photo.get('thumbnail_url')
        key = source + ':' + str(item.get('id') or url.split('#')[0])
        ad = normalize(key, str(item.get('title') or item.get('name')), item.get('description'),
                       offer.get('price'), offer.get('priceCurrency') or item.get('currency'), url,
                       urljoin(base, photo) if isinstance(photo, str) and photo else '',
                       item.get('created_time') or item.get('created_at') or item.get('datePublished'))
        if ad:
            yield ad
