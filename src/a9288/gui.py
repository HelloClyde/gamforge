"""Desktop frontend for the actual C6502 -> S1C33 compiler."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from a9288.app_options import default_app_name, encode_app_name, icon_images, inspect_game
from a9288.cli import DEFAULT_SDK, DEFAULT_TOOLCHAIN
from a9288.compiler.boot import DEFAULT_ROM8, DEFAULT_ROME, bundled_helper
from a9288.compiler.kf2 import tool_candidates
from a9288.keymap import (
    GUEST_KEYS,
    HOST_KEYS,
    KEYMAP_TARGETS,
    custom_keymap,
    default_keymap,
    keymap_arguments,
    normalize_keymap,
)
from a9288.paths import (
    DEPENDENCIES,
    USER_DATA,
    WORK,
    child_environment,
    dependency_setting,
    open_path,
    task_command,
)
from a9288.targets import (
    DISPLAY_SCALES,
    TARGETS,
    TOUCH_TARGETS,
    display_geometry,
    display_scale,
    target_profile,
)

SETTINGS = USER_DATA / "settings.json"
BG = "#f3f6fb"
INK = "#182a40"
MUTED = "#66758b"
BLUE = "#2563eb"


def saved_key_mappings(settings: dict) -> dict[str, dict[str, str]]:
    """Keep model settings independent; discard stale entries, not valid peers."""
    saved = settings.get("key_mappings", {})
    if not isinstance(saved, dict):
        saved = {}
    result = {target: {} for target in KEYMAP_TARGETS}
    for target in KEYMAP_TARGETS:
        overrides = saved.get(target, {})
        if not isinstance(overrides, dict):
            continue
        for source, destination in overrides.items():
            try:
                result[target].update(custom_keymap(target, {source: destination}))
            except (TypeError, ValueError):
                pass
    return result


def python_console() -> str:
    path = Path(sys.executable)
    return str(path.with_name("python.exe")) if path.name.lower() == "pythonw.exe" else str(path)


@dataclass(frozen=True)
class Conversion:
    game: Path
    name: str
    icon: Path | None
    output: Path
    sdk: Path
    toolchain: Path
    rom8: Path = DEFAULT_ROM8
    rome: Path = DEFAULT_ROME
    external_resources: bool = False
    target: str = "9288"
    display_scale: str | None = None
    crash_trace: bool = False
    trace_on_start: bool = False
    key_mapping: dict[str, str] | None = None

    def validate(self):
        inspect_game(self.game)
        encode_app_name(self.name)
        if self.output.suffix.lower() != ".exe":
            raise ValueError("输出文件必须以 .exe 结尾。")
        if self.output.resolve() == self.game.resolve():
            raise ValueError("不能覆盖原始 GAM。")
        profile = target_profile(self.target)
        display_scale(self.target, self.display_scale)
        normalize_keymap(self.target, self.key_mapping)
        if not (self.sdk / profile.sdk_directory).is_dir():
            raise ValueError(
                f"找不到 {profile.name} SDK 的 {profile.sdk_directory}，请在「编译环境」中配置。"
            )
        for name in ("clang", "llvm-objcopy", "ld.lld", "llvm-readelf"):
            if not any(p.is_file() for p in tool_candidates(self.toolchain, name)):
                raise ValueError(
                    f"工具链缺少本机可运行的 {name}，请检查编译环境路径。"
                    "Mac 需要对应处理器的原生 S1C33 工具链，不能使用 Windows .exe。"
                )
        for path in (self.rom8, self.rome):
            if not path.is_file() or path.stat().st_size != 2 * 1024 * 1024:
                raise ValueError(f"请在「编译环境」中配置用户自备的 2 MiB 固件：{path.name}")
        if not bundled_helper().is_file() and not shutil.which("gcc"):
            raise ValueError(
                "源码版需要宿主 C 编译器 gcc（Mac 可用 Xcode 命令行工具）；分发版已自带。"
            )
        icon_images(self.icon, target=self.target)

    def command(self, work: Path) -> list[str]:
        command = task_command(
            "cli",
            str(self.game),
            "--target",
            self.target.lower(),
            "--display-scale",
            display_scale(self.target, self.display_scale),
            "--app-name",
            self.name,
            "--output",
            str(self.output),
            "--sdk",
            str(self.sdk),
            "--toolchain",
            str(self.toolchain),
            "--work-dir",
            str(work),
            "--rom8",
            str(self.rom8),
            "--rome",
            str(self.rome),
        )
        if self.icon:
            command += ["--icon", str(self.icon)]
        if self.external_resources:
            command.append("--external-resources")
        if self.crash_trace or self.trace_on_start:
            command.append("--crash-trace")
        if self.trace_on_start:
            command.append("--trace-on-start")
        command += keymap_arguments(self.target, self.key_mapping)
        return command


class KeyMappingDialog:
    """Compile-time physical-key settings, not an in-game input capture tool."""

    def __init__(self, parent, target: str, mapping: dict[str, str], apply):
        self.target = target
        self.apply_callback = apply
        self.window = tk.Toplevel(parent)
        self.window.title(f"{target_profile(target).name} 按键映射 · GAMForge")
        self.window.geometry("580x620")
        self.window.minsize(480, 400)
        self.window.transient(parent)
        self.window.configure(bg="white")
        header = tk.Frame(self.window, bg="white", padx=18, pady=14)
        header.pack(fill="x")
        ttk.Label(
            header, text="实体按键 → A 系列游戏按键", font=("Microsoft YaHei UI", 12, "bold")
        ).pack(anchor="w")
        ttk.Label(
            header,
            text="保存为当前机型的转换默认值；重新转换 EXE 后生效。\n"
            "方向、确定、退出、电源及实体 Shift 保持固定。多个实体键可映射到同一功能。",
            wraplength=530,
            justify="left",
        ).pack(anchor="w", pady=(8, 0))
        body = tk.Frame(self.window, bg="white")
        body.pack(fill="both", expand=True, padx=18)
        canvas = tk.Canvas(body, bg="white", highlightthickness=0)
        scroll = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.configure(yscrollcommand=scroll.set)
        rows = ttk.Frame(canvas)
        page = canvas.create_window((0, 0), window=rows, anchor="nw")
        rows.columnconfigure(1, weight=1)
        rows.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(page, width=event.width))
        self.destination_labels = {
            key: f"{value.label} ({key})" for key, value in GUEST_KEYS.items()
        }
        self.destination_ids = {label: key for key, label in self.destination_labels.items()}
        self.variables = {}
        resolved = normalize_keymap(target, mapping)
        for index, key in enumerate(HOST_KEYS[target]):
            ttk.Label(rows, text=key.label).grid(
                row=index, column=0, sticky="w", padx=(0, 18), pady=5
            )
            variable = tk.StringVar(self.window, self.destination_labels[resolved[key.id]])
            self.variables[key.id] = variable
            combo = ttk.Combobox(
                rows,
                textvariable=variable,
                values=tuple(self.destination_labels.values()),
                state="readonly",
                width=30,
            )
            combo.grid(row=index, column=1, sticky="ew", pady=5)
        footer = ttk.Frame(self.window, padding=18)
        footer.pack(fill="x")
        ttk.Button(footer, text="恢复当前机型默认", command=self.reset).pack(side="left")
        ttk.Button(footer, text="应用", command=self.apply).pack(side="right")
        ttk.Button(footer, text="取消", command=self.window.destroy).pack(side="right", padx=8)
        self.window.bind("<Escape>", lambda _: self.window.destroy())
        self.window.grab_set()

    def reset(self):
        for key, destination in default_keymap(self.target).items():
            self.variables[key].set(self.destination_labels[destination])

    def apply(self):
        mapping = {
            key: self.destination_ids[variable.get()] for key, variable in self.variables.items()
        }
        if self.apply_callback(custom_keymap(self.target, mapping)):
            self.window.destroy()


class ConversionWorker:
    def __init__(self, events: queue.Queue):
        self.events = events
        self.cancelled = threading.Event()
        self.process = None
        self.lock = threading.Lock()

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            process = self.process
        if process and process.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=20,
                )
            else:
                # Each conversion owns its POSIX session. Stop the backend,
                # clang and linker too, not just the CLI that launched them.
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def run(self, config: Conversion):
        work = None
        try:
            config.validate()
            base = WORK / "jobs"
            base.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix="job-", dir=base))
            self.events.put(("logpath", str(work / "conversion.log")))
            if self.cancelled.is_set():
                self.events.put(("cancelled", None))
                return
            env = child_environment()
            with (work / "conversion.log").open("w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    config.command(work),
                    cwd=work,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    start_new_session=os.name != "nt",
                )
                with self.lock:
                    self.process = process
                if self.cancelled.is_set():
                    self.cancel()
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    self.events.put(("line", line))
                process.stdout.close()
                code = process.wait()
            if self.cancelled.is_set():
                self.events.put(("cancelled", None))
                return
            if code:
                raise RuntimeError(
                    f"编译器返回错误 {code}。请查看下方日志末尾；未生成新的有效 EXE。"
                )
            report = json.loads(
                config.output.with_suffix(".report.json").read_text(encoding="utf-8")
            )
            actual = hashlib.sha256(config.output.read_bytes()).hexdigest()
            if report.get("output_kf2_sha256") != actual:
                raise RuntimeError("输出校验失败，EXE 与转换报告不一致。")
            self.events.put(("success", report))
        except Exception as exc:
            self.events.put(("error", str(exc)))
        finally:
            with self.lock:
                self.process = None


class ConverterApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("GAMForge · GAM 原生重编译器")
        root.configure(bg=BG)
        root.geometry("1120x900")
        root.minsize(980, 860)
        self.events = queue.Queue()
        self.worker = None
        self.running = False
        self.last_output = None
        self.log_path = None
        self.icon_path = None
        self.close_after_stop = False
        self.start_time = 0
        self.saved_states = []
        self.auto_output = True
        self.setting_output = False
        self.game = tk.StringVar()
        self.name = tk.StringVar()
        self.output = tk.StringVar()
        settings = {}
        try:
            settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if not isinstance(settings, dict):
            settings = {}
        self.key_mappings = saved_key_mappings(settings)
        self.sdk = tk.StringVar(value=dependency_setting(settings.get("sdk"), DEFAULT_SDK))
        self.target = tk.StringVar(value=settings.get("target", "9288").lower())
        if self.target.get() not in TARGETS:
            self.target.set("9288")
        self.target_display = tk.StringVar(value=target_profile(self.target.get()).name)
        self.sdk_paths = {
            "9288": self.sdk.get(),
            "9288t": dependency_setting(
                settings.get("sdk9288t"),
                Path(os.environ.get("A9288T_SDK", DEPENDENCIES / "sdk9288t")),
            ),
            "9288s": dependency_setting(
                settings.get("sdk9288s"),
                Path(os.environ.get("A9288S_SDK", DEPENDENCIES / "sdk9288s")),
            ),
            "tsw600": dependency_setting(
                settings.get("sdktsw600", settings.get("sdk9288s")),
                Path(
                    os.environ.get(
                        "ATSW600_SDK", os.environ.get("A9288S_SDK", DEPENDENCIES / "sdk9288s")
                    )
                ),
            ),
        }
        self.current_target = self.target.get()
        self.sdk.set(self.sdk_paths[self.current_target])
        saved_scale = settings.get("display_scale9288t")
        self.display_scales = {target: profile.scale for target, profile in TARGETS.items()}
        # Keep an existing explicit choice when upgrading; only new or invalid
        # settings use the target's current default.
        if saved_scale in DISPLAY_SCALES["9288t"]:
            self.display_scales["9288t"] = saved_scale
        self.display_scale = tk.StringVar(value=self.display_scales[self.current_target])
        self.toolchain = tk.StringVar(
            value=dependency_setting(settings.get("toolchain"), DEFAULT_TOOLCHAIN)
        )
        self.rom8 = tk.StringVar(value=dependency_setting(settings.get("rom8"), DEFAULT_ROM8))
        self.rome = tk.StringVar(value=dependency_setting(settings.get("rome"), DEFAULT_ROME))
        self.external_resources = tk.BooleanVar(
            value=bool(settings.get("external_resources", False))
        )
        self.crash_trace = tk.BooleanVar(value=bool(settings.get("crash_trace", False)))
        self.trace_on_start = tk.BooleanVar(value=bool(settings.get("trace_on_start", False)))
        self.inputs = []
        self._style()
        self._layout()
        self.target.trace_add("write", lambda *_: self._target_changed())
        self.display_scale.trace_add("write", lambda *_: self._scale_changed())
        self._preview()
        self.name.trace_add("write", lambda *_: self._name_changed())
        self.output.trace_add("write", lambda *_: self._output_changed())
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self.drain)

    def _style(self):
        self.root.option_add("*Font", ("Microsoft YaHei UI", 10))
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "TButton", padding=(14, 8), background="#eaf0f9", foreground=INK, borderwidth=0
        )
        style.map("TButton", background=[("active", "#dce7f8")])
        style.configure(
            "Accent.TButton",
            background=BLUE,
            foreground="white",
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", "#cad5e8"), ("active", "#1d4ed8")],
            foreground=[("disabled", "#74839b")],
        )
        style.configure("TEntry", padding=7, fieldbackground="white", bordercolor="#dce3ed")
        style.configure(
            "Horizontal.TProgressbar", background=BLUE, troughcolor="#e9eef6", borderwidth=0
        )

    def label(self, parent, text="", size=10, color=INK, bold=False, **kwargs):
        return tk.Label(
            parent,
            text=text,
            bg=parent.cget("bg"),
            fg=color,
            font=("Microsoft YaHei UI", size, "bold" if bold else "normal"),
            **kwargs,
        )

    def card(self, parent):
        return tk.Frame(
            parent,
            bg="white",
            highlightbackground="#e0e7f0",
            highlightthickness=1,
            padx=22,
            pady=18,
        )

    def button(self, parent, text, command, **kwargs):
        widget = ttk.Button(parent, text=text, command=command, **kwargs)
        self.inputs.append(widget)
        return widget

    def _layout(self):
        # Extra host settings must remain reachable on 768/1080px displays
        # and with Windows DPI scaling. Never clip the conversion controls.
        viewport = tk.Canvas(self.root, bg=BG, highlightthickness=0)
        page_scroll = ttk.Scrollbar(self.root, orient="vertical", command=viewport.yview)
        page_scroll.pack(side="right", fill="y")
        viewport.pack(side="left", fill="both", expand=True)
        viewport.configure(yscrollcommand=page_scroll.set)
        shell = tk.Frame(viewport, bg=BG, padx=28, pady=20)
        page = viewport.create_window((0, 0), window=shell, anchor="nw")
        shell.bind("<Configure>", lambda _: viewport.configure(scrollregion=viewport.bbox("all")))
        viewport.bind("<Configure>", lambda event: viewport.itemconfigure(page, width=event.width))
        head = tk.Frame(shell, bg=BG)
        head.pack(fill="x", pady=(0, 18))
        self.label(head, "GAMForge", 23, bold=True).pack(side="left")
        self.label(
            head, "A 系列 GAM → BBK 9288 / T / S / 听说王600 原生程序", 10, color=MUTED
        ).pack(side="right", pady=9)
        content = tk.Frame(shell, bg=BG)
        content.pack(fill="x")
        content.columnconfigure(0, weight=1)
        left = self.card(content)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        left.columnconfigure(0, weight=1)
        self.label(left, "01   选择游戏", 12, bold=True).grid(row=0, column=0, sticky="w")
        self.button(left, "选择 GAM…", self.choose_game).grid(row=0, column=1, sticky="e")
        file_entry = ttk.Entry(left, textvariable=self.game, state="readonly")
        file_entry.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 7))
        self.inputs.append(file_entry)
        self.game_info = self.label(
            left,
            "支持 A 系列 C6502 GAM。原文件不会被修改。",
            9,
            color=MUTED,
            anchor="w",
            justify="left",
        )
        self.game_info.grid(row=2, column=0, columnspan=2, sticky="w")
        self.label(left, "02   程序名称", 12, bold=True).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(21, 8)
        )
        entry = ttk.Entry(left, textvariable=self.name)
        entry.grid(row=4, column=0, columnspan=2, sticky="ew")
        self.inputs.append(entry)
        self.name_hint = self.label(
            left, "写入桌面和窗口标题，最多 4 个汉字、15 个 GBK 字节。", 9, color=MUTED
        )
        self.name_hint.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.label(left, "03   输出文件", 12, bold=True).grid(
            row=6, column=0, sticky="w", pady=(21, 8)
        )
        self.button(left, "另存为…", self.choose_output).grid(
            row=6, column=1, sticky="e", pady=(15, 5)
        )
        entry = ttk.Entry(left, textvariable=self.output)
        entry.grid(row=7, column=0, columnspan=2, sticky="ew")
        self.inputs.append(entry)
        self.label(
            left,
            "桌面名称取 EXE 文件名；附带报告、ELF、MAP。\n"
            "9288/T/S 分类为「娱乐」，听说王600 为「游戏」。",
            9,
            color=MUTED,
            justify="left",
        ).grid(row=8, column=0, columnspan=2, sticky="w", pady=(7, 0))
        mode = ttk.Checkbutton(
            left, text="EXE＋外置资源文件（未压缩，按需缓存）", variable=self.external_resources
        )
        mode.grid(row=9, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.inputs.append(mode)
        self.label(left, "RES 放入 A:\\系统\\数据下的程序同名目录。", 9, color=MUTED).grid(
            row=10, column=0, columnspan=2, sticky="w"
        )
        self.label(left, "输出机型", 10, bold=True).grid(row=11, column=0, sticky="w", pady=(12, 0))
        target = ttk.Combobox(
            left,
            textvariable=self.target_display,
            values=tuple(profile.name for profile in TARGETS.values()),
            state="readonly",
            width=16,
        )
        target.bind("<<ComboboxSelected>>", lambda _: self._select_target())
        target.grid(row=11, column=1, sticky="e", pady=(12, 0))
        self.inputs.append(target)
        self.label(left, "画面缩放", 10, bold=True).grid(row=12, column=0, sticky="w", pady=(9, 0))
        self.scale_combo = ttk.Combobox(
            left,
            textvariable=self.display_scale,
            values=DISPLAY_SCALES[self.target.get()],
            state="readonly" if self.target.get() == "9288t" else "disabled",
            width=16,
        )
        self.scale_combo.grid(row=12, column=1, sticky="e", pady=(9, 0))
        self.inputs.append(self.scale_combo)
        self.target_hint = self.label(left, "", 9, color=MUTED)
        self.target_hint.grid(row=13, column=0, columnspan=2, sticky="w", pady=(5, 0))
        self._scale_changed()
        self.keymap_row = tk.Frame(left, bg="white")
        self.keymap_row.grid(row=14, column=0, columnspan=2, sticky="ew", pady=(9, 0))
        self.keymap_button = self.button(self.keymap_row, "按键映射…", self.configure_keys)
        self.keymap_button.pack(side="left")
        self.keymap_hint = self.label(self.keymap_row, "", 9, color=MUTED)
        self.keymap_hint.pack(side="left", padx=(10, 0))
        self._update_keymap_controls()
        debug = ttk.Checkbutton(
            left, text="包含崩溃追踪（游戏中按 D 开关）", variable=self.crash_trace
        )
        debug.grid(row=15, column=0, columnspan=2, sticky="w", pady=(9, 0))
        self.inputs.append(debug)
        debug_start = ttk.Checkbutton(
            left, text="从启动就开启追踪（会明显减速）", variable=self.trace_on_start
        )
        debug_start.grid(row=16, column=0, columnspan=2, sticky="w")
        self.inputs.append(debug_start)
        self.label(left, "触屏机型：点右上角 D；重启后保留 GAMDBG0/1.LOG。", 9, color=MUTED).grid(
            row=17, column=0, columnspan=2, sticky="w", pady=(3, 0)
        )
        right = self.card(content)
        right.grid(row=0, column=1, sticky="nsew")
        right.configure(width=285)
        self.label(right, "桌面图标预览", 12, bold=True).pack(anchor="w")
        self.large = tk.Label(right, bg="white")
        self.large.pack(pady=(17, 5))
        self.preview_name = self.label(right, "程序名称", 11, bold=True)
        self.preview_name.pack()
        smallrow = tk.Frame(right, bg="white")
        smallrow.pack(pady=(13, 8))
        self.small = tk.Label(smallrow, bg="white")
        self.small.pack(side="left", padx=(0, 10))
        self.icon_hint = self.label(smallrow, "", 9, color=MUTED, justify="left")
        self.icon_hint.pack(side="left")
        controls = tk.Frame(right, bg="white")
        controls.pack(fill="x", pady=(10, 0))
        self.button(controls, "替换图标…", self.choose_icon).pack(side="left", padx=(0, 6))
        self.button(controls, "默认", self.reset_icon).pack(side="left")
        self.icon_label = self.label(right, "使用默认图标", 9, color=MUTED, wraplength=230)
        self.icon_label.pack(pady=(8, 0))

        envhead = tk.Frame(shell, bg=BG)
        envhead.pack(fill="x", pady=(10, 5))
        self.env_button = ttk.Button(envhead, text="编译环境…", command=self.toggle_environment)
        self.env_button.pack(side="left")
        self.label(envhead, "按输出机型选择对应 SDK；不上传文件。", 9, color=MUTED).pack(
            side="left", padx=12
        )
        self.env_window = tk.Toplevel(self.root)
        self.env_window.withdraw()
        self.env_window.title("编译环境 · GAMForge")
        self.env_window.geometry("920x330")
        self.env_window.minsize(740, 310)
        self.env_window.transient(self.root)
        self.env_window.protocol("WM_DELETE_WINDOW", self.env_window.withdraw)
        self.env = self.card(self.env_window)
        self.env.pack(fill="both", expand=True)
        self.env.columnconfigure(1, weight=1)
        for i, (label, var) in enumerate(
            (
                ("当前机型 SDK", self.sdk),
                ("S1C33 工具链", self.toolchain),
                ("A 系列 8.BIN", self.rom8),
                ("A 系列 E.BIN", self.rome),
            )
        ):
            self.label(self.env, label, 9).grid(row=i, column=0, sticky="w", padx=(0, 10))
            item = ttk.Entry(self.env, textvariable=var)
            item.grid(row=i, column=1, sticky="ew", pady=3)
            self.inputs.append(item)
            self.button(
                self.env, "浏览…", lambda v=var, f=i >= 2: self.choose_dependency(v, f)
            ).grid(row=i, column=2, padx=(8, 0))
        self.label(
            self.env, "SDK 和固件由用户自行提供；不会上传。工具链 ABI 自动校验。", 9, color=MUTED
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Button(self.env, text="完成", command=self.env_window.withdraw).grid(row=4, column=2)

        action = self.card(shell)
        action.pack(fill="x", pady=(7, 10))
        bar = tk.Frame(action, bg="white")
        bar.pack(fill="x")
        self.status = self.label(bar, "准备就绪", 12, bold=True)
        self.status.pack(side="left")
        self.elapsed = self.label(bar, "", 9, color=MUTED)
        self.elapsed.pack(side="right")
        self.detail = self.label(
            action,
            "选择一个 GAM，确认名称和图标后开始转换。",
            9,
            color=MUTED,
            anchor="w",
            justify="left",
            wraplength=990,
        )
        self.detail.pack(fill="x", pady=(5, 9))
        self.progress = ttk.Progressbar(action, mode="indeterminate")
        self.progress.pack(fill="x")
        row = tk.Frame(action, bg="white")
        row.pack(fill="x", pady=(12, 0))
        self.convert_button = ttk.Button(
            row,
            text="一键转换为原生 EXE",
            style="Accent.TButton",
            command=self.convert,
            state="disabled",
        )
        self.convert_button.pack(side="left")
        self.cancel_button = ttk.Button(row, text="取消转换", command=self.cancel, state="disabled")
        self.cancel_button.pack(side="left", padx=8)
        self.folder_button = ttk.Button(
            row, text="打开输出目录", command=self.open_output, state="disabled"
        )
        self.folder_button.pack(side="right")
        self.log_button = ttk.Button(row, text="打开日志", command=self.open_log, state="disabled")
        self.log_button.pack(side="right", padx=8)

        self.label(shell, "转换日志", 10, bold=True).pack(anchor="w", pady=(0, 5))
        logframe = tk.Frame(shell, bg=BG)
        logframe.pack(fill="both", expand=True)
        self.log = tk.Text(
            logframe,
            height=7,
            bg="#142238",
            fg="#cbd9ee",
            insertbackground="white",
            relief="flat",
            font=("Consolas", 9),
            padx=12,
            pady=9,
            state="disabled",
            wrap="word",
        )
        self.log.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(logframe, command=self.log.yview)
        scroll.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=scroll.set)
        self.label(
            shell,
            "输出 EXE 运行于所选 BBK 机型，不是电脑程序。编译成功不代表完整兼容。",
            9,
            color=MUTED,
        ).pack(anchor="w", pady=(9, 0))

    def choose_game(self):
        path = filedialog.askopenfilename(
            parent=self.root,
            title="选择 A 系列 GAM",
            filetypes=[("GAM 游戏", "*.gam"), ("所有文件", "*.*")],
        )
        if path:
            self.load_game(Path(path))

    def load_game(self, path: Path):
        try:
            info = inspect_game(path)
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法读取游戏", str(exc), parent=self.root)
            return
        self.auto_output = True
        self.game.set(str(path.resolve()))
        self.name.set(default_app_name(path.stem))
        self.game_info.configure(
            text=f"文件 {info['size'] / 1024:.1f} KiB  ·  头部代码段 {info['code_size'] / 1024:.1f} KiB  ·  入口 ${info['entry']:04X}\n游戏标题：{info['title'] or '未提供'}"
        )
        self.status.configure(text="待转换", fg=INK)
        self.detail.configure(text="可修改名称、替换图标或选择其他输出位置。")
        self.convert_button.configure(state="normal")
        self._name_changed()

    def choose_output(self):
        current = Path(self.output.get()) if self.output.get() else WORK / "converted/game.exe"
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title=f"保存 {target_profile(self.target.get()).name} EXE",
            defaultextension=".exe",
            initialfile=current.name,
            initialdir=str(current.parent) if current.parent.exists() else str(Path.home()),
            filetypes=[("BBK 原生 EXE", "*.exe")],
        )
        if path:
            self.output.set(path)

    def choose_dependency(self, var, file=False):
        if file:
            path = filedialog.askopenfilename(
                parent=self.env_window, title="选择 A 系列固件", filetypes=[("固件", "*.bin *.BIN")]
            )
        else:
            path = filedialog.askdirectory(
                parent=self.env_window, title="选择编译依赖目录", initialdir=var.get()
            )
        if path:
            var.set(path)

    def choose_icon(self):
        path = filedialog.askopenfilename(
            parent=self.root,
            title="选择程序图标",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp *.ico *.webp"), ("所有文件", "*.*")],
        )
        if not path:
            return
        previous = self.icon_path
        self.icon_path = Path(path)
        try:
            self._preview()
        except Exception as exc:
            self.icon_path = previous
            messagebox.showerror("无法读取图标", str(exc), parent=self.root)

    def reset_icon(self):
        self.icon_path = None
        self._preview()

    def _select_target(self):
        """Display labels may be Chinese; never use them as CLI target IDs."""
        label = self.target_display.get()
        self.target.set(next(key for key, profile in TARGETS.items() if profile.name == label))

    def _target_changed(self):
        self.sdk_paths[self.current_target] = self.sdk.get()
        self.display_scales[self.current_target] = self.display_scale.get()
        self.current_target = self.target.get()
        self.sdk.set(self.sdk_paths[self.current_target])
        profile = target_profile(self.current_target)
        self.target_display.set(profile.name)
        self.scale_combo.configure(
            values=DISPLAY_SCALES[self.current_target],
            state="readonly" if self.current_target == "9288t" else "disabled",
        )
        self.display_scale.set(self.display_scales[self.current_target])
        self._scale_changed()
        self._update_keymap_controls()
        self._preview()

    def _update_keymap_controls(self):
        target = self.target.get()
        if target not in KEYMAP_TARGETS:
            self.keymap_row.grid_remove()
            return
        self.keymap_row.grid()
        count = len(self.key_mappings[target])
        self.keymap_hint.configure(text=f"已自定义 {count} 键" if count else "当前机型默认映射")

    def configure_keys(self):
        target = self.target.get()
        if self.running or target not in KEYMAP_TARGETS:
            return
        KeyMappingDialog(
            self.root,
            target,
            self.key_mappings[target],
            lambda mapping: self._apply_key_mapping(target, mapping),
        )

    def _apply_key_mapping(self, target, mapping):
        previous = self.key_mappings[target]
        self.key_mappings[target] = custom_keymap(target, mapping)
        try:
            self._save_settings()
        except OSError as exc:
            self.key_mappings[target] = previous
            messagebox.showerror("无法保存按键映射", str(exc), parent=self.root)
            return False
        self._update_keymap_controls()
        return True

    def _scale_changed(self):
        target = self.target.get()
        profile = target_profile(target)
        scale = display_scale(target, self.display_scale.get())
        width, height, _, _ = display_geometry(target, scale)
        self.target_hint.configure(
            text=f"{profile.width} × {profile.height} · {width} × {height} · {scale}"
            + (
                " 点对点居中"
                if scale == "1x"
                else " 图片四灰阶线性 · 文字清晰点阵"
                if scale == "1.5x-linear"
                else " 图片四灰阶锐利缩放 · 文字清晰点阵"
                if scale == "1.5x-sharp"
                else " 最近邻放大"
            )
            + (" · 上屏游戏 / 下屏软键盘" if target in TOUCH_TARGETS else "")
            + (" · 真机待验证" if target != "9288" else "")
        )

    def _preview(self):
        target = self.target.get()
        big, small = icon_images(self.icon_path, target=target)
        self.big_photo = ImageTk.PhotoImage(big.resize((160, 160), Image.Resampling.NEAREST))
        self.small_photo = ImageTk.PhotoImage(small.resize((32, 32), Image.Resampling.NEAREST))
        self.large.configure(image=self.big_photo)
        self.small.configure(image=self.small_photo)
        self.icon_label.configure(text=self.icon_path.name if self.icon_path else "使用默认图标")
        self.icon_hint.configure(
            text=(
                "32 × 32 双帧\n四灰阶 · "
                if target in TOUCH_TARGETS
                else "40 × 40 / 16 × 16\n四灰阶 · "
            )
            + ("保留系统边框" if target_profile(target).name == "9288" else "不加白框背景")
        )

    def _name_changed(self):
        preview = self.name.get() or "程序名称"
        self.preview_name.configure(text=preview if len(preview) <= 15 else preview[:15] + "…")
        try:
            size = len(encode_app_name(self.name.get()))
            self.name_hint.configure(text=f"{size} / 15 GBK 字节 · 最多 4 个汉字", fg=MUTED)
            if self.auto_output and self.game.get():
                stem = "".join(
                    "_" if c in '<>:"/\\|?*' else c for c in self.name.get().strip()
                ).rstrip(". ")
                if stem.upper().split(".")[0] in {
                    "CON",
                    "PRN",
                    "AUX",
                    "NUL",
                    *(f"COM{i}" for i in range(1, 10)),
                    *(f"LPT{i}" for i in range(1, 10)),
                }:
                    stem = "_" + stem
                self.setting_output = True
                try:
                    self.output.set(str(WORK / "converted" / ((stem or "GAM") + ".exe")))
                finally:
                    self.setting_output = False
        except ValueError as exc:
            self.name_hint.configure(text=str(exc), fg="#b42318")

    def _output_changed(self):
        if not self.setting_output:
            self.auto_output = False

    def toggle_environment(self):
        if self.env_window.state() == "withdrawn":
            self.env_window.deiconify()
            self.env_window.lift()
        else:
            self.env_window.withdraw()

    def append_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text)
        if int(self.log.index("end-1c").split(".")[0]) > 1500:
            self.log.delete("1.0", "300.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def convert(self):
        if self.running:
            return
        try:
            config = Conversion(
                Path(self.game.get()),
                self.name.get().strip(),
                self.icon_path,
                Path(self.output.get()).resolve(),
                Path(self.sdk.get()).resolve(),
                Path(self.toolchain.get()).resolve(),
                Path(self.rom8.get()).resolve(),
                Path(self.rome.get()).resolve(),
                external_resources=self.external_resources.get(),
                target=self.target.get(),
                display_scale=self.display_scale.get(),
                crash_trace=self.crash_trace.get(),
                trace_on_start=self.trace_on_start.get(),
                key_mapping=dict(self.key_mappings.get(self.target.get(), {})),
            )
            config.validate()
        except Exception as exc:
            messagebox.showerror("暂时无法转换", str(exc), parent=self.root)
            return
        if config.output.exists() and not messagebox.askyesno(
            "替换已有文件？",
            f"{config.output}\n\n转换成功后才替换现有 EXE 和同名编译报告。",
            parent=self.root,
        ):
            return
        try:
            self._save_settings()
        except OSError as exc:
            messagebox.showerror("无法保存编译设置", str(exc), parent=self.root)
            return
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.running = True
        self.start_time = time.monotonic()
        self.last_output = None
        self.saved_states = [(w, str(w.cget("state"))) for w in self.inputs]
        for w, _ in self.saved_states:
            w.configure(state="disabled")
        self.convert_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.folder_button.configure(state="disabled")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status.configure(text="正在转换", fg=BLUE)
        self.detail.configure(text="检查输入文件与编译环境…")
        self.worker = ConversionWorker(self.events)
        threading.Thread(target=self.worker.run, args=(config,), daemon=True).start()

    def _save_settings(self):
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text(
            json.dumps(
                dict(
                    sdk=self.sdk.get() if self.target.get() == "9288" else self.sdk_paths["9288"],
                    sdk9288t=self.sdk.get()
                    if self.target.get() == "9288t"
                    else self.sdk_paths["9288t"],
                    sdk9288s=self.sdk.get()
                    if self.target.get() == "9288s"
                    else self.sdk_paths["9288s"],
                    sdktsw600=self.sdk.get()
                    if self.target.get() == "tsw600"
                    else self.sdk_paths["tsw600"],
                    target=self.target.get(),
                    display_scale9288t=self.display_scale.get()
                    if self.target.get() == "9288t"
                    else self.display_scales["9288t"],
                    toolchain=self.toolchain.get(),
                    rom8=self.rom8.get(),
                    rome=self.rome.get(),
                    external_resources=self.external_resources.get(),
                    crash_trace=self.crash_trace.get(),
                    trace_on_start=self.trace_on_start.get(),
                    key_mappings={
                        target: custom_keymap(target, self.key_mappings[target])
                        for target in KEYMAP_TARGETS
                    },
                ),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def cancel(self):
        if self.worker and self.running:
            self.cancel_button.configure(state="disabled")
            self.detail.configure(text="正在停止本次编译及其子进程…")
            threading.Thread(target=self.worker.cancel, daemon=True).start()

    def finish(self):
        self.running = False
        self.progress.stop()
        self.cancel_button.configure(state="disabled")
        for widget, state in self.saved_states:
            widget.configure(state=state)
        self.convert_button.configure(state="normal" if self.game.get() else "disabled")
        if self.close_after_stop:
            self.root.destroy()

    def drain(self):
        for _ in range(250):
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "line":
                self.append_log(data)
                if data.startswith("[GAM9288_STAGE] "):
                    self.detail.configure(text=data.split("|", 1)[-1].strip())
            elif kind == "logpath":
                self.log_path = Path(data)
                self.log_button.configure(state="normal")
            elif kind == "success":
                self.finish()
                if self.close_after_stop:
                    return
                self.last_output = Path(data["output_kf2"])
                self.status.configure(text="转换完成", fg="#15803d")
                self.detail.configure(
                    text=f"{self.last_output.name} · {data['output_kf2_bytes'] / 1024:.1f} KiB · 校验通过\n"
                    + (
                        f"请安装资源到 {data['resource_install_directory']}{data['resource_file']}"
                        if data.get("external_resources")
                        else str(self.last_output)
                    )
                )
                self.progress.configure(mode="determinate", value=100)
                self.folder_button.configure(state="normal")
            elif kind in ("error", "cancelled"):
                self.finish()
                if self.close_after_stop:
                    return
                self.status.configure(
                    text="转换失败" if kind == "error" else "已取消",
                    fg="#b42318" if kind == "error" else MUTED,
                )
                self.progress.configure(mode="determinate", value=0)
                self.detail.configure(
                    text=data or "已停止本次任务。之前的 EXE 不会被未完成的编译覆盖。"
                )
                if data:
                    self.append_log("\n" + data + "\n")
        if self.running:
            self.elapsed.configure(text=f"已用时 {time.monotonic() - self.start_time:.0f} 秒")
        if not self.close_after_stop or self.running:
            self.root.after(80, self.drain)

    def open_output(self):
        if self.last_output:
            try:
                open_path(self.last_output.parent)
            except OSError as exc:
                messagebox.showerror("无法打开输出目录", str(exc), parent=self.root)

    def open_log(self):
        if self.log_path and self.log_path.exists():
            try:
                open_path(self.log_path)
            except OSError as exc:
                messagebox.showerror("无法打开日志", str(exc), parent=self.root)

    def close(self):
        if self.running:
            if messagebox.askyesno(
                "停止转换并关闭？", "当前转换还没有完成。是否停止编译后关闭窗口？", parent=self.root
            ):
                self.close_after_stop = True
                self.cancel()
        else:
            self.root.destroy()


def main():
    if os.name == "nt":
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    app = ConverterApp(root)
    if len(sys.argv) > 1:
        app.load_game(Path(sys.argv[1]))
    root.mainloop()


if __name__ == "__main__":
    main()
