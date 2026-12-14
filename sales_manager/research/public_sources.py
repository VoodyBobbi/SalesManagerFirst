"""Public discovery starting points; never evidence of demand or company fit.

Only published HTTP(S) links are followed, using the existing SafeFetcher
(robots, public IP validation and TLS). No authenticated interfaces are used.
"""
import json
import re
from io import BytesIO
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from .geography import COUNTRY_LANGUAGES, canonical_countries
from .safe_http import FetchError, validate_url

# Published portals, not a promise that an individual request succeeds.
PUBLIC_SEEDS = {
    'procurement': {
        'Россия': ('https://zakupki.gov.ru/',),
        'Казахстан': ('https://procurement.gov.kz/', 'https://goszakup.gov.kz/ru/'),
        'Кыргызстан': ('https://zakupki.gov.kg/popp/?lang=ru',),
        'Беларусь': ('https://goszakupki.by/', 'https://zakupki.butb.by/'),
        'Армения': ('https://procurement.minfin.am/en/',),
        'Азербайджан': ('https://etender.gov.az/', 'https://fed.az/az/tenderler'),
        'Молдова': ('https://achizitii.md/ro/',),
        'Таджикистан': ('https://eprocurement.gov.tj/en/searchanno', 'https://www.tenders.tj/'),
        'Туркменистан': ('https://business.com.tm/ru/info/tendery',),
        'Узбекистан': ('https://xarid.uzex.uz/',),
    },
    'catalog': {
        'Россия': ('https://gisp.gov.ru/goods/',),
        'Казахстан': ('https://qazindustry.gov.kz/v2/ru/ktp-register',),
        'Кыргызстан': ('https://export.gov.kg/index.php/ru/for-importers/exporters',),
        'Беларусь': ('https://exportbelarus.by/',),
        'Армения': ('https://www.spyur.am/en/', 'https://www.brand.am/'),
        'Азербайджан': ('https://azexport.az/istehsalci',),
        'Молдова': ('https://topexporters.invest.gov.md/en/bringing-moldovas-pride-to-the-world/',),
        'Таджикистан': ('https://tajtrade.tj/menu/40?l=en',),
        'Туркменистан': ('https://www.turkmenexporters.com.tm/en/',),
        'Узбекистан': ('https://www.goldenpages.uz/', 'https://www.goldenpages.uz/rubrics/?Id=106027'),
    },
}

# Industry associations supplement the public registries when their members'
# activities overlap a buying direction. Membership is only a discovery hint.
INDUSTRY_CATALOGS = {
    'Россия': (
        ('https://roshleb.com/members', r'хлебозавод|пекарн|хлебопеч|кондитерск'),
        ('https://www.akit.ru/consumer/partners', r'торгов\w*\s+сет|интернет.?магазин|розничн|маркетплейс|ритейл|электроник'),
        ('https://asroad.org/dejstvitelnye-chleny-road/', r'автодилер|автосалон|дилер\w*\s+автомобил'),
    ),
}


def _origin(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 80, 443):
            return None
        return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == 'https' else 80)
    except (ValueError, TypeError):
        return None


# Reject session/account, actions and non-document downloads during discovery.
_DENIED = re.compile(r'(?:^|[/_?&=.-])(?:login|logout|register|signup|signin|auth|oauth|password|account|cart|checkout|delete|edit|admin|captcha|session|token|payment)(?:$|[/_?&=.-])', re.I)
_LISTING = re.compile(r'закуп|тендер|конкурс|поставщик|производител|предприят|каталог|реестр|экспорт[её]р|товар|объявлен|лот|procurement|tender|supplier|manufacturer|company|companies|catalog|register|registry|exporter|notice|contract|award|product|business|ausschreibung|lieferant|hersteller|unternehmen|verzeichnis|marchés publics|fournisseur|entreprise|annuaire|licitación|proveedor|fabricante|empresa|registro', re.I)
_LOCAL_LISTING = re.compile(
    r'закупк|пастаўшчык|вытворц|сатып ал|жеткізуш|өндіруш|өндіріс|сатып алуу|жеткирүүч|өндүрүүч|'
    r'գնումներ|մրցույթ|մատակարար|արտադրող|ապրանք|satınalma|satın alma|təchizatçı|istehsalçı|istehsalci|'
    r'məhsul|achiziți|achiziti|licitați|licitati|furnizor|producător|producator|compani|'
    r'харид|ширкат|истеҳсол|молрасон|satyn al|bäsleşik|üpjün ediji|önüm|haryt|'
    r'xarid|yetkazib beruv|ishlab chiqaruv|mahsulot|korxona|kompaniya', re.I)
