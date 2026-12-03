#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人上下文库 v2.8 全量构建器（归档源完整性硬校验 + 损坏向量自愈隔离 + 零目录权限放宽与硬链保护 + 精确标点 FTS + 权重摘要核验）。"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Set, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

SKIP_SCAN_TOP = {
    "规则",
    "工具",
    "暂存",
    "附件",
    "原始",
    "examples",
    "templates",
    "_待修复",
    "_state",
    "_governance",
    "_旧版",
    "_snapshots",
    "_skill_drafts",
    "_soul_backups",
    ".obsidian",
    ".git",
}
ARCHIVE_TOP_DIRS = {"记录", "解读"}
_MANAGED_GEN_RE = re.compile(r"^gen_\d+_\d+$")
ORCA_BIN = common.find_orca_bin()
_RAW_SRC_DAY_RE = re.compile(r"原始/(\d{4}-\d{2}-\d{2})\.jsonl")


def _compute_source_max_mtime(root: str) -> float:
    """计算库内原始导出/正式记录/解读/未吸收暂存文件的最大 mtime（用于 build_ok.json 水位线）。"""
    max_mt = 0.0
    for folder in ("原始", "记录", "解读", "纪要", "暂存"):
        base = os.path.join(root, folder)
        if os.path.islink(base) or not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base, followlinks=False):
            dns[:] = [
                d for d in dns
                if not d.startswith(".") and not (folder == "暂存" and d == "_已吸收")
            ]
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
    return max_mt


def _load_records_done(root: str) -> Dict[str, Any]:
    fp = os.path.join(root, "_state", "records_done.json")
    loaded = common.safe_read_json_dict(fp)
    if loaded and isinstance(loaded.get("days"), dict):
        return loaded
    return {"version": 1, "updated_at": "", "days": {}}


def _classify_vec_embed_status(
    vec_msg: str,
    vec_warnings: List[str],
    skip_network: bool,
    ollama_url: str,
) -> str:
    if skip_network or not str(ollama_url or "").strip():
        return "skipped"
    combined = vec_msg + "\n" + "\n".join(vec_warnings or [])
    if (
        "模型摘要校验失败" in combined
        or "本次 0/" in combined
        or "本次 0 条迁移" in combined
        or "全部失败" in combined
        or "混维响应" in combined
    ):
        return "failed"
    if "仅完成 " in combined or "部分失败" in combined or "未全部完成" in combined:
        return "partial"
    return "ok"


