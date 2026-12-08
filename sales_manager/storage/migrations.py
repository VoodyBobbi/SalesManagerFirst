"""Versioned, atomic SQLite schema migrations."""
SCHEMA = '''
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY,name TEXT NOT NULL,normalized TEXT UNIQUE NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS product_variants(id INTEGER PRIMARY KEY,product_id INTEGER REFERENCES products(id),name TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY,url TEXT NOT NULL,title TEXT DEFAULT '',text TEXT DEFAULT '',hash TEXT NOT NULL,fetched_at TEXT NOT NULL,published_at TEXT DEFAULT '',UNIQUE(url,hash));
CREATE TABLE IF NOT EXISTS market_signals(id INTEGER PRIMARY KEY,product_id INTEGER REFERENCES products(id),source_id INTEGER REFERENCES sources(id),country TEXT,kind TEXT,description TEXT,score REAL DEFAULT 0,created_at TEXT,UNIQUE(product_id,source_id,country,kind));
CREATE TABLE IF NOT EXISTS companies(id INTEGER PRIMARY KEY,name TEXT NOT NULL,domain TEXT DEFAULT '',url TEXT DEFAULT '',country TEXT DEFAULT '',legal_id TEXT DEFAULT '',manual INTEGER DEFAULT 0,created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS companies_domain ON companies(domain);
CREATE TABLE IF NOT EXISTS company_contacts(id INTEGER PRIMARY KEY,company_id INTEGER REFERENCES companies(id),kind TEXT NOT NULL,value TEXT NOT NULL,source_id INTEGER REFERENCES sources(id),checked_at TEXT,UNIQUE(company_id,kind,value));
CREATE TABLE IF NOT EXISTS company_fit(product_id INTEGER REFERENCES products(id),company_id INTEGER REFERENCES companies(id),status TEXT NOT NULL,reason TEXT DEFAULT '',source_ids TEXT DEFAULT '[]',manual INTEGER DEFAULT 0,a REAL,b REAL,c REAL,checked_at TEXT,PRIMARY KEY(product_id,company_id));
CREATE TABLE IF NOT EXISTS permissions(id INTEGER PRIMARY KEY,company_id INTEGER REFERENCES companies(id),email TEXT NOT NULL,basis TEXT NOT NULL,evidence TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS opt_out(email TEXT PRIMARY KEY,reason TEXT DEFAULT '',created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS offers(id INTEGER PRIMARY KEY,product_id INTEGER REFERENCES products(id),company_id INTEGER REFERENCES companies(id),subject TEXT NOT NULL,body TEXT NOT NULL,reason TEXT DEFAULT '',source_ids TEXT DEFAULT '[]',cache_key TEXT DEFAULT '',approved INTEGER DEFAULT 0,edited INTEGER DEFAULT 0,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,UNIQUE(product_id,company_id));
CREATE TABLE IF NOT EXISTS mail_accounts(id INTEGER PRIMARY KEY CHECK(id=1),email TEXT NOT NULL,provider TEXT,imap_host TEXT,imap_port INTEGER DEFAULT 993,smtp_host TEXT,smtp_port INTEGER DEFAULT 465,connected INTEGER DEFAULT 0,uidvalidity TEXT DEFAULT '',last_uid INTEGER DEFAULT 0,sent_folder TEXT DEFAULT '',updated_at TEXT);
CREATE TABLE IF NOT EXISTS outbound_attempts(id INTEGER PRIMARY KEY,offer_id INTEGER REFERENCES offers(id),idempotency_key TEXT UNIQUE NOT NULL,message_id TEXT UNIQUE NOT NULL,recipient TEXT NOT NULL,status TEXT NOT NULL,error TEXT DEFAULT '',created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_messages(id INTEGER PRIMARY KEY,product_id INTEGER REFERENCES products(id),company_id INTEGER REFERENCES companies(id),message_id TEXT UNIQUE NOT NULL,in_reply_to TEXT DEFAULT '',refs TEXT DEFAULT '',direction TEXT NOT NULL,sender TEXT,recipient TEXT,subject TEXT,body TEXT,sent_at TEXT,is_reply INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS mail_branch ON mail_messages(product_id,company_id,sent_at);
CREATE TABLE IF NOT EXISTS usage_log(id INTEGER PRIMARY KEY,provider TEXT NOT NULL,operation TEXT NOT NULL,input_tokens INTEGER DEFAULT 0,output_tokens INTEGER DEFAULT 0,credits REAL DEFAULT 0,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS job_runs(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,product_id INTEGER REFERENCES products(id),status TEXT NOT NULL,countries TEXT NOT NULL DEFAULT '[]',created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS job_queue(id INTEGER PRIMARY KEY,run_id INTEGER REFERENCES job_runs(id),task_key TEXT NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',error TEXT DEFAULT '',UNIQUE(run_id,task_key));
CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY,value TEXT NOT NULL,expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit_events(id INTEGER PRIMARY KEY,event TEXT NOT NULL,details TEXT DEFAULT '',created_at TEXT NOT NULL);
'''

