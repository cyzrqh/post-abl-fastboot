#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PABL 伪回锁图形界面（NO_AVB GREEN/Locked）。

一个不用敲命令的桌面程序：探测设备、准备 noavb-rename GPT、生成刷写方案、
一键切换伪装 GREEN/Locked、验证伪回锁状态，并展示小米 / 红米 / 拯救者 / 红魔
各机型的支持情况。所有实际逻辑都调用 scripts/pseudo_relock.py。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
GUI_DIR = Path(__file__).resolve().parent
if FROZEN:
    REPO_ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent)).resolve()
    START_DIR = Path(sys.executable).resolve().parent
else:
    REPO_ROOT = GUI_DIR.parent
    START_DIR = REPO_ROOT
RUNTIME_DIR = GUI_DIR / "_runtime"
BACKEND = REPO_ROOT / "scripts" / "pseudo_relock.py"

if not FROZEN and RUNTIME_DIR.is_dir() and str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))
if FROZEN:
    _SCRIPTS_DIR = REPO_ROOT / "scripts"
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    # Imported here so PyInstaller bundles the backend modules (pure stdlib).
    import device_config as _device_config  # noqa: F401,E402
    import gpt_tool as _gpt_tool  # noqa: F401,E402
    import pseudo_relock as _pseudo_relock  # noqa: F401,E402
    import verify_oem_rot as _verify_oem_rot  # noqa: F401,E402

try:
    from PySide6.QtCore import QSettings, Qt, QThread, QTimer, Signal
    from PySide6.QtGui import QFont, QTextCursor
    from PySide6.QtWidgets import (
        QAbstractItemView,
        QApplication,
        QCheckBox,
        QComboBox,
        QFileDialog,
        QFormLayout,
        QFrame,
        QGridLayout,
        QGroupBox,
        QHBoxLayout,
        QHeaderView,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMessageBox,
        QPlainTextEdit,
        QPushButton,
        QScrollArea,
        QSizePolicy,
        QTableWidget,
        QTableWidgetItem,
        QTabWidget,
        QVBoxLayout,
        QWidget,
    )
except ImportError as exc:  # pragma: no cover - runtime guard
    _msg = (
        "缺少图形界面运行时 PySide6，程序无法启动。\n\n"
        "请在 pabl_fb 目录执行一次：\n"
        "  python -m pip install --target gui/_runtime PySide6-Essentials\n\n"
        f"详情：{exc}"
    )
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, _msg, "PABL 伪回锁工具 - 启动失败", 0x10)
        except Exception:  # noqa: BLE001
            pass
    sys.stderr.write(_msg + "\n")
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# backend helpers
# ---------------------------------------------------------------------------

def backend_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(exe)


_backend_patched = False


def _patch_backend_for_frozen() -> None:
    """Inside a PyInstaller exe there is no python.exe to spawn: run verify_oem_rot in-process."""
    global _backend_patched
    if _backend_patched:
        return
    import pseudo_relock as pr
    import verify_oem_rot

    orig_run_cmd = pr.run_cmd

    def frozen_run_cmd(cmd, timeout=60):  # noqa: ANN001
        cmd = [str(c) for c in cmd]
        if len(cmd) >= 2 and cmd[1].replace("\\", "/").endswith("verify_oem_rot.py"):
            buf = io.StringIO()
            old_argv = sys.argv
            sys.argv = ["verify_oem_rot.py", *cmd[2:]]
            rc = 1
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    rc = int(verify_oem_rot.main() or 0)
            except SystemExit as exc:
                rc = int(exc.code or 0) if not isinstance(exc.code, str) else 1
            except Exception as exc:  # noqa: BLE001
                buf.write(f"ERROR: verify_oem_rot failed: {exc}\n")
                rc = 1
            finally:
                sys.argv = old_argv
            return subprocess.CompletedProcess(cmd, rc, buf.getvalue(), "")
        return orig_run_cmd(cmd, timeout=timeout)

    pr.run_cmd = frozen_run_cmd
    _backend_patched = True


