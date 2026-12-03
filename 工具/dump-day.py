#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人上下文库 v2.9 原始本人原话导出器与归档断点续传状态机（只读读取 Orca 会话库 + 05:00 切日 + 便签移存 + Git 自动存档）。"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402
import note as note_mod  # noqa: E402

ORCA_BIN = common.find_orca_bin()
DEFAULT_ORCA_SESSION_DB = common.default_orca_session_db()
SYSTEM_BOT_NAMES = common.SYSTEM_BOT_NAMES
ABSORBED_RETENTION_DAYS = 7
MAX_GIT_BLOB_BYTES = 10 * 1024 * 1024

_GIT_COMMIT_WHITELIST: Tuple[str, ...] = (
    "记录",
    "解读",
    "纪要",
    "规则",
    "工具",
    "现场.md",
    "说明.md",
    ".gitignore",
    "_state/archive_state.json",
    "_skill_drafts",
    "_soul_backups",
    "_governance",
)

_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("OpenAI/API Key", re.compile(r"\bsk-(?:live-|proj-|ant-|svcacct-)?[A-Za-z0-9_\-]{16,}\b")),
    ("GitHub Token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b")),
    ("AWS Access Key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack/Bearer Token", re.compile(r"\b(?:xox[baprs]-[0-9A-Za-z\-]{10,}|Bearer\s+[A-Za-z0-9\-._~+/]{24,}=*)\b")),
    ("Private Key Block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "CN ID Card",
        re.compile(
            r"(?<![0-9A-Za-z])[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])"
        ),
    ),
    (
        "Bank Card",
        re.compile(r"(?<!\d)(?:62\d{14,17}|(?:4\d{12}(?:\d{3})?)|(?:5[1-5]\d{14}))(?!\d)"),
    ),
    (
        "Password/Secret Assignment",
        re.compile(
            r"(?i)(?<![A-Za-z0-9_])(?:password|passwd|pwd|secret|api_?key|access_?token|auth_?token|private_?key|密码|口令)"
            r"\s*[:=：]\s*[\"']?([A-Za-z0-9!@#$%^&*_+\-=][A-Za-z0-9!@#$%^&*_+\-=/]{5,})"
        ),
    ),
)
_DATE_STR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CARD_SETUP_TEXT_RE = re.compile(
    r"(?i)^(?:getting set up|set up google|connect google|composio\b.*(?:setup|auth|connect)|oauth\s+setup|skip setup)\b"
)
_SYSTEM_CARD_KINDS = {"setup", "system", "oauth", "onboarding", "composio"}


def _state_dir(root: str) -> str:
    return os.path.join(root, "_state")


def state_file_path(root: str) -> str:
    return os.path.join(_state_dir(root), "archive_state.json")


def current_batch_path(root: str) -> str:
    return os.path.join(_state_dir(root), "current_batch.json")


def build_receipt_path(root: str) -> str:
    return os.path.join(_state_dir(root), "build_ok.json")


def last_run_path(root: str) -> str:
    return os.path.join(_state_dir(root), "archive_last_run.json")


def records_done_path(root: str) -> str:
    return os.path.join(_state_dir(root), "records_done.json")


def _validate_root_dir(root: str) -> str:
    """校验库根目录与关键归档工作目录绝非软链接（P1-4 / P2-13）。"""
    abs_root = os.path.abspath(root)
    if os.path.islink(abs_root) or not os.path.isdir(abs_root):
        raise OSError(f"安全告警：库根目录不存在、不可读或为软链接（拒绝执行）：`{abs_root}`")
    for rel in ("原始", "暂存", "_state", "记录", "解读", os.path.join("暂存", "_已吸收"), "_boot.md"):
        p = os.path.join(abs_root, rel)
        if os.path.islink(p):
            raise OSError(f"安全告警：`{rel}` 为软链接，拒绝执行：`{p}`")
    return abs_root


def record_archive_run(root: str, stage: str, status: str, detail: str = "", extra: Optional[Dict[str, Any]] = None) -> None:
    common.record_archive_run(root, stage, status, detail, extra=extra)


def _lock_timeout(root: str, default: float = 30.0) -> float:
    try:
        cfg = common.load_config(root)
        val, _ = common.parse_positive_float(cfg, "lock_timeout_sec", default)
        return val
    except Exception:
        return default


@contextlib.contextmanager
def _pipeline_lock(root: str) -> Iterator[None]:
    lock_path = os.path.join(root, ".archive_pipeline.lock")
    with common.acquire_lock_nofollow(lock_path, mode=common.LOCK_EX, timeout_sec=_lock_timeout(root, 30.0)):
        yield


@contextlib.contextmanager
def _build_lock(root: str) -> Iterator[None]:
    lock_path = os.path.join(root, ".build.lock")
    with common.acquire_lock_nofollow(lock_path, mode=common.LOCK_EX, timeout_sec=_lock_timeout(root, 30.0)):
        yield


@contextlib.contextmanager
def _note_lock(root: str) -> Iterator[None]:
    lock_path = os.path.join(root, ".note.lock")
    with common.acquire_lock_nofollow(lock_path, mode=common.LOCK_EX, timeout_sec=_lock_timeout(root, 30.0)):
        yield


def _mark_scratch_absorbed(raw: str) -> str:
    m = re.match(r"^(\ufeff?---(?:\r\n|\r|\n))(.*?)((?:\r\n|\r|\n)---(?:\r\n|\r|\n|\Z))", raw, flags=re.DOTALL)
    if not m:
        return raw.replace("\nabsorbed: false\n", "\nabsorbed: true\n", 1)
    prefix, fm_block, suffix = m.group(1), m.group(2), m.group(3)
    eol = "\r\n" if "\r\n" in prefix else ("\r" if prefix.endswith("\r") else "\n")
    lines = fm_block.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    replaced = False
    new_lines: List[str] = []
    for ln in lines:
        if not replaced:
            m_abs = re.match(
                r"^([ \t]*absorbed:[ \t]*)(?:['\"]?false['\"]?)([ \t]*(?:#.*)?)$",
                ln,
                flags=re.IGNORECASE,
            )
            if m_abs:
                ln = f"{m_abs.group(1)}true{m_abs.group(2)}"
                replaced = True
        new_lines.append(ln)
    if not replaced and not any(re.match(r"^[ \t]*absorbed:[ \t]*", x, flags=re.IGNORECASE) for x in new_lines):
        new_lines.append("absorbed: true")
    return prefix + eol.join(new_lines) + suffix + raw[m.end():]


@contextlib.contextmanager
def _pin_snapshot_reader_if_any(snap_dir: str) -> Iterator[None]:
    if os.path.islink(snap_dir):
        raise OSError(f"安全告警：快照目录为软链接，拒绝读取：`{snap_dir}`")
    if not os.path.isdir(snap_dir):
        yield
        return
    lock_file = os.path.join(snap_dir, ".reader.lock")
    with common.acquire_lock_nofollow(lock_file, mode=common.LOCK_SH, timeout_sec=10.0):
        yield


def load_archive_state(root: str) -> Dict[str, Any]:
    fp = state_file_path(root)
    default_st: Dict[str, Any] = {
        "last_archived_logical_date": "",
        "last_build_at": "",
        "last_indexed_total": 0,
        "pending_logical_dates": [],
        "updated_at": "",
    }
    if not os.path.isfile(fp):
        return default_st
    try:
        loaded = json.loads(common.safe_read_regular_utf8(fp))
        if isinstance(loaded, dict):
            default_st.update(loaded)
    except Exception:
        pass
    return default_st


