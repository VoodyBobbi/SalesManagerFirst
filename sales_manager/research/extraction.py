"""Local HTML/contact extraction, without model calls or script execution."""
import json
import re
from itertools import groupby
from urllib.parse import unquote, urljoin, urlsplit

import phonenumbers
from bs4 import BeautifulSoup, NavigableString, Tag
from phonenumbers import NumberParseException, PhoneNumberFormat

from sales_manager.core.contacts import LOCAL_PART, ascii_domain, is_contact_email, normalize_email
from .geography import COUNTRY_CODES

EMAIL_RE = re.compile(rf'(?<![\w.+\u0300-\u036f-]){LOCAL_PART}@(?:[^\W_][\w-]*\.)+[^\W_][\w-]*(?![\w-]|\.[\w-])', re.I)
NON_PHONE_LABEL_RE = re.compile(
    r'\b(?:ИНН|ОГРНИП|ОГРН|КПП|БИК|КБК|ОКПО|артикул|SKU|код|ID|р/с|расч[её]тный\s+сч[её]т|'
    r'сч[её]т|договор\s*№|паспорт)\s*[№:#=-]?\s*$', re.I)
_NON_PHONE_AFTER_RE = re.compile(r'^\s*(?:руб|₽|%|шт|кг|мм|см|м\b|год|г\.)', re.I)
INN_RE = re.compile(r'\bИНН\s*[:№]?\s*(\d{10}|\d{12})\b', re.I)
DEVELOPER_LABEL = r'\b(?:разработк[аи]|создани[ея]|дизайн)\s+(?:этого\s+)?сайт\w*\b'
DEVELOPER_CREDIT = r'\b(?:разработчик\w*\s+(?:этого\s+)?сайт\w*|сайт\s+(?:разработан|создан))\b'
OWN_CONTACT = (r'(?P<own>\b(?:наш[аи]\s+(?:почт|контакт)\w*|'
               r'(?:почт[аы]|контакт\w*)\s+(?:компани|магазин|кафе|организаци|филиал|продавц)\w*|'
               r'(?:единая|корпоративная)\s+почта|головн\w*\s+офис\w*)\b)')
OTHER_CONTACT = (r'(?P<other>\b(?:плат[её]жн\w*\s+(?:оператор|агент|посредник|систем|сервис)\w*|'
                 r'(?:реквизит\w*|контакт\w*|почта|поддержка)\s+(?:наш\w*\s+)?'
                 r'(?:партн[её]р|подрядчик|клиент|банка|эквайер|оператор|маркетплейс|платформ)\w*)\b)')
CONTACT_PARTY_RE = re.compile(rf'(?P<developer>{DEVELOPER_CREDIT}|{DEVELOPER_LABEL}(?=\s*[:—–-]))|{OTHER_CONTACT}|{OWN_CONTACT}', re.I)
FOOTER_CONTACT_PARTY_RE = re.compile(rf'(?P<developer>{DEVELOPER_CREDIT}|{DEVELOPER_LABEL})|{OTHER_CONTACT}|{OWN_CONTACT}', re.I)
LEGAL_PARTY_RE = re.compile(
    r'(?P<other>\b(?:плат[её]жн\w*\s+(?:оператор|агент|посредник|систем|сервис)\w*|'
    r'реквизит\w*\s+(?:наш\w*\s+)?(?:партн[её]р|клиент|банка|эквайер|оператор)\w*))|'
    r'(?P<own>\b(?:наш\w*\s+реквизит\w*|реквизит\w*\s+(?:наш\w*\s+)?(?:компани|продавц|организаци)\w*))',
    re.I)
EVIDENCE_BLOCKS = {'address', 'article', 'aside', 'blockquote', 'div', 'dl', 'footer', 'header',
                   'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'main', 'p', 'section', 'tr'}
HEADINGS = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}
TEXT_BLOCKS = HEADINGS | {'blockquote', 'dd', 'dt', 'p', 'title', 'tr'}
LISTS = {'ol', 'ul'}
AGGREGATOR_DOMAINS = {'wikipedia.org', 'wikidata.org', 'openstreetmap.org', '2gis.ru',
                      '2gis.kz', '2gis.tj', '2gis.kg', '2gis.uz', '2gis.az', '2gis.by',
                      '2gis.am', '2gis.md', 'catalog.tj', 'yandex.ru', 'google.com',
                      'avito.ru', 'allbiz.ru',
                      'all.biz', 'flagma.ru', 'flagma.kz', 'rusprofile.ru', 'list-org.com',
                      'navigator.sk.ru', 'reestr.digital.gov.ru', 'whatsapp.com', 'wa.me',
                      'tass.ru', 'ria.ru', 'rbc.ru', 'kommersant.ru', 'vc.ru', 'dzen.ru',
                      'ozon.ru', 'wildberries.ru', 'megamarket.ru', 'aliexpress.ru',
                      'kaspi.kz', 'satu.kz', 'prom.ua', 'deal.by', 'cnews.ru', 'retail.ru',
                      'vedomosti.ru', 'bfm.ru', 'interfax.ru', 'youtube.com', 'youtu.be', 'rutube.ru',
                      't.me', 'telegram.me', 'vk.com', 'ok.ru', 'linkedin.com', 'facebook.com',
                      'instagram.com', 'bing.com', 'duckduckgo.com', 'clck.ru', 'apple.com',
                      'rambler.ru', 'smi2.ru', 'liveinternet.ru', 'cnews-forum.ru', 'manufacturers.ru',
                      'ted.europa.eu', 'evergabe-online.de', 'deutsche-evergabe.de', 'marches-publics.gouv.fr'}
MARKETPLACE_DOMAINS = {'ozon.ru', 'wildberries.ru', 'megamarket.ru', 'aliexpress.ru',
                       'kaspi.kz', 'satu.kz', 'prom.ua', 'deal.by'}
SELLER_NAME = re.compile(
    r'(?:продавец|магазин|seller|store)\s*[:—–-]?\s*([«"]?)([^«»"\n|]{2,80})\1', re.I)
_NAVIGATION_TITLE = re.compile(
    r'главная(?:\s+страница)?|о\s+(?:компании|нас)|партн[её]ры|(?:наша\s+)?продукция|контакты|'
    r'home(?:\s?page)?|about\s+us|contacts?|partners?|kontakt|ооо|ао|пао|зао|оао', re.I)
