from datetime import datetime, timezone

import pytest

from sales_manager.research.fit_rules import evaluate_fit
from sales_manager.research.geography import COUNTRY_NAMES
from sales_manager.research.localized_market import local_product_name, localized_claims
from sales_manager.research.market import extract_observations
from sales_manager.research.normalization import (
    branch_identity, buyer_application_query, buyer_segments, documented_buyer_applications,
    normalize_product, product_candidates, product_context,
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


def test_industry_fit_applies_to_a_different_product_in_the_same_sector():
    page = {'text': 'Мы поставляем офисную мебель для оснащения рабочих мест.',
            'url': 'https://company.example.ru/', 'source_id': 1}
    assert evaluate_fit('офисный стол', [page], {}, 'Россия')['profile']['rule'] == 'activity:office_furniture'
    assert evaluate_fit('подставка для офисного стола', [page], {}, 'Россия')['status'] != 'FIT'


@pytest.mark.parametrize(('product', 'clause', 'language', 'query_terms', 'direction'), [
    ('Прамысловы сепаратар', 'Прамысловы сепаратар выкарыстоўваецца для ачысткі сцёкавых вод.',
     'be', 'прызначэнне прымяненне', 'ачысткі сцёкавых вод'),
    ('Жылу алмастырғыш', 'Жылу алмастырғыш сүтті салқындату үшін қолданылады.',
     'kk', 'мақсаты қолдану салалары', 'сүтті салқындату'),
    ('Օպտիկական զտիչ', 'Օպտիկական զտիչ կիրառվում է արդյունաբերական չափումների համար։',
     'hy', 'նշանակություն կիրառման ոլորտներ', 'արդյունաբերական չափումների'),
    ('Mübadilə aparatı', 'Mübadilə aparatı havanın soyudulması üçün istifadə olunur.',
     'az', 'təyinatı istifadə sahələri', 'havanın soyudulması'),
    ('Буу чыпкасы', 'Буу чыпкасы абаны тазалоо үчүн колдонулат.',
     'ky', 'арналышы колдонуу тармактары', 'абаны тазалоо'),
    ('Peliculă antireflex', 'Peliculă antireflex este utilizată pentru fabricarea afișajelor industriale.',
     'ro', 'utilizare domenii aplicații', 'fabricarea afișajelor industriale'),
    ('Полонаи оптикӣ', 'Полонаи оптикӣ барои андозагирии саноатӣ истифода мешавад.',
     'tg', 'таъинот соҳаҳои истифода', 'андозагирии саноатӣ'),
    ('Ýylylyk çalşyjy', 'Ýylylyk çalşyjy howany sowatmak üçin ulanylýar.',
     'tk', 'niýetlenilişi ulanylyş ugurlary', 'howany sowatmak'),
    ('Suv o‘lchagich', 'Suv oʻlchagich oqim tezligini aniqlash uchun qoʻllaniladi.',
     'uz', 'maqsadi qoʻllanish sohalari', 'oqim tezligini aniqlash'),
])
def test_unknown_local_terms_can_open_industry_search(product, clause, language, query_terms, direction):
    assert local_product_name(product, language) == ''
    assert local_product_name(product, language, fallback=True) == product
    assert buyer_application_query(product, language) == f'{product} {query_terms}'
    assert list(documented_buyer_applications(product, clause))[0][0] == direction
    assert direction in buyer_segments(product, evidence=[clause], technical_only=True)
    assert not list(documented_buyer_applications(product, 'Другое изделие ' + clause))


def test_unknown_local_term_links_purchase_and_market_fact_without_translation():
    product = 'Suv o‘lchagich'
    page = {'text': 'Suv oʻlchagich sotib olamiz.', 'url': 'https://buyer.uz/', 'source_id': 1}
    assert evaluate_fit(product, [page], {}, 'Узбекистан')['profile']['rule'] == 'documented_purchase'
    page['text'] = 'Mijozlarimiz: «Suv oʻlchagich sotib olamiz».'
    assert evaluate_fit(product, [page], {}, 'Узбекистан')['status'] != 'FIT'
    sentence = 'Oʻzbekistonda 2025-yilda 120 dona suv oʻlchagich sotildi.'
    (name, fact), = localized_claims(sentence, COUNTRY_NAMES)
    assert name == "suv o'lchagich"
    assert (fact['country'], fact['value'], fact['excerpt']) == ('Узбекистан', 120, sentence)


def test_a_denied_purchase_does_not_confirm_a_new_product():
    page = {'text': 'Мы не закупаем керамические мембраны.', 'source_id': 1, 'url': 'https://buyer.example.ru/'}
    assert evaluate_fit('керамическая мембрана', [page], {}, 'Россия')['status'] != 'FIT'


@pytest.mark.parametrize(('subtype', 'reported'), [
    ('грузовик', 'грузовых автомобилей'),
    ('автомобиль с пробегом', 'автомобилей с пробегом'),
    ('электросчетчик', 'электрических счётчиков'),
])
def test_classified_subtype_keeps_its_own_market_measurement(subtype, reported):
    base = 'счетчик' if subtype == 'электросчетчик' else 'автомобиль'
    sentence = f'В России за ноябрь 2026 года продано 400 {reported}.'
    assert extract_observations(subtype, sentence, published_at='2026-12-01')
    assert not extract_observations(base, sentence, published_at='2026-12-01')