_DOCUMENT = re.compile(r'\.(?:pdf|zip|rar|exe|docx?|xlsx?|png|jpe?g|svg|css|js|mp4)(?:$|\?)', re.I)


def research_page_address(url):
    if not _origin(url):
        return False
    parts = urlsplit(url)
    return not _DENIED.search(unquote(parts.path + '?' + parts.query))


def statistics_portal_identity(url):
    """Collapse locale aliases without merging different offices on a shared host."""
    parts = urlsplit(validate_url(url))
    path = parts.path.strip('/')
    language, _, rest = path.partition('/')
    locales = {*COUNTRY_LANGUAGES.values(), 'en'}
    if language.lower().split('-')[0] in locales and re.fullmatch(r'[a-z]{2}(?:-[a-z]{2})?', language, re.I):
        path = rest
    if re.fullmatch(r'index(?:[_.-][a-z]{2})?\.(?:html?|php|aspx?)', path, re.I):
        path = ''
    query = '&'.join(pair for pair in parts.query.split('&') if pair and not re.fullmatch(
        r'(?:lang|language|locale)=[a-z]{2,3}(?:[-_][a-z]{2})?', pair, re.I))
    return (parts.hostname.removeprefix('www.'), path, query)


_STAT_TOPIC = re.compile(
    r'рознич|оптов|продаж|торговл|потреблен|товарооборот|закупк|реализаци[ия]\s+товар|'
    r'retail|wholesale|sales|trade|consumption|purchases|turnover|'
    r'ганд[ао]л|розніч|сауда|соода|առևտր|վաճառք|ticarət|satış|'
    r'comer[țţt]|vânzări|савдо|фурӯш|söwda|satuw|savdo|sotuv', re.I)
_STAT_CATALOG = re.compile(
    r'публикац|издани|статистик|сборник|открытые данные|таблиц|каталог|бюллетен|'
    r'publications?|datasets?|statistic|catalog|yearbook|bulletin|tables?|open[- ]?data|'
    r'news|новости|download|скачать', re.I)
_STAT_FILE = re.compile(r'\.(?:xlsx?|csv|tsv|pdf)$', re.I)
_STAT_FEED = re.compile(r'(?:^|/)(?:rss|atom|feeds?)(?:\.xml|\.rss)?(?:/|$)|\.rss$', re.I)
_STAT_GOODS = re.compile(
    r'\b(?:товар(?:ы|ов|ам|ами|а|н\w*)?|продукци\w*|products?|goods|commodit(?:y|ies)|merchandise|'
    r'тавар\w*|тауар\w*|ապրանք\w*|məhsul\w*|mallar\w*|mărfuri\w*|produse\w*|молҳо\w*|'
    r'haryt\w*|mahsulot\w*|tovar\w*)\b', re.I)
_STAT_SERIES = re.compile(r'dynamic[-_ ]?tables?|time[-_ ]?series|динамическ\w+\s+ряд|'
                          r'годовы\w*\s+таблиц|annual[-_ ]?tables?|наборы данных|datasets?', re.I)
_STAT_RETAIL = re.compile(r'рознич|розніч|retail|pərakəndə|бөлшек|чекене|մանրածախ|'
                          r'cu amănuntul|чакана|bölek', re.I)
