#!/usr/bin/env python3
"""Unit tests for homelab-sub-clean."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[4]
SUB_CLEAN_PATH = REPO_ROOT / "servers/home-server/ops/bin/homelab-sub-clean"


def _load_sub_clean_module():
    loader = importlib.machinery.SourceFileLoader("homelab_sub_clean", str(SUB_CLEAN_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


sc = _load_sub_clean_module()


def _valid_srt_text(cues: int = 12) -> str:
    blocks = []
    for i in range(1, cues + 1):
        blocks.append(
            f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n"
            f"Dialogue line number {i} with enough text to pass the size check comfortably.\n"
        )
    return "\n".join(blocks)


def _set_old_mtime(path: Path, age_s: float = 600.0) -> None:
    ts = time.time() - age_s
    os.utime(path, (ts, ts))


def _extract_ffmpeg_outputs(argv: list[str]) -> list[tuple[str, str]]:
    outputs: list[tuple[str, str]] = []
    for i, token in enumerate(argv):
        if token == "-f" and i + 2 < len(argv):
            outputs.append((argv[i + 1], argv[i + 2]))
    return outputs


class TestTrackSelection(unittest.TestCase):
    def test_ranking_skips_bitmap_forced_commentary_and_prefers_clean_and_chs(self):
        streams = [
            # English: PGS (ignored), forced (ignored), commentary (ignored), SDH, clean subrip
            {"index": 2, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}},
            {"index": 3, "codec_type": "subtitle", "codec_name": "subrip", "disposition": {"forced": 1}, "tags": {"language": "eng"}},
            {"index": 4, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "Director Commentary"}},
            {"index": 5, "codec_type": "subtitle", "codec_name": "subrip", "disposition": {"hearing_impaired": 1}, "tags": {"language": "eng", "title": "SDH"}},
            {"index": 6, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "eng", "title": "Full"}},
            {"index": 7, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "Full"}},
            # Chinese: Traditional vs Simplified (higher index should still win)
            {"index": 8, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "chi", "title": "Traditional (CHT)"}},
            {"index": 9, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "zho", "title": "Simplified (CHS)"}},
            # Russian: only SDH webvtt available (still selected as fallback)
            {"index": 10, "codec_type": "subtitle", "codec_name": "webvtt", "tags": {"language": "rus", "title": "HI"}},
            # Signs & songs rejected
            {"index": 11, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "rus", "title": "Signs and Songs"}},
        ]
        self.assertEqual(sc.select_best_text_stream(streams, "en")["index"], 7)
        self.assertEqual(sc.select_best_text_stream(streams, "zh")["index"], 9)
        self.assertEqual(sc.select_best_text_stream(streams, "ru")["index"], 10)


class TestSubCleanPipeline(unittest.TestCase):
    def _make_env(self, root: Path) -> sc.SubCleanEnv:
        media = root / "media"
        (media / "movies").mkdir(parents=True)
        (media / "tv").mkdir(parents=True)
        env_file = root / "media-clean.env"
        env_file.write_text("JELLYFIN_API_KEY=example_jf_api_key_value_01\n", encoding="utf-8")
        return sc.SubCleanEnv(
            media_root=media,
            jellyfin_media_mount="/data/media",
            lock_file=root / "sub-clean.lock",
            env_file=env_file,
            min_extra_free_bytes=0,
        )

    def _base_probe(self, duration: str = "6000.0", subs: list[dict] | None = None) -> dict:
        streams: list[dict] = [
            {"index": 0, "codec_type": "video", "codec_name": "hevc", "disposition": {"attached_pic": 0}},
            {"index": 1, "codec_type": "audio", "codec_name": "eac3"},
        ]
        if subs:
            streams.extend(subs)
        return {"format": {"duration": duration}, "streams": streams}

    def test_hardlink_safe_strip_extract_sidecars_and_cue_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            torrents = root / "torrents"
            torrents.mkdir()

            mdir = env.media_root / "movies/Sample Movie (2026)"
            mdir.mkdir(parents=True)
            mkv = mdir / "Sample Movie (2026).mkv"
            orig_bytes = b"ORIGINAL_MKV_CONTENT_" * 200
            mkv.write_bytes(orig_bytes)
            _set_old_mtime(mkv)

            # Real hardlink in torrents/
            torrent_mkv = torrents / "Sample Movie (2026).mkv"
            os.link(mkv, torrent_mkv)
            orig_inode = os.stat(mkv).st_ino

            # Existing .en.srt and .zh.hi.srt must be preserved untouched; .ru.srt should be extracted.
            en_srt = mdir / "Sample Movie (2026).en.srt"
            zh_hi_srt = mdir / "Sample Movie (2026).zh.hi.srt"
            en_srt.write_text("KEEP_EN", encoding="utf-8")
            zh_hi_srt.write_text("KEEP_ZH_HI", encoding="utf-8")

            # Bitmap sidecars next to video (plus hardlink in torrents/ and an unrelated sibling "Sample Movie (2026) 2.idx")
            idx_file = mdir / "Sample Movie (2026).idx"
            sub_file = mdir / "Sample Movie (2026).sub"
            sup_file = mdir / "Sample Movie (2026).eng.sup"
            unrelated_idx = mdir / "Sample Movie (2026) 2.idx"
            for f in (idx_file, sub_file, sup_file, unrelated_idx):
                f.write_bytes(b"BITMAP_DATA")
                _set_old_mtime(f)
            torrent_idx = torrents / "Sample Movie (2026).idx"
            os.link(idx_file, torrent_idx)

            orig_probe = self._base_probe(
                subs=[
                    {"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}},
                    {"index": 3, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "rus"}},
                    {"index": 4, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "chi"}},
                ]
            )
            stripped_probe = self._base_probe(subs=[])
            stripped_bytes = b"STRIPPED_MKV_CONTENT_" * 190
            ffmpeg_calls: list[list[str]] = []

            def fake_run(argv: list[str], _timeout: float):
                if "ffprobe" in argv[3]:
                    target = argv[-1]
                    data = stripped_probe if ".tmp" in target else orig_probe
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data), stderr="")
                ffmpeg_calls.append(argv)
                for fmt, out_container in _extract_ffmpeg_outputs(argv):
                    out_host = env.media_root / out_container.removeprefix("/data/media/")
                    if fmt == "srt":
                        out_host.write_text(_valid_srt_text(12), encoding="utf-8")
                    else:
                        out_host.write_bytes(stripped_bytes)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            http_calls: list[tuple[str, str]] = []

            def fake_http(method: str, url: str, _hdr: dict[str, str], _t: float):
                http_calls.append((method, url))
                if method == "GET":
                    return []
                return None

            rc, stats = sc.run_sub_clean(env=env, run_cmd=fake_run, http_json=fake_http)
            self.assertEqual(rc, 0)
            self.assertEqual(stats.extracted_srts, 1)
            self.assertEqual(stats.stripped_mkvs, 1)
            self.assertEqual(stats.removed_bitmap_sidecars, 3)

            # Single-pass ffmpeg: 1 invocation extracts Russian (0:3) AND strips MKV (no "--" sentinel).
            self.assertEqual(len(ffmpeg_calls), 1)
            self.assertIn("0:3", ffmpeg_calls[0])
            self.assertNotIn("--", ffmpeg_calls[0])
            self.assertEqual(en_srt.read_text(encoding="utf-8"), "KEEP_EN")
            self.assertEqual(zh_hi_srt.read_text(encoding="utf-8"), "KEEP_ZH_HI")
            self.assertTrue((mdir / "Sample Movie (2026).ru.srt").is_file())

            # Hardlink safety: torrent_mkv keeps original inode & bytes; media mkv has new inode & stripped bytes
            self.assertEqual(os.stat(torrent_mkv).st_ino, orig_inode)
            self.assertEqual(torrent_mkv.read_bytes(), orig_bytes)
            self.assertNotEqual(os.stat(mkv).st_ino, orig_inode)
            self.assertEqual(mkv.read_bytes(), stripped_bytes)

            # Bitmap sidecars removed from media/, preserved in torrents/, unrelated sibling untouched
            self.assertFalse(idx_file.exists())
            self.assertFalse(sub_file.exists())
            self.assertFalse(sup_file.exists())
            self.assertTrue(torrent_idx.exists())
            self.assertTrue(unrelated_idx.exists())

            # Jellyfin library refresh triggered
            self.assertTrue(any(m == "POST" and u.endswith("/Library/Refresh") for m, u in http_calls))

    def test_rejects_short_extracted_srt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            mdir = env.media_root / "movies/Short Sub"
            mdir.mkdir(parents=True)
            mkv = mdir / "Short Sub.mkv"
            mkv.write_bytes(b"X" * 2000)
            _set_old_mtime(mkv)

            orig_probe = self._base_probe(
                subs=[{"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]
            )
            stripped_probe = self._base_probe(subs=[])

            def fake_run(argv: list[str], _timeout: float):
                if "ffprobe" in argv[3]:
                    data = stripped_probe if ".tmp" in argv[-1] else orig_probe
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data), stderr="")
                for fmt, out_container in _extract_ffmpeg_outputs(argv):
                    out_host = env.media_root / out_container.removeprefix("/data/media/")
                    if fmt == "srt":
                        out_host.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
                    else:
                        out_host.write_bytes(b"X" * 1900)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            rc, stats = sc.run_sub_clean(
                env=env,
                run_cmd=fake_run,
                http_json=lambda m, u, h, t: [] if m == "GET" else None,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(stats.extracted_srts, 0)
            self.assertFalse((mdir / "Short Sub.en.srt").exists())

    def test_fail_closed_remux_verification_preserves_original(self):
        cases = [
            ("missing_audio", {"format": {"duration": "6000.0"}, "streams": [{"index": 0, "codec_type": "video"}]}, b"X" * 1900),
            ("leftover_sub", None, b"X" * 1900),
            ("wrong_duration", {"format": {"duration": "5500.0"}, "streams": [{"index": 0, "codec_type": "video"}, {"index": 1, "codec_type": "audio"}]}, b"X" * 1900),
            ("too_small", {"format": {"duration": "6000.0"}, "streams": [{"index": 0, "codec_type": "video"}, {"index": 1, "codec_type": "audio"}]}, b"X" * 1000),
        ]
        for label, bad_probe, bad_bytes in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    env = self._make_env(root)
                    mdir = env.media_root / "movies/Test"
                    mdir.mkdir(parents=True)
                    mkv = mdir / "Test.mkv"
                    orig = b"ORIGINAL_" * 250
                    mkv.write_bytes(orig)
                    _set_old_mtime(mkv)
                    orig_inode = os.stat(mkv).st_ino

                    orig_probe = self._base_probe(
                        subs=[{"index": 2, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}}]
                    )
                    remux_probe = orig_probe if bad_probe is None else bad_probe

                    def fake_run(argv: list[str], _timeout: float):
                        if "ffprobe" in argv[3]:
                            data = remux_probe if ".tmp" in argv[-1] else orig_probe
                            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data), stderr="")
                        for fmt, out_container in _extract_ffmpeg_outputs(argv):
                            out_host = env.media_root / out_container.removeprefix("/data/media/")
                            if fmt == "srt":
                                out_host.write_text(_valid_srt_text(12), encoding="utf-8")
                            else:
                                out_host.write_bytes(bad_bytes)
                        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

                    rc, stats = sc.run_sub_clean(
                        env=env,
                        run_cmd=fake_run,
                        http_json=lambda m, u, h, t: [] if m == "GET" else None,
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stats.errors, 1)
                    self.assertEqual(os.stat(mkv).st_ino, orig_inode)
                    self.assertEqual(mkv.read_bytes(), orig)
                    leftovers = [p for p in mdir.iterdir() if p.name.startswith(".homelab-sub-clean.")]
                    self.assertEqual(leftovers, [])

    def test_recent_skip_clean_skip_active_playback_and_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            mdir = env.media_root / "movies/Recent"
            mdir.mkdir(parents=True)
            recent_mkv = mdir / "Recent.mkv"
            recent_mkv.write_bytes(b"NEW")

            old_clean = env.media_root / "movies/Clean/Clean.mkv"
            old_clean.parent.mkdir(parents=True)
            old_clean.write_bytes(b"CLEAN")
            _set_old_mtime(old_clean)

            old_dirty = env.media_root / "movies/Dirty/Dirty.mkv"
            old_dirty.parent.mkdir(parents=True)
            old_dirty.write_bytes(b"DIRTY")
            _set_old_mtime(old_dirty)
            sub = old_dirty.with_suffix(".sub")
            sub.write_bytes(b"BMP")
            _set_old_mtime(sub)

            # Active playback defers with exit 75
            rc_play, _ = sc.run_sub_clean(
                env=env,
                http_json=lambda m, u, h, t: [{"NowPlayingItem": {"Name": "Dune"}}],
            )
            self.assertEqual(rc_play, 75)

            def fake_run(argv: list[str], _timeout: float):
                if "Clean.mkv" in argv[-1]:
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self._base_probe(subs=[])), stderr="")
                if "Dirty.mkv" in argv[-1]:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps(
                            self._base_probe(
                                subs=[{"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]
                            )
                        ),
                        stderr="",
                    )
                raise AssertionError(f"Unexpected command during dry-run: {argv}")

            rc_dry, stats = sc.run_sub_clean(
                env=env,
                dry_run=True,
                run_cmd=fake_run,
                http_json=lambda m, u, h, t: [{"NowPlayingItem": {"Name": "Dune"}}],
            )
            self.assertEqual(rc_dry, 0)
            self.assertEqual(stats.skipped_recent, 1)
            self.assertEqual(stats.skipped_clean, 1)
            self.assertEqual(stats.extracted_srts, 1)
            self.assertEqual(stats.stripped_mkvs, 1)
            self.assertEqual(stats.removed_bitmap_sidecars, 1)
            self.assertTrue(sub.exists())
            self.assertEqual(old_dirty.read_bytes(), b"DIRTY")

    def test_single_pass_fallback_on_sub_error_and_stale_tmp_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            mdir = env.media_root / "movies/Fallback Test"
            mdir.mkdir(parents=True)
            mkv = mdir / "Fallback Test.mkv"
            orig = b"ORIGINAL_MKV_" * 200
            mkv.write_bytes(orig)
            _set_old_mtime(mkv)

            stale_tmp = mdir / ".homelab-sub-clean.99999.tmp"
            stale_tmp.write_bytes(b"STALE")
            _set_old_mtime(stale_tmp, age_s=900.0)

            fresh_tmp = mdir / ".homelab-sub-clean.88888.tmp"
            fresh_tmp.write_bytes(b"FRESH")
            _set_old_mtime(fresh_tmp, age_s=10.0)

            orig_probe = self._base_probe(
                subs=[{"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]
            )
            stripped_probe = self._base_probe(subs=[])
            stripped_bytes = b"STRIPPED_MKV_" * 190
            ffmpeg_calls: list[list[str]] = []

            def fake_run(argv: list[str], _timeout: float):
                if "ffprobe" in argv[3]:
                    data = stripped_probe if ".tmp" in argv[-1] else orig_probe
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data), stderr="")
                ffmpeg_calls.append(argv)
                if any(".tmp.srt" in tok for tok in argv):
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="broken subtitle track")
                for fmt, out_container in _extract_ffmpeg_outputs(argv):
                    out_host = env.media_root / out_container.removeprefix("/data/media/")
                    if fmt == "matroska":
                        out_host.write_bytes(stripped_bytes)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            rc, stats = sc.run_sub_clean(
                env=env,
                run_cmd=fake_run,
                http_json=lambda m, u, h, t: [] if m == "GET" else None,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(stats.stripped_mkvs, 1)
            self.assertEqual(stats.extracted_srts, 0)
            self.assertEqual(len(ffmpeg_calls), 2)
            self.assertEqual(mkv.read_bytes(), stripped_bytes)
            self.assertFalse(stale_tmp.exists())
            self.assertTrue(fresh_tmp.exists())
            pid_leftovers = [
                p for p in mdir.iterdir() if p.name.startswith(f".homelab-sub-clean.{os.getpid()}.")
            ]
            self.assertEqual(pid_leftovers, [])


if __name__ == "__main__":
    unittest.main()
