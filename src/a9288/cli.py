#!/usr/bin/env python3
"""PC-recompile C6502 GAM into native 9288/T KF2 or 9288S/TSW600 D300 EXE."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from a9288.app_options import compiler_lock, default_app_name, encode_app_name, inspect_game
from a9288.compiler.boot import DEFAULT_ROM8, DEFAULT_ROME
from a9288.keymap import (
    KEYMAP_TARGETS,
    custom_keymap,
    keymap_arguments,
    keymap_help,
    normalize_keymap,
    parse_keymap,
)
from a9288.paths import DEPENDENCIES, WORK, child_environment, task_command
from a9288.resources import pack_resources, resource_install_directory
from a9288.save_paths import game_save_directory, game_save_name
from a9288.targets import TARGETS, TOUCH_TARGETS

DEFAULT_SDK = Path(os.environ.get("A9288_SDK", DEPENDENCIES / "sdk9288"))
DEFAULT_TOOLCHAIN = Path(os.environ.get("A9288_TOOLCHAIN", DEPENDENCIES / "toolchain"))
MAX_KF2_BYTES = 1024 * 1024
# Legacy default boundary retained for callers; per-target inclusive limits
# come only from Target.max_exe_bytes (9288T: 2.5 MiB including KF2 overhead).


def publish_file(source: Path, destination: Path) -> None:
    """Replace only completed artifacts; a failed compile keeps the old EXE."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix="." + destination.name + ".", suffix=".tmp", dir=destination.parent
    )
    os.close(fd)
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def convert(args) -> None:
    from a9288.targets import display_filter, display_geometry, display_scale, target_profile

    target = getattr(args, "target", "9288").lower()
    profile = target_profile(target)
    scale = display_scale(target, getattr(args, "display_scale", None))
    key_mapping = parse_keymap(target, getattr(args, "key_map", None))
    view_width, view_height, view_x, view_y = display_geometry(target, scale)
    if target == "9288t":
        print(
            "提示：9288T 已通过部分游戏的模拟器启动检查；2.5 MiB EXE 上限为实验性，"
            "尚未经真机验证，不保证任意 GAM 兼容。",
            flush=True,
        )
    elif target in TOUCH_TARGETS:
        print(
            f"提示：{profile.name} 输出 D300 EXE，上屏点对点、下屏软键盘，仍需真机验证。",
            flush=True,
        )
    game = args.game.resolve()
    game_info = inspect_game(game)
    name = args.app_name if args.app_name is not None else default_app_name(game.stem)
    encode_app_name(name)
    sdk = args.sdk.resolve()
    if not sdk.is_dir():
        raise ValueError(f"{profile.name} SDK not found: {sdk}")
    output = args.output.resolve() if args.output else Path.cwd() / f"{game.stem}-NATIVE.exe"
    if output.suffix.lower() != ".exe":
        raise ValueError("输出文件必须以 .exe 结尾。")
    if output == game or (args.icon and output == args.icon.resolve()):
        raise ValueError("输出不能覆盖输入游戏或图标。")
    work = args.work_dir.resolve()
    staged = work / "native-result" / "program.exe"
    command = task_command(
        "compiler.build",
        str(game),
        "--target",
        target,
        "--display-scale",
        scale,
        "--sdk",
        str(sdk),
        "--toolchain",
        str(args.toolchain.resolve()),
        "--output",
        str(staged),
        "--app-name",
        name,
        "--work-dir",
        str(work),
        "--rom8",
        str(args.rom8.resolve()),
        "--rome",
        str(args.rome.resolve()),
    )
    if args.icon:
        command += ["--icon", str(args.icon.resolve())]
    command += keymap_arguments(target, key_mapping)
    if getattr(args, "profile_other", False):
        command.append("--profile-other")
    crash_trace = bool(
        getattr(args, "crash_trace", False) or getattr(args, "trace_on_start", False)
    )
    if crash_trace:
        command.append("--crash-trace")
    if getattr(args, "trace_on_start", False):
        command.append("--trace-on-start")
    external = bool(getattr(args, "external_resources", False))
    if external:
        command.append("--external-resources")
    print("+", " ".join(command), flush=True)
    subprocess.run(command, env=child_environment(), check=True)
    size = staged.stat().st_size
    if size > profile.max_exe_bytes:
        raise ValueError(
            f"生成 {profile.name} EXE 为 {size} 字节，超过完整文件上限 "
            f"{profile.max_exe_bytes} 字节（含头部和图标）；未替换原输出文件。"
        )
    digest = hashlib.sha256(staged.read_bytes()).hexdigest()
    report = json.loads((work / "c6502-s1c33-direct/report.json").read_text(encoding="utf-8"))
    report.update(
        {
            "format": f"c6502-direct-s1c33-{profile.executable_format.lower()}-v1",
            "executable_format": profile.executable_format,
            "output_exe": str(output),
            "output_exe_bytes": size,
            "output_exe_max_bytes": profile.max_exe_bytes,
            "output_exe_limit_includes_header_icons": True,
            "output_exe_limit_experimental": target == "9288t",
            "output_exe_sha256": digest,
            "output_kf2": str(output),
            "output_kf2_bytes": size,
            "output_kf2_sha256": digest,
            "app_name": name,
            "game_entry_pc": game_info["entry"],
            "native_entry_offset": game_info["entry"] - 0x5000,
            "save_game_name": game_save_name(game),
            "save_directory": game_save_directory(game) + "\\",
            "save_index": game_save_directory(game) + "\\G49NIDX.BIN",
            "save_isolation": "source-gam-name",
            "legacy_shared_saves_auto_imported": False,
            "app_name_encoding": "gbk",
            "app_category": "game" if target == "tsw600" else "entertainment",
            "app_category_label": profile.category,
            "d300_compatibility_magic": profile.d300_magic if target in TOUCH_TARGETS else None,
            "runtime_platform": "9288s" if target in TOUCH_TARGETS else target,
            "icon_source": str(args.icon.resolve()) if args.icon else "bundled-default",
            "standalone_link_complete": True,
            "standalone_game_resources": not external,
            "external_resources": external,
            "requires_original_gam": False,
            "runtime_opcode_dispatcher": False,
            "runtime_guest_cycle_scheduler": False,
            "runtime_interpreter_fallback": False,
            "bridge_contract": "explicit-native-case-required",
            "host_sdk_abi": f"{'9288s' if target in TOUCH_TARGETS else target}-gnu33-r6-r9-return-r4-reserved-r15",
            "profile_other": bool(getattr(args, "profile_other", False)),
            "crash_trace": crash_trace,
            "trace_on_start": bool(getattr(args, "trace_on_start", False)),
            "crash_trace_logs": ["A:\\GAMDBG0.LOG", "A:\\GAMDBG1.LOG"] if crash_trace else [],
            "output_elf": str(output.with_suffix(".elf")),
            "output_map": str(output.with_suffix(".map")),
            "sdk": str(sdk),
            "target": target,
            "target_name": profile.name,
            "screen_width": profile.width,
            "screen_height": profile.height,
            "display_scale": scale,
            "display_filter": display_filter(scale),
            "text_rendering": "native24-or-crisp-nearest"
            if target == "9288t" and scale in ("1.5x-linear", "1.5x-sharp")
            else "scaled-guest-bitmap",
            "display_width": view_width,
            "display_height": view_height,
            "display_x": view_x,
            "display_y": view_y,
            "target_experimental": target != "9288",
            "soft_keyboard": target in TOUCH_TARGETS,
            "key_mapping_supported": target in KEYMAP_TARGETS,
            "key_mapping": normalize_keymap(target, key_mapping),
            "key_mapping_overrides": custom_keymap(target, key_mapping),
        }
    )
    if external:
        resource_name, expected = pack_resources(game.read_bytes())
        resource = staged.parent / resource_name
        if resource.read_bytes() != expected:
            raise ValueError("外置资源校验失败，未发布 EXE。")
        destination = output.parent / resource_name
        if destination.exists() and destination.read_bytes() != expected:
            raise ValueError(f"已有不同内容的资源文件 {resource_name}，请换输出目录，避免覆盖。")
        report.update(
            resource_file=resource_name,
            resource_bytes=len(expected),
            resource_sha256=hashlib.sha256(expected).hexdigest(),
            resource_install_directory=resource_install_directory(name),
            resource_cache_bytes=128 * 1024,
            resource_dirty_limit_bytes=256 * 1024,
        )
        # Immutable content-named resource first, executable last: a failed
        # publication never makes the old EXE refer to a replaced resource.
        publish_file(resource, destination)
    staged_report = staged.with_suffix(".report.json")
    if crash_trace:
        debug_symbols = json.loads(
            staged.with_suffix(".debug-symbols.json").read_text(encoding="utf-8")
        )
        report["trace_build_id"] = debug_symbols["build_id"]
    staged_report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("[GAM9288_STAGE] verify|校验体积并保存转换结果", flush=True)
    for suffix in (".elf", ".map", ".report.json", ".exe"):
        publish_file(staged.with_suffix(suffix), output.with_suffix(suffix))
    if getattr(args, "profile_other", False):
        publish_file(
            staged.with_suffix(".profile-symbols.json"), output.with_suffix(".profile-symbols.json")
        )
    if crash_trace:
        publish_file(
            staged.with_suffix(".debug-symbols.json"), output.with_suffix(".debug-symbols.json")
        )
        print(
            "崩溃追踪：按 D 开关；触屏机型点画面右上角 D。日志为 A:\\GAMDBG0.LOG 和 GAMDBG1.LOG。",
            flush=True,
        )
    print(f"{profile.executable_format}: {output} ({size} bytes)\nSHA256: {digest}", flush=True)
    if external:
        print(
            f"外置资源安装到 {report['resource_install_directory']}{report['resource_file']}",
            flush=True,
        )
    print(f"report: {output.with_suffix('.report.json')}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game", type=Path, nargs="?", help="input .gam file")
    parser.add_argument("--target", type=str.lower, choices=tuple(TARGETS), default="9288")
    parser.add_argument(
        "--key-map",
        action="append",
        metavar="HOST=GUEST",
        help="自定义实体键，可重复；仅 9288/9288T，例如 start=help（用 --list-key-maps 查看）",
    )
    parser.add_argument("--list-key-maps", action="store_true", help="列出目标机型的按键映射名称")
    parser.add_argument(
        "--display-scale",
        choices=("1x", "1.5x", "1.5x-linear", "1.5x-sharp", "2x"),
        help=(
            "9288T: 1x, 1.5x nearest, 1.5x-linear smooth four-gray pictures or "
            "1.5x-sharp sharper four-gray pictures (default); both filtered modes use crisp text. "
            "9288: 2x. 9288S/TSW600: 1x."
        ),
    )
    parser.add_argument("--sdk", type=Path, default=DEFAULT_SDK)
    parser.add_argument("--toolchain", type=Path, default=DEFAULT_TOOLCHAIN)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--app-name", help="9288 桌面和窗口名称，最多 4 个汉字、15 个 GBK 字节")
    parser.add_argument("--icon", type=Path, help="PNG/JPEG/BMP/ICO 图片，自动转换四灰阶图标")
    parser.add_argument(
        "--profile-other",
        action="store_true",
        help="添加原生调用区间及运行库抽样耗时日志（诊断版）",
    )
    parser.add_argument("--work-dir", type=Path, default=WORK / "cli")
    parser.add_argument(
        "--crash-trace",
        action="store_true",
        help="包含按需崩溃追踪；运行中按 D 开关，关键调用前后落盘（会减速）",
    )
    parser.add_argument(
        "--trace-on-start", action="store_true", help="从游戏启动就开启崩溃追踪，隐含 --crash-trace"
    )
    parser.add_argument(
        "--external-resources",
        action="store_true",
        help="输出 EXE＋RES；RES 放入 A:\\系统\\数据下的程序同名目录",
    )
    parser.add_argument("--rom8", type=Path, default=DEFAULT_ROM8)
    parser.add_argument("--rome", type=Path, default=DEFAULT_ROME)
    args = parser.parse_args()
    if args.list_key_maps:
        print(keymap_help(args.target))
        return
    if args.game is None:
        parser.error("转换时必须指定输入 GAM 文件。")
    if args.target == "9288t" and args.sdk == DEFAULT_SDK:
        args.sdk = Path(os.environ.get("A9288T_SDK", DEPENDENCIES / "sdk9288t"))
    elif args.target == "9288s" and args.sdk == DEFAULT_SDK:
        args.sdk = Path(os.environ.get("A9288S_SDK", DEPENDENCIES / "sdk9288s"))
    elif args.target == "tsw600" and args.sdk == DEFAULT_SDK:
        args.sdk = Path(
            os.environ.get("ATSW600_SDK", os.environ.get("A9288S_SDK", DEPENDENCIES / "sdk9288s"))
        )
    try:
        with compiler_lock(WORK / "native-compiler.lock"):
            convert(args)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"转换失败：{exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
