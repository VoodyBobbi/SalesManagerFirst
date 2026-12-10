"""Deterministic product vocabulary, query seeds and conservative identities.

The vocabulary generates queries; entries are never treated as market results.
"""
import re
import unicodedata
from functools import lru_cache
from itertools import zip_longest

from .geography import COUNTRIES, COUNTRY_CODES, COUNTRY_QIDS, COUNTRY_PATTERNS

CONSUMER_ELECTRONICS = 'потребительская электроника и гаджеты'
IT_EQUIPMENT = 'серверное, сетевое и IT-оборудование'

# Broad ordinary civilian categories, including B2B goods and consumables.
CATEGORIES = {
    CONSUMER_ELECTRONICS: ['смартфон', 'ноутбук', 'планшет', 'монитор', 'принтер', 'компьютер', 'телевизор', 'наушники', 'умные часы'],
    IT_EQUIPMENT: ['сервер', 'система хранения данных', 'сетевой коммутатор', 'контроллер'],
    'бытовая техника': ['холодильник', 'стиральная машина', 'пылесос', 'кофемашина', 'кондиционер'],
    'электрика и освещение': ['светильник', 'кабель', 'розетка', 'выключатель', 'электросчетчик', 'прибор учета'],
    'строительные материалы': ['цемент', 'кирпич', 'гипсокартон', 'утеплитель', 'сухая смесь', 'битум'],
    'отделка и ремонт': ['краска', 'обои', 'плитка', 'ламинат', 'крепеж'],
    'сантехника': ['труба', 'смеситель', 'насос', 'радиатор'],
    'инструменты': ['шуруповерт', 'дрель', 'сварочный аппарат', 'измерительный прибор'],
    'металлоизделия': ['металлопрокат', 'подшипник', 'болт', 'пружина'],
    'промышленное оборудование': ['компрессор', 'электродвигатель', 'станок', 'конвейер'],
    'автотовары': ['шина', 'автозапчасть', 'автофильтр', 'автомасло', 'автомобиль с пробегом'],
    'транспорт и склад': ['велосипед', 'самокат', 'тележка', 'паллет', 'стеллаж'],
    'мебель': ['офисное кресло', 'стол', 'стул', 'диван', 'шкаф', 'матрас'],
    'дом и кухня': ['посуда', 'кухонная утварь', 'постельное белье', 'полотенце'],
    'одежда и текстиль': ['одежда', 'обувь', 'ткань', 'пряжа', 'спецодежда'],
    'детские товары': ['игрушка', 'коляска', 'детская мебель', 'школьный рюкзак'],
    'спорт и отдых': ['спортивный инвентарь', 'тренажер', 'палатка', 'туристическое снаряжение', 'товары для сноубординга'],
    'канцелярия и офис': ['офисная бумага', 'канцелярские товары', 'картридж'],
    'упаковка': ['картонная коробка', 'упаковочная пленка', 'бумажный пакет', 'одноразовая посуда', 'стеклянная банка', 'полипропилен'],
    'клининг и гигиена': ['моющее средство', 'мыло', 'туалетная бумага', 'бумажное полотенце'],
    'косметика и уход': ['шампунь', 'крем', 'зубная паста', 'косметика', 'парфюмерия', 'средства для макияжа', 'средства для ухода за кожей', 'косметические наборы'],
    'украшения': ['ювелирные украшения', 'наручные часы'],
    'продукты питания': ['готовая еда', 'кофе', 'чай', 'крупа', 'мука', 'сахар', 'растительное масло', 'консервы', 'молоко', 'сыр', 'рыба', 'мясо', 'овощи', 'фрукты'],
    'сельское хозяйство': ['семена', 'садовый инструмент', 'теплица', 'система полива'],
    'зоотовары': ['корм для животных', 'наполнитель для животных', 'зоотовары'],
    'торговое оборудование': ['кассовый аппарат', 'витрина', 'холодильная витрина'],
    'общественное питание': ['кухонное оборудование', 'профессиональная посуда'],
    'полиграфия и творчество': ['книга', 'картон', 'краски для рисования', 'бумага для печати', 'виниловая пластинка'],
    'энергосбережение': ['солнечная панель', 'теплоизоляция', 'термостат'],
}
PRODUCTS = tuple(dict.fromkeys(p for group in CATEGORIES.values() for p in group))
ALIASES = {
    'растительное масло': [r'хлопков\w*\s+масл\w*'],
    'готовая еда': [r'готов\w*\s+(?:ед[аыуе]|блюд\w*)'],
    'виниловая пластинка': [r'винилов\w*\s+пластин\w*'],
    'офисное кресло': [r'офисн\w*\s+(?:кресл|кресел|стул|стуль)\w*', r'компьютерн\w*\s+(?:кресл|кресел)\w*'],
    'автофильтр': [r'автомобильн\w*\s+фильтр\w*', r'автофильтр\w*'],
    'бумажное полотенце': [r'бумажн\w*\s+полотен\w*'],
    'картонная коробка': [r'(?:упаковочн|картонн)\w*\s+короб\w*'],
    'смартфон': [r'смартфон\w*', r'smartphones?', r'iphone\s*\d*\w*', r'айфон\w*',
                 r'samsung\s+galaxy(?!\s+(?:tab|watch|buds|book|ring)\b)\w*',
                 r'redmi\s+(?:note(?:\s*\d+[a-z]?)?|[ak]?\d+[a-z]?)',
                 r'poco(?:phone)?\s+[cfmx]\d+[a-z]?', r'мобильн\w*\s+телефон\w*'],
    'ноутбук': [r'ноутбук\w*', r'лаптоп(?:а|у|ом|е|ы|ов|ам|ами|ах)?', r'laptops?',
                r'macbook\w*', r'макбук\w*', r'redmi\s*book'],
    'планшет': [r'планшет\w*', r'ipad\w*', r'айпад\w*', r'(?:samsung\s+)?galaxy\s+tab\w*',
                r'(?:redmi|xiaomi|poco)\s+pad', r'\b[a-z][a-z0-9-]{1,24}\s+(?:pad|tab)\s+(?:pro\b|[a-z]?\d{1,3}(?!\w|[%.,]\d?))'],
    'наушники': [r'наушник\w*', r'(?:samsung\s+)?galaxy\s+buds\w*', r'airpods\w*', r'redmi\s+buds',
                 r'\b[a-z][a-z0-9-]{1,24}\s+buds\s+(?:air\b|pro\b|[a-z]?\d{1,3}(?!\w|[%.,]\d?))'],
    'пылесос': [r'(?:робот[ -])?пылесос\w*'],
    'шина': [r'(?:авто)?шин[аы]\w*', r'автомобильн\w*\s+шин\w*'],
    'моющее средство': [r'моющ\w*\s+средств\w*', r'бытов\w*\s+хими\w*'],
    'кофе': [r'кофе'],
    'корм для животных': [r'корм(?:а|ов|у|ом|е|ы|ами|ах)?\s+для\s+животн\w*'],
    'канцелярские товары': [r'канцелярск\w*\s+товар\w*', r'канцтовар\w*'],
    'спецодежда': [r'спецодежд\w*', r'рабоч\w*\s+одежд\w*'],
    'прибор учета': [r'прибор\w*\s+уч[её]т\w*'],
    'электросчетчик': [r'(?:электро|электрическ\w*\s+)сч[её]тчик\w*'],
    'ювелирные украшения': [r'ювелирн\w*\s+(?:украшен|издел)\w*', r'украшени[яйею]\w*'],
    'умные часы': [r'смарт[ -]?час(?:ы|ов|ам|ами|ах)', r'smart[ -]?watch(?:es)?',
                  r'(?:samsung\s+)?galaxy\s+watch\w*',
                  r'apple\s+watch\w*', r'redmi\s+watch',
                  r'\b[a-z][a-z0-9-]{1,24}\s+watch\s+(?:gt\s*)?\d{1,2}(?!\w|[%.,]\d?)'],
    'обувь': [r'обув[ьи]\w*'],
    'средства для макияжа': [r'средств\w*\s+для\s+макияж\w*'],
    'средства для ухода за кожей': [r'(?:товар|средств)\w*\s+для\s+уход\w*\s+за\s+кож\w*'],
    'автомобиль с пробегом': [r'(?:автомобил|машин)\w*\s+с\s+пробег\w*'],
    'телевизор': [r'телевизор\w*', r'тв[- ](?:панел\w*|приемник\w*)',
                  r'(?:lcd|led|oled|qled|smart)[ -]тв'],
    'система хранения данных': [r'систем\w*\s+хранени\w*\s+данн\w*', r'схд'],
    'сетевой коммутатор': [r'(?:сетев\w*\s+)?коммутатор\w*'],
    'сервер': [r'(?:poweredge|proliant|thinksystem)\s+[a-z]{1,3}\d{2,4}\w*'],
}
UNSAFE = re.compile(r'\b(?:алкогол\w*|табак\w*|сигарет\w*|вейп\w*|оруж\w*|боеприпас\w*|наркот\w*|взрывчат\w*|пестицид\w*|лекарств\w*)\b', re.I)

