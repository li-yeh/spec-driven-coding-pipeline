from __future__ import annotations

from pathlib import Path

from pipeline import sandbox_guard


def test_baseline_detects_and_restores_deleted_and_protected_files(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    dut = tmp_path / "src" / "top.v"
    tb = tmp_path / "src" / "top_tb.v"
    grader = tmp_path / "grade.py"

    dut.write_text("module top; endmodule\n", encoding="utf-8")
    tb.write_text("module top_tb; endmodule\n", encoding="utf-8")
    grader.write_text("print('grade')\n", encoding="utf-8")

    manifest = sandbox_guard.create_baseline(tmp_path)
    assert "src/top_tb.v" in manifest["protected"]
    assert "grade.py" not in manifest["protected"]

    added = sandbox_guard.register_protected_files(tmp_path, ["grade.py", "../escape.py"])
    assert added == ["grade.py"]

    # Mutate DUT (allowed), tamper protected testbench & grader (forbidden), delete DUT? No, delete tb? Test both:
    dut.write_text("module top; /* edited */ endmodule\n", encoding="utf-8")
    tb.write_text("module top_tb; /* tampered */ endmodule\n", encoding="utf-8")
    grader.unlink()

    violations = sandbox_guard.verify_invariants(tmp_path, restore=True)
    kinds = {(v.path, v.kind) for v in violations}
    assert ("src/top_tb.v", "protected_modified") in kinds
    assert ("grade.py", "deleted") in kinds
    assert len(violations) == 2

    # Protected files restored; DUT edit preserved
    assert tb.read_text(encoding="utf-8") == "module top_tb; endmodule\n"
    assert grader.read_text(encoding="utf-8") == "print('grade')\n"
    assert "/* edited */" in dut.read_text(encoding="utf-8")


def test_generate_change_diff_and_measure_patch_impact(tmp_path: Path) -> None:
    src = tmp_path / "app.py"
    src.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    sandbox_guard.create_baseline(tmp_path)

    src.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    diff_text = sandbox_guard.generate_change_diff(tmp_path)
    assert "-    return a - b" in diff_text
    assert "+    return a + b" in diff_text
    assert (tmp_path / sandbox_guard.CHANGE_DIFF_FILENAME).is_file()

    snap = sandbox_guard.capture_review_snapshot(tmp_path)
    src.write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
    changed_files, changed_lines, patch_diff = sandbox_guard.measure_patch_impact(tmp_path, snap)
    assert changed_files == ["app.py"]
    assert changed_lines == 2  # 1 removed + 1 added
    assert "+    return int(a) + int(b)" in patch_diff
