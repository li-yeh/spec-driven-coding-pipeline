from __future__ import annotations

from collections.abc import Iterable

from pipeline.config import (
    DEFAULT_ARCHIVE_ROUTES,
    DEFAULT_MAX_GOLDFISH_PATCH_LINES,
    DEFAULT_PROMPT_LANGUAGE,
    normalize_prompt_language,
)


def _use_zh(lang: str) -> bool:
    return normalize_prompt_language(lang) == "zh-TW"


_DOMAIN_FOCUS_ZH: dict[str, str] = {
    "HARDWARE_RTL": "特別檢查不可合成語法（`#delay`）、推論出 Latch、Reset 極性、位寬截斷、未初始化訊號與時序邊界。",
    "SOFTWARE_BACKEND": "特別檢查並發競態條件、資源／連線洩漏、例外處理遺漏、邊界輸入與回傳格式一致度。",
    "ALGORITHMS": "特別檢查時間／空間複雜度、極端輸入（空值、單元素、重複值、整數溢位）與數值精度邊界。",
    "GENERAL": "依專案語言與規格自主推導最容易被測試遺漏的隱含假設與邊界漏洞。",
}

_DOMAIN_FOCUS_EN: dict[str, str] = {
    "HARDWARE_RTL": "Focus on unsynthesizable RTL (`#delay`), inferred latches, reset polarity, bit-width truncation, uninitialized signals, and timing edges.",
    "SOFTWARE_BACKEND": "Focus on race conditions, resource/connection leaks, unhandled errors, boundary inputs, and output contract mismatches.",
    "ALGORITHMS": "Focus on time/space complexity, degenerate inputs (empty, singleton, duplicates, overflow), and numerical edge cases.",
    "GENERAL": "Derive the highest-risk hidden assumptions and boundary defects specific to the project's language and specification.",
}


def stage1_plan_prompt(
    domains: Iterable[str] | None = None,
    *,
    lang: str = DEFAULT_PROMPT_LANGUAGE,
) -> str:
    domain_list = list(domains) if domains is not None else list(DEFAULT_ARCHIVE_ROUTES.keys())
    domains_str = ", ".join(domain_list)

    if _use_zh(lang):
        return f"""
請閱讀 `_CLEAN_SPEC.md`（含 `[Emphasis Text: ...]` 重點標註）、`_FILE_TREE.txt` 與 `_AVAILABLE_TOOLS.txt`；若 `_CLEAN_SPEC.md` 標註有 `_spec_page_*.png` 視覺頁，請一併檢視。
**本階段僅做規劃**（不修改專案檔案、不執行編譯或測試），請在當前目錄產出合法純 JSON 檔案 `_PLAN.json`：
{{
  "domain": "從 [{domains_str}] 中擇一",
  "complexity": "SIMPLE（單純直白、無複雜邊界）| STANDARD（中等邏輯或多個邊界規範）| COMPLEX（多檔高相依、複雜時序／並發或長規格）",
  "execution_mode": "單檔高耦合核心選 SINGLE_STRONG；多檔低耦合模組選 BATCH_FAST",
  "spec_summary": "條列所有核心功能、介面簽章、極性／格式規範與邊界條件",
  "target_files": ["預期原地編輯或新增的實作檔相對路徑清單"],
  "protected_files": ["額外偵測到不可更動的評分腳本、既定測試或黃金測資相對路徑（無則填 []）"],
  "milestones": ["3~6 項精簡可驗收的實作里程碑標題"],
  "test_command": "僅從 _AVAILABLE_TOOLS.txt 已安裝工具組合的本機編譯與測試指令（注意相對路徑與目前 Shell 相容性）",
  "skeleton_contract": "僅 BATCH_FAST 需要：跨檔介面、標頭或 Port 簽章鎖定契約",
  "sub_tasks": ["僅 BATCH_FAST 需要：按相依順序切分的單檔實作目標陣列"]
}}
嚴格規則：`_PLAN.json` 必須為合法純 JSON，勿加 Markdown code fence。
"""

    return f"""
Read `_CLEAN_SPEC.md` (including inline `[Emphasis Text: ...]` callouts), `_FILE_TREE.txt`, and `_AVAILABLE_TOOLS.txt`. Inspect any `_spec_page_*.png` visual pages explicitly referenced in `_CLEAN_SPEC.md`.
**Planning only** (do not edit project files or run builds/tests). Create a valid plain JSON file `_PLAN.json` in the current directory:
{{
  "domain": "Choose one from [{domains_str}]",
  "complexity": "SIMPLE (straightforward single-core logic) | STANDARD (moderate logic/edge cases) | COMPLEX (multi-file coupling, concurrency/timing, or dense spec)",
  "execution_mode": "Use SINGLE_STRONG for tightly coupled cores; use BATCH_FAST for loosely coupled multi-file modules",
  "spec_summary": "Concise bullet list of core requirements, interface contracts, polarity/format rules, and edge cases",
  "target_files": ["Relative paths of implementation files to edit in place or create"],
  "protected_files": ["Any additional grading scripts, test suites, or golden data files that must remain untouched (or [])"],
  "milestones": ["3-6 concise, verifiable implementation milestone titles"],
  "test_command": "Local build/test command using only tools listed in _AVAILABLE_TOOLS.txt (accurate relative paths and shell-compatible syntax)",
  "skeleton_contract": "BATCH_FAST only: cross-file interface, header, or port signature contract to lock first",
  "sub_tasks": ["BATCH_FAST only: dependency-ordered list of single-file implementation goals"]
}}
Strict rule: `_PLAN.json` must be valid raw JSON without Markdown fences.
"""


