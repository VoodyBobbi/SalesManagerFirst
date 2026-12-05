from sales_manager.research.localized_market import localized_claims

NAMES = {'Германия': ('Germany', 'Deutschland'), 'Франция': ('France',), 'Испания': ('Spain', 'España')}


def test_exact_multilingual_sales_claims():
    texts = [
        ('In Deutschland stiegen die Verkäufe von Fahrrädern 2026 um 15 %.', 'Германия', 15),
        ('En France, les ventes de vélos ont augmenté de 12,5 % en 2026.', 'Франция', 12.5),
        ('En España, las ventas de bicicletas aumentaron un 20 % en 2026.', 'Испания', 20),
    ]
    for text, country, amount in texts:
        (product, item), = localized_claims(text, NAMES)
        assert product == 'велосипед'
        assert item == dict(metric='sales_growth', value=amount, unit='percent', period='2026',
                            country=country, published_at='', excerpt=text, measured=True)


def test_forecasts_exports_missing_geography_and_other_metrics_do_not_qualify():
    for text in (
        'In Deutschland werden die Verkäufe von Fahrrädern 2026 um 15 % steigen.',
        'En France, les ventes de vélos ont augmenté de 12,5 % en 2026 à l’exportation.',
        'En España, la cuota de mercado de bicicletas aumentó un 20 % en 2026.',
        'En España, las ventas de bicicletas aumentaron un 20 %.',
        'En un país, las ventas de bicicletas aumentaron un 20 % en 2026.',
        'En España, las ventas de bicicletas aumentaron un 20 % en 2026?',
    ):
        assert not list(localized_claims(text, NAMES))


def test_localized_claim_passes_actual_market_parser():
    from sales_manager.research.geography import canonical_countries, recognized_countries
    from sales_manager.research.market import extract_observations
    text = 'In Deutschland stiegen die Verkäufe von Fahrrädern 2026 um 15 %.'
    facts = extract_observations('велосипед', text, published_at='2026-11-30')
    assert any(item['metric'] == 'sales_growth' and item['value'] == 15 and
               item['country'] == recognized_countries(['DE'])[0] for item in facts)
    assert not canonical_countries(['DE'])


def test_additional_language_queries_and_claims():
    from sales_manager.research.localized_market import local_product_name
    from sales_manager.research.geography import COUNTRY_NAMES, recognized_countries
    assert local_product_name('мука', 'de') == 'Mehl'
    assert local_product_name('велосипед', 'nl') == 'fiets'
    assert local_product_name('пшеничная мука', 'de') == ''
    assert local_product_name('неизвестный товар', 'fr') == ''
    for text, iso in (
        ('In Germany, sales of bicycles increased by 15 % in 2026.', 'DE'),
        ('In Nederland, de verkoop van fietsen steeg met 15 % in 2026.', 'NL'),
        ('In Italia, le vendite di biciclette sono aumentate del 15 % nel 2026.', 'IT'),
        ('Em Portugal, as vendas de bicicletas aumentaram em 15 % em 2026.', 'PT'),
    ):
        (product, fact), = localized_claims(text, COUNTRY_NAMES)
        assert product == 'велосипед' and fact['country'] == recognized_countries([iso])[0]
        assert fact['value'] == 15 and fact['excerpt'] == text
    assert not list(localized_claims('In Germany, sales of bicycle parts increased by 15 % in 2026.', COUNTRY_NAMES))
    assert not list(localized_claims('In Germany, sales of bicycles will increase by 15 % in 2026.', COUNTRY_NAMES))


def test_claim_does_not_borrow_product_from_another_language():
    assert not list(localized_claims('In Germany, sales of Tee increased by 15 % in 2026.', NAMES))


def test_localized_sales_keep_the_observed_market_and_scale():
    for text, value, market in (
            ('2025 wurden in Deutschland 3,8 Mio. Fahrräder verkauft.', 3_800_000, 'Германия'),
            ('In Germany, 1,250 bicycles were sold in 2025.', 1250, 'Германия'),
            ('En France, 2 500 vélos ont été vendus en 2025.', 2500, 'Франция')):
        (product, fact), = localized_claims(text, NAMES)
        assert product == 'велосипед' and fact['metric'] == 'sales'
        assert (fact['value'], fact['unit'], fact['period'], fact['country']) == (value, 'units', '2025', market)
    assert not list(localized_claims('2025 sollen in Deutschland 3,8 Mio. Fahrräder verkauft werden.', NAMES))


