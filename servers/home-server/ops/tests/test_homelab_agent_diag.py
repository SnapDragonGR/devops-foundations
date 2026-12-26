#!/usr/bin/env python3
"""Unit tests for homelab-agent-diag, homelab-agent-ssh-gate, and mcpc-ctl."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest


REPO_ROOT = Path(__file__).resolve().parents[4]
OPS_BIN = REPO_ROOT / "servers/home-server/ops/bin"
OPS_PC = REPO_ROOT / "servers/home-server/ops/pc"
DIAG_PATH = OPS_BIN / "homelab-agent-diag"
GATE_PATH = OPS_BIN / "homelab-agent-ssh-gate"
MCPC_CTL_PATH = OPS_PC / "mcpc-ctl"


def _load_diag_module():
    loader = importlib.machinery.SourceFileLoader("homelab_agent_diag", str(DIAG_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


diag = _load_diag_module()


class DiagFixtureMixin:
    """Create isolated temp config/env/media tree matching MCPC layout."""

    def make_env(self, root: Path):
        cfg = root / "config"
        media = root / "media"
        env_dir = root / "etc_homelab"
        compose_dir = root / "compose"
        mc_dir = root / "mc"
        for d in (
            cfg / "recyclarr",
            cfg / "radarr",
            cfg / "sonarr",
            cfg / "prowlarr",
            cfg / "bazarr/config",
            cfg / "bazarr/db",
            cfg / "seerr",
            cfg / "jellyfin/config",
            cfg / "jellyfin/log",
            cfg / "qbittorrent/qBittorrent",
            media,
            env_dir,
            compose_dir,
            mc_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        (compose_dir / ".env").write_text(
            "\n".join(
                [
                    "PUID=1000",
                    "PGID=1000",
                    "TZ=Europe/Stockholm",
                    "SERVER_IP=192.168.31.218",
                    "SERVER_COUNTRIES=Sweden",
                    "DOMAIN=gleb-test-example.com",
                    "EMAIL=gleb.owner@gleb-test-example.com",
                    "WIREGUARD_PRIVATE_KEY=example_wg_private_key_0001",
                    "CLOUDFLARE_TUNNEL_TOKEN=example_cf_tunnel_token_001",
                    "QBIT_USER=admin",
                    "QBIT_PASS=example_qbit_pass_value_001",
                ]
            ),
            encoding="utf-8",
        )
        (mc_dir / ".env").write_text("CLOUDFLARE_DDNS_TOKEN=example_mc_ddns_token_00001\n", encoding="utf-8")
        (env_dir / "media-clean.env").write_text("JELLYFIN_API_KEY=example_jellyfin_api_key_01\n", encoding="utf-8")
        (env_dir / "restic.env").write_text(
            "RESTIC_REPOSITORY=/srv/media/data/backups/restic\nRESTIC_PASSWORD=example_restic_vault_pass_1\n",
            encoding="utf-8",
        )
        (env_dir / "notify.env").write_text(
            "TELEGRAM_BOT_TOKEN=example_telegram_bot_token1\nTELEGRAM_CHAT_ID=987654321\n",
            encoding="utf-8",
        )

        (cfg / "radarr/config.xml").write_text("<Config><ApiKey>example_radarr_api_key_0001</ApiKey></Config>", encoding="utf-8")
        (cfg / "sonarr/config.xml").write_text("<Config><ApiKey>example_sonarr_api_key_0001</ApiKey></Config>", encoding="utf-8")
        (cfg / "prowlarr/config.xml").write_text("<Config><ApiKey>example_prowlarr_api_key_01</ApiKey></Config>", encoding="utf-8")

        (cfg / "recyclarr/secrets.yaml").write_text(
            "radarr_api_key: example_recyclarr_secret_01\nsonarr_api_key: example_recyclarr_sonarr_01\n",
            encoding="utf-8",
        )
        (cfg / "recyclarr/recyclarr.yml").write_text(
            """
radarr:
  radarr_main:
    base_url: http://radarr:7878
    api_key: !secret radarr_api_key
    delete_old_custom_formats: true
    replace_existing_custom_formats: true
    include:
      - template: radarr-quality-definition-movie
    quality_definition:
      type: movie
      preferred_ratio: 0.5
      qualities:
        - name: Bluray-1080p
          min: 8
          preferred: 45
          max: 180
        - name: WEBDL-1080p
          preferred: unlimited
          max: UNLIMITED
        - name: WEBRip-1080p
          min: true
          preferred: 35
    quality_profiles:
      - name: HD Bluray + WEB
        reset_unmatched_scores:
          enabled: true
        upgrade:
          allowed: true
          until_quality: Bluray-1080p
          until_score: 0
        min_format_score: -200
        score_set: default
        qualities:
          - name: Bluray-1080p
          - name: WEB 1080p
            qualities:
              - WEBDL-1080p
              - WEBRip-1080p
    custom_formats:
      - trash_ids:
          - 923b6abef9b17f937fab56cfcf89e1f1
        assign_scores_to:
          - name: HD Bluray + WEB
            score: -10000
""",
            encoding="utf-8",
        )

        (cfg / "bazarr/config/config.yaml").write_text(
            """
