"""Reproducible local hardware benchmark for omny-fast-shell-mcp."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

from .digest import DEFAULT_MAX_INLINE_BYTES, search_log_fts5, smart_digest, utf8_len
from .engine import FastShell
from .win_job import CREATE_SUSPENDED, QUIET_FLAGS, WIN_CREATIONFLAGS, WindowsJob, bounded_post_kill_wait, kill_process_tree, pid_alive


def _median_ms(samples: list[float]) -> float:
    return round(statistics.median(samples), 2) if samples else 0.0


def _mean_ms(samples: list[float]) -> float:
    return round(statistics.mean(samples), 2) if samples else 0.0


def _create_fixture_workspace(root: Path) -> Path:
    """Create a realistic 24-file Python/JSON/Markdown fixture workspace and a 650-line test log."""
    src = root / "src"
    tests = root / "tests"
    docs = root / "docs"
    for d in (src, tests, docs):
        d.mkdir(parents=True, exist_ok=True)

    for idx in range(12):
        body = "\n".join(
            [
                f'"""Module worker_{idx}."""',
                "from __future__ import annotations",
                "",
                f"class Worker{idx}:",
                f"    def __init__(self, port: int = {8100 + idx}) -> None:",
                "        self.port = port",
                "",
                "    def health(self) -> dict[str, int]:",
                '        return {"port": self.port, "status": 200}',
                "",
                f"def run_worker_{idx}(limit: int) -> int:",
                "    if limit < 0:",
                '        raise AssertionError("negative limit rejected")',
                "    return limit * 2",
                "",
            ]
        )
        (src / f"worker_{idx}.py").write_text(body, encoding="utf-8")

    for idx in range(6):
        (tests / f"test_worker_{idx}.py").write_text(
            f"def test_ok_{idx}():\n    assert {idx} + 1 == {idx + 1}\n", encoding="utf-8"
        )
        (docs / f"guide_{idx}.md").write_text(
            f"# Guide {idx}\n\n## Overview\n\nOperational note for worker {idx}.\n", encoding="utf-8"
        )

    config = {
        "name": "bench-fixture",
        "version": "1.0.0",
        "services": [{"name": f"svc-{i}", "port": 8100 + i, "enabled": True} for i in range(8)],
    }
    (root / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    # 650-line build & test log with a buried failure at line 420
    log_lines = [f"[build] compiling unit_{i:03d}.o -> target/obj/unit_{i:03d}.o (0.12s)" for i in range(1, 418)]
    log_lines.extend(
        [
            "tests/test_worker_3.py::test_timeout_boundary FAILED",
            "Traceback (most recent call last):",
            '  File "src/worker_3.py", line 14, in run_worker_3',
            '    raise AssertionError("negative limit rejected")',
            "AssertionError: negative limit rejected",
        ]
    )
    log_lines.extend(
        f"[test] suite_check_{i:03d} PASSED in 0.01s" for i in range(423, 651)
    )
    log_path = root / "build.log"
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return log_path


def _measure_cold_shell_single(cwd: Path, runs: int) -> dict[str, Any]:
    """Measure cold single-command spawn (PowerShell 5.1 on Windows, /bin/sh on POSIX)."""
    if os.name == "nt":
        ps_bin = shutil.which("powershell.exe") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        argv = [ps_bin, "-NoProfile", "-NonInteractive", "-Command", "Write-Output ok"]
        label = "Cold PowerShell 5.1 (single command)"
    else:
        sh_bin = shutil.which("sh") or "/bin/sh"
        argv = [sh_bin, "-c", "printf ok"]
        label = "Cold /bin/sh (single command)"

    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        done = subprocess.run(
            argv,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=QUIET_FLAGS,
            timeout=30,
            check=False,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        if done.returncode != 0:
            raise RuntimeError(f"cold baseline failed (rc={done.returncode}): {done.stderr.decode('utf-8', 'replace')}")
        samples.append(elapsed)
    return {
        "label": label,
        "p50_ms": _median_ms(samples),
        "mean_ms": _mean_ms(samples),
        "samples_ms": [round(s, 2) for s in samples],
    }


def _measure_cold_shell_4step_repo(cwd: Path, runs: int) -> dict[str, Any]:
    """Measure 4 sequential cold shell repo checks (find, grep, json query, file hash/stat)."""
    if os.name == "nt":
        ps_bin = shutil.which("powershell.exe") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        cmds = [
            [ps_bin, "-NoProfile", "-NonInteractive", "-Command", "(Get-ChildItem -Recurse -Filter '*.py').Name"],
            [ps_bin, "-NoProfile", "-NonInteractive", "-Command", "Select-String -Path 'src\\*.py' -SimpleMatch 'AssertionError' | Select-Object -First 5"],
            [ps_bin, "-NoProfile", "-NonInteractive", "-Command", "(Get-Content -Raw 'config.json' | ConvertFrom-Json).services.port"],
            [ps_bin, "-NoProfile", "-NonInteractive", "-Command", "(Get-FileHash 'src\\worker_0.py' -Algorithm SHA256).Hash"],
        ]
        label = "4x Cold PowerShell 5.1 (sequential repo checks)"
    else:
        sh_bin = shutil.which("sh") or "/bin/sh"
        cmds = [
            [sh_bin, "-c", "find . -name '*.py'"],
            [sh_bin, "-c", "grep -rn 'AssertionError' src/"],
            [sh_bin, "-c", "python3 -c \"import json; print([s['port'] for s in json.load(open('config.json'))['services']])\""],
            [sh_bin, "-c", "wc -l src/worker_0.py"],
        ]
        label = "4x Cold /bin/sh (sequential repo checks)"

    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        for argv in cmds:
            done = subprocess.run(
                argv,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                creationflags=QUIET_FLAGS,
                timeout=30,
                check=False,
            )
            if done.returncode != 0:
                raise RuntimeError(f"cold 4-step command failed (rc={done.returncode})")
        samples.append((time.perf_counter() - t0) * 1000.0)
    return {
        "label": label,
        "p50_ms": _median_ms(samples),
        "mean_ms": _mean_ms(samples),
        "samples_ms": [round(s, 2) for s in samples],
    }


def _verify_job_object_cleanup() -> dict[str, Any]:
    """Spawn a parent process that spawns a detached grandchild sleeper, kill the Job Object, and confirm 0 survivors."""
    script = (
        "import subprocess, sys, time; "
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0); "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags); "
        "print(child.pid, flush=True); "
        "time.sleep(30)"
    )
    job = WindowsJob.create() if os.name == "nt" else None
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "bufsize": 0,
    }
    if os.name == "nt":
        if job is None:
            return {"supported": False, "passed": False, "survivors": -1, "detail": "WindowsJob unavailable"}
        popen_kwargs["creationflags"] = WIN_CREATIONFLAGS | (CREATE_SUSPENDED if job.can_suspend else 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[bytes] | None = None
    grandchild_pid = 0
    try:
        proc = subprocess.Popen([sys.executable, "-c", script], **popen_kwargs)
        if os.name == "nt":
            assert job is not None
            if not job.assign_proc(proc) or (job.can_suspend and not job.resume(proc)):
                kill_process_tree(proc.pid, proc, job=job)
                return {"supported": True, "passed": False, "survivors": -1, "detail": "atomic Job Object assign/resume failed"}

        assert proc.stdout is not None
        line = proc.stdout.readline().decode("ascii", "replace").strip()
        grandchild_pid = int(line)
        both_alive_before = pid_alive(proc.pid) and pid_alive(grandchild_pid)

        t0 = time.perf_counter()
        kill_process_tree(proc.pid, proc, job=job)
        bounded_post_kill_wait(proc, timeout_s=3.0)
        if job is not None:
            job.close()
            job = None
        kill_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # wait briefly for kernel handle teardown
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and (pid_alive(proc.pid) or pid_alive(grandchild_pid)):
            time.sleep(0.02)
        survivors = int(pid_alive(proc.pid)) + int(pid_alive(grandchild_pid))
        return {
            "supported": True,
            "mechanism": "Win32 Job Object (CREATE_SUSPENDED + KILL_ON_JOB_CLOSE)" if os.name == "nt" else "POSIX process group (SIGKILL)",
            "both_alive_before": both_alive_before,
            "survivors": survivors,
            "kill_ms": kill_ms,
            "passed": bool(both_alive_before and survivors == 0),
        }
    finally:
        if proc is not None and proc.poll() is None:
            kill_process_tree(proc.pid, proc, job=job)
            bounded_post_kill_wait(proc, timeout_s=1.0)
        if proc is not None:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        if job is not None:
            job.close()
        if grandchild_pid > 0 and pid_alive(grandchild_pid):
            kill_process_tree(grandchild_pid)


def run_benchmark(*, runs: int = 5) -> dict[str, Any]:
    """Run the full local hardware benchmark suite and return structured measurements."""
    iters = max(2, min(20, int(runs)))
    with tempfile.TemporaryDirectory(prefix="omny-fast-shell-bench-") as tmp:
        root = Path(tmp).resolve()
        log_path = _create_fixture_workspace(root)

        cold_single = _measure_cold_shell_single(root, iters)
        cold_4step = _measure_cold_shell_4step_repo(root, iters)

        with FastShell(workdir=root, allowed_root=root, pool_size=4) as sh:
            # 1. warm persistent hidden session (1-time worker start + steady-state runs)
            t_warm_init = time.perf_counter()
            init_res = sh.run("printf ok", digest=False)
            warm_first_ms = round((time.perf_counter() - t_warm_init) * 1000.0, 2)
            if not init_res["ok"] or init_res["backend"] != "persistent-bash":
                raise RuntimeError(f"warm persistent-bash check failed: {init_res}")

            warm_samples: list[float] = []
            for _ in range(iters):
                t0 = time.perf_counter()
                r = sh.run("printf ok", digest=False)
                elapsed = (time.perf_counter() - t0) * 1000.0
                if not r["ok"]:
                    raise RuntimeError(f"warm command failed: {r}")
                warm_samples.append(elapsed)

            # 2. in-process zero-spawn built-ins
            builtin_ops = {
                "stat": "stat src/worker_0.py",
                "find": "find --ext py",
                "grep": "grep -F AssertionError src",
                "jq": "jq .services[].port config.json",
                "outline": "outline src/worker_0.py",
            }
            builtin_breakdown: dict[str, float] = {}
            all_builtin_samples: list[float] = []
            for name, cmd in builtin_ops.items():
                op_samples: list[float] = []
                for _ in range(iters):
                    t0 = time.perf_counter()
                    r = sh.run(cmd, digest=False)
                    elapsed = (time.perf_counter() - t0) * 1000.0
                    if not r["ok"] or r["backend"] != "builtin":
                        raise RuntimeError(f"builtin {name} failed: {r}")
                    op_samples.append(elapsed)
                    all_builtin_samples.append(elapsed)
                builtin_breakdown[name] = _median_ms(op_samples)

            # 3. 4-command parallel DAG batch (built-ins with dependency edge)
            dag_builtin_spec = [
                {"id": "find_py", "cmd": "find --ext py"},
                {"id": "grep_err", "cmd": "grep -F AssertionError src"},
                {"id": "parse_cfg", "cmd": "jq .services[].port config.json"},
                {"id": "stat_w0", "cmd": "stat src/worker_0.py", "depends_on": ["find_py"]},
            ]
            dag_builtin_samples: list[float] = []
            for _ in range(iters):
                t0 = time.perf_counter()
                b = sh.run_batch(dag_builtin_spec, parallel=True, digest=True)
                elapsed = (time.perf_counter() - t0) * 1000.0
                if not b["ok"] or b["passed"] != 4:
                    raise RuntimeError(f"dag builtin batch failed: {b}")
                dag_builtin_samples.append(elapsed)

            # 4. 4-command parallel DAG batch across warm hidden bash worker pool
            # pre-warm pool workers with one quick parallel wave so steady-state reflects active agent session
            sh.run_batch(["printf w0", "printf w1", "printf w2", "printf w3"], parallel=True, digest=False)
            dag_bash_spec = [
                {"id": "b1", "cmd": "printf node-1"},
                {"id": "b2", "cmd": "printf node-2"},
                {"id": "b3", "cmd": "printf node-3"},
                {"id": "b4", "cmd": "printf node-4", "depends_on": ["b1", "b2"]},
            ]
            dag_bash_samples: list[float] = []
            for _ in range(iters):
                t0 = time.perf_counter()
                b = sh.run_batch(dag_bash_spec, parallel=True, digest=False)
                elapsed = (time.perf_counter() - t0) * 1000.0
                if not b["ok"] or b["passed"] != 4:
                    raise RuntimeError(f"dag bash batch failed: {b}")
                dag_bash_samples.append(elapsed)

            # 5. diagnostic-first smart_digest + FTS5 search-log
            raw_log = log_path.read_text(encoding="utf-8")
            raw_log_bytes = utf8_len(raw_log)
            dig = smart_digest(raw_log, max_bytes=DEFAULT_MAX_INLINE_BYTES, spill_dir=root / "spills", label="bench")
            dig_bytes = utf8_len(dig["text"])
            diag_preserved = "AssertionError: negative limit rejected" in dig["text"]
            fts = search_log_fts5(raw_log, "AssertionError negative limit", max_bytes=4000, source_label="build.log")

        job_check = _verify_job_object_cleanup()

    warm_p50 = _median_ms(warm_samples)
    builtin_p50 = _median_ms(all_builtin_samples)
    dag_builtin_p50 = _median_ms(dag_builtin_samples)
    dag_bash_p50 = _median_ms(dag_bash_samples)

    cold_single_p50 = max(0.01, cold_single["p50_ms"])
    cold_4step_p50 = max(0.01, cold_4step["p50_ms"])

    return {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "runs": iters,
        "cold_single": cold_single,
        "cold_4step": cold_4step,
        "warm_session": {
            "first_start_ms": warm_first_ms,
            "p50_ms": warm_p50,
            "mean_ms": _mean_ms(warm_samples),
            "speedup_vs_cold_single": round(cold_single_p50 / max(0.01, warm_p50), 1),
        },
        "builtins": {
            "p50_ms": builtin_p50,
            "mean_ms": _mean_ms(all_builtin_samples),
            "breakdown_p50_ms": builtin_breakdown,
            "speedup_vs_cold_single": round(cold_single_p50 / max(0.01, builtin_p50), 1),
        },
        "dag_batch_builtins": {
            "commands": 4,
            "p50_ms": dag_builtin_p50,
            "mean_ms": _mean_ms(dag_builtin_samples),
            "speedup_vs_cold_4step": round(cold_4step_p50 / max(0.01, dag_builtin_p50), 1),
        },
        "dag_batch_warm_bash": {
            "commands": 4,
            "p50_ms": dag_bash_p50,
            "mean_ms": _mean_ms(dag_bash_samples),
            "speedup_vs_cold_4step": round(cold_4step_p50 / max(0.01, dag_bash_p50), 1),
        },
        "smart_digest": {
            "raw_bytes": raw_log_bytes,
            "inline_bytes": dig_bytes,
            "cap_bytes": DEFAULT_MAX_INLINE_BYTES,
            "reduction_pct": round(100.0 * (raw_log_bytes - dig_bytes) / max(1, raw_log_bytes), 1),
            "diagnostic_preserved": diag_preserved,
            "within_cap": dig_bytes <= DEFAULT_MAX_INLINE_BYTES,
            "fts5_returned_bytes": fts["returned_bytes"],
            "fts5_reduction_pct": fts["byte_reduction_pct"],
            "fts5_matches": fts["match_count"],
        },
        "job_object_containment": job_check,
    }


def format_benchmark_report(data: dict[str, Any]) -> str:
    """Format benchmark results as plain ASCII text."""
    lines = [
        f"omny-fast-shell-mcp benchmark ({data['platform']}, Python {data['python']}, runs={data['runs']})",
        "-" * 88,
        f"{'Workload':<48} {'p50 (ms)':>10} {'Speedup':>12} {'Notes'}",
        "-" * 88,
        f"{data['cold_single']['label']:<48} {data['cold_single']['p50_ms']:>10.2f} {'1.0x':>12} baseline",
        f"{'Warm hidden session (persistent-bash)':<48} {data['warm_session']['p50_ms']:>10.2f} {str(data['warm_session']['speedup_vs_cold_single']) + 'x':>12} cold start {data['warm_session']['first_start_ms']:.1f} ms",
        f"{'In-process built-ins (stat/find/grep/jq/outline)':<48} {data['builtins']['p50_ms']:>10.2f} {str(data['builtins']['speedup_vs_cold_single']) + 'x':>12} zero child spawn",
        f"{data['cold_4step']['label']:<48} {data['cold_4step']['p50_ms']:>10.2f} {'1.0x':>12} 4-step baseline",
        f"{'4-cmd DAG batch (warm bash pool, depends_on)':<48} {data['dag_batch_warm_bash']['p50_ms']:>10.2f} {str(data['dag_batch_warm_bash']['speedup_vs_cold_4step']) + 'x':>12} 1 round-trip",
        f"{'4-cmd DAG batch (in-process built-ins, depends_on)':<48} {data['dag_batch_builtins']['p50_ms']:>10.2f} {str(data['dag_batch_builtins']['speedup_vs_cold_4step']) + 'x':>12} 1 round-trip",
        "-" * 88,
        (
            "smart_digest: "
            f"{data['smart_digest']['raw_bytes']} B -> {data['smart_digest']['inline_bytes']} B "
            f"(-{data['smart_digest']['reduction_pct']}%, cap {data['smart_digest']['cap_bytes']} B, "
            f"buried AssertionError preserved={data['smart_digest']['diagnostic_preserved']})"
        ),
        (
            "SQLite FTS5 search-log: "
            f"{data['smart_digest']['raw_bytes']} B -> {data['smart_digest']['fts5_returned_bytes']} B "
            f"(-{data['smart_digest']['fts5_reduction_pct']}%, {data['smart_digest']['fts5_matches']} ranked excerpts)"
        ),
        (
            "Process-tree containment: "
            f"{data['job_object_containment'].get('mechanism', 'n/a')} | "
            f"passed={data['job_object_containment']['passed']} | "
            f"survivors={data['job_object_containment']['survivors']} | "
            f"kill={data['job_object_containment'].get('kill_ms', 0.0)} ms"
        ),
    ]
    return "\n".join(lines)
