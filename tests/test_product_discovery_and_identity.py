from datetime import datetime, timezone

import pytest

from sales_manager.research.fit_rules import evaluate_fit
from sales_manager.research.market import extract_observations
from sales_manager.research.normalization import (
    branch_identity, buyer_segments, normalize_product, product_candidates, product_context,
)
from sales_manager.storage import Store


@pytest.mark.parametrize(('name', 'specific', 'related'), [
    ('Чехлы для смартфонов', 'чехол для смартфонов', 'смартфон'),
    ('Медицинские стеллажи', 'медицинский стеллаж', 'стеллаж'),
    ('Шампунь для собак', 'шампунь для собак', 'шампунь'),
])
def test_specialization_preserves_identity_and_legacy_records(tmp_path, name, specific, related):
    assert normalize_product(name) == specific
    assert product_context(name)['related_kind'] == related
    store = Store(tmp_path / 'products.sqlite3')
    try:
        old = store.ensure_product(name, related)
        assert store.ensure_generic_product(name, branch_identity(name))['id'] == old['id']
        generic = store.ensure_generic_product(related, related)
        assert generic['id'] != old['id']
        assert store.one('SELECT name,normalized FROM products WHERE id=?', (old['id'],)) == {
            'name': name, 'normalized': related,
        }
    finally:
        store.close()


@pytest.mark.parametrize(('opening', 'candidate'), [
    ('промышленные осушители воздуха', 'промышленный осушитель воздуха'),
    ('интеллектуальные датчики протечки воды', 'интеллектуальный датчик протечки воды'),
    ('роботы для очистки солнечных панелей', 'робот для очистки солнечных панелей'),
])
def test_unknown_technology_discovered_before_its_demand_is_checked(opening, candidate):
    assert product_candidates(opening) == [candidate]
    year = datetime.now(timezone.utc).year
    sentence = f'В России в январе {year} вырос спрос на {opening}.'
    assert product_candidates(sentence) == [candidate]
    rows = extract_observations(candidate, sentence, published_at=f'{year}-02-01')
    assert rows and rows[0]['country'] == 'Россия'


def test_structured_name_is_candidate_not_observation():
    sentence = 'Магазин представил каталог.'
    assert product_candidates(sentence, structured_names=['Промышленный осушитель воздуха']) == [
        'промышленный осушитель воздуха',
    ]
    assert extract_observations('промышленный осушитель воздуха', sentence) == []
    assert product_candidates('Вырос интерес к рекламе и увеличились продажи услуг компании.') == []


def test_accessory_activity_is_not_a_phone_purchase():
    pages = [{'text': 'Мы закупаем чехлы для смартфонов.', 'source_id': 1,
              'url': 'https://buyer.example/about'}]
    assert evaluate_fit('чехлы для смартфонов', pages, {}, 'Россия')['status'] == 'FIT'
    assert evaluate_fit('смартфон', pages, {}, 'Россия')['status'] == 'INSUFFICIENT_EVIDENCE'


def test_named_device_remains_a_qualifier_in_an_accessory_name():
    assert normalize_product('Чехлы для iPhone 17') == 'чехол для iphone 17'
    assert product_candidates('Продажи чехлов для iPhone 17 выросли.') == ['чехол для iphone 17']


def test_application_leads_can_come_from_product_and_research():
    solar = buyer_segments('робот для очистки солнечных панелей', technical_only=True)
    assert any('солнечной электростанции' in segment for segment in solar)
    assert buyer_segments('детандер', technical_only=True) == []
    cryogenic = buyer_segments('детандер', evidence=['Детандер применяется на криогенных заводах.'],
                               technical_only=True)
    assert cryogenic == ['криогенный завод закупки']
