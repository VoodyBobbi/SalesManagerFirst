"""Read attributable product measurements from public reports and registers."""
from collections import defaultdict
from contextlib import contextmanager
import csv
import hashlib
import math
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO, StringIO
from itertools import islice
from unicodedata import combining, normalize
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import openpyxl
from bs4 import BeautifulSoup
from defusedxml.common import DefusedXmlException
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .normalization import clean_text, market_product_kind
from .geography import recognized_countries
from .market_numbers import parse_number
from .safe_http import FetchError, validate_url


# A date of retrieval does not establish a reporting period. Both must hold.
DISCOVERED_SNAPSHOT_DAYS = 180


def series_label(value):
    """Keep dimensions, units and period qualifiers, drop changing download chrome."""
    label = ' '.join(normalize('NFKC', value).casefold().split())
    return re.sub(r'(?:\s*(?:\(\s*)?(?:\d+(?:[.,]\d+)?\s*(?:[km]i?b|[км]б)|'
                  r'xlsx?|csv|pdf|скачать|download)(?:\s*\))?[\s|·]*)+$', '', label).strip(' .|-')


def _series_address(url):
    parts = urlsplit(validate_url(url))
    query = '&'.join(pair for pair in parts.query.split('&') if pair and not re.match(
        r'(?:utm_\w+|fbclid|gclid|yclid)=', pair, re.I))
    return f'{parts.hostname.removeprefix("www.")}{parts.path}?{query}'


@dataclass(frozen=True)
class DiscoveredTable:
    url: str
    country: str
    title: str
    portal: str = ''
    link_title: str = ''
    parent: str = ''

    @property
    def key_prefix(self):
        from .public_sources import statistics_portal_identity
        host, path, query = statistics_portal_identity(self.portal or self.url)
        section = hashlib.sha256(f'{path}?{query}'.encode()).hexdigest() + ':' if path or query else ''
        return f'discovered:{self.country}:{host}:{section}'

    @property
    def source_key(self):
        label = series_label(self.link_title)
        # A generic download button can't identify a series across releases.
        words = re.findall(r'[^\W\d_]+', label)
        if len(words) < 2 or not set(words).difference({
                'download', 'скачать', 'pdf', 'xls', 'xlsx', 'csv', 'подробнее', 'read', 'more',
                'document', 'file', 'table', 'data', 'report', 'full', 'view', 'open', 'excel',
                'файл', 'открыть', 'отчет', 'отчёт', 'таблица', 'данные'}):
            identity = _series_address(self.url)
        else:
            parent = _series_address(self.parent) if self.parent else ''
            identity = f'{parent}\n{label}'
        return self.key_prefix + hashlib.sha256(identity.encode()).hexdigest()


@dataclass(frozen=True)
class RetailTable:
    url: str
    country: str
    title: str
    heading: str
    currency: str
    unit_header: str
    scale: int


@dataclass(frozen=True)
class RetailIndexReport:
    url: str
    country: str
    title: str
    heading: str
    scope: str
    pages: tuple[int, ...]
    alternate_url: str = ''


@dataclass(frozen=True)
class PublishedSalesTable:
    heading: tuple[str, ...]
    column: int
    unit: str
    days: int
    scope: str


@dataclass(frozen=True)
class PublishedSalesReport:
    url: str
    country: str
    title: str
    sample_date: date
    date_clause: str
    tables: tuple[PublishedSalesTable, ...]


@dataclass(frozen=True)
class AnnualIndicator:
    url: str
    country: str
    title: str
    product: str
    unit: str
    metric: str


@dataclass(frozen=True)
class ContractRegister:
    url: str
    country: str
    title: str
    columns: tuple[str, ...]
    signed_status: str
    max_bytes: int = 5_000_000
    expected_year: int | None = None


@dataclass(frozen=True)
class ExchangeRegister:
    url: str
    country: str
    title: str
    sessions_url: str
    reports_url: str
    market: str
    currency: str
    session_limit: int = 16


@dataclass(frozen=True)
class TradeWorkbookRegister:
    url: str
    country: str
    title: str
    download_url: str
    columns: tuple[str, ...]
    market: str


RETAIL_TABLES = {table.url: table for table in (
    RetailTable(
        'https://stat.gov.kz/api/iblock/element/4596/file/ru/', 'Казахстан',
        'Объем розничной торговли по отдельным товарным группам',
        'объем розничной торговли по отдельным товарным группам',
        'KZT', r'млн\.?\s*(?:тенге|теңге)', 1_000_000,
    ),
    RetailTable(
        'https://stat.gov.az/source/trade/en/002_21en.xls', 'Азербайджан',
        'Structure of retail trade turnover, by types of goods',
        'structure of retail trade turnover, by types of goods',
        'AZN', r'thousand manats', 1000,
    ),
    RetailTable(
        'https://www.stat.gov.kg/ru/statistics/download/dynamic/1152/', 'Кыргызстан',
        'Оборот розничной торговли по видам товаров',
        'оборот розничной торговли по видам товаров',
        'KGS', r'\(млн\.\s*сомов\)', 1_000_000,
    ),
)}
_TAJ_RETAIL_REPORT = RetailIndexReport(
    'https://www.stat.tj/wp-content/uploads/2026/11/sbornik-torgovlya-i-uslug-35-solagi-2026-s.pdf',
    'Таджикистан', 'Торговля и услуги в Республике Таджикистан',
    'индексы физического объема реализации товаров народного потребления',
    'негосударственный сектор', (24, 26, 28, 30),
    'https://stat.tj/wp-content/uploads/2026/11/sbornik-torgovlya-i-uslug-35-solagi-2026-s.pdf',
)
_UZ_MARKET_REPORT = PublishedSalesReport(
    'https://www.moysklad.uz/poleznoe/marketplejsy/samye-prodavaemye-tovary-i-perspektivnie-nishi-na-uzum-market/',
    'Узбекистан', 'Продажи на Uzum Market по данным исследования «МойСклад»',
    date(2026, 9, 23), '23 сентября 2026 года мы изучили данные',
    (
        PublishedSalesTable(('товар', 'sellerpro, продажи за 30 дней', 'uzumer, заказы за 30 дней'),
                            1, 'units', 30, 'отдельные карточки на маркетплейсе Uzum Market, SellerPro (штуки)'),
        PublishedSalesTable(('товар', 'sellerpro, выручка за 30 дней', 'uzumer, выручка за 30 дней'),
                            1, 'UZS', 30, 'отдельные карточки на маркетплейсе Uzum Market, SellerPro (выручка)'),
        PublishedSalesTable(('ниша', 'выручка за 90 дней', 'продажи, шт.', 'продавцы', 'карточки',
                             'выручка на магазин'),
                            2, 'units', 90, 'выбранные ниши на маркетплейсе Uzum Market, SellerPro (штуки)'),
    ),
)
_ANNUAL_INDICATORS = (
    AnnualIndicator('https://siat.stat.uz/data/2683/?lang=ru', 'Узбекистан',
                    'Объём потребления угля', 'уголь', 'Тысяч тонн', 'consumption_growth'),
    AnnualIndicator('https://siat.stat.uz/data/3729/?lang=ru', 'Узбекистан',
                    'Отпуск сжиженного газа потребителям', 'сжиженный газ',
                    'на конец года, единиц', 'consumer_supply_growth'),
)
_MD_CONTRACT_REGISTER = ContractRegister(
    'https://dataset.gov.md/dataset/c00989c5-4053-4e9b-a736-fca0d3efb2c3/resource/'
    'a6497344-be48-4ebd-97ed-fd1da743b0d3/download/contracte-achiziii-publice-2025.xlsx',
    'Молдова', 'Агентство госзакупок Молдовы — реестр заключённых договоров',
    ('tip contract', 'nr contract', 'data contract', 'autoritate contractanta', 'operator economic',
     'suma', 'nr procedura', 'nr intrare dare de seama', 'data intrare dare de seama',
     'tip procedura', 'obiect de achizitie', 'cod cpv', 'idno oe'),
    'contract de achizitie',
)
_TM_EXCHANGE_REGISTER = ExchangeRegister(
    'https://exchange.gov.tm/quotations', 'Туркменистан',
    'ГТСБТ — зарегистрированные сделки на внутреннем рынке',
    'https://exchange.gov.tm/api/groups?type=trading&locale=ru',
    'https://exchange.gov.tm/api/gettrading', 'internal', 'TMT',
)
_UZ_TRADE_WORKBOOK = TradeWorkbookRegister(
    'https://uzex.uz/Trade/List', 'Узбекистан', 'УзРТСБ — реестр заключённых сделок',
    'https://uzex.uz/Excel/PathResult',
    ('дата контракта', 'номер сделки', 'цена товара (сум)', 'no контракта', 'марка товара',
     'количество', 'единица измерения', 'тип контракта', 'состояние исполнения сделки'),
    'внутренний',
)
_TAJ_ARCHIVE = 'https://www.stat.tj/ru/elektronnye-versii-publikaczij-arhiv/'
_UZ_ARCHIVE = 'https://www.moysklad.uz/poleznoe/marketplejsy/'
_MD_ARCHIVE = 'https://dataset.gov.md/dataset/c00989c5-4053-4e9b-a736-fca0d3efb2c3'
_LEGACY_STATISTICS = {source.url: source for source in (_TAJ_RETAIL_REPORT, _UZ_MARKET_REPORT, _MD_CONTRACT_REGISTER)}
STATISTICS_SOURCES = {source.url: source for source in (
    *RETAIL_TABLES.values(), *_ANNUAL_INDICATORS,
    replace(_TAJ_RETAIL_REPORT, url=_TAJ_ARCHIVE, alternate_url=''),
    replace(_UZ_MARKET_REPORT, url=_UZ_ARCHIVE),
    replace(_MD_CONTRACT_REGISTER, url=_MD_ARCHIVE),
    _TM_EXCHANGE_REGISTER, _UZ_TRADE_WORKBOOK,
)}

