"""Diagnostic-first UTF-8 byte-budgeted log digestion and ephemeral SQLite FTS5 log search."""
from __future__ import annotations

from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any

DEFAULT_MAX_INLINE_BYTES = 8200
SPILL_RETENTION_SECONDS = 86400

DIAG_LINE_RE = re.compile(
    r"(?i)\b(?:fail(?:ed|ure|s|ing)?|errors?|exception|traceback|assert\w*|panic(?:ked)?|fatal|denied|refused|blocked|"
    r"time(?:d)? ?out|killed|abort(?:ed)?|segmentation|core dumped|not found|no such|cannot|can't|unable|invalid|"
    r"unexpected|mismatch|missing|conflict|warn(?:ing)?s?|deprecat\w+|skipp\w+|exit code|exited with|non-zero|rejected)\b"
    r"|^\s*Ran \d+ tests?|^\s*\d+ (?:passed|failed)|^\s*OK\b|^\s*PASSED\b|^test result:"
)
_LOG_SENSITIVE_RE = re.compile(
    r"(?ix)"
    r"(?:(?<!\w)(?:[a-z][\w.-]*?)?(?:pass(?:word|wd)?|secret|token|api[_-]?key|authorization)(?:_[a-z0-9_]+)?[\"']?\s*[:=]\s*\S|"
    r"(?:--|-)(?:pass(?:word|wd)?|secret|token|api[-_]?key)\s+\S|"
    r"(?<!\w)bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"(?<!\w)sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{12,}|"
    r"(?<!\w)(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})|"
    r"(?<!\w)(?:AKIA|ASIA)[0-9A-Z]{16}\b|"
    r"(?<!\w)xox[abpors]-[A-Za-z0-9-]{8,}|"
    r"(?<!\w)eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}|"
    r"[a-z][a-z0-9+.-]*://[^\s/@:\"'<>]+:[^\s/@\"'<>]+@|"
    r"-----BEGIN\s+[A-Z0-9 ]*(?:PRIVATE\s+KEY|RSA|EC|DSA|OPENSSH|PGP|CERTIFICATE)[A-Z0-9 ]*-----)"
)
_PEM_BEGIN_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]+-----")
_PEM_END_RE = re.compile(r"-----END\s+[A-Z0-9 ]+-----")


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def clip_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", "replace")
    if len(raw) <= max_bytes:
        return text
    if max_bytes <= 0:
        return ""
    return raw[:max_bytes].decode("utf-8", "ignore")


