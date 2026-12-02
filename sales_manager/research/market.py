"""Deterministic market facts: typed measurements and publication signals.

Amounts from different metrics, units, periods or markets are never added.
"""
import hashlib
import json
import math
import re
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache

from bs4 import NavigableString, Tag

from .demand_index import INDEX_VERSION, market_index
from .market_numbers import NUMBER, parse_number
from .localized_market import localized_claims
from .geography import COUNTRY_NAMES, COUNTRY_PATTERNS, RESIDENT_NAMES, canonical_countries
from .normalization import (ALIASES, MARKET_ALIASES, clean_text, is_unnamed_model, market_product_candidates,
                            market_product_kind, normalize_product, product_candidates, product_phrase)
from .extraction import domain_of
from .statistics import is_statistics_url, validate_retail_excerpt

SENTENCE_BOUNDARY = (r'(?<!тыс\.)(?<!млн\.)(?<!млрд\.)(?<!руб\.)(?<!шт\.)'
                     r'(?<!\bг\.)(?<!\bгг\.)(?<!\bкв\.)(?<=[.!?])\s+|[\r\n]+')
CLAUSE_BOUNDARY = re.compile(r'[,;]\s*(?=[a-zа-яё])', re.I)


METRICS = {
    'sales': 'Продажи', 'purchases': 'Закупки', 'orders': 'Заказы',
    'household_expenditure': 'Расходы домохозяйств',
    'searches': 'Поисковые запросы', 'mentions': 'Упоминания', 'imports': 'Импорт',
    'sales_growth': 'Изменение продаж', 'purchases_growth': 'Изменение закупок',
    'orders_growth': 'Изменение заказов', 'searches_growth': 'Изменение поисковых запросов',
}
UNITS = {'units': 'шт.', 'RUB': 'руб.', 'USD': 'USD', 'EUR': 'EUR', 'AZN': 'AZN', 'KZT': 'KZT', 'KGS': 'KGS', 'kg': 'кг',
         'orders': 'заказов', 'queries': 'запросов', 'mentions': 'упоминаний',
         'contracts': 'контрактов', 'percent': '%'}
METRIC_UNITS = {'sales': {'units', 'RUB', 'USD', 'EUR'}, 'purchases': {'units', 'RUB', 'USD', 'EUR', 'contracts'},
                'orders': {'orders'}, 'searches': {'queries'}, 'mentions': {'mentions'},
                'imports': {'USD', 'kg', 'units'}}
MONTHS = ['январ', 'феврал', 'март', 'апрел', 'ма(?:й|я|е|ю|ем)', 'июн', 'июл',
          'август', 'сентябр', 'октябр', 'ноябр', 'декабр']
MONTH_WORD = '(?:' + '|'.join(MONTHS) + r')\w*'
MONTH_SPAN = r'\b(' + MONTH_WORD + r')\s*(?:[-–—]|по)\s*(' + MONTH_WORD + r')'
NEGATIVE = re.compile(r'\b(?:сниж\w*|сниз\w*|сократ\w*|сокращ\w*|упал\w*|упад\w*|падени\w*|пада\w*|уменьш\w*|обвал\w*|спад\w*|просел\w*|просед\w*|обруш\w*)\b|'
    r'на\s+\d+(?:[.,]\d+)?\s*%\s+(?:меньше|хуже)|'
    r'(?<!\w)(?:-\d|−\s*\d)|\b(?:fell|declined|decreased|dropped)\b|'
    r'\bне\s+(?:вырос|раст|увелич|подтвержд)|\bнет\s+спрос|\bотсутств\w*\s+спрос', re.I)
FORECAST = re.compile(r'\b(?:прогноз\w*|ожида\w*|может|могут|предполож\w*|гипотез\w*|планиру\w*|вырастет|вырастут|'
    r'увеличится|увеличатся|снизится|снизятся|сократится|сократятся|упад[её]т|упадут|'
    r'будет|будут|будущ\w*|предстоящ\w*|предсказыва\w*|потенциальн\w*|forecast\w*|expected|may(?!\s+20\d{2}\b)|might|could|will)\b', re.I)
SIGNAL = re.compile(r'спрос|продаж(?:и|ам|ами|ах)?\b|покуп\w*|потреблен|закуп|популяр|заказ|'
                    r'просмотр\w*|интерес\w*|частотност\w*|поисков\w*\s+запрос\w*|продан\w*|'
                    r'\b(?:sales|sold|demand|purchases|orders|search interest|search queries|verkäufe|ventes|ventas|vendite|verkoop|vendas)\b', re.I)
SERVICE_DEMAND = re.compile(
    r'\b(?:(?:спрос|интерес|заказ|запрос)\w*\s+(?:на\s+)?|(?:продаж|закупк|стоимост|объ[её]м)\w*\s+)'
    r'(?:аренд\w*|прокат\w*|лизинг\w*|услуг\w*)\b|'
    r'\b(?:demand\s+for|orders?\s+for|sales\s+of)\s+(?:rental|rents?|leasing|services?)\b', re.I)
SERVICE_NAME = re.compile(r'^(?:аренд\w*|прокат\w*|лизинг\w*|услуг\w*|rental|leasing|services?)\b', re.I)
GROWTH = re.compile(r'\b(?:вырос\w*|возрос\w*|раст[её]т|растут|увеличил\w*|увеличени\w*|рост\w*|прирост\w*|'
                    r'стал[аи]?(?:\s+\w+){0,2}\s+чаще|rose\b|grew\b|increased\b|growth\b|up\b)', re.I)
TRANSACTION = re.compile(r'продан\w*|продал[аи]?\b|закупил[аи]?\b|закуплен(?:[аоы]|н\w*)?\b|'
                         r'приобрет[её]н(?:[аоы]|н\w*)?\b|купил[аи]?\b|приобр[её]л[аи]?\b|'
                         r'приобретал[аи]?\b|покупал[аи]?\b|заказывал[аи]?\b|реализован[аоы]?\b|'
                         r'заказал[аи]?\b|получен\w*\s+заказ\w*|продаж\w*[^.!?]{0,90}\bсоставил\w*|'
                         r'\bзаключил[аи]?\s+сделк\w*\s+на\s+(?:закупк|приобретени|покупк)\w*|'
                         r'\b(?:bought|purchased|sold|ordered)\b', re.I)
_POPULAR_PRODUCT_LIST = re.compile(
    r'^\s*(?:список|рейтинг)\s+самых\s+(?:популярн|востребованн)\w*\s+товар\w*'
    r'[^,:;.!?]{0,150}\bвозглав\w*\s*:\s*(?P<goods>[^\n]*)$', re.I)
_VOUCHER_USE = re.compile(r'\bvouchers?\s+were\s+(?:used|redeemed)\s+by\s+households\b', re.I)
_VOUCHER_PURCHASE = re.compile(r'^(?:thus,?\s+)?beneficiary\s+(?:families|households)\s+purchased\b', re.I)
GENERAL_ARTICLE = re.compile(r'\?|календар\w*\s+спрос|как(?:ую|ой|ие|их)?\s+.*(?:покуп|выбир|прода|продви)|'
                             r'совет\w*\s+(?:по|для)\s+(?:продаж|покуп)', re.I)
COMPARISON_BASELINE = re.compile(r'\b(?:годом\s+ранее|годом\s+раньше|'
                                 r'год\s+назад|в\s+прошлом\s+году|за\s+аналогичн\w*\s+период\w*\s+прошл\w*)\b', re.I)
SEPARATE_BASELINE = re.compile(r'[.!?]\s+для\s+сравнения\s*:|'
                               r',\s*(?:говорит\s+\w+,\s*уточняя,\s*что\s+)?'
                               r'(?:а\s+)?(?:за|в)\s+аналогичн\w*\s+период\s+20\d{2}\b', re.I)
HYPOTHETICAL_PURCHASE = re.compile(r'\b(?:вместо\s+того\s+чтобы|в\s+случае\s+(?:покупки|приобретения))\b', re.I)
MARKET_START = date(2025, 1, 1)
MARKET_PERIOD_LABEL = f'с {MARKET_START.year} года по настоящее время'
MARKET_RULES_VERSION = 'market-facts-v22'
MARKET_ACTIVITY_DAYS = 400
YEAR_RANGE = re.compile(r'\b(20\d{2})\s*(?:[-–—]|\s+(?:до|по)\s+)\s*(20\d{2})\b', re.I)
SCALE_UNIT = re.compile(r'^\s*(?P<scale>тыс\.?|млн\.?|миллион\w*|млрд\.?|миллиард\w*|thousand\b|million\b|billion\b|tausend\b|millionen?\b|milliarden?\b|mille\b|millions?\b|milliards?\b|mil\b|millones?\b)?\s*'
    r'(?P<unit>%|процент\w*|штук\w*|шт\.?\b|единиц\w*|units?\b|руб\w*\.?|₽|доллар\w*|USD\b|\$|евро\b|EUR\b|€|заказ\w*|'
    r'поисков\w*\s+запрос\w*|запрос\w*|упоминан\w*|контракт\w*)?', re.I)
def _scale_multiplier(scale):
    scale = (scale or '').casefold()
    if scale.startswith(('тыс', 'thousand', 'tausend')) or scale in ('mille', 'mil'):
        return 1_000
    if scale.startswith(('млрд', 'миллиард', 'billion', 'milliard')):
        return 1_000_000_000
    return 1_000_000 if scale else 1


# These dimensions and containers cannot be compared as individual goods.
# Unsupported quantities remain publication signals until a typed metric exists.
NON_COUNT_UNIT = re.compile(
    r'^(?:килограмм\w*|грамм\w*|тонн\w*|литр\w*|миллилитр\w*|метр\w*|'
    r'квадратн\w*|кубическ\w*|упаков\w*|пач\w*|пакет\w*|короб\w*|банок|банки|'
    r'бутыл\w*|комплект\w*|набор\w*|kg|кг|г|мг|т|л|мл|м|мм|см|км|m[23²³]?)(?!\w)', re.I)
METRIC_WORDS = {
    'sales': re.compile(r'\b(?:продаж\w*|продан\w*|продал\w*|реализован\w*|sales\b|sold\b)', re.I),
    'purchases': re.compile(r'\b(?:закуп\w*|приобрет[её]н\w*|куплен\w*|купил[аи]?\b|приобр[её]л[аи]?\b|purchases?\b|procurement\b)', re.I),
    'orders': re.compile(r'\b(?:заказ\w*|orders?)\b', re.I),
    'searches': re.compile(r'поисков\w*\s+запрос\w*|частотност\w*|запрос\w*\s+в\s+поиск\w*|\bsearch\s+(?:queries|interest|volume)\b', re.I),
    'mentions': re.compile(r'упоминан\w*', re.I),
}
PRICE = re.compile(r'цен\w*|стоимост\w*|подорож\w*|инфляц\w*', re.I)
MARKET_SHARE = re.compile(r'\b(?:дол(?:я|ю|и|е|ей|ь)|удельн\w*\s+вес)\b', re.I)
CORPORATE_TRANSACTION = re.compile(
    r'\b(?:приобр[её]л[аи]?|купил[аи]?|продал[аи]?|продан[аы]?)\s+'
    r'(?:[а-яёa-z-]+\s+){0,3}(?:актив\w*|подразделени\w*|бизнес\w*|дол[юи]\b|'
    r'завод(?:а|ы)?\b|фабрик[ауи]\b|компанию\b|предприяти[ея]\b)|'
    r'\bсделк\w*\s+по\s+(?:покупке|продаже|приобретению)\s+'
    r'(?:[а-яёa-z-]+\s+){0,3}(?:актив\w*|подразделени\w*|бизнес\w*|компани[юи]\b|предприяти[ея]\b)', re.I)
