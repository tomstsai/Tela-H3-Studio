# -*- coding: utf-8 -*-
"""Tests for the v0.6.2 smart scene pack (BUNNY.Pack/1) service and endpoints.

Covers:
- studio/services/scene_pack.py: build/parse validation, duration clamping,
  mode alias folding, zip-slip rejection, per-segment picture/audio caps,
  asset dedup naming, prompt_file fallback, lora/recipe ignoring.
- /api/scene-pack/export and /api/scene-pack/import endpoints via TestClient
  with a patched OUTPUT_DIR, including the .aac upload rejection warning path.
"""

from __future__ import annotations

import base64
from io import BytesIO
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient

try:
    from PIL import Image
except ImportError:  # pragma: no cover - embedded Python bundle may omit Pillow
    Image = None

_FALLBACK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
)


def _png_bytes(color: tuple[int, int, int] = (50, 100, 150)) -> bytes:
    if Image is not None:
        buf = BytesIO()
        Image.new("RGB", (64, 64), color).save(buf, format="PNG")
        return buf.getvalue()
    return _FALLBACK_PNG


def _make_zip(manifest: dict, extra_members: dict[str, bytes] | None = None) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        for arc, blob in (extra_members or {}).items():
            zf.writestr(arc, blob)
    return buf.getvalue()


from studio import app as studio_app
from studio.services.scene_pack import (
    MAX_AUDIOS,
    MAX_PICTURES,
    PACK_FORMAT,
    ScenePackError,
    build_scene_pack_to_file,
    build_scene_pack_zip,
    pack_file_name,
    parse_scene_pack_zip,
    strip_asset_hash_prefix,
)


class ScenePackServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = TemporaryDirectory()
        self.out_dir = Path(self.td.name) / "outputs"
        (self.out_dir / "images").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.td.cleanup()

    # ---- export ----------------------------------------------------------

    def test_build_export_roundtrip_with_assets_and_modes(self) -> None:
        ref = self.out_dir / "images" / "hero_shot.png"
        ref.write_bytes(_png_bytes((10, 200, 30)))
        shots = [
            {"prompt": "first shot prompt", "seconds": 4, "chain": True, "ref": [str(ref)]},
            {"prompt": "second shot prompt", "seconds": 6, "chain": False, "ref": []},
        ]
        res = build_scene_pack_zip("My Pack", shots, self.out_dir)
        self.assertTrue(res["ok"])
        self.assertEqual(res["segment_count"], 2)
        self.assertEqual(res["asset_count"], 1)
        self.assertEqual(res["filename"], "My Pack.bunnypack.zip")
        self.assertFalse(res["warnings"])

        parsed = parse_scene_pack_zip(base64.b64decode(res["zip_base64"]))
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["title"], "My Pack")
        seg1, seg2 = parsed["segments"]
        self.assertEqual(seg1["mode"], "cut")
        self.assertFalse(seg1["chain"])  # first segment is always a hard cut on export
        self.assertEqual(seg1["duration"], 4.0)
        self.assertEqual(seg1["prompt"], "first shot prompt")
        self.assertEqual(seg2["mode"], "cut")  # chain=False -> hard cut
        self.assertFalse(seg2["chain"])
        # Deduplicated archive member keeps a sha prefix + original stem.
        arc = seg1["pictures"][0]
        self.assertTrue(arc.startswith("assets/"))
        self.assertRegex(arc, r"^assets/[0-9a-f]{12}_hero_shot\.png$")
        self.assertEqual(strip_asset_hash_prefix(arc), "hero_shot.png")
        self.assertEqual(parsed["assets"][arc], ref.read_bytes())

    def test_export_clamps_duration_and_skips_empty_shots(self) -> None:
        shots = [
            {"prompt": "too long", "seconds": 99},
            {"prompt": "   ", "seconds": 5, "ref": []},  # skipped entirely
        ]
        res = build_scene_pack_zip("", shots, self.out_dir)
        self.assertEqual(res["segment_count"], 1)
        self.assertEqual(res["warnings"], [
            "第 1 镜时长超出场景包范围，已截断",
            "第 2 镜提示词为空且无参考图，已跳过",
        ])
        parsed = parse_scene_pack_zip(base64.b64decode(res["zip_base64"]))
        self.assertEqual(parsed["segments"][0]["duration"], 15.0)
        self.assertEqual(parsed["title"], "未命名场景包")

    def test_export_raises_when_nothing_exportable(self) -> None:
        with self.assertRaises(ScenePackError):
            build_scene_pack_zip("x", [], self.out_dir)
        with self.assertRaises(ScenePackError):
            build_scene_pack_zip("x", [{"prompt": "", "ref": []}], self.out_dir)

    def test_export_skips_bad_refs_with_warnings(self) -> None:
        good = self.out_dir / "images" / "ok.png"
        good.write_bytes(_png_bytes())
        txt = self.out_dir / "images" / "notes.txt"
        txt.write_text("not an image", encoding="utf-8")
        shots = [{
            "prompt": "p",
            "seconds": 5,
            "ref": [str(good), str(self.out_dir / "images" / "ghost.png"), str(txt)],
        }]
        res = build_scene_pack_zip("t", shots, self.out_dir)
        self.assertEqual(res["segment_count"], 1)
        joined = " ".join(res["warnings"])
        self.assertIn("缺失", joined)
        self.assertIn("格式不支持", joined)
        parsed = parse_scene_pack_zip(base64.b64decode(res["zip_base64"]))
        self.assertEqual(len(parsed["segments"][0]["pictures"]), 1)

    def test_export_rejects_refs_outside_output_dir(self) -> None:
        outside = Path(self.td.name) / "outside.png"
        outside.write_bytes(_png_bytes())
        shots = [{"prompt": "p", "seconds": 5, "ref": [str(outside)]}]
        res = build_scene_pack_zip("t", shots, self.out_dir)
        self.assertEqual(res["segment_count"], 1)
        self.assertTrue(any("不在输出目录内" in w for w in res["warnings"]))
        self.assertEqual(res["asset_count"], 0)

    def test_export_deduplicates_identical_bytes(self) -> None:
        blob = _png_bytes((200, 10, 10))
        a = self.out_dir / "images" / "a.png"
        b = self.out_dir / "images" / "b_copy.png"
        a.write_bytes(blob)
        b.write_bytes(blob)
        shots = [
            {"prompt": "one", "seconds": 5, "ref": [str(a)]},
            {"prompt": "two", "seconds": 5, "ref": [str(b)]},
        ]
        res = build_scene_pack_zip("t", shots, self.out_dir)
        self.assertEqual(res["asset_count"], 1)
        parsed = parse_scene_pack_zip(base64.b64decode(res["zip_base64"]))
        arc1 = parsed["segments"][0]["pictures"][0]
        arc2 = parsed["segments"][1]["pictures"][0]
        self.assertEqual(arc1, arc2)
        self.assertTrue(arc1.endswith("_a.png"))

    def test_export_caps_references_at_nine(self) -> None:
        refs = []
        for i in range(MAX_PICTURES + 1):
            f = self.out_dir / "images" / f"r{i}.png"
            f.write_bytes(_png_bytes((i, i, i)))
            refs.append(str(f))
        shots = [{"prompt": "p", "seconds": 5, "ref": refs}]
        res = build_scene_pack_zip("t", shots, self.out_dir)
        self.assertTrue(any("已截断" in w for w in res["warnings"]))
        parsed = parse_scene_pack_zip(base64.b64decode(res["zip_base64"]))
        self.assertEqual(len(parsed["segments"][0]["pictures"]), MAX_PICTURES)

    def test_total_asset_limit_allows_roundtrip_of_importable_packs(self) -> None:
        # The importer accepts up to MAX_ZIP_BYTES of uncompressed members; the
        # exporter total-asset budget must cover that or a freshly imported pack
        # (e.g. the 181 MB 修灯人 18-segment pack) could not be re-exported.
        from studio.services import scene_pack as sp_mod

        self.assertGreaterEqual(sp_mod.MAX_TOTAL_ASSET_BYTES, sp_mod.MAX_ZIP_BYTES)
        # Both sides now budget 1 GB so very large asset sets round-trip.
        self.assertEqual(sp_mod.MAX_ZIP_BYTES, 1024 * 1024 * 1024)

    def test_build_to_file_writes_valid_zip_and_cleans_partial(self) -> None:
        ref = self.out_dir / "images" / "t.png"
        ref.write_bytes(_png_bytes((10, 200, 30)))
        dest = Path(self.td.name) / "out.zip"
        meta = build_scene_pack_to_file(
            dest, "ToFile", [{"prompt": "p", "seconds": 5, "ref": [str(ref)]}], self.out_dir
        )
        self.assertTrue(meta["ok"])
        self.assertEqual(meta["asset_count"], 1)
        self.assertNotIn("zip_base64", meta)
        parsed = parse_scene_pack_zip(dest.read_bytes())
        self.assertEqual(len(parsed["segments"]), 1)
        # Failure path: nothing exportable -> no partial file left behind.
        bad = Path(self.td.name) / "bad.zip"
        with self.assertRaises(ScenePackError):
            build_scene_pack_to_file(bad, "x", [], self.out_dir)
        self.assertFalse(bad.exists())

    def test_pack_file_name_sanitizes(self) -> None:
        self.assertEqual(pack_file_name("a/b:c*d"), "a_b_c_d.bunnypack.zip")
        self.assertEqual(pack_file_name("   "), "scene-pack.bunnypack.zip")

    # ---- parse ------------------------------------------------------------

    def test_parse_rejects_invalid_content(self) -> None:
        with self.assertRaises(ScenePackError):
            parse_scene_pack_zip("not bytes")
        with self.assertRaises(ScenePackError):
            parse_scene_pack_zip(b"")
        with self.assertRaises(ScenePackError):
            parse_scene_pack_zip(b"definitely not a zip")

    def test_parse_rejects_missing_or_wrong_manifest(self) -> None:
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("assets/thing.png", b"x")
        with self.assertRaises(ScenePackError):
            parse_scene_pack_zip(buf.getvalue())

        wrong = _make_zip({"format": "Other.Pack/9", "segments": [{"prompt": "p"}]})
        with self.assertRaises(ScenePackError):
            parse_scene_pack_zip(wrong)

        empty_segs = _make_zip({"format": PACK_FORMAT, "segments": []})
        with self.assertRaises(ScenePackError):
            parse_scene_pack_zip(empty_segs)

    def test_parse_rejects_zip_slip_member(self) -> None:
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", json.dumps({
                "format": PACK_FORMAT,
                "segments": [{"prompt": "p", "pictures": ["../evil.png"]}],
            }).encode("utf-8"))
            zf.writestr("../evil.png", b"x")
        with self.assertRaises(ScenePackError) as ctx:
            parse_scene_pack_zip(buf.getvalue())
        self.assertIn("非法文件路径", str(ctx.exception))

    def test_parse_enforces_picture_and_audio_caps(self) -> None:
        pics = [f"assets/p{i}.png" for i in range(MAX_PICTURES + 1)]
        zip_pics = _make_zip(
            {"format": PACK_FORMAT, "segments": [{"prompt": "p", "pictures": pics}]},
            {arc: b"x" for arc in pics},
        )
        with self.assertRaises(ScenePackError) as ctx:
            parse_scene_pack_zip(zip_pics)
        self.assertIn("参考图超过", str(ctx.exception))

        auds = [f"assets/a{i}.mp3" for i in range(MAX_AUDIOS + 1)]
        zip_auds = _make_zip(
            {"format": PACK_FORMAT, "segments": [{"prompt": "p", "audios": auds}]},
            {arc: b"x" for arc in auds},
        )
        with self.assertRaises(ScenePackError) as ctx:
            parse_scene_pack_zip(zip_auds)
        self.assertIn("参考音频超过", str(ctx.exception))

    def test_parse_clamps_duration_and_folds_mode_aliases(self) -> None:
        zip_bytes = _make_zip({"format": PACK_FORMAT, "segments": [
            {"prompt": "one", "duration": 99, "mode": "切镜"},
            {"prompt": "two", "duration": 3, "mode": "续接"},
            {"prompt": "three", "duration": "bad", "mode": "weird"},
        ]})
        parsed = parse_scene_pack_zip(zip_bytes)
        seg1, seg2, seg3 = parsed["segments"]
        self.assertEqual(seg1["duration"], 15.0)
        self.assertEqual(seg1["mode"], "cut")
        self.assertEqual(seg2["mode"], "continue")
        self.assertTrue(seg2["chain"])
        # Invalid duration falls back to default; unknown mode folds to continue.
        self.assertEqual(seg3["duration"], 5.0)
        self.assertEqual(seg3["mode"], "continue")
        joined = " ".join(parsed["warnings"])
        self.assertIn("已截断", joined)
        self.assertIn("已回退默认", joined)

    def test_parse_prompt_file_fallback_and_placeholder_bounds(self) -> None:
        zip_bytes = _make_zip(
            {"format": PACK_FORMAT, "segments": [
                {"prompt": "", "prompt_file": "prompts/one.txt", "pictures": ["assets/p.png"]},
            ]},
            {
                "prompts/one.txt": "loaded from file".encode("utf-8"),
                "assets/p.png": _png_bytes(),
            },
        )
        parsed = parse_scene_pack_zip(zip_bytes)
        self.assertEqual(parsed["segments"][0]["prompt"], "loaded from file")

        # Placeholder beyond available pictures is a hard error.
        bad = _make_zip(
            {"format": PACK_FORMAT, "segments": [
                {"prompt": "uses <Picture 2> but only one exists", "pictures": ["assets/p.png"]},
            ]},
            {"assets/p.png": _png_bytes()},
        )
        with self.assertRaises(ScenePackError) as ctx:
            parse_scene_pack_zip(bad)
        self.assertIn("超出参考图数量", str(ctx.exception))

    def test_parse_ignores_lora_and_recipe_fields(self) -> None:
        zip_bytes = _make_zip({"format": PACK_FORMAT, "segments": [{
            "prompt": "p",
            "duration": 5,
            "lora": "sneaky-lora.safetensors",
            "lora_file": "sneaky-lora.safetensors",
            "recipe": {"model": "other"},
        }]})
        parsed = parse_scene_pack_zip(zip_bytes)
        seg = parsed["segments"][0]
        self.assertNotIn("lora", seg)
        self.assertNotIn("lora_file", seg)
        self.assertNotIn("recipe", seg)
        self.assertEqual(seg["prompt"], "p")

    def test_parse_accepts_segments_shots_parts_aliases(self) -> None:
        for alias in ("segments", "shots", "parts"):
            zip_bytes = _make_zip({"format": PACK_FORMAT, alias: [{"prompt": "p", "duration": 2}]})
            parsed = parse_scene_pack_zip(zip_bytes)
            self.assertEqual(parsed["segments"][0]["duration"], 2.0, alias)


class ScenePackEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = TemporaryDirectory()
        self.out_dir = Path(self.td.name) / "outputs"
        for sub in ("images", "uploads"):
            (self.out_dir / sub).mkdir(parents=True, exist_ok=True)
        self.client = TestClient(studio_app.app)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_export_then_import_roundtrip(self) -> None:
        ref = self.out_dir / "images" / "hero.png"
        ref.write_bytes(_png_bytes((20, 90, 160)))
        shots = [
            {"prompt": "alpha shot", "seconds": 4, "chain": True, "ref": [str(ref)]},
            {"prompt": "beta shot", "seconds": 6, "chain": True, "ref": []},
        ]
        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            res = self.client.post("/api/scene-pack/export", json={"title": "Trip", "shots": shots})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["filename"], "Trip.bunnypack.zip")
        self.assertEqual(data["segment_count"], 2)
        zip_bytes = base64.b64decode(data["zip_base64"])

        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            imp = self.client.post(
                "/api/scene-pack/import",
                files={"file": ("trip.bunnypack.zip", zip_bytes, "application/zip")},
            )
        self.assertEqual(imp.status_code, 200)
        payload = imp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["title"], "Trip")
        self.assertEqual(len(payload["shots"]), 2)
        shot1 = payload["shots"][0]
        self.assertEqual(shot1["prompt"], "alpha shot")
        self.assertEqual(shot1["seconds"], 4.0)
        self.assertFalse(shot1["chain"])  # first segment forced to cut on export
        self.assertEqual(len(shot1["pictures"]), 1)
        pic = shot1["pictures"][0]
        # Hash prefix stripped, file copied into uploads and on disk.
        self.assertTrue(Path(pic["path"]).name.endswith("_hero.png"), pic["path"])
        self.assertTrue(Path(pic["path"]).exists())
        self.assertTrue(pic["url"])
        self.assertEqual(pic["name"], "hero.png")
        self.assertEqual(shot1["audios"], [])
        self.assertEqual(payload["shots"][1]["pictures"], [])

    def test_export_endpoint_rejects_empty_shots(self) -> None:
        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            res = self.client.post("/api/scene-pack/export", json={"title": "", "shots": []})
        self.assertEqual(res.status_code, 400)
        self.assertIn("没有可导出的分镜内容", res.json()["detail"])

    def test_export_file_then_download_roundtrip(self) -> None:
        from studio.routes import workspace_routes as wr_mod

        ref = self.out_dir / "images" / "hero.png"
        ref.write_bytes(_png_bytes((5, 5, 5)))
        shots = [{"prompt": "p", "seconds": 5, "ref": [str(ref)]}]
        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            res = self.client.post("/api/scene-pack/export-file", json={"title": "DL", "shots": shots})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["filename"], "DL.bunnypack.zip")
        self.assertNotIn("zip_base64", data)
        token = data["download_url"].rsplit("/", 1)[-1]
        dest, _name = wr_mod._SCENE_PACK_DOWNLOADS[token]
        self.assertTrue(dest.is_file())

        dl = self.client.get(data["download_url"])
        self.assertEqual(dl.status_code, 200)
        self.assertIn("attachment", dl.headers.get("content-disposition", ""))
        parsed = parse_scene_pack_zip(dl.content)
        self.assertEqual(len(parsed["segments"]), 1)

        # Token is single-use and the temp zip is deleted after serving.
        self.assertFalse(dest.is_file())
        again = self.client.get(data["download_url"])
        self.assertEqual(again.status_code, 404)

    def test_export_file_endpoint_rejects_empty_shots(self) -> None:
        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            res = self.client.post("/api/scene-pack/export-file", json={"title": "", "shots": []})
        self.assertEqual(res.status_code, 400)
        self.assertIn("没有可导出的分镜内容", res.json()["detail"])

    def test_import_endpoint_rejects_bad_zip(self) -> None:
        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            res = self.client.post(
                "/api/scene-pack/import",
                files={"file": ("bad.zip", b"not a zip at all", "application/zip")},
            )
        self.assertEqual(res.status_code, 400)
        self.assertTrue(res.json()["detail"])

    def test_import_endpoint_surfaces_aac_upload_rejection(self) -> None:
        zip_bytes = _make_zip(
            {"format": PACK_FORMAT, "segments": [
                {"prompt": "with audio", "duration": 5, "audios": ["assets/voice.aac"]},
            ]},
            {"assets/voice.aac": b"fakedac"},
        )
        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            res = self.client.post(
                "/api/scene-pack/import",
                files={"file": ("pack.bunnypack.zip", zip_bytes, "application/zip")},
            )
        self.assertEqual(res.status_code, 200)
        payload = res.json()
        self.assertEqual(len(payload["shots"]), 1)
        self.assertEqual(payload["shots"][0]["audios"], [])
        joined = " ".join(payload["warnings"])
        self.assertIn("voice.aac 导入失败", joined)

    def test_import_endpoint_missing_asset_becomes_warning_not_error(self) -> None:
        zip_bytes = _make_zip({"format": PACK_FORMAT, "segments": [
            {"prompt": "p", "duration": 5, "pictures": ["assets/ghost.png"]},
        ]})
        with patch.object(studio_app, "OUTPUT_DIR", self.out_dir):
            res = self.client.post(
                "/api/scene-pack/import",
                files={"file": ("pack.bunnypack.zip", zip_bytes, "application/zip")},
            )
        self.assertEqual(res.status_code, 200)
        payload = res.json()
        self.assertEqual(payload["shots"][0]["pictures"], [])
        self.assertTrue(any("缺失" in w for w in payload["warnings"]))


if __name__ == "__main__":
    unittest.main()
