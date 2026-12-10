"""Reported sales with a bound product, consumption market, value and period."""
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from urllib.parse import unquote, urlsplit

from .geography import COUNTRY_NAMES
from .market_numbers import NUMBER, parse_number
from .normalization import market_product_kind, validate_product_name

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


def local_product_name(product, language, *, fallback=False):
    """Return a known translation or, for query use, preserve the original name."""
    key = _key(product)
    if local := _LOCAL_PRODUCT_FORMS.get(language, {}).get(key):
        return local[0]
    names = _QUERY_NAMES.get(key)
    if names and language in _QUERY_LANGUAGES:
        return names[_QUERY_LANGUAGES.index(language)]
    return ' '.join(unicodedata.normalize('NFKC', product).split()) if fallback else ''


def _key(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().translate(_APOSTROPHES).split())


_APOSTROPHES = str.maketrans('ʻʼ‘’', "''''")


# Restrict every grammar to its own language. For example, German "Tee"
# must not be interpreted as tea in an English claim about a different good.
_EXTRA_FORMS = {
    'en': {'bicycles': 'велосипед', 'smartphones': 'смартфон', 'laptops': 'ноутбук',
           'vacuum cleaners': 'пылесос', 'refrigerators': 'холодильник',
           'washing machines': 'стиральная машина', 'motorcycles': 'мотоцикл', 'books': 'книга',
           'diesel fuel': 'дизельное топливо', 'gasoline': 'бензин',
           **{f'euro{separator}{grade} {form}': product
              for grade in range(3, 7) for separator in ('-', ' ')
              for form, product in (('diesel', 'дизельное топливо'),
                                    ('diesel fuel', 'дизельное топливо'), ('gasoline', 'бензин'))}},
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


def localized_product_mentioned(product, text, languages):
    """Match complete known forms in a discovery summary."""
    kind = market_product_kind(product) or _key(product)
    summary = _key(text)
    return any(declared == kind and re.search(rf'\b{re.escape(form)}\b', summary)
               for language in languages
               for form, declared in _PRODUCTS_BY_LANGUAGE.get(language, {}).items())


# Neutral qualifiers may surround a known product without changing its type.
# An unknown word (for example, "cases") prevents the fallback on purpose.
_PRODUCT_QUALIFIERS = frozenset('''
premium luxury budget cheap expensive new used electric smart portable industrial professional
home domestic imported local modern classic digital automatic manual small large mini ultra super
high low quality best popular affordable entry mid flagship gaming office household commercial
neue neuen neuer neues modern moderne modernen elektrische elektrischen elektrischer elektrisches
nouveau nouveaux nouvelle nouvelles modernes électrique électriques
nuevo nuevos nueva nuevas moderno moderna modernos modernas eléctrico eléctricos
nuovo nuovi moderna moderne moderno elettrico elettrici
nieuwe moderne elektrische elektrisch
novo novos nova novas moderno moderna elétrico elétricos
'''.split())
_ARTICLES = frozenset('the a an el la le les der die das den dem des un une unos unas il lo gli i'.split())


def localized_product_kind(name, language):
    """Map a qualified name to its known product without inventing a new one."""
    name = _key(name)
    mapping = _PRODUCTS_BY_LANGUAGE.get(language, {})
    if product := mapping.get(name):
        return product
    best = (0, '')
    for form, product in mapping.items():
        if not form or len(form) <= best[0]:
            continue
        match = re.search(r'(?<![\w-])' + re.escape(form) + r'(?![\w-])', name)
        if not match:
            continue
        rest = (name[:match.start()] + ' ' + name[match.end():]).split()
        if all(word in _PRODUCT_QUALIFIERS or word in _ARTICLES for word in rest):
            best = (len(form), product)
    return best[1]


_PRODUCT_TEXT = r"[^\W_]+(?:[ '-][^\W_]+){0,6}"
_ENTITY_RISK = re.compile(
    r'\b(?:and|or|not|never|expected|projections?|forecasts?|other|products?|goods|services?|shares?|'
    r'stocks?|bonds?|loans?|people|customers?|assets?|property|exports?|shipments?|'
    r'und|oder|nicht|kein\w*|prognose\w*|waren|produkte|dienstleistungen|aktien|export\w*|'
    r'et|ou|pas|aucun\w*|prévu\w*|prévisions?|produits|services|actions|export\w*|'
    r'no|ni|previst\w*|proyecci\w*|productos|servicios|acciones|'
    r'non|prodotti|servizi|azioni|esport\w*|geen|producten|diensten|aandelen|uitvoer\w*|'
    r'não|produtos|serviços|ações|exporta\w*|și|sau|nu|produse|servicii|acțiuni|'
    r'и|или|товары|услуги|акции|экспорт\w*|ixrac\w*|eksport\w*|արտահան\w*|'
    r'жана|же|және|немесе|ва|ё|və|yaxud|we|ýa|yoki|'
    r'և|կամ)\b')
_COORDINATION = {'es': {'y', 'u', 'o', 'e'}, 'it': {'e', 'o'}, 'nl': {'en', 'of'}, 'pt': {'e', 'ou'}}
_FOREIGN_FORMS = frozenset(form for mapping in _PRODUCTS_BY_LANGUAGE.values() for form in mapping)


def _reported_product_name(name, language):
    """Keep the literal subject of a proven assertion when no category is known."""
    if kind := localized_product_kind(name, language):
        return kind
    name = _key(name)
    if language == 'en':
        name = name.removeprefix('the ')
        # A greedy subject can absorb an auxiliary or an adverb.
        name = re.sub(r'(?:\s+(?:have|has|had|[a-z]+ly))+$', '', name)
        if kind := localized_product_kind(name, language):
            return kind
    if name in _FOREIGN_FORMS:
        return ''
    if kind := market_product_kind(name):
        return kind
    if (language == 'ru' or not re.fullmatch(_PRODUCT_TEXT, name) or not any(c.isalpha() for c in name)
            or len(name) < 3 or _ENTITY_RISK.search(name)
            or _COORDINATION.get(language, set()).intersection(name.split())):
        return ''
    try:
        return validate_product_name(name)
    except ValueError:
        return ''
_COUNTRY = r'(?P<country>[^,;:.!?\d]{2,60}?)'
_COUNTRY_ALIASES = r'(?P<country>' + '|'.join(
    re.escape(alias) for alias in sorted({_key(alias) for country, aliases in COUNTRY_NAMES.items()
                                        for alias in (country, *aliases)}, key=lambda value: (-len(value), value))
) + ')'
_YEAR = r'(?P<year>20\d{2})'
_NUMBER = r'(?P<amount>' + NUMBER.pattern + r')\s*%'
_RATE = _NUMBER.replace(r'\s*%', r'\s*(?:%|prozent|pour\s+cent|por\s+ciento|per\s+cento|procent|por\s+cento)')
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
    'de': (r'in\s+<country>\s+(?:stiegen|erhöhten sich)\s+die\s+verkäufe\s+von\s+<product>\s+(?:im jahr\s+)?<year>\s+um\s+<number>',
           r'in\s+<country>\s+sind\s+die\s+verkäufe\s+von\s+<product>\s+(?:im jahr\s+)?<year>\s+um\s+<number>\s+gestiegen'),
    'fr': (r"en\s+<country>\s*,\s*les ventes\s+(?:de|d[’'])\s*<product>\s+ont augmenté de\s+<number>\s+en\s+<year>",
           r"en\s+<country>\s*,\s*les ventes\s+(?:de|d[’'])\s*<product>\s+ont progressé de\s+<number>\s+en\s+<year>"),
    'es': (r'en\s+<country>\s*,\s*las ventas de\s+<product>\s+aumentaron\s+(?:un\s+|en\s+)?<number>\s+en\s+<year>',
           r'en\s+<country>\s*,\s*las ventas de\s+<product>\s+crecieron\s+(?:un\s+|en\s+)?<number>\s+en\s+<year>',
           r'en\s+<country>\s*,\s*las ventas de\s+<product>\s+subieron\s+(?:un\s+|en\s+)?<number>\s+en\s+<year>'),
    'it': (r'in\s+<country>\s*,\s*le vendite di\s+<product>\s+sono aumentate del\s+<number>\s+nel\s+<year>',
           r'in\s+<country>\s*,\s*le vendite di\s+<product>\s+sono cresciute del\s+<number>\s+nel\s+<year>'),
    'nl': (r'in\s+<country>\s*,\s*de verkoop van\s+<product>\s+steeg met\s+<number>\s+in\s+<year>',
           r'in\s+<country>\s*,\s*de verkoop van\s+<product>\s+nam toe met\s+<number>\s+in\s+<year>'),
    'pt': (r'em\s+<country>\s*,\s*as vendas de\s+<product>\s+aumentaram\s+(?:em\s+)?<number>\s+em\s+<year>',
           r'em\s+<country>\s*,\s*as vendas de\s+<product>\s+cresceram\s+(?:em\s+)?<number>\s+em\s+<year>'),
}
_VOLUME_TEMPLATES = {
    'de': r'in\s+<country>\s+wurden\s+(?:im jahr\s+)?<year>\s+<units>\s+<product>\s+verkauft',
    'fr': r'en\s+<country>,\s*<units>\s+(?:de\s+)?<product>\s+ont été vendus? en\s+<year>',
    'es': r'en\s+<country>,\s*se vendieron\s+<units>\s+(?:de\s+)?<product>\s+en\s+<year>',
    'it': r'in\s+<country>,\s*sono stat[ie] vendut[ie]\s+<units>\s+(?:di\s+)?<product>\s+nel\s+<year>',
    'nl': r'in\s+<country>\s+werden\s+in\s+<year>\s+<units>\s+<product>\s+verkocht',
    'pt': r'em\s+<country>,\s*foram vendid[oa]s\s+<units>\s+(?:de\s+)?<product>\s+em\s+<year>',
}
_VOLUME_GERMAN_YEAR_FIRST = r'<year>\s+wurden\s+in\s+<country>\s+<units>\s+<product>\s+verkauft'
_PRODUCT = rf'(?P<product>{_PRODUCT_TEXT})'


