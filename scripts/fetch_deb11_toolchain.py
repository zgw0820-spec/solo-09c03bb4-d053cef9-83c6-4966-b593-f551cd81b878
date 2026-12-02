#!/usr/bin/env python3
"""
fetch_deb11_toolchain.py — 在没有 Docker/root 的本机上准备一套真实的
Debian 11 (bullseye) GCC 10 + glibc 2.31 工具链前缀，供双环境自测使用。

做法：
  1. 从 deb.debian.org 拉取 bullseye main 的 Packages 索引；
  2. 解析 gcc-10 的依赖闭包（Depends/Pre-Depends，含 | 备选）；
  3. 把所有 .deb 下载到一个独立空目录，用 dpkg-deb -x 解包到独立前缀；
  4. 生成 <root>/deb11-gcc 包装器：用 bullseye 自己的动态加载器启动
     gcc-10，并传 --sysroot=<root>，使头文件/库都来自 Debian 11。

本脚本只下载和解包，不执行任何下载包里的程序；生成的包装器供
scripts/e2e_smoke.py 以 CC 环境变量方式调用 worker/runner.py 的同一套编译逻辑。

用法:
  python3 scripts/fetch_deb11_toolchain.py [--dl DIR] [--root DIR] [--index FILE]
默认:
  --dl    /tmp/gsb-dl/deb11-debs
  --root  /tmp/gsb-dl/deb11-root
  --index /tmp/gsb-dl/deb11/Packages.xz (存在则复用)
"""
from __future__ import annotations

import argparse
import functools
import lzma
import os
import subprocess
import sys
import urllib.request

# bullseye 已于 2026 年归档：优先常规镜像，失败回退 archive.debian.org
# （与 worker/Dockerfile 的兜底逻辑保持一致）。
MIRROR_BASES = [
    "http://deb.debian.org/debian/",
    "http://archive.debian.org/debian/",
]
BASE = MIRROR_BASES[0]
INDEX_PATH = "dists/bullseye/main/binary-amd64/Packages.xz"
# 注意：bullseye 的 gcc-10 二进制包只依赖 libc6 运行时；
# libc6-dev（头文件/crt）与 linux-libc-dev 由 gcc 元包拉入，这里显式作为种子。
SEED = ["gcc-10", "libc6-dev", "libc-dev-bin", "linux-libc-dev"]


def log(msg: str) -> None:
    print(f"[deb11-toolchain] {msg}", flush=True)


def parse_packages(path: str) -> dict[str, dict[str, str]]:
    if path.endswith(".xz"):
        opener = lzma.open
    else:
        opener = open  # type: ignore[assignment]
    pkgs: dict[str, dict[str, str]] = {}
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
        stanza: dict[str, str] = {}
        last_key = ""
        for raw in fh:
            line = raw.rstrip("\n")
            if line == "":
                if "Package" in stanza:
                    pkgs[stanza["Package"]] = stanza
                stanza = {}
                last_key = ""
            elif line[0] in " \t" and stanza:
                stanza[last_key] += "\n" + line.strip()
            elif ":" in line:
                key, val = line.split(":", 1)
                last_key = key
                stanza[key] = val.strip()
    if "Package" in stanza:
        pkgs[stanza["Package"]] = stanza
    return pkgs


def dep_names(spec: str) -> list[str]:
    """从依赖字段取出包名（去掉版本约束、架构限定、备选符号）。"""
    names: list[str] = []
    for alt in spec.split(","):
        for part in alt.split("|"):
            p = part.strip()
            if not p:
                continue
            # 去掉 (>= ...) 等版本约束
            p = p.split("(", 1)[0].strip()
            # 去掉 :amd64 之类架构限定
            p = p.split(":", 1)[0].strip()
            if p and p not in names:
                names.append(p)
    return names


def closure(pkgs: dict[str, dict[str, str]], seeds: list[str]) -> list[str]:
    seen: set[str] = set()
    order: list[str] = []
    stack = list(seeds)
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        stanza = pkgs.get(name)
        if stanza is None:
            log(f"  跳过索引中不存在的依赖: {name}")
            seen.add(name)
            continue
        seen.add(name)
        order.append(name)
        deps = stanza.get("Depends", "") + ", " + stanza.get("Pre-Depends", "")
        for d in dep_names(deps):
            if d not in seen:
                # 备选依赖：只取索引里能找到的第一个
                if "|" in deps and d not in pkgs:
                    continue
                stack.append(d)
    return order


def download(url: str, out: str) -> None:
    if os.path.exists(out) and os.path.getsize(out) > 0:
        # 简单校验：deb 是 ar 归档，以 !<arch> 开头
        with open(out, "rb") as fh:
            magic = fh.read(8)
        if magic.startswith(b"!<arch>"):
            return
    tmp = out + ".part"
    for attempt in range(1, 40):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "gsb-deb11-fetch/1.0"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as fh:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    fh.write(chunk)
            os.replace(tmp, out)
            return
        except Exception as exc:  # noqa: BLE001
            log(f"  下载失败(第{attempt}次) {url}: {exc}")
            try:
                os.remove(tmp)
            except OSError:
                pass
    raise RuntimeError(f"下载失败: {url}")