_LEGAL_NAME = re.compile(r'\b(?:ООО|АО|ПАО|ЗАО|ОАО)\s+[«“"]([^\n«»“”"]{3,90})[»”"]')
_PUBLICATION_PATH = re.compile(
    r'/(?:news|novosti|blog|articles?|press[-_]?(?:releases|center|centre)|publications?)(?:/|$)|'
    r'/files/basic-html/page\d+\.html$', re.I)

def domain_of(url):
    host = (urlsplit(url).hostname or '').casefold().rstrip('.')
    host = ascii_domain(host) or host
    return host[4:] if host.startswith('www.') else host


def discover_feed_links(html, page_url, limit=3):
    """Extract explicitly advertised same-host RSS/Atom links from a public page."""
    if limit is not None and limit <= 0:
        return []
    origin = urlsplit(page_url)
    if origin.scheme != 'https' or not origin.hostname:
        return []
    found = []
    for node in BeautifulSoup(html, 'html.parser').find_all('link', limit=200):
        rel = node.get('rel') or []
        if isinstance(rel, str):
            rel = rel.split()
        kind = str(node.get('type') or '').split(';', 1)[0].strip().casefold()
        if 'alternate' not in [str(value).casefold() for value in rel] or kind not in (
                'application/rss+xml', 'application/atom+xml'):
            continue
        try:
            url = urljoin(page_url, str(node.get('href') or ''))
            target = urlsplit(url)
            same_port = target.port == origin.port
        except ValueError:
            continue
        if (target.scheme != 'https' or target.hostname != origin.hostname or not same_port or target.username
                or target.password or target.fragment or url in found):
            continue
        found.append(url)
        if limit is not None and len(found) >= limit:
            break
    return found

def is_directory(url):
    domain = domain_of(url)
    return any(domain == d or domain.endswith('.' + d) for d in AGGREGATOR_DOMAINS)

def is_marketplace(url):
    domain = domain_of(url)
    return any(domain == d or domain.endswith('.' + d) for d in MARKETPLACE_DOMAINS)

def marketplace_seller_hint(title='', text='', url=''):
    """Marketplace pages only hint at a seller; they are not official company evidence."""
    if not is_marketplace(url):
        return ''
    blob = ' '.join(part for part in (title, text) if part)
    match = SELLER_NAME.search(blob)
    if not match:
        return ''
    name = ' '.join(match.group(2).split()).strip(' .,;:')
    return name[:180]

def emails_in(text):
    return sorted({normalize_email(e) for e in EMAIL_RE.findall(text)
                   if is_contact_email(e) and not e.casefold().endswith(('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp'))})

def _phone_region(country):
    return COUNTRY_CODES.get(country, '')


_POSSIBLE_FALLBACK_REGIONS = {'TJ'}


def _parse_phone(value, country='', *, allow_possible=False):
    """Return E.164 only for a valid number of the known country or an explicit +."""
    raw = unquote(str(value or '')).strip()
    raw = re.split(r'[;?]', raw, 1)[0].strip()
    if raw.casefold().startswith('tel:'):
        raw = raw[4:].strip()
    if not raw or not re.search(r'\d', raw):
        return ''
    raw = raw.replace(' ', ' ').strip(' .,;:')
    if raw.startswith('00'):
        raw = '+' + raw[2:]
    region = _phone_region(country)
    digits = re.sub(r'\D', '', raw)
    attempts = []
    if region:
        attempts.append((raw, region, False))
        # libphonenumber keeps the domestic trunk prefix 8 in the national
        # number for these plans; the national significant number is 9 digits.
        if region in ('UZ', 'TJ') and len(digits) == 10 and digits[0] == '8':
            code = phonenumbers.country_code_for_region(region)
            if code:
                attempts.append(('+%d%s' % (code, digits[1:]), None, True))
        # 8XXXXXXXXXX is the Russian national format; the leading 8 is the
        # trunk prefix and must become +7 rather than a country code.
        if region == 'RU' and len(digits) == 11 and digits[0] == '8':
            attempts.append(('+7' + digits[1:], None, True))
    if raw.startswith('+'):
        attempts.append((raw, None, True))
    possible = ''
    for candidate, code, explicit in attempts:
        try:
            number = phonenumbers.parse(candidate, code)
        except NumberParseException:
            continue
        if phonenumbers.is_valid_number(number):
            return phonenumbers.format_number(number, PhoneNumberFormat.E164)
        if possible or not phonenumbers.is_possible_number(number):
            continue
        # Some fixed-line plans have incomplete metadata. A merely possible
        # number is kept only when the value is explicitly marked, carries an
        # international prefix, or belongs to such a plan.
        if explicit or (allow_possible and region in _POSSIBLE_FALLBACK_REGIONS):
            possible = phonenumbers.format_number(number, PhoneNumberFormat.E164)
    return possible


def phone_normalize(value, country=''):
    normalized = _parse_phone(value, country, allow_possible=True)
    if normalized:
        return normalized
    # Keep an already-international value even when its plan is not in the
    # metadata, but never invent a country prefix for a local number.
    raw = unquote(str(value or '')).split(';')[0].strip()
    digits = re.sub(r'[^0-9]', '', raw)
    if raw.startswith('+') and 10 <= len(digits) <= 15:
        return '+' + digits
    return ''


_DIGIT_RUN_RE = re.compile(r'\d+')
_PHONE_GAP_RE = re.compile(r'[\s().\-‐-―/]{0,4}\Z')
_PHONE_LABEL_RE = re.compile(
    r'(?:тел(?:ефон)?|моб(?:ильный)?|phone|tel|whatsapp|viber)\s*[.:№#-]?\s*$', re.I)