def _compile_slots(template, *, country=_COUNTRY):
    return re.compile(template.replace('<country>', country).replace('<product>', _PRODUCT)
                      .replace('<year>', _YEAR).replace('<number>', _NUMBER).replace('<rate>', _RATE)
                      .replace('<units>', _UNITS))


def _templates(items):
    for language, templates in items:
        for template in (templates if isinstance(templates, (tuple, list)) else (templates,)):
            yield language, template


_GRAMMARS = tuple((lang, metric, _compile_slots(template))
    for metric, templates in (('sales_growth', _templates(_GRAMMAR_TEMPLATES.items())),
                              ('sales', _templates((*_VOLUME_TEMPLATES.items(), ('de', _VOLUME_GERMAN_YEAR_FIRST)))))
    for lang, template in templates)

# Language-specific locative and date markers identify scope independently of
# its position. The assertion must still describe the sale of one named good.
_LOCAL_SYNTAX = {
    'de': (r'verkäufe|absatz|verkauft', r'in\s+<country>', r'(?:im\s+jahr\s+)?<year>(?!\s*[%\d])',
           (r'die\s+verkäufe\s+von\s+<product>\s+stiegen\s+um\s+<rate>',
            r'der\s+absatz\s+von\s+<product>\s+stieg\s+um\s+<rate>',
            r'die\s+verkäufe\s+von\s+<product>\s+sind\s+um\s+<rate>\s+gestiegen'),
           r'(?:es\s+)?wurden\s+<units>\s+<product>\s+verkauft'),
    'fr': (r'ventes|vendu\w*', r'(?:en|dans\s+le\s+marché\s+de)\s+<country>', r'en\s+<year>',
           r"les\s+ventes\s+(?:de\s+|d['’])<product>\s+ont\s+(?:augmenté|progressé|crû)\s+de\s+<rate>",
           r'<units>\s+(?:de\s+)?<product>\s+ont\s+été\s+vendu[es]{0,2}'),
    'es': (r'ventas|vendieron', r'en\s+<country>', r'(?:en|durante)\s+<year>',
           r'las\s+ventas\s+de\s+<product>\s+(?:aumentaron|crecieron|subieron)\s+(?:(?:en|un)\s+)?<rate>',
           r'se\s+vendieron\s+<units>\s+(?:de\s+)?<product>'),
    'it': (r'vendite|vendut[ie]', r'in\s+<country>', r'nel\s+<year>',
           r'le\s+vendite\s+di\s+<product>\s+sono\s+(?:aumentate|cresciute)\s+del\s+<rate>',
           r'sono\s+stat[ie]\s+vendut[ie]\s+<units>\s+(?:di\s+)?<product>'),
    'nl': (r'verkoop|verkocht', r'in\s+<country>', r'in\s+<year>',
           (r'de\s+verkoop\s+van\s+<product>\s+steeg\s+met\s+<rate>',
            r'de\s+verkoop\s+van\s+<product>\s+nam\s+met\s+<rate>\s+toe'),
           r'(?:er\s+)?werden\s+<units>\s+<product>\s+verkocht'),
    'pt': (r'vendas|vendid[oa]s', r'em\s+<country>', r'em\s+<year>',
           r'as\s+vendas\s+de\s+<product>\s+(?:aumentaram|cresceram)\s+(?:em\s+)?<rate>',
           r'foram\s+vendid[oa]s\s+<units>\s+(?:de\s+)?<product>'),
    'be': (r'продажы|прададзена', r'[уў]\s+<country>', r'[уў]\s+<year>\s+годзе',
           r'продажы\s+<product>\s+выраслі\s+на\s+<number>',
           r'(?:было\s+)?прададзена\s+<units>\s+<product>'),
    'kk': (r'сатылымы|сатылды', r'<country>(?:да|де|та|те)', r'<year>\s+жылы',
           r'<product>\s+сатылымы\s+<number>\s*[-–]?(?:ға|ге|қа|ке)\s+өсті',
           r'<units>\s+<product>\s+сатылды'),
    'hy': (r'վաճառք[ըն]?|վաճառվել', r'<country>ում', r'<year>\s+(?:թվականին|թ\.?)',
           r'<product>\s+վաճառք[ըն]?\s+աճել\s+է\s+<number>[-–]?ով',
           r'վաճառվել\s+է\s+<units>\s+<product>'),
    'az': (r'satışı|satılıb', r'<country>(?:da|də)', r"<year>-(?:cı|ci|cu|cü)\s+ildə",
           r'<product>\s+satışı\s+<number>\s+artıb', r'<units>\s+<product>\s+satılıb'),
    'ky': (r'сатуу|сатылды', r'<country>(?:да|де|до|дө|та|те|то|тө)', r'<year>[- ]жылы',
           r'<product>\s+сатуу\s+<number>(?:га|ге|го|гө|ка|ке|ко|кө)\s+өстү',
           r'<units>\s+<product>\s+сатылды'),
    'ro': (r'vânzările|vândut[ea]', r'în\s+<country>', r'în\s+<year>',
           r'vânzările\s+de\s+<product>\s+au\s+crescut\s+cu\s+<number>',
           r'au\s+fost\s+vândute\s+<units>\s+(?:de\s+)?<product>'),
    'tg': (r'фурӯши|фурӯхта', r'дар\s+<country>', r'(?:дар\s+)?соли\s+<year>',
           r'фурӯши\s+<product>\s+ба\s+<number>\s+афзуд', r'<units>\s+<product>\s+фурӯхта\s+шуд'),
    'tk': (r'satuwy|satyldy', r'<country>(?:da|de)', r'<year>-nji\s+ýylda',
           r'<product>\s+satuwy\s+<number>\s+artdy', r'<units>\s+<product>\s+satyldy'),
    'uz': (r'sotuvi|sotildi', r'<country>da', r'<year>[- ]yilda',
           r'<product>\s+sotuvi\s+<number>ga\s+oshdi', r'<units>\s+<product>\s+sotildi'),
}
_LOCAL_ASSERTIONS = tuple((language, re.compile(r'\b(?:' + hint + r')\b'),
    _compile_slots(r'(?<!\w)' + market + r'(?![\w-])', country=_COUNTRY_ALIASES),
    _compile_slots(r'(?<!\w)' + period + r'(?![\w-]|\s*(?:[-–—/]\s*\d|(?:bis|to|a|et|y|e)\s+20\d{2}))'),
    tuple((metric, _compile_slots(grammar)) for metric, grammar in
          _templates((('sales_growth', growth), ('sales', volume)))))
    for language, (hint, market, period, growth, volume) in _LOCAL_SYNTAX.items())

