#!/bin/bash
set -euo pipefail
umask 077
DIR="$HOME/.local/share/gemini-subagent"
BIN="$HOME/.local/bin"
ROLE=subagent
CODESIGN_IDENTITY=""
ALLOWED_ROOTS=""
OFFLINE=0
SERVICE=1
ADD_PATH=0
TEST=0
DRY=0
SRC=$(cd -P -- "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
COMMON=scripts/common.sh
if [[ -f "$SRC/.gemini-subagent-install" ]]; then COMMON=common.sh; fi
source "$SRC/$COMMON"

while (( $# )); do
    case "$1" in
        --dir|--role)
            [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "$1 requires a value"
            if [[ "$1" == --dir ]]; then DIR=$2; else ROLE=$2; fi
            shift ;;
        --codesign-identity)
            [[ $# -ge 2 && -n "$2" && ( "$2" == "-" || "$2" != -* ) ]] || die "$1 requires a value"
            CODESIGN_IDENTITY=$2
            shift ;;
        --allowed-roots)
            [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "$1 requires a value"
            ALLOWED_ROOTS=$2
            shift ;;
        --offline) OFFLINE=1 ;;
        --no-service) SERVICE=0 ;;
        --add-path) ADD_PATH=1 ;;
        --test) TEST=1 ;;
        --dry-run) DRY=1 ;;
        -h|--help) echo 'Usage: install.sh [--dir PATH] [--role subagent|host|all] [--codesign-identity ID] [--allowed-roots PATHS] [--offline] [--no-service] [--add-path] [--test] [--dry-run]'; exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
    shift
done
case "$ROLE" in subagent|host|all) ;; *) die "Invalid role: $ROLE" ;; esac
if [[ -n "$CODESIGN_IDENTITY" ]]; then
    (( SERVICE )) || die '--codesign-identity conflicts with --no-service'
    [[ "$ROLE" != host ]] || die '--codesign-identity requires --role subagent or all'
    [[ "$CODESIGN_IDENTITY" == *[![:space:]]* && "$CODESIGN_IDENTITY" != *[$'\r\n']* ]] ||
        die '--codesign-identity requires a nonblank, single-line value'
fi
if [[ -n "$ALLOWED_ROOTS" ]]; then
    (( SERVICE )) || die '--allowed-roots conflicts with --no-service'
    [[ "$ROLE" != subagent ]] || die '--allowed-roots requires --role host or all'
    [[ "$ALLOWED_ROOTS" =~ ^/[^:]*(:/[^:]*)*$ ]] || die '--allowed-roots requires colon-separated absolute paths'
    [[ "$ALLOWED_ROOTS" != *[[:cntrl:]]* ]] || die '--allowed-roots cannot contain control characters'
    [[ ! "$ALLOWED_ROOTS" =~ /[.][.](/|[[:space:]]*(:|$)) ]] || die '--allowed-roots cannot contain .. segments'
fi
[[ "$DIR" == /* ]] || DIR="$PWD/${DIR#./}"
while [[ "$DIR" == */ && "$DIR" != "/" ]]; do DIR=${DIR%/}; done
(( ! DRY )) || echo 'DRY RUN — no changes'
req_tools=(uv rsync)
if [[ "$ROLE" != host ]] && (( SERVICE || TEST )); then
    req_tools+=(swiftc clang)
fi
echo "Checking Darwin, ${req_tools[*]} (role=$ROLE)"
[[ $(uname -s) == Darwin ]] || die 'macOS required'
if [[ "$ROLE" != host ]]; then
    echo 'Checking Apple Silicon (arm64)'
    [[ $(uname -m) == arm64 ]] || die 'Run natively on Apple Silicon'
fi
for tool in "${req_tools[@]}"; do
    command -v "$tool" >/dev/null || die "Missing $tool"
done
if [[ "$ROLE" == all && -e "$HOME/.local/state/agy-bus/bus.db" ]]; then
    echo 'WARNING: existing bus.db. Avoid competing with com.local.agy-bus.worker. Use --role subagent if already running.' >&2