MARKET_AND_FIT = '''
ALTER TABLE company_fit ADD COLUMN potential INTEGER NOT NULL DEFAULT 0;
ALTER TABLE company_fit ADD COLUMN activity_profile TEXT NOT NULL DEFAULT '{}';
ALTER TABLE company_fit ADD COLUMN fit_key TEXT NOT NULL DEFAULT '';
ALTER TABLE company_fit ADD COLUMN ai_checked_key TEXT NOT NULL DEFAULT '';
CREATE TABLE market_observations(
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    source_id INTEGER NOT NULL REFERENCES sources(id),
    metric TEXT NOT NULL,
    value REAL,
    unit TEXT NOT NULL DEFAULT '',
    period TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    excerpt TEXT NOT NULL,
    measured INTEGER NOT NULL DEFAULT 0 CHECK(measured IN (0,1)),
    event_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(product_id,event_key)
);
CREATE INDEX market_observations_market ON market_observations(country,metric,unit,period);
'''

MARKET_SOURCES = '''
CREATE TABLE market_observation_sources(
    observation_id INTEGER NOT NULL REFERENCES market_observations(id),
    source_id INTEGER NOT NULL REFERENCES sources(id),
    excerpt TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(observation_id,source_id)
);
INSERT INTO market_observation_sources(observation_id,source_id,excerpt,published_at)
SELECT id,source_id,excerpt,published_at FROM market_observations;
CREATE INDEX market_observation_sources_source ON market_observation_sources(source_id);
'''

OUTBOUND_RESERVATION = '''
CREATE INDEX IF NOT EXISTS outbound_active_offer ON outbound_attempts(offer_id)
WHERE status IN ('sending','uncertain');
CREATE TRIGGER IF NOT EXISTS outbound_active_insert BEFORE INSERT ON outbound_attempts
WHEN NEW.status IN ('sending','uncertain') AND EXISTS (
    SELECT 1 FROM outbound_attempts WHERE offer_id=NEW.offer_id AND status IN ('sending','uncertain')
)
BEGIN
    SELECT RAISE(ABORT, 'Offer already has an active delivery');
END;
CREATE TRIGGER IF NOT EXISTS outbound_active_update BEFORE UPDATE OF offer_id,status ON outbound_attempts
WHEN NEW.status IN ('sending','uncertain')
 AND (OLD.status NOT IN ('sending','uncertain') OR OLD.offer_id IS NOT NEW.offer_id)
 AND EXISTS (
    SELECT 1 FROM outbound_attempts WHERE offer_id=NEW.offer_id AND status IN ('sending','uncertain')
)
BEGIN
    SELECT RAISE(ABORT, 'Offer already has an active delivery');
END;
'''

PREDICTABLE_ACTIONS = '''
ALTER TABLE offers ADD COLUMN recipient TEXT NOT NULL DEFAULT '';
ALTER TABLE job_runs ADD COLUMN reason TEXT NOT NULL DEFAULT '';
ALTER TABLE job_runs ADD COLUMN message TEXT NOT NULL DEFAULT '';
INSERT INTO settings(key,value) VALUES('ai.unconfirmed_tokens','0')
ON CONFLICT(key) DO UPDATE SET value='0';
''' + OUTBOUND_RESERVATION

MARKET_PROGRESS = '''
CREATE TABLE job_source_responses(
    run_id INTEGER NOT NULL REFERENCES job_runs(id),
    provider TEXT NOT NULL,
    first_success_at TEXT NOT NULL,
    PRIMARY KEY(run_id,provider)
);
CREATE TABLE job_diagnostics(
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES job_runs(id),
    provider TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX job_diagnostics_run ON job_diagnostics(run_id,id);
'''

COMPANY_LOCATIONS = '''
ALTER TABLE companies ADD COLUMN branch_name TEXT NOT NULL DEFAULT '';
ALTER TABLE companies ADD COLUMN address TEXT NOT NULL DEFAULT '';
ALTER TABLE companies ADD COLUMN region TEXT NOT NULL DEFAULT '';
ALTER TABLE companies ADD COLUMN organization_key TEXT NOT NULL DEFAULT '';
ALTER TABLE companies ADD COLUMN identity_key TEXT NOT NULL DEFAULT '';
ALTER TABLE company_contacts ADD COLUMN scope TEXT NOT NULL DEFAULT '';
CREATE UNIQUE INDEX company_identity_key ON companies(identity_key) WHERE identity_key<>'';
CREATE INDEX company_organization_key ON companies(organization_key) WHERE organization_key<>'';
'''

