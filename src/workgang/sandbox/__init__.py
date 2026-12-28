"""The ``sandboxed`` security profile (T33 decision, T36): agent processes run in an OCI container.

Docker or rootless Podman on Linux and macOS. Native Windows reports "sandboxed profile unavailable" (T33 Q8, Q9);
``restricted`` and ``trusted-local`` work there as usual. What the container gets:

* the task worktree, read-write, at the same path as on the host (so paths in output and git's own files match);
* the repository's shared git directory, **read-only** (security finding H2, T118), and, for a session in a task
  worktree, a git directory of its own (``sandbox.gitdir``) mounted over the worktree's entry in it: the session
  commits there, and Workgang takes its branch from it afterwards, so it can't move ``main``, other tasks' branches
  or rollback tags, or change objects, ``config`` or hooks in the repository;
* the paths in ``security.sandbox.read_paths`` (read-only) and ``security.sandbox.write_paths`` (read-write), never
  a runtime's socket or a folder that holds one, your home folder or one of its parents (symlinks resolved, case
  ignored: :func:`mount_problem`, finding M4);
* a private ``/tmp`` (tmpfs), also used as ``HOME``;
* no network (``--network none``) when ``security.network = false``; the runtime's default network otherwise;
* only the environment variables the restricted profile passes (minus the host-specific ones such as ``PATH`` and
  ``HOME``), the agent's auth variable and ``security.env``, passed by name so no value appears on a command line;
* your user id (Docker: ``--user uid:gid``; rootless Podman: ``--userns keep-id``; rootless Docker: the container's
  root, which is you), no capabilities, ``no-new-privileges``;
* limits (security finding L3, T127): at most ``security.sandbox.memory`` of memory and ``cpus`` CPUs, 4096
  processes, and a read-only root filesystem (``read_only``) with private tmpfs mounts at ``/tmp`` and ``/var/tmp``.

Nothing here runs a subprocess at import time, so the module imports on every OS. ``detect`` and ``status`` cache
their answer for a few minutes: the task page asks on every request.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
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
# Resource limits and the read-only root (security finding L3, T127): defaults for ``[security.sandbox]`` memory,
# cpus and read_only. ``memory = ""`` or ``cpus = 0`` turns that limit off; ``cpus`` is capped at what the runtime
# reports, because Docker refuses a value above the CPUs its daemon has.
DEFAULT_MEMORY = "4g"
DEFAULT_CPUS = 2.0
DEFAULT_READ_ONLY = True
PIDS_LIMIT = 4096
# Writable scratch space when the root filesystem is read-only: /tmp is also HOME (agent caches, config, npm and pip
# caches); /var/tmp is where some tools keep larger temporary files. Both are private and vanish with the container.
SCRATCH_TMPFS = ("/var/tmp",)
MEMORY_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?[bkmgBKMG]?")


@dataclass(frozen=True)
class Runtime:
    name: str               # "docker" | "podman"
    path: str               # the executable
    rootless: bool = False  # rootless Docker or Podman: the container's root is the host user
    version: str = ""
    cpus: int = 0           # CPUs the runtime's daemon (or VM) has; 0 when unknown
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
    memory: str = DEFAULT_MEMORY              # --memory; "" for no limit
    cpus: float = DEFAULT_CPUS                # --cpus; 0 for no limit
    read_only: bool = DEFAULT_READ_ONLY       # --read-only root filesystem, with tmpfs scratch space
    extra_args: tuple[str, ...] = field(default_factory=tuple)   # not configurable: tests and future use

    @classmethod
    def from_mapping(cls, sandbox: Mapping[str, Any] | None, network: bool = True) -> "Settings":
        s = dict(sandbox or {})
        memory, cpus, read_only = limits_of(s)
        return cls(image=str(s.get("image") or ""), runtime=str(s.get("runtime") or "auto"),
                   read_paths=tuple(str(p) for p in s.get("read_paths") or ()),
                   write_paths=tuple(str(p) for p in s.get("write_paths") or ()), network=bool(network),
                   memory=memory, cpus=cpus, read_only=read_only)


def limits_of(sandbox: Mapping[str, Any] | None) -> tuple[str, float, bool]:
    """(memory, cpus, read_only) from a ``[security.sandbox]`` table, with the defaults for what it leaves out."""
    s = dict(sandbox or {})
    memory = s.get("memory", DEFAULT_MEMORY)
    cpus = s.get("cpus", DEFAULT_CPUS)
    read_only = s.get("read_only", DEFAULT_READ_ONLY)
    return (str(memory if memory is not None else "").strip(),
            float(cpus) if isinstance(cpus, (int, float)) and not isinstance(cpus, bool) else DEFAULT_CPUS,
            bool(read_only))


def validate(sandbox: Any) -> None:
    """Shape of ``[security.sandbox]``; raises ValueError."""
    if sandbox is None:
        return
    if not isinstance(sandbox, Mapping):
        raise ValueError("security.sandbox must be a table, e.g. [security.sandbox] image = \"my-agent:latest\"")
    known = {"image", "runtime", "read_paths", "write_paths", "memory", "cpus", "read_only"}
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
    memory = sandbox.get("memory", DEFAULT_MEMORY)
    if not isinstance(memory, str) or (memory.strip() and not MEMORY_RE.fullmatch(memory.strip())):
        raise ValueError(f"security.sandbox.memory = {memory!r}: use an amount such as \"4g\" or \"512m\", or \"\" "
                         "for no limit")
    cpus = sandbox.get("cpus", DEFAULT_CPUS)
    if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or cpus < 0:
        raise ValueError(f"security.sandbox.cpus = {cpus!r}: use a number of CPUs such as 2 or 1.5, or 0 for no limit")
    if not isinstance(sandbox.get("read_only", DEFAULT_READ_ONLY), bool):
        raise ValueError("security.sandbox.read_only must be true or false")


# A container image reference by the grammar Docker and Podman share (distribution/reference): an optional registry
# (host, optional port), lower-case path components, an optional tag and an optional digest (T125, finding M4).
_DOMAIN = r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::[0-9]+)?/)"
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
REFERENCE_RE = re.compile(rf"(?P<name>{_DOMAIN}?{_COMPONENT}(?:/{_COMPONENT})*)"
                          r"(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?"
                          r"(?:@(?P<digest>[A-Za-z][A-Za-z0-9]*(?:[-_+.][A-Za-z][A-Za-z0-9]*)*:[0-9a-fA-F]{32,}))?")


def image_problem(image: str) -> str:
    """Why ``image`` isn't a container image reference ("" when it is): checked by ``profiles.check_image`` after its
    own checks, so a value the runtime would read differently (an option, two words, a bad digest) never reaches
    it."""
    m = REFERENCE_RE.fullmatch(image)
    if m is None:
        return ("is not an image reference such as \"ghcr.io/acme/dev:1.2\": [registry[:port]/]name[:tag][@digest], "
                "the name in lower case")
    if len(m.group("name")) > 255:
        return "has a name longer than 255 characters"
    return ""


def _norm(path: str) -> str:
    """A path as the mount checks compare it: forward slashes, no trailing slash, case-folded. Case-folded
    everywhere, not only on macOS's case-insensitive APFS (``Docker.SOCK`` is ``docker.sock`` there): refusing
    a path that differs only in case on Linux too costs nothing (finding M4)."""
    p = path.replace("\\", "/").rstrip("/") or "/"
    return p.casefold()


def _forms(path: str) -> set[str]:
    """The path as written and with every symlink resolved (a symlink to a socket, or ``/var`` that is
    ``/private/var`` on macOS)."""
    out = {_norm(path)}
    try:
        out.add(_norm(os.path.realpath(path)))
    except (OSError, ValueError):
        pass
    return out


def _within(path: str, folder: str) -> bool:
    return path == folder or folder == "/" or path.startswith(folder + "/")


def runtime_paths(environ: Mapping[str, str] | None = None) -> list[str]:
    """Where container runtimes keep their control sockets (finding M4): the system run directories, your runtime
    directory, Docker Desktop's, Colima's, Rancher Desktop's, OrbStack's and Lima's folders under your home,
    Podman's storage and machine folders, and the socket ``DOCKER_HOST``/``CONTAINER_HOST`` name. A mount may not
    be one of these, lie inside one or contain one."""
    env = os.environ if environ is None else environ
    home = os.path.expanduser("~")
    uid = getattr(os, "getuid", lambda: None)()
    out = ["/var/run", "/run", "/private/var/run"]
    if uid is not None:
        out += [f"/run/user/{uid}", f"/tmp/podman-run-{uid}", f"/tmp/storage-run-{uid}"]
    if env.get("XDG_RUNTIME_DIR"):
        out.append(env["XDG_RUNTIME_DIR"])
    if home and home not in ("~", "/"):
        out += [os.path.join(home, *sub.split("/")) for sub in (
            ".docker", ".colima", ".rd", ".orbstack", ".lima", ".local/share/containers", ".config/containers",
            "Library/Containers/com.docker.docker", "Library/Group Containers/group.com.docker")]
    for var in ("DOCKER_HOST", "CONTAINER_HOST"):
        value = env.get(var) or ""
        if value.startswith("unix://"):
            out.append(value[len("unix://"):])
    return out


# T125: folders a sandbox never mounts, nor anything inside them (compared lower-case, as _forms gives them)
SYSTEM_DIRS = ("/etc", "/proc", "/sys", "/dev", "/boot", "/private/etc")
HOMES_DIRS = ("/home", "/users")


def mount_problem(path: str, environ: Mapping[str, str] | None = None) -> None:
    """Raise ValueError for a path that can't be mounted safely (findings M4 and H2): not absolute; the whole
    filesystem; your home folder or a folder that holds it; a container runtime's socket, a folder that holds one
    or a folder inside a runtime's own; a Unix socket of any name. Symlinks are resolved and case is ignored."""
    expanded = os.path.expanduser(path)
    if not (expanded.startswith("/") or Path(expanded).is_absolute()):
        raise ValueError(f"sandbox mounts need absolute paths: {path!r}")
    if any(c in expanded for c in ",\n\r\0"):
        raise ValueError(f"sandbox mount paths can't contain commas or line breaks: {path!r}")
    forms = _forms(expanded)
    if "/" in forms:
        raise ValueError("the sandbox can't mount the whole filesystem (/)")
    socket_err = f"mounting a container runtime socket ({path}) would let the session leave the sandbox"
    if any(f.endswith(FORBIDDEN_SUFFIXES) for f in forms):
        raise ValueError(socket_err)
    try:
        mode = os.stat(expanded).st_mode          # follows symlinks
    except (OSError, ValueError):
        mode = 0
    if stat.S_ISSOCK(mode):                       # a socket by any name: a read-only mount still connects
        raise ValueError(f"the sandbox can't mount a Unix socket ({path}): a read-only mount still connects")
    for sysdir in SYSTEM_DIRS:                    # the host's own configuration, kernel and devices
        if any(_within(f, sysdir) for f in forms):
            raise ValueError(f"the sandbox can't mount the host's system folder {sysdir} ({path})")
    if any(f in HOMES_DIRS for f in forms):       # every user's home folder at once
        raise ValueError(f"the sandbox can't mount the folder that holds every home folder ({path})")
    home = os.path.expanduser("~")
    if home and home != "~":
        hforms = _forms(home)
        if any(_within(h, f) for f in forms for h in hforms):
            raise ValueError(f"the sandbox can't mount your home folder or a folder that holds it ({path}): it holds "
                             "your credentials and, with Docker Desktop, the runtime's socket; mount the folders "
                             "you need inside it instead")
    for root in runtime_paths(environ):
        rforms = _forms(root)
        if any(_within(f, r) or _within(r, f) for f in forms for r in rforms):
            raise ValueError(f"{socket_err}: {path} is, holds or lies inside {root}, where a container runtime "
                             "keeps its socket")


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
        return Runtime(name, exe, "rootless" in sec, str(info.get("ServerVersion") or ""),
                       vm=vm_of(name, info), cpus=_count(info.get("NCPU"))), ""
    host = info.get("host") or {}
    rootless = bool(((host.get("security") or {}).get("rootless")))
    version = str((info.get("version") or {}).get("Version") or "")
    return Runtime(name, exe, rootless, version, vm=vm_of(name, info), cpus=_count(host.get("cpus"))), ""


