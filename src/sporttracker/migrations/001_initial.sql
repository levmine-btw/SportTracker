CREATE TABLE sources (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'web',
    sports TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','candidate','disabled','removed')),
    local_ai INTEGER NOT NULL DEFAULT 0 CHECK(local_ai IN (0,1)),
    first_seen TEXT NOT NULL,
    last_ok TEXT,
    last_checked TEXT,
    failures INTEGER NOT NULL DEFAULT 0,
    score INTEGER NOT NULL DEFAULT 0,
    revisit_after TEXT
);
CREATE INDEX sources_due ON sources(state, revisit_after, last_checked);

CREATE TABLE posts (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id),
    external_id TEXT,
    url TEXT NOT NULL UNIQUE,
    published_at TEXT,
    first_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX posts_external_id ON posts(source_id, external_id) WHERE external_id IS NOT NULL;
CREATE TABLE post_versions (
    id INTEGER PRIMARY KEY,
    post_id INTEGER NOT NULL REFERENCES posts(id),
    hash TEXT NOT NULL,
    text TEXT NOT NULL,
    attribution TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX versions_post ON post_versions(post_id, id DESC);

CREATE TABLE competitions (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    start_date TEXT,
    city TEXT,
    organizer TEXT,
    status TEXT,
    eligibility TEXT NOT NULL,
    registration_deadline TEXT,
    details TEXT NOT NULL,
    authority INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX competitions_feed ON competitions(sport, start_date, status);
CREATE INDEX competitions_match ON competitions(sport, start_date, title_key, city);

CREATE TABLE competition_sources (
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    post_id INTEGER NOT NULL REFERENCES posts(id),
    event_key TEXT NOT NULL,
    version_id INTEGER NOT NULL REFERENCES post_versions(id),
    PRIMARY KEY (competition_id, post_id, event_key),
    UNIQUE(post_id, event_key)
);
CREATE TABLE competition_updates (
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    revision INTEGER NOT NULL,
    details_before TEXT NOT NULL,
    details_after TEXT NOT NULL,
    version_id INTEGER NOT NULL REFERENCES post_versions(id),
    changed_at TEXT NOT NULL,
    PRIMARY KEY (competition_id, revision)
);
CREATE TABLE competition_conflicts (
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    version_id INTEGER NOT NULL REFERENCES post_versions(id),
    details TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (competition_id, version_id)
);

CREATE TABLE scan_requests (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('auto','manual')),
    request_key TEXT NOT NULL UNIQUE,
    requested_at TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0 CHECK(done IN (0,1))
);
CREATE INDEX scan_pending ON scan_requests(kind, done, id);
CREATE TABLE scan_history (
    id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL REFERENCES scan_requests(id),
    kind TEXT NOT NULL CHECK(kind IN ('auto','manual')),
    scan_day TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending','running','success','partial_success','failed','interrupted')),
    counters TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX success_per_day ON scan_history(scan_day) WHERE kind='auto' AND status='success';
CREATE INDEX scans_request ON scan_history(request_id, id);
CREATE TABLE scan_tasks (
    request_id INTEGER NOT NULL REFERENCES scan_requests(id),
    task_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('success','failed','partial_success')),
    cursor TEXT,
    error TEXT,
    counters TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(request_id, task_key)
);
CREATE TABLE scan_task_history (
    run_id INTEGER NOT NULL REFERENCES scan_history(id),
    task_key TEXT NOT NULL,
    state TEXT NOT NULL,
    error TEXT,
    counters TEXT NOT NULL,
    PRIMARY KEY(run_id, task_key)
);
CREATE TABLE search_queries (
    query TEXT NOT NULL,
    backend TEXT NOT NULL,
    last_run TEXT NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(query, backend)
);

CREATE TABLE analysis_cache (
    key TEXT PRIMARY KEY,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE analysis_queue (
    version_id INTEGER PRIMARY KEY REFERENCES post_versions(id),
    attempted_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK(state IN ('pending','done','exhausted'))
);

CREATE TABLE owners (
    user_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL
);
CREATE TABLE favorites (
    user_id INTEGER NOT NULL,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    PRIMARY KEY (user_id, competition_id)
);
CREATE TABLE ignored (
    user_id INTEGER NOT NULL,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    PRIMARY KEY(user_id, competition_id)
);
CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE reminders (
    user_id INTEGER NOT NULL,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    deadline TEXT NOT NULL,
    due_at TEXT NOT NULL,
    queued INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, competition_id)
);
CREATE INDEX reminders_due ON reminders(queued, due_at);
CREATE TABLE notifications (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    kind TEXT NOT NULL CHECK(kind IN ('new','update','reminder')),
    dedupe_key TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sending','sent','uncertain','expired','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at TEXT NOT NULL,
    expires_at TEXT,
    claimed_at TEXT,
    sent_at TEXT,
    telegram_message_id INTEGER,
    error TEXT
);
CREATE INDEX notifications_due ON notifications(status, available_at);
