import pytest

from sales_manager.research.market import extract_observations


@pytest.mark.parametrize(('venue', 'country'), [
    ('Государственная товарная биржа Казахстана', 'Казахстан'),
    ('Товарная биржа Беларуси', 'Беларусь'),
    ('Armenia Commodity Exchange', 'Армения'),
])
def test_named_exchange_anchors_only_an_explicit_domestic_deal(venue, country):
    text = (f'Итоги торгов: {venue}. '
            'За ноябрь 2026 года местные покупатели продали 500 ноутбуков на внутреннем рынке.')
    fact, = extract_observations('ноутбук', text, country='Россия')
    assert (fact['country'], fact['value']) == (country, 500)


@pytest.mark.parametrize(('deal', 'countries'), [
    ('На бирже в Казахстане продали 500 ноутбуков', []),
    ('На бирже в Казахстане продали 500 ноутбуков за рубеж', []),
    ('На бирже Казахстана предприниматели из Турции купили 500 ноутбуков', ['Турция']),
    ('На бирже Казахстана предприниматели из Армении купили 500 ноутбуков', ['Армения']),
    ('На бирже Казахстана продали 500 ноутбуков в Беларусь', ['Беларусь']),
    ('На внутреннем рынке Казахстана продали 500 ноутбуков', ['Казахстан']),
])
def test_venue_buyer_and_destination_have_distinct_geography(deal, countries):
    text = f'За ноябрь 2026 года {deal}.'
    facts = extract_observations('ноутбук', text, country='Россия')
    assert [fact['country'] for fact in facts if fact['measured']] == countries


@pytest.mark.parametrize('neighbor', [
    'Редакция находится в России.',
    'В России производят кофе.',
    'Справка: компания зарегистрирована в России.',
])
def test_neighboring_locations_do_not_supply_a_market(neighbor):
    claim = 'За ноябрь 2026 года продажи кофе выросли на 20%.'
    for text in (f'{neighbor} {claim}', f'{claim} {neighbor}'):
        assert extract_observations('кофе', text, country='Россия') == []


def test_typed_measurement_requires_country_evidence_in_its_excerpt():
    claim = 'За ноябрь 2026 года продали 500 ноутбуков.'
    metadata = {'measurements': [dict(metric='sales', value=500, unit='units', period='2026-11',
                                      country='Россия', excerpt=claim)]}
    assert extract_observations('ноутбук', claim, country='Россия', metadata=metadata) == []
