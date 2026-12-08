"""Targeted between-task clean-slate reset for the iOSWorld simulator apps.

iOSWorld's `appium_agent.py` wipes and relaunches all 26 apps before *every* task (~6.5 min on a hosted runner).
Instead we seed all apps once per shard, remember a content digest of each app's data directories, and after each task
reset + reseed only the apps that actually changed, plus the task's own target apps. The reset itself is iOSWorld's own
(`_wipe_app_data` / `_verify_app_data_clean` / `reseed_apps`), so fidelity matches the stock flow:

* dirty = apps whose data digest differs from the post-seed baseline, apps still running when the task ended, and the
  apps named in the task's `apps` field (aliases resolved, e.g. whatsapp -> quickchat);
* the four workspace-suite apps (clouddocs/clouddrive/cloudsheets/cloudslides) share one device-level app-group
  container, so if any of them (or the group container itself) is dirty the group is wiped and ALL four are reseeded.

All simulator access goes through a `SimOps` object, so the planning logic is unit-testable without a simulator.
`IOSWorldOps` is the real implementation (needs iOSWorld's venv: it imports `appium_agent`).
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

# Task-level app names that differ from the manifest/repo names (mirrors appium_agent._APP_ALIASES).
APP_ALIASES: dict[str, str] = {"letterboxd": "cinephile", "whatsapp": "quickchat", "linkedin": "lockedin"}
# Apps whose data lives in the shared app-group container (appium_agent._SHARED_APP_GROUP_IDS).
GROUP_APPS: tuple[str, ...] = ("clouddocs", "clouddrive", "cloudsheets", "cloudslides")
GROUP_IDS: tuple[str, ...] = ("group.com.iosworld.benchmark.workspacesuite",)
# Directories inside an app's data container that iOSWorld wipes (appium_agent._DATA_DIRS_TO_WIPE).
DATA_DIRS: tuple[str, ...] = (
    "Library/Preferences", "Library/Application Support", "Library/Caches", "Library/Cookies",
    "Library/SplashBoard", "Library/Saved Application State", "Library/WebKit", "Documents", "tmp",
)
_BIG_FILE = 8 * 1024 * 1024
_RUNNING_RE = re.compile(r"UIKitApplication:([A-Za-z0-9_.-]+)\[")


def canonical_app(name: str) -> str:
    n = str(name).strip().lower()
    return APP_ALIASES.get(n, n)


def task_target_apps(task: Mapping[str, Any], manifest_apps: Iterable[str]) -> set[str]:
    """Manifest apps named by a task's `apps` field (a list, or a str repr of one), aliases resolved."""
    raw = task.get("apps") or []
    if isinstance(raw, str):
        raw = [p for p in re.split(r"[\s,\[\]'\"]+", raw) if p]
    known = set(manifest_apps)
    return {a for a in (canonical_app(x) for x in raw) if a in known}


def digest_dirs(root: str | os.PathLike[str] | None, rels: Sequence[str] = DATA_DIRS) -> str:
    """Content digest (+ file count) of the given sub-directories of `root`; '' when root is missing/empty."""
    if not root or not os.path.isdir(root):
        return ""
    h = hashlib.sha1()
    n = 0
    for rel in rels:
        base = os.path.join(root, rel)
        if not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base):
            dns.sort()
            for fn in sorted(fns):
                full = os.path.join(dp, fn)
                try:
                    st = os.lstat(full)
                    h.update(os.path.relpath(full, root).encode())
                    h.update(str(st.st_size).encode())
                    if st.st_size <= _BIG_FILE and not os.path.islink(full):
                        with open(full, "rb") as f:
                            h.update(hashlib.sha1(f.read()).digest())
                    else:
                        h.update(str(st.st_mtime_ns).encode())
                    n += 1
                except OSError:
                    h.update(b"!" + fn.encode())
    return f"{h.hexdigest()}:{n}" if n else ""


def find_group_dirs(sim_data: str | os.PathLike[str] | None, group_ids: Sequence[str] = GROUP_IDS) -> list[str]:
    """Paths of the shared app-group containers (matched by their metadata plist) under a simulator data dir."""
    if not sim_data:
        return []
    base = os.path.join(sim_data, "Containers", "Shared", "AppGroup")
    out: list[str] = []
    if not os.path.isdir(base):
        return out
    for d in sorted(os.listdir(base)):
        full = os.path.join(base, d)
        plist = os.path.join(full, ".com.apple.mobile_container_manager.metadata.plist")
        if not os.path.isfile(plist):
            continue
        try:
            with open(plist, "rb") as f:
                ident = plistlib.load(f).get("MCMMetadataIdentifier", "")
        except Exception:  # noqa: BLE001
            continue
        if ident in group_ids:
            out.append(full)
    return out