auth:
  apikey: example_bazarr_api_key_0001
  password: example_bazarr_ui_pass_0001
  type: form
general:
  use_embedded_subs: true
  embedded_subs_show_desired: true
  ignore_pgs_subs: false
  ignore_vobsub_subs: false
  ignore_ass_subs: false
  single_language: false
  minimum_score: 80
  minimum_score_movie: 70
  use_postprocessing: false
  use_sonarr: true
  use_radarr: true
  enabled_providers:
    - opensubtitlescom
    - podnapisi
opensubtitlescom:
  username: bazarr_sub_user
  password: example_opensubs_pass_00001
""",
            encoding="utf-8",
        )

        (cfg / "seerr/settings.json").write_text(
            json.dumps(
                {
                    "main": {"apiKey": "example_seerr_main_api_key1", "applicationUrl": "https://seerr.gleb-test-example.com"},
                    "radarr": [
                        {
                            "id": 0,
                            "name": "Radarr",
                            "hostname": "radarr",
                            "apiKey": "example_radarr_api_key_0001",
                            "activeProfileId": 4,
                            "activeProfileName": "HD Bluray + WEB",
                            "activeDirectory": "/data/media/movies",
                            "isDefault": True,
                            "is4k": False,
                            "minimumAvailability": "released",
                            "enableScan": True,
                            "tagRequests": False,
                            "isExternal": False,
                        }
                    ],
                    "sonarr": [
                        {
                            "id": 0,
                            "name": "Sonarr",
                            "hostname": "sonarr",
                            "apiKey": "example_sonarr_api_key_0001",
                            "activeProfileId": 6,
                            "activeProfileName": "WEB-1080p",
                            "activeDirectory": "/data/media/tv",
                            "isDefault": True,
                            "is4k": False,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        (cfg / "jellyfin/config/encoding.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<EncodingOptions>
  <HardwareAccelerationType>nvenc</HardwareAccelerationType>
  <EnableHardwareEncoding>true</EnableHardwareEncoding>
  <AllowHevcEncoding>true</AllowHevcEncoding>
  <AllowAv1Encoding>false</AllowAv1Encoding>
  <EnableSubtitleExtraction>true</EnableSubtitleExtraction>
  <EnableDecodingColorDepth10Hevc>true</EnableDecodingColorDepth10Hevc>
  <EnableTonemapping>true</EnableTonemapping>
  <EnableVppTonemapping>false</EnableVppTonemapping>
  <TranscodingTempPath>/config/transcodes</TranscodingTempPath>
  <HardwareDecodingCodecs>
    <string>h264</string>
    <string>hevc</string>
  </HardwareDecodingCodecs>
</EncodingOptions>
""",
            encoding="utf-8",
        )

        return diag.DiagEnv(
            host_ip="192.168.31.218",
            config_dir=cfg,
            media_root=media,
            jellyfin_media_mount="/data/media",
            main_env=compose_dir / ".env",
            mc_env=mc_dir / ".env",
            media_clean_env=env_dir / "media-clean.env",
            restic_env=env_dir / "restic.env",
            notify_env=env_dir / "notify.env",
        )


