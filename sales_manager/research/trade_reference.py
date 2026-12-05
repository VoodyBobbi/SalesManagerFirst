"""Resolve reporter identifiers from the official UN Comtrade reference list."""
from datetime import date
import re
import unicodedata


def reporter_codes(records, year):
    """Use only unambiguous active non-group ISO-2 mappings for the period."""
    end = date(int(year), 12, 31)
    start = date(int(year), 1, 1)
    matches = {}
    for record in records:
        if not isinstance(record, dict) or record.get('isGroup') is not False:
            continue
        iso = record.get('reporterCodeIsoAlpha2')
        code = record.get('reporterCode')
        if (not isinstance(iso, str) or len(iso) != 2 or not iso.isascii()
                or not iso.isalpha() or type(code) is not int or code <= 0):
            continue
        try:
            effective = record.get('entryEffectiveDate')
            expired = record.get('entryExpiredDate')
            if effective and date.fromisoformat(str(effective)[:10]) > start:
                continue
            if expired and date.fromisoformat(str(expired)[:10]) < end:
                continue
        except ValueError:
            continue
        matches.setdefault(iso.upper(), set()).add(code)
    return {iso: next(iter(codes)) for iso, codes in matches.items() if len(codes) == 1}


def commodity_code(records, labels):
    """Find one exact four/six-digit official heading, never a partial label."""
    def key(value):
        return ' '.join(unicodedata.normalize('NFKC', value).casefold().split()).strip(' .')
    names = {key(label) for label in labels if isinstance(label, str) and label.strip()}
    matches = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        code, text = record.get('id'), record.get('text')
        if not isinstance(code, str) or not re.fullmatch(r'\d{4}(?:\d{2})?', code) or not isinstance(text, str):
            continue
        prefix = code + ' - '
        if text.startswith(prefix) and key(text[len(prefix):]) in names:
            matches.add(code)
    return next(iter(matches)) if len(matches) == 1 else None
