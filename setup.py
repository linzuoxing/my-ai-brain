#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""my-ai-brain 一键初始化向导（支持 macOS / Windows / Linux；支持交互式提问与 AI 非交互命令行调用）。"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

if os.name == "nt":
    for _s in (sys.stdout, sys.stderr):
        try:
            if hasattr(_s, "reconfigure"):
                _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

REPO_ROOT = Path(__file__).resolve().parent

MODEL_TIERS: Dict[str, Dict[str, str]] = {
    "tier0": {
        "label": "档位 0：纯本地零依赖（不装 Ollama，0 内存占用，推荐新手先跑通）",
        "ollama_url": "",
        "embed_model": "",
    },
    "tier1-qwen06b": {
        "label": "档位 1：本机轻量版 qwen3-embedding:0.6b（约 0.6GB 内存，适合 8~16GB 电脑）",
        "ollama_url": "http://127.0.0.1:11434",
        "embed_model": "qwen3-embedding:0.6b",
    },
    "tier1-bge": {
        "label": "档位 1 备选：本机轻量版 bge-m3（约 1.2GB 内存，经典中文稳健模型）",
        "ollama_url": "http://127.0.0.1:11434",
        "embed_model": "bge-m3",
    },
    "tier2-qwen4b": {
        "label": "档位 2：本机高精度版 qwen3-embedding:4b（约 2.5GB 内存，适合 24GB+ 内存或独显）",
        "ollama_url": "http://127.0.0.1:11434",
        "embed_model": "qwen3-embedding:4b",
    },
    "tier3-remote": {
        "label": "档位 3：双机 / 算力机版（另一台电脑跑 Ollama，用 Tailscale 或局域网连过去）",
        "ollama_url": "http://100.x.y.z:11434",
        "embed_model": "qwen3-embedding:4b",
    },
}

SCHEDULES: Dict[str, Dict[str, Any]] = {
    "normal": {
        "label": "常规作息（凌晨 03:00 切日 / 04:30 归档 / 08:30 管家）",
        "cut_hour": 3,
        "archive_hour": 4,
        "archive_minute": 30,
        "steward_hour": 8,
        "steward_minute": 30,
    },
    "nightowl": {
        "label": "夜猫子作息（凌晨 05:00 切日 / 06:30 归档 / 08:30 管家）",
        "cut_hour": 5,
        "archive_hour": 6,
        "archive_minute": 30,
        "steward_hour": 8,
        "steward_minute": 30,
    },
}

BOT_PACKS: Dict[str, Dict[str, Any]] = {
    "core3": {
        "label": "极简 3 件套：日常助手 + 归档 + 管家（推荐起步，不挑专业）",
        "dirs": ["core"],
    },
    "study5": {
        "label": "学习 / 科研 5 件套：极简版 + 研究员 + 头脑风暴（适合写论文/做课设）",
        "dirs": ["core", "study"],
    },
    "video8": {
        "label": "自媒体视频 8 件套：学习版 + 视频主管 + 编剧 + 视听美术",
        "dirs": ["core", "study", "video"],
    },
}


def _detect_env() -> Dict[str, Any]:
    has_jieba = False
    try:
        import jieba  # type: ignore  # noqa: F401
        has_jieba = True
    except Exception:
        pass

    orca_bin = shutil.which("orca") or ""
    if not orca_bin and sys.platform == "darwin":
        mac_orca = "/Applications/Orca.app/Contents/Resources/bin/orca"
        if os.path.isfile(mac_orca):
            orca_bin = mac_orca

    ollama_online = False
    ollama_models: List[str] = []
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=0.6) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            ollama_online = True
            ollama_models = [str(m.get("name") or "") for m in (data.get("models") or []) if isinstance(m, dict)]
    except Exception:
        pass

    py_cmd = "python" if os.name == "nt" else "python3"
    return {
        "platform": sys.platform,
        "os_name": "Windows" if os.name == "nt" else ("macOS" if sys.platform == "darwin" else "Linux"),
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "py_cmd": py_cmd,
        "has_jieba": has_jieba,
        "orca_bin": orca_bin,
        "has_orca": bool(orca_bin),
        "ollama_local_online": ollama_online,
        "ollama_local_models": ollama_models,
    }


