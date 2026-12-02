from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, TextIO

from pipeline.config import ModelPolicy, StageModelRoute

VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
PREFER_GOOGLE_MODELS = True  # Prefer Google (gemini-*) models by default to preserve third-party quota
HEARTBEAT_INTERVAL_SEC = 15.0  # Heartbeat interval (seconds) when stream output is silent
STREAM_JSON_ENABLED = True  # Enable --output-format stream-json for live progress output

_TOOL_BRIEF_KEYS = (
    "path",
    "file_path",
    "Path",
    "TargetFile",
    "command",
    "CommandLine",
    "cmd",
    "query",
    "pattern",
    "description",
    "toolSummary",
)
_EFFORT_ERR_HINTS = (
    "conflict",
    "not supported",
    "invalid",
    "cannot",
    "unknown flag",
    "mutually exclusive",
)


@dataclass
class AgyRunResult:
    """Structured outcome from a headless agy execution."""

    output: str
    model_used: str
    elapsed_sec: float
    fallback_used: bool = False
    tool_calls: int = 0


def find_agy_binary() -> str | None:
    """Locate the agy CLI executable in PATH."""
    return shutil.which("agy")


def _agy_bin() -> str:
    return find_agy_binary() or "agy"


def _is_google_model(model_id: str) -> bool:
    return model_id.lower().startswith("gemini-")


def parse_live_model_ids(raw_models_text: str) -> list[str]:
    """Extract clean model IDs from fetch_live_models() text output."""
    result: list[str] = []
    for ln in raw_models_text.splitlines():
        s = ln.strip()
        if not s or s.startswith("("):
            continue
        result.append(s)
    return result


def is_model_allowed(model_id: str, policy: ModelPolicy) -> bool:
    """Check whether a model ID satisfies allow_patterns and is not blocked by deny_patterns."""
    lower = model_id.strip().lower()
    if not lower:
        return False
    if policy.deny_patterns and any(fnmatch.fnmatch(lower, p.lower()) for p in policy.deny_patterns):
        return False
    if policy.allow_patterns:
        return any(fnmatch.fnmatch(lower, p.lower()) for p in policy.allow_patterns)
    if policy.prefer_google_models:
        return _is_google_model(lower)
    return True


def filter_models_by_policy(model_ids: Sequence[str], policy: ModelPolicy) -> list[str]:
    """Filter model IDs according to ModelPolicy allow/deny patterns."""
    return [m for m in model_ids if is_model_allowed(m, policy)]


def _extract_version_tuple(model_id: str) -> tuple[int, int]:
    match = re.search(r"gemini-(\d+)(?:\.(\d+))?", model_id.lower())
    if not match:
        return (0, 0)
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor)


def _rank_models_for_role(
    model_ids: Sequence[str],
    role: str,
    effort: str,
    preferred_families: Sequence[str],
) -> list[str]:
    """Deterministically rank eligible models by family preference, effort tier, and version."""
    eff = effort.strip().lower()
    is_worker = role == "batch_worker" or eff == "low"
    want_strongest = eff in {"xhigh", "max"} or role in {"debug_escalation", "goldfish"}
    want_high = eff == "high"

    def _score(mid: str) -> tuple[int, int, tuple[int, int], int]:
        lower = mid.lower()
        # 1. Effort / tier fit
        if is_worker:
            if "flash" in lower or "lite" in lower:
                tier_score = 40
            elif "-low" in lower or "-medium" in lower:
                tier_score = 30
            else:
                tier_score = 10
        elif want_strongest:
            if "-xhigh" in lower or "-max" in lower:
                tier_score = 40
            elif "-high" in lower or "-pro" in lower:
                tier_score = 30
            elif "-medium" in lower:
                tier_score = 20
            else:
                tier_score = 10
        elif want_high:
            if "-high" in lower:
                tier_score = 40
            elif "-xhigh" in lower or "-pro" in lower:
                tier_score = 35
            elif "-medium" in lower:
                tier_score = 20
            else:
                tier_score = 10
        else:  # medium / balanced
            if "-medium" in lower:
                tier_score = 40
            elif "flash" in lower:
                tier_score = 30
            elif "-high" in lower:
                tier_score = 20
            else:
                tier_score = 10

        # 2. Family preference order from config
        fam_score = 0
        for idx, fam in enumerate(preferred_families):
            if fam.lower() in lower:
                fam_score = len(preferred_families) - idx
                break

        # 3. Version recency
        ver = _extract_version_tuple(lower)

        # Prefer higher tier fit -> preferred family -> newer version
        # For explicit preferred_families ordering, weight family ahead of minor tier differences
        return (fam_score, tier_score, ver, -len(lower))

    return sorted(model_ids, key=_score, reverse=True)


