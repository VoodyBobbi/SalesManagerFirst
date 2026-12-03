"""Conservative, explicit local-language sales claims.

These grammars are an additional path, not translations inferred by a model.
Only an entire claim with a named consumption market, product, period and
reported sales or change in sales qualifies.
"""
import re
import unicodedata
from functools import lru_cache

from .market_numbers import NUMBER, parse_number
from .normalization import market_product_kind

# Search hints are not observations. Keep exact singular/collective names in
# language-specific groups, without guessing a product from a broad category.
_QUERY_NAMES = {
    'велосипед': ('bicycle', 'Fahrrad', 'vélo', 'bicicleta', 'bicicletta', 'fiets', 'bicicleta'),
    'смартфон': ('smartphone', 'Smartphone', 'smartphone', 'teléfono inteligente', 'smartphone', 'smartphone', 'smartphone'),
    'ноутбук': ('laptop', 'Laptop', 'ordinateur portable', 'ordenador portátil', 'computer portatile', 'laptop', 'computador portátil'),
    'пылесос': ('vacuum cleaner', 'Staubsauger', 'aspirateur', 'aspiradora', 'aspirapolvere', 'stofzuiger', 'aspirador'),
    'холодильник': ('refrigerator', 'Kühlschrank', 'réfrigérateur', 'frigorífico', 'frigorifero', 'koelkast', 'frigorífico'),
    'стиральная машина': ('washing machine', 'Waschmaschine', 'machine à laver', 'lavadora', 'lavatrice', 'wasmachine', 'máquina de lavar roupa'),
    'кофе': ('coffee', 'Kaffee', 'café', 'café', 'caffè', 'koffie', 'café'),
    'чай': ('tea', 'Tee', 'thé', 'té', 'tè', 'thee', 'chá'),
    'мука': ('flour', 'Mehl', 'farine', 'harina', 'farina', 'meel', 'farinha'),
    'сахар': ('sugar', 'Zucker', 'sucre', 'azúcar', 'zucchero', 'suiker', 'açúcar'),
    'мотоцикл': ('motorcycle', 'Motorrad', 'moto', 'motocicleta', 'motocicletta', 'motorfiets', 'motocicleta'),
    'книга': ('book', 'Buch', 'livre', 'libro', 'libro', 'boek', 'livro'),
}
_QUERY_LANGUAGES = ('en', 'de', 'fr', 'es', 'it', 'nl', 'pt')