_WORD = re.compile(r'[а-я]+(?:-[а-я]+)*')
_PURPOSE = {'для': 'gent', 'к': 'datv', 'ко': 'datv', 'с': 'ablt', 'со': 'ablt'}
_GENERAL_MODIFIER = {'новый', 'популярный', 'востребованный', 'дорогой', 'дешевый',
                     'лучший', 'разный', 'отечественный', 'импортный', 'российский', 'китайский'}
_MARKET_MODIFIER = {'мужской', 'женский', 'детский'}
_GOODS_HEAD = re.compile(
    r'(?:\w*(?:итель|атель|матор|изатор|ометр|тчик|тер|прессор)|'
    r'чехол|насадка|крышка|фильтр|комплект|модуль|аксессуар|робот|станция|установка|машина|устройство|'
    r'система|оборудование|аппарат|прибор|камера|фен|маска|сумка|щетка|зажим|крепление|'
    r'микросхема|материал|концентрат|реагент|пластина|смазка|пленка)$')
_NON_GOODS = {'товар', 'изделие', 'продукция', 'решение', 'интерес', 'рынок', 'услуга', 'аренда', 'прокат', 'лизинг',
              'акция', 'облигация', 'кредит', 'цена', 'день', 'год', 'месяц', 'перевод',
              'работа', 'проект', 'квартира', 'реклама', 'внимание', 'период', 'поставка',
              'компания', 'продавец', 'покупатель', 'магазин', 'организация',
              'литр', 'метр', 'километр', 'килограмм', 'единица',
              'технология', 'бренд', 'производитель', 'эффективность', 'мощность', 'скорость', 'производительность',
              'каталог', 'банк', 'сбербанк'}
_UNNAMED_MODEL = re.compile(
    r'(?:(?:эт|так|данн|указанн)(?:а|ая|ой|у|ую|и|ие|ые|их|ых|им|ым|ими|ыми)\s+)?'
    r'модел(?:ь|и|ью|ей|ям|ями|ях)')
_PRODUCT_LEAD = re.compile(
    r'\b(?:(?:спрос|интерес)[а-я]*\s+на\s+|(?:продаж|закупк|поставк|заказ)[а-я]*\s+|'
    r'(?:закупил|закуплен|приобрел|приобретен|купил|продал|продан|'
    r'реализован|закупаем|покупаем|продаем|поставляем|используем|эксплуатируем)[а-я]*\s+|'
    r'(?:тендер|аукцион)[а-я]*\s+на\s+|(?:выпустил|представил|выпускает)[а-я]*\s+)',
    re.I)
_PRODUCT_END = re.compile(
    r'[,.;:!?…«»]|\s+(?:в|во|на|по|из|за)\s+|'
    r'\s+(?:у\s+(?:поставщик|производител)\w*|производства\s+(?:гк|госконцерн\w*|компани\w*))\b|'
    r'\s+(?:вырос|увелич|раст|состав|сниз|сократ|упал|подня|достиг|подорож|'
    r'пользу|стал|сдел|оказ|превыс|появ|начал|отмет|продаж|закупк|состав)[а-я]*\b')

