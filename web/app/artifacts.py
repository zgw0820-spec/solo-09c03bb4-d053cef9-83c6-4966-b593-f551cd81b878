"""
artifacts.py — 双端验证通过后生成可下载的候选巡检程序源码包。

下载包是自包含的：C 源码 + 共用巡检样例 + Makefile + 构建说明 +
VERIFIED.txt（记录轮次、源码 sha256、两种 Debian 环境的 GCC/OS 与样例结果）。
放行条件由 store.verified_bundle() 严格按 round_id × candidate_id 判定。
"""
from __future__ import annotations

import io
import tarfile
import time
from typing import Any, Dict

MAKEFILE_TEMPLATE = """\
# 边缘网关巡检程序构建文件（由兼容性试跑平台在双端验证通过后生成）
# 支持 Debian 11 (GCC 10) 与 Debian 12 (GCC 12)
CC ?= gcc
CFLAGS ?= -std=c11 -Wall -Wextra -O2
BIN := gw_inspect
SRC := gw_inspect.c

.PHONY: all clean test

all: $(BIN)

$(BIN): $(SRC)
	$(CC) $(CFLAGS) $(SRC) -o $(BIN)

# 用内置巡检样例快速自测：python3 解析 samples.json 并逐条运行
test: $(BIN)
	python3 run_samples.py --binary $(BIN) --samples samples.json

clean:
	rm -f $(BIN)
"""

RUN_SAMPLES_PY = '''#!/usr/bin/env python3
"""用 samples.json 逐条运行 gw_inspect 并核对退出码与输出片段（下载包附带）。"""
import json, subprocess, sys

def main():
    binary = "gw_inspect"
    samples = "samples.json"
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--binary" and i + 1 < len(args):
            binary = args[i + 1]
        if a == "--samples" and i + 1 < len(args):
            samples = args[i + 1]
    doc = json.load(open(samples, encoding="utf-8"))
    failed = 0
    for case in doc["cases"]:
        exp = case["expect"]
        p = subprocess.run([binary], input=case["input"], text=True,
                           capture_output=True, timeout=30)
        reasons = []
        if p.returncode != exp["rc"]:
            reasons.append(f"rc {p.returncode}!={exp['rc']}")
        for needle in exp.get("stdout_contains", []):
            if needle not in p.stdout:
                reasons.append(f"stdout missing {needle!r}")
        for needle in exp.get("stderr_contains", []):
            if needle not in p.stderr:
                reasons.append(f"stderr missing {needle!r}")
        status = "PASS" if not reasons else "FAIL"
        print(f"[{status}] {case['id']}: {case['name']}")
        if reasons:
            failed += 1
            for r in reasons:
                print("    - " + r)
    print(f"\\n{len(doc['cases']) - failed}/{len(doc['cases'])} 样例通过")
    return 1 if failed else 0

if __name__ == "__main__":
    raise SystemExit(main())
'''

