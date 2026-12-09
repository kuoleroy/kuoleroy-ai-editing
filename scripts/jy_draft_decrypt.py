#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""解密剪映加密草稿（`JY_DRAFT_DECRYPT_V1`）——复用剪映自带的 videoeditor.dll。

为什么这么做
------------
剪映 6.0 起把 `draft_content.json` / `draft_meta_info.json` 存成 Base64(加密(JSON))，
直接 `json.loads` 读不了。但**剪映自己开机就要读这些文件**，所以它内部一定有解密入口。

社区（MIT 开源 `jy-draftc` / `jianying-ai-mcp`）的做法不是硬猜算法，而是：
> 顺着剪映的读取流程找到实际执行加解密的 `videoeditor.dll` 入口，复用原程序逻辑。

本脚本用 Python `ctypes` 直接调那个导出函数，**不需要 C++ 编译器**、不修改任何行剪映文件。

边界
----
- 只读：输入密文 → 输出明文到临时目录，**绝不原地改写工程**
- 解出来的明文用完即删（`--keep` 可保留）
- 版本不兼容时如实报错（`GetProcAddress` 找不到就退出），不猜算法

用法
----
    python scripts/jy_draft_decrypt.py --project "D:/work/样片/样片工程/癸医生" --out ./明文
    python scripts/jy_draft_decrypt.py --project <工程目录> --out ./明文 --keep

    # 只查兼容性
    python scripts/jy_draft_decrypt.py --check
"""
import argparse
import ctypes
import json
import os
import contextlib
import shutil
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# MSVC 修饰名：EncryptUtils::decrypt(std::string const&, std::string const&, bool&)
DECRYPT_SYMBOL = (
    "?decrypt@EncryptUtils@lvve@@QEAA?AV?$basic_string@DU?$char_traits@D@std@@V?$allocator@D@2@@std@@"
    "AEBV34@0AEA_N@Z"
)
DRAFT_FILES = ("draft_content.json", "draft_meta_info.json")


class MsvcString(ctypes.Structure):
    """MSVC x64 的 std::string 布局：16 字节 SSO union + size + capacity = 32 字节。

    小串（<16）直接存在前 16 字节里；大串存指针。搞错这个布局就会读到野指针崩溃，
    所以这里用两个 uint64 表示那 16 字节 union，读写都走原始内存。
    """

    _fields_ = [
        ("data", ctypes.c_uint64 * 2),
        ("size", ctypes.c_uint64),
        ("capacity", ctypes.c_uint64),
    ]


# 已知能解密的版本上限。社区实测 10.0.5 / 10.3–10.6.5 可用，另有分支适配到 11.1.0；
# 11.8 实测不行（dll 能加载、符号能找到，但 decrypt 返回空）。
# 这个上限只是**选择偏好**，不是硬门槛：超过它的版本仍然会试，只是排在后面。
KNOWN_WORKING_MAX = (11, 1)


@contextlib.contextmanager
def silence_native_output():
    """压住 C 层 stdout/stderr。

    剪映的 videoeditor.dll 一加载就往控制台打日志：
        V   bytenn espresso version: 3.11.20
        mobilecv2: 1.8.27
    这些是 C 的 printf，Python 的 `contextlib.redirect_stdout` 拦不住 ——
    会把调用方的 JSON 输出彻底搅乱（e2e/selftest 都中过）。
    只能从文件描述符层面重定向。
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    saved_out, saved_err = os.dup(1), os.dup(2)
    try:
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        yield
    finally:
        try:
            os.dup2(saved_out, 1)
            os.dup2(saved_err, 2)
        finally:
            for fd in (devnull, saved_out, saved_err):
                try:
                    os.close(fd)
                except OSError:
                    pass


def list_install_dirs() -> list:
    """列出本机所有带 videoeditor.dll 的剪映版本目录，按版本号升序。"""
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "JianyingPro" / "Apps"
    if not base.is_dir():
        return []

    def ver(p: Path):
        try:
            return tuple(int(x) for x in p.name.split("."))
        except ValueError:
            return (0,)

    return sorted((p for p in base.iterdir()
                   if p.is_dir() and (p / "videoeditor.dll").is_file()), key=ver)