def _phone_spans(text, country):
    """Yield maximal phone-like spans without merging two adjacent numbers."""
    runs = list(_DIGIT_RUN_RE.finditer(text))
    index = 0
    while index < len(runs):
        start = runs[index].start()
        prefix = start
        while prefix > 0 and text[prefix - 1] in '+(':
            prefix -= 1
        if prefix > 0 and (text[prefix - 1].isalnum() or text[prefix - 1] in '_-'):
            index += 1
            continue
        spans = [(prefix, runs[index].end(), len(runs[index].group()))]
        end = runs[index].end()
        digits = len(runs[index].group())
        following = index + 1
        while following < len(runs) and following - index <= 6:
            gap = text[end:runs[following].start()]
            if not _PHONE_GAP_RE.fullmatch(gap):
                break
            digits += len(runs[following].group())
            if digits > 15:
                break
            end = runs[following].end()
            spans.append((prefix, end, digits))
            following += 1
        before = text[max(0, prefix - 48):prefix]
        after = text[end:end + 12]
        if NON_PHONE_LABEL_RE.search(before) or _NON_PHONE_AFTER_RE.search(after):
            while index < len(runs) and runs[index].start() < end:
                index += 1
            continue
        grouped = bool(re.search(r'[\s().+\-‐-―/]', text[prefix:end]))
        best = None
        if grouped or _PHONE_LABEL_RE.search(before):
            for span_start, span_end, count in spans:
                if count < 7:
                    continue
                raw = text[span_start:span_end]
                if _parse_phone(raw, country):
                    best = (span_start, span_end, raw)
        if best:
            yield best[2]
            while index < len(runs) and runs[index].start() < best[1]:
                index += 1
        else:
            while index < len(runs) and runs[index].start() < end:
                index += 1


def phones_in(text, country):
    """Extract phones with a country-aware parser, not country-specific regexes."""
    text = str(text or '')
    current_country = country
    return list(dict.fromkeys(_phone_spans(text, current_country)))



def parse_feed(xml, url, country='', *, include_full_text=False):
    """Parse bounded RSS/Atom without network entities or DTD expansion."""
    from xml.etree import ElementTree as ET
    from email.utils import parsedate_to_datetime
    from .providers import SearchResult, InvalidResponseError
    if '<!DOCTYPE' in xml.upper() or '<!ENTITY' in xml.upper():
        raise InvalidResponseError('RSS содержит неподдерживаемые XML-объявления.')
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise InvalidResponseError('Лента вернула некорректный XML.') from exc
    tag = lambda el: el.tag.rsplit('}', 1)[-1]
    if tag(root) not in ('rss', 'feed', 'RDF'):
        raise InvalidResponseError('Источник не вернул RSS/Atom.')
    output = []
    for entry in root.iter():
        if tag(entry) not in ('item', 'entry'):
            continue
        fields = {tag(el): el for el in entry}
        def value(name):
            el = fields.get(name)
            return ''.join(el.itertext()).strip() if el is not None else ''
        links = [el for el in entry if tag(el) == 'link']
        # Atom can also contain self/enclosure links; only an alternate link
        # identifies the article. RSS uses the text of its link element.
        link = next((''.join(el.itertext()).strip() for el in links
                     if ''.join(el.itertext()).strip().startswith(('https://', 'http://'))), '')
        if not link:
            alternatives = [el for el in links if el.get('rel', 'alternate') == 'alternate']
            alternatives.sort(key=lambda el: el.get('type', '') not in ('', 'text/html', 'application/xhtml+xml'))
            link = next((el.get('href', '').strip() for el in alternatives
                         if el.get('href', '').strip().startswith(('https://', 'http://'))), '')
        if not link.startswith(('https://', 'http://')):
            continue
        summary = value('description') or value('summary')
        snippet = BeautifulSoup(summary or value('content'), 'html.parser').get_text(' ', strip=True)
        metadata = {'provider': 'rss', 'feed_url': url}
        if include_full_text:
            encoded = value('encoded') or value('content')
            if encoded and encoded != summary:
                from .market import article_text
                text = article_text(encoded)
                if text and (not summary or len(text) > len(snippet)) and len(text) < 100000 and not text.endswith(('…', '...', '[…]', '[...]')):
                    metadata['syndicated_text'] = text
        published = value('pubDate') or value('published') or value('updated') or value('date')
        if published:
            try:
                published = parsedate_to_datetime(published).isoformat()
            except (ValueError, TypeError, OverflowError):
                pass
        output.append(SearchResult(link, value('title')[:300], snippet[:5000], country, published, metadata))
    return output


def sitemap_links(xml, site_url, limit=30):
    from xml.etree import ElementTree as ET
    if '<!DOCTYPE' in xml.upper() or '<!ENTITY' in xml.upper():
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    if root.tag.rsplit('}', 1)[-1] != 'urlset':
        return []  # No recursive unbounded sitemap indexes.
    candidates = []
    for el in root.iter():
        if el.tag.rsplit('}', 1)[-1] != 'loc':
            continue
        target = (el.text or '').strip()
        if domain_of(target) != domain_of(site_url) or not target.startswith(('http://', 'https://')):
            continue
        score = sum(w in target.casefold() for w in ('contact', 'about', 'company', 'catalog', 'product', 'kontakt', 'контакт'))
        if score:
            candidates.append((score, target))
    return list(dict.fromkeys(v for _, v in sorted(candidates, reverse=True)))[:limit]


def external_links(html, url, limit=10, *, publication=False):
    """Potential organization links in public articles/directories, not official claims."""
    soup = BeautifulSoup(html, 'html.parser')
    for item in soup.select('nav, footer, aside, sup, .references, .reflist, [role="navigation"], [role="doc-bibliography"]'):
        item.decompose()
    if publication:
        soup = soup.find('article') or soup.find('main') or soup
    encyclopedia = domain_of(url).endswith('.wikipedia.org')
    output = []
    for a in soup.find_all('a', href=True):
        if encyclopedia and not (
                a.find_parent(class_='infobox') and 'url' in a.get('class', ())
                or re.search(r'официальн\w*\s+(?:веб[- ]?)?сайт|official\s+(?:web\s*site|site)',
                             a.get_text(' ', strip=True), re.I)):
            continue
        target = urljoin(url, str(a['href'])).split('#')[0]
        if target.startswith(('https://', 'http://')) and domain_of(target) != domain_of(url) and not is_directory(target):
            if not any(domain_of(target).endswith(d) for d in ('facebook.com', 't.me', 'vk.com', 'youtube.com', 'twitter.com', 'instagram.com', 'wikimedia.org')):
                output.append(target)
    return list(dict.fromkeys(output))[:limit]