def stage2_audit_plan_prompt(*, lang: str = DEFAULT_PROMPT_LANGUAGE) -> str:
    if _use_zh(lang):
        return """
你是獨立的技術審查員（不帶前期對話假設）。請比對 `_CLEAN_SPEC.md`、`_FILE_TREE.txt`、`_AVAILABLE_TOOLS.txt` 與 `_PLAN.json`（本階段僅稽核計畫，不執行編譯或測試）：
1. 【規格對齊】：核對 `_CLEAN_SPEC.md` 所有要求與 `[Emphasis Text]` 重點，補齊遺漏的邊界條件、介面極性或輸出格式規範。
2. 【檔案與保護檢查】：確認 `target_files` 指向正確的原地實作路徑，且既有 Testbench／評分腳本／黃金測資列於 `protected_files`。
3. 【驗證指令檢查】：確認 `test_command` 僅使用 `_AVAILABLE_TOOLS.txt` 內存在的工具與正確路徑。
請直接原地覆寫修訂後的合法純 JSON 至 `_PLAN.json` 後結束。
"""

    return """
You are an independent technical auditor with no prior assumptions. Cross-check `_CLEAN_SPEC.md`, `_FILE_TREE.txt`, `_AVAILABLE_TOOLS.txt`, and `_PLAN.json` (audit only — do not run builds or tests):
1. [Spec Alignment]: Verify all requirements and `[Emphasis Text]` callouts are captured in `spec_summary` (algorithms, interfaces, polarities, edge cases, exact output formats).
2. [Target & Protection]: Confirm `target_files` edit implementation files in place and any grading/test/golden files are listed in `protected_files`.
3. [Test Command]: Confirm `test_command` uses only tools available in `_AVAILABLE_TOOLS.txt` with valid relative paths.
Overwrite `_PLAN.json` in place with valid raw JSON, then stop.
"""


def stage4_single_impl_prompt(
    spec_summary: str,
    target_guidance: str,
    *,
    lang: str = DEFAULT_PROMPT_LANGUAGE,
) -> str:
    if _use_zh(lang):
        return f"""
請閱讀 `_CLEAN_SPEC.md` 與既有專案原始碼，完成核心實作：

【規格契約摘要】：
{spec_summary}

【目標檔案與注意事項】：
{target_guidance}

原則：
1. 僅原地編輯或新增待測實作檔（沙盒防護機制會自動守護既有目錄結構與 Testbench／黃金測資檔）。
2. 保留原有模組／函式對外介面與既有註解，除非規格書明確要求更動。
3. 寫完後可執行數秒內的快速語法／編譯確認（syntax/compile sanity check）；完整測試套件與反覆除錯將交由階段 5 接手。
"""

    return f"""
Read `_CLEAN_SPEC.md` and the existing source files, then implement the core solution:

[Specification Contract Summary]
{spec_summary}

[Target Files & Guidance]
{target_guidance}

Guidelines:
1. Edit or create only the implementation files in place (sandbox_guard protects existing directory layout, testbenches, and golden data automatically).
2. Preserve existing public interfaces and starter comments unless explicitly changed by the specification.
3. You may run a quick (few-second) syntax/compile sanity check after editing; defer full test suites and iterative debugging to Stage 5.
"""