COUNTRY_NAME = r'(?:' + '|'.join(COUNTRY_PATTERNS.values()) + r')'
COUNTRY_MENTION = re.compile(COUNTRY_NAME, re.I)
COUNTRY_ORIGIN = re.compile(
    r'\b(?:из|производства|происхождения|from|(?:made|produced|manufactured)\s+in|'
    r'(?:произвед[её]н|выращен|изготовлен|собран)\w*\s+(?:в|во|на))\s+'
    r'(?:' + COUNTRY_NAME +
    r'(?:\s*[,/]\s*|\s+(?:и|или|а\s+также)\s+))*$', re.I)
MARKET_ADJECTIVE_SUBJECT = re.compile(
    r'\s+(?:покупател|потребител|пользовател|рын(?:ок|к)|территори|розниц|спрос|продаж|'
    r'market|buyers?|consumers?|retail|sales)\w*', re.I)
COUNTRY_LINK = re.compile(r'\s*(?:и|или|and|or|/|,|а\s+также)\s*(?:(?:в|во|на|in)\s+)?', re.I)
COUNTRY_ELLIPSIS = re.compile(
    r'^\s*(?:(?:а|и|но|отдельно)\s+)?(?:(?:в|во|на)\s+)?'
    + COUNTRY_NAME + r'\s*[—–-]\s*(?P<change>на\s+)?'
    + r'(?P<number>' + NUMBER.pattern + r')\s*(?P<unit>%|штук\w*|шт\.?)\s*[.!]?$', re.I)
MARKET_LOCATION = re.compile(
    r'\b(?:в|во|на|in|across)\s+(?:(?:внутренн\w*\s+)?(?:рынк\w*|территори\w*|республик\w*)\s+'
    r'|(?:the\s+)?republic\s+of\s+)?$|'
    r'\b(?:sales|demand|retail|market|рын(?:ок|ка)|розниц\w*)\s+(?:of\s+)?$', re.I)
TRADE_VENUE = re.compile(r'\b(?:бирж\w*|(?:commodity|mercantile|trade)\s+exchange)\b', re.I)
TRADE_VENUE_LOCATION = re.compile(TRADE_VENUE.pattern + r'\s+(?:of\s+|в\s+|in\s+)?$', re.I)
TRADE_VENUE_NAME = re.compile(r'\s+(?:(?:товарн\w*|международн\w*|государственн\w*)\s+){0,2}'
                              + TRADE_VENUE.pattern, re.I)
# Conventional names of venues, used only to anchor explicitly domestic deals.
TRADE_VENUE_ALIASES = {'гтсбт': 'Туркменистан'}
TRADE_VENUE_ALIAS = re.compile(r'\b(?:' + '|'.join(TRADE_VENUE_ALIASES) + r')\b', re.I)
DOMESTIC_TRADE = re.compile(r'\bна\s+внутренн\w*\s+рын(?:ок|к\w*)\b|'
                            r'\b(?:местн|отечественн)\w*\s+(?:предпринимател|покупател|бизнесмен)\w*|'
                            r'\b(?:domestic|local)\s+(?:market|buyers?|customers?)\b', re.I)
EXPORT_TRADE = re.compile(r'\b(?:на\s+внешн\w*\s+рын(?:ок|к\w*)|на\s+экспортн\w*\s+услови\w*|за\s+рубеж(?:ом)?|'
                          r'экспорт\w*|(?:зарубежн|иностранн)\w*\s+(?:покупател|предпринимател|бизнесмен)\w*|'
                          r'(?:покупател\w*|предпринимател\w*|бизнесмен\w*)\s+из|'
                          r'exports?|exported|(?:overseas|foreign)\s+(?:buyers?|markets?)|(?:buyers?|entrepreneurs?)\s+from)\b', re.I)
TRADE_DESTINATION = re.compile(r'\b(?:продан\w*|продал\w*)[^;,!?]{0,65}'
                               r'\b(?:в|во|на\s+рынок)\s+$|'
                               r'\bsold[^;,!?]{0,65}\bto\s+$', re.I)
TRADE_SHIPMENT = re.compile(r'\b(?:экспорт\w*|постав\w*|отгруз\w*|export\w*|deliver\w*|ship\w*)'
                            r'[^;,!?]{0,65}\b(?:в|во|to)\s+$', re.I)
BUYER_SUBJECT = re.compile(r'\b(?:покупател\w*|потребител\w*|жител\w*|buyers?|consumers?|residents?)'
                            r'\s+(?:(?:из|from|of)\s+)?$', re.I)
PARTICIPANT_SUBJECT = re.compile(
    r'\b(?:предпринимател\w*|бизнесмен\w*|представител\w*\s+делов\w*\s+круг\w*|'
    r'entrepreneurs?|businesses)\s+(?:из|from)\s+$', re.I)
BUYER_ACTION = re.compile(
    r'^[^,;.!?]{0,45}\b(?:закупил\w*|купил\w*|приобр[её]л\w*|покупал\w*|потратил\w*|'
    r'стал[аи]?\s+(?:чаще|больше)\s+покупать|заказал\w*|заказывал\w*|приобретал\w*|'
    r'заключил\w*\s+сделк\w*\s+на\s+(?:закупк|приобретени|покупк)\w*|bought|purchased|ordered)\b', re.I)
MARKET_SCOPE = re.compile(r'\b(?:на\s+рынк\w*|рын(?:ок|к\w*)|потреблени\w*|спрос|продаж\w*|'
                          r'закуп\w*|заказ\w*|трат\w*|sales|demand|purchases|market)\b', re.I)
MARKET_HEADING = re.compile(r'\s*(?:(?:рынок|market)\s+)?' + COUNTRY_NAME + r'\s*[:.!]?\s*', re.I)
MARKET_FOLLOW_UP = re.compile(r'^\s*(?:речь\s+ид[её]т|по\s+тем\s+же\s+данным)\b', re.I)


_ENGLISH_MONTHS = ('January', 'February', 'March', 'April', 'May', 'June',
                   'July', 'August', 'September', 'October', 'November', 'December')
_ENGLISH_MONTH = {alias.casefold(): index for index, name in enumerate(_ENGLISH_MONTHS, 1)
                  for alias in (name, name[:3])}
_EXPLICIT_YEAR = re.compile(r'\b(?:в|за|in|for|итогам|период\w*)\s+(20\d{2})\b', re.I)
_DAY_RANGE = r'\bс\s+(\d{1,2})\s+(' + MONTH_WORD + r')\s+по\s+(\d{1,2})\s+(' + MONTH_WORD + r')'
_DATED_RANGE = re.compile(_DAY_RANGE + r'\s+(20\d{2})\b', re.I)
_YEAR_COMPARISON = re.compile(r'\b(?:по\s+сравнению\s+с|compared\s+(?:to|with))\b', re.I)
_REPORT_LEAD = re.compile(r'^\s*(?:данные\s+|по\s+данным\s+аналитик\w*|согласно\s+аналитик\w*)', re.I)
_REPORT_QUESTION = re.compile(r'^\s*какие\s+(?:товары|категории)\b', re.I)
_REPORT_SALES = re.compile(r'\b(?:продаж\w*|динамик\w*\s+продаж\w*)\b', re.I)
_REPORT_PERCENT = re.compile(r'(?P<value>\d+(?:[,.]\d+)?)\s*%')
_REPORT_NON_SALES = re.compile(r'\b(?:число|количество)\s+продавц\w*|\bассортимент\w*', re.I)
_REPORT_PRODUCT_RELATIVE = re.compile(
    r'^(?P<name>[^,:;.?!]{2,65}),\s*продаж\w*\s+котор\w*\s+'
    r'(?:выросл|увеличил)\w*\s+на\s*$', re.I)
_REPORT_PRODUCT_CHANGE = re.compile(
    r'^(?P<name>[^,:;.?!]{2,65}?)\s+(?:(?:выросл|увеличил)\w*\s+на|с\s+ростом\s+на|'
    r'(?:на|\(\s*\+))\s*$', re.I)
_REPORT_PRODUCT_LEAD = re.compile(
    r'\b(?:показал\w*|оказал\w*|продемонстрировал\w*|продажи(?!\s+котор\w*))\s+', re.I)
_MARKETPLACES = r'(?:wildberries|ozon|uzum(?:\s+market)?|kaspi(?:\.kz)?)'
_MARKETPLACE_COMPARISON = re.compile(
    r'\b(?:аналитик\w*|представител\w*|пресс-служб\w*)\s+(?:маркетплейс\w*\s+)?' + _MARKETPLACES +
    r'\b[^.!?]{0,100}\bсравнил\w*\s+продаж\w*[^.!?]{0,100}\b(?:прошлого\s+года|годом\s+ранее)\b', re.I)
_THIS_YEAR_RANGE = re.compile(_DAY_RANGE + r'(?!\w|\s+20\d{2})', re.I)
_CURRENT_SERIES = re.compile(r'\b(?:в\s+этом\s+году|этого\s+(?:года|лета))\b', re.I)
_SERIES_END = re.compile(r'^\s*(?:похожие|другие|читайте|по\s+теме|реклама|подпишитесь|источник)\b', re.I)
_SERIES_LABEL = r'(?P<name>[^,;:!?+—–]{2,95}?)'
_SERIES_CHANGE = re.compile(
    r'^(?:(?:в\s+категории\s+\w+\s+)|(?:в\s+\w+(?:\s+\w+){0,2}?\s+(?=продажи\b)))?'
    r'(?P<sales>продажи\s+)?' + _SERIES_LABEL +
    r'\s+(?P<verb>показал\w*\s+рост|увеличил\w*|выросл\w*)\s+на\s+'
    r'(?P<value>\d{1,7}(?:[.,]\d{1,4})?)\s*%$', re.I)
_SERIES_PURCHASE = re.compile(
    r'^' + _SERIES_LABEL + r'\s+(?:купил\w*|покупал\w*|стал\w*\s+(?:продавать|покупать))\s+'
    r'(?:(?:в\s+(?P<factor>\d{1,6}(?:[.,]\d{1,4})?)\s+раз[аы]?)|'
    r'(?:на\s+(?P<value>\d{1,7}(?:[.,]\d{1,4})?)\s*%))\s+(?:чаще|больше|активнее)$', re.I)
_SERIES_ELLIPSIS = re.compile(
    r'^' + _SERIES_LABEL + r'\s*[—–]\s*на\s+(?P<value>\d{1,7}(?:[.,]\d{1,4})?)\s*%$', re.I)
_SERIES_OTHER_METRIC = re.compile(r'\b(?:популярност|просмотр|отзыв|упоминан|запрос|спрос)\w*\b', re.I)


def _month_span(match, year):
    first = next(i for i, expression in enumerate(MONTHS, 1) if re.match(expression, match[1], re.I))
    last = next(i for i, expression in enumerate(MONTHS, 1) if re.match(expression, match[2], re.I))
    return f'{year}-{first:02d}/{year}-{last:02d}' if first <= last else ''


def _claim_period(text):
    subject = _YEAR_COMPARISON.split(text, maxsplit=1)[0]
    if match := _DATED_RANGE.search(subject):
        return _day_interval(match, int(match[5]))
    return period_from(subject)


def _day_interval(match, year):
    months = [next(i for i, word in enumerate(MONTHS, 1) if re.match(word, part, re.I))
              for part in (match[2], match[4])]
    try:
        first = date(year, months[0], int(match[1]))
        last = date(year, months[1], int(match[3]))
    except ValueError:
        return ''
    return f'{first}/{last}' if first <= last else ''