def mentioned_organizations(text):
    """Company names explicitly marked by a legal form or an editorial attribution."""
    names = re.findall(
        r'\b(?i:ООО|АО|ПАО|ОАО|ТОО|компания|сеть|дистрибьютор|производитель)\s+[«„"]([^»“"\n]{3,80})[»“"]'
        r'|(?<![\w-])([A-Z][\w&.-]+(?:\s+[A-Z][\w&.-]+){0,4}\s+(?:GmbH|Ltd|Inc|LLC|SAS|PLC|S\.A\.))(?!\w)',
        text)
    return list(dict.fromkeys(' '.join((left or right).split()) for left, right in names))[:5]


def _evidence_text(parts):
    """Preserve email addresses split by inline markup and space other words."""
    raw = ''.join(parts)
    emails = iter(EMAIL_RE.finditer(raw))
    email = next(emails, None)
    output, offset = [], 0
    for part in parts:
        while email and email.end() <= offset:
            email = next(emails, None)
        if output and not (email and email.start() < offset < email.end()):
            output.append(' ')
        output.append(part)
        offset += len(part)
    return ''.join(output)


def _evidence_label(block, root, labels):
    current = block
    visited = []
    label = ''
    while current and current is not root and current.name not in HEADINGS:
        identity = id(current)
        if identity in labels:
            label = labels[identity]
            break
        visited.append(identity)
        previous = current.previous_sibling
        while previous is not None:
            if isinstance(previous, NavigableString) and not previous.strip():
                previous = previous.previous_sibling
                continue
            if getattr(previous, 'name', None) in HEADINGS | {'div', 'dt', 'p'}:
                parts = []
                remaining = 120
                for part in previous.stripped_strings:
                    remaining -= len(part) + bool(parts)
                    if remaining < 0:
                        break
                    parts.append(part)
                if remaining >= 0:
                    plausible = ' '.join(parts)
                    if (not INN_RE.search(plausible) and not EMAIL_RE.search(plausible)
                            and (LEGAL_PARTY_RE.search(plausible) or FOOTER_CONTACT_PARTY_RE.search(plausible))):
                        label = plausible
            break
        if label:
            break
        current = current.parent
    labels.update(dict.fromkeys(visited, label))
    return label


def _html_contexts(root):
    """Track enclosing blocks in one traversal, including malformed HTML."""
    def context(tag, parent):
        listing, paragraph, evidence, footer, scope = parent
        return (tag if tag.name in LISTS else listing,
                tag if tag.name in TEXT_BLOCKS else paragraph,
                tag if tag.name in EVIDENCE_BLOCKS else evidence,
                footer or tag.name == 'footer',
                tag if tag.has_attr('itemscope') else scope)

    start = (None, None, None, False, None)
    for ancestor in reversed(list(root.parents)):
        start = context(ancestor, start)
    stack = [(root, context(root, start))]
    for node in root.descendants:
        while stack[-1][0] is not node.parent:
            stack.pop()
        enclosing = stack[-1][1]
        if isinstance(node, Tag):
            stack.append((node, context(node, enclosing)))
        yield node, enclosing


def _evidence_blocks(soup):
    """Keep contacts and identifiers with their enclosing HTML text, including link targets."""
    blocks = {}
    labels = {}
    for node, (_, _, block, footer, scope) in _html_contexts(soup):
        kind, value = 'text', ''
        if type(node) is NavigableString:
            value = str(node)
        elif node.name in ('br', 'hr'):
            value = ' '
        elif node.name == 'a':
            href = str(node.get('href', '')).strip()
            if href.lower().startswith('mailto:'):
                kind, value = 'email', unquote(href[7:].split('?')[0])
            elif href.lower().startswith('tel:'):
                kind, value = 'phone', href[4:]
        if not value and getattr(node, 'attrs', None):
            prop = str(node.get('itemprop') or node.get('property') or node.get('name') or '').casefold()
            if (prop in ('email', 'telephone', 'business:contact_data:email', 'business:contact_data:phone_number')
                    and (not scope or re.search(r'(?:Organization|Business|Store|ContactPoint|Restaurant|Hotel)\b',
                                                str(scope.get('itemtype', ''))))):
                kind = 'email' if prop.endswith('email') else 'phone'
                value = str(node.get('content') or node.get('href') or '').removeprefix('mailto:').removeprefix('tel:')
        if value:
            inside_footer = block is not None and footer
            parts = blocks.setdefault(id(block), (block, inside_footer, []))[2]
            if kind != 'text':
                label = node.get_text(' ', strip=True)
                if label:
                    parts.append(('text', label))
            parts.append((kind, value))
    for block, footer, parts in blocks.values():
        label = _evidence_label(block, soup, labels)
        if label:
            parts.insert(0, ('text', label + ' '))
        yield footer, parts


def _visible_text(soup):
    parts, previous = [], None
    length = 0
    for node, (listing, paragraph, _, _, _) in _html_contexts(soup):
        if type(node) not in soup.MAIN_CONTENT_STRING_TYPES:
            continue
        value = node.strip()
        if not value:
            continue
        # Keep a list under its heading as one evidence unit. Inline formatting
        # within a paragraph or list must not break an ordinary product phrase.
        block = listing or paragraph
        if parts:
            parts.append(' ' if block is previous else '\n')
            length += 1
        parts.append(value)
        length += len(value)
        if length >= 100000:
            break
        previous = block
    return ''.join(parts)[:100000]


def legal_id_roles(text):
    """Return the identifiers described as this site's and those of named third-party roles."""
    own, other = set(), set()
    role = None
    markers = iter(LEGAL_PARTY_RE.finditer(text))
    marker = next(markers, None)
    for match in INN_RE.finditer(text):
        while marker and marker.end() <= match.start():
            role, marker = marker.lastgroup, next(markers, None)
        (other if role == 'other' else own).add(match[1])
    return own, other


