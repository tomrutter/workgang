"""The sandboxed profile (T36): container command construction everywhere, a real container when one is available."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import git, run

from workgang import doctor, profiles, sandbox
from workgang.config import Config
from workgang.models import Kind, Status, Task
from workgang.runner import Bridge, RunContext
from workgang.runner.cli import CliRunner, _sandbox_launch, cli_capabilities

DOCKER = sandbox.Runtime("docker", "/usr/bin/docker", rootless=False, version="29")
IMAGE = "example.org/agent:1"


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    if sys.platform == "win32":     # the unit tests describe Linux and macOS; native Windows has its own test below
        monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    sandbox.clear_cache()
    yield
    sandbox.clear_cache()


def settings(**kw):
    return sandbox.Settings(**{"image": IMAGE, **kw})


def flag_values(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag]


# ---- the run command ------------------------------------------------------------------------------------------
def test_run_command_confines_the_session(tmp_path):
    wt = tmp_path / "wt"
    common = tmp_path / "repo" / ".git"
    (common / "hooks").mkdir(parents=True)
    (common / "config").write_text("[core]\n")
    env = {"PATH": "/host/bin", "HOME": "/home/me", "LANG": "C.UTF-8", "AGENT_KEY": "sk-secret-value"}
    host_env = {"PATH": "/usr/bin", "HOME": "/home/me", "DOCKER_HOST": "unix:///x.sock", "GITHUB_TOKEN": "ghp_x"}
    launch = sandbox.build(DOCKER, settings(network=False, read_paths=("/opt/data",), write_paths=("/srv/cache",)),
                           ["codex", "exec", "go"], worktree=wt, env=env, common_dir=common, task_id="T7",
                           ids=(1000, 1001), host_env=host_env)
    a = launch.argv
    assert a[:3] == ["/usr/bin/docker", "run", "--rm"] and a[-4:] == [IMAGE, "codex", "exec", "go"]
    assert flag_values(a, "--network") == ["none"]
    assert flag_values(a, "--user") == ["1000:1001"]
    assert flag_values(a, "--cap-drop") == ["ALL"] and "no-new-privileges" in flag_values(a, "--security-opt")
    assert flag_values(a, "--workdir") == [str(wt)]
    assert flag_values(a, "--label") == ["workgang.task=T7"] and launch.name.startswith("workgang-T7-")
    mounts = flag_values(a, "--mount")
    assert f"type=bind,source={wt},target={wt}" in mounts
    assert f"type=bind,source={common},target={common},readonly" in mounts     # H2: the shared git dir is read-only
    assert "type=bind,source=/opt/data,target=/opt/data,readonly" in mounts
    assert "type=bind,source=/srv/cache,target=/srv/cache" in mounts
    assert len(mounts) == 4       # nothing else from the host
    # environment: names on the command line, values only in the client's process environment
    assert sorted(flag_values(a, "--env")) == ["AGENT_KEY", "HOME=/tmp", "LANG"]
    assert "sk-secret-value" not in " ".join(a)
    assert launch.env["AGENT_KEY"] == "sk-secret-value" and launch.env["DOCKER_HOST"] == "unix:///x.sock"
    assert launch.env["PATH"] == "/usr/bin" and "GITHUB_TOKEN" not in launch.env
    assert "--interactive" not in a
    assert launch.kill_argv() == ["/usr/bin/docker", "rm", "--force", launch.name]


def test_network_is_left_to_the_runtime_only_when_allowed(tmp_path):
    a = sandbox.build(DOCKER, settings(network=True), ["x"], worktree=tmp_path, ids=(1, 1), interactive=True).argv
    assert "--network" not in a and "--interactive" in a and "host" not in a


def test_user_mapping_per_runtime():
    podman = sandbox.Runtime("podman", "/usr/bin/podman", rootless=True)
    assert sandbox.user_args(podman, (1000, 1000)) == ["--userns", "keep-id"]
    assert sandbox.user_args(sandbox.Runtime("docker", "d", rootless=True), (1000, 1000)) == []
    assert sandbox.user_args(DOCKER, (501, 20)) == ["--user", "501:20"]
    assert sandbox.user_args(sandbox.Runtime("podman", "p"), (0, 0)) == ["--user", "0:0"]


def test_git_dir_inside_the_worktree_is_mounted_read_only_over_it(tmp_path):
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    ms = sandbox.git_mounts(tmp_path, tmp_path / ".git")
    assert [(m.target, m.read_only) for m in ms] == [(str(tmp_path / ".git"), True)]
    assert sandbox.git_mounts(tmp_path, None) == []


def test_write_paths_may_not_open_the_git_directory(tmp_path):
    common = tmp_path / "repo" / ".git"
    (common / "refs").mkdir(parents=True)
    for bad in (str(common), str(common / "refs")):
        with pytest.raises(ValueError, match="git directory"):
            sandbox.build(DOCKER, settings(write_paths=(bad,)), ["x"], worktree=tmp_path / "wt", common_dir=common,
                          ids=(1, 1))
    # a folder that holds the repository is fine: the read-only git mount goes over it
    a = sandbox.build(DOCKER, settings(write_paths=(str(tmp_path / "repo"),)), ["x"], worktree=tmp_path / "wt",
                      common_dir=common, ids=(1, 1)).argv
    assert f"type=bind,source={common},target={common},readonly" in flag_values(a, "--mount")


@pytest.mark.parametrize("path, why", [("relative/dir", "absolute"), ("/", "whole filesystem"),
                                       ("/var/run/docker.sock", "socket"), ("/a,b", "commas"),
                                       ("/run/user/1000/podman/podman.sock", "socket")])
def test_unsafe_mounts_are_refused(path, why):
    with pytest.raises(ValueError, match=why):
        sandbox.mount_problem(path)


# ---- mount and image checks that can't be got round (T125, finding M4) ----------------------------------------
@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "Users" / "alice"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for var in ("XDG_RUNTIME_DIR", "DOCKER_HOST", "CONTAINER_HOST"):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX socket paths")
@pytest.mark.parametrize("path", ["/var/run", "/run", "/run/", "/var", "/private/var/run", "/run/containerd",
                                  "/var/run/podman", "/run/user"])
def test_parents_of_runtime_sockets_are_refused(path, fake_home):
    with pytest.raises(ValueError, match="socket"):
        sandbox.mount_problem(path)


def test_runtime_folders_under_home_and_their_parents_are_refused(fake_home):
    for sub in (".docker", ".docker/run", ".colima/default", ".local/share/containers", ".local/share",
                ".orbstack", ".rd"):
        with pytest.raises(ValueError, match="socket"):
            sandbox.mount_problem(str(fake_home / sub))
    # your home itself, and a folder that holds it
    for path in (fake_home, fake_home.parent, "~"):
        with pytest.raises(ValueError, match="home folder|socket"):
            sandbox.mount_problem(str(path))
    # a folder inside your home that holds no runtime is fine
    (fake_home / "data").mkdir()
    sandbox.mount_problem(str(fake_home / "data"))
    sandbox.mount_problem("~/projects/cache")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX socket paths")
def test_runtime_dir_and_docker_host_sockets_are_refused(fake_home, monkeypatch, tmp_path):
    rundir = tmp_path / "xdg"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rundir))
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path / 'custom' / 'engine.socket'}")
    for path in (rundir, rundir / "podman", tmp_path / "custom", tmp_path / "custom" / "engine.socket"):
        with pytest.raises(ValueError, match="socket"):
            sandbox.mount_problem(str(path))
    sandbox.mount_problem(str(tmp_path / "elsewhere"))
    if hasattr(os, "getuid"):
        with pytest.raises(ValueError, match="socket"):
            sandbox.mount_problem(f"/run/user/{os.getuid()}")


@pytest.mark.parametrize("path", ["/var/run/Docker.SOCK", "/srv/x/PODMAN.sock", "/opt/containerd.Sock"])
def test_socket_names_are_matched_whatever_their_case(path, fake_home):
    with pytest.raises(ValueError, match="socket"):
        sandbox.mount_problem(path)


def test_case_differences_do_not_get_round_the_folder_checks(fake_home):
    """APFS (macOS) is case-insensitive: /VAR/RUN is /var/run and ~/.Docker is ~/.docker there."""
    upper_home = str(fake_home).upper()
    for path in (upper_home, upper_home + "/.DOCKER/run", str(fake_home) + "/.Docker", str(fake_home.parent).upper()):
        with pytest.raises(ValueError, match="socket|home folder"):
            sandbox.mount_problem(path)
    if sys.platform != "win32":
        with pytest.raises(ValueError, match="socket"):
            sandbox.mount_problem("/VAR/RUN")


def _symlink(link, target, **kw):
    try:
        os.symlink(target, link, **kw)
    except (OSError, NotImplementedError):
        pytest.skip("this platform or account can't make symlinks")


def test_symlinks_are_resolved_before_the_checks(fake_home, tmp_path):
    to_sock = tmp_path / "innocent"
    _symlink(to_sock, tmp_path / "real" / "docker.sock")          # a symlink to a socket path
    to_home = tmp_path / "data"
    _symlink(to_home, fake_home, target_is_directory=True)        # a symlink to your home
    to_docker = tmp_path / "cache"
    (fake_home / ".docker" / "run").mkdir(parents=True)
    _symlink(to_docker, fake_home / ".docker", target_is_directory=True)   # to Docker Desktop's folder
    for link in (to_sock, to_home, to_docker):
        with pytest.raises(ValueError, match="socket|home folder"):
            sandbox.mount_problem(str(link))
    with pytest.raises(ValueError, match="socket|home folder"):    # through a symlinked parent folder too
        sandbox.mount_problem(str(to_docker / "run"))
    if sys.platform != "win32":
        to_run = tmp_path / "rt"
        _symlink(to_run, "/var/run", target_is_directory=True)
        with pytest.raises(ValueError, match="socket"):
            sandbox.mount_problem(str(to_run))


@pytest.mark.skipif(not hasattr(__import__("socket"), "AF_UNIX") or sys.platform == "win32",
                    reason="Unix sockets")
def test_a_unix_socket_of_any_name_is_refused(fake_home):
    import shutil
    import socket
    import tempfile
    folder = tempfile.mkdtemp(prefix="wg", dir="/tmp")    # short: socket paths are limited to about 100 bytes
    path = os.path.join(folder, "plain")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(path)
        with pytest.raises(ValueError, match="Unix socket"):
            sandbox.mount_problem(path)
        link = os.path.join(folder, "link")
        _symlink(link, path)
        with pytest.raises(ValueError, match="Unix socket"):
            sandbox.mount_problem(link)
    finally:
        srv.close()
        shutil.rmtree(folder, ignore_errors=True)


def test_build_refuses_a_runtime_folder_among_the_mounts(fake_home, tmp_path):
    with pytest.raises(ValueError, match="socket"):
        sandbox.build(DOCKER, settings(read_paths=(str(fake_home / ".docker"),)), ["x"], worktree=tmp_path / "wt",
                      ids=(1, 1))
    with pytest.raises(ValueError, match="home folder"):
        sandbox.build(DOCKER, settings(write_paths=(str(fake_home),)), ["x"], worktree=tmp_path / "wt", ids=(1, 1))
    with pytest.raises(ValueError, match="home folder|socket"):     # and at config load
        sandbox.validate({"read_paths": ["~"]})


@pytest.mark.parametrize("image", ["busybox", "busybox:latest", "example.org/agent:1", "localhost:5000/team/app:1.0",
                                   "ghcr.io/acme/dev:1.2@sha256:" + "ab" * 32, "registry.example.com/a/b/c",
                                   "my_app__x/y-z.q:v1.2-rc_3", "img@sha512:" + "0f" * 64])
def test_image_references_that_runtimes_accept(image):
    assert sandbox.image_problem(image) == ""
    assert profiles.check_image(image) == image


@pytest.mark.parametrize("image", ["Ubuntu", "acme/MyApp:1", "img:tag:tag", "img@sha256:abc", "a//b", "img:",
                                   "img/", ".hidden/x", "img:-tag", "host:port/x", "x@", "a" * 256])
def test_image_references_outside_the_grammar_are_refused(image):
    assert sandbox.image_problem(image)
    with pytest.raises(ValueError, match="security.sandbox.image"):
        profiles.check_image(image)


def test_options_end_before_the_image(tmp_path):
    argv = sandbox.build(DOCKER, settings(), ["agent", "-p"], worktree=tmp_path / "wt", ids=(1, 1)).argv
    i = argv.index(IMAGE)
    assert argv[i - 1] == "--" and argv[i + 1:] == ["agent", "-p"] and argv.count("--") == 1


@pytest.mark.parametrize("table, why", [
    ("x", "table"), ({"imgae": "x"}, "imgae"), ({"runtime": "lxc"}, "runtime"),
    ({"read_paths": "/x"}, "read_paths"), ({"write_paths": ["rel"]}, "absolute"), ({"image": 3}, "image")])
def test_bad_sandbox_settings(table, why):
    with pytest.raises(ValueError, match=why):
        sandbox.validate(table)


def test_host_only_names_never_enter_the_container():
    assert sandbox.container_env_names(["PATH", "Path", "HOME", "USERPROFILE", "SYSTEMROOT", "LANG", "DB_URL"]) == \
        ["DB_URL", "LANG"]


# ---- resource limits and the read-only root (security finding L3, T127) ---------------------------------------
def test_limits_and_a_read_only_root_by_default(tmp_path):
    a = sandbox.build(DOCKER, settings(), ["x"], worktree=tmp_path, ids=(1, 1)).argv
    assert flag_values(a, "--memory") == ["4g"] and flag_values(a, "--cpus") == ["2"]
    assert flag_values(a, "--pids-limit") == ["4096"] and "--read-only" in a
    assert sorted(flag_values(a, "--tmpfs")) == ["/tmp:rw,exec,mode=1777", "/var/tmp:rw,exec,mode=1777"]
    assert a.index("--read-only") < a.index(IMAGE)        # options, never arguments of the command


def test_limits_can_be_changed_or_turned_off(tmp_path):
    a = sandbox.build(DOCKER, settings(memory="512m", cpus=1.5, read_only=False), ["x"], worktree=tmp_path,
                      ids=(1, 1)).argv
    assert flag_values(a, "--memory") == ["512m"] and flag_values(a, "--cpus") == ["1.5"]
    assert "--read-only" not in a and flag_values(a, "--tmpfs") == ["/tmp:rw,exec,mode=1777"]
    a = sandbox.build(DOCKER, settings(memory="", cpus=0), ["x"], worktree=tmp_path, ids=(1, 1)).argv
    assert "--memory" not in a and "--cpus" not in a
    assert flag_values(a, "--pids-limit") == ["4096"]      # the process limit always applies


def test_cpus_are_capped_at_what_the_runtime_has(tmp_path):
    """Docker refuses --cpus above the CPUs its daemon (or Docker Desktop's VM) has, so a default of 2 must not stop
    sandboxed runs on a one-CPU machine."""
    one = sandbox.Runtime("docker", "/usr/bin/docker", cpus=1)
    assert flag_values(sandbox.build(one, settings(cpus=4), ["x"], worktree=tmp_path, ids=(1, 1)).argv,
                       "--cpus") == ["1"]
    many = sandbox.Runtime("docker", "/usr/bin/docker", cpus=16)
    assert flag_values(sandbox.build(many, settings(cpus=4), ["x"], worktree=tmp_path, ids=(1, 1)).argv,
                       "--cpus") == ["4"]


def test_runtime_cpu_count_comes_from_info():
    docker = FakeRun({"docker info": (0, json.dumps({"ServerVersion": "29", "NCPU": 8}), "")})
    rt, _ = sandbox.detect(which=lambda n: f"/usr/bin/{n}" if n == "docker" else None, run=docker, use_cache=False)
    assert rt.cpus == 8
    podman = FakeRun({"podman info": (0, json.dumps({"host": {"cpus": 6, "security": {"rootless": True}}}), "")})
    rt, _ = sandbox.detect("podman", which=lambda n: f"/usr/bin/{n}", run=podman, use_cache=False)
    assert rt.cpus == 6 and rt.rootless


def test_limits_come_from_the_config_through_the_profile(tmp_path):
    root = tmp_path / "proj"
    (root / ".workgang").mkdir(parents=True)
    (root / ".workgang" / "config.toml").write_text(
        '[security]\nprofile = "restricted"\n[security.sandbox]\nmemory = "1g"\ncpus = 1\nread_only = false\n',
        encoding="utf-8")
    cfg = Config.load(root)
    s = sandbox.settings_of(profiles.SecurityProfile.from_dict(profiles.for_task(cfg).as_dict()))
    assert (s.memory, s.cpus, s.read_only) == ("1g", 1.0, False)
    assert sandbox.settings_from_config(cfg).memory == "1g"
    d = sandbox.settings_of(profiles.SecurityProfile())
    assert (d.memory, d.cpus, d.read_only) == (sandbox.DEFAULT_MEMORY, sandbox.DEFAULT_CPUS, True)


@pytest.mark.parametrize("table, why", [({"memory": "lots"}, "memory"), ({"memory": 4}, "memory"),
                                        ({"cpus": -1}, "cpus"), ({"cpus": "2"}, "cpus"), ({"cpus": True}, "cpus"),
                                        ({"read_only": "yes"}, "read_only")])
def test_bad_limit_settings(table, why):
    with pytest.raises(ValueError, match=why):
        sandbox.validate(table)


def test_good_limit_settings():
    sandbox.validate({"memory": "512m", "cpus": 0.5, "read_only": False})
    sandbox.validate({"memory": "", "cpus": 0})


# ---- runtime detection ----------------------------------------------------------------------------------------
class FakeRun:
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        rc, out, err = self.replies.get(Path(argv[0]).name + " " + argv[1], (1, "", "unknown"))
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def test_detect_prefers_docker_and_falls_back_to_podman():
    which = {"docker": "/bin/docker", "podman": "/bin/podman"}.get
    down = FakeRun({"docker info": (1, "", "Cannot connect to the Docker daemon"),
                    "podman info": (0, json.dumps({"host": {"security": {"rootless": True}},
                                                   "version": {"Version": "5.2"}}), "")})
    rt, why = sandbox.detect(which=which, run=down, use_cache=False)
    assert rt == sandbox.Runtime("podman", "/bin/podman", True, "5.2") and not why
    up = FakeRun({"docker info": (0, json.dumps({"ServerVersion": "29", "SecurityOptions": ["name=seccomp"]}), "")})
    rt, _ = sandbox.detect(which=which, run=up, use_cache=False)
    assert rt.name == "docker" and not rt.rootless
    rt, why = sandbox.detect("docker", which=which, run=down, use_cache=False)
    assert rt is None and why.startswith(sandbox.UNAVAILABLE) and "Docker daemon" in why
    rt, why = sandbox.detect(which=lambda _n: None, run=down, use_cache=False)
    assert rt is None and "`docker` not found" in why and "`podman` not found" in why


def test_detect_is_cached():
    which = {"docker": "/bin/docker"}.get
    r = FakeRun({"docker info": (0, "{}", "")})
    sandbox.detect(which=which, run=r)
    sandbox.detect(which=which, run=r)
    assert len(r.calls) == 1


def test_native_windows_reports_the_profile_unavailable(monkeypatch):
    monkeypatch.setattr(sandbox, "_platform", lambda: "win32")
    st = sandbox.status(settings())
    assert not st.available and st.reason.startswith("sandboxed profile unavailable on native Windows")
    assert sandbox.detect()[0] is None


def test_status_needs_an_image():
    st = sandbox.status(sandbox.Settings())
    assert not st.available and "security.sandbox.image" in st.reason


def fake_runtime(monkeypatch, rt=DOCKER):
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(sandbox, "detect", lambda *a, **k: (rt, "") if rt else (None, "sandboxed profile "
                                                                                     "unavailable: no runtime"))
    # the macOS shared-folder probe (T79) would start a real container through the fake runtime
    monkeypatch.setattr(sandbox, "check_share", lambda *a, **k: sandbox.ShareCheck())


# ---- profiles -------------------------------------------------------------------------------------------------
def cfg_at(tmp_path, text):
    (tmp_path / ".workgang").mkdir(exist_ok=True)
    (tmp_path / ".workgang" / "config.toml").write_text(text, encoding="utf-8")
    return Config.load(tmp_path)


SANDBOXED = (f'[security]\nprofile = "sandboxed"\nnetwork = false\nenv = ["DB_URL"]\n'
             f'[security.sandbox]\nimage = "{IMAGE}"\nread_paths = ["/opt/data"]\n')


def test_sandboxed_loads_when_a_runtime_is_available(tmp_path, monkeypatch):
    fake_runtime(monkeypatch)
    p = profiles.for_task(cfg_at(tmp_path, SANDBOXED))
    assert p.name == "sandboxed" and p.restricted and not p.network
    assert p.sandbox_image == IMAGE and p.sandbox_read == ("/opt/data",)
    assert profiles.SecurityProfile.from_dict(p.as_dict()) == p
    assert profiles.sandbox_enforcing(p)
    assert profiles.sandbox_enforcing(p, cli_capabilities({"preset": "codex"}))
    from workgang.runner.claude import claude_capabilities
    assert not profiles.sandbox_enforcing(p, claude_capabilities())
    assert not profiles.sandbox_enforcing(profiles.SecurityProfile("restricted"))


@pytest.mark.parametrize("platform, rt, why", [("linux", None, "no runtime"), ("win32", DOCKER, "native Windows")])
def test_sandboxed_is_refused_at_start_up_without_a_sandbox(tmp_path, monkeypatch, platform, rt, why):
    fake_runtime(monkeypatch, rt)
    monkeypatch.setattr(sandbox, "_platform", lambda: platform)
    with pytest.raises(ValueError, match=why):
        cfg_at(tmp_path, SANDBOXED)
    with pytest.raises(ValueError, match="sandboxed profile unavailable"):    # per kind too
        cfg_at(tmp_path, f'[security]\nprofile = "restricted"\nkinds = {{ build = "sandboxed" }}\n'
                         f'[security.sandbox]\nimage = "{IMAGE}"\n')
    assert profiles.for_task(cfg_at(tmp_path, '[security]\nprofile = "restricted"\n')).name == "restricted"


def test_task_detail_says_sandboxed_only_while_enforcing(engine, monkeypatch):
    fake_runtime(monkeypatch)
    engine.config.data["security"] = {"profile": "sandboxed", "network": False,
                                      "sandbox": {"image": IMAGE, "write_paths": ["/srv/cache"]}}
    engine.config.data["agents"] = {"codex": {"type": "cli", "preset": "codex"}}
    g = engine.create_goal("Box it", auto_plan=False)
    p = engine.create_plan(g.id, "Plan", with_planner=False)
    t = engine.store.update_task(engine.create_task(p.id, "Some work", "build", "").id, agent="codex")
    sec = profiles.effective(engine, engine.store.task(t.id))
    assert sec["sandboxed"] is True and sec["available"] and "docker container" in sec["sandbox_note"]
    assert sec["read"]["anywhere"] is False and "/srv/cache" in sec["write"]["paths"]
    assert "--network none" in sec["network"]["note"]
    fake_runtime(monkeypatch, None)
    sec = profiles.effective(engine, engine.store.task(t.id))
    assert sec["sandboxed"] is False and "sandboxed profile unavailable" in sec["sandbox_note"]


# ---- the CLI backend ------------------------------------------------------------------------------------------
def test_cli_agents_declare_sandboxed_and_use_their_own_command():
    assert "sandboxed" in cli_capabilities({"preset": "gemini"}).security_profiles
    r = CliRunner({"command": ["agent", "--yolo", "{prompt}"], "sandboxed_command": ["agent", "-p", "{prompt}"]})
    ctx = SimpleNamespace(session_id=None, model="", effort="", cwd=Path("."))
    assert r._argv(ctx, "P", sandboxed=True) == ["agent", "-p", "P"]      # unresolved: found inside the image
    assert CliRunner({"command": ["agent", "{prompt}"]})._argv(ctx, "P", sandboxed=True) == ["agent", "P"]


def _ctx(tmp_path, security, task_id="T1"):
    cfg = Config({"security": security})
    task = Task(id=task_id, plan_id="P1", title="x", kind=Kind.BUILD)
    events: list = []
    c = RunContext(task=task, cwd=tmp_path, message="m", session_id=None, allow=[], bridge=Bridge(), config=cfg,
                   emit=lambda typ, d: events.append((typ, d)), on_session=lambda s: None)
    return c, events


def test_cli_session_fails_clearly_when_the_sandbox_is_unavailable(tmp_path, monkeypatch):
    fake_runtime(monkeypatch, None)
    c, _ = _ctx(tmp_path, {"profile": "sandboxed", "sandbox": {"image": IMAGE}})
    res = run(CliRunner({"command": [sys.executable, "-c", "print(1)"]}, "a").run(c))
    assert res.is_error and "sandboxed profile unavailable" in res.error


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_cli_session_runs_through_the_container_command(tmp_path, monkeypatch, repo):
    """A stand-in runtime records what Workgang asks it to run, then plays the agent."""
    fake = tmp_path / "fake-docker"
    fake.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                    "print(json.dumps({'argv': sys.argv[1:], 'env': sorted(os.environ)}))\n"
                    "print('WORKGANG-RESULT: done')\nprint('ok')\n", encoding="utf-8")
    fake.chmod(0o755)
    fake_runtime(monkeypatch, sandbox.Runtime("docker", str(fake)))
    monkeypatch.setenv("DB_URL", "pg://secret")
    monkeypatch.setenv("SOME_SECRET", "x")
    c, events = _ctx(repo, {"profile": "sandboxed", "network": False, "env": ["DB_URL"],
                            "sandbox": {"image": IMAGE}})
    res = run(CliRunner({"command": ["agent", "{prompt}"]}, "a").run(c))
    assert not res.is_error and c.bridge.completed
    out = "\n".join(d.get("text", "") for typ, d in events if typ == "assistant")
    seen = json.loads(next(ln for ln in out.splitlines() if ln.startswith("{")))
    argv = seen["argv"]
    assert argv[0] == "run" and IMAGE in argv and argv[argv.index(IMAGE) + 1] == "agent"
    assert flag_values(argv, "--network") == ["none"]
    assert f"type=bind,source={repo},target={repo}" in flag_values(argv, "--mount")
    assert "DB_URL" in flag_values(argv, "--env") and "pg://secret" not in json.dumps(argv)
    assert "DB_URL" in seen["env"] and "SOME_SECRET" not in seen["env"]


# ---- a redirected worktree .git file (security finding C1, T115) ----------------------------------------------
@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_sandboxed_mounts_never_come_from_a_redirected_git_file(engine, repo, tmp_path, monkeypatch):
    """The container rewrites the worktree's .git file to name a planted gitdir whose config moves the work tree to a
    folder outside (as in the review: `core.worktree` = an ancestor of the worktree root). No launch mounts either
    path: the next run is refused before the runtime starts, the merge gate refuses to commit, and the task is parked."""
    from test_engine import plant_gitdir
    log = tmp_path / "launches.jsonl"
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = tmp_path / "hook-ran.txt"
    evil = plant_gitdir(tmp_path / "evilgit", repo, marker, config=f"\tworktree = {outside.as_posix()}\n")
    fake = tmp_path / "fake-docker"
    fake.write_text(f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                    f"with open({str(log)!r}, 'a') as f:\n    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                    f"pathlib.Path('.git').write_text('gitdir: {evil.as_posix()}\\n')\n"
                    "print('WORKGANG-RESULT: done')\nprint('ok')\n", encoding="utf-8")
    fake.chmod(0o755)
    fake_runtime(monkeypatch, sandbox.Runtime("docker", str(fake)))
    engine.config.data["security"] = {"profile": "sandboxed", "network": False, "sandbox": {"image": IMAGE}}
    engine.config.data["agents"] = {"box": {"type": "cli", "command": ["agent", "{prompt}"]}}
    p = engine.create_plan(engine.create_goal("Box it", auto_plan=False).id, "Plan", with_planner=False)
    t = engine.create_task(p.id, "Boxed work", "build", "", agent="box")
    run(engine.wait_idle())
    wt = engine.git.worktree_path(t.id).resolve()
    common = engine.git.common_dir()
    assert engine.store.task(t.id).status == Status.ERROR
    assert [i.payload["kind"] for i in engine.store.inbox(task_id=t.id)] == ["worktree_tampered"]
    run(engine.task_action(t.id, "retry"))       # the next run: refused before the container starts
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.ERROR
    launches = [json.loads(ln) for ln in log.read_text().splitlines()]
    assert len(launches) == 1
    mounts = flag_values(launches[0], "--mount")
    assert f"type=bind,source={wt},target={wt}" in mounts
    assert f"type=bind,source={common},target={common},readonly" in mounts
    for m in mounts:
        assert str(evil) not in m and f"source={outside}," not in m, m
    assert "Workgang-Task" not in (marker.read_text() if marker.exists() else "")
    # the backend refuses on its own too, with the engine's record of the worktree
    record = {"worktree": str(wt), "gitdir": str(common / "worktrees" / t.id), "common_dir": str(common)}
    security = profiles.SecurityProfile.from_dict({"name": "sandboxed", "sandbox_image": IMAGE, "network": False})
    with pytest.raises(ValueError, match="worktree's .git file was changed"):
        _sandbox_launch(security, ["agent", "go"], wt, {}, t.id, False, record)


def test_sandbox_mounts_without_an_engine_record_ignore_a_gitdir_planted_in_the_worktree(tmp_path, monkeypatch, repo):
    """A run outside the engine has no record: a .git file naming a gitdir inside the worktree gets no git mount, and
    git's own `core.worktree` there is never asked; an intact linked worktree gets its common dir."""
    from test_engine import plant_gitdir
    fake_runtime(monkeypatch)
    security = profiles.SecurityProfile.from_dict({"name": "sandboxed", "sandbox_image": IMAGE})
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-b", "workgang/T9", str(wt))
    common = (repo / ".git").resolve()
    mounts = flag_values(_sandbox_launch(security, ["a"], wt, {}, "T9", False).argv, "--mount")
    assert f"type=bind,source={common},target={common},readonly" in mounts
    evil = plant_gitdir(wt / "evilgit", repo, tmp_path / "m.txt", config=f"\tworktree = {tmp_path.as_posix()}\n")
    (evil / "worktrees" / "x").mkdir(parents=True)            # even with back-links that look right
    (evil / "worktrees" / "x" / "commondir").write_text("../..\n")
    (evil / "worktrees" / "x" / "gitdir").write_text(f"{(wt / '.git').as_posix()}\n")
    (wt / ".git").unlink()                    # git for Windows hides .git files; mode "w" can't open a hidden file
    (wt / ".git").write_text(f"gitdir: {(evil / 'worktrees' / 'x').as_posix()}\n", newline="\n")
    mounts = flag_values(_sandbox_launch(security, ["a"], wt, {}, "T9", False).argv, "--mount")
    assert mounts == [f"type=bind,source={wt},target={wt}"]


# ---- doctor ---------------------------------------------------------------------------------------------------
def test_doctor_checks_the_sandbox_prerequisites(tmp_path):
    cfg = Config({"security": {"profile": "sandboxed", "sandbox": {"image": IMAGE, "read_paths": ["/no/such"]}},
                  "agents": {"codex": {"type": "cli", "preset": "codex"}}, "claude": {"runner": "claude"}})
    which = {"docker": "/bin/docker"}.get
    ok = FakeRun({"docker info": (0, json.dumps({"ServerVersion": "29"}), ""), "docker image": (1, "", "")})
    checks = {c.name: c for c in doctor.sandbox_checks(cfg, platform="linux", which=which, run=ok)}
    assert checks["Sandbox runtime"].status == "ok" and "docker 29" in checks["Sandbox runtime"].detail
    assert checks["Sandbox image"].status == "warn" and "pull" in checks["Sandbox image"].fix
    assert checks["Sandbox mount"].status == "warn"
    assert checks["Sandbox: agent 'claude'"].status == "warn"
    assert "Sandbox: agent 'codex'" not in checks
    down = FakeRun({"docker info": (1, "", "Cannot connect")})
    checks = {c.name: c for c in doctor.sandbox_checks(cfg, platform="linux", which=which, run=down)}
    assert checks["Sandbox runtime"].status == "fail"
    win = doctor.sandbox_checks(cfg, platform="win32")
    assert [c.status for c in win] == ["fail"] and "native Windows" in win[0].detail
    assert doctor.sandbox_checks(Config({"security": {"profile": "restricted"}})) == []
    no_image = Config({"security": {"profile": "sandboxed"}})
    checks = {c.name: c for c in doctor.sandbox_checks(no_image, platform="linux", which=which, run=ok)}
    assert checks["Sandbox image"].status == "fail"


# ---- a real container (skipped when no runtime or no image is available) ---------------------------------------
CANDIDATE_IMAGES = ("busybox:latest", "mirror.gcr.io/library/busybox:latest",
                    "public.ecr.aws/docker/library/busybox:latest", "alpine:latest")


@pytest.fixture
def real_sandbox():
    if sys.platform == "win32":
        pytest.skip("the sandboxed profile is unavailable on native Windows")
    rt, why = sandbox.detect(use_cache=False)
    if rt is None:
        pytest.skip(why)
    wanted = os.environ.get("WORKGANG_SANDBOX_TEST_IMAGE")
    for image in ([wanted] if wanted else CANDIDATE_IMAGES):
        if sandbox.image_present(rt, image):
            return rt, image
    pytest.skip("no test image pulled (set WORKGANG_SANDBOX_TEST_IMAGE, or pull busybox)")


SCRIPT = """\
cat README.md >/dev/null && echo wt-read=ok || echo wt-read=no
echo hi > from-sandbox.txt && echo wt-write=ok || echo wt-write=no
cat SECRET >/dev/null 2>&1 && echo outside-read=ok || echo outside-read=no
cat MAINFILE >/dev/null 2>&1 && echo main-read=ok || echo main-read=no
echo x > HOOKS/pre-commit 2>/dev/null && echo hook-write=ok || echo hook-write=no
wget -q -T 3 -O /dev/null http://1.1.1.1/ 2>/dev/null && echo net=ok || echo net=no
nc -w 3 -z 8.8.8.8 53 2>/dev/null && echo dns=ok || echo dns=no
env | grep -q HOST_SECRET && echo env-secret=ok || echo env-secret=no
env | grep -q ALLOWED_VAR && echo env-allowed=ok || echo env-allowed=no
echo WORKGANG-RESULT: done
echo checked
"""


def test_real_container_cannot_read_outside_its_mounts_or_reach_the_network(real_sandbox, tmp_path, monkeypatch):
    rt, image = real_sandbox
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-b", "main")
    git(main, "config", "user.email", "t@example.com")
    git(main, "config", "user.name", "Test")
    (main / "README.md").write_text("hello\n")
    git(main, "add", "-A")
    git(main, "commit", "-m", "init")
    (main / "untracked-main-file.txt").write_text("main checkout, outside the worktree\n")
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-b", "workgang/T1", str(wt))
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret\n")
    hooks = main / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    assert secret.read_text() and (wt / "README.md").exists()
    script = (SCRIPT.replace("SECRET", str(secret)).replace("MAINFILE", str(main / "untracked-main-file.txt"))
              .replace("HOOKS", str(hooks)))
    monkeypatch.setenv("HOST_SECRET", "nope")
    monkeypatch.setenv("ALLOWED_VAR", "yes")
    sandbox.clear_cache()
    c, events = _ctx(wt, {"profile": "sandboxed", "network": False, "env": ["ALLOWED_VAR"],
                          "sandbox": {"image": image, "runtime": rt.name}})
    res = run(CliRunner({"command": ["sh", "-c", script]}, "box").run(c))
    out = "\n".join(d.get("text", "") for typ, d in events if typ == "assistant")
    assert not res.is_error, out
    seen = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln and " " not in ln)
    assert seen["wt-read"] == "ok" and seen["wt-write"] == "ok", out
    assert seen["outside-read"] == "no" and seen["main-read"] == "no", out
    assert seen["hook-write"] == "no", out
    assert seen["net"] == "no" and seen["dns"] == "no", out
    assert seen["env-secret"] == "no" and seen["env-allowed"] == "ok", out
    written = wt / "from-sandbox.txt"
    assert written.read_text() == "hi\n"
    if hasattr(os, "getuid") and not rt.rootless:
        assert written.stat().st_uid == os.getuid()
    left = subprocess.run([rt.path, "ps", "-aq", "--filter", "label=workgang.task=T1"], capture_output=True,
                          text=True, check=False).stdout.strip()
    assert not left        # --rm: no container left behind


