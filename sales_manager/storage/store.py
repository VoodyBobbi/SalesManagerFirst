"""Thread-local SQLite connections and durable product workspaces."""
import hashlib
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sales_manager.core.contacts import normalize_email

def now():
    return datetime.now(timezone.utc).isoformat()

from .migrations import migrate

_RELATIONSHIP_REVIEW = 'fit.relationship_reviewed_v9'

_PRUNE_SOURCES = """
WITH protected(id) AS (
    SELECT source_id FROM market_signals
    UNION SELECT source_id FROM company_contacts
    UNION SELECT source_id FROM market_observations
    UNION SELECT source_id FROM market_observation_sources
    UNION SELECT CAST(ref.value AS INTEGER) FROM company_fit, json_each(source_ids) ref
    UNION SELECT CAST(ref.value AS INTEGER) FROM offers, json_each(source_ids) ref
    UNION SELECT CAST(ref.atom AS INTEGER) FROM company_fit,
           json_tree(CASE WHEN json_valid(activity_profile) THEN activity_profile END) ref
          WHERE ref.key='source_id'
    UNION SELECT json_extract(value,'$.source_id') FROM cache
          WHERE key LIKE 'page:%' AND json_valid(value)
    UNION SELECT CAST(ref.atom AS INTEGER) FROM job_queue q JOIN job_runs r ON r.id=q.run_id,
           json_tree(CASE WHEN json_valid(q.payload) THEN q.payload END) ref
          WHERE (r.reason!='user' AND (r.status IN ('running','paused','interrupted','failed','complete_partial')
                 OR q.status IN ('pending','deferred','running'))
                 OR ref.key IN ('discovery_source_id','structured_source_id'))
            AND (ref.key IN ('source_id','discovery_source_id','structured_source_id','market_source_id')
                 OR (typeof(ref.key)='integer' AND ref.parent IN (
                     SELECT ids.id FROM json_tree(CASE WHEN json_valid(q.payload) THEN q.payload END) ids
                     WHERE ids.type='array' AND ids.key IN ('source_ids','previous_source_ids'))))
            AND (ref.type='integer' OR (ref.type='text' AND ref.atom<>'' AND ref.atom NOT GLOB '*[^0-9]*'))
    UNION SELECT json_extract(details,'$.source_id') FROM audit_events
          WHERE event='contact_retired' AND json_valid(details)
    UNION SELECT CAST(ref.value AS INTEGER) FROM audit_events,
           json_each(CASE WHEN json_valid(details) THEN details END,'$.previous_source_ids') ref
          WHERE event='fit_evidence_changed'
), ranked AS (
    SELECT id, ROW_NUMBER() OVER (PARTITION BY url ORDER BY fetched_at DESC,id DESC) AS position
    FROM sources
)
DELETE FROM sources WHERE id IN (SELECT id FROM ranked WHERE position>2)
AND id NOT IN (SELECT id FROM protected WHERE id IS NOT NULL)
"""

_ARCHIVE_USAGE = """
INSERT INTO usage_totals(month,provider,operation,tokens,credits,calls)
SELECT substr(created_at,1,7),provider,operation,
       COALESCE(SUM(input_tokens+output_tokens),0),COALESCE(SUM(credits),0),COUNT(*)
FROM usage_log WHERE created_at<? GROUP BY substr(created_at,1,7),provider,operation
ON CONFLICT(month,provider,operation) DO UPDATE SET
    tokens=usage_totals.tokens+excluded.tokens,credits=usage_totals.credits+excluded.credits,
    calls=usage_totals.calls+excluded.calls
"""

def app_data_directory():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'Argon' / 'SalesManagerFirst'


