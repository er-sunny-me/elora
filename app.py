"""Root entrypoint launcher for Rose / Rose PC Agent.

`rose` / `python app.py`        -> GUI/dashboard (unchanged default)
`rose gui [--port ...]`         -> same, explicit
`rose chat` (+ ask/status/...)  -> CLI (src/cli.py, light — no GUI deps)
GUI flags (`--port`, `--no-browser`, `--tray`, `--replace`) still go
straight to the GUI exactly as before.
"""
import sys

_CLI_HEADS = {"gui", "chat", "ask", "status", "skills", "providers", "update",
              "help", "--help", "-h", "--version", "version", "-V"}

__all__ = ["RosePcBackend", "_run_ws_server", "main", "make_http_handler"]


def _is_cli(argv) -> bool:
    return bool(argv) and argv[0] in _CLI_HEADS


def __getattr__(name):
    # Lazy re-exports (RosePcBackend, main, ...) so importing app.py for
    # the CLI never pulls the GUI stack (psutil/pyautogui/websockets).
    if name in __all__:
        from src import app as _gui

        return getattr(_gui, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    if _is_cli(sys.argv[1:]):
        from src.cli import main as cli_main

        raise SystemExit(cli_main(sys.argv[1:]))
    from src.app import main

    main()