README_TEMPLATE = """# {name}（{cid} v{version}）

边缘网关巡检 C 程序，已经过兼容性试跑平台在 **Debian 11 (bullseye, GCC 10)**
与 **Debian 12 (bookworm, GCC 12)** 两种环境实际编译并运行全部巡检样例，
同一候选在两侧均通过后才生成此下载包。验证记录见 `VERIFIED.txt`。

## 目录内容

- `gw_inspect.c` —— 巡检程序 C 源码（单文件，C11）
- `samples.json` —— 巡检样例集（输入 + 期望退出码/输出片段）
- `Makefile` —— 构建入口
- `run_samples.py` —— 样例自测脚本（仅需 Python 3 标准库）
- `VERIFIED.txt` —— 本轮双端试跑的环境与结果记录

## 在 Debian 网关上构建

```sh
# Debian 11/12 均先确保有 GCC：
sudo apt-get update && sudo apt-get install -y gcc make python3

tar xzf {tarball}
cd {dir}
make
./gw_inspect < samples.json  # 注意：samples.json 是样例集，不是单条输入
```

实际巡检时，把现场指标按 `key=value` 行写入文件或通过标准输入喂给程序：

```sh
cat gateway-metrics.txt | ./gw_inspect
echo $?   # 0=PASS（无 FAIL） 1=存在 FAIL 项 2=输入格式错误
```

支持的指标键：`node`、`cpu_pct`、`mem_pct`、`disk_pct`、`temp_c`、`agent_running`。
阈值与输出协议见源码头部注释。

## 跑内置样例

```sh
make test
```

## 兼容性说明

本包对应候选 `{cid}`，源码 SHA256：`{sha}`。
请以 `VERIFIED.txt` 中记录的轮次与结果为准；若平台发起了新的试跑轮次，
旧轮次的通过记录不构成新轮次的放行依据。
"""


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes, mtime: int = 0) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mtime = mtime
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def build_verified_tarball(bundle: Dict[str, Any]) -> tuple[bytes, str]:
    c = bundle["candidate"]
    rid = bundle["round"]["id"]
    cid = c["id"]
    # 候选 id 本身已带 gw-inspect- 前缀，直接作为包内顶层目录与文件名主体
    dir_name = cid
    sha = c["source_sha256"]
    filename = f"{dir_name}-verified-{rid}.tar.gz"

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        _add_bytes(tar, f"{dir_name}/gw_inspect.c", c["source_code"].encode("utf-8"))
        # samples.json 以平台内置共享样例为准重新序列化（保持原始内容）
        import json
        samples_doc = {
            "schema": "gw-inspect-samples/1",
            "cases": c["samples"],
        }
        _add_bytes(tar, f"{dir_name}/samples.json",
                   (json.dumps(samples_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        _add_bytes(tar, f"{dir_name}/Makefile", MAKEFILE_TEMPLATE.encode("utf-8"))
        _add_bytes(tar, f"{dir_name}/run_samples.py", RUN_SAMPLES_PY.encode("utf-8"))
        # 脚本通过 `python3 run_samples.py` 调用，无需可执行位
        readme = README_TEMPLATE.format(
            name=c["name"], cid=cid, version=c.get("version", ""),
            sha=sha, tarball=filename, dir=dir_name,
        )
        _add_bytes(tar, f"{dir_name}/README.md", readme.encode("utf-8"))

        # VERIFIED.txt
        lines = [
            "边缘网关巡检程序 · 双 Debian 兼容性验证记录",
            "=" * 60,
            f"候选 ID      : {cid}",
            f"候选名称     : {c['name']} ({c.get('version', '')})",
            f"试跑轮次     : {rid}",
            f"轮次创建时间 : {bundle['round']['created_at']}",
            f"源码 SHA256  : {sha}",
            f"编译参数     : {' '.join(c['compile']['cflags'])}",
            "",
            "双端试跑结果（同一候选、同一套巡检样例）:",
        ]
        for profile in ("debian11", "debian12"):
            job = bundle["jobs"].get(profile)
            pub = bundle["round"]["verdicts"][cid]["profiles"].get(profile)
            res = (job.get("result") if job else None) or (pub or {}).get("result") or {}
            gcc = res.get("gcc", {}) or {}
            osinfo = (res.get("os") or {})
            comp = res.get("compile", {}) or {}
            counts = res.get("counts", {}) or {}
            lines.append("")
            lines.append(f"[{profile}]")
            lines.append(f"  环境        : {osinfo.get('pretty_name', profile)} "
                         f"({osinfo.get('version_id', '?')}/{osinfo.get('codename', '?')})")
            lines.append(f"  编译器      : {gcc.get('version', c['compile']['cc'])}")
            lines.append(f"  工作器      : {res.get('worker_id', job.get('claimed_by', '?') if job else '?')}")
            lines.append(f"  编译        : {'成功' if comp.get('ok') else '失败'}"
                         f" (rc={comp.get('rc', '?')}, {comp.get('duration_ms', '?')}ms)")
            lines.append(f"  样例        : {counts.get('passed', 0)}/{counts.get('total', 0)} 通过"
                         f"（失败 {counts.get('failed', 0)}，跳过 {counts.get('skipped', 0)}）")
            lines.append(f"  试跑耗时    : {res.get('duration_ms', '?')}ms"
                         + (f"，注入延迟 {res.get('delay_applied_ms', 0)}ms" if res.get('delay_applied_ms') else ""))
            if res.get("failure_reasons"):
                for fr in res["failure_reasons"]:
                    lines.append(f"  失败原因    : {fr}")
        lines += [
            "",
            "结论: 同一候选在 Debian 11 与 Debian 12 两种环境均完成 GCC 编译",
            "      并通过全部巡检样例，平台据此放行本下载包。",
            f"打包时间(UTC): {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
            "",
            "注意: 本记录仅对轮次 " + rid + " 有效；新轮次需重新试跑，旧记录不构成放行依据。",
            "",
        ]
        _add_bytes(tar, f"{dir_name}/VERIFIED.txt", "\n".join(lines).encode("utf-8"))

    return buf.getvalue(), filename
