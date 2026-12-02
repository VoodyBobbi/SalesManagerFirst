from sales_manager.research.trade_reference import reporter_codes


def entry(iso='DE', code=276, **kwargs):
    return dict(reporterCodeIsoAlpha2=iso, reporterCode=code, isGroup=False, **kwargs)


def test_active_reporters_and_groups():
    group = dict(entry('FR', 250), isGroup=True)
    assert reporter_codes([entry(), group, entry('NL', 528)], 2025) == {'DE': 276, 'NL': 528}


def test_historical_and_ambiguous_mappings_are_not_guessed():
    assert reporter_codes([entry(entryExpiredDate='1990-12-31'), entry('NL', 528),
                           entry('NL', 999), entry('FR', 250, entryEffectiveDate='2026-01-01')], 2025) == {}


def test_malformed_reference_does_not_create_reporter():
    assert reporter_codes([None, {}, entry('DE', True), entry('USA', 840),
                           entry('FR', 250, entryEffectiveDate='invalid')], 2025) == {}


def test_commodity_reference_requires_exact_unambiguous_heading():
    from sales_manager.research.trade_reference import commodity_code
    records = [{'id': '0901', 'text': '0901 - Coffee; whether or not roasted or decaffeinated'},
               {'id': '0409', 'text': '0409 - Natural honey'},
               {'id': '04', 'text': '04 - Dairy produce'}]
    assert commodity_code(records, ['natural honey']) == '0409'
    assert commodity_code(records, ['coffee']) is None
    assert commodity_code(records, ['Dairy produce']) is None
    assert commodity_code([*records, {'id': '040900', 'text': '040900 - Natural honey'}], ['natural honey']) is None


def test_new_product_reference_uses_exact_official_heading_and_caches_reference(monkeypatch):
    from unittest.mock import Mock
    from sales_manager.research import normalization
    from sales_manager.research.providers import ComtradeProvider, WikidataProvider
    # Isolate the classification path from the external morphology dependency.
    monkeypatch.setattr(normalization, 'market_product_kind', lambda term: term)
    monkeypatch.setattr(WikidataProvider, 'product_labels', lambda self, term, langs:
        {'en': {'name': 'Natural honey', 'source': 'https://www.wikidata.org/wiki/Q123'}})
    request = Mock(return_value={'results': [{'id': '0409', 'text': '0409 - Natural honey'}]})
    provider = ComtradeProvider(request, year=2025)
    assert provider._reference_commodity('мёд') == ('мёд', '0409')
    assert provider._reference_commodity('мёд') == ('мёд', '0409')
    request.assert_called_once_with('GET', provider.COMMODITY_REFERENCE)
    # Ambiguity is not repaired by silently choosing a broad heading.
    provider._commodity_reference = [{'id': '0409', 'text': '0409 - Natural honey'},
                                    {'id': '040900', 'text': '040900 - Natural honey'}]
    assert provider._reference_commodity('мёд') is None