def check_recent_activity(
    root: str,
    idle_minutes: int,
    require_core_dirs: bool = True,
) -> Tuple[bool, Optional[str], float, List[str]]:
    """检测最近 idle_minutes 分钟内是否有新活动：
    - 强制核验库根与 记录/、解读/、暂存/ 核心目录存在且非软链（防错路径/未挂载盘返回假 IDLE_READY）；
    - 显式配置的 idle_watch_dirs 若缺失立即报检查错误；
    - 任意监控目录、子目录或内部文件为软链或不可读时，一律报检查错误（退出码 3）绝不放行！
    """
    now = time.time()
    newest_path: Optional[str] = None
    newest_age_min = float("inf")
    watch_errors: List[str] = []

    if os.path.islink(root) or not os.path.isdir(root):
        return False, None, newest_age_min, [f"库根目录不存在、不可读或为软链接：`{root}`"]

    if require_core_dirs:
        for req_sub in ("记录", "解读", "暂存"):
            req_p = os.path.join(root, req_sub)
            if os.path.islink(req_p):
                watch_errors.append(f"核心目录为软链接：`{req_p}`")
            elif not os.path.isdir(req_p):
                watch_errors.append(f"核心目录缺失（可能传错路径或磁盘未挂载）：`{req_p}`")
            elif not os.access(req_p, os.R_OK | os.X_OK):
                watch_errors.append(f"核心目录不可读：`{req_p}`")

    # 探测流水线锁与构建锁（防 08:00 补跑抢跑 06:30 主任务，或锁被替换为软链）
    for lock_name in (".archive_pipeline.lock", ".build.lock"):
        lstatus = common.probe_lock_status_nofollow(os.path.join(root, lock_name))
        if lstatus == "symlink_error":
            watch_errors.append(f"锁文件异常或为软链接，拒绝判定空闲：`{os.path.join(root, lock_name)}`")
        elif lstatus == "held":
            newest_age_min = 0.0
            newest_path = f"归档流水线锁 {lock_name}（正在执行导出/构建/收尾）"

    cfg = common.load_config(root)
    watch_entries: List[Tuple[str, bool]] = [
        (os.path.join(root, "暂存"), require_core_dirs),
        (os.path.join(os.path.dirname(os.path.abspath(root)), "_AI_raw_vault"), False),
    ]
    extra_dirs = cfg.get("idle_watch_dirs") or []
    if isinstance(extra_dirs, list):
        for ed in extra_dirs:
            if isinstance(ed, str) and ed.strip():
                watch_entries.append((os.path.expanduser(ed.strip()), True))

    for d, required in watch_entries:
        if os.path.islink(d):
            watch_errors.append(f"监控目录为软链接，无法安全判定空闲：`{d}`")
            continue
        if not os.path.lexists(d):
            if required:
                watch_errors.append(f"显式配置的监控目录缺失：`{d}`")
            continue
        if not os.path.isdir(d):
            watch_errors.append(f"监控路径非目录：`{d}`")
            continue

        def _on_walk_err(exc: OSError) -> None:
            watch_errors.append(f"无法扫描监控目录 `{d}`：{exc}")

        for dirpath, dirnames, filenames in os.walk(d, onerror=_on_walk_err, followlinks=False):
            safe_subs = []
            for dn in dirnames:
                if dn.startswith(".") or dn == "_已吸收":
                    continue
                sub = os.path.join(dirpath, dn)
                if os.path.islink(sub):
                    watch_errors.append(f"监控目录内含软链接子目录，无法安全判定：`{sub}`")
                    continue
                safe_subs.append(dn)
            dirnames[:] = safe_subs

            for fn in filenames:
                if fn.startswith(".") or fn == "README.md":
                    continue
                fp = os.path.join(dirpath, fn)
                if os.path.islink(fp):
                    watch_errors.append(f"监控目录内含文件软链接，无法安全判定空闲：`{fp}`")
                    continue
                try:
                    mtime = os.lstat(fp).st_mtime
                except OSError as exc:
                    watch_errors.append(f"读取文件时间失败 `{fp}`：{exc}")
                    continue
                age_min = max(0.0, (now - mtime) / 60.0)
                if age_min < newest_age_min:
                    newest_age_min = age_min
                    newest_path = fp

    # 若启用了实盘 Orca 同步，额外检测各对话 Bot 最近聊天活跃时间（fail-closed：超时/报错一律阻断不放行）
    if (
        not watch_errors
        and bool(cfg.get("orca_sync_enabled", False))
        and common.is_prod_orca_bots_dir(str(cfg.get("orca_bots_dir") or ""))
    ):
        if not os.path.isfile(ORCA_BIN):
            watch_errors.append(f"Orca CLI 不存在，无法安全检测近期对话活跃度：`{ORCA_BIN}`")
        else:
            system_bot_names = common.SYSTEM_BOT_NAMES
            failed_bots: List[str] = []
            try:
                proc_list = subprocess.run(
                    [ORCA_BIN, "bot", "list", "--json"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if proc_list.returncode != 0:
                    watch_errors.append(f"`orca bot list` 返回非零退出码 {proc_list.returncode}，无法安全判定空闲")
                else:
                    payload = json.loads(proc_list.stdout)
                    if not isinstance(payload, dict) or ("ok" in payload and payload.get("ok") is not True):
                        watch_errors.append("`orca bot list` 返回非成功状态，无法安全判定空闲")
                    else:
                        bots = (payload.get("result") or {}).get("bots") or []
                        for b in bots:
                            bname = str(b.get("name") or "").strip()
                            spec = str(b.get("specialty") or "")
                            if not bname or bname.lower() in system_bot_names or "写入.md" in spec or "管家.md" in spec:
                                continue
                            proc_chats = subprocess.run(
                                [ORCA_BIN, "bot", "chats", "--bot", bname, "--all", "--json"],
                                capture_output=True,
                                text=True,
                                timeout=3.0,
                            )
                            if proc_chats.returncode != 0:
                                failed_bots.append(f"{bname}(rc={proc_chats.returncode})")
                                continue
                            cpayload = json.loads(proc_chats.stdout)
                            if not isinstance(cpayload, dict) or ("ok" in cpayload and cpayload.get("ok") is not True):
                                failed_bots.append(f"{bname}(ok!=true)")
                                continue
                            for ch in (cpayload.get("result") or {}).get("chats") or []:
                                if ch.get("lastAsked") == "Getting set up":
                                    continue
                                ts_ms = ch.get("lastActivityAt")
                                if isinstance(ts_ms, (int, float)) and ts_ms > 0:
                                    age_min = max(0.0, (now - float(ts_ms) / 1000.0) / 60.0)
                                    if age_min < newest_age_min:
                                        newest_age_min = age_min
                                        newest_path = f"Orca聊天[{bname}/{ch.get('title') or ch.get('id')}]"
                        if failed_bots:
                            watch_errors.append(f"Orca 活跃会话查询失败（fail-closed）：{', '.join(failed_bots)}")
            except Exception as exc:
                watch_errors.append(f"检测 Orca 近期活跃会话失败/超时（fail-closed）：{exc}")

    is_idle = (not watch_errors) and (not (newest_path is not None and newest_age_min < idle_minutes))
    return is_idle, newest_path, newest_age_min, watch_errors


def collect_attachments_and_lock(
    root: str,
    apply_lock: bool,
) -> Tuple[Set[str], Dict[str, List[str]], Dict[Tuple[int, int], str], int, List[str]]:
    """收集 附件/ 供双链校验；保留目录原有权限绝不放宽；遇多硬链接文件（st_nlink > 1）跳过 chmod 并告警。"""
    abs_root = os.path.realpath(root)
    attachment_rels: Set[str] = set()
    stem_map: Dict[str, List[str]] = {}
    inode_map: Dict[Tuple[int, int], str] = {}
    locked_count = 0
    sec_warnings: List[str] = []

    for folder in ("记录", "附件"):
        base_dir = os.path.join(root, folder)
        if os.path.islink(base_dir):
            sec_warnings.append(f"安全告警：顶层目录 `{folder}/` 为软链接，已拒绝跟随或修改其权限")
            continue
        if not os.path.isdir(base_dir):
            continue

        walk_errs: List[str] = []

        def _on_walk_err(exc: OSError) -> None:
            walk_errs.append(f"遍历目录 `{folder}/` 失败：{exc}")

        for dirpath, dirnames, filenames in os.walk(base_dir, onerror=_on_walk_err, followlinks=False):
            real_dp = os.path.realpath(dirpath)
            if real_dp != abs_root and not real_dp.startswith(abs_root + os.sep):
                dirnames[:] = []
                sec_warnings.append(f"安全告警：检测到越界目录 `{dirpath}`，已跳过")
                continue

            safe_dirs = []
            for d in dirnames:
                if d.startswith("."):
                    continue
                sub = os.path.join(dirpath, d)
                if os.path.islink(sub):
                    sec_warnings.append(f"安全告警：忽略软链接子目录 `{os.path.relpath(sub, root)}`")
                    continue
                safe_dirs.append(d)
            dirnames[:] = safe_dirs

            # 严禁放宽目录权限（如把预设 0555 改回 0755）！
            for fn in sorted(filenames):
                if fn.startswith("."):
                    continue
                fp = os.path.join(dirpath, fn)
                if os.path.islink(fp):
                    continue
                try:
                    lst = os.lstat(fp)
                except OSError as exc:
                    sec_warnings.append(f"检查归档文件状态失败 `{os.path.relpath(fp, root)}`：{exc}")
                    continue
                if not stat.S_ISREG(lst.st_mode):
                    continue
                real_fp = os.path.realpath(fp)
                if not real_fp.startswith(abs_root + os.sep):
                    continue
                rel = os.path.relpath(fp, root).replace(os.sep, "/")
                if folder == "附件":
                    attachment_rels.add(rel)
                    inode_map[(lst.st_dev, lst.st_ino)] = rel
                    stem, _ = os.path.splitext(fn)
                    stem_map.setdefault(stem, []).append(rel)
                    stem_map.setdefault(fn, []).append(rel)
                if apply_lock:
                    # 防止改变库外共享硬链接原件的权限！
                    if lst.st_nlink > 1:
                        sec_warnings.append(
                            f"安全告警：`{rel}` 存在多个硬链接（st_nlink={lst.st_nlink}），已跳过 chmod 0444 以防改动库外原件"
                        )
                        continue
                    try:
                        cur_mode = stat.S_IMODE(lst.st_mode)
                        if cur_mode != 0o444:
                            os.chmod(fp, 0o444)
                        new_mode = stat.S_IMODE(os.lstat(fp).st_mode)
                        if (new_mode & 0o222) != 0:
                            sec_warnings.append(f"锁定未生效：`{rel}` 仍保持可写权限 ({oct(new_mode)})")
                        else:
                            locked_count += 1
                    except OSError as exc:
                        sec_warnings.append(f"锁定失败：`{rel}` chmod 0444 被拒绝（{exc}）")

        sec_warnings.extend(walk_errs)

    return attachment_rels, stem_map, inode_map, locked_count, sec_warnings


def unlock_archive_target(root: str, target_arg: str) -> Tuple[int, List[str]]:
    """安全解锁指定的归档文件或子目录（恢复 0644 供人工修订错字/脱敏），拒绝越界、软链接与多硬链接文件。"""
    abs_root = os.path.realpath(root)
    cand = target_arg if os.path.isabs(target_arg) else os.path.join(root, target_arg)
    if os.path.islink(cand):
        raise OSError(f"拒绝解锁软链接：`{target_arg}`")
    real_cand = os.path.realpath(cand)
    allowed_dirs = (
        os.path.join(abs_root, "记录"),
        os.path.join(abs_root, "附件"),
        os.path.join(abs_root, "_待修复"),
    )
    if not any(real_cand == d or real_cand.startswith(d + os.sep) for d in allowed_dirs):
        raise OSError(f"仅允许解锁库内 `记录/`、`附件/` 或 `_待修复/` 下的路径：`{target_arg}`")
    if not os.path.exists(real_cand):
        raise FileNotFoundError(f"目标路径不存在：`{target_arg}`")

    unlocked = 0
    notes: List[str] = []
    if os.path.isfile(real_cand):
        lst = os.lstat(real_cand)
        if lst.st_nlink > 1:
            raise OSError(f"拒绝解锁多硬链接文件（st_nlink={lst.st_nlink}），以防改动库外共享原件：`{target_arg}`")
        os.chmod(real_cand, 0o644)
        unlocked += 1
        notes.append(os.path.relpath(real_cand, abs_root))
    elif os.path.isdir(real_cand):
        for dp, dns, fns in os.walk(real_cand, followlinks=False):
            dns[:] = [d for d in dns if not d.startswith(".") and not os.path.islink(os.path.join(dp, d))]
            for fn in sorted(fns):
                if fn.startswith("."):
                    continue
                fp = os.path.join(dp, fn)
                if os.path.islink(fp):
                    continue
                try:
                    if os.lstat(fp).st_nlink > 1:
                        continue
                except OSError:
                    continue
                os.chmod(fp, 0o644)
                unlocked += 1
                notes.append(os.path.relpath(fp, abs_root))
    return unlocked, notes


def parse_doc_datetime(date_str: str) -> Optional[dt.datetime]:
    s = (date_str or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        iso_s = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        parsed = dt.datetime.fromisoformat(iso_s)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed
    except ValueError:
        return None


def build_fts_database(target_db_path: str, docs: List[Dict[str, Any]]) -> int:
    """构建 FTS5 全文库：使用 `unicode61 tokenchars '-_.'` 让 `x-12` 与 `x_12` 在倒排索引层严格区分！"""
    if os.path.exists(target_db_path):
        os.unlink(target_db_path)

    domain_terms: List[str] = []
    for d in docs:
        if d.get("type") in common.VALID_DOC_TYPES:
            domain_terms.extend(d.get("tags") or [])
            domain_terms.extend(d.get("aliases") or [])
    if domain_terms:
        common.register_jieba_domain_words(domain_terms)

    fts_count = 0
    conn = sqlite3.connect(target_db_path)
    try:
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute(
            """
            CREATE TABLE docs_meta (
                path TEXT PRIMARY KEY,
                doc_type TEXT,
                date TEXT,
                title TEXT,
                bot TEXT,
                stance TEXT,
                effective_status TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE docs_fts USING fts5(
                path UNINDEXED,
                title_tok,
                core_tok,
                meta_tok,
                foil_tok,
                tokenize = 'unicode61 tokenchars ''-_.'''
            )
            """
        )

        for d in docs:
            dtype = d["type"]
            if dtype not in common.VALID_DOC_TYPES:
                continue
            sec = d["_sections"]
            alias_part = (" " + " ".join(d.get("aliases", []))) if d.get("aliases") else ""
            title_tok = common.tokenize_for_index(d["title"] + alias_part)

            if dtype == "Record":
                core_src = "\n".join(filter(None, [sec["verbatim"], sec.get("exchange_user", ""), sec["my_final"], sec["main_body"]]))
                meta_src = "\n".join(
                    filter(
                        None,
                        [
                            " ".join(d["tags"]),
                            d["bot"],
                            d["stance"],
                            d["event_time"],
                            sec["context"],
                            " ".join(sec["positive_anchors"]),
                        ],
                    )
                )
                foil_src = "\n".join(
                    filter(
                        None,
                        [
                            sec["target_foil"],
                            sec["ai_draft"],
                            sec["legacy_obs"],
                            sec.get("exchange_ai", ""),
                            " ".join(sec["foil_anchors"]),
                        ],
                    )
                )
            elif dtype == "Interpretation":
                core_src = sec["main_body"]
                # 防回音室（P0-6）：不再将证据链的链接锚文本塞入解读自身的 FTS 索引，仅索引自身正文、标签、范围与边界！
                meta_src = "\n".join(
                    filter(
                        None,
                        [
                            " ".join(d["tags"]),
                            " ".join(d["scope"]),
                            sec["falsifiable"],
                        ],
                    )
                )
                foil_src = "\n".join(
                    filter(None, [sec["target_foil"], sec["ai_draft"], " ".join(sec["foil_anchors"])])
                )
            else:
                core_src = sec["main_body"]
                meta_src = "\n".join(filter(None, [" ".join(d["tags"]), sec["context"]]))
                foil_src = ""

            conn.execute(
                "INSERT INTO docs_meta VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    d["path"],
                    dtype,
                    d["date"],
                    d["title"],
                    d["bot"],
                    d["stance"],
                    d["effective_status"],
                ),
            )
            conn.execute(
                "INSERT INTO docs_fts VALUES (?, ?, ?, ?, ?)",
                (
                    d["path"],
                    title_tok,
                    common.tokenize_for_index(core_src),
                    common.tokenize_for_index(meta_src),
                    common.tokenize_for_index(foil_src),
                ),
            )
            fts_count += 1

        conn.commit()
    finally:
        conn.close()
    return fts_count


def _detect_adj_cycles(adj: Dict[str, List[str]]) -> List[List[str]]:
    color: Dict[str, int] = {}
    cycles: List[List[str]] = []
    seen_cycle_sigs: Set[Tuple[str, ...]] = set()

    for start in sorted(adj.keys()):
        if color.get(start, 0) != 0:
            continue
        path_stack: List[str] = [start]
        path_pos: Dict[str, int] = {start: 0}
        color[start] = 1
        nbrs_start = [v for v in adj.get(start, []) if v in adj]
        frame_stack: List[Tuple[str, List[str], int]] = [(start, nbrs_start, 0)]

        while frame_stack:
            u, nbrs, idx = frame_stack[-1]
            if idx < len(nbrs):
                frame_stack[-1] = (u, nbrs, idx + 1)
                v = nbrs[idx]
                c = color.get(v, 0)
                if c == 1 and v in path_pos:
                    cyc = path_stack[path_pos[v] :]
                    min_i = min(range(len(cyc)), key=lambda i: cyc[i])
                    canon = tuple(cyc[min_i:] + cyc[:min_i])
                    if canon not in seen_cycle_sigs:
                        seen_cycle_sigs.add(canon)
                        cycles.append(list(canon))
                elif c == 0:
                    color[v] = 1
                    path_pos[v] = len(path_stack)
                    path_stack.append(v)
                    v_nbrs = [w for w in adj.get(v, []) if w in adj]
                    frame_stack.append((v, v_nbrs, 0))
            else:
                frame_stack.pop()
                path_stack.pop()
                path_pos.pop(u, None)
                color[u] = 2

    return cycles


def _detect_relation_cycles(doc_by_path: Dict[str, Dict[str, Any]], rel_key: str) -> List[List[str]]:
    adj = {
        p: [v for v in doc.get(rel_key, []) if v in doc_by_path]
        for p, doc in doc_by_path.items()
    }
    return _detect_adj_cycles(adj)


def _detect_supersedes_cycles(doc_by_path: Dict[str, Dict[str, Any]]) -> List[List[str]]:
    return _detect_relation_cycles(doc_by_path, "supersedes")


def _find_cyclic_nodes(adj: Dict[str, List[str]], self_loops: Optional[Set[str]] = None) -> Set[str]:
    """迭代版 Tarjan 强连通分量检测：识别任意 2+ 节点环（含弦环）及自环节点。"""
    cyclic: Set[str] = set(self_loops or ())
    for u, nbrs in adj.items():
        if u in nbrs:
            cyclic.add(u)

    index_counter = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()

    for start in sorted(adj.keys()):
        if start in indices:
            continue
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)
        dfs: List[Tuple[str, List[str], int]] = [(start, [v for v in adj.get(start, []) if v in adj], 0)]

        while dfs:
            u, nbrs, idx = dfs[-1]
            if idx < len(nbrs):
                dfs[-1] = (u, nbrs, idx + 1)
                v = nbrs[idx]
                if v not in indices:
                    indices[v] = lowlink[v] = index_counter
                    index_counter += 1
                    stack.append(v)
                    on_stack.add(v)
                    dfs.append((v, [w for w in adj.get(v, []) if w in adj], 0))
                elif v in on_stack and indices[v] < lowlink[u]:
                    lowlink[u] = indices[v]
            else:
                dfs.pop()
                if dfs:
                    parent = dfs[-1][0]
                    if lowlink[u] < lowlink[parent]:
                        lowlink[parent] = lowlink[u]
                if lowlink[u] == indices[u]:
                    scc: List[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.discard(w)
                        scc.append(w)
                        if w == u:
                            break
                    if len(scc) > 1:
                        cyclic.update(scc)
    return cyclic


def _verify_sqlite_vec_db(db_path: str) -> Tuple[bool, Optional[str], int]:
    try:
        conn = sqlite3.connect(db_path)
        try:
            chk = conn.execute("PRAGMA quick_check").fetchone()
            if not chk or chk[0] != "ok":
                return False, None, 0
            meta_rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            cnt = int(conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0])
            return True, meta_rows.get("model_signature"), cnt
        finally:
            conn.close()
    except sqlite3.Error:
        return False, None, 0


def _find_healthy_historical_vec_db(root: str, exclude_paths: Set[str]) -> Optional[str]:
    snaps_root = os.path.join(root, "_snapshots")
    if os.path.islink(snaps_root) or not os.path.isdir(snaps_root):
        return None
    candidates: List[Tuple[float, str]] = []
    for name in os.listdir(snaps_root):
        if not _MANAGED_GEN_RE.match(name):
            continue
        vpath = os.path.join(snaps_root, name, "_vec.db")
        if os.path.isfile(vpath) and not os.path.islink(vpath):
            rp = os.path.realpath(vpath)
            if rp in exclude_paths:
                continue
            try:
                candidates.append((os.path.getmtime(vpath), rp))
            except OSError:
                pass
    candidates.sort(reverse=True)
    for _, cand in candidates:
        ok, _, _ = _verify_sqlite_vec_db(cand)
        if ok:
            return cand
    return None


def _embed_in_batches(
    root: str,
    cfg: Dict[str, Any],
    items: List[Any],
    text_fn: Any,
    batch_size: int,
    timeout_sec: float,
    verified_digest: Optional[str],
    on_batch: Any,
) -> Optional[str]:
    """分批请求向量并在每批成功返回后回调 `on_batch(batch, vecs)`；任一批失败或 callback 返回错误原因时中止并返回原因。"""
    for i in range(0, len(items), batch_size):
        batch = items[i : i + batch_size]
        vecs, err_reason = common.request_embeddings_detailed(
            root=root,
            cfg=cfg,
            texts=[text_fn(item) for item in batch],
            timeout_sec=timeout_sec,
            bypass_circuit=True,
            verified_digest=verified_digest,
        )
        if vecs is None:
            return err_reason or "batch_failed"
        cb_err = on_batch(batch, vecs)
        if cb_err:
            return cb_err
    return None


def update_vectors_and_semantic_links(
    root: str,
    snap_vec_db_path: str,
    cfg: Dict[str, Any],
    docs: List[Dict[str, Any]],
    skip_network: bool = False,
) -> Tuple[int, int, str, bool, List[str]]:
    """安全更新向量库（保留函数名兼容现有测试桩）：
    - 校验复制过来的 `_vec.db` 是否整文件损坏：若损坏，隔离残件、优先尝试历史健康快照，否则新建空向量库绝不阻断 FTS 重建！
    - 探测并校验远端实际模型权重摘要（`/api/tags`），同标签换权重自动全量迁移绝不混用向量空间。
    """
    cur_snap_dir, _ = common.resolve_active_snapshot_dir(root)
    live_vec_db = os.path.join(cur_snap_dir, "_vec.db")
    if not os.path.isfile(live_vec_db):
        live_vec_db = os.path.join(root, "_vec.db")
    vec_warnings: List[str] = []
    has_live_vec = os.path.isfile(live_vec_db)

    model_name = str(cfg.get("embed_model") or "qwen3-embedding:4b").strip()
    ollama_url = str(cfg.get("ollama_url") or "").strip()

    verified_digest: Optional[str] = None
    dig_state = "unknown"
    digest_mismatch_err: Optional[str] = None
    if ollama_url and not skip_network:
        verified_digest, dig_state, dig_detail = common.fetch_ollama_model_digest_3state(
            root, cfg, timeout_sec=2.0, bypass_circuit=True, use_cache=False
        )
        if dig_state == "mismatch":
            digest_mismatch_err = dig_detail or "模型摘要校验失败"
            vec_warnings.append(digest_mismatch_err)

    cur_sig = common.compute_model_signature(cfg, verified_digest=verified_digest)
    base_sig = common.compute_base_model_signature(cfg)

    target_docs = [d for d in docs if d["type"] in common.EVOLVABLE_DOC_TYPES]
    doc_pos_texts: Dict[str, str] = {}
    doc_target_hashes: Dict[str, str] = {}
    for d in target_docs:
        pos_text = common.build_positive_embed_text(
            doc_type=d["type"],
            title=d["title"],
            tags=d["tags"],
            scope=d["scope"],
            bot=d["bot"],
            stance=d["stance"],
            sections=d["_sections"],
        )
        doc_pos_texts[d["path"]] = pos_text
        doc_target_hashes[d["path"]] = hashlib.sha256(f"{cur_sig}\n{pos_text}".encode("utf-8")).hexdigest()
        d["content_hash"] = doc_target_hashes[d["path"]]

    if has_live_vec:
        real_live_vec = os.path.realpath(live_vec_db)
        try:
            shutil.copy2(real_live_vec, snap_vec_db_path)
        except OSError as exc:
            common.safe_unlink(snap_vec_db_path)
            msg = f"复制旧向量缓存失败（已清理半截文件并保留原 _vec.db 未覆盖）：{exc}"
            vec_warnings.append(msg)
            ok_old, old_sig, old_cnt = _verify_sqlite_vec_db(real_live_vec)
            if ok_old and old_sig:
                for d in target_docs:
                    d["content_hash"] = hashlib.sha256(
                        f"{old_sig}\n{doc_pos_texts[d['path']]}".encode("utf-8")
                    ).hexdigest()
            return 0, old_cnt, msg, False, vec_warnings

        # 校验刚复制过来的 SQLite 文件是否整文件损坏（防止损坏的可选向量库阻断整个 FTS 重建！）
        ok_copied, _, _ = _verify_sqlite_vec_db(snap_vec_db_path)
        if not ok_copied:
            common.safe_unlink(snap_vec_db_path)
            hist_vec = _find_healthy_historical_vec_db(root, exclude_paths={real_live_vec})
            if hist_vec:
                try:
                    shutil.copy2(hist_vec, snap_vec_db_path)
                    vec_warnings.append("检测到原 `_vec.db` 整文件损坏，已隔离并自动恢复最近一份健康历史快照缓存")
                except OSError:
                    common.safe_unlink(snap_vec_db_path)
                    vec_warnings.append("检测到原 `_vec.db` 整文件损坏且历史缓存恢复失败，已隔离并新建干净空向量库（FTS 正常可用）")
            else:
                vec_warnings.append("检测到原 `_vec.db` 整文件损坏且无可用历史缓存，已隔离并新建干净空向量库（FTS 正常可用）")

    newly_embedded = 0
    vec_status_msg = "未配置远端算力机地址（本地缓存就绪）"

    conn = sqlite3.connect(snap_vec_db_path)
    try:
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vectors (
                path TEXT PRIMARY KEY,
                content_hash TEXT,
                dim INTEGER,
                vec BLOB,
                updated_at TEXT
            )
            """
        )

        meta_rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        prev_sig = meta_rows.get("model_signature")
        # 防止 /api/tags 短时超时（dig_state == "unknown"）把已有 @digest 剥离并误触发整库全量重算！
        if (
            prev_sig
            and dig_state == "unknown"
            and verified_digest is None
            and not digest_mismatch_err
            and common.strip_digest_from_signature(prev_sig) == base_sig
        ):
            cur_sig = prev_sig
            parts = prev_sig.split("::")
            if len(parts) == 3 and "@" in parts[1]:
                verified_digest = parts[1].split("@", 1)[1]
            for d in target_docs:
                doc_target_hashes[d["path"]] = hashlib.sha256(
                    f"{cur_sig}\n{doc_pos_texts[d['path']]}".encode("utf-8")
                ).hexdigest()
                d["content_hash"] = doc_target_hashes[d["path"]]
            if ollama_url and not skip_network:
                vec_warnings.append("远端 /api/tags 摘要暂不可用，已沿用现有向量签名增量更新（未触发全库重算）")

        sig_changed = bool(prev_sig and prev_sig != cur_sig)
        active_sig = prev_sig if (sig_changed and (skip_network or not ollama_url or digest_mismatch_err)) else (prev_sig or cur_sig)

        valid_paths = {d["path"] for d in target_docs}
        raw_existing_rows = conn.execute("SELECT path, content_hash, dim, vec FROM vectors").fetchall()

        existing_rows: Dict[str, Tuple[str, int, bytes]] = {}
        corrupt_paths: Set[str] = set()
        for p, chash, dim, blob in raw_existing_rows:
            if p not in valid_paths:
                conn.execute("DELETE FROM vectors WHERE path = ?", (p,))
                continue
            arr = common.safe_unpack_f32(blob, dim)
            if arr is None:
                corrupt_paths.add(p)
                continue
            existing_rows[p] = (chash, dim, blob)

        if corrupt_paths:
            vec_warnings.append(f"`_vec.db` 中检测到 {len(corrupt_paths)} 条损坏/零维向量行，已列入待重算列表")

        doc_prev_hashes = {
            d["path"]: hashlib.sha256(f"{active_sig}\n{doc_pos_texts[d['path']]}".encode("utf-8")).hexdigest()
            for d in target_docs
        }

        if not prev_sig:
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('model_signature', ?)", (cur_sig,))
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('model', ?)", (model_name,))

        batch_size, err_bs = common.parse_int_in_range(cfg, "build_embed_batch_size", 8, 1, 32)
        if err_bs:
            vec_warnings.append(err_bs)
        timeout_sec, err_bt = common.parse_positive_float(cfg, "build_embed_timeout_sec", 60.0)
        if err_bt:
            vec_warnings.append(err_bt)
        now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        migration_succeeded = False

        if digest_mismatch_err:
            vec_status_msg = f"模型摘要校验失败，已保留原向量库（{digest_mismatch_err}）"
        elif sig_changed:
            if ollama_url and not skip_network and not target_docs and not existing_rows:
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('model_signature', ?)", (cur_sig,))
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('model', ?)", (model_name,))
                active_sig = cur_sig
                migration_succeeded = True
                vec_status_msg = f"算力机在线（当前尚无记录需算向量，已切换至 {cur_sig}）"
            elif ollama_url and not skip_network and target_docs:
                staged_new: Dict[str, Tuple[str, int, bytes]] = {}

                def _on_mig_batch(batch_docs: List[Dict[str, Any]], vecs: List[List[float]]) -> Optional[str]:
                    for d_obj, v in zip(batch_docs, vecs):
                        staged_new[d_obj["path"]] = (
                            doc_target_hashes[d_obj["path"]],
                            len(v),
                            common.pack_f32(v),
                        )
                    return None

                migration_failed_reason = _embed_in_batches(
                    root, cfg, target_docs, lambda d: doc_pos_texts[d["path"]],
                    batch_size, timeout_sec, verified_digest, _on_mig_batch,
                )

                if migration_failed_reason is None and len(staged_new) == len(target_docs):
                    dims = {v[1] for v in staged_new.values()}
                    if len(dims) == 1:
                        actual_dim = next(iter(dims))
                        conn.execute("DELETE FROM vectors")
                        existing_rows.clear()
                        for p, (chash, dim, blob) in staged_new.items():
                            conn.execute(
                                "INSERT OR REPLACE INTO vectors VALUES (?, ?, ?, ?, ?)",
                                (p, chash, dim, blob, now_iso),
                            )
                            existing_rows[p] = (chash, dim, blob)
                        conn.execute("INSERT OR REPLACE INTO meta VALUES ('model_signature', ?)", (cur_sig,))
                        conn.execute("INSERT OR REPLACE INTO meta VALUES ('model', ?)", (model_name,))
                        conn.execute("INSERT OR REPLACE INTO meta VALUES ('actual_dim', ?)", (str(actual_dim),))
                        newly_embedded = len(staged_new)
                        active_sig = cur_sig
                        migration_succeeded = True
                        vec_status_msg = f"算力机在线（向量空间已完整迁移至 {cur_sig}，本次新增/更新 {newly_embedded} 条向量）"
                    else:
                        msg = f"向量迁移返回混维响应（{dims}），已中止切换并完整保留旧模型缓存"
                        vec_warnings.append(msg)
                        vec_status_msg = msg
                else:
                    if not staged_new:
                        msg = f"向量迁移未完成（本次 0 条迁移，原因：{migration_failed_reason}，建议检查算力机后重试），已中止切换并完整保留旧空间"
                    else:
                        msg = f"向量迁移部分失败（仅完成 {len(staged_new)}/{len(target_docs)} 条，原因：{migration_failed_reason}，建议重跑补全），已中止切换并完整保留旧空间"
                    vec_warnings.append(msg)
                    vec_status_msg = msg
            else:
                vec_status_msg = f"模型配置已改为 {cur_sig}，当前离线/跳过网络，已完整保留旧空间 ({prev_sig})"
        else:
            to_compute: List[Tuple[Dict[str, Any], str, str]] = []
            for d in target_docs:
                chash = doc_target_hashes[d["path"]]
                prev = existing_rows.get(d["path"])
                if prev is None or prev[0] != chash:
                    to_compute.append((d, doc_pos_texts[d["path"]], chash))

            if to_compute and ollama_url and not skip_network:
                dim_state: Dict[str, Optional[int]] = {
                    "expected": next((r[1] for r in existing_rows.values() if r[1] > 0), None)
                }

                def _on_inc_batch(batch: List[Tuple[Dict[str, Any], str, str]], vecs: List[List[float]]) -> Optional[str]:
                    nonlocal newly_embedded
                    batch_dim = len(vecs[0])
                    exp_dim = dim_state["expected"]
                    if exp_dim is not None and batch_dim != exp_dim:
                        return f"dim_mismatch({batch_dim}!={exp_dim})"
                    dim_state["expected"] = batch_dim
                    for (doc_obj, _, chash), v in zip(batch, vecs):
                        blob = common.pack_f32(v)
                        conn.execute(
                            "INSERT OR REPLACE INTO vectors VALUES (?, ?, ?, ?, ?)",
                            (doc_obj["path"], chash, len(v), blob, now_iso),
                        )
                        conn.execute("INSERT OR REPLACE INTO meta VALUES ('actual_dim', ?)", (str(len(v)),))
                        existing_rows[doc_obj["path"]] = (chash, len(v), blob)
                        newly_embedded += 1
                    return None

                failed_reason = _embed_in_batches(
                    root, cfg, to_compute, lambda item: item[1],
                    batch_size, timeout_sec, verified_digest, _on_inc_batch,
                )

                if failed_reason:
                    if newly_embedded == 0:
                        msg = f"算力机连接异常或返回无效向量（{failed_reason}，本次 0/{len(to_compute)} 向量，建议检查算力机后重跑补全）"
                    else:
                        msg = f"算力机连接异常或返回无效向量（{failed_reason}，仅完成 {newly_embedded}/{len(to_compute)} 条向量，建议重跑补全）"
                    vec_warnings.append(msg)
                    vec_status_msg = msg
                else:
                    vec_status_msg = f"算力机在线（本次新增/更新 {newly_embedded} 条向量）"
            elif not to_compute and ollama_url:
                vec_status_msg = "全部向量均为最新（无需重算）"
            elif skip_network:
                vec_status_msg = "已按参数跳过网络向量计算"

        conn.commit()
    finally:
        conn.close()

    effective_hashes = doc_target_hashes if (not sig_changed or migration_succeeded) else doc_prev_hashes
    for d in target_docs:
        d["content_hash"] = effective_hashes[d["path"]]

    return newly_embedded, len(existing_rows), vec_status_msg, True, vec_warnings


def _discover_active_project_progress_paths(abs_root: str) -> List[str]:
    vault_parent = os.path.dirname(abs_root)
    proj_root = os.path.join(vault_parent, "项目")
    if not os.path.isdir(proj_root) or os.path.islink(proj_root):
        return []
    found: List[Tuple[str, str]] = []
    for dp, dns, fns in os.walk(proj_root, followlinks=False):
        dns[:] = [d for d in dns if not d.startswith("_") and not d.startswith(".")]
        if "进度.md" in fns:
            fp = os.path.join(dp, "进度.md")
            rel = os.path.relpath(fp, proj_root).replace(os.sep, "/")
            found.append((rel, fp))
    # 确定性按相对路径排序，避免任意项目进度编辑打乱 _boot.md 静态前缀触发 Prompt Cache 失效
    found.sort(key=lambda x: x[0])
    return [fp for _, fp in found[:8]]


def _truncate_utf8_lines(text: str, max_bytes: int, note_line: str) -> str:
    if max_bytes <= 0:
        return ""
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) <= max_bytes:
        return text
    note_bytes = len(("\n" + note_line).encode("utf-8"))
    if note_bytes >= max_bytes:
        return common._clip_utf8(note_line, max_bytes)
    budget = max_bytes - note_bytes
    out_lines: List[str] = []
    used = 0
    for ln in text.split("\n"):
        ln_b = len((ln + "\n").encode("utf-8"))
        if used + ln_b > budget:
            if not out_lines:
                acc = common._clip_utf8(ln, budget)
                if acc:
                    out_lines.append(acc)
            break
        out_lines.append(ln)
        used += ln_b
    out_lines.append(note_line)
    return "\n".join(out_lines)


def _read_last_archived_date_hint(root: str) -> str:
    data = common.safe_read_json_dict(os.path.join(root, "_state", "archive_state.json"))
    return str(data.get("last_archived_logical_date") or "").strip() if data else ""


_HEALTH_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _count_pending_decisions(root: str) -> Optional[int]:
    """待他拍板数 = 提案台账中 `pending` 的提案 + 各项目 `进度.md`「待他拍板」节里的非空事项（与 governance.py check 同口径）。
    任何读取异常返回 None（健康行显示「?」），绝不让开机页渲染失败。"""
    try:
        import importlib.util as _ilu

        gov_fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "governance.py")
        spec = _ilu.spec_from_file_location("_gov_for_boot_health", gov_fp)
        if spec is None or spec.loader is None:
            return None
        gov = _ilu.module_from_spec(spec)
        spec.loader.exec_module(gov)
        proposals, _ = gov.load_proposals_with_errors(root)
        total = sum(1 for p in proposals if p.get("status") == "pending")
        proj_dir = os.path.join(os.path.dirname(os.path.abspath(root)), "项目")
        if os.path.isdir(proj_dir) and not os.path.islink(proj_dir):
            for dirpath, dirnames, filenames in os.walk(proj_dir, followlinks=False):
                dirnames[:] = [d for d in dirnames if not d.startswith("_") and not d.startswith(".")]
                if "进度.md" in filenames:
                    try:
                        txt = common.safe_read_regular_utf8(os.path.join(dirpath, "进度.md"))
                        total += len(gov._extract_blocker_lines(txt))
                    except Exception:
                        continue
        return total
    except Exception:
        return None


def _count_user_lines_in_raw_day(root: str, day: str) -> Optional[int]:
    """统计 `原始/<day>.jsonl` 中他本人的发言行数（`speaker` 缺省视为 `user`，兼容旧格式）。文件不存在返回 0，读失败返回 None。"""
    raw_fp = os.path.join(root, "原始", f"{day}.jsonl")
    if os.path.islink(raw_fp):
        return None
    if not os.path.isfile(raw_fp):
        return 0
    try:
        content = common.safe_read_regular_utf8(raw_fp)
    except Exception:
        return None
    n = 0
    for ln in content.split("\n"):
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict) and str(obj.get("speaker") or "user").strip().lower() == "user":
            n += 1
    return n


def render_boot_health_line(root: str, docs: List[Dict[str, Any]]) -> str:
    """开机桌面顶部健康行（例外 ①）：上次归档日期、待拍板数、上次归档那天「原话 N 句 → M 条记录」。
    - 只显示日期不显示「N 天前」：保证两次构建之间静态前缀字节稳定（Prompt Cache）；是否逾期由 Bot 按今天日期自己判断。
    - 归档流水线里构建发生在 `--finalize` 推进书签之前：若 `_state/current_batch.json` 存在且其 `batch_end_logical_date`
      晚于书签，则以本批末日为「上次归档」（正常流程构建成功后紧接着收尾；收尾失败会由 `archive_last_run` 告警与管家早报兜底）。
    """
    last_arch = _read_last_archived_date_hint(root)
    bdata = common.safe_read_json_dict(os.path.join(root, "_state", "current_batch.json"))
    if bdata:
        b_end = str(bdata.get("batch_end_logical_date") or "").strip()
        if _HEALTH_DATE_RE.match(b_end) and (not last_arch or b_end > last_arch):
            last_arch = b_end
    if last_arch and not _HEALTH_DATE_RE.match(last_arch):
        last_arch = ""

    parts: List[str] = [f"上次归档 `{last_arch}`" if last_arch else "上次归档：尚无"]

    pending_n = _count_pending_decisions(root)
    parts.append(f"待你拍板 {pending_n if pending_n is not None else '?'} 项")

    if last_arch:
        n_user = _count_user_lines_in_raw_day(root, last_arch)
        m_rec = 0
        for d in docs:
            if d.get("type") != "Record" or d.get("effective_status") == "superseded":
                continue
            src_s = str(d.get("source") or "")
            m_src = _RAW_SRC_DAY_RE.search(src_s)
            matched_day = m_src.group(1) if m_src else str(d.get("date") or "")[:10]
            if matched_day == last_arch:
                m_rec += 1
        parts.append(f"{last_arch} 原话 {n_user if n_user is not None else '?'} 句 → {m_rec} 条记录")

    last_run = common.safe_read_json_dict(os.path.join(root, "_state", "archive_last_run.json"))
    if last_run and str(last_run.get("status") or "").strip().lower() == "failed":
        stage = common.sanitize_single_line(str(last_run.get("stage") or "未知阶段"))[:20]
        parts.append(f"⚠️ 归档流程上次失败（{stage}），详见管家早报")

    return "> 🩺 **健康状态**：" + "｜".join(parts)


def render_boot_markdown(
    root: str,
    docs: List[Dict[str, Any]],
    warnings: List[str],
    recent_hours: int = 72,
    preferred_scopes: Optional[List[str]] = None,
    max_bytes: int = 6144,
    max_interps: int = 20,
    now_dt: Optional[dt.datetime] = None,
) -> str:
    abs_root = os.path.abspath(root)
    doc_by_path = {d["path"]: d for d in docs}
    now_ref = now_dt or dt.datetime.now()
    last_arch_hint = _read_last_archived_date_hint(root)

    records = [d for d in docs if d["type"] == "Record" and d["effective_status"] != "superseded"]
    records.sort(key=lambda d: (d["date"], d["path"]), reverse=True)

    interps_all = [
        d
        for d in docs
        if d["type"] == "Interpretation" and d["effective_status"] not in ("superseded", "stale_superseded")
    ]
    interps_all.sort(key=lambda d: (d["date"], d["path"]), reverse=True)
    if preferred_scopes and "通用" not in preferred_scopes:
        pset = set(preferred_scopes)
        interps_all.sort(
            key=lambda d: 0 if (not d["scope"] or pset.intersection(d["scope"]) or "通用" in d["scope"]) else 1
        )

    active_projects = _discover_active_project_progress_paths(abs_root)

    ctx_path = os.path.join(root, "现场.md")
    raw_ctx_body = ""
    if os.path.isfile(ctx_path):
        try:
            _, parsed_ctx = common.parse_markdown_doc(common.safe_read_regular_utf8(ctx_path))
            raw_ctx_body = parsed_ctx.strip() or "（现场文件为空）"
        except (OSError, UnicodeDecodeError) as exc:
            raw_ctx_body = f"（读取 `现场.md` 失败：{exc}）"
    else:
        raw_ctx_body = "（尚未创建 `现场.md`）"

    hot_reserve = min(common.HOT_MIN_RESERVE, max(0, max_bytes // 2))
    try:
        health_line = render_boot_health_line(root, docs)
    except Exception as exc:  # 健康行异常绝不阻断开机页
        health_line = f"> 🩺 **健康状态**：读取失败（{common.sanitize_single_line(str(exc))[:60]}）"

    def _assemble(
        interp_cap: int,
        rec_cap: int,
        excerpt_len: int,
        hot_cap: Optional[int],
        ctx_budget: int,
        proj_cap: int,
        compact_mode: int = 0,
    ) -> Tuple[str, int, str]:
        if compact_mode >= 2:
            lines: List[str] = [
                "# 个人上下文库 · 开机桌面（`_boot.md`）",
                "",
                health_line,
                f"> 库根目录：`{abs_root}`",
            ]
        else:
            lines = [
                "# 个人上下文库 · 开机桌面（`_boot.md`）",
                "",
                health_line,
                f"> 库根目录：`{abs_root}`",
                f"> 混合检索：`python3 {os.path.join(abs_root, '工具/search.py')} \"查询词或问题\"`",
                f"> 实时暂存：`python3 {os.path.join(abs_root, '工具/note.py')} \"原话或事项\" --bot 当前bot名 --dedupe`",
            ]
        if not records and compact_mode < 2:
            if last_arch_hint:
                lines.append(
                    f"> 🌱 **冷启动状态**：当前库内尚无已归档正式 `记录/`（上次归档书签：`{last_arch_hint}`；新增对话或便签将在下次清晨归档入库）。"
                )
            else:
                lines.append("> 🌱 **冷启动状态**：当前库内尚无已归档正式 `记录/`（首次睡眠期归档将于清晨 `06:30` 运行）。")
        lines.append("")

        lines.append("# 一、 现场（客观词典与跨线提醒）")
        lines.append("")
        ctx_display = _truncate_utf8_lines(
            raw_ctx_body,
            ctx_budget,
            f"…（`现场.md` 内容较长已截断以控制桌面体积，完整版见 `{ctx_path}`）",
        )
        if ctx_display:
            lines.append(ctx_display)

        if active_projects and (proj_cap > 0 or compact_mode == 0):
            lines.append("")
            lines.append("## 活跃项目进度索引（详情直接读各项目文件，不混入个人记忆）")
            shown_projs = active_projects[: max(0, proj_cap)]
            for pfp in shown_projs:
                rel_proj = os.path.relpath(pfp, os.path.dirname(abs_root))
                lines.append(f"- `{rel_proj}` （`{pfp}`）")
            if len(active_projects) > len(shown_projs):
                lines.append(f"- …（另有 {len(active_projects) - len(shown_projs)} 个项目进度见 `{os.path.join(os.path.dirname(abs_root), '项目')}`）")
        lines.append("")

        total_interps = len(interps_all)
        shown_interps = interps_all[: max(0, interp_cap)]
        lines.append("# 二、 有效解读目录（先看规律边界，冲突时一律以原记录为准）")
        lines.append("")
        if not interps_all:
            lines.append("（当前暂无有效 `解读/`；随着原话记录积累，将由清晨 `归档` Bot 提炼）")
        else:
            if total_interps > len(shown_interps) and compact_mode == 0:
                lines.append(
                    f"> 共 {total_interps} 条有效解读，此处仅展示最新 {len(shown_interps)} 条；其余请用 `search.py` 或查看 `{os.path.join(abs_root, '_index.txt')}`。"
                )
            for it in shown_interps:
                scope_prefix = f"[{','.join(it['scope'])}] " if it["scope"] else ""
                all_refiners = common.resolve_reachable_refiners(it["path"], doc_by_path)
                badges_it: List[str] = []
                se_val = it.get("stale_evidence")
                if se_val == "partial":
                    badges_it.append("`[⚠️ 部分证据已作废，待复核]`")
                elif se_val == "refined_superseded":
                    badges_it.append("`[⚠️ 所补充基线已作废，待复核]`")
                elif se_val == "mixed_refined_superseded":
                    badges_it.append("`[⚠️ 部分补充基线已作废，待复核]`")
                if all_refiners:
                    ref_tags = [
                        rp + ("(已作废)" if doc_by_path.get(rp, {}).get("effective_status") == "superseded" else "")
                        for rp in all_refiners
                    ]
                    badges_it.append(f"`[📌 有补充边界 -> {','.join(ref_tags)}]`")
                badge_str = (" " + " ".join(badges_it)) if badges_it else ""
                exc = common.sanitize_single_line(it["excerpt"])[:excerpt_len]
                exc_part = f" — {exc}" if exc else ""
                lines.append(
                    f"- **{scope_prefix}{common.sanitize_single_line(it['title'])}**{badge_str}{exc_part} （`{os.path.join(abs_root, it['path'])}`）"
                )
        lines.append("")

        lines.append(f"# 三、 近期原始记录脉搏（最近 {recent_hours} 小时 / 真实当前时间基准）")
        lines.append("")
        cutoff_dt = now_ref - dt.timedelta(hours=recent_hours)
        recent_recs = []
        for r in records:
            rdt = parse_doc_datetime(r["date"])
            if rdt is not None and rdt >= cutoff_dt:
                recent_recs.append(r)

        if not records:
            lines.append("（当前库内暂无历史 `记录/`；检索未命中时请换词重搜或如实告知尚无记录）")
        else:
            if recent_recs:
                shown_recs = recent_recs[: max(0, rec_cap)]
            elif rec_cap > 0:
                lines.append(f"> 近 {recent_hours} 小时内无新增归档记录；以下展示更早的最近 {min(len(records), min(5, rec_cap))} 条记录：")
                shown_recs = records[: min(5, rec_cap)]
            else:
                if compact_mode == 0:
                    lines.append(f"> 近 {recent_hours} 小时内无新增归档记录（完整历史见 `_index.txt`）。")
                shown_recs = []
            for r in shown_recs:
                stance_tag = f"[{r['stance']}] " if r.get("stance") else ""
                bot_tag = f"({r['bot']}) " if r.get("bot") else ""
                exc = common.sanitize_single_line(r["excerpt"])[:excerpt_len]
                exc_part = f"：{exc}" if exc else ""
                lines.append(
                    f"- `{r['date']}` {bot_tag}{stance_tag}**{common.sanitize_single_line(r['title'])}**{exc_part} （`{os.path.join(abs_root, r['path'])}`）"
                )
        lines.append("")

        # 无论哪一档压缩，有健康体检告警时绝不静默丢弃！
        if warnings:
            lines.append(f"# ⚠️ 库健康体检提示（共 {len(warnings)} 项）" if len(warnings) > 5 else "# ⚠️ 库健康体检提示")
            lines.append("")
            if excerpt_len >= 40:
                for w in warnings[:5]:
                    lines.append(f"- {common.sanitize_single_line(w)[:140]}")
                if len(warnings) > 5:
                    lines.append(f"- …（另有 {len(warnings) - 5} 项告警未展开，详见构建输出或 `_待修复/`）")
            else:
                first_w = common.sanitize_single_line(warnings[0])[:80]
                lines.append(f"- 共 {len(warnings)} 项体检告警（首条：{first_w}；详情见构建输出或 `_待修复/`）")
            lines.append("")

        prefix_str = "\n".join(lines) + "\n"
        prefix_bytes = len(prefix_str.encode("utf-8"))
        rem_hot_bytes = max(0, max_bytes - prefix_bytes)
        hot_block = common.render_hot_buffer_block(root, max_items=hot_cap, max_bytes=rem_hot_bytes).rstrip("\n")
        full_doc = prefix_str + hot_block + "\n"
        if len(full_doc.encode("utf-8")) > max_bytes:
            adj_hot = max(0, max_bytes - prefix_bytes - 1)
            hot_block = common.render_hot_buffer_block(root, max_items=hot_cap, max_bytes=adj_hot).rstrip("\n")
            full_doc = prefix_str + hot_block + "\n"
        return full_doc, prefix_bytes, prefix_str

    eff_max_interps = max(1, int(max_interps))
    tiers = (
        (eff_max_interps, 12, 110, None, 2400, 8, 0),
        (min(eff_max_interps, 15), 8, 70, 12, 1800, 6, 0),
        (min(eff_max_interps, 10), 5, 40, 6, 1200, 4, 0),
        (min(eff_max_interps, 5), 3, 0, 3, 600, 2, 0),
        (2, 2, 0, 1, 300, 1, 0),
        (0, 0, 0, 1, 160, 0, 0),
    )
    fallback_tiers = (
        (0, 0, 0, 1, 0, 0, 1),
        (0, 0, 0, 1, 0, 0, 2),
    )
    last_prefix_str = ""
    for icap, rcap, elen, hcap, cbud, pcap, cmode in tiers + fallback_tiers:
        candidate, pbytes, pstr = _assemble(icap, rcap, elen, hcap, cbud, pcap, compact_mode=cmode)
        last_prefix_str = pstr
        if pbytes <= max_bytes - hot_reserve and len(candidate.encode("utf-8")) <= max_bytes:
            return candidate

    for icap, rcap, elen, hcap, cbud, pcap, cmode in fallback_tiers:
        candidate, _, pstr = _assemble(icap, rcap, elen, hcap, cbud, pcap, compact_mode=cmode)
        last_prefix_str = pstr
        if len(candidate.encode("utf-8")) <= max_bytes:
            return candidate

    trimmed_prefix = _truncate_utf8_lines(
        last_prefix_str.rstrip("\n"),
        max(0, max_bytes - hot_reserve),
        "…（静态前缀已按预算截断）",
    )
    prefix_final = (trimmed_prefix + "\n\n") if trimmed_prefix else ""
    rem_final = max(0, max_bytes - len(prefix_final.encode("utf-8")))
    hot_final = common.render_hot_buffer_block(root, max_items=1, max_bytes=rem_final)
    res_doc = prefix_final + hot_final
    if len(res_doc.encode("utf-8")) > max_bytes:
        adj = max(0, max_bytes - len(prefix_final.encode("utf-8")))
        res_doc = common._clip_utf8(prefix_final, max(0, max_bytes - adj)) + common.render_hot_buffer_block(
            root, max_items=1, max_bytes=adj
        )
        if len(res_doc.encode("utf-8")) > max_bytes:
            res_doc = common._clip_utf8(res_doc, max_bytes)
    return res_doc


def _load_managed_snapshots(snaps_root: str) -> Set[str]:
    manifest = os.path.join(snaps_root, ".managed.json")
    if not os.path.isfile(manifest) or os.path.islink(manifest):
        return set()
    try:
        data = json.loads(common.safe_read_regular_utf8(manifest))
        if isinstance(data, list):
            return {x for x in data if isinstance(x, str) and _MANAGED_GEN_RE.match(x)}
    except Exception:
        pass
    return set()


def _save_managed_snapshots(snaps_root: str, names: Set[str]) -> None:
    manifest = os.path.join(snaps_root, ".managed.json")
    common.atomic_write_text(manifest, json.dumps(sorted(names), ensure_ascii=False))


def _prune_old_snapshots(snaps_root: str, abs_root: str, keep_names: Set[str]) -> List[str]:
    """只清理经本工具登记、位于库内且无活跃读者的旧快照；删除失败时保留登记并告警，绝不永久遗漏！"""
    prune_warnings: List[str] = []
    if os.path.islink(snaps_root) or not os.path.isdir(snaps_root):
        return prune_warnings
    real_snaps = os.path.realpath(snaps_root)
    if real_snaps != os.path.join(abs_root, "_snapshots"):
        return prune_warnings

    managed = _load_managed_snapshots(snaps_root)
    managed |= keep_names

    candidates: List[Tuple[float, str, str]] = []
    for name in sorted(list(managed)):
        if name in keep_names or not _MANAGED_GEN_RE.match(name):
            continue
        full = os.path.join(snaps_root, name)
        if not os.path.lexists(full):
            managed.discard(name)
            continue
        if os.path.islink(full) or not os.path.isdir(full):
            continue
        real_full = os.path.realpath(full)
        if not real_full.startswith(real_snaps + os.sep):
            continue
        try:
            candidates.append((os.path.getmtime(full), name, full))
        except OSError:
            pass

    candidates.sort(reverse=True)
    # 只保留 current + 最近 1 代历史快照（共 2 代），大幅降低 _vec.db 多代体积占用
    for _, name, old_dir in candidates[1:]:
        rlock = os.path.join(old_dir, ".reader.lock")
        try:
            with common.acquire_lock_nofollow(rlock, mode=common.LOCK_EX | common.LOCK_NB):
                rm_errs: List[str] = []

                def _on_rm_err(func: Any, p: str, exc_info: Any) -> None:
                    rm_errs.append(f"{p}: {exc_info[1]}")

                shutil.rmtree(old_dir, onerror=_on_rm_err)
                if not os.path.exists(old_dir):
                    managed.discard(name)
                else:
                    prune_warnings.append(
                        f"旧快照清理失败（已保留登记待下次重试）：`{name}`（{'; '.join(rm_errs[:2])}）"
                    )
        except BlockingIOError:
            continue
        except OSError as exc:
            prune_warnings.append(f"旧快照锁定清理失败（已保留登记）：`{name}`（{exc}）")

    # 额外清理因崩溃遗留、不在 managed 清单中、超过 24 小时且无活跃读锁的孤儿 gen_* 目录（P1-8）
    now_ts = time.time()
    try:
        all_snap_entries = sorted(os.listdir(snaps_root))
    except OSError:
        all_snap_entries = []
    for entry_name in all_snap_entries:
        if entry_name in managed or entry_name in keep_names or not _MANAGED_GEN_RE.match(entry_name):
            continue
        orphan_dir = os.path.join(snaps_root, entry_name)
        if os.path.islink(orphan_dir) or not os.path.isdir(orphan_dir):
            continue
        if not os.path.realpath(orphan_dir).startswith(real_snaps + os.sep):
            continue
        try:
            if (now_ts - os.path.getmtime(orphan_dir)) < 86400:
                continue
            rlock = os.path.join(orphan_dir, ".reader.lock")
            with common.acquire_lock_nofollow(rlock, mode=common.LOCK_EX | common.LOCK_NB):
                shutil.rmtree(orphan_dir, ignore_errors=True)
        except (BlockingIOError, OSError):
            pass

    _save_managed_snapshots(snaps_root, managed)
    return prune_warnings


def _count_jsonl_formal_docs(fp: str) -> int:
    cnt = 0
    for ln in common.safe_read_regular_utf8(fp).split("\n"):
        s = ln.strip()
        if not s:
            continue
        row = json.loads(s)
        if not isinstance(row, dict):
            raise ValueError("JSONL 行不是对象")
        if row.get("type") in common.EVOLVABLE_DOC_TYPES:
            cnt += 1
    return cnt


def _count_previous_formal_docs(root: str) -> Tuple[int, Optional[str]]:
    """统计上一代正式文档篇数；若现行 `_index.jsonl` 损坏则返回错误并从历史快照/`_state/build_ok.json` 兜底，防止防清零熔断失效。"""
    corrupt_err: Optional[str] = None
    best_cnt = 0
    active_snap_dir, _ = common.resolve_active_snapshot_dir(root)
    idx_candidates = [
        os.path.join(active_snap_dir, "_index.jsonl"),
        os.path.join(root, "_snapshots", "current", "_index.jsonl"),
        os.path.join(root, "_index.jsonl"),
    ]
    seen_real: Set[str] = set()
    for p in idx_candidates:
        rp = os.path.realpath(p)
        if rp in seen_real:
            continue
        seen_real.add(rp)
        if os.path.isfile(rp):
            try:
                return _count_jsonl_formal_docs(rp), None
            except Exception as exc:
                corrupt_err = f"上一代索引 `_index.jsonl` 损坏或不可解析（{exc}）"

    # 多源兜底：读 _state/build_ok.json 与历史 gen_* 快照
    rec = common.safe_read_json_dict(os.path.join(root, "_state", "build_ok.json"))
    if rec and isinstance(rec.get("formal_count"), int):
        best_cnt = max(best_cnt, rec["formal_count"])

    snaps_root = os.path.join(root, "_snapshots")
    if os.path.isdir(snaps_root) and not os.path.islink(snaps_root):
        try:
            for name in sorted(os.listdir(snaps_root), reverse=True):
                if not _MANAGED_GEN_RE.match(name):
                    continue
                rp = os.path.realpath(os.path.join(snaps_root, name, "_index.jsonl"))
                if rp in seen_real or not os.path.isfile(rp):
                    continue
                try:
                    best_cnt = max(best_cnt, _count_jsonl_formal_docs(rp))
                except Exception:
                    continue
        except OSError:
            pass

    return best_cnt, corrupt_err


def _quarantine_bad_archive_file(root: str, abs_fp: str, rel: str) -> Optional[str]:
    q_dir = os.path.join(root, "_待修复")
    os.makedirs(q_dir, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    flat_name = rel.replace("/", "__")
    dst = os.path.join(q_dir, f"{ts}-{flat_name}")
    idx = 1
    while os.path.lexists(dst):
        dst = os.path.join(q_dir, f"{ts}-{idx:02d}-{flat_name}")
        idx += 1
    os.replace(abs_fp, dst)
    try:
        if os.lstat(dst).st_nlink <= 1:
            os.chmod(dst, 0o644)
    except OSError:
        pass
    return os.path.relpath(dst, root).replace(os.sep, "/")


def _aborted_result(err: str, **extra: Any) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "status": "aborted",
        "indexed_total": 0,
        "fts_docs": 0,
        "newly_embedded": 0,
        "cached_vectors": 0,
        "vec_status": err,
        "locked_files": 0,
        "quarantined_files": [],
        "scan_errors": [err],
        "warnings": [err],
        "synced_orca_bots": [],
    }
    res.update(extra)
    return res


def run_build(
    root: str,
    apply_lock: bool = True,
    skip_vec_network: bool = False,
    force_orca_sync: bool = False,
    dry_run: bool = False,
    isolate_bad_docs: bool = True,
    allow_empty_reset: bool = False,
) -> Dict[str, Any]:
    root = os.path.abspath(root)
    if os.path.islink(root) or not os.path.isdir(root):
        return _aborted_result(f"库根目录不存在、不可读或为软链接（拒绝盲目新建空库）：`{root}`")

    if dry_run:
        build_lock_path = os.path.join(root, ".build.lock")
        lock_cm: Any = contextlib.nullcontext()
        if os.path.lexists(build_lock_path):
            try:
                lock_cm = common.acquire_lock_nofollow(
                    build_lock_path,
                    mode=common.LOCK_SH,
                    timeout_sec=30.0,
                    create=False,
                )
            except FileNotFoundError:
                lock_cm = contextlib.nullcontext()
            except (OSError, TimeoutError) as exc:
                return _aborted_result(f"dry-run 加锁 `.build.lock` 失败：{exc}")
        try:
            with lock_cm:
                return _run_build_locked(
                    root=root,
                    apply_lock=False,
                    skip_vec_network=True,
                    force_orca_sync=False,
                    dry_run=True,
                    isolate_bad_docs=False,
                    allow_empty_reset=allow_empty_reset,
                )
        except (OSError, TimeoutError) as exc:
            return _aborted_result(f"dry-run 加锁 `.build.lock` 失败：{exc}")

    cfg_pre = common.load_config(root)
    lock_to_key = "build_lock_timeout_sec" if "build_lock_timeout_sec" in cfg_pre else "lock_timeout_sec"
    build_lock_timeout, _ = common.parse_positive_float(cfg_pre, lock_to_key, 60.0)
    build_lock_path = os.path.join(root, ".build.lock")
    try:
        with common.acquire_lock_nofollow(build_lock_path, mode=common.LOCK_EX, timeout_sec=build_lock_timeout):
            res = _run_build_locked(
                root=root,
                apply_lock=apply_lock,
                skip_vec_network=skip_vec_network,
                force_orca_sync=force_orca_sync,
                dry_run=False,
                isolate_bad_docs=isolate_bad_docs,
                allow_empty_reset=allow_empty_reset,
            )
    except Exception as exc:
        err = f"构建过程异常中止：{exc}"
        common.record_archive_run(root, "build", "failed", err)
        return _aborted_result(err)

    if res.get("status") == "aborted":
        detail = "; ".join(res.get("scan_errors") or [res.get("vec_status") or "build aborted"])[:500]
        common.record_archive_run(
            root,
            "build",
            "failed",
            detail,
            extra={"missing_core_dirs": bool(res.get("missing_core_dirs"))},
        )
    elif res.get("status") == "ok":
        common.record_archive_run(
            root,
            "build",
            "ok",
            f"indexed={res.get('indexed_total', 0)}, vec_status={res.get('vec_embed_status', 'unknown')}",
            extra={"vec_embed_status": res.get("vec_embed_status", "unknown")},
        )
    return res


def _run_build_locked(
    root: str,
    apply_lock: bool,
    skip_vec_network: bool,
    force_orca_sync: bool,
    dry_run: bool = False,
    isolate_bad_docs: bool = True,
    allow_empty_reset: bool = False,
) -> Dict[str, Any]:
    build_started_ts = time.time()
    cfg, cfg_load_warns = common.load_config_with_warnings(root)
    abs_root = os.path.realpath(root)

    # 发布前集中校验关键配置，绝不让无效 boot_recent_hours 等配置把构建打成半成品
    config_warnings: List[str] = list(cfg_load_warns)
    recent_hours, err_rh = common.parse_int_in_range(cfg, "boot_recent_hours", 72, 1, 8760)
    if err_rh:
        config_warnings.append(err_rh)
    boot_max_bytes, err_bb = common.parse_int_in_range(cfg, "boot_max_bytes", 6144, 1024, 65536)
    if err_bb:
        config_warnings.append(err_bb)
    boot_max_interps, err_bi = common.parse_int_in_range(cfg, "boot_max_interps", 20, 1, 200)
    if err_bi:
        config_warnings.append(err_bi)
    index_txt_max_entries, err_ite = common.parse_int_in_range(cfg, "index_txt_max_entries", 300, 10, 5000)
    if err_ite:
        config_warnings.append(err_ite)
    index_txt_max_bytes, err_itb = common.parse_int_in_range(cfg, "index_txt_max_bytes", 122880, 4096, 1048576)
    if err_itb:
        config_warnings.append(err_itb)
    tags_txt_max_entries, err_tte = common.parse_int_in_range(cfg, "tags_txt_max_entries", 100, 10, 5000)
    if err_tte:
        config_warnings.append(err_tte)

    snaps_root = os.path.join(root, "_snapshots")
    if os.path.islink(snaps_root):
        return _aborted_result("安全告警：`_snapshots` 为软链接，已中止构建以防删除或写入库外目录")

    # 先强制检查核心归档源目录（记录/、解读/）是否存在且非软链 -> 列入致命 scan_errors，绝不对空目录/错父目录发布空索引！
    scan_errors: List[str] = []
    missing_core_dirs = False
    pending_quarantine: List[Tuple[str, str, str]] = []
    for arch_dir in sorted(ARCHIVE_TOP_DIRS):
        ad_path = os.path.join(root, arch_dir)
        if os.path.islink(ad_path):
            scan_errors.append(f"归档源不可用：顶层 `{arch_dir}/` 为软链接，已中止发布以防清空索引与旧向量")
        elif not os.path.lexists(ad_path):
            missing_core_dirs = True
            scan_errors.append(f"归档源不可用：核心目录 `{arch_dir}/` 缺失（可能传错路径或空目录），拒绝发布空索引")
        elif not os.path.isdir(ad_path):
            scan_errors.append(f"归档源不可用：`{arch_dir}` 不是有效目录")

    attachment_rels, stem_map, inode_map, _, sec_warnings = collect_attachments_and_lock(root, apply_lock=False)

    raw_docs: List[Dict[str, Any]] = []
    known_rel_paths: Set[str] = set(attachment_rels)

    def _on_scan_walk_err(exc: OSError) -> None:
        scan_errors.append(f"目录遍历失败：{exc}")

    def _record_doc_issue(fp_arg: str, rel_arg: str, msg_arg: str, can_quarantine: bool = True) -> None:
        if can_quarantine and isolate_bad_docs and not dry_run:
            pending_quarantine.append((fp_arg, rel_arg, msg_arg))
        else:
            scan_errors.append(msg_arg)

    if not scan_errors:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_on_scan_walk_err, followlinks=False):
            rel_dir = os.path.relpath(dirpath, root)
            top = "" if rel_dir == "." else rel_dir.split(os.sep)[0]
            if top in SKIP_SCAN_TOP:
                dirnames[:] = []
                continue

            safe_dirs = []
            for d in dirnames:
                if d in SKIP_SCAN_TOP or d.startswith("."):
                    continue
                full_sub = os.path.join(dirpath, d)
                rel_sub = os.path.relpath(full_sub, root).replace(os.sep, "/")
                if os.path.islink(full_sub):
                    if top in ARCHIVE_TOP_DIRS or d in ARCHIVE_TOP_DIRS:
                        scan_errors.append(f"归档源不可用：目录 `{rel_sub}` 为软链接，已中止发布")
                    else:
                        sec_warnings.append(f"安全告警：忽略软链接目录 `{rel_sub}`")
                    continue
                safe_dirs.append(d)
            dirnames[:] = safe_dirs

            for fn in sorted(filenames):
                if not fn.endswith(".md") or fn.startswith("_") or fn.startswith("."):
                    continue
                fp = os.path.join(dirpath, fn)
                rel = os.path.relpath(fp, root).replace(os.sep, "/")
                in_archive = top in ARCHIVE_TOP_DIRS
                if os.path.islink(fp):
                    if in_archive:
                        scan_errors.append(f"归档源不可用：归档文件 `{rel}` 为软链接")
                    else:
                        sec_warnings.append(f"安全告警：忽略软链接文件 `{rel}`")
                    continue
                real_fp = os.path.realpath(fp)
                if not real_fp.startswith(abs_root + os.sep):
                    continue

                try:
                    raw_text = common.safe_read_regular_utf8(fp)
                    st_fp = os.lstat(fp)
                except UnicodeDecodeError as exc:
                    _record_doc_issue(fp, rel, f"档案 UTF-8 解码失败 `{rel}`：{exc}", can_quarantine=in_archive)
                    continue
                except OSError as exc:
                    scan_errors.append(f"档案读取/类型/权限失败 `{rel}`：{exc}")
                    continue

                fm, body = common.parse_markdown_doc(raw_text)
                if not fm or not fm.get("type"):
                    msg = f"归档元数据损坏或缺少 Frontmatter/type：`{rel}`"
                    if in_archive:
                        _record_doc_issue(fp, rel, msg)
                    else:
                        sec_warnings.append(f"跳过无 Frontmatter 文档：`{rel}`")
                    continue

                doc_type = str(fm["type"]).strip()
                if doc_type not in common.VALID_DOC_TYPES:
                    if in_archive:
                        _record_doc_issue(fp, rel, f"归档包含无法识别的文档类型 `{doc_type}`：`{rel}`")
                    else:
                        sec_warnings.append(f"无法识别的文档类型 `{doc_type}`：`{rel}`")
                    continue

                sections = common.parse_structured_sections(doc_type, body)

                # 按《写入.md》在发布和上锁前拦截空记录 / 仅含注释的空解读！
                if in_archive and doc_type == "Record":
                    vis_verb = common.strip_html_comments_preserving_code(sections["verbatim"])
                    vis_final = common.strip_html_comments_preserving_code(sections["my_final"])
                    vis_ctx = common.strip_html_comments_preserving_code(sections["context"])
                    vis_foil = common.strip_html_comments_preserving_code(sections["target_foil"])
                    vis_draft = common.strip_html_comments_preserving_code(sections["ai_draft"])
                    vis_main = common.strip_html_comments_preserving_code(sections["main_body"])
                    vis_ev = common.strip_html_comments_preserving_code(sections["evidence_sec"])
                    vis_kx = common.strip_html_comments_preserving_code(
                        "\n".join(filter(None, [sections.get("exchange_user", ""), sections.get("exchange_ai", "")]))
                    )
                    has_any_visible = bool(vis_verb or vis_final or vis_ctx or vis_foil or vis_draft or vis_main or vis_ev or vis_kx)
                    has_title_or_date = bool(str(fm.get("date", "")).strip() or str(fm.get("title", "")).strip())
                    if not has_any_visible or (not has_title_or_date and not (vis_verb or vis_final or vis_main)):
                        _record_doc_issue(
                            fp,
                            rel,
                            f"空记录/缺必填字段告警：`{rel}` 缺少可见正文（原话、定稿或正文）或必填元数据",
                        )
                        continue
                elif in_archive and doc_type == "Interpretation":
                    vis_body = common.strip_html_comments_preserving_code(sections["main_body"])
                    vis_ev = common.strip_html_comments_preserving_code(sections["evidence_sec"])
                    if not vis_body and not vis_ev:
                        _record_doc_issue(fp, rel, f"空解读告警：`{rel}` 缺少可见正文")
                        continue

                known_rel_paths.add(rel)
                inode_map[(st_fp.st_dev, st_fp.st_ino)] = rel
                stem = fn[:-3]
                stem_map.setdefault(stem, []).append(rel)
                stem_map.setdefault(fn, []).append(rel)

                raw_src_field = fm.get("source", "")
                if isinstance(raw_src_field, list):
                    src_ref_str = ",".join(str(x).strip() for x in raw_src_field if str(x).strip())
                else:
                    src_ref_str = str(raw_src_field or "").strip()

                raw_docs.append(
                    {
                        "path": rel,
                        "type": doc_type,
                        "date": str(fm.get("date", "")).strip(),
                        "event_time": str(fm.get("event_time", "")).strip(),
                        "title": str(fm.get("title") or stem).strip(),
                        "aliases": list(fm.get("aliases", [])),
                        "tags": list(fm.get("tags", [])),
                        "scope": list(fm.get("scope", [])),
                        "bot": str(fm.get("bot", "")).strip(),
                        "stance": str(fm.get("stance", "")).strip(),
                        "source": src_ref_str,
                        "speaker": str(fm.get("speaker", "")).strip(),
                        "excerpt": common.extract_excerpt(doc_type, sections),
                        "content_hash": "",
                        "_raw_links": list(sections["positive_links"]),
                        "_raw_evidence_links": list(sections["evidence_links"]),
                        "_raw_supersedes": list(fm.get("supersedes", [])),
                        "_raw_refines": list(fm.get("refines", [])),
                        "_sections": sections,
                    }
                )

    prev_formal_count, corrupt_prev_err = _count_previous_formal_docs(root)
    cur_formal_count = sum(1 for d in raw_docs if d["type"] in common.EVOLVABLE_DOC_TYPES)
    if corrupt_prev_err:
        if cur_formal_count == 0 and not allow_empty_reset:
            scan_errors.append(
                f"防清零熔断：{corrupt_prev_err}，且本次扫描有效正式文档为 0 篇，拒绝覆盖旧快照（若确需置空请传 --allow-empty-reset）"
            )
        else:
            sec_warnings.append(f"{corrupt_prev_err}（本次扫描到 {cur_formal_count} 篇有效正式文档，已继续自愈重建）")

    meltdown_msg = ""
    if not scan_errors and prev_formal_count > 0 and cur_formal_count == 0 and not allow_empty_reset:
        meltdown_msg = (
            f"防清零熔断：上一代索引含 {prev_formal_count} 篇正式记录/解读，本次有效扫描为 0 篇（待隔离坏档 {len(pending_quarantine)} 篇），"
            "已中止切换快照并完整保留旧索引（若确需置空请传 --allow-empty-reset）"
        )
    elif (
        not scan_errors
        and prev_formal_count >= 5
        and len(pending_quarantine) > 0
        and cur_formal_count < prev_formal_count * 0.5
        and not allow_empty_reset
    ):
        meltdown_msg = (
            f"防半毁熔断：上一代索引含 {prev_formal_count} 篇正式记录/解读，本次有效扫描骤降至 {cur_formal_count} 篇"
            f"（待隔离 {len(pending_quarantine)} 篇，跌破 50% 阈值），已中止发布与隔离以防批量误删（确需强制请传 --allow-empty-reset）"
        )
    if meltdown_msg:
        scan_errors.append(meltdown_msg)
        scan_errors.extend(q_reason for _, _, q_reason in pending_quarantine)

    if scan_errors:
        return _aborted_result(
            "扫描阶段出现归档源不可用/防清零熔断/预检错误，已中止发布与上锁并保留原索引与旧向量缓存",
            missing_core_dirs=missing_core_dirs,
            indexed_total=len(raw_docs),
            scan_errors=scan_errors,
            warnings=config_warnings + sec_warnings + scan_errors,
        )

    quarantined_files: List[str] = []
    if pending_quarantine and not dry_run:
        for q_fp, q_rel, q_reason in pending_quarantine:
            try:
                q_dst = _quarantine_bad_archive_file(root, q_fp, q_rel)
                if q_dst:
                    quarantined_files.append(q_dst)
                    sec_warnings.append(f"单篇坏档已隔离至 `{q_dst}`（其余文档照常构建）：{q_reason}")
            except OSError as exc:
                sec_warnings.append(f"隔离坏档 `{q_rel}` 移动失败（已跳过不入索引）：{exc} | {q_reason}")

    doc_by_path: Dict[str, Dict[str, Any]] = {d["path"]: d for d in raw_docs}
    warnings: List[str] = list(config_warnings) + list(sec_warnings)

    for d in raw_docs:
        d["links_out"] = []
        d["links_in"] = []
        d["supersedes"] = []
        d["superseded_by"] = []
        d["refines"] = []
        d["refined_by"] = []

    for d in raw_docs:
        src = d["path"]
        seen_out: Set[str] = set()
        for raw_target in d["_raw_links"]:
            # 正文里的普通 Markdown 相对链接 `[原件](old.md)` 不启用跨目录裸名查找；显式 `[[old]]` 才允许
            resolved, ref_status, amb_cands = common.resolve_doc_reference_detailed(
                raw_target,
                src,
                root,
                known_rel_paths,
                stem_map,
                allow_bare_lookup=False,
                inode_map=inode_map,
            )
            if ref_status == "external_ok":
                continue
            if ref_status == "ambiguous":
                warnings.append(
                    f"歧义双链提示：`{src}` 的链接 `{raw_target}` 同时匹配多篇同名文件（{', '.join(amb_cands)}），请补充相对目录路径"
                )
                continue
            if resolved is None:
                warnings.append(f"断链提示：`{src}` 指向了不存在的目标 `{raw_target}`")
                continue
            if resolved != src and resolved not in seen_out:
                seen_out.add(resolved)
                d["links_out"].append(resolved)
                if resolved in doc_by_path and src not in doc_by_path[resolved]["links_in"]:
                    doc_by_path[resolved]["links_in"].append(src)

        for rel_field, rev_field, label in (
            ("_raw_supersedes", "superseded_by", "supersedes"),
            ("_raw_refines", "refined_by", "refines"),
        ):
            if not d[rel_field]:
                continue
            if d["type"] not in common.EVOLVABLE_DOC_TYPES:
                warnings.append(
                    f"演进越界告警：`{src}`（type={d['type']}）不是正式记录或解读，已忽略其 `{label}` 声明"
                )
                continue

            out_key = "supersedes" if label == "supersedes" else "refines"
            for raw_ref in d[rel_field]:
                resolved, ref_status, amb_cands = common.resolve_doc_reference_detailed(
                    raw_ref,
                    src,
                    root,
                    known_rel_paths,
                    stem_map,
                    allow_bare_lookup=True,
                    inode_map=inode_map,
                )
                if ref_status == "ambiguous":
                    warnings.append(
                        f"歧义演进引用：`{src}` 的 `{label}` 指向重名目标 `{raw_ref}`（{', '.join(amb_cands)}），请补充相对路径"
                    )
                    continue
                if resolved is None or resolved not in doc_by_path:
                    warnings.append(f"演进引用缺失：`{src}` 的 `{label}` 指向了不存在的 `{raw_ref}`")
                    continue
                if doc_by_path[resolved]["type"] not in common.EVOLVABLE_DOC_TYPES:
                    warnings.append(
                        f"演进越界告警：`{src}` 的 `{label}` 指向非正式档案 `{resolved}`（type={doc_by_path[resolved]['type']}），已忽略"
                    )
                    continue
                if resolved == src:
                    continue
                if resolved not in d[out_key]:
                    d[out_key].append(resolved)
                if src not in doc_by_path[resolved][rev_field]:
                    doc_by_path[resolved][rev_field].append(src)

    for cyc in _detect_supersedes_cycles(doc_by_path):
        warnings.append(f"循环取代告警：检测到取代闭环 {' -> '.join(cyc + [cyc[0]])}")
    for rcyc in _detect_relation_cycles(doc_by_path, "refines"):
        warnings.append(f"循环补充边界告警：检测到 refines 闭环 {' -> '.join(rcyc + [rcyc[0]])}")

    # 第一遍先定所有文档自身演进状态（Record 与 Interpretation）
    for d in raw_docs:
        d["stale_evidence"] = ""
        if d["superseded_by"]:
            d["effective_status"] = "superseded"
        elif d["refined_by"]:
            d["effective_status"] = "refined"
        else:
            d["effective_status"] = "active"

    # 若特例补充（refines）所指向的基线存在已作废（全部或部分），标为 refined_superseded / mixed_refined_superseded 并提示复核
    refines_warned: Set[Tuple[str, str]] = set()

    def _apply_refines_staleness(doc: Dict[str, Any]) -> bool:
        if (
            doc["type"] not in common.EVOLVABLE_DOC_TYPES
            or doc["effective_status"] in ("superseded", "stale_superseded")
            or not doc["refines"]
        ):
            return False
        dead_bases = [
            bp
            for bp in doc["refines"]
            if bp in doc_by_path and doc_by_path[bp]["effective_status"] in ("superseded", "stale_superseded")
        ]
        if not dead_bases:
            return False
        changed_ref = False
        if len(dead_bases) == len(doc["refines"]):
            if doc["stale_evidence"] not in ("refined_superseded", "partial", "all"):
                doc["stale_evidence"] = "refined_superseded"
                changed_ref = True
            wkey = (doc["path"], "refined_superseded")
            if wkey not in refines_warned:
                refines_warned.add(wkey)
                warnings.append(
                    f"特例基线已作废：`{doc['path']}` 的 `refines` 所补充的基线（{', '.join(dead_bases)}）已被新决定取代，请复核该特例是否仍适用"
                )
        else:
            if doc["stale_evidence"] not in ("refined_superseded", "partial", "all"):
                if doc["stale_evidence"] != "mixed_refined_superseded":
                    doc["stale_evidence"] = "mixed_refined_superseded"
                    changed_ref = True
            wkey = (doc["path"], "mixed_refined_superseded")
            if wkey not in refines_warned:
                refines_warned.add(wkey)
                warnings.append(
                    f"部分特例基线已作废：`{doc['path']}` 的 `refines` 中部分基线（{', '.join(dead_bases)}）已被新决定取代，请复核该特例是否仍适用"
                )
        return changed_ref

    for d in raw_docs:
        _apply_refines_staleness(d)

    # 检测跨记录重复原话与缺 source 溯源身份证（P1-11）及半完成批次重跑重复提炼（P1-6）
    enforce_source_warn = os.path.isdir(os.path.join(root, "原始")) or bool(cfg.get("require_record_source", False))
    prev_records_done = _load_records_done(root) if not dry_run else {"days": {}}
    prev_days_map = prev_records_done.get("days") if isinstance(prev_records_done.get("days"), dict) else {}
    verbatim_seen: Dict[str, str] = {}
    for d in raw_docs:
        if d["type"] == "Record" and d["effective_status"] != "superseded":
            if enforce_source_warn and not d.get("source"):
                warnings.append(
                    f"记录缺少 `source` 溯源字段：`{d['path']}` 未声明原话出处（如 `原始/YYYY-MM-DD.jsonl#<id>` 或 `暂存/<文件名>`）"
                )
            v_norm = common.sanitize_single_line(d["_sections"].get("verbatim") or "")
            if len(v_norm) >= 16:
                if v_norm in verbatim_seen:
                    warnings.append(
                        f"重复原话提示：`{d['path']}` 与 `{verbatim_seen[v_norm]}` 包含完全相同的原话段落，请核查是否跨 Bot 重复入账"
                    )
                else:
                    verbatim_seen[v_norm] = d["path"]

                src_str = str(d.get("source") or "")
                m_day = _RAW_SRC_DAY_RE.search(src_str)
                if m_day and not d["refines"] and not d["supersedes"]:
                    day_key = m_day.group(1)
                    day_rec = prev_days_map.get(day_key)
                    if isinstance(day_rec, dict):
                        prev_paths = [
                            p for p in (day_rec.get("record_paths") or [])
                            if isinstance(p, str) and os.path.isfile(os.path.join(root, p))
                        ]
                        prev_vhashes = set(day_rec.get("verbatim_hashes") or [])
                        v_hash = hashlib.sha256(v_norm.encode("utf-8")).hexdigest()
                        if prev_paths and d["path"] not in prev_paths and v_hash in prev_vhashes:
                            warnings.append(
                                f"补跑重复提炼告警：`{d['path']}` 的原话内容与逻辑日 {day_key} 已有记录"
                                f"（{', '.join(prev_paths[:3])}）重复，请勿对已提炼逻辑日重复入库"
                            )

    # 第二遍校验解读必填结构并收集证据图（同时纳入 Record 与二级 Interpretation 边，防二级解读环路洗白）
    interp_ev_map: Dict[str, List[str]] = {}
    self_ev_loops: Set[str] = set()
    for d in raw_docs:
        if d["type"] == "Interpretation":
            sec = d["_sections"]
            if not sec["has_falsifiable_heading"]:
                warnings.append(f"解读缺少必填收尾：`{d['path']}` 未包含 `# 可能被推翻的地方`")
            elif not sec["falsifiable_visible"].strip():
                warnings.append(f"解读边界为空：`{d['path']}` 的 `# 可能被推翻的地方` 只有标题或占位注释，缺少可见正文")
            elif not sec["falsifiable_at_end"]:
                warnings.append(f"解读结构提示：`{d['path']}` 的 `# 可能被推翻的地方` 未位于文档末尾")

            ev_all_paths: List[str] = []
            ev_record_paths: List[str] = []
            for raw_ev in d["_raw_evidence_links"]:
                ev_res, ev_st, _ = common.resolve_doc_reference_detailed(
                    raw_ev,
                    d["path"],
                    root,
                    known_rel_paths,
                    stem_map,
                    allow_bare_lookup=False,
                    inode_map=inode_map,
                )
                if ev_st == "internal" and ev_res == d["path"]:
                    if d["path"] not in self_ev_loops:
                        self_ev_loops.add(d["path"])
                        warnings.append(f"循环证据链告警：解读 `{d['path']}` 的 `# 证据链` 引用了自身")
                    continue
                if (
                    ev_st == "internal"
                    and ev_res in doc_by_path
                    and doc_by_path[ev_res]["type"] in common.EVOLVABLE_DOC_TYPES
                ):
                    if ev_res not in ev_all_paths:
                        ev_all_paths.append(ev_res)
                    if doc_by_path[ev_res]["type"] == "Record" and ev_res not in ev_record_paths:
                        ev_record_paths.append(ev_res)

            interp_ev_map[d["path"]] = ev_all_paths
            if not ev_all_paths and d["path"] not in self_ev_loops:
                warnings.append(f"无证据链告警：解读 `{d['path']}` 在 `# 证据链` 中未链接任何有效 `记录/` 原文")
            elif ev_all_paths and not ev_record_paths:
                warnings.append(
                    f"间接证据告警：解读 `{d['path']}` 仅引用二级解读（{', '.join(ev_all_paths)}），未直链 `记录/` 一手原话，请补充一手证据"
                )

    for cyc in _detect_adj_cycles(interp_ev_map):
        warnings.append(f"循环证据链告警：检测到证据链闭环 {' -> '.join(cyc + [cyc[0]])}")

    # 基于现行有效 Record 计算最小不动点可达集；凡处于证据闭环（含自环/弦环）且无非环现行 Record 支撑的解读直接降级为失效！
    interp_docs = [d for d in raw_docs if d["type"] == "Interpretation"]
    cyclic_ev_nodes = _find_cyclic_nodes(interp_ev_map, self_ev_loops)
    grounded_live: Set[str] = {
        p for p, doc in doc_by_path.items()
        if doc["type"] == "Record" and doc["effective_status"] != "superseded"
    }
    for _ in range(max(1, len(interp_docs) + 1)):
        added = False
        for d in interp_docs:
            dp = d["path"]
            if dp in grounded_live or d["effective_status"] == "superseded":
                continue
            if any(ep in grounded_live for ep in (interp_ev_map.get(dp) or [])):
                grounded_live.add(dp)
                added = True
        if not added:
            break

    cycle_broken_paths: Set[str] = set()
    for d in interp_docs:
        dp = d["path"]
        if d["effective_status"] != "superseded" and dp in cyclic_ev_nodes and dp not in grounded_live:
            d["stale_evidence"] = "all"
            d["effective_status"] = "stale_superseded"
            cycle_broken_paths.add(dp)

    def _classify_interp_evidence(ev_paths: List[str]) -> Tuple[List[str], List[str]]:
        dead_ev = [
            p
            for p in ev_paths
            if doc_by_path[p]["effective_status"] in ("superseded", "stale_superseded")
        ]
        partial_ev = [
            p
            for p in ev_paths
            if p not in dead_ev
            and doc_by_path[p].get("stale_evidence") in ("partial", "refined_superseded", "mixed_refined_superseded")
        ]
        return dead_ev, partial_ev

    # 不动点传播：将 Record -> Interpretation -> 二级 Interpretation 的作废/部分作废沿证据链及 refines 完整传递
    for _ in range(max(1, len(interp_docs) + 2)):
        changed = False
        for d in interp_docs:
            if _apply_refines_staleness(d):
                changed = True
            if d["effective_status"] == "superseded":
                continue
            ev_paths = interp_ev_map.get(d["path"]) or []
            if not ev_paths:
                continue
            dead_ev, partial_ev = _classify_interp_evidence(ev_paths)
            if len(dead_ev) == len(ev_paths):
                if d["effective_status"] != "stale_superseded" or d["stale_evidence"] != "all":
                    d["stale_evidence"] = "all"
                    d["effective_status"] = "stale_superseded"
                    changed = True
            elif dead_ev or partial_ev:
                if d["stale_evidence"] != "partial":
                    d["stale_evidence"] = "partial"
                    changed = True
        if not changed:
            break

    for d in interp_docs:
        if d["effective_status"] == "superseded":
            continue
        if d["path"] in cycle_broken_paths:
            warnings.append(
                f"循环证据链失效：解读 `{d['path']}` 处于证据链闭环且无有效现行 `记录/` 支撑，该解读已自动标为失效待重写"
            )
            continue
        ev_paths = interp_ev_map.get(d["path"]) or []
        if not ev_paths:
            continue
        dead_ev, partial_ev = _classify_interp_evidence(ev_paths)
        if d["effective_status"] == "stale_superseded":
            warnings.append(
                f"证据链已全部作废：解读 `{d['path']}` 所引证据（{', '.join(dead_ev)}）均已被取代或失效，该解读已自动标为失效待重写"
            )
        elif (dead_ev or partial_ev) and d["stale_evidence"] == "partial":
            affected = dead_ev + partial_ev
            warnings.append(
                f"部分证据已作废：解读 `{d['path']}` 引用的证据（{', '.join(affected)}）已被新决定取代或部分失效，请复核结论边界"
            )

    raw_docs.sort(key=lambda r: (r["date"], r["path"]))

    if dry_run:
        return {
            "status": "ok",
            "dry_run": True,
            "indexed_total": len(raw_docs),
            "fts_docs": len([d for d in raw_docs if d["type"] in common.VALID_DOC_TYPES]),
            "newly_embedded": 0,
            "cached_vectors": 0,
            "vec_status": "dry-run 预检通过（未修改索引、快照、锁或 Orca 开机页）",
            "locked_files": 0,
            "quarantined_files": [],
            "scan_errors": [],
            "warnings": warnings,
            "synced_orca_bots": [],
        }

    os.makedirs(snaps_root, exist_ok=True)
    gen_name = f"gen_{time.time_ns()}_{os.getpid()}"
    gen_dir = os.path.join(snaps_root, gen_name)
    os.makedirs(gen_dir, exist_ok=True)
    os.close(
        os.open(
            os.path.join(gen_dir, ".reader.lock"),
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    )

    snap_fts = os.path.join(gen_dir, "_fts.db")
    snap_vec = os.path.join(gen_dir, "_vec.db")
    snap_jsonl = os.path.join(gen_dir, "_index.jsonl")

    fts_count = build_fts_database(snap_fts, raw_docs)

    prev_snap_dir, _ = common.resolve_active_snapshot_dir(root)
    prev_vec_path = os.path.join(prev_snap_dir, "_vec.db")
    if not os.path.isfile(prev_vec_path):
        prev_vec_path = os.path.join(root, "_vec.db")
    has_live_vec = os.path.isfile(prev_vec_path)
    newly_embedded, total_vecs, vec_msg, vec_ready_in_snap, vec_warnings = update_vectors_and_semantic_links(
        root=root,
        snap_vec_db_path=snap_vec,
        cfg=cfg,
        docs=raw_docs,
        skip_network=skip_vec_network,
    )
    warnings.extend(vec_warnings)

    # 若原有健康向量库在复制与全部回退途径上均失败 -> 中止切换 current 并清理临时 gen_dir，绝不留下悬空链接或让旧库被轮转删掉！
    if not vec_ready_in_snap and has_live_vec:
        real_old_vec = os.path.realpath(prev_vec_path)
        ok_old, _, _ = _verify_sqlite_vec_db(real_old_vec)
        if ok_old:
            common.safe_unlink(snap_vec)
            try:
                os.link(real_old_vec, snap_vec)
                vec_ready_in_snap = True
            except OSError:
                try:
                    shutil.copy2(real_old_vec, snap_vec)
                    ok_fb, _, _ = _verify_sqlite_vec_db(snap_vec)
                    if ok_fb:
                        vec_ready_in_snap = True
                    else:
                        common.safe_unlink(snap_vec)
                except OSError:
                    common.safe_unlink(snap_vec)

        if not vec_ready_in_snap:
            shutil.rmtree(gen_dir, ignore_errors=True)
            abort_err = "向量缓存复制与回退均失败，为防丢失原健康向量库或产生悬空链接，已中止切换快照并保留旧版 current"
            warnings.append(abort_err)
            return _aborted_result(
                abort_err,
                indexed_total=len(raw_docs),
                cached_vectors=total_vecs,
                warnings=warnings,
            )

    jsonl_lines: List[str] = []
    txt_lines: List[str] = []
    tag_counter: Counter[str] = Counter()

    for d in raw_docs:
        if d["type"] in common.EVOLVABLE_DOC_TYPES:
            for t in d["tags"]:
                tag_counter[t] += 1

        public_row = {
            "path": d["path"],
            "type": d["type"],
            "effective_status": d["effective_status"],
            "stale_evidence": d.get("stale_evidence", ""),
            "date": d["date"],
            "event_time": d["event_time"],
            "title": d["title"],
            "tags": d["tags"],
            "scope": d["scope"],
            "bot": d["bot"],
            "stance": d["stance"],
            "source": d.get("source", ""),
            "speaker": d.get("speaker", ""),
            "excerpt": d["excerpt"],
            "content_hash": d["content_hash"],
            "links_out": d["links_out"],
            "links_in": d["links_in"],
            "supersedes": d["supersedes"],
            "superseded_by": d["superseded_by"],
            "refines": d["refines"],
            "refined_by": d["refined_by"],
        }
        # 转义 U+2028 / U+2029，既保持合法 JSON 又确保单行 JSONL 永不被任何解析器错切
        line_json = (
            json.dumps(public_row, ensure_ascii=False, allow_nan=False)
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        jsonl_lines.append(line_json)

        status_badge = ""
        se_val = d.get("stale_evidence", "")
        if d["effective_status"] == "superseded":
            status_badge = f"[已作废->{','.join(d['superseded_by'])}] "
        elif d["effective_status"] == "stale_superseded":
            status_badge = "[证据已全部作废·失效] "
        elif se_val == "partial":
            status_badge = "[部分证据已作废·待复核] "
        elif se_val == "refined_superseded":
            status_badge = "[所补充基线已作废·待复核] "
        elif se_val == "mixed_refined_superseded":
            status_badge = "[部分补充基线已作废·待复核] "
        elif d["effective_status"] == "refined":
            status_badge = f"[有补充边界->{','.join(d['refined_by'])}] "
        elif d["stance"]:
            status_badge = f"[{d['stance']}] "

        txt_lines.append(
            "{} | {}{} | {} | {} | {} | {}".format(
                d["date"] or "—",
                status_badge,
                common.sanitize_single_line(d["title"]),
                common.sanitize_single_line(",".join(d["tags"])),
                common.sanitize_single_line(d["bot"] or (",".join(d["scope"]) if d["scope"] else "—")),
                common.sanitize_single_line(d["excerpt"]),
                d["path"],
            )
        )

    common.atomic_write_text(snap_jsonl, ("\n".join(jsonl_lines) + "\n") if jsonl_lines else "")

    managed = _load_managed_snapshots(snaps_root)
    managed.add(gen_name)
    _save_managed_snapshots(snaps_root, managed)

    # 先写完导航产物再原子切换 current 软链，杜绝「索引已发布但后置写失败导致进程 exit 1」的竞态（P1-12），并限制文件体积（P2-2）
    kept_txt = txt_lines[-index_txt_max_entries:] if len(txt_lines) > index_txt_max_entries else list(txt_lines)
    idx_header_line = ""
    if len(kept_txt) < len(txt_lines) or sum(len((x + "\n").encode("utf-8")) for x in kept_txt) > index_txt_max_bytes:
        budget = max(512, index_txt_max_bytes - 180)
        acc_rev: List[str] = []
        used_b = 0
        for ln in reversed(kept_txt):
            lb = len((ln + "\n").encode("utf-8"))
            if acc_rev and used_b + lb > budget:
                break
            acc_rev.append(ln)
            used_b += lb
        kept_txt = list(reversed(acc_rev))
        if len(kept_txt) < len(txt_lines):
            idx_header_line = (
                f"# 共 {len(txt_lines)} 篇档案，已截断仅保留最新 {len(kept_txt)} 篇"
                "（完整检索请用 search.py 或查看 _index.jsonl）"
            )
    index_txt_body = (
        ((idx_header_line + "\n") if idx_header_line else "") + "\n".join(kept_txt) + "\n"
        if kept_txt else ""
    )
    common.atomic_write_text(os.path.join(root, "_index.txt"), index_txt_body)

    tag_lines = ["# 库内已有标签频次表（写入新记录时优先复用近义标签，不强求受限）"]
    if tag_counter:
        sorted_tags = sorted(tag_counter.items(), key=lambda kv: (-kv[1], kv[0]))
        shown_tags = sorted_tags[:tags_txt_max_entries]
        for tag, cnt in shown_tags:
            tag_lines.append(f"{tag}\t{cnt}")
        if len(sorted_tags) > len(shown_tags):
            tag_lines.append(f"# …（共 {len(sorted_tags)} 个标签，已截断仅展示高频前 {len(shown_tags)} 个）")
    else:
        tag_lines.append("# （当前暂无标签）")
    common.atomic_write_text(os.path.join(root, "_tags.txt"), "\n".join(tag_lines) + "\n")

    common.publish_snapshot_pointers(root, snaps_root, gen_name, vec_ready_in_snap)

    vec_embed_status = _classify_vec_embed_status(
        vec_msg,
        vec_warnings,
        skip_vec_network,
        str(cfg.get("ollama_url") or ""),
    )
    cur_batch_id = ""
    cur_batch_seq: Optional[int] = None
    cur_batch_end: Optional[str] = None
    cur_batch_days: List[str] = []
    bdata = common.safe_read_json_dict(os.path.join(root, "_state", "current_batch.json"))
    if bdata:
        cur_batch_id = str(bdata.get("batch_id") or "")
        if isinstance(bdata.get("batch_seq"), int) and not isinstance(bdata.get("batch_seq"), bool):
            cur_batch_seq = bdata["batch_seq"]
        if bdata.get("batch_end_logical_date"):
            cur_batch_end = str(bdata["batch_end_logical_date"])
        if isinstance(bdata.get("batch_logical_dates"), list):
            cur_batch_days = [str(x).strip() for x in bdata["batch_logical_dates"] if str(x).strip()]

    source_max_mtime = _compute_source_max_mtime(root)

    def _ensure_state_dir() -> str:
        sdir = os.path.join(root, "_state")
        if os.path.islink(sdir):
            raise OSError("`_state/` 为软链接，拒绝写入状态文件")
        os.makedirs(sdir, exist_ok=True)
        return sdir

    # 写入正式构建成功凭证 `_state/build_ok.json`，供 `dump-day.py --finalize` 与防清零熔断核验新鲜度（P0-2 / P0-3 / P1-3）
    try:
        state_dir = _ensure_state_dir()
        receipt: Dict[str, Any] = {
            "build_id": gen_name,
            "batch_id": cur_batch_id,
            "batch_seq": cur_batch_seq,
            "batch_end_logical_date": cur_batch_end,
            "build_started_ts": build_started_ts,
            "completed_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "completed_ts": time.time(),
            "source_max_mtime": source_max_mtime,
            "indexed_total": len(raw_docs),
            "formal_count": cur_formal_count,
            "record_count": sum(1 for d in raw_docs if d["type"] == "Record"),
            "interp_count": sum(1 for d in raw_docs if d["type"] == "Interpretation"),
            "vec_newly_embedded": newly_embedded,
            "vec_total": total_vecs,
            "vec_embed_status": vec_embed_status,
            "quarantined_files": quarantined_files,
        }
        common.atomic_write_text(
            os.path.join(state_dir, "build_ok.json"),
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        )
    except Exception as exc:
        warnings.append(f"写入构建成功凭证 `_state/build_ok.json` 失败（索引已发布）：{exc}")

    # 更新 `_state/records_done.json` 幂等台账（P1-6）
    try:
        state_dir = _ensure_state_dir()
        rd_data = _load_records_done(root)
        rd_days: Dict[str, Any] = dict(rd_data.get("days") or {})
        raw_dir = os.path.join(root, "原始")
        tracked_days: Set[str] = set(cur_batch_days)
        if os.path.isdir(raw_dir) and not os.path.islink(raw_dir):
            for fn in os.listdir(raw_dir):
                if fn.endswith(".jsonl") and len(fn) == 16 and re.match(r"^\d{4}-\d{2}-\d{2}\.jsonl$", fn):
                    tracked_days.add(fn[:-6])

        for day_str in sorted(tracked_days):
            raw_fp = os.path.join(raw_dir, f"{day_str}.jsonl")
            raw_sha256, raw_msg_ids = common.compute_raw_day_fingerprint(raw_fp)
            day_rec_paths: List[str] = []
            day_src_refs: List[str] = []
            day_vhashes: List[str] = []
            for d in raw_docs:
                if d["type"] != "Record" or d["effective_status"] == "superseded":
                    continue
                src_s = str(d.get("source") or "")
                m_src = _RAW_SRC_DAY_RE.search(src_s)
                matched_day = m_src.group(1) if m_src else str(d.get("date") or "")[:10]
                if matched_day == day_str:
                    day_rec_paths.append(d["path"])
                    if src_s:
                        day_src_refs.append(src_s)
                    v_norm = common.sanitize_single_line(d["_sections"].get("verbatim") or "")
                    if len(v_norm) >= 16:
                        day_vhashes.append(hashlib.sha256(v_norm.encode("utf-8")).hexdigest())
            prev_day = rd_days.get(day_str) if isinstance(rd_days.get(day_str), dict) else {}
            keep_finalized = bool(
                prev_day.get("finalized") is True
                and raw_sha256
                and prev_day.get("raw_sha256") == raw_sha256
            )
            rd_days[day_str] = {
                "raw_sha256": raw_sha256,
                "raw_message_ids": raw_msg_ids,
                "record_paths": sorted(set(day_rec_paths)),
                "source_refs": sorted(set(day_src_refs)),
                "verbatim_hashes": sorted(set(day_vhashes)),
                "batch_id": cur_batch_id,
                "build_id": gen_name,
                "finalized": keep_finalized,
            }

        # 仅保留最近 30 个逻辑日防止无限膨胀
        if len(rd_days) > 30:
            for old_k in sorted(rd_days.keys())[:-30]:
                rd_days.pop(old_k, None)
        rd_payload = {
            "version": 1,
            "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "days": {k: rd_days[k] for k in sorted(rd_days.keys())},
        }
        common.atomic_write_text(
            os.path.join(state_dir, "records_done.json"),
            json.dumps(rd_payload, ensure_ascii=False, indent=2) + "\n",
        )
    except Exception as exc:
        warnings.append(f"更新 `_state/records_done.json` 失败（索引已发布）：{exc}")

    common.invalidate_digest_cache(root)

    # 非核心步骤（_boot.md 渲染 / Orca 同步 / 上锁 / 回收）异常全隔离，绝不在已发布后抛异常退出 1！
    synced_bots: List[str] = []
    boot_bytes_len = 0
    note_lock_path = os.path.join(root, ".note.lock")
    try:
        with common.acquire_lock_nofollow(note_lock_path, mode=common.LOCK_EX, timeout_sec=30.0):
            boot_md = render_boot_markdown(
                root,
                raw_docs,
                warnings,
                recent_hours=recent_hours,
                max_bytes=boot_max_bytes,
                max_interps=boot_max_interps,
            )
            boot_bytes_len = len(boot_md.encode("utf-8"))
            if boot_bytes_len > boot_max_bytes:
                warnings.append(f"`_boot.md` 达到 {boot_bytes_len}B（超过预算 {boot_max_bytes}B），建议精简 `现场.md`")
            common.atomic_write_text(os.path.join(root, "_boot.md"), boot_md)

            if force_orca_sync or bool(cfg.get("orca_sync_enabled", False)):
                bot_scopes = cfg.get("orca_bot_scopes") or {}
                per_bot_boot: Dict[str, str] = {}
                if isinstance(bot_scopes, dict):
                    for bname, scopes in bot_scopes.items():
                        if isinstance(scopes, list):
                            per_bot_boot[bname] = render_boot_markdown(
                                root,
                                raw_docs,
                                warnings,
                                recent_hours=recent_hours,
                                preferred_scopes=scopes,
                                max_bytes=boot_max_bytes,
                                max_interps=boot_max_interps,
                            )
                synced_bots, orca_errs = common.sync_orca_boot_with_errors(root, cfg, per_bot_boot)
                warnings.extend(orca_errs)
    except Exception as exc:
        warnings.append(f"开机页/Orca 同步步骤出错（索引与归档锁定仍继续完成）：{exc}")

    locked_files = 0
    try:
        _, _, _, locked_files, lock_warnings = collect_attachments_and_lock(root, apply_lock=apply_lock)
        for lw in lock_warnings:
            if lw not in warnings:
                warnings.append(lw)
    except Exception as exc:
        warnings.append(f"归档只读上锁步骤异常（索引已发布）：{exc}")

    try:
        prune_warnings = _prune_old_snapshots(snaps_root, abs_root, keep_names={gen_name})
        warnings.extend(prune_warnings)
    except Exception as exc:
        warnings.append(f"旧快照回收异常（索引已发布）：{exc}")

    return {
        "status": "ok",
        "build_id": gen_name,
        "batch_id": cur_batch_id,
        "indexed_total": len(raw_docs),
        "fts_docs": fts_count,
        "newly_embedded": newly_embedded,
        "cached_vectors": total_vecs,
        "vec_status": vec_msg,
        "vec_embed_status": vec_embed_status,
        "boot_bytes": boot_bytes_len,
        "locked_files": locked_files,
        "quarantined_files": quarantined_files,
        "scan_errors": [],
        "warnings": warnings,
        "synced_orca_bots": synced_bots,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="个人上下文库 v2.9 全量构建与自愈脚本")
    parser.add_argument("root", nargs="?", default=None, help="个人库 AI/ 目录路径（默认自动定位）")
    parser.add_argument(
        "--check-idle",
        type=int,
        default=None,
        metavar="MINUTES",
        help="检查最近 N 分钟是否无新对话/暂存活动（仅退出码 0 可继续归档；2=近期活跃；3=监控异常；4=今日已归档跳过）",
    )
    parser.add_argument("--skip-if-archived", action="store_true", help="配合 --check-idle：若最新已完成逻辑日已归档则直接退出码 4 跳过")
    parser.add_argument("--dry-run", action="store_true", help="预检模式：仅校验全部档案格式、双链与演进关系，不改任何文件")
    parser.add_argument("--strict-abort", action="store_true", help="禁用单篇坏档隔离，遇任一坏档整次中止构建")
    parser.add_argument("--allow-empty-reset", action="store_true", help="允许从非空索引重置为 0 篇正式档案")
    parser.add_argument("--unlock", default=None, metavar="PATH", help="解锁库内指定的只读记录/附件/_待修复路径为可写 (0644)")
    parser.add_argument("--relock", action="store_true", help="将 记录/ 与 附件/ 重新上只读锁 (0444) 并刷新索引")
    parser.add_argument("--relock-only", action="store_true", help="仅将 记录/ 与 附件/ 重新上只读锁 (0444)，不触发全量构建")
    parser.add_argument("--no-lock", action="store_true", help="跳过对 记录/ 与 附件/ 的 chmod 444 只读上锁")
    parser.add_argument("--no-vec", action="store_true", help="跳过网络向量模型调用")
    parser.add_argument("--sync-orca", action="store_true", help="立即单向同步开机页至各 Orca Bot 的 memory/shared_boot.md")
    args = parser.parse_args()

    root = os.path.abspath(args.root) if args.root else common.default_library_root()

    if args.unlock:
        try:
            cnt, items = unlock_archive_target(root, args.unlock)
        except Exception as exc:
            print(f"[build-index] ⛔ 解锁失败：{exc}", file=sys.stderr)
            return 1
        print(f"[build-index] 🔓 已解锁 {cnt} 个文件为可写（修订完成后请运行 `build-index.py --relock`）：")
        for it in items[:20]:
            print(f"  - {it}")
        return 0

    if args.relock_only:
        _, _, _, locked_cnt, lock_warns = collect_attachments_and_lock(root, apply_lock=True)
        print(f"[build-index] 🔒 已重新上只读锁 {locked_cnt} 个文件（根路径={root}）")
        for w in lock_warns:
            print(f"  - ⚠️ {w}", file=sys.stderr)
        return 0

    if args.check_idle is not None:
        is_idle, newest_file, age_min, watch_errs = check_recent_activity(root, args.check_idle, require_core_dirs=True)
        if watch_errs:
            print("IDLE_CHECK_ERROR: 监控目录缺失、不可读或含软链，禁止继续清晨归档：", file=sys.stderr)
            for we in watch_errs:
                print(f"  - {we}", file=sys.stderr)
            return 3
        if args.skip_if_archived:
            import importlib.util as _ilu
            dd_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dump-day.py")
            if os.path.isfile(dd_path):
                try:
                    spec = _ilu.spec_from_file_location("dump_day", dd_path)
                    dd_mod = _ilu.module_from_spec(spec)  # type: ignore[arg-type]
                    spec.loader.exec_module(dd_mod)  # type: ignore[union-attr]
                    due, reason = dd_mod.is_archive_due(root)
                except OSError as exc:
                    print(f"IDLE_CHECK_ERROR: 归档状态目录不可读或含软链，禁止继续清晨归档：{exc}", file=sys.stderr)
                    return 3
                if not due:
                    print(f"ALREADY_ARCHIVED: {reason}（无需重复运行补跑任务）")
                    return 4
        if is_idle:
            print(f"IDLE_READY: 最近 {args.check_idle} 分钟内无新写入，可安全执行清晨归档。")
            return 0
        print(f"ACTIVE_RECENTLY: 检测到 {age_min:.1f} 分钟前仍有活动（{newest_file}），顺延等待睡熟后再跑。")
        return 2

    cfg_for_lock = common.load_config(root)
    cfg_readonly_lock = bool(cfg_for_lock.get("readonly_lock", True))
    eff_apply_lock = True if args.relock else (False if args.no_lock else cfg_readonly_lock)
    stats = run_build(
        root=root,
        apply_lock=eff_apply_lock,
        skip_vec_network=args.no_vec,
        force_orca_sync=args.sync_orca,
        dry_run=args.dry_run,
        isolate_bad_docs=not args.strict_abort,
        allow_empty_reset=args.allow_empty_reset,
    )
    if stats.get("status") == "aborted":
        print(f"[build-index] ⛔ 构建已中止（保留原有索引与向量缓存）：{stats['vec_status']}", file=sys.stderr)
        for err in stats.get("scan_errors", []):
            print(f"  - {err}", file=sys.stderr)
        return 3 if stats.get("missing_core_dirs") else 1

    prefix_tag = "[build-index --dry-run]" if stats.get("dry_run") else "[build-index]"
    print(
        f"{prefix_tag} 根路径={root} | 已索引 {stats['indexed_total']} 篇文档 "
        f"(FTS5={stats['fts_docs']}, 向量缓存={stats['cached_vectors']}, 只读锁={stats['locked_files']} 个文件) | {stats['vec_status']}"
    )
    if stats.get("quarantined_files"):
        print(f"{prefix_tag} ⚠️ 已隔离 {len(stats['quarantined_files'])} 篇损坏档案至 `_待修复/`：{', '.join(stats['quarantined_files'])}")
    if stats["synced_orca_bots"]:
        print(f"{prefix_tag} 已同步 Orca 活跃 Bot 共享开机页: {', '.join(stats['synced_orca_bots'])}")
    if stats["warnings"]:
        print(f"{prefix_tag} ⚠️ 发现 {len(stats['warnings'])} 项体检提示：")
        for w in stats["warnings"]:
            print(f"  - {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
