"""Pipeline orchestration and CLI entrypoints for timber_kiln_feats."""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sys
from typing import Any

from timber_kiln_feats.core import (
    InvalidKilnInputError,
    KilnDomainError,
    WoodWalStore,
    load_kiln_configs,
)
from timber_kiln_feats.humidity_welford import HumidityWelfordService
from timber_kiln_feats.kiln_frame_pack import (
    KilnFramePackService,
    KilnFrameSampleInput,
    ZoneFeatureVector,
)
from timber_kiln_feats.lumber_cut_guard import (
    DerivedFeatureEdge,
    LumberCutGuardService,
    ProbeReadingInput,
)
from timber_kiln_feats.probe_recall import (
    DISPOSITION_RECOMPUTE,
    ProbeReadingKey,
    ProbeRecallOutcome,
    ProbeRecallRequest,
    ProbeRecallService,
    RecomputeResolution,
)
from timber_kiln_feats.probe_recall.recall_ledger import (
    compute_reading_fingerprint,
    reading_key_dict,
)
from timber_kiln_feats.sensor_out_mux import SensorCandidate, SensorOutMuxService
from timber_kiln_feats.timber_feat_log import TimberFeatLogService
from timber_kiln_feats.wood_feat_vault import WoodFeatVaultService
from timber_kiln_feats.wood_ver_bridge import TimberSchemaInput, WoodVerBridgeService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_db_path() -> str:
    env_val = os.environ.get("TKF_DB_PATH", "").strip()
    if env_val:
        return env_val
    return str(_project_root() / "data" / "timber_kiln.sqlite3")


def _is_withdrawn(probe: Any, withdrawn: set[tuple[str, str, str, float]]) -> bool:
    """Match a point-in-time-allowed probe against the withdrawn reading set."""
    return (
        str(getattr(probe, "kiln_id", "")),
        str(getattr(probe, "zone_id", "")),
        str(getattr(probe, "probe_id", "")),
        float(getattr(probe, "ts_utc_sec", 0.0)),
    ) in withdrawn