def run_backend_inprocess(args: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    try:
        _patch_backend_for_frozen()
        import pseudo_relock as pr
    except Exception as exc:  # noqa: BLE001
        return 1, f"ERROR: 无法加载内置后端：{exc}"
    rc = 1
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = int(pr.main(list(args)) or 0)
    except SystemExit as exc:
        rc = int(exc.code or 0) if not isinstance(exc.code, str) else 1
    except Exception as exc:  # noqa: BLE001
        buf.write(f"ERROR: {type(exc).__name__}: {exc}\n")
        rc = 1
    return rc, buf.getvalue()


def run_backend_sync(args: list[str], timeout: int = 120) -> tuple[int, str]:
    if FROZEN:
        return run_backend_inprocess(list(args))
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [backend_python(), str(BACKEND), *args],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            timeout=timeout,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        return -1, f"ERROR: {exc}"
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


class BackendJob(QThread):
    """Runs one pseudo_relock.py command in a worker thread."""

    done = Signal(int, str)

    def __init__(self, args: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._args = [str(a) for a in args]

    def run(self) -> None:  # noqa: D401
        rc, out = run_backend_sync(self._args, timeout=900)
        self.done.emit(rc, out)


# ---------------------------------------------------------------------------
# small widgets
# ---------------------------------------------------------------------------

class _DropEdit(QLineEdit):
    """QLineEdit that forwards dropped files/dirs to its FilePicker."""

    def __init__(self, picker: "FilePicker") -> None:
        super().__init__()
        self._picker = picker
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._picker.can_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self._picker.can_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        if self._picker.apply_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()


class FilePicker(QWidget):
    def __init__(
        self,
        caption: str,
        file_filter: str = "镜像 / 镜像包 (*.img *.bin *.elf *.mtd *.tar *.zip);;所有文件 (*.*)",
        mode: str = "open",
        placeholder: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.caption = caption
        self.file_filter = file_filter
        self.mode = mode  # open | save | dir
        self.setAcceptDrops(True)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.edit = _DropEdit(self)
        self.edit.setPlaceholderText(placeholder)
        self.button = QPushButton("浏览…")
        self.button.setFixedWidth(76)
        lay.addWidget(self.edit, 1)
        lay.addWidget(self.button)
        self.button.clicked.connect(self._browse)

    # --- drag & drop ---------------------------------------------------
    def _dropped_local_path(self, mime) -> str | None:
        if mime is None or not mime.hasUrls():
            return None
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if self.mode == "dir":
                if path.is_dir():
                    return str(path)
                if path.is_file():
                    return str(path.parent)
            elif path.is_file():
                return str(path)
        return None

    def can_drop(self, mime) -> bool:
        return self._dropped_local_path(mime) is not None

    def apply_drop(self, mime) -> bool:
        path = self._dropped_local_path(mime)
        if not path:
            return False
        self.edit.setText(path)
        self.edit.setToolTip(path)
        return True

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self.can_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self.can_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        if self.apply_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def _browse(self) -> None:
        start = self.edit.text().strip() or str(START_DIR)
        if self.mode == "dir":
            path = QFileDialog.getExistingDirectory(self, self.caption, start)
        elif self.mode == "save":
            path, _ = QFileDialog.getSaveFileName(self, self.caption, start, self.file_filter)
        else:
            path, _ = QFileDialog.getOpenFileName(self, self.caption, start, self.file_filter)
        if path:
            self.edit.setText(str(Path(path)))
            self.edit.setToolTip(path)

    def path(self) -> str:
        return self.edit.text().strip()


def hint_label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("hint")
    lbl.setWordWrap(True)
    return lbl


def short_error(out: str) -> str:
    """Turn a backend failure into one readable line for the UI banner."""
    if "Invalid usable LBA range" in out or "last_parti" in out and "outside usable" in out:
        return (
            "这个 gpt_main4.bin 是未展开的产线模板（缺少 LUN4 总扇区数 / last_parti 未展开），"
            "无法直接生成。请改用从设备读回的实际 GPT，或先用配套 patch4.xml 展开后再试。"
        )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return "未知错误，请查看运行日志。"
    for ln in reversed(lines):
        if ln.startswith("ERROR"):
            return ln[:260]
    return lines[-1][:260]


def banner_label(text: str = "等待操作") -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("banner")
    lbl.setWordWrap(True)
    lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lbl


STYLE = """
* {
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif;
    font-size: 10pt;
    color: #1f2937;
}
QMainWindow, QWidget#root { background: #f3f5f9; }
QWidget#page { background: #ffffff; }
QTabWidget::pane {
    border: 1px solid #e2e8f0;
    border-radius: 10px;
    background: #ffffff;
    top: -1px;
}
QTabBar::tab {
    background: transparent;
    padding: 9px 18px;
    margin-right: 4px;
    border: 1px solid transparent;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    color: #475569;
}
QTabBar::tab:selected {
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-bottom-color: #ffffff;
    color: #1d4ed8;
    font-weight: 600;
}
QTabBar::tab:hover:!selected { color: #1d4ed8; }
QGroupBox {
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 10px;
    margin-top: 14px;
    padding: 16px 12px 12px 12px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 14px;
    padding: 0 4px;
    color: #334155;
    font-weight: 600;
}
QLineEdit, QComboBox {
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    padding: 5px 8px;
    selection-background-color: #bfdbfe;
    selection-color: #1e293b;
}
QLineEdit:focus, QComboBox:focus { border: 1px solid #2563eb; }
QComboBox::drop-down { border: none; width: 22px; }
QPushButton {
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    padding: 6px 14px;
}
QPushButton:hover { background: #f1f5f9; }
QPushButton:pressed { background: #e2e8f0; }
QPushButton:disabled { color: #94a3b8; background: #f8fafc; border-color: #e2e8f0; }
QPushButton#primary {
    background: #2563eb; color: #ffffff; border: 1px solid #2563eb; font-weight: 600;
}
QPushButton#primary:hover { background: #1d4ed8; border-color: #1d4ed8; }
QPushButton#primary:disabled { background: #93c5fd; border-color: #93c5fd; color: #ffffff; }
QPushButton#danger {
    background: #dc2626; color: #ffffff; border: 1px solid #dc2626; font-weight: 600;
}
QPushButton#danger:hover { background: #b91c1c; border-color: #b91c1c; }
QPushButton#danger:disabled { background: #fca5a5; border-color: #fca5a5; color: #ffffff; }
QPlainTextEdit {
    background: #0f172a;
    color: #e2e8f0;
    border-radius: 8px;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 9.5pt;
    padding: 6px;
    border: 1px solid #1e293b;
}
QPlainTextEdit QScrollBar:vertical { background: #0f172a; width: 10px; }
QLabel#banner {
    border-radius: 8px;
    padding: 10px 12px;
    background: #eef2f7;
    color: #334155;
    font-weight: 600;
}
QLabel#hint { color: #64748b; font-size: 9.5pt; }
QLabel#title { font-size: 19pt; font-weight: 700; color: #0f172a; }
QLabel#subtitle { color: #64748b; font-size: 10pt; }
QTableWidget {
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    gridline-color: #eef2f6;
    background: #ffffff;
    alternate-background-color: #f8fafc;
}
QHeaderView::section {
    background: #f8fafc;
    border: none;
    border-bottom: 1px solid #e2e8f0;
    padding: 7px 8px;
    font-weight: 600;
    color: #334155;
}
QStatusBar { background: #f3f5f9; color: #475569; }
"""

BANNER_STYLES = {
    "idle": "background:#eef2f7;color:#334155;",
    "info": "background:#eff6ff;color:#1d4ed8;",
    "ok": "background:#ecfdf5;color:#047857;border:1px solid #a7f3d0;",
    "warn": "background:#fffbeb;color:#b45309;border:1px solid #fde68a;",
    "fail": "background:#fef2f2;color:#b91c1c;border:1px solid #fecaca;",
}


# ---------------------------------------------------------------------------
# main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PABL 伪回锁工具 · NO_AVB GREEN/Locked")
        self.resize(1280, 800)
        self.setMinimumSize(1080, 640)
        self.settings = QSettings("PABL-FB", "PseudoRelockGUI")
        self._job: BackendJob | None = None
        self._profiles: list[dict] = []
        self._pages: list[QWidget] = []
        self._tab_buttons: list[QPushButton] = []

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(18, 14, 18, 12)
        outer.setSpacing(10)

        # Header -----------------------------------------------------------
        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title = QLabel("PABL 伪回锁工具")
        title.setObjectName("title")
        subtitle = QLabel("NO_AVB GREEN / Locked · 小米 · 红米 · 拯救者 · 红魔 ｜ 骁龙 8 Gen 2 – 8 至尊")
        subtitle.setObjectName("subtitle")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box, 1)
        self.badge = QLabel("● 就绪")
        self.badge.setStyleSheet(
            "background:#ecfdf5;color:#047857;border:1px solid #a7f3d0;border-radius:12px;"
            "padding:5px 14px;font-weight:600;"
        )
        header.addWidget(self.badge, 0, Qt.AlignVCenter)
        outer.addLayout(header)

        # 左右布局：左边页签，右边运行日志 -----------------------------------
        body = QHBoxLayout()
        body.setSpacing(12)
        outer.addLayout(body, 1)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        body.addWidget(self.tabs, 1)

        # 精简版：只保留「生成刷写文件」一个窗口（GPT 已在生成刷写文件时自动生成）；
        # 分区刷入由用户拿到生成的文件后自行执行，因此不再提供设备探测/准备 GPT/执行回锁/验证/支持机型页。
        self._build_plan_page()

        # Log panel（界面右侧）-----------------------------------------------
        log_box = QGroupBox("运行日志")
        log_box.setFixedWidth(380)
        log_lay = QVBoxLayout(log_box)
        log_lay.setSpacing(6)
        log_hint = QLabel("所有操作输出都在这里，可保存为文本。")
        log_hint.setObjectName("hint")
        log_hint.setWordWrap(True)
        log_lay.addWidget(log_hint)
        log_btns = QHBoxLayout()
        log_btns.addStretch(1)
        btn_save_log = QPushButton("保存日志…")
        btn_clear_log = QPushButton("清空")
        btn_save_log.clicked.connect(self._save_log)
        btn_clear_log.clicked.connect(lambda: self.log.clear())
        log_btns.addWidget(btn_save_log)
        log_btns.addWidget(btn_clear_log)
        log_lay.addLayout(log_btns)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(6000)
        self.log.setPlaceholderText("选择左侧的功能并点击按钮后，这里会显示运行结果。")
        self.log.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        log_lay.addWidget(self.log, 1)
        body.addWidget(log_box, 0)

        self.statusBar().showMessage("就绪")

        # load data ---------------------------------------------------------
        self._load_profiles()
        self._apply_remembered_paths()

    # ------------------------------------------------------------------ tabs
    def _add_tab(self, widget: QWidget, name: str) -> None:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea{background:#ffffff;border:none;}")
        widget.setObjectName("page")
        scroll.setWidget(widget)
        self.tabs.addTab(scroll, name)

    # ------------------------------------------------------------ page: probe
    def _build_probe_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        box = QGroupBox("① 探测设备 / 判定是否已伪回锁")
        v = QVBoxLayout(box)
        v.setSpacing(10)
        v.addWidget(hint_label(
            "把设备连到电脑：开机状态请打开「USB 调试」；关机状态按住「音量下 + 电源键」进入 fastboot。\n"
            "本页只读取设备信息（fastboot getvar / adb getprop），不会写入或改动任何分区。"
        ))
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("序列号"))
        self.probe_serial = QLineEdit()
        self.probe_serial.setPlaceholderText("留空 = 自动识别已连接的唯一设备")
        self.probe_serial.setFixedWidth(260)
        row.addWidget(self.probe_serial)
        self.probe_live_btn = QPushButton("探测已连接设备")
        self.probe_live_btn.setObjectName("primary")
        self.probe_live_btn.clicked.connect(self._probe_live)
        self.probe_file_btn = QPushButton("导入 getvar 文本…")
        self.probe_file_btn.clicked.connect(self._probe_file)
        row.addWidget(self.probe_live_btn)
        row.addWidget(self.probe_file_btn)
        row.addStretch(1)
        v.addLayout(row)

        self.probe_banner = banner_label("等待探测：连接设备后点击「探测已连接设备」。")
        v.addWidget(self.probe_banner)
        self.probe_detail = QPlainTextEdit()
        self.probe_detail.setReadOnly(True)
        self.probe_detail.setFixedHeight(230)
        self.probe_detail.setPlaceholderText("探测结果摘要")
        v.addWidget(self.probe_detail)
        lay.addWidget(box)
        lay.addStretch(1)
        self._add_tab(page, "设备探测")

    # -------------------------------------------------------------- page: gpt
    def _build_gpt_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        box = QGroupBox("② 准备 noavb-rename GPT（LUN4）")
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignRight)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)

        self.gpt_src = FilePicker("选择原厂 gpt_main4.bin", "GPT 镜像 (*.bin);;所有文件 (*.*)",
                                  placeholder="线刷包里的 images/gpt_main4.bin（或 partition_table 里的模板）")
        self.gpt_slot = QComboBox()
        self.gpt_slot.addItem("保持原样（推荐）", "keep")
        self.gpt_slot.addItem("把激活槽切到 A", "a")
        self.gpt_slot.addItem("把激活槽切到 B", "b")
        self.gpt_slot.setFixedWidth(220)
        self.gpt_out = FilePicker("选择输出目录", mode="dir", placeholder="留空 = 输出到 gpt_main4.bin 所在目录")
        self.gpt_force = QCheckBox("允许覆盖已存在的输出文件")
        self.gpt_both = QCheckBox("同时生成 fastboot 可刷的 45056 字节双边镜像（推荐）")
        self.gpt_both.setChecked(True)

        form.addRow("原厂 gpt_main4.bin", self.gpt_src)
        form.addRow("激活槽位", self.gpt_slot)
        form.addRow("输出目录", self.gpt_out)
        opts = QHBoxLayout()
        opts.setSpacing(18)
        opts.addWidget(self.gpt_both)
        opts.addWidget(self.gpt_force)
        opts.addStretch(1)
        form.addRow("选项", opts)

        btns = QHBoxLayout()
        self.gpt_run_btn = QPushButton("生成 noavb-rename GPT")
        self.gpt_run_btn.setObjectName("primary")
        self.gpt_run_btn.clicked.connect(self._prepare_gpt)
        btns.addWidget(self.gpt_run_btn)
        btns.addStretch(1)
        form.addRow("", btns)

        self.gpt_banner = banner_label("尚未生成。产物：gpt_main4_noavb.bin / gpt_backup4_noavb.bin / Fastboot_GPT_both4_<槽位>.bin。")
        form.addRow("", self.gpt_banner)
        form.addRow("", hint_label(
            "工具会把 vbmeta_a→xbmeta_a、pvmfw_a/b→qvmfw_a/b 并重算全部 CRC，生成与 PABL-FB 匹配的分区表。\n"
            "小米 / 红米 / 拯救者 / 红魔（SM8750 / SM8735）通用的就是这一步。注意：红魔 9008 包里的 images/gpt_main4.bin 是未展开的产线模板（last_parti / 总扇区为空），需改用设备读回或已展开的 gpt_main4.bin。"
        ))
        lay.addWidget(box)
        lay.addStretch(1)
        self._add_tab(page, "准备 GPT")

    # ------------------------------------------------------------- page: plan
    def _build_plan_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        box = QGroupBox("生成伪回锁刷写文件（按分区命名，手动刷入）")
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignRight)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(9)

        self.plan_device = QComboBox()
        form.addRow("机型档案", self.plan_device)

        self.plan_uefi = FilePicker("选择 UEFI 固件镜像", placeholder="PABL-FB 的 UEFI 镜像（如 PABL-FB_NP05J_*.img，必需）")
        self.plan_boot = FilePicker("选择 boot.img", "镜像 (*.img);;所有文件 (*.*)", placeholder="原机 boot.img（必需，作尾随内核）")
        self.plan_abl = FilePicker("选择 abl.img（可选）", placeholder="可选：本机型官方 abl.img（2026-02 前旧版）；设备当前 abl 已支持 NO_AVB 时可留空不刷")
        self.plan_xbl = FilePicker("选择 xbl.img（可选）", "镜像 (*.img *.bin *.elf *.melf);;所有文件 (*.*)", placeholder="可选：本机型官方 xbl.img（仅少数必须配套 XBL 才能 NO_AVB 的机型需要）")
        self.plan_xbl_cfg = FilePicker("选择 xbl_config.img（可选）", "镜像 (*.img *.bin);;所有文件 (*.*)", placeholder="可选：与 xbl 同包配套时填写")
        self.plan_gpt = FilePicker("选择原厂 gpt_main4.bin", "GPT (*.bin);;所有文件 (*.*)", placeholder="必需：原厂 LUN4 GPT（生成 noavb-rename GPT 用）")
        self.plan_vbmeta = FilePicker("选择原厂 vbmeta_system.img（可选）", "镜像 (*.img);;所有文件 (*.*)", placeholder="可选：仅用于校验 OEM RoT 公钥，不刷入")

        self.plan_out = FilePicker("选择输出目录", mode="dir", placeholder="留空 = 输出到 UEFI 镜像所在目录")
        for label, w in (
            ("UEFI 镜像 *", self.plan_uefi),
            ("原厂 boot.img *", self.plan_boot),
            ("abl.img（可选）", self.plan_abl),
            ("xbl.img（可选）", self.plan_xbl),
            ("原厂 gpt_main4.bin *", self.plan_gpt),
            ("输出目录", self.plan_out),
        ):
            form.addRow(label, w)
        self.plan_disk_sectors = QLineEdit()
        self.plan_disk_sectors.setPlaceholderText(
            "可选：LUN4 总扇区数（如 1048576）——喂线刷包模板 gpt_main4.bin 时填实际容量以展开；留空则要求真机读回的主表"
        )
        form.addRow("LUN4 总扇区数（可选）", self.plan_disk_sectors)
        form.addRow("", hint_label("提示：文件可直接从资源管理器拖进上面的输入框（UEFI/boot/abl/xbl/gpt），输出目录可拖入文件夹；abl 留空则不生成 abl 文件。"))

        self.plan_opt_toggle = QPushButton("▸ 显示可选文件（xbl_config / 原厂 vbmeta_system）")
        self.plan_opt_toggle.setCheckable(True)
        self.plan_opt_toggle.setStyleSheet(
            "QPushButton{border:none;color:#2563eb;text-align:left;padding:4px 2px;font-weight:600;}"
            "QPushButton:hover{color:#1d4ed8;background:transparent;}"
        )
        form.addRow("", self.plan_opt_toggle)

        self.plan_opt_box = QWidget()
        opt_form = QFormLayout(self.plan_opt_box)
        opt_form.setContentsMargins(0, 0, 0, 0)
        opt_form.setLabelAlignment(Qt.AlignRight)
        opt_form.setHorizontalSpacing(12)
        opt_form.setVerticalSpacing(9)
        for label, w in (
            ("xbl_config.img", self.plan_xbl_cfg),
            ("原厂 vbmeta_system", self.plan_vbmeta),
        ):
            opt_form.addRow(label, w)
        self.plan_opt_box.setVisible(False)
        form.addRow("", self.plan_opt_box)

        def _toggle_opts(checked: bool) -> None:
            self.plan_opt_box.setVisible(checked)
            self.plan_opt_toggle.setText(
                ("▾ 收起可选文件（xbl_config / 原厂 vbmeta_system）" if checked
                 else "▸ 显示可选文件（xbl_config / 原厂 vbmeta_system）")
            )

        self.plan_opt_toggle.toggled.connect(_toggle_opts)

        self.plan_edl_gpt = QCheckBox("同时输出 EDL/9008 用主/备 GPT（gpt_main4_noavb.bin + gpt_backup4_noavb.bin）")
        form.addRow("", self.plan_edl_gpt)

        btns = QHBoxLayout()
        self.plan_run_btn = QPushButton("生成刷写文件")
        self.plan_run_btn.setObjectName("primary")
        self.plan_run_btn.clicked.connect(self._run_plan)
        btns.addWidget(self.plan_run_btn)
        btns.addStretch(1)
        form.addRow("", btns)
        self.plan_banner = banner_label(
            "会在输出目录下新建一个文件夹（单层平铺，无子目录、无刷写清单、无备份），"
            "内含按分区命名的文件：gpt_both4_noavb.bin（主备合一）/ boot_<槽位>_PABL-FB.img / "
            "kernel_boot_stock.img；abl 选填（设备当前 abl 已支持 NO_AVB 时可留空，否则选 2026-02 前旧版 abl），xbl 选填（提供时才有 xbl_<槽位>.img）。"
            "勾选 EDL 选项会额外保留 gpt_main4_noavb.bin + gpt_backup4_noavb.bin。只生成文件，不刷入设备。"
        )
        form.addRow("", self.plan_banner)
        lay.addWidget(box)
        lay.addStretch(1)
        self._add_tab(page, "生成刷写文件")

    # -------------------------------------------------------------- page: arm
    def _build_arm_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        box = QGroupBox("④ 一键切换到伪装 GREEN / Locked")
        v = QVBoxLayout(box)
        v.setSpacing(10)
        v.addWidget(hint_label(
            "前提：设备已刷入 PABL-FB（uefi + NO_AVB abl + noavb-rename GPT + 匹配的 boot），并且 fastboot 里显示已解锁。\n"
            "执行内容：读取 vb-mode → 若当前是 noavb-orange，就发送切换指令 → 设备屏幕弹出确认（音量+ / 电源键）→ 验证 OEM RoT。\n"
            "切换到绿色伪装后，系统会认为设备「已回锁」；设备实际上仍可被 PABL-FB 刷写，数据不会被清除。"
        ))
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("序列号"))
        self.arm_serial = QLineEdit()
        self.arm_serial.setPlaceholderText("留空 = 自动识别")
        self.arm_serial.setFixedWidth(240)
        row.addWidget(self.arm_serial)
        self.arm_dry_btn = QPushButton("先试运行（只看不改）")
        self.arm_dry_btn.clicked.connect(self._arm_dry)
        self.arm_go_btn = QPushButton("一键回锁（切换并验证）")
        self.arm_go_btn.setObjectName("danger")
        self.arm_go_btn.clicked.connect(self._arm_go)
        row.addWidget(self.arm_dry_btn)
        row.addWidget(self.arm_go_btn)
        row.addStretch(1)
        v.addLayout(row)
        self.arm_banner = banner_label("等待操作。")
        v.addWidget(self.arm_banner)
        v.addWidget(hint_label(
            "若当前 vb-mode 显示 noavb-orange，点击后设备屏幕会等待你确认，确认完成后程序会提示再点一次「一键回锁」验证。\n"
            "若提示 vb-mode 不是 noavb-*，说明设备还没装 PABL-FB，请先去「生成方案」按顺序刷写。"
        ))
        lay.addWidget(box)
        lay.addStretch(1)
        self._add_tab(page, "执行回锁")

    # ----------------------------------------------------------- page: verify
    def _build_verify_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        live_box = QGroupBox("⑤ 验证已连接设备")
        lv = QVBoxLayout(live_box)
        lv.setSpacing(10)
        lv.addWidget(hint_label(
            "设备开机并正常进入系统（已开 USB 调试），程序会通过 adb 读取 /proc/bootconfig，检查\n"
            "verifiedbootstate=green、vbmeta.device_state=locked、vbmeta.digest 为非零 sha256。"
        ))
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("序列号"))
        self.verify_serial = QLineEdit()
        self.verify_serial.setPlaceholderText("留空 = 自动识别")
        self.verify_serial.setFixedWidth(240)
        row.addWidget(self.verify_serial)
        self.verify_oem_ck = QCheckBox("同时运行 OEM RoT 校验（verify_oem_rot.py）")
        row.addWidget(self.verify_oem_ck)
        self.verify_live_btn = QPushButton("验证已连接设备")
        self.verify_live_btn.setObjectName("primary")
        self.verify_live_btn.clicked.connect(self._verify_live)
        row.addWidget(self.verify_live_btn)
        row.addStretch(1)
        lv.addLayout(row)
        self.verify_banner = banner_label("等待验证。")
        lv.addWidget(self.verify_banner)
        lay.addWidget(live_box)

        file_box = QGroupBox("离线验证 bootconfig 文件")
        ff = QFormLayout(file_box)
        ff.setLabelAlignment(Qt.AlignRight)
        ff.setHorizontalSpacing(12)
        ff.setVerticalSpacing(9)
        self.verify_file = FilePicker("选择 bootconfig / cmdline 文件", "文本 (*.txt *.cfg *.bootconfig);;所有文件 (*.*)",
                                      placeholder="例如从设备导出的 /proc/bootconfig")
        ff.addRow("bootconfig 文件", self.verify_file)
        self.verify_expect = QLineEdit()
        self.verify_expect.setPlaceholderText("可选：期望的 VBH sha256（64 位十六进制）")
        ff.addRow("期望 VBH", self.verify_expect)
        self.verify_stock = FilePicker("选择原厂 vbmeta_system.img（可选）", "镜像 (*.img);;所有文件 (*.*)", placeholder="可选：配合 OEM RoT 使用")
        ff.addRow("原厂 vbmeta_system", self.verify_stock)
        frow = QHBoxLayout()
        self.verify_file_oem_ck = QCheckBox("同时运行 OEM RoT 校验（需先选择序列号或已连接设备）")
        frow.addWidget(self.verify_file_oem_ck)
        self.verify_file_btn = QPushButton("验证文件")
        self.verify_file_btn.setObjectName("primary")
        self.verify_file_btn.clicked.connect(self._verify_file)
        frow.addWidget(self.verify_file_btn)
        frow.addStretch(1)
        ff.addRow("", frow)
        lay.addWidget(file_box)
        lay.addStretch(1)
        self._add_tab(page, "验证状态")

    # ----------------------------------------------------------- page: matrix
    def _build_matrix_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        self.matrix_note = QLabel()
        self.matrix_note.setWordWrap(True)
        self.matrix_note.setTextFormat(Qt.RichText)
        self.matrix_note.setStyleSheet(
            "background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px;color:#334155;"
        )
        self.matrix_note.setText(
            "<b>平台支持现状：</b>骁龙 8 至尊（SM8750）与 8s Gen 4（SM8735）已支持 NO_AVB GREEN 伪回锁；"
            "骁龙 8 Gen 2（SM8550，KailuaPkg）已接入，已建档 Redmi K60 Pro / Xiaomi Pad 6S Pro（伪回锁待真机验证）；"
            "骁龙 8+ Gen 1（SM8475）仅支持 AVB2 透传、不支持伪回锁；"
            "<span style='color:#b91c1c;'><b>骁龙 8 Gen 3（SM8650）与 8s Gen 3（SM8635）当前没有对应硅片层，暂不支持</b></span>。"
        )
        lay.addWidget(self.matrix_note)

        top = QHBoxLayout()
        top.addWidget(QLabel("已建档设备档案（来自 config/devices）"))
        top.addStretch(1)
        refresh = QPushButton("刷新列表")
        refresh.clicked.connect(self._load_profiles)
        top.addWidget(refresh)
        lay.addLayout(top)

        self.matrix = QTableWidget(0, 6)
        self.matrix.setHorizontalHeaderLabels(["机型档案", "厂商", "SoC", "NO_AVB", "伪回锁就绪度", "静态 VBH 摘要"])
        self.matrix.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.matrix.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.matrix.setAlternatingRowColors(True)
        self.matrix.verticalHeader().setVisible(False)
        header = self.matrix.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3, 4, 5):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        lay.addWidget(self.matrix, 1)
        lay.addWidget(hint_label(
            "提示：伪回锁就绪度为「就绪（首次需捕获 VBH）」的机型（含拯救者 TB522、红魔 10 系列、"
            "红魔电竞平板 3 Pro NP05J、Redmi K60 Pro / 小米 Pad 6S Pro）已可刷入伪回锁，"
            "但首次需要按方案提示用 pabld sync-vbh 或一次完整 OTA 捕获 VBH；"
            "其余支持 NO_AVB 的机型可按 docs/adaptation/new-device-guide.md 新建档案。"
        ))
        self._add_tab(page, "支持机型")

    # ------------------------------------------------------------ data load
    def _load_profiles(self) -> None:
        rc, out = run_backend_sync(["profiles", "--json"], timeout=60)
        profiles: list[dict] = []
        if rc == 0:
            try:
                profiles = json.loads(out)
            except json.JSONDecodeError:
                profiles = []
        self._profiles = profiles

        current = self.plan_device.currentData() if hasattr(self, "plan_device") else None
        self.plan_device.clear()
        fam_names = {"xiaomi": "小米 / 红米", "redmagic": "红魔", "legion": "拯救者"}
        readiness_names = {
            "non-noavb": "不支持伪回锁（仅 AVB2 透传）",
            "ready-static-vbh": "就绪（含静态 VBH 基线）",
            "ready-needs-vbh-capture": "就绪（首次需捕获 VBH）",
        }
        for p in profiles:
            no_avb = "NO_AVB" if p.get("supports_no_avb") else "不支持 NO_AVB"
            fam_cn = fam_names.get(p.get("family"), p.get("family") or "-")
            rd_cn = readiness_names.get(p.get("pseudo_relock"), p.get("pseudo_relock", ""))
            label = f"{p['profile']}  ·  {fam_cn}  ·  {p.get('soc', '')}  ·  {no_avb}  ·  {rd_cn}"
            self.plan_device.addItem(label, p["profile"])
        if not current:
            current = self.settings.value("last_profile", "")
        idx = self.plan_device.findData(current) if current else -1
        if idx < 0:
            for i, p in enumerate(profiles):
                if p.get("supports_no_avb"):
                    idx = i
                    break
        if idx >= 0:
            self.plan_device.setCurrentIndex(idx)

        matrix = getattr(self, "matrix", None)
        if matrix is not None:
            matrix.setRowCount(len(profiles))
            for r, p in enumerate(profiles):
                vals = [
                    p.get("profile", ""),
                    fam_names.get(p.get("family"), p.get("family") or "-"),
                    str(p.get("soc", "")),
                    "支持" if p.get("supports_no_avb") else "不支持",
                    readiness_names.get(p.get("pseudo_relock"), p.get("pseudo_relock", "")),
                    (p.get("vbh_digest_sha256") or "-"),
                ]
                for c, val in enumerate(vals):
                    item = QTableWidgetItem(str(val))
                    if c == 5 and len(str(val)) > 16:
                        item.setText(str(val)[:16] + "…")
                        item.setToolTip(str(val))
                    matrix.setItem(r, c, item)
            matrix.resizeRowsToContents()

    def _apply_remembered_paths(self) -> None:
        s = self.settings
        for attr, key in (
            ("probe_serial", "probe_serial"),
            ("arm_serial", "arm_serial"),
            ("verify_serial", "verify_serial"),
        ):
            val = s.value(key, "")
            widget = getattr(self, attr, None)
            if val and widget is not None:
                widget.setText(str(val))
        for attr, key in (
            ("gpt_src", "last_gpt"),
        ):
            val = s.value(key, "")
            widget = getattr(self, attr, None)
            if val and widget is not None:
                widget.edit.setText(str(val))

    def _remember(self, key: str, value: str) -> None:
        if value:
            self.settings.setValue(key, value)

    # ------------------------------------------------------------- job runner
    def _set_busy(self, busy: bool) -> None:
        self.badge.setText("● 运行中…" if busy else "● 就绪")
        self.badge.setStyleSheet(
            "background:#fffbeb;color:#b45309;border:1px solid #fde68a;border-radius:12px;padding:5px 14px;font-weight:600;"
            if busy else
            "background:#ecfdf5;color:#047857;border:1px solid #a7f3d0;border-radius:12px;padding:5px 14px;font-weight:600;"
        )
        for attr in (
            "probe_live_btn", "probe_file_btn", "gpt_run_btn", "plan_run_btn",
            "arm_dry_btn", "arm_go_btn", "verify_live_btn", "verify_file_btn",
        ):
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.setEnabled(not busy)

    def log_line(self, text: str) -> None:
        self.log.appendPlainText(text)
        self.log.moveCursor(QTextCursor.End)

    def run_job(self, args: list[str], title: str, on_done=None) -> None:
        if self._job is not None:
            QMessageBox.information(self, "请稍候", "上一个操作还在运行，请等它结束。")
            return
        self.log_line("")
        self.log_line(f"▶ {title}")
        self.log_line("$ pseudo_relock.py " + " ".join(args))
        self._set_busy(True)
        self.statusBar().showMessage(f"正在运行：{title}")
        job = BackendJob(args, self)
        self._job = job

        def finished(rc: int, out: str) -> None:
            text = out.rstrip("\r\n")
            if text:
                self.log_line(text)
            self.log_line(f"—— 结束（退出码 {rc}）——")
            self._job = None
            self._set_busy(False)
            self.statusBar().showMessage(f"完成：{title}（退出码 {rc}）")
            if on_done is not None:
                on_done(rc, out)

        job.done.connect(finished)
        job.start()

    def _save_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "保存日志", str(START_DIR / "pseudo_relock_log.txt"), "文本文件 (*.txt)")
        if path:
            Path(path).write_text(self.log.toPlainText(), encoding="utf-8")
            self.statusBar().showMessage(f"日志已保存：{path}")

    def set_banner(self, label: QLabel, text: str, level: str = "idle") -> None:
        label.setText(text)
        label.setStyleSheet(
            "border-radius:8px;padding:10px 12px;font-weight:600;" + BANNER_STYLES.get(level, BANNER_STYLES["idle"])
        )

    # ------------------------------------------------------------ probe logic
    def _probe_live(self) -> None:
        serial = self.probe_serial.text().strip()
        self._remember("probe_serial", serial)
        args = ["probe"]
        if serial:
            args += ["--serial", serial]
        self.set_banner(self.probe_banner, "正在探测设备…", "info")
        self.run_job(args, "探测已连接设备", self._on_probe_done)

    def _probe_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 getvar 文本", str(START_DIR), "文本 (*.txt *.log *.fb);;所有文件 (*.*)"
        )
        if path:
            self._probe_with_file(path)

    def _probe_with_file(self, path: str) -> None:
        self.set_banner(self.probe_banner, "正在分析 getvar 文本…", "info")
        self.run_job(["probe", "--vars-file", path], f"分析 getvar 文本：{Path(path).name}", self._on_probe_done)

    def _on_probe_done(self, rc: int, out: str) -> None:
        if rc != 0:
            self.set_banner(self.probe_banner, "探测失败：未找到设备或文件无效，请查看下方运行日志。", "fail")
            self.probe_detail.setPlainText(out.strip())
            return
        state = "unknown"
        m = re.search(r"Relock state\s*:\s*(.+)", out)
        if m:
            state = m.group(1).strip()
        summary = []
        for line in out.splitlines():
            if line.startswith(("Source", "Device", "Family", "Profile", "Relock state", "Next steps", "  - ")):
                summary.append(line)
        self.probe_detail.setPlainText("\n".join(summary) or out.strip())
        if state == "pseudo-relocked":
            self.set_banner(self.probe_banner, "检测结果：已处于伪回锁状态（伪装 GREEN / Locked）。", "ok")
        elif state == "no-pabl":
            self.set_banner(self.probe_banner, "检测结果：设备未安装 PABL-FB（或未进入 PABL 的 fastboot）。请先按「生成方案」刷写。", "warn")
        elif state in ("unlocked-orange", "unlocked", "orange"):
            self.set_banner(self.probe_banner, f"检测结果：{state}（尚未伪回锁）。可按「生成方案」刷入 PABL-FB 后在「执行回锁」切换。", "warn")
        else:
            self.set_banner(self.probe_banner, f"检测结果：{state}，详细判定请查看日志。", "info")

    # -------------------------------------------------------------- gpt logic
    def _prepare_gpt(self) -> None:
        src = self.gpt_src.path()
        if not src:
            QMessageBox.warning(self, "缺少文件", "请先选择原厂的 gpt_main4.bin。")
            return
        if not Path(src).is_file():
            QMessageBox.warning(self, "文件不存在", f"找不到文件：\n{src}")
            return
        self._remember("last_gpt", src)
        out_dir = self.gpt_out.path()
        args = ["prepare-gpt", "--gpt", src, "--slot", self.gpt_slot.currentData(), "--with-backup"]
        if out_dir:
            args += ["--out-dir", out_dir]
        if self.gpt_both.isChecked():
            args.append("--fastboot-both")
        if self.gpt_force.isChecked():
            args.append("--force")
        self.set_banner(self.gpt_banner, "正在解析 GPT 并生成 noavb-rename 分区表…", "info")
        self.run_job(args, "生成 noavb-rename GPT", self._on_gpt_done)

    def _on_gpt_done(self, rc: int, out: str) -> None:
        if rc != 0:
            self.set_banner(self.gpt_banner, "生成失败：" + short_error(out), "fail")
            return
        slot_m = re.search(r"Active slot\s*:\s*(\S+)", out)
        ren_m = re.search(r"Renamed\s*:\s*(.+)", out)
        parts = ["生成完成 ✔"]
        if slot_m:
            parts.append(f"激活槽 {slot_m.group(1)}")
        if ren_m:
            parts.append("重命名 " + ren_m.group(1).strip())
        parts.append("产物已写入输出目录，详见日志。")
        self.set_banner(self.gpt_banner, "  ".join(parts), "ok")

    # ------------------------------------------------------ bundle logic
    def _run_plan(self) -> None:
        device = self.plan_device.currentData()
        if not device:
            QMessageBox.warning(self, "缺少机型", "没有可用的机型档案，请确认 config/devices 下有设备配置。")
            return
        for label, picker in (
            ("UEFI 镜像", self.plan_uefi),
            ("原厂 boot.img", self.plan_boot),
            ("原厂 gpt_main4.bin", self.plan_gpt),
        ):
            p = picker.path()
            if not p:
                QMessageBox.warning(self, "缺少必需文件", f"请选择 {label}。")
                return
            if not Path(p).is_file():
                QMessageBox.warning(self, "文件不存在", f"{label} 不存在：\n{p}")
                return
        out_dir = self.plan_out.path()
        if out_dir and not Path(out_dir).is_dir():
            QMessageBox.warning(self, "目录不存在", f"输出目录不存在：\n{out_dir}")
            return
        args = [
            "bundle", "--device", device,
            "--uefi", self.plan_uefi.path(),
            "--boot", self.plan_boot.path(),
            "--gpt", self.plan_gpt.path(),
        ]
        for flag, picker in (
            ("--abl", self.plan_abl),
            ("--xbl", self.plan_xbl),
            ("--xbl-config", self.plan_xbl_cfg),
            ("--stock-vbmeta", self.plan_vbmeta),
        ):
            p = picker.path()
            if p:
                if not Path(p).is_file():
                    QMessageBox.warning(self, "文件不存在", f"找不到文件：\n{p}")
                    return
                args += [flag, p]
        if self.plan_edl_gpt.isChecked():
            args.append("--with-edl-gpt")
        ds_text = self.plan_disk_sectors.text().strip()
        if ds_text:
            if not ds_text.isdigit() or int(ds_text) <= 0:
                QMessageBox.warning(self, "参数错误", "LUN4 总扇区数必须是正整数（例如本机 TB322 为 1048576）。")
                return
            args += ["--disk-sectors", ds_text]
        if out_dir:
            args += ["--out-dir", out_dir]
        self._remember("last_profile", str(device))
        self.set_banner(self.plan_banner, "正在生成伪回锁刷写文件…", "info")
        self.run_job(args, f"生成伪回锁刷写文件（{device}）", self._on_plan_done)

    def _on_plan_done(self, rc: int, out: str) -> None:
        if rc != 0:
            self.set_banner(self.plan_banner, "生成失败：" + short_error(out), "fail")
            return
        m = re.search(r"伪回锁刷写文件(?:包)?已生成：(.+)", out)
        where = m.group(1).strip() if m else "输出目录"
        self.set_banner(
            self.plan_banner,
            f"刷写文件已生成 ✔ 输出文件夹：{where}（单层平铺，按分区命名；工具不会自动刷入设备）。",
            "ok",
        )

    # -------------------------------------------------------------- arm logic
    def _arm_dry(self) -> None:
        serial = self.arm_serial.text().strip()
        self._remember("arm_serial", serial)
        args = ["arm"]
        if serial:
            args += ["--serial", serial]
        self.set_banner(self.arm_banner, "正在读取当前 vb-mode…", "info")
        self.run_job(args, "试运行（只读）", self._on_arm_dry)

    def _on_arm_dry(self, rc: int, out: str) -> None:
        if rc != 0:
            self.set_banner(self.arm_banner, "读取失败：" + short_error(out), "fail")
            return
        self.set_banner(self.arm_banner, "试运行完成，当前状态与将要执行的命令见日志。", "ok")

    def _arm_go(self) -> None:
        serial = self.arm_serial.text().strip()
        self._remember("arm_serial", serial)
        args = ["arm"]
        if serial:
            args += ["--serial", serial]
        self.set_banner(self.arm_banner, "正在读取设备序列号并检查 vb-mode…", "info")
        self.run_job(args, "回锁前检查（自动读取序列号）", self._on_arm_precheck)

    def _on_arm_precheck(self, rc: int, out: str) -> None:
        if rc != 0:
            self.set_banner(self.arm_banner, "无法开始回锁：" + short_error(out), "fail")
            return
        m = re.search(r"Device serial:\s*(\S+)", out)
        if not m:
            self.set_banner(self.arm_banner, "未读取到设备序列号，请连接设备后重试。", "fail")
            return
        serial = m.group(1)
        self.arm_serial.setText(serial)
        self._remember("arm_serial", serial)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("确认切换为伪装 GREEN / Locked")
        box.setText(
            f"即将对设备 {serial} 执行：\n\n"
            "  oem noavb-orange 0   （把真实 ORANGE 切换为伪装 GREEN/Locked）\n"
            "  oem verify-oem-rot  （验证 OEM RoT 是否通过）\n\n"
            "设备屏幕会弹出确认提示，请用 音量+ / 电源键 确认。\n"
            "确认继续吗？"
        )
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
        box.setDefaultButton(QMessageBox.Cancel)
        if box.exec() != QMessageBox.Yes:
            self.set_banner(self.arm_banner, "已取消回锁操作。", "idle")
            return
        self.set_banner(self.arm_banner, "正在执行回锁，请留意设备屏幕确认提示…", "info")
        self.run_job(
            ["arm", "--apply", "--serial", serial, "--confirm-serial", serial],
            f"执行伪回锁（{serial}）",
            self._on_arm_apply,
        )

    def _on_arm_apply(self, rc: int, out: str) -> None:
        if rc == 0 and "PASS:" in out:
            self.set_banner(self.arm_banner, "回锁成功 ✔ 设备已伪装为 GREEN / Locked，且 OEM RoT 校验通过。", "ok")
        elif rc == 0 and "Confirm the prompt" in out:
            self.set_banner(self.arm_banner, "已发送切换指令：请在设备屏幕上用 音量+ / 电源键 确认，然后等设备重启回来再点一次「一键回锁」完成验证。", "warn")
        else:
            self.set_banner(self.arm_banner, "回锁未通过：" + short_error(out), "fail")

    # ----------------------------------------------------------- verify logic
    def _verify_args_common(self, args: list[str], run_oem_rot: bool) -> None:
        if run_oem_rot:
            args.append("--run-oem-rot")
            stock = self.verify_stock.path()
            if stock:
                args += ["--stock-vbmeta", stock]

    def _verify_live(self) -> None:
        serial = self.verify_serial.text().strip()
        self._remember("verify_serial", serial)
        args = ["verify"]
        if serial:
            args += ["--serial", serial]
        self._verify_args_common(args, self.verify_oem_ck.isChecked())
        self.set_banner(self.verify_banner, "正在通过 adb 读取 /proc/bootconfig 并验证…", "info")
        self.run_job(args, "验证已连接设备", self._on_verify_done)

    def _verify_file(self) -> None:
        path = self.verify_file.path()
        if not path:
            QMessageBox.warning(self, "缺少文件", "请选择 bootconfig / cmdline 文件。")
            return
        if not Path(path).is_file():
            QMessageBox.warning(self, "文件不存在", f"找不到文件：\n{path}")
            return
        args = ["verify", "--bootconfig-file", path]
        expect = self.verify_expect.text().strip()
        if expect:
            args += ["--expect-vbh", expect]
        self._verify_args_common(args, self.verify_file_oem_ck.isChecked())
        self.set_banner(self.verify_banner, "正在验证 bootconfig 文件…", "info")
        self.run_job(args, f"验证文件：{Path(path).name}", self._on_verify_done)

    def _on_verify_done(self, rc: int, out: str) -> None:
        if "RESULT: PASS" in out:
            self.set_banner(self.verify_banner, "验证通过 ✔ 设备处于伪装 GREEN / Locked，bootconfig 检查全部满足。", "ok")
        elif rc == 0:
            self.set_banner(self.verify_banner, "验证通过 ✔", "ok")
        else:
            fails = [ln.strip() for ln in out.splitlines() if "[FAIL]" in ln]
            detail = fails[0] if fails else short_error(out)
            self.set_banner(self.verify_banner, f"验证未通过：{detail}", "fail")


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def run_selftest(out_path: str) -> int:
    """Hidden diagnostic (--selftest FILE): exercise the backend the same way the buttons do."""
    import os as _os
    import tempfile

    lines: list[str] = []
    ok = True
    tmp = Path(tempfile.mkdtemp(prefix="pabl_exe_selftest_"))
    try:
        rc, out = run_backend_sync(["profiles", "--json"])
        data = json.loads(out) if rc == 0 else []
        lines.append(f"profiles rc={rc} count={len(data)}")
        ok = ok and rc == 0 and len(data) >= 8

        fb = tmp / "dada.fb"
        fb.write_text(
            "(bootloader) product: dada\n(bootloader) model: Xiaomi 15\n(bootloader) unlocked: yes\n"
            "(bootloader) vb-mode: noavb-green\n(bootloader) pabl-fb-device: sm8750/xiaomi-dada\n"
            "(bootloader) oem-rot-status: ok\n(bootloader) serialno: TESTSERIAL01\nFinished. total time: 0.050s\n",
            encoding="utf-8",
        )
        rc, out = run_backend_sync(["probe", "--vars-file", str(fb)])
        lines.append(f"probe rc={rc} pseudo-relocked={'pseudo-relocked' in out}")
        ok = ok and rc == 0 and "pseudo-relocked" in out

        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import gpt_tool as gt

        names = ["vbmeta_a", "vbmeta_b", "pvmfw_a", "pvmfw_b", "boot_a", "boot_b", "super", "misc"]
        entries = []
        lba = 10
        for i in range(16):
            if i < len(names):
                name = names[i]
                tg = bytes.fromhex("77030cd46c0b42bb8ed137e5a88baa34")
                if name.endswith("_b"):
                    tg = gt.INACTIVE_TYPE_GUID
                elif name == "vbmeta_a":
                    tg = gt.VBMETA_ACTIVE_TYPE_GUID
                if name == "vbmeta_a":
                    attrs = 0
                elif name.endswith("_b"):
                    attrs = (1 << 48) | (7 << 51) | (1 << 54)
                else:
                    attrs = (1 << 50) | (1 << 48) | (7 << 51) | (1 << 54)
                entries.append(gt.GptEntry(i, tg, _os.urandom(16), lba, lba + 7, attrs, gt.encode_gpt_name(name), b""))
                lba += 8
            else:
                entries.append(gt.GptEntry(i, b"\x00" * 16, b"\x00" * 16, 0, 0, 0, gt.encode_gpt_name(""), b""))
        sec = 4096
        gpt = gt.GptImage(kind="main", sector_size=sec, pmbr_sector=b"\x00" * 510 + b"\x55\xAA",
                          signature=b"EFI PART", revision=0x00010000, header_size=92, header_crc32=0, reserved=0,
                          current_lba=1, backup_lba=1000, first_usable_lba=10, last_usable_lba=900,
                          disk_guid=_os.urandom(16), part_entry_lba=2, num_part_entries=16, part_entry_size=128,
                          part_array_crc32=0, header_tail=b"", entries=entries,
                          array_trailing_padding=b"\x00" * (sec - 16 * 128), raw_size=sec * 3)
        gpt.recompute_crcs()
        gpt_path = tmp / "gpt_main4.bin"
        gpt_path.write_bytes(gpt.serialize())
        out_dir = tmp / "out"
        rc, out = run_backend_sync(["prepare-gpt", "--gpt", str(gpt_path), "--slot", "keep", "--out-dir", str(out_dir),
                                    "--with-backup", "--fastboot-both"])
        files = sorted(x.name for x in out_dir.iterdir()) if out_dir.is_dir() else []
        lines.append(f"prepare-gpt rc={rc} files={files}")
        if rc != 0:
            lines.append("  detail: " + out.strip()[-600:])
        ok = ok and rc == 0 and "Fastboot_GPT_both4_A.bin" in files

        digest = "9f19a3374426126239c565ceccf1bd496bb572832c4c5bc187f4860f68930ad4"
        bc = tmp / "bootconfig"
        bc.write_text(
            "androidboot.verifiedbootstate = green\nandroidboot.vbmeta.device_state = locked\n"
            f"androidboot.vbmeta.size = 18496\nandroidboot.vbmeta.digest = {digest}\n", encoding="utf-8")
        rc, out = run_backend_sync(["verify", "--bootconfig-file", str(bc), "--expect-vbh", digest])
        lines.append(f"verify rc={rc} pass={'RESULT: PASS' in out}")
        ok = ok and rc == 0 and "RESULT: PASS" in out

        rc, out = run_backend_sync(["verify", "--bootconfig-file", str(bc), "--expect-vbh", digest,
                                    "--run-oem-rot", "--serial", "TESTSERIAL"])
        lines.append(f"verify+oem-rot rc={rc} oemrot_ran={'verify_oem_rot failed' in out or 'No fastboot or adb device' in out}")
        ok = ok and "verify_oem_rot failed" in out
    except Exception as exc:  # noqa: BLE001
        ok = False
        lines.append(f"EXCEPTION {type(exc).__name__}: {exc}")
    lines.append("SELFTEST " + ("PASS" if ok else "FAIL"))
    Path(out_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--screenshot", default="")
    parser.add_argument("--page", type=int, default=0)
    parser.add_argument("--selftest", default="")
    ns, _ = parser.parse_known_args(argv)
    if ns.selftest:
        return run_selftest(ns.selftest)

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    app.setFont(QFont("Microsoft YaHei UI", 10))
    win = MainWindow()
    win.tabs.setCurrentIndex(max(0, min(ns.page, win.tabs.count() - 1)))
    win.show()

    if ns.screenshot:
        def capture() -> None:
            win.grab().save(ns.screenshot)
            app.quit()
        QTimer.singleShot(500, capture)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
