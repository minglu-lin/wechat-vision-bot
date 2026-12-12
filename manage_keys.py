#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Serper API Key Pool CLI Management Tool
Usage:
    python3 manage_keys.py list
    python3 manage_keys.py add <key1> [<key2> ...]
    python3 manage_keys.py remove <key>
    python3 manage_keys.py test
"""

import sys
import os
import json
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot"))
from plugins.serper_pool import (
    get_serper_pool_status, handle_serper_error,
    add_serper_keys,
    remove_serper_key,
    get_serper_keys,
)


def cmd_list():
    status = get_serper_pool_status()
    print("=" * 65)
    print(f"🔍 Serper API Key 后备池状态 (共 {status['total_active']} 个可用 Key)")
    print("=" * 65)
    if not status["active_keys"]:
        print("❌ 当前无可用 Key！")
    for item in status["active_keys"]:
        pri_str = "【当前主力 (优先调用)】" if item["is_primary"] else f"【后备 #{item['index']}】"
        disp = item.get("masked") or item.get("id", "***")
        print(f"  [{item['index']+1}] {disp} {pri_str}")
    if status.get("exhausted_keys"):
        print("\n" + "-" * 65)
        print("🗑️ 已废弃/用尽的 Key：")
        for exh in status["exhausted_keys"]:
            print(f"  ❌ {exh.get('masked') or '***'} — 废弃时间: {exh.get('discarded_at')} (原因: {exh.get('reason')})")
    print("=" * 65)


def cmd_add(args):
    if not args:
        print("用法: python3 manage_keys.py add <key1> [<key2> ...]")
        return
    added, all_keys = add_serper_keys(args)
    print(f"✅ 成功添加 {added} 个 Key！当前后备池总数: {len(all_keys)}")
    cmd_list()


def cmd_remove(args):
    if not args:
        print("用法: python3 manage_keys.py remove <key>")
        return
    removed, all_keys = remove_serper_key(args[0])
    if removed:
        print("已移除指定密钥")
    else:
        print("未找到指定密钥")
    print(f"当前后备池总数: {len(all_keys)}")


def cmd_test():
    keys = get_serper_keys()
    print("=" * 65)
    print(f"🧪 正在测试后备池中全部 {len(keys)} 个 Key 的连通性与额度...")
    print("=" * 65)
    for idx, k in enumerate(keys):
        masked = f"{k[:6]}...{k[-4:]}" if len(k) >= 10 else "***"
        try:
            req = urllib.request.Request(
                "https://google.serper.dev/search",
                data=json.dumps({"q": "test", "num": 1}).encode("utf-8"),
                headers={"X-API-KEY": k, "Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=6) as r:
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
            if handle_serper_error(k, data.get("statusCode"), data.get("message")):
                print(f"Key #{idx+1} 暂不可用")
            else:
                organic = data.get("organic", [])
                print(f"✅ Key #{idx+1} [{masked}]: 正常在线 (返回 {len(organic)} 条搜索结果)")
        except urllib.error.HTTPError as he:
            handle_serper_error(k, he)
            print(f"Key #{idx+1} HTTP {he.code}")
        except Exception as e:
            print(f"⚠️ Key #{idx+1} [{masked}]: 请求异常 {type(e).__name__}")
    print("=" * 65)
    print("测试完成！最新 Key 池状态：")
    cmd_list()


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] in ("list", "-l", "status"):
        cmd_list()
    elif args[0] == "add":
        cmd_add(args[1:])
    elif args[0] in ("remove", "rm", "del"):
        cmd_remove(args[1:])
    elif args[0] in ("test", "check"):
        cmd_test()
    else:
        print("未知子命令。可用命令: list, add <key>, remove <key>, test")
