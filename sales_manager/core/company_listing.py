"""The shared company list used by research results and the UI."""
import json
from .contacts import company_emails, is_service_mailbox


def visible_companies(store, product_id, include_rejected=False, include_history=False, *, ready_only=False):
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
      ORDER BY CASE WHEN f.status='FIT' THEN 0 ELSE 1 END,c.name''',
                       (int(include_history), product_id, int(include_rejected)))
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
