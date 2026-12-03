"""Conservative decoding of source numbers without inventing their magnitude.

Punctuation is retained until a complete token has been validated. Explicit
separator conventions are inferred from the claim, not the country queried.
"""
import math
import re

NUMBER = re.compile(r'(?<![\w])\d+(?:[ \u00a0\u202f]\d{3}(?!\d))*(?:[.,]\d+)*')
_SPACE = re.compile(r'[ \u00a0\u202f]')
_RUSSIAN = re.compile(r'\b(?:продаж\w*|продан\w*|закуп\w*|купил\w*|спрос\w*|заказ\w*|покуп\w*|тыс\.?|млн\.?|млрд\.?|миллион\w*|миллиард\w*|штук\w*|импорт\w*)', re.I)
_ENGLISH = re.compile(r'\b(?:sales|sold|bought|purchased|purchases|orders?|demand|units?|thousand|million|billion|increased|declined|imports?)\b', re.I)

_CONTINENTAL = re.compile(r'\b(?:verkauf|verkäufe|verkauft|nachfrage|stück|umsatz|ventes|vendus?|demande|commandes|ventas|vendid[oa]s?|demanda|pedidos|vendas|vendid[oa]s?|vendite|verkoop|verkocht|vraag)\b', re.I)


def parse_number(raw, context='', *, language=None):
    """Return a finite value, or None for malformed/ambiguous notation."""
    token = _SPACE.sub('', str(raw))
    if not re.fullmatch(r'\d+(?:[.,]\d+)*', token, re.ASCII):
        return None
    if ',' in token and '.' in token:
        decimal = ',' if token.rfind(',') > token.rfind('.') else '.'
        grouping = '.' if decimal == ',' else ','
        if token.count(decimal) != 1:
            return None
        whole, fraction = token.rsplit(decimal, 1)
        if not re.fullmatch(r'\d{1,3}(?:' + re.escape(grouping) + r'\d{3})+', whole):
            return None
        token = whole.replace(grouping, '') + '.' + fraction
    elif ',' in token or '.' in token:
        sep = ',' if ',' in token else '.'
        parts = token.split(sep)
        grouped = (1 <= len(parts[0]) <= 3 and parts[0][0] != '0'
                   and all(len(part) == 3 for part in parts[1:]))
        if len(parts) > 2:
            if not grouped:
                return None
            token = ''.join(parts)
        elif grouped and language in ('de', 'es', 'it', 'nl', 'pt', 'ro'):
            token = ''.join(parts) if sep == '.' else '.'.join(parts)
        elif grouped and language == 'en':
            token = ''.join(parts) if sep == ',' else '.'.join(parts)
        elif grouped and language in ('be', 'kk', 'hy', 'az', 'ky', 'tg', 'tk', 'uz', 'fr'):
            token = '.'.join(parts)
        elif grouped and _CONTINENTAL.search(context) and not (_RUSSIAN.search(context) or _ENGLISH.search(context)):
            token = ''.join(parts) if sep == '.' else '.'.join(parts)
        elif grouped and _ENGLISH.search(context) and not (_RUSSIAN.search(context) or _CONTINENTAL.search(context)):
            # English commercial claims use comma grouping and point decimals.
            token = ''.join(parts) if sep == ',' else '.'.join(parts)
        elif grouped and (not _RUSSIAN.search(context) or _ENGLISH.search(context) or _CONTINENTAL.search(context)):
            # A lone 1,234 or 1.234 with no convention is not safe to quantify.
            return None
        else:
            # Existing Russian decimal notation, including decimal commas.
            token = '.'.join(parts)
    try:
        value = float(token)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None
