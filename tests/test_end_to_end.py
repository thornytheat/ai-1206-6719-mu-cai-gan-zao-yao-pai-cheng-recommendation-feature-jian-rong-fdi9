"""End-to-end tests covering CLI subcommands, HTTP API server, and sample data."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from timber_kiln_feats.cli import run_cli
from timber_kiln_feats.server import create_server


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.sqlite3"
        self.project_root = Path(__file__).resolve().parents[1]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_pipeline_end_to_end(self) -> None:
        out = run_cli(["--db-path", str(self.db_path), "demo"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["batch_size"], 2)
        self.assertEqual(out["padded_zone_width"], 3)
        # KILN-OAK-01 has 1 future probe + 1 post-drying crack label
        self.assertEqual(out["leakage_blocked_total"], 2)
        self.assertEqual(out["ood_reject_total"], 0)
        self.assertEqual(len(out["archive_record_ids"]), 2)

    def test_cli_degraded_dropout_and_ood_pipeline(self) -> None:
        out = run_cli(["--db-path", str(self.db_path), "degraded"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["batch_size"], 2)
        self.assertGreaterEqual(out["leakage_blocked_total"], 1)
        self.assertGreaterEqual(out["ood_reject_total"], 1)
        tiers = out["fallback_tier_totals"]
        self.assertEqual(tiers["live_probe"], 1)
        self.assertEqual(tiers["chamber_peer_probe"], 2)
        self.assertEqual(tiers["timber_species_baseline"], 1)

    def test_cli_upgrade_rollback_and_logs_export(self) -> None:
        run_cli(["--db-path", str(self.db_path), "demo"])
        up = run_cli(
            ["--db-path", str(self.db_path), "upgrade", "--expected-version", "1", "--target-version", "3"]
        )
        self.assertTrue(up["ok"])
        self.assertEqual(up["mutation"]["new_version"], 2)
        self.assertEqual(up["mutation"]["new_schema_version"], 3)

        rb = run_cli(
            ["--db-path", str(self.db_path), "rollback", "--expected-version", "2", "--target-version", "2"]
        )
        self.assertEqual(rb["mutation"]["new_version"], 3)
        self.assertEqual(rb["mutation"]["new_schema_version"], 2)

        export_path = self.tmp_dir / "cli_logs_export.json"
        logs = run_cli(["--db-path", str(self.db_path), "logs", "--limit", "10", "--export", str(export_path)])
        self.assertTrue(logs["ok"])
        self.assertEqual(logs["total_returned"], 2)
        self.assertTrue(export_path.is_file())

    def test_http_server_full_roundtrip_and_version_propagation(self) -> None:
        srv = create_server(host="127.0.0.1", port=0, db_path=str(self.db_path))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                hash_v2 = health["config_hash"]

            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 6)

            sample_payload = json.loads(
                (self.project_root / "sample_data" / "kiln_chamber_telemetry.json").read_text(encoding="utf-8")
            )
            req = urllib.request.Request(
                f"{base}/api/timber/features",
                data=json.dumps(sample_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                feat_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(feat_res["active_contract"]["config_hash"], hash_v2)

            # Upgrade contract v2 -> v3 via HTTP
            up_req = urllib.request.Request(
                f"{base}/api/timber/schema/upgrade",
                data=json.dumps({"expected_version": 1, "target_schema_version": 3, "operator": "http_qa"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(up_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                up_res = json.loads(resp.read().decode("utf-8"))
                hash_v3 = up_res["mutation"]["new_config_hash"]
                self.assertNotEqual(hash_v2, hash_v3)

            # Verify logs endpoint reflects new active config_hash
            with urllib.request.urlopen(f"{base}/api/timber/logs?limit=5", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                logs_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(logs_res["active_config_hash"], hash_v3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_server_returns_400_on_malformed_and_stale_requests(self) -> None:
        srv = create_server(host="127.0.0.1", port=0, db_path=str(self.db_path))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            bad_req = urllib.request.Request(
                f"{base}/api/timber/features",
                data=b"{not-valid-json",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(ctx_bad.exception.code, 400)
            err_body = json.loads(ctx_bad.exception.read().decode("utf-8"))
            self.assertEqual(err_body["error_code"], "E_MALFORMED_JSON")

            stale_req = urllib.request.Request(
                f"{base}/api/timber/schema/upgrade",
                data=json.dumps({"expected_version": 99, "target_schema_version": 3}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_stale:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(ctx_stale.exception.code, 400)
            stale_body = json.loads(ctx_stale.exception.read().decode("utf-8"))
            self.assertEqual(stale_body["error_code"], "E_STALE_CONTRACT_VERSION")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_sample_contract_migrations_sequence(self) -> None:
        mig_path = self.project_root / "sample_data" / "species_contract_migrations.json"
        mig = json.loads(mig_path.read_text(encoding="utf-8"))
        steps = mig["upgrade_steps"]

        up_step = steps[0]
        up_out = run_cli(
            [
                "--db-path",
                str(self.db_path),
                "upgrade",
                "--expected-version",
                str(up_step["expected_version"]),
                "--target-version",
                str(up_step["target_schema_version"]),
            ]
        )
        self.assertEqual(up_out["mutation"]["new_version"], 2)

        rb_step = steps[2]
        rb_out = run_cli(
            [
                "--db-path",
                str(self.db_path),
                "rollback",
                "--expected-version",
                str(rb_step["expected_version"]),
                "--target-version",
                str(rb_step["target_schema_version"]),
            ]
        )
        self.assertEqual(rb_out["mutation"]["new_version"], 3)
        self.assertEqual(rb_out["mutation"]["new_schema_version"], 2)
