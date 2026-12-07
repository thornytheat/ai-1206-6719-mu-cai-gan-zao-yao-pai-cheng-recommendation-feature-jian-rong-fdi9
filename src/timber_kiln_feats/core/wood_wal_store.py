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
