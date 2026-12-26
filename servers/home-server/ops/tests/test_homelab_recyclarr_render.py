#!/usr/bin/env python3
"""Unit tests for homelab-recyclarr-render, repo recyclarr.yml, and homelab-deploy."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[4]
OPS_BIN = REPO_ROOT / "servers/home-server/ops/bin"
RENDER_PATH = OPS_BIN / "homelab-recyclarr-render"
DIAG_PATH = OPS_BIN / "homelab-agent-diag"
DEPLOY_PATH = OPS_BIN / "homelab-deploy"
REPO_RECYCLARR_YML = REPO_ROOT / "servers/home-server/recyclarr/recyclarr.yml"


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


render = _load_module("homelab_recyclarr_render", RENDER_PATH)
diag = _load_module("homelab_agent_diag_for_recyclarr", DIAG_PATH)


class TestRepoRecyclarrYaml(unittest.TestCase):
    def test_formatting_invariants_and_values(self):
        raw = REPO_RECYCLARR_YML.read_text(encoding="utf-8")
        self.assertNotIn("\t", raw)
        self.assertNotIn("\r", raw)
        self.assertTrue(raw.endswith("\n"))
        for lineno, line in enumerate(raw.splitlines(), start=1):
            self.assertEqual(line, line.rstrip(" \t"), f"Trailing whitespace on line {lineno}")

        parsed = render.validate_yaml_text(raw, label="repo recyclarr.yml")
        self.assertIsInstance(parsed["radarr"]["radarr_main"]["api_key"], render.SecretRef)
        self.assertIsInstance(parsed["sonarr"]["sonarr_main"]["api_key"], render.SecretRef)

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td)
            (cfg_dir / "recyclarr").mkdir(parents=True)
            (cfg_dir / "recyclarr/recyclarr.yml").write_text(raw, encoding="utf-8")
            env = diag.DiagEnv(config_dir=cfg_dir)
            projected = json.loads(diag.dispatch(["recyclarr-config"], env=env))

        for section, inst, profile_name, av1_id, dv_id, lq_id in (
            (
                "radarr",
                "radarr_main",
                "HD Bluray + WEB",
                "cae4ca30163749b891686f95532519bd",
                "923b6abef9b17f937fab56cfcf89e1f1",
                "90a6f9a284dff5103f6346090e6280c8",
            ),
            (
                "sonarr",
                "sonarr_main",
                "WEB-1080p",
                "15a05bc7c1a36e2b57fd628f8977e2fc",
                "9b27ab6498ec0f31a3353992e19434ca",
                "9c11cd3f07101cdba90a2d81cf0e56b4",
            ),
        ):
            inst_cfg = projected[section][inst]
            qp = inst_cfg["quality_profiles"][0]
            self.assertEqual(qp["name"], profile_name)
            self.assertEqual(qp["min_format_score"], -200)
            self.assertEqual(qp["upgrade"]["until_score"], 0)
            self.assertEqual(qp["upgrade"]["allowed"], True)

            qualities = inst_cfg["quality_definition"]["qualities"]
            self.assertEqual(len(qualities), 8)
            for q in qualities:
                self.assertLessEqual(q["min"], q["preferred"])
                self.assertLessEqual(q["preferred"], q["max"])

            score_by_id: dict[str, int] = {}
            for cf in inst_cfg["custom_formats"]:
                score = cf["assign_scores_to"][0]["score"]
                for tid in cf["trash_ids"]:
                    score_by_id[tid] = score

            self.assertEqual(len(score_by_id), 13)
            self.assertEqual(score_by_id[av1_id], -10000)
            self.assertEqual(score_by_id[dv_id], -10000)
            self.assertEqual(score_by_id[lq_id], -50)
            other_scores = {
                tid: sc for tid, sc in score_by_id.items() if tid not in {av1_id, dv_id, lq_id}
            }
            self.assertEqual(len(other_scores), 10)
            self.assertTrue(all(sc == 0 for sc in other_scores.values()))


class TestRecyclarrRenderHelper(unittest.TestCase):
    def test_preserves_live_urls_secrets_mode_and_no_leak(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            live_path = root / "live.yml"
            out_path = root / "out.yml"
            live_path.write_text(
                "\n".join(
                    [
                        "radarr:",
                        "  radarr_main:",
                        "    base_url: http://192.168.31.218:7878",
                        "    api_key: !secret my_radarr_key",
                        "sonarr:",
                        "  sonarr_main:",
                        "    base_url: !secret sonarr_url",
                        "    api_key: !secret my_sonarr_key",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            os.chmod(live_path, 0o640)

            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(RENDER_PATH),
                    "--template",
                    str(REPO_RECYCLARR_YML),
                    "--live",
                    str(live_path),
                    "--output",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("my_radarr_key", res.stdout + res.stderr)
            self.assertNotIn("my_sonarr_key", res.stdout + res.stderr)
            self.assertNotIn("sonarr_url", res.stdout + res.stderr)
            self.assertNotIn("192.168.31.218", res.stdout + res.stderr)

            rendered = out_path.read_text(encoding="utf-8")
            self.assertNotIn("\t", rendered)
            for line in rendered.splitlines():
                self.assertEqual(line, line.rstrip(" \t"))
            self.assertIn("    base_url: http://192.168.31.218:7878\n", rendered)
            self.assertIn("    api_key: !secret my_radarr_key\n", rendered)
            self.assertIn("    base_url: !secret sonarr_url\n", rendered)
            self.assertIn("    api_key: !secret my_sonarr_key\n", rendered)
            self.assertEqual(stat.S_IMODE(out_path.stat().st_mode), 0o640)

    def test_fail_closed_leaves_output_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_path = root / "out.yml"
            out_path.write_text("SENTINEL\n", encoding="utf-8")

            bad_live = root / "bad_live.yml"
            bad_live.write_text("radarr: [broken\n", encoding="utf-8")
            r1 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(RENDER_PATH),
                    "--template",
                    str(REPO_RECYCLARR_YML),
                    "--live",
                    str(bad_live),
                    "--output",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(r1.returncode, 0)
            self.assertEqual(out_path.read_text(encoding="utf-8"), "SENTINEL\n")

            missing_key_live = root / "missing_key.yml"
            missing_key_live.write_text(
                "\n".join(
                    [
                        "radarr:",
                        "  radarr_main:",
                        "    base_url: http://radarr:7878",
                        "sonarr:",
                        "  sonarr_main:",
                        "    base_url: http://sonarr:8989",
                        "    api_key: !secret sonarr_api_key",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            r2 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(RENDER_PATH),
                    "--template",
                    str(REPO_RECYCLARR_YML),
                    "--live",
                    str(missing_key_live),
                    "--output",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(r2.returncode, 0)
            self.assertEqual(out_path.read_text(encoding="utf-8"), "SENTINEL\n")

            good_live = root / "good_live.yml"
            good_live.write_text(
                "\n".join(
                    [
                        "radarr:",
                        "  radarr_main:",
                        "    base_url: http://radarr:7878",
                        "    api_key: !secret radarr_api_key",
                        "sonarr:",
                        "  sonarr_main:",
                        "    base_url: http://sonarr:8989",
                        "    api_key: !secret sonarr_api_key",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            tab_tmpl = root / "tab_tmpl.yml"
            tab_tmpl.write_text(
                REPO_RECYCLARR_YML.read_text(encoding="utf-8").replace("  radarr_main:", "\tradarr_main:"),
                encoding="utf-8",
            )
            r3 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(RENDER_PATH),
                    "--template",
                    str(tab_tmpl),
                    "--live",
                    str(good_live),
                    "--output",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(r3.returncode, 0)
            self.assertEqual(out_path.read_text(encoding="utf-8"), "SENTINEL\n")


class TestHomelabDeployHelp(unittest.TestCase):
    def test_help_lists_recyclarr(self):
        res = subprocess.run(
            ["/bin/bash", str(DEPLOY_PATH), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("homelab-deploy recyclarr", res.stdout)


if __name__ == "__main__":
    unittest.main()