fi
# Only synchronize a dedicated tree. Never copy a checkout into itself.
case "$DIR/" in */../*|*/./*|*/[aA][gG][yY]-[bB][uU][sS]/*) die 'Unsafe destination' ;; esac
[[ -n "$DIR" && "$DIR" != "$HOME" && ! "$DIR" -ef "$HOME" && "$DIR" != "$SRC" && "$DIR" != "$SRC/src/"* && "$DIR" != "$SRC/tests/"* && "$DIR" != "$SRC/skills/"* && ! -L "$DIR" ]] || die 'Unsafe destination'
marker="$DIR/.gemini-subagent-install"
validate_install_dir install "$SRC"
[[ ! -L "$marker" && ! -L "$DIR/.venv" ]] || die 'Unsafe installation links'
names=(gemini-subagent gemini-subagent-mcp gemini-subagent-host-mcp)
for name in "${names[@]}"; do
    [[ ! -e "$BIN/$name" || -L "$BIN/$name" ]] || die "Refusing to replace $BIN/$name"
done
run mkdir -p "$DIR" "$BIN"
run touch "$marker"
echo "Sync from $SRC"
if (( ! DRY )); then cd "$SRC"; fi
run rsync -a --delete --exclude=.venv --exclude=.git --exclude=__pycache__ --exclude=.pytest_cache \
    --exclude=.ruff_cache --exclude=GeminiSubagent.app --exclude=.gemini-subagent-install \
    --exclude=gemini-ax-helper --exclude=gemini-ax-helper.sha256 --exclude=.gemini-ax-helper.build.lock \
    --exclude=gemini-subagent-launcher --exclude=gemini-subagent-launcher.sha256 \
    --exclude=gemini-subagent-launcher.identity \
    pyproject.toml uv.lock README.md SECURITY.md CONTRACTS.md LICENSE src skills tests install.sh uninstall.sh "$COMMON" "$DIR/"
echo "Working directory: $DIR"
if (( ! DRY )); then cd "$DIR"; fi
unset UV_PROJECT_ENVIRONMENT
uv_offline=()
if (( OFFLINE )); then uv_offline=(--offline); fi
run uv sync --frozen ${uv_offline[@]+"${uv_offline[@]}"}
if (( TEST )); then
    test_args=(pytest -q)
    if [[ "$ROLE" == host ]]; then test_args+=(tests/test_host_core.py tests/test_mcp_common.py); fi
    run uv run --frozen --group dev ${uv_offline[@]+"${uv_offline[@]}"} "${test_args[@]}"
fi
for name in "${names[@]}"; do
    run ln -sfn "$DIR/.venv/bin/$name" "$BIN/$name"
done
if (( ADD_PATH )); then
    line='case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac'
    for profile in "$HOME/.zshrc" "$HOME/.zprofile"; do
        echo "Ensure ~/.local/bin in $profile (append once)"
        if (( ! DRY )) && ! grep -Fqx "$line" "$profile" 2>/dev/null; then
            printf '\n%s\n' "$line" >> "$profile"
        fi
    done
fi
cli="$DIR/.venv/bin/gemini-subagent"
if (( SERVICE )); then
    service_args=(install-service --role "$ROLE")
    if [[ -n "$CODESIGN_IDENTITY" ]]; then
        service_args+=(--codesign-identity "$CODESIGN_IDENTITY")
    fi
    if [[ -n "$ALLOWED_ROOTS" ]]; then
        service_args+=(--allowed-roots "$ALLOWED_ROOTS")
    fi
    run env GEMINI_SUBAGENT_INSTALL_DIR="$DIR" "$cli" "${service_args[@]}"
fi
echo "Next steps (ensure $BIN is on PATH):"
if (( ! SERVICE )); then
    echo 'Configure ~/.config/gemini-subagent/vm.json and the guest services, then run:'
    echo 'gemini-subagent setup-agent --agent all --vm'
    echo 'gemini-subagent install-vm-service'
    echo 'gemini-subagent vm-doctor --strict'
elif [[ "$ROLE" != host ]]; then
    echo "Grant Accessibility in System Settings > Privacy & Security to $DIR/GeminiSubagent.app"
    echo "Connect the shared folders in Gemini.app and run gemini-subagent doctor --read-only --strict"
fi
if (( SERVICE )) && [[ "$ROLE" != subagent ]]; then
    echo "Configure Gemini.app Local MCP with $BIN/gemini-subagent-host-mcp (no Accessibility)."
fi
if (( SERVICE )); then
    run env GEMINI_SUBAGENT_INSTALL_DIR="$DIR" "$cli" doctor --role "$ROLE" --read-only
else
    run env GEMINI_SUBAGENT_INSTALL_DIR="$DIR" "$cli" doctor --role "$ROLE" --read-only || true
fi
