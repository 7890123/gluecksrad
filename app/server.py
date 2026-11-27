"""Glücksrad v2 für Schulklassen – Webserver ohne externe Abhängigkeiten.

Persistenz: SQLite-Datenbank (Standard-SQL) unter DATA_DIR/gluecksrad.db.
Ein vorhandenes data.json aus v1 wird beim ersten Start automatisch übernommen.
"""
import base64
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_FILE = DATA_DIR / "gluecksrad.db"
STATIC_DIR = Path(__file__).parent / "static"
PORT = int(os.environ.get("PORT", "8080"))

REMOVE_AT = 70   # >= 70 %  -> ein Eintrag wird aus dem Rad entfernt
KEEP_AT = 50     # 50–69 %  -> bleibt; < 50 % -> zusätzlicher Eintrag an zufälliger Position
DAY_OUT_REASONS = ("drawn", "absent", "other")   # heute dran gewesen · abwesend · außerhalb des Rads dran
PAUSE_DAYS = 20       # letzter Eintrag mit >= 70 % entfernt -> 20 Tage Pause, danach wieder 1x im Rad
PAUSE_HOUR = 5        # … und zwar ab 5 Uhr früh (Ortszeit)
# Nikolaus-Überraschung: ab diesem Tag bringt der Nikolaus beim ersten Drehen in jedem Fach neue Regeln
# (+1 Joker für alle, Pause höchstens NIKOLAUS_PAUSE Tage) – einmalig pro Fach
NIKOLAUS_DAY = os.environ.get("NIKOLAUS_DAY", "2026-12-10")
NIKOLAUS_PAUSE = 13
LOCAL_TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Vienna"))
TURBO_REMOVE_AT = 90   # Turbo: >= 90 % -> ein Eintrag weniger
TURBO_ADD_BELOW = 30   # Turbo: < 30 % -> zusätzlicher Eintrag
QUESTION_OK_AT = 50    # ab 50 % zählt die Frage als richtig beantwortet
QUESTION_DONE = 3      # nach 3 richtigen Antworten fliegt die Frage aus dem Pool

LOCK = threading.Lock()
RNG = random.SystemRandom()

SCHEMA = """
CREATE TABLE IF NOT EXISTS classes (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS students (
    id          TEXT PRIMARY KEY,
    class_id    TEXT NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    sort        INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pool_entries (
    class_id    TEXT NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    student_id  TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    PRIMARY KEY (class_id, position)
);
CREATE TABLE IF NOT EXISTS history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id    TEXT NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    ts          INTEGER NOT NULL,
    type        TEXT NOT NULL,
    student_id  TEXT,
    name        TEXT,
    score       INTEGER,
    outcome     TEXT
);
CREATE TABLE IF NOT EXISTS users (
    id          TEXT PRIMARY KEY,
    username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash     TEXT NOT NULL,
    role        TEXT NOT NULL DEFAULT 'teacher',
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS subjects (
    id          TEXT PRIMARY KEY,
    class_id    TEXT NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    sort        INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS subject_pool (
    subject_id  TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    student_id  TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    PRIMARY KEY (subject_id, position)
);
CREATE INDEX IF NOT EXISTS idx_subjects_class ON subjects(class_id);
CREATE TABLE IF NOT EXISTS class_members (
    class_id    TEXT NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    added_at    INTEGER NOT NULL,
    PRIMARY KEY (class_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_members_user ON class_members(user_id);
CREATE TABLE IF NOT EXISTS user_sounds (
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    mime        TEXT NOT NULL,
    data        BLOB NOT NULL,
    PRIMARY KEY (user_id, kind)
);
CREATE TABLE IF NOT EXISTS subject_pause (
    subject_id  TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    student_id  TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    until       INTEGER NOT NULL,
    PRIMARY KEY (subject_id, student_id)
);
CREATE TABLE IF NOT EXISTS subject_jokers (
    subject_id  TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    student_id  TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    jokers      INTEGER NOT NULL DEFAULT 0,
    joker_day   TEXT,                       -- JJJJ-MM-TT: Joker in diesem Fach an diesem Tag eingesetzt
    PRIMARY KEY (subject_id, student_id)
);
CREATE TABLE IF NOT EXISTS subject_day_out (
    subject_id  TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    student_id  TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    day         TEXT NOT NULL,              -- JJJJ-MM-TT (Ortszeit des Browsers)
    reason      TEXT NOT NULL,              -- drawn | absent | other
    PRIMARY KEY (subject_id, student_id)
);
CREATE TABLE IF NOT EXISTS subject_exempt (     -- freigestellt (z. B. Förderunterricht): nicht im Rad, bis auf Widerruf
    subject_id  TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    student_id  TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    since       INTEGER NOT NULL,
    PRIMARY KEY (subject_id, student_id)
);
CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id  TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    text        TEXT NOT NULL,
    sort        INTEGER NOT NULL,
    correct     INTEGER NOT NULL DEFAULT 0,
    done_at     INTEGER                     -- gesetzt = 3x richtig beantwortet, nicht mehr im Pool
);
CREATE INDEX IF NOT EXISTS idx_questions_subject ON questions(subject_id, sort);
CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,           -- einmalige Datenkorrekturen u. Ä.
    value       TEXT
);
CREATE INDEX IF NOT EXISTS idx_students_class ON students(class_id);
CREATE INDEX IF NOT EXISTS idx_history_class ON history(class_id, id);
"""


def connect():
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    return con


def check_writable():
    """Prüft echte Schreibrechte (auch SELinux) und gibt statt eines Tracebacks eine klare Anleitung aus."""
    problems = []
    probe = DATA_DIR / ".schreibtest"
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        problems.append(f"Ordner {DATA_DIR}: {e.strerror}")
    for f in (DB_FILE, DB_FILE.with_name(DB_FILE.name + "-wal"), DB_FILE.with_name(DB_FILE.name + "-shm")):
        if f.exists():
            try:
                with open(f, "r+b"):
                    pass
            except OSError as e:
                problems.append(f"Datei {f}: {e.strerror}")
    if problems:
        print("=" * 70, flush=True)
        print("FEHLER: Der Container darf die Datenbank nicht beschreiben.", flush=True)
        for p in problems:
            print("  - " + p, flush=True)
        print(f"Container-Benutzer: uid={os.getuid()} gid={os.getgid()}", flush=True)
        print("Lösungen am Host (im Ordner mit docker-compose.yml):", flush=True)
        print(f"  1) sudo chown -R {os.getuid()}:{os.getgid()} data", flush=True)
        print("  2) Bei SELinux (Fedora/RHEL): in docker-compose.yml  ./data:/data:Z  verwenden", flush=True)
        print("     oder einmalig:  sudo chcon -R -t container_file_t data", flush=True)
        print("  danach: docker compose up -d --build", flush=True)
        print("=" * 70, flush=True)
        time.sleep(30)   # verhindert eine schnelle Neustart-Schleife
        raise SystemExit(1)


