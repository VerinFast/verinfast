"""The findings engine installs itself — and only ever a verified, pinned build.

Everything runs offline (`N16`): release downloads are served by an
``httpx.MockTransport``, and the "engine" is a tiny Python script whose
SHA-256 is pinned for the test in place of the real asset's.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import sys
from pathlib import Path

import httpx
import pytest

from verinfast2 import ScanConfig
from verinfast2.core.context import scan_context
from verinfast2.scanners import engine as engine_module
from verinfast2.scanners.engine import (
    ASSETS,
    MARKER,
    OPENGREP_VERSION,
    RELEASE_URL,
    EngineAsset,
    EngineInstallError,
    install_engine,
    install_root,
    platform_key,
)

KEY = ("testos", "testarch")
CDN = "https://release-assets.example.test/blob"


def engine_bytes(version: str = "2.1.0") -> bytes:
    """A runnable stand-in engine that answers ``--version``."""
    return (
        f"#!{sys.executable}\n" "import sys\n" f"print({version!r})\n" "sys.exit(0)\n"
    ).encode()


def pin(monkeypatch: pytest.MonkeyPatch, body: bytes, **kw) -> EngineAsset:
    asset = EngineAsset(
        kw.pop("name", "opengrep_testos"),
        kw.pop("sha256", hashlib.sha256(body).hexdigest()),
        kw.pop("size", len(body)),
        **kw,
    )
    monkeypatch.setitem(ASSETS, KEY, asset)
    return asset


class Releases:
    """GitHub's release URL 302s to its asset CDN, which serves the body."""

    def __init__(self, body: bytes, *, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if request.url.host == "github.com":
            return httpx.Response(302, headers={"location": CDN})
        return httpx.Response(self.status, content=self.body)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self), follow_redirects=True)


@pytest.fixture
def ctx(tmp_path: Path):
    config = ScanConfig(cache_dir=tmp_path / "cache", work_dir=tmp_path / "work")
    with scan_context(config, log=logging.getLogger("test")) as made:
        yield made


# -- Pins -------------------------------------------------------------------


def test_every_platform_is_pinned_to_one_release_with_a_real_digest():
    assert re.fullmatch(r"v\d+\.\d+\.\d+", OPENGREP_VERSION)
    for key, asset in ASSETS.items():
        assert re.fullmatch(r"[0-9a-f]{64}", asset.sha256), key
        assert asset.size > 1_000_000, key
        url = RELEASE_URL.format(version=OPENGREP_VERSION, asset=asset.name)
        releases = "https://github.com/opengrep/opengrep/releases/download"
        assert url.startswith(f"{releases}/{OPENGREP_VERSION}/")
    assert len({a.sha256 for a in ASSETS.values()}) == len(ASSETS)


@pytest.mark.parametrize(
    ("system", "machine", "libc", "expected"),
    [
        ("Linux", "x86_64", "glibc", ("linux", "x86_64")),
        ("Linux", "amd64", "glibc", ("linux", "x86_64")),
        ("Linux", "arm64", "glibc", ("linux", "aarch64")),
        ("Linux", "x86_64", "", ("linux-musl", "x86_64")),
        ("Linux", "aarch64", "", ("linux-musl", "aarch64")),
        ("Darwin", "arm64", "", ("darwin", "arm64")),
        ("Darwin", "aarch64", "", ("darwin", "arm64")),
        ("Darwin", "x86_64", "", ("darwin", "x86_64")),
        ("Windows", "AMD64", "", ("windows", "x86_64")),
        ("Windows", "ARM64", "", ("windows", "x86_64")),
    ],
)
def test_platforms_map_onto_the_published_builds(system, machine, libc, expected):
    assert platform_key(system, machine, libc) == expected
    assert expected in ASSETS


def test_an_unsupported_platform_says_so(ctx):
    with pytest.raises(EngineInstallError, match="no build for"):
        install_engine(ctx, key=("plan9", "mips"), client=Releases(b"").client())