def test_target_languages_preserve_sales_amounts_in_saved_text():
    from sales_manager.research.geography import COUNTRY_NAMES
    from sales_manager.research.market import extract_observations

    for text, value, market, unit, expected_product in (
        ('У Беларусі ў 2025 годзе было прададзена 1 200 смартфонаў.', 1200, 'Беларусь', 'units', 'смартфон'),
        ('Қазақстанда 2025 жылы 1,2 млн смартфон сатылды.', 1_200_000, 'Казахстан', 'units', 'смартфон'),
        ('Հայաստանում 2025 թվականին վաճառվել է 1 200 սմարթֆոն։', 1200, 'Армения', 'units', 'смартфон'),
        ('Azərbaycanda 2025-ci ildə 1,2 milyon smartfon satılıb.', 1_200_000, 'Азербайджан', 'units', 'смартфон'),
        ('Кыргызстанда 2025-жылы 1 200 смартфон сатылды.', 1200, 'Кыргызстан', 'units', 'смартфон'),
        ('În Moldova, în 2025 au fost vândute 1.200 de smartphone-uri.', 1200, 'Молдова', 'units', 'смартфон'),
        ('Дар Тоҷикистон соли 2025 1 200 смартфон фурӯхта шуд.', 1200, 'Таджикистан', 'units', 'смартфон'),
        ('Türkmenistanda 2025-nji ýylda 1,2 million smartfon satyldy.', 1_200_000, 'Туркменистан', 'units', 'смартфон'),
        ('O‘zbekistonda 2025-yilda 1,2 ming tonna un sotildi.', 1_200_000, 'Узбекистан', 'kg', 'мука'),
    ):
        (product, fact), = localized_claims(text, COUNTRY_NAMES)
        assert product == expected_product
        assert (fact['value'], fact['unit'], fact['period'], fact['country']) == (value, unit, '2025', market)
        assert any(row['excerpt'] == text and row['country'] == market
                   for row in extract_observations(product, text, published_at='2026-04-15'))


def test_target_language_market_and_period_can_follow_the_measured_subject():
    from sales_manager.research.geography import COUNTRY_NAMES
    from sales_manager.research.market import extract_observations

    cases = (
        ('У 2025 годзе ў Беларусі прададзена 1 200 смартфонаў.', 'смартфон', 'Беларусь', '2025', 1200),
        ('Смартфондар сатылымы Қазақстанда 2026 жылы 20%-ға өсті.', 'смартфон', 'Казахстан', '2026', 20),
        ('Սմարթֆոնների վաճառքը Հայաստանում 2026 թվականին աճել է 18%-ով։', 'смартфон', 'Армения', '2026', 18),
        ('Smartfonların satışı Azərbaycanda 2026-cı ildə 20% artıb.', 'смартфон', 'Азербайджан', '2026', 20),
        ('2025-жылы Кыргызстанда 1 200 смартфон сатылды.', 'смартфон', 'Кыргызстан', '2025', 1200),
        ('În 2026, vânzările de smartphone-uri au crescut cu 20% în Moldova.', 'смартфон', 'Молдова', '2026', 20),
        ('Фурӯши дучархаҳо дар Тоҷикистон соли 2026 ба 18% афзуд.', 'велосипед', 'Таджикистан', '2026', 18),
        ('2025-nji ýylda Türkmenistanda 1 200 smartfon satyldy.', 'смартфон', 'Туркменистан', '2025', 1200),
        ('2025-yilda 1 200 velosiped O‘zbekistonda sotildi.', 'велосипед', 'Узбекистан', '2025', 1200),
    )
    for text, expected, country, period, amount in cases:
        (product, fact), = localized_claims(text, COUNTRY_NAMES)
        assert product == expected
        assert (fact['country'], fact['period'], fact['value']) == (country, period, amount)
        assert any(row['excerpt'] == text and row['period'] == period
                   for row in extract_observations(product, text, published_at='2026-07-01'))

    for text in (
        'Smartfonların ixrac satışı Azərbaycanda 2026-cı ildə 20% artıb.',
        'Смартфондар сатылымы Қазақстанда 2026 жылы 20%-ға өскен жоқ.',
        'În 2026, vânzările de smartphone-uri au crescut cu 20% în Moldova și în România.',
        'În 2026, vânzările de smartphone-uri au crescut cu 20% în Moldova și în 2027.',
    ):
        assert not list(localized_claims(text, COUNTRY_NAMES))


def test_english_claims_bind_market_amount_and_period_in_different_orders():
    from sales_manager.research.geography import COUNTRY_NAMES
    from sales_manager.research.market import extract_observations, market_product_kind

    cases = (
        ('Smartphone sales in Russia grew 20% in 2026.', 'смартфон', 'Россия', '2026', 20, 'percent'),
        ('Smartphone sales in Russia grew 20% in the first quarter of 2026.',
         'смартфон', 'Россия', '2026-Q1', 20, 'percent'),
        ('In Q1 2026, sales of game consoles in Latvia have risen by 12.5 percent.',
         'игровая приставка', 'Latvia', '2026-Q1', 12.5, 'percent'),
        ('In Kazakhstan, 1,250 irrigation valves were sold in March 2026.',
         'irrigation valve', 'Казахстан', '2026-03', 1250, 'units'),
        ('Silicone sealant sales reached 2,500 units in Russia during 2026.',
         'silicone sealant', 'Россия', '2026', 2500, 'units'),
    )
    for text, expected, country, period, amount, unit in cases:
        (product, fact), = localized_claims(text, COUNTRY_NAMES)
        assert market_product_kind(product) == expected
        assert (fact['country'], fact['period'], fact['value'], fact['unit']) == (country, period, amount, unit)
        assert any(row['excerpt'] == text and row['period'] == period
                   for row in extract_observations(product, text, published_at='2026-07-01'))

    for text in (
        'In Russia, smartphone sales for export grew 20% in 2026.',
        'Smartphone sales in Russia and Germany grew 20% in 2026.',
        'Smartphone sales in Russia did not grow 20% in 2026.',
        'Smartphone sales in Russia are projected to grow 20% in 2026.',
        'Smartphone sales in Russia reached 1200 in 2026.',
        'Sales of smartphones and headphones in Russia grew 20% in 2026.',
        'Smartphone sales in Russia grew 20% in 2026 and 2027.',
        'The report was published in Russia, and smartphone sales grew 20% in 2026.',
        'Sales in Russia in Q1 2026:\nSmartphone sales in Germany grew 20%.',
        'Sales in Russia in Q1 2026:\nOverview\nSmartphone sales grew 20%.',
    ):
        assert not list(localized_claims(text, COUNTRY_NAMES))

    text = 'Sales in Russia in Q1 2026:\nSmartphone sales grew 20%.\nWater pump sales grew 30%.'
    (product, fact), = localized_claims(text, COUNTRY_NAMES)
    assert (product, fact['country'], fact['period']) == ('смартфон', 'Россия', '2026-Q1')
    assert fact['excerpt'] == 'Sales in Russia in Q1 2026:\nSmartphone sales grew 20%.'


def test_html_sales_rows_bind_geography_and_units_to_each_product():
    from sales_manager.research.market import _measurement_scope, article_text, extract_observations

    template = '''<article><table><caption>{}</caption>
        <tr><th>Market</th><th>Product</th><th>Year</th><th>Units sold</th></tr>
        <tr><td>Armenia</td><td>Silicone sealants</td><td>2026</td><td>1,500</td></tr>
        <tr><td>Russia</td><td>Smartphones</td><td>2025</td><td>2,400</td></tr>
        </table></article>'''
    article = article_text(template.format('Sales results'))
    (fact,) = extract_observations('silicone sealant', article)
    assert (fact['country'], fact['period'], fact['value']) == ('Армения', '2026', 1500)
    assert _measurement_scope(fact) == 'выборка из таблицы источника'
    assert not extract_observations('silicone sealant', article_text(template.format('Export sales')))
    assert not extract_observations('silicone sealant', article_text(template.format('Projected results')))
