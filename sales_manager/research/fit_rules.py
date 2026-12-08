"""Evidence-backed activity/product rules, independent from network and language models."""
import re

from .extraction import domain_of
from .geography import COUNTRY_NAMES, recognized_countries
from .localized_market import localized_product_kind
from .normalization import (CATEGORIES, CONSUMER_ELECTRONICS, COUNTRY_CODES, IT_EQUIPMENT,
                            PRODUCTS, clean_text, market_product_kind, mentions_product, normalize_product,
                            osm_filters, product_phrase)

RULE_VERSION = 'activity-fit-v27'

# A label is recorded only with a matching saved passage or a structured OSM tag.
ACTIVITIES = (
    ('office_furniture', 'офисная мебель', r'офисн\w*\s+мебел\w*|мебел\w*\s+для\s+офис\w*'),
    ('office_outfit', 'оснащение офисов', r'оснащ\w*\s+офис\w*|оборудован\w*\s+рабоч\w*\s+мест\w*|комплексн\w*\s+оснащ\w*\s+рабоч\w*'),
    ('autoparts', 'автозапчасти', r'автозапчаст\w*|автомобильн\w*\s+запчаст\w*|auto\s*parts'),
    ('car_service', 'обслуживание автомобилей', r'автосервис\w*|ремонт\w*\s+автомобил\w*|станци\w*\s+техническ\w*\s+обслуживан\w*'),
    ('fleet', 'эксплуатация транспорта', r'транспортн\w*\s+компани\w*|собственн\w*\s+автопарк\w*|грузоперевоз\w*'),
    ('cleaning', 'профессиональная уборка', r'клинингов\w*\s+(?:компани|услуг|организац)\w*|профессиональн\w*\s+уборк\w*|услуг\w*\s+(?:по\s+)?уборк\w*|уборк\w*\s+(?:офис|помещен)\w*'),
    ('hospitality', 'гостиничные услуги', r'гостиниц\w*|отел\w*|\bhotel\b'),
    ('food_service', 'общественное питание', r'\bкафе\b|кофейн\w*|ресторан\w*|общественн\w*\s+питан\w*|\bcafe\b|\brestaurant\b'),
    ('bakery', 'производство хлебобулочной продукции',
     r'хлебозавод\w*|хлебокомбинат\w*|\b(?:пекарн\w*|bakery)\b|'
     r'хлебопекарн\w*\s+(?:предприяти|комбинат|завод|производств)\w*|'
     r'(?:производ\w*|выпуска\w*|выпечк\w*)[^.!?;\n]{0,40}(?:хлеб\w*|булочн\w*)|'
     r'хлебобулочн\w*[^.!?;\n]{0,30}производств\w*'),
    ('confectionery', 'производство и продажа кондитерских изделий',
     r'кондитерск\w*\s+(?:фабрик|производств|цех|магазин)\w*|\bconfectionery\b'),
    ('food_retail', 'продажа продуктов питания', r'продуктов\w*\s+магазин\w*|магазин\w*\s+продукт\w*|продаж\w*\s+продукт\w*\s+питан\w*'),
    ('office_beverages', 'обеспечение сотрудников напитками',
     r'(?:обеспеч\w*|снабж\w*|предоставля\w*|разда\w*).{0,40}(?:сотрудник|персонал|работник)\w*.{0,40}'
     r'(?:кофе|ча[йяею]|напитк)\w*|(?:кофе|ча[йяею]|напитк)\w*.{0,40}'
     r'(?:для\s+(?:сотрудник|персонал|работник)\w*|сотрудник|персонал|работник)\w*|'
     r'кофе[- ]?(?:пойнт|брейк|зона)|чайная\s+комната|меню\s+(?:кофе|ча[йяею]|напитк)\w*'),
    ('packaging', 'поставки упаковки', r'(?:постав\w*|производ\w*|каталог\w*|продаж\w*).{0,65}упаков\w*|упаковочн\w*\s+материал\w*'),
    ('shipping', 'комплектация и отправка товаров', r'отправ\w*\s+заказ\w*|упаков\w*\s+(?:сво\w*\s+)?продукци\w*|фулфилмент\w*|комплектаци\w*\s+заказ\w*'),
    ('manufacturer', 'производство продукции', r'(?:производител\w*|производим|производств\w*).{0,65}(?:продукц|товар|издел|мебел|одежд|продукт)\w*|(?:наш\w*|собственн\w*)\s+(?:завод|фабрик)\w*'),
    ('electronics', 'электроника', r'магазин\w*\s+(?:(?:бытов\w*\s+)?техник\w*\s+и\s+)?электроник\w*|дистрибьютор\w*\s+электроник\w*|(?:продаж\w*|прода[её](?:т|м|ют)).{0,35}(?:электроник|компьютер)\w*|сервисн\w*\s+центр\w*[^.!?;\n]{0,65}(?:электроник|компьютер|ноутбук|смартфон|телефон|планшет)\w*'),
    ('it_supply', 'поставки IT-оборудования',
     r'(?:поставщик|дистрибьютор|интегратор)\w*.{0,40}(?:IT|ИТ|сервер|сетев)\w*|'
     r'(?:продаж\w*|поставля\w*|каталог\w*).{0,40}(?:серверн\w*\s+оборудован|систем\w*\s+хранени|сетев\w*\s+коммутатор)\w*'),
    ('server_ops', 'эксплуатация серверного оборудования',
     r'(?:дата[- ]?центр|центр\w*\s+обработк\w*\s+данн\w*|хостинг\w*)|'
     r'(?:эксплуатир\w*|развёртыва\w*|развертыва\w*|обслужива\w*|используем).{0,40}сервер\w*|'
     r'серверн\w*\s+(?:парк|инфраструктур|площадк)\w*'),
    ('construction', 'строительство и ремонт', r'строительн\w*\s+компани\w*|подрядчик\w*|услуг\w*.{0,35}ремонт\w*\s+помещен\w*|магазин\w*\s+стройматериал\w*'),
    ('furniture', 'продажа мебели', r'магазин\w*\s+мебел\w*|поставщик\w*\s+мебел\w*|каталог\w*\s+мебел\w*|'
     r'\bfurniture\s+(?:store|shop|supplier|wholesaler)|\bmöbel(?:handel|haus|geschäft)|\bmagasin de meubles\b'),
    ('agriculture', 'сельское хозяйство', r'фермерск\w*\s+хозяйств\w*|агропредприят\w*|садов\w*\s+центр\w*'),
    ('pet_retail', 'зоотовары', r'зоомагазин\w*|магазин\w*\s+зоотовар\w*'),
)

