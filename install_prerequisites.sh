#!/usr/bin/env bash
# Install prerequisites for running the Diplomacy server and browser frontend locally.
# Supports: Arch Linux, Debian/Ubuntu, macOS (Homebrew).
# Usage: ./install_prerequisites.sh   (or: bash install_prerequisites.sh)

set -e

echo "=== Diplomacy: install prerequisites ==="

detect_os() {
    if [[ -f /etc/arch-release ]]; then
        echo "arch"
    elif [[ -f /etc/debian_version ]]; then
        echo "debian"
    elif [[ "$(uname -s)" == "Darwin" ]]; then
        echo "macos"
    else
        echo "unknown"
    fi
}

install_arch() {
    echo "[Arch] Refreshing package databases (to get latest versions)..."
    sudo pacman -Sy
    echo "[Arch] Installing/upgrading packages..."
    sudo pacman -S --needed --noconfirm python python-pip postgresql nodejs npm cairo
    if [[ ! -d /var/lib/postgres/data/base ]]; then
        echo "[Arch] Initializing the PostgreSQL data directory..."
        sudo -u postgres initdb -D /var/lib/postgres/data
    fi
    echo "[Arch] Starting PostgreSQL..."
    sudo systemctl start postgresql || true
    sudo systemctl enable postgresql 2>/dev/null || true
}

install_debian() {
    echo "[Debian/Ubuntu] Adding deadsnakes PPA for Python $PY..."
    sudo apt-get install -y software-properties-common
    sudo add-apt-repository -y ppa:deadsnakes/ppa
    echo "[Debian/Ubuntu] Updating package list (to get latest versions)..."
    sudo apt-get update -qq
    echo "[Debian/Ubuntu] Installing/upgrading packages to latest from repos..."
    sudo apt-get install -y "python$PY" "python$PY-venv" python3-pip postgresql postgresql-client libcairo2
    # Node.js: use Node 24 from NodeSource if missing or outdated
    if ! command -v node &>/dev/null || [[ $(node -v | cut -d. -f1 | tr -d v) -lt 22 ]]; then
        echo "[Debian/Ubuntu] Adding NodeSource repo and installing Node.js 24..."
        curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash -
        sudo apt-get update -qq
        sudo apt-get install -y nodejs
    else
        echo "[Debian/Ubuntu] Node.js already present: $(node -v)"
    fi
    echo "[Debian/Ubuntu] Starting PostgreSQL..."
    sudo systemctl start postgresql || true
}

install_macos() {
    if ! command -v brew &>/dev/null; then
        echo "Homebrew is required on macOS. Install from https://brew.sh"
        exit 1
    fi
    echo "[macOS] Updating Homebrew (to get latest formulae)..."
    brew update
    echo "[macOS] Installing/upgrading packages..."
    brew install "python@$PY" postgresql@16 node cairo
    brew upgrade "python@$PY" postgresql@16 node 2>/dev/null || true
    echo "[macOS] Starting PostgreSQL..."
    brew services start postgresql@16 2>/dev/null || true
}

PY=$(cat "$(dirname "$0")/.python-version")  # Renovate moves it
OS=$(detect_os)
echo "Detected OS: $OS"

case "$OS" in
    arch)   install_arch ;;
    debian) install_debian ;;
    macos)  install_macos ;;
    *)
        echo "Unsupported OS. Install manually: Python $PY, PostgreSQL, Cairo, Node.js 22+ and npm."
        exit 1
        ;;
esac

echo ""
echo "=== Verifying installations ==="
if command -v "python$PY" &>/dev/null; then
    "python$PY" --version
else
    echo "WARNING: python$PY not found (python3 is $(python3 --version 2>/dev/null || echo missing))."
    echo "         Your distribution may not ship it yet; 'pyenv install' reads .python-version."
fi
command -v pip3 &>/dev/null && pip3 --version || pip --version || echo "WARNING: pip not found"
psql --version     || echo "WARNING: psql not in PATH (PostgreSQL client)"
node --version     || echo "WARNING: node not in PATH"
npm --version      || echo "WARNING: npm not in PATH"
echo ""
echo "Done. Next steps:"
echo "  1. python$PY -m venv venv && source venv/bin/activate && pip install -r requirements.txt"
echo "  2. ./setup_database.sh   (database user, database, .env, migrations)"
echo "  3. (optional) TELEGRAM_BOT_TOKEN=... PYTHONPATH=src python -m server.telegram_bot"
echo "  4. PYTHONPATH=src uvicorn server._api_module:app --host 0.0.0.0 --port 8000"
echo "  5. (optional) cd frontend && npm ci && npm run dev  → http://localhost:5173"
