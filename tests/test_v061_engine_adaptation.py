# -*- coding: utf-8 -*-
"""Regression tests for the tela v0.6.1 adaptation.

Covers: BEST_TELA_VERSION pins (backend + frontend fallback), the
``--prefix-noise-aug`` resolver (off/clamp/soft-skip semantics), the
hardware-doctor capability gate, and the soft-gate contract (the resolver's
cid must stay OUT of the hard readiness-conflict set so old engines skip
instead of blocking).
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studio import app as studio_app
from studio.compilers import specs_features, solver_guards
from studio.core import context as core_context, hardware_doctor
from studio.schemas import VideoGenReq


def _probe_empty() -> dict:
    """Stand-in for the CLI probe: no binary, no flags (old-engine shape)."""
    return {}


class V061EngineAdaptationTests(unittest.TestCase):
    # ---------- P0: version pins ----------

    def test_best_tela_version_pins(self) -> None:
        self.assertEqual(studio_app.BEST_TELA_VERSION, "0.6.1")
        self.assertEqual(core_context.BEST_TELA_VERSION, "0.6.1")
        # Studio version itself is untouched by the engine bump.
        self.assertEqual(studio_app.STUDIO_VERSION, "0.5.9")

    def test_frontend_best_version_fallback_pin(self) -> None:
        src = (ROOT / "studio" / "static" / "js" / "modals" / "system-modals.js").read_text(encoding="utf-8")
        # aboutVerLine fallback must match the backend pin.
        self.assertIn("tela_compat?.best_version || store.updateInfo?.tela_compat?.best_version || '0.6.1'", src)

    # ---------- P1: prefix-noise-aug schema ----------

    def test_prefix_noise_aug_field_defaults_off(self) -> None:
        req = VideoGenReq(prompt="x")
        self.assertTrue(hasattr(req, "prefix_noise_aug"))
        self.assertIsNone(req.prefix_noise_aug)

    # ---------- P1: resolver semantics ----------

    def test_resolve_off_for_empty_and_non_positive(self) -> None:
        for raw in (None, "", "   ", 0, "0", "0.0", -0.1):
            with self.subTest(raw=raw):
                self.assertEqual(
                    specs_features._resolve_prefix_noise_aug(raw, tela_version="0.6.1"), []
                )

    def test_resolve_off_for_unparseable_value(self) -> None:
        self.assertEqual(
            specs_features._resolve_prefix_noise_aug("abc", tela_version="0.6.1"), []
        )

    def test_resolve_compiles_flag_on_new_engine(self) -> None:
        with patch.object(studio_app, "_probe_tela_cli_capabilities", _probe_empty):
            conflicts: list = []
            flags = specs_features._resolve_prefix_noise_aug(
                0.3, tela_version="0.6.1", conflicts=conflicts
            )
        self.assertEqual(flags, ["--prefix-noise-aug", "0.3"])
        self.assertEqual(conflicts, [])

    def test_resolve_clamps_to_engine_cap(self) -> None:
        with patch.object(studio_app, "_probe_tela_cli_capabilities", _probe_empty):
            conflicts: list = []
            flags = specs_features._resolve_prefix_noise_aug(
                0.9, tela_version="0.6.1", conflicts=conflicts
            )
        self.assertEqual(flags, ["--prefix-noise-aug", "0.5"])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["id"], "prefix_noise_aug_clamped_060")
        self.assertEqual(conflicts[0]["layer"], "L3")
        self.assertFalse(conflicts[0]["hard"])
        self.assertEqual(conflicts[0]["severity"], "warn")

    def test_resolve_soft_skips_on_old_engine(self) -> None:
        # Probe says no flag AND version < 0.6.0 -> capability gate is off.
        with patch.object(studio_app, "_probe_tela_cli_capabilities", _probe_empty):
            conflicts: list = []
            flags = specs_features._resolve_prefix_noise_aug(
                0.3, tela_version="0.5.26", conflicts=conflicts
            )
        self.assertEqual(flags, [])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["id"], "prefix_noise_aug_requires_060")
        self.assertEqual(conflicts[0]["layer"], "L0")
        self.assertFalse(conflicts[0]["hard"])
        self.assertEqual(conflicts[0]["severity"], "warn")

    def test_soft_skip_cid_never_hard_blocks_readiness(self) -> None:
        # Unlike spectral_requires_0523, the PNA cids must NOT appear in the
        # readiness block-set: old engines skip the flag, they do not block runs.
        self.assertNotIn("prefix_noise_aug_requires_060", solver_guards._READINESS_CONFLICTS)
        self.assertNotIn("prefix_noise_aug_clamped_060", solver_guards._READINESS_CONFLICTS)

    def test_resolver_tolerates_missing_conflicts_list(self) -> None:
        # conflicts=None is allowed (callers that do not collect warnings).
        with patch.object(studio_app, "_probe_tela_cli_capabilities", _probe_empty):
            self.assertEqual(
                specs_features._resolve_prefix_noise_aug(0.9, tela_version="0.6.1", conflicts=None),
                ["--prefix-noise-aug", "0.5"],
            )

    # ---------- P1: capability gate ----------

    def test_capabilities_prefix_noise_aug_version_gate(self) -> None:
        with patch.object(studio_app, "_probe_tela_cli_capabilities", _probe_empty):
            caps_old = hardware_doctor.compute_tela_capabilities("0.5.26", probe_cli=True)
            caps_new = hardware_doctor.compute_tela_capabilities("0.6.1", probe_cli=True)
        self.assertFalse(caps_old["prefix_noise_aug"])
        self.assertTrue(caps_new["prefix_noise_aug"])

    def test_capabilities_default_dicts_carry_key(self) -> None:
        # Fallback dicts (probe-failure shapes) must carry the key so the UI
        # gating read `caps.prefix_noise_aug === false` never sees a KeyError.
        caps_fb = hardware_doctor.compute_tela_capabilities("0.6.1", probe_cli=False)
        self.assertIn("prefix_noise_aug", caps_fb)
        self.assertTrue(caps_fb["prefix_noise_aug"])

    # ---------- P1: frontend wiring (source-level, no browser) ----------

    def test_frontend_controls_and_picker_present(self) -> None:
        shared = (ROOT / "studio" / "static" / "js" / "components" / "shared-panels.js").read_text(encoding="utf-8")
        self.assertIn("injectPrefixNoiseAugControl", shared)
        self.assertIn("onPrefixNoiseAugInput", shared)
        storyboard = (ROOT / "studio" / "static" / "js" / "workspaces" / "video-storyboard.js").read_text(encoding="utf-8")
        self.assertIn("openShotGlobalPicker", storyboard)
        self.assertIn("sgpApply", storyboard)


if __name__ == "__main__":
    unittest.main()