"""Technical availability, authorization, billing and commercial policy are separate."""
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import patch

from sales_manager.research.access import PROOF_TTL, free_access_allowed, provider_access, verify_free_access
from sales_manager.research.registry import ADAPTERS
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store


def tavily_proof(allowed=True):
    checked_at = time.time()
    return {
        'provider': 'tavily', 'allowed': allowed, 'key_valid': True, 'remaining': 10,
        'key_hash': hashlib.sha256(b'key').hexdigest(),
        'checked_at': checked_at, 'expires_at': checked_at + PROOF_TTL,
        'proof_version': 'free-access-v2', 'billing_mode': 'free_no_overage',
        'billing_scope': 'tavily/search', 'search_cost': 1,
    }


def test_tavily_proof_expires_at_exact_deadline():
    stamp = 1_800_000_000.0
    with patch('sales_manager.research.access.time.time', return_value=stamp):
        proof = tavily_proof()
    with patch('sales_manager.research.access.time.time', return_value=stamp + PROOF_TTL - .001):
        assert free_access_allowed('tavily', 'key', proof)
        assert not free_access_allowed('tavily', 'key', {**proof, 'expires_at': stamp + PROOF_TTL + .001})
    with patch('sales_manager.research.access.time.time', return_value=stamp + PROOF_TTL):
        assert not free_access_allowed('tavily', 'key', proof)


def state(**changes):
    values = dict(provider='tavily', key='key', keyed=True, enabled=True,
                  anonymous_supported=False, anonymous_allowed=False, commercial_reason='')
    values.update(changes)
    return provider_access(values.pop('provider'), values.pop('key'), values.pop('proof', None), **values)


def test_public_source_is_available_without_credentials_or_billing():
    item = state(provider='rss', key='', keyed=False)
    assert item['allowed'] is True and item['mode'] == 'public'
    assert item['credential'] == 'not_required'
    assert item['billing'] == 'not_applicable'
    assert item['commercial'] == 'allowed'


def test_missing_key_and_anonymous_free_mode_are_different_states():
    missing = state(provider='exa', key='')
    assert missing['allowed'] is False and missing['credential'] == 'missing'
    assert missing['billing'] == 'unverified'
    anonymous = state(provider='exa', key='', anonymous_supported=True, anonymous_allowed=True)
    assert anonymous['allowed'] is True and anonymous['mode'] == 'anonymous'
    assert anonymous['credential'] == 'not_required'


def test_verified_free_key_activates_only_the_keyed_mode():
    item = state(proof=tavily_proof())
    assert item['allowed'] is True and item['mode'] == 'keyed'
    assert item['billing'] == 'verified_free' and item['commercial'] == 'verified'


def test_a_key_alone_does_not_prove_free_or_commercial_use():
    item = state(provider='serper')
    assert item['allowed'] is False
    assert item['credential'] == 'present'
    assert item['authorization'] == 'unknown'
    assert item['billing'] == 'unverified'
    assert item['commercial'] == 'unconfirmed'
    assert 'не подтвержд' in item['reason']


def test_restricted_commercial_policy_is_reported_separately_from_billing():
    item = state(provider='firecrawl', commercial_reason='Firecrawl требует разрешения.')
    assert item['allowed'] is False
    assert item['commercial'] == 'restricted'
    assert item['reason'] == 'Firecrawl требует разрешения.'


def test_anonymous_mode_is_explicit_not_a_side_effect_of_a_keyed_restriction():
    denied = state(provider='firecrawl', commercial_reason='Только по разрешению.',
                   anonymous_supported=True, anonymous_allowed=False)
    allowed = state(provider='exa', commercial_reason='Платный режим не подтверждён.',
                    anonymous_supported=True, anonymous_allowed=True)
    assert denied['allowed'] is False and denied['mode'] == 'none'
    assert allowed['allowed'] is True and allowed['mode'] == 'anonymous'


def test_service_reports_each_source_state_without_using_a_key(tmp_path):
    store = Store(tmp_path / 'access-states.sqlite3')
    secrets = SimpleNamespace(get=lambda name, default='': 'key' if name.endswith('_key') else default,
                              warnings=[])
    try:
        for name in ADAPTERS:
            store.set_setting(f'search.{name}_enabled', name in ('tavily', 'exa', 'serper', 'firecrawl'))
        service = ResearchService(store, secrets)
        report = service.source_access_report()
        assert report['tavily']['allowed'] is False
        assert report['tavily']['billing'] == 'unverified'
        assert report['exa']['mode'] == 'anonymous' and report['exa']['allowed'] is True
        assert report['serper']['commercial'] == 'unconfirmed'
        assert report['firecrawl']['commercial'] == 'restricted'
        assert report['exa']['reason'] == 'Ключ не используется: доступен открытый режим без API-ключа.'
    finally:
        store.close()


def test_report_preserves_denial_for_current_key_and_reports_public_cooldown(tmp_path):
    store = Store(tmp_path / 'access-denial.sqlite3')
    try:
        secrets = SimpleNamespace(get=lambda name, default='': 'key' if name == 'tavily_key' else default)
        service = ResearchService(store, secrets)
        proof = {**tavily_proof(False), 'reason': 'Автоматическая оплата включена.'}
        store.set_setting('search.tavily_free_access', proof)
        retry = time.time() + 60
        store.set_setting('search.gdelt_status', {'status': 'Лимит', 'retry_until': retry})

        report = service.source_access_report()
        assert report['tavily']['authorization'] == 'valid'
        assert report['tavily']['reason'] == proof['reason']
        assert not report['tavily']['allowed']
        assert report['gdelt']['mode'] == 'public'
        assert report['gdelt']['technical_status'] == 'Лимит'
        assert report['gdelt']['retry_until'] == retry
        assert service.source_access_report(keys={'tavily': 'changed'})['tavily']['authorization'] == 'unknown'
    finally:
        store.close()
