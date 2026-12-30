#!/bin/bash
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1

OFFLINE=1
SKIP_WHEEL=0

REPO_ROOT=$(cd -P -- "$(dirname "$0")/.." && pwd -P)
cd "$REPO_ROOT"
source scripts/common.sh

while (( $# )); do
    case "$1" in
        --online) OFFLINE=0 ;;
        --offline) OFFLINE=1 ;;
        --skip-wheel) SKIP_WHEEL=1 ;;
        -h|--help)
            echo 'Usage: scripts/check.sh [--offline|--online] [--skip-wheel]'
            exit 0
            ;;
        *) die "Unknown option: $1" ;;
    esac
    shift
done

uv_offline=()
if (( OFFLINE )); then uv_offline=(--offline); fi

TMPDIR_WORK=$(mktemp -d "${TMPDIR:-/tmp}/gemini-subagent-check.XXXXXX")
cleanup() { rm -rf "$TMPDIR_WORK"; }
trap cleanup EXIT

step() { printf '\n==> %s\n' "$*"; }

step "1/7 Ruff lint"
uv run --frozen --group lint --group dev ${uv_offline[@]+"${uv_offline[@]}"} ruff check src tests

step "2/7 Shell syntax (bash -n)"
for script in install.sh uninstall.sh scripts/common.sh scripts/check.sh; do bash -n "$script"; done

step "3/7 Swift AX helper compile (-warnings-as-errors) & self-tests"
HELPER_SWIFT_SOURCES=(
    src/gemini_subagent/subagent/native/ax_confirm.swift
    src/gemini_subagent/subagent/native/ax_core.swift
    src/gemini_subagent/subagent/native/ax_helper.swift
    src/gemini_subagent/subagent/native/ax_ui.swift
)
swiftc -O -warnings-as-errors -parse-as-library -framework Cocoa -framework ApplicationServices \
    "${HELPER_SWIFT_SOURCES[@]}" \
    -o "$TMPDIR_WORK/ax_helper_prod"
swiftc -O -warnings-as-errors -D AX_HELPER_SELF_TEST -framework Cocoa -framework ApplicationServices \
    "${HELPER_SWIFT_SOURCES[@]}" \
    tests/native/ax_helper_selftest.swift \
    -o "$TMPDIR_WORK/ax_helper"
export GEMINI_SUBAGENT_TEST_SWIFT_HELPER="$TMPDIR_WORK/ax_helper"
"$TMPDIR_WORK/ax_helper" self-test-tool-confirmation

step "4/7 C launcher compile-time pin guard & -Werror build"
if clang -O2 -Wall -Wextra -Werror \
    src/gemini_subagent/subagent/native/launcher.c \
    -o "$TMPDIR_WORK/launcher_bad" 2>/dev/null; then
    die "launcher.c compiled without GEMINI_SUBAGENT_DAEMON_BIN_LITERAL!"
fi
clang -O2 -Wall -Wextra -Werror \
    -DGEMINI_SUBAGENT_DAEMON_BIN_LITERAL='"/usr/bin/true"' \
    -DGEMINI_SUBAGENT_HELPER_BIN_LITERAL='"/usr/bin/true"' \
    src/gemini_subagent/subagent/native/launcher.c \
    -o "$TMPDIR_WORK/launcher_ok"

step "5/7 Host-plane import isolation"
uv run --frozen --group lint --group dev ${uv_offline[@]+"${uv_offline[@]}"} python -c \
    "import sys, gemini_subagent.host.mcp_server, gemini_subagent.host.worker; assert 'gemini_subagent.subagent' not in sys.modules, 'host plane imported subagent!'; assert 'gemini_subagent.vm_bridge' not in sys.modules, 'host plane imported vm_bridge!'"

step "6/7 Pytest full suite"
uv run --frozen --group lint --group dev ${uv_offline[@]+"${uv_offline[@]}"} pytest -q

if (( ! SKIP_WHEEL )); then
    step "7/7 Wheel build & packaged asset verification"
    case "${UV_NO_BUILD_ISOLATION:-}" in
        1|true|TRUE|yes|YES) use_hatchling=$OFFLINE ;;
        *) use_hatchling=0 ;;
    esac
    if (( use_hatchling )); then
        # A provisioned offline environment can run the project's backend without resolving build dependencies.
        uv run --frozen --group lint --group dev --offline python -m hatchling build -t wheel -d "$TMPDIR_WORK/dist"
    else
        uv build --wheel ${uv_offline[@]+"${uv_offline[@]}"} --out-dir "$TMPDIR_WORK/dist"
    fi
    uv run --frozen --group lint --group dev ${uv_offline[@]+"${uv_offline[@]}"} python -c '
import glob, sys, tomllib, zipfile
from pathlib import Path
import gemini_subagent
version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
assert version == gemini_subagent.__version__, f"Version mismatch: {version} != {gemini_subagent.__version__}"
wheels = glob.glob(sys.argv[1] + "/*.whl")
assert len(wheels) == 1, f"Expected 1 wheel, got {wheels}"
with zipfile.ZipFile(wheels[0]) as zf:
    names = set(zf.namelist())
required = {
    "gemini_subagent/skills/gemini-subagent/SKILL.md",
    "gemini_subagent/subagent/native/ax_confirm.swift",
    "gemini_subagent/subagent/native/ax_core.swift",
    "gemini_subagent/subagent/native/ax_helper.swift",
    "gemini_subagent/subagent/native/ax_ui.swift",
    "gemini_subagent/subagent/native/launcher.c",
    "gemini_subagent/subagent/daemon.plist.example",
    "gemini_subagent/host/worker.plist.example",
}
missing = sorted(required - names)
assert not missing, f"Wheel missing required assets: {missing}"
print(f"Verified wheel {wheels[0]} ({len(names)} entries)")
' "$TMPDIR_WORK/dist"
else
    step "7/7 Wheel build skipped (--skip-wheel)"
fi

printf '\nALL CHECKS PASSED\n'