OSM_ACTIVITIES = {
    ('shop', 'bakery'): 'bakery', ('craft', 'bakery'): 'bakery',
    ('shop', 'confectionery'): 'confectionery', ('shop', 'supermarket'): 'food_retail',
    ('shop', 'furniture'): 'furniture', ('shop', 'car_parts'): 'autoparts',
    ('shop', 'car_repair'): 'car_service', ('shop', 'electronics'): 'electronics',
    ('shop', 'computer'): 'electronics', ('shop', 'mobile_phone'): 'electronics',
    ('amenity', 'cafe'): 'food_service', ('amenity', 'restaurant'): 'food_service',
    ('tourism', 'hotel'): 'hospitality', ('office', 'cleaning'): 'cleaning',
    ('shop', 'hardware'): 'construction', ('shop', 'doityourself'): 'construction',
    ('craft', 'builder'): 'construction', ('shop', 'pet'): 'pet_retail',
    ('amenity', 'internet_cafe'): 'server_ops',
    ('shop', 'honey'): 'honey_trade', ('shop', 'clothes'): 'apparel',
    ('craft', 'cabinet_maker'): 'furniture_maker',
}
OSM_LABELS = {'honey_trade': 'торговля мёдом', 'apparel': 'продажа одежды',
              'furniture_maker': 'столярное производство мебели'}

OWN_PURCHASE = (r'\b(?:закупаем|покупаем|we (?:buy|purchase|source)|wir (?:kaufen|beziehen)|'
                r'nous achetons|compramos|achizi[țţt]ion[ăa]m|cump[ăa]r[ăa]m)\b')
OWN_USE = (r'\b(?:используем|эксплуатируем|развёртываем|развертываем|оснащаем|we (?:use|operate|install)|'
           r'nous utilisons|wir (?:verwenden|betreiben)|utilizamos|folosim|utiliz[ăa]m)\b')
_RO_SALE_VERBS = r'(?:vindem|comercializ[ăa]m|distribuim)'
_RO_COLLECTIONS = r'colec[țţt]iile'
_RO_COLLECTION_VERBS = r'(?:cuprind|includ|reunesc)'
_RO_OWN_ASSORTMENT = rf'\b(?:{_RO_SALE_VERBS}|{_RO_COLLECTIONS} noastre\s+{_RO_COLLECTION_VERBS})\b'
_RO_CURRENT_COLLECTION = re.compile(rf'\b{_RO_COLLECTIONS} actuale\s+{_RO_COLLECTION_VERBS}\b', re.I)
_RO_CATALOG_TITLE = re.compile(r'\b(?:cump[ăa]r[ăa]|magazin online|catalog de produse)\b', re.I)
_OWN_RETAIL_OFFER = r'\bу\s+нас\s+можно\s+купить\b'
OWN_SALE = (r'\b(?:прода[её]м|поставля[её]м|предлагаем|реализуем|we (?:sell|supply|stock|import|offer))\b|'
            + _OWN_RETAIL_OFFER + '|' + _RO_OWN_ASSORTMENT)
ASSORTMENT = (r'магазин|каталог|прода[её]м|продаж|поставля[её]м|ассортимент|дистрибьют|'
              r'\bоптом\b|\bоптов\w*\s+(?:поставк|торговл)\w*|'
              r'\b(?:wholesal\w*|distribut\w*|supplier|we (?:sell|supply|stock|import)|shop|catalogue?|'
              r'großhandel|fachhandel|lieferant|sortiment|vente|grossiste|fournisseur|'
              r'distribuidor\w*|proveedor\w*|mayorista\w*|tienda)\b|' + _OWN_RETAIL_OFFER + '|' + _RO_OWN_ASSORTMENT)
SALE_HEADING = re.compile(r'^\s*(?:wholesale\s+)?sales?\s+of\s+', re.I)
SALE_ITEM_SEPARATOR = re.compile(r'\s*,\s*(?:and\s+)?|\s+(?:and|&)\s+', re.I)
TECHNICAL_SALE_CONTEXT = re.compile(
    r'\b(?:классификаци|маркировк|сертификаци|регулировани)\w*|'
    r'\b(?:classification|label(?:ing|ling)|certification|regulations?|regulatory)\b', re.I)
_KEYWORD_LIST = re.compile(
    r'^\s*(?:ключевые\s+слова(?:\s+для\s+поиска(?:\s+компании)?)?|теги|'
    r'(?:search\s+)?keywords(?:\s+for\s+[^:\n]{1,60})?|tags|cuvinte\s+cheie|etichete)'
    r'\s*(?:[:：—–]|$)', re.I)
OFFER_ADDON = re.compile(r'\b(?:аксессуар\w*|чех\w*|креплен\w*|вкладыш\w*|запчаст\w*|'
                         r'accessor\w*|cases?|covers?|mounts?|parts?|liners?)\b', re.I)


def technical_sale_reference(sentence):
    """A description of selling rules does not establish the site's own trade."""
    return bool(TECHNICAL_SALE_CONTEXT.search(sentence)
                and re.search(r'\b(?:продаж\w*|sales?)\b', sentence, re.I)
                and not re.search(OWN_SALE, sentence, re.I))

def informational_keywords(text):
    return bool(_KEYWORD_LIST.match(text))


def _sale_heading_lists(product, item_text):
    """Read whole goods in a heading, rejecting lists with an unbound shared noun."""
    if item_text.rstrip().endswith('?'):
        return False
    items = SALE_ITEM_SEPARATOR.split(item_text.strip(' .!'))
    forms = [localized_product_kind(item, 'en') for item in items]
    if len(items) > 1:
        # A partial match is ambiguous in phrases like "smartphone and tablet
        # cases"; only lists of independently recognized items establish trade.
        return all(forms) and product in forms
    item = clean_text(items[0])
    return forms[0] == product or market_product_kind(item) == product or bool(product_phrase(product).fullmatch(item))