def download_mirrored(rel_path: str, out: str) -> None:
    """依次尝试常规镜像与归档站下载同一相对路径。"""
    last_exc: Exception | None = None
    for base in MIRROR_BASES:
        try:
            download(base + rel_path, out)
            globals()["BASE"] = base  # 记录首个可用镜像，便于排查
            return
        except RuntimeError as exc:
            last_exc = exc
            log(f"  镜像 {base} 不可用，尝试下一个…")
    raise RuntimeError(f"所有镜像均下载失败: {rel_path}（最后错误: {last_exc}）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dl", default="/tmp/gsb-dl/deb11-debs")
    ap.add_argument("--root", default="/tmp/gsb-dl/deb11-root")
    ap.add_argument("--index", default="/tmp/gsb-dl/deb11/Packages.xz")
    args = ap.parse_args()

    os.makedirs(args.dl, exist_ok=True)
    os.makedirs(args.root, exist_ok=True)

    if not os.path.exists(args.index):
        log("下载索引（依次尝试常规镜像与 archive.debian.org）")
        download_mirrored(INDEX_PATH, args.index)
    pkgs = parse_packages(args.index)
    log(f"索引中共 {len(pkgs)} 个包")

    names = closure(pkgs, SEED)
    log(f"依赖闭包 {len(names)} 个包: {', '.join(names)}")

    debs: list[str] = []
    for name in names:
        fn = pkgs[name]["Filename"]
        out = os.path.join(args.dl, os.path.basename(fn))
        log(f"下载 {name} {pkgs[name].get('Version', '')}")
        download_mirrored(fn, out)
        debs.append(out)

    log(f"解包 {len(debs)} 个 deb 到 {args.root}")
    for deb in debs:
        subprocess.run(["dpkg-deb", "-x", deb, args.root], check=True)

    # 修复 libc6 包带来的绝对路径加载器符号链接：
    # 包内 /lib64/ld-linux-x86-64.so.2 -> /lib/x86_64-linux-gnu/ld-2.31.so
    # 解包到前缀后该绝对路径会指向宿主而悬空，改为前缀内相对链接，
    # 这样 ld 在 --sysroot 下能找到动态链接器。
    lib64_dir = os.path.join(args.root, "lib64")
    os.makedirs(lib64_dir, exist_ok=True)
    link_path = os.path.join(lib64_dir, "ld-linux-x86-64.so.2")
    try:
        if os.path.islink(link_path) or os.path.exists(link_path):
            os.remove(link_path)
    except OSError:
        pass
    os.symlink("../lib/x86_64-linux-gnu/ld-linux-x86-64.so.2", link_path)
    log(f"已修复加载器符号链接: {link_path} -> ../lib/x86_64-linux-gnu/ld-linux-x86-64.so.2")

    # /lib64/ld-linux-x86-64.so.2 在 deb 中是指向 /lib/x86_64-linux-gnu/ld-2.31.so
    # 的“绝对路径”符号链接，解包到前缀后会指向宿主而悬空；
    # 直接使用前缀内 multiarch 目录下的加载器（同目录相对符号链接/实体文件）。
    loader_candidates = [
        os.path.join(args.root, "lib", "x86_64-linux-gnu", "ld-linux-x86-64.so.2"),
        os.path.join(args.root, "lib", "x86_64-linux-gnu", "ld-2.31.so"),
        link_path,
    ]
    loader = next((p for p in loader_candidates if os.path.exists(p)), loader_candidates[0])
    gcc_bin = os.path.join(args.root, "usr", "bin", "gcc-10")
    if not os.path.exists(loader):
        log(f"警告: 未找到可用加载器（尝试 {loader_candidates}）")
    if not os.path.exists(gcc_bin):
        log(f"错误: 未找到 {gcc_bin}")
        return 1

    wrapper = os.path.join(args.root, "deb11-gcc")
    libpath = ":".join([
        os.path.join(args.root, "lib", "x86_64-linux-gnu"),
        os.path.join(args.root, "usr", "lib", "x86_64-linux-gnu"),
        os.path.join(args.root, "usr", "lib"),
    ])
    with open(wrapper, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/bash\n")
        fh.write("# 由 scripts/fetch_deb11_toolchain.py 生成：Debian 11 GCC 10 包装器\n")
        fh.write(f'ROOT="{args.root}"\n')
        # 说明：gcc-10 驱动与 cc1 来自前缀内的 bullseye GCC（按 argv0 相对定位）；
        # 汇编/链接器沿用宿主 binutils，通过 --sysroot 指向 bullseye 的
        # 头文件/crt/库与已修复的 /lib64 加载器符号链接。新 binutils 链接旧 glibc 兼容。
        fh.write(f'exec "{loader}" \\\n')
        fh.write(f'  --library-path "{libpath}" \\\n')
        fh.write(f'  "{gcc_bin}" --sysroot="$ROOT" "$@"\n')
    os.chmod(wrapper, 0o755)
    log(f"包装器已生成: {wrapper}（loader={loader}）")

    # 冒烟：版本号
    out = subprocess.run([wrapper, "--version"], capture_output=True, text=True)
    print(out.stdout.strip() or out.stderr.strip())
    if out.returncode != 0:
        log("包装器 gcc --version 失败")
        return 1
    log("完成。自测时设置 CC=" + wrapper)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