_ENGLISH_COUNTRY = _compile_slots(r'(?<!\w)(?:in|across)\s+<country>(?![\w-])', country=_COUNTRY_ALIASES)
_MONTHS = ('january', 'february', 'march', 'april', 'may', 'june', 'july',
           'august', 'september', 'october', 'november', 'december')
_QUARTERS = ('first', 'second', 'third', 'fourth')
_ENGLISH_SECTION = (r'(?P<section>q[1-4]|' + '|'.join(_MONTHS) + r'|(?:the\s+)?(?:'
                    + '|'.join(_QUARTERS) + r')\s+quarter(?:\s+of)?)\s+')
_ENGLISH_PERIOD_END = r'(?!\w|[-–—/]\s*\d|\s+(?:to|and|or)\s+20\d{2})'
ENGLISH_SECTION_PERIOD = re.compile(r'\b' + _ENGLISH_SECTION + _YEAR + _ENGLISH_PERIOD_END, re.I)
_ENGLISH_PERIOD = re.compile(r'\b(?:in|during|for)\s+(?:' + _ENGLISH_SECTION + r')?'
                             + _YEAR + _ENGLISH_PERIOD_END)
_CHANGE_VERB = (r'(?:(?:have|has|had)(?:\s+[a-z]+ly){0,2}\s+(?:risen|grown|increased|climbed|expanded|jumped|surged|soared|advanced)|'
                r'did\s+(?:rise|grow|increase|climb|expand|jump|surge|soar|advance)|'
                r'rose|grew|increased|climbed|expanded|jumped|surged|soared|advanced|'
                r'(?:were|was|went)\s+up)')
