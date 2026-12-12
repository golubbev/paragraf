from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

DDL = """
CREATE TABLE groups (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, source TEXT);
CREATE TABLE users (id INTEGER PRIMARY KEY, group_id INTEGER REFERENCES groups(id), timezone TEXT NOT NULL, consent INTEGER NOT NULL DEFAULT 0, settings TEXT NOT NULL DEFAULT '{}');
CREATE TABLE invites (digest TEXT PRIMARY KEY, group_id INTEGER REFERENCES groups(id), expires INTEGER NOT NULL, used_by INTEGER REFERENCES users(id) ON DELETE CASCADE);
CREATE TABLE disciplines (id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id), name TEXT NOT NULL, UNIQUE(group_id,name));
CREATE TABLE schedule_versions (id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id), stamp INTEGER NOT NULL, label TEXT NOT NULL, digest TEXT NOT NULL);
CREATE TABLE lessons (id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id), version_id INTEGER NOT NULL REFERENCES schedule_versions(id), slot TEXT NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL, number INTEGER NOT NULL, subject TEXT NOT NULL, teacher TEXT NOT NULL DEFAULT '', room TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'normal', UNIQUE(group_id,slot));
CREATE INDEX lessons_group_date ON lessons(group_id,starts);
CREATE TABLE schedule_overrides (group_id INTEGER NOT NULL REFERENCES groups(id), slot TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(group_id,slot));
CREATE TABLE homework (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, subject TEXT NOT NULL, body TEXT NOT NULL, due INTEGER, kind TEXT NOT NULL DEFAULT 'ДЗ', status TEXT NOT NULL DEFAULT 'new');
CREATE INDEX homework_due ON homework(user_id,status,due);
CREATE TABLE events (id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id), external_id TEXT, title TEXT NOT NULL, starts INTEGER NOT NULL, UNIQUE(group_id,external_id));
CREATE TABLE materials (id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, group_id INTEGER REFERENCES groups(id), subject TEXT NOT NULL, title TEXT NOT NULL, CHECK((user_id IS NULL) != (group_id IS NULL)));
CREATE TABLE material_chunks (id INTEGER PRIMARY KEY, material_id INTEGER NOT NULL REFERENCES materials(id) ON DELETE CASCADE, location TEXT NOT NULL, body TEXT NOT NULL);
CREATE VIRTUAL TABLE material_fts USING fts5(body, subject, tokenize='unicode61');
CREATE TABLE cards (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, subject TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL, due INTEGER NOT NULL, repetitions INTEGER NOT NULL DEFAULT 0, interval_days INTEGER NOT NULL DEFAULT 0, ease REAL NOT NULL DEFAULT 2.5);
CREATE INDEX cards_due ON cards(user_id,due);
CREATE TABLE card_reviews (id INTEGER PRIMARY KEY, card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE, stamp INTEGER NOT NULL, rating INTEGER NOT NULL);
CREATE TABLE quizzes (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, subject TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE quiz_attempts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, quiz_id INTEGER REFERENCES quizzes(id) ON DELETE CASCADE, stamp INTEGER NOT NULL, correct INTEGER NOT NULL, total INTEGER NOT NULL);
CREATE TABLE ai_usage (scope TEXT NOT NULL, provider TEXT NOT NULL, day TEXT NOT NULL, tasks INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,provider,day));
CREATE TABLE ai_provider_state (provider TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0, until INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '');
CREATE TABLE ai_cache (key TEXT PRIMARY KEY, scope TEXT NOT NULL, payload TEXT NOT NULL, stamp INTEGER NOT NULL);
CREATE INDEX ai_cache_scope ON ai_cache(scope);
CREATE TABLE ui_state (user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, payload TEXT NOT NULL);
CREATE TABLE jobs (id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, kind TEXT NOT NULL, due INTEGER NOT NULL, key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL);
CREATE INDEX jobs_due ON jobs(due);
CREATE TABLE outbox (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, due INTEGER NOT NULL, expires INTEGER NOT NULL, key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
CREATE INDEX outbox_due ON outbox(status,due);
CREATE TABLE render_cache (key TEXT PRIMARY KEY, file_id TEXT NOT NULL, stamp INTEGER NOT NULL);
CREATE TABLE feedback (id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, stamp INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE audit_events (id INTEGER PRIMARY KEY, stamp INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE exam_tickets (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, subject TEXT NOT NULL, title TEXT NOT NULL, questions TEXT NOT NULL)
"""


def upgrade():
    for statement in DDL.split(";"):
        op.execute(statement.strip())


def downgrade():
    for table in (
        "exam_tickets", "audit_events", "feedback", "render_cache", "outbox", "jobs", "ui_state",
        "ai_cache", "ai_provider_state", "ai_usage", "quiz_attempts", "quizzes", "card_reviews",
        "cards", "material_fts", "material_chunks", "materials", "events", "homework",
        "schedule_overrides", "lessons", "schedule_versions", "disciplines", "invites", "users", "groups",
    ):
        op.execute(f"DROP TABLE {table}")
