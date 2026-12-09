"""Central repository path constants independent of module nesting."""
from pathlib import Path

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
ENV_PATH: str = str(REPO_ROOT / ".env")
WEB_DIST_DIR: str = str(REPO_ROOT / "web" / "dist")
ASSETS_DIR: Path = REPO_ROOT / "assets"
AVATAR_2D_DIR: str = str(ASSETS_DIR / "avatar-2d")
MODELS_DIR: Path = REPO_ROOT / "models"
WAKEWORD_MODELS_DIR: str = str(MODELS_DIR / "wakeword")
AGENT_DESKTOP_EXE: Path = REPO_ROOT / ".tools" / "agent-desktop" / "1.4.0" / "agent-desktop.exe"
SCRIPTS_DIR: Path = REPO_ROOT / "scripts"
DOCS_DIR: Path = REPO_ROOT / "docs"
CHROME_EXTENSION_DIR: Path = REPO_ROOT / "chrome-extension"