class Store:
    def __init__(self, path=None, *, defer_legacy_review=False):
        if path is None:
            path = app_data_directory() / 'sales.sqlite3'
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._retention_lock = threading.Lock()
        migrate(self.db)
        self.execute("UPDATE job_runs SET status='interrupted',reason='interrupted',message='Поиск прерван закрытием приложения. Прогресс сохранён. Продолжение доступно по команде пользователя.' WHERE status='running'")
        self.execute("UPDATE job_queue SET status='pending' WHERE status='running'")
        self.execute("UPDATE outbound_attempts SET status='uncertain' WHERE status='sending'")
        if not defer_legacy_review:
            self.review_legacy_fit()

    def legacy_review_pending(self):
        return not all(self.get_setting(key, False) for key in
                       ('fit.legacy_ai_reviewed_v4', _RELATIONSHIP_REVIEW))

    def review_legacy_fit(self):
        self._revalidate_legacy_ai_fit()
        self._revalidate_legacy_relationships()

    def _revalidate_legacy_relationships(self):
        """Retire recognisable false automatic FITs without changing manual decisions."""
        if self.get_setting(_RELATIONSHIP_REVIEW, False):
            return
        from sales_manager.research.fit_rules import (
            RULE_VERSION, evaluate_fit, informational_keywords, technical_sale_reference,
        )
        previous_reviewed = self.get_setting('fit.relationship_reviewed_v7', False)
        with self.db as db:
            rows = db.execute("""SELECT f.*,p.name AS product_name,c.name AS company_name
                FROM company_fit f JOIN products p ON p.id=f.product_id JOIN companies c ON c.id=f.company_id
                WHERE f.status='FIT' AND f.manual=0""").fetchall()
            for row in rows:
                if row['ai_checked_key'].startswith('semantic-v6:'):
                    continue
                reason = row['reason'] or ''
                ai_quote = re.search(r' Основание: «(.+?)»\s*$', reason, re.S) if row['ai_checked_key'] else None
                try:
                    profile = json.loads(row['activity_profile'] or '{}')
                    if not isinstance(profile, dict):
                        continue
                    rule = profile.get('rule')
                    old_rule = profile.get('rule_version') != RULE_VERSION
                    activities = profile.get('activities')
                    activities = activities if isinstance(activities, list) else []
                    technical_assortment = old_rule and rule == 'documented_assortment' and any(
                        isinstance(fact, dict) and fact.get('code') == rule
                        and technical_sale_reference(str(fact.get('quote', ''))) for fact in activities)
                    keyword_quote = old_rule and any(
                        isinstance(fact, dict) and (fact.get('code') == rule or rule == 'activity:' + str(fact.get('code')))
                        and informational_keywords(str(fact.get('quote', ''))) for fact in activities)
                    if previous_reviewed and not (technical_assortment or keyword_quote):
                        continue
                    service_centre = any(isinstance(fact, dict) and re.search(r'сервисн\w*\s+центр', str(fact.get('quote', '')), re.I)
                                         for fact in activities)
                    baked_food = rule in ('activity:bakery', 'activity:confectionery')
                    mapped_electronics = profile.get('location_evidence') == 'mapped_location'
                    if not ai_quote and not keyword_quote and not (old_rule and (baked_food or rule == 'documented_assortment' or
                            (rule == 'activity:electronics' and (service_centre or mapped_electronics)))):
                        continue
                    ids = json.loads(row['source_ids'] or '[]')
                    if not isinstance(ids, list):
                        continue
                    pages = [dict(source) for sid in ids if type(sid) is int
                             if (source := db.execute('SELECT id AS source_id,url,title,text FROM sources WHERE id=?', (sid,)).fetchone())]
                    if baked_food:
                        supported = {fact.get('source_id') for fact in activities if isinstance(fact, dict) and
                                     type(fact.get('source_id')) is int and f"activity:{fact.get('code')}" == rule}
                        if supported:
                            pages = [dict(page, name=row['company_name']) for page in pages if page['source_id'] in supported]
                    if ai_quote:
                        quote = ai_quote[1]
                        pages = [dict(page, text=quote) for page in pages if quote in page['text']]
                    if not pages:
                        continue
                    metadata = {}
                    if not ai_quote:
                        # Old profiles could record the website's generic centre
                        # quote instead of the stronger structured OSM activity.
                        for page in pages:
                            if not re.fullmatch(r'https://www\.openstreetmap\.org/(?:node|way|relation)/\d+', page['url']):
                                continue
                            tag = re.search(r'(?:^|;\s*)(shop|craft):\s*'
                                            r'(electronics|computer|mobile_phone|bakery|confectionery)(?=;|$)', page['text'])
                            if tag:
                                metadata = {'provider': 'overpass', 'source_url': page['url'],
                                            'tags': {tag[1]: tag[2]}, 'structured_source_id': page['source_id'],
                                            'structured_text': page['text']}
                                break
                    assessment = evaluate_fit(row['product_name'], pages, metadata, '')
                except (TypeError, ValueError):
                    continue
                if assessment['status'] == 'FIT':
                    if (technical_assortment or keyword_quote) and not ai_quote:
                        refreshed = assessment['profile']
                        profile.update({field: refreshed[field] for field in
                                        ('activities', 'rule', 'rule_version', 'relationship')})
                        db.execute("""UPDATE company_fit SET reason=?,activity_profile=?,fit_key=''
                            WHERE product_id=? AND company_id=?""",
                                   (assessment['reason'], json.dumps(profile, ensure_ascii=False),
                                    row['product_id'], row['company_id']))
                    continue
                db.execute("UPDATE company_fit SET status='INSUFFICIENT_EVIDENCE',potential=1,a=NULL,reason=?,fit_key='',ai_checked_key='' WHERE product_id=? AND company_id=?",
                           ('Нужна проверка: прежняя автоматическая оценка деятельности не подтверждена. ' + reason,
                            row['product_id'], row['company_id']))
                db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                           ('legacy_relationship_review', json.dumps({'product_id': row['product_id'], 'company_id': row['company_id'],
                                                                    'previous_reason': reason}, ensure_ascii=False), now()))
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (_RELATIONSHIP_REVIEW, 'true'))

    def _revalidate_legacy_ai_fit(self):
        """Recheck only recognisable old automatic AI decisions; retain original in audit."""
        marker = 'fit.legacy_ai_reviewed_v4'
        if self.get_setting(marker, False):
            return
        from sales_manager.research.fit_rules import evaluate_fit
        with self.db as db:
            rows = db.execute("SELECT f.*,p.name AS product_name FROM company_fit f JOIN products p ON p.id=f.product_id WHERE f.status='FIT' AND f.manual=0 AND COALESCE(f.ai_checked_key,'')!='' AND f.reason LIKE '% Основание: «%' ").fetchall()
            for row in rows:
                if row['ai_checked_key'].startswith('semantic-v6:'):
                    continue
                reason = row['reason'] or ''
                match = re.search(r' Основание: «(.+?)»\s*$', reason, re.S)
                if not match:
                    continue
                quote = match.group(1)
                try:
                    ids = json.loads(row['source_ids'] or '[]')
                    if not isinstance(ids, list):
                        ids = []
                    sources = [db.execute('SELECT text FROM sources WHERE id=?', (sid,)).fetchone() for sid in ids if type(sid) is int]
                    valid_quote = any(source and quote in source['text'] for source in sources)
                    confirmed = valid_quote and evaluate_fit(row['product_name'], [{'text': quote}], {}, '')['status'] == 'FIT'
                except (TypeError, ValueError):
                    confirmed = False
                if not confirmed:
                    db.execute("UPDATE company_fit SET status='INSUFFICIENT_EVIDENCE',potential=1,a=NULL,reason=?,fit_key='',ai_checked_key='' WHERE product_id=? AND company_id=?",
                               ('Нужна проверка: прежняя оценка не подтверждает связь товара с деятельностью. Основание: «' + quote + '»', row['product_id'], row['company_id']))
                    db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                               ('legacy_ai_fit_review', json.dumps({'product_id': row['product_id'], 'company_id': row['company_id'], 'previous_reason': reason}, ensure_ascii=False), now()))
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (marker, 'true'))

    @property
    def db(self):
        if not hasattr(self._local, 'connection'):
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.create_function('normalize_email', 1, normalize_email, deterministic=True)
            conn.execute('PRAGMA foreign_keys=ON')
            if conn.execute('PRAGMA user_version').fetchone()[0] == 0:
                conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA busy_timeout=30000')
            self._local.connection = conn
        return self._local.connection

    def execute(self, sql, params=()):
        with self.db:
            cur = self.db.execute(sql, params)
        return cur.lastrowid

    def query(self, sql, params=()):
        return [dict(row) for row in self.db.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        row = self.db.execute(sql, params).fetchone()
        return dict(row) if row else None

    def token_usage(self):
        return self.one("SELECT COALESCE(SUM(tokens),0) AS n FROM usage_accounting WHERE provider='gigachat'")['n']

    def search_usage(self):
        return self.query("SELECT provider,SUM(calls) AS calls FROM usage_accounting WHERE provider<>'gigachat' GROUP BY provider")

    def retention_due(self):
        stamp = self.get_setting('maintenance.last_retention')
        return not isinstance(stamp, (int, float)) or not 0 <= datetime.now(timezone.utc).timestamp() - stamp < 86400

    @contextmanager
    def _maintenance_connection(self, cancel):
        db = self.db
        if cancel is not None:
            db.execute('PRAGMA busy_timeout=1000')
            db.set_progress_handler(cancel.is_set, 1000)
        try:
            yield db
        except sqlite3.OperationalError as exc:
            code = getattr(exc, 'sqlite_errorcode', 0) & 255
            if cancel is None or (not cancel.is_set() and code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
                raise
        finally:
            if cancel is not None:
                db.set_progress_handler(None, 0)
                db.execute('PRAGMA busy_timeout=30000')

    def retention(self, *, startup=False, cancel=None):
        """Prune expendable data and reclaim pages between background jobs."""
        with self._retention_lock, self._maintenance_connection(cancel) as db:
            if cancel is not None and cancel.is_set():
                return
            timestamp = datetime.now(timezone.utc)
            if startup and not self.retention_due():
                return
            cutoff = (timestamp - timedelta(days=90)).isoformat()
            with db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute("SELECT 1 FROM job_runs WHERE status='running' LIMIT 1").fetchone():
                    return
                db.execute('DELETE FROM cache WHERE expires_at<?', (timestamp.timestamp(),))
                # Only terminal, superseded runs can lose their planning markers.
                # A deferred or interrupted run may still be explicitly resumed.
                db.execute("""
                    DELETE FROM settings WHERE key IN (
                        SELECT marker.key FROM settings marker JOIN job_runs run ON marker.key IN (
                            'research.followups.v2.' || run.id, 'research.followups.v3.' || run.id)
                        WHERE run.status='complete' AND run.updated_at<?
                        AND NOT EXISTS (SELECT 1 FROM job_queue q WHERE q.run_id=run.id
                                        AND q.status IN ('pending','running','deferred','reserve'))
                        AND EXISTS (SELECT 1 FROM job_runs newer WHERE newer.id>run.id AND newer.kind=run.kind
                                    AND newer.product_id IS run.product_id AND newer.countries=run.countries)
                    )
                """, (cutoff,))
                # The keyed archives exist to carry usage floors between keys.
                # Never remove an archive with a debit still to be reconciled.
                db.execute("""
                    DELETE FROM settings WHERE key GLOB 'search.tavily_debits.*' AND json_valid(value)
                    AND CASE WHEN json_valid(value) THEN
                        json_type(value,'$.checked_at') IN ('real','integer')
                        AND json_extract(value,'$.checked_at')<?
                        AND json_type(value,'$.key_usage_floor') IN ('real','integer')
                        AND json_type(value,'$.reported_key_usage') IN ('real','integer')
                        AND json_type(value,'$.plan_usage_floor') IN ('real','integer')
                        AND json_type(value,'$.reported_plan_usage') IN ('real','integer')
                        AND json_extract(value,'$.key_usage_floor')=json_extract(value,'$.reported_key_usage')
                        AND json_extract(value,'$.plan_usage_floor')=json_extract(value,'$.reported_plan_usage')
                    END
                """, ((timestamp - timedelta(days=90)).timestamp(),))
                # A damaged source list may hide a reference. Leave source versions
                # intact while still maintaining caches, diagnostics and accounting.
                if not db.execute("""
                    SELECT 1 FROM (
                        SELECT source_ids FROM company_fit UNION ALL SELECT source_ids FROM offers
                    ) WHERE COALESCE(json_type(CASE WHEN json_valid(source_ids) THEN source_ids END),'')<>'array'
                    LIMIT 1
                """).fetchone():
                    db.execute(_PRUNE_SOURCES)
                db.execute("""
                    DELETE FROM audit_events WHERE created_at<? AND event NOT LIKE 'mail.opt_out%'
                    AND event NOT IN ('fit_evidence_changed','contact_retired','fit.manual_decision',
                                      'legacy_relationship_review','legacy_ai_fit_review','ai_usage_reconciled',
                                      'mail.user_confirmed_not_sent')
                """, (cutoff,))
                db.execute(_ARCHIVE_USAGE, (cutoff,))
                db.execute('DELETE FROM usage_log WHERE created_at<?', (cutoff,))
            mode = db.execute('PRAGMA auto_vacuum').fetchone()[0]
            if mode != 2:
                db.execute('PRAGMA auto_vacuum=INCREMENTAL')
                if mode == 0:
                    # SQLite needs one rebuild to add pointer maps to older files.
                    db.execute('VACUUM')
            db.execute('PRAGMA incremental_vacuum(2048)').fetchall()
            if (not db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]
                    and (cancel is None or not cancel.is_set())):
                self.set_setting('maintenance.last_retention', timestamp.timestamp())

    def get_setting(self, key, default=None):
        row = self.one('SELECT value FROM settings WHERE key=?', (key,))
        if row is None:
            return default
        try:
            return json.loads(row['value'])
        except (ValueError, TypeError, UnicodeDecodeError):
            # Retain the damaged value for recovery. A savepoint also works when
            # the caller is already inside a transaction, without committing it.
            details = json.dumps({'key': key, 'value': row['value'] if isinstance(row['value'], str)
                                  else repr(row['value'])}, ensure_ascii=False)
            db = self.db
            db.execute('SAVEPOINT invalid_setting')
            try:
                db.execute('INSERT INTO audit_events(event,details,created_at) '
                           'SELECT ?,?,? WHERE NOT EXISTS '
                           '(SELECT 1 FROM audit_events WHERE event=? AND details=?)',
                           ('settings.invalid_json', details, now(), 'settings.invalid_json', details))
                db.execute('RELEASE SAVEPOINT invalid_setting')
            except Exception:
                db.execute('ROLLBACK TO SAVEPOINT invalid_setting')
                db.execute('RELEASE SAVEPOINT invalid_setting')
                raise
            return default

    def set_setting(self, key, value):
        self.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, json.dumps(value, ensure_ascii=False)))

    def save_statistics_snapshot(self, *, source_key, country, kind, document_url, title, period,
                                 facts, provenance, published_at='', sha256=''):
        """Keep a verified extraction so a temporary source failure does not erase useful data."""
        self.execute(
            '''INSERT INTO statistics_snapshots(source_key,country,kind,document_url,title,period,
               published_at,sha256,facts,provenance,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source_key,document_url,period) DO UPDATE SET
               country=excluded.country,kind=excluded.kind,title=excluded.title,
               published_at=excluded.published_at,sha256=excluded.sha256,facts=excluded.facts,
               provenance=excluded.provenance,fetched_at=excluded.fetched_at''',
            (source_key, country, kind, document_url, title, period, published_at, sha256,
             json.dumps(facts, ensure_ascii=False, sort_keys=True), provenance, now()))

    def keep_statistics_snapshot(self, **snapshot):
        """Keep packaged verified data, but never replace a fresher extraction."""
        existing = self.one('SELECT id FROM statistics_snapshots '
                            'WHERE source_key=? AND document_url=? AND period=?',
                            (snapshot['source_key'], snapshot['document_url'], snapshot['period']))
        if existing is None:
            self.save_statistics_snapshot(**snapshot)

    def latest_statistics_snapshot(self, country, kind):
        row = self.one('SELECT * FROM statistics_snapshots WHERE country=? AND kind=? '
                       'ORDER BY fetched_at DESC,id DESC LIMIT 1', (country, kind))
        if row is None:
            return None
        try:
            row['facts'] = json.loads(row['facts'])
        except (ValueError, TypeError, UnicodeDecodeError):
            return None
        return row

    def set_company_fit_manual(self, product_id, company_id, status, reason):
        """Save a user's fit decision independently of permission to send mail."""
        if status not in ('FIT', 'NOT_FIT', 'INSUFFICIENT_EVIDENCE'):
            raise ValueError('Выберите применимость товара.')
        reason = reason.strip()
        if not reason or len(reason) > 600:
            raise ValueError('Укажите причину решения до 600 символов.')
        with self.db as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM company_fit WHERE product_id=? AND company_id=?',
                                  (product_id, company_id)).fetchone()
            if previous is None:
                raise ValueError('Компания не найдена в выбранном товаре.')
            marker = 'manual:' + hashlib.sha256(json.dumps(
                [product_id, company_id, status, reason], ensure_ascii=False).encode()).hexdigest()
            db.execute('UPDATE company_fit SET status=?,reason=?,manual=1,a=?,potential=?,checked_at=?, '
                       "fit_key=?,ai_checked_key='' WHERE product_id=? AND company_id=?",
                       (status, reason, 1 if status == 'FIT' else None,
                        1 if status == 'INSUFFICIENT_EVIDENCE' else 0, now(), marker, product_id, company_id))
            db.execute('UPDATE offers SET approved=0 WHERE product_id=? AND company_id=?', (product_id, company_id))
            details = {'product_id': product_id, 'company_id': company_id,
                       'previous_status': previous['status'], 'previous_reason': previous['reason'],
                       'status': status, 'reason': reason}
            db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                       ('fit.manual_decision', json.dumps(details, ensure_ascii=False), now()))

    def put_source(self, url, title='', text='', published_at=''):
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        self.execute('INSERT OR IGNORE INTO sources(url,title,text,hash,fetched_at,published_at) VALUES(?,?,?,?,?,?)', (url, title, text, digest, now(), published_at))
        return self.one('SELECT id FROM sources WHERE url=? AND hash=?', (url, digest))['id']

    def ensure_generic_product(self, name, normalized):
        from sales_manager.research.normalization import branch_identity, legacy_product_key
        legacy = legacy_product_key(name)
        if legacy != normalized:
            previous = self.one('SELECT * FROM products WHERE normalized=?', (legacy,))
            if previous and branch_identity(previous['name']) == normalized:
                return previous
        existing = self.one('SELECT name FROM products WHERE normalized=?', (normalized,))
        if existing and branch_identity(existing['name']) != normalized:
            normalized = 'market:' + normalized
        return self.ensure_product(name, normalized)

    def ensure_product(self, name, normalized=None):
        name = ' '.join(name.split()).strip()
        if not name or len(name) > 160:
            raise ValueError('Введите название товара до 160 символов.')
        normalized = normalized or name.casefold().replace('ё', 'е')
        self.execute('INSERT OR IGNORE INTO products(name,normalized,created_at) VALUES(?,?,?)', (name, normalized, now()))
        return self.one('SELECT * FROM products WHERE normalized=?', (normalized,))

    def audit(self, event, details=''):
        self.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)', (event, details[:300], now()))

    def close(self):
        if hasattr(self._local, 'connection'):
            connection = self._local.connection
            del self._local.connection
            connection.close()