def _own_offer_quote(product, page):
    offer = page.get('own_product_offer')
    if not offer or not page.get('source_id') or page.get('publication'):
        return ''
    name = offer['name']
    title = clean_text(name)
    if not product_phrase(product).fullmatch(title) and localized_product_kind(title, 'en') != product:
        # A specific model may follow the product and its declared brand.
        # Unsupported modifiers or another kind of item do not become evidence.
        product_prefix = product_phrase(product).match(title)
        brand = clean_text(offer['brand'])
        if not product_prefix or not brand:
            return ''
        suffix = title[product_prefix.end():].strip()
        if suffix != brand and not suffix.startswith(brand + ' '):
            return ''
        model = name.split()[len(title[:product_prefix.end()].split()) + len(brand.split()):]
        if OFFER_ADDON.search(' '.join(model)) or any(not re.search(r'[A-Z0-9]', part) for part in model):
            return ''
    quote = re.search(r'\s+'.join(map(re.escape, name.split())), page['text'], re.I)
    return quote[0] if quote else ''


NEARBY_PLACE = (r'рядом(?:\s+с(?:\s+нами)?)?|поблизости|по\s+соседству|через\s+дорогу|'
                r'(?:вход|проход|дойти|пройти|доехать|проехать)\s+через|'
                r'в\s+соседн\w*\s+(?:здани|дом|помещени)\w*|напротив|мимо')
LOCATION_VERB = r'(?:наход|располож|работа|откр|действу|видн)\w*|есть'
OWN_SUBJECT = (r'(?:наш\w*|собственн\w*|у\s+нас|'
               r'мы\s*(?:[—–-]|являемся|владеем|открыли|открываем|управляем))')
AUDIENCE = re.compile(
    r'\bдля\s+(?:(?:предприяти|организаци|представител|посетител|участник|владельц)\w*\s+)?$'
    r'|\b(?:участник\w*|экспонент\w*|посетител\w*)\s+(?:выставк\w*|мероприяти\w*|форум\w*)\b'
    r'|\b(?:for|pour les|für)\s+(?:the\s+)?(?:owners of\s+|operators of\s+)?$',
    re.I,
)
REPORTED_ACTIVITY = re.compile(
    r'\b(?:рассказал\w*|сообщил\w*|заявил\w*|в интервью|по данным|по словам|'
    r'переподготовк\w*|повышени\w*\s+квалификаци\w*|слушател\w*|'
    r'делов\w*\s+программ\w*|отраслев\w*\s+аналитик\w*)\b', re.I)
THIRD_PARTY_INDUSTRY = re.compile(
    r'\b(?:оборудован\w*|инвентар\w*|ингредиент\w*|добавк\w*|решени\w*|услуг\w*|'
    r'курс\w*|обучен\w*|семинар\w*)\s+(?:[^\n.;:]{0,45}\s+)?для\s+'
    r'|\b(?:исследован\w*|научно[- ]исследовательск\w*)[^.!?;\n]{0,80}\b(?:применени|производств)\w*'
    r'|\b(?:организатор\w*|экспонент\w*|участник\w*|посетител\w*)\s+'
    r'(?:международн\w*\s+)?(?:выставк\w*|форум\w*|конференци\w*)\b'
    r'|\b(?:благодарственн\w*\s+письм\w*|купить\s+\w+\s+оборудован\w*|'
    r'проектирован\w*[^.!?;]{0,80}(?:технологическ\w*\s+лини\w*|под ключ)|'
    r'устройств\w*\s+для\s+расстойк\w*|автоматизац\w*\s+работ\w*\s+в\s+пекарн\w*)\b', re.I)
EVENT_PAGE = re.compile(r'\b(?:выставк[аиу]|форум|конференция|exhibition|trade\s+fair)\b', re.I)
BAKERY_ROLE = re.compile(
    r'\b(?:хлебозавод\w*|хлебокомбинат\w*|пекарн\w*|bakery|bäckerei\w*|boulangerie\w*|'
    r'panader[ií]a\w*|panifici\w*|bakkerij\w*|padaria\w*)\b', re.I)
CONFECTIONERY_ROLE = re.compile(r'\b(?:кондитерск\w*\s+(?:фабрик|цех|магазин)\w*|confectionery)\b', re.I)
BAKERY_PRODUCTION = re.compile(
    r'\b(?:производ\w*|выпуска\w*|выпека\w*|изготавлив\w*|выпечк\w*)[^.!?;\n]{0,45}'
    r'\b(?:хлеб(?:а|ом|ов|ы|обулочн\w*)?|булоч\w*|выпечк\w*|кондитерск\w*\s+издели\w*)\b|'
    r'\b(?:we bake bread|wir backen brot|nous fabriquons du pain|elaboramos pan)\b', re.I)
CONFECTIONERY_PRODUCTION = re.compile(
    r'\b(?:производ\w*|выпуска\w*|изготавлив\w*|выпека\w*|прода[её]\w*)\s+'
    r'(?:сво\w*\s+|собственн\w*\s+)?(?:кондитерск\w*\s+(?:издели|продукци)\w*|'
    r'торт\w*|конфет\w*|печень\w*|пирожн\w*)\b', re.I)
BAKERY_THIRD_PARTY = re.compile(
    r'\b(?:проектирован\w*|машиностроительн\w*|научно[- ]исследовательск\w*|'
    r'оборудован\w*|выставк\w*|machinery|equipment|techniqu\w*|engineering)\b', re.I)
BAKERY_CONTEXT = re.compile(
    r'\b(?:на|для)\s+(?:предприяти|фабрик|завод)\w*\s+(?:по\s+)?производств\w*'
    r'|\b(?:проектир\w*|дозир\w*|взвешив\w*)[^.!?;\n]{0,160}\b(?:хлебопекарн|кондитерск)\w*', re.I)