def _page_contacts_and_legal_ids(soup, country, site_domain, qualified_only=False):
    emails, phone_values, developer_emails, excluded_emails, own_ids, other_ids = (set() for _ in range(6))
    for footer, parts in _evidence_blocks(soup):
        context = ' '.join(value for kind, value in parts if kind == 'text')
        own, other = legal_id_roles(context)
        own_ids.update(own)
        other_ids.update(other)
        # Keep unrelated contacts outside the credit. A page can list both
        # its own mailbox and that of the developer in the same footer.
        contact_roles = FOOTER_CONTACT_PARTY_RE if footer else CONTACT_PARTY_RE
        role, snippets, own_tel = '', {key: [] for key in ('', 'own', 'developer', 'other')}, []
        for kind, group in groupby(parts, key=lambda item: item[0]):
            values = [value for _, value in group]
            if kind == 'text':
                text = _evidence_text(values)
                start = 0
                for marker in contact_roles.finditer(text):
                    snippets[role].append(text[start:marker.start()])
                    role, start = marker.lastgroup, marker.end()
                snippets[role].append(text[start:])
            elif kind == 'email':
                snippets[role].extend(values)
            elif role in ('', 'own'):
                own_tel.extend(values)
        unlabelled = emails_in(' '.join(snippets['']))
        emails.update(emails_in(' '.join(snippets['own'])))
        for email in unlabelled:
            host = email.rsplit('@', 1)[-1]
            same_site = host == site_domain or host.endswith('.' + site_domain)
            # Unlabelled same-site mail is kept. Off-domain unlabelled mail stays a
            # candidate until a developer/payment role marks it third-party; a later
            # crawl can then retire it after the role becomes explicit.
            if qualified_only and not same_site:
                excluded_emails.add(email)
            else:
                emails.add(email)
        developer_emails.update(emails_in(' '.join(snippets['developer'])))
        excluded_emails.update(emails_in(' '.join(snippets['other'])))
        own_text = ' '.join(snippets[''] + snippets['own'])
        # Keep raw candidates: the organisation's country is resolved later and
        # may differ from the search result's country.
        phone_values.update(own_tel)
        phone_values.update(phones_in(own_text, country))
    phones = {value for raw in phone_values if (value := phone_normalize(raw, country))}
    own_emails = emails - developer_emails - excluded_emails
    return (sorted(own_emails), sorted(phones), sorted(phone_values), sorted(developer_emails - own_emails),
            sorted((excluded_emails | developer_emails) - own_emails), sorted(own_ids), sorted(other_ids - own_ids))


def _record_values(value):
    return value if isinstance(value, list) else [value]


def _record_text(value):
    return ' '.join(value.split())[:400] if isinstance(value, str) else ''


def _schema_types(entry):
    return [re.split(r'[/#:]', kind)[-1] for kind in _record_values(entry.get('@type'))
            if isinstance(kind, str)]


def _structured_records(soup):
    """Walk declared entities in a bounded portion of the page's JSON-LD."""
    records = []
    for tag in soup.find_all('script', attrs={'type': 'application/ld+json'}, limit=20):
        try:
            pending = [(entry, '') for entry in _record_values(json.loads(tag.string or tag.get_text()))[:100]]
        except (ValueError, TypeError, RecursionError):
            continue
        for index in range(100):
            if index >= len(pending):
                break
            entry, parent = pending[index]
            if not isinstance(entry, dict):
                continue
            records.append((entry, parent))
            for key in ('@graph', 'mainEntity', 'mainEntityOfPage', 'itemListElement', 'item', 'hasVariant'):
                pending.extend((child, parent) for child in _record_values(entry.get(key))[:30] if isinstance(child, dict))
            name = _record_text(entry.get('name'))
            for key in ('department', 'subOrganization', 'location'):
                pending.extend((child, name or parent) for child in _record_values(entry.get(key))[:30] if isinstance(child, dict))
    return records


def _referenced_entity(value, by_id):
    if isinstance(value, str):
        return by_id.get(value, {})
    if isinstance(value, dict):
        reference = value.get('@id')
        if isinstance(reference, str) and reference in by_id:
            return {**by_id[reference], **value}
        return value
    return {}


def _record_urls(values, url):
    for raw in values:
        value = _record_text(raw)
        if not value or value.startswith(('#', '_:')):
            continue
        try:
            absolute = urljoin(url, value)
            parsed = urlsplit(absolute)
            if parsed.scheme in ('http', 'https') and parsed.hostname:
                yield absolute
        except ValueError:
            continue


def _microdata_organizations(soup):
    """Read organization scopes without borrowing properties from nested entities."""
    records = []
    for scope in soup.find_all(attrs={'itemscope': True}, limit=80):
        kind = re.split(r'[/#]', str(scope.get('itemtype', '')))[-1]
        if not (kind in ('Organization', 'Corporation', 'LocalBusiness', 'Restaurant', 'Hotel', 'CafeOrCoffeeShop')
                or kind.endswith(('Store', 'Business', 'Organization'))):
            continue
        entry = {'@type': kind}
        for field in scope.find_all(attrs={'itemprop': True}, limit=120):
            if field.find_parent(attrs={'itemscope': True}) is not scope:
                continue
            prop = str(field['itemprop'])
            if prop in ('name', 'email', 'telephone', 'url', 'description', 'address'):
                value = str(field.get('content') or field.get('href') or field.get_text(' ', strip=True))
                entry.setdefault(prop, []).append(value)
        for prop in ('name', 'url', 'description', 'address'):
            if prop in entry:
                entry[prop] = entry[prop][0]
        parent = scope.find_parent(attrs={'itemscope': True})
        parent_name = ''
        if parent and scope.get('itemprop') in ('department', 'subOrganization', 'location'):
            label = parent.find(attrs={'itemprop': 'name'})
            if label:
                parent_name = str(label.get('content') or label.get_text(' ', strip=True))
        records.append((entry, parent_name))
    return records


