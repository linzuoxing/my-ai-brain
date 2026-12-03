#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人上下文库 v2.8 公共底层库（纯 Python 3.9+ 标准库，零第三方依赖）。"""

from __future__ import annotations

import array
import contextlib
import datetime as dt
import errno
import json
import math
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple

try:
    import fcntl as _fcntl  # type: ignore[import-not-found]
except ImportError:
    _fcntl = None  # Windows

try:
    import msvcrt as _msvcrt  # type: ignore[import-not-found]
except ImportError:
    _msvcrt = None

LOCK_SH: int = getattr(_fcntl, "LOCK_SH", 1)
LOCK_EX: int = getattr(_fcntl, "LOCK_EX", 2)
LOCK_NB: int = getattr(_fcntl, "LOCK_NB", 4)
LOCK_UN: int = getattr(_fcntl, "LOCK_UN", 8)


def ensure_utf8_stdio() -> None:
    """Windows 终端默认可能为 GBK 编码，直接打印 emoji 会报 UnicodeEncodeError；统一设为 UTF-8。"""
    if os.name != "nt":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


ensure_utf8_stdio()

HOT_BUFFER_START = "<!-- HOT_BUFFER_START -->"
HOT_BUFFER_END = "<!-- HOT_BUFFER_END -->"
HOT_MIN_RESERVE = 768
LIB_POINTER_MARKER = "<!-- AI_CONTEXT_LIB_POINTER -->"
PROD_LIBRARY_ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_ORCA_BOTS_DIR_DEFAULT = os.path.expanduser("~/.orca/bots")
ARCHIVER_BOT_NAMES: Set[str] = {"归档", "archiver", "archive", "整理", "归档bot", "整理bot"}
STEWARD_BOT_NAMES: Set[str] = {"管家", "系统管家", "steward", "skill管家", "skill管理者", "演化官"}
SYSTEM_BOT_NAMES: Set[str] = ARCHIVER_BOT_NAMES | STEWARD_BOT_NAMES


def find_orca_bin(cfg: Optional[Dict[str, Any]] = None) -> str:
    """按优先级探测 Orca CLI 路径：配置项 > 环境变量 > PATH > macOS 默认安装位置。"""
    candidates: List[str] = []
    if isinstance(cfg, dict) and str(cfg.get("orca_bin") or "").strip():
        candidates.append(os.path.expanduser(str(cfg["orca_bin"]).strip()))
    env_bin = os.environ.get("ORCA_BIN", "").strip()
    if env_bin:
        candidates.append(os.path.expanduser(env_bin))
    which_bin = shutil.which("orca")
    if which_bin:
        candidates.append(which_bin)
    if sys.platform == "darwin":
        candidates.append("/Applications/Orca.app/Contents/Resources/bin/orca")
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return "/Applications/Orca.app/Contents/Resources/bin/orca" if sys.platform == "darwin" else "orca"


def default_orca_session_db() -> str:
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/orca/agent-session-domain.db")
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "orca", "agent-session-domain.db")
    return os.path.expanduser("~/.config/orca/agent-session-domain.db")

LIST_KEYS = {"tags", "scope", "supersedes", "refines", "aliases"}
VALID_DOC_TYPES = {"Record", "Interpretation", "Context", "Guide", "Digest"}
# Digest = 对话纪要（第 6 条 / 例外 ②）：AI 概括，只进检索最下面一栏，不上开机桌面、不参与演进链、不能当偏好证据
DIGEST_DOC_TYPE = "Digest"
EVOLVABLE_DOC_TYPES = {"Record", "Interpretation"}

MRL_MODEL_PREFIXES: Tuple[str, ...] = (
    "qwen3-embedding",
    "nomic-embed-text",
    "embeddinggemma",
    "gte-qwen",
)

NON_MRL_MODEL_PREFIXES: Tuple[str, ...] = (
    "bge-",
    "mxbai-",
    "all-minilm",
    "snowflake-arctic-embed",
)

CJK_STOP_UNIGRAMS: Set[str] = set(
    "的了着过吗呢吧啊呀哦嘛么在是有和与及或把被让给对从向往到于也都就才又还再很太更最不没别我你他她它这那之其个"
)

# 跨界二元组黏连停用字：排除「对/过/还/不/太/没/在/有/和/从/到」等高频实义构词字，避免误伤「对话/对白/还原/太青/不到」
GLUE_STOP_UNIGRAMS: Set[str] = CJK_STOP_UNIGRAMS - set("对过还不太没在有和从到")

# 3字短词优先剥离句末语气/助词，避免「个案了」先从左侧误剥「个」变成「案了」
_TRAILING_SENTENCE_PARTICLES: Set[str] = set("了着吗呢吧啊呀哦嘛么的")
# 句末虚词同形字结尾的真实双字实词白名单，避免「目的是什么/标的是什么/网吧怎么走」被整句弱化门禁误杀
_LEXICAL_PARTICLE_END_NOUNS: FrozenSet[str] = frozenset({
    "目的", "标的",
    "酒吧", "网吧", "贴吧", "氧吧", "水吧", "清吧", "书吧", "茶吧", "迪吧",
    "餐吧", "咖吧", "唱吧", "漫吧",
    "毛呢", "花呢", "粗呢", "喇嘛",
    "沉着", "执着", "衣着", "穿着", "附着", "胶着", "活着", "开着", "拿着",
    "打的",
    "明了", "知了", "未了",
})
_GENERIC_FILLER_PARTICLE_HEADS: FrozenSet[str] = frozenset("弄搞做干办整定算看想说问讲聊提是对行好")
# 3字短词优先从左侧剥离的程度/否定/指示/副词/代词前缀（如「太难过/不难过/没拿到/这方向」->「难过/拿到/方向」）
_LEFT_MODIFIER_PREFIXES: Set[str] = set("很太更最不没别这那之其也都就才又再我你他她它")
# 3字短词（首字非左修饰前缀时）优先从右侧剥离的句末助词/体貌/介词/连词后缀（如「对白过/对白到/个案从/个案有」->「对白/个案」）
_TRAILING_SUFFIX_STOPS: Set[str] = _TRAILING_SENTENCE_PARTICLES | set("过有在到从给于与及和或把被让是")
# 4+字连续片段中不入 FTS OR 检索、但需保留边界邻接追踪的高频虚词二元组
_DROPPED_WEAK_SKIPPED_BIGRAMS: Set[str] = {"我的", "你的", "他的", "是在"}
_SKIPPED_STOP_BIGRAMS: Set[str] = _DROPPED_WEAK_SKIPPED_BIGRAMS | {"了一"}
AUXILIARY_CONTEXT_TOKENS: FrozenSet[str] = frozenset({"状态", "条件", "环境", "处理", "结果", "方法", "方式"})
NUMERAL_ONE_CLASSIFIERS: FrozenSet[str] = frozenset("件个点次下些种项番回")

# 允许与紧邻短字母/数字向右绑定成专有代号的单位、量词与后缀（排除「说/写/改/发」等动词）
_RIGHT_UNIT_CHARS: Set[str] = set(
    "站版档级组类区号楼栋房层路线型代端盘卡口键位期届步项条节篇卷章款点度分秒天周月年次轮批套台件支把张页份盒袋箱瓶杯颗粒个名"
)

QUERY_NOISE_PHRASES: Tuple[str, ...] = (
    "帮我查一下",
    "帮我找一下",
    "帮我搜一下",
    "帮我看看",
    "我一直想问你",
    "我一直想问",
    "查一下",
    "搜一下",
    "找一下",
    "我想知道",
    "我记得",
    "我之前",
    "我以前",
    "是不是",
    "有没有",
    "请问",
    "好像",
    "大概",
    "怎么样",
    "什么时候",
    "什么",
    "怎么",
    "为什么",
    "哪些",
    "哪个",
)

_CLAUSE_ABOUT_RE = re.compile(r"(?:^|[\s,，。！？!?；;：:])关于\s*")

GENERIC_WEAK_TOKENS: Set[str] = {
    "看法", "想法", "觉得", "时候", "事情", "东西", "问题", "方面",
    "情况", "意思", "内容", "部分", "地方", "以前", "上次", "之后",
    "现在", "今天", "昨天", "明天", "一下", "一些", "一个", "这个",
    "那个", "自己", "我们", "你们", "他们", "她们", "它们", "大家", "咱们", "可以", "应该", "需要", "如果",
    "一般", "平时", "平常", "通常", "一直", "不要", "后来",
    "事后", "的事", "想问", "问你", "之前", "那件", "件事", "样了",
    "记得", "说过", "有关", "相关", "还是", "或者", "而且", "并且", "可能", "其实",
    "已经", "刚才", "最近", "就是", "不是", "没有", "还有", "以及",
    "然后", "不过", "但是", "因为", "所以", "比较", "有点", "感觉",
    "好像", "大概", "到底", "具体", "多少", "怎样", "如何", "这边",
    "那边", "这里", "那里", "前面", "后面", "下次", "这次", "那样",
    "这样", "那么", "这么", "从来", "过程", "程度", "这事", "那事", "在意", "这种", "那种",
    "这件", "那点", "这点", "那次", "这项", "那项", "这回", "那回",
    "这些", "那些", "这下", "那下", "这番", "那番",
    "里面", "外面",
    *(c + "事" for c in NUMERAL_ONE_CLASSIFIERS),
    *("一" + c + "事" for c in NUMERAL_ONE_CLASSIFIERS),
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "ollama_url": "",
    "library_root": "",
    "embed_model": "qwen3-embedding:0.6b",
    "embed_dimensions": "auto",
    "probe_timeout_sec": 0.45,
    "embed_timeout_sec": 2.5,
    "build_embed_timeout_sec": 60.0,
    "build_embed_batch_size": 8,
    "lock_timeout_sec": 30.0,
    "circuit_cooldown_sec": 90,
    "digest_cache_ttl_sec": 600,
    "vec_min_score": 0.48,
    "logical_day_cut_hour": 5,
    "boot_recent_hours": 72,
    "boot_max_bytes": 6144,
    "boot_max_interps": 20,
    "index_txt_max_entries": 300,
    "index_txt_max_bytes": 122880,
    "tags_txt_max_entries": 100,
    "readonly_lock": True,
    "orca_sync_enabled": False,
    "orca_bots_dir": os.path.expanduser("~/.orca/bots"),
    "orca_bin": "",
    "orca_bot_scopes": {},
    "idle_watch_dirs": [],
}

_CJK_RANGE = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
_CJK_RUN_RE = re.compile(f"[{_CJK_RANGE}]+")
_ASCII_RUN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.\-]*")
_CJK_ASCII_RE = re.compile(f"[{_CJK_RANGE}][a-zA-Z0-9]{{1,8}}")
_ASCII_CJK_RE = re.compile(f"[a-zA-Z0-9]{{1,8}}[{_CJK_RANGE}]")
_SPACED_NUM_UNIT_RE = re.compile(r"(?<![a-z0-9_.\-])(\d{1,4})[ \t]+([" + "".join(_RIGHT_UNIT_CHARS) + r"])")
_PIECES_RE = re.compile(f"[a-z0-9][a-z0-9_.\\-]*|[{_CJK_RANGE}]+")
_UNICODE_LINEBREAK_RE = re.compile(r"[\r\n\u0085\u2028\u2029\x0b\x0c]+")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")


def default_library_root() -> str:
    tools_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(tools_dir)


def prod_library_root() -> str:
    """权威生产库根目录（始终锁定真实生产库，不随脚本副本或环境变量漂移，杜绝击穿生产 Orca 护栏）。"""
    return os.path.realpath(PROD_LIBRARY_ROOT_DEFAULT)


def is_same_dir_nofollow(path_a: str, path_b: str) -> bool:
    """用 os.path.samefile + O_NOFOLLOW 语义判断两目录是否指向同一真实目录，拒绝任何软链路径。"""
    a = os.path.abspath(os.path.expanduser(str(path_a or "").strip()))
    b = os.path.abspath(os.path.expanduser(str(path_b or "").strip()))
    if not a or not b or os.path.islink(a) or os.path.islink(b):
        return False
    if not os.path.isdir(a) or not os.path.isdir(b):
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a).lower() == os.path.realpath(b).lower()


def is_prod_library_root(root: str) -> bool:
    """仅当 root 非软链且 os.path.samefile 指向权威生产库时返回 True。"""
    return is_same_dir_nofollow(root, PROD_LIBRARY_ROOT_DEFAULT)


def is_prod_orca_bots_dir(bots_dir: str) -> bool:
    """判断给定目录是否指向或位于生产 `~/.orca/bots`（含大小写别名、尾部斜杠、`/System/Volumes/Data` 或软链指入）。"""
    raw = str(bots_dir or "").strip()
    if not raw:
        return False
    clean = os.path.abspath(os.path.expanduser(raw))
    prod_real = os.path.realpath(PROD_ORCA_BOTS_DIR_DEFAULT)
    if os.path.exists(PROD_ORCA_BOTS_DIR_DEFAULT):
        if os.path.exists(clean) and not os.path.islink(clean):
            try:
                if os.path.samefile(clean, PROD_ORCA_BOTS_DIR_DEFAULT):
                    return True
            except OSError:
                pass
    clean_real = os.path.realpath(clean)
    return clean_real == prod_real or clean_real.startswith(prod_real + os.sep)


def sanitize_single_line(text: str) -> str:
    """将包括 U+2028 / U+2029 在内的所有换行为单行空格，防止伪造热区控制标记。"""
    return _UNICODE_LINEBREAK_RE.sub(" ", text).strip()


def split_markdown_lines_keepends(text: str) -> List[str]:
    """严格仅按真实 ASCII 换行（CRLF / LF / CR）切行，绝不被 U+2028 / U+2029 拆断 JSONL 或热区。"""
    if not text:
        return []
    parts = re.findall(r"[^\r\n]*(?:\r\n|\n|\r|$)", text)
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def safe_unlink(path: str) -> None:
    if os.path.lexists(path):
        try:
            os.unlink(path)
        except OSError:
            pass


def safe_read_json_dict(path: str) -> Optional[Dict[str, Any]]:
    if not path or os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        loaded = json.loads(safe_read_regular_utf8(path))
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        return None


def safe_read_regular_utf8(path: str) -> str:
    """非阻塞打开并校验仅限普通文件（杜绝命名管道 FIFO 卡死整个构建队列与 TOCTOU 竞争；兼容 Windows O_BINARY）。"""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"非普通文件（mode={oct(st.st_mode)}），拒绝读取以防阻塞或越界")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read()
        return raw.decode("utf-8")
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _flock_fd(fd: int, op: int) -> None:
    """跨平台文件锁原语：POSIX 走 fcntl.flock，Windows 走 msvcrt.locking。"""
    if _fcntl is not None:
        _fcntl.flock(fd, op)
        return
    if _msvcrt is not None:
        is_unlock = bool(op & LOCK_UN)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if is_unlock:
                _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
            else:
                _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if not is_unlock and exc.errno in (errno.EACCES, errno.EDEADLOCK, 13, 36):
                raise OSError(errno.EAGAIN, str(exc)) from exc
            raise
        return
    # 极端无锁平台降级为无操作，避免直接崩溃
    return


