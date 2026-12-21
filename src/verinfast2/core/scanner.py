"""The orchestrator: run the requested scanners over the requested targets.

Deliberately thin. v1's ``Agent`` was 929 lines and did orchestration, git
parsing, filesystem walking, cloud dispatch and HTTP upload on one class
(`N6`, `N7`). Here each of those is somebody else's module, and this file
only decides what runs and collects what comes back.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from verinfast2.config.schema import ScanConfig
from verinfast2.core.context import ProgressFn, ScanContext, scan_context
from verinfast2.models import (
    CLOUD_ARTIFACTS,
    REPO_ARTIFACTS,
    ArtifactResult,
    CloudAccount,
    Outcome,
    ScanResult,
    ScanTarget,
)


class Scanner:
    """Run one scan.

    Importing this module does nothing observable: no argv, no prompt, no
    home directory, no log file (`L1`).

        >>> from verinfast2 import ScanConfig, Scanner
        >>> result = Scanner(ScanConfig(embedded=True)).scan_path("/tmp/sample")

    Two instances may run concurrently over different trees: state lives in
    a per-scan :class:`~verinfast2.core.context.ScanContext`, never in module
    globals, and no scanner changes the working directory (`L3`, `L4`).
    """

    def __init__(
        self,
        config: ScanConfig,
        *,
        log: logging.Logger | None = None,
        progress: ProgressFn | None = None,
    ) -> None:
        self.config = config.for_library() if config.embedded else config
        self._log = log or logging.getLogger("verinfast")
        self._progress = progress

    # -- Entry points ---------------------------------------------------

    def scan(self) -> ScanResult:
        """Scan everything the config names: targets, then cloud accounts."""
        with scan_context(self.config, log=self._log, progress=self._progress) as ctx:
            result = ScanResult(report_id=self.config.report_id)
            for target in self.config.targets:
                result.targets.append(target.name)
                result.artifacts.extend(self._scan_target(ctx, target))
            for account in self.config.cloud:
                result.artifacts.extend(self._scan_cloud(ctx, account))
            result.finished_at = datetime.now(timezone.utc)
            return result

    def scan_path(self, path: str, *, name: str | None = None) -> ScanResult:
        """Scan one directory of code.

        The ATD v3 case: a code sample with no git history and no remote.
        Git collection is skipped rather than synthesised, and nothing is
        written into the scanned tree — no ``git init`` (`F5`, `L8`, `S12`).
        """
        from pathlib import Path

        target = ScanTarget(
            name=name or Path(path).name, path=Path(path), is_sample=True
        )
        config = self.config.model_copy(update={"targets": [target]})
        return Scanner(config, log=self._log, progress=self._progress).scan()

    # -- Internals ------------------------------------------------------

    def _scan_target(
        self, ctx: ScanContext, target: ScanTarget
    ) -> list[ArtifactResult]:
        """Run every enabled code scanner over one target.

        A failure in one scanner must not abort the others, and must be
        reported rather than swallowed (`F19`, `N10`). Scanners are run in
        :data:`~verinfast2.models.REPO_ARTIFACTS` order, which is the order
        the agent uploads them, so a partial scan is a prefix rather than an
        arbitrary subset.

        An artifact whose scanner is not ported yet is a recorded skip, never
        a silent absence — "found nothing" and "never ran" must not look
        alike (`F18`).
        """
        from verinfast2.core.materialize import materialize
        from verinfast2.scanners.base import registry

        # A target from a served config's `repos:` list has a URL and no
        # path. Without this it reaches every scanner as "no local path" and
        # produces five quiet skips instead of a scan (`F18`).
        obtained = materialize(ctx, target)
        if not obtained.ok:
            ctx.log.warning("%s: %s", target.name, obtained.error)
            return [
                ArtifactResult(
                    artifact=artifact,
                    target=target.name,
                    outcome=Outcome.FAILED,
                    error=obtained.error,
                )
                for artifact in REPO_ARTIFACTS
            ]
        target = obtained.target

        available = registry()
        results: list[ArtifactResult] = []
        total = len(REPO_ARTIFACTS)

        for index, artifact in enumerate(REPO_ARTIFACTS, start=1):
            ctx.progress(f"{target.name}: {artifact.value}", index / total)

            scanner_type = available.get(artifact)
            if scanner_type is None:
                results.append(skipped(artifact, target.name, "scanner not ported yet"))
                continue

            scanner = scanner_type()
            try:
                if not scanner.enabled(ctx):
                    results.append(
                        skipped(artifact, target.name, "disabled by configuration")
                    )
                    continue
                started = time.monotonic()
                result = scanner.run(ctx, target)
                result = result.model_copy(
                    update={"duration_seconds": time.monotonic() - started}
                )
            except Exception as exc:  # noqa: BLE001 - see below
                # One scanner must never take the scan down. The protocol
                # says implementations return a failed result rather than
                # raising; this is the backstop for when one doesn't, and it
                # reports rather than swallows.
                ctx.log.exception(
                    "%s scanner failed on %s", artifact.value, target.name
                )
                result = ArtifactResult(
                    artifact=artifact,
                    target=target.name,
                    outcome=Outcome.FAILED,
                    error=f"{type(exc).__name__}: {exc}",
                )
            results.append(result)
            self._write(ctx, result)

        return results

    def _write(
        self,
        ctx: ScanContext,
        result: ArtifactResult,
        *,
        payload: Any = None,
        filename_target: str | None = None,
    ) -> None:
        """Write one artifact to ``output_dir``, when the caller asked for it.

        Silently does nothing when there is no output directory — which is
        the default in library mode, and the reason an embedded scan writes
        nothing anywhere (`L7`, `S15`).

        Args:
            payload: what to serialise instead of ``result.data``. Cloud
                artifacts pass ATD's envelope here; repository artifacts
                upload their data as-is and pass nothing.
            filename_target: the name to build the *filename* from, when it
                differs from ``result.target``. Cloud artifacts qualify it
                with the provider: ``result.target`` is the bare account id,
                which ATD needs on the wire, but two providers given the same
                account id would otherwise write the same file and one would
                silently overwrite the other.
        """
        if result.outcome is not Outcome.OK or result.data is None:
            return
        path = ctx.artifact_path(
            filename_target or result.target, result.artifact.value
        )
        if path is None:
            return
        body = result.data if payload is None else payload
        try:
            path.write_text(json.dumps(body, indent=2), encoding="utf-8")
        except OSError as exc:
            ctx.log.warning("could not write %s: %s", path, exc)
            return
        # Recorded on the result so a caller can find the file without
        # reconstructing the naming convention.
        result.path = path

    def _scan_cloud(
        self, ctx: ScanContext, account: CloudAccount
    ) -> list[ArtifactResult]:
        """Collect every artifact for one cloud account.

        One result per artifact in :data:`CLOUD_ARTIFACTS`, always -- six in,
        six out. A provider that cannot run, an artifact that is not ported
        and an artifact that raised are three different results, and none of
        them is an absent one. v1 dispatched this through a 150-line ``if``
        chain under a single bare ``except``, which made a missing credential
        and an unparseable response look identical and dropped whatever came
        after the first failure (`N7`, `N10`, `F19`).

        The provider is asked for each artifact by name rather than handed a
        list to iterate, so adding an artifact is a change here and in the
        protocol, not in three providers at once.
        """
        # Imported here, not at module scope: importing the orchestrator
        # should not drag in all three provider modules, and `cloud/__init__`
        # imports every one of them.
        from verinfast2.cloud.base import provider_for

        try:
            provider = provider_for(str(account.provider))
        except KeyError:
            # A provider name the registry does not know is a config error.
            # Every artifact says so; none of them quietly collects nothing.
            return [
                ArtifactResult(
                    artifact=artifact,
                    target=account.account,
                    outcome=Outcome.FAILED,
                    error=f"unknown cloud provider {account.provider!r}",
                )
                for artifact in CLOUD_ARTIFACTS
            ]

        if not provider.available(ctx):
            why = f"the {account.provider} SDK is not installed"
            return [
                skipped(artifact, account.account, why) for artifact in CLOUD_ARTIFACTS
            ]

        results: list[ArtifactResult] = []
        for artifact in CLOUD_ARTIFACTS:
            # Both arguments, always. `ProgressFn` is
            # `Callable[[str, float | None], None]`, so a caller's callback
            # takes two required positionals; the one-argument call only
            # looked fine because the default `_noop_progress` defaults its
            # second parameter, and no test supplied a callback. A real one
            # raised TypeError here -- outside the try below, and outside any
            # guard in `scan()` -- losing the whole scan, repo artifacts
            # included.
            ctx.progress(f"{account.provider} {artifact.value} {account.account}", None)
            started = time.monotonic()
            try:
                result = getattr(provider, artifact.value)(ctx, account)
            except Exception as exc:
                # The providers are written to return rather than raise, so
                # reaching here is a bug in one of them -- but a bug in the
                # storage collector must still not cost us load balancers.
                ctx.log.exception(
                    "cloud %s/%s raised", account.provider, artifact.value
                )
                result = ArtifactResult(
                    artifact=artifact,
                    target=account.account,
                    outcome=Outcome.FAILED,
                    error=f"{type(exc).__name__}: {exc}",
                )
            if result.duration_seconds is None:
                result.duration_seconds = time.monotonic() - started
            self._write_cloud(ctx, result, account)
            results.append(result)
        return results

    def _write_cloud(
        self, ctx: ScanContext, result: ArtifactResult, account: CloudAccount
    ) -> None:
        """Write one cloud artifact, wrapped in the envelope ATD expects.

        Cloud artifacts were collected and then never written: `_write` is
        called once, from `_scan_target`, so a cloud scan with an
        ``output_dir`` produced files for every repository artifact and none
        for any cloud one -- silently, with `result.path` left None.

        The file carries ATD's envelope rather than the bare row list, which
        keeps the invariant that the file on disk *is* the upload payload.
        `result.data` stays the plain rows, because that is what a library
        caller wants and the envelope's two fields are both already on the
        result (`target`) and in hand (`account.provider`).
        """
        if result.outcome is not Outcome.OK or result.data is None:
            return
        # Imported here: `payloads` is import-light on purpose (no httpx), but
        # the orchestrator should not pull the transport layer in either.
        from verinfast2.transport.payloads import cloud_envelope

        self._write(
            ctx,
            result,
            payload=cloud_envelope(account.provider, account.account, result.data),
            filename_target=f"{account.provider}-{account.account}",
        )


def skipped(artifact, target: str, why: str) -> ArtifactResult:
    """A scanner that declined to run, with a reason. Never a silent empty."""
    return ArtifactResult(
        artifact=artifact, target=target, outcome=Outcome.SKIPPED, error=why
    )