INDIRECT_MATERIAL = re.compile(
    r'\b(?:дозир\w*|взвешив\w*|измельчен\w*|фасов\w*|транспортиров\w*)'
    r'(?:\s*[,и]\s+\w+){0,3}\s*$', re.I)
BAKED_FOOD_EVIDENCE = {
    'bakery': (BAKERY_ROLE, BAKERY_PRODUCTION),
    'confectionery': (CONFECTIONERY_ROLE, CONFECTIONERY_PRODUCTION),
}
FOOD_ACTIVITIES = frozenset({'bakery', 'confectionery', 'food_service', 'food_retail'})
COMMERCE_VERB = r'(?:закупаем|покупаем|используем|прода[её]м|поставля[её]м|принимаем)'
COMMERCE_CLAUSE = (rf',\s*(?=(?:а(?!\s+также\b)|но(?!\s+(?:и|также)\b)|зато|однако)\b|'
                   rf'(?:(?:и|мы)\s+)*(?:не\s+)?{COMMERCE_VERB}\b)'
                   rf'|\s+(?=и\s+(?:мы\s+)?(?:не\s+)?{COMMERCE_VERB}\b)')
SENTENCE_BREAK = re.compile(r'(?<=[.!?;])\s+|[\r\n]+')
CLAUSE_BOUNDARY = re.compile(SENTENCE_BREAK.pattern + '|' + COMMERCE_CLAUSE, re.I)
CONTEXT_BOUNDARY = re.compile(r'[.!?;\r\n]|' + COMMERCE_CLAUSE, re.I)
LOCATION_STATEMENT = (r'\b(?:(?:зарегистрир\w*|находимся|находится|располож\w*|открыт\w*|работаем)'
                      r'\s+(?:в\s+)?|(?:страна|адрес|местонахождени\w*)\s*[:—–-]\s*)')
COUNTRY_WORDS = {'Россия': r'росси(?:я|ю|и|ей|ею)|russia|рф',
                 'Беларусь': r'беларус\w*|belarus', 'Казахстан': r'казахстан\w*|kazakhstan',
                 'Кыргызстан': r'кыргыз\w*|киргиз\w*|kyrgyz\w*', 'Молдова': r'молдов\w*|moldova'}


def _landmark_activity(before, matched, after):
    """Keep an owned activity with an address, but exclude businesses used as landmarks."""
    before = clean_text(before)
    if re.search(rf'\b{OWN_SUBJECT}\s*$', before):
        return False
    if re.search(rf'\b(?:{NEARBY_PLACE})(?:\s+(?:{LOCATION_VERB}))?[\s:—–-]*$', before):
        return True
    if re.match(rf'(?:(?:{LOCATION_VERB})\s+)?(?:{NEARBY_PLACE})\b', clean_text(after)):
        return True
    # A multi-sentence citation cannot borrow ownership from an earlier claim.
    for clause in CLAUSE_BOUNDARY.split(matched):
        statement = clean_text(clause)
        if (re.search(rf'\b(?:{NEARBY_PLACE})\b', statement)
                and not re.match(rf'(?:в\s+)?{OWN_SUBJECT}(?:\s|$)', statement)):
            return True
    return False


def _denied_assortment(sentence):
    """A denial is evidence to review, not an affirmative assortment claim."""
    value = clean_text(sentence)
    return bool(re.search(
        rf'\bnu\s+{_RO_SALE_VERBS}\b|'
        r'\bне\s+(?:продаем|продает|продают|поставляем|поставляет|реализу\w*|предлага\w*|'
        r'занима\w*\s+(?:оптов\w*\s+|розничн\w*\s+)?(?:продаж\w*|торговл\w*))|'
        r'\b(?:продаж\w*|поставк\w*|реализаци\w*|торговл\w*)[^.!?;]{0,100}\bне\s+'
        r'(?:осуществля\w*|производ\w*|вед[её]\w*)|'
        r'\bнет\b[^.!?;]{0,80}\bассортимент\w*|'
        r'\bассортимент\w*[^.!?;]{0,80}\bнет\b|'
        r'\bотсутств\w*[^.!?;]{0,80}\b(?:ассортимент\w*|продаж\w*|каталог\w*)|'
        r'\bне\s+представлен\w*[^.!?;]{0,80}\bассортимент\w*', value))


