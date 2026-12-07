"""SQLite WAL persistence, optimistic locking, and atomic JSON export."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Any, Callable


class KilnDomainError(Exception):
    """Base structured domain exception mapped to HTTP 4xx responses."""

    def __init__(self, error_code: str, message: str, http_status: int = 400, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.http_status = http_status
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": self.message,
            "detail": self.detail,
        }


class StaleContractVersionError(KilnDomainError):
    """Raised when an optimistic-locked contract mutation has an outdated expected_version."""

    def __init__(self, contract_key: str, expected_version: int, actual_version: int) -> None:
        super().__init__(
            error_code="E_STALE_CONTRACT_VERSION",
            message=(
                f"Contract '{contract_key}' optimistic lock conflict: "
                f"expected version {expected_version}, actual version {actual_version}"
            ),
            http_status=400,
            detail={
                "contract_key": contract_key,
                "expected_version": expected_version,
                "actual_version": actual_version,
            },
        )


class InvalidKilnInputError(KilnDomainError):
    """Raised when kiln telemetry or API request payloads violate schema contracts."""

    def __init__(self, message: str, error_code: str = "E_INVALID_KILN_INPUT", detail: dict[str, Any] | None = None) -> None:
        super().__init__(error_code=error_code, message=message, http_status=400, detail=detail)


@dataclass(frozen=True)
class ContractRow:
    contract_key: str
    version: int
    schema_version: int
    config_hash: str
    updated_at_utc: str
    operator: str
    notes: str


@dataclass(frozen=True)
class ExportOutcome:
    ok: bool
    target_path: str
    written_path: str
    fallback_used: bool
    error_code: str | None
    byte_count: int
    config_hash: str


def _default_config_dir() -> Path:
    env_dir = os.environ.get("TKF_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "configs"
        if candidate.is_dir():
            return candidate
    return Path.cwd() / "configs"


def load_kiln_configs(config_dir: str | Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load species catalog and feature contract policy JSON documents."""
    base = Path(config_dir) if config_dir is not None else _default_config_dir()
    species_path = base / "kiln_species_catalog.json"
    policy_path = base / "feature_contract_policy.json"
    with species_path.open("r", encoding="utf-8") as fh:
        species_catalog = json.load(fh)
    with policy_path.open("r", encoding="utf-8") as fh:
        contract_policy = json.load(fh)
    return species_catalog, contract_policy


def compute_config_hash(
    schema_version: int,
    species_catalog: dict[str, Any],
    contract_policy: dict[str, Any],
    extra_overrides: dict[str, Any] | None = None,
) -> str:
    """Compute canonical SHA-256 hash binding schema version, catalog, and policies."""
    canonical_obj = {
        "schema_version": int(schema_version),
        "species_catalog": species_catalog,
        "contract_policy": contract_policy,
        "extra_overrides": extra_overrides or {},
    }
    encoded = json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(target_path: str | Path, payload: dict[str, Any], config_hash: str) -> ExportOutcome:
    """Write JSON atomically via NamedTemporaryFile + os.replace with read-only path fallback."""
    dest = Path(target_path)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
    tmp_file_path: str | None = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=".tkf_export_",
            suffix=".tmp",
            delete=False,
        ) as tmp_fh:
            tmp_file_path = tmp_fh.name
            tmp_fh.write(serialized)
            tmp_fh.flush()
            os.fsync(tmp_fh.fileno())
        os.replace(tmp_file_path, str(dest))
        return ExportOutcome(
            ok=True,
            target_path=str(dest),
            written_path=str(dest),
            fallback_used=False,
            error_code=None,
            byte_count=len(serialized),
            config_hash=config_hash,
        )
    except OSError:
        if tmp_file_path and os.path.exists(tmp_file_path):
            try:
                os.unlink(tmp_file_path)
            except OSError:
                pass
        fallback_dir = Path(tempfile.gettempdir()) / "tkf_readonly_fallback"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        fallback_dest = fallback_dir / dest.name
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(fallback_dir),
            prefix=".tkf_fallback_",
            suffix=".tmp",
            delete=False,
        ) as fb_fh:
            fb_tmp = fb_fh.name
            fb_fh.write(serialized)
            fb_fh.flush()
            os.fsync(fb_fh.fileno())
        os.replace(fb_tmp, str(fallback_dest))
        return ExportOutcome(
            ok=False,
            target_path=str(dest),
            written_path=str(fallback_dest),
            fallback_used=True,
            error_code="E_EXPORT_READONLY_FALLBACK",
            byte_count=len(serialized),
            config_hash=config_hash,
        )