# Existing databases keep the earlier label; newly stored snapshots use the
# second one. Both must stay readable so verified history is never discarded.
STATISTICS_SNAPSHOT_PREFIXES = ('Встроенный исторический снимок · ',
                                'Проверенный снимок из хранилища · ')


def statistics_kind(source):
    for name, source_type in (('retail_index', RetailIndexReport), ('retail_table', RetailTable),
                              ('published_sales', PublishedSalesReport),
                              ('annual_indicator', AnnualIndicator),
                              ('contract_register', ContractRegister),
                              ('exchange_register', ExchangeRegister),
                              ('trade_workbook', TradeWorkbookRegister), ('discovered_table', DiscoveredTable)):
        if isinstance(source, source_type):
            return name
    return ''


def statistics_snapshot_period(source, facts):
    """The statistical period of a successful extraction, independent of source."""
    if not facts:
        return ''
    if isinstance(source, DiscoveredTable):
        periods = [item.get('period') for items in facts.values() for item in items]
        if not periods or not all(isinstance(p, str) and re.fullmatch(r'20\d{2}', p) for p in periods):
            return ''
        return max(periods)
    period = next(iter(facts.values()))[0].get('period') or ''
    if isinstance(source, PublishedSalesReport) and '/' in period:
        return period.split('/', 1)[1]
    return period


def statistics_snapshot_current(kind, period, as_of):
    """Use stored data only while it still describes the required period."""
    if kind == 'discovered_table':
        return bool(isinstance(period, str) and re.fullmatch(r'20\d{2}', period)
                    and as_of.year - 1 <= int(period) <= as_of.year)
    if kind in ('retail_index', 'retail_table', 'annual_indicator', 'contract_register'):
        if not re.fullmatch(r'20\d{2}', period):
            return False
        return period == str(as_of.year - 1) if kind == 'retail_index' else int(period) >= as_of.year - 1
    if kind == 'published_sales':
        try:
            sample = date.fromisoformat(period)
        except (TypeError, ValueError):
            return False
        return as_of - timedelta(days=366) <= sample <= as_of
    if kind in ('exchange_register', 'trade_workbook'):
        try:
            first, last = (date.fromisoformat(value) for value in period.split('/', 1))
        except (AttributeError, ValueError):
            return False
        window = 10 if kind == 'trade_workbook' else 7
        return first <= last and as_of - timedelta(days=window) <= last <= as_of
    return False


def verified_discovered_facts(facts, country, as_of):
    """Rebuild the measurement from the stored row, never trust edited JSON values."""
    verified = {}
    if not isinstance(facts, dict):
        return verified
    for name, items in facts.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if (not isinstance(item, dict) or item.get('country') != country
                    or not statistics_snapshot_current('discovered_table', item.get('period'), as_of)
                    or not isinstance(item.get('excerpt'), str) or len(item['excerpt']) > 512
                    or type(item.get('value')) not in (int, float) or item.get('measured') is not True):
                continue
            parsed = _discovered_sales_row(item['excerpt'])
            if parsed and parsed[0] == name and all(item.get(k) == v for k, v in parsed[1].items()):
                verified.setdefault(name, []).append(parsed[1])
    return verified


def _statistical_document(source, url):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.query or parts.fragment:
        return False
    if isinstance(source, RetailIndexReport):
        return parts.netloc in ('stat.tj', 'www.stat.tj') and bool(
            re.fullmatch(r'/wp-content/uploads/20\d\d/\d\d/[^/]+\.pdf', parts.path, re.I))
    if isinstance(source, PublishedSalesReport):
        return parts.netloc in ('moysklad.uz', 'www.moysklad.uz') and bool(
            re.fullmatch(r'/poleznoe/marketplejsy/[^/]+/?', parts.path))
    if isinstance(source, ContractRegister):
        return parts.netloc == 'dataset.gov.md' and bool(re.fullmatch(
            rf'{re.escape(urlsplit(_MD_ARCHIVE).path)}/resource/[\da-f-]{{36}}/download/[^/]+\.xlsx', parts.path, re.I))
    return False


def statistics_candidates(source, html, as_of):
    """Discover bounded, same-publisher downloads from catalog descriptions."""
    candidates = {}
    for link in BeautifulSoup(html, 'html.parser').find_all('a', href=True):
        url = urljoin(source.url, str(link['href']).split('#', 1)[0])
        label = clean_text(link.get_text(' ', strip=True))
        if not _statistical_document(source, url):
            continue
        year = None
        if isinstance(source, RetailIndexReport):
            if not re.search(r'торговл\w* и услуг', label):
                continue
            years = re.findall(r'\b20\d{2}\b', label)
            if not years or not as_of.year - 1 <= int(years[-1]) <= as_of.year:
                continue
            year = int(years[-1])
        elif isinstance(source, ContractRegister):
            name = urlsplit(url).path.rsplit('/', 1)[-1]
            years = re.findall(r'20\d{2}', name)
            if 'contract' not in name.casefold() or not years or not as_of.year - 1 <= int(years[-1]) <= as_of.year:
                continue
            year = int(years[-1])
        elif 'uzum' not in label or not re.search(r'прода|спрос|ниши|аналит', label):
            continue
        candidates.setdefault(url, year)
    return sorted(candidates.items(), key=lambda item: -(item[1] or 0))[:3]


def statistics_profile(url):
    exact = STATISTICS_SOURCES.get(url) or _LEGACY_STATISTICS.get(url)
    if exact:
        return exact
    return next((source for source in (_TAJ_RETAIL_REPORT, _UZ_MARKET_REPORT, _MD_CONTRACT_REGISTER)
                 if _statistical_document(source, url)), None)

def is_statistics_url(url, text=''):
    return (url in STATISTICS_SOURCES or url in _LEGACY_STATISTICS
            or bool(text and f'Документ статистики · {url}' in text.splitlines()
                    and (statistics_profile(url) or _discovered_publisher(url, text))))


def _discovered_publisher(url, text):
    from .public_sources import statistics_publisher_url
    return any(statistics_publisher_url(url, line.removeprefix('Портал статистики · '))
               for line in text.splitlines() if line.startswith('Портал статистики · '))