# These rules apply to market categories. Explicit branches and names entered
# when searching for buyers keep their existing identity.
MARKET_ALIASES = {
    'информационное и коммуникационное оборудование': r'информационн\w*\s+и\s+коммуникационн\w*\s+оборудовани\w*',
    'игрушки, товары для хобби и спорта': r'игрушк\w*,\s+товар\w*\s+для\s+хобби\s+и\s+спорта',
    'товары культурного назначения': r'товар\w*\s+культурн\w*\s+назначени\w*',
    'садовые товары, питомцы и товары для питомцев': r'садов\w*\s+товар\w*,\s+питомц\w*\s+и\s+товар\w*\s+для\s+питомцев',
    'книги, периодика и канцтовары': r'книг\w*,\s+периодик\w*\s+и\s+канцтовар\w*',
    'электромобиль': r'(?:(?:легков\w*\s+)?электромобил\w*|электрокар\w*|electric cars?)',
    'грузовик': r'(?:(?:тяжел\w*\s+)?грузов\w*\s+автомобил\w*|грузовик\w*|heavy trucks?)',
    'автомобиль': (r'(?:легков\w*\s+)?автомобил\w*|'
                   r'(?:легков\w*|немецк\w*|(?:южно)?корейск\w*|японск\w*|китайск\w*|премиальн\w*)\s+машин\w*'),
    'мотоцикл': r'мотоцикл\w*|motorcycles?',
    'игровая приставка': r'игров\w*\s+(?:приставк|консол)\w*|game consoles?|playstation|xbox|nintendo switch',
    'электрическая лампа': r'(?:электрическ\w*|светодиодн\w*)\s+ламп\w*',
    'аэрогриль': r'аэрогрил\w*|air fryers?',
    'кофемашина': r'кофемашин\w*|кофеварк\w*|coffee makers?',
    'видеокарта': r'видеокарт\w*|graphics cards?',
    'растительное масло': r'масл\w*\s+хлопков\w*',
    'битум': r'(?:(?:нефтян|дорожн|вязк)\w*\s+){0,3}битум\w*',
    'хлопковый линт': r'хлопков\w*\s+линт\w*|линт\w*\s+хлопков\w*',
    'хлопок-волокно': r'хлоп(?:ок|ка|ком|ке)[-–]волокн\w*',
    'хлопчатобумажная пряжа': r'хлопчатобумажн\w*\s+пряж\w*|пряж\w*\s+хлопчатобумажн\w*',
    'хлопчатобумажная ткань': r'хлопчатобумажн\w*\s+ткан\w*|ткан\w*\s+хлопчатобумажн\w*',
    'стеклянная тара': r'стеклотар\w*|стеклянн\w*\s+тар\w*',
    'листовое стекло': r'(?:листов|флоатн)\w*\s+стекл\w*|стекл\w*\s+листов\w*',
    'пластиковый поддон': r'пластиков\w*\s+поддон\w*',
    'полипропиленовый мешок': r'полипропиленов\w*\s+(?:мешок|мешк)\w*',
    'ковровые изделия': r'ков(?:ер|р)\w*\s+ручн\w*\s+работ\w*',
    'минеральная вода': r'минеральн\w*\s+вод\w*',
    'безалкогольный напиток': r'безалкогольн\w*\s+напит\w*',
    'холодильник': r'refrigerators?',
    'стиральная машина': r'washing machines?',
    'постельное белье': r'постельн\w*\s+бель[еёяю]\w*',
    'свитшот': r'свитшот\w*',
    'полупанама': r'полупанам\w*',
    'носок': r'нос(?:ок|ки|ков|кам|ками|ках)',
    'платье': r'плать(?:е|я|ю|ем|ев|ям|ями|ях)',
    'фильтр-пресс': r'фильтр(?:ы|ов|ами)?[-–]пресс\w*',
    'крем-десерт': r'крем[-–]десерт\w*',
    'столовый нож': r'столов\w*\s+нож\w*',
    'декантер': r'декантер\w*',
}
_MARKET_GROUP_PATTERNS = {
    name: re.compile(r'(?<!\w)(?:' + expressions + r')(?!\w)', re.I)
    for name, expressions in MARKET_ALIASES.items()
}
_GENERAL_GOODS_HEADS = {'оборудование', 'техника', 'устройство', 'система', 'машина',
                       'прибор', 'аппарат', 'материал', 'комплект', 'аксессуар', 'тип', 'вид', 'консоль'}
_MEASUREMENT_HEAD = re.compile(
    r'(?:сотня|тыс|тысяча|млн|миллион|млрд|миллиард|штука|единица|тонна|процент|рубль|доллар|евро|'
    r'количество|объем|изменение|рост|снижение|спад|спрос|продажа|закупка|покупка|заказ|импорт|экспорт|'
    r'цвет|размер|стоимость|оборот|доля|сегмент|вариант|сертификат|абонемент|купон|скидка|код|аккаунт)')
_PAYMENT_INSTRUMENT = re.compile(r'\b(?:подарочн|дисконтн|бонусн|банковск|кредитн|платежн)\w*\s+карт\w*')
_MODEL_VARIANT_HEADS = {'смартфон', 'планшет', 'ноутбук', 'телевизор', 'монитор', 'принтер', 'наушник'}
_ELECTRONICS_MODEL_NAME = re.compile(
    r'\b(?:iphone|айфон\w*|ipad|айпад\w*|airpods\w*|macbook\w*|макбук\w*|redmi\s*book|'
    r'(?:samsung\s+)?galaxy|(?:xiaomi\s+)?(?:redmi|pocophone|poco)|'
    r'[a-z][a-z0-9-]*\s+(?:watch|buds|pad|tab))\b')

# Explicit inflections for short stems and words with irregular stem changes.
SHORT_PRODUCT_FORMS = {
    'стол': r'стол(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'стул': r'(?:стул(?:а|у|ом|е)?|стуль(?:я|ев|ям|ями|ях))',
    'шкаф': r'шкаф(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'чай': r'ча(?:й|я|ю|ем|е|и|ев|ям|ями|ях)',
    'сыр': r'сыр(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'мыло': r'мыл(?:о|а|у|ом|е)',
    'крем': r'крем(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'мясо': r'мяс(?:о|а|у|ом|е)',
    'рыба': r'рыб(?:а|ы|е|у|ой|ою|ам|ами|ах)?',
    'крупа': r'круп(?:а|ы|е|у|ой|ою|ам|ами|ах)?',
    'мука': r'(?:мук(?:а|и|е|у|ой|ою)|flour)',
    'сахар': r'(?:сахар(?:а|у|ом|е)?|sugar)',
    'овощи': r'овощ(?:и|ей|ам|ами|ах)',
    'книга': r'книг(?:а|и|е|у|ой|ою|ам|ами|ах)?',
    'ткань': r'ткан(?:ь|и|ью|ей|ям|ями|ях)',
    'обои': r'обо(?:и|ев|ям|ями|ях)',
    'труба': r'труб(?:а|ы|е|у|ой|ою|ам|ами|ах)?',
    'дрель': r'дрел(?:ь|и|ью|ей|ям|ями|ях)',
    'насос': r'насос(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'диван': r'диван(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'болт': r'болт(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'шина': r'шин(?:а|ы|е|у|ой|ою|ам|ами|ах)?',
    'пакет': r'пакет(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'масло': r'(?:масл(?:о|а|у|ом|е|ам|ами|ах)|масел)',
    'белье': r'бель(?:е|я|ю|ем)',
    'полотенце': r'(?:полотенец|полотенц(?:е|а|у|ем|ам|ами|ах))',
    'корм': r'корм(?:а|у|ом|е|ы|ов|ам|ами|ах)?',
    'смесь': r'смес(?:ь|и|ью|ей|ям|ями|ях)',
    'часы': r'час(?:ы|ов|ам|ами|ах)',
    'умные': r'умн(?:ые|ых|ым|ыми)',
    'офисная': r'офисн(?:ая|ой|ою|ую|ые|ых|ым|ыми)',
    'бумага': r'бумаг(?:а|и|е|у|ой|ою|ам|ами|ах)?',
    'машина': r'(?:машин|машин(?:а|ы|е|у|ой|ою|ам|ами|ах))',
    'сухая': r'сух(?:ая|ой|ую|ие|их|им|ими|ое|ого|ому|ом)',
    'зубная': r'зубн(?:ая|ой|ою|ую|ые|ых|ым|ыми)',
    'паста': r'паст(?:а|ы|е|у|ой|ою|ам|ами|ах)?',
    'станок': r'(?:станок|станк(?:а|у|ом|е|и|ов|ам|ами|ах))',
    'игрушка': r'(?:игрушек|игрушк(?:а|и|е|у|ой|ою|ам|ами|ах))',
    'коляска': r'(?:колясок|коляск(?:а|и|е|у|ой|ою|ам|ами|ах))',
    'палатка': r'(?:палаток|палатк(?:а|и|е|у|ой|ою|ам|ами|ах))',
    'розетка': r'(?:розеток|розетк(?:а|и|е|у|ой|ою|ам|ами|ах))',
    'тележка': r'(?:тележек|тележк(?:а|и|е|у|ой|ою|ам|ами|ах))',
    'упаковочная': r'упаковочн(?:ая|ой|ою|ую|ые|ых|ым|ыми)',
    'пленка': r'(?:пл[её]нок|пл[её]нк(?:а|и|е|у|ой|ою|ам|ами|ах))',
    'краски': r'(?:красок|краск(?:а|и|е|у|ой|ою|ам|ами|ах))',
    'семена': r'(?:семя|семян|семен(?:а|и|ем|ам|ами|ах))',
}

_WORD_APOSTROPHES = str.maketrans('ʻʼ‘’', "''''")


def clean_text(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value)).casefold().replace('ё', 'е').split())