def _own_activity(text, start, end, code=''):
    """Exclude explicit reporting/client examples rather than treating them as trade."""
    line_start = text.rfind('\n', 0, start) + 1
    heading = text[:line_start].rstrip().rsplit('\n', 1)[-1]
    keyword_heading = _KEYWORD_LIST.match(heading)
    if (informational_keywords(text[line_start:])
            or keyword_heading and not heading[keyword_heading.end():].strip()):
        return False
    left = max(0, start - 150)
    separators = [separator for separator in CONTEXT_BOUNDARY.finditer(text, left, min(len(text), start + 30))
                  if separator.end() <= start]
    if separators:
        left = separators[-1].end()
    matched = text[start:end]
    right = end if matched.rstrip().endswith(('.', '!', '?', ';')) else min(len(text), end + 120)
    separator = CONTEXT_BOUNDARY.search(text, end, right)
    if separator:
        right = separator.start()
    before = text[left:start]
    after = text[end:right]
    fragment = clean_text(before + matched + after)
    # General descriptions of how a material is used do not identify its user.
    # A passive sentence may still identify the organization ("used at our plant").
    if (re.search(r'\b(?:(?:использу|применя)ется|(?:использу|применя)ются)\s+(?:для|при|в)\b|'
                  r'\b(?:is|are)\s+used\s+(?:for|in|to)\b', fragment)
            and not re.search(r'\b(?:мы|нами|у нас|наш\w*|our|we|by us)\b', fragment)):
        return False
    if re.search(r'\b(?:если\s+вы\s+(?:видите|заметили|обнаружили)|if you (?:see|notice|find))\b', fragment):
        return False
    if re.search(r'\b(?:our clients?|our customers?|customer story|case study|'
                 r'unser(?:e|er) kund\w*|not (?:a|an|in|selling)|do not (?:sell|use|buy|stock))\b|'
                 r'\b(?:clien[țţt]ii|partenerii) no[șşs]tri\b|'
                 r'\bнаш\w*\s+(?:клиент|партнер)\w*|'
                 r'\b(?:клиент|партнер)\w*\s*[:—–-]|'
                 r'\b(?:клиент|партнер)\w*\s+(?:(?:компани|организаци)\w*\s*[:—–-]|'
                 r'(?:владе|закупа|использу|прода|поставля|откр|работа|явля|сообщ|рассказ|заяви)\w*)|'
                 r'\b(?:кейс|портфолио)\b|'
                 r'\b(?:в|из|по)\s+(?:его|ее|их)\s+(?:каталог|магазин|ассортимент|производств)\w*|'
                 r'\b(?:вчера|недавно)\s+открыл\w*\s+(?!наш\w*\b)', fragment):
        return False
    if _landmark_activity(before, matched, after):
        return False
    before_clean = clean_text(before)
    if AUDIENCE.search(before_clean) or REPORTED_ACTIVITY.search(fragment):
        return False
    if code in FOOD_ACTIVITIES:
        if THIRD_PARTY_INDUSTRY.search(_sentence_quote(text, start, end)) or re.search(
                r'\bдля\s+(?:предприяти|организаци|посетител|участник|столов)\w*[^.;!?]{0,150}$',
                before_clean, re.I):
            return False
        if re.search(r'\b(?:оборудован|технологи|отрасл|промышленност|подотрасл)\w*\b', fragment, re.I):
            if not re.search(r'\b(?:наш[аи]\s+|мы\s+|выпека\w*\s+|производим\s+)', fragment, re.I):
                return False
    if (re.search(r'\bдля\s+(?:предприяти|организаци|посетител|участник)\w*[^:;]{0,55}:', before_clean)
            or re.match(r'\s*(?:[,и]\s+)*(?:оборудовани|инвентар|техник|семинар|ассоциаци)\w*',
                        after, re.I) and code in ('bakery', 'confectionery', 'food_service')):
        return False
    # Client lists are often separated from their heading by a line break.
    if (re.fullmatch(r'(?:наш\w*\s+)?(?:клиент|партнер)\w*', clean_text(heading.rstrip(' \t\r:—–-')))
            and not re.match(r'(?:мы|наш\w*)\b', fragment)):
        return False
    if code == 'electronics' and _denied_assortment(fragment):
        return False
    if re.search(r'разраб\w*\s+(?:сайт|программ|crm)|созда[её]м\s+сайт|создани\w*\s+сайт|'
                 r'продвижени\w*\s+сайт|публикуем\s+новост|новости\s+рынка|обзор\s+рынка|'
                 r'новостн\w*\s+портал|обучени\w*\s+персонал|наши\s+клиенты\s*[—–:-]', fragment):
        return False
    if (not re.search(r'\bне\s+только\s*$', before_clean, re.I)
            and re.search(r'\b(?:не|нет|без)(?:\s+(?:(?:являемся|является|занимаемся|предлагаем|оказываем|работаем\s+как)\s*)?(?:[а-яё]+\s*){0,2})?$', before_clean, re.I)):
        return False
    if code in ('food_service', 'hospitality', 'cleaning', 'manufacturer', 'agriculture'):
        if re.search(r'(?:мебел\w*|оборудован\w*|сайт\w*|crm|программ\w*|посуд\w*|реклам\w*).{0,70}\bдля\b', clean_text(before)):
            return False
        if re.search(r'наши\s+(?:клиенты|партнеры)|портфолио|реализованные\s+проекты', clean_text(before)):
            return False
    return True


def _page_clauses(pages):
    for page in pages:
        text = page.get('text', '')
        start = 0
        for separator in CLAUSE_BOUNDARY.finditer(text):
            yield page, start, separator.start()
            start = separator.end()
        yield page, start, len(text)


def _sentence_quote(text, start, end):
    left = max(0, start - 260)
    for separator in SENTENCE_BREAK.finditer(text, left, start):
        left = separator.end()
    left = max(left, end - 220)
    right = min(len(text), left + 300)
    separator = SENTENCE_BREAK.search(text, end, right)
    return text[left:separator.start() if separator else right].strip()


def _company_country(pages, metadata, country):
    if (metadata.get('entity_id') and metadata.get('country_verified', True)) or (
            metadata.get('provider') == 'overpass' and metadata.get('source_url')):
        return country
    candidates = {item for item in (country, *metadata.get('company_countries', ())) if item in COUNTRY_CODES}
    declared = recognized_countries(page.get('organization_country', '') for page in pages)
    if declared:
        return declared[0] if len(declared) == 1 and declared[0] in candidates else ''
    text = clean_text(' '.join(page.get('text', '') for page in pages))
    terms = {item: r'\b(?:' + COUNTRY_WORDS.get(item, '|'.join(re.escape(clean_text(alias))
             for alias in COUNTRY_NAMES.get(item, (item,)))) + r')\b'
             for item in candidates}
    explicit = [item for item, pattern in terms.items() if re.search(LOCATION_STATEMENT + pattern, text)]
    if explicit:
        return explicit[0] if len(explicit) == 1 else ''
    tld = [item for item in candidates if any(domain_of(page.get('url', '')).endswith('.' + COUNTRY_CODES[item].lower())
                                              for page in pages)]
    if tld:
        return tld[0] if len(tld) == 1 else ''
    phones = [str(phone) for page in pages for phone in page.get('phones', ())]
    called_from = {item for item, prefixes in {'Россия': ('+73', '+74', '+78', '+79'),
                                               'Беларусь': ('+375',), 'Казахстан': ('+76', '+77'),
                                               'Армения': ('+374',), 'Азербайджан': ('+994',),
                                               'Кыргызстан': ('+996',), 'Молдова': ('+373',),
                                               'Таджикистан': ('+992',), 'Туркменистан': ('+993',),
                                               'Узбекистан': ('+998',)}.items()
                   if item in candidates and any(phone.startswith(prefixes) for phone in phones)}
    if len(called_from) == 1:
        return called_from.pop()
    mentioned = [item for item, pattern in terms.items() if re.search(pattern, text)]
    return mentioned[0] if len(mentioned) == 1 else ''


