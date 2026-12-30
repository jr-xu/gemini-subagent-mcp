#!/bin/bash
set -euo pipefail
DIR="$HOME/.local/share/gemini-subagent"
BIN="$HOME/.local/bin"
STATE="$HOME/.local/state/gemini-subagent"
VM_CONFIG="$HOME/.config/gemini-subagent/vm.json"
ALL=0
VM=0
DRY=0
SRC=$(cd -P -- "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
COMMON=scripts/common.sh
if [[ -f "$SRC/.gemini-subagent-install" ]]; then COMMON=common.sh; fi
source "$SRC/$COMMON"

while (( $# )); do
    case "$1" in
        --dir)
            [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die '--dir requires a path'
            DIR=$2
            shift ;;
        --all) ALL=1 ;;
        --vm) VM=1 ;;
        --dry-run) DRY=1 ;;
        -h|--help) echo 'Usage: uninstall.sh [--dir PATH] [--all] [--vm] [--dry-run]'; exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
    shift
done
[[ "$DIR" == /* ]] || DIR="$PWD/${DIR#./}"
while [[ "$DIR" == */ && "$DIR" != "/" ]]; do DIR=${DIR%/}; done
case "$DIR/" in */../*|*/./*|*/[gG][eE][mM][iI][nN][iI]-[bB][uU][sS]/*) die 'Unsafe installation directory' ;; esac
[[ -n "$DIR" && "$DIR" != "$HOME" && ! "$DIR" -ef "$HOME" ]] || die 'Unsafe installation directory'
agents="$HOME/Library/LaunchAgents"
configs=("$HOME/.gemini/config/mcp_config.json" "$HOME/.codex/config.toml" "$HOME/.claude.json" "$HOME/.cursor/mcp.json")
skills=("$HOME/.agents/skills" "$HOME/.codex/skills" "$HOME/.claude/skills" "$HOME/.cursor/skills")
if (( DRY )); then
    echo 'DRY RUN — no changes. Require managed install and safe paths before removal.'
else
    [[ $(uname -s) == Darwin ]] || die 'macOS required'
    # Reject redirected parents before deleting anything, including through --dir.
    paths=("$BIN" "$agents" "$STATE" "${configs[@]}" "${skills[@]}")
    validate_install_dir uninstall "$ALL" "$VM" "$VM_CONFIG" "${paths[@]}"
    marker="$DIR/.gemini-subagent-install"
    [[ ! -e "$DIR" || ( -f "$marker" && ! -L "$marker" ) ]] || die "Unmanaged directory: $DIR"
fi
roles=(daemon worker)
if (( VM )); then
    roles+=(vm)
fi
for role in "${roles[@]}"; do
    label="com.local.gemini-subagent.$role"
    target="gui/$UID/$label"
    if (( DRY )); then
        run launchctl bootout "$target"
    elif launchctl print "$target" >/dev/null 2>&1; then
        if ! run launchctl bootout "$target"; then
            sleep 0.2
            if launchctl print "$target" >/dev/null 2>&1; then
                run launchctl bootout "$target" || true
            fi
        fi
    fi
    run rm -f "$agents/$label.plist"
done
for name in gemini-subagent gemini-subagent-mcp gemini-subagent-host-mcp; do
    link="$BIN/$name"
    if (( DRY )); then
        echo "Remove symlink only if $link -> $DIR/.venv/bin/$name"
    elif [[ -L "$link" && $(readlink "$link") == "$DIR/.venv/bin/$name" ]]; then
        run rm -f "$link"
    fi
done

clean_configs() {
    # Only edit Codex tables when tomllib can verify the complete change.
    "$1" -B -I - "${configs[@]}" <<'PY'
import json, os, re, sys, tempfile
from pathlib import Path

try:
    import tomllib
except ImportError:
    tomllib = None

name = "gemini-subagent"

def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result

def clean(path):
    if path.suffix == ".toml" and tomllib is None:
        print(f"Warning: Preserved {path} (tomllib requires Python 3.11+). "
              f"Please remove [mcp_servers.{name}] and its subtables manually if present.", file=sys.stderr)
        return
    original = path.read_bytes().decode("utf-8")
    if not original.strip():
        return
    if path.suffix == ".toml":
        doc = tomllib.loads(original)
        servers = doc.get("mcp_servers", {})
        if not isinstance(servers, dict) or name not in servers:
            return
        del servers[name]
        kept = []
        section = []
        skip = False
        for line in re.findall(r'[^\n]*\n|[^\n]+', original):
            if line.lstrip(" \t").startswith("["):
                try:
                    header = tomllib.loads(line)
                    # A header inside a multiline value leaves the preceding section incomplete.
                    tomllib.loads("".join(section))
                except tomllib.TOMLDecodeError:
                    pass
                else:
                    if not skip:
                        kept.extend(section)
                    section = []
                    table = header.get("mcp_servers")
                    skip = isinstance(table, dict) and name in table
            section.append(line)
        if not skip:
            kept.extend(section)
        output = "".join(kept)
        after = tomllib.loads(output)
        if not servers and "mcp_servers" not in after:
            doc.pop("mcp_servers")
        if after != doc:
            raise ValueError("unsupported TOML layout")
    else:
        doc = json.loads(original, object_pairs_hook=unique)
        if not isinstance(doc, dict):
            raise ValueError("JSON root must be an object")
        servers = doc.get("mcpServers")
        if servers is None:
            return
        if not isinstance(servers, dict):
            raise ValueError("mcpServers must be an object")
        if name not in servers:
            return
        del servers[name]
        output = json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
        try:
            f.write(output)
            f.close()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)

failed = False
for path in map(Path, sys.argv[1:]):
    if path.is_file():
        try:
            clean(path)
        except (OSError, ValueError, TypeError, AttributeError) as error:
            print(f"Preserved {path}, inspect manually: {error}", file=sys.stderr)
            failed = True
sys.exit(int(failed))
PY
}
status=0
if (( ALL )); then
    printf 'Remove only gemini-subagent MCP entry if present in %s\n' "${configs[@]}"
    if (( ! DRY )); then
        clean_configs "$PY_BIN" || status=1
    fi
    for root in "${skills[@]}"; do run rm -rf "$root/gemini-subagent"; done
    vm_target="gui/$UID/com.local.gemini-subagent.vm"
    if (( ! VM && ! DRY )) && launchctl print "$vm_target" >/dev/null 2>&1; then
        if [[ -d "$STATE/logs" && ! -L "$STATE/logs" ]]; then
            printf 'Warning: com.local.gemini-subagent.vm is still loaded; preserving %s (re-run with --vm to unload it)\n' "$STATE/logs" >&2
            for entry in "$STATE"/* "$STATE"/.[!.]* "$STATE"/..?*; do
                [[ -e "$entry" || -L "$entry" ]] || continue
                [[ "$entry" == "$STATE/logs" ]] && continue
                run rm -rf "$entry"
            done
        else
            printf 'Warning: com.local.gemini-subagent.vm is still loaded (re-run with --vm to unload it)\n' >&2
            run rm -rf "$STATE"
        fi
    else
        run rm -rf "$STATE"
    fi
    if (( VM )); then
        run rm -f "$VM_CONFIG"
    fi
fi
run rm -rf "$DIR"
exit "$status"