_STAT_BREAKDOWN = re.compile(
    r'по (?:видам|(?:отдельным )?товарным группам|группам товаров)|'
    r'by (?:type[s]? of )?(?:product|commodit|goods|item)|'
    r'по (?:асортименту|отдельным товарам)|(?:məhsul|mal) növləri|'
    r'тауар (?:түрлері|топтары)|товарлардын түрлөрү|pe (?:grupe|tipuri) de (?:produse|mărfuri)', re.I)
_STAT_FORMAT = re.compile(r'(?:xlsx?|csv|tsv|pdf|excel|download|скачать)', re.I)
_STAT_BACKGROUND = re.compile(r'методик|методич|методолог|methodolog|guidelines?|classif(?:ication|ier)|классификатор|(?:^|/)about(?:/|$)', re.I)
_STAT_INDIRECT = re.compile(
    r'индекс|indeks|indices|\bindex(?:es)?\b(?!\.)|внешн\w*.{0,30}торговл|'
    r'(?:(?:external|foreign)[- ](?:trade|market)|xarici ticarət|сыртқы.{0,12}сауда|тышкы соода)|'
    r'удельн\w* вес|xüsusi çəkisi|\bshares?\b|в разрезе регионов|по территори\w*|districts?|'
    r'запас[ыа]|inventor(?:y|ies)|stocks?\b|per capita|на душу|bir nəfərinə|rayonlar', re.I)


def _distribution_label(node, label):
    """Some catalogs put an XLS button and the series name in different cells."""
    for parent in node.parents:
        if parent.name in ('body', 'table', 'ul', 'ol'):
            break
        if (parent.name in ('li', 'tr') or parent.get('role') == 'row'
                or any(re.search(r'(?:^|[-_]|table)row$', css, re.I) for css in parent.get('class', ()))):
            cells = list(parent.stripped_strings)
            # Keep the descriptive cell, excluding dates, file sizes and format controls.
            description = next((cell for cell in cells if len(re.findall(r'[^\W\d_]', cell)) >= 5
                                and not _STAT_FORMAT.fullmatch(cell)), '')
            return description or label
    return label


def statistics_publisher_url(url, portal_url):
    """Keep downloads within the HTTPS publisher named by the source directory."""
    try:
        url, portal_url = validate_url(url), validate_url(portal_url)
    except FetchError:
        return False
    origin, publisher = _origin(url), _origin(portal_url)
    if (not origin or not publisher or origin[0] != 'https' or publisher[0] != 'https'
            or origin[2] != 443 or publisher[2] != 443):
        return False
    root = publisher[1].removeprefix('www.')
    return ('.' in root and (origin[1] == root or origin[1].endswith('.' + root))
            and research_page_address(url) and research_page_address(portal_url))


def _distribution_links(soup):
    """Read published DCAT and schema.org distribution links without resolving remote contexts."""
    for script in soup.find_all('script', type='application/ld+json', limit=32):
        body = script.string or ''
        if len(body) > 250_000:
            continue
        try:
            pending = [json.loads(body)]
        except (ValueError, RecursionError):
            continue
        while pending:
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(reversed(item))
            if not isinstance(item, dict):
                continue
            for key, value in item.items():
                term = re.split(r'[:/#]', key)[-1]
                if term in ('contentUrl', 'downloadURL', 'accessURL'):
                    for target in value if isinstance(value, list) else (value,):
                        href = target.get('@id') if isinstance(target, dict) else target
                        if isinstance(href, str):
                            yield href, str(item.get('name') or '')[:240], True, False
                elif isinstance(value, (list, dict)) and key != '@context':
                    pending.append(value)