# Exact query terms and inflected forms for the principal local languages.
# Statistical classifications and the general Russian parser supply further
# product categories independently of this vocabulary.
_LOCAL_PRODUCT_FORMS = {
    'be': {'смартфон': ('смартфон', 'смартфонаў'), 'велосипед': ('веласіпед', 'веласіпедаў'),
           'ноутбук': ('ноўтбук', 'ноўтбукаў'), 'мука': ('мука', 'мукі'), 'сахар': ('цукар', 'цукру'),
           'кофе': ('кава', 'кавы'), 'чай': ('чай', 'чаю'), 'холодильник': ('халадзільнік', 'халадзільнікаў'),
           'строительные материалы': ('будаўнічыя матэрыялы',), 'бытовая техника': ('бытавая тэхніка',)},
    'kk': {'смартфон': ('смартфон', 'смартфондар'), 'велосипед': ('велосипед', 'велосипедтер'),
           'ноутбук': ('ноутбук', 'ноутбуктер'), 'мука': ('ұн',), 'сахар': ('қант',), 'кофе': ('кофе',),
           'чай': ('шай',), 'холодильник': ('тоңазытқыш',), 'строительные материалы': ('құрылыс материалдары',),
           'бытовая техника': ('тұрмыстық техника',)},
    'hy': {'смартфон': ('սմարթֆոն', 'սմարթֆոնների'), 'велосипед': ('հեծանիվ', 'հեծանիվների'),
           'ноутбук': ('նոթբուք', 'նոթբուքների'), 'мука': ('ալյուր', 'ալյուրի'), 'сахар': ('շաքար', 'շաքարի'),
           'кофе': ('սուրճ', 'սուրճի'), 'чай': ('թեյ', 'թեյի'), 'холодильник': ('սառնարան', 'սառնարանների'),
           'строительные материалы': ('շինանյութեր',), 'бытовая техника': ('կենցաղային տեխնիկա',)},
    'az': {'смартфон': ('smartfon', 'smartfonların'), 'велосипед': ('velosiped', 'velosipedlərin'),
           'ноутбук': ('noutbuk', 'noutbukların'), 'мука': ('un', 'unun'), 'сахар': ('şəkər', 'şəkərin'),
           'кофе': ('qəhvə', 'qəhvənin'), 'чай': ('çay', 'çayın'), 'холодильник': ('soyuducu', 'soyuducuların'),
           'строительные материалы': ('tikinti materialları',), 'бытовая техника': ('məişət texnikası',)},
    'ky': {'смартфон': ('смартфон', 'смартфондордун'), 'велосипед': ('велосипед', 'велосипеддердин'),
           'ноутбук': ('ноутбук', 'ноутбуктардын'), 'мука': ('ун', 'ундун'), 'сахар': ('кант', 'канттын'),
           'кофе': ('кофе',), 'чай': ('чай',), 'холодильник': ('муздаткыч',),
           'строительные материалы': ('курулуш материалдары',), 'бытовая техника': ('тиричилик техникасы',)},
    'ro': {'смартфон': ('smartphone', 'smartphone-uri'), 'велосипед': ('bicicletă', 'biciclete'),
           'ноутбук': ('laptop', 'laptopuri'), 'мука': ('făină',), 'сахар': ('zahăr',),
           'кофе': ('cafea',), 'чай': ('ceai',), 'холодильник': ('frigider', 'frigidere'),
           'строительные материалы': ('materiale de construcții',), 'бытовая техника': ('electrocasnice',)},
    'tg': {'смартфон': ('смартфон', 'смартфонҳо'), 'велосипед': ('дучарха', 'дучархаҳо'),
           'ноутбук': ('ноутбук', 'ноутбукҳо'), 'мука': ('орд',), 'сахар': ('шакар',),
           'кофе': ('қаҳва',), 'чай': ('чой',), 'холодильник': ('яхдон', 'яхдонҳо'),
           'строительные материалы': ('масолеҳи сохтмонӣ',), 'бытовая техника': ('техникаи маишӣ',)},
    'tk': {'смартфон': ('smartfon', 'smartfonlaryň'), 'велосипед': ('welosiped', 'welosipedleriň'),
           'ноутбук': ('noutbuk', 'noutbuklaryň'), 'мука': ('un', 'unuň'), 'сахар': ('şeker', 'şekeriň'),
           'кофе': ('kofe',), 'чай': ('çaý',), 'холодильник': ('sowadyjy',),
           'строительные материалы': ('gurluşyk materiallary',), 'бытовая техника': ('durmuş tehnikasy',)},
    'uz': {'смартфон': ('smartfon', 'smartfonlar'), 'велосипед': ('velosiped', 'velosipedlar'),
           'ноутбук': ('noutbuk', 'noutbuklar'), 'мука': ('un',), 'сахар': ('shakar',),
           'кофе': ('qahva',), 'чай': ('choy',), 'холодильник': ('muzlatkich', 'muzlatkichlar'),
           'строительные материалы': ('qurilish materiallari',), 'бытовая техника': ('maishiy texnika',)},
}


def local_product_name(product, language):
    """Return an exact known query term, or no translation."""
    key = _key(product)
    if local := _LOCAL_PRODUCT_FORMS.get(language, {}).get(key):
        return local[0]
    names = _QUERY_NAMES.get(key)
    if names and language in _QUERY_LANGUAGES:
        return names[_QUERY_LANGUAGES.index(language)]
    return ''


def _key(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().translate(_APOSTROPHES).split())


_APOSTROPHES = str.maketrans('ʻʼ‘’', "''''")


