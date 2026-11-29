"""Identifiers and names for the regions supported by market research."""
from dataclasses import dataclass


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
COUNTRIES = list(REGIONS)
COUNTRY_CODES = {name: region.iso for name, region in REGIONS.items()}
COUNTRY_QIDS = {name: region.wikidata for name, region in REGIONS.items()}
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