def is_unnamed_model(name):
    return bool(_UNNAMED_MODEL.fullmatch(clean_text(name)))


def is_plausible_product_name(name):
    """Reject orphaned context fragments without modifying saved workspaces."""
    value = clean_text(name).strip(' .,;:!?')
    words = re.findall(r'[^\W\d_]+', value)
    if not words or words[0] in {'в', 'во', 'на', 'по', 'из', 'за', 'для', 'от', 'с', 'со', 'к', 'ко', 'о', 'об', 'при', 'у', 'до', 'без', 'под', 'над', 'перед', 'между'}:
        return False
    if len(words) == 1 and words[0] in {'россия', 'россии', 'казахстан', 'казахстана', 'беларусь', 'беларуси', 'данные', 'данным', 'компания', 'компании'}:
        return False
    return True


@lru_cache(maxsize=1)
def _morphology():
    from pymorphy3 import MorphAnalyzer
    from pymorphy3_dicts_ru import get_path
    return MorphAnalyzer(path=get_path(), lang='ru')


@lru_cache(maxsize=4096)
def _word_forms(word):
    return tuple(form for form in _morphology().parse(word) if form.is_known)


def _form(word, part, case=None):
    return next((p for p in _word_forms(word) if p.tag.POS == part
                 and (case is None or p.tag.case == case)), None)


@lru_cache(maxsize=1024)
def _product_noun_phrase(text, *, require_goods=False, contextual=False):
    """Read a bounded nominal group with a material, species or purpose qualifier."""
    words = text.split()
    if not 1 <= len(words) <= 8 or not is_plausible_product_name(text):
        return ''
    modifiers = []
    for index, word in enumerate(words):
        if index >= 4 or not _WORD.fullmatch(word):
            return ''
        adjective = _form(word, 'ADJF')
        noun = _form(word, 'NOUN')
        agreeing_head = False
        if adjective and noun and adjective.score == noun.score and index + 1 < len(words):
            following = _form(words[index + 1], 'NOUN', adjective.tag.case)
            agreeing_head = bool(following and following.tag.number == adjective.tag.number
                                 and (adjective.tag.number == 'plur' or following.tag.gender == adjective.tag.gender))
        if adjective and (not noun or adjective.score > noun.score or agreeing_head):
            if (adjective.normal_form not in _GENERAL_MODIFIER
                    and (not require_goods or adjective.normal_form not in _MARKET_MODIFIER)):
                modifiers.append(adjective)
            continue
        if (not noun or (noun.tag.animacy == 'anim' and noun.normal_form != 'робот')
                or noun.normal_form in _NON_GOODS or {'Name', 'Surn', 'Patr', 'Geox', 'Orgn'}.intersection(noun.tag.grammemes)):
            return ''
        head = noun
        break
    else:
        return ''
    tail = words[index + 1:]
    if require_goods and not contextual and head.normal_form not in PRODUCTS and not _GOODS_HEAD.fullmatch(head.normal_form):
        return ''
    if tail:
        case = _PURPOSE.get(tail[0], 'gent')
        descriptors = tail[1:] if tail[0] in _PURPOSE else tail
        if require_goods and tail[0] == 'для' and descriptors:
            audience = _form(descriptors[-1], 'NOUN', 'gent')
            if audience and audience.normal_form in {'сотрудник', 'работник', 'клиент', 'покупатель', 'нужда'}:
                return ''
        # A named device can qualify an accessory without becoming its head.
        model = (tail[0] in _PURPOSE and descriptors and re.search(r'[a-z]', ' '.join(descriptors))
                 and all(re.fullmatch(r'[a-z0-9-]+', word) for word in descriptors))
        grammatical = (descriptors and not {'и', 'или', 'либо'}.intersection(descriptors)
                       and all(_WORD.fullmatch(word) for word in descriptors)
                       and _form(descriptors[-1], 'NOUN', case)
                       and all(_form(word, 'NOUN', case) or _form(word, 'ADJF', case) for word in descriptors))
        if not (model or grammatical):
            return ''
    if not modifiers and not tail and not require_goods and not contextual:
        return ''
    agreement = {head.tag.gender, 'sing', 'nomn'} if head.tag.gender else {'plur', 'nomn'}
    adjectives = [clean_text((adj.inflect(agreement) or adj).word) for adj in modifiers]
    return ' '.join([*adjectives, clean_text(head.normal_form), *tail])


@lru_cache(maxsize=2048)
def _exact_kind(text):
    if text in PRODUCTS:
        return text
    for kind, patterns in ALIASES.items():
        if any(re.fullmatch(pattern, text) for pattern in patterns):
            return kind
    return next((kind for kind in PRODUCTS if product_phrase(kind).fullmatch(text)), '')


@lru_cache(maxsize=2048)
def _broad_kind(text):
    """Previous canonical keys remain discoverable for existing workspaces."""
    # Explicit product names take precedence over a neighbouring model brand.
    for canonical, expressions in ALIASES.items():
        for expression in expressions:
            match = re.search(r'(?<!\w)' + expression + r'(?!\w)', text)
            if match and not _ELECTRONICS_MODEL_NAME.search(match[0]):
                return canonical
    for product in sorted(PRODUCTS, key=len, reverse=True):
        if matches_product(product, text):
            return product
    for canonical, expressions in ALIASES.items():
        if any(re.search(r'(?<!\w)' + p + r'(?!\w)', text) for p in expressions):
            return canonical
    return ''


def validate_product_name(name):
    """Clean a name and enforce the input limits shared by normalization and ranking."""
    text = clean_text(name).strip(' .,;:!?')
    if not text or len(text) > 160:
        raise ValueError('Введите название товара до 160 символов.')
    if UNSAFE.search(text):
        raise ValueError('Эта категория не поддерживается: выберите обычный гражданский товар.')
    return text


def normalize_product(name):
    text = validate_product_name(name)
    if exact := _exact_kind(text):
        return exact
    precise = _product_noun_phrase(text) if ' ' in text else ''
    return precise or _broad_kind(text) or text


def legacy_product_key(name):
    text = clean_text(name).strip(' .,;:!?')
    return _broad_kind(text) or text

def branch_identity(name):
    """Keep explicit electronics models in their own workspaces."""
    kind = normalize_product(name)
    text = clean_text(name).strip(' .,;:!?')
    if electronics_group(kind):
        model_number = re.search(r'\b[a-z]*\d+[a-z0-9-]*\b', text)
        vendor_name = re.search(r'\b(?:samsung|xiaomi)\b', text)
        if _ELECTRONICS_MODEL_NAME.search(text) or model_number or vendor_name:
            return 'branch:' + text
    return kind