class TestYamlAndProjections(unittest.TestCase, DiagFixtureMixin):
    def test_recyclarr_secret_tag_and_rejects_python_tag(self):
        with tempfile.TemporaryDirectory() as td:
            env = self.make_env(Path(td))
            out = json.loads(diag.dispatch(["recyclarr-config"], env=env))
            rm = out["radarr"]["radarr_main"]
            self.assertNotIn("api_key", rm)
            self.assertNotIn("base_url", rm)
            self.assertEqual(rm["quality_profiles"][0]["name"], "HD Bluray + WEB")
            self.assertEqual(rm["quality_profiles"][0]["min_format_score"], -200)
            self.assertEqual(rm["quality_definition"]["preferred_ratio"], 0.5)
            self.assertEqual(
                rm["quality_definition"]["qualities"],
                [
                    {"name": "Bluray-1080p", "min": 8, "preferred": 45, "max": 180},
                    {"name": "WEBDL-1080p", "preferred": "unlimited", "max": "unlimited"},
                    {"name": "WEBRip-1080p", "preferred": 35},
                ],
            )
            self.assertEqual(rm["custom_formats"][0]["trash_ids"], ["923b6abef9b17f937fab56cfcf89e1f1"])

            (env.config_dir / "recyclarr/recyclarr.yml").write_text(
                "radarr:\n  bool_ratio:\n    quality_definition:\n      type: movie\n      preferred_ratio: true\n",
                encoding="utf-8",
            )
            bool_out = json.loads(diag.dispatch(["recyclarr-config"], env=env))
            self.assertNotIn("preferred_ratio", bool_out["radarr"]["bool_ratio"]["quality_definition"])

            (env.config_dir / "recyclarr/recyclarr.yml").write_text(
                "radarr:\n  bad: !!python/object/apply:os.system ['id']\n",
                encoding="utf-8",
            )
            with self.assertRaises(diag.DiagError):
                diag.dispatch(["recyclarr-config"], env=env)

    def test_arr_projections_strip_urls_and_creds(self):
        with tempfile.TemporaryDirectory() as td:
            env = self.make_env(Path(td))

            def fake_http(url: str, hdr: dict | None):
                if url.endswith("/api/v3/qualityprofile"):
                    return [
                        {
                            "id": 4,
                            "name": "HD Bluray + WEB",
                            "upgradeAllowed": True,
                            "cutoff": 1001,
                            "minFormatScore": 0,
                            "cutoffFormatScore": 10000,
                            "items": [{"allowed": True, "quality": {"name": "Bluray-1080p"}}],
                            "formatItems": [{"name": "AV1", "score": -10000}, {"name": "Zero", "score": 0}],
                        }
                    ]
                if url.endswith("/api/v3/qualitydefinition"):
                    return [
                        {
                            "id": 1,
                            "title": "Bluray-1080p",
                            "quality": {"id": 7, "name": "Bluray-1080p", "source": "bluray", "resolution": 1080},
                            "minSize": 8.0,
                            "preferredSize": 45.0,
                            "maxSize": 180.0,
                        },
                        {
                            "id": 2,
                            "title": "Remux-1080p",
                            "quality": {"id": 30, "name": "Remux-1080p", "source": "bluray", "resolution": 1080},
                            "minSize": 0,
                            "preferredSize": None,
                            "maxSize": None,
                        },
                    ]
                if url.endswith("/api/v3/downloadclient"):
                    return [
                        {
                            "id": 1,
                            "name": "qBittorrent",
                            "enable": True,
                            "protocol": "torrent",
                            "implementation": "QBittorrent",
                            "priority": 1,
                            "fields": [
                                {"name": "host", "value": "gluetun"},
                                {"name": "port", "value": 8080},
                                {"name": "username", "value": "admin"},
                                {"name": "password", "value": "example_qbit_pass_value_001"},
                            ],
                        }
                    ]
                if url.endswith("/api/v3/indexer"):
                    return [
                        {
                            "id": 2,
                            "name": "RuTracker",
                            "enableRss": True,
                            "enableAutomaticSearch": True,
                            "enableInteractiveSearch": True,
                            "protocol": "torrent",
                            "priority": 25,
                            "fields": [
                                {"name": "baseUrl", "value": "http://prowlarr:9696/10/?passkey=example_tracker_passkey_001"},
                                {"name": "apiKey", "value": "example_prowlarr_api_key_01"},
                                {"name": "categories", "value": [2000, 2040]},
                                {"name": "minimumSeeders", "value": 5},
                            ],
                        }
                    ]
                if url.endswith("/api/v3/health"):
                    return [{"source": "Indexer", "type": "warning", "message": "ok", "wikiUrl": "http://secret"}]
                if url.endswith("/api/v3/tag"):
                    return [{"id": 1, "label": "keep"}]
                if url.endswith("/api/v3/movie"):
                    return [
                        {
                            "id": 11,
                            "title": "Dune",
                            "year": 2021,
                            "qualityProfileId": 4,
                            "monitored": True,
                            "hasFile": True,
                            "tags": [1],
                            "sizeOnDisk": 10737418240,
                            "movieFile": {
                                "size": 10737418240,
                                "quality": {"quality": {"name": "Bluray-1080p"}},
                                "mediaInfo": {
                                    "videoCodec": "x265",
                                    "videoBitDepth": 10,
                                    "resolution": "1920x1080",
                                    "audioCodec": "DTS",
                                    "audioChannels": 5.1,
                                    "audioLanguages": "eng",
                                    "subtitles": "eng/rus/chi",
                                },
                            },
                        }
                    ]
                if url.endswith("/api/v3/series"):
                    return [
                        {
                            "id": 5,
                            "title": "Better Call Saul",
                            "year": 2015,
                            "status": "ended",
                            "qualityProfileId": 4,
                            "monitored": True,
                            "tags": [],
                            "statistics": {
                                "seasonCount": 6,
                                "episodeFileCount": 63,
                                "totalEpisodeCount": 63,
                                "sizeOnDisk": 53687091200,
                            },
                        }
                    ]
                if url.endswith("/api/v3/series/5"):
                    return {"id": 5, "title": "Better Call Saul", "qualityProfileId": 4}
                if url.endswith("/api/v3/episodefile?seriesId=5"):
                    return [
                        {
                            "id": 99,
                            "seasonNumber": 3,
                            "relativePath": "Season 03/Better Call Saul - S03E01.mkv",
                            "size": 2147483648,
                            "dateAdded": "2026-10-01T00:00:00Z",
                            "quality": {"quality": {"name": "WEBDL-1080p"}},
                            "mediaInfo": {
                                "videoCodec": "av1",
                                "videoBitDepth": 10,
                                "resolution": "1920x1080",
                                "audioCodec": "EAC3",
                                "subtitles": "eng/rus",
                            },
                        },
                        {
                            "id": 98,
                            "seasonNumber": 2,
                            "relativePath": "Season 02/Better Call Saul - S02E01.mkv",
                            "size": 1073741824,
                            "quality": {"quality": {"name": "WEBDL-1080p"}},
                            "mediaInfo": {},
                        },
                    ]
                if "/api/v3/queue" in url:
                    return {
                        "totalRecords": 1,
                        "records": [
                            {
                                "id": 7,
                                "title": "Some Release",
                                "status": "downloading",
                                "trackedDownloadStatus": "ok",
                                "trackedDownloadState": "downloading",
                                "protocol": "torrent",
                                "size": 1073741824,
                                "sizeleft": 536870912,
                                "timeleft": "00:05:00",
                                "indexer": "http://secret-tracker/passkey=123456",
                                "statusMessages": [{"title": "Downloading", "messages": ["ok"]}],
                            }
                        ],
                    }
                if url.endswith("/api/v1/indexer"):
                    return [
                        {
                            "id": 10,
                            "name": "RuTracker.org",
                            "enable": True,
                            "protocol": "torrent",
                            "privacy": "semiPrivate",
                            "priority": 25,
                            "appProfileId": 1,
                            "tags": [3],
                            "capabilities": {"categories": [{"id": 2000}, {"id": 2040}, {"id": 5000}]},
                            "fields": [{"name": "passkey", "value": "example_tracker_passkey_001"}],
                        }
                    ]
                if url.endswith("/api/v1/indexerstatus"):
                    return [{"indexerId": 10, "disabledTill": None, "mostRecentFailure": None}]
                if url.endswith("/api/v1/tag"):
                    return [{"id": 3, "label": "flaresolverr"}]
                if url.endswith("/api/v1/applications"):
                    return [
                        {
                            "id": 1,
                            "name": "Radarr",
                            "implementation": "Radarr",
                            "syncLevel": "fullSync",
                            "tags": [],
                            "fields": [
                                {"name": "prowlarrUrl", "value": "http://prowlarr:9696"},
                                {"name": "baseUrl", "value": "http://radarr:7878"},
                                {"name": "apiKey", "value": "example_radarr_api_key_0001"},
                                {"name": "syncCategories", "value": [2000, 2040]},
                            ],
                        }
                    ]
                if url.endswith("/api/v1/appprofile"):
                    return [
                        {
                            "id": 1,
                            "name": "Standard",
                            "enableRss": True,
                            "enableAutomaticSearch": True,
                            "enableInteractiveSearch": True,
                            "minimumSeeders": 5,
                        }
                    ]
                raise AssertionError(f"Unexpected URL: {url}")

            ac = diag.dispatch(["arr-config", "radarr"], env=env, http_get=fake_http)
            self.assertNotIn("example_tracker_passkey_001", ac)
            self.assertNotIn("example_qbit_pass_value_001", ac)
            ac_data = json.loads(ac)
            self.assertEqual(ac_data["indexers"][0]["categories"], [2000, 2040])
            self.assertEqual(ac_data["indexers"][0]["minimum_seeders"], 5)
            self.assertEqual(
                ac_data["quality_definitions"],
                [
                    {
                        "name": "Bluray-1080p",
                        "source": "bluray",
                        "resolution": 1080,
                        "min_mb_per_min": 8.0,
                        "preferred_mb_per_min": 45.0,
                        "max_mb_per_min": 180.0,
                    },
                    {
                        "name": "Remux-1080p",
                        "source": "bluray",
                        "resolution": 1080,
                        "min_mb_per_min": 0.0,
                        "preferred_mb_per_min": None,
                        "max_mb_per_min": None,
                    },
                ],
            )

            rl = json.loads(diag.dispatch(["radarr-library"], env=env, http_get=fake_http))
            self.assertEqual(rl["movies"][0]["media_info"]["subtitles"], "eng/rus/chi")

            sl = json.loads(diag.dispatch(["sonarr-library"], env=env, http_get=fake_http))
            self.assertEqual(sl["series"][0]["title"], "Better Call Saul")

            se = json.loads(diag.dispatch(["sonarr-episodes", "5", "3"], env=env, http_get=fake_http))
            self.assertEqual(se["total_count"], 1)
            self.assertEqual(se["episode_files"][0]["media_info"]["video_codec"], "av1")

            aq = diag.dispatch(["arr-queue", "sonarr"], env=env, http_get=fake_http)
            self.assertNotIn("secret-tracker", aq)

            pi = diag.dispatch(["prowlarr-indexers"], env=env, http_get=fake_http)
            self.assertNotIn("example_tracker_passkey_001", pi)
            self.assertNotIn("example_radarr_api_key_0001", pi)
            self.assertNotIn("baseUrl", pi)
            self.assertNotIn("prowlarrUrl", pi)
            pi_data = json.loads(pi)
            self.assertEqual(pi_data["indexers"][0]["capabilities_categories_count"], 3)
            self.assertEqual(pi_data["indexers"][0]["capabilities_top_categories"], [2000, 5000])
            self.assertEqual(pi_data["indexers"][0]["tag_labels"], ["flaresolverr"])
            self.assertEqual(
                pi_data["applications"],
                [
                    {
                        "id": 1,
                        "name": "Radarr",
                        "implementation": "Radarr",
                        "syncLevel": "fullSync",
                        "tags": [],
                        "tag_labels": [],
                        "sync_categories": [2000, 2040],
                    }
                ],
            )
            self.assertEqual(
                pi_data["app_profiles"],
                [
                    {
                        "id": 1,
                        "name": "Standard",
                        "enableRss": True,
                        "enableAutomaticSearch": True,
                        "enableInteractiveSearch": True,
                        "minimumSeeders": 5,
                    }
                ],
            )

            for bad_suffix, cmd_args in (
                ("/api/v3/qualitydefinition", ["arr-config", "radarr"]),
                ("/api/v1/tag", ["prowlarr-indexers"]),
                ("/api/v1/applications", ["prowlarr-indexers"]),
                ("/api/v1/appprofile", ["prowlarr-indexers"]),
            ):
                def bad_http(url: str, hdr: dict | None, suffix: str = bad_suffix):
                    if url.endswith(suffix):
                        return {}
                    return fake_http(url, hdr)

                with self.assertRaises(diag.DiagError):
                    diag.dispatch(cmd_args, env=env, http_get=bad_http)

    def test_bazarr_rest_and_sqlite_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            env = self.make_env(Path(td))

            def fake_bazarr_http(url: str, hdr: dict | None):
                self.assertEqual(hdr, {"X-API-KEY": "example_bazarr_api_key_0001"})
                if url.endswith("/api/system/settings"):
                    return {
                        "general": {
                            "use_embedded_subs": True,
                            "ignore_pgs_subs": True,
                            "enabled_providers": ["opensubtitlescom"],
                        },
                        "auth": {"password": "example_bazarr_ui_pass_0001"},
                    }
                if url.endswith("/api/system/languages/profiles"):
                    return [{"profileId": 1, "name": "RU-ZH-EN", "cutoff": 1, "items": [{"language": "en"}]}]
                if url.endswith("/api/system/status"):
                    return {"data": {"bazarr_version": "1.6.3", "sonarr_version": "4.0", "radarr_version": "7.0"}}
                if url.endswith("/api/providers"):
                    return {"data": [{"name": "opensubtitlescom", "status": "Good", "retry": "-"}]}
                if "/api/movies/wanted" in url:
                    return {"total": 2}
                if "/api/episodes/wanted" in url:
                    return {"total": 5}
                raise AssertionError(url)

            api_out = json.loads(diag.dispatch(["bazarr-config"], env=env, http_get=fake_bazarr_http))
            self.assertEqual(api_out["source"], "rest_api")
            self.assertEqual(api_out["wanted_counts"], {"movies": 2, "episodes": 5})

            # Create SQLite DB and verify fallback when HTTP fails
            db_path = env.config_dir / "bazarr/db/bazarr.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE table_languages_profiles (profileId INT, name TEXT, items TEXT, cutoff INT, mustContain TEXT, mustNotContain TEXT)"
            )
            conn.execute(
                "INSERT INTO table_languages_profiles VALUES (1, 'RU-ZH-EN', ?, 1, '[]', '[]')",
                (json.dumps([{"language": "ru"}, {"language": "zh"}, {"language": "en"}]),),
            )
            conn.commit()
            conn.close()

            def failing_http(_url: str, _hdr: dict | None):
                raise diag.DiagError("connection refused")

            fb_raw = diag.dispatch(["bazarr-config"], env=env, http_get=failing_http)
            self.assertNotIn("example_opensubs_pass_00001", fb_raw)
            self.assertNotIn("example_bazarr_ui_pass_0001", fb_raw)
            fb_out = json.loads(fb_raw)
            self.assertEqual(fb_out["source"], "config_and_sqlite_fallback")
            self.assertEqual(fb_out["language_profiles"][0]["name"], "RU-ZH-EN")

    def test_seerr_jellyfin_transcodes_and_container_meta(self):
        with tempfile.TemporaryDirectory() as td:
            env = self.make_env(Path(td))
            seerr = diag.dispatch(["seerr-config"], env=env)
            self.assertNotIn("example_seerr_main_api_key1", seerr)
            self.assertNotIn("example_radarr_api_key_0001", seerr)
            self.assertEqual(json.loads(seerr)["radarr"][0]["activeProfileName"], "HD Bluray + WEB")

            jf_enc = json.loads(diag.dispatch(["jellyfin-encoding"], env=env))
            self.assertEqual(jf_enc["config_path"], "jellyfin/config/encoding.xml")
            self.assertEqual(jf_enc["HardwareAccelerationType"], "nvenc")
            self.assertEqual(jf_enc["HardwareDecodingCodecs"], ["h264", "hevc"])

            # LinuxServer.io default path takes precedence when present
            (env.config_dir / "jellyfin/encoding.xml").write_text(
                """<?xml version="1.0" encoding="utf-8"?>
<EncodingOptions>
  <HardwareAccelerationType>nvenc</HardwareAccelerationType>
  <EnableSubtitleExtraction>false</EnableSubtitleExtraction>
</EncodingOptions>
""",
                encoding="utf-8",
            )
            jf_lsio = json.loads(diag.dispatch(["jellyfin-encoding"], env=env))
            self.assertEqual(jf_lsio["config_path"], "jellyfin/encoding.xml")
            self.assertFalse(jf_lsio["EnableSubtitleExtraction"])

            tlog = env.config_dir / "jellyfin/log/FFmpeg.Transcode-2026-12-18_01.log"
            tlog.write_text(
                """{"TranscodeReasons":["AudioCodecNotSupported"]}
  configuration: --enable-libx264 --enable-libx265 --enable-cuda
Input #0, matroska,webm, from '/data/media/tv/Better Call Saul/S03E01.mkv':
  Stream #0:0(eng): Video: hevc (Main 10)
  Stream #0:2(eng): Subtitle: hdmv_pgs_subtitle
Stream mapping:
  Stream #0:0 -> #0:0 (hevc (hevc_cuvid) -> h264 (h264_nvenc))
Output #0, hls, to '/config/transcodes/out.m3u8':
frame= 1200 fps= 95.2 q=20.0 size=N/A time=00:00:50.00 bitrate=N/A speed=3.96x
""",
                encoding="utf-8",
            )
            tr_raw = diag.dispatch(["jellyfin-transcodes", "1"], env=env)
            self.assertNotIn("example_jellyfin_api_key_01", tr_raw)
            tr = json.loads(tr_raw)["transcodes"][0]
            self.assertEqual(tr["transcode_reasons"], "AudioCodecNotSupported")
            self.assertIn("h264_nvenc", tr["hwaccel_flags"])
            self.assertNotIn("libx264", tr["hwaccel_flags"])
            self.assertNotIn("libx265", tr["hwaccel_flags"])

            def fake_inspect(argv: list[str]):
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        [
                            {
                                "Name": "/sonarr",
                                "RestartCount": 0,
                                "Config": {
                                    "Image": "lscr.io/linuxserver/sonarr:latest",
                                    "Env": ["SECRET_TOKEN=example_env_secret_token_01"],
                                },
                                "State": {"Status": "running", "Running": True, "OOMKilled": False, "ExitCode": 0},
                                "HostConfig": {
                                    "Memory": 536870912,
                                    "NetworkMode": "compose_media_net",
                                    "Sysctls": {"net.ipv6.conf.all.disable_ipv6": "1"},
                                },
                                "NetworkSettings": {"Networks": {"compose_media_net": {}}},
                                "Mounts": [{"Source": "/srv/media/data", "Destination": "/data", "RW": True, "Type": "bind"}],
                            }
                        ]
                    ),
                    stderr="",
                )

            cm_raw = diag.dispatch(["container-meta", "sonarr"], env=env, run_cmd=fake_inspect)
            self.assertNotIn("example_env_secret_token_01", cm_raw)
            cm = json.loads(cm_raw)
            self.assertEqual(cm["memory_limit_mb"], 512.0)