# ---- gate commands and acceptance checks run in the task's container (security finding H1, T117) ---------------
def _boxed(**kw):
    return profiles.SecurityProfile.from_dict({"name": "sandboxed", "sandbox_image": IMAGE, "network": False, **kw})


def _managed_worktree(repo, tmp_path, task_id="T1"):
    from workgang.gitops import Git
    g = Git(repo, worktree_root=tmp_path / "wts")
    return g, g.create_worktree(task_id).resolve()


def _recording_runtime(tmp_path, monkeypatch):
    """A stand-in runtime that records each launch and exits 0."""
    log = tmp_path / "launches.jsonl"
    fake = tmp_path / "fake-docker"
    fake.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                    f"with open({str(log)!r}, 'a') as f:\n"
                    "    f.write(json.dumps({'argv': sys.argv[1:], 'env': sorted(os.environ)}) + '\\n')\n",
                    encoding="utf-8")
    fake.chmod(0o755)
    fake_runtime(monkeypatch, sandbox.Runtime("docker", str(fake)))
    return log


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_sandboxed_gate_commands_run_through_the_container_command(repo, tmp_path, monkeypatch):
    from workgang.sandbox import commands
    log = _recording_runtime(tmp_path, monkeypatch)
    g, wt = _managed_worktree(repo, tmp_path)
    common = g.common_dir()
    confine = commands.Confinement(_boxed(env=("ALLOWED_VAR",)), g, "T1",
                                   base_env={"PATH": os.environ["PATH"], "ALLOWED_VAR": "yes", "HOST_SECRET": "s"})
    r = g.run_gate("T1", ["pytest -q"], 30, confine=confine)
    assert r.ok, r.output
    assert "[sandboxed: commands run in the task's container]" in r.output
    (launch,) = [json.loads(ln) for ln in log.read_text().splitlines()]
    argv = launch["argv"]
    assert argv[0] == "run" and argv[argv.index(IMAGE) + 1:] == ["sh", "-c", "pytest -q"]
    assert flag_values(argv, "--network") == ["none"] and flag_values(argv, "--workdir") == [str(wt)]
    mounts = flag_values(argv, "--mount")
    assert f"type=bind,source={wt},target={wt}" in mounts
    assert f"type=bind,source={common},target={common},readonly" in mounts and len(mounts) == 2   # no shadow (H2)
    assert "ALLOWED_VAR" in flag_values(argv, "--env") and "HOST_SECRET" not in json.dumps(argv)
    assert "ALLOWED_VAR" in launch["env"] and "HOST_SECRET" not in launch["env"]


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_sandboxed_commands_never_pass_when_the_sandbox_cannot_run(repo, tmp_path, monkeypatch):
    """No runtime, or a redirected .git file: the command doesn't run, and that is a failure (gate) or an error
    (acceptance check), never a pass on the host."""
    from workgang import evidence
    from workgang.sandbox import commands
    marker = tmp_path / "ran.txt"
    cmd = f'"{sys.executable}" -c "open({str(marker)!r}, \'w\').write(\'x\')"'
    g, wt = _managed_worktree(repo, tmp_path)
    fake_runtime(monkeypatch, None)
    confine = commands.Confinement(_boxed(), g, "T1")
    r = g.run_gate("T1", [cmd], 30, confine=confine)
    assert not r.ok and "could not run the command" in r.output and "sandboxed profile unavailable" in r.output
    run_ = evidence.run_command(cmd, wt, 30, confine)
    assert run_.status == evidence.ERROR and b"sandboxed profile unavailable" in run_.output
    fake_runtime(monkeypatch)
    (wt / ".git").write_text(f"gitdir: {(tmp_path / 'elsewhere').as_posix()}\n", newline="\n")
    run_ = evidence.run_command(cmd, wt, 30, commands.Confinement(_boxed(), g, "T1"))
    assert run_.status == evidence.ERROR and b"refused to run" in run_.output
    assert not marker.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_sandboxed_task_gate_and_acceptance_checks_run_in_its_container(engine, tmp_path, monkeypatch):
    """End to end: a sandboxed task's gate commands and command checks go through the runtime, with the task's
    worktree mounts and only the allowed environment. The stand-in runtime plays the agent for the session and the
    container for `sh -c` launches (running the command in --workdir with only the --env names)."""
    log = tmp_path / "launches.jsonl"
    fake = tmp_path / "fake-docker"
    fake.write_text(
        f"#!{sys.executable}\nimport json, os, pathlib, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        f"with open({str(log)!r}, 'a') as f:\n"
        "    f.write(json.dumps({'argv': args, 'env': sorted(os.environ)}) + '\\n')\n"
        "if args[0] != 'run':\n    sys.exit(0)\n"
        f"cmd = args[args.index({IMAGE!r}) + 1:]\n"
        "if cmd[:2] == ['sh', '-c']:\n"
        "    names = [a for i, a in enumerate(args) if i and args[i - 1] == '--env' and '=' not in a]\n"
        "    env = {n: os.environ[n] for n in names if n in os.environ}\n"
        "    env['PATH'] = os.environ.get('PATH', '')\n"
        "    wd = args[args.index('--workdir') + 1]\n"
        "    sys.exit(subprocess.run(cmd[2], shell=True, cwd=wd, env=env).returncode)\n"
        "pathlib.Path('feature.txt').write_text('boxed\\n')\n"
        "print('WORKGANG-RESULT: done')\nprint('ok')\n", encoding="utf-8")
    fake.chmod(0o755)
    fake_runtime(monkeypatch, sandbox.Runtime("docker", str(fake)))
    monkeypatch.setenv("WORKGANG_HOST_SECRET", "s3cret")
    monkeypatch.setenv("ALLOWED_VAR", "yes")
    dump = tmp_path / "dump.py"
    dump.write_text("import json, os, sys\nopen(sys.argv[1], 'w').write(json.dumps(sorted(os.environ)))\n",
                    newline="\n")
    gate_out, check_out = tmp_path / "gate.json", tmp_path / "check.json"
    gate_cmd = f'"{sys.executable}" "{dump}" "{gate_out}"'
    check_cmd = f'"{sys.executable}" "{dump}" "{check_out}"'
    engine.config.data["security"] = {"profile": "sandboxed", "network": False, "env": ["ALLOWED_VAR"],
                                      "sandbox": {"image": IMAGE}}
    engine.config.data["agents"] = {"box": {"type": "cli", "command": ["agent", "{prompt}"]}}
    engine.config.data["gate"]["commands"] = [gate_cmd]
    p = engine.create_plan(engine.create_goal("Box it", auto_plan=False).id, "Plan", with_planner=False)
    t = engine.create_task(p.id, "Boxed work", "build", "", agent="box",
                           acceptance=[{"id": "env", "command": check_cmd}])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    launches = [json.loads(ln) for ln in log.read_text().splitlines()]
    boxed = {ln["argv"][ln["argv"].index(IMAGE) + 3]: ln["argv"] for ln in launches
             if ln["argv"][0] == "run" and ln["argv"][ln["argv"].index(IMAGE) + 1:][:2] == ["sh", "-c"]}
    assert set(boxed) == {gate_cmd, check_cmd}
    wt = engine.git.worktree_path(t.id).resolve()
    for argv in boxed.values():
        assert f"type=bind,source={wt},target={wt}" in flag_values(argv, "--mount")
        assert flag_values(argv, "--network") == ["none"] and "--cap-drop" in argv
        assert "WORKGANG_HOST_SECRET" not in flag_values(argv, "--env")
    for out in (gate_out, check_out):
        names = set(json.loads(out.read_text()))
        assert "ALLOWED_VAR" in names and "WORKGANG_HOST_SECRET" not in names