# Keep whole groups with a clearly identifiable product. A joint total for
# dissimilar goods, services or parent/child categories is not allocated.
_PRODUCT_LABELS = {
    'фрукты': ('fruits',),
    'картофель': ('potatoes', 'картофель', 'из них картофель свежий'),
    'овощи': ('vegetables', 'овощи'),
    'мясо': ('meat',),
    'колбасные изделия': ('колбасные изделия',),
    'рыба': ('fish',),
    'хлебобулочные изделия': ('bakery products', 'изделия хлебобулочные', 'хлеб и хлебобулочные изделия'),
    'сливочное масло': ('butter',),
    'сыр': ('chesse', 'cheese', 'сыр'),
    'яйца': ('eggs', 'яйца и яйцепродукты'),
    'растительное масло': ('vegetable oil', 'масло растительное', 'растительное масло'),
    'сахар': ('sugar', 'сахар'),
    'мука': ('flour', 'мука'),
    'макароны': ('macaroni', 'макаронные изделия'),
    'чай': ('чай натуральный',),
    'соль': ('соль', 'salt'),
    'безалкогольные напитки': ('non-alcoholic drinks', 'безалкогольные напитки'),
    'минеральная вода': ('mineral waters',),
    'легковой автомобиль': ('passenger motor vehicles',),
    'автомобиль': ('автомобили',),
    'новый легковой автомобиль': ('новые пассажирские автомобили легковые',),
    'радиоприемник': ('radio receivers',),
    'телевизор': ('tv sets',),
    'ручной инструмент': ('hand tools',),
    'хлопчатобумажная ткань': ('cotton fabrics',),
    'шелковая ткань': ('silk fabrics', 'шелковые ткани'),
    'льняная ткань': ('linen fabrics', 'льняные ткани'),
    'галантерея': ('haberdashery', 'галантерея'),
    'обои': ('wall papers',),
    'ковровые изделия': ('carpets and carpet products', 'ковры и ковровые изделия'),
    'холодильник': ('refrigerators',),
    'стиральная машина': ('washing machines',),
    'пылесос': ('vacuum cleaners',),
    'мебель': ('furniture', 'мебель'),
    'осветительные приборы': ('articles for lighting', 'осветительные приборы'),
    'тарелка': ('plates',),
    'книга': ('books', 'книги'),
    'канцелярские товары': ('stationery', 'канцелярские товары'),
    'текстильные товары': ('текстильные товары',),
    'одежда': ('одежда', 'швейные изделия'),
    'обувь': ('footwears', 'обувь', 'обувь – всего', 'обувь, кожаная, текстильная и комбинированная'),
    'чистящие средства': ('чистящие средства', 'синтетические моющие средства'),
    'туалетное мыло': ('toilet soaps', 'мыло туалетное'),
    'хозяйственное мыло': ('мыло хозяйственное',),
    'игрушка': ('игрушки',),
    'строительные материалы': ('строительные материалы', 'строительные материалы, не включенные в другие группировки'),
    'ювелирные украшения': ('ювелирные изделия',),
    'фотоаппарат': ('photographic camera',),
    'автомобильные шины': ('шины',),
}
_LABELS = {label: product for product, labels in _PRODUCT_LABELS.items() for label in labels}
_ROW = re.compile(
    r'Розничные продажи · (?P<country>[^·\n]+) · (?P<year>20\d\d) · '
    r'(?P<label>[^·\n]+) · (?P<amount>\d+(?:\.\d+)?) (?P<unit>[^·\n]+)'
)
_INDEX_ROW = re.compile(
    r'Физический объём розничных продаж · (?P<country>[^·\n]+) · (?P<year>20\d\d) · '
    r'(?P<label>[^·\n]+) · (?P<amount>\d+(?:[,.]\d+)?) % к предыдущему году · '
    r'(?P<scope>[^·\n]+) · стр\. (?P<page>\d+)'
)
_PUBLISHED_ROW = re.compile(
    r'Продажи · (?P<country>[^·\n]+) · (?P<period>P\d+D/20\d\d-\d\d-\d\d) · '
    r'(?P<label>[^·\n]+) · (?P<amount>[^·\n]+) · (?P<scope>[^·\n]+)'
)
_CONTRACT_ROW = re.compile(
    r'Реестр госзакупок · (?P<country>[^·\n]+) · (?P<year>20\d\d) · '
    r'(?P<label>[^·\n]+) · зарегистрировано договоров (?P<count>[1-9]\d{0,4}) · '
    r'CPV (?P<codes>[0-9-]+(?:, [0-9-]+)*)'
)
_EXCHANGE_ROW = re.compile(
    r'Сделки на внутреннем рынке биржи · (?P<country>[^·\n]+) · '
    r'(?P<first>20\d{2}-\d{2}-\d{2})/(?P<last>20\d{2}-\d{2}-\d{2}) · '
    r'(?P<label>[^·\n]+) · (?P<amount>[1-9]\d*(?:\.\d{1,6})?|0\.\d{1,6}) (?P<currency>[A-Z]{3}) · '
    r'Торговых сессий: (?P<sessions>\d{1,2}) · Товарных позиций: [1-9]\d{0,3}'
)
_TRADE_WORKBOOK_ROW = re.compile(
    r'Реестр заключённых сделок · (?P<country>[^·\n]+) · '
    r'(?P<first>20\d{2}-\d{2}-\d{2})/(?P<last>20\d{2}-\d{2}-\d{2}) · '
    r'(?P<label>[^·\n]+) · Уникальных номеров договоров: (?P<count>[1-9]\d{0,3})'
)
# Each pattern identifies the traded good, not a company name, price formula
# or a broad exchange section. Generic labels in press coverage stay separate.
_EXCHANGE_GOODS = {
    'битум': r'битум нефтяной дорожный вязкий\b',
    'полипропилен': r'полипропилен\b',
    'полиэтилен': r'полиэтилен\b',
    'растительное масло': r'масло хлопковое\b',
    'хлопок-волокно': r'хлопок[ -]волокно\b',
    'хлопковый линт': r'линт хлопковый\b',
    'хлопчатобумажная пряжа': r'(?:хлопчатобумажная пряжа|пряжа хлопчатобумажная)\b',
    'габардин': r'габардин ткань\b',
    'полупанама': r'полупанама ткань\b',
    'минеральная вода': r'[^·]{0,80}\bминеральная вода\b',
    'безалкогольные напитки': r'[^·]{0,80}\bбезалкогольный газированный напиток\b',
}
_TRADE_WORKBOOK_GOODS = {
    'пшеница': r'пшеница\b', 'цемент': r'(?:портланд\s*)?цемент\b',
    'стальная арматура': r'арматура\s+\d', 'катодная медь': r'медь катодная\b',
    'медная катанка': r'медная катанка\b', 'хлопок-волокно': r'хлопковое волокно\b',
    'цинк': r'цинк металлический\b', 'уголь': r'уголь\b', 'дизельное топливо': r'дизельное топливо\b',
    'сжиженный газ': r'сжиженный газ\b', 'сахар': r'сахар\b', 'полиэтилен': r'полиэтилен\b',
    'растительное масло': r'масло (?:хлопковое|подсолнечное)\b', 'мука': r'мука пшеничная\b',
    'алюминий': r'алюминий\b', 'золото': r'золото аффинированное\b|слиток из золота\b',
    'серебро': r'серебро аффинированное\b', 'стальная катанка': r'катанка стальная\b',
}
# Verify the subject alongside its CPV code. Broad codes can accompany services,
# mixed lots and registry errors. Only count contracts with one identifiable kind.
_CONTRACT_GOODS = {
    '03451000-6': ('цветы', r'flori anuale si multianuale'),
    '03451300-9': ('кустарники', r'arbusti'),
    '03452000-3': ('деревья', r'arbori'),
    '22110000-4': ('книга', r'cartilor in cadrul programului de editare a cartii nationale\b.*'),
    '22112000-8': ('книга', r'manual(?:e|elor) scolare\b.*'),
    '30125100-2': ('картридж для принтера', r'cartuse pentru imprimante\b[^;]{0,90}'),
    '30190000-7': ('канцелярские товары', r'rechizite(?:lor)? de birou\b.*'),
    '30192000-1': ('канцелярские товары', r'(?:rechizite(?:lor)?|accesorii) de birou\b.*'),
    '30213100-6': ('ноутбук', r'(?:tehnicii de calcul it )?computere portabile(?: \(laptopuri\))?'),
    '30213300-8': ('настольный компьютер', r'computere de birou'),
    '32300000-6': ('телевизор', r'televizoare'),
    '34100000-8': ('легковой автомобиль', r'(?:unui )?autoturism(?:e|ului)?(?: de serviciu)?'),
    '34110000-1': ('легковой автомобиль', r'(?:unui )?autoturism(?:e|ului)?(?: de serviciu)?'),
    '34300000-0': ('автомобильные шины', r'anvelope de (?:vara|iarna)'),
    '39100000-3': ('мебель', r'mobilier(?:ul|ului)?(?: de birou| pentru\b.*)?'),
    '39717200-3': ('кондиционер', r'climatizatoare|aparate de aer conditionat'),
    '44114100-3': ('бетон', r'(?:\d{1,2}\. )?beton(?:ului)?(?: marca| preparat| gata de turnat| c\s*\d|,).*'),
}
_MIXED_CONTRACT = re.compile(r'\b(?:servicii|lucrari|si baterii|si hartie|si alte|consumabile|utilaje|montare|instalare)\b')
_PUBLISHED_LABELS = {
    'сахар': 'сахар', 'зеленый чай': 'чай', 'подсолнечное масло': 'растительное масло',
    'бумага для печати': 'бумага для печати', 'пшеничная мука': 'мука', 'подгузники': 'подгузники',
    'чехол для смартфона': 'чехол для смартфона', 'рис': 'рис', 'смартфон': 'смартфон',
    'принтер': 'принтер', 'кроссовки': 'кроссовки', 'парфюмерная вода': 'парфюмерная вода',
    'беговые дорожки': 'беговые дорожки', 'бутсы': 'бутсы',
}
_OLE_SIGNATURE = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'
_MAX_ROWS = 1200
_MAX_COLUMNS = 80
_MAX_SHEETS = 16
_MAX_CONTRACT_ROWS = 50_000


