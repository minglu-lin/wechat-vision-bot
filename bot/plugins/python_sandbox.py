#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kernel-Isolated Python Compute & Custom Data Visualization Sandbox (`run_python_sandbox`).

Defense-in-Depth Architecture for Public/Group Chat Safety:
1. AST Static Gate: Blocks process/network/FFI/introspection imports and dunder escapes
   before spawning any child interpreter.
2. Linux Bubblewrap (`bwrap --unshare-all`) Kernel Sandbox: On Linux, runs inside an
   unprivileged mount/PID/IPC/network-isolated container (`--unshare-all`) where the bot
   directory, `config.json`, SSH keys, and all network interfaces do not exist.
3. Resource Caps: Enforces 8s CPU rlimit, 10s wall-clock timeout, NPROC fork-bomb cap,
   single-threaded BLAS, and 6,000-char stdout cap.
4. Auto CJK Charting: Pre-configures `Noto Sans CJK` / `Microsoft YaHei` for `matplotlib`
   and automatically exports any drawn figure to PNG and sends it into WeChat group chat.
"""

import ast
import json
import os
from pathlib import Path
import secrets
import shutil
import site
import subprocess
import sys
import tempfile
from typing import List, Optional, Tuple
from PIL import Image

from .base import BasePlugin
from .image_tools import get_image_sender
from .runtime import private_dir

FORBIDDEN_MODULES = {
    "asyncio", "bdb", "builtins", "cffi", "code", "codeop", "compileall",
    "concurrent", "ctypes", " curses", " curses", "dbm", " ensurepip",
    "fcntl", "ftplib", "gc", "glob", "grp", "http", "imaplib", "importlib",
    "inspect", " linecache", "marshal", "mmap", "multiprocessing", "netrc",
    "os", "pathlib", "pdb", "pickle", "pipes", "pkgutil", "platform",
    "playwright", "poplib", "posix", "pty", "pwd", "pydoc", "resource",
    "runpy", "select", "selectors", "shelve", "shlex", "shutil", "signal",
    "site", "smtplib", "socket", "socketserver", "sqlite3", "ssl",
    "subprocess", "sys", "sysconfig", "syslog", "tarfile", "tempfile",
    "termios", "threading", "tkinter", " tokenize", "trace", "traceback",
    "tty", "urllib", "uu", "venv", " warnings", "webbrowser", "winreg",
    "winsound", "wsgiref", "Xlib", "xmlrpc", "zipapp", "zipfile", "zipimport",
}
FORBIDDEN_MODULES = {m.strip() for m in FORBIDDEN_MODULES}

FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "open", "input", "breakpoint", "help", "globals", "locals", "vars", "getattr", "setattr", "delattr"}
FORBIDDEN_ATTRS = {
    "__subclasses__", "__bases__", "__mro__", "__globals__", "__builtins__",
    "__code__", "__closure__", "__loader__", "__spec__", "__dict__", "__class__",
    "system", "popen", "spawn", "fork", "kill", "environ",
}


def audit_python_code(code: str) -> Optional[str]:
    """Static AST security check. Returns error reason string if unsafe, else None."""
    if not code or not isinstance(code, str) or not code.strip():
        return "代码为空"
    if len(code) > 16000:
        return "代码长度超过上限（16,000 字符）"
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as se:
        return f"Python 语法错误 (第 {se.lineno} 行): {se.msg}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = (alias.name or "").split(".")[0]
                if root_mod in FORBIDDEN_MODULES:
                    return f"沙盒安全策略禁止导入模块: {root_mod}"
        elif isinstance(node, ast.ImportFrom):
            root_mod = (node.module or "").split(".")[0]
            if node.level and not root_mod:
                return "沙盒禁止相对导入"
            if root_mod in FORBIDDEN_MODULES:
                return f"沙盒安全策略禁止从模块导入: {root_mod}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                return f"沙盒安全策略禁止调用内置函数: {node.func.id}()"
        elif isinstance(node, ast.Attribute):
            attr = str(node.attr or "")
            if attr in FORBIDDEN_ATTRS or (attr.startswith("__") and attr.endswith("__")):
                return f"沙盒安全策略禁止访问受限属性: {attr}"
        elif isinstance(node, ast.Name):
            if node.id in ("__builtins__", "__loader__", "__spec__"):
                return f"沙盒安全策略禁止访问内置标识: {node.id}"
    return None


def _build_sandbox_command(work_dir: str, runner_script: str) -> Tuple[List[str], str]:
    """Build Linux `bwrap --unshare-all` isolated command if available, else local Python subprocess."""
    bwrap = shutil.which("bwrap") if sys.platform.startswith("linux") else None
    if not bwrap or os.environ.get("BOT_NO_BWRAP") == "1":
        return [sys.executable, "-B", "-I", runner_script], "subprocess_ast"

    cmd = [
        bwrap,
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/lib64", "/lib64",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/bin", "/bin",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--bind", work_dir, "/work",
        "--unshare-all",
        "--die-with-parent",
        "--chdir", "/work",
    ]
    if os.path.isdir("/etc/fonts"):
        cmd.extend(["--ro-bind", "/etc/fonts", "/etc/fonts"])
    # Mount read-only user site-packages ONLY (never user home or bot directory!)
    try:
        user_site = site.getusersitepackages()
        if user_site and os.path.isdir(user_site):
            cmd.extend(["--ro-bind", user_site, user_site])
    except Exception:
        pass
    if sys.executable and not sys.executable.startswith("/usr/"):
        exe_prefix = str(Path(sys.executable).resolve().parents[1])
        if os.path.isdir(exe_prefix) and "/wechat_bot" not in exe_prefix:
            cmd.extend(["--ro-bind", exe_prefix, exe_prefix])

    py_bin = sys.executable if (sys.executable and sys.executable.startswith("/usr/")) else "/usr/bin/python3"
    cmd.extend([py_bin, "-B", "/work/_runner.py"])
    return cmd, "bwrap_unshare_all"


RUNNER_TEMPLATE = r'''# -*- coding: utf-8 -*-
import io
import json
import math
import os
import sys

if sys.platform.startswith("linux"):
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
        resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 1024 * 1024, 10 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NPROC, (32, 32))
    except Exception:
        pass

os.environ["MPLBACKEND"] = "Agg"
os.environ["MPLCONFIGDIR"] = "/tmp/mpl" if os.path.isdir("/tmp") else os.getcwd()
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"

WORK_DIR = os.path.dirname(os.path.abspath(__file__))
CHART_PATH = os.path.join(WORK_DIR, "chart.png")

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    matplotlib.rcParams["font.sans-serif"] = [
        "Noto Sans CJK SC", "Noto Sans CJK JP", "WenQuanYi Zen Hei",
        "Microsoft YaHei", "SimHei", "PingFang SC", "DejaVu Sans",
    ]
    matplotlib.rcParams["axes.unicode_minus"] = False
    matplotlib.rcParams["figure.dpi"] = 150
except Exception:
    plt = None

with open(os.path.join(WORK_DIR, "_user_code.py"), "r", encoding="utf-8") as f:
    user_code = f.read()

SAFE_MODULES = {
    "math", "cmath", "statistics", "random", "decimal", "fractions",
    "datetime", "time", "calendar", "collections", "itertools", "functools",
    "operator", "re", "json", "csv", "string", "textwrap", "hashlib", "base64",
    "bisect", "heapq", "dataclasses", "typing", "numbers",
    "numpy", "pandas", "scipy", "sympy", "matplotlib", "PIL",
}
_orig_import = __import__


def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = (name or "").split(".")[0]
    if level != 0 or root not in SAFE_MODULES:
        raise ImportError(f"Module '{name}' is not permitted in sandbox")
    return _orig_import(name, globals, locals, fromlist, level)


safe_builtins = {
    "__import__": _guarded_import,
    "abs": abs, "all": all, "any": any, "ascii": ascii, "bin": bin, "bool": bool,
    "bytes": bytes, "bytearray": bytearray, "callable": callable, "chr": chr,
    "complex": complex, "dict": dict, "divmod": divmod, "enumerate": enumerate,
    "filter": filter, "float": float, "format": format, "frozenset": frozenset,
    "hash": hash, "hex": hex, "int": int, "isinstance": isinstance,
    "issubclass": issubclass, "iter": iter, "len": len, "list": list,
    "map": map, "max": max, "min": min, "next": next, "object": object,
    "oct": oct, "ord": ord, "pow": pow, "print": print, "range": range,
    "repr": repr, "reversed": reversed, "round": round, "set": set,
    "slice": slice, "sorted": sorted, "str": str, "sum": sum, "tuple": tuple,
    "type": type, "zip": zip,
    "Exception": Exception, "ValueError": ValueError, "TypeError": TypeError,
    "KeyError": KeyError, "IndexError": IndexError, "ZeroDivisionError": ZeroDivisionError,
    "RuntimeError": RuntimeError, "ArithmeticError": ArithmeticError, "StopIteration": StopIteration,
}

sandbox_globals = {
    "__builtins__": safe_builtins,
    "__name__": "__main__",
    "CHART_PATH": CHART_PATH,
    "math": math,
}

out_buf = io.StringIO()
orig_stdout = sys.stdout
err_text = ""
try:
    sys.stdout = out_buf
    compiled = compile(user_code, "<sandbox>", "exec")
    exec(compiled, sandbox_globals, sandbox_globals)
    if plt is not None and plt.get_fignums() and not os.path.isfile(CHART_PATH):
        existing_pngs = [fn for fn in os.listdir(WORK_DIR) if fn.lower().endswith(".png")]
        if not existing_pngs:
            plt.savefig(CHART_PATH, dpi=160, bbox_inches="tight", facecolor="white")
        plt.close("all")
except Exception as exc:
    err_text = f"{type(exc).__name__}: {exc}"
finally:
    sys.stdout = orig_stdout

png_file = ""
if os.path.isfile(CHART_PATH):
    png_file = "chart.png"
else:
    for fn in sorted(os.listdir(WORK_DIR)):
        if fn.lower().endswith(".png"):
            png_file = fn
            break

result = {
    "ok": not bool(err_text),
    "stdout": out_buf.getvalue()[:6000],
    "error": err_text[:600],
    "png_file": png_file,
}
with open(os.path.join(WORK_DIR, "_result.json"), "w", encoding="utf-8") as rf:
    json.dump(result, rf, ensure_ascii=False)
'''


class PythonSandboxPlugin(BasePlugin):
    name = "run_python_sandbox"
    description = (
        "云端无网隔离 Python 计算与万能数据制图沙盒：在安全隔离沙盒中执行 Python 3 代码"
        "（支持 math/statistics/datetime/decimal/numpy/pandas/sympy/matplotlib），"
        "用于复杂财务/房贷IRR/复利测算/概率统计模拟/表格清洗排序，或绘制任意自定义图表"
        "（柱状图、饼图、散点图、函数曲线、多维对比图，已自动配置中文字体并可将生成的图表直接发送到微信群）！"
        "注意：股价与标准宏观 K 线请继续用 generate_financial_chart；其他一切复杂计算与自定义图表请用本工具。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "要执行的完整 Python 3 代码。用 print() 输出关键计算结论；"
                    "若需绘图直接使用 matplotlib.pyplot (如 import matplotlib.pyplot as plt)，"
                    "绘制完成后可保存到 CHART_PATH 或保持当前 figure，系统会自动导出高清 PNG 发送至微信群。"
                ),
            },
            "send_chart": {
                "type": "boolean",
                "description": "若代码生成了图表，是否自动将该图表发送到当前微信群（默认 true）",
            },
        },
        "required": ["code"],
    }

    def execute(self, code: str = "", send_chart: bool = True, **kwargs) -> dict:
        violation = audit_python_code(code)
        if violation:
            return {"ok": False, "error": violation}

        keep_env = ("SystemRoot", "SYSTEMROOT", "PATH", "LANG", "LC_ALL", "TEMP", "TMP", "PYTHONPATH")
        clean_env = {k: os.environ[k] for k in keep_env if k in os.environ}
        clean_env["PYTHONIOENCODING"] = "utf-8"
        if sys.platform.startswith("linux"):
            clean_env["HOME"] = "/tmp"
            try:
                user_site = site.getusersitepackages()
                if user_site and os.path.isdir(user_site):
                    prev_pp = clean_env.get("PYTHONPATH", "")
                    clean_env["PYTHONPATH"] = f"{user_site}:{prev_pp}" if prev_pp else user_site
            except Exception:
                pass

        with tempfile.TemporaryDirectory(prefix="py_sbx_") as work_dir:
            if os.name == "posix":
                os.chmod(work_dir, 0o700)
            runner_path = os.path.join(work_dir, "_runner.py")
            code_path = os.path.join(work_dir, "_user_code.py")
            res_path = os.path.join(work_dir, "_result.json")

            Path(runner_path).write_text(RUNNER_TEMPLATE, encoding="utf-8")
            Path(code_path).write_text(code, encoding="utf-8")

            cmd, mode = _build_sandbox_command(work_dir, runner_path)
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=work_dir,
                    env=clean_env,
                    capture_output=True,
                    timeout=11,
                    stdin=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "Python 沙盒执行超时（上限 10 秒）", "sandbox": mode}
            except Exception as exc:
                return {"ok": False, "error": f"启动沙盒失败: {exc}", "sandbox": mode}

            if not os.path.isfile(res_path):
                stderr_s = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
                return {
                    "ok": False,
                    "error": f"沙盒运行异常退出 (code={proc.returncode}): {stderr_s or '资源超限或被终止'}",
                    "sandbox": mode,
                }

            payload = json.loads(Path(res_path).read_text(encoding="utf-8"))
            stdout_text = str(payload.get("stdout") or "").strip()
            err_text = str(payload.get("error") or "").strip()
            png_name = str(payload.get("png_file") or "").strip()

            out_result = {
                "ok": bool(payload.get("ok")),
                "sandbox": mode,
                "stdout": stdout_text,
            }
            if err_text:
                out_result["error"] = err_text

            if png_name and send_chart:
                cand_png = (Path(work_dir) / os.path.basename(png_name)).resolve()
                if cand_png.is_file() and Path(work_dir).resolve() in cand_png.parents:
                    try:
                        with Image.open(cand_png) as im:
                            w, h = im.size
                        if 48 <= w <= 8192 and 48 <= h <= 8192 and cand_png.stat().st_size <= 8 * 1024 * 1024:
                            dest_dir = private_dir("outgoing")
                            dest_path = os.path.join(dest_dir, f"sandbox_chart_{secrets.token_hex(6)}.png")
                            shutil.copyfile(str(cand_png), dest_path)
                            sender_fn = get_image_sender()
                            if sender_fn:
                                s_res = sender_fn(dest_path)
                                sent_ok = bool(s_res[0] if isinstance(s_res, tuple) else s_res)
                                out_result["image_sent_to_wechat"] = sent_ok
                                out_result["status"] = "success" if sent_ok else "unconfirmed"
                            else:
                                out_result["chart_generated"] = True
                    except Exception as ie:
                        out_result["chart_error"] = f"图表校验失败: {ie}"

            if not out_result["ok"]:
                return out_result
            if not stdout_text and not out_result.get("image_sent_to_wechat") and not out_result.get("chart_generated"):
                out_result["note"] = "代码已执行完毕，但未产生 print 输出或图表；若需查看计算值请加 print()。"
            return out_result