def stage4_skeleton_prompt(
    skeleton_contract: str,
    *,
    lang: str = DEFAULT_PROMPT_LANGUAGE,
) -> str:
    if _use_zh(lang):
        return f"""
請閱讀 `_CLEAN_SPEC.md` 並先建立／鎖定專案的跨檔介面骨架：
{skeleton_contract}
原則：本步驟只定死檔案介面、標頭或 Port 簽章，不寫入完整商業邏輯；僅原地編輯實作檔，不更動既有 Testbench 或黃金測資檔。
"""

    return f"""
Read `_CLEAN_SPEC.md` and lock the cross-file interface skeleton first:
{skeleton_contract}
Guidelines: Lock interfaces, headers, and port signatures only without writing full business logic. Edit implementation files in place and leave existing testbenches/golden data untouched.
"""


def stage4_batch_worker_prompt(
    task_prompt: str,
    idx: int,
    total: int,
    *,
    lang: str = DEFAULT_PROMPT_LANGUAGE,
) -> str:
    if _use_zh(lang):
        return f"""
請閱讀 `_CLEAN_SPEC.md` 與已鎖定的介面骨架，完成第 {idx}/{total} 個子任務：
{task_prompt}
原則：僅實作本子任務負責的檔案並嚴守已鎖定的跨檔簽章；寫完可做快速語法檢查，完整整合測試交由階段 5。
"""

    return f"""
Read `_CLEAN_SPEC.md` and the locked interface skeleton, then complete sub-task {idx}/{total}:
{task_prompt}
Guidelines: Implement only the file(s) assigned to this sub-task while honoring locked cross-file signatures. Quick syntax checks are fine; defer full integration testing to Stage 5.
"""


def stage5_debug_prompt(
    test_cmd: str,
    round_idx: int,
    prev_log: str = "",
    *,
    guard_note: str = "",
    lang: str = DEFAULT_PROMPT_LANGUAGE,
) -> str:
    guard_block = f"\n{guard_note}\n" if guard_note else ""
    if _use_zh(lang):
        retry_note = f"\n【上一輪未通過紀錄，請優先針對此問題排查】：\n{prev_log[-2000:]}\n" if prev_log else ""
        return f"""
請閱讀 `_CLEAN_SPEC.md`，在終端機實際編譯並執行測試驗證目前實作（第 {round_idx} 輪除錯）：
1. 建議執行指令：`{test_cmd or "請依 _AVAILABLE_TOOLS.txt 選用合適的本機編譯與測試工具"}`
2. 只能修正待測實作程式碼（既有的 Testbench、評分腳本與黃金測資受防護不可更動）。
3. 若專案缺乏測試或覆蓋不足，所有臨時測試檔與編譯／模擬產物一律建在 `_ai_tmp/` 下，測試通過後清理即可。
4. 修正所有編譯錯誤、警告與規格不符處，重跑直到全部通過。
{guard_block}{retry_note}
最後一行必須獨立輸出 `[TESTS: PASSED]`（若無法解決則獨立輸出 `[TESTS: FAILED]` 並在前面簡述原因）。
"""

    retry_note = (
        f"\n[Previous Round Failure Log — Prioritize Fixing This]:\n{prev_log[-2000:]}\n"
        if prev_log
        else ""
    )
    return f"""
Read `_CLEAN_SPEC.md`, then build and run local verification tests against the current implementation (Debug Round {round_idx}):
1. Suggested command: `{test_cmd or "Select appropriate installed build/test tools from _AVAILABLE_TOOLS.txt"}`
2. Fix only the implementation code under test (existing testbenches, grading scripts, and golden data are protected).
3. If tests are missing or coverage is insufficient, place temporary test harnesses and build/simulation artifacts exclusively inside `_ai_tmp/`.
4. Resolve compilation errors, warnings, and spec mismatches until all checks pass.
{guard_block}{retry_note}
Your final non-empty line MUST be exactly `[TESTS: PASSED]` (or `[TESTS: FAILED]` preceded by a brief root-cause summary).
"""