def period_from(text):
    """Use an explicit reporting period; publication date is never its substitute."""
    value = clean_text(text)
    value = re.sub(r'\b(?:основан\w*|зарегистрирован\w*|founded|established)(?:\s+был[аио]?)?\s+(?:в|in)\s+20\d{2}\b',
                   ' ', value)
    match = re.search(MONTH_SPAN + r'\s+(20\d{2})\b', value)
    if match:
        return _month_span(match, match[3])
    match = YEAR_RANGE.search(value)
    if match:
        return f'{match[1]}/{match[2]}'
    for number, month in enumerate(MONTHS, 1):
        match = re.search(r'\b' + month + r'\w*\s+(20\d{2})\b', value)
        if match:
            return f'{match[1]}-{number:02d}'
    match = re.search(r'\b([1-4]|iv|iii|ii|i|перв\w*|втор\w*|трет\w*|четверт\w*)\s*'
                      r'(?:-?\s*[йыи]\s*)?(?:квартал\w*|кв\.)\s+(20\d{2})\b', value)
    if match:
        quarters = {'i': 1, 'ii': 2, 'iii': 3, 'iv': 4}
        quarter = (int(match[1]) if match[1].isdigit() else quarters.get(match[1])
                   or next(number for stem, number in (('перв', 1), ('втор', 2), ('трет', 3), ('четверт', 4))
                           if match[1].startswith(stem)))
        return f'{match[2]}-Q{quarter}'
    match = re.search(r'\b(перв\w*|втор\w*|[12](?:-?[а-я]+)?)\s+полугоди\w*\s+(20\d{2})\b', value)
    if match:
        first = 1 if match[1].startswith(('перв', '1')) else 7
        return f'{match[2]}-{first:02d}/{match[2]}-{first + 5:02d}'
    match = re.search(r'\b(?:за|итогам)\s+(?:(?:первые|первых)\s+)?'
                      r'(1[0-2]|[1-9]|девять|девяти)\s+месяц\w*\s+(20\d{2})\b', value)
    if match:
        last = int(match[1]) if match[1].isdigit() else 9
        return f'{match[2]}-01/{match[2]}-{last:02d}'
    match = re.search(r'(?:\bв|\bза|итог\w*|период\w*)\s+(20\d{2})[-.](0[1-9]|1[0-2])\b', value)
    if match:
        return f'{match[1]}-{match[2]}'
    for match in re.finditer(r'\b([a-z]+)\s+(20\d{2})\b', value):
        if month := _ENGLISH_MONTH.get(match[1]):
            return f'{match[2]}-{month:02d}'
    match = _EXPLICIT_YEAR.search(value)
    return match[1] if match else ''


@lru_cache(maxsize=512)
def _country_mentions(text):
    mentions = {}
    for country, pattern in COUNTRY_PATTERNS.items():
        for mention in re.finditer(pattern, text, re.I):
            if COUNTRY_ORIGIN.search(text[:mention.start()]):
                continue
            if re.search(r'ск[а-яё]*$', mention[0], re.I) and not MARKET_ADJECTIVE_SUBJECT.match(text[mention.end():]):
                continue
            mentions.setdefault(country, []).append(mention)
    return mentions


def country_from(text, fallback=''):
    mentions = _country_mentions(text)
    ordered = sorted((m.start(), m.end(), country) for country, matches in mentions.items() for m in matches)
    if any(left[2] != right[2] and COUNTRY_LINK.fullmatch(text[left[1]:right[0]])
           for left, right in zip(ordered, ordered[1:])):
        return ''
    # Origin adjectives ("китайских смартфонов") and imports "из США" do not
    # override an explicitly located market. Coordinated/multiple markets stay
    # ambiguous; the country selected for a search is never geographic evidence.
    located = []
    for country, matches in mentions.items():
        for mention in matches:
            if MARKET_LOCATION.search(text[:mention.start()]):
                located.append((country, mention))
    markets = {country for country, _ in located}
    if len(markets) == 1:
        return next(iter(markets))
    if markets:
        return ''
    if len(mentions) == 1:
        return next(iter(mentions))
    return fallback if fallback in mentions else ''


def market_fact_clause(text):
    """Retain a reported fact before a separate explanation or future plan."""
    if (baseline := SEPARATE_BASELINE.search(text)) and GROWTH.search(text, 0, baseline.start()):
        text = text[:baseline.start()]
    for separator in re.finditer(r'[,;]\s*', text):
        before, after = text[:separator.start()], text[separator.end():]
        explanatory = re.match(r'что\s+может\s+быть\s+связан\w*', after, re.I)
        plan = re.match(r'(?:(?:а|и)\s+)?(?:компани\w*|производител\w*|продавец|он[аи]?)\s+планиру\w*', after, re.I)
        if ((explanatory or plan) and not FORECAST.search(before)
                and (GROWTH.search(before) or TRANSACTION.search(before))):
            return before.rstrip()
    return text


def current_market_fact(text):
    """Reject declines and projected demand, including inside whole words."""
    fact = market_fact_clause(text)
    return bool(fact.strip()) and not (NEGATIVE.search(YEAR_RANGE.sub(' ', fact)) or FORECAST.search(fact)
                                       or HYPOTHETICAL_PURCHASE.search(fact))


def _comparison_baseline(text):
    for match in COMPARISON_BASELINE.finditer(text):
        prefix = text[:match.start()]
        if not (GROWTH.search(prefix) or TRANSACTION.search(prefix)
                or re.search(r'\b(?:чем|по\s+сравнению\s+с)\s*$', prefix, re.I)):
            return True
    return False


def _number_context(sentence, match):
    # A comma between digits belongs to a number; clause commas separate markets.
    splits = list(CLAUSE_BOUNDARY.finditer(sentence))
    left = max((part.end() for part in splits if part.end() <= match.start()), default=0)
    right = min((part.start() for part in splits if part.start() >= match.end()), default=len(sentence))
    return sentence[left:right], left


def _geographical_claim(text):
    return bool(_country_mentions(text) and (
        COUNTRY_ELLIPSIS.fullmatch(text) or TRANSACTION.search(text)
        or ((SIGNAL.search(text) or PRICE.search(text)) and
            (NUMBER.search(text) or GROWTH.search(text) or NEGATIVE.search(text) or FORECAST.search(text)))))


@lru_cache(maxsize=512)
def _market_fact_spans(text):
    return tuple(_split_market_claims(text))


def _split_market_claims(text):
    for part in re.split(SENTENCE_BOUNDARY, text, flags=re.I):
        sentence = market_fact_clause(' '.join(part.split()))
        start = 0
        if len(_country_mentions(sentence)) > 1 or FORECAST.search(sentence):
            separators = list(CLAUSE_BOUNDARY.finditer(sentence))
            for index, separator in enumerate(separators):
                end = separators[index + 1].start() if index + 1 < len(separators) else len(sentence)
                first = sentence[start:separator.start()]
                second = sentence[separator.end():end]
                separated_forecast = (FORECAST.search(first) is None and FORECAST.search(second)
                                      and GROWTH.search(first) and NUMBER.search(first)
                                      and re.match(r'\s*(?:а|но|тогда как|while|but)\b', second, re.I))
                if separated_forecast or (_geographical_claim(first) and _geographical_claim(second)):
                    yield first, sentence
                    start = separator.end()
        yield sentence[start:], sentence


@lru_cache(maxsize=128)
def _trade_venue_country(text):
    countries = {TRADE_VENUE_ALIASES[match[0].casefold()] for match in TRADE_VENUE_ALIAS.finditer(text)}
    if TRADE_VENUE.search(text):
        for country, pattern in COUNTRY_PATTERNS.items():
            for mention in re.finditer(pattern, text, re.I):
                before = text[max(0, mention.start() - 60):mention.start()]
                after = text[mention.end():mention.end() + 60]
                if TRADE_VENUE_LOCATION.search(before) or TRADE_VENUE_NAME.match(after):
                    countries.add(country)
    return next(iter(countries)) if len(countries) == 1 else ''


@lru_cache(maxsize=1024)
def _fact_market_country(sentence):
    if not COUNTRY_MENTION.search(sentence):
        return ''
    roles = set()
    for country, pattern in COUNTRY_PATTERNS.items():
        residents = RESIDENT_NAMES.get(country)
        for match in re.finditer(pattern, sentence, re.I):
            before, after = sentence[:match.start()], sentence[match.end():]
            if (TRADE_DESTINATION.search(before)
                    or ((BUYER_SUBJECT.search(before) or PARTICIPANT_SUBJECT.search(before))
                        and BUYER_ACTION.match(after))
                    or (residents and re.fullmatch(residents, match[0], re.I) and BUYER_ACTION.match(after)
                        and not EXPORT_TRADE.search(sentence))):
                roles.add(country)
    if roles:
        return next(iter(roles)) if len(roles) == 1 else ''
    if EXPORT_TRADE.search(sentence):
        return ''
    country = country_from(sentence)
    for mention in _country_mentions(sentence).get(country, ()):
        before, after = sentence[:mention.start()], sentence[mention.end():]
        if TRADE_SHIPMENT.search(before):
            continue
        if ((MARKET_LOCATION.search(before) and not TRADE_VENUE_LOCATION.search(before))
                or MARKET_HEADING.fullmatch(sentence)
                or BUYER_SUBJECT.search(before)
                or MARKET_ADJECTIVE_SUBJECT.match(after)):
            return country
    return ''


def _market_facts(text, product, title=''):
    venue = _trade_venue_country(text)
    heading = ''
    headline = (_fact_market_country(title) if title and MARKET_SCOPE.search(title)
                and _has_product(product, title) else '')
    list_market = (_fact_market_country(title) if TRANSACTION.search(title) and period_from(title)
                   and not (FORECAST.search(title) or EXPORT_TRADE.search(title)) else '')
    following_country = ''
    for paragraph in filter(str.strip, text.splitlines()):
        voucher_country, following_country = following_country, ''
        # An explicit country heading applies to its following block. Ordinary
        # sentences only lend context inside their own paragraph.
        if MARKET_HEADING.fullmatch(paragraph):
            heading = _fact_market_country(paragraph)
            continue
        prior = ''
        mentions = _country_mentions(paragraph)
        for sentence, original in _market_fact_spans(paragraph):
            country = _fact_market_country(sentence)
            sentence_markets = set(_country_mentions(sentence))
            if not country and not EXPORT_TRADE.search(sentence):
                if DOMESTIC_TRADE.search(sentence) and sentence_markets <= {venue}:
                    country = venue or _fact_market_country(prior)
                elif not sentence_markets and not venue and (prior_country := _fact_market_country(prior)):
                    if MARKET_SCOPE.search(prior) and (
                            _has_product(product, prior) or MARKET_FOLLOW_UP.match(sentence)
                            or (GROWTH.search(prior) and GROWTH.search(sentence) and not _sentence_products(prior))):
                        country = prior_country
                if not country and not mentions and SIGNAL.search(sentence) and _has_product(product, sentence):
                    country = heading or headline
                if not country and not sentence_markets and _POPULAR_PRODUCT_LIST.fullmatch(sentence):
                    country = list_market
                if not country and not sentence_markets and _VOUCHER_PURCHASE.search(sentence):
                    country = voucher_country
            if country and _VOUCHER_USE.search(sentence):
                following_country = country
            yield sentence, original, country
            prior = sentence
        if clean_text(paragraph).strip(' .!?') != clean_text(title).strip(' .!?'):
            headline = ''
        if mentions or EXPORT_TRADE.search(paragraph):
            heading = ''


def event_key(product, metric, value, unit, period, country, excerpt='', context=''):
    # Identical quantities are not evidence of an identical transaction.
    # Retain the whole textual context so verbatim reprints still link together.
    context = clean_text(context or excerpt).strip(' .!?')
    identity = [normalize_product(product), metric, None if value is None else float(value),
                unit, period, country, clean_text(excerpt).strip(' .!?'), context]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _event_context(text, title, excerpt):
    prefix = title + '.'
    if title and text.startswith(prefix) and text[len(prefix):len(prefix) + 1].isspace():
        body = text[len(prefix):].strip()
        headline, separator, remainder = body.partition('\n')
        if separator and clean_text(headline) == clean_text(title):
            body = remainder
        if body and clean_text(excerpt).strip(' .!?') in clean_text(body):
            return body
    return text or excerpt