def digest_group(group_dirs: Sequence[str]) -> str:
    """Digest of every non-hidden entry in the group container(s) (hidden = container metadata, never wiped)."""
    h = hashlib.sha1()
    n = 0
    for g in group_dirs:
        if not os.path.isdir(g):
            continue
        for entry in sorted(os.listdir(g)):
            if entry.startswith("."):
                continue
            d = digest_dirs(g, [entry]) if os.path.isdir(os.path.join(g, entry)) else ""
            if not d and os.path.isfile(os.path.join(g, entry)):
                try:
                    d = hashlib.sha1(Path(g, entry).read_bytes()).hexdigest() + ":1"
                except OSError:
                    d = "!"
            h.update(entry.encode())
            h.update(d.encode())
            n += 1
    return f"{h.hexdigest()}:{n}" if n else ""


def parse_running_bundle_ids(launchctl_list: str) -> set[str]:
    return set(_RUNNING_RE.findall(launchctl_list or ""))


class SimOps(Protocol):
    """Everything the reset logic needs from the simulator (real: IOSWorldOps; tests: a fake)."""

    def bundle_id(self, app: str) -> str | None: ...
    def data_container(self, app: str) -> str | None: ...
    def group_dirs(self) -> list[str]: ...
    def running_bundle_ids(self) -> set[str]: ...
    def terminate_many(self, apps: Sequence[str]) -> None: ...
    def wipe_group(self) -> None: ...
    def wipe_app(self, app: str) -> None: ...  # must raise if the data cannot be fully removed
    def reseed(self, apps: Sequence[str]) -> None: ...  # must raise if an app produced no seed data