def resolve_stage_candidates(
    role: str,
    route: StageModelRoute,
    live_models: Sequence[str],
    policy: ModelPolicy,
) -> tuple[list[str], str]:
    """
    Resolve ordered explicit model candidates and fallback effort for a pipeline role.
    Returns (explicit_model_candidates, effort).
    """
    effort = route.effort.strip().lower() if route.effort else "medium"
    requested = [m.strip() for m in route.models if m.strip()]
    eligible_live = filter_models_by_policy(live_models, policy)
    live_set = set(eligible_live)

    explicit: list[str] = []
    has_auto = False
    for m in requested:
        if m.lower() == "auto":
            has_auto = True
            continue
        if is_model_allowed(m, policy):
            if not live_set or m in live_set:
                explicit.append(m)

    if not explicit and not has_auto:
        # User specified explicit models that were not in live_set; keep policy-allowed ones in order
        explicit = [m for m in requested if is_model_allowed(m, policy)]

    if has_auto and eligible_live:
        ranked = _rank_models_for_role(eligible_live, role, effort, policy.preferred_families)
        for m in ranked[:2]:
            if m not in explicit:
                explicit.append(m)

    return explicit, effort


def _format_mmss(seconds: float) -> str:
    m, s = divmod(max(0, int(seconds)), 60)
    return f"{m:02d}:{s:02d}"


def _truncate(text: str, max_len: int = 72) -> str:
    clean = " ".join(str(text).split())
    return clean if len(clean) <= max_len else clean[: max_len - 1] + "..."


def _first_str(mapping: Any, *keys: str) -> str:
    if not isinstance(mapping, dict):
        return ""
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _runtime_env(extra_tool_dirs: list[Path] | None = None) -> dict[str, str]:
    """Augment subprocess PATH with configured tool directories (e.g., local simulators)."""
    env = os.environ.copy()
    path = env.get("PATH", "")
    candidate_dirs = list(extra_tool_dirs or [])
    default_iverilog = Path(r"C:\iverilog\bin")
    if os.name == "nt" and default_iverilog.is_dir():
        candidate_dirs.append(default_iverilog)

    for d in candidate_dirs:
        if d.is_dir() and str(d).lower() not in path.lower():
            path = f"{d}{os.pathsep}{path}"
    env["PATH"] = path
    return env


def resolve_model_and_effort(
    model: str | None,
    effort: str | None,
) -> tuple[str | None, str | None]:
    """Normalize --model and --effort so both are never passed simultaneously."""
    norm_model = (model or "").strip()
    if norm_model and norm_model.lower() != "auto":
        return norm_model, None
    norm_effort = (effort or "").strip().lower()
    return None, (norm_effort if norm_effort in VALID_EFFORTS else None)


def build_agy_cmd(
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    timeout: str = "30m",
    stream_json: bool = STREAM_JSON_ENABLED,
) -> list[str]:
    """Assemble a conflict-free agy CLI command."""
    use_model, use_effort = resolve_model_and_effort(model, effort)
    cmd = [
        _agy_bin(),
        "-p",
        prompt,
        "--print-timeout",
        timeout,
        "--dangerously-skip-permissions",  # Scoped strictly to the isolated sandbox directory
    ]
    if stream_json:
        cmd += ["--output-format", "stream-json"]
    if use_model:
        cmd += ["--model", use_model]
    elif use_effort:
        cmd += ["--effort", use_effort]
    return cmd


def _extract_tool_brief(tool_info: Any) -> tuple[str, str]:
    if isinstance(tool_info, str):
        return tool_info, ""
    if not isinstance(tool_info, dict):
        return "tool", ""
    name = _first_str(tool_info, "name", "tool_name", "tool", "type") or "tool"
    args = tool_info.get("arguments") or tool_info.get("args") or tool_info.get("input") or tool_info
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return name, _truncate(args)
    brief = _first_str(args, *_TOOL_BRIEF_KEYS)
    return name, (_truncate(brief) if brief else "")