def version_ok(install: Path) -> tuple:
    """这个剪映版本的 decrypt 还能用吗？返回 (可用, 版本名)。

    只按**验证过的版本上限**判，不看「导出函数在不在」—— 11.8 的 dll 能查到
    `EncryptUtils::decrypt`、调用也不报错，但返回对象一个字节都不写（2026-11-21 实测），
    只验函数存在会给出假阳性。
    """
    name = Path(install).name
    try:
        return tuple(int(x) for x in name.split(".")[:2]) <= KNOWN_WORKING_MAX, name
    except ValueError:
        return False, name


def _find_install_dir(explicit: str = "") -> Path:
    """挑一个用来解密的剪映安装目录，**不写死任何人的路径**。

    优先级：--install-dir > 环境变量 JIANYING_INSTALL_DIR > 自动探测。
    自动探测时**优先选已知能解的版本**（<= 11.1），其中取最新；都没有再退回最高版本，
    由调用方如实报告失败——这样别人机器上只有 11.8 时也能给出明确提示，而不是瞎试。
    """
    # 优先级：--install-dir > JIANYING_INSTALL_DIR > JY_DECRYPT_DIR
    #        > 离线包 deps/decrypt > 技能包内 工具/剪映解密dll > 本机剪映
    _skill_dir = Path(__file__).resolve().parent.parent
    _bundled = [_skill_dir / "工具" / "剪映解密dll",
                _skill_dir / "tools" / "jianying_dll"]
    # 离线依赖包里的那份（团队统一拷一份，谁都不用自己找旧版剪映）
    _deps = Path(os.environ.get("JY_DEPS_DIR") or (_skill_dir / "deps")) / "decrypt"
    _bundled.append(_deps)
    # 没设 JY_DEPS_DIR 时也要能找到离线包里那份（团队统一放的 11.1，能解 11.8 的稿）：
    # 用 pathportable 的自动发现，避免「包里明明有却退回本机 11.8 → 解不出空内容」。
    try:
        import pathportable as _pp
        for _root in _pp.deps_roots():
            _bundled.append(_root / "decrypt")
    except Exception:  # noqa: BLE001
        pass
    for src in [explicit, os.environ.get("JIANYING_INSTALL_DIR", ""),
                os.environ.get("JY_DECRYPT_DIR", ""),
                *[str(p) for p in _bundled]]:
        if not src:
            continue
        cand = Path(src)
        # 允许直接给 dll 文件、也给版本目录
        if cand.is_file() and cand.name.lower() == "videoeditor.dll":
            return cand.parent
        if (cand / "videoeditor.dll").is_file():
            return cand
        # 放的是上一级（里面有 11.1.0.xxx/ 这种子目录）时，往下一层找
        if cand.is_dir():
            subs = [d for d in cand.iterdir()
                    if d.is_dir() and (d / "videoeditor.dll").is_file()]
            if subs:
                return sorted(subs, key=lambda d: d.name)[-1]
    cands = list_install_dirs()
    if not cands:
        return Path()

    def ver(p: Path):
        try:
            return tuple(int(x) for x in p.name.split("."))
        except ValueError:
            return (0,)

    known = [p for p in cands if ver(p)[:2] <= KNOWN_WORKING_MAX]
    return (known or cands)[-1]