# Restrict every grammar to its own language. For example, German "Tee"
# must not be interpreted as tea in an English claim about a different good.
_EXTRA_FORMS = {
    'en': {'bicycles': 'велосипед', 'smartphones': 'смартфон', 'laptops': 'ноутбук',
           'vacuum cleaners': 'пылесос', 'refrigerators': 'холодильник',
           'washing machines': 'стиральная машина', 'motorcycles': 'мотоцикл', 'books': 'книга'},
    'de': {'fahrräder': 'велосипед', 'fahrrädern': 'велосипед', 'smartphones': 'смартфон',
           'laptops': 'ноутбук', 'kühlschränke': 'холодильник', 'kühlschränken': 'холодильник',
           'waschmaschinen': 'стиральная машина', 'motorräder': 'мотоцикл',
           'motorrädern': 'мотоцикл', 'bücher': 'книга', 'büchern': 'книга'},
    'fr': {'vélos': 'велосипед', 'bicyclette': 'велосипед', 'bicyclettes': 'велосипед',
           'smartphones': 'смартфон', 'ordinateurs portables': 'ноутбук',
           'aspirateurs': 'пылесос', 'réfrigérateurs': 'холодильник',
           'machines à laver': 'стиральная машина', 'motos': 'мотоцикл', 'livres': 'книга'},
    'es': {'bicicletas': 'велосипед', 'teléfonos inteligentes': 'смартфон',
           'ordenadores portátiles': 'ноутбук', 'aspiradoras': 'пылесос',
           'frigoríficos': 'холодильник', 'lavadoras': 'стиральная машина',
           'motocicletas': 'мотоцикл', 'libros': 'книга'},
    'it': {'biciclette': 'велосипед', 'frigoriferi': 'холодильник',
           'lavatrici': 'стиральная машина', 'motociclette': 'мотоцикл', 'libri': 'книга'},
    'nl': {'fietsen': 'велосипед', 'koelkasten': 'холодильник',
           'wasmachines': 'стиральная машина', 'motorfietsen': 'мотоцикл', 'boeken': 'книга'},
    'pt': {'bicicletas': 'велосипед', 'motocicletas': 'мотоцикл', 'livros': 'книга'},
}
_PRODUCTS_BY_LANGUAGE = {
    lang: {**{_key(forms[index]): product for product, forms in _QUERY_NAMES.items()},
           **_EXTRA_FORMS[lang]}
    for index, lang in enumerate(_QUERY_LANGUAGES)
}
_PRODUCTS_BY_LANGUAGE.update({
    language: {_key(form): product for product, forms in products.items() for form in forms}
    for language, products in _LOCAL_PRODUCT_FORMS.items()
})
_COUNTRY = r'(?P<country>[^,;:.!?\d]{2,60}?)'
_YEAR = r'(?P<year>20\d{2})'
_NUMBER = r'(?P<amount>\d+(?:[.,]\d+)?)\s*%'
_THOUSAND = r'thousand|mille|mil|тыс\.?|тысяч\w*|мың|миң|հազար|min|ҳазор|müň|ming|mii'
_MILLION = r'mio\.|million(?:en|s|es|i)?|mill(?:ió|o)n(?:es)?|млн\.?|mln\.?|мільён\w*|миллион\w*|միլիոն|milyon|milioane?'
_BILLION = r'billion|млрд\.?|milyard|milliard|miliarde?'
_KILOGRAM = r'kg|кг|kilogram(?:me?s?)?'
_TONNE = r'ton(?:ne)?s?|тонн?\w*|tonn?a|ton[ăe]'
_UNITS = (r'(?P<amount>' + NUMBER.pattern + r')(?P<scale>\s+(?:' + _THOUSAND + '|' + _MILLION + '|' + _BILLION + '))?'
          r'(?:\s+(?P<unit>дана|даана|dona|шт\.?|адзінак|ədəd|sany|адад|հատ|'
          + _KILOGRAM + '|' + _TONNE + '))?')
