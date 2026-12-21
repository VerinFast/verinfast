"""Getting the findings engine onto the machine, so nobody has to.

Opengrep is a binary, not a PyPI package, so ``pip install verinfast`` cannot
bring it along. Asking every operator to run an install script first meant
that, in practice, most scans shipped no findings at all. This module closes
that gap (dependency review action item 19): when the engine is not on
``PATH``, the agent fetches a **pinned** Opengrep release itself.

## Why 1.30.0 and not 2.x

The shipped ruleset was validated against the 1.x line, and 2.x refuses one
of its rules outright: ``generic/jsp-likely-xss.yaml`` is a ``join`` rule,
which 2.1.0 rejects as ``InvalidRuleSchemaError: missing languages`` and
exits 4 — so a 2.x scan never produces a findings artifact at all. 1.30.0,
the last 1.x release, loads all 157 rules with no errors. Moving to 2.x is a
ruleset change first (``scripts/sync_rules.py``), then a pin bump here.

## What makes the download safe to run

- **One version, pinned here.** :data:`OPENGREP_VERSION` never floats to
  "latest", so a scan is reproducible and a compromised future release is
  not picked up silently (`S18`).
- **One SHA-256 per asset, pinned here.** The bytes are hashed while they
  stream and compared with :data:`ASSETS` before anything is made
  executable, and a cached engine is re-hashed before every use. A
  mismatch, a short read or an oversized body leaves nothing behind. Trust
  is anchored in this reviewed file, not in whatever the network returns;
  ``scripts/check_opengrep_pins.py`` re-checks the pins against GitHub's own
  published digests.
- **Only from the project's GitHub releases**, over HTTPS. Redirects are
  followed because GitHub serves release bodies from its asset CDN; the
  hash is what is trusted, not the hop.
- **Atomic.** The body lands in a temporary directory beside its destination
  and is renamed into place only once verified and run once, so two scans
  racing to install — or one killed halfway — never leave a half-written
  engine that a later scan would run.

## Where it goes

``config.cache_dir`` when set, otherwise the scan's own ``work_dir`` — the
same rule ``stats`` follows, and for the same reason: nothing here defaults
to ``~`` (`L7`, `S15`). An install under a ``work_dir`` the scan created is
deleted with the scan, so a caller that scans more than once should set
``cache_dir``. A ``work_dir`` the caller supplied is the caller's: it is
never removed, and an engine installed in it stays there with it.

Old versions and the staging directories of installs that were killed
halfway are swept from the cache before a new download starts, so a
long-lived ``cache_dir`` does not grow with every upgrade.

``code.install_engine = False`` turns the download off, for air-gapped or
locked-down installs that ship the binary themselves. A missing engine is
then the same FAILED result it always was (`F18`).
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from verinfast2.core.context import ScanContext
from verinfast2.scanners.ruleset import ENGINE, engine_env

#: The Opengrep release the agent installs. Bump together with every entry
#: in :data:`ASSETS`, and run ``scripts/check_opengrep_pins.py``.
OPENGREP_VERSION: Final = "v1.30.0"

RELEASE_URL: Final = (
    "https://github.com/opengrep/opengrep/releases/download/{version}/{asset}"
)


@dataclass(frozen=True)
class EngineAsset:
    """One platform's release asset.

    Attributes:
        name: the asset's file name on the release.
        sha256: hex digest of the asset.
        size: exact byte count. A body that runs past it is refused before
            it can fill the disk.
        executable: what the installed file is called.
    """

    name: str
    sha256: str
    size: int
    executable: str = ENGINE


#: ``(system, machine)`` → asset, for :data:`OPENGREP_VERSION`. Linux has a
#: glibc build (``linux``) and a musl one (``linux-musl``, e.g. Alpine).
ASSETS: Final[dict[tuple[str, str], EngineAsset]] = {
    ("linux", "x86_64"): EngineAsset(
        "opengrep_manylinux_x86",
        "35779bdd72e92129c8df2a77f0c55e8c08356801ea92591ef32108d6b28d564c",
        46_516_392,
    ),
    ("linux", "aarch64"): EngineAsset(
        "opengrep_manylinux_aarch64",
        "a5d5a4a58ba5d46ff51e921663da1c2bba38f4b03987f4aeec87f16c6ad3ecae",
        47_982_360,
    ),
    ("linux-musl", "x86_64"): EngineAsset(
        "opengrep_musllinux_x86",
        "ee21fa70714531e1eccbcb50993a871e198fb0f4ade254ef7636c433304fe4bd",
        48_609_096,
    ),
    ("linux-musl", "aarch64"): EngineAsset(
        "opengrep_musllinux_aarch64",
        "937d0f35fc05af8877f5f34e04465f2466a8da3c33c2a0d510b8a896383354ef",
        49_809_144,
    ),
    ("darwin", "x86_64"): EngineAsset(
        "opengrep_osx_x86",
        "650772a849a2986880982b7dea0371f96a75d354de95f94e8c1a2e6f8f6262d1",
        48_384_448,
    ),
    ("darwin", "arm64"): EngineAsset(
        "opengrep_osx_arm64",
        "0f5bc3dec09d995c61331a4017b856ede508f90d95b018d95f1dc6166be89fdd",
        47_364_272,
    ),
    ("windows", "x86_64"): EngineAsset(
        "opengrep_windows_x86.exe",
        "b5cf4f8fe9f44e030aab2d579d96bd395c139db1f1ba66633676ff4d5ebc7c39",
        53_652_992,
        executable=f"{ENGINE}.exe",
    ),
}

_MACHINE_ALIASES: Final = {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64"}

#: Written next to an installed engine once it has been verified. A cached
#: install without it is treated as absent.
MARKER: Final = ".verified-sha256"

_CHUNK: Final = 1 << 20

#: A staging directory older than this belongs to an install that died; one
#: younger may be a scan installing right now, and is left alone.
STALE_STAGING_SECONDS: Final = 3600.0

#: Upper bounds for one connect / one read. Each is further capped by what
#: is left of ``engine_download_timeout_seconds``.
_CONNECT_TIMEOUT: Final = 30.0
_READ_TIMEOUT: Final = 60.0


class EngineInstallError(Exception):
    """The engine could not be installed. The message says why, for a human."""


def platform_key(
    system: str | None = None, machine: str | None = None, libc: str | None = None
) -> tuple[str, str]:
    """Normalise ``platform.system()`` / ``machine()`` / ``libc_ver()`` to an
    :data:`ASSETS` key.

    Linux without glibc gets the musl build: ``platform.libc_ver()`` reports
    ``glibc`` on glibc systems and nothing on musl ones. Windows on ARM gets
    the x86-64 build, which runs under emulation — there is no native one,
    and Opengrep's own installer makes the same choice.
    """
    sys_name = (system or platform.system()).lower()
    arch = (machine or platform.machine()).lower()
    arch = _MACHINE_ALIASES.get(arch, arch)
    if sys_name == "linux":
        c_lib = platform.libc_ver()[0] if libc is None else libc
        if c_lib != "glibc":
            sys_name = "linux-musl"
    elif sys_name == "darwin" and arch == "aarch64":
        arch = "arm64"
    elif sys_name == "windows" and arch == "aarch64":
        arch = "x86_64"
    return sys_name, arch


def asset_for(key: tuple[str, str]) -> EngineAsset:
    try:
        return ASSETS[key]
    except KeyError:
        raise EngineInstallError(
            f"Opengrep {OPENGREP_VERSION} has no build for {key[0]}/{key[1]}; "
            f"install `{ENGINE}` yourself and put it on PATH"
        ) from None


def install_root(ctx: ScanContext) -> Path:
    """Where installed engines live. See the module docstring."""
    base = ctx.config.cache_dir or ctx.work_dir
    # Absolute, because the engine is launched with ``cwd`` set to the
    # target: a relative path would be looked up inside the repository.
    return Path(os.path.abspath(base)) / "engines" / ENGINE / OPENGREP_VERSION


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cached_engine(root: Path, asset: EngineAsset) -> Path | None:
    """A previously verified install, or None.

    Re-hashed on every use — a fraction of a second — so a truncated or
    swapped binary is never run. Anything wrong with the cache — an
    unreadable or garbled marker, an unreadable binary, one that has lost
    its execute bit — is a miss, so the caller downloads a fresh copy
    instead of failing the scan.
    """
    home = root / asset.name
    exe = home / asset.executable
    marker = home / MARKER
    try:
        if not exe.is_file() or not marker.is_file():
            return None
        if marker.read_text(encoding="ascii").strip() != asset.sha256:
            return None
        if os.name != "nt" and not os.access(exe, os.X_OK):
            return None
        if _sha256_file(exe) != asset.sha256:
            return None
    except (OSError, ValueError):
        # ValueError covers UnicodeDecodeError from a marker that is not
        # ASCII.
        return None
    return exe


def _download(
    client: httpx.Client, url: str, dest: Path, asset: EngineAsset, deadline: float
) -> None:
    """Stream *url* into *dest*, enforcing size, digest and deadline.

    The deadline bounds the whole download, not just the gaps between
    chunks: no single connect or read may wait past what is left of it,
    and it is checked after every read from the network (unbuffered, so a
    server that drips bytes cannot hide behind a large chunk size).
    """
    digest = hashlib.sha256()
    received = 0
    left = deadline - time.monotonic()
    if left <= 0:
        raise EngineInstallError(f"downloading {asset.name} timed out")
    timeout = httpx.Timeout(
        min(_READ_TIMEOUT, left), connect=min(_CONNECT_TIMEOUT, left)
    )
    try:
        with client.stream("GET", url, timeout=timeout) as response:
            if response.status_code != 200:
                raise EngineInstallError(
                    f"downloading {url} failed: HTTP {response.status_code}"
                )
            with dest.open("wb") as fh:
                for chunk in response.iter_bytes():
                    received += len(chunk)
                    if received > asset.size:
                        raise EngineInstallError(
                            f"{asset.name} is larger than the pinned "
                            f"{asset.size} bytes; refusing it"
                        )
                    if time.monotonic() > deadline:
                        raise EngineInstallError(f"downloading {asset.name} timed out")
                    digest.update(chunk)
                    fh.write(chunk)
    except httpx.TimeoutException as exc:
        raise EngineInstallError(f"downloading {asset.name} timed out") from exc
    except httpx.HTTPError as exc:
        raise EngineInstallError(f"downloading {url} failed: {exc}") from exc
    if received != asset.size:
        raise EngineInstallError(
            f"{asset.name} was {received} bytes, expected {asset.size}; the download "
            "was cut short or the release changed"
        )
    if digest.hexdigest() != asset.sha256:
        raise EngineInstallError(
            f"{asset.name} does not match its pinned SHA-256; refusing to run it"
        )


def _smoke_test(exe: Path, timeout: float) -> None:
    """Run ``--version`` once, so a binary that cannot start on this machine
    fails here with a reason instead of mid-scan."""
    try:
        done = subprocess.run(
            [str(exe), "--version"],
            cwd=exe.parent,
            env=engine_env(),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EngineInstallError(f"the installed {ENGINE} does not run: {exc}") from exc
    if done.returncode != 0:
        raise EngineInstallError(
            f"the installed {ENGINE} exited {done.returncode} on --version: "
            f"{done.stderr.strip()[:300]}"
        )


SmokeTest = Callable[[Path, float], None]


def _sweep(root: Path, asset: EngineAsset) -> None:
    """Remove other versions' installs and abandoned staging directories.

    Best effort: a cache that cannot be tidied must not stop the install.
    Only names this module creates are touched — ``v*`` version
    directories beside *root*, and ``.<asset>-*`` staging directories
    inside it that are older than :data:`STALE_STAGING_SECONDS`.
    """
    try:
        for sibling in root.parent.iterdir():
            if sibling.name != root.name and sibling.name.startswith("v"):
                _remove(sibling)
        cutoff = time.time() - STALE_STAGING_SECONDS
        for entry in root.iterdir():
            if entry.name.startswith(f".{asset.name}-"):
                if entry.lstat().st_mtime < cutoff:
                    _remove(entry)
    except OSError:
        pass


def _remove(path: Path) -> None:
    """Delete whatever is at *path* — directory, file or symlink."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _place(staged: Path, root: Path, asset: EngineAsset) -> Path:
    """Move a verified install into place, or use one a racing scan put there."""
    final = root / asset.name
    try:
        os.replace(staged, final)
    except OSError:
        # Something is already there: another scan's finished install (use
        # it), or a broken leftover that failed verification (clear it and
        # put this verified one in its place).
        if cached_engine(root, asset) is None:
            _remove(final)
            try:
                os.replace(staged, final)
            except OSError:
                # A racing scan repaired it between our remove and our
                # rename. Its install is as good as ours if it verifies,
                # which the check below decides.
                pass
    installed = cached_engine(root, asset)
    if installed is None:
        raise EngineInstallError(f"could not install {ENGINE} into {root}")
    return installed