def electronics_group(kind):
    return next((group for group in (CONSUMER_ELECTRONICS, IT_EQUIPMENT)
                 if kind in CATEGORIES[group]), '')

@lru_cache(maxsize=4096)
def product_phrase(product):
    tokens = ''.join(char if char.isalnum() or char in "-'" or unicodedata.category(char).startswith('M')
                     else ' ' for char in product.translate(_WORD_APOSTROPHES))
    words = [word.strip("-'") for word in tokens.split() if word.strip("-'")]
    if not words:
        return re.compile(r'(?!)')
    # Strip only a possible inflection, never a final consonant:
    # картон -> картона, but never карточка / картофель.
    def expression(word):
        if word in SHORT_PRODUCT_FORMS:
            return SHORT_PRODUCT_FORMS[word]
        if len(word) < 6:
            return re.escape(word)
        stem = word[:-1] if word[-1] in 'аоеыуяиьй' else word
        return re.escape(stem) + r'[а-яa-z]*'
    def inflections(word, case):
        forms = _word_forms(word) if _WORD.fullmatch(word) else ()
        parsed = next((p for p in forms if p.tag.POS in ('NOUN', 'ADJF') and
                       (case is None or p.tag.case == case)), None)
        if not parsed:
            return re.escape(word).replace("'", "['’ʻʼ‘]")
        options = {clean_text(p.word) for p in parsed.lexeme if case is None or p.tag.case == case}
        return '(?:' + '|'.join(map(re.escape, sorted(options | {word}, key=lambda item: (-len(item), item)))) + ')'
    if product in PRODUCTS:
        phrase = r'\s+'.join(expression(word) for word in words)
    else:
        parts, case = [], None
        for word in words:
            if word in _PURPOSE:
                case = _PURPOSE[word]
                parts.append(re.escape(word))
            else:
                parts.append(inflections(word, case))
        phrase = r'\s+'.join(parts)
    if re.fullmatch(r'[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\s-]+', product):
        return re.compile(phrase, re.I)
    return re.compile(r'(?<!\w)' + phrase + r'(?!\w)', re.I)


def matches_product(product, text):
    return bool(product_phrase(clean_text(product)).search(clean_text(text).translate(_WORD_APOSTROPHES)))

def _discovered_products(value, *, demand_only=False):
    for match in _PRODUCT_LEAD.finditer(value[:100000]):
        if demand_only and re.search(r'представ|выпуст|выпуска', match[0]):
            continue
        fragment = value[match.end():match.end() + 160].lstrip(' «"')
        fragment = re.sub(r'^\d+(?:\s+\d{3})*(?:[.,]\d+)?\s+'
                          r'(?:(?:тыс\.?|млн\.?|млрд\.?|тысяч\w*|миллион\w*|миллиард\w*)\s+)?'
                          r'(?:(?:штук\w*|шт\.?|единиц\w*|кг|тонн\w*|килограмм\w*)\s+)?', '', fragment)
        end = _PRODUCT_END.search(fragment)
        name = fragment[:end.start() if end else None].strip(' -—–"')
        if end and end[0] == ',' and any(' ' + word + ' ' in name for word in _PURPOSE):
            following = _WORD.search(fragment, end.end())
            if following and following.start() - end.end() <= 2 and _form(following[0], 'NOUN', 'gent'):
                continue  # A shared qualifier cannot name only the first item of a list.
        if name and not UNSAFE.search(name):
            yield name


@lru_cache(maxsize=len(PRODUCTS))
def _alias_patterns(kind):
    aliases = tuple(re.compile(r'(?<!\w)' + pattern + r'(?!\w)', re.I) for pattern in ALIASES.get(kind, ()))
    return (product_phrase(kind), *aliases)


@lru_cache(maxsize=128)
def _catalog_candidates(value):
    found = {kind for kind in PRODUCTS if any(pattern.search(value) for pattern in _alias_patterns(kind))}
    if 'бумажное полотенце' in found:
        remainder = re.sub(ALIASES['бумажное полотенце'][0], '', value)
        if not matches_product('полотенце', remainder):
            found.discard('полотенце')
    if found.intersection({'средства для макияжа', 'средства для ухода за кожей', 'косметические наборы'}):
        found.discard('косметика')
    return frozenset(found)


def _specific_mentions(value):
    if len(value) <= 160 and ' ' in value and (phrase := _product_noun_phrase(value, require_goods=True)):
        yield value, phrase
    contextual = set(_discovered_products(value, demand_only=True))
    for phrase in _discovered_products(value):
        if canonical := _product_noun_phrase(phrase, require_goods=True, contextual=phrase in contextual):
            yield phrase, canonical


_ENGLISH_GOODS_HEADS = frozenset('''
    actuator adhesive appliance bearing belt bolt cable capacitor cartridge cement coating compressor
    connector container converter cooler detergent display drill electrode engine fastener fiber fibre
    filter gasket generator gearbox glass heater hose ink insulation inverter laminate lubricant
    membrane meter mixer module motor nozzle panel pipe plate polymer powder pump relay resin rope
    sanitaryware seal sealant sensor sheet solvent spring steel switch textile tile transformer
    transistor tube turbine valve wire yarn
'''.split())
_ENGLISH_PRODUCT_MODIFIERS = re.compile(r'[a-z]+(?:-[a-z]+)*(?: [a-z]+(?:-[a-z]+)*){0,5}')
_ENGLISH_NON_GOODS = frozenset('''
    all and another any both each other some the these this those either neither various different
    although because but nor or when where which who whose owned from made sold supplied
    fall forecast free future had have has hypothetical if increased lease leasing lower may more
    next no not only per plan projected rental rented reported rising sales than versus whether
    assembled company export exported foreign international manufacturer production retailer seller
    ammunition explosive explosives firearm firearms narcotics tobacco weapons
'''.split())


@lru_cache(maxsize=2048)
def _english_product_kind(name):
    """Keep a named physical product's qualifiers and normalize its countable head."""
    if not _ENGLISH_PRODUCT_MODIFIERS.fullmatch(name):
        return ''
    *modifiers, last = name.split()
    if _ENGLISH_NON_GOODS.intersection(re.split(r'[ -]', name)):
        return ''
    head = next((form for form in (last, last.removesuffix('s'), last.removesuffix('es'))
                 if form in _ENGLISH_GOODS_HEADS), '')
    return ' '.join((*modifiers, head)) if head else ''