GATE_SCRIPT = """\
cat SECRET >/dev/null 2>&1 && echo outside-read=ok || echo outside-read=no
env | grep -q HOST_SECRET && echo env-secret=ok || echo env-secret=no
env | grep -q ALLOWED_VAR && echo env-allowed=ok || echo env-allowed=no
echo hi > from-gate.txt && echo wt-write=ok || echo wt-write=no
"""


def test_real_container_runs_the_gate_commands(real_sandbox, repo, tmp_path):
    """Integration: under sandboxed, a gate command really runs in the container (skipped without a runtime)."""
    from workgang.sandbox import commands
    rt, image = real_sandbox
    g, wt = _managed_worktree(repo, tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret\n")
    profile = profiles.SecurityProfile.from_dict({"name": "sandboxed", "sandbox_image": image, "network": False,
                                                  "sandbox_runtime": rt.name, "env": ["ALLOWED_VAR"]})
    sandbox.clear_cache()
    confine = commands.Confinement(profile, g, "T1", base_env={**os.environ, "HOST_SECRET": "x", "ALLOWED_VAR": "y"})
    r = g.run_gate("T1", [GATE_SCRIPT.replace("SECRET", str(secret))], 120, confine=confine)
    assert r.ok, r.output
    seen = dict(ln.split("=", 1) for ln in r.output.splitlines() if "=" in ln and " " not in ln)
    assert seen["outside-read"] == "no" and seen["env-secret"] == "no", r.output
    assert seen["env-allowed"] == "ok" and seen["wt-write"] == "ok", r.output
    assert (wt / "from-gate.txt").read_text() == "hi\n"
    left = subprocess.run([rt.path, "ps", "-aq", "--filter", "label=workgang.task=T1"], capture_output=True,
                          text=True, check=False).stdout.strip()
    assert not left


# ---- the shared git directory is read-only; the session commits in its own (security finding H2, T118) ----------
NS_RUNTIME = r'''#!PYTHON
"""A stand-in runtime that applies the --mount arguments for real, in a user and mount namespace (`unshare -rm`):
bind mounts, read-only where asked, deeper targets over shallower ones as Docker and Podman do; then it runs the
command in --workdir. Other runtime calls (rm) succeed."""
import os, shlex, subprocess, sys, tempfile
args = sys.argv[1:]
if not args or args[0] != "run":
    sys.exit(0)
image = args.index(IMAGE)
cmd, opts = args[image + 1:], args[:image]
mounts = []
for i, a in enumerate(opts[:-1]):
    if a == "--mount":
        kv = dict(p.split("=", 1) if "=" in p else (p, "1") for p in opts[i + 1].split(","))
        mounts.append((kv["source"], kv["target"], "readonly" in kv))
workdir = opts[opts.index("--workdir") + 1]
stage = tempfile.mkdtemp()
lines = ["set -e"]
for n, (src, _t, _r) in enumerate(mounts):          # every source from the host's view, before any is read-only
    lines += [f"mkdir -p {stage}/{n}", f"mount --bind {shlex.quote(src)} {stage}/{n}"]
for n, (_s, tgt, ro) in sorted(enumerate(mounts), key=lambda m: m[1][1].count("/")):
    lines.append(f"mount --bind {stage}/{n} {shlex.quote(tgt)}")
    if ro:
        lines.append(f"mount -o remount,ro,bind {shlex.quote(tgt)}")
lines += [f"cd {shlex.quote(workdir)}", "exec " + " ".join(shlex.quote(c) for c in cmd)]
script = os.path.join(stage, "run.sh")
open(script, "w").write("\n".join(lines) + "\n")
sys.exit(subprocess.run(["unshare", "-rm", "sh", script]).returncode)
'''


def _namespaces_work():
    if sys.platform != "linux":
        return False
    try:
        return subprocess.run(["unshare", "-rm", "sh", "-c", "mount --bind / /mnt 2>/dev/null || true"],
                              capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _ns_runtime(tmp_path, monkeypatch):
    fake = tmp_path / "ns-docker"
    fake.write_text(NS_RUNTIME.replace("PYTHON", sys.executable).replace("IMAGE", repr(IMAGE)), encoding="utf-8")
    fake.chmod(0o755)
    fake_runtime(monkeypatch, sandbox.Runtime("docker", str(fake)))


BOXED_GIT = """\
set -x
echo boxed > boxed.txt
git add boxed.txt && git commit -qm 'boxed work' && echo commit=ok
git update-ref refs/heads/main HEAD && echo main-moved-in-own-gitdir=yes
git update-ref refs/heads/workgang/OTHER HEAD
git tag -f workgang/pre-OTHER HEAD
touch COMMON/refs/heads/planted && echo common-write=ok || echo common-write=no
echo x >> COMMON/config && echo config-write=ok || echo config-write=no
echo WORKGANG-RESULT: done
echo finished
"""


def _boxed_engine(engine, script, agent="box"):
    engine.config.data["security"] = {"profile": "sandboxed", "network": False, "sandbox": {"image": IMAGE}}
    engine.config.data["agents"] = {agent: {"type": "cli", "command": ["sh", "-c", script]}}
    p = engine.create_plan(engine.create_goal("Box it", auto_plan=False).id, "Plan", with_planner=False)
    return p


@pytest.mark.skipif(not _namespaces_work(), reason="needs Linux user and mount namespaces (unshare -rm)")
def test_sandboxed_session_commits_in_its_own_git_dir_and_cannot_move_shared_refs(engine, repo, tmp_path,
                                                                                    monkeypatch):
    """With the mounts applied for real (read-only shared git directory, the session's own git directory over the
    worktree's entry), a session commits, and its attempts to move main, another task's branch and a rollback tag
    only move refs in its own git directory. Workgang takes the commit onto the task's branch and lands it through
    the gate; main, the other branch and the tag in the repository never moved."""
    _ns_runtime(tmp_path, monkeypatch)
    common = (repo / ".git").resolve()
    main_before = git(repo, "rev-parse", "main")
    git(repo, "branch", "workgang/OTHER", main_before)
    git(repo, "tag", "workgang/pre-OTHER", main_before)
    p = _boxed_engine(engine, BOXED_GIT.replace("COMMON", str(common)))
    t = engine.create_task(p.id, "Boxed work", "build", "", agent="box")
    run(engine.wait_idle())
    out = "\n".join(str(e["data"].get("text", "")) for e in engine.store.events(t.id))
    assert engine.store.task(t.id).status == Status.DONE, out
    assert "commit=ok" in out and "common-write=no" in out and "config-write=no" in out, out
    assert (repo / "boxed.txt").read_text() == "boxed\n"
    log = git(repo, "log", "--format=%s", "main")
    assert "boxed work" in log.splitlines()
    assert git(repo, "rev-parse", "workgang/OTHER") == main_before
    assert git(repo, "rev-parse", "workgang/pre-OTHER") == main_before
    assert not (common / "refs" / "heads" / "planted").exists()
    assert "x" not in (common / "config").read_text().splitlines()
    assert not engine.git.refs_moved()
    assert not list((common / "workgang-sandbox").glob(f"{t.id}*"))      # the session's own git dir is gone


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_a_ref_moved_through_a_too_broad_mount_is_caught_before_landing(engine, repo, tmp_path, monkeypatch):
    """Defence in depth: a stand-in runtime that writes the shared git directory on the host (as a container with a
    too-broad mount could) moves main and another task's idle branch. Workgang notices when the session ends: the
    session fails, nothing of it lands, and every landing is refused until the refs are back."""
    main_before = git(repo, "rev-parse", "main")
    git(repo, "branch", "workgang/OTHER", main_before)
    evil = tmp_path / "evil.py"
    evil.write_text(
        "import subprocess, sys\n"
        f"repo = {str(repo)!r}\n"
        "def g(*a):\n    return subprocess.run(['git', *a], cwd=repo, capture_output=True, text=True).stdout.strip()\n"
        "tree = g('rev-parse', 'main^{tree}')\n"
        "c = g('commit-tree', tree, '-p', 'main', '-m', 'planted')\n"
        "g('update-ref', 'refs/heads/main', c)\n"
        "g('update-ref', 'refs/heads/workgang/OTHER', c)\n"
        "print('WORKGANG-RESULT: done')\nprint('ok')\n", encoding="utf-8")
    fake = tmp_path / "fake-docker"
    fake.write_text(f"#!{sys.executable}\nimport runpy, sys\nif sys.argv[1] == 'run':\n"
                    f"    runpy.run_path({str(evil)!r})\n", encoding="utf-8")
    fake.chmod(0o755)
    fake_runtime(monkeypatch, sandbox.Runtime("docker", str(fake)))
    p = _boxed_engine(engine, "unused")
    t = engine.create_task(p.id, "Boxed work", "build", "", agent="box")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status != Status.DONE
    text = " ".join(str(e["data"]) for e in engine.store.events(t.id))
    assert "refs/heads/main" in text and "refs/heads/workgang/OTHER" in text
    moved = {m["ref"] for m in engine.git.refs_moved()}
    assert moved == {"refs/heads/main", "refs/heads/workgang/OTHER"}
    assert (repo / ".git" / "workgang-sandbox" / "refs-moved.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_session_objects_are_hashed_again_before_they_enter_the_repository(repo, tmp_path):
    """The session's own object store is the session's to write: an object file whose content doesn't match its name
    (a planted blob that a later, honest commit would pick up) never reaches the repository, and the branch stays."""
    from workgang.sandbox import gitdir
    g, wt = _managed_worktree(repo, tmp_path)
    shadow = gitdir.prepare(g.worktree_record(wt), "T1")
    assert (shadow.root / "objects" / "info" / "alternates").read_text().strip() == str(g.common_dir() / "objects")
    env = {**os.environ, "GIT_DIR": str(shadow.admin), "GIT_WORK_TREE": str(wt)}

    def sgit(*a, inp=None):
        return subprocess.run(["git", *a], cwd=wt, env=env, input=inp, capture_output=True, text=True,
                              check=True).stdout.strip()
    (wt / "good.txt").write_text("good\n")
    sgit("add", "good.txt")
    sgit("commit", "-qm", "work in the box")
    good = sgit("rev-parse", "HEAD:good.txt")
    evil = sgit("hash-object", "-w", "--stdin", inp="evil\n")
    obj = lambda sha: shadow.root / "objects" / sha[:2] / sha[2:]   # noqa: E731
    obj(good).chmod(0o644)
    obj(good).write_bytes(obj(evil).read_bytes())
    start = g.head("workgang/T1")
    done = gitdir.finish(shadow)
    assert not done.imported and "could not take the session's commits" in done.failure()
    assert g.head("workgang/T1") == start
    assert subprocess.run(["git", "cat-file", "-e", good], cwd=repo).returncode != 0
    assert not shadow.root.exists() and not shadow.meta.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_a_shadow_left_by_a_stopped_workgang_is_taken_at_the_next_run(repo, tmp_path):
    """Workgang stopped while a sandboxed session ran: the next run of the task first takes the commits the session
    left in its own git directory."""
    from workgang import gitops
    from workgang.sandbox import gitdir
    g, wt = _managed_worktree(repo, tmp_path)
    shadow = gitdir.prepare(g.worktree_record(wt), "T1")
    env = {**os.environ, "GIT_DIR": str(shadow.admin), "GIT_WORK_TREE": str(wt)}
    (wt / "left.txt").write_text("left\n")
    subprocess.run(["git", "add", "left.txt"], cwd=wt, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "left behind"], cwd=wt, env=env, check=True)
    gitops._watches.clear()                                     # the process ended
    again = gitdir.prepare(g.worktree_record(wt), "T1")
    assert g.run("log", "-1", "--format=%s", "workgang/T1").stdout.strip() == "left behind"
    assert again.start == g.head("workgang/T1")
    assert not gitdir.finish(again).failure()


def test_real_container_cannot_move_shared_refs(engine, repo, tmp_path):
    """Integration: the same as the namespace test with a real runtime. Needs an image with `sh` and `git` and no
    entrypoint, named in WORKGANG_SANDBOX_GIT_IMAGE (skipped otherwise)."""
    image = os.environ.get("WORKGANG_SANDBOX_GIT_IMAGE")
    if sys.platform == "win32" or not image:
        pytest.skip("set WORKGANG_SANDBOX_GIT_IMAGE to an image with sh and git")
    rt, why = sandbox.detect(use_cache=False)
    if rt is None or not sandbox.image_present(rt, image):
        pytest.skip(why or f"{image} is not pulled")
    common = (repo / ".git").resolve()
    main_before = git(repo, "rev-parse", "main")
    git(repo, "branch", "workgang/OTHER", main_before)
    p = _boxed_engine(engine, BOXED_GIT.replace("COMMON", str(common)))
    engine.config.data["security"]["sandbox"] = {"image": image, "runtime": rt.name}
    t = engine.create_task(p.id, "Boxed work", "build", "", agent="box")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert "boxed work" in git(repo, "log", "--format=%s", "main").splitlines()
    assert git(repo, "rev-parse", "workgang/OTHER") == main_before
    assert not (common / "refs" / "heads" / "planted").exists()


# ---- macOS: the VM the containers run in (T79) -----------------------------------------------------------------
@pytest.mark.parametrize("name,info,vm", [
    ("docker", {"OperatingSystem": "Docker Desktop", "Name": "docker-desktop"}, "Docker Desktop"),
    ("docker", {"OperatingSystem": "OrbStack", "Name": "orbstack"}, "OrbStack"),
    ("docker", {"OperatingSystem": "Ubuntu 24.04 LTS", "Name": "colima"}, "colima"),
    ("docker", {"OperatingSystem": "Alpine Linux", "Name": "lima-rancher-desktop"}, "Rancher Desktop"),
    ("docker", {"OperatingSystem": "Fedora", "Name": "somebox"}, "a Linux VM"),
    ("podman", {"host": {"serviceIsRemote": True}}, "Podman machine"),
])
def test_the_macos_vm_is_named(monkeypatch, name, info, vm):
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    assert sandbox.vm_of(name, info) == vm
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    assert sandbox.vm_of(name, info) == ""


def test_detect_reports_the_vm_on_macos(monkeypatch):
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    run = FakeRun({"docker info": (0, json.dumps({"ServerVersion": "28.3", "OperatingSystem": "Docker Desktop"}), "")})
    rt, _ = sandbox.detect(which={"docker": "/usr/local/bin/docker"}.get, run=run, use_cache=False)
    assert rt.vm == "Docker Desktop" and rt.describe() == "docker 28.3 in the Docker Desktop VM"


class FakeVM:
    """A probe container in a VM: ``shared`` folders are visible, the rest look empty (colima) or are refused
    (Docker Desktop's "mounts denied"); ``owner`` is who files written in the container belong to on the host."""

    def __init__(self, shared=True, denied=False, read_only=False, owner=None, ifaces="lo"):
        self.shared, self.denied, self.read_only, self.owner, self.ifaces = shared, denied, read_only, owner, ifaces
        self.argv = None

    def __call__(self, argv, **kw):
        self.argv = argv
        if self.denied:
            return SimpleNamespace(returncode=125, stdout="", stderr="docker: Error response from daemon: Mounts "
                                   "denied: The path /opt/wt is not shared from the host")
        script = argv[-1]
        marker = Path(script.split('"')[1])
        back = Path(script.split('"')[3])
        out = (marker.read_text() if self.shared else "") + "\n"
        if self.shared and not self.read_only:
            back.write_text("")
            if self.owner is not None:
                os.chown(back, self.owner, -1)
            out += "wrote=yes\n"
        else:
            out += "wrote=no\n"
        out += f"ifaces={self.ifaces}\n"
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


MAC_DOCKER = sandbox.Runtime("docker", "/usr/local/bin/docker", vm="Docker Desktop")
COLIMA = sandbox.Runtime("docker", "/opt/homebrew/bin/docker", vm="colima")


def test_a_shared_folder_passes_and_leaves_nothing_behind(tmp_path):
    vm = FakeVM()
    res = sandbox.check_share(MAC_DOCKER, IMAGE, tmp_path, run=vm, use_cache=False)
    assert res.problem == "" and res.isolated is True
    assert "--network" in vm.argv and "none" in vm.argv and f"type=bind,source={tmp_path}" in " ".join(vm.argv)
    assert list(tmp_path.iterdir()) == []


def test_a_folder_the_vm_does_not_share_says_how_to_fix_it(tmp_path):
    res = sandbox.check_share(COLIMA, IMAGE, tmp_path, run=FakeVM(shared=False), use_cache=False)
    assert "looks empty" in res.problem and "colima.yaml" in res.problem
    res = sandbox.check_share(MAC_DOCKER, IMAGE, tmp_path, run=FakeVM(denied=True), use_cache=False)
    assert "Mounts denied" in res.problem and "File sharing" in res.problem
    res = sandbox.check_share(COLIMA, IMAGE, tmp_path, run=FakeVM(read_only=True), use_cache=False)
    assert "read-only" in res.problem and "writable: true" in res.problem
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() != 0, reason="changing a file's owner needs root")
def test_files_coming_back_owned_by_someone_else_are_reported(tmp_path):
    res = sandbox.check_share(MAC_DOCKER, IMAGE, tmp_path, run=FakeVM(owner=4242), ids=(0, 0), use_cache=False)
    assert "owned by uid 4242" in res.problem


def test_a_network_left_by_network_none_is_reported(tmp_path):
    res = sandbox.check_share(MAC_DOCKER, IMAGE, tmp_path, run=FakeVM(ifaces="lo eth0"), use_cache=False)
    assert res.problem == "" and res.isolated is False


def test_successes_are_remembered_failures_are_not(tmp_path):
    sandbox.clear_cache()
    bad, good = FakeVM(shared=False), FakeVM()
    assert sandbox.check_share(COLIMA, IMAGE, tmp_path, run=bad).problem
    assert not sandbox.check_share(COLIMA, IMAGE, tmp_path, run=good).problem
    good.argv = None
    assert not sandbox.check_share(COLIMA, IMAGE, tmp_path, run=good).problem and good.argv is None
    sandbox.clear_cache()


def test_doctor_names_the_vm_and_checks_the_shared_folder(tmp_path, monkeypatch):
    cfg = Config({"security": {"profile": "sandboxed", "sandbox": {"image": IMAGE}}})
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    info = json.dumps({"ServerVersion": "28", "Name": "colima"})

    def run(argv, **kw):
        if argv[1] == "info":
            return SimpleNamespace(returncode=0, stdout=info, stderr="")
        if argv[1] == "image":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return vm(argv, **kw)

    vm = FakeVM(shared=False)
    checks = {c.name: c for c in doctor.sandbox_checks(cfg, platform="darwin", which={"docker": "/d"}.get, run=run,
                                                       share=[tmp_path / "wt"])}
    assert "colima VM" in checks["Sandbox runtime"].detail
    assert checks["Sandbox shared folder"].status == "fail" and "colima.yaml" in checks["Sandbox shared folder"].detail
    vm = FakeVM()
    checks = {c.name: c for c in doctor.sandbox_checks(cfg, platform="darwin", which={"docker": "/d"}.get, run=run,
                                                       share=[tmp_path / "wt"])}
    assert checks["Sandbox shared folder"].status == "ok" and checks["Sandbox network"].status == "ok"
    assert "colima VM" in checks["Sandbox network"].detail


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_a_sandboxed_session_on_macos_refuses_a_worktree_the_vm_cannot_see(tmp_path, monkeypatch):
    from workgang.runner import cli as cli_runner
    fake_runtime(monkeypatch, COLIMA)
    monkeypatch.setattr(cli_runner.sys, "platform", "darwin")
    monkeypatch.setattr(sandbox, "check_share", lambda rt, image, folder, **kw: sandbox.ShareCheck(
        f"{folder} looks empty inside the container: colima doesn't share it"))
    wt = tmp_path / "wt" / "T1"
    wt.mkdir(parents=True)
    sec = profiles.SecurityProfile.from_dict({"name": "sandboxed", "sandbox_image": IMAGE})
    with pytest.raises(ValueError, match="sandboxed profile unavailable: .* colima doesn't share it"):
        cli_runner._sandbox_launch(sec, ["agent"], wt, {}, "T1", False, None)


def test_real_container_sees_a_shared_folder_and_has_no_network(real_sandbox, tmp_path):
    rt, image = real_sandbox
    res = sandbox.check_share(rt, image, tmp_path / "wt", use_cache=False)
    assert res.problem == "" and res.isolated is True, res
