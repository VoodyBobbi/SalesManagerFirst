"""Prove free API access from provider-reported billing data, never a checkbox.

Only non-search account endpoints are used for verification. A credit balance
does not establish that the credits are free or that automatic billing is off.
The verification result is short-lived and tied to the exact API credential.
"""
import hashlib
import time

from .quota import _number


PROOF_VERSION = 'free-access-v2'
PROOF_TTL = 600
TAVILY_USAGE_URL = 'https://api.tavily.com/usage'
TAVILY_SEARCH_COST = 1
DOCUMENTATION = {
    'tavily': (
        'https://docs.tavily.com/documentation/api-reference/endpoint/usage',
        'https://docs.tavily.com/documentation/api-credits',
        'https://help.tavily.com/articles/8298987937-billing-credits-usage-limits',
    ),
    'firecrawl': (
        'https://docs.firecrawl.dev/api-reference/endpoint/credit-usage',
        'https://docs.firecrawl.dev/billing',
        'https://www.firecrawl.dev/pricing',
        'https://www.firecrawl.dev/terms-of-service',
    ),
    'exa': (
        'https://exa.ai/docs/reference/team-management/get-team-credits',
        'https://exa.ai/docs/admin/billing',
        'https://exa.ai/auth.md',
    ),
    'serper': ('https://serper.dev/', 'https://serper.dev/terms'),
    'jina': ('https://jina.ai/reader/', 'https://jina.ai/api-dashboard/pricing/', 'https://jina.ai/legal'),
}


def credential_hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def free_access_allowed(name, key, record):
    """A stale proof, replacement key or exhausted allowance never allows search."""
    if not isinstance(record, dict) or not key:
        return False
    remaining = _number(record.get('remaining'))
    expiry = _number(record.get('expires_at'))
    checked = _number(record.get('checked_at'))
    cost = _number(record.get('search_cost'))
    stamp = time.time()
    return bool(record.get('allowed') is True and record.get('provider') == name
                and record.get('proof_version') == PROOF_VERSION
                and record.get('billing_mode') == 'free_no_overage'
                and record.get('billing_scope') == f'{name}/search'
                and record.get('key_hash') == credential_hash(key)
                and checked is not None and 0 <= stamp - checked <= PROOF_TTL
                and expiry is not None and stamp < expiry <= checked + PROOF_TTL
                and cost is not None and 0 < cost <= (remaining if remaining is not None else 0))


def free_access_valid(record, key):
    """Convenient predicate for a saved proof before provider construction."""
    return free_access_allowed(record.get('provider') if isinstance(record, dict) else None,
                               key, record)


