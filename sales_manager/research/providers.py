"""Bounded source adapters. Search output is evidence, never invented demand."""
import atexit
import json
import math
import re
import ssl
import threading
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from dataclasses import asdict, dataclass, field
from urllib.parse import quote, urlencode, urljoin, urlsplit

import httpx

from .normalization import COUNTRY_CODES, COUNTRY_QIDS, osm_filters
from .geography import COUNTRY_ENGLISH, COUNTRY_LANGUAGES, COUNTRY_NAMES, REGIONS, canonical_countries
from .safe_http import USER_AGENT, FetchError
from .statistics import EUROSTAT_SERIES, STATISTICS_SOURCES
from .public_sources import source_urls
from .trade_reference import reporter_codes, commodity_code
from .localized_market import local_product_name

KEYED_PROVIDERS = {'tavily': 'Tavily', 'serper': 'Serper', 'exa': 'Exa',
                   'firecrawl': 'Firecrawl', 'jina': 'Jina Search'}
ANONYMOUS_KEYED_PROVIDERS = frozenset({'exa', 'firecrawl'})
EXA_PUBLIC_SEARCH = 'https://mcp.exa.ai/mcp'
KEYLESS_PROVIDERS = {'overpass': 'OpenStreetMap / Overpass', 'gdelt': 'GDELT',
                     'wikidata': 'Wikidata', 'mediawiki': 'Wikipedia / MediaWiki', 'rss': 'RSS',
                     'catalog': 'Публичные каталоги', 'procurement': 'Публикации закупок',
                     'ted': 'TED — закупки ЕС',
                     'comtrade': 'UN Comtrade — импорт товаров', 'eurostat': 'Eurostat — расходы домохозяйств'}
NO_SOURCES_MESSAGE = 'Сейчас нет доступных источников поиска.'
OVERPASS_URL = 'https://maps.mail.ru/osm/tools/overpass/api/interpreter'
OVERPASS_ENDPOINTS = (OVERPASS_URL, 'https://overpass-api.de/api/interpreter',
                      'https://overpass.private.coffee/api/interpreter')
OVERPASS_HOSTS = frozenset(urlsplit(url).hostname for url in OVERPASS_ENDPOINTS)

class ProviderError(RuntimeError):
    status = 'Недоступен'
    def __init__(self, message, status=None, retry_after=120):
        super().__init__(message)
        self.status = status or type(self).status
        self.retry_after = retry_after

class NoSourcesError(ProviderError):
    def __init__(self, reason=''):
        super().__init__(reason or NO_SOURCES_MESSAGE)

class MissingKeyError(ProviderError):
    status = 'Нет ключа'

class InvalidKeyError(ProviderError):
    status = 'Неверный ключ'

class QuotaError(ProviderError):
    status = 'Квота закончилась'

class TransientProviderError(ProviderError):
    """A request can be repeated after the provider cooldown."""

class RateLimitError(TransientProviderError):
    status = 'Временное ограничение'

class InvalidResponseError(ProviderError):
    pass


class CertificateProviderError(ProviderError):
    pass

def retry_seconds(value, default=60):
    try:
        return max(1, float(value))
    except (TypeError, ValueError):
        try:
            return max(1, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return default

def check_response(status, data, headers=None):
    """Never log a provider body: it may echo credentials or the request."""
    headers = headers or {}
    body = json.dumps(data, ensure_ascii=False).casefold() if data else ''
    quota = any(word in body for word in ('quota_exceeded', 'insufficient credits', 'not enough credits',
                 'no credits remaining', 'credits exhausted', 'quota exhausted', 'usage limit exceeded',
                 'monthly limit', 'credit balance', 'run out of credits'))
    if status in (402, 432, 433) or (status >= 400 and quota):
        raise QuotaError('Бесплатный лимит исчерпан. Продолжаем поиск через другие источники.', retry_after=86400)
    if status == 401:
        raise InvalidKeyError('Ключ неверный или отозван. Замените его в настройках.', retry_after=86400)
    if status == 429:
        delay = retry_seconds(headers.get('retry-after') or headers.get('Retry-After'))
        raise RateLimitError('Временное ограничение запросов. Источник отложен; используем другие.', retry_after=delay)
    if status == 403:
        if any(word in body for word in ('invalid api key', 'invalid_api_key', 'unauthorized api key')):
            raise InvalidKeyError('Ключ неверный или отозван. Замените его в настройках.', retry_after=86400)
        raise ProviderError('Доступ запрещён. Проверьте права ключа и ограничения сервиса.')
    if status >= 500:
        raise TransientProviderError('Сервер временно недоступен. Найденное сохранено; используем другие источники.')
    if status >= 400:
        raise ProviderError('Источник отклонил запрос. Проверьте настройки подключения.')
    error = data.get('error') if isinstance(data, dict) else None
    if error:
        code = error.get('code', '') if isinstance(error, dict) else str(error)
        if code in ('ratelimited', 'maxlag'):
            raise RateLimitError('Источник временно ограничил запросы.', retry_after=60)
        raise InvalidResponseError('Источник вернул ошибку вместо результатов.')

def rows(data, key):
    value = data.get(key)
    if not isinstance(value, list):
        raise InvalidResponseError('Некорректный ответ: отсутствует список результатов.')
    return value

@dataclass
class SearchResult:
    url: str
    title: str = ''
    snippet: str = ''
    country: str = ''
    published_at: str = ''
    metadata: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)

_http_client = None
_public_http_client = None
_http_client_lock = threading.Lock()


def _provider_client(*, public_search=False):
    global _http_client, _public_http_client
    with _http_client_lock:
        existing = _public_http_client if public_search else _http_client
        if existing is not None:
            return existing
        try:
            import truststore
            context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except ImportError:
            context = ssl.create_default_context()
        client = httpx.Client(timeout=httpx.Timeout(30, connect=10, pool=5),
                              limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
                              follow_redirects=False, verify=context, trust_env=public_search,
                              headers={'User-Agent': USER_AGENT})
        if public_search:
            _public_http_client = client
        else:
            _http_client = client
        return client


@atexit.register
def close_provider_http():
    cancel_provider_http()


def cancel_provider_http():
    """Interrupt the active provider connection when the user cancels research."""
    global _http_client, _public_http_client
    with _http_client_lock:
        clients = _http_client, _public_http_client
        _http_client = _public_http_client = None
    for client in (item for item in clients if item is not None):
        try:
            client.close()
        except Exception:
            pass


def _event_stream_response(data, response_id):
    for event in re.split(r'\r?\n\r?\n', data.decode('utf-8')):
        fields = [line[5:].lstrip() for line in event.splitlines() if line.startswith('data:')]
        if fields:
            message = json.loads('\n'.join(fields))
            if isinstance(message, dict) and message.get('id') == response_id:
                return message
    return None


def json_http(method, url, **kwargs):
    """Only fixed provider endpoints are passed here; page URLs use SafeFetcher."""
    try:
        # Use the configured network route for the credential-free public
        # Exa service. Protected provider calls retain the dedicated client.
        public_search = url == EXA_PUBLIC_SEARCH
        client = _provider_client(public_search=True) if public_search else _provider_client()
        with client.stream(method, url, **kwargs) as response:
            if (response.status_code in (401, 403) and url.startswith('https://api.firecrawl.dev/')
                    and not kwargs.get('headers', {}).get('Authorization')):
                raise MissingKeyError('Firecrawl не разрешает поиск без ключа с этого IP. Используйте другие открытые источники.')
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > 6_000_000:
                    raise ProviderError('Ответ источника превышает допустимый размер.')
            try:
                if public_search and response.headers.get('content-type', '').startswith('text/event-stream'):
                    value = _event_stream_response(data, kwargs.get('json', {}).get('id'))
                else:
                    value = json.loads(data)
            except (ValueError, UnicodeError) as exc:
                check_response(response.status_code, {}, response.headers)
                raise InvalidResponseError('Источник вернул некорректный JSON; данные не добавлены.') from exc
            check_response(response.status_code, {} if public_search else value, response.headers)
            if not isinstance(value, dict):
                raise InvalidResponseError('Неожиданный формат ответа источника.')
            return value
    except httpx.HTTPError as exc:
        cause = exc
        seen = set()
        while cause is not None and id(cause) not in seen:
            if isinstance(cause, ssl.SSLCertVerificationError):
                raise CertificateProviderError('Источник не прошёл проверку сертификата TLS.') from exc
            seen.add(id(cause))
            cause = cause.__cause__ or cause.__context__
        message = ('Превышено время ответа источника.' if isinstance(exc, httpx.TimeoutException)
                   else 'Сетевое соединение с источником не установлено.')
        raise TransientProviderError(message, retry_after=2) from exc

