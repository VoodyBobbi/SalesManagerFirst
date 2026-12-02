"""Read attributable product measurements from public reports and registers."""
from collections import defaultdict
from contextlib import contextmanager
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unicodedata import combining, normalize
from urllib.parse import urlencode
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import openpyxl
from bs4 import BeautifulSoup
from defusedxml.common import DefusedXmlException
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .geography import canonical_countries
from .normalization import clean_text, market_product_kind
from .safe_http import FetchError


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
class RetailIndexSnapshot:
    year: int
    sha256: str
    rows: tuple[tuple[int, str, str], ...]


@dataclass(frozen=True)
class RetailIndexReport:
    url: str
    country: str
    title: str
    heading: str
    scope: str
    pages: tuple[int, ...]
    alternate_url: str = ''
    snapshot: RetailIndexSnapshot | None = None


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
class HouseholdExpenditureSeries:
    url: str
    country: str
    code: str
    title: str = 'Eurostat · расходы домохозяйств на внутреннем рынке (COICOP 2018)'


@dataclass(frozen=True)
class ContractRegister:
    url: str
    country: str
    title: str
    columns: tuple[str, ...]
    signed_status: str
    max_bytes: int = 5_000_000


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
    # Published 2025 table cells, read from the linked PDF. Agency on
    # Statistics under the President of Tajikistan, CC BY 4.0.
    RetailIndexSnapshot(2025, '82388ad5ff28a6e829ee3df854aa7c543872c89740dc853cd36f521fdeb47fff', (
        (24, 'растительное масло', '101,8'), (24, 'Сыр', '113,8'),
        (26, 'Яйца и яйцепродукты', '104,8'), (26, 'Сахар', '127,3'), (26, 'Чай натуральный', '117,0'),
        (26, 'Соль', '117,2'), (26, 'Мука', '132,4'), (26, 'Макаронные изделия', '124,3'),
        (26, 'Картофель', '106,6'), (26, 'Овощи', '101,8'), (26, 'Безалкогольные напитки', '114,7'),
        (28, 'шелковые ткани', '135,9'), (28, 'льняные ткани', '150,4'), (28, 'Обувь – всего', '129,1'),
        (28, 'Мыло хозяйственное', '128,9'), (28, 'Мыло туалетное', '128,9'), (28, 'Галантерея', '130,2'),
        (30, 'Мебель', '129,4'), (30, 'Ковры и ковровые изделия', '137,5'), (30, 'Ювелирные изделия', '125,2'),
    )),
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
STATISTICS_SOURCES = {source.url: source for source in
                      (*RETAIL_TABLES.values(), _TAJ_RETAIL_REPORT, _UZ_MARKET_REPORT,
                       _MD_CONTRACT_REGISTER, _TM_EXCHANGE_REGISTER, _UZ_TRADE_WORKBOOK)}

# Only disjoint published groups of goods. Groups that include repair or
# rental of clothing, footwear and appliances are omitted at this granularity.
COICOP_PRODUCTS = {
    'CP011': 'продукт питания', 'CP012': 'безалкогольный напиток',
    'CP071': 'транспортное средство', 'CP081': 'информационное и коммуникационное оборудование',
    'CP092': 'игрушки, товары для хобби и спорта', 'CP095': 'товары культурного назначения',
    'CP093': 'садовые товары, питомцы и товары для питомцев',
    'CP097': 'книги, периодика и канцтовары',
}
EUROSTAT_ENDPOINT = 'https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/nama_10_cp18'
EUROSTAT_SERIES = {
    countries[0]: HouseholdExpenditureSeries(
        EUROSTAT_ENDPOINT + '?' + urlencode({'lang': 'en', 'freq': 'A', 'unit': 'CP_MEUR',
                                            'geo': 'EL' if code == 'GR' else code, 'lastTimePeriod': 2}),
        countries[0], 'EL' if code == 'GR' else code)
    for code in ('AT BE BG CH CY CZ DE DK EE ES FI FR GR HR HU IE IS IT LT LU LV MT NL NO PL PT RO SE SI SK'.split())
    if (countries := canonical_countries((code,)))
}
_EUROSTAT_BY_URL = {series.url: series for series in EUROSTAT_SERIES.values()}
_EUROSTAT_ROW = re.compile(r'Расходы домохозяйств \(Eurostat, COICOP 2018\) · (?P<country>[^·]+) · '
                           r'(?P<period>20\d{2}) · (?P<code>CP\d{3}) (?P<product>[^·]+) · '
                           r'(?P<amount>\d+(?:\.\d+)?) млн EUR(?P<provisional> · предварительно)?')


