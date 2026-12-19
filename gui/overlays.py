"""gui/overlays.py — Panels that open over the HUD: setup, customise, plugins, confirm, audio, memory, remote.

Split out of ui.py in Mark LVII; behaviour unchanged."""
from __future__ import annotations

import json
import math
import os
import platform
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from PyQt6.QtCore import (
    QEasingCurve, QLineF, QMimeData, QObject, QParallelAnimationGroup, QPointF,
    QPoint, QPropertyAnimation, QRect, QRectF, QSize, QSizeF, Qt, QTimer,
    QUrl, pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush, QColor, QConicalGradient, QDragEnterEvent, QDropEvent, QFont,
    QFontDatabase, QKeySequence, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, QPolygonF, QRadialGradient, QShortcut, QTextBlockFormat,
    QTextCursor, QTextDocument,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QMainWindow, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QGraphicsScene, QGraphicsView, QGraphicsPixmapItem,
    QStackedWidget, QTextEdit, QVBoxLayout, QWidget, QProgressBar, QSlider,
)

from gui.theme import (
    C,
    DEFAULT_UI_COLOR,
    _OS,
    qcol,
)

from gui.style import blend, chamfer, hud_font, px_font, scroll_css, with_alpha
from gui.widgets import HoloPanel, IconButton


class SetupOverlay(QWidget):
    done = pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            SetupOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)

        detected = {"darwin": "mac", "windows": "windows"}.get(
            _OS.lower(), "linux"
        )
        self._sel_os = detected

        layout = QVBoxLayout(self)
        layout.setContentsMargins(30, 22, 30, 22)
        layout.setSpacing(8)

        def _lbl(txt, font_size=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(hud_font(font_size,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        layout.addWidget(_lbl("◈  INITIALISATION REQUIRED", 13, True))
        layout.addWidget(_lbl("Configure J.A.R.V.I.S. before first boot.", 9, color=C.PRI_DIM))
        layout.addSpacing(6)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER};"); layout.addWidget(sep)
        layout.addSpacing(4)

        layout.addWidget(_lbl("GEMINI API KEY", 8, color=C.TEXT_DIM,
                               align=Qt.AlignmentFlag.AlignLeft))
        self._key_input = QLineEdit()
        self._key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_input.setPlaceholderText("AIza…")
        self._key_input.setFont(hud_font(10))
        self._key_input.setFixedHeight(32)
        self._key_input.setStyleSheet(f"""
            QLineEdit {{
                background: #000d12; color: {C.TEXT};
                border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px;
            }}
            QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
        """)
        layout.addWidget(self._key_input)
        layout.addSpacing(12)

        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {C.BORDER};"); layout.addWidget(sep2)
        layout.addSpacing(4)

        layout.addWidget(_lbl("OPERATING SYSTEM", 8, color=C.TEXT_DIM,
                               align=Qt.AlignmentFlag.AlignLeft))
        det_name = {"windows": "Windows", "mac": "macOS", "linux": "Linux"}[detected]
        layout.addWidget(_lbl(f"Auto-detected: {det_name}", 8, color=C.ACC2,
                               align=Qt.AlignmentFlag.AlignLeft))

        os_row = QHBoxLayout(); os_row.setSpacing(6)
        self._os_btns: dict[str, QPushButton] = {}
        for key, label in [("windows","⊞  Windows"),("mac","  macOS"),("linux","🐧  Linux")]:
            btn = QPushButton(label)
            btn.setFont(hud_font(9, QFont.Weight.Bold))
            btn.setFixedHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _, k=key: self._sel(k))
            os_row.addWidget(btn)
            self._os_btns[key] = btn
        layout.addLayout(os_row)
        self._sel(detected)
        layout.addSpacing(12)

        init_btn = QPushButton("▸  INITIALISE SYSTEMS")
        init_btn.setFont(hud_font(10, QFont.Weight.Bold))
        init_btn.setFixedHeight(36)
        init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        init_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO}; border: 1px solid {C.PRI};
            }}
        """)
        init_btn.clicked.connect(self._submit)
        layout.addWidget(init_btn)

        # Gemini is not required. Somebody running a model on their own machine,
        # or out of free quota, has to be able to start without a key.
        local_btn = QPushButton("NO KEY — USE A LOCAL MODEL")
        local_btn.setFont(hud_font(9, QFont.Weight.Bold))
        local_btn.setFixedHeight(30)
        local_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        local_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
        """)
        local_btn.clicked.connect(lambda: self.done.emit("", self._sel_os))
        layout.addWidget(local_btn)

    def _sel(self, key: str):
        self._sel_os = key
        pal = {"windows":(C.PRI,"#001a22"),"mac":(C.ACC2,"#1a1400"),"linux":(C.GREEN,"#001a0d")}
        for k, btn in self._os_btns.items():
            if k == key:
                fg, bg = pal[k]
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background: {fg}; color: {bg};
                        border: none; border-radius: 3px; font-weight: bold;
                    }}
                """)
            else:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background: #000d12; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 3px;
                    }}
                    QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
                """)

    def _submit(self):
        key = self._key_input.text().strip()
        if not key:
            self._key_input.setStyleSheet(
                self._key_input.styleSheet() +
                f" QLineEdit {{ border: 1px solid {C.RED}; }}"
            )
            return
        self.done.emit(key, self._sel_os)


class HueWheel(QWidget):
    """
    Circular colour picker. The user drags the handle (small white circle)
    around the wheel to choose from ALL hues. The filled circle in the centre
    is a live preview of the selected colour.
    """

    hue_picked    = pyqtSignal(str)   # while dragging (live)
    hue_committed = pyqtSignal(str)   # when the handle is released

    _RING = 16   # ring thickness (px)

    def __init__(self, initial_hex: str = DEFAULT_UI_COLOR, parent=None):
        super().__init__(parent)
        self.setFixedSize(148, 148)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hue  = 0.53
        self._drag = False
        self.set_color(initial_hex)

    # ── API ──────────────────────────────────────────────────────────────────
    def color(self) -> str:
        return QColor.fromHsvF(self._hue, 1.0, 1.0).name()

    def set_color(self, hex_str: str):
        c = QColor((hex_str or "").strip())
        if c.isValid() and c.hsvHueF() >= 0:
            self._hue = c.hsvHueF()
            self.update()

    # ── geometry helpers ─────────────────────────────────────────────────────
    def _ring_rect(self) -> QRectF:
        m = self._RING / 2 + 3
        return QRectF(self.rect()).adjusted(m, m, -m, -m)

    def _hue_from_pos(self, pos: QPointF) -> float:
        c  = QRectF(self.rect()).center()
        dx = pos.x() - c.x()
        dy = c.y() - pos.y()          # screen y goes down — flip to math axis
        ang = math.atan2(dy, dx)      # [-π, π], counter-clockwise
        return (ang / (2 * math.pi)) % 1.0

    # ── drawing ──────────────────────────────────────────────────────────────
    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect   = self._ring_rect()
        center = rect.center()

        grad = QConicalGradient(center, 0)
        for i in range(0, 361, 20):
            grad.setColorAt(i / 360.0, QColor.fromHsvF((i % 360) / 360.0, 1.0, 1.0))
        p.setPen(QPen(QBrush(grad), self._RING))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)

        # centre preview circle
        preview = QColor.fromHsvF(self._hue, 1.0, 1.0)
        inner   = rect.adjusted(30, 30, -30, -30)
        p.setPen(QPen(qcol(C.BORDER_B), 1))
        p.setBrush(QBrush(preview))
        p.drawEllipse(inner)

        # draggable handle
        r   = rect.width() / 2
        ang = self._hue * 2 * math.pi
        hx  = center.x() + r * math.cos(ang)
        hy  = center.y() - r * math.sin(ang)
        p.setPen(QPen(QColor("#00060a"), 2))
        p.setBrush(QBrush(QColor("#ffffff")))
        p.drawEllipse(QPointF(hx, hy), 7.5, 7.5)
        p.end()

    # ── fare ─────────────────────────────────────────────────────────────────
    def mousePressEvent(self, e):
        self._drag = True
        self._hue  = self._hue_from_pos(e.position())
        self.update()
        self.hue_picked.emit(self.color())

    def mouseMoveEvent(self, e):
        if self._drag:
            self._hue = self._hue_from_pos(e.position())
            self.update()
            self.hue_picked.emit(self.color())

    def mouseReleaseEvent(self, e):
        if self._drag:
            self._drag = False
            self.hue_committed.emit(self.color())


