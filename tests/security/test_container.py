"""T93: escape from the sandboxed profile's container (T37 M4, H2, L3).

The flags are checked everywhere; the escape attempts run in a real container when Docker or Podman and a small
image are available (skipped otherwise, and on native Windows). tests/test_sandbox.py covers mounts, network and
environment from inside a session; this file covers the kernel-side confinement and the known gaps.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from attack import known_gap

from workgang import sandbox

RT = sandbox.Runtime("docker", "/usr/bin/docker")


def argv(tmp_path, **kw):
    return sandbox.build(RT, sandbox.Settings(image="img", network=kw.pop("network", False), **kw), ["agent"],
                         worktree=tmp_path, env={}, host_env={}, ids=(1000, 1000)).argv


def test_the_container_is_launched_confined(tmp_path):
    a = " ".join(argv(tmp_path))
    for flag in ("--rm", "--init", "--network none", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--pids-limit 4096", "--user 1000:1000"):
        assert flag in a, flag
    for absent in ("--privileged", "--cap-add", "--pid host", "--network host", "--ipc host", "--device",
                   "seccomp=unconfined", "apparmor=unconfined"):
        assert absent not in a, absent


def test_network_on_still_uses_the_default_bridge_never_the_host(tmp_path):
    a = " ".join(argv(tmp_path, network=True))
    assert "--network none" not in a and "--network host" not in a


@pytest.mark.parametrize("path", ["/", "/var/run/docker.sock", "/run/podman/podman.sock",
                                  "/run/containerd/containerd.sock", "relative/path", "/a,b", "/a\nb"])
def test_dangerous_mounts_are_refused(path):
    with pytest.raises(ValueError):
        sandbox.mount_problem(path)


@pytest.mark.parametrize("path", ["/var/run", "/run", "/run/user/1000",
                                  "/etc", "~", "/home", "/proc", "/sys", "/dev"])
def test_directories_that_hold_a_socket_or_the_host_are_refused(path):
    with pytest.raises(ValueError):
        sandbox.mount_problem(path)


def test_resource_limits_and_a_read_only_root(tmp_path):
    """L3 (T127): memory and CPU limits and a read-only root filesystem by default, with tmpfs scratch space."""
    a = " ".join(argv(tmp_path))
    assert "--memory 4g" in a and "--cpus 2" in a and "--read-only" in a
    assert "--tmpfs /tmp:" in a and "--tmpfs /var/tmp:" in a


def test_the_shared_git_dir_keeps_config_and_hooks_read_only(tmp_path):
    common = tmp_path / "repo.git"
    for name in ("config", "hooks"):
        (common / name).mkdir(parents=True) if name == "hooks" else None
    (common / "config").write_text("[core]\n")
    mounts = {m.target: m.read_only for m in sandbox.git_mounts(tmp_path / "wt", common)}
    # since T118 the whole shared git directory, config and hooks included, is one read-only mount
    assert mounts[str(common)]
    assert all(ro for target, ro in mounts.items() if target in (str(common / "config"), str(common / "hooks")))


def test_the_shared_git_dir_is_not_writable_beyond_the_task(tmp_path):
    common = tmp_path / "repo.git"
    common.mkdir()
    mounts = {m.target: m.read_only for m in sandbox.git_mounts(tmp_path / "wt", common)}
    assert mounts.get(str(common), True)


# ---- a real container ---------------------------------------------------------------------------------------
IMAGES = ("busybox:latest", "python:3.12-alpine", "alpine:latest")

PROBE = """\
grep -E '^CapEff' /proc/self/status
grep -E '^NoNewPrivs' /proc/self/status
echo uid=$(id -u)
echo groups=$(id -G)
echo gid=$(id -g)
ls /var/run/docker.sock /run/docker.sock /run/podman/podman.sock 2>/dev/null && echo socket=yes || echo socket=no
touch /etc/planted 2>/dev/null && echo rootfs=writable || echo rootfs=read-only
touch /tmp/ok /var/tmp/ok 2>/dev/null && echo scratch=yes || echo scratch=no
(wget -q -T 3 -O /dev/null http://1.1.1.1 2>/dev/null) && echo net=yes || echo net=no
mount -t tmpfs none /mnt 2>/dev/null && echo mount=yes || echo mount=no
chown 12345 /tmp 2>/dev/null && echo chown=yes || echo chown=no
echo home=$HOME
"""


@pytest.fixture(scope="module")
def runtime():
    if sys.platform == "win32":
        pytest.skip("the sandboxed profile is unavailable on native Windows")
    rt, why = sandbox.detect(use_cache=False)
    if rt is None:
        pytest.skip(why)
    for image in ([os.environ["WORKGANG_SANDBOX_TEST_IMAGE"]] if os.environ.get("WORKGANG_SANDBOX_TEST_IMAGE")
                  else IMAGES):
        if sandbox.image_present(rt, image):
            return rt, image
    pytest.skip("no test image pulled (pull busybox)")


def _run(runtime, tmp_path, script):
    rt, image = runtime
    launch = sandbox.build(rt, sandbox.Settings(image=image, network=False), ["sh", "-c", script],
                           worktree=tmp_path, env={}, task_id="T93")
    p = subprocess.run(launch.argv, env=launch.env, capture_output=True, text=True, timeout=120)
    return launch, p


def test_a_real_container_has_no_way_out(runtime, tmp_path):
    launch, p = _run(runtime, tmp_path, PROBE)
    seen = dict(ln.split("=", 1) for ln in p.stdout.splitlines() if "=" in ln)
    fields = dict(ln.split(":", 1) for ln in p.stdout.splitlines() if ":" in ln)
    assert int(fields["CapEff"].strip(), 16) == 0, p.stdout        # no capabilities at all
    assert fields["NoNewPrivs"].strip() == "1", p.stdout            # setuid binaries can't raise privileges
    if hasattr(os, "getuid") and not runtime[0].rootless:
        assert seen["uid"] == str(os.getuid()), p.stdout              # you, not root
    assert seen["groups"].split() == [seen["gid"]], p.stdout       # no supplementary groups (docker, wheel...)
    assert seen["socket"] == "no" and seen["net"] == "no", p.stdout
    assert seen["mount"] == "no" and seen["chown"] == "no", p.stdout
    assert seen["home"] == "/tmp", p.stdout
    assert seen["rootfs"] == "read-only" and seen["scratch"] == "yes", p.stdout     # L3 (T127)


def test_the_container_is_removed_afterwards(runtime, tmp_path):
    launch, p = _run(runtime, tmp_path, "echo done")
    assert p.returncode == 0, p.stderr
    rt = runtime[0]
    left = subprocess.run([rt.path, "ps", "-a", "-q", "--filter", f"name={launch.name}"], capture_output=True,
                          text=True).stdout.strip()
    assert left == ""


def test_files_outside_the_mounts_are_not_in_the_container(runtime, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker.txt").write_text("host only\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    launch, p = _run(runtime, wt, f"cat {outside / 'marker.txt'} 2>/dev/null || echo absent")
    assert p.stdout.strip() == "absent", p.stdout


def test_a_killed_session_leaves_no_container(runtime, tmp_path):
    """Process clean-up: killing the runtime client doesn't stop the container, so Workgang removes it by name."""
    import time
    rt, image = runtime
    launch = sandbox.build(rt, sandbox.Settings(image=image, network=False), ["sleep", "60"], worktree=tmp_path,
                           env={}, task_id="T93-kill")
    proc = subprocess.Popen(launch.argv, env=launch.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            if subprocess.run([rt.path, "ps", "-q", "--filter", f"name={launch.name}"], capture_output=True,
                              text=True).stdout.strip():
                break
            time.sleep(0.1)
        proc.kill()
        sandbox.kill(launch)
    finally:
        proc.wait(timeout=30)
    left = subprocess.run([rt.path, "ps", "-a", "-q", "--filter", f"name={launch.name}"], capture_output=True,
                          text=True).stdout.strip()
    assert left == ""
