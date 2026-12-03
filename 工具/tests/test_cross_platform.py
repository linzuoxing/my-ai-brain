#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""my-ai-brain 跨平台与初始化自检测试：
1. setup.py --detect 环境检测；
2. 纯记忆库模式外部安装（含示例档案、占位符全替换、config.json 生成、首次构建）；
3. 模拟 Windows 无软链接权限模式（AI_FORCE_NO_SYMLINK=1）的完整构建 -> 检索 -> 记便签 -> 再构建 -> 管家巡检闭环；
4. 关键交流 🤖 隔离、对话纪要最下栏展示且不上开机桌面、只读锁配置开关生效。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
TOOLS_DIR = REPO_ROOT / "工具"
sys.path.insert(0, str(TOOLS_DIR))
import common  # noqa: E402
import search  # noqa: E402


def _run(cmd, env=None):
    merged = os.environ.copy()
    merged["PYTHONDONTWRITEBYTECODE"] = "1"
    if env:
        merged.update(env)
    return subprocess.run(cmd, capture_output=True, text=True, env=merged)


def test_01_detect() -> None:
    p = _run([sys.executable, str(REPO_ROOT / "setup.py"), "--detect"])
    assert p.returncode == 0, p.stderr
    data = json.loads(p.stdout)
    assert data["os_name"] in ("macOS", "Windows", "Linux"), data
    assert "python_version" in data and "has_jieba" in data, data


def test_02_pure_mode_install_and_workflow() -> None:
    with tempfile.TemporaryDirectory(prefix="my-ai-brain-test-") as td:
        vault = Path(td) / "MyBrain"
        p = _run([
            sys.executable, str(REPO_ROOT / "setup.py"),
            "--non-interactive",
            "--target", str(vault),
            "--mode", "pure",
            "--model-tier", "tier0",
            "--schedule", "normal",
            "--readonly-lock", "off",
            "--with-demo",
        ])
        assert p.returncode == 0, (p.stdout, p.stderr)

        cfg = json.loads((vault / "工具" / "config.json").read_text(encoding="utf-8"))
        assert cfg["library_root"] == str(vault.resolve()), cfg
        assert cfg["ollama_url"] == "" and cfg["readonly_lock"] is False and cfg["orca_sync_enabled"] is False, cfg
        assert cfg["logical_day_cut_hour"] == 3, cfg

        # 占位符应已全部替换
        talk_txt = (vault / "规则" / "对话.md").read_text(encoding="utf-8")
        assert "{{VAULT_ROOT}}" not in talk_txt and str(vault.resolve()) in talk_txt

        # 开机桌面：含健康行、假说标题、不含纪要
        boot_txt = (vault / "_boot.md").read_text(encoding="utf-8")
        assert "🩺" in boot_txt and "（假说）" in boot_txt, boot_txt
        assert "讨论纪要" not in boot_txt, boot_txt

        # 实时便签 -> 1 秒即搜到
        pn = _run([
            sys.executable, str(vault / "工具" / "note.py"),
            "写 PPT 每页不超过三行字", "--bot", "AI助手", "--dedupe", "--root", str(vault),
        ])
        assert pn.returncode == 0, (pn.stdout, pn.stderr)

        ps = _run([sys.executable, str(vault / "工具" / "search.py"), "PPT 每页", "--root", str(vault)])
        assert ps.returncode == 0 and "今日实时暂存命中" in ps.stdout and "不超过三行字" in ps.stdout, ps.stdout

        # 三区排序：原话在前，纪要在最下面一栏；🤖 里的 3D 发光被隔离
        res = search.run_search(str(vault), "矢量")
        assert res["status"] == "ok", res
        types = [h["type"] for h in res["hits"]]
        assert "Record" in types and "Digest" in types and types.index("Record") < types.index("Digest"), types
        md = search.format_markdown_output(res, "矢量")
        assert md.find("#### 📚 原始记录命中") < md.find("#### 📝 对话纪要"), md

        res_ai = search.run_search(str(vault), "深色科技感")
        rec_hits = [h for h in res_ai["hits"] if h["type"] == "Record"]
        assert rec_hits and rec_hits[0].get("foil_literal_hit") is True, res_ai

        # readonly_lock=off 生效：示例记录可写
        demo_recs = list((vault / "记录").rglob("*.md"))
        assert demo_recs and os.access(demo_recs[0], os.W_OK), demo_recs


def test_03_windows_no_symlink_snapshot_mode() -> None:
    """模拟 Windows 普通账户无软链接权限（AI_FORCE_NO_SYMLINK=1）：全程不建任何软链，靠 _snapshots/.current 完整跑通。"""
    with tempfile.TemporaryDirectory(prefix="my-ai-brain-win-") as td:
        vault = Path(td) / "WinBrain"
        env_win = {"AI_FORCE_NO_SYMLINK": "1"}
        p = _run([
            sys.executable, str(REPO_ROOT / "setup.py"),
            "--non-interactive",
            "--target", str(vault),
            "--mode", "pure",
            "--model-tier", "tier0",
            "--readonly-lock", "off",
            "--with-demo",
        ], env=env_win)
        assert p.returncode == 0, (p.stdout, p.stderr)

        # 验证确实未使用软链，而是使用 _snapshots/.current 指针文件
        assert not (vault / "_snapshots" / "current").exists()
        ptr = vault / "_snapshots" / ".current"
        assert ptr.is_file() and ptr.read_text(encoding="utf-8").strip().startswith("gen_")

        snap_dir, is_snap = common.resolve_active_snapshot_dir(str(vault))
        assert is_snap and Path(snap_dir).is_dir() and (Path(snap_dir) / "_fts.db").is_file()

        # 检索必须能通过指针文件命中
        ps = _run([sys.executable, str(vault / "工具" / "search.py"), "白底矢量", "--root", str(vault), "--json"], env=env_win)
        assert ps.returncode == 0, ps.stderr
        sdata = json.loads(ps.stdout)
        assert sdata["status"] == "ok" and len(sdata["hits"]) >= 1, sdata

        # 再次构建 + 管家巡检也正常
        pb2 = _run([sys.executable, str(vault / "工具" / "build-index.py"), str(vault), "--no-vec"], env=env_win)
        assert pb2.returncode == 0, (pb2.stdout, pb2.stderr)

        pg = _run([sys.executable, str(vault / "工具" / "governance.py"), "--root", str(vault), "check", "--json"], env=env_win)
        assert pg.returncode == 0, (pg.stdout, pg.stderr)
        gdata = json.loads(pg.stdout)
        assert "should_speak" in gdata, gdata


def test_04_repo_privacy_hygiene() -> None:
    forbidden = ("/Users/mac", "100.71.231.55", "人生阿", "HP ProBook", "M1 Pro", "AIGC资料库", "f3713596", "7347ec40", "bc706278")
    for p in REPO_ROOT.rglob("*"):
        if ".git" in p.parts or not p.is_file():
            continue
        if p.name == "test_cross_platform.py":
            continue
        try:
            txt = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for token in forbidden:
            assert token not in txt, f"隐私词 `{token}` 残留于 {p.relative_to(REPO_ROOT)}"
    assert not (REPO_ROOT / "工具" / "config.json").exists(), "模板仓库不应包含本机 config.json"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS: {name}", flush=True)
    print("\n🎉 ALL my-ai-brain CROSS-PLATFORM & PRIVACY TESTS PASSED!")
