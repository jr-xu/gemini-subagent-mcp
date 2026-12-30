"""Standalone installer, uninstaller and release checks with local command fixtures."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from conftest import APFS_PATHS, SHARED_PATHS, snapshot

PROJECT = Path(__file__).resolve().parents[1]
INSTALLED = (PROJECT / ".gemini-subagent-install").is_file()
COMMON = "common.sh" if INSTALLED else "scripts/common.sh"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS stock /usr/bin/python3 & launchctl")
@pytest.mark.parametrize("stock_python", [True, False])
def test_uninstall_sh_zero_byte_json_and_multiline_toml(tmp_path, stock_python):
    fake_home = tmp_path / "home"
    install_dir = fake_home / "custom-install"
    install_dir.mkdir(parents=True)
    (install_dir / ".gemini-subagent-install").write_bytes(b"")
    (fake_home / ".local/bin").mkdir(parents=True)
    (fake_home / "Library/LaunchAgents").mkdir(parents=True)
    (fake_home / "Library/LaunchAgents/com.local.gemini-subagent.daemon.plist").write_text("plist")
    (fake_home / ".local/state/gemini-subagent").mkdir(parents=True)

    # 0-byte Antigravity mcp_config.json + populated Claude/Cursor JSON + tricky multiline Codex TOML.
    (fake_home / ".gemini/config").mkdir(parents=True)
    (fake_home / ".gemini/config/mcp_config.json").write_bytes(b"")
    (fake_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"gemini-subagent": {"command": "x"}, "keep": {"command": "y"}}})
    )
    (fake_home / ".cursor").mkdir(parents=True)
    (fake_home / ".cursor/mcp.json").write_text(
        json.dumps({"mcpServers": {"gemini-subagent": {"command": "x"}}})
    )
    codex_path = fake_home / ".codex/config.toml"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text(
        '''developer_instructions = """
[mcp_servers.gemini-subagent]
not_a_table = true
"""
other_note = \'\'\'
[mcp_servers.gemini-subagent.env]
ALSO_DECOY = "1"
\'\'\'

[mcp_servers."gemini-subagent"]
command = "/tmp/mcp"
args = []

[mcp_servers."gemini-subagent".env]
PATH = "/usr/bin"

[mcp_servers.other]
command = "/usr/bin/other"
''',
        encoding="utf-8",
    )

    # Fake launchctl where `print` succeeds but `bootout` exits 3 (already unloaded race).
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_launchctl = fake_bin / "launchctl"
    fake_launchctl.write_text('#!/bin/sh\nif [ "$1" = "print" ]; then exit 0; fi\nexit 3\n')
    fake_launchctl.chmod(0o755)

    original = codex_path.read_bytes()
    if not stock_python:
        (fake_bin / "python3").symlink_to(sys.executable)
    # Otherwise only the macOS interpreter is on PATH.
    env = {"HOME": str(fake_home), "TMPDIR": str(tmp_path), "PATH": f"{fake_bin}:/usr/bin:/bin", "UID": str(os.getuid())}
    uninstall_sh = PROJECT / "uninstall.sh"
    res = subprocess.run(
        ["/bin/bash", str(uninstall_sh), "--dir", f"{install_dir}///", "--all"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert not install_dir.exists()
    assert not (fake_home / ".local/state/gemini-subagent").exists()
    assert not (fake_home / "Library/LaunchAgents/com.local.gemini-subagent.daemon.plist").exists()
    assert (fake_home / ".gemini/config/mcp_config.json").read_bytes() == b""
    assert json.loads((fake_home / ".claude.json").read_text()) == {"mcpServers": {"keep": {"command": "y"}}}
    assert json.loads((fake_home / ".cursor/mcp.json").read_text()) == {"mcpServers": {}}
    if stock_python and subprocess.run(
        ["/usr/bin/python3", "-I", "-B", "-c", "import tomllib"], env=env, capture_output=True
    ).returncode:
        assert codex_path.read_bytes() == original
        assert "tomllib" in res.stderr and "manually" in res.stderr
        return
    parsed_codex = tomllib.loads(codex_path.read_text(encoding="utf-8"))
    assert "gemini-subagent" not in parsed_codex["mcp_servers"]
    assert parsed_codex["mcp_servers"]["other"] == {"command": "/usr/bin/other"}
    assert "[mcp_servers.gemini-subagent]" in parsed_codex["developer_instructions"]
    assert "[mcp_servers.gemini-subagent.env]" in parsed_codex["other_note"]


def executable(path, body):
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
    path.chmod(0o700)


@pytest.fixture(scope="session")
def script_project(tmp_path_factory):
    # install.sh correctly refuses to install under its own tests/ tree.
    base = tmp_path_factory.getbasetemp()
    if not base.is_relative_to(PROJECT / "tests"):
        return PROJECT
    checkout = tmp_path_factory.mktemp("checkout")
    for name in ("install.sh", "uninstall.sh", "pyproject.toml", "uv.lock", "README.md", "SECURITY.md", "CONTRACTS.md", "LICENSE"):
        shutil.copyfile(PROJECT / name, checkout / name)
    temp_tree = base.relative_to(PROJECT / "tests").parts[0]
    ignore = shutil.ignore_patterns(".*", "__pycache__", temp_tree)
    if INSTALLED:
        shutil.copyfile(PROJECT / COMMON, checkout / COMMON)
        (checkout / ".gemini-subagent-install").touch()
    else:
        shutil.copytree(PROJECT / "scripts", checkout / "scripts")
    for name in ("src", "tests", "skills"):
        shutil.copytree(PROJECT / name, checkout / name, ignore=ignore)
    return checkout


@pytest.fixture(scope="session")
def script_tools(tmp_path_factory):
    # Reuse immutable executables. Individual tests replace only their own links.
    tools = tmp_path_factory.mktemp("script-tools")
    executable(tools / "uname", 'if [ "$1" = -s ]; then echo Darwin; else echo arm64; fi')
    executable(tools / "launchctl", 'echo "$*" >> "$HOME/launchctl.log"; exit 1')
    executable(tools / "xcode-select", 'touch "$HOME/xcode-probed"; exit 1')
    executable(
        tools / "uv",
        """if [ "$1" = python ]; then
    [ "$2" = find ] && [ -n "$UV_TEST_PYTHON" ] || exit 1
    printf '%s\\n' "$*" >> "$HOME/find.log"
    if [ -n "${VIRTUAL_ENV+x}${UV_PROJECT_ENVIRONMENT+x}" ]; then
        echo "${VIRTUAL_ENV:-$UV_PROJECT_ENVIRONMENT}/bin/python3"
        exit 0
    fi
    case " $* " in
        *" --system "*) echo "$UV_TEST_PYTHON" ;;
        *) echo "$PWD/.venv/bin/python3" ;;
    esac
    exit 0