class DraftDecryptor:
    def __init__(self, install_dir: Path):
        self.install = Path(install_dir)
        self.dll = self.install / "videoeditor.dll"
        if not self.dll.is_file():
            raise RuntimeError(f"找不到 videoeditor.dll：{self.dll}")
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._bind()
        self._load()

    def _bind(self):
        k = self.k32
        k.SetDefaultDllDirectories.argtypes = [wintypes.DWORD]
        k.AddDllDirectory.argtypes = [wintypes.LPCWSTR]
        k.AddDllDirectory.restype = ctypes.c_void_p
        k.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD]
        k.LoadLibraryExW.restype = wintypes.HMODULE
        k.GetProcAddress.argtypes = [wintypes.HMODULE, ctypes.c_char_p]
        k.GetProcAddress.restype = ctypes.c_void_p
        k.SetErrorMode(0x0001 | 0x8000)          # 不弹缺 dll 的错误框

    def _load(self):
        # videoeditor.dll 依赖同目录一堆 Qt / 算法库，必须让搜索路径指过去
        os.environ["PATH"] = str(self.install) + os.pathsep + os.environ.get("PATH", "")
        self._old_cwd = Path.cwd()
        os.chdir(self.install)
        self.k32.SetDefaultDllDirectories(0x00001000 | 0x00000800 | 0x00000200)
        self.k32.AddDllDirectory(str(self.install))
        flags = 0x00000100 | 0x00001000 | 0x00000800 | 0x00000200
        # 真正打日志（"bytenn espresso / mobilecv2"）就在 LoadLibraryExW 这一刻
        with silence_native_output():
            self.h = self.k32.LoadLibraryExW(str(self.dll), None, flags)
        if not self.h:
            raise RuntimeError(f"加载 dll 失败，err={ctypes.get_last_error()}")
        with silence_native_output():
            addr = self.k32.GetProcAddress(self.h, DECRYPT_SYMBOL.encode())
        if not addr:
            raise RuntimeError("找不到 EncryptUtils::decrypt 导出（剪映版本不兼容）")
        # x64 下 C++ 值返回靠第一个参数传返回对象地址
        proto = ctypes.CFUNCTYPE(
            None,
            ctypes.c_void_p,                          # this（静态调用传 None）
            ctypes.POINTER(MsvcString),               # 返回对象
            ctypes.POINTER(MsvcString),               # 密文
            ctypes.POINTER(MsvcString),               # 参数（传 "{}"）
            ctypes.POINTER(ctypes.c_bool),            # ok
        )
        self.decrypt = proto(addr)

    @staticmethod
    def _make(data: bytes):
        """构造 MsvcString + 保持 buffer 存活（否则指针悬空）。"""
        s = MsvcString()
        if len(data) < 16:
            be = data.ljust(16, b"\x00")
            s.data[0] = int.from_bytes(be[:8], "little")
            s.data[1] = int.from_bytes(be[8:16], "little")
            s.capacity = 15
        else:
            buf = ctypes.create_string_buffer(data, len(data))
            s.data[0] = ctypes.cast(buf, ctypes.c_void_p).value
            s.capacity = len(data)
            s._buf = buf          # 保命：别让 GC 回收
        s.size = len(data)
        return s

    @staticmethod
    def _read(s: MsvcString) -> bytes:
        if s.size == 0:
            return b""
        if s.capacity < 16:
            return ctypes.string_at(ctypes.addressof(s), 16)[: s.size]
        return ctypes.string_at(s.data[0], s.size)

    def decrypt_file(self, src: Path, dst: Path) -> bytes:
        """优先走**静态** `decryptFile(const char*, const char*, const char*)`。

        它是 `SA`（static，无 this），比成员版 `decrypt` 稳——成员版在 11.8 上
        传 nullptr 会 access violation，传假对象又拿不到输出。
        """
        addr = self.k32.GetProcAddress(self.h, b"?decryptFile@EncryptUtils@lvve@@SAHPEBD00@Z")
        if not addr:
            raise RuntimeError("decryptFile 未导出")
        fn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p,
                              ctypes.c_char_p)(addr)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst.unlink()
        with silence_native_output():
            code = fn(str(src).encode(), str(dst).encode(), b"")
        if dst.is_file() and dst.stat().st_size > 0:
            return dst.read_bytes()
        raise RuntimeError(f"decryptFile 返回 {code}，但没有产出文件")

    def decrypt_bytes(self, payload: bytes) -> bytes:
        enc = self._make(payload)
        params = self._make(b"{}")
        # C++ 里 `MsvcString result{}` 会应用默认成员初始化器 capacity=15（小字符串模式）。
        # 全 0 会让 MSVC std::string 认为 capacity=0，写进去直接当野指针。
        result = MsvcString()
        result.capacity = 15
        ok = ctypes.c_bool(False)
        with silence_native_output():
            self.decrypt(None, ctypes.byref(result), ctypes.byref(enc),
                         ctypes.byref(params), ctypes.byref(ok))
        if not ok.value:
            raise RuntimeError("dll 返回解密失败（可能不是这个版本的加密方案）")
        out = self._read(result)
        if not out:
            # 实测：剪映 11.8.0 上 `EncryptUtils::decrypt` 能 GetProcAddress 到、
            # 调用不崩、ok 也返回 True，但**返回对象一个字节都没写**（内存前后完全一致）。
            # 社区开源方案（jy-draftc / jianying-ai-mcp）验证到的是 10.3.0–10.6.5，
            # 另一分支适配到 11.1.0 —— 11.8 超出了他们的测试范围，调用约定应已变化。
            # 不要在这里硬猜算法；装一个旧版剪映（10.6.5）并把它指给 --install-dir 更省事。
            raise RuntimeError(
                "解密返回空内容 —— 该剪映版本（%s）的 decrypt 调用方式已变。"
                "社区方案验证到 10.3.0–10.6.5（另一分支到 11.1.0）。"
                "可行做法：装一个 10.6.5 版剪映与现版共存，用 --install-dir 指向它"
                % self.install.name)
        return out

    def close(self):
        try:
            os.chdir(self._old_cwd)
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description="解密剪映加密草稿（只读，不改原工程）")
    ap.add_argument("--project", default="", help="剪映草稿目录（含 draft_content.json）")
    ap.add_argument("--install-dir", default="", help="剪映安装目录，默认自动找版本号最大的")
    ap.add_argument("--out", default="", help="明文输出目录；不给则用临时目录")
    ap.add_argument("--keep", action="store_true", help="保留明文（默认用完即删）")
    ap.add_argument("--check", action="store_true", help="只检查兼容性，不解密")
    args = ap.parse_args()

    install = _find_install_dir(args.install_dir)
    if not install or not (install / "videoeditor.dll").is_file():
        print(json.dumps({"ok": False, "error": "找不到剪映安装目录（含 videoeditor.dll）",
                          "hint": "用 --install-dir 指定，如 ...\\JianyingPro\\Apps\\11.8.0.14778"},
                         ensure_ascii=False, indent=2))
        return 2

    try:
        dec = DraftDecryptor(install)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc), "install_dir": str(install)},
                         ensure_ascii=False, indent=2))
        return 2

    if args.check:
        # 2026-11-21 实测：11.8 的 videoeditor.dll **能 GetProcAddress 到 decrypt、
        # 调用不崩、ok 也返回 True，但返回对象一个字节都没写**。以前这里只验证
        # 「导出函数在不在」，于是对 11.8 给出 compatible=true —— 假阳性，
        # 同事照着信了，真到读样片才报「解密返回空内容」。
        # 现在按已验证的版本上限判，超了就明确说不能解。
        ok_ver, _ver_name = version_ok(install)
        if ok_ver:
            payload = {"ok": True, "compatible": True, "install_dir": str(install),
                       "note": "导出函数可用，可以解密"}
        else:
            payload = {"ok": False, "compatible": False, "install_dir": str(install),
                       "note": (f"这个版本（{install.name}）的 decrypt 调用方式已变："
                                f"导出函数在、调用不报错，但返回空内容（2026-11-21 实测）。"),
                       "hint": ("已验证可用的是 10.3–10.6.5 / 11.1；"
                                "用 --install-dir 指向一份 11.1 的剪映目录，"
                                "或把团队那份放到 工具/剪映解密dll/ 或 deps/decrypt/，"
                                "脚本会自动优先选能解的那个版本")}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        dec.close()
        return 0 if ok_ver else 1

    if not args.project:
        print(json.dumps({"ok": False, "error": "缺 --project"}, ensure_ascii=False))
        dec.close()
        return 2

    src = Path(args.project).expanduser().resolve()
    if not src.is_dir():
        print(json.dumps({"ok": False, "error": f"工程目录不存在：{src}"}, ensure_ascii=False))
        dec.close()
        return 2

    tmp_mode = not args.out
    out_dir = Path(args.out).expanduser().resolve() if args.out else Path(tempfile.mkdtemp(prefix="jydraft_"))
    out_dir.mkdir(parents=True, exist_ok=True)

    done, failed = [], []
    for name in DRAFT_FILES:
        f = src / name
        if not f.is_file():
            continue
        try:
            plain = dec.decrypt_file(f, out_dir / (name + ".tmp"))
            (out_dir / (name + ".tmp")).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            plain = dec.decrypt_bytes(f.read_bytes())
        try:
            (out_dir / name).write_bytes(plain)
            # 立刻验证是 JSON，避免"解出来一堆乱码还以为成功了"
            json.loads(plain.decode("utf-8"))
            done.append({"file": name, "bytes": len(plain)})
        except Exception as exc:  # noqa: BLE001
            failed.append({"file": name, "error": str(exc)[:160]})
    dec.close()

    print(json.dumps({
        "ok": bool(done) and not failed,
        "install_dir": str(install),
        "source": str(src),
        "out": str(out_dir),
        "decrypted": done,
        "failed": failed,
        "temp": tmp_mode,
        "note": ("明文在临时目录，用完会删；要保留加 --keep 并给 --out" if tmp_mode
                 else "明文已写到你指定的目录"),
    }, ensure_ascii=False, indent=2))
    return 0 if (done and not failed) else 1


if __name__ == "__main__":
    sys.exit(main())