def init_db():
    check_writable()
    con = connect()
    try:
        with con:
            con.executescript(SCHEMA)
            cols = [r[1] for r in con.execute("PRAGMA table_info(classes)")]
            if "owner_id" not in cols:
                con.execute("ALTER TABLE classes ADD COLUMN owner_id TEXT REFERENCES users(id) ON DELETE SET NULL")
            ucols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
            if "settings" not in ucols:
                con.execute("ALTER TABLE users ADD COLUMN settings TEXT")
            scols = [r[1] for r in con.execute("PRAGMA table_info(students)")]
            if "jokers" not in scols:
                con.execute("ALTER TABLE students ADD COLUMN jokers INTEGER NOT NULL DEFAULT 0")
            if "joker_day" not in scols:
                con.execute("ALTER TABLE students ADD COLUMN joker_day TEXT")   # JJJJ-MM-TT: Joker gilt an diesem Tag
            hcols = [r[1] for r in con.execute("PRAGMA table_info(history)")]
            if "subject_id" not in hcols:
                con.execute("ALTER TABLE history ADD COLUMN subject_id TEXT")
            if "note" not in hcols:
                con.execute("ALTER TABLE history ADD COLUMN note TEXT")
            if "rated_by" not in hcols:
                con.execute("ALTER TABLE history ADD COLUMN rated_by TEXT")
            if "question" not in hcols:
                con.execute("ALTER TABLE history ADD COLUMN question TEXT")
            fcols = [r[1] for r in con.execute("PRAGMA table_info(subjects)")]
            if "turbo_last" not in fcols:
                con.execute("ALTER TABLE subjects ADD COLUMN turbo_last INTEGER")   # sort der zuletzt gestellten Frage
            if "normal_last" not in fcols:
                con.execute("ALTER TABLE subjects ADD COLUMN normal_last INTEGER")  # dasselbe für (2P)/(3P)-Fragen im normalen Modus
            if "q_random" not in fcols:
                con.execute("ALTER TABLE subjects ADD COLUMN q_random INTEGER NOT NULL DEFAULT 0")  # Fragen zufällig statt der Reihe nach
            if "pause_days" not in fcols:
                con.execute("ALTER TABLE subjects ADD COLUMN pause_days INTEGER")  # Dauer des Aussetzens, NULL = PAUSE_DAYS
            if "nikolaus" not in fcols:
                con.execute("ALTER TABLE subjects ADD COLUMN nikolaus INTEGER")  # Zeitpunkt der Nikolaus-Überraschung
            qcols = [r[1] for r in con.execute("PRAGMA table_info(questions)")]
            if "asked_day" not in qcols:
                con.execute("ALTER TABLE questions ADD COLUMN asked_day TEXT")   # zuletzt gestellt (JJJJ-MM-TT) – pro Tag nur 1x
            migrate_v1(con)
            migrate_subjects(con)
            migrate_jokers(con)
            restore_unpaused(con)
            migrate_pauses(con)
            con.execute("DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),))
            # optional: Admin per Umgebungsvariablen anlegen
            au, ap = os.environ.get("ADMIN_USER"), os.environ.get("ADMIN_PASSWORD")
            if au and ap and not con.execute("SELECT 1 FROM users").fetchone():
                create_user(con, au, ap, "admin")
                print(f"Admin '{au}' aus Umgebungsvariablen angelegt", flush=True)
    finally:
        con.close()


def migrate_v1(con):
    legacy = DATA_DIR / "data.json"
    if not legacy.exists() or con.execute("SELECT COUNT(*) FROM classes").fetchone()[0]:
        return
    data = json.loads(legacy.read_text(encoding="utf-8"))
    for c in data.get("classes", []):
        con.execute("INSERT INTO classes (id, name, created_at) VALUES (?,?,?)", (c["id"], c["name"], int(time.time())))
        for i, s in enumerate(c.get("students", [])):
            con.execute("INSERT INTO students (id, class_id, name, sort) VALUES (?,?,?,?)", (s["id"], c["id"], s["name"], i))
        con.executemany("INSERT INTO pool_entries VALUES (?,?,?)",
                        [(c["id"], i, sid) for i, sid in enumerate(c.get("pool", []))])
        for h in reversed(c.get("history", [])):
            con.execute(
                "INSERT INTO history (class_id, ts, type, student_id, name, score, outcome) VALUES (?,?,?,?,?,?,?)",
                (c["id"], h.get("ts", 0), h.get("type", "rate"), h.get("studentId"), h.get("name"),
                 h.get("score"), h.get("outcome")))
    legacy.rename(legacy.with_suffix(".json.migrated"))
    print("data.json aus v1 in die Datenbank übernommen", flush=True)


def migrate_subjects(con):
    """Ab v2.2 gehört das Rad zu einem Fach. Klassen ohne Fach bekommen das Fach „Allgemein“."""
    for (cid,) in con.execute("SELECT id FROM classes WHERE id NOT IN (SELECT class_id FROM subjects)").fetchall():
        subj = new_id()
        con.execute("INSERT INTO subjects (id, class_id, name, sort, created_at) VALUES (?,?,?,?,?)", (subj, cid, "Allgemein", 0, int(time.time())))
        old = [r[0] for r in con.execute(
            "SELECT student_id FROM pool_entries WHERE class_id=? ORDER BY position", (cid,))]
        write_pool(con, subj, old)
        con.execute("UPDATE history SET subject_id=? WHERE class_id=? AND subject_id IS NULL", (subj, cid))
        con.execute("DELETE FROM pool_entries WHERE class_id=?", (cid,))


def migrate_jokers(con):
    """Joker galten zuerst pro Klasse (students.jokers) – jetzt pro Fach: Bestand in jedes Fach der Klasse übernehmen."""
    rows = con.execute("""SELECT s.id, s.class_id, s.jokers, s.joker_day FROM students s
                          WHERE s.jokers > 0 OR s.joker_day IS NOT NULL""").fetchall()
    for sid, cid, n, day in rows:
        for (subj,) in con.execute("SELECT id FROM subjects WHERE class_id=?", (cid,)).fetchall():
            con.execute("""INSERT INTO subject_jokers VALUES (?,?,?,?) ON CONFLICT(subject_id, student_id)
                           DO UPDATE SET jokers=jokers+excluded.jokers""", (subj, sid, n, day))
    con.execute("UPDATE students SET jokers=0, joker_day=NULL WHERE jokers > 0 OR joker_day IS NOT NULL")


def pause_until(day=None, days=PAUSE_DAYS):
    """Ende der Pause: Tag der Ziehung + days (Standard PAUSE_DAYS), PAUSE_HOUR Uhr Ortszeit (als Unix-Zeit)."""
    try:
        d = date.fromisoformat(valid_day(day))
    except ApiError:
        d = datetime.now(LOCAL_TZ).date()
    return day_start(d + timedelta(days=days))


def subject_pause_days(con, subj):
    r = con.execute("SELECT pause_days FROM subjects WHERE id=?", (subj,)).fetchone()
    return (r and r[0]) or PAUSE_DAYS


def day_start(d):
    """Ab wann ein Tag zählt: PAUSE_HOUR Uhr Ortszeit (als Unix-Zeit)."""
    return int(datetime(d.year, d.month, d.day, PAUSE_HOUR, tzinfo=LOCAL_TZ).timestamp())


def migrate_pauses(con):
    """Einmalig: laufende Pausen von „3 Wochen ab Zeitpunkt der Ziehung“ auf „20 Tage, ab 5 Uhr früh“ umstellen."""
    if con.execute("SELECT 1 FROM meta WHERE key='pause_20d'").fetchone():
        return
    for subj, sid, until in con.execute("SELECT subject_id, student_id, until FROM subject_pause").fetchall():
        drawn = datetime.fromtimestamp(until - 21 * 86400, LOCAL_TZ).date().isoformat()
        con.execute("UPDATE subject_pause SET until=? WHERE subject_id=? AND student_id=?", (pause_until(drawn), subj, sid))
    con.execute("INSERT INTO meta VALUES ('pause_20d', ?)", (str(int(time.time())),))


def restore_unpaused(con):
    """Einmalig: Wer vor Einführung der Pause ganz aus dem Rad geflogen ist (0 Einträge, kein Pausen-Datum),
    kommt wieder genau einmal ins Rad – in jedem Fach der Klasse."""
    if con.execute("SELECT 1 FROM meta WHERE key='restore_unpaused'").fetchone():
        return
    n = 0
    for subj, cid in con.execute("SELECT id, class_id FROM subjects").fetchall():
        pool = read_pool(con, subj)
        paused = {r[0] for r in con.execute("SELECT student_id FROM subject_pause WHERE subject_id=?", (subj,))}
        missing = [r[0] for r in con.execute("SELECT id FROM students WHERE class_id=? ORDER BY sort", (cid,))
                   if r[0] not in pool and r[0] not in paused]
        for sid in missing:
            insert_random(pool, sid)
        if missing:
            write_pool(con, subj, pool)
            n += len(missing)
    con.execute("INSERT INTO meta VALUES ('restore_unpaused', ?)", (str(int(time.time())),))
    if n:
        print(f"{n} Schüler/innen ohne Pausen-Datum wieder ins Rad geholt", flush=True)


def add_jokers(con, where="", args=()):
    """+1 Joker für alle Schüler/innen in allen Fächern ihrer Klasse (optional eingeschränkt)."""
    return con.execute(f"""INSERT INTO subject_jokers (subject_id, student_id, jokers)
                           SELECT f.id, s.id, 1 FROM students s JOIN subjects f ON f.class_id=s.class_id WHERE 1=1 {where}
                           ON CONFLICT(subject_id, student_id) DO UPDATE SET jokers=jokers+1""", args).rowcount


# ---------------------------------------------------------------- Helpers ---
def new_id():
    return secrets.token_hex(5)


def clean_note(n):
    """Notiz: Zeilenumbrüche erlaubt, max. 500 Zeichen."""
    n = re.sub(r"[ \t]+", " ", str(n or "")).strip()
    n = re.sub(r"\n{3,}", "\n\n", n.replace("\r", ""))
    return n[:500]


def clean_question(q):
    return re.sub(r"\s+", " ", str(q or "")).strip()[:500]


def clean_name(n):
    return re.sub(r"\s+", " ", str(n or "")).strip()[:80]


def read_pool(con, subj):
    return [r[0] for r in con.execute(
        "SELECT student_id FROM subject_pool WHERE subject_id=? ORDER BY position", (subj,))]


def write_pool(con, subj, pool):
    con.execute("DELETE FROM subject_pool WHERE subject_id=?", (subj,))
    con.executemany("INSERT INTO subject_pool VALUES (?,?,?)",
                    [(subj, i, sid) for i, sid in enumerate(pool)])


def create_subject(con, cid, name):
    subj = new_id()
    sort = con.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM subjects WHERE class_id=?", (cid,)).fetchone()[0]
    con.execute("INSERT INTO subjects (id, class_id, name, sort, created_at) VALUES (?,?,?,?,?)", (subj, cid, name, sort, int(time.time())))
    pool = [r[0] for r in con.execute("SELECT id FROM students WHERE class_id=?", (cid,))]
    RNG.shuffle(pool)
    write_pool(con, subj, pool)
    return subj


def insert_random(pool, sid):
    """Fügt sid an einer zufälligen Position ein – möglichst nicht direkt neben sich selbst."""
    n = len(pool)
    spots = list(range(n + 1))
    if n >= 3:
        good = [p for p in spots
                if pool[p - 1 if p > 0 else n - 1] != sid and pool[p % n] != sid]
        spots = good or spots
    pool.insert(RNG.choice(spots), sid)


def end_pauses(con, cid):
    """Abgelaufene Pausen: Schüler/in kommt wieder genau einmal ins Rad des Fachs."""
    due = con.execute("""SELECT p.subject_id, p.student_id FROM subject_pause p JOIN subjects s ON s.id=p.subject_id
                         WHERE s.class_id=? AND p.until<=?""", (cid, int(time.time()))).fetchall()
    for subj, sid in due:
        pool = read_pool(con, subj)
        if sid not in pool:
            insert_random(pool, sid)
            write_pool(con, subj, pool)
        con.execute("DELETE FROM subject_pause WHERE subject_id=? AND student_id=?", (subj, sid))


def valid_day(d):
    d = str(d or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        raise ApiError(400, "Ungültiges Datum")
    return d


def class_obj(con, cid, subj=None):
    c = con.execute("SELECT * FROM classes WHERE id=?", (cid,)).fetchone()
    if not c:
        raise ApiError(404, "Klasse nicht gefunden")
    end_pauses(con, cid)
    subjects = [{"id": r["id"], "name": r["name"], "pool": r["pool"]} for r in con.execute("""
        SELECT s.id, s.name, (SELECT COUNT(*) FROM subject_pool p WHERE p.subject_id=s.id) AS pool
        FROM subjects s WHERE s.class_id=? ORDER BY s.sort, s.name""", (cid,))]
    if not subjects:
        create_subject(con, cid, "Allgemein")
        return class_obj(con, cid)
    if subj not in {x["id"] for x in subjects}:
        subj = subjects[0]["id"]
    students = [{"id": r["id"], "name": r["name"], "jokers": r["jokers"] or 0, "jokerDay": r["joker_day"] or ""}
                for r in con.execute("""
        SELECT s.id, s.name, j.jokers, j.joker_day FROM students s
        LEFT JOIN subject_jokers j ON j.student_id=s.id AND j.subject_id=?
        WHERE s.class_id=? ORDER BY s.sort, s.name""", (subj, cid))]
    history = [{"id": r["id"], "ts": r["ts"], "type": r["type"], "studentId": r["student_id"], "name": r["name"],
                "score": r["score"], "outcome": r["outcome"], "note": r["note"] or "", "by": r["rated_by"] or "",
                "question": r["question"] or ""}
               for r in con.execute("SELECT * FROM history WHERE subject_id=? ORDER BY id DESC LIMIT 1000", (subj,))]
    pauses = {r[0]: r[1] for r in con.execute("SELECT student_id, until FROM subject_pause WHERE subject_id=?", (subj,))}
    day_out = {r[0]: {"day": r[1], "reason": r[2]} for r in con.execute(
        "SELECT student_id, day, reason FROM subject_day_out WHERE subject_id=?", (subj,))}
    exempt = {r[0]: r[1] for r in con.execute("SELECT student_id, since FROM subject_exempt WHERE subject_id=?", (subj,))}
    questions = [{"id": r["id"], "text": r["text"], "sort": r["sort"], "correct": r["correct"], "done": r["done_at"],
                  "askedDay": r["asked_day"] or ""}
                 for r in con.execute("SELECT * FROM questions WHERE subject_id=? ORDER BY sort", (subj,))]
    turbo_last, normal_last, q_random, pause_days, nikolaus = con.execute(
        "SELECT turbo_last, normal_last, q_random, pause_days, nikolaus FROM subjects WHERE id=?", (subj,)).fetchone()
    return {"id": c["id"], "name": c["name"], "students": students, "subjects": subjects,
            "subject": subj, "pool": read_pool(con, subj), "pauses": pauses, "dayOut": day_out, "exempt": exempt, "history": history,
            "questions": questions, "turboLast": -1 if turbo_last is None else turbo_last,
            "normalLast": -1 if normal_last is None else normal_last, "qRandom": bool(q_random),
            "pauseDays": pause_days or PAUSE_DAYS,
            "nikolaus": not nikolaus and datetime.now(LOCAL_TZ).date().isoformat() >= NIKOLAUS_DAY}


def get_student(con, cid, sid):
    r = con.execute("SELECT id, name FROM students WHERE id=? AND class_id=?", (sid, cid)).fetchone()
    if not r:
        raise ApiError(404, "Schüler/in nicht gefunden")
    return r


def outcome_for(score, turbo=False):
    if turbo:
        return "removed" if score >= TURBO_REMOVE_AT else "kept" if score >= TURBO_ADD_BELOW else "added"
    if score >= REMOVE_AT:
        return "removed"
    if score >= KEEP_AT:
        return "kept"
    return "added"


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status
        self.msg = msg


# ------------------------------------------------------------ Benutzer ---
SOUND_KINDS = ("tick", "win")
TICK_PRESETS = ("ratchet", "wood", "show", "soft", "custom")
WIN_PRESETS = ("fanfare", "ding", "applause", "none", "custom")
MAX_SOUND = 2 * 1024 * 1024


class RawResponse:
    def __init__(self, data, ctype):
        self.data, self.ctype = data, ctype

SESSION_DAYS = 14
PBKDF2_ITER = 240_000
FAILED = {}  # ip -> (anzahl, zeitpunkt) für einfache Bremse bei Fehlversuchen


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), PBKDF2_ITER).hex()
    return f"pbkdf2_sha256${PBKDF2_ITER}${salt}${h}"


