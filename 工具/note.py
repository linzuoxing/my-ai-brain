#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人上下文库 v2.9 白天实时暂存写入器（目录 fd 防软链越界 + fsync 持久化 + 禁转述拦截 + 同日防重 + absorbed 状态）。"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from typing import List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402


def sanitize_slug(text: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\-]+", "", text).strip("-_")
    return cleaned[:20] or "bot"


def quote_field_body(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return "\n".join(("> " + ln) if ln else ">" for ln in normalized.split("\n"))


def _refresh_boot_tail_only_with_warnings(root: str) -> List[str]:
    boot_path = os.path.join(root, "_boot.md")
    cfg = common.load_config(root)
    boot_max_bytes, _ = common.parse_int_in_range(cfg, "boot_max_bytes", 6144, 1024, 65536)

    if not os.path.lexists(boot_path):
        header = "# 个人上下文库 · 开机桌面（`_boot.md`）\n\n"
        budget = max(0, boot_max_bytes - len(header.encode("utf-8")))
        new_tail = common.render_hot_buffer_block(root, max_bytes=budget)
        doc = header + new_tail
        if len(doc.encode("utf-8")) > boot_max_bytes:
            doc = common._clip_utf8(doc, boot_max_bytes)
        common.atomic_write_text(boot_path, doc)
        return []

    existing = common.safe_read_regular_utf8(boot_path)
    updated, trunc_warn = common.apply_hot_buffer_tail_within_budget(root, existing, boot_max_bytes)
    common.atomic_write_text(boot_path, updated)
    if trunc_warn:
        print(f"[note.py] ⚠️ {trunc_warn}", file=sys.stderr)
        return [trunc_warn]
    return []


def refresh_boot_tail_only(root: str) -> None:
    _refresh_boot_tail_only_with_warnings(root)


def _find_duplicate_scratch(
    root: str,
    ldate: str,
    norm_text: str,
    norm_final: str,
    kind: str = "",
    target: str = "",
    norm_draft: str = "",
) -> Optional[str]:
    if not norm_text and not norm_final:
        return None
    for it in common.load_scratch_items(root):
        if it.get("logical_date") != ldate:
            continue
        if kind and str(it.get("kind") or "").strip() != kind.strip():
            continue
        if str(it.get("target") or "").strip() != target.strip():
            continue
        sec = it.get("sections") or {}
        ex_verb = common.sanitize_single_line(sec.get("verbatim") or "")
        ex_final = common.sanitize_single_line(sec.get("my_final") or "")
        ex_draft = common.sanitize_single_line(sec.get("ai_draft") or "")
        cand_verb = common.sanitize_single_line(quote_field_body(norm_text)) if norm_text else ""
        cand_final = common.sanitize_single_line(quote_field_body(norm_final)) if norm_final else ""
        cand_draft = common.sanitize_single_line(quote_field_body(norm_draft)) if norm_draft else ""
        if ex_verb == cand_verb and ex_final == cand_final and ex_draft == cand_draft:
            return it.get("abs_path")
    return None


def _sanitize_yaml_scalar(value: str, fallback: str = "") -> str:
    s = common.sanitize_single_line(str(value or ""))
    s = s.replace("\\", "").replace('"', "").strip()
    return s or fallback


def write_scratch_note_detailed(
    root: str,
    text: str,
    bot: str = "通用bot",
    kind: str = "记住",
    tags: Optional[List[str]] = None,
    draft: str = "",
    final: str = "",
    target: str = "",
    source: str = "",
    via: str = "direct",
    sync_orca: bool = False,
    dedupe: bool = False,
) -> Tuple[str, List[str]]:
    root = os.path.abspath(root)
    if os.path.islink(root) or not os.path.isdir(root):
        raise OSError(f"安全告警：库根目录不存在、不可读或为软链接，拒绝写入：`{root}`")
    cfg = common.load_config(root)

    norm_via = str(via or "direct").strip().lower()
    if norm_via != "direct":
        raise PermissionError(
            f"防串味拦截：`--via` 仅允许 `direct`（当前传入 `{via}`）；交接单或跨 Bot 转述内容严禁写入 `暂存/`（谁直接听到本人说谁才记）"
        )

    clean_bot = _sanitize_yaml_scalar(bot, "通用bot")
    clean_kind = _sanitize_yaml_scalar(kind, "记住")
    clean_via = _sanitize_yaml_scalar(via, "direct")
    clean_source = _sanitize_yaml_scalar(source)
    clean_target = _sanitize_yaml_scalar(target)
    clean_tags = [ct for ct in (_sanitize_yaml_scalar(t) for t in (tags or [])) if ct]

    scratch_dir = os.path.join(root, "暂存")
    if os.path.islink(scratch_dir):
        raise OSError("安全告警：`暂存/` 为软链接，拒绝向库外写入私密便签")

    lock_timeout_sec, _ = common.parse_positive_float(cfg, "lock_timeout_sec", 30.0)
    lock_path = os.path.join(root, ".note.lock")
    with common.acquire_lock_nofollow(lock_path, mode=common.LOCK_EX, timeout_sec=lock_timeout_sec):
        now = dt.datetime.now()
        cut_hour, _ = common.parse_int_in_range(cfg, "logical_day_cut_hour", 5, 0, 23)
        ldate = common.logical_date_str(now, cut_hour=cut_hour)

        if dedupe:
            dup = _find_duplicate_scratch(
                root, ldate, text.strip(), final.strip(), kind=clean_kind, target=clean_target, norm_draft=draft.strip()
            )
            if dup:
                return dup, []

        ts_human = now.strftime("%Y-%m-%d %H:%M:%S")
        ts_file = now.strftime("%Y-%m-%d-%H%M%S-%f")

        slug_bot = sanitize_slug(clean_bot)
        slug_kind = sanitize_slug(clean_kind)
        base_name = f"{ts_file}-{slug_bot}-{slug_kind}"

        tags_yaml = "[" + ", ".join(f'"{t}"' for t in clean_tags) + "]"

        fm_lines = [
            "---",
            "type: Scratch",
            f"date: {ts_human}",
            f"logical_date: {ldate}",
            f'bot: "{clean_bot}"',
            f'kind: "{clean_kind}"',
            "speaker: user",
            f'via: "{clean_via}"',
            "absorbed: false",
            f"tags: {tags_yaml}",
        ]
        if clean_source:
            fm_lines.append(f'source: "{clean_source}"')
        if clean_target:
            fm_lines.append(f'target: "{clean_target}"')
        fm_lines.append("---")
        fm_lines.append("")

        body_parts: List[str] = []
        if text.strip():
            body_parts.append("## 原话与说明\n" + quote_field_body(text))
        if draft.strip() or final.strip():
            cmp_lines = ["## 改稿对比"]
            if draft.strip():
                cmp_lines.append("### AI 初稿\n" + quote_field_body(draft))
            if final.strip():
                cmp_lines.append("### 我的定稿\n" + quote_field_body(final))
            body_parts.append("\n\n".join(cmp_lines))

        content = "\n".join(fm_lines) + "\n\n".join(body_parts).strip() + "\n"
        full_path = common.atomic_create_unique_text_in_verified_dir(
            root, "暂存", base_name, ".md", content, mode=None
        )

        refresh_errors: List[str] = []
        try:
            refresh_errors.extend(_refresh_boot_tail_only_with_warnings(root))
        except Exception as exc:
            refresh_errors.append(f"`_boot.md` 热区刷新失败：{exc}")

        if sync_orca or bool(cfg.get("orca_sync_enabled", False)):
            try:
                _, orca_errs = common.sync_orca_boot_with_errors(root, cfg, tail_only=True)
                refresh_errors.extend(orca_errs)
            except Exception as exc:
                refresh_errors.append(f"Orca 共享页同步失败：{exc}")

        return full_path, refresh_errors


def write_scratch_note(
    root: str,
    text: str,
    bot: str = "通用bot",
    kind: str = "记住",
    tags: Optional[List[str]] = None,
    draft: str = "",
    final: str = "",
    target: str = "",
    source: str = "",
    via: str = "direct",
    sync_orca: bool = False,
    dedupe: bool = False,
) -> str:
    full_path, refresh_errors = write_scratch_note_detailed(
        root=root,
        text=text,
        bot=bot,
        kind=kind,
        tags=tags,
        draft=draft,
        final=final,
        target=target,
        source=source,
        via=via,
        sync_orca=sync_orca,
        dedupe=dedupe,
    )
    if refresh_errors:
        for err in refresh_errors:
            print(f"[note.py] ⚠️ 暂存已保存（{full_path}），但刷新失败：{err}", file=sys.stderr)
    return full_path


def main() -> int:
    parser = argparse.ArgumentParser(description="个人上下文库 v2.9 白天实时暂存写入工具")
    parser.add_argument("text", nargs="?", default="", help="要记下的原话、短期备忘或纠偏原因")
    parser.add_argument("--bot", default="通用bot", help="当前记录来源的 Bot 名称")
    parser.add_argument("--kind", default="记住", help="暂存单类型标记（如 记住/改稿/纠偏/备忘 等，可自由填写）")
    parser.add_argument("--tags", default="", help="逗号分隔的标签")
    parser.add_argument("--draft", default="", help="改稿对比中的 AI 初稿片段")
    parser.add_argument("--final", default="", help="改稿对比中的亲手定稿片段")
    parser.add_argument("--target", default="", help="当 kind=纠偏 时指向的旧解读路径")
    parser.add_argument("--source", default="", help="可选：关联的会话/消息 ID 出处")
    parser.add_argument("--via", default="direct", help="来源途径（仅允许 direct；handoff 转述将被拦截）")
    parser.add_argument("--dedupe", action="store_true", help="同逻辑日若已有完全相同原话便签则跳过重复创建")
    parser.add_argument("--stdin", action="store_true", help="从标准输入读取正文说明")
    parser.add_argument("--root", default=None, help="指定个人库 AI/ 根目录")
    parser.add_argument("--sync-orca", action="store_true", help="同步更新 Orca 共享开机页")
    args = parser.parse_args()

    note_text = args.text
    if args.stdin:
        stdin_txt = sys.stdin.read()
        note_text = (note_text + "\n" + stdin_txt).strip() if note_text else stdin_txt.strip()

    if not note_text.strip() and not args.final.strip() and not args.draft.strip():
        print("[note.py] 错误：内容为空，请传入原话文本或 --final 定稿内容。", file=sys.stderr)
        return 1

    tag_list = [t.strip() for t in re.split(r"[,，、]", args.tags) if t.strip()]
    root = os.path.abspath(args.root) if args.root else common.default_library_root()

    try:
        saved_path, refresh_errors = write_scratch_note_detailed(
            root=root,
            text=note_text,
            bot=args.bot,
            kind=args.kind,
            tags=tag_list,
            draft=args.draft,
            final=args.final,
            target=args.target,
            source=args.source,
            via=args.via,
            sync_orca=args.sync_orca,
            dedupe=args.dedupe,
        )
    except (OSError, PermissionError) as exc:
        print(f"[note.py] ⛔ 写入中止：{exc}", file=sys.stderr)
        return 1

    if refresh_errors:
        print(
            f"[note.py] ⚠️ 部分成功：暂存已保存（{saved_path}），但热区/Orca 刷新未完成（仅需补做刷新，请勿重复写入）：",
            file=sys.stderr,
        )
        for err in refresh_errors:
            print(f"  - {err}", file=sys.stderr)
        return 2

    print(f"[note.py] 已排他写入暂存热区并刷新 _boot.md 尾部：{saved_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
