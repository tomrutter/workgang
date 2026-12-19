"""macOS notifications and doctor checks (T78), stubbed so they run on every OS."""
import subprocess

from workgang import doctor, notify
from workgang.config import Config



def mk(tmp_path, text=""):
    (tmp_path / ".workgang").mkdir(exist_ok=True)
    (tmp_path / ".workgang" / "config.toml").write_text(text, encoding="utf-8")
    return Config.load(tmp_path)


# ---- notifications -----------------------------------------------------------------------------
def test_osascript_gets_text_as_data_never_as_script(monkeypatch):
    calls = []
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    head = 'T1 "done" \\ " & do shell script "touch /tmp/pwned" & "'
    body = "line\\nwith 'quotes' and \u00e9\0"
    notify.desktop(head, body)
    (cmd, kw), = calls
    assert cmd[0] == "osascript" and len(cmd) == 3
    script = cmd[2]
    assert "pwned" not in script and head not in script   # the script is fixed; text only via the environment
    assert script == 'display notification (system attribute "WG_BODY") with title (system attribute "WG_TITLE")'
    assert kw["env"]["WG_TITLE"] == head and kw["env"]["WG_BODY"] == body.replace("\0", "")


# ---- git -------------------------------------------------------------------------------------------
def runner(responses):
    def run(argv):
        for key, val in responses.items():
            if key in " ".join(argv):
                return val
        return 1, ""
    return run


def by_name(checks, name):
    return next(c for c in checks if c.name == name)


def test_git_from_command_line_tools_ok(tmp_path):
    c = doctor.macos_checks(mk(tmp_path), which=lambda n: "/usr/bin/git" if n == "git" else "/x/" + n,
                            run=runner({"--version": (0, "git version 2.39.5 (Apple Git-154)")}), machine="arm64")
    g = by_name(c, "git (macOS)")
    assert g.status == "ok" and "2.39" in g.detail and "Command Line Tools" in g.detail


def test_missing_command_line_tools_fail_with_the_fix(tmp_path):
    c = doctor.macos_checks(mk(tmp_path), which=lambda n: "/usr/bin/git" if n == "git" else "/x/" + n,
                            run=runner({"--version": (1, "xcrun: error: invalid active developer path")}),
                            machine="arm64")
    g = by_name(c, "git (macOS)")
    assert g.status == "fail" and "xcode-select --install" in g.fix


def test_old_git_warns(tmp_path):
    c = doctor.macos_checks(mk(tmp_path), which=lambda n: "/opt/homebrew/bin/git" if n == "git" else "/x/" + n,
                            run=runner({"--version": (0, "git version 2.17.1")}), machine="arm64")
    g = by_name(c, "git (macOS)")
    assert g.status == "warn" and "Homebrew" in g.detail and "brew install git" in g.fix


# ---- agent CLIs outside a launcher's PATH --------------------------------------------------------------
def test_claude_found_off_path_names_the_fix(tmp_path):
    c = doctor.macos_checks(mk(tmp_path), which=lambda n: "/usr/bin/git" if n == "git" else None,
                            run=runner({"--version": (0, "git version 2.40.0")}), machine="arm64",
                            exists=lambda p: p == "/opt/homebrew/bin/claude")
    w = by_name(c, "PATH: claude")
    assert w.status == "warn" and "/opt/homebrew/bin/claude" in w.detail
    assert "claude.cli_path" in w.fix and "/opt/homebrew/bin" in w.fix


def test_cli_agent_off_path_and_nothing_when_on_path(tmp_path):
    conf = mk(tmp_path, '[agents.codex]\ntype = "cli"\ncommand = ["codex", "exec"]\n')
    c = doctor.macos_checks(conf, which=lambda n: "/usr/bin/" + n if n in ("git", "claude") else None,
                            run=runner({"--version": (0, "git version 2.40.0")}), machine="arm64",
                            exists=lambda p: p.endswith("/usr/local/bin/codex"))
    names = [x.name for x in c]
    assert "PATH: codex" in names and "PATH: claude" not in names
    assert "agents.codex.command" in by_name(c, "PATH: codex").fix


# ---- architecture ----------------------------------------------------------------------------------
def test_rosetta_python_warns(tmp_path):
    c = doctor.macos_checks(mk(tmp_path), which=lambda n: None, machine="x86_64",
                            run=runner({"proc_translated": (0, "1\n")}))
    a = by_name(c, "Python architecture")
    assert a.status == "warn" and "Rosetta" in a.detail


def test_native_intel_and_arm_are_ok(tmp_path):
    for machine, resp in (("x86_64", (1, "unknown oid")), ("arm64", (0, "0"))):
        c = doctor.macos_checks(mk(tmp_path), which=lambda n: None, machine=machine,
                                run=runner({"proc_translated": resp}))
        assert by_name(c, "Python architecture").status == "ok"


def test_doctor_runs_macos_checks_only_on_darwin(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    seen = []
    monkeypatch.setattr(doctor, "macos_checks", lambda conf: seen.append(1) or [])
    monkeypatch.setattr(doctor.sys, "platform", "linux")
    doctor.run_checks(tmp_path)
    assert not seen
    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    doctor.run_checks(tmp_path)
    assert seen