class ExaProvider:
    name = 'exa'

    def __init__(self, key, request=json_http):
        self.key, self.request = key, request

    def search(self, query, country, limit=10):
        if not self.key:
            return self._public_search(query, country, limit)
        data = self.request('POST', 'https://api.exa.ai/search',
                            headers={'x-api-key': self.key},
                            json={'query': query, 'type': 'lite', 'numResults': min(limit, 10),
                                  **({'userLocation': COUNTRY_CODES[country]} if country in COUNTRY_CODES else {}),
                                  'contents': {'text': {'maxCharacters': 5000}}})
        return [SearchResult(r['url'], r.get('title', ''), r.get('text', '')[:5000], country,
                             r.get('publishedDate', ''), {'provider': self.name})
                for r in rows(data, 'results') if isinstance(r, dict) and r.get('url')]

    def _public_search(self, query, country, limit):
        # Exa's hosted web search has a separate anonymous quota. Keep
        # credentials, paid tools, and metered API endpoints out of this call.
        limit = max(1, min(limit, 5))
        data = self.request('POST', EXA_PUBLIC_SEARCH, headers={'Accept': 'application/json, text/event-stream'},
                            json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                  'params': {'name': 'web_search_exa',
                                             'arguments': {'query': query, 'numResults': limit}}})
        result = data.get('result')
        content = result.get('content') if isinstance(result, dict) else None
        if not isinstance(content, list) or result.get('isError'):
            error = data.get('error')
            message = ' '.join(item.get('text', '') for item in (content if isinstance(content, list) else ())
                               if isinstance(item, dict) and isinstance(item.get('text'), str))
            if isinstance(error, dict):
                message += ' ' + str(error.get('message', ''))
            if re.search(r'\brate\s+limit|\b429\b|\bquota\b', message, re.I):
                raise RateLimitError('Бесплатный лимит Exa временно исчерпан.', retry_after=60)
            raise InvalidResponseError('Бесплатный поиск Exa не вернул поисковую выдачу.')
        found = []
        seen = set()
        for item in content:
            if not isinstance(item, dict) or item.get('type') != 'text' or not isinstance(item.get('text'), str):
                continue
            for block in re.split(r'\n\s*---\s*\n(?=\s*Title:\s)', item['text'].strip()):
                match = re.match(r'^Title:[ \t]*(?P<title>[^\r\n]*)\r?\nURL:[ \t]*(?P<url>https?://\S+)'
                                 r'(?:\r?\nPublished:[ \t]*(?P<date>[^\r\n]*))?', block)
                if not match or match['url'] in seen:
                    continue
                seen.add(match['url'])
                date = match['date'] or ''
                snippet = block.partition('Highlights:')[2].strip()
                found.append(SearchResult(match['url'], match['title'].strip(), snippet[:5000], country,
                                          date if re.match(r'^20\d\d-\d\d-\d\d', date) else '',
                                          {'provider': self.name}))
                if len(found) == limit:
                    return found
        return found

class FirecrawlProvider:
    name = 'firecrawl'

    def __init__(self, key='', request=json_http):
        self.key, self.request = key, request

    def search(self, query, country, limit=10):
        kwargs = {'json': {'query': query, 'limit': min(limit, 10), 'sources': ['web'],
                           'highlights': False, 'safe': True}}
        if country in COUNTRY_CODES:
            kwargs['json'].update(country=COUNTRY_CODES[country], location=country)
        # An omitted header is important: Bearer with an empty token is invalid.
        if self.key:
            kwargs['headers'] = {'Authorization': 'Bearer ' + self.key}
        data = self.request('POST', 'https://api.firecrawl.dev/v2/search', **kwargs)
        if data.get('success') is False:
            raise ProviderError('Firecrawl не выполнил запрос.')
        results = data.get('data')
        if isinstance(results, dict):
            results = results.get('web')
        if not isinstance(results, list):
            raise InvalidResponseError('Firecrawl вернул некорректный список результатов.')
        return [SearchResult(r['url'], r.get('title', ''), r.get('description', '')[:5000], country,
                             r.get('date', ''), {'provider': self.name})
                for r in results if isinstance(r, dict) and r.get('url')]