def test_the_install_lives_in_cache_dir_or_the_scans_own_work_dir(tmp_path: Path):
    with scan_context(
        ScanConfig(cache_dir=tmp_path / "c"), log=logging.getLogger()
    ) as ctx:
        assert install_root(ctx).is_relative_to(tmp_path / "c")
    with scan_context(ScanConfig(), log=logging.getLogger()) as ctx:
        assert install_root(ctx).is_relative_to(ctx.work_dir)
        assert not install_root(ctx).is_relative_to(Path.home() / ".verinfast")


# -- Happy path ---------------------------------------------------------------


def test_a_missing_engine_is_downloaded_verified_and_made_runnable(ctx, monkeypatch):
    body = engine_bytes()
    asset = pin(monkeypatch, body)
    releases = Releases(body)

    exe = install_engine(ctx, key=KEY, client=releases.client())

    assert releases.requests[0] == RELEASE_URL.format(
        version=OPENGREP_VERSION, asset=asset.name
    )
    assert releases.requests[1] == CDN, "GitHub's redirect to its CDN is followed"
    assert exe.read_bytes() == body
    assert exe.stat().st_mode & stat.S_IXUSR
    assert (exe.parent / MARKER).read_text().strip() == asset.sha256
    assert exe.is_relative_to(install_root(ctx))


def test_a_verified_install_is_reused_without_downloading_again(ctx, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)
    releases = Releases(body)

    first = install_engine(ctx, key=KEY, client=releases.client())
    second = install_engine(ctx, key=KEY, client=releases.client())

    assert first == second
    assert len(releases.requests) == 2, "one redirect + one body, once"


def test_a_tampered_cached_engine_is_never_run(ctx, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)
    releases = Releases(body)
    exe = install_engine(ctx, key=KEY, client=releases.client())

    exe.write_bytes(engine_bytes("evil"))
    again = install_engine(ctx, key=KEY, client=releases.client())

    assert again.read_bytes() == body
    assert len(releases.requests) == 4, "the swapped binary forced a fresh download"


# -- What is refused ------------------------------------------------------------


def _nothing_installed(ctx) -> bool:
    root = install_root(ctx)
    return not root.exists() or [p.name for p in root.iterdir()] == []


def test_a_body_that_does_not_match_the_pinned_digest_is_refused(ctx, monkeypatch):
    pin(monkeypatch, engine_bytes())
    tampered = engine_bytes("2.1.1")  # same length, different bytes

    with pytest.raises(EngineInstallError, match="SHA-256"):
        install_engine(ctx, key=KEY, client=Releases(tampered).client())
    assert _nothing_installed(ctx), "nothing unverified is left behind"


def test_a_body_larger_than_pinned_is_cut_off(ctx, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)

    with pytest.raises(EngineInstallError, match="larger than"):
        install_engine(ctx, key=KEY, client=Releases(body + b"x" * 10).client())
    assert _nothing_installed(ctx)


def test_a_truncated_download_is_refused(ctx, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)

    with pytest.raises(EngineInstallError, match="cut short"):
        install_engine(ctx, key=KEY, client=Releases(body[:-5]).client())
    assert _nothing_installed(ctx)


def test_an_http_error_is_reported(ctx, monkeypatch):
    pin(monkeypatch, engine_bytes())

    with pytest.raises(EngineInstallError, match="HTTP 404"):
        install_engine(ctx, key=KEY, client=Releases(b"", status=404).client())


def test_a_binary_that_will_not_start_is_not_installed(ctx, monkeypatch):
    body = (f"#!{sys.executable}\nimport sys\nsys.exit(3)\n").encode()
    pin(monkeypatch, body)

    with pytest.raises(EngineInstallError, match="exited 3"):
        install_engine(ctx, key=KEY, client=Releases(body).client())
    assert _nothing_installed(ctx)