def check_pw(pw, stored):
    try:
        _, it, salt, h = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), int(it)).hex()
        return hmac.compare_digest(calc, h)
    except ValueError:
        return False


def valid_username(u):
    u = str(u or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._@-]{3,40}", u):
        raise ApiError(400, "Benutzername: 3–40 Zeichen (Buchstaben, Ziffern, . _ - @)")
    return u


def valid_password(p):
    p = str(p or "")
    if len(p) < 8:
        raise ApiError(400, "Passwort muss mindestens 8 Zeichen haben")
    return p


def create_user(con, username, password, role="teacher"):
    username, password = valid_username(username), valid_password(password)
    if role not in ("admin", "teacher"):
        raise ApiError(400, "Ungültige Rolle")
    if con.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
        raise ApiError(400, "Benutzername ist bereits vergeben")
    uid = new_id()
    con.execute("INSERT INTO users (id, username, pw_hash, role, created_at) VALUES (?,?,?,?,?)",
                (uid, username, hash_pw(password), role, int(time.time())))
    # Klassen ohne Besitzer (z. B. aus v1) übernimmt der erste Benutzer
    con.execute("UPDATE classes SET owner_id=? WHERE owner_id IS NULL", (uid,))
    return uid


def user_public(r):
    return {"id": r["id"], "username": r["username"], "role": r["role"]}


