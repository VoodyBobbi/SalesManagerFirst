"""Identifiers and names for the regions supported by market research."""
from dataclasses import dataclass
import re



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

# Qt can fall back to a different territory when asked for a Russian locale.
# Keep familiar Russian names as aliases of the stable territory identifiers.
_RUSSIAN_ALIASES = {'DE': 'Германия', 'FR': 'Франция', 'ES': 'Испания', 'IT': 'Италия',
                    'NL': 'Нидерланды', 'PT': 'Португалия', 'GB': 'Великобритания',
                    'US': 'США', 'CN': 'Китай', 'TR': 'Турция', 'IN': 'Индия'}
_STANDARD_LANGUAGES = {'DE': 'de', 'FR': 'fr', 'ES': 'es', 'IT': 'it', 'NL': 'nl',
                       'PT': 'pt', 'BR': 'pt', 'AT': 'de', 'MX': 'es', 'AR': 'es',
                       'TR': 'tr', 'CN': 'zh', 'JP': 'ja', 'KR': 'ko', 'GB': 'en', 'US': 'en'}


def _locale_records():
    # Keep the existing desktop territory names and ordering on Windows.
    # Headless research diagnostics can use the same CLDR concepts via Babel,
    # without importing a GUI toolkit. Babel is optional and is not required
    # by the Windows application.
    try:
        from PySide6.QtCore import QLocale
    except ModuleNotFoundError as exc:
        if exc.name not in ('PySide6', 'PySide6.QtCore'):
            raise
        from babel import Locale, UnknownLocaleError
        from babel.core import get_global
        english_names = Locale('en').territories
        russian_names = Locale('ru').territories
        languages = get_global('territory_languages')
        for iso, english in sorted(english_names.items()):
            if not re.fullmatch('[A-Z]{2}', iso) or iso == 'ZZ' or iso not in russian_names:
                continue
            options = languages.get(iso, {})
            # Prefer a national official language, then actual coverage.
            language = max(options, key=lambda item: (
                options[item].get('official_status') in ('official', 'de_facto_official'),
                options[item].get('population_percent', 0)), default='en')
            try:
                native = Locale.parse(language).territories.get(iso, '')
            except (UnknownLocaleError, ValueError):
                native = ''
            yield iso, english, russian_names[iso], native, language.split('_')[0]
        return
    for territory in QLocale.Country:
        iso = QLocale.territoryToCode(territory)
        if not re.fullmatch('[A-Z]{2}', iso) or iso == 'ZZ':
            continue
        english = QLocale.territoryToString(territory)
        locale = QLocale(QLocale.Language.AnyLanguage, territory)
        # Matching by territory alone can choose a regional dialect.
        if iso in _STANDARD_LANGUAGES:
            locale = QLocale(f'{_STANDARD_LANGUAGES[iso]}_{iso}')
        russian_locale = QLocale(f'ru_{iso}')
        russian = (russian_locale.nativeTerritoryName()
                   if russian_locale.territory() == territory and russian_locale.language() == QLocale.Language.Russian
                   else '')
        native = locale.nativeTerritoryName() if locale.territory() == territory else ''
        yield iso, english, russian, native, locale.bcp47Name().split('-')[0] if native else 'en'


for iso, english, russian, native, language in _locale_records():
    name = next((name for name, code in COUNTRY_CODES.items() if code == iso), russian or english)
    if name in COUNTRY_CODES and COUNTRY_CODES[name] != iso:
        name = english
    COUNTRY_CODES[name] = iso
    COUNTRY_ENGLISH[name] = english
    COUNTRY_NAMES[name] = tuple(dict.fromkeys(filter(None, (name, english, _RUSSIAN_ALIASES.get(iso), native))))
    COUNTRY_LANGUAGES[name] = language

COUNTRIES = [*DEFAULT_COUNTRIES, *sorted(set(COUNTRY_CODES) - set(DEFAULT_COUNTRIES))]
_COUNTRY_ALIASES = {alias.casefold(): name for name, aliases in COUNTRY_NAMES.items()
                    for alias in (*aliases, COUNTRY_CODES[name])}
_COUNTRY_ALIASES.update({name.casefold(): name for name in COUNTRIES})
_COUNTRY_ALIASES.update({iso.casefold(): name for name, iso in COUNTRY_CODES.items()})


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
