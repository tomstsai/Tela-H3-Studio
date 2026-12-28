# -*- coding: utf-8 -*-
"""CodecOPSD / PCRG ref-token resolution for the 生视频 (video) pipeline.

Mirrors the swap-plan codec block (pipelines.py compile_swap_plan) for
compile_video_plan: recipe-driven ``ref_tokens`` resolves to codec only when
reference media exist, the engine is not windowed, codec_gazer is on and the
codecopsd LoRA is present; otherwise it falls back to full with a conflict.

Run with: python -m unittest discover -s tests -p 'test_*.py'.
"""
import json
import struct
import tempfile
import unittest
from pathlib import Path

from studio.compilers.pipelines import compile_video_plan
from studio.core.config_store import BUILTIN_RECIPES
from studio.schemas import VideoGenReq

CODEC_LORA = "codecopsd_minimax_h3_ref2va.safetensors"
PIKA_LORA = "pika_h3_flex_ref2va_v1_bf16.safetensors"


def _write_st(path: Path, tensors: dict, size_bytes: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(tensors).encode("utf-8")
    body = struct.pack("<Q", len(raw)) + raw
    with open(path, "wb") as f:
        f.write(body + b"\x00" * max(size_bytes - len(body), 16))
    if size_bytes:
        with open(path, "r+b") as f:
            f.truncate(size_bytes)


_LORA_TENSORS = {
    "lora_unet_blocks_0_attn_qkv_proj.alpha": {"dtype": "F32", "shape": [], "data_offsets": [0, 4]},
    "lora_unet_blocks_0_attn_qkv_proj.lora_down.weight": {"dtype": "BF16", "shape": [8, 8], "data_offsets": [4, 132]},
    "lora_unet_blocks_0_attn_qkv_proj.lora_up.weight": {"dtype": "BF16", "shape": [8, 8], "data_offsets": [132, 260]},
}


def _video_models_dir(mdir: Path, *, codec_at: str = "") -> Path:
    """Minimal video models dir; codec_at='' | 'root' | 'nested' places the codecopsd LoRA."""
    _write_st(mdir / "diffusion_models" / "minimax_h3_ref2va_pruned_int8_convrot.safetensors", {
        "adaln_t_table": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]},
        "blocks.40.attn_qkv_proj.weight": {"dtype": "I8", "shape": [1], "data_offsets": [4, 5]},
        "audio_proj.weight": {"dtype": "BF16", "shape": [1], "data_offsets": [5, 7]},
    }, 12 * 1024 * 1024)
    _write_st(mdir / "text_encoders" / "qwen3vl_32b_minimax_h3_int4.safetensors", {
        "model.layers.0.mlp.weight": {"dtype": "U8", "shape": [1], "data_offsets": [0, 1]},
    }, 105 * 1024 * 1024)
    _write_st(mdir / "vae" / "minimax_h3_video_vae_int8_convrot.safetensors", {
        "encoder.conv_in.weight": {"dtype": "BF16", "shape": [1], "data_offsets": [0, 2]},
    })
    _write_st(mdir / "vae" / "minimax_h3_audio_vae_fp32.safetensors", {
        "conv_in.weight": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]},
    })
    _write_st(mdir / "loras" / PIKA_LORA, _LORA_TENSORS, 2 * 1024 * 1024)
    if codec_at == "root":
        _write_st(mdir / "loras" / CODEC_LORA, _LORA_TENSORS, 2 * 1024 * 1024)
    elif codec_at == "nested":
        _write_st(mdir / "loras" / "sub" / CODEC_LORA, _LORA_TENSORS, 2 * 1024 * 1024)
    return mdir


def _doc(**overrides) -> dict:
    doc = {
        "gpu_name": "Mock RTX 5090",
        "gpu_cc": 120,
        "vram_total_gb": 32.0,
        "vram_free_gb": 28.0,
        "commit_avail_gb": 64.0,
        "tela_version": "0.5.24",
        "tela_caps": {"res_multistep": True, "preview_taeh3": False},
    }
    doc.update(overrides)
    return doc