def activity_profile(pages, metadata, country):
    facts = []
    owner_identity = ' '.join((pages[0].get(field) or '') for field in ('name', 'title')) if pages else ''
    for code, label, pattern in ACTIVITIES:
        culinary_evidence = BAKED_FOOD_EVIDENCE.get(code)
        best_fact = None
        best_strength = 0
        for page in pages:
            text = page.get('text', '')
            # A page can mention a client's activity first and its own later.
            # Evaluate every occurrence against its own surrounding sentence.
            for original in re.finditer(pattern, text.replace('ё', 'е'), re.I):
                if not _own_activity(text, original.start(), original.end(), code):
                    continue
                quote = _sentence_quote(text, original.start(), original.end())
                fact = {'code': code, 'label': label, 'quote': quote[:350],
                        'source_id': page.get('source_id'), 'source_url': page.get('url', '')}
                if culinary_evidence:
                    # Check the owner's identity before promoting descriptions
                    # of an industry served by a supplier or integrator.
                    role, production = culinary_evidence
                    if (BAKERY_THIRD_PARTY.search(owner_identity) or BAKERY_THIRD_PARTY.search(quote)
                            or BAKERY_CONTEXT.search(quote) or quote.endswith('?')):
                        continue
                    producer = production.search(quote)
                    owner = role.search(owner_identity)
                    current = not re.search(r'\b(?:18|19)\d{2}\b|\b(?:входило|образована|был основан)\b', quote, re.I)
                    strength = 3 if producer and current else 2 if owner and current else 0
                    if strength > best_strength:
                        best_strength, best_fact = strength, fact
                    if strength < 3:
                        continue
                else:
                    facts.append(fact)
                break
            if best_strength == 3 or (facts and facts[-1]['code'] == code):
                break
        if best_fact:
            facts.append(best_fact)
    labels = {**{code: label for code, label, _ in ACTIVITIES}, **OSM_LABELS}
    if metadata.get('provider') == 'overpass' and metadata.get('source_url'):
        for tag, value in sorted(metadata.get('tags', {}).items()):
            code = OSM_ACTIVITIES.get((tag, value))
            if code and code not in {f['code'] for f in facts}:
                snippet = metadata.get('structured_text', '')
                quote = f'{tag}={value}' if f'{tag}={value}' in snippet else f'{tag}: {value}'
                facts.append({'code': code, 'label': labels[code], 'quote': quote,
                              'source_id': metadata.get('structured_source_id'),
                              'source_url': metadata['source_url']})
    return {'activities': facts, 'country': _company_country(pages, metadata, country), 'rule_version': RULE_VERSION}


def _commerce_fit(profile, product_name, page, quote, code, label, relationship):
    profile.update(rule=code, relationship=relationship)
    profile['activities'].append({'code': code, 'label': label, 'quote': quote[:350],
                                  'source_id': page.get('source_id'), 'source_url': page.get('url', '')})
    return {'status': 'FIT', 'potential': False, 'profile': profile,
            'reason': f'Факт: «{quote[:300]}». Связь: {relationship}. '
                      f'Гипотеза: возможно новое предложение товара «{product_name}».'}