def _prune_old_spills(spill_dir: Path) -> None:
    try:
        cutoff = time.time() - SPILL_RETENTION_SECONDS
        for item in spill_dir.glob("*.log"):
            try:
                if item.is_file() and not item.is_symlink() and item.stat().st_mtime < cutoff:
                    item.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def search_log_fts5(
    text: str,
    query: str,
    *,
    window_lines: int = 12,
    limit: int = 6,
    max_bytes: int = 4000,
    source_label: str = "",
) -> dict[str, Any]:
    """Index large command/test logs in ephemeral stdlib SQLite FTS5 and return top ranked excerpts within max_bytes."""
    raw = str(text or "")
    raw_bytes = utf8_len(raw)
    lines = raw.splitlines()
    # split on underscores too so query tokens match sqlite fts5 porter unicode61 tokenization
    tokens = list(dict.fromkeys(t.casefold() for t in re.findall(r"[A-Za-z0-9]+", str(query or ""))))
    if not tokens:
        return {
            "ok": False,
            "error": "query must contain at least one alphanumeric term",
            "source": source_label,
            "query": str(query or ""),
            "total_lines": len(lines),
            "raw_bytes": raw_bytes,
            "returned_bytes": 0,
            "byte_reduction_pct": 0.0,
            "match_count": 0,
            "matches": [],
            "text": "",
        }

    budget = max(512, int(max_bytes))
    cap = max(1, min(20, int(limit)))
    win = max(4, min(40, int(window_lines)))
    stride = max(2, win - 2)

    # sanitize every line before indexing so pem bodies and bare secrets never enter fts5 or excerpts
    safe_lines: list[str] = []
    in_pem = False
    for line_val in lines:
        has_begin = bool(_PEM_BEGIN_RE.search(line_val))
        has_end = bool(_PEM_END_RE.search(line_val))
        if has_begin or in_pem:
            safe_lines.append("[protected block]")
            if has_begin and not has_end:
                in_pem = True
            elif has_end:
                in_pem = False
        elif _LOG_SENSITIVE_RE.search(line_val):
            safe_lines.append("[credential-bearing line masked]")
        else:
            safe_lines.append(line_val)

    chunks: list[tuple[int, int, str]] = []
    if safe_lines:
        for start_idx in range(0, len(safe_lines), stride):
            end_idx = min(len(safe_lines), start_idx + win)
            chunk_rows = [
                f"L{ln_no}: {clip_utf8_bytes(safe_lines[ln_no - 1], 240)}"
                for ln_no in range(start_idx + 1, end_idx + 1)
            ]
            chunks.append((start_idx + 1, end_idx, "\n".join(chunk_rows)))
            if end_idx >= len(safe_lines):
                break

    def _run_fts(conn: sqlite3.Connection, expr: str) -> list[tuple[int, float]]:
        return conn.execute(
            "SELECT rowid, bm25(chunks) AS rank FROM chunks WHERE chunks MATCH ? ORDER BY rank, rowid LIMIT ?",
            (expr, cap),
        ).fetchall()

    hits: list[tuple[int, float]] = []
    if chunks:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE chunks USING fts5(content, tokenize='porter unicode61')")
            conn.executemany(
                "INSERT INTO chunks(rowid, content) VALUES(?, ?)",
                [(idx + 1, c[2]) for idx, c in enumerate(chunks)],
            )
            and_expr = " AND ".join(f'"{t}"*' for t in tokens[:12])
            hits = _run_fts(conn, and_expr)
            if not hits and len(tokens) > 1:
                or_expr = " OR ".join(f'"{t}"*' for t in tokens[:12])
                hits = _run_fts(conn, or_expr)
        except sqlite3.OperationalError:
            return {
                "ok": False,
                "error": "SQLite FTS5 unavailable in this Python",
                "source": source_label,
                "query": str(query or ""),
                "total_lines": len(lines),
                "raw_bytes": raw_bytes,
                "returned_bytes": 0,
                "byte_reduction_pct": 0.0,
                "match_count": 0,
                "matches": [],
                "text": "",
            }
        finally:
            if conn is not None:
                conn.close()

    header = f"[search-log: {source_label or 'log'} | {len(lines)} lines, {raw_bytes}B | query={query!r} | matches={len(hits)}]"
    out_parts = [header]
    used = utf8_len(header) + 1
    matches: list[dict[str, Any]] = []
    for rowid, rank in hits:
        s_ln, e_ln, body = chunks[rowid - 1]
        block = f"--- L{s_ln}-L{e_ln} ---\n{body}"
        block_b = utf8_len(block) + 1
        if used + block_b > budget:
            avail = budget - used - 24
            if avail <= 64 and matches:
                break
            block = clip_utf8_bytes(block, max(64, avail))
            block_b = utf8_len(block) + 1
        out_parts.append(block)
        used += block_b
        matches.append({
            "start_line": s_ln,
            "end_line": e_ln,
            "score": round(float(rank), 4),
            "excerpt": block,
        })
        if used >= budget:
            break

    rendered = clip_utf8_bytes("\n".join(out_parts), budget)
    ret_bytes = utf8_len(rendered)
    red_pct = round(100.0 * (raw_bytes - ret_bytes) / raw_bytes, 1) if raw_bytes > 0 and raw_bytes >= ret_bytes else 0.0
    return {
        "ok": True,
        "source": source_label,
        "query": str(query or ""),
        "total_lines": len(lines),
        "raw_bytes": raw_bytes,
        "returned_bytes": ret_bytes,
        "byte_reduction_pct": red_pct,
        "match_count": len(matches),
        "matches": matches,
        "text": rendered,
    }