@lru_cache(maxsize=4096)
def market_product_kind(name):
    """Require an identifiable type of good, while allowing new nominal groups."""
    value = clean_text(name).strip(' .,;:!?')
    if not is_plausible_product_name(value) or is_unnamed_model(value) or UNSAFE.search(value) or _PAYMENT_INSTRUMENT.search(value):
        return ''
    if exact := _exact_kind(value):
        return exact
    if exact := next((name for name, pattern in _MARKET_GROUP_PATTERNS.items() if pattern.fullmatch(value)), ''):
        return exact
    if exact := _english_product_kind(value):
        return exact
    # Match the head of a real type, including modifiers for brand or origin.
    # A qualifier for another good must never become that good's category.
    phrase = _product_noun_phrase(value, require_goods=True, contextual=True)
    if value in MARKET_ALIASES:
        return value
    if not phrase:
        return ''
    words = phrase.split()
    head = next((noun.normal_form for word in words if (noun := _form(word, 'NOUN', 'nomn'))), '')
    if len(head) < 3 or _MEASUREMENT_HEAD.fullmatch(head):
        return ''
    if head in _GENERAL_GOODS_HEADS and (len(words) == 1 or head in {'тип', 'вид', 'оборудование', 'техника'}):
        return ''
    if head in _MODEL_VARIANT_HEADS and ' для ' not in phrase:
        return 'наушники' if head == 'наушник' else head
    if ' для ' not in phrase and ' к ' not in phrase:
        for name, pattern in _MARKET_GROUP_PATTERNS.items():
            if pattern.search(phrase):
                return name
    return phrase


@lru_cache(maxsize=256)
def _market_kind_mentions(text):
    return frozenset(name for name, pattern in _MARKET_GROUP_PATTERNS.items() if pattern.search(text))


def market_product_candidates(text, *, structured_names=(), on_invalid=None):
    value = clean_text(text)
    found = set(_market_kind_mentions(value))
    for name in product_candidates(value, structured_names=structured_names):
        if kind := market_product_kind(name):
            found.add(kind)
        elif on_invalid:
            on_invalid()
    return sorted(found)


def unresolved_product_candidates(text):
    """Only explicit product leads that morphology cannot safely classify."""
    value = clean_text(text)
    output = []
    for name in dict.fromkeys(_discovered_products(value)):
        if (not is_plausible_product_name(name) or len(name) > 100 or len(name.split()) > 8 or not re.fullmatch(r'[\w][\w +()/-]*', name)
                or is_unnamed_model(name) or _exact_kind(name)
                or _product_noun_phrase(name, require_goods=True, contextual=True)):
            continue
        words = re.findall(r'[а-яa-z]+', name)
        if not words or any(word in _NON_GOODS for word in words):
            continue
        if any(form.normal_form in _NON_GOODS or {'Name', 'Surn', 'Patr', 'Geox', 'Orgn'}.intersection(form.tag.grammemes)
               for word in words for form in _word_forms(word)[:1]):
            continue
        start = value.find(name)
        output.append({'name': name, 'context': value[max(0, start - 90):start + len(name) + 160]})
    return output