class StreamProgressRenderer:
    """Parse agy --output-format stream-json NDJSON events and render live progress."""

    def __init__(
        self,
        step_name: str,
        stream: TextIO | None = None,
        start_ts: float | None = None,
    ) -> None:
        self.step_name = step_name
        self.stream = stream if stream is not None else sys.stdout
        self.start_ts = start_ts if start_ts is not None else time.monotonic()
        self.last_activity_ts = self.start_ts
        self.last_status = "initializing"
        self.tool_calls = 0
        self.result_status: str | None = None
        self.result_error = ""

        self._lock = threading.Lock()
        self._in_text = False
        self._seen: set[tuple[Any, ...]] = set()
        self._text_chunks: list[str] = []
        self._plain_lines: list[str] = []
        self._final_response: str | None = None

    def elapsed(self) -> float:
        return time.monotonic() - self.start_ts

    def _end_text_locked(self) -> None:
        if self._in_text:
            self.stream.write("\n")
            self.stream.flush()
            self._in_text = False

    def _emit_locked(self, tag: str, text: str) -> None:
        self._end_text_locked()
        self.stream.write(f"  [{_format_mmss(self.elapsed())}] {tag} {text}\n")
        self.stream.flush()

    def _emit_once_locked(self, key: tuple[Any, ...], tag: str, text: str, status: str) -> bool:
        if key in self._seen:
            return False
        self._seen.add(key)
        self.last_status = status
        self._emit_locked(tag, text)
        return True

    def _write_delta_locked(self, delta: str) -> None:
        self._text_chunks.append(delta)
        self.last_status = "streaming response"
        if not self._in_text:
            self.stream.write(f"  [{_format_mmss(self.elapsed())}] [out] ")
            self._in_text = True
        self.stream.write(delta)
        self.stream.flush()

    def emit_heartbeat(self) -> None:
        with self._lock:
            self._emit_locked("[...]", f"[{self.step_name}] still running ({self.last_status})")

    def finish(self) -> None:
        with self._lock:
            self._end_text_locked()

    def feed_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        with self._lock:
            self.last_activity_ts = time.monotonic()
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                self._plain_lines.append(line)
                self._emit_locked("|", _truncate(line, 120))
                return
            if not isinstance(obj, dict):
                self._plain_lines.append(line)
                return

            event = _first_str(obj, "event", "type").lower()
            match event:
                case "init":
                    info = obj.get("init") if isinstance(obj.get("init"), dict) else obj
                    model_hint = _first_str(info, "model", "model_name")
                    self.last_status = "session initialized"
                    suffix = f" (model={model_hint})" if model_hint else ""
                    self._emit_locked("[init]", f"Headless session started{suffix}")
                case "step_update":
                    su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else obj
                    self._handle_step_locked(su)
                case "result" | "final":
                    res = obj.get("result") if isinstance(obj.get("result"), dict) else obj
                    self._handle_result_locked(res)
                case _:
                    if isinstance(obj.get("step_update"), dict):
                        self._handle_step_locked(obj["step_update"])
                    elif isinstance(obj.get("result"), dict):
                        self._handle_result_locked(obj["result"])
                    elif delta := _first_str(obj, "text_delta", "delta"):
                        self._write_delta_locked(delta)

    def _handle_step_locked(self, su: dict[str, Any]) -> None:
        idx = su.get("step_index")
        step_type = _first_str(su, "step_type", "kind").lower()
        state = _first_str(su, "state", "status").upper()

        if tool_info := (su.get("tool_info") or su.get("tool_call") or su.get("tool")):
            name, brief = _extract_tool_brief(tool_info)
            detail = f" ({brief})" if brief else ""
            if self._emit_once_locked(
                (idx, "tool", name, brief),
                "[tool]",
                f"#{self.tool_calls + 1}: {name}{detail}",
                f"tool {name}",
            ):
                self.tool_calls += 1
            return

        if sub := su.get("subagent_info"):
            role = _first_str(sub, "role", "name") or (str(sub) if not isinstance(sub, dict) else "subagent")
            self._emit_once_locked(
                (idx, "sub", role, state),
                "[subagent]",
                f"{role} [{state or 'ACTIVE'}]",
                f"subagent {role}",
            )
            return

        if "think" in step_type or "reason" in step_type or su.get("thinking_delta"):
            self._emit_once_locked((idx, "think"), "[think]", "Model reasoning...", "model reasoning")

        delta = su.get("text_delta") or su.get("delta")
        if isinstance(delta, str) and delta:
            self._write_delta_locked(delta)
        elif isinstance(su.get("text"), str) and su["text"] and not self._text_chunks:
            self._write_delta_locked(su["text"])

    def _handle_result_locked(self, res: dict[str, Any]) -> None:
        self._end_text_locked()
        if status := _first_str(res, "status").upper():
            self.result_status = status
        err = res.get("error") or res.get("error_message") or ""
        if isinstance(err, dict):
            err = _first_str(err, "message") or json.dumps(err, ensure_ascii=False)
        if err:
            self.result_error = str(err)
        if resp := _first_str(res, "response", "text", "output", "content"):
            self._final_response = resp
        self.last_status = f"result: {self.result_status or 'DONE'}"

    def final_output(self) -> str:
        with self._lock:
            if self._final_response:
                return self._final_response
            if self._text_chunks:
                return "".join(self._text_chunks).strip()
            return "\n".join(self._plain_lines).strip()