# Require a past-tense change in completed sales; no forecasts, shares,
# exports, currency values or truncated subordinate clauses.
_GRAMMAR_TEMPLATES = {
    'de': r'in\s+<country>\s+(?:stiegen|erhöhten sich)\s+die\s+verkäufe\s+von\s+<product>\s+(?:im jahr\s+)?<year>\s+um\s+<number>',
    'fr': r"en\s+<country>\s*,\s*les ventes\s+(?:de|d[’'])\s*<product>\s+ont augmenté de\s+<number>\s+en\s+<year>",
    'es': r'en\s+<country>\s*,\s*las ventas de\s+<product>\s+aumentaron\s+(?:un\s+|en\s+)?<number>\s+en\s+<year>',
    'en': r'in\s+<country>\s*,\s*sales of\s+<product>\s+(?:rose|increased|grew) by\s+<number>\s+in\s+<year>',
    'it': r'in\s+<country>\s*,\s*le vendite di\s+<product>\s+sono aumentate del\s+<number>\s+nel\s+<year>',
    'nl': r'in\s+<country>\s*,\s*de verkoop van\s+<product>\s+steeg met\s+<number>\s+in\s+<year>',
    'pt': r'em\s+<country>\s*,\s*as vendas de\s+<product>\s+aumentaram\s+(?:em\s+)?<number>\s+em\s+<year>',
    'be': r'у\s+<country>\s+ў\s+<year>\s+годзе\s+продажы\s+<product>\s+выраслі\s+на\s+<number>',
    'kk': r'<country>да\s+<year>\s+жылы\s+<product>\s+сатылымы\s+<number>\s*[-–]?ға\s+өсті',
    'hy': r'<country>ում\s+<year>\s+թվականին\s+<product>\s+վաճառքն?\s+աճել\s+է\s+<number>[-–]?ով',
    'az': r'<country>da\s+<year>-ci\s+ildə\s+<product>\s+satışı\s+<number>\s+artıb',
    'ky': r'<country>да\s+<year>[- ]жылы\s+<product>\s+сатуу\s+<number>га\s+өстү',
    'ro': r'în\s+<country>,\s*vânzările\s+de\s+<product>\s+au\s+crescut\s+cu\s+<number>\s+în\s+<year>',
    'tg': r'дар\s+<country>\s+соли\s+<year>\s+фурӯши\s+<product>\s+ба\s+<number>\s+афзуд',
    'tk': r'<country>da\s+<year>-nji\s+ýylda\s+<product>\s+satuwy\s+<number>\s+artdy',
    'uz': r'<country>da\s+<year>[- ]yilda\s+<product>\s+sotuvi\s+<number>ga\s+oshdi',
}
_VOLUME_TEMPLATES = {
    'de': r'in\s+<country>\s+wurden\s+(?:im jahr\s+)?<year>\s+<units>\s+<product>\s+verkauft',
    'en': r'in\s+<country>,\s*<units>\s+<product>\s+were sold in\s+<year>',
    'fr': r'en\s+<country>,\s*<units>\s+(?:de\s+)?<product>\s+ont été vendus? en\s+<year>',
    'es': r'en\s+<country>,\s*se vendieron\s+<units>\s+(?:de\s+)?<product>\s+en\s+<year>',
    'it': r'in\s+<country>,\s*sono stat[ie] vendut[ie]\s+<units>\s+(?:di\s+)?<product>\s+nel\s+<year>',
    'nl': r'in\s+<country>\s+werden\s+in\s+<year>\s+<units>\s+<product>\s+verkocht',
    'pt': r'em\s+<country>,\s*foram vendid[oa]s\s+<units>\s+(?:de\s+)?<product>\s+em\s+<year>',
    'be': r'у\s+<country>\s+ў\s+<year>\s+годзе\s+(?:было\s+)?прададзена\s+<units>\s+<product>',
    'kk': r'<country>да\s+<year>\s+жылы\s+<units>\s+<product>\s+сатылды',
    'hy': r'<country>ում\s+<year>\s+թվականին\s+վաճառվել\s+է\s+<units>\s+<product>',
    'az': r'<country>da\s+<year>-ci\s+ildə\s+<units>\s+<product>\s+satılıb',
    'ky': r'<country>да\s+<year>[- ]жылы\s+<units>\s+<product>\s+сатылды',
    'ro': r'în\s+<country>,\s*în\s+<year>\s+au\s+fost\s+vândute\s+<units>\s+(?:de\s+)?<product>',
    'tg': r'дар\s+<country>\s+соли\s+<year>\s+<units>\s+<product>\s+фурӯхта\s+шуд',
    'tk': r'<country>da\s+<year>-nji\s+ýylda\s+<units>\s+<product>\s+satyldy',
    'uz': r'<country>da\s+<year>[- ]yilda\s+<units>\s+<product>\s+sotildi',
}
_VOLUME_GERMAN_YEAR_FIRST = r'<year>\s+wurden\s+in\s+<country>\s+<units>\s+<product>\s+verkauft'
_PRODUCT = r"(?P<product>[^\W\d_]+(?:[ -][^\W\d_]+|['ʻ’][^\W\d_]+){0,6})"
_GRAMMARS = tuple((lang, metric, re.compile(template.replace('<country>', _COUNTRY)
    .replace('<product>', _PRODUCT)
    .replace('<year>', _YEAR).replace('<number>', _NUMBER).replace('<units>', _UNITS), re.I))
    for metric, templates in (('sales_growth', _GRAMMAR_TEMPLATES.items()),
                              ('sales', (*_VOLUME_TEMPLATES.items(), ('de', _VOLUME_GERMAN_YEAR_FIRST))))
    for lang, template in templates)