class TestQbit204AndMediaProbe(unittest.TestCase, DiagFixtureMixin):
    def _run_qbit_server_test(
        self,
        login_status: int,
        login_body: bytes,
        set_cookie: bool,
        prefs_status: int = 200,
    ):
        with tempfile.TemporaryDirectory() as td:
            env = self.make_env(Path(td))
            (env.config_dir / "qbittorrent/qBittorrent/qBittorrent.conf").write_text(
                "[Preferences]\nSession\\Interface=tun0\nWebUI\\Password_PBKDF2=example_qbit_hash_000000001\n",
                encoding="utf-8",
            )

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(length)
                    self.send_response(login_status)
                    if set_cookie:
                        self.send_header("Set-Cookie", "SID=test_sid_token; Path=/")
                    self.end_headers()
                    if login_body:
                        self.wfile.write(login_body)

                def do_GET(self):
                    if self.path == "/api/v2/app/preferences":
                        if prefs_status != 200:
                            self.send_response(prefs_status)
                            self.end_headers()
                            return
                        payload = {
                            "listen_port": 41234,
                            "current_interface_name": "tun0",
                            "web_ui_password": "example_qbit_ui_pass_000001",
                        }
                    elif self.path == "/api/v2/torrents/info":
                        payload = [
                            {
                                "name": "Dune.2021.1080p",
                                "state": "stalledUP",
                                "category": "movies",
                                "progress": 1.0,
                                "size": 10737418240,
                                "ratio": 1.25,
                                "seeding_time": 7200,
                                "dlspeed": 0,
                                "upspeed": 2048,
                                "save_path": "/data/torrents/movies",
                                "tracker": "https://tracker.secret/?passkey=example_tracker_passkey_001",
                                "magnet_uri": "magnet:?xt=urn:btih:12345&tr=secret",
                            }
                        ]
                    else:
                        self.send_response(404)
                        self.end_headers()
                        return
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(raw)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                orig_base_http = f"http://{env.host_ip}:8080"
                test_base_http = f"http://127.0.0.1:{port}"
                # Point _default_qbit_session at ephemeral localhost port
                def local_qbit(e, u, p):
                    import urllib.request as ur

                    orig_req = ur.Request

                    def patched_req(url, *args, **kwargs):
                        return orig_req(url.replace(orig_base_http, test_base_http), *args, **kwargs)

                    ur.Request = patched_req
                    try:
                        return diag._default_qbit_session(e, u, p)
                    finally:
                        ur.Request = orig_req

                def fake_fwd(argv):
                    return subprocess.CompletedProcess(argv, 0, stdout="41234\n", stderr="")

                return diag.dispatch(["vpn-status"], env=env, run_cmd=fake_fwd, qbit_fetch=local_qbit)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_qbit_204_and_200_login(self):
        raw_204 = self._run_qbit_server_test(204, b"", True)
        self.assertNotIn("example_tracker_passkey_001", raw_204)
        self.assertNotIn("example_qbit_hash_000000001", raw_204)
        data = json.loads(raw_204)
        self.assertEqual(data["gluetun_forwarded_port"], 41234)
        self.assertTrue(data["qbittorrent_auth_cookie_received"])
        self.assertEqual(data["qbittorrent_preferences"]["listen_port"], 41234)
        self.assertEqual(data["torrents_summary"]["total_count"], 1)

        raw_200 = self._run_qbit_server_test(200, b"Ok.", True)
        data_200 = json.loads(raw_200)
        self.assertEqual(data_200["gluetun_forwarded_port"], 41234)
        self.assertTrue(data_200["qbittorrent_auth_cookie_received"])

        # LAN subnet whitelist: 200 Ok. without Set-Cookie, preferences returns 200
        raw_wl = self._run_qbit_server_test(200, b"Ok.", False, prefs_status=200)
        data_wl = json.loads(raw_wl)
        self.assertFalse(data_wl["qbittorrent_auth_cookie_received"])
        self.assertEqual(data_wl["qbittorrent_preferences"]["listen_port"], 41234)

        # No cookie and preferences returns 403 -> fail closed
        with self.assertRaises(diag.DiagError):
            self._run_qbit_server_test(200, b"Ok.", False, prefs_status=403)

        # Explicit Fails. body -> fail closed
        with self.assertRaises(diag.DiagError):
            self._run_qbit_server_test(200, b"Fails.", False)

    def test_media_probe_path_confinement_and_b64(self):
        with tempfile.TemporaryDirectory() as td:
            env = self.make_env(Path(td))
            show_dir = env.media_root / "tv/Better Call Saul (2015)/Season 03"
            show_dir.mkdir(parents=True)
            mkv = show_dir / "Better Call Saul - S03E01.mkv"
            mkv.write_bytes(b"fake-mkv")
            (show_dir / "Better Call Saul - S03E01.rus.srt").write_text("1\n", encoding="utf-8")

            outside = Path(td) / "secret.txt"
            outside.write_text("topsecret", encoding="utf-8")
            (env.media_root / "escape").symlink_to(outside)

            with self.assertRaises(diag.DiagError):
                diag.dispatch(["media-probe", "../secret.txt"], env=env)
            with self.assertRaises(diag.DiagError):
                diag.dispatch(["media-probe", "/etc/passwd"], env=env)
            with self.assertRaises(diag.DiagError):
                diag.dispatch(["media-probe", "escape"], env=env)

            b64_rel = "b64:" + base64.urlsafe_b64encode(
                b"tv/Better Call Saul (2015)/Season 03/Better Call Saul - S03E01.mkv"
            ).decode("ascii")

            captured_argv: list[str] = []

            def fake_ffprobe(argv: list[str]):
                captured_argv[:] = argv
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "format": {"format_name": "matroska,webm", "duration": "2800.5", "size": "2147483648", "bit_rate": "6135000"},
                            "streams": [
                                {
                                    "index": 0,
                                    "codec_type": "video",
                                    "codec_name": "av1",
                                    "profile": "Main",
                                    "width": 1920,
                                    "height": 1080,
                                    "pix_fmt": "yuv420p10le",
                                    "bits_per_raw_sample": "10",
                                    "disposition": {"default": 1, "forced": 0},
                                    "tags": {"language": "und"},
                                },
                                {
                                    "index": 1,
                                    "codec_type": "subtitle",
                                    "codec_name": "subrip",
                                    "disposition": {"default": 0, "forced": 0},
                                    "tags": {"language": "rus", "title": "Russian"},
                                },
                            ],
                        }
                    ),
                    stderr="",
                )

            out = json.loads(diag.dispatch(["media-probe", b64_rel], env=env, run_cmd=fake_ffprobe))
            self.assertEqual(
                captured_argv[-2:],
                ["--", "/data/media/tv/Better Call Saul (2015)/Season 03/Better Call Saul - S03E01.mkv"],
            )
            self.assertEqual(out["container_path"], "/data/media/tv/Better Call Saul (2015)/Season 03/Better Call Saul - S03E01.mkv")
            self.assertEqual(out["sidecar_subtitles"], ["Better Call Saul - S03E01.rus.srt"])
            self.assertEqual(out["streams"][0]["codec_name"], "av1")