def fetch_live_models(
    *,
    prefer_google_models: bool = PREFER_GOOGLE_MODELS,
    policy: ModelPolicy | None = None,
) -> str:
    """Query `agy models` for the account's currently available raw model IDs."""
    proc = subprocess.run(
        [_agy_bin(), "models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return "(Unable to fetch live models; use auto for all stages)"
    ids = [
        ln.split("\t", 1)[0].strip()
        for ln in proc.stdout.splitlines()
        if "\t" in ln and not ln.strip().startswith("Fetching ")
    ]
    if policy is not None:
        filtered = filter_models_by_policy(ids, policy)
        if filtered or policy.strict_google_models:
            ids = filtered
    elif prefer_google_models:
        google_ids = [m for m in ids if _is_google_model(m)]
        if google_ids:
            ids = google_ids
    return "\n".join(ids) if ids else "(Unable to fetch live models; use auto for all stages)"


def _run_streaming_once(
    cmd: list[str],
    cwd: Path,
    step_name: str,
    heartbeat_sec: float = HEARTBEAT_INTERVAL_SEC,
    extra_tool_dirs: list[Path] | None = None,
) -> tuple[int, str, str, int, float]:
    """Launch agy subprocess, stream NDJSON stdout, drain stderr, and emit periodic heartbeats."""
    renderer = StreamProgressRenderer(step_name=step_name)
    stderr_lines: list[str] = []
    stop_hb = threading.Event()

    with subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=_runtime_env(extra_tool_dirs),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    ) as proc:
        def _drain_stderr() -> None:
            if proc.stderr is not None:
                stderr_lines.extend(proc.stderr)

        def _heartbeat() -> None:
            while heartbeat_sec > 0 and not stop_hb.wait(timeout=min(heartbeat_sec, 1.0)):
                if time.monotonic() - renderer.last_activity_ts >= heartbeat_sec:
                    renderer.emit_heartbeat()
                    renderer.last_activity_ts = time.monotonic()

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_hb = threading.Thread(target=_heartbeat, daemon=True)
        t_err.start()
        t_hb.start()
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                renderer.feed_line(raw_line)
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise
        finally:
            stop_hb.set()
            t_hb.join(timeout=1.5)
            t_err.join(timeout=2.0)
            renderer.finish()

        rc = proc.returncode if proc.returncode is not None else 1

    stderr_text = "".join(stderr_lines).strip()
    if renderer.result_error and renderer.result_error not in stderr_text:
        stderr_text = f"{stderr_text}\n{renderer.result_error}".strip()
    if rc == 0 and renderer.result_status in {"ERROR", "CANCELED"}:
        rc = 1
    return rc, renderer.final_output(), stderr_text, renderer.tool_calls, renderer.elapsed()


def _label_model_effort(use_model: str | None, use_effort: str | None) -> str:
    return use_model or (f"auto (effort={use_effort})" if use_effort else "auto")


def _is_effort_error(stderr_text: str) -> bool:
    lower = stderr_text.lower()
    return "effort" in lower and any(kw in lower for kw in _EFFORT_ERR_HINTS)


def run_agy_detailed(
    cwd: Path,
    step_name: str,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    timeout: str = "30m",
    *,
    stream_json: bool = STREAM_JSON_ENABLED,
    prefer_google_models: bool = PREFER_GOOGLE_MODELS,
    extra_tool_dirs: list[Path] | None = None,
    model_candidates: Sequence[str] | None = None,
    model_policy: ModelPolicy | None = None,
) -> AgyRunResult:
    """Execute agy in headless streaming mode with conflict-free args and policy-guarded fallback."""
    req_effort = (effort or "").strip().lower() or None
    req_effort = req_effort if req_effort in VALID_EFFORTS else None
    strict_google = bool(model_policy.strict_google_models) if model_policy is not None else False
    effective_prefer_google = (
        model_policy.prefer_google_models if model_policy is not None else prefer_google_models
    )

    candidates: list[tuple[str | None, str | None]] = []

    if model_candidates is not None:
        for raw_m in model_candidates:
            m = (raw_m or "").strip()
            if not m or m.lower() == "auto":
                continue
            if model_policy is not None and not is_model_allowed(m, model_policy):
                print(
                    f"[!] [{step_name}] Model '{m}' blocked by model_policy; skipping.",
                    flush=True,
                )
                continue
            if model_policy is None and effective_prefer_google and not _is_google_model(m):
                print(
                    f"[!] [{step_name}] Non-Google model '{m}' intercepted by quota policy; skipping.",
                    flush=True,
                )
                continue
            if (m, None) not in candidates:
                candidates.append((m, None))
    else:
        req_model = (model or "").strip() or None
        if req_model and req_model.lower() != "auto":
            if model_policy is not None and not is_model_allowed(req_model, model_policy):
                print(
                    f"[!] [{step_name}] Model '{req_model}' blocked by model_policy; falling back.",
                    flush=True,
                )
                req_model = None
            elif model_policy is None and effective_prefer_google and not _is_google_model(req_model):
                print(
                    f"[!] [{step_name}] Non-Google model '{req_model}' intercepted by quota policy; falling back to auto.",
                    flush=True,
                )
                req_model = None
        first_pair = resolve_model_and_effort(req_model, req_effort)
        if first_pair[0] is not None or not strict_google:
            candidates.append(first_pair)

    if not strict_google:
        if req_effort and (None, req_effort) not in candidates:
            candidates.append((None, req_effort))
        if (None, None) not in candidates:
            candidates.append((None, None))
    elif not candidates:
        raise RuntimeError(
            f"[{step_name}] No eligible models matched model_policy (strict_google_models=True). "
            "Check `agy models` or adjust model_policy / model_routing in config.yaml."
        )

    first = candidates[0]
    header = (
        f"model={first[0]} (effort built-in)"
        if first[0]
        else f"model=auto | effort={first[1] or 'default'}"
    )
    print(f"\n>>> [{step_name}] {header} | timeout={timeout}", flush=True)

    total_start = time.monotonic()
    rc, output, stderr_text, tool_calls = 1, "", "", 0
    used_model, used_effort = first

    for idx, (cand_model, cand_effort) in enumerate(candidates):
        if idx > 0:
            prev_model, prev_effort = candidates[idx - 1]
            # Retry only when an explicit model failed, or --effort itself caused a CLI compatibility error
            if prev_model is not None:
                tail = "\n".join(stderr_text.splitlines()[-5:])
                reason = f" (Code {rc}: {tail})" if tail else f" (Code {rc})"
                print(
                    f"[!] [{step_name}] Model '{prev_model}' failed{reason}; "
                    f"retrying with agy {_label_model_effort(cand_model, cand_effort)}...",
                    flush=True,
                )
            elif prev_effort is not None and _is_effort_error(stderr_text):
                print(
                    f"[!] [{step_name}] --effort={prev_effort} is not supported; retrying with plain auto...",
                    flush=True,
                )
            else:
                break

        used_model, used_effort = cand_model, cand_effort
        cmd = build_agy_cmd(
            prompt,
            model=cand_model,
            effort=cand_effort,
            timeout=timeout,
            stream_json=stream_json,
        )
        rc, output, stderr_text, tool_calls, _ = _run_streaming_once(
            cmd,
            cwd=cwd,
            step_name=step_name,
            extra_tool_dirs=extra_tool_dirs,
        )
        if rc == 0:
            break

    elapsed_sec = time.monotonic() - total_start
    if rc != 0:
        raise RuntimeError(f"[{step_name}] Execution failed (Code {rc}):\n{stderr_text}")

    model_label = _label_model_effort(used_model, used_effort)
    print(
        f"[OK] [{step_name}] Completed ({_format_mmss(elapsed_sec)} | {model_label} | "
        f"{tool_calls} tool calls).",
        flush=True,
    )
    return AgyRunResult(
        output=output,
        model_used=model_label,
        elapsed_sec=elapsed_sec,
        fallback_used=(used_model, used_effort) != first,
        tool_calls=tool_calls,
    )


def run_agy(
    cwd: Path,
    step_name: str,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    timeout: str = "30m",
    *,
    stream_json: bool = STREAM_JSON_ENABLED,
    prefer_google_models: bool = PREFER_GOOGLE_MODELS,
    extra_tool_dirs: list[Path] | None = None,
) -> str:
    """Backward-compatible wrapper returning only the final text output."""
    return run_agy_detailed(
        cwd,
        step_name,
        prompt,
        model=model,
        effort=effort,
        timeout=timeout,
        stream_json=stream_json,
        prefer_google_models=prefer_google_models,
        extra_tool_dirs=extra_tool_dirs,
    ).output