def product_candidates(text, *, structured_names=(), discover=True):
    """Recognize catalog types and discover plausible names before checking demand."""
    value = clean_text(text)
    found = set(_catalog_candidates(value))
    if not discover and not structured_names:
        return sorted(found)
    simple = value.strip(' .,;:!?')
    if len(simple) <= 160 and _exact_kind(simple):
        mentions = []
    else:
        mentions = list(dict.fromkeys((phrase, canonical) for phrase, canonical in _specific_mentions(simple)
                                     if not _exact_kind(phrase)))[:24] if discover else []
    if mentions:
        # An accessory only describes its own market. Separate direct mentions
        # of the device still have their own evidence.
        remainder = value
        for phrase, canonical in mentions:
            remainder = re.sub(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', ' ', remainder)
            found.add(canonical)
        found.intersection_update(_catalog_candidates(remainder) | {name for _, name in mentions})
    for raw_name in structured_names:
        if isinstance(raw_name, str) and re.fullmatch(r'[\w][\w +&.,()/-]{1,159}', raw_name.strip()):
            try:
                found.add(normalize_product(raw_name))
            except ValueError:
                continue
    return sorted(name for name in found if not is_unnamed_model(name) and is_plausible_product_name(name))


def mentions_product(product, text):
    """Match direct evidence without borrowing a more specific product's name."""
    value = clean_text(text)
    if product not in PRODUCTS:
        return matches_product(product, value)
    return product in product_candidates(value)

def company_identity(name):
    return re.sub(r'[^a-zа-я0-9]', '', clean_text(name))


def organization_key(name, domain='', parent=''):
    """Stable organization identity shared by headquarters and confirmed branches."""
    root = company_identity(parent or name)
    host = re.sub(r'[^a-z0-9.-]', '', clean_text(domain))
    return root or host


def company_identity_key(name, *, domain='', url='', address='', branch_name='', source_url='',
                         parent='', country='', legal_id=''):
    """Unique card key: structured id, or confirmed name/address/site/country combination.

    Legal id, when already known, only separates cards that share a site; it is
    never used alone to match companies across different official pages.
    """
    source = clean_text(source_url)
    if source.startswith('https://www.openstreetmap.org/') or source.startswith('https://www.wikidata.org/wiki/q'):
        return 'src:' + source
    org = organization_key(name, domain, parent)
    place = clean_text(address) or clean_text(branch_name)
    site = clean_text(url) or clean_text(domain)
    market = clean_text(country)
    entity = re.sub(r'\D', '', str(legal_id or ''))
    marker = '|'.join(part for part in (org, place, site, market, entity) if part)
    return ('id:' + marker) if marker else ''

OFFICE_FURNITURE = 'офисная мебель'
BAKING_INGREDIENTS = 'сырьё для выпечки'
HOT_BEVERAGES = 'горячие напитки'
PREPARED_FOOD = 'готовые блюда'
BEEKEEPING = 'пчеловодство'
APPAREL = 'торговля одеждой'
CONSTRUCTION = 'строительство и ремонт'

# Industry classifications shared by query planning, map tags and fit rules.
_BUYER_SECTOR_PHRASES = {
    OFFICE_FURNITURE: r'офисн\w* (?:мебел\w*|кресл\w*|стул\w*|стол\w*)|office (?:furniture|chairs?|desks?)',
    BAKING_INGREDIENTS: (r'(?:(?:пшеничн|ржан|хлебопекарн)\w* )?мук[аиуе]|сахар(?:а|у|ом|е)?|дрожж\w*|'
                         r'сырье для выпечки|(?:wheat |rye |baking )?flour|sugar|yeast'),
    HOT_BEVERAGES: r'горяч\w* напит\w*|кофе|чай|coffee|tea',
    PREPARED_FOOD: r'готов\w* (?:еда|блюд\w*)|(?:prepared|ready[- ]to[- ]eat) meals?',
    BEEKEEPING: r'мед|honey|honig|miel|продукци\w* пчеловодств\w*',
    'мебель': r'мебель|furniture|möbel|meubles|muebles',
    APPAREL: r'одежда|clothing|bekleidung|vêtements|ropa',
}
_BUYER_SECTOR_BY_CATEGORY = {
    **dict.fromkeys(('строительные материалы', 'отделка и ремонт', 'сантехника',
                     'инструменты', 'электрика и освещение'), CONSTRUCTION),
    'общественное питание': 'продукты питания',
    'металлоизделия': 'промышленное оборудование',
}
_CATEGORY_BY_PRODUCT = {product: category for category, products in CATEGORIES.items() for product in products}


def buyer_sector(kind):
    """Classify a normalized product by its commercial sector, where supported."""
    for sector, phrase in _BUYER_SECTOR_PHRASES.items():
        if re.fullmatch(phrase, kind):
            return sector
    category = _CATEGORY_BY_PRODUCT.get(kind, '')
    return _BUYER_SECTOR_BY_CATEGORY.get(category, category)


_FOOD_BUYERS = ('ресторан', 'кафе', 'гостиница', 'продуктовый магазин')
_SECTOR_BUYER_SEGMENTS = {
    OFFICE_FURNITURE: ('магазин офисной мебели', 'оптовый поставщик офисной мебели',
                       'компания оснащение офисов', 'поставщик оборудования рабочих мест'),
    IT_EQUIPMENT: ('поставщик IT-оборудования', 'системный интегратор', 'закупка IT-оборудования',
                   'дата-центр серверное оборудование'),
    CONSUMER_ELECTRONICS: ('магазин электроники', 'дистрибьютор электроники', 'оптовая закупка для розничной сети'),
    CONSTRUCTION: ('магазин стройматериалов', 'оптовый поставщик строительных материалов',
                   'строительная компания', 'подрядчик ремонт'),
    HOT_BEVERAGES: ('кафе кофейня', 'ресторан гостиница', 'дистрибьютор напитков',
                    'закупка снабжение офиса напитками'),
    BAKING_INGREDIENTS: _FOOD_BUYERS,
    PREPARED_FOOD: ('продуктовая торговая сеть закупки', 'дистрибьютор готовых блюд',
                    'магазин готовой еды', 'организация корпоративного питания', 'гостиница питание', 'кафе'),
    'продукты питания': _FOOD_BUYERS,
    'клининг и гигиена': ('поставщик профессиональной гигиены', 'клининговая компания',
                         'гостиница', 'управляющая компания'),
    'автотовары': ('магазин автозапчастей', 'оптовый дистрибьютор автозапчастей',
                  'автосервис', 'транспортная компания'),
    'сельское хозяйство': ('фермерское хозяйство', 'садовый центр', 'агропредприятие'),
    'упаковка': ('поставщик упаковочных материалов', 'оптовый дистрибьютор упаковки',
                 'производитель продукции', 'интернет магазин отправка заказов', 'складской комплекс'),
    'мебель': ('магазин мебели', 'оптовый поставщик мебели', 'компания оснащение помещений', 'гостиница'),
    'промышленное оборудование': ('дистрибьютор промышленного оборудования', 'производственное предприятие',
                                 'сервис промышленного оборудования'),
}

# Sales channels and OSM tags are classifications within consumer electronics.
_ELECTRONICS_CHANNELS = (
    (r'умные часы|smartwatches?|носим\w* электроник\w*', 'магазин носимой электроники спортивных гаджетов', ()),
    (r'наушники?|headphones?|аудиотехник\w*', 'магазин аудиотехники беспроводных аксессуаров', ()),
    (r'планшеты?|tablets?', 'магазин планшетов компьютерной техники', ('mobile_phone', 'computer')),
    (r'смартфоны?|smartphones?|мобильн\w* телефон\w*', 'магазин мобильной техники', ('mobile_phone',)),
    (r'ноутбук\w*|компьютер\w*|монитор\w*|принтер\w*|laptops?|computers?', '', ('computer',)),
)


def _electronics_channel(kind):
    return next(((segment, tags) for phrase, segment, tags in _ELECTRONICS_CHANNELS
                 if re.fullmatch(phrase, kind)), ('', ()))


def _catalog_buyer_segments(kind):
    sector = buyer_sector(kind)
    segments = _SECTOR_BUYER_SEGMENTS.get(sector, ())
    if sector == CONSUMER_ELECTRONICS and (specialist := _electronics_channel(kind)[0]):
        return (specialist, *segments[1:])
    return segments


_APPLICATIONS = (
    (r'солнечн\w*\s+(?:панел|электростанц)\w*|фотоэлектр\w*',
     ('оператор солнечной электростанции', 'обслуживание солнечных панелей', 'установщик солнечных электростанций')),
    (r'(?:протеч\w*|утеч\w*)\s+вод\w*|систем\w*\s+водоснабжен\w*',
     ('управляющая компания жилищный фонд', 'монтаж систем водоснабжения', 'интегратор автоматизации зданий')),
    (r'\bосушит\w*|осушен\w*|влажност\w*|вентиляц\w*|микроклимат\w*',
     ('монтаж вентиляции и климатического оборудования', 'склад контроль влажности', 'производственный цех осушение воздуха')),
    (r'\b(?:собак|кошк|ветеринар)\w*|для\s+животн\w*',
     ('зоомагазин ассортимент', 'груминг-салон', 'дистрибьютор зоотоваров')),
    (r'\bмедицинск\w*|для\s+(?:больниц|клиник|лаборатор)\w*',
     ('оснащение клиник и лабораторий', 'закупки медицинского учреждения', 'дистрибьютор медицинского оборудования')),
    (r'\bдля\s+(?:смартфон|телефон|мобильн)\w*',
     ('магазин аксессуаров для мобильной техники', 'дистрибьютор мобильных аксессуаров', 'магазин мобильной техники')),
)
_SECTOR_APPLICATIONS = {
    BAKING_INGREDIENTS: ('хлебозавод пекарня', 'кондитерское производство',
                         'производитель пищевых продуктов', 'оптовый дистрибьютор продуктов'),
}
_APPLICATION_QUERY_TERMS = {
    'ru': 'назначение отрасли применение',
    'be': 'прызначэнне прымяненне',
    'kk': 'мақсаты қолдану салалары',
    'hy': 'նշանակություն կիրառման ոլորտներ',
    'az': 'təyinatı istifadə sahələri',
    'ky': 'арналышы колдонуу тармактары',
    'ro': 'utilizare domenii aplicații',
    'tg': 'таъинот соҳаҳои истифода',
    'tk': 'niýetlenilişi ulanylyş ugurlary',
    'uz': 'maqsadi qoʻllanish sohalari',
    'en': 'intended use commercial applications',
}


def buyer_application_query(product, language):
    """Combine the original product name with a local query about its purpose."""
    return f"{' '.join(product.split())} {_APPLICATION_QUERY_TERMS.get(language, _APPLICATION_QUERY_TERMS['en'])}"


_DOCUMENTED_APPLICATION = re.compile(
    r'\b(?:применя(?:ют|ется|ются)|использу(?:ют|ется|ются)|предназначен\w*)\s+'
    r'(?:при|для|в процессе|на этапе|в отрасли|в|на)\s+'
    r'|\b(?:is|are)\s+(?:used|deployed|installed|designed)\s+(?:for|during|in|at|by)\s+'
    r'|\b(?:wird|werden)\s+(?:eingesetzt|verwendet)\s+(?:in|bei|für|zur|zum)\s+'
    r'|\b(?:est|sont)\s+(?:utilis|employ)[ée]e?s?\s+(?:dans|pour|par)\s+'
    r'|\b(?:se\s+(?:utilizan?|folosește|utilizează)|(?:este|sunt)\s+utiliza(?:t[ăe]?|ți)|'
    r'(?:es|son)\s+utilizad[oa]s?)\s+(?:en|para|por|în|pentru|la)\s+'
    r'|\b(?:выкарыстоўва(?:ецца|юцца)|прызначан\w*)\s+(?:для|у|ў|пры)\s+'
    r'|\b(?:օգտագործվում|կիրառվում)\s+է\s+',
    re.I,
)
_POSTPOSED_APPLICATION = re.compile(
    r'\s+(?P<direction>[^,!?;:\n]{3,110}?)\s+(?:үшін\s+қолданылады|үчүн\s+колдонулат|'
    r'üçün\s+istifadə\s+olunur|üçin\s+ulanylýar|uchun\s+(?:ishlatiladi|qo[\'ʻʼ‘’]llaniladi))\s*$',
    re.I,
)
_TAJIK_APPLICATION = re.compile(
    r'\s+барои\s+(?P<direction>[^,!?;:\n]{3,110}?)\s+(?:истифода\s+мешавад|ба\s+кор\s+меравад)\s*$',
    re.I,
)
_POSSIBLE_OR_DENIED_APPLICATION = re.compile(
    r'\b(?:не|никогда|not|never|may|might|could|может|возможно|pas|jamais|pourrait|'
    r'no|nunca|podría|nu|niciodată|poate|nicht|niemals|könnte|'
    r'магчыма|мүмкін|мүмкүн|կարող|հնարավոր|bilər|мумкин|mümkin|mumkin)\b', re.I)
_APPLICATION_ARTICLE = re.compile(r"^(?:(?:the|un|una|une|les|le|la|der|die|das)\s+|l['’])")
_GENERAL_BUYER_DIRECTIONS = (
    'магазин каталог', 'закупка тендер заказчик', 'оптовый дистрибьютор ассортимент',
    'предприятие коммерческое применение', 'производитель переработчик',
)


def documented_buyer_applications(product, text):
    """Extract phrases coupled to the named product in an explicit usage clause."""
    name = product_phrase(clean_text(product))
    for clause in re.split(r'[.!?;։\n]+', text):
        statement = ' '.join(unicodedata.normalize('NFKC', clause).casefold().split())
        if _POSSIBLE_OR_DENIED_APPLICATION.search(statement):
            continue
        match = name.match(statement.replace('ё', 'е'))
        if not match:
            statement = _APPLICATION_ARTICLE.sub('', statement)
            match = name.match(statement.replace('ё', 'е'))
        if not match:
            continue
        remainder = statement[match.end():]
        forward = _DOCUMENTED_APPLICATION.match(remainder.lstrip())
        if forward:
            use = remainder.lstrip()[forward.end():].removesuffix(' համար')
        elif postposed := (_POSTPOSED_APPLICATION.fullmatch(remainder) or _TAJIK_APPLICATION.fullmatch(remainder)):
            use = postposed['direction']
        else:
            continue
        tail = re.split(r'\b(?:котор\w*|чтобы|поскольку|путём|с помощью|where|when|without|because)\b|[,()]',
                        use, maxsplit=1, flags=re.I)[0].strip()
        words = re.findall(r'[^\W\d_]+(?:-[^\W\d_]+)*', tail)
        if not 2 <= len(words) <= 7 or re.search(r'\b(?:этого|любых|everything|various)\b', tail, re.I):
            continue
        if not UNSAFE.search(tail):
            yield tail, clause.strip()


def buyer_application_key(phrase):
    """Use the same identity for grammatical forms of a documented application."""
    text = clean_text(phrase)
    return _product_noun_phrase(text) or text


def product_context(product):
    """Describe a concrete item and related categories separately."""
    name = clean_text(product)
    kind = normalize_product(name)
    related = _broad_kind(name)
    category = next((label for label, products in CATEGORIES.items() if (related or kind) in products), '')
    purpose = re.search(r'\b(?:для|к|ко|for|pour|pentru|für|para)\s+(.+)$', name)
    return {'name': name, 'kind': kind, 'category': category,
            'related_kind': related if related != kind else '', 'purpose': purpose[1] if purpose else ''}


def buyer_segments(product, *, evidence=(), technical_only=False):
    context = product_context(product)
    kind = context['kind']
    catalog = _catalog_buyer_segments(kind) + _catalog_buyer_segments(context['related_kind'])
    sections = [' '.join(value.split())[:500] for value in evidence if isinstance(value, str)][:8]
    combined = clean_text(' '.join([context['name'], *sections]))
    specialist = list(_SECTOR_APPLICATIONS.get(buyer_sector(kind), ()))
    specialist.extend(segment for pattern, segments in _APPLICATIONS if re.search(pattern, combined)
                      for segment in segments)
    # Cite technical use sentences as hypotheses for search. The company still
    # has to supply its own evidence to receive FIT.
    reported = []
    for excerpt in sections:
        for application, _ in documented_buyer_applications(product, excerpt):
            term = _product_noun_phrase(application)
            reported.append(term + ' закупки' if term else application)
    purpose = context['purpose']
    # Keep both the established channels and specialized uses eligible for the
    # bounded search, even if a single source lists many applications.
    choices = list(dict.fromkeys(segment for group in zip_longest(catalog, specialist, reported)
                                for segment in group if segment))
    if choices:
        return choices[:6]
    if technical_only:
        return []
    return ([f'организация {purpose}'] if purpose else []) + list(_GENERAL_BUYER_DIRECTIONS)

_FOOD_SERVICE_TAGS = (('amenity', 'restaurant'), ('amenity', 'cafe'), ('tourism', 'hotel'))
_SECTOR_OSM_TAGS = {
    OFFICE_FURNITURE: (('shop', 'furniture'), ('tourism', 'hotel'), ('craft', 'cabinet_maker')),
    'мебель': (('shop', 'furniture'), ('tourism', 'hotel')),
    BEEKEEPING: (('shop', 'honey'), ('craft', 'beekeeper'), ('shop', 'confectionery')),
    APPAREL: (('shop', 'clothes'), ('craft', 'tailor')),
    IT_EQUIPMENT: (('telecom', 'data_center'),),
    BAKING_INGREDIENTS: (('shop', 'bakery'), ('craft', 'bakery'), ('shop', 'confectionery'),
                         ('amenity', 'restaurant'), ('shop', 'supermarket')),
    HOT_BEVERAGES: _FOOD_SERVICE_TAGS,
    PREPARED_FOOD: _FOOD_SERVICE_TAGS,
    'продукты питания': _FOOD_SERVICE_TAGS,
    'клининг и гигиена': (('tourism', 'hotel'), ('office', 'cleaning')),
    'автотовары': (('shop', 'car_repair'), ('shop', 'car_parts')),
    CONSTRUCTION: (('shop', 'doityourself'), ('shop', 'hardware'), ('craft', 'builder')),
    'зоотовары': (('shop', 'pet'),),
}


def osm_filters(product):
    kind = normalize_product(product)
    sector = buyer_sector(kind)
    if sector == CONSUMER_ELECTRONICS:
        return [('shop', value) for value in ('electronics', *_electronics_channel(kind)[1])]
    return list(_SECTOR_OSM_TAGS.get(sector, ()))