def _hydrated_organizations(soup, url, page_name):
    """Read bounded JSON state, never execute scripts or collect arbitrary user data."""
    if is_directory(url):
        return []
    pending, records = [], []
    wrappers = {'props', 'pageProps', 'data', 'state', 'initialState', 'page', 'site', 'settings', 'global'}
    owners = {'company', 'organization', 'organisation', 'contact', 'contacts', 'contactInfo'}
    children = {'branches', 'departments', 'locations', 'department', 'subOrganization'}
    for tag in soup.find_all('script', limit=60):
        text = tag.string or tag.get_text()
        if not text or len(text) > 512000:
            continue
        if tag.get('type') != 'application/json' and tag.get('id') not in ('__NEXT_DATA__', '__INITIAL_STATE__'):
            match = re.fullmatch(r'\s*(?:window\.)?__(?:INITIAL_STATE|PRELOADED_STATE)__\s*=\s*([\s\S]+?)\s*;?\s*', text)
            if not match:
                continue
            text = match[1].rstrip(';').strip()
        try:
            pending.append((json.loads(text), '', '', 0))
        except (ValueError, TypeError, RecursionError):
            continue
    for index in range(200):
        if index >= len(pending):
            break
        entry, key, parent, depth = pending[index]
        if depth > 8:
            continue
        if isinstance(entry, list):
            pending.extend((value, key, parent, depth + 1) for value in entry[:30] if isinstance(value, dict))
            continue
        if not isinstance(entry, dict):
            continue
        name = _record_text(entry.get('name') or entry.get('companyName'))
        website = _record_text(entry.get('url') or entry.get('website'))
        if website:
            website = next(_record_urls([website], url), '')
            if not website:
                continue
        emails = [value for field in ('email', 'emails') for value in _record_values(entry.get(field)) if isinstance(value, str)]
        has_local_email = any(domain_of('https://' + email.rsplit('@', 1)[-1]) == domain_of(url)
                              for value in emails for email in emails_in(value))
        local_url = bool(website and domain_of(urljoin(url, website)) == domain_of(url))
        if key in children and website and not local_url:
            continue
        matching_name = bool(name and name.casefold() == page_name.casefold())
        branch = (key in children and bool(parent) and bool(name or entry.get('address'))
                  and (not website or local_url))
        unnamed_contact = has_local_email and not website and (not name or not page_name)
        valid = branch or (key in owners and (matching_name or local_url or unnamed_contact))
        if valid:
            name = name or (str(entry.get('address'))[:160] if branch else page_name or domain_of(url))
            contacts = [entry]
            for field in ('contacts', 'contact', 'contactInfo', 'contactPoint'):
                contacts.extend(value for value in _record_values(entry.get(field))[:30] if isinstance(value, dict))
            points = []
            for point in contacts:
                role = _record_text(point.get('contactType') or point.get('role'))
                point_url = _record_text(point.get('url') or point.get('website'))
                if re.search(r'\b(?:developer|partner|vendor|payment|разработчик\w*|партн[её]р\w*|подрядчик\w*)\b', role, re.I):
                    continue
                if point_url and domain_of(next(_record_urls([point_url], url), '')) != domain_of(url):
                    continue
                points.append({'contactType': role,
                    'email': [value for field in ('email', 'emails') for value in _record_values(point.get(field))[:30]],
                    'telephone': [value for field in ('telephone', 'phone', 'phones') for value in _record_values(point.get(field))[:30]]})
            records.append(({'@type': 'Organization', 'name': name, 'url': website or url,
                             'address': entry.get('address'), 'contactPoint': points}, parent if branch else ''))
        next_parent = name if valid else parent
        for child_key, value in entry.items():
            if child_key in wrappers | children | (owners if not valid else set()) and isinstance(value, (dict, list)):
                pending.append((value, child_key, next_parent, depth + 1))
    return records


def _organization_records(entries, url, country):
    records = []
    by_id = {entry['@id']: entry for entry, _ in entries
             if isinstance(entry.get('@id'), str) and len(entry) > 1}
    parent_names = {}
    for entry, _ in entries:
        if name := _record_text(entry.get('name')):
            for key in ('department', 'subOrganization', 'location'):
                for child in _record_values(entry.get(key))[:30]:
                    reference = child.get('@id') if isinstance(child, dict) else child
                    if isinstance(reference, str) and reference in by_id:
                        parent_names.setdefault(reference, name)
    for entry, parent in entries:
        kinds = _schema_types(entry)
        if not any(kind in ('Organization', 'Corporation', 'LocalBusiness', 'Store', 'Restaurant',
                            'CafeOrCoffeeShop', 'Hotel')
                   or kind.endswith(('Store', 'Business', 'Organization')) for kind in kinds):
            continue
        name = _record_text(entry.get('name'))
        if not name:
            continue
        address = entry.get('address')
        region = ''
        address_country = ''
        if isinstance(address, dict):
            region = _record_text(address.get('addressLocality')) or _record_text(address.get('addressRegion'))
            nation = address.get('addressCountry')
            address_country = _record_text(nation.get('name') if isinstance(nation, dict) else nation)
            address = ', '.join(dict.fromkeys(filter(None, (region, _record_text(address.get('streetAddress'))))))
        else:
            address = _record_text(address)
        reference = _referenced_entity(entry.get('parentOrganization') or entry.get('branchOf'), by_id)
        parent = _record_text(reference.get('name')) or parent
        if not parent and isinstance(entry.get('@id'), str):
            parent = parent_names.get(entry['@id'], '')
        points = [entry]
        for value in _record_values(entry.get('contactPoint'))[:30]:
            point = _referenced_entity(value, by_id)
            role = _record_text(point.get('contactType'))
            if not re.search(r'\b(?:web(?:site)?\s+(?:design|developer)|payment\s+(?:processor|provider)|'
                             r'(?:контакт\w*|почта)\s+(?:партн[её]р|подрядчик)\w*|разработчик\w*\s+сайт\w*)\b', role, re.I):
                points.append(point)
        emails = {email for point in points for value in _record_values(point.get('email'))[:30]
                  for email in emails_in(_record_text(value))}
        phone_values = {_record_text(value) for point in points
                        for value in _record_values(point.get('telephone'))[:30] if isinstance(value, str)}
        phone_values = {raw for raw in phone_values if phone_normalize(raw, country)}
        phones = {phone_normalize(raw, country) for raw in phone_values}
        declared_urls = list(_record_urls(_record_values(entry.get('url')), url))
        website = next(iter(declared_urls or _record_urls(_record_values(entry.get('@id')), url)), '')
        # sameAs can point to social profiles, and does not establish a second owner.
        links = declared_urls + list(_record_urls(_record_values(entry.get('sameAs')), url))
        records.append({'name': name, 'parent': parent, 'address': address, 'region': region,
                        'address_country': address_country,
                        'branch_name': name if parent else '', 'emails': sorted(emails),
                        'phones': sorted(phones), 'phone_values': sorted(phone_values), 'urls': links,
                        'description': _record_text(entry.get('description')), 'types': kinds,
                        'site_relation': ('local' if domain_of(website) == domain_of(url) else 'external') if website else ''})
    return records