@dataclass
class ConfigInvalidationRegistry:
    """Broadcast registry ensuring downstream caches purge stale config_hash entries."""

    _subscribers: dict[str, Callable[[str, int], int]] = field(default_factory=dict)
    _events: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def register(self, subscriber_name: str, callback: Callable[[str, int], int]) -> None:
        with self._lock:
            self._subscribers[subscriber_name] = callback

    def notify(self, new_config_hash: str, schema_version: int) -> dict[str, int]:
        with self._lock:
            evicted: dict[str, int] = {}
            for name, fn in sorted(self._subscribers.items()):
                evicted[name] = int(fn(new_config_hash, schema_version))
            self._events.append(
                {
                    "config_hash": new_config_hash,
                    "schema_version": schema_version,
                    "evicted_counts": evicted,
                    "ts_utc": utc_now_iso(),
                }
            )
            return evicted

    def recent_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)


class WoodWalStore:
    """SQLite WAL store managing optimistic-locked contracts and feature audit archives."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_contract_versions (
                            contract_key TEXT PRIMARY KEY,
                            version INTEGER NOT NULL,
                            schema_version INTEGER NOT NULL,
                            config_hash TEXT NOT NULL,
                            updated_at_utc TEXT NOT NULL,
                            operator TEXT NOT NULL,
                            notes TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_contract_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            contract_key TEXT NOT NULL,
                            from_version INTEGER NOT NULL,
                            to_version INTEGER NOT NULL,
                            schema_version INTEGER NOT NULL,
                            config_hash TEXT NOT NULL,
                            action TEXT NOT NULL,
                            operator TEXT NOT NULL,
                            reason TEXT NOT NULL,
                            created_at_utc TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_feature_archive (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            kiln_id TEXT NOT NULL,
                            species TEXT NOT NULL,
                            schedule_ts_utc TEXT NOT NULL,
                            contract_version INTEGER NOT NULL,
                            schema_version INTEGER NOT NULL,
                            config_hash TEXT NOT NULL,
                            leakage_blocked_count INTEGER NOT NULL,
                            ood_reject_count INTEGER NOT NULL,
                            fallback_counts_json TEXT NOT NULL,
                            frame_summary_json TEXT NOT NULL,
                            created_at_utc TEXT NOT NULL
                        )
                        """
                    )
                    # ---- Published probe-reading recall subsystem --------
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_probe_readings (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            kiln_id TEXT NOT NULL,
                            zone_id TEXT NOT NULL,
                            probe_id TEXT NOT NULL,
                            ts_utc_sec REAL NOT NULL,
                            fingerprint TEXT NOT NULL,
                            assembly_batch_id INTEGER NOT NULL,
                            observed_at_utc TEXT NOT NULL,
                            UNIQUE(kiln_id, zone_id, probe_id, ts_utc_sec)
                        )
                        """
                    )
                    # Junction table: the same physical reading may feed many
                    # assembly batches; recall impact analysis must see all of them.
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_reading_observations (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            assembly_batch_id INTEGER NOT NULL,
                            kiln_id TEXT NOT NULL,
                            zone_id TEXT NOT NULL,
                            probe_id TEXT NOT NULL,
                            ts_utc_sec REAL NOT NULL,
                            UNIQUE(assembly_batch_id, kiln_id, zone_id, probe_id, ts_utc_sec)
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_probe_recalls (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            idempotency_key TEXT NOT NULL UNIQUE,
                            kiln_id TEXT NOT NULL,
                            zone_id TEXT NOT NULL,
                            probe_id TEXT NOT NULL,
                            ts_utc_sec REAL NOT NULL,
                            fingerprint TEXT NOT NULL,
                            reason TEXT NOT NULL,
                            operator TEXT NOT NULL,
                            created_at_utc TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_assembly_batches (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            payload_json TEXT NOT NULL,
                            config_hash TEXT NOT NULL,
                            archive_record_ids_json TEXT NOT NULL,
                            created_at_utc TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_zone_provenance (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            assembly_batch_id INTEGER NOT NULL,
                            archive_record_id INTEGER NOT NULL,
                            kiln_id TEXT NOT NULL,
                            zone_id TEXT NOT NULL,
                            schedule_ts_iso TEXT NOT NULL,
                            tier_used TEXT NOT NULL,
                            selected_probe_id TEXT NOT NULL,
                            source_reading_keys_json TEXT NOT NULL,
                            disposition TEXT NOT NULL DEFAULT 'PUBLISHED'
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS kiln_recall_impacts (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            recall_id INTEGER NOT NULL,
                            assembly_batch_id INTEGER NOT NULL,
                            archive_record_id INTEGER NOT NULL,
                            kiln_id TEXT NOT NULL,
                            zone_id TEXT NOT NULL,
                            disposition TEXT NOT NULL,
                            reason_code TEXT NOT NULL,
                            impacted_tier TEXT NOT NULL,
                            source_reading_keys_json TEXT NOT NULL,
                            created_at_utc TEXT NOT NULL,
                            UNIQUE(recall_id, assembly_batch_id, archive_record_id, zone_id)
                        )
                        """
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def ensure_contract(
        self,
        contract_key: str,
        default_schema_version: int,
        initial_config_hash: str,
        operator: str = "system_bootstrap",
        notes: str = "initial timber kiln contract",
    ) -> ContractRow:
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT * FROM kiln_contract_versions WHERE contract_key = ?",
                        (contract_key,),
                    ).fetchone()
                    if row is None:
                        now = utc_now_iso()
                        conn.execute(
                            """
                            INSERT INTO kiln_contract_versions
                            (contract_key, version, schema_version, config_hash, updated_at_utc, operator, notes)
                            VALUES (?, 1, ?, ?, ?, ?, ?)
                            """,
                            (contract_key, int(default_schema_version), initial_config_hash, now, operator, notes),
                        )
                        conn.execute(
                            """
                            INSERT INTO kiln_contract_history
                            (contract_key, from_version, to_version, schema_version, config_hash, action, operator, reason, created_at_utc)
                            VALUES (?, 0, 1, ?, ?, 'bootstrap', ?, ?, ?)
                            """,
                            (contract_key, int(default_schema_version), initial_config_hash, operator, notes, now),
                        )
                        row = conn.execute(
                            "SELECT * FROM kiln_contract_versions WHERE contract_key = ?",
                            (contract_key,),
                        ).fetchone()
                    conn.execute("COMMIT")
                    return self._row_to_contract(row)
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def get_contract(self, contract_key: str) -> ContractRow | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM kiln_contract_versions WHERE contract_key = ?",
                    (contract_key,),
                ).fetchone()
                return self._row_to_contract(row) if row is not None else None

    def transition_contract(
        self,
        contract_key: str,
        expected_version: int,
        target_schema_version: int,
        new_config_hash: str,
        action: str,
        operator: str,
        reason: str,
    ) -> ContractRow:
        """Atomically advance contract version under BEGIN IMMEDIATE optimistic lock."""
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT * FROM kiln_contract_versions WHERE contract_key = ?",
                        (contract_key,),
                    ).fetchone()
                    if row is None:
                        raise InvalidKilnInputError(
                            f"Contract '{contract_key}' is not initialized",
                            error_code="E_CONTRACT_NOT_FOUND",
                        )
                    actual_version = int(row["version"])
                    if actual_version != int(expected_version):
                        raise StaleContractVersionError(contract_key, int(expected_version), actual_version)
                    next_version = actual_version + 1
                    now = utc_now_iso()
                    cur = conn.execute(
                        """
                        UPDATE kiln_contract_versions
                        SET version = ?, schema_version = ?, config_hash = ?, updated_at_utc = ?, operator = ?, notes = ?
                        WHERE contract_key = ? AND version = ?
                        """,
                        (
                            next_version,
                            int(target_schema_version),
                            new_config_hash,
                            now,
                            operator,
                            reason,
                            contract_key,
                            actual_version,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise StaleContractVersionError(contract_key, int(expected_version), actual_version)
                    conn.execute(
                        """
                        INSERT INTO kiln_contract_history
                        (contract_key, from_version, to_version, schema_version, config_hash, action, operator, reason, created_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            contract_key,
                            actual_version,
                            next_version,
                            int(target_schema_version),
                            new_config_hash,
                            action,
                            operator,
                            reason,
                            now,
                        ),
                    )
                    updated = conn.execute(
                        "SELECT * FROM kiln_contract_versions WHERE contract_key = ?",
                        (contract_key,),
                    ).fetchone()
                    conn.execute("COMMIT")
                    return self._row_to_contract(updated)
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def list_contract_history(self, contract_key: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, contract_key, from_version, to_version, schema_version, config_hash, action, operator, reason, created_at_utc
                    FROM kiln_contract_history
                    WHERE contract_key = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (contract_key, int(limit)),
                ).fetchall()
                return [dict(r) for r in rows]

    def append_archive_record(
        self,
        kiln_id: str,
        species: str,
        schedule_ts_utc: str,
        contract_version: int,
        schema_version: int,
        config_hash: str,
        leakage_blocked_count: int,
        ood_reject_count: int,
        fallback_counts: dict[str, int],
        frame_summary: dict[str, Any],
    ) -> int:
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    now = utc_now_iso()
                    cur = conn.execute(
                        """
                        INSERT INTO kiln_feature_archive
                        (kiln_id, species, schedule_ts_utc, contract_version, schema_version, config_hash,
                         leakage_blocked_count, ood_reject_count, fallback_counts_json, frame_summary_json, created_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            kiln_id,
                            species,
                            schedule_ts_utc,
                            int(contract_version),
                            int(schema_version),
                            config_hash,
                            int(leakage_blocked_count),
                            int(ood_reject_count),
                            json.dumps(fallback_counts, sort_keys=True),
                            json.dumps(frame_summary, sort_keys=True),
                            now,
                        ),
                    )
                    row_id = int(cur.lastrowid)
                    conn.execute("COMMIT")
                    return row_id
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def query_archive_records(self, config_hash: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                if config_hash is not None:
                    rows = conn.execute(
                        """
                        SELECT * FROM kiln_feature_archive
                        WHERE config_hash = ?
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (config_hash, int(limit)),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM kiln_feature_archive
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (int(limit),),
                    ).fetchall()
                out: list[dict[str, Any]] = []
                for row in rows:
                    item = dict(row)
                    item["fallback_counts"] = json.loads(item.pop("fallback_counts_json"))
                    item["frame_summary"] = json.loads(item.pop("frame_summary_json"))
                    out.append(item)
                return out

    @staticmethod
    def _row_to_contract(row: sqlite3.Row) -> ContractRow:
        return ContractRow(
            contract_key=str(row["contract_key"]),
            version=int(row["version"]),
            schema_version=int(row["schema_version"]),
            config_hash=str(row["config_hash"]),
            updated_at_utc=str(row["updated_at_utc"]),
            operator=str(row["operator"]),
            notes=str(row["notes"]),
        )

    # ------------------------------------------------------------------
    # Published probe-reading recall persistence
    # ------------------------------------------------------------------
    def record_observed_readings(
        self,
        readings: Sequence[dict[str, Any]],
        assembly_batch_id: int,
    ) -> int:
        """Upsert every probe reading observed by an assembly batch.

        The canonical reading row keeps one identity/fingerprint (first
        observation wins; the fingerprint is identical by construction), while
        ``kiln_reading_observations`` records every batch that used the reading
        so recall impact analysis cannot miss later consumers.
        """
        if not readings:
            return 0
        now = utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    inserted = 0
                    for r in readings:
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO kiln_probe_readings
                            (kiln_id, zone_id, probe_id, ts_utc_sec, fingerprint,
                             assembly_batch_id, observed_at_utc)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                str(r["kiln_id"]),
                                str(r["zone_id"]),
                                str(r["probe_id"]),
                                float(r["ts_utc_sec"]),
                                str(r["fingerprint"]),
                                int(assembly_batch_id),
                                now,
                            ),
                        )
                        inserted += int(cur.rowcount)
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO kiln_reading_observations
                            (assembly_batch_id, kiln_id, zone_id, probe_id, ts_utc_sec)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                int(assembly_batch_id),
                                str(r["kiln_id"]),
                                str(r["zone_id"]),
                                str(r["probe_id"]),
                                float(r["ts_utc_sec"]),
                            ),
                        )
                    conn.execute("COMMIT")
                    return inserted
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def get_observed_reading(self, kiln_id: str, zone_id: str, probe_id: str, ts_utc_sec: float) -> dict[str, Any] | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM kiln_probe_readings
                    WHERE kiln_id = ? AND zone_id = ? AND probe_id = ? AND ts_utc_sec = ?
                    """,
                    (str(kiln_id), str(zone_id), str(probe_id), float(ts_utc_sec)),
                ).fetchone()
                return dict(row) if row is not None else None

    def list_batches_observing_reading(self, kiln_id: str, zone_id: str, probe_id: str, ts_utc_sec: float) -> list[int]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT assembly_batch_id FROM kiln_reading_observations
                    WHERE kiln_id = ? AND zone_id = ? AND probe_id = ? AND ts_utc_sec = ?
                    ORDER BY assembly_batch_id ASC
                    """,
                    (str(kiln_id), str(zone_id), str(probe_id), float(ts_utc_sec)),
                ).fetchall()
                return [int(r["assembly_batch_id"]) for r in rows]

    def list_withdrawn_reading_keys(self) -> set[tuple[str, str, str, float]]:
        """Snapshot of currently withdrawn readings; consulted under the recall lock."""
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT kiln_id, zone_id, probe_id, ts_utc_sec FROM kiln_probe_recalls"
                ).fetchall()
                return {
                    (str(r["kiln_id"]), str(r["zone_id"]), str(r["probe_id"]), float(r["ts_utc_sec"]))
                    for r in rows
                }

    def insert_recall(
        self,
        idempotency_key: str,
        kiln_id: str,
        zone_id: str,
        probe_id: str,
        ts_utc_sec: float,
        fingerprint: str,
        reason: str,
        operator: str,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO kiln_probe_recalls
                        (idempotency_key, kiln_id, zone_id, probe_id, ts_utc_sec,
                         fingerprint, reason, operator, created_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(idempotency_key),
                            str(kiln_id),
                            str(zone_id),
                            str(probe_id),
                            float(ts_utc_sec),
                            str(fingerprint),
                            str(reason),
                            str(operator),
                            now,
                        ),
                    )
                    recall_id = int(cur.lastrowid)
                    conn.execute("COMMIT")
                    return recall_id
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def get_recall_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM kiln_probe_recalls WHERE idempotency_key = ?",
                    (str(idempotency_key),),
                ).fetchone()
                return dict(row) if row is not None else None

    def get_recall(self, recall_id: int) -> dict[str, Any] | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM kiln_probe_recalls WHERE id = ?",
                    (int(recall_id),),
                ).fetchone()
                return dict(row) if row is not None else None

    def create_assembly_batch(self, payload: dict[str, Any], config_hash: str, archive_record_ids: Sequence[int]) -> int:
        now = utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO kiln_assembly_batches
                        (payload_json, config_hash, archive_record_ids_json, created_at_utc)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            json.dumps(payload, sort_keys=True, ensure_ascii=False),
                            str(config_hash),
                            json.dumps(list(archive_record_ids), sort_keys=True),
                            now,
                        ),
                    )
                    batch_id = int(cur.lastrowid)
                    conn.execute("COMMIT")
                    return batch_id
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def get_assembly_batch(self, batch_id: int) -> dict[str, Any] | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM kiln_assembly_batches WHERE id = ?",
                    (int(batch_id),),
                ).fetchone()
                if row is None:
                    return None
                item = dict(row)
                item["payload"] = json.loads(item.pop("payload_json"))
                item["archive_record_ids"] = json.loads(item.pop("archive_record_ids_json"))
                return item

    def record_zone_provenance(self, entries: Sequence[dict[str, Any]]) -> list[int]:
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    ids: list[int] = []
                    for e in entries:
                        cur = conn.execute(
                            """
                            INSERT INTO kiln_zone_provenance
                            (assembly_batch_id, archive_record_id, kiln_id, zone_id,
                             schedule_ts_iso, tier_used, selected_probe_id,
                             source_reading_keys_json, disposition)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                int(e["assembly_batch_id"]),
                                int(e["archive_record_id"]),
                                str(e["kiln_id"]),
                                str(e["zone_id"]),
                                str(e["schedule_ts_iso"]),
                                str(e["tier_used"]),
                                str(e["selected_probe_id"]),
                                json.dumps(list(e["source_reading_keys"]), sort_keys=True, ensure_ascii=False),
                                str(e.get("disposition", "PUBLISHED")),
                            ),
                        )
                        ids.append(int(cur.lastrowid))
                    conn.execute("COMMIT")
                    return ids
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def list_provenance_for_batches(self, batch_ids: Sequence[int]) -> list[dict[str, Any]]:
        ids = [int(b) for b in batch_ids]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT * FROM kiln_zone_provenance
                    WHERE assembly_batch_id IN ({placeholders})
                    ORDER BY id ASC
                    """,
                    ids,
                ).fetchall()
                out: list[dict[str, Any]] = []
                for row in rows:
                    item = dict(row)
                    item["source_reading_keys"] = json.loads(item.pop("source_reading_keys_json"))
                    out.append(item)
                return out

    def list_all_provenance(self) -> list[dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT * FROM kiln_zone_provenance ORDER BY id ASC").fetchall()
                out: list[dict[str, Any]] = []
                for row in rows:
                    item = dict(row)
                    item["source_reading_keys"] = json.loads(item.pop("source_reading_keys_json"))
                    out.append(item)
                return out

    def update_provenance_disposition(self, provenance_id: int, disposition: str) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "UPDATE kiln_zone_provenance SET disposition = ? WHERE id = ?",
                        (str(disposition), int(provenance_id)),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def insert_recall_impact(self, impact: dict[str, Any]) -> int:
        now = utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO kiln_recall_impacts
                        (recall_id, assembly_batch_id, archive_record_id, kiln_id, zone_id,
                         disposition, reason_code, impacted_tier, source_reading_keys_json, created_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            int(impact["recall_id"]),
                            int(impact["assembly_batch_id"]),
                            int(impact["archive_record_id"]),
                            str(impact["kiln_id"]),
                            str(impact["zone_id"]),
                            str(impact["disposition"]),
                            str(impact["reason_code"]),
                            str(impact["impacted_tier"]),
                            json.dumps(list(impact["source_reading_keys"]), sort_keys=True, ensure_ascii=False),
                            now,
                        ),
                    )
                    impact_id = int(cur.lastrowid) if cur.rowcount > 0 else -1
                    conn.execute("COMMIT")
                    return impact_id
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def list_impacts_for_recall(self, recall_id: int) -> list[dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM kiln_recall_impacts WHERE recall_id = ? ORDER BY id ASC",
                    (int(recall_id),),
                ).fetchall()
                out: list[dict[str, Any]] = []
                for row in rows:
                    item = dict(row)
                    item["source_reading_keys"] = json.loads(item.pop("source_reading_keys_json"))
                    out.append(item)
                return out

    def list_suspended_provenance(self) -> list[dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM kiln_zone_provenance WHERE disposition = 'SUSPENDED' ORDER BY id ASC"
                ).fetchall()
                out: list[dict[str, Any]] = []
                for row in rows:
                    item = dict(row)
                    item["source_reading_keys"] = json.loads(item.pop("source_reading_keys_json"))
                    out.append(item)
                return out