def _household_expenditure_fact(series, excerpt):
    match = _EUROSTAT_ROW.fullmatch(excerpt)
    if not match or match['country'] != series.country or COICOP_PRODUCTS.get(match['code']) != match['product']:
        return None
    amount = float(match['amount']) * 1_000_000
    if not math.isfinite(amount) or amount <= 0:
        return None
    return match['product'], dict(metric='household_expenditure', value=amount, unit='EUR', period=match['period'],
                                  country=series.country, published_at='', excerpt=excerpt, measured=True)


def household_expenditure_facts(data, series, as_of):
    """Use the latest completed reporting year, as published by Eurostat."""
    axes = ('freq', 'unit', 'coicop18', 'geo', 'time')
    try:
        if data['id'] != list(axes) or data['class'] != 'dataset':
            return {}
        dimensions = {axis: data['dimension'][axis]['category']['index'] for axis in axes}
        if (dimensions['freq'] != {'A': 0} or dimensions['unit'] != {'CP_MEUR': 0}
                or dimensions['geo'] != {series.code: 0}
                or data['size'] != [len(dimensions[axis]) for axis in axes]):
            return {}
        codes, periods = dimensions['coicop18'], dimensions['time']
        if any(not isinstance(axis, dict) or set(axis.values()) != set(range(len(axis))) for axis in (codes, periods)):
            return {}
        period = str(as_of.year - 1)
        if period not in periods or not isinstance(data['value'], dict) or not isinstance(data.get('status', {}), dict):
            return {}
    except (KeyError, TypeError, ValueError):
        return {}
    facts = {}
    for code, product in COICOP_PRODUCTS.items():
        if code not in codes:
            continue
        position = str(codes[code] * len(periods) + periods[period])
        amount = data['value'].get(position)
        status = str(data.get('status', {}).get(position, ''))
        if type(amount) not in (int, float) or not math.isfinite(amount) or not 0 < amount <= 1e9 or 'd' in status:
            continue
        excerpt = (f'Расходы домохозяйств (Eurostat, COICOP 2018) · {series.country} · {period} · '
                   f'{code} {product} · {format(Decimal(str(amount)), "f")} млн EUR')
        if 'p' in status:
            excerpt += ' · предварительно'
        if parsed := _household_expenditure_fact(series, excerpt):
            facts[product] = [parsed[1]]
    return facts


def is_statistics_url(url):
    return url in STATISTICS_SOURCES or url in _EUROSTAT_BY_URL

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
        if len(files) > 240 or sum(part.file_size for part in files) > unpacked_limit:
            raise FetchError('Превышен допустимый объём статистической таблицы.')
    workbook = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
    try:
        yield workbook
    finally:
        workbook.close()


def _cells(content):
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
                sheet = workbook.sheet_by_index(index)
                yield [sheet.row_values(row, end_colx=_MAX_COLUMNS) for row in range(min(sheet.nrows, _MAX_ROWS))]
        except xlrd.XLRDError as exc:
            raise FetchError('Не удалось прочитать статистическую таблицу XLS.') from exc
        finally:
            workbook.release_resources()
        return
    with _xlsx(content) as workbook:
        for sheet in workbook.worksheets[:_MAX_SHEETS]:
            yield list(sheet.iter_rows(max_row=min(sheet.max_row or _MAX_ROWS, _MAX_ROWS),
                                       max_col=min(sheet.max_column or _MAX_COLUMNS, _MAX_COLUMNS),
                                       values_only=True))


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
            or int(match['page']) not in report.pages):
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


