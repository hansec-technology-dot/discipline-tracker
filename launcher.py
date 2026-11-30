"""launcher.py - one-click local start (python launcher.py) and PyInstaller entry point.

Build the Windows exe:
    pip install pyinstaller
    pyinstaller --onefile --name CommandCenter --collect-all streamlit --collect-all plotly ^
        --add-data "app.py;." --add-data "core.py;." --add-data "services.py;." launcher.py
"""
import os
import sys

BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def main() -> None:
    import core
    import services

    core.init_db()
    services.ensure_started()  # HTTP endpoints + 20:00 / Monday 10:00 popups live in this process
    from streamlit.web import cli as stcli

    sys.argv = ["streamlit", "run", os.path.join(BASE, "app.py"),
                "--global.developmentMode=false", "--server.address=127.0.0.1", "--server.port=8501",
                "--browser.gatherUsageStats=false"]
    sys.exit(stcli.main())


if __name__ == "__main__":
    main()