def verify_free_access(name, key, request):
    """Return only confirmed free allowance, without making a search request.

    ``request`` has the same JSON interface as ResearchService._json. Transport,
    authentication and quota errors intentionally propagate as ProviderError;
    the caller can display the correct error and invalidate any previous proof.
    Raw API responses and API keys are never returned for storage or diagnostics.
    """
    stamp = time.time()
    result = dict(provider=name, allowed=False, remaining=None, key_valid=None,
                  key_hash=credential_hash(key), checked_at=stamp,
                  expires_at=stamp + PROOF_TTL, proof_version=PROOF_VERSION,
                  evidence=list(DOCUMENTATION.get(name, ())), reason='')
    if not key:
        result['reason'] = 'Введите API-ключ.'
        return result
    if name == 'tavily':
        response = request('GET', TAVILY_USAGE_URL,
                           headers={'Authorization': 'Bearer ' + key})
        account = response.get('account') if isinstance(response, dict) else None
        api_key = response.get('key') if isinstance(response, dict) else None
        if not isinstance(account, dict) or not isinstance(api_key, dict):
            result['reason'] = 'Tavily не вернул сведения о тарифе и лимитах. Поиск не включён.'
            return result
        result['key_valid'] = True
        plan = account.get('current_plan')
        if not isinstance(plan, str) or plan.strip().casefold() != 'researcher':
            result['reason'] = 'Tavily: бесплатный тариф Researcher не подтверждён. Проверьте тариф в кабинете.'
            result['action'] = 'Проверьте бесплатный тариф Researcher'
            return result
        paygo_limit = _number(account.get('paygo_limit'))
        paygo_usage = _number(account.get('paygo_usage'))
        if paygo_limit != 0 or paygo_usage != 0:
            result['reason'] = 'Tavily: платный Pay-as-you-go не подтверждён как отключённый. Отключите его в кабинете и повторите проверку.'
            result['action'] = 'Проверьте, что Pay-as-you-go отключён'
            return result
        plan_limit = _number(account.get('plan_limit'))
        plan_usage = _number(account.get('plan_usage'))
        key_usage = _number(api_key.get('usage'))
        key_limit = _number(api_key.get('limit'))
        # A null key.limit is explicitly documented as an unlimited key. The
        # account free allowance still caps access because PAYG is disabled.
        unlimited_key = 'limit' in api_key and api_key['limit'] is None
        if (None in (plan_limit, plan_usage, key_usage)
                or (key_limit is None and not unlimited_key)):
            result['reason'] = 'Tavily: остаток бесплатных запросов неизвестен. Поиск не включён.'
            return result
        available = plan_limit - plan_usage
        if not unlimited_key:
            available = min(available, key_limit - key_usage)
        result['remaining'] = result['reported_remaining'] = max(0, available)
        result['reported_key_usage'] = key_usage
        result['reported_plan_usage'] = plan_usage
        result['key_limit'] = key_limit
        result['plan_limit'] = plan_limit
        result['billing_mode'] = 'free_no_overage'
        result['billing_scope'] = 'tavily/search'
        result['search_cost'] = TAVILY_SEARCH_COST
        result['allowed'] = result['remaining'] >= TAVILY_SEARCH_COST
        result['reason'] = ('Tavily: подтверждён бесплатный Researcher, Pay-as-you-go отключён.'
                            if result['allowed'] else 'Tavily: бесплатная квота исчерпана. Используются остальные источники.')
        return result
    if name == 'firecrawl':
        response = request('GET', 'https://api.firecrawl.dev/v2/team/credit-usage',
                           headers={'Authorization': 'Bearer ' + key})
        data = response.get('data') if isinstance(response, dict) else None
        if isinstance(response, dict) and response.get('success') is True and isinstance(data, dict):
            result['key_valid'] = True
            # Kept for diagnostics only. It must not be confused with a verified
            # free allowance: paid plans and PAYG use the same balance field.
            result['reported_balance'] = _number(data.get('remainingCredits'))
        result['reason'] = ('API Firecrawl сообщает баланс команды. Бесплатный тариф и отключение '
                            'Pay-as-you-go по этому ответу подтвердить нельзя.')
        return result
    reasons = {
        'exa': ('Бесплатный доступ Exa с ключом не подтверждён. API остатка требует служебный ключ. '
                'В ответе нет тарифа и статуса автопополнения.'),
        'serper': ('Бесплатный доступ Serper не подтверждён. В документации нет проверки остатка '
                   'бесплатных запросов отдельно от купленных кредитов.'),
        'jina': ('В тарифах Jina бесплатные токены указаны для некоммерческого использования. '
                 'Документированный API не сообщает остаток бесплатных токенов и статус автопополнения.'),
    }
    result['reason'] = reasons.get(name, 'Для этого источника нет проверки бесплатного доступа.')
    return result


def reconcile_tavily_allowance(record, previous):
    """Rebase each counter while carrying debits it has yet to confirm."""
    if record.get('key_hash') != previous.get('key_hash') or 'key_usage_floor' not in previous:
        return record
    key_usage = record.get('reported_key_usage')
    plan_usage = record.get('reported_plan_usage')
    if key_usage is None or plan_usage is None:
        return {**record, **{field: previous[field] for field in
                            ('key_usage_floor', 'plan_usage_floor', 'reported_key_usage', 'reported_plan_usage')
                            if field in previous}}
    old_key = previous.get('reported_key_usage', 0)
    old_plan = previous.get('reported_plan_usage', 0)
    pending_key = max(0, previous['key_usage_floor'] - old_key)
    pending_plan = max(0, previous.get('plan_usage_floor', old_plan + pending_key) - old_plan)
    key_added = max(0, key_usage - old_key)
    plan_added = max(0, plan_usage - old_plan)
    # Account usage can increase from another key. It reconciles our debits
    # only when our key also shows the increase. A decrease is not a debit.
    return tavily_balance({**record, 'key_usage_floor': key_usage + max(0, pending_key - key_added),
                           'plan_usage_floor': plan_usage + max(0, pending_plan - min(key_added, plan_added))})


def tavily_balance(record):
    """Apply local floors to the latest reported plan and key limits."""
    if record.get('billing_mode') != 'free_no_overage' or record.get('server_blocked'):
        return record
    key_usage = record.get('key_usage_floor', record['reported_key_usage'])
    plan_usage = record.get('plan_usage_floor', record['reported_plan_usage'])
    available = record['plan_limit'] - plan_usage
    if record['key_limit'] is not None:
        available = min(available, record['key_limit'] - key_usage)
    allowed = available >= TAVILY_SEARCH_COST
    reason = ('Tavily: подтверждён бесплатный тариф Researcher.' if allowed else
              'Tavily: кредиты исчерпаны.' if not record['reported_remaining'] else
              'Tavily: ожидается подтверждение остатка кредитов.')
    return {**record, 'remaining': max(0, available), 'allowed': allowed, 'reason': reason}