def evaluate_fit(product_name, pages, metadata, country):
    product = normalize_product(product_name)
    # Event programs describe exhibitors and visitors. They do not establish
    # that the site owner runs their businesses or buys their supplies.
    pages = [page for page in pages if not EVENT_PAGE.search(' '.join(
        page.get(field, '') or '' for field in ('name', 'title')))]
    profile = activity_profile(pages, metadata, country)
    facts = profile['activities']

    # NOT_FIT is used for explicit incompatibility, never absence of a word.
    for page, start, end in _page_clauses(pages):
        text = page.get('text', '')
        sentence = text[start:end]
        if _explicit_incompatibility(product, sentence):
            if not _own_activity(text, start, end):
                continue
            profile.update(rule='explicit_incompatibility', relationship='Явный отказ от направления')
            return {'status': 'NOT_FIT', 'potential': False, 'profile': profile,
                    'reason': 'Не подходит: на сайте указано «' + _sentence_quote(text, start, end) + '».'}

    strong, weak, relationship = set(), set(), ''
    if product == 'офисное кресло':
        strong = {'office_furniture', 'office_outfit'}
        weak = {'furniture', 'manufacturer'}
        relationship = 'кресла дополняют офисную мебель и оснащение рабочих мест'
    elif product in CATEGORIES['автотовары']:
        strong = {'autoparts', 'car_service', 'fleet'}
        relationship = 'товар соответствует ассортименту автозапчастей или обслуживанию транспорта'
    elif product in CATEGORIES['клининг и гигиена']:
        strong = {'cleaning', 'hospitality', 'food_service'}
        relationship = 'расходные материалы используются для уборки и гигиены помещений'
    elif product in CATEGORIES['упаковка']:
        strong = {'packaging', 'shipping'}
        weak = {'manufacturer'}
        relationship = 'упаковка может использоваться для комплектации и отгрузки продукции'
    elif product in ('кофе', 'чай'):
        # Coffee/tea rules stay product-specific: menu, purchase, staff drinks or food service.
        strong = {'food_service', 'food_retail', 'hospitality', 'office_beverages'}
        relationship = 'напиток подтверждён меню, закупкой или обеспечением сотрудников'
    elif product in ('мука', 'сахар', 'дрожжи'):
        strong = ('bakery', 'confectionery')
        relationship = 'пищевое сырьё может использоваться при изготовлении выпечки и кондитерских изделий'
    elif product in CATEGORIES['продукты питания'] or product in CATEGORIES['общественное питание']:
        strong = {'food_service', 'food_retail', 'hospitality'}
        relationship = 'товар соответствует приготовлению и продаже продуктов питания'
    elif product in CATEGORIES[CONSUMER_ELECTRONICS]:
        strong = {'electronics'}
        relationship = 'товар дополняет ассортимент потребительской электроники'
    elif product in CATEGORIES[IT_EQUIPMENT]:
        strong = {'it_supply', 'server_ops'}
        relationship = 'товар связан с закупкой, развёртыванием или эксплуатацией серверного оборудования'
    elif any(product in CATEGORIES[c] for c in ('строительные материалы', 'отделка и ремонт', 'сантехника', 'инструменты', 'электрика и освещение')):
        strong = {'construction'}
        relationship = 'товар используется в строительстве, ремонте или соответствующем ассортименте'
    elif product in CATEGORIES['мебель'] or product in ('мебель', 'офисная мебель', 'furniture', 'möbel', 'meubles', 'muebles'):
        strong = {'furniture', 'office_furniture'}
        weak = {'hospitality', 'office_outfit'}
        relationship = 'мебель соответствует ассортименту или оснащению помещений'
    elif product in ('мёд', 'мед', 'honey', 'honig', 'miel'):
        strong = {'honey_trade'}
        relationship = 'организация торгует мёдом'
    elif product in ('одежда', 'clothing', 'bekleidung', 'vêtements', 'ropa'):
        strong = {'apparel'}
        relationship = 'организация торгует одеждой'
    elif product in CATEGORIES['сельское хозяйство']:
        strong = {'agriculture'}
        relationship = 'товар относится к снабжению сельского хозяйства'
    elif product in CATEGORIES['зоотовары']:
        strong = {'pet_retail'}
        relationship = 'товар дополняет ассортимент зоомагазина'
    elif product in CATEGORIES['промышленное оборудование'] or product in CATEGORIES['металлоизделия']:
        weak = {'manufacturer'}
        relationship = 'оборудование может использоваться на производстве; назначение требуется уточнить'

    # Explicit purchases and use take precedence over a related activity or
    # an earlier page that lists the product for sale.
    use_evidence = None
    direct_object = OWN_PURCHASE + r'\s+' + product_phrase(product).pattern
    for page, start, end in _page_clauses(pages):
        text = page.get('text', '')
        sentence = text[start:end]
        purchase = re.search(OWN_PURCHASE, sentence, re.I)
        usage = re.search(OWN_USE, sentence, re.I)
        if (not (purchase or usage) or _denied_assortment(sentence) or not _own_activity(text, start, end)):
            continue
        mentioned = mentions_product(product, sentence)
        if purchase and (mentioned or re.search(direct_object, sentence, re.I)):
            return _commerce_fit(profile, product_name, page, sentence, 'documented_purchase',
                                 'закупки организации', 'организация закупает товар')
        if usage and mentioned and use_evidence is None:
            use_evidence = page, sentence
    if use_evidence:
        page, sentence = use_evidence
        return _commerce_fit(profile, product_name, page, sentence, 'documented_use',
                             'использование организацией', 'организация использует товар')

    relevant_facts = facts
    if product in CATEGORIES[CONSUMER_ELECTRONICS] and metadata.get('provider') == 'overpass':
        specialized = set(osm_filters(product)) - {('shop', 'electronics')}
        if not specialized.intersection(metadata.get('tags', {}).items()):
            mapped_url = metadata.get('source_url')
            relevant_facts = [fact for fact in facts if fact['source_url'] != mapped_url]
    if product in ('мука', 'сахар', 'дрожжи'):
        priority = {code: order for order, code in enumerate(strong)}
        matching = min((fact for fact in relevant_facts if fact['code'] in strong),
                       key=lambda fact: priority[fact['code']], default=None)
    else:
        matching = next((fact for fact in relevant_facts if fact['code'] in strong), None)
    potential = next((f for f in facts if f['code'] in weak), None)
    # Exact assortment evidence must describe the organization's own trade.
    for page, start, end in _page_clauses(pages):
        text = page.get('text', '')
        sentence = text[start:end]
        sale_heading = SALE_HEADING.match(sentence)
        sale_item = bool(sale_heading and _sale_heading_lists(product, sentence[sale_heading.end():]))
        assortment = sale_item if sale_heading else re.search(ASSORTMENT, sentence, re.I)
        if not assortment and _RO_CURRENT_COLLECTION.search(sentence):
            # A deictic collection reference needs the page's commerce context.
            assortment = _RO_CATALOG_TITLE.search(page.get('title') or '')
        if (not assortment or technical_sale_reference(sentence) or _denied_assortment(sentence)
                or not _own_activity(text, start, end) or not (mentions_product(product, sentence) or sale_item)):
            continue
        if matching and not re.search(OWN_SALE, sentence, re.I):
            continue
        terms = list(product_phrase(product).finditer(sentence))
        if terms and all(INDIRECT_MATERIAL.search(sentence[:term.start()]) for term in terms):
            continue
        return _commerce_fit(profile, product_name, page, sentence, 'documented_assortment',
                             'ассортимент организации', 'товар входит в ассортимент организации')
    for page in pages:
        if not (quote := _own_offer_quote(product, page)):
            continue
        code = 'documented_assortment'
        offer_relationship = 'товар указан в собственном каталоге организации'
        availability = page['own_product_offer']['availability']
        profile.update(rule=code, relationship=offer_relationship)
        profile['activities'].append({'code': code, 'label': 'ассортимент организации', 'quote': quote,
            'source_id': page['source_id'], 'source_url': page['url'], 'availability': availability})
        stock = ' В карточке указано, что товара нет в наличии.' if availability in ('OutOfStock', 'SoldOut') else ''
        return {'status': 'FIT', 'potential': False, 'profile': profile,
                'reason': f'Факт: «{quote}». Связь: {offer_relationship}.{stock} '
                          f'Гипотеза: возможно новое предложение товара «{product_name}».'}
    if matching:
        profile.update(rule='activity:' + matching['code'], relationship=relationship)
        return {'status': 'FIT', 'potential': False, 'profile': profile,
                'reason': f'Факт: {matching["label"]} — «{matching["quote"]}». Связь: {relationship}. Гипотеза: возможно предложение товара «{product_name}».'}
    application = metadata.get('application')
    if application and profile['country']:
        direction = product_phrase(application['direction'])
        for page, start, end in _page_clauses(pages):
            text = page['text']
            sentence = text[start:end]
            action = re.search(r'\b(?:мы|we)\s+(?:выполняем|проводим|обеспечиваем|'
                               r'осуществляем|производим|perform|provide|operate|carry out)\s+',
                               sentence, re.I)
            if (not page.get('source_id') or domain_of(page['url']) == domain_of(application['url'])
                    or not action or not direction.match(sentence.replace('ё', 'е').replace('Ё', 'Е'), action.end())
                    or not _own_activity(text, start, end) or _denied_assortment(sentence)):
                continue
            relationship = 'в источнике подтверждено применение товара в этом процессе'
            profile.update(rule='documented_application', relationship=relationship)
            profile['activities'].extend([
                {'code': 'documented_application', 'label': 'собственная деятельность', 'quote': sentence[:350],
                 'source_id': page['source_id'], 'source_url': page['url']},
                {'code': 'product_application', 'label': 'подтверждение применения товара',
                 'quote': application['quote'], 'source_id': application['source_id'],
                 'source_url': application['url']},
            ])
            return {'status': 'FIT', 'potential': False, 'profile': profile,
                    'reason': f'Факт: «{sentence[:300]}». Связь: {relationship}.'}
    if potential:
        profile.update(rule='potential:' + potential['code'], relationship=relationship)
        return {'status': 'INSUFFICIENT_EVIDENCE', 'potential': True, 'profile': profile,
                'reason': f'Факт: {potential["label"]} — «{potential["quote"]}». Связь: {relationship}. Нужна проверка применимости товара «{product_name}».'}
    profile.update(rule='no_relation', relationship='')
    return {'status': 'INSUFFICIENT_EVIDENCE', 'potential': False, 'profile': profile,
            'reason': 'Нужна проверка: связь товара с деятельностью компании пока не установлена.'}


