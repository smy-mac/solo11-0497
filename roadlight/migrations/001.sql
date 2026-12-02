BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL, object_id TEXT NOT NULL, effective TEXT NOT NULL,
    version INTEGER NOT NULL, digest TEXT NOT NULL, raw TEXT NOT NULL, receipt TEXT,
    UNIQUE(kind, object_id, version)
);
CREATE TABLE IF NOT EXISTS records (
    domain TEXT NOT NULL, object_id TEXT NOT NULL, effective TEXT NOT NULL,
    seq INTEGER NOT NULL REFERENCES events(seq), payload TEXT NOT NULL,
    PRIMARY KEY(domain, object_id, effective, seq)
);
CREATE INDEX IF NOT EXISTS record_time ON records(domain, effective, seq);
CREATE TABLE IF NOT EXISTS dependencies (
    seq INTEGER NOT NULL REFERENCES events(seq), effective TEXT NOT NULL,
    source TEXT NOT NULL, target TEXT NOT NULL, relation TEXT NOT NULL,
    PRIMARY KEY(seq, effective, source, target, relation)
);
CREATE INDEX IF NOT EXISTS forward_dependencies ON dependencies(source, relation, effective, seq);
PRAGMA user_version=1;
COMMIT;
