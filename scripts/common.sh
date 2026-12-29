# Shared by install.sh and uninstall.sh, also shipped as common.sh at the install root.
# uv versions with a strict boolean parser reject the numeric spelling.
if [[ ${UV_NO_DEFAULT_GROUPS:-} == 1 ]]; then export UV_NO_DEFAULT_GROUPS=true; fi

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
run() {
    printf '+'
    printf ' %q' "$@"
    printf '\n'
    if (( ! DRY )); then "$@"; fi
}
# A Python in a managed venv normally links to a standalone interpreter.
# Never run the macOS CLT stub (even via a symlink) before checking xcode-select.
usable_python() {
    local minor=${2:-9}
    [[ -f "$1" && -x "$1" && ! "$1" -ef /usr/bin/python3 ]] &&
        [[ $("$1" -I -B -c "import sys; print(sys.version_info >= (3, $minor))" 2>/dev/null) == True ]]
}
find_python() {
    local candidate name fallback=""
    candidate="$DIR/.venv/bin/python"
    if [[ -f "$DIR/.gemini-subagent-install" && ! -L "$DIR/.gemini-subagent-install" &&
          ! -L "$DIR/.venv" && ! -L "$DIR/.venv/bin" && $(cd -P -- "$DIR" && pwd -P) == "$DIR" &&
          ( ! -L "$candidate" || $(readlink "$candidate") =~ (^|/)python([0-9]+([.][0-9]+)?)?$ ) ]]; then
        if usable_python "$candidate" 11; then
            printf '%s\n' "$candidate"
            return
        elif usable_python "$candidate" 9; then
            fallback="$candidate"
        fi
    fi
    for name in python3.13 python3.12 python3.11 python3; do
        while IFS= read -r candidate; do
            if usable_python "$candidate" 11; then
                printf '%s\n' "$candidate"
                return
            elif [[ -z "$fallback" ]] && usable_python "$candidate" 9; then
                fallback="$candidate"
            fi
        done < <(type -aP "$name" 2>/dev/null)
    done
    if command -v uv >/dev/null &&
       candidate=$(env -u VIRTUAL_ENV -u UV_PROJECT_ENVIRONMENT uv python find --offline --system --managed-python --no-project --no-config 2>/dev/null); then
        if usable_python "$candidate" 11; then
            printf '%s\n' "$candidate"
            return
        elif [[ -z "$fallback" ]] && usable_python "$candidate" 9; then
            fallback="$candidate"
        fi
    fi
    if [[ -n "$fallback" ]]; then
        printf '%s\n' "$fallback"
        return
    fi
    if xcode-select -p >/dev/null 2>&1 && [[ -x /usr/bin/python3 ]]; then
        printf '%s\n' /usr/bin/python3
        return
    fi
    return 1
}

validate_install_dir() {
    PY_BIN=$(find_python) || die 'Python 3.9+ required for safe path validation'
    "$PY_BIN" -I -B - "$DIR" "$HOME" "$@" <<'PYTHON'
import os, sys, unicodedata

dest, home, action, *args = sys.argv[1:]

def folded(path):
    path = os.path.realpath(path)
    return unicodedata.normalize("NFD", path).casefold() if sys.platform == "darwin" else path

def contains(parent, path):
    if os.path.exists(parent) and os.path.exists(path) and os.path.samefile(parent, path):
        return True
    parent, path = folded(parent), folded(path)
    return os.path.commonpath([parent, path]) == parent

shared = [
    home, home+"/.local", home+"/.local/share", home+"/.local/bin", home+"/.local/state",
    home+"/.local/state/gemini-subagent", home+"/Library/LaunchAgents",
    home+"/.config", home+"/.config/gemini-subagent",
    home+"/.gemini/config/mcp_config.json", home+"/.codex/config.toml",
    home+"/.claude.json", home+"/.cursor/mcp.json",
    home+"/.agents/skills", home+"/.codex/skills", home+"/.claude/skills", home+"/.cursor/skills",
]
protected = [home+"/.local/share/gemini-bus", home+"/.local/state/gemini-bus"]
bus = os.environ.get("GEMINI_BUS_DIR", "").strip()
if bus:
    protected.append(os.path.expanduser(bus))

checked = [dest]
if action == "install":
    src, = args
    protected.extend(os.path.join(src, name) for name in ("src", "tests", "skills"))
else:
    remove_all, remove_vm, vm_config, *paths = args
    shared.extend(paths)
    checked.extend(paths if remove_all == "1" else paths[:2])
    if remove_all == "1" and remove_vm == "1":
        checked.append(vm_config)

for path in checked:
    real = os.path.realpath(path)
    if real != os.path.normpath(path) or "gemini-bus" in real.casefold().split("/"):
        sys.exit("Refusing redirected or protected path: "+path)
if any(contains(dest, path) for path in shared):
    sys.exit("Unsafe installation directory" if action == "install" else "Refusing to remove a shared directory")
if any(contains(dest, path) or contains(path, dest) for path in protected):
    sys.exit("Unsafe installation directory")
if action == "install":
    if os.path.exists(dest) and not os.path.isdir(dest):
        sys.exit("Installation path exists and is not a directory")
    if os.path.exists(dest) and os.listdir(dest) and not os.path.isfile(dest+"/.gemini-subagent-install"):
        sys.exit("Use an empty or previously managed directory")
elif vm_config in checked and os.path.exists(vm_config) and not os.path.isfile(vm_config):
    sys.exit("Refusing non-file VM config: "+vm_config)
PYTHON
}