class GDELTProvider:
    name = 'gdelt'
    # DOC 2.0 searches machine-translated English articles. Russian query
    # words combined with AND yielded almost no matching publications.
    # https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
    TOPICS = {
        'электроника': 'electronics OR smartphones OR laptops',
        'потребительская электроника и гаджеты': 'electronics OR smartphones OR laptops',
        'серверное, сетевое и it-оборудование': 'servers OR networking OR "data storage"',
        'бытовая техника': 'appliances OR refrigerators OR "vacuum cleaners"',
        'электрика и освещение': 'lighting OR cables',
        'строительные материалы': 'cement OR bricks OR insulation',
        'отделка и ремонт': 'paint OR tiles OR laminate',
        'сантехника': 'plumbing OR pumps OR radiators',
        'инструменты': 'tools OR drills', 'металлоизделия': 'steel OR bearings',
        'промышленное оборудование': 'machinery OR compressors',
        'автотовары': 'tires OR "auto parts"', 'транспорт и склад': 'bicycles OR scooters',
        'мебель': 'furniture OR chairs OR mattresses',
        'дом и кухня': 'tableware OR bedding', 'одежда и текстиль': 'clothing OR footwear',
        'детские товары': 'toys OR strollers', 'спорт и отдых': 'sports OR fitness',
        'канцелярия и офис': 'stationery OR paper', 'упаковка': 'packaging OR cardboard',
        'клининг и гигиена': 'detergents OR hygiene',
        'косметика и уход': 'cosmetics OR perfume', 'украшения': 'jewelry OR watches',
        'продукты питания': 'food OR coffee OR milk',
        'сельское хозяйство': 'seeds OR greenhouses', 'зоотовары': '"pet food"',
        'торговое оборудование': '"retail equipment"',
        'общественное питание': '"kitchen equipment"',
        'полиграфия и творчество': 'books OR printing',
        'энергосбережение': '"solar panels" OR insulation',
    }
    GOODS = {'смартфон': 'smartphones', 'ноутбук': 'laptops', 'кофе': 'coffee',
             'офисное кресло': '"office chairs"', 'картонная коробка': '"cardboard boxes"',
             'бумажное полотенце': '"paper towels"',
             'мука': 'flour', 'сахар': 'sugar', 'мотоцикл': 'motorcycle OR motorcycles',
             'холодильник': 'refrigerator OR refrigerators', 'стиральная машина': '"washing machines"',
             'аэрогриль': '"air fryers"', 'велосипед': 'bicycle OR bicycles',
             'цемент': 'cement', 'мёд': 'honey', 'мед': 'honey',
             'пылесос': '"vacuum cleaners"', 'молоко': 'milk', 'сыр': 'cheese',
             'чай': 'tea', 'мебель': 'furniture', 'одежда': 'clothing', 'обувь': 'footwear',
             'криостат': 'cryostat OR cryostats', 'гироскоп': 'gyroscope OR gyroscopes',
             'оптический гироскоп': '"optical gyroscope" OR "optical gyroscopes"',
             'волоконно-оптический гироскоп': '"fiber optic gyroscope" OR "fiber optic gyroscopes"'}
    GOODS_ALIASES = {'криостаты': 'криостат', 'гироскопы': 'гироскоп'}
    MARKET_NAMES = {name: f'"{english}"' for name, english in COUNTRY_ENGLISH.items()}
    MARKET_NAMES.update({name: f'{region.english} OR {region.demonym}' for name, region in REGIONS.items()})

    def __init__(self, request=json_http):
        self.request = request

    @classmethod
    def product_topic(cls, name):
        from .normalization import (normalize_product, clean_text, MARKET_ALIASES,
                                    ALIASES, SHORT_PRODUCT_FORMS, UNSAFE)
        value = clean_text(name)
        if UNSAFE.search(value):
            return ''
        # Market aliases contain model-independent types outside the initial
        # catalogue (e.g. motorcycles). Reuse those mappings for buyer queries.
        kind = next((label for label, pattern in MARKET_ALIASES.items()
                     if re.fullmatch(pattern, value)), '')
        if not kind:
            try:
                kind = normalize_product(name)
            except ValueError:
                return ''
        kind = cls.GOODS_ALIASES.get(kind, kind)
        if known := cls.GOODS.get(kind):
            return known
        # Use only complete literal aliases from the existing vocabulary;
        # never send a Russian regex or an unverified machine translation.
        terms = []
        patterns = [*ALIASES.get(kind, ()), MARKET_ALIASES.get(kind, ''),
                    SHORT_PRODUCT_FORMS.get(kind, '')]
        for pattern in patterns:
            # Nested alternatives can be only part of a larger expression.
            # Do not mistake such a fragment for an independent product name.
            if any(char in pattern for char in '()[]'):
                continue
            for alias in pattern.split('|'):
                if not re.fullmatch(r'[a-z]+(?:[ -][a-z]+)*(?:s\?)?', alias):
                    continue
                if alias.endswith('s?'):
                    terms.extend((alias[:-2], alias[:-1]))
                else:
                    terms.append(alias)
        return ' OR '.join(f'"{term}"' if ' ' in term else term
                           for term in dict.fromkeys(terms))

    @classmethod
    def topic_for(cls, query):
        from .normalization import clean_text, product_candidates
        original = clean_text(query)
        for category, words in cls.TOPICS.items():
            if original == category or original.startswith(category + ' '):
                return words
        if not original:
            return ''
        if topic := cls.product_topic(query):
            return topic
        candidates = product_candidates(original)
        known = [word for product, word in cls.GOODS.items() if product in candidates]
        if len(known) == 1:
            return known[0]
        if re.fullmatch(r'[a-z0-9 -]{3,100}', original) and re.search(r'[a-z]{3}', original):
            return '"' + original + '"'
        return ''

    def search(self, query, country, limit=10, *, countries=()):
        return self._search_documents(query, country, limit, countries=countries)

    def buyer_search(self, query, country, limit=10):
        # Market-growth articles and candidate-company discovery are different
        # research tasks, even when they use the same public article index.
        return self._search_documents(query, country, limit, companies=True)

    def _search_documents(self, query, country, limit, *, countries=(), companies=False):
        # The DOC index searches English translations of the monitored languages.
        topic = self.topic_for(query)
        if not topic:
            return []
        markets = [self.MARKET_NAMES[name] for name in dict.fromkeys(countries or (country,))
                   if name in self.MARKET_NAMES]
        intent = ('(manufacturers OR distributors OR wholesalers OR suppliers OR procurement OR buyers OR factories)'
                  if companies else '(demand OR sales OR purchases OR orders)')
        query = '(' + topic + ') ' + intent
        if markets:
            query += ' (' + ' OR '.join(markets) + ')'
        data = self.request('GET', 'https://api.gdeltproject.org/api/v2/doc/doc',
                            params={'query': query, 'mode': 'ArtList', 'format': 'json',
                                    'timespan': '3months', 'maxrecords': min(limit, 30), 'sort': 'DateDesc'})
        return [SearchResult(r['url'], r.get('title', ''), r.get('title', ''), country,
                             r.get('seendate', ''), {'provider': self.name, 'source_country': r.get('sourcecountry', ''),
                                                     'language': r.get('language', '')})
                for r in rows(data, 'articles') if isinstance(r, dict) and r.get('url')]

def overpass_elements(data):
    if data.get('remark'):
        raise TransientProviderError('Overpass прервал исследование: сервер перегружен или превышен лимит.')
    return rows(data, 'elements')


class OverpassProvider:
    name = 'overpass'

    def __init__(self, request=json_http, *, retry_at=None, use_get=False):
        self.request = request
        self._retry_at = {} if retry_at is None else retry_at
        self.use_get = use_get
        self._centres = {}

    def search(self, query, country, limit=10):
        return self.discover(query, country, limit=limit)

    def discover(self, query, country, limit=10, *, channel='primary'):
        from .normalization import clean_text
        filters = osm_filters(query)
        code = COUNTRY_CODES.get(country)
        if not code:
            return []
        # Map roles are language-neutral. When no exact tag is available,
        # search descriptions and names of mapped businesses for the item.
        text = clean_text(query)
        terms = [word for word in re.findall(r'[^\W\d_]+', text)
                 if len(word) >= 3 and word not in {'для', 'the', 'and', 'with', 'industrial', 'оборудование'}]
        fields = ('name', 'description', 'product')
        if channel in ('related', 'wholesale'):
            if channel == 'related':
                filters = filters[1:]
                keys = ('craft', 'industrial')
            else:
                filters = []
                keys = ('office', 'wholesale', 'industrial')
        else:
            filters = filters if channel == 'national' else filters[:1]
            keys = ('shop', 'craft', 'industrial')
        if filters:
            choices = [f'["{key}"="{value}"]["name"]' for key, value in filters]
        elif terms:
            term = terms[-1] if len(terms[-1]) >= 4 else terms[0]
            term = term.removesuffix('s') if term.isascii() and len(term) > 4 else term
            if re.search(r'[а-я]', term) and len(term) > 4:
                term = term[:-1]
            pattern = json.dumps(term, ensure_ascii=False)
            choices = [f'["{key}"]["{field}"~{pattern},i]["name"]'
                       for key in keys for field in fields[:2]]
            choices.append(f'["product"~{pattern},i]["name"]')
        else:
            return []
        area = f'area["ISO3166-1"="{code}"]["admin_level"="2"]->.a;'
        if self.use_get and channel != 'national':
            if code not in self._centres:
                query = f'[out:json][timeout:6];rel["ISO3166-1"="{code}"]["admin_level"="2"];node(r:"admin_centre");out 2;'
                try:
                    elements = self._elements(query, mirrors=1)
                except TransientProviderError:
                    elements = []
                self._centres[code] = next(((row['lat'], row['lon'], row.get('tags', {}).get('name', ''))
                                            for row in elements if isinstance(row.get('lat'), (int, float))
                                            and isinstance(row.get('lon'), (int, float))), None)
            if centre := self._centres[code]:
                lat, lon, city = centre
                margin = .10 if channel == 'primary' else .17
                west_east = margin / max(.3, math.cos(math.radians(lat)))
                bounds = f'{lat-margin:.3f},{lon-west_east:.3f},{lat+margin:.3f},{lon+west_east:.3f}'
                body = ''.join(f'nwr({bounds}){choice};' for choice in choices)
                return self._run_statement(f'[out:json][timeout:6];({body});out tags {min(limit, 30)};',
                                           country, city=city, mirrors=2)
        body = ''.join(f'nwr{choice}(area.a);' for choice in choices)
        return self._run_statement(f'[out:json][timeout:7];{area}({body});out tags {min(limit, 30)};',
                                   country, mirrors=2 if self.use_get else None)

    def probe(self):
        return self._run_statement('[out:json][timeout:8];node(55.750,37.610,55.752,37.612)[shop];out tags 3;',
                                   'Россия', mirrors=2)

    def _elements(self, statement, mirrors=None):
        error = None
        available = [endpoint for endpoint in OVERPASS_ENDPOINTS if self._retry_at.get(endpoint, 0) <= time.monotonic()]
        for endpoint in available[:mirrors]:
            if self._retry_at.get(endpoint, 0) > time.monotonic():
                continue
            try:
                if self.use_get:
                    data = self.request('GET', endpoint, params={'data': statement})
                else:
                    data = self.request('POST', endpoint, data={'data': statement})
                return overpass_elements(data)
            except ProviderError as exc:
                error = exc
                delay = min(4, exc.retry_after) if self.use_get and isinstance(exc, TransientProviderError) and not isinstance(exc, RateLimitError) else exc.retry_after
                self._retry_at[endpoint] = time.monotonic() + max(2, delay)
        else:
            if error is not None:
                raise error
            raise RateLimitError('Зеркала Overpass временно недоступны.')

    def _run_statement(self, statement, country, *, city='', mirrors=None):
        elements = self._elements(statement, mirrors)
        results = []
        for row in elements:
            tags = row.get('tags', {})
            if not tags.get('name') or row.get('type') not in ('node', 'way', 'relation') or not isinstance(row.get('id'), int):
                continue
            if tags.get('disused') == 'yes' or tags.get('opening_hours') == 'closed':
                continue
            if tags.get('addr:country') and tags['addr:country'].upper() != COUNTRY_CODES.get(country):
                continue
            source_url = f'https://www.openstreetmap.org/{row["type"]}/{row["id"]}'
            website = tags.get('contact:website') or tags.get('website') or ''
            if website and not website.startswith(('http://', 'https://')):
                website = 'https://' + website
            emails = [tags[k] for k in ('contact:email', 'email') if tags.get(k)]
            phones = [tags[k] for k in ('contact:phone', 'phone') if tags.get(k)]
            tag_text = '; '.join(f'{k}: {v}' for k, v in tags.items())
            results.append(SearchResult(website or source_url, tags['name'], tag_text[:8000], country,
                                metadata={'provider': self.name, 'source_url': source_url,
                                                 'tags': tags, 'emails': emails, 'phones': phones,
                                                 'website': website, 'segment_verified': True, 'mapped_city': city}))
        return results

