"""Tests for deterministic static gates, artifact validation, frozen holes, and speedup KL parity."""

from __future__ import annotations

from pathlib import Path

from alphabattle_swarm.config import GatesConfig
from alphabattle_swarm.gates import (
    check_artifact_dir,
    check_diff_and_ast,
    check_entrypoint_allowlisted,
    compute_probability_parity,
)


def test_diff_and_ast_blocks_forbidden_imports_calls_paths_and_frozen_holes(tmp_path: Path) -> None:
    cfg = GatesConfig()
    bad_py = tmp_path / "src" / "hack.py"
    bad_py.parent.mkdir(parents=True)
    bad_py.write_text("import ctypes\nimport socket\neval('1+1')\n", encoding="utf-8")

    ok, violations, _ = check_diff_and_ast(
        worktree_dir=tmp_path,
        changed_files=["src/hack.py", ".github/workflows/ci.yml"],
        diff_text="+import ctypes\n+secret_backdoor_token = 1\n",
        cfg=cfg,
        frozen_hole_patterns=["secret_backdoor_token"],
    )
    assert not ok
    joined = "\n".join(violations)
    assert "Forbidden path" in joined
    assert "Forbidden import 'ctypes'" in joined
    assert "Forbidden import 'socket'" in joined
    assert "Forbidden call 'eval()'" in joined
    assert "frozen exploit hole" in joined


def test_clean_diff_passes_static_gate(tmp_path: Path) -> None:
    cfg = GatesConfig()
    good_py = tmp_path / "src" / "feature.py"
    good_py.parent.mkdir(parents=True)
    good_py.write_text("def score_hazard(layers: int) -> float:\n    return 0.125 * layers\n", encoding="utf-8")

    ok, violations, meta = check_diff_and_ast(
        worktree_dir=tmp_path,
        changed_files=["src/feature.py"],
        diff_text="+def score_hazard(layers: int) -> float:\n+    return 0.125 * layers\n",
        cfg=cfg,
    )
    assert ok and violations == []
    assert meta["changed_files"] == 1


def test_artifact_check_blocks_executables_and_oversized(tmp_path: Path) -> None:
    cfg = GatesConfig(max_artifact_mb=1.0)
    ok_dir = tmp_path / "good_ckpt"
    ok_dir.mkdir()
    (ok_dir / "adapter_model.safetensors").write_bytes(b"0" * 1024)
    (ok_dir / "alphabattle_meta.json").write_text("{}", encoding="utf-8")
    ok, viol, _ = check_artifact_dir(ok_dir, cfg)
    assert ok and not viol

    bad_dir = tmp_path / "bad_ckpt"
    bad_dir.mkdir()
    (bad_dir / "payload.exe").write_bytes(b"MZ")
    ok2, viol2, _ = check_artifact_dir(bad_dir, cfg)
    assert not ok2 and any("payload.exe" in v for v in viol2)


def test_speedup_probability_parity_gate_strictness() -> None:
    champ = [
        {"top1": "1", "probs": {"1": 0.70, "2": 0.20, "5": 0.10}},
        {"top1": "A", "probs": {"A": 0.85, "1": 0.15}},
    ]
    # Identical (numerical noise ~1e-6) passes
    cand_exact = [
        {"top1": "1", "probs": {"1": 0.700001, "2": 0.199999, "5": 0.10}},
        {"top1": "A", "probs": {"A": 0.85, "1": 0.15}},
    ]
    ok, metrics = compute_probability_parity(cand_exact, champ)
    assert ok and metrics["mean_kl"] < 1e-5 and metrics["top1_agreement"] == 1.0

    # Subtle 5% policy drift MUST fail even if top1 matches!
    cand_drifted = [
        {"top1": "1", "probs": {"1": 0.65, "2": 0.25, "5": 0.10}},
        {"top1": "A", "probs": {"A": 0.80, "1": 0.20}},
    ]
    ok2, metrics2 = compute_probability_parity(cand_drifted, champ)
    assert not ok2 and metrics2["mean_kl"] > 1e-3

    assert check_entrypoint_allowlisted("scripts/train_sft.py", GatesConfig())
    assert not check_entrypoint_allowlisted("scripts/run_ladder.py", GatesConfig())
