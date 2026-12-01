"""Identifiers and names for the regions supported by market research."""
from dataclasses import dataclass
import re

from PySide6.QtCore import QLocale


@dataclass(frozen=True)
class Region:
    iso: str
    wikidata: str
    comtrade: int
    english: str
    demonym: str
    names: str


REGIONS = {
    'Россия': Region('RU', 'Q159', 643, 'Russia', 'Russian', r'росси\w*|рф'),
    'Беларусь': Region('BY', 'Q184', 112, 'Belarus', 'Belarusian', r'беларус\w*|белорус\w*'),
    'Казахстан': Region('KZ', 'Q232', 398, 'Kazakhstan', 'Kazakh', r'казахстан\w*|қазақстан\w*'),
    'Армения': Region('AM', 'Q399', 51, 'Armenia', 'Armenian', r'армени\w*|армянск\w*|армяне|հայաստան\w*'),
    'Азербайджан': Region('AZ', 'Q227', 31, 'Azerbaijan', 'Azerbaijani', r'азербайджан\w*|azərbaycan\w*'),
    'Кыргызстан': Region('KG', 'Q813', 417, 'Kyrgyzstan', 'Kyrgyz', r'кыргыз\w*|киргиз\w*'),
    'Молдова': Region('MD', 'Q217', 498, 'Moldova', 'Moldovan', r'молдов\w*|молдави\w*|молдавск\w*|молдаване'),
    'Таджикистан': Region('TJ', 'Q863', 762, 'Tajikistan', 'Tajik', r'таджик\w*|тоҷикистон\w*'),
    'Туркменистан': Region('TM', 'Q874', 795, 'Turkmenistan', 'Turkmen', r'туркмен\w*|türkmenistan\w*'),
    'Узбекистан': Region('UZ', 'Q265', 860, 'Uzbekistan', 'Uzbek', r'узбек\w*|ўзбекистон\w*|o[ʻʼ‘’\x27]zbekiston\w*'),
}
DEFAULT_COUNTRIES = tuple(REGIONS)
COUNTRY_CODES = {name: region.iso for name, region in REGIONS.items()}
COUNTRY_QIDS = {name: region.wikidata for name, region in REGIONS.items()}
COUNTRY_NAMES = {}
COUNTRY_ENGLISH = {}
COUNTRY_LANGUAGES = {}
for territory in QLocale.Country:
    iso = QLocale.territoryToCode(territory)
    if not re.fullmatch('[A-Z]{2}', iso) or iso == 'ZZ':
        continue
    locale = QLocale(QLocale.Language.AnyLanguage, territory)
    english = QLocale.territoryToString(territory)
    russian_locale = QLocale(f'ru_{iso}')
    russian = (russian_locale.nativeTerritoryName()
               if russian_locale.territory() == territory else '')
    name = next((name for name, code in COUNTRY_CODES.items() if code == iso), russian or english)
    if name in COUNTRY_CODES and COUNTRY_CODES[name] != iso:
        name = english
    COUNTRY_CODES[name] = iso
    COUNTRY_ENGLISH[name] = english
    native = locale.nativeTerritoryName() if locale.territory() == territory else ''
    COUNTRY_NAMES[name] = tuple(dict.fromkeys(filter(None, (name, english, native))))
    COUNTRY_LANGUAGES[name] = locale.bcp47Name().split('-')[0] if native else 'en'

COUNTRIES = [*DEFAULT_COUNTRIES, *sorted(set(COUNTRY_CODES) - set(DEFAULT_COUNTRIES))]
_COUNTRY_ALIASES = {alias.casefold(): name for name, aliases in COUNTRY_NAMES.items()
                    for alias in (*aliases, COUNTRY_CODES[name])}
_COUNTRY_ALIASES.update({name.casefold(): name for name in COUNTRIES})
_COUNTRY_ALIASES.update({iso.casefold(): name for name, iso in COUNTRY_CODES.items()})
_COUNTRY_ALIASES.update({'великобритания': _COUNTRY_ALIASES['gb'], 'сша': _COUNTRY_ALIASES['us'],
                         'германия': _COUNTRY_ALIASES['de'], 'франция': _COUNTRY_ALIASES['fr']})


def canonical_countries(countries, *, preserve_order=False):
    names = dict.fromkeys(_COUNTRY_ALIASES.get(str(value).strip().casefold()) for value in countries)
    if preserve_order:
        return [name for name in names if name]
    return [name for name in COUNTRIES if name in names]


RESIDENT_NAMES = {
    'Россия': r'россиян(?:е|ин|ка)',
    'Беларусь': r'белорус(?:ы|ка)?',
    'Казахстан': r'казахстанц(?:ы|ами)|казахстанец',
    'Армения': r'армяне',
    'Азербайджан': r'азербайджанц(?:ы|ами)|азербайджанец',
    'Кыргызстан': r'кыргызстанц(?:ы|ами)|кыргызстанец',
    'Молдова': r'молдаване',
    'Таджикистан': r'таджикистанц(?:ы|ами)|таджикистанец',
    'Туркменистан': r'туркменистанц(?:ы|ами)|туркменистанец',
    'Узбекистан': r'узбекистанц(?:ы|ами)|узбекистанец',
}

# Foreign markets are recognized so their facts do not inherit a selected market.
COUNTRY_PATTERNS = {
    **{name: rf'\b(?:{"|".join(map(re.escape, aliases))})\b' for name, aliases in COUNTRY_NAMES.items()
       if name not in DEFAULT_COUNTRIES},
    **{name: rf'\b(?:{region.names}|{region.english}|{region.demonym})\b'
       for name, region in REGIONS.items()},
    'Индия': r'\b(?:инди[яиюей]|индийск\w*|india|indian)\b',
    'Китай': r'\b(?:кита[йяею]\w*|китайск\w*|china|chinese)\b',
    'США': r'\b(?:сша|соедин[её]нн\w*\s+штат\w*|usa|united states)\b',
    'Евросоюз': r'\b(?:евросоюз\w*|европейск\w*\s+союз\w*|ес|european union)\b',
    'Грузия': r'\b(?:грузи\w*|грузинск\w*|georgia|georgian)\b',
    'Турция': r'\b(?:турци\w*|турецк\w*|türkiye|turkey|turkish)\b',
    'Украина': r'\b(?:украин\w*|ukraine|ukrainian)\b',
}