def save_archive_state(root: str, state: Dict[str, Any]) -> None:
    os.makedirs(_state_dir(root), exist_ok=True)
    state["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    common.atomic_write_text(state_file_path(root), json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def latest_completed_logical_date(now: Optional[dt.datetime] = None, cut_hour: int = 5) -> str:
    """返回当前时刻已经完整结束的最近一个逻辑日（例如 12-01 06:30 切日点已过，已完成日为 11-30）。"""
    now = now or dt.datetime.now()
    cur_open = dt.datetime.strptime(common.logical_date_str(now, cut_hour=cut_hour), "%Y-%m-%d").date()
    completed = cur_open - dt.timedelta(days=1)
    return completed.strftime("%Y-%m-%d")


def is_archive_due(root: str, now: Optional[dt.datetime] = None) -> Tuple[bool, str]:
    """检查截至当前是否还有待归档的已完成逻辑日或未吸收历史便签（无 logical_date 的手工便签不触发死循环）。"""
    root = _validate_root_dir(root)
    cfg = common.load_config(root)
    cut_hour, _ = common.parse_int_in_range(cfg, "logical_day_cut_hour", 5, 0, 23)
    target_end = latest_completed_logical_date(now, cut_hour=cut_hour)
    st = load_archive_state(root)
    last_done = str(st.get("last_archived_logical_date") or "").strip()
    pending = st.get("pending_logical_dates") or []

    if pending:
        return True, f"存在待追平积压逻辑日：{pending}"
    if not last_done or last_done < target_end:
        return True, f"最新已完成逻辑日 {target_end} 尚未归档（上次完成：{last_done or '从未'}）"

    undated_count = 0
    for it in common.load_scratch_items(root):
        ld = str(it.get("logical_date") or "").strip()
        if ld and _DATE_STR_RE.match(ld):
            if ld <= target_end:
                return True, f"暂存区仍有未吸收历史便签（{it['path']}，逻辑日 {ld}）"
        else:
            undated_count += 1

    if undated_count > 0:
        return False, f"截至逻辑日 {target_end} 已全部归档完毕（另有 {undated_count} 条无 logical_date 手工便签保留未吸收）"
    return False, f"截至逻辑日 {target_end} 已全部归档完毕"


def _sqlite_ro_connect(db_path: str) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=3.0)


def _discover_dialogue_bot_sessions(orca_bin: Optional[str] = None) -> Dict[str, Dict[str, str]]:
    """通过 Orca CLI 映射全部在册 Bot（含 `管家`/`归档` 窗口中的真人原话，自动化提示词与 AI 回复在行级 100% 过滤）的 session_id -> {bot, title}。
    任一 CLI 调用失败/超时立即抛出 RuntimeError，绝不静默返回空映射导致整天原话被跳过（P0-1）！"""
    eff_bin = orca_bin if orca_bin is not None else ORCA_BIN
    session_map: Dict[str, Dict[str, str]] = {}
    if not os.path.isfile(eff_bin):
        raise RuntimeError(f"Orca CLI 不存在，拒绝静默零导出：`{eff_bin}`")
    try:
        p_list = subprocess.run([eff_bin, "bot", "list", "--json"], capture_output=True, text=True, timeout=8.0)
    except Exception as exc:
        raise RuntimeError(f"调用 `orca bot list` 超时或失败：{exc}") from exc
    if p_list.returncode != 0:
        raise RuntimeError(f"`orca bot list` 返回非零退出码 {p_list.returncode}：{p_list.stderr.strip()}")
    try:
        bots = ((json.loads(p_list.stdout).get("result") or {}).get("bots")) or []
    except Exception as exc:
        raise RuntimeError(f"解析 `orca bot list` 输出失败：{exc}") from exc

    failed_bots: List[str] = []
    for b in bots:
        bname = str(b.get("name") or "").strip()
        if not bname:
            continue
        try:
            p_chats = subprocess.run(
                [eff_bin, "bot", "chats", "--bot", bname, "--all", "--json"],
                capture_output=True,
                text=True,
                timeout=8.0,
            )
            if p_chats.returncode != 0:
                failed_bots.append(f"{bname}(rc={p_chats.returncode})")
                continue
            chats = ((json.loads(p_chats.stdout).get("result") or {}).get("chats")) or []
            for ch in chats:
                cid = str(ch.get("id") or "").strip()
                if cid:
                    session_map[cid] = {
                        "bot": bname,
                        "chat_title": str(ch.get("title") or ""),
                    }
        except Exception as exc:
            failed_bots.append(f"{bname}({exc})")

    if failed_bots:
        raise RuntimeError(f"部分对话 Bot 会话查询失败，拒绝不完整导出：{', '.join(failed_bots)}")
    return session_map


def _extract_user_text_from_journal_row_detailed(
    payload_json: str,
    detail_json: Optional[str],
    include_card_answers: bool = True,
) -> Tuple[Optional[str], Optional[int], str]:
    """从 journal_items 提取纯本人直接输入的文本与毫秒时间戳；返回 `(text, ts_ms, reason)`。"""
    try:
        payload = json.loads(payload_json) if payload_json else {}
    except Exception:
        return None, None, "filtered"
    if not isinstance(payload, dict):
        return None, None, "filtered"

    body = payload.get("body")
    if not isinstance(body, dict) or body.get("role") != "user":
        return None, None, "not_user"

    msg_kind = body.get("kind")
    if msg_kind is not None and msg_kind != "message":
        return None, None, "filtered"

    # 严格拦截 Orca 内部注入与 Bot 间派活/记忆/自动化消息（P0-2）
    if body.get("from") or body.get("asker") or body.get("memorySource") or body.get("automationRun"):
        return None, None, "filtered"
    typed_by = body.get("typedBy")
    if typed_by is not None:
        if not isinstance(typed_by, dict):
            return None, None, "filtered"
        tby = str(typed_by.get("by") or "").strip().lower()
        if not (tby == "host" or (tby == "device" and typed_by.get("own") is True)):
            return None, None, "filtered"

    origin = str(body.get("origin") or payload.get("origin") or "").strip()
    # R2：移除 `connector` 默认放行；仅允许直连输入（或已通过上面 typedBy 校验且在白名单中的来源）
    allowed_origins = {"", "user", "human", "composer", "chat", "took-over"}
    if include_card_answers:
        allowed_origins.add("card-answer")
    if origin not in allowed_origins:
        return None, None, "filtered"

    detail_obj: Optional[Dict[str, Any]] = None
    msg_obj: Optional[Dict[str, Any]] = None
    if detail_json:
        try:
            parsed_detail = json.loads(detail_json)
            if isinstance(parsed_detail, dict):
                detail_obj = parsed_detail
                m_cand = parsed_detail.get("message")
                if isinstance(m_cand, dict):
                    msg_obj = m_cand
        except Exception:
            pass

    if msg_obj is not None and msg_obj.get("orcaNotice"):
        return None, None, "filtered"

    if origin == "card-answer":
        if body.get("setup") or body.get("system") or body.get("automated"):
            return None, None, "filtered"
        if str(body.get("triggeredBy") or "").strip().lower() in ("system", "automation", "agent"):
            return None, None, "filtered"
        card_kind = str(body.get("cardKind") or body.get("cardType") or "").strip().lower()
        if card_kind in _SYSTEM_CARD_KINDS:
            return None, None, "filtered"
        for container in (detail_obj, msg_obj):
            if isinstance(container, dict):
                if container.get("systemCard") or container.get("setupCard") or container.get("isSystem") or container.get("automated"):
                    return None, None, "filtered"
                ck = str(container.get("cardKind") or container.get("cardType") or "").strip().lower()
                if ck in _SYSTEM_CARD_KINDS:
                    return None, None, "filtered"

    raw_blocks = body.get("blocks")
    has_real_text = False
    ordered_parts: List[Tuple[str, str, bool]] = []  # (kind, rendered, is_captioned)
    if isinstance(raw_blocks, list):
        for blk in raw_blocks:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text":
                t = str(blk.get("text") or "").strip()
                if t:
                    has_real_text = True
                    ordered_parts.append(("text", t, True))
            elif btype == "image-ref":
                alt = str(blk.get("alt") or "").strip()
                if alt:
                    ordered_parts.append(("image", f"[图片参考: {alt}]", True))
                else:
                    fallback = str(blk.get("path") or blk.get("url") or blk.get("id") or "图片").strip()
                    if fallback:
                        ordered_parts.append(("image", f"[图片参考: {fallback}]", False))
    if not has_real_text and isinstance(body.get("text"), str) and body["text"].strip():
        has_real_text = True
        ordered_parts.append(("text", body["text"].strip(), True))
    if not has_real_text and origin == "took-over" and isinstance(body.get("tookOver"), dict):
        goal_txt = str(body["tookOver"].get("goal") or "").strip()
        if goal_txt:
            has_real_text = True
            ordered_parts.append(("text", goal_txt, True))

    texts = [
        rendered
        for kind, rendered, is_captioned in ordered_parts
        if kind == "text" or has_real_text or is_captioned
    ]
    joined = "\n".join(texts).strip()
    if not joined:
        return None, None, "filtered"

    # 文本兜底过滤首次建 Bot 引导语、Orca 事件围栏、系统 setup 问答卡与跨 Bot 交接单注入特征
    if joined == "Getting set up" or joined.startswith("Orca: you were just created"):
        return None, None, "filtered"
    if origin == "card-answer" and _CARD_SETUP_TEXT_RE.match(joined):
        return None, None, "filtered"
    if joined.startswith("[Orca event:") or "Everything between the markers below came from someone else." in joined:
        return None, None, "filtered"
    if joined.startswith("# 交接单") and "**派活主管**" in joined and "**承接专家**" in joined:
        return None, None, "filtered"

    ts_ms = payload.get("observedAt")
    if isinstance(ts_ms, bool) or not isinstance(ts_ms, (int, float)) or not math.isfinite(ts_ms) or ts_ms <= 0:
        return None, None, "invalid_observed_at"
    if 1e9 <= ts_ms < 1e11:
        ts_ms = int(ts_ms * 1000)
    else:
        ts_ms = int(ts_ms)
    return joined, ts_ms, "ok"


