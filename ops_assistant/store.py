"""장애 상태 저장소(SQLite). 장애 하나 = 행 하나 = GitHub 이슈 하나."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, fields
from enum import Enum
from pathlib import Path

from ops_assistant.events import ZabbixEvent


class State(str, Enum):
    DIAGNOSING = "diagnosing"
    AWAITING_APPROVAL = "awaiting_approval"
    ACTING = "acting"
    VERIFYING = "verifying"
    RESOLVED = "resolved"
    HANDED_OFF = "handed_off"


FINAL = {State.RESOLVED, State.HANDED_OFF}
_FINAL_SQL = "('resolved','handed_off')"


@dataclass
class Incident:
    id: int
    trigger_id: str
    event_id: str
    name: str
    host: str
    severity: int
    state: State
    issue_number: int | None
    action: str | None
    opened_at: float
    last_event_at: float
    acted_at: float | None
    repeat_count: int
    diagnosis_json: str | None
    notes: str
    notified_at: float | None = None  # 마지막으로 주인을 부른 시각
    notify_round: int = 0             # 이번에 열린 뒤 부른 횟수
    notify_seq: int = 0               # 이 이슈에서 부른 횟수 전체(중복 멘션을 막는 번호)
    ended: int = 0                    # 넘긴 이슈인데 문제가 풀렸거나 사람이 닫음 → 더 부르지 않는다
    gone: int = 0                     # 이슈가 지워짐 → 새 경보를 여기에 붙이지 않는다
    rediag_json: str | None = None    # 다시 진단한 결과 중 아직 이슈에 못 올린 것


@dataclass
class Related:
    """첫 장애에 묶인 다른 트리거의 경보."""
    incident_id: int
    trigger_id: str
    event_id: str
    name: str
    severity: int
    commented: int


_FIELDS = [f.name for f in fields(Incident)]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, trigger_id TEXT NOT NULL, event_id TEXT NOT NULL, name TEXT NOT NULL,
  host TEXT NOT NULL, severity INTEGER NOT NULL, state TEXT NOT NULL, issue_number INTEGER, action TEXT,
  opened_at REAL NOT NULL, last_event_at REAL NOT NULL, acted_at REAL, repeat_count INTEGER NOT NULL DEFAULT 0,
  diagnosis_json TEXT, notes TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS diagnoses (at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS actions (action TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS deploy_checks (key TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS related (
  incident_id INTEGER NOT NULL, trigger_id TEXT NOT NULL, event_id TEXT NOT NULL, name TEXT NOT NULL,
  severity INTEGER NOT NULL, commented INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (incident_id, trigger_id));
"""
# 2026-12-16에 더한 열. 기본값이 있어 옛 코드로 되돌려도 같은 파일을 쓸 수 있다.
_NEW_COLUMNS = {"notified_at": "REAL", "notify_round": "INTEGER NOT NULL DEFAULT 0",
                "notify_seq": "INTEGER NOT NULL DEFAULT 0", "ended": "INTEGER NOT NULL DEFAULT 0",
                "gone": "INTEGER NOT NULL DEFAULT 0", "rediag_json": "TEXT"}