_LEVEL_VERB = r'(?:(?:have|has)(?:\s+[a-z]+ly){0,2}\s+)?(?:reached|totall?ed|amounted\s+to|stood\s+at|came\s+to|were|was)'
_ENGLISH_AMOUNT = _UNITS.replace(r'дана|', r'units?|pieces?|дана|')
_ENGLISH_PERCENT = _NUMBER.replace(r'\s*%', r'\s*(?:%|percent|per\s+cent)')
_GROWTH_COUNTS = (
    ('sales_growth', _CHANGE_VERB + r'\s+(?:by\s+)?' + _ENGLISH_PERCENT),
    ('sales', _LEVEL_VERB + r'\s+' + _ENGLISH_AMOUNT.removesuffix('?')),
)
_ENGLISH_ASSERTIONS = tuple((metric, re.compile(subject + r'\s+(?:[a-z]+ly\s+){0,3}' + predicate))
    for metric, predicate in _GROWTH_COUNTS
    for subject in (r'(?:(?:the\s+)?sales\s+of\s+)' + _PRODUCT, _PRODUCT + r'\s+sales')) + (
    ('sales', re.compile(_ENGLISH_AMOUNT + r'\s+(?:of\s+)?' + _PRODUCT + r'\s+(?:were|was)\s+sold')),)
_ENGLISH_SALES = re.compile(r'\b(?:sales|sold)\b')
_SALES_HEADING = re.compile(r'(?:reported\s+)?sales(?:\s+results)?\s+((?:in|across)\s+[^:]{3,110}):')
_ENGLISH_DISQUALIFIERS = re.compile(
    r"\b(?:if|forecast\w*|project(?:ed|ion)\w*|would|could|will|might|expect\w*|plan\w*|"
    r"never|not|no|exports?|exported|shipments?|manufactured|produced|"
    r"compared|versus|vs|throughout|decreas\w*|declin\w*|fell|dropped|reduc\w*|shrank|shrunk|lowered)\b|"
    r"\bmay\b(?!\s+20\d{2}\b)", re.I)
_YEAR_PREFIX = re.compile(r'^\s*(?P<year>20\d{2})\s*[,–—:]\s*')
_TABLE_FIELDS = {
    'country': re.compile(r'(?:country of sale|market|рынок|страна сбыта)'),
    'product': re.compile(r'(?:product(?: group)?|goods|товар(?:ная группа)?|продукция)'),
    'period': re.compile(r'(?:period|year|год|период)'),
    'sales': re.compile(r'(?:units sold|sales,? units|продано,? шт\.?|продажи,? шт\.?)'),
    'sales_growth': re.compile(r'(?:sales growth,? %|sales growth \(%\)|рост продаж,? %|рост продаж \(%\))'),
}
_TABLE_PERIOD_VALUE = re.compile(r'20\d{2}(?:-q[1-4]|-(?:0[1-9]|1[0-2]))?')
_TABLE_RISK = re.compile(r'\b(?:forecast\w*|project(?:ed|ion)\w*|estimate\w*|exports?|shipments?|production|'
                         r'прогноз\w*|ожида\w*|экспорт\w*|отгруз\w*|импорт\w*|производств\w*)\b', re.I)


def _table_fields(labels):
    fields = [next((field for field, matcher in _TABLE_FIELDS.items() if matcher.fullmatch(_key(label))), '')
              for label in labels]
    return fields if (len(fields) == 4 and {'country', 'product', 'period'} <= set(fields)
                      and {'sales', 'sales_growth'}.intersection(fields)) else ()


