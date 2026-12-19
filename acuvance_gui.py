#!/usr/bin/env python3
"""
acuvance_gui.py - Native PySide6 desktop UI for open-acuvance-updater (macOS / Linux)

Uses standard OS widgets (follows system light/dark mode) with a fixed window size
across both Basic (guided wizard) and Advanced (single-window utility) modes.
All serial/protocol logic is delegated to acuvance_core.py.

Requires: pip install pyserial PySide6
"""
import os
import sys
import threading
import time

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from acuvance_core import (
    CancelledError,
    FlashError,
    Link,
    SessionLog,
    check_compatibility,
    check_kit,
    describe_id,
    flash,
    format_model_name,
    list_serial_ports,
    open_serial,
    prepare_firmware,
    wait_for_device,
)

WINDOW_W = 680
WINDOW_H = 480

DOT_COLORS = {
    "idle": "#888888",
    "ok": "#2E7D32",
    "warn": "#B26A00",
    "err": "#C62828",
}


def make_mono_font(size_delta=0):
    f = QFontDatabase.systemFont(QFontDatabase.FixedFont)
    if size_delta and f.pointSize() > 0:
        f.setPointSize(max(9, f.pointSize() + size_delta))
    return f


def make_dot_label():
    lbl = QLabel("●")
    lbl.setFixedWidth(14)
    lbl.setAlignment(Qt.AlignCenter)
    set_dot(lbl, "idle")
    return lbl


def set_dot(lbl, state):
    color = DOT_COLORS.get(state, DOT_COLORS["idle"])
    lbl.setStyleSheet(f"color: {color};")


def make_separator():
    line = QFrame()
    line.setFrameShape(QFrame.HLine)
    line.setFrameShadow(QFrame.Sunken)
    return line


# ----------------------------------------------------------------------------- worker
class SerialWorker(QThread):
    log_line = Signal(str)
    progress = Signal(int, int)
    kit_result = Signal(bool, str, object)       # ok, message, seen_device
    device_result = Signal(bool, str, object, object)  # ok, message, kind, ident
    presence_result = Signal(bool, object)       # present, kind_or_err
    flash_result = Signal(bool, str, object)     # ok, message, new_ident

    def __init__(self, action, port, fw=None, stop_event=None, parent=None):
        super().__init__(parent)
        self.action = action
        self.port = port
        self.fw = fw
        self.stop_event = stop_event or threading.Event()

    def run(self):
        log = SessionLog(on_line=self.log_line.emit)
        ser = None
        try:
            ser = open_serial(self.port)
            link = Link(ser, log=log)

            if self.action == "check_kit":
                seen = check_kit(link)
                self.kit_result.emit(True, "Update kit responded (19200 8N1 echo OK).", seen)

            elif self.action == "probe":
                kind = wait_for_device(link, timeout=60.0, stop_event=self.stop_event)
                ident = link.identify()
                log.write(f"DEVICE kind={kind} {describe_id(ident)}")
                self.device_result.emit(True, f"Detected {kind}.", kind, ident)

            elif self.action == "check_device":
                kind = None
                for _ in range(2):
                    if self.stop_event.is_set():
                        return
                    kind = link.probe()
                    if kind:
                        break
                    time.sleep(0.1)
                self.presence_result.emit(kind is not None, kind)

            elif self.action == "flash":
                log.write("FLASH START")
                flash(
                    link,
                    self.fw["frames"],
                    on_progress=lambda i, total: self.progress.emit(i, total),
                )
                log.write("FLASH TRANSFER COMPLETE")
                time.sleep(1.5)
                try:
                    wait_for_device(link, timeout=20.0)
                    new_ident = link.identify()
                    log.write(f"POST-FLASH {describe_id(new_ident)}")
                    self.flash_result.emit(True, "Transfer complete and device verified.", new_ident)
                except FlashError as verify_err:
                    log.write(f"POST-FLASH VERIFY WARNING: {verify_err}")
                    self.flash_result.emit(
                        True,
                        f"Transfer completed, but post-flash check did not complete: {verify_err}",
                        None,
                    )

        except CancelledError:
            if self.action == "probe":
                self.device_result.emit(False, "Detection cancelled.", None, None)
        except Exception as e:
            if self.action == "check_device":
                self.presence_result.emit(False, str(e))
                return
            log.write(f"ERROR: {e}")
            if self.action == "check_kit":
                self.kit_result.emit(False, str(e), None)
            elif self.action == "probe":
                self.device_result.emit(False, str(e), None, None)
            elif self.action == "flash":
                self.flash_result.emit(False, str(e), None)
        finally:
            if ser is not None:
                ser.close()
            log.close()