class WikidataProvider:
    name = 'wikidata'

    def __init__(self, request=json_http):
        self.request = request

    def product_labels(self, product, languages):
        """Find exact, unambiguous multilingual search hints, never buyer evidence.

        Use the existing public Wikibase API. No fuzzy matches, inferred labels,
        or language fallback labels can change the requested product. The
        caller continues to validate candidates against the original product.
        """
        from .normalization import clean_text
        term = clean_text(product).strip()
        if not term or len(term) > 160:
            return {}
        language = 'ru' if re.search(r'[а-яё]', term, re.I) else 'en'
        targets = sorted({lang for lang in languages if re.fullmatch(r'[a-z]{2,3}', lang)
                          and lang != language})
        if not targets:
            return {}
        endpoint = 'https://www.wikidata.org/w/api.php'
        data = self.request('GET', endpoint, params={'action': 'wbsearchentities',
            'search': term, 'language': language, 'type': 'item', 'limit': 20, 'format': 'json'})
        # Do not choose an exact hit from an incomplete search window.
        if data.get('search-continue') is not None:
            return {}
        ids = []
        for entry in rows(data, 'search'):
            if not isinstance(entry, dict):
                continue
            qid = entry.get('id', '')
            if isinstance(qid, str) and re.fullmatch(r'Q[1-9]\d*', qid):
                ids.append(qid)
        ids = list(dict.fromkeys(ids))
        if not ids:
            return {}
        records = self.request('GET', endpoint, params={'action': 'wbgetentities',
            'ids': '|'.join(ids), 'props': 'labels|aliases',
            'languages': '|'.join([language, *targets]), 'format': 'json'})
        entities = records.get('entities')
        if not isinstance(entities, dict):
            raise InvalidResponseError('Wikidata вернула некорректные названия товаров.')
        def label(entry, lang):
            if (isinstance(entry, dict) and entry.get('language') == lang
                    and isinstance(entry.get('value'), str)):
                return entry['value'].strip()
            return ''
        exact = []
        for qid in ids:
            entity = entities.get(qid)
            if not isinstance(entity, dict) or entity.get('missing') is not None:
                continue
            labels = entity.get('labels', {})
            aliases = entity.get('aliases', {})
            if not isinstance(labels, dict) or not isinstance(aliases, dict):
                continue
            values = [label(labels.get(language), language)]
            alternatives = aliases.get(language, [])
            if isinstance(alternatives, list):
                values.extend(label(entry, language) for entry in alternatives)
            if term in {clean_text(value) for value in values}:
                exact.append((qid, labels))
        if len(exact) != 1:
            return {}
        qid, labels = exact[0]
        return {lang: {'name': name, 'source': 'https://www.wikidata.org/wiki/' + qid}
                for lang in targets if (name := label(labels.get(lang), lang))
                and len(name) <= 160 and not any(ord(ch) < 32 for ch in name)}

    def search(self, query, country, limit=10):
        qid = COUNTRY_QIDS.get(country)
        term = re.sub(r'["{}:|]', ' ', query).strip()[:150]
        if not term:
            return []
        language = COUNTRY_LANGUAGES.get(country, 'en')
        geography = f'haswbstatement:P17={qid}' if qid else f'"{COUNTRY_NAMES.get(country, (country,))[-1]}"'
        # Search statements, then read the actual official-website/country claims.
        data = self.request('GET', 'https://www.wikidata.org/w/api.php',
                            params={'action': 'query', 'list': 'search', 'srnamespace': 0,
                                    'srsearch': f'{term} {geography} haswbstatement:P856',
                                    'srlimit': min(limit, 10), 'format': 'json'})
        if data.get('error'):
            raise ProviderError('Wikidata не выполнил поиск.')
        ids = [r.get('title', '') for r in rows(data.get('query', {}), 'search') if re.fullmatch(r'Q\d+', r.get('title', ''))]
        if not ids:
            return []
        records = self.request('GET', 'https://www.wikidata.org/w/api.php',
                               params={'action': 'wbgetentities', 'ids': '|'.join(ids),
                                       'props': 'labels|descriptions|claims', 'languages': '|'.join(dict.fromkeys([language, 'ru', 'en'])), 'format': 'json'})
        result = []
        if not isinstance(records.get('entities'), dict):
            raise InvalidResponseError('Wikidata вернула некорректные сведения об организациях.')
        for entity in records['entities'].values():
            claims = entity.get('claims', {})
            values = lambda prop: [x.get('mainsnak', {}).get('datavalue', {}).get('value') for x in claims.get(prop, []) if x.get('rank') != 'deprecated']
            countries = values('P17')
            if qid and not any(isinstance(c, dict) and c.get('id') == qid for c in countries):
                continue
            sites = [x for x in values('P856') if isinstance(x, str) and x.startswith(('http://', 'https://'))]
            if not sites:
                continue
            labels, descs = entity.get('labels', {}), entity.get('descriptions', {})
            label = (labels.get(language) or labels.get('ru') or labels.get('en') or {}).get('value', entity['id'])
            description = (descs.get(language) or descs.get('ru') or descs.get('en') or {}).get('value', '')
            result.append(SearchResult(sites[0], label, description, country, metadata={
                'provider': self.name, 'source_url': 'https://www.wikidata.org/wiki/' + entity['id'],
                'website': sites[0], 'entity_id': entity['id'], 'country_verified': bool(qid)}))
        return result


class TavilyProvider:
    name = 'tavily'
    def __init__(self, key, request=json_http):
        self.key, self.request = key, request

    def search(self, query, country, limit=10):
        if not self.key:
            raise MissingKeyError('Добавьте API-ключ Tavily в настройках.')
        data = self.request('POST', 'https://api.tavily.com/search',
            headers={'Authorization': 'Bearer ' + self.key},
            json={'query': query, 'search_depth': 'basic', 'auto_parameters': False,
                  'max_results': max(1, min(limit, 10)), 'include_answer': False,
                  'include_raw_content': False, 'include_images': False, 'include_usage': True})
        return [SearchResult(r['url'], r.get('title', ''), str(r.get('content', ''))[:5000], country,
                             r.get('published_date', ''), {'provider': self.name})
                for r in rows(data, 'results') if isinstance(r, dict) and r.get('url')]