def _has_product(product, text):
    if is_unnamed_model(product) or SERVICE_NAME.match(clean_text(product)):
        return False
    canonical = normalize_product(product)
    if canonical == 'самокат' and re.search(r'сервис\w*\s+доставк|яндекс\s+лавк|фров|[«"]Самокат[»"]', text, re.I):
        if not re.search(r'электросамокат|кикшер|катани|двухкол[её]с|продаж\w*\s+самокатов|самокаты\s+для', text, re.I):
            return False
    folded = text.replace('ё', 'е').replace('Ё', 'Е')
    return any(_direct_product_spans(canonical, folded))


@lru_cache(maxsize=1)
def _quantity_morphology():
    from pymorphy3 import MorphAnalyzer
    from pymorphy3_dicts_ru import get_path
    return MorphAnalyzer(path=get_path(), lang='ru')


@lru_cache(maxsize=4096)
def _quantity_word(word):
    variants = _quantity_morphology().parse(word)
    known = next((parsed for parsed in variants if parsed.is_known), None)
    return (known.normal_form, known.tag.POS) if known else (word, None)


QUALIFIER = re.compile(r'\b(для|к|ко)\s+((?:[а-яёa-z-]+(?:\s+|,\s*)){0,5})$', re.I)
LIST_SEPARATOR = r'(?:,\s*(?:(?:и|а\s+также)\s+)?|(?:и|или|либо|а\s+также)\s+)'
PRODUCT_LIST_JOIN = re.compile(r'\s*' + LIST_SEPARATOR + r'(.*?)\s*$', re.I)
LEFT_LIST_NOUN = re.compile(r'(?P<word>\b[а-яё-]+)\b\s*' + LIST_SEPARATOR + r'$', re.I)
RIGHT_LIST_WORDS = re.compile(r'^\s*' + LIST_SEPARATOR + r'(?P<words>(?:[а-яё-]+\s*){1,4})', re.I)


@lru_cache(maxsize=4096)
def _product_patterns(product):
    aliases = ALIASES.get(product, ())
    if product in MARKET_ALIASES:
        aliases = (*aliases, '(?:' + MARKET_ALIASES[product] + ')')
    return (product_phrase(product), *(re.compile(r'(?<!\w)' + alias + r'(?!\w)', re.I) for alias in aliases))


@lru_cache(maxsize=4096)
def _is_adjectival_product_form(word):
    variants = _quantity_morphology().parse(word)
    best = next((variant for variant in variants if variant.is_known), variants[0])
    return best.tag.POS in ('ADJF', 'PRTF')


def _is_qualified_product(text, match):
    qualifier = QUALIFIER.search(text[:match.start()])
    if not qualifier:
        return False
    modifiers = re.findall(r'[а-яa-z-]+', qualifier[2].casefold())
    parts = [_quantity_word(word)[1] for word in modifiers]
    if all(part in ('ADJF', 'PRTF') for part in parts):
        return True
    if (not re.search(r',|\b(?:и|или)\b', qualifier[2], re.I)
            or any(part in ('VERB', 'INFN') for part in parts)):
        return False
    case = 'gent' if qualifier[1].casefold() == 'для' else 'datv'
    words = re.findall(r'[а-я]+', match[0].casefold())
    return any(variant.tag.POS == 'NOUN' and variant.tag.case == case
               for word in words for variant in _quantity_morphology().parse(word))


def _direct_product_spans(product, text):
    for pattern in _product_patterns(product):
        for match in pattern.finditer(text):
            form = match[0].casefold()
            if form != product and re.fullmatch(r'[а-я]+', form) and _is_adjectival_product_form(form):
                continue
            if _is_qualified_product(text, match):
                continue
            if product == 'автомобиль' and (
                    re.search(r'\bгрузов\w*\s*$', text[:match.start()], re.I) or
                    re.match(r'\s+с\s+пробег\w*', text[match.end():], re.I)):
                continue
            yield match.span()


@lru_cache(maxsize=256)
def _sentence_products(sentence):
    folded = sentence.replace('ё', 'е').replace('Ё', 'Е')
    spans = {(start, end, product) for product in market_product_candidates(sentence)
             for start, end in _direct_product_spans(product, folded)}
    ordered = sorted(spans, key=lambda span: (span[0], -span[1], -len(span[2]), span[2]))
    kept = []
    for span in ordered:
        if not kept or kept[-1][1] <= span[0]:
            kept.append(span)
    return tuple(kept)


def _direct_count_subject(product, remainder):
    """The counted noun must be the product, not stores or its accessories."""
    canonical = normalize_product(product)
    if not _has_product(canonical, remainder[:100]):
        return False
    folded = remainder[:100].replace('ё', 'е').replace('Ё', 'Е')
    for start, _ in _direct_product_spans(canonical, folded):
        leading_words = re.findall(r'[а-яёa-z]+', folded[:start], re.I)
        if all(_quantity_word(word.casefold())[1] in ('ADJF', 'PRTF') for word in leading_words):
            return True
    expected_nouns = {_quantity_word(word)[0] for word in re.findall(r'[а-яёa-z]+', canonical)
                      if _quantity_word(word)[1] == 'NOUN'}
    for word in list(re.finditer(r'[а-яёa-z]+', remainder, re.I))[:8]:
        if _has_product(canonical, remainder[:word.end()]):
            return True
        lemma, part = _quantity_word(word[0].casefold())
        if part in ('ADJF', 'PRTF') or (part == 'NOUN' and lemma in expected_nouns):
            continue
        return False
    return False


def _counted_quantity(product, tail):
    suffix = SCALE_UNIT.match(tail)
    unit = (suffix.group('unit') or '').casefold()
    remainder = tail[suffix.end():].lstrip()
    if unit:
        if not re.match(r'штук|шт\.?\b|единиц|units?\b', unit):
            return False
        # A bare "500 units" can refer back to an explicit nearby product.
        if not remainder or re.match(r'[.!?;,)]', remainder):
            return True
        if re.match(r'(?:в|во|за|по|из|на|in|for|during)\b', remainder, re.I):
            return True
        if re.match(r'(?:и\s+за|and\s+(?:in|for))\s+20\d{2}\b', remainder, re.I):
            return True
        return _direct_count_subject(product, remainder)
    if NON_COUNT_UNIT.match(remainder):
        # The container can itself be the researched good (e.g. a cardboard box).
        first = remainder.split(maxsplit=1)[0] if remainder else ''
        if not _has_product(product, first):
            return False
    return _direct_count_subject(product, remainder)


def article_text(html):
    """Read article content only; the company parser retains its separate full-site view."""
    from bs4 import BeautifulSoup
    return article_body(BeautifulSoup(html, 'html.parser'))


def article_body(soup):
    main = None
    for selector in ('[itemprop="articleBody"]', '.article-body', '.article__body', '.article__text',
                     '.news-detail-text', '.news-text', '.item_fulltext', 'article', 'main', '[role="main"]'):
        main = soup.select_one(selector)
        if main is not None:
            break
    if main is None:
        main = soup.body or soup
    for node in main.select('script,style,noscript,nav,header,footer,aside,form,.tags,.tag-list,.article-tags,.article__tags,.breadcrumbs,.related,.recommended,.menu,.navigation,.sidebar,.cookie-banner'):
        if node.parent is not None:
            node.decompose()
    for listing in main.find_all(('ul', 'ol')):
        lead = listing.find_previous_sibling()
        if lead and _POPULAR_PRODUCT_LIST.fullmatch(lead.get_text(' ', strip=True)):
            items = [item.get_text(' ', strip=True).strip(' ,.;') for item in listing.find_all('li', recursive=False)]
            if 2 <= len(items) <= 20 and all(0 < len(item) <= 60 for item in items):
                lead.append(' ' + ', '.join(items) + '.')
                listing.decompose()
    # Keep inline text together and preserve block boundaries even in malformed HTML.
    blocks = {'p', 'li', 'h1', 'h2', 'h3', 'h4', 'blockquote', 'td', 'div', 'section'}
    parents, fragments = [main], []
    for node in main.descendants:
        while parents[-1] is not node.parent:
            if parents.pop().name in blocks:
                fragments.append('\n')
        if isinstance(node, Tag):
            if node.name in blocks or node.name == 'br':
                fragments.append('\n')
            parents.append(node)
        elif type(node) in main.MAIN_CONTENT_STRING_TYPES:
            if type(node) is NavigableString and ('\r' in node or '\n' in node):
                node = re.sub(r'\s+', ' ', node)
            fragments.append(node)
    return '\n'.join(line for line in (' '.join(line.split())
                     for line in ' '.join(fragments).splitlines()) if line)[:100000]


def usable_market_excerpt(text):
    return (bool(text) and not re.search(r'\b(?:теги|темы)\s*:|#[a-zа-яё][\w-]*', text, re.I)
            and not CORPORATE_TRANSACTION.search(text) and not SERVICE_DEMAND.search(text))


def reported_interest(text, context=''):
    """Require a reported purchase or an actual change in buyer interest."""
    text = market_fact_clause(text)
    if not usable_market_excerpt(text) or GENERAL_ARTICLE.search(text) or not current_market_fact(text) or _comparison_baseline(text):
        return False
    if MARKET_SHARE.search(text):
        return any(reported_interest(clause, context) for clause in CLAUSE_BOUNDARY.split(text)
                   if not MARKET_SHARE.search(clause))
    # A malformed comparison such as "купили на 19% ноутбуков, чем годом
    # ранее" omits the direction. It cannot establish a positive signal merely
    # because it contains a purchase verb; preserve complete source wording.
    if (re.search(r'на\s+\d+(?:[.,]\d+)?\s*%', text, re.I)
            and re.search(r'\bчем\b|годом\s+ранее|по\s+сравнению', text, re.I)
            and not (GROWTH.search(text) or re.search(r'\bбольше\b|\bчаще\b', text, re.I))):
        return False
    if TRANSACTION.search(text) or _POPULAR_PRODUCT_LIST.fullmatch(text):
        return True
    if re.search(r'(?:лидер\w*\s+продаж|сам\w*\s+(?:популярн|востребованн)\w*)'
                 r'[^.!?]{0,80}\bстал[аи]?\b|'
                 r'\b(?:стал[аи]?|оказал\w*)\b[^.!?]{0,80}'
                 r'(?:сам\w*\s+(?:популярн|востребованн)\w*|лидер\w*\s+продаж)|'
                 r'\bвошл\w*\s+в\s+(?:топ|число\s+сам\w*\s+популярн)', text, re.I):
        return True
    if re.search(r'\b(?:закупк|тендер)\w*[^.!?]{0,140}\b(?:это|объявлен\w*|размещ\w*|опублик\w*|провод\w*)', text, re.I):
        return True
    if re.search(r'\bв\s+\d+(?:[.,]\d+)?\s+раз[аы]?\b', text, re.I) and GROWTH.search(text) and not PRICE.search(text):
        normalized_context, normalized_text = ' '.join(context.split()), ' '.join(text.split())
        position = normalized_context.find(normalized_text)
        preceding = normalized_context[max(0, position - 600):position] if position >= 0 else ''
        if re.search(r'\b(?:заказ\w*|продаж\w*|спрос|покуп\w*)', preceding, re.I):
            return True
    for change in GROWTH.finditer(text):
        metric_distances = [abs(metric.start() - change.start()) for metric in SIGNAL.finditer(text)]
        if not metric_distances or min(metric_distances) > 85:
            continue
        price_distance = min((abs(price.start() - change.start()) for price in PRICE.finditer(text)), default=9999)
        if min(metric_distances) < price_distance:
            return True
    return False


def _reported_product_excerpt(product, sentence, context):
    clauses = CLAUSE_BOUNDARY.split(sentence) if PRICE.search(sentence) or MARKET_SHARE.search(sentence) else [sentence]
    for clause in clauses:
        if MARKET_SHARE.search(clause):
            continue
        if PRICE.search(clause) and not any(pattern.search(clause) for pattern in METRIC_WORDS.values()):
            continue
        if _has_product(product, clause) and reported_interest(clause, context):
            return clause
    return ''


