#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人上下文库 v2.9 系统管家提案台账与每日静默巡检判定器（_governance/proposals.jsonl）。"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

_BLOCKER_HEADING_RE = re.compile(r"^(#{2,})\s*待(?:他)?拍板(?:\s|$|（|\(|:|：)")
_ANY_HEADING_RE = re.compile(r"^(#{1,})\s+")
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(```+|~~~+)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_EMPTY_BLOCKER_RE = re.compile(
    r"^(?:[-*+]\s*)?(?:[（(]\s*(?:无|暂无|none)\b[^）)]*[）)]|无|暂无|none)\s*$",
    re.IGNORECASE,
)


def _strip_fenced_code_blocks(txt: str) -> str:
    out: List[str] = []
    fence_char = ""
    fence_len = 0
    for ln in txt.split("\n"):
        if not fence_char:
            m_open = _FENCE_OPEN_RE.match(ln)
            if m_open:
                fc = m_open.group(1)[0]
                if not (fc == "`" and "`" in ln[m_open.end():]):
                    fence_char = fc
                    fence_len = len(m_open.group(1))
                    continue
            out.append(ln)
        else:
            m_close = re.match(r"^[ \t]*([`~]+)[ \t]*$", ln)
            if m_close and m_close.group(1)[0] == fence_char and len(m_close.group(1)) >= fence_len:
                fence_char = ""
                fence_len = 0
    return "\n".join(out)


def _extract_blocker_lines(raw_txt: str) -> List[str]:
    norm = raw_txt.replace("\r\n", "\n").replace("\r", "\n")
    no_code = _strip_fenced_code_blocks(norm)
    cleaned = _HTML_COMMENT_RE.sub("", no_code)
    lines: List[str] = []
    active_level: Optional[int] = None
    for ln in cleaned.split("\n"):
        m_blk = _BLOCKER_HEADING_RE.match(ln)
        if m_blk:
            lvl = len(m_blk.group(1))
            if active_level is None or lvl <= active_level:
                active_level = lvl
            continue
        m_hdr = _ANY_HEADING_RE.match(ln)
        if m_hdr:
            lvl = len(m_hdr.group(1))
            if active_level is not None and lvl <= active_level:
                active_level = None
            continue
        if active_level is None:
            continue
        s = ln.strip()
        if not s or _EMPTY_BLOCKER_RE.match(s):
            continue
        lines.append(s)
    return lines

_ALLOWED_TRANSITIONS: Dict[str, set] = {
    "observing": {"pending", "rejected", "hold"},
    "pending": {"approved", "applied", "hold", "rejected"},
    "approved": {"applied", "hold", "rejected"},
    "hold": {"pending", "approved", "rejected"},
    "rejected": set(),
    "applied": set(),
}


def _gov_dir(root: str) -> str:
    return os.path.join(root, "_governance")


def proposals_path(root: str) -> str:
    return os.path.join(_gov_dir(root), "proposals.jsonl")


def load_proposals_with_errors(root: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    fp = proposals_path(root)
    if not os.path.isfile(fp):
        return [], []
    out: List[Dict[str, Any]] = []
    errors: List[str] = []
    try:
        raw = common.safe_read_regular_utf8(fp)
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"读取提案台账失败 `{fp}`：{exc}"]
    for line_no, ln in enumerate(raw.split("\n"), 1):
        s = ln.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
            if isinstance(row, dict) and row.get("id"):
                out.append(row)
            else:
                errors.append(f"`proposals.jsonl` 第 {line_no} 行缺少合法对象或 id（已忽略）")
        except json.JSONDecodeError as exc:
            errors.append(f"`proposals.jsonl` 第 {line_no} 行 JSON 损坏（已跳过不阻断巡检）：{exc}")
    return out, errors