def test_a_broken_leftover_install_is_replaced(ctx, monkeypatch):
    body = engine_bytes()
    asset = pin(monkeypatch, body)
    leftover = install_root(ctx) / asset.name
    leftover.mkdir(parents=True)
    (leftover / "opengrep").write_bytes(b"half a binary")
    (leftover / MARKER).write_text("0" * 64)

    exe = install_engine(ctx, key=KEY, client=Releases(body).client())

    assert exe.read_bytes() == body


def test_an_unwritable_cache_is_a_reason_not_a_crash(tmp_path: Path, monkeypatch):
    pin(monkeypatch, engine_bytes())
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    config = ScanConfig(cache_dir=blocker)
    with scan_context(config, log=logging.getLogger("test")) as ctx:
        with pytest.raises(EngineInstallError, match="could not create"):
            install_engine(ctx, key=KEY, client=Releases(b"").client())


def test_a_relative_cache_dir_still_gives_an_absolute_engine_path(
    tmp_path: Path, monkeypatch
):
    # The engine runs with cwd set to the target, so a relative path would
    # be looked up inside the scanned repository.
    monkeypatch.chdir(tmp_path)
    config = ScanConfig(cache_dir=Path("rel-cache"), work_dir=Path("rel-work"))
    with scan_context(config, log=logging.getLogger("test")) as ctx:
        assert install_root(ctx).is_absolute()
        assert install_root(ctx).is_relative_to(tmp_path / "rel-cache")


def test_a_garbled_marker_is_a_cache_miss_not_a_crash(ctx, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)
    releases = Releases(body)
    exe = install_engine(ctx, key=KEY, client=releases.client())

    (exe.parent / MARKER).write_bytes(b"\xff\xfe not ascii")
    again = install_engine(ctx, key=KEY, client=releases.client())

    assert again.read_bytes() == body
    assert len(releases.requests) == 4, "the garbled cache was replaced"


@pytest.mark.skipif(os.name == "nt", reason="no execute bit on Windows")
def test_a_cached_engine_that_lost_its_execute_bit_is_replaced(ctx, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)
    releases = Releases(body)
    exe = install_engine(ctx, key=KEY, client=releases.client())

    exe.chmod(0o644)
    again = install_engine(ctx, key=KEY, client=releases.client())

    assert os.access(again, os.X_OK)
    assert len(releases.requests) == 4


def test_a_leftover_file_where_the_install_belongs_is_replaced(ctx, monkeypatch):
    body = engine_bytes()
    asset = pin(monkeypatch, body)
    install_root(ctx).mkdir(parents=True)
    (install_root(ctx) / asset.name).write_bytes(b"not a directory")

    exe = install_engine(ctx, key=KEY, client=Releases(body).client())

    assert exe.read_bytes() == body


def test_a_scan_that_loses_a_repair_race_uses_the_winners_install(ctx, monkeypatch):
    body = engine_bytes()
    asset = pin(monkeypatch, body)
    final = install_root(ctx) / asset.name
    final.mkdir(parents=True)
    (final / "opengrep").write_bytes(b"broken")
    real_remove = engine_module._remove

    def remove_then_racer_installs(path: Path) -> None:
        # Between this scan clearing the broken install and renaming its
        # own into place, another scan puts a verified one there.
        real_remove(path)
        path.mkdir()
        exe = path / "opengrep"
        exe.write_bytes(body)
        exe.chmod(0o755)
        (path / MARKER).write_text(asset.sha256 + "\n")

    monkeypatch.setattr(engine_module, "_remove", remove_then_racer_installs)

    exe = install_engine(ctx, key=KEY, client=Releases(body).client())

    assert exe == final / "opengrep"
    assert exe.read_bytes() == body


# -- Deadline -------------------------------------------------------------------


def test_no_single_read_may_wait_past_the_download_deadline(tmp_path, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, content=body)

    config = ScanConfig(cache_dir=tmp_path / "c", engine_download_timeout_seconds=2)
    with scan_context(config, log=logging.getLogger("test")) as ctx:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        install_engine(ctx, key=KEY, client=client)

    assert seen and all(0 < seen[0][phase] <= 2 for phase in ("connect", "read")), seen


