"""Country-aware phone extraction for every supported market."""
import json

import pytest

from sales_manager.research.extraction import parse_page, phone_normalize


LOCAL_NUMBERS = [
    ('Россия', '(495) 123-45-67', '+74951234567'),
    ('Беларусь', '(029) 123-45-67', '+375291234567'),
    ('Казахстан', '(701) 123-45-67', '+77011234567'),
    ('Армения', '10 123456', '+37410123456'),
    ('Азербайджан', '12 123 45 67', '+994121234567'),
    ('Кыргызстан', '312 123 456', '+996312123456'),
    ('Молдова', '22 123 456', '+37322123456'),
    ('Таджикистан', '93 123 45 67', '+992931234567'),
    ('Туркменистан', '12 123456', '+99312123456'),
    ('Узбекистан', '71 123 45 67', '+998711234567'),
]

TRUNK_NUMBERS = [
    ('Россия', '8 (495) 123-45-67', '+74951234567'),
    ('Беларусь', '8 (029) 123-45-67', '+375291234567'),
    ('Казахстан', '8 (701) 123-45-67', '+77011234567'),
    ('Армения', '0 10 123456', '+37410123456'),
    ('Азербайджан', '0 12 123 45 67', '+994121234567'),
    ('Кыргызстан', '0 312 123 456', '+996312123456'),
    ('Молдова', '0 22 123 456', '+37322123456'),
    ('Таджикистан', '8 93 123 45 67', '+992931234567'),
    ('Туркменистан', '8 12 123456', '+99312123456'),
    ('Узбекистан', '8 71 123 45 67', '+998711234567'),
]

INTERNATIONAL_NUMBERS = [
    ('Россия', '+7 495 123-45-67', '+74951234567'),
    ('Беларусь', '+375 29 123-45-67', '+375291234567'),
    ('Казахстан', '+7 701 123 45 67', '+77011234567'),
    ('Армения', '+374 10 123456', '+37410123456'),
    ('Азербайджан', '+994 12 123 45 67', '+994121234567'),
    ('Кыргызстан', '+996 312 123 456', '+996312123456'),
    ('Молдова', '+373 22 123 456', '+37322123456'),
    ('Таджикистан', '+992 93 123 45 67', '+992931234567'),
    ('Туркменистан', '+993 12 123456', '+99312123456'),
    ('Узбекистан', '+998 71 123 45 67', '+998711234567'),
]


@pytest.mark.parametrize('country,raw,expected', LOCAL_NUMBERS)
def test_local_number_is_normalized_for_its_country(country, raw, expected):
    page = parse_page(f'<html><body><p>Тел. {raw}</p></body></html>',
                      'https://company.example/contacts', country)
    assert expected in page['phones']


@pytest.mark.parametrize('country,raw,expected', TRUNK_NUMBERS)
def test_domestic_trunk_prefix_is_normalized(country, raw, expected):
    page = parse_page(f'<html><body><p>Телефон: {raw}</p></body></html>',
                      'https://company.example/contacts', country)
    assert expected in page['phones']


@pytest.mark.parametrize('country,raw,expected', INTERNATIONAL_NUMBERS)
def test_international_number_keeps_its_country_code(country, raw, expected):
    page = parse_page(f'<html><body><p>Phone: {raw}</p></body></html>',
                      'https://company.example/contacts', country)
    assert expected in page['phones']


def test_tel_link_uses_the_page_country():
    page = parse_page('<p><a href="tel:8%20(029)%20123-45-67">Позвонить</a></p>',
                      'https://company.example/contacts', 'Беларусь')
    assert page['phones'] == ['+375291234567']
    assert page['phone_values'] == ['8%20(029)%20123-45-67']


def test_structured_json_ld_telephone_uses_the_page_country():
    data = {'@type': 'Organization', 'name': 'Покупатель',
            'url': 'https://company.example/', 'telephone': '8 (701) 123-45-67'}
    page = parse_page('<script type="application/ld+json">' + json.dumps(data) + '</script>',
                      'https://company.example/', 'Казахстан')
    assert page['phones'] == ['+77011234567']


def test_microdata_telephone_uses_the_page_country():
    html = ('<div itemscope itemtype="https://schema.org/Organization">'
            '<span itemprop="name">Покупатель</span>'
            '<meta itemprop="telephone" content="0 22 123 456"></div>')
    page = parse_page(html, 'https://company.example/', 'Молдова')
    assert page['phones'] == ['+37322123456']


def test_numeric_identifiers_are_not_phones():
    html = ('<p>ИНН 7701234560</p><p>Артикул 1234567890</p>'
            '<p>Договор № 1234567890123</p><p>Цена 1 234 567 руб.</p>'
            '<p>Дата 12.12.2025</p><p>Код 100 200 300</p>')
    page = parse_page(html, 'https://company.example/contacts', 'Россия')
    assert page['phones'] == []


def test_unlabelled_bare_digits_are_not_phones():
    page = parse_page('<p>74951234567</p><p>375291234567</p>',
                      'https://company.example/contacts', 'Россия')
    assert page['phones'] == []


def test_phone_inside_a_third_party_developer_credit_is_not_saved():
    html = ('<p>Наша почта: sales@company.example</p>'
            '<footer><p>Разработка сайта</p><p>Тел. +7 495 111-22-33</p></footer>')
    page = parse_page(html, 'https://company.example/', 'Россия')
    assert page['phones'] == []


def test_phone_normalize_reports_nothing_for_an_ambiguous_short_number():
    assert phone_normalize('123 456 789', 'Беларусь') == ''
    assert phone_normalize('123456789', 'Россия') == ''
