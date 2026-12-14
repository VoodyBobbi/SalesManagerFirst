"""Research orchestration: bounded requests, persistent queues and real evidence."""
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from weakref import WeakValueDictionary

from .extraction import (discover_feed_links, domain_of, emails_in, is_directory, is_marketplace, legal_id_roles,
                         marketplace_seller_hint, mentioned_organizations, parse_market_page, parse_page,
                         phone_normalize, external_links, sitemap_links)
from .normalization import (CATEGORIES, COUNTRIES, PRODUCTS, buyer_application_key, buyer_application_query,
                            buyer_segments, clean_text,
                            company_identity, company_identity_key, documented_buyer_applications,
                            matches_product, normalize_product,
                            market_product_candidates, market_product_kind, organization_key,
                            product_candidates, unresolved_product_candidates, validate_product_name)
from sales_manager.core.contacts import email_purpose, normalize_email
from sales_manager.core.diagnostics import log_exception, log_market, log_transport
from .providers import (ANONYMOUS_KEYED_PROVIDERS, ExaProvider, FirecrawlProvider, GDELTProvider, OverpassProvider,
                        InvalidResponseError, LocalCapacityError, ProviderError, QuotaError, SearchResult, TransientProviderError, WikidataProvider, json_http,
                        TavilyProvider, SerperProvider, JinaProvider, MediaWikiProvider, RSSProvider, UncertainDispatchError,
                        KEYED_PROVIDERS, NoSourcesError, MissingKeyError, InvalidKeyError, PublicPagesProvider,
                        ComtradeProvider, OVERPASS_ENDPOINTS, OVERPASS_HOSTS, RateLimitError, buyer_query_relevant, overpass_elements,
                        cancel_provider_http)
from .safe_http import FetchError, OriginPolicy, SafeFetcher, TransientFetchError, _bounded_call, validate_url
from .statistics import (STATISTICS_SOURCES, AnnualIndicator, ContractRegister, ExchangeRegister, PublishedSalesReport,
                         RetailIndexReport, STATISTICS_SNAPSHOT_PREFIXES, TradeWorkbookRegister, exchange_facts,
                         exchange_market_date, exchange_sessions, exchange_trades,
                         DISCOVERED_SNAPSHOT_DAYS, DiscoveredTable, discovered_table_facts, series_label,
                         verified_discovered_facts, statistics_candidates, statistics_facts,
                         statistics_kind, statistics_profile,
                         statistics_snapshot_current, statistics_snapshot_period,
                         trade_workbook_facts)
from .registry import ADAPTERS, market_source_names
from .demand_index import _evidence_key
from .localized_market import (localized_claims, local_product_name, localized_product_mentioned,
                               multilingual_market_hint)
from .public_sources import (industry_catalogs, source_urls, public_source_host, navigation_links,
                             published_company_sites, select_navigation, company_directory_documents,
                             company_sites_from_directory_pdf, research_page_address, statistics_links,
                             statistics_pdf_text, statistics_publisher_url)
from .reporting import (MARKET_COOLDOWN_EXHAUSTED, MARKET_COOLDOWN_REASONS,
                        coverage_message, market_source_lane, market_summary, source_coverage)
from .access import (PROOF_TTL, PROOF_VERSION, TAVILY_SEARCH_COST, credential_hash, free_access_allowed,
                     provider_access, reconcile_tavily_allowance, tavily_balance, verify_free_access)
from .geography import COUNTRY_CODES, COUNTRY_ENGLISH, COUNTRY_LANGUAGES, COUNTRY_NAMES, canonical_countries, saved_research_countries
from .market import COUNTRY_PATTERNS, SIGNAL, TRANSACTION, country_from, normalize_search_date
from .market import (MARKET_ACTIVITY_DAYS, MARKET_RULES_VERSION, _current_fact, article_text, event_key,
                     extract_observations, market_publication_possible, market_declines,
                     market_assessment_facts, market_assessment_key,
                     market_ranking, measurement_basis, reported_list_products, reported_sales_growth, current_market_fact,
                     market_fact_clause, SENTENCE_BOUNDARY)
from sales_manager.core.company_listing import visible_companies

def now():
    return datetime.now(timezone.utc).isoformat()

def _key(prefix, payload):
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return prefix + hashlib.sha256(raw.encode()).hexdigest()


def _market_url(url):
    parsed = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if not key.casefold().startswith('utm_') and key.casefold() not in ('fbclid', 'gclid', 'yclid')]
    return urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold(), parsed.path,
                       urlencode(sorted(query, key=lambda pair: pair[0])), ''))


class Paused(RuntimeError):
    pass


class MarketPassLimit(Paused):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


RSS_PAGE_BATCH = 24
MARKET_FEED_BATCH = 8
MARKET_INDEX_LIMIT = 28
MARKET_SOURCE_WORKERS = 3
MARKET_PASS_SECONDS = 300
BUYER_SITE_SECONDS = 24
SOURCE_PAUSE_RECOVERY_HOURS = 24
MARKET_PASS_REQUESTS = 800
# At most 32 catalog tasks per country (320 for all ten markets). Split
# expansion among offices so additional domains don't multiply a whole crawl.
STATISTICS_PORTAL_LIMIT = 4
STATISTICS_BRANCHES = {1: (4, 2, 1, 1), 2: (2, 2, 1, 1), 3: (1, 2, 1, 1), 4: (1, 2, 1, 1)}
MARKET_RESERVE_LIMIT = 12
MARKET_CONFIRMATION_LIMIT = 12
MARKET_RETRY_GRACE = 6
TASK_RETRY_LIMIT = 2
MARKET_ADAPTER_FAILURES = 3
MARKET_ADAPTER_BACKOFF = 60
ADAPTER_MAX_FAILURES = 5
MARKET_PAGE_CACHE = 'market-page:v4:'
MARKET_HINT = re.compile(r'\b(?:тендер\w*|торг(?:и|ах|ов)|заключ\w*\s+сделк\w*|реализован\w*)\b', re.I)
MARKET_INDEX_HINT = re.compile(
    r'товарооборот|потреблени\w*\s+продукт\w*|retail\s+trade\s+turnover|'
    r'pərakəndə\s+ticarət\s+dövriyyəsi|cifra\s+de\s+afaceri\s+în\s+comerțul\s+cu\s+amănuntul', re.I)
_PUBLICATION_QUANTITY = re.compile(r'\d+(?:[.,]\d+)?\s*(?:%|(?:тыс|млн|млрд|шт)\b)', re.I)
_QUANTIFIED_MARKET_HINT = re.compile(
    r'\d[\d.,\s]{0,20}(?:%|\b(?:тыс|млн|млрд|шт|тонн\w*|руб\w*|евро|доллар\w*|thousand|'
    r'million|billion|units|tonnes|percent|prozent|stück|millions?|millones?|milhões?)\b)', re.I)
_PROVIDER_HTTP_SLOTS = threading.BoundedSemaphore(MARKET_SOURCE_WORKERS)
_BUYER_HTTP_SLOTS = threading.BoundedSemaphore(8)
SOURCE_PROBE_WORKERS = 2
_PROBE_HTTP_SLOTS = threading.BoundedSemaphore(SOURCE_PROBE_WORKERS)
SOURCE_PROBE_SECONDS = 18
_TAVILY_ACCESS_LOCK = threading.RLock()
_TAVILY_DISPATCHES = Counter()
_TAVILY_ACCESS_CHECKS = set()
_GDELT_REQUEST_LOCK = threading.Lock()
_GDELT_REQUEST_CLOCK = {}


class _ProviderTraffic:
    """Share limits within a Store session. Reopening must revalidate robots.txt."""
    _guard = threading.Lock()
    _profiles = WeakValueDictionary()

    def __init__(self):
        self.origins = OriginPolicy()
        self.clock = {}
        self.locks = {}

    @classmethod
    def for_store(cls, store):
        key = id(store)
        with cls._guard:
            profile = cls._profiles.get(key)
            if profile is None:
                profile = cls._profiles[key] = cls()
            return profile

    @contextmanager
    def reserve(self, host, check):
        with self._guard:
            lock = self.locks.setdefault(host, threading.Lock())
        while not lock.acquire(timeout=.1):
            check()
        try:
            check()
            yield
        finally:
            lock.release()


def _saved_status(value):
    if not isinstance(value, dict):
        return {}
    deadline = value.get('retry_until', 0)
    if type(deadline) not in (float, int) or not 0 <= deadline < math.inf:
        return {**value, 'retry_until': 0}
    return value


_BUYER_ROLE_QUERIES = {
    'be': ('купіць', 'аптовы гандаль', 'закупкі'),
    'kk': ('сатып алу', 'көтерме сауда', 'өндіріс'),
    'hy': ('գնել', 'մեծածախ', 'գնումներ'),
    'az': ('almaq', 'topdansatış', 'satınalma'),
    'ky': ('сатып алуу', 'дүң соода', 'өндүрүш'),
    'ro': ('magazin', 'distribuitor', 'achiziții'),
    'tg': ('харидан', 'савдои яклухт', 'харид'),
    'tk': ('satyn almak', 'lomaý söwda', 'önümçilik'),
    'uz': ('sotib olish', 'ulgurji savdo', 'xarid'),
    'en': ('buy', 'distributor', 'procurement'),
}
_MARKET_DEMAND_TERMS = {
    'be': 'продажы аб’ём', 'kk': 'сатылым көлемі', 'hy': 'վաճառքի ծավալ',
    'az': 'satış həcmi', 'ky': 'сатуу көлөмү', 'ro': 'volumul vânzărilor',
    'tg': 'ҳаҷми фурӯш', 'tk': 'satuw möçberi', 'uz': 'sotuv hajmi',
}


def _market_confirmation_needed(market):
    if market.get('index') is None:
        return False
    if 'exact_corroborated' in market:
        return not market['exact_corroborated']
    publishers = market.get('exact_publishers', market.get('independent_publishers', 0))
    events = market.get('exact_events', market.get('independent_events'))
    return publishers <= 1 or (events is not None and events <= 1)


def current_demand_excerpt(product, text):
    """Keep reported current signals, excluding declines and speculative demand.

    A mixed or ambiguous clause is deliberately omitted rather than promoted
    into a positive trend. Publication evidence still remains labelled indirect.
    """
    demand = re.compile(r'спрос|продаж|потреблен|закуп|популяр|заказ', re.I)
    for sentence in re.split(SENTENCE_BOUNDARY, text, flags=re.I):
        if not demand.search(sentence):
            continue
        fragments = [sentence] if len(sentence) <= 1000 else [sentence[max(0, m.start() - 200):m.end() + 240] for m in demand.finditer(sentence)]
        for fragment in fragments:
            if not current_market_fact(fragment):
                continue
            fragment = market_fact_clause(fragment)
            if matches_product(product, fragment) or product in product_candidates(fragment):
                return ' '.join(fragment.split())[:650]
    return ''


