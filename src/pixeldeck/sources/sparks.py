"""DGX Sparks (or any Linux GPU box) over SSH: GPU load, unified memory, temperature, power, containers.

One read-only command per poll per host, through a shared SSH connection (ControlMaster) so polling
doesn't open a new session every time. A box the Mac can't reach (off the network that has it) costs a
1 s TCP check, never an SSH timeout. Tailscale SSH sometimes holds a session for a browser "check":
that is reported as its own state, with the sign-in URL, and never waited on.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import CONFIG_DIR

SSH_TIMEOUT = 8.0  # whole poll, connect included
PORT_TIMEOUT = 1.0
CHECK_TEXT = "Tailscale SSH requires an additional check"
CHECK_URL = re.compile(r"https://login\.tailscale\.com/\S+")

# Sections are fenced so a missing tool (no docker, no nvidia-smi) leaves the others readable.
REMOTE = ("echo @@GPU; nvidia-smi --query-gpu=name,utilization.gpu,temperature.gpu,power.draw "
          "--format=csv,noheader,nounits 2>&1; echo @@MEM; free -b 2>&1 | sed -n 2p; "
          "echo @@DOCK; docker ps --format '{{.Names}}|{{.Status}}' 2>&1; echo @@END")


@dataclass
class SparkStat:
    host: str
    state: str = "wait"  # ok | down (unreachable) | check (Tailscale sign-in) | error | wait (not read yet)
    note: str = ""
    gpu: str = ""
    util: float | None = None
    temp: float | None = None
    power: float | None = None
    mem_used: float | None = None  # bytes
    mem_total: float | None = None
    containers: list[str] = field(default_factory=list)
    unhealthy: list[str] = field(default_factory=list)
    check_url: str = ""
    secs: float = 0.0
    at: float = field(default_factory=time.time)


def _num(s: str) -> float | None:
    try:
        return float(s.strip().split()[0])
    except (ValueError, IndexError):
        return None  # "[N/A]", "[Not Supported]", empty


def parse(host: str, out: str) -> SparkStat:
    """Read the fenced output of REMOTE. Anything unexpected just leaves that field empty."""
    st = SparkStat(host, "ok")
    sections: dict[str, list[str]] = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("# "):
            continue  # Tailscale's banner lines
        if line.startswith("@@"):
            cur = line[2:].strip()
            sections[cur] = []
        elif cur:
            sections[cur].append(line.rstrip())
    gpu = next((l for l in sections.get("GPU", []) if l.count(",") >= 3), "")
    if gpu:
        name, util, temp, power = [p.strip() for p in gpu.split(",")[:4]]
        st.gpu, st.util, st.temp, st.power = name, _num(util), _num(temp), _num(power)
    mem = (sections.get("MEM") or [""])[0].split()
    if len(mem) >= 3 and mem[0].startswith("Mem"):
        total = _num(mem[1])
        avail = _num(mem[6]) if len(mem) >= 7 else None
        used = (total - avail) if total and avail is not None else _num(mem[2])
        st.mem_total, st.mem_used = total, used
    for line in sections.get("DOCK", []):
        if "|" not in line:
            continue  # "permission denied", "command not found"
        name, _, status = line.partition("|")
        st.containers.append(name.strip())
        if "unhealthy" in status:
            st.unhealthy.append(name.strip())
    if "END" not in sections:
        st.note = "partial output"
    return st


def _control_dir() -> Path | None:
    """Where the shared-connection sockets live. Unix socket paths max out near 104 bytes on macOS,
    so a long config dir falls back to a private folder in /tmp."""
    for d in (CONFIG_DIR / "ssh", Path("/tmp") / f"pixeldeck-ssh-{os.getuid()}"):
        if len(str(d)) > 80:
            continue
        try:
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            s = d.lstat()
            if d.is_symlink() or s.st_uid != os.getuid():
                continue
            if s.st_mode & 0o077:
                d.chmod(0o700)
            return d
        except OSError:
            continue
    return None


def ssh_args(host: str) -> list[str]:
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=2"]
    if d := _control_dir():
        sock = d / hashlib.sha1(host.encode()).hexdigest()[:12]
        args += ["-o", "ControlMaster=auto", "-o", f"ControlPath={sock}", "-o", "ControlPersist=10m"]
    return args + [host]


async def port_open(host: str, port: int = 22, timeout: float = PORT_TIMEOUT) -> bool:
    """A plain TCP connect, so an unreachable box costs about a second, not an SSH timeout."""
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError, asyncio.TimeoutError, UnicodeError):
        return False
    w.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(w.wait_closed(), 0.5)
    return True


async def _run(args: list[str], timeout: float) -> tuple[str, bool]:
    """Run with a hard deadline and keep whatever it printed before being killed. With ControlPersist the
    backgrounded master can hold a pipe open, so this waits for the process, not for EOF. A Tailscale
    check prompt ends it at once: it would only sit there until the deadline."""
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    chunks: list[bytes] = []
    prompted = asyncio.Event()

    async def pump(stream) -> None:
        while data := await stream.read(4096):
            chunks.append(data)
            if CHECK_TEXT.encode() in b"".join(chunks) and CHECK_URL.search(b"".join(chunks).decode(errors="replace")):
                prompted.set()

    readers = [asyncio.create_task(pump(proc.stdout)), asyncio.create_task(pump(proc.stderr))]
    timed_out = False
    waiter, stop = asyncio.create_task(proc.wait()), asyncio.create_task(prompted.wait())
    try:
        await asyncio.wait({waiter, stop}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not waiter.done():
            raise TimeoutError
    except (TimeoutError, asyncio.TimeoutError):
        timed_out = not prompted.is_set()
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 1)
    finally:
        if proc.returncode is None:  # cancelled (the worker was replaced): don't leave ssh behind
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        stop.cancel()
        waiter.cancel()
        await asyncio.wait(readers, timeout=0.5)
        for r in readers:
            r.cancel()
    return b"".join(chunks).decode(errors="replace"), timed_out


async def poll(host: str) -> SparkStat:
    """One host's stats. Never raises: every failure is a state the strip can show."""
    t0 = time.monotonic()
    try:
        if not await port_open(host):
            return SparkStat(host, "down", "not reachable", secs=time.monotonic() - t0)
        out, timed_out = await _run(ssh_args(host) + [REMOTE], SSH_TIMEOUT)
        if CHECK_TEXT in out:
            m = CHECK_URL.search(out)
            return SparkStat(host, "check", "Tailscale SSH sign-in needed", check_url=m.group(0) if m else "",
                             secs=time.monotonic() - t0)
        if "@@GPU" not in out:
            last = [l for l in out.splitlines() if l.strip() and not l.startswith("# ")]
            why = "timed out" if timed_out else (last[-1][:80] if last else "no answer")
            return SparkStat(host, "error", why, secs=time.monotonic() - t0)
        st = parse(host, out)
    except Exception as exc:  # keep the strip alive whatever ssh does
        return SparkStat(host, "error", f"{type(exc).__name__}: {exc}"[:80], secs=time.monotonic() - t0)
    st.secs = time.monotonic() - t0
    return st


async def poll_all(hosts: list[str]) -> list[SparkStat]:
    return list(await asyncio.gather(*(poll(h) for h in hosts)))
