"""Unit tests for homelab-smoke-test, homelab-lib.sh, and FlareSolverr compose headroom."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

import yaml


REPO_ROOT = Path(__file__).resolve().parents[4]
OPS_BIN = REPO_ROOT / "servers/home-server/ops/bin"
LIB_SH = OPS_BIN / "homelab-lib.sh"
SMOKE_SCRIPT = OPS_BIN / "homelab-smoke-test"
COMPOSE_FILE = REPO_ROOT / "servers/home-server/compose/docker-compose.yml"


def _extract_shell_func(text: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}\(\) \{{.*?^\}}", text, flags=re.MULTILINE | re.DOTALL)
    if not match:
        raise AssertionError(f"Function {name}() not found")
    return match.group(0)


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _run_bash(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-uo", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class TestHomelabLib(unittest.TestCase):
    def _eval_lib(self, base: dict, now: dict) -> tuple[list[str], list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            base_file = _write_json(tmp_path / "base.json", base)
            now_file = _write_json(tmp_path / "now.json", now)
            res = _run_bash(
                f'. "{LIB_SH}"\n'
                f'regressions "{base_file}" "{now_file}"\n'
                "printf -- '---\\n'\n"
                f'blamed_apps "{base_file}" "{now_file}"\n'
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            reg_part, blame_part = res.stdout.split("---\n", 1)
            regs = [line for line in reg_part.splitlines() if line]
            blamed = [line for line in blame_part.splitlines() if line]
            return regs, blamed

    def test_partial_indexer_warn_is_not_regression(self) -> None:
        base = {
            "checks": [
                {"name": "indexer:prowlarr:api", "status": "OK", "blames": ["prowlarr", "flaresolverr"]},
                {"name": "indexer:prowlarr:1", "status": "OK", "blames": []},
                {"name": "indexer:prowlarr:4", "status": "OK", "blames": []},
                {"name": "indexer:prowlarr:11", "status": "OK", "blames": []},
                {
                    "name": "indexer:prowlarr:working",
                    "status": "OK",
                    "blames": ["prowlarr", "flaresolverr", "gluetun"],
                },
            ]
        }
        now = {
            "checks": [
                {"name": "indexer:prowlarr:api", "status": "OK", "blames": ["prowlarr", "flaresolverr"]},
                {"name": "indexer:prowlarr:1", "status": "OK", "blames": []},
                {"name": "indexer:prowlarr:4", "status": "WARN", "blames": []},
                {"name": "indexer:prowlarr:11", "status": "WARN", "blames": []},
                {
                    "name": "indexer:prowlarr:working",
                    "status": "OK",
                    "blames": ["prowlarr", "flaresolverr", "gluetun"],
                },
            ]
        }
        regs, blamed = self._eval_lib(base, now)
        self.assertEqual(regs, [])
        self.assertEqual(blamed, [])

    def test_total_indexer_outage_blames_vpn_stack(self) -> None:
        base = {
            "checks": [
                {"name": "indexer:prowlarr:api", "status": "OK", "blames": ["prowlarr", "flaresolverr"]},
                {"name": "indexer:prowlarr:4", "status": "OK", "blames": []},
                {
                    "name": "indexer:prowlarr:working",
                    "status": "OK",
                    "blames": ["prowlarr", "flaresolverr", "gluetun"],
                },
            ]
        }
        now = {
            "checks": [
                {"name": "indexer:prowlarr:api", "status": "OK", "blames": ["prowlarr", "flaresolverr"]},
                {"name": "indexer:prowlarr:4", "status": "WARN", "blames": []},
                {
                    "name": "indexer:prowlarr:working",
                    "status": "FAIL",
                    "blames": ["prowlarr", "flaresolverr", "gluetun"],
                },
            ]
        }
        regs, blamed = self._eval_lib(base, now)
        self.assertEqual(regs, ["indexer:prowlarr:working"])
        self.assertEqual(blamed, ["flaresolverr", "gluetun", "prowlarr"])

    def test_api_failure_excludes_individual_ids(self) -> None:
        base = {
            "checks": [
                {"name": "indexer:prowlarr:api", "status": "OK", "blames": ["prowlarr", "flaresolverr"]},
                {"name": "indexer:prowlarr:1", "status": "OK", "blames": []},
                {"name": "indexer:prowlarr:11", "status": "OK", "blames": []},
                {
                    "name": "indexer:prowlarr:working",
                    "status": "OK",
                    "blames": ["prowlarr", "flaresolverr", "gluetun"],
                },
            ]
        }
        now = {
            "checks": [
                {"name": "indexer:prowlarr:api", "status": "FAIL", "blames": ["prowlarr", "flaresolverr"]},
            ]
        }
        regs, blamed = self._eval_lib(base, now)
        self.assertEqual(regs, ["indexer:prowlarr:api", "indexer:prowlarr:working"])
        self.assertEqual(blamed, ["flaresolverr", "prowlarr"])

    def test_app_down_blame_isolation(self) -> None:
        base = {
            "checks": [
                {"name": "web:prowlarr", "status": "OK", "blames": ["prowlarr", "gluetun"]},
                {"name": "indexer:prowlarr:api", "status": "OK", "blames": ["prowlarr", "flaresolverr"]},
            ]
        }
        now = {
            "checks": [
                {"name": "web:prowlarr", "status": "FAIL", "blames": ["prowlarr"]},
                {"name": "indexer:prowlarr:api", "status": "FAIL", "blames": ["prowlarr"]},
            ]
        }
        regs, blamed = self._eval_lib(base, now)
        self.assertEqual(regs, ["web:prowlarr", "indexer:prowlarr:api"])
        self.assertEqual(blamed, ["prowlarr"])

    def test_sonarr_total_indexer_failure_blames_expected_apps(self) -> None:
        base = {
            "checks": [
                {
                    "name": "indexer:sonarr:working",
                    "status": "OK",
                    "blames": ["sonarr", "prowlarr", "flaresolverr", "gluetun"],
                },
            ]
        }
        now = {
            "checks": [
                {
                    "name": "indexer:sonarr:working",
                    "status": "FAIL",
                    "blames": ["sonarr", "prowlarr", "flaresolverr", "gluetun"],
                },
            ]
        }
        regs, blamed = self._eval_lib(base, now)
        self.assertEqual(regs, ["indexer:sonarr:working"])
        self.assertEqual(blamed, ["flaresolverr", "gluetun", "prowlarr", "sonarr"])

    def test_send_summary_includes_warnings_from_latest_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            quarantine = tmp_path / "quarantine.json"
            last_result = tmp_path / "last-result"
            quarantine.write_text("{}", encoding="utf-8")

            lib_copy = tmp_path / "homelab-lib.sh"
            lib_text = LIB_SH.read_text(encoding="utf-8")
            lib_text = lib_text.replace(
                "readonly QUARANTINE=/var/lib/homelab-update/quarantine.json",
                f"readonly QUARANTINE={quarantine}",
            )
            lib_text = lib_text.replace(
                "readonly LAST_RESULT=/var/lib/homelab-update/last-result",
                f"readonly LAST_RESULT={last_result}",
            )
            lib_copy.write_text(lib_text, encoding="utf-8")

            run_dir = tmp_path / "run-test"
            run_dir.mkdir()
            (run_dir / "start-epoch").write_text(str(int(time.time()) - 120), encoding="utf-8")
            (run_dir / "snapshot-id").write_text("abc12345", encoding="utf-8")
            (run_dir / "apt-count").write_text("3", encoding="utf-8")
            (run_dir / "kernel-before").write_text("6.12.122", encoding="utf-8")
            (run_dir / "updated.tsv").write_text("", encoding="utf-8")
            (run_dir / "rolled-back.txt").write_text("", encoding="utf-8")

            _write_json(
                run_dir / "after.json",
                {"checks": [{"name": "indexer:prowlarr:1", "status": "WARN", "blames": []}]},
            )
            _write_json(
                run_dir / "after-rollback.json",
                {
                    "checks": [
                        {"name": "indexer:prowlarr:4", "status": "WARN", "blames": []},
                        {"name": "indexer:prowlarr:11", "status": "WARN", "blames": []},
                    ]
                },
            )

            notified = tmp_path / "notified.txt"
            res = _run_bash(
                f'. "{lib_copy}"\n'
                f'notify() {{ printf "%s\\n" "$*" > "{notified}"; }}\n'
                f'send_summary "{run_dir}" "Update finished OK."\n'
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            msg = notified.read_text(encoding="utf-8")
            self.assertIn("Warnings: indexer:prowlarr:4 indexer:prowlarr:11", msg)
            self.assertNotIn("indexer:prowlarr:1 ", msg)
            self.assertIn("Duration:", msg)
            self.assertTrue(last_result.is_file())


class TestSmokeIndexerChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        smoke_text = SMOKE_SCRIPT.read_text(encoding="utf-8")
        cls.record_fn = _extract_shell_func(smoke_text, "record")
        cls.indexer_fn = _extract_shell_func(smoke_text, "indexer_checks")

    def _run_indexer_checks(
        self,
        app: str,
        port: str,
        api: str,
        mock_body: str,
        *,
        web_ok: str = " prowlarr sonarr radarr ",
        inject_fail: str = "",
    ) -> tuple[int, list[dict], str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tsv = tmp_path / "checks.tsv"
            json_out = tmp_path / "checks.json"
            timeout_log = tmp_path / "timeout.log"
            body_file = tmp_path / "body.json"
            body_file.write_text(mock_body, encoding="utf-8")
            tsv.write_text("", encoding="utf-8")

            script = (
                f'INJECT="{inject_fail}"\n'
                "FAILS=0\n"
                'HOST_IP="192.168.31.218"\n'
                f'WEB_OK="{web_ok}"\n'
                f'TSV="{tsv}"\n'
                "is_running() { return 0; }\n"
                f'api_post() {{ printf "%s\\n" "${{3:-}}" > "{timeout_log}"; cat "{body_file}"; }}\n'
                f"{self.record_fn}\n"
                f"{self.indexer_fn}\n"
                f'indexer_checks "{app}" "{port}" "{api}"\n'
                'printf "FAILS=%d\\n" "$FAILS"\n'
                f"""jq -R -s '{{checks: [split("\\n")[] | select(length > 0) | split("\\t") | {{name: .[0], status: .[1], blames: (.[2] | split(",")), detail: (.[3] // "")}}]}}' "{tsv}" > "{json_out}"\n"""
            )
            res = _run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            fails_match = re.search(r"^FAILS=(\d+)$", res.stdout, flags=re.MULTILINE)
            self.assertIsNotNone(fails_match, msg=res.stdout)
            fails = int(fails_match.group(1))
            data = json.loads(json_out.read_text(encoding="utf-8"))
            recorded_timeout = timeout_log.read_text(encoding="utf-8").strip() if timeout_log.exists() else ""
            return fails, data["checks"], recorded_timeout

    def test_partial_failure_records_warn_and_passes_working(self) -> None:
        payload = json.dumps(
            [
                {"id": 1, "isValid": True},
                {"id": 3, "isValid": True},
                {"id": 4, "isValid": False},
                {"id": 8, "isValid": True},
                {"id": 9, "isValid": True},
                {"id": 10, "isValid": True},
                {"id": 11, "isValid": False},
            ]
        )
        fails, checks, timeout = self._run_indexer_checks("prowlarr", "9696", "v1", payload)
        self.assertEqual(timeout, "420")
        self.assertEqual(fails, 0)
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["indexer:prowlarr:api"]["status"], "OK")
        self.assertEqual(by_name["indexer:prowlarr:4"]["status"], "WARN")
        self.assertEqual(by_name["indexer:prowlarr:4"]["blames"], [])
        self.assertEqual(by_name["indexer:prowlarr:11"]["status"], "WARN")
        self.assertEqual(by_name["indexer:prowlarr:11"]["blames"], [])
        self.assertEqual(by_name["indexer:prowlarr:working"]["status"], "OK")
        self.assertEqual(by_name["indexer:prowlarr:working"]["detail"], "5/7 indexers OK (warn: 4 11)")
        self.assertEqual(
            by_name["indexer:prowlarr:working"]["blames"],
            ["prowlarr", "flaresolverr", "gluetun"],
        )

    def test_total_failure_fails_working_check(self) -> None:
        payload = json.dumps([{"id": 4, "isValid": False}, {"id": 11, "isValid": False}])
        fails, checks, timeout = self._run_indexer_checks("prowlarr", "9696", "v1", payload)
        self.assertEqual(timeout, "420")
        self.assertEqual(fails, 1)
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["indexer:prowlarr:working"]["status"], "FAIL")
        self.assertEqual(by_name["indexer:prowlarr:working"]["detail"], "0/2 indexers answered")
        self.assertEqual(
            by_name["indexer:prowlarr:working"]["blames"],
            ["prowlarr", "flaresolverr", "gluetun"],
        )

    def test_non_array_response_fails_api_only(self) -> None:
        fails, checks, timeout = self._run_indexer_checks("prowlarr", "9696", "v1", "")
        self.assertEqual(timeout, "420")
        self.assertEqual(fails, 1)
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["name"], "indexer:prowlarr:api")
        self.assertEqual(checks[0]["status"], "FAIL")
        self.assertEqual(checks[0]["blames"], ["prowlarr", "flaresolverr"])

    def test_inject_fail_skips_empty_blame_advisory_checks(self) -> None:
        payload = json.dumps([{"id": 1, "isValid": True}, {"id": 4, "isValid": False}])
        fails, checks, _ = self._run_indexer_checks(
            "prowlarr", "9696", "v1", payload, inject_fail="prowlarr"
        )
        self.assertEqual(fails, 2)
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["indexer:prowlarr:api"]["status"], "FAIL")
        self.assertEqual(by_name["indexer:prowlarr:working"]["status"], "FAIL")
        self.assertEqual(by_name["indexer:prowlarr:1"]["status"], "OK")
        self.assertEqual(by_name["indexer:prowlarr:4"]["status"], "WARN")

    def test_sonarr_blames_when_prowlarr_down_vs_up(self) -> None:
        payload = json.dumps([{"id": 2, "isValid": False}])
        _, checks_up, _ = self._run_indexer_checks("sonarr", "8989", "v3", payload)
        by_up = {c["name"]: c for c in checks_up}
        self.assertEqual(by_up["indexer:sonarr:api"]["blames"], ["sonarr", "prowlarr"])
        self.assertEqual(
            by_up["indexer:sonarr:working"]["blames"],
            ["sonarr", "prowlarr", "flaresolverr", "gluetun"],
        )

        _, checks_down, _ = self._run_indexer_checks(
            "sonarr", "8989", "v3", "", web_ok=" sonarr "
        )
        self.assertEqual(checks_down[0]["blames"], ["gluetun", "prowlarr"])


class TestFlareSolverrComposeHeadroom(unittest.TestCase):
    def test_flaresolverr_limits_and_network_mode(self) -> None:
        data = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
        fs = data["services"]["flaresolverr"]
        self.assertEqual(fs["shm_size"], "512m")
        self.assertEqual(fs["deploy"]["resources"]["limits"]["memory"], "2G")
        self.assertEqual(fs["network_mode"], "service:gluetun")


if __name__ == "__main__":
    unittest.main()