def market_table_rows(table):
    """Keep four-column rows whose own labels fix the meaning of each value."""
    if table.find('table') or table.select_one('[colspan], [rowspan]'):
        return ()
    caption = table.caption.get_text(' ', strip=True) if table.caption else ''
    heading = table.find_previous_sibling(('h1', 'h2', 'h3', 'h4', 'p'))
    if _TABLE_RISK.search(caption) or (heading and _TABLE_RISK.search(heading.get_text(' ', strip=True))):
        return ()
    rows = table.find_all('tr', limit=201)
    if len(rows) < 2:
        return ()
    headers = rows[0].find_all('th', recursive=False)
    if len(headers) != len(rows[0].find_all(('th', 'td'), recursive=False)):
        return ()
    labels = [header.get_text(' ', strip=True) for header in headers]
    if not _table_fields(labels):
        return ()
    result = []
    for row in rows[1:]:
        cells = [cell.get_text(' ', strip=True) for cell in row.find_all(('th', 'td'), recursive=False)]
        if len(cells) == 4 and all(0 < len(cell) <= 100 and not set(':|').intersection(cell) for cell in cells):
            result.append(' | '.join(f'{label}: {cell}' for label, cell in zip(labels, cells)))
    return result


def _table_slots(sentence):
    if ' | ' not in sentence:
        return None
    labels, values = zip(*(field.partition(': ')[::2] for field in sentence.split(' | ')))
    fields = _table_fields(labels)
    if not fields:
        return None
    groups = dict(zip(fields, values))
    metric = 'sales_growth' if 'sales_growth' in groups else 'sales'
    amount = groups.pop(metric)
    if metric == 'sales_growth':
        amount = amount.removesuffix('%').rstrip()
    if not (_TABLE_PERIOD_VALUE.fullmatch(groups['period']) and NUMBER.fullmatch(amount)):
        return None
    language = 'ru' if re.search(r'[а-я]', ' '.join(labels)) else 'en'
    return language, metric, {**groups, 'amount': amount, 'period': groups['period'].upper()}


def has_market_table_labels(text):
    return ' | ' in text and bool(_table_slots(_key(text)))


def _assertion_without_scope(sentence, country, period):
    # Every other word remains. An extra market, qualifier or measurement
    # must still pass the language's assertion grammar.
    fragments = []
    left = 0
    for match in sorted((country, period), key=lambda item: item.start()):
        fragments.append(sentence[left:match.start()].strip(' ,'))
        left = match.end()
    fragments.append(sentence[left:].strip(' ,'))
    return ' '.join(filter(None, fragments))


# Intensity adverbs qualify how strongly a reported change happened. They do
# not change the direction, metric, product, market or measured value, so they
# must not turn a valid observation into a non-match. Approximators immediately
# before a number are treated the same way: the publisher still reported that
# figure, and forecasts remain excluded by a separate rule.
_INTENSITY = re.compile(
    r"(?<![\w-])(?:significantly|substantially|considerably|markedly|sharply|strongly|"
    r"notably|dramatically|greatly|steeply|slightly|modestly|marginally|somewhat|appreciably|"
    r"deutlich|stark|erheblich|merklich|kräftig|leicht|"
    r"nettement|fortement|consid[ée]rablement|significativement|l[ée]g[èe]rement|"
    r"considerablemente|significativamente|notablemente|ligeramente|"
    r"notevolmente|leggermente|aanzienlijk|sterk|aanmerkelijk|lichtelijk|"
    r"significativamente|consideravelmente|ligeiramente)(?![\w-])", re.I)
_BY_APPROX = re.compile(
    r'\b(by)\s+(?:nearly|almost|about|around|roughly|approximately|some)\s+(?=\d)', re.I)
_NUMBER_APPROX = re.compile(
    r'\b(?:nearly|almost|about|around|roughly|approximately)\s+(?=\d)', re.I)

# Evidence is a different question from grammar: a clause can describe a
# completed sale and still be unconfirmed, alleged or reported as false.  These
# markers are read from the original clause, never from the tolerant text, so
# they cannot be removed together with the intensity fillers below.
_UNCONFIRMED = re.compile(
    r'(?<![\w-])(?:probably|possibly|perhaps|maybe|presumably|allegedly|purportedly|'
    r'supposedly|ostensibly|reputedly|rumou?red|seemingly|apparently|'
    r'falsely|wrongly|incorrectly|mistakenly|unconfirmed|unverified|'
    r'denied|denies|deny|'
    r'вероятно|возможно|пожалуй|якобы|предположительно|будто|'
    r'по\s+слухам|неподтверждён\w*|неподтвержден\w*|опроверг\w*|опроверга\w*|'
    r'ложно|ошибочно|'
    r'angeblich|wahrscheinlich|vermutlich|möglicherweise|moeglicherweise|offenbar|'
    r'soi-disant|prétendument|pretendument|probablement|apparemment|'
    r'supuestamente|presuntamente|probablemente|aparentemente|'
    r'probabilmente|presumibilmente|'
    r'zogenaamd|vermoedelijk|waarschijnlijk|blijkbaar|'
    r'supostamente|alegadamente|provavelmente|aparentemente|'
    r'бәлкім|магадгүй|мүмкін|ehtimol|balki|հավանաբար|թերևս|балким|'
    r'probabil|posibil|se\s+spune|эҳтимол|шояд|ähtimal|mümkin|mumkin)(?![\w-])', re.I)