class IncidentStore:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)  # 문장마다 바로 저장
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        have = {r["name"] for r in self._db.execute("PRAGMA table_info(incidents)")}
        missing = [c for c in _NEW_COLUMNS if c not in have]
        if not missing:
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for c in missing:
                self._db.execute(f"ALTER TABLE incidents ADD COLUMN {c} {_NEW_COLUMNS[c]}")
            if "notify_round" in missing:  # 이미 열려 있던 이슈로 멘션이 쏟아지지 않게: 한 번 부른 것으로 보고, 넘긴 이슈는 더 부르지 않는다
                self._db.execute("UPDATE incidents SET notify_round = 1, notified_at = last_event_at"
                                 " WHERE issue_number IS NOT NULL")
                self._db.execute("UPDATE incidents SET ended = 1 WHERE state = 'handed_off'")
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._db.close()

    def _rows(self, where: str, args: tuple = ()) -> list[Incident]:
        rows = self._db.execute(f"SELECT {', '.join(_FIELDS)} FROM incidents {where}", args).fetchall()
        return [Incident(**{**dict(r), "state": State(r["state"])}) for r in rows]

    def create(self, ev: ZabbixEvent, now: float) -> Incident:
        cur = self._db.execute(
            "INSERT INTO incidents (trigger_id, event_id, name, host, severity, state, opened_at, last_event_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (ev.trigger_id, ev.event_id, ev.name, ev.host, ev.severity, State.DIAGNOSING.value, now, now))
        return self.get(cur.lastrowid)

    def get(self, id: int) -> Incident:
        rows = self._rows("WHERE id = ?", (id,))
        if not rows:
            raise KeyError(id)
        return rows[0]

    def update(self, id: int, **changes) -> Incident:
        bad = set(changes) - (set(_FIELDS) - {"id"})
        if bad or not changes:
            raise ValueError(f"바꿀 수 없는 필드: {sorted(bad)}")
        vals = [v.value if isinstance(v, State) else v for v in changes.values()]
        self._db.execute(f"UPDATE incidents SET {', '.join(k + ' = ?' for k in changes)} WHERE id = ?", (*vals, id))
        return self.get(id)

    # 아래 세 조회는 지워진 이슈(gone)를 건너뛴다. 경보를 거기에 붙이면 아무도 못 본다.
    def find_event(self, event_id: str) -> Incident | None:
        """이 이벤트를 이미 받은 장애(같은 웹훅이 다시 온 경우)."""
        return self._first("gone = 0 AND (event_id = ? OR id IN (SELECT incident_id FROM related WHERE event_id = ?))",
                           (event_id, event_id))

    def find_for_trigger(self, trigger_id: str, now: float, window: float = 1800) -> Incident | None:
        """이 트리거의 장애(묶인 것 포함): 안 끝났거나, 마지막 경보가 window 안."""
        return self._first("gone = 0 AND (trigger_id = ? OR id IN (SELECT incident_id FROM related WHERE trigger_id = ?))"
                           f" AND (state NOT IN {_FINAL_SQL} OR last_event_at >= ?)",
                           (trigger_id, trigger_id, now - window))

    def find_to_join(self, host: str, now: float, window: float) -> Incident | None:
        """같은 호스트에서 window 안에 열린, 아직 해결되지 않은 장애."""
        return self._first("gone = 0 AND host = ? AND state != 'resolved' AND opened_at >= ?", (host, now - window))

    def by_issue(self, number: int) -> Incident | None:
        return self._first("gone = 0 AND issue_number = ?", (number,))

    def _first(self, where: str, args: tuple) -> Incident | None:
        rows = self._rows(f"WHERE {where} ORDER BY id DESC LIMIT 1", args)
        return rows[0] if rows else None

    def add_related(self, incident_id: int, ev: ZabbixEvent) -> None:
        """묶인 경보를 넣는다. 같은 트리거가 다시 오면 새 이벤트로 바꾸고 댓글을 다시 달게 한다."""
        self._db.execute("INSERT INTO related (incident_id, trigger_id, event_id, name, severity) VALUES (?,?,?,?,?)"
                         " ON CONFLICT (incident_id, trigger_id) DO UPDATE SET event_id = excluded.event_id,"
                         " name = excluded.name, severity = excluded.severity, commented = 0",
                         (incident_id, ev.trigger_id, ev.event_id, ev.name, ev.severity))

    def mark_commented(self, r: Related) -> None:
        self._db.execute("UPDATE related SET commented = 1 WHERE incident_id = ? AND event_id = ?",
                         (r.incident_id, r.event_id))

    def related(self, incident_id: int, *, uncommented: bool = False) -> list[Related]:
        sql = "SELECT * FROM related WHERE incident_id = ?" + (" AND commented = 0" if uncommented else "")
        return [Related(**dict(r)) for r in self._db.execute(sql + " ORDER BY rowid", (incident_id,))]

    # --- 배포 확인 ---
    def deploy_sent(self, key: str) -> bool:
        return self._db.execute("SELECT 1 FROM deploy_checks WHERE key = ?", (key,)).fetchone() is not None

    def mark_deploy_sent(self, key: str, now: float) -> None:
        self._db.execute("INSERT OR IGNORE INTO deploy_checks (key, at) VALUES (?, ?)", (key, now))

    def issues_between(self, start: float, end: float) -> list[int]:
        """이 시간에 경보를 받은 장애의 이슈 번호."""
        return [i.issue_number for i in self._rows(
            "WHERE gone = 0 AND issue_number IS NOT NULL AND opened_at <= ? AND last_event_at >= ? ORDER BY id",
            (end, start))]

    def week(self, start: float, end: float) -> dict:
        """주간 리포트용: 그 사이에 시작한 장애와 비서가 한 일의 수."""
        def count(table: str, extra: str = "") -> int:
            return self._db.execute(f"SELECT COUNT(*) FROM {table} WHERE at >= ? AND at < ?{extra}", (start, end)).fetchone()[0]
        return {"incidents": self._rows("WHERE opened_at >= ? AND opened_at < ? ORDER BY id", (start, end)),
                "diagnoses": count("diagnoses"), "actions": count("actions"),
                "deploys": count("deploy_checks", " AND key NOT LIKE 'week:%'")}

    def watched(self) -> list[Incident]:
        """tick이 볼 장애: 안 끝난 것, 넘겼지만 아직 안 풀린 것, 다시 진단한 결과를 못 올린 것."""
        return self._rows(f"WHERE gone = 0 AND (state NOT IN {_FINAL_SQL} OR (state = 'handed_off' AND ended = 0)"
                          " OR rediag_json IS NOT NULL) ORDER BY id")

    def past_resolved(self, trigger_id: str, limit: int = 3) -> list[Incident]:
        return self._rows("WHERE trigger_id = ? AND state = 'resolved' ORDER BY id DESC LIMIT ?", (trigger_id, limit))

    def record_diagnosis(self, now: float) -> None:
        self._db.execute("INSERT INTO diagnoses (at) VALUES (?)", (now,))

    def diagnoses_since(self, t: float) -> int:
        return self._db.execute("SELECT COUNT(*) FROM diagnoses WHERE at >= ?", (t,)).fetchone()[0]

    def record_action(self, action: str, now: float) -> None:
        self._db.execute("INSERT INTO actions (action, at) VALUES (?,?)", (action, now))

    def last_action_at(self, action: str) -> float | None:
        return self._db.execute("SELECT MAX(at) FROM actions WHERE action = ?", (action,)).fetchone()[0]