def reported_list_products(text):
    """Only short names from a publisher's explicitly ranked product list."""
    found = set()
    for line in text.splitlines():
        if match := _POPULAR_PRODUCT_LIST.fullmatch(line):
            for label in match['goods'].split(','):
                name = label.strip(' .')
                if (0 < len(name) <= 60 and re.fullmatch(r'[\w\s-]+', name)
                        and (product := market_product_kind(name))):
                    found.add(product)
    return found


def _marketplace_series(text, published_at):
    paragraphs = [paragraph for paragraph in text.splitlines() if paragraph.strip()]
    for index, paragraph in enumerate(paragraphs[:4]):
        if len(paragraph) > 1000 or not _MARKETPLACE_COMPARISON.search(paragraph) or EXPORT_TRADE.search(paragraph):
            continue
        country = _fact_market_country(paragraph)
        if not country or set(_country_mentions(paragraph)) != {country}:
            continue
        period = ''
        if match := _DATED_RANGE.search(paragraph):
            period = _day_interval(match, int(match[5]))
        elif (_CURRENT_SERIES.search(paragraph) and (published := _stamp(published_at))
              and (match := _THIS_YEAR_RANGE.search(paragraph))):
            period = _day_interval(match, published.year)
            if period and not 0 <= (published.date() - date.fromisoformat(period.split('/')[1])).days <= 90:
                period = ''
        if not period:
            continue
        for follow in paragraphs[index + 1:index + 19]:
            if _SERIES_END.search(follow) or EXPORT_TRADE.search(follow) or set(_country_mentions(follow)) - {country}:
                break
            for sentence, _ in _market_fact_spans(follow):
                if (len(sentence) > 800 or not usable_market_excerpt(sentence) or not current_market_fact(sentence)
                        or PRICE.search(sentence) or MARKET_SHARE.search(sentence) or _REPORT_NON_SALES.search(sentence)):
                    continue
                previous = False
                for clause in CLAUSE_BOUNDARY.split(sentence.rstrip(' .!?')):
                    claim = (_SERIES_PURCHASE.fullmatch(clause) or _SERIES_CHANGE.fullmatch(clause)
                             or (previous and _SERIES_ELLIPSIS.fullmatch(clause)))
                    previous = False
                    if not claim:
                        continue
                    name = claim['name'].strip(' «»"')
                    fields = claim.groupdict()
                    if (_SERIES_OTHER_METRIC.search(name) or re.search(r'^товары\b', name, re.I)
                            or (fields.get('verb') and not fields['sales']
                                and not fields['verb'].casefold().startswith('показал'))):
                        continue
                    previous = True
                    if re.search(r'\b(?:и|или)\b', name, re.I):
                        continue
                    factor = fields.get('factor')
                    value = (round((float(factor.replace(',', '.')) - 1) * 100, 4) if factor
                             else float(claim['value'].replace(',', '.')))
                    if value > 0 and (product := market_product_kind(name)):
                        yield product, dict(metric='sales_growth', value=value, unit='percent', period=period,
                                            country=country, published_at=published_at,
                                            excerpt=paragraph + '\n' + sentence, measured=True)
        return


@lru_cache(maxsize=128)
def reported_sales_growth(text, published_at):
    """Read measured increases from a product series with a declared market and interval."""
    result = []
    country = period = scope = ''
    sales_reported = False
    remaining = 0
    for paragraph in filter(str.strip, text.splitlines()):
        if EXPORT_TRADE.search(paragraph):
            remaining = 0
            continue
        if _REPORT_LEAD.search(paragraph):
            country, period = _fact_market_country(paragraph), _claim_period(paragraph)
            remaining = 6 if country and period and not FORECAST.search(paragraph) else 0
            scope = paragraph
            sales_reported = False
        if not remaining:
            continue
        remaining -= 1
        if _REPORT_QUESTION.search(paragraph):
            continue
        if set(_country_mentions(paragraph)) - {country}:
            remaining = 0
            continue
        growth = GROWTH.search(paragraph) or re.search(r'положительн\w*\s+динамик\w*', paragraph, re.I)
        if not (growth and _REPORT_PERCENT.search(paragraph)):
            if not _REPORT_LEAD.search(paragraph):
                remaining = 0
            continue
        for sentence, _ in _market_fact_spans(paragraph):
            if (len(sentence) > 1000 or not usable_market_excerpt(sentence)
                    or FORECAST.search(sentence) or NEGATIVE.search(sentence)
                    or PRICE.search(sentence) or MARKET_SHARE.search(sentence)
                    or _REPORT_NON_SALES.search(sentence) or _comparison_baseline(sentence)):
                continue
            sales_reported |= bool(_REPORT_SALES.search(sentence))
            if not sales_reported:
                continue
            previous = 0
            for quantity in _REPORT_PERCENT.finditer(sentence):
                head = sentence[previous:quantity.start()].strip(' ),;')
                previous = quantity.end()
                head = _REPORT_PRODUCT_LEAD.split(head)[-1]
                head = re.sub(r'^(?:(?:а|и)\s+|в\s+категории\s+)', '', head, flags=re.I)
                label = _REPORT_PRODUCT_RELATIVE.fullmatch(head) or _REPORT_PRODUCT_CHANGE.fullmatch(head)
                if not label:
                    continue
                name = label['name'].strip(' «»"')
                if (re.search(r'\b(?:и|или)\b', name, re.I)
                        or clean_text(name) in ('бытовая химия', 'красота', 'продукт', 'продукты')):
                    continue
                product = market_product_kind(name)
                value = float(quantity['value'].replace(',', '.'))
                if product and math.isfinite(value) and value > 0:
                    excerpt = sentence if sentence in scope else scope + '\n' + sentence
                    result.append((product, dict(metric='sales_growth', value=value, unit='percent',
                        period=period, country=country, published_at=published_at, excerpt=excerpt, measured=True)))
    result.extend(_marketplace_series(text, published_at))
    return tuple(result)


def _stamp(value):
    if not value:
        return None
    try:
        result = (datetime.strptime(value, '%Y%m%dT%H%M%SZ') if re.fullmatch(r'\d{8}T\d{6}Z', value)
                  else datetime.fromisoformat(value.replace('Z', '+00:00')))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _period_bounds(period):
    if window := re.fullmatch(r'P(\d{1,3})D/(20\d{2}-\d{2}-\d{2})', period):
        try:
            end = date.fromisoformat(window[2])
        except ValueError:
            return None
        days = int(window[1])
        return (end - timedelta(days=days - 1), end) if 1 <= days <= 400 else None
    bounds = []
    for part in period.split('/'):
        if re.fullmatch(r'20\d{2}-\d{2}-\d{2}', part):
            try:
                day = date.fromisoformat(part)
            except ValueError:
                return None
            bounds.append((day, day))
            continue
        match = re.fullmatch(r'(20\d{2})(?:-(Q[1-4]|0[1-9]|1[0-2]))?', part)
        if not match:
            return None
        year, section = int(match[1]), match[2]
        first, last = (1, 12) if not section else ((3 * int(section[1]) - 2, 3 * int(section[1]))
                                                  if section.startswith('Q') else (int(section), int(section)))
        bounds.append((date(year, first, 1), date(year, last, monthrange(year, last)[1])))
    if len(bounds) > 2 or bounds[0][0] > bounds[-1][0]:
        return None
    return bounds[0][0], bounds[-1][1]


def market_publication_possible(published, as_of):
    """A dated publication can document a historical interval retrospectively."""
    if not published:
        return True
    stamp = _stamp(published)
    return stamp is not None and MARKET_START <= stamp.date() <= as_of.date()


def normalize_search_date(value, as_of):
    """Resolve provider dates at ingestion so relative dates stay stable."""
    value = ' '.join(value.split()) if isinstance(value, str) else ''
    stamp = _stamp(value)
    if not stamp:
        match = re.fullmatch(r'(\d{1,3})\s+(day|week|hour|minute)s?\s+ago', value, re.I)
        if match:
            stamp = as_of - timedelta(**{match[2].casefold() + 's': int(match[1])})
        else:
            match = re.fullmatch(r'([a-z]+)\.?\s+(\d{1,2}),?\s+(20\d{2})', value, re.I)
            local_date = re.fullmatch(r'(\d{1,2})\s+(' + MONTH_WORD + r')\s+(20\d{2})', value, re.I)
            try:
                if match and (month := _ENGLISH_MONTH.get(match[1].casefold())):
                    stamp = datetime(int(match[3]), month, int(match[2]), tzinfo=timezone.utc)
                elif local_date:
                    month = next(i for i, pattern in enumerate(MONTHS, 1) if re.match(pattern, local_date[2], re.I))
                    stamp = datetime(int(local_date[3]), month, int(local_date[1]), tzinfo=timezone.utc)
                elif ',' in value:
                    stamp = parsedate_to_datetime(value)
            except (ValueError, TypeError, OverflowError):
                return ''
    return stamp.date().isoformat() if stamp else ''


def _current_fact(item, as_of):
    published = item.get('published_at') or ''
    if not market_publication_possible(published, as_of):
        return False
    stamp = _stamp(published)
    latest = stamp.date() if stamp else as_of.date()
    period = item.get('period') or ''
    if not period:
        return stamp is not None
    bounds = _period_bounds(period)
    if not bounds:
        return False
    first, last = bounds
    # A started period may be partial within the publication or assessment year.
    return MARKET_START <= first <= latest and last.year <= latest.year


def _number_belongs(product, sentence, number, offset, length):
    """Require a direct product in this clause and exclude undivided product lists."""
    mentions = _sentence_products(sentence)
    candidates = []
    for index, (start, end, name) in enumerate(mentions):
        if offset <= start < offset + length:
            distance = max(start - number.end(), number.start() - end, 0)
            candidates.append((distance, -len(name), index))
    if not candidates:
        return False
    index = min(candidates)[2]
    if mentions[index][2] != (market_product_kind(product) or normalize_product(product)):
        return False
    for left, right in ((index - 1, index), (index, index + 1)):
        if left < 0 or right >= len(mentions) or mentions[left][2] == mentions[right][2]:
            continue
        joined = PRODUCT_LIST_JOIN.fullmatch(sentence[mentions[left][1]:mentions[right][0]])
        if joined and all(_quantity_word(word.casefold())[1] in ('ADJF', 'PRTF') for word in joined[1].split()):
            return False
    start, end, _ = mentions[index]
    return not _unknown_coordinated_noun(sentence, start, end)


@lru_cache(maxsize=4096)
def _noun_cases(word):
    return {variant.tag.case for variant in _quantity_morphology().parse(word)
            if variant.tag.POS == 'NOUN' and variant.is_known}


def _unknown_coordinated_noun(sentence, start, end):
    left = LEFT_LIST_NOUN.search(sentence[:start])
    right = RIGHT_LIST_WORDS.match(sentence[end:])
    if not left and not right:
        return False
    product_words = re.findall(r'[а-яё]+', sentence[start:end].casefold())
    cases = next((cases for word in product_words if (cases := _noun_cases(word))), set())
    if not cases:
        return False
    if left and cases.intersection(_noun_cases(left['word'].casefold())):
        unit = SCALE_UNIT.fullmatch(left['word'])
        if not (unit and unit['unit'] and re.search(r'\d\s*$', sentence[:left.start()])):
            return True
    if right:
        words = re.findall(r'[а-яё-]+', right['words'].casefold())
        noun = next((word for word in words if not _is_adjectival_product_form(word)), '')
        if re.match(r'\s*[—–-]\s*(?:на\s+)?\d', sentence[end + right.end():], re.I):
            return False
        return bool(noun and cases.intersection(_noun_cases(noun)))
    return False