def _ask_choice(title: str, options: List[Tuple[str, str]], default_key: str) -> str:
    print(f"\n{title}")
    default_idx = 1
    for i, (key, label) in enumerate(options, 1):
        mark = " [默认]" if key == default_key else ""
        if key == default_key:
            default_idx = i
        print(f"  {i}. {label}{mark}")
    while True:
        raw = input(f"请输入序号 (1-{len(options)}，直接回车选 {default_idx}): ").strip()
        if not raw:
            return default_key
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        print("输入无效，请输入列表中的数字序号。")


def _ask_yes_no(title: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = input(f"\n{title} ({hint}): ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true", "是", "开", "on")


def _copy_vault_if_external(target: Path) -> None:
    """如果目标目录不是当前仓库目录，将模板骨架干净地复制到目标目录（不复制 .git）。"""
    if target.resolve() == REPO_ROOT.resolve():
        return
    target.mkdir(parents=True, exist_ok=True)
    items_to_copy = [
        "说明.md",
        "现场.md",
        ".gitignore",
        "规则",
        "工具",
        "templates",
        "examples",
    ]
    for name in items_to_copy:
        src = REPO_ROOT / name
        dst = target / name
        if not src.exists():
            continue
        if src.is_dir():
            shutil.copytree(
                src,
                dst,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "config.json"),
            )
        else:
            if not dst.exists():
                shutil.copy2(src, dst)


def _render_placeholders(target: Path, mapping: Dict[str, str], prev_vault_root: str = "") -> int:
    """将规则、说明、现场和模板里的占位符替换成实际本机路径与作息配置。"""
    files: List[Path] = []
    for rel in ("说明.md", "现场.md"):
        p = target / rel
        if p.is_file():
            files.append(p)
    for folder in ("规则", "templates"):
        d = target / folder
        if d.is_dir():
            files.extend(p for p in d.rglob("*.md") if p.is_file())

    proj_tpl_dir = target.parent / "项目" / "_模板"
    if proj_tpl_dir.is_dir():
        files.extend(p for p in proj_tpl_dir.glob("*.md") if p.is_file())

    changed = 0
    for fp in files:
        txt = fp.read_text(encoding="utf-8")
        orig = txt
        if prev_vault_root and prev_vault_root != mapping["{{VAULT_ROOT}}"]:
            txt = txt.replace(prev_vault_root, mapping["{{VAULT_ROOT}}"])
        for k, v in mapping.items():
            txt = txt.replace(k, v)
        if txt != orig:
            fp.write_text(txt, encoding="utf-8")
            changed += 1
    return changed


def _ensure_dirs(target: Path, projects_root: Path) -> None:
    for sub in ("记录", "解读", "纪要", "暂存", "原始", "附件", "_state", "_governance", "_skill_drafts"):
        (target / sub).mkdir(parents=True, exist_ok=True)
    tpl_src = target / "templates" / "project"
    tpl_dst = projects_root / "_模板"
    if tpl_src.is_dir():
        tpl_dst.mkdir(parents=True, exist_ok=True)
        for fp in tpl_src.glob("*.md"):
            dst = tpl_dst / fp.name
            if not dst.exists():
                shutil.copy2(fp, dst)


def _install_demo_files(target: Path) -> List[str]:
    ex_dir = target / "examples"
    copied: List[str] = []
    if not ex_dir.is_dir():
        return copied
    pairs = [
        ("示例-记录（含关键交流）.md", "记录/2026/11/2026-11-15-2130-示例-论文配图选白底矢量图.md"),
        ("示例-解读（假说）.md", "解读/2026-11-16-示例-学术图表偏好白底矢量风格.md"),
        ("示例-对话纪要.md", "纪要/2026-11-15-示例-论文架构图风格讨论.md"),
    ]
    for src_name, dst_rel in pairs:
        s = ex_dir / src_name
        d = target / dst_rel
        if s.is_file() and not d.exists():
            d.parent.mkdir(parents=True, exist_ok=True)
            txt = s.read_text(encoding="utf-8")
            # 修正示例解读里的证据链相对路径，让 build-index 双链校验直接通过
            if src_name == "示例-解读（假说）.md":
                txt = txt.replace(
                    "(示例-记录（含关键交流）.md)",
                    "(../记录/2026/11/2026-11-15-2130-示例-论文配图选白底矢量图.md)",
                )
            d.write_text(txt, encoding="utf-8")
            copied.append(dst_rel)
    return copied


