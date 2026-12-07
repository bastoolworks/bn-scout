"""Launch the desktop application."""

import argparse
from importlib.resources import files

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from bn_scout import APP_NAME
from bn_scout.ui.window import ExplorerWindow


def main() -> int:
    parser = argparse.ArgumentParser(description=f"Launch {APP_NAME}.")
    parser.add_argument("--demo", action="store_true", help="Open the offline demo.")
    parser.add_argument("--smoke-test", action="store_true", help="Launch the offline demo and exit after verifying it loaded.")
    args = parser.parse_args()
    app = QApplication([])
    app.setApplicationName(APP_NAME)
    icon = QIcon(str(files("bn_scout").joinpath("assets", "icon.svg")))
    app.setWindowIcon(icon)
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QMainWindow { background: #f6f7f8; color: #22262a; }
        QTreeWidget, QTableWidget {
            background: white; border: 1px solid #d6d9dd; border-radius: 6px;
            alternate-background-color: #f6f7f8;
            selection-background-color: #dfe6eb; selection-color: #202428;
        }
        QPushButton { padding: 7px 14px; border: 1px solid #c7ccd0; border-radius: 6px; background: white; }
        QPushButton[primary=true] { background: #30363a; color: white; }
        QPushButton:focus { border: 2px solid #55758d; }
        QPushButton:disabled { background: #eceeef; color: #666c71; }
        QLabel#detailsHeading { font-size: 18px; font-weight: 600; }
    """)
    window = ExplorerWindow()
    if args.demo or args.smoke_test:
        window.open_demo()
    window.show()
    if args.smoke_test:
        app.processEvents()
        loaded = (
            window.isVisible()
            and window.tree.topLevelItemCount() > 0
            and not window.windowIcon().pixmap(32, 32).isNull()
        )
        window.close()
        return 0 if loaded else 1
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