class TestScrubberAndTripwire(unittest.TestCase, DiagFixtureMixin):
    def test_layer2_scrubber_masks_sensitive_and_keeps_safe_values(self):
        sample = (
            "Host 192.168.31.218, docker ::ffff:172.19.0.2, lo 127.0.0.1, ::1, "
            "tailscale 100.68.45.47, mapped_ts ::ffff:100.120.236.126, pub4 8.8.8.8, "
            "pub6 2001:db8::1, mapped6 ::ffff:1.2.3.4, domain radarr.gleb-test-example.com, "
            "email gleb.owner@gleb-test-example.com, ts 2026-12-18T19:01:15, ver 4.0.20.3014, "
            "bearer abcdef123456, hex deadbeefdeadbeefdeadbeefdeadbeef"
        )
        scrubbed = diag.scrub_text(sample, domain="gleb-test-example.com", email="gleb.owner@gleb-test-example.com")
        self.assertIn("192.168.31.218", scrubbed)
        self.assertIn("::ffff:172.19.0.2", scrubbed)
        self.assertIn("127.0.0.1", scrubbed)
        self.assertIn("::1", scrubbed)
        self.assertIn("2026-12-18T19:01:15", scrubbed)
        self.assertIn("4.0.20.3014", scrubbed)
        self.assertIn("[TAILSCALE-IP]", scrubbed)
        self.assertNotIn("100.68.45.47", scrubbed)
        self.assertNotIn("100.120.236.126", scrubbed)
        self.assertNotIn("8.8.8.8", scrubbed)
        self.assertNotIn("2001:db8::1", scrubbed)
        self.assertNotIn("1.2.3.4", scrubbed)
        self.assertNotIn("gleb-test-example.com", scrubbed)
        self.assertNotIn("gleb.owner", scrubbed)
        self.assertNotIn("abcdef123456", scrubbed)
        self.assertNotIn("deadbeef", scrubbed)

    def test_layer3_tripwire_blocks_secrets_and_allows_non_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            env = self.make_env(Path(td))
            # Non-secret env values (1000, Europe/Stockholm, 192.168.31.218, Sweden) must NOT tripwire
            safe_json = diag.finalize_json(
                {
                    "uid": "1000",
                    "tz": "Europe/Stockholm",
                    "host": "192.168.31.218",
                    "country": "Sweden",
                    "qbit_user": "admin",
                },
                env,
            )
            self.assertIn("192.168.31.218", safe_json)

            # Real secret values MUST trigger Layer 3 tripwire with DiagError
            for leaked in (
                "example_wg_private_key_0001",
                "example_qbit_pass_value_001",
                "example_jellyfin_api_key_01",
                "example_restic_vault_pass_1",
                "example_radarr_api_key_0001",
                "example_opensubs_pass_00001",
                "example_recyclarr_secret_01",
            ):
                with self.assertRaises(diag.DiagError):
                    diag.finalize_json({"oops": f"prefix_{leaked}_suffix"}, env)