fi
if [ "$1" = run ]; then
    printf '%s\\n' "$@" >> "$HOME/run.log"
    exit 0
fi
[ "$1" = sync ]
mkdir -p .venv/bin
ln -sfn "$TEST_CLI" .venv/bin/gemini-subagent
touch .venv/bin/gemini-subagent-mcp .venv/bin/gemini-subagent-host-mcp""",
    )
    executable(tools / "test-cli", """if [ "$1" = doctor ]; then exit "$DOCTOR_EXIT"; fi
printf '%s\\n' "$@" >> "$HOME/service-args"
""")
    executable(tools / "without-tomllib", """if [ "$3" = "-" ]; then
    shift 3
    exec "$TEST_PYTHON" -I -B -c 'import sys; sys.modules["tomllib"] = None; exec(sys.stdin.read())' "$@"
fi
exec "$TEST_PYTHON" "$@"
""")
    return tools


@pytest.fixture
def script_env(tmp_path, script_project, script_tools):
    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in ("rsync", "dirname", "mkdir", "touch", "ln", "grep", "rm", "env", "cat", "chmod", "readlink"):
        real = shutil.which(tool)
        assert real is not None
        (tools / tool).symlink_to(real)
    (tools / "python3").symlink_to(sys.executable)
    for tool in script_tools.iterdir():
        (tools / tool.name).symlink_to(tool)
    return {
        "HOME": str(home), "TMPDIR": str(tmp_path), "PATH": str(tools), "TEST_PROJECT": str(script_project),
        "UV_TEST_PYTHON": "", "DOCTOR_EXIT": "0", "TEST_CLI": str(script_tools / "test-cli"),
    }


def run_script(env, script, *args, code=0):
    result = subprocess.run(
        ["/bin/bash", str(Path(env["TEST_PROJECT"]) / script), *map(str, args)], env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == code, result.stderr + result.stdout
    return result


def test_installed_scripts_work_without_development_gate(tmp_path, script_env):
    dest = tmp_path / "installed copy"
    run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--no-service")
    assert (dest / "common.sh").read_bytes() == (PROJECT / COMMON).read_bytes()
    assert not (dest / "scripts").exists()
    run_script(script_env, dest / "install.sh", "--help")
    run_script(script_env, dest / "uninstall.sh", "--dir", dest)
    assert not dest.exists()


def test_install_sh_role_host_no_compilers_and_no_service_exit_zero(tmp_path, script_env):
    dest = tmp_path / "installed"
    args = ("--role", "host", "--dir", f"{dest}///")
    before = snapshot(tmp_path)
    dry = run_script(script_env, "install.sh", *args, "--dry-run")
    assert "swiftc" not in dry.stdout and "clang" not in dry.stdout and snapshot(tmp_path) == before
    failed = run_script(script_env, "install.sh", "--role", "subagent", "--dir", dest, code=1)
    assert "Missing swiftc" in failed.stderr and not dest.exists()

    script_env["DOCTOR_EXIT"] = "1"
    run_script(script_env, "install.sh", *args, "--no-service")
    assert (dest / ".gemini-subagent-install").is_file()
    assert not (Path(script_env["HOME"]) / "xcode-probed").exists()
    regular_file = tmp_path / "not_a_dir"
    regular_file.touch()
    bad = run_script(script_env, "install.sh", "--role", "host", "--dir", regular_file, code=1)
    assert "not a directory" in bad.stderr and "Traceback" not in bad.stderr


@pytest.mark.parametrize("role", ["host", "subagent", "all"])
def test_install_sh_frozen_tests_and_allowed_roots(tmp_path, script_env, role):
    home = Path(script_env["HOME"])
    if role != "host":
        for compiler in ("swiftc", "clang"):
            executable(Path(script_env["PATH"]) / compiler, "exit 99")
    roots = f"{tmp_path}/project A:{tmp_path}/project B"
    option = ["--allowed-roots", roots] if role != "subagent" else []
    offline = ["--offline"] if role != "all" else []
    run_script(script_env, "install.sh", "--role", role, "--dir", tmp_path / "installed", "--test", *offline, *option)
    tests = ["tests/test_host_core.py", "tests/test_mcp_common.py"] if role == "host" else []
    assert (home / "run.log").read_text().splitlines() == ["run", "--frozen", "--group", "dev", *offline, "pytest", "-q", *tests]
    assert (home / "service-args").read_text().splitlines() == ["install-service", "--role", role, *option]


def test_install_sh_rejects_invalid_role_options_before_sync(tmp_path, script_env):
    dest = tmp_path / "installed"
    before = snapshot(tmp_path)
    cases = [
        ("host", "--codesign-identity", "-"),
        ("host", "--allowed-roots", "relative"),
        ("all", "--allowed-roots", f"{tmp_path}:relative"),
        ("subagent", "--allowed-roots", str(tmp_path)),
        ("host", "--allowed-roots", str(tmp_path), "--no-service"),
        ("subagent", "--codesign-identity", "-", "--no-service"),
    ]
    for roots in ("/a/../b", "/a:/b/..", "/a/..:/b", "/a/..  ", "/a\nb", "/a\rb", "/a\tb", "/a\x01b", "/a\x7fb"):
        cases.append(("host", "--allowed-roots", roots))
    for identity in ("", " \t ", "Cert\n", "A\rB"):
        cases.append(("subagent", "--codesign-identity", identity))
    for role, option, *values in cases:
        result = run_script(script_env, "install.sh", "--dir", dest, "--role", role, option, *values, code=1)
        assert option in result.stderr
        assert not dest.exists() and snapshot(tmp_path) == before


def test_install_sh_upgrade_preserves_artifacts_path_and_identity(tmp_path, script_env):
    home = Path(script_env["HOME"])
    tools = Path(script_env["PATH"])
    for compiler in ("swiftc", "clang"):
        executable(tools / compiler, "exit 99")
    dest = tmp_path / "custom install"
    args = ("--dir", dest, "--add-path", "--offline")
    run_script(script_env, "install.sh", *args, "--codesign-identity", "--dry-run", code=1)
    adhoc = run_script(script_env, "install.sh", *args, "--codesign-identity", "-", "--dry-run")
    assert "--codesign-identity -" in adhoc.stdout
    signed = run_script(script_env, "install.sh", *args, "--codesign-identity", "Local Dev Cert")
    assert "uv sync --frozen --offline" in signed.stdout
    service = home / "service-args"
    assert service.read_text().splitlines() == ["install-service", "--role", "subagent", "--codesign-identity", "Local Dev Cert"]
    service.unlink()
    artifacts = [
        "src/gemini_subagent/subagent/native/.gemini-ax-helper.build.lock",
        "GeminiSubagent.app/Contents/Info.plist", "gemini-ax-helper", "gemini-ax-helper.sha256",
        "gemini-subagent-launcher.sha256", "gemini-subagent-launcher.identity", ".venv/keep",
    ]
    for name in artifacts:
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    profiles = [home / ".zshrc", home / ".zprofile"]
    initial = [p.read_text() for p in profiles]
    assert all(content.count("export PATH=") == 1 for content in initial)
    run_script(script_env, "install.sh", *args)
    assert service.read_text().splitlines() == ["install-service", "--role", "subagent"]
    assert all((dest / name).read_text() == name for name in artifacts)
    assert [p.read_text() for p in profiles] == initial


def test_install_dry_run_rejects_unsafe_targets(tmp_path, script_env):
    shared = Path(script_env["HOME"]) / ".local/share"
    unmanaged = tmp_path / "unmanaged"
    unmanaged.mkdir()
    (unmanaged / "data").touch()
    before = snapshot(tmp_path)
    for dest in (Path("/"), shared, unmanaged):
        result = run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--dry-run", code=1)
        assert "rsync -a --delete" not in result.stdout and snapshot(tmp_path) == before


@pytest.mark.parametrize("name", [".venv", ".gemini-subagent-install"])
def test_install_dry_run_rejects_unsafe_links(tmp_path, script_env, name):
    dest = tmp_path / "installed"
    dest.mkdir()
    marker = tmp_path / "marker"
    marker.touch()
    if name == ".venv":
        (dest / ".gemini-subagent-install").touch()
    (dest / name).symlink_to(tmp_path if name == ".venv" else marker)
    before = snapshot(tmp_path)
    result = run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--dry-run", code=1)
    assert "Unsafe installation links" in result.stderr
    assert "rsync -a --delete" not in result.stdout and snapshot(tmp_path) == before


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
@pytest.mark.parametrize("following", ["", "keep = 1\n"])
def test_uninstall_preserves_unicode_separators_in_comments(script_env, separator, following):
    config = Path(script_env["HOME"]) / ".codex/config.toml"
    config.parent.mkdir()
    kept = f"# keep{separator}[mcp_servers.gemini-subagent]\n{following}"
    config.write_text(kept + '[mcp_servers.gemini-subagent]\ncommand = "old"\n', encoding="utf-8")
    run_script(script_env, "uninstall.sh", "--all")
    assert config.read_bytes() == kept.encode("utf-8")


def test_install_and_uninstall_sh_reject_unsafe_targets(tmp_path, script_env):
    home = Path(script_env["HOME"])
    unmanaged = tmp_path / "unmanaged"
    unmanaged.mkdir()
    (unmanaged / "valuable").touch()
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".gemini-subagent-install").touch()
    link = tmp_path / "link"
    link.symlink_to(managed)
    bus = home / ".local/state/gemini-bus"
    bus.mkdir(parents=True)
    (bus / ".gemini-subagent-install").touch()
    (bus / "bus.db").touch()
    (home / ".gemini-subagent-install").touch()
    source = tmp_path / "checkout"
    (source / "src/gemini_subagent").mkdir(parents=True)
    (source / "src/gemini_subagent/cli.py").touch()
    shutil.copyfile(PROJECT / "install.sh", source / "install.sh")
    (source / "scripts").mkdir()
    shutil.copyfile(PROJECT / COMMON, source / "scripts/common.sh")
    before = snapshot(tmp_path)
    for dest in (home, unmanaged, link, bus, link / "child"):
        run_script(script_env, "install.sh", "--role", "host", "--dir", dest, code=1)
        run_script(script_env, "uninstall.sh", "--dir", dest, "--all", code=1)
    dry_bus = run_script(script_env, "uninstall.sh", "--dir", tmp_path / "GEMINI-BUS/sub", "--dry-run", code=1)
    assert "Unsafe installation directory" in dry_bus.stderr
    run_script(script_env, source / "install.sh", "--role", "host", "--dir", source, code=1)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("script", ["install.sh", "uninstall.sh"])
def test_shared_and_bus_ancestors_never_managed(tmp_path, script_env, script):
    shared = (
        *SHARED_PATHS, ".config", ".config/gemini-subagent", ".gemini/config", ".gemini/config/mcp_config.json",
        ".codex", ".codex/config.toml", ".claude.json", ".cursor/mcp.json",
        ".agents/skills", ".codex/skills", ".claude/skills", ".cursor/skills",
    )
    cases = [(path, "custom/data") for path in shared]
    if sys.platform == "darwin":
        aliases = (*APFS_PATHS, ".CODEX", ".AGENTS/skills")
        cases.extend((path, "CAFE\u0301/data") for path in aliases)

    # Separate homes keep ancestors empty and prevent one rejection from masking another.
    args = []
    for index, (relative, bus) in enumerate(cases):
        home = tmp_path / f"home-{index}"
        target = home / relative
        target.mkdir(parents=True)
        if script == "uninstall.sh":
            (target / ".gemini-subagent-install").touch()
            (target / "gemini-bus").mkdir()
            (target / "gemini-bus/bus.db").write_bytes(b"protected")
        args.extend((home, home / bus, target))

    # One Bash loop per script. The subshell preserves $0 and isolates errexit and exit.
    loop = """
    while (( $# )); do
        export HOME="$1" GEMINI_BUS_DIR="$2"
        target="$3"
        shift 3
        args=(--dir "$target")
        if [[ $0 == */install.sh ]]; then args+=(--role host); fi
        output=$(source "$0" "${args[@]}" 2>&1)
        status=$?
        if [[ $status != 1 || ( $output != *"Unsafe installation directory"* &&
                                $output != *"Refusing to remove a shared directory"* ) ]]; then
            echo "$target: unexpected exit $status: $output" >&2
            exit 1
        fi
    done
    """
    before = snapshot(tmp_path)
    result = subprocess.run(
        ["/bin/bash", "-c", loop, Path(script_env["TEST_PROJECT"]) / script, *args],
        env=script_env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("script", ["install.sh", "uninstall.sh"])
def test_standalone_script_rejects_bus_ancestor(tmp_path, script_env, script):
    target = Path(script_env["HOME"]) / "custom"
    target.mkdir()
    script_env["GEMINI_BUS_DIR"] = str(target / "data")
    if script == "uninstall.sh":
        (target / ".gemini-subagent-install").touch()
    before = snapshot(tmp_path)
    args = ["--role", "host"] if script == "install.sh" else []
    result = run_script(script_env, script, *args, "--dir", target, code=1)
    assert "Unsafe installation directory" in result.stderr
    assert snapshot(tmp_path) == before


def test_scripts_reject_redirected_venv_python(tmp_path, script_env):
    dest = tmp_path / "installed"
    (dest / ".venv/bin").mkdir(parents=True)
    (dest / ".gemini-subagent-install").touch()
    other = tmp_path / "unrelated-command"
    executable(other, 'touch "$HOME/unexpected"')
    (dest / ".venv/bin/python").symlink_to(other)
    run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--no-service")
    run_script(script_env, "uninstall.sh", "--dir", dest)
    assert not (Path(script_env["HOME"]) / "unexpected").exists()


def test_scripts_use_uv_then_managed_python_without_clt(tmp_path, script_env):
    tools = Path(script_env["PATH"])
    home = Path(script_env["HOME"])
    (tools / "python3").unlink()
    (tools / "python3").symlink_to("/usr/bin/python3")
    script_env["UV_TEST_PYTHON"] = sys.executable
    dest = tmp_path / "installed"
    run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--no-service")
    (dest / ".venv/bin/python").symlink_to(sys.executable)
    (tools / "uv").unlink()
    run_script(script_env, "uninstall.sh", "--dir", dest, "--all")
    assert not dest.exists() and not (home / "xcode-probed").exists()


def test_scripts_uv_find_ignores_untrusted_venvs(tmp_path, script_env, monkeypatch):
    tools = Path(script_env["PATH"])
    home = Path(script_env["HOME"])
    (tools / "python3").unlink()
    (tools / "python3").symlink_to("/usr/bin/python3")
    monkeypatch.chdir(tmp_path)
    for venv in (".venv", "active"):
        binary = tmp_path / venv / "bin/python3"
        binary.parent.mkdir(parents=True)
        executable(binary, 'touch "$HOME/unexpected"; exit 1')
    script_env.update(
        UV_TEST_PYTHON=sys.executable, VIRTUAL_ENV=str(tmp_path / "active"), UV_PROJECT_ENVIRONMENT=str(tmp_path / ".venv")
    )
    dest = tmp_path / "installed"
    run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--no-service")
    run_script(script_env, "uninstall.sh", "--dir", dest)
    assert (home / "find.log").read_text().splitlines() == [
        "python find --offline --system --managed-python --no-project --no-config"
    ] * 2
    assert not (home / "unexpected").exists() and not (home / "xcode-probed").exists()


@pytest.mark.parametrize("all_configs", [False, True])
def test_uninstall_sh_scope_and_dry_run(tmp_path, script_env, all_configs):
    home = Path(script_env["HOME"])
    dest = tmp_path / "installed"
    run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--no-service")
    external = home / ".local/bin/gemini-subagent-mcp"
    external.unlink()
    external.symlink_to(home / "unrelated")
    state = home / ".local/state/gemini-subagent"
    bus = home / ".local/state/gemini-bus/bus.db"
    skill = home / ".agents/skills/gemini-subagent"
    for folder in (state, bus.parent, skill):
        folder.mkdir(parents=True)
    bus.write_bytes(b"protected")
    config = home / ".codex/config.toml"
    config.parent.mkdir()
    keep = '# untouched\n[mcp_servers.keep]\ncommand = "keep"\n'
    config.write_text(keep + '[mcp_servers.gemini-subagent]\ncommand = "old"\n[mcp_servers.gemini-subagent.env]\nX="1"\n')
    claude = home / ".claude.json"
    claude.write_text('{"mcpServers":{"keep":{},"gemini-subagent":{}}}')
    args = ["--dir", dest]
    if all_configs:
        args.append("--all")
    before = snapshot(tmp_path)
    run_script(script_env, "uninstall.sh", *args, "--dry-run")
    assert snapshot(tmp_path) == before
    run_script(script_env, "uninstall.sh", *args)
    assert not dest.exists() and not (home / ".local/bin/gemini-subagent").is_symlink()
    assert external.is_symlink() and external.readlink() == home / "unrelated"
    assert bus.read_bytes() == b"protected"
    assert state.exists() == skill.exists() == (not all_configs)
    assert (config.read_text() == keep) == all_configs
    assert ("gemini-subagent" in json.loads(claude.read_text())["mcpServers"]) == (not all_configs)
    assert not (home / "xcode-probed").exists()


@pytest.mark.parametrize("relative, original", [
    (".codex/config.toml", 'invalid = ???\n[mcp_servers.gemini-subagent]\ncommand = "old"\n'),
    (".claude.json", "{bad json"),
])
def test_uninstall_sh_preserves_malformed_config(script_env, relative, original):
    path = Path(script_env["HOME"]) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(original)
    result = run_script(script_env, "uninstall.sh", "--all", code=1)
    assert "Preserved" in result.stderr and path.read_text() == original


def test_uninstall_sh_without_tomllib_fails_closed(script_env):
    # Exercise the Python 3.9 path even when the local interpreter includes tomllib.
    python = Path(script_env["PATH"]) / "python3"
    python.unlink()
    script_env["TEST_PYTHON"] = sys.executable
    python.symlink_to(python.with_name("without-tomllib"))
    path = Path(script_env["HOME"]) / ".codex/config.toml"
    path.parent.mkdir()
    original = b'[mcp_servers.gemini-subagent]\r\ncommand = "old"\r\n'
    path.write_bytes(original)
    before = path.stat()
    result = run_script(script_env, "uninstall.sh", "--all")
    assert path.read_bytes() == original
    assert path.stat().st_ino == before.st_ino and path.stat().st_mtime_ns == before.st_mtime_ns
    assert str(path) in result.stderr and "tomllib" in result.stderr and "3.11" in result.stderr
    assert "manually" in result.stderr and "[mcp_servers.gemini-subagent]" in result.stderr


@pytest.fixture(scope="session")
def check_tools(tmp_path_factory):
    tools = tmp_path_factory.mktemp("check-tools")
    executable(tools / "clang", 'case "$*" in *-DGEMINI_SUBAGENT_DAEMON_BIN_LITERAL=*) exit 0 ;; *) exit 1 ;; esac')
    executable(tools / "swiftc", 'for output do :; done\nprintf "#!/bin/sh\\nexit 0\\n" > "$output"\nchmod +x "$output"')
    executable(tools / "uv", """if [ "$1" = run ]; then
    shift
    for arg do
        if [ "$arg" = pytest ]; then [ -x "$GEMINI_SUBAGENT_TEST_SWIFT_HELPER" ]; fi
        printf '%s ' "$arg" >> "$HOME/uv.log"
        case "$arg" in ruff|pytest|python) break ;; esac
    done
    echo >> "$HOME/uv.log"
elif [ "$1" = build ]; then
    printf '%s\\n' "$@" >> "$HOME/build.log"
fi""")
    return tools


@pytest.fixture
def check_env(script_env, check_tools):
    tools = Path(script_env["PATH"])
    for command in ("bash", "mktemp"):
        (tools / command).symlink_to(shutil.which(command))
    (tools / "uv").unlink()
    for tool in check_tools.iterdir():
        (tools / tool.name).symlink_to(tool)
    return script_env


@pytest.mark.skipif(INSTALLED, reason="Development gate is not installed")
def test_check_sh_rejects_unpinned_launcher(check_env):
    clang = Path(check_env["PATH"]) / "clang"
    clang.unlink()
    executable(clang, "exit 0")
    result = run_script(check_env, "scripts/check.sh", code=1)
    assert "4/7" in result.stdout and "5/7" not in result.stdout
    assert "launcher.c compiled without GEMINI_SUBAGENT_DAEMON_BIN_LITERAL!" in result.stderr


@pytest.mark.skipif(INSTALLED, reason="Development gate is not installed")
@pytest.mark.parametrize("mode", ["--offline", "--online"])
def test_check_sh_keeps_lint_and_frozen_lock(check_env, mode):
    # Exercise both shell branches without running a real uv sync, build or network operation.
    run_script(check_env, "scripts/check.sh", mode)
    calls = [line.split() for line in (Path(check_env["HOME"]) / "uv.log").read_text().splitlines()]
    assert [call[-1] for call in calls] == ["ruff", "python", "pytest", "python"]
    for call in calls:
        assert "--frozen" in call and ("--offline" in call) == (mode == "--offline")
        assert call[call.index("--group") + 1] == "lint"
        if call[-1] == "pytest":
            assert any(pair == ("--group", "dev") for pair in zip(call[:-1], call[1:], strict=True))
    build = (Path(check_env["HOME"]) / "build.log").read_text().splitlines()
    offline = ["--offline"] if mode == "--offline" else []
    assert build[:-1] == ["build", "--wheel", *offline, "--out-dir"]
    assert Path(build[-1]).name == "dist"


def test_install_sh_no_service_skips_compilers_unless_test(tmp_path, script_env):
    dest = tmp_path / "vm_host_cli"
    # Default role (subagent) with --no-service and without --test succeeds without swiftc/clang.
    dry = run_script(script_env, "install.sh", "--no-service", "--dir", dest, "--dry-run")
    assert "swiftc" not in dry.stdout and "clang" not in dry.stdout
    result = run_script(script_env, "install.sh", "--no-service", "--dir", dest)
    assert "Accessibility" not in result.stdout and f"{dest}/GeminiSubagent.app" not in result.stdout
    for command in ("setup-agent --agent all --vm", "install-vm-service", "vm-doctor --strict"):
        assert f"gemini-subagent {command}" in result.stdout
    assert (dest / ".gemini-subagent-install").is_file()
    # Adding --test under default role still requires swiftc/clang.
    failed = run_script(script_env, "install.sh", "--no-service", "--test", "--dir", dest, code=1)
    assert "Missing swiftc" in failed.stderr


def test_uninstall_sh_vm_flag_and_loaded_vm_log_preservation(tmp_path, script_env):
    home = Path(script_env["HOME"])
    tools = Path(script_env["PATH"])
    # Fake launchctl reports com.local.gemini-subagent.vm as loaded.
    (tools / "launchctl").unlink()
    executable(
        tools / "launchctl",
        'echo "$*" >> "$HOME/launchctl.log"\n'
        'if [ "$1" = "print" ] && [ "${2##*/}" = "com.local.gemini-subagent.vm" ]; then exit 0; fi\n'
        'if [ "$1" = "bootout" ]; then exit 0; fi\n'
        'exit 1',
    )
    dest = tmp_path / "installed"

    def mark_installed():
        dest.mkdir()
        (dest / ".gemini-subagent-install").touch()

    mark_installed()
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    vm_plist = agents / "com.local.gemini-subagent.vm.plist"
    vm_plist.write_text("vm-plist")
    vm_cfg = home / ".config/gemini-subagent/vm.json"
    vm_cfg.parent.mkdir(parents=True)
    vm_cfg.write_text("{}")
    state = home / ".local/state/gemini-subagent"
    vm_log = state / "logs/vm.launchd.stdout.log"
    vm_log.parent.mkdir(parents=True)
    vm_log.write_text("running vm\n")
    (state / "subagent.db").write_text("db")
    (state / ".hidden").write_text("dot")

    # 1. --all without --vm warns and preserves $STATE/logs while removing other state files.
    res = run_script(script_env, "uninstall.sh", "--dir", dest, "--all")
    assert "com.local.gemini-subagent.vm is still loaded" in res.stderr
    assert vm_log.read_text() == "running vm\n"
    assert not (state / "subagent.db").exists() and not (state / ".hidden").exists()
    assert vm_plist.exists() and vm_cfg.exists()

    # 2. --vm without --all boots out/removes VM plist, keeping state and vm.json.
    mark_installed()
    run_script(script_env, "uninstall.sh", "--dir", dest, "--vm")
    assert not vm_plist.exists() and vm_cfg.exists() and vm_log.exists()
    assert f"bootout gui/{os.getuid()}/com.local.gemini-subagent.vm" in (home / "launchctl.log").read_text()

    # 3. --all --vm --dry-run makes zero changes.
    mark_installed()
    vm_plist.write_text("vm-plist")
    before = snapshot(tmp_path)
    dry = run_script(script_env, "uninstall.sh", "--dir", dest, "--all", "--vm", "--dry-run")
    assert snapshot(tmp_path) == before
    assert "com.local.gemini-subagent.vm" in dry.stdout and "vm.json" in dry.stdout

    # 4. --all --vm refuses symlinked vm.json before deleting anything.
    real_other = tmp_path / "keep_me.json"
    real_other.write_text("precious")
    vm_cfg.unlink()
    vm_cfg.symlink_to(real_other)
    before = snapshot(tmp_path)
    bad = run_script(script_env, "uninstall.sh", "--dir", dest, "--all", "--vm", code=1)
    assert "Refusing redirected or protected path" in bad.stderr
    assert snapshot(tmp_path) == before

    # 5. --all --vm with regular vm.json removes plist, state, and vm.json cleanly.
    vm_cfg.unlink()
    vm_cfg.write_text("{}")
    run_script(script_env, "uninstall.sh", "--dir", dest, "--all", "--vm")
    assert not vm_plist.exists() and not state.exists() and not vm_cfg.exists() and not dest.exists()
    assert real_other.read_text() == "precious"


@pytest.mark.skipif(INSTALLED, reason="Development gate is not installed")
def test_check_sh_import_isolation():
    check_text = (PROJECT / "scripts/check.sh").read_text(encoding="utf-8")
    assert "'gemini_subagent.subagent' not in sys.modules" in check_text
    assert "'gemini_subagent.vm_bridge' not in sys.modules" in check_text


def test_skill_contracts(tmp_path, monkeypatch):
    from gemini_subagent.subagent import mcp_server as sub_mcp

    skill_text = (PROJECT / "skills/gemini-subagent/SKILL.md").read_text(encoding="utf-8")
    assert len(skill_text.splitlines()) <= 40
    assert "vm-doctor" in skill_text
    assert "`gemini-subagent wait --vm <task_ids...> --json`" in skill_text
    assert "`--any`" in skill_text
    assert "`result_path`" in skill_text
    for field in (
        'conv_id=""',
        "guest_doctor.northbound.schema_ready",
        "dual_allowlist.mount_dir",
        "allowlist_intersection.effective_dispatch_roots",
    ):
        assert field in skill_text
    assert "True" not in skill_text and "False" not in skill_text
    for client_specific in ("/run-workflow", "with_budget", "cache_read_tokens"):
        assert client_specific not in skill_text

    # Assert all 6 northbound tool names from subagent/mcp_server.py are documented in SKILL.md.
    tool_names = sorted(tool.name for tool in asyncio.run(sub_mcp.mcp.list_tools()))
    assert len(tool_names) == 6
    for name in tool_names:
        assert name in skill_text

    # Assert documented health keys exist in SKILL.md and match subagent/mcp_server._health().
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "bus"))
    monkeypatch.setattr(
        sub_mcp,
        "_probe",
        lambda cwd: {"ok": True, "mount_dir": str(project), "connected_folders": [str(project)]},
    )
    offline = sub_mcp._health(str(project))
    assert offline["daemon_alive"] is False and offline["ax"]["ok"] is False
    sub_mcp.db.write_daemon_state({
        "heartbeat_at": sub_mcp.db.utc_now_iso(),
        "ax_check": {"ok": True, "ui_warning": "sidebar unavailable"},
    })
    live = sub_mcp._health(str(project))
    assert live["daemon_alive"] is True and live["ax"]["ok"] is True
    assert "ax.ui_warning" in skill_text and live["ax"]["ui_warning"] == "sidebar unavailable"
    documented_health_keys = (
        "db_ok",
        "active_tasks",
        "default_wait_seconds",
        "max_wait_seconds",
        "daemon_alive",
        "ax.ok",
        "dispatch_allowed",
        "dual_allowlist.mount_dir",
        "dual_allowlist.ok",
        "approval_policy.policy",
        "approval_policy.allowlist",
        "approval_policy.max_approvals",
    )
    for dotted in documented_health_keys:
        assert dotted in skill_text
        for health in (offline, live):
            node = health
            for part in dotted.split("."):
                assert isinstance(node, dict) and part in node, f"Missing {dotted} in _health(): {health}"
                node = node[part]

    assert "db_error" in skill_text
    monkeypatch.setattr(sub_mcp.db, "readonly_subagent_snapshot", lambda *a, **kw: (_ for _ in ()).throw(OSError("boom")))
    degraded = sub_mcp._health("")
    assert degraded["db_ok"] is False and "db_error" in degraded


def test_install_sh_rejects_non_arm64_for_subagent_and_all(tmp_path, script_env):
    tools = Path(script_env["PATH"])
    (tools / "uname").unlink()
    executable(tools / "uname", 'if [ "$1" = -s ]; then echo Darwin; else echo x86_64; fi')
    dest = tmp_path / "installed"
    before = snapshot(tmp_path)
    for role in ("subagent", "all"):
        res = run_script(script_env, "install.sh", "--role", role, "--dir", dest, "--no-service", code=1)
        assert "Run natively on Apple Silicon" in res.stderr
    assert snapshot(tmp_path) == before
    # Host-only installation does not require arm64.
    run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--no-service")
    assert (dest / ".gemini-subagent-install").is_file()


@pytest.mark.parametrize("bin_name", ["gemini-subagent", "gemini-subagent-mcp", "gemini-subagent-host-mcp"])
def test_install_sh_refuses_to_overwrite_non_symlink_local_bin(tmp_path, script_env, bin_name):
    home = Path(script_env["HOME"])
    local_bin = home / ".local/bin"
    local_bin.mkdir(parents=True)
    existing = local_bin / bin_name
    existing.write_text("user binary\n")
    dest = tmp_path / "installed"
    before = snapshot(tmp_path)
    res = run_script(script_env, "install.sh", "--role", "host", "--dir", dest, "--no-service", code=1)
    assert f"Refusing to replace {existing}" in res.stderr
    assert snapshot(tmp_path) == before
    assert existing.read_text() == "user binary\n"


@pytest.mark.skipif(INSTALLED, reason="Development gate is not installed")
def test_check_sh_skip_wheel_and_no_build_isolation_offline(check_env):
    tools = Path(check_env["PATH"])
    home = Path(check_env["HOME"])
    (tools / "uv").unlink()
    executable(
        tools / "uv",
        """if [ "$1" = run ]; then
    shift
    for arg do
        printf '%s ' "$arg" >> "$HOME/uv_full.log"
        if [ "$arg" = -c ]; then break; fi
    done
    echo >> "$HOME/uv_full.log"
elif [ "$1" = build ]; then
    printf '%s\\n' "$*" >> "$HOME/build.log"
fi""",
    )

    # 1. --skip-wheel skips both wheel build and wheel verification.
    skip_res = run_script(check_env, "scripts/check.sh", "--offline", "--skip-wheel")
    assert "Wheel build skipped (--skip-wheel)" in skip_res.stdout
    full_calls = (home / "uv_full.log").read_text().splitlines()
    assert len(full_calls) == 3
    assert "ruff check" in full_calls[0] and "pytest -q" in full_calls[2]
    assert not (home / "build.log").exists()

    # 2. Offline builds without isolation use hatchling directly.
    for value in ("true", "1", "TRUE", "yes", "YES"):
        (home / "uv_full.log").unlink()
        check_env["UV_NO_BUILD_ISOLATION"] = value
        run_script(check_env, "scripts/check.sh", "--offline")
        no_iso_calls = (home / "uv_full.log").read_text().splitlines()
        assert len(no_iso_calls) == 5
        assert "python -m hatchling build -t wheel -d " in no_iso_calls[3]
        assert "--offline" in no_iso_calls[3]
        assert not (home / "build.log").exists()

    # 3. --online with UV_NO_BUILD_ISOLATION=true still runs uv build.
    (home / "uv_full.log").unlink()
    check_env["UV_NO_BUILD_ISOLATION"] = "true"
    run_script(check_env, "scripts/check.sh", "--online")
    assert (home / "build.log").is_file()
    assert "build --wheel --out-dir" in (home / "build.log").read_text()


@pytest.mark.parametrize(
    "content",
    [
        'mcp_servers = { "gemini-subagent" = { command = "/tmp/mcp" }, keep = { command = "/tmp/keep" } }\n',
        '[mcp_servers]\n"gemini-subagent" = { command = "/tmp/mcp" }\nkeep = { command = "/tmp/keep" }\n',
    ],
)
def test_uninstall_sh_inline_table_toml_fails_closed(script_env, content):
    codex_path = Path(script_env["HOME"]) / ".codex/config.toml"
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.write_text(content, encoding="utf-8")
    res = run_script(script_env, "uninstall.sh", "--all", code=1)
    assert "Preserved" in res.stderr and "unsupported TOML layout" in res.stderr
    assert codex_path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("source", ["path_312", "uv_312", "fallback_310"])
def test_find_python_prefers_311_over_310_for_uninstall(tmp_path, script_env, source):
    tools = Path(script_env["PATH"])
    home = Path(script_env["HOME"])
    dest = tmp_path / "installed"
    dest.mkdir()
    (dest / ".gemini-subagent-install").touch()

    # Replace python3 with a fake Python 3.10 interpreter lacking tomllib.
    (tools / "python3").unlink()
    script_env["TEST_PYTHON"] = sys.executable
    executable(
        tools / "python3",
        """if [ "$1" = -I ] && [ "$2" = -B ] && [ "$3" = -c ]; then
    shift 3
    exec "$TEST_PYTHON" -I -B -c "import sys; sys.version_info = (3, 10, 14, 'final', 0); $1"
fi
if [ "$1" = -B ] && [ "$2" = -I ] && [ "$3" = - ]; then
    shift 3
    exec "$TEST_PYTHON" -I -B -c 'import sys; sys.modules["tomllib"] = None; exec(sys.stdin.read())' "$@"
fi
exec "$TEST_PYTHON" "$@"
""",
    )
    if source == "path_312":
        (tools / "python3.12").symlink_to(sys.executable)
    elif source == "uv_312":
        script_env["UV_TEST_PYTHON"] = sys.executable
    else:
        (tools / "uv").unlink()

    codex_path = home / ".codex/config.toml"
    codex_path.parent.mkdir(parents=True)
    original = '[mcp_servers.keep]\ncommand = "keep"\n[mcp_servers.gemini-subagent]\ncommand = "old"\n'
    codex_path.write_text(original, encoding="utf-8")

    res = run_script(script_env, "uninstall.sh", "--dir", dest, "--all")
    assert not dest.exists() and not (home / "xcode-probed").exists()
    if source == "fallback_310":
        assert codex_path.read_text(encoding="utf-8") == original
        assert "tomllib" in res.stderr and "3.11" in res.stderr
    else:
        parsed = tomllib.loads(codex_path.read_text(encoding="utf-8"))
        assert "gemini-subagent" not in parsed["mcp_servers"]
        assert parsed["mcp_servers"]["keep"] == {"command": "keep"}
