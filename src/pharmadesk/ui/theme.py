"""Arabic RTL theme and application-wide styling."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

PRIMARY = "#0f766e"
PRIMARY_DARK = "#115e59"
SIDEBAR = "#0f172a"
SIDEBAR_ACTIVE = "#134e4a"
BACKGROUND = "#f1f5f9"
CARD = "#ffffff"
TEXT = "#0f172a"
MUTED = "#64748b"
DANGER = "#b91c1c"
SUCCESS = "#15803d"
WARNING = "#b45309"
BORDER = "#e2e8f0"


STYLESHEET = f"""
QWidget {{
    color: {TEXT};
    font-family: "Segoe UI", "Tahoma", "Arial";
    font-size: 10.5pt;
}}
QMainWindow, QDialog {{
    background: {BACKGROUND};
}}
QFrame#Card {{
    background: {CARD};
    border: 1px solid {BORDER};
    border-radius: 10px;
}}
QFrame#Sidebar {{
    background: {SIDEBAR};
    border: none;
}}
QFrame#HeaderBar {{
    background: {CARD};
    border-bottom: 1px solid {BORDER};
}}
QFrame#CatalogUpdateBanner {{
    background: #ecfdf5;
    border-bottom: 2px solid #5eead4;
}}
QFrame#CatalogUpdateBanner QLabel {{
    color: #065f46;
    font-weight: 600;
}}
QLabel#PageTitle {{
    font-size: 18pt;
    font-weight: 700;
    color: {TEXT};
}}
QLabel#PageSubtitle {{
    color: {MUTED};
}}
QLabel#StatTitle {{
    color: {MUTED};
    font-size: 9.5pt;
}}
QLabel#StatValue {{
    font-size: 17pt;
    font-weight: 700;
}}
QLabel#SectionTitle {{
    font-size: 12pt;
    font-weight: 700;
}}
QLabel#BrandTitle {{
    color: #ffffff;
    font-size: 15pt;
    font-weight: 700;
}}
QLabel#BrandSubtitle {{
    color: #94a3b8;
    font-size: 9pt;
}}
QLabel#SidebarUser {{
    color: #cbd5e1;
    font-size: 9.5pt;
}}
QLabel#Muted {{
    color: {MUTED};
}}
QLabel#DangerText {{
    color: {DANGER};
    font-weight: 600;
}}
QLabel#SuccessText {{
    color: {SUCCESS};
    font-weight: 600;
}}
QLabel#WarningText {{
    color: {WARNING};
    font-weight: 600;
}}
QListWidget#SidebarList {{
    background: transparent;
    border: none;
    outline: 0;
    color: #e2e8f0;
    font-size: 11pt;
}}
QListWidget#SidebarList::item {{
    padding: 10px 14px;
    margin: 2px 8px;
    border-radius: 8px;
}}
QListWidget#SidebarList::item:selected {{
    background: {SIDEBAR_ACTIVE};
    color: #ffffff;
}}
QListWidget#SidebarList::item:hover:!selected {{
    background: #1e293b;
}}
QFrame#Sidebar[sidebarMode="compact"] QListWidget#SidebarList::item {{
    padding: 10px 4px;
    margin: 2px 6px;
}}
QPushButton#SidebarToggle {{
    background: #e2e8f0;
    font-size: 15pt;
    font-weight: 700;
    padding: 2px 6px;
    min-height: 26px;
}}
QPushButton#SidebarToggle:hover {{
    background: #cbd5e1;
}}
QPushButton {{
    background: #e2e8f0;
    border: 1px solid #cbd5e1;
    border-radius: 7px;
    padding: 7px 14px;
    min-height: 20px;
}}
QPushButton:hover {{
    background: #dbe3ec;
}}
QPushButton:pressed {{
    background: #cbd5e1;
}}
QPushButton:disabled {{
    color: #94a3b8;
    background: #f1f5f9;
}}
QPushButton#PrimaryButton {{
    background: {PRIMARY};
    border: 1px solid {PRIMARY};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#PrimaryButton:hover {{
    background: {PRIMARY_DARK};
}}
QPushButton#DangerButton {{
    background: {DANGER};
    border-color: {DANGER};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#SuccessButton {{
    background: {SUCCESS};
    border-color: {SUCCESS};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#GhostButton {{
    background: transparent;
    border: 1px solid {BORDER};
    color: {TEXT};
}}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit, QTextEdit, QPlainTextEdit {{
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    padding: 6px 8px;
    selection-background-color: {PRIMARY};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,
QDateEdit:focus, QTextEdit:focus, QPlainTextEdit:focus {{
    border: 1px solid {PRIMARY};
}}
QLineEdit[readOnly="true"] {{
    background: #f8fafc;
}}
QTableWidget, QTableView {{
    background: #ffffff;
    border: 1px solid {BORDER};
    border-radius: 8px;
    gridline-color: #eef2f7;
    selection-background-color: #ccfbf1;
    selection-color: {TEXT};
    alternate-background-color: #f8fafc;
}}
QHeaderView::section {{
    background: #f8fafc;
    border: none;
    border-bottom: 1px solid {BORDER};
    padding: 7px 6px;
    font-weight: 700;
    color: #334155;
}}
QTableCornerButton::section {{
    background: #f8fafc;
    border: none;
}}
QTabWidget::pane {{
    border: 1px solid {BORDER};
    border-radius: 8px;
    background: #ffffff;
}}
QTabBar::tab {{
    background: #e2e8f0;
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
    padding: 7px 16px;
    margin-left: 2px;
}}
QTabBar::tab:selected {{
    background: {PRIMARY};
    color: #ffffff;
}}
QGroupBox {{
    border: 1px solid {BORDER};
    border-radius: 8px;
    margin-top: 12px;
    padding-top: 8px;
    background: #ffffff;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    right: 12px;
    padding: 0 6px;
    font-weight: 700;
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QToolTip {{
    background: {SIDEBAR};
    color: #ffffff;
    border: none;
    padding: 5px 8px;
}}
QStatusBar {{
    background: {CARD};
    border-top: 1px solid {BORDER};
}}
QListWidget#SearchResults {{
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
}}
QListWidget#SearchResults::item {{
    padding: 8px 10px;
    border-bottom: 1px solid #f1f5f9;
}}
QListWidget#SearchResults::item:selected {{
    background: #ccfbf1;
    color: {TEXT};
}}
QListWidget#SearchResults::item:hover:!selected {{
    background: #f8fafc;
}}
QLabel#LastItemBanner {{
    border-radius: 6px;
    padding: 8px;
    font-weight: 700;
}}
"""


def apply_theme(app: QApplication) -> None:
    """Apply the RTL layout direction, fonts and the global stylesheet."""
    app.setStyle("Fusion")
    app.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    font = QFont("Segoe UI")
    font.setPointSizeF(10.5)
    app.setFont(font)
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(BACKGROUND))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#f8fafc"))
    palette.setColor(QPalette.ColorRole.Text, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.Button, QColor("#e2e8f0"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(PRIMARY))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    app.setPalette(palette)
    app.setStyleSheet(STYLESHEET)


__all__ = [
    "DANGER",
    "MUTED",
    "PRIMARY",
    "SUCCESS",
    "WARNING",
    "apply_theme",
]