@contextmanager
def _xlsx(content, unpacked_limit=16_000_000):
    with ZipFile(BytesIO(content)) as archive:
        files = archive.infolist()
        if (len(files) > 240 or sum(part.file_size for part in files) > unpacked_limit
                or len({part.filename for part in files}) != len(files)
                or any(part.flag_bits & 1 for part in files)):
            raise FetchError('Превышен допустимый объём статистической таблицы.')
        # read_only streams worksheet XML but loads strings, styles and metadata eagerly.
        if sum(part.file_size for part in files if not part.filename.startswith('xl/worksheets/')) > 16_000_000:
            raise FetchError('Превышен допустимый объём метаданных таблицы.')
    workbook = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
    try:
        yield workbook
    finally:
        workbook.close()


def _cells(content, *, checkpoint=lambda: None, unpacked_limit=16_000_000):
    checkpoint()
    if content.startswith(_OLE_SIGNATURE):
        try:
            import xlrd
        except ImportError as exc:
            raise FetchError('Для чтения старых таблиц XLS требуется библиотека xlrd.') from exc
        try:
            workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
        except xlrd.XLRDError as exc:
            raise FetchError('Не удалось открыть статистическую таблицу XLS.') from exc
        try:
            for index in range(min(workbook.nsheets, _MAX_SHEETS)):
                checkpoint()
                sheet = workbook.sheet_by_index(index)
                yield [sheet.row_values(row, end_colx=_MAX_COLUMNS) for row in range(min(sheet.nrows, _MAX_ROWS))]
        except xlrd.XLRDError as exc:
            raise FetchError('Не удалось прочитать статистическую таблицу XLS.') from exc
        finally:
            workbook.release_resources()
        return
    with _xlsx(content, unpacked_limit=unpacked_limit) as workbook:
        for sheet in workbook.worksheets[:_MAX_SHEETS]:
            checkpoint()
            rows = []
            for n, row in enumerate(sheet.iter_rows(max_row=min(sheet.max_row or _MAX_ROWS, _MAX_ROWS),
                                                     max_col=min(sheet.max_column or _MAX_COLUMNS, _MAX_COLUMNS),
                                                     values_only=True)):
                if n % 64 == 0:
                    checkpoint()
                rows.append(row)
            yield rows


def _annual_columns(row):
    years = []
    for index, value in enumerate(row):
        if type(value) in (float, int) and math.isfinite(value) and value == int(value) and 1990 <= value <= 2100:
            years.append((int(value), index))
        elif isinstance(value, str) and re.fullmatch(r'(?:19|20)\d{2}', value.strip()):
            years.append((int(value.strip()), index))
    if len(years) >= 2 and all(year < following for (year, _), (following, _) in zip(years, years[1:])):
        return years
    return []


_PRODUCT_HEADING = re.compile(r'products?|commodity|goods|product name|товар(?:ы)?|наименование(?: товара| продукции)?|товарная группа')
_YEAR_HEADING = re.compile(r'year|год|period|период')
_PLACE_HEADING = re.compile(r'country|market|страна|рынок')
_UNIT_HEADING = re.compile(r'unit(?: of measure)?|единица измерения|ед\.? изм\.?')
_SALES_HEADING = r'(?:retail (?:sales|trade turnover)|sales(?: volume)?|объем (?:розничных )?продаж|(?:розничные )?продажи|оборот розничной торговли)'
_PRODUCT_SALES_TITLE = re.compile(
    r'(?:[\d.]+\s+)?(?:'
    r'(?:(?:volume|structure) of )?retail (?:sales|trade turnover),? by (?:types? of )?(?:goods?|products?|product groups?)'
    r'|(?:объем )?(?:розничных продаж|розничные продажи|(?:оборот )?розничной торговли) '
    r'по (?:видам товаров|товарным группам|отдельным товарным группам)'
    r'|pərakəndə ticarət dövriyyəsi(?:nin strukturu)?,? məhsul növləri üzrə)'
)
_DISCOVERED_ROW = re.compile(r'Таблица продаж · ([^·\n]+) · (20\d\d) · ([^·\n]+) · ([\d., \u00a0\u202f]+) · ([^·\n]+)')


def _sales_unit(unit, country):
    from .market import CURRENCY_PATTERNS, LOCAL_CURRENCY_PATTERNS, _scale_multiplier
    scaled = re.fullmatch(r'(?:(тыс\.?|млн\.?|млрд\.?|thousand|million|billion|mln\.|min(?=\s))\s*)?(.+)',
                          clean_text(unit).strip('()[] '), re.I)
    if not scaled:
        return None
    units = {'units': r'шт\.?|штук[аи]?|units?|pieces', 'kg': r'kg|кг'}
    patterns = [*units.items(), *CURRENCY_PATTERNS.items(), *LOCAL_CURRENCY_PATTERNS.get(country, {}).items()]
    code = next((name for name, pattern in patterns if re.fullmatch(pattern, scaled[2], re.I)), '')
    return (code, 1000 if scaled[1] == 'min' else _scale_multiplier(scaled[1])) if code else None


def _discovered_sales_row(excerpt):
    from .localized_market import localized_product_kind
    from .geography import COUNTRY_LANGUAGES
    fields = _DISCOVERED_ROW.fullmatch(excerpt)
    if not fields:
        return None
    country, year, label, amount, unit = fields.groups()
    if re.search(r'(?:[,;/&+]|\b(?:и|and|və|other|total|прочие|итого|всего)\b)', label, re.I):
        return None
    name = re.sub(r'\s+pərakəndə satışı$', '', label, flags=re.I)
    product = (market_product_kind(name) or localized_product_kind(name, COUNTRY_LANGUAGES.get(country))
               or localized_product_kind(name, 'en'))
    measurement = _sales_unit(unit, country)
    numeric = float(amount) if re.fullmatch(r'\d+(?:\.\d+)?', amount) else parse_number(amount)
    if not product or not measurement or numeric is None or numeric <= 0:
        return None
    code, multiplier = measurement
    value = numeric * multiplier
    if not math.isfinite(value):
        return None
    return product, dict(metric='sales', value=value, unit=code, period=year,
                         country=country, published_at='', excerpt=excerpt, measured=True)


def _document_tables(content, media_type, url, checkpoint):
    if content.startswith((b'PK\x03\x04', _OLE_SIGNATURE)):
        yield from _cells(content, checkpoint=checkpoint, unpacked_limit=32_000_000)
        return
    if 'html' in media_type or content.lstrip().startswith(b'<'):
        soup = BeautifulSoup(content, 'html.parser')
        for table in soup.find_all('table', limit=_MAX_SHEETS):
            checkpoint()
            rows = []
            if caption := table.find('caption', recursive=False):
                rows.append([caption.get_text(' ', strip=True)])
            for row in table.find_all('tr', limit=_MAX_ROWS):
                cells = row.find_all(['td', 'th'], recursive=False)
                if (len(cells) > _MAX_COLUMNS or any(cell.get(attr, '1') != '1' for cell in cells
                                                     for attr in ('rowspan', 'colspan'))):
                    break
                rows.append([cell.get_text(' ', strip=True) for cell in cells])
            else:
                yield rows
        return
    if 'csv' in media_type or urlsplit(url).path.lower().endswith(('.csv', '.tsv')) or 'tab-separated' in media_type:
        text = content.decode('utf-8-sig')
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t')
        yield list(islice(csv.reader(StringIO(text), dialect), _MAX_ROWS))


def _sales_excerpt(country, year, label, amount, unit):
    label = ' '.join(str(label or '').split())
    unit = ' '.join(str(unit or '').split())
    numeric = amount if type(amount) in (float, int) else parse_number(amount)
    if (not label or len(label) > 160 or not unit or len(unit) > 60 or numeric is None
            or not math.isfinite(numeric) or numeric <= 0):
        return ''
    return f'Таблица продаж · {country} · {year} · {label} · {Decimal(str(numeric)):f} · {unit}'