_REPORTING = re.compile(r'(?<![\w-])(?:reportedly|selon\s+les\s+informations\s+disponibles|'
                        r'según\s+se\s+informa|wie\s+berichtet\s+wird|'
                        r'как\s+сообщается|по\s+сообщениям)(?![\w-])', re.I)
_OFFICIAL_SOURCE = re.compile(
    r'\b(?:statistic(?:al|s)\s+(?:office|agency|bureau|institute|service)|bureau\s+of\s+statistics|'
    r'(?:ministry|department)\s+of\s+(?:[\w’-]+\s+){0,3}(?:trade|commerce|industry|economy|finance|agriculture)|'
    r'central\s+bank|customs\s+(?:service|authority)|eurostat|destatis|rosstat|insee|'
    r'official\s+(?:(?:sales|retail|trade|government)\s+)?(?:figures|data|statistics|records|report)|'
    r'росстат\w*|белстат\w*|минпромторг\w*|таможенн\w*\s+служб\w*|'
    r'министерств\w*\s+(?:экономик\w*|торговл\w*|промышленност\w*)|'
    r'бюро\s+национальн\w*\s+статистик\w*|официальн\w*\s+(?:статистик\w*|данным\s+ведомства)|'
    r'statistisch\w*\s+bundesamt\w*|statistikamt\w*|'
    r'institut\s+national\s+de\s+la\s+statistique|'
    r'instituto\s+nacional\s+de\s+estad[íi]stica|'
    r'istituto\s+nazionale\s+di\s+statistica|'
    r'centraal\s+bureau\s+voor\s+de\s+statistiek|'
    r'instituto\s+nacional\s+de\s+estat[íi]stica)\b', re.I)
_ATTRIBUTION_INTRO = (
    r'according\s+to|as\s+(?:reported|published|recorded|confirmed)\s+by|'
    r'по\s+(?:данным|сведениям|отч[её]ту)|как\s+сообщил[оаи]?|'
    r"laut|nach\s+angaben|d['’]apr[èe]s|selon|seg[úu]n|"
    r'secondo|volgens|de\s+acordo\s+com|segundo|согласно')
_ATTRIBUTION_PREFIX = re.compile(
    r'^(?:(?:' + _ATTRIBUTION_INTRO + r')\s+)(?P<source>[^,;:()]{3,110})\s*[,;:]\s*(?P<body>.+)$', re.I)
_ATTRIBUTION_SUFFIX = re.compile(
    r'^(?P<body>.+?)(?:[,;]\s*|\s*\(\s*|\s+)(?:' + _ATTRIBUTION_INTRO
    + r')\s+(?P<source>[^,;:()]{3,110})\s*\)?$', re.I)
_ATTRIBUTION_INSERT = re.compile(
    r'^(?P<before>.+?),\s*(?:' + _ATTRIBUTION_INTRO + r')\s+(?P<source>[^,;:()]{3,110}),\s*(?P<body>.+)$', re.I)
_ATTRIBUTION_ASSERTION = re.compile(
    r'^(?P<source>[^,;:()]{3,110}?)\s+(?:'
    r'(?:reported|confirmed|recorded|said|disclosed|announced|shows?|found)\s+that|'
    r'(?:сообщил[оаи]?|подтвердил[оаи]?)\s*,\s*что|'
    r'(?:a\s+confirm[ée]|a\s+annonc[ée])\s+que|'
    r'(?:confirm[óo]|inform[óo])\s+que)\s+(?P<body>.+)$', re.I)
_SPECULATIVE_SOURCE = re.compile(
    r'\b(?:forecasts?|projections?|projected|predictions?|expected|unofficial|never|not|failed\s+to|'
    r'прогноз\w*|ожида\w*|неофициальн\w*|prognose\w*|pr[ée]visions?|previsi[óo]n\w*)\b', re.I)
_OFFICIAL_DATA_HOSTS = frozenset({
    'rosstat.gov.ru', 'belstat.gov.by', 'stat.gov.kz', 'armstat.am', 'stat.gov.az',
    'stat.gov.kg', 'statistica.gov.md', 'stat.uz', 'siat.stat.uz', 'destatis.de', 'insee.fr',
})
_INLINE_CITATION = re.compile(r'\[(https://[^\s\[\]<>]{1,220})\]', re.I)


def official_citation_url(value):
    """Keep direct links to recognized statistics publishers and specific pages."""
    if not isinstance(value, str) or not re.fullmatch(r'https://[^\s\[\]<>\\]{1,220}', value, re.I):
        return ''
    try:
        parts = urlsplit(value)
    except ValueError:
        return ''
    host = parts.netloc.lower().removeprefix('www.')
    path = unquote(parts.path)
    eurostat = host == 'ec.europa.eu' and path.startswith('/eurostat/')
    if ((host in _OFFICIAL_DATA_HOSTS or eurostat) and path.strip('/')
            and not _SPECULATIVE_SOURCE.search(re.sub(r'[_/-]+', ' ', path))):
        return value
    return ''


def _citation_text(text):
    cited = False

    def remove(match):
        nonlocal cited
        if official_citation_url(match[1]):
            cited = True
            return ''
        return match[0]

    return _INLINE_CITATION.sub(remove, text), cited