def _extract_user_text_from_journal_row(
    payload_json: str,
    detail_json: Optional[str],
    include_card_answers: bool = True,
) -> Tuple[Optional[str], Optional[int]]:
    """兼容旧签名的纯本人原话提取器。"""
    text, ts_ms, _ = _extract_user_text_from_journal_row_detailed(
        payload_json, detail_json, include_card_answers=include_card_answers
    )
    return text, ts_ms


def _normalize_observed_at(payload: Dict[str, Any]) -> Optional[int]:
    ts_ms = payload.get("observedAt")
    if isinstance(ts_ms, bool) or not isinstance(ts_ms, (int, float)) or not math.isfinite(ts_ms) or ts_ms <= 0:
        return None
    if 1e9 <= ts_ms < 1e11:
        return int(ts_ms * 1000)
    return int(ts_ms)


def _extract_assistant_text_from_journal_row(
    payload_json: str,
    detail_json: Optional[str],
) -> Tuple[Optional[str], Optional[int], str]:
    """第 6 条（例外 ②）：提取 AI 给主人看的可见回复正文（只取 text 块，不含思考过程 / 工具调用）；返回 `(text, ts_ms, reason)`。
    - 只接受 `body.role == "assistant"` 且 `kind` 为空或 `message` 的行（`reasoning` 等其他角色在 SQL 层已排除）；
    - 与 user 行同样拦截带 `from` / `asker` / `memorySource` / `automationRun` 标记与 `orcaNotice` 的注入行；
    - 丢弃空文本与纯 `NO_REPLY` 静默应答。"""
    try:
        payload = json.loads(payload_json) if payload_json else {}
    except Exception:
        return None, None, "filtered"
    if not isinstance(payload, dict):
        return None, None, "filtered"
    body = payload.get("body")
    if not isinstance(body, dict) or body.get("role") != "assistant":
        return None, None, "not_assistant"
    msg_kind = body.get("kind")
    if msg_kind is not None and msg_kind != "message":
        return None, None, "filtered"
    if body.get("from") or body.get("asker") or body.get("memorySource") or body.get("automationRun"):
        return None, None, "filtered"
    if detail_json:
        try:
            parsed_detail = json.loads(detail_json)
            if isinstance(parsed_detail, dict):
                m_cand = parsed_detail.get("message")
                if isinstance(m_cand, dict) and m_cand.get("orcaNotice"):
                    return None, None, "filtered"
        except Exception:
            pass

    parts: List[str] = []
    raw_blocks = body.get("blocks")
    if isinstance(raw_blocks, list):
        for blk in raw_blocks:
            if isinstance(blk, dict) and blk.get("type") == "text":
                t = str(blk.get("text") or "").strip()
                if t:
                    parts.append(t)
    if not parts and isinstance(body.get("text"), str) and body["text"].strip():
        parts.append(body["text"].strip())
    joined = "\n".join(parts).strip()
    if not joined or joined.upper() == "NO_REPLY":
        return None, None, "filtered"

    ts_ms = _normalize_observed_at(payload)
    if ts_ms is None:
        return None, None, "invalid_observed_at"
    return joined, ts_ms, "ok"


def export_user_messages_with_stats(
    session_db_path: str,
    cut_hour: int = 5,
    after_logical_date: str = "",
    through_logical_date: str = "",
    session_bot_map: Optional[Dict[str, Dict[str, str]]] = None,
    include_non_bot_sessions: bool = False,
    include_card_answers: bool = True,
    include_assistant: bool = False,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """按逻辑日分组导出真实用户原话及诊断统计：`(by_day, export_stats)`。
    `include_assistant=True`（第 6 条 / 例外 ②，`run_dump` 默认开启）时，同时导出除 `归档` 外各 Bot 给他看的 AI 回复，
    每行 `speaker="assistant"`、`via="ai"`；`window_candidate_user_rows` / `exported_rows` 等原有统计仍只数他本人的发言。"""
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    if not os.path.isfile(session_db_path):
        raise FileNotFoundError(f"Orca 会话库不存在，拒绝静默零导出：`{session_db_path}`")

    smap = session_bot_map if session_bot_map is not None else _discover_dialogue_bot_sessions()
    if not smap and not include_non_bot_sessions:
        raise RuntimeError("未发现任何对话 Bot 会话映射，拒绝静默零导出")

    tz_warning = ""
    try:
        offset = dt.datetime.now().astimezone().utcoffset()
        if offset != dt.timedelta(hours=8):
            tz_warning = f"当前系统时区偏移为 {offset}（非东八区 +08:00），逻辑日切分可能受本地时区影响"
    except Exception:
        pass

    stats: Dict[str, Any] = {
        "window_candidate_user_rows": 0,
        "exported_rows": 0,
        "dropped_invalid_observed_at": 0,
        "dropped_filtered": 0,
        "tz_warning": tz_warning,
        "exported_assistant_rows": 0,
        "dropped_assistant_rows": 0,
    }

    conn = _sqlite_ro_connect(session_db_path)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        ji_cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(journal_items)").fetchall()
        }

        where_clauses = [
            ("ji.message_role IN ('user', 'assistant')" if include_assistant else "ji.message_role = 'user'"),
            "ji.hidden = 0",
            "ji.subagent_row = 0",
            "ji.root = 1",
        ]
        joins: List[str] = []
        params: List[Any] = []

        if "command_entry" in ji_cols:
            where_clauses.append("ji.command_entry = 0")
        if "context_clear" in ji_cols:
            where_clauses.append("ji.context_clear = 0")
        if "epoch" in ji_cols and "journal_chat_state" in tables:
            joins.append("LEFT JOIN journal_chat_state jcs ON jcs.session_id = ji.session_id")
            where_clauses.append("(jcs.epoch IS NULL OR ji.epoch = jcs.epoch)")
        if "epoch" in ji_cols and "journal_item_tombstones" in tables:
            where_clauses.append(
                "NOT EXISTS (SELECT 1 FROM journal_item_tombstones jt "
                "WHERE jt.session_id = ji.session_id AND jt.epoch = ji.epoch AND jt.item_id = ji.item_id)"
            )
        if after_logical_date and _DATE_STR_RE.match(after_logical_date):
            try:
                after_d = dt.datetime.strptime(after_logical_date, "%Y-%m-%d")
                # 保守下界：after_logical_date 的次日 cut_hour 再提前 2 小时，避免时区/边界误裁
                # 同时保留非数值/<=0 的异常 observedAt 给 Python 统计，并将 10 位秒级时间戳缩放 *1000 后再比较
                lower_dt = after_d + dt.timedelta(days=1, hours=cut_hour - 2)
                lower_ms = int(lower_dt.timestamp() * 1000)
                where_clauses.append(
                    "("
                    "NOT json_valid(ji.payload_json) "
                    "OR json_type(ji.payload_json, '$.observedAt') IS NULL "
                    "OR json_type(ji.payload_json, '$.observedAt') NOT IN ('integer', 'real') "
                    "OR CAST(json_extract(ji.payload_json, '$.observedAt') AS REAL) <= 0 "
                    "OR ("
                    "CASE "
                    "WHEN CAST(json_extract(ji.payload_json, '$.observedAt') AS REAL) >= 1000000000.0 "
                    "AND CAST(json_extract(ji.payload_json, '$.observedAt') AS REAL) < 100000000000.0 "
                    "THEN CAST(json_extract(ji.payload_json, '$.observedAt') AS REAL) * 1000.0 "
                    "ELSE CAST(json_extract(ji.payload_json, '$.observedAt') AS REAL) "
                    "END >= ?"
                    ")"
                    ")"
                )
                params.append(lower_ms)
            except Exception:
                pass

        sql = (
            "SELECT ji.session_id, ji.item_id, ji.sequence, ji.payload_json, ji.detail_json, ji.message_role "
            "FROM journal_items ji "
            + (" ".join(joins) + " " if joins else "")
            + "WHERE " + " AND ".join(where_clauses) + " "
            "ORDER BY ji.session_id, ji.sequence ASC, ji.ordinal ASC"
        )
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    archiver_names = {n.lower() for n in common.ARCHIVER_BOT_NAMES}
    for session_id, item_id, seq, payload_json, detail_json, msg_role in rows:
        sid = str(session_id or "").strip()
        if smap:
            if sid not in smap and not include_non_bot_sessions:
                continue
            bot_name = (smap.get(sid) or {}).get("bot") or "工作区会话"
        else:
            if not include_non_bot_sessions:
                continue
            bot_name = "工作区会话"

        if str(msg_role or "") == "assistant":
            # 归档 Bot 的回复是机器流水账（问题 3：除归档外全部保存，含管家）
            if bot_name.strip().lower() in archiver_names:
                continue
            a_text, a_ts, _a_reason = _extract_assistant_text_from_journal_row(payload_json, detail_json)
            if not a_text or a_ts is None:
                stats["dropped_assistant_rows"] += 1
                continue
            a_dt = dt.datetime.fromtimestamp(a_ts / 1000.0)
            a_ldate = common.logical_date_str(a_dt, cut_hour=cut_hour)
            if after_logical_date and a_ldate <= after_logical_date:
                continue
            if through_logical_date and a_ldate > through_logical_date:
                continue
            by_day.setdefault(a_ldate, []).append(
                {
                    "logical_date": a_ldate,
                    "ts": a_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "ts_ms": a_ts,
                    "bot": bot_name,
                    "session_id": sid,
                    "message_id": str(item_id),
                    "speaker": "assistant",
                    "via": "ai",
                    "text": a_text,
                }
            )
            stats["exported_assistant_rows"] += 1
            continue

        stats["window_candidate_user_rows"] += 1
        text, ts_ms, reason = _extract_user_text_from_journal_row_detailed(
            payload_json, detail_json, include_card_answers=include_card_answers
        )
        if not text or ts_ms is None:
            if reason == "invalid_observed_at":
                stats["dropped_invalid_observed_at"] += 1
            else:
                stats["dropped_filtered"] += 1
            continue

        msg_dt = dt.datetime.fromtimestamp(ts_ms / 1000.0)
        ldate = common.logical_date_str(msg_dt, cut_hour=cut_hour)
        if after_logical_date and ldate <= after_logical_date:
            continue
        if through_logical_date and ldate > through_logical_date:
            continue

        entry = {
            "logical_date": ldate,
            "ts": msg_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "ts_ms": ts_ms,
            "bot": bot_name,
            "session_id": sid,
            "message_id": str(item_id),
            "speaker": "user",
            "via": "direct",
            "text": text,
        }
        by_day.setdefault(ldate, []).append(entry)
        stats["exported_rows"] += 1

    for ldate in by_day:
        by_day[ldate].sort(key=lambda r: (r["ts_ms"], r["message_id"]))
    return by_day, stats


