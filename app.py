"""Root entrypoint launcher for Elora / Rose PC Agent."""
from src.app import RosePcBackend, _run_ws_server, main, make_http_handler

__all__ = ["RosePcBackend", "_run_ws_server", "main", "make_http_handler"]

if __name__ == "__main__":
    main()