# Emphasis confirms an assertion instead of weakening it.  It is stripped from
# the tolerant text, not treated as a hedge.
_EMPHATIC = re.compile(
    r'(?<![\w-])(?:really|actually|indeed|truly|certainly|definitely|undoubtedly|'
    r'точно|действительно|реально|фактически|несомненно|безусловно|'
    r'tatsächlich|wirklich|effectivement|réellement|realmente|efectivamente|'
    r'effettivamente|daadwerkelijk|werkelijk|de\s+fato)(?![\w-])', re.I)
# Approximators keep the published figure but qualify it.  The flag travels
# with the claim so the demand index can weigh it separately.
_APPROXIMATE = re.compile(
    r'(?<![\w-])(?:nearly|almost|about|around|roughly|approximately|circa|some|'
    r'почти|около|примерно|приблизительно|порядка|'
    r'etwa|rund|ungefähr|ungefaehr|circa|'
    r'environ|près\s+de|pres\s+de|quasiment|'
    r'aproximadamente|cerca\s+de|alrededor\s+de|'
    r'quasi|allincirca|ongeveer|ruim)(?![\w-])', re.I)


def _attributed_assertion(text):
    """Isolate a claim explicitly attributed to an official source."""
    text, cited = _citation_text(text)
    for pattern in (_ATTRIBUTION_PREFIX, _ATTRIBUTION_SUFFIX, _ATTRIBUTION_INSERT, _ATTRIBUTION_ASSERTION):
        attribution = pattern.fullmatch(text.strip().rstrip('.!։'))
        if (attribution and (cited or _OFFICIAL_SOURCE.search(attribution['source']))
                and not _SPECULATIVE_SOURCE.search(attribution['source'])):
            before = attribution.groupdict().get('before')
            return f"{before}, {attribution['body']}" if before else attribution['body']
    return text if cited else ''


def claim_evidence(text):
    """Distinguish speculation from a report citing official data."""
    prose, _ = _citation_text(text)
    unconfirmed = _UNCONFIRMED.search(prose) or (
        _REPORTING.search(prose) and not _attributed_assertion(text))
    return 'unconfirmed' if unconfirmed else 'confirmed'


_APPROXIMATION_PREFIX = re.compile(
    _APPROXIMATE.pattern + r'(?:\s+(?P<link>by|of|на|в|de|en|di|um|met))?\s*(?:[$€£₽]\s*)?$', re.I)


def unqualified_amount_prefix(text, position):
    """Keep the grammatical link to the number when ignoring an approximator."""
    return _APPROXIMATION_PREFIX.sub(lambda match: ' ' + (match['link'] or ''), text[:position])


def approximate_claim(text, amount, *, position=None):
    """True when the published figure is explicitly marked as approximate."""
    if not amount:
        return False
    if position is not None:
        return bool(_APPROXIMATION_PREFIX.search(text[:position]))
    pattern = r'(?<!\d)' + re.escape(amount.strip()) + r'(?!\d|[.,]\d)'
    return any(_APPROXIMATION_PREFIX.search(text[:match.start()]) for match in re.finditer(pattern, text))


_APPROXIMATE_BEFORE_NUMBER = re.compile(
    _APPROXIMATE.pattern + r'(?=\s*(?:by|of|на|de|en|di|um|met)?\s*\d)', re.I)


def _tolerant_assertion(text):
    """Drop intensity/approximation/hedge fillers while preserving all slots."""
    value = _UNCONFIRMED.sub(' ', text)
    value = _REPORTING.sub(' ', value)
    value = _EMPHATIC.sub(' ', value)
    value = _INTENSITY.sub(' ', value)
    value = _APPROXIMATE_BEFORE_NUMBER.sub(' ', value)
    value = _BY_APPROX.sub(r'\1 ', value)
    value = _NUMBER_APPROX.sub('', value)
    value = re.sub(r'\s+([,;.!?])', r'\1', value)
    value = re.sub(r',\s*(?=by\b)', ' ', value)
    return ' '.join(value.split())


def _local_slots(sentence, rejected):
    reason = ''
    for language, hint, market_marker, period_marker, grammars in _LOCAL_ASSERTIONS:
        if not (hint.search(sentence) and NUMBER.search(sentence)):
            continue
        markets = list(market_marker.finditer(sentence))
        periods = list(period_marker.finditer(sentence))
        if len(markets) != 1 or len(periods) != 1:
            reason = reason or ('localized_geography_unproven' if len(markets) != 1 else 'localized_period_unproven')
            continue
        country, period = markets[0], periods[0]
        assertion = _tolerant_assertion(_assertion_without_scope(sentence, country, period))
        for metric, grammar in grammars:
            if match := grammar.fullmatch(assertion):
                return language, metric, {**match.groupdict(), 'country': country['country'], 'period': period['year']}
        reason = 'localized_metric_unproven'
    if reason:
        rejected[reason] += 1


def _english_period_code(match):
    section = (match.groupdict().get('section') or '').lower()
    year = match['year']
    if not section:
        return year
    if section.startswith('q'):
        return f'{year}-{section.upper()}'
    if section in _MONTHS:
        return f'{year}-{_MONTHS.index(section) + 1:02d}'
    ordinal = section.removeprefix('the ').split()[0]
    return f'{year}-Q{_QUARTERS.index(ordinal) + 1}'


def english_section_period(text):
    if match := ENGLISH_SECTION_PERIOD.search(text):
        return _english_period_code(match)
    return ''