def export_user_messages_from_db(
    session_db_path: str,
    cut_hour: int = 5,
    after_logical_date: str = "",
    through_logical_date: str = "",
    session_bot_map: Optional[Dict[str, Dict[str, str]]] = None,
    include_non_bot_sessions: bool = False,
    include_card_answers: bool = True,
) -> Dict[str, List[Dict[str, Any]]]:
    """按逻辑日分组导出真实用户原话：{logical_date: [entry, ...]}。"""
    by_day, _ = export_user_messages_with_stats(
        session_db_path=session_db_path,
        cut_hour=cut_hour,
        after_logical_date=after_logical_date,
        through_logical_date=through_logical_date,
        session_bot_map=session_bot_map,
        include_non_bot_sessions=include_non_bot_sessions,
        include_card_answers=include_card_answers,
    )
    return by_day


def _merge_write_raw_jsonl(raw_dir: str, ldate: str, entries: List[Dict[str, Any]]) -> Tuple[str, int]:
    os.makedirs(raw_dir, exist_ok=True)
    out_path = os.path.join(raw_dir, f"{ldate}.jsonl")
    merged_by_id: Dict[str, Dict[str, Any]] = {}
    preserved_unparseable: List[str] = []

    if os.path.isfile(out_path):
        for ln in common.safe_read_regular_utf8(out_path).split("\n"):
            s = ln.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
                if isinstance(row, dict) and row.get("message_id"):
                    merged_by_id[str(row["message_id"])] = row
                else:
                    preserved_unparseable.append(s)
            except Exception:
                # 严禁静默丢弃已有原始行（P2-4）
                preserved_unparseable.append(s)

    for e in entries:
        merged_by_id[str(e["message_id"])] = e

    ordered = sorted(merged_by_id.values(), key=lambda r: (r.get("ts_ms", 0), str(r.get("message_id", ""))))
    lines = [
        json.dumps(r, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        for r in ordered
    ] + preserved_unparseable
    common.atomic_write_text(out_path, ("\n".join(lines) + "\n") if lines else "")
    return out_path, len(ordered)


def _scan_staged_files_for_git_safety(root: str) -> List[str]:
    """在 git commit 前对全部已暂存文件（无路径豁免）做大文件与全文件流式敏感凭证扫描（含 NUL 后内容与跨块边界）。"""
    violations: List[str] = []
    proc = subprocess.run(
        ["git", "-C", root, "diff", "--cached", "--no-renames", "--name-only", "--diff-filter=ACMR", "-z"],
        check=True,
        capture_output=True,
        timeout=10,
    )
    rel_paths = [p.decode("utf-8", errors="replace") for p in proc.stdout.split(b"\x00") if p]
    chunk_bytes = 256 * 1024
    overlap_bytes = 4096
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    for rel in rel_paths:
        fp = os.path.join(root, rel)
        if os.path.islink(fp) or not os.path.isfile(fp):
            continue
        try:
            fd = os.open(fp, os.O_RDONLY | no_follow)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                continue
            sz = st.st_size
            if sz > MAX_GIT_BLOB_BYTES:
                violations.append(f"单文件体积超限（{sz / (1024 * 1024):.1f}MB > 10MB）：`{rel}`")
                continue
            tail = b""
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                while True:
                    chunk = fh.read(chunk_bytes)
                    if not chunk:
                        break
                    buf = (tail + chunk).replace(b"\x00", b" ")
                    txt = buf.decode("utf-8", errors="ignore")
                    matched = False
                    for label, pat in _SECRET_PATTERNS:
                        if pat.search(txt):
                            violations.append(f"疑似敏感凭证（{label}）：`{rel}`")
                            matched = True
                            break
                    if matched:
                        break
                    tail = chunk[-overlap_bytes:]
        except OSError:
            continue
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return violations


def _max_library_source_mtime(root: str, batch_end: str = "", include_all_scratch: bool = True) -> float:
    """获取库内源文件的最大 mtime，用于无 current_batch.json 或后置篡改时的构建新鲜度核验。"""
    max_mt = 0.0
    for folder in ("原始", "记录", "解读", "纪要"):
        base = os.path.join(root, folder)
        if os.path.islink(base) or not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base, followlinks=False):
            dns[:] = [d for d in dns if not d.startswith(".")]
            for fn in fns:
                if fn.startswith("."):
                    continue
                fp = os.path.join(dp, fn)
                if os.path.islink(fp):
                    continue
                try:
                    st = os.lstat(fp)
                    if stat.S_ISREG(st.st_mode) and st.st_mtime > max_mt:
                        max_mt = float(st.st_mtime)
                except OSError:
                    pass

    scratch_dir = os.path.join(root, "暂存")
    if os.path.isdir(scratch_dir) and not os.path.islink(scratch_dir):
        for fn in os.listdir(scratch_dir):
            if not fn.endswith(".md") or fn.startswith(".") or fn.startswith("_"):
                continue
            fp = os.path.join(scratch_dir, fn)
            if os.path.islink(fp) or not os.path.isfile(fp):
                continue
            try:
                st = os.lstat(fp)
                if not stat.S_ISREG(st.st_mode):
                    continue
                if not include_all_scratch and batch_end:
                    try:
                        raw = common.safe_read_regular_utf8(fp)
                        fm, _ = common.parse_markdown_doc(raw)
                        ld = str((fm or {}).get("logical_date") or "").strip()
                        if not (ld and _DATE_STR_RE.match(ld) and ld <= batch_end):
                            continue
                    except Exception:
                        pass
                if st.st_mtime > max_mt:
                    max_mt = float(st.st_mtime)
            except OSError:
                pass
    return max_mt