class SerperProvider:
    name = 'serper'
    def __init__(self, key, request=json_http):
        self.key, self.request = key, request

    def search(self, query, country, limit=10):
        if not self.key:
            raise MissingKeyError('Добавьте API-ключ Serper в настройках.')
        data = self.request('POST', 'https://google.serper.dev/search',
            headers={'X-API-KEY': self.key}, json={'q': query,
                **({'gl': COUNTRY_CODES[country].lower(), 'hl': COUNTRY_LANGUAGES[country]}
                   if country in COUNTRY_CODES else {}), 'num': max(1, min(limit, 10))})
        return [SearchResult(r['link'], r.get('title', ''), str(r.get('snippet', ''))[:5000], country,
                             r.get('date', ''), {'provider': self.name})
                for r in rows(data, 'organic') if isinstance(r, dict) and r.get('link')]


class JinaProvider:
    name = 'jina'
    def __init__(self, key, request=json_http):
        self.key, self.request = key, request

    def search(self, query, country, limit=10):
        if not self.key:
            raise MissingKeyError('Jina Search требует API-ключ. Добавьте его в настройках.')
        data = self.request('GET', 'https://s.jina.ai/' + quote(query, safe=''),
            headers={'Authorization': 'Bearer ' + self.key, 'Accept': 'application/json',
                     'X-Respond-With': 'no-content', 'X-Retain-Images': 'none'},
            params={'num': max(1, min(limit, 10))})
        return [SearchResult(r['url'], r.get('title', ''), str(r.get('description', ''))[:5000], country,
                             metadata={'provider': self.name})
                for r in rows(data, 'data')[:limit] if isinstance(r, dict) and r.get('url')]


class MediaWikiProvider:
    name = 'mediawiki'
    def __init__(self, request=json_http):
        self.request = request

    def search(self, query, country, limit=10):
        # Batch extracts and links; no article HTML scraping, no Wikidata inference.
        language = COUNTRY_LANGUAGES.get(country, 'ru')
        if not re.fullmatch('[a-z]{2,3}', language):
            language = 'en'
        data = self.request('GET', f'https://{language}.wikipedia.org/w/api.php', params={
            'action': 'query', 'generator': 'search', 'gsrsearch': query,
            'gsrnamespace': 0, 'gsrlimit': max(1, min(limit, 10)),
            'prop': 'extracts|info|extlinks', 'exintro': 1, 'explaintext': 1,
            'exchars': 3000, 'inprop': 'url', 'ellimit': 30, 'format': 'json', 'maxlag': 5})
        if 'batchcomplete' not in data and 'query' not in data:
            raise InvalidResponseError('Wikipedia вернула неполный ответ.')
        pages = data.get('query', {}).get('pages', {})
        if not isinstance(pages, dict):
            raise InvalidResponseError('Wikipedia вернула некорректные страницы.')
        result = []
        for page in pages.values():
            if not isinstance(page, dict) or not page.get('fullurl'):
                continue
            # External references are leads only, never asserted to be official sites.
            external = [r.get('*', '') for r in page.get('extlinks', []) if isinstance(r, dict)]
            result.append(SearchResult(page['fullurl'], page.get('title', ''), page.get('extract', '')[:3000],
                country, metadata={'provider': self.name, 'discovery_urls': external[:20]}))
        return result


