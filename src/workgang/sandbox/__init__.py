"""The ``sandboxed`` security profile (T33 decision, T36): agent processes run in an OCI container.

Docker or rootless Podman on Linux and macOS. Native Windows reports "sandboxed profile unavailable" (T33 Q8, Q9);
``restricted`` and ``trusted-local`` work there as usual. What the container gets:

* the task worktree, read-write, at the same path as on the host (so paths in output and git's own files match);
* the repository's shared git directory, **read-only** (security finding H2, T118), and, for a session in a task
  worktree, a git directory of its own (``sandbox.gitdir``) mounted over the worktree's entry in it: the session
  commits there, and Workgang takes its branch from it afterwards, so it can't move ``main``, other tasks' branches
  or rollback tags, or change objects, ``config`` or hooks in the repository;
* the paths in ``security.sandbox.read_paths`` (read-only) and ``security.sandbox.write_paths`` (read-write);
* a private ``/tmp`` (tmpfs), also used as ``HOME``;
* no network (``--network none``) when ``security.network = false``; the runtime's default network otherwise;
* only the environment variables the restricted profile passes (minus the host-specific ones such as ``PATH`` and
  ``HOME``), the agent's auth variable and ``security.env``, passed by name so no value appears on a command line;
* your user id (Docker: ``--user uid:gid``; rootless Podman: ``--userns keep-id``; rootless Docker: the container's
  root, which is you), no capabilities, ``no-new-privileges``.

Nothing here runs a subprocess at import time, so the module imports on every OS. ``detect`` and ``status`` cache
their answer for a few minutes: the task page asks on every request.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

RUNTIMES = ("docker", "podman")
UNAVAILABLE = "sandboxed profile unavailable"
WINDOWS_REASON = (f"{UNAVAILABLE} on native Windows in this version of Workgang; use restricted or trusted-local "
                  "(T33)")
HOME_IN_CONTAINER = "/tmp"
LABEL = "workgang.task"
CACHE_S = 300.0

# Host-specific variables that make no sense inside the container: the image sets its own PATH, and HOME is the
# container's private /tmp.
HOST_ONLY_ENV = frozenset({"PATH", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "COMSPEC",
                           "PATHEXT", "APPDATA", "LOCALAPPDATA"})
# What the runtime's own client needs from Workgang's environment to reach its daemon or socket. These go to the
# `docker`/`podman` process, never into the container.
RUNTIME_ENV = ("PATH", "HOME", "USER", "LOGNAME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
               "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
               "CONTAINER_HOST", "CONTAINER_CONNECTION", "CONTAINERS_CONF", "CONTAINERS_STORAGE_CONF",
               "DBUS_SESSION_BUS_ADDRESS", "TMPDIR")
# Paths a mount may never expose: the runtime's own control socket would let the session start an unconfined
# container.
FORBIDDEN_SUFFIXES = ("docker.sock", "podman.sock", "containerd.sock")


@dataclass(frozen=True)
class Runtime:
    name: str               # "docker" | "podman"
    path: str               # the executable
    rootless: bool = False  # rootless Docker or Podman: the container's root is the host user
    version: str = ""
    vm: str = ""            # the Linux VM the containers run in on macOS ("Docker Desktop", "colima"...), or ""

    def describe(self) -> str:
        return (f"{self.name} {self.version}".strip() + (" (rootless)" if self.rootless else "")
                + (f" in the {self.vm} VM" if self.vm else ""))


@dataclass(frozen=True)
class Status:
    available: bool
    reason: str = ""                  # why not, starting with UNAVAILABLE
    runtime: Runtime | None = None
    image: str = ""


@dataclass(frozen=True)
class Mount:
    source: str
    target: str
    read_only: bool = False

    def arg(self) -> str:
        return f"type=bind,source={self.source},target={self.target}" + (",readonly" if self.read_only else "")


@dataclass
class Settings:
    """``[security.sandbox]``, with ``security.network``."""
    image: str = ""
    runtime: str = "auto"                     # auto | docker | podman
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    network: bool = True
    extra_args: tuple[str, ...] = field(default_factory=tuple)   # not configurable: tests and future use

    @classmethod
    def from_mapping(cls, sandbox: Mapping[str, Any] | None, network: bool = True) -> "Settings":
        s = dict(sandbox or {})
        return cls(image=str(s.get("image") or ""), runtime=str(s.get("runtime") or "auto"),
                   read_paths=tuple(str(p) for p in s.get("read_paths") or ()),
                   write_paths=tuple(str(p) for p in s.get("write_paths") or ()), network=bool(network))


def validate(sandbox: Any) -> None:
    """Shape of ``[security.sandbox]``; raises ValueError."""
    if sandbox is None:
        return
    if not isinstance(sandbox, Mapping):
        raise ValueError("security.sandbox must be a table, e.g. [security.sandbox] image = \"my-agent:latest\"")
    known = {"image", "runtime", "read_paths", "write_paths"}
    if unknown := sorted(set(sandbox) - known):
        raise ValueError(f"security.sandbox.{unknown[0]} is not a setting; use {', '.join(sorted(known))}")
    if "image" in sandbox and not isinstance(sandbox["image"], str):
        raise ValueError("security.sandbox.image must be an image name, e.g. \"ghcr.io/you/agent:1\"")
    rt = sandbox.get("runtime", "auto")
    if rt not in ("auto", *RUNTIMES):
        raise ValueError(f"security.sandbox.runtime = {rt!r}: use auto, docker or podman")
    for key in ("read_paths", "write_paths"):
        paths = sandbox.get(key, [])
        if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
            raise ValueError(f"security.sandbox.{key} must be a list of absolute paths")
        for p in paths:
            mount_problem(p)


def mount_problem(path: str) -> None:
    """Raise ValueError for a path that can't be mounted safely."""
    expanded = os.path.expanduser(path)
    if not (expanded.startswith("/") or Path(expanded).is_absolute()):
        raise ValueError(f"sandbox mounts need absolute paths: {path!r}")
    if any(c in expanded for c in ",\n\r\0"):
        raise ValueError(f"sandbox mount paths can't contain commas or line breaks: {path!r}")
    norm = expanded.rstrip("/") or "/"
    if norm == "/":
        raise ValueError("the sandbox can't mount the whole filesystem (/)")
    if norm.endswith(FORBIDDEN_SUFFIXES):
        raise ValueError(f"mounting a container runtime socket ({path}) would let the session leave the sandbox")


