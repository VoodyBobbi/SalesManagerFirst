"""The shared company list used by research results and the UI."""
import json
import re
from collections import defaultdict

from sales_manager.research.normalization import clean_text, company_identity

from .contacts import is_service_mailbox, ranked_contact_emails
from .diagnostics import log_market


def _source_ids(row):
    try:
        ids = json.loads(row['source_ids'] or '[]')
    except (ValueError, TypeError):
        return set()
    return {sid for sid in ids if type(sid) is int} if isinstance(ids, list) else set()


def _duplicate_map_cards(rows):
    groups = defaultdict(list)
    for row in rows:
        address, region = clean_text(row['address']), clean_text(row['region'])
        if (address and not region) or (not row['mapped_location'] and row['branch_name'] and not address):
            continue
        brand = company_identity(re.split(r'\s+[—–-]\s+', row['name'], maxsplit=1)[0])
        if brand and row['country']:
            groups[(row['country'], brand, address, region if address else '', row['fit_status'])].append(row)

    duplicates = {}
    for group in groups.values():
        domains = {row['domain'] for row in group if row['domain']}
        legal_ids = {row['legal_id'] for row in group if row['legal_id']}
        if len(domains) != 1 or len(legal_ids) > 1 or not any(row['mapped_location'] for row in group):
            continue
        # Keep distinct locations, verified entities and all user work. A map
        # entry with only the brand and site need not have its own result card.
        def has_user_work(row):
            return bool(row['manual'] or row['fit_manual'] or row['offer_id'] or row['has_history'])

        primary = min(group, key=lambda row: (not has_user_work(row), row['mapped_location'],
                                               not row['url'], not (row['email'] or row['phone']), row['id']))
        main_sources = _source_ids(primary)
        for row in group:
            same_site_evidence = (not row['address'] and row['url'] and row['url'].rstrip('/') == primary['url'].rstrip('/')
                                  and bool(main_sources & _source_ids(row)))
            separate_contact = any(row[key] and row[key] != primary[key] for key in ('email', 'phone'))
            if (row is not primary and row['mapped_location'] and not has_user_work(row)
                    and (same_site_evidence or not separate_contact)):
                duplicates[row['id']] = primary['id']
    return duplicates


def visible_companies(store, product_id, include_rejected=False, include_history=False, *, ready_only=False,
                      countries=None, run_id=None):
    scope = json.dumps(list(countries), ensure_ascii=False) if countries is not None else None
    rows = store.query('''SELECT c.*,f.status AS fit_status,f.reason,f.source_ids,f.manual AS fit_manual,f.potential,
      (SELECT value FROM company_contacts cc WHERE cc.company_id=c.id AND kind='phone' ORDER BY id LIMIT 1) AS phone,
      (SELECT id FROM offers o WHERE o.product_id=f.product_id AND o.company_id=c.id) AS offer_id,
      EXISTS(SELECT 1 FROM offers o JOIN outbound_attempts a ON a.offer_id=o.id WHERE o.product_id=f.product_id AND o.company_id=c.id AND a.status='sent') AS sent,
      EXISTS(SELECT 1 FROM offers o JOIN outbound_attempts a ON a.offer_id=o.id WHERE o.product_id=f.product_id AND o.company_id=c.id AND a.status IN ('sending','uncertain')) AS uncertain,
      EXISTS(SELECT 1 FROM mail_messages m WHERE m.product_id=f.product_id AND m.company_id=c.id AND m.is_reply=1) AS replied,
      EXISTS(SELECT 1 FROM mail_messages m WHERE m.product_id=f.product_id AND m.company_id=c.id) AS has_history,
      CASE WHEN json_valid(f.activity_profile) AND json_extract(f.activity_profile,'$.location_evidence')='mapped_location'
           THEN 1 ELSE 0 END AS mapped_location
      FROM companies c JOIN company_fit f ON f.company_id=c.id WHERE f.product_id=? AND
      (f.manual=1 OR (? AND has_history) OR (? AND f.status='NOT_FIT') OR f.status='FIT'
       OR (f.status='INSUFFICIENT_EVIDENCE' AND f.potential=1)
       OR (json_valid(f.activity_profile) AND json_extract(f.activity_profile,'$.user_verified')=1))
      AND ((? IS NULL AND ? IS NULL) OR EXISTS(
        SELECT 1 FROM job_companies jc JOIN job_runs r ON r.id=jc.run_id
        WHERE jc.company_id=c.id AND r.product_id=f.product_id
        AND (? IS NULL OR r.countries=?) AND (? IS NULL OR r.id=?)))
      ORDER BY CASE WHEN f.status='FIT' THEN 0 ELSE 1 END,
        CASE WHEN json_valid(f.activity_profile) THEN
          CASE json_extract(f.activity_profile,'$.rule')
          WHEN 'documented_purchase' THEN 0 WHEN 'documented_use' THEN 1
          WHEN 'documented_assortment' THEN 1
          ELSE CASE WHEN json_extract(f.activity_profile,'$.completed_search')=1 THEN 3 ELSE 2 END END
        ELSE 2 END,
        mapped_location,c.name''',
                       (product_id, int(include_history), int(include_rejected),
                        scope, run_id, scope, scope, run_id, run_id))
    if ready_only:
        candidates = [(row, _source_ids(row)) for row in rows if row['fit_status'] == 'FIT' and row['reason']]
        source_ids = {source_id for _, ids in candidates for source_id in ids}
        if source_ids:
            confirmed = {item['id'] for item in store.query(
                "SELECT id FROM sources WHERE id IN (SELECT value FROM json_each(?)) AND url<>'' AND text<>''",
                (json.dumps(list(source_ids)),))}
            rows = [row for row, ids in candidates if ids & confirmed]
        else:
            rows = []
    emails = defaultdict(list)
    if rows:
        company_ids = json.dumps([row['id'] for row in rows])
        for contact in store.query(
                "SELECT company_id,value FROM company_contacts "
                "WHERE company_id IN (SELECT value FROM json_each(?)) AND kind='email'", (company_ids,)):
            emails[contact['company_id']].append(contact['value'])
    for row in rows:
        contacts = ranked_contact_emails(emails[row['id']])
        row['sendable_email'] = next((item['email'] for item in contacts if not is_service_mailbox(item['email'])), '')
        row['email'] = row['sendable_email'] or (contacts[0]['email'] if contacts else '')
    if duplicates := _duplicate_map_cards(rows):
        if run_id is not None:
            log_market('buyer_duplicate', run_id, product_id=product_id, company_ids=duplicates)
        rows = [row for row in rows if row['id'] not in duplicates]
    if not include_history:
        for row in rows:
            row['has_history'] = 0
    return rows