def statistics_links(html, page_url, portal_url, limit):
    """Rank actual catalog links using their descriptions and machine-readable metadata."""
    if limit <= 0:
        return []
    soup = BeautifulSoup(html, 'html.parser')
    candidates = {}
    page_language = urlsplit(page_url).path.strip('/').split('/', 1)[0].lower()

    def advertised_links():
        yield from _distribution_links(soup)
        for node in soup.find_all(('a', 'link'), href=True, limit=3000):
            if re.search(r'(rss|atom)\+xml', str(node.get('type', '')), re.I):
                continue
            languages = str(node.get('hreflang', '')).lower().split('-')
            label = ' '.join(dict.fromkeys((node.get_text(' ', strip=True), str(node.get('title', ''))))).strip()
            if not label and node.name == 'a' and (img := node.find('img', alt=True)):
                label = str(img.get('alt', ''))
            language = languages[0] in ('en', 'ru') or label.casefold().split(' ')[0] in (
                'english', 'русский', 'en', 'ru', 'eng', 'рус')
            if language and page_language in ('en', 'ru'):
                continue
            format_label = _STAT_FORMAT.fullmatch(label)
            declared = bool(format_label or node.has_attr('download') or re.search(
                r'pdf|excel|spreadsheet|csv', str(node.get('type', '')), re.I))
            if not label or format_label:
                label = _distribution_label(node, label)
            yield node['href'], label[:240], declared, language

    for href, label, declared, language in advertised_links():
        if not href or href.startswith('#'):
            continue
        try:
            url = validate_url(urljoin(page_url, href.strip().replace(' ', '%20')))
        except (FetchError, ValueError):
            continue
        if url == page_url or not statistics_publisher_url(url, portal_url):
            continue
        path = unquote(urlsplit(url).path)
        document = bool(_STAT_FILE.search(path))
        if _STAT_FEED.search(path) or (_DOCUMENT.search(path) and not document):
            continue
        # Ignore the publisher's name in the host, which occurs on every link.
        subject = label + ' ' + path
        topic, catalog = bool(_STAT_TOPIC.search(subject)), bool(_STAT_CATALOG.search(subject))
        if not (topic or catalog or document or declared or language):
            continue
        # A product breakdown is evidence; a methodological guide or an
        # aggregate trade index can have the same words in its title.
        goods = bool(_STAT_GOODS.search(subject))
        download = declared or document or bool(re.search(r'/(?:download|file)(?:/|$)', path, re.I))
        tabular = download and not path.lower().endswith('.pdf')
        # A section heading inherited from the path is weaker than an actual
        # retail breakdown in the title. Prefer data to a general yearbook.
        direct = bool(_STAT_TOPIC.search(label))
        retail = bool(_STAT_RETAIL.search(label))
        series = bool(_STAT_SERIES.search(subject))
        indirect = bool(_STAT_INDIRECT.search(subject))
        year = max(re.findall(r'(?<!\d)20\d\d(?!\d)', subject), default='')
        breakdown = bool(_STAT_BREAKDOWN.search(label))
        announcement = bool(re.search(r'/(?:news|press|actualites)/|новост[ьи]', subject, re.I))
        score = (not _STAT_BACKGROUND.search(subject),
                 not indirect and (direct or topic) and goods and (retail or breakdown),
                 not indirect and breakdown, language, not indirect and series,
                 not indirect and direct and not announcement, not indirect and topic and not announcement,
                 not indirect and direct, topic and goods, retail, tabular, download, catalog, year)
        if url not in candidates or score > candidates[url][0]:
            candidates[url] = score, label, language
    result = []
    language_selected = False
    for url, (_, label, language) in sorted(candidates.items(), key=lambda entry: entry[1][0], reverse=True):
        if language and language_selected:
            continue
        language_selected |= language
        result.append({'url': url, 'title': label})
        if len(result) >= limit:
            break
    return result