def _sales_rows(rows, country, as_of):
    from .market import FORECAST, country_from
    preamble = []
    for index, row in enumerate(rows[:35]):
        headers = [clean_text(cell) if cell is not None else '' for cell in row]
        products = [i for i, cell in enumerate(headers) if _PRODUCT_HEADING.fullmatch(cell)]
        if products:
            break
        preamble.extend(cell for cell in headers if cell)
    else:
        return
    if len(products) != 1 or len(headers) > _MAX_COLUMNS:
        return
    context = ' '.join(preamble)
    if FORECAST.search(context) or re.search(r'\b(?:index|growth|change|forecast|индекс\w*|динамик\w*|прирост\w*|прогноз\w*)\b|%', context):
        return
    geography = country_from(context)
    columns = {}
    years = {}
    fixed_unit = ''
    for i, header in enumerate(headers):
        if i == products[0] or not header:
            continue
        for role, pattern in (('year', _YEAR_HEADING), ('country', _PLACE_HEADING), ('unit', _UNIT_HEADING)):
            if pattern.fullmatch(header):
                break
        else:
            if re.fullmatch(r'(?:19|20)\d{2}', header):
                if header in years:
                    return
                years[header] = i
                continue
            sales = re.fullmatch(_SALES_HEADING + r'(?:\s*[,(\[]\s*([^()\[\]]+?)\s*[)\]]?)?', header)
            if not sales:
                return  # An extra dimension could describe a subset of the market.
            role = 'sales'
            fixed_unit = sales[1] or ''
        if role in columns:
            return
        columns[role] = i
    if years:
        if ('year' in columns or 'sales' in columns or
                not any(re.match(_SALES_HEADING + r'\b', value) for value in preamble)):
            return
        fixed_unit = next((cell for cell in reversed(preamble) if not re.search(_SALES_HEADING, cell)), '')
    elif not {'year', 'sales'} <= columns.keys():
        return
    if ('country' not in columns and geography != country) or ('unit' in columns and fixed_unit):
        return
    for row in rows[index + 1:]:
        if len(row) < len(headers):
            continue
        if 'country' in columns and recognized_countries([row[columns['country']]]) != [country]:
            continue
        latest = str(as_of.year - 1)
        if years and latest not in years:
            continue
        year = latest if years else str(row[columns['year']]).strip()
        if year not in (latest, str(as_of.year)):
            continue
        label = row[products[0]]
        amount = row[years[year] if years else columns['sales']]
        unit = row[columns['unit']] if 'unit' in columns else fixed_unit
        yield _sales_excerpt(country, year, label, amount, unit)


def _official_annual_sales_rows(rows, country, as_of):
    from .geography import COUNTRY_PATTERNS
    for index, row in enumerate(rows[:35]):
        years = _annual_columns(row)
        if years:
            break
    else:
        return
    year_positions = dict(years)
    first = years[0][1]
    latest = as_of.year - 1
    column = year_positions.get(latest)
    if not first or column is None or any(
            cell not in (None, '') and i not in year_positions.values() for i, cell in enumerate(row[first:], first)):
        return
    labels = [i for i, cell in enumerate(row[:first]) if re.fullmatch(
        r'наименование показателей|items?|indicators?', clean_text(cell)) or _PRODUCT_HEADING.fullmatch(clean_text(cell))]
    # A single blank stub column is unambiguous only under an exact sales
    # title, one unit and a strictly increasing year header.
    if not labels and not any(clean_text(value) for value in row[:first] if value):
        labels = [i for i in range(first) if any(len(values) > i and isinstance(values[i], str)
                  and values[i].strip() for values in rows[index + 1:])]
        if len(labels) != 1 or any(cell not in (None, '') for values in rows[index + 1:]
                                   for i, cell in enumerate(values[:first]) if i != labels[0]):
            return
    if not labels:
        return
    # Join titles split across rows in parallel language columns.
    preamble = rows[:index]
    headings = [' '.join(clean_text(row[i]) for row in preamble[:count] if len(row) > i and row[i])
                for i in labels for count in (2, 3)]
    title_cells = [clean_text(cell) for row in preamble for cell in row if cell]
    if not any(_PRODUCT_SALES_TITLE.fullmatch(title) for title in [*headings, *title_cells]):
        return
    context = ' '.join(clean_text(cell) for row in preamble for cell in row if cell)
    if re.search(r'[%‰]|\b(?:forecasts?|projected|прогноз\w*|индекс\w*|indeks\w*|indices|'
                 r'(?:volume|price|sales|turnover) index|index of)\b', context):
        return
    if any(name != country and re.search(pattern, context, re.I) for name, pattern in COUNTRY_PATTERNS.items()):
        return
    units = {}
    for row in preamble:
        for cell in row:
            if isinstance(cell, str) and (measurement := _sales_unit(cell, country)):
                units.setdefault(measurement, cell)
    if len(units) != 1:
        return
    unit = next(iter(units.values()))
    label_column = next((i for i in labels if re.search('[а-я]', clean_text(rows[index][i]))), labels[0])
    for row in rows[index + 1:]:
        if len(row) > column:
            yield _sales_excerpt(country, latest, row[label_column], row[column], unit)


def discovered_table_facts(content, url, country, as_of, *, media_type='', official_publisher=False,
                           checkpoint=lambda: None):
    """Extract dimensioned sales rows without guessing geography, units or missing values."""
    facts, conflicts = {}, set()
    try:
        for rows in _document_tables(content, media_type, url, checkpoint):
            excerpts = list(_sales_rows(rows, country, as_of))
            if official_publisher and not any(excerpts):
                excerpts = _official_annual_sales_rows(rows, country, as_of)
            for index, excerpt in enumerate(excerpts):
                if index % 64 == 0:
                    checkpoint()
                if parsed := _discovered_sales_row(excerpt):
                    product, fact = parsed
                    key = (product, fact['period'], fact['unit'])
                    if key in facts and fact != facts[key]:
                        conflicts.add(key)
                    facts[key] = fact
    except (csv.Error, BadZipFile, DefusedXmlException, ParseError, ValueError, TypeError, KeyError,
            IndexError, OverflowError, NotImplementedError, OSError) as exc:
        raise FetchError('Не удалось прочитать опубликованную таблицу.') from exc
    output = defaultdict(list)
    for key, fact in facts.items():
        if key not in conflicts:
            output[key[0]].append(fact)
    return dict(output)


def _excerpt_fact(table, excerpt):
    match = _ROW.fullmatch(excerpt)
    if not match or match['country'] != table.country or not re.fullmatch(table.unit_header, match['unit'], re.I):
        return None
    label = _LABELS.get(clean_text(match['label']))
    product = market_product_kind(label) if label else ''
    value = float(match['amount']) * table.scale
    if not product or not math.isfinite(value) or value <= 0:
        return None
    return product, dict(metric='sales', value=value, unit=table.currency, period=match['year'],
                         country=table.country, published_at='', excerpt=excerpt, measured=True)


def retail_table_facts(content, table, as_of):
    """Read the latest completed year in a verified product-by-year sales sheet."""
    try:
        for rows in _cells(content):
            headings = []
            for index, row in enumerate(rows[:35]):
                years = _annual_columns(row)
                if years:
                    break
                adjacent = [f'{before} {after}' for before, after in zip(rows[index - 1], row)
                            if index and isinstance(before, str) and isinstance(after, str) and before and after]
                headings.extend(' '.join(value.split()) for value in [*row, *adjacent]
                                if isinstance(value, str) and value.strip())
            else:
                continue
            if not any(clean_text(value).endswith(table.heading) for value in headings):
                continue
            units = next((text for text in headings if re.fullmatch(table.unit_header, text, re.I)), '')
            columns = [pair for pair in years if max(2025, as_of.year - 1) <= pair[0] < as_of.year]
            if not units or not columns:
                continue
            year, column = columns[-1]
            first = years[0][1]
            facts = {}
            for row in rows[index + 1:]:
                if len(row) <= column or type(row[column]) not in (int, float) or not math.isfinite(row[column]):
                    continue
                label = next((' '.join(value.split()) for value in row[:first]
                              if isinstance(value, str) and clean_text(value) in _LABELS), '')
                if not label:
                    continue
                amount = format(Decimal(f'{row[column]:.15g}'), 'f')
                excerpt = f'Розничные продажи · {table.country} · {year} · {label} · {amount}'
                if parsed := _excerpt_fact(table, f'{excerpt} {units}'):
                    product, fact = parsed
                    if product in facts:
                        raise FetchError(f'Неоднозначная строка в статистической таблице: {product}.')
                    facts[product] = [fact]
            if facts:
                return facts
    except (BadZipFile, DefusedXmlException, ParseError, ValueError, KeyError, IndexError,
            OverflowError, OSError) as exc:
        raise FetchError('Не удалось прочитать статистическую таблицу.') from exc
    raise FetchError('В статистической таблице нет подтверждённых продаж товаров за актуальный период.')