def new_session(con, uid):
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO sessions VALUES (?,?,?)", (token, uid, int(time.time()) + SESSION_DAYS * 86400))
    return token


def session_user(con, token):
    if not token:
        return None
    return con.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
                          WHERE s.token=? AND s.expires_at>?""", (token, int(time.time()))).fetchone()


def throttle(ip):
    n, t = FAILED.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 60:
        raise ApiError(429, "Zu viele Fehlversuche – bitte 1 Minute warten")


def auth_route(con, method, parts, body, ctx):
    user = ctx["user"]
    if parts == ["auth", "status"] and method == "GET":
        no_users = not con.execute("SELECT 1 FROM users").fetchone()
        return {"setup": no_users, "user": user_public(user) if user else None}

    if parts == ["auth", "setup"] and method == "POST":
        if con.execute("SELECT 1 FROM users").fetchone():
            raise ApiError(403, "Einrichtung bereits abgeschlossen")
        uid = create_user(con, body.get("username"), body.get("password"), "admin")
        ctx["set_cookie"] = new_session(con, uid)
        return {"user": user_public(con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())}

    if parts == ["auth", "login"] and method == "POST":
        ip = ctx["ip"]
        throttle(ip)
        r = con.execute("SELECT * FROM users WHERE username=?", (str(body.get("username", "")).strip(),)).fetchone()
        if not r or not check_pw(str(body.get("password", "")), r["pw_hash"]):
            n, _ = FAILED.get(ip, (0, 0))
            FAILED[ip] = (n + 1, time.time())
            time.sleep(0.6)
            raise ApiError(401, "Benutzername oder Passwort falsch")
        FAILED.pop(ip, None)
        ctx["set_cookie"] = new_session(con, r["id"])
        return {"user": user_public(r)}

    if parts == ["auth", "logout"] and method == "POST":
        if ctx["token"]:
            con.execute("DELETE FROM sessions WHERE token=?", (ctx["token"],))
        ctx["set_cookie"] = ""
        return {"ok": True}

    if not user:
        raise ApiError(401, "Bitte anmelden")

    if parts == ["auth", "password"] and method == "POST":
        if not check_pw(str(body.get("old", "")), user["pw_hash"]):
            raise ApiError(400, "Aktuelles Passwort ist falsch")
        con.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_pw(valid_password(body.get("new"))), user["id"]))
        con.execute("DELETE FROM sessions WHERE user_id=? AND token<>?", (user["id"], ctx["token"]))
        return {"ok": True}

    if parts and parts[0] == "me":
        if parts == ["me", "settings"]:
            if method == "GET":
                st = json.loads(user["settings"] or "{}")
                kinds = {r[0] for r in con.execute("SELECT kind FROM user_sounds WHERE user_id=?", (user["id"],))}
                return {"settings": st, "sounds": {k: k in kinds for k in SOUND_KINDS}}
            if method == "PUT":
                st = json.loads(user["settings"] or "{}")       # nur übergebene Felder ändern
                if body.get("tick") in TICK_PRESETS: st["tick"] = body["tick"]
                if body.get("win") in WIN_PRESETS: st["win"] = body["win"]
                if "roll" in body: st["roll"] = bool(body["roll"])
                if "volume" in body:
                    try:
                        st["volume"] = max(0.0, min(1.0, float(body["volume"])))
                    except (TypeError, ValueError):
                        pass
                if body.get("season") in ("none", "halloween", "christmas", "easter"): st["season"] = body["season"]
                con.execute("UPDATE users SET settings=? WHERE id=?", (json.dumps(st), user["id"]))
                return {"settings": st}
        if len(parts) == 3 and parts[1] == "sounds" and parts[2] in SOUND_KINDS:
            kind = parts[2]
            if method == "GET":
                r = con.execute("SELECT mime, data FROM user_sounds WHERE user_id=? AND kind=?", (user["id"], kind)).fetchone()
                if not r:
                    raise ApiError(404, "Kein eigener Sound")
                return RawResponse(bytes(r["data"]), r["mime"])
            if method == "PUT":
                mime = str(body.get("mime") or "")
                if not mime.startswith("audio/"):
                    raise ApiError(400, "Bitte eine Audiodatei wählen (mp3, wav, ogg, m4a …)")
                try:
                    data = base64.b64decode(body.get("data") or "", validate=True)
                except (ValueError, TypeError):
                    raise ApiError(400, "Datei konnte nicht gelesen werden")
                if not data or len(data) > MAX_SOUND:
                    raise ApiError(400, "Datei zu groß (max. 2 MB)")
                con.execute("INSERT OR REPLACE INTO user_sounds VALUES (?,?,?,?)", (user["id"], kind, mime[:60], data))
                return {"ok": True}
            if method == "DELETE":
                con.execute("DELETE FROM user_sounds WHERE user_id=? AND kind=?", (user["id"], kind))
                return {"ok": True}
        raise ApiError(404, "Unbekannte Route")

    if parts and parts[0] == "users":
        if user["role"] != "admin":
            raise ApiError(403, "Nur für Administrator/innen")
        if parts == ["users"] and method == "GET":
            return [dict(user_public(r), created_at=r["created_at"],
                         classes=con.execute("SELECT COUNT(*) FROM classes WHERE owner_id=?", (r["id"],)).fetchone()[0],
                         shared=con.execute("SELECT COUNT(*) FROM class_members WHERE user_id=?", (r["id"],)).fetchone()[0])
                    for r in con.execute("SELECT * FROM users ORDER BY username COLLATE NOCASE")]
        if parts == ["users"] and method == "POST":
            create_user(con, body.get("username"), body.get("password"), body.get("role", "teacher"))
            return {"ok": True}
        if len(parts) == 2:
            r = con.execute("SELECT * FROM users WHERE id=?", (parts[1],)).fetchone()
            if not r:
                raise ApiError(404, "Benutzer nicht gefunden")
            admins = con.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]
            if method == "PUT":
                if body.get("password"):
                    con.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_pw(valid_password(body["password"])), r["id"]))
                    con.execute("DELETE FROM sessions WHERE user_id=?", (r["id"],))
                role = body.get("role")
                if role in ("admin", "teacher") and role != r["role"]:
                    if r["role"] == "admin" and admins <= 1:
                        raise ApiError(400, "Es muss mindestens eine/n Administrator/in geben")
                    con.execute("UPDATE users SET role=? WHERE id=?", (role, r["id"]))
                return {"ok": True}
            if method == "DELETE":
                if r["id"] == user["id"]:
                    raise ApiError(400, "Du kannst dich nicht selbst löschen")
                if r["role"] == "admin" and admins <= 1:
                    raise ApiError(400, "Es muss mindestens eine/n Administrator/in geben")
                # geteilte Klassen gehen an die erste Team-Lehrkraft über, der Rest wird gelöscht
                for (kid,) in con.execute("SELECT id FROM classes WHERE owner_id=?", (r["id"],)).fetchall():
                    heir = con.execute("""SELECT user_id FROM class_members WHERE class_id=? AND user_id<>?
                                          ORDER BY added_at LIMIT 1""", (kid, r["id"])).fetchone()
                    if heir:
                        con.execute("UPDATE classes SET owner_id=? WHERE id=?", (heir[0], kid))
                        con.execute("DELETE FROM class_members WHERE class_id=? AND user_id=?", (kid, heir[0]))
                    else:
                        con.execute("DELETE FROM classes WHERE id=?", (kid,))
                con.execute("DELETE FROM users WHERE id=?", (r["id"],))
                return {"ok": True}
    return None


# ------------------------------------------------------------------ Routes ---
def handle_api(method, parts, body, ctx):
    with LOCK:
        con = connect()
        try:
            with con:
                ctx["user"] = session_user(con, ctx["token"])
                res = auth_route(con, method, parts, body, ctx)
                if res is not None:
                    return res
                res = route(con, method, parts, body, ctx["user"])
                if isinstance(res, dict) and "subjects" in res and "students" in res:
                    res.update(sharing_info(con, res["id"], ctx["user"]["id"]))
                return res
        finally:
            con.close()


def can_access(con, cid, uid):
    return con.execute("""SELECT 1 FROM classes WHERE id=? AND (owner_id=?
                          OR id IN (SELECT class_id FROM class_members WHERE user_id=?))""", (cid, uid, uid)).fetchone()


def sharing_info(con, cid, uid):
    o = con.execute("SELECT u.id, u.username FROM classes c JOIN users u ON u.id=c.owner_id WHERE c.id=?", (cid,)).fetchone()
    members = [{"id": r["id"], "username": r["username"]} for r in con.execute("""
        SELECT u.id, u.username FROM class_members m JOIN users u ON u.id=m.user_id
        WHERE m.class_id=? ORDER BY u.username COLLATE NOCASE""", (cid,))]
    return {"owner": {"id": o["id"], "username": o["username"]} if o else None,
            "members": members, "isOwner": bool(o and o["id"] == uid)}


def route(con, method, parts, body, user):
    uid = user["id"]
    if parts == ["teachers"] and method == "GET":
        # nur Namen – zum Auswählen beim Teilen
        return [{"id": r["id"], "username": r["username"]} for r in con.execute(
            "SELECT id, username FROM users WHERE id<>? ORDER BY username COLLATE NOCASE", (uid,))]

    if parts == ["jokers"] and method == "POST":
        # Admin: allen Schüler/innen in allen Klassen und Fächern einen Joker geben
        if user["role"] != "admin":
            raise ApiError(403, "Nur für Administrator/innen")
        add_jokers(con)
        return {"ok": True, "students": con.execute("SELECT COUNT(*) FROM students").fetchone()[0]}

    if parts == ["classes"]:
        if method == "GET":
            return [dict(r) for r in con.execute("""
                SELECT c.id, c.name,
                  (SELECT COUNT(*) FROM students s WHERE s.class_id=c.id) AS students,
                  (SELECT COUNT(*) FROM subjects f WHERE f.class_id=c.id) AS subjects,
                  (SELECT COUNT(*) FROM class_members m WHERE m.class_id=c.id) AS members,
                  c.owner_id = ? AS mine,
                  (SELECT username FROM users u WHERE u.id=c.owner_id) AS owner
                FROM classes c
                WHERE c.owner_id=? OR c.id IN (SELECT class_id FROM class_members WHERE user_id=?)
                ORDER BY c.name COLLATE NOCASE""", (uid, uid, uid))]
        if method == "POST":
            name = clean_name(body.get("name"))
            if not name:
                raise ApiError(400, "Name fehlt")
            cid = new_id()
            con.execute("INSERT INTO classes (id, name, created_at, owner_id) VALUES (?,?,?,?)",
                        (cid, name, int(time.time()), uid))
            subj = create_subject(con, cid, clean_name(body.get("subject")) or "Allgemein")
            return class_obj(con, cid, subj)

    if len(parts) < 2 or parts[0] != "classes":
        raise ApiError(404, "Unbekannte Route")

    cid, rest = parts[1], parts[2:]
    if not can_access(con, cid, uid):
        raise ApiError(404, "Klasse nicht gefunden")
    is_owner = bool(con.execute("SELECT 1 FROM classes WHERE id=? AND owner_id=?", (cid, uid)).fetchone())

    # ---- Teilen (Teamteaching)
    if parts[2:] == ["members"] and method == "POST":
        if not is_owner:
            raise ApiError(403, "Nur die Besitzerin / der Besitzer der Klasse kann sie teilen")
        other = con.execute("SELECT id, username FROM users WHERE id=? OR username=?",
                            (body.get("userId"), str(body.get("username") or ""))).fetchone()
        if not other:
            raise ApiError(404, "Lehrkraft nicht gefunden")
        if other["id"] == uid:
            raise ApiError(400, "Du bist bereits Besitzer/in dieser Klasse")
        con.execute("INSERT OR IGNORE INTO class_members VALUES (?,?,?)", (cid, other["id"], int(time.time())))
        return class_obj(con, cid, body.get("subject"))
    if len(parts) == 4 and parts[2] == "members" and method == "DELETE":
        target = parts[3]
        if not is_owner and target != uid:
            raise ApiError(403, "Nur die Besitzerin / der Besitzer kann andere entfernen")
        con.execute("DELETE FROM class_members WHERE class_id=? AND user_id=?", (cid, target))
        if target == uid:
            return {"ok": True, "left": True}
        return class_obj(con, cid, body.get("subject"))
    if parts[2:] == ["owner"] and method == "PUT":
        if not is_owner:
            raise ApiError(403, "Nur die Besitzerin / der Besitzer kann die Klasse übergeben")
        new_owner = body.get("userId")
        if not con.execute("SELECT 1 FROM class_members WHERE class_id=? AND user_id=?", (cid, new_owner)).fetchone():
            raise ApiError(400, "Die Klasse kann nur an eine Team-Lehrkraft übergeben werden")
        con.execute("UPDATE classes SET owner_id=? WHERE id=?", (new_owner, cid))
        con.execute("DELETE FROM class_members WHERE class_id=? AND user_id=?", (cid, new_owner))
        con.execute("INSERT OR IGNORE INTO class_members VALUES (?,?,?)", (cid, uid, int(time.time())))
        return class_obj(con, cid, body.get("subject"))

    def valid_subject(x):
        return x if x and con.execute("SELECT 1 FROM subjects WHERE id=? AND class_id=?", (x, cid)).fetchone() else None

    subj = None
    if len(rest) >= 2 and rest[0] == "subjects":
        subj = valid_subject(rest[1])
        if not subj:
            raise ApiError(404, "Fach nicht gefunden")
        rest = ["subject"] + rest[2:]
    else:
        subj = valid_subject(body.get("subject"))

    def need_subject():
        if not subj:
            raise ApiError(400, "Kein Fach gewählt")
        return subj

    def all_subjects():
        return [r[0] for r in con.execute("SELECT id FROM subjects WHERE class_id=?", (cid,))]

    # ---- Klasse
    if not rest:
        if method == "GET":
            return class_obj(con, cid, subj)
        if method == "PUT":
            name = clean_name(body.get("name"))
            if name:
                con.execute("UPDATE classes SET name=? WHERE id=?", (name, cid))
            return class_obj(con, cid, subj)
        if method == "DELETE":
            if not is_owner:
                raise ApiError(403, "Nur die Besitzerin / der Besitzer kann die Klasse löschen – du kannst sie verlassen")
            con.execute("DELETE FROM classes WHERE id=?", (cid,))
            return {"ok": True}

    # ---- Fächer
    if rest == ["subjects"] and method == "POST":
        name = clean_name(body.get("name"))
        if not name:
            raise ApiError(400, "Name des Fachs fehlt")
        if con.execute("SELECT 1 FROM subjects WHERE class_id=? AND name=? COLLATE NOCASE", (cid, name)).fetchone():
            raise ApiError(400, "Dieses Fach gibt es in der Klasse schon")
        return class_obj(con, cid, create_subject(con, cid, name))

    if rest == ["subject"]:
        if method == "GET":
            return class_obj(con, cid, subj)
        if method == "PUT":
            name = clean_name(body.get("name"))
            if name:
                con.execute("UPDATE subjects SET name=? WHERE id=?", (name, subj))
            return class_obj(con, cid, subj)
        if method == "DELETE":
            if len(all_subjects()) <= 1:
                raise ApiError(400, "Eine Klasse braucht mindestens ein Fach")
            con.execute("DELETE FROM history WHERE subject_id=?", (subj,))
            con.execute("DELETE FROM subjects WHERE id=?", (subj,))
            return class_obj(con, cid)

    # ---- Schüler/innen (gelten für alle Fächer der Klasse)
    if rest == ["students"] and method == "POST":
        names = body.get("names") or []
        if isinstance(names, str):
            names = names.splitlines()
        existing = {r[0].lower() for r in con.execute("SELECT name FROM students WHERE class_id=?", (cid,))}
        sort = con.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM students WHERE class_id=?", (cid,)).fetchone()[0]
        pools = {f: read_pool(con, f) for f in all_subjects()}
        for n in names:
            n = clean_name(n)
            if n and n.lower() not in existing:
                sid = new_id()
                con.execute("INSERT INTO students (id, class_id, name, sort) VALUES (?,?,?,?)", (sid, cid, n, sort))
                sort += 1
                existing.add(n.lower())
                for pool in pools.values():
                    insert_random(pool, sid)          # neue Namen an zufälliger Position – in jedem Fach
        for f, pool in pools.items():
            write_pool(con, f, pool)
        return class_obj(con, cid, subj)

    # ---- Joker (pro Fach; vergeben darf jede Lehrkraft der Klasse)
    if rest == ["subject", "jokers"] and method == "POST":
        add_jokers(con, "AND f.id=?", (subj,))
        return class_obj(con, cid, subj)

    if len(rest) == 4 and rest[0] == "subject" and rest[1] == "students" and rest[3] == "joker":
        s = get_student(con, cid, rest[2])
        con.execute("INSERT OR IGNORE INTO subject_jokers (subject_id, student_id) VALUES (?,?)", (subj, s["id"]))
        r = con.execute("SELECT jokers, joker_day FROM subject_jokers WHERE subject_id=? AND student_id=?",
                        (subj, s["id"])).fetchone()
        key = (subj, s["id"])
        if method == "PUT":
            con.execute("UPDATE subject_jokers SET jokers=MAX(0, jokers+?) WHERE subject_id=? AND student_id=?",
                        (int(body.get("delta", 0)),) + key)
            return class_obj(con, cid, subj)
        if method == "POST":
            # Joker einsetzen: an diesem Tag nicht im Rad dieses Fachs, Einträge bleiben erhalten
            day = valid_day(body.get("day"))
            if r["joker_day"] == day:
                raise ApiError(400, f"{s['name']} hat heute schon einen Joker eingesetzt")
            if r["jokers"] < 1:
                raise ApiError(400, f"{s['name']} hat in diesem Fach keinen Joker mehr")
            con.execute("UPDATE subject_jokers SET jokers=jokers-1, joker_day=? WHERE subject_id=? AND student_id=?",
                        (day,) + key)
            con.execute("INSERT INTO history (class_id, subject_id, ts, type, student_id, name, rated_by)"
                        " VALUES (?,?,?,'joker',?,?,?)", (cid, subj, int(time.time()), s["id"], s["name"], user["username"]))
            return class_obj(con, cid, subj)
        if method == "DELETE":
            # versehentlich eingesetzt -> zurücknehmen
            day = valid_day(body.get("day"))
            if r["joker_day"] == day:
                con.execute("UPDATE subject_jokers SET jokers=jokers+1, joker_day=NULL WHERE subject_id=? AND student_id=?", key)
                con.execute("""DELETE FROM history WHERE id=(SELECT MAX(id) FROM history
                               WHERE subject_id=? AND student_id=? AND type='joker')""", key)
            return class_obj(con, cid, subj)

    # ---- Fragenpool eines Fachs (für den Turbo-Modus)
    if rest == ["subject", "questions"] and method == "POST":
        texts = body.get("texts") or []
        if isinstance(texts, str):
            texts = texts.splitlines()
        sort = con.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM questions WHERE subject_id=?", (need_subject(),)).fetchone()[0]
        for t in map(clean_question, texts):
            if t:
                con.execute("INSERT INTO questions (subject_id, text, sort) VALUES (?,?,?)", (subj, t, sort))
                sort += 1
        return class_obj(con, cid, subj)

    if rest == ["subject", "nikolaus"] and method == "POST":
        # Nikolaus-Überraschung (einmalig pro Fach, ab NIKOLAUS_DAY): +1 Joker für alle, Pause höchstens 13 Tage
        if datetime.now(LOCAL_TZ).date().isoformat() < NIKOLAUS_DAY:
            raise ApiError(400, "Der Nikolaus kommt erst später")
        days = subject_pause_days(con, need_subject())
        if con.execute("UPDATE subjects SET nikolaus=?, pause_days=? WHERE id=? AND nikolaus IS NULL",
                       (int(time.time()), min(days, NIKOLAUS_PAUSE), subj)).rowcount:   # nur der erste Aufruf zählt
            add_jokers(con, "AND f.id=?", (subj,))
            con.execute("INSERT INTO history (class_id, subject_id, ts, type, note, rated_by) VALUES (?,?,?,'nikolaus',?,?)",
                        (cid, subj, int(time.time()), str(min(days, NIKOLAUS_PAUSE)), user["username"]))
        return class_obj(con, cid, subj)

    if rest == ["subject", "pausedays"] and method == "PUT":   # Dauer des Aussetzens (gilt für neue Pausen)
        try:
            days = int(body.get("days"))
        except (TypeError, ValueError):
            raise ApiError(400, "Ungültige Anzahl Tage")
        if not 1 <= days <= 365:
            raise ApiError(400, "Bitte 1 bis 365 Tage")
        con.execute("UPDATE subjects SET pause_days=? WHERE id=?", (days, need_subject()))
        return class_obj(con, cid, subj)

    if rest == ["subject", "qorder"] and method == "PUT":   # Reihenfolge: der Reihe nach / zufällig
        con.execute("UPDATE subjects SET q_random=? WHERE id=?", (1 if body.get("random") else 0, need_subject()))
        return class_obj(con, cid, subj)

    # Frage wurde im Dialog aufgedeckt -> für heute verbraucht (gilt für alle Geräte/Lehrkräfte des Fachs).
    # Antwort "already": jemand anderes hat sie heute schon gestellt -> Client nimmt eine andere.
    if len(rest) == 4 and rest[:2] == ["subject", "questions"] and rest[3] == "asked" and method == "POST":
        day = valid_day(body.get("day"))
        cur = con.execute("""UPDATE questions SET asked_day=? WHERE id=? AND subject_id=? AND done_at IS NULL
                             AND (asked_day IS NULL OR asked_day<>?)""", (day, rest[2], need_subject(), day))
        if cur.rowcount:
            return {"ok": True, "already": False}
        if not con.execute("SELECT 1 FROM questions WHERE id=? AND subject_id=?", (rest[2], subj)).fetchone():
            raise ApiError(404, "Frage nicht gefunden")
        return {"ok": True, "already": True}

    if len(rest) == 3 and rest[:2] == ["subject", "questions"] and method in ("PUT", "DELETE"):
        q = con.execute("SELECT * FROM questions WHERE id=? AND subject_id=?", (rest[2], need_subject())).fetchone()
        if not q:
            raise ApiError(404, "Frage nicht gefunden")
        if method == "DELETE":
            con.execute("DELETE FROM questions WHERE id=?", (q["id"],))
        elif body.get("archive"):   # von Hand inaktiv setzen -> Archiv
            con.execute("UPDATE questions SET done_at=? WHERE id=? AND done_at IS NULL", (int(time.time()), q["id"]))
        elif body.get("restore"):   # erledigte Frage wieder hinten anhängen, Zähler auf 0
            sort = con.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM questions WHERE subject_id=?", (subj,)).fetchone()[0]
            con.execute("UPDATE questions SET done_at=NULL, correct=0, sort=? WHERE id=?", (sort, q["id"]))
        elif clean_question(body.get("text")):
            con.execute("UPDATE questions SET text=? WHERE id=?", (clean_question(body.get("text")), q["id"]))
        return class_obj(con, cid, subj)

    # ---- heute nicht ins Rad (pro Fach): abwesend, außerhalb des Rads dran – oder wieder zurückholen
    if len(rest) == 4 and rest[0] == "subject" and rest[1] == "students" and rest[3] == "today" and method == "PUT":
        s = get_student(con, cid, rest[2])
        day, reason = valid_day(body.get("day")), body.get("reason")
        if reason in DAY_OUT_REASONS:
            con.execute("INSERT OR REPLACE INTO subject_day_out VALUES (?,?,?,?)", (subj, s["id"], day, reason))
        else:
            con.execute("DELETE FROM subject_day_out WHERE subject_id=? AND student_id=? AND day=?", (subj, s["id"], day))
        # Abwesenheit im Verlauf protokollieren (Tag steht in note); Umstellen am selben Tag nimmt den Eintrag zurück
        con.execute("DELETE FROM history WHERE subject_id=? AND student_id=? AND type='absent' AND note=?", (subj, s["id"], day))
        if reason == "absent":
            con.execute("INSERT INTO history (class_id, subject_id, ts, type, student_id, name, note, rated_by)"
                        " VALUES (?,?,?,'absent',?,?,?,?)", (cid, subj, int(time.time()), s["id"], s["name"], day, user["username"]))
        return class_obj(con, cid, subj)

    # ---- freistellen (pro Fach, bis auf Widerruf) – z. B. während Förderunterricht
    if len(rest) == 4 and rest[0] == "subject" and rest[1] == "students" and rest[3] == "exempt" and method == "PUT":
        s = get_student(con, cid, rest[2])
        on = bool(body.get("on"))
        was = con.execute("SELECT 1 FROM subject_exempt WHERE subject_id=? AND student_id=?", (need_subject(), s["id"])).fetchone()
        if on and not was:
            con.execute("INSERT INTO subject_exempt VALUES (?,?,?)", (subj, s["id"], int(time.time())))
        elif not on and was:
            con.execute("DELETE FROM subject_exempt WHERE subject_id=? AND student_id=?", (subj, s["id"]))
        if bool(was) != on:
            con.execute("INSERT INTO history (class_id, subject_id, ts, type, student_id, name, note, rated_by)"
                        " VALUES (?,?,?,'exempt',?,?,?,?)", (cid, subj, int(time.time()), s["id"], s["name"], "on" if on else "off", user["username"]))
        return class_obj(con, cid, subj)

    if len(rest) == 4 and rest[0] == "subject" and rest[1] == "students" and rest[3] == "next" and method == "PUT":
        # nächsten Einsatz händisch setzen: bis dahin nicht im Rad, ab dem Tag (5 Uhr) wieder genau einmal.
        # Ohne Datum oder mit einem Datum bis heute: sofort wieder einmal ins Rad.
        s = get_student(con, cid, rest[2])
        pool = read_pool(con, need_subject())
        day = body.get("day") or None
        when = day_start(date.fromisoformat(valid_day(day))) if day else 0
        if when > time.time():
            write_pool(con, subj, [p for p in pool if p != s["id"]])
            con.execute("INSERT OR REPLACE INTO subject_pause VALUES (?,?,?)", (subj, s["id"], when))
        else:
            day = None
            if s["id"] not in pool:
                insert_random(pool, s["id"])
                write_pool(con, subj, pool)
            con.execute("DELETE FROM subject_pause WHERE subject_id=? AND student_id=?", (subj, s["id"]))
        con.execute("INSERT INTO history (class_id, subject_id, ts, type, student_id, name, note, rated_by)"
                    " VALUES (?,?,?,'next',?,?,?,?)", (cid, subj, int(time.time()), s["id"], s["name"], day or "", user["username"]))
        return class_obj(con, cid, subj)

    if len(rest) == 2 and rest[0] == "students":
        s = get_student(con, cid, rest[1])
        if method == "PUT":
            name = clean_name(body.get("name"))
            if name:
                con.execute("UPDATE students SET name=? WHERE id=?", (name, s["id"]))
            return class_obj(con, cid, subj)
        if method == "DELETE":
            for f in all_subjects():
                write_pool(con, f, [p for p in read_pool(con, f) if p != s["id"]])
            con.execute("DELETE FROM students WHERE id=?", (s["id"],))
            return class_obj(con, cid, subj)

    # ---- Glücksrad eines Fachs
    if rest == ["subject", "pool"] and method == "POST":
        need_subject()
        s = get_student(con, cid, body.get("studentId"))
        pool = read_pool(con, subj)
        delta = int(body.get("delta", 0))
        if delta > 0:
            insert_random(pool, s["id"])
            con.execute("DELETE FROM subject_pause WHERE subject_id=? AND student_id=?", (subj, s["id"]))
        elif delta < 0 and s["id"] in pool:
            idxs = [i for i, p in enumerate(pool) if p == s["id"]]
            pool.pop(RNG.choice(idxs))
            if s["id"] not in pool:   # letzter Eintrag weg -> Pause wie nach einer guten Bewertung (sonst nie mehr im Rad)
                until = pause_until(body.get("day"), subject_pause_days(con, subj))
                con.execute("INSERT OR REPLACE INTO subject_pause VALUES (?,?,?)", (subj, s["id"], until))
                con.execute("INSERT INTO history (class_id, subject_id, ts, type, student_id, name, note, rated_by)"
                            " VALUES (?,?,?,'minus',?,?,?,?)", (cid, subj, int(time.time()), s["id"], s["name"],
                                                               datetime.fromtimestamp(until, LOCAL_TZ).date().isoformat(), user["username"]))
        write_pool(con, subj, pool)
        return class_obj(con, cid, subj)

    if rest == ["subject", "shuffle"] and method == "POST":
        pool = read_pool(con, need_subject())
        RNG.shuffle(pool)
        for _ in range(50):   # gleiche Namen möglichst nicht nebeneinander
            clash = [i for i in range(len(pool)) if len(pool) > 2 and pool[i] == pool[i - 1]]
            if not clash:
                break
            i, j = clash[0], RNG.randrange(len(pool))
            pool[i], pool[j] = pool[j], pool[i]
        write_pool(con, subj, pool)
        return class_obj(con, cid, subj)

    if rest == ["subject", "reset"] and method == "POST":
        pool = [r[0] for r in con.execute("SELECT id FROM students WHERE class_id=?", (cid,))]
        RNG.shuffle(pool)
        write_pool(con, need_subject(), pool)
        con.execute("DELETE FROM subject_pause WHERE subject_id=?", (subj,))
        con.execute("INSERT INTO history (class_id, subject_id, ts, type) VALUES (?,?,?,'reset')",
                    (cid, subj, int(time.time())))
        return class_obj(con, cid, subj)

    if len(rest) == 3 and rest[:2] == ["subject", "history"] and method == "PUT":
        # Notiz eines Verlaufseintrags nachträglich bearbeiten
        try:
            hid = int(rest[2])
        except ValueError:
            raise ApiError(404, "Eintrag nicht gefunden")
        cur = con.execute("UPDATE history SET note=? WHERE id=? AND subject_id=? AND type='rate'",
                          (clean_note(body.get("note")), hid, need_subject()))
        if not cur.rowcount:
            raise ApiError(404, "Eintrag nicht gefunden")
        return class_obj(con, cid, subj)

    if rest == ["subject", "history"] and method == "DELETE":
        con.execute("DELETE FROM history WHERE subject_id=?", (need_subject(),))
        return class_obj(con, cid, subj)

    if rest == ["subject", "rate"] and method == "POST":
        need_subject()
        s = get_student(con, cid, body.get("studentId"))
        try:
            score = max(0, min(100, round(float(body.get("score")))))
        except (TypeError, ValueError):
            raise ApiError(400, "Ungültige Bewertung")
        turbo = bool(body.get("turbo"))
        outcome = outcome_for(score, turbo)
        pool = read_pool(con, subj)
        pos = body.get("position")
        if outcome == "removed" and s["id"] in pool:
            if isinstance(pos, int) and 0 <= pos < len(pool) and pool[pos] == s["id"]:
                pool.pop(pos)    # genau den gezogenen Eintrag entfernen
            else:
                pool.remove(s["id"])
            if s["id"] not in pool:     # letzter Eintrag -> Pause, danach kommt er/sie wieder 1x ins Rad
                con.execute("INSERT OR REPLACE INTO subject_pause VALUES (?,?,?)",
                            (subj, s["id"], pause_until(body.get("day"), subject_pause_days(con, subj))))
        elif outcome == "added":
            insert_random(pool, s["id"])
        write_pool(con, subj, pool)
        question = None
        if body.get("questionId") is not None:
            q = con.execute("SELECT * FROM questions WHERE id=? AND subject_id=? AND done_at IS NULL",
                            (body.get("questionId"), subj)).fetchone()
            if q:
                question = q["text"]
                if body.get("day"):    # pro Tag nur einmal stellen
                    con.execute("UPDATE questions SET asked_day=? WHERE id=?", (valid_day(body["day"]), q["id"]))
                con.execute(f"UPDATE subjects SET {'turbo_last' if turbo else 'normal_last'}=? WHERE id=?",
                            (q["sort"], subj))   # nächstes Mal die folgende Frage
                if score >= QUESTION_OK_AT:
                    con.execute("UPDATE questions SET correct=correct+1 WHERE id=?", (q["id"],))
                    if q["correct"] + 1 >= QUESTION_DONE:
                        con.execute("UPDATE questions SET done_at=? WHERE id=?", (int(time.time()), q["id"]))
        if body.get("day"):    # pro Tag nur einmal drankommen
            con.execute("INSERT OR REPLACE INTO subject_day_out VALUES (?,?,?,'drawn')", (subj, s["id"], valid_day(body["day"])))
        con.execute(
            "INSERT INTO history (class_id, subject_id, ts, type, student_id, name, score, outcome, note, rated_by, question)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (cid, subj, int(time.time()), "rate", s["id"], s["name"], score, outcome,
             clean_note(body.get("note")), user["username"], question if question is not None else ("" if turbo else None)))
        return class_obj(con, cid, subj)

    raise ApiError(404, "Unbekannte Route")


# ----------------------------------------------------------------- Server ---
MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
        ".webmanifest": "application/manifest+json", ".ico": "image/x-icon",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}


class Handler(BaseHTTPRequestHandler):
    server_version = "Gluecksrad/2.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, payload, ctype="application/json; charset=utf-8", cookie=None):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if cookie is not None:
            age = SESSION_DAYS * 86400 if cookie else 0
            https = os.environ.get("COOKIE_SECURE") == "1" or self.headers.get("X-Forwarded-Proto", "").lower() == "https"
            secure = "; Secure" if https else ""
            self.send_header("Set-Cookie", f"gr_session={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}{secure}")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, method):
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            body = {}
            length = int(self.headers.get("Content-Length") or 0)
            if length > 4 * 1024 * 1024:
                return self._send(413, {"error": "Anfrage zu groß"})
            if length:
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, {"error": "Ungültiges JSON"})
            parts = [p for p in path[5:].split("/") if p]
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie") or "")
            except Exception:
                pass
            ctx = {"token": jar["gr_session"].value if "gr_session" in jar else None,
                   "ip": self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip(),
                   "set_cookie": None}
            if method != "GET" and self.headers.get("X-Requested-With") != "gluecksrad":
                return self._send(403, {"error": "Ungültige Anfrage"})  # CSRF-Schutz
            try:
                res = handle_api(method, parts, body, ctx)
                if isinstance(res, RawResponse):
                    return self._send(200, res.data, res.ctype)
                return self._send(200, res, cookie=ctx["set_cookie"])
            except ApiError as e:
                return self._send(e.status, {"error": e.msg}, cookie="" if e.status == 401 and ctx["token"] else None)
        if method != "GET":
            return self._send(405, {"error": "Nicht erlaubt"})
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        f = (STATIC_DIR / rel).resolve()
        if not str(f).startswith(str(STATIC_DIR.resolve())) or not f.is_file():
            return self._send(404, {"error": "Nicht gefunden"})
        self._send(200, f.read_bytes(), MIME.get(f.suffix, "application/octet-stream"))

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")


if __name__ == "__main__":
    init_db()
    print(f"Glücksrad v2 läuft auf http://0.0.0.0:{PORT}  (DB: {DB_FILE})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