class TestGateAndClientWrapper(unittest.TestCase):
    def _run_gate(self, orig_cmd: str):
        return subprocess.run(
            ["/bin/bash", str(GATE_PATH)],
            env={"PATH": os.environ["PATH"], "SSH_ORIGINAL_COMMAND": orig_cmd},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_ssh_gate_rejects_dangerous_and_prints_help(self):
        help_res = self._run_gate("help")
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("recyclarr-config", help_res.stdout)
        self.assertNotIn("restart ", help_res.stdout)
        self.assertNotIn("reset-config", help_res.stdout)

        for bad in (
            "",
            "restart sonarr",
            "reset-config",
            "env main",
            "config-read radarr config.xml",
            "api-get radarr /api/v3/movie",
            "media-probe ../etc/passwd",
            "media-probe /etc/passwd",
            "logs sonarr;id",
            "journal shadow 10",
            "sonarr-episodes 0",
            "jellyfin-transcodes 99",
        ):
            res = self._run_gate(bad)
            self.assertEqual(res.returncode, 2, f"Expected REFUSED exit 2 for: {bad!r}")
            self.assertIn("REFUSED:", res.stderr)

    def test_mcpc_ctl_b64_encoding_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            ro_dir = Path(td) / "ro"
            bin_dir = Path(td) / "bin"
            ro_dir.mkdir()
            bin_dir.mkdir()
            (ro_dir / "id_ed25519").write_text("dummy", encoding="utf-8")
            (ro_dir / "known_hosts").write_text("192.168.31.218 ssh-ed25519 AAAA\n", encoding="utf-8")

            # Verify empty args exit 2
            res0 = subprocess.run(
                ["/bin/bash", str(MCPC_CTL_PATH)],
                env={"PATH": os.environ["PATH"], "MCPC_RO_DIR": str(ro_dir)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res0.returncode, 2)

            # Verify '..' rejected locally
            res_dot = subprocess.run(
                ["/bin/bash", str(MCPC_CTL_PATH), "media-probe", "../secret"],
                env={"PATH": os.environ["PATH"], "MCPC_RO_DIR": str(ro_dir)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_dot.returncode, 2)

            # Verify media-probe with spaces/parentheses gets b64-encoded before SSH call
            # Use a fake /usr/bin/ssh wrapper via PATH? mcpc-ctl calls /usr/bin/ssh directly,
            # so test command building by inspecting error when unresolvable fake host fails, OR
            # check that command doesn't get refused on transport validation.
            (ro_dir / "host.env").write_text("MCPC_LAN_HOST=127.0.0.1\nMCPC_PORT=1\n", encoding="utf-8")
            res_space = subprocess.run(
                ["/bin/bash", str(MCPC_CTL_PATH), "media-probe", "tv/Better Call Saul (2015)/S03E01.mkv"],
                env={"PATH": os.environ["PATH"], "MCPC_RO_DIR": str(ro_dir)},
                capture_output=True,
                text=True,
                check=False,
            )
            # Transport validation passes and reaches ssh (exit 255 on closed port 1, not 2)
            self.assertNotEqual(res_space.returncode, 2)


if __name__ == "__main__":
    unittest.main()