def statistics_pdf_text(content, checkpoint):
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted:
            raise FetchError('Статистический отчёт защищён паролем.')
        pages = []
        size = 0
        for index in range(min(len(reader.pages), 40)):
            checkpoint()
            text = (reader.pages[index].extract_text() or '').strip()[:100_000 - size]
            pages.append(text)
            size += len(text)
            if size >= 100_000:
                break
        return '\n\n'.join(pages)
    except (PdfReadError, ValueError, TypeError, KeyError, IndexError, RecursionError) as exc:
        raise FetchError('Не удалось прочитать опубликованный PDF-отчёт.') from exc


def source_urls(name, countries=None, configured=()):
    mapping = PUBLIC_SEEDS.get(name, {})
    scope = mapping if countries is None else canonical_countries(countries, preserve_order=True)
    values = [url for url in configured if isinstance(url, str) and _origin(url)] if isinstance(configured, (list, tuple)) else []
    values.extend(url for country in scope for url in mapping.get(country, ()))
    if name == 'catalog' and countries is None:
        values.extend(url for catalogs in INDUSTRY_CATALOGS.values() for url, _ in catalogs)
    return list(dict.fromkeys(values))


def industry_catalogs(country, directions):
    profile = ' '.join(directions)
    return [url for url, subjects in INDUSTRY_CATALOGS.get(country, ()) if re.search(subjects, profile, re.I)]


_WEBSITE = re.compile(
    r'(?<![\w@./-])(?P<host>(?:www\.)?(?:[a-zа-яё0-9][a-zа-яё0-9-]*\.)+'
    r'(?:ru|рф|by|kz|kg|am|az|uz|tj|tm|md|com|net|org|eu|de|fr|pl|nl|it|es|uk|[a-z]{2}))'
    r'(?![\w.-][\w-])', re.I,
)


def published_company_sites(html, page_url, limit=None):
    """Find explicit site addresses in directory records without inferring from email."""
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup.select('nav, footer, aside, script, style, [role="navigation"]'):
        tag.decompose()
    sites = {}
    for anchor in soup.find_all('a', href=True):
        href = str(anchor['href']).split('#', 1)[0].strip()
        if not (origin := _origin(href)) or public_source_host(href, (page_url,)):
            continue
        path = urlsplit(href).path
        if not _DENIED.search(path) and not _DOCUMENT.search(path):
            sites.setdefault(origin[1].removeprefix('www.'), href)
    for text in soup.stripped_strings:
        for match in _WEBSITE.finditer(text):
            host = match['host'].lower()
            url = f'https://{host}/'
            if not public_source_host(url, (page_url,)):
                sites.setdefault(host.removeprefix('www.'), url)
    return list(sites.values())[:None if limit is None else max(0, limit)]


def company_directory_documents(html, page_url):
    """Find public list downloads issued by the directory's own publisher."""
    host = urlsplit(page_url).hostname.removeprefix('www.')
    soup = BeautifulSoup(html, 'html.parser')
    for node in soup.find_all('a', href=True, limit=1000):
        if not re.search(r'(?:перечень|реестр|liste|list|verzeichnis).{0,35}'
                         r'(?:член|партн|организац|поставщик|member|supplier|unternehmen)',
                         node.get_text(' ', strip=True), re.I):
            continue
        try:
            url = urljoin(page_url, node['href'])
            parsed = urlsplit(url)
            if (_origin(url) and parsed.scheme == 'https' and not parsed.query
                    and (parsed.hostname == host or parsed.hostname.endswith('.' + host))
                    and parsed.path.casefold().endswith('.pdf') and not _DENIED.search(parsed.path)):
                yield urlunsplit(parsed._replace(fragment=''))
        except ValueError:
            continue


