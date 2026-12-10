"""Durable SQLite ledger for cavity samples, out-of-order fragments, and receipts.

The ledger is the reconciliation authority for family-mold mixed batches:

* Every physical sample gets a stable identity key
  ``(cavity_id, shot_id, zone_id, channel_id)`` so the same sample re-sent in a
  later batch (跨批重复采样) collapses instead of double-counting.
* Every transport fragment (乱序拆批) is recorded with its declared sequence so
  arrival order never affects the canonical reassembly.
* Every arbitration ruling is stored as a signed-content receipt (凭据) with
  its deterministic report digest; file-backed databases survive power restart
  and the whole received set can be rebuilt and re-reconciled.

The store uses the same pure-stdlib sqlite3 + WAL discipline as
``diecast_ckpt_db`` and may share a database file with it (separate tables).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

from diecast_cavity_align.shot_cycle_loader.models import CavityReading

from .models import MixArbitrationReport

LEDGER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cavity_sample_ledger (
    identity_key TEXT PRIMARY KEY,
    content_key TEXT NOT NULL,
    disposition TEXT NOT NULL,
    logical_batch_id TEXT NOT NULL DEFAULT '',
    cavity_id TEXT NOT NULL,
    shot_id TEXT NOT NULL,
    event_ts_ms INTEGER NOT NULL,
    ingest_ts_ms INTEGER NOT NULL,
    shard_id TEXT NOT NULL,
    zone_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    cavity_role TEXT NOT NULL,
    flag TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    flux_kw_m2 REAL NOT NULL,
    mold_temp_c REAL NOT NULL,
    coolant_flow_lpm REAL NOT NULL,
    first_batch_key TEXT NOT NULL,
    first_seen_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_csl_cavity_ts ON cavity_sample_ledger(cavity_id, event_ts_ms);
CREATE INDEX IF NOT EXISTS idx_csl_logical ON cavity_sample_ledger(logical_batch_id, disposition);
CREATE TABLE IF NOT EXISTS cavity_batch_fragments (
    batch_key TEXT PRIMARY KEY,
    logical_batch_id TEXT NOT NULL DEFAULT '',
    fragment_seq INTEGER NOT NULL DEFAULT 0,
    fragment_total INTEGER NOT NULL DEFAULT 1,
    arrival_seq INTEGER NOT NULL,
    packing_mode TEXT NOT NULL DEFAULT 'auto',
    sample_rows INTEGER NOT NULL DEFAULT 0,
    accepted_count INTEGER NOT NULL DEFAULT 0,
    masked_count INTEGER NOT NULL DEFAULT 0,
    future_count INTEGER NOT NULL DEFAULT 0,
    stale_count INTEGER NOT NULL DEFAULT 0,
    duplicate_dropped INTEGER NOT NULL DEFAULT 0,
    cross_batch_duplicates INTEGER NOT NULL DEFAULT 0,
    payload_digest TEXT NOT NULL DEFAULT '',
    report_digest TEXT NOT NULL DEFAULT '',
    decision_mode TEXT NOT NULL DEFAULT '',
    received_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cbf_logical ON cavity_batch_fragments(logical_batch_id, fragment_seq);
CREATE TABLE IF NOT EXISTS cavity_arbitration_receipts (
    receipt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_key TEXT NOT NULL,
    logical_batch_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'arbitration',
    decision_mode TEXT NOT NULL DEFAULT '',
    equivalence_passed INTEGER NOT NULL DEFAULT 0,
    report_digest TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_car_logical ON cavity_arbitration_receipts(logical_batch_id, kind, receipt_id);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def sample_identity_key(reading: CavityReading) -> str:
    """Stable identity of one physical cavity channel sample."""
    raw = "\x1f".join(
        (str(reading.cavity_id), str(reading.shot_id), str(reading.zone_id), str(reading.channel_id))
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sample_content_key(reading: CavityReading) -> str:
    """Content fingerprint including every metric and arrival metadata."""
    row = [
        str(reading.cavity_id),
        int(reading.event_ts_ms),
        str(reading.shot_id),
        int(reading.ingest_ts_ms),
        str(reading.shard_id),
        str(reading.zone_id),
        str(reading.channel_id),
        reading.cavity_role.value,
        f"{reading.flux_kw_m2:.12g}",
        f"{reading.mold_temp_c:.12g}",
        f"{reading.coolant_flow_lpm:.12g}",
        reading.flag.value,
        str(reading.rule_version),
    ]
    encoded = json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class CavitySampleLedger:
    """Thread-safe SQLite-backed content-addressed cavity sample reconciliation ledger."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")
        self._conn.executescript(LEDGER_SCHEMA_SQL)

    @property
    def db_path(self) -> str:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "CavitySampleLedger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Cursor]:
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            yield cur
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        finally:
            cur.close()

    # ------------------------------------------------------------------ writing

    def persist_arbitration(
        self,
        *,
        loaded: Any,
        report: MixArbitrationReport,
        fragment_seq: int = 0,
        fragment_total: int = 1,
        arrival_seq: int | None = None,
    ) -> dict[str, Any]:
        """Atomically merge a batch's samples, fragment record, and arbitration receipt."""
        now = _now_ms()
        batch_key = report.batch_key
        logical_id = report.logical_batch_id or ""
        rows_to_upsert: list[tuple[Any, ...]] = []
        cross_batch_duplicates = 0
        conflicting_repeats = 0
        inserted = 0

        partitions: Sequence[tuple[str, Sequence[CavityReading]]] = (
            ("accepted", loaded.accepted),
            ("masked", loaded.masked_out),
            ("future_fenced", loaded.future_fenced),
            ("stale_expired", loaded.stale_expired),
        )
        for disposition, readings in partitions:
            for reading in readings:
                identity = sample_identity_key(reading)
                content = sample_content_key(reading)
                rows_to_upsert.append(
                    (
                        identity,
                        content,
                        disposition,
                        logical_id,
                        str(reading.cavity_id),
                        reading.shot_id,
                        int(reading.event_ts_ms),
                        int(reading.ingest_ts_ms),
                        reading.shard_id,
                        reading.zone_id,
                        reading.channel_id,
                        reading.cavity_role.value,
                        reading.flag.value,
                        reading.rule_version,
                        float(reading.flux_kw_m2),
                        float(reading.mold_temp_c),
                        float(reading.coolant_flow_lpm),
                        batch_key,
                        now,
                    )
                )

        with self._lock, self._write_tx() as cur:
            for row in rows_to_upsert:
                identity = row[0]
                content = row[1]
                existing = cur.execute(
                    "SELECT content_key FROM cavity_sample_ledger WHERE identity_key = ?",
                    (identity,),
                ).fetchone()
                if existing is None:
                    cur.execute(
                        """
                        INSERT INTO cavity_sample_ledger (
                            identity_key, content_key, disposition, logical_batch_id, cavity_id,
                            shot_id, event_ts_ms, ingest_ts_ms, shard_id, zone_id, channel_id,
                            cavity_role, flag, rule_version, flux_kw_m2, mold_temp_c,
                            coolant_flow_lpm, first_batch_key, first_seen_ms
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        row,
                    )
                    inserted += 1
                else:
                    cross_batch_duplicates += 1
                    if str(existing["content_key"]) != content:
                        conflicting_repeats += 1
                    # Refresh disposition/logical grouping for the latest sighting but
                    # keep the first canonical sample's metrics as the reconciliation
                    # authority (first-write-wins identity dedup).
                    cur.execute(
                        """
                        UPDATE cavity_sample_ledger
                           SET disposition = ?, logical_batch_id = ?, content_key = ?
                         WHERE identity_key = ?
                        """,
                        (row[2], row[3], content if conflicting_repeats == 0 else existing["content_key"], identity),
                    )

            existing_frag = cur.execute(
                "SELECT arrival_seq FROM cavity_batch_fragments WHERE batch_key = ?",
                (batch_key,),
            ).fetchone()
            if arrival_seq is None:
                arrival_seq = int(
                    cur.execute("SELECT COALESCE(MAX(arrival_seq), 0) + 1 AS n FROM cavity_batch_fragments")
                    .fetchone()["n"]
                )
            counts = report.counts
            if existing_frag is None:
                cur.execute(
                    """
                    INSERT INTO cavity_batch_fragments (
                        batch_key, logical_batch_id, fragment_seq, fragment_total, arrival_seq,
                        packing_mode, sample_rows, accepted_count, masked_count, future_count,
                        stale_count, duplicate_dropped, cross_batch_duplicates, payload_digest,
                        report_digest, decision_mode, received_at_ms
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        batch_key,
                        logical_id,
                        int(fragment_seq),
                        max(1, int(fragment_total)),
                        int(arrival_seq),
                        report.packing_mode,
                        len(rows_to_upsert),
                        int(counts.get("accepted", len(loaded.accepted))),
                        int(counts.get("masked", len(loaded.masked_out))),
                        int(counts.get("future_fenced", len(loaded.future_fenced))),
                        int(counts.get("stale_expired", len(loaded.stale_expired))),
                        int(counts.get("duplicate_dropped", loaded.duplicate_dropped)),
                        cross_batch_duplicates,
                        loaded.batch_digest,
                        report.report_digest,
                        report.decision.mode,
                        now,
                    ),
                )
            else:
                cur.execute(
                    """
                    UPDATE cavity_batch_fragments SET
                        logical_batch_id=?, fragment_seq=?, fragment_total=?,
                        packing_mode=?, sample_rows=?, accepted_count=?, masked_count=?,
                        future_count=?, stale_count=?, duplicate_dropped=?,
                        cross_batch_duplicates=?, payload_digest=?, report_digest=?,
                        decision_mode=?
                     WHERE batch_key=?
                    """,
                    (
                        logical_id,
                        int(fragment_seq),
                        max(1, int(fragment_total)),
                        report.packing_mode,
                        len(rows_to_upsert),
                        int(counts.get("accepted", len(loaded.accepted))),
                        int(counts.get("masked", len(loaded.masked_out))),
                        int(counts.get("future_fenced", len(loaded.future_fenced))),
                        int(counts.get("stale_expired", len(loaded.stale_expired))),
                        int(counts.get("duplicate_dropped", loaded.duplicate_dropped)),
                        cross_batch_duplicates,
                        loaded.batch_digest,
                        report.report_digest,
                        report.decision.mode,
                        batch_key,
                    ),
                )

            receipt_json = json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True)
            cur.execute(
                """
                INSERT INTO cavity_arbitration_receipts (
                    batch_key, logical_batch_id, kind, decision_mode, equivalence_passed,
                    report_digest, report_json, created_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    batch_key,
                    logical_id,
                    "arbitration",
                    report.decision.mode,
                    1 if report.equivalence_passed else 0,
                    report.report_digest,
                    receipt_json,
                    now,
                ),
            )
            receipt_id = int(cur.execute("SELECT last_insert_rowid() AS rid").fetchone()["rid"])

        return {
            "receipt_id": receipt_id,
            "ledger_rows_written": len(rows_to_upsert),
            "ledger_inserted": inserted,
            "cross_batch_duplicates": cross_batch_duplicates,
            "conflicting_repeats": conflicting_repeats,
        }

    def persist_reconciliation(self, report: Any) -> int:
        """Store a reconciliation credential row."""
        now = _now_ms()
        with self._lock, self._write_tx() as cur:
            cur.execute(
                """
                INSERT INTO cavity_arbitration_receipts (
                    batch_key, logical_batch_id, kind, decision_mode, equivalence_passed,
                    report_digest, report_json, created_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    f"reconcile:{report.logical_batch_id or 'global'}",
                    report.logical_batch_id or "",
                    "reconciliation",
                    "reconcile",
                    1 if report.reconciled and report.digest_match else 0,
                    "|".join(f"{c}:{d}" for c, d in sorted(report.rebuilt_digests.items())),
                    json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
            return int(cur.execute("SELECT last_insert_rowid() AS rid").fetchone()["rid"])

    # ------------------------------------------------------------------ reading

    def _row_to_reading(self, row: sqlite3.Row) -> CavityReading:
        from diecast_cavity_align.shot_cycle_loader.models import CavityRole, ShotFlags

        try:
            role = CavityRole(str(row["cavity_role"]))
        except ValueError:
            role = CavityRole.FIXED_HALF
        try:
            flag = ShotFlags(str(row["flag"]))
        except ValueError:
            flag = ShotFlags.NORMAL
        return CavityReading(
            shot_id=str(row["shot_id"]),
            event_ts_ms=int(row["event_ts_ms"]),
            ingest_ts_ms=int(row["ingest_ts_ms"]),
            shard_id=str(row["shard_id"]),
            zone_id=str(row["zone_id"]),
            channel_id=str(row["channel_id"]),
            cavity_role=role,
            flux_kw_m2=float(row["flux_kw_m2"]),
            mold_temp_c=float(row["mold_temp_c"]),
            coolant_flow_lpm=float(row["coolant_flow_lpm"]),
            flag=flag,
            rule_version=str(row["rule_version"]),
            cavity_id=str(row["cavity_id"]),
        )

    def load_readings(
        self,
        *,
        disposition: str = "accepted",
        logical_batch_id: str | None = None,
        cavity_id: str | None = None,
    ) -> list[CavityReading]:
        """Rebuild canonical CavityReading objects from durable ledger rows."""
        sql = "SELECT * FROM cavity_sample_ledger WHERE disposition = ?"
        params: list[Any] = [disposition]
        if logical_batch_id is not None:
            sql += " AND logical_batch_id = ?"
            params.append(logical_batch_id)
        if cavity_id is not None:
            sql += " AND cavity_id = ?"
            params.append(cavity_id)
        sql += " ORDER BY event_ts_ms ASC, shot_id ASC, zone_id ASC, channel_id ASC, shard_id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_reading(r) for r in rows]

    def disposition_counts(self, logical_batch_id: str | None = None) -> dict[str, int]:
        sql = "SELECT disposition, COUNT(*) AS n FROM cavity_sample_ledger"
        params: list[Any] = []
        if logical_batch_id is not None:
            sql += " WHERE logical_batch_id = ?"
            params.append(logical_batch_id)
        sql += " GROUP BY disposition"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        counts = {str(r["disposition"]): int(r["n"]) for r in rows}
        for name in ("accepted", "masked", "future_fenced", "stale_expired"):
            counts.setdefault(name, 0)
        return counts

    def cavity_counts(self, logical_batch_id: str | None = None) -> dict[str, int]:
        sql = "SELECT cavity_id, COUNT(*) AS n FROM cavity_sample_ledger WHERE disposition='accepted'"
        params: list[Any] = []
        if logical_batch_id is not None:
            sql += " AND logical_batch_id = ?"
            params.append(logical_batch_id)
        sql += " GROUP BY cavity_id ORDER BY cavity_id"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return {str(r["cavity_id"]): int(r["n"]) for r in rows}

    def total_rows(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) AS n FROM cavity_sample_ledger").fetchone()["n"])

    def cross_batch_duplicate_count(self) -> int:
        """Total repeated identity sightings recorded across fragment submissions."""
        with self._lock:
            total = self._conn.execute(
                "SELECT COALESCE(SUM(cross_batch_duplicates), 0) AS n FROM cavity_batch_fragments"
            ).fetchone()
        return int(total["n"])

    def list_fragments(self, logical_batch_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM cavity_batch_fragments"
        params: list[Any] = []
        if logical_batch_id is not None:
            sql += " WHERE logical_batch_id = ?"
            params.append(logical_batch_id)
        sql += " ORDER BY arrival_seq ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def list_receipts(self, logical_batch_id: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM cavity_arbitration_receipts WHERE 1=1"
        params: list[Any] = []
        if logical_batch_id is not None:
            sql += " AND logical_batch_id = ?"
            params.append(logical_batch_id)
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY receipt_id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def latest_arbitration_receipt(self, logical_batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cavity_arbitration_receipts "
                "WHERE logical_batch_id = ? AND kind = 'arbitration' "
                "ORDER BY receipt_id DESC LIMIT 1",
                (logical_batch_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def receipt_report(self, receipt: dict[str, Any]) -> MixArbitrationReport | None:
        """Deserialize a stored receipt report JSON into a report-like dict (raw)."""
        try:
            return json.loads(str(receipt["report_json"]))
        except (ValueError, KeyError, TypeError):
            return None
