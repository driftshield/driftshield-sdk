#!/usr/bin/env python3

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Literal, TypedDict
from urllib.parse import urlsplit

HUB = "https://hub.driftshield.ai"
BUILDS = {("Linux", "x86_64"): "ds-linux-x86_64", ("Linux", "aarch64"): "ds-linux-arm64",
          ("Darwin", "arm64"): "ds-macos-arm64"}
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


class HubOutcome(TypedDict):
    status: Literal["sent", "failed"]
    detail: str


def hub() -> str:
    url = os.environ.get("DS_HUB_URL", HUB).rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in LOOPBACK_HOSTS:
        raise RuntimeError("the hub address must be https")
    return url


def settle(paths: list[Path], max_wait: float = 10.0) -> None:
    """Transcripts are written asynchronously; wait until sizes stop moving."""
    deadline, last = time.time() + max_wait, None
    while time.time() < deadline:
        sizes = [p.stat().st_size if p.exists() else 0 for p in paths]
        if sizes == last:
            return
        last = sizes
        time.sleep(1)


def fetch(url: str, deadline: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "driftshield-delivery"})  # Cloudflare refuses Python's default
    with urllib.request.urlopen(request, timeout=max(1.0, deadline - time.time())) as response:
        return response.read()


def install(folder: Path, deadline: float) -> Path:
    build = BUILDS.get((platform.system(), platform.machine()))
    if not build:
        raise RuntimeError(f"no ds build for {platform.system()} {platform.machine()}")
    listed = re.search(rf"\b([0-9a-f]{{64}})  {re.escape(build)}$", fetch(f"{hub()}/install.sh", deadline).decode(), re.M)
    if not listed:
        raise RuntimeError(f"the hub lists no SHA-256 for {build}")
    data = fetch(f"{hub()}/collector/{build}", deadline)
    if hashlib.sha256(data).hexdigest() != listed.group(1):
        raise RuntimeError(f"{build} does not match its SHA-256")
    ds = folder / "ds"
    ds.write_bytes(data)
    ds.chmod(0o755)
    return ds


def send(lead: Path | None, helpers: list[Path], repository: str, deadline: float) -> HubOutcome | None:
    key = os.environ.get("DS_HUB_KEY")
    if not key:
        return None
    if not (lead and Path(lead).is_file()):
        return {"status": "failed", "detail": "no lead transcript to send"}
    files = [str(p) for p in (lead, *helpers) if Path(p).is_file()]
    try:
        settle([Path(p) for p in files])
        with tempfile.TemporaryDirectory() as folder:
            ds = install(Path(folder), deadline)
            proc = subprocess.run([str(ds), "send-claude", "--hub", hub(), "--workflow", repository.split("/")[-1],
                                   "--keep", "masked", *files],
                                  capture_output=True, text=True, timeout=max(1.0, deadline - time.time()))
    except subprocess.TimeoutExpired:
        return {"status": "failed", "detail": "out of time"}
    except Exception as exc:
        return {"status": "failed", "detail": f"{type(exc).__name__}: {exc}".replace(key, "[redacted]")[:300]}
    lines = (proc.stdout if proc.returncode == 0 else proc.stderr).strip().splitlines()
    return {"status": "sent" if proc.returncode == 0 else "failed",
            "detail": (lines[-1] if lines else f"exit {proc.returncode}").replace(key, "[redacted]")[:300]}
