"""Public discovery starting points; never evidence of demand or company fit.

Only published HTTP(S) links are followed, using the existing SafeFetcher
(robots, public IP validation and TLS). No authenticated interfaces are used.
"""
import re
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

# Published portals, not a promise that an individual request succeeds.
PUBLIC_SEEDS = {
    'procurement': {
        'Россия': ('https://zakupki.gov.ru/',),
        'Казахстан': ('https://procurement.gov.kz/', 'https://goszakup.gov.kz/ru/'),
        'Кыргызстан': ('https://zakupki.gov.kg/popp/?lang=ru',),
        'Беларусь': ('https://goszakupki.by/', 'https://zakupki.butb.by/'),
    },
    'catalog': {
        'Россия': ('https://gisp.gov.ru/goods/',),
        'Казахстан': ('https://qazindustry.gov.kz/v2/ru/ktp-register',),
        'Кыргызстан': ('https://export.gov.kg/index.php/ru/for-importers/exporters',),
    },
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
_DOCUMENT = re.compile(r'\.(?:pdf|zip|rar|exe|docx?|xlsx?|png|jpe?g|svg|css|js|mp4)(?:$|\?)', re.I)


def source_urls(name, countries=None, configured=()):
    mapping = PUBLIC_SEEDS.get(name, {})
    scope = mapping if countries is None else countries
    values = [url for url in configured if isinstance(url, str) and _origin(url)] if isinstance(configured, (list, tuple)) else []
    values.extend(url for country in scope for url in mapping.get(country, ()))
    return list(dict.fromkeys(values))


def public_source_host(url, configured=()):
    origin = _origin(url)
    if not origin:
        return False
    host = origin[1].removeprefix('www.')
    seeds = [seed for mapping in PUBLIC_SEEDS.values() for urls in mapping.values() for seed in urls]
    seeds.extend(seed for seed in configured if isinstance(seed, str) and _origin(seed))
    return any(host == urlsplit(seed).hostname.removeprefix('www.') for seed in seeds)


def navigation_links(html, page_url, limit=40):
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
        label = ' '.join(node.get_text(' ', strip=True).split())[:240]
        if not _LISTING.search(label + ' ' + target.path):
            continue
        result.setdefault(url, label)
        if len(result) >= limit:
            break
    return [{'url': url, 'label': label} for url, label in result.items()]


def select_navigation(links, query='', limit=8):
    """Prefer relevant titles, retain a small exploration budget for new pages."""
    terms = [word for word in re.findall(r'[^\W\d_]+', str(query).casefold()) if len(word) >= 4]
    def relevance(item):
        label = str(item.get('label', '')).casefold()
        return sum(word in label or (len(word) >= 5 and word[:-2] in label) for word in terms)
    candidates = [item for item in links if isinstance(item, dict) and _origin(item.get('url', ''))]
    return sorted(candidates, key=relevance, reverse=True)[:max(0, limit)]