def save_proposals(root: str, rows: List[Dict[str, Any]]) -> None:
    os.makedirs(_gov_dir(root), exist_ok=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    common.atomic_write_text(proposals_path(root), ("\n".join(lines) + "\n") if lines else "")


def add_proposal(
    root: str,
    kind: str,
    title: str,
    evidence: str,
    confidence: str = "high",
    draft_path: str = "",
    target_path: str = "",
    status: str = "pending",
) -> Dict[str, Any]:
    os.makedirs(_gov_dir(root), exist_ok=True)
    clean_title = title.strip()
    clean_status = status.strip().lower()
    if clean_status not in ("pending", "observing"):
        raise ValueError(f"新增提案初始状态仅支持 pending/observing（当前：{status}）")

    lock_fp = os.path.join(_gov_dir(root), ".governance.lock")
    with common.acquire_lock_nofollow(lock_fp, mode=common.LOCK_EX, timeout_sec=15.0, ensure_parent=True):
        rows, load_errs = load_proposals_with_errors(root)
        for le in load_errs:
            print(f"[governance] ⚠️ {le}", file=sys.stderr)
        # 防重复登记同一事项（活跃状态 pending / approved / observing）；若 observing 再次以 pending 登记则直接升格
        for r in rows:
            if (
                r.get("kind") == kind
                and str(r.get("title") or "").strip().lower() == clean_title.lower()
                and r.get("status") in ("pending", "approved", "observing")
            ):
                if r.get("status") == "observing" and clean_status == "pending":
                    now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    r["status"] = "pending"
                    if confidence:
                        r["confidence"] = confidence
                    if evidence.strip():
                        r["evidence"] = evidence.strip()
                    if draft_path.strip():
                        r["draft_path"] = draft_path.strip()
                    if target_path.strip():
                        r["target_path"] = target_path.strip()
                    r["updated_at"] = now_s
                    hist = r.setdefault("history", [])
                    if isinstance(hist, list):
                        hist.append({"status": "pending", "at": now_s, "note": "promoted from observing via add"})
                    save_proposals(root, rows)
                    promoted = dict(r)
                    promoted["promoted"] = True
                    return promoted
                dup = dict(r)
                dup["deduplicated"] = True
                return dup

        prefix = "S" if kind == "skill" else "O"
        existing_nums = [
            int(str(r["id"])[1:])
            for r in rows
            if str(r.get("id", "")).startswith(prefix) and str(r.get("id", ""))[1:].isdigit()
        ]
        next_id = f"{prefix}{(max(existing_nums) + 1) if existing_nums else 1}"
        now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        item = {
            "id": next_id,
            "kind": kind,
            "confidence": confidence,
            "title": clean_title,
            "evidence": evidence.strip(),
            "draft_path": draft_path.strip(),
            "target_path": target_path.strip(),
            "status": clean_status,
            "owner_decision": "",
            "created_at": now_s,
            "updated_at": now_s,
            "history": [{"status": clean_status, "at": now_s, "note": "created"}],
        }
        rows.append(item)
        save_proposals(root, rows)
        return item


def update_proposal(
    root: str,
    prop_id: str,
    status: str,
    decision_note: str = "",
    target_path: str = "",
    force: bool = False,
) -> Dict[str, Any]:
    os.makedirs(_gov_dir(root), exist_ok=True)
    clean_id = prop_id.lstrip("#").strip().upper()
    clean_status = status.strip().lower()
    if clean_status not in ("observing", "pending", "approved", "rejected", "hold", "applied"):
        raise ValueError(f"非法提案状态：{status}")

    lock_fp = os.path.join(_gov_dir(root), ".governance.lock")
    with common.acquire_lock_nofollow(lock_fp, mode=common.LOCK_EX, timeout_sec=15.0, ensure_parent=True):
        rows, load_errs = load_proposals_with_errors(root)
        for le in load_errs:
            print(f"[governance] ⚠️ {le}", file=sys.stderr)
        matched: Optional[Dict[str, Any]] = None
        for r in rows:
            if str(r.get("id", "")).upper() == clean_id:
                cur_status = str(r.get("status") or "pending").lower()
                if not force and clean_status != cur_status:
                    allowed = _ALLOWED_TRANSITIONS.get(cur_status, set())
                    if clean_status not in allowed:
                        raise ValueError(
                            f"非法状态转移：{clean_id} 不能从 `{cur_status}` 直接变为 `{clean_status}`（如确需强制请传 --force）"
                        )
                now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                r["status"] = clean_status
                if decision_note:
                    r["owner_decision"] = decision_note.strip()
                if target_path:
                    r["target_path"] = target_path.strip()
                r["updated_at"] = now_s
                hist = r.setdefault("history", [])
                if isinstance(hist, list):
                    hist.append({"status": clean_status, "at": now_s, "note": decision_note.strip()})
                matched = r
                break
        if matched is None:
            raise KeyError(f"未找到提案编号：{clean_id}")
        save_proposals(root, rows)
        return matched


def steward_cursor_path(root: str) -> str:
    return os.path.join(root, "_state", "steward_last_run.json")


def load_steward_cursor(root: str) -> Tuple[Dict[str, Any], Optional[str]]:
    fp = steward_cursor_path(root)
    if os.path.islink(fp):
        return {}, f"[state] steward_last_run.json 为软链接，拒绝读取：`{fp}`"
    if not os.path.isfile(fp):
        return {}, None
    try:
        data = json.loads(common.safe_read_regular_utf8(fp))
        if isinstance(data, dict):
            return data, None
        return {}, "[state] steward_last_run.json 内容非 JSON 对象"
    except Exception as exc:
        return {}, f"[state] steward_last_run.json 读取/解析失败：{exc}"


def save_steward_cursor(root: str, cursor: Dict[str, Any]) -> None:
    state_dir = os.path.join(root, "_state")
    if os.path.islink(state_dir):
        raise OSError(f"`{state_dir}` 为软链接，拒绝写入游标")
    os.makedirs(state_dir, exist_ok=True)
    fp = steward_cursor_path(root)
    if os.path.islink(fp):
        raise OSError(f"`{fp}` 为软链接，拒绝覆盖游标")
    common.atomic_write_text(fp, json.dumps(cursor, ensure_ascii=False, indent=2) + "\n")


def _update_steward_cursor_on_check(root: str, res: Dict[str, Any]) -> None:
    prev, err = load_steward_cursor(root)
    if err:
        print(f"[governance] ⚠️ {err}", file=sys.stderr)
        return
    now_dt = dt.datetime.now()
    now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    now_ts = round(time.time(), 3)
    cursor = dict(prev)
    cursor["last_check_at"] = now_s
    cursor["last_check_ts"] = now_ts
    cursor["last_should_speak"] = bool(res.get("should_speak"))
    if res.get("should_speak"):
        cursor["last_spoken_at"] = now_s
        cursor["last_spoken_ts"] = now_ts
    cursor.setdefault("last_chat_cursor_ts", None)
    cursor.setdefault("last_chat_message_id", "")
    cursor.setdefault("last_chat_cursor_at", "")
    save_steward_cursor(root, cursor)


def _has_soul_collaboration_guidance(soul_txt: str) -> bool:
    if any(ref in soul_txt for ref in ("规则/对话.md", "规则/写入.md", "规则/管家.md")):
        return True
    has_boot = ("_boot.md" in soul_txt) or ("shared_boot.md" in soul_txt)
    has_tools = ("note.py" in soul_txt) or ("search.py" in soul_txt)
    return has_boot and has_tools


def inspect_incomplete_bots(
    root: str, cfg: Optional[Dict[str, Any]] = None
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """巡检已存在（含用户 + 号新建）但尚未挂全协作指引的 Orca Bot。"""
    cfg = cfg if cfg is not None else common.load_config(root)
    bots_dir = str(cfg.get("orca_bots_dir") or "").strip()
    if not bots_dir:
        return [], []

    clean_bots_dir = os.path.abspath(os.path.expanduser(bots_dir))
    is_prod_orca_dir = common.is_prod_orca_bots_dir(clean_bots_dir)
    is_prod_lib = common.is_prod_library_root(root)
    if is_prod_orca_dir and not is_prod_lib:
        return [], []

    if os.path.islink(clean_bots_dir):
        return [], [f"Orca Bots 目录为软链接，拒绝巡检：`{bots_dir}`"]
    if not os.path.isdir(clean_bots_dir):
        if bool(cfg.get("orca_sync_enabled", False)):
            return [], [f"Orca Bots 目录不存在：`{bots_dir}`"]
        return [], []

    active_bot_ids: Optional[set] = None
    if is_prod_orca_dir:
        active_bot_ids = common._query_registered_orca_bot_ids()
        if active_bot_ids is None:
            return [], ["Orca CLI 查询在册 Bot 列表失败/超时，无法校验新建 Bot 协作指引"]
        if len(active_bot_ids) == 0:
            return [], ["Orca 在册 Bot 列表为空"]

    incomplete: List[Dict[str, Any]] = []
    errors: List[str] = []
    try:
        bot_names = sorted(os.listdir(clean_bots_dir))
    except OSError as exc:
        return [], [f"遍历 Orca Bots 目录失败：{exc}"]

    for bot_name in bot_names:
        if bot_name.startswith(".") or bot_name.startswith("_"):
            continue
        bot_home = os.path.join(clean_bots_dir, bot_name)
        if os.path.islink(bot_home):
            errors.append(f"Orca Bot 目录 `{bot_name}` 为软链接，已跳过")
            continue
        if not os.path.isdir(bot_home):
            continue
        bot_json_path = os.path.join(bot_home, "bot.json")
        if os.path.islink(bot_json_path):
            errors.append(f"Orca Bot `{bot_name}` 的 `bot.json` 为软链接，已跳过")
            continue
        if not os.path.isfile(bot_json_path):
            continue

        bmeta = common.safe_read_json_dict(bot_json_path) or {}
        bid = str(bmeta.get("id") or "").strip()
        if active_bot_ids is not None and (not bid or bid not in active_bot_ids):
            continue
        disp_name = str(bmeta.get("name") or "").strip()

        has_soul_collab = False
        soul_path = os.path.join(bot_home, "SOUL.md")
        if not os.path.islink(soul_path) and os.path.isfile(soul_path):
            try:
                has_soul_collab = _has_soul_collaboration_guidance(common.safe_read_regular_utf8(soul_path))
            except (OSError, UnicodeDecodeError):
                has_soul_collab = False

        has_memory_pointer = False
        mem_path = os.path.join(bot_home, "MEMORY.md")
        if not os.path.islink(mem_path) and os.path.isfile(mem_path):
            try:
                has_memory_pointer = common.LIB_POINTER_MARKER in common.safe_read_regular_utf8(mem_path)
            except (OSError, UnicodeDecodeError):
                has_memory_pointer = False

        mem_dir = os.path.join(bot_home, "memory")
        shared_boot_path = os.path.join(mem_dir, "shared_boot.md")
        has_shared_boot = (
            not os.path.islink(mem_dir)
            and os.path.isdir(mem_dir)
            and not os.path.islink(shared_boot_path)
            and os.path.isfile(shared_boot_path)
        )

        if not (has_soul_collab and has_memory_pointer and has_shared_boot):
            missing: List[str] = []
            if not has_soul_collab:
                missing.append("SOUL.md 缺少协作指引")
            if not has_memory_pointer:
                missing.append("MEMORY.md 缺少共享库指针")
            if not has_shared_boot:
                missing.append("缺少 memory/shared_boot.md")
            incomplete.append(
                {
                    "bot": bot_name,
                    "name": disp_name or bot_name,
                    "id": bid,
                    "missing": missing,
                    "missing_soul_collab": not has_soul_collab,
                    "missing_memory_pointer": not has_memory_pointer,
                    "missing_shared_boot": not has_shared_boot,
                }
            )

    return incomplete, errors


def _probe_archive_pipeline_locks(root: str) -> Tuple[bool, List[str]]:
    """探测 `.archive_pipeline.lock` 与 `.build.lock` 真正在持状态（不因 `<600s` current_batch.json 误压制逾期告警）。"""
    running = False
    errors: List[str] = []
    for lock_name in (".archive_pipeline.lock", ".build.lock"):
        lock_fp = os.path.join(root, lock_name)
        st = common.probe_lock_status_nofollow(lock_fp)
        if st == "held":
            running = True
        elif st == "symlink_error":
            errors.append(f"锁文件异常或为软链接：`{lock_fp}`")
    return running, errors


def _is_archive_pipeline_running(root: str) -> bool:
    running, _ = _probe_archive_pipeline_locks(root)
    return running


def inspect_steward_triggers(root: str, projects_root: Optional[str] = None, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """一键汇总管家今日是否应当发声（待拍板提案 / 已批待执行提案 / 隔离坏档 / 归档失败或逾期 / 项目卡点 / 周日周报）。"""
    import importlib.util

    now = now or dt.datetime.now()
    root = os.path.abspath(root)
    proj_dir = projects_root or os.path.join(os.path.dirname(root), "项目")

    dd_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dump-day.py")
    dd_spec = importlib.util.spec_from_file_location("dump_day", dd_path)
    dd_mod = importlib.util.module_from_spec(dd_spec)  # type: ignore[arg-type]
    dd_spec.loader.exec_module(dd_mod)  # type: ignore[union-attr]

    archive_in_progress = _is_archive_pipeline_running(root)
    _, lock_probe_errors = _probe_archive_pipeline_locks(root)
    archive_due, due_reason = dd_mod.is_archive_due(root, now=now)
    if archive_in_progress and archive_due:
        due_reason = f"归档流水线正在运行中（暂不误报逾期；原状态：{due_reason}）"
        archive_due = False
    st = dd_mod.load_archive_state(root)

    # 读取 _state/archive_last_run.json 暴露当前失败与粘滞未确认历史失败（P0-4）
    last_run_failed = False
    last_run_error = ""
    if lock_probe_errors:
        last_run_failed = True
        last_run_error = "[lock] " + "；".join(lock_probe_errors)

    lr_fp = os.path.join(root, "_state", "archive_last_run.json")
    if os.path.islink(lr_fp):
        last_run_failed = True
        last_run_error = (last_run_error + "；" if last_run_error else "") + "[state] archive_last_run.json 为软链接，存在安全风险"
    elif os.path.isfile(lr_fp):
        try:
            lr_data = json.loads(common.safe_read_regular_utf8(lr_fp))
            if isinstance(lr_data, dict):
                if lr_data.get("status") == "failed" and not lr_data.get("acknowledged"):
                    last_run_failed = True
                    msg = f"[{lr_data.get('stage')}] {lr_data.get('detail')} ({lr_data.get('at')})"
                    last_run_error = (last_run_error + "；" + msg) if last_run_error else msg
                elif isinstance(lr_data.get("last_failed"), dict) and not lr_data["last_failed"].get("acknowledged"):
                    lf = lr_data["last_failed"]
                    last_run_failed = True
                    rec_tag = "；后续已恢复" if lr_data.get("recovered_after_failure") else ""
                    msg = f"[历史未确认失败/{lf.get('stage')}] {lf.get('detail')} ({lf.get('at')}{rec_tag})"
                    last_run_error = (last_run_error + "；" + msg) if last_run_error else msg
        except Exception as exc:
            last_run_failed = True
            msg = f"[state] archive_last_run.json 读取/解析失败：{exc}"
            last_run_error = (last_run_error + "；" + msg) if last_run_error else msg

    quarantine_dir = os.path.join(root, "_待修复")
    quarantined_files = (
        sorted(
            fn
            for fn in os.listdir(quarantine_dir)
            if not fn.startswith(".")
            and fn != "README.md"
            and os.path.isfile(os.path.join(quarantine_dir, fn))
        )
        if os.path.isdir(quarantine_dir)
        else []
    )

    proposals, proposal_errors = load_proposals_with_errors(root)
    pending_props = [p for p in proposals if p.get("status") == "pending"]
    approved_props = [p for p in proposals if p.get("status") == "approved"]

    project_blockers: List[Dict[str, str]] = []
    if os.path.isdir(proj_dir):
        for dirpath, dirnames, filenames in os.walk(proj_dir):
            dirnames[:] = [d for d in dirnames if not d.startswith("_") and not d.startswith(".")]
            if "进度.md" in filenames:
                fp = os.path.join(dirpath, "进度.md")
                try:
                    txt = common.safe_read_regular_utf8(fp)
                    lines = _extract_blocker_lines(txt)
                    if lines:
                        project_blockers.append({"path": fp, "items": "; ".join(lines)})
                except Exception:
                    pass

    cfg = common.load_config(root)
    incomplete_bots, bot_check_errors = inspect_incomplete_bots(root, cfg=cfg)
    prev_cursor, cursor_err = load_steward_cursor(root)
    if cursor_err:
        proposal_errors = list(proposal_errors) + [cursor_err]

    has_incomplete_bot_alert = any(b.get("missing_soul_collab") for b in incomplete_bots) or (
        bool(cfg.get("orca_sync_enabled", False)) and bool(incomplete_bots)
    )

    is_sunday = now.weekday() == 6
    has_urgent = bool(
        archive_due
        or last_run_failed
        or quarantined_files
        or pending_props
        or approved_props
        or project_blockers
        or proposal_errors
        or has_incomplete_bot_alert
        or bot_check_errors
    )
    should_speak = has_urgent or is_sunday

    return {
        "should_speak": should_speak,
        "is_sunday_weekly": is_sunday,
        "archive_in_progress": archive_in_progress,
        "archive_overdue": archive_due,
        "archive_status": due_reason,
        "archive_last_run_failed": last_run_failed,
        "archive_last_run_error": last_run_error,
        "last_archived_logical_date": st.get("last_archived_logical_date", ""),
        "quarantined_files": quarantined_files,
        "pending_proposals": pending_props,
        "approved_todo_proposals": approved_props,
        "proposal_errors": proposal_errors,
        "project_blockers": project_blockers,
        "incomplete_bots": incomplete_bots,
        "bot_check_errors": bot_check_errors,
        "steward_last_run": prev_cursor,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="管家提案台账与巡检触发检查工具")
    parser.add_argument("--root", default=None, help="个人库 AI/ 根目录")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="检查今日是否有待发早报事项（或周日汇总）")
    p_check.add_argument("--json", action="store_true")
    p_check.add_argument("--projects-root", default=None, help="覆盖项目工作区根目录")
    p_check.add_argument("--exit-silent", action="store_true", help="安静日无需发声时返回退出码 4（供 Orca precheck 零唤醒门禁）")

    p_list = sub.add_parser("list", help="列出提案台账")
    p_list.add_argument(
        "--status",
        default="all",
        type=str.lower,
        choices=["all", "observing", "pending", "approved", "applied", "rejected", "hold"],
    )
    p_list.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add", help="新增一条待拍板或观察中提案")
    p_add.add_argument("--kind", required=True, type=str.lower, choices=["skill", "soul", "bot"])
    p_add.add_argument("--confidence", default="high", type=str.lower, choices=["high", "medium", "low"])
    p_add.add_argument("--status", default="pending", type=str.lower, choices=["pending", "observing"])
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--evidence", required=True)
    p_add.add_argument("--draft-path", default="")
    p_add.add_argument("--target-path", default="")

    p_dec = sub.add_parser("decide", help="记录用户审批决定")
    p_dec.add_argument("id", help="提案编号，如 S1 或 O1")
    p_dec.add_argument(
        "--status",
        required=True,
        type=str.lower,
        choices=["observing", "pending", "approved", "rejected", "hold", "applied"],
    )
    p_dec.add_argument("--note", default="")
    p_dec.add_argument("--target-path", default="")
    p_dec.add_argument("--force", action="store_true", help="允许强制跨状态覆盖")

    p_ack = sub.add_parser("ack-archive-failure", help="确认并清除历史归档失败粘滞告警")
    p_ack.add_argument("--note", default="", help="确认说明")

    p_mark = sub.add_parser("mark-run", help="更新管家对话批复巡检游标（_state/steward_last_run.json）")
    p_mark.add_argument("--last-msg-ts", default="", help="已处理到的最新主人消息时间戳")
    p_mark.add_argument("--last-msg-id", default="", help="已处理到的最新主人消息 ID")
    p_mark.add_argument("--note", default="", help="游标备注")

    args = parser.parse_args()
    root = os.path.abspath(args.root) if args.root else common.default_library_root()

    if args.cmd == "check":
        res = inspect_steward_triggers(root, projects_root=args.projects_root)
        try:
            _update_steward_cursor_on_check(root, res)
        except Exception as exc:
            print(f"[governance] ⚠️ 更新管家巡检游标失败：{exc}", file=sys.stderr)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            mode = "应当输出早报/周报" if res["should_speak"] else "今日无待办与异常（安静跳过）"
            print(f"[governance] 巡检结论：{mode}")
            print(f"  - 归档状态：{res['archive_status']}")
            if res["archive_last_run_failed"]:
                print(f"  - ⚠️ 上次归档失败：{res['archive_last_run_error']}")
            print(f"  - 待修复隔离文件：{len(res['quarantined_files'])} 个")
            print(f"  - 待拍板提案：{len(res['pending_proposals'])} 条 | 已批待落地：{len(res['approved_todo_proposals'])} 条")
            print(f"  - 项目待拍板卡点：{len(res['project_blockers'])} 处")
            print(f"  - 待补全协作指引的新建 Bot：{len(res.get('incomplete_bots') or [])} 个")
            if res.get("bot_check_errors"):
                print(f"  - ⚠️ Bot 巡检异常：{'; '.join(res['bot_check_errors'])}")
            if res["proposal_errors"]:
                print(f"  - ⚠️ 台账异常：{'; '.join(res['proposal_errors'])}")
        if args.exit_silent and not res["should_speak"]:
            return 4
        return 0

    if args.cmd == "list":
        rows, errs = load_proposals_with_errors(root)
        if args.status != "all":
            rows = [r for r in rows if r.get("status") == args.status]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            if not rows:
                print("（台账当前无匹配提案）")
            for r in rows:
                print(f"- #{r['id']} [{r['status']}] ({r['kind']}/{r['confidence']}) {r['title']} | 依据: {r['evidence']}")
            for e in errs:
                print(f"⚠️ {e}", file=sys.stderr)
        return 0

    if args.cmd == "add":
        item = add_proposal(
            root=root,
            kind=args.kind,
            title=args.title,
            evidence=args.evidence,
            confidence=args.confidence,
            draft_path=args.draft_path,
            target_path=args.target_path,
            status=args.status,
        )
        if item.get("promoted"):
            tag = "已将观察中提案升格为 pending"
        elif item.get("deduplicated"):
            tag = "已存在同类活跃提案，跳过重复登记"
        else:
            tag = "已登记提案"
        print(f"[governance] {tag} #{item['id']}：{item['title']}")
        return 0

    if args.cmd == "decide":
        try:
            updated = update_proposal(
                root,
                args.id,
                status=args.status,
                decision_note=args.note,
                target_path=args.target_path,
                force=args.force,
            )
        except (KeyError, ValueError) as exc:
            print(f"[governance] ⛔ 更新失败：{exc}", file=sys.stderr)
            return 1
        print(f"[governance] 已更新提案 #{updated['id']} 状态为 {updated['status']}")
        return 0

    if args.cmd == "ack-archive-failure":
        cleared = common.acknowledge_archive_failure(root, note=args.note)
        if cleared:
            print("[governance] 已确认并清除历史归档失败粘滞告警")
        else:
            print("[governance] 当前无未确认的历史归档失败告警")
        return 0

    if args.cmd == "mark-run":
        prev, err = load_steward_cursor(root)
        if err:
            print(f"[governance] ⛔ 读取游标失败：{err}", file=sys.stderr)
            return 1
        now_dt = dt.datetime.now()
        now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        cursor = dict(prev)
        cursor["last_chat_cursor_at"] = now_s
        cursor["last_chat_cursor_ts"] = args.last_msg_ts.strip() or round(time.time(), 3)
        if args.last_msg_id.strip():
            cursor["last_chat_message_id"] = args.last_msg_id.strip()
        if args.note.strip():
            cursor["last_note"] = args.note.strip()
        cursor["updated_at"] = now_s
        try:
            save_steward_cursor(root, cursor)
        except Exception as exc:
            print(f"[governance] ⛔ 写入游标失败：{exc}", file=sys.stderr)
            return 1
        print(f"[governance] 已更新管家巡检游标：{steward_cursor_path(root)}")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