def _page_products(soup, entries):
    products = {}
    for entry, _ in entries:
        if {'Product', 'ProductGroup'}.intersection(_schema_types(entry)):
            name = _record_text(entry.get('name'))
            if name:
                description = _record_text(entry.get('description'))
                if '<' in description:
                    description = BeautifulSoup(description, 'html.parser').get_text(' ', strip=True)
                products[name] = products.get(name) or description
    for item in soup.find_all(attrs={'itemtype': re.compile(r'https?://schema\.org/(?:Product|ProductGroup)\b')},
                              limit=40):
        fields = {}
        for key in ('name', 'description'):
            field = item.find(attrs={'itemprop': key})
            if field is not None and field.find_parent(attrs={'itemscope': True}) is item:
                fields[key] = _record_text(field.get('content') or field.get_text(' ', strip=True))
        if name := fields.get('name'):
            products[name] = products.get(name) or fields.get('description', '')
    for card in soup.find_all(attrs={'data-product-name': True}, limit=40):
        name = _record_text(card.get('data-product-name'))
        if name:
            products.setdefault(name, card.get_text(' ', strip=True)[:500])
    if soup.find('meta', attrs={'property': 'og:type', 'content': re.compile(r'^product(?::|$)', re.I)}):
        heading = soup.find('h1')
        if heading:
            products.setdefault(heading.get_text(' ', strip=True), '')
    return [{'name': name, 'description': description} for name, description in products.items()
            if len(name) <= 160][:40]


def _listed_product_offer(heading, entries, url, owner):
    """Find a priced product listed on the shop's own detail page."""
    page_path = urlsplit(url).path.rstrip('/')
    if not heading or not owner or not page_path:
        return None

    def own_detail(value):
        return any(domain_of(target) == domain_of(url) and urlsplit(target).path.rstrip('/') == page_path
                   for target in _record_urls(_record_values(value), url))

    for product, _ in entries:
        if ('Product' not in _schema_types(product) or not own_detail(product.get('url'))
                or _record_text(product.get('name')).casefold() != heading.casefold()):
            continue
        brand = product.get('brand')
        brand = _record_text(brand.get('name') if isinstance(brand, dict) else brand)
        for offer in _record_values(product.get('offers'))[:30]:
            if not isinstance(offer, dict) or 'Offer' not in _schema_types(offer) or not own_detail(offer.get('url')):
                continue
            seller = offer.get('seller') or product.get('seller')
            if seller and (not isinstance(seller, dict) or _record_text(seller.get('name')).casefold() != owner.casefold()
                           or any(domain_of(link) != domain_of(url)
                                  for link in _record_urls(_record_values(seller.get('url')), url))):
                continue
            price = str(offer.get('price', ''))
            currency = _record_text(offer.get('priceCurrency'))
            availability = re.split(r'[/#:]', _record_text(offer.get('availability')))[-1]
            if (availability != 'Discontinued' and re.fullmatch(r'[A-Z]{3}', currency)
                    and re.fullmatch(r'\d{1,15}(?:\.\d{1,6})?', price) and float(price) > 0):
                return {'name': heading, 'brand': brand, 'availability': availability}
    return None


def _branch_blocks(soup, site_domain, country):
    """Read explicit branch sections with their own location and contacts."""
    branches = []
    for block in soup.find_all(('article', 'section', 'div', 'li')):
        if block.attrs is None:
            continue  # A previously extracted branch contained this element.
        marker = ' '.join([str(block.get('id', '')), *block.get('class', [])])
        heading = block.find(('h2', 'h3', 'h4', 'h5'), recursive=False)
        title = heading.get_text(' ', strip=True) if heading else ''
        if not (re.search(r'(?:^|[\s_-])(?:branch|filial)(?:$|[\s_-])', marker, re.I)
                or re.match(r'^(?:филиал|отделение)\b', title, re.I)):
            continue
        address_node = block.find('address') or block.find(attrs={'itemprop': 'streetAddress'})
        address = address_node.get_text(' ', strip=True) if address_node else _record_text(block.get('data-address'))
        region_node = block.find(attrs={'itemprop': 'addressLocality'})
        region = region_node.get_text(' ', strip=True) if region_node else _record_text(block.get('data-city'))
        title = title or _record_text(block.get('data-branch'))
        if not (address or region or title) or block.find(('article', 'section', 'div', 'li'), class_=re.compile(r'\bbranch\b')):
            continue
        emails, phones, *_ = _page_contacts_and_legal_ids(block, country, site_domain)
        branches.append({'name': title, 'branch_name': title or region or address, 'address': address, 'region': region,
                         'emails': emails, 'phones': phones, 'description': _visible_text(block),
                         'urls': [], 'types': []})
        block.decompose()
    return branches


def parse_market_page(html, url):
    from .market import article_body
    soup = BeautifulSoup(html, 'html.parser')
    records = _structured_records(soup)
    products = _page_products(soup, records)
    heading = soup.find('h1') or soup.title
    title = heading.get_text(' ', strip=True)[:300] if heading else ''
    date = (soup.find('meta', attrs={'property': 'article:published_time'}) or
            soup.find(attrs={'itemprop': 'datePublished'}) or
            soup.find('time', attrs={'itemprop': 'dateCreated', 'datetime': True}))
    if date is None and domain_of(url) == 'oilgas.gov.tm':
        date = soup.select_one('.og-single-article-meta-row .og-side-meta')
    published = (date.get('content') or date.get('datetime') or date.get_text(' ', strip=True)) if date else ''
    if not published:
        published = next((entry['datePublished'] for entry, _ in records
                          if isinstance(entry.get('datePublished'), str) and
                          {'Article', 'NewsArticle', 'BlogPosting'}.intersection(_schema_types(entry))), '')
    text = article_body(soup)
    return {'url': url, 'title': title, 'text': text, 'market_text': text, 'products': products,
            'published_at': published}


