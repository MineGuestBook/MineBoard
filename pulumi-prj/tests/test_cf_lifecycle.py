"""Unit tests for pulumi-prj/scripts/cf_lifecycle.py (Python stdlib unittest)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import cf_lifecycle  # noqa: E402


class TestCfLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_token = os.environ.get("CLOUDFLARE_API_TOKEN")
        os.environ["CLOUDFLARE_API_TOKEN"] = "test-cf-token"

    def tearDown(self) -> None:
        if self._orig_token is None:
            os.environ.pop("CLOUDFLARE_API_TOKEN", None)
        else:
            os.environ["CLOUDFLARE_API_TOKEN"] = self._orig_token

    def test_noop_exits_zero(self) -> None:
        code = cf_lifecycle.main(["noop", "--label", "test"])
        self.assertEqual(code, 0)

    def test_empty_r2_paginates_and_preserves_slashes(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_api(method: str, path: str, **kwargs):
            calls.append((method, path))
            if method == "GET" and "cursor=" not in path:
                return 200, {
                    "success": True,
                    "result": [{"key": "avatars/user 1/pic.png"}],
                    "result_info": {"cursor": "page2-cursor"},
                }
            if method == "GET" and "cursor=page2-cursor" in path:
                return 200, {
                    "success": True,
                    "result": [{"key": "banners/retro.gif"}],
                    "result_info": {},
                }
            if method == "DELETE":
                return 200, {"success": True, "result": {}}
            raise AssertionError(f"Unexpected call: {method} {path}")

        with mock.patch.object(cf_lifecycle, "cf_api_request", side_effect=fake_api):
            code = cf_lifecycle.main(
                ["empty-r2", "--account-id", "acc123", "--bucket-name", "guestbook-avatars-dev"]
            )

        self.assertEqual(code, 0)
        self.assertIn(
            ("DELETE", "/accounts/acc123/r2/buckets/guestbook-avatars-dev/objects/avatars/user%201/pic.png"),
            calls,
        )
        self.assertIn(
            ("DELETE", "/accounts/acc123/r2/buckets/guestbook-avatars-dev/objects/banners/retro.gif"),
            calls,
        )

    def test_empty_r2_is_idempotent_on_404(self) -> None:
        with mock.patch.object(cf_lifecycle, "cf_api_request", return_value=(404, {})):
            code = cf_lifecycle.main(
                ["empty-r2", "--account-id", "acc123", "--bucket-name", "missing-bucket"]
            )
        self.assertEqual(code, 0)

    def test_delete_worker_uses_force_and_handles_404(self) -> None:
        with mock.patch.object(cf_lifecycle, "cf_api_request", return_value=(404, {})) as mocked:
            code = cf_lifecycle.main(
                ["delete-worker", "--account-id", "acc123", "--worker-name", "guestbook-backend-dev"]
            )
        self.assertEqual(code, 0)
        mocked.assert_called_once_with(
            "DELETE",
            "/accounts/acc123/workers/scripts/guestbook-backend-dev?force=true",
            token="test-cf-token",
            allow_404=True,
        )

    def test_purge_pages_skips_active_deployment_and_clears_others(self) -> None:
        remaining = [
            {"id": "dep-active"},
            {"id": "dep-old-1"},
            {"id": "dep-old-2"},
        ]
        deleted_ids: list[str] = []

        def fake_api(method: str, path: str, **kwargs):
            if method == "GET":
                return 200, {"success": True, "result": list(remaining), "result_info": {"total_pages": 1}}
            if method == "DELETE":
                dep_id = path.split("/deployments/")[1].split("?")[0]
                if dep_id == "dep-active":
                    raise cf_lifecycle.CloudflareApiError(400, "cannot delete active deployment")
                deleted_ids.append(dep_id)
                remaining[:] = [d for d in remaining if d["id"] != dep_id]
                return 200, {"success": True}
            raise AssertionError(f"Unexpected call: {method} {path}")

        with mock.patch.object(cf_lifecycle, "cf_api_request", side_effect=fake_api):
            code = cf_lifecycle.main(
                ["purge-pages", "--account-id", "acc123", "--project-name", "mineboard-guestbook-dev"]
            )

        self.assertEqual(code, 0)
        self.assertEqual(deleted_ids, ["dep-old-1", "dep-old-2"])

    def test_deploy_worker_runs_wrangler_and_syncs_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend_dir = Path(tmpdir)
            (backend_dir / "node_modules").mkdir()
            recorded_cmds: list[list[str]] = []
            synced_secrets: dict[str, str] = {}

            def fake_run(cmd: list[str], *, cwd: Path, env=None):
                recorded_cmds.append(cmd)
                if "secret" in cmd and "bulk" in cmd:
                    idx = cmd.index("bulk") + 1
                    synced_secrets.update(json.loads(Path(cmd[idx]).read_text(encoding="utf-8")))

            env_patch = {
                "MONGODB_URI": "mongodb+srv://test",
                "RESEND_API_KEY": "",
                "SETUP_TOKEN": "setup-123",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False), mock.patch.object(
                cf_lifecycle, "_run_subprocess", side_effect=fake_run
            ):
                code = cf_lifecycle.main(
                    [
                        "deploy-worker",
                        "--env",
                        "dev",
                        "--root-domain",
                        "nicolaspitz.dev",
                        "--app-url",
                        "https://dev.nicolaspitz.dev",
                        "--pages-origin",
                        "https://mineboard-guestbook-dev.pages.dev",
                        "--email-from",
                        "MineBoard <noreply@nicolaspitz.dev>",
                        "--backend-dir",
                        str(backend_dir),
                    ]
                )

        self.assertEqual(code, 0)
        self.assertEqual(len(recorded_cmds), 2)
        self.assertIn("deploy", recorded_cmds[0])
        self.assertIn("EMAIL_FROM:MineBoard <noreply@nicolaspitz.dev>", recorded_cmds[0])
        self.assertEqual(synced_secrets, {"MONGODB_URI": "mongodb+srv://test", "SETUP_TOKEN": "setup-123"})

    def test_deploy_pages_builds_and_deploys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            frontend_dir = root / "frontend"
            backend_dir = root / "backend"
            (frontend_dir / "node_modules").mkdir(parents=True)
            backend_dir.mkdir()

            recorded: list[tuple[list[str], dict[str, str] | None]] = []

            def fake_run(cmd: list[str], *, cwd: Path, env=None):
                recorded.append((cmd, env))

            with mock.patch.object(cf_lifecycle, "_run_subprocess", side_effect=fake_run):
                code = cf_lifecycle.main(
                    [
                        "deploy-pages",
                        "--project-name",
                        "mineboard-guestbook-dev",
                        "--branch",
                        "dev",
                        "--root-domain",
                        "nicolaspitz.dev",
                        "--frontend-dir",
                        str(frontend_dir),
                        "--backend-dir",
                        str(backend_dir),
                    ]
                )

        self.assertEqual(code, 0)
        self.assertEqual(len(recorded), 2)
        self.assertEqual(recorded[0][1], {"VITE_ROOT_DOMAIN": "nicolaspitz.dev"})
        self.assertIn("pages", recorded[1][0])
        self.assertIn("mineboard-guestbook-dev", recorded[1][0])

    def test_snapshot_captures_existing_worker_and_pages_ids(self) -> None:
        def fake_api(method: str, path: str, **kwargs):
            if "/workers/scripts/" in path:
                return 200, {
                    "success": True,
                    "result": {
                        "deployments": [
                            {"id": "dep-1", "versions": [{"version_id": "ver-abc-123", "percentage": 100}]}
                        ]
                    },
                }
            if "/pages/projects/" in path:
                return 200, {
                    "success": True,
                    "result": [
                        {"id": "pages-failed", "latest_stage": {"status": "failure"}},
                        {"id": "pages-ok-999", "latest_stage": {"status": "success"}},
                    ],
                }
            raise AssertionError(f"Unexpected call: {method} {path}")

        with tempfile.TemporaryDirectory() as tmpdir:
            snap_file = Path(tmpdir) / "snapshot.json"
            with mock.patch.object(cf_lifecycle, "cf_api_request", side_effect=fake_api):
                code = cf_lifecycle.main(
                    [
                        "snapshot",
                        "--env",
                        "dev",
                        "--account-id",
                        "acc123",
                        "--worker-name",
                        "guestbook-backend-dev",
                        "--project-name",
                        "mineboard-guestbook-dev",
                        "--output",
                        str(snap_file),
                    ]
                )
            data = json.loads(snap_file.read_text(encoding="utf-8"))

        self.assertEqual(code, 0)
        self.assertTrue(data["had_existing_env"])
        self.assertEqual(data["prev_worker_version_id"], "ver-abc-123")
        self.assertEqual(data["prev_pages_deployment_id"], "pages-ok-999")

    def test_snapshot_detects_new_environment_when_resources_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_file = Path(tmpdir) / "snapshot.json"
            with mock.patch.object(cf_lifecycle, "cf_api_request", return_value=(404, {})):
                code = cf_lifecycle.main(
                    [
                        "snapshot",
                        "--env",
                        "dev",
                        "--account-id",
                        "acc123",
                        "--worker-name",
                        "guestbook-backend-dev",
                        "--project-name",
                        "mineboard-guestbook-dev",
                        "--output",
                        str(snap_file),
                    ]
                )
            data = json.loads(snap_file.read_text(encoding="utf-8"))

        self.assertEqual(code, 0)
        self.assertFalse(data["had_existing_env"])
        self.assertIsNone(data["prev_worker_version_id"])
        self.assertIsNone(data["prev_pages_deployment_id"])

    def test_healthcheck_succeeds_and_fails_cleanly(self) -> None:
        def ok_get(url: str, **kwargs):
            if url.endswith("/health"):
                return 200, json.dumps({"status": "ok", "service": "guestbook-api"})
            return 200, "<!doctype html><html><body>MineBoard</body></html>"

        with mock.patch.object(cf_lifecycle, "_http_get", side_effect=ok_get):
            code = cf_lifecycle.main(
                [
                    "healthcheck",
                    "--app-url",
                    "https://dev.nicolaspitz.dev",
                    "--pages-origin",
                    "https://mineboard-guestbook-dev.pages.dev",
                    "--retries",
                    "2",
                    "--delay",
                    "0",
                ]
            )
        self.assertEqual(code, 0)

        with mock.patch.object(cf_lifecycle, "_http_get", return_value=(500, "Internal Error")):
            fail_code = cf_lifecycle.main(
                [
                    "healthcheck",
                    "--app-url",
                    "https://dev.nicolaspitz.dev",
                    "--retries",
                    "2",
                    "--delay",
                    "0",
                ]
            )
        self.assertEqual(fail_code, 1)

    def test_rollback_existing_env_reverts_worker_and_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            backend_dir = root / "backend"
            (backend_dir / "node_modules").mkdir(parents=True)
            snap_file = root / "snapshot.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "target_env": "dev",
                        "account_id": "acc123",
                        "worker_name": "guestbook-backend-dev",
                        "project_name": "mineboard-guestbook-dev",
                        "had_existing_env": True,
                        "prev_worker_version_id": "ver-prev-1",
                        "prev_pages_deployment_id": "pages-prev-2",
                    }
                ),
                encoding="utf-8",
            )

            recorded_cmds: list[list[str]] = []
            api_calls: list[tuple[str, str]] = []

            def fake_run(cmd: list[str], *, cwd: Path, env=None):
                recorded_cmds.append(cmd)

            def fake_api(method: str, path: str, **kwargs):
                api_calls.append((method, path))
                return 200, {"success": True}

            with mock.patch.object(cf_lifecycle, "_run_subprocess", side_effect=fake_run), mock.patch.object(
                cf_lifecycle, "cf_api_request", side_effect=fake_api
            ):
                code = cf_lifecycle.main(
                    [
                        "rollback",
                        "--snapshot",
                        str(snap_file),
                        "--backend-dir",
                        str(backend_dir),
                    ]
                )

        self.assertEqual(code, 0)
        self.assertEqual(len(recorded_cmds), 1)
        self.assertIn("rollback", recorded_cmds[0])
        self.assertIn("ver-prev-1", recorded_cmds[0])
        self.assertIn("--yes", recorded_cmds[0])
        self.assertEqual(
            api_calls,
            [("POST", "/accounts/acc123/pages/projects/mineboard-guestbook-dev/deployments/pages-prev-2/rollback")],
        )

    def test_rollback_brand_new_env_runs_pulumi_destroy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pulumi_dir = root / "pulumi-prj"
            pulumi_dir.mkdir()
            snap_file = root / "snapshot.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "target_env": "dev",
                        "account_id": "acc123",
                        "worker_name": "guestbook-backend-dev",
                        "project_name": "mineboard-guestbook-dev",
                        "had_existing_env": False,
                        "prev_worker_version_id": None,
                        "prev_pages_deployment_id": None,
                    }
                ),
                encoding="utf-8",
            )

            recorded_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], *, cwd: Path, env=None):
                recorded_cmds.append(cmd)

            with mock.patch.dict(os.environ, {"PULUMI_ACCESS_TOKEN": "pul-token"}, clear=False), mock.patch.object(
                cf_lifecycle, "_run_subprocess", side_effect=fake_run
            ):
                code = cf_lifecycle.main(
                    [
                        "rollback",
                        "--snapshot",
                        str(snap_file),
                        "--pulumi-dir",
                        str(pulumi_dir),
                    ]
                )

        self.assertEqual(code, 0)
        self.assertEqual(len(recorded_cmds), 1)
        self.assertIn("destroy", recorded_cmds[0])
        self.assertIn("--yes", recorded_cmds[0])

    def test_manual_rollback_picks_second_most_recent_deployments(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend_dir = Path(tmpdir) / "backend"
            (backend_dir / "node_modules").mkdir(parents=True)
            recorded_cmds: list[list[str]] = []
            rollback_calls: list[tuple[str, str]] = []

            def fake_run(cmd: list[str], *, cwd: Path, env=None):
                recorded_cmds.append(cmd)

            def fake_api(method: str, path: str, **kwargs):
                if method == "GET" and "/workers/scripts/" in path:
                    return 200, {
                        "result": [
                            {"versions": [{"version_id": "ver-broken"}]},
                            {"versions": [{"version_id": "ver-stable"}]},
                        ]
                    }
                if method == "GET" and "/pages/projects/" in path:
                    return 200, {
                        "result": [
                            {"id": "pages-broken", "latest_stage": {"status": "success"}},
                            {"id": "pages-stable", "latest_stage": {"status": "success"}},
                        ]
                    }
                if method == "POST" and path.endswith("/rollback"):
                    rollback_calls.append((method, path))
                    return 200, {"success": True}
                raise AssertionError(f"Unexpected call: {method} {path}")

            with mock.patch.object(cf_lifecycle, "_run_subprocess", side_effect=fake_run), mock.patch.object(
                cf_lifecycle, "cf_api_request", side_effect=fake_api
            ):
                code = cf_lifecycle.main(
                    [
                        "rollback",
                        "--manual",
                        "--env",
                        "prod",
                        "--account-id",
                        "acc123",
                        "--worker-name",
                        "guestbook-backend-prod",
                        "--project-name",
                        "mineboard-guestbook-prod",
                        "--backend-dir",
                        str(backend_dir),
                    ]
                )

        self.assertEqual(code, 0)
        self.assertIn("ver-stable", recorded_cmds[0])
        self.assertEqual(
            rollback_calls,
            [("POST", "/accounts/acc123/pages/projects/mineboard-guestbook-prod/deployments/pages-stable/rollback")],
        )


if __name__ == "__main__":
    unittest.main()