def bundle_budget(sentence, number, unit):
    """An entire equipment lot's budget cannot be one listed product's value."""
    if unit not in ('RUB', 'USD', 'EUR'):
        return False
    local, _ = _number_context(sentence, number)
    bundle = re.search(r'оборудован\w*\s+на\s+\d|(?:общ\w*|совокупн\w*)\s+стоимост\w*|стоимост\w*\s+комплект\w*', local, re.I)
    listed_goods = len(product_candidates(sentence)) >= 2 or bool(re.search(r',\s*[^.!?]{2,100}\s+и\s+', sentence, re.I))
    return bool(bundle and listed_goods)


def _metric_for(sentence, position, unit):
    choices = [(match.start() > position, abs(match.start() - position), name)
               for name, pattern in METRIC_WORDS.items()
               for match in pattern.finditer(sentence)]
    if not choices:
        return ''
    _, distance, metric = min(choices)
    if distance > 140:
        return ''
    price_distance = min((abs(match.start() - position) for match in PRICE.finditer(sentence)), default=9999)
    if price_distance < distance:
        return ''
    if unit == 'queries':
        return 'searches' if metric == 'searches' else ''
    if unit == 'orders':
        return 'orders' if metric in ('orders', 'sales', 'purchases') else ''
    if unit == 'mentions':
        return 'mentions'
    if unit == 'percent':
        return metric + '_growth' if metric not in ('mentions',) else ''
    return metric if metric in ('sales', 'purchases') else ''


def _metric_context(sentence, local, offset, position):
    local_position = position - offset
    # A contrast with its own metric ends the previous one. Only an explicit
    # dash omission, e.g. «ноутбуков — 100 штук», can inherit a preceding metric.
    if (offset and re.search(r'[—–-]\s*(?:на\s+)?$', local[:local_position], re.I)
            and not any(pattern.search(local) for pattern in METRIC_WORDS.values())):
        return sentence[:offset + len(local)], position
    return local, local_position


def _percentage_change(local, position, suffix, metric_context):
    if MARKET_SHARE.search(local) or re.match(r'\s*(?:рынка\b|пункт\w*\b|от\s+)', suffix, re.I):
        return False
    prefix = local[:position]
    if not re.search(r'(?:\b(?:на|составил\w*|достиг\w*|by|up|grew|rose|increased)|[+:])\s*$', prefix, re.I):
        return False
    return bool(GROWTH.search(metric_context))


def _structured(product, entry, text, published_at):
    if not isinstance(entry, dict):
        return None
    metric, unit, value = entry.get('metric'), entry.get('unit'), entry.get('value')
    period, country = str(entry.get('period', '')).strip(), str(entry.get('country', '')).strip()
    if metric not in METRICS or unit not in UNITS or not period or not country:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    if not re.fullmatch(r'20\d{2}(?:-(?:0[1-9]|1[0-2]|Q[1-4]))?(?:/20\d{2}(?:-(?:0[1-9]|1[0-2]))?)?', period):
        period = period_from('за ' + period)
        if not period:
            return None
    if metric.endswith('_growth') != (unit == 'percent'):
        return None
    if not metric.endswith('_growth') and unit not in METRIC_UNITS.get(metric, set()):
        return None
    excerpt = str(entry.get('excerpt') or text).strip()[:1000]
    if not usable_market_excerpt(excerpt) or not _has_product(product, excerpt):
        return None
    # The adapter's typed fields must agree with the preserved source excerpt.
    numbers, counted_numbers = [], []
    for match in NUMBER.finditer(excerpt):
        parsed = parse_number(match[0], excerpt)
        if parsed is None:
            continue
        scale = (SCALE_UNIT.match(excerpt[match.end():]).group('scale') or '').casefold()
        parsed *= _scale_multiplier(scale)
        numbers.append(parsed)
        if _counted_quantity(product, excerpt[match.end():]):
            counted_numbers.append(parsed)
    if not any(math.isclose(value, parsed, rel_tol=1e-12, abs_tol=1e-6) for parsed in numbers):
        return None
    unit_patterns = {'USD': r'\bUSD\b|\$|доллар', 'EUR': r'\bEUR\b|€|евро', 'RUB': r'руб|₽', 'kg': r'\bкг\b|\bkg\b|килограмм',
                     'orders': r'заказ', 'queries': r'запрос', 'mentions': r'упомин',
                     'contracts': r'контракт', 'percent': r'%|процент'}
    if unit != 'units' and not re.search(unit_patterns[unit], excerpt, re.I):
        return None
    if unit == 'units' and not any(math.isclose(value, parsed, rel_tol=1e-12, abs_tol=1e-6)
                                   for parsed in counted_numbers):
        return None
    if period != period_from(excerpt) and period not in excerpt:
        return None
    if country != _fact_market_country(excerpt):
        return None
    return dict(metric=metric, value=value, unit=unit, period=period[:100], country=country[:100],
                published_at=str(entry.get('published_at') or published_at), excerpt=excerpt,
                measured=metric != 'mentions')


def extract_observations(product, text, country='', published_at='', metadata=None, *, title='', reject=None):
    """Extract explicit typed numbers, otherwise keep one public demand signal."""
    output = [item for kind, item in reported_sales_growth(text, published_at)
              if kind == market_product_kind(product)]
    output.extend(item for kind, item in localized_claims(text, COUNTRY_NAMES, published_at)
                  if kind == market_product_kind(product))
    for entry in (metadata or {}).get('measurements', []):
        item = _structured(product, entry, text, published_at)
        if item:
            output.append(item)
    previous, previous_sentence = [], ''
    report_period = ''
    for sentence, original_sentence, actual_country in _market_facts(text, product, title):
        ellipsis = COUNTRY_ELLIPSIS.fullmatch(sentence)
        if ellipsis and original_sentence == previous_sentence and len(previous) == 1:
            prior = previous[0]
            unit = 'percent' if ellipsis['unit'] == '%' else 'units'
            actual_country = country_from(sentence)
            if (actual_country and prior['country'] != actual_country and prior['unit'] == unit
                    and (unit == 'percent' or not ellipsis['change'])):
                value = parse_number(ellipsis['number'], original_sentence)
                if value is not None and value > 0 and (unit == 'percent' or value.is_integer()):
                    output.append({**prior, 'value': value, 'country': actual_country,
                                   'excerpt': original_sentence[:1000]})
            continue
        previous, previous_sentence = [], original_sentence
        inherited_report_period, report_period = report_period, ''
        if SIGNAL.search(sentence) and GROWTH.search(sentence) and not _sentence_products(sentence):
            report_period = period_from(sentence)
        if not (SIGNAL.search(sentence) or TRANSACTION.search(sentence) or GROWTH.search(sentence)):
            continue
        if not _has_product(product, sentence):
            continue
        current = current_market_fact(sentence)
        declining = (not current and NEGATIVE.search(sentence) and not FORECAST.search(sentence)
                     and not HYPOTHETICAL_PURCHASE.search(sentence))
        if (not usable_market_excerpt(sentence) or _comparison_baseline(sentence)
                or not (current or declining)):
            if reject is not None:
                reason = ('forecast' if FORECAST.search(sentence) else 'decline' if NEGATIVE.search(sentence)
                          else 'excluded_claim')
                reject(reason)
            continue
        if not actual_country:
            if reject is not None:
                reject('geography_unproven')
        period = _claim_period(sentence) or (_claim_period(original_sentence) if not FORECAST.search(original_sentence) else '')
        if not period and (stamp := _stamp(published_at)):
            if match := re.search(MONTH_SPAN, sentence, re.I):
                period = _month_span(match, stamp.year)
            else:
                for month, pattern in enumerate(MONTHS, 1):
                    if re.search(r'\bв\s+' + pattern + r'\w*\b', sentence, re.I):
                        period = f'{stamp.year - (month > stamp.month)}-{month:02d}'
                        break
        years = list(_EXPLICIT_YEAR.finditer(sentence))
        sentence_measures = []
        date_spans = [match.span() for match in re.finditer(r'(?<!\d)20\d{2}-(?:0[1-9]|1[0-2])(?:-\d{2})?(?!\d)', sentence)]
        date_spans.extend(match.span() for match in YEAR_RANGE.finditer(sentence))
        trailing_years = len(years) > 1 and any(
            SCALE_UNIT.match(sentence[amount.end():])['unit']
            for amount in NUMBER.finditer(sentence, 0, years[0].start()))
        for match in NUMBER.finditer(sentence):
            if any(start <= match.start() and match.end() <= end for start, end in date_spans):
                continue
            if re.fullmatch(r'20\d{2}', match[0]) and (re.match(r'\s*г(?:од|\.)', sentence[match.end():], re.I)
                    or any(year.start(1) == match.start() for year in years)):
                continue
            local, offset = _number_context(sentence, match)
            if _comparison_baseline(local) or not _number_belongs(product, sentence, match, offset, len(local)):
                continue
            actual_period = _claim_period(local) or period
            if len(years) > 1:
                if trailing_years:
                    year = next((year for year in years if year.start() >= match.end()), None)
                else:
                    year = next((year for year in reversed(years) if year.end() <= match.start()), None)
                actual_period = year[1] if year else ''
            suffix = SCALE_UNIT.match(sentence[match.end():])
            scale, raw_unit = suffix.group('scale') or '', (suffix.group('unit') or '').casefold()
            prefix_currency = re.search(r'([$€])\s*$', sentence[:match.start()])
            if not raw_unit and prefix_currency:
                raw_unit = prefix_currency[1]
            value = parse_number(match[0], sentence)
            if value is None:
                continue
            value *= _scale_multiplier(scale)
            if not math.isfinite(value) or value <= 0:
                continue
            factor = (not raw_unit and value > 1 and not scale
                      and re.match(r'\s+раз(?:а)?\b', sentence[match.end():], re.I)
                      and re.search(r'\bв\s*$', sentence[:match.start()], re.I)
                      and GROWTH.search(local))
            if factor:
                unit, value = 'percent', (value - 1) * 100
            elif raw_unit.startswith(('%', 'процент')):
                unit = 'percent'
            elif raw_unit.startswith(('руб', '₽')):
                unit = 'RUB'
            elif raw_unit.startswith(('доллар', 'usd', '$')):
                unit = 'USD'
            elif raw_unit.startswith(('евро', 'eur', '€')):
                unit = 'EUR'
            elif 'запрос' in raw_unit:
                unit = 'queries'
            elif raw_unit.startswith('заказ'):
                unit = 'orders'
            elif raw_unit.startswith('упомин'):
                unit = 'mentions'
            elif raw_unit.startswith('контракт'):
                unit = 'contracts'
            elif raw_unit:
                unit = 'units'
                if not _counted_quantity(product, sentence[match.end():]):
                    continue
            else:
                # An explicit counted product, e.g. "продано 500 смартфонов".
                if not _counted_quantity(product, sentence[match.end():]):
                    continue
                unit = 'units'
            metric_context, metric_position = _metric_context(sentence, local, offset, match.start())
            metric = _metric_for(metric_context, metric_position, unit)
            if declining and (unit == 'percent' or not re.search(r'\b(?:до|to)\s*$', local[:match.start() - offset], re.I)):
                continue
            if not metric or not actual_period:
                if reject is not None:
                    reject('period_unproven' if metric else 'metric_unproven')
                continue
            if unit in ('RUB', 'USD', 'EUR'):
                # Unit prices are not the total value of a market's sales.
                after_currency = sentence[match.end() + suffix.end():]
                if re.match(r'\s*(?:за|/|на\s+од\w*)\s*', after_currency, re.I):
                    continue
                before_number = sentence[:match.start()].rstrip('$€ \t')
                if not re.search(r'(?:составил\w*|достиг\w*|на\s+сумм\w*|'
                                 r'об[ъь][её]м\w*[^.!?]{0,90}|'
                                 r'(?:продан\w*|закуплен\w*|куплен\w*)[^.!?]{0,70}\bна)\s*$',
                                 before_number, re.I):
                    continue
            if bundle_budget(sentence, match, unit):
                continue
            if unit in ('units', 'orders', 'queries', 'mentions', 'contracts') and not value.is_integer():
                continue
            if metric.endswith('_growth') and not factor and not _percentage_change(
                    local, match.start() - offset, sentence[match.end() + suffix.end():], metric_context):
                continue
            sentence_measures.append(dict(metric=metric, value=value, unit=unit, period=actual_period,
                country=actual_country, published_at=published_at, excerpt=sentence[:1000],
                measured=metric != 'mentions'))
        if len({name for _, _, name in _sentence_products(sentence)}) == 1:
            previous = sentence_measures
        if actual_country:
            output.extend(sentence_measures)
        if actual_country and current and not sentence_measures:
            if excerpt := _reported_product_excerpt(product, sentence, text):
                output.append(dict(metric='public_signal', value=None, unit='', period=period or inherited_report_period,
                    country=actual_country, published_at=published_at, excerpt=excerpt[:1000], measured=False))
            elif reject is not None:
                reject('demand_unproven')
    unique = {}
    for item in output:
        context = _event_context(text, title, item['excerpt'])
        key = event_key(product, item['metric'], item['value'], item['unit'], item['period'], item['country'],
                        item['excerpt'], context)
        unique.setdefault(key, {**item, 'event_key': key})
    return list(unique.values())