def main() -> int:
    env = _detect_env()

    parser = argparse.ArgumentParser(description="my-ai-brain（个人 AI 记忆与多 Agent 协作系统）跨平台一键初始化脚本")
    parser.add_argument("--detect", action="store_true", help="仅输出本机环境检测 JSON（供 AI 自动判断），不修改任何文件")
    parser.add_argument("--non-interactive", action="store_true", help="非交互模式（按命令行参数直接生成配置，适合 AI 自动调用）")
    parser.add_argument("--target", default=str(REPO_ROOT), help="记忆库安装目录（默认当前仓库目录）")
    parser.add_argument("--projects-dir", default="", help="项目文件夹目录（默认与库同级的 项目/）")
    parser.add_argument("--mode", choices=("pure", "orca"), default="", help="使用模式：pure=纯记忆库（Win/Mac/Linux 通用）；orca=Orca 多 Bot 完整版（macOS）")
    parser.add_argument("--model-tier", choices=tuple(MODEL_TIERS.keys()), default="", help="语义检索模型档位")
    parser.add_argument("--ollama-url", default="", help="自定义 Ollama 地址（选 tier3-remote 时填写，如 http://100.x.y.z:11434）")
    parser.add_argument("--embed-model", default="", help="自定义 Ollama 向量模型名（覆盖档位默认模型）")
    parser.add_argument("--bot-pack", choices=tuple(BOT_PACKS.keys()), default="core3", help="Orca Bot 角色包（仅 mode=orca）")
    parser.add_argument("--schedule", choices=tuple(SCHEDULES.keys()), default="normal", help="作息预设：normal(03:00切日) 或 nightowl(05:00切日)")
    parser.add_argument("--readonly-lock", choices=("on", "off"), default="", help="是否开启记录只读锁（默认纯记忆库/Windows 关、Orca 版开）")
    parser.add_argument("--monthly-blindspot", choices=("on", "off"), default="on", help="是否推荐开启每月 1 号「找出我的问题」任务")
    parser.add_argument("--with-demo", action="store_true", help="顺带放入 3 篇虚构示例档案，方便立刻体验搜索和开机桌面")
    parser.add_argument("--skip-build", action="store_true", help="跳过初始化后的首次 build-index.py 构建")
    args = parser.parse_args()

    if args.detect:
        print(json.dumps(env, ensure_ascii=False, indent=2))
        return 0

    print("=" * 60)
    print("  my-ai-brain（个人 AI 记忆与多 Agent 协作系统）初始化向导")
    print("=" * 60)
    print(f"检测到环境：{env['os_name']} | Python {env['python_version']} | "
          f"jieba={'已装' if env['has_jieba'] else '未装(可选)'} | "
          f"本地Ollama={'在线' if env['ollama_local_online'] else '未运行'} | "
          f"Orca={'已装' if env['has_orca'] else '未装'}")

    if args.non_interactive:
        target = Path(os.path.expanduser(args.target)).resolve()
        mode = args.mode or ("orca" if (sys.platform == "darwin" and env["has_orca"]) else "pure")
        tier = args.model_tier or ("tier1-qwen06b" if env["ollama_local_online"] else "tier0")
        ollama_url = args.ollama_url or MODEL_TIERS[tier]["ollama_url"]
        embed_model = args.embed_model or MODEL_TIERS[tier]["embed_model"]
        bot_pack = args.bot_pack
        schedule_key = args.schedule
        if args.readonly_lock:
            readonly_lock = args.readonly_lock == "on"
        else:
            readonly_lock = (mode == "orca" and os.name != "nt")
        monthly_blindspot = args.monthly_blindspot == "on"
        with_demo = args.with_demo
    else:
        raw_target = input(f"\n记忆库放在哪个目录？[直接回车用当前目录: {REPO_ROOT}]: ").strip()
        target = Path(os.path.expanduser(raw_target)).resolve() if raw_target else REPO_ROOT.resolve()

        default_mode = "orca" if (sys.platform == "darwin" and env["has_orca"]) else "pure"
        mode = _ask_choice(
            "1. 选使用方式：",
            [
                ("pure", "纯记忆库版（Windows / macOS / Linux 通用；配 Antigravity / Cursor / Claude Code 等任意 AI）"),
                ("orca", "Orca 多 Bot 完整版（目前适合 macOS；支持自动清晨归档、多角色协作与管家早报）"),
            ],
            default_mode,
        )

        default_tier = "tier1-qwen06b" if env["ollama_local_online"] else "tier0"
        tier = _ask_choice(
            "2. 选语义检索 / 向量模型档位（以后随时可改配置切换）：",
            [(k, v["label"]) for k, v in MODEL_TIERS.items()],
            default_tier,
        )
        ollama_url = MODEL_TIERS[tier]["ollama_url"]
        embed_model = MODEL_TIERS[tier]["embed_model"]
        if tier == "tier3-remote":
            u = input("  请输入远端 Ollama 地址（例如 http://100.x.y.z:11434）: ").strip()
            if u:
                ollama_url = u
            m = input(f"  请输入远端向量模型名 [回车默认 {embed_model}]: ").strip()
            if m:
                embed_model = m

        bot_pack = "core3"
        if mode == "orca":
            bot_pack = _ask_choice(
                "3. 选 Orca Bot 团队规模：",
                [(k, v["label"]) for k, v in BOT_PACKS.items()],
                "core3",
            )

        schedule_key = _ask_choice(
            "4. 选作息切日点（深夜聊天算前一天，不会把半夜长谈拦腰截断）：",
            [(k, v["label"]) for k, v in SCHEDULES.items()],
            "normal",
        )

        default_lock = (mode == "orca" and os.name != "nt")
        readonly_lock = _ask_yes_no(
            "5. 是否开启「正式记录只读锁」（防手滑误改；习惯在 Obsidian 直接手改笔记请选 n）？",
            default=default_lock,
        )
        monthly_blindspot = True
        if mode == "orca":
            monthly_blindspot = _ask_yes_no(
                "   是否计划启用每月 1 号「找出我的问题」自动分析任务？",
                default=True,
            )
        with_demo = _ask_yes_no(
            "6. 要不要先放 3 篇虚构示例档案，方便马上体验搜索和开机桌面（随时可删）？",
            default=True,
        )

    sched = SCHEDULES[schedule_key]
    projects_root = Path(os.path.expanduser(args.projects_dir)).resolve() if args.projects_dir else (target.parent / "项目")

    _copy_vault_if_external(target)
    _ensure_dirs(target, projects_root)

    cfg_path = target / "工具" / "config.json"
    prev_root = ""
    if cfg_path.is_file():
        try:
            old_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(old_cfg, dict):
                prev_root = str(old_cfg.get("library_root") or "")
        except Exception:
            pass

    orca_bots_dir = os.path.expanduser("~/.orca/bots")
    global_skills_dir = os.path.expanduser("~/.agents/skills")
    orca_bin = env["orca_bin"] or ("/Applications/Orca.app/Contents/Resources/bin/orca" if sys.platform == "darwin" else "orca")

    cfg_obj: Dict[str, Any] = {
        "_comment": f"由 setup.py 生成（mode={mode}, tier={tier}, schedule={schedule_key}）。可随时修改后重跑 build-index.py。",
        "library_root": str(target),
        "ollama_url": ollama_url,
        "embed_model": embed_model or "qwen3-embedding:0.6b",
        "embed_dimensions": "auto",
        "probe_timeout_sec": 0.45,
        "embed_timeout_sec": 2.5,
        "build_embed_timeout_sec": 30.0,
        "circuit_cooldown_sec": 90,
        "vec_min_score": 0.48,
        "logical_day_cut_hour": sched["cut_hour"],
        "boot_recent_hours": 72,
        "readonly_lock": readonly_lock,
        "orca_sync_enabled": (mode == "orca"),
        "orca_bots_dir": orca_bots_dir,
        "orca_bin": orca_bin if mode == "orca" else "",
    }
    cfg_path.write_text(json.dumps(cfg_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    now = dt.datetime.now()
    day30 = (now + dt.timedelta(days=29)).replace(hour=14, minute=0, second=0, microsecond=0)
    mapping = {
        "{{VAULT_ROOT}}": str(target),
        "{{PROJECTS_ROOT}}": str(projects_root),
        "{{RAW_VAULT_ROOT}}": str(target.parent / "_AI_raw_vault"),
        "{{WORKSPACE_ROOT}}": str(target.parent),
        "{{ORCA_BOTS_DIR}}": orca_bots_dir,
        "{{GLOBAL_SKILLS_DIR}}": global_skills_dir,
        "{{ORCA_BIN}}": orca_bin,
        "{{PYTHON}}": env["py_cmd"],
        "{{CUT_HOUR_STR}}": f"{sched['cut_hour']:02d}:00",
        "{{ARCHIVE_TIME}}": f"{sched['archive_hour']:02d}:{sched['archive_minute']:02d}",
        "{{ARCHIVE_HOUR}}": str(sched["archive_hour"]),
        "{{ARCHIVE_MINUTE}}": str(sched["archive_minute"]),
        "{{STEWARD_TIME}}": f"{sched['steward_hour']:02d}:{sched['steward_minute']:02d}",
        "{{STEWARD_HOUR}}": str(sched["steward_hour"]),
        "{{STEWARD_MINUTE}}": str(sched["steward_minute"]),
        "{{INSTALLED_DATE}}": now.strftime("%Y-%m-%d"),
        "{{DAY30_REVIEW_AT}}": day30.strftime("%Y-%m-%d 14:00"),
        "{{DAY30_REVIEW_ISO}}": day30.strftime("%Y-%m-%dT14:00:00+08:00"),
    }
    rendered_cnt = _render_placeholders(target, mapping, prev_vault_root=prev_root)

    demo_copied: List[str] = []
    if with_demo:
        demo_copied = _install_demo_files(target)

    # 首次构建索引与开机桌面
    build_ok = True
    build_out = ""
    if not args.skip_build:
        cmd = [sys.executable, "-B", str(target / "工具" / "build-index.py"), str(target)]
        if not ollama_url:
            cmd.append("--no-vec")
        if not readonly_lock:
            cmd.append("--no-lock")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        build_ok = proc.returncode == 0
        build_out = (proc.stdout + "\n" + proc.stderr).strip()

    print("\n" + "=" * 60)
    print("  ✅ 初始化完成！")
    print("=" * 60)
    print(f"- 记忆库目录：{target}")
    print(f"- 使用模式  ：{'Orca 多 Bot 完整版' if mode == 'orca' else '纯记忆库版（跨平台通用）'}")
    print(f"- 模型档位  ：{MODEL_TIERS[tier]['label']}")
    print(f"- 只读锁    ：{'开启' if readonly_lock else '关闭（可直接用 Obsidian 编辑记录）'}")
    print(f"- 已生成配置：{cfg_path}（替换了 {rendered_cnt} 份规则与模板中的路径）")
    if demo_copied:
        print(f"- 已放入示例：{len(demo_copied)} 篇（随时可删）")
    if not args.skip_build:
        print(f"- 首次构建  ：{'成功 ✅' if build_ok else '需排查 ⚠️'}")
        if build_out:
            for ln in build_out.splitlines()[:8]:
                print(f"    {ln}")

    if tier != "tier0" and not env["ollama_local_online"] and tier != "tier3-remote":
        print(f"\n⚠️ 提示：你选了 `{embed_model}`，但本机还没检测到运行中的 Ollama。")
        print(f"   装好 Ollama 后执行 `ollama pull {embed_model}`，再跑一次 `{env['py_cmd']} \"{target / '工具' / 'build-index.py'}\"` 即可激活语义检索（未装前本地字面检索已可用）。")

    if not env["has_jieba"]:
        print("\n💡 可选加速：运行 `pip install jieba` 可让中文检索更准（不装也能正常运行）。")

    print("\n--- 把下面 3 行加到你常用 AI 工具的系统指令 / 项目规则里就能立刻用 ---")
    print(f"1. 开聊先读我的共享记忆库桌面：`{target / '_boot.md'}`（完整协作规矩见 `{target / '规则' / '对话.md'}`）。")
    print(f"2. 涉及我的偏好、规矩或以前聊过的事，动手前先查：`{env['py_cmd']} \"{target / '工具' / 'search.py'}\" \"关键词\"`。")
    print(f"3. 我拍板、纠偏、改主意时，随手贴便签：`{env['py_cmd']} \"{target / '工具' / 'note.py'}\" \"我的原话\" --bot AI助手 --dedupe`。")

    if mode == "orca":
        bot_dirs = BOT_PACKS[bot_pack]["dirs"]
        print(f"\n--- Orca 完整版下一步（角色包：{bot_pack}）---")
        print(f"- 角色设定模板已渲染好，位于：`{target / 'templates' / 'bots'}`（目录：{', '.join(bot_dirs)}）")
        print(f"- 定时任务一键命令已渲染好，位于：`{target / 'templates' / 'automations' / 'orca_schedules.md'}`"
              + ("" if monthly_blindspot else "（你选了暂不开启每月 1 号任务，跳过第 3 节即可）"))

    return 0 if build_ok else 1


if __name__ == "__main__":
    sys.exit(main())