def _video_plan(mdir: Path, *, doc_overrides: dict | None = None, **req_kwargs) -> dict:
    cfg = {"models_dir": str(mdir), "vram_policy": "auto", "text_quant": "auto"}
    req = VideoGenReq(prompt="", spark_mode="on", **req_kwargs)
    return compile_video_plan(req, cfg, _doc(**(doc_overrides or {})), is_preview=True)


def _cids(plan: dict) -> set[str]:
    return {c["id"] for c in plan["conflicts"]}


class BuiltinPika6CodecRecipeTests(unittest.TestCase):
    def test_recipe_shape_and_params(self) -> None:
        by_id = {r["id"]: r for r in BUILTIN_RECIPES}
        self.assertIn("builtin_pika6_codec", by_id)
        self.assertIn("builtin_pika6", by_id)
        rec = by_id["builtin_pika6_codec"]
        base = by_id["builtin_pika6"]
        self.assertTrue(rec["builtin"])
        self.assertEqual(rec["schema_version"], 2)
        self.assertEqual(rec["target_task"], "video")
        self.assertIn("codec", rec["scene_tags"])
        # Identical sampling payload to builtin_pika6 ...
        for key in ("lora", "sampler", "steps", "cfg", "knots", "window_mode", "aspect", "mp", "seconds"):
            self.assertEqual(rec["params"][key], base["params"][key], key)
        # ... plus the codec ref_tokens driver. The original recipe stays untouched.
        self.assertEqual(rec["params"]["ref_tokens"], "codec")
        self.assertNotIn("ref_tokens", base["params"])

    def test_recipe_ids_unique(self) -> None:
        ids = [r["id"] for r in BUILTIN_RECIPES]
        self.assertEqual(len(ids), len(set(ids)))