class RSSProvider:
    name = 'rss'
    # Feeds explicitly published for aggregation on /rss/ or /info/rss.
    # Source links are retained with every item; no full article is republished.
    RELEASE_140_URLS = ['https://www.retail.ru/rss/news/',
                    'https://www.retail.ru/rss/articles/',
                    'https://www.cnews.ru/inc/rss/news_top.xml',
                    'https://www.vedomosti.ru/rss/rubric/business/retail',
                    'https://www.vedomosti.ru/rss/rubric/business/industry',
                    'https://www.vedomosti.ru/rss/rubric/business/agriculture',
                    'https://www.bfm.ru/news.rss',
                    'https://www.interfax.ru/rss.asp']
    # Published aggregation interfaces: https://www.retail.ru/rss/ and
    # https://www.vedomosti.ru/info/rss. A feed remains part of RSS, not a
    # separate search engine in the source counter.
    DEFAULT_URLS = RELEASE_140_URLS + [
        'https://www.retail.ru/rss/press_releases/',
        'https://www.vedomosti.ru/rss/rubric/technology',
        'https://www.vedomosti.ru/rss/rubric/auto']
    RELEASE_139_URLS = ['https://www.retail.ru/rss/news/',
                        'https://www.retail.ru/rss/articles/',
                        'https://www.cnews.ru/inc/rss/news_top.xml',
                        'https://www.vedomosti.ru/rss/rubric/business/retail',
                        'https://www.vedomosti.ru/rss/rubric/business/industry']
    LEGACY_DEFAULT_URLS = ['https://www.cbr.ru/rss/RssPress']
    # Published news organisations. Their pages must advertise the feed; a
    # homepage or an old announcement alone is not evidence that RSS works.
    REGIONAL_DISCOVERY = {'Казахстан': ('https://www.inform.kz/',),
                          'Беларусь': ('https://interfax.by/',)}
    MARKET_FEEDS = {
        canonical_countries(('DE',))[0]: (
            'https://www.destatis.de/SiteGlobals/Functions/RSSFeed/DE/RSSNewsfeed/Aktuell.xml?nn=241288',
        ),
        'Молдова': ('https://www.moldpres.md/config/rss.php?lang=rus', 'https://agroexpert.md/rus/feed/'),
        'Таджикистан': ('https://www.stat.tj/ru/feed/',),
    }
    # Public editorial indexes with article URLs on the same site. These sites
    # publish fresh material but do not advertise a usable Russian RSS feed.
    MARKET_INDEXES = {
        canonical_countries(('DE',))[0]: (
            ('https://www.ziv-zweirad.de/marktdaten-archiv/', r'/20\d{2}/\d{2}/\d{2}/[^/]+/?'),
        ),
        'Россия': (
            ('https://mvideoeldorado.ru/ru/press-center/press-releases',
             r'/ru/press-centr/press-relizy/detail/\d+/?'),
        ),
        'Беларусь': (
            ('https://belta.by/economics/', r'/economics/view/[^/]+/?'),
            ('https://eng.belta.by/economics/', r'/economics/view/[^/]+/?'),
            ('https://www.butb.by/en/news/', r'/en/news/20\d{2}/[^/]+/?'),
        ),
        'Казахстан': (
            ('https://stat.gov.kz/ru/news/', r'/ru/news/[^/]+/?'),
            ('https://akab.kz/reports/', r'/reports/[^/]+/?'),
            ('https://kao.kz/ru/novosti/', r'/ru/novosti/\d+/?'),
        ),
        'Армения': (
            ('https://hetq.am/ru', r'/ru/article/\d+/?'),
            ('https://am.sputniknews.ru/economy/', r'/\d{8}/[^/]+\.html'),
            ('https://a1plus.am/ru/videos/business', r'/ru/article/\d+/?'),
        ),
        'Азербайджан': (
            ('https://www.stat.gov.az/news/?lang=en', r'/news/index\.php'),
        ),
        'Кыргызстан': (
            ('https://economist.kg/', r'/(?:ekonomika|biznes|rynki|agro)/20\d{2}/\d{2}/\d{2}/[^/]+/?'),
        ),
        'Молдова': (
            ('https://agroexpert.md/rus/v-moldove/', r'/rus/v-moldove/[^/]+/?'),
            ('https://agroexpert.md/rus/tseny-i-trendy/', r'/rus/tseny-i-trendy/[^/]+/?'),
        ),
        'Таджикистан': (
            ('https://www.stat.tj/ru/?' + urlencode({'s': 'товарооборот'}), r'/ru/[^/]+/?'),
        ),
        'Туркменистан': (
            ('https://business.com.tm/ru/post/a/index?Post_sort=date_added.desc&path=novosti%2Fbirja', r'/ru/post/\d+/[^/]+/?'),
            ('https://turkmenistan.gov.tm/ru/razdel/ekonomika', r'(?:/index\.php)?/ru/post/\d+/[^/]+/?'),
            ('https://oilgas.gov.tm/ru/posts/search?' + urlencode({'q': 'ГТСБТ'}), r'/ru/posts/habarlar/\d+/[^/]+/?'),
        ),
        'Узбекистан': (
            ('https://stat.uz/ru/press-tsentr/novosti-goskomstata',
             r'/ru/press-tsentr/novosti-goskomstata/\d+-[^/]+/?'),
        ),
    }
    MARKET_EXPANSION_INDEXES = {
        'Туркменистан': tuple(
            (f'https://turkmenistan.gov.tm/ru/razdel/ekonomika?page={page}', r'(?:/index\.php)?/ru/post/\d+/[^/]+/?')
            for page in (2, 3, 4, 5)
        ),
    }
    MARKET_REFERENCES = {
        'Беларусь': (
            'https://mediabrest.by/news/obschestvo/chto-belorusy-chasche-vsego-zakazyvali-na-wildberries-v-2025-godu',
            'https://rstorona.by/2026/08/20/belorusy-massovo-skupayut-tovary-s-natsionalnym-koloritom-na-wildberries-spros-vyros-v-sot-20845/',
        ),
        'Молдова': (
            'https://cned.gov.md/en/content/1611-families-replaced-old-household-appliances-new-energy-efficient-ones-first-2026-session',
            'https://www.cned.gov.md/en/content/ecovoucher-beneficiaries-save-around-20-million-lei-energy-efficient-appliances-2025',
        ),
        'Армения': (
            'https://a1plus.am/ru/article/508055', 'https://a1plus.am/ru/article/508824',
        ),
    }
    PREVIOUS_DEFAULT_URLS = ['https://www.retail.ru/rss/news/',
                             'https://www.retail.ru/rss/tovar_na_polku/']

    @classmethod
    def effective_urls(cls, urls=None):
        """Replace the previous application default, preserving custom feed lists."""
        return list(cls.DEFAULT_URLS if urls is None or urls in
                    (cls.LEGACY_DEFAULT_URLS, cls.PREVIOUS_DEFAULT_URLS,
                     cls.RELEASE_139_URLS, cls.RELEASE_140_URLS) else urls)

    def __init__(self, fetch, urls=None):
        self.fetch = fetch
        self.urls = self.effective_urls(urls)
        self._use_regional_discovery = self.urls == self.DEFAULT_URLS
        self._regional_items = {}
        self.last_errors = {}
        self.last_responded = 0
        self.last_cached = 0
        self.last_response_cached = False
        self.last_attempted = 0
        self._items = None

    def market_inputs(self, countries):
        if self._use_regional_discovery:
            for source in STATISTICS_SOURCES.values():
                if source.country in countries:
                    yield source.url, 'retail_table', source.country, ''
            for country in countries:
                for url in self.MARKET_REFERENCES.get(country, ()):
                    yield url, 'reference', country, ''
                for url in self.MARKET_FEEDS.get(country, ()):
                    yield url, 'feed', country, ''
                for url, prefix in self.MARKET_INDEXES.get(country, ()):
                    yield url, 'index', country, prefix
                for url in self.REGIONAL_DISCOVERY.get(country, ()):
                    yield url, 'seed', country, ''
            if 'Россия' not in countries:
                return
            for url in dict.fromkeys(self.urls):
                yield url, 'feed', 'Россия', ''
            return
        for url in dict.fromkeys(self.urls):
            yield url, 'feed', '', ''

    def market_expansion_inputs(self, countries):
        if self._use_regional_discovery:
            for country in countries:
                for url, prefix in self.MARKET_EXPANSION_INDEXES.get(country, ()):
                    yield url, 'index', country, prefix

    @staticmethod
    def market_entries(document, kind, prefix, country):
        from .extraction import parse_feed
        if kind == 'feed':
            return parse_feed(document['text'], document['url'], country, include_full_text=True)

        from bs4 import BeautifulSoup
        origin = urlsplit(document['url'])
        results = {}
        for link in BeautifulSoup(document['text'], 'html.parser').find_all('a', href=True):
            title = ' '.join(link.get_text(' ', strip=True).split())
            if len(title) < 20:
                continue
            try:
                url = urljoin(document['url'], link['href'])
                target = urlsplit(url)
            except ValueError:
                continue
            if (target.netloc != origin.netloc or target.scheme != origin.scheme or
                    not re.fullmatch(prefix, target.path)):
                continue
            title, published = RSSProvider._index_title(title, target.path)
            if len(title) < 20:
                continue
            previous = results.get(url)
            if previous is None or (bool(published), min(len(title), 300)) > (
                    bool(previous.published_at), len(previous.title)):
                results[url] = SearchResult(url, title[:300], country=country, published_at=published, metadata={
                    'provider': 'rss', 'feed_url': document['url'], 'source_type': 'industry_publication'})
        return list(results.values())

    @staticmethod
    def _index_title(title, path):
        # Editorial cards may place a date beside the headline. A reporting
        # date within the headline is part of the title and must be preserved.
        iso = r'(20\d{2})-(\d{2})-(\d{2})(?:\s+\d{2}:\d{2}(?::\d{2})?)?'
        local = r'(\d{2})\.(\d{2})\.(20\d{2})(?:\s+\d{2}:\d{2})?'
        for pattern, order in ((iso, (1, 2, 3)), (local, (3, 2, 1))):
            match = re.match(pattern + r'\s+', title) or re.search(r'\s+' + pattern + r'$', title)
            if match:
                return (title[:match.start()] + title[match.end():]).strip(), '-'.join(match[i] for i in order)
        path_date = re.search(r'/(20\d{2})/?(\d{2})/?(\d{2})/', path)
        return title, '-'.join(path_date.groups()) if path_date else ''

    def _load_items(self):
        """Read each configured feed once during a research pass, including failures."""
        from itertools import zip_longest
        from .extraction import parse_feed
        if self._items is not None:
            return self._items
        groups = []
        self.last_errors = {}
        self.last_responded = 0
        self.last_cached = 0
        urls = list(dict.fromkeys(self.urls))[:16]
        self.last_attempted = len(urls)
        for url in urls:
            try:
                document = self.fetch(url)
                items = parse_feed(document['text'], document['url'])
            except (FetchError, ProviderError) as exc:
                self.last_errors[url] = str(exc)
                continue
            self.last_responded += 1
            self.last_response_cached = bool(document.get('cached'))
            self.last_cached += self.last_response_cached
            callback = getattr(self, 'on_response', None)
            if callable(callback):
                callback()
            groups.append(items)
        # Interleave feeds so a large first feed cannot hide all other publishers.
        self._items = []
        seen = set()
        for batch in zip_longest(*groups):
            for item in batch:
                if item is None or item.url in seen:
                    continue
                seen.add(item.url)
                item.metadata['source_type'] = 'industry_publication'
                self._items.append(item)
        return self._items

    def discover(self, country, limit=200):
        """Discover publications broadly; demand is assessed from their article text."""
        items = list(self._load_items())
        if self._use_regional_discovery:
            seen = {item.url for item in items}
            items.extend(item for item in self._discover_regional(country) if item.url not in seen)
        if not self.last_responded:
            raise ProviderError('RSS недоступны. Проверьте адреса лент и разрешение чтения; используем другие источники.')
        if limit is not None:
            items = items[:max(0, int(limit))]
        # Country here is a search context, never proof of an article's geography.
        return [SearchResult(item.url, item.title, item.snippet, country,
                             item.published_at, dict(item.metadata)) for item in items]

    def _discover_regional(self, country):
        from .extraction import discover_feed_links, parse_feed
        if country in self._regional_items:
            return self._regional_items[country]
        items = []
        seen = set()
        for seed in self.REGIONAL_DISCOVERY.get(country, ()):
            try:
                page = self.fetch(seed)
                if urlsplit(page['url']).hostname != urlsplit(seed).hostname:
                    continue
                feeds = discover_feed_links(page['text'], page['url'], limit=2)
                for url in feeds:
                    self.last_attempted += 1
                    try:
                        document = self.fetch(url)
                        entries = parse_feed(document['text'], document['url'])
                    except (FetchError, ProviderError) as exc:
                        self.last_errors[url] = str(exc)
                        continue
                    self.last_responded += 1
                    self.last_cached += bool(document.get('cached'))
                    callback = getattr(self, 'on_response', None)
                    if callable(callback):
                        self.last_response_cached = bool(document.get('cached'))
                        callback()
                    for item in entries:
                        if item.url not in seen:
                            seen.add(item.url)
                            item.metadata['source_type'] = 'industry_publication'
                            items.append(item)
            except (FetchError, ProviderError) as exc:
                self.last_errors[seed] = str(exc)
        # Reuse the same regional editorial entry points as market research.
        # These are discovery hints only: a subsequent company task must verify
        # the organisation, its activity and its actual country.
        regional_inputs = [(url, 'feed', '') for url in self.MARKET_FEEDS.get(country, ())]
        regional_inputs.extend((url, 'index', prefix)
                               for url, prefix in self.MARKET_INDEXES.get(country, ()))
        for url, kind, prefix in regional_inputs:
            self.last_attempted += 1
            try:
                document = self.fetch(url)
                entries = self.market_entries(document, kind, prefix, country)
            except (FetchError, ProviderError) as exc:
                self.last_errors[url] = str(exc)
                continue
            self.last_responded += 1
            self.last_response_cached = bool(document.get('cached'))
            self.last_cached += self.last_response_cached
            callback = getattr(self, 'on_response', None)
            if callable(callback):
                callback()
            for item in entries:
                if item.url not in seen:
                    seen.add(item.url)
                    item.metadata['source_type'] = 'industry_publication'
                    items.append(item)
        self._regional_items[country] = items
        return items

    def search(self, query, country, limit=10):
        from .normalization import CATEGORIES, clean_text, product_candidates, normalize_product
        wanted = set(product_candidates(query))
        # A category query must also find its actual products in short RSS entries.
        category = clean_text(query)
        for label, products in CATEGORIES.items():
            if category == label or (len(category) >= 5 and category in label):
                wanted.update(products)
        normalized_wanted = {normalize_product(product) for product in wanted}
        words = [w[:max(4, len(w)-2)] if re.fullmatch(r'[а-яё]+', w) else w
                 for w in re.findall(r'[^\W\d_]+', query.casefold()) if len(w) >= 2
                 if w not in ('россия', 'контакты', 'компании', 'официальный', 'спрос', 'рынок', 'новости', 'отчет', 'сайт')]
        output = []
        for item in self.discover(country, limit=None):
            text = (item.title + ' ' + item.snippet).casefold()
            relevant = (not normalized_wanted.isdisjoint(product_candidates(text)) if normalized_wanted
                        else any(word in text for word in words))
            if relevant:
                output.append(item)
                if len(output) >= limit:
                    break
        return output[:limit]