# ----------------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Open Acuvance Updater")
        self.setFixedSize(WINDOW_W, WINDOW_H)

        # Shared application state
        self.worker = None
        self.presence_worker = None
        self.presence_stop_event = None
        self.stop_event = None
        self.is_flashing = False
        self.kit_ok = False
        self.fw = None
        self.device_kind = None
        self.device_ident = None
        self.compat_ok = False
        self.compat_msg = ""
        self.log_buffer = []
        self._last_ports = []
        self._port_is_cp2102 = {}
        self._auto_tested_port = None
        self._poll_tick = 0

        self._build_ui()
        self._refresh_ports(reason="init")
        self._sync_ui()

        # Passively monitor serial port list for plug/unplug events (does not open ports).
        self.port_monitor_timer = QTimer(self)
        self.port_monitor_timer.setInterval(1000)
        self.port_monitor_timer.timeout.connect(self._poll_ports)
        self.port_monitor_timer.start()
        QTimer.singleShot(150, lambda: self._maybe_auto_test_kit(reason="startup"))

    # ------------------------------------------------------------------ UI build
    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        main_layout = QVBoxLayout(root)
        main_layout.setContentsMargins(16, 12, 16, 12)
        main_layout.setSpacing(10)

        # Header bar with mode toggle
        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        title = QLabel("Open Acuvance Updater")
        title_font = QFont(title.font())
        title_font.setPointSize(max(13, title_font.pointSize() + 2))
        title_font.setBold(True)
        title.setFont(title_font)
        subtitle = QLabel("Unofficial utility · XARVIS XX / S.BUS adapter · No warranty")
        subtitle.setEnabled(False)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box)
        header.addStretch(1)

        self.btn_mode_basic = QPushButton("Basic")
        self.btn_mode_basic.setCheckable(True)
        self.btn_mode_basic.setChecked(True)
        self.btn_mode_basic.setMinimumWidth(96)

        self.btn_mode_adv = QPushButton("Advanced")
        self.btn_mode_adv.setCheckable(True)
        self.btn_mode_adv.setMinimumWidth(96)

        mode_group = QButtonGroup(self)
        mode_group.setExclusive(True)
        mode_group.addButton(self.btn_mode_basic)
        mode_group.addButton(self.btn_mode_adv)
        self.btn_mode_basic.clicked.connect(lambda: self._set_mode(0))
        self.btn_mode_adv.clicked.connect(lambda: self._set_mode(1))

        mode_row = QHBoxLayout()
        mode_row.setSpacing(2)
        mode_row.addWidget(self.btn_mode_basic)
        mode_row.addWidget(self.btn_mode_adv)
        header.addLayout(mode_row)

        main_layout.addLayout(header)
        main_layout.addWidget(make_separator())

        # Mode stack (fixed window size for both)
        self.mode_stack = QStackedWidget()
        self.mode_stack.addWidget(self._build_basic_mode())
        self.mode_stack.addWidget(self._build_advanced_mode())
        main_layout.addWidget(self.mode_stack, 1)

        main_layout.addWidget(make_separator())

        # Footer status line + save log (Save Log hidden in Basic mode)
        footer = QHBoxLayout()
        self.status_label = QLabel("Ready. Connect your Update Device Kit to begin.")
        footer.addWidget(self.status_label, 1)
        self.btn_save_log_footer = QPushButton("Save Log…")
        self.btn_save_log_footer.clicked.connect(self._save_log)
        self.btn_save_log_footer.setVisible(False)
        footer.addWidget(self.btn_save_log_footer)
        main_layout.addLayout(footer)

    def _build_basic_mode(self):
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(10)

        self.step_indicator = QLabel("Step 1 of 4  —  Update Device Kit")
        step_font = QFont(self.step_indicator.font())
        step_font.setBold(True)
        self.step_indicator.setFont(step_font)
        layout.addWidget(self.step_indicator)

        self.wizard_stack = QStackedWidget()

        # Step 1: Update Kit (auto-detected; port selector lives in Advanced mode)
        s1 = QGroupBox("Connect the USB Update Device Kit")
        s1_l = QVBoxLayout(s1)
        s1_hint = QLabel(
            "Plug the Acuvance Update Device Kit directly into your computer (avoid unpowered USB hubs)."
        )
        s1_hint.setWordWrap(True)
        s1_l.addWidget(s1_hint)

        kit_stat_row = QHBoxLayout()
        self.basic_kit_dot = make_dot_label()
        self.basic_kit_text = QLabel("Waiting for Update Device Kit…")
        self.basic_kit_text.setWordWrap(True)
        kit_stat_row.addWidget(self.basic_kit_dot)
        kit_stat_row.addWidget(self.basic_kit_text, 1)
        s1_l.addLayout(kit_stat_row)

        kit_btn_row = QHBoxLayout()
        self.basic_refresh_btn = QPushButton("Refresh")
        self.basic_refresh_btn.clicked.connect(self._refresh_ports)
        self.basic_test_btn = QPushButton("Test Kit")
        self.basic_test_btn.clicked.connect(self._start_check_kit)
        kit_btn_row.addWidget(self.basic_refresh_btn)
        kit_btn_row.addWidget(self.basic_test_btn)
        kit_btn_row.addStretch(1)
        s1_l.addLayout(kit_btn_row)

        adv_hint = QLabel("Need to pick a specific serial port? Switch to Advanced mode.")
        adv_hint.setEnabled(False)
        s1_l.addWidget(adv_hint)
        s1_l.addStretch(1)
        self.wizard_stack.addWidget(s1)

        # Step 2: Connect & identify device (before choosing firmware)
        s2_dev = QGroupBox("Detect your ESC or S.BUS adapter")
        s2_dev_l = QVBoxLayout(s2_dev)
        s2_dev_hint = QLabel(
            "Click Start Detecting, then connect your ESC or S.BUS adapter and power it ON while waiting."
        )
        s2_dev_hint.setWordWrap(True)
        s2_dev_l.addWidget(s2_dev_hint)
        det_row = QHBoxLayout()
        self.basic_probe_btn = QPushButton("Start Detecting")
        self.basic_probe_btn.clicked.connect(self._toggle_probe)
        self.basic_probe_bar = QProgressBar()
        self.basic_probe_bar.setRange(0, 1)
        self.basic_probe_bar.setValue(0)
        self.basic_probe_bar.setTextVisible(False)
        det_row.addWidget(self.basic_probe_btn)
        det_row.addWidget(self.basic_probe_bar, 1)
        s2_dev_l.addLayout(det_row)

        dev_stat_row = QHBoxLayout()
        self.basic_dev_dot = make_dot_label()
        self.basic_dev_text = QLabel("No device detected.")
        dev_stat_row.addWidget(self.basic_dev_dot)
        dev_stat_row.addWidget(self.basic_dev_text, 1)
        s2_dev_l.addLayout(dev_stat_row)
        s2_dev_l.addStretch(1)
        self.wizard_stack.addWidget(s2_dev)

        # Step 3: Firmware file (guided by detected device)
        s3_fw = QGroupBox("Choose official firmware file (.kyc or .upd)")
        s3_fw_l = QVBoxLayout(s3_fw)
        self.basic_fw_hint = QLabel(
            "Firmware files are not bundled. Select a file downloaded from Acuvance to validate it before updating."
        )
        self.basic_fw_hint.setWordWrap(True)
        s3_fw_l.addWidget(self.basic_fw_hint)
        fw_row = QHBoxLayout()
        self.basic_fw_btn = QPushButton("Choose Firmware File…")
        self.basic_fw_btn.clicked.connect(self._choose_firmware)
        self.basic_fw_name = QLabel("No file selected")
        fw_row.addWidget(self.basic_fw_btn)
        fw_row.addWidget(self.basic_fw_name, 1)
        s3_fw_l.addLayout(fw_row)

        fw_form = QFormLayout()
        fw_form.setSpacing(4)
        self.basic_fw_model = QLabel("—")
        self.basic_fw_ver = QLabel("—")
        self.basic_fw_meta = QLabel("—")
        self.basic_fw_sha = QLabel("—")
        self.basic_fw_sha.setFont(make_mono_font(-1))
        self.basic_fw_sha.setTextInteractionFlags(Qt.TextSelectableByMouse)
        fw_form.addRow("Target model:", self.basic_fw_model)
        fw_form.addRow("Target version:", self.basic_fw_ver)
        fw_form.addRow("Size / blocks:", self.basic_fw_meta)
        fw_form.addRow("SHA-256:", self.basic_fw_sha)
        s3_fw_l.addLayout(fw_form)
        s3_fw_l.addStretch(1)
        self.wizard_stack.addWidget(s3_fw)

        # Step 4: Verify & Flash
        s4 = QGroupBox("Verify compatibility and update")
        s4_l = QVBoxLayout(s4)
        self.basic_summary = QLabel("—")
        self.basic_summary.setWordWrap(True)
        s4_l.addWidget(self.basic_summary)

        compat_row = QHBoxLayout()
        self.basic_compat_dot = make_dot_label()
        self.basic_compat_text = QLabel("Waiting for firmware and device.")
        self.basic_compat_text.setWordWrap(True)
        compat_row.addWidget(self.basic_compat_dot)
        compat_row.addWidget(self.basic_compat_text, 1)
        s4_l.addLayout(compat_row)

        self.basic_exp_chk = QCheckBox("Enable experimental flashing (untested on macOS; no verified abort recovery)")
        self.basic_exp_chk.toggled.connect(self._on_experimental_toggled)
        s4_l.addWidget(self.basic_exp_chk)

        self.basic_flash_bar = QProgressBar()
        self.basic_flash_bar.setRange(0, 100)
        self.basic_flash_bar.setValue(0)
        s4_l.addWidget(self.basic_flash_bar)

        act_row = QHBoxLayout()
        self.basic_flash_btn = QPushButton("Flash Firmware…")
        self.basic_flash_btn.clicked.connect(self._confirm_and_flash)
        act_row.addStretch(1)
        act_row.addWidget(self.basic_flash_btn)
        s4_l.addLayout(act_row)
        s4_l.addStretch(1)
        self.wizard_stack.addWidget(s4)

        layout.addWidget(self.wizard_stack, 1)

        # Wizard navigation
        nav = QHBoxLayout()
        self.btn_back = QPushButton("Back")
        self.btn_back.clicked.connect(self._wizard_back)
        self.btn_next = QPushButton("Next")
        self.btn_next.setDefault(True)
        self.btn_next.clicked.connect(self._wizard_next)
        nav.addWidget(self.btn_back)
        nav.addStretch(1)
        nav.addWidget(self.btn_next)
        layout.addLayout(nav)

        return container

    def _build_advanced_mode(self):
        tabs = QTabWidget()

        # Tab 1: Single-window utility
        updater = QWidget()
        ul = QVBoxLayout(updater)
        ul.setContentsMargins(8, 8, 8, 8)
        ul.setSpacing(8)

        # Port row
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("Port:"))
        self.adv_port_combo = QComboBox()
        self.adv_port_combo.currentIndexChanged.connect(self._on_adv_port_changed)
        self.adv_refresh_btn = QPushButton("Refresh")
        self.adv_refresh_btn.clicked.connect(self._refresh_ports)
        self.adv_test_btn = QPushButton("Test Kit")
        self.adv_test_btn.clicked.connect(self._start_check_kit)
        port_row.addWidget(self.adv_port_combo, 1)
        port_row.addWidget(self.adv_refresh_btn)
        port_row.addWidget(self.adv_test_btn)
        ul.addLayout(port_row)

        # Two-column grid: Device | Firmware
        grid = QGridLayout()
        grid.setSpacing(10)

        dev_box = QGroupBox("Device (auto-detected)")
        dl = QFormLayout(dev_box)
        dl.setContentsMargins(10, 8, 10, 8)
        dl.setVerticalSpacing(6)
        kit_r = QHBoxLayout()
        self.adv_kit_dot = make_dot_label()
        self.adv_kit_text = QLabel("Untested")
        kit_r.addWidget(self.adv_kit_dot)
        kit_r.addWidget(self.adv_kit_text, 1)
        dl.addRow("USB Kit:", kit_r)

        dev_r = QHBoxLayout()
        self.adv_dev_dot = make_dot_label()
        self.adv_dev_text = QLabel("Not detected")
        dev_r.addWidget(self.adv_dev_dot)
        dev_r.addWidget(self.adv_dev_text, 1)
        dl.addRow("Device:", dev_r)

        self.adv_dev_model = QLabel("—")
        self.adv_dev_ver = QLabel("—")
        self.adv_dev_raw = QLabel("—")
        self.adv_dev_raw.setFont(make_mono_font(-1))
        self.adv_dev_raw.setTextInteractionFlags(Qt.TextSelectableByMouse)
        dl.addRow("Model:", self.adv_dev_model)
        dl.addRow("Version:", self.adv_dev_ver)
        dl.addRow("Raw ID:", self.adv_dev_raw)

        self.adv_probe_btn = QPushButton("Start Probe")
        self.adv_probe_btn.clicked.connect(self._toggle_probe)
        dl.addRow("", self.adv_probe_btn)

        fw_box = QGroupBox("Firmware (.kyc / .upd)")
        fl = QFormLayout(fw_box)
        fl.setContentsMargins(10, 8, 10, 8)
        fl.setVerticalSpacing(6)
        self.adv_fw_btn = QPushButton("Choose File…")
        self.adv_fw_btn.clicked.connect(self._choose_firmware)
        fl.addRow("File:", self.adv_fw_btn)

        self.adv_fw_name = QLabel("None")
        self.adv_fw_model = QLabel("—")
        self.adv_fw_ver = QLabel("—")
        self.adv_fw_meta = QLabel("—")
        self.adv_fw_sha = QLabel("—")
        self.adv_fw_sha.setFont(make_mono_font(-1))
        self.adv_fw_sha.setTextInteractionFlags(Qt.TextSelectableByMouse)
        fl.addRow("Name:", self.adv_fw_name)
        fl.addRow("Model:", self.adv_fw_model)
        fl.addRow("Version:", self.adv_fw_ver)
        fl.addRow("Blocks:", self.adv_fw_meta)
        fl.addRow("SHA-256:", self.adv_fw_sha)

        grid.addWidget(dev_box, 0, 0)
        grid.addWidget(fw_box, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        ul.addLayout(grid)

        # Compatibility + progress + actions
        compat_r = QHBoxLayout()
        self.adv_compat_dot = make_dot_label()
        self.adv_compat_text = QLabel("Load a firmware file and detect a device to verify compatibility.")
        self.adv_compat_text.setWordWrap(True)
        compat_r.addWidget(self.adv_compat_dot)
        compat_r.addWidget(self.adv_compat_text, 1)
        ul.addLayout(compat_r)

        self.adv_flash_bar = QProgressBar()
        self.adv_flash_bar.setRange(0, 100)
        self.adv_flash_bar.setValue(0)
        ul.addWidget(self.adv_flash_bar)

        act_row = QHBoxLayout()
        self.adv_exp_chk = QCheckBox("Enable experimental flashing")
        self.adv_exp_chk.toggled.connect(self._on_experimental_toggled)
        self.adv_dry_btn = QPushButton("Dry Run Check")
        self.adv_dry_btn.clicked.connect(self._run_dry_check)
        self.adv_flash_btn = QPushButton("Flash Firmware…")
        self.adv_flash_btn.clicked.connect(self._confirm_and_flash)
        act_row.addWidget(self.adv_exp_chk)
        act_row.addStretch(1)
        act_row.addWidget(self.adv_dry_btn)
        act_row.addWidget(self.adv_flash_btn)
        ul.addLayout(act_row)

        tabs.addTab(updater, "Updater")

        # Tab 2: Diagnostic log (keeps fixed window size)
        log_tab = QWidget()
        ll = QVBoxLayout(log_tab)
        ll.setContentsMargins(8, 8, 8, 8)
        ll.setSpacing(6)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(make_mono_font(-1))
        ll.addWidget(self.log_view, 1)

        log_btns = QHBoxLayout()
        btn_copy = QPushButton("Copy Log")
        btn_copy.clicked.connect(self._copy_log)
        btn_clear = QPushButton("Clear")
        btn_clear.clicked.connect(self._clear_log)
        btn_save = QPushButton("Save Log…")
        btn_save.clicked.connect(self._save_log)
        log_btns.addStretch(1)
        log_btns.addWidget(btn_clear)
        log_btns.addWidget(btn_copy)
        log_btns.addWidget(btn_save)
        ll.addLayout(log_btns)

        tabs.addTab(log_tab, "Log")
        return tabs

    # ------------------------------------------------------------------ mode / nav
    def _set_mode(self, idx):
        self.mode_stack.setCurrentIndex(idx)
        self.btn_mode_basic.setChecked(idx == 0)
        self.btn_mode_adv.setChecked(idx == 1)
        self.btn_save_log_footer.setVisible(idx == 1)
        if idx == 0:
            self._maybe_auto_test_kit(reason="mode_switch")
        elif self.kit_ok and self.device_ident is not None:
            self._start_presence_check()

    def _wizard_back(self):
        idx = self.wizard_stack.currentIndex()
        if idx > 0:
            self.wizard_stack.setCurrentIndex(idx - 1)
            self._sync_ui()
            if self.kit_ok and self.device_ident is not None:
                self._start_presence_check()

    def _wizard_back(self):
        idx = self.wizard_stack.currentIndex()
        if idx > 0:
            self.wizard_stack.setCurrentIndex(idx - 1)
            self._sync_ui()

    def _wizard_next(self):
        idx = self.wizard_stack.currentIndex()
        if idx < self.wizard_stack.count() - 1:
            self.wizard_stack.setCurrentIndex(idx + 1)
            self._sync_ui()

    # ------------------------------------------------------------------ ports
    def _poll_ports(self):
        if self._busy() or self.is_flashing:
            return
        self._poll_tick += 1
        ports = list_serial_ports()
        snapshot = [(p["device"], p["is_cp2102"]) for p in ports]
        if snapshot != self._last_ports:
            self._apply_ports(ports, reason="monitor")
            return
        if self.kit_ok and self.device_ident is not None and self._poll_tick % 2 == 0:
            self._start_presence_check()

    def _refresh_ports(self, _checked=False, *, reason="manual"):
        ports = list_serial_ports()
        self._apply_ports(ports, reason=reason)

    def _apply_ports(self, ports, reason="monitor"):
        prev_snapshot = self._last_ports
        prev_devices = {d for d, _ in prev_snapshot}
        prev_port = self._selected_port()
        prev_port_was_cp2102 = self._port_is_cp2102.get(prev_port, False) if prev_port else False

        new_devices = {p["device"] for p in ports}
        self._last_ports = [(p["device"], p["is_cp2102"]) for p in ports]
        self._port_is_cp2102 = {p["device"]: p["is_cp2102"] for p in ports}

        if self._auto_tested_port and self._auto_tested_port not in new_devices:
            self._auto_tested_port = None

        # Choose which port should be selected:
        # - If a new CP2102 appears and the current port isn't already a CP2102, auto-select it.
        # - Otherwise keep the current port if still present, or fall back to the top-ranked port.
        new_cp2102 = [p["device"] for p in ports if p["is_cp2102"] and p["device"] not in prev_devices]
        if prev_port and prev_port in new_devices:
            if new_cp2102 and not self._port_is_cp2102.get(prev_port, False):
                target_port = new_cp2102[0]
            else:
                target_port = prev_port
        else:
            target_port = ports[0]["device"] if ports else None

        combo = self.adv_port_combo
        combo.blockSignals(True)
        combo.clear()
        for p in ports:
            label = p["device"]
            if p["is_cp2102"]:
                label += "  (CP2102)"
            combo.addItem(label, p["device"])
        if not ports:
            combo.addItem("No serial ports found", None)
        elif target_port:
            idx = combo.findData(target_port)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        combo.blockSignals(False)

        new_port = self._selected_port()
        port_lost = prev_port is not None and prev_port not in new_devices
        port_changed = new_port != prev_port

        if port_lost:
            self._stop_presence_check()
            self._reset_device_status()
            disconnected = self.kit_ok or prev_port_was_cp2102
            self._reset_kit_status(disconnected=disconnected)
            if not self.is_flashing and self.wizard_stack.currentIndex() > 0:
                self.wizard_stack.setCurrentIndex(0)
            self._append_log(f"[UI] PORT DISCONNECTED: {prev_port}")
        elif port_changed:
            self._stop_presence_check()
            self._reset_device_status()
            self._reset_kit_status(disconnected=False)
            if not self.is_flashing and self.wizard_stack.currentIndex() > 0:
                self.wizard_stack.setCurrentIndex(0)
        elif reason == "init" and new_port is None:
            self._reset_kit_status(disconnected=False)

        self._sync_ui()

        if reason != "init":
            self._maybe_auto_test_kit(reason=reason)

    def _selected_port(self):
        return self.adv_port_combo.currentData()

    def _on_adv_port_changed(self):
        self._reset_device_status()
        self._reset_kit_status()
        self._sync_ui()

    def _reset_device_status(self, disconnected=False):
        self.device_kind = None
        self.device_ident = None
        self.basic_probe_bar.setRange(0, 1)
        self.basic_probe_bar.setValue(0)
        if disconnected:
            set_dot(self.basic_dev_dot, "warn")
            set_dot(self.adv_dev_dot, "warn")
            self.basic_dev_text.setText("Device disconnected. Reconnect and power ON to detect again.")
            self.adv_dev_text.setText("Disconnected")
            self.status_label.setText("Device disconnected.")
        else:
            set_dot(self.basic_dev_dot, "idle")
            set_dot(self.adv_dev_dot, "idle")
            self.basic_dev_text.setText("No device detected.")
            self.adv_dev_text.setText("Not detected")
        self.adv_dev_model.setText("—")
        self.adv_dev_ver.setText("—")
        self.adv_dev_raw.setText("—")
        self._evaluate_compatibility()

    def _stop_presence_check(self):
        if self.presence_worker is not None and self.presence_worker.isRunning():
            if self.presence_stop_event is not None:
                self.presence_stop_event.set()
            self.presence_worker.wait(1000)
        self.presence_worker = None

    def _start_presence_check(self):
        if self._busy() or self.is_flashing:
            return
        if self.presence_worker is not None and self.presence_worker.isRunning():
            return
        if not self.kit_ok or self.device_ident is None:
            return
        port = self._selected_port()
        if not port:
            return
        self.presence_stop_event = threading.Event()
        self.presence_worker = SerialWorker(
            "check_device", port, stop_event=self.presence_stop_event, parent=self
        )
        self.presence_worker.presence_result.connect(self._on_presence_result)
        self.presence_worker.finished.connect(self._on_presence_finished)
        self.presence_worker.start()

    def _on_presence_finished(self):
        self.presence_worker = None

    def _on_presence_result(self, present, info):
        if self._busy() or self.is_flashing or self.device_ident is None:
            return
        if not present:
            detail = f": {info}" if isinstance(info, str) and info else ""
            self._append_log(f"[UI] DEVICE DISCONNECTED{detail}")
            self._reset_device_status(disconnected=True)
            if self.wizard_stack.currentIndex() > 1:
                self.wizard_stack.setCurrentIndex(1)
            self._sync_ui()

    def _reset_kit_status(self, disconnected=False):
        self.kit_ok = False
        port = self._selected_port()
        if disconnected:
            set_dot(self.basic_kit_dot, "warn")
            set_dot(self.adv_kit_dot, "warn")
            self.basic_kit_text.setText("Update Device Kit disconnected. Plug it in to continue.")
            self.adv_kit_text.setText("Disconnected")
            self.status_label.setText("Update Device Kit disconnected.")
        elif port is None:
            set_dot(self.basic_kit_dot, "idle")
            set_dot(self.adv_kit_dot, "idle")
            self.basic_kit_text.setText("Waiting for Update Device Kit…")
            self.adv_kit_text.setText("No port")
            self.status_label.setText("No serial ports found. Plug in your Update Device Kit.")
        else:
            set_dot(self.basic_kit_dot, "idle")
            set_dot(self.adv_kit_dot, "idle")
            self.basic_kit_text.setText("Not tested yet.")
            self.adv_kit_text.setText("Untested")
            self.status_label.setText("Ready. Connect your Update Device Kit to begin.")

    def _maybe_auto_test_kit(self, reason="monitor"):
        if self._busy() or self.is_flashing:
            return
        port = self._selected_port()
        if not port or not self._port_is_cp2102.get(port, False):
            return
        if self.kit_ok or self._auto_tested_port == port:
            return
        self._auto_tested_port = port
        self._append_log(f"[UI] AUTO-DETECT: CP2102 detected on {port} ({reason}), testing kit…")
        self._start_check_kit(auto=True)

    # ------------------------------------------------------------------ logging helpers
    def _append_log(self, line):
        self.log_buffer.append(line)
        self.log_view.appendPlainText(line)

    def _copy_log(self):
        QApplication.clipboard().setText("\n".join(self.log_buffer))
        self.status_label.setText("Log copied to clipboard.")

    def _clear_log(self):
        self.log_buffer.clear()
        self.log_view.clear()

    def _save_log(self):
        if not self.log_buffer:
            QMessageBox.information(self, "Save Log", "There are no log entries yet.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Diagnostic Log", "session.log", "Log Files (*.log *.txt);;All Files (*)"
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.log_buffer) + "\n")
        self.status_label.setText(f"Saved log to {os.path.basename(path)}.")

    # ------------------------------------------------------------------ firmware
    def _choose_firmware(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Official Acuvance Firmware", "", "Acuvance Firmware (*.kyc *.upd);;All Files (*)"
        )
        if not path:
            return
        try:
            fw = prepare_firmware(path)
        except FlashError as e:
            self.fw = None
            self._append_log(f"[UI] FIRMWARE ERROR: {e}")
            QMessageBox.warning(self, "Invalid Firmware File", str(e))
            self._sync_ui()
            return

        self.fw = fw
        model_str = fw["model"].hex().upper() if fw["model"] else "Unknown (renamed?)"
        ver_str = str(fw["ver"]) if fw["ver"] is not None else "Unknown"
        short_sha = fw["sha256"][:16] + "…"
        meta = f"{fw['size']} bytes · {len(fw['frames'])} blocks · {fw['expected_kind']}"

        self.basic_fw_name.setText(fw["name"])
        self.basic_fw_model.setText(model_str)
        self.basic_fw_ver.setText(ver_str)
        self.basic_fw_meta.setText(meta)
        self.basic_fw_sha.setText(short_sha)
        self.basic_fw_sha.setToolTip(fw["sha256"])

        self.adv_fw_name.setText(fw["name"])
        self.adv_fw_name.setToolTip(fw["path"])
        self.adv_fw_model.setText(model_str)
        self.adv_fw_ver.setText(ver_str)
        self.adv_fw_meta.setText(f"{len(fw['frames'])} ({fw['size']} B)")
        self.adv_fw_sha.setText(short_sha)
        self.adv_fw_sha.setToolTip(fw["sha256"])

        self._append_log(
            f"[UI] FIRMWARE path={fw['path']} size={fw['size']} blocks={len(fw['frames'])} "
            f"sha256={fw['sha256']} model={model_str} ver={ver_str}"
        )
        self.status_label.setText(f"Loaded and validated {fw['name']}.")
        self._evaluate_compatibility()
        self._sync_ui()

    def _evaluate_compatibility(self):
        if not self.fw or not self.device_ident:
            self.compat_ok = False
            self.compat_msg = "Load a firmware file and detect a device to verify compatibility."
            return
        ok, msg = check_compatibility(self.fw, self.device_kind, self.device_ident, force=False)
        self.compat_ok = ok
        self.compat_msg = msg

    # ------------------------------------------------------------------ workers
    def _busy(self):
        return self.worker is not None and self.worker.isRunning()

    def _on_worker_finished(self):
        self.worker = None
        self._sync_ui()

    def _start_check_kit(self, _checked=False, *, auto=False):
        if self._busy():
            return
        self._stop_presence_check()
        port = self._selected_port()
        if not port:
            if not auto:
                QMessageBox.warning(self, "No Port", "Select a serial port first.")
            return
        set_dot(self.basic_kit_dot, "warn")
        set_dot(self.adv_kit_dot, "warn")
        self.basic_kit_text.setText("Testing kit…")
        self.adv_kit_text.setText("Testing…")
        if auto:
            self.status_label.setText(f"Auto-detected CP2102 on {port} — testing Update Device Kit…")
        else:
            self.status_label.setText(f"Testing Update Device Kit on {port}…")
        self.worker = SerialWorker("check_kit", port, parent=self)
        self.worker.log_line.connect(self._append_log)
        self.worker.kit_result.connect(self._on_kit_result)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()
        self._sync_ui()

    def _on_kit_result(self, ok, msg, seen):
        self.kit_ok = ok
        set_dot(self.basic_kit_dot, "ok" if ok else "err")
        set_dot(self.adv_kit_dot, "ok" if ok else "err")
        if ok:
            port = self._selected_port()
            port_info = f" ({port})" if port else ""
            suffix = f" — {seen} already answering" if seen else ""
            self.basic_kit_text.setText(f"Kit OK{port_info}{suffix}.")
            self.adv_kit_text.setText("OK (19200 8N1)")
            self.status_label.setText("Update Device Kit verified.")
        else:
            self.basic_kit_text.setText(msg)
            self.adv_kit_text.setText("Error")
            self.status_label.setText(f"Kit test failed: {msg}")
        self._sync_ui()

    def _toggle_probe(self):
        if self._busy():
            if self.stop_event is not None and not self.is_flashing:
                self.stop_event.set()
            return
        self._stop_presence_check()
        port = self._selected_port()
        if not port:
            QMessageBox.warning(self, "No Port", "Select a serial port first.")
            return
        self.stop_event = threading.Event()
        self.basic_probe_bar.setRange(0, 0)  # indeterminate
        self.status_label.setText("Waiting for device — connect and power it ON now…")
        self.basic_dev_text.setText("Probing… connect and power ON the device.")
        self.adv_dev_text.setText("Probing…")
        set_dot(self.basic_dev_dot, "warn")
        set_dot(self.adv_dev_dot, "warn")

        self.worker = SerialWorker("probe", port, stop_event=self.stop_event, parent=self)
        self.worker.log_line.connect(self._append_log)
        self.worker.device_result.connect(self._on_device_result)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()
        self._sync_ui()

    def _on_device_result(self, ok, msg, kind, ident):
        self.basic_probe_bar.setRange(0, 1)
        self.basic_probe_bar.setValue(1 if ok else 0)
        if ok:
            self.kit_ok = True
            set_dot(self.basic_kit_dot, "ok")
            set_dot(self.adv_kit_dot, "ok")
            self.basic_kit_text.setText("Kit OK.")
            self.adv_kit_text.setText("OK (19200 8N1)")

            self.device_kind = kind
            self.device_ident = ident
            model_name = format_model_name(ident)
            ver_text = f"{ident[3]} (0x{ident[3]:02X})"

            set_dot(self.basic_dev_dot, "ok")
            set_dot(self.adv_dev_dot, "ok")
            self.basic_dev_text.setText(f"Detected {model_name} · Version {ident[3]}")
            self.adv_dev_text.setText(kind)
            self.adv_dev_model.setText(model_name)
            self.adv_dev_ver.setText(ver_text)
            self.adv_dev_raw.setText(ident.hex())
            self.status_label.setText(f"Detected {model_name} (v{ident[3]}).")
        else:
            set_dot(self.basic_dev_dot, "idle" if "cancelled" in msg.lower() else "err")
            set_dot(self.adv_dev_dot, "idle" if "cancelled" in msg.lower() else "err")
            self.basic_dev_text.setText(msg)
            self.adv_dev_text.setText("Not detected")
            self.status_label.setText(msg)

        self._evaluate_compatibility()
        self._sync_ui()

    def _run_dry_check(self):
        self._evaluate_compatibility()
        self._sync_ui()
        if not self.fw:
            QMessageBox.information(self, "Dry Run", "Select a firmware file first.")
            return
        if not self.device_ident:
            QMessageBox.information(self, "Dry Run", "Detect a device first.")
            return
        if self.compat_ok:
            QMessageBox.information(
                self,
                "Dry Run OK",
                f"Firmware validated and matches the connected {self.device_kind}.\n\nNothing was written.",
            )
        else:
            QMessageBox.warning(self, "Incompatible Firmware", self.compat_msg)

    def _on_experimental_toggled(self, checked):
        self.basic_exp_chk.blockSignals(True)
        self.adv_exp_chk.blockSignals(True)
        self.basic_exp_chk.setChecked(checked)
        self.adv_exp_chk.setChecked(checked)
        self.basic_exp_chk.blockSignals(False)
        self.adv_exp_chk.blockSignals(False)
        self._sync_ui()

    def _confirm_and_flash(self):
        if self._busy() or not self.compat_ok or not self.basic_exp_chk.isChecked():
            return
        port = self._selected_port()
        if not port:
            return
        model_name = format_model_name(self.device_ident)
        reply = QMessageBox.warning(
            self,
            "Confirm Experimental Flash",
            (
                f"About to erase and flash:\n\n"
                f"  Device:   {model_name} (current v{self.device_ident[3]})\n"
                f"  Firmware: {self.fw['name']} (target v{self.fw['ver']})\n"
                f"  Blocks:   {len(self.fw['frames'])}\n\n"
                "Reminders:\n"
                "• Connect the Update Device Kit directly (no unpowered USB hubs).\n"
                "• Do NOT unplug or power off during flashing.\n"
                "• Recovery after an aborted flash has NOT been verified yet.\n\n"
                "Continue?"
            ),
            QMessageBox.Cancel | QMessageBox.Yes,
            QMessageBox.Cancel,
        )
        if reply != QMessageBox.Yes:
            self._append_log("[UI] FLASH ABORTED by user")
            return

        self._stop_presence_check()
        self.is_flashing = True
        self.basic_flash_bar.setValue(0)
        self.adv_flash_bar.setValue(0)
        self.status_label.setText("Flashing — do not unplug, power off, or close this window…")
        self.worker = SerialWorker("flash", port, fw=self.fw, parent=self)
        self.worker.log_line.connect(self._append_log)
        self.worker.progress.connect(self._on_flash_progress)
        self.worker.flash_result.connect(self._on_flash_result)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()
        self._sync_ui()

    def _on_flash_progress(self, i, total):
        pct = int((i / total) * 100) if total else 0
        self.basic_flash_bar.setValue(pct)
        self.adv_flash_bar.setValue(pct)
        self.status_label.setText(f"Flashing block {i} / {total} ({pct}%) — do not unplug…")

    def _on_flash_result(self, ok, msg, new_ident):
        self.is_flashing = False
        if new_ident is not None:
            self.device_ident = new_ident
            self.adv_dev_ver.setText(f"{new_ident[3]} (0x{new_ident[3]:02X})")
            self.adv_dev_raw.setText(new_ident.hex())
        if ok:
            self.basic_flash_bar.setValue(100)
            self.adv_flash_bar.setValue(100)
            self.status_label.setText(msg)
            QMessageBox.information(self, "Update Complete", msg)
        else:
            self.status_label.setText(f"Flash failed: {msg}")
            QMessageBox.critical(self, "Flash Error", msg)
        self._sync_ui()

    # ------------------------------------------------------------------ state sync
    def _sync_ui(self):
        busy = self._busy()
        has_port = self._selected_port() is not None
        exp_on = self.basic_exp_chk.isChecked()
        step = self.wizard_stack.currentIndex()

        titles = [
            "Step 1 of 4  —  Update Device Kit",
            "Step 2 of 4  —  Connect Device",
            "Step 3 of 4  —  Firmware File",
            "Step 4 of 4  —  Verify & Update",
        ]
        self.step_indicator.setText(titles[step])

        # Guide firmware selection based on detected device
        if self.device_ident and self.device_kind:
            ext = ".kyc" if self.device_kind == "ESC" else ".upd"
            model_name = format_model_name(self.device_ident)
            self.basic_fw_hint.setText(
                f"Firmware files are not bundled. Select an official {ext} file for your "
                f"{model_name} (current v{self.device_ident[3]})."
            )
        else:
            self.basic_fw_hint.setText(
                "Firmware files are not bundled. Select a file downloaded from Acuvance to validate it before updating."
            )

        # Disable navigation/inputs while busy or flashing
        self.btn_mode_basic.setEnabled(not self.is_flashing)
        self.btn_mode_adv.setEnabled(not self.is_flashing)
        self.adv_port_combo.setEnabled(not busy)
        self.basic_refresh_btn.setEnabled(not busy)
        self.adv_refresh_btn.setEnabled(not busy)
        self.basic_test_btn.setEnabled(not busy and has_port)
        self.adv_test_btn.setEnabled(not busy and has_port)
        self.basic_fw_btn.setEnabled(not busy)
        self.adv_fw_btn.setEnabled(not busy)

        probing = busy and self.worker and self.worker.action == "probe"
        self.basic_probe_btn.setText("Cancel" if probing else "Start Detecting")
        self.adv_probe_btn.setText("Cancel Probe" if probing else "Start Probe")
        self.basic_probe_btn.setEnabled((probing or (not busy and has_port)) and not self.is_flashing)
        self.adv_probe_btn.setEnabled((probing or (not busy and has_port)) and not self.is_flashing)

        # Compatibility summary
        if self.fw and self.device_ident:
            model_name = format_model_name(self.device_ident)
            self.basic_summary.setText(
                f"Device: {model_name} (current v{self.device_ident[3]})\n"
                f"Firmware: {self.fw['name']} (target v{self.fw['ver']})"
            )
            set_dot(self.basic_compat_dot, "ok" if self.compat_ok else "err")
            set_dot(self.adv_compat_dot, "ok" if self.compat_ok else "err")
        else:
            self.basic_summary.setText("Select a valid firmware file and detect a device first.")
            set_dot(self.basic_compat_dot, "idle")
            set_dot(self.adv_compat_dot, "idle")
        self.basic_compat_text.setText(self.compat_msg)
        self.adv_compat_text.setText(self.compat_msg)

        can_flash = (not busy) and self.compat_ok and exp_on
        self.basic_flash_btn.setEnabled(can_flash)
        self.adv_flash_btn.setEnabled(can_flash)
        self.adv_dry_btn.setEnabled(not busy)
        self.basic_exp_chk.setEnabled(not self.is_flashing)
        self.adv_exp_chk.setEnabled(not self.is_flashing)

        # Wizard nav buttons
        self.btn_back.setEnabled(step > 0 and not busy)
        if step == 3:
            self.btn_next.setEnabled(False)
        elif step == 0:
            self.btn_next.setEnabled(not busy and self.kit_ok)
        elif step == 1:
            self.btn_next.setEnabled(not busy and self.device_ident is not None)
        else:
            self.btn_next.setEnabled(not busy and self.fw is not None)

    def closeEvent(self, event):
        if self.is_flashing:
            QMessageBox.warning(
                self,
                "Flash in Progress",
                "Cannot close while flashing is in progress. Wait for it to finish to avoid bricking the device.",
            )
            event.ignore()
            return
        self.port_monitor_timer.stop()
        self._stop_presence_check()
        if self._busy() and self.stop_event is not None:
            self.stop_event.set()
            self.worker.wait(1500)
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Open Acuvance Updater")
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