def smart_digest(
    text: str,
    *,
    max_bytes: int = DEFAULT_MAX_INLINE_BYTES,
    spill_dir: Path | None = None,
    label: str = "output",
) -> dict[str, Any]:
    """Keep output strictly <= max_bytes UTF-8 inline while preserving diagnostics first, then head and tail."""
    raw = str(text or "")
    budget = max(512, int(max_bytes))
    lines = raw.splitlines()
    orig_bytes = utf8_len(raw)
    if orig_bytes <= budget:
        return {
            "text": raw,
            "truncated": False,
            "original_chars": len(raw),
            "original_bytes": orig_bytes,
            "original_lines": len(lines),
            "saved_path": None,
        }

    saved_path: str | None = None
    if spill_dir is not None:
        try:
            spill_dir.mkdir(parents=True, exist_ok=True)
            _prune_old_spills(spill_dir)
            safe_lbl = re.sub(r"[^A-Za-z0-9._-]+", "_", label)[:32] or "out"
            dst = spill_dir / f"{safe_lbl}-{secrets.token_hex(4)}.log"
            dst.write_text(raw, encoding="utf-8", errors="replace")
            saved_path = str(dst)
        except OSError:
            saved_path = None

    header_lines = [f"[smart_digest: {len(lines)} lines, {orig_bytes} bytes -> condensed inline]"]
    if saved_path:
        header_lines.append(f"[full_log: {saved_path}]")
        if spill_dir is not None:
            header_lines.append(f'[search_log: omny-fast-shell search-log "{saved_path}" "<query>" --cwd "{spill_dir}"]')

    # reserve byte budget for diagnostic lines first so failing assertions are never trimmed away
    hits = [idx for idx, ln in enumerate(lines) if DIAG_LINE_RE.search(ln)]
    shown = hits if len(hits) <= 24 else hits[:12] + hits[-12:]
    width = 220 if len(shown) <= 12 else 120
    diag_lines: list[tuple[int, str]] = [(idx + 1, clip_utf8_bytes(lines[idx], width)) for idx in shown]
    unshown = hits[12:-12] if len(hits) > 24 else []

    diag_block: list[str] = []
    diag_budget = int(budget * 0.45)
    if diag_lines:
        diag_block.append("--- DIAGNOSTICS ---")
        if unshown:
            numbers = ", ".join(f"L{i + 1}" for i in unshown[:60]) + (" ..." if len(unshown) > 60 else "")
            diag_block.append(f"({len(unshown)} more flagged lines not shown: {numbers})")
        used_diag = sum(utf8_len(x) + 1 for x in diag_block)
        for ln_no, content in diag_lines:
            row = f"L{ln_no}: {content}"
            row_b = utf8_len(row) + 1
            if used_diag + row_b > diag_budget:
                break
            diag_block.append(row)
            used_diag += row_b

    fixed_overhead = (
        sum(utf8_len(x) + 1 for x in header_lines)
        + sum(utf8_len(x) + 1 for x in diag_block)
        + 120
    )
    rem_budget = max(128, budget - fixed_overhead)
    head_budget = rem_budget // 2
    tail_budget = rem_budget - head_budget

    head_block: list[str] = []
    used_h = 0
    for i in range(min(25, len(lines))):
        row = f"L{i + 1}: {clip_utf8_bytes(lines[i], 200)}"
        row_b = utf8_len(row) + 1
        if used_h + row_b > head_budget:
            break
        head_block.append(row)
        used_h += row_b

    tail_block_rev: list[str] = []
    used_t = 0
    min_tail_idx = len(head_block)
    for i in range(len(lines) - 1, max(min_tail_idx - 1, len(lines) - 31), -1):
        row = f"L{i + 1}: {clip_utf8_bytes(lines[i], 200)}"
        row_b = utf8_len(row) + 1
        if used_t + row_b > tail_budget:
            break
        tail_block_rev.append(row)
        used_t += row_b
    tail_block = list(reversed(tail_block_rev))

    parts = list(header_lines)
    if head_block:
        parts.append("--- HEAD ---")
        parts.extend(head_block)
    if diag_block:
        parts.extend(diag_block)
    omitted = max(0, len(lines) - len(head_block) - len(tail_block))
    if omitted > 0:
        parts.append(f"... ({omitted} lines omitted) ...")
    if tail_block:
        parts.append("--- TAIL ---")
        parts.extend(tail_block)

    assembled = "\n".join(parts)
    if utf8_len(assembled) > budget:
        suffix = "\n... [budget reached]"
        assembled = clip_utf8_bytes(assembled, budget - utf8_len(suffix)).rstrip() + suffix
    return {
        "text": assembled,
        "truncated": True,
        "original_chars": len(raw),
        "original_bytes": orig_bytes,
        "original_lines": len(lines),
        "saved_path": saved_path,
    }