class CustomizeOverlay(QWidget):
    """Floating overlay — change assistant name, user name, UI colour and voice."""

    saved = pyqtSignal(str, str, str, str)   # assistant_name, user_name, ui_color, voice
    _OW, _OH = 400, 588

    def __init__(self, assistant_name="JARVIS", user_name="",
                 ui_color=DEFAULT_UI_COLOR, voice="", parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            CustomizeOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(8)

        def _lbl(txt, fs=9, bold=False, color=C.PRI, align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt); w.setAlignment(align)
            w.setFont(hud_font(fs,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        _fs = (f"QLineEdit {{ background: #000d12; color: {C.TEXT}; "
               f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
               f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        lay.addWidget(_lbl("⚙  CUSTOMISE ASSISTANT", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        lay.addWidget(_lbl("ASSISTANT NAME", 8, color=C.TEXT_DIM,
                            align=Qt.AlignmentFlag.AlignLeft))
        self._name_input = QLineEdit(assistant_name)
        self._name_input.setFont(hud_font(10))
        self._name_input.setFixedHeight(32)
        self._name_input.setStyleSheet(_fs)
        lay.addWidget(self._name_input)

        lay.addSpacing(4)
        lay.addWidget(_lbl("YOUR NAME  (leave blank for default sir / efendim)", 8,
                            color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        self._user_input = QLineEdit(user_name)
        self._user_input.setPlaceholderText("e.g.  Tony   (leave blank for auto)")
        self._user_input.setFont(hud_font(10))
        self._user_input.setFixedHeight(32)
        self._user_input.setStyleSheet(_fs)
        lay.addWidget(self._user_input)

        # ── Assistant voice — Gemini prebuilt voices ─────────────────────────
        # Names are language-neutral proper nouns, so the row reads the same in
        # every locale. Selecting one and applying rebuilds the Live session.
        from memory.config_manager import AVAILABLE_VOICES, DEFAULT_VOICE
        lay.addSpacing(4)
        lay.addWidget(_lbl("ASSISTANT VOICE", 8, color=C.TEXT_DIM,
                            align=Qt.AlignmentFlag.AlignLeft))
        self._sel_voice   = (voice or DEFAULT_VOICE)
        if self._sel_voice not in AVAILABLE_VOICES:
            self._sel_voice = DEFAULT_VOICE
        self._voice_btns: dict[str, QPushButton] = {}
        voice_row = QHBoxLayout(); voice_row.setSpacing(4)
        for _v in AVAILABLE_VOICES:
            b = QPushButton(_v)
            b.setCheckable(True)
            b.setFixedHeight(28)
            b.setFont(hud_font(8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, name=_v: self._on_voice_pick(name))
            self._voice_btns[_v] = b
            voice_row.addWidget(b)
        lay.addLayout(voice_row)
        self._refresh_voice_btns()

        # ── UI colour — colour wheel ─────────────────────────────────────────
        lay.addSpacing(4)
        clr_hdr = QHBoxLayout()
        clr_hdr.addWidget(_lbl("UI COLOUR  —  drag the handle", 8,
                               color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        clr_hdr.addStretch()
        df_btn = QPushButton("DEFAULT")
        df_btn.setFixedSize(64, 20)
        df_btn.setFont(hud_font(7, QFont.Weight.Bold))
        df_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        df_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        df_btn.clicked.connect(lambda: self._set_color(DEFAULT_UI_COLOR))
        clr_hdr.addWidget(df_btn)
        lay.addLayout(clr_hdr)

        self._initial_color = (ui_color or DEFAULT_UI_COLOR).strip().lower()
        self._sel_color     = self._initial_color
        self.on_preview     = None   # callable(hex) — live preview; MainWindow wires it

        self._wheel = HueWheel(self._sel_color)
        wheel_row = QHBoxLayout()
        wheel_row.addStretch(); wheel_row.addWidget(self._wheel); wheel_row.addStretch()
        lay.addLayout(wheel_row)
        self._wheel.hue_picked.connect(self._on_wheel_pick)
        self._wheel.hue_committed.connect(self._on_wheel_commit)

        self._hex_input = QLineEdit(self._sel_color)
        self._hex_input.setPlaceholderText("#00d4ff   (custom hex colour)")
        self._hex_input.setFont(hud_font(10))
        self._hex_input.setFixedHeight(28)
        self._hex_input.setStyleSheet(_fs)
        self._hex_input.textEdited.connect(self._on_hex_edited)
        lay.addWidget(self._hex_input)

        lay.addSpacing(6)
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)

        save_btn = QPushButton("▸  APPLY CHANGES")
        save_btn.setFixedHeight(34)
        save_btn.setFont(hud_font(9, QFont.Weight.Bold))
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(save_btn)

        cancel_btn = QPushButton("CANCEL")
        cancel_btn.setFixedHeight(34)
        cancel_btn.setFont(hud_font(9))
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel_btn.clicked.connect(self._cancel)
        btn_row.addWidget(cancel_btn)
        lay.addLayout(btn_row)

    # ── voice selection ──────────────────────────────────────────────────────
    def _on_voice_pick(self, name: str):
        self._sel_voice = name
        self._refresh_voice_btns()

    def _refresh_voice_btns(self):
        """Highlight the selected voice pill; dim the rest."""
        for name, b in self._voice_btns.items():
            on = (name == self._sel_voice)
            b.setChecked(on)
            if on:
                b.setStyleSheet(f"""
                    QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI};
                        border: 1px solid {C.PRI}; border-radius: 3px; }}
                """)
            else:
                b.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_MED};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
                """)

    # ── colour flow ──────────────────────────────────────────────────────────
    def _set_color(self, hx: str, update_wheel: bool = True, preview: bool = True):
        """Updates the selected colour; hex box + wheel stay in sync, theme is live-previewed."""
        self._sel_color = hx.strip().lower()
        self._hex_input.blockSignals(True)
        self._hex_input.setText(self._sel_color)
        self._hex_input.blockSignals(False)
        if update_wheel:
            self._wheel.set_color(self._sel_color)
        if preview and self.on_preview:
            self.on_preview(self._sel_color)

    def _on_wheel_pick(self, hx: str):
        # While dragging: update the hex box, don't apply the theme yet
        self._sel_color = hx
        self._hex_input.blockSignals(True)
        self._hex_input.setText(hx)
        self._hex_input.blockSignals(False)

    def _on_wheel_commit(self, hx: str):
        # Handle released → live-preview the whole interface
        self._set_color(hx, update_wheel=False)

    def _on_hex_edited(self, text: str):
        t = text.strip().lower()
        if t.startswith("#") and len(t) == 7:
            try:
                int(t[1:], 16)
            except ValueError:
                return
            self._set_color(t, update_wheel=True, preview=True)

    def _cancel(self):
        # If a preview was applied, revert to the colour from launch
        if self.on_preview and self._sel_color != self._initial_color:
            self.on_preview(self._initial_color)
        self.hide()

    def _save(self):
        name = self._name_input.text().strip() or "JARVIS"
        user = self._user_input.text().strip()
        self.saved.emit(name, user, self._sel_color or DEFAULT_UI_COLOR, self._sel_voice)
        self.hide()


class PluginManagerOverlay(QWidget):
    """Floating overlay — lists discovered plugins with per-plugin ON/OFF toggles."""

    _OW = 420

    def __init__(self, plugins: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginManagerOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🧩  PLUGIN MANAGER")
        hdr.setFont(hud_font(12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        if not plugins:
            empty = QLabel("No plugins found in /plugins.")
            empty.setFont(hud_font(8))
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(empty)

        for p in plugins:
            lay.addLayout(self._build_row(p))

        lay.addSpacing(4)
        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(30)
        close_btn.setFont(hud_font(9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        lay.addWidget(close_btn)
        self.adjustSize()

    def _build_row(self, p: dict) -> QHBoxLayout:
        row = QHBoxLayout(); row.setSpacing(6)

        label_text = p["name"] if p["valid"] else f"{p['name']}  (⚠ {p['file']})"
        lbl = QLabel(label_text)
        lbl.setFont(hud_font(8))
        lbl.setStyleSheet(f"color: {C.TEXT if p['valid'] else C.TEXT_DIM}; background: transparent;")
        lbl.setToolTip(p["description"] if p["valid"] else p["error"])
        lbl.setWordWrap(False)
        row.addWidget(lbl, stretch=1)

        btn = QPushButton()
        btn.setFixedSize(72, 24)
        btn.setFont(hud_font(7, QFont.Weight.Bold))
        if not p["valid"]:
            btn.setText("BROKEN")
            btn.setEnabled(False)
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
            """)
        else:
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._style_toggle(btn, p["enabled"])
            btn.clicked.connect(lambda _, name=p["name"], b=btn: self._toggle(name, b))
        row.addWidget(btn)
        return row

    def _style_toggle(self, btn: QPushButton, enabled: bool):
        if enabled:
            btn.setText("ON")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            btn.setText("OFF")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
            """)

    def _toggle(self, name: str, btn: QPushButton):
        from memory.config_manager import get_plugin_enabled, save_plugin_enabled
        new_val = not get_plugin_enabled(name)
        save_plugin_enabled(name, new_val)
        self._style_toggle(btn, new_val)


class _HudOverlay(QWidget):
    """Base for the floating panels placed by hand over the HUD.

    They are children of the central widget but sit in no layout, so Qt never
    invalidates the region they occupy when they hide or shrink: the HUD keeps
    painting around them and their last frame stays on screen as a ghost. Any
    overlay positioned with _centre_overlay needs this."""

    def hideEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            # Repaint exactly what we were covering, before we stop covering it.
            p.update(self.geometry())
        super().hideEvent(e)

    def closeEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            p.update(self.geometry())
        super().closeEvent(e)


class ConfirmBanner(_HudOverlay):
    """The gate in front of an action that cannot be taken back.

    The old confirmation was a tool parameter the model filled in itself, which
    means it confirmed its own shutdown requests. This is the interface asking,
    and the answer travels from a human finger to core/confirm.py without the
    model in the loop. Nothing blocks while it is up: the assistant keeps
    talking, so this costs no latency — unlike the old gate, which spent two
    tool round trips on every power command."""

    answered = pyqtSignal(bool)
    _OW = 430

    def __init__(self, title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ConfirmBanner {{
                background: rgba(14, 3, 0, 250);
                border: 1px solid {C.ACC};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(8)

        hdr = QLabel("⚠  CONFIRM")
        hdr.setFont(hud_font(11, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.ACC}; background: transparent;")
        lay.addWidget(hdr)

        ttl = QLabel(title)
        ttl.setWordWrap(True)
        ttl.setFont(hud_font(10, QFont.Weight.Bold))
        ttl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        lay.addWidget(ttl)

        if detail:
            dtl = QLabel(detail)
            dtl.setWordWrap(True)
            dtl.setFont(hud_font(8))
            dtl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            lay.addWidget(dtl)

        row = QHBoxLayout(); row.setSpacing(8)

        yes = QPushButton("▸  CONFIRM")
        yes.setFixedHeight(32)
        yes.setFont(hud_font(9, QFont.Weight.Bold))
        yes.setCursor(Qt.CursorShape.PointingHandCursor)
        yes.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.ACC};
                border: 1px solid {C.ACC}; border-radius: 3px; }}
            QPushButton:hover {{ background: rgba(255,107,0,40); }}
        """)
        yes.clicked.connect(lambda: self.answered.emit(True))
        row.addWidget(yes)

        no = QPushButton("CANCEL")
        no.setFixedHeight(32)
        no.setFont(hud_font(9))
        no.setCursor(Qt.CursorShape.PointingHandCursor)
        no.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        no.clicked.connect(lambda: self.answered.emit(False))
        row.addWidget(no)
        lay.addLayout(row)

        # Default focus on CANCEL: if someone hits Enter without reading, the
        # safe answer wins.
        no.setDefault(True)
        no.setFocus()


class AudioDeviceOverlay(_HudOverlay):
    """Choose which microphone JARVIS listens to and which speakers it uses.

    Both audio streams used to open with no `device=` at all, so they always
    took the OS default — which on Windows moves by itself the moment a headset
    is plugged in. 'JARVIS can't hear me' is usually 'JARVIS is listening to the
    webcam'."""

    picked = pyqtSignal()      # emitted after Apply, when something changed

    # THESE EXIST BECAUSE QTimer.singleShot FROM A WORKER THREAD NEVER FIRES.
    #
    # The first version posted results back with `QTimer.singleShot(0, fn)` from
    # inside the audio thread. A QTimer belongs to the thread that creates it,
    # and that thread has no event loop — so the timer was created, never ran,
    # and the panel sat on "Speak now…" for ever while the recording finished
    # silently behind it. Reported as "I saw no sign of anything at all", which
    # is precisely what it looked like.
    #
    # A signal is the thread-safe way across: Qt queues it onto the receiving
    # object's thread, which for a widget is the GUI thread. Both carry only
    # plain values — never a widget — because the widgets belong to the GUI
    # thread and the worker must not touch them even to pass them along.
    _level_seen = pyqtSignal(int)          # 0-100, while recording
    _test_result = pyqtSignal(str, bool)   # sentence, was it good

    _OW = 460

    def __init__(self, parent=None):
        super().__init__(parent)
        from core.audio_devices import list_devices, DEFAULT_LABEL
        from memory.config_manager import get_input_device, get_output_device

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            AudioDeviceOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🎧  AUDIO DEVICES")
        hdr.setFont(hud_font(12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        _combo_css = (
            f"QComboBox {{ background: #000d12; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
            f"QComboBox:hover {{ border-color: {C.BORDER_B}; }}"
            f"QComboBox QAbstractItemView {{ background: #000d12; color: {C.TEXT}; "
            f"selection-background-color: {C.PRI_GHO}; border: 1px solid {C.BORDER}; }}"
        )

        _test_css = (
            f"QPushButton {{ background: transparent; color: {C.TEXT_DIM}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; }}"
            f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}"
            f"QPushButton:disabled {{ color: {C.BORDER}; }}"
        )

        def _row(label: str, kind: str, current: str) -> QComboBox:
            cap = QLabel(label)
            cap.setFont(hud_font(8))
            cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(cap)

            box = QComboBox()
            box.setFont(hud_font(9))
            box.setFixedHeight(30)
            box.setStyleSheet(_combo_css)
            # The list is served from a cache warmed on a background thread at
            # startup, so opening this panel never blocks the Qt thread on the
            # host audio API.
            box.addItem(DEFAULT_LABEL, "")
            for name in list_devices(kind):
                box.addItem(name, name)
            idx = box.findData(current) if current else 0
            box.setCurrentIndex(idx if idx >= 0 else 0)
            if current and idx < 0:
                # Saved device is not plugged in right now. Show it rather than
                # silently resetting the user's choice to default.
                box.addItem(f"{current}  (not connected)", current)
                box.setCurrentIndex(box.count() - 1)

            # THE ONE CHECK THE STARTUP PROBE CANNOT MAKE.
            #
            # core/audio_devices decides at launch whether a device opens and
            # whether it moves audio, and it does that with silence. A muted
            # microphone, a level slider at zero and a privacy shutter all pass
            # every one of those tests and still deliver a flat line — the only
            # thing that separates them from a working microphone is a person
            # speaking into it.
            #
            # So the button is here, beside the dropdown, in the panel somebody
            # opens when JARVIS cannot hear them. It replaces a loose
            # `ses_testi.py` in the project root that nobody would ever find.
            btn_row = QHBoxLayout(); btn_row.setSpacing(6)
            btn_row.addWidget(box, 1)
            test = QPushButton("TEST")
            test.setFixedSize(64, 30)
            test.setFont(hud_font(8, QFont.Weight.Bold))
            test.setCursor(Qt.CursorShape.PointingHandCursor)
            test.setStyleSheet(_test_css)
            btn_row.addWidget(test)
            lay.addLayout(btn_row)

            # A meter, because a static label is indistinguishable from a hang.
            # Three seconds of "Speak now" with nothing moving was reported as
            # "I saw no sign of anything" — correctly, since nothing on screen
            # responded to the user's voice.
            meter = QProgressBar()
            meter.setRange(0, 100)
            meter.setValue(0)
            meter.setTextVisible(False)
            meter.setFixedHeight(6)
            meter.setStyleSheet(
                f"QProgressBar {{ background: #000d12; border: 1px solid {C.BORDER}; "
                f"border-radius: 3px; }}"
                f"QProgressBar::chunk {{ background: {C.PRI}; border-radius: 2px; }}")
            meter.hide()
            lay.addWidget(meter)

            result = QLabel("")
            result.setWordWrap(True)
            result.setFont(hud_font(7))
            result.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(result)

            test.clicked.connect(
                lambda _=False, k=kind, b=box, t=test, r=result, m=meter:
                    self._run_test(k, b, t, r, m))
            return box

        # Which row is being tested right now. One at a time — the button is
        # disabled for the duration — so a single slot is enough, and it keeps
        # widgets off the signal payload.
        self._active = None                # (button, label, meter)
        self._level_seen.connect(self._on_level)
        self._test_result.connect(self._on_result)

        self._in_box  = _row("MICROPHONE — what JARVIS hears you with",
                             "input", get_input_device())
        lay.addSpacing(4)
        self._out_box = _row("SPEAKERS — what JARVIS talks through",
                             "output", get_output_device())

        # ── Output volume, beside the output device ──────────────────────────
        #
        # Choosing "Realtek(R) Audio" here and finding it far too quiet used to
        # mean leaving this panel, opening the system sound settings, finding
        # the same endpoint again and moving a slider there. The volume belongs
        # next to the device it applies to.
        _vol_now = None
        try:
            from core.audio_devices import get_output_volume
            # The SELECTED output, not the system default. Somebody puts the
            # assistant on their speakers and keeps everything else in their
            # headphones; a slider labelled with one device that moves the
            # other is worse than no slider at all.
            _vol_now = get_output_volume(self._out_box.currentData() or "")
        except Exception:
            pass

        if _vol_now is not None:
            vcap = QLabel("OUTPUT VOLUME")
            vcap.setFont(hud_font(8))
            vcap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addSpacing(4)
            lay.addWidget(vcap)

            vrow = QHBoxLayout(); vrow.setSpacing(8)
            self._vol = QSlider(Qt.Orientation.Horizontal)
            self._vol.setRange(0, 100)
            self._vol.setValue(int(_vol_now))
            self._vol.setFixedHeight(22)
            self._vol.setStyleSheet(
                f"QSlider::groove:horizontal {{ background: #000d12; height: 4px; "
                f"border: 1px solid {C.BORDER}; border-radius: 2px; }}"
                f"QSlider::sub-page:horizontal {{ background: {C.PRI_DIM}; "
                f"border-radius: 2px; }}"
                f"QSlider::handle:horizontal {{ background: {C.PRI}; width: 10px; "
                f"margin: -5px 0; border-radius: 5px; }}")
            self._vol_lbl = QLabel(f"{int(_vol_now)}%")
            self._vol_lbl.setFont(hud_font(8))
            self._vol_lbl.setFixedWidth(40)
            self._vol_lbl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
            vrow.addWidget(self._vol, 1)
            vrow.addWidget(self._vol_lbl)
            lay.addLayout(vrow)

            # valueChanged fires for every pixel of a drag, and each one is a
            # COM call into the audio endpoint. sliderReleased fires once, when
            # the user has decided — the label still follows the handle so the
            # number moves while they drag.
            self._vol.valueChanged.connect(
                lambda v: self._vol_lbl.setText(f"{v}%"))
            self._vol.sliderReleased.connect(self._apply_volume)
            self._out_box.currentIndexChanged.connect(
                lambda _i: self._volume_follows_device())

        note = QLabel("Applying reconnects the session. Your conversation is kept.")
        note.setWordWrap(True)
        note.setFont(hud_font(7))
        note.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addSpacing(6)
        lay.addWidget(note)

        row = QHBoxLayout(); row.setSpacing(8)
        ok = QPushButton("▸  APPLY")
        ok.setFixedHeight(32)
        ok.setFont(hud_font(9, QFont.Weight.Bold))
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """)
        ok.clicked.connect(self._apply)
        row.addWidget(ok)

        cancel = QPushButton("CLOSE")
        cancel.setFixedHeight(32)
        cancel.setFont(hud_font(9))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel.clicked.connect(self.hide)
        row.addWidget(cancel)
        lay.addLayout(row)

    def _apply_volume(self):
        """Set the system output volume from the slider, off the Qt thread.

        The Windows path goes through COM, which can block for tens of
        milliseconds; that is not long enough to see but is long enough to
        stutter a drag, and there is no reason to make the interface wait for
        it.
        """
        import threading
        value = self._vol.value()
        device = self._out_box.currentData() or ""

        def _work():
            from core import audio_devices
            if not audio_devices.set_output_volume(value, device):
                print(f"[Audio] the volume of '{device}' could not be set "
                      f"to {value}%")

        threading.Thread(target=_work, daemon=True, name="audio-volume").start()

    def _volume_follows_device(self):
        """Re-read the slider when the chosen output changes.

        Each device keeps its own level, so leaving the handle where it was
        would show the previous device's volume against the new device's name —
        and the next drag would then jump it there.
        """
        if not hasattr(self, "_vol"):
            return
        try:
            from core.audio_devices import get_output_volume
            now = get_output_volume(self._out_box.currentData() or "")
        except Exception:
            now = None
        if now is None:
            return
        self._vol.blockSignals(True)
        self._vol.setValue(int(now))
        self._vol.blockSignals(False)
        self._vol_lbl.setText(f"{int(now)}%")

    def _run_test(self, kind, box, button, label, meter=None):
        """Record or play for real, off the Qt thread.

        Both calls block for seconds — recording waits for the user to speak,
        the tone waits for itself — and doing that on the Qt thread freezes the
        HUD, which is the mistake Mark LV already paid for once with a 2.1
        second wake-word import in the settings drawer.

        Results come back by signal, not by timer. See the note on
        `_level_seen` above for why that distinction is the whole feature.
        """
        import threading

        name = box.currentData() or ""
        self._active = (button, label, meter)
        button.setEnabled(False)
        label.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        label.setText("Speak now…" if kind == "input" else "Playing a tone…")
        if meter is not None and kind == "input":
            meter.setValue(0)
            meter.show()

        def _work():
            from core import audio_devices
            try:
                if kind == "input":
                    res = audio_devices.measure_input(
                        name,
                        on_level=lambda f: self._level_seen.emit(int(f * 100)))
                    text = f"peak {res['peak']}  —  {res['verdict']}"
                else:
                    res = audio_devices.play_tone(name)
                    text = res["verdict"]
                good = bool(res.get("ok", False))
            except Exception as e:
                text, good = f"The test itself failed: {e}", False
            self._test_result.emit(text, good)

        threading.Thread(target=_work, daemon=True, name=f"audio-test-{kind}").start()

    def _on_level(self, value: int):
        """A live level, already on the GUI thread thanks to the signal."""
        if self._active and self._active[2] is not None:
            self._active[2].setValue(max(0, min(100, value)))

    def _on_result(self, text: str, good: bool):
        if not self._active:
            return
        button, label, meter = self._active
        self._active = None
        button.setEnabled(True)
        if meter is not None:
            meter.setValue(0)
            meter.hide()
        label.setStyleSheet(
            f"color: {C.PRI if good else C.TEXT_DIM}; background: transparent;")
        label.setText(text)

    def _apply(self):
        from memory.config_manager import (
            get_input_device, get_output_device,
            save_input_device, save_output_device,
        )
        new_in  = self._in_box.currentData()  or ""
        new_out = self._out_box.currentData() or ""
        changed = (new_in != get_input_device()) or (new_out != get_output_device())
        save_input_device(new_in)
        save_output_device(new_out)
        self.hide()
        # Only rebuild the session if something actually moved — a no-op Apply
        # should not cost a reconnect.
        if changed:
            self.picked.emit()


class MemoryOverlay(_HudOverlay):
    """Everything JARVIS has stored about you, and when it learned it.

    Memory used to be a 2200-character store that deleted its oldest entries
    when full and mentioned it only on stdout. The cap is gone; this panel is
    the other half of that change — a memory you cannot inspect is a memory you
    cannot trust, and 'delete' has to be something the person can do."""

    _OW = 520

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            MemoryOverlay {{
                background: rgba(0, 6, 10, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(20, 16, 20, 16)
        self._lay.setSpacing(5)
        self._rebuild()

    def _clear_layout(self):
        """Take every item out of the layout and detach it from the widget tree
        in this call.

        deleteLater() on its own is not enough: it queues destruction for the
        next event-loop pass, and until then the old rows are still children of
        this widget and still paint — which is what drew half of the previous
        panel over the new one. setParent(None) removes them from the tree now;
        deleteLater() then frees them safely."""
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w is not None:
                # hide() stops it painting in this frame; deleteLater() frees it
                # safely afterwards. setParent(None) would also stop the paint,
                # but it turns the widget into a top-level window for the moment
                # between the two calls, which is not something to leave lying
                # around inside a click handler.
                w.hide()
                w.deleteLater()
                continue
            sub = item.layout()
            if sub is not None:
                while sub.count():
                    si = sub.takeAt(0)
                    sw = si.widget()
                    if sw is not None:
                        sw.hide()
                        sw.deleteLater()
                sub.deleteLater()

    def _settle(self, before):
        """Size the panel to its content, re-centre it, and repaint what the old
        size covered.

        The re-size has to happen here rather than at the end of _rebuild
        because Qt has not polished the freshly-created children at that point,
        so the size hint it would read is the empty-layout one. Measured: a
        first adjustSize() returned 32 px for a panel whose content needed 155,
        and a second call — after the same widgets had been through the event
        loop — returned 155. So this runs twice: once now, once on the next
        turn, from _rebuild.

        The re-centre and the repaint are needed because the overlay is placed
        by hand and is in no layout: shrinking it leaves it off-centre and
        leaves its former pixels on screen, since nothing tells the parent that
        region changed. The repaint has to cover the union of the old and new
        rectangles."""
        self._lay.invalidate()
        self._lay.activate()
        self.updateGeometry()
        self.adjustSize()

        p = self.parentWidget()
        if p is None:
            self.update()
            return
        self.move(max(0, (p.width()  - self.width())  // 2),
                  max(0, (p.height() - self.height()) // 2))
        p.update(before.united(self.geometry()))
        self.update()

    def _rebuild(self):
        before = self.geometry()
        self._clear_layout()

        from memory.memory_manager import all_entries_for_ui

        hdr = QLabel("🧠  WHAT JARVIS REMEMBERS")
        hdr.setFont(hud_font(12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        self._lay.addWidget(sep)

        rows = all_entries_for_ui()

        cap = QLabel(f"{len(rows)} stored facts — newest first. A short summary "
                     f"rides in the session prompt (to the model provider, if you "
                     f"use one); the full file stays in memory/long_term.json on "
                     f"this machine. EDIT corrects a fact and keeps the old value; "
                     f"× forgets it.")
        cap.setWordWrap(True)
        cap.setFont(hud_font(7))
        cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        self._lay.addWidget(cap)

        # Facts and conversations are different stores, and the panel is the
        # only place a person can see that the second one exists at all.
        try:
            from memory import episodes
            if episodes.DB_PATH.exists():
                _turns = int(episodes.stats().get("turns") or 0)
                conv_text = (f"Conversations: {_turns} turns searchable on this "
                             f"machine — ask what we said about something.")
            else:
                conv_text = ("Conversations are logged here as you talk; ask what "
                             "we said about something.")
        except Exception:
            conv_text = ""
        if conv_text:
            conv = QLabel(conv_text)
            conv.setWordWrap(True)
            conv.setFont(hud_font(7))
            conv.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            self._lay.addWidget(conv)

        if not rows:
            empty = QLabel("Nothing stored yet.")
            empty.setFont(hud_font(9))
            empty.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            self._lay.addWidget(empty)
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFixedHeight(min(420, 54 * len(rows) + 10))
            scroll.setStyleSheet(
                f"QScrollArea {{ border: 1px solid {C.BORDER}; border-radius: 3px; "
                f"background: transparent; }}"
            )
            inner = QWidget()
            ilay  = QVBoxLayout(inner)
            ilay.setContentsMargins(6, 6, 6, 6)
            ilay.setSpacing(3)

            for r in rows:
                line = QHBoxLayout(); line.setSpacing(6)
                txt = QLabel(f"<b>{r['key'].replace('_', ' ')}</b> "
                             f"<span style='color:{C.TEXT_MED}'>— {r['value']}</span>")
                txt.setWordWrap(True)
                txt.setFont(hud_font(8))
                txt.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
                line.addWidget(txt, 1)

                source = str(r.get("source") or "legacy")
                source_word = {"conversation": "said", "tool": "tool",
                               "correction": "fixed", "import": "imported",
                               "legacy": "stored"}.get(source, source)
                bits = [r["category"][:4], r["updated"] or r.get("created") or "—",
                        source_word]
                confidence = float(r.get("confidence", 1.0) or 1.0)
                if confidence < 0.85:
                    bits.append(f"{int(confidence * 100)}%")
                meta = QLabel(" · ".join(bits))
                meta.setFont(hud_font(7))
                meta.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                meta.setToolTip(
                    f"Source: {source}\n"
                    f"Learned: {r.get('created') or 'unknown'}\n"
                    f"Updated: {r.get('updated') or 'unknown'}\n"
                    f"Confidence: {int(confidence * 100)}%\n"
                    f"Previous values kept: {int(r.get('history') or 0)}")
                line.addWidget(meta)

                # "EDIT", not a pencil glyph: the display face has no U+270E and
                # Qt's fallback drew a box on Windows.
                ed = QPushButton("EDIT")
                ed.setFixedSize(32, 20)
                ed.setFont(hud_font(6, QFont.Weight.Bold))
                ed.setCursor(Qt.CursorShape.PointingHandCursor)
                ed.setToolTip("Correct this fact (the old value is kept)")
                ed.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI}; }}
                """)
                ed.clicked.connect(
                    lambda _=False, c=r["category"], k=r["key"], v=r["value"]:
                    self._correct(c, k, v))
                line.addWidget(ed)

                rm = QPushButton("✕")
                rm.setFixedSize(20, 20)
                rm.setFont(hud_font(8, QFont.Weight.Bold))
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.setToolTip("Forget this")
                rm.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; }}
                """)
                rm.clicked.connect(
                    lambda _=False, c=r["category"], k=r["key"]: self._forget(c, k))
                line.addWidget(rm)

                holder = QWidget()
                holder.setLayout(line)
                ilay.addWidget(holder)

            ilay.addStretch()
            scroll.setWidget(inner)
            self._lay.addWidget(scroll)

        close = QPushButton("CLOSE")
        close.setFixedHeight(30)
        close.setFont(hud_font(9))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close.clicked.connect(self.hide)
        self._lay.addWidget(close)

        self._settle(before)
        # …and again once Qt has polished the new children, because the size
        # hint is not final until then. Harmless when the first pass already
        # got it right: _settle is idempotent.
        QTimer.singleShot(0, lambda g=before: self._settle(g))

    def _forget(self, category: str, key: str):
        from memory.memory_manager import forget
        forget(key, category)
        # Rebuild on the NEXT event-loop turn, not inside this click handler.
        # The rebuild destroys the very ✕ button that emitted this signal, and
        # Qt is entitled to touch the sender after a slot returns; tearing it
        # down mid-emission is how a widget ends up half-alive on screen.
        QTimer.singleShot(0, self._rebuild)

    def _correct(self, category: str, key: str, current: str):
        label = key.replace("_", " ")
        value, ok = QInputDialog.getText(
            self, "Correct memory",
            f"New value for {label}:\n(the previous value stays in its history)",
            text=current)
        new_value = (value or "").strip()
        if not ok or not new_value or new_value == current:
            return
        from memory.memory_manager import correct
        correct(key, new_value, category, reason="edited in the memory panel")
        QTimer.singleShot(0, self._rebuild)


class _ScrollSafeCombo(QComboBox):
    """A dropdown that does not change when you scroll past it.

    Qt's default is that a combo box under the pointer swallows the wheel and
    steps its own value with it. Inside a scrolling panel that is not a
    convenience, it is a trap: scrolling down the list of settings silently
    changes whichever ones the pointer crossed on the way, and nothing on screen
    says so. It was reported as "selections move around when I scroll", and it
    is the same bug every Qt settings panel has until somebody fixes it.

    The wheel is only accepted when the box has been clicked into. Otherwise the
    event is passed up, which is what makes the panel scroll instead.
    """

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        # StrongFocus so it can still be tabbed to and used from the keyboard;
        # the wheel is gated on having focus, not on being focusable.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()




class ClipboardPanel(QWidget):
    """Floating panel shown when text is copied — offers quick Jarvis actions."""

    action_requested = pyqtSignal(str)
    _W, _H = 326, 112

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ClipboardPanel {{
                background: rgba(0, 8, 14, 248);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._W)
        self._clip_text = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 7)
        lay.setSpacing(4)

        hdr = QHBoxLayout(); hdr.setSpacing(4)
        icon_lbl = QLabel("◈  CLIPBOARD DETECTED")
        icon_lbl.setFont(hud_font(7, QFont.Weight.Bold))
        icon_lbl.setStyleSheet(f"color: {C.ACC2}; background: transparent;")
        hdr.addWidget(icon_lbl); hdr.addStretch()
        x_btn = QPushButton("✕")
        x_btn.setFixedSize(16, 16)
        x_btn.setFont(hud_font(8))
        x_btn.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        x_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        x_btn.clicked.connect(self.hide)
        hdr.addWidget(x_btn)
        lay.addLayout(hdr)

        self._preview = QLabel()
        self._preview.setFont(hud_font(8))
        self._preview.setStyleSheet(f"""
            color: {C.TEXT}; background: {C.PANEL2};
            border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 6px;
        """)
        self._preview.setWordWrap(False)
        self._preview.setFixedHeight(28)
        lay.addWidget(self._preview)

        btn_row = QHBoxLayout(); btn_row.setSpacing(4)
        _bs = (f"QPushButton {{ background: {C.PANEL2}; color: {C.TEXT_MED}; "
               f"border: 1px solid {C.BORDER}; border-radius: 2px; }}"
               f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}")
        for label, cmd_fmt in [
            ("TRANSLATE", "Translate this text to English: {text}"),
            ("SUMMARISE", "Summarise this: {text}"),
            ("EXPLAIN",   "Explain this: {text}"),
            ("FIX",       "Fix grammar and spelling: {text}"),
        ]:
            b = QPushButton(label)
            b.setFixedHeight(22)
            b.setFont(hud_font(7, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(_bs)
            b.clicked.connect(lambda _, c=cmd_fmt: self._trigger(c))
            btn_row.addWidget(b)
        lay.addLayout(btn_row)

        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.timeout.connect(self.hide)
        self.hide()

    def _trigger(self, cmd_fmt: str):
        if self._clip_text:
            self.action_requested.emit(cmd_fmt.format(text=self._clip_text[:800]))
        self.hide()

    def show_clipboard(self, text: str):
        self._clip_text = text
        preview = text[:58].replace('\n', ' ')
        if len(text) > 58:
            preview += "…"
        self._preview.setText(f'"{preview}"')
        self.show(); self.raise_()
        self._dismiss_timer.start(8000)


class PluginSettingsOverlay(QWidget):
    """Floating overlay — renders per-plugin settings forms.

    Fully generic: it iterates the settings schemas a plugin declared via its
    PLUGIN_SETTINGS constant (delivered by PluginRegistry.settings_schemas) and
    builds a form for each. It knows NOTHING about any specific plugin, so the
    core stays clean and plugins remain pure drop-in — install a plugin that
    declares fields (e.g. the 3D-printer suite) and its section appears here;
    install none and this panel simply says there's nothing to configure.
    """

    _test_done = pyqtSignal(str, bool, str)   # namespace, ok, message
    _OW = 460

    def __init__(self, sections: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginSettingsOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self._sections = sections or []
        self._widgets: dict[tuple, object] = {}    # (namespace, key) -> input widget
        self._types:   dict[tuple, str]    = {}     # (namespace, key) -> field type
        self._status_labels: dict[str, QLabel] = {} # namespace -> status QLabel
        self._test_done.connect(self._on_test_done)

        self._fs = (f"QLineEdit {{ background: #000d12; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
                    f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(8)

        root.addWidget(self._lbl("⚙  PLUGIN SETTINGS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        root.addWidget(sep)

        if not self._sections:
            root.addWidget(self._lbl(
                "No configurable plugins are installed.\nDrop a plugin that needs "
                "settings (like the 3D-printer suite) into the plugins folder and "
                "it will show up here.", 9, color=C.TEXT_DIM))
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setStyleSheet("QScrollArea { background: transparent; }")
            inner = QWidget()
            inner.setStyleSheet("background: transparent;")
            form = QVBoxLayout(inner)
            form.setContentsMargins(0, 0, 6, 0)
            form.setSpacing(6)
            for sec in self._sections:
                self._build_section(form, sec)
            form.addStretch(1)
            scroll.setWidget(inner)
            root.addWidget(scroll, 1)

        # ── bottom buttons ───────────────────────────────────────────────────
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        if self._sections:
            save_btn = QPushButton("▸  SAVE")
            save_btn.setFixedHeight(34)
            save_btn.setFont(hud_font(9, QFont.Weight.Bold))
            save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            save_btn.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
            """)
            save_btn.clicked.connect(self._save_all)
            btn_row.addWidget(save_btn)

        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(34)
        close_btn.setFont(hud_font(9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _lbl(self, txt, fs=9, bold=False, color=C.PRI,
             align=Qt.AlignmentFlag.AlignLeft):
        w = QLabel(txt); w.setAlignment(align); w.setWordWrap(True)
        w.setFont(hud_font(fs,
                        QFont.Weight.Bold if bold else QFont.Weight.Normal))
        w.setStyleSheet(f"color: {color}; background: transparent;")
        return w

    def _build_section(self, form: QVBoxLayout, sec: dict):
        ns     = sec.get("namespace") or sec.get("plugin") or "plugin"
        title  = sec.get("title") or ns
        fields = sec.get("fields") or []
        values = sec.get("values") or {}

        form.addSpacing(4)
        form.addWidget(self._lbl(title, 10, True, C.PRI))

        for field in fields:
            if not isinstance(field, dict) or not field.get("key"):
                continue
            key   = field["key"]
            ftype = (field.get("type") or "text").lower()
            label = field.get("label") or key
            default = field.get("default")
            stored  = values.get(key, default)

            form.addWidget(self._lbl(label.upper(), 8, color=C.TEXT_DIM))

            if ftype == "choice":
                w = QComboBox()
                w.addItems([str(o) for o in field.get("options", [])])
                w.setFont(hud_font(9))
                w.setFixedHeight(30)
                w.setStyleSheet(
                    f"QComboBox {{ background: #000d12; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 2px 8px; }}"
                    f"QComboBox QAbstractItemView {{ background: #000d12; color: {C.TEXT}; "
                    f"selection-background-color: {C.PRI_GHO}; }}")
                if stored is not None:
                    w.setCurrentText(str(stored))
            elif ftype == "toggle":
                w = QPushButton()
                w.setCheckable(True)
                w.setChecked(bool(stored))
                w.setFixedHeight(28)
                w.setFont(hud_font(8, QFont.Weight.Bold))
                w.setCursor(Qt.CursorShape.PointingHandCursor)
                self._style_toggle(w)
                w.toggled.connect(lambda _=False, b=w: self._style_toggle(b))
            else:  # text / password
                w = QLineEdit("" if stored is None else str(stored))
                w.setFont(hud_font(10))
                w.setFixedHeight(30)
                w.setStyleSheet(self._fs)
                if field.get("placeholder"):
                    w.setPlaceholderText(str(field["placeholder"]))
                if ftype == "password":
                    w.setEchoMode(QLineEdit.EchoMode.Password)

            self._widgets[(ns, key)] = w
            self._types[(ns, key)]   = ftype
            form.addWidget(w)

        # optional test/connect action button + status line
        action = sec.get("action")
        if isinstance(action, dict) and callable(action.get("run")):
            form.addSpacing(2)
            ab = QPushButton(str(action.get("label") or "TEST"))
            ab.setFixedHeight(30)
            ab.setFont(hud_font(8, QFont.Weight.Bold))
            ab.setCursor(Qt.CursorShape.PointingHandCursor)
            ab.setStyleSheet(f"""
                QPushButton {{ background: #00091a; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
            """)
            ab.clicked.connect(lambda _=False, n=ns: self._run_action(n))
            form.addWidget(ab)

        status = self._lbl("", 8, color=C.TEXT_DIM)
        self._status_labels[ns] = status
        form.addWidget(status)

        line = QFrame(); line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"color: {C.BORDER}; margin: 4px 0;")
        form.addWidget(line)

    def _style_toggle(self, btn: QPushButton):
        on = btn.isChecked()
        btn.setText("ON" if on else "OFF")
        if on:
            btn.setStyleSheet(f"QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI}; "
                              f"border: 1px solid {C.PRI}; border-radius: 3px; }}")
        else:
            btn.setStyleSheet(f"QPushButton {{ background: transparent; color: {C.TEXT_MED}; "
                              f"border: 1px solid {C.BORDER}; border-radius: 3px; }}")

    # ── data ──────────────────────────────────────────────────────────────────
    def _gather(self, ns: str) -> dict:
        out = {}
        for (n, key), w in self._widgets.items():
            if n != ns:
                continue
            t = self._types.get((n, key), "text")
            if t == "choice":
                out[key] = w.currentText()
            elif t == "toggle":
                out[key] = w.isChecked()
            else:
                out[key] = w.text().strip()
        return out

    def _save_ns(self, ns: str):
        from memory.config_manager import save_plugin_config
        save_plugin_config(ns, self._gather(ns))

    def _save_all(self):
        for sec in self._sections:
            ns = sec.get("namespace") or sec.get("plugin")
            if ns:
                self._save_ns(ns)
                lbl = self._status_labels.get(ns)
                if lbl:
                    lbl.setText("Saved ✓")
                    lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")

    def _run_action(self, ns: str):
        sec = next((s for s in self._sections
                    if (s.get("namespace") or s.get("plugin")) == ns), None)
        if not sec:
            return
        run_fn = (sec.get("action") or {}).get("run")
        if not callable(run_fn):
            return
        self._save_ns(ns)                 # persist what the user typed before testing
        values = self._gather(ns)
        lbl = self._status_labels.get(ns)
        if lbl:
            lbl.setText("Testing…")
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")

        def worker():
            try:
                res = run_fn(values)
                if isinstance(res, tuple) and len(res) == 2:
                    ok, msg = bool(res[0]), str(res[1])
                else:
                    ok, msg = bool(res), str(res)
            except Exception as e:
                ok, msg = False, str(e)
            self._test_done.emit(ns, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_test_done(self, ns: str, ok: bool, msg: str):
        lbl = self._status_labels.get(ns)
        if not lbl:
            return
        lbl.setText(msg)
        color = C.PRI if ok else "#ff6b6b"
        lbl.setStyleSheet(f"color: {color}; background: transparent;")


class RemoteKeyOverlay(QWidget):
    """Floating overlay — QR code for instant phone pairing + manual key fallback."""

    closed = pyqtSignal()
    _net_done = pyqtSignal(bool)

    _OW, _OH = 400, 465

    def __init__(self, url: str, key: str, auto_login_url: str = "",
                 manual_url: str = "", expiry_secs: int = 600, parent=None,
                 bind_error: str = ""):
        super().__init__(parent)
        self._net_done.connect(self._on_net_done)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            RemoteKeyOverlay {{
                background: rgba(0, 4, 12, 0.95);
                border: 1px solid {C.BORDER_B};
                border-radius: 14px;
            }}
        """)
        self._expiry          = time.time() + expiry_secs
        self._on_new_key      = None
        self._auto_login_url  = auto_login_url
        self._manual_url      = manual_url or url

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 16, 24, 16)
        lay.setSpacing(5)

        def _lbl(txt, fs=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(hud_font(fs,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            w.setWordWrap(True)
            return w

        lay.addWidget(_lbl("◈  REMOTE ACCESS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep)

        # ── QR code ───────────────────────────────────────────────────────────
        self._qr_label = QLabel()
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._qr_label.setFixedSize(176, 176)
        self._qr_label.setStyleSheet(
            "background: white; border-radius: 10px; padding: 4px;"
        )
        qr_row = QHBoxLayout()
        qr_row.addStretch()
        qr_row.addWidget(self._qr_label)
        qr_row.addStretch()
        lay.addLayout(qr_row)

        self._update_qr(auto_login_url)

        lay.addWidget(_lbl("Scan with phone camera to connect instantly", 8, color=C.TEXT_DIM))

        # THE ONE FAILURE THAT LOOKS LIKE THE SERVER BEING OFF.
        #
        # Windows writes a BLOCK rule for an executable when its "Allow access?"
        # prompt is dismissed, and a block overrides every allow rule there is —
        # including the port rule this app carefully creates. The phone then
        # reports "refused to connect" while the server is running perfectly.
        #
        # It is invisible from the HUD, which is where the person scanning the
        # QR code is looking, and it is per-EXECUTABLE: the shortcut runs
        # pythonw.exe while an editor runs python.exe, so it can block one launch
        # method and not the other on the same machine. That difference is
        # unguessable without being told, so it is said here.
        # Whatever is stopping this from working, say it HERE — beside the QR
        # code, where the person about to scan it is looking. A dashboard that
        # cannot be reached and does not explain why is the single most
        # frustrating failure this app has.
        if bind_error:
            lay.addWidget(_lbl("⚠  " + bind_error, 8, color="#f4b942"))

        try:
            from dashboard.server import blocking_firewall_rules
            _blocked = blocking_firewall_rules()
        except Exception:
            _blocked = []
        if _blocked:
            warn = _lbl(
                "⚠  Windows is blocking incoming connections to this copy of "
                "Python, so your phone cannot reach this page. Restart JARVIS "
                "and accept the Windows prompt, or remove the rules named "
                + ", ".join(sorted({n for n, _ in _blocked}))
                + " under Windows Defender Firewall → Inbound Rules.",
                8, color="#f4b942")
            lay.addWidget(warn)

        # Public Wi-Fi blocks the LAN before the firewall is even consulted.
        # This is the one failure the app cannot fix silently — changing a
        # network's security profile is the user's decision, so it is a button
        # that says exactly what it will do.
        try:
            from dashboard.server import network_is_public
            _public = network_is_public()
        except Exception:
            _public = False
        self._net_note = None
        if _public:
            self._net_note = _lbl(
                "⚠  This network is set to Public in Windows, which blocks "
                "phones on the same network. If it is your own network, make "
                "it Private.", 8, color="#f4b942")
            lay.addWidget(self._net_note)
            net_btn = QPushButton("FIX NETWORK")
            net_btn.setFixedHeight(30)
            net_btn.setFont(hud_font(8, QFont.Weight.Bold))
            net_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            net_btn.setStyleSheet(f"""
                QPushButton {{
                    background: {C.PANEL}; color: #f4b942;
                    border: 1px solid #f4b942; border-radius: 5px;
                }}
                QPushButton:hover {{ background: {C.PANEL2}; }}
                QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; }}
            """)
            net_btn.clicked.connect(self._fix_network)
            lay.addWidget(net_btn)
            self._net_btn = net_btn

        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep2)

        lay.addWidget(_lbl("Or enter manually:", 7, color=C.TEXT_DIM,
                           align=Qt.AlignmentFlag.AlignLeft))

        self._url_lbl = QLabel(self._manual_url)
        self._url_lbl.setFont(hud_font(8))
        self._url_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        self._url_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._url_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self._url_lbl)

        self._key_lbl = QLabel(key)
        self._key_lbl.setFont(hud_font(28, QFont.Weight.Bold))
        self._key_lbl.setStyleSheet(f"""
            color: {C.ACC};
            background: {C.PANEL2};
            border: 1px solid {C.BORDER_B};
            border-radius: 8px;
            padding: 6px 4px;
            letter-spacing: 10px;
        """)
        self._key_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._key_lbl)

        self._timer_lbl = QLabel()
        self._timer_lbl.setFont(hud_font(8))
        self._timer_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._timer_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._timer_lbl)

        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        new_btn = QPushButton("NEW KEY")
        new_btn.setFixedHeight(32)
        new_btn.setFont(hud_font(8, QFont.Weight.Bold))
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL}; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 5px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        new_btn.clicked.connect(self._refresh_key)
        btn_row.addWidget(new_btn)

        close_btn = QPushButton("DISMISS")
        close_btn.setFixedHeight(32)
        close_btn.setFont(hud_font(8, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 5px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self._do_close)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)

        self._ctimer = QTimer(self)
        self._ctimer.timeout.connect(self._tick)
        self._ctimer.start(1000)
        self._tick()

    def set_new_key_callback(self, fn) -> None:
        self._on_new_key = fn

    # ── Network profile ─────────────────────────────────────────────────────
    # Only shown when Windows reports a Public profile. Changing that setting
    # needs elevation and changes what the network is trusted with, so it is
    # never done behind the user's back: the button says what it will do, the
    # UAC dialog is the second confirmation, and the result is checked rather
    # than assumed.

    def _fix_network(self) -> None:
        btn = getattr(self, "_net_btn", None)
        if btn is not None:
            btn.setEnabled(False)
            btn.setText("ASKING WINDOWS…")

        def work() -> None:
            try:
                from dashboard.server import fix_network_profile
                ok = bool(fix_network_profile())
            except Exception:
                ok = False
            self._net_done.emit(ok)

        threading.Thread(target=work, daemon=True,
                         name="dashboard-net-fix").start()

    def _on_net_done(self, ok: bool) -> None:
        btn = getattr(self, "_net_btn", None)
        if btn is not None:
            btn.setEnabled(True)
            btn.setText("NETWORK IS PRIVATE" if ok else "TRY AGAIN")
        note = getattr(self, "_net_note", None)
        if note is not None:
            if ok:
                note.setText("This network is Private now — scan the QR code "
                             "again or refresh the page on your phone.")
                note.setStyleSheet(f"color: {C.GREEN}; background: transparent;")
            else:
                note.setText("Windows did not apply the change. Set it by hand: "
                             "Settings → Network & internet → Wi-Fi → your "
                             "network → Private.")
                note.setStyleSheet("color: #f4b942; background: transparent;")

    def _update_qr(self, url: str) -> None:
        if not url:
            self._qr_label.setText("—")
            return
        try:
            import qrcode as _qrmod
            from io import BytesIO
            qr = _qrmod.QRCode(
                box_size=5, border=2,
                error_correction=_qrmod.constants.ERROR_CORRECT_M,
            )
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = BytesIO()
            img.save(buf, format="PNG")
            px = QPixmap()
            px.loadFromData(buf.getvalue())
            self._qr_label.setPixmap(
                px.scaled(170, 170,
                          Qt.AspectRatioMode.KeepAspectRatio,
                          Qt.TransformationMode.SmoothTransformation)
            )
        except ImportError:
            self._qr_label.setText("pip install\nqrcode[pil]")
            self._qr_label.setFont(hud_font(8))
            self._qr_label.setStyleSheet(
                "color: #888; background: white; border-radius: 10px; padding: 4px;"
            )
        except Exception:
            self._qr_label.setText(url[:28])
            self._qr_label.setFont(hud_font(7))
            self._qr_label.setStyleSheet(
                f"color: {C.PRI}; background: white; border-radius: 10px; padding: 4px;"
            )

    def _tick(self):
        remaining = max(0, int(self._expiry - time.time()))
        m, s = divmod(remaining, 60)
        self._timer_lbl.setText(f"Key expires in  {m:02d}:{s:02d}")
        if remaining == 0:
            self._do_close()

    def mark_connected(self) -> None:
        """Call from any thread when a phone successfully connects."""
        self._ctimer.stop()
        self._key_lbl.setText("CONNECTED")
        self._key_lbl.setStyleSheet(f"""
            color: {C.GREEN};
            background: rgba(34,197,94,0.08);
            border: 2px solid rgba(34,197,94,0.4);
            border-radius: 8px;
            padding: 6px 4px;
            letter-spacing: 4px;
        """)
        self._qr_label.setText("✓")
        self._qr_label.setFont(hud_font(54, QFont.Weight.Bold))
        self._qr_label.setStyleSheet(
            "color: #00ff88; background: #001a0d; border-radius: 10px;"
        )
        self._timer_lbl.setText("Phone connected — JARVIS ready")
        self._timer_lbl.setStyleSheet(f"color: {C.GREEN}; background: transparent;")

    def _refresh_key(self):
        if self._on_new_key:
            result = self._on_new_key()
            if result:
                url    = result[0]
                key    = result[1]
                auto   = result[2] if len(result) >= 3 else ""
                manual = result[3] if len(result) >= 4 else url
                self._manual_url     = manual or url
                self._url_lbl.setText(self._manual_url)
                self._key_lbl.setText(key)
                self._auto_login_url = auto
                self._update_qr(auto or url)
                self._expiry = time.time() + 600
                self._key_lbl.setStyleSheet(f"""
                    color: {C.ACC};
                    background: {C.PANEL2};
                    border: 1px solid {C.BORDER_B};
                    border-radius: 8px;
                    padding: 6px 4px;
                    letter-spacing: 10px;
                """)
                self._timer_lbl.setStyleSheet(
                    f"color: {C.TEXT_MED}; background: transparent;"
                )
                self._ctimer.start(1000)
                self._tick()

    def _do_close(self):
        self._ctimer.stop()
        self.hide()
        self.closed.emit()


# ═════════════════════════════════════════════════════════════════════════════
#  Cinematic surfaces: boot, SITREP command centre, proactive alerts
# ═════════════════════════════════════════════════════════════════════════════
# These are the first things in the app that are not a panel: they take the
# whole window for a moment and give it back. Everything is painted at paint
# time from the palette, so the live accent picker repaints them too.

def _short_seconds(seconds) -> str:
    try:
        s = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "--"
    if s < 60:
        return "<1m"
    minutes = int(s // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h" if not minutes else f"{hours}h {minutes:02d}m"


def _colour(name, default: str = "PRI") -> QColor:
    """A palette name or hex value, resolved now (painting follows re-themes)."""
    if isinstance(name, str) and name and not name.startswith("#"):
        return qcol(getattr(C, name, getattr(C, default)))
    return qcol(name or getattr(C, default))


def _wrap_lines(p: QPainter, text: str, width: float, max_lines: int) -> list[str]:
    """Word-wrap with an ellipsis on the last visible line. Paint-time only."""
    text = " ".join(str(text or "").split())
    if not text or width <= 0 or max_lines <= 0:
        return []
    fm = p.fontMetrics()
    words = text.split(" ")
    lines: list[str] = []
    cur = ""
    for i, word in enumerate(words):
        trial = word if not cur else cur + " " + word
        if fm.horizontalAdvance(trial) <= width:
            cur = trial
            continue
        if cur:
            lines.append(cur)
            cur = word
        else:
            lines.append(fm.elidedText(word, Qt.TextElideMode.ElideRight, int(width)))
            cur = ""
        if len(lines) == max_lines:
            rest = " ".join(words[i:])
            if rest:
                lines[-1] = fm.elidedText(lines[-1] + " " + rest,
                                          Qt.TextElideMode.ElideRight, int(width))
            return lines
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines[:max_lines]


class BootSequence(_HudOverlay):
    """The three seconds between the window appearing and the HUD owning it.

    Not a splash screen: it is the boot checklist from core/sitrep, revealed a
    line at a time while the core spins up. It is skipped by a click or any key,
    and it never blocks session startup — main.py is already connecting while
    this is on screen.
    """

    finished = pyqtSignal()
    DURATION = 3.2

    def __init__(self, checks: list[dict], assistant_name: str = "JARVIS",
                 parent=None, duration: float | None = None):
        super().__init__(parent)
        self._checks = list(checks or [])
        self._name = str(assistant_name or "JARVIS").upper()
        self._duration = max(1.2, float(duration or self.DURATION))
        self._t = 0.0
        self._started = 0.0
        self._done = False
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoFillBackground(False)

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        self.show()
        self.raise_()
        self.setFocus()
        self._started = time.monotonic()
        self._timer.start()

    def set_preview_time(self, seconds: float) -> None:
        """Freeze a frame for a screenshot or a visual test."""
        self._timer.stop()
        self._t = max(0.0, float(seconds))
        self.update()

    def _tick(self) -> None:
        self._t = max(0.0, time.monotonic() - self._started)
        if self._t >= self._duration:
            self.finish()
        else:
            self.update()

    def finish(self) -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        self.finished.emit()

    def mousePressEvent(self, event):
        self.finish()
        event.accept()

    def keyPressEvent(self, event):
        self.finish()
        event.accept()

    def closeEvent(self, event):
        self._timer.stop()
        super().closeEvent(event)

    # -- painting -----------------------------------------------------------
    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        p.fillRect(self.rect(), qcol(C.BG))

        wash = QRadialGradient(W / 2, H * 0.33, max(W, H) * 0.72)
        wash.setColorAt(0.0, with_alpha(C.PRI, 0.16))
        wash.setColorAt(0.45, with_alpha(C.PRI, 0.04))
        wash.setColorAt(1.0, with_alpha(C.BG, 0.0))
        p.fillRect(self.rect(), QBrush(wash))

        p.setPen(QPen(with_alpha(C.PRI, 0.045), 1))
        step = 46
        for x in range(0, int(W) + step, step):
            p.drawLine(QLineF(x, 0, x, H))
        for y in range(0, int(H) + step, step):
            p.drawLine(QLineF(0, y, W, y))

        sweep_y = (self._t * 70) % (H + 160) - 80
        sg = QLinearGradient(0, sweep_y - 60, 0, sweep_y + 60)
        sg.setColorAt(0.0, with_alpha(C.PRI, 0.0))
        sg.setColorAt(0.5, with_alpha(C.PRI, 0.10))
        sg.setColorAt(1.0, with_alpha(C.PRI, 0.0))
        p.fillRect(QRectF(0, sweep_y - 60, W, 120), QBrush(sg))

        progress = min(1.0, self._t / max(0.001, self._duration * 0.82))
        cx = W / 2
        r = max(64.0, min(150.0, min(W, H) * 0.155))
        cy = max(r + 34, H * 0.28)

        # Outer ring and graduations.
        p.setPen(QPen(blend(C.PRI, 0.22), 1))
        p.drawEllipse(QPointF(cx, cy), r * 1.12, r * 1.12)
        for i in range(60):
            a = math.radians(i * 6 - 90)
            long = i % 5 == 0
            r0 = r * (1.02 if long else 1.07)
            p.setPen(QPen(blend(C.PRI, 0.42 if long else 0.17),
                          1.2 if long else 1.0))
            p.drawLine(QLineF(cx + math.cos(a) * r0, cy + math.sin(a) * r0,
                              cx + math.cos(a) * r * 1.12,
                              cy + math.sin(a) * r * 1.12))

        # Counter-rotating arcs.
        p.setPen(QPen(with_alpha(C.PRI, 0.90), 2.2))
        p.drawArc(QRectF(cx - r * 0.92, cy - r * 0.92, r * 1.84, r * 1.84),
                  int((-self._t * 90) % 360 * 16), 70 * 16)
        p.setPen(QPen(with_alpha(C.ACC, 0.72), 1.6))
        p.drawArc(QRectF(cx - r * 0.76, cy - r * 0.76, r * 1.52, r * 1.52),
                  int((self._t * 140 + 120) % 360 * 16), 42 * 16)
        p.setPen(QPen(with_alpha(C.PRI, 0.30), 1.2))
        p.drawEllipse(QPointF(cx, cy), r * 0.60, r * 0.60)

        core = QRadialGradient(cx, cy, max(10.0, r * 0.52))
        core.setColorAt(0.0, with_alpha(C.PRI, 0.34))
        core.setColorAt(0.55, with_alpha(C.PRI, 0.06))
        core.setColorAt(1.0, with_alpha(C.PRI, 0.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(core))
        p.drawEllipse(QPointF(cx, cy), r * 0.52, r * 0.52)

        p.setFont(px_font(max(16, r * 0.19), QFont.Weight.Light, mono=True))
        p.setPen(QPen(qcol(C.WHITE)))
        p.drawText(QRectF(cx - r, cy - r * 0.36, r * 2, r * 0.44),
                   Qt.AlignmentFlag.AlignCenter, f"{int(progress * 100):02d}%")
        p.setFont(px_font(9, QFont.Weight.DemiBold, spacing=3.0))
        p.setPen(QPen(blend(C.PRI, 0.62)))
        p.drawText(QRectF(cx - r, cy + r * 0.10, r * 2, 18),
                   Qt.AlignmentFlag.AlignCenter, "SYSTEM BOOT")

        # Name and subtitle.
        title_y = cy + r + 10
        p.setFont(px_font(max(22.0, min(40.0, W * 0.032)),
                          QFont.Weight.Light, spacing=8.0))
        p.setPen(QPen(qcol(C.WHITE)))
        p.drawText(QRectF(0, title_y, W, 42), Qt.AlignmentFlag.AlignCenter,
                   self._name)
        p.setFont(px_font(10, QFont.Weight.DemiBold, spacing=3.2))
        p.setPen(QPen(blend(C.PRI, 0.64)))
        p.drawText(QRectF(0, title_y + 38, W, 20),
                   Qt.AlignmentFlag.AlignCenter,
                   "MARK LVII  ·  PERSONAL AI SYSTEM")

        # The checklist, one line at a time.
        checks_top = title_y + 70
        row_h = 22.0
        block_w = max(240.0, min(560.0, W - 120))
        x0 = cx - block_w / 2
        shown = progress * len(self._checks)
        for i, chk in enumerate(self._checks):
            appear = max(0.0, min(1.0, (shown - i) * 1.8))
            if appear <= 0:
                continue
            y = checks_top + i * row_h
            if y + row_h > H - 54:
                break
            ok = bool(chk.get("ok", True))
            col = qcol(C.GREEN if ok else C.ACC)
            col.setAlphaF(appear)
            p.setPen(QPen(with_alpha(C.PRI, 0.10 * appear), 1))
            p.drawLine(QLineF(x0, y + row_h - 2, x0 + block_w, y + row_h - 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(with_alpha(C.PRI, 0.35 * appear), 1))
            p.drawEllipse(QPointF(x0 + 6, y + row_h / 2 - 1), 4.6, 4.6)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(col))
            p.drawEllipse(QPointF(x0 + 6, y + row_h / 2 - 1), 2.0, 2.0)

            p.setFont(px_font(10, QFont.Weight.DemiBold, spacing=1.8))
            p.setPen(QPen(with_alpha(C.TEXT, 0.86 * appear)))
            label_w = block_w * 0.46
            p.drawText(QRectF(x0 + 18, y, label_w, row_h - 2),
                       Qt.AlignmentFlag.AlignVCenter, chk.get("label") or "")
            p.setFont(px_font(10, mono=True))
            detail_w = block_w - label_w - 24
            detail = p.fontMetrics().elidedText(
                str(chk.get("detail") or ""), Qt.TextElideMode.ElideRight,
                int(max(20.0, detail_w)))
            p.setPen(QPen(col))
            p.drawText(QRectF(x0 + block_w - detail_w, y, detail_w, row_h - 2),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                       detail)

        # Progress rail and footer.
        bar_w = max(220.0, min(420.0, W - 140))
        bx = cx - bar_w / 2
        by = H - 42
        p.setPen(QPen(with_alpha(C.PRI, 0.20), 1))
        p.drawLine(QLineF(bx, by, bx + bar_w, by))
        p.setPen(QPen(qcol(C.PRI), 2))
        p.drawLine(QLineF(bx, by, bx + bar_w * progress, by))
        p.setFont(px_font(9, QFont.Weight.DemiBold, spacing=2.0))
        p.setPen(QPen(blend(C.PRI, 0.72)))
        p.drawText(QRectF(bx, by + 8, bar_w, 18), Qt.AlignmentFlag.AlignLeft,
                   "INITIALISING SYSTEMS" if progress < 1.0 else "ALL SYSTEMS NOMINAL")
        p.setPen(QPen(qcol(C.TEXT_DIM)))
        p.drawText(QRectF(bx, by + 8, bar_w, 18), Qt.AlignmentFlag.AlignRight,
                   "CLICK OR PRESS ANY KEY TO SKIP" if progress < 1.0 else "READY")

        # Corner brackets.
        p.setPen(QPen(blend(C.PRI, 0.42), 1.5))
        for x, y, sx, sy in ((18, 18, 1, 1), (W - 18, 18, -1, 1),
                             (18, H - 18, 1, -1), (W - 18, H - 18, -1, -1)):
            p.drawLine(QLineF(x, y, x + sx * 22, y))
            p.drawLine(QLineF(x, y, x, y + sy * 22))

        # Fade through black in the last third of a second.
        fade_start = self._duration - 0.35
        if self._t > fade_start:
            k = min(1.0, (self._t - fade_start) / 0.35)
            p.fillRect(self.rect(), with_alpha(C.BG, k))
        p.end()


class _SitrepNow(QWidget):
    """The hero card: what the person is doing, in the largest type on screen."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._now: dict = {}
        self.setMinimumHeight(74)

    def set_now(self, now: dict) -> None:
        self._now = dict(now or {})
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        now = self._now or {}
        available = bool(now.get("available"))
        idle = bool(now.get("idle"))
        app = str(now.get("app") or "").strip()
        title = str(now.get("title") or "").strip()

        p.setFont(px_font(9, QFont.Weight.DemiBold, spacing=2.4))
        p.setPen(QPen(blend(C.PRI, 0.58)))
        p.drawText(QRectF(0, 4, W - 64, 16), Qt.AlignmentFlag.AlignVCenter,
                   "CURRENT ACTIVITY")

        if available:
            secs = now.get("idle_seconds") if idle else now.get("active_for")
            pill = _short_seconds(secs).upper()
            pill_col = qcol(C.ACC2) if idle else qcol(C.PRI)
            pw = max(46.0, p.fontMetrics().horizontalAdvance(pill) + 22)
            p.setBrush(QBrush(with_alpha(pill_col, 0.10)))
            p.setPen(QPen(with_alpha(pill_col, 0.55), 1))
            p.drawRoundedRect(QRectF(W - pw, 3, pw, 18), 9, 9)
            p.setFont(px_font(9, QFont.Weight.DemiBold, mono=True))
            p.setPen(QPen(pill_col))
            p.drawText(QRectF(W - pw, 3, pw, 18), Qt.AlignmentFlag.AlignCenter, pill)

        if not available:
            p.setFont(px_font(max(18.0, min(26.0, W * 0.085)),
                              QFont.Weight.DemiBold, spacing=1.6))
            p.setPen(QPen(blend(C.ACC, 0.9)))
            p.drawText(QRectF(0, 28, W, 32), Qt.AlignmentFlag.AlignVCenter,
                       "NO SIGNAL")
            p.setFont(px_font(10))
            p.setPen(QPen(qcol(C.TEXT_DIM)))
            p.drawText(QRectF(0, 62, W, 30),
                       Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                       "Desktop context is unavailable on this system.")
            p.end()
            return

        big = "IDLE" if idle else (app or "DESKTOP")
        p.setFont(px_font(max(17.0, min(25.0, W * 0.080)),
                          QFont.Weight.DemiBold, spacing=1.2))
        p.setPen(QPen(qcol(C.ACC2) if idle else qcol(C.WHITE)))
        big = p.fontMetrics().elidedText(big.upper(), Qt.TextElideMode.ElideRight,
                                         int(W))
        p.drawText(QRectF(0, 26, W, 30), Qt.AlignmentFlag.AlignVCenter, big)

        y = 58.0
        p.setFont(px_font(11))
        p.setPen(QPen(qcol(C.TEXT_MED)))
        if idle:
            p.setFont(px_font(10, QFont.Weight.DemiBold, spacing=1.4))
            p.setPen(QPen(blend(C.ACC2, 0.85)))
            p.drawText(QRectF(0, y, W, 16), Qt.AlignmentFlag.AlignVCenter,
                       f"NO INPUT FOR {_short_seconds(now.get('idle_seconds')).upper()}")
            y += 18
            p.setFont(px_font(11))
            p.setPen(QPen(qcol(C.TEXT_MED)))
            last = app or "the desktop"
            if title:
                last += f" — {title}"
            for line in _wrap_lines(p, f"Last window: {last}", W, 2):
                p.drawText(QRectF(0, y, W, 16), Qt.AlignmentFlag.AlignVCenter, line)
                y += 16
        else:
            if title:
                for line in _wrap_lines(p, title, W, 2):
                    p.drawText(QRectF(0, y, W, 16),
                               Qt.AlignmentFlag.AlignVCenter, line)
                    y += 16
            else:
                p.drawText(QRectF(0, y, W, 16), Qt.AlignmentFlag.AlignVCenter,
                           "No window title available.")

        if H >= 118:
            p.setFont(px_font(8.5, mono=True))
            p.setPen(QPen(blend(C.TEXT_DIM, 0.95)))
            foot = (f"IN APP {_short_seconds(now.get('in_app_for')).upper()}"
                    f"  ·  ACTIVE {_short_seconds(now.get('active_for')).upper()}")
            p.drawText(QRectF(0, H - 16, W, 14), Qt.AlignmentFlag.AlignVCenter,
                       p.fontMetrics().elidedText(
                           foot, Qt.TextElideMode.ElideRight, int(W)))
        p.end()


class _SitrepMeters(QWidget):
    """CPU and memory as bars, uptime and process count as plain figures."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._system: dict = {}
        self.setMinimumHeight(88)

    def set_system(self, system: dict) -> None:
        self._system = dict(system or {})
        self.update()

    @staticmethod
    def _tone(value) -> QColor:
        try:
            v = float(value)
        except (TypeError, ValueError):
            return qcol(C.TEXT_DIM)
        if v >= 85:
            return qcol(C.RED)
        if v >= 65:
            return qcol(C.ACC)
        return qcol(C.PRI)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        system = self._system or {}
        rows = [
            ("CPU", system.get("cpu"), True),
            ("MEMORY", system.get("mem"), True),
            ("UPTIME", system.get("uptime") or "--", False),
            ("PROCESSES", str(system.get("processes") or "--"), False),
        ]
        row_h = max(19.0, min(27.0, H / 4.0))
        for i, (label, value, is_bar) in enumerate(rows):
            y = i * row_h
            p.setFont(px_font(9, QFont.Weight.DemiBold, spacing=1.8))
            p.setPen(QPen(blend(C.TEXT_DIM, 0.95)))
            p.drawText(QRectF(0, y, 72, row_h), Qt.AlignmentFlag.AlignVCenter,
                       label)
            col = self._tone(value) if is_bar else qcol(C.TEXT_MED)
            text = "N/A" if value in (None, "") else str(value)
            if is_bar:
                try:
                    text = f"{float(value):.0f}%"
                except (TypeError, ValueError):
                    text = "N/A"
            p.setFont(px_font(10, QFont.Weight.Medium, mono=True))
            p.setPen(QPen(col if is_bar else qcol(C.TEXT)))
            p.drawText(QRectF(W - 68, y, 68, row_h),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                       text)
            if is_bar:
                bx0, bx1 = 62.0, W - 76.0
                by = y + row_h / 2 + 1
                p.setPen(QPen(blend(C.PRI, 0.13), 4))
                p.drawLine(QLineF(bx0, by, bx1, by))
                try:
                    pct = max(0.0, min(100.0, float(value)))
                except (TypeError, ValueError):
                    pct = 0.0
                p.setPen(QPen(col, 4))
                p.drawLine(QLineF(bx0, by, bx0 + (bx1 - bx0) * pct / 100.0, by))
        p.end()


class _SitrepList(QWidget):
    """A painted list of rows: section headers, facts, events, empty states.

    Rows are plain dicts so the overlay can rebuild the list on each refresh
    without keeping widget objects per item. `sub` gives a row a second line.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items: list[dict] = []
        self.setMinimumHeight(60)

    def set_items(self, items: list[dict]) -> None:
        self._items = list(items or [])
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        y = 0.0
        items = self._items
        remaining = 0
        for idx, item in enumerate(items):
            if y >= H:
                remaining = len(items) - idx
                break
            kind = item.get("type") or "row"
            if kind == "section":
                y += 3 if y else 0
                meta = str(item.get("meta") or "")
                meta_w = 0.0
                if meta:
                    p.setFont(px_font(8.5, mono=True))
                    meta_w = min(W * 0.58,
                                 p.fontMetrics().horizontalAdvance(meta) + 4)
                p.setFont(px_font(9, QFont.Weight.DemiBold, spacing=2.2))
                p.setPen(QPen(blend(C.ACC, 0.85)))
                title = str(item.get("text") or "")
                title_w = max(20.0, W - meta_w - (10.0 if meta else 0.0))
                p.drawText(QRectF(0, y, title_w, 18),
                           Qt.AlignmentFlag.AlignVCenter,
                           p.fontMetrics().elidedText(
                               title, Qt.TextElideMode.ElideRight, int(title_w)))
                if meta:
                    p.setFont(px_font(8.5, mono=True))
                    p.setPen(QPen(qcol(C.TEXT_DIM)))
                    p.drawText(QRectF(W - meta_w, y, meta_w, 18),
                               Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                               p.fontMetrics().elidedText(
                                   meta, Qt.TextElideMode.ElideLeft, int(meta_w)))
                p.setPen(QPen(with_alpha(C.PRI, 0.12), 1))
                p.drawLine(QLineF(0, y + 19, W, y + 19))
                y += 22
                continue
            if kind == "empty":
                p.setFont(px_font(10))
                p.setPen(QPen(qcol(C.TEXT_DIM)))
                p.drawText(QRectF(0, y, W, 20), Qt.AlignmentFlag.AlignVCenter,
                           p.fontMetrics().elidedText(
                               str(item.get("text") or ""),
                               Qt.TextElideMode.ElideRight, int(W)))
                y += 20
                continue

            sub = str(item.get("sub") or "").strip()
            row_h = 27.0 if sub else 20.0
            if y + row_h > H + 1:
                remaining = len(items) - idx
                break
            col = _colour(item.get("colour"), "PRI")
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(col))
            p.drawEllipse(QPointF(3.5, y + 9), 2.2, 2.2)

            meta = str(item.get("meta") or "")
            p.setFont(px_font(9, mono=True))
            meta_w = min(int(W * 0.44),
                         p.fontMetrics().horizontalAdvance(meta) + 4) if meta else 0
            text_w = max(20.0, W - 16 - meta_w)
            p.setFont(px_font(10.5, QFont.Weight.Medium))
            p.setPen(QPen(qcol(C.TEXT)))
            p.drawText(QRectF(12, y - 1, text_w, 19), Qt.AlignmentFlag.AlignVCenter,
                       p.fontMetrics().elidedText(
                           str(item.get("text") or ""),
                           Qt.TextElideMode.ElideRight, int(text_w)))
            if meta:
                p.setFont(px_font(9, mono=True))
                p.setPen(QPen(blend(col, 0.92)))
                p.drawText(QRectF(W - meta_w - 2, y - 1, meta_w, 19),
                           Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                           p.fontMetrics().elidedText(
                               meta, Qt.TextElideMode.ElideRight, int(meta_w)))
            if sub:
                p.setFont(px_font(8.5))
                p.setPen(QPen(blend(C.TEXT_DIM, 0.95)))
                p.drawText(QRectF(12, y + 14, W - 12, 13),
                           Qt.AlignmentFlag.AlignVCenter,
                           p.fontMetrics().elidedText(
                               sub, Qt.TextElideMode.ElideRight, int(W - 12)))
            y += row_h
        if remaining and H - y >= 15:
            p.setFont(px_font(8, mono=True))
            p.setPen(QPen(blend(C.PRI, 0.55)))
            p.drawText(QRectF(0, H - 14, W, 12),
                       Qt.AlignmentFlag.AlignRight, f"+{remaining} MORE")
        p.end()


class SitrepOverlay(_HudOverlay):
    """The full-window command centre behind F2 and `show_sitrep`.

    The HUD answers questions one panel at a time. This answers the one a
    person actually asks at a desk: "where does everything stand?" It is a
    single painted surface over the window, rebuilt from core/sitrep every few
    seconds — no new state of its own, so it cannot disagree with the panels.
    """

    closed = pyqtSignal()

    def __init__(self, parent=None, assistant_name: str = "JARVIS"):
        super().__init__(parent)
        self._assistant_name = str(assistant_name or "JARVIS")
        self._data: dict = {}
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAutoFillBackground(False)
        self._build()

        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.timeout.connect(self._tick_clock)
        self._data_timer = QTimer(self)
        self._data_timer.setInterval(2500)
        self._data_timer.timeout.connect(self.refresh)
        self._tick_clock()

    # -- layout -------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 12, 22, 22)
        outer.setSpacing(8)

        head = QWidget()
        head.setStyleSheet("background: transparent;")
        head.setFixedHeight(58)
        h = QHBoxLayout(head)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(1)
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        self._title_lbl = QLabel("SITREP")
        self._title_lbl.setFont(px_font(26, QFont.Weight.Light, spacing=7.0))
        self._title_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        title_row.addWidget(self._title_lbl, 0, Qt.AlignmentFlag.AlignBottom)
        tag = QLabel("COMMAND CENTRE")
        tag.setFont(px_font(10, QFont.Weight.DemiBold, spacing=2.6))
        tag.setStyleSheet(f"color: {C.ACC}; background: transparent;")
        title_row.addWidget(tag, 0, Qt.AlignmentFlag.AlignBottom)
        title_row.addStretch()
        left.addLayout(title_row)
        self._greet_lbl = QLabel("")
        self._greet_lbl.setFont(px_font(10, QFont.Weight.DemiBold, spacing=2.0))
        self._greet_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        left.addWidget(self._greet_lbl)
        h.addLayout(left, 1)

        right = QVBoxLayout()
        right.setSpacing(0)
        self._clock_lbl = QLabel("00:00:00")
        self._clock_lbl.setFont(px_font(24, QFont.Weight.Light, mono=True, spacing=1.0))
        self._clock_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        self._clock_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        right.addWidget(self._clock_lbl)
        self._date_lbl = QLabel("")
        self._date_lbl.setFont(px_font(9, QFont.Weight.DemiBold, spacing=1.6))
        self._date_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        self._date_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        right.addWidget(self._date_lbl)
        h.addLayout(right)

        close = IconButton("close", 34)
        close.setToolTip("Close the command centre  [ESC]")
        close.clicked.connect(self._request_close)
        h.addWidget(close, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(head)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"color: {C.BORDER_B}; background: {C.BORDER_B};")
        outer.addWidget(sep)

        body = QHBoxLayout()
        body.setSpacing(10)

        def panel(title: str, code: str = "") -> HoloPanel:
            w = HoloPanel(title, code)
            w.setStyleSheet("background: transparent;")
            return w

        # Column one: the person, then the machine.
        col1 = QVBoxLayout()
        col1.setSpacing(10)
        now_panel = panel("NOW", "LIVE")
        self._now = _SitrepNow()
        now_panel.body.addWidget(self._now, 1)
        col1.addWidget(now_panel, 6)
        sys_panel = panel("SYSTEMS", "TELEMETRY")
        self._meters = _SitrepMeters()
        sys_panel.body.addWidget(self._meters, 1)
        col1.addWidget(sys_panel, 4)
        body.addLayout(col1, 1)

        # Column two: the work the assistant is doing unasked, and memory.
        col2 = QVBoxLayout()
        col2.setSpacing(10)
        ops_panel = panel("OPERATIONS", "UNPROMPTED")
        self._ops = _SitrepList()
        ops_panel.body.addWidget(self._ops, 1)
        col2.addWidget(ops_panel, 6)
        mem_panel = panel("MEMORY", "STORE")
        self._memory = _SitrepList()
        mem_panel.body.addWidget(self._memory, 1)
        col2.addWidget(mem_panel, 4)
        body.addLayout(col2, 1)

        # Column three: the tail of what happened, then the link.
        col3 = QVBoxLayout()
        col3.setSpacing(10)
        act_panel = panel("ACTIVITY", "TAIL")
        self._activity = _SitrepList()
        act_panel.body.addWidget(self._activity, 1)
        col3.addWidget(act_panel, 6)
        link_panel = panel("NEURAL LINK", "")
        self._link = _SitrepList()
        link_panel.body.addWidget(self._link, 1)
        col3.addWidget(link_panel, 4)
        body.addLayout(col3, 1)

        outer.addLayout(body, 1)

        foot_w = QWidget()
        foot_w.setStyleSheet("background: transparent;")
        foot_w.setFixedHeight(18)
        foot = QHBoxLayout(foot_w)
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(8)
        hint = QLabel("F2  TOGGLE   ·   ESC  CLOSE   ·   LIVE DATA")
        hint.setFont(px_font(9, mono=True))
        hint.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        foot.addWidget(hint)
        foot.addStretch()
        self._foot_lbl = QLabel("UPDATED --:--:--  ·  ALL SYSTEMS NOMINAL")
        self._foot_lbl.setFont(px_font(9, QFont.Weight.DemiBold, spacing=1.4))
        self._foot_lbl.setStyleSheet(f"color: {C.GREEN}; background: transparent;")
        foot.addWidget(self._foot_lbl)
        outer.addWidget(foot_w)

    # -- lifecycle ----------------------------------------------------------
    def showEvent(self, event):
        self.refresh()
        self._clock_timer.start()
        self._data_timer.start()
        self.setFocus()
        super().showEvent(event)

    def hideEvent(self, event):
        self._clock_timer.stop()
        self._data_timer.stop()
        super().hideEvent(event)

    def _request_close(self) -> None:
        self.closed.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._request_close()
            event.accept()
            return
        super().keyPressEvent(event)

    def _tick_clock(self) -> None:
        self._clock_lbl.setText(time.strftime("%H:%M:%S"))
        self._date_lbl.setText(time.strftime("%a %d %b %Y").upper())

    # -- data ---------------------------------------------------------------
    def refresh(self) -> None:
        try:
            from core import sitrep
            data = sitrep.gather()
        except Exception as e:
            data = {"greeting": "", "user_name": "", "identity": {}, "now": {},
                    "system": {}, "watches": {}, "tasks": {}, "routines": {},
                    "activity": [], "memory": {}, "episodes": {},
                    "errors": {"sitrep": str(e)}}
        self._data = data

        ident = data.get("identity") if isinstance(data.get("identity"), dict) else {}
        greet = str(data.get("greeting") or "")
        user = str(data.get("user_name") or "").strip()
        date_long = str(data.get("date_long") or time.strftime("%A %d %B %Y"))
        line = greet.upper()
        if user:
            line += f", {user.upper()}"
        self._greet_lbl.setText(f"{line}   ·   {date_long.upper()}")

        self._now.set_now(data.get("now") if isinstance(data.get("now"), dict) else {})
        self._meters.set_system(data.get("system") if isinstance(data.get("system"), dict) else {})
        self._ops.set_items(self._operation_items(data))
        self._memory.set_items(self._memory_items(data))
        self._activity.set_items(self._activity_items(data))
        self._link.set_items(self._link_items(data))

        errors = data.get("errors") if isinstance(data.get("errors"), dict) else {}
        stamp = time.strftime("%H:%M:%S")
        if errors:
            n = len(errors)
            tail = f"{n} SUBSYSTEM{'S' if n != 1 else ''} DEGRADED"
            colour = C.ACC
        else:
            tail = "ALL SYSTEMS NOMINAL"
            colour = C.GREEN
        self._foot_lbl.setText(f"UPDATED {stamp}  ·  {tail}")
        self._foot_lbl.setStyleSheet(f"color: {colour}; background: transparent;")
        self.update()

    @staticmethod
    def _operation_items(data: dict) -> list[dict]:
        items: list[dict] = []
        tasks = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
        rows = tasks.get("items") if isinstance(tasks.get("items"), list) else []
        active = [t for t in rows if t.get("status") in
                  ("queued", "scheduled", "running", "waiting_quota")]
        finished = [t for t in rows if t not in active]
        items.append({"type": "section", "text": "BACKGROUND TASKS",
                      "meta": f"{len(active)} ACTIVE" if active else "IDLE"})
        if not rows:
            items.append({"type": "empty", "text": "No background tasks."})
        else:
            for t in (active + finished)[:3]:
                status = str(t.get("status") or "")
                if status == "running":
                    meta = f"running · {_short_seconds(t.get('used_seconds'))}"
                    colour = "ACC2"
                elif status in ("queued", "scheduled"):
                    meta, colour = status, "PRI"
                elif status == "waiting_quota":
                    meta, colour = "quota", "ACC"
                else:
                    meta, colour = status or "task", "TEXT_DIM"
                items.append({"type": "row", "text": t.get("title") or "Untitled task",
                              "meta": meta, "colour": colour})

        watches_sec = data.get("watches") if isinstance(data.get("watches"), dict) else {}
        rows = watches_sec.get("items") if isinstance(watches_sec.get("items"), list) else []
        armed = [w for w in rows if w.get("enabled")]
        rest = [w for w in rows if not w.get("enabled")]
        items.append({"type": "section", "text": "WATCHES",
                      "meta": f"{len(armed)} ARMED" if armed else "STANDBY"})
        if not rows:
            items.append({"type": "empty", "text": "No watches set."})
        else:
            for w in (armed + rest)[:3]:
                items.append({
                    "type": "row",
                    "text": w.get("summary") or w.get("message") or "Watch",
                    "meta": "armed" if w.get("enabled") else "done",
                    "colour": "ACC" if w.get("enabled") else "TEXT_DIM",
                })

        routines = data.get("routines") if isinstance(data.get("routines"), dict) else {}
        rows = routines.get("items") if isinstance(routines.get("items"), list) else []
        enabled = [r for r in rows if r.get("enabled")]
        rest = [r for r in rows if not r.get("enabled")]
        items.append({"type": "section", "text": "ROUTINES",
                      "meta": f"{len(enabled)} ENABLED" if enabled else "OFF"})
        if not rows:
            items.append({"type": "empty", "text": "No routines defined."})
        else:
            for r in (enabled + rest)[:3]:
                meta = r.get("next_label") or ("on" if r.get("enabled") else "off")
                items.append({"type": "row", "text": r.get("name") or "Routine",
                              "meta": meta,
                              "colour": "GREEN" if r.get("enabled") else "TEXT_DIM"})
        return items

    @staticmethod
    def _memory_items(data: dict) -> list[dict]:
        memory = data.get("memory") if isinstance(data.get("memory"), dict) else {}
        episodes = data.get("episodes") if isinstance(data.get("episodes"), dict) else {}
        facts = int(memory.get("facts") or 0)
        turns = int(episodes.get("turns") or 0)
        items: list[dict] = [{
            "type": "section", "text": "STORED FACTS",
            "meta": f"{facts} FACTS · {turns} TURNS",
        }]
        latest = memory.get("latest") if isinstance(memory.get("latest"), list) else []
        if not latest:
            items.append({"type": "empty", "text": "No facts stored yet."})
        for row in latest[:6]:
            items.append({
                "type": "row",
                "text": f"{row.get('key') or 'fact'}: {row.get('value') or ''}",
                "meta": str(row.get("category") or ""),
                "colour": "TEXT_MED",
            })
        return items

    @staticmethod
    def _activity_items(data: dict) -> list[dict]:
        rows = data.get("activity") if isinstance(data.get("activity"), list) else []
        if not rows:
            return [{"type": "empty", "text": "No recorded actions yet."}]
        items = []
        for e in rows[:12]:
            kind = str(e.get("kind") or "event")
            name = str(e.get("name") or "").strip()
            text = f"{kind} · {name}" if name else kind
            items.append({
                "type": "row",
                "text": text,
                "sub": str(e.get("detail") or ""),
                "meta": str(e.get("time") or ""),
                "colour": "RED" if e.get("status") == "error" else "PRI",
            })
        return items

    @staticmethod
    def _link_items(data: dict) -> list[dict]:
        ident = data.get("identity") if isinstance(data.get("identity"), dict) else {}
        errors = data.get("errors") if isinstance(data.get("errors"), dict) else {}
        n = len(errors)
        return [
            {"type": "section", "text": "CONNECTION", "meta": ""},
            {"type": "row", "text": "ENGINE",
             "meta": str(ident.get("engine") or "--"), "colour": "PRI"},
            {"type": "row", "text": "VOICE",
             "meta": str(ident.get("voice") or "--"), "colour": "PRI"},
            {"type": "row", "text": "BRIEFING",
             "meta": "ON" if ident.get("brief") else "OFF",
             "colour": "GREEN" if ident.get("brief") else "TEXT_DIM"},
            {"type": "row", "text": "SUBSYSTEMS",
             "meta": "NOMINAL" if not n else f"{n} DEGRADED",
             "colour": "GREEN" if not n else "ACC"},
        ]

    # -- painting -----------------------------------------------------------
    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        p.fillRect(self.rect(), qcol(C.BG))

        wash = QRadialGradient(W * 0.5, H * 0.30, max(W, H) * 0.78)
        wash.setColorAt(0.0, with_alpha(C.PRI, 0.10))
        wash.setColorAt(0.50, with_alpha(C.PRI, 0.025))
        wash.setColorAt(1.0, with_alpha(C.BG, 0.0))
        p.fillRect(self.rect(), QBrush(wash))

        p.setPen(QPen(with_alpha(C.PRI, 0.040), 1))
        step = 48
        for x in range(0, int(W) + step, step):
            p.drawLine(QLineF(x, 0, x, H))
        for y in range(0, int(H) + step, step):
            p.drawLine(QLineF(0, y, W, y))

        p.setPen(QPen(blend(C.PRI, 0.40), 1.5))
        for x, y, sx, sy in ((14, 14, 1, 1), (W - 14, 14, -1, 1),
                             (14, H - 14, 1, -1), (W - 14, H - 14, -1, -1)):
            p.drawLine(QLineF(x, y, x + sx * 18, y))
            p.drawLine(QLineF(x, y, x, y + sy * 18))
        p.end()


class _AlertGlyph(QWidget):
    def __init__(self, kind: str = "info", parent=None):
        super().__init__(parent)
        self._kind = kind
        self.setFixedSize(18, 18)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        col = _alert_colour(self._kind)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(with_alpha(col, 0.55), 1))
        p.drawEllipse(QPointF(9, 9), 7, 7)
        p.drawEllipse(QPointF(9, 9), 3.4, 3.4)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        p.drawEllipse(QPointF(9, 9), 1.8, 1.8)
        p.end()


def _alert_colour(kind: str) -> QColor:
    k = str(kind or "info").strip().lower()
    name = {"info": "PRI", "watch": "ACC2", "warning": "ACC", "warn": "ACC",
            "done": "GREEN", "success": "GREEN", "ok": "GREEN",
            "failed": "RED", "error": "RED", "alert": "ACC2"}.get(k, "PRI")
    return qcol(getattr(C, name, C.PRI))


def _alert_text(text, limit: int) -> str:
    """One clean line, bounded — the card is a notification, not a report."""
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[:max(0, limit - 1)].rstrip() + "…"


class AlertCard(_HudOverlay):
    """A proactive notification, top-centre, that does not need a click to go.

    Watches and background tasks happen without the user asking. The old path
    put them in the activity log and the content panel, which are both places
    you have to already be looking at. This is the one that finds you: a
    pulsing card that holds for nine seconds, pauses while the pointer is over
    it, and queues behind any other card rather than stacking on top.
    """

    dismissed = pyqtSignal()
    WIDTH = 440
    HOLD = 9.0

    def __init__(self, title: str, message: str, detail: str = "",
                 kind: str = "info", parent=None):
        super().__init__(parent)
        self._kind = str(kind or "info").strip().lower()
        self._col = _alert_colour(self._kind)
        self._total = float(self.HOLD)
        self._remaining = float(self.HOLD)
        self._hover = False
        self._done = False
        self._pulse = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 13, 18, 15)
        lay.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(8)
        self._glyph = _AlertGlyph(self._kind)
        top.addWidget(self._glyph, 0, Qt.AlignmentFlag.AlignTop)
        self._title_lbl = QLabel(str(title or "ALERT").upper()[:72])
        self._title_lbl.setFont(px_font(11, QFont.Weight.DemiBold, spacing=1.8))
        self._title_lbl.setStyleSheet(
            f"color: {self._col.name()}; background: transparent;")
        top.addWidget(self._title_lbl, 1)
        self._badge = QLabel(self._kind.upper()[:12])
        self._badge.setFont(px_font(8.5, QFont.Weight.DemiBold, spacing=1.6))
        self._badge.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        top.addWidget(self._badge, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(top)

        self._msg_lbl = QLabel(_alert_text(message, 200))
        self._msg_lbl.setWordWrap(True)
        self._msg_lbl.setFont(px_font(13, QFont.Weight.Medium))
        self._msg_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        lay.addWidget(self._msg_lbl)

        detail_text = _alert_text(detail, 160)
        self._detail_lbl = QLabel(detail_text)
        self._detail_lbl.setWordWrap(True)
        self._detail_lbl.setFont(px_font(10))
        self._detail_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        if detail_text:
            lay.addWidget(self._detail_lbl)

        hint = QLabel("CLICK TO DISMISS  ·  HOVER TO HOLD")
        hint.setFont(px_font(8, mono=True))
        hint.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        hint.setAlignment(Qt.AlignmentFlag.AlignRight)
        lay.addWidget(hint)

        for w in (self._title_lbl, self._badge, self._msg_lbl,
                  self._detail_lbl, hint):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    # -- lifecycle ----------------------------------------------------------
    def showEvent(self, event):
        self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def enterEvent(self, event):
        self._hover = True
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self.dismiss()
        event.accept()

    def _tick(self) -> None:
        self._pulse = (self._pulse + 0.05) % 1.0
        if not self._hover:
            self._remaining = max(0.0, self._remaining - 0.05)
            if self._remaining <= 0.0:
                self.dismiss()
                return
        self.update()

    def dismiss(self) -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        self.dismissed.emit()

    # -- painting -----------------------------------------------------------
    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        pulse = 0.5 + 0.5 * math.sin(self._pulse * math.tau)
        col = self._col

        glow = QPen(with_alpha(col, 0.10 + 0.16 * pulse), 7)
        p.setPen(glow)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolygon(chamfer(QRectF(3, 3, W - 6, H - 6), 12))

        fill = QLinearGradient(0, 0, 0, H)
        fill.setColorAt(0.0, with_alpha(C.PANEL2, 0.97))
        fill.setColorAt(1.0, with_alpha(C.BG, 0.98))
        p.setBrush(QBrush(fill))
        p.setPen(QPen(with_alpha(col, 0.55 + 0.35 * pulse), 1.4))
        p.drawPolygon(chamfer(QRectF(0.7, 0.7, W - 1.4, H - 1.4), 12))

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        p.drawRect(QRectF(1.0, 13.0, 3.0, max(0.0, H - 26.0)))

        p.setPen(QPen(with_alpha(col, 0.90), 2.0))
        p.drawLine(QLineF(14, 1, min(W - 14, 166), 1))

        frac = max(0.0, min(1.0, self._remaining / max(0.001, self._total)))
        p.setPen(QPen(with_alpha(col, 0.14), 2))
        p.drawLine(QLineF(14, H - 4, W - 14, H - 4))
        p.setPen(QPen(with_alpha(col, 0.82), 2))
        p.drawLine(QLineF(14, H - 4, 14 + (W - 28) * frac, H - 4))
        p.end()


# ── The projector: content on the stage ─────────────────────────────────────

_PROJECT_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif",
                      ".tif", ".tiff", ".ico")


def image_path(candidate) -> str:
    """The local image path in `candidate`, or "" if there is not one.

    Tools hand the UI a path in whatever shape the model produced: quoted, with
    a `file://` prefix, or with spaces around it. Only a path that really is a
    file is worth putting on the stage.
    """
    s = str(candidate or "").strip().strip('"').strip("'").strip()
    if not s or len(s) > 512 or "\n" in s:
        return ""
    if s.lower().startswith("file://"):
        try:
            from urllib.parse import unquote, urlparse
            s = unquote(urlparse(s).path)
            if os.name == "nt" and len(s) > 2 and s[0] == "/" and s[2] == ":":
                s = s[1:]
        except Exception:
            return ""
    if not s.lower().endswith(_PROJECT_IMAGE_EXT):
        return ""
    try:
        return s if os.path.isfile(s) else ""
    except (OSError, ValueError):
        return ""


def content_stats(text: str) -> tuple[int, int]:
    """(words, lines) for the stage's foot line. Cheap; runs on every update."""
    body = str(text or "")
    if not body.strip():
        return 0, 0
    return len(body.split()), body.count("\n") + 1


def _perimeter(poly: QPolygonF) -> float:
    """Edge length around a polygon — how much wireframe has been drawn so far."""
    total = 0.0
    n = poly.count()
    for i in range(n):
        a, b = poly.at(i), poly.at((i + 1) % n)
        total += math.hypot(b.x() - a.x(), b.y() - a.y())
    return total


class _ProjectorImage(QWidget):
    """A still picture on the stage, fitted without stretching it."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pix = QPixmap()
        self.setStyleSheet("background: transparent;")

    def set_pixmap(self, pix: QPixmap) -> None:
        self._pix = pix if isinstance(pix, QPixmap) else QPixmap()
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        if self._pix.isNull() or self.width() < 4 or self.height() < 4:
            p.end()
            return
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        W, H = self.width(), self.height()
        scaled = self._pix.scaled(
            W, H, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        x = (W - scaled.width()) // 2
        y = (H - scaled.height()) // 2
        p.drawPixmap(x, y, scaled)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(with_alpha(C.PRI, 0.35), 1))
        p.drawRect(x, y, max(1, scaled.width() - 1), max(1, scaled.height() - 1))
        p.end()


class ProjectorOverlay(_HudOverlay):
    """Content, projected: the stage behind F3 and `show_projector`.

    The panel under the head is the working surface, and it stays that way —
    this is where a report, a document or a picture goes when it is worth
    looking at rather than glancing at. The content is a real read-only text
    view, so selection, copy and the scroll wheel all behave; only the chrome
    is a projection.

    Two rules keep it out of the way of actual work. The animation runs once on
    entry and then stops — at rest this widget has no timer at all — and it is
    never opened on its own: `show_content` keeps landing in the panel, and the
    stage is something the user asks for.
    """

    closed = pyqtSignal()

    IN_TIME = 0.70
    CONTENT_AT = 0.58

    def __init__(self, parent=None, assistant_name: str = "JARVIS"):
        super().__init__(parent)
        self._assistant_name = str(assistant_name or "JARVIS")
        self._title = ""
        self._text = ""
        self._stamp = ""
        self._stats = (0, 0)
        self._reveal = 0.0
        self._fade = 1.0
        self._phase = "in"
        self._t = 0.0
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAutoFillBackground(False)
        self._build()

        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    # -- layout -------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        # The stage's frame is a trapezoid, so the body is inset past its
        # slanted sides and under its header rule.
        outer.setContentsMargins(54, 74, 54, 74)
        outer.setSpacing(0)

        self._stack = QStackedWidget()
        self._stack.setStyleSheet("background: transparent;")

        self._text_view = QTextEdit()
        self._text_view.setReadOnly(True)
        self._text_view.setFont(px_font(15))
        self._text_view.setFrameShape(QFrame.Shape.NoFrame)
        self._text_view.setStyleSheet(f"""
            QTextEdit {{
                background: transparent;
                color: {C.TEXT};
                border: none;
                selection-background-color: {C.PRI_GHO};
                selection-color: {C.WHITE};
            }}
        """ + scroll_css())
        self._text_view.viewport().setAutoFillBackground(False)
        self._stack.addWidget(self._text_view)

        self._image_view = _ProjectorImage()
        self._stack.addWidget(self._image_view)
        outer.addWidget(self._stack, 1)

        self._close_btn = IconButton("close", 30)
        self._close_btn.setParent(self)
        self._close_btn.setToolTip("Close the projection  [ESC]")
        self._close_btn.clicked.connect(self.dismiss)
        self._close_btn.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_close()

    def _place_close(self) -> None:
        w = self.width()
        inset = min(40.0, w * 0.055)
        x = int(max(0, w - 16 - inset - 48))
        self._close_btn.move(x, 20)

    # -- content ------------------------------------------------------------
    def set_content(self, title: str, text: str, image: str = "") -> None:
        """Put a document on the stage. Safe to call while it is already up."""
        previous = self._text
        self._title = str(title or "").strip()
        self._text = str(text or "")
        self._stamp = time.strftime("%H:%M:%S")
        self._stats = content_stats(self._text)

        path = image_path(image) or image_path(self._text)
        pix = QPixmap()
        if path:
            try:
                pix = QPixmap(path)
            except Exception:
                pix = QPixmap()
        if not pix.isNull():
            self._image_view.set_pixmap(pix)
            if self._text.strip():
                # A picture with a note goes on one page, note under picture —
                # dropping either half of what the model sent would be worse
                # than a slightly less tidy plate.
                self._apply_text(self._text, previous, pix)
                self._stats = content_stats(self._text)
                self._stack.setCurrentWidget(self._text_view)
            else:
                self._stats = (pix.width(), pix.height())
                self._stack.setCurrentWidget(self._image_view)
        else:
            self._apply_text(self._text, previous)
            self._stack.setCurrentWidget(self._text_view)
        self.update()

    def _apply_text(self, text: str, previous: str = "",
                    pix: QPixmap | None = None) -> None:
        """Replace the text without throwing the reader back to the top.

        A task that streams more of its report into the stage should keep the
        scroll position it had; a different document should start at the top.
        """
        view = self._text_view
        bar = view.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 2
        was = bar.value()
        appended = bool(previous) and text.startswith(previous) \
            and len(text) > len(previous)
        view.setPlainText(text)
        if pix is not None and not pix.isNull():
            self._insert_picture(pix)
        self._space_paragraphs()
        if appended:
            bar.setValue(bar.maximum() if at_bottom else min(was, bar.maximum()))
        else:
            bar.setValue(0)

    def _insert_picture(self, pix: QPixmap) -> None:
        """Put a picture at the top of the page, leaving room for the note.

        The cap on height is deliberate: a picture that fills the whole plate
        hides the words under it, and the words are usually the point.
        """
        view = self._text_view
        try:
            width = max(240, view.viewport().width() - 18)
            height = max(160, int(view.viewport().height() * 0.62))
            scaled = pix.scaled(
                min(width, 1600), height,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            doc = view.document()
            doc.addResource(QTextDocument.ResourceType.ImageResource,
                            QUrl("stage://image"), scaled)
            cursor = QTextCursor(doc)
            cursor.movePosition(QTextCursor.MoveOperation.Start)
            centred = QTextBlockFormat()
            centred.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            cursor.setBlockFormat(centred)
            cursor.insertImage("stage://image")
            cursor.insertBlock()
            # insertBlock inherits the centring; the note is prose, not a plate.
            left = QTextBlockFormat()
            left.setAlignment(Qt.AlignmentFlag.AlignLeft)
            cursor.setBlockFormat(left)
        except Exception as e:
            print(f"[Projector] could not place the picture: {e}")

    def _space_paragraphs(self) -> None:
        """A little leading: a projected page is read, not skimmed."""
        view = self._text_view
        try:
            cursor = QTextCursor(view.document())
            cursor.select(QTextCursor.SelectionType.Document)
            fmt = QTextBlockFormat()
            fmt.setLineHeight(
                138.0,
                int(QTextBlockFormat.LineHeightTypes.ProportionalHeight.value),
            )
            cursor.mergeBlockFormat(fmt)
            # Merging leaves the whole page selected, which paints a highlight
            # over every line; a fresh cursor at the start clears it.
            view.setTextCursor(QTextCursor(view.document()))
        except Exception:
            pass

    def _showing_image(self) -> bool:
        return self._stack.currentWidget() is self._image_view

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        """Play the reveal once. Called by the window, not by showEvent, so a
        resize or a raise does not replay it."""
        self._reveal = 0.0
        self._fade = 1.0
        self._phase = "in"
        self._t = 0.0
        self._stack.setVisible(False)
        self._close_btn.setVisible(False)
        self._place_close()
        self._timer.start()
        self.update()

    def _tick(self) -> None:
        self._t += 0.033
        if self._phase == "in":
            self._reveal = min(1.0, self._t / self.IN_TIME)
            showing = self._reveal >= self.CONTENT_AT
            self._stack.setVisible(showing)
            self._close_btn.setVisible(showing)
            if self._reveal >= 1.0:
                self._phase = "hold"
                self._timer.stop()      # nothing is left to animate
        elif self._phase == "out":
            self._fade = max(0.0, 1.0 - self._t / 0.18)
            if self._fade <= 0.0:
                self._timer.stop()
                self.closed.emit()
                return
        self.update()

    def dismiss(self) -> None:
        """Fade out, then tell the window to drop us. Repeat calls are free."""
        if self._phase == "out":
            return
        self._phase = "out"
        self._t = 0.0
        self._stack.setVisible(False)
        self._close_btn.setVisible(False)
        self._timer.start()

    def finish(self) -> None:
        """Close at once, without the fade — used when the window is going."""
        self._timer.stop()
        self.closed.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.dismiss()
            event.accept()
            return
        super().keyPressEvent(event)

    # -- paint --------------------------------------------------------------
    def _stage(self):
        W, H = float(self.width()), float(self.height())
        inset = min(40.0, W * 0.055)
        x0, y0 = 16.0, 14.0
        x1, y1 = W - 16.0, H - 56.0
        poly = QPolygonF([
            QPointF(x0 + inset, y0), QPointF(x1 - inset, y0),
            QPointF(x1, y1), QPointF(x0, y1),
        ])
        return W, H, inset, x0, y0, x1, y1, poly

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        W = float(self.width())
        H = float(self.height())
        if W < 160 or H < 160:
            p.end()
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H, inset, x0, y0, x1, y1, poly = self._stage()
        reveal, fade = self._reveal, self._fade
        p.setOpacity(max(0.0, min(1.0, fade)))

        path = QPainterPath()
        path.addPolygon(poly)
        path.closeSubpath()

        # The room dims so the projection reads; not so far that the HUD is a
        # black hole behind it.
        p.fillRect(self.rect(), with_alpha(C.BG, 0.62))

        # The cone of light under the stage, widening as it reaches the plate.
        if H - y1 > 8:
            cone = QPolygonF([QPointF(x0 + 34, y1), QPointF(x1 - 34, y1),
                              QPointF(W * 0.60, H - 4), QPointF(W * 0.40, H - 4)])
            cg = QLinearGradient(0, y1, 0, H)
            cg.setColorAt(0.0, with_alpha(C.PRI, 0.17 * reveal))
            cg.setColorAt(1.0, with_alpha(C.PRI, 0.0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(cg))
            p.drawPolygon(cone)
            p.setPen(QPen(with_alpha(C.PRI, 0.20 * reveal), 1))
            p.drawLine(QLineF(x0 + 34, y1, W * 0.40, H - 4))
            p.drawLine(QLineF(x1 - 34, y1, W * 0.60, H - 4))

        # The plate itself.
        fg = QLinearGradient(0, y0, 0, y1)
        fg.setColorAt(0.0, with_alpha(C.PANEL2, 0.97))
        fg.setColorAt(0.55, with_alpha(C.PANEL, 0.96))
        fg.setColorAt(1.0, with_alpha(C.BG, 0.97))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(fg))
        p.drawPolygon(poly)

        # Hologram texture: faint scanlines, clipped to the plate so they stop
        # at the bezel. Painted once per frame; nothing here runs on a timer.
        p.save()
        p.setClipPath(path)
        p.setPen(QPen(with_alpha(C.PRI, 0.030), 1))
        y = y0 + 3.0
        while y < y1:
            p.drawLine(QLineF(x0, y, x1, y))
            y += 3.0
        # light spilling from the emitter at the top edge
        tg = QLinearGradient(0, y0, 0, y0 + 130.0)
        tg.setColorAt(0.0, with_alpha(C.PRI, 0.075))
        tg.setColorAt(1.0, with_alpha(C.PRI, 0.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.fillRect(QRectF(x0, y0, x1 - x0, 130.0), QBrush(tg))
        p.restore()

        # The wireframe draws itself on, then settles into a crisp bezel.
        if reveal < 1.0:
            length = max(1.0, _perimeter(poly))
            pen = QPen(with_alpha(C.PRI, 0.90), 1.0)
            pen.setDashPattern([max(0.001, length * reveal), length])
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(path)
        else:
            p.setPen(QPen(with_alpha(C.PRI, 0.52), 1.2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPolygon(poly)
            inner = QPolygonF([
                QPointF(x0 + inset + 5, y0 + 5), QPointF(x1 - inset - 5, y0 + 5),
                QPointF(x1 - 5, y1 - 5), QPointF(x0 + 5, y1 - 5),
            ])
            p.setPen(QPen(with_alpha(C.PRI, 0.13), 1))
            p.drawPolygon(inner)

        # Registration brackets at the bounding corners, clear of the slanted
        # plate so they are never clipped by the window edge.
        p.setPen(QPen(with_alpha(C.ACC, 0.72), 1.4))
        arm, gap = 16.0, 5.0
        for cx, cy, sx, sy in ((x0, y0, 1, 1), (x1, y0, -1, 1),
                               (x0, y1, 1, -1), (x1, y1, -1, -1)):
            p.drawLine(QLineF(cx + sx * gap, cy + sy * gap,
                              cx + sx * (gap + arm), cy + sy * gap))
            p.drawLine(QLineF(cx + sx * gap, cy + sy * gap,
                              cx + sx * gap, cy + sy * (gap + arm)))

        # The sweep that builds the plate, while the plate is still empty.
        if 0.08 < reveal < 0.98:
            sy = y0 + (y1 - y0) * ((reveal - 0.08) / 0.90)
            band = 30.0
            sg = QLinearGradient(0, sy - band, 0, sy + band)
            sg.setColorAt(0.0, with_alpha(C.PRI, 0.0))
            sg.setColorAt(0.5, with_alpha(C.PRI, 0.17))
            sg.setColorAt(1.0, with_alpha(C.PRI, 0.0))
            p.save()
            p.setClipPath(path)
            p.setPen(Qt.PenStyle.NoPen)
            p.fillRect(QRectF(x0, sy - band, x1 - x0, band * 2), QBrush(sg))
            p.setPen(QPen(with_alpha(C.PRI, 0.55), 1))
            p.drawLine(QLineF(x0, sy, x1, sy))
            p.restore()

        head_a = max(0.0, min(1.0, (reveal - 0.52) / 0.34))
        if head_a > 0.01:
            p.setOpacity(head_a * fade)
            self._paint_header(p, x0, x1, y0, inset)
            p.setOpacity(fade)
            self._paint_footer(p, x0, x1, y1)
        p.end()

    def _paint_header(self, p: QPainter, x0: float, x1: float, y0: float,
                      inset: float) -> None:
        left = x0 + inset + 18.0
        right = self.width() - 16.0 - inset - 62.0

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(qcol(C.ACC)))
        p.drawRect(QRectF(left, y0 + 22.0, 3.0, 12.0))

        p.setFont(px_font(9, QFont.Weight.DemiBold, spacing=2.6))
        p.setPen(QPen(with_alpha(C.ACC, 0.95)))
        tag = "PROJECTED"
        tag_w = p.fontMetrics().horizontalAdvance(tag)
        p.drawText(QRectF(left + 11.0, y0 + 19.0, tag_w + 8.0, 18.0),
                   Qt.AlignmentFlag.AlignVCenter, tag)

        stamp = f"{self._stamp}  ·  LIVE"
        p.setFont(px_font(8.5, mono=True))
        p.setPen(QPen(with_alpha(C.PRI, 0.55)))
        stamp_w = p.fontMetrics().horizontalAdvance(stamp)
        p.drawText(QRectF(right - stamp_w, y0 + 19.0, stamp_w, 18.0),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                   stamp)

        title_w = max(20.0, right - stamp_w - (left + 11.0 + tag_w) - 26.0)
        p.setFont(px_font(15, QFont.Weight.Light, spacing=1.2))
        p.setPen(QPen(qcol(C.WHITE)))
        p.drawText(
            QRectF(left + 11.0 + tag_w + 16.0, y0 + 17.0, title_w, 22.0),
            Qt.AlignmentFlag.AlignVCenter,
            p.fontMetrics().elidedText(self._title or "UNTITLED",
                                       Qt.TextElideMode.ElideRight,
                                       int(title_w)))

        rule = QLinearGradient(x0 + 14, 0, x1 - 14, 0)
        rule.setColorAt(0.0, with_alpha(C.PRI, 0.50))
        rule.setColorAt(0.7, with_alpha(C.PRI, 0.10))
        rule.setColorAt(1.0, with_alpha(C.PRI, 0.0))
        p.setPen(QPen(QBrush(rule), 1))
        p.drawLine(QLineF(x0 + 14.0, y0 + 48.0, x1 - 14.0, y0 + 48.0))

    def _paint_footer(self, p: QPainter, x0: float, x1: float, y1: float) -> None:
        p.setFont(px_font(8.5, mono=True))
        p.setPen(QPen(with_alpha(C.PRI_DIM, 0.85)))
        p.drawText(QRectF(x0 + 6.0, y1 + 10.0, 420.0, 16.0),
                   Qt.AlignmentFlag.AlignVCenter,
                   "ESC  CLOSE   ·   F3  TOGGLE   ·   CTRL+C  COPY")

        if self._showing_image():
            words, lines = self._stats
            right = f"IMAGE  ·  {words}×{lines}"
        else:
            words, lines = self._stats
            right = f"{words:,} WORDS  ·  {lines:,} LINES"
        p.setPen(QPen(with_alpha(C.PRI, 0.55)))
        p.drawText(QRectF(x1 - 260.0, y1 + 10.0, 254.0, 16.0),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                   right)


class CursorReticle(QWidget):
    """The pilot's targeting marker: where the hands are about to land.

    A frameless, click-through, always-on-top window over the whole virtual
    desktop. It is shown for under a second at global screen coordinates by
    `MainWindow._show_cursor_target` when a tool calls
    `player.cursor_target(x, y, caption)`: corner brackets close in on the
    point, one pulse marks the moment the click lands, and the caption names
    the intent. The mouse passes straight through it and it never takes focus,
    so it cannot get in the way of the action it is announcing.
    """
    DURATION = 0.9
    STEP_MS = 33

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.Tool
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.WindowTransparentForInput
                         | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._x = 0.0
        self._y = 0.0
        self._caption = ""
        self._t = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(self.STEP_MS)
        self._timer.timeout.connect(self._tick)
        self.hide()

    def target(self, x: float, y: float, caption: str = "") -> None:
        try:
            screen = QApplication.primaryScreen()
            geo = (screen.virtualGeometry() if screen is not None
                   else QRect(0, 0, 1920, 1080))
            if self.geometry() != geo:
                self.setGeometry(geo)
            self._x = float(x)
            self._y = float(y)
            self._caption = " ".join(str(caption or "").split())[:48]
            self._t = 0.0
            self.update()
            self.show()
            self.raise_()
            if not self._timer.isActive():
                self._timer.start()
        except Exception as e:
            print(f"[Cursor] reticle failed: {e}")

    def _tick(self) -> None:
        self._t += self._timer.interval() / 1000.0
        if self._t >= self.DURATION:
            self._timer.stop()
            self.hide()
            return
        self.update()

    def paintEvent(self, event) -> None:
        prog = max(0.0, min(1.0, self._t / self.DURATION))
        fade = 1.0 if prog < 0.70 else max(0.0, 1.0 - (prog - 0.70) / 0.30)
        appear = min(1.0, prog / 0.10)
        cx = self._x - self.geometry().x()
        cy = self._y - self.geometry().y()
        pri, acc = QColor(C.PRI), QColor(C.ACC)
        white = QColor(C.WHITE)
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            # Brackets close in on the point during the first third, like a
            # gunsight settling; then the ring sits still under the click.
            close = min(1.0, prog / 0.34)
            e = 1.0 - (1.0 - close) ** 3
            r = 34.0 - (34.0 - 15.0) * e
            ring_a = appear * fade
            p.setPen(QPen(with_alpha(pri, 0.85 * ring_a), 1.6))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(cx, cy), r, r)
            for ang in (45.0, 135.0, 225.0, 315.0):
                a = math.radians(ang)
                ux, uy = math.cos(a), math.sin(a)
                r0 = r + 9.0 - 4.0 * e
                r1 = r0 + 7.0
                p.drawLine(QPointF(cx + ux * r0, cy + uy * r0),
                           QPointF(cx + ux * r1, cy + uy * r1))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(with_alpha(acc, 0.95 * ring_a))
            p.drawEllipse(QPointF(cx, cy), 2.2, 2.2)
            # One pulse as the glide lands and the input is delivered.
            if 0.30 <= prog <= 0.66:
                k = (prog - 0.30) / 0.36
                pr = 12.0 + 26.0 * (1.0 - (1.0 - k) ** 2)
                pa = (1.0 - k) * 0.75
                p.setPen(QPen(with_alpha(white, pa), 1.8))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(cx, cy), pr, pr)
            if self._caption and prog < 0.80:
                cap_a = (min(1.0, prog / 0.12)
                         * (1.0 if prog < 0.62
                            else max(0.0, 1.0 - (prog - 0.62) / 0.18)))
                p.setFont(px_font(9, mono=True))
                fm = p.fontMetrics()
                bw = fm.horizontalAdvance(self._caption) + 16.0
                bh = 20.0
                bx = max(4.0, min(self.width() - bw - 4.0, cx - bw / 2.0))
                by = cy + 24.0
                if by + bh > self.height() - 4.0:
                    by = cy - 24.0 - bh
                rect = QRectF(bx, by, bw, bh)
                p.setPen(QPen(with_alpha(pri, 0.55 * cap_a), 1.0))
                p.setBrush(with_alpha(QColor(C.BG), 0.80 * cap_a))
                p.drawRoundedRect(rect, 3.0, 3.0)
                p.setPen(QPen(with_alpha(QColor(C.TEXT), cap_a)))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._caption)
        finally:
            p.end()



