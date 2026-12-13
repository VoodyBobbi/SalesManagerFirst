"""Supported markets and separate aliases used to identify source geography."""
from dataclasses import dataclass
import json
import re

from .country_names import FOREIGN_PLACES

@dataclass(frozen=True)
class Region:
    iso: str
    iso3: str
    wikidata: str
    comtrade: int
    english: str
    demonym: str
    names: str
    language: str
    local_names: tuple[str, ...] = ()


REGIONS = {
    'Россия': Region('RU', 'RUS', 'Q159', 643, 'Russia', 'Russian', r'росси\w*|рф', 'ru',
                     ('Российская Федерация', 'Russian Federation', 'РФ')),
    'Беларусь': Region('BY', 'BLR', 'Q184', 112, 'Belarus', 'Belarusian', r'беларус\w*|белорус\w*', 'be',
                       ('Белоруссия', 'Беларусі', 'Беларусь')),
    'Казахстан': Region('KZ', 'KAZ', 'Q232', 398, 'Kazakhstan', 'Kazakh', r'казахстан\w*|қазақстан\w*', 'kk',
                        ('Қазақстан',)),
    'Армения': Region('AM', 'ARM', 'Q399', 51, 'Armenia', 'Armenian', r'армени\w*|армянск\w*|армяне|հայաստան\w*', 'hy',
                      ('Հայաստան',)),
    'Азербайджан': Region('AZ', 'AZE', 'Q227', 31, 'Azerbaijan', 'Azerbaijani', r'азербайджан\w*|azərbaycan\w*', 'az',
                         ('Azərbaycan',)),
    'Кыргызстан': Region('KG', 'KGZ', 'Q813', 417, 'Kyrgyzstan', 'Kyrgyz', r'кыргыз\w*|киргиз\w*', 'ky',
                         ('Киргизия', 'Кыргызстан', 'Kyrgyz Republic')),
    'Молдова': Region('MD', 'MDA', 'Q217', 498, 'Moldova', 'Moldovan', r'молдов\w*|молдави\w*|молдавск\w*|молдаване', 'ro',
                      ('Молдавия', 'Republica Moldova')),
    'Таджикистан': Region('TJ', 'TJK', 'Q863', 762, 'Tajikistan', 'Tajik', r'таджик\w*|тоҷикистон\w*', 'tg',
                          ('Тоҷикистон',)),
    'Туркменистан': Region('TM', 'TKM', 'Q874', 795, 'Turkmenistan', 'Turkmen', r'туркмен\w*|türkmenistan\w*', 'tk',
                           ('Türkmenistan',)),
    'Узбекистан': Region('UZ', 'UZB', 'Q265', 860, 'Uzbekistan', 'Uzbek', r'узбек\w*|ўзбекистон\w*|o[ʻʼ‘’\x27]zbekiston\w*', 'uz',
                         ('Ўзбекистон', 'Oʻzbekiston')),
}
DEFAULT_COUNTRIES = tuple(REGIONS)
COUNTRY_CODES = {name: region.iso for name, region in REGIONS.items()}
COUNTRY_QIDS = {name: region.wikidata for name, region in REGIONS.items()}
COUNTRY_ENGLISH = {name: region.english for name, region in REGIONS.items()}
COUNTRY_LANGUAGES = {name: region.language for name, region in REGIONS.items()}
COUNTRIES = DEFAULT_COUNTRIES

_FOREIGN_NAMES = {
    'CN': 'Китай', 'DE': 'Германия', 'ES': 'Испания', 'FR': 'Франция', 'GB': 'Великобритания',
    'GE': 'Грузия', 'IN': 'Индия', 'IT': 'Италия', 'NL': 'Нидерланды', 'PT': 'Португалия',
    'TR': 'Турция', 'UA': 'Украина', 'US': 'США',
}
COUNTRY_NAMES = {
    **{_FOREIGN_NAMES.get(iso, aliases[0]): aliases for iso, aliases in FOREIGN_PLACES.items()},
    **{name: (name, region.english, *region.local_names) for name, region in REGIONS.items()},
}
_COUNTRY_ALIASES = {alias.casefold(): name for name, aliases in COUNTRY_NAMES.items() for alias in (*aliases, name)}
_COUNTRY_ALIASES.update({iso.lower(): _FOREIGN_NAMES.get(iso, aliases[0]) for iso, aliases in FOREIGN_PLACES.items()})
_COUNTRY_ALIASES.update({iso.lower(): name for name, iso in COUNTRY_CODES.items()})


def recognized_countries(countries):
    """Resolve source declarations, including countries outside the research scope."""
    names = dict.fromkeys(_COUNTRY_ALIASES.get(str(value).strip().casefold()) for value in countries)
    return [name for name in names if name]


def canonical_countries(countries, *, preserve_order=False):
    """Resolve research scope, accepting only the ten supported markets."""
    names = recognized_countries(countries)
    ordering = names if preserve_order else COUNTRIES
    return [name for name in ordering if name in names and name in REGIONS]


def saved_research_countries(value):
    """Validate a saved scope without silently shrinking its queue."""
    try:
        countries = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(countries, list) or not countries:
        return []
    if any(not isinstance(country, str) or not canonical_countries([country])
           for country in countries):
        return []
    return canonical_countries(countries)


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
    **{name: rf'\b(?:{"|".join(map(re.escape, (name, *aliases)))})\b' for name, aliases in COUNTRY_NAMES.items()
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
    'Германия': r'\b(?:германи\w*|germany|deutschland|german)\b',
    'Франция': r'\b(?:франци\w*|france|french)\b',
    'Испания': r'\b(?:испани\w*|spain|españa|spanish)\b',
    'Италия': r'\b(?:итали\w*|italy|italia|italian)\b',
    'Нидерланды': r'\b(?:нидерланд\w*|голланди\w*|(?:the )?netherlands|nederland|dutch)\b',
    'Португалия': r'\b(?:португали\w*|portugal|portuguese)\b',
    'Великобритания': r'\b(?:великобритани\w*|united kingdom|great britain|british)\b',
}
