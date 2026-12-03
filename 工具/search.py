#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人上下文库 v2.9 混合检索器（快照严格同代 + 三态权重核验 + 离线诚实横幅 + 原话优先分区展示 + 解读证据失效降权 + 长问句低置信召回）。"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import math
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

NO_HIT_BANNER = (
    "[🔍 库内无强相关记录：在已有记录、解读与今日暂存中均未找到强相关内容。"
    "请直接如实告知不知道或当场向他确认，严禁顺竿脑补！]"
)

DEFAULT_TOP_CAP = 50

HIGH_DF_MIN_DOCS = 6
HIGH_DF_MIN_COUNT = 3
HIGH_DF_MAX_RATIO = 0.45
VEC_ONLY_MIN_SCORE = 0.56
VEC_CLEAR_LOW_CONF_THRESHOLD = 0.65

# 辅助语境词：从 GENERIC_WEAK_TOKENS 移出以支持短词/关键词检索，但在超长口语问句单独命中时不得绕过缺失的核心领域词
_AUXILIARY_CONTEXT_TOKENS = common.AUXILIARY_CONTEXT_TOKENS
_BOUNDARY_PARTICLE_CHARS = common.CJK_STOP_UNIGRAMS | frozenset({"得", "地", "里", "上", "下", "中", "外", "内", "前", "后"})
_NUMERAL_ONE_CLASSIFIERS = common.NUMERAL_ONE_CLASSIFIERS

VEC_MODE_LABELS: Dict[str, str] = {
    "online": "双榜混合（本地FTS5 + 算力机向量在线）",
    "offline_fallback": "单腿极速降级（算力机离线/熔断，走本地FTS5 + 显式双链）",
    "offline_unconfigured": "本地检索模式（FTS5 + 双链扩散；远端向量未配置）",
    "invalid_url_fallback": "单腿降级（config.json 的 ollama_url 格式有误，请检查端口）",
    "invalid_config_fallback": "单腿降级（config.json 超时或阈值配置有误，请检查）",
    "model_mismatch_fallback": "单腿降级（切换了向量模型/算力机/权重但尚未跑 build-index.py 重算坐标）",
    "dim_mismatch_fallback": "单腿降级（向量维度与缓存不一致，请跑 build-index.py）",
    "empty_vec_db": "本地检索模式（FTS5；向量库尚无条目）",
    "no_vec_db": "本地检索模式（FTS5；当前快照无向量库）",
    "vec_db_error": "单腿降级（向量库读取异常，请跑 build-index.py）",
    "budget_exhausted_fallback": "单腿降级（向量通道超出时间预算，已放弃本次语义检索）",
}


def offline_no_hit_banner(vec_mode: str) -> str:
    """语义通道不在线时的无命中横幅：只能说明字面没搜到，绝不能据此断言库里没记过。"""
    label = VEC_MODE_LABELS.get(vec_mode, vec_mode)
    return (
        f"[🔍 库内无强相关记录（仅本地字面检索未命中；⚠️ 语义向量通道当前未在线：{label}）："
        "严禁据此断言「库里没记过」！请把问题拆成 2～3 个更短的近义词分别重搜，"
        "或查看 `_index.txt` 标题目录核对后再回答；仍查不到再如实说不确定。]"
    )


def _sqlite_ro_uri(db_path: str) -> str:
    return Path(db_path).resolve().as_uri() + "?mode=ro"


def resolve_snapshot_dir(root: str) -> Tuple[str, bool]:
    return common.resolve_active_snapshot_dir(root)


@contextlib.contextmanager
def pin_snapshot_reader(snap_dir: str, is_snapshot: bool) -> Iterator[None]:
    if not is_snapshot:
        yield
        return
    lock_file = os.path.join(snap_dir, ".reader.lock")
    stack = contextlib.ExitStack()
    try:
        try:
            stack.enter_context(
                common.acquire_lock_nofollow(lock_file, mode=common.LOCK_SH, timeout_sec=10.0)
            )
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS) and not os.path.islink(lock_file):
                try:
                    stack.enter_context(
                        common.acquire_lock_nofollow(lock_file, mode=common.LOCK_SH, timeout_sec=10.0, create=False)
                    )
                except (OSError, TimeoutError):
                    pass
        except TimeoutError:
            pass
        yield
    finally:
        stack.close()