def _format_number(value):
    return f'{value:,.6f}'.rstrip('0').rstrip('.').replace(',', ' ').replace('.', ',')


def measurement_basis(item):
    scope = ''
    if re.search(r'\b(?:аналитик\w*|пресс-служб\w*)\s+' + _MARKETPLACES, item.get('excerpt') or '', re.I):
        scope = ' · выборка маркетплейса'
    elif item['unit'] == 'percent':
        for match in NUMBER.finditer(item.get('excerpt') or ''):
            value = parse_number(match[0], item.get('excerpt') or '')
            if value is not None and math.isclose(value, item['value'], rel_tol=1e-12):
                local, _ = _number_context(item['excerpt'], match)
                gender = re.search(r'\b(?:женск|мужск)\w*\s+[а-яё ]+', local, re.I)
                if gender:
                    scope = ' · ' + gender[0].strip()
                break
    period = item['period']
    if window := re.fullmatch(r'P(\d{1,3})D/(20\d{2}-\d{2}-\d{2})', period):
        period = f'{window[1]} дн. к {window[2]}'
    return f"{METRICS.get(item['metric'], item['metric'])}: {_format_number(item['value'])} {UNITS.get(item['unit'], item['unit'])}{scope} · {period} · {item['country']}"


DEMAND_METRICS = {'sales', 'purchases', 'orders', 'searches',
                  'sales_growth', 'purchases_growth', 'orders_growth', 'searches_growth'}


@lru_cache(maxsize=2048)
def _parsed_market_text(product, content, country, published_at, title=''):
    # Source text is part of the key, so edited sources are revalidated.
    # Extraction rules are fixed for the lifetime of this in-memory cache.
    return extract_observations(product, content, country, published_at, title=title)


@lru_cache(maxsize=1024)
def _parsed_declines(product, content, published_at, title):
    return tuple(market_declines(product, content, published_at, title=title))


def _validated_excerpt(item, as_of, *, store=None):
    excerpt = item.get('excerpt') or ''
    if is_statistics_url(item['url']) and _current_fact(item, as_of):
        return validate_retail_excerpt(item)
    # Local-language claims use their own strict grammar, including a named
    # country; do not require Russian lexical matching for those excerpts.
    local = any(kind == market_product_kind(item['name']) for kind, _ in
                localized_claims(excerpt, COUNTRY_NAMES, item['published_at']))
    if not usable_market_excerpt(excerpt) or not (local or _has_product(item['name'], excerpt)) or not _current_fact(item, as_of):
        return ''
    if item['metric'] == 'imports':
        return (excerpt if domain_of(item['url']) == 'comtradeapi.un.org'
                and _structured(item['name'], item, excerpt, item['published_at']) else '')
    args = (item['name'], item.get('text') or '', item.get('title') or '', excerpt,
            item['country'], item['published_at'] or '', item['period'], item['metric'],
            item['unit'], item['value'], item['measured'])
    if store is None or store.db.in_transaction:
        return _validate_saved_claim(*args)
    fingerprint = hashlib.sha256(json.dumps((MARKET_RULES_VERSION, args), ensure_ascii=False).encode()).hexdigest()
    key = 'market:validated:' + fingerprint
    cached = store.one('SELECT value FROM cache WHERE key=? AND expires_at>?', (key, as_of.timestamp()))
    if cached:
        try:
            value = json.loads(cached['value'])
            if isinstance(value, str):
                return value
        except (ValueError, TypeError):
            pass
    value = _validate_saved_claim(*args)
    store.execute('INSERT INTO cache(key,value,expires_at) VALUES(?,?,?) '
                  'ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
                  (key, json.dumps(value, ensure_ascii=False), as_of.timestamp() + 7 * 86400))
    return value


@lru_cache(maxsize=4096)
def _validate_saved_claim(name, source, title, excerpt, country, published, period, metric, unit, value, measured):
    public = metric == 'public_signal'
    decline = metric == 'demand_decline'
    if not (public or decline):
        if metric not in DEMAND_METRICS or not measured:
            return ''
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            return ''
        if unit in ('units', 'orders', 'queries', 'mentions', 'contracts') and not float(value).is_integer():
            return ''
    # Old typed rows must pass the corrected number/product association too.
    # A source can supply preceding context, but it cannot substitute a separate claim.
    saved = clean_text(excerpt).strip(' .!?')
    # Preserve context (including evidence of venue, buyer or export) whenever
    # this source contains the saved excerpt. Some legacy rows have excerpts
    # from an independent provider and their stored source contains a summary.
    scopes = [source] if source and saved in clean_text(source) else [excerpt, source]
    for content in scopes:
        parsed = (_parsed_declines(name, content, published, title) if decline else
                  _parsed_market_text(name, content, country, published, title))
        for row in parsed:
            if (row['metric'] == metric and (row['unit'] == unit or (decline and not measured))
                    and row['country'] == country and row['period'] == period
                    and (public or (decline and not measured) or
                         (row['value'] is not None and math.isclose(row['value'], value, rel_tol=1e-12)))):
                checked = clean_text(row['excerpt']).strip(' .!?')
                if not GENERAL_ARTICLE.search(row['excerpt']) and (checked in saved or saved in checked):
                    return row['excerpt']
    return ''


def market_declines(product, text, published_at, *, title=''):
    """Keep dated decreases and their explicitly associated magnitudes."""
    for sentence, _, country in _market_facts(text, product, title):
        sentence = sentence.strip()
        if (not sentence or len(sentence) > 1000 or not usable_market_excerpt(sentence)
                or not NEGATIVE.search(sentence) or not SIGNAL.search(sentence) or FORECAST.search(sentence)
                or PRICE.search(sentence) or MARKET_SHARE.search(sentence) or GENERAL_ARTICLE.search(sentence)
                or not _has_product(product, sentence)):
            continue
        period = period_from(sentence)
        if not country or not (period or published_at):
            continue
        value = None
        for number in NUMBER.finditer(sentence):
            suffix = SCALE_UNIT.match(sentence[number.end():])
            local, offset = _number_context(sentence, number)
            if (suffix['unit'] == '%' and NEGATIVE.search(local)
                    and _number_belongs(product, sentence, number, offset, len(local))
                    and (METRIC_WORDS['sales'].search(local) or METRIC_WORDS['purchases'].search(local)
                         or METRIC_WORDS['orders'].search(local) or re.search(r'\bспрос\b', local, re.I))
                    and re.search(r'(?:\b(?:на|by)\s+|[-−]\s*)$', sentence[:number.start()], re.I)):
                amount = parse_number(number[0], sentence)
                if amount is not None and 0 < amount <= 100:
                    value = -amount
                break
        unit = 'percent' if value is not None else ''
        yield dict(metric='demand_decline', value=value, unit=unit, period=period, country=country,
                   published_at=published_at, excerpt=sentence, measured=value is not None,
                   event_key=event_key(product, 'demand_decline', value, unit, period, country,
                                       sentence, _event_context(text, title, sentence)))


def market_assessment_key(countries):
    return 'market:assessment:v2:' + ','.join(sorted(set(countries)))


def market_assessment_facts(store, countries, *, facts=None, as_of=None):
    as_of = as_of or datetime.now(timezone.utc)
    facts = _accepted_facts(store, countries, as_of) if facts is None else facts
    positives = [item for item in facts if item['metric'] not in ('demand_decline', 'imports')]
    products = {}
    for item in sorted(positives, key=lambda row: (row['measured'], row['metric'].endswith('_growth'),
                                                  row['published_at'], -row['source_id']), reverse=True):
        group = products.setdefault(item['product_id'], [])
        if len(group) < 4 and not any(row['event_key'] == item['event_key'] for row in group):
            group.append(item)
    for row in facts:
        if row['metric'] == 'demand_decline' and (group := products.get(row['product_id'])):
            if len(group) < 5 and not any(item['metric'] == 'demand_decline' and item['excerpt'] == row['excerpt'] for item in group):
                group.insert(1, row)
    groups = list(products.values())
    fields = ('product_id', 'source_id', 'excerpt', 'metric', 'value', 'unit', 'period', 'country', 'published_at',
              'measured', 'url')
    return [dict({key: row[key] for key in fields}, product=row['name'])
            for position in range(5) for group in groups if position < len(group)
            for row in [group[position]]]


