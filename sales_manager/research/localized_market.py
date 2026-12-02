"""Conservative, explicit local-language sales claims.

These grammars are an additional path, not translations inferred by a model.
Only an entire claim with a named consumption market, product, period and
reported sales or change in sales qualifies.
"""
import re
import unicodedata
from functools import lru_cache

from .market_numbers import NUMBER, parse_number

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


def local_product_name(product, language):
    """Return an exact known query term, or no translation."""
    names = _QUERY_NAMES.get(_key(product))
    if names and language in _QUERY_LANGUAGES:
        return names[_QUERY_LANGUAGES.index(language)]
    return ''


def _key(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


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
_COUNTRY = r'(?P<country>[^,;:.!?\d]{2,60}?)'
_YEAR = r'(?P<year>20\d{2})'
_NUMBER = r'(?P<amount>\d+(?:[.,]\d+)?)\s*%'
_UNITS = r'(?P<amount>' + NUMBER.pattern + r')(?P<scale>\s+(?:mio\.|million(?:en|s|es|i)?|mill(?:ió|o)n(?:es)?|millones|mille|mil|thousand))?'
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
}
_VOLUME_TEMPLATES = {
    'de': r'in\s+<country>\s+wurden\s+(?:im jahr\s+)?<year>\s+<units>\s+<product>\s+verkauft',
    'en': r'in\s+<country>,\s*<units>\s+<product>\s+were sold in\s+<year>',
    'fr': r'en\s+<country>,\s*<units>\s+(?:de\s+)?<product>\s+ont été vendus? en\s+<year>',
    'es': r'en\s+<country>,\s*se vendieron\s+<units>\s+(?:de\s+)?<product>\s+en\s+<year>',
    'it': r'in\s+<country>,\s*sono stat[ie] vendut[ie]\s+<units>\s+(?:di\s+)?<product>\s+nel\s+<year>',
    'nl': r'in\s+<country>\s+werden\s+in\s+<year>\s+<units>\s+<product>\s+verkocht',
    'pt': r'em\s+<country>,\s*foram vendid[oa]s\s+<units>\s+(?:de\s+)?<product>\s+em\s+<year>',
}
_VOLUME_GERMAN_YEAR_FIRST = r'<year>\s+wurden\s+in\s+<country>\s+<units>\s+<product>\s+verkauft'
_GRAMMARS = tuple((lang, metric, re.compile(template.replace('<country>', _COUNTRY)
    .replace('<product>', '(?P<product>' + '|'.join(re.escape(form) for form in sorted(
        _PRODUCTS_BY_LANGUAGE[lang], key=len, reverse=True)) + ')')
    .replace('<year>', _YEAR).replace('<number>', _NUMBER).replace('<units>', _UNITS), re.I))
    for metric, templates in (('sales_growth', _GRAMMAR_TEMPLATES.items()),
                              ('sales', (*_VOLUME_TEMPLATES.items(), ('de', _VOLUME_GERMAN_YEAR_FIRST))))
    for lang, template in templates)


def multilingual_market_hint(text):
    return bool(re.search(r'\b(?:verkauf\w*|verkäuf\w*|absatz\w*|marktdaten\w*|marktdaten\s+der|umsatz\w*|'
                          r'ventes|vendus?|ventas|vendieron|vendite|verkocht|vendas|sold)\b', text, re.I))

@lru_cache(maxsize=256)
def _claims(text):
    # Decimal punctuation never splits a sentence, and a clause with
    # additional qualifiers must not be mistaken for an exact observation.
    output = []
    for sentence in re.split(r'(?<!\b[Mm]io\.)(?<=[.!?])\s+|[\r\n]+', text):
        excerpt = sentence.strip()
        if not excerpt or excerpt.endswith('?') or len(excerpt) > 400:
            continue
        candidate = _key(excerpt.rstrip('.!'))
        for language, metric, grammar in _GRAMMARS:
            match = grammar.fullmatch(candidate)
            if not match:
                continue
            value = parse_number(match['amount'], candidate)
            if metric == 'sales' and value is not None:
                scale = (match['scale'] or '').strip()
                if scale:
                    value *= 1000 if scale in ('mil', 'mille', 'thousand') else 1000000
            if value is not None and 0 < value <= (10000 if metric == 'sales_growth' else 1e12):
                output.append((_PRODUCTS_BY_LANGUAGE[language][match['product']], _key(match['country']),
                               match['year'], value, metric, excerpt))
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
    for product, alias, year, value, metric, excerpt in claims:
        matches = names.get(alias, set())
        if len(matches) == 1:
            yield product, dict(metric=metric, value=value, unit='percent' if metric == 'sales_growth' else 'units', period=year,
                                country=next(iter(matches)), published_at=published_at,
                                excerpt=excerpt, measured=True)