class TimberKilnEngine:
    """End-to-end orchestrator wiring all 7 independent timber kiln subpackages."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
    ) -> None:
        self.species_catalog, self.contract_policy = load_kiln_configs(config_dir)
        self.store = WoodWalStore(db_path or _default_db_path())
        self.cut_guard = LumberCutGuardService()
        self.ver_bridge = WoodVerBridgeService(self.species_catalog)
        self.welford = HumidityWelfordService(
            epsilon=float(self.contract_policy.get("welford", {}).get("variance_epsilon", 1e-6))
        )
        self.sensor_mux = SensorOutMuxService(self.species_catalog, self.contract_policy)
        self.frame_packer = KilnFramePackService(self.welford)
        self.feat_log = TimberFeatLogService(self.store)
        self.recall = ProbeRecallService(self.store)
        self.vault = WoodFeatVaultService(
            store=self.store,
            bridge_service=self.ver_bridge,
            sensor_service=self.sensor_mux,
            log_service=self.feat_log,
            species_catalog=self.species_catalog,
            contract_policy=self.contract_policy,
        )
        self._bootstrap_welford_priors()

    def _bootstrap_welford_priors(self) -> None:
        """Seed baseline channel priors from species catalog so inference stays batch-invariant."""
        records: list[dict[str, float]] = []
        for sp_data in self.species_catalog.get("species", {}).values():
            db = float(sp_data["baseline_dry_bulb_c"])
            wb = float(sp_data["baseline_wet_bulb_c"])
            core = float(sp_data["baseline_core_mc_pct"])
            shell = float(sp_data["baseline_shell_mc_pct"])
            thick = max(1.0, float(sp_data["reference_thickness_mm"]))
            fsp = max(1.0, float(sp_data["fiber_saturation_pct"]))
            records.append(
                {
                    "dry_bulb_c": db,
                    "wet_bulb_c": wb,
                    "core_mc_pct": core,
                    "shell_mc_pct": shell,
                    "wet_bulb_depression_c": db - wb,
                    "emc_pct": 11.5,
                    "moisture_gradient_pct_per_mm": (core - shell) / thick,
                    "fiber_saturation_ratio": core / fsp,
                    "stress_index": 0.12,
                    "target_mc_delta": core - float(sp_data["target_core_mc_pct"]),
                }
            )
        all_fields = self.contract_policy["schema_generations"]["3"]["fields"]
        self.welford.observe_feature_dicts(records, all_fields)

    # ------------------------------------------------------------------
    # Probe reading recall entrypoints
    # ------------------------------------------------------------------
    def recall_probe_reading(
        self,
        kiln_id: str,
        zone_id: str,
        probe_id: str,
        ts_iso: str,
        reason: str,
        operator: str,
        idempotency_key: str,
        expected_fingerprint: str | None = None,
    ) -> ProbeRecallOutcome:
        """Withdraw a published reading and classify impacted schedule results."""
        ts_sec = self.cut_guard.parse_ts(ts_iso)
        request = ProbeRecallRequest(
            reading=ProbeReadingKey(
                kiln_id=str(kiln_id),
                zone_id=str(zone_id),
                probe_id=str(probe_id),
                ts_utc_sec=float(ts_sec),
            ),
            reason=str(reason),
            operator=str(operator),
            idempotency_key=str(idempotency_key),
            expected_fingerprint=expected_fingerprint,
        )
        return self.recall.withdraw_reading(request)

    def replay_assembly_batch(self, batch_id: int) -> dict[str, Any]:
        """Re-run an original assembly request with current withdrawals applied.

        The original request payload is loaded from the immutable batch snapshot,
        so retrospective review always reproduces the same inputs.  Two frames are
        returned for comparison: ``original`` is the stored archive row and
        ``replayed`` is the freshly assembled frame with withdrawn readings removed.
        """
        batch = self.store.get_assembly_batch(int(batch_id))
        if batch is None:
            raise InvalidKilnInputError(
                f"Assembly batch {batch_id} not found",
                error_code="E_RECALL_BATCH_NOT_FOUND",
            )
        replayed = self.assemble_features(batch["payload"])
        original_archive = self.store.query_archive_records(limit=10_000)
        original_rows = [r for r in original_archive if r["id"] in set(batch["archive_record_ids"])]
        original_rows.sort(key=lambda r: r["id"])
        return {
            "ok": True,
            "source_batch_id": int(batch_id),
            "replay_batch_id": replayed["assembly_batch_id"],
            "original_archive_record_ids": list(batch["archive_record_ids"]),
            "replay_archive_record_ids": replayed["archive_record_ids"],
            "original_archive": original_rows,
            "replayed": replayed,
        }

    def resolve_suspended_results(self) -> RecomputeResolution:
        """Replay every still-suspended zone result without withdrawn readings."""
        suspended = self.recall.list_suspended_results()
        if not suspended:
            return RecomputeResolution(
                assembly_batch_id=-1,
                archive_record_id=-1,
                replay_archive_record_id=None,
                replay_batch_id=None,
                resolved_zone_count=0,
                remaining_suspended_zone_count=0,
                zone_outcomes=(),
            )
        # Group suspended zones by their originating batch to replay once each.
        batch_ids = sorted({int(row["assembly_batch_id"]) for row in suspended})
        zone_outcomes: list[dict[str, Any]] = []
        last_replay_batch_id: int | None = None
        last_replay_archive_id: int | None = None
        for batch_id in batch_ids:
            replay = self.replay_assembly_batch(batch_id)
            last_replay_batch_id = replay["replay_batch_id"]
            last_replay_archive_id = (
                replay["replay_archive_record_ids"][0]
                if replay["replay_archive_record_ids"]
                else None
            )
            replay_frames = {
                f["kiln_id"]: f for f in replay["replayed"]["frames"]
            }
            for row in suspended:
                if int(row["assembly_batch_id"]) != batch_id:
                    continue
                frame = replay_frames.get(row["kiln_id"])
                diag = next(
                    (d for d in (frame["zone_diagnostics"] if frame else []) if d["zone_id"] == row["zone_id"]),
                    None,
                )
                new_tier = diag["tier_used"] if diag else "timber_species_baseline"
                # A replayed result is now based only on currently valid readings.
                self.store.update_provenance_disposition(int(row["id"]), DISPOSITION_RECOMPUTE)
                zone_outcomes.append(
                    {
                        "provenance_id": int(row["id"]),
                        "kiln_id": row["kiln_id"],
                        "zone_id": row["zone_id"],
                        "previous_tier": row["tier_used"],
                        "replayed_tier": new_tier,
                        "replay_batch_id": replay["replay_batch_id"],
                    }
                )
        remaining = len(self.recall.list_suspended_results())
        return RecomputeResolution(
            assembly_batch_id=batch_ids[0],
            archive_record_id=-1,
            replay_archive_record_id=last_replay_archive_id,
            replay_batch_id=last_replay_batch_id,
            resolved_zone_count=len(zone_outcomes),
            remaining_suspended_zone_count=remaining,
            zone_outcomes=tuple(zone_outcomes),
        )

    def _source_reading_keys(
        self,
        fb_res: Any,
        zone_cands: Sequence[SensorCandidate],
        peer_pool: Sequence[SensorCandidate],
        schedule_ts_utc: float,
        kiln_id: str,
    ) -> list[dict[str, Any]]:
        """Extract the published reading identities behind a fallback resolution."""
        if fb_res.tier_used == "live_probe":
            match = next((c for c in zone_cands if c.probe_id == fb_res.selected_probe_id), None)
            if match is None:
                return []
            return [reading_key_dict(kiln_id, match.zone_id, match.probe_id, match.ts_utc_sec)]
        if fb_res.tier_used == "chamber_peer_probe":
            # Mirror the engine's peer eligibility: sibling zones, fresh, non-OOD.
            selected_ids = {
                part.replace("PEER[", "").replace("]", "")
                for part in fb_res.selected_probe_id.split("+")
            } if fb_res.selected_probe_id.startswith("PEER[") else set()
            keys: list[dict[str, Any]] = []
            for peer in peer_pool:
                if peer.probe_id not in selected_ids:
                    continue
                keys.append(reading_key_dict(kiln_id, peer.zone_id, peer.probe_id, peer.ts_utc_sec))
            return keys
        # timber_species_baseline uses no physical probe reading.
        return []

    def assemble_features(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Assemble feature frames under the recall read lock.

        The read side blocks while a withdrawal is pending/active, and the
        withdrawn snapshot taken here guarantees no effective recall can leak
        a withdrawn reading into a frame published after it.
        """
        self.recall.begin_assembly()
        try:
            withdrawn_keys = self.recall.withdrawn_keys_snapshot()
            return self._assemble_features_impl(payload, withdrawn_keys)
        finally:
            self.recall.end_assembly()

    def _assemble_features_impl(
        self,
        payload: dict[str, Any],
        withdrawn_keys: set[tuple[str, str, str, float]],
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise InvalidKilnInputError("Payload must be a JSON object")
        kilns_raw = payload.get("kilns")
        if kilns_raw is None and "kiln_id" in payload:
            kilns_raw = [payload]
        if not isinstance(kilns_raw, list) or not kilns_raw:
            raise InvalidKilnInputError("Payload must provide non-empty 'kilns' list", error_code="E_EMPTY_KILNS")

        active = self.vault.get_active_contract()
        custom_edges: list[DerivedFeatureEdge] | None = None
        if "dag_edges" in payload:
            custom_edges = [
                DerivedFeatureEdge(str(e["upstream"]), str(e["downstream"]))
                for e in payload["dag_edges"]
            ]

        target_schema = int(payload.get("target_schema_version", active.schema_version))
        schema_fields = tuple(
            self.contract_policy["schema_generations"][str(target_schema)]["fields"]
        ) if str(target_schema) in self.contract_policy["schema_generations"] else active.schema_fields

        snapshot = self.welford.freeze_snapshot(schema_fields)
        samples: list[KilnFrameSampleInput] = []
        kiln_meta: list[dict[str, Any]] = []
        leakage_total = 0
        ood_total = 0
        withdrawn_filtered_total = 0
        observed_readings: list[dict[str, Any]] = []
        # Per-zone provenance accumulated in lock-step with diagnostics.
        provenance_entries: list[dict[str, Any]] = []
        tier_totals: dict[str, int] = {
            "live_probe": 0,
            "chamber_peer_probe": 0,
            "timber_species_baseline": 0,
        }

        for kiln in kilns_raw:
            if not isinstance(kiln, dict):
                raise InvalidKilnInputError("Each kiln entry must be an object")
            kiln_id = str(kiln.get("kiln_id", "")).strip()
            species = str(kiln.get("species", "")).strip()
            schedule_ts_iso = str(kiln.get("schedule_ts", "")).strip()
            if not kiln_id or not species or not schedule_ts_iso:
                raise InvalidKilnInputError(
                    "Each kiln requires kiln_id, species, and schedule_ts",
                    error_code="E_MISSING_KILN_FIELDS",
                )
            self.ver_bridge.get_envelope(species)
            thickness = float(kiln.get("board_thickness_mm", self.ver_bridge.get_envelope(species).reference_thickness_mm))
            lookback_sec = float(kiln.get("lookback_sec", 3600.0))
            zones_raw = kiln.get("zones", [])
            if not isinstance(zones_raw, list):
                raise InvalidKilnInputError(f"kiln '{kiln_id}' zones must be a list")

            # Step 1: point-in-time guard & DAG check across all zones in kiln
            guard_reports = []
            withdrawn_by_zone: dict[str, list[ProbeReadingInput]] = {}
            dag_acyclic = True
            for z_raw in zones_raw:
                req = self.cut_guard.build_zone_guard_request(
                    kiln_id=kiln_id,
                    zone_payload=z_raw,
                    schedule_ts_iso=schedule_ts_iso,
                    lookback_sec=lookback_sec,
                    dag_edges=custom_edges,
                )
                leak_rep, dag_rep = self.cut_guard.guard_zone_telemetry(req, raise_on_cycle=True)
                dag_acyclic = dag_acyclic and dag_rep.acyclic

                # Recall filter: readings withdrawn before this assembly started
                # must never enter a newly published feature frame.  They are
                # tracked separately rather than silently dropped.
                effective_probes: list[ProbeReadingInput] = []
                withdrawn_in_zone: list[ProbeReadingInput] = []
                for probe in leak_rep.allowed_probes:
                    if _is_withdrawn(probe, withdrawn_keys):
                        withdrawn_in_zone.append(probe)
                    else:
                        effective_probes.append(probe)
                withdrawn_filtered_total += len(withdrawn_in_zone)
                if withdrawn_in_zone:
                    withdrawn_by_zone[leak_rep.zone_id] = withdrawn_in_zone
                    leak_rep = replace(leak_rep, allowed_probes=tuple(effective_probes))
                guard_reports.append((z_raw, leak_rep))

            # Record every effective (non-withdrawn, point-in-time) reading the
            # pipeline actually observed, keyed for later recall matching.
            for _, leak_rep in guard_reports:
                for p in leak_rep.allowed_probes:
                    rk = reading_key_dict(kiln_id, p.zone_id, p.probe_id, p.ts_utc_sec)
                    observed_readings.append(
                        {
                            "kiln_id": kiln_id,
                            "zone_id": p.zone_id,
                            "probe_id": p.probe_id,
                            "ts_utc_sec": p.ts_utc_sec,
                            "fingerprint": compute_reading_fingerprint(
                                rk,
                                {
                                    "dry_bulb_c": float(p.dry_bulb_c),
                                    "wet_bulb_c": float(p.wet_bulb_c),
                                    "core_mc_pct": float(p.core_mc_pct),
                                    "shell_mc_pct": float(p.shell_mc_pct),
                                },
                            ),
                        }
                    )

            # Collect chamber peer pool strictly from effective allowed probes
            peer_pool: list[SensorCandidate] = []
            peer_index: dict[tuple[str, str, float], SensorCandidate] = {}
            for _, leak_rep in guard_reports:
                for p in leak_rep.allowed_probes:
                    cand = SensorCandidate(
                        probe_id=p.probe_id,
                        zone_id=p.zone_id,
                        ts_utc_sec=p.ts_utc_sec,
                        dry_bulb_c=p.dry_bulb_c,
                        wet_bulb_c=p.wet_bulb_c,
                        core_mc_pct=p.core_mc_pct,
                        shell_mc_pct=p.shell_mc_pct,
                    )
                    peer_pool.append(cand)
                    peer_index[(p.zone_id, p.probe_id, float(p.ts_utc_sec))] = cand

            # Step 2 & 3: 3-tier fallback + OOD check + schema version bridge per zone
            zone_vectors: list[ZoneFeatureVector] = []
            kiln_leak_blocked = 0
            kiln_ood_rejected = 0
            kiln_tiers: dict[str, int] = {
                "live_probe": 0,
                "chamber_peer_probe": 0,
                "timber_species_baseline": 0,
            }
            zone_diagnostics: list[dict[str, Any]] = []

            for z_raw, leak_rep in guard_reports:
                kiln_leak_blocked += leak_rep.leakage_blocked_count
                zone_cands = [
                    SensorCandidate(
                        probe_id=p.probe_id,
                        zone_id=p.zone_id,
                        ts_utc_sec=p.ts_utc_sec,
                        dry_bulb_c=p.dry_bulb_c,
                        wet_bulb_c=p.wet_bulb_c,
                        core_mc_pct=p.core_mc_pct,
                        shell_mc_pct=p.shell_mc_pct,
                    )
                    for p in leak_rep.allowed_probes
                ]
                fb_res = self.sensor_mux.resolve_zone(
                    zone_id=leak_rep.zone_id,
                    species=species,
                    schedule_ts_utc=leak_rep.schedule_ts_utc,
                    zone_probes=zone_cands,
                    chamber_peer_probes=peer_pool,
                    config_hash=active.config_hash,
                )
                kiln_tiers[fb_res.tier_used] = kiln_tiers.get(fb_res.tier_used, 0) + 1
                kiln_ood_rejected += len(fb_res.ood_rejected_probes)

                # Determine the exact published readings feeding this zone result:
                # live -> the single selected probe; peer -> the synthesized peer
                # set; baseline -> no physical reading (no recall impact).
                source_reading_keys = self._source_reading_keys(
                    fb_res=fb_res,
                    zone_cands=zone_cands,
                    peer_pool=peer_pool,
                    schedule_ts_utc=leak_rep.schedule_ts_utc,
                    kiln_id=kiln_id,
                )

                src_ver = int(z_raw.get("schema_version", 1))
                bridged = self.ver_bridge.convert(
                    TimberSchemaInput(
                        species=species,
                        source_version=src_ver,
                        target_version=target_schema,
                        dry_bulb_c=fb_res.dry_bulb_c,
                        wet_bulb_c=fb_res.wet_bulb_c,
                        core_mc_pct=fb_res.core_mc_pct,
                        shell_mc_pct=fb_res.shell_mc_pct,
                        board_thickness_mm=thickness,
                        config_hash=active.config_hash,
                    )
                )
                zone_vectors.append(
                    ZoneFeatureVector(
                        zone_id=leak_rep.zone_id,
                        raw_fields=bridged.fields,
                        tier_used=fb_res.tier_used,
                    )
                )
                zone_diagnostics.append(
                    {
                        "zone_id": leak_rep.zone_id,
                        "tier_used": fb_res.tier_used,
                        "status_code": fb_res.status_code,
                        "selected_probe_id": fb_res.selected_probe_id,
                        "calibrated_confidence": fb_res.calibrated_confidence,
                        "helmholtz_energy": fb_res.helmholtz_energy,
                        "ood_rejected_probes": list(fb_res.ood_rejected_probes),
                        "leakage_blocked_count": leak_rep.leakage_blocked_count,
                        "withdrawn_probe_ids": [p.probe_id for p in withdrawn_by_zone.get(leak_rep.zone_id, [])],
                        "source_reading_keys": source_reading_keys,
                        "historical_crack_rate": leak_rep.historical_crack_rate,
                        "bridged_fields": bridged.fields,
                    }
                )
                provenance_entries.append(
                    {
                        "kiln_id": kiln_id,
                        "zone_id": leak_rep.zone_id,
                        "schedule_ts_iso": schedule_ts_iso,
                        "tier_used": fb_res.tier_used,
                        "selected_probe_id": fb_res.selected_probe_id,
                        "source_reading_keys": source_reading_keys,
                    }
                )

            leakage_total += kiln_leak_blocked
            ood_total += kiln_ood_rejected
            for tier_k, cnt in kiln_tiers.items():
                tier_totals[tier_k] = tier_totals.get(tier_k, 0) + cnt

            samples.append(
                KilnFrameSampleInput(
                    kiln_id=kiln_id,
                    species=species,
                    schema_version=target_schema,
                    config_hash=active.config_hash,
                    zones=tuple(zone_vectors),
                )
            )
            kiln_meta.append(
                {
                    "kiln_id": kiln_id,
                    "species": species,
                    "schedule_ts": schedule_ts_iso,
                    "dag_acyclic": dag_acyclic,
                    "leakage_blocked_count": kiln_leak_blocked,
                    "ood_reject_count": kiln_ood_rejected,
                    "fallback_counts": kiln_tiers,
                    "zone_diagnostics": zone_diagnostics,
                }
            )

        # Step 4: batch-invariant packed frames
        batch_frame = self.frame_packer.pack_batch(samples, schema_fields, snapshot)

        # Step 5: record audit logs per kiln
        archive_ids: list[int] = []
        for meta, frame in zip(kiln_meta, batch_frame.frames):
            entry = self.feat_log.build_entry(
                kiln_id=meta["kiln_id"],
                species=meta["species"],
                schedule_ts_utc=meta["schedule_ts"],
                contract_version=active.version,
                schema_version=target_schema,
                config_hash=active.config_hash,
                leakage_blocked_count=meta["leakage_blocked_count"],
                ood_reject_count=meta["ood_reject_count"],
                fallback_counts=meta["fallback_counts"],
                frame_summary={
                    "valid_zone_count": frame.valid_zone_count,
                    "padded_zone_width": frame.padded_zone_width,
                    "pooled_mean": frame.pooled_mean,
                },
            )
            archive_ids.append(self.feat_log.record(entry))

        # Step 6: persist an immutable assembly snapshot plus reading
        # observations and per-zone provenance so recalls can (a) validate the
        # withdrawn reading, (b) classify every impacted schedule result, and
        # (c) replay the original request bit-for-bit during retrospective review.
        batch_id = self.store.create_assembly_batch(
            payload=payload,
            config_hash=active.config_hash,
            archive_record_ids=archive_ids,
        )
        self.store.record_observed_readings(observed_readings, assembly_batch_id=batch_id)
        archive_id_by_kiln = {meta["kiln_id"]: rid for meta, rid in zip(kiln_meta, archive_ids)}
        for prov in provenance_entries:
            prov["assembly_batch_id"] = batch_id
            prov["archive_record_id"] = archive_id_by_kiln[prov["kiln_id"]]
        self.store.record_zone_provenance(provenance_entries)

        return {
            "ok": True,
            "active_contract": asdict(active),
            "target_schema_version": target_schema,
            "assembly_batch_id": batch_id,
            "batch_size": batch_frame.batch_size,
            "padded_zone_width": batch_frame.padded_zone_width,
            "feature_names": list(batch_frame.feature_names),
            "leakage_blocked_total": leakage_total,
            "ood_reject_total": ood_total,
            "withdrawn_filtered_total": withdrawn_filtered_total,
            "fallback_tier_totals": tier_totals,
            "archive_record_ids": archive_ids,
            "frames": [
                {
                    "kiln_id": f.kiln_id,
                    "species": f.species,
                    "valid_zone_count": f.valid_zone_count,
                    "padded_zone_width": f.padded_zone_width,
                    "valid_mask": list(f.valid_mask),
                    "pooled_mean": f.pooled_mean,
                    "pooled_max": f.pooled_max,
                    "status_code": f.status_code,
                    "zone_diagnostics": m["zone_diagnostics"],
                }
                for f, m in zip(batch_frame.frames, kiln_meta)
            ],
        }


def _load_sample_json(rel_path: str) -> dict[str, Any]:
    path = Path(rel_path)
    if not path.is_file():
        path = _project_root() / rel_path
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def run_cli(argv: list[str] | None = None) -> dict[str, Any]:
    parser = argparse.ArgumentParser(prog="timber-kiln-feats", description="Timber kiln feature compatibility CLI")
    parser.add_argument("--db-path", default=_default_db_path(), help="SQLite WAL database path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal kiln chamber telemetry demo")
    sub.add_parser("degraded", help="Run degraded sensor dropout, leakage & OOD demo")

    p_asm = sub.add_parser("assemble", help="Assemble kiln feature frames from JSON input")
    p_asm.add_argument("--input", required=True, help="Path to kiln telemetry JSON")

    p_up = sub.add_parser("upgrade", help="Optimistically upgrade contract schema version")
    p_up.add_argument("--expected-version", type=int, required=True)
    p_up.add_argument("--target-version", type=int, required=True)
    p_up.add_argument("--operator", default="cli_operator")
    p_up.add_argument("--reason", default="cli schema upgrade")

    p_rb = sub.add_parser("rollback", help="Optimistically rollback contract schema version")
    p_rb.add_argument("--expected-version", type=int, required=True)
    p_rb.add_argument("--target-version", type=int, required=True)
    p_rb.add_argument("--operator", default="cli_operator")
    p_rb.add_argument("--reason", default="cli schema rollback")

    p_logs = sub.add_parser("logs", help="Query and optionally export audit archive logs")
    p_logs.add_argument("--limit", type=int, default=20)
    p_logs.add_argument("--export", default="", help="Optional JSON snapshot export path")

    p_recall = sub.add_parser("recall", help="Withdraw a published probe reading and classify impacts")
    p_recall.add_argument("--kiln-id", required=True)
    p_recall.add_argument("--zone-id", required=True)
    p_recall.add_argument("--probe-id", required=True)
    p_recall.add_argument("--ts", required=True, help="Reading timestamp (ISO-8601 with Z or offset)")
    p_recall.add_argument("--idempotency-key", required=True, help="Stable key making retries safe")
    p_recall.add_argument("--operator", default="cli_operator")
    p_recall.add_argument("--reason", default="cli probe reading recall")
    p_recall.add_argument("--expected-fingerprint", default=None)

    p_replay = sub.add_parser("replay", help="Replay an assembly batch with current withdrawals applied")
    p_replay.add_argument("--batch-id", type=int, required=True)

    p_resolve = sub.add_parser("resolve-suspended", help="Recompute all currently suspended zone results")

    args = parser.parse_args(argv)
    engine = TimberKilnEngine(db_path=args.db_path)

    if args.command == "demo":
        payload = _load_sample_json("sample_data/kiln_chamber_telemetry.json")
        return engine.assemble_features(payload)
    if args.command == "degraded":
        payload = _load_sample_json("sample_data/probe_dropout_scenarios.json")
        return engine.assemble_features(payload)
    if args.command == "assemble":
        payload = _load_sample_json(args.input)
        return engine.assemble_features(payload)
    if args.command == "upgrade":
        outcome = engine.vault.upgrade(
            expected_version=args.expected_version,
            target_schema_version=args.target_version,
            operator=args.operator,
            reason=args.reason,
        )
        return {"ok": True, "mutation": asdict(outcome)}
    if args.command == "rollback":
        outcome = engine.vault.rollback(
            expected_version=args.expected_version,
            target_schema_version=args.target_version,
            operator=args.operator,
            reason=args.reason,
        )
        return {"ok": True, "mutation": asdict(outcome)}
    if args.command == "logs":
        active = engine.vault.get_active_contract()
        summary = engine.feat_log.query_logs(active.config_hash, limit=args.limit)
        res: dict[str, Any] = {
            "ok": True,
            "active_config_hash": summary.active_config_hash,
            "total_returned": summary.total_returned,
            "total_leakage_blocked": summary.total_leakage_blocked,
            "total_ood_rejected": summary.total_ood_rejected,
            "fallback_totals": summary.fallback_totals,
            "records": list(summary.records),
        }
        if args.export:
            exp = engine.feat_log.export_snapshot(args.export, active.config_hash, limit=args.limit)
            res["export"] = asdict(exp)
        return res
    if args.command == "recall":
        outcome = engine.recall_probe_reading(
            kiln_id=args.kiln_id,
            zone_id=args.zone_id,
            probe_id=args.probe_id,
            ts_iso=args.ts,
            reason=args.reason,
            operator=args.operator,
            idempotency_key=args.idempotency_key,
            expected_fingerprint=args.expected_fingerprint,
        )
        return {"ok": True, "recall": asdict(outcome)}
    if args.command == "replay":
        return engine.replay_assembly_batch(args.batch_id)
    if args.command == "resolve-suspended":
        resolution = engine.resolve_suspended_results()
        return {"ok": True, "resolution": asdict(resolution)}
    raise InvalidKilnInputError(f"Unsupported command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    try:
        output = run_cli(argv)
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except KilnDomainError as exc:
        print(json.dumps({"ok": False, **exc.to_dict()}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
