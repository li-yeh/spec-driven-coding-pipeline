# Spec-Driven Autonomous Coding Pipeline

[![CI](https://github.com/li-yeh/spec-driven-coding-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/li-yeh/spec-driven-coding-pipeline/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[English](README.md) | **繁體中文**

一套以**技術規格書為單一真實來源（Spec-Driven）**的 6 階段自主開發與無狀態紅隊審查管線。結合 **Python Watchdog**、**PyMuPDF 跨頁母片去噪視覺過濾**、**確定性沙盒硬防護（`sandbox_guard`）** 與 **Antigravity CLI (`agy`)**，將「讀規格 → 自適應規劃 → 實作 → 真機驗證除錯 → 失憶紅隊審查與修補複驗 → 分類歸檔」自動化為可斷點續跑、可審計、具額度控管的本機工作流。

---

## 核心特色

- **斷點續跑與原子狀態追蹤**：每個階段與 `BATCH_FAST` 子任務結束皆以原子寫入同步更新 `_STATE.json` 與 `_STATUS.md`。遇異常或 `Ctrl+C` 中斷時完整保留沙盒現場，下次啟動依來源指紋自動續跑（可用 `--fresh` 強制重跑、`--once` 單次批次執行）。
- **確定性沙盒硬防護（`sandbox_guard`）**：階段 0 自動於 `_ai_guard/` 建立雜湊基線與受保護檔案清單（既有的 Testbench、既定測試與黃金測資），不干擾原專案既有的 `.git/`。於階段 4、5、6 後自動偵測並原位還原被刪檔或被竄改的測試檔，並產出 `_CHANGE_DIFF.patch` 供審查聚焦。
- **跨頁母片去噪 PDF 抽取與視覺預算**：以單趟 `pymupdf` 分析建立 `PdfTemplateProfile`，自動剔除投影片重複 Logo、頁首分隔線、全頁底色框與主題色標題；彩色強調字改轉為行內 `[Emphasis Text: ...]` 標註，僅依視覺分數渲染前 `max_visual_pages` 張圖表頁（預設 `8` 張、`120 DPI`）。
- **即時串流進度與可控模型政策路由**：透過 `agy --output-format stream-json` 即時顯示工具呼叫與 15 秒心跳；強制互斥 `--model` 與 `--effort` 避免 CLI 衝突；內建零設定開箱預設，亦可透過 `model_policy`（白／黑名單、`preferred_families`、`strict_google_models`）與 `model_routing` 精準控管額度，並可於 `--doctor` 預覽實際退回鏈。
- **Goldfish 失憶紅隊審查與局部修補複驗**：階段 6 啟動全新無記憶進程，優先檢視 `_CHANGE_DIFF.patch` 並依領域掛載檢查焦點，要求嚴格末行 `[STATUS: VERIFIED]` 契約與最小化局部修補；只要階段 6 有修改實作碼，Python 端便自動獨立重跑 `test_command`，改動超過 `max_goldfish_patch_lines` 行時額外觸發只讀 **Stage 6b** 失憶複審。
- **多語言工具鏈偵測與中英雙語切換**：自動探測 RTL、C/C++、Python/`uv`、JS/TS、Rust、Go、Java 與 .NET 等本機 CLI 工具，並透過 `prompt_language` / `--lang` 一鍵切換中英文 Prompt 與審查報告。

---

## 架構流程圖

```text
dropzone/<task_folder>/      (內含規格書 .pdf 或 spec.md，以及任意層級專案原始碼)
         │
         ▼
[Stage 0] 沙盒初始化／斷點續跑 (prep.py, status_tracker.py, sandbox_guard.py)
         ├─ 比對來源指紋，若存在未完成斷點且未加 --fresh 則保留現場續跑
         ├─ 保留完整目錄結構複製專案（暫排 .pdf），建立 _ai_guard/ 雜湊與保護基線
         ├─ PyMuPDF 母片去噪：彩色強調轉行內 [Emphasis Text]，依預算渲染關鍵圖表頁
         └─ 產生 _CLEAN_SPEC.md / _FILE_TREE.txt / _AVAILABLE_TOOLS.txt / _AVAILABLE_MODELS.txt
         │
         ▼
[Stage 1] 規格規劃與契約定型 (model_routing.plan)
         └─ 產出精簡 _PLAN.json（domain、complexity、execution_mode、target/protected_files、test_command）
         │
         ▼
[Stage 2] 失憶計畫審查（SIMPLE + SINGLE_STRONG 預設自動跳過，可用 always_audit_plan 強制開啟）
         └─ 獨立新進程核對規格覆蓋度、保護檔案清單與驗證指令
         │
         ▼
[Stage 4] 自適應實作 + 階段後硬防護檢查
         ├─ SINGLE_STRONG：單發高推理實作（允許數秒內快速語法／編譯確認）
         └─ BATCH_FAST   ：4a 先鎖定跨檔介面契約 → 4b 依斷點分批實作子任務
         │
         ▼
[Stage 5] 真機編譯與迭代除錯（臨時測試與模擬產物統一隔離於 _ai_tmp/）
         ├─ Round 1：執行驗證指令，檢查嚴格末行 [TESTS: PASSED] 與 sandbox_guard 零違規
         ├─ Round 2：未通過或曾觸發違規還原時，自動升級 debug_escalation 深度修復
         └─ 比對 _ai_guard/baseline/ 產出 _CHANGE_DIFF.patch
         │
         ▼
[Stage 6] Goldfish 無狀態紅隊審查（動態領域焦點 + 最小化局部修補）
         ├─ 零改動且末行 [STATUS: VERIFIED]            → 直接通過準備歸檔
         ├─ 局部小修（<= max_goldfish_patch_lines）    → Python 獨立重跑 test_command 驗證
         └─ 超標大改（> 門檻或開啟 strict_post_patch） → 額外啟動只讀 Stage 6b 失憶複審
         │
         ▼
[Finalize] 清理控制檔、_spec_page_*.png、_ai_tmp/ 與 _ai_guard/，並精確還原原 .pdf
         ├─ VERIFIED     → 依 domain 歸檔至 archive_routes，原包移入 processed_drops/
         ├─ NEEDS_REVIEW → 保留完整現場與 AI_FINAL_REVIEW.md 至 needs_review/
         └─ 異常／Ctrl+C → 現場與 _STATE.json 原地保留，下次啟動自動續跑
```

---

## 設計取捨（Design Trade-offs）

### 1. Harness 管不變量，Prompt 講契約
- 過往靠 Prompt 重複叮嚀「嚴禁刪檔、修改前建 `.bak`」既耗費工具呼叫、又仍是軟約束。將檔案與測資保護下移至 `sandbox_guard.py` 後，違規會由 Python 確定性還原，同時大幅精簡 Prompt，讓高推理模型專注解決核心問題。

### 2. 耦合度導向實作與自適應審查
- **高耦合單檔／核心引擎（`SINGLE_STRONG`）**交由單次高推理實作，避免跨輪割裂狀態；**多檔低耦合專案（`BATCH_FAST`）**先於 4a 鎖定跨檔介面再於 4b 分批實作。
- 單純單檔任務（`SIMPLE + SINGLE_STRONG`）預設略過 Stage 2 以節省時間與額度，中大型或多檔任務仍保留獨立失憶審計畫（可透過 `always_audit_plan: true` 強制每題必審）。

### 3. 跨頁母片去噪與行內重點標註
- 單頁式偵測容易因投影片 Logo、頁首線條或紅字造成整份 PDF 大量轉圖。透過跨頁頻率統計自動辨識母片雜訊，並將彩色強調字轉為行內 `[Emphasis Text: ...]`，在零遺漏前提下大幅降低多模態 Token 開銷。

---

## 專案結構

```text
spec-driven-coding-pipeline/
├── src/pipeline/
│   ├── __init__.py
│   ├── __main__.py        # 支援 `python -m pipeline`
│   ├── main.py            # Watchdog 監聽、斷點續跑主流程、Stage 6b、CLI（--doctor/--once/--fresh）
│   ├── agy_runner.py      # stream-json 即時進度渲染、參數衝突防護、ModelPolicy 路由與退回階梯
│   ├── status_tracker.py  # 原子落盤 _STATE.json / _STATUS.md 與指紋斷點續跑
│   ├── sandbox_guard.py   # SHA-256 基線清冊、受保護檔自動還原、Diff 與修補行數計算
│   ├── prep.py            # 跨頁母片去噪 PDF 抽取、視覺頁預算、檔案樹與多語言工具探測
│   ├── prompts.py         # 精簡雙語（en / zh-TW）Prompt 與領域焦點審查範本
│   └── config.py          # YAML 載入驗證、零設定 ModelPolicy 與 StageModelRoute 預設
├── skills/
│   └── goldfish-review/
│       └── SKILL.md       # Stage 6 無狀態紅隊審查技能範本
├── tests/
│   ├── test_agy_runner.py     # 模型／強度互斥、stream-json 解析、黑名單與 strict 退回測試
│   ├── test_config.py         # YAML Schema 驗證、model_policy / model_routing 三種寫法解析
│   ├── test_pipeline_resume.py# 斷點續跑、BATCH_FAST/R2 續跑、Stage 2 跳過、Stage 6b 與 Guard 阻擋
│   ├── test_prep.py           # 結構保留複製、母片去噪、視覺預算與多語言工具探測
│   ├── test_prompts.py        # 雙語切換、領域焦點隔離與 CLI 參數解析
│   └── test_sandbox_guard.py  # 基線還原、受保護檔防護、Diff 產出與改動行數計算
├── examples/
│   └── token_bucket_demo/
│       └── spec.md        # 自包含示範規格（執行緒安全 Token Bucket 限流器）
├── scripts/
│   └── start.bat          # Windows 快速啟動腳本
├── config.example.yaml    # 乾淨的設定範本（附可選進階模型政策與路由範例）
├── pyproject.toml         # PEP 621 專案設定（Python >= 3.12）
├── .gitignore
├── LICENSE                # MIT License
├── README.md              # 英文說明文件
└── README.zh-TW.md        # 繁體中文說明文件
```

---

## 快速上手

### 1. 安裝相依套件（建議使用 `uv`）
需要 **Python >= 3.12** 與已登入的 **Antigravity CLI (`agy`)**：

```bash
uv sync --extra dev
```

### 2. 建立本機設定檔（內建零設定開箱預設）
從範本複製一份 `config.yaml`（已被 `.gitignore` 排除，個人路徑與模型策略不會誤推至遠端）：

```bash
# macOS / Linux / Git Bash
cp config.example.yaml config.yaml

# Windows PowerShell
Copy-Item config.example.yaml config.yaml
```

所有進階參數（`model_policy`、`model_routing`、`always_audit_plan`、`max_goldfish_patch_lines`）皆為**可選欄位**，不填也能開箱即用。若需嚴格控管額度，可在 `config.yaml` 取消註解並自訂（`model_routing` 支援單一字串、有序清單、或 `{ models, effort }` 物件三種寫法）：

```yaml
model_policy:
  prefer_google_models: true
  strict_google_models: true       # 候選全失敗直接停在斷點，絕不退回 auto 消耗非 Gemini 額度
  deny_patterns: ["*carbon*"]      # 排除不想使用的模型系列
```

### 3. 選擇 AI 指令與審查報告語言（支援英文 / 繁體中文）
優先順序為：**指令列 `--lang` > `config.yaml` > 預設 `en`**，支援 `--config` 或環境變數 `PIPELINE_CONFIG` 指定設定檔位置。

### 4. 安裝 Goldfish 審查技能範本（建議）
```bash
# macOS / Linux
mkdir -p ~/.gemini/skills/goldfish-review
cp skills/goldfish-review/SKILL.md ~/.gemini/skills/goldfish-review/SKILL.md

# Windows PowerShell
New-Item -ItemType Directory -Force "$HOME\.gemini\skills\goldfish-review" | Out-Null
Copy-Item skills\goldfish-review\SKILL.md "$HOME\.gemini\skills\goldfish-review\SKILL.md"
```

### 5. 執行環境健檢與路由預覽 (`--doctor`)
```bash
uv run python -m pipeline --doctor
```

### 6. 啟動管線並執行示範任務
首次使用前，請先在沙盒目錄啟動一次 `agy` 完成資料夾信任，隨後即可啟動：

```bash
# 持續監聽模式（自動支援斷點續跑）
uv run python -m pipeline

# 單次批次模式（處理完 dropzone/ 內現有任務後結束）
uv run python -m pipeline --once

# 忽略斷點從階段 0 重跑，並臨時切換繁體中文 Prompt 與審查報告
uv run python -m pipeline --once --fresh --lang zh-TW

# 或使用安裝後的 CLI 入口點
uv run spec-pipeline --config ./config.yaml
```

Windows 使用者亦可直接執行 `scripts\start.bat`。接著將示範任務複製進 `dropzone/` 即可測試完整流程：

```bash
cp -r examples/token_bucket_demo dropzone/token_bucket_demo
uv run python -m pipeline --once
```

---

## 執行單元測試

```bash
uv run pytest -v
```

---

## Roadmap

- [x] 6 階段沙盒隔離管線、`stream-json` 即時進度與三層容災退回
- [x] 原子斷點續跑（`_STATE.json` / `_STATUS.md`）、`--once` 與 `--fresh`
- [x] 確定性 `sandbox_guard` 硬防護、`_CHANGE_DIFF.patch` 與 Stage 6b 局部修補複審
- [x] 跨頁母片去噪 PDF 抽取、行內 `[Emphasis Text]` 與視覺頁預算控管
- [x] 政策驅動模型路由（`model_policy` / `model_routing`）與 `--doctor` 路由預覽
- [x] GitHub Actions CI 自動執行 `pytest` 與 `--doctor` 檢查
- [ ] 整合本機 Ollama（3B）進行日誌壓縮與前置雜訊過濾
- [ ] 微調輕量級本機路由模型，產出嚴格合規的 JSON 規劃藍圖

---

## License

本專案採用 [MIT License](LICENSE) 釋出。
