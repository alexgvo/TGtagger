-- TGtagger's local state, version 2. Telegram ids are globally signed.
CREATE TABLE chats (
    chat_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('private', 'channel')),
    label TEXT,
    handle TEXT,
    reachable INTEGER NOT NULL CHECK (reachable IN (0, 1)),
    summaries INTEGER NOT NULL CHECK (summaries IN (0, 1)),
    registered_at TEXT NOT NULL CHECK (julianday(registered_at) IS NOT NULL),
    owner_id INTEGER REFERENCES chats(chat_id),
    connected_at TEXT CHECK (connected_at IS NULL OR julianday(connected_at) IS NOT NULL),
    CHECK ((kind = 'private' AND chat_id > 0 AND owner_id IS NULL)
           OR (kind = 'channel' AND chat_id < 0 AND (owner_id IS NULL OR owner_id > 0))),
    CHECK ((owner_id IS NULL) = (connected_at IS NULL))
) STRICT;
CREATE INDEX chats_owner ON chats(owner_id) WHERE owner_id IS NOT NULL;

CREATE TABLE user_languages (
    user_id INTEGER PRIMARY KEY REFERENCES chats(chat_id),
    language TEXT NOT NULL CHECK (language IN ('en','ru'))
) STRICT;

CREATE TABLE tag_vocabulary (
    position INTEGER PRIMARY KEY CHECK (position >= 0 AND position < 100),
    hashtag TEXT NOT NULL CHECK (substr(hashtag, 1, 1) = '#' AND length(hashtag) > 1),
    normalized TEXT NOT NULL UNIQUE
) STRICT;

-- Archive previews may be repeated intentionally. Historical repeated live requests
-- retain their original accounting, but never defeat normal message deduplication.
CREATE TABLE request_ledger (
    reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES chats(chat_id),
    message_id INTEGER NOT NULL CHECK (message_id > 0),
    request_kind TEXT NOT NULL CHECK (request_kind IN ('private', 'post', 'archive')),
    occurred_at TEXT NOT NULL CHECK (julianday(occurred_at) IS NOT NULL),
    quota_day TEXT GENERATED ALWAYS AS (date(occurred_at)) STORED NOT NULL,
    historical_repeat INTEGER NOT NULL DEFAULT 0 CHECK (historical_repeat IN (0, 1)),
    CHECK ((chat_id > 0 AND request_kind = 'private') OR (chat_id < 0 AND request_kind IN ('post', 'archive'))),
    CHECK (request_kind <> 'archive' OR historical_repeat = 0)
) STRICT;
CREATE UNIQUE INDEX one_live_request_per_message ON request_ledger(chat_id, message_id)
    WHERE request_kind <> 'archive' AND historical_repeat = 0;
CREATE INDEX request_quota ON request_ledger(chat_id, quota_day);
CREATE INDEX request_message_lookup ON request_ledger(chat_id, message_id, request_kind);

CREATE TABLE provider_events (
    event_id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL CHECK (length(provider) > 0),
    occurred_at TEXT NOT NULL CHECK (julianday(occurred_at) IS NOT NULL)
) STRICT;

CREATE TABLE metric_preferences (
    preference_id INTEGER PRIMARY KEY,
    metric TEXT NOT NULL UNIQUE CHECK (length(metric) > 0),
    visible INTEGER NOT NULL CHECK (visible IN (0, 1)),
    created_at TEXT NOT NULL CHECK (julianday(created_at) IS NOT NULL)
) STRICT;