class ResearchService:
    def __init__(self, store, secrets):
        self.store, self.secrets = store, secrets
        self._traffic = _ProviderTraffic.for_store(store)
        self.fetcher = SafeFetcher(policy=self._traffic.origins)
        self._lock = threading.Lock()
        self._request_lock = threading.RLock()
        self._cancel = threading.Event()
        self._requests = 0
        self._limit = 100
        self._provider_clock = self._traffic.clock
        self._overpass_retry_at = {}
        self._force_refresh = False
        self._directory_offices = {}
        self._responded = set()
        self._unavailable = set()
        self._operation = threading.local()
        self._market_deadline = None
        self._market_abort = False
        self.fetcher.cancel_check = self._check_cancelled
        self.fetcher.on_request = self._market_http_attempt

    def _market_http_attempt(self, url):
        metrics = getattr(self, '_market_metrics', None)
        if metrics is not None:
            with self._request_lock:
                metrics['http'][_key('', url)] += 1
        buyer = getattr(self, '_buyer_http', None)
        if buyer is not None:
            with self._request_lock:
                buyer[_key('', url)] += 1

    def _market_count(self, field, value=1):
        metrics = getattr(self, '_market_metrics', None)
        if metrics is not None:
            with self._request_lock:
                metrics['counts'][field] += value

    def _market_timed(self, stage, started):
        metrics = getattr(self, '_market_metrics', None)
        if metrics is not None:
            with self._request_lock:
                metrics['timings'][stage] += time.monotonic() - started

    def _market_confirmed(self, count):
        if not count:
            return
        metrics = getattr(self, '_market_metrics', None)
        if metrics is not None:
            with self._request_lock:
                metrics['counts']['new_observations'] += count
                if metrics['first_fact'] is None:
                    metrics['first_fact'] = round(time.monotonic() - metrics['started'], 3)

    @contextmanager
    def automatic_recovery(self):
        self._operation.recovery = True
        try:
            yield
        finally:
            self._operation.recovery = False

    def _semantic_service(self, setting):
        if (getattr(self._operation, 'recovery', False) or getattr(self._cancel, 'source_recovery', False)
                or not self.store.get_setting(setting, True) or not self.secrets.get('gigachat_key')):
            return None
        if not getattr(self, 'ai', None):
            from sales_manager.ai import AIService
            self.ai = AIService(self.store, self.secrets)
        return self.ai

    def _research_ai_transport(self, ai, deadline=None):
        if not callable(getattr(type(ai), 'market_transport', None)):
            return nullcontext()
        return ai.market_transport(self._check_cancelled, deadline,
                                   cached_only=not ai.research_completions_allowed(), research=True)

    def _cache(self, key):
        row = self.store.one('SELECT value FROM cache WHERE key=? AND expires_at>?', (key, time.time()))
        return json.loads(row['value']) if row else None

    def _put_cache(self, key, value, ttl=86400, *, connection=None):
        if getattr(self._operation, 'probe_settings', None) is not None:
            return
        (connection or self.store).execute('INSERT INTO cache(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
                           (key, json.dumps(value, ensure_ascii=False), time.time() + ttl))

    def _check_cancelled(self):
        if self._cancel.is_set():
            message = ('Исследование прервано. Незавершённая работа сохранена.'
                       if getattr(self._cancel, 'shutdown', False) else 'Поиск отменён. Найденные результаты сохранены.')
            raise Paused(message)
        if self._market_abort:
            raise Paused('Работа остановлена из-за ошибки исследования.')
        if (deadline := getattr(self, '_probe_deadline', None)) and time.monotonic() >= deadline:
            raise LocalCapacityError('Истекло время проверки источника.', retry_after=0, reason='probe_deadline')

    def _checkpoint(self):
        with self._request_lock:
            self._check_cancelled()
            if self._requests >= self._limit:
                if getattr(self, '_active_run_id', None) is not None:
                    # The setting bounds a batch, not the whole finite research plan.
                    self._limit += self._batch_size
                else:
                    raise Paused(f'Достигнут лимит {self._limit} запросов.')

    def _take_request(self):
        with self._request_lock:
            self._checkpoint()
            self._requests += 1
            self._operation.requests = getattr(self._operation, 'requests', 0) + 1

    def _json(self, method, url, **kwargs):
        # Secrets are excluded from cache keys and audit events.
        auth = hashlib.sha256(json.dumps(kwargs.get('headers', {}), sort_keys=True).encode()).hexdigest()
        host = urlsplit(url).hostname
        overpass = host in OVERPASS_HOSTS
        scoped_run = getattr(self, '_active_run_id', None) if host in ('api.tavily.com', 'api.exa.ai', 'google.serper.dev', 's.jina.ai', 'api.firecrawl.dev') else None
        key = _key('overpass:v1:' if overpass else 'provider:v3:',
                   [method, url, kwargs.get('json'), kwargs.get('params'), kwargs.get('data'), auth, scoped_run])
        cached = None if self._force_refresh else self._cache(key)
        if cached is not None:
            if host == 'api.tavily.com' and method == 'POST' and cached.get('tavily_dispatch_pending'):
                raise UncertainDispatchError('Расход по этому запросу Tavily ещё не подтверждён.')
            self._operation.source_cache = True
            return cached
        if host == 'api.tavily.com' and method == 'POST':
            credential = kwargs.get('headers', {}).get('Authorization', '').removeprefix('Bearer ')
            if self._cache(_key('tavily-dispatch:v1:', [url, credential_hash(credential), kwargs.get('json', {})])):
                raise UncertainDispatchError('Расход по этому запросу Tavily ещё не подтверждён.')
        self._checkpoint()
        interval = 2.0 if overpass else {'api.firecrawl.dev': 6.1,
                    'api.gdeltproject.org': 5.1, 'www.wikidata.org': 1.0,
                    'comtradeapi.un.org': 1.1, 'mcp.exa.ai': 1.0}.get(host, .3)
        provider = 'overpass' if overpass else {
                    'api.exa.ai': 'exa', 'mcp.exa.ai': 'exa', 'api.firecrawl.dev': 'firecrawl', 'api.tavily.com': 'tavily',
                    'google.serper.dev': 'serper', 's.jina.ai': 'jina',
                    'api.gdeltproject.org': 'gdelt', 'www.wikidata.org': 'wikidata',
                    'comtradeapi.un.org': 'comtrade'}.get(
                        host, 'mediawiki' if host and host.endswith('.wikipedia.org') else host)
        if provider == 'gdelt':
            while not _GDELT_REQUEST_LOCK.acquire(timeout=.1):
                self._check_cancelled()
            try:
                pause = _saved_status(self.store.get_setting('search.gdelt_pause', {}))
                if (remaining := pause.get('retry_until', 0) - time.time()) > 0:
                    error = RateLimitError if pause.get('rate_limited') else TransientProviderError
                    raise error('GDELT временно отложен после ошибки сервиса.',
                                retry_after=remaining, cooldown_active=True, reason='gdelt_cooldown')
                try:
                    result = self._request_json(method, url, key, host, provider, interval, overpass, **kwargs)
                except LocalCapacityError:
                    raise
                except ProviderError as exc:
                    if not isinstance(exc, TransientProviderError) and not exc.server_retry_after:
                        raise
                    stamp = time.time()
                    rate_limited = isinstance(exc, RateLimitError)
                    network = exc.diagnostic_reason in ('network_error', 'transport_timeout', 'dns_error',
                                                        'connection_refused')
                    cause = 'network' if network else 'rate_limit' if rate_limited else 'server'
                    consecutive = (pause.get('cause') == cause and stamp - pause.get('retry_until', 0) <= 600)
                    prior = pause.get('failures')
                    failures = min(prior + 1, 5) if consecutive and type(prior) is int and prior > 0 else 1
                    backoff = min(300, 30 * 2 ** (failures - 1)) if network else 300 * 2 ** (failures - 1)
                    delay = (max(exc.retry_after or 0, backoff) if isinstance(exc, TransientProviderError)
                             else exc.server_retry_after)
                    self.store.set_setting('search.gdelt_pause', {
                        'retry_until': stamp + delay, 'failures': failures, 'cause': cause,
                        'reason': exc.diagnostic_reason, 'http_status': exc.http_status, 'rate_limited': rate_limited})
                    log_transport(host, 'cooldown', time.monotonic(), error=exc, failures=failures,
                                  retry_seconds=delay, server_retry_after=exc.server_retry_after)
                    exc.retry_after = delay
                    raise
                if pause:
                    self.store.set_setting('search.gdelt_pause', {})
                    log_transport(host, 'recovered', time.monotonic(), status='ok')
                return result
            finally:
                _GDELT_REQUEST_LOCK.release()
        if provider == 'tavily':
            # Tavily has its own credential-bound reservation and settlement protocol.
            return self._request_json(method, url, key, host, provider, interval, overpass, **kwargs)
        # Acquire before reading the deadline. A diagnostic check and a real
        # search must not both dispatch just as a provider refuses a request.
        # Serialize requests to the same API operation. Distinct operations
        # can finish independently and share the host-wide start interval.
        with self._traffic.reserve(urlsplit(url)[:3], self._check_cancelled):
            setting = ('search.overpass_mirror.' if overpass else 'search.endpoint_pause.') + host
            pause = _saved_status(self.store.get_setting(setting, {}))
            if (remaining := pause.get('retry_until', 0) - time.time()) > 0:
                error = RateLimitError if pause.get('rate_limited') else TransientProviderError
                raise error('Этот сервер Overpass временно отложен.' if overpass else
                            'Повторный запрос отложен по требованию источника.', retry_after=remaining,
                            reason='overpass_mirror_cooldown' if overpass else 'endpoint_cooldown', cooldown_active=True)
            terminology = provider == 'wikidata' and getattr(self, '_active_kind', None) == 'market'
            if terminology:
                state = self.provider_status('wikidata')
                if (remaining := state.get('retry_until', 0) - time.time()) > 0:
                    raise RateLimitError('Wikidata временно отложен.', retry_after=remaining, cooldown_active=True)
            try:
                result = self._request_json(method, url, key, host, provider, interval, overpass, **kwargs)
            except LocalCapacityError:
                raise
            except ProviderError as exc:
                if exc.cooldown_active:
                    raise
                if exc.diagnostic_reason == 'maxlag':
                    exc.retry_after = max(5, exc.retry_after)
                if terminology and isinstance(exc, RateLimitError):
                    self._record_status('wikidata', exc)
                if not (overpass or isinstance(exc, RateLimitError) or exc.server_retry_after):
                    raise
                delay = max(60, exc.retry_after) if overpass else exc.retry_after
                self.store.set_setting(setting, dict(retry_until=time.time() + delay,
                                                     reason=exc.diagnostic_reason, http_status=exc.http_status,
                                                     rate_limited=isinstance(exc, RateLimitError)))
                log_transport(host, 'mirror_cooldown' if overpass else 'cooldown', time.monotonic(),
                              error=exc, retry_seconds=delay, server_retry_after=exc.server_retry_after)
                raise
            if pause and self.store.get_setting(setting) == pause:
                self.store.set_setting(setting, {})
                log_transport(host, 'recovered', time.monotonic(), status='ok')
            return result

    def _request_json(self, method, url, key, host, provider, interval, overpass, **kwargs):
        self._check_cancelled()
        clock = _GDELT_REQUEST_CLOCK if provider == 'gdelt' else self._provider_clock
        while True:
            with self._traffic.reserve('clock:' + host, self._check_cancelled):
                timestamp = time.monotonic()
                wait = clock.get(host, timestamp - interval) + interval - timestamp
                if wait <= 0:
                    self._take_request()
                    # Record the attempt before releasing its request slot, so
                    # a slow write cannot push it into the next slot.
                    usage_id = self.store.execute(
                        'INSERT INTO usage_log(provider,operation,credits,created_at) VALUES(?,?,?,?)',
                        (provider, 'research_request', 0, now()))
                    clock[host] = time.monotonic()
                    break
            self._cancel.wait(min(wait, .1))
            self._check_cancelled()
        if provider == 'tavily' and method == 'POST':
            return self._tavily_request(url, key, usage_id, **kwargs)
        result = self._logged_provider_request(method, url, **kwargs)
        if overpass:
            overpass_elements(result)
        self._put_cache(key, result)
        credits = (result.get('costDollars') or {}).get('total', 0)
        if not isinstance(credits, (int, float)):
            credits = 0
        if credits:
            self.store.execute('UPDATE usage_log SET credits=? WHERE id=?', (credits, usage_id))
        return result

    @contextmanager
    def _tavily_access_guard(self):
        while not _TAVILY_ACCESS_LOCK.acquire(timeout=.1):
            self._check_cancelled()
        try:
            self._check_cancelled()
            yield
        finally:
            _TAVILY_ACCESS_LOCK.release()

    def _tavily_generation(self):
        return self.store.get_setting('search.tavily_generation', '')

    def _tavily_current(self, key, generation):
        return generation == self._tavily_generation() and key == self.secrets.get('tavily_key')

    def _tavily_scope(self, key):
        return str(self.store.path.resolve()), credential_hash(key)

    def _save_tavily_access(self, key, proof, *, generation=None, reservation=None, release=False,
                            settle=False):
        if generation is None:
            generation = proof.get('generation', '')
        with self.store.db as db:
            db.execute('BEGIN IMMEDIATE')
            current = self._tavily_current(key, generation)
            if not current and not settle:
                return False
            encoded = json.dumps(proof, ensure_ascii=False)
            if current:
                replaced = self.store.get_setting('search.tavily_free_access', {})
                old_key = replaced.get('key_hash', '')
                if (old_key and old_key != credential_hash(key)
                        and (replaced.get('key_usage_floor', 0) > replaced.get('reported_key_usage', 0)
                             or replaced.get('plan_usage_floor', 0) > replaced.get('reported_plan_usage', 0))):
                    db.execute('INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)',
                               ('search.tavily_debits.' + old_key, json.dumps(replaced, ensure_ascii=False)))
                db.execute("""INSERT INTO settings (key,value) VALUES ('search.tavily_free_access',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (encoded,))
            archive = 'search.tavily_debits.' + credential_hash(key)
            if (proof.get('key_usage_floor', 0) > proof.get('reported_key_usage', 0)
                    or proof.get('plan_usage_floor', 0) > proof.get('reported_plan_usage', 0)):
                db.execute("""INSERT INTO settings (key,value) VALUES (?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (archive, encoded))
            else:
                db.execute('DELETE FROM settings WHERE key=?', (archive,))
            if reservation and release:
                db.execute('DELETE FROM cache WHERE key=?', (reservation,))
            elif reservation:
                # Preserve the dispatch history across cancellations and restarts.
                db.execute("""INSERT INTO cache (key,value,expires_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at""",
                           (reservation, '{"tavily_dispatch_pending":true}', time.time() + 7 * 86400))
        return True

    def _tavily_request(self, url, cache_key, usage_id, **kwargs):
        authorization = kwargs.get('headers', {}).get('Authorization', '')
        key = authorization.removeprefix('Bearer ')
        scope = self._tavily_scope(key)
        payload = kwargs.get('json', {})
        if (url != 'https://api.tavily.com/search' or payload.get('search_depth') != 'basic'
                or payload.get('auto_parameters') is not False):
            raise QuotaError('Для Tavily разрешён только поиск с фиксированной стоимостью одного кредита.')
        # A new run can encounter the same operation. Keep its unresolved
        # dispatch separate from the per-run response cache.
        reservation = _key('tavily-dispatch:v1:', [url, scope[1], payload])
        self._refresh_access('tavily', key)
        with self._tavily_access_guard():
            if self._cache(reservation) is not None:
                raise UncertainDispatchError('Расход по этому запросу Tavily ещё не подтверждён.')
            if (cached := self._cache(cache_key)) is not None:
                if cached.get('tavily_dispatch_pending'):
                    raise UncertainDispatchError('Расход по этому запросу Tavily ещё не подтверждён.')
                if not self._force_refresh:
                    self._operation.source_cache = True
                    return cached
            proof = self.store.get_setting('search.tavily_free_access', {})
            if not free_access_allowed('tavily', key, proof):
                raise self._billing_error('tavily', proof)
            if scope in _TAVILY_ACCESS_CHECKS:
                raise TransientProviderError('Квота Tavily проверяется.', retry_after=1)
            reserved = tavily_balance({**proof,
                'key_usage_floor': proof.get('key_usage_floor', proof['reported_key_usage']) + TAVILY_SEARCH_COST,
                'plan_usage_floor': proof.get('plan_usage_floor', proof['reported_plan_usage']) + TAVILY_SEARCH_COST})
            if not reserved['remaining']:
                reserved['recheck_after'] = time.time() + 60
            self._check_cancelled()
            if not self._save_tavily_access(key, reserved, reservation=reservation):
                raise InvalidKeyError('Подключение Tavily изменилось.')
            _TAVILY_DISPATCHES[scope] += 1
        generation = reserved.get('generation', '')
        gate = Future()
        try:
            response = self._logged_provider_request('POST', url, dispatch=gate,
                                                      tavily_binding=(key, generation), **kwargs)
        except BaseException as exc:
            # A request cancelled before dispatch cannot charge a credit.
            status = getattr(exc, 'http_status', None)
            rejected = (gate.cancel() or getattr(exc, 'request_not_sent', False)
                        or status in (400, 401, 422, 429, 432, 433, 434))
            with _TAVILY_ACCESS_LOCK:
                current = self.store.get_setting('search.tavily_debits.' + scope[1], reserved)
                if rejected:
                    current = tavily_balance({**current,
                        'key_usage_floor': current['key_usage_floor'] - TAVILY_SEARCH_COST,
                        'plan_usage_floor': current['plan_usage_floor'] - TAVILY_SEARCH_COST})
                if status in (401, 432, 433):
                    current = {**current, 'allowed': False, 'server_blocked': True, 'reason': str(exc)}
                    if status in (432, 433):
                        exc.retry_after = PROOF_TTL
                        current.update(remaining=0, reported_remaining=0, recheck_after=time.time() + PROOF_TTL)
                elif not rejected:
                    current = {**current, 'recheck_after': time.time() + 60}
                self._save_tavily_access(key, current, generation=generation,
                                         reservation=reservation if rejected else None, release=rejected, settle=True)
            if not rejected and isinstance(exc, ProviderError):
                raise UncertainDispatchError('Расход по этому запросу Tavily ещё не подтверждён; возможный расход учтён.') from exc
            raise
        else:
            with self.store.db as db:
                db.execute('UPDATE usage_log SET credits=? WHERE id=?', (TAVILY_SEARCH_COST, usage_id))
                self._put_cache(cache_key, response, connection=db)
                db.execute('DELETE FROM cache WHERE key=?', (reservation,))
            return response
        finally:
            with _TAVILY_ACCESS_LOCK:
                _TAVILY_DISPATCHES[scope] -= 1
                if not _TAVILY_DISPATCHES[scope]:
                    del _TAVILY_DISPATCHES[scope]

    def _provider_request(self, method, url, *, dispatch=None, tavily_binding=None, **kwargs):
        def verify_binding():
            if not self._tavily_current(*tavily_binding):
                raise InvalidKeyError('Подключение Tavily изменилось.')

        def request():
            if dispatch is not None and not dispatch.set_running_or_notify_cancel():
                raise Paused('Запрос отменён до отправки.')
            return json_http(method, url, **kwargs)

        probe_deadline = getattr(self, '_probe_deadline', None)
        if self._market_deadline is not None or probe_deadline or getattr(self, '_company_scope', None):
            # Give up the wait promptly on cancellation. A timed-out
            # transport holds its slot until exit. Keep the SQLite and vault
            # checks on the caller, which closes its connection on shutdown.
            failure = LocalCapacityError('Превышено время ответа источника.',
                                         retry_after=2, reason='application_endpoint_deadline')
            busy = LocalCapacityError('Все сетевые операции источников временно заняты.',
                                      retry_after=2, reason='transport_pool_busy')
            def timed_request():
                self._market_http_attempt([method, url, kwargs.get('params'), kwargs.get('json'), kwargs.get('data')])
                return request()
            slots = (_PROBE_HTTP_SLOTS if probe_deadline else _BUYER_HTTP_SLOTS
                     if getattr(self, '_company_scope', None) else _PROVIDER_HTTP_SLOTS)
            if urlsplit(url).hostname in OVERPASS_HOSTS:
                # Preserve time for the second mirror in the manual probe.
                timeout = 8 if probe_deadline else 9
            else:
                timeout = 13 if getattr(self, '_company_scope', None) else 30
            preparation = {'before_start': verify_binding} if tavily_binding is not None else {}
            return _bounded_call(slots, 'research-provider-http', timed_request,
                                 min(probe_deadline or math.inf, time.monotonic() + timeout),
                                 self._check_cancelled, busy, failure, **preparation)
        # Provider SDK calls are synchronous. Watch the same cancellation event
        # used by the UI and close the active HTTP pool so a stalled request does
        # not keep the visible search dialog open until its full network timeout.
        watcher_stop = threading.Event()
        def interrupt_on_cancel():
            while not watcher_stop.wait(.05):
                if self._cancel.is_set():
                    cancel_provider_http()
                    return
        watcher = threading.Thread(target=interrupt_on_cancel, name='research-http-cancel', daemon=True)
        watcher.start()
        try:
            self._check_cancelled()
            if tavily_binding is not None:
                verify_binding()
            result = request()
        except Exception:
            if self._cancel.is_set() and dispatch is None:
                raise Paused('Исследование прервано. Найденные результаты сохранены.')
            raise
        finally:
            watcher_stop.set()
            watcher.join(.2)
        if dispatch is None:
            self._check_cancelled()
        return result

    def _providers(self, *, keys=None):
        providers = {}
        for name, spec in ADAPTERS.items():
            factory = globals().get(spec.factory.__name__, spec.factory)
            enabled = bool(self.store.get_setting(f'search.{name}_enabled', True))
            if not enabled:
                continue
            if spec.keyed:
                key = (self.secrets.get(name + '_key') if keys is None else keys.get(name)) or ''
                proof = self.store.get_setting(f'search.{name}_free_access', {})
                if not self._free_allowed(name, key):
                    proof = {}
                state = provider_access(
                    name, key, proof, keyed=True, enabled=enabled,
                    anonymous_supported=name in ANONYMOUS_KEYED_PROVIDERS,
                    anonymous_allowed=spec.anonymous_commercial_allowed,
                    commercial_reason=spec.commercial_access_reason)
                if not state['allowed']:
                    continue
                providers[name] = factory(key if state['mode'] == 'keyed' else '', self._json)
            elif name == 'rss':
                feed = providers[name] = factory(self._document, self.store.get_setting('search.rss_urls', None))
                feed.on_response = lambda: self._source_responded(
                    'rss', cached=bool(getattr(feed, 'last_response_cached', False)))
            elif name in ('catalog', 'procurement'):
                urls = self.store.get_setting('search.' + name + '_urls', [])
                if source_urls(name, configured=urls):
                    providers[name] = factory(name, urls, self._page)
            elif name == 'overpass':
                for endpoint in OVERPASS_ENDPOINTS:
                    mirror = 'search.overpass_mirror.' + urlsplit(endpoint).hostname
                    saved = _saved_status(self.store.get_setting(mirror, {}))
                    remaining = saved.get('retry_until', 0) - time.time()
                    if remaining > 0:
                        self._overpass_retry_at[endpoint] = time.monotonic() + remaining
                    else:
                        self._overpass_retry_at.pop(endpoint, None)
                providers[name] = factory(self._json, retry_at=self._overpass_retry_at)
                if isinstance(providers[name], ADAPTERS[name].factory):
                    providers[name].use_get = True
            else:
                providers[name] = factory(self._json)
        return providers

    def source_access_report(self, *, keys=None):
        """One auditable state per adapter: availability, credential, billing, policy."""
        if keys is None:
            keys = {name: self.secrets.get(name + '_key') for name, spec in ADAPTERS.items() if spec.keyed}
        report = {}
        for name, spec in ADAPTERS.items():
            key = keys.get(name, '') if spec.keyed else ''
            proof = self.store.get_setting(f'search.{name}_free_access', {}) if spec.keyed else {}
            if name == 'tavily' and (not isinstance(proof, dict)
                                     or proof.get('generation', '') != self._tavily_generation()):
                proof = {}
            technical = self.provider_status(name, keys=keys)
            report[name] = provider_access(
                name, key, proof, keyed=spec.keyed,
                enabled=bool(self.store.get_setting(f'search.{name}_enabled', True)),
                anonymous_supported=name in ANONYMOUS_KEYED_PROVIDERS,
                anonymous_allowed=spec.anonymous_commercial_allowed,
                commercial_reason=spec.commercial_access_reason)
            report[name].update(technical_status=technical.get('status', 'Не проверен'),
                                retry_until=technical.get('retry_until', 0))
        return report

    def _research_providers(self, *, keys=None):
        providers = self._providers() if keys is None else self._providers(keys=keys)
        if 'tavily' not in providers and self.store.get_setting('search.tavily_enabled', True):
            key = self.secrets.get('tavily_key') if keys is None else keys.get('tavily')
            if self._can_refresh_access('tavily', key):
                # The usage endpoint is read-only; _search verifies the proof
                # before a request can spend credits.
                providers['tavily'] = TavilyProvider(key, self._json)
        return providers

    def _free_allowed(self, name, key):
        proof = self.store.get_setting(f'search.{name}_free_access', {})
        return (isinstance(key, str) and free_access_allowed(name, key, proof)
                and (name != 'tavily' or proof.get('generation', '') == self._tavily_generation()))

    def billing_blocked_sources(self, *, keys=None):
        if keys is None:
            keys = {name: self.secrets.get(name + '_key') for name, spec in ADAPTERS.items() if spec.keyed}
        return [name for name, spec in ADAPTERS.items() if spec.keyed
                and self.store.get_setting(f'search.{name}_enabled', True)
                and keys.get(name) and not self._free_allowed(name, keys[name])]

    def _access_request(self, method, url, **kwargs):
        # Account inspection is credential-specific and must never use the web cache.
        self._checkpoint()
        self._take_request()
        return self._logged_provider_request(method, url, **kwargs)

    def _logged_provider_request(self, method, url, **kwargs):
        started = time.monotonic()
        fields = dict(request_id=_key('', [url, kwargs.get('params'), kwargs.get('json'), kwargs.get('data')])[:16],
                      run_id=getattr(self, '_active_run_id', None))
        host = urlsplit(url).hostname
        try:
            result = self._provider_request(method, url, **kwargs)
        except (ProviderError, Paused) as exc:
            log_transport(host, method, started, error=exc, status=getattr(exc, 'status', None), **fields)
            raise
        sizes = {key: len(result[key]) for key in ('results', 'data', 'articles', 'elements', 'notices', 'entities')
                 if isinstance(result.get(key), (list, dict))}
        log_transport(host, method, started, status='ok', records=sizes,
                      http_status=getattr(result, 'http_status', None), **fields)
        self._operation.last_http_status = getattr(result, 'http_status', None)
        return result

    def _verify_access(self, name, key, *, probe=False):
        if name != 'tavily':
            return verify_free_access(name, key, self._access_request)
        return self._refresh_access(name, key, probe=probe)

    def _refresh_access(self, name, key, *, probe=False):
        scope = self._tavily_scope(key)
        generation = self._tavily_generation()
        binding = {'key_hash': scope[1], 'generation': generation}
        while True:
            with self._tavily_access_guard():
                if not self._tavily_current(key, generation):
                    raise InvalidKeyError('Подключение Tavily изменилось.')
                saved = self.store.get_setting('search.tavily_free_access', {})
                stamp = time.time()
                if (not saved.get('verification_failed') and saved.get('proof_version') == PROOF_VERSION
                        and all(saved.get(field, '') == value for field, value in binding.items())):
                    age = stamp - saved.get('checked_at', 0)
                    due = saved.get('recheck_after', math.inf) <= stamp
                    if 0 <= age < PROOF_TTL and not due and (
                            free_access_allowed(name, key, saved) or not probe or age < 5):
                        return saved
                if _TAVILY_DISPATCHES[scope]:
                    # The counters may already include some running operations.
                    # Wait for their settlement before using them to reconcile.
                    if not probe:
                        return saved
                elif scope not in _TAVILY_ACCESS_CHECKS:
                    _TAVILY_ACCESS_CHECKS.add(scope)
                    break
            self._cancel.wait(.1)
        try:
            previous = (saved if saved.get('key_hash') == scope[1] else
                        self.store.get_setting('search.tavily_debits.' + scope[1], {}))
            try:
                record = verify_free_access(name, key, self._access_request)
            except LocalCapacityError:
                raise
            except ProviderError as exc:
                self._check_cancelled()
                failed = {}
                if 'key_usage_floor' in previous:
                    failed = reconcile_tavily_allowance(dict(binding, allowed=False, remaining=None, reason=str(exc),
                        checked_at=stamp, expires_at=stamp, verification_failed=True), previous)
                with self._tavily_access_guard():
                    if self._save_tavily_access(key, failed, generation=generation):
                        self._record_status(name, exc, access_key=key, retry_access=isinstance(exc, TransientProviderError))
                raise
            self._check_cancelled()
            record = reconcile_tavily_allowance({**record, **binding}, previous)
            with self._tavily_access_guard():
                if not self._save_tavily_access(key, record):
                    raise InvalidKeyError('Подключение Tavily изменилось.')
                if not record['allowed']:
                    self._unavailable.add(name)
                    self._record_status(name, self._billing_error(name, record), access_key=key)
            return record
        finally:
            with _TAVILY_ACCESS_LOCK:
                _TAVILY_ACCESS_CHECKS.remove(scope)

    @staticmethod
    def _billing_error(name, proof):
        reason = proof.get('reason') or 'Бесплатный доступ не подтверждён.'
        if proof.get('reported_remaining') == 0:
            return QuotaError(reason, retry_after=PROOF_TTL if name == 'tavily' else 120)
        if proof.get('remaining') == 0:
            return TransientProviderError(reason, retry_after=60)
        return ProviderError(reason, status='Отключён: оплата не проверена')

    def _record_status(self, name, error=None, *, access_key=None, retry_access=False,
                       result_count=None, search_key=None):
        if isinstance(error, LocalCapacityError):
            return
        key = self.secrets.get(name + '_key') if access_key is None and name in KEYED_PROVIDERS else access_key
        if search_key is not None:
            key = search_key
        empty = result_count == 0
        proof = self.store.get_setting(f'search.{name}_free_access', {})
        status = {'status': error.status if error else 'Нет результатов' if empty else 'Работает',
                  'message': str(error) if error else 'Источник ответил, но результатов не найдено.' if empty else 'Источник ответил.',
                  'retry_until': time.time() + error.retry_after if error else 0,
                  'quota': proof.get('remaining') if isinstance(proof, dict) else None, 'checked_at': now(),
                  'key_hash': credential_hash(key) if key is not None else '',
                  'operation_verified': error is None and result_count is not None}
        if error:
            status.update(reason=error.diagnostic_reason, http_status=error.http_status,
                          server_retry_after=error.server_retry_after)
        elif getattr(self._operation, 'last_http_status', None) is not None:
            status['http_status'] = self._operation.last_http_status
        if access_key is not None:
            status['access_verification'] = True
            status['retry_access'] = retry_access
        staged = getattr(self._operation, 'probe_settings', None)
        setting = f'search.{name}_status'
        if name in ANONYMOUS_KEYED_PROVIDERS and search_key == '':
            setting = f'search.{name}_anonymous_status'
        if name == 'tavily' and key != self.secrets.get('tavily_key'):
            return status
        if staged is None:
            self.store.set_setting(setting, status)
        else:
            staged[setting] = status
        return status

    def provider_status(self, name, *, keys=None):
        unchecked = {'status': 'Не проверен', 'message': 'Нажмите «Проверить».', 'retry_until': 0, 'quota': None}
        spec = ADAPTERS.get(name)
        if spec:
            if spec.commercial_access_reason:
                return {'status': 'Коммерческий доступ не подтверждён', 'message': spec.commercial_access_reason,
                        'retry_until': 0, 'quota': None}
            if not self.store.get_setting(f'search.{name}_enabled', True):
                return {'status': 'Отключён', 'message': 'Источник отключён в настройках.', 'retry_until': 0, 'quota': None}
            if name in ('catalog', 'procurement') and not source_urls(name, configured=self.store.get_setting(f'search.{name}_urls', [])):
                return {'status': 'Не настроен', 'message': 'Публичные источники не настроены.', 'retry_until': 0, 'quota': None}
        status = _saved_status(self.store.get_setting(f'search.{name}_status', {}))
        if name == 'gdelt':
            # The provider-wide pause is saved by the request layer; surface it
            # even when the last recorded status predates the pause.
            pause = _saved_status(self.store.get_setting('search.gdelt_pause', {}))
            if pause.get('retry_until', 0) > time.time():
                rate_limited = bool(pause.get('rate_limited'))
                status = {**status, 'status': RateLimitError.status if rate_limited else ProviderError.status,
                          'message': ('GDELT временно ограничил запросы.' if rate_limited
                                      else 'GDELT временно недоступен после ошибки сервиса.'),
                          'retry_until': pause['retry_until'], 'checked_at': status.get('checked_at'),
                          'reason': pause.get('reason'), 'http_status': pause.get('http_status'),
                          'operation_verified': False}
        if name == 'overpass':
            pauses = [_saved_status(self.store.get_setting('search.overpass_mirror.' + host, {}))
                      for host in OVERPASS_HOSTS]
            first = min(pauses, key=lambda p: p.get('retry_until', 0))
            if first.get('retry_until', 0) > time.time():
                return {**status, **first, 'operation_verified': False,
                        'status': RateLimitError.status if first.get('rate_limited') else ProviderError.status,
                        'message': 'Все доступные серверы Overpass временно отложены.'}
        if name in KEYED_PROVIDERS:
            key = self.secrets.get(name + '_key') if keys is None else keys.get(name, '')
            key = key if isinstance(key, str) else ''
            if not key and name not in ANONYMOUS_KEYED_PROVIDERS:
                return {'status': 'Нет ключа', 'message': 'Введите API-ключ.', 'retry_until': 0, 'quota': None}
            current_key = credential_hash(key)
            proof = self.store.get_setting(f'search.{name}_free_access', {})
            proof = proof if isinstance(proof, dict) else {}
            if name in ANONYMOUS_KEYED_PROVIDERS and not free_access_allowed(name, key, proof):
                anonymous = _saved_status(self.store.get_setting(f'search.{name}_anonymous_status', {}))
                public_status = anonymous or (status if status.get('key_hash') == credential_hash('') else unchecked)
                if not key:
                    return public_status
                reason = 'Бесплатный веб-поиск с ключом не подтверждён.'
                if proof.get('key_hash') == current_key:
                    reason = proof.get('reason') or reason
                elif status.get('key_hash') == current_key and status.get('access_verification'):
                    reason = status.get('message') or reason
                return {**public_status, 'access_note': 'Режим веб-поиска без ключа. ' + reason}
            if (name == 'tavily' and proof.get('key_hash') == current_key
                    and proof.get('generation', '') == self._tavily_generation()
                    and proof.get('remaining') == 0 and status.get('status') != InvalidKeyError.status):
                failure = self._billing_error(name, proof)
                return {**status, 'status': failure.status, 'message': str(failure),
                        'retry_until': proof.get('recheck_after', proof.get('expires_at', 0)), 'quota': 0}
            # Authentication/rate-limit errors are more useful than the missing
            # billing proof that these same errors invalidated.
            if (status.get('key_hash') == current_key and status.get('status') not in ('Работает', 'Не проверен')
                    and status.get('checked_at')
                    and not (proof.get('allowed') is False and status.get('status') == 'Недоступен')):
                return status
            if status.get('key_hash') and status['key_hash'] != current_key and key:
                return unchecked
            if name == 'tavily' and key:
                if (proof.get('key_hash') != current_key or proof.get('generation', '') != self._tavily_generation()):
                    return {**unchecked, 'message': 'Нажмите «Проверить»: бесплатный режим ещё не подтверждён.'}
                if proof.get('allowed') is True:
                    if not free_access_allowed(name, key, proof):
                        return {**unchecked, 'message': 'Бесплатный доступ требует повторной проверки.'}
                    if not status.get('operation_verified'):
                        return {**status, 'status': 'Доступ подтверждён',
                                'message': 'Проверены авторизация и бесплатная квота. Поисковый запрос не выполнялся.',
                                'quota': proof.get('remaining')}
                    return {**(status or unchecked), 'quota': proof.get('remaining')}
            if key:
                return {'status': 'Отключён: оплата не проверена', 'message':
                        proof.get('reason', 'Нажмите «Проверить»: бесплатный режим ещё не подтверждён.'),
                        'action': proof.get('action'), 'checked_at': status.get('checked_at'),
                        'retry_until': 0, 'quota': None}
            if status.get('key_hash') != current_key:
                return unchecked
        return status or unchecked

    def provider_statuses(self, names=None, *, keys=None):
        """Read each credential once, or use an already available UI snapshot."""
        names = list(ADAPTERS if names is None else names)
        if keys is None:
            keys = {name: self.secrets.get(name + '_key') for name in names if name in KEYED_PROVIDERS}
        return {name: self.provider_status(name, keys=keys) for name in names}

    def configured_sources(self, operation='companies', *, keys=None):
        """Configured adapters, including those temporarily cooling down."""
        return self.available_sources(operation, include_cooldown=True, keys=keys)

    def no_sources_error(self, operation, *, keys=None):
        """Report account verification failures for enabled sources and current keys."""
        reasons = []
        for name, spec in ADAPTERS.items():
            if not spec.keyed or operation not in spec.capabilities:
                continue
            if not self.store.get_setting(f'search.{name}_enabled', True):
                continue
            key = self.secrets.get(name + '_key') if keys is None else keys.get(name)
            if not key:
                continue
            status = self.store.get_setting(f'search.{name}_status', {})
            if not status.get('access_verification') or status.get('key_hash') != hashlib.sha256(key.encode()).hexdigest():
                continue
            message = status.get('message')
            if message:
                if not message.casefold().startswith(name + ':'):
                    message = f'{name.title()}: {message}'
                reasons.append(message)
        return NoSourcesError('\n'.join(reasons) or 'Нет доступных источников поиска.')

    def available_sources(self, operation='companies', include_cooldown=False, *, keys=None):
        names = list(self._providers() if keys is None else self._providers(keys=keys))
        # The background operation can renew an expired proof safely using a
        # non-search account endpoint. Do not block it at the UI start gate.
        if include_cooldown and 'tavily' not in names and (
                self.store.get_setting('search.tavily_enabled', True)
                and self._can_refresh_access('tavily', self.secrets.get('tavily_key') if keys is None else keys.get('tavily'))):
            names.append('tavily')
        names = [n for n in names if n in ADAPTERS and operation in ADAPTERS[n].capabilities]
        return names if include_cooldown else [n for n in names if self.provider_status(n, keys=keys).get('retry_until', 0) <= time.time()]

    def _can_refresh_access(self, name, key):
        """Schedule read-only account verification without granting search access."""
        if name != 'tavily' or not isinstance(key, str) or not key:
            return False
        fingerprint = credential_hash(key)
        proof = self.store.get_setting(f'search.{name}_free_access', {})
        if (not isinstance(proof, dict) or proof.get('key_hash') != fingerprint
                or proof.get('generation', '') != self._tavily_generation()):
            proof = {}
        elif proof.get('proof_version') != PROOF_VERSION and not proof.get('verification_failed'):
            return True
        elif proof.get('provider') == name and proof.get('allowed') is True and proof.get('remaining'):
            return True
        status = self.store.get_setting(f'search.{name}_status', {})
        if proof and not proof.get('verification_failed') and isinstance(proof.get('checked_at'), (int, float)):
            return time.time() >= min(proof['checked_at'] + PROOF_TTL,
                                      proof.get('recheck_after', math.inf))
        if status.get('key_hash') != fingerprint or not status.get('checked_at'):
            return True
        if status.get('access_verification') is not True:
            return True
        if 'retry_access' in status:
            return status['retry_access'] is True
        # Older releases saved the failure and cooldown without recording
        # whether the account check could be repeated.
        return status.get('status') == RateLimitError.status or status.get('message') in (
            'Сервер временно недоступен. Найденное сохранено; используем другие источники.',
            'Источник временно недоступен или не прошёл проверку TLS.',
        )

    def search_mode(self, *, keys=None):
        if keys is None:
            keys = {name: self.secrets.get(name + '_key') for name in KEYED_PROVIDERS}
        extended = any(self.store.get_setting(f'search.{name}_enabled', True)
                       and self._free_allowed(name, keys.get(name, ''))
                       for name in KEYED_PROVIDERS)
        return 'Режим поиска: расширенный' if extended else 'Режим поиска: базовый — без API-ключей'

    def _search(self, name, provider, query, country, limit=10, force=False, *, selected_countries=(), channel='',
                exclude_domains=(), confirmation_product=''):
        topic = clean_text(query)
        if name == 'gdelt' and callable(getattr(provider, 'topic_for', None)):
            translated = provider.topic_for(query)
            if not translated:
                return []
            if isinstance(translated, str):
                topic = translated
        scope = sorted(set(selected_countries or (country,))) if name in ('gdelt', 'comtrade') else country
        access_key = getattr(provider, 'key', '') if name in KEYED_PROVIDERS else ''
        credential = credential_hash(access_key if isinstance(access_key, str) else '')
        company_scope = getattr(self, '_company_scope', None)
        if company_scope:
            prefix = 'company-search:v5:' if name == 'rss' else 'company-search:v4:'
            key = _key(prefix, [name, topic, country, company_scope, limit, credential, channel])
        else:
            prefix = 'search:v4:' if name == 'gdelt' else 'search:v1:'
            key = _key(prefix, [name, topic, scope, limit, credential])
        if exclude_domains:
            key = _key('search:excluded-domains:', [key, sorted(set(exclude_domains))])
        regional_confirmation = confirmation_product and name == 'rss' and isinstance(provider, RSSProvider)
        if regional_confirmation:
            key = _key('rss-confirmation:v2:', [key, confirmation_product])
        cached = None
        if not (force or self._force_refresh):
            cached = self._cache(key)
            if cached is None and name == 'gdelt' and not company_scope:
                cached = self._cache(_key('search:v3:', [name, clean_text(query), scope, limit, credential]))
        if cached is not None:
            results = [SearchResult(**result) for result in cached]
            if results:
                self._source_responded(name, cached=True)
            if name == 'gdelt':
                for result in results:
                    result.country = country
            return results
        state = self.provider_status(name, keys={name: access_key}) if isinstance(access_key, str) else self.provider_status(name)
        market = getattr(self, '_active_kind', None) == 'market'
        if not market and not force and not (name == 'overpass' and company_scope) and state.get('retry_until', 0) > time.time():
            if company_scope and state['status'] == RateLimitError.status:
                raise RateLimitError(state.get('message', 'Источник временно отложен.'),
                                     retry_after=max(.01, state['retry_until'] - time.time()), cooldown_active=True)
            if company_scope and state['status'] == TransientProviderError.status and not state.get('access_verification'):
                state = {}
        if not market and not force and not (name == 'overpass' and company_scope) and state.get('retry_until', 0) > time.time():
            self._unavailable.add(name)
            raise ProviderError(state.get('message', 'Источник временно отложен.'),
                                state['status'], state['retry_until'] - time.time())
        if name in ADAPTERS and ADAPTERS[name].keyed and isinstance(access_key, str) and access_key:
            access = self._verify_access(name, access_key)
            if not free_access_allowed(name, access_key, access):
                raise self._billing_error(name, access)
        start_requests = getattr(self._operation, 'requests', 0)
        self._operation.last_http_status = None
        self._operation.source_cache = False
        options = {'countries': scope} if name == 'gdelt' and getattr(provider, 'MARKET_NAMES', None) else {}
        if exclude_domains and isinstance(provider, ExaProvider):
            options['exclude_domains'] = exclude_domains
        if name == 'mediawiki' and channel.startswith('language:') and isinstance(provider, MediaWikiProvider):
            options['language'] = channel.removeprefix('language:')
        for attempt in range(2):
            try:
                if name == 'comtrade' and selected_countries and callable(getattr(provider, 'market_search', None)):
                    results = provider.market_search(query, scope, limit=limit, discover_hs=True) if isinstance(provider, ComtradeProvider) else provider.market_search(query, scope, limit=limit)
                elif name == 'gdelt' and company_scope and isinstance(provider, GDELTProvider):
                    results = provider.buyer_search(query, country, limit=limit)
                elif regional_confirmation:
                    # Restrict the in-memory feed hits before applying the page
                    # budget. Otherwise one irrelevant publisher can fill it.
                    def accept(item):
                        summary = f'{item.title} {item.snippet}'
                        return (domain_of(item.url) not in exclude_domains and self._market_confirmation_candidate(
                            item, summary, confirmation_product, country))
                    results = provider.search(query, country, limit=limit, accept=accept)
                elif channel and name == 'overpass' and callable(getattr(type(provider), 'discover', None)):
                    results = provider.discover(query, country, limit=limit, channel=channel)
                else:
                    results = provider.search(query, country, limit=limit, **options)
                break
            except UncertainDispatchError:
                raise
            except ProviderError as exc:
                # A short rate limit can be retried once; long waits stay queued.
                retry = (not company_scope and not exc.cooldown_active
                         and isinstance(exc, RateLimitError) and 0 < exc.retry_after <= 2)
                if not market and attempt == 0 and retry:
                    if self._cancel.wait(exc.retry_after):
                        raise Paused('Поиск приостановлен.')
                    continue
                if not exc.cooldown_active:
                    self._record_status(name, exc, search_key=access_key if isinstance(access_key, str) else None)
                self._unavailable.add(name)
                raise
        cached_rss = (name == 'rss' and getattr(provider, 'last_responded', 0)
                      and provider.last_responded == getattr(provider, 'last_cached', 0))
        if results:
            self._source_responded(name, cached=cached_rss or (self._operation.source_cache
                                   and getattr(self._operation, 'requests', 0) == start_requests))
        self._unavailable.discard(name)
        if getattr(self._operation, 'requests', 0) > start_requests:
            self._record_status(name, result_count=len(results), search_key=access_key if isinstance(access_key, str) else None)
        # Persist the response before scheduling its pages. Recovery can replay
        # this step after a crash without repeating an already successful query.
        self._put_cache(key, [result.to_dict() for result in results], ttl=86400 if results else 900)
        return results

    @staticmethod
    def _web_route(providers):
        """One web search, with fallback only after empty/unavailable output."""
        return [name for name in ('tavily', 'serper', 'exa', 'firecrawl', 'jina') if name in providers]

    def test_provider(self, name, cancel=None):
        if not self._lock.acquire(blocking=False):
            raise ProviderError('Дождитесь паузы или завершения исследования перед проверкой подключения.')
        staged = {} if cancel is not None else None
        key, spec, anonymous = '', None, False
        self._operation.probe_settings = staged
        self._operation.last_http_status = None
        self._probe_deadline = getattr(cancel, 'deadline', time.monotonic() + SOURCE_PROBE_SECONDS)
        try:
            name = name.casefold().strip()
            self._cancel = cancel or threading.Event()
            self._force_refresh = True
            self._limit, self._requests = 5, 0
            self._check_cancelled()
            spec = ADAPTERS.get(name)
            if spec is None:
                raise ProviderError('Неизвестный источник.')
            if spec.commercial_access_reason:
                raise ProviderError(spec.commercial_access_reason, status='Коммерческий доступ не подтверждён')
            if not self.store.get_setting(f'search.{name}_enabled', True):
                raise ProviderError('Источник не допущен к текущему режиму исследования.')
            key = self.secrets.get(name + '_key') if spec.keyed else ''
            if name == 'tavily':
                if not key:
                    raise MissingKeyError('Введите API-ключ.')
                state = self.provider_status(name, keys={name: key})
                seconds = state.get('retry_until', 0) - time.time()
                if state['status'] == RateLimitError.status and seconds > 0:
                    raise RateLimitError(state['message'], retry_after=seconds)
                access = self._verify_access(name, key, probe=True)
                self._check_cancelled()
                if not free_access_allowed(name, key, access):
                    raise self._billing_error(name, access)
                message = f'Авторизация и бесплатный тариф Tavily подтверждены. Остаток: {access["remaining"]} кредитов.'
                if not state.get('operation_verified'):
                    self._record_status(name, access_key=key, result_count=None)
                return {'message': message, 'settings': staged} if staged is not None else message
            access = None
            if key:
                try:
                    access = verify_free_access(name, key, self._access_request)
                except ProviderError as exc:
                    if name not in ANONYMOUS_KEYED_PROVIDERS:
                        raise
                    self._record_status(name, exc, access_key=key)
                    if staged is None:
                        self.store.set_setting(f'search.{name}_free_access', {})
                    else:
                        staged[f'search.{name}_free_access'] = {}
                else:
                    setting = f'search.{name}_free_access'
                    if staged is None:
                        self.store.set_setting(setting, access)
                    else:
                        staged[setting] = access
                    if not access['allowed'] and name not in ANONYMOUS_KEYED_PROVIDERS:
                        raise self._billing_error(name, access)
            provider = self._research_providers().get(name)
            if not provider:
                if name in ('catalog', 'procurement'):
                    raise ProviderError('Поддерживаемый публичный источник пока не настроен.')
                if name in KEYED_PROVIDERS and not self.secrets.get(name + '_key'):
                    error = MissingKeyError('Добавьте API-ключ в настройках.')
                    self._record_status(name, error)
                    raise error
                raise ProviderError('Доступ источника не подтверждён.')
            anonymous = name in ANONYMOUS_KEYED_PROVIDERS and not getattr(provider, 'key', '')
            if name != 'gdelt':
                state = self.provider_status(name, keys={name: '' if anonymous else key})
                seconds = state.get('retry_until', 0) - time.time()
                if state['status'] == RateLimitError.status and seconds > 0:
                    if staged is not None:
                        return {'message': state['message'], 'settings': staged, 'failed': True}
                    raise RateLimitError(state['message'], retry_after=seconds)
            if name in ('rss', 'catalog', 'procurement'):
                # Checking a list can require more than the generic
                # five-request budget intended for single-endpoint adapters.
                self._limit = max(self._limit, len(getattr(provider, 'urls', ())) + 1)
            if name == 'overpass' and callable(getattr(type(provider), 'probe', None)):
                results = provider.probe()
            elif name == 'rss' and isinstance(provider, RSSProvider):
                from .extraction import parse_feed
                errors = []
                results = []
                checked = False
                for url in provider.urls:
                    self._check_cancelled()
                    try:
                        document = self._document(url)
                        results = parse_feed(document['text'], document['url'])
                        checked = True
                        if results:
                            break
                    except LocalCapacityError:
                        raise
                    except (FetchError, ProviderError) as exc:
                        errors.append(str(exc))
                if not checked:
                    raise ProviderError('RSS: ' + ('; '.join(dict.fromkeys(errors)) or 'ленты не настроены.'))
            elif name in ('catalog', 'procurement') and isinstance(provider, PublicPagesProvider):
                results = []
                for url in provider.urls:
                    self._check_cancelled()
                    try:
                        result = provider.read(url, '')
                        # A login page or generic HTML response is not a
                        # successful public-catalog probe. Require a parsed link
                        # to a candidate listing or a potential organization.
                        if result.metadata.get('public_navigation') or result.metadata.get('discovery_urls'):
                            results = [result]
                            break
                    except FetchError:
                        continue
                else:
                    raise ProviderError('Публичные страницы не предоставили пригодных ссылок для исследования.')
            elif name == 'comtrade':
                results = self._search(name, provider, 'кофе', 'Казахстан', limit=1, force=True)
            else:
                query = 'кофе' if name in ('overpass', 'wikidata', 'gdelt', 'comtrade') else 'рынок кофе Россия'
                results = self._search(name, provider, query, 'Россия', limit=1, force=True)
            self._check_cancelled()
            self._record_status(name, result_count=len(results),
                                access_key=key if key and not anonymous else None,
                                search_key='' if anonymous else None)
            suffix = ' Поиск выполнен в открытом режиме без ключа.' if anonymous else ''
            if anonymous and access:
                suffix += ' ' + access['reason']
            message = f'Соединение проверено. Источник вернул результатов: {len(results)}.{suffix}'
            return {'message': message, 'settings': staged} if staged is not None else message
        except LocalCapacityError:
            raise
        except (FetchError, ProviderError) as exc:
            if staged is None:
                raise
            if self._cancel.is_set():
                raise Paused('Проверка источника отменена.')
            error = exc if isinstance(exc, ProviderError) else ProviderError(str(exc))
            status_setting = (f'search.{name}_anonymous_status' if name in ANONYMOUS_KEYED_PROVIDERS and (not key or anonymous)
                              else f'search.{name}_status')
            if status_setting not in staged:
                self._record_status(name, error, access_key=key if spec and spec.keyed and key else None,
                                    search_key='' if status_setting.endswith('_anonymous_status') else None)
            if name in KEYED_PROVIDERS and name not in ('firecrawl', 'tavily'):
                staged.setdefault(f'search.{name}_free_access', {})
            return {'message': str(exc), 'settings': staged, 'failed': True}
        finally:
            self._operation.probe_settings = None
            self._probe_deadline = None
            self._force_refresh = False
            self._lock.release()

    def _countries(self, countries, *, preserve_order=False):
        result = canonical_countries(countries, preserve_order=preserve_order)
        if not result:
            raise ValueError('Выберите хотя бы одну поддерживаемую страну.')
        return result

    def research_market(self, countries, emit=lambda message: None, cancel=None, run_id=None):
        countries = self._countries(countries, preserve_order=True)
        providers = self._research_providers()
        if (not any(name in market_source_names() for name in providers) and run_id is None
                and not self._saved_run('market', None, countries)):
            raise self.no_sources_error('market')
        tasks = []
        eligible = {name: provider for name, provider in providers.items() if name in market_source_names()}
        if 'rss' in eligible:
            rss = eligible['rss']
            if callable(getattr(type(rss), 'market_inputs', None)):
                tasks.extend(self._market_feed_task(url, input_kind, country, countries, prefix)
                             for url, input_kind, country, prefix in rss.market_inputs(countries))
            else:
                tasks.append({'phase': 'search', 'provider': 'rss', 'query': '*:market-v3',
                              'country': countries[0], 'market': True, 'discover': True,
                              'selected_countries': countries})
        if 'procurement' in eligible:
            procurement = eligible['procurement']
            # Country-aware adapters resolve their own regional seed pages.
            # A legacy fixed-page adapter is scanned only once for all markets.
            scopes = countries if callable(getattr(type(procurement), 'urls_for', None)) else ['']
            pages = {}
            for country in scopes:
                for task in self._public_search_tasks('procurement', procurement, 'закупки товаров', country,
                                                      market=True, selected_countries=countries):
                    pages.setdefault(task['query'], task)
            tasks.extend(pages.values())
        if 'comtrade' in eligible and callable(getattr(type(eligible['comtrade']), 'market_search', None)):
            for product in ComtradeProvider.GOODS:
                tasks.extend(self._trade_tasks(product, countries))
        # Independent source tasks let a newly authorized API join a saved run.
        # Alternate categories/countries rather than exhausting a single country.
        gdelt_topics = set()
        for category in CATEGORIES:
            for country in countries:
                for name in eligible:
                    if name in ('rss', 'procurement', 'comtrade'):
                        continue
                    scope = countries if name in ('gdelt', 'tavily', 'exa', 'firecrawl', 'jina') else ()
                    if scope and country != scope[0]:
                        continue
                    if name == 'gdelt' and isinstance(eligible[name], GDELTProvider):
                        topic = GDELTProvider.topic_for(category)
                        if not topic or topic in gdelt_topics:
                            continue
                        gdelt_topics.add(topic)
                    # Broad discovery searches a category, not the conjunction
                    # of two unrelated products and several report keywords.
                    language = COUNTRY_LANGUAGES[country]
                    local_category = local_product_name(category, language)
                    places = ' OR '.join(f'"{item}"' for item in canonical_countries(scope))
                    query = f'{category} продажи объём ({places})' if len(scope) > 1 else f'{category} продажи объём {country}'
                    if len(scope) <= 1 and local_category and language in _MARKET_DEMAND_TERMS:
                        query = f'{local_category} {_MARKET_DEMAND_TERMS[language]} {COUNTRY_NAMES[country][-1]}'
                    if name == 'gdelt':
                        query = f'{category} спрос новости'
                    tasks.append({'phase': 'search', 'provider': name, 'query': query,
                                  'country': '' if scope else country, 'market': True,
                                  'selected_countries': countries})
        emit('Ищем актуальные товары и факты спроса.')
        return self._run('market', None, countries, tasks, eligible, emit, cancel, run_id=run_id)

    def resume_market(self, run_id, countries, emit=lambda message: None, cancel=None):
        return self.research_market(countries, emit, cancel, run_id=run_id)

    @staticmethod
    def _trade_tasks(product, countries):
        # The adapter's per-search limit is ten records. Separate bounded
        # scopes so selecting more countries cannot truncate the last markets.
        for offset in range(0, len(countries), 10):
            scope = countries[offset:offset + 10]
            yield {'phase': 'search', 'provider': 'comtrade', 'query': product,
                   'country': '', 'market': True, 'selected_countries': countries,
                   'search_scope': scope}

    @staticmethod
    def _market_feed_task(url, input_kind, country, countries, prefix=''):
        task = {'phase': 'search', 'provider': 'rss', 'query': url, 'country': country, 'market': True,
                'rss_input': input_kind, 'article_prefix': prefix, 'selected_countries': countries}
        if input_kind == 'statistics_portal':
            task['channel'] = input_kind
            task['statistics_portal'] = url
        return task

    def find_companies(self, product_id, countries, emit=lambda message: None, cancel=None, manual_url=None):
        countries = self._countries(countries)
        product = self.store.one('SELECT * FROM products WHERE id=?', (product_id,))
        if not product:
            raise ValueError('Сначала выберите или добавьте товар.')
        # Preserve the selected model in buyer search queries. The category
        # rules still classify this name through normalize_product as needed.
        product_name = product['name']
        providers = self._providers() if manual_url else self._research_providers()
        tasks = []
        if manual_url:
            url = validate_url(manual_url.strip())
            tasks.append({'phase': 'company', 'result': SearchResult(url, country=countries[0]).to_dict(), 'manual': True})
        else:
            if not any('companies' in ADAPTERS[name].capabilities for name in providers if name in ADAPTERS) and not self._saved_run('companies', product_id, countries):
                raise self.no_sources_error('companies')
            tasks = self._company_tasks(product_name, countries, providers)
        kind = 'manual:' + _key('', manual_url)[:12] if manual_url else 'companies'
        return self._run(kind, product_id, countries, tasks, providers, emit, cancel)

    def _company_tasks(self, product_name, countries, providers):
        tasks = []
        route = self._web_route(providers)
        kind = normalize_product(product_name)
        directions = buyer_segments(product_name)
        input_language = ('ru' if re.search(r'[А-Яа-яЁё]', product_name) else
                          'en' if product_name.isascii() else '')
        for country in countries:
            language = COUNTRY_LANGUAGES.get(country, 'en')
            localized = local_product_name(product_name, language, fallback=True)
            for provider in ('overpass', 'wikidata', 'mediawiki', 'rss', 'catalog', 'procurement'):
                if provider in providers:
                    if provider in ('catalog', 'procurement'):
                        tasks.extend(self._public_search_tasks(provider, providers[provider], product_name, country))
                        if provider == 'catalog' and isinstance(providers[provider], PublicPagesProvider):
                            tasks.extend({'phase': 'search', 'provider': provider, 'query': url,
                                'country': country, 'public_page': True, 'product_query': product_name,
                                'public_depth': 0, 'priority': 1}
                                for url in industry_catalogs(country, directions))
                    else:
                        tasks.append({'phase': 'search', 'provider': provider, 'query': product_name, 'country': country})
            if (input_language and input_language != language and kind not in PRODUCTS
                    and isinstance(providers.get('mediawiki'), MediaWikiProvider)):
                # Technical references often use the input language. They can
                # give a process to look for within the selected market.
                tasks.append({'phase': 'search', 'provider': 'mediawiki', 'query': product_name,
                              'country': country, 'channel': 'language:' + input_language})
            if language == 'ru' or kind in PRODUCTS or re.search(r'[А-Яа-яЁё]', product_name):
                for segment in directions:
                    for provider in route:
                        tasks.append({'phase': 'search', 'provider': provider,
                                      'query': self._buyer_query(product_name, segment, country), 'country': country})
            if language != 'ru':
                roles = _BUYER_ROLE_QUERIES.get(language, _BUYER_ROLE_QUERIES['en'])
                for provider in route:
                    for index, role in enumerate(roles):
                        tasks.append({'phase': 'search', 'provider': provider, 'query':
                                      f'{localized} {role} {COUNTRY_NAMES[country][-1]}',
                                      'country': country, 'priority': 1 + index})
                if not route and clean_text(localized) != clean_text(product_name):
                    tasks.extend({'phase': 'search', 'provider': provider, 'query': localized,
                                  'country': country, 'priority': 1}
                                 for provider in ('wikidata', 'mediawiki') if provider in providers)
                if language not in ('en', 'ro') and localized == product_name and re.search(r'[A-Za-z]', product_name):
                    for provider in route:
                        tasks.append({'phase': 'search', 'provider': provider, 'query':
                                      f'{product_name} distributor {COUNTRY_ENGLISH[country]}',
                                      'country': country, 'priority': 1})
            if 'gdelt' in providers:
                tasks.append({'phase': 'search', 'provider': 'gdelt', 'query': product_name, 'country': country})
        if (route or any(name in providers for name in ('wikidata', 'mediawiki', 'rss'))
                or callable(getattr(type(providers.get('overpass')), 'discover', None))):
            tasks.append({'phase': 'buyer_profile', 'product': product_name, 'countries': countries})
        return tasks

    @staticmethod
    def _buyer_query(product, segment, country):
        if COUNTRY_LANGUAGES.get(country) == 'ru':
            return f'{product} {segment} официальный сайт контакты {country}'
        region = country if re.search('[А-Яа-яЁё]', product + segment) else COUNTRY_NAMES.get(country, (country,))[-1]
        return f'{product} {segment} {region}'

    @staticmethod
    def _public_search_tasks(name, provider, query, country, **scope):
        task = {'phase': 'search', 'provider': name, 'query': query, 'country': country, **scope}
        if callable(getattr(provider, 'read', None)):
            urls = provider.urls_for([country]) if country and callable(getattr(type(provider), 'urls_for', None)) else provider.urls
            return [{**task, 'query': url, 'public_page': True, 'product_query': query, 'public_depth': 0}
                    for url in urls]
        return [task]

    def _prepare_buyer_queries(self, run_id, product_id, task, providers, blocked, emit):
        product = task['product']
        countries = task['countries']
        def available(name):
            return (name in providers and name not in blocked
                    and self._company_provider_ready_at(name, providers[name]) <= time.time())

        route = [name for name in self._web_route(providers) if available(name)]
        evidence = self.store.query('''SELECT source_id,excerpt FROM market_observations
            WHERE product_id=? AND metric!='demand_decline'
            AND country IN (SELECT value FROM json_each(?)) ORDER BY published_at DESC,id DESC LIMIT 5''',
                                    (product_id, json.dumps(countries, ensure_ascii=False)))
        discovered = self.store.db.execute("""SELECT DISTINCT s.id source_id,s.text excerpt,s.url
            FROM job_queue q JOIN sources s ON s.id=json_extract(q.payload,'$.source_id')
            WHERE q.run_id=? AND json_extract(q.payload,'$.phase')='discovery'
            ORDER BY s.id DESC""", (run_id,))
        first_party = []
        seen_domains = set()
        for row in discovered:
            domain = domain_of(row['url'])
            if domain in seen_domains:
                continue
            clauses = re.split(SENTENCE_BOUNDARY, row['excerpt'], flags=re.I)
            for index, clause in enumerate(clauses):
                if matches_product(product, clause):
                    excerpt = ' '.join(clauses[max(0, index - 1):index + 2])[:500]
                    first_party.append({'source_id': row['source_id'], 'excerpt': excerpt})
                    seen_domains.add(domain)
                    break
            if len(first_party) >= 8:
                break
        evidence = first_party + evidence
        application_sources = route + (['rss'] if available('rss') else [])
        if application_sources and normalize_product(product) not in PRODUCTS and not buyer_segments(
                product, evidence=[row['excerpt'] for row in evidence], technical_only=True):
            language = COUNTRY_LANGUAGES.get(countries[0], 'en')
            regional_query = buyer_application_query(product, language)
            hint_domains = set()
            application_domains = set()
            for name in application_sources:
                try:
                    query = product if name == 'rss' else regional_query
                    # RSS already scans the same regional feed for the bare
                    # product. Use the same cache entry as initial discovery.
                    limit = 10 if name == 'rss' else 4
                    results = self._search(name, providers[name], query, countries[0], limit=limit)
                except ProviderError:
                    continue
                for result in results:
                    snippet = ' '.join((result.title + '. ' + result.snippet).split())[:420]
                    if not matches_product(product, snippet):
                        continue
                    try:
                        url = validate_url(result.url)
                    except FetchError:
                        continue
                    domain = domain_of(url)
                    if domain in application_domains:
                        continue
                    application = next(documented_buyer_applications(product, snippet), None)
                    if not application and (domain in seen_domains or domain in hint_domains):
                        continue
                    sid = self.store.put_source(url, result.title, snippet)
                    if application:
                        application_domains.add(domain)
                        self._enqueue(run_id, {'phase': 'discovery', 'url': url, 'country': countries[0],
                                               'result': result.to_dict(), 'query': product})
                        evidence = [row for row in evidence if row['source_id'] != sid]
                    else:
                        hint_domains.add(domain)
                    if not any(row['source_id'] == sid for row in evidence):
                        evidence.insert(0, {'source_id': sid, 'excerpt': snippet})
                if any(next(documented_buyer_applications(product, row['excerpt']), None) for row in evidence):
                    break
        # Resolve a missing local product term from public entity labels.
        # Only a real Wikidata adapter can perform this optional operation.
        # Query hints are not company/product proof and never bypass fit rules.
        lookup = providers.get('wikidata')
        foreign = {COUNTRY_LANGUAGES.get(country, 'en') for country in countries} - {'ru'}
        kind = normalize_product(product)
        unresolved = {language for language in foreign
                      if not local_product_name(kind, language)}
        localized = {}
        if unresolved and isinstance(lookup, WikidataProvider) and available('wikidata'):
            try:
                localized = lookup.product_labels(product, unresolved)
            except ProviderError as exc:
                if isinstance(exc, RateLimitError):
                    self._record_status('wikidata', exc)
                    lane = ('source', 'wikidata')
                    self._market_cooldown[lane] = max(self._market_cooldown.get(lane, 0), time.time() + exc.retry_after)
                log_market('buyer_language_lookup_failed', run_id, adapter='wikidata',
                           reason=type(exc).__name__)
        for country in countries:
            language = COUNTRY_LANGUAGES.get(country, 'en')
            hint = localized.get(language, {})
            term = hint.get('name')
            if not term or clean_text(term) == clean_text(product):
                continue
            log_market('buyer_language_hint', run_id, country=country,
                       source=hint['source'])
            roles = _BUYER_ROLE_QUERIES.get(language, _BUYER_ROLE_QUERIES['en'])
            regional = route or [p for p in ('wikidata', 'mediawiki') if available(p)]
            for provider in regional:
                for query in ([f'{term} {role} {COUNTRY_NAMES[country][-1]}' for role in roles]
                              if provider in route else [term]):
                    self._enqueue(run_id, {'phase': 'search', 'provider': provider,
                        'query': query, 'country': country, 'priority': 3})
        directions = buyer_segments(product)
        segments = buyer_segments(product, evidence=[row['excerpt'] for row in evidence], technical_only=True)
        if not segments and evidence and route and (ai := self._semantic_service('ai.auto_assess')):
            self._check_cancelled()
            try:
                with self._research_ai_transport(ai):
                    segments = ai.review_buyer_segments(product, evidence)
            except (ValueError, RuntimeError) as exc:
                emit(str(exc))
        for country in countries:
            if 'overpass' in providers and 'overpass' not in blocked:
                ready = self.store.one("""SELECT COUNT(*) n FROM job_companies jc
                    JOIN company_fit f ON f.company_id=jc.company_id AND f.product_id=?
                    JOIN companies c ON c.id=jc.company_id
                    WHERE jc.run_id=? AND f.status='FIT' AND c.country=?""",
                                       (product_id, run_id, country))['n']
                for channel in ('related', 'wholesale', 'national') if ready < 8 else ('related', 'national'):
                    self._enqueue(run_id, {'phase': 'search', 'provider': 'overpass',
                        'query': product, 'country': country, 'channel': channel, 'priority': 3})
            if isinstance(providers.get('catalog'), PublicPagesProvider) and 'catalog' not in blocked:
                existing_catalogs = set(providers['catalog'].urls_for([country]))
                for url in industry_catalogs(country, segments):
                    if url not in existing_catalogs:
                        self._enqueue(run_id, {'phase': 'search', 'provider': 'catalog', 'query': url,
                            'country': country, 'product_query': product, 'public_page': True,
                            'public_depth': 0, 'priority': 3})
            for segment in segments:
                # A potential buyer can be indexed by its business activity,
                # without mentioning the purchased material. Treat these hits
                # only as candidates; the normal product/identity checks remain.
                for name in ('wikidata', 'mediawiki', 'rss'):
                    if available(name):
                        self._enqueue(run_id, {'phase': 'search', 'provider': name,
                            'query': segment, 'country': country, 'priority': 3})
                # The initial plan already covers product + established segments.
                if segment in directions:
                    query = self._buyer_query(product, segment, country)
                elif COUNTRY_LANGUAGES[country] == 'ru':
                    query = f'{segment} {country} официальный сайт'
                else:
                    query = f'{segment} {COUNTRY_NAMES[country][-1]}'
                for name in route:
                    self._enqueue(run_id, {'phase': 'search', 'provider': name,
                        'query': query, 'country': country, 'priority': 3})
        if segments:
            emit('Уточнены направления применения товара для поиска компаний.')

    def _buyer_followups(self, run_id, product_id, countries, providers, blocked):
        web = self._web_route(providers)
        route = [name for name in (*web, 'rss', 'wikidata', 'mediawiki') if name in providers and name not in blocked
                 and name not in self._unavailable and self._company_provider_ready_at(name, providers[name]) <= time.time()]
        if not route or product_id is None:
            return False
        product = self.store.one('SELECT name FROM products WHERE id=?', (product_id,))['name']
        route.sort(key=lambda name: name not in self._responded)
        used = {(row['country'], buyer_application_key(row['direction']), row['provider'])
                for row in self.store.query("""SELECT
            json_extract(payload,'$.provider') provider,
            json_extract(payload,'$.country') country, json_extract(payload,'$.application.direction') direction
            FROM job_queue WHERE run_id=? AND json_extract(payload,'$.phase')='search'
                AND json_extract(payload,'$.application.direction') IS NOT NULL
                AND COALESCE(json_extract(payload,'$.entity_lookup'),0)=0""", (run_id,))}
        candidates = defaultdict(dict)
        for row in self.store.query("""SELECT payload FROM job_queue WHERE run_id=? AND status='done'
                AND json_extract(payload,'$.application_hints') IS NOT NULL ORDER BY id""", (run_id,)):
            payload = json.loads(row['payload'])
            country = payload.get('country')
            if country not in countries:
                continue
            for direction, quote in payload['application_hints']:
                key = buyer_application_key(direction)
                if key and any((country, key, name) not in used for name in route):
                    candidates[country].setdefault(key, {})[domain_of(payload['url'])] = {
                        'direction': direction, 'quote': quote, 'source_id': payload['source_id'],
                        'url': payload['url']}
        if not candidates:
            return False
        verified = self.store.query("""SELECT c.country,f.activity_profile FROM job_companies j
            JOIN companies c ON c.id=j.company_id JOIN company_fit f ON f.company_id=c.id
            WHERE j.run_id=? AND f.product_id=? AND f.status='FIT'""", (run_id, product_id))
        supported = {(row['country'], buyer_application_key(direction)) for row in verified
                     for fact in json.loads(row['activity_profile'] or '{}').get('activities', [])
                     if fact.get('code') == 'product_application'
                     for direction, _ in documented_buyer_applications(product, fact.get('quote') or '')}
        added = False
        for country in sorted(candidates, key=lambda country: sum(code == country for code, _, _ in used)):
            choices = candidates[country]
            for direction in sorted(choices, key=lambda item: -len(choices[item])):
                application = next(iter(choices[direction].values()))
                if (country, direction) in supported:
                    continue
                source = next(name for name in route if (country, direction, name) not in used)
                region = COUNTRY_NAMES[country][-1]
                query = f'"{direction}" {region}' if source in web else direction
                if self._enqueue(run_id, {'phase': 'search', 'provider': source, 'query': query,
                        'country': country, 'product_query': product, 'application': application, 'priority': 3}):
                    added = True
                    break
        return added

    def _saved_run(self, kind, product_id, countries):
        if kind == 'market':
            latest = self.store.one("""SELECT id,status,reason,EXISTS(SELECT 1 FROM job_queue q
                WHERE q.run_id=job_runs.id AND q.status IN ('running','pending','deferred')) AS queued,
                (julianday(created_at)<julianday('now', ?)) AS old,
                EXISTS(SELECT 1 FROM job_queue q WHERE q.run_id=job_runs.id
                    AND q.status IN ('pending','deferred','running')
                    AND COALESCE(json_extract(q.payload,'$.phase'),'')!='search') AS local_work FROM job_runs
                WHERE kind='market' AND product_id IS NULL AND countries=? ORDER BY id DESC LIMIT 1""",
                                    (f'-{SOURCE_PAUSE_RECOVERY_HOURS} hours',
                                     json.dumps(canonical_countries(countries), ensure_ascii=False)))
            if latest and latest['old'] and not latest['local_work'] and latest['reason'] in MARKET_COOLDOWN_REASONS:
                return None
            if latest and latest['reason'] != 'user' and latest['status'] in (
                    'paused', 'interrupted', 'failed', 'running', 'complete_partial'):
                return latest
            if latest and latest['reason'] != 'user' and latest['queued'] and (
                    latest['reason'] in ('discovery_limited', 'cooldown') or latest['status'] == 'complete'):
                return latest
            return None
        if kind != 'companies':
            return self.store.one("""SELECT id FROM job_runs WHERE kind=? AND product_id IS ? AND countries=?
                AND status IN ('paused','interrupted','failed','running','complete_partial') AND reason!='user'
                AND (status!='complete_partial' OR EXISTS(
                    SELECT 1 FROM job_queue q WHERE q.run_id=job_runs.id AND q.status!='done'))
                ORDER BY id DESC LIMIT 1""", (kind, product_id, json.dumps(countries, ensure_ascii=False)))
        latest = self.store.one("""SELECT id,status,reason FROM job_runs
            WHERE kind=? AND product_id IS ? AND countries=? ORDER BY id DESC LIMIT 1""",
                               (kind, product_id, json.dumps(countries, ensure_ascii=False)))
        if not latest or latest['reason'] == 'user':
            return None
        if latest['reason'] in ('cooldown', 'source_cooldown', 'company_sources_limited'):
            ready = self.company_recovery_at(latest['id'])
            return latest if ready is not None and ready <= time.time() else None
        if latest['status'] in ('paused', 'interrupted', 'failed', 'running'):
            return latest
        if latest['status'] == 'complete_partial' and self.store.one(
                "SELECT 1 FROM job_queue WHERE run_id=? AND status!='done' LIMIT 1", (latest['id'],)):
            return latest
        return None

    def resume_companies(self, run_id, product_id, countries, emit=lambda message: None, cancel=None):
        countries = self._countries(countries)
        run = self.store.one("""SELECT * FROM job_runs WHERE id=? AND product_id=?
            AND (kind='companies' OR kind LIKE 'manual:%') AND reason!='user'
            AND (status IN ('paused','interrupted','failed','running','complete_partial')
                 OR (kind='companies' AND status='complete' AND reason='company_sources_limited'))""",
                             (run_id, product_id))
        if not run or saved_research_countries(run['countries']) != countries:
            raise ValueError('Сохранённое исследование не найдено или уже завершено.')
        if run['reason'] == 'company_sources_limited':
            ready = self.company_recovery_at(run_id)
            if ready is None or ready > time.time():
                raise ValueError('Сохранённые источники пока недоступны. Можно начать новый поиск.')
        providers = self._research_providers() if run['kind'] == 'companies' else self._providers()
        product = self.store.one('SELECT name FROM products WHERE id=?', (product_id,))
        tasks = self._company_tasks(product['name'], countries, providers) if run['kind'] == 'companies' else []
        return self._run(run['kind'], product_id, countries, tasks, providers, emit, cancel, run_id=run_id)

    def _market_followups(self, run_id, countries, providers, blocked):
        """Give regions with fewer verified goods their own bounded expansion."""
        marker = 'research.followups.v3.' + str(run_id)
        planned = self.store.get_setting(marker, None)
        previous = self.store.get_setting('research.followups.v2.' + str(run_id), [])
        if not isinstance(planned, list):
            planned = []
        if not isinstance(previous, list):
            previous = []
        discovery_sources = self._web_route(providers) + ['gdelt']
        rss = providers.get('rss')
        if callable(getattr(type(rss), 'market_expansion_inputs', None)):
            discovery_sources.append('rss')
        sources = [name for name in discovery_sources if name in providers and name not in planned
                   and self._market_adapter_ready(name, blocked)]
        trade_expansion = ('comtrade' in providers and 'comtrade' not in planned
                           and self._market_adapter_ready('comtrade', blocked))
        reserve = self.store.query("""WITH budget(remaining) AS (
            SELECT ? - COUNT(*) FROM job_queue WHERE run_id=?
                AND task_key GLOB 'market_reserve:*' AND status='done')
            SELECT held.id,held.payload,budget.remaining FROM job_queue held CROSS JOIN budget
            WHERE held.run_id=? AND held.status='reserve' AND budget.remaining>0
                AND NOT EXISTS(SELECT 1 FROM job_queue page WHERE page.run_id=held.run_id
                    AND page.task_key='market_page:' || SUBSTR(held.task_key,LENGTH('market_reserve:')+1))""",
                                   (min(MARKET_RESERVE_LIMIT, 2 * len(countries)), run_id, run_id))
        if not sources and not trade_expansion and not reserve:
            return self._confirm_discovered_market_signals(run_id, countries, providers, blocked)
        earliest = (datetime.now(timezone.utc) - timedelta(days=MARKET_ACTIVITY_DAYS)).date()
        stored_rows = self.store.query("""SELECT p.name, o.country, COUNT(DISTINCT o.event_key) AS count
            FROM market_observations o JOIN products p ON p.id=o.product_id
            WHERE o.country IN (""" + ','.join('?' for _ in countries) + """) AND
            o.metric NOT IN ('demand_decline','imports') AND
            (o.published_at>=? OR (o.published_at='' AND o.period>=?))
            GROUP BY p.id,o.country""", (*countries, earliest.isoformat(), str(earliest.year)))
        rows = []
        for row in stored_rows:
            try:
                validate_product_name(row['name'])
            except ValueError:
                continue
            rows.append(row)
        represented = {country: set() for country in countries}
        ranking = market_ranking(self.store, countries, limit=max(10, len(rows)), assessment=False)
        for row in ranking['rows']:
            for market in row['index_inputs']:
                if market['index'] is not None and (product := market_product_kind(row['name'])):
                    represented[market['country']].add(product)
        deficient = [country for country in sorted(countries, key=lambda item: len(represented[item]))
                     if len(represented[country]) < 10]
        thin = {market['country'] for row in ranking['rows'][:10] for market in row['index_inputs']
                if _market_confirmation_needed(market)}
        expansion_regions = [country for country in countries if country in deficient or country in thin]
        if reserve and expansion_regions and self._admit_market_reserve(run_id, expansion_regions, reserve):
            return True
        added = False
        if trade_expansion:
            # Imports are auxiliary evidence for already identified goods, not
            # a way to invent demand from an arbitrary commodity heading.
            for product in list(dict.fromkeys(row['name'] for row in rows))[:20]:
                if product not in ComtradeProvider.GOODS:
                    for task in self._trade_tasks(product, countries):
                        self._enqueue(run_id, task)
                        added = True
            planned.append('comtrade')
        if 'rss' in sources:
            for url, input_kind, country, prefix in rss.market_expansion_inputs(expansion_regions):
                self._enqueue(run_id, self._market_feed_task(url, input_kind, country, countries, prefix))
                added = True
        gaps = deficient or expansion_regions
        by_region = {country: [] for country in gaps}
        candidates = defaultdict(list)
        for row in (*ranking['unscored_groups'], *ranking['rows']):
            for market in row['index_inputs']:
                country = market['country']
                if country in by_region and market['index'] is None and not market['contradictory']:
                    candidates[country].append((market['independent_publishers'],
                                                len(market['activity_sources']), row['name']))
        promising = {country: [name for _, _, name in sorted(items, reverse=True)[:2]]
                     for country, items in candidates.items()}
        web_sources = [source for source in self._web_route(providers) if source in sources and source not in previous]
        useful = (getattr(self, '_market_metrics', None) or {}).get('useful', {})
        preferred = max(web_sources, key=lambda source: (useful.get(source, 0), source in self._responded), default=None)
        for goods in CATEGORIES.values():
            for country, queries in by_region.items():
                missing = [good for good in goods if good not in represented[country]]
                queries.extend(tuple(missing[i:i + 3]) for i in range(0, len(missing), 3))
        for source in sources:
            if source in ('gdelt', 'rss') or source in previous:
                continue
            queries_by_country = {
                country: ([(tuple(promising[country]), True)] if source == preferred and country in promising else [])
                         + [(goods, False) for goods in queries]
                for country, queries in by_region.items()
            }
            # Combine markets with the same gap when the adapter accepts a
            # broad query. Give all deficient markets a first turn before any
            # of them receives a second category query.
            budget = max(8, len(gaps))
            for offset in range(max(map(len, queries_by_country.values()), default=0)):
                grouped = {}
                for country, queries in queries_by_country.items():
                    if offset < len(queries):
                        scope = country if source in ('serper', 'exa') else ''
                        grouped.setdefault((queries[offset], scope), []).append(country)
                for ((goods, verify_signal), scope), regions in grouped.items():
                    language = COUNTRY_LANGUAGES[regions[0]] if len(regions) == 1 else 'ru'
                    localized = [local_product_name(good, language) for good in goods]
                    terms = ' OR '.join(f'"{good}"' for good in (localized if all(localized) else goods))
                    geography = scope or '(' + ' OR '.join('"' + item + '"' for item in regions) + ')'
                    demand = _MARKET_DEMAND_TERMS.get(language) if all(localized) else None
                    if demand:
                        geography = COUNTRY_NAMES[regions[0]][-1]
                    elif verify_signal:
                        demand = 'объём продаж или закупок статистика'
                    self._enqueue(run_id, {'phase': 'search', 'provider': source,
                        'query': f'({terms}) {demand or "спрос"} {geography}',
                        'country': scope, 'market': True, 'followup': True,
                        'selected_countries': countries})
                    added = True
                    budget -= 1
                    if not budget:
                        break
                if not budget:
                    break
        # A supported but uncommon product may warrant its own evidence query.
        # One sweep per provider keeps this from becoming recursive discovery.
        researched = {name for names in promising.values() for name in names} if preferred else set()
        emerging = list(dict.fromkeys(row['name'] for row in rows if row['name'] not in researched
                                      and normalize_product(row['name']) not in PRODUCTS
                                      and row['count'] < 2))
        if 'gdelt' in sources:
            targeted = set()
            if not preferred:
                for country, goods in promising.items():
                    candidate = next((name for name in goods if GDELTProvider.product_topic(name)), '')
                    if candidate and len(targeted) < 6 and self._enqueue_gdelt_followups(
                            run_id, countries, [candidate], search_scope=[country]):
                        targeted.add(candidate)
                        added = True
            remaining = [name for name in emerging if name not in targeted]
            added |= self._enqueue_gdelt_followups(run_id, countries, remaining[:6 - len(targeted)])
            if gaps and 'gdelt' not in previous:
                gdelt_goods = [good for goods in CATEGORIES.values() for good in goods
                               if good not in targeted and GDELTProvider.product_topic(good)
                               and any(good not in represented[country] for country in gaps)]
                added |= self._enqueue_gdelt_followups(run_id, countries, gdelt_goods[:6], search_scope=gaps)
        for source in sources:
            if source not in self._web_route(providers):
                continue
            geography = ' OR '.join('"' + item + '"' for item in countries)
            for offset in range(0, min(6, len(emerging)), 3):
                terms = ' OR '.join('"' + product + '"' for product in emerging[offset:offset + 3])
                self._enqueue(run_id, {'phase': 'search', 'provider': source,
                    'query': f'({terms}) спрос ({geography})',
                    'country': '', 'market': True, 'followup': True, 'selected_countries': countries})
                added = True
        # Commit marker after enqueueing. A crash before it is harmless because
        # the durable task identity prevents duplicates.
        if sources or trade_expansion:
            self.store.set_setting(marker, planned + sources)
        return added or self._confirm_discovered_market_signals(run_id, countries, providers, blocked)

    def _market_adapter_ready(self, name, blocked):
        now = time.time()
        return (name not in blocked and name not in self._unavailable
                and self.provider_status(name).get('retry_until', 0) <= now
                and getattr(self, '_market_cooldown', {}).get(('adapter', name), 0) <= now)

    def _market_confirmation_yields(self, run_id):
        rows = self.store.query("""WITH confirmation AS (
            SELECT json_extract(payload,'$.result.metadata.signal_confirmation_key') AS query_key,
                json_extract(payload,'$.result.metadata.signal_confirmation_adapter') AS adapter,
                json_extract(payload,'$.result.metadata.signal_confirmation') AS product,
                json_extract(payload,'$.result.metadata.signal_confirmation_country') AS country,
                json_extract(payload,'$.result.metadata.market_source_id') AS source_id
            FROM job_queue WHERE run_id=? AND status='done' AND json_extract(payload,'$.phase')='market_page'
                AND query_key IS NOT NULL AND source_id IS NOT NULL)
            SELECT o.*,s.url,c.query_key,c.adapter
            FROM market_observations o JOIN products p ON p.id=o.product_id
            JOIN sources s ON s.id=o.source_id JOIN job_runs r ON r.id=?
            LEFT JOIN confirmation c ON c.product=p.name AND c.country=o.country AND c.source_id=o.source_id
                AND o.created_at>=r.created_at
            WHERE o.measured=1 AND o.approximate=0 AND o.value IS NOT NULL
                AND o.metric NOT IN ('imports','demand_decline')
                AND EXISTS (SELECT 1 FROM confirmation t WHERE t.product=p.name AND t.country=o.country)
            ORDER BY o.created_at,o.id""", (run_id, run_id))
        as_of = datetime.now(timezone.utc)
        events, publishers, yielding = defaultdict(set), defaultdict(set), {}
        for row in rows:
            if not _current_fact(row, as_of):
                continue
            target = row['product_id'], row['country']
            event = _evidence_key(row)
            publisher = domain_of(row['url'])
            if (row['query_key'] and publisher and publisher not in publishers[target]
                    and event not in events[target]):
                yielding[row['query_key']] = row
            if event not in events[target] and publisher:
                publishers[target].add(publisher)
            events[target].add(event)
        return list(yielding.values())

    def _confirm_discovered_market_signals(self, run_id, countries, providers, blocked):
        web = [name for name in self._web_route(providers) if self._market_adapter_ready(name, blocked)]
        alternatives = []
        for name in ('gdelt', 'rss'):
            provider = providers.get(name)
            if (provider is not None and callable(getattr(provider, 'search', None))
                    and self._market_adapter_ready(name, blocked)):
                alternatives.append(name)
        if not web and not alternatives:
            return False
        attempted = self.store.query("""SELECT status,json_extract(payload,'$.country') country,
            json_extract(payload,'$.provider') provider, json_extract(payload,'$.query') query,
            json_extract(payload,'$.confirmation_product') product
            FROM job_queue WHERE run_id=? AND json_extract(payload,'$.followup')='confirm_signal'""", (run_id,))
        active = {(row['country'], row['product']) for row in attempted if row['status'] in ('pending', 'running')}
        active.update((row['country'], row['product']) for row in self.store.query("""SELECT
            json_extract(payload,'$.result.metadata.signal_confirmation_country') country,
            json_extract(payload,'$.result.metadata.signal_confirmation') product
            FROM job_queue WHERE run_id=? AND status IN ('pending','running')
            AND json_extract(payload,'$.phase')='market_page'
            AND json_extract(payload,'$.result.metadata.signal_confirmation') IS NOT NULL""", (run_id,)))
        # A query earns more work only when a distinct publication supplies a
        # new exact observation for the queried product and market. A reprint,
        # another product in the same article, and a cached hit earn nothing.
        yielding = self._market_confirmation_yields(run_id) if attempted else ()
        bonus = min(MARKET_CONFIRMATION_LIMIT, 2 * len(yielding))
        budget = MARKET_CONFIRMATION_LIMIT + bonus - len(attempted)
        if budget <= 0:
            return False
        confirmed_sources = {row['source_id'] for row in self.store.query("""SELECT DISTINCT
            json_extract(payload,'$.result.metadata.market_source_id') AS source_id
            FROM job_queue WHERE run_id=? AND status='done' AND json_extract(payload,'$.phase')='market_page'
                AND json_extract(payload,'$.result.metadata.signal_confirmation') IS NULL
                AND json_extract(payload,'$.result.metadata.market_source_id') IS NOT NULL""", (run_id,))}
        products = self.store.one('SELECT COUNT(DISTINCT product_id) AS n FROM market_observations')['n']
        ranking = market_ranking(self.store, countries, limit=max(10, products), assessment=False, scoped=True)
        measured = Counter(market['country'] for row in ranking.get('rows', ())
                           for market in row.get('index_inputs', ()) if market['index'] is not None)
        prospects = defaultdict(list)
        for row in ranking.get('rows', ())[:10]:
            for market in row.get('index_inputs', ()):
                if _market_confirmation_needed(market):
                    publishers = market.get('exact_origin_publishers',
                                            market.get('exact_evidence_publishers', market.get('evidence_publishers', ())))
                    prospects[market['country']].append((0, row['name'], publishers))
        for row in ranking.get('unscored_groups', ()):
            for market in row.get('index_inputs', ()):
                country = market['country']
                if (country in countries and not market['contradictory']
                        and confirmed_sources.intersection(market['activity_sources'])):
                    publishers = market.get('exact_origin_publishers',
                                            market.get('exact_evidence_publishers', market.get('evidence_publishers', ())))
                    prospects[country].append((len(market['activity_sources']), row['name'], publishers))
        useful = self._market_metrics['useful'] if getattr(self, '_market_metrics', None) else {}
        yield_by_adapter = Counter(row['adapter'] for row in yielding)
        web.sort(key=lambda name: (yield_by_adapter[name], useful.get(name, 0), name in self._responded), reverse=True)
        existing = Counter(row['country'] for row in attempted)
        tried = Counter((row['country'], row['product'] or row['query']) for row in attempted)
        used = Counter((row['country'], row['product'] or row['query'], row['provider']) for row in attempted)
        used_queries = {(row['country'], row['product'] or row['query'], row['provider'], row['query'])
                        for row in attempted}
        added = False
        for country in sorted(prospects, key=lambda item: (existing[item], measured[item])):
            language = COUNTRY_LANGUAGES[country]
            # Survey several products first, then test alternate methods on
            # the most promising instead of spending the whole base budget on
            # one query per row of a single publisher's report.
            depth = existing[country] >= MARKET_CONFIRMATION_LIMIT // 2 and bool(web or 'gdelt' in alternatives)
            choices = sorted(prospects[country], key=lambda item: (
                tried[country, item[1]] != 1 if depth else tried[country, item[1]], item[0]))
            for unscored_sources, product, publishers in choices:
                # Let the current verification publish its evidence before
                # deciding whether this target needs a second external search.
                if (country, product) in active:
                    continue
                localized = local_product_name(product, language)
                terms = _MARKET_DEMAND_TERMS.get(language) if localized else None
                sales = (f'"{localized}" {terms} {COUNTRY_NAMES[country][-1]}' if terms else
                         f'"{product}" объём продаж {country}')
                english = local_product_name(product, 'en')
                purchases = (f'"{english}" procurement contracts sales statistics {COUNTRY_ENGLISH[country]}'
                             if english else f'"{product}" закупки торговые сделки {country}')
                prior = tried[country, product]
                # The RSS discovery lane includes regional statistics and
                # feeds. Its successes do not predict the generic RSS search.
                queries = [(source, sales if turn == 0 else purchases) for turn, source in enumerate(web)]
                if 'gdelt' in alternatives:
                    gdelt_query = product if GDELTProvider.topic_for(product) else english
                    if gdelt_query:
                        queries.append(('gdelt', gdelt_query))
                if 'rss' in alternatives:
                    queries.append(('rss', localized or product))
                retry_web = web[0] if web and not unscored_sources else None
                if retry_web:
                    queries.append((retry_web, purchases))
                for source, query in queries:
                    identity = (country, product, source)
                    if used[identity] >= (2 if source == retry_web else 1) or (*identity, query) in used_queries:
                        continue
                    task = {'phase': 'search', 'provider': source, 'query': query,
                            'confirmation_product': product, 'confirmation_variant': prior,
                            'country': country, 'market': True, 'followup': 'confirm_signal',
                            'selected_countries': countries, 'priority': 1}
                    if source == 'gdelt':
                        task['search_scope'] = [country]
                    if publishers:
                        task['exclude_domains'] = sorted(set(publishers))
                    if self._enqueue(run_id, task):
                        break
                else:
                    continue
                added = True
                self._market_count('confirmation_tasks')
                budget -= 1
                if not budget:
                    return True
                break
        return added

    def _admit_market_reserve(self, run_id, deficient, reserve):
        """Use a few weaker hits once regular work offers no ready job."""
        budget = min(reserve[0]['remaining'], MARKET_PASS_REQUESTS - self._requests, MARKET_SOURCE_WORKERS)
        if budget <= 0 or (self._market_deadline and time.monotonic() >= self._market_deadline):
            return False
        candidates = []
        for row in reserve:
            task = json.loads(row['payload'])
            country = self._market_task_country(task)
            if not country or country in deficient:
                priority = task['result']['metadata']['reserve_priority']
                candidates.append((-priority, not country, row['id'], country, task))
        selected = {}
        for _, _, row_id, country, task in sorted(candidates):
            selected.setdefault(country, (row_id, task))
        batch = list(selected.values())[:budget]
        if not batch:
            return False
        with self.store.db as db:
            for row_id, task in batch:
                self._enqueue(run_id, {**task, 'phase': 'market_page'}, connection=db)
                db.execute("UPDATE job_queue SET status='done' WHERE id=?", (row_id,))
        self._market_count('reserve_pages_admitted', len(batch))
        return True

    def _enqueue_gdelt_followups(self, run_id, countries, goods, *, search_scope=None):
        # Use only curated mappings for new products. Reuse earlier tasks for
        # the same English query and country scope, including saved v2 plans.
        topics = [(good, GDELTProvider.product_topic(good)) for good in goods]
        if not any(topic for _, topic in topics):
            return False
        scope = sorted(set(search_scope or countries))
        existing = set()
        for row in self.store.query("""SELECT payload FROM job_queue WHERE run_id=?
                AND json_extract(payload,'$.provider')='gdelt' AND json_extract(payload,'$.phase')='search'""", (run_id,)):
            task = json.loads(row['payload'])
            if sorted(set(task.get('search_scope') or task.get('selected_countries') or (task['country'],))) == scope:
                existing.add(GDELTProvider.topic_for(task['query']))
        added = False
        for good, topic in topics:
            if topic and topic not in existing:
                self._enqueue(run_id, {'phase': 'search', 'provider': 'gdelt', 'query': good,
                    'country': scope[0] if len(scope) == 1 else '', 'market': True, 'followup': True,
                    'search_scope': scope, 'selected_countries': countries})
                existing.add(topic)
                added = True
        return added

    def _review_market(self, countries, emit):
        ai = self._semantic_service('ai.market_review')
        if ai is None:
            return
        with self._research_ai_transport(ai, self._market_deadline):
            if (getattr(self, '_active_run_id', None) is not None
                    and callable(getattr(ai, 'review_product_names', None))):
                try:
                    self._review_unknown_products(ai, countries, emit)
                except Paused:
                    raise
                except (ValueError, RuntimeError):
                    self._market_count('ai_unavailable')
            self._review_saved_market(ai, countries, emit)

    def _review_saved_market(self, ai, countries, emit):
        facts = market_assessment_facts(self.store, countries)
        if not facts:
            return
        key = market_assessment_key(countries)
        cached = self._cache(key) or {}
        if cached.get('facts') == facts and cached.get('complete'):
            return
        ids = set(list(dict.fromkeys(fact['product_id'] for fact in facts))[:6])
        self._check_cancelled()
        try:
            reviews = ai.review_market([fact for fact in facts if fact['product_id'] in ids])
        except Paused:
            raise
        except (ValueError, RuntimeError):
            self._market_count('ai_unavailable')
            return
        reviews = [row for row in reviews if row['product_id'] in ids]
        if reviews:
            self._put_cache(key, dict(facts=facts, reviews=reviews, complete=True), ttl=7 * 86400)
            self._market_count('ai_annotations', len(reviews))

    def _review_unknown_products(self, ai, countries, emit):
        """Re-read saved research sources after collection, without another crawl."""
        run_id = getattr(self, '_active_run_id', None)
        if run_id is None:
            return
        sources = self.store.query("""SELECT DISTINCT s.* FROM sources s JOIN job_queue q
            ON s.id=json_extract(q.payload,'$.result.metadata.market_source_id')
                OR s.url=json_extract(q.payload,'$.result.url')
            WHERE q.run_id=? AND json_extract(q.payload,'$.phase')='market_page'
            ORDER BY s.id DESC LIMIT 12""", (run_id,))
        candidates, seen = [], set()
        for source in sources:
            self._check_cancelled()
            for item in unresolved_product_candidates(source['text']):
                identity = (item['name'], item['context'])
                if identity in seen:
                    continue
                facts = extract_observations(item['name'], source['text'], published_at=source['published_at'],
                                             title=source['title'])
                if not any(fact['country'] in countries for fact in facts):
                    continue
                seen.add(identity)
                candidates.append({**item, 'source_id': source['id']})
        by_id = {source['id']: source for source in sources}
        if not candidates:
            return
        self._check_cancelled()
        emit('GigaChat проверяет неоднозначные названия из сохранённых фактов.')
        for item in ai.review_product_names(candidates[:6]):
            source = by_id[item['source_id']]
            self._market_evidence(SearchResult(source['url'], source['title'], source['text'],
                published_at=source['published_at'], metadata={
                    'product': item['kind'], 'selected_countries': countries}),
                emit, prepared_source=source['id'])

    _market_source_lane = staticmethod(market_source_lane)

    @staticmethod
    def _company_source_lane(task):
        if task['phase'] == 'search':
            if task.get('public_page'):
                return ('site', domain_of(task['query']))
            return ('source', task['provider'])
        if task['phase'] in ('company', 'discovery'):
            return ('site', domain_of(task.get('url') or task.get('result', {}).get('url', '')))
        return None

    def _company_provider_ready_at(self, name, provider, *, keys=None):
        state = self.provider_status(name) if keys is None else self.provider_status(name, keys=keys)
        ready = state.get('retry_until', 0) if (
            state.get('status') == RateLimitError.status or state.get('access_verification')
            or state.get('server_retry_after')) else 0
        if name == 'gdelt':
            ready = max(ready, _saved_status(self.store.get_setting('search.gdelt_pause', {})).get('retry_until', 0))
        if isinstance(provider, OverpassProvider):
            delay = provider.retry_delay()
            if delay:
                # The adapter's per-mirror deadlines are more precise than a
                # provider status originating from only one of those mirrors.
                return time.time() + delay
        return ready

    def company_recovery_at(self, run_id, *, keys=None):
        """Return the earliest executable task within the session's recovery horizon."""
        run = self.store.one('SELECT countries FROM job_runs WHERE id=?', (run_id,))
        countries = set(saved_research_countries(run['countries'])) if run else set()
        if not countries:
            return None
        providers = self._research_providers() if keys is None else self._research_providers(keys=keys)
        cooldown = {('source', name): self._company_provider_ready_at(name, provider, keys=keys)
                    for name, provider in providers.items()}
        ready = []
        rows = self.store.query("""SELECT status,payload FROM job_queue WHERE run_id=?
            AND (status IN ('pending','deferred','running')
                 OR json_extract(payload,'$.lane_ready_at')>?)""", (run_id, time.time()))
        tasks = [(row['status'], json.loads(row['payload'])) for row in rows]
        for _, task in tasks:
            if 'lane_ready_at' in task and (lane := self._company_source_lane(task)):
                cooldown[lane] = max(cooldown.get(lane, 0), task['lane_ready_at'])
        for status, task in tasks:
            if status not in ('pending', 'deferred', 'running') or task.get('phase') not in ('search', 'discovery', 'company'):
                continue
            country = task.get('country') or task.get('result', {}).get('country')
            if country and not countries.intersection(canonical_countries([country])):
                continue
            lane = self._company_source_lane(task)
            deadline = max(task.get('ready_at', 0), cooldown.get(lane, 0))
            if task['phase'] == 'search':
                name = task['provider']
                if name == 'web':
                    candidates = [p for p in task.get('route', self._web_route(providers)) if p in providers]
                    if not candidates:
                        continue
                    deadline = max(deadline, min(cooldown.get(('source', p), 0) for p in candidates))
                elif name not in providers or (task.get('public_page') and not self._public_task_allowed(task, providers[name])):
                    continue
                elif name == 'gdelt' and isinstance(providers[name], GDELTProvider) and not providers[name].topic_for(task['query']):
                    continue
            ready.append(deadline)
        horizon = time.time() + SOURCE_PAUSE_RECOVERY_HOURS * 3600
        return min((deadline for deadline in ready if deadline <= horizon), default=None)

    def _market_queue_failure(self, row, payload, source, exc, blocked):
        transient = isinstance(exc, (TransientProviderError, TransientFetchError, InvalidResponseError))
        market = self._active_kind == 'market'
        lane = row.get('_lane')
        if isinstance(exc, TransientProviderError) and exc.cooldown_active:
            ready = time.time() + max(.01, exc.retry_after)
            payload.update(ready_at=ready, outcome='deferred')
            if lane:
                payload['lane_ready_at'] = ready
                self._market_cooldown[lane] = max(self._market_cooldown.get(lane, 0), ready)
            self.store.execute("UPDATE job_queue SET status='pending',payload=? WHERE id=?",
                               (json.dumps(payload, ensure_ascii=False), row['id']))
            return True
        attempt = int(payload.get('failures', 0)) + 1
        payload['failures'] = attempt
        delay = getattr(exc, 'retry_after', 0) or 2
        delay = max(0, delay) if math.isfinite(delay) else 60
        if source != 'gdelt' and isinstance(exc, (TransientProviderError, InvalidResponseError)) and not isinstance(exc, RateLimitError):
            delay = max(min(delay, 4), exc.server_retry_after)
        retry = transient and attempt < TASK_RETRY_LIMIT
        failures = 0
        if transient and not isinstance(exc, LocalCapacityError) and lane and lane[0] in ('adapter', 'source'):
            self._market_adapter_failures[lane] += 1
            failures = self._market_adapter_failures[lane]
            payload.update(adapter_failure_streak=failures, adapter_attempted_at=time.time())
            if failures >= ADAPTER_MAX_FAILURES:
                self._unavailable.add(source)
                if not market:
                    blocked.add(source)
                    retry = False
                log_market('adapter_unavailable', self._active_run_id, source=source,
                           reason='repeated_unavailability', attempts=failures)
        if transient:
            payload['ready_at'] = time.time() + delay
        else:
            payload.pop('ready_at', None)
        if source and isinstance(exc, (MissingKeyError, InvalidKeyError, QuotaError, NoSourcesError)):
            blocked.add(source)
            self._unavailable.add(source)
        if not retry and payload.get('rss_input'):
            self._unavailable.add('rss:partial')
        lane_ready_at = 0
        if lane and (isinstance(exc, RateLimitError) or getattr(exc, 'server_retry_after', 0)
                     or (isinstance(exc, TransientFetchError) and exc.retry_after)
                     or (source == 'gdelt' and transient and delay > MARKET_RETRY_GRACE)):
            # A final refusal (e.g. 403 + Retry-After) retires only this task.
            # Its server-imposed wait still applies to the remaining tasks.
            lane_ready_at = payload.get('ready_at') or time.time() + exc.server_retry_after
        if failures >= MARKET_ADAPTER_FAILURES and (market or failures < ADAPTER_MAX_FAILURES):
            lane_ready_at = max(lane_ready_at, time.time() + MARKET_ADAPTER_BACKOFF)
            self._market_count('adapter_backoffs')
            log_market('adapter_backoff', self._active_run_id, source=source,
                       consecutive_failures=failures, seconds=round(lane_ready_at - time.time(), 2))
        if lane_ready_at and (market or failures < ADAPTER_MAX_FAILURES):
            payload['lane_ready_at'] = lane_ready_at
            self._market_cooldown[lane] = max(self._market_cooldown.get(lane, 0), lane_ready_at)
        else:
            payload.pop('lane_ready_at', None)
        outcome = 'retry' if retry else 'failed' if transient else 'rejected'
        if retry:
            self._market_count('retries_scheduled')
        kind = type(exc).__name__
        payload['failure_kind'] = kind
        payload['outcome'] = outcome
        self._market_count('task_failures')
        self._market_count('error_' + kind)
        log_market('task_error', self._active_run_id, task_id=row['id'], source=source, phase=payload['phase'],
                   error=kind, outcome=outcome, delay=round(delay, 2), attempt=attempt)
        if source:
            self.store.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                               (self._active_run_id, source, f'{source.upper()} · {str(exc)[:360]}', now()))
        self.store.execute("UPDATE job_queue SET status=?,error=?,payload=? WHERE id=?",
                           ('pending' if retry else 'failed', str(exc)[:400],
                            json.dumps(payload, ensure_ascii=False), row['id']))
        return retry

    @staticmethod
    def _market_task_country(payload):
        result = payload.get('result', {})
        country = (payload.get('country') or result.get('metadata', {}).get('discovery_region')
                   or result.get('country'))
        return country if country in COUNTRIES else ''

    @staticmethod
    def _fresh_discovery_task(payload, limit=''):
        """New discovery is limited; confirming an already found group is not.

        Confirmation has its own bounded budget, so the request guard does not
        stop it. The wall-clock guard still applies: those tasks are saved and
        continue in the background instead of extending the visible pass.
        """
        if payload.get('phase') != 'search':
            return False
        if payload.get('followup') == 'confirm_signal' and limit != 'time_limit':
            return False
        return (('cursor' not in payload and 'rss_remaining' not in payload)
                or (payload.get('rss_input') == 'index'
                    and payload.get('cursor', 0) >= MARKET_INDEX_LIMIT))

    @staticmethod
    def _market_ready_at(row, cooldown):
        payload = row['_payload']
        return max(payload.get('ready_at', 0), payload.get('lane_ready_at', 0), cooldown.get(row.get('_lane'), 0))

    def _defer_tasks(self, run_id, rows, reason, message, cooldown):
        records = []
        delayed_adapters = set()
        for row in rows:
            payload = row['_payload']
            if reason == 'cooldown':
                payload['ready_at'] = self._market_ready_at(row, cooldown)
                if payload.get('provider') == 'rss':
                    self._unavailable.add('rss:partial')
                lane = row.get('_lane')
                if lane and lane[0] == 'adapter' and cooldown.get(lane, 0) > time.time():
                    delayed_adapters.add(lane[1])
            payload['outcome'] = 'deferred'
            payload['deferred_reason'] = reason
            records.append((message, json.dumps(payload, ensure_ascii=False), row['id']))
        with self.store.db as db:
            db.executemany("UPDATE job_queue SET status='deferred',error=?,payload=? WHERE id=?", records)
            for name in sorted(delayed_adapters):
                state = self.provider_status(name)
                if state.get('checked_at') and (detail := state.get('message')):
                    db.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                               (run_id, name, f'{name.upper()} · {detail}', now()))
        self._market_count(reason + '_deferred', len(rows))
        log_market('queue_deferred', run_id, reason=reason, tasks=len(rows),
                   phases=dict(Counter(row['_payload']['phase'] for row in rows)))

    def _recover_market_pages(self, run_id, signature, providers):
        """Retry selected pages after a cooldown that outlived the previous run."""
        previous = self.store.one("""SELECT id,status FROM job_runs
            WHERE kind='market' AND countries=? AND id<? AND updated_at>=? ORDER BY id DESC LIMIT 1""",
            (signature, run_id, (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()))
        if not previous or previous['status'] != 'complete':
            return
        with self.store.db as db:
            recovered = db.execute("""INSERT OR IGNORE INTO job_queue(run_id,task_key,payload,status)
                SELECT ?,task_key,json_remove(payload,'$.failures','$.outcome','$.deferred_reason'),
                    'pending' FROM job_queue
                WHERE run_id=? AND json_extract(payload,'$.phase') IN ('market_page','search')
                    AND (status='deferred' OR (status='done' AND (
                        json_extract(payload,'$.retry_on_resume')=1 OR error='Отложено: интервал источника')))
                    AND COALESCE(json_extract(payload,'$.provider'),json_extract(payload,'$.result.metadata.provider'),'') IN (
                        SELECT value FROM json_each(?))""",
                    (run_id, previous['id'], json.dumps(['', *providers]))).rowcount
        if recovered:
            self._market_count('recovered_pages', recovered)
            log_market('queue_recovered', run_id, previous_run=previous['id'], tasks=recovered)

    @staticmethod
    def _public_task_allowed(task, provider):
        if provider is None:
            return False
        urls = getattr(provider, 'urls', ())
        depth = task.get('public_depth', 0)
        if depth == 0:
            return task['query'] in urls
        root = task.get('public_root', '')
        return (type(depth) is int and 0 < depth <= 2 and root in urls
                and domain_of(root) == domain_of(task['query'])
                and public_source_host(task['query'], urls))

    def _expand_public_task(self, run_id, task, result):
        depth = task.get('public_depth', 0)
        if depth >= 2:
            return
        root = task.get('public_root', task['query'])
        if not public_source_host(result.url, (root,)):
            return
        # Never move from a redirect to another organization's site as a portal.
        if domain_of(root) != domain_of(result.url):
            return
        query = task.get('product_query', '')
        catalog = task.get('provider') == 'catalog' and not task.get('market')
        links = result.metadata.get('public_navigation', ())
        # Spend the same five-link allowance on the matched branch's records
        # when the portal offered a single product-specific category.
        limit = 5 if depth == 0 or task.get('focused_catalog') else 2
        product_listing = bool(catalog and depth and query and
                               (task.get('focused_catalog') or matches_product(query, result.title)))
        selected = select_navigation(links, query, limit=limit, prefer_matches=catalog and depth == 0,
                                     prefer_records=product_listing)
        for item in selected:
            try:
                url = validate_url(item['url'])
            except FetchError:
                continue
            if url == task['query'] or domain_of(url) != domain_of(root):
                continue
            # A newly discovered page must not inherit its parent's cooldown,
            # failure count or terminal outcome.
            child = {key: value for key, value in task.items() if key not in (
                'failures', 'ready_at', 'lane_ready_at', 'outcome',
                'deferred_reason', 'failure_kind', 'retry_on_resume')}
            self._enqueue(run_id, {**child, 'query': url, 'public_root': root,
                                   'focused_catalog': catalog and depth == 0 and len(selected) == 1,
                                   'public_depth': depth + 1})

    def _run_queue_task(self, run_id, product_id, row, providers, emit, blocked):
        payload = row['_payload']
        source = payload.get('provider') if payload['phase'] == 'search' else None
        market = getattr(self, '_active_kind', None) == 'market'
        self._check_cancelled()
        self.store.execute("UPDATE job_queue SET status='running',error='' WHERE id=?", (row['id'],))
        try:
            scope = getattr(self, '_active_countries', None)
            requested = [country for country in (payload.get('country'),) if country]
            requested.extend(payload.get('search_scope') or ())
            requested.extend(payload.get('selected_countries') or ())
            requested.extend(payload.get('countries') or ())
            result = payload.get('result', {})
            if not market and result.get('country'):
                requested.append(result['country'])
            metadata = result.get('metadata', {})
            requested.extend(metadata.get('selected_countries') or ())
            if scope and any(not scope.intersection(canonical_countries([country])) for country in requested):
                self.store.execute("UPDATE job_queue SET status='skipped',error=? WHERE id=?",
                                   ('Задание находится за пределами выбранных рынков', row['id']))
                return False
            if ((source and source != 'web' and source not in providers)
                    or (source == 'web' and not self._web_route(providers))
                    or (payload.get('public_page') and not self._public_task_allowed(payload, providers.get(source)))):
                self._unavailable.add(source)
                if not payload.get('public_page'):
                    blocked.add(source)
                payload['outcome'] = 'skipped'
                self.store.execute("UPDATE job_queue SET status=?,payload=?,error=? WHERE id=?", (
                    'skipped' if market else 'done', json.dumps(payload, ensure_ascii=False),
                    'Пропущено: источник отключён или его бесплатный доступ не подтверждён', row['id']))
                return False
            more = self._handle(run_id, product_id, payload, providers, emit, blocked)
        except UncertainDispatchError as exc:
            self.store.execute("UPDATE job_queue SET status='done',error=? WHERE id=?",
                               (str(exc), row['id']))
            self.store.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                               (run_id, source, str(exc), now()))
            return False
        except (ProviderError, FetchError) as exc:
            if (getattr(self, '_active_kind', None) == 'companies'
                    and isinstance(providers.get(source), OverpassProvider)):
                if delay := providers[source].retry_delay():
                    lane = ('source', source)
                    self._market_cooldown[lane] = max(self._market_cooldown.get(lane, 0), time.time() + delay)
            if market or (getattr(self, '_active_kind', None) == 'companies' and
                          (payload.get('public_page') or isinstance(exc, (TransientProviderError, TransientFetchError)))):
                return self._market_queue_failure(row, payload, source, exc, blocked)
            if payload.get('rss_input'):
                self._unavailable.add('rss:partial')
                emit(f"RSS: {payload['query']} — {exc}")
            elif isinstance(exc, ProviderError) and source and source != 'web' and (
                    source != 'overpass' or not isinstance(exc, TransientProviderError)):
                blocked.add(source)
                self._unavailable.add(source)
            elif payload.get('public_page'):
                self._unavailable.add(source)
            if isinstance(exc, ProviderError) or payload.get('rss_input') or (
                    payload.get('public_page') and isinstance(exc, TransientFetchError)):
                payload['retry_on_resume'] = True
            self.store.execute("UPDATE job_queue SET status='done',error=?,payload=? WHERE id=?",
                (str(exc)[:500], json.dumps(payload, ensure_ascii=False), row['id']))
            if not payload.get('rss_input'):
                if source:
                    self.store.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                                       (run_id, source, f'{source.title()}: {str(exc)[:350]}', now()))
                emit(f'{source or "Страница"}: {exc}')
        except Paused:
            self.store.execute("UPDATE job_queue SET status='pending',payload=? WHERE id=?",
                               (json.dumps(payload, ensure_ascii=False), row['id']))
            raise
        except Exception as exc:
            if isinstance(exc, sqlite3.Error) or payload['phase'] not in ('company', 'market_page', 'discovery'):
                raise
            if market:
                payload['outcome'] = 'failed'
            log_exception('Обработка элемента исследования', exc, run_id=run_id)
            self.store.execute("UPDATE job_queue SET status=?,payload=?,error=? WHERE id=?",
                               ('failed' if market else 'done', json.dumps(payload, ensure_ascii=False),
                                type(exc).__name__ + ': не удалось обработать элемент поиска', row['id']))
            emit('Не удалось обработать один результат. Продолжаем поиск.')
        else:
            if (lane := row.get('_lane')) and lane[0] in ('adapter', 'source'):
                if self._market_adapter_failures.pop(lane, None):
                    payload.update(adapter_failure_streak=0, adapter_attempted_at=time.time())
            payload.pop('retry_on_resume', None)
            payload.pop('ready_at', None)
            payload.pop('lane_ready_at', None)
            payload.pop('failure_kind', None)
            payload.pop('deferred_reason', None)
            if market:
                payload['outcome'] = 'continued' if more else 'processed'
            self.store.execute("UPDATE job_queue SET status=?,payload=?,error=? WHERE id=?",
                ('pending' if more else 'done', json.dumps(payload, ensure_ascii=False),
                 'Часть RSS-лент недоступна' if payload.get('partial') else '', row['id']))
            return bool(more)
        return False

    def _run_source_task(self, *args):
        started = time.monotonic()
        row = args[2]
        task = row['_payload']
        buyer_site = (getattr(self, '_active_kind', None) == 'companies'
                      and (row.get('_lane') or (None,))[0] == 'site')
        if buyer_site:
            self.fetcher.set_task_deadline(started + BUYER_SITE_SECONDS)
        source = task.get('provider') or task.get('result', {}).get('metadata', {}).get('provider', '')
        if task.get('failures'):
            self._market_count('retries_executed')
        try:
            return self._run_queue_task(*args)
        finally:
            if buyer_site:
                self.fetcher.set_task_deadline(None)
            self._market_timed(task['phase'], started)
            self._market_count('tasks_' + task['phase'])
            log_market('task', args[0], task_id=row['id'], phase=task['phase'], source=source,
                       seconds=round(time.monotonic() - started, 3), outcome=task.get('outcome', ''),
                       entries_seen=task.get('entries_seen'), entries_selected=task.get('entries_selected'),
                       source_id=task.get('result', {}).get('metadata', {}).get('market_source_id'))
            self.store.close()

    def _market_pass_diagnostics(self, run_id, rows, started, reason, countries, discovery_limit=''):
        work = self.store.one("""SELECT
            COALESCE(SUM(CASE WHEN status='done' AND json_extract(payload,'$.phase')='market_page' THEN 1 ELSE 0 END),0) pages_checked,
             COALESCE(SUM(CASE WHEN json_extract(payload,'$.phase')='market_page' AND
                 (error<>'' OR json_extract(payload,'$.page_error') IS NOT NULL) THEN 1 ELSE 0 END),0) page_failures,
            COALESCE(SUM(json_extract(payload,'$.entries_seen')),0) entries_seen,
            COALESCE(SUM(json_extract(payload,'$.entries_selected')),0) entries_selected,
             COALESCE(SUM(CASE WHEN json_extract(payload,'$.phase')='search'
                 AND status IN ('done','failed') AND error<>'' AND
                 error NOT LIKE 'Перенесено%' AND error<>'Источник исключён из текущего исследования' THEN 1 ELSE 0 END),0) source_failures,
             COALESCE(SUM(CASE WHEN json_extract(payload,'$.followup')='confirm_signal' THEN 1 ELSE 0 END),0) confirmation_tasks,
             COUNT(DISTINCT CASE WHEN json_extract(payload,'$.followup')='confirm_signal'
                 THEN json_extract(payload,'$.confirmation_product') END) confirmation_products,
             COALESCE(SUM(CASE WHEN json_extract(payload,'$.followup')='confirm_signal'
                 AND status='done' THEN 1 ELSE 0 END),0) confirmation_done
            FROM job_queue WHERE run_id=?""", (run_id,))
        status = 'plan_complete' if not reason else reason
        source_ids = sorted({sid for row in rows for sid in row.get('source_ids', ())})
        domains = set()
        if source_ids:
            urls = self.store.query('SELECT url FROM sources WHERE id IN (' + ','.join('?' for _ in source_ids) + ')', source_ids)
            domains = {domain_of(row['url']) for row in urls}
        metrics = self._market_metrics
        for field in ('tasks_market_page', 'publications_processed', 'facts_extracted',
                      'facts_accepted', 'duplicate_facts', 'new_observations'):
            metrics['counts'].setdefault(field, 0)
        queue = self.store.query("""SELECT status,json_extract(payload,'$.phase') phase,COUNT(*) AS tasks
            FROM job_queue WHERE run_id=? GROUP BY status,phase""", (run_id,))
        ranked_countries = {item['country'] for row in rows for item in row.get('index_inputs', ())
                            if item.get('index') is not None}
        missing_countries = [country for country in countries if country not in ranked_countries]
        details = {**work, **metrics['counts'], 'reason': status, 'logical_requests': self._requests,
                   'http_attempts': sum(metrics['http'].values()),
                   'repeated_http_attempts': sum(metrics['http'].values()) - len(metrics['http']),
                   'first_fact_seconds': metrics['first_fact'], 'ai_tokens': self.store.token_usage() - metrics['tokens'],
                   'seconds': round(time.monotonic() - started, 3), 'evidence_sources': len(source_ids),
                   'evidence_publishers': sorted(domains - {''}), 'queue': queue,
                   'countries_in_ranking': sorted(ranked_countries), 'countries_missing_from_ranking': missing_countries,
                   'discovery_limit': discovery_limit if status == 'discovery_limited' else '',
                   'useful_providers': dict(metrics['useful']),
                   'work_seconds': {name: round(value, 3) for name, value in metrics['timings'].items()},
                   'requests_per_batch': self._batch_size, 'batches': (self._requests + self._batch_size - 1) // self._batch_size}
        details['confirmation_yielding_queries'] = (len(self._market_confirmation_yields(run_id))
                                                   if work['confirmation_done'] else 0)
        targets = self.store.one("""WITH pages AS (
            SELECT json_extract(payload,'$.result.metadata.market_source_id') AS source_id,
                json_extract(payload,'$.result.metadata.signal_confirmation') AS product,
                json_extract(payload,'$.result.metadata.signal_confirmation_country') AS country
            FROM job_queue WHERE run_id=? AND status='done' AND json_extract(payload,'$.phase')='market_page'
                AND product IS NOT NULL)
            SELECT COUNT(*) AS confirmation_pages_checked, (SELECT COUNT(DISTINCT o.id)
                FROM pages page JOIN market_observations o ON o.source_id=page.source_id
                JOIN products p ON p.id=o.product_id JOIN job_runs r ON r.id=?
                WHERE p.name=page.product AND o.country=page.country AND o.created_at>=r.created_at
                AND o.metric NOT IN ('imports','demand_decline')) AS confirmation_new_target_observations
            FROM pages""", (run_id, run_id))
        details.update(targets)
        details['confirmation_bonus_planned'] = max(0, work['confirmation_tasks'] - MARKET_CONFIRMATION_LIMIT)
        details['facts_rejected'] = (metrics['counts']['facts_extracted'] - metrics['counts']['facts_accepted'])
        details['claim_rejections'] = sum(value for field, value in metrics['counts'].items()
                                          if field.startswith('rejected_'))
        details['groups_needing_confirmation'] = sum(
            any(_market_confirmation_needed(market) for market in row.get('index_inputs', ())) for row in rows)
        if status in ('plan_complete', 'sources_exhausted', 'discovery_limited', 'source_cooldown',
                      'source_cooldown_exhausted'):
            if len(rows) == 10:
                if missing_countries:
                    details['outcome'] = 'regional_coverage_incomplete'
                elif details['groups_needing_confirmation']:
                    details['outcome'] = 'limited_corroboration'
                else:
                    details['outcome'] = 'confirmed_results'
            elif rows:
                details['outcome'] = 'insufficient_data'
            elif work['page_failures'] or work['source_failures']:
                details['outcome'] = 'insufficient_data' if self._responded else 'sources_unavailable'
            else:
                details['outcome'] = 'no_qualifying_facts' if self._responded else 'no_source_data'
        else:
            details['outcome'] = status
        self.store.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                           (run_id, 'market', json.dumps(details, ensure_ascii=False), now()))
        for row in rows:
            if 'index_version' in row:
                log_market('index', run_id, product_id=row['id'], index=row['demand_percent'],
                           version=row['index_version'], source_ids=row['source_ids'], inputs=row['index_inputs'],
                           country_coverage=row.get('country_coverage'))
        log_market('finish', run_id, groups=len(rows), **details)
        return details

    def _run(self, kind, product_id, countries, tasks, providers, emit, cancel, run_id=None):
        if not self._lock.acquire(blocking=False):
            raise ProviderError('Предыдущее исследование ещё выполняется.')
        try:
            started = time.monotonic()
            self._cancel = cancel or threading.Event()
            self._requests = 0
            self._responded = set()
            self._unavailable = set()
            self._attempted_sources = set()
            self._directory_offices = {}
            search_turns = {}
            market_turns = Counter()
            previous_phase = None
            inspected_kinds = defaultdict(set)
            self._batch_size = max(1, min(int(self.store.get_setting('search.request_limit', 100)), 2000))
            self._limit = self._batch_size
            signature = json.dumps(canonical_countries(countries), ensure_ascii=False)
            if run_id is not None:
                existing = self.store.one("""SELECT * FROM job_runs WHERE id=? AND kind=? AND product_id IS ?
                    AND (status IN ('paused','interrupted','failed','running','complete_partial') OR
                         (kind='companies' AND status='complete' AND reason='company_sources_limited') OR
                         (kind='market' AND status='complete' AND EXISTS(SELECT 1 FROM job_queue q
                             WHERE q.run_id=job_runs.id AND q.status='deferred')))
                    AND reason!='user'""", (run_id, kind, product_id))
                if not existing or saved_research_countries(existing['countries']) != canonical_countries(countries):
                    raise ValueError('Сохранённое исследование не найдено или уже завершено.')
            else:
                existing = self._saved_run(kind, product_id, countries)
            if existing:
                run_id = existing['id']
                self.store.execute('UPDATE job_runs SET countries=? WHERE id=? AND countries<>?',
                                   (signature, run_id, signature))
            else:
                with self.store.db as db:
                    run_id = db.execute('INSERT INTO job_runs(kind,product_id,status,countries,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                                        (kind, product_id, 'running', signature, now(), now())).lastrowid
                    for task in tasks:
                        self._enqueue(run_id, task, connection=db)
            # The UI cancellation event also carries the assigned ID through failures.
            if hasattr(self._cancel, 'run_id'):
                self._cancel.run_id = run_id
            self._active_run_id = run_id
            self._active_kind = kind
            self._active_countries = set(countries)
            self._company_scope = signature if kind != 'market' else None
            product_row = self.store.one('SELECT name FROM products WHERE id=?', (product_id,)) if product_id else None
            self._buyer_navigation_query = product_row['name'] if product_row else ''
            self._market_scope = signature if kind == 'market' else None
            self._market_deadline = started + MARKET_PASS_SECONDS if kind == 'market' else None
            self._buyer_http = None if kind == 'market' else Counter()
            self.fetcher.market_policy = kind in ('market', 'companies')
            if kind == 'market':
                self._market_metrics = {'http': Counter(), 'counts': Counter(), 'first_fact': None,
                                        'started': started, 'tokens': self.store.token_usage(), 'timings': Counter(),
                                        'useful': Counter()}
                log_market('start', run_id, countries=countries, resumed=bool(existing),
                           planned_tasks=len(tasks), configured_sources=sorted(providers),
                           request_batch=self._batch_size, time_limit=MARKET_PASS_SECONDS, request_limit=MARKET_PASS_REQUESTS)
            else:
                log_market('buyers_started', run_id, countries=countries, product_id=product_id,
                           resumed=bool(existing), planned_tasks=len(tasks), configured_sources=sorted(providers))
            # Availability, authorization, billing and commercial policy stay
            # distinct in the durable log even when only one source is usable.
            access = {name: {field: state[field] for field in
                             ('allowed', 'mode', 'credential', 'authorization', 'billing', 'commercial',
                              'technical_status', 'retry_until', 'reason')}
                      for name, state in self.source_access_report().items()}
            log_market('source_access', run_id, sources=access)
            self._responded.update(row['provider'] for row in self.store.query(
                'SELECT provider FROM job_source_responses WHERE run_id=?', (run_id,)))
            self.store.execute("UPDATE job_runs SET status='running',reason='',message='',updated_at=? WHERE id=?", (now(), run_id))
            self.store.execute("UPDATE job_queue SET status='pending' WHERE run_id=? AND status='running'", (run_id,))
            # Retry failed/retired source work once when this saved run is
            # resumed, while continuing to block it within an individual pass.
            with self.store.db as db:
                planned = {task.get('provider') for task in tasks if task.get('provider') in providers}
                if existing and not getattr(self._cancel, 'source_recovery', False):
                    db.execute("""UPDATE job_queue SET status='pending',error='' WHERE run_id=?
                        AND status='skipped' AND error='Исчерпаны повторные проверки источника'""", (run_id,))
                db.executemany('INSERT OR IGNORE INTO job_source_coverage(run_id,provider) VALUES(?,?)',
                               [(run_id, name) for name in planned])
                db.executemany("UPDATE job_queue SET status='pending',error='' WHERE run_id=? AND status IN ('done','skipped') "
                               "AND json_extract(payload,'$.provider')=? AND "
                               "(json_extract(payload,'$.retry_on_resume')=1 OR error='Источник исключён из текущего исследования')",
                               [(run_id, name) for name in providers])
                if existing:
                    db.execute("""UPDATE job_queue SET status='pending',error='',
                        payload=json_remove(payload,'$.outcome','$.deferred_reason')
                        WHERE run_id=? AND (status='deferred' OR (?='market' AND status='done' AND
                        (error='Отложено: интервал источника' OR
                         (json_extract(payload,'$.phase')='market_page' AND json_extract(payload,'$.retry_on_resume')=1))))""",
                               (run_id, kind))
            original_emit = emit
            last_market_message = -math.inf
            def emit(message):
                nonlocal last_market_message
                message = str(message)
                if kind == 'market':
                    if message.startswith('RSS: недоступно лент'):
                        self.store.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                                           (run_id, 'rss', message, now()))
                    stamp = time.monotonic()
                    refresh = message.startswith('Сохранены данные рынка:')
                    if refresh or stamp - last_market_message >= 2:
                        last_market_message = stamp
                        original_emit('market-progress:' + json.dumps(
                            {'message': message[:300], 'refresh': refresh}, ensure_ascii=False))
                    return
                self.store.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                                   (run_id, '', message[:2000], now()))
                original_emit('Изучаем сайты и собираем контакты.' if any(word in message for word in ('контакт', 'Публикация', 'Проверены ссылки')) else
                              'Ищем компании, которым может подойти товар.')
            if existing:
                with self.store.db as db:
                    for task in tasks:
                        self._enqueue(run_id, task, connection=db)
            if kind == 'market' and not existing:
                self._recover_market_pages(run_id, signature, providers)
            feed_plan = kind == 'market' and any(task.get('rss_input') for task in tasks)
            if feed_plan:
                # The old aggregate plan is replaced by per-feed jobs. A saved
                # list, if present, still gets screened and drained below.
                self.store.execute("""UPDATE job_queue SET status='done',error='Перенесено в задания отдельных лент'
                    WHERE run_id=? AND status='pending' AND json_extract(payload,'$.phase')='search'
                    AND json_extract(payload,'$.provider')='rss' AND json_extract(payload,'$.discover')=1
                    AND json_extract(payload,'$.rss_input') IS NULL
                    AND json_extract(payload,'$.rss_remaining') IS NULL""", (run_id,))
            if kind == 'companies':
                # Upgrade preliminary cards saved by 1.4.9 only when the user
                # explicitly starts or resumes a company search.
                for saved in self.store.query("""SELECT c.url,c.country,c.name FROM company_fit f
                        JOIN companies c ON c.id=f.company_id WHERE f.product_id=? AND c.url<>''
                        AND c.branch_name='' AND c.address='' AND f.status='INSUFFICIENT_EVIDENCE'
                        AND json_valid(f.activity_profile)
                        AND country IN (SELECT value FROM json_each(?))
                        AND json_extract(f.activity_profile,'$.preliminary')=1""", (product_id, signature)):
                    self._enqueue(run_id, {'phase': 'company', 'manual': False,
                        'result': SearchResult(saved['url'], saved['name'], country=saved['country']).to_dict()})
            blocked = set()
            status, reason = 'complete', ''
            pending, loaded_id = [], 0
            attempted_fit = set()
            fit_unavailable = ''
            source_pool = ThreadPoolExecutor(max_workers=MARKET_SOURCE_WORKERS, thread_name_prefix='market-sources') if kind == 'market' else None
            page_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='market-pages') if source_pool else None
            parallel_buyers = kind == 'companies' and any(
                isinstance(adapter, ADAPTERS[name].factory) for name, adapter in providers.items() if name in ADAPTERS)
            company_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix='buyers') if parallel_buyers else None
            active_sources = {}
            cooldown = {}
            cooldown_wait = MARKET_RETRY_GRACE
            discovery_limit = ''
            planned_at_limit = False
            last_confirmation_batch = 0
            self._market_cooldown = cooldown
            self._market_adapter_failures = Counter()
            if existing:
                for saved in self.store.query("""SELECT payload FROM job_queue WHERE run_id=?
                    AND json_extract(payload,'$.adapter_attempted_at') IS NOT NULL
                    ORDER BY json_extract(payload,'$.adapter_attempted_at'),id""", (run_id,)):
                    payload = json.loads(saved['payload'])
                    lane = self._market_source_lane(payload) if source_pool else self._company_source_lane(payload)
                    if lane:
                        streak = payload['adapter_failure_streak']
                        if (not getattr(self._cancel, 'source_recovery', False)
                                and streak >= ADAPTER_MAX_FAILURES and time.time() >= max(
                                payload['adapter_attempted_at'] + MARKET_ADAPTER_BACKOFF,
                                payload.get('ready_at', 0), payload.get('lane_ready_at', 0))):
                            streak = 0
                        self._market_adapter_failures[lane] = streak
                exhausted = {lane[1] for lane, attempts in self._market_adapter_failures.items()
                             if not source_pool and lane[0] == 'source' and attempts >= ADAPTER_MAX_FAILURES}
                if isinstance(providers.get('firecrawl'), FirecrawlProvider) and not providers['firecrawl'].key and self.store.one(
                        "SELECT 1 FROM job_queue WHERE run_id=? AND status='failed' AND "
                        "json_extract(payload,'$.provider')='firecrawl' AND "
                        "json_extract(payload,'$.failure_kind')='MissingKeyError' LIMIT 1", (run_id,)):
                    exhausted.add('firecrawl')
                blocked.update(exhausted)
                self._unavailable.update(exhausted)
            if source_pool or kind == 'companies':
                for name, provider in providers.items():
                    deadline = (self.provider_status(name).get('retry_until', 0) if source_pool
                                else self._company_provider_ready_at(name, provider))
                    if deadline > time.time():
                        cooldown[('adapter' if source_pool else 'source', name)] = deadline
                if source_pool and 'gdelt' in providers:
                    pause = _saved_status(self.store.get_setting('search.gdelt_pause', {}))
                    lane = ('adapter' if source_pool else 'source', 'gdelt')
                    cooldown[lane] = max(cooldown.get(lane, 0), pause.get('retry_until', 0))
                for saved in self.store.query("""SELECT payload FROM job_queue WHERE run_id=?
                    AND json_extract(payload,'$.lane_ready_at')>?""", (run_id, time.time())):
                    payload = json.loads(saved['payload'])
                    lane = self._market_source_lane(payload) if source_pool else self._company_source_lane(payload)
                    if lane:
                        cooldown[lane] = max(cooldown.get(lane, 0), payload['lane_ready_at'])
            def defer_fit(message):
                nonlocal fit_unavailable
                fit_unavailable = message
                emit(message)
            try:
                while True:
                    self._checkpoint()
                    for future, (row, _) in list(active_sources.items()):
                        if future.done():
                            del active_sources[future]
                            if future.result():
                                pending.append(row)
                    # Keep active work in memory and fetch newly enqueued IDs.
                    incoming = self.store.query("SELECT * FROM job_queue WHERE run_id=? AND status='pending' AND id>? ORDER BY id", (run_id, loaded_id))
                    if not pending and not incoming and not active_sources:
                        # An update to company evidence can reopen an older ID.
                        saved = self.store.query("""SELECT q.*, f.fit_key AS _fit_version
                            FROM job_queue q LEFT JOIN company_fit f ON f.product_id=?
                                AND json_extract(q.payload,'$.phase')='fit_review'
                                AND f.company_id=json_extract(q.payload,'$.company_id')
                            WHERE q.run_id=? AND q.status='pending' ORDER BY q.id""", (product_id, run_id))
                        incoming = [row for row in saved if (row['id'], row['_fit_version']) not in attempted_fit]
                    for row in incoming:
                        row['_payload'] = json.loads(row['payload'])
                        if row['_payload'].get('phase') == 'market_page':
                            result = row['_payload']['result']
                            kinds = result.get('metadata', {}).get('screened_kinds')
                            row['_market_kinds'] = set(kinds if kinds is not None else market_product_candidates(
                                result.get('title', '') + ' ' + result.get('snippet', '')))
                        if source_pool:
                            row['_lane'] = self._market_source_lane(row['_payload'])
                            row['_market_country'] = self._market_task_country(row['_payload'])
                        elif kind == 'companies':
                            row['_lane'] = self._company_source_lane(row['_payload'])
                            row['_market_country'] = self._market_task_country(row['_payload'])
                        loaded_id = max(loaded_id, row['id'])
                    pending.extend(incoming)
                    if getattr(self._cancel, 'source_recovery', False):
                        exhausted = [row for row in pending if self._market_adapter_failures.get(
                            row.get('_lane'), 0) >= ADAPTER_MAX_FAILURES]
                        if exhausted:
                            with self.store.db as db:
                                db.executemany("""UPDATE job_queue SET status='skipped',
                                    error='Исчерпаны повторные проверки источника' WHERE id=?""",
                                               [(row['id'],) for row in exhausted])
                            skipped_ids = {row['id'] for row in exhausted}
                            pending = [row for row in pending if row['id'] not in skipped_ids]
                    priority = {'buyer_profile': 4 if company_pool else 0, 'company': 1,
                                'discovery': 1, 'market_page': 1, 'fit_review': 5 if company_pool else 3}
                    pending.sort(key=lambda row: (4 if row['_payload'].get('rss_remaining') or row['_payload'].get('cursor') else
                        row['_payload'].get('priority', priority.get(row['_payload']['phase'], 2)),
                        market_turns[row['_payload']['phase'], row.get('_market_country', '')],
                        not bool(row.get('_market_kinds', set()) - inspected_kinds[row.get('_market_country', '')]),
                        row['id']))
                    # Retire unavailable source work in this research. Failed tasks
                    # remain in history, never masquerading as successful responses.
                    retired = [row for row in pending if row['_payload'].get('provider') in blocked]
                    if retired:
                        with self.store.db as db:
                            db.executemany("UPDATE job_queue SET status=?,error='Источник исключён из текущего исследования' WHERE id=?",
                                           [('skipped' if source_pool else 'done', row['id']) for row in retired])
                        if source_pool:
                            self._market_count('source_tasks_retired', len(retired))
                    rows = [row for row in pending if row['_payload'].get('provider') not in blocked]
                    pending = rows
                    available_slots = rows
                    if company_pool:
                        busy = {lane for _, lane in active_sources.values()}
                        available_slots = [row for row in rows if row.get('_lane') not in busy and
                                (len(active_sources) < 6 if row.get('_lane') else not active_sources)]
                    if source_pool:
                        # Close admission before starting fresh searches, then finish
                        # all publications already selected by admitted searches.
                        if not discovery_limit:
                            if time.monotonic() >= self._market_deadline:
                                discovery_limit = 'time_limit'
                            elif self._requests >= MARKET_PASS_REQUESTS:
                                discovery_limit = 'request_limit'
                        if discovery_limit:
                            fresh = [row for row in pending
                                     if self._fresh_discovery_task(row['_payload'], discovery_limit)]
                            if fresh:
                                timestamp = time.time()
                                ready = [row for row in fresh if self._market_ready_at(row, cooldown) <= timestamp]
                                cooling = [row for row in fresh if self._market_ready_at(row, cooldown) > timestamp]
                                if ready:
                                    self._market_metrics['counts']['discovery_limit_reached'] = 1
                                    self._defer_tasks(run_id, ready, discovery_limit,
                                                      'Отложено: предел расширения поиска', cooldown)
                                if cooling:
                                    self._defer_tasks(run_id, cooling, 'cooldown',
                                                      'Отложено: интервал источника', cooldown)
                                deferred_ids = {row['id'] for row in fresh}
                                rows = pending = [row for row in pending if row['id'] not in deferred_ids]
                        busy = {lane for _, lane in active_sources.values()}
                        timestamp = time.time()
                        pages_ready = sum(row['_payload']['phase'] == 'market_page' and
                                          self._market_ready_at(row, cooldown) <= timestamp for row in rows)
                        active_pages = sum(row['_payload']['phase'] == 'market_page'
                                           for row, _ in active_sources.values())
                        can_produce = (len(active_sources) - active_pages < MARKET_SOURCE_WORKERS
                                       and pages_ready < min(RSS_PAGE_BATCH, max(8, self._batch_size)))
                        observations = self._market_metrics['counts']['new_observations']
                        if (not discovery_limit and rows and can_produce
                                and observations - last_confirmation_batch >= MARKET_FEED_BATCH):
                            last_confirmation_batch = observations
                            if self._confirm_discovered_market_signals(run_id, countries, providers, blocked):
                                continue
                        self._market_metrics['counts']['max_page_backlog'] = max(
                            pages_ready, self._market_metrics['counts']['max_page_backlog'])
                        available_slots = [row for row in rows if row.get('_lane') not in busy
                                           and (active_pages < 3 if row['_payload']['phase'] == 'market_page' else can_produce)]
                    timestamp = time.time()
                    rows = [row for row in available_slots if self._market_ready_at(row, cooldown) <= timestamp]
                    if not rows:
                        if active_sources:
                            wait(active_sources, timeout=.1, return_when=FIRST_COMPLETED)
                            continue
                        if retired:
                            continue
                        if source_pool and not planned_at_limit and (not discovery_limit or not self.store.one(
                                "SELECT 1 FROM job_queue WHERE run_id=? AND status='deferred' LIMIT 1", (run_id,))):
                            planned_at_limit = bool(discovery_limit)
                            if self._market_followups(run_id, countries, providers, blocked):
                                continue
                        # Confirmation is verification of already found groups,
                        # not another expansion round. It keeps a separate
                        # budget after the request limit; a time limit saves it
                        # for the background continuation instead.
                        if (source_pool and discovery_limit != 'time_limit'
                                and (discovery_limit or planned_at_limit)
                                and self._confirm_discovered_market_signals(run_id, countries, providers, blocked)):
                            continue
                        if kind == 'companies' and self._buyer_followups(run_id, product_id, countries, providers, blocked):
                            continue
                        if pending:
                            timestamp = time.time()
                            if not available_slots:
                                # No workers remain, but the scheduler could not
                                # admit any queued task. Do not spin indefinitely
                                # or falsely report completion of saved work.
                                raise RuntimeError('Очередь исследования не содержит доступных к запуску заданий.')
                            ready = min(self._market_ready_at(row, cooldown) for row in available_slots)
                            if ready <= timestamp:
                                continue
                            grace = min(cooldown_wait, max(0, self._market_deadline - time.monotonic())) if source_pool else cooldown_wait
                            if ready - timestamp <= grace:
                                delay = ready - timestamp
                                self._cancel.wait(delay)
                                cooldown_wait -= delay
                                continue
                            self._defer_tasks(run_id, pending, 'cooldown',
                                                     'Отложено: интервал источника', cooldown)
                            pending = []
                        if kind == 'market' and not self.store.one("""SELECT 1 FROM job_queue
                                WHERE run_id=? AND status='deferred'
                                AND COALESCE(json_extract(payload,'$.deferred_reason'),'')!='cooldown' LIMIT 1""", (run_id,)):
                            self._review_market(countries, emit)
                            self._check_cancelled()
                            with self.store.db as db:
                                retired_reserve = db.execute("""UPDATE job_queue SET status='skipped',
                                    error='Резерв не понадобился после завершения доступных направлений'
                                    WHERE run_id=? AND status='reserve'""", (run_id,)).rowcount
                            self._market_count('reserve_pages_retired', retired_reserve)
                        break
                    todo = rows[0]
                    # Round-robin coverage: each adapter gets an initial turn before
                    # a large feed's page queue consumes subsequent batches.
                    for candidate in rows:
                        data = candidate['_payload']
                        if (todo['_payload']['phase'] != 'buyer_profile' and data.get('phase') == 'search'
                                and data.get('provider') not in self._attempted_sources):
                            todo = candidate
                            break
                    else:
                        # Alternate discovery and article batches. A large RSS
                        # feed must not strand every remaining category query.
                        searches = [row for row in rows if row['_payload']['phase'] == 'search'
                                    and not row['_payload'].get('rss_remaining')]
                        if kind == 'market' and previous_phase == 'market_page' and searches:
                            todo = min(searches, key=lambda row: (
                                row['_payload'].get('followup') != 'confirm_signal',
                                market_turns['search', row.get('_market_country', '')],
                                search_turns.get(row['_payload'].get('provider'), 0), row['id']))
                    payload = todo['_payload']
                    previous_phase = payload['phase']
                    inspected_kinds[todo.get('_market_country', '')].update(todo.get('_market_kinds', ()))
                    if payload['phase'] == 'fit_review':
                        batch = [row for row in rows if row['_payload']['phase'] == 'fit_review'][:4]
                        ai = None if fit_unavailable else self._semantic_service('ai.auto_assess')
                        self._review_fit_jobs(product_id, batch, ai, emit, defer_fit, attempted_fit)
                        attempted_ids = {row['id'] for row in batch}
                        pending = [row for row in pending if row['id'] not in attempted_ids]
                        continue
                    pending = [row for row in pending if row['id'] != todo['id']]
                    if source_pool or company_pool:
                        market_turns[payload['phase'], todo.get('_market_country', '')] += 1
                    if payload.get('phase') == 'search':
                        self._attempted_sources.add(payload.get('provider'))
                        source = payload.get('provider')
                        search_turns[source] = search_turns.get(source, 0) + 1
                    args = (run_id, product_id, todo, providers, emit, blocked)
                    if (lane := todo.get('_lane')) and (source_pool or company_pool):
                        if company_pool:
                            pool = company_pool
                        else:
                            pool = page_pool if payload['phase'] == 'market_page' else source_pool
                        active_sources[pool.submit(self._run_source_task, *args)] = (todo, lane)
                    elif self._run_queue_task(*args):
                        pending.append(todo)
            except Paused as exc:
                status, reason = 'interrupted', (exc.reason if isinstance(exc, MarketPassLimit)
                    else 'user' if self._cancel.is_set() and not getattr(self._cancel, 'shutdown', False)
                    else 'interrupted')
                emit(str(exc))
            except BaseException as exc:
                self._market_abort = True
                for pool in (source_pool, page_pool, company_pool):
                    if pool:
                        pool.shutdown(cancel_futures=True)
                if kind == 'market':
                    log_exception('Исследование рынка', exc, run_id=run_id)
                if kind == 'market' and self._cancel.is_set() and isinstance(exc, sqlite3.Error):
                    status = 'interrupted'
                    reason = 'interrupted' if getattr(self._cancel, 'shutdown', False) else 'user'
                else:
                    self.store.execute("UPDATE job_queue SET status='pending' WHERE run_id=? AND status='running'", (run_id,))
                    self.store.execute('INSERT INTO job_diagnostics(run_id,provider,message,created_at) VALUES(?,?,?,?)',
                                       (run_id, '', type(exc).__name__ + ': непредвиденная ошибка; работа сохранена.', now()))
                    self.store.execute("UPDATE job_runs SET status='failed',reason='error',message='Работа прервана. Прогресс сохранён.',updated_at=? WHERE id=?", (now(), run_id))
                    if kind == 'market':
                        self._market_pass_diagnostics(run_id, [], started, 'error', countries)
                    raise
            finally:
                if company_pool:
                    company_pool.shutdown(cancel_futures=True)
                if source_pool:
                    source_pool.shutdown(cancel_futures=True)
                    page_pool.shutdown(cancel_futures=True)
            if status == 'interrupted':
                self.store.execute("UPDATE job_queue SET status='pending' WHERE run_id=? AND status='running'", (run_id,))
            ranking = {}
            if kind == 'market':
                ranked_at = time.monotonic()
                scope_changed = self.store.get_setting('research.scoped_view', False) or bool(
                    self.store.one("SELECT 1 FROM job_runs WHERE kind='market' AND countries<>? LIMIT 1", (signature,)))
                ranking = (market_ranking(self.store, countries, scoped=True) if scope_changed
                           else market_ranking(self.store, countries))
                self._market_timed('ranking', ranked_at)
                self._market_count('rankings')
                self._market_count('valid_groups', ranking.get('groups', len(ranking['rows'])))
            market_rows = ranking.get('rows', [])
            companies = [] if kind == 'market' else visible_companies(self.store, product_id, ready_only=True, run_id=run_id)
            count = len(market_rows) if kind == 'market' else len(companies)
            fit_pending = self.store.one("""SELECT COUNT(*) AS n FROM job_queue WHERE run_id=? AND status='pending'
                AND json_extract(payload,'$.phase')='fit_review'""", (run_id,))['n']
            waiting = self.store.one("""SELECT COUNT(*) AS n,
                COUNT(CASE WHEN json_extract(payload,'$.deferred_reason') IN ('time_limit','request_limit') THEN 1 END) AS discovery,
                MIN(MAX(COALESCE(json_extract(payload,'$.ready_at'),0),
                COALESCE(json_extract(payload,'$.lane_ready_at'),0))) AS ready_at
                FROM job_queue WHERE run_id=? AND status='deferred'""", (run_id,))
            deferred = waiting['n']
            if status == 'complete' and deferred and kind == 'market':
                if waiting['discovery']:
                    status, reason = ('complete_partial' if count >= 10 else 'paused'), 'discovery_limited'
                else:
                    reason = MARKET_COOLDOWN_EXHAUSTED
            elif status == 'complete' and deferred:
                if kind == 'companies':
                    reason = 'company_sources_limited'
                else:
                    status, reason = 'paused', 'cooldown'
            if status == 'complete' and fit_pending:
                status, reason = 'complete_partial', 'ai_pending'
            if status == 'complete' and not reason and (not self._responded or (kind == 'market' and count < 10)):
                reason = 'sources_exhausted'
            if kind == 'companies' and status == 'complete' and reason != 'company_sources_limited':
                reason = ('directions_exhausted' if count else
                          'sources_unavailable' if self._unavailable else 'sources_exhausted')
            noun = 'товаров' if kind == 'market' else 'компаний'
            coverage = source_coverage(self.store, run_id, market=kind == 'market')
            if kind != 'market':
                proof = self.store.query("""SELECT DISTINCT s.url FROM company_fit f
                    JOIN json_each(CASE WHEN json_valid(f.activity_profile) THEN f.activity_profile
                                   ELSE '{}' END,'$.activities') fact
                    JOIN sources s ON s.id=json_extract(fact.value,'$.source_id')
                    WHERE f.product_id=? AND f.company_id IN (SELECT value FROM json_each(?))
                    AND json_extract(fact.value,'$.quote')<>''""",
                    (product_id, json.dumps([company['id'] for company in companies])))
                coverage['evidence_publishers'] = sorted({domain_of(row['url']) for row in proof})
            message = (f'Поиск завершён. {"Доступные источники исчерпаны. " if reason == "sources_exhausted" else ""}Найдено {noun}: {count}.' + coverage_message(coverage)
                       if status in ('complete', 'complete_partial') else 'Работа прервана. Незавершённое исследование сохранено для восстановления.')
            if reason == 'sources_unavailable':
                message += ' Часть источников не ответила.'
            if reason == 'company_sources_limited':
                message += ' Часть источников временно недоступна. Доступные направления проверены.'
            if status == 'paused':
                message = f'Исследование продолжится автоматически. Найдено {noun}: {count}.'
            elif reason == 'user':
                message = f'Поиск отменён. Найденные результаты сохранены. Найдено {noun}: {count}.'
            if kind != 'market':
                funnel = self._buyer_funnel(run_id, product_id) if product_id else {}
                log_market('buyers_finished', run_id, countries=countries, status=status, reason=reason,
                           found=count, requests=self._requests, seconds=round(time.monotonic() - started, 2),
                           sources=coverage, unavailable=sorted(self._unavailable), deferred=deferred,
                           fit_pending=fit_pending, funnel=funnel)
            if reason == 'source_cooldown':
                message = f'Результаты доступны. Найдено {noun}: {count}.' + coverage_message(coverage)
            if reason == 'ai_pending':
                message += f' Ожидают оценки GigaChat: {fit_pending}.'
                if fit_unavailable:
                    message += ' ' + fit_unavailable
            response = {'run_id': run_id, 'status': status, 'count': count, 'requests': self._requests,
                        'reason': reason, **coverage,
                        'unavailable_sources': sorted(self._unavailable), 'message': message,
                        'fit_pending': fit_pending, 'deferred': deferred,
                        'billing_blocked_sources': self.billing_blocked_sources()}
            if kind == 'market':
                diagnostic = self._market_pass_diagnostics(run_id, market_rows, started, reason, countries, discovery_limit)
                response.update(market_summary(self.store, run_id, countries, status, count=count, reason=reason,
                                               outcome=diagnostic['outcome'], rows=market_rows,
                                               provider_status=self.provider_status))
                response['diagnostic'] = diagnostic
                response['ranking'] = ranking
                if feed_plan:
                    if 'rss' in self._responded:
                        self._record_status('rss', result_count=diagnostic['entries_seen'] or 1)
                    elif diagnostic['source_failures']:
                        self._record_status('rss', ProviderError('Ленты и региональные публикации не предоставили данные.'))
                    elif status == 'complete':
                        self._record_status('rss', result_count=0)
            self.store.execute('UPDATE job_runs SET status=?,reason=?,message=?,updated_at=? WHERE id=?',
                               (response['status'], reason, response['message'], now(), run_id))
            return response
        finally:
            self._active_run_id = None
            self._active_kind = None
            self._active_countries = None
            self._company_scope = None
            self._market_scope = None
            self._market_deadline = None
            self._market_abort = False
            self._buyer_http = None
            self.fetcher.market_policy = False
            self._market_metrics = None
            self._lock.release()

    def _buyer_funnel(self, run_id, product_id):
        """Where buyer candidates and requests are spent, stage by stage.

        Only saved queue payloads and fit decisions are read, so the numbers
        can be recomputed later from the same database.
        """
        searches = defaultdict(Counter)
        pages = Counter()
        candidates = Counter()
        seeds = set(source_urls('catalog')) | set(source_urls('procurement'))
        for row in self.store.query('SELECT status,payload FROM job_queue WHERE run_id=?', (run_id,)):
            try:
                task = json.loads(row['payload'])
            except (TypeError, ValueError):
                continue
            phase = task.get('phase')
            if phase == 'search':
                searches[task.get('provider') or ''][row['status']] += 1
            elif phase == 'discovery':
                pages[(task.get('result') or {}).get('metadata', {}).get('provider') or 'unknown'] += 1
            elif phase == 'company':
                metadata = (task.get('result') or {}).get('metadata') or {}
                origin = metadata.get('provider')
                if not origin:
                    source = metadata.get('discovered_from') or ''
                    origin = ('directory' if source and public_source_host(source, tuple(seeds))
                              else 'publication' if source else 'search')
                candidates[origin] += 1
        decisions = Counter(row['status'] for row in self.store.query("""SELECT f.status FROM job_companies j
            JOIN company_fit f ON f.company_id=j.company_id AND f.product_id=? WHERE j.run_id=?""",
                                                                     (product_id, run_id)))
        http = getattr(self, '_buyer_http', None) or Counter()
        return {'searches': {name: dict(values) for name, values in sorted(searches.items())},
                'discovery_pages': dict(pages), 'company_candidates': dict(candidates),
                'decisions': dict(decisions), 'http_attempts': sum(http.values()),
                'repeated_http_attempts': sum(http.values()) - len(http)}

    def _source_responded(self, name, *, cached=False):
        self._responded.add(name)
        run_id = getattr(self, '_active_run_id', None)
        if run_id is not None:
            with self.store.db as db:
                db.execute('INSERT OR IGNORE INTO job_source_responses(run_id,provider,first_success_at) VALUES(?,?,?)',
                           (run_id, name, now()))
                db.execute("""INSERT INTO job_source_coverage(run_id,provider,live,cached) VALUES(?,?,?,?)
                    ON CONFLICT(run_id,provider) DO UPDATE SET live=MAX(live,excluded.live),cached=MAX(cached,excluded.cached)""",
                    (run_id, name, int(not cached), int(cached)))

    def _queue_saved_fit_reviews(self, run_id, product_id, countries):
        """Recover eligible cards that old releases never scheduled."""
        marks = ','.join('?' for _ in countries)
        with self.store.db as db:
            candidates = db.execute(f"""SELECT f.company_id FROM company_fit f
                JOIN companies c ON c.id=f.company_id
                WHERE f.product_id=? AND (c.country='' OR c.country IN ({marks}))
                AND f.status='INSUFFICIENT_EVIDENCE' AND f.potential=1
                AND f.fit_key NOT LIKE 'manual:%' AND f.ai_checked_key=''
                AND json_array_length(CASE WHEN json_valid(f.activity_profile)
                    THEN json_extract(f.activity_profile,'$.activities') END)>0
                ORDER BY f.company_id""", (product_id, *countries)).fetchall()
            for row in candidates:
                self._enqueue(run_id, {'phase': 'fit_review', 'company_id': row['company_id']}, connection=db)

    def _review_fit_jobs(self, product_id, batch, ai, emit, defer, attempted_fit):
        pairs, finished = {}, []
        for row in batch:
            pair = (product_id, row['_payload']['company_id'])
            fit = self.store.one('SELECT status,fit_key,ai_checked_key FROM company_fit WHERE product_id=? AND company_id=?', pair)
            version = fit['fit_key'] if fit else None
            job = (row['id'], *pair, version)
            if fit and fit['ai_checked_key']:
                finished.append(('', *job))
            elif not fit or fit['status'] != 'INSUFFICIENT_EVIDENCE' or fit['fit_key'].startswith('manual:'):
                finished.append(('Пропущено: оценка ИИ больше не нужна', *job))
            else:
                attempted_fit.add((row['id'], version))
                pairs[pair] = job
        if pairs and ai is not None:
            emit('GigaChat оценивает неоднозначные компании одним запросом.')
            with self._research_ai_transport(ai):
                accepted = ai.assess_fit_batch(pairs, on_unavailable=defer)
            self._check_cancelled()
            finished.extend(('', *pairs[pair]) for pair in accepted if pair in pairs)
            if callable(getattr(type(ai), 'research_completions_allowed', None)) and not ai.research_completions_allowed():
                finished.extend(('Сохранён как кандидат без расхода GigaChat', *job)
                                for pair, job in pairs.items() if pair not in accepted)
        if finished:
            with self.store.db as db:
                db.executemany("""UPDATE job_queue SET status='done',error=? WHERE id=? AND
                    (SELECT fit_key FROM company_fit WHERE product_id=? AND company_id=?) IS ?""", finished)

    def _enqueue(self, run_id, payload, *, connection=None):
        phase = payload['phase']
        def lookup(sql, params):
            return connection.execute(sql, params).fetchone() if connection is not None else self.store.one(sql, params)
        execute = connection.execute if connection is not None else self.store.execute
        existing = None
        if phase == 'search':
            query = ("SELECT id,status,error,payload FROM job_queue WHERE run_id=? "
                     "AND json_extract(payload,'$.phase')='search' "
                     "AND json_extract(payload,'$.provider')=? AND json_extract(payload,'$.query')=? "
                     "AND json_extract(payload,'$.country')=? AND COALESCE(json_extract(payload,'$.market'),0)=? "
                     "AND COALESCE(json_extract(payload,'$.channel'),'')=?")
            params = (run_id, payload['provider'], payload['query'], payload['country'],
                      int(payload.get('market', False)), payload.get('channel', ''))
            if payload['provider'] in ('gdelt', 'comtrade') and payload.get('market'):
                def scope(task):
                    return frozenset(task.get('search_scope') or task.get('selected_countries') or (task['country'],))
                candidates = (connection.execute(query, params).fetchall() if connection is not None
                              else self.store.query(query, params))
                existing = next((row for row in candidates if scope(json.loads(row['payload'])) == scope(payload)), None)
            else:
                if payload.get('application'):
                    query += " AND json_extract(payload,'$.application.direction')=?"
                    params += (payload['application']['direction'],)
                existing = lookup(query + ' LIMIT 1', params)
        if existing:
            if existing['status'] in ('done', 'skipped') and (existing['error'] or '').startswith('Пропущено:'):
                # Only current available tasks are offered by the planner. A
                # previously disabled source may now be verified and enabled.
                execute("UPDATE job_queue SET status='pending',error='',payload=? WHERE id=?",
                        (json.dumps(payload, ensure_ascii=False), existing['id']))
                return True
            return False
        identity = payload
        if phase == 'search' and payload['provider'] in ('gdelt', 'comtrade') and payload.get('market'):
            identity = {**payload}
            for field in ('search_scope', 'selected_countries'):
                if field in identity:
                    identity[field] = sorted(set(identity[field]))
        if phase == 'company':
            result = payload['result']
            metadata = result.get('metadata', {})
            if not payload.get('manual') and not research_page_address(result['url']):
                return False
            identity = _market_url(metadata.get('source_url') or result['url'])
        if phase == 'discovery':
            identity = [_market_url(payload['url']), payload['country']]
        if phase in ('company', 'discovery'):
            application = payload.get('result', {}).get('metadata', {}).get('application')
            if application:
                identity = [identity, application['direction'], application['source_id']]
        if phase in ('market_page', 'market_reserve'):
            result = payload['result']
            scope = result.get('metadata', {}).get('selected_countries')
            identity = [_market_url(result['url']), sorted(set(scope)) if scope else '']
        task_key = phase + ':' + _key('', identity)
        if phase == 'market_reserve' and lookup(
                'SELECT 1 FROM job_queue WHERE run_id=? AND task_key=?',
                (run_id, task_key.replace('market_reserve:', 'market_page:', 1))):
            self._market_count('duplicate_publications')
            return False
        if phase == 'fit_review':
            execute("""INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,'pending')
                ON CONFLICT(run_id,task_key) DO UPDATE SET status='pending',error='' WHERE job_queue.status='done'""",
                    (run_id, task_key, json.dumps(payload, ensure_ascii=False)))
            return
        statement = 'INSERT OR IGNORE INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,?)'
        values = (run_id, task_key, json.dumps(payload, ensure_ascii=False),
                  'reserve' if phase == 'market_reserve' else 'pending')
        if connection is None:
            with self.store.db as db:
                return bool(db.execute(statement, values).rowcount)
        inserted = connection.execute(statement, values)
        if phase == 'market_page' and connection is not None and not inserted.rowcount:
            self._market_count('duplicate_publications')
        return bool(inserted.rowcount)

    def _handle(self, run_id, product_id, task, providers, emit, blocked=None):
        if task['phase'] == 'buyer_profile':
            self._prepare_buyer_queries(run_id, product_id, task, providers, blocked or set(), emit)
        elif task['phase'] == 'search':
            if task.get('market'):
                # Older persisted plans included the retired fixed date filter.
                task['query'] = task['query'].removesuffix(' (2025 OR 2026)')
            blocked = blocked if blocked is not None else set()
            if task['provider'] == 'web':
                route = task.get('route', self._web_route(providers))
                route = list(dict.fromkeys(route + self._web_route(providers)))
                task['route'] = route
                index = int(task.get('next_provider', 0))
                route_keys = {name: hashlib.sha256(self.secrets.get(name + '_key').encode()).hexdigest()
                              for name in route if name in KEYED_PROVIDERS}
                old_keys = task.get('route_keys', {})
                if old_keys and any(old_keys.get(name) != value for name, value in route_keys.items()):
                    # A replacement key can make an earlier failed source
                    # usable again; do not strand it behind the saved cursor.
                    index = 0
                task['route_keys'] = route_keys
                # An exhausted route is retried only on explicit resume, not in this run.
                if index >= len(route):
                    index = 0
                results = [SearchResult(**row) for row in task.get('route_results', [])]
                saw_response = bool(task.get('successful_providers'))
                for position in range(index, len(route)):
                    name = route[position]
                    task['next_provider'] = position
                    if name in blocked:
                        task['next_provider'] = position + 1
                        continue
                    provider = providers.get(name)
                    if provider is None:
                        task['next_provider'] = position + 1
                        continue
                    emit(f'{task["country"]}: запрос к {name}…')
                    try:
                        results = self._search(name, provider, task['query'], task['country'], limit=10)
                    except UncertainDispatchError as exc:
                        task['next_provider'] = position + 1
                        emit(f'{name}: {exc}')
                        continue
                    except ProviderError as exc:
                        blocked.add(name)
                        task['next_provider'] = position + 1
                        emit(f'{name}: {exc}')
                        continue
                    saw_response = True
                    task['selected_provider'] = name
                    task['successful_providers'] = list(dict.fromkeys(task.get('successful_providers', []) + [name]))
                    # Old saved web routes also collect every compatible source.
                    # Persist intermediate hits in the task on interruption.
                    previous = [SearchResult(**row) for row in task.get('route_results', [])]
                    results = previous + results
                    task['route_results'] = [row.to_dict() for row in results]
                    task['next_provider'] = position + 1
                if not results and not saw_response:
                    raise ProviderError('Доступные веб-источники временно недоступны. Прогресс сохранён.')
            else:
                provider = providers.get(task['provider'])
                if provider is None:
                    raise ProviderError('Источник отключён в настройках; подключите его для продолжения.')
                if task.get('rss_input'):
                    return self._market_input(run_id, provider, task, emit)
                emit(f'{task["country"]}: запрос к {task["provider"]}…')
                if task.get('discover') and task['provider'] == 'rss':
                    if 'rss_remaining' not in task:
                        task['rss_remaining'] = self._discover_market_rss(provider, task, emit)
                    elif callable(getattr(type(provider), 'market_inputs', None)) and not task.get('rescreened'):
                        saved = [SearchResult(**item) for item in task['rss_remaining']]
                        task['rss_remaining'] = [item.to_dict() for item in self._screen_feed(saved, task['selected_countries'], '')]
                        task['rescreened'] = True
                    results = [SearchResult(**item) for item in task['rss_remaining'][:RSS_PAGE_BATCH]]
                elif task.get('public_page'):
                    self._operation.source_cache = False
                    result = provider.read(task['query'], task['country'])
                    if (result.metadata.get('public_navigation') or result.metadata.get('discovery_urls')
                            or (not public_source_host(result.url) and result.snippet.strip())):
                        self._source_responded(task['provider'], cached=self._operation.source_cache)
                    self._expand_public_task(run_id, task, result)
                    results = [result]
                elif task['provider'] in ('procurement', 'catalog') and callable(getattr(provider, 'read', None)):
                    # Upgrade an older queued aggregate public-page task.
                    scope = {key: task[key] for key in ('market', 'selected_countries') if key in task}
                    for item in self._public_search_tasks(task['provider'], provider, task['query'], task['country'], **scope):
                        self._enqueue(run_id, item)
                    return
                else:
                    options = ({'selected_countries': task.get('search_scope') or task.get('selected_countries', ())}
                               if task['provider'] in ('gdelt', 'comtrade') else {})
                    if task.get('channel'):
                        options['channel'] = task['channel']
                    if task['provider'] == 'rss' and task.get('confirmation_product'):
                        options['confirmation_product'] = task['confirmation_product']
                        options['exclude_domains'] = task.get('exclude_domains', ())
                    if task['provider'] == 'exa' and isinstance(provider, ExaProvider):
                        if task.get('exclude_domains'):
                            options['exclude_domains'] = task['exclude_domains']
                        # The public Exa endpoint documents five results per
                        # call. Using less than that spends the same request
                        # for fewer candidates. Broad market discovery keeps a
                        # narrow page budget; a confirmation query targets one
                        # already found group and uses the full response.
                        limit = (2 if task.get('market') and task.get('followup') != 'confirm_signal'
                                 else 5)
                    else:
                        limit = 24 if task['provider'] == 'overpass' and getattr(self, '_company_scope', None) else 10
                    results = self._search(task['provider'], provider, task['query'], task['country'], limit=limit, **options)
            encyclopedia_product = (self.store.one('SELECT name FROM products WHERE id=?', (product_id,))
                                    if results and task['provider'] == 'mediawiki'
                                    and not task.get('market') and not task.get('entity_lookup') else None)
            for result in results:
                self._check_cancelled()
                if task.get('market') and (not isinstance(result.url, str) or not isinstance(result.metadata, dict)):
                    self._market_count('publication_rejected_format')
                    continue
                if not result.url.startswith(('https://', 'http://')):
                    continue
                if task.get('market'):
                    self._market_count('search_hits')
                    result.title = result.title if isinstance(result.title, str) else ''
                    result.snippet = result.snippet if isinstance(result.snippet, str) else ''
                    try:
                        validate_url(result.url)
                    except FetchError:
                        continue
                    if task.get('selected_countries'):
                        result.metadata = {**result.metadata, 'selected_countries': task['selected_countries']}
                    if task['country'] in COUNTRIES:
                        result.metadata.setdefault('discovery_region', task['country'])
                    result.metadata.setdefault('provider', task['provider'])
                    confirmation_match = False
                    if confirmation_product := task.get('confirmation_product'):
                        if domain_of(result.url) in task.get('exclude_domains', ()):
                            self._market_count('confirmation_existing_publisher')
                            continue
                        summary = f'{result.title} {result.snippet}'
                        target = task['country']
                        confirmation_match = self._market_confirmation_candidate(
                            result, summary, confirmation_product, target)
                        if not confirmation_match:
                            self._market_count('confirmation_hits_screened')
                            continue
                        result.metadata['signal_confirmation'] = confirmation_product
                        result.metadata['signal_confirmation_key'] = _key('', (
                            task['provider'], target, confirmation_product, task['query']))
                        result.metadata['signal_confirmation_country'] = target
                        result.metadata['signal_confirmation_adapter'] = task['provider']
                    priority = result.metadata.get('reserve_priority', 0)
                    if confirmation_match:
                        # The targeted hit already identifies product, region and
                        # demand. Verify the article even if its lead has no figures.
                        priority = 0
                        result.metadata.pop('reserve_priority', None)
                    elif task['provider'] != 'procurement' and not self._market_candidate(result):
                        # The general reserve seeks leads for new groups. A
                        # weak hit cannot use that reserve during confirmation.
                        priority = 0 if confirmation_product else self._market_reserve_priority(result)
                        if not priority:
                            self._market_count('search_hits_screened')
                            continue
                    if task['provider'] == 'comtrade':
                        self._market_evidence(result, emit)
                    else:
                        if priority:
                            result.metadata['reserve_priority'] = priority
                        self._enqueue(run_id, {'phase': 'market_reserve' if priority else 'market_page',
                                               'result': result.to_dict()})
                else:
                    if result.metadata.get('provider') == 'mediawiki' and not task.get('entity_lookup'):
                        lead = f'{result.title or ""} {result.snippet or ""}'
                        if not mentioned_organizations(lead) and not (encyclopedia_product and next(
                                documented_buyer_applications(encyclopedia_product['name'], result.snippet or ''), None)):
                            continue
                    if task.get('application'):
                        result.metadata['application'] = task['application']
                    if task.get('entity_lookup'):
                        entity = company_identity(task.get('entity_name', ''))
                        words = company_identity((result.title or '') + ' ' + (result.snippet or ''))
                        if (len(entity) >= 4 and entity not in words
                                and task['provider'] in (*ANONYMOUS_KEYED_PROVIDERS, 'mediawiki')):
                            continue
                        result.metadata['entity_lookup'] = True
                    if not is_marketplace(result.url) and (public_source_host(result.url) or is_directory(result.url) and not result.metadata.get('source_url')
                            or result.metadata.get('provider') in ('gdelt', 'rss', 'mediawiki', 'catalog', 'procurement')):
                        self._enqueue(run_id, {'phase': 'discovery', 'url': result.url,
                            'result': result.to_dict(), 'country': task['country'],
                            'query': task.get('product_query', task['query'])})
                    else:
                        candidate = {'phase': 'company', 'result': result.to_dict(), 'manual': False}
                        product_name = getattr(self, '_buyer_navigation_query', '')
                        if product_name and not is_marketplace(result.url) and matches_product(
                                product_name, f'{result.title} {result.snippet}'):
                            # Verify product-specific pages before generic leads, using the same evidence rules.
                            candidate['priority'] = 0
                        self._enqueue(run_id, candidate)
            emit(f'{task.get("selected_provider", task["provider"])}: найдено ссылок — {len(results)}.')
            if 'rss_remaining' in task:
                remaining = task.pop('rss_remaining')[RSS_PAGE_BATCH:]
                if remaining:
                    task['rss_remaining'] = remaining
                    return True
        elif task['phase'] == 'market_page':
            self._process_market_page(task, emit)
            if 'rss' in providers and 'rss' not in (blocked or set()):
                self._discover_published_feeds(run_id, task['result'].get('metadata', {}))
        elif task['phase'] == 'company':
            result = SearchResult(**task['result'])
            # One site needs one crawl even when found by several country
            # queries. A resumed URL task uses the same persisted scope.
            run = self.store.one('SELECT countries FROM job_runs WHERE id=?', (run_id,))
            if run:
                result.metadata = {**result.metadata, 'company_countries': json.loads(run['countries'])}
            if is_marketplace(result.url) and not result.metadata.get('source_url'):
                seller = marketplace_seller_hint(result.title, result.snippet, result.url)
                if seller:
                    geography = ' '.join(COUNTRY_NAMES.get(result.country, (result.country,))[:2])
                    query = f'"{seller}" {geography}'.strip()
                    for provider in (*self._web_route(providers), 'wikidata', 'mediawiki'):
                        if provider not in providers:
                            continue
                        if provider in self._unavailable:
                            continue
                        self._enqueue(run_id, {'phase': 'search', 'provider': provider, 'query': query,
                                               'country': result.country, 'market': False,
                                               'marketplace_hint': result.url, 'seller': seller,
                                               'entity_lookup': True, 'entity_name': seller})
                    emit(f'Маркетплейс: подсказка продавца «{seller}». Ищем независимый официальный источник.')
                else:
                    emit('Маркетплейс: продавец не назван однозначно; страница не используется для оценки.')
                return
            self._company(product_id, result, task.get('manual', False), emit)
        elif task['phase'] == 'discovery':
            result = SearchResult(**task['result']) if task.get('result') else None
            encyclopedia = result and result.metadata.get('provider') == 'mediawiki'
            candidates = result.metadata.get('discovery_urls', []) if result and not encyclopedia else []
            application = result.metadata.get('application') if result else None
            product = self.store.one('SELECT name FROM products WHERE id=?', (product_id,))
            source_id = None
            text = (result.title + '\n' + result.snippet) if result else ''
            evidence_text = ''
            if encyclopedia and not result.metadata.get('entity_lookup') and not (
                    product and matches_product(product['name'], result.title)):
                # The Action API already supplied the lead text. Broad industry
                # and entity searches do not justify crawling every article on one host.
                evidence_text = result.snippet
                if evidence_text.strip():
                    source_id = self.store.put_source(task['url'], result.title, evidence_text)
            else:
                try:
                    page = self._page(task['url'], task['country'])
                    source_id = page['source_id']
                    evidence_text = page.get('text', '')
                    candidates = list(dict.fromkeys(candidates + page.get('external_links', [])))
                    text += '\n' + (page.get('market_text') or evidence_text)
                except FetchError as exc:
                    emit('Публикация недоступна: ' + str(exc))
            if source_id is not None:
                task['source_id'] = source_id
                if product and not application and (hints := list(documented_buyer_applications(
                        product['name'], evidence_text))):
                    task['application_hints'] = list(dict.fromkeys(hints))
            directory = bool(result and result.metadata.get('provider') == 'catalog')
            procurement = bool(result and result.metadata.get('provider') == 'procurement')
            news = bool(result and result.metadata.get('provider') in ('rss', 'gdelt'))
            country = task['country']
            query_topic = (application or {}).get('direction') or task.get('query', '')
            if procurement and product and not application:
                term = product['name']
                localized = local_product_name(normalize_product(term), COUNTRY_LANGUAGES.get(country, 'en'))
                if not any(matches_product(name, text) for name in {term, localized} if name):
                    log_market('buyer_procurement_links_skipped', run_id, url=task['url'], links=len(candidates))
                    return
            if news and not application and candidates and product:
                # Outbound links of a news article are leads only when the
                # article itself concerns the product or the searched buyer
                # role. Otherwise every partner, advertiser and cited site
                # would be crawled as a potential buyer.
                origin = urlsplit(task['url']).hostname or ''
                region_suffixes = {code.lower() for code in COUNTRY_CODES.values()}
                suffix = origin.rsplit('.', 1)[-1]
                foreign_publication = (country in COUNTRY_CODES and suffix in region_suffixes
                                       and suffix != COUNTRY_CODES[country].lower()
                                       and country_from(text) != country)
                if (foreign_publication or not (matches_product(product['name'], text)
                                                or buyer_query_relevant(query_topic, text, country))):
                    log_market('buyer_news_links_skipped', run_id, url=task['url'], links=len(candidates))
                    candidates = []
            domains = set()
            inspected = 0
            portal = domain_of(task['url'])
            for url in candidates:
                self._check_cancelled()
                try:
                    url = validate_url(url)
                except FetchError:
                    continue
                if is_directory(url) or public_source_host(url):
                    continue
                domain = domain_of(url)
                if domain in domains or (procurement and domain.endswith('.' + portal)):
                    continue
                domains.add(domain)
                metadata = {'discovered_from': task['url'], 'discovery_source_id': source_id}
                if application:
                    metadata['application'] = application
                if self._enqueue(run_id, {'phase': 'company', 'result': SearchResult(url,
                        country=task['country'], metadata=metadata).to_dict(), 'manual': False}):
                    inspected += 1
                if not directory and inspected >= 8:
                    break
            route = [provider for provider in (*self._web_route(providers), 'wikidata', 'mediawiki')
                     if provider in providers and provider not in self._unavailable]
            if route and not (result and result.metadata.get('entity_lookup')):
                if result and result.metadata.get('provider') in ('catalog', 'procurement'):
                    names = mentioned_organizations(text) if not inspected else []
                else:
                    clauses = re.split(SENTENCE_BOUNDARY, text, flags=re.I)
                    relevant = '\n'.join(
                        clause for clause in clauses if product and (
                            matches_product(product['name'], clause)
                            or ((news or encyclopedia) and buyer_query_relevant(query_topic, clause, country))))
                    names = mentioned_organizations(relevant)
                region = COUNTRY_NAMES.get(country, (country,))[-1]
                for name in names:
                    query = f'"{name}" {region}'.strip()
                    for provider in route[:3]:
                        self._enqueue(run_id, {'phase': 'search', 'provider': provider, 'query': query,
                            'country': country, 'entity_lookup': True, 'entity_name': name, 'priority': 3,
                            **({'application': application} if application else {})})
            emit(f'Проверены ссылки публикации: кандидатов — {inspected}. Официальность и применимость проверяются отдельно.')

    def _discover_market_rss(self, provider, task, emit):
        try:
            results = provider.discover(task['country'], limit=None)
        except ProviderError as exc:
            self._record_status('rss', exc)
            self._unavailable.add('rss')
            raise
        if results and 'rss' not in self._responded:
            self._source_responded('rss', cached=bool(getattr(provider, 'last_cached', 0)))
        self._record_status('rss', result_count=len(results))
        task['partial'] = bool(provider.last_errors)
        task['failed_feeds'] = list(provider.last_errors)
        if task['partial']:
            self._unavailable.add('rss:partial')
            emit(f'RSS: недоступно лент — {len(provider.last_errors)}. Продолжаем по остальным.')
        date = datetime.now(timezone.utc)
        results = [row for row in results if market_publication_possible(normalize_search_date(row.published_at, date), date)]
        def relevance(result):
            summary = result.title + ' ' + result.snippet
            return (bool(SIGNAL.search(summary)), bool(product_candidates(summary)))
        results.sort(key=relevance, reverse=True)
        for result in results:
            result.metadata.setdefault('provider', 'rss')
        return [row.to_dict() for row in results]

    def _screen_feed(self, entries, countries, local_country):
        """Reduce broad feeds before I/O; market geography is still validated from evidence."""
        as_of = datetime.now(timezone.utc)
        oldest = (as_of - timedelta(days=MARKET_ACTIVITY_DAYS)).date().isoformat()
        regional = re.compile('|'.join(COUNTRY_PATTERNS[country] for country in countries), re.I)
        shortlisted, reserve = {}, {}
        for result in entries:
            self._check_cancelled()
            try:
                url = _market_url(validate_url(result.url))
            except FetchError:
                self._market_count('publication_rejected_url')
                continue
            if url in shortlisted:
                self._market_count('duplicate_publications')
                continue
            stamp = normalize_search_date(result.published_at, as_of)
            if not market_publication_possible(stamp, as_of) or (stamp and stamp < oldest):
                self._market_count('publication_rejected_date')
                continue
            summary = ' '.join((result.title + ' ' + result.snippet).split())
            scope = bool(regional.search(summary))
            transaction = TRANSACTION.search(summary) or MARKET_HINT.search(summary)
            index_hint = local_country and MARKET_INDEX_HINT.search(result.title)
            translated_hint = multilingual_market_hint(summary)
            market_hint = bool(SIGNAL.search(summary) or transaction or index_hint or translated_hint)
            syndicated = result.metadata.get('syndicated_text', '')
            if syndicated and not (scope and market_hint):
                scope |= bool(regional.search(syndicated))
                market_hint |= bool(SIGNAL.search(syndicated) or TRANSACTION.search(syndicated) or MARKET_HINT.search(syndicated))
            if not market_hint and not (scope or local_country):
                self._market_count('publication_rejected_no_hint')
                continue
            if not scope and country_from(summary) not in ('', *countries):
                self._market_count('publication_rejected_other_region')
                continue
            kinds = market_product_candidates(summary)
            has_quantity = bool(_PUBLICATION_QUANTITY.search(summary))
            local_evidence = local_country and (index_hint or transaction or translated_hint or has_quantity)
            strong = market_hint and (kinds or scope or local_evidence)
            if not strong and not ((scope or local_country) and (market_hint or kinds)):
                self._market_count('publication_rejected_low_relevance')
                continue
            result.url, result.published_at = url, stamp
            result.metadata.update(provider='rss', screened_kinds=kinds, selected_countries=countries)
            weight = (scope, bool(kinds), has_quantity, stamp)
            if strong:
                result.metadata.pop('reserve_priority', None)
                shortlisted[url] = (weight, result)
            else:
                result.metadata['reserve_priority'] = 1 + bool(kinds) + bool(market_hint)
                if url not in reserve or weight > reserve[url][0]:
                    reserve[url] = (weight, result)
        strong = sorted(shortlisted.values(), key=lambda row: row[0], reverse=True)
        held = sorted((value for url, value in reserve.items() if url not in shortlisted),
                      key=lambda row: row[0], reverse=True)[:2]
        return [result for _, result in strong + held]

    def _sample_market_index(self, entries):
        """Limit large archives while giving different types an initial turn."""
        kinds = set()
        first, later = [], []
        for entry in entries:
            candidates = set(entry.metadata.get('screened_kinds', ()))
            if not entry.metadata.get('reserve_priority') and candidates - kinds:
                first.append(entry)
                kinds.update(candidates)
            else:
                later.append(entry)
        # Do not silently drop all remaining publications. The persistent
        # cursor admits them in bounded batches under the pass budget.
        ordered = first + later
        self._market_count('index_additional_publications', max(0, len(ordered) - MARKET_INDEX_LIMIT))
        return ordered

    def _statistics_directory(self, provider, directory):
        # All countries share a directory task lane. Even a forced refresh
        # should download and parse the directory just once during a pass.
        if directory not in self._directory_offices:
            key = _key('statistics-directory:v4:', directory)
            offices = None if self._force_refresh else self._cache(key)
            if not isinstance(offices, dict):
                document = provider.fetch(directory)
                offices = (RSSProvider.statistical_offices(directory, document['text'])
                           if statistics_publisher_url(document['url'], directory) else {})
                if offices:
                    self._put_cache(key, offices, ttl=7 * 86400)
            self._directory_offices[directory] = offices
        return self._directory_offices[directory]

    def _market_input(self, run_id, provider, task, emit):
        url, kind, country = task['query'], task['rss_input'], task['country']
        countries = task['selected_countries']
        if kind == 'statistics_directory':
            if country not in countries:
                raise FetchError('Страна отсутствует в области исследования.')
            unavailable = None
            addresses = []
            for directory in RSSProvider.STATISTICS_DIRECTORIES:
                self._check_cancelled()
                try:
                    entries = self._statistics_directory(provider, directory).get(country, ())
                    if isinstance(entries, (tuple, list)):
                        addresses.extend(entries)
                except TransientFetchError as exc:
                    unavailable = exc
                except FetchError:
                    continue
            offices = RSSProvider.office_addresses(country, addresses)
            selected = offices[:STATISTICS_PORTAL_LIMIT]
            if selected:
                log_market('statistics_directory', run_id, country=country,
                           confirmed=len(offices), scheduled=len(selected))
                for address in selected:
                    child = self._market_feed_task(address, 'statistics_portal', country, countries)
                    child['statistics_offices'] = len(selected)
                    self._enqueue(run_id, child)
                return False
            if unavailable is not None:
                if self._restore_discovered(country, countries, datetime.now(timezone.utc).date(), emit, unavailable):
                    return False
                raise unavailable
            raise FetchError(f'В официальных справочниках не удалось подтвердить адрес ведомства для страны {country}.')
        if kind == 'statistics_portal':
            return self._market_statistics_portal(run_id, task, emit)
        if kind == 'retail_table':
            if isinstance(source := STATISTICS_SOURCES.get(url), ExchangeRegister):
                return self._market_exchange_input(run_id, source, task, emit)
            self._market_retail_input(url, country, countries, emit)
            return False
        if kind == 'reference':
            result = SearchResult(url, country=country, metadata={
                'provider': 'rss', 'selected_countries': countries, 'reference': True,
            })
            self._enqueue(run_id, {'phase': 'market_page', 'result': result.to_dict()})
            return False
        if kind == 'seed':
            document = provider.fetch(url)
            feeds = discover_feed_links(document['text'], document['url'], limit=8)
            for feed in feeds:
                self._enqueue(run_id, self._market_feed_task(feed, 'feed', country, countries))
            return False

        # The cursor refers to an immutable shortlist. If it expires while a
        # run is paused, starting at zero is safe because page IDs are durable.
        key = _key('market-feed:v5:', [run_id, url, kind, country])
        snapshot = self._cache(key)
        if snapshot is None:
            task.pop('cursor', None)
            document = provider.fetch(url)
            entries = provider.market_entries(document, 'feed' if kind == 'international_feed' else kind,
                                              task['article_prefix'], country)
            if kind == 'international_feed':
                regional = re.compile('|'.join(COUNTRY_PATTERNS[item] for item in countries), re.I)
                entries = [item for item in entries if regional.search(' '.join((
                    item.title, item.snippet, item.metadata.get('syndicated_text', ''))))]
            if entries:
                self._source_responded('rss', cached=bool(document.get('cached')))
            screened_at = time.monotonic()
            shortlisted = self._screen_feed(entries, countries, country)
            if kind == 'index':
                shortlisted = self._sample_market_index(shortlisted)
            results = [item.to_dict() for item in shortlisted]
            self._market_timed('screening', screened_at)
            snapshot = {'entries_seen': len(entries), 'results': results}
            self._put_cache(key, snapshot, ttl=7 * 86400)
            emit(f'{url}: просмотрено публикаций — {len(entries)}, отобрано для анализа — {len(results)}.')
        else:
            self._market_count('feed_snapshot_hits')
        results = snapshot['results']
        if task.get('discovered_feed'):
            results = [{**item, 'metadata': {**item.get('metadata', {}), 'discovered_feed': True}} for item in results]
        task.update(entries_seen=snapshot['entries_seen'], entries_selected=len(results))
        offset = task.get('cursor', 0)
        batch = results[offset:offset + MARKET_FEED_BATCH]
        with self.store.db as db:
            for item in batch:
                self._check_cancelled()
                phase = 'market_reserve' if item['metadata'].get('reserve_priority') else 'market_page'
                self._enqueue(run_id, {'phase': phase, 'result': item}, connection=db)
        offset += len(batch)
        if offset < len(results):
            task['cursor'] = offset
            return True
        task.pop('cursor', None)
        return False

    def _read_portal_resource(self, url, portal, country, as_of):
        self._checkpoint()
        self._take_request()
        raw = self.fetcher.fetch_statistics_resource(url, portal)
        if not statistics_publisher_url(raw.url, portal):
            raise FetchError('Адрес документа вне сайта издателя статистики.')
        mime, content = raw.media_type, raw.content
        document = {'url': raw.url, 'title': '', 'text': '', 'published_at': '', 'links': [], 'facts': {},
                    'sha256': hashlib.sha256(content).hexdigest()}
        if content.startswith(b'%PDF-'):
            document['text'] = statistics_pdf_text(content, self._check_cancelled)
            return document
        html = (mime in ('text/html', 'application/xhtml+xml') or
                (mime in ('', 'application/octet-stream', 'text/plain') and content.lstrip().startswith(b'<')))
        if html:
            page = parse_market_page(raw.text, raw.url)
            document.update(title=page['title'], text=page['market_text'], published_at=page['published_at'],
                            links=statistics_links(raw.text, raw.url, portal, 60))
            if '<table' not in raw.text.lower():
                return document
            mime, content = 'text/html', raw.text.encode('utf-8')
        elif (mime in ('text/csv', 'application/csv', 'text/tab-separated-values')
              or urlsplit(raw.url).path.casefold().endswith(('.csv', '.tsv'))):
            if raw.charset:
                content = raw.text.encode('utf-8')
            mime = 'text/csv'
        elif not content.startswith((b'PK\x03\x04', b'\xd0\xcf\x11\xe0')):
            raise FetchError('Формат опубликованного статистического документа не поддерживается.')
        document['facts'] = discovered_table_facts(content, raw.url, country, as_of, media_type=mime,
                                                  official_publisher=True, checkpoint=self._check_cancelled)
        return document

    def _market_statistics_portal(self, run_id, task, emit):
        country, countries = task['country'], task['selected_countries']
        url = validate_url(task['query'])
        portal = task.get('statistics_portal') or url
        if country not in countries or not statistics_publisher_url(url, portal):
            raise FetchError('Статистический источник не соответствует выбранному рынку.')
        as_of = datetime.now(timezone.utc).date()
        key = _key('statistics-portal:v3:', [url, portal, country, as_of.isoformat()])
        document = None if self._force_refresh else self._cache(key)
        cached = document is not None
        source = DiscoveredTable(url, country, task.get('statistics_title') or url, portal,
                                 task.get('statistics_title') or '', task.get('statistics_parent') or '')
        if not cached:
            try:
                document = self._read_portal_resource(url, portal, country, as_of)
            except TransientFetchError as exc:
                if not self._restore_discovered(country, countries, as_of, emit, exc, source):
                    raise
                return False
            self._put_cache(key, document, ttl=86400)
        final_url = document['url']
        if not statistics_publisher_url(final_url, portal):
            raise FetchError('Адрес документа вне сайта издателя статистики.')
        title = document['title'] or task.get('statistics_title') or final_url
        if document['facts']:
            provenance = f'Документ статистики · {final_url}\nПортал статистики · {portal}'
            if not cached:
                self._store_statistics_snapshot(replace(source, title=title), final_url, document['facts'], provenance,
                                                sha256=document.get('sha256', ''))
            self._save_statistical_source(replace(source, url=final_url, title=title), document['facts'],
                                          countries, cached, emit, provenance=provenance)
        else:
            self._source_responded('rss', cached=cached)
            if document['text']:
                self._market_evidence(SearchResult(final_url, title, document['text'], country,
                    published_at=document['published_at'], metadata={'official_statistics': True,
                    'provider': 'rss', 'selected_countries': countries}), emit)
        depth = task.get('statistics_depth', 0)
        offices = task.get('statistics_offices', 1)
        budgets = STATISTICS_BRANCHES.get(offices, STATISTICS_BRANCHES[1])
        if depth < len(budgets):
            remaining = budgets[depth]
            labels = Counter(series_label(link['title']) for link in document['links'])
            for link in document['links']:
                if link['url'] in (url, portal, final_url):
                    continue
                child = self._market_feed_task(link['url'], 'statistics_portal', country, countries)
                label = link['title'] if labels[series_label(link['title'])] == 1 else ''
                child.update(statistics_portal=portal, statistics_depth=depth + 1, statistics_title=label,
                             statistics_parent=final_url if depth else '', statistics_offices=offices)
                if self._enqueue(run_id, child):
                    remaining -= 1
                    if not remaining:
                        break
        return False

    def _document(self, url, source='rss'):
        url = validate_url(url)
        key = _key('document:v2:', url)
        cached = None if self._force_refresh else self._cache(key)
        if cached is not None and (not cached.get('error') or cached.get('permanent')):
            self._market_count('document_cache_hits')
            if cached.get('error'):
                raise FetchError(cached['error'])
            self._operation.source_cache = True
            return {**cached, 'cached': True}
        self._checkpoint()
        self._take_request()
        self.store.execute('INSERT INTO usage_log(provider,operation,credits,created_at) VALUES(?,?,?,?)',
                           (source, 'public_document', 0, now()))
        started = time.monotonic()
        try:
            probe_deadline = getattr(self, '_probe_deadline', None)
            if probe_deadline:
                failure = LocalCapacityError('Превышено время проверки источника.', retry_after=0,
                                             reason='probe_deadline')
                raw = _bounded_call(_PROBE_HTTP_SLOTS, 'source-probe', lambda: self.fetcher.fetch_document(url),
                                    probe_deadline, self._check_cancelled, failure, failure)
            else:
                raw = self.fetcher.fetch_document(url)
        except FetchError as exc:
            if exc.cache_ttl:
                self._put_cache(key, {'error': str(exc), 'permanent': True}, ttl=exc.cache_ttl)
            raise
        finally:
            self._market_timed('document_download', started)
        value = {'url': raw.url, 'text': raw.text}
        self._put_cache(key, value, ttl=1800)
        return value

    def _page(self, url, country):
        url = validate_url(url)
        market = getattr(self, '_active_kind', None) == 'market'
        company_scope = getattr(self, '_company_scope', None)
        page_key = _key('company-page:v8:', [url, country, company_scope]) if company_scope else _key('page:v17:', [url, country])
        portal_hints = [hint for name in ('catalog', 'procurement')
                        for hint in source_urls(name, countries=(), configured=
                            self.store.get_setting('search.' + name + '_urls', []))]
        directory_query = getattr(self, '_buyer_navigation_query', '') if company_scope and public_source_host(url, portal_hints) else ''
        if directory_query:
            page_key = _key('company-directory:v3:', [url, country, directory_query])
        key = _key(MARKET_PAGE_CACHE, _market_url(url)) if market else page_key
        cached = None if self._force_refresh else self._cache(key)
        if cached and cached.get('error') and not cached.get('permanent'):
            cached = None
        if cached is None and market and not self._force_refresh:
            previous = self._cache(page_key) or self._cache(_key('page:v14:', [url, country]))
            if previous and 'market_text' in previous:
                cached = previous
        if cached is not None and public_source_host(url, portal_hints) and not cached.get('error') and 'public_navigation' not in cached:
            cached = None
        if cached is not None:
            if market:
                self._market_count('page_cache_hits')
            if cached.get('error'):
                raise FetchError(cached['error'])
            self._operation.source_cache = True
            return cached
        self._checkpoint()
        self._take_request()
        try:
            started = time.monotonic()
            try:
                probe_deadline = getattr(self, '_probe_deadline', None)
                if probe_deadline:
                    failure = LocalCapacityError('Превышено время проверки источника.', retry_after=0,
                                                 reason='probe_deadline')
                    raw = _bounded_call(_PROBE_HTTP_SLOTS, 'public-source-probe', lambda: self.fetcher.fetch(url),
                                        probe_deadline, self._check_cancelled, failure, failure)
                else:
                    raw = self.fetcher.fetch(_market_url(url) if market else url)
            finally:
                self._market_timed('page_download', started)
            if market:
                self._market_count('pages_downloaded')
                started = time.monotonic()
                page = parse_market_page(raw.text, raw.url)
                page['advertised_feeds'] = discover_feed_links(raw.text, raw.url, limit=2)
                self._market_timed('page_parse', started)
            else:
                page = parse_page(raw.text, raw.url, country)
                page['market_text'] = article_text(raw.text)
                page['external_links'] = external_links(raw.text, raw.url, publication=page.get('publication', False))
                if not probe_deadline:
                    page['source_id'] = self.store.put_source(raw.url, page['title'], page['text'])
            if public_source_host(raw.url, portal_hints):
                product_listing = bool(directory_query and matches_product(directory_query, page['title']))
                page['public_navigation'] = navigation_links(raw.text, raw.url, query=directory_query,
                                                             prefer_records=product_listing)
                if not market:
                    sites = published_company_sites(raw.text, raw.url)
                    if probe_deadline is None and company_scope:
                        listing = next(company_directory_documents(raw.text, raw.url), None)
                        if listing:
                            self._check_cancelled()
                            self._take_request()
                            try:
                                document = self.fetcher.fetch_statistics_pdf(listing)
                                sites = company_sites_from_directory_pdf(document.content, raw.url, self._check_cancelled) + sites
                            except FetchError as exc:
                                log_market('catalog_document_unavailable', self._active_run_id,
                                           source=domain_of(listing), error=type(exc).__name__)
                    page['external_links'] = list(dict.fromkeys(
                        sites + page['external_links']))
        except FetchError as exc:
            if exc.cache_ttl:
                self._put_cache(key, {'error': str(exc), 'permanent': True}, ttl=exc.cache_ttl)
            raise
        self._put_cache(key, page, ttl=86400)
        if market and url != page['url']:
            self._put_cache(_key(MARKET_PAGE_CACHE, _market_url(page['url'])), page, ttl=86400)
        return page

    def _process_market_page(self, task, emit):
        result = SearchResult(**task['result'])
        task.pop('page_error', None)
        task.pop('retry_on_resume', None)
        if result.metadata.get('reserve_priority'):
            self._market_evidence(result, emit, screened=True)
        else:
            self._market_evidence(result, emit)
        if error := result.metadata.pop('market_page_error', ''):
            task['page_error'] = error
            if result.metadata.pop('market_page_transient', False) and not result.metadata.get('market_source_id'):
                task['result'] = result.to_dict()
                raise TransientFetchError(error, result.metadata.pop('market_page_retry', 0))
        task['result'] = result.to_dict()

    def _discover_published_feeds(self, run_id, metadata):
        countries = metadata.get('selected_countries')
        origin = metadata.get('feed_discovery_origin')
        if not countries or not origin:
            return
        # A retrieved publisher may advertise a relevant feed even when this
        # particular article has no measurable fact. Follow only same-origin
        # feeds from the actual fetched page. No recursive discovery.
        feeds = metadata.get('advertised_feeds', ())
        if not feeds or metadata.get('discovered_feed'):
            return
        with self._request_lock:
            existing = self.store.query("""SELECT payload FROM job_queue WHERE run_id=?
                AND json_extract(payload,'$.discovered_feed')=1""", (run_id,))
            domains = {domain_of(json.loads(row['payload'])['query']) for row in existing}
            for feed in feeds:
                if len(domains) >= 12:
                    break
                try:
                    url = validate_url(feed)
                except FetchError:
                    continue
                domain = domain_of(url)
                if not domain or domain in domains or urlsplit(url).netloc.casefold() != urlsplit(origin).netloc.casefold() or urlsplit(url).scheme != urlsplit(origin).scheme:
                    continue
                task = self._market_feed_task(url, 'feed', '', countries)
                self._enqueue(run_id, {**task, 'discovered_feed': True})
                domains.add(domain)

    def _restore_discovered(self, country, countries, as_of, emit, error, source=None):
        """Recover exactly one series, a confirmed portal, or a country's missing directories."""
        if source is not None and source.url != source.portal:
            saved = self._statistics_snapshot(source, as_of)
            if saved:
                self._use_statistics_snapshot(source, saved, countries, emit, error)
            return bool(saved)
        prefix = source.key_prefix if source else f'discovered:{country}:'
        keys = self.store.query("""SELECT source_key FROM statistics_snapshots
            WHERE country=? AND kind='discovered_table' AND instr(source_key,?)=1
            AND period IN (?,?) AND provenance LIKE 'Документ статистики · %'
            GROUP BY source_key ORDER BY MAX(fetched_at) DESC,source_key LIMIT 32""",
            (country, prefix, str(as_of.year), str(as_of.year - 1)))
        recovered = set()
        for row in keys:
            self._check_cancelled()
            key = row['source_key']
            table = source
            if table is None:
                saved = self.store.latest_statistics_snapshot(country, 'discovered_table', key)
                if not saved:
                    continue
                portal = next((line.removeprefix('Портал статистики · ') for line in saved['provenance'].splitlines()
                               if line.startswith('Портал статистики · ')), '')
                if not statistics_publisher_url(saved['document_url'], portal):
                    continue
                table = DiscoveredTable(portal, country, saved['title'], portal)
            if not re.fullmatch(re.escape(table.key_prefix) + '[0-9a-f]{64}', key):
                continue
            saved = self._statistics_snapshot(table, as_of, source_key=key)
            if saved and saved['document_url'] not in recovered:
                self._use_statistics_snapshot(table, saved, countries, emit, error)
                recovered.add(saved['document_url'])
        return bool(recovered)

    def _statistics_snapshot(self, table, as_of, *, source_key=None):
        """Return the newest stored extraction only while it still fits the period."""
        kind = statistics_kind(table)
        if not kind:
            return None
        key = source_key or (table.source_key if isinstance(table, DiscoveredTable) else table.url)
        saved = self.store.latest_statistics_snapshot(table.country, kind, key)
        if saved is None or not statistics_snapshot_current(kind, saved.get('period', ''), as_of):
            return None
        if isinstance(table, DiscoveredTable):
            try:
                timestamp = datetime.fromisoformat(saved['fetched_at'])
                if timestamp.tzinfo is None:
                    return None
                fetched = timestamp.astimezone(timezone.utc).date()
            except (TypeError, ValueError, OverflowError):
                return None
            if not (as_of - timedelta(days=DISCOVERED_SNAPSHOT_DAYS) <= fetched <= as_of
                    and saved['source_key'] == key and statistics_publisher_url(saved['document_url'], table.portal)
                    and saved['provenance'].splitlines()[0] == 'Документ статистики · ' + saved['document_url']):
                return None
            saved['facts'] = verified_discovered_facts(saved['facts'], table.country, as_of)
            if statistics_snapshot_period(table, saved['facts']) != saved['period']:
                return None
        return saved

    def _snapshot_provenance(self, saved):
        if (saved.get('provenance') or '').startswith(STATISTICS_SNAPSHOT_PREFIXES):
            return saved['provenance']
        line = f'Проверенный снимок из хранилища · {saved["period"]}'
        if saved.get('sha256'):
            line += f' · SHA-256 {saved["sha256"]}'
        return line + ('\n' + saved['provenance'] if saved.get('provenance') else '')

    def _use_statistics_snapshot(self, table, saved, countries, emit, error):
        self._market_count('statistics_snapshot_uses')
        log_market('statistics_snapshot', getattr(self, '_active_run_id', None), country=table.country,
                   source=saved['source_key'], host=urlsplit(saved['document_url']).hostname, period=saved['period'],
                   error=type(error).__name__)
        # Keep the exact document when its address still identifies this source.
        target = table
        if isinstance(table, DiscoveredTable):
            target = replace(table, url=saved['document_url'], title=saved['title'])
        elif type(statistics_profile(saved['document_url'])) is type(table):
            target = replace(table, url=saved['document_url'])
        self._save_statistical_source(target, saved['facts'], countries, True, emit,
                                      provenance=self._snapshot_provenance(saved))

    def _store_statistics_snapshot(self, table, document, facts, provenance, *, sha256=''):
        kind, period = statistics_kind(table), statistics_snapshot_period(table, facts)
        if not kind or not period or not document:
            return
        key = table.url
        if isinstance(table, DiscoveredTable):
            if (not statistics_snapshot_current(kind, period, datetime.now(timezone.utc).date())
                    or not statistics_publisher_url(document, table.portal)):
                return
            key = table.source_key
            previous = self.store.latest_statistics_snapshot(table.country, kind, key)
            if previous and previous['document_url'] != document:
                log_market('statistics_document_changed', getattr(self, '_active_run_id', None), source=key)
        self.store.save_statistics_snapshot(
            source_key=key, country=table.country, kind=kind, document_url=document,
            title=table.title, period=period, facts=facts, provenance=provenance, sha256=sha256)

    def _market_retail_input(self, url, country, countries, emit):
        table = statistics_profile(url)
        if not table or table.country != country or country not in countries:
            raise FetchError('Статистическая таблица не соответствует выбранному рынку.')
        as_of = datetime.now(timezone.utc)
        if isinstance(table, (RetailIndexReport, ContractRegister, PublishedSalesReport)):
            self._market_periodic_statistics(table, as_of.date(), countries, emit)
            return
        key = _key('retail-table:v1:', [url, as_of.date() if isinstance(table, TradeWorkbookRegister) else as_of.year])
        facts = None if self._force_refresh else self._cache(key)
        cached = facts is not None
        document = ''
        try:
            if not cached and isinstance(table, TradeWorkbookRegister):
                facts = trade_workbook_facts(self._trade_workbook_download, table, as_of.date(), self._check_cancelled)
                document = table.download_url
                self._put_cache(key, facts, ttl=21600)
            elif not cached:
                self._checkpoint()
                self._take_request()
                started = time.monotonic()
                try:
                    raw = (self.fetcher.fetch_document(url) if isinstance(table, AnnualIndicator)
                           else self.fetcher.fetch_spreadsheet(url))
                finally:
                    self._market_timed('document_download', started)
                if not raw.url.startswith('https://') or domain_of(raw.url) != domain_of(url):
                    raise FetchError('Статистическая таблица перенаправлена на другой сайт.')
                started = time.monotonic()
                try:
                    content = raw.text.encode('utf-8') if isinstance(table, (AnnualIndicator, PublishedSalesReport)) else raw.content
                    facts = statistics_facts(content, table, as_of.date(), checkpoint=self._check_cancelled)
                finally:
                    self._market_timed('extraction', started)
                document = raw.url
                self._put_cache(key, facts, ttl=86400)
        except TransientFetchError as exc:
            saved = self._statistics_snapshot(table, as_of.date())
            if saved is None:
                raise
            self._use_statistics_snapshot(table, saved, countries, emit, exc)
            return
        if document:
            self._store_statistics_snapshot(table, document, facts,
                                            f'Документ статистики · {document}')
        self._save_statistical_source(table, facts, countries, cached, emit)

    def _market_periodic_statistics(self, table, as_of, countries, emit):
        key = _key('periodic-statistics:v1:', [table.url, as_of.isoformat()])
        if not self._force_refresh and (saved := self._cache(key)) is not None:
            self._save_statistical_source(replace(table, url=saved['url']), saved['facts'], countries,
                                          True, emit, provenance=saved['provenance'])
            return
        try:
            document, facts = self._discover_statistical_report(table, as_of)
        except TransientFetchError as exc:
            saved = self._statistics_snapshot(table, as_of)
            if saved is None:
                raise
            self._use_statistics_snapshot(table, saved, countries, emit, exc)
            return
        provenance = f'Документ статистики · {document}'
        if isinstance(table, PublishedSalesReport):
            fact = next(iter(facts.values()))[0]
            provenance += '\nДата отбора · ' + fact['period'].split('/')[1]
        self._store_statistics_snapshot(table, document, facts, provenance)
        self._put_cache(key, {'url': document, 'facts': facts, 'provenance': provenance}, ttl=21600)
        self._save_statistical_source(replace(table, url=document), facts, countries, False, emit,
                                      provenance=provenance)

    def _discover_statistical_report(self, table, as_of):
        started = time.monotonic()
        try:
            if table.url in STATISTICS_SOURCES:
                self._checkpoint()
                self._take_request()
                catalog = self.fetcher.fetch_document(table.url)
                if not catalog.url.startswith('https://') or domain_of(catalog.url) != domain_of(table.url):
                    raise FetchError('Каталог статистики перенаправлен на другой сайт.')
                candidates = statistics_candidates(table, catalog.text, as_of)
            else:
                # Previously saved jobs may still refer to the original document.
                candidates = [(url, None) for url in (table.url, getattr(table, 'alternate_url', '')) if url]
            transient = None
            newest_article = None
            for url, year in candidates:
                self._checkpoint()
                self._take_request()
                try:
                    if isinstance(table, RetailIndexReport):
                        raw = self.fetcher.fetch_statistics_pdf(url)
                    elif isinstance(table, ContractRegister):
                        raw = self.fetcher.fetch_spreadsheet(url, max_bytes=table.max_bytes)
                    else:
                        raw = self.fetcher.fetch_document(url)
                    if type(statistics_profile(raw.url)) is not type(table) or domain_of(raw.url) != domain_of(table.url):
                        raise FetchError('Статистический документ перенаправлен за пределы каталога.')
                    source = replace(table, expected_year=year) if isinstance(table, ContractRegister) else table
                    content = raw.text.encode('utf-8') if isinstance(table, PublishedSalesReport) else raw.content
                    facts = statistics_facts(content, source, as_of, checkpoint=self._check_cancelled)
                    if not isinstance(table, PublishedSalesReport):
                        return raw.url, facts
                    sample = next(iter(facts.values()))[0]['period'].split('/')[1]
                    if newest_article is None or sample > newest_article[0]:
                        newest_article = (sample, raw.url, facts)
                except TransientFetchError as exc:
                    transient = exc
                except FetchError:
                    continue
            if newest_article is not None:
                return newest_article[1:]
            if transient is not None:
                raise transient
            raise FetchError('В каталоге нет документов с подтверждённым периодом и структурой.')
        finally:
            self._market_timed('document_download', started)

    def _trade_workbook_download(self, url):
        self._take_request()
        self.store.execute('INSERT INTO usage_log(provider,operation,credits,created_at) VALUES(?,?,?,?)',
                           ('rss', 'public_document', 0, now()))
        started = time.monotonic()
        try:
            return self.fetcher.fetch_spreadsheet(url).content
        finally:
            self._market_timed('document_download', started)

    def _exchange_document(self, url, key):
        payload = None if self._force_refresh else self._cache(key)
        if payload is not None:
            self._market_count('document_cache_hits')
            return payload, True
        self._checkpoint()
        self._take_request()
        self.store.execute('INSERT INTO usage_log(provider,operation,credits,created_at) VALUES(?,?,?,?)',
                           ('rss', 'public_document', 0, now()))
        started = time.monotonic()
        try:
            payload = self.fetcher.fetch_public_json(url)
        finally:
            self._market_timed('document_download', started)
        return payload, False

    def _market_exchange_input(self, run_id, source, task, emit):
        countries = task['selected_countries']
        if source.country != task['country'] or source.country not in countries:
            raise FetchError('Реестр биржи не соответствует выбранному рынку.')
        key = _key('exchange-sessions:v2:', [run_id, source.url])
        snapshot = self._cache(key)
        if snapshot is None:
            try:
                calendar_key = _key('exchange-calendar:v1:', source.url)
                calendar, cached = self._exchange_document(source.sessions_url, calendar_key)
                sessions = exchange_sessions(calendar, source, exchange_market_date(datetime.now(timezone.utc)))
            except TransientFetchError as exc:
                saved = self._statistics_snapshot(source, exchange_market_date(datetime.now(timezone.utc)))
                if saved is None:
                    raise
                self._use_statistics_snapshot(source, saved, countries, emit, exc)
                return False
            if not cached:
                self._put_cache(calendar_key, calendar, ttl=1800)
            snapshot = {'sessions': [(day.isoformat(), identity) for day, identity in sessions],
                        'trades': {}, 'completed': {}, 'live': not cached}
            self._put_cache(key, snapshot, ttl=7 * 86400)
            task.pop('cursor', None)
            task.update(entries_seen=len(sessions), entries_selected=len(sessions))
            return True

        offset = task.get('cursor', 0)
        trades = snapshot['trades']
        if offset < len(snapshot['sessions']):
            day, session_id = snapshot['sessions'][offset]
            url = source.reports_url + '?' + urlencode({'per_page': 100, 'page': 1, 'group': session_id, 'locale': 'ru'})
            session_key = _key('exchange-session:v2:', [url, day])
            try:
                payload, cached = self._exchange_document(url, session_key)
                session_trades = {str(identity): list(trade) for identity, trade in
                                  exchange_trades(payload, source, session_id).items()}
                if any(identity in trades and trades[identity] != trade for identity, trade in session_trades.items()):
                    raise FetchError('В отчёте биржи обнаружены противоречивые записи об одной сделке.')
            except FetchError as exc:
                self._check_cancelled()
                if isinstance(exc, TransientFetchError) and not task.get('failures'):
                    raise
                log_market('exchange_session_unavailable', run_id, day=day, error=type(exc).__name__)
            else:
                if not cached:
                    self._put_cache(session_key, payload, ttl=86400)
                snapshot['completed'][str(session_id)] = day
                trades.update(session_trades)
                snapshot['live'] |= not cached
            task.pop('failures', None)
            self._put_cache(key, snapshot, ttl=7 * 86400)
            task['cursor'] = offset + 1
            if task['cursor'] < len(snapshot['sessions']):
                return True
        completed = [date.fromisoformat(day) for day in snapshot['completed'].values()]
        facts = exchange_facts(source, completed, trades)
        if facts:
            provenance = f'Документ статистики · {source.reports_url}'
            self._store_statistics_snapshot(source, source.reports_url, facts, provenance)
            self._save_statistical_source(source, facts, countries, not snapshot['live'], emit,
                                          provenance=provenance)
        else:
            self._source_responded('rss', cached=not snapshot['live'])
        self._market_count('exchange_sessions', len(completed))
        self._market_count('exchange_trades', len(trades))
        return False

    def _save_statistical_source(self, table, facts, countries, cached, emit, *, provider='rss', provenance=''):
        self._source_responded(provider, cached=cached)
        for product, items in facts.items():
            for item in items:
                item['event_key'] = event_key(product, item['metric'], item['value'], item['unit'],
                                              item['period'], item['country'], item['excerpt'])
        text = '\n'.join(item['excerpt'] for items in facts.values() for item in items)
        if provenance:
            text = provenance + '\n' + text
        title = ('Исторический снимок — ' + table.title
                 if provenance.startswith(STATISTICS_SNAPSHOT_PREFIXES) else table.title)
        self._market_evidence(SearchResult(table.url, title, text, table.country, metadata={
            'official_statistics': True, 'selected_countries': countries, 'provider': provider,
        }), emit, prepared_facts=facts)

    def _market_evidence(self, result, emit, *, prepared_source=None, prepared_facts=None, screened=False):
        text = result.title + '. ' + result.snippet
        if prepared_facts is not None:
            text = result.title + '.\n' + result.snippet
        source_id = prepared_source
        url = result.url
        structured_names = []
        as_of = datetime.now(timezone.utc)
        published_at = normalize_search_date(result.published_at, as_of)
        if screened:
            if not market_publication_possible(published_at, as_of):
                self._market_count('publication_rejected_date')
                return
        elif not self._market_candidate(result):
            return
        portfolio = getattr(self, '_active_kind', None) == 'market'
        syndicated = result.metadata.get('syndicated_text') if published_at else None
        if syndicated and not source_id:
            self._market_count('syndicated_pages')
            text = result.title + '.\n' + syndicated
        elif not result.metadata.get('official_statistics') and not source_id:
            try:
                page = self._page(result.url, result.country)
                if result.metadata.get('reference'):
                    self._source_responded('rss', cached=bool(getattr(self._operation, 'source_cache', False)))
                published_at = normalize_search_date(page.get('published_at'), as_of) or published_at
                if not market_publication_possible(published_at, as_of):
                    self._market_count('publication_rejected_date')
                    return
                page_text = page.get('market_text')
                if screened and not page_text:
                    return
                page_title = str(page.get('title') or '')
                if not result.title or (portfolio and page_text and page_title):
                    result.title = page_title
                text = result.title + '.\n' + (page_text or result.snippet)
                structured_names = [record['name'] for record in page.get('products', ())]
                url = page.get('url', result.url)
                result.metadata['advertised_feeds'] = page.get('advertised_feeds', [])
                result.metadata['feed_discovery_origin'] = url
            except FetchError as exc:
                self._market_count('page_error_' + type(exc).__name__)
                result.metadata['market_page_error'] = str(exc)[:500]
                result.metadata['market_page_transient'] = isinstance(exc, TransientFetchError)
                result.metadata['market_page_retry'] = getattr(exc, 'retry_after', 0)
                if screened:
                    return
        self._check_cancelled()
        selected = result.metadata.get('selected_countries')
        key = _key(MARKET_RULES_VERSION + ':', [_market_url(url), text, result.title, published_at,
                   structured_names, result.metadata.get('product'), result.metadata.get('measurements')])
        snapshot = ({'facts': prepared_facts, 'rejected': {}} if prepared_facts is not None
                    else self._cache(key) if portfolio and not prepared_source else None)
        reused = snapshot is not None and prepared_facts is None
        if snapshot is None:
            started = time.monotonic()
            snapshot = self._publication_facts(text, result, published_at, structured_names, portfolio)
            self._market_timed('extraction', started)
            if portfolio and not result.metadata.get('market_page_error'):
                self._put_cache(key, snapshot, ttl=7 * 86400)
        elif reused:
            self._market_count('extraction_cache_hits')
        rejected = Counter(snapshot['rejected'])
        saved = []
        for product, observations in snapshot['facts'].items():
            self._check_cancelled()
            self._market_count('facts_extracted', len(observations))
            qualified = []
            for item in observations:
                if selected and item['country'] not in selected:
                    rejected['other_region'] += 1
                elif portfolio and item['metric'] != 'imports' and not _current_fact(item, as_of):
                    rejected['recency_unproven'] += 1
                else:
                    qualified.append(item)
            observations = qualified
            if not observations:
                continue
            if not source_id:
                source_id = self.store.put_source(url, result.title, text[:100000], published_at)
            result.metadata['market_source_id'] = source_id
            if prepared_source and published_at:
                self.store.execute("UPDATE sources SET published_at=? WHERE id=? AND published_at=''", (published_at, source_id))
            normalized = (market_product_kind(product) or product) if portfolio else normalize_product(product)
            row = self.store.ensure_generic_product(product, normalized)
            saved.append(product)
            inserted = 0
            with self.store.db as db:
                for item in observations:
                    approximate = int(item.get('approximate', False))
                    inserted += db.execute('''INSERT OR IGNORE INTO market_observations
                        (product_id,source_id,metric,value,unit,period,country,published_at,excerpt,measured,event_key,
                         created_at,approximate)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''', (row['id'], source_id, item['metric'], item['value'],
                        item['unit'], item['period'], item['country'], item['published_at'], item['excerpt'],
                        int(item['measured']), item['event_key'], now(), approximate)).rowcount
                    db.execute('''INSERT INTO market_observation_sources
                        (observation_id,source_id,excerpt,published_at,approximate)
                        SELECT id,?,?,?,? FROM market_observations WHERE product_id=? AND event_key=?
                        ON CONFLICT(observation_id,source_id) DO UPDATE SET approximate=excluded.approximate
                        WHERE market_observation_sources.excerpt=excluded.excerpt''',
                        (source_id, item['excerpt'], item['published_at'], approximate, row['id'], item['event_key']))
                    if portfolio:
                        db.execute('''INSERT OR IGNORE INTO market_observation_scopes(observation_id,source_id,countries)
                            SELECT id,?,? FROM market_observations WHERE product_id=? AND event_key=?''',
                                   (source_id, self._market_scope, row['id'], item['event_key']))
                    if item['metric'] in ('demand_decline', 'imports'):
                        continue
                    description = (measurement_basis({**item, 'name': product, 'text': text}) if item['measured']
                                   else 'Публичный сигнал: ' + item['excerpt'])
                    db.execute('''INSERT OR IGNORE INTO market_signals
                        (product_id,source_id,country,kind,description,score,created_at) VALUES(?,?,?,?,?,?,?)''',
                        (row['id'], source_id, item['country'], 'measured_' + item['metric'] if item['measured'] else 'indirect_publication',
                         description[:1000], 0, now()))
            self._market_count('facts_accepted', len(observations))
            self._market_count('duplicate_facts', len(observations) - inserted)
            if inserted and any(item['metric'] not in ('demand_decline', 'imports') for item in observations):
                self._market_confirmed(inserted)
        if not source_id and (not portfolio or not getattr(self._operation, 'recovery', False)) and any(
                (not selected or fact['country'] in selected) and (not portfolio or _current_fact(fact, as_of))
                for item in unresolved_product_candidates(text)
                for fact in extract_observations(item['name'], text, result.country, published_at, title=result.title)):
            result.metadata['market_source_id'] = self.store.put_source(url, result.title, text[:100000], published_at)
        if saved:
            emit('Сохранены данные рынка: ' + ', '.join(saved[:6]) + '.')
        if portfolio:
            self._market_count('publications_processed')
            if saved:
                with self._request_lock:
                    self._market_metrics['useful'][result.metadata.get('provider', 'other')] += 1
            else:
                self._market_count('publications_without_facts')
            for reason, count in rejected.items():
                self._market_count('rejected_' + reason, count)
            log_market('publication', self._active_run_id, publication=_key('', _market_url(url))[:16],
                       source_id=source_id, adapter=result.metadata.get('provider'),
                       groups=len(saved), extracted=sum(map(len, snapshot['facts'].values())), rejected=dict(rejected),
                        mode='statistical_table' if prepared_facts is not None else 'cache' if reused else
                            'feed' if syndicated else 'snippet' if result.metadata.get('market_page_error') else 'source')

    def _publication_facts(self, text, result, published_at, structured_names, portfolio):
        rejected = Counter()
        localized = {product for product, _ in localized_claims(
            text, COUNTRY_NAMES, published_at, reject=lambda reason: rejected.update((reason,)))}
        if portfolio:
            # Product vocabulary in navigation and unrelated paragraphs adds
            # CPU work without supplying another candidate demand claim.
            relevant = ' '.join(sentence for sentence in re.split(SENTENCE_BOUNDARY, text, flags=re.I)
                                if SIGNAL.search(sentence) or TRANSACTION.search(sentence) or MARKET_HINT.search(sentence))
            candidates = market_product_candidates(relevant, structured_names=structured_names,
                                                   on_invalid=lambda: rejected.update(('product_name_invalid',)))
            candidates = sorted(set(candidates) | reported_list_products(text) | localized
                                | {product for product, _ in reported_sales_growth(text, published_at)})
            if not candidates:
                rejected['no_product'] += 1
        else:
            candidates = sorted(set(product_candidates(text, structured_names=structured_names)) | localized)
        structured_product = result.metadata.get('product')
        if structured_product and matches_product(normalize_product(structured_product), text):
            candidates = [normalize_product(structured_product)]
        facts = {}
        for product in candidates:
            self._check_cancelled()
            observations = extract_observations(product, text, result.country, published_at, result.metadata,
                                                title=result.title, reject=lambda reason: rejected.update((reason,)))
            observations.extend(market_declines(product, text, published_at, title=result.title))
            if observations:
                facts[product] = observations
        return {'facts': facts, 'rejected': dict(rejected)}

    @staticmethod
    def _market_confirmation_candidate(result, summary, product, country):
        as_of = datetime.now(timezone.utc)
        if country_from(summary, fallback=country, market_fact=True) != country:
            return False
        if not market_publication_possible(normalize_search_date(result.published_at, as_of), as_of):
            return False
        # GDELT already searched the body for demand terms and returns the
        # headline only. Verify its article instead of requiring a repeated
        # demand phrase in the headline.
        if not (result.metadata.get('provider') == 'gdelt' or SIGNAL.search(summary)
                or TRANSACTION.search(summary) or MARKET_HINT.search(summary)
                or multilingual_market_hint(summary) or re.search(r'\bconsumption\b', summary, re.I)):
            return False
        if matches_product(product, summary) or market_product_kind(product) in market_product_candidates(summary):
            return True
        return localized_product_mentioned(product, summary, tuple({COUNTRY_LANGUAGES[country], 'en'}))

    @staticmethod
    def _market_candidate(result):
        as_of = datetime.now(timezone.utc)
        if not market_publication_possible(normalize_search_date(result.published_at, as_of), as_of):
            return False
        summary = result.title + ' ' + result.snippet
        if result.metadata.get('provider') == 'exa':
            return bool(MARKET_INDEX_HINT.search(summary) or (_QUANTIFIED_MARKET_HINT.search(summary) and (
                SIGNAL.search(summary) or TRANSACTION.search(summary) or multilingual_market_hint(summary))))
        return bool(result.metadata.get('official_statistics') or result.metadata.get('provider') in ('rss', 'gdelt')
                    or SIGNAL.search(summary) or TRANSACTION.search(summary) or MARKET_HINT.search(summary)
                    or multilingual_market_hint(summary) or product_candidates(summary))

    @staticmethod
    def _market_reserve_priority(result):
        if result.metadata.get('provider') != 'exa' or not result.title.strip() or is_directory(result.url):
            return 0
        as_of = datetime.now(timezone.utc)
        stamp = normalize_search_date(result.published_at, as_of)
        if not market_publication_possible(stamp, as_of):
            return 0
        summary = result.title + ' ' + result.snippet
        if (SIGNAL.search(summary) or TRANSACTION.search(summary) or MARKET_HINT.search(summary)
                or multilingual_market_hint(summary)):
            return 3
        if product_candidates(summary):
            return 2
        # A publication hit from a regional market query can have a generic summary.
        regional_query = result.metadata.get('selected_countries') or result.country
        return int(bool(regional_query and (stamp or urlsplit(result.url).path.strip('/'))))

    def market_ranking(self, countries, limit=10):
        return market_ranking(self.store, countries, limit, assessment=True)

    def _refresh_offer_market_context(self, product_id, product_name, country):
        """Collect a small, cached set of current product-market evidence without using the LLM."""
        key = _key('offer-market-context:v1:', [product_id, country])
        cached = self._cache(key)
        if cached is not None:
            return cached

        providers = self._providers()
        search_plan = []
        if 'rss' in providers:
            search_plan.append(('rss', product_name, 8))
        if 'gdelt' in providers:
            search_plan.append(('gdelt', f'{product_name} рынок спрос продажи', 5))
        for name in self._web_route(providers)[:2]:
            search_plan.append((name, f'{product_name} рынок спрос продажи тенденции {country}', 5))

        relevant_results, attempted = [], set()
        for name, query, limit in search_plan:
            self._check_cancelled()
            if name in attempted:
                continue
            attempted.add(name)
            provider = providers.get(name)
            if provider is None:
                continue
            try:
                found = self._search(name, provider, query, country, limit=limit)
            except Paused:
                raise
            except ProviderError:
                continue
            known_urls = {item.url.split('#', 1)[0] for item in relevant_results}
            for result in found:
                if not result.url.startswith(('https://', 'http://')):
                    continue
                summary = (result.title + ' ' + result.snippet).strip()
                if not matches_product(product_name, summary) and normalize_product(product_name) not in product_candidates(summary):
                    continue
                identity = result.url.split('#', 1)[0]
                if identity not in known_urls:
                    relevant_results.append(result)
                    known_urls.add(identity)
            if len(relevant_results) >= 3:
                break

        context, seen = [], set()
        cutoff = datetime.now(timezone.utc) - timedelta(days=540)
        for result in relevant_results:
            self._check_cancelled()
            if len(context) >= 3:
                break
            url = result.url.split('#', 1)[0]
            if url in seen:
                continue
            seen.add(url)
            summary = (result.title + ' ' + result.snippet).strip()
            if not matches_product(product_name, summary) and normalize_product(product_name) not in product_candidates(summary):
                continue
            try:
                page = self._page(url, country)
            except FetchError:
                continue
            body = page.get('market_text') or page.get('text') or result.snippet
            combined = ' '.join((result.title, result.snippet, body))
            if not matches_product(product_name, combined) and normalize_product(product_name) not in product_candidates(combined):
                continue
            published_at = normalize_search_date(page.get('published_at') or result.published_at,
                                                 datetime.now(timezone.utc))
            if published_at:
                try:
                    if datetime.fromisoformat(published_at).replace(tzinfo=timezone.utc) < cutoff:
                        continue
                except ValueError:
                    published_at = ''
            excerpt = current_demand_excerpt(product_name, body)
            if not excerpt:
                selected = []
                for sentence in re.split(SENTENCE_BOUNDARY, body):
                    sentence = ' '.join(sentence.split())
                    if len(sentence) < 35 or not matches_product(product_name, sentence):
                        continue
                    selected.append(sentence[:360])
                    if len(selected) == 2:
                        break
                excerpt = ' '.join(selected)[:650]
            if not excerpt:
                continue
            source_id = self.store.put_source(page.get('url', url), page.get('title') or result.title,
                                              body[:12000], published_at)
            self.store.execute('UPDATE sources SET fetched_at=? WHERE id=?', (now(), source_id))
            context.append({'source_id': source_id, 'excerpt': excerpt[:650],
                            'published_at': published_at, 'country': country,
                            'url': page.get('url', url), 'title': (page.get('title') or result.title)[:240]})
            # Numeric market observations use the existing strict validator;
            # qualitative excerpts remain labelled as context only.
            if self._market_candidate(result):
                try:
                    self._market_evidence(result, lambda _message: None, prepared_source=source_id)
                except (FetchError, ValueError):
                    pass

        self._put_cache(key, context, ttl=24 * 60 * 60)
        return context

    def refresh_offer_evidence(self, product_id, company_id, *, cancel=None):
        """Refresh company evidence and a compact current market context before drafting."""
        if not self._lock.acquire(blocking=False):
            return
        previous_cancel = self._cancel
        previous_limit = self._limit
        previous_requests = self._requests
        previous_kind = getattr(self, '_active_kind', None)
        previous_run = getattr(self, '_active_run_id', None)
        previous_responded = set(self._responded)
        previous_unavailable = set(self._unavailable)
        try:
            self._cancel = cancel if cancel is not None else threading.Event()
            self._check_cancelled()
            self._requests = 0
            try:
                configured_limit = int(self.store.get_setting('search.request_limit', 100))
            except (TypeError, ValueError):
                configured_limit = 100
            self._limit = max(20, configured_limit)
            self._active_run_id = None
            self._active_kind = 'offer_context'
            card = self.store.one('''SELECT f.source_ids,f.activity_profile,f.fit_key,f.reason,c.domain,
                c.name,c.branch_name,c.country,p.name AS product_name FROM company_fit f JOIN companies c ON c.id=f.company_id
                JOIN products p ON p.id=f.product_id
                WHERE f.product_id=? AND f.company_id=? AND f.status='FIT' ''', (product_id, company_id))
            if not card:
                return

            # Refresh only the selected company's own pages. A branch must not
            # inherit evidence from the headquarters' generic site.
            if card['domain'] and not card['branch_name']:
                ids = json.loads(card['source_ids'])
                profile = json.loads(card['activity_profile'] or '{}')
                activities = profile.get('activities', [])
                quotes = {}
                for activity in activities:
                    if activity.get('source_id') in ids and activity.get('quote'):
                        quotes.setdefault(activity['source_id'], []).append(activity['quote'])
                cutoff = time.time() - 86400
                fetcher = SafeFetcher()
                if hasattr(fetcher, 'cancel_check'):
                    fetcher.cancel_check = self._check_cancelled
                replacements, attempted = {}, 0
                for sid, required in quotes.items():
                    self._check_cancelled()
                    source = self.store.one('SELECT * FROM sources WHERE id=?', (sid,))
                    if not source or domain_of(source['url']) != card['domain'] or is_directory(source['url']):
                        continue
                    try:
                        if datetime.fromisoformat(source['fetched_at']).timestamp() >= cutoff:
                            continue
                    except (TypeError, ValueError):
                        continue
                    attempted += 1
                    if attempted > 2:
                        break
                    try:
                        raw = fetcher.fetch(source['url'])
                    except FetchError:
                        continue
                    page = parse_page(raw.text, raw.url, card['country'])
                    if domain_of(raw.url) != card['domain'] or company_identity(page['name']) != company_identity(card['name']):
                        continue
                    refreshed = page.get('organization_text') or page['text']
                    from .fit_rules import evaluate_fit
                    refusal = evaluate_fit(card['product_name'], [{'text': refreshed}], {}, card['country'])
                    if refusal['status'] == 'NOT_FIT':
                        raise ValueError('Предложение не подготовлено: ' + refusal['reason'])
                    if (saved := re.search(r' Основание: «(.+?)»\s*$', card['reason'], re.S)) and saved[1] in source['text']:
                        required = required + [saved[1]]
                    if not all(clean_text(quote) in clean_text(refreshed) for quote in required):
                        continue
                    new_id = self.store.put_source(raw.url, page['title'], refreshed, page['published_at'])
                    self.store.execute('UPDATE sources SET fetched_at=? WHERE id=?', (now(), new_id))
                    replacements[sid] = new_id
                if replacements:
                    for activity in activities:
                        if activity.get('source_id') in replacements:
                            activity['source_id'] = replacements[activity['source_id']]
                    self.store.execute('''UPDATE company_fit SET source_ids=?,activity_profile=?
                        WHERE product_id=? AND company_id=? AND status='FIT' AND fit_key=? AND reason=?
                        AND source_ids=? AND activity_profile=?''',
                        (json.dumps(list(dict.fromkeys(replacements.get(sid, sid) for sid in ids))),
                         json.dumps(profile, ensure_ascii=False), product_id, company_id,
                         card['fit_key'], card['reason'], card['source_ids'], card['activity_profile']))

            country = card['country'] or next(iter(self.store.get_setting('research.countries', ['Россия'])), 'Россия')
            try:
                self._refresh_offer_market_context(product_id, card['product_name'], country)
            except Paused:
                raise
            except (ProviderError, FetchError, ValueError):
                # Market context is supplemental. A source outage must not
                # destroy a valid company evidence card or prevent a grounded draft.
                pass
        finally:
            self._cancel = previous_cancel
            self._limit = previous_limit
            self._requests = previous_requests
            self._active_kind = previous_kind
            self._active_run_id = previous_run
            self._responded = previous_responded
            self._unavailable = previous_unavailable
            self._lock.release()

    def _same_ai_evidence(self, product_name, existing, pages, metadata, country):
        """Keep accepted AI reasoning only while its cited evidence is still current."""
        if not existing or existing['status'] != 'FIT' or not existing['ai_checked_key']:
            return False
        match = re.search(r' Основание: «(.+?)»\s*$', existing['reason'] or '', re.S)
        if not match or len(match[1]) < 15:
            return False
        quote = clean_text(match[1])
        try:
            ids = json.loads(existing['source_ids'])
        except (TypeError, ValueError):
            return False
        if not isinstance(ids, list):
            return False
        cited_urls = set()
        for sid in ids:
            source = self.store.one('SELECT url,text FROM sources WHERE id=?', (sid,)) if type(sid) is int else None
            if source and quote in clean_text(source['text']):
                cited_urls.add(source['url'])
        if not any(page.get('url') in cited_urls and quote in clean_text(page.get('text', '')) for page in pages):
            return False
        # Recheck provenance and current denials without requiring the semantic
        # relationship to fit the same limited rules that originally deferred it.
        from .fit_rules import semantic_evidence_allowed
        return semantic_evidence_allowed(product_name, pages, quote)

    def _finish_potential(self, decision):
        """Accept a grounded commercial hypothesis, not a claim of an order."""
        if decision['status'] != 'INSUFFICIENT_EVIDENCE' or not decision['potential']:
            return decision
        profile = decision.get('profile') or {}
        if not profile.get('relationship') or profile.get('rule') not in {
                'potential:office_outfit', 'potential:hospitality', 'potential:furniture'}:
            return decision
        for fact in profile.get('activities', []):
            sid, quote = fact.get('source_id'), fact.get('quote')
            source = self.store.one('SELECT text FROM sources WHERE id=?', (sid,)) if type(sid) is int else None
            if ('potential:' + fact.get('code', '') == profile['rule'] and source and quote
                    and clean_text(quote) in clean_text(source['text'])):
                profile['completed_search'] = True
                return {**decision, 'status': 'FIT', 'potential': False, 'profile': profile,
                        'reason': decision['reason'].replace('Нужна проверка применимости',
                            'Возможное применение требует уточнения у получателя для')}
        return decision

    def verify_company(self, product_id, company_id, emit=lambda message: None, cancel=None):
        """Inspect exactly one saved company, preserving its identity and contacts."""
        if not self._lock.acquire(blocking=False):
            raise ProviderError('Дождитесь завершения текущего исследования.')
        try:
            company = self.store.one('SELECT * FROM companies WHERE id=?', (company_id,))
            fit = self.store.one('SELECT * FROM company_fit WHERE product_id=? AND company_id=?',
                                 (product_id, company_id))
            if not company or not fit:
                raise ValueError('Компания для выбранного товара не найдена.')
            if company.get('branch_name') or company.get('address'):
                # The head office site alone is not proof for a particular branch.
                raise ValueError('Для филиала нужны отдельные подтверждения деятельности; сайт головной организации недостаточен.')
            if not company['url']:
                raise ValueError('Официальный сайт не найден. Невозможно подтвердить связь с товаром.')
            self._cancel = cancel or threading.Event()
            self._requests = 0
            self._limit = max(5, int(self.store.get_setting('search.request_limit', 100)))
            self._active_run_id = None
            self._active_kind = 'company_check'
            emit('Проверяем сайт и контакты компании.')
            self._company(product_id, SearchResult(company['url'], company['name'], country=company['country']),
                          False, emit, target_company_id=company_id)
            return self.store.one('SELECT status,reason FROM company_fit WHERE product_id=? AND company_id=?',
                                  (product_id, company_id))
        finally:
            self._active_run_id = None
            self._active_kind = None
            self._lock.release()

    def _company(self, product_id, result, manual, emit, *, preliminary=False, target_company_id=None):
        product = self.store.one('SELECT * FROM products WHERE id=?', (product_id,))
        meta = dict(result.metadata)
        pages, source_ids, contacts = [], [], []
        homepage = None
        errors, rejected_urls = [], set()
        rejected_redirect = None
        if meta.get('discovery_source_id'):
            source_ids.append(meta['discovery_source_id'])
        application = meta.pop('application', None)
        if isinstance(application, dict) and isinstance(application.get('quote'), str):
            proof = self.store.one('SELECT url,text FROM sources WHERE id=?', (application.get('source_id'),))
            if (proof and proof['url'] == application.get('url')
                    and application.get('quote') in proof['text']
                    and (application['direction'], application['quote']) in documented_buyer_applications(
                        product['name'], proof['text'])):
                meta['application'] = application
        if meta.get('source_url'):
            sid = self.store.put_source(meta['source_url'], result.title, result.snippet)
            source_ids.append(sid)
            meta['structured_source_id'] = sid
            meta['structured_text'] = result.snippet
            for value in meta.get('emails', []):
                contacts.extend(('email', email, sid) for email in emails_in(value))
            for value in meta.get('phones', []):
                normalized = phone_normalize(value, result.country)
                if normalized:
                    contacts.append(('phone', normalized, sid))
        # Preserve the supplied public site even when its first fetch fails, so
        # the user can still open it manually from the company card.
        official_url = result.url if not is_directory(result.url) and not public_source_host(result.url) else ''
        if official_url:
            try:
                entry = urlsplit(result.url)
                root_url = urlunsplit((entry.scheme, entry.netloc, '/', '', ''))
                can_fallback = bool(not preliminary and not target_company_id and root_url != result.url
                                    and (entry.path.strip('/') or entry.query))
                fallback = False
                try:
                    if can_fallback and not manual:
                        # Leave time in the site task for official alternatives.
                        with self.fetcher.limit_task_time(BUYER_SITE_SECONDS / 2):
                            first = self._page(result.url, result.country)
                    else:
                        first = self._page(result.url, result.country)
                except FetchError as exc:
                    if not can_fallback:
                        raise
                    errors.append(f'Страница кандидата: {exc}')
                    fallback = True
                    first = self._page(root_url, result.country)
                site_domain = domain_of(first['url'])
                expected_name = company_identity(result.title)
                different_structured_site = (meta.get('source_url') and site_domain != domain_of(result.url)
                                             and (not expected_name or expected_name != company_identity(first['name'])))
                changed_target_site = bool(target_company_id and domain_of(result.url) != site_domain)
                changed_fallback_site = fallback and domain_of(result.url) != site_domain
                if (is_directory(first['url']) or public_source_host(first['url']) or different_structured_site
                        or changed_target_site or changed_fallback_site):
                    rejected_urls.add(first['url'])
                    rejected_redirect = (result.url, first['url'])
                    official_url = ''
                    raise FetchError('Адрес перенаправляет на справочник или сайт другой организации.')
                if first.get('publication') and not manual:
                    if run_id := getattr(self, '_active_run_id', None):
                        self._enqueue(run_id, {'phase': 'discovery', 'url': first['url'],
                            'country': result.country, 'result': result.to_dict(), 'query': product['name']})
                    emit(f'{result.url}: публикация направлена на поиск упомянутых организаций.')
                    if meta.get('source_url'):
                        official_url = ''
                        raise FetchError('Ссылка из справочника ведёт на публикацию.')
                    return
                pages.append(first)
                official_url = first['url']
                page_limit = (1 if preliminary else
                              3 if getattr(self, '_active_kind', None) == 'companies' and meta.get('provider') == 'overpass'
                              else max(1, min(int(self.store.get_setting('search.page_limit', 5)), 12)))
                related = [url for url, label in first.get('named_links', ())
                           if matches_product(product['name'], label)]
                todo = list(dict.fromkeys(related + first['links']))
                todo = [url for url in todo if domain_of(url) == site_domain and research_page_address(url)]
                root = urlsplit(first['url'])
                root_url = urlunsplit((root.scheme, root.netloc, '/', '', ''))
                if fallback or root_url == first['url']:
                    homepage = first
                if not fallback and root_url != first['url']:
                    todo = [root_url] + todo
                # Only consult sitemap when direct page links cannot fill the bounded crawl.
                requested_contacts = not (first.get('emails') or first.get('phones'))
                if (len(todo) < page_limit - 1 and meta.get('provider') != 'overpass'
                        and (fallback or manual or requested_contacts or not first.get('organization_text'))):
                    try:
                        document = self._document(urlunsplit((root.scheme, root.netloc, '/sitemap.xml', '', '')), source='website')
                        todo = list(dict.fromkeys(todo + sitemap_links(document['text'], first['url'])))
                    except FetchError:
                        pass
                seen = {first['url'], result.url}
                attempts = 1
                for url in todo:
                    if attempts >= page_limit:
                        break
                    if url in seen or domain_of(url) != site_domain:
                        continue
                    seen.add(url)
                    attempts += 1
                    try:
                        page = self._page(url, result.country)
                        if domain_of(page['url']) != site_domain:
                            rejected_urls.add(page['url'])
                            errors.append('Страница сайта перенаправляет на другую организацию.')
                            continue
                        if url == root_url and not page.get('publication'):
                            first_id, root_id = first.get('legal_id'), page.get('legal_id')
                            if first_id and root_id and first_id != root_id:
                                continue
                            homepage = page
                            if not target_company_id and not manual and not meta.get('source_url'):
                                official_url = page['url']
                        if page.get('publication'):
                            continue
                        pages.append(page)
                        # Contact hubs often link to regional offices one level
                        # deeper. Reuse this crawl's limit and same-site guard.
                        discovered = [target for target in page['links'] if target not in seen
                                      and target not in todo and domain_of(target) == site_domain
                                      and re.search(r'contact|kontakt|контакт|branch|filial|филиал|location|адрес',
                                                    target, re.I)]
                        todo.extend(discovered)
                    except FetchError as exc:
                        errors.append(str(exc))
            except FetchError as exc:
                errors.append(str(exc))
        elif not meta.get('source_url'):
            errors.append('Ссылка ведёт на справочник или публикацию; официальный сайт компании не установлен.')
        site_name = (homepage or {}).get('name', '')
        name = (result.title if meta.get('source_url') else
                site_name if site_name and site_name != domain_of(official_url) else next(
            (page['name'] for page in pages if page['name'] and page['name'] != domain_of(page['url'])),
            pages[0]['name'] if pages else result.title))
        name = (name or domain_of(result.url))[:180]
        if meta.get('provider') == 'overpass':
            branch_address = ', '.join(str(meta.get('tags', {}).get(k, '')) for k in ('addr:city', 'addr:street', 'addr:housenumber') if meta.get('tags', {}).get(k))
            if branch_address:
                name = (name + ' — ' + branch_address)[:180]
        from .fit_rules import evaluate_fit
        evidence_pages = []
        if homepage is not None and homepage in pages and pages[0] is not homepage:
            pages.remove(homepage)
            pages.insert(0, homepage)
        for page in pages:
            text = page.get('organization_text', page['text'])
            if text != page['text']:
                source_id = self.store.put_source(page['url'], page['title'], text)
                page = dict(page, text=text, source_id=source_id)
            evidence_pages.append(page)
        tags = meta.get('tags', {}) if meta.get('provider') == 'overpass' else {}
        branch_specific = bool(tags and any(tags.get(key) for key in ('addr:city', 'addr:street', 'addr:housenumber')))
        if branch_specific:
            # A shared brand site is not proof that its generic activity or
            # contacts belong to this OSM location. The page must identify the
            # particular street and house before it can be used for the branch.
            street, number = (clean_text(tags.get(key, '')) for key in ('addr:street', 'addr:housenumber'))
            evidence_pages = [page for page in evidence_pages if street and number
                              and street in clean_text(page['text']) and re.search(
                                  r'(?<!\w)' + re.escape(number) + r'(?!\w)', clean_text(page['text']))]
        decision = evaluate_fit(product['name'], evidence_pages, meta, result.country)
        if not manual and getattr(self, '_active_run_id', None) is not None and getattr(self, '_active_kind', None) == 'companies':
            decision = self._finish_potential(decision)
        status, reason = decision['status'], decision['reason']
        profile = decision['profile']
        if profile.get('rule') == 'documented_application':
            source_ids.append(meta['application']['source_id'])
        if meta.get('provider') == 'overpass' and meta.get('source_url'):
            profile['location_evidence'] = ('official_branch' if branch_specific and evidence_pages else
                                            'mapped_location')
            if not evidence_pages and status == 'FIT':
                reason += ' Местоположение и деятельность указаны в OpenStreetMap.'
                if branch_specific:
                    reason += ' Актуальность филиала требует подтверждения.'
        if official_url:
            profile['website_reached'] = bool(pages)
        potential = int(decision['potential'])
        if target_company_id:
            profile['user_verified'] = True
        if preliminary:
            # A mention in an article, or a domain returned by search, is not a
            # buyer. Keep only candidates with an evidenced business hypothesis.
            if status == 'NOT_FIT' or (status == 'INSUFFICIENT_EVIDENCE' and not potential):
                emit('Кандидат пропущен: связь с товаром не подтверждена.')
                return
            status, potential = 'INSUFFICIENT_EVIDENCE', 1
            profile['preliminary'] = True
            reason = 'Предварительное основание: ' + reason + ' Нажмите «Нужна проверка».'
        country = profile['country'] or result.country
        for page in evidence_pages:
            sid = page['source_id']
            source_ids.append(sid)
            contacts.extend(('email', value, sid) for value in page['emails'])
            phones = page['phones']
            if country != result.country and 'phone_values' in page:
                phones = sorted({phone for raw in page['phone_values'] if (phone := phone_normalize(raw, country))})
            contacts.extend(('phone', value, sid) for value in phones)
        own_legal_ids, external_legal_ids = set(), set()
        if country == 'Россия':
            own_legal_ids = {value for page in evidence_pages for value in page.get('legal_ids', (page.get('legal_id'),)) if value}
            external_legal_ids = {value for page in evidence_pages for value in page.get('external_legal_ids', ())} - own_legal_ids
        legal_id = next(iter(own_legal_ids)) if len(own_legal_ids) == 1 else ''
        if is_directory(result.url) and not meta.get('source_url'):
            status, potential = 'INSUFFICIENT_EVIDENCE', 0
            reason = 'Нужна проверка: требуется сайт самой организации.'
        if not manual and getattr(self, '_company_scope', None) and profile['country'] not in meta.get('company_countries', ()):
            status, potential = 'INSUFFICIENT_EVIDENCE', 0
            reason = 'Нужна проверка: принадлежность компании к выбранному рынку не подтверждена.'
        if errors and (not pages and not profile['activities'] or status == 'INSUFFICIENT_EVIDENCE'
                       and errors[0].startswith('Страница кандидата:')):
            reason += ' ' + ' '.join(dict.fromkeys(errors))[:250]
        if not contacts:
            reason += ' При первичном обходе email и телефон не найдены.'
        if not source_ids:
            source_ids.append(self.store.put_source(result.url, name, 'Исследование не выполнено. ' + ' '.join(errors)))
        candidate_domain = domain_of(official_url or result.url) if not is_directory(official_url or result.url) else ''
        branch_name = ''
        address = ''
        region = ''
        if meta.get('provider') == 'overpass':
            tags = meta.get('tags', {})
            address = ', '.join(str(tags.get(k, '')) for k in ('addr:city', 'addr:street', 'addr:housenumber') if tags.get(k))
            region = str(tags.get('addr:city') or tags.get('addr:region') or '')
            branch_name = name
        parent_name = name
        org_key = organization_key(parent_name, candidate_domain)
        identity = company_identity_key(parent_name, domain=candidate_domain, url=official_url,
                                        address=address, branch_name=branch_name,
                                        source_url=meta.get('source_url', ''), country=profile['country'],
                                        legal_id=legal_id)
        self._check_cancelled()
        company_id = target_company_id or self._save_company(name, candidate_domain, official_url, profile['country'], legal_id, manual,
                                        meta.get('source_url', ''), failed_fetch=bool(errors and not pages),
                                        external_legal_ids=external_legal_ids, rejected_redirect=rejected_redirect,
                                        branch_name=branch_name, address=address, region=region,
                                        org_key=org_key, identity=identity)
        self._persist_fit(product_id, company_id, product, evidence_pages, meta, country, status, reason, potential,
                          profile, source_ids, contacts, manual, errors, rejected_urls, name, emit,
                          defer_review=preliminary)
        if preliminary or target_company_id:
            return
        # Confirmed local branches keep separate cards, contacts and fit history.
        for branch_page in ([] if branch_specific else pages):
            for branch in branch_page.get('branches') or []:
                branch_address = branch.get('address') or ''
                branch_region = branch.get('region') or ''
                label = branch.get('branch_name') or branch.get('name') or branch_address
                if not (branch_address or branch_region or label):
                    continue
                display = (f'{parent_name} — {label}')[:180]
                branch_identity_key = company_identity_key(
                    parent_name, domain=candidate_domain, url=official_url, address=branch_address,
                    branch_name=label, parent=parent_name, country=profile['country'], legal_id='')
                branch_id = self._save_company(
                    display, candidate_domain, official_url, profile['country'], '', manual,
                    '', branch_name=label, address=branch_address, region=branch_region,
                    org_key=org_key, identity=branch_identity_key)
                branch_contacts = [('email', value, None) for value in branch.get('emails', [])]
                branch_contacts.extend(('phone', value, None) for value in branch.get('phones', []))
                branch_text = '\n'.join(filter(None, (
                    branch.get('description') or '',
                    'Адрес филиала: ' + branch_address if branch_address else '',
                    'Регион филиала: ' + branch_region if branch_region else '',
                    'Контакты: ' + ', '.join(branch.get('emails', []) + branch.get('phones', []))
                    if branch.get('emails') or branch.get('phones') else '',
                )))
                branch_source_url = branch_page.get('url') or official_url
                branch_source_id = self.store.put_source(branch_source_url, display, branch_text)
                for index, (kind, value, _) in enumerate(branch_contacts):
                    branch_contacts[index] = (kind, value, branch_source_id)
                branch_pages = [{'text': branch_text, 'source_id': branch_source_id,
                                 'url': branch_source_url, 'emails': branch.get('emails', []),
                                 'phones': branch.get('phones', [])}]
                from .fit_rules import evaluate_fit
                # Parent-level OSM tags or website activity do not prove what
                # this branch does. Each branch must carry its own evidence.
                branch_decision = evaluate_fit(product['name'], branch_pages, {}, country)
                if not manual and getattr(self, '_active_run_id', None) is not None and getattr(self, '_active_kind', None) == 'companies':
                    branch_decision = self._finish_potential(branch_decision)
                self._persist_fit(product_id, branch_id, product, branch_pages, {}, country,
                                  branch_decision['status'], branch_decision['reason'],
                                  int(branch_decision['potential']), branch_decision['profile'],
                                  [branch_source_id], branch_contacts, manual, [], set(), display, emit)

    def _persist_fit(self, product_id, company_id, product, pages, meta, country, status, reason, potential,
                     profile, source_ids, contacts, manual, errors, rejected_urls, name, emit, *, defer_review=False):
        fit_key = hashlib.sha256(json.dumps({'product': normalize_product(product['name']),
            'profile': profile, 'sources': sorted(set(source_ids))}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        run_id = getattr(self, '_active_run_id', None)
        with self.store.db as db:
            db.execute('BEGIN IMMEDIATE')
            if run_id:
                db.execute('INSERT OR IGNORE INTO job_companies(run_id,company_id) VALUES(?,?)', (run_id, company_id))
            existing = db.execute('SELECT * FROM company_fit WHERE product_id=? AND company_id=?',
                                  (product_id, company_id)).fetchone()
            manual_decision = bool(existing and existing['fit_key'].startswith('manual:'))
            # Reuse a decision only while its evidence is still current.
            stable_ai = (status != 'NOT_FIT' and existing and existing['fit_key'] != fit_key
                         and self._same_ai_evidence(product['name'], existing, pages, meta, country))
            if manual_decision or stable_ai:
                status, reason, potential = existing['status'], existing['reason'], existing['potential']
                if stable_ai and not manual_decision:
                    profile = json.loads(existing['activity_profile'] or '{}')
                else:
                    fit_key = existing['fit_key']
                source_ids = list(source_ids) + json.loads(existing['source_ids'])
            elif status != 'NOT_FIT' and existing and (existing['fit_key'] == fit_key or
                    (errors and not rejected_urls and not pages and not profile['activities'] and
                     (existing['status'] == 'FIT' or (existing['status'] == 'INSUFFICIENT_EVIDENCE' and existing['potential'])))):
                status, reason, potential = existing['status'], existing['reason'], existing['potential']
                profile = json.loads(existing['activity_profile'] or '{}')
                fit_key = existing['fit_key']
                source_ids = json.loads(existing['source_ids']) if errors and not pages else list(source_ids) + json.loads(existing['source_ids'])
            ai_checked = (existing['ai_checked_key'] if existing and
                          (stable_ai or (existing['fit_key'] == fit_key and existing['status'] == status)) else '')
            if existing and existing['status'] == 'FIT' and existing['ai_checked_key'] and status != 'FIT':
                db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                           ('fit_evidence_changed', json.dumps({'product_id': product_id, 'company_id': company_id,
                               'previous_reason': existing['reason'], 'previous_source_ids': json.loads(existing['source_ids']),
                               'new_status': status}, ensure_ascii=False), now()))
            db.execute('''INSERT INTO company_fit(product_id,company_id,status,reason,source_ids,manual,a,b,c,
                checked_at,potential,activity_profile,fit_key,ai_checked_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(product_id,company_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,
                source_ids=excluded.source_ids,manual=MAX(company_fit.manual,excluded.manual),a=excluded.a,b=excluded.b,
                c=excluded.c,checked_at=excluded.checked_at,potential=excluded.potential,
                activity_profile=excluded.activity_profile,fit_key=excluded.fit_key,ai_checked_key=excluded.ai_checked_key''',
                (product_id, company_id, status, reason[:2500], json.dumps(sorted(set(source_ids))), int(manual),
                 existing['a'] if manual_decision else (1 if status == 'FIT' else None), None, 1 if contacts else None,
                 now(), potential, json.dumps(profile, ensure_ascii=False), fit_key, ai_checked))
            self._update_company_contacts(db, company_id, pages, contacts, errors, rejected_urls)
            # Buyer suitability is independent from contact availability.
            # A company without an email/phone must still receive the same
            # semantic review and may appear in the buyers table when supported.
            eligible = (not defer_review and not manual_decision and not ai_checked and status == 'INSUFFICIENT_EVIDENCE'
                        and potential and profile.get('activities'))
            if eligible and run_id:
                self._enqueue(run_id, {'phase': 'fit_review', 'company_id': company_id}, connection=db)
        if run_id:
            log_market('buyer_candidate', run_id, product_id=product_id, company_id=company_id,
                       country=profile.get('country'), status=status, rule=profile.get('rule'),
                       source_ids=sorted(set(source_ids)), activity_codes=[item.get('code') for item in profile['activities']],
                       website_verified=profile.get('website_reached'), contacts_found=len(contacts))
        if eligible and run_id:
            emit(f'{name}: кандидат сохранён для проверки применимости.')
            return
        if eligible and (ai := self._semantic_service('ai.auto_assess')):
            self._check_cancelled()
            try:
                emit('GigaChat оценивает применимость товара · расход токенов учитывается.')
                with self._research_ai_transport(ai):
                    ai.assess_fit(product_id, company_id)
                revised = self.store.one('SELECT status,reason FROM company_fit WHERE product_id=? AND company_id=?', (product_id, company_id))
                status, reason = revised['status'], revised['reason']
            except (ValueError, RuntimeError):
                emit(f'{name}: нужна проверка, кандидат сохранён.')
        emit(f'{name}: ' + ('подходит, контакты сохранены' if status == 'FIT' and contacts else reason[:180]))

    def _update_company_contacts(self, db, company_id, pages, contacts, errors, rejected_urls):
        for kind, value, sid in contacts:
            scope = 'hq' if kind == 'email' and email_purpose(value)[1] == 'Общий' else ''
            db.execute("""INSERT INTO company_contacts(company_id,kind,value,source_id,checked_at,scope) VALUES(?,?,?,?,?,?)
                ON CONFLICT(company_id,kind,value) DO UPDATE SET
                source_id=CASE WHEN company_contacts.source_id IS NULL THEN NULL ELSE excluded.source_id END,
                checked_at=excluded.checked_at,scope=CASE WHEN excluded.scope<>'' THEN excluded.scope ELSE company_contacts.scope END""",
                (company_id, kind, value, sid, now(), scope))
        rejected_emails = {(page['url'], normalize_email(email)) for page in pages
                           for field in ('developer_emails', 'excluded_emails') for email in page.get(field, ())}
        # An empty static page can be a JavaScript shell. A replacement email
        # on the same page or explicit third-party attribution is stronger.
        refreshed_urls = {page['url'] for page in pages if page.get('emails')} if not errors else set()
        if not (rejected_urls or rejected_emails or refreshed_urls):
            return
        current_contacts = {(kind, normalize_email(value) if kind == 'email' else value.casefold())
                            for kind, value, _ in contacts}
        for old in db.execute("""SELECT c.*,s.url AS source_url FROM company_contacts c
                JOIN sources s ON s.id=c.source_id WHERE c.company_id=?""", (company_id,)).fetchall():
            url, kind, value = old['source_url'], old['kind'], old['value']
            value = normalize_email(value) if kind == 'email' else value.casefold()
            lost_email = kind == 'email' and (url in refreshed_urls or (url, value) in rejected_emails)
            if (lost_email or url in rejected_urls) and (kind, value) not in current_contacts:
                db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                           ('contact_retired', json.dumps(dict(old), ensure_ascii=False), now()))
                db.execute('DELETE FROM company_contacts WHERE id=?', (old['id'],))

    def _save_company(self, name, domain, url, country, legal_id, manual, source_url='', failed_fetch=False,
                      external_legal_ids=(), rejected_redirect=None, branch_name='', address='', region='',
                      org_key='', identity=''):
        def unambiguous(rows):
            # With no country in the new evidence, reuse only a unique identity;
            # identical names/domains can legitimately exist in several states.
            unique = {row['id']: row for row in rows}
            return next(iter(unique.values())) if len(unique) == 1 else None

        same = None
        identity_key = identity or company_identity_key(
            name, domain=domain, url=url, address=address, branch_name=branch_name,
            source_url=source_url, country=country, legal_id=legal_id)
        organization_value = org_key or organization_key(name, domain)

        def compatible(row):
            if legal_id and row['legal_id'] and legal_id != row['legal_id'] and row['legal_id'] not in external_legal_ids:
                return False
            if address and row['address'] and clean_text(row['address']) != clean_text(address):
                return False
            if region and row['region'] and clean_text(row['region']) != clean_text(region):
                return False
            if (branch_name or row['branch_name']) and clean_text(row['branch_name']) != clean_text(branch_name):
                return False
            return True

        # Stable identity first. Raw INN is not a cross-site merge key.
        if identity_key:
            same = unambiguous(row for row in self.store.query(
                'SELECT * FROM companies WHERE identity_key=? AND (country=? OR length(country)=0 OR ?=\'\')',
                (identity_key, country, country)) if compatible(row))
        if source_url and not same:
            # A structured provider's stable entity/branch ID is stronger than its brand name.
            same = unambiguous(row for row in self.store.query(
                'SELECT DISTINCT c.* FROM companies c JOIN company_fit f ON f.company_id=c.id '
                'JOIN json_each(f.source_ids) j JOIN sources s ON s.id=j.value '
                'WHERE s.url=? AND (c.country=? OR length(c.country)=0 OR ?=\'\')',
                (source_url, country, country)) if compatible(row))
        if (not same and legal_id and not source_url.startswith('https://www.openstreetmap.org/')):
            # Reuse a card only when this INN already belongs to that card's own
            # confirmed sources, or the official domain is unchanged.
            candidates = self.store.query(
                'SELECT * FROM companies WHERE legal_id=? AND (country=? OR length(country)=0 OR ?=\'\')',
                (legal_id, country, country))
            same = unambiguous(row for row in candidates
                               if compatible(row) and (row['domain'] == domain
                                                       or self._confirmed_company_legal_id(row, legal_id)))
        if not same and url and (failed_fetch or not source_url) and not source_url.startswith('https://www.openstreetmap.org/'):
            # A site's title can change on a successful crawl. Prefer the same
            # legal entity on that URL, then a unique compatible card.
            url_rows = [row for row in self.store.query(
                'SELECT * FROM companies WHERE url=? AND (country=? OR length(country)=0 OR ?=\'\')'
                ' AND (branch_name=? OR (branch_name=\'\' AND ?=\'\'))',
                (url, country, country, branch_name, branch_name)) if compatible(row)]
            if legal_id:
                same = unambiguous(row for row in url_rows if row['legal_id'] == legal_id)
            if not same:
                same = unambiguous(row for row in url_rows
                                   if company_identity(row['name']) == company_identity(name))
            if not same:
                candidate = unambiguous(url_rows)
                if candidate:
                    structured_identity = self.store.one(
                        "SELECT 1 FROM company_fit f "
                        "JOIN json_each(CASE WHEN json_valid(f.source_ids) THEN f.source_ids ELSE '[]' END) j "
                        "JOIN sources s ON s.id=j.value "
                        "WHERE f.company_id=? AND (s.url LIKE 'https://www.openstreetmap.org/%' "
                        "OR s.url LIKE 'https://www.wikidata.org/wiki/Q%') LIMIT 1", (candidate['id'],))
                    if not structured_identity:
                        same = candidate
        if not same and rejected_redirect and domain and not source_url:
            # Find a past card whose website was this URL or whose old evidence
            # was the exact directory page reached through this very domain.
            requested, rejected = rejected_redirect
            same = unambiguous(self.store.query(
                "SELECT c.* FROM companies c WHERE c.domain=? AND (c.country=? OR c.country='' OR ?='') "
                "AND (c.url=? OR (c.url='' AND EXISTS (SELECT 1 FROM company_fit f "
                "JOIN json_each(CASE WHEN json_valid(f.source_ids) THEN f.source_ids ELSE '[]' END) j "
                "JOIN sources s ON s.id=j.value WHERE f.company_id=c.id AND s.url=?)))",
                (domain, country, country, requested, rejected)))
        if not same and domain and not source_url.startswith('https://www.openstreetmap.org/'):
            candidates = []
            for row in self.store.query('SELECT * FROM companies WHERE domain=? AND (country=? OR length(country)=0 OR ?=\'\')', (domain, country, country)):
                if not compatible(row):
                    continue
                # Same domain alone cannot merge different legal entities or branches.
                if company_identity(row['name']) == company_identity(name):
                    candidates.append(row)
            same = unambiguous(candidates)
        if same:
            replace_legal_id = same['legal_id'] in external_legal_ids
            with self.store.db as db:
                db.execute('UPDATE companies SET name=CASE WHEN manual=1 OR ?=\'\' OR ?=\'\' THEN name ELSE ? END,'
                           'country=CASE WHEN length(country)=0 THEN ? ELSE country END,manual=MAX(manual,?),'
                           'legal_id=CASE WHEN legal_id=\'\' OR ? THEN ? ELSE legal_id END,'
                           'url=CASE WHEN url=\'\' THEN ? ELSE url END,domain=CASE WHEN domain=\'\' THEN ? ELSE domain END,'
                           'branch_name=CASE WHEN branch_name=\'\' THEN ? ELSE branch_name END,'
                           'address=CASE WHEN address=\'\' THEN ? ELSE address END,'
                           'region=CASE WHEN region=\'\' THEN ? ELSE region END,'
                           'organization_key=CASE WHEN organization_key=\'\' THEN ? ELSE organization_key END,'
                           'identity_key=CASE WHEN identity_key=\'\' THEN ? ELSE identity_key END WHERE id=?',
                           (url, name, name, country, int(manual), replace_legal_id, legal_id, url, domain,
                            branch_name, address, region, organization_value, identity_key, same['id']))
                if replace_legal_id:
                    db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                               ('company_legal_id_retired', json.dumps({'company_id': same['id'],
                                   'previous_legal_id': same['legal_id']}), now()))
            return same['id']
        try:
            return self.store.execute(
                'INSERT INTO companies(name,domain,url,country,legal_id,manual,created_at,branch_name,address,region,organization_key,identity_key) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (name, domain, url, country, legal_id, int(manual), now(), branch_name, address, region,
                 organization_value, identity_key))
        except sqlite3.IntegrityError:
            existing = self.store.one('SELECT * FROM companies WHERE identity_key=?', (identity_key,))
            if existing and compatible(existing):
                return existing['id']
            # Same site/name without a separating legal id: keep a distinct card.
            fallback = identity_key + '|#' + hashlib.sha256(
                f'{name}|{domain}|{url}|{country}|{legal_id}|{branch_name}|{address}'.encode()).hexdigest()[:12]
            return self.store.execute(
                'INSERT INTO companies(name,domain,url,country,legal_id,manual,created_at,branch_name,address,region,organization_key,identity_key) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (name, domain, url, country, legal_id, int(manual), now(), branch_name, address, region,
                 organization_value, fallback))

    def _confirmed_company_legal_id(self, company, legal_id):
        sources = self.store.query(
            "SELECT DISTINCT s.url,s.text FROM company_fit f "
            "JOIN json_each(CASE WHEN json_valid(f.source_ids) THEN f.source_ids ELSE '[]' END) j "
            "JOIN sources s ON s.id=j.value WHERE f.company_id=?", (company['id'],))
        confirmed = False
        for source in sources:
            if domain_of(source['url']) != company['domain']:
                continue
            own, other = legal_id_roles(source['text'])
            if legal_id in other:
                return False
            if own == {legal_id}:
                confirmed = True
        return confirmed