USAGE_ACCOUNTING = '''
CREATE TABLE usage_totals(
    month TEXT NOT NULL,
    provider TEXT NOT NULL,
    operation TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    credits REAL NOT NULL,
    calls INTEGER NOT NULL,
    PRIMARY KEY(month,provider,operation)
);
CREATE VIEW usage_accounting AS
    SELECT provider,input_tokens+output_tokens AS tokens,credits,1 AS calls FROM usage_log
    UNION ALL
    SELECT provider,tokens,credits,calls FROM usage_totals;
CREATE INDEX cache_expiry ON cache(expires_at);
CREATE INDEX usage_log_created_at ON usage_log(created_at);
CREATE INDEX audit_events_created_at ON audit_events(created_at);
'''

MAIL_DELIVERY_AND_OPT_OUT = '''
ALTER TABLE mail_messages ADD COLUMN delivery_body TEXT;
ALTER TABLE mail_messages ADD COLUMN opt_out_review INTEGER NOT NULL DEFAULT 0;
CREATE TABLE mail_opt_out_requests(message_id TEXT PRIMARY KEY);
CREATE INDEX mail_outgoing_sender_time ON mail_messages(lower(sender),sent_at) WHERE direction='outgoing';
'''

# Every legacy Message-ID remains available for reconciliation, even if the old
# schema allowed multiple active attempts. Only new reservations are restricted.
LEGACY_OUTBOUND_RESERVATION = 'DROP INDEX IF EXISTS outbound_single_active;\n' + OUTBOUND_RESERVATION

RESUMABLE_REVIEWS_AND_COVERAGE = '''
CREATE TABLE ai_review_holds(review_key TEXT PRIMARY KEY);
INSERT OR IGNORE INTO ai_review_holds(review_key)
SELECT key FROM cache WHERE value='[]' AND expires_at>unixepoch() AND (
    key GLOB 'market_review:*' OR key GLOB 'product_names:*' OR key GLOB 'buyer_plan:*'
) AND EXISTS (SELECT 1 FROM settings WHERE key='ai.unconfirmed_tokens' AND CAST(value AS INTEGER)>0);
INSERT OR IGNORE INTO ai_review_holds(review_key)
SELECT ai_checked_key FROM company_fit
WHERE ai_checked_key GLOB 'semantic-v6:*' AND instr(COALESCE(reason,''),' Основание: «')=0
AND EXISTS (SELECT 1 FROM settings WHERE key='ai.unconfirmed_tokens' AND CAST(value AS INTEGER)>0);
DELETE FROM cache WHERE value='[]' AND (
    key GLOB 'market_review:*' OR key GLOB 'product_names:*' OR key GLOB 'buyer_plan:*'
);

-- Older builds wrote the same key for an attempt and for an accepted result.
UPDATE company_fit SET ai_checked_key=''
WHERE ai_checked_key GLOB 'semantic-v6:*' AND instr(COALESCE(reason,''),' Основание: «')=0;
UPDATE job_queue AS q SET status='pending',error=''
WHERE status='done' AND json_valid(q.payload) AND json_extract(q.payload,'$.phase')='fit_review'
AND EXISTS (
    SELECT 1 FROM job_runs r JOIN company_fit f ON f.product_id=r.product_id
    WHERE r.id=q.run_id AND f.company_id=json_extract(q.payload,'$.company_id')
    AND f.status='INSUFFICIENT_EVIDENCE' AND f.fit_key NOT LIKE 'manual:%' AND f.ai_checked_key=''
);
UPDATE job_runs AS r SET status='complete_partial',reason='ai_pending',
    message='Поиск завершён. Остались компании для оценки GigaChat.'
WHERE status='complete' AND EXISTS (
    SELECT 1 FROM job_queue q WHERE q.run_id=r.id AND q.status='pending'
    AND json_valid(q.payload) AND json_extract(q.payload,'$.phase')='fit_review'
);

CREATE TABLE job_source_coverage(
    run_id INTEGER NOT NULL REFERENCES job_runs(id),
    provider TEXT NOT NULL,
    live INTEGER NOT NULL DEFAULT 0,
    cached INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(run_id,provider)
);
INSERT OR IGNORE INTO job_source_coverage(run_id,provider)
SELECT run_id,provider FROM job_source_responses;
INSERT OR IGNORE INTO job_source_coverage(run_id,provider)
SELECT DISTINCT run_id,json_extract(payload,'$.provider') FROM job_queue
WHERE json_valid(payload) AND json_extract(payload,'$.phase')='search'
AND json_extract(payload,'$.provider') NOT IN ('web','')
AND COALESCE(error,'') NOT LIKE 'Пропущено:%';

ALTER TABLE mail_accounts ADD COLUMN reply_folders TEXT NOT NULL DEFAULT '[]';
CREATE TABLE mail_folder_cursors(
    email TEXT NOT NULL,
    imap_host TEXT NOT NULL,
    imap_port INTEGER NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity TEXT NOT NULL,
    last_uid INTEGER NOT NULL,
    PRIMARY KEY(email,imap_host,imap_port,folder)
);
'''

