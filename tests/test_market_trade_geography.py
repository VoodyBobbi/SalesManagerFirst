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


@pytest.mark.parametrize('claim', [
    'In Russia, sales of smartphones rose by 20% in 2025.',
    'Smartphone sales in Russia grew 20% in 2025.',
])
def test_english_sales_change_retains_product_and_market_in_both_word_orders(claim):
    fact, = [item for item in extract_observations('смартфон', claim) if item['measured']]
    assert (fact['country'], fact['period'], fact['metric'], fact['value']) == ('Россия', '2025', 'sales_growth', 20)
    assert not extract_observations('смартфон', 'Smartphone sales in Russia did not grow 20% in 2025.')


@pytest.mark.parametrize(('product', 'claim', 'unit', 'expected'), [
    ('смартфон', 'В России продано смартфонов в 2024 году 100 тыс. штук, в 2025 году — 150 тыс. штук.',
     'units', {'2024': 100000, '2025': 150000}),
    ('плитка', 'В Беларуси в 2025 году продажи плитки составили 30 млн BYN, в 2024 году — 25 млн BYN.',
     'BYN', {'2024': 25000000, '2025': 30000000}),
    ('мука', 'В Туркменистане в 2026 году закупили муку на общую сумму 51 млн 430 тыс. манатов.',
     'TMT', {'2026': 51430000}),
])
def test_measured_facts_keep_the_amount_in_its_own_reporting_period(product, claim, unit, expected):
    assert {item['period']: item['value'] for item in extract_observations(product, claim)
            if item['measured'] and item['unit'] == unit} == expected


def test_comparison_does_not_inherit_measurement_across_goods_or_units():
    text = 'В России продано смартфонов в 2024 году 100 тыс. штук, в 2025 году — 150 тыс. ноутбуков.'
    facts = extract_observations('смартфон', text)
    assert [(item['period'], item['value']) for item in facts if item['measured']] == [('2024', 100000)]
