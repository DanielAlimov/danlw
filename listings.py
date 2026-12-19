import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import requests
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
    id: int | str | None = None
    city: str = ""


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


USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')


def fetch_lalafo(page):
    try:
        response = requests.get(page, headers={'User-Agent': USER_AGENT}, timeout=(8, 20))
        response.raise_for_status()
    except requests.RequestException as exc:
        status = f'HTTP {exc.response.status_code}' if exc.response is not None else type(exc).__name__
        logging.error('Lalafo: не удалось загрузить страницу (%s). Проверьте доступ к сайту.', status)
        return []
    return list(parse('lalafo', response.url, response.content.decode('utf-8-sig', errors='replace')))


def documents(raw):
    if not raw.lstrip().startswith('<'):
        yield json.loads(raw)
        return
    soup = BeautifulSoup(raw, 'html.parser')
    scripts = sorted(soup.find_all('script'), key=lambda tag: tag.get('id') != '__NEXT_DATA__')
    for script in scripts:
        text = script.get_text().strip()
        # Accept a JSON literal or an assignment without executing JavaScript.
        assignment = re.match(r'(?:(?:var|let|const)\s+)?[\w.$]+\s*=\s*', text)
        if assignment:
            text = text[assignment.end():]
        if text.startswith(('{', '[')):
            try:
                yield json.JSONDecoder().raw_decode(text)[0]
            except (ValueError, RecursionError):
                continue


def card(source, base, item):
    offer = item.get('offers') or item
    if isinstance(offer, list):
        offer = offer[0]
    if not isinstance(offer, dict):
        return
    link = item.get('url') or item.get('link') or offer.get('url')
    if not isinstance(link, str) or not link.strip():
        return
    url = urljoin(base, link)
    images = item.get('images') or item.get('image') or item.get('photo') or ''
    if not isinstance(images, list):
        images = [images]
    photo = ''
    for image in sorted(images, key=lambda i: not (isinstance(i, dict) and i.get('is_main'))):
        if isinstance(image, dict):
            image = image.get('original_url') or image.get('url') or image.get('thumbnail_url')
        if isinstance(image, str) and image:
            photo = urljoin(base, image)
            break
    key = source + ':' + str(item.get('id') or url.split('#')[0])
    published = (item.get('created_time') or item.get('created_at') or item.get('datePublished')
                 or item.get('published_at') or item.get('created'))
    ad = normalize(key, str(item.get('title') or item.get('name')), item.get('description'),
                   offer.get('price'), offer.get('priceCurrency') or item.get('currency'), url,
                   photo, published)
    if ad:
        ad.id = item.get('id')
        city = item.get('city') or ''
        if isinstance(city, dict):
            city = city.get('name') or city.get('value') or ''
        ad.city = str(city)
    return ad


def parse(source, base, raw):
    found_json = found_cards = False
    seen = set()
    try:
        for data in documents(raw):
            found_json = True
            for item in rows(data):
                if not (item.get('url') or item.get('link') or item.get('offers')):
                    continue
                found_cards = True
                try:
                    ad = card(source, base, item)
                except (ValueError, OverflowError, OSError, TypeError):
                    logging.warning('%s: пропущена некорректная карточка', source)
                    continue
                if ad and ad.key not in seen:
                    seen.add(ad.key)
                    yield ad
    except (ValueError, RecursionError):
        logging.error('%s: не удалось разобрать JSON выдачи', source)
        return
    if not found_json:
        logging.error('%s: JSON не найден в __NEXT_DATA__ и других script. Проверьте страницу и доступ к сайту.', source)
    elif not found_cards:
        logging.error('%s: JSON найден, но нет объявлений с названием, ценой и ссылкой.', source)