def multilingual_market_hint(text):
    return bool(re.search(
        r'\b(?:прададзена|сатылды|сатылым\w*|сатуу|վաճառ\w*|satış\w*|satılıb|vânzări\w*|vândut\w*|'
        r'фурӯш\w*|фурӯхта|satuw\w*|satyldy|sotuv\w*|sotildi|'
        r'verkauf\w*|verkäuf\w*|absatz\w*|marktdaten\w*|umsatz\w*|ventes|vendus?|ventas|vendieron|'
        r'vendite|verkocht|vendas|sold)\b', text, re.I))

@lru_cache(maxsize=256)
def _claims(text):
    # Decimal punctuation never splits a sentence, and a clause with
    # additional qualifiers must not be mistaken for an exact observation.
    output = []
    for sentence in re.split(r'(?<!\bmio\.)(?<!\bмлн\.)(?<!\bmln\.)(?<!\bтыс\.)(?<!\bшт\.)(?<=[.!?։])\s+|[\r\n]+',
                             text, flags=re.I):
        excerpt = sentence.strip()
        if not excerpt or excerpt.endswith('?') or len(excerpt) > 400:
            continue
        candidate = _key(excerpt.rstrip('.!։'))
        for language, metric, grammar in _GRAMMARS:
            match = grammar.fullmatch(candidate)
            if not match:
                continue
            name = match['product']
            product = _PRODUCTS_BY_LANGUAGE[language].get(name) or market_product_kind(name)
            if not product:
                continue
            value = parse_number(match['amount'], candidate, language=language)
            unit = 'percent' if metric == 'sales_growth' else 'units'
            if metric == 'sales' and value is not None:
                scale = (match['scale'] or '').strip()
                if re.fullmatch(_THOUSAND, scale):
                    value *= 1_000
                elif re.fullmatch(_MILLION, scale):
                    value *= 1_000_000
                elif re.fullmatch(_BILLION, scale):
                    value *= 1_000_000_000
                measure = match['unit'] or ''
                if re.fullmatch(_KILOGRAM, measure):
                    unit = 'kg'
                elif re.fullmatch(_TONNE, measure):
                    unit = 'kg'
                    value *= 1_000
            if (value is not None and 0 < value <= (10000 if metric == 'sales_growth' else 1e12)
                    and (unit != 'units' or value.is_integer())):
                output.append((product, _key(match['country']),
                               match['year'], value, metric, unit, excerpt))
            break
    return tuple(output)


def localized_claims(text, country_names, published_at=''):
    """Resolve geographic names exactly; conflicting aliases are not guessed."""
    claims = _claims(text)
    if not claims:
        return
    names = {}
    for country, aliases in country_names.items():
        for alias in (country, *aliases):
            if alias:
                names.setdefault(_key(alias), set()).add(country)
    for product, alias, year, value, metric, unit, excerpt in claims:
        matches = names.get(alias, set())
        if len(matches) == 1:
            yield product, dict(metric=metric, value=value, unit=unit, period=year,
                                country=next(iter(matches)), published_at=published_at,
                                excerpt=excerpt, measured=True)