def retail_index_snapshot_facts(source, as_of):
    snapshot = source.snapshot
    if snapshot is None or snapshot.year != as_of.year - 1:
        return {}
    facts = {}
    for page, label, value in snapshot.rows:
        excerpt = (f'Физический объём розничных продаж · {source.country} · {snapshot.year} · '
                   f'{label} · {value} % к предыдущему году · {source.scope} · стр. {page}')
        if parsed := _index_excerpt_fact(source, excerpt):
            product, fact = parsed
            facts[product] = [fact]
    return facts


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
    if report.sample_date > as_of or report.date_clause not in clean_text(' '.join(document.stripped_strings)):
        raise FetchError('В публикации не подтверждена дата отбора данных.')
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
                    if not (isinstance(signed, date) and max(2025, as_of.year - 1) <= signed.year <= as_of.year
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


def exchange_sessions(payload, source, as_of):
    """Use the publisher's session date, rather than the upload timestamp."""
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
        if as_of - timedelta(days=35) <= day <= as_of:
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
            if re.search(r'\bэкспорт\w*', title) or re.search(r'\b(?:или|включая)\b', title.partition('(')[0]):
                continue
            label = next((name for name, pattern in _EXCHANGE_GOODS.items() if re.match(pattern, title)), '')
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
            or match['label'] not in _EXCHANGE_GOODS or not 0 < int(match['sessions']) <= source.session_limit):
        return None
    try:
        first, last = date.fromisoformat(match['first']), date.fromisoformat(match['last'])
    except ValueError:
        return None
    value = float(match['amount'])
    product = market_product_kind(match['label'])
    if not product or not 0 < value < 10**16 or not 0 <= (last - first).days <= 35:
        return None
    return product, dict(metric='purchases', value=value, unit=source.currency, period=f'{first}/{last}',
                         country=source.country, published_at='', excerpt=excerpt, measured=True)


def exchange_facts(source, sessions, trades):
    """Compare turnover within the same complete window of exchange sessions."""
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
    """Count distinct contract references in two completed reporting dates."""
    contract_labels = defaultdict(set)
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
        if ended:
            break
    else:
        raise FetchError('В пределах выгрузки нет полностью прочитанных дат торгов.')
    if not sessions:
        raise FetchError('В реестре биржи нет недавних завершённых дат торгов.')

    counts = defaultdict(int)
    for labels in contract_labels.values():
        if len(labels) == 1 and (label := next(iter(labels))):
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


def statistics_facts(content, source, as_of, *, checkpoint=lambda: None):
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
        for number in source.pages:
            if not 2 <= number <= len(document.pages):
                continue
            texts = [document.pages[index].extract_text(
                extraction_mode='layout', layout_mode_space_vertically=False)
                for index in (number - 2, number - 1)]
            for product, fact in _retail_index_rows(source, number, *texts, as_of):
                if product in facts:
                    raise FetchError(f'Неоднозначная строка в отчёте о продажах: {product}.')
                facts[product] = [fact]
    except (PdfReadError, ValueError, IndexError, TypeError, KeyError, OverflowError) as exc:
        raise FetchError('Не удалось прочитать отчёт о продажах.') from exc
    if not facts:
        raise FetchError('В отчёте нет подтверждённых продаж товаров за актуальный период.')
    return facts


def validate_retail_excerpt(item):
    """Check the exact saved row against the known publisher, dimensions and value."""
    source = STATISTICS_SOURCES.get(item['url']) or _EUROSTAT_BY_URL.get(item['url'])
    excerpt = item['excerpt']
    if source is None or excerpt not in (item.get('text') or '').splitlines():
        return ''
    if isinstance(source, HouseholdExpenditureSeries):
        parsed = _household_expenditure_fact(source, excerpt)
    elif isinstance(source, RetailIndexReport):
        parsed = _index_excerpt_fact(source, excerpt)
    elif isinstance(source, PublishedSalesReport):
        parsed = _published_excerpt_fact(source, excerpt)
    elif isinstance(source, ContractRegister):
        parsed = _contract_excerpt_fact(source, excerpt)
    elif isinstance(source, ExchangeRegister):
        parsed = _exchange_excerpt_fact(source, excerpt)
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