def _load_records_done(root: str) -> Dict[str, Any]:
    fp = records_done_path(root)
    if os.path.islink(fp) or not os.path.isfile(fp):
        return {"version": 1, "days": {}}
    try:
        loaded = json.loads(common.safe_read_regular_utf8(fp))
        if isinstance(loaded, dict) and isinstance(loaded.get("days"), dict):
            return loaded
    except Exception:
        pass
    return {"version": 1, "days": {}}


def _mark_records_done_finalized(root: str, through_date: str) -> None:
    fp = records_done_path(root)
    if os.path.islink(fp) or not os.path.isfile(fp):
        return
    try:
        data = _load_records_done(root)
        days = dict(data.get("days") or {})
        changed = False
        for dkey, entry in list(days.items()):
            if isinstance(entry, dict) and dkey <= through_date and not entry.get("finalized"):
                entry["finalized"] = True
                changed = True
        if len(days) > 30:
            for old_k in sorted(days.keys())[:-30]:
                days.pop(old_k, None)
                changed = True
        if changed:
            payload = {
                "version": 1,
                "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "days": {k: days[k] for k in sorted(days.keys())},
            }
            common.atomic_write_text(fp, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        pass


def _unstage_git_changes(root: str) -> None:
    """安全撤回全部 Git 暂存区变更（兼容尚未有 commit 的 unborn HEAD）。"""
    try:
        head_chk = subprocess.run(
            ["git", "-C", root, "rev-parse", "--verify", "HEAD"],
            check=False,
            capture_output=True,
            timeout=10,
        )
        if head_chk.returncode == 0:
            subprocess.run(["git", "-C", root, "reset", "-q"], check=False, capture_output=True, timeout=10)
        else:
            subprocess.run(
                ["git", "-C", root, "rm", "-rf", "--cached", "-q", "--ignore-unmatch", "."],
                check=False,
                capture_output=True,
                timeout=10,
            )
    except Exception:
        pass


def _restore_archive_state(
    root: str,
    had_state_file: bool,
    prev_state_bytes: Optional[bytes],
    old_st: Dict[str, Any],
) -> None:
    state_fp = state_file_path(root)
    try:
        if had_state_file and prev_state_bytes is not None:
            common.atomic_write_text(state_fp, prev_state_bytes.decode("utf-8"))
        elif not had_state_file:
            if os.path.lexists(state_fp) and not os.path.islink(state_fp):
                os.unlink(state_fp)
        else:
            save_archive_state(root, old_st)
    except Exception:
        try:
            save_archive_state(root, old_st)
        except Exception:
            pass


def run_dump(
    root: str,
    session_db_path: str = DEFAULT_ORCA_SESSION_DB,
    max_days: int = 3,
    dry_run: bool = False,
    include_non_bot_sessions: bool = False,
    include_card_answers: bool = True,
    now: Optional[dt.datetime] = None,
    include_assistant: bool = True,
) -> Dict[str, Any]:
    root = _validate_root_dir(root)
    with _pipeline_lock(root):
        try:
            cfg = common.load_config(root)
            cut_hour, _ = common.parse_int_in_range(cfg, "logical_day_cut_hour", 5, 0, 23)
            target_end = latest_completed_logical_date(now, cut_hour=cut_hour)

            st = load_archive_state(root)
            last_done = str(st.get("last_archived_logical_date") or "").strip()

            by_day, export_stats = export_user_messages_with_stats(
                session_db_path=session_db_path,
                cut_hour=cut_hour,
                after_logical_date=last_done,
                through_logical_date=target_end,
                include_non_bot_sessions=include_non_bot_sessions,
                include_card_answers=include_card_answers,
                include_assistant=include_assistant,
            )

            scratch_days: Set[str] = set()
            for it in common.load_scratch_items(root):
                ld = str(it.get("logical_date") or "").strip()
                if ld and _DATE_STR_RE.match(ld) and (not last_done or ld > last_done) and ld <= target_end:
                    scratch_days.add(ld)

            # 「活跃逻辑日」只按他本人的发言与便签判定：只有 AI 回复（如管家早报）的日子不占积压配额
            user_days = {d for d, rows_d in by_day.items() if any(r.get("speaker") == "user" for r in rows_d)}
            all_active_days = sorted(user_days | scratch_days)
            if not all_active_days:
                batch_days: List[str] = [target_end] if (not last_done or last_done < target_end) else []
                remaining_days: List[str] = []
                batch_end = target_end
            else:
                eff_max = max(1, int(max_days))
                batch_days = all_active_days[:eff_max]
                remaining_days = all_active_days[eff_max:]
                batch_end = batch_days[-1] if remaining_days else max(batch_days[-1], target_end)
                batch_end = min(batch_end, target_end)

            exported_files: List[Dict[str, Any]] = []
            raw_dir = os.path.join(root, "原始")
            for d in batch_days:
                day_entries = by_day.get(d, [])
                if not day_entries:
                    continue
                n_user = sum(1 for r in day_entries if r.get("speaker") == "user")
                n_ai = len(day_entries) - n_user
                if dry_run:
                    exported_files.append(
                        {"logical_date": d, "path": os.path.join(raw_dir, f"{d}.jsonl"), "messages": len(day_entries),
                         "user_messages": n_user, "assistant_messages": n_ai}
                    )
                else:
                    fp, cnt = _merge_write_raw_jsonl(raw_dir, d, day_entries)
                    exported_files.append(
                        {"logical_date": d, "path": fp, "messages": cnt, "user_messages": n_user, "assistant_messages": n_ai}
                    )

            # 书签会推进到 batch_end：期间只有 AI 回复、他本人没说话的日子（如周日管家三问当天）也要落盘，
            # 否则他次日回复「2 不算」时，归档翻不到管家当时问的是什么。这些日子不进 batch_logical_dates，只作语境存档。
            context_only_files: List[Dict[str, Any]] = []
            for d in sorted(by_day.keys()):
                if d in batch_days or (batch_end and d > batch_end):
                    continue
                day_entries = by_day.get(d, [])
                if not day_entries:
                    continue
                if dry_run:
                    context_only_files.append({"logical_date": d, "path": os.path.join(raw_dir, f"{d}.jsonl"), "messages": len(day_entries)})
                else:
                    fp, cnt = _merge_write_raw_jsonl(raw_dir, d, day_entries)
                    context_only_files.append({"logical_date": d, "path": fp, "messages": cnt})

            # 计算单调递增批次号 batch_seq / batch_id（P0-2）
            prev_seq = int(st.get("last_batch_seq") or 0)
            for p_cand in (current_batch_path(root), build_receipt_path(root)):
                if os.path.isfile(p_cand) and not os.path.islink(p_cand):
                    try:
                        pd = json.loads(common.safe_read_regular_utf8(p_cand))
                        if isinstance(pd, dict) and isinstance(pd.get("batch_seq"), int):
                            prev_seq = max(prev_seq, pd["batch_seq"])
                    except Exception:
                        pass
            batch_seq = prev_seq + 1
            batch_id = f"batch_{batch_seq:06d}_{time.time_ns()}"

            # P1-6：检查是否属于半完成中断重跑（records_done.json 中已有对应原始指纹且 record_paths 尚存、finalized=False）
            already_recorded_days: List[str] = []
            rd_data = _load_records_done(root)
            rd_days = rd_data.get("days") if isinstance(rd_data.get("days"), dict) else {}
            for d in batch_days:
                rd_entry = rd_days.get(d)
                if not isinstance(rd_entry, dict) or rd_entry.get("finalized") is True:
                    continue
                rec_paths = [
                    p for p in (rd_entry.get("record_paths") or [])
                    if isinstance(p, str) and os.path.isfile(os.path.join(root, p))
                ]
                raw_fp = os.path.join(raw_dir, f"{d}.jsonl")
                cur_sha, _ = common.compute_raw_day_fingerprint(raw_fp)
                if rec_paths and cur_sha and rd_entry.get("raw_sha256") == cur_sha:
                    already_recorded_days.append(d)

            batch_info = {
                "batch_id": batch_id,
                "batch_seq": batch_seq,
                "created_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "created_ts": time.time(),
                "previous_archived_logical_date": last_done,
                "target_completed_logical_date": target_end,
                "batch_logical_dates": batch_days,
                "batch_end_logical_date": batch_end,
                "remaining_active_logical_dates": remaining_days,
                "exported_files": exported_files,
                "context_only_files": context_only_files,
                "export_stats": export_stats,
                "already_recorded_days": already_recorded_days,
                "half_done_resume": bool(already_recorded_days),
            }
            if not dry_run:
                os.makedirs(_state_dir(root), exist_ok=True)
                common.atomic_write_text(current_batch_path(root), json.dumps(batch_info, ensure_ascii=False, indent=2) + "\n")
                record_archive_run(
                    root,
                    "dump",
                    "ok",
                    f"batch={batch_days}, exported={len(exported_files)}, cand={export_stats['window_candidate_user_rows']}, out={export_stats['exported_rows']}",
                    extra={"export_stats": export_stats},
                )
            return batch_info
        except Exception as exc:
            if not dry_run:
                record_archive_run(root, "dump", "failed", str(exc))
            raise


def finalize_archive(
    root: str,
    through_date: Optional[str] = None,
    run_git: bool = True,
    now: Optional[dt.datetime] = None,
    confirm_no_record: bool = False,
) -> Dict[str, Any]:
    """在 build-index.py 成功后调用：事务预检 -> 提交书签与正式档案 Git -> 再移存便签并刷新桌面（P0-1 / P0-2 / R2）。"""
    root = _validate_root_dir(root)
    with _pipeline_lock(root):
        with _build_lock(root):
            try:
                base_dir, _ = common.resolve_active_snapshot_dir(root)
                with _pin_snapshot_reader_if_any(base_dir):
                    fts_path = os.path.join(base_dir, "_fts.db")
                    idx_path = os.path.join(base_dir, "_index.jsonl")
                    if not os.path.isfile(fts_path) or not os.path.isfile(idx_path):
                        fts_path = os.path.realpath(os.path.join(root, "_fts.db"))
                        idx_path = os.path.realpath(os.path.join(root, "_index.jsonl"))
                    if not os.path.isfile(fts_path) or not os.path.isfile(idx_path):
                        raise RuntimeError("拒绝收尾：尚未检测到有效构建产物（`_fts.db` / `_index.jsonl`），严禁提前移动暂存便签！")

                    indexed_total = 0
                    cur_formal_count = 0
                    formal_pairs: List[str] = []
                    for ln in common.safe_read_regular_utf8(idx_path).split("\n"):
                        s = ln.strip()
                        if not s:
                            continue
                        indexed_total += 1
                        try:
                            row = json.loads(s)
                            if isinstance(row, dict) and row.get("type") in common.EVOLVABLE_DOC_TYPES:
                                cur_formal_count += 1
                                formal_pairs.append(f"{row.get('path', '')}:{row.get('content_hash', '')}")
                        except Exception:
                            pass
                    formal_pairs.sort()
                    cur_formal_digest = hashlib.sha256("\n".join(formal_pairs).encode("utf-8")).hexdigest()

                cfg = common.load_config(root)
                cut_hour, _ = common.parse_int_in_range(cfg, "logical_day_cut_hour", 5, 0, 23)
                default_end = latest_completed_logical_date(now, cut_hour=cut_hour)
                default_end_date = dt.datetime.strptime(default_end, "%Y-%m-%d").date()

                old_st = load_archive_state(root)
                batch_fp = current_batch_path(root)
                bdata: Optional[Dict[str, Any]] = None
                remaining_days: List[str] = []
                if os.path.islink(batch_fp):
                    raise OSError(f"安全告警：`_state/current_batch.json` 为软链接：`{batch_fp}`")
                if os.path.isfile(batch_fp):
                    try:
                        loaded_b = json.loads(common.safe_read_regular_utf8(batch_fp))
                        if not isinstance(loaded_b, dict):
                            raise ValueError("current_batch.json 顶层不是 JSON 对象")
                        bdata = loaded_b
                    except Exception as exc:
                        raise RuntimeError(f"拒绝收尾：`_state/current_batch.json` 损坏：{exc}") from exc

                b_end_str = ""
                b_end_date: Optional[dt.date] = None
                if bdata is not None:
                    b_end_str = str(bdata.get("batch_end_logical_date") or "").strip()
                    if not _DATE_STR_RE.match(b_end_str):
                        raise RuntimeError(f"拒绝收尾：`_state/current_batch.json` 中 `batch_end_logical_date` 非法：`{b_end_str}`")
                    try:
                        b_end_date = dt.datetime.strptime(b_end_str, "%Y-%m-%d").date()
                    except ValueError as exc:
                        raise RuntimeError(f"拒绝收尾：`_state/current_batch.json` 日期无效：`{b_end_str}`") from exc
                    if b_end_date > default_end_date:
                        raise RuntimeError(
                            f"拒绝收尾：`_state/current_batch.json` 的批次截止日 `{b_end_str}` 超过当前最新已完成逻辑日 `{default_end}`"
                        )
                    remaining_days = list(bdata.get("remaining_active_logical_dates") or [])

                if through_date:
                    clean_td = str(through_date).strip()
                    if not _DATE_STR_RE.match(clean_td):
                        raise ValueError(f"非法的 --through-date 格式（需 YYYY-MM-DD）：`{through_date}`")
                    try:
                        td_date = dt.datetime.strptime(clean_td, "%Y-%m-%d").date()
                    except ValueError as exc:
                        raise ValueError(f"非法的 --through-date 日期：`{through_date}`") from exc
                    if td_date > default_end_date:
                        raise ValueError(
                            f"拒绝将书签推进到未来日期 `{clean_td}`（当前最新已完成逻辑日为 `{default_end}`）"
                        )
                    if bdata is not None and b_end_date is not None and td_date > b_end_date:
                        raise ValueError(
                            f"拒绝将书签推进到超过当前批次截止日 `{b_end_str}` 的日期 `{clean_td}`（仍有积压逻辑日待按批归档）"
                        )
                    if bdata is None and (old_st.get("pending_logical_dates") or []):
                        raise RuntimeError(
                            f"拒绝跳过积压：当前存在未追平积压逻辑日 {old_st['pending_logical_dates']} 且缺少 `_state/current_batch.json`，"
                            "请先运行 `dump-day.py` 按批次追平，禁止使用 `--through-date` 跳过"
                        )
                    batch_end = clean_td
                elif bdata is not None:
                    batch_end = b_end_str
                else:
                    raise RuntimeError(
                        "拒绝收尾：缺少本批次导出凭证 `_state/current_batch.json`（请先运行 `dump-day.py` 与 `build-index.py`，或显式传入 `--through-date YYYY-MM-DD`）"
                    )

                # 校验正式构建新鲜度凭证 `_state/build_ok.json`（P0-2 / P0-3）：严格 >=、batch_id、mtime 水位线！
                rcpt_fp = build_receipt_path(root)
                if os.path.islink(rcpt_fp):
                    raise OSError(f"安全告警：`_state/build_ok.json` 为软链接：`{rcpt_fp}`")
                if not os.path.isfile(rcpt_fp):
                    raise RuntimeError("拒绝收尾：缺少正式构建成功凭证 `_state/build_ok.json`，请先执行正式 `build-index.py`！")
                try:
                    rcpt = json.loads(common.safe_read_regular_utf8(rcpt_fp))
                except Exception as exc:
                    raise RuntimeError(f"拒绝收尾：构建凭证 `_state/build_ok.json` 损坏：{exc}") from exc
                if (
                    not isinstance(rcpt, dict)
                    or isinstance(rcpt.get("completed_ts"), bool)
                    or not isinstance(rcpt.get("completed_ts"), (int, float))
                    or rcpt["completed_ts"] <= 0
                ):
                    raise RuntimeError("拒绝收尾：构建凭证 `_state/build_ok.json` 缺少合法完成时间戳")
                if int(rcpt.get("indexed_total", -1)) != indexed_total:
                    raise RuntimeError(
                        f"拒绝收尾：构建凭证篇数（{rcpt.get('indexed_total')}）与当前索引（{indexed_total}）不一致，请重跑 `build-index.py`"
                    )
                rcpt_ts = float(rcpt["completed_ts"])
                if bdata is not None and isinstance(bdata.get("created_ts"), (int, float)) and not isinstance(bdata.get("created_ts"), bool):
                    if rcpt_ts < float(bdata["created_ts"]):
                        raise RuntimeError(
                            "拒绝收尾：自本轮 `dump-day.py` 导出后尚未执行新的正式 `build-index.py`（当前索引仍为旧构建），严禁提前吸收便签或推进书签！"
                        )
                if bdata is not None:
                    rcpt_b_end = str(rcpt.get("batch_end_logical_date") or "").strip()
                    if rcpt_b_end and rcpt_b_end != b_end_str:
                        raise RuntimeError(
                            f"拒绝收尾：构建凭证批次截止日（{rcpt_b_end!r}）与当前导出批次截止日（{b_end_str!r}）不匹配，请重跑 `build-index.py`"
                        )
                    rcpt_bid = rcpt.get("batch_id")
                    bdata_bid = bdata.get("batch_id")
                    if rcpt_bid or bdata_bid:
                        if rcpt_bid != bdata_bid:
                            raise RuntimeError(
                                f"拒绝收尾：构建凭证批次号（{rcpt_bid!r}）与当前导出批次（{bdata_bid!r}）不匹配，请重跑 `build-index.py`"
                            )
                    rcpt_bseq = rcpt.get("batch_seq")
                    bdata_bseq = bdata.get("batch_seq")
                    if rcpt_bseq is not None or bdata_bseq is not None:
                        if (
                            isinstance(rcpt_bseq, bool)
                            or isinstance(bdata_bseq, bool)
                            or not isinstance(rcpt_bseq, int)
                            or not isinstance(bdata_bseq, int)
                            or rcpt_bseq != bdata_bseq
                        ):
                            raise RuntimeError(
                                f"拒绝收尾：构建凭证批次序号（{rcpt_bseq!r}）与当前导出批次序号（{bdata_bseq!r}）不匹配，请重跑 `build-index.py`"
                            )
                max_src_mtime = _max_library_source_mtime(
                    root,
                    batch_end=batch_end,
                    include_all_scratch=(bdata is None),
                )
                if max_src_mtime > 0 and rcpt_ts < max_src_mtime:
                    raise RuntimeError(
                        f"拒绝收尾：检测到源目录文件修改时间（{max_src_mtime:.3f}）晚于最近构建完成时间（{rcpt_ts:.3f}），请先重跑 `build-index.py`"
                    )

                real_build_at = str(rcpt.get("completed_at") or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

                # Phase 1：只读扫描 `暂存/*.md` 形成移存计划（不移动任何文件！），并校验 R2 0-record 门禁
                finalize_warnings: List[str] = []
                planned_moves: List[Tuple[str, str, str]] = []  # (fn, src_fp, updated_raw)
                scratch_dir = os.path.join(root, "暂存")
                absorbed_dir = os.path.join(scratch_dir, "_已吸收")
                with _note_lock(root):
                    if os.path.isdir(scratch_dir) and not os.path.islink(scratch_dir):
                        for fn in sorted(os.listdir(scratch_dir)):
                            if not fn.endswith(".md") or fn.startswith(".") or fn.startswith("_"):
                                continue
                            src_fp = os.path.join(scratch_dir, fn)
                            if os.path.islink(src_fp):
                                finalize_warnings.append(f"跳过软链接便签（拒绝越界吸收）：`暂存/{fn}`")
                                continue
                            if not os.path.isfile(src_fp):
                                continue
                            try:
                                raw = common.safe_read_regular_utf8(src_fp)
                                fm, _ = common.parse_markdown_doc(raw)
                                ld = str((fm or {}).get("logical_date") or "").strip()
                                if ld and _DATE_STR_RE.match(ld):
                                    if ld <= batch_end:
                                        updated_raw = _mark_scratch_absorbed(raw)
                                        planned_moves.append((fn, src_fp, updated_raw))
                                elif not ld:
                                    finalize_warnings.append(f"跳过无 logical_date 的手工便签（保留未吸收）：`暂存/{fn}`")
                                else:
                                    finalize_warnings.append(f"跳过非法 logical_date=`{ld}` 的便签（保留未吸收）：`暂存/{fn}`")
                            except (OSError, UnicodeDecodeError) as exc:
                                finalize_warnings.append(f"读取/解析便签失败（已跳过保留原件）`暂存/{fn}`：{exc}")
                                continue

                # R2：当天有待吸收暂存便签但本轮 0 新增正式记录/解读 -> 默认拦截不吞便签，除非显式 --confirm-no-record
                fc = rcpt.get("formal_count")
                rcpt_formal_count = int(fc) if isinstance(fc, int) and not isinstance(fc, bool) else cur_formal_count
                has_no_new_formal = (rcpt_formal_count == 0) or (
                    bool(old_st.get("last_formal_digest"))
                    and cur_formal_digest == old_st.get("last_formal_digest")
                    and rcpt_formal_count <= int(old_st.get("last_formal_count") or 0)
                )
                if len(planned_moves) > 0 and has_no_new_formal and not confirm_no_record:
                    raise RuntimeError(
                        f"拒绝吞并便签：`暂存/` 存在 {len(planned_moves)} 条待吸收便签，但本轮未检测到任何新增正式记录/解读；"
                        "请先核对是否遗漏提炼，如确认确实无需生成正式档案请显式传入 `--confirm-no-record`"
                    )

                # Phase 2：先保存 archive_state.json 与执行 Git 安全扫描 + 提交（失败可完整回滚，0 便签/热区撕裂！）
                state_fp = state_file_path(root)
                had_state_file = os.path.isfile(state_fp) and not os.path.islink(state_fp)
                prev_state_bytes: Optional[bytes] = None
                if had_state_file:
                    prev_state_bytes = common.safe_read_regular_utf8(state_fp).encode("utf-8")

                st = dict(old_st)
                prev_done = str(st.get("last_archived_logical_date") or "")
                st["last_archived_logical_date"] = max(prev_done, batch_end) if prev_done else batch_end
                st["last_build_at"] = real_build_at
                st["last_indexed_total"] = indexed_total
                st["pending_logical_dates"] = remaining_days
                st["last_formal_count"] = cur_formal_count
                st["last_formal_digest"] = cur_formal_digest
                if bdata is not None and isinstance(bdata.get("batch_seq"), int):
                    st["last_batch_seq"] = max(int(st.get("last_batch_seq") or 0), bdata["batch_seq"])
                save_archive_state(root, st)

                git_committed = False
                git_msg = ""
                if run_git and os.path.isdir(os.path.join(root, ".git")):
                    try:
                        existing_wl = [p for p in _GIT_COMMIT_WHITELIST if os.path.exists(os.path.join(root, p))]
                        if existing_wl:
                            subprocess.run(
                                ["git", "-C", root, "add", "--"] + existing_wl,
                                check=True,
                                capture_output=True,
                                text=True,
                                timeout=15,
                            )
                        violations = _scan_staged_files_for_git_safety(root)
                        if violations:
                            _unstage_git_changes(root)
                            _restore_archive_state(root, had_state_file, prev_state_bytes, old_st)
                            raise RuntimeError("Git 安全门禁拦截（已撤回暂存并回滚书签）：" + "；".join(violations))

                        diff_cached = subprocess.run(
                            ["git", "-C", root, "diff", "--cached", "--name-only"],
                            check=True,
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        if diff_cached.stdout.strip():
                            commit_title = f"archive({st['last_archived_logical_date']}): indexed={indexed_total}, absorbed={len(planned_moves)}"
                            c_proc = subprocess.run(
                                ["git", "-C", root, "commit", "-m", commit_title],
                                check=True,
                                capture_output=True,
                                text=True,
                                timeout=20,
                            )
                            git_committed = True
                            git_msg = c_proc.stdout.strip().splitlines()[0] if c_proc.stdout.strip() else commit_title
                    except Exception as exc:
                        _unstage_git_changes(root)
                        _restore_archive_state(root, had_state_file, prev_state_bytes, old_st)
                        raise RuntimeError(f"Git 自动提交失败（已撤回暂存并回滚书签，暂存便签未移动）：{exc}") from exc

                # Phase 3：Git 已安全落盘后，再在 .note.lock 保护下移存便签、清理 >7 天已吸收、刷新桌面与 Orca
                moved_scratch: List[str] = []
                pruned_absorbed: List[str] = []
                with _note_lock(root):
                    if os.path.isdir(scratch_dir) and not os.path.islink(scratch_dir):
                        os.makedirs(absorbed_dir, exist_ok=True)
                        for fn, src_fp, updated_raw in planned_moves:
                            if os.path.islink(src_fp) or not os.path.isfile(src_fp):
                                continue
                            try:
                                dst_fp = os.path.join(absorbed_dir, fn)
                                common.atomic_write_text(dst_fp, updated_raw, mode=0o600)
                                os.unlink(src_fp)
                                moved_scratch.append(fn)
                            except OSError as exc:
                                finalize_warnings.append(f"移存便签失败（已保留原件）`暂存/{fn}`：{exc}")

                        cutoff_ts = time.time() - ABSORBED_RETENTION_DAYS * 86400
                        for fn in sorted(os.listdir(absorbed_dir)):
                            if not fn.endswith(".md") or fn.startswith("."):
                                continue
                            afp = os.path.join(absorbed_dir, fn)
                            if os.path.islink(afp):
                                continue
                            try:
                                if os.lstat(afp).st_mtime < cutoff_ts:
                                    os.unlink(afp)
                                    pruned_absorbed.append(fn)
                            except OSError:
                                pass

                        try:
                            note_mod.refresh_boot_tail_only(root)
                        except Exception as exc:
                            finalize_warnings.append(f"`_boot.md` 热区刷新失败（书签与 Git 已提交）：{exc}")
                        if bool(cfg.get("orca_sync_enabled", False)):
                            try:
                                _, orca_errs = common.sync_orca_boot_with_errors(root, cfg, tail_only=True)
                                finalize_warnings.extend(orca_errs)
                            except Exception as exc:
                                finalize_warnings.append(f"Orca 开机页同步失败（书签与 Git 已提交）：{exc}")

                if os.path.isfile(batch_fp):
                    try:
                        os.unlink(batch_fp)
                    except OSError:
                        pass

                _mark_records_done_finalized(root, st["last_archived_logical_date"])
                record_archive_run(
                    root,
                    "finalize",
                    "ok",
                    f"bookmark={st['last_archived_logical_date']}, indexed={indexed_total}, absorbed={len(moved_scratch)}",
                )
                return {
                    "status": "ok",
                    "last_archived_logical_date": st["last_archived_logical_date"],
                    "remaining_active_logical_dates": remaining_days,
                    "moved_scratch_count": len(moved_scratch),
                    "pruned_old_absorbed_count": len(pruned_absorbed),
                    "indexed_total": indexed_total,
                    "git_committed": git_committed,
                    "git_info": git_msg,
                    "warnings": finalize_warnings,
                }
            except Exception as exc:
                record_archive_run(root, "finalize", "failed", str(exc))
                raise


def main() -> int:
    parser = argparse.ArgumentParser(description="导出逻辑日本人真实原话与推进归档断点续传状态")
    parser.add_argument("--root", default=None, help="个人库 AI/ 根目录")
    parser.add_argument("--session-db", default=DEFAULT_ORCA_SESSION_DB, help="Orca agent-session-domain.db 路径")
    parser.add_argument("--max-days", type=int, default=3, help="单次最多追平的活跃逻辑日天数（默认 3 天防撑爆）")
    parser.add_argument("--include-workspace-sessions", action="store_true", help="同时包含非 Bot 的普通工作区会话")
    parser.add_argument("--include-card-answers", action="store_true", help="包含 origin=card-answer 的卡片回答（现已默认开启，保留参数以兼容）")
    parser.add_argument("--exclude-card-answers", action="store_true", help="排除 origin=card-answer 的卡片回答")
    parser.add_argument("--no-assistant", action="store_true", help="只导出他本人的原话，不导出 AI 回复（默认导出除归档外各 Bot 的 AI 回复，speaker=assistant）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览待导出逻辑日与条数，不写文件")
    parser.add_argument("--finalize", action="store_true", help="正式构建成功后移存暂存便签、推进书签并自动提交 Git")
    parser.add_argument("--through-date", default=None, help="--finalize 时显式指定推进到的逻辑日 YYYY-MM-DD")
    parser.add_argument("--confirm-no-record", action="store_true", help="--finalize 时若当天有待吸收暂存便签但 0 新增正式记录，显式确认放行")
    parser.add_argument("--no-git", action="store_true", help="--finalize 时跳过自动 Git commit")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()

    raw_root = os.path.abspath(args.root) if args.root else common.default_library_root()
    try:
        root = _validate_root_dir(raw_root)
    except OSError as exc:
        print(f"[dump-day] ⛔ 路径安全拦截：{exc}", file=sys.stderr)
        return 1

    if args.finalize:
        try:
            res = finalize_archive(
                root,
                through_date=args.through_date,
                run_git=not args.no_git,
                confirm_no_record=args.confirm_no_record,
            )
        except Exception as exc:
            print(f"[dump-day] ⛔ 收尾中止：{exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            rem = f"（仍有 {len(res['remaining_active_logical_dates'])} 个积压日将在下一轮追平：{res['remaining_active_logical_dates']}）" if res["remaining_active_logical_dates"] else ""
            print(
                f"[dump-day] ✅ 归档收尾完成：书签推进至 {res['last_archived_logical_date']}{rem} | "
                f"移入 _已吸收={res['moved_scratch_count']} 张 | 索引总篇数={res['indexed_total']} | Git={'已提交' if res['git_committed'] else '无变更/跳过'}"
            )
            for w in res.get("warnings") or []:
                print(f"  ⚠️ {w}")
        return 0

    try:
        info = run_dump(
            root=root,
            session_db_path=args.session_db,
            max_days=args.max_days,
            dry_run=args.dry_run,
            include_non_bot_sessions=args.include_workspace_sessions,
            include_card_answers=not args.exclude_card_answers,
            include_assistant=not args.no_assistant,
        )
    except Exception as exc:
        print(f"[dump-day] ⛔ 导出中止（绝不推进书签）：{exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(
            f"[dump-day] 上次书签={info['previous_archived_logical_date'] or '(冷启动首次)'} -> "
            f"本次处理逻辑日={info['batch_logical_dates'] or '无新增'} (目标切日={info['target_completed_logical_date']}, batch_id={info['batch_id']})"
        )
        for ef in info["exported_files"]:
            print(
                f"  - 已导出 ({ef['logical_date']}): 他的原话 {ef.get('user_messages', ef['messages'])} 句"
                f" + AI 回复 {ef.get('assistant_messages', 0)} 条（合计 {ef['messages']} 行）-> {ef['path']}"
            )
        for cf in info.get("context_only_files") or []:
            print(f"  - 仅 AI 回复的语境存档 ({cf['logical_date']}): {cf['messages']} 行 -> {cf['path']}（不属于本批次，无需提炼）")
        if not info["exported_files"]:
            print("  - 本批次无新增 Orca 对话原话（请继续检查 `暂存/` 便签；若均无新内容可直接跑 build-index.py + dump-day.py --finalize 推进书签）。")
        es = info.get("export_stats") or {}
        if es.get("window_candidate_user_rows", 0) > 0 and es.get("exported_rows", 0) == 0:
            print(
                f"  ⚠️ 导出过滤告警：窗口内共有 {es['window_candidate_user_rows']} 条候选 user 行，但全部被过滤"
                f"（filtered={es.get('dropped_filtered', 0)}, invalid_observedAt={es.get('dropped_invalid_observed_at', 0)}）"
            )
        elif es.get("dropped_invalid_observed_at", 0) > 0:
            print(f"  ⚠️ 时间戳告警：有 {es['dropped_invalid_observed_at']} 条消息因 observedAt 缺失/异常被丢弃")
        if es.get("tz_warning"):
            print(f"  ⚠️ 时区告警：{es['tz_warning']}")
        if info.get("half_done_resume"):
            print(f"  ℹ️ 半完成批次续传提示：以下逻辑日已存在于 `_state/records_done.json`（请勿重复提炼入库）：{info['already_recorded_days']}")
        if info["remaining_active_logical_dates"]:
            print(f"  ⚠️ 积压保护：剩余 {len(info['remaining_active_logical_dates'])} 个活跃日将在下一轮继续追平：{info['remaining_active_logical_dates']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