def _index_excerpt_fact(report, excerpt):
    match = _INDEX_ROW.fullmatch(excerpt)
    if (not match or match['country'] != report.country or match['scope'] != report.scope
            or not 2 <= int(match['page']) <= 128):
        return None
    label = _LABELS.get(clean_text(match['label']))
    product = market_product_kind(label) if label else ''
    ratio = Decimal(match['amount'].replace(',', '.'))
    if not product or ratio <= 0 or ratio == 100:
        return None
    change = float(ratio - 100)
    if not math.isfinite(change):
        return None
    return product, dict(metric='sales_growth' if change > 0 else 'demand_decline', value=change,
                         unit='percent', period=match['year'], country=report.country, published_at='',
                         excerpt=excerpt, measured=True)


def _retail_index_rows(report, page_number, previous, current, as_of):
    # The first page of a spread defines the name and reference base of the
    # series. The second page carries a fresh year header above the values.
    heading = clean_text(' '.join(previous.split()))
    if (report.heading not in heading or report.scope not in heading
            or 'в сопоставимых ценах; год к году' not in heading):
        return
    year = as_of.year - 1
    position = None
    width = 0
    for line in current.splitlines():
        cells = re.split(r'[ \t]{2,}', line.strip())
        if len(cells) >= 2 and all(re.fullmatch(r'20\d\d', cell) for cell in cells):
            if year < 2025 or str(year) not in cells or _annual_columns(cells) == []:
                return
            position = cells.index(str(year)) + 1
            width = len(cells) + 1
            continue
        if position is None or len(cells) != width or not all(
                re.fullmatch(r'\d+(?:[,.]\d+)?', cell) for cell in cells[1:]):
            continue
        excerpt = (f'Физический объём розничных продаж · {report.country} · {year} · '
                   f'{cells[0]} · {cells[position]} % к предыдущему году · {report.scope} · стр. {page_number}')
        if parsed := _index_excerpt_fact(report, excerpt):
            yield parsed


def _published_excerpt_fact(report, excerpt):
    match = _PUBLISHED_ROW.fullmatch(excerpt)
    if not match or match['country'] != report.country:
        return None
    table = next((entry for entry in report.tables if entry.scope == match['scope']), None)
    if not table or match['period'] != f'P{table.days}D/{report.sample_date}':
        return None
    label = _PUBLISHED_LABELS.get(clean_text(match['label'].partition(',')[0]))
    product = market_product_kind(label) if label else ''
    if not product:
        return None
    amount = match['amount']
    if table.unit == 'units' and re.fullmatch(r'\d+|\d{1,3}(?: \d{3})+', amount):
        value = int(amount.replace(' ', ''))
    elif table.unit == 'UZS' and (money := re.fullmatch(r'(\d+(?:[,.]\d+)?) (млн|млрд) сум', amount)):
        value = float(Decimal(money[1].replace(',', '.')) * (10**6 if money[2] == 'млн' else 10**9))
    else:
        return None
    if value <= 0 or not math.isfinite(value):
        return None
    return product, dict(metric='sales', value=value, unit=table.unit, period=match['period'],
                         country=report.country, published_at='', excerpt=excerpt, measured=True)


def _published_sales_facts(content, report, as_of):
    document = BeautifulSoup(content.decode('utf-8'), 'html.parser')
    sample_date = _sample_date(' '.join(document.stripped_strings))
    if sample_date is None or not as_of - timedelta(days=366) <= sample_date <= as_of:
        raise FetchError('В публикации не подтверждена дата отбора данных.')
    report = replace(report, sample_date=sample_date)
    profiles = {table.heading: table for table in report.tables}
    facts = {}
    for html_table in document.select('table', limit=32):
        rows = [[' '.join(cell.get_text(' ', strip=True).split()) for cell in row.find_all(('th', 'td'), recursive=False)]
                for row in html_table.find_all('tr', limit=100)]
        if not rows or not (table := profiles.get(tuple(clean_text(cell) for cell in rows[0]))):
            continue
        for row in rows[1:]:
            if len(row) != len(table.heading):
                continue
            excerpt = (f'Продажи · {report.country} · P{table.days}D/{report.sample_date} · '
                       f'{row[0]} · {row[table.column]} · {table.scope}')
            if parsed := _published_excerpt_fact(report, excerpt):
                product, fact = parsed
                facts.setdefault(product, []).append(fact)
    if not facts:
        raise FetchError('В публикации нет сопоставимых строк продаж.')
    return facts


_RU_MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
              'сентября', 'октября', 'ноября', 'декабря')


def _sample_date(text):
    match = re.search(r'\b(\d{1,2}) (' + '|'.join(_RU_MONTHS) + r') (20\d{2}) '
                      r'года мы (?:изучили|собрали|выгрузили) данные\b', clean_text(text))
    if not match:
        return None
    try:
        return date(int(match[3]), _RU_MONTHS.index(match[2]) + 1, int(match[1]))
    except ValueError:
        return None


def _registry_text(value):
    if not isinstance(value, str):
        return ''
    plain = ''.join(char for char in normalize('NFKD', value.casefold()) if not combining(char))
    return ' '.join(plain.split()).strip(' .„“"')


def _contract_excerpt_fact(source, excerpt):
    match = _CONTRACT_ROW.fullmatch(excerpt)
    if not match or match['country'] != source.country:
        return None
    codes = match['codes'].split(', ')
    label = match['label']
    if any(code not in _CONTRACT_GOODS or _CONTRACT_GOODS[code][0] != label for code in codes):
        return None
    product = market_product_kind(label)
    if not product:
        return None
    return product, dict(metric='purchases', value=int(match['count']), unit='contracts', period=match['year'],
                         country=source.country, published_at='', excerpt=excerpt, measured=True)


def _contract_register_facts(content, source, as_of, checkpoint):
    # Count signed contracts, deduplicated across the register's report rows.
    # Ignore amendments and cancellations, including notices of cancellation
    # that cannot identify a specific contract.
    groups = defaultdict(dict)
    conflicts = set()
    try:
        with _xlsx(content, unpacked_limit=32_000_000) as workbook:
            for sheet in workbook.worksheets[:_MAX_SHEETS]:
                rows = sheet.iter_rows(values_only=True, max_col=len(source.columns), max_row=_MAX_CONTRACT_ROWS + 2)
                if tuple(map(_registry_text, next(rows, ()))) != source.columns:
                    continue
                for index, row in enumerate(rows, 1):
                    if index > _MAX_CONTRACT_ROWS and any(value is not None for value in row):
                        raise FetchError('Объём реестра договоров превышает предел обработки.')
                    if index % 512 == 0:
                        checkpoint()
                    status, number, signed, buyer, seller, price, *_, subject, code, _seller_id = row
                    if not (isinstance(signed, date) and as_of.year - 1 <= signed.year <= as_of.year
                            and (source.expected_year is None or signed.year == source.expected_year)
                            and date(signed.year, signed.month, signed.day) <= as_of):
                        continue
                    identity = tuple(_registry_text(str(value)) if value is not None else ''
                                     for value in (number, buyer, seller))
                    if not all(identity):
                        continue
                    year = signed.year
                    identity = (year, *identity)
                    status = _registry_text(status)
                    if status.startswith('anulat') or any(word in status for word in ('rezolutiune', 'reziliere')):
                        conflicts.add(identity)
                    if (status != source.signed_status or type(price) not in (float, int)
                            or not math.isfinite(price) or price <= 0 or code not in _CONTRACT_GOODS):
                        continue
                    label, pattern = _CONTRACT_GOODS[code]
                    subject = re.sub(r'^(?:achizitionarea|procurarea)\s+', '', _registry_text(subject))
                    if _MIXED_CONTRACT.search(subject) or not re.fullmatch(pattern, subject):
                        continue
                    registered = groups[year]
                    previous = registered.setdefault(identity, (label, code))
                    if previous[0] != label:
                        conflicts.add(identity)
                break
    except (BadZipFile, DefusedXmlException, ParseError, ValueError, KeyError, IndexError, OverflowError, OSError) as exc:
        raise FetchError('Не удалось прочитать реестр договоров.') from exc
    if not groups:
        raise FetchError('В реестре нет подтверждённых договоров на товары за актуальный период.')

    year = max(groups)
    by_product = defaultdict(list)
    for identity, (label, code) in groups[year].items():
        if identity not in conflicts:
            by_product[label].append(code)
    facts = {}
    for label, codes in sorted(by_product.items()):
        excerpt = (f'Реестр госзакупок · {source.country} · {year} · {label} · '
                   f'зарегистрировано договоров {len(codes)} · CPV {", ".join(sorted(set(codes)))}')
        if parsed := _contract_excerpt_fact(source, excerpt):
            product, fact = parsed
            facts[product] = [fact]
    if not facts:
        raise FetchError('В реестре нет подтверждённых договоров на товары за актуальный период.')
    return facts