def _english_slots(sentence, rejected):
    if not (_ENGLISH_SALES.search(sentence) and NUMBER.search(sentence)):
        return
    countries = list(_ENGLISH_COUNTRY.finditer(sentence))
    periods = list(_ENGLISH_PERIOD.finditer(sentence))
    if not periods and (year := _YEAR_PREFIX.match(sentence)):
        periods.append(year)
    if _ENGLISH_DISQUALIFIERS.search(sentence):
        rejected['localized_non_demand_context'] += 1
        return
    if len(countries) != 1 or len(periods) != 1:
        rejected['localized_geography_unproven' if len(countries) != 1 else 'localized_period_unproven'] += 1
        return
    country, period = countries[0], periods[0]
    assertion = _tolerant_assertion(_assertion_without_scope(sentence, country, period))
    for metric, grammar in _ENGLISH_ASSERTIONS:
        if match := grammar.fullmatch(assertion):
            return 'en', metric, {**match.groupdict(), 'country': country['country'],
                                  'period': _english_period_code(period)}
    rejected['localized_metric_unproven'] += 1


def _measurement(groups, language, metric, context):
    value = parse_number(groups['amount'], context, language=language)
    unit = 'percent' if metric == 'sales_growth' else 'units'
    if metric == 'sales' and value is not None:
        scale = (groups.get('scale') or '').strip()
        if re.fullmatch(_THOUSAND, scale):
            value *= 1_000
        elif re.fullmatch(_MILLION, scale):
            value *= 1_000_000
        elif re.fullmatch(_BILLION, scale):
            value *= 1_000_000_000
        measure = groups.get('unit') or ''
        if re.fullmatch(_KILOGRAM, measure):
            unit = 'kg'
        elif re.fullmatch(_TONNE, measure):
            unit = 'kg'
            value *= 1_000
    if (value is not None and 0 < value <= (10000 if metric == 'sales_growth' else 1e12)
            and (unit != 'units' or value.is_integer())):
        return value, unit


def multilingual_market_hint(text):
    return bool(re.search(
        r'\b(?:прададзена|сатылды|сатылым\w*|сатуу|վաճառ\w*|satış\w*|satılıb|vânzări\w*|vândut\w*|'
        r'фурӯш\w*|фурӯхта|satuw\w*|satyldy|sotuv\w*|sotildi|'
        r'verkauf\w*|verkäuf\w*|absatz\w*|marktdaten\w*|umsatz\w*|ventes|vendus?|ventas|vendieron|'
        r'vendite|verkocht|vendas|sales|sold)\b', text, re.I))

@lru_cache(maxsize=256)
def _claims(text):
    # Decimal punctuation never splits a sentence, and a clause with
    # additional qualifiers must not be mistaken for an exact observation.
    output = []
    rejected = Counter()
    heading = None
    for sentence in re.split(r'(?<!\bmio\.)(?<!\bмлн\.)(?<!\bmln\.)(?<!\bтыс\.)(?<!\bшт\.)(?<!\bթ\.)(?<=[.!?։])\s+|[\r\n]+',
                             text, flags=re.I):
        prior, heading = heading, None
        excerpt = sentence.strip()
        prose, _ = _citation_text(excerpt)
        if not prose.strip() or prose.rstrip().endswith('?') or len(prose) > 400:
            continue
        candidate = _key(excerpt.rstrip('.!։'))
        if match := _SALES_HEADING.fullmatch(candidate):
            heading = (match[1], excerpt)
            continue
        candidate = _attributed_assertion(candidate) or candidate
        slots = _table_slots(candidate) or next((
            (language, metric, match.groupdict())
            for text in (candidate, _tolerant_assertion(candidate))
            for language, metric, grammar in _GRAMMARS
            if (match := grammar.fullmatch(text))), None) or _local_slots(candidate, rejected)
        if slots is None:
            if prior and not (_ENGLISH_COUNTRY.search(candidate) or _ENGLISH_PERIOD.search(candidate)
                              or _YEAR_PREFIX.match(candidate)):
                slots = _english_slots(candidate + ' ' + prior[0], rejected)
                excerpt = prior[1] + '\n' + excerpt
            else:
                slots = _english_slots(candidate, rejected)
        if slots is None:
            continue
        if claim_evidence(excerpt) != 'confirmed':
            rejected['localized_unconfirmed_claim'] += 1
            continue
        language, metric, groups = slots
        measurement = _measurement(groups, language, metric, candidate)
        if measurement is None:
            rejected['localized_value_invalid'] += 1
            continue
        product = _reported_product_name(groups['product'], language)
        if not product:
            rejected['localized_product_unproven'] += 1
            continue
        value, unit = measurement
        output.append((product, _key(groups['country']), groups.get('period') or groups['year'],
                       value, metric, unit, excerpt,
                       approximate_claim(candidate, groups.get('amount', ''))))
    return tuple(output), tuple(rejected.items())


def localized_claims(text, country_names, published_at='', *, reject=None):
    """Resolve geographic names exactly; conflicting aliases are not guessed."""
    claims, rejected = _claims(text)
    if reject is not None:
        for reason, count in rejected:
            for _ in range(count):
                reject(reason)
    if not claims:
        return
    names = {}
    for country, aliases in country_names.items():
        for alias in (country, *aliases):
            if alias:
                names.setdefault(_key(alias), set()).add(country)
    for product, alias, year, value, metric, unit, excerpt, approximate in claims:
        matches = names.get(alias, set())
        if len(matches) == 1:
            yield product, dict(metric=metric, value=value, unit=unit, period=year,
                                country=next(iter(matches)), published_at=published_at,
                                excerpt=excerpt, measured=True, approximate=approximate)
        elif reject is not None:
            reject('localized_geography_unproven')
