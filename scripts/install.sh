#!/usr/bin/env bash
# One-Click Linux/macOS Installer for Rose AI Desktop Assistant.
#
# Run directly (online):
#   curl -fsSL https://raw.githubusercontent.com/er-sunny-me/rose-pc/main/scripts/install.sh | bash
# Or locally: bash scripts/install.sh
#
# Honest scope: Rose's desktop control, WinRT OCR and DPAPI vault are
# Windows-only. On Linux/macOS this installs Rose and its dashboard/chat;
# Windows-only features stay unavailable until they are ported.
set -euo pipefail

REPO_URL="https://github.com/er-sunny-me/rose-pc.git"
TARBALL_URL="https://github.com/er-sunny-me/rose-pc/archive/refs/heads/main.tar.gz"
TARGET="${ROSE_INSTALL_DIR:-$HOME/.local/share/Rose}"

step() { printf '\033[36m[Rose Setup]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[Rose Setup] %s\033[0m\n' "$*" >&2; }

# Rose's dependencies (onnxruntime, numpy) ship wheels for Python 3.10-3.12.
# A newer system Python (3.13+) must NOT be picked, or pip install fails.
compatible_python() {
    "$1" -c 'import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 13) else 1)' >/dev/null 2>&1
}

find_python() {
    local cand
    for cand in python3.12 python3.11 python3.10 python3; do
        if command -v "$cand" >/dev/null 2>&1 && compatible_python "$cand"; then
            command -v "$cand"
            return 0
        fi
    done
    return 1
}

# Provision a compatible Python side-by-side, without touching the
# user's existing Python and without sudo: uv downloads a standalone
# CPython 3.12 into the user's home directory.
provision_python() {
    if ! command -v uv >/dev/null 2>&1; then
        step "Installing uv (to provision a compatible Python 3.12)..."
        curl -LsSf https://astral.sh/uv/install.sh | sh
        export PATH="$HOME/.local/bin:$PATH"
    fi
    if ! command -v uv >/dev/null 2>&1; then
        echo "Could not install uv. Install Python 3.12 manually and re-run." >&2
        exit 1
    fi
    step "No compatible Python (3.10-3.12) found. Downloading Python 3.12 alongside your existing Python..."
    uv python install 3.12
    uv python find 3.12
}

ensure_repo() {
    if [ -f "$TARGET/app.py" ] && [ -f "$TARGET/requirements.txt" ]; then
        if [ -d "$TARGET/.git" ] && command -v git >/dev/null 2>&1; then
            if [ -z "$(git -C "$TARGET" status --porcelain)" ]; then
                step "Updating existing repository at $TARGET..."
                git -C "$TARGET" pull --ff-only origin main || warn "Update failed; keeping existing files."
            else
                step "Existing repo at $TARGET has local edits; keeping local files."
            fi
        fi
        return
    fi
    mkdir -p "$TARGET"
    if command -v git >/dev/null 2>&1; then
        step "Cloning Rose repository into $TARGET..."
        local tmp
        tmp="$(mktemp -d)"
        git clone --depth 1 "$REPO_URL" "$tmp/clone"
        cp -a "$tmp/clone/." "$TARGET/"
        rm -rf "$tmp"
    else
        step "Downloading Rose package into $TARGET..."
        local tmp
        tmp="$(mktemp -d)"
        curl -fsSL "$TARBALL_URL" -o "$tmp/rose.tar.gz"
        tar -xzf "$tmp/rose.tar.gz" -C "$tmp"
        cp -a "$tmp"/rose-pc-main/. "$TARGET/"
        rm -rf "$tmp"
    fi
}

main() {
    step "Target directory: $TARGET"
    case "$(uname -s)" in
        Linux|Darwin) ;;
        *) echo "This installer is for Linux/macOS. On Windows use scripts/install.ps1." >&2; exit 1 ;;
    esac

    local py
    if ! py="$(find_python)"; then
        py="$(provision_python)"
    fi
    step "Using Python: $py ($("$py" --version 2>&1))"

    ensure_repo

    local venv="$TARGET/.venv"
    if [ -x "$venv/bin/python" ] && ! compatible_python "$venv/bin/python"; then
        step "Existing .venv uses an incompatible Python. Rebuilding it..."
        rm -rf "$venv"
    fi
    if [ ! -x "$venv/bin/python" ]; then
        step "Creating Python virtual environment (.venv)..."
        "$py" -m venv "$venv"
    fi

    step "Installing / verifying Python dependencies..."
    # uiautomation is Windows-only; drop it (and any other win32-marked
    # lines pip would skip anyway) from the list for this platform.
    local req
    req="$(mktemp)"
    grep -v -i '^uiautomation' "$TARGET/requirements.txt" > "$req"
    "$venv/bin/python" -m pip install --upgrade pip --quiet
    "$venv/bin/python" -m pip install -r "$req"
    rm -f "$req"

    if [ ! -f "$TARGET/.env" ] && [ -f "$TARGET/.env.example" ]; then
        cp "$TARGET/.env.example" "$TARGET/.env"
        step "Created .env template (add GEMINI_API_KEY in Settings on first launch)."
    fi

    # Global `rose` command (X, 12 Dec 2026): shim in ~/.local/bin.
    # `rose` = GUI, `rose gui` = GUI, `rose chat` = terminal chat.
    # Re-running the installer rewrites the shim (update-safe).
    local bin_dir="$HOME/.local/bin"
    mkdir -p "$bin_dir"
    cat > "$bin_dir/rose" <<EOF
#!/usr/bin/env bash
exec "$venv/bin/python" "$TARGET/app.py" "\$@"
EOF
    chmod +x "$bin_dir/rose"
    case ":$PATH:" in
        *":$bin_dir:"*) step "Global command ready: rose (GUI) / rose gui / rose chat" ;;
        *) warn "Global command installed at $bin_dir/rose - add $bin_dir to your PATH, then open a new terminal: export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
    esac

    warn "Note: desktop control, OCR and the password vault do not work on Linux/macOS yet - they are planned for a future update. Dashboard/chat run here."
    printf '\033[32mRose AI is installed at: %s\033[0m\n' "$TARGET"

    if [ "${ROSE_NO_LAUNCH:-0}" != "1" ]; then
        step "Launching Rose AI (dashboard)..."
        cd "$TARGET"
        nohup "$venv/bin/python" app.py >/dev/null 2>&1 &
        step "Dashboard: http://127.0.0.1:8765"
    fi
}

main "$@"