def exchange_market_date(stamp):
    return stamp.astimezone(timezone(timedelta(hours=5))).date()


def exchange_sessions(payload, source, as_of):
    """Use closed trading days in the exchange's local calendar."""
    if not isinstance(payload, list) or len(payload) > 5000:
        raise FetchError('Не удалось прочитать календарь биржевых торгов.')
    sessions = set()
    for row in payload:
        if (not isinstance(row, dict) or row.get('type') != 'trading' or type(row.get('id')) is not int
                or not 0 < row['id'] < 100_000_000 or not isinstance(row.get('title'), str)):
            continue
        try:
            day = datetime.strptime(row['title'], '%d.%m.%Y').date()
        except ValueError:
            continue
        if as_of - timedelta(days=35) <= day < as_of:
            sessions.add((day, row['id']))
    if not sessions:
        raise FetchError('В календаре биржи нет недавних торговых сессий.')
    return sorted(sessions, reverse=True)[:source.session_limit]


def exchange_trades(payload, source, session_id):
    """Extract positive, internally consistent domestic trades from one session."""
    if not isinstance(payload, list) or not 0 < len(payload) <= 100:
        raise FetchError('Не удалось прочитать итоги биржевых торгов.')
    trades = {}
    deal_count = 0
    reported_count = None
    for section in payload:
        if not isinstance(section, dict) or not isinstance((rows := section.get('tradings')), list) or len(rows) > 500:
            raise FetchError('Некорректный раздел отчёта биржи.')
        summary = re.fullmatch(r'(Всего )?[Зз]аключено сделок\s*-\s*(\d+)', str(section.get('deals_count', '')))
        if not summary:
            raise FetchError('Биржа не указала число заключённых сделок.')
        if summary[1]:
            if rows or reported_count is not None:
                raise FetchError('Некорректный итог отчёта биржи.')
            reported_count = int(summary[2])
            continue
        # A registered deal can contain several product lines. Reconcile
        # each section's row amounts and its separate count of deals.
        subtotal = re.fullmatch(r'Итого сумма\s*-\s*(\d{1,16}(?:\.\d{1,8})?)', str(section.get('total_sum', '')))
        if (not subtotal or not 0 < int(summary[2]) <= len(rows)
                or any(not isinstance(row, dict) or row.get('group_id') != session_id
                       or row.get('subgroup_id') != section.get('id') or type(row.get('id')) is not int
                       or type(row.get('total')) not in (int, float) or not 0 < row['total'] < 10**14
                       for row in rows)
                or len({row['id'] for row in rows}) != len(rows)
                or len({str(row.get('currency')) for row in rows}) != 1
                or abs(sum(Decimal(str(row['total'])) for row in rows) - Decimal(subtotal[1])) > Decimal('0.05')):
            raise FetchError('Биржа опубликовала неполный раздел сделок.')
        deal_count += int(summary[2])
        for row in rows:
            if (row.get('type') != source.market
                    or row.get('buyer_country') != source.country or row.get('seller_country') != source.country
                    or row.get('currency') != source.currency or not isinstance(row.get('title'), str)):
                continue
            title = clean_text(row['title'])
            name = title.partition('(')[0].strip(' .,-')
            if re.search(r'\bэкспорт\w*', title) or re.search(r'\b(?:и|или|включая)\b', name):
                continue
            label = next((name for name, pattern in _EXCHANGE_GOODS.items() if re.match(pattern, title)), '')
            if not label:
                # Attribute only one named good from the publisher's record.
                # Grade and maker descriptors do not create new categories.
                name = re.split(r'\s+(?:марк[аи]|сорт[ау]?|тип[ау]?)\s+|\s+\d', name, maxsplit=1)[0]
                if 2 <= len(name) <= 80 and re.fullmatch(r'[а-яё][а-яё -]*', name):
                    label = market_product_kind(name)
            values = tuple(row.get(key) for key in ('amount', 'price', 'total'))
            if not label or not all(type(value) in (int, float) and 0 < value < 10**14 for value in values):
                continue
            amount, price, total = (Decimal(str(value)) for value in values)
            if abs(amount * price - total) > Decimal('0.05'):
                continue
            trade = (label, format(total.normalize(), 'f'))
            if row['id'] in trades and trades[row['id']] != trade:
                raise FetchError('В отчёте биржи обнаружены противоречивые записи об одной сделке.')
            trades[row['id']] = trade
    if reported_count != deal_count:
        raise FetchError('Биржа опубликовала неполные итоги торговой сессии.')
    return trades


def _exchange_excerpt_fact(source, excerpt):
    match = _EXCHANGE_ROW.fullmatch(excerpt)
    if (not match or match['country'] != source.country or match['currency'] != source.currency
            or not 0 < int(match['sessions']) <= source.session_limit):
        return None
    try:
        first, last = date.fromisoformat(match['first']), date.fromisoformat(match['last'])
    except ValueError:
        return None
    value = float(match['amount'])
    product = market_product_kind(match['label'])
    if (not product or (product != match['label'] and match['label'] not in _EXCHANGE_GOODS)
            or not 0 < value < 10**16 or not 0 <= (last - first).days <= 35):
        return None
    return product, dict(metric='purchases', value=value, unit=source.currency, period=f'{first}/{last}',
                         country=source.country, published_at='', excerpt=excerpt, measured=True)


def exchange_facts(source, sessions, trades):
    """Compare turnover across the session reports validated for this window."""
    if not sessions:
        return {}
    first, last = min(sessions), max(sessions)
    turnover = defaultdict(Decimal)
    counts = defaultdict(int)
    for label, amount in trades.values():
        turnover[label] += Decimal(amount)
        counts[label] += 1
    facts = {}
    for label, amount in sorted(turnover.items()):
        amount = format(amount.normalize(), 'f')
        excerpt = (f'Сделки на внутреннем рынке биржи · {source.country} · {first}/{last} · {label} · '
                   f'{amount} {source.currency} · Торговых сессий: {len(sessions)} · Товарных позиций: {counts[label]}')
        if parsed := _exchange_excerpt_fact(source, excerpt):
            product, fact = parsed
            facts[product] = [fact]
    return facts


def _trade_workbook_excerpt_fact(source, excerpt):
    match = _TRADE_WORKBOOK_ROW.fullmatch(excerpt)
    if not match or match['country'] != source.country or match['label'] not in _TRADE_WORKBOOK_GOODS:
        return None
    try:
        first, last = date.fromisoformat(match['first']), date.fromisoformat(match['last'])
    except ValueError:
        return None
    product = market_product_kind(match['label'])
    if not product or not 0 <= (last - first).days <= 10:
        return None
    return product, dict(metric='purchases', value=int(match['count']), unit='contracts', period=f'{first}/{last}',
                         country=source.country, published_at='', excerpt=excerpt, measured=True)


def _trade_workbook_rows(content, source):
    try:
        with _xlsx(content) as workbook:
            sheet = workbook.active
            rows = sheet.iter_rows(values_only=True, max_row=1003, max_col=len(source.columns))
            if tuple(clean_text(cell) for cell in next(rows, ())) != source.columns:
                raise FetchError('В выгрузке биржи изменились столбцы реестра.')
            result = [row for row in rows if any(cell is not None for cell in row)]
            if len(result) > 1000:
                raise FetchError('Выгрузка биржи превышает предел обработки.')
            return result
    except (BadZipFile, DefusedXmlException, ParseError, ValueError, KeyError, IndexError, TypeError, OSError) as exc:
        raise FetchError('Не удалось прочитать выгрузку биржи.') from exc


