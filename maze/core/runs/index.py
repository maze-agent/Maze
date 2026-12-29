"""A process-local SQLite index of durable run summaries.

Core holds the run store lease and rebuilds the index during startup recovery.
The temporary database can spill to disk. Only a requested page is deserialized.
"""

import json
import sqlite3
from threading import RLock


class RunIndex:
    def __init__(self, summarize):
        self.lock = RLock()
        self.ready = False
        self._summarize = summarize
        self._db = sqlite3.connect("", check_same_thread=False, isolation_level=None)
        self._db.executescript("""
            CREATE TABLE runs (
                id TEXT PRIMARY KEY, created REAL, status TEXT, workspace TEXT,
                benchmark INTEGER, parent TEXT, summary TEXT, progress TEXT
            );
            CREATE INDEX run_order ON runs (created DESC, id DESC);
            CREATE INDEX workspace_order ON runs (workspace, created DESC, id DESC);
            CREATE INDEX status_order ON runs (status, created DESC, id DESC);
            CREATE INDEX retry_parent ON runs (parent);
        """)

    def _values(self, snapshot):
        metadata = snapshot.get("metadata") or {}
        return (
            snapshot["run_id"], snapshot.get("created_time") or 0,
            snapshot.get("status"), str(metadata.get("workspace_id") or ""),
            metadata.get("benchmark") == "gaia",
            str(metadata.get("retried_from_run_id") or ""),
            json.dumps(self._summarize(snapshot), ensure_ascii=False, separators=(",", ":")),
            None,
        )

    def rebuild(self, snapshots):
        self.ready = False
        self._db.execute("BEGIN")
        try:
            self._db.execute("DELETE FROM runs")
            self._db.executemany("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?)", map(self._values, snapshots))
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise
        self.ready = True

    def update(self, snapshot):
        if self.ready:
            self._db.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?)", self._values(snapshot))

    def update_progress(self, run_id, progress):
        """Update volatile fields without re-encoding the immutable workflow spec."""
        if self.ready:
            self._db.execute(
                "UPDATE runs SET status=?, progress=? WHERE id=?",
                (progress["status"], json.dumps(progress, separators=(",", ":")), run_id),
            )

    def remove(self, run_id):
        self._db.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    def newest(self, statuses, workspace_id, public_only, limit):
        clauses, args = [], []
        if statuses:
            clauses.append("status IN (" + ",".join("?" for _ in statuses) + ")")
            args.extend(statuses)
        if workspace_id:
            clauses.append("workspace = ?")
            args.append(workspace_id)
        if public_only:
            clauses.append("benchmark = 0")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return self._db.execute(
            "SELECT created, id FROM runs" + where + " ORDER BY created DESC, id DESC LIMIT ?",
            (*args, -1 if limit is None else limit),
        ).fetchall()

    def summary(self, run_id):
        row = self._db.execute("SELECT summary, progress FROM runs WHERE id = ?", (run_id,)).fetchone()
        result = json.loads(row[0])
        if row[1] is not None:
            result.update(json.loads(row[1]))
        return result

    def children(self, parent, *, public_only=False):
        visible = " AND benchmark = 0" if public_only else ""
        return [row[0] for row in self._db.execute(
            "SELECT id FROM runs WHERE parent = ?" + visible + " ORDER BY created, id", (parent,)
        )]