def _explicit_incompatibility(product, sentence):
    return bool(re.search(r'деятельность\s+прекращена|компания\s+ликвидирована', sentence, re.I)
                or (re.search(r'\bне\s+(?:закупаем|покупаем|используем|эксплуатируем)|'
                              r'предложения.{0,60}не\s+принимаем', sentence, re.I)
                    and mentions_product(product, sentence)))


def semantic_review_passages(product, sources, activities):
    """Rank verbatim passages across all saved company sources."""
    product = normalize_product(product)
    term = product_phrase(product)
    own_statement = re.compile(
        rf'\b(?:мы|наш\w*|собственн\w*|{COMMERCE_VERB}|производ(?:им|ит)|печата(?:ем|ет)|'
        r'изготавлива(?:ем|ет)|эксплуатиру(?:ем|ет)|оказыва(?:ем|ет)|выпуска(?:ем|ет)|'
        r'закупает|покупает|использует|прода[её]т|поставля[её]т)\b', re.I)
    candidates = []
    for index, source in enumerate(sources):
        source_id, text = source['id'], source['text']
        for fact in activities:
            quote = fact.get('quote')
            if (fact.get('source_id') != source_id or not isinstance(quote, str)
                    or not quote.strip() or len(quote) > 350):
                continue
            start = text.find(quote)
            if start >= 0:
                candidates.append((1, index, start, start + len(quote), quote))
        for _, start, end in _page_clauses([source]):
            sentence = text[start:end]
            match = term.search(sentence.replace('ё', 'е').replace('Ё', 'Е'))
            own = own_statement.search(sentence)
            incompatible = _explicit_incompatibility(product, sentence)
            if not match and not own and start and not incompatible:
                continue
            anchor = match or own
            # Preserve the subject and the governing verb where both are close.
            offset = max(0, anchor.start() - 115) if anchor else 0
            passage = sentence[offset:offset + 340].strip()
            if not passage:
                continue
            owned = _own_activity(text, start + offset, start + offset + min(340, len(sentence) - offset))
            refusal = owned and (incompatible or (_denied_assortment(sentence) and mentions_product(product, sentence)))
            priority = 0 if refusal else 1 if owned and match else 2 if owned and own else 3 if match else 4
            candidates.append((priority, index, start + offset, min(end, start + offset + 340), passage))

    occurrences = {}
    ranked = []
    for priority, index, start, end, passage in sorted(candidates):
        group = (priority, index)
        place = occurrences.get(group, 0)
        occurrences[group] = place + 1
        ranked.append((priority, place, index, start, end, passage))
    seen, spans = set(), {}
    for _, _, index, start, end, passage in sorted(ranked):
        key = clean_text(passage)
        others = spans.setdefault(index, [])
        if key in seen or any(start < right and left < end for left, right in others):
            continue
        seen.add(key)
        others.append((start, end))
        yield {'id': sources[index]['id'], 'text': passage}


def semantic_evidence_allowed(product_name, pages, quote):
    """Check saved evidence for an AI decision without repeating its fit decision.

    The AI can establish relationships outside the activity vocabulary. Local
    checks only reject absent quotes, explicit refusals and third-party claims.
    """
    excerpt = clean_text(quote)
    if len(excerpt) < 12 or all(_denied_assortment(clause) or technical_sale_reference(clause)
                                for clause in CLAUSE_BOUNDARY.split(excerpt)):
        return False
    if evaluate_fit(product_name, pages, {}, '')['status'] == 'NOT_FIT':
        return False
    product = normalize_product(product_name)
    for page, start, end in _page_clauses(pages):
        text = page.get('text', '')
        sentence = text[start:end]
        if (_denied_assortment(sentence) and mentions_product(product, sentence)
                and _own_activity(text, start, end)):
            return False
    if re.fullmatch(r'(?:добро пожаловать|здравствуйте|рады вас видеть|свяжитесь с нами|'
                    r'главная|контакты)(?:\s+на\s+(?:наш\s+)?сайт\w*)?[.! ]*', excerpt):
        return False
    for page in pages:
        text = '\n'.join(clean_text(line) for line in page.get('text', '').splitlines())
        pattern = r'\s+'.join(re.escape(word) for word in excerpt.split())
        for match in re.finditer(pattern, text):
            if _own_activity(text, match.start(), match.end()):
                return True
    return False