class VideoCodecResolutionTests(unittest.TestCase):
    def test_codec_resolved_from_nested_scan_and_lora_injected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = _video_models_dir(Path(tmp) / "models", codec_at="nested")
            plan = _video_plan(
                mdir,
                video_submode="multiref",
                ref_items=["picture_1.png"],
                ref_tokens="codec",
            )
            self.assertEqual(plan["effective"]["ref_tokens"], "codec")
            cmd = plan["cmd"]
            self.assertIn("--ref-tokens", cmd)
            self.assertEqual(cmd[cmd.index("--ref-tokens") + 1], "codec")
            injected = [t for t in cmd if t.endswith(f"{CODEC_LORA}:1.0:ref")]
            self.assertEqual(len(injected), 1, cmd)
            # solver_guards forbids codecopsd as the main LoRA — it must appear exactly once.
            self.assertEqual(sum(1 for t in cmd if CODEC_LORA in t), 1, cmd)
            # The main (pika) LoRA survives alongside the injected :ref LoRA.
            self.assertTrue(any(PIKA_LORA in t for t in cmd), cmd)
            self.assertFalse(
                _cids(plan) & {"codecopsd_missing", "codecopsd_no_gazer", "window_reftokens_mutex", "video_reftokens_no_refs"}
            )

    def test_codec_missing_lora_falls_back_to_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = _video_models_dir(Path(tmp) / "models")
            plan = _video_plan(
                mdir,
                video_submode="multiref",
                ref_items=["picture_1.png"],
                ref_tokens="codec",
            )
            self.assertEqual(plan["effective"]["ref_tokens"], "full")
            miss = [c for c in plan["conflicts"] if c["id"] == "codecopsd_missing"]
            self.assertEqual(len(miss), 1)
            self.assertFalse(miss[0]["hard"])
            self.assertEqual(miss[0]["fix_patch"], {"ref_tokens": "full"})
            self.assertNotIn("--ref-tokens", plan["cmd"])
            self.assertFalse(any(CODEC_LORA in t for t in plan["cmd"]))

    def test_codec_gazer_disabled_falls_back_to_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = _video_models_dir(Path(tmp) / "models", codec_at="root")
            plan = _video_plan(
                mdir,
                doc_overrides={"codec_gazer": False},
                video_submode="multiref",
                ref_items=["picture_1.png"],
                ref_tokens="codec",
            )
            self.assertEqual(plan["effective"]["ref_tokens"], "full")
            gazer = [c for c in plan["conflicts"] if c["id"] == "codecopsd_no_gazer"]
            self.assertEqual(len(gazer), 1)
            self.assertEqual(gazer[0]["fix_patch"], {"ref_tokens": "full", "ref_cache": "auto"})
            self.assertNotIn("--ref-tokens", plan["cmd"])

    def test_window_mutex_forces_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = _video_models_dir(Path(tmp) / "models", codec_at="root")
            plan = _video_plan(
                mdir,
                video_submode="multiref",
                ref_items=["picture_1.png"],
                ref_tokens="codec",
                window_mode="manual",
                seconds=10.0,
            )
            self.assertEqual(plan["effective"]["ref_tokens"], "full")
            mutex = [c for c in plan["conflicts"] if c["id"] == "window_reftokens_mutex"]
            self.assertEqual(len(mutex), 1)
            self.assertFalse(mutex[0]["hard"])
            self.assertNotIn("--ref-tokens", plan["cmd"])
            self.assertFalse(any(CODEC_LORA in t for t in plan["cmd"]))

    def test_no_reference_media_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = _video_models_dir(Path(tmp) / "models", codec_at="root")
            # standard submode without ref_image = pure t2v — nothing to compress.
            plan = _video_plan(mdir, ref_tokens="codec")
            self.assertEqual(plan["effective"]["ref_tokens"], "full")
            guard = [c for c in plan["conflicts"] if c["id"] == "video_reftokens_no_refs"]
            self.assertEqual(len(guard), 1)
            self.assertFalse(guard[0]["hard"])
            self.assertEqual(guard[0]["fix_patch"], {"ref_tokens": "full"})
            self.assertNotIn("--ref-tokens", plan["cmd"])

    def test_pcrg_validation_and_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = _video_models_dir(Path(tmp) / "models")
            base = {"video_submode": "multiref", "ref_items": ["picture_1.png"]}

            plan_bad_drop = _video_plan(mdir, ref_tokens="pcrg:1.5", **base)
            self.assertEqual(plan_bad_drop["effective"]["ref_tokens"], "full")
            bad = [c for c in plan_bad_drop["conflicts"] if c["id"] == "pcrg_invalid_params"]
            self.assertEqual(len(bad), 1)
            self.assertTrue(bad[0]["hard"])

            plan_bad_sigma = _video_plan(mdir, ref_tokens="pcrg:0.7:1.4", **base)
            self.assertEqual(plan_bad_sigma["effective"]["ref_tokens"], "full")
            self.assertTrue(any(c["id"] == "pcrg_invalid_params" for c in plan_bad_sigma["conflicts"]))

            plan_ok = _video_plan(mdir, ref_tokens="pcrg:0.7:0.4", **base)
            self.assertFalse(any(c["id"] == "pcrg_invalid_params" for c in plan_ok["conflicts"]))
            self.assertEqual(plan_ok["effective"]["ref_tokens"], "pcrg:0.7:0.4")
            cmd = plan_ok["cmd"]
            self.assertIn("--ref-tokens", cmd)
            self.assertEqual(cmd[cmd.index("--ref-tokens") + 1], "pcrg:0.7:0.4")
            # pcrg needs no LoRA injection.
            self.assertFalse(any(CODEC_LORA in t for t in cmd))

    def test_full_ref_tokens_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = _video_models_dir(Path(tmp) / "models", codec_at="root")
            plan = _video_plan(
                mdir,
                video_submode="multiref",
                ref_items=["picture_1.png"],
                ref_tokens="full",
            )
            self.assertEqual(plan["effective"]["ref_tokens"], "full")
            self.assertNotIn("--ref-tokens", plan["cmd"])
            self.assertFalse(any(CODEC_LORA in t for t in plan["cmd"]))
            self.assertFalse(_cids(plan) & {"video_reftokens_no_refs", "window_reftokens_mutex", "codecopsd_missing"})


if __name__ == "__main__":
    unittest.main()