def load_index_map_with_error(
    root: str,
    snap_dir: Optional[str] = None,
    strict_snap: bool = False,
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """严格按 ASCII LF 切分 JSONL（绝不被正文里的 U+2028/U+2029 切碎 JSON），并校验 path 为非空字符串。"""
    base = snap_dir or resolve_snapshot_dir(root)[0]
    idx_path = os.path.join(base, "_index.jsonl")
    if not os.path.isfile(idx_path):
        if strict_snap:
            return {}, f"SNAPSHOT_EVICTED: 快照元数据缺失 `{idx_path}`"
        idx_path = os.path.join(root, "_index.jsonl")
    if not os.path.isfile(idx_path):
        return {}, f"索引元数据文件缺失：`{idx_path}`"

    out: Dict[str, Dict[str, Any]] = {}
    try:
        raw = common.safe_read_regular_utf8(idx_path)
        for line_no, raw_line in enumerate(raw.split("\n"), 1):
            s = raw_line.rstrip("\r").strip()
            if not s:
                continue
            row = json.loads(s)
            if not isinstance(row, dict):
                return {}, f"`_index.jsonl` 第 {line_no} 行不是 JSON 对象"
            p = row.get("path")
            if not isinstance(p, str) or not p.strip():
                return {}, f"`_index.jsonl` 第 {line_no} 行缺少合法字符串 path（当前值 {p!r}）"
            out[p] = row
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, f"读取 `_index.jsonl` 失败或文件被截断：{exc}"
    return out, None


def load_index_map(root: str, snap_dir: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    data, _ = load_index_map_with_error(root, snap_dir=snap_dir)
    return data


def _normalize_group(grp: Any) -> Dict[str, Any]:
    if isinstance(grp, dict):
        return {
            "tokens": list(grp.get("tokens") or ()),
            "require_all": bool(grp.get("require_all", True)),
            "is_code": bool(grp.get("is_code", False)),
            "is_generic": bool(grp.get("is_generic", False)),
            "seg_id": grp.get("seg_id"),
            "span": grp.get("span"),
            "prev_ch": str(grp.get("prev_ch") or ""),
            "next_ch": str(grp.get("next_ch") or ""),
            "adj_prev_dropped_weak": bool(grp.get("adj_prev_dropped_weak", False)),
            "adj_next_dropped_weak": bool(grp.get("adj_next_dropped_weak", False)),
            "adj_prev_skipped_one": bool(grp.get("adj_prev_skipped_one", False)),
            "adj_prev_dropped_one_clf": bool(grp.get("adj_prev_dropped_one_clf", False)),
            "adj_next_dropped_one_clf": bool(grp.get("adj_next_dropped_one_clf", False)),
            "adj_prev_dropped_tok": str(grp.get("adj_prev_dropped_tok") or ""),
            "adj_next_dropped_tok": str(grp.get("adj_next_dropped_tok") or ""),
            "adj_prev_dropped_2hop_weak": bool(grp.get("adj_prev_dropped_2hop_weak", False)),
            "adj_next_dropped_2hop_weak": bool(grp.get("adj_next_dropped_2hop_weak", False)),
            "adj_next_dropped_3hop_weak": bool(grp.get("adj_next_dropped_3hop_weak", False)),
            "adj_next_dropped_2hop_one_clf": bool(grp.get("adj_next_dropped_2hop_one_clf", False)),
            "raw_total": int(grp.get("raw_total") or 0),
            "native_total": int(grp.get("native_total") or 0),
            "is_cross_bg": bool(grp.get("is_cross_bg", False)),
            "dropped_cross_groups": list(grp.get("dropped_cross_groups") or ()),
        }
    return {
        "tokens": list(grp),
        "require_all": False,
        "is_code": any(t.isascii() and any(ch.isalnum() for ch in t) for t in grp),
        "is_generic": False,
        "seg_id": None,
        "span": None,
        "prev_ch": "",
        "next_ch": "",
        "adj_prev_dropped_weak": False,
        "adj_next_dropped_weak": False,
        "adj_prev_skipped_one": False,
        "adj_prev_dropped_one_clf": False,
        "adj_next_dropped_one_clf": False,
        "adj_prev_dropped_tok": "",
        "adj_next_dropped_tok": "",
        "adj_prev_dropped_2hop_weak": False,
        "adj_next_dropped_2hop_weak": False,
        "adj_next_dropped_3hop_weak": False,
        "adj_next_dropped_2hop_one_clf": False,
        "raw_total": 0,
        "native_total": 0,
        "is_cross_bg": False,
        "dropped_cross_groups": [],
    }


def _collect_dropped_cross_groups(norm_groups: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen_keys = {
        (tuple(g["tokens"]), bool(g.get("require_all", True)), bool(g.get("is_code", False)))
        for g in norm_groups
        if g.get("tokens")
    }
    collected: List[Dict[str, Any]] = []
    for g in norm_groups:
        for raw_dg in g.get("dropped_cross_groups") or ():
            dg = _normalize_group(raw_dg)
            toks = dg["tokens"]
            if not toks:
                continue
            dkey = (tuple(toks), bool(dg.get("require_all", True)), bool(dg.get("is_code", False)))
            if dkey in seen_keys:
                continue
            seen_keys.add(dkey)
            dg["is_cross_bg"] = True
            collected.append(dg)
    return collected


def _extract_cross_tokens(query_groups: List[Any]) -> List[str]:
    norm_groups = [_normalize_group(g) for g in query_groups]
    cross_groups = _collect_dropped_cross_groups(norm_groups)
    seen: Set[str] = set()
    out: List[str] = []
    for dg in cross_groups:
        for t in dg["tokens"]:
            if t and t not in seen:
                seen.add(t)
                out.append(t)
    return out


def _merge_cross_groups_in_order(
    norm_groups: List[Dict[str, Any]],
    cross_groups: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not cross_groups:
        return norm_groups
    by_seg: Dict[Any, List[Dict[str, Any]]] = {}
    orphan: List[Dict[str, Any]] = []
    for dg in cross_groups:
        sid = dg.get("seg_id")
        if sid is not None and dg.get("span") is not None:
            by_seg.setdefault(sid, []).append(dg)
        else:
            orphan.append(dg)
    merged: List[Dict[str, Any]] = []
    idx = 0
    n = len(norm_groups)
    used_sids: Set[Any] = set()
    while idx < n:
        g = norm_groups[idx]
        sid = g.get("seg_id")
        if sid is not None and g.get("span") is not None and sid in by_seg and sid not in used_sids:
            block: List[Dict[str, Any]] = []
            while idx < n and norm_groups[idx].get("seg_id") == sid and norm_groups[idx].get("span") is not None:
                block.append(norm_groups[idx])
                idx += 1
            block.extend(by_seg[sid])
            block.sort(key=lambda item: (item.get("span") or (0, 0))[0])
            merged.extend(block)
            used_sids.add(sid)
        else:
            merged.append(g)
            idx += 1
    for sid, dlist in by_seg.items():
        if sid not in used_sids:
            merged.extend(sorted(dlist, key=lambda item: (item.get("span") or (0, 0))[0]))
    merged.extend(orphan)
    return merged


def _group_matches(toks: List[str], require_all: bool, field_set: Set[str]) -> bool:
    if not toks:
        return False
    if require_all:
        return all(t in field_set for t in toks)
    return any(t in field_set for t in toks)


def _is_strict_code_token(tok: str) -> bool:
    return bool(tok) and (
        any(ch.isdigit() for ch in tok)
        or (not tok.isascii())
        or any(sep in tok for sep in ("-", "_", "."))
    )


def _analyze_query_groups(
    query_groups: List[Any],
    high_df_tokens: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    raw_norm_groups = [_normalize_group(g) for g in query_groups]
    cross_groups = _collect_dropped_cross_groups(raw_norm_groups)
    norm_groups = _merge_cross_groups_in_order(raw_norm_groups, cross_groups)
    total = len(norm_groups)
    gate_total = max(total, max((int(g.get("native_total") or 0) for g in norm_groups), default=0))
    eff_total = max(gate_total, max((int(g.get("raw_total") or 0) for g in norm_groups), default=0))
    hd_set = high_df_tokens or set()

    entries: List[Dict[str, Any]] = []
    aux_present: Set[str] = set()
    for g in norm_groups:
        toks = g["tokens"]
        req_all = bool(g.get("require_all", True))
        is_code = bool(g.get("is_code", False))
        # 长问句或无实词支撑时，双停用字二元组（如「从没/对不/不对/没在」）以及含黏连停用字的跨界二元组视为弱连接词
        is_cjk_stop_pair = (
            not is_code
            and len(toks) == 1
            and len(toks[0]) == 2
            and not toks[0].isascii()
            and all(ch in common.CJK_STOP_UNIGRAMS for ch in toks[0])
        )
        has_glue_stop_bigram = (
            gate_total >= 4
            and not is_code
            and len(toks) == 1
            and len(toks[0]) == 2
            and not toks[0].isascii()
            and any(ch in common.GLUE_STOP_UNIGRAMS for ch in toks[0])
        )
        raw_generic = (not is_code) and (
            bool(g.get("is_generic", False))
            or all(t in common.GENERIC_WEAK_TOKENS for t in toks)
            or has_glue_stop_bigram
            or (
                len(toks) == 1
                and len(toks[0]) == 2
                and not toks[0].isascii()
                and toks[0][0] == "跟"
                and toks[0][1] in ("我", "你", "他", "她", "它")
            )
            or (
                eff_total >= 4
                and len(toks) == 1
                and len(toks[0]) == 2
                and not toks[0].isascii()
                and toks[0][0] in common._GENERIC_FILLER_PARTICLE_HEADS
                and toks[0][1] in common._TRAILING_SENTENCE_PARTICLES
                and toks[0] not in common._LEXICAL_PARTICLE_END_NOUNS
            )
        )
        is_generic = raw_generic or is_cjk_stop_pair
        is_aux_direct = (
            (not is_code)
            and (not is_generic)
            and bool(toks)
            and all(t in _AUXILIARY_CONTEXT_TOKENS for t in toks)
        )
        if is_aux_direct:
            for t in toks:
                if t in _AUXILIARY_CONTEXT_TOKENS:
                    aux_present.add(t)
        entries.append(
            {
                "tokens": toks,
                "require_all": req_all,
                "is_code": is_code,
                "raw_generic": raw_generic,
                "is_cjk_stop_pair": is_cjk_stop_pair,
                "is_generic": is_generic,
                "is_aux_direct": is_aux_direct,
                "is_aux": is_aux_direct,
                "seg_id": g.get("seg_id"),
                "span": g.get("span"),
                "prev_ch": g.get("prev_ch", ""),
                "next_ch": g.get("next_ch", ""),
                "adj_prev_dropped_weak": bool(g.get("adj_prev_dropped_weak", False)),
                "adj_next_dropped_weak": bool(g.get("adj_next_dropped_weak", False)),
                "adj_prev_skipped_one": bool(g.get("adj_prev_skipped_one", False)),
                "adj_prev_dropped_one_clf": bool(g.get("adj_prev_dropped_one_clf", False)),
                "adj_next_dropped_one_clf": bool(g.get("adj_next_dropped_one_clf", False)),
                "adj_prev_dropped_tok": g.get("adj_prev_dropped_tok", ""),
                "adj_next_dropped_tok": g.get("adj_next_dropped_tok", ""),
                "adj_prev_dropped_2hop_weak": bool(g.get("adj_prev_dropped_2hop_weak", False)),
                "adj_next_dropped_2hop_weak": bool(g.get("adj_next_dropped_2hop_weak", False)),
                "adj_next_dropped_3hop_weak": bool(g.get("adj_next_dropped_3hop_weak", False)),
                "adj_next_dropped_2hop_one_clf": bool(g.get("adj_next_dropped_2hop_one_clf", False)),
                "is_cross_bg": bool(g.get("is_cross_bg", False)),
            }
        )

    for ent in entries:
        toks = ent["tokens"]
        if (
            (not ent["is_code"])
            and (not ent["is_generic"])
            and (not ent["is_aux_direct"])
            and len(toks) == 1
            and len(toks[0]) == 2
        ):
            bg = toks[0]
            if aux_present and any((a[-1] + b[0] == bg) for a in aux_present for b in aux_present):
                ent["is_aux"] = True

    non_generic_total = 0
    non_aux_non_generic_total = 0
    code_total = 0
    strict_code_groups: List[Dict[str, Any]] = []
    has_real_concept = False

    entries_by_span: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
    for ent in entries:
        toks = ent["tokens"]
        is_code = ent["is_code"]
        ent["is_high_df"] = bool(hd_set) and (not is_code) and bool(toks) and all(t in hd_set for t in toks)
        ent["is_boundary_overlap"] = False
        if ent.get("seg_id") is not None and ent.get("span") is not None:
            entries_by_span[(ent["seg_id"], ent["span"])] = ent

    def _is_adj_pair(left_ent: Optional[Dict[str, Any]], right_ent: Optional[Dict[str, Any]]) -> bool:
        if not left_ent or not right_ent:
            return False
        l_seg = left_ent.get("seg_id")
        r_seg = right_ent.get("seg_id")
        l_span = left_ent.get("span")
        r_span = right_ent.get("span")
        if l_seg is not None or r_seg is not None:
            return (
                l_seg is not None
                and r_seg is not None
                and l_span is not None
                and r_span is not None
                and (l_seg == r_seg)
                and (l_span[0] + 1 == r_span[0])
            )
        l_toks = left_ent["tokens"]
        r_toks = right_ent["tokens"]
        return (
            len(l_toks) == 1
            and len(r_toks) == 1
            and bool(l_toks[0])
            and bool(r_toks[0])
            and l_toks[0][-1] == r_toks[0][0]
        )

    def _is_one_clf(e: Optional[Dict[str, Any]]) -> bool:
        if not e or e["is_code"]:
            return False
        etoks = e["tokens"]
        return (
            len(etoks) == 1
            and len(etoks[0]) == 2
            and not etoks[0].isascii()
            and etoks[0][0] == "一"
            and etoks[0][1] in _NUMERAL_ONE_CLASSIFIERS
        )

    def _is_weak_anchor_left(e: Dict[str, Any]) -> bool:
        if not (e["is_generic"] or e["is_aux"] or e["is_boundary_overlap"]):
            return False
        etoks = e["tokens"]
        if len(etoks) != 1 or not etoks[0]:
            return False
        return (
            e["is_aux"]
            or (etoks[0] in common.GENERIC_WEAK_TOKENS)
            or (etoks[0][-1] in common.CJK_STOP_UNIGRAMS)
            or (e["is_boundary_overlap"] and (_is_one_clf(e) or etoks[0][-1] == "一"))
            or (
                e["is_generic"]
                and len(etoks[0]) == 2
                and not etoks[0].isascii()
                and (
                    (etoks[0][0] == "了" and e.get("prev_ch") == etoks[0][1])
                    or (etoks[0][1] == "跟" and etoks[0][0] in ("我", "你", "他", "她", "它"))
                )
            )
        )

    idx_by_id = {id(ent): i for i, ent in enumerate(entries)}

    def _is_segment_end(e_entry: Optional[Dict[str, Any]]) -> bool:
        if not e_entry:
            return False
        if e_entry.get("next_ch", "") != "" or e_entry.get("adj_next_dropped_tok"):
            return False
        e_idx = idx_by_id.get(id(e_entry))
        if e_idx is not None and e_idx + 1 < total and _is_adj_pair(e_entry, entries[e_idx + 1]):
            return False
        return True

    def _is_particle_dem_weak_or_end(e_entry: Optional[Dict[str, Any]], depth: int = 0) -> bool:
        if not e_entry or e_entry["is_code"]:
            return False
        etoks = e_entry["tokens"]
        if (
            len(etoks) != 1
            or len(etoks[0]) != 2
            or etoks[0].isascii()
            or etoks[0][0] not in ("了", "过", "到", "着")
            or etoks[0][1] not in ("这", "那")
        ):
            return False
        return _is_segment_end(e_entry) or (depth < 2 and _has_right_weak_neighbor(e_entry, depth=depth))

    def _has_right_weak_neighbor(e: Dict[str, Any], depth: int = 0) -> bool:
        if e.get("adj_next_dropped_weak"):
            return True
        dtok = e.get("adj_next_dropped_tok") or ""
        etoks = e["tokens"]
        e_seg = e.get("seg_id")
        e_span = e.get("span")
        if len(dtok) == 2 and not dtok.isascii() and (dtok[0] in ("这", "那") or dtok[-1] in ("这", "那")):
            if e.get("adj_next_dropped_2hop_weak") or (dtok[-1] in ("这", "那") and e.get("adj_next_dropped_3hop_weak")):
                return True
            if e_seg is not None and e_span is not None:
                r2 = entries_by_span.get((e_seg, (e_span[0] + 2, e_span[1] + 2)))
                if r2 is not None and (
                    (len(r2["tokens"]) == 1 and r2["tokens"][0] in common.GENERIC_WEAK_TOKENS)
                    or r2["is_cjk_stop_pair"]
                    or r2["is_aux"]
                    or r2["is_boundary_overlap"]
                    or (dtok[-1] in ("这", "那") and (_is_one_clf_weak_or_end(r2) or (depth < 2 and _has_right_weak_neighbor(r2, depth=depth + 1))))
                ):
                    return True
        if dtok == "下了":
            if e.get("adj_next_dropped_3hop_weak"):
                return True
            if e_seg is not None and e_span is not None:
                r2 = entries_by_span.get((e_seg, (e_span[0] + 2, e_span[1] + 2)))
                r3 = entries_by_span.get((e_seg, (e_span[0] + 3, e_span[1] + 3)))
                if (
                    r2 is not None
                    and len(r2["tokens"]) == 1
                    and r2["tokens"][0] in ("了这", "了那")
                    and _is_particle_dem_weak_or_end(r2, depth=depth + 1)
                ) or (
                    r2 is None
                    and r3 is not None
                    and len(r3["tokens"]) == 1
                    and len(r3["tokens"][0]) == 2
                    and r3["tokens"][0][0] in ("这", "那")
                    and (
                        r3["tokens"][0] in common.GENERIC_WEAK_TOKENS
                        or r3["is_cjk_stop_pair"]
                        or r3["is_aux"]
                        or r3["is_boundary_overlap"]
                        or (depth < 2 and _has_right_weak_neighbor(r3, depth=depth + 1))
                    )
                ):
                    return True
        if len(dtok) == 2 and not dtok.isascii() and dtok[0] == "下" and dtok[1] in ("这", "那"):
            if e.get("adj_next_dropped_2hop_weak") or e.get("adj_next_dropped_3hop_weak"):
                return True
            if e_seg is not None and e_span is not None:
                r2 = entries_by_span.get((e_seg, (e_span[0] + 2, e_span[1] + 2)))
                r3 = entries_by_span.get((e_seg, (e_span[0] + 3, e_span[1] + 3)))
                if (
                    r2 is not None
                    and (
                        (len(r2["tokens"]) == 1 and r2["tokens"][0] in common.GENERIC_WEAK_TOKENS)
                        or r2["is_cjk_stop_pair"]
                        or r2["is_aux"]
                        or r2["is_boundary_overlap"]
                        or _is_one_clf_weak_or_end(r2)
                    )
                ) or (
                    r3 is not None
                    and (r2 is None or _is_adj_pair(r2, r3))
                    and (
                        (len(r3["tokens"]) == 1 and r3["tokens"][0] in common.GENERIC_WEAK_TOKENS)
                        or r3["is_cjk_stop_pair"]
                        or r3["is_aux"]
                        or r3["is_boundary_overlap"]
                        or _is_one_clf_weak_or_end(r3)
                    )
                ):
                    return True
        if e.get("adj_next_dropped_2hop_one_clf"):
            if e.get("adj_next_dropped_2hop_weak"):
                return True
            if e_seg is not None and e_span is not None:
                r3 = entries_by_span.get((e_seg, (e_span[0] + 3, e_span[1] + 3)))
                r4 = entries_by_span.get((e_seg, (e_span[0] + 4, e_span[1] + 4)))
                if (
                    r3 is not None
                    and (_is_weak_anchor_right(r3) or r3["adj_next_dropped_weak"])
                ) or (
                    r4 is not None
                    and (r3 is None or _is_adj_pair(r3, r4))
                    and (_is_weak_anchor_right(r4) or r4["adj_next_dropped_weak"])
                ):
                    return True
        if e.get("adj_next_dropped_one_clf") or (
            len(dtok) == 2 and not dtok.isascii() and dtok[0] == "一" and dtok[1] in _NUMERAL_ONE_CLASSIFIERS
        ):
            if e.get("adj_next_dropped_2hop_weak") or e.get("adj_next_dropped_3hop_weak"):
                return True
            if e_seg is not None and e_span is not None:
                r2 = entries_by_span.get((e_seg, (e_span[0] + 2, e_span[1] + 2)))
                r3 = entries_by_span.get((e_seg, (e_span[0] + 3, e_span[1] + 3)))
                if (
                    r2 is not None
                    and (_is_weak_anchor_right(r2) or r2["adj_next_dropped_weak"])
                ) or (
                    r3 is not None
                    and (r2 is None or _is_adj_pair(r2, r3))
                    and (_is_weak_anchor_right(r3) or r3["adj_next_dropped_weak"])
                ) or (
                    r2 is None
                    and r3 is None
                    and (
                        e.get("is_generic")
                        or e.get("prev_ch") in ("这", "那")
                        or e.get("adj_prev_skipped_one")
                    )
                ):
                    return True
        ei = idx_by_id.get(id(e))
        if (
            len(etoks) == 1
            and len(etoks[0]) == 2
            and not etoks[0].isascii()
            and etoks[0][1] == "了"
            and e_seg is not None
            and e_span is not None
        ):
            r2 = entries_by_span.get((e_seg, (e_span[0] + 2, e_span[1] + 2)))
            if r2 is not None and r2.get("adj_prev_skipped_one") and _is_one_clf_weak_or_end(r2):
                return True
            if ei is not None and ei + 1 < total:
                ne = entries[ei + 1]
                if (
                    _is_adj_pair(e, ne)
                    and ne["tokens"] == ["了" + etoks[0][0]]
                    and ne.get("next_ch") == ""
                ):
                    return True
            if ei is not None and ei + 2 < total:
                ne = entries[ei + 1]
                nne = entries[ei + 2]
                if (
                    _is_adj_pair(e, ne)
                    and _is_adj_pair(ne, nne)
                    and ne["tokens"] == ["了" + etoks[0][0]]
                    and len(nne["tokens"]) == 1
                    and len(nne["tokens"][0]) == 2
                    and nne["tokens"][0][0] == etoks[0][0]
                    and nne["tokens"][0][1] in ("这", "那")
                    and (
                        nne.get("adj_next_dropped_weak")
                        or _is_segment_end(nne)
                        or (depth < 2 and _has_right_weak_neighbor(nne, depth=depth + 1))
                    )
                ):
                    return True
        if ei is not None and ei + 1 < total:
            ne = entries[ei + 1]
            if _is_adj_pair(e, ne) and (
                (len(ne["tokens"]) == 1 and ne["tokens"][0] in common.GENERIC_WEAK_TOKENS)
                or ne["is_cjk_stop_pair"]
                or ne["is_aux"]
                or ne["is_boundary_overlap"]
                or _is_one_clf_weak_or_end(ne)
                or (
                    ne["is_generic"]
                    and len(ne["tokens"]) == 1
                    and len(ne["tokens"][0]) == 2
                    and (
                        (
                            (ne["tokens"][0][0] in ("这", "那") or (ne["tokens"][0][0] == "下" and ne["tokens"][0][1] in ("这", "那")))
                            and (ne.get("adj_next_dropped_weak") or (depth < 2 and _has_right_weak_neighbor(ne, depth=depth + 1)))
                        )
                        or (
                            ne["tokens"][0] == "下了"
                            and (depth < 2 and _has_right_weak_neighbor(ne, depth=depth + 1))
                        )
                        or (
                            not ne["tokens"][0].isascii()
                            and ne["tokens"][0][0] in common.CJK_STOP_UNIGRAMS
                            and len(etoks) == 1
                            and len(etoks[0]) == 2
                            and not etoks[0].isascii()
                            and (
                                (
                                    etoks[0][0] in common._GENERIC_FILLER_PARTICLE_HEADS
                                    and etoks[0][1] in common._TRAILING_SENTENCE_PARTICLES
                                    and etoks[0] not in common._LEXICAL_PARTICLE_END_NOUNS
                                )
                                or etoks[0][0] in common.CJK_STOP_UNIGRAMS
                                or etoks[0] in common.GENERIC_WEAK_TOKENS
                                or etoks[0] in ("活着", "开着", "拿着", "穿着")
                                or (etoks[0][0] == "跟" and etoks[0][1] in ("我", "你", "他", "她", "它"))
                            )
                            and (ne.get("adj_next_dropped_weak") or (depth < 2 and _has_right_weak_neighbor(ne, depth=depth + 1)))
                        )
                    )
                )
            ):
                return True
        return False

    def _is_weak_anchor_right(e: Dict[str, Any]) -> bool:
        if not (e["is_generic"] or e["is_aux"] or e["is_boundary_overlap"]):
            return False
        etoks = e["tokens"]
        if len(etoks) != 1 or not etoks[0]:
            return False
        return (
            e["is_aux"]
            or (etoks[0] in common.GENERIC_WEAK_TOKENS)
            or (etoks[0][0] in common.CJK_STOP_UNIGRAMS)
            or (
                e["is_generic"]
                and len(etoks[0]) == 2
                and etoks[0][1] in common.GLUE_STOP_UNIGRAMS
                and (
                    _has_right_weak_neighbor(e)
                    or (
                        not etoks[0].isascii()
                        and etoks[0][0] in common._GENERIC_FILLER_PARTICLE_HEADS
                        and etoks[0][1] in common._TRAILING_SENTENCE_PARTICLES
                        and etoks[0] not in common._LEXICAL_PARTICLE_END_NOUNS
                        and _is_segment_end(e)
                    )
                )
            )
            or (
                e["is_generic"]
                and len(etoks[0]) == 2
                and not etoks[0].isascii()
                and etoks[0][0] == "跟"
                and etoks[0][1] in ("我", "你", "他", "她", "它")
                and (_is_segment_end(e) or _has_right_weak_neighbor(e))
            )
            or (
                e["is_boundary_overlap"]
                and (
                    _is_one_clf(e)
                    or etoks[0][0] in _NUMERAL_ONE_CLASSIFIERS
                    or (len(etoks[0]) == 2 and etoks[0][1] == "一")
                    or (
                        len(etoks[0]) == 2
                        and not etoks[0].isascii()
                        and (
                            etoks[0][0] == etoks[0][1]
                            or etoks[0][1] in ("过", "到", "了")
                            or etoks[0][0] == "跟"
                            or (etoks[0][1] == "下" and _has_right_weak_neighbor(e))
                        )
                    )
                )
            )
        )

    def _is_one_clf_weak_or_end(e_entry: Optional[Dict[str, Any]]) -> bool:
        if not e_entry or not _is_one_clf(e_entry):
            return False
        e_idx = idx_by_id.get(id(e_entry))
        if e_idx is None:
            return False
        return bool(
            _one_clf_right_ok(e_idx, require_weak_anchor=True)
            or e_entry["is_boundary_overlap"]
            or (
                (e_entry["is_generic"] or e_entry["adj_prev_skipped_one"] or e_entry["prev_ch"] in ("这", "那"))
                and (e_idx + 1 >= total or not _is_adj_pair(e_entry, entries[e_idx + 1]))
                and not e_entry["adj_next_dropped_tok"]
            )
        )

    def _one_clf_right_ok(i: int, *, require_weak_anchor: bool = False) -> bool:
        e = entries[i]
        ebg = e["tokens"][0]
        ne = entries[i + 1] if i + 1 < total else None
        nw = bool((ne and _is_adj_pair(e, ne) and _is_weak_anchor_right(ne)) or e["adj_next_dropped_weak"])
        if nw:
            return True
        if (not require_weak_anchor) and ((ebg[1] in _BOUNDARY_PARTICLE_CHARS) or (e["next_ch"] in common.CJK_STOP_UNIGRAMS)):
            return True
        if ne and _is_adj_pair(e, ne):
            nne = entries[i + 2] if i + 2 < total else None
            if (nne and _is_adj_pair(ne, nne) and _is_weak_anchor_right(nne)) or ne["adj_next_dropped_weak"]:
                return True
        if e["adj_next_dropped_tok"]:
            if e["adj_next_dropped_2hop_weak"]:
                return True
            e_seg = e.get("seg_id")
            e_span = e.get("span")
            if e_seg is not None and e_span is not None:
                r2 = entries_by_span.get((e_seg, (e_span[0] + 2, e_span[1] + 2)))
                if r2 is not None and (_is_weak_anchor_right(r2) or r2["adj_next_dropped_weak"]):
                    return True
        return False

    changed = True
    while changed:
        changed = False
        for idx, ent in enumerate(entries):
            if ent["is_boundary_overlap"]:
                continue
            toks = ent["tokens"]
            if (
                (not ent["is_code"])
                and (not ent["is_generic"])
                and (not ent["is_aux"])
                and len(toks) == 1
                and len(toks[0]) == 2
            ):
                bg = toks[0]
                prev_ent = entries[idx - 1] if idx > 0 else None
                next_ent = entries[idx + 1] if idx + 1 < total else None
                prev_weak = bool(
                    (prev_ent and _is_adj_pair(prev_ent, ent) and _is_weak_anchor_left(prev_ent))
                    or ent["adj_prev_dropped_weak"]
                )
                next_weak = bool(
                    (next_ent and _is_adj_pair(ent, next_ent) and _is_weak_anchor_right(next_ent))
                    or ent["adj_next_dropped_weak"]
                )
                dtok = ent["adj_next_dropped_tok"]
                if (
                    not next_weak
                    and dtok
                    and (bg[0] in common.CJK_STOP_UNIGRAMS or prev_weak)
                ):
                    ent_seg = ent.get("seg_id")
                    ent_span = ent.get("span")
                    r2 = (
                        entries_by_span.get((ent_seg, (ent_span[0] + 2, ent_span[1] + 2)))
                        if (ent_seg is not None and ent_span is not None)
                        else None
                    )
                    if dtok[-1] in common.CJK_STOP_UNIGRAMS:
                        if ent["adj_next_dropped_2hop_weak"] or ent["adj_next_dropped_3hop_weak"] or (
                            r2 is not None and (_is_weak_anchor_right(r2) or r2["adj_next_dropped_weak"])
                        ):
                            next_weak = True
                        else:
                            r3 = (
                                entries_by_span.get((ent_seg, (ent_span[0] + 3, ent_span[1] + 3)))
                                if (ent_seg is not None and ent_span is not None)
                                else None
                            )
                            if (
                                r3 is not None
                                and (r2 is None or _is_adj_pair(r2, r3))
                                and (
                                    (
                                        len(dtok) == 2
                                        and not dtok.isascii()
                                        and dtok[-1] in ("这", "那")
                                        and (_is_weak_anchor_right(r3) or r3["adj_next_dropped_weak"])
                                    )
                                    or (
                                        r2 is None
                                        and len(dtok) == 2
                                        and not dtok.isascii()
                                        and dtok[-1] == "了"
                                        and len(r3["tokens"]) == 1
                                        and len(r3["tokens"][0]) == 2
                                        and not r3["tokens"][0].isascii()
                                        and r3["tokens"][0][0] == dtok[0]
                                        and r3["tokens"][0][1] in ("这", "那")
                                        and (_is_segment_end(r3) or _has_right_weak_neighbor(r3))
                                    )
                                    or _is_one_clf_weak_or_end(r3)
                                )
                            ):
                                next_weak = True
                    elif len(dtok) == 2 and not dtok.isascii() and dtok[-1] == "一":
                        r3 = (
                            entries_by_span.get((ent_seg, (ent_span[0] + 3, ent_span[1] + 3)))
                            if (ent_seg is not None and ent_span is not None)
                            else None
                        )
                        if ent["adj_next_dropped_3hop_weak"]:
                            next_weak = True
                        elif r2 is not None and _is_one_clf_weak_or_end(r2):
                            next_weak = True
                        elif (
                            r2 is None
                            and r3 is not None
                            and len(r3["tokens"]) == 1
                            and len(r3["tokens"][0]) == 2
                            and not r3["tokens"][0].isascii()
                            and r3["tokens"][0][0] == dtok[0]
                            and r3["tokens"][0][1] in ("这", "那")
                            and (_is_segment_end(r3) or _has_right_weak_neighbor(r3))
                        ):
                            next_weak = True
                        elif ent.get("adj_next_dropped_2hop_one_clf"):
                            if ent["adj_next_dropped_2hop_weak"]:
                                next_weak = True
                            elif ent_seg is not None and ent_span is not None:
                                r4 = entries_by_span.get((ent_seg, (ent_span[0] + 4, ent_span[1] + 4)))
                                if (
                                    r3 is not None
                                    and (_is_weak_anchor_right(r3) or r3["adj_next_dropped_weak"])
                                ) or (
                                    r4 is not None
                                    and (r3 is None or _is_adj_pair(r3, r4))
                                    and (_is_weak_anchor_right(r4) or r4["adj_next_dropped_weak"])
                                ):
                                    next_weak = True
                    elif len(dtok) == 2 and not dtok.isascii() and (dtok[0] == dtok[1] or dtok[-1] == "下"):
                        r3 = (
                            entries_by_span.get((ent_seg, (ent_span[0] + 3, ent_span[1] + 3)))
                            if (ent_seg is not None and ent_span is not None)
                            else None
                        )
                        if ent["adj_next_dropped_3hop_weak"] or (
                            r2 is not None
                            and len(r2["tokens"]) == 1
                            and len(r2["tokens"][0]) == 2
                            and r2["tokens"][0][1] in ("这", "那")
                            and _has_right_weak_neighbor(r2)
                        ) or (
                            dtok[-1] == "下"
                            and r2 is None
                            and r3 is not None
                            and len(r3["tokens"]) == 1
                            and r3["tokens"][0] in ("了这", "了那")
                            and _is_particle_dem_weak_or_end(r3)
                        ):
                            next_weak = True
                if (
                    not prev_weak
                    and ent["adj_prev_dropped_tok"]
                    and bg[1] in common.CJK_STOP_UNIGRAMS
                    and ent["adj_prev_dropped_tok"][0] in common.CJK_STOP_UNIGRAMS
                ):
                    ent_seg = ent.get("seg_id")
                    ent_span = ent.get("span")
                    l2 = (
                        entries_by_span.get((ent_seg, (ent_span[0] - 2, ent_span[1] - 2)))
                        if (ent_seg is not None and ent_span is not None)
                        else None
                    )
                    if ent["adj_prev_dropped_2hop_weak"] or (
                        l2 is not None and (_is_weak_anchor_left(l2) or l2["adj_prev_dropped_weak"])
                    ):
                        prev_weak = True
                mark_boundary = (
                    (prev_weak and (next_weak or bg[1] in _BOUNDARY_PARTICLE_CHARS))
                    or (
                        next_weak
                        and (
                            bg[0] in common.GLUE_STOP_UNIGRAMS
                            or (
                                bg[0] in common.CJK_STOP_UNIGRAMS
                                and (
                                    ent["adj_next_dropped_weak"]
                                    or (
                                        next_ent is not None
                                        and _is_adj_pair(ent, next_ent)
                                        and len(next_ent["tokens"]) == 1
                                        and (
                                            next_ent["is_aux"]
                                            or next_ent["is_cjk_stop_pair"]
                                            or next_ent["tokens"][0] in common.GENERIC_WEAK_TOKENS
                                            or next_ent["tokens"][0] in ("活着", "开着", "拿着", "穿着")
                                            or (
                                                len(next_ent["tokens"][0]) == 2
                                                and not next_ent["tokens"][0].isascii()
                                                and next_ent["tokens"][0][0] == "跟"
                                                and next_ent["tokens"][0][1] in ("我", "你", "他", "她", "它")
                                            )
                                            or next_ent["tokens"][0][0] in common.CJK_STOP_UNIGRAMS
                                            or _is_one_clf(next_ent)
                                            or next_ent["is_boundary_overlap"]
                                            or (
                                                len(next_ent["tokens"][0]) == 2
                                                and not next_ent["tokens"][0].isascii()
                                                and next_ent["tokens"][0][0] in common._GENERIC_FILLER_PARTICLE_HEADS
                                                and next_ent["tokens"][0][1] in (common._TRAILING_SENTENCE_PARTICLES | {"这", "那"})
                                                and next_ent["tokens"][0] not in common._LEXICAL_PARTICLE_END_NOUNS
                                            )
                                        )
                                    )
                                )
                            )
                        )
                    )
                    or (prev_weak and bg[1] in common.CJK_STOP_UNIGRAMS)
                    or (
                        next_weak
                        and next_ent
                        and _is_adj_pair(ent, next_ent)
                        and len(next_ent["tokens"]) == 1
                        and next_ent["tokens"][0][0] in ("这", "那")
                        and (
                            next_ent["tokens"][0] in common.GENERIC_WEAK_TOKENS
                            or (next_ent["is_boundary_overlap"] and not next_ent["is_cjk_stop_pair"])
                        )
                    )
                    or (
                        (ent["prev_ch"] == "" or ent["prev_ch"] in common.CJK_STOP_UNIGRAMS or prev_weak)
                        and not bg.isascii()
                        and bg[0] == bg[1]
                        and next_ent
                        and _is_adj_pair(ent, next_ent)
                        and len(next_ent["tokens"]) == 1
                        and len(next_ent["tokens"][0]) == 2
                        and next_ent["tokens"][0][1] in ("这", "那")
                        and (next_weak or next_ent["is_boundary_overlap"])
                        and _has_right_weak_neighbor(next_ent)
                    )
                    or (
                        (ent["prev_ch"] == "" or ent["prev_ch"] in common.CJK_STOP_UNIGRAMS or prev_weak)
                        and not bg.isascii()
                        and bg[0] == "跟"
                        and next_ent
                        and _is_adj_pair(ent, next_ent)
                        and not next_ent["is_code"]
                        and len(next_ent["tokens"]) == 1
                        and next_ent["tokens"][0] in common.GENERIC_WEAK_TOKENS
                    )
                )
                if (
                    not mark_boundary
                    and prev_weak
                    and bg[1] == "跟"
                    and next_ent
                    and _is_adj_pair(ent, next_ent)
                    and not next_ent["is_code"]
                    and len(next_ent["tokens"]) == 1
                    and len(next_ent["tokens"][0]) == 2
                    and not next_ent["tokens"][0].isascii()
                ):
                    nn_ent = entries[idx + 2] if idx + 2 < total else None
                    if (
                        (nn_ent and _is_adj_pair(next_ent, nn_ent) and _is_weak_anchor_right(nn_ent))
                        or next_ent["adj_next_dropped_weak"]
                    ):
                        if not next_ent["is_boundary_overlap"]:
                            next_ent["is_boundary_overlap"] = True
                            changed = True
                        mark_boundary = True
                if not mark_boundary and bg[1] == "下":
                    ent_seg = ent.get("seg_id")
                    ent_span = ent.get("span")
                    r2 = (
                        entries_by_span.get((ent_seg, (ent_span[0] + 2, ent_span[1] + 2)))
                        if (ent_seg is not None and ent_span is not None)
                        else None
                    )
                    r3 = (
                        entries_by_span.get((ent_seg, (ent_span[0] + 3, ent_span[1] + 3)))
                        if (ent_seg is not None and ent_span is not None)
                        else None
                    )
                    if (
                        next_ent
                        and _is_adj_pair(ent, next_ent)
                        and len(next_ent["tokens"]) == 1
                        and len(next_ent["tokens"][0]) == 2
                        and (
                            (
                                next_ent["tokens"][0][1] in ("这", "那")
                                and (next_weak or next_ent["is_boundary_overlap"])
                                and _has_right_weak_neighbor(next_ent)
                            )
                            or (
                                next_ent["tokens"][0] == "下了"
                                and (
                                    (
                                        r2 is not None
                                        and len(r2["tokens"]) == 1
                                        and r2["tokens"][0] in ("了这", "了那")
                                        and _is_particle_dem_weak_or_end(r2)
                                    )
                                    or (
                                        r2 is None
                                        and r3 is not None
                                        and len(r3["tokens"]) == 1
                                        and len(r3["tokens"][0]) == 2
                                        and r3["tokens"][0][0] in ("这", "那")
                                        and (
                                            r3["tokens"][0] in common.GENERIC_WEAK_TOKENS
                                            or r3["is_cjk_stop_pair"]
                                            or r3["is_aux"]
                                            or r3["is_boundary_overlap"]
                                            or _has_right_weak_neighbor(r3)
                                        )
                                    )
                                    or (
                                        r2 is None
                                        and next_ent["adj_next_dropped_tok"] in ("了这", "了那")
                                        and (
                                            next_ent["adj_next_dropped_2hop_weak"]
                                            or next_ent["adj_next_dropped_3hop_weak"]
                                        )
                                    )
                                )
                            )
                        )
                    ) or (
                        not (next_ent and _is_adj_pair(ent, next_ent))
                        and (
                            (
                                len(dtok) == 2
                                and not dtok.isascii()
                                and dtok[0] == "下"
                                and dtok[1] in ("这", "那")
                                and _has_right_weak_neighbor(ent)
                            )
                            or (
                                dtok == "下了"
                                and _has_right_weak_neighbor(ent)
                            )
                        )
                    ):
                        mark_boundary = True
                if (
                    not mark_boundary
                    and total < 4
                    and (bg[0] in common.GLUE_STOP_UNIGRAMS or bg[0] == "还")
                    and next_ent
                    and _is_adj_pair(ent, next_ent)
                    and len(next_ent["tokens"]) == 1
                    and len(next_ent["tokens"][0]) == 2
                    and not next_ent["tokens"][0].isascii()
                    and idx + 2 < total
                    and _is_adj_pair(next_ent, entries[idx + 2])
                    and (idx + 3 >= total or not _is_adj_pair(entries[idx + 2], entries[idx + 3]))
                ):
                    ntok = next_ent["tokens"][0]
                    r2_ent = entries[idx + 2]
                    r2tok = r2_ent["tokens"][0] if len(r2_ent["tokens"]) == 1 else ""
                    if ntok[1] in ("这", "那") and (
                        r2tok in ("这个", "那个")
                        or (
                            bg[0] in common.GLUE_STOP_UNIGRAMS
                            and len(r2tok) == 2
                            and r2tok[0] == ntok[1]
                            and r2tok in common.GENERIC_WEAK_TOKENS
                        )
                    ):
                        mark_boundary = True
                    elif (
                        ntok[1] in ("下", "过", "到", "了", "着")
                        and r2tok in ("下这", "下那", "过这", "过那", "到这", "到那", "了这", "了那", "着这", "着那")
                        and r2tok[0] == ntok[1]
                    ):
                        next_ent["is_boundary_overlap"] = True
                        r2_ent["is_boundary_overlap"] = True
                        mark_boundary = True
                if (
                    total < 4
                    and idx == 0
                    and ent["prev_ch"] == ""
                    and not bg.isascii()
                    and idx + 2 < total
                    and _is_adj_pair(ent, entries[idx + 1])
                    and _is_adj_pair(entries[idx + 1], entries[idx + 2])
                    and (idx + 3 >= total or not _is_adj_pair(entries[idx + 2], entries[idx + 3]))
                ):
                    ntok = entries[idx + 1]["tokens"][0] if len(entries[idx + 1]["tokens"]) == 1 else ""
                    r2_ent = entries[idx + 2]
                    r2tok = r2_ent["tokens"][0] if len(r2_ent["tokens"]) == 1 else ""
                    if (
                        bg[1] in ("下", "过", "到", "着")
                        and ntok == bg[1] + "了"
                        and r2tok in ("了这", "了那")
                        and _is_segment_end(r2_ent)
                    ) or (
                        bg[1] == "了"
                        and bg[0] != "了"
                        and ntok == "了" + bg[0]
                        and len(r2tok) == 2
                        and r2tok[0] == bg[0]
                        and r2tok[1] in ("这", "那")
                        and _is_segment_end(r2_ent)
                    ) or (
                        bg[1] == "一"
                        and bg[0] != "一"
                        and ntok == "一" + bg[0]
                        and len(r2tok) == 2
                        and r2tok[0] == bg[0]
                        and r2tok[1] in ("这", "那")
                        and _is_segment_end(r2_ent)
                    ) or (
                        bg[0] == "先"
                        and len(ntok) == 2
                        and not ntok.isascii()
                        and ntok[0] == bg[1]
                        and ntok[1] in ("下", "过", "到", "了", "着")
                        and r2tok in ("下这", "下那", "过这", "过那", "到这", "到那", "了这", "了那", "着这", "着那")
                        and r2tok[0] == ntok[1]
                        and _is_segment_end(r2_ent)
                    ):
                        if not entries[idx + 1]["is_boundary_overlap"]:
                            entries[idx + 1]["is_boundary_overlap"] = True
                            changed = True
                        if not r2_ent["is_boundary_overlap"]:
                            r2_ent["is_boundary_overlap"] = True
                            changed = True
                        mark_boundary = True
                if not mark_boundary and bg[1] == "了":
                    ent_seg = ent.get("seg_id")
                    ent_span = ent.get("span")
                    r2 = (
                        entries_by_span.get((ent_seg, (ent_span[0] + 2, ent_span[1] + 2)))
                        if (ent_seg is not None and ent_span is not None)
                        else None
                    )
                    if (
                        (r2 is not None and r2["adj_prev_skipped_one"] and _is_one_clf_weak_or_end(r2))
                        or (ent["adj_next_dropped_2hop_one_clf"] and ent["adj_next_dropped_2hop_weak"])
                    ):
                        mark_boundary = True
                if not mark_boundary and not bg.isascii():
                    if (
                        bg[0] == "一"
                        and prev_ent
                        and _is_adj_pair(prev_ent, ent)
                        and prev_ent["tokens"] == [bg[1] + "一"]
                        and next_ent
                        and _is_adj_pair(ent, next_ent)
                        and len(next_ent["tokens"]) == 1
                        and len(next_ent["tokens"][0]) == 2
                        and next_ent["tokens"][0][0] == bg[1]
                        and next_ent["tokens"][0][1] in ("这", "那")
                        and _has_right_weak_neighbor(next_ent)
                    ):
                        mark_boundary = True
                    elif (
                        bg[1] == "一"
                        and next_ent
                        and _is_adj_pair(ent, next_ent)
                        and next_ent["tokens"] == ["一" + bg[0]]
                        and next_ent["is_boundary_overlap"]
                    ):
                        mark_boundary = True
                if not mark_boundary and bg[1] in common.CJK_STOP_UNIGRAMS:
                    if next_ent and _is_adj_pair(ent, next_ent) and len(next_ent["tokens"]) == 1 and len(next_ent["tokens"][0]) == 2:
                        ntok = next_ent["tokens"][0]
                        if (
                            next_weak
                            and next_ent["is_generic"]
                            and (
                                (ntok[1] in ("这", "那") and _has_right_weak_neighbor(next_ent))
                                or (
                                    next_ent["is_cjk_stop_pair"]
                                    and (
                                        (
                                            idx + 2 < total
                                            and _is_adj_pair(next_ent, entries[idx + 2])
                                            and len(entries[idx + 2]["tokens"]) == 1
                                            and len(entries[idx + 2]["tokens"][0]) == 2
                                            and entries[idx + 2]["tokens"][0][1] in ("这", "那")
                                            and (
                                                _has_right_weak_neighbor(entries[idx + 2])
                                                or _is_particle_dem_weak_or_end(entries[idx + 2])
                                            )
                                        )
                                        or (
                                            len(next_ent["adj_next_dropped_tok"]) == 2
                                            and not next_ent["adj_next_dropped_tok"].isascii()
                                            and next_ent["adj_next_dropped_tok"][-1] in ("这", "那")
                                            and (
                                                next_ent["adj_next_dropped_2hop_weak"]
                                                or next_ent["adj_next_dropped_3hop_weak"]
                                                or (
                                                    next_ent.get("seg_id") is not None
                                                    and next_ent.get("span") is not None
                                                    and (
                                                        (
                                                            entries_by_span.get(
                                                                (
                                                                    next_ent["seg_id"],
                                                                    (next_ent["span"][0] + 2, next_ent["span"][1] + 2),
                                                                )
                                                            )
                                                            is not None
                                                        )
                                                        and (
                                                            (
                                                                len(
                                                                    entries_by_span[
                                                                        (
                                                                            next_ent["seg_id"],
                                                                            (
                                                                                next_ent["span"][0] + 2,
                                                                                next_ent["span"][1] + 2,
                                                                            ),
                                                                        )
                                                                    ]["tokens"]
                                                                )
                                                                == 1
                                                                and entries_by_span[
                                                                    (
                                                                        next_ent["seg_id"],
                                                                        (
                                                                            next_ent["span"][0] + 2,
                                                                            next_ent["span"][1] + 2,
                                                                        ),
                                                                    )
                                                                ]["tokens"][0]
                                                                in common.GENERIC_WEAK_TOKENS
                                                            )
                                                            or entries_by_span[
                                                                (
                                                                    next_ent["seg_id"],
                                                                    (next_ent["span"][0] + 2, next_ent["span"][1] + 2),
                                                                )
                                                            ]["is_cjk_stop_pair"]
                                                            or entries_by_span[
                                                                (
                                                                    next_ent["seg_id"],
                                                                    (next_ent["span"][0] + 2, next_ent["span"][1] + 2),
                                                                )
                                                            ]["is_aux"]
                                                            or entries_by_span[
                                                                (
                                                                    next_ent["seg_id"],
                                                                    (next_ent["span"][0] + 2, next_ent["span"][1] + 2),
                                                                )
                                                            ]["is_boundary_overlap"]
                                                            or _has_right_weak_neighbor(
                                                                entries_by_span[
                                                                    (
                                                                        next_ent["seg_id"],
                                                                        (
                                                                            next_ent["span"][0] + 2,
                                                                            next_ent["span"][1] + 2,
                                                                        ),
                                                                    )
                                                                ]
                                                            )
                                                        )
                                                    )
                                                )
                                            )
                                        )
                                    )
                                )
                            )
                        ):
                            mark_boundary = True
                        elif (
                            next_ent["is_cjk_stop_pair"]
                            and ntok[1] == "了"
                            and idx + 2 < total
                            and entries[idx + 2]["adj_prev_skipped_one"]
                            and next_ent.get("seg_id") is not None
                            and entries[idx + 2].get("seg_id") == next_ent.get("seg_id")
                            and next_ent.get("span") is not None
                            and entries[idx + 2].get("span") is not None
                            and next_ent["span"][0] + 2 == entries[idx + 2]["span"][0]
                            and _is_one_clf_weak_or_end(entries[idx + 2])
                        ):
                            mark_boundary = True
                        elif ntok[1] == "一":
                            if (
                                next_ent["is_boundary_overlap"]
                                or (
                                    idx + 2 < total
                                    and _is_adj_pair(next_ent, entries[idx + 2])
                                    and _is_one_clf_weak_or_end(entries[idx + 2])
                                )
                                or (
                                    (
                                        next_ent["adj_next_dropped_one_clf"]
                                        or (
                                            len(next_ent["adj_next_dropped_tok"]) == 2
                                            and not next_ent["adj_next_dropped_tok"].isascii()
                                            and next_ent["adj_next_dropped_tok"][0] == "一"
                                            and next_ent["adj_next_dropped_tok"][1] in _NUMERAL_ONE_CLASSIFIERS
                                        )
                                    )
                                    and (
                                        next_ent["adj_next_dropped_2hop_weak"]
                                        or next_ent["adj_next_dropped_3hop_weak"]
                                        or _has_right_weak_neighbor(next_ent)
                                    )
                                )
                            ):
                                mark_boundary = True
                    elif dtok and len(dtok) == 2 and not dtok.isascii():
                        ent_seg = ent.get("seg_id")
                        ent_span = ent.get("span")
                        r2 = (
                            entries_by_span.get((ent_seg, (ent_span[0] + 2, ent_span[1] + 2)))
                            if (ent_seg is not None and ent_span is not None)
                            else None
                        )
                        if dtok[-1] in ("这", "那") and (
                            ent["adj_next_dropped_2hop_weak"]
                            or ent["adj_next_dropped_3hop_weak"]
                            or (r2 is not None and _has_right_weak_neighbor(r2))
                        ):
                            mark_boundary = True
                        elif dtok[-1] == "一":
                            r3 = (
                                entries_by_span.get((ent_seg, (ent_span[0] + 3, ent_span[1] + 3)))
                                if (ent_seg is not None and ent_span is not None)
                                else None
                            )
                            if (
                                ent["adj_next_dropped_3hop_weak"]
                                or (ent["adj_next_dropped_2hop_one_clf"] and ent["adj_next_dropped_2hop_weak"])
                                or (r2 is not None and _is_one_clf_weak_or_end(r2))
                                or (
                                    r2 is None
                                    and r3 is not None
                                    and len(r3["tokens"]) == 1
                                    and len(r3["tokens"][0]) == 2
                                    and not r3["tokens"][0].isascii()
                                    and r3["tokens"][0][0] == dtok[0]
                                    and r3["tokens"][0][1] in ("这", "那")
                                    and (_is_segment_end(r3) or _has_right_weak_neighbor(r3))
                                )
                            ):
                                mark_boundary = True
                        elif dtok[-1] in ("了", "过", "到", "着"):
                            r3 = (
                                entries_by_span.get((ent_seg, (ent_span[0] + 3, ent_span[1] + 3)))
                                if (ent_seg is not None and ent_span is not None)
                                else None
                            )
                            if (
                                ent["adj_next_dropped_3hop_weak"]
                                or (
                                    r2 is not None
                                    and len(r2["tokens"]) == 1
                                    and r2["tokens"][0] in ("了这", "了那", "过这", "过那", "到这", "到那", "着这", "着那")
                                    and _is_particle_dem_weak_or_end(r2)
                                )
                                or (
                                    r2 is None
                                    and r3 is not None
                                    and len(r3["tokens"]) == 1
                                    and len(r3["tokens"][0]) == 2
                                    and r3["tokens"][0][0] in ("这", "那")
                                    and (
                                        r3["tokens"][0] in common.GENERIC_WEAK_TOKENS
                                        or r3["is_cjk_stop_pair"]
                                        or r3["is_aux"]
                                        or r3["is_boundary_overlap"]
                                        or _has_right_weak_neighbor(r3)
                                    )
                                )
                            ):
                                mark_boundary = True
                if not mark_boundary and _is_one_clf(ent):
                    one_left = (
                        prev_weak
                        or (ent["prev_ch"] in common.CJK_STOP_UNIGRAMS)
                        or ent["adj_prev_skipped_one"]
                    )
                    one_end = (
                        (ent["adj_prev_skipped_one"] or ent["prev_ch"] in ("这", "那"))
                        and (idx + 1 >= total or not _is_adj_pair(ent, entries[idx + 1]))
                        and not ent["adj_next_dropped_tok"]
                    )
                    if one_left and (_one_clf_right_ok(idx) or one_end):
                        mark_boundary = True
                    elif _one_clf_right_ok(idx, require_weak_anchor=True):
                        mark_boundary = True
                if (
                    not mark_boundary
                    and ent["adj_prev_dropped_one_clf"]
                    and bg[0] in _NUMERAL_ONE_CLASSIFIERS
                    and next_weak
                ):
                    mark_boundary = True
                if (
                    not mark_boundary
                    and ent["adj_next_dropped_one_clf"]
                    and bg[0] in common.CJK_STOP_UNIGRAMS
                    and bg[1] == "一"
                ):
                    ent_span = ent.get("span")
                    ent_seg = ent.get("seg_id")
                    if ent_span is not None and ent_seg is not None:
                        dropped_right_span = (ent_span[0] + 2, ent_span[1] + 2)
                        if (
                            next_ent is not None
                            and next_ent.get("seg_id") == ent_seg
                            and next_ent.get("span") == dropped_right_span
                        ):
                            if next_ent["is_boundary_overlap"] or next_ent["is_generic"] or next_ent["is_aux"]:
                                mark_boundary = True
                        else:
                            mark_boundary = True
                    elif prev_weak:
                        mark_boundary = True
                if (
                    not mark_boundary
                    and prev_ent
                    and _is_adj_pair(prev_ent, ent)
                    and _is_one_clf(prev_ent)
                    and prev_ent["is_boundary_overlap"]
                    and next_weak
                ):
                    mark_boundary = True
                if (
                    not mark_boundary
                    and prev_weak
                    and next_ent
                    and _is_adj_pair(ent, next_ent)
                    and _is_one_clf(next_ent)
                    and _one_clf_right_ok(idx + 1)
                ):
                    mark_boundary = True
                if (
                    not mark_boundary
                    and bg[1] == "一"
                    and next_ent
                    and _is_adj_pair(ent, next_ent)
                    and _is_one_clf(next_ent)
                    and (next_ent["is_boundary_overlap"] or next_ent["is_generic"])
                    and _is_one_clf_weak_or_end(next_ent)
                ):
                    mark_boundary = True
                if not mark_boundary and bg[1] == "一":
                    dtok = ent["adj_next_dropped_tok"]
                    is_dropped_one_clf = ent["adj_next_dropped_one_clf"] or (
                        len(dtok) == 2
                        and not dtok.isascii()
                        and dtok[0] == "一"
                        and dtok[1] in _NUMERAL_ONE_CLASSIFIERS
                    )
                    if is_dropped_one_clf:
                        if ent["adj_next_dropped_2hop_weak"] or ent["adj_next_dropped_3hop_weak"]:
                            mark_boundary = True
                        else:
                            ent_seg = ent.get("seg_id")
                            ent_span = ent.get("span")
                            if ent_seg is not None and ent_span is not None:
                                r2 = entries_by_span.get((ent_seg, (ent_span[0] + 2, ent_span[1] + 2)))
                                r3 = entries_by_span.get((ent_seg, (ent_span[0] + 3, ent_span[1] + 3)))
                                if (
                                    r2 is not None
                                    and (_is_weak_anchor_right(r2) or r2["adj_next_dropped_weak"])
                                ) or (
                                    r3 is not None
                                    and (r2 is None or _is_adj_pair(r2, r3))
                                    and (_is_weak_anchor_right(r3) or r3["adj_next_dropped_weak"])
                                ) or (
                                    ent["adj_next_dropped_weak"]
                                    and r2 is None
                                    and r3 is None
                                ):
                                    mark_boundary = True
                if mark_boundary:
                    ent["is_boundary_overlap"] = True
                    changed = True

    def _is_xian_after_bridge(xian_idx: int, xian_ent: Dict[str, Any]) -> bool:
        if xian_ent["prev_ch"] == "" or xian_ent["prev_ch"] in common.CJK_STOP_UNIGRAMS:
            return True
        prev_e = entries[xian_idx - 1] if xian_idx > 0 else None
        if prev_e is not None and _is_adj_pair(prev_e, xian_ent):
            ptoks = prev_e["tokens"]
            return bool(
                prev_e["is_generic"]
                or prev_e["is_boundary_overlap"]
                or (len(ptoks) == 1 and len(ptoks[0]) == 2 and ptoks[0][0] in common.CJK_STOP_UNIGRAMS)
                or (
                    prev_e["adj_prev_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                    and len(ptoks) == 1
                    and len(ptoks[0]) == 2
                    and prev_e["adj_prev_dropped_tok"][-1] == ptoks[0][0]
                )
                or (
                    xian_idx >= 2
                    and _is_adj_pair(entries[xian_idx - 2], prev_e)
                    and entries[xian_idx - 2]["is_generic"]
                    and len(entries[xian_idx - 2]["tokens"]) == 1
                    and len(entries[xian_idx - 2]["tokens"][0]) == 2
                    and len(ptoks) == 1
                    and len(ptoks[0]) == 2
                    and entries[xian_idx - 2]["tokens"][0][-1] == ptoks[0][0]
                )
            )
        dt = xian_ent["adj_prev_dropped_tok"]
        if len(dt) == 2 and not dt.isascii() and dt[-1] == "先":
            x_seg = xian_ent.get("seg_id")
            x_span = xian_ent.get("span")
            if x_seg is not None and x_span is not None:
                l3 = entries_by_span.get((x_seg, (x_span[0] - 3, x_span[1] - 3)))
                if (
                    l3 is not None
                    and l3["adj_next_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                    and l3["adj_next_dropped_tok"][-1] == dt[0]
                ):
                    return True
                l2 = entries_by_span.get((x_seg, (x_span[0] - 2, x_span[1] - 2)))
                if l2 is not None and (l2["is_generic"] or l2["is_boundary_overlap"]):
                    return True
        return False

    if total >= 4:
        x_one_x_pair_ids: Set[int] = set()
        x_one_x_pair_toks: Set[Tuple[str, str]] = set()
        for i, e in enumerate(entries):
            if e["is_code"] or e["is_generic"] or e["is_aux"] or e["is_boundary_overlap"]:
                continue
            etoks = e["tokens"]
            if (
                len(etoks) == 1
                and len(etoks[0]) == 2
                and not etoks[0].isascii()
                and etoks[0][1] == "一"
                and etoks[0][0] != "一"
                and i + 1 < total
                and _is_adj_pair(e, entries[i + 1])
                and entries[i + 1]["tokens"] == ["一" + etoks[0][0]]
            ):
                pe = entries[i - 1] if i > 0 else None
                ppe = entries[i - 2] if i > 1 else None
                nne = entries[i + 2] if i + 2 < total else None
                nnne = entries[i + 3] if i + 3 < total else None
                e_seg = e.get("seg_id")
                e_span = e.get("span")
                l2_xian = (
                    entries_by_span.get((e_seg, (e_span[0] - 2, e_span[1] - 2)))
                    if (e_seg is not None and e_span is not None)
                    else None
                )
                l3_xian = (
                    entries_by_span.get((e_seg, (e_span[0] - 3, e_span[1] - 3)))
                    if (e_seg is not None and e_span is not None)
                    else None
                )
                left_ok = (
                    e["prev_ch"] == ""
                    or e["prev_ch"] in common.CJK_STOP_UNIGRAMS
                    or (pe is not None and _is_adj_pair(pe, e) and (pe["is_generic"] or pe["is_aux"] or pe["is_boundary_overlap"]))
                    or (
                        pe is not None
                        and _is_adj_pair(pe, e)
                        and (
                            (pe["tokens"] == ["先" + etoks[0][0]] and _is_xian_after_bridge(i - 1, pe))
                            or (
                                pe["adj_prev_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                                and pe["adj_prev_dropped_tok"][-1] == pe["tokens"][0][0]
                            )
                            or (
                                ppe is not None
                                and _is_adj_pair(ppe, pe)
                                and ppe["is_generic"]
                                and len(ppe["tokens"]) == 1
                                and len(ppe["tokens"][0]) == 2
                                and ppe["tokens"][0][-1] == pe["tokens"][0][0]
                            )
                        )
                    )
                    or (
                        e["prev_ch"] == "先"
                        and e["adj_prev_dropped_tok"] == "先" + etoks[0][0]
                        and l2_xian is not None
                        and len(l2_xian["tokens"]) == 1
                        and len(l2_xian["tokens"][0]) == 2
                        and l2_xian["tokens"][0][-1] == "先"
                        and (
                            l2_xian["prev_ch"] in common.CJK_STOP_UNIGRAMS
                            or (
                                l2_xian["adj_prev_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                                and l2_xian["adj_prev_dropped_tok"][-1] == l2_xian["tokens"][0][0]
                            )
                            or (
                                l3_xian is not None
                                and _is_adj_pair(l3_xian, l2_xian)
                                and (l3_xian["is_generic"] or l3_xian["is_aux"] or l3_xian["is_boundary_overlap"])
                            )
                        )
                    )
                )
                right_ok = (
                    entries[i + 1]["next_ch"] == ""
                    or entries[i + 1]["next_ch"] in common.CJK_STOP_UNIGRAMS
                    or (nne is not None and _is_adj_pair(entries[i + 1], nne) and (nne["is_generic"] or nne["is_aux"] or nne["is_boundary_overlap"]))
                    or (
                        nne is not None
                        and _is_adj_pair(entries[i + 1], nne)
                        and (
                            (
                                nnne is not None
                                and _is_adj_pair(nne, nnne)
                                and nnne["is_generic"]
                                and len(nnne["tokens"]) == 1
                                and len(nnne["tokens"][0]) == 2
                                and nnne["tokens"][0][0] == nne["tokens"][0][1]
                            )
                            or (
                                len(nne["tokens"]) == 1
                                and len(nne["tokens"][0]) == 2
                                and nne["adj_next_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                                and nne["adj_next_dropped_tok"][0] == nne["tokens"][0][1]
                            )
                        )
                    )
                )
                if left_ok and right_ok:
                    x_one_x_pair_ids.add(id(e))
                    x_one_x_pair_ids.add(id(entries[i + 1]))
                    x_one_x_pair_toks.add((etoks[0], entries[i + 1]["tokens"][0]))
        x_one_x_chain_ids: Set[int] = set(x_one_x_pair_ids)
        if x_one_x_pair_ids:
            chain_changed = True
            while chain_changed:
                chain_changed = False
                chain_xian_toks: Set[str] = {
                    xe["tokens"][0]
                    for xe in entries
                    if id(xe) in x_one_x_chain_ids
                    and len(xe["tokens"]) == 1
                    and len(xe["tokens"][0]) == 2
                    and not xe["tokens"][0].isascii()
                    and xe["tokens"][0][0] == "先"
                }
                for i, e in enumerate(entries):
                    if id(e) in x_one_x_chain_ids or e["is_code"] or e["is_generic"] or e["is_aux"] or e["is_boundary_overlap"]:
                        continue
                    etoks = e["tokens"]
                    if len(etoks) == 1 and len(etoks[0]) == 2 and not etoks[0].isascii():
                        bg = etoks[0]
                        pe = entries[i - 1] if i > 0 else None
                        ne = entries[i + 1] if i + 1 < total else None
                        e_seg = e.get("seg_id")
                        e_span = e.get("span")
                        l3 = (
                            entries_by_span.get((e_seg, (e_span[0] - 3, e_span[1] - 3)))
                            if (e_seg is not None and e_span is not None)
                            else None
                        )
                        l4 = (
                            entries_by_span.get((e_seg, (e_span[0] - 4, e_span[1] - 4)))
                            if (l3 is None and e_seg is not None and e_span is not None)
                            else None
                        )
                        fwd_from_pair = (
                            (pe is not None and _is_adj_pair(pe, e) and id(pe) in x_one_x_pair_ids)
                            or (
                                e["prev_ch"] == "一"
                                and e["adj_prev_dropped_tok"] == "一" + bg[0]
                                and (bg[0] + "一", "一" + bg[0]) in x_one_x_pair_toks
                                and (
                                    (l3 is not None and l3["adj_next_dropped_tok"] == bg[0] + "一")
                                    or (
                                        l3 is None
                                        and l4 is not None
                                        and l4["adj_next_dropped_tok"] == "先" + bg[0]
                                        and ("先" + bg[0]) in chain_xian_toks
                                    )
                                )
                            )
                        )
                        if (
                            fwd_from_pair
                            and (
                                (
                                    bg[1] in common.CJK_STOP_UNIGRAMS
                                    and (
                                        (ne is not None and _is_adj_pair(e, ne) and len(ne["tokens"]) == 1 and len(ne["tokens"][0]) == 2 and ne["tokens"][0][0] == bg[1])
                                        or e["next_ch"] == ""
                                    )
                                )
                                or (
                                    ne is not None
                                    and _is_adj_pair(e, ne)
                                    and ne["is_generic"]
                                    and len(ne["tokens"]) == 1
                                    and len(ne["tokens"][0]) == 2
                                    and ne["tokens"][0][0] == bg[1]
                                )
                                or (
                                    (ne is None or not _is_adj_pair(e, ne))
                                    and e["adj_next_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                                    and e["adj_next_dropped_tok"][0] == bg[1]
                                )
                            )
                        ):
                            x_one_x_chain_ids.add(id(e))
                            chain_changed = True
                        elif (
                            (
                                (
                                    ne is not None
                                    and _is_adj_pair(e, ne)
                                    and (
                                        id(ne) in x_one_x_pair_ids
                                        or (
                                            id(ne) in x_one_x_chain_ids
                                            and len(ne["tokens"]) == 1
                                            and len(ne["tokens"][0]) == 2
                                            and ne["tokens"][0][0] == "先"
                                        )
                                    )
                                )
                                or (e["adj_next_dropped_tok"] == bg[1] + "一" and e["next_ch"] == "一")
                                or (bg[1] == "先" and e["adj_next_dropped_tok"] in chain_xian_toks)
                            )
                            and (
                                (
                                    bg[0] in common.CJK_STOP_UNIGRAMS
                                    and (
                                        e["prev_ch"] == ""
                                        or e["prev_ch"] in common.CJK_STOP_UNIGRAMS
                                        or (pe is not None and _is_adj_pair(pe, e) and (id(pe) in x_one_x_chain_ids or pe["is_generic"] or pe["is_aux"] or pe["is_boundary_overlap"]))
                                        or (e["adj_prev_dropped_tok"] in common.GENERIC_WEAK_TOKENS and e["adj_prev_dropped_tok"][-1] == bg[0])
                                    )
                                )
                                or (
                                    pe is not None
                                    and _is_adj_pair(pe, e)
                                    and (pe["is_generic"] or pe["is_boundary_overlap"] or id(pe) in x_one_x_chain_ids)
                                    and len(pe["tokens"]) == 1
                                    and len(pe["tokens"][0]) == 2
                                    and pe["tokens"][0][-1] == bg[0]
                                )
                                or (
                                    e["adj_prev_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                                    and e["adj_prev_dropped_tok"][-1] == bg[0]
                                )
                                or (
                                    bg[0] == "先"
                                    and (
                                        _is_xian_after_bridge(i, e)
                                        or (
                                            pe is not None
                                            and _is_adj_pair(pe, e)
                                            and (
                                                id(pe) in x_one_x_chain_ids
                                                or (
                                                    i >= 2
                                                    and _is_adj_pair(entries[i - 2], pe)
                                                    and id(entries[i - 2]) in x_one_x_chain_ids
                                                    and len(entries[i - 2]["tokens"]) == 1
                                                    and len(entries[i - 2]["tokens"][0]) == 2
                                                    and len(pe["tokens"]) == 1
                                                    and len(pe["tokens"][0]) == 2
                                                    and entries[i - 2]["tokens"][0][-1] == pe["tokens"][0][0]
                                                )
                                            )
                                        )
                                    )
                                )
                            )
                        ):
                            x_one_x_chain_ids.add(id(e))
                            chain_changed = True
        xian_cand_ids: Set[int] = set()
        for i, e in enumerate(entries):
            if (
                id(e) in x_one_x_chain_ids
                or e["is_code"]
                or e["is_generic"]
                or e["is_aux"]
                or e["is_boundary_overlap"]
            ):
                continue
            etoks = e["tokens"]
            if (
                len(etoks) == 1
                and len(etoks[0]) == 2
                and not etoks[0].isascii()
                and etoks[0][0] == "先"
                and i + 1 < total
                and _is_adj_pair(e, entries[i + 1])
                and _is_xian_after_bridge(i, e)
            ):
                ne = entries[i + 1]
                ne_toks = ne["tokens"]
                is_bare_redup_dem = (
                    len(ne_toks) == 1
                    and ne_toks[0] == etoks[0][1] * 2
                    and i + 2 < total
                    and _is_adj_pair(ne, entries[i + 2])
                    and len(entries[i + 2]["tokens"]) == 1
                    and len(entries[i + 2]["tokens"][0]) == 2
                    and not entries[i + 2]["tokens"][0].isascii()
                    and entries[i + 2]["tokens"][0][0] == etoks[0][1]
                    and entries[i + 2]["tokens"][0][1] in ("这", "那")
                    and _has_right_weak_neighbor(entries[i + 2])
                )
                if (
                    len(ne_toks) == 1
                    and len(ne_toks[0]) == 2
                    and not ne_toks[0].isascii()
                    and (
                        (ne["is_boundary_overlap"] and ne_toks[0][1] in ("一", "了", "下", "过", "到", "着", "这", "那"))
                        or (
                            ne["is_generic"]
                            and ne_toks[0][1] == "了"
                            and i + 2 < total
                            and _is_adj_pair(ne, entries[i + 2])
                            and entries[i + 2]["tokens"] == ["了" + etoks[0][1]]
                        )
                        or (
                            ne["is_generic"]
                            and ne_toks[0][1] in ("这", "那")
                            and i + 2 < total
                            and _is_adj_pair(ne, entries[i + 2])
                            and entries[i + 2]["tokens"] in (["这一"], ["那一"])
                        )
                        or is_bare_redup_dem
                    )
                ):
                    xian_cand_ids.add(id(e))
                    if is_bare_redup_dem:
                        xian_cand_ids.add(id(ne))
                    pe = entries[i - 1] if i > 0 else None
                    if (
                        pe is not None
                        and _is_adj_pair(pe, e)
                        and not pe["is_code"]
                        and not pe["is_generic"]
                        and not pe["is_aux"]
                        and not pe["is_boundary_overlap"]
                        and len(pe["tokens"]) == 1
                        and len(pe["tokens"][0]) == 2
                        and pe["tokens"][0][-1] == "先"
                    ):
                        xian_cand_ids.add(id(pe))
        xian_cand_toks: Set[str] = {
            xe["tokens"][0]
            for xe in entries
            if (id(xe) in xian_cand_ids or id(xe) in x_one_x_chain_ids)
            and len(xe["tokens"]) == 1
            and len(xe["tokens"][0]) == 2
            and not xe["tokens"][0].isascii()
            and xe["tokens"][0][0] == "先"
        }
        if xian_cand_toks:
            for i, e in enumerate(entries):
                if (
                    id(e) in x_one_x_chain_ids
                    or id(e) in xian_cand_ids
                    or e["is_code"]
                    or e["is_generic"]
                    or e["is_aux"]
                    or e["is_boundary_overlap"]
                ):
                    continue
                etoks = e["tokens"]
                if len(etoks) == 1 and len(etoks[0]) == 2 and not etoks[0].isascii() and etoks[0][1] == "先":
                    bg = etoks[0]
                    pe = entries[i - 1] if i > 0 else None
                    left_bridge_ok = (
                        e["prev_ch"] in common.CJK_STOP_UNIGRAMS
                        or (
                            pe is not None
                            and _is_adj_pair(pe, e)
                            and (
                                pe["is_generic"]
                                or pe["is_aux"]
                                or pe["is_boundary_overlap"]
                                or id(pe) in x_one_x_chain_ids
                                or id(pe) in xian_cand_ids
                            )
                        )
                        or (
                            e["adj_prev_dropped_tok"] in common.GENERIC_WEAK_TOKENS
                            and e["adj_prev_dropped_tok"][-1] == bg[0]
                        )
                    )
                    if left_bridge_ok and e["adj_next_dropped_tok"] in xian_cand_toks:
                        xian_cand_ids.add(id(e))
        if xian_cand_ids and all(
            e["is_generic"]
            or e["is_aux"]
            or e["is_boundary_overlap"]
            or id(e) in x_one_x_chain_ids
            or id(e) in xian_cand_ids
            for e in entries
        ):
            x_one_x_chain_ids.update(xian_cand_ids)
        if x_one_x_chain_ids and all(
            e["is_generic"] or e["is_aux"] or e["is_boundary_overlap"] or id(e) in x_one_x_chain_ids
            for e in entries
        ):
            for e in entries:
                if id(e) in x_one_x_chain_ids:
                    e["is_boundary_overlap"] = True

    if (
        total == 3
        and len(entries) == 3
        and not any(e["is_code"] for e in entries)
        and _is_adj_pair(entries[0], entries[1])
        and _is_adj_pair(entries[1], entries[2])
    ):
        e0, e1, e2 = entries[0], entries[1], entries[2]
        t0 = e0["tokens"][0] if len(e0["tokens"]) == 1 else ""
        t1 = e1["tokens"][0] if len(e1["tokens"]) == 1 else ""
        t2 = e2["tokens"][0] if len(e2["tokens"]) == 1 else ""
        if (
            e0["is_generic"]
            and len(t2) == 2
            and not t2.isascii()
            and t2[0] in common._GENERIC_FILLER_PARTICLE_HEADS
            and t2[1] in common._TRAILING_SENTENCE_PARTICLES
            and t2 not in common._LEXICAL_PARTICLE_END_NOUNS
        ):
            e1["is_boundary_overlap"] = True
            e2["is_boundary_overlap"] = True
        elif (
            len(t0) == 2
            and not t0.isascii()
            and t0[0] in common.GLUE_STOP_UNIGRAMS
            and len(t1) == 2
            and not t1.isascii()
            and t1[0] in common._GENERIC_FILLER_PARTICLE_HEADS
            and t1[1] in common._TRAILING_SENTENCE_PARTICLES
            and t1 not in common._LEXICAL_PARTICLE_END_NOUNS
            and e2["is_generic"]
        ):
            e0["is_boundary_overlap"] = True
            e1["is_boundary_overlap"] = True
        elif (
            len(t0) == 2
            and not t0.isascii()
            and t0[0] in common._GENERIC_FILLER_PARTICLE_HEADS
            and t0[1] in common._TRAILING_SENTENCE_PARTICLES
            and t0 not in common._LEXICAL_PARTICLE_END_NOUNS
            and e2["is_generic"]
        ):
            e0["is_boundary_overlap"] = True
            e1["is_boundary_overlap"] = True
    elif (
        total == 1
        and len(entries) == 1
        and not entries[0]["is_code"]
        and len(entries[0]["tokens"]) == 1
    ):
        tok = entries[0]["tokens"][0]
        if (
            len(tok) == 3
            and not tok.isascii()
            and tok[0] in common._GENERIC_FILLER_PARTICLE_HEADS
            and tok[1] in common._TRAILING_SENTENCE_PARTICLES
            and tok[:2] not in common._LEXICAL_PARTICLE_END_NOUNS
            and tok[1:] in common.GENERIC_WEAK_TOKENS
        ):
            entries[0]["raw_generic"] = True
            entries[0]["is_generic"] = True

    if eff_total < 4:
        has_non_stop_content = any(
            (not e["is_generic"])
            and (not e["is_aux"])
            and (not e["is_boundary_overlap"])
            and (not e["is_cjk_stop_pair"])
            and (e["is_code"] or any(len(t) >= 2 for t in e["tokens"]))
            for e in entries
        )
        if has_non_stop_content:
            for e in entries:
                if (
                    e["is_cjk_stop_pair"]
                    and (not e["raw_generic"])
                    and not any(ch in common.GLUE_STOP_UNIGRAMS for ch in e["tokens"][0])
                ):
                    e["is_generic"] = False

    for ent in entries:
        toks = ent["tokens"]
        is_code = ent["is_code"]
        is_generic = ent["is_generic"]
        is_aux = ent["is_aux"]
        is_boundary_overlap = ent["is_boundary_overlap"]

        if is_code:
            code_total += 1
            if any(_is_strict_code_token(t) for t in toks):
                strict_code_groups.append(ent)
        if not is_generic and not is_boundary_overlap:
            non_generic_total += 1
            if not is_aux:
                non_aux_non_generic_total += 1

        if (not is_generic) and (not is_aux) and (not is_boundary_overlap) and (is_code or any(len(t) >= 2 for t in toks)):
            has_real_concept = True

    return {
        "entries": entries,
        "total": total,
        "gate_total": gate_total,
        "non_generic_total": non_generic_total,
        "non_aux_non_generic_total": non_aux_non_generic_total,
        "code_total": code_total,
        "strict_code_groups": strict_code_groups,
        "has_real_concept": has_real_concept,
    }


def _score_token_groups_against_fields(
    query_groups: List[Any],
    title_set: Set[str],
    core_set: Set[str],
    meta_set: Set[str],
    foil_set: Set[str],
    high_df_tokens: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """正反通道完全独立计分：即使正向字段命中了普通词（如「今天」），反例通道仍能独立评估整句覆盖率！"""
    if not query_groups:
        return {
            "cov_score": 0.0,
            "foil_cov": 0.0,
            "pos_hits": 0,
            "dist_pos_hits": 0,
            "max_dist_weight": 0.0,
            "non_generic_total": 0,
            "non_aux_non_generic_total": 0,
            "matched_non_aux_hits": 0,
            "matched_non_aux_non_high_df_hits": 0,
            "max_non_aux_non_high_df_weight": 0.0,
            "non_high_df_pos_hits": 0,
            "max_non_high_df_weight": 0.0,
            "has_core_non_high_df_hit": False,
            "foil_hits": 0,
            "dist_foil_hits": 0,
            "code_total": 0,
            "code_pos_matched": 0,
            "code_foil_matched": 0,
            "has_real_concept": False,
            "only_foil": False,
        }

    q_info = _analyze_query_groups(query_groups, high_df_tokens=high_df_tokens)
    pos_union = title_set | core_set | meta_set
    total = q_info.get("gate_total", q_info["total"])

    weighted_sum = 0.0
    foil_weight_sum = 0.0
    pos_hits = 0
    dist_pos_hits = 0
    max_dist_weight = 0.0
    matched_non_aux_hits = 0
    matched_non_aux_non_high_df_hits = 0
    max_non_aux_non_high_df_weight = 0.0
    non_high_df_pos_hits = 0
    max_non_high_df_weight = 0.0
    has_core_non_high_df_hit = False
    foil_hits = 0
    dist_foil_hits = 0
    code_total = q_info["code_total"]
    code_pos_matched = 0
    code_foil_matched = 0
    regular_pos_hits = 0
    regular_foil_hits = 0

    regular_entries = [g for g in q_info["entries"] if not g.get("is_cross_bg")]
    cross_entries = [g for g in q_info["entries"] if g.get("is_cross_bg")]

    for g in regular_entries + cross_entries:
        is_cross_bg = bool(g.get("is_cross_bg", False))
        toks = g["tokens"]
        req_all = g["require_all"]
        is_code = g["is_code"]
        is_generic = g["is_generic"]
        is_aux = g["is_aux"]
        is_high_df = g["is_high_df"]
        is_boundary_overlap = bool(g.get("is_boundary_overlap", False))
        eff_weak = is_generic or is_boundary_overlap

        # 1. 正向字段独立计分（跨词界二元组仅在至少命中一个非跨界词组时计入，杜绝无锚点虚增）
        if (not is_cross_bg) or regular_pos_hits > 0:
            hit_title = _group_matches(toks, req_all, title_set)
            hit_core = _group_matches(toks, req_all, core_set)
            hit_meta = _group_matches(toks, req_all, meta_set)
            hit_pos_cross = hit_title or hit_core or hit_meta or _group_matches(toks, req_all, pos_union)
        else:
            hit_title = hit_core = hit_meta = hit_pos_cross = False

        if hit_title:
            w = 1.0
        elif hit_core:
            w = 0.88
        elif hit_meta:
            w = 0.72
        elif hit_pos_cross:
            w = 0.78
        else:
            w = 0.0

        if hit_pos_cross:
            if not is_cross_bg:
                regular_pos_hits += 1
            pos_hits += 1
            if not eff_weak:
                dist_pos_hits += 1
                if w > max_dist_weight:
                    max_dist_weight = w
                if not is_aux:
                    matched_non_aux_hits += 1
                if not is_high_df:
                    non_high_df_pos_hits += 1
                    if w > max_non_high_df_weight:
                        max_non_high_df_weight = w
                    if not is_aux:
                        matched_non_aux_non_high_df_hits += 1
                        if w > max_non_aux_non_high_df_weight:
                            max_non_aux_non_high_df_weight = w
                        if hit_title or hit_core:
                            has_core_non_high_df_hit = True
            if is_code:
                code_pos_matched += 1
            if eff_weak:
                w *= 0.35
            weighted_sum += w

        # 2. 反例字段独立计分（反例常为整句摘录的 AI 初稿原文，不对普通连接二元组降权以免漏中整句引文！）
        if ((not is_cross_bg) or regular_foil_hits > 0) and _group_matches(toks, req_all, foil_set):
            if not is_cross_bg:
                regular_foil_hits += 1
            foil_hits += 1
            foil_is_weak = (not is_code) and all(t in ("时候", "事情", "东西", "问题", "方面", "情况", "一个", "这个", "那个", "自己", "我们", "他们") for t in toks)
            if not foil_is_weak:
                dist_foil_hits += 1
            if is_code:
                code_foil_matched += 1
            foil_weight_sum += 0.35 if foil_is_weak else 1.0

    return {
        "cov_score": weighted_sum / float(total),
        "foil_cov": foil_weight_sum / float(total),
        "pos_hits": pos_hits,
        "dist_pos_hits": dist_pos_hits,
        "max_dist_weight": max_dist_weight,
        "non_generic_total": q_info["non_generic_total"],
        "non_aux_non_generic_total": q_info["non_aux_non_generic_total"],
        "matched_non_aux_hits": matched_non_aux_hits,
        "matched_non_aux_non_high_df_hits": matched_non_aux_non_high_df_hits,
        "max_non_aux_non_high_df_weight": max_non_aux_non_high_df_weight,
        "non_high_df_pos_hits": non_high_df_pos_hits,
        "max_non_high_df_weight": max_non_high_df_weight,
        "has_core_non_high_df_hit": has_core_non_high_df_hit,
        "foil_hits": foil_hits,
        "dist_foil_hits": dist_foil_hits,
        "code_total": code_total,
        "code_pos_matched": code_pos_matched,
        "code_foil_matched": code_foil_matched,
        "has_real_concept": bool(q_info["has_real_concept"]),
        "only_foil": (pos_hits == 0) and (foil_hits > 0),
    }


def _passes_positive_gate(stats: Dict[str, Any], total_groups: int) -> Tuple[bool, float]:
    dist_hits = stats["dist_pos_hits"]
    non_high_df_hits = stats.get("non_high_df_pos_hits", dist_hits)
    cov = stats["cov_score"]
    code_total = stats["code_total"]
    code_matched = stats["code_pos_matched"]

    if dist_hits == 0 or non_high_df_hits < 1:
        return False, 0.0
    if (
        total_groups >= 2
        and (not stats.get("has_real_concept", True))
        and stats.get("non_aux_non_generic_total", 0) > 0
    ):
        return False, 0.0
    if (
        stats.get("non_aux_non_generic_total", 0) > 0
        and stats.get("matched_non_aux_non_high_df_hits", non_high_df_hits) < 1
    ):
        return False, 0.0
    if stats.get("non_aux_non_generic_total", 0) == 0:
        if total_groups >= 4:
            if (
                stats.get("non_generic_total", 0) < math.ceil(total_groups * 0.75)
                or dist_hits < 2
            ):
                return False, 0.0
        elif stats.get("non_generic_total", total_groups) < total_groups:
            return False, 0.0
    if code_total > 0:
        if code_total <= 2 and code_matched < code_total:
            return False, 0.0
        if code_total >= 3 and code_matched < math.ceil(code_total * 2 / 3):
            return False, 0.0

    if total_groups <= 5:
        min_cov = 0.32
    else:
        # 长问句正式命中必须有 ≥2 个非泛化实词且满足覆盖率，防止填充二元组冒充正式命中（P0-6）
        if dist_hits < 2:
            return False, 0.0
        min_cov = 0.20 if dist_hits >= 3 else 0.28

    if cov < min_cov:
        return False, 0.0

    effective_cov = max(cov, 0.32) if (total_groups > 5 and dist_hits >= 3) else cov
    return True, effective_cov


def _passes_low_confidence_gate(stats: Dict[str, Any], total_groups: int) -> Tuple[bool, float]:
    """自然语言长问句（≥4 个词组）的低置信放宽门：需命中高 IDF 非泛化实词（标题/正文/标签 ≥0.72），
    防超长口语问句仅命中「处理/结果」等辅助词，且代号校验通过；独立进入 `[⚪ 低置信候选]` 通道。"""
    if total_groups < 4:
        return False, 0.0
    non_high_df_hits = stats.get("non_high_df_pos_hits", stats["dist_pos_hits"])
    max_nh_w = stats.get("max_non_high_df_weight", stats.get("max_dist_weight", 0.0))
    if stats["dist_pos_hits"] < 1 or non_high_df_hits < 1:
        return False, 0.0
    if (
        total_groups >= 2
        and (not stats.get("has_real_concept", True))
        and stats.get("non_aux_non_generic_total", 0) > 0
    ):
        return False, 0.0
    if (
        stats.get("non_aux_non_generic_total", 0) > 0
        and stats.get("matched_non_aux_non_high_df_hits", non_high_df_hits) < 1
    ):
        return False, 0.0
    if stats.get("non_aux_non_generic_total", 0) == 0:
        return False, 0.0
    if max_nh_w < 0.72:
        return False, 0.0
    if stats.get("non_aux_non_generic_total", 0) > 0:
        eff_hits = stats.get("matched_non_aux_non_high_df_hits", non_high_df_hits)
        eff_total = max(1, stats["non_aux_non_generic_total"])
        eff_max_w = stats.get("max_non_aux_non_high_df_weight", max_nh_w)
    else:
        eff_hits = non_high_df_hits
        eff_total = max(1, stats.get("non_generic_total", total_groups))
        eff_max_w = max_nh_w
    if eff_hits < 1 or eff_max_w < 0.72:
        return False, 0.0
    if eff_hits == 1 and eff_max_w < 1.0 and (eff_hits / float(eff_total)) < 0.20:
        return False, 0.0
    code_total = stats["code_total"]
    code_matched = stats["code_pos_matched"]
    if code_total > 0:
        if code_total <= 2 and code_matched < code_total:
            return False, 0.0
        if code_total >= 3 and code_matched < math.ceil(code_total * 2 / 3):
            return False, 0.0
    if stats["cov_score"] * float(total_groups) < 0.68 or stats["cov_score"] < 0.02:
        return False, 0.0
    return True, max(stats["cov_score"], 0.26)


def _passes_pure_foil_gate(stats: Dict[str, Any], total_groups: int) -> Tuple[bool, float]:
    if stats["dist_foil_hits"] == 0:
        return False, 0.0
    code_total = stats["code_total"]
    if code_total > 0:
        req_code = code_total if code_total <= 2 else math.ceil(code_total * 2 / 3)
        if stats["code_foil_matched"] < req_code:
            return False, 0.0
    f_cov = stats["foil_cov"]
    if total_groups >= 2 and f_cov < 0.65:
        return False, 0.0
    if total_groups == 1 and f_cov < 0.50:
        return False, 0.0
    return True, 0.28 + 0.18 * min(1.0, f_cov)


def _compute_high_df_tokens_from_conn(
    conn: sqlite3.Connection,
    flat_tokens: List[str],
    include_guides: bool,
) -> Tuple[int, Set[str]]:
    if include_guides:
        total_row = conn.execute("SELECT COUNT(*) FROM docs_meta").fetchone()
    else:
        total_row = conn.execute(
            "SELECT COUNT(*) FROM docs_meta WHERE COALESCE(doc_type, '') != 'Guide'"
        ).fetchone()
    total_docs = int(total_row[0] or 0) if total_row else 0
    high_df: Set[str] = set()
    if total_docs < HIGH_DF_MIN_DOCS:
        return total_docs, high_df

    for tok in flat_tokens:
        safe_tok = tok.replace('"', "").strip()
        if not safe_tok:
            continue
        try:
            if include_guides:
                df_row = conn.execute(
                    "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?",
                    (f'{{title_tok core_tok meta_tok}} : "{safe_tok}"',),
                ).fetchone()
            else:
                df_row = conn.execute(
                    "SELECT COUNT(*) FROM docs_fts f LEFT JOIN docs_meta m ON m.path = f.path "
                    "WHERE docs_fts MATCH ? AND COALESCE(m.doc_type, '') != 'Guide'",
                    (f'{{title_tok core_tok meta_tok}} : "{safe_tok}"',),
                ).fetchone()
            df = int(df_row[0] or 0) if df_row else 0
        except sqlite3.Error:
            df = 0
        if df >= HIGH_DF_MIN_COUNT and (df / float(total_docs)) > HIGH_DF_MAX_RATIO:
            high_df.add(tok)
    return total_docs, high_df


def search_fts_leg(
    root: str,
    snap_dir: str,
    strict_snap: bool,
    flat_tokens: List[str],
    query_groups: List[Dict[str, Any]],
    include_guides: bool = False,
    target_pos_hits: int = 40,
    df_context: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str], List[str], bool]:
    """左腿：正反独立列查询 + 正反独立 BM25 归一化基准（单篇高频反例绝不能拉低正向分数！）+ 截断状态上报。"""
    fts_path = os.path.join(snap_dir, "_fts.db")
    if not os.path.isfile(fts_path):
        if strict_snap:
            return {}, f"SNAPSHOT_EVICTED: 快照 FTS 缺失 `{fts_path}`", [], False
        fts_path = os.path.join(root, "_fts.db")
    if not os.path.isfile(fts_path):
        return {}, f"索引文件缺失：{fts_path}", [], False
    if not flat_tokens:
        return {}, None, [], False

    match_expr = common.build_fts_match_expr(flat_tokens)
    if not match_expr:
        return {}, None, [], False

    pos_match_expr = f"{{title_tok core_tok meta_tok}} : ({match_expr})"
    foil_match_expr = f"foil_tok : ({match_expr})"

    total_groups = max(
        len(query_groups),
        max((int(g.get("native_total") or 0) for g in query_groups if isinstance(g, dict)), default=0),
    )
    accepted_pos: Dict[str, Dict[str, Any]] = {}
    accepted_low: Dict[str, Dict[str, Any]] = {}
    accepted_foil: Dict[str, Dict[str, Any]] = {}
    scan_notes: List[str] = []
    any_truncated = False

    try:
        conn = sqlite3.connect(_sqlite_ro_uri(fts_path), uri=True)
        try:
            df_tokens = list(dict.fromkeys(list(flat_tokens) + _extract_cross_tokens(query_groups)))
            total_docs, high_df_tokens = _compute_high_df_tokens_from_conn(conn, df_tokens, include_guides)
            if df_context is not None:
                df_context["total_docs"] = total_docs
                df_context["high_df_tokens"] = high_df_tokens
                df_context["fts_path"] = fts_path

            sql = """
                SELECT
                    f.path,
                    bm25(docs_fts, 0.0, 4.0, 3.0, 2.0, 0.6) AS bscore,
                    f.title_tok,
                    f.core_tok,
                    f.meta_tok,
                    f.foil_tok,
                    COALESCE(m.doc_type, '')
                FROM docs_fts f
                LEFT JOIN docs_meta m ON m.path = f.path
                WHERE docs_fts MATCH ?
                ORDER BY bscore ASC
            """

            max_abs_bm25_pos = 0.0
            max_abs_bm25_low = 0.0
            max_abs_bm25_foil = 0.0

            # 通道 A：正向列独立检索（强命中与低置信候选分开归一化，绝不让强命中拉高 BM25 基准吞掉低置信候选！）
            cur_pos = conn.execute(sql, (pos_match_expr,))
            scanned_pos = 0
            pos_cap = 5000
            pos_truncated = False
            while True:
                batch = cur_pos.fetchmany(200)
                if not batch:
                    break
                for path, bscore, title_tok, core_tok, meta_tok, foil_tok, dtype in batch:
                    scanned_pos += 1
                    if scanned_pos > pos_cap:
                        pos_truncated = True
                        break
                    if dtype == "Guide" and not include_guides:
                        continue
                    abs_b = abs(float(bscore))
                    t_set = set((title_tok or "").split())
                    c_set = set((core_tok or "").split())
                    m_set = set((meta_tok or "").split())
                    f_set = set((foil_tok or "").split())
                    stats = _score_token_groups_against_fields(
                        query_groups, t_set, c_set, m_set, f_set, high_df_tokens=high_df_tokens
                    )
                    ok_pos, eff_cov = _passes_positive_gate(stats, total_groups)
                    if ok_pos:
                        if abs_b > max_abs_bm25_pos:
                            max_abs_bm25_pos = abs_b
                        accepted_pos[path] = {
                            "raw_cov": eff_cov,
                            "abs_bm25": abs_b,
                            "only_foil": False,
                            "low_confidence": False,
                            "has_core_non_high_df_hit": bool(stats.get("has_core_non_high_df_hit")),
                        }
                    else:
                        ok_low, eff_low = _passes_low_confidence_gate(stats, total_groups)
                        if ok_low and len(accepted_low) < 25:
                            if abs_b > max_abs_bm25_low:
                                max_abs_bm25_low = abs_b
                            accepted_low[path] = {
                                "raw_cov": eff_low,
                                "abs_bm25": abs_b,
                                "only_foil": False,
                                "low_confidence": True,
                                "has_core_non_high_df_hit": bool(stats.get("has_core_non_high_df_hit")),
                            }
                if pos_truncated or len(accepted_pos) >= target_pos_hits:
                    break
            if pos_truncated:
                any_truncated = True
                scan_notes.append(f"正向 FTS 候选超过 {pos_cap} 条已截断扫描")

            # 通道 B：反例列独立检索与独立 BM25 基准（只跳过已合格进入 accepted_pos/accepted_low 的路径！）
            cur_foil = conn.execute(sql, (foil_match_expr,))
            scanned_foil = 0
            foil_cap = 1000
            foil_truncated = False
            while True:
                batch = cur_foil.fetchmany(200)
                if not batch:
                    break
                for path, bscore, title_tok, core_tok, meta_tok, foil_tok, dtype in batch:
                    scanned_foil += 1
                    if scanned_foil > foil_cap:
                        foil_truncated = True
                        break
                    if path in accepted_pos or path in accepted_low:
                        continue
                    if dtype == "Guide" and not include_guides:
                        continue
                    abs_b = abs(float(bscore))
                    if abs_b > max_abs_bm25_foil:
                        max_abs_bm25_foil = abs_b
                    t_set = set((title_tok or "").split())
                    c_set = set((core_tok or "").split())
                    m_set = set((meta_tok or "").split())
                    f_set = set((foil_tok or "").split())
                    stats = _score_token_groups_against_fields(
                        query_groups, t_set, c_set, m_set, f_set, high_df_tokens=high_df_tokens
                    )
                    ok_foil, base_f = _passes_pure_foil_gate(stats, total_groups)
                    if ok_foil and len(accepted_foil) < 20:
                        accepted_foil[path] = {
                            "raw_cov": base_f,
                            "abs_bm25": abs_b,
                            "only_foil": True,
                        }
                if foil_truncated or len(accepted_foil) >= 20:
                    break
            if foil_truncated and not accepted_pos:
                any_truncated = True
                scan_notes.append(f"反例 FTS 候选超过 {foil_cap} 条已截断扫描")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {}, f"FTS5 索引读取异常：{exc}", scan_notes, False

    accepted: Dict[str, Dict[str, Any]] = {}
    for path, info in accepted_pos.items():
        bm25_norm = (info["abs_bm25"] / max_abs_bm25_pos) if max_abs_bm25_pos > 1e-4 else 1.0
        leg_score = info["raw_cov"] * (0.75 + 0.25 * bm25_norm)
        if leg_score >= 0.24:
            accepted[path] = {
                "fts_score": leg_score,
                "only_foil": False,
                "low_confidence": False,
                "has_core_non_high_df_hit": bool(info.get("has_core_non_high_df_hit")),
            }

    # 低置信候选走独立归一化，不因强命中抬高 max_abs_bm25_pos 而被 >=0.24 误杀
    for path, info in accepted_low.items():
        if path in accepted:
            continue
        bm25_norm = (info["abs_bm25"] / max_abs_bm25_low) if max_abs_bm25_low > 1e-4 else 1.0
        leg_score = max(0.24, info["raw_cov"] * (0.75 + 0.25 * bm25_norm))
        accepted[path] = {
            "fts_score": leg_score,
            "only_foil": False,
            "low_confidence": True,
            "has_core_non_high_df_hit": bool(info.get("has_core_non_high_df_hit")),
        }

    for path, info in accepted_foil.items():
        if path in accepted:
            continue
        bm25_norm = (info["abs_bm25"] / max_abs_bm25_foil) if max_abs_bm25_foil > 1e-4 else 1.0
        leg_score = info["raw_cov"] * (0.85 + 0.15 * bm25_norm)
        if leg_score >= 0.24:
            accepted[path] = {"fts_score": leg_score, "only_foil": True}

    return accepted, None, scan_notes, any_truncated


def search_scratch_live(
    root: str,
    query_groups: List[Dict[str, Any]],
    high_df_tokens: Optional[Set[str]] = None,
) -> Tuple[List[Tuple[float, bool, Dict[str, Any]]], List[str]]:
    if not query_groups:
        return [], []
    items, scratch_errors = common.load_scratch_items_with_errors(root)
    hits: List[Tuple[float, bool, Dict[str, Any]]] = []
    raw_group_count = len(query_groups)
    total_groups = max(
        raw_group_count,
        max((int(g.get("native_total") or 0) for g in query_groups if isinstance(g, dict)), default=0),
    )

    tokenized_items: List[Tuple[Dict[str, Any], Set[str], Set[str], Set[str]]] = []
    for it in items:
        sec = it.get("sections") or common.parse_structured_sections("Record", it["body"])
        title_like = f"{it['bot']} {it['kind']} {it['target']} {' '.join(it['tags'])}"
        pos_body = "\n".join(filter(None, [sec.get("verbatim", ""), sec.get("exchange_user", ""), sec.get("my_final", ""), sec.get("main_body", "")]))
        foil_body = "\n".join(filter(None, [sec.get("ai_draft", ""), sec.get("target_foil", ""), sec.get("exchange_ai", "")]))

        t_set = set(common.tokenize_for_index(title_like).split())
        c_set = set(common.tokenize_for_index(pos_body).split())
        f_set = set(common.tokenize_for_index(foil_body).split())
        tokenized_items.append((it, t_set, c_set, f_set))

    base_high_df: Set[str] = set(high_df_tokens or ())
    scratch_high_df: Set[str] = set()
    if len(tokenized_items) >= HIGH_DF_MIN_DOCS:
        q_toks = {t for grp in query_groups for t in _normalize_group(grp)["tokens"] if t}
        q_toks.update(_extract_cross_tokens(query_groups))
        n_items = float(len(tokenized_items))
        for tok in q_toks:
            df = sum(1 for _, ts, cs, _ in tokenized_items if tok in ts or tok in cs)
            if df >= HIGH_DF_MIN_COUNT and (df / n_items) > HIGH_DF_MAX_RATIO:
                scratch_high_df.add(tok)
    eff_high_df: Set[str] = base_high_df | scratch_high_df

    for it, t_set, c_set, f_set in tokenized_items:
        stats = _score_token_groups_against_fields(
            query_groups, t_set, c_set, set(), f_set, high_df_tokens=eff_high_df
        )
        ok_pos, eff_cov = _passes_positive_gate(stats, total_groups)
        # 短精确关键词检索（<=3 组且全部非泛词 100% 命中今日暂存、且未被 _fts.db 判为高 DF）不被同日多条同类暂存便签误杀
        if (
            (not ok_pos)
            and total_groups <= 3
            and scratch_high_df
        ):
            stats_base = _score_token_groups_against_fields(
                query_groups, t_set, c_set, set(), f_set, high_df_tokens=base_high_df
            )
            if (
                stats_base.get("non_generic_total", 0) > 0
                and stats_base["dist_pos_hits"] == stats_base["non_generic_total"]
                and (
                    stats_base.get("non_aux_non_generic_total", 0) > 0
                    or stats_base.get("non_generic_total", 0) == raw_group_count
                )
                and (
                    stats_base.get("non_aux_non_generic_total", 0) == 0
                    or stats_base.get("matched_non_aux_non_high_df_hits", 0)
                    == stats_base.get("non_aux_non_generic_total", 0)
                )
            ):
                ok_base, cov_base = _passes_positive_gate(stats_base, total_groups)
                if ok_base:
                    ok_pos, eff_cov = True, cov_base
                    stats = stats_base
        if ok_pos:
            it_copy = dict(it)
            it_copy["low_confidence"] = False
            hits.append((eff_cov, False, it_copy))
        else:
            ok_low, eff_low = _passes_low_confidence_gate(stats, total_groups)
            if ok_low:
                it_copy = dict(it)
                it_copy["low_confidence"] = True
                hits.append((eff_low, False, it_copy))
            else:
                ok_foil, score_f = _passes_pure_foil_gate(stats, total_groups)
                if ok_foil:
                    it_copy = dict(it)
                    it_copy["low_confidence"] = False
                    hits.append((score_f, True, it_copy))

    hits.sort(key=lambda x: (not x[1], not bool(x[2].get("low_confidence")), x[0]), reverse=True)
    return hits, scratch_errors


def _resolve_terminal_successors(start_path: str, index_map: Dict[str, Dict[str, Any]]) -> Tuple[List[str], bool]:
    meta = index_map.get(start_path) or {}
    direct = list(meta.get("superseded_by") or [])
    if not direct:
        return [], False

    terminals: List[str] = []
    visited: Set[str] = {start_path}
    queue = list(direct)
    saw_cycle = False

    while queue:
        cur = queue.pop(0)
        if cur in visited:
            saw_cycle = True
            continue
        visited.add(cur)
        cmeta = index_map.get(cur)
        raw_out = list(cmeta.get("superseded_by") or []) if cmeta else []
        if not raw_out:
            if cur not in terminals:
                terminals.append(cur)
        else:
            for nxt in raw_out:
                if nxt in visited:
                    saw_cycle = True
                else:
                    queue.append(nxt)

    return terminals, saw_cycle


def _filter_vector_paths_by_strict_codes(
    fts_path: Optional[str],
    fts_error: Optional[str],
    candidate_paths: List[str],
    strict_code_groups: List[Dict[str, Any]],
    index_map: Dict[str, Dict[str, Any]],
) -> Set[str]:
    """当查询包含明确数字/混合/标点专有代号时，校验仅靠向量召回的候选文档确实包含这些正向代号。"""
    if not strict_code_groups or not candidate_paths:
        return set(candidate_paths)

    total_codes = len(strict_code_groups)
    req_codes = total_codes if total_codes <= 2 else math.ceil(total_codes * 2 / 3)
    ok_paths: Set[str] = set()

    if (not fts_error) and fts_path and os.path.isfile(fts_path):
        try:
            conn = sqlite3.connect(_sqlite_ro_uri(fts_path), uri=True)
            try:
                placeholders = ",".join("?" for _ in candidate_paths)
                rows = conn.execute(
                    f"SELECT path, title_tok, core_tok, meta_tok FROM docs_fts WHERE path IN ({placeholders})",
                    tuple(candidate_paths),
                ).fetchall()
                for path, title_tok, core_tok, meta_tok in rows:
                    pos_union = (
                        set((title_tok or "").split())
                        | set((core_tok or "").split())
                        | set((meta_tok or "").split())
                    )
                    matched = sum(
                        1
                        for grp in strict_code_groups
                        if _group_matches(grp["tokens"], grp["require_all"], pos_union)
                    )
                    if matched >= req_codes:
                        ok_paths.add(path)
                return ok_paths
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    for path in candidate_paths:
        meta = index_map.get(path) or {}
        text = " ".join(
            [
                str(meta.get("title") or ""),
                " ".join(str(t) for t in (meta.get("tags") or [])),
                str(meta.get("excerpt") or ""),
            ]
        )
        pos_union = set(common.tokenize_for_index(text).split())
        matched = sum(
            1
            for grp in strict_code_groups
            if _group_matches(grp["tokens"], grp["require_all"], pos_union)
        )
        if matched >= req_codes:
            ok_paths.add(path)
    return ok_paths


def search_vector_leg(
    root: str,
    snap_dir: str,
    strict_snap: bool,
    cfg: Dict[str, Any],
    query: str,
    index_map: Dict[str, Dict[str, Any]],
    force_vec: bool = False,
) -> Tuple[Dict[str, float], str, List[str]]:
    vec_diags: List[str] = []
    ollama_url = str(cfg.get("ollama_url") or "").strip()
    if not ollama_url:
        return {}, "offline_unconfigured", vec_diags
    if not common.normalize_ollama_endpoint(ollama_url):
        return {}, "invalid_url_fallback", ["config.json 中的 `ollama_url` 地址或端口格式无效，已降级本地检索"]

    timeout_sec, err_t = common.parse_positive_float(cfg, "embed_timeout_sec", 2.5)
    _, err_p = common.parse_positive_float(cfg, "probe_timeout_sec", 0.45)
    min_score, err_m = common.parse_positive_float(cfg, "vec_min_score", 0.48, allow_zero=True, max_val=1.0)
    if err_t or err_p or err_m:
        vec_diags.append(f"向量超时/阈值配置手误（{err_t or err_p or err_m}），已降级本地检索")
        return {}, "invalid_config_fallback", vec_diags

    vec_db_path = os.path.join(snap_dir, "_vec.db")
    if not os.path.isfile(vec_db_path):
        if strict_snap:
            # 快照模式下绝不回退读取 live root/_vec.db，避免与当前快照的 FTS/元数据混代
            return {}, "no_vec_db", vec_diags
        vec_db_path = os.path.join(root, "_vec.db")
    if not os.path.isfile(vec_db_path):
        return {}, "no_vec_db", vec_diags

    try:
        conn = sqlite3.connect(_sqlite_ro_uri(vec_db_path), uri=True)
        try:
            meta_rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            cached_sig = meta_rows.get("model_signature", "")
            cached_dim_str = meta_rows.get("actual_dim", "")
            rows = conn.execute("SELECT path, content_hash, dim, vec FROM vectors").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        vec_diags.append(f"读取 `_vec.db` 异常（{exc}），已降级本地检索")
        return {}, "vec_db_error", vec_diags

    if not rows:
        return {}, "empty_vec_db", vec_diags

    # 先离线比对基础签名（endpoint::model::dim），不匹配直接零请求降级
    expected_base = common.compute_base_model_signature(cfg)
    if not cached_sig or common.strip_digest_from_signature(cached_sig) != expected_base:
        return {}, "model_mismatch_fallback", vec_diags

    # 网络预算从读完本地 `_vec.db` 后起算，避免本地 SQLite 读取挤压远端嵌入窗口
    t_start = time.monotonic()

    # 三态核验远端权重摘要：verified 才比对完整签名；mismatch 才判模型切换；
    # unknown（离线/熔断/超时/服务端无 /api/tags）绝不误报 model_mismatch_fallback。
    cached_digest = ""
    sig_parts = cached_sig.split("::")
    if len(sig_parts) == 3 and "@" in sig_parts[1]:
        cached_digest = sig_parts[1].split("@", 1)[1]

    verified_digest, dig_state, dig_detail = common.fetch_ollama_model_digest_3state(
        root,
        cfg,
        timeout_sec=min(timeout_sec, 1.2),
        bypass_circuit=force_vec,
        use_cache=not force_vec,
    )
    if dig_state == "mismatch":
        if dig_detail:
            vec_diags.append(dig_detail)
        return {}, "model_mismatch_fallback", vec_diags
    if dig_state == "verified":
        expected_sig = common.compute_model_signature(cfg, verified_digest=verified_digest)
        if cached_sig != expected_sig:
            return {}, "model_mismatch_fallback", vec_diags
        use_digest = verified_digest
    else:
        use_digest = cached_digest or None
        if dig_detail:
            vec_diags.append(f"向量权重摘要暂未核验（{dig_detail}）")

    remaining = timeout_sec - (time.monotonic() - t_start)
    if remaining < 0.3:
        vec_diags.append("向量通道摘要探测已耗尽时间预算，本次跳过语义检索")
        return {}, "budget_exhausted_fallback", vec_diags

    q_input = common.format_query_for_embed(query, cfg)
    q_vecs, err_reason = common.request_embeddings_detailed(
        root=root,
        cfg=cfg,
        texts=[q_input],
        timeout_sec=remaining,
        bypass_circuit=force_vec,
        verified_digest=use_digest,
    )
    if not q_vecs:
        if err_reason == "invalid_ollama_url":
            return {}, "invalid_url_fallback", vec_diags
        if err_reason and err_reason.startswith("invalid_config"):
            vec_diags.append(err_reason)
            return {}, "invalid_config_fallback", vec_diags
        if err_reason and err_reason not in ("endpoint_circuit_open", "tcp_probe_timeout"):
            vec_diags.append(f"向量嵌入调用失败（{err_reason}），已降级本地检索")
        return {}, "offline_fallback", vec_diags

    q_arr = common.safe_unpack_f32(common.pack_f32(q_vecs[0]), len(q_vecs[0]))
    if q_arr is None:
        return {}, "offline_fallback", vec_diags
    if cached_dim_str and cached_dim_str.isdigit() and int(cached_dim_str) != len(q_arr):
        return {}, "dim_mismatch_fallback", vec_diags

    vec_hits: Dict[str, float] = {}
    corrupt_rows = 0

    for path, chash, dim, blob in rows:
        doc_arr = common.safe_unpack_f32(blob, dim)
        if doc_arr is None:
            corrupt_rows += 1
            continue
        if len(doc_arr) != len(q_arr):
            continue
        doc_meta = index_map.get(path)
        if doc_meta is None:
            continue
        cur_hash = str(doc_meta.get("content_hash") or "")
        if not cur_hash or chash != cur_hash:
            continue
        sim = common.cosine_f32(q_arr, doc_arr)
        if sim >= min_score:
            vec_hits[path] = sim

    if corrupt_rows > 0:
        vec_diags.append(f"`_vec.db` 中检测到 {corrupt_rows} 条损坏向量行已跳过（请运行 build-index.py 重算）")

    return vec_hits, "online", vec_diags


def make_evicted_error_dict(detail: str = "检索过程中索引代际发生切换") -> Dict[str, Any]:
    return {
        "status": "index_error",
        "vec_mode": "skipped",
        "hits": [],
        "scratch_hits": [],
        "expanded": [],
        "diagnostics": [f"SNAPSHOT_EVICTED: {detail}"],
        "banner": f"[⚠️ 检索索引快照已切换或不可用：{detail}。请稍后重试或执行 build-index.py！]",
    }


def run_search(
    root: str,
    query: str,
    scope: str = "",
    top_k: int = 12,
    include_guides: bool = False,
    force_vec: bool = False,
    unlimited: bool = False,
) -> Dict[str, Any]:
    root = os.path.abspath(root)
    q = (query or "").strip()
    if not q:
        return {
            "status": "empty_query",
            "vec_mode": "skipped",
            "hits": [],
            "scratch_hits": [],
            "expanded": [],
            "diagnostics": [],
            "banner": "[🔍 查询词为空：请传入具体检索词，如 `search.py \"拒信 客套\"`]",
        }

    if top_k <= 0 and not unlimited:
        top_k = DEFAULT_TOP_CAP

    res: Dict[str, Any] = make_evicted_error_dict()
    for attempt in range(3):
        snap_dir, is_snap = resolve_snapshot_dir(root)
        with pin_snapshot_reader(snap_dir, is_snap):
            res, evicted = _run_search_in_snapshot(
                root=root,
                snap_dir=snap_dir,
                strict_snap=is_snap,
                query=q,
                scope=scope,
                top_k=top_k,
                include_guides=include_guides,
                force_vec=force_vec,
            )
            if not res:
                res = make_evicted_error_dict()
            if not evicted or attempt == 2:
                return res
    return res


def _run_search_in_snapshot(
    root: str,
    snap_dir: str,
    strict_snap: bool,
    query: str,
    scope: str,
    top_k: int,
    include_guides: bool,
    force_vec: bool,
) -> Tuple[Dict[str, Any], bool]:
    abs_root = root
    cfg, cfg_warnings = common.load_config_with_warnings(root)

    # 若开始时为旧版平铺索引布局，记录 _index.jsonl 的初始 inode 以检测中途首次切换快照
    flat_idx_ino: Optional[Tuple[int, int, int]] = None
    if not strict_snap:
        flat_idx_path = os.path.join(root, "_index.jsonl")
        try:
            st0 = os.stat(flat_idx_path)
            flat_idx_ino = (st0.st_dev, st0.st_ino, st0.st_mtime_ns)
        except OSError:
            pass

    index_map, index_meta_error = load_index_map_with_error(root, snap_dir=snap_dir, strict_snap=strict_snap)
    if index_meta_error and index_meta_error.startswith("SNAPSHOT_EVICTED:"):
        return (
            {
                "status": "index_error",
                "vec_mode": "skipped",
                "hits": [],
                "scratch_hits": [],
                "expanded": [],
                "diagnostics": [index_meta_error],
                "banner": f"[⚠️ 检索索引快照已切换或不可用：{index_meta_error}。请重试或执行 build-index.py！]",
            },
            True,
        )

    flat_tokens, query_groups = common.tokenize_for_query(query)
    df_context: Dict[str, Any] = {}

    fts_hits, fts_error, fts_notes, fts_truncated = search_fts_leg(
        root,
        snap_dir,
        strict_snap,
        flat_tokens,
        query_groups,
        include_guides=include_guides,
        target_pos_hits=200 if top_k <= 0 else max(40, top_k * 5),
        df_context=df_context,
    )
    if fts_error and fts_error.startswith("SNAPSHOT_EVICTED:"):
        return (
            {
                "status": "index_error",
                "vec_mode": "skipped",
                "hits": [],
                "scratch_hits": [],
                "expanded": [],
                "diagnostics": [fts_error],
                "banner": f"[⚠️ 检索索引快照已切换或不可用：{fts_error}。请重试或执行 build-index.py！]",
            },
            True,
        )

    scratch_high_df = (
        df_context.get("high_df_tokens")
        if (not fts_error and int(df_context.get("total_docs", 0)) >= HIGH_DF_MIN_DOCS)
        else None
    )
    scratch_hits, scratch_errors = search_scratch_live(root, query_groups, high_df_tokens=scratch_high_df)
    vec_hits, vec_mode, vec_diags = search_vector_leg(
        root, snap_dir, strict_snap, cfg, query, index_map, force_vec=force_vec
    )

    # 检测平铺旧布局在读取中途是否首次切换到了快照布局，或平铺 _index.jsonl 是否被覆盖 -> 立即整次重读同一代！
    if not strict_snap:
        if common.resolve_active_snapshot_dir(root)[1]:
            return (make_evicted_error_dict("平铺旧索引在检索中途首次切换为快照布局"), True)
        if flat_idx_ino is not None:
            try:
                st1 = os.stat(os.path.join(root, "_index.jsonl"))
                if (st1.st_dev, st1.st_ino, st1.st_mtime_ns) != flat_idx_ino:
                    return (make_evicted_error_dict("平铺 `_index.jsonl` 在检索中途被覆盖"), True)
            except OSError:
                return (make_evicted_error_dict("平铺 `_index.jsonl` 在检索中途消失"), True)

    diagnostics: List[str] = list(cfg_warnings)
    if index_meta_error:
        diagnostics.append(index_meta_error)
    if fts_error:
        diagnostics.append(fts_error)
    diagnostics.extend(fts_notes)
    diagnostics.extend(scratch_errors)
    diagnostics.extend(vec_diags)
    if vec_mode in ("invalid_url_fallback", "model_mismatch_fallback", "dim_mismatch_fallback", "vec_db_error", "invalid_config_fallback"):
        tag_diag = f"向量通道已安全降级（{vec_mode}）"
        if tag_diag not in diagnostics:
            diagnostics.append(tag_diag)

    # 元数据不可用，或 FTS 损坏且其他通道均无结果时，报 index_error；
    # 若元数据完好且向量/暂存通道已有有效命中，保留有效结果并显示 FTS 降级诊断！
    if index_meta_error and not scratch_hits:
        return (
            {
                "status": "index_error",
                "vec_mode": vec_mode,
                "hits": [],
                "scratch_hits": [],
                "expanded": [],
                "diagnostics": diagnostics,
                "banner": (
                    f"[⚠️ 检索索引元数据不可用：{index_meta_error}。"
                    "严禁据此回答「库里没记过」，请先执行 `build-index.py` 重建索引！]"
                ),
            },
            False,
        )
    if fts_error and not vec_hits and not scratch_hits:
        return (
            {
                "status": "index_error",
                "vec_mode": vec_mode,
                "hits": [],
                "scratch_hits": [],
                "expanded": [],
                "diagnostics": diagnostics,
                "banner": (
                    f"[⚠️ 检索索引不可用：{fts_error}。"
                    "严禁据此回答「库里没记过」，请先执行 `build-index.py` 重建索引！]"
                ),
            },
            False,
        )

    q_analysis = _analyze_query_groups(query_groups, high_df_tokens=df_context.get("high_df_tokens"))
    has_real_concept = bool(q_analysis["has_real_concept"])
    strict_code_groups = q_analysis["strict_code_groups"]
    cfg_vec_min, err_vec_min = common.parse_positive_float(cfg, "vec_min_score", 0.48, allow_zero=True, max_val=1.0)
    effective_vec_only_min = max(0.48 if err_vec_min else cfg_vec_min, VEC_ONLY_MIN_SCORE)

    vec_only_check_paths = [
        p
        for p in vec_hits
        if (p not in fts_hits) or bool(fts_hits[p].get("only_foil"))
    ]
    vec_code_ok_paths = _filter_vector_paths_by_strict_codes(
        df_context.get("fts_path"),
        fts_error,
        vec_only_check_paths,
        strict_code_groups,
        index_map,
    )

    pos_fts_ranked = sorted(
        (p for p, info in fts_hits.items() if not info.get("only_foil")),
        key=lambda p: fts_hits[p]["fts_score"],
        reverse=True,
    )
    vec_ranked = sorted(vec_hits.keys(), key=lambda p: vec_hits[p], reverse=True)

    pos_fts_rank_pos = {p: idx + 1 for idx, p in enumerate(pos_fts_ranked)}
    vec_rank_pos = {p: idx + 1 for idx, p in enumerate(vec_ranked)}

    candidate_paths = set(fts_hits.keys()) | set(vec_hits.keys())
    scored_results: List[Dict[str, Any]] = []
    missing_meta_paths: List[str] = []

    for path in candidate_paths:
        meta = index_map.get(path)
        if not meta:
            missing_meta_paths.append(path)
            continue
        if meta.get("type") == "Guide" and not include_guides:
            continue

        f_info = fts_hits.get(path)
        raw_f_score = f_info["fts_score"] if f_info else 0.0
        foil_only_literal = bool(f_info and f_info.get("only_foil"))
        v_score = vec_hits.get(path, 0.0)

        if f_info is None:
            if not has_real_concept:
                continue
            if v_score < effective_vec_only_min:
                continue
            if strict_code_groups and path not in vec_code_ok_paths:
                continue
        elif foil_only_literal and v_score > 0.0:
            if (
                (not has_real_concept)
                or (v_score < effective_vec_only_min)
                or (strict_code_groups and path not in vec_code_ok_paths)
            ):
                v_score = 0.0

        pos_f_score = 0.0 if foil_only_literal else raw_f_score
        if foil_only_literal and v_score > 0.0:
            rrf = (1.0 / (50.0 + vec_rank_pos[path])) if path in vec_rank_pos else 0.0
            fused = v_score * 0.70 + v_score * 0.15 + rrf * 8.0
        elif foil_only_literal and v_score == 0.0:
            fused = raw_f_score
        else:
            rrf = 0.0
            if path in pos_fts_rank_pos:
                rrf += 1.0 / (50.0 + pos_fts_rank_pos[path])
            if path in vec_rank_pos:
                rrf += 1.0 / (50.0 + vec_rank_pos[path])
            both_bonus = 0.15 if (pos_f_score > 0 and v_score > 0) else 0.0
            fused = max(pos_f_score, v_score) * 0.70 + (pos_f_score + v_score) * 0.15 + rrf * 8.0 + both_bonus

        dtype = meta.get("type", "")
        eff_status = meta.get("effective_status", "active")
        stance = meta.get("stance", "")
        doc_scopes = meta.get("scope") or []
        stale_ev = str(meta.get("stale_evidence") or "")

        if f_info is None or (foil_only_literal and v_score > 0.0):
            low_conf = True
        elif foil_only_literal:
            low_conf = False
        elif f_info.get("low_confidence"):
            low_conf = not (
                v_score >= VEC_CLEAR_LOW_CONF_THRESHOLD
                and bool(f_info.get("has_core_non_high_df_hit"))
            )
        else:
            low_conf = False

        # 防回音室：解读不再获得任何加权（一手原话优先），领域命中时仅恢复到中性 1.0
        if dtype == "Interpretation":
            if scope and scope != "通用" and (scope in doc_scopes or not doc_scopes):
                fused *= 1.0
            else:
                fused *= 0.95
            if eff_status == "stale_superseded" or stale_ev == "all":
                fused *= 0.35
            elif stale_ev == "partial":
                fused *= 0.65
            elif stale_ev == "refined_superseded":
                fused *= 0.65
            elif stale_ev == "mixed_refined_superseded":
                fused *= 0.78
        elif dtype == "Record":
            if stale_ev == "refined_superseded":
                fused *= 0.65
            elif stale_ev == "mixed_refined_superseded":
                fused *= 0.78
            elif stance in ("拍板", "纠错", "正样本"):
                fused *= 1.08
            elif stance == "试探":
                fused *= 0.85
            else:
                fused *= 1.05
        elif dtype == common.DIGEST_DOC_TYPE:
            # 第 6 条三级权重：原话 > 解读 > 对话纪要（AI 概括只用来了解过程，排在最后）
            fused *= 0.6

        if eff_status == "superseded":
            fused *= 0.45

        badges: List[str] = []
        if dtype == common.DIGEST_DOC_TYPE:
            badges.append("[📝 AI 概括的对话纪要：只用来了解讨论过程，不能当他的偏好证据]")
        if dtype == "Interpretation":
            if eff_status == "stale_superseded" or stale_ev == "all":
                badges.append("[⛔ 所引原记录已全部作废，旧解读失效]")
            elif stale_ev == "partial":
                badges.append("[⚠️ 部分所引原记录已作废，结论待复核]")
        if stale_ev == "refined_superseded":
            badges.append("[⚠️ 所补充的基线记录已作废，请核实本特例是否仍适用]")
        elif stale_ev == "mixed_refined_superseded":
            badges.append("[⚠️ 所补充的部分基线已作废，请核实本特例是否仍适用]")
        if low_conf:
            if f_info is None or foil_only_literal:
                badges.append("[⚪ 低置信候选：仅语义向量相似、无字面实词锚定，请点读原文核实]")
            else:
                badges.append("[⚪ 低置信候选：长问句仅局部词匹配，请点读原文核实]")
        if eff_status == "superseded":
            term_succ, has_cycle = _resolve_terminal_successors(path, index_map)
            if term_succ:
                newer = ", ".join(os.path.join(abs_root, p) for p in term_succ)
                badges.append(f"[⛔ 已作废：已被 {newer} 取代，严禁按旧结论执行]")
            elif has_cycle:
                badges.append("[⛔ 取代链存在循环冲突：无有效现行版本，请人工核查]")
        elif eff_status == "refined" or (eff_status == "stale_superseded" and meta.get("refined_by")):
            all_refiners = common.resolve_reachable_refiners(path, index_map)
            ref_labels = []
            for rp in all_refiners:
                rmeta = index_map.get(rp)
                suffix = "（已作废）" if (rmeta and rmeta.get("effective_status") == "superseded") else ""
                ref_labels.append(os.path.join(abs_root, rp) + suffix)
            badges.append(f"[📌 有补充边界：请同步参看 {', '.join(ref_labels)}]")

        if stance == "试探":
            badges.append("[⚠️ 试探/脑洞讨论，非最终拍板]")
        elif stance == "转述":
            badges.append("[ℹ️ 转述他人之事]")
        elif stance:
            badges.append(f"[{stance}]")

        if foil_only_literal:
            badges.append("[🎯 字面仅命中反面靶子/AI初稿节或 🤖 AI 的话，点开请对照看他自己的反应与驳斥原话]")

        scored_results.append(
            {
                "path": path,
                "abs_path": os.path.join(abs_root, path),
                "type": dtype,
                "effective_status": eff_status,
                "date": meta.get("date", ""),
                "title": meta.get("title", ""),
                "tags": meta.get("tags", []),
                "scope": doc_scopes,
                "bot": meta.get("bot", ""),
                "stance": stance,
                "excerpt": meta.get("excerpt", ""),
                "score": round(fused, 4),
                "fts_score": round(pos_f_score, 3),
                "foil_fts_score": round(raw_f_score, 3) if foil_only_literal else 0.0,
                "vec_score": round(v_score, 3),
                "only_foil": foil_only_literal and v_score == 0.0,
                "foil_literal_hit": foil_only_literal,
                "low_confidence": low_conf,
                "stale_evidence": stale_ev,
                "badges": badges,
                "meta": meta,
            }
        )

    if missing_meta_paths:
        diagnostics.append(f"FTS 命中但 `_index.jsonl` 缺失 {len(missing_meta_paths)} 条元数据（索引可能不一致，请重建）")

    scored_results.sort(
        key=lambda r: (not r["only_foil"], not r.get("low_confidence", False), r["score"], r["date"]),
        reverse=True,
    )

    # 近重复折叠：多条现行原始记录摘要完全相同（疑似同一句话被重复入库）时，后者降到独特命中之后并打标
    first_by_excerpt: Dict[str, Dict[str, Any]] = {}
    uniques: List[Dict[str, Any]] = []
    dups: List[Dict[str, Any]] = []
    for r in scored_results:
        norm_ex = "".join(str(r.get("excerpt") or "").split()).lower()
        if r["type"] == "Record" and r["effective_status"] == "active" and len(norm_ex) >= 12:
            first = first_by_excerpt.get(norm_ex)
            if first is not None:
                r["badges"].append(f"[📎 与《{first['title']}》摘要相同，疑似重复记录]")
                r["duplicate_of"] = first["path"]
                dups.append(r)
                continue
            first_by_excerpt[norm_ex] = r
        uniques.append(r)
    scored_results = uniques + dups

    top_hits = scored_results if top_k <= 0 else scored_results[:top_k]

    shown_paths = {h["path"] for h in top_hits}
    expanded: List[Dict[str, Any]] = []
    seen_exp: Set[str] = set()

    for h in top_hits[:4]:
        m = h["meta"]
        term_succ, _ = _resolve_terminal_successors(h["path"], index_map)
        all_refiners = common.resolve_reachable_refiners(h["path"], index_map)
        for rel_kind, plist in (
            ("取代本篇的现行结论", term_succ),
            ("补充本篇边界的特例", all_refiners),
            ("显式出链", m.get("links_out", [])),
            ("显式反向引用", m.get("links_in", [])),
        ):
            for np in plist:
                if np in shown_paths or np in seen_exp:
                    continue
                nmeta = index_map.get(np)
                seen_exp.add(np)
                ntitle = nmeta["title"] if nmeta else os.path.basename(np)
                if nmeta and nmeta.get("effective_status") in ("superseded", "stale_superseded"):
                    ntitle = f"[⛔ 已作废] {ntitle}"
                expanded.append(
                    {
                        "via": h["title"],
                        "relation": rel_kind,
                        "path": np,
                        "abs_path": os.path.join(abs_root, np),
                        "title": ntitle,
                        "excerpt": nmeta.get("excerpt", "") if nmeta else "（附件或外部文件）",
                    }
                )

    for h in top_hits:
        h.pop("meta", None)

    if not top_hits and not scratch_hits:
        has_incomplete = bool(index_meta_error or fts_error or scratch_errors or missing_meta_paths or fts_truncated)
        if has_incomplete:
            diag_text = "；".join(diagnostics)
            return (
                {
                    "status": "incomplete_no_hit",
                    "vec_mode": vec_mode,
                    "hits": [],
                    "scratch_hits": [],
                    "expanded": [],
                    "diagnostics": diagnostics,
                    "banner": (
                        f"[⚠️ 检索覆盖不完整（暂未查到匹配，原因：{diag_text}）。"
                        "不可直接断言「库里没记过」，请排查异常或缩小检索词重试！]"
                    ),
                },
                False,
            )
        return (
            {
                "status": "no_strong_hit",
                "vec_mode": vec_mode,
                "hits": [],
                "scratch_hits": [],
                "expanded": [],
                "diagnostics": diagnostics,
                "banner": NO_HIT_BANNER if vec_mode == "online" else offline_no_hit_banner(vec_mode),
            },
            False,
        )

    all_low_conf = (
        (bool(top_hits) or bool(scratch_hits))
        and all(h.get("low_confidence") for h in top_hits)
        and all(bool(it.get("low_confidence")) for _, _, it in scratch_hits)
    )
    ok_banner = ""
    if all_low_conf and vec_mode != "online":
        ok_banner = offline_no_hit_banner(vec_mode)
    return (
        {
            "status": "ok",
            "degraded": bool(fts_error or index_meta_error),
            "low_confidence_only": all_low_conf,
            "vec_mode": vec_mode,
            "hits": top_hits,
            "scratch_hits": [
                {
                    "score": round(sc, 3),
                    "only_foil": is_foil,
                    "low_confidence": bool(it.get("low_confidence")),
                    "badges": (
                        (["[🎯 仅命中暂存 AI 初稿反例]"] if is_foil else [])
                        + (["[⚪ 低置信候选：长问句仅局部词匹配，请核实]"] if it.get("low_confidence") else [])
                    ),
                    "path": it["path"],
                    "abs_path": it["abs_path"],
                    "created_at": it["created_at"],
                    "bot": it["bot"],
                    "kind": it["kind"],
                    "target": it["target"],
                    "tags": it["tags"],
                    "preview": it.get("preview") or "",
                    "body": it["body"],
                }
                for sc, is_foil, it in scratch_hits[:5]
            ],
            "expanded": expanded[:8],
            "diagnostics": diagnostics,
            "banner": ok_banner,
        },
        False,
    )


def format_markdown_output(res: Dict[str, Any], query: str) -> str:
    if res["status"] != "ok":
        lines = [res["banner"]]
        if res.get("diagnostics") and res["status"] in ("no_strong_hit", "index_error"):
            for d in res["diagnostics"]:
                lines.append(f"> ⚠️ 诊断提示：{d}")
        return "\n".join(lines)

    vec_mode = res["vec_mode"]
    if vec_mode == "online" and res.get("degraded"):
        vec_label = "降级检索（FTS 故障，当前仅来自向量/暂存通道）"
    else:
        vec_label = VEC_MODE_LABELS.get(vec_mode, vec_mode)

    lines = [f"### 🔎 检索结果：`{query}` （{vec_label}）", ""]

    if res.get("diagnostics"):
        for diag in res["diagnostics"]:
            lines.append(f"> ⚠️ 诊断提示：{diag}")
        lines.append("")

    if res.get("low_confidence_only"):
        lines.append(
            "> ⚪ 本次只有低置信候选（长问句仅局部词匹配）：请逐条点读原文核实，确认无关时按「没查到」处理，并可换 2～3 个更短的关键词重搜。"
        )
        if vec_mode != "online":
            lines.append(
                f"> ⚠️ 语义向量通道当前未在线（{vec_label}）：若以上低置信候选均无关，严禁据此断言「库里没记过」，请拆短近义词重搜或翻 `_index.txt` 核对。"
            )
        lines.append("")

    if res["scratch_hits"]:
        lines.append("#### ⚡ 今日实时暂存命中（最新口头交代 / 尚未归档）")
        for sh in res["scratch_hits"]:
            tgt = f" → 针对 `{sh['target']}`" if sh["target"] else ""
            bdg = (" " + " ".join(sh.get("badges", []))) if sh.get("badges") else ""
            preview = sh.get("preview") or " / ".join(ln.strip() for ln in sh["body"].split("\n") if ln.strip())[:200]
            lines.append(
                f"- **[{sh['bot']} · {sh['kind']}]**{bdg} ({sh['created_at']}){tgt}：{preview}\n  路径：`{sh['abs_path']}`"
            )
        lines.append("")

    def _render_hit(idx: int, h: Dict[str, Any]) -> str:
        badge_str = (" " + " ".join(h["badges"])) if h["badges"] else ""
        origin = h["bot"] or (",".join(h["scope"]) if h["scope"] else "")
        origin_part = f" | 来源：`{origin}`" if origin else ""
        tag_str = f" | 标签：`{','.join(h['tags'])}`" if h["tags"] else ""
        return (
            f"{idx}. **[{h['type']}] {h['title']}**{badge_str}\n"
            f"   - 时间：`{h['date'] or '—'}`{origin_part}{tag_str} | 综合分：`{h['score']}`\n"
            f"   - 摘要：{h['excerpt'] or '（请点读原文）'}\n"
            f"   - 路径：`{h['abs_path']}`"
        )

    if res["hits"]:
        primary = [h for h in res["hits"] if h["type"] not in ("Interpretation", common.DIGEST_DOC_TYPE)]
        interps = [h for h in res["hits"] if h["type"] == "Interpretation"]
        digests = [h for h in res["hits"] if h["type"] == common.DIGEST_DOC_TYPE]
        idx = 0
        if primary:
            lines.append("#### 📚 原始记录命中（一手原话，最高优先级）")
            for h in primary:
                idx += 1
                lines.append(_render_hit(idx, h))
            lines.append("")
        if interps:
            lines.append("#### 🧭 相关规律解读（AI 归纳，与原话冲突时一律以原话为准）")
            for h in interps:
                idx += 1
                lines.append(_render_hit(idx, h))
            lines.append("")
        if digests:
            lines.append("#### 📝 对话纪要（AI 概括，只用来了解讨论过程；判断他的偏好只看上面的原话）")
            for h in digests:
                idx += 1
                lines.append(_render_hit(idx, h))
            lines.append("")

    if res["expanded"]:
        lines.append("#### 🕸️ 一跳顺藤摸瓜（显式双链与演进关联）")
        for ex in res["expanded"]:
            lines.append(
                f"- 由《{ex['via']}》经 **{ex['relation']}** 关联：**{ex['title']}** — {ex['excerpt']}\n"
                f"  路径：`{ex['abs_path']}`"
            )
        lines.append("")

    lines.append(
        "> 💡 提示：摘要仅供定位，下判断或引用前请点读上述原文件路径核对 `## 当时在做什么` 与原话。"
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="个人上下文库 v2.8 混合检索工具")
    parser.add_argument("query", nargs="?", default="", help="查询词或自然语言问题")
    parser.add_argument("--scope", default="", help="可选过滤或领域提示（默认不设限）")
    parser.add_argument("--top", type=int, default=12, help=f"返回条数（默认 12；传 0 时最多返回 {DEFAULT_TOP_CAP} 条）")
    parser.add_argument("--unlimited", action="store_true", help="配合 --top 0 导出全部命中（不设上限，慎用）")
    parser.add_argument("--root", default=None, help="指定个人库 AI/ 根目录（默认自动定位）")
    parser.add_argument("--include-guides", action="store_true", help="将 说明.md 等指南也纳入检索结果")
    parser.add_argument("--force-vec", action="store_true", help="忽略 90 秒离线熔断缓存，强制重试连接向量算力机")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()

    root = os.path.abspath(args.root) if args.root else common.default_library_root()
    res = run_search(
        root=root,
        query=args.query,
        scope=args.scope,
        top_k=args.top,
        include_guides=args.include_guides,
        force_vec=args.force_vec,
        unlimited=args.unlimited,
    )

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_markdown_output(res, args.query))
    return 1 if res.get("status") in ("index_error", "incomplete_no_hit") else 0


if __name__ == "__main__":
    sys.exit(main())