def trade_workbook_facts(fetch, source, as_of, checkpoint):
    """Count distinct contracts from up to two fully observed reporting dates."""
    contract_labels = defaultdict(set)
    contract_days = defaultdict(set)
    sessions = set()
    previous = as_of + timedelta(days=1)
    for page in range(1, 5):
        url = source.download_url + '?' + urlencode({'page': page, 'status': 1, 'length': 1000})
        rows = _trade_workbook_rows(fetch(url), source)
        ended = len(rows) < 1000
        for index, row in enumerate(rows):
            if index % 128 == 0:
                checkpoint()
            stamp, _, _, identity, title, amount, unit, market, execution = row
            try:
                day = datetime.strptime(stamp, '%d/%m/%Y %H:%M:%S').date()
            except (TypeError, ValueError) as exc:
                raise FetchError('В выгрузке биржи не подтверждена дата контракта.') from exc
            if day > previous:
                raise FetchError('Нарушен порядок дат в выгрузке биржи.')
            previous = day
            if day >= as_of:
                continue
            if (day not in sessions and len(sessions) == 2) or day < as_of - timedelta(days=10):
                ended = True
                break
            sessions.add(day)
            if (clean_text(market) != source.market or type(identity) is not int or identity <= 0
                    or not isinstance(title, str)):
                continue
            title = clean_text(title)
            label = ''
            if (clean_text(execution or '') in ('', 'исполнен', 'исполнено', 'исполнен полностью')
                    and unit and type(amount) in (int, float) and 0 < amount < 10**12
                    and not re.search(r'\b(?:экспорт\w*|или|включая)\b', title)):
                label = next((name for name, pattern in _TRADE_WORKBOOK_GOODS.items()
                              if re.match(pattern, title)), '')
            contract_labels[identity].add(label)
            contract_days[identity].add(day)
        if ended:
            break
    else:
        # At a full final page only the oldest date may continue onto the next page.
        sessions.discard(previous)
    if not sessions:
        raise FetchError('В реестре биржи нет недавних завершённых дат торгов.')

    counts = defaultdict(int)
    for identity, labels in contract_labels.items():
        if contract_days[identity] & sessions and len(labels) == 1 and (label := next(iter(labels))):
            counts[label] += 1
    facts = {}
    for label, count in sorted(counts.items()):
        excerpt = (f'Реестр заключённых сделок · {source.country} · {min(sessions)}/{max(sessions)} · '
                   f'{label} · Уникальных номеров договоров: {count}')
        if parsed := _trade_workbook_excerpt_fact(source, excerpt):
            product, fact = parsed
            facts[product] = [fact]
    if not facts:
        raise FetchError('В реестре биржи нет однозначных номеров контрактов на товары.')
    return facts


def _annual_indicator_fact(source, excerpt):
    parts = excerpt.split(' · ')
    if len(parts) != 4 or parts[:2] != [source.title, source.country] or parts[-1] != source.unit:
        return None
    values = re.fullmatch(r'(20\d\d) = (\d{1,15}(?:[.,]\d{1,15})?), (20\d\d) = (\d{1,15}(?:[.,]\d{1,15})?)', parts[2])
    if not values or int(values[3]) != int(values[1]) + 1:
        return None
    previous, current = (Decimal(values[i].replace(',', '.')) for i in (2, 4))
    if previous <= 0:
        return None
    change = float((current / previous - 1) * 100)
    return source.product, dict(metric=source.metric, value=change, unit='percent', country=source.country,
                                period=values[3], measured=True, excerpt=excerpt, published_at='')


def _annual_indicator_rows(content, source, as_of):
    soup = BeautifulSoup(content, 'html.parser', from_encoding='utf-8')
    title = soup.find('h1')
    metadata = {term.get_text(strip=True): value.get_text(strip=True) for term in soup.find_all('dt')
                if (value := term.find_next_sibling()) is not None and value.name == 'dd'}
    if (title is None or title.get_text(strip=True) != source.title or metadata.get('Имя индикатора') != source.title
            or metadata.get('Единица измерения') != source.unit
            or metadata.get('Периодичность', '').casefold() not in ('ежегодный', 'годовой')):
        raise FetchError('Изменились заголовок, единицы или периодичность официального показателя.')
    for table in soup.find_all('table'):
        rows = [[cell.get_text(strip=True) for cell in row.find_all(['td', 'th'])] for row in table.find_all('tr')]
        periods = [str(as_of.year - 2), str(as_of.year - 1)]
        if not rows or rows[0][:1] != ['Разрез'] or any(rows[0].count(year) != 1 for year in periods):
            continue
        totals = [row for row in rows[1:] if row[:1] == ['Республика ' + source.country]]
        if len(totals) != 1 or len(totals[0]) != len(rows[0]):
            continue
        cells = ', '.join(f'{year} = {totals[0][rows[0].index(year)]}' for year in periods)
        excerpt = ' · '.join((source.title, source.country, cells, source.unit))
        if parsed := _annual_indicator_fact(source, excerpt):
            return {source.product: [parsed[1]]}
    raise FetchError('Нет сопоставимых общереспубликанских значений за два завершённых года.')


def statistics_facts(content, source, as_of, *, checkpoint=lambda: None):
    if isinstance(source, AnnualIndicator):
        return _annual_indicator_rows(content, source, as_of)
    if isinstance(source, RetailTable):
        return retail_table_facts(content, source, as_of)
    if isinstance(source, PublishedSalesReport):
        return _published_sales_facts(content, source, as_of)
    if isinstance(source, ContractRegister):
        return _contract_register_facts(content, source, as_of, checkpoint)
    try:
        document = PdfReader(BytesIO(content), strict=True)
        if document.is_encrypted or not 1 <= len(document.pages) <= 128:
            raise FetchError('Объём или формат отчёта о продажах не поддерживается.')
        facts = {}
        previous = ''
        for number, page in enumerate(document.pages, 1):
            checkpoint()
            current = page.extract_text(extraction_mode='layout', layout_mode_space_vertically=False)
            for product, fact in _retail_index_rows(source, number, previous, current, as_of):
                if product in facts:
                    raise FetchError(f'Неоднозначная строка в отчёте о продажах: {product}.')
                facts[product] = [fact]
            previous = current
    except (PdfReadError, ValueError, IndexError, TypeError, KeyError, OverflowError) as exc:
        raise FetchError('Не удалось прочитать отчёт о продажах.') from exc
    if not facts:
        raise FetchError('В отчёте нет подтверждённых продаж товаров за актуальный период.')
    return facts


def validate_retail_excerpt(item):
    """Check the exact saved row against the known publisher, dimensions and value."""
    source = statistics_profile(item['url'])
    excerpt = item['excerpt']
    if excerpt not in (item.get('text') or '').splitlines():
        return ''
    if excerpt.startswith('Таблица продаж · ') and _discovered_publisher(item['url'], item['text']):
        parsed = _discovered_sales_row(excerpt)
    elif source is None:
        return ''
    elif isinstance(source, AnnualIndicator):
        parsed = _annual_indicator_fact(source, excerpt)
    elif isinstance(source, RetailIndexReport):
        parsed = _index_excerpt_fact(source, excerpt)
    elif isinstance(source, PublishedSalesReport):
        method = next((line for line in item['text'].splitlines() if line.startswith('Дата отбора · ')), '')
        if method:
            try:
                source = replace(source, sample_date=date.fromisoformat(method.removeprefix('Дата отбора · ')))
            except ValueError:
                return ''
        parsed = _published_excerpt_fact(source, excerpt)
    elif isinstance(source, ContractRegister):
        parsed = _contract_excerpt_fact(source, excerpt)
    elif isinstance(source, ExchangeRegister):
        parsed = _exchange_excerpt_fact(source, excerpt)
        if parsed and (stamp := item.get('created_at') or item.get('fetched_at')):
            try:
                acquired = datetime.fromisoformat(stamp)
            except ValueError:
                return ''
            if date.fromisoformat(parsed[1]['period'].split('/')[1]) >= exchange_market_date(acquired):
                return ''
    elif isinstance(source, TradeWorkbookRegister):
        parsed = _trade_workbook_excerpt_fact(source, excerpt)
    else:
        parsed = _excerpt_fact(source, excerpt)
    if parsed is None:
        return ''
    product, fact = parsed
    if product != market_product_kind(item['name']):
        return ''
    fields = ('metric', 'value', 'unit', 'period', 'country', 'measured')
    return excerpt if all(fact[field] == item[field] for field in fields) else ''