def company_sites_from_directory_pdf(content, page_url, checkpoint):
    from io import BytesIO
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        document = PdfReader(BytesIO(content))
        if document.is_encrypted or not 1 <= len(document.pages) <= 16:
            return []
        sites = {}
        for page in document.pages:
            checkpoint()
            if len(page.get_contents().get_data()) > 1_000_000:
                continue
            for url in re.findall(r'https?://[^\s<>«»"\[\]]+', page.extract_text() or ''):
                url = url.rstrip('.,);')
                if (origin := _origin(url)) and not public_source_host(url, (page_url,)):
                    if not _DENIED.search(urlsplit(url).path) and not _DOCUMENT.search(urlsplit(url).path):
                        sites.setdefault(origin[1].removeprefix('www.'), url)
            if len(sites) >= 50:
                break
        return list(sites.values())[:50]
    except (PdfReadError, ValueError, TypeError, AttributeError):
        return []


def public_source_host(url, configured=()):
    origin = _origin(url)
    if not origin:
        return False
    host = origin[1].removeprefix('www.')
    seeds = [seed for mapping in PUBLIC_SEEDS.values() for urls in mapping.values() for seed in urls]
    seeds.extend(seed for catalogs in INDUSTRY_CATALOGS.values() for seed, _ in catalogs)
    seeds.extend(seed for seed in configured if isinstance(seed, str) and _origin(seed))
    return any(host == urlsplit(seed).hostname.removeprefix('www.') for seed in seeds)


def _company_record_link(url, label):
    return bool(re.search(r'/(?:compan(?:y|ies)|organi[sz]ations?|enterprises?|firms?)/',
                          urlsplit(url).path, re.I)
                and re.search(r'\b(?:ООО|АО|ОАО|ТОО|SRL|LLC|Ltd|GmbH|Inc|MCHJ|ՍՊԸ)\b', label, re.I))


def navigation_links(html, page_url, limit=40, *, query='', prefer_records=False):
    """Bounded same-origin listing/detail links, not arbitrary outbound URLs."""
    origin = _origin(page_url)
    if not origin or limit <= 0:
        return []
    soup = BeautifulSoup(html, 'html.parser')
    result = {}
    for node in soup.find_all('a', href=True, limit=2000):
        href = str(node['href']).strip()
        if not href or href.startswith('#'):
            continue
        try:
            target = urlsplit(urljoin(page_url, href))
        except ValueError:
            continue
        url = urlunsplit((target.scheme, target.netloc, target.path or '/', target.query, ''))
        if (_origin(url) != origin or url == page_url.split('#')[0]
                or _DENIED.search(target.path + '?' + target.query)
                or _DOCUMENT.search(target.path)):
            continue
        if query and re.search(r'/(?:news|blog|press)/(?:category|rubric|tag)(?:/|$)', target.path, re.I):
            continue
        label = ' '.join(node.get_text(' ', strip=True).split())[:240]
        keywords = label + ' ' + target.path
        if not (_LISTING.search(keywords) or _LOCAL_LISTING.search(keywords)
                or (prefer_records and _company_record_link(url, label))
                or (query and re.search(r'/(?:rubri[ck]|categor|section)', target.path, re.I))):
            continue
        if label and not result.get(url):
            result[url] = label
        if not query and len(result) >= limit:
            break
    links = [{'url': url, 'label': label} for url, label in result.items()]
    return select_navigation(links, query, limit, prefer_records=prefer_records) if query else links


def select_navigation(links, query='', limit=8, *, prefer_matches=False, prefer_records=False):
    """Prefer relevant titles, retain a small exploration budget for new pages."""
    terms = [word for word in re.findall(r'[^\W\d_]+', str(query).casefold()) if len(word) >= 4]
    def relevance(item):
        label = str(item.get('label', '')).casefold()
        matches = sum(word in label or (len(word) >= 5 and word[:-2] in label) for word in terms)
        record = _company_record_link(item['url'], label)
        return prefer_records and record, matches, record
    candidates = [item for item in links if isinstance(item, dict) and _origin(item.get('url', ''))]
    ranked = sorted(candidates, key=relevance, reverse=True)
    if prefer_matches and ranked and relevance(ranked[0])[1]:
        ranked = [item for item in ranked if relevance(item)[1]]
    return ranked[:max(0, limit)]