def _count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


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


def limit_args(rt: Runtime, settings: Settings) -> list[str]:
    """Resource limits and the read-only root (security finding L3, T127). A session that runs away (a fork bomb, a
    test that eats memory) is stopped by the runtime instead of taking your machine down with it, and it can't
    write anywhere but its mounts and the scratch tmpfs (``/tmp``, also ``HOME``, and ``/var/tmp``)."""
    out = ["--pids-limit", str(PIDS_LIMIT)]
    if settings.memory:
        out += ["--memory", settings.memory]
    cpus = settings.cpus
    if cpus and rt.cpus:
        cpus = min(cpus, float(rt.cpus))     # Docker refuses --cpus above what its daemon has
    if cpus and cpus > 0:
        out += ["--cpus", f"{cpus:g}"]
    if settings.read_only:
        out.append("--read-only")
        for path in SCRATCH_TMPFS:
            out += ["--tmpfs", f"{path}:rw,exec,mode=1777"]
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
    argv += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    argv += limit_args(rt, settings)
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
    # T120/T125: the image is checked again here, and ``--`` ends the runtime's options, so nothing after it (the
    # image, the command) is read as one
    argv += ["--", check_image(settings.image), *command]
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
                    network=bool(getattr(profile, "network", True)),
                    memory=str(getattr(profile, "sandbox_memory", DEFAULT_MEMORY)),
                    cpus=float(getattr(profile, "sandbox_cpus", DEFAULT_CPUS)),
                    read_only=bool(getattr(profile, "sandbox_read_only", DEFAULT_READ_ONLY)))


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