def parse_page(html, url, country=''):
    soup = BeautifulSoup(html, 'html.parser')
    site_domain = domain_of(url)
    structured = _structured_records(soup)
    products = _page_products(soup, structured)
    title = soup.title.get_text(' ', strip=True)[:250] if soup.title else ''
    og = soup.find('meta', attrs={'property': 'og:site_name'})
    names = [_record_text(og.get('content')) if og else '', *re.split(r'\s[|—–]\s', title)]
    page_name = next((part.strip()[:180] for part in names
                      if part.strip() and not _NAVIGATION_TITLE.fullmatch(part.strip())), '')
    structured += _microdata_organizations(soup) + _hydrated_organizations(soup, url, page_name)
    records = _organization_records(structured, url, country)
    roots = [entry for entry in records if not entry['parent'] and entry['site_relation'] != 'external']
    primary = next((entry for entry in roots if entry['name'].casefold() == page_name.casefold()), None)
    if primary is None:
        primary = next((entry for entry in roots if entry['site_relation'] == 'local'), None)
    if primary is None:
        if roots and len({entry['name'].casefold() for entry in roots}) == 1:
            primary = next((entry for entry in roots if not entry['address']), roots[0])
    published = soup.find('meta', attrs={'property': 'article:published_time'}) or soup.find(attrs={'itemprop': 'datePublished'})
    published_at = (published.get('content') or published.get('datetime') or published.get_text(strip=True)) if published else ''
    og_type = soup.find('meta', property='og:type')
    parsed_url = urlsplit(url)
    publication_path = bool(_PUBLICATION_PATH.search(parsed_url.path) and (
        len(parsed_url.path.strip('/').split('/')) > 1 or parsed_url.query))
    # CMS templates also mark home and corporate profile pages as dated articles.
    # A news path or an explicit editorial record still identifies a publication.
    corporate_page = (not parsed_url.path.strip('/') and not parsed_url.query or (
        primary is not None and primary['name'].casefold() == (soup.h1.get_text(' ', strip=True).casefold()
                                                              if soup.h1 else title.casefold())))
    explicit_article = any({'NewsArticle', 'BlogPosting'}.intersection(_schema_types(entry))
                           for entry, _ in structured)
    generic_article = published_at or (og_type and str(og_type.get('content', '')).casefold() in ('article', 'news'))
    publication = bool(publication_path or explicit_article or (generic_article and not corporate_page))
    organization_name = (primary['name'] if primary else '') or page_name
    own_product = None
    if primary and primary['site_relation'] == 'local' and not publication and not is_directory(url) and not is_marketplace(url):
        heading = _record_text(soup.h1.get_text(' ', strip=True)) if soup.h1 else ''
        own_product = _listed_product_offer(heading, structured, url, organization_name)
    links, named_links = [], {}
    for link in soup.find_all('a', href=True):
        href = str(link['href']).strip()
        if href and not href.lower().startswith(('#', 'javascript:', 'data:', 'mailto:', 'tel:')):
            try:
                absolute = urljoin(url, href)
                same_site = domain_of(absolute) == site_domain
            except ValueError:
                continue
            if absolute.startswith(('https://', 'http://')) and len(absolute) < 2048:
                label = link.get_text(' ', strip=True)
                target = absolute.split('#')[0]
                if same_site and label and len(named_links) < 200:
                    named_links.setdefault(target, label[:180])
                score = sum(word in (href + ' ' + label).casefold() for word in (
                    'contact', 'kontakt', 'контакт', 'about', 'компани', 'каталог', 'catalog', 'услуг', 'service',
                    'impressum', 'unternehmen', 'assortiment', 'produits', 'productos', 'produkte',
                    'stores', 'filialen', 'standorte', 'magasins', 'адреса магазинов',
                    'проект', 'project', 'филиал', 'branch', 'адрес', 'locations'))
                if score and (same_site or re.search(r'контакт|филиал|адрес|contact|branch', label, re.I)):
                    links.append((score, target))
    # The HTML fallback can contain official mailto/tel links without JS.
    for tag in soup(['script', 'style', 'iframe', 'svg']):
        tag.decompose()
    text = _visible_text(soup)
    if not organization_name or _NAVIGATION_TITLE.fullmatch(organization_name):
        legal_names = {match[1].casefold(): match[0] for match in _LEGAL_NAME.finditer(text)}
        organization_name = next(iter(legal_names.values())) if len(legal_names) == 1 and not publication else site_domain
    branches = _branch_blocks(soup, site_domain, country)
    emails, phones, phone_values, developer_emails, excluded_emails, legal_ids, external_legal_ids = (
        _page_contacts_and_legal_ids(soup, country, site_domain))
    owner_name = organization_name.casefold()
    local_records = [entry for entry in records if entry is not primary and
                     ((entry['parent'] and entry['parent'].casefold() == owner_name) or
                      (entry['site_relation'] != 'external' and entry['address']
                       and entry['name'].casefold() == owner_name))]
    owner_records = [entry for entry in records if entry is primary or
                     (entry not in local_records and entry['site_relation'] != 'external'
                      and not entry['parent'] and entry['name'].casefold() == owner_name)]
    external_records = [entry for entry in records if entry not in local_records and entry not in owner_records]
    branches.extend(dict(entry, branch_name=entry['branch_name'] or entry['region'] or entry['address']) for entry in local_records)
    for branch in branches:
        branch['parent'] = branch.get('parent') or organization_name
    # Structured branch and third-party contacts can be repeated in the
    # visible markup. Keep an explicitly shared contact if the owner lists it.
    separated = local_records + external_records
    separated_emails = {value for entry in separated for value in entry['emails']}
    separated_phones = {value for entry in separated for value in entry['phones']}
    owner_emails = {value for entry in owner_records for value in entry['emails']} if not is_directory(url) else set()
    owner_phone_values = {value for entry in owner_records for value in entry['phone_values']} if not is_directory(url) else set()
    excluded_emails = sorted(set(excluded_emails) | (separated_emails - owner_emails))
    emails = sorted(((set(emails) - separated_emails) | owner_emails) - set(excluded_emails))
    phone_values = sorted({raw for raw in phone_values if phone_normalize(raw, country) not in separated_phones}
                          | owner_phone_values)
    phones = sorted({phone_normalize(raw, country) for raw in phone_values})
    return {'url': url, 'title': title, 'name': organization_name, 'text': text, 'published_at': published_at,
            'publication': publication, 'organization_country': primary['address_country'] if primary else '',
            'emails': emails, 'phones': phones, 'phone_values': phone_values, 'developer_emails': developer_emails,
            'excluded_emails': excluded_emails, 'organizations': records, 'branches': branches, 'products': products,
            'own_product_offer': own_product,
            'organization_text': _visible_text(soup),
            'legal_id': legal_ids[0] if country == 'Россия' and len(legal_ids) == 1 else '',
            'legal_ids': legal_ids, 'external_legal_ids': external_legal_ids,
            'named_links': list(named_links.items()),
            'links': list(dict.fromkeys(item[1] for item in sorted(links, reverse=True)))[:40]}
