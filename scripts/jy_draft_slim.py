#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""裁剪剪映的 `Apps/<版本>/` 目录，只留解密需要的文件（`JY_DLL_SLIM_V1`）。

为什么要裁
----------
整个版本目录约 **2.3G**，但里面绝大部分跟解密无关：

    onnxruntime_providers_cuda.dll  696M   CUDA 推理
    VECreator.dll                   240M   视频创作
    cef/                            309M   浏览器内核
    Resources/                      309M   素材资源

解密只走 `videoeditor.dll` 那一条调用链。按 PE 导入表递归求闭包，
实测**76 个文件 / 380M** 就能正常解密（省 84%），方便放网盘分发给同事。

原理
----
从 `videoeditor.dll` 出发解析 PE 导入表，凡是**本目录里存在**的依赖就继续展开，
系统 DLL（KERNEL32 等）跳过。得到的闭包就是运行时真正会加载的本地文件。

用法
----
    python scripts/jy_draft_slim.py --src "C:/.../Apps/11.1.0.14287" --out ./剪映解密dll
    # 裁完自检
    python scripts/jy_draft_decrypt.py --check --install-dir ./剪映解密dll/11.1.0.14287

注意
----
- 只复制、不修改、不删除源目录
- 结果需要验证：`--check` 通过才算成功
- 剪映的 dll 是字节跳动版权文件，分发前确认内部使用范围
"""
import argparse
import json
import shutil
import struct
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT_DLL = "videoeditor.dll"


def pe_imports(path: Path) -> list:
    """解析 PE 导入表，返回依赖的 DLL 名（不递归、不含序号导入）。"""
    try:
        data = path.read_bytes()
    except OSError:
        return []
    try:
        e = struct.unpack_from("<I", data, 0x3C)[0]
        if data[e:e + 4] != b"PE\0\0":
            return []
        nsec = struct.unpack_from("<H", data, e + 6)[0]
        optsz = struct.unpack_from("<H", data, e + 20)[0]
        opt = e + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        dd = opt + (112 if magic == 0x20B else 96)
        imp_rva = struct.unpack_from("<I", data, dd + 8)[0]
        if not imp_rva:
            return []
        sec = opt + optsz
        secs = []
        for i in range(nsec):
            o = sec + i * 40
            secs.append((struct.unpack_from("<I", data, o + 12)[0],
                         struct.unpack_from("<I", data, o + 8)[0],
                         struct.unpack_from("<I", data, o + 20)[0],
                         struct.unpack_from("<I", data, o + 16)[0]))

        def r2o(rva):
            for va, vs, rp, rs in secs:
                if va <= rva < va + max(vs, rs):
                    return rp + (rva - va)
            return None

        out, off = [], r2o(imp_rva)
        if off is None:
            return []
        while True:
            desc = data[off:off + 20]
            if len(desc) < 20 or desc == b"\0" * 20:
                break
            nr = struct.unpack_from("<I", desc, 12)[0]
            if not nr:
                break
            no = r2o(nr)
            if no is None:
                break
            end = data.index(b"\0", no)
            out.append(data[no:end].decode("ascii", "ignore"))
            off += 20
        return out
    except Exception:  # noqa: BLE001
        return []


def closure(src: Path, roots=("videoeditor.dll",)) -> tuple:
    """返回 (本目录必需文件名集合(小写), 依赖到的系统 DLL 名集合)。"""
    need, queue, sysdll = set(), list(roots), set()
    while queue:
        cur = queue.pop()
        if cur.lower() in need:
            continue
        p = src / cur
        if not p.is_file():
            continue
        need.add(cur.lower())
        for dep in pe_imports(p):
            if (src / dep).is_file():
                if dep.lower() not in need:
                    queue.append(dep)
            else:
                sysdll.add(dep)
    return need, sysdll


def main() -> int:
    ap = argparse.ArgumentParser(description="裁剪剪映版本目录，只留解密需要的文件")
    ap.add_argument("--src", required=True, help="剪映 Apps 下的某个版本目录")
    ap.add_argument("--out", required=True, help="输出目录（会在此建 <版本号>/ 子目录）")
    ap.add_argument("--dry-run", action="store_true", help="只统计不复制")
    args = ap.parse_args()

    src = Path(args.src).expanduser().resolve()
    if not (src / ROOT_DLL).is_file():
        print(json.dumps({"ok": False, "error": f"{src} 下没有 {ROOT_DLL}"},
                         ensure_ascii=False, indent=2))
        return 2

    need, sysdll = closure(src)
    files = [(src / f) for f in need if (src / f).is_file()]
    total = sum(p.stat().st_size for p in files)
    orig = sum(p.stat().st_size for p in src.iterdir() if p.is_file())

    out_root = Path(args.out).expanduser().resolve() / src.name
    if not args.dry_run:
        if out_root.exists():
            shutil.rmtree(out_root)
        out_root.mkdir(parents=True)
        for p in files:
            shutil.copy2(p, out_root / p.name)

    print(json.dumps({
        "ok": True,
        "src": str(src),
        "out": str(out_root) if not args.dry_run else None,
        "files": len(files),
        "size_mb": round(total / 1048576, 1),
        "orig_mb": round(orig / 1048576, 1),
        "saved_pct": round((1 - total / orig) * 100, 1) if orig else 0,
        "system_dll_skipped": len(sysdll),
        "dry_run": bool(args.dry_run),
        "next": ("裁完跑：python scripts/jy_draft_decrypt.py --check --install-dir "
                 f"\"{out_root}\"") if not args.dry_run else "去掉 --dry-run 真复制",
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