EMPTY_REVIEW_EXPIRY = '''
UPDATE cache SET expires_at=unixepoch()+86400
WHERE value='[]' AND expires_at>unixepoch()+86400
AND (key GLOB 'product_names:*' OR key GLOB 'buyer_plan:*');
'''

MAIL_REPLY_REVIEW = '''
CREATE TABLE mail_reply_reviews(
    message_id TEXT PRIMARY KEY,
    mailbox TEXT NOT NULL,
    imap_host TEXT NOT NULL,
    imap_port INTEGER NOT NULL,
    parent_id TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    company_id INTEGER NOT NULL REFERENCES companies(id),
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    dismissed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX mail_reply_reviews_mailbox ON mail_reply_reviews(mailbox,imap_host,imap_port,dismissed);
'''

SCOPED_COMPANY_RESULTS = '''
CREATE TABLE job_companies(
    run_id INTEGER NOT NULL REFERENCES job_runs(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    PRIMARY KEY(run_id,company_id)
);
CREATE TABLE market_observation_scopes(
    observation_id INTEGER NOT NULL REFERENCES market_observations(id) ON DELETE CASCADE,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    countries TEXT NOT NULL,
    PRIMARY KEY(observation_id,source_id,countries)
);
CREATE INDEX market_observation_scopes_countries ON market_observation_scopes(countries);
'''

GMAIL_ONLY = '''
UPDATE mail_accounts SET connected=0 WHERE connected=1 AND (
    provider IS NOT 'gmail' OR imap_host IS NOT 'imap.gmail.com' OR imap_port IS NOT 993
    OR smtp_host IS NOT 'smtp.gmail.com' OR smtp_port IS NOT 465
    OR (lower(email) NOT LIKE '%@gmail.com' AND lower(email) NOT LIKE '%@googlemail.com')
);
'''

MARKET_APPROXIMATIONS = '''
ALTER TABLE market_observations ADD COLUMN approximate INTEGER CHECK(approximate IN (0,1));
ALTER TABLE market_observation_sources ADD COLUMN approximate INTEGER CHECK(approximate IN (0,1));
'''

PROTECTED_CREDENTIALS = '''
CREATE TABLE protected_credentials(
    target BLOB PRIMARY KEY CHECK(typeof(target)='blob' AND length(target)=32),
    protected BLOB CHECK(protected IS NULL OR typeof(protected)='blob')
) WITHOUT ROWID;
'''

STATISTICS_SNAPSHOTS = '''
CREATE TABLE statistics_snapshots(
    id INTEGER PRIMARY KEY,
    source_key TEXT NOT NULL,
    country TEXT NOT NULL,
    kind TEXT NOT NULL,
    document_url TEXT NOT NULL,
    title TEXT NOT NULL,
    period TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    facts TEXT NOT NULL,
    provenance TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    UNIQUE(source_key,document_url,period)
);
CREATE INDEX statistics_snapshots_lookup ON statistics_snapshots(country,kind,fetched_at DESC,id DESC);
'''

MIGRATIONS = {1: SCHEMA, 2: MARKET_AND_FIT, 3: MARKET_SOURCES, 4: PREDICTABLE_ACTIONS,
              5: MARKET_PROGRESS, 6: COMPANY_LOCATIONS, 7: USAGE_ACCOUNTING, 8: MAIL_DELIVERY_AND_OPT_OUT,
              9: LEGACY_OUTBOUND_RESERVATION, 10: RESUMABLE_REVIEWS_AND_COVERAGE, 11: EMPTY_REVIEW_EXPIRY,
              12: MAIL_REPLY_REVIEW, 13: SCOPED_COMPANY_RESULTS, 14: GMAIL_ONLY, 15: MARKET_APPROXIMATIONS,
              16: PROTECTED_CREDENTIALS, 17: STATISTICS_SNAPSHOTS}

def migrate(connection):
    current = connection.execute('PRAGMA user_version').fetchone()[0]
    if current > max(MIGRATIONS):
        raise RuntimeError('База создана более новой версией. Обновите приложение.')
    for version, script in sorted(MIGRATIONS.items()):
        if version > current:
            try:
                connection.executescript('BEGIN IMMEDIATE;\n' + script + f'\nPRAGMA user_version={version};\nCOMMIT;')
            except Exception:
                connection.rollback()
                raise