def test_a_stalled_download_is_a_timeout_reason(ctx, monkeypatch):
    pin(monkeypatch, engine_bytes())

    def stall(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no bytes", request=request)

    client = httpx.Client(transport=httpx.MockTransport(stall))
    with pytest.raises(EngineInstallError, match="timed out"):
        install_engine(ctx, key=KEY, client=client)
    assert _nothing_installed(ctx)


# -- Cache hygiene ----------------------------------------------------------------


def test_old_versions_and_abandoned_staging_are_swept(ctx, monkeypatch):
    body = engine_bytes()
    asset = pin(monkeypatch, body)
    root = install_root(ctx)
    root.mkdir(parents=True)
    old_version = root.parent / "v0.0.1"
    (old_version / asset.name).mkdir(parents=True)
    abandoned = root / f".{asset.name}-dead"
    abandoned.mkdir()
    os.utime(abandoned, (0, 0))
    in_flight = root / f".{asset.name}-live"
    in_flight.mkdir()
    unrelated = root.parent / "notes"
    unrelated.mkdir()

    install_engine(ctx, key=KEY, client=Releases(body).client())

    assert not old_version.exists()
    assert not abandoned.exists()
    assert in_flight.exists(), "a recent staging dir may be another scan's"
    assert unrelated.exists(), "only names the installer creates are swept"


def test_library_mode_keeps_engine_install_on_by_design():
    # Documented in ScanConfig.for_library: like enrich_dependencies, it is
    # left on so an embedded scan still produces findings.
    assert ScanConfig().for_library().code.install_engine is True
    off = ScanConfig(code={"install_engine": False}).for_library()
    assert off.code.install_engine is False


def test_the_smoke_test_runs_beside_the_engine_not_in_the_callers_cwd(ctx, monkeypatch):
    body = engine_bytes()
    pin(monkeypatch, body)
    seen: dict = {}
    real_run = engine_module.subprocess.run

    def recording_run(argv, **kw):
        seen.update(kw, argv=argv)
        return real_run(argv, **kw)

    monkeypatch.setattr(engine_module.subprocess, "run", recording_run)
    install_engine(ctx, key=KEY, client=Releases(body).client())

    assert Path(seen["cwd"]) == Path(seen["argv"][0]).parent


# -- Windows ------------------------------------------------------------------


def test_the_windows_engine_is_installed_as_an_exe(ctx, monkeypatch):
    body = b"MZ not really a PE file"
    pin(monkeypatch, body, name="opengrep_windows_x86.exe", executable="opengrep.exe")

    exe = install_engine(
        ctx, key=KEY, client=Releases(body).client(), smoke_test=lambda exe, t: None
    )

    assert exe.name == "opengrep.exe"
    assert exe.read_bytes() == body
    assert ASSETS[("windows", "x86_64")].executable == "opengrep.exe"


# -- The pin checker ------------------------------------------------------------


def _checker():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import check_opengrep_pins

    return check_opengrep_pins


def _published_as_pinned() -> dict[str, dict]:
    return {
        a.name: {"name": a.name, "size": a.size, "digest": f"sha256:{a.sha256}"}
        for a in ASSETS.values()
    }


def test_the_pin_checker_passes_when_github_agrees():
    assert _checker().mismatches(_published_as_pinned()) == []


def test_the_pin_checker_catches_a_wrong_digest_size_or_missing_asset():
    published = _published_as_pinned()
    linux = ASSETS[("linux", "x86_64")].name
    mac = ASSETS[("darwin", "arm64")].name
    win = ASSETS[("windows", "x86_64")].name
    published[linux]["digest"] = "sha256:" + "0" * 64
    published[mac]["size"] = 1
    del published[win]

    problems = _checker().mismatches(published)

    assert len(problems) == 3
    assert any(linux in p and "sha256" in p for p in problems)
    assert any(mac in p and "size" in p for p in problems)
    assert any(win in p and "not on release" in p for p in problems)