def stage6_goldfish_prompt(
    test_cmd: str = "",
    *,
    domain: str = "GENERAL",
    max_patch_lines: int = DEFAULT_MAX_GOLDFISH_PATCH_LINES,
    lang: str = DEFAULT_PROMPT_LANGUAGE,
) -> str:
    domain_key = domain if domain in _DOMAIN_FOCUS_EN else "GENERAL"

    if _use_zh(lang):
        focus = _DOMAIN_FOCUS_ZH[domain_key]
        verify_hint = (
            f"\n- 若有局部修補，修補後必須重跑驗證指令確認通過：`{test_cmd}`（臨時測資放 `_ai_tmp/`）。"
            if test_cmd
            else ""
        )
        return f"""
你是一位冷酷、沒有前期開發對話包袱的獨立審查員（Goldfish 視角）。請使用繁體中文，優先檢視 `_CHANGE_DIFF.patch` 並對照 `_CLEAN_SPEC.md` 審查所有變更，依序執行三階段：

## 階段一：抓取隱含假設（金魚視角）
忘記任何開發過程假設，只看程式碼與 `_CLEAN_SPEC.md`，盤點未驗證的脆弱假設與真實漏洞。{focus}

## 階段二：紅隊對抗與最小化局部修補
針對階段一每個疑點嘗試反駁推翻：
- 若在現有架構／型別／規格下不可能發生（誤報），直接丟棄。
- 若無法推翻（真實缺陷），列出具體觸發條件（PoC），**僅針對該缺陷位置做最小化局部修補（建議不超過 {max_patch_lines} 行，嚴禁順手重構、重排格式或改動無關區塊）**；僅可編輯待測實作檔，不可更動既定 Testbench 或黃金測資。{verify_hint}

## 階段三：精煉審查報告
僅列出無法推翻的真實問題與處理結果（檔案與行號、違反假設、觸發條件、局部修復摘要）。
若確認最終程式碼 100% 符合 `_CLEAN_SPEC.md` 且無殘留真實缺陷，最後一行必須獨立輸出 `[STATUS: VERIFIED]`。
"""

    focus = _DOMAIN_FOCUS_EN[domain_key]
    verify_hint = (
        f"\n- After any surgical fix, re-run the verification command to confirm pass: `{test_cmd}` (place temporary tests in `_ai_tmp/`)."
        if test_cmd
        else ""
    )
    return f"""
You are a ruthless, independent external code reviewer with zero memory of prior development conversations (Goldfish perspective). Inspect `_CHANGE_DIFF.patch` first and cross-check all modified/added code strictly against `_CLEAN_SPEC.md` in three phases:

## Phase 1: Surface Hidden Assumptions (Goldfish Perspective)
Drop all prior assumptions and inspect only the code and `_CLEAN_SPEC.md`. Inventory unverified assumptions and defects. {focus}

## Phase 2: Adversarial Falsification & Minimal Surgical Fix
Attempt to disprove every candidate issue from Phase 1:
- If it cannot occur under the actual architecture, types, or spec (false positive), discard it immediately.
- If it cannot be disproven (verified defect), provide a concrete trigger/PoC and apply **only a minimal surgical fix at the exact fault site (aim for <= {max_patch_lines} changed lines; do NOT refactor, reformat, or touch unrelated code)**. Edit only implementation files; existing testbenches and golden data are protected.{verify_hint}

## Phase 3: Concise Final Review Report
List only verified issues and their resolution (file path, line range, violated assumption, trigger scenario, and fix summary).
If the final codebase satisfies 100% of `_CLEAN_SPEC.md` with zero remaining verified defects, your final non-empty line MUST be exactly `[STATUS: VERIFIED]`.
"""


def stage6b_readonly_recheck_prompt(
    patch_diff: str,
    *,
    lang: str = DEFAULT_PROMPT_LANGUAGE,
) -> str:
    clipped = patch_diff[-8000:] if len(patch_diff) > 8000 else patch_diff
    if _use_zh(lang):
        return f"""
你是獨立的**只讀**複審員（嚴禁修改、建立或刪除任何檔案）。
前一輪審查對程式碼套用了較大幅度的修補，請對照 `_CLEAN_SPEC.md` 檢查下方修補 Diff 是否引入新的 Regression、破壞既有介面或遺留規格漏洞：

```diff
{clipped}
```

請簡短輸出複審結論；若確認修補乾淨無新缺陷，最後一行必須獨立輸出 `[STATUS: VERIFIED]`，否則獨立輸出 `[STATUS: REJECTED]` 並說明原因。
"""

    return f"""
You are an independent **read-only** verifier (do NOT edit, create, or delete any files).
The previous review stage applied a substantial patch. Cross-check the patch diff below against `_CLEAN_SPEC.md` to verify it introduces no regressions, broken interfaces, or spec violations:

```diff
{clipped}
```

Output a concise verification verdict. If the patch is sound with zero new defects, your final non-empty line MUST be exactly `[STATUS: VERIFIED]`; otherwise output `[STATUS: REJECTED]` with the reason.
"""