def _open_lock_fd_nofollow(
    lock_path: str,
    *,
    create: bool = True,
    ensure_parent: bool = False,
) -> Tuple[int, str]:
    """用 O_NOFOLLOW + 父目录 lstat 校验打开锁文件，避免 macOS openat(dir_fd, O_CREAT) 并发 ENOENT 竞争并杜绝软链/FIFO。"""
    abs_lock = os.path.abspath(lock_path)
    parent = os.path.dirname(abs_lock)
    name = os.path.basename(abs_lock)
    if not name:
        raise OSError(errno.EINVAL, f"非法锁文件路径：`{lock_path}`")
    if os.path.islink(parent):
        raise OSError(errno.ELOOP, f"锁文件父目录为软链接，拒绝加锁：`{parent}`")
    if ensure_parent and not os.path.lexists(parent):
        os.makedirs(parent, exist_ok=True)
    if os.path.islink(parent):
        raise OSError(errno.ELOOP, f"锁文件父目录为软链接，拒绝加锁：`{parent}`")
    pst = os.lstat(parent)
    if not stat.S_ISDIR(pst.st_mode):
        raise OSError(errno.ENOTDIR, f"锁文件父路径不是目录：`{parent}`")
    if os.path.islink(abs_lock):
        raise OSError(errno.ELOOP, f"锁文件为软链接，拒绝加锁：`{abs_lock}`")

    no_follow = getattr(os, "O_NOFOLLOW", 0)
    non_block = getattr(os, "O_NONBLOCK", 0)
    binary_flag = getattr(os, "O_BINARY", 0)
    # Windows msvcrt.locking 需要写句柄，统一以 RDWR 打开（create=False 且不存在时仍抛出 FileNotFoundError）
    if create:
        flags = os.O_CREAT | os.O_RDWR | no_follow | non_block | binary_flag
    else:
        open_rw = os.O_RDWR if os.name == "nt" else os.O_RDONLY
        flags = open_rw | no_follow | non_block | binary_flag
    fd = os.open(abs_lock, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            fd = -1
            raise OSError(errno.EINVAL, f"锁文件不是普通文件：`{abs_lock}`")
        # 复核父目录未被替换为软链且仍与打开前同 inode（Windows 上 st_ino 可能为 0，仅在非零时比对）
        pst_after = os.lstat(parent)
        if stat.S_ISLNK(pst_after.st_mode) or (
            pst.st_ino != 0 and (pst_after.st_dev, pst_after.st_ino) != (pst.st_dev, pst.st_ino)
        ):
            os.close(fd)
            fd = -1
            raise OSError(errno.ELOOP, f"锁文件父目录在加锁期间发生变更：`{parent}`")
        ret_fd = fd
        fd = -1
        return ret_fd, abs_lock
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


@contextlib.contextmanager
def acquire_lock_nofollow(
    lock_path: str,
    mode: int = LOCK_EX,
    timeout_sec: Optional[float] = 30.0,
    poll_interval: float = 0.05,
    create: bool = True,
    ensure_parent: bool = False,
) -> Iterator[int]:
    """防软链、带有限超时的跨进程文件锁上下文管理器（POSIX fcntl / Windows msvcrt）。"""
    fd, abs_lock = _open_lock_fd_nofollow(lock_path, create=create, ensure_parent=ensure_parent)
    nonblocking = bool(mode & LOCK_NB)
    base_mode = mode & ~LOCK_NB
    try:
        if nonblocking or (timeout_sec is not None and float(timeout_sec) <= 0):
            _flock_fd(fd, base_mode | LOCK_NB)
        else:
            deadline = None if timeout_sec is None else (time.monotonic() + max(0.01, float(timeout_sec)))
            while True:
                try:
                    _flock_fd(fd, base_mode | LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"等待文件锁超时（>{float(timeout_sec):.1f}s）：`{abs_lock}`"
                        ) from exc
                    rem = (deadline - time.monotonic()) if deadline is not None else poll_interval
                    time.sleep(min(poll_interval, max(0.005, rem)))
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    try:
        yield fd
    finally:
        try:
            _flock_fd(fd, LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def probe_lock_status_nofollow(lock_path: str) -> str:
    """非阻塞探测锁状态：返回 'free' | 'held' | 'missing' | 'symlink_error'。"""
    abs_lock = os.path.abspath(lock_path)
    if os.path.islink(abs_lock) or os.path.islink(os.path.dirname(abs_lock)):
        return "symlink_error"
    try:
        fd, _ = _open_lock_fd_nofollow(abs_lock, create=False, ensure_parent=False)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "symlink_error"
    try:
        try:
            _flock_fd(fd, LOCK_EX | LOCK_NB)
            try:
                _flock_fd(fd, LOCK_UN)
            except OSError:
                pass
            return "free"
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return "held"
            return "symlink_error"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def record_archive_run(
    root: str,
    stage: str,
    status: str,
    detail: str = "",
    extra: Optional[Dict[str, Any]] = None,
    clear_last_failed: bool = False,
) -> None:
    """统一写入 `_state/archive_last_run.json`，并保留未确认的粘滞历史失败 (`last_failed`)。"""
    try:
        clean_root = os.path.abspath(root)
        if os.path.islink(clean_root) or not os.path.isdir(clean_root):
            return
        state_dir = os.path.join(clean_root, "_state")
        if os.path.islink(state_dir):
            return
        os.makedirs(state_dir, exist_ok=True)
        lr_fp = os.path.join(state_dir, "archive_last_run.json")
        if os.path.islink(lr_fp):
            return

        prev = safe_read_json_dict(lr_fp) or {}

        now_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now_ts = time.time()
        payload: Dict[str, Any] = {
            "stage": stage,
            "status": status,
            "detail": detail,
            "at": now_at,
            "ts": now_ts,
        }
        if status == "failed":
            payload["last_failed"] = {
                "stage": stage,
                "detail": detail,
                "at": now_at,
                "ts": now_ts,
                "acknowledged": False,
            }
            payload["recovered_after_failure"] = False
        elif not clear_last_failed:
            prev_lf = prev.get("last_failed") if isinstance(prev.get("last_failed"), dict) else None
            if prev_lf is None and prev.get("status") == "failed" and not prev.get("acknowledged"):
                prev_lf = {
                    "stage": prev.get("stage", ""),
                    "detail": prev.get("detail", ""),
                    "at": prev.get("at", ""),
                    "ts": prev.get("ts", 0),
                    "acknowledged": False,
                }
            if prev_lf and not prev_lf.get("acknowledged", False):
                payload["last_failed"] = dict(prev_lf)
                if stage in ("build", "finalize"):
                    payload["recovered_after_failure"] = True
                    payload["recovered_stage"] = stage
                    payload["recovered_at"] = now_at
                elif prev.get("recovered_after_failure"):
                    payload["recovered_after_failure"] = True
                    payload["recovered_stage"] = prev.get("recovered_stage", "")
                    payload["recovered_at"] = prev.get("recovered_at", "")
        if extra:
            payload.update(extra)
        atomic_write_text(lr_fp, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        pass


def acknowledge_archive_failure(root: str, note: str = "") -> bool:
    """确认并清除 `_state/archive_last_run.json` 中未确认的历史失败告警。"""
    clean_root = os.path.abspath(root)
    lr_fp = os.path.join(clean_root, "_state", "archive_last_run.json")
    data = safe_read_json_dict(lr_fp)
    if data is None:
        return False

    changed = False
    now_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    note_clean = note.strip()

    def _mark_ack(obj: Dict[str, Any]) -> bool:
        if obj.get("acknowledged"):
            return False
        obj["acknowledged"] = True
        obj["acknowledged_at"] = now_at
        if note_clean:
            obj["acknowledged_note"] = note_clean
        return True

    lf = data.get("last_failed")
    if isinstance(lf, dict) and _mark_ack(lf):
        changed = True
    if data.get("status") == "failed" and _mark_ack(data):
        changed = True
    if changed:
        atomic_write_text(lr_fp, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return changed


def compute_raw_day_fingerprint(raw_fp: str) -> Tuple[str, List[str]]:
    """计算 `原始/YYYY-MM-DD.jsonl` 的规范内容指纹与 message_id 列表（用于 P1-6 幂等重跑检测）。"""
    import hashlib as _hashlib

    if not raw_fp or os.path.islink(raw_fp) or not os.path.isfile(raw_fp):
        return "", []
    try:
        content = safe_read_regular_utf8(raw_fp)
    except Exception:
        return "", []
    canon_rows: List[str] = []
    msg_ids: List[str] = []
    for ln in content.split("\n"):
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                mid = str(obj.get("message_id") or "").strip()
                txt = str(obj.get("text") or "").strip()
                if mid:
                    msg_ids.append(mid)
                canon_rows.append(json.dumps({"message_id": mid, "text": txt}, ensure_ascii=False, sort_keys=True))
                continue
        except Exception:
            pass
        canon_rows.append(s)
    canon_rows.sort()
    digest = _hashlib.sha256("\n".join(canon_rows).encode("utf-8")).hexdigest()
    return digest, sorted(set(msg_ids))


def parse_positive_float(
    cfg: Dict[str, Any],
    key: str,
    default: float,
    allow_zero: bool = False,
    max_val: float = 3600.0,
) -> Tuple[float, Optional[str]]:
    """集中校验数值型配置（拦截 None / 误填字符串 / 负数 / NaN / 超大溢出值如 1e100）。"""
    if key not in cfg:
        return default, None
    raw = cfg.get(key)
    if raw is None or isinstance(raw, bool):
        return default, f"配置项 `{key}` 无效（当前值 {raw!r}）"
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default, f"配置项 `{key}` 无效（当前值 {raw!r}）"
    if not math.isfinite(val) or (val < 0.0 if allow_zero else val <= 0.0) or val > max_val:
        return default, f"配置项 `{key}` 超出合理范围（当前值 {raw!r}，上限 {max_val}）"
    return val, None


def parse_int_in_range(
    cfg: Dict[str, Any],
    key: str,
    default: int,
    min_val: int,
    max_val: int,
) -> Tuple[int, Optional[str]]:
    if key not in cfg:
        return default, None
    raw = cfg.get(key)
    if raw is None or isinstance(raw, bool):
        return default, f"配置项 `{key}` 无效（当前值 {raw!r}），已回退默认值 {default}"
    try:
        if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
            return default, f"配置项 `{key}` 需为整数（当前值 {raw!r}），已回退默认值 {default}"
        val = int(raw)
    except (TypeError, ValueError):
        return default, f"配置项 `{key}` 无效（当前值 {raw!r}），已回退默认值 {default}"
    if val < min_val or val > max_val:
        return default, f"配置项 `{key}` 超出范围 [{min_val}, {max_val}]（当前值 {raw!r}），已回退默认值 {default}"
    return val, None


def load_config_with_warnings(root: str) -> Tuple[Dict[str, Any], List[str]]:
    cfg = dict(DEFAULT_CONFIG)
    warnings: List[str] = []
    cfg_path = os.path.join(root, "工具", "config.json")
    if os.path.isfile(cfg_path):
        try:
            raw_cfg = safe_read_regular_utf8(cfg_path)
            if raw_cfg.startswith("\ufeff"):
                raw_cfg = raw_cfg[1:]
            loaded = json.loads(raw_cfg)
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if not k.startswith("_"):
                        cfg[k] = v
            else:
                msg = f"配置文件顶层不是 JSON 对象（已回退默认配置）：`{cfg_path}`"
                warnings.append(msg)
                print(f"[common] ⚠️ {msg}", file=sys.stderr)
        except Exception as exc:
            msg = f"配置文件 JSON 解析失败（已回退默认配置）：`{cfg_path}` ({exc})"
            warnings.append(msg)
            print(f"[common] ⚠️ {msg}", file=sys.stderr)

    if "AI_OLLAMA_URL" in os.environ:
        cfg["ollama_url"] = os.environ["AI_OLLAMA_URL"].strip()
    if "AI_EMBED_MODEL" in os.environ and os.environ["AI_EMBED_MODEL"].strip():
        cfg["embed_model"] = os.environ["AI_EMBED_MODEL"].strip()
    if "AI_EMBED_DIM" in os.environ:
        raw_dim = os.environ["AI_EMBED_DIM"].strip().lower()
        if raw_dim == "auto":
            cfg["embed_dimensions"] = "auto"
        elif raw_dim in ("", "none", "null", "0", "native"):
            cfg["embed_dimensions"] = "native"
        else:
            try:
                cfg["embed_dimensions"] = int(raw_dim)
            except ValueError:
                pass
    return cfg, warnings


def load_config(root: str) -> Dict[str, Any]:
    cfg, _ = load_config_with_warnings(root)
    return cfg


def resolve_embed_dimensions(cfg: Dict[str, Any]) -> Optional[int]:
    model = str(cfg.get("embed_model") or "").strip().lower()
    raw = cfg.get("embed_dimensions", "auto")

    if isinstance(raw, str):
        s = raw.strip().lower()
        if s == "auto":
            if model.startswith(MRL_MODEL_PREFIXES):
                return 512
            return None
        if s in ("", "none", "null", "0", "native"):
            return None
        try:
            raw = int(s)
        except ValueError:
            return None

    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        if model.startswith(NON_MRL_MODEL_PREFIXES) and not cfg.get("force_embed_dimensions", False):
            return None
        return raw
    return None


def compute_base_model_signature(cfg: Dict[str, Any]) -> str:
    raw_url = str(cfg.get("ollama_url") or "").strip()
    norm = normalize_ollama_endpoint(raw_url) if raw_url else None
    ep_key = norm[0] if norm else (raw_url or "local")
    model_name = str(cfg.get("embed_model") or "qwen3-embedding:4b").strip()
    eff_dim = resolve_embed_dimensions(cfg)
    dim_key = str(eff_dim) if isinstance(eff_dim, int) and eff_dim > 0 else "native"
    return f"{ep_key}::{model_name}::{dim_key}"


def compute_model_signature(cfg: Dict[str, Any], verified_digest: Optional[str] = None) -> str:
    """将规范化算力机端点 + 模型名 + 已核验权重摘要 + 维度共同纳入缓存签名。"""
    base = compute_base_model_signature(cfg)
    digest = (verified_digest or str(cfg.get("embed_model_digest") or "")).strip()
    if not digest:
        return base
    ep_key, model_name, dim_key = base.split("::", 2)
    return f"{ep_key}::{model_name}@{digest}::{dim_key}"


def strip_digest_from_signature(sig: str) -> str:
    """从 `ep::model@digest::dim` 中提取 `ep::model::dim` 供基础兼容性预检。"""
    parts = sig.split("::")
    if len(parts) == 3 and "@" in parts[1]:
        return f"{parts[0]}::{parts[1].split('@', 1)[0]}::{parts[2]}"
    return sig


def format_query_for_embed(query: str, cfg: Dict[str, Any]) -> str:
    q = query.strip()
    if not q or cfg.get("use_query_instruct") is False:
        return q
    model = str(cfg.get("embed_model") or "").strip().lower()
    if model.startswith("qwen3-embedding"):
        return f"Instruct: Retrieve relevant personal context records and notes for the query\nQuery:{q}"
    return q


def atomic_write_text(path: str, content: str, mode: Optional[int] = None, respect_readonly: bool = False) -> None:
    if respect_readonly and os.path.lexists(path) and not os.path.islink(path):
        try:
            cur_mode = stat.S_IMODE(os.lstat(path).st_mode)
            if (cur_mode & 0o222) == 0:
                raise PermissionError(f"只读保护：拒绝覆写只读归档文件 `{path}`（mode={oct(cur_mode)}）")
        except PermissionError:
            raise
        except OSError:
            pass
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        elif os.path.exists(path):
            try:
                st_mode = os.stat(path).st_mode & 0o777
                os.chmod(tmp_path, st_mode)
            except OSError:
                pass
        if os.name == "nt" and not respect_readonly and os.path.lexists(path) and not os.path.islink(path):
            try:
                os.chmod(path, 0o666)
            except OSError:
                pass
        os.replace(tmp_path, path)
        try:
            pfd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(pfd)
            finally:
                os.close(pfd)
        except OSError:
            pass
    finally:
        safe_unlink(tmp_path)


def atomic_create_unique_text_in_verified_dir(
    root: str,
    subdir_name: str,
    base_name: str,
    ext: str,
    content: str,
    mode: Optional[int] = None,
) -> str:
    """通过 O_NOFOLLOW 打开已校验的库内目录 fd，在其内原子排他创建 0600 私有文件，杜绝软链写到库外与 TOCTOU。"""
    abs_root = os.path.realpath(root)
    directory = os.path.join(root, subdir_name)

    if os.path.islink(directory):
        raise OSError(f"安全告警：`{subdir_name}/` 为软链接，拒绝向库外写入私密便签")
    if not os.path.lexists(directory):
        os.mkdir(directory, 0o700)

    if os.name == "nt":
        if not os.path.isdir(directory):
            raise OSError(f"`{subdir_name}` 不是有效目录")
        if os.path.realpath(directory).lower() != os.path.join(abs_root, subdir_name).lower():
            raise OSError(f"安全告警：`{subdir_name}/` 实际路径位于库外，拒绝写入")
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        for idx in range(0, 10000):
            suffix = "" if idx == 0 else f"-{idx:02d}"
            cand_path = os.path.join(directory, f"{base_name}{suffix}{ext}")
            try:
                cfd = os.open(cand_path, open_flags, 0o600)
            except FileExistsError:
                continue
            try:
                with os.fdopen(cfd, "wb") as fh:
                    cfd = -1
                    fh.write(content.encode("utf-8"))
                    fh.flush()
                    os.fsync(fh.fileno())
                if mode is not None:
                    try:
                        os.chmod(cand_path, mode)
                    except OSError:
                        pass
                return cand_path
            finally:
                if cfd >= 0:
                    try:
                        os.close(cfd)
                    except OSError:
                        pass
        raise RuntimeError(f"无法为 {base_name}{ext} 分配唯一文件名")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(directory, dir_flags)
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"`{subdir_name}` 不是有效目录")
        if os.path.realpath(directory) != os.path.join(abs_root, subdir_name):
            raise OSError(f"安全告警：`{subdir_name}/` 实际路径位于库外，拒绝写入")

        tmp_name = f".tmp_note_{os.getpid()}_{time.time_ns()}"
        tmp_fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(tmp_fd, "wb") as fh:
                tmp_fd = -1
                fh.write(content.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            if mode is not None:
                os.chmod(os.path.join(directory, tmp_name), mode)

            for idx in range(0, 10000):
                suffix = "" if idx == 0 else f"-{idx:02d}"
                cand_name = f"{base_name}{suffix}{ext}"
                try:
                    os.link(tmp_name, cand_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    try:
                        os.fsync(dir_fd)
                    except OSError:
                        pass
                    return os.path.join(directory, cand_name)
                except FileExistsError:
                    continue
            raise RuntimeError(f"无法为 {base_name}{ext} 分配唯一文件名")
        finally:
            if tmp_fd >= 0:
                try:
                    os.close(tmp_fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
    finally:
        os.close(dir_fd)


_SNAP_GEN_RE = re.compile(r"^gen_\d+_\d+$")


def atomic_symlink_replace(target: str, link_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(link_path))
    os.makedirs(parent, exist_ok=True)
    tmp_link = os.path.join(parent, f".tmp_sym_{os.getpid()}_{time.time_ns()}")
    try:
        safe_unlink(tmp_link)
        os.symlink(target, tmp_link)
        os.replace(tmp_link, link_path)
    finally:
        safe_unlink(tmp_link)


def resolve_active_snapshot_dir(root: str) -> Tuple[str, bool]:
    """跨平台定位现行快照目录：优先 `_snapshots/current` 软链（macOS/Linux），无软链权限时回退 `_snapshots/.current` 指针文件（Windows）。"""
    snaps_root = os.path.join(root, "_snapshots")
    cur_link = os.path.join(snaps_root, "current")
    if os.path.isdir(cur_link):
        real_snap = os.path.realpath(cur_link)
        if os.path.isdir(real_snap):
            return real_snap, True
    ptr_file = os.path.join(snaps_root, ".current")
    if os.path.isfile(ptr_file) and not os.path.islink(ptr_file):
        try:
            gen_name = safe_read_regular_utf8(ptr_file).strip()
            if _SNAP_GEN_RE.match(gen_name):
                cand = os.path.join(snaps_root, gen_name)
                if os.path.isdir(cand) and not os.path.islink(cand):
                    return os.path.realpath(cand), True
        except OSError:
            pass
    return root, False


def publish_snapshot_pointers(
    root: str,
    snaps_root: str,
    gen_name: str,
    vec_ready_in_snap: bool,
) -> bool:
    """发布现行快照指针：始终更新 `_snapshots/.current`；POSIX 走软链原子切换，Windows 无软链权限时平滑降级为指针文件。"""
    atomic_write_text(os.path.join(snaps_root, ".current"), gen_name + "\n")
    force_no_sym = os.environ.get("AI_FORCE_NO_SYMLINK", "").strip().lower() in ("1", "true", "yes")
    if not force_no_sym:
        try:
            atomic_symlink_replace(gen_name, os.path.join(snaps_root, "current"))
            atomic_symlink_replace("_snapshots/current/_fts.db", os.path.join(root, "_fts.db"))
            atomic_symlink_replace("_snapshots/current/_index.jsonl", os.path.join(root, "_index.jsonl"))
            if vec_ready_in_snap:
                atomic_symlink_replace("_snapshots/current/_vec.db", os.path.join(root, "_vec.db"))
            return True
        except (OSError, NotImplementedError):
            # Windows 普通账户未开开发者模式时 os.symlink 会报 WinError 1314，回退到指针文件模式
            pass
    # 无软链降级：把 _index.jsonl 同步一份到根目录方便直接查看，search/build 均通过 _snapshots/.current 读同代快照
    snap_jsonl = os.path.join(snaps_root, gen_name, "_index.jsonl")
    if os.path.isfile(snap_jsonl):
        try:
            atomic_write_text(os.path.join(root, "_index.jsonl"), safe_read_regular_utf8(snap_jsonl))
        except OSError:
            pass
    return False


def logical_date_str(now: Optional[dt.datetime] = None, cut_hour: int = 5) -> str:
    now = now or dt.datetime.now()
    shifted = now - dt.timedelta(hours=cut_hour)
    return shifted.strftime("%Y-%m-%d")


def _strip_yaml_inline_comment(value: str, preserve_Mid_hashtag: bool = False) -> str:
    """剥离引号外合法的 YAML 行尾注释；仅在标量起始位置开启引号，保留普通标量中的英文撇号（如 O'Reilly.md）。
    当 preserve_Mid_hashtag=True（如自由文本 title）时，保留无引号的 `#标签`（紧跟非空白字符），仅剥离 ` # 注释` 或行末 ` #`。
    """
    quote_char: Optional[str] = None
    in_bracket = 0
    at_scalar_start = True
    n = len(value)
    for idx, ch in enumerate(value):
        if quote_char:
            if ch == quote_char:
                quote_char = None
        else:
            if ch in (" ", "\t"):
                continue
            if ch == "[":
                in_bracket += 1
                at_scalar_start = True
                continue
            if ch == "]":
                in_bracket = max(0, in_bracket - 1)
                at_scalar_start = False
                continue
            if in_bracket and ch in (",", "，", "、"):
                at_scalar_start = True
                continue
            if at_scalar_start and ch in ('"', "'"):
                quote_char = ch
                at_scalar_start = False
                continue
            if ch == "#" and (idx == 0 or value[idx - 1] in (" ", "\t")):
                if preserve_Mid_hashtag and idx > 0 and (idx + 1 < n and value[idx + 1] not in (" ", "\t", "#")):
                    at_scalar_start = False
                    continue
                return value[:idx].rstrip()
            at_scalar_start = False
    return value.strip()


def _unquote(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        inner = val[1:-1]
        if val[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return val


def _split_inline_yaml_list(inner: str) -> List[str]:
    """解析行内列表：仅在标量起始位置识别引号，完整保留普通路径/文件名内部的英文撇号（如 `记录/O'Reilly.md`）。"""
    items: List[str] = []
    buf: List[str] = []
    quote_char: Optional[str] = None
    at_start = True

    for ch in inner:
        if quote_char:
            if ch == quote_char:
                quote_char = None
            else:
                buf.append(ch)
        else:
            if at_start and ch in (" ", "\t"):
                continue
            if at_start and ch in ('"', "'"):
                quote_char = ch
                at_start = False
            elif ch in (",", "，", "、"):
                token = "".join(buf).strip()
                if token:
                    items.append(token)
                buf = []
                at_start = True
            else:
                buf.append(ch)
                at_start = False

    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def parse_markdown_doc(raw_text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.startswith("---\n") and text != "---":
        return None, text
    end = text.find("\n---\n", 4)
    if end == -1:
        if text.endswith("\n---"):
            end = len(text) - 4
            body = ""
        else:
            return None, text
    else:
        body = text[end + 5:]

    fm_lines = text[4:end].split("\n")
    data: Dict[str, Any] = {}
    current_list_key: Optional[str] = None
    block_scalar_key: Optional[str] = None
    block_scalar_fold: bool = False
    block_scalar_lines: List[str] = []
    block_scalar_indent: Optional[int] = None

    def _flush_block_scalar() -> None:
        nonlocal block_scalar_key, block_scalar_lines, block_scalar_indent
        if block_scalar_key is not None:
            joiner = " " if block_scalar_fold else "\n"
            data[block_scalar_key] = joiner.join(block_scalar_lines).strip()
            block_scalar_key = None
            block_scalar_lines = []
            block_scalar_indent = None

    for line in fm_lines:
        if block_scalar_key is not None:
            raw_indent = len(line) - len(line.lstrip(" "))
            if not line.strip():
                block_scalar_lines.append("")
                continue
            if raw_indent > 0 and (block_scalar_indent is None or raw_indent >= block_scalar_indent):
                if block_scalar_indent is None:
                    block_scalar_indent = raw_indent
                block_scalar_lines.append(line[block_scalar_indent:])
                continue
            _flush_block_scalar()

        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_list_key and (stripped.startswith("- ") or stripped == "-"):
            raw_item = _strip_yaml_inline_comment(stripped[1:].strip())
            item_val = _unquote(raw_item)
            if not isinstance(data.get(current_list_key), list):
                data[current_list_key] = []
            if item_val:
                data[current_list_key].append(item_val)
            continue

        current_list_key = None
        if ":" not in line:
            continue
        key, _, raw_val_part = line.partition(":")
        key = key.strip()
        keep_hashtag = key in ("title", "description", "summary")
        value = _strip_yaml_inline_comment(raw_val_part.strip(), preserve_Mid_hashtag=keep_hashtag)

        if value in ("|", "|-", "|+", ">", ">-", ">+"):
            block_scalar_key = key
            block_scalar_fold = value.startswith(">")
            block_scalar_lines = []
            block_scalar_indent = None
            data[key] = ""
            continue

        if key in LIST_KEYS:
            if not value:
                data[key] = []
                current_list_key = key
            elif value.startswith("[") and value.endswith("]"):
                data[key] = _split_inline_yaml_list(value[1:-1])
            else:
                single = _unquote(value)
                data[key] = [single] if single else []
        else:
            if not value:
                data[key] = ""
                current_list_key = key
            elif value.startswith("[") and value.endswith("]"):
                data[key] = _split_inline_yaml_list(value[1:-1])
            elif not value.startswith("{"):
                sv = _unquote(value)
                if sv.lower() == "true":
                    data[key] = True
                elif sv.lower() == "false":
                    data[key] = False
                else:
                    data[key] = sv

    _flush_block_scalar()

    for lk in LIST_KEYS:
        if lk in data and not isinstance(data[lk], list):
            data[lk] = [str(data[lk])] if data[lk] else []

    return data, body


_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_MD_LINK_RE = re.compile(
    r"!?\[([^\]]*)\]\((?:<([^>\n]+)>|((?:[^()\s]+|\([^()]*\))+))(?:\s+[\"'][^\"']*[\"'])?\)"
)
_REF_DEF_RE = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*(?:<([^>\n]+)>|(\S+))(?:\s+[\"'(].*[\D\"')])?\s*$")
_REF_LINK_RE = re.compile(r"!?\[([^\]]+)\]\[([^\]]*)\]")
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]")


def _strip_comments_on_line(line: str, in_comment: bool) -> Tuple[str, bool]:
    """在代码块之外剥离 HTML 注释片段，并准确跨行传递 `in_comment` 状态。"""
    out: List[str] = []
    pos = 0
    n = len(line)
    while pos < n:
        if in_comment:
            end_idx = line.find("-->", pos)
            if end_idx == -1:
                return "".join(out), True
            pos = end_idx + 3
            in_comment = False
        else:
            start_idx = line.find("<!--", pos)
            if start_idx == -1:
                out.append(line[pos:])
                return "".join(out), False
            out.append(line[pos:start_idx])
            pos = start_idx + 4
            in_comment = True
    return "".join(out), in_comment


def _step_fence_or_comment(
    line: str,
    fence_char: Optional[str],
    fence_len: int,
    in_comment: bool,
    strip_comments: bool = True,
) -> Tuple[str, bool, Optional[str], int, bool, bool]:
    """推进单行代码围栏与 HTML 注释状态：(visible, was_in_fence, fence_char, fence_len, in_comment, opened_fence)。"""
    if fence_char is not None:
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if marker[0] == fence_char and len(marker) >= fence_len and not line.strip()[len(marker):].strip():
                return line, True, None, 0, in_comment, False
        return line, True, fence_char, fence_len, in_comment, False

    visible, new_in_comment = _strip_comments_on_line(line, in_comment) if strip_comments else (line, in_comment)
    fm = _FENCE_RE.match(visible)
    if fm and not new_in_comment:
        marker = fm.group(1)
        return visible, False, marker[0], len(marker), new_in_comment, True
    return visible, False, None, 0, new_in_comment, False


def strip_html_comments_preserving_code(text: str) -> str:
    """移除非代码块内的全部 HTML 注释，用于判断正文或适用边界是否仅有占位注释。"""
    if not text:
        return ""
    fence_char: Optional[str] = None
    fence_len = 0
    in_comment = False
    out_lines: List[str] = []

    for line in text.split("\n"):
        visible, _, fence_char, fence_len, in_comment, _ = _step_fence_or_comment(
            line, fence_char, fence_len, in_comment
        )
        out_lines.append(visible)

    return "\n".join(out_lines).strip()


def strip_links_keep_anchor(text: str) -> str:
    def _md_sub(m: re.Match) -> str:
        anc = m.group(1).strip()
        tgt = (m.group(2) or m.group(3) or "").strip()
        return anc or os.path.basename(tgt)

    out_lines = [ln for ln in text.split("\n") if not _REF_DEF_RE.match(ln)]
    text = "\n".join(out_lines)
    text = _MD_LINK_RE.sub(_md_sub, text)
    text = _REF_LINK_RE.sub(lambda m: m.group(1).strip(), text)
    text = _WIKILINK_RE.sub(lambda m: (m.group(2) or m.group(1)).strip(), text)
    return text


def extract_raw_links(body: str, extra_ref_defs: Optional[Dict[str, str]] = None) -> Tuple[List[str], List[str]]:
    """提取正文链接，严格跳过代码块、HTML 注释以及行内代码 `` `[[...]]` ``，同时支持参考式链接 `[x][id]`。"""
    targets: List[str] = []
    anchors: List[str] = []
    ref_defs: Dict[str, str] = dict(extra_ref_defs or {})
    visible_scan_lines: List[str] = []

    fence_char: Optional[str] = None
    fence_len = 0
    in_comment = False

    for line in body.split("\n"):
        visible, in_fence, fence_char, fence_len, in_comment, opened_fence = _step_fence_or_comment(
            line, fence_char, fence_len, in_comment
        )
        if in_fence or opened_fence:
            continue

        scan_line = _INLINE_CODE_RE.sub("", visible)
        dm = _REF_DEF_RE.match(scan_line)
        if dm:
            rkey = dm.group(1).strip().lower()
            rtgt = (dm.group(2) or dm.group(3) or "").strip()
            if rkey and rtgt:
                ref_defs[rkey] = rtgt
            continue
        visible_scan_lines.append(scan_line)

    for scan_line in visible_scan_lines:
        for m in _MD_LINK_RE.finditer(scan_line):
            anc = m.group(1).strip()
            raw_target = (m.group(2) or m.group(3) or "").strip()
            if anc:
                anchors.append(anc)
            if raw_target and not raw_target.startswith(("http://", "https://", "mailto:", "obsidian://", "#")):
                targets.append(raw_target)
        for rm in _REF_LINK_RE.finditer(scan_line):
            anc = rm.group(1).strip()
            rkey = (rm.group(2) or rm.group(1)).strip().lower()
            raw_target = ref_defs.get(rkey, "")
            if anc and raw_target:
                anchors.append(anc)
            if raw_target and not raw_target.startswith(("http://", "https://", "mailto:", "obsidian://", "#")):
                targets.append(raw_target)
        for wm in _WIKILINK_RE.finditer(scan_line):
            raw_target = wm.group(1).strip()
            anc = (wm.group(2) or wm.group(1)).strip()
            if anc:
                anchors.append(anc)
            if raw_target:
                targets.append(f"[[{raw_target}]]")

    return targets, anchors


def _is_ai_draft_heading(norm: str, in_revision_compare: bool = False) -> bool:
    if any(k in norm for k in ("ai初稿", "bot初稿", "原初稿", "反面初稿")) or norm == "初稿":
        return True
    if in_revision_compare and (norm in ("修改前", "原稿") or norm.startswith(("修改前（", "修改前("))):
        return True
    return False


def _is_my_final_heading(norm: str) -> bool:
    return any(k in norm for k in ("我的定稿", "修改后", "我改")) or norm in ("定稿", "最终版")


_EVIDENCE_HEADING_BASES: Set[str] = {
    "证据链",
    "证据",
    "依据",
    "来源",
    "证据来源",
    "引用来源",
    "出处",
    "原始出处",
    "参考来源",
    "事实依据",
}


def _is_evidence_heading(norm: str) -> bool:
    base = norm.rstrip("：:。.,，、")
    base = re.sub(r"[（(][^）)]*[）)]$", "", base).rstrip("：:。.,，、")
    return base in _EVIDENCE_HEADING_BASES or "证据链" in base


_KX_MARKER_STRIP_RE = re.compile(r"^(?:\s*(?:[-*+]|\d+[.)、]|>)\s*)+")
_KX_NEW_ITEM_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|\d+、\s*|>\s*)")


def parse_structured_sections(doc_type: str, body: str) -> Dict[str, Any]:
    """感知代码块、HTML 多行注释与标题层级的逐行解析器：
    - 严防 HTML 注释里的 ```` ```md ```` 骗开代码围栏导致后续 `## 靶子` / `### AI 初稿` 逃逸进正向向量！
    - 保留代码块内的字面文本语义，绝不误将代码里的 `<!--` 认作注释。
    - 仅当 `doc_type == "Interpretation"` 时将证据族标题划入 `evidence_sec`，避免误吞 Record/Guide/Context 正文。
    - `## 关键交流`（第 6 条）：以 🗣 开头的行（及其续行）归 `exchange_user`（他的话，进正向）；以 🤖 开头的行（及其续行）
      与未标说话人的行一律归 `exchange_ai`，与「靶子 / AI 初稿」同样隔离在正向语义与偏好判断之外。
    """
    buckets: Dict[str, List[str]] = {
        "context": [],
        "verbatim": [],
        "my_final": [],
        "ai_draft": [],
        "target_foil": [],
        "legacy_obs": [],
        "links_sec": [],
        "evidence_sec": [],
        "falsifiable": [],
        "main_body": [],
        "exchange_user": [],
        "exchange_ai": [],
    }
    has_falsifiable_heading = False
    last_top_bucket: Optional[str] = None
    doc_ref_defs: Dict[str, str] = {}

    fence_char: Optional[str] = None
    fence_len = 0
    in_comment = False
    current_bucket = "main_body"
    in_revision_compare = False
    revision_level: Optional[int] = None
    locked_foil_level: Optional[int] = None
    kx_level: Optional[int] = None  # 处于 `## 关键交流` 节时为其标题层级

    for line in body.split("\n"):
        was_in_comment = in_comment
        visible, in_fence, fence_char, fence_len, in_comment, opened_fence = _step_fence_or_comment(
            line, fence_char, fence_len, in_comment
        )
        if in_fence:
            buckets[current_bucket].append(line)
            continue

        # HTML 注释内部行绝不触发代码围栏或标题切换
        if was_in_comment and not visible.strip():
            continue

        if opened_fence:
            buckets[current_bucket].append(visible)
            continue

        hm = _HEADING_RE.match(visible)
        if hm:
            level = len(hm.group(1))
            title = hm.group(2).strip()
            norm = re.sub(r"\s+", "", title).lower()

            if kx_level is not None:
                if level > kx_level:
                    current_bucket = "exchange_ai"
                    buckets[current_bucket].append(visible)
                    continue
                kx_level = None

            if locked_foil_level is not None:
                if level > locked_foil_level:
                    buckets[current_bucket].append(visible)
                    continue
                locked_foil_level = None

            if in_revision_compare and revision_level is not None and level <= revision_level:
                in_revision_compare = False
                revision_level = None

            if level <= 4 and _is_ai_draft_heading(norm, in_revision_compare=in_revision_compare):
                current_bucket = "ai_draft"
                locked_foil_level = level
                if level <= 2:
                    last_top_bucket = current_bucket
                continue

            if in_revision_compare and level > (revision_level or 2):
                if _is_my_final_heading(norm):
                    current_bucket = "my_final"
                    continue
                buckets[current_bucket].append(visible)
                continue

            if doc_type == "Interpretation" and level <= 4 and _is_evidence_heading(norm):
                in_revision_compare = False
                revision_level = None
                current_bucket = "evidence_sec"
                if level <= 2:
                    last_top_bucket = current_bucket
                continue

            if level <= 3:
                if "关键交流" in norm:
                    in_revision_compare = False
                    revision_level = None
                    kx_level = level
                    current_bucket = "exchange_ai"
                    if level <= 2:
                        last_top_bucket = current_bucket
                    continue
                if "当时在做什么" in norm or norm in ("场景", "背景"):
                    in_revision_compare = False
                    revision_level = None
                    current_bucket = "context"
                    if level <= 2:
                        last_top_bucket = current_bucket
                    continue
                if (
                    norm in ("原话", "原话与说明", "他的原话", "我的原话")
                    or norm.startswith(("原话", "他的原话", "我的原话"))
                    or (level <= 2 and "原话" in norm)
                ):
                    in_revision_compare = False
                    revision_level = None
                    current_bucket = "verbatim"
                    if level <= 2:
                        last_top_bucket = current_bucket
                    continue
                if "改稿对比" in norm or "前后对比" in norm:
                    in_revision_compare = True
                    revision_level = level
                    current_bucket = "context"
                    if level <= 2:
                        last_top_bucket = current_bucket
                    continue
                if norm == "靶子" or "反面靶子" in norm:
                    in_revision_compare = False
                    revision_level = None
                    current_bucket = "target_foil"
                    locked_foil_level = level
                    if level <= 2:
                        last_top_bucket = current_bucket
                    continue
                if norm == "观察":
                    in_revision_compare = False
                    revision_level = None
                    current_bucket = "legacy_obs"
                    locked_foil_level = level
                    if level <= 2:
                        last_top_bucket = current_bucket
                    continue
                if norm in ("关联", "相关记录"):
                    in_revision_compare = False
                    revision_level = None
                    current_bucket = "links_sec"
                    if level <= 2:
                        last_top_bucket = current_bucket
                    continue
                if "可能被推翻" in norm or "可推翻" in norm or "适用边界" in norm:
                    in_revision_compare = False
                    revision_level = None
                    has_falsifiable_heading = True
                    current_bucket = "falsifiable"
                    last_top_bucket = "falsifiable"
                    continue

            if level <= 2:
                in_revision_compare = False
                revision_level = None
                current_bucket = "main_body"
                last_top_bucket = current_bucket
                continue
        else:
            dm = _REF_DEF_RE.match(_INLINE_CODE_RE.sub("", visible))
            if dm:
                rk = dm.group(1).strip().lower()
                rt = (dm.group(2) or dm.group(3) or "").strip()
                if rk and rt:
                    doc_ref_defs[rk] = rt

        if kx_level is not None and not hm:
            marker_probe = _KX_MARKER_STRIP_RE.sub("", visible).lstrip()
            if marker_probe.startswith("🗣"):
                current_bucket = "exchange_user"
            elif marker_probe.startswith("🤖") or _KX_NEW_ITEM_RE.match(visible):
                current_bucket = "exchange_ai"

        if visible or not (was_in_comment or in_comment):
            buckets[current_bucket].append(visible)

    result: Dict[str, Any] = {k: "\n".join(v).strip() for k, v in buckets.items()}
    result["has_falsifiable_heading"] = has_falsifiable_heading
    result["falsifiable_at_end"] = has_falsifiable_heading and (last_top_bucket == "falsifiable")
    result["falsifiable_visible"] = strip_html_comments_preserving_code(result["falsifiable"])

    pos_text = "\n".join(
        filter(
            None,
            [
                result["context"],
                result["verbatim"],
                result["exchange_user"],
                result["my_final"],
                result["links_sec"],
                result["evidence_sec"],
                result["falsifiable"],
                result["main_body"],
            ],
        )
    )
    foil_text = "\n".join(
        filter(None, [result["target_foil"], result["ai_draft"], result["legacy_obs"], result["exchange_ai"]])
    )

    pos_links, pos_anchors = extract_raw_links(pos_text, extra_ref_defs=doc_ref_defs)
    ev_links, _ = extract_raw_links(result["evidence_sec"], extra_ref_defs=doc_ref_defs)
    foil_links, foil_anchors = extract_raw_links(foil_text, extra_ref_defs=doc_ref_defs)

    result["positive_links"] = pos_links
    result["positive_anchors"] = pos_anchors
    result["evidence_links"] = ev_links
    result["foil_links"] = foil_links
    result["foil_anchors"] = foil_anchors
    return result


_SPEAKER_PREFIX_RE = re.compile(r"^(?:>\s*)*(?:我\s*[：:]\s*)")


def clean_speaker_line(line: str) -> str:
    s = line.strip()
    s = _SPEAKER_PREFIX_RE.sub("", s)
    return s.strip()


def _clean_lines_for_preview(block: str, skip_blockquote_guide: bool = False) -> List[str]:
    if not block:
        return []
    out: List[str] = []
    in_fence = False
    in_comment = False
    for raw_line in block.split("\n"):
        if in_fence:
            if _FENCE_RE.match(raw_line):
                in_fence = False
            continue
        vis, in_comment = _strip_comments_on_line(raw_line, in_comment)
        if _FENCE_RE.match(vis) and not in_comment:
            in_fence = True
            continue
        s = sanitize_single_line(vis)
        if not s or s.startswith("#"):
            continue
        if skip_blockquote_guide and s.startswith(">"):
            continue
        s = re.sub(r"^(?:[-*+]\s+|\d+\.\s+|>\s*)+", "", s).strip()
        s = clean_speaker_line(s)
        s = strip_links_keep_anchor(s)
        s = sanitize_single_line(s)
        if s:
            out.append(s)
    return out


def extract_excerpt(doc_type: str, sections: Dict[str, Any], max_len: int = 110) -> str:
    if doc_type == "Record":
        candidates = [sections["verbatim"], sections.get("exchange_user", ""), sections["my_final"], sections["context"], sections["main_body"]]
    elif doc_type == "Interpretation":
        candidates = [sections["main_body"], sections["falsifiable"]]
    else:
        candidates = [sections["main_body"], sections["context"]]

    skip_quote = doc_type in ("Context", "Guide")
    for block in candidates:
        cleaned = _clean_lines_for_preview(block, skip_blockquote_guide=skip_quote)
        if cleaned:
            return sanitize_single_line(cleaned[0])[:max_len]
    return ""


def build_positive_embed_text(
    doc_type: str,
    title: str,
    tags: List[str],
    scope: List[str],
    bot: str,
    stance: str,
    sections: Dict[str, Any],
) -> str:
    tag_str = ", ".join(tags) if tags else "无"
    if doc_type == "Record":
        header_parts = ["类型: 记录", f"标题: {title}"]
        if bot:
            header_parts.append(f"场景Bot: {bot}")
        if stance:
            header_parts.append(f"语态: {stance}")
        header_parts.append(f"标签: {tag_str}")
        parts = ["[" + " | ".join(header_parts) + "]"]
        if sections["context"]:
            parts.append("当时在做什么：" + strip_links_keep_anchor(sections["context"]))
        if sections["verbatim"]:
            parts.append("原话：" + strip_links_keep_anchor(sections["verbatim"]))
        if sections.get("exchange_user"):
            parts.append("关键交流（他的话）：" + strip_links_keep_anchor(sections["exchange_user"]))
        if sections["my_final"]:
            parts.append("我的定稿：" + strip_links_keep_anchor(sections["my_final"]))
        if sections["main_body"]:
            parts.append(strip_links_keep_anchor(sections["main_body"]))
        return "\n".join(parts).strip()

    if doc_type == "Interpretation":
        if scope:
            header = f"[类型: 解读 | 适用范围: {', '.join(scope)} | 标签: {tag_str} | 标题: {title}]"
        else:
            header = f"[类型: 解读 | 标签: {tag_str} | 标题: {title}]"
        parts = [header]
        if sections["main_body"]:
            parts.append(strip_links_keep_anchor(sections["main_body"]))
        if sections["falsifiable"]:
            parts.append("可能被推翻的边界：" + strip_links_keep_anchor(sections["falsifiable"]))
        return "\n".join(parts).strip()

    header = f"[类型: {doc_type} | 标签: {tag_str} | 标题: {title}]"
    body_txt = strip_links_keep_anchor(sections["main_body"] or sections["context"])
    return f"{header}\n{body_txt}".strip()


_JIEBA_UNSET = object()
_jieba_mod: Any = _JIEBA_UNSET
_jieba_registered_words: Set[str] = set()


def _is_jieba_disabled() -> bool:
    return os.environ.get("AI_DISABLE_JIEBA", "").strip().lower() in ("1", "true", "yes", "on")


def _get_jieba() -> Any:
    """Lazy-import locally installed jieba with banner/logging silenced; return None if absent or disabled."""
    global _jieba_mod
    if _is_jieba_disabled():
        return None
    if _jieba_mod is not _JIEBA_UNSET:
        return _jieba_mod
    try:
        import logging as _logging
        import jieba as _jb  # type: ignore[import-not-found]
        _jb.setLogLevel(_logging.ERROR)
        try:
            _jb.default_logger.setLevel(_logging.CRITICAL)
            _jb.default_logger.disabled = True
        except Exception:
            pass
        try:
            tdir = tempfile.gettempdir()
            if os.path.abspath(tdir) != "/tmp":
                _jb.dt.tmp_dir = tdir
        except Exception:
            pass
        _jieba_mod = _jb
    except Exception:
        _jieba_mod = None
    return _jieba_mod


def register_jieba_domain_words(words: Any) -> int:
    """Optionally inject short domain terms (tags/aliases) into jieba dict when jieba is active."""
    if not words or _is_jieba_disabled():
        return 0
    cand: List[str] = []
    for raw_w in words:
        w = normalize_text_for_search(str(raw_w or "")).strip()
        if (
            2 <= len(w) <= 6
            and _CJK_RUN_RE.fullmatch(w)
            and w not in _jieba_registered_words
            and w not in GENERIC_WEAK_TOKENS
            and not all(ch in CJK_STOP_UNIGRAMS for ch in w)
        ):
            cand.append(w)
    if not cand:
        return 0
    jb = _get_jieba()
    if jb is None:
        return 0
    added = 0
    for w in cand:
        if w in _jieba_registered_words:
            continue
        try:
            jb.add_word(w, freq=2000)
            _jieba_registered_words.add(w)
            added += 1
        except Exception:
            pass
    return added


def _is_protected_boundary_word(w: str) -> bool:
    if len(w) < 2:
        return True
    if w in GENERIC_WEAK_TOKENS or w in AUXILIARY_CONTEXT_TOKENS or w in _LEXICAL_PARTICLE_END_NOUNS:
        return True
    if w[0] == w[1]:
        return True
    if w[0] in CJK_STOP_UNIGRAMS or w[-1] in CJK_STOP_UNIGRAMS:
        return True
    if w[0] in ("一", "先", "这", "那") or w[-1] in ("一", "先", "这", "那", "下", "过", "到", "着", "了"):
        return True
    if w[0] in _GENERIC_FILLER_PARTICLE_HEADS or w[1] in _TRAILING_SENTENCE_PARTICLES:
        return True
    if any(ch in CJK_STOP_UNIGRAMS for ch in w):
        return True
    return False


def _jieba_cross_word_boundaries(text_piece: str) -> Set[int]:
    """Return split indices between adjacent >=2-char known substantive words (keeping 1-char/negation 2-grams intact)."""
    if len(text_piece) < 4:
        return set()
    jb = _get_jieba()
    if jb is None:
        return set()
    try:
        words = jb.lcut(text_piece, HMM=True)
        freq_map = getattr(getattr(jb, "dt", None), "FREQ", None) or {}
    except Exception:
        return set()
    pos = 0
    spans = []
    for w in words:
        wlen = len(w)
        spans.append((pos, pos + wlen, w, wlen >= 2 and freq_map.get(w, 0) > 0))
        pos += wlen
    bounds: Set[int] = set()
    for idx in range(len(spans) - 1):
        _, e1, w1, ok1 = spans[idx]
        s2, _, w2, ok2 = spans[idx + 1]
        if ok1 and ok2 and e1 == s2 and (not _is_protected_boundary_word(w1)) and (not _is_protected_boundary_word(w2)):
            bounds.add(e1)
    return bounds


def normalize_text_for_search(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def tokenize_for_index(text: str) -> str:
    if not text:
        return ""
    lowered = normalize_text_for_search(strip_links_keep_anchor(text))
    tokens: List[str] = []

    for m in _CJK_ASCII_RE.finditer(lowered):
        tokens.append(m.group(0))
    for m in _ASCII_CJK_RE.finditer(lowered):
        tokens.append(m.group(0))
    for m in _SPACED_NUM_UNIT_RE.finditer(lowered):
        tokens.append(m.group(1) + m.group(2))

    for m in _ASCII_RUN_RE.finditer(lowered):
        word = m.group(0).strip("._-")
        if not word:
            continue
        tokens.append(word)
        if any(sep in word for sep in ("-", "_", ".")):
            for sub in re.split(r"[-_.]+", word):
                if sub and sub != word:
                    tokens.append(sub)

    jb = _get_jieba() if any(len(m.group(0)) >= 4 for m in _CJK_RUN_RE.finditer(lowered)) else None
    for m in _CJK_RUN_RE.finditer(lowered):
        chunk = m.group(0)
        n = len(chunk)
        chunk_seen: Set[str] = set()
        for i in range(n - 2):
            tok = chunk[i : i + 3]
            tokens.append(tok)
            chunk_seen.add(tok)
        for i in range(n - 1):
            tok = chunk[i : i + 2]
            tokens.append(tok)
            chunk_seen.add(tok)
        for ch in chunk:
            if ch not in CJK_STOP_UNIGRAMS:
                tokens.append(ch)
                chunk_seen.add(ch)
        if jb is not None and n >= 4:
            try:
                for w in jb.cut_for_search(chunk):
                    if len(w) >= 2 and w not in chunk_seen:
                        tokens.append(w)
                        chunk_seen.add(w)
                    elif len(w) == 1 and w not in CJK_STOP_UNIGRAMS and w not in chunk_seen:
                        tokens.append(w)
                        chunk_seen.add(w)
            except Exception:
                pass

    return " ".join(tokens)


def _extract_query_groups_with_meta(q: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """精准查询概念切分（附带 jieba 跨词界被剔除的二元组元数据列表，用于模式 A/B 门禁与候选计分对齐）：
    - 优先保留完整人物代号（如 `老K说` -> `老k` + `说`，绝不拼成 `k说` 误中 `小K说不行`）；
    - 只将明确的单位/量词/后缀（`_RIGHT_UNIT_CHARS`）向右绑定（`10档`/`3档`/`B站`），动词不粘连；
    - 重复概念在 `tokenize_for_query` 统一去重，防 `Orca Orca Phoenix` 仅靠重复刷高命中比例。
    """
    lowered = normalize_text_for_search(q)
    groups: List[Dict[str, Any]] = []
    dropped_cross_bgs: List[Dict[str, Any]] = []
    seg_seq = 0

    segments = [s for s in re.split(r"[\s,，。！？!?、；;：:（）()\[\]【】「」『』\"'“”‘’/\\|]+", lowered) if s]
    for seg in segments:
        pieces = _PIECES_RE.findall(seg)
        consumed_single_cjk: Set[int] = set()

        for idx, piece in enumerate(pieces):
            if not piece[0].isascii():
                continue
            clean_w = piece.strip("._-")
            if not clean_w:
                continue

            has_right_cjk = idx + 1 < len(pieces) and not pieces[idx + 1][0].isascii()
            has_left_cjk = idx > 0 and not pieces[idx - 1][0].isascii()
            right_first = pieces[idx + 1][0] if has_right_cjk else ""
            left_last = pieces[idx - 1][-1] if has_left_cjk else ""
            right_is_unit = has_right_cjk and (right_first in _RIGHT_UNIT_CHARS)
            right_single_unit = right_is_unit and len(pieces[idx + 1]) == 1
            left_single = has_left_cjk and len(pieces[idx - 1]) == 1 and left_last not in CJK_STOP_UNIGRAMS
            left_char_ok = has_left_cjk and left_last not in CJK_STOP_UNIGRAMS

            if len(clean_w) <= 3 and clean_w.isalnum() and (has_left_cjk or has_right_cjk):
                # 1. 数字 + 右侧单字/单位（10档 / 3档 / 上3档 / 3档查库）-> 右绑
                if clean_w.isdigit() and has_right_cjk and right_first not in CJK_STOP_UNIGRAMS and (
                    len(pieces[idx + 1]) == 1 or right_is_unit
                ):
                    groups.append({"tokens": [clean_w + right_first], "require_all": True, "is_code": True})
                    if len(pieces[idx + 1]) == 1:
                        consumed_single_cjk.add(idx + 1)
                    continue
                # 2. 字母 + 明确右侧单位/平台后缀（B站 / A版 / V2版 / 上B站）-> 右绑
                if right_single_unit:
                    groups.append({"tokens": [clean_w + right_first], "require_all": True, "is_code": True})
                    consumed_single_cjk.add(idx + 1)
                    continue
                # 3. 人物代号/称呼前缀（老K / 老K说 / 老KK / 给老K发邮件）-> 优先左绑，绝不被右侧动词「说」带偏！
                if left_single or (len(clean_w) <= 2 and clean_w.isalpha() and left_char_ok):
                    groups.append({"tokens": [left_last + clean_w], "require_all": True, "is_code": True})
                    if left_single:
                        consumed_single_cjk.add(idx - 1)
                    continue
                # 4. 其余左侧无绑定但右侧是单字实词（如独立 X型 / K线）
                if len(clean_w) == 1 and has_right_cjk and right_first not in CJK_STOP_UNIGRAMS:
                    groups.append({"tokens": [clean_w + right_first], "require_all": True, "is_code": True})
                    if len(pieces[idx + 1]) == 1:
                        consumed_single_cjk.add(idx + 1)
                    continue

            groups.append({"tokens": [clean_w], "require_all": True, "is_code": True})

        for idx, piece in enumerate(pieces):
            if piece[0].isascii() or idx in consumed_single_cjk:
                continue

            text_piece = piece
            if (
                idx > 0
                and pieces[idx - 1][0].isascii()
                and len(pieces[idx - 1].strip("._-")) <= 2
                and len(text_piece) > 2
                and text_piece[0] in CJK_STOP_UNIGRAMS
            ):
                text_piece = text_piece[1:]
            if (
                idx + 1 < len(pieces)
                and pieces[idx + 1][0].isascii()
                and len(pieces[idx + 1].strip("._-")) <= 2
                and len(text_piece) > 2
                and text_piece[-1] in CJK_STOP_UNIGRAMS
            ):
                text_piece = text_piece[:-1]
            if not text_piece:
                continue

            n = len(text_piece)
            if n == 1:
                if text_piece not in CJK_STOP_UNIGRAMS:
                    groups.append({"tokens": [text_piece], "require_all": True, "is_code": False})
            elif n <= 3:
                trimmed = text_piece
                if len(trimmed) == 3:
                    if trimmed[0] in _LEFT_MODIFIER_PREFIXES and trimmed[1:] in _LEXICAL_PARTICLE_END_NOUNS:
                        trimmed = trimmed[1:]
                    elif trimmed[-1] in _TRAILING_SENTENCE_PARTICLES:
                        trimmed = trimmed[:-1]
                    elif trimmed[-1] in _TRAILING_SUFFIX_STOPS and trimmed[:-1] in GENERIC_WEAK_TOKENS:
                        trimmed = trimmed[:-1]
                    elif trimmed[0] in _LEFT_MODIFIER_PREFIXES:
                        trimmed = trimmed[1:]
                    elif trimmed[-1] in _TRAILING_SUFFIX_STOPS:
                        trimmed = trimmed[:-1]
                    elif trimmed[0] in CJK_STOP_UNIGRAMS:
                        trimmed = trimmed[1:]
                    elif trimmed[-1] in CJK_STOP_UNIGRAMS:
                        trimmed = trimmed[:-1]
                    elif trimmed[0] == "跟" and trimmed[1:] in GENERIC_WEAK_TOKENS:
                        trimmed = trimmed[1:]
                eff_tok = trimmed if (trimmed and (len(trimmed) > 1 or trimmed not in CJK_STOP_UNIGRAMS)) else text_piece
                if len(eff_tok) > 1 or eff_tok not in CJK_STOP_UNIGRAMS:
                    eff_is_generic = (
                        (
                            len(text_piece) == 3
                            and not text_piece.isascii()
                            and (
                                (text_piece[1] in ("这", "那") and text_piece[1:] in GENERIC_WEAK_TOKENS)
                                or (text_piece[1] in ("下", "过", "到", "了", "着") and text_piece[2] in ("这", "那"))
                            )
                        )
                        or (
                            len(eff_tok) == 3
                            and not eff_tok.isascii()
                            and (
                                (eff_tok[1] in ("这", "那") and eff_tok[1:] in GENERIC_WEAK_TOKENS)
                                or (
                                    eff_tok[0] in _GENERIC_FILLER_PARTICLE_HEADS
                                    and eff_tok[1] in _TRAILING_SENTENCE_PARTICLES
                                    and eff_tok[:2] not in _LEXICAL_PARTICLE_END_NOUNS
                                    and eff_tok[1:] in GENERIC_WEAK_TOKENS
                                )
                            )
                        )
                    )
                    groups.append(
                        {
                            "tokens": [eff_tok],
                            "require_all": True,
                            "is_code": False,
                            "is_generic": eff_is_generic,
                        }
                    )
            else:
                seg_seq += 1
                seg_id = seg_seq
                cross_bounds = _jieba_cross_word_boundaries(text_piece)
                generic_char_pos: Set[int] = set()
                for i in range(n - 1):
                    if text_piece[i : i + 2] in GENERIC_WEAK_TOKENS:
                        generic_char_pos.add(i)
                        generic_char_pos.add(i + 1)
                for i in range(n - 1):
                    bg = text_piece[i : i + 2]
                    if bg not in _SKIPPED_STOP_BIGRAMS:
                        bg_generic = (bg in GENERIC_WEAK_TOKENS) or (i in generic_char_pos and (i + 1) in generic_char_pos)
                        grp_item: Dict[str, Any] = {
                            "tokens": [bg],
                            "require_all": True,
                            "is_code": False,
                            "is_generic": bg_generic,
                            "seg_id": seg_id,
                            "span": (i, i + 2),
                            "prev_ch": text_piece[i - 1] if i > 0 else "",
                            "next_ch": text_piece[i + 2] if i + 2 < n else "",
                            "adj_prev_dropped_weak": (i > 0) and (text_piece[i - 1 : i + 1] in _DROPPED_WEAK_SKIPPED_BIGRAMS),
                            "adj_next_dropped_weak": (i + 2 < n) and (text_piece[i + 1 : i + 3] in _DROPPED_WEAK_SKIPPED_BIGRAMS),
                            "adj_prev_skipped_one": (i > 0) and (text_piece[i - 1 : i + 1] == "了一"),
                        }
                        if (i + 1) in cross_bounds:
                            grp_item["is_cross_bg"] = True
                            dropped_cross_bgs.append(grp_item)
                        else:
                            groups.append(grp_item)

    return groups, dropped_cross_bgs


def _extract_query_groups_raw(q: str) -> List[Dict[str, Any]]:
    groups, _ = _extract_query_groups_with_meta(q)
    return groups


def tokenize_for_query(query: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    raw = normalize_text_for_search(query).strip()
    if not raw:
        return [], []

    cleaned = _CLAUSE_ABOUT_RE.sub(" ", raw)
    for phrase in sorted(QUERY_NOISE_PHRASES, key=len, reverse=True):
        cleaned = cleaned.replace(phrase, " ")
    cleaned = re.sub(
        r"^(?:我对(?=[你他她它这那此其该某谁\s]|大家|咱们)|我跟(?=[你他她它这那此其该某谁\s]|大家|咱们)|我在|我给|我用|我把|我是|我(?!们))\s*",
        "",
        cleaned.strip(),
    )

    groups, active_dropped_cross = _extract_query_groups_with_meta(cleaned)
    raw_groups, raw_dropped_cross = (
        _extract_query_groups_with_meta(raw) if cleaned != raw else (groups, active_dropped_cross)
    )
    if not groups:
        if cleaned != raw and raw_groups:
            groups = [dict(g, is_generic=True) for g in raw_groups]
            active_dropped_cross = [dict(g, is_generic=True) for g in raw_dropped_cross]
        else:
            groups = raw_groups
            active_dropped_cross = raw_dropped_cross
            if not groups:
                fallback_cjk = _CJK_RUN_RE.findall(raw)
                for chunk in fallback_cjk:
                    if len(chunk) <= 3:
                        groups.append({"tokens": [chunk], "require_all": True, "is_code": False})
                    else:
                        groups.append(
                            {"tokens": [chunk[i : i + 2] for i in range(len(chunk) - 1)], "require_all": True, "is_code": False}
                        )
                if cleaned != raw and groups:
                    groups = [dict(g, is_generic=True) for g in groups]
                raw_groups = groups
                active_dropped_cross = []
                raw_dropped_cross = []
    elif groups and all(
        (not g.get("is_code", False))
        and (
            g.get("is_generic", False)
            or all(t in GENERIC_WEAK_TOKENS for t in g.get("tokens", []))
            or all(len(t) == 1 and not t.isascii() for t in g.get("tokens", []))
            or (
                cleaned != raw
                and all(
                    len(t) == 2
                    and not t.isascii()
                    and (
                        (t[0] in _GENERIC_FILLER_PARTICLE_HEADS and t[1] in _TRAILING_SENTENCE_PARTICLES and t not in _LEXICAL_PARTICLE_END_NOUNS)
                        or (t[0] == "跟" and t[1] in ("我", "你", "他", "她", "它"))
                        or all(ch in CJK_STOP_UNIGRAMS for ch in t)
                    )
                    for t in g.get("tokens", [])
                )
            )
        )
        for g in groups
    ):
        raw_cjk = "".join(_CJK_RUN_RE.findall(raw))
        joined_cjk = "".join(_CJK_RUN_RE.findall(cleaned))
        has_single_cjk_remnant = any(
            (not g.get("is_code", False))
            and all(len(t) == 1 and not t.isascii() for t in g.get("tokens", []))
            for g in groups
        )
        split_weak_cjk = (
            (has_single_cjk_remnant and len(raw_cjk) >= 2)
            or (
                len(joined_cjk) >= 2
                and (
                    (joined_cjk in GENERIC_WEAK_TOKENS)
                    or (joined_cjk in QUERY_NOISE_PHRASES)
                    or (len(joined_cjk) == 2 and all(ch in CJK_STOP_UNIGRAMS for ch in joined_cjk))
                    or (
                        len(joined_cjk) == 2
                        and (joined_cjk[0] in CJK_STOP_UNIGRAMS or joined_cjk[0] == "一")
                        and (joined_cjk[1] in NUMERAL_ONE_CLASSIFIERS or joined_cjk[1] in CJK_STOP_UNIGRAMS)
                    )
                )
            )
        )
        if (cleaned != raw and any(not g.get("is_generic", False) for g in groups)) or split_weak_cjk:
            groups = [dict(g, is_generic=True) for g in groups]
            active_dropped_cross = [dict(g, is_generic=True) for g in active_dropped_cross]
            if cleaned != raw:
                raw_groups, raw_dropped_cross = _extract_query_groups_with_meta(raw)
    raw_existing = {tuple(g.get("tokens") or ()) for g in raw_groups}
    raw_extra_cross = len(
        {
            tuple(g.get("tokens") or ())
            for g in raw_dropped_cross
            if tuple(g.get("tokens") or ()) and tuple(g.get("tokens") or ()) not in raw_existing
        }
    )
    raw_total = len(raw_groups) + raw_extra_cross

    flat_tokens: List[str] = []
    seen_toks: Set[str] = set()
    seen_group_keys: Set[Tuple[Tuple[str, ...], bool, bool]] = set()
    clean_groups: List[Dict[str, Any]] = []
    kept_by_span: Dict[Tuple[int, Tuple[int, int]], Dict[str, Any]] = {}
    dropped_weak_spans: List[Tuple[int, Tuple[int, int]]] = []
    dropped_one_clf_spans: List[Tuple[int, Tuple[int, int]]] = []
    dropped_all_by_span: Dict[Tuple[int, Tuple[int, int]], str] = {}

    for grp in groups:
        safe_toks = [t.replace('"', "").strip() for t in grp["tokens"] if t.replace('"', "").strip()]
        if not safe_toks:
            continue
        req_all = bool(grp.get("require_all", True))
        is_code = bool(grp.get("is_code", False))
        is_generic = bool(grp.get("is_generic", False))
        seg_id = grp.get("seg_id")
        span = grp.get("span")
        # 去重相同概念组，防 `Orca Orca Phoenix` 借重复词凑够多代号比例！
        gkey = (tuple(safe_toks), req_all, is_code)
        if gkey in seen_group_keys:
            is_cjk_stop_pair_tok = (
                (not is_code)
                and len(safe_toks) == 1
                and len(safe_toks[0]) == 2
                and not safe_toks[0].isascii()
                and all(ch in CJK_STOP_UNIGRAMS for ch in safe_toks[0])
            )
            is_weak_dedup = (
                is_generic
                or is_cjk_stop_pair_tok
                or ((not is_code) and all(t in AUXILIARY_CONTEXT_TOKENS for t in safe_toks))
            )
            is_one_clf_dedup = (
                (not is_code)
                and (not is_weak_dedup)
                and len(safe_toks) == 1
                and len(safe_toks[0]) == 2
                and not safe_toks[0].isascii()
                and safe_toks[0][0] == "一"
                and safe_toks[0][1] in NUMERAL_ONE_CLASSIFIERS
            )
            if seg_id is not None and span is not None:
                dropped_all_by_span[(seg_id, span)] = safe_toks[0] if len(safe_toks) == 1 else ""
                if is_weak_dedup:
                    dropped_weak_spans.append((seg_id, span))
                elif is_one_clf_dedup:
                    dropped_one_clf_spans.append((seg_id, span))
            continue
        seen_group_keys.add(gkey)
        entry: Dict[str, Any] = {
            "tokens": safe_toks,
            "require_all": req_all,
            "is_code": is_code,
            "is_generic": is_generic,
        }
        if seg_id is not None and span is not None:
            entry["seg_id"] = seg_id
            entry["span"] = span
            entry["prev_ch"] = grp.get("prev_ch", "")
            entry["next_ch"] = grp.get("next_ch", "")
            entry["adj_prev_dropped_weak"] = bool(grp.get("adj_prev_dropped_weak", False))
            entry["adj_next_dropped_weak"] = bool(grp.get("adj_next_dropped_weak", False))
            entry["adj_prev_skipped_one"] = bool(grp.get("adj_prev_skipped_one", False))
            entry["adj_prev_dropped_one_clf"] = bool(grp.get("adj_prev_dropped_one_clf", False))
            entry["adj_next_dropped_one_clf"] = bool(grp.get("adj_next_dropped_one_clf", False))
            entry["adj_prev_dropped_tok"] = ""
            entry["adj_next_dropped_tok"] = ""
            entry["adj_prev_dropped_2hop_weak"] = False
            entry["adj_next_dropped_2hop_weak"] = False
            entry["adj_next_dropped_3hop_weak"] = False
            entry["adj_next_dropped_2hop_one_clf"] = False
            kept_by_span[(seg_id, span)] = entry
        clean_groups.append(entry)
        for tok in safe_toks:
            if tok not in seen_toks:
                seen_toks.add(tok)
                flat_tokens.append(tok)

    dropped_weak_set = set(dropped_weak_spans)
    for seg_id, (s, e) in dropped_weak_spans:
        left_ent = kept_by_span.get((seg_id, (s - 1, e - 1)))
        if left_ent is not None:
            left_ent["adj_next_dropped_weak"] = True
        right_ent = kept_by_span.get((seg_id, (s + 1, e + 1)))
        if right_ent is not None:
            right_ent["adj_prev_dropped_weak"] = True
    for seg_id, (s, e) in dropped_one_clf_spans:
        left_ent = kept_by_span.get((seg_id, (s - 1, e - 1)))
        if left_ent is not None:
            left_ent["adj_next_dropped_one_clf"] = True
        right_ent = kept_by_span.get((seg_id, (s + 1, e + 1)))
        if right_ent is not None:
            right_ent["adj_prev_dropped_one_clf"] = True
    def _is_dropped_one_clf(key: Tuple[int, Tuple[int, int]]) -> bool:
        dt = dropped_all_by_span.get(key, "")
        return (key in dropped_one_clf_spans) or (
            key in dropped_weak_set
            and len(dt) == 2
            and not dt.isascii()
            and dt[0] == "一"
            and dt[1] in NUMERAL_ONE_CLASSIFIERS
        )

    def _has_dropped_one_clf_weak_tail(seg_id: int, clf_s: int, clf_e: int) -> bool:
        clf_key = (seg_id, (clf_s, clf_e))
        if not _is_dropped_one_clf(clf_key):
            return False
        w1_key = (seg_id, (clf_s + 1, clf_e + 1))
        w2_key = (seg_id, (clf_s + 2, clf_e + 2))
        w1_kept = kept_by_span.get(w1_key)
        w2_kept = kept_by_span.get(w2_key)
        return (
            (w1_key in dropped_weak_set)
            or (w1_kept is not None and w1_kept["is_generic"])
            or (w2_key in dropped_weak_set)
            or (w2_kept is not None and w2_kept["is_generic"])
            or (w1_key not in dropped_all_by_span and w1_kept is None)
        )

    def _has_kept_one_clf_weak_tail(seg_id: int, clf_s: int, clf_e: int) -> bool:
        clf_key = (seg_id, (clf_s, clf_e))
        clf_kept = kept_by_span.get(clf_key)
        if clf_kept is None:
            return False
        ctoks = clf_kept.get("tokens") or ()
        if not (
            len(ctoks) == 1
            and len(ctoks[0]) == 2
            and not ctoks[0].isascii()
            and ctoks[0][0] == "一"
            and ctoks[0][1] in NUMERAL_ONE_CLASSIFIERS
        ):
            return False
        w1_key = (seg_id, (clf_s + 1, clf_e + 1))
        w2_key = (seg_id, (clf_s + 2, clf_e + 2))
        w1_kept = kept_by_span.get(w1_key)
        w2_kept = kept_by_span.get(w2_key)
        w1_tok = (w1_kept.get("tokens") or [""])[0] if w1_kept is not None else ""
        return (
            (w1_key in dropped_weak_set)
            or (
                w1_kept is not None
                and (
                    w1_kept["is_generic"]
                    or (len(w1_tok) == 2 and not w1_tok.isascii() and w1_tok[1] in CJK_STOP_UNIGRAMS)
                )
            )
            or (w2_key in dropped_weak_set)
            or (w2_kept is not None and w2_kept["is_generic"])
            or (w1_key not in dropped_all_by_span and w1_kept is None)
        )

    def _has_one_clf_weak_tail(seg_id: int, clf_s: int, clf_e: int) -> bool:
        return _has_dropped_one_clf_weak_tail(seg_id, clf_s, clf_e) or _has_kept_one_clf_weak_tail(seg_id, clf_s, clf_e)

    for (seg_id, (s, e)), dtok in dropped_all_by_span.items():
        left_ent = kept_by_span.get((seg_id, (s - 1, e - 1)))
        if left_ent is not None:
            left_ent["adj_next_dropped_tok"] = dtok
            r2_key = (seg_id, (s + 1, e + 1))
            r2_kept = kept_by_span.get(r2_key)
            r2_dtok = dropped_all_by_span.get(r2_key, "")
            is_dtok_end_one = len(dtok) == 2 and not dtok.isascii() and dtok[-1] == "一"
            is_r2_dropped_one_clf = _is_dropped_one_clf(r2_key)
            if is_dtok_end_one and is_r2_dropped_one_clf:
                left_ent["adj_next_dropped_2hop_one_clf"] = True
                if _has_dropped_one_clf_weak_tail(seg_id, s + 1, e + 1):
                    left_ent["adj_next_dropped_2hop_weak"] = True
            elif (r2_key in dropped_weak_set) or (r2_kept is not None and r2_kept["is_generic"]):
                left_ent["adj_next_dropped_2hop_weak"] = True
            left_toks = left_ent.get("tokens") or ()
            if (
                len(left_toks) == 1
                and left_toks[0] in ("下了", "过了", "到了", "着了")
                and len(dtok) == 2
                and not dtok.isascii()
                and dtok in ("了这", "了那")
                and r2_key not in dropped_all_by_span
                and r2_kept is None
            ):
                left_ent["adj_next_dropped_2hop_weak"] = True
            if (
                (
                    len(dtok) == 2
                    and not dtok.isascii()
                    and dtok[0] == "一"
                    and dtok[1] in NUMERAL_ONE_CLASSIFIERS
                )
                or (
                    len(dtok) == 2
                    and not dtok.isascii()
                    and dtok[-1] in ("这", "那")
                )
            ):
                r3_key = (seg_id, (s + 2, e + 2))
                r3_kept = kept_by_span.get(r3_key)
                if (r3_key in dropped_weak_set) or (r3_kept is not None and r3_kept["is_generic"]):
                    left_ent["adj_next_dropped_3hop_weak"] = True
                if len(dtok) == 2 and not dtok.isascii() and dtok[-1] in ("这", "那") and r2_dtok in ("这一", "那一"):
                    if _has_dropped_one_clf_weak_tail(seg_id, s + 2, e + 2):
                        left_ent["adj_next_dropped_3hop_weak"] = True
            if (
                len(dtok) == 2
                and not dtok.isascii()
                and dtok[-1] in CJK_STOP_UNIGRAMS
            ):
                if (
                    len(r2_dtok) == 2
                    and not r2_dtok.isascii()
                    and r2_dtok[-1] == "一"
                    and _has_dropped_one_clf_weak_tail(seg_id, s + 2, e + 2)
                ):
                    left_ent["adj_next_dropped_3hop_weak"] = True
                elif (
                    dtok[-1] == "了"
                    and not r2_dtok
                    and r2_kept is None
                    and _has_dropped_one_clf_weak_tail(seg_id, s + 2, e + 2)
                ):
                    left_ent["adj_next_dropped_3hop_weak"] = True
                elif (
                    dtok[-1] == "了"
                    and r2_dtok == "了" + dtok[0]
                ):
                    r3_key = (seg_id, (s + 2, e + 2))
                    r3_dtok = dropped_all_by_span.get(r3_key, "")
                    r3_kept = kept_by_span.get(r3_key)
                    r3_tok = r3_dtok or (
                        r3_kept["tokens"][0]
                        if (r3_kept is not None and len(r3_kept.get("tokens") or ()) == 1)
                        else ""
                    )
                    if r3_key not in dropped_all_by_span and r3_kept is None:
                        left_ent["adj_next_dropped_3hop_weak"] = True
                    elif len(r3_tok) == 2 and not r3_tok.isascii() and r3_tok[0] == dtok[0] and r3_tok[1] in ("这", "那"):
                        r4_key = (seg_id, (s + 3, e + 3))
                        r5_key = (seg_id, (s + 4, e + 4))
                        r4_kept = kept_by_span.get(r4_key)
                        r5_kept = kept_by_span.get(r5_key)
                        r4_dtok = dropped_all_by_span.get(r4_key, "")
                        r4_tok = r4_dtok or (
                            r4_kept["tokens"][0]
                            if (r4_kept is not None and len(r4_kept.get("tokens") or ()) == 1)
                            else ""
                        )
                        if (
                            (r4_key not in dropped_all_by_span and r4_kept is None)
                            or (r4_key in dropped_weak_set)
                            or (r4_kept is not None and r4_kept["is_generic"])
                            or (r5_key in dropped_weak_set)
                            or (r5_kept is not None and r5_kept["is_generic"])
                            or (r4_tok in ("这一", "那一") and _has_one_clf_weak_tail(seg_id, s + 4, e + 4))
                        ):
                            left_ent["adj_next_dropped_3hop_weak"] = True
                elif (
                    dtok[-1] in ("了", "过", "到", "着")
                    and r2_dtok in ("了这", "了那", "过这", "过那", "到这", "到那", "着这", "着那")
                    and r2_dtok[0] == dtok[-1]
                ):
                    r3_key = (seg_id, (s + 2, e + 2))
                    r4_key = (seg_id, (s + 3, e + 3))
                    r3_kept = kept_by_span.get(r3_key)
                    r4_kept = kept_by_span.get(r4_key)
                    r3_dtok = dropped_all_by_span.get(r3_key, "")
                    r3_tok = r3_dtok or (
                        r3_kept["tokens"][0]
                        if (r3_kept is not None and len(r3_kept.get("tokens") or ()) == 1)
                        else ""
                    )
                    if (
                        (r3_key not in dropped_all_by_span and r3_kept is None)
                        or (r3_key in dropped_weak_set)
                        or (r3_kept is not None and r3_kept["is_generic"])
                        or (r4_key in dropped_weak_set)
                        or (r4_kept is not None and r4_kept["is_generic"])
                        or (r3_tok in ("这一", "那一") and _has_one_clf_weak_tail(seg_id, s + 3, e + 3))
                    ):
                        left_ent["adj_next_dropped_3hop_weak"] = True
            if (
                len(dtok) == 2
                and not dtok.isascii()
                and dtok[-1] == "一"
                and r2_dtok == "一" + dtok[0]
            ):
                r3_key = (seg_id, (s + 2, e + 2))
                r3_dtok = dropped_all_by_span.get(r3_key, "")
                r3_kept = kept_by_span.get(r3_key)
                r3_tok = r3_dtok or (
                    r3_kept["tokens"][0]
                    if (r3_kept is not None and len(r3_kept.get("tokens") or ()) == 1)
                    else ""
                )
                if len(r3_tok) == 2 and not r3_tok.isascii() and r3_tok[0] == dtok[0] and r3_tok[1] in ("这", "那"):
                    r4_key = (seg_id, (s + 3, e + 3))
                    r5_key = (seg_id, (s + 4, e + 4))
                    r4_kept = kept_by_span.get(r4_key)
                    r5_kept = kept_by_span.get(r5_key)
                    r4_dtok = dropped_all_by_span.get(r4_key, "")
                    r4_tok = r4_dtok or (
                        r4_kept["tokens"][0]
                        if (r4_kept is not None and len(r4_kept.get("tokens") or ()) == 1)
                        else ""
                    )
                    if (
                        (r4_key not in dropped_all_by_span and r4_kept is None)
                        or (r4_key in dropped_weak_set)
                        or (r4_kept is not None and r4_kept["is_generic"])
                        or (r5_key in dropped_weak_set)
                        or (r5_kept is not None and r5_kept["is_generic"])
                        or (r4_tok in ("这一", "那一") and _has_one_clf_weak_tail(seg_id, s + 4, e + 4))
                    ):
                        left_ent["adj_next_dropped_3hop_weak"] = True
            if (
                len(dtok) == 2
                and not dtok.isascii()
                and (dtok[0] == dtok[1] or dtok[-1] == "下")
                and len(r2_dtok) == 2
                and not r2_dtok.isascii()
                and r2_dtok[1] in ("这", "那")
            ):
                r3_key = (seg_id, (s + 2, e + 2))
                r4_key = (seg_id, (s + 3, e + 3))
                r3_kept = kept_by_span.get(r3_key)
                r4_kept = kept_by_span.get(r4_key)
                r3_dtok = dropped_all_by_span.get(r3_key, "")
                r3_tok = r3_dtok or (
                    r3_kept["tokens"][0]
                    if (r3_kept is not None and len(r3_kept.get("tokens") or ()) == 1)
                    else ""
                )
                if (
                    (r3_key in dropped_weak_set)
                    or (r3_kept is not None and r3_kept["is_generic"])
                    or (r4_key in dropped_weak_set)
                    or (r4_kept is not None and r4_kept["is_generic"])
                    or (r3_tok in ("这一", "那一") and _has_one_clf_weak_tail(seg_id, s + 3, e + 3))
                ):
                    left_ent["adj_next_dropped_3hop_weak"] = True
            if (
                len(dtok) == 2
                and not dtok.isascii()
                and dtok[-1] in ("下", "过", "到", "着")
                and r2_dtok == dtok[-1] + "了"
            ):
                r3_key = (seg_id, (s + 2, e + 2))
                r3_dtok = dropped_all_by_span.get(r3_key, "")
                r3_kept = kept_by_span.get(r3_key)
                r3_tok = r3_dtok or (
                    r3_kept["tokens"][0]
                    if (r3_kept is not None and len(r3_kept.get("tokens") or ()) == 1)
                    else ""
                )
                if r3_tok in ("了这", "了那"):
                    r4_key = (seg_id, (s + 3, e + 3))
                    r5_key = (seg_id, (s + 4, e + 4))
                    r4_kept = kept_by_span.get(r4_key)
                    r5_kept = kept_by_span.get(r5_key)
                    r4_dtok = dropped_all_by_span.get(r4_key, "")
                    r4_tok = r4_dtok or (
                        r4_kept["tokens"][0]
                        if (r4_kept is not None and len(r4_kept.get("tokens") or ()) == 1)
                        else ""
                    )
                    if (
                        (r4_key not in dropped_all_by_span and r4_kept is None)
                        or (r4_key in dropped_weak_set)
                        or (r4_kept is not None and r4_kept["is_generic"])
                        or (r5_key in dropped_weak_set)
                        or (r5_kept is not None and r5_kept["is_generic"])
                        or (r4_tok in ("这一", "那一") and _has_one_clf_weak_tail(seg_id, s + 4, e + 4))
                    ):
                        left_ent["adj_next_dropped_3hop_weak"] = True
        right_ent = kept_by_span.get((seg_id, (s + 1, e + 1)))
        if right_ent is not None:
            right_ent["adj_prev_dropped_tok"] = dtok
            l2_key = (seg_id, (s - 1, e - 1))
            l2_kept = kept_by_span.get(l2_key)
            if (l2_key in dropped_weak_set) or (l2_kept is not None and l2_kept["is_generic"]):
                right_ent["adj_prev_dropped_2hop_weak"] = True
    for (seg_id, (ls, le)), left_ent in kept_by_span.items():
        ltoks = left_ent.get("tokens") or ()
        if len(ltoks) == 1 and len(ltoks[0]) == 2 and not ltoks[0].isascii() and ltoks[0][-1] == "了":
            skip_key = (seg_id, (ls + 1, le + 1))
            if skip_key not in kept_by_span and skip_key not in dropped_all_by_span:
                if _is_dropped_one_clf((seg_id, (ls + 2, le + 2))):
                    left_ent["adj_next_dropped_2hop_one_clf"] = True
                    if _has_dropped_one_clf_weak_tail(seg_id, ls + 2, le + 2):
                        left_ent["adj_next_dropped_2hop_weak"] = True
    dropped_cross_entries: List[Dict[str, Any]] = []
    seen_cross_keys: Set[Tuple[Tuple[str, ...], bool, bool]] = set()
    for dgrp in active_dropped_cross:
        safe_toks = [t.replace('"', "").strip() for t in (dgrp.get("tokens") or []) if t.replace('"', "").strip()]
        if not safe_toks:
            continue
        dreq = bool(dgrp.get("require_all", True))
        dis_code = bool(dgrp.get("is_code", False))
        dkey = (tuple(safe_toks), dreq, dis_code)
        if dkey not in seen_group_keys and dkey not in seen_cross_keys:
            seen_cross_keys.add(dkey)
            dentry = dict(dgrp)
            dentry["tokens"] = safe_toks
            dentry["require_all"] = dreq
            dentry["is_code"] = dis_code
            dentry["is_cross_bg"] = True
            dropped_cross_entries.append(dentry)
    unique_dropped_cross = len(dropped_cross_entries)
    native_total = len(clean_groups) + unique_dropped_cross
    for entry in clean_groups:
        if raw_total > 0:
            entry["raw_total"] = raw_total
        if native_total > len(clean_groups):
            entry["native_total"] = native_total
        if dropped_cross_entries:
            entry["dropped_cross_groups"] = [dict(d) for d in dropped_cross_entries]

    return flat_tokens, clean_groups


def build_fts_match_expr(tokens: List[str]) -> str:
    safe = [f'"{t.replace(chr(34), "")}"' for t in tokens if t.replace('"', "").strip()]
    return " OR ".join(safe)


def _unwrap_wikilink_ref(raw_ref: str) -> Tuple[str, bool]:
    s = raw_ref.strip()
    if s.startswith("[[") and s.endswith("]]"):
        inner = s[2:-2].strip()
        if "|" in inner:
            inner = inner.split("|", 1)[0].strip()
        if "#" in inner:
            inner = inner.split("#", 1)[0].strip()
        return inner, True
    return s, False


def _match_known_or_inode(
    abs_candidate: str,
    abs_root: str,
    known_rel_paths: Set[str],
    inode_map: Optional[Dict[Tuple[int, int], str]],
) -> Optional[str]:
    """将磁盘上真实存在的库内路径（兼容 macOS 大小写不敏感卷如 `orca.md` -> `Orca.md`）映射回扫描登记的规范路径。"""
    if not abs_candidate.startswith(abs_root + os.sep):
        return None
    rel = os.path.relpath(abs_candidate, abs_root).replace(os.sep, "/")
    if rel in known_rel_paths:
        return rel
    if not rel.endswith(".md") and (rel + ".md") in known_rel_paths:
        return rel + ".md"
    for cand in (abs_candidate, abs_candidate + ".md") if not abs_candidate.endswith(".md") else (abs_candidate,):
        if os.path.exists(cand):
            if inode_map:
                try:
                    st = os.stat(cand)
                    canonical = inode_map.get((st.st_dev, st.st_ino))
                    if canonical:
                        return canonical
                except OSError:
                    pass
            return os.path.relpath(cand, abs_root).replace(os.sep, "/")
    return None


def resolve_doc_reference_detailed(
    raw_ref: str,
    source_rel_path: str,
    root: str,
    known_rel_paths: Set[str],
    stem_map: Dict[str, List[str]],
    allow_bare_lookup: bool = True,
    inode_map: Optional[Dict[Tuple[int, int], str]] = None,
) -> Tuple[Optional[str], str, List[str]]:
    """解析引用路径并返回精确状态：
    - 普通 Markdown 相对链接 `[原件](old.md)`（`allow_bare_lookup=False`）仅按相对路径解释，绝不跨目录裸名误绑；
    - 仅显式 Wiki 链接 `[[...]]` 与 Frontmatter 演进引用支持全库裸名查找；
    - 通过 `(st_dev, st_ino)` 映射兼容 macOS 大小写不敏感卷（如 `orca.md` -> `Orca.md`），同时在大小写敏感卷保持真实区分。
    """
    ref, is_wikilink = _unwrap_wikilink_ref(raw_ref)
    if not ref:
        return None, "missing", []
    if ref.startswith("<") and ref.endswith(">"):
        ref = ref[1:-1].strip()
    if " " in ref and (ref.endswith('"') or ref.endswith("'")):
        ref = ref.split(" ", 1)[0].strip()
    ref = ref.split("#", 1)[0].strip()
    if not ref:
        return None, "missing", []

    abs_root = os.path.realpath(root)

    if ref.startswith("file://"):
        parsed = urllib.parse.urlparse(ref)
        decoded_path = urllib.parse.unquote(parsed.path)
        abs_candidate = os.path.realpath(decoded_path)
        matched = _match_known_or_inode(abs_candidate, abs_root, known_rel_paths, inode_map)
        if matched:
            return matched, "internal", []
        if os.path.exists(abs_candidate) and not abs_candidate.startswith(abs_root + os.sep):
            return None, "external_ok", []
        return None, "missing", []

    ref = urllib.parse.unquote(ref)

    if os.path.isabs(ref):
        abs_candidate = os.path.realpath(ref)
        matched = _match_known_or_inode(abs_candidate, abs_root, known_rel_paths, inode_map)
        if matched:
            return matched, "internal", []
        if os.path.exists(abs_candidate) and not abs_candidate.startswith(abs_root + os.sep):
            return None, "external_ok", []
        return None, "missing", []

    # 0. 纯裸文件名（无目录斜杠）：仅对 Wiki 链接或显式允许裸名查找的演进字段启用全库同名查找
    if "/" not in ref and "\\" not in ref and (is_wikilink or allow_bare_lookup):
        bare_stem = ref[:-3] if ref.endswith(".md") else ref
        bare_matches = sorted(set(stem_map.get(bare_stem, []) or stem_map.get(ref, [])))
        if len(bare_matches) > 1:
            return None, "ambiguous", bare_matches
        if len(bare_matches) == 1:
            return bare_matches[0], "internal", []
        # 兼容大小写不敏感卷上相对源目录的文件
        src_dir = os.path.dirname(os.path.join(abs_root, source_rel_path))
        cand0 = os.path.realpath(os.path.normpath(os.path.join(src_dir, ref)))
        m0 = _match_known_or_inode(cand0, abs_root, known_rel_paths, inode_map)
        if m0:
            return m0, "internal", []
        return None, "missing", []

    # 1. 相对当前文件所在目录解析
    src_dir = os.path.dirname(os.path.join(abs_root, source_rel_path))
    cand1 = os.path.realpath(os.path.normpath(os.path.join(src_dir, ref)))
    m1 = _match_known_or_inode(cand1, abs_root, known_rel_paths, inode_map)
    if m1:
        return m1, "internal", []
    if not cand1.startswith(abs_root + os.sep) and os.path.exists(cand1):
        return None, "external_ok", []

    # 2. 相对库根目录 AI/ 解析（仅含目录分隔符或显式允许时，避免普通 `[原件](old.md)` 逃逸源目录）
    if "/" in ref or "\\" in ref or is_wikilink or allow_bare_lookup:
        cand2 = os.path.realpath(os.path.normpath(os.path.join(abs_root, ref)))
        m2 = _match_known_or_inode(cand2, abs_root, known_rel_paths, inode_map)
        if m2:
            return m2, "internal", []
        if not cand2.startswith(abs_root + os.sep) and os.path.exists(cand2):
            return None, "external_ok", []

    # 3. 仅对显式 Wiki 链接允许目录后缀简写匹配（如 [[2026/11/拒信]]）
    norm_ref = ref.replace("\\", "/").strip("/")
    if is_wikilink and "/" in norm_ref and not norm_ref.startswith(".."):
        ref_with_md = norm_ref if os.path.splitext(norm_ref)[1] else (norm_ref + ".md")
        suffix_matches = sorted(
            p
            for p in known_rel_paths
            if p in (norm_ref, ref_with_md) or p.endswith("/" + norm_ref) or p.endswith("/" + ref_with_md)
        )
        if len(suffix_matches) == 1:
            return suffix_matches[0], "internal", []
        if len(suffix_matches) > 1:
            return None, "ambiguous", suffix_matches

    return None, "missing", []


def resolve_reachable_refiners(start_path: str, doc_by_path: Dict[str, Dict[str, Any]]) -> List[str]:
    direct = list(doc_by_path.get(start_path, {}).get("refined_by") or [])
    if not direct:
        return []
    out: List[str] = []
    visited: Set[str] = {start_path}
    queue = list(direct)
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        out.append(cur)
        cmeta = doc_by_path.get(cur)
        if cmeta:
            for nxt in cmeta.get("refined_by") or []:
                if nxt not in visited:
                    queue.append(nxt)
    return out


# ---------------- 向量校验、安全解包、版本核验与并发安全熔断 ----------------


def validate_and_normalize_embedding_batch(
    raw_vecs: Any,
    expected_count: int,
    req_dim: Optional[int] = None,
) -> Tuple[Optional[List[List[float]]], Optional[str]]:
    if not isinstance(raw_vecs, list) or len(raw_vecs) != expected_count:
        return None, "invalid_batch_count"

    first_raw_dim: Optional[int] = None
    normed: List[List[float]] = []

    for item in raw_vecs:
        if not isinstance(item, (list, tuple)) or len(item) == 0:
            return None, "empty_vector"
        if first_raw_dim is None:
            first_raw_dim = len(item)
        elif len(item) != first_raw_dim:
            return None, "mixed_vector_dimensions"

        if req_dim is not None and req_dim > 0:
            if len(item) < req_dim:
                return None, "vector_dim_shorter_than_requested"
            vec_slice = item[:req_dim]
        else:
            vec_slice = item

        floats: List[float] = []
        sq_sum = 0.0
        for x in vec_slice:
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                return None, "non_numeric_vector_element"
            fx = float(x)
            if not math.isfinite(fx):
                return None, "non_finite_vector_element"
            floats.append(fx)
            sq_sum += fx * fx

        norm = math.sqrt(sq_sum)
        if not math.isfinite(norm) or norm <= 1e-12:
            return None, "zero_norm_vector"

        normed.append([fx / norm for fx in floats])

    return normed, None


def pack_f32(vec: List[float]) -> bytes:
    arr = array.array("f", vec)
    return arr.tobytes()


def safe_unpack_f32(blob: Any, expected_dim: int) -> Optional[array.array]:
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    if not isinstance(expected_dim, int) or expected_dim <= 0:
        return None
    raw = bytes(blob)
    if len(raw) != expected_dim * 4:
        return None
    try:
        arr = array.array("f")
        arr.frombytes(raw)
    except ValueError:
        return None
    if len(arr) != expected_dim:
        return None
    sq_sum = 0.0
    for x in arr:
        if not math.isfinite(x):
            return None
        sq_sum += x * x
    if not math.isfinite(sq_sum) or sq_sum <= 1e-10:
        return None
    return arr


def cosine_f32(a: array.array, b: array.array) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    val = float(sum(x * y for x, y in zip(a, b)))
    return val if math.isfinite(val) else 0.0


def _circuit_file(root: str) -> str:
    return os.path.join(root, ".vec_circuit.json")


def _circuit_lock_file(root: str) -> str:
    return os.path.join(root, ".vec_circuit.lock")


def _load_circuit_map_unlocked(root: str) -> Dict[str, Any]:
    data = safe_read_json_dict(_circuit_file(root))
    if data and isinstance(data.get("entries"), dict):
        return data["entries"]
    return {}


def is_circuit_open(root: str, key: str, cooldown_sec: float) -> bool:
    if cooldown_sec <= 0:
        return False
    entries = _load_circuit_map_unlocked(root)
    st = entries.get(key)
    if not isinstance(st, dict):
        return False
    try:
        failed_at = float(st.get("failed_at", 0.0))
        return (time.time() - failed_at) < cooldown_sec
    except (TypeError, ValueError):
        return False


def trip_circuit(root: str, key: str, reason: str) -> None:
    """跨进程排他锁保护「读-改-写」整个临界区，绝不因并发失败丢失另一个模型的冷却状态。"""
    try:
        os.makedirs(root, exist_ok=True)
        with acquire_lock_nofollow(_circuit_lock_file(root), mode=LOCK_EX, timeout_sec=5.0):
            entries = _load_circuit_map_unlocked(root)
            now = time.time()
            entries = {
                k: v
                for k, v in entries.items()
                if isinstance(v, dict) and (now - float(v.get("failed_at", 0.0))) < 3600
            }
            entries[key] = {"failed_at": now, "reason": reason}
            atomic_write_text(_circuit_file(root), json.dumps({"entries": entries}, ensure_ascii=False))
    except Exception:
        pass


def clear_circuit(root: str, keys: Optional[List[str]] = None) -> None:
    cpath = _circuit_file(root)
    if not os.path.exists(cpath):
        return
    try:
        with acquire_lock_nofollow(_circuit_lock_file(root), mode=LOCK_EX, timeout_sec=5.0):
            if not keys:
                if os.path.exists(cpath):
                    os.unlink(cpath)
                return
            entries = _load_circuit_map_unlocked(root)
            changed = False
            for k in keys:
                if k in entries:
                    entries.pop(k, None)
                    changed = True
            if changed:
                atomic_write_text(cpath, json.dumps({"entries": entries}, ensure_ascii=False))
    except Exception:
        pass


def normalize_ollama_endpoint(ollama_url: str) -> Optional[Tuple[str, str, int]]:
    if not ollama_url or not ollama_url.strip():
        return None
    u = ollama_url.strip().rstrip("/")
    if "://" not in u:
        u = "http://" + u
    try:
        parsed = urllib.parse.urlparse(u)
        if parsed.scheme not in ("http", "https"):
            return None
        host = parsed.hostname
        if not host:
            return None
        explicit_port = parsed.port
    except ValueError:
        return None

    port = explicit_port if explicit_port is not None else (443 if parsed.scheme == "https" else 11434)
    if port <= 0 or port > 65535:
        return None

    host_fmt = f"[{host}]" if ":" in host else host
    base_path = parsed.path.rstrip("/")
    canonical_base = f"{parsed.scheme}://{host_fmt}:{port}{base_path}"
    return canonical_base, host, port


def _run_with_thread_timeout(fn: Any, timeout_sec: float) -> bool:
    """在守护线程中执行网络探测/请求并严格限时返回；超时未结束返回 False。"""
    th = threading.Thread(target=fn, daemon=True)
    th.start()
    th.join(timeout=timeout_sec)
    return not th.is_alive()


def tcp_probe(host: str, port: int, timeout_sec: float) -> bool:
    safe_to = min(max(0.01, float(timeout_sec)), 60.0)
    box: Dict[str, bool] = {"ok": False}

    def _probe_worker() -> None:
        try:
            with socket.create_connection((host, port), timeout=safe_to):
                box["ok"] = True
        except OSError:
            box["ok"] = False

    return _run_with_thread_timeout(_probe_worker, safe_to + 0.03) and box["ok"]


def _digest_cache_file(root: str) -> str:
    return os.path.join(root, ".vec_digest_cache.json")


def invalidate_digest_cache(root: str) -> None:
    safe_unlink(_digest_cache_file(root))


def _read_digest_cache(root: str, cache_key: str, ttl_sec: float) -> Optional[str]:
    if ttl_sec <= 0:
        return None
    data = safe_read_json_dict(_digest_cache_file(root))
    entry = (data.get("entries") or {}).get(cache_key) if data else None
    if isinstance(entry, dict):
        try:
            ts = float(entry.get("ts", 0.0))
            dig = str(entry.get("digest") or "").strip()
            if dig and (time.time() - ts) < ttl_sec:
                return dig
        except (TypeError, ValueError):
            pass
    return None


def _write_digest_cache(root: str, cache_key: str, digest: str) -> None:
    if not digest:
        return
    cpath = _digest_cache_file(root)
    try:
        data = safe_read_json_dict(cpath) or {}
        entries = data.get("entries") if isinstance(data.get("entries"), dict) else {}
        now = time.time()
        entries = {
            k: v
            for k, v in entries.items()
            if isinstance(v, dict) and (now - float(v.get("ts", 0.0))) < 86400
        }
        entries[cache_key] = {"digest": digest, "ts": now}
        atomic_write_text(cpath, json.dumps({"entries": entries}, ensure_ascii=False))
    except Exception:
        pass


def fetch_ollama_model_digest_3state(
    root: str,
    cfg: Dict[str, Any],
    timeout_sec: float = 1.2,
    bypass_circuit: bool = False,
    use_cache: bool = True,
) -> Tuple[Optional[str], str, Optional[str]]:
    """三态模型权重摘要核验：
    返回 (verified_digest, state, detail_msg)
    - state == "verified": 成功拿到远端或缓存摘要，且与配置的 embed_model_digest 无冲突
    - state == "unknown": 离线、熔断、超时或服务端未暴露 /api/tags（不应误判为模型切换！）
    - state == "mismatch": 与显式配置的 embed_model_digest 冲突
    """
    raw_url = str(cfg.get("ollama_url") or "").strip()
    if not raw_url:
        return None, "unknown", None
    norm = normalize_ollama_endpoint(raw_url)
    if not norm:
        return None, "unknown", None
    canonical_base, host, port = norm
    model_name = str(cfg.get("embed_model") or "qwen3-embedding:4b").strip()
    configured_digest = str(cfg.get("embed_model_digest") or "").strip()

    cooldown, err_c = parse_positive_float(cfg, "circuit_cooldown_sec", 90.0, allow_zero=True)
    probe_timeout, err_p = parse_positive_float(cfg, "probe_timeout_sec", 0.45)
    ttl_sec, _ = parse_positive_float(cfg, "digest_cache_ttl_sec", 600.0, allow_zero=True, max_val=86400.0)
    if err_c or err_p:
        return (configured_digest or None), ("verified" if configured_digest else "unknown"), None

    cache_key = f"{canonical_base}::{model_name}"
    if use_cache and not bypass_circuit:
        cached_dig = _read_digest_cache(root, cache_key, ttl_sec)
        if cached_dig:
            if configured_digest and configured_digest != cached_dig:
                return None, "mismatch", f"配置声明的模型摘要 ({configured_digest}) 与缓存的服务端权重 ({cached_dig}) 不一致"
            return cached_dig, "verified", None

    endpoint_key = f"endpoint::{canonical_base}"
    if not bypass_circuit and is_circuit_open(root, endpoint_key, cooldown):
        return (configured_digest or None), ("verified" if configured_digest else "unknown"), "算力机处于离线熔断冷却期"

    eff_probe = min(timeout_sec, max(probe_timeout, 1.5)) if bypass_circuit else probe_timeout
    if not tcp_probe(host, port, eff_probe):
        if not bypass_circuit:
            trip_circuit(root, endpoint_key, "tcp_probe_timeout")
        return (configured_digest or None), ("verified" if configured_digest else "unknown"), "算力机连接不可达（可能休眠或离线）"

    safe_to = min(max(0.1, float(timeout_sec)), 15.0)
    tags_url = canonical_base + "/api/tags"
    box: Dict[str, Any] = {"digest": None, "err": None, "tags_ok": False, "model_found": False}

    def _tags_worker() -> None:
        try:
            req = urllib.request.Request(tags_url, method="GET")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=safe_to) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            models = data.get("models") if isinstance(data, dict) else None
            if isinstance(models, list):
                box["tags_ok"] = True
                cand_names = {model_name}
                if ":" not in model_name:
                    cand_names.add(f"{model_name}:latest")
                for m in models:
                    if not isinstance(m, dict):
                        continue
                    mname = str(m.get("name") or m.get("model") or "").strip()
                    if mname in cand_names:
                        box["model_found"] = True
                        dig = str(m.get("digest") or m.get("version") or "").strip()
                        if dig:
                            box["digest"] = dig
                            return
        except Exception as exc:
            box["err"] = str(exc)

    done = _run_with_thread_timeout(_tags_worker, safe_to + 0.05)
    remote_digest: Optional[str] = box["digest"] if done else None

    if configured_digest and remote_digest and configured_digest != remote_digest:
        return None, "mismatch", f"配置声明的模型摘要 ({configured_digest}) 与服务端实际权重 ({remote_digest}) 不一致"

    if remote_digest:
        if use_cache:
            _write_digest_cache(root, cache_key, remote_digest)
        return remote_digest, "verified", None

    if configured_digest:
        return configured_digest, "verified", None
    if done and box["tags_ok"] and not box["model_found"]:
        detail = f"算力机在线，但 /api/tags 中未找到模型 `{model_name}`"
    elif (not done) or box["err"]:
        detail = "远端 /api/tags 摘要探测超时或未返回摘要，沿用基础签名继续尝试"
    else:
        detail = None
    return None, "unknown", detail


def request_embeddings_detailed(
    root: str,
    cfg: Dict[str, Any],
    texts: List[str],
    timeout_sec: Optional[float],
    bypass_circuit: bool = False,
    verified_digest: Optional[str] = None,
) -> Tuple[Optional[List[List[float]]], Optional[str]]:
    raw_url = str(cfg.get("ollama_url") or "").strip()
    if not raw_url or not texts:
        return None, "unconfigured"

    norm = normalize_ollama_endpoint(raw_url)
    if not norm:
        return None, "invalid_ollama_url"
    canonical_base, host, port = norm

    probe_timeout, err_p = parse_positive_float(cfg, "probe_timeout_sec", 0.45)
    cooldown, err_c = parse_positive_float(cfg, "circuit_cooldown_sec", 90.0, allow_zero=True)
    if timeout_sec is None or isinstance(timeout_sec, bool):
        eff_timeout, err_t = parse_positive_float(cfg, "embed_timeout_sec", 2.5)
    else:
        try:
            eff_timeout = float(timeout_sec)
            err_t = (
                None
                if (math.isfinite(eff_timeout) and 0.0 < eff_timeout <= 3600.0)
                else f"超时配置超出范围 ({timeout_sec!r})"
            )
        except (TypeError, ValueError):
            eff_timeout, err_t = 2.5, "invalid_timeout"

    if err_p or err_c or err_t:
        return None, f"invalid_config: {err_p or err_c or err_t}"

    endpoint_key = f"endpoint::{canonical_base}"
    model_key = f"model::{compute_model_signature(cfg, verified_digest=verified_digest)}"

    if not bypass_circuit:
        if is_circuit_open(root, endpoint_key, cooldown):
            return None, "endpoint_circuit_open"
        if is_circuit_open(root, model_key, cooldown):
            return None, "model_circuit_open"

    eff_probe_timeout = min(eff_timeout, max(probe_timeout, 2.0)) if bypass_circuit else probe_timeout
    if not tcp_probe(host, port, eff_probe_timeout):
        trip_circuit(root, endpoint_key, "tcp_probe_timeout")
        return None, "tcp_probe_timeout"

    req_dim = resolve_embed_dimensions(cfg)
    payload: Dict[str, Any] = {
        "model": cfg.get("embed_model", "qwen3-embedding:4b"),
        "input": texts,
        "keep_alive": -1,
    }
    if req_dim is not None and req_dim > 0:
        payload["dimensions"] = req_dim

    endpoint = canonical_base + "/api/embed"
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    box: Dict[str, Any] = {"vecs": None, "err": None, "scope": "endpoint"}

    def _worker() -> None:
        try:
            req = urllib.request.Request(
                endpoint,
                data=body_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=eff_timeout) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
            raw_vecs = resp_data.get("embeddings")
            normed, val_err = validate_and_normalize_embedding_batch(raw_vecs, len(texts), req_dim=req_dim)
            if val_err or normed is None:
                box["err"] = val_err or "invalid_response"
                box["scope"] = "model"
            else:
                box["vecs"] = normed
        except urllib.error.HTTPError as exc:
            box["err"] = f"http_{exc.code}"
            box["scope"] = "model" if 400 <= exc.code < 500 else "endpoint"
        except Exception as exc:
            box["err"] = str(exc)
            box["scope"] = "endpoint"

    done = _run_with_thread_timeout(_worker, min(eff_timeout + 0.15, 3600.0))
    if (not done) or box["vecs"] is None:
        err_reason = box["err"] or "hard_thread_timeout"
        trip_key = model_key if (done and box["scope"] == "model") else endpoint_key
        trip_circuit(root, trip_key, err_reason)
        return None, err_reason

    clear_circuit(root, [endpoint_key, model_key])
    return box["vecs"], None


# ---------------- 暂存区读取与 _boot.md 热区拼装 ----------------


def build_scratch_positive_preview(sections: Dict[str, Any], max_len: int = 180) -> str:
    parts: List[str] = []
    verb_lines = _clean_lines_for_preview(sections.get("verbatim", ""))
    main_lines = _clean_lines_for_preview(sections.get("main_body", ""))
    final_lines = _clean_lines_for_preview(sections.get("my_final", ""))
    draft_lines = _clean_lines_for_preview(sections.get("ai_draft", ""))

    if verb_lines:
        parts.append(" / ".join(verb_lines)[:110])
    elif main_lines:
        parts.append(" / ".join(main_lines)[:110])

    if final_lines:
        parts.append("定稿：" + (" / ".join(final_lines))[:110])

    if not parts and draft_lines:
        parts.append("待改初稿：" + (" / ".join(draft_lines))[:110])

    joined = sanitize_single_line(" ｜ ".join(parts))
    return joined[:max_len] if joined else "（详见暂存原件）"


def load_scratch_items_with_errors(root: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    scratch_dir = os.path.join(root, "暂存")
    if os.path.islink(scratch_dir):
        return [], ["安全告警：`暂存/` 为软链接，拒绝读取"]
    if not os.path.isdir(scratch_dir):
        return [], []
    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    try:
        names = sorted(os.listdir(scratch_dir))
    except OSError as exc:
        return [], [f"读取暂存目录失败：{exc}"]

    for name in names:
        if not name.endswith(".md") or name.startswith(".") or name.startswith("_"):
            continue
        full = os.path.join(scratch_dir, name)
        if os.path.isdir(full):
            continue
        try:
            raw = safe_read_regular_utf8(full)
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"暂存文件读取/解码失败 `暂存/{name}`：{exc}")
            continue

        fm, body = parse_markdown_doc(raw)
        fm = fm or {}
        if fm.get("absorbed") is True:
            continue
        clean_body = body.strip()
        sections = parse_structured_sections("Record", clean_body)
        items.append(
            {
                "path": f"暂存/{name}",
                "abs_path": full,
                "created_at": fm.get("date", ""),
                "logical_date": fm.get("logical_date", ""),
                "bot": fm.get("bot", "未知bot"),
                "kind": fm.get("kind", "记住"),
                "target": fm.get("target", ""),
                "source": fm.get("source", ""),
                "tags": fm.get("tags", []),
                "body": clean_body,
                "sections": sections,
                "preview": build_scratch_positive_preview(sections),
                "raw": raw,
            }
        )
    return items, errors


def load_scratch_items(root: str) -> List[Dict[str, Any]]:
    items, _ = load_scratch_items_with_errors(root)
    return items


def _clip_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节上限安全截断字符串，绝不劈裂多字节字符。"""
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def render_hot_buffer_block(
    root: str,
    max_items: Optional[int] = None,
    max_bytes: Optional[int] = None,
) -> str:
    budget = None if max_bytes is None else int(max_bytes)
    if budget is not None and budget <= 0:
        return ""

    items, scratch_errors = load_scratch_items_with_errors(root)
    abs_root = os.path.abspath(root)

    def _fmt_item(it: Dict[str, Any], preview_bytes: Optional[int] = None, compact_path: bool = False) -> str:
        tag_part = f" `[{sanitize_single_line(','.join(it['tags']))}]`" if it.get("tags") else ""
        target_part = f" → 针对 `{sanitize_single_line(it['target'])}`" if it.get("target") else ""
        raw_prev = sanitize_single_line(it.get("preview") or "（详见暂存原件）")
        if preview_bytes is not None:
            clipped = _clip_utf8(raw_prev, preview_bytes)
            preview = (clipped.rstrip() + "…") if clipped != raw_prev and clipped else (clipped or "…")
        else:
            preview = raw_prev
        loc = it["path"] if compact_path else os.path.join(abs_root, it["path"])
        return (
            f"- **{sanitize_single_line(it['created_at'] or '刚刚')}** "
            f"[{sanitize_single_line(it['bot'])} · {sanitize_single_line(it['kind'])}]{target_part}{tag_part}："
            f"{preview} （`{loc}`）"
        )

    def _compose(
        kept_lines: List[str],
        folded_cnt: int,
        err_cap: int,
        err_summary_mode: str = "full",
        folded_mode: str = "full",
        header_mode: str = "full",
        empty_placeholder: bool = True,
    ) -> str:
        if header_mode == "full":
            body: List[str] = [
                HOT_BUFFER_START,
                "# 四、 今日实时暂存热区（跨 Bot 秒级共享，次日清晨归档）",
                "",
            ]
        elif header_mode == "short":
            body = [HOT_BUFFER_START, "# 四、 今日实时暂存热区"]
        else:
            body = [HOT_BUFFER_START]

        if not items:
            if empty_placeholder:
                body.append("（今日暂无新增临时备忘或纠偏单）")
        else:
            body.extend(kept_lines)
            if folded_cnt > 0 and folded_mode != "none":
                if folded_mode == "full":
                    body.append(
                        f"- …（另有 {folded_cnt} 条暂存便签已折叠以控制桌面体积，详见 `{os.path.join(abs_root, '暂存')}`）"
                    )
                elif folded_mode == "short":
                    body.append(f"- …（另有 {folded_cnt} 条暂存便签已折叠）")
                else:
                    body.append(f"- …（+{folded_cnt} 折叠）")

        if scratch_errors and (err_cap > 0 or err_summary_mode != "none"):
            if header_mode == "full":
                body.append("")
            for err in scratch_errors[:err_cap]:
                clean_e = sanitize_single_line(err)
                clipped_e = _clip_utf8(clean_e, 140)
                suffix = "…" if clipped_e != clean_e else ""
                body.append(f"- ⚠️ {clipped_e}{suffix}")
            rem_errs = len(scratch_errors) - err_cap
            if rem_errs > 0 and err_summary_mode != "none":
                if err_summary_mode == "full" and err_cap > 0:
                    body.append(f"- ⚠️ …（另有 {rem_errs} 条暂存告警已折叠，共 {len(scratch_errors)} 条）")
                elif err_summary_mode == "full":
                    body.append(f"- ⚠️ 共 {len(scratch_errors)} 条暂存告警（详见 `暂存/`）")
                else:
                    body.append(f"- ⚠️ 共 {len(scratch_errors)} 条暂存告警")

        body.append(HOT_BUFFER_END)
        return "\n".join(body) + "\n"

    all_item_lines = [_fmt_item(it) for it in items]
    if max_items is not None:
        cap = max(0, int(max_items))
        kept = all_item_lines[-cap:] if cap > 0 else []
    else:
        kept = list(all_item_lines)
    folded = len(all_item_lines) - len(kept)
    err_cap = min(5, len(scratch_errors))
    err_summary_mode = "full"
    folded_mode = "full"
    header_mode = "full"
    empty_placeholder = True

    def _cur() -> str:
        return _compose(kept, folded, err_cap, err_summary_mode, folded_mode, header_mode, empty_placeholder)

    def _over(txt: str) -> bool:
        return budget is not None and len(txt.encode("utf-8")) > budget

    rendered = _cur()
    if budget is None or not _over(rendered):
        return rendered

    # 1. 优先折叠更早便签（保留最新 1 条 + 告警）
    while len(kept) > 1 and _over(rendered):
        kept.pop(0)
        folded += 1
        rendered = _cur()

    # 2. 若仍超限，收缩并折叠 scratch_errors，防止错误风暴挤占最新便签或撑爆预算
    while err_cap > 0 and _over(rendered):
        err_cap -= 1
        rendered = _cur()
    for next_es in ("short", "none"):
        if _over(rendered) and scratch_errors:
            err_summary_mode = next_es
            rendered = _cur()

    # 3. 仅剩最新 1 条仍超限（如超长 TMPDIR 路径或预览）：先缩短折叠说明，再裁剪单条预览/路径，万不得已才弹出
    if len(kept) == 1 and _over(rendered):
        if folded > 0:
            folded_mode = "short"
            rendered = _cur()
        if _over(rendered):
            newest_item = items[-1]
            for prev_lim, comp_path in ((160, False), (80, False), (24, False), (160, True), (60, True), (24, True)):
                kept[0] = _fmt_item(newest_item, preview_bytes=prev_lim, compact_path=comp_path)
                rendered = _cur()
                if not _over(rendered):
                    break
        if _over(rendered):
            kept.pop(0)
            folded += 1
            rendered = _cur()

    # 4. 极小预算下依次降级折叠提示、标题、占位行并做 UTF-8 硬兜底
    if not kept and _over(rendered):
        for fm in ("short", "tiny", "none"):
            if _over(rendered):
                folded_mode = fm
                rendered = _cur()
        for hm in ("short", "markers"):
            if _over(rendered):
                header_mode = hm
                rendered = _cur()
        if _over(rendered) and not items:
            empty_placeholder = False
            rendered = _cur()
        if _over(rendered):
            rendered = _clip_utf8(rendered, budget)

    return rendered


def _strip_stray_end_markers(lines: List[str]) -> str:
    """移除代码围栏外游离的 HOT_BUFFER_END 标记，保留围栏示例与原始行尾。"""
    out: List[str] = []
    fc: Optional[str] = None
    fl = 0
    for raw_ln in lines:
        _, in_fence, fc, fl, _, _ = _step_fence_or_comment(raw_ln, fc, fl, False, strip_comments=False)
        if not in_fence and raw_ln.strip(" \t\r\n") == HOT_BUFFER_END:
            continue
        out.append(raw_ln)
    return "".join(out)


def _join_prefix_and_tail(prefix: str, new_tail: str, use_crlf: bool) -> str:
    if not new_tail:
        return prefix
    if not prefix:
        return new_tail
    nl = "\r\n" if use_crlf else "\n"
    if prefix.endswith(("\n\n", "\r\n\r\n")):
        return prefix + new_tail
    if prefix.endswith(("\n", "\r\n")):
        return prefix + nl + new_tail
    return prefix + nl + nl + new_tail


_ORPHAN_HOT_ITEM_RE = re.compile(
    r"^- \*\*(?:\d{4}-\d{2}-\d{2}[^*]*|刚刚)\*\*\s+\[[^\]\n]*·[^\]\n]*\](?:[^：\n]*：|\s+→)"
)


def replace_hot_buffer_tail(existing_doc: str, new_tail: str) -> str:
    """只按真实 Markdown 换行（CR/LF）并跳过围栏代码块定位热区起止标记：
    - 免疫 U+2028/U+2029 伪造与前文代码块里的示例标记；
    - 当 HOT_BUFFER_START 丢失时，按 `# 四、 今日实时暂存热区` 或游离 `HOT_BUFFER_END` 自动定位替换并清除重复标记，实现自愈。"""
    lines = split_markdown_lines_keepends(existing_doc)
    fc: Optional[str] = None
    fl = 0
    start_idxs: List[int] = []
    end_idxs: List[int] = []
    heading_idxs: List[int] = []

    for idx, raw_ln in enumerate(lines):
        _, in_fence, fc, fl, _, opened_fence = _step_fence_or_comment(
            raw_ln, fc, fl, False, strip_comments=False
        )
        if in_fence or opened_fence:
            continue
        stripped = raw_ln.strip(" \t\r\n")
        if stripped == HOT_BUFFER_START:
            start_idxs.append(idx)
        elif stripped == HOT_BUFFER_END:
            end_idxs.append(idx)
        elif stripped.startswith("# 四、 今日实时暂存热区"):
            heading_idxs.append(idx)

    if start_idxs:
        start_idx = start_idxs[0]
        end_after = [i for i in end_idxs if i > start_idx]
        end_idx = end_after[-1] if end_after else None
        prefix = _strip_stray_end_markers(lines[:start_idx])
        suffix = "".join(lines[end_idx + 1 :]) if end_idx is not None else ""
        return prefix + new_tail + (suffix if suffix.strip() else "")

    if heading_idxs:
        h_idx = heading_idxs[0]
        end_after = [i for i in end_idxs if i >= h_idx]
        end_idx = end_after[-1] if end_after else None
        prefix = _strip_stray_end_markers(lines[:h_idx])
        suffix = "".join(lines[end_idx + 1 :]) if end_idx is not None else ""
        return prefix + new_tail + (suffix if suffix.strip() else "")

    if end_idxs:
        cut_idx = end_idxs[0]
        while cut_idx > 0:
            s = lines[cut_idx - 1].strip(" \t\r\n")
            if (
                s == ""
                or s == HOT_BUFFER_END
                or s == "（今日暂无新增临时备忘或纠偏单）"
                or s.startswith(("- ⚠️ ", "- …（另有 ", "- …（+"))
                or bool(_ORPHAN_HOT_ITEM_RE.match(s))
            ):
                cut_idx -= 1
            else:
                break
        prefix = _strip_stray_end_markers(lines[:cut_idx])
        suffix = "".join(lines[end_idxs[-1] + 1 :])
        combined = _join_prefix_and_tail(prefix, new_tail, "\r\n" in existing_doc) if new_tail else prefix
        return combined + (suffix if suffix.strip() else "")

    if not new_tail:
        return existing_doc
    return _join_prefix_and_tail(existing_doc, new_tail, "\r\n" in existing_doc)


def apply_hot_buffer_tail_within_budget(
    root: str,
    existing_doc: str,
    max_bytes: int,
    fallback_doc: str = "",
) -> Tuple[str, Optional[str]]:
    """按 boot_max_bytes 硬上限刷新热区尾部；若旧版静态前缀本身超限，则回退/截断并保留热区与告警。"""
    probe = replace_hot_buffer_tail(existing_doc, "")
    prefix_bytes = len(probe.encode("utf-8"))
    rem = max(0, max_bytes - prefix_bytes)
    new_tail = render_hot_buffer_block(root, max_bytes=rem)
    updated = replace_hot_buffer_tail(existing_doc, new_tail)
    if len(updated.encode("utf-8")) <= max_bytes:
        return updated, None

    if prefix_bytes <= max_bytes:
        delta = len(updated.encode("utf-8")) - max_bytes
        rem2 = max(0, rem - delta)
        new_tail2 = render_hot_buffer_block(root, max_bytes=rem2)
        updated2 = replace_hot_buffer_tail(existing_doc, new_tail2)
        if len(updated2.encode("utf-8")) <= max_bytes:
            return updated2, None

    if fallback_doc and len(fallback_doc.encode("utf-8")) <= max_bytes:
        return fallback_doc, f"旧版开机页前缀超出 {max_bytes}B 预算（原 {prefix_bytes}B），已自动切换为受控精简版"

    notice = "\n\n…（旧版前缀超限已截断以严守 6KB 预算，建议运行 build-index.py 重建）\n\n"
    reserve = min(HOT_MIN_RESERVE, max(0, max_bytes // 2))
    prefix_budget = max(0, max_bytes - reserve - len(notice.encode("utf-8")))
    kept_lines: List[str] = []
    used = 0
    for ln in probe.split("\n"):
        lb = len((ln + "\n").encode("utf-8"))
        if used + lb > prefix_budget:
            break
        kept_lines.append(ln)
        used += lb
    trimmed_prefix = "\n".join(kept_lines).rstrip("\r\n")
    if trimmed_prefix:
        trimmed_prefix += notice
    else:
        trimmed_prefix = _clip_utf8(notice.lstrip("\n"), max(0, max_bytes - reserve))
    rem_hot = max(0, max_bytes - len(trimmed_prefix.encode("utf-8")))
    result = trimmed_prefix + render_hot_buffer_block(root, max_bytes=rem_hot)
    if len(result.encode("utf-8")) > max_bytes:
        adj_hot = max(0, max_bytes - len(trimmed_prefix.encode("utf-8")))
        result = _clip_utf8(trimmed_prefix, max(0, max_bytes - adj_hot)) + render_hot_buffer_block(
            root, max_bytes=adj_hot
        )
        if len(result.encode("utf-8")) > max_bytes:
            result = _clip_utf8(result, max_bytes)
    return result, f"旧版开机页前缀超出 {max_bytes}B 预算（原 {prefix_bytes}B），已自动截断并保留热区"


def _query_registered_orca_bot_ids(cfg: Optional[Dict[str, Any]] = None) -> Optional[Set[str]]:
    """查询 Orca 运行时注册表中的活跃 Bot ID 集合；若 CLI 不可用或失败返回 None。"""
    orca_bin = find_orca_bin(cfg)
    if not os.path.isfile(orca_bin):
        return None
    try:
        import subprocess as _sp
        proc = _sp.run([orca_bin, "bot", "list", "--json"], capture_output=True, text=True, timeout=2.5)
        if proc.returncode == 0:
            payload = json.loads(proc.stdout)
            if payload.get("ok") is True:
                bots = (payload.get("result") or {}).get("bots") or []
                return {str(b.get("id")).strip() for b in bots if isinstance(b, dict) and b.get("id")}
    except Exception:
        pass
    return None


def _is_legacy_lib_pointer_line(line: str) -> bool:
    s = line.strip()
    if LIB_POINTER_MARKER in s:
        return True
    if "memory/shared_boot.md" in s and any(
        kw in s for kw in ("个人上下文库", "AI/规则/", "AI/_boot.md", "personal-context")
    ):
        return True
    if s.startswith("- 共享个人上下文库位于 ") and "memory/shared_boot.md" in s:
        return True
    if s.startswith("- 个人上下文库专属归档 Bot（库根目录 ") and "memory/shared_boot.md" in s:
        return True
    if s.startswith("- 跨业务线系统演化管家 Bot（库根目录 ") and "memory/shared_boot.md" in s:
        return True
    return False


def sync_orca_boot_with_errors(
    root: str,
    cfg: Dict[str, Any],
    boot_content_by_scope: Optional[Dict[str, str]] = None,
    tail_only: bool = False,
) -> Tuple[List[str], List[str]]:
    """逐 Bot 严格隔离同步：
    1. 校验目标库路径真实存在，绝不写入死路径；
    2. 指向真实 `~/.orca/bots` 时，强制比对权威生产库根路径（绝不相对 __file__ 自指），且 CLI 失败绝不盲扫孤儿目录；
    3. `MEMORY.md` 入口指针采用 `<!-- AI_CONTEXT_LIB_POINTER -->` 整行替换，路径迁移可自动修复。
    """
    synced: List[str] = []
    errors: List[str] = []
    def _guard_abort(msg: str) -> Tuple[List[str], List[str]]:
        errors.append(msg)
        print(f"[common] ⛔ {msg}", file=sys.stderr)
        return synced, errors

    def _read_bot_file_or_err(fp: str, bot_name: str, label: str, default_val: Optional[str] = None) -> Tuple[Optional[str], bool]:
        if os.path.islink(fp):
            raise OSError(f"`{fp}` 为软链接，拒绝读取或覆盖")
        if not os.path.lexists(fp):
            return default_val, False
        try:
            return safe_read_regular_utf8(fp), False
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"Orca Bot `{bot_name}` 的 `{label}` 读取/解码失败，已保留原件未覆盖：{exc}")
            return None, True

    bots_dir = str(cfg.get("orca_bots_dir") or "").strip()
    if not bots_dir:
        return synced, errors
    clean_bots_dir = os.path.abspath(os.path.expanduser(bots_dir))
    if os.path.islink(clean_bots_dir):
        return _guard_abort(f"安全守卫：Orca Bots 目录为软链接，拒绝同步：`{bots_dir}`")
    if not os.path.isdir(clean_bots_dir):
        if bool(cfg.get("orca_sync_enabled", False)):
            errors.append(f"Orca Bots 目录不存在，跳过同步：`{bots_dir}`")
        return synced, errors

    abs_lib = os.path.abspath(root)
    if os.path.islink(abs_lib):
        return _guard_abort(f"安全守卫：库根目录为软链接，拒绝同步至 Orca：`{root}`")
    if not os.path.isdir(abs_lib):
        errors.append(f"目标库路径不存在，已拒绝向 Orca Bot 写入死路径：`{abs_lib}`")
        return synced, errors

    raw_allow = cfg.get("allow_non_prod_orca_sync")
    allow_non_prod = isinstance(raw_allow, bool) and raw_allow is True
    if raw_allow is not None and not isinstance(raw_allow, bool):
        warn_msg = f"安全告警：配置项 `allow_non_prod_orca_sync` 必须为严格布尔值（当前 {raw_allow!r}），已按 False 处理"
        errors.append(warn_msg)
        print(f"[common] ⚠️ {warn_msg}", file=sys.stderr)

    is_prod_orca_dir = is_prod_orca_bots_dir(clean_bots_dir)
    is_prod_lib = is_prod_library_root(abs_lib)

    # 防测试副本/worktree 拷贝击穿护栏污染真实 ~/.orca/bots（严禁 AI_PROD_ROOT 伪造放行真实 ~/.orca/bots）
    if is_prod_orca_dir and not is_prod_lib and not allow_non_prod:
        return _guard_abort(f"安全守卫：非生产库 `{abs_lib}` 禁止同步至生产 Orca 目录 `{clean_bots_dir}`（已拒绝非生产写入）")

    # 仅在隔离测试显式成对提供 AI_PROD_ROOT + AI_PROD_BOTS_DIR 时验证同构双路径守卫
    env_prod_bots = os.environ.get("AI_PROD_BOTS_DIR", "").strip()
    env_prod_root = os.environ.get("AI_PROD_ROOT", "").strip()
    if env_prod_bots and env_prod_root and is_same_dir_nofollow(clean_bots_dir, env_prod_bots):
        if not is_same_dir_nofollow(abs_lib, env_prod_root) and not allow_non_prod:
            return _guard_abort(f"安全守卫：非生产库 `{abs_lib}` 禁止同步至受保护 Orca 目录 `{clean_bots_dir}`（已拒绝非生产写入）")

    boot_path = os.path.join(root, "_boot.md")
    default_boot = ""
    if os.path.islink(boot_path):
        errors.append(f"安全告警：源 `_boot.md` 为软链接，已中止 Orca 同步：`{boot_path}`")
        return synced, errors
    if os.path.isfile(boot_path):
        try:
            default_boot = safe_read_regular_utf8(boot_path)
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"读取源 `_boot.md` 失败，已中止 Orca 同步：{exc}")
            return synced, errors
    if not default_boot and not boot_content_by_scope and not tail_only:
        return synced, errors

    boot_max_bytes, _ = parse_int_in_range(cfg, "boot_max_bytes", 6144, 1024, 65536)
    archiver_pointer_line = (
        f"- 个人上下文库专属归档 Bot（库根目录 {abs_lib}，开机速览见 memory/shared_boot.md，"
        f"归档与构建准则见 {os.path.join(abs_lib, '规则/写入.md')}）。 {LIB_POINTER_MARKER}"
    )
    steward_pointer_line = (
        f"- 跨业务线系统演化管家 Bot（库根目录 {abs_lib}，开机速览见 memory/shared_boot.md，"
        f"巡检与提案准则见 {os.path.join(abs_lib, '规则/管家.md')}；绝不直接改动记录/解读，改 SOUL 须先提案确认）。 {LIB_POINTER_MARKER}"
    )
    archiver_names = ARCHIVER_BOT_NAMES
    steward_names = STEWARD_BOT_NAMES

    active_bot_ids = _query_registered_orca_bot_ids() if is_prod_orca_dir else None
    if is_prod_orca_dir and active_bot_ids is None:
        errors.append("Orca CLI 查询在册 Bot 列表失败/超时，已中止生产 `~/.orca/bots` 同步以防写入孤儿目录")
        return synced, errors
    if is_prod_orca_dir and active_bot_ids is not None and len(active_bot_ids) == 0:
        errors.append("Orca 在册 Bot 列表为空，跳过同步")
        return synced, errors

    try:
        bot_names = sorted(os.listdir(clean_bots_dir))
    except OSError as exc:
        errors.append(f"遍历 Orca Bots 目录失败：{exc}")
        return synced, errors

    for bot_name in bot_names:
        bot_home = os.path.join(clean_bots_dir, bot_name)
        if bot_name.startswith(".") or bot_name.startswith("_"):
            continue
        if os.path.islink(bot_home):
            errors.append(f"安全告警：Orca Bot 目录 `{bot_name}` 为软链接，已跳过同步")
            continue
        if not os.path.isdir(bot_home):
            continue
        bot_json_path = os.path.join(bot_home, "bot.json")
        if os.path.islink(bot_json_path):
            errors.append(f"安全告警：Orca Bot `{bot_name}` 的 `bot.json` 为软链接，已跳过同步")
            continue
        if not os.path.isfile(bot_json_path):
            continue

        bmeta = safe_read_json_dict(bot_json_path) or {}
        if active_bot_ids is not None:
            bid = str(bmeta.get("id") or "").strip()
            if not bid or bid not in active_bot_ids:
                continue

        disp_name = str(bmeta.get("name") or "").strip()
        bot_failed = False
        try:
            mem_subdir = os.path.join(bot_home, "memory")
            if os.path.lexists(mem_subdir) and (os.path.islink(mem_subdir) or not os.path.isdir(mem_subdir)):
                raise OSError(f"`{mem_subdir}` 不是有效目录（可能为普通文件或软链）")
            os.makedirs(mem_subdir, exist_ok=True)
            shared_boot_path = os.path.join(mem_subdir, "shared_boot.md")
            scoped_boot = (
                (boot_content_by_scope or {}).get(bot_name)
                or (boot_content_by_scope or {}).get(disp_name)
                or default_boot
            )

            cur_bot_boot, sb_err = _read_bot_file_or_err(shared_boot_path, bot_name, "shared_boot.md")
            if sb_err:
                bot_failed = True
            elif cur_bot_boot is not None:
                if tail_only:
                    content, trunc_warn = apply_hot_buffer_tail_within_budget(
                        root, cur_bot_boot, boot_max_bytes, fallback_doc=scoped_boot
                    )
                    if trunc_warn:
                        wmsg = f"Orca Bot `{bot_name}` {trunc_warn}"
                        errors.append(wmsg)
                        print(f"[common] ⚠️ {wmsg}", file=sys.stderr)
                else:
                    content = scoped_boot
                if content:
                    atomic_write_text(shared_boot_path, content)
            elif scoped_boot:
                if len(scoped_boot.encode("utf-8")) > boot_max_bytes:
                    scoped_boot, trunc_warn = apply_hot_buffer_tail_within_budget(root, scoped_boot, boot_max_bytes)
                    if trunc_warn:
                        errors.append(f"Orca Bot `{bot_name}` {trunc_warn}")
                atomic_write_text(shared_boot_path, scoped_boot)

            mem_md = os.path.join(bot_home, "MEMORY.md")
            existing, mm_err = _read_bot_file_or_err(mem_md, bot_name, "MEMORY.md", default_val="")
            if mm_err:
                bot_failed = True

            if existing is not None:
                bname_low = bot_name.strip().lower()
                disp_low = disp_name.lower()
                is_archiver = (bname_low in archiver_names) or (disp_low in archiver_names)
                is_steward = (bname_low in steward_names) or (disp_low in steward_names)
                soul_md = os.path.join(bot_home, "SOUL.md")
                if not is_archiver and not is_steward and os.path.islink(soul_md):
                    errors.append(f"安全告警：Orca Bot `{bot_name}` 的 `SOUL.md` 为软链接，已跳过读取")
                elif not is_archiver and not is_steward and os.path.isfile(soul_md):
                    try:
                        soul_txt = safe_read_regular_utf8(soul_md)
                        if "写入.md" in soul_txt:
                            is_archiver = True
                        elif "管家.md" in soul_txt:
                            is_steward = True
                    except Exception:
                        pass
                if is_archiver:
                    eff_pointer = archiver_pointer_line
                elif is_steward:
                    eff_pointer = steward_pointer_line
                else:
                    safe_bot_arg = sanitize_single_line(disp_name or bot_name).replace('"', "") or "<Bot名>"
                    eff_pointer = (
                        f"- 共享个人上下文库位于 {abs_lib}（协作准则见 {os.path.join(abs_lib, '规则/对话.md')}）："
                        f"① 新会话首次处理事务先读 `memory/shared_boot.md`（或 `{os.path.join(abs_lib, '_boot.md')}`）；"
                        f"② 涉及用户偏好、规矩或跨线近况，动手前先调 `python3 {os.path.join(abs_lib, '工具/search.py')} \"关键词\" --root {abs_lib}`；"
                        f"③ 直接听到用户本人确认/拍板/纠偏时立即记白板 `python3 {os.path.join(abs_lib, '工具/note.py')} \"原话或决定\" --bot \"{safe_bot_arg}\" --dedupe --root {abs_lib}`，"
                        f"勿仅记入本私有 MEMORY.md。 {LIB_POINTER_MARKER}"
                    )

                raw_lines = existing.replace("\r\n", "\n").split("\n")
                kept_lines: List[str] = []
                replaced = False
                for ln in raw_lines:
                    if _is_legacy_lib_pointer_line(ln):
                        if not replaced:
                            kept_lines.append(eff_pointer)
                            replaced = True
                    else:
                        kept_lines.append(ln)

                if not replaced:
                    base = "\n".join(kept_lines).rstrip("\n")
                    if not base.strip():
                        base = "# Memory\n\nOne line per fact, newest first. Longer notes go in memory/<topic>.md."
                    new_mem = base + "\n" + eff_pointer + "\n"
                else:
                    new_mem = "\n".join(kept_lines).rstrip("\n") + "\n"

                if new_mem != existing:
                    atomic_write_text(mem_md, new_mem)
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"Orca Bot `{bot_name}` 同步失败：{exc}")
            bot_failed = True

        if not bot_failed:
            synced.append(f"{bot_name}({disp_name})" if disp_name and disp_name != bot_name else bot_name)

    return synced, errors
