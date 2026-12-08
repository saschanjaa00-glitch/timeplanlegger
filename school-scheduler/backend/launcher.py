"""Desktop entry point: serves the solver and the website on this PC and opens the browser."""

from __future__ import annotations

import contextlib
import io
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path

PORT = int(os.environ.get("TIMEPLAN_PORT", "8765"))
URL = f"http://127.0.0.1:{PORT}"


def _bundle_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def _port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", PORT)) == 0


def main() -> None:
    if _port_in_use():
        # Most likely already running (started twice): just show it.
        webbrowser.open(URL)
        return
    os.environ.setdefault("TIMEPLAN_STATIC_DIR", str(_bundle_dir() / "frontend"))

    import uvicorn

    # OR-Tools prints a line per DLL it loads on Windows.
    with contextlib.redirect_stdout(io.StringIO()):
        from app.main import app

    print(f"Timeplanlegger kjører på {URL}")
    print("Lukk dette vinduet for å avslutte programmet.")
    threading.Timer(1.5, webbrowser.open, args=(URL,)).start()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