@dataclass
class ResetState:
    """Post-seed baseline: per-app data digests and the shared group-container digest."""

    digests: dict[str, str] = field(default_factory=dict)
    group_digest: str = ""
    containers: dict[str, str] = field(default_factory=dict)  # app -> data-container path (simctl is ~2 s per call)

    def to_json(self) -> str:
        return json.dumps({"digests": self.digests, "group_digest": self.group_digest,
                           "containers": self.containers}, indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "ResetState":
        d = json.loads(text)
        return cls(digests=dict(d.get("digests", {})), group_digest=str(d.get("group_digest", "")),
                   containers=dict(d.get("containers", {})))


def _group_in(apps: Iterable[str], manifest_apps: Iterable[str]) -> list[str]:
    known = set(manifest_apps)
    return [a for a in GROUP_APPS if a in known]


def plan_reset(manifest_apps: Sequence[str], *, dirty: Iterable[str], targets: Iterable[str],
               running: Iterable[str], group_dirty: bool) -> tuple[list[str], bool]:
    """(apps to reset+reseed in manifest order, wipe_group?). Any group app involved => whole group."""
    known = list(manifest_apps)
    chosen = (set(dirty) | set(targets) | set(running)) & set(known)
    wipe_group = group_dirty or bool(chosen & set(GROUP_APPS))
    if wipe_group:
        chosen |= set(_group_in(chosen, known))
    return [a for a in known if a in chosen], wipe_group


def snapshot(ops: SimOps, apps: Sequence[str], state: ResetState | None = None) -> ResetState:
    """Digest the given apps (and the group container) into `state` (new if None)."""
    state = state or ResetState()
    for a in apps:
        state.digests[a] = digest_dirs(ops.data_container(a))
    state.group_digest = digest_group(ops.group_dirs())
    return state


def _reset(ops: SimOps, apps: Sequence[str], wipe_group: bool,
           log: Callable[[str], None] = lambda m: print(m, flush=True)) -> None:
    t = time.time()
    ops.terminate_many(apps)
    log(f"[reset] terminated {len(apps)} app(s) in {time.time() - t:.1f}s")
    t = time.time()
    if wipe_group:
        ops.wipe_group()
    for a in apps:
        ops.wipe_app(a)
    log(f"[reset] wiped {len(apps)} app(s){' + group container' if wipe_group else ''} in {time.time() - t:.1f}s")
    t = time.time()
    ops.reseed(apps)
    log(f"[reset] reseeded {len(apps)} app(s) in {time.time() - t:.1f}s")


def seed_all(ops: SimOps, manifest_apps: Sequence[str]) -> ResetState:
    """Shard start: wipe + reseed every app once, then record the baseline."""
    apps = list(manifest_apps)
    _reset(ops, apps, wipe_group=True)
    return snapshot(ops, apps)


def reset_after_task(ops: SimOps, state: ResetState, manifest_apps: Sequence[str], task: Mapping[str, Any], *,
                     settle: float = 1.0, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """After a task: stop running apps, find what changed, reset+reseed just that, refresh the baseline.

    Mutates `state` in place and returns a report (dirty / targets / running / reset / wipe_group)."""
    apps = list(manifest_apps)
    bid_to_app = {b: a for a in apps if (b := ops.bundle_id(a))}
    running = {bid_to_app[b] for b in ops.running_bundle_ids() if b in bid_to_app}
    if running:
        ops.terminate_many(sorted(running))
    if settle > 0:
        sleep(settle)  # let terminated apps flush SwiftData / UserDefaults before we digest
    dirty = sorted(a for a in apps if digest_dirs(ops.data_container(a)) != state.digests.get(a))
    group_dirty = digest_group(ops.group_dirs()) != state.group_digest
    targets = task_target_apps(task, apps)
    to_reset, wipe_group = plan_reset(apps, dirty=dirty, targets=targets, running=running, group_dirty=group_dirty)
    if to_reset or wipe_group:
        _reset(ops, to_reset, wipe_group)
        snapshot(ops, to_reset, state)
    return {"dirty": dirty, "group_dirty": group_dirty, "targets": sorted(targets), "running": sorted(running),
            "reset": to_reset, "wipe_group": wipe_group}


# --------------------------------------------------------------------------------------------------
# Real simulator implementation (needs iOSWorld's venv: imports appium_agent)
# --------------------------------------------------------------------------------------------------


class IOSWorldOps:
    def __init__(self, iosworld_root: str, udid: str, manifest: Mapping[str, Mapping[str, str]], *,
                 batch_size: int = 5, parallel: bool = True, workers: int = 3,
                 containers: Mapping[str, str] | None = None) -> None:
        import importlib
        import subprocess
        import sys

        scripts = str(Path(iosworld_root).resolve() / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        self._agent = importlib.import_module("appium_agent")
        self._sp = subprocess
        self.udid = udid
        self.manifest = dict(manifest)
        self.batch_size = max(1, batch_size)
        self.workers = max(1, workers)
        self.containers: dict[str, str] = dict(containers or {})
        # iOSWorld's wipe/verify helpers look the container up with a ~2 s `simctl get_app_container` each time;
        # serve them from our cache instead (container paths are stable while the app stays installed).
        by_bid = {self.bundle_id(a): a for a in self.manifest if self.bundle_id(a)}
        real = self._agent._get_app_data_container

        def cached(udid_: str, bundle_id: str):
            app = by_bid.get(bundle_id)
            path = self.containers.get(app) if app else None
            if path and os.path.isdir(path):
                return path
            path = real(udid_, bundle_id)
            if app and path:
                self.containers[app] = path
            return path

        self._agent._get_app_data_container = cached
        if parallel:
            os.environ.setdefault("PARALLEL_RESEED_APPS", "1")  # read by appium_agent.reseed_apps

    def bundle_id(self, app: str) -> str | None:
        return (self.manifest.get(app) or {}).get("bundle_id") or None

    def data_container(self, app: str) -> str | None:
        bid = self.bundle_id(app)
        if not bid:
            return None
        return self._agent._get_app_data_container(self.udid, bid)  # cached wrapper installed in __init__

    def prefetch_containers(self, apps: Sequence[str]) -> None:
        """Resolve every app's container concurrently (one slow simctl call each)."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(self.workers * 3) as pool:
            list(pool.map(self.data_container, [a for a in apps if a not in self.containers]))

    def group_dirs(self) -> list[str]:
        return find_group_dirs(self._agent._get_sim_data_dir(self.udid))

    def running_bundle_ids(self) -> set[str]:
        p = self._sp.run(["xcrun", "simctl", "spawn", self.udid, "launchctl", "list"], capture_output=True,
                         text=True, timeout=60, check=False)
        if p.returncode != 0:  # cannot tell what is running: treat every app as running (conservative)
            return {b for a in self.manifest if (b := self.bundle_id(a))}
        return parse_running_bundle_ids(p.stdout)

    def _terminate(self, app: str) -> None:
        bid = self.bundle_id(app)
        if bid:
            self._sp.run(["xcrun", "simctl", "terminate", self.udid, bid], capture_output=True, check=False,
                         timeout=60)

    def terminate_many(self, apps: Sequence[str]) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(self.workers * 3) as pool:
            list(pool.map(self._terminate, list(apps)))

    def wipe_group(self) -> None:
        self._agent._wipe_shared_group_containers(self.udid)

    def wipe_app(self, app: str) -> None:
        bid = self.bundle_id(app)
        if not bid:
            return
        for attempt in range(3):
            self._agent._wipe_app_data(self.udid, bid)
            if self._agent._verify_app_data_clean(self.udid, bid):
                return
            time.sleep(0.5)
        raise RuntimeError(f"could not wipe data for {app} ({bid}) after 3 attempts")

    def reseed(self, apps: Sequence[str]) -> None:
        from concurrent.futures import ThreadPoolExecutor

        apps = list(apps)
        batches = [apps[i:i + self.batch_size] for i in range(0, len(apps), self.batch_size)]
        # Batches seed concurrently (each is iOSWorld's own reseed_apps: launch -> wait -> terminate -> verify).
        with ThreadPoolExecutor(self.workers) as pool:
            for _ in pool.map(lambda b: self._agent.reseed_apps(self.udid, b, self.manifest), batches):
                pass