class ComtradeProvider:
    """Small no-key official import statistics, not retail sales.

    Public preview contract: https://comtradeplus.un.org/en/api-docs.
    Commodity codes follow UNSD HS headings; precise groups only.
    Only exact known headings are queried; optional discovery uses the official
    HS reference and exact civilian product aliases. Additional reporters use official reference data.
    """
    name = 'comtrade'
    ENDPOINT = 'https://comtradeapi.un.org/public/v1/preview/C/A/HS'
    REPORTERS = {name: region.comtrade for name, region in REGIONS.items()}
    REPORTER_REFERENCE = "https://comtradeapi.un.org/files/v1/app/reference/Reporters.json"
    COMMODITY_REFERENCE = "https://comtradeapi.un.org/files/v1/app/reference/HS.json"
    # UNSD HS headings 1101 (wheat or meslin flour) and 1701 (solid cane/beet sugar).
    # Do not silently map all flour types to wheat flour.
    GOODS = {'смартфон': '851713', 'кофе': '0901', 'чай': '0902',
             'пшеничная мука': '1101', 'сахар': '1701'}

    def __init__(self, request=json_http, year=None):
        self.request = request
        self.year = str(year if year is not None else datetime.now(timezone.utc).year - 1)
        self._commodity_reference = None
        self._reporter_codes = None
        self._reference_lock = threading.Lock()

    @classmethod
    def commodity(cls, query):
        from .normalization import normalize_product
        from .normalization import clean_text
        exact = clean_text(query).strip()
        if exact in cls.GOODS:
            return exact, cls.GOODS[exact]
        canonical = normalize_product(query)
        if canonical in cls.GOODS:
            return canonical, cls.GOODS[canonical]
        return None

    def _reference_commodity(self, query):
        # Accept a validated product type outside the seed catalogue. A query
        # still requires one exact official heading; neither a fuzzy label nor
        # a broad HS chapter can become a measurement for the specific good.
        from .normalization import ALIASES, clean_text, market_product_kind
        product = market_product_kind(query)
        if not product:
            return None
        exact = clean_text(query).strip()
        labels = {exact} if re.fullmatch(r'[a-z][a-z ,;()/-]+', exact) else set()
        if term := local_product_name(product, 'en'):
            labels.add(term)
        # Select literal English forms only, not regular expression guesses.
        for alias in ALIASES.get(product, ()):
            if re.fullmatch(r'[a-z][a-z -]+s\?', alias):
                labels.update((alias[:-2], alias[:-1]))
            elif re.fullmatch(r'[a-z][a-z -]+', alias):
                labels.add(alias)
        if not labels:
            # Reuse the public label lookup and normal request cache. Ambiguous
            # terms simply yield no trade data; never guess a code.
            try:
                hint = WikidataProvider(self.request).product_labels(product, ('en',)).get('en')
            except ProviderError:
                # A failed label lookup must not disable UN Comtrade itself.
                hint = None
            if hint:
                labels.add(hint['name'])
        if not labels:
            return None
        with self._reference_lock:
            if self._commodity_reference is None:
                reference = self.request('GET', self.COMMODITY_REFERENCE)
                self._commodity_reference = rows(reference, 'results')
            code = commodity_code(self._commodity_reference, labels)
        return (product, code) if code else None

    @staticmethod
    def _positive(value):
        return (type(value) in (int, float) and math.isfinite(value) and value > 0)

    def search(self, query, country, limit=10):
        return self.market_search(query, [country], limit=limit)

    def market_search(self, query, countries, limit=10, *, discover_hs=False):
        goods = self.commodity(query) or (self._reference_commodity(query) if discover_hs else None)
        if not goods:
            return []
        selected = canonical_countries(countries, preserve_order=True)
        resolved = {country: self.REPORTERS[country] for country in selected if country in self.REPORTERS}
        missing = [country for country in selected if country not in resolved]
        if missing:
            with self._reference_lock:
                if self._reporter_codes is None:
                    reference = self.request('GET', self.REPORTER_REFERENCE)
                    self._reporter_codes = reporter_codes(rows(reference, 'results'), self.year)
                codes = self._reporter_codes
            resolved.update({country: codes[COUNTRY_CODES[country]] for country in missing
                             if COUNTRY_CODES[country] in codes})
        markets = {str(code): country for country, code in resolved.items()}
        if not markets:
            return []
        product, code = goods
        reporters = int(next(iter(markets))) if len(markets) == 1 else ','.join(markets)
        params = {'reporterCode': reporters, 'period': self.year, 'partnerCode': 0,
                  'cmdCode': code, 'flowCode': 'M', 'maxRecords': min(max(limit, 1), 30)}
        data = self.request('GET', self.ENDPOINT, params=params)
        if data.get('error'):
            raise InvalidResponseError('UN Comtrade вернул ошибку вместо статистики.')
        output = []
        source_url = self.ENDPOINT + '?' + urlencode(params)
        for row in rows(data, 'data'):
            if not isinstance(row, dict):
                raise InvalidResponseError('UN Comtrade вернул некорректную запись статистики.')
            country = markets.get(str(row.get('reporterCode')))
            if (country is None
                    or str(row.get('period')) != self.year
                    or str(row.get('cmdCode')) != code
                    or row.get('flowCode') != 'M'
                    or str(row.get('partnerCode')) != '0'):
                continue
            if (str(row.get('partner2Code', 0)) != '0' or str(row.get('motCode', 0)) != '0'
                    or row.get('customsCode', 'C00') != 'C00'):
                continue
            measurements = []
            for field, unit in (('primaryValue', 'USD'), ('netWgt', 'kg')):
                value = row.get(field)
                if not self._positive(value):
                    continue
                # Do not substitute arbitrary quantity units or call imports sales.
                excerpt = f'Импорт товара «{product}» в {country} за {self.year}: {value} {unit}.'
                measurements.append({'product': product, 'metric': 'imports', 'value': value,
                    'unit': unit, 'period': self.year, 'country': country, 'published_at': '',
                    'source_url': source_url, 'excerpt': excerpt})
            if measurements:
                snippet = ' '.join(m['excerpt'] for m in measurements)
                evidence_url = self.ENDPOINT + '?' + urlencode({**params, 'reporterCode': resolved[country]})
                for measurement in measurements:
                    measurement['source_url'] = evidence_url
                output.append(SearchResult(evidence_url, f'UN Comtrade: импорт {product}, {country}, {self.year}',
                    snippet, country, metadata={'provider': self.name, 'product': product,
                        'official_statistics': True, 'measurements': measurements,
                        'classification': row.get('classificationCode', 'HS'), 'commodity_code': code}))
        return output[:limit]