def install_engine(
    ctx: ScanContext,
    *,
    key: tuple[str, str] | None = None,
    client: httpx.Client | None = None,
    smoke_test: SmokeTest = _smoke_test,
) -> Path:
    """Return a verified engine for this platform, downloading it if needed.

    Raises:
        EngineInstallError: no build for this platform, the download failed
            or did not verify, or the result does not run.
    """
    asset = asset_for(key or platform_key())
    root = install_root(ctx)
    cached = cached_engine(root, asset)
    if cached is not None:
        return cached

    url = RELEASE_URL.format(version=OPENGREP_VERSION, asset=asset.name)
    ctx.log.info("installing %s %s from %s", ENGINE, OPENGREP_VERSION, url)
    ctx.progress(f"Installing {ENGINE} {OPENGREP_VERSION} (one-time download)", None)

    try:
        root.mkdir(parents=True, exist_ok=True)
        _sweep(root, asset)
        staging = Path(tempfile.mkdtemp(prefix=f".{asset.name}-", dir=root))
    except OSError as exc:
        raise EngineInstallError(f"could not create {root}: {exc}") from exc
    owns_client = client is None
    http = client or httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(_READ_TIMEOUT, connect=_CONNECT_TIMEOUT),
    )
    try:
        staged = staging / "engine"
        staged.mkdir()
        exe = staged / asset.executable
        deadline = time.monotonic() + ctx.config.engine_download_timeout_seconds
        _download(http, url, exe, asset, deadline)
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        smoke_test(exe, ctx.config.subprocess_timeout_seconds)
        (staged / MARKER).write_text(asset.sha256 + "\n", encoding="ascii")
        return _place(staged, root, asset)
    except OSError as exc:
        # A full disk or an unwritable cache must come back as a reason, not
        # an exception that takes the other artifacts with it (`F19`).
        raise EngineInstallError(
            f"could not install {ENGINE} into {root}: {exc}"
        ) from exc
    finally:
        if owns_client:
            http.close()
        shutil.rmtree(staging, ignore_errors=True)
