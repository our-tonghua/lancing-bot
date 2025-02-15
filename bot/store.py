import json
import sqlite3
import threading
from datetime import date, datetime

from .config import DATA as ROOT

ACTIVE = ("queued", "matched", "awaiting", "dry-run", "submitted", "send-failed", "draft-failed", "cap-reached",
          "no-bid-button")


class Store:
    """Projects seen, drafts, an activity log and small settings. Safe to use from several threads."""

    def __init__(self, path=ROOT / "data.sqlite3"):
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=15)
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT UNIQUE,
                    url TEXT,
                    title TEXT,
                    score INTEGER,
                    status TEXT,
                    evaluation TEXT,
                    draft TEXT,
                    note TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT, level TEXT, text TEXT, pid INTEGER, url TEXT
                );
                CREATE TABLE IF NOT EXISTS conversations (
                    url TEXT PRIMARY KEY, preview_hash TEXT, client TEXT, project TEXT,
                    last_client_hash TEXT, replies_date TEXT, replies_count INTEGER DEFAULT 0, updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conv_url TEXT, client TEXT, project TEXT, client_message TEXT, client_hash TEXT,
                    client_language TEXT, reply_language TEXT, reply TEXT, original_reply TEXT,
                    status TEXT, note TEXT, send_after REAL, created_at TEXT, updated_at TEXT
                );
                """
            )
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(projects)")}
            for col in ("source", "feed_text", "platform", "outcome", "outcome_at", "sent_at", "posted_at",
                        "price_usd", "price_position", "category", "language", "scam_risk", "pool"):
                if col not in cols:
                    self.db.execute(f"ALTER TABLE projects ADD COLUMN {col} TEXT")
            rcols = {r["name"] for r in self.db.execute("PRAGMA table_info(replies)")}
            if "kind" not in rcols:
                self.db.execute("ALTER TABLE replies ADD COLUMN kind TEXT DEFAULT 'reply'")
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS wins (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, pid INTEGER, platform TEXT, title TEXT, client TEXT,
                    url TEXT, conv_url TEXT, hired_at TEXT, deadline TEXT, price TEXT, milestones TEXT,
                    checklist TEXT, status TEXT, notes TEXT, reminders TEXT, kickoff TEXT, updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS portfolio (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, description TEXT, link TEXT, tags TEXT,
                    created_at TEXT
                );
                """)
            ccols = {r["name"] for r in self.db.execute("PRAGMA table_info(conversations)")}
            for col in ("language_override", "slugs", "last_from", "last_at", "followup_at", "scam"):
                if col not in ccols:
                    self.db.execute(f"ALTER TABLE conversations ADD COLUMN {col} TEXT")
            self.db.commit()

    def _q(self, sql, args=(), one=False, commit=False):
        with self._lock:
            cur = self.db.execute(sql, args)
            if commit:
                self.db.commit()
                return cur
            return cur.fetchone() if one else cur.fetchall()

    # ---------- projects ----------
    def seen(self, slug):
        return self._q("SELECT 1 FROM projects WHERE slug=?", (slug,), one=True) is not None

    def add(self, slug, url, evaluation, status, source="search", feed_text=None):
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO projects (slug,url,title,score,status,evaluation,created_at,updated_at,"
                "source,feed_text) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (slug, url, evaluation.get("title", ""), evaluation.get("score"), status,
                 json.dumps(evaluation, ensure_ascii=False), now, now, source, feed_text),
            )
            self.db.commit()
            if cur.rowcount:
                return cur.lastrowid
            pid = self.db.execute("SELECT id FROM projects WHERE slug=?", (slug,)).fetchone()["id"]
        self.update(pid, url=url, title=evaluation.get("title", ""), score=evaluation.get("score"), status=status,
                    evaluation=json.dumps(evaluation, ensure_ascii=False))
        return pid

    def update(self, pid, **fields):
        fields["updated_at"] = datetime.now().isoformat(timespec="seconds")
        for k in ("draft", "evaluation"):
            if k in fields and fields[k] is not None and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)
        self._q(f"UPDATE projects SET {cols} WHERE id=?", (*fields.values(), pid), commit=True)

    def get(self, pid):
        row = self._q("SELECT * FROM projects WHERE id=?", (pid,), one=True)
        return dict(row) if row else None

    def by_slug(self, slug):
        row = self._q("SELECT * FROM projects WHERE slug=?", (slug,), one=True)
        return dict(row) if row else None

    def submitted_today(self):
        """Proposals sent today: by when they were sent, not when the row last changed (answers update rows)."""
        return self._q("SELECT COUNT(*) c FROM projects WHERE status='submitted' AND COALESCE(sent_at, updated_at) LIKE ?",
                       (date.today().isoformat() + "%",), one=True)["c"]

    def status_counts(self):
        return {r["status"]: r["c"] for r in self._q("SELECT status, COUNT(*) c FROM projects GROUP BY status")}

    def today(self):
        d = date.today().isoformat() + "%"
        row = self._q(
            "SELECT COUNT(*) checked,"
            " SUM(CASE WHEN score IS NOT NULL AND status NOT IN ('skipped','error') THEN 1 ELSE 0 END) matched"
            " FROM projects WHERE created_at LIKE ?", (d,), one=True)
        return {"checked": row["checked"] or 0, "matched": row["matched"] or 0, "sent": self.submitted_today(),
                "awaiting": self._q("SELECT COUNT(*) c FROM projects WHERE status='awaiting'", one=True)["c"]}

    def list(self, status=None, q=None, limit=50, offset=0):
        where, args = [], []
        groups = {"matched": ACTIVE, "progress": ("queued", "matched", "awaiting", "dry-run"),
                  "skipped": ("skipped", "skipped-by-you"),
                  "problems": ("error", "send-failed", "draft-failed", "no-bid-button", "cap-reached")}
        if status == "scams":
            where.append("scam_risk IN ('medium','high')")
        elif status in groups:
            where.append(f"status IN ({','.join('?' * len(groups[status]))})")
            args += groups[status]
        elif status:
            where.append("status=?")
            args.append(status)
        if q:
            where.append("(title LIKE ? OR url LIKE ? OR note LIKE ?)")
            args += [f"%{q}%"] * 3
        sql = ("SELECT id,slug,url,title,score,status,note,source,created_at,updated_at,evaluation,platform,outcome,"
               "sent_at,scam_risk FROM projects"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ? OFFSET ?")
        out = []
        for r in self._q(sql, (*args, int(limit), int(offset))):
            d = dict(r)
            ev = json.loads(d.pop("evaluation") or "{}")
            d.update(budget=ev.get("budget_text") or "", bids=ev.get("existing_bids"), language=ev.get("language"),
                     safety=(ev.get("safety") or {}).get("score"))
            out.append(d)
        return out

    def board(self):
        """The three bays on the Today page."""
        d = date.today().isoformat() + "%"
        cols = "id,slug,url,title,score,status,note,source,created_at,updated_at,evaluation,platform,outcome,sent_at,scam_risk"

        def rows(sql, args=()):
            out = []
            for r in self._q(f"SELECT {cols} FROM projects WHERE {sql}", args):
                x = dict(r)
                ev = json.loads(x.pop("evaluation") or "{}")
                x.update(budget=ev.get("budget_text") or "", bids=ev.get("existing_bids"),
                         safety=(ev.get("safety") or {}).get("score"))
                out.append(x)
            return out
        needs = ("awaiting", "dry-run", "send-failed", "cap-reached", "draft-failed")
        return {
            "incoming": rows("status IN ('queued','matched') ORDER BY id LIMIT 30"),
            "needs": rows(f"status IN ({','.join('?' * len(needs))}) ORDER BY "
                          "CASE status WHEN 'awaiting' THEN 0 WHEN 'send-failed' THEN 1 ELSE 2 END, id DESC LIMIT 30",
                          needs),
            "sent": rows("status='submitted' AND COALESCE(sent_at, updated_at) LIKE ? "
                         "ORDER BY COALESCE(sent_at, updated_at) DESC LIMIT 30", (d,)),
            "skipped_today": self._q("SELECT COUNT(*) c FROM projects WHERE status IN ('skipped','skipped-by-you') "
                                     "AND created_at LIKE ?", (d,), one=True)["c"],
        }

    def awaiting(self):
        return [self.get(r["id"]) for r in self._q("SELECT id FROM projects WHERE status='awaiting' ORDER BY id")]

    # ---------- activity log ----------
    def add_event(self, level, text, pid=None, url=None):
        self._q("INSERT INTO events (ts,level,text,pid,url) VALUES (?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), level, text, pid, url), commit=True)

    def events(self, limit=40):
        return [dict(r) for r in self._q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(limit),))]

    # ---------- client conversations and replies ----------
    def conv_get(self, url):
        row = self._q("SELECT * FROM conversations WHERE url=?", (url,), one=True)
        return dict(row) if row else None

    def conv_set(self, url, **fields):
        fields["updated_at"] = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self.db.execute("INSERT OR IGNORE INTO conversations (url) VALUES (?)", (url,))
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE conversations SET {cols} WHERE url=?", (*fields.values(), url))
            self.db.commit()

    def conv_count_today(self, url):
        row = self.conv_get(url) or {}
        return row.get("replies_count") or 0 if row.get("replies_date") == date.today().isoformat() else 0

    def conv_add_reply(self, url):
        n = self.conv_count_today(url) + 1
        self.conv_set(url, replies_date=date.today().isoformat(), replies_count=n)

    def reply_add(self, **fields):
        now = datetime.now().isoformat(timespec="seconds")
        fields.update(created_at=now, updated_at=now)
        cols = ",".join(fields)
        cur = self._q(f"INSERT INTO replies ({cols}) VALUES ({','.join('?' * len(fields))})",
                      tuple(fields.values()), commit=True)
        return cur.lastrowid

    def reply_update(self, rid, **fields):
        fields["updated_at"] = datetime.now().isoformat(timespec="seconds")
        cols = ", ".join(f"{k}=?" for k in fields)
        self._q(f"UPDATE replies SET {cols} WHERE id=?", (*fields.values(), rid), commit=True)

    def reply_get(self, rid):
        row = self._q("SELECT * FROM replies WHERE id=?", (rid,), one=True)
        return dict(row) if row else None

    def replies(self, status=None, limit=100):
        base = ("SELECT replies.*, conversations.language_override AS conv_language FROM replies "
                "LEFT JOIN conversations ON replies.conv_url = conversations.url")
        if status == "needs":
            return [dict(r) for r in self._q(
                f"{base} WHERE status IN ('awaiting','needs-you','failed') ORDER BY replies.id DESC LIMIT ?",
                (int(limit),))]
        if status:
            return [dict(r) for r in self._q(f"{base} WHERE status=? ORDER BY replies.id DESC LIMIT ?",
                                             (status, int(limit)))]
        return [dict(r) for r in self._q(f"{base} ORDER BY replies.id DESC LIMIT ?", (int(limit),))]

    def replies_due(self, now):
        return [dict(r) for r in self._q(
            "SELECT * FROM replies WHERE status='scheduled' AND send_after<=? ORDER BY send_after", (now,))]

    def replies_open_for(self, url):
        """Replies for this conversation that haven't been sent or closed yet."""
        return [dict(r) for r in self._q(
            "SELECT * FROM replies WHERE conv_url=? AND status IN ('scheduled','awaiting','needs-you')", (url,))]

    # ---------- results, pacing, follow-ups ----------
    def sent_count(self, since_iso, platforms=None):
        sql = "SELECT COUNT(*) c FROM projects WHERE status='submitted' AND COALESCE(sent_at, updated_at) >= ?"
        args = [since_iso]
        if platforms:
            sql += f" AND COALESCE(platform,'workana') IN ({','.join('?' * len(platforms))})"
            args += list(platforms)
        return self._q(sql, tuple(args), one=True)["c"]

    def sent_proposals(self, since_iso, exclude_pid=None):
        """(id, title, proposal text) of proposals sent (or waiting to be sent) since a date: the duplicate check."""
        rows = self._q("SELECT id, title, draft FROM projects WHERE draft IS NOT NULL AND status IN "
                       "('submitted','awaiting') AND COALESCE(sent_at, updated_at) >= ?", (since_iso,))
        out = []
        for r in rows:
            if r["id"] == exclude_pid:
                continue
            try:
                out.append((r["id"], r["title"], json.loads(r["draft"]).get("proposal_text", "")))
            except ValueError:
                pass
        return out

    def results_rows(self, since_iso):
        return [dict(r) for r in self._q(
            "SELECT id, slug, title, source, platform, sent_at, posted_at, price_usd, price_position, category, "
            "language, outcome, outcome_at, evaluation, draft FROM projects WHERE status='submitted' "
            "AND COALESCE(sent_at, updated_at) >= ? ORDER BY id DESC", (since_iso,))]

    def set_outcome(self, slug, outcome):
        """replied < hired: an outcome only ever moves up."""
        p = self.by_slug(slug)
        if not p or p["status"] != "submitted":
            return None
        rank = {None: 0, "": 0, "replied": 1, "hired": 2}
        if rank.get(p.get("outcome"), 0) >= rank[outcome]:
