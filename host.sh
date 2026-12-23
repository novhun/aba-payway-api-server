#!/usr/bin/env bash
# ==============================================================================
# ABA PayWay Web-Automation Engine - All-In-One VPS Deployment & Manager
# ==============================================================================

set -e

# Prevent interactive prompts from apt / needrestart
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
export NEEDRESTART_SUSPEND=1

# Colors for UI
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
PURPLE='\033[0;35m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m' # No Color

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO_URL="https://github.com/novhun/aba-payway-api-server.git"
DEFAULT_GIT_USER="novhun"
AUTO_DEPLOY=0
AUTO_ASSUME_YES=0
SELECTED_DB_MODE=""
SELECTED_DB_URL=""
SELECTED_PORT=""
SELECTED_LOGIN_PATH=""
GENERATED_ADMIN_USER=""
GENERATED_ADMIN_PASS=""
CREDS_COPIED_STATUS=""

# Generate a strong, shell/.env-safe random password (20 chars)
generate_secure_password() {
    local len="${1:-20}"
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -base64 32 | tr -dc 'A-Za-z0-9@#_-' | head -c "$len"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c "import secrets, string; a=string.ascii_letters+string.digits+'@#_-'; print(''.join(secrets.choice(a) for _ in range($len)))"
    else
        LC_ALL=C tr -dc 'A-Za-z0-9@#_-' < /dev/urandom | head -c "$len"
    fi
}

# Copy text to clipboard (supports macOS, Linux desktop, and SSH via OSC 52)
copy_to_clipboard() {
    local text="$1"
    CREDS_COPIED_STATUS="not copied (no clipboard tool — copy from screen above)"
    if [ -z "$text" ]; then
        return 1
    fi

    if command -v pbcopy >/dev/null 2>&1; then
        printf '%s' "$text" | pbcopy && CREDS_COPIED_STATUS="copied to clipboard (pbcopy)" && return 0
    elif command -v wl-copy >/dev/null 2>&1; then
        printf '%s' "$text" | wl-copy && CREDS_COPIED_STATUS="copied to clipboard (wl-copy)" && return 0
    elif command -v xclip >/dev/null 2>&1; then
        printf '%s' "$text" | xclip -selection clipboard && CREDS_COPIED_STATUS="copied to clipboard (xclip)" && return 0
    elif command -v xsel >/dev/null 2>&1; then
        printf '%s' "$text" | xsel --clipboard --input && CREDS_COPIED_STATUS="copied to clipboard (xsel)" && return 0
    elif [ -t 1 ]; then
        local b64=""
        if command -v base64 >/dev/null 2>&1; then
            b64=$(printf '%s' "$text" | base64 | tr -d '\r\n')
            if [ -n "$b64" ]; then
                printf '\033]52;c;%s\a' "$b64"
                CREDS_COPIED_STATUS="sent to terminal clipboard (OSC 52)"
                return 0
            fi
        fi
    fi
    return 1
}

# Safely read a key from .env
get_env_var() {
    local key="$1"
    local env_file="$APP_DIR/.env"
    if [ -f "$env_file" ]; then
        grep "^${key}=" "$env_file" 2>/dev/null | tail -n 1 | cut -d '=' -f2- | tr -d '\r' || true
    fi
}

# Cross-distro silent package installer helper (Ubuntu/Debian, RHEL/CentOS/Fedora, Alpine, Arch)
apt_install() {
    if command -v apt-get >/dev/null 2>&1; then
        export DEBIAN_FRONTEND=noninteractive
        export NEEDRESTART_MODE=a
        apt-get update -y -q >/dev/null 2>&1 || apt-get update -y
        apt-get install -y -q -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" "$@" >/dev/null 2>&1 || apt-get install -y "$@"
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y -q "$@" >/dev/null 2>&1 || dnf install -y "$@"
    elif command -v yum >/dev/null 2>&1; then
        yum install -y -q "$@" >/dev/null 2>&1 || yum install -y "$@"
    elif command -v apk >/dev/null 2>&1; then
        apk add --no-cache "$@" >/dev/null 2>&1 || apk add --no-cache "$@"
    elif command -v pacman >/dev/null 2>&1; then
        pacman -Sy --noconfirm "$@" >/dev/null 2>&1 || pacman -Sy --noconfirm "$@"
    else
        echo -e "${RED}❌ No supported package manager found (apt, dnf, yum, apk, pacman). Please install manually: $*${NC}"
        return 1
    fi
}

# Auto-Locate or Clone Project Repository (Fixes missing requirements.txt error)
ensure_project_files() {
    # If requirements.txt is already in current APP_DIR, we are good
    if [ -f "$APP_DIR/requirements.txt" ] && [ -f "$APP_DIR/main.py" ]; then
        cd "$APP_DIR"
        return 0
    fi

    # Check if /opt/aba-payway exists and has files
    if [ -f "/opt/aba-payway/requirements.txt" ]; then
        APP_DIR="/opt/aba-payway"
        cd "$APP_DIR"
        return 0
    fi

    # Check if subfolder exists
    if [ -f "$APP_DIR/aba-payway-api-server/requirements.txt" ]; then
        APP_DIR="$APP_DIR/aba-payway-api-server"
        cd "$APP_DIR"
        return 0
    fi

    # If missing, automatically clone the repo
    echo -e "\n${YELLOW}⚠️ Project files not found in: $APP_DIR${NC}"
    echo -e "${BLUE}📥 Automatically cloning repository into /opt/aba-payway...${NC}"
    
    check_install_git
    mkdir -p /opt/aba-payway
    
    if [ -d "/opt/aba-payway/.git" ]; then
        cd /opt/aba-payway
        git pull || true
    else
        git clone "$DEFAULT_REPO_URL" /opt/aba-payway || {
            echo -e "${RED}❌ Failed to clone repository. Please check your internet connection.${NC}"
            exit 1
        }
    fi
    
    APP_DIR="/opt/aba-payway"
    cd "$APP_DIR"
    echo -e "${GREEN}✅ Repository ready at $APP_DIR${NC}"
}

# Print Header Banner
print_banner() {
    clear
    echo -e "${CYAN}==============================================================================${NC}"
    echo -e "${GREEN}${BOLD}              KHQR PAY Web-Automation Engine - VPS Manager              ${NC}"
    echo -e "${CYAN}==============================================================================${NC}"
    echo -e " Directory:  ${PURPLE}$APP_DIR${NC}"
    echo -e " Repository: ${BLUE}$DEFAULT_REPO_URL${NC}"
    echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
}

# Check Root / Sudo
check_root() {
    if [ "$EUID" -ne 0 ]; then
        echo -e "${RED}❌ Please run this script with sudo or as root.${NC}"
        echo -e "   Example: ${YELLOW}sudo bash host.sh${NC}"
        exit 1
    fi
}

# Auto-Check & Install Git (Skips if already present)
check_install_git() {
    if command -v git &> /dev/null; then
        echo -e "${GREEN}✅ Git is already installed: $(git --version)${NC}"
        return 0
    fi

    echo -e "\n${BLUE}🐙 Installing Git...${NC}"
    apt_install git
    echo -e "${GREEN}✅ Git installed successfully: $(git --version)${NC}"
}

# Auto-Check & Install Python 3, Pip & Venv (Cross-distro, skips if already present)
check_install_python() {
    if command -v python3 &> /dev/null && python3 -m pip --version &> /dev/null && python3 -m venv --help &> /dev/null; then
        echo -e "${GREEN}✅ Python 3 & Venv already installed: $(python3 --version)${NC}"
        return 0
    fi

    echo -e "\n${BLUE}🐍 Installing Python 3, Pip, and Venv...${NC}"
    if command -v apt-get >/dev/null 2>&1; then
        apt_install python3 python3-pip python3-venv python3-dev build-essential
    elif command -v dnf >/dev/null 2>&1; then
        apt_install python3 python3-pip python3-devel gcc gcc-c++ make
    elif command -v yum >/dev/null 2>&1; then
        apt_install python3 python3-pip python3-devel gcc gcc-c++ make
    elif command -v apk >/dev/null 2>&1; then
        apt_install python3 py3-pip py3-virtualenv python3-dev gcc musl-dev
    elif command -v pacman >/dev/null 2>&1; then
        apt_install python python-pip python-virtualenv base-devel
    else
        apt_install python3 python3-pip python3-venv
    fi
    if ! command -v python3 &> /dev/null; then
        echo -e "${RED}❌ Failed to install Python 3 automatically.${NC}"
        exit 1
    fi
    echo -e "${GREEN}✅ Python 3 environment installed successfully: $(python3 --version)${NC}"
}

# Login to Git with Personal Access Token (PAT)
login_git_token() {
    check_install_git

    local passed_token="$1"
    local passed_user="$2"

    echo -e "\n${CYAN}==============================================================================${NC}"
    echo -e "${PURPLE}${BOLD}                   🐙 GitHub / Git Token Authentication                       ${NC}"
    echo -e "${CYAN}==============================================================================${NC}"
    echo -e " This will configure Git with your GitHub Personal Access Token (PAT) so you"
    echo -e " can pull private repos, push code, and update without password prompts."
    echo ""
    echo -e " 💡 Create a token at: ${CYAN}https://github.com/settings/tokens${NC}"
    echo -e "    (Recommended scopes: ${YELLOW}repo${NC} or ${YELLOW}workflow${NC})"
    echo -e "${CYAN}------------------------------------------------------------------------------${NC}"

    local git_user="${passed_user}"
    if [ -z "$git_user" ]; then
        read -p "Enter GitHub Username [default: ${DEFAULT_GIT_USER}]: " input_user
        git_user=${input_user:-$DEFAULT_GIT_USER}
    fi

    local git_token="${passed_token}"
    if [ -z "$git_token" ]; then
        echo ""
        echo -e "${YELLOW}Paste or type your GitHub Personal Access Token (PAT) below:${NC}"
        read -p "Git Token (e.g. ghp_xxxxxxxxxxxx): " git_token
    fi

    # Sanitize token
    git_token=$(echo "$git_token" | tr -d '\r\n[:space:]')

    if [ -z "$git_token" ]; then
        echo -e "${RED}❌ Token cannot be empty. Authentication aborted.${NC}"
        return 1
    fi

    # Enable credential helper store
    git config --global credential.helper store
    git config --global user.name "$git_user"
    if [ -z "$(git config --global user.email 2>/dev/null)" ]; then
        git config --global user.email "${git_user}@users.noreply.github.com"
    fi

    # Save to ~/.git-credentials
    local cred_file="$HOME/.git-credentials"
    touch "$cred_file"
    chmod 600 "$cred_file"

    sed -i "\|@github.com|d" "$cred_file" 2>/dev/null || true
    echo "https://${git_user}:${git_token}@github.com" >> "$cred_file"

    # Update git remote URL
    if [ -d "$APP_DIR/.git" ]; then
        cd "$APP_DIR"
        git remote set-url origin "https://${git_user}:${git_token}@github.com/novhun/aba-payway-api-server.git" 2>/dev/null || true
    fi

    echo -e "\n${GREEN}✅ Git credentials successfully saved to $cred_file!${NC}"
    echo -e "${BLUE}📡 Testing GitHub connection against repository...${NC}"

    if git ls-remote "https://${git_user}:${git_token}@github.com/novhun/aba-payway-api-server.git" HEAD &>/dev/null; then
        echo -e "${GREEN}${BOLD}🎉 SUCCESS: GitHub authentication verified for user: ${git_user}!${NC}"
    else
        echo -e "${YELLOW}⚠️ Notice: Unable to verify token online. Please check that the token has 'repo' permissions.${NC}"
    fi
}

# Git Configuration & Login Assistant Menu
setup_git_auth() {
    check_install_git
    while true; do
        print_banner
        echo -e "${PURPLE}${BOLD}--- 🐙 Git Configuration & Authentication Manager ---${NC}"
        
        local current_name=$(git config --global user.name 2>/dev/null || echo "Not set")
        local current_email=$(git config --global user.email 2>/dev/null || echo "Not set")
        local cred_helper=$(git config --global credential.helper 2>/dev/null || echo "Not set")
        
        echo -e " Current User Name:  ${YELLOW}$current_name${NC}"
        echo -e " Current User Email: ${YELLOW}$current_email${NC}"
        echo -e " Credential Helper:  ${YELLOW}$cred_helper${NC}"
        echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
        echo -e " ${GREEN}1)${NC} 🔑 Login with Git Personal Access Token (PAT) (Input on Terminal)"
        echo -e " ${GREEN}2)${NC} 👤 Configure Git User Name & Email"
        echo -e " ${GREEN}3)${NC} 🛡️  Generate & View SSH Key (for GitHub / GitLab SSH Access)"
        echo -e " ${GREEN}4)${NC} 🧪 Test Git Connection & View Remotes"
        echo -e " ${RED}0)${NC} 🔙 Back to Main Menu"
        echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
        read -p "Select an option [0-4]: " git_choice

        case $git_choice in
            1)
                login_git_token
                read -p "Press Enter to continue..."
                ;;
            2)
                echo -e "\n${BLUE}👤 Setting Global Git User Details...${NC}"
                read -p "Enter your Git Name [default: $DEFAULT_GIT_USER]: " new_name
                new_name=${new_name:-$DEFAULT_GIT_USER}
                read -p "Enter your Git Email: " new_email
                if [ -n "$new_name" ]; then
                    git config --global user.name "$new_name"
                fi
                if [ -n "$new_email" ]; then
                    git config --global user.email "$new_email"
                fi
                echo -e "${GREEN}✅ Git user information updated!${NC}"
                sleep 1.5
                ;;
            3)
                echo -e "\n${BLUE}🛡️  SSH Key Setup for GitHub / GitLab...${NC}"
                SSH_KEY="$HOME/.ssh/id_ed25519"
                if [ ! -f "$SSH_KEY" ]; then
                    SSH_KEY="$HOME/.ssh/id_rsa"
                fi

                if [ ! -f "${SSH_KEY}.pub" ]; then
                    echo -e "${YELLOW}No SSH key found. Generating new ED25519 SSH Key...${NC}"
                    mkdir -p "$HOME/.ssh"
                    chmod 700 "$HOME/.ssh"
                    SSH_KEY="$HOME/.ssh/id_ed25519"
                    ssh-keygen -t ed25519 -C "vps-deploy@aba-payway" -N "" -f "$SSH_KEY"
                    echo -e "${GREEN}✅ SSH Key generated at $SSH_KEY${NC}"
                fi

                echo -e "\n${CYAN}======================== YOUR PUBLIC SSH KEY ========================${NC}"
                echo -e "${YELLOW}$(cat "${SSH_KEY}.pub")${NC}"
                echo -e "${CYAN}=====================================================================${NC}"
                echo -e "\n${BOLD}Instructions to add to GitHub / GitLab:${NC}"
                echo -e " 1. Copy the public key above."
                echo -e " 2. Go to: ${CYAN}https://github.com/settings/keys${NC} (or GitLab Profile -> SSH Keys)"
                echo -e " 3. Click ${GREEN}'New SSH Key'${NC}, give it a title (e.g. 'Production VPS'), and paste the key."
                echo ""
                read -p "Would you like to test SSH connection to GitHub now? [y/N]: " test_ssh
                if [[ "$test_ssh" =~ ^[Yy]$ ]]; then
                    echo -e "${BLUE}Connecting to git@github.com...${NC}"
                    ssh -o StrictHostKeyChecking=accept-new -T git@github.com 2>&1 | grep -i "successfully authenticated" && echo -e "${GREEN}✅ GitHub SSH Authentication successful!${NC}" || echo -e "${YELLOW}Response from server above.${NC}"
                fi
                read -p "Press Enter to continue..."
                ;;
            4)
                echo -e "\n${BLUE}🧪 Current Git Status & Remotes:${NC}"
                if [ -d "$APP_DIR/.git" ]; then
                    cd "$APP_DIR"
                    echo -e "${CYAN}--- Remote URLs ---${NC}"
                    git remote -v
                    echo -e "\n${CYAN}--- Branch & Status ---${NC}"
                    git status -s || git status
                    echo -e "\n${CYAN}--- Testing Fetch ---${NC}"
                    git fetch --dry-run && echo -e "${GREEN}✅ Remote is reachable.${NC}" || echo -e "${RED}❌ Fetch failed. Check authentication.${NC}"
                else
                    echo -e "${YELLOW}This directory is not a Git repository.${NC}"
                fi
                read -p "Press Enter to continue..."
                ;;
            0)
                break
                ;;
            *)
                echo -e "${RED}❌ Invalid option.${NC}"
                sleep 1
                ;;
        esac
    done
}

# Check & Setup Swap Memory (Skips automatically if >=1GB swap exists)
setup_swap() {
    local existing_swap=$(free -m | awk '/^Swap:/{print $2}')
    if [ "$existing_swap" -ge 1024 ]; then
        echo -e "${GREEN}✅ Swap memory is sufficient (${existing_swap} MB). Skipping swap creation.${NC}"
        return 0
    fi

    echo -e "\n${BLUE}🔍 Creating 2GB Swap Memory (for Playwright Chromium)...${NC}"
    fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null 2>&1
    swapon /swapfile 2>/dev/null || true
    if ! grep -q '/swapfile' /etc/fstab; then
        echo '/swapfile none swap sw 0 0' >> /etc/fstab
    fi
    echo -e "${GREEN}✅ 2GB Swapfile activated successfully.${NC}"
}

# Install Docker & Compose (Skips if already running)
install_docker() {
    if command -v docker &> /dev/null && docker info &> /dev/null; then
        echo -e "${GREEN}✅ Docker is already installed and running: $(docker --version)${NC}"
        return 0
    fi

    echo -e "\n${BLUE}🐳 Installing Docker & Docker Compose plugin...${NC}"
    apt_install ca-certificates curl gnupg lsb-release
    curl -fsSL https://get.docker.com | sh
    systemctl enable --now docker >/dev/null 2>&1
    echo -e "${GREEN}✅ Docker installed successfully.${NC}"
}

# Safe .env variable writer (handles &, |, / and special characters cleanly)
set_env_var() {
    local key="$1"
    local val="$2"
    local env_file="$APP_DIR/.env"

    if [ ! -f "$env_file" ]; then
        touch "$env_file"
    fi

    if command -v python3 >/dev/null 2>&1; then
        ENV_FILE_PATH="$env_file" ENV_KEY_NAME="$key" ENV_KEY_VAL="$val" python3 - <<'PYEOF'
import os
path = os.environ["ENV_FILE_PATH"]
key = os.environ["ENV_KEY_NAME"]
val = os.environ["ENV_KEY_VAL"]
with open(path, "r", encoding="utf-8") as f:
    lines = f.read().splitlines()
out = []
found = False
for line in lines:
    if line.startswith(key + "="):
        out.append(f"{key}={val}")
        found = True
    else:
        out.append(line)
if not found:
    out.append(f"{key}={val}")
with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
PYEOF
    else
        local tmp_file
        tmp_file=$(mktemp)
        grep -v "^${key}=" "$env_file" > "$tmp_file" 2>/dev/null || true
        printf '%s=%s\n' "$key" "$val" >> "$tmp_file"
        mv "$tmp_file" "$env_file"
    fi
}

# Generate a random unused TCP port in 10000..59999
pick_random_port() {
    if command -v python3 >/dev/null 2>&1; then
        python3 - <<'PYEOF'
import secrets, socket
for _ in range(40):
    p = secrets.randbelow(50000) + 10000
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", p))
            print(p)
            raise SystemExit(0)
    except OSError:
        continue
print(18080)
PYEOF
    else
        echo $(( 10000 + (RANDOM % 40000) ))
    fi
}

# Generate a random multi-segment admin login path (e.g. /p-a7k9m2f1/x4q8p1z2)
generate_random_login_path() {
    if command -v python3 >/dev/null 2>&1; then
        python3 -c "import secrets; s1=secrets.token_hex(4); s2=secrets.token_urlsafe(6).replace('_','x').replace('-','z')[:8]; print(f'/p-{s1}/{s2}')"
    else
        echo "/p-$(LC_ALL=C tr -dc 'a-f0-9' < /dev/urandom | head -c 8)/$(LC_ALL=C tr -dc 'a-z0-9' < /dev/urandom | head -c 8)"
    fi
}

# Read active configured port (defaults to 8000)
get_app_port() {
    local p="${SELECTED_PORT:-$(get_env_var PORT)}"
    if [[ "$p" =~ ^[0-9]+$ ]] && [ "$p" -ge 1 ] && [ "$p" -le 65535 ]; then
        echo "$p"
    else
        echo "8000"
    fi
}

# Manage secret admin login path directly in the database (show | default | random | /custom/path)
manage_login_path_cli() {
    ensure_project_files
    local action="${1:-show}"
    local new_val=""
    if [ "$action" = "default" ] || [ "$action" = "reset" ] || [ "$action" = "/login" ] || [ "$action" = "/" ]; then
        new_val=""
    elif [ "$action" = "random" ]; then
        new_val="$(generate_random_login_path)"
    elif [ "$action" != "show" ]; then
        new_val="/$(echo "$action" | sed 's|^/*||;s|/*$||')"
    fi

    local py_bin="python3"
    [ -x "$APP_DIR/venv/bin/python" ] && py_bin="$APP_DIR/venv/bin/python"

    LOGIN_ACTION="$action" LOGIN_VAL="$new_val" "$py_bin" - <<'PYEOF'
import asyncio, os, sys
from sqlalchemy import select
from model.database import async_session, Base, engine
from model.setting import Setting

action = os.environ["LOGIN_ACTION"]
val = os.environ["LOGIN_VAL"]

async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_session() as db:
        row = (await db.execute(select(Setting).where(Setting.key == "admin_login_path"))).scalar_one_or_none()
        if action == "show":
            cur = (row.value if row else "") or ""
            print(cur if cur else "/login (default)")
        else:
            if row:
                row.value = val
            else:
                db.add(Setting(key="admin_login_path", value=val))
            await db.commit()
            print(val if val else "/login (default)")
    await engine.dispose()

asyncio.run(main())
PYEOF
    if [ "$action" != "show" ]; then
        echo -e "${GREEN}✅ Admin login path updated to: ${YELLOW}${BOLD}${new_val:-/login (default)}${NC}"
        echo -e "${BLUE}ℹ️  Restart service if running to flush the 15s cache immediately.${NC}"
    fi
}

# Print & Copy Admin Credentials Box
print_and_copy_credentials() {
    local user="${1:-$(get_env_var ADMIN_USERNAME)}"
    local pass="${2:-$(get_env_var ADMIN_PASSWORD)}"
    user="${user:-admin}"
    pass="${pass:-admin}"

    copy_to_clipboard "$pass" || true

    echo -e "\n${CYAN}==============================================================================${NC}"
    echo -e "${GREEN}${BOLD}                   🔑 ADMIN DASHBOARD CREDENTIALS                             ${NC}"
    echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
    echo -e " Username: ${YELLOW}${BOLD}$user${NC}"
    echo -e " Password: ${YELLOW}${BOLD}$pass${NC}"
    echo -e " Clipboard:${BLUE} $CREDS_COPIED_STATUS${NC}"
    echo -e " Saved in: ${PURPLE}$APP_DIR/.env${NC}"
    echo -e "${CYAN}==============================================================================${NC}"
}

# Run manage_admin.py in the right runtime (Docker, venv, or system python3)
run_manage_admin() {
    ensure_project_files
    cd "$APP_DIR"
    if command -v docker &>/dev/null && [ -n "$(docker compose ps -q payway-api 2>/dev/null)" ]; then
        docker compose exec -T payway-api python3 manage_admin.py "$@"
    elif [ -x "$APP_DIR/venv/bin/python" ]; then
        "$APP_DIR/venv/bin/python" "$APP_DIR/manage_admin.py" "$@"
    else
        python3 "$APP_DIR/manage_admin.py" "$@"
    fi
}

# Generate & reset admin password in DATABASE (and sync .env if matching default admin)
reset_admin_password() {
    ensure_project_files
    local target_user="${1:-}"
    local custom_pass="${2:-}"

    local env_user
    env_user="$(get_env_var ADMIN_USERNAME)"
    env_user="${env_user:-admin}"

    if [ -z "$target_user" ]; then
        if [ -t 0 ] && [ "$AUTO_DEPLOY" != "1" ]; then
            read -p "Admin username to reset [default: $env_user]: " input_u
            target_user="${input_u:-$env_user}"
        else
            target_user="$env_user"
        fi
    fi

    local new_pass="$custom_pass"
    if [ -z "$new_pass" ]; then
        new_pass="$(generate_secure_password 20)"
    fi

    if run_manage_admin reset "$target_user" "$new_pass"; then
        echo -e "${GREEN}✅ Password updated in database for '${target_user}'!${NC}"
    else
        echo -e "${YELLOW}⚠️ Database helper failed — updating .env only.${NC}"
    fi

    # Sync .env when resetting the configured .env admin account
    if [ "$target_user" = "$env_user" ]; then
        local env_file="$APP_DIR/.env"
        if [ ! -f "$env_file" ] && [ -f "$APP_DIR/.env.example" ]; then
            cp "$APP_DIR/.env.example" "$env_file"
        fi
        set_env_var "ADMIN_USERNAME" "$target_user"
        set_env_var "ADMIN_PASSWORD" "$new_pass"
    fi

    GENERATED_ADMIN_USER="$target_user"
    GENERATED_ADMIN_PASS="$new_pass"
    print_and_copy_credentials "$target_user" "$new_pass"
}

# Create a new database admin user from CLI
create_new_admin_cli() {
    ensure_project_files
    local new_user="${1:-}"
    local new_pass="${2:-}"
    local role="${3:-ADMIN}"

    if [ -z "$new_user" ]; then
        read -p "Enter new admin username: " new_user
    fi
    if [ -z "$new_user" ]; then
        echo -e "${RED}❌ Username cannot be empty.${NC}"
        return 1
    fi

    if [ -z "$new_pass" ] && [ -t 0 ] && [ "$AUTO_DEPLOY" != "1" ]; then
        read -p "Enter password [press Enter to auto-generate strong password]: " input_p
        new_pass="${input_p:-}"
    fi
    if [ -z "$new_pass" ]; then
        new_pass="$(generate_secure_password 20)"
    fi

    if run_manage_admin create "$new_user" "$new_pass" --role "$role"; then
        print_and_copy_credentials "$new_user" "$new_pass"
    else
        return 1
    fi
}

# List all database admin users
list_admins_cli() {
    ensure_project_files
    echo -e "\n${CYAN}--- Database Admin Users (admin_user table) ---${NC}"
    run_manage_admin list
    echo ""
}

# Configure Environment Variables (.env)
configure_env() {
    ensure_project_files

    local env_file="$APP_DIR/.env"
    local env_example="$APP_DIR/.env.example"

    if [ ! -f "$env_file" ]; then
        if [ -f "$env_example" ]; then
            cp "$env_example" "$env_file"
        else
            touch "$env_file"
        fi
    fi

    # If .env already exists with a non-default password, keep it
    local cur_pass
    local cur_user
    cur_pass="$(get_env_var ADMIN_PASSWORD)"
    cur_user="$(get_env_var ADMIN_USERNAME)"
    if [ -n "$cur_pass" ] && [ "$cur_pass" != "admin" ] && [ -n "$cur_user" ]; then
        echo -e "${GREEN}✅ Environment (.env) already configured (Admin: ${cur_user}). Keeping existing password.${NC}"
        local keep_port
        keep_port="$(get_app_port)"
        set_env_var "PORT" "$keep_port"
        GENERATED_ADMIN_USER="$cur_user"
        GENERATED_ADMIN_PASS="$cur_pass"
        chmod 600 "$env_file"
        touch "$APP_DIR/aba_automation.db"
        chmod 640 "$APP_DIR/aba_automation.db"
        return 0
    fi

    echo -e "\n${BLUE}⚙️  Configuring Environment (.env)...${NC}"
    local target_port
    target_port="$(get_app_port)"
    set_env_var "PORT" "$target_port"

    local default_gen_user
    local default_gen_pass
    default_gen_user="adm_$(generate_secure_password 8 | tr 'A-Z@#_-' 'a-z0-90' | head -c 8)"
    default_gen_pass="$(generate_secure_password 20)"

    if [ "$AUTO_DEPLOY" = "1" ] || [ ! -t 0 ]; then
        ADMIN_USER="${ADMIN_USERNAME:-$default_gen_user}"
        ADMIN_PASS="${ADMIN_PASSWORD:-$default_gen_pass}"
        echo -e "${GREEN}🔐 Auto-generated random Admin username & strong password.${NC}"
    else
        read -p "Enter Admin Username [press Enter to auto-generate '$default_gen_user']: " input_user
        ADMIN_USER=${input_user:-$default_gen_user}

        read -p "Enter Admin Password [press Enter to auto-generate strong password]: " input_pass
        ADMIN_PASS=${input_pass:-$default_gen_pass}
    fi

    set_env_var "ADMIN_USERNAME" "$ADMIN_USER"
    set_env_var "ADMIN_PASSWORD" "$ADMIN_PASS"
    GENERATED_ADMIN_USER="$ADMIN_USER"
    GENERATED_ADMIN_PASS="$ADMIN_PASS"

    # Generate API_KEY placeholder if still default
    local cur_api_key
    cur_api_key="$(get_env_var API_KEY)"
    if [ -z "$cur_api_key" ] || [ "$cur_api_key" = "your_super_secret_api_key_here" ]; then
        set_env_var "API_KEY" "sk_$(generate_secure_password 28 | tr -d '@#')"
    fi

    # Apply database selection from auto-deploy wizard / --db flag
    if [ -n "$SELECTED_DB_MODE" ]; then
        if [ "$SELECTED_DB_MODE" = "sqlite" ] || [ "$SELECTED_DB_MODE" = "auto" ]; then
            set_env_var "DATABASE_URL" ""
            echo -e "${GREEN}🗄️  Database set to Auto SQLite (${APP_DIR}/aba_automation.db).${NC}"
        elif [ -n "$SELECTED_DB_URL" ]; then
            set_env_var "DATABASE_URL" "$SELECTED_DB_URL"
            echo -e "${GREEN}🗄️  Database configured from custom URL.${NC}"
        fi
    elif [ -n "${DATABASE_URL:-}" ]; then
        set_env_var "DATABASE_URL" "$DATABASE_URL"
        echo -e "${GREEN}🗄️  Database configured from DATABASE_URL environment variable.${NC}"
    fi

    chmod 600 "$env_file"
    touch "$APP_DIR/aba_automation.db"
    chmod 640 "$APP_DIR/aba_automation.db"

    echo -e "${GREEN}✅ Environment configured successfully.${NC}"
    copy_to_clipboard "$ADMIN_PASS" || true
}

# Open a TCP port across UFW, firewalld, and iptables automatically
open_firewall_port() {
    local target_port="${1:-$(get_app_port)}"
    if ! [[ "$target_port" =~ ^[0-9]+$ ]] || [ "$target_port" -lt 1 ] || [ "$target_port" -gt 65535 ]; then
        echo -e "${RED}❌ Invalid port number: ${target_port}${NC}"
        return 1
    fi

    local opened_any=0

    # 1. UFW (Ubuntu / Debian)
    if command -v ufw >/dev/null 2>&1; then
        echo -e "${BLUE}🛡️  Opening port ${BOLD}${target_port}/tcp${NC}${BLUE} in UFW firewall...${NC}"
        ufw allow 22/tcp comment 'SSH' >/dev/null 2>&1 || true
        ufw allow 80/tcp comment 'HTTP' >/dev/null 2>&1 || true
        ufw allow 443/tcp comment 'HTTPS' >/dev/null 2>&1 || true
        ufw allow "${target_port}/tcp" comment 'KHQR PAY API' >/dev/null 2>&1 || true
        ufw allow "${target_port}/tcp" >/dev/null 2>&1 || true
        if ! ufw status 2>/dev/null | grep -qi "Status: active"; then
            ufw --force enable >/dev/null 2>&1 || true
        fi
        ufw reload >/dev/null 2>&1 || true
        if ufw status 2>/dev/null | grep -qE "(^|[[:space:]])${target_port}(/tcp)?[[:space:]]+ALLOW"; then
            echo -e "${GREEN}✅ UFW firewall opened: ${BOLD}${target_port}/tcp${NC}"
            opened_any=1
        fi
    fi

    # 2. firewalld (CentOS / Rocky / AlmaLinux / Fedora)
    if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
        echo -e "${BLUE}🛡️  Opening port ${BOLD}${target_port}/tcp${NC}${BLUE} in firewalld...${NC}"
        firewall-cmd --permanent --add-port=80/tcp >/dev/null 2>&1 || true
        firewall-cmd --permanent --add-port=443/tcp >/dev/null 2>&1 || true
        firewall-cmd --permanent --add-port="${target_port}/tcp" >/dev/null 2>&1 || true
        firewall-cmd --reload >/dev/null 2>&1 || true
        echo -e "${GREEN}✅ firewalld opened: ${BOLD}${target_port}/tcp${NC}"
        opened_any=1
    fi

    # 3. iptables fallback (if neither UFW nor firewalld opened the port)
    if [ "$opened_any" -eq 0 ] && command -v iptables >/dev/null 2>&1; then
        echo -e "${BLUE}🛡️  Opening port ${BOLD}${target_port}/tcp${NC}${BLUE} in iptables...${NC}"
        if ! iptables -C INPUT -p tcp --dport "$target_port" -j ACCEPT >/dev/null 2>&1; then
            iptables -I INPUT -p tcp --dport "$target_port" -j ACCEPT >/dev/null 2>&1 || true
        fi
        if command -v netfilter-persistent >/dev/null 2>&1; then
            netfilter-persistent save >/dev/null 2>&1 || true
        elif command -v iptables-save >/dev/null 2>&1 && [ -d /etc/iptables ]; then
            iptables-save > /etc/iptables/rules.v4 2>/dev/null || true
        fi
        echo -e "${GREEN}✅ iptables rule added: ${BOLD}${target_port}/tcp${NC}"
        opened_any=1
    fi

    if [ "$opened_any" -eq 0 ]; then
        echo -e "${YELLOW}⚠️ No active host firewall tool found (ufw/firewalld/iptables).${NC}"
    fi
    echo -e "${CYAN}ℹ️  Cloud VPS note (DigitalOcean/AWS/GCP/Oracle): also allow TCP ${target_port} in your Cloud Firewall / Security Group if blocked externally.${NC}"
}

# Configure Firewall for the active app port
configure_firewall() {
    local app_port
    app_port="$(get_app_port)"
    open_firewall_port "$app_port"
}

# Switch active host port (number or 'random'), open firewall, update service, and verify
set_host_port_cli() {
    check_root
    ensure_project_files
    local requested="${1:-}"
    if [ -z "$requested" ]; then
        echo -e "Current PORT: ${YELLOW}$(get_app_port)${NC}"
        echo -e "Usage: ${CYAN}sudo khqr port <1-65535|random>${NC}"
        return 0
    fi

    local old_port
    old_port="$(get_app_port)"
    local new_port="$requested"
    if [ "$requested" = "random" ]; then
        new_port="$(pick_random_port)"
    fi
    if ! [[ "$new_port" =~ ^[0-9]+$ ]] || [ "$new_port" -lt 1 ] || [ "$new_port" -gt 65535 ]; then
        echo -e "${RED}❌ Invalid port: ${new_port}${NC}"
        return 1
    fi

    SELECTED_PORT="$new_port"
    set_env_var "PORT" "$new_port"
    echo -e "${GREEN}✅ Updated PORT in .env: ${old_port} → ${BOLD}${new_port}${NC}"

    # Auto-open new port in firewall (UFW / firewalld / iptables)
    open_firewall_port "$new_port"

    # Restart/update active service on new port
    cd "$APP_DIR"
    if command -v docker >/dev/null 2>&1 && [ -f "$APP_DIR/docker-compose.yml" ] && [ -n "$(docker compose ps -a -q payway-api 2>/dev/null)" ]; then
        echo -e "${BLUE}🐳 Recreating Docker container on port ${new_port}...${NC}"
        docker compose up -d --force-recreate
    elif [ -f "/etc/systemd/system/aba-payway.service" ]; then
        echo -e "${BLUE}⚙️  Updating Systemd service ExecStart to port ${new_port}...${NC}"
        sed -i -E "s/--port [0-9]+/--port ${new_port}/g" /etc/systemd/system/aba-payway.service
        systemctl daemon-reload
        systemctl restart aba-payway
    fi

    sleep 2
    if curl -s --max-time 4 "http://127.0.0.1:${new_port}/status" >/dev/null 2>&1; then
        echo -e "${GREEN}✅ Service responding on port ${new_port}!${NC}"
    else
        echo -e "${YELLOW}⚠️ Service did not respond on 127.0.0.1:${new_port}/status yet. Check logs: sudo khqr 8${NC}"
    fi
    print_deployment_info "Port Updated (${new_port})"
}

# Install global 'khqr' CLI command (/usr/local/bin, /opt/homebrew/bin, or ~/.local/bin)
install_khqr_cli() {
    local target=""
    if [ "$EUID" -eq 0 ] || [ -w "/usr/local/bin" ]; then
        target="/usr/local/bin/khqr"
    elif [ -d "/opt/homebrew/bin" ] && [ -w "/opt/homebrew/bin" ]; then
        target="/opt/homebrew/bin/khqr"
    elif [ -d "$HOME/.local/bin" ] && [ -w "$HOME/.local/bin" ]; then
        target="$HOME/.local/bin/khqr"
    else
        echo -e "${YELLOW}⚠️ Need root to install /usr/local/bin/khqr. Run: ${CYAN}sudo bash host.sh install${NC}"
        return 1
    fi

    mkdir -p "$(dirname "$target")"
    if [ -f "$APP_DIR/khqr" ]; then
        chmod +x "$APP_DIR/khqr"
    fi
    chmod +x "$APP_DIR/host.sh"

    cat > "$target" <<EOF
#!/usr/bin/env bash
# Global KHQR PayWay CLI Launcher
HOST_SCRIPT="$APP_DIR/host.sh"
if [ ! -f "\$HOST_SCRIPT" ]; then
    HOST_SCRIPT="/opt/aba-payway/host.sh"
fi
if [ ! -f "\$HOST_SCRIPT" ]; then
    echo "Error: host.sh not found at $APP_DIR or /opt/aba-payway"
    exit 1
fi
exec bash "\$HOST_SCRIPT" "\$@"
EOF
    chmod +x "$target"
    echo -e "${GREEN}✅ Installed global CLI command: ${BOLD}khqr${NC} (${target})"
    echo -e "   Try: ${CYAN}khqr${NC} (menu), ${CYAN}khqr 10${NC} (status), ${CYAN}khqr 11${NC} (gen password), ${CYAN}khqr help${NC}"
}

# Read the real active admin login path from database (fallback: SELECTED_LOGIN_PATH or /login)
get_active_login_path() {
    if [ -n "$SELECTED_LOGIN_PATH" ]; then
        echo "$SELECTED_LOGIN_PATH"
        return 0
    fi
    local db_val=""
    local py_code='
import asyncio
from sqlalchemy import select
from model.database import async_session, engine
from model.setting import Setting
async def main():
    try:
        async with async_session() as db:
            row = (await db.execute(select(Setting).where(Setting.key == "admin_login_path"))).scalar_one_or_none()
            print((row.value or "").strip() if row else "")
    finally:
        await engine.dispose()
asyncio.run(main())
'
    if command -v docker >/dev/null 2>&1 && [ -n "$(docker compose ps -q payway-api 2>/dev/null)" ]; then
        db_val="$(cd "$APP_DIR" && docker compose exec -T payway-api python3 -c "$py_code" 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
    elif [ -x "$APP_DIR/venv/bin/python" ]; then
        db_val="$(cd "$APP_DIR" && "$APP_DIR/venv/bin/python" -c "$py_code" 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
    elif command -v python3 >/dev/null 2>&1; then
        db_val="$(cd "$APP_DIR" && python3 -c "$py_code" 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
    fi
    if [ -n "$db_val" ]; then
        echo "$db_val"
    else
        echo "/login"
    fi
}

# Print Deployment Complete Info
print_deployment_info() {
    local deploy_type="$1"
    local ip=$(curl -s --max-time 4 ifconfig.me 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo 'YOUR_VPS_IP')
    local admin_user="${GENERATED_ADMIN_USER:-$(get_env_var ADMIN_USERNAME)}"
    local admin_pass="${GENERATED_ADMIN_PASS:-$(get_env_var ADMIN_PASSWORD)}"
    admin_user="${admin_user:-admin}"
    admin_pass="${admin_pass:-admin}"

    local db_display
    db_display="$(get_env_var DATABASE_URL)"
    if [ -z "$db_display" ]; then
        db_display="SQLite (Auto: aba_automation.db)"
    fi
    copy_to_clipboard "$admin_pass" || true

    local app_port
    app_port="$(get_app_port)"
    local lp_display
    lp_display="$(get_active_login_path)"
    echo -e "\n${CYAN}==============================================================================${NC}"
    echo -e "${GREEN}${BOLD}                   🔑 KHQR PAY DEPLOYMENT READY                               ${NC}"
    echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
    echo -e " 👑 Admin UI (v1): ${YELLOW}http://$ip:${app_port}${lp_display}${NC}"
    echo -e " 🌐 API Base URL:  ${YELLOW}http://$ip:${app_port}${NC}"
    echo -e " 📚 Swagger Docs:  ${YELLOW}http://$ip:${app_port}/docs${NC}"
    echo -e " 🩺 Health Check:  ${YELLOW}http://$ip:${app_port}/status${NC}"
    echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
    echo -e " 👤 Admin User:    ${GREEN}${BOLD}$admin_user${NC}"
    echo -e " 🔑 Admin Pass:    ${GREEN}${BOLD}$admin_pass${NC}"
    echo -e " 🗄️  Database:      ${BLUE}${db_display}${NC}"
    echo -e " 🔌 Host Port:     ${BLUE}${app_port}${NC}"
    echo -e " 🔐 Login Path:    ${BLUE}${lp_display}${NC}"
    echo -e " 📋 Clipboard:     ${BLUE}$CREDS_COPIED_STATUS${NC}"
    echo -e " ⚡ Quick CLI:     ${CYAN}khqr${NC} | ${CYAN}khqr login-path${NC} | ${CYAN}khqr 8${NC} (logs) | ${CYAN}khqr 10${NC} (status) | ${CYAN}khqr 17${NC} (uninstall)"
    echo -e "${CYAN}==============================================================================${NC}"
}

# ==============================================================================
# DEPLOYMENT OPTION 1: DOCKER & DOCKER COMPOSE
# ==============================================================================
deploy_docker_mode() {
    echo -e "\n${PURPLE}${BOLD}==============================================================================${NC}"
    echo -e "${GREEN}${BOLD}     🐳 STARTING DEPLOYMENT: DOCKER & DOCKER COMPOSE MODE                     ${NC}"
    echo -e "${PURPLE}${BOLD}==============================================================================${NC}"

    check_root
    ensure_project_files
    check_install_git
    check_install_python
    setup_swap
    install_docker
    configure_env
    configure_firewall

    # Stop native systemd service if running to prevent port 8000 conflict
    if systemctl is-active --quiet aba-payway 2>/dev/null; then
        echo -e "${YELLOW}Stopping conflicting Systemd service (aba-payway)...${NC}"
        systemctl stop aba-payway || true
        systemctl disable aba-payway || true
    fi

    echo -e "\n${BLUE}🚀 Building and Starting Docker Container...${NC}"
    cd "$APP_DIR"
    docker compose down --remove-orphans >/dev/null 2>&1 || true
    docker compose up -d --build

    echo -e "\n${GREEN}Checking Docker container status...${NC}"
    sleep 3
    docker compose ps
    install_khqr_cli >/dev/null 2>&1 || true

    print_deployment_info "Docker Container"
}

# ==============================================================================
# DEPLOYMENT OPTION 2: REAL / NATIVE ON VPS (SYSTEMD + PYTHON VENV)
# ==============================================================================
deploy_native_mode() {
    echo -e "\n${PURPLE}${BOLD}==============================================================================${NC}"
    echo -e "${GREEN}${BOLD}     🖥️  STARTING DEPLOYMENT: REAL ON VPS (NATIVE HOST + SYSTEMD)             ${NC}"
    echo -e "${PURPLE}${BOLD}==============================================================================${NC}"

    check_root
    ensure_project_files
    check_install_git
    setup_swap
    check_install_python
    configure_env
    configure_firewall

    # Stop docker container if running to prevent port 8000 conflict
    if command -v docker &>/dev/null; then
        cd "$APP_DIR"
        docker compose down >/dev/null 2>&1 || true
    fi

    cd "$APP_DIR"
    echo -e "\n${BLUE}📦 Setting up Python Virtual Environment (venv)...${NC}"
    if [ ! -d "$APP_DIR/venv" ]; then
        python3 -m venv "$APP_DIR/venv"
    fi

    source "$APP_DIR/venv/bin/activate"
    echo -e "${BLUE}📥 Installing Python requirements from $APP_DIR/requirements.txt...${NC}"
    pip install --upgrade pip >/dev/null 2>&1 || true
    pip install -r "$APP_DIR/requirements.txt"

    # Install system libraries for Chromium in Linux (compatible with Ubuntu 20/22/24/26)
    echo -e "${BLUE}📦 Ensuring Chromium system libraries and browser are installed...${NC}"
    apt_install curl ca-certificates fonts-liberation fonts-noto-color-emoji \
        libnss3 libnspr4 libcups2t64 libdrm2 libxkbcommon0 \
        libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 libcairo2 \
        libasound2t64 libxshmfence1 libfontconfig1 libx11-xcb1 libxcb-dri3-0 2>/dev/null || true

    # Install Google Chrome or Chromium directly if missing
    if ! command -v google-chrome &>/dev/null && ! command -v chromium &>/dev/null && ! command -v chromium-browser &>/dev/null; then
        echo -e "${BLUE}🌐 Installing Chrome/Chromium browser package...${NC}"
        apt_install wget ca-certificates gnupg 2>/dev/null || true
        wget -q -O - https://dl-ssl.google.com/linux/linux_signing_key.pub | gpg --dearmor -o /etc/apt/trusted.gpg.d/google-chrome.gpg 2>/dev/null || true
        echo "deb [arch=amd64] http://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list 2>/dev/null || true
        apt-get update -y -q >/dev/null 2>&1 || true
        apt_install google-chrome-stable 2>/dev/null || apt_install chromium-browser 2>/dev/null || apt_install chromium 2>/dev/null || true
    fi

    # Install Playwright Chromium browser
    echo -e "${BLUE}🎭 Installing Playwright Chromium...${NC}"
    playwright install chromium 2>/dev/null || {
        python3 -m playwright install chromium 2>/dev/null || true
    }
    echo -e "${GREEN}✅ Browser engine configured successfully!${NC}"

    echo -e "\n${BLUE}⚙️  Configuring Systemd Service (/etc/systemd/system/aba-payway.service)...${NC}"
    SERVICE_FILE="/etc/systemd/system/aba-payway.service"
    local app_port
    app_port="$(get_app_port)"
    ExecStart_cmd="$APP_DIR/venv/bin/uvicorn main:app --host 0.0.0.0 --port ${app_port} --workers 1"
    cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=KHQR PAY Web-Automation Engine
After=network.target

[Service]
User=root
WorkingDirectory=$APP_DIR
Environment="PATH=$APP_DIR/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Environment="PYTHONUNBUFFERED=1"
ExecStart=$ExecStart_cmd
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable --now aba-payway >/dev/null 2>&1
    echo -e "${GREEN}✅ Systemd service installed and started!${NC}"
    sleep 2
    systemctl status aba-payway --no-pager
    install_khqr_cli >/dev/null 2>&1 || true

    print_deployment_info "Native Host (Systemd)"
}

# Setup Nginx Reverse Proxy with SSL (Certbot)
setup_nginx_ssl() {
    echo -e "\n${BLUE}🌐 Setup Nginx Reverse Proxy + Free SSL (Let's Encrypt)...${NC}"
    read -p "Enter your domain name (e.g., api.yourdomain.com): " DOMAIN_NAME
    if [ -z "$DOMAIN_NAME" ]; then
        echo -e "${RED}❌ Domain name cannot be empty.${NC}"
        return
    fi

    echo -e "${BLUE}📦 Installing Nginx and Certbot...${NC}"
    apt_install nginx certbot python3-certbot-nginx

    local app_port
    app_port="$(get_app_port)"
    NGINX_CONF="/etc/nginx/sites-available/aba-payway.conf"
    cat > "$NGINX_CONF" <<EOF
server {
    listen 80;
    server_name $DOMAIN_NAME;

    client_max_body_size 50M;
    server_tokens off;
    location ~ /\.(env|git|htaccess|htpasswd) { deny all; return 404; }
    location ~* \.(db|sqlite|sqlite3|db-wal|db-shm|sql|bak|py|sh|ini|log)\$ { deny all; return 404; }

    location / {
        proxy_pass http://127.0.0.1:${app_port};
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_cache_bypass \$http_upgrade;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 180s;
    }
}
EOF

    ln -sf "$NGINX_CONF" /etc/nginx/sites-enabled/aba-payway.conf
    nginx -t
    systemctl reload nginx

    echo -e "\n${BLUE}🔒 Obtaining Let's Encrypt SSL Certificate...${NC}"
    certbot --nginx -d "$DOMAIN_NAME" --non-interactive --agree-tos --register-unsafely-without-email || certbot --nginx -d "$DOMAIN_NAME"

    echo -e "\n${GREEN}✅ HTTPS configured successfully!${NC}"
    echo -e " Your API is now live at: ${YELLOW}https://$DOMAIN_NAME/docs${NC}"
}

# Update Source Code from Git & Reload Service
update_source_code() {
    check_root
    ensure_project_files
    check_install_git
    cd "$APP_DIR"

    echo -e "\n${PURPLE}${BOLD}==============================================================================${NC}"
    echo -e "${GREEN}${BOLD}     📥 UPDATING SOURCE CODE FROM GIT REPOSITORY                              ${NC}"
    echo -e "${PURPLE}${BOLD}==============================================================================${NC}"
    echo -e "${BLUE}📡 Pulling latest changes from Git...${NC}"

    if ! git pull; then
        echo -e "\n${RED}❌ Git pull failed.${NC}"
        echo -e "   If you need authentication, please run: ${YELLOW}sudo bash host.sh --token <YOUR_TOKEN>${NC}"
        return 1
    fi

    echo -e "${GREEN}✅ Latest code pulled successfully.${NC}"

    # Auto-detect whether to rebuild Docker or reload Systemd (and always sync firewall + port!)
    local app_port
    app_port="$(get_app_port)"
    configure_firewall

    if command -v docker &>/dev/null && [ "$(docker compose ps -q payway-api 2>/dev/null)" ]; then
        echo -e "${BLUE}🐳 Rebuilding Docker container with latest changes (port ${app_port})...${NC}"
        docker compose down --remove-orphans >/dev/null 2>&1 || true
        docker compose up -d --build
        echo -e "${GREEN}✅ Docker container updated and restarted!${NC}"
        docker compose ps
    elif systemctl is-active --quiet aba-payway 2>/dev/null; then
        echo -e "${BLUE}🐍 Updating Python dependencies, syncing port ${app_port}, and restarting Systemd service...${NC}"
        if [ -f "/etc/systemd/system/aba-payway.service" ]; then
            sed -i -E "s/--port [0-9]+/--port ${app_port}/g" /etc/systemd/system/aba-payway.service
            systemctl daemon-reload
        fi
        source "$APP_DIR/venv/bin/activate"
        pip install -r "$APP_DIR/requirements.txt"
        playwright install chromium 2>/dev/null || true
        systemctl restart aba-payway
        echo -e "${GREEN}✅ Systemd service updated and restarted!${NC}"
        sleep 2
        systemctl status aba-payway --no-pager
    else
        echo -e "${YELLOW}ℹ️ Code updated. Start your service with Option 1 (Docker) or Option 2 (Real on VPS).${NC}"
    fi
    install_khqr_cli >/dev/null 2>&1 || true

    print_deployment_info "Updated & Running"
}

# Database Configuration Assistant
configure_database() {
    check_root
    ensure_project_files
    while true; do
        print_banner
        echo -e "${PURPLE}${BOLD}--- 🗄️  Database Configuration Manager ---${NC}"
        local current_db=$(grep "^DATABASE_URL=" "$APP_DIR/.env" 2>/dev/null | cut -d '=' -f2- || true)
        if [ -z "$current_db" ]; then
            current_db="SQLite (Default: aba_automation.db)"
        fi
        echo -e " Current Database: ${YELLOW}$current_db${NC}"
        echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
        echo -e " ${GREEN}1)${NC} 📄 SQLite (Default local file: aba_automation.db)"
        echo -e " ${GREEN}2)${NC} 🐘 PostgreSQL / Supabase / Neon (postgresql+asyncpg://...)"
        echo -e " ${GREEN}3)${NC} 🐬 MySQL / MariaDB (mysql+aiomysql://...)"
        echo -e " ${GREEN}4)${NC} ✏️  Custom Connection String"
        echo -e " ${RED}0)${NC} 🔙 Back to Main Menu"
        echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
        read -p "Select database type [0-4]: " db_choice

        case $db_choice in
            1)
                set_env_var "DATABASE_URL" ""
                touch "$APP_DIR/aba_automation.db"
                chmod 666 "$APP_DIR/aba_automation.db"
                echo -e "${GREEN}✅ Database set to default SQLite.${NC}"
                ;;
            2)
                echo -e "\n${BLUE}🐘 Configure PostgreSQL Connection:${NC}"
                echo -e " Format: ${CYAN}postgresql+asyncpg://user:password@host:port/dbname${NC}"
                echo -e " Example: ${YELLOW}postgresql+asyncpg://postgres:pass@db.xxxx.supabase.co:5432/postgres${NC}"
                read -p "Enter PostgreSQL DATABASE_URL: " pg_url
                if [ -n "$pg_url" ]; then
                    set_env_var "DATABASE_URL" "$pg_url"
                    echo -e "${GREEN}✅ PostgreSQL configured in .env!${NC}"
                fi
                ;;
            3)
                echo -e "\n${BLUE}🐬 Configure MySQL Connection:${NC}"
                echo -e " Format: ${CYAN}mysql+aiomysql://user:password@host:port/dbname${NC}"
                echo -e " Example: ${YELLOW}mysql+aiomysql://user:pass@localhost:3306/aba_payway${NC}"
                read -p "Enter MySQL DATABASE_URL: " mysql_url
                if [ -n "$mysql_url" ]; then
                    set_env_var "DATABASE_URL" "$mysql_url"
                    echo -e "${GREEN}✅ MySQL configured in .env!${NC}"
                fi
                ;;
            4)
                read -p "Enter full SQLAlchemy async DATABASE_URL: " custom_url
                if [ -n "$custom_url" ]; then
                    set_env_var "DATABASE_URL" "$custom_url"
                    echo -e "${GREEN}✅ DATABASE_URL updated!${NC}"
                fi
                ;;
            0)
                break
                ;;
            *)
                echo -e "${RED}❌ Invalid option.${NC}"
                sleep 1
                continue
                ;;
        esac

        read -p "Restart service now to connect to new database? [Y/n]: " restart_now
        restart_now=${restart_now:-Y}
        if [[ "$restart_now" =~ ^[Yy]$ ]]; then
            if command -v docker &>/dev/null && [ "$(docker compose ps -q payway-api 2>/dev/null)" ]; then
                docker compose restart
            elif systemctl is-active --quiet aba-payway 2>/dev/null; then
                systemctl restart aba-payway
            fi
            echo -e "${GREEN}✅ Service restarted with new database connection!${NC}"
        fi
        read -p "Press Enter to continue..."
        break
    done
}

# Shared Service Control & Inspection Actions (used by both menu and CLI)
start_service() {
    check_root
    ensure_project_files
    cd "$APP_DIR"
    if [ -f "$APP_DIR/docker-compose.yml" ] && command -v docker &>/dev/null && [ -n "$(docker compose ps -a -q payway-api 2>/dev/null)" ]; then
        echo -e "${BLUE}🐳 Starting Docker container...${NC}"
        docker compose up -d
        echo -e "${GREEN}✅ Docker container started.${NC}"
    elif [ -f "/etc/systemd/system/aba-payway.service" ]; then
        echo -e "${BLUE}🔄 Starting Systemd service...${NC}"
        systemctl start aba-payway
        echo -e "${GREEN}✅ Systemd service started.${NC}"
    else
        echo -e "${YELLOW}No deployed service found. Run: ${CYAN}sudo khqr 1${NC} (Docker) or ${CYAN}sudo khqr 2${NC} (Native)."
    fi
}

restart_service() {
    check_root
    ensure_project_files
    cd "$APP_DIR"
    if command -v docker &>/dev/null && [ -n "$(docker compose ps -q payway-api 2>/dev/null)" ]; then
        echo -e "${BLUE}Restarting Docker container...${NC}"
        docker compose restart
        echo -e "${GREEN}✅ Docker container restarted.${NC}"
    elif systemctl is-active --quiet aba-payway 2>/dev/null; then
        echo -e "${BLUE}Restarting Systemd service...${NC}"
        systemctl restart aba-payway
        echo -e "${GREEN}✅ Systemd service restarted.${NC}"
    else
        echo -e "${YELLOW}No active service found to restart.${NC}"
    fi
}

stop_service() {
    check_root
    ensure_project_files
    cd "$APP_DIR"
    if command -v docker &>/dev/null; then
        docker compose down 2>/dev/null || true
    fi
    if systemctl is-active --quiet aba-payway 2>/dev/null; then
        systemctl stop aba-payway 2>/dev/null || true
    fi
    echo -e "${YELLOW}⏹️ All services stopped.${NC}"
}

view_logs() {
    ensure_project_files
    cd "$APP_DIR"
    if command -v docker &>/dev/null && [ -n "$(docker compose ps -q payway-api 2>/dev/null)" ]; then
        echo -e "${BLUE}Viewing Docker logs (Press Ctrl+C to exit)...${NC}"
        docker compose logs -f --tail=100
    elif systemctl is-active --quiet aba-payway 2>/dev/null; then
        echo -e "${BLUE}Viewing Systemd logs (Press Ctrl+C to exit)...${NC}"
        journalctl -u aba-payway -f
    else
        echo -e "${RED}❌ No active service found.${NC}"
    fi
}

check_health() {
    ensure_project_files
    echo -e "\n${BLUE}🩺 System Health & Status Check:${NC}"
    echo -e "${CYAN}--- Installed Packages ---${NC}"
    command -v git &>/dev/null && echo -e " Git:    ${GREEN}$(git --version)${NC}" || echo -e " Git:    ${RED}Not installed${NC}"
    command -v python3 &>/dev/null && echo -e " Python: ${GREEN}$(python3 --version)${NC}" || echo -e " Python: ${RED}Not installed${NC}"
    command -v docker &>/dev/null && echo -e " Docker: ${GREEN}$(docker --version)${NC}" || echo -e " Docker: ${RED}Not installed${NC}"
    command -v khqr &>/dev/null && echo -e " CLI:    ${GREEN}$(command -v khqr)${NC}" || echo -e " CLI:    ${YELLOW}Not globally installed (run: sudo bash host.sh install)${NC}"

    echo -e "\n${CYAN}--- Service Status ---${NC}"
    cd "$APP_DIR"
    if command -v docker &>/dev/null && [ -n "$(docker compose ps -q payway-api 2>/dev/null)" ]; then
        echo -e " Docker Mode:  ${GREEN}Active / Running${NC}"
        docker compose ps
    else
        echo -e " Docker Mode:  ${YELLOW}Not running${NC}"
    fi

    if systemctl is-active --quiet aba-payway 2>/dev/null; then
        echo -e " Systemd Mode: ${GREEN}Active / Running${NC}"
        systemctl status aba-payway --no-pager
    else
        echo -e " Systemd Mode: ${YELLOW}Not active${NC}"
    fi

    echo -e "\n${CYAN}--- Memory & Swap ---${NC}"
    if command -v free &>/dev/null; then
        free -h
    else
        echo " (free command not available on this OS)"
    fi

    echo -e "\n${CYAN}--- API Health Check (/status on port $(get_app_port)) ---${NC}"
    local app_port lp_display
    app_port="$(get_app_port)"
    lp_display="$(get_active_login_path)"
    echo -e " Active Login Path: ${YELLOW}${lp_display}${NC}"
    curl -s --max-time 3 "http://127.0.0.1:${app_port}/status" || curl -s --max-time 3 http://127.0.0.1:8000/status || curl -s --max-time 3 http://127.0.0.1:8001/status || echo -e "${RED}API not responding on port ${app_port}, 8000, or 8001${NC}"
    echo ""
}

show_credentials_info() {
    ensure_project_files
    local ip app_port lp_display
    ip=$(curl -s --max-time 4 ifconfig.me 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo '127.0.0.1')
    app_port="$(get_app_port)"
    lp_display="$(get_active_login_path)"
    local u p
    u="$(get_env_var ADMIN_USERNAME)"
    p="$(get_env_var ADMIN_PASSWORD)"
    print_and_copy_credentials "${u:-admin}" "${p:-admin}"
    echo -e " 👑 Admin UI (v1): ${YELLOW}http://$ip:${app_port}${lp_display}${NC}"
    echo -e " 📚 Swagger Docs:  ${YELLOW}http://$ip:${app_port}/docs${NC}"
    echo -e " 🩺 Health Check:  ${YELLOW}http://$ip:${app_port}/status${NC}"
    echo -e " 🔐 Login Path:    ${BLUE}${lp_display}${NC} (reset: ${CYAN}sudo khqr login-path default${NC})"
    echo ""
}

# Auto-Deploy Wizard (supports selecting Docker vs Native + Auto DB vs Custom DB)
deploy_auto_wizard() {
    local forced_mode="${1:-}"
    local db_arg="${2:-}"

    check_root
    AUTO_DEPLOY=1

    # Always auto-install Git & Python first
    echo -e "\n${CYAN}==============================================================================${NC}"
    echo -e "${GREEN}${BOLD}        ⚡ KHQR PAY AUTO-DEPLOY & SETUP WIZARD                                ${NC}"
    echo -e "${CYAN}==============================================================================${NC}"
    check_install_git
    check_install_python
    ensure_project_files

    # Step 1: Choose deployment mode (Docker vs Native)
    local mode="$forced_mode"
    if [ -z "$mode" ]; then
        if [ "$AUTO_ASSUME_YES" = "1" ] || [ ! -t 0 ]; then
            mode="docker"
            echo -e "${BLUE}ℹ️  Non-interactive mode: defaulting to Docker deployment.${NC}"
        else
            echo -e "\n${PURPLE}${BOLD}Step 1/2 — Select Deployment Mode:${NC}"
            echo -e " ${GREEN}1)${NC} 🐳 Docker & Docker Compose ${YELLOW}(Recommended)${NC}"
            echo -e " ${GREEN}2)${NC} 🖥️  Native on VPS (Python venv + Systemd)"
            read -p "Choose deployment mode [1-2, default: 1]: " m_choice
            case "${m_choice:-1}" in
                2|native|vps) mode="native" ;;
                *) mode="docker" ;;
            esac
        fi
    fi

    # Step 2: Choose database (Auto SQLite vs Custom PostgreSQL / MySQL / URL)
    if [ -n "$db_arg" ]; then
        if [ "$db_arg" = "auto" ] || [ "$db_arg" = "sqlite" ]; then
            SELECTED_DB_MODE="auto"
            SELECTED_DB_URL=""
        else
            SELECTED_DB_MODE="custom"
            SELECTED_DB_URL="$db_arg"
        fi
    elif [ -n "${DATABASE_URL:-}" ]; then
        SELECTED_DB_MODE="custom"
        SELECTED_DB_URL="$DATABASE_URL"
    elif [ "$AUTO_ASSUME_YES" = "1" ] || [ ! -t 0 ]; then
        SELECTED_DB_MODE="auto"
        SELECTED_DB_URL=""
        echo -e "${BLUE}ℹ️  Non-interactive mode: using Auto Database (SQLite).${NC}"
    else
        echo -e "\n${PURPLE}${BOLD}Step 2/2 — Select Database Configuration:${NC}"
        echo -e " ${GREEN}1)${NC} 📄 Auto Database — SQLite (aba_automation.db) ${YELLOW}(Zero Config)${NC}"
        echo -e " ${GREEN}2)${NC} 🐘 PostgreSQL / Supabase / Neon (postgresql+asyncpg://...)"
        echo -e " ${GREEN}3)${NC} 🐬 MySQL / MariaDB (mysql+aiomysql://...)"
        echo -e " ${GREEN}4)${NC} ✏️  Custom SQLAlchemy DATABASE_URL"
        read -p "Choose database option [1-4, default: 1]: " db_choice
        case "${db_choice:-1}" in
            2)
                echo -e "${CYAN}Example: postgresql+asyncpg://postgres:pass@host:5432/postgres${NC}"
                read -p "Enter PostgreSQL DATABASE_URL: " SELECTED_DB_URL
                if [ -n "$SELECTED_DB_URL" ]; then
                    SELECTED_DB_MODE="custom"
                else
                    SELECTED_DB_MODE="auto"
                    echo -e "${YELLOW}Empty URL — falling back to Auto SQLite database.${NC}"
                fi
                ;;
            3)
                echo -e "${CYAN}Example: mysql+aiomysql://user:pass@localhost:3306/khqr_pay${NC}"
                read -p "Enter MySQL DATABASE_URL: " SELECTED_DB_URL
                if [ -n "$SELECTED_DB_URL" ]; then
                    SELECTED_DB_MODE="custom"
                else
                    SELECTED_DB_MODE="auto"
                    echo -e "${YELLOW}Empty URL — falling back to Auto SQLite database.${NC}"
                fi
                ;;
            4)
                read -p "Enter custom async DATABASE_URL: " SELECTED_DB_URL
                if [ -n "$SELECTED_DB_URL" ]; then
                    SELECTED_DB_MODE="custom"
                else
                    SELECTED_DB_MODE="auto"
                    echo -e "${YELLOW}Empty URL — falling back to Auto SQLite database.${NC}"
                fi
                ;;
            *)
                SELECTED_DB_MODE="auto"
                SELECTED_DB_URL=""
                ;;
        esac
    fi

    # If .env already exists and user explicitly picked a database, persist it cleanly
    if [ -n "$SELECTED_DB_MODE" ]; then
        if [ ! -f "$APP_DIR/.env" ]; then
            if [ -f "$APP_DIR/.env.example" ]; then
                cp "$APP_DIR/.env.example" "$APP_DIR/.env"
            else
                touch "$APP_DIR/.env"
            fi
        fi
        if [ "$SELECTED_DB_MODE" = "auto" ]; then
            set_env_var "DATABASE_URL" ""
        elif [ -n "$SELECTED_DB_URL" ]; then
            set_env_var "DATABASE_URL" "$SELECTED_DB_URL"
        fi
    fi

    # Step 3: Choose Host Port (default 8000, custom, or auto-random free port)
    if [ -n "$FLAG_PORT" ]; then
        if [ "$FLAG_PORT" = "random" ]; then
            SELECTED_PORT="$(pick_random_port)"
            echo -e "${GREEN}🔌 Auto-selected random free port: ${BOLD}${SELECTED_PORT}${NC}"
        else
            SELECTED_PORT="$FLAG_PORT"
        fi
    elif [ "$AUTO_ASSUME_YES" = "1" ] || [ ! -t 0 ]; then
        SELECTED_PORT="$(get_app_port)"
    else
        echo -e "\n${PURPLE}${BOLD}Step 3/4 — Select Host Port:${NC}"
        echo -e " ${GREEN}1)${NC} Default Port (8000)"
        echo -e " ${GREEN}2)${NC} Auto-Random Free Port ${YELLOW}(Recommended for security)${NC}"
        echo -e " ${GREEN}3)${NC} Custom Port"
        read -p "Choose port option [1-3, default: 1]: " p_choice
        case "${p_choice:-1}" in
            2)
                SELECTED_PORT="$(pick_random_port)"
                echo -e "${GREEN}🔌 Selected random free port: ${BOLD}${SELECTED_PORT}${NC}"
                ;;
            3)
                read -p "Enter custom port (1-65535): " custom_p
                if [[ "$custom_p" =~ ^[0-9]+$ ]] && [ "$custom_p" -ge 1 ] && [ "$custom_p" -le 65535 ]; then
                    SELECTED_PORT="$custom_p"
                else
                    SELECTED_PORT="8000"
                    echo -e "${YELLOW}Invalid port — using default 8000.${NC}"
                fi
                ;;
            *) SELECTED_PORT="8000" ;;
        esac
    fi
    set_env_var "PORT" "$SELECTED_PORT"

    # Step 4: Choose Secret Admin Login Path (default /login, custom, or random)
    if [ -n "$FLAG_LOGIN_PATH" ]; then
        if [ "$FLAG_LOGIN_PATH" = "random" ]; then
            SELECTED_LOGIN_PATH="$(generate_random_login_path)"
        elif [ "$FLAG_LOGIN_PATH" = "default" ] || [ "$FLAG_LOGIN_PATH" = "/login" ] || [ "$FLAG_LOGIN_PATH" = "/" ]; then
            SELECTED_LOGIN_PATH=""
        else
            SELECTED_LOGIN_PATH="/$(echo "$FLAG_LOGIN_PATH" | sed 's|^/*||;s|/*$||')"
        fi
    elif [ "$AUTO_ASSUME_YES" = "1" ] || [ ! -t 0 ]; then
        SELECTED_LOGIN_PATH=""
    else
        echo -e "\n${PURPLE}${BOLD}Step 4/4 — Select Admin Login Path:${NC}"
        echo -e " ${GREEN}1)${NC} Default (/ and /login)"
        echo -e " ${GREEN}2)${NC} Auto-Random Secret Path ${YELLOW}(e.g. /p-a1b2c3d4/x9y8z7w6 — hides / and /login with 404)${NC}"
        echo -e " ${GREEN}3)${NC} Custom Secret Path (e.g. /my-team/portal)"
        read -p "Choose login path option [1-3, default: 1]: " lp_choice
        case "${lp_choice:-1}" in
            2)
                SELECTED_LOGIN_PATH="$(generate_random_login_path)"
                echo -e "${GREEN}🔐 Generated secret login path: ${BOLD}${SELECTED_LOGIN_PATH}${NC}"
                ;;
            3)
                read -p "Enter custom login path (e.g. /sec/portal): " custom_lp
                if [ -n "$custom_lp" ]; then
                    SELECTED_LOGIN_PATH="/$(echo "$custom_lp" | sed 's|^/*||;s|/*$||')"
                else
                    SELECTED_LOGIN_PATH=""
                fi
                ;;
            *) SELECTED_LOGIN_PATH="" ;;
        esac
    fi

    if [ "$mode" = "native" ]; then
        deploy_native_mode
    else
        deploy_docker_mode
    fi

    # Save chosen secret login path into DB once service is ready
    if [ -n "$SELECTED_LOGIN_PATH" ]; then
        manage_login_path_cli "$SELECTED_LOGIN_PATH" >/dev/null 2>&1 || true
    fi
}

# Full System Uninstaller (Docker, Systemd, Nginx, Firewall, CLI, App Dir, optional backup)
uninstall_full_system() {
    check_root
    echo -e "\n${RED}${BOLD}==============================================================================${NC}"
    echo -e "${RED}${BOLD}              🗑️  FULL UNINSTALL — KHQR PAY SYSTEM                            ${NC}"
    echo -e "${RED}${BOLD}==============================================================================${NC}"
    echo -e " This will stop and remove:"
    echo -e "  • Docker container, images & volumes (if deployed via Docker)"
    echo -e "  • Systemd service (/etc/systemd/system/aba-payway.service)"
    echo -e "  • Nginx site config (/etc/nginx/sites-*/aba-payway.conf)"
    echo -e "  • UFW firewall rule for port 8000"
    echo -e "  • Global CLI command ('khqr')"
    echo -e "  • Optionally: app directory (${YELLOW}$APP_DIR${NC}), database, .env & Playwright cache"
    echo -e "${CYAN}------------------------------------------------------------------------------${NC}"

    if [ "$AUTO_ASSUME_YES" != "1" ]; then
        read -p "Type UNINSTALL to confirm full removal: " confirm_word
        if [ "$confirm_word" != "UNINSTALL" ]; then
            echo -e "${GREEN}Uninstall cancelled. Nothing was removed.${NC}"
            return 0
        fi
    fi

    # Optional backup of database and .env before deleting
    if [ -f "$APP_DIR/aba_automation.db" ] || [ -f "$APP_DIR/.env" ]; then
        local do_backup="Y"
        if [ "$AUTO_ASSUME_YES" != "1" ] && [ -t 0 ]; then
            read -p "Backup .env and aba_automation.db to /root before uninstalling? [Y/n]: " do_backup
            do_backup="${do_backup:-Y}"
        else
            do_backup="N"
        fi
        if [[ "$do_backup" =~ ^[Yy]$ ]]; then
            local bk_dir="/root/khqr-pay-backup-$(date +%Y%m%d-%H%M%S)"
            mkdir -p "$bk_dir"
            [ -f "$APP_DIR/.env" ] && cp "$APP_DIR/.env" "$bk_dir/.env"
            [ -f "$APP_DIR/aba_automation.db" ] && cp "$APP_DIR/aba_automation.db" "$bk_dir/aba_automation.db"
            [ -f "$APP_DIR/aba_automation.db-wal" ] && cp "$APP_DIR/aba_automation.db-wal" "$bk_dir/aba_automation.db-wal"
            echo -e "${GREEN}✅ Backup saved to: ${BOLD}$bk_dir${NC}"
        fi
    fi

    # 1. Stop & remove Docker stack
    if command -v docker &>/dev/null; then
        if [ -f "$APP_DIR/docker-compose.yml" ]; then
            echo -e "${BLUE}🐳 Stopping & removing Docker containers, volumes & local images...${NC}"
            (cd "$APP_DIR" && docker compose down -v --rmi local --remove-orphans >/dev/null 2>&1) || true
        fi
        if [ -f "/opt/aba-payway/docker-compose.yml" ] && [ "$APP_DIR" != "/opt/aba-payway" ]; then
            (cd "/opt/aba-payway" && docker compose down -v --rmi local --remove-orphans >/dev/null 2>&1) || true
        fi
    fi

    # 2. Stop, disable & remove Systemd service
    if [ -f "/etc/systemd/system/aba-payway.service" ] || systemctl list-unit-files 2>/dev/null | grep -q "aba-payway.service"; then
        echo -e "${BLUE}⚙️  Removing Systemd service (aba-payway)...${NC}"
        systemctl stop aba-payway >/dev/null 2>&1 || true
        systemctl disable aba-payway >/dev/null 2>&1 || true
        rm -f /etc/systemd/system/aba-payway.service
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi

    # 3. Remove Nginx site configuration
    if [ -f "/etc/nginx/sites-enabled/aba-payway.conf" ] || [ -f "/etc/nginx/sites-available/aba-payway.conf" ]; then
        echo -e "${BLUE}🌐 Removing Nginx site configuration...${NC}"
        rm -f /etc/nginx/sites-enabled/aba-payway.conf /etc/nginx/sites-available/aba-payway.conf
        if command -v nginx &>/dev/null; then
            nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1 || true
        fi
    fi

    # 4. Remove UFW firewall rule for port 8000
    if command -v ufw &>/dev/null && ufw status 2>/dev/null | grep -q "8000/tcp"; then
        echo -e "${BLUE}🛡️  Removing UFW rule for port 8000/tcp...${NC}"
        ufw --force delete allow 8000/tcp >/dev/null 2>&1 || true
    fi

    # 5. Remove global 'khqr' CLI binary
    for cli_path in /usr/local/bin/khqr /opt/homebrew/bin/khqr "$HOME/.local/bin/khqr"; do
        if [ -f "$cli_path" ]; then
            rm -f "$cli_path"
            echo -e "${GREEN}✅ Removed CLI: $cli_path${NC}"
        fi
    done

    # 6. Remove Playwright Chromium cache
    local remove_pw="Y"
    if [ "$AUTO_ASSUME_YES" != "1" ] && [ -t 0 ]; then
        read -p "Remove Playwright browser cache (/root/.cache/ms-playwright)? [y/N]: " remove_pw
        remove_pw="${remove_pw:-N}"
    fi
    if [[ "$remove_pw" =~ ^[Yy]$ ]] && [ -d "/root/.cache/ms-playwright" ]; then
        rm -rf /root/.cache/ms-playwright
        echo -e "${GREEN}✅ Removed Playwright browser cache.${NC}"
    fi

    # 7. Remove application directory safely
    local remove_dir="Y"
    if [ "$AUTO_ASSUME_YES" != "1" ] && [ -t 0 ]; then
        read -p "Delete application folder '$APP_DIR' (code, venv, .env, DB)? [y/N]: " remove_dir
        remove_dir="${remove_dir:-N}"
    fi

    if [[ "$remove_dir" =~ ^[Yy]$ ]]; then
        for target_dir in "$APP_DIR" "/opt/aba-payway"; do
            if [ -d "$target_dir" ] && [ "$target_dir" != "/" ] && [ "$target_dir" != "/root" ] && [ "$target_dir" != "/home" ] && [ "$target_dir" != "$HOME" ] && [ "$target_dir" != "/opt" ]; then
                if [ -f "$target_dir/main.py" ] && [ -f "$target_dir/requirements.txt" ]; then
                    cd /
                    rm -rf "$target_dir"
                    echo -e "${GREEN}✅ Deleted application folder: $target_dir${NC}"
                fi
            fi
        done
    fi

    # 8. Optional swapfile removal
    if [ -f "/swapfile" ] && [ "$AUTO_ASSUME_YES" != "1" ] && [ -t 0 ]; then
        read -p "Remove 2GB /swapfile created by installer? [y/N]: " remove_swap
        if [[ "$remove_swap" =~ ^[Yy]$ ]]; then
            swapoff /swapfile >/dev/null 2>&1 || true
            rm -f /swapfile
            sed -i '\|/swapfile|d' /etc/fstab 2>/dev/null || true
            echo -e "${GREEN}✅ Removed /swapfile.${NC}"
        fi
    fi

    echo -e "\n${GREEN}${BOLD}🎉 KHQR PAY system has been completely uninstalled!${NC}"
}

# Main Interactive Menu
main_menu() {
    ensure_project_files
    while true; do
        print_banner
        echo -e " ${PURPLE}${BOLD}=== 🚀 CHOOSE HOSTING METHOD ===${NC}"
        echo -e " ${GREEN}1)${NC} 🐳 ${BOLD}Host with Docker & Docker Compose${NC} (Containers + Playwright)"
        echo -e " ${GREEN}2)${NC} 🖥️  ${BOLD}Host Real on VPS (Native Host)${NC} (Python venv + Systemd)"
        echo -e ""
        echo -e " ${PURPLE}${BOLD}=== ⚙️ CONFIGURATION & TOOLS ===${NC}"
        echo -e " ${GREEN}3)${NC} 🐙 Git Login & Token Setup (Input PAT Token on Terminal)"
        echo -e " ${GREEN}4)${NC} 🗄️  Change Database (SQLite / PostgreSQL / MySQL)"
        echo -e " ${GREEN}5)${NC} 🔒 Setup Domain + Nginx + Free SSL (HTTPS)"
        echo -e " ${GREEN}6)${NC} 🔄 Restart Service (Auto-detects Docker or Systemd)"
        echo -e " ${GREEN}7)${NC} ⏹️  Stop Service (Auto-detects Docker or Systemd)"
        echo -e " ${GREEN}8)${NC} 📜 View Live Logs (Auto-detects Docker or Systemd)"
        echo -e " ${GREEN}9)${NC} 📥 Update Code & Rebuild (Git Pull + Auto-reload)"
        echo -e " ${GREEN}10)${NC} 🩺 Check Health & Status (System, Ports, API)"
        echo -e " ${GREEN}11)${NC} 🔑 Reset Admin Password (Database + Copy)"
        echo -e " ${GREEN}12)${NC} ⚡ Auto-Deploy Wizard (Select Docker/Native + DB + Gen Password)"
        echo -e " ${GREEN}13)${NC} 📋 Show URLs & Admin Credentials (Copy Password)"
        echo -e " ${GREEN}14)${NC} 💻 Install Global 'khqr' CLI Command"
        echo -e " ${GREEN}15)${NC} 👤 Create New Admin User (Database + Copy Password)"
        echo -e " ${GREEN}16)${NC} 📜 List Database Admin Users"
        echo -e " ${RED}17)${NC} 🗑️  Uninstall Full System (Stop, Remove Services, CLI & Data)"
        echo -e " ${RED}0)${NC} 🚪 Exit"
        echo -e "${CYAN}------------------------------------------------------------------------------${NC}"
        read -p "Select an option [0-17]: " choice

        case $choice in
            1)
                deploy_docker_mode
                read -p "Press Enter to return to menu..."
                ;;
            2)
                deploy_native_mode
                read -p "Press Enter to return to menu..."
                ;;
            3)
                check_root
                setup_git_auth
                ;;
            4)
                configure_database
                ;;
            5)
                check_root
                setup_nginx_ssl
                read -p "Press Enter to return to menu..."
                ;;
            6)
                restart_service
                read -p "Press Enter to return to menu..."
                ;;
            7)
                stop_service
                read -p "Press Enter to return to menu..."
                ;;
            8)
                view_logs
                read -p "Press Enter to return to menu..."
                ;;
            9)
                update_source_code
                read -p "Press Enter to return to menu..."
                ;;
            10)
                check_health
                read -p "Press Enter to return to menu..."
                ;;
            11)
                reset_admin_password
                read -p "Press Enter to return to menu..."
                ;;
            12)
                deploy_auto_wizard
                read -p "Press Enter to return to menu..."
                ;;
            13)
                show_credentials_info
                read -p "Press Enter to return to menu..."
                ;;
            14)
                install_khqr_cli
                read -p "Press Enter to return to menu..."
                ;;
            15)
                create_new_admin_cli
                read -p "Press Enter to return to menu..."
                ;;
            16)
                list_admins_cli
                read -p "Press Enter to return to menu..."
                ;;
            17)
                uninstall_full_system
                read -p "Press Enter to exit..."
                exit 0
                ;;
            0)
                echo -e "${GREEN}👋 Exiting... Have a great day!${NC}"
                exit 0
                ;;
            *)
                echo -e "${RED}❌ Invalid option. Please select 0-17.${NC}"
                sleep 1
                ;;
        esac
    done
}

# Print CLI usage help (matches interactive menu numbers 0-14)
print_help() {
    echo -e "${CYAN}${BOLD}KHQR / ABA PayWay CLI${NC} — run ${YELLOW}khqr${NC} for interactive menu or pass a number/command:"
    echo ""
    echo -e "  ${GREEN}khqr${NC}                       Open interactive menu"
    echo -e "  ${GREEN}khqr 0${NC}  | help, -h, --help Show this CLI command list"
    echo -e "  ${GREEN}khqr 1${NC}  | docker, -d       Deploy with Docker & Docker Compose"
    echo -e "  ${GREEN}khqr 2${NC}  | native, vps, -n  Deploy real on VPS (Python venv + Systemd)"
    echo -e "  ${GREEN}khqr 3${NC}  | git, token, -t   Git Login & PAT Token setup"
    echo -e "  ${GREEN}khqr 4${NC}  | db, database     Change Database (SQLite / PostgreSQL / MySQL)"
    echo -e "  ${GREEN}khqr 5${NC}  | ssl, nginx       Setup Domain + Nginx + Free SSL (HTTPS)"
    echo -e "  ${GREEN}khqr 6${NC}  | restart          Restart service (Docker or Systemd)"
    echo -e "  ${GREEN}khqr 7${NC}  | stop             Stop service (Docker or Systemd)"
    echo -e "  ${GREEN}khqr 8${NC}  | logs             View live logs (Docker or Systemd)"
    echo -e "  ${GREEN}khqr 9${NC}  | update, pull, -u Git pull & rebuild/restart active service"
    echo -e "  ${GREEN}khqr 10${NC} | status, health   Check system, packages, service & /status API"
    echo -e "  ${GREEN}khqr 11${NC} | password [u] [p] Reset admin password in DB, copy & sync"
    echo -e "  ${GREEN}khqr 12${NC} | auto, --auto, -a Auto-deploy wizard (Git+Python, Docker/Native, Auto/Custom DB)"
    echo -e "  ${GREEN}khqr 13${NC} | info, creds      Show URLs & Admin credentials (+ copy password)"
    echo -e "  ${GREEN}khqr 14${NC} | install          Install global 'khqr' command"
    echo -e "  ${GREEN}khqr 15${NC} | create-admin [u] [p] Create new admin user in database (+ copy password)"
    echo -e "  ${GREEN}khqr 16${NC} | admins, admin-list List all database admin users"
    echo -e "  ${GREEN}khqr 17${NC} | uninstall        Full system uninstall (Docker, Systemd, Nginx, CLI & data)"
    echo -e "  ${GREEN}khqr login-path [mode]${NC}     View or change admin login path (show|default|random|/path)"
    echo -e "  ${GREEN}khqr port <num|random>${NC}     Change host port, auto-open firewall & restart service"
    echo -e "  ${GREEN}khqr open-port [num]${NC}       Open active/specified port in UFW/firewalld/iptables"
    echo -e "  ${GREEN}khqr delete-admin <u>${NC}      Delete an admin user from database"
    echo -e "  ${GREEN}khqr start${NC}                 Start deployed service"
    echo -e "  ${GREEN}khqr auto-docker${NC}           Non-interactive auto deploy (Docker + Auto DB)"
    echo -e "  ${GREEN}khqr auto-native${NC}           Non-interactive auto deploy (Native Systemd + Auto DB)"
    echo -e ""
    echo -e "${CYAN}Auto-deploy flags:${NC}"
    echo -e "  ${YELLOW}sudo bash host.sh --auto${NC}                       Interactive wizard (Docker/Native + DB)"
    echo -e "  ${YELLOW}sudo bash host.sh --auto --docker --db=auto -y${NC} Fully unattended Docker + SQLite"
    echo -e "  ${YELLOW}sudo bash host.sh --auto --native --db=<URL> -y${NC} Fully unattended Native + Custom DB"
    echo -e "  ${YELLOW}sudo bash host.sh --uninstall${NC}                  Full uninstall (add -y to skip prompts)"
}

# Pre-parse optional flags (--yes/-y, --docker, --native, --db=<val>, --port=<num|random>, --login-path=<path|random|default>)
FLAG_MODE=""
FLAG_DB=""
FLAG_PORT=""
FLAG_LOGIN_PATH=""
POS_ARGS=()
for arg in "$@"; do
    case "$arg" in
        -y|--yes) AUTO_ASSUME_YES=1 ;;
        --db=*) FLAG_DB="${arg#--db=}" ;;
        --port=*) FLAG_PORT="${arg#--port=}" ;;
        --login-path=*) FLAG_LOGIN_PATH="${arg#--login-path=}" ;;
        --docker)
            if [ "${#POS_ARGS[@]}" -eq 0 ]; then
                POS_ARGS+=("$arg")
            else
                FLAG_MODE="docker"
            fi
            ;;
        --native|--vps)
            if [ "${#POS_ARGS[@]}" -eq 0 ]; then
                POS_ARGS+=("$arg")
            else
                FLAG_MODE="native"
            fi
            ;;
        *) POS_ARGS+=("$arg") ;;
    esac
done

# CLI Argument handling (supports numbers 0-17, words, and --flags)
cmd="${POS_ARGS[0]:-}"
arg2="${POS_ARGS[1]:-}"
arg3="${POS_ARGS[2]:-}"
arg4="${POS_ARGS[3]:-}"
case "$cmd" in
    "")
        ensure_project_files
        main_menu
        ;;
    0|help|--help|-h|menu-help)
        print_help
        exit 0
        ;;
    1|docker|--docker|-d)
        deploy_docker_mode
        exit 0
        ;;
    2|native|vps|--native|--vps|-n)
        deploy_native_mode
        exit 0
        ;;
    3|git|token|login|--token|--login|-t)
        check_root
        ensure_project_files
        if [ -n "$arg2" ]; then
            login_git_token "$arg2" "$arg3"
        else
            setup_git_auth
        fi
        exit 0
        ;;
    4|db|database|--db|--database)
        configure_database
        exit 0
        ;;
    5|ssl|nginx|domain|--ssl|--nginx)
        check_root
        ensure_project_files
        setup_nginx_ssl
        exit 0
        ;;
    start|--start)
        start_service
        exit 0
        ;;
    6|restart|--restart)
        restart_service
        exit 0
        ;;
    7|stop|--stop)
        stop_service
        exit 0
        ;;
    8|logs|log|--logs)
        view_logs
        exit 0
        ;;
    9|update|pull|--update|--pull|-u)
        update_source_code
        exit 0
        ;;
    10|status|health|--status|--health)
        check_health
        exit 0
        ;;
    11|password|pass|reset-password|gen-password|--reset-password|--gen-password)
        reset_admin_password "$arg2" "$arg3"
        exit 0
        ;;
    15|create-admin|admin-create|add-admin|--create-admin)
        create_new_admin_cli "$arg2" "$arg3" "${arg4:-ADMIN}"
        exit 0
        ;;
    16|admins|admin-list|list-admins|--admins)
        list_admins_cli
        exit 0
        ;;
    17|uninstall|remove|--uninstall|--remove)
        uninstall_full_system
        exit 0
        ;;
    login-path|--login-path-cmd)
        manage_login_path_cli "${arg2:-show}"
        exit 0
        ;;
    port|--set-port)
        set_host_port_cli "${arg2:-}"
        exit 0
        ;;
    open-port|firewall|--open-port)
        check_root
        ensure_project_files
        open_firewall_port "${arg2:-$(get_app_port)}"
        exit 0
        ;;
    delete-admin|admin-delete|--delete-admin)
        run_manage_admin delete "$arg2"
        exit 0
        ;;
    12|auto|--auto|-a)
        deploy_auto_wizard "$FLAG_MODE" "$FLAG_DB"
        exit 0
        ;;
    auto-docker|--auto-docker)
        deploy_auto_wizard "docker" "$FLAG_DB"
        exit 0
        ;;
    auto-native|--auto-native)
        deploy_auto_wizard "native" "$FLAG_DB"
        exit 0
        ;;
    13|info|creds|credentials|--info|--creds)
        show_credentials_info
        exit 0
        ;;
    14|install|install-cli|--install|--install-cli)
        ensure_project_files
        install_khqr_cli
        exit 0
        ;;
    *)
        echo -e "${RED}❌ Unknown command: '$cmd'${NC}\n"
        print_help
        exit 1
        ;;
esac
