-- Persisted cluster webhook rows in the legacy layout, before protocol version 1.
CREATE TABLE state_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE resource (
    kind TEXT, app TEXT NOT NULL DEFAULT '', name TEXT, spec TEXT NOT NULL,
    generation INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, app, name)
);
CREATE TABLE webhook_cursor (webhook TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE event (seq INTEGER PRIMARY KEY, type TEXT NOT NULL, ts INTEGER NOT NULL, data TEXT NOT NULL);
CREATE TABLE applied (id INTEGER PRIMARY KEY CHECK (id = 1), log_idx INTEGER NOT NULL);
INSERT INTO state_meta VALUES ('event_seq', 3), ('event_floor', 2), ('resource_version', 5);
INSERT INTO applied VALUES (1, 41);
INSERT INTO resource VALUES
    ('webhook', '', 'legacy', '{"name":"legacy","url":"http://127.0.0.1:8000/events","events":["pod.*"],"scope":"cluster"}', 1, 4),
    ('webhook', '', 'missing', '{"name":"missing","url":"http://127.0.0.1:8001/events","events":["*"],"scope":"cluster"}', 1, 5);
INSERT INTO webhook_cursor VALUES ('legacy', 2);
INSERT INTO event VALUES (2,'pod.ready',200,'{}'), (3,'pod.custom',300,'{}');
