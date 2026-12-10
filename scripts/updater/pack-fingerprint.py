#!/usr/bin/env python3
"""计算「打包内容指纹」——凡是会影响精简包内文件的源码, 都计入哈希。

为什么需要它:
  buildid 只反映 CS2 游戏版本。打包脚本(启动脚本模板/地图清单/裁剪规则)
  改动后 buildid 不变, 但包内容已经变了 —— 只看 buildid 的幂等逻辑会把
  旧包当成"同一个包"直接复用, 修复永远进不了 Release。

输出: 单行 sha256 十六进制
用法: python3 scripts/updater/pack-fingerprint.py
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

# 相对仓库根目录。只有真正进入 Release 包的内容才纳入。
TARGETS = [
    "cs2slim.py",
    "scripts/rebuild_slim.py",
    "scripts/get-cs2slim.sh",
    "core/deploy/linux/start_server.sh",
    "core/deploy/linux/start_panel.sh",
    "core/deploy/linux/setup.sh",
    "core/deploy/windows/start_server.bat",
    "core/deploy/windows/setup.bat",
    "core/filelists/filelist_2347770.txt",
    "core/maps/graphics_settings.vpk",
    "registry/maps.json",
    "registry/features.json",
]

# 目录整体纳入（递归、按相对路径排序, 保证跨平台稳定）
TARGET_DIRS = [
    "core/deploy",
    "core/filelists",
]


def iter_files(root: Path):
    seen: set[str] = set()
    files: list[Path] = []

    for rel in TARGETS:
        p = root / rel
        if p.is_file() and rel not in seen:
            seen.add(rel)
            files.append(p)

    for rel in TARGET_DIRS:
        d = root / rel
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not p.is_file():
                continue
            r = p.relative_to(root).as_posix()
            if r not in seen:
                seen.add(r)
                files.append(p)

    # 按相对路径排序, 确保哈希与文件系统遍历顺序无关
    files.sort(key=lambda p: p.relative_to(root).as_posix())
    return files


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    h = hashlib.sha256()
    n = 0
    for p in iter_files(root):
        rel = p.relative_to(root).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(p.read_bytes()).digest())
        n += 1
    if n == 0:
        print("ERROR: 未找到任何打包源文件, 指纹不可信", file=sys.stderr)
        return 1
    print(h.hexdigest())
    print(f"已纳入 {n} 个文件", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