class EurostatProvider:
    name = 'eurostat'

    def __init__(self, request=json_http):
        self.request = request

    def household_expenditure(self, country):
        return self.request('GET', EUROSTAT_SERIES[country].url, headers={'Accept': 'application/json'})


class TEDProvider:
    """Public EU calls for supplies, linked to the published buyer details."""
    name = 'ted'
    COUNTRIES = dict(zip(
        'AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE'.split(),
        'AUT BEL BGR HRV CYP CZE DNK EST FIN FRA DEU GRC HUN IRL ITA LVA LTU LUX MLT NLD POL PRT ROU SVK SVN ESP SWE'.split(),
        strict=True))

    def __init__(self, request=json_http):
        self.request = request

    @staticmethod
    def notice_cutoff():
        return (datetime.now(timezone.utc).date() - timedelta(days=450)).isoformat()

    @staticmethod
    def matches_title(term, title):
        from .normalization import clean_text, product_phrase
        term = clean_text(' '.join(re.findall(r'[^\W_]+', term)))
        if term.casefold() == 'café':
            title = re.sub(r'\bCAF\b', '', title)
        if not term:
            return False
        title = clean_text(title)
        plural = term + 's' if term.isalpha() and not term.endswith('s') else term
        for form in dict.fromkeys((term, plural)):
            for match in product_phrase(form).finditer(title):
                qualifier = title[max(0, match.start() - 70):match.start()]
                if not re.search(r'\b(?:accessories|cases?|covers?|machines?|zubehör|hüllen|'
                                 r'accessoires|housses?|аксессуар\w*|чехл\w*|машин\w*)\s+'
                                 r'(?:(?:des|les|the|для|for|für|de|pour|à|fuer)\s+){1,2}$', qualifier, re.I):
                    return True
        return False

    @staticmethod
    def _texts(value):
        if isinstance(value, str):
            return [value.strip()] if value.strip() else []
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, list):
            return [text for item in value for text in TEDProvider._texts(item)]
        return []

    def search(self, query, country, limit=10):
        selected = canonical_countries((country,))
        if not selected:
            return []
        country = selected[0]
        code = self.COUNTRIES.get(COUNTRY_CODES[country])
        term = ' '.join(re.findall(r'[^\W_]+', query))[:150]
        if not code or not term:
            return []
        cutoff = self.notice_cutoff()
        today = datetime.now(timezone.utc).date().isoformat()
        since = cutoff.replace('-', '')
        by_country = f'buyer-country = {code} AND notice-title ~ "{term}"'
        data = self.request('POST', 'https://api.ted.europa.eu/v3/notices/search', json={
            'query': (f'{by_country} AND form-type = competition AND contract-nature-main-proc = supplies '
                      f'AND publication-date = (>={since}) SORT BY publication-date DESC'),
            'fields': ['publication-number', 'notice-title', 'buyer-name', 'buyer-country',
                       'buyer-internet-address', 'buyer-city', 'publication-date', 'contract-nature-main-proc', 'form-type'],
            'scope': 'ALL', 'limit': max(5, min(limit * 2, 20)), 'page': 1,
        })
        results = []
        seen = set()
        for item in rows(data, 'notices'):
            if not isinstance(item, dict) or set(self._texts(item.get('buyer-country'))) != {code}:
                continue
            if (item.get('contract-nature-main-proc') != 'supplies' or item.get('form-type') != 'competition'):
                continue
            published = str(item.get('publication-date', ''))[:10]
            try:
                date.fromisoformat(published)
            except ValueError:
                continue
            if not cutoff <= published <= today:
                continue
            number = item.get('publication-number')
            if not isinstance(number, str) or not re.fullmatch(r'\d{1,8}-\d{4}', number):
                continue
            titles = [title.split(' – ', 2)[-1] for title in self._texts(item.get('notice-title'))]
            title = next((title for title in titles if self.matches_title(term, title)), '')
            names = list(dict.fromkeys(self._texts(item.get('buyer-name'))))
            if not title or len(names) != 1:
                continue
            cities = self._texts(item.get('buyer-city'))
            region = cities[0] if cities else ''
            identity = (names[0].casefold(), region.casefold())
            if identity in seen:
                continue
            seen.add(identity)
            links = [url for url in self._texts(item.get('buyer-internet-address'))
                     if url.startswith(('http://', 'https://'))]
            results.append(SearchResult(f'https://ted.europa.eu/en/notice/-/detail/{number}',
                title, country=country, published_at=published,
                metadata={'provider': self.name, 'buyer_name': names[0], 'buyer_city': region,
                          'ted_supply_notice': True, 'discovery_urls': links[:1]}))
            if len(results) >= limit:
                break
        return results


class PublicPagesProvider:
    """Published catalog/procurement entry points and optional legacy hints."""
    def __init__(self, name, urls, fetch):
        self.name, self.configured_urls, self.fetch = name, urls, fetch
        self.urls = source_urls(name, configured=urls)

    def urls_for(self, countries):
        return source_urls(self.name, countries, self.configured_urls)

    def read(self, url, country):
        page = self.fetch(url, country)
        return SearchResult(page['url'], page['title'], page['text'][:5000], country,
            published_at=page.get('published_at', ''), metadata={'provider': self.name, 'discovery_urls': page.get('external_links', []),
                      'public_navigation': page.get('public_navigation', []), 'publication': True,
                      'published_at': page.get('published_at', '')})

    def search(self, query, country, limit=10):
        if not self.urls:
            raise ProviderError('Нет известных публичных страниц этого источника.')
        results = []
        for url in self.urls_for([country]) if country else self.urls:
            try:
                result = self.read(url, country)
                if result.snippet.strip():
                    results.append(result)
            except FetchError:
                continue
            if len(results) >= limit:
                break
        if not results:
            raise ProviderError('Публичные страницы не предоставили пригодного содержимого.')
        return results[:limit]