# ---- runtime detection --------------------------------------------------------------------------------------
_cache: dict[Any, tuple[float, Any]] = {}
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _shared_ok.clear()


def _platform() -> str:
    return sys.platform


def _probe(name: str, exe: str, run: Callable[..., Any]) -> tuple[Runtime | None, str]:
    """Ask the runtime whether it is reachable and rootless."""
    fmt = "{{json .}}"
    try:
        p = run([exe, "info", "--format", fmt], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"`{name} info` failed: {e}"
    if p.returncode != 0:
        why = (p.stderr or p.stdout or "").strip().splitlines()
        return None, f"`{name} info` failed: {why[-1] if why else f'exit {p.returncode}'}"
    try:
        info = json.loads(p.stdout or "{}")
    except ValueError:
        info = {}
    if not isinstance(info, dict):
        info = {}
    if name == "docker":
        if info.get("ServerErrors"):
            return None, f"the Docker daemon isn't reachable: {info['ServerErrors'][0]}"
        sec = " ".join(str(x) for x in info.get("SecurityOptions") or [])
        return Runtime(name, exe, "rootless" in sec, str(info.get("ServerVersion") or ""), vm_of(name, info)), ""
    host = info.get("host") or {}
    rootless = bool(((host.get("security") or {}).get("rootless")))
    version = str((info.get("version") or {}).get("Version") or "")
    return Runtime(name, exe, rootless, version, vm_of(name, info)), ""


# The VMs that run Linux containers on a Mac, how `docker info` / `podman info` shows each, and how to share a
# folder with it (T79). Bind mounts of a folder the VM doesn't share fail ("mounts denied") or show an empty folder.
VMS = {
    "Docker Desktop": "Docker Desktop > Settings > Resources > File sharing: add the folder (or a parent), then "
                      "Apply & restart",
    "OrbStack": "OrbStack shares your whole home folder and /Volumes; move the folder there",
    "colima": "add the folder to `mounts:` in ~/.colima/default/colima.yaml (`colima start --edit`), with "
              "`writable: true`, and restart colima. By default only your home folder is shared (read-only on "
              "older versions)",
    "Rancher Desktop": "Rancher Desktop shares your home folder and /Volumes; add others in "
                       "~/Library/Application Support/rancher-desktop/lima/_config/override.yaml",
    "Podman machine": "recreate the machine with the folder shared: `podman machine init -v <folder>:<folder>` "
                      "(by default only your home folder is shared, plus /private and /Volumes in recent versions)",
}


def vm_of(name: str, info: Mapping[str, Any]) -> str:
    """Which macOS VM a runtime's daemon runs in, from its ``info`` output; "" on Linux or when unknown."""
    if _platform() != "darwin":
        return ""
    if name == "podman":
        return "Podman machine" if (info.get("host") or {}).get("serviceIsRemote") else ""
    os_name = str(info.get("OperatingSystem") or "").lower()
    host = str(info.get("Name") or "").lower()
    if "docker desktop" in os_name or host == "docker-desktop":
        return "Docker Desktop"
    if "orbstack" in os_name or host == "orbstack":
        return "OrbStack"
    if "rancher" in host:
        return "Rancher Desktop"
    if host.startswith("colima") or "colima" in os.environ.get("DOCKER_HOST", ""):
        return "colima"
    return "a Linux VM"


@dataclass(frozen=True)
class ShareCheck:
    """What a probe container saw of a host folder: ``problem`` is "" when the folder is shared, writable and comes
    back owned by you, and ``isolated`` says whether ``--network none`` left the container without a network."""
    problem: str = ""
    isolated: bool | None = None
    seconds: float = 0.0


_shared_ok: set[tuple[str, str]] = set()


def check_share(rt: Runtime, image: str, folder: Path, *, run: Callable[..., Any] = subprocess.run,
                ids: tuple[int, int] | None = None, use_cache: bool = True) -> ShareCheck:
    """Start a throwaway container with ``folder`` mounted the way a session's worktree is, and check that it sees
    a file written on the host, that a file it writes comes back owned by you, and that ``--network none`` leaves
    it with only a loopback interface. On a Mac the container runs in a VM, which shares only some folders (T79).
    Successes are remembered for the process."""
    folder = Path(folder)
    key = (rt.path, str(folder))
    if use_cache and key in _shared_ok:
        return ShareCheck()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return ShareCheck(f"can't create {folder}: {e}")
    tag = uuid.uuid4().hex[:12]
    marker, back = folder / f".workgang-share-{tag}", folder / f".workgang-share-{tag}.back"
    try:
        marker.write_text(tag, encoding="utf-8")
    except OSError as e:
        return ShareCheck(f"can't write in {folder}: {e}")
    script = (f'cat "{marker}"; echo; touch "{back}" && echo wrote=yes || echo wrote=no; '
              'echo ifaces=$(ls /sys/class/net 2>/dev/null)')
    argv = [rt.path, "run", "--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            *user_args(rt, ids), "--mount", Mount(str(folder), str(folder)).arg(), "--entrypoint", "sh", image,
            "-c", script]
    started = time.monotonic()
    try:
        p = run(argv, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return ShareCheck(f"the probe container didn't run: {e}")
    finally:
        seconds = time.monotonic() - started
        marker.unlink(missing_ok=True)
    out = p.stdout or ""
    owner = None
    try:
        if back.exists():
            owner = back.stat().st_uid
    finally:
        back.unlink(missing_ok=True)
    ifaces = next((ln.split("=", 1)[1].split() for ln in out.splitlines() if ln.startswith("ifaces=")), None)
    isolated = None if ifaces is None else set(ifaces) <= {"lo"}
    how = VMS.get(rt.vm, "")
    if p.returncode != 0 and tag not in out:
        err = (p.stderr or out).strip().splitlines()
        return ShareCheck(f"{folder} can't be mounted into a container ({err[-1] if err else f'exit {p.returncode}'})"
                          + (f". {rt.vm}: {how}" if how else ""), isolated, seconds)
    if tag not in out:
        return ShareCheck(f"{folder} looks empty inside the container: {rt.vm or 'the runtime'} doesn't share it"
                          + (f". {how}" if how else ""), isolated, seconds)
    if "wrote=yes" not in out:
        return ShareCheck(f"{folder} is read-only inside the container" + (f". {how}" if how else ""), isolated,
                          seconds)
    want = (ids or _ids() or (None,))[0]
    if want is not None and owner is not None and owner != want:
        return ShareCheck(f"files the container writes in {folder} come back owned by uid {owner}, not you "
                          f"({want})", isolated, seconds)
    _shared_ok.add(key)
    return ShareCheck("", isolated, seconds)


def detect(preference: str = "auto", *, which: Callable[[str], str | None] = shutil.which,
           run: Callable[..., Any] = subprocess.run, use_cache: bool = True) -> tuple[Runtime | None, str]:
    """The container runtime to use, or (None, why not). ``preference`` is auto, docker or podman; auto tries
    Docker, then Podman."""
    if _platform() == "win32":
        return None, WINDOWS_REASON
    key = ("detect", preference)
    now = time.monotonic()
    if use_cache:
        with _lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_S:
            return hit[1]
    names = RUNTIMES if preference == "auto" else (preference,)
    reasons: list[str] = []
    result: tuple[Runtime | None, str] | None = None
    for name in names:
        exe = which(name)
        if not exe:
            reasons.append(f"`{name}` not found on PATH")
            continue
        rt, why = _probe(name, exe, run)
        if rt is not None:
            result = (rt, "")
            break
        reasons.append(why)
    if result is None:
        result = (None, f"{UNAVAILABLE}: no container runtime is reachable ({'; '.join(reasons)}). Install Docker "
                        "or Podman and start it")
    if use_cache:
        with _lock:
            _cache[key] = (now, result)
    return result


def status(settings: Settings, **kw: Any) -> Status:
    """Can the sandboxed profile run here with these settings?"""
    if _platform() == "win32":
        return Status(False, WINDOWS_REASON, image=settings.image)
    if not settings.image:
        return Status(False, f"{UNAVAILABLE}: set security.sandbox.image to an image with your agent CLI installed",
                      image="")
    rt, why = detect(settings.runtime, **kw)
    if rt is None:
        return Status(False, why, image=settings.image)
    return Status(True, "", rt, settings.image)


def image_present(rt: Runtime, image: str, run: Callable[..., Any] = subprocess.run) -> bool:
    try:
        p = run([rt.path, "image", "inspect", image], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0


# ---- the run command ----------------------------------------------------------------------------------------
def _ids() -> tuple[int, int] | None:
    getuid, getgid = getattr(os, "getuid", None), getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        return None
    return getuid(), getgid()


def user_args(rt: Runtime, ids: tuple[int, int] | None = None) -> list[str]:
    """Run as you: files the session writes in the worktree belong to you on the host."""
    if rt.name == "podman" and rt.rootless:
        return ["--userns", "keep-id"]
    if rt.name == "docker" and rt.rootless:
        return []          # the container's root is mapped to your user
    ids = ids if ids is not None else _ids()
    return ["--user", f"{ids[0]}:{ids[1]}"] if ids else []


def git_mounts(worktree: Path, common_dir: Path | None, own: Iterable[Mount] = ()) -> list[Mount]:
    """The shared git directory a worktree points at, read-only (security finding H2): nothing in the container can
    move a ref, write an object or change ``config`` or hooks there. That holds when it lies inside the worktree
    (the primary checkout) too: the read-only mount goes over the worktree's. ``own`` are the mounts of the
    session's own git directory (``gitdir.Shadow.mounts``), which go over it in turn."""
    if common_dir is None:
        return []
    common = str(common_dir)
    return [Mount(common, common, read_only=True), *own]


def _inside(path: str, folder: Path) -> bool:
    p = Path(os.path.realpath(path))
    f = Path(os.path.realpath(folder))
    return p == f or f in p.parents


def mounts_for(settings: Settings, worktree: Path, common_dir: Path | None, own: Iterable[Mount] = ()) -> list[Mount]:
    worktree = Path(worktree)
    out = [Mount(str(worktree), str(worktree))]
    out += git_mounts(worktree, common_dir, own)
    for p in settings.read_paths:
        mount_problem(p)
        q = os.path.expanduser(p)
        out.append(Mount(q, q, read_only=True))
    for p in settings.write_paths:
        mount_problem(p)
        q = os.path.expanduser(p)
        if common_dir is not None and _inside(q, Path(common_dir)):
            raise ValueError(f"security.sandbox.write_paths can't include the repository's git directory or a "
                             f"folder in it ({p}): the session could move main and other tasks' branches (H2)")
        out.append(Mount(q, q))
    for m in out:
        mount_problem(m.source)
    return out


def container_env_names(names: Iterable[str]) -> list[str]:
    """The names passed into the container: the allowed names minus the host-specific ones."""
    return sorted({n for n in names if n and n.upper() not in HOST_ONLY_ENV and "=" not in n})


@dataclass
class Launch:
    """A command ready to run: ``argv`` for the runtime client, ``env`` for that process (the values the container
    receives by name, plus what the client needs to reach its daemon), and the container's ``name`` (for
    ``kill_argv``)."""
    argv: list[str]
    env: dict[str, str]
    name: str
    runtime: Runtime
    shadow: Any = None      # the session's own git directory (``gitdir.Shadow``), which Workgang finishes afterwards

    def kill_argv(self) -> list[str]:
        return [self.runtime.path, "rm", "--force", self.name]


def build(rt: Runtime, settings: Settings, command: list[str], *, worktree: Path, cwd: Path | None = None,
          env: Mapping[str, str] | None = None, common_dir: Path | None = None, task_id: str = "",
          interactive: bool = False, ids: tuple[int, int] | None = None,
          host_env: Mapping[str, str] | None = None, name: str = "", shadow: Any = None) -> Launch:
    """The ``docker run`` / ``podman run`` command that runs ``command`` confined to the worktree.

    ``env`` is the environment the session may see (already filtered by the profile); its names are passed with
    ``--env NAME`` and its values reach the runtime client through the process environment, never on the command
    line. ``host_env`` (default: Workgang's) supplies what the client itself needs (``RUNTIME_ENV``). ``shadow``
    (``gitdir.Shadow``) gives a session in a task worktree its own git directory; without it the container can read
    the repository's git directory but not write to it (gate commands, runs outside the engine)."""
    if not command:
        raise ValueError("no command to run in the sandbox")
    worktree = Path(worktree)
    cwd = Path(cwd) if cwd is not None else worktree
    env = dict(env or {})
    host_env = dict(os.environ if host_env is None else host_env)
    safe_id = "".join(c if c.isalnum() or c in "-_." else "-" for c in task_id) or "session"
    name = name or f"workgang-{safe_id}-{uuid.uuid4().hex[:8]}"
    argv = [rt.path, "run", "--rm", "--init", "--name", name, "--label", f"{LABEL}={task_id}"]
    if interactive:
        argv.append("--interactive")
    argv += ["--network", "none"] if not settings.network else []
    argv += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "4096"]
    argv += user_args(rt, ids)
    argv += ["--tmpfs", f"{HOME_IN_CONTAINER}:rw,exec,mode=1777"]
    own = shadow.mounts() if shadow is not None else ()
    for m in mounts_for(settings, worktree, common_dir, own):
        argv += ["--mount", m.arg()]
    argv += ["--workdir", str(cwd)]
    names = container_env_names(env)
    argv += ["--env", f"HOME={HOME_IN_CONTAINER}"]
    for n in names:
        argv += ["--env", n]
    argv += list(settings.extra_args)
    from ..profiles import check_image
    argv += [check_image(settings.image), *command]   # T120: an image name is never read as an option
    proc_env = {k: v for k, v in host_env.items() if k in RUNTIME_ENV}
    proc_env.update({n: env[n] for n in names})
    return Launch(argv, proc_env, name, rt, shadow)


def kill(launch: Launch, run: Callable[..., Any] = subprocess.run) -> None:
    """Remove the container (killing the runtime client doesn't stop it). Never raises."""
    try:
        run(launch.kill_argv(), capture_output=True, text=True, timeout=30, check=False, env=launch.env)
    except (OSError, subprocess.TimeoutExpired):
        pass


# ---- the profile side -----------------------------------------------------------------------------------------
def settings_of(profile: Any) -> Settings:
    """``Settings`` from a ``profiles.SecurityProfile``."""
    return Settings(image=str(getattr(profile, "sandbox_image", "") or ""),
                    runtime=str(getattr(profile, "sandbox_runtime", "") or "auto"),
                    read_paths=tuple(getattr(profile, "sandbox_read", ()) or ()),
                    write_paths=tuple(getattr(profile, "sandbox_write", ()) or ()),
                    network=bool(getattr(profile, "network", True)))


def settings_from_config(config: Any) -> Settings:
    get = getattr(config, "get", lambda _k, _d=None: None)
    return Settings.from_mapping(get("security.sandbox") or {}, bool(get("security.network", True)))


def wanted(security: Mapping[str, Any] | None) -> bool:
    """Does a ``[security]`` table ask for the sandboxed profile anywhere (profile, kinds or tasks)?"""
    sec = dict(security or {})
    names = [sec.get("profile")]
    for key in ("kinds", "tasks"):
        table = sec.get(key) or {}
        if isinstance(table, Mapping):
            names += list(table.values())
    return "sandboxed" in names
