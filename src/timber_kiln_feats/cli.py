"""Pipeline orchestration and CLI entrypoints for timber_kiln_feats."""

from __future__ import annotations

import argparse
from dataclasses import asdict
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

    def assemble_features(self, payload: dict[str, Any]) -> dict[str, Any]:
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
                guard_reports.append((z_raw, leak_rep))

            # Collect chamber peer pool strictly from point-in-time allowed probes
            peer_pool: list[SensorCandidate] = []
            for _, leak_rep in guard_reports:
                for p in leak_rep.allowed_probes:
                    peer_pool.append(
                        SensorCandidate(
                            probe_id=p.probe_id,
                            zone_id=p.zone_id,
                            ts_utc_sec=p.ts_utc_sec,
                            dry_bulb_c=p.dry_bulb_c,
                            wet_bulb_c=p.wet_bulb_c,
                            core_mc_pct=p.core_mc_pct,
                            shell_mc_pct=p.shell_mc_pct,
                        )
                    )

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
                        "historical_crack_rate": leak_rep.historical_crack_rate,
                        "bridged_fields": bridged.fields,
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

        return {
            "ok": True,
            "active_contract": asdict(active),
            "target_schema_version": target_schema,
            "batch_size": batch_frame.batch_size,
            "padded_zone_width": batch_frame.padded_zone_width,
            "feature_names": list(batch_frame.feature_names),
            "leakage_blocked_total": leakage_total,
            "ood_reject_total": ood_total,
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