def _accepted_facts(store, countries, as_of, product_id=None, *, scoped=False):
    """One source-of-truth selection for ranking and its source preview."""
    if not countries:
        return []
    placeholders = ','.join('?' for _ in countries)
    products = store.query('SELECT id,name FROM products ORDER BY id')
    params = tuple(countries)
    selected_ids = ''
    if product_id is not None:
        product = next((row for row in products if row['id'] == product_id), None)
        if not product:
            return []
        kind = market_product_kind(product['name'])
        if not kind:
            return []
        ids = [row['id'] for row in products if market_product_kind(row['name']) == kind]
        selected_ids = ' AND {alias}.product_id IN (' + ','.join('?' for _ in ids) + ')'
        params += tuple(ids)
    scope_clause = ''
    if scoped:
        scope_clause = ''' AND EXISTS(SELECT 1 FROM market_observation_scopes scope
            WHERE scope.observation_id=o.id AND scope.source_id=s.id AND scope.countries=?)'''
    observations = store.query('''SELECT o.id AS observation_id,o.product_id,o.metric,o.value,o.unit,
        o.period,o.country,o.measured,o.event_key,o.created_at,p.name,
        COALESCE(l.source_id,o.source_id) AS source_id,
        COALESCE(NULLIF(l.excerpt,''),o.excerpt) AS excerpt,
        COALESCE(NULLIF(l.published_at,''),NULLIF(s.published_at,''),o.published_at) AS published_at,
        s.url,s.title,s.text,s.fetched_at
        FROM market_observations o JOIN products p ON p.id=o.product_id
        LEFT JOIN market_observation_sources l ON l.observation_id=o.id
        JOIN sources s ON s.id=COALESCE(l.source_id,o.source_id)
        WHERE o.country IN (''' + placeholders + ')' + selected_ids.format(alias='o') + scope_clause + '''
        AND (COALESCE(NULLIF(l.published_at,''),NULLIF(s.published_at,''),o.published_at) >= '2025' OR
             COALESCE(NULLIF(l.published_at,''),NULLIF(s.published_at,''),o.published_at) = '' OR
             LENGTH(COALESCE(NULLIF(l.published_at,''),NULLIF(s.published_at,''),o.published_at)) < 10)
        ORDER BY o.published_at DESC,o.created_at DESC,o.id DESC''',
                               params + (json.dumps(canonical_countries(countries), ensure_ascii=False),) if scoped else params)
    output = []
    for item in observations:
        if not market_product_kind(item['name']):
            continue
        excerpt = _validated_excerpt(item, as_of, store=store)
        if excerpt:
            output.append({**item, 'excerpt': excerpt})
    # Recheck legacy records from their saved text, without changing or deleting history.
    # This also recovers old reprints not yet linked to an existing observation.
    legacy = [] if scoped else store.query('''SELECT ms.product_id,p.name,ms.country,ms.created_at,ms.source_id,
        s.url,s.title,s.text,s.published_at,s.fetched_at,ms.description
        FROM market_signals ms JOIN products p ON p.id=ms.product_id
        JOIN sources s ON s.id=ms.source_id
        WHERE ms.country IN (''' + placeholders + ')' + selected_ids.format(alias='ms') + '''
        AND NOT EXISTS(SELECT 1 FROM market_observations o
            LEFT JOIN market_observation_sources l ON l.observation_id=o.id
            WHERE o.product_id=ms.product_id AND (o.source_id=ms.source_id OR l.source_id=ms.source_id))
        ORDER BY ms.created_at DESC,ms.id DESC''', params)
    for source in legacy:
        if not market_product_kind(source['name']):
            continue
        text = source['text'] or source['description'] or source['title'] or ''
        for extracted in _parsed_market_text(source['name'], text, source['country'], source['published_at'], source['title']):
            item = {**source, **extracted, 'observation_id': None}
            if item['country'] in countries:
                excerpt = _validated_excerpt(item, as_of, store=store)
                if excerpt:
                    output.append({**item, 'excerpt': excerpt})
    # Re-evaluate legacy identities without deleting any source link.
    for item in output:
        context = (item['excerpt'] if is_statistics_url(item['url']) else
                   _event_context(item.get('text') or '', item.get('title') or '', item['excerpt']))
        item['event_key'] = event_key(market_product_kind(item['name']), item['metric'], item['value'], item['unit'],
                                      item['period'], item['country'], item['excerpt'], context)
    # Aggregate old model-specific observations into the product kind without
    # changing or splitting any existing workspace.
    product_ids = {}
    for row in products:
        kind = market_product_kind(row['name'])
        if not kind:
            continue
        existing = product_ids.get(kind)
        if existing is None or (clean_text(row['name']) == kind and not existing[1]):
            product_ids[kind] = (row['id'], clean_text(row['name']) == kind, row['name'])
    for item in output:
        kind = market_product_kind(item['name'])
        selected = product_ids[kind]
        item['name'] = selected[2] if selected[1] else kind
        item['product_id'] = selected[0]
    unique = {}
    for item in output:
        unique.setdefault((item['product_id'], item['event_key'], item['url']), item)
    return list(unique.values())


def _public_basis(item):
    excerpt = item['excerpt']
    clauses = re.split(SENTENCE_BOUNDARY + r'|,\s+(?=[а-яёa-z])', excerpt, flags=re.I)
    matching = [part for part in clauses if _has_product(item['name'], part)]
    # Prefer the product's own concrete change over an introductory generic list.
    relevant = next((part for part in matching if re.search(r'\d+(?:[.,]\d+)?\s*(?:%|раз\w*)', part)),
                    matching[0] if matching else excerpt)
    kind = ' '.join(relevant.split())
    if re.search(r'оборудован\w*\s+на\s+\d', excerpt, re.I) and re.search(r'\bзакупк', excerpt, re.I):
        kind = 'Закупка комплекта оборудования'
    elif not GROWTH.search(relevant) and GROWTH.search(excerpt):
        kind = 'Интерес растёт: ' + kind
    if len(kind) > 160:
        kind = kind[:157].rstrip() + '…'
    period = item['period'] or item['published_at'][:10]
    return f"{kind} · {period} · {item['country']}"


def market_evidence(store, product_id, countries, as_of=None, *, review=None, scoped=False, source_ids=None):
    """Only sources backing accepted facts for this product, geography and window."""
    as_of = as_of or datetime.now(timezone.utc)
    sources = {}
    accepted = (_accepted_facts(store, countries, as_of, product_id, scoped=True) if scoped
                else _accepted_facts(store, countries, as_of, product_id))
    for item in accepted:
        if item['product_id'] != product_id or (source_ids is not None and item['source_id'] not in source_ids):
            continue
        source = sources.setdefault(item['url'], {key: item[key] for key in
            ('url', 'title', 'text', 'published_at', 'fetched_at')})
        source.setdefault('id', item['source_id'])
        source.setdefault('excerpts', [])
        if item['excerpt'] not in source['excerpts']:
            source['excerpts'].append(item['excerpt'])
    if review:
        review_ids = set(review['source_ids'])
        for item in market_assessment_facts(store, countries, as_of=as_of):
            if (item['product_id'] != product_id or item['source_id'] not in review_ids
                    or (source_ids is not None and item['source_id'] not in source_ids)):
                continue
            saved = store.one('SELECT id,url,title,text,fetched_at FROM sources WHERE id=?', (item['source_id'],))
            if saved:
                source = sources.setdefault(saved['url'], {**saved, 'published_at': item['published_at'], 'excerpts': []})
                if item['excerpt'] not in source['excerpts']:
                    source['excerpts'].append(item['excerpt'])
    for source in sources.values():
        source['excerpt'] = source['fact'] = '\n'.join(source['excerpts'])
    return sorted(sources.values(), key=lambda item: (item['published_at'], item['fetched_at'], item['url']), reverse=True)

def import_statistics(store, countries):
    """Historical imports are separate statistics, never current demand."""
    if not countries:
        return []
    placeholders = ','.join('?' for _ in countries)
    rows = store.query('''SELECT p.name,o.value,o.unit,o.period,o.country,o.excerpt,
        s.url,s.title,s.text,s.published_at,s.fetched_at,s.id
        FROM market_observations o JOIN products p ON p.id=o.product_id
        JOIN sources s ON s.id=o.source_id
        WHERE o.metric='imports' AND o.country IN (''' + placeholders + ''')
        ORDER BY o.period DESC,p.name,o.country,o.unit''', tuple(countries))
    for row in rows:
        row['fact'] = row['excerpt']
    return rows


def market_ranking(store, countries, limit=10, as_of=None, *, assessment=True, scoped=False):
    """Calculate a common 0–100 index from validated observations."""
    as_of = as_of or datetime.now(timezone.utc)
    facts = _accepted_facts(store, countries, as_of, scoped=True) if scoped else _accepted_facts(store, countries, as_of)
    by_product = defaultdict(list)
    indexed_facts = []
    for item in facts:
        published = _stamp(item['published_at'])
        latest = published.date() if published else as_of.date()
        interval = _period_bounds(item['period'] or '')
        fact_date = min(latest, interval[1]) if interval else latest
        if (as_of.date() - fact_date).days > MARKET_ACTIVITY_DAYS:
            continue
        metric = item['metric']
        change = (item['value'] if item['measured'] else -1 if metric == 'demand_decline' else
                  1 if GROWTH.search(item['excerpt']) else None) if (
                      metric.endswith('_growth') or metric in ('public_signal', 'demand_decline')) else None
        # A tender or a seller's narrow assortment has a different scope from
        # a market-level sales series. Keep it as activity and exclude its value
        # from cross-product volume comparisons.
        limited_scope = bool(re.search(
            r'\b(?:тендер\w*|контракт\w*|аукцион\w*|на\s+маркетплейс\w*|'
            r'(?:(?:по\s+)?данн(?:ые|ым)\s+|на\s+|аналитик\w*\s+|пресс-служб\w*\s+)'
            r'(?:аналитик\w*\s+)?' + _MARKETPLACES + r'|на\s+сумм\w*|'
            r'(?:восстановлен|складн|премиальн)\w*|(?:серия|модель)\s+[a-z])\b', item['excerpt'], re.I))
        comparable = bool(item['measured'] and item['period'] and not limited_scope)
        normalized = {**item, 'fact_date': fact_date, 'change': change, 'comparable': comparable,
                      'limited_scope': limited_scope, 'publisher': domain_of(item['url'])}
        indexed_facts.append(normalized)
        by_product[item['product_id']].append(normalized)
    indices = market_index(indexed_facts, countries, as_of.date())
    reviews = {}
    if assessment:
        cached = store.one('SELECT value FROM cache WHERE key=? AND expires_at>?',
                           (market_assessment_key(countries), as_of.timestamp()))
        if cached:
            try:
                data = json.loads(cached['value'])
                if data['facts'] == market_assessment_facts(store, countries, facts=facts, as_of=as_of):
                    reviews = {row['product_id']: row for row in data['reviews']}
            except (ValueError, KeyError, TypeError):
                pass
    unscored = [pid for pid, row in indices.items() if row['demand_percent'] is None]
    ranked = sorted((pid for pid in indices if indices[pid]['demand_percent'] is not None),
                    key=lambda pid: (-indices[pid]['demand_percent'], by_product[pid][0]['name'], pid))
    selected = ranked[:max(0, limit)]
    result = []
    for pid in selected:
        evidence = by_product[pid]
        direct = [row for row in evidence if row['metric'] not in ('imports', 'demand_decline')]
        detail = max(direct, key=lambda row: (row['measured'], row['fact_date'], -row['source_id']))
        basis = measurement_basis(detail) if detail['measured'] else _public_basis(detail)
        measures = {row['event_key']: {key: row[key] for key in (
            'observation_id', 'source_id', 'metric', 'value', 'unit', 'period', 'country', 'excerpt', 'url', 'published_at')}
                    for row in direct if row['measured']}
        originals = {}
        for row in direct:
            originals.setdefault(row['event_key'], row['publisher'])
        scored = indices[pid]
        scored_markets = [market['country'] for market in scored['index_inputs'] if market['index'] is not None]
        missing = [country for country in countries if country not in scored_markets]
        rank_reason = (f'Сопоставимые данные — {", ".join(scored_markets)}. Уверенность — {scored["confidence"]}. '
                       'Уровень спроса, динамика и импорт учитываются по сопоставимым данным.')
        if missing:
            rank_reason += (f' Для {", ".join(missing)} данных для оценки недостаточно. '
                            f'Коэффициент охвата — {scored["coverage_factor"]:.2f}.')
        row = {'id': pid, 'name': detail['name'], 'basis': basis, 'descriptions': basis, **scored,
               'measured': detail['measured'], 'measurements': list(measures.values()), 'rank_reason': rank_reason,
               'percent_basis': f'Индекс востребованности {scored["demand_percent"]:g}%\n{basis}',
               'count': len(set(originals.values())), 'source_ids': sorted({item['source_id'] for item in evidence})}
        if pid in reviews:
            row['trend'] = reviews[pid]
        result.append(row)
    preliminary = len(result) < limit or any(row['confidence'] == 'ограниченная' for row in result)
    caption = ('Индекс востребованности — сравнительная оценка по наблюдаемым рыночным данным. '
               '50% соответствует измеренной нейтральной динамике или середине сопоставимой выборки. '
               'При отсутствии измеримого основания индекс не рассчитывается. '
               'Индекс учитывает долю рынков с сопоставимыми наблюдениями. '
               'Уверенность указана отдельно для каждой группы.')
    ranked_ids = {row['id'] for row in result}
    publication_days = (_stamp(item['published_at'] or '') for item in facts if item['product_id'] in ranked_ids)
    newest = max((stamp.date() for stamp in publication_days if stamp), default=None)
    return {'rows': result, 'caption': caption, 'preliminary': preliminary, 'groups': len(ranked), 'evidence_groups': len(indices),
            'unscored_groups': [{'id': pid, 'name': by_product[pid][0]['name'],
                                 'index_inputs': indices[pid]['index_inputs']} for pid in unscored],
            'index_version': INDEX_VERSION, 'as_of': as_of.date().isoformat(),
            'latest_publication': newest.isoformat() if newest else None}
