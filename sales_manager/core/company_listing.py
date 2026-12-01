"""The shared company list used by research results and the UI."""
import json
from .contacts import company_emails, is_service_mailbox


def visible_companies(store, product_id, include_rejected=False, include_history=False, *, ready_only=False,
                      countries=None, run_id=None):
    scope = json.dumps(list(countries), ensure_ascii=False) if countries is not None else None
    rows = store.query('''SELECT c.*,f.status AS fit_status,f.reason,f.source_ids,f.manual AS fit_manual,f.potential,
      (SELECT value FROM company_contacts cc WHERE cc.company_id=c.id AND kind='phone' ORDER BY id LIMIT 1) AS phone,
      (SELECT id FROM offers o WHERE o.product_id=f.product_id AND o.company_id=c.id) AS offer_id,
      EXISTS(SELECT 1 FROM offers o JOIN outbound_attempts a ON a.offer_id=o.id WHERE o.product_id=f.product_id AND o.company_id=c.id AND a.status='sent') AS sent,
      EXISTS(SELECT 1 FROM offers o JOIN outbound_attempts a ON a.offer_id=o.id WHERE o.product_id=f.product_id AND o.company_id=c.id AND a.status IN ('sending','uncertain')) AS uncertain,
      EXISTS(SELECT 1 FROM mail_messages m WHERE m.product_id=f.product_id AND m.company_id=c.id AND m.is_reply=1) AS replied,
      (? AND EXISTS(SELECT 1 FROM mail_messages m WHERE m.product_id=f.product_id AND m.company_id=c.id)) AS has_history
      FROM companies c JOIN company_fit f ON f.company_id=c.id WHERE f.product_id=? AND
      (f.manual=1 OR has_history OR (? AND f.status='NOT_FIT') OR f.status='FIT'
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
        CASE WHEN json_valid(f.activity_profile) AND json_extract(f.activity_profile,'$.location_evidence')='mapped_location'
             THEN 1 ELSE 0 END,c.name''',
                       (int(include_history), product_id, int(include_rejected),
                        scope, run_id, scope, scope, run_id, run_id))
    if ready_only:
        def supported(row):
            if row['fit_status'] != 'FIT' or not row['reason']:
                return False
            try:
                ids = json.loads(row['source_ids'] or '[]')
            except (ValueError, TypeError):
                return False
            return isinstance(ids, list) and any(
                type(sid) is int and store.one("SELECT 1 FROM sources WHERE id=? AND url<>'' AND text<>''", (sid,))
                for sid in ids)
        rows = [row for row in rows if supported(row)]
    for row in rows:
        contacts = company_emails(store, row['id'])
        row['sendable_email'] = next((item['email'] for item in contacts if not is_service_mailbox(item['email'])), '')
        row['email'] = row['sendable_email'] or (contacts[0]['email'] if contacts else '')
    return rows
