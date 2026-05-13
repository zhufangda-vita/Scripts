#!/usr/bin/env python3
"""Deploy latest deb packages to S100 and X5 robots, then run bms_test."""

import argparse
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

DEFAULT_DEB_DIR = Path("~/code/vita-robot/build/deb").expanduser()
SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
REMOTE_DBGSYM_DIR = "/userdata/dbgsym"

_lock = threading.Lock()


def supports_color() -> bool:
    return sys.stdout.isatty()


def find_latest_deb(deb_root: Path, platform: str) -> Path:
    deb_dir = deb_root / platform
    debs = list(deb_dir.glob("*.deb"))
    if not debs:
        raise FileNotFoundError(f"No .deb files found in {deb_dir}")
    return max(debs, key=lambda p: p.stat().st_mtime)


def find_latest_ddeb(deb_root: Path, platform: str) -> Path:
    ddeb_dir = deb_root / platform
    ddebs = list(ddeb_dir.glob("*.ddeb"))
    if not ddebs:
        raise FileNotFoundError(f"No .ddeb files found in {ddeb_dir}")
    return max(ddebs, key=lambda p: p.stat().st_mtime)


def extract_commit(deb: Path) -> str:
    """Extract git commit hash from deb filename (e.g. git3ddfd78d7 -> 3ddfd78d7)."""
    m = re.search(r"git([0-9a-f]+)", deb.name)
    return m.group(1) if m else ""


def ssh_result(host: str, remote_cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["ssh", *SSH_OPTIONS, host, remote_cmd],
        capture_output=True,
        text=True,
    )


def ssh_error_message(result: subprocess.CompletedProcess[str]) -> str:
    message = (result.stderr or result.stdout).strip()
    return message or f"ssh exited with code {result.returncode}"


def check_ssh_ready(host: str) -> str | None:
    result = ssh_result(host, "true")
    if result.returncode == 0:
        return None
    return ssh_error_message(result)


def query_remote_sn(host: str) -> str | None:
    result = ssh_result(host, "sn=$(/app/efuse/query_sn | xargs); printf '%s\n' \"$sn\"")
    if result.returncode != 0:
        return None
    sn = result.stdout.strip()
    return sn or None


def format_sn(sn: str) -> str:
    if len(sn) <= 6 or not supports_color():
        return sn
    prefix = sn[:-6]
    suffix = sn[-6:]
    return f"{prefix}\033[31m{suffix}\033[0m"


def log(label: str, msg: str) -> None:
    with _lock:
        print(f"[{label:<4}] {msg}", flush=True)


class TwoLineProgress:
    """
    Two sticky progress lines updated in-place via ANSI cursor codes.

    update()   — status change (checking / skip / done / fail): always logs in
                 non-TTY so key events appear in piped output.
    progress() — rsync transfer progress: only updates ANSI bar in TTY, silent
                 in non-TTY to avoid flooding piped output.
    """

    _SLOTS = ("S100", "X5  ")

    def __init__(self) -> None:
        self._status = ["", ""]
        self._live = False
        self._tty = sys.stdout.isatty()

    @property
    def tty(self) -> bool:
        return self._tty

    def start(self) -> None:
        if not self._tty:
            return
        with _lock:
            sys.stdout.write("\n\n")
            sys.stdout.flush()
            self._live = True

    def update(self, idx: int, text: str) -> None:
        """Key status update — always visible (logs in non-TTY)."""
        if not self._live:
            log(self._SLOTS[idx].strip(), text)
            return
        with _lock:
            self._status[idx] = text[:110]
            self._render()

    def progress(self, idx: int, text: str) -> None:
        """Rsync byte-level progress — only updates ANSI bar, never logs."""
        if not self._live:
            return
        with _lock:
            self._status[idx] = text[:110]
            self._render()

    def _render(self) -> None:
        sys.stdout.write("\033[2A")
        for label, status in zip(self._SLOTS, self._status):
            sys.stdout.write(f"\r\033[2K[{label}] {status}\n")
        sys.stdout.flush()

    def stop(self) -> None:
        if not self._live:
            return
        with _lock:
            self._render()
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._live = False


def rsync_to(src: Path, dst: str, slot: int, bar: TwoLineProgress) -> tuple[int, str]:
    """Copy src -> dst over SSH using rsync. Returns (exit code, output)."""
    proc = subprocess.Popen(
        ["rsync", "-avzP", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=5", str(src), dst],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if proc.stdout is None:
        proc.wait()
        return proc.returncode, ""
    buf = b""
    output_lines: list[str] = []
    while chunk := proc.stdout.read(512):
        buf += chunk
        parts = re.split(b"[\r\n]+", buf)
        for part in parts[:-1]:
            text = part.decode(errors="replace").strip()
            if text:
                output_lines.append(text)
                bar.progress(slot, text)  # silent in non-TTY
        buf = parts[-1]
    if buf.strip():
        tail = buf.decode(errors="replace").strip()
        output_lines.append(tail)
        bar.progress(slot, tail)
    proc.wait()
    return proc.returncode, "\n".join(output_lines)


def is_no_space_error(output: str) -> bool:
    lowered = output.lower()
    return (
        "no space left on device" in lowered
        or "enospc" in lowered
        or "no space" in lowered
    )


def cleanup_remote_packages(host: str) -> str | None:
    result = ssh_result(host, "sh -lc 'rm -f /ota/*.deb /ota/*.ddeb'")
    if result.returncode == 0:
        return None
    return ssh_error_message(result)


def remote_available_bytes(host: str, remote_path: str = "/ota") -> tuple[int | None, str | None]:
    result = ssh_result(host, f"sh -lc \"df -B1 {remote_path} | tail -n 1\"")
    if result.returncode != 0:
        return None, ssh_error_message(result)

    output = result.stdout.strip()
    match = re.search(r"\b(\d+)\b", output)
    if not match:
        return None, f"unexpected df output: {output or '<empty>'}"
    return int(match.group(1)), None


def ensure_remote_space(
    host: str,
    required_bytes: int,
    slot: int,
    bar: TwoLineProgress,
) -> str | None:
    available, query_err = remote_available_bytes(host)
    if available is not None and available >= required_bytes:
        return None

    bar.update(slot, "insufficient /ota space, cleaning /ota/*.deb and /ota/*.ddeb ...")
    cleanup_err = cleanup_remote_packages(host)
    if cleanup_err:
        return f"remote cleanup failed: {cleanup_err}"

    available, query_err = remote_available_bytes(host)
    if available is None:
        return f"failed to query /ota free space after cleanup: {query_err or 'unknown error'}"
    if available < required_bytes:
        return f"insufficient /ota space after cleanup: need {required_bytes} bytes, have {available} bytes"
    return None


def copy_with_retry_on_no_space(
    host: str,
    pkg: Path,
    slot: int,
    bar: TwoLineProgress,
) -> tuple[int, str, bool]:
    rc, output = rsync_to(pkg, f"{host}:/ota/", slot, bar)
    if rc == 0:
        return 0, f"[done] {pkg.name} -> {host}:/ota/", False
    if not is_no_space_error(output):
        return rc, f"rsync FAILED -> {host} (exit {rc})", False

    bar.update(slot, "No space left, cleaning /ota/*.deb and /ota/*.ddeb ...")
    cleanup_err = cleanup_remote_packages(host)
    if cleanup_err:
        return rc, f"rsync FAILED -> {host} (exit {rc}); cleanup failed: {cleanup_err}", True

    bar.update(slot, f"retry upload -> {host}:/ota/ ...")
    retry_rc, retry_output = rsync_to(pkg, f"{host}:/ota/", slot, bar)
    if retry_rc == 0:
        return 0, f"[done] {pkg.name} -> {host}:/ota/ (after cleanup retry)", True
    if is_no_space_error(retry_output):
        return retry_rc, f"rsync FAILED -> {host} (exit {retry_rc}, still no space after cleanup)", True
    return retry_rc, f"rsync FAILED -> {host} (exit {retry_rc}, retry failed)", True


def scp_worker(
    platform: str,
    robot_id: str,
    slot: int,
    bar: TwoLineProgress,
    deb: Path,
    ddeb: Path,
    out: dict[str, object],
) -> None:
    host = f"vita-{robot_id}-{platform}"
    packages = [deb, ddeb]
    required_bytes = sum(pkg.stat().st_size for pkg in packages)

    ssh_error = check_ssh_ready(host)
    if ssh_error:
        msg = f"ssh FAILED -> {host}: {ssh_error}"
        bar.update(slot, f"SSH failed: {ssh_error}")
        out.update({"deb": deb, "ddeb": ddeb, "rc": 255, "msg": msg})
        return

    space_err = ensure_remote_space(host, required_bytes, slot, bar)
    if space_err:
        bar.update(slot, "FAILED (insufficient /ota space)")
        out.update({"deb": deb, "ddeb": ddeb, "rc": 1, "msg": space_err})
        return

    messages: dict[str, str] = {}
    idx = 0
    restart_count = 0
    while idx < len(packages):
        pkg = packages[idx]
        bar.update(slot, f"uploading {pkg.name} -> {host}:/ota/ ...")
        rc, msg, cleaned = copy_with_retry_on_no_space(host, pkg, slot, bar)
        if rc != 0:
            bar.update(slot, f"FAILED ({pkg.name})")
            out.update({"deb": deb, "ddeb": ddeb, "rc": rc, "msg": msg})
            return

        messages[pkg.name] = msg
        if cleaned and idx > 0:
            restart_count += 1
            if restart_count > 3:
                fail_msg = f"upload FAILED -> {host} (cleanup kept invalidating earlier packages)"
                bar.update(slot, "FAILED (cleanup retry limit)")
                out.update({"deb": deb, "ddeb": ddeb, "rc": 1, "msg": fail_msg})
                return
            bar.update(slot, "cleanup removed earlier packages, restarting platform upload ...")
            messages.clear()
            idx = 0
            continue

        idx += 1

    msg = "; ".join(messages[pkg.name] for pkg in packages)
    bar.update(slot, f"[done] {deb.name} + {ddeb.name}")
    out.update({"deb": deb, "ddeb": ddeb, "rc": 0, "msg": msg})


def installed_version(host: str, pkg_name: str) -> str | None:
    """Return the installed version string if the package is fully installed, else None."""
    result = ssh_result(host, f"dpkg-query -W -f='${{Status}} ${{Version}}' {pkg_name} 2>/dev/null")
    if result.returncode != 0:
        return None
    # Expected: "install ok installed 1.0.0-202605061736+git3ddfd78d7"
    m = re.match(r"install ok installed (.+)", result.stdout.strip())
    return m.group(1) if m else None


def stream_proc_output(label: str, proc: subprocess.Popen[str]) -> threading.Thread | None:
    if proc.stdout is None:
        return None

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            log(label, line.rstrip())

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    return reader


def dpkg_worker(platform: str, robot_id: str, deb: Path, ddeb: Path, rc_out: list[int]) -> None:
    host = f"vita-{robot_id}-{platform}"
    label = platform.upper()

    # deb filename: <pkg-name>_<version>_<arch>.deb
    name_parts = deb.name.rsplit("_", 2)
    pkg_name = name_parts[0]
    pkg_version = name_parts[1] if len(name_parts) == 3 else ""

    if pkg_version:
        current = installed_version(host, pkg_name)
        if current == pkg_version:
            log(label, f"[skip] {pkg_name} {pkg_version} already installed")
            rc_out.append(0)
            return

    log(label, f"remount /app rw + dpkg -i /ota/{deb.name}")
    deb_proc = subprocess.Popen(
        ["ssh", *SSH_OPTIONS, host, f"mount -o remount,rw /app && dpkg -i /ota/{deb.name}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    log(label, f"extract /ota/{ddeb.name} -> {REMOTE_DBGSYM_DIR}")
    ddeb_proc = subprocess.Popen(
        [
            "ssh",
            *SSH_OPTIONS,
            host,
            (
                "mount -o remount,rw /app && "
                f"rm -rf {REMOTE_DBGSYM_DIR} && "
                f"mkdir -p {REMOTE_DBGSYM_DIR} && "
                f"dpkg-deb -x /ota/{ddeb.name} {REMOTE_DBGSYM_DIR}"
            ),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    readers = [stream_proc_output(label, deb_proc), stream_proc_output(label, ddeb_proc)]

    deb_proc.wait()
    ddeb_proc.wait()
    for reader in readers:
        if reader is not None:
            reader.join()

    rc_out.append(deb_proc.returncode or ddeb_proc.returncode)


def run_parallel(*items: tuple[Any, ...]) -> None:
    threads = [threading.Thread(target=fn, args=args, daemon=True) for fn, *args in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def main() -> None:
    parser = argparse.ArgumentParser(description="Deploy robot deb packages by ID.")
    parser.add_argument("id", help="Robot ID (e.g. 190)")
    parser.add_argument(
        "--deb-dir",
        default=str(DEFAULT_DEB_DIR),
        help="Deb/ddeb root directory (default: %(default)s)",
    )
    args = parser.parse_args()
    robot_id = args.id
    deb_root = Path(args.deb_dir).expanduser().resolve()

    # ── Locate debs and verify they share the same git commit ─────────────────
    try:
        s100_deb = find_latest_deb(deb_root, "s100")
        x5_deb = find_latest_deb(deb_root, "x5")
        s100_ddeb = find_latest_ddeb(deb_root, "s100")
        x5_ddeb = find_latest_ddeb(deb_root, "x5")
    except FileNotFoundError as e:
        log("ERR", str(e))
        sys.exit(1)

    s100_commit = extract_commit(s100_deb)
    x5_commit = extract_commit(x5_deb)
    if not s100_commit or s100_commit != x5_commit:
        log("ERR", f"commit mismatch — s100={s100_commit or '?'}  x5={x5_commit or '?'}")
        log("ERR", f"  s100: {s100_deb.name}")
        log("ERR", f"  x5:   {x5_deb.name}")
        sys.exit(1)

    log("INFO", f"commit : {s100_commit}")
    log("INFO", f"deb_dir: {deb_root}")
    log("INFO", f"s100   : {s100_deb.name}")
    log("INFO", f"s100 d : {s100_ddeb.name}")
    log("INFO", f"x5     : {x5_deb.name}")
    log("INFO", f"x5 d   : {x5_ddeb.name}")

    for label, host in (("S100", f"vita-{robot_id}-s100"), ("X5", f"vita-{robot_id}-x5")):
        sn = query_remote_sn(host)
        if sn:
            log(label, f"SN: {format_sn(sn)}")

    # ── Phase 1: copy debs ────────────────────────────────────────────────────
    bar = TwoLineProgress()
    bar.start()

    s100_out: dict[str, object] = {}
    x5_out: dict[str, object] = {}
    run_parallel(
        (scp_worker, "s100", robot_id, 0, bar, s100_deb, s100_ddeb, s100_out),
        (scp_worker, "x5",  robot_id, 1, bar, x5_deb,   x5_ddeb, x5_out),
    )
    bar.stop()

    # In TTY mode bar.update() never calls log(), so print the final check
    # result explicitly here. In non-TTY mode bar.update() already logged it.
    if bar.tty:
        for platform, o in (("S100", s100_out), ("X5", x5_out)):
            if "msg" in o:
                log(platform, str(o["msg"]))

    failed_scp = [p for p, o in (("s100", s100_out), ("x5", x5_out)) if o.get("rc", 1) != 0]
    if failed_scp:
        log("ERR", f"copy failed: {', '.join(failed_scp)}")
        sys.exit(1)

    # ── Phase 2: dpkg ─────────────────────────────────────────────────────────
    s100_rc: list[int] = []
    x5_rc: list[int] = []
    run_parallel(
        (dpkg_worker, "s100", robot_id, s100_out["deb"], s100_out["ddeb"], s100_rc),
        (dpkg_worker, "x5",  robot_id, x5_out["deb"],   x5_out["ddeb"], x5_rc),
    )

    failed_dpkg = [p for p, r in (("s100", s100_rc), ("x5", x5_rc)) if not r or r[0] != 0]
    if failed_dpkg:
        log("ERR", f"dpkg failed: {', '.join(failed_dpkg)}")
        sys.exit(1)

    # ── Phase 3: bms_test (runs on S100) ─────────────────────────────────────
    s100_host = f"vita-{robot_id}-s100"
    log("BMS ", f"bms_test -r 5000 on {s100_host}")
    proc = subprocess.Popen(
        ["ssh", *SSH_OPTIONS, s100_host, "source /app/script/env.sh && bms_test -r 5000"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if proc.stdout is not None:
        for line in proc.stdout:
            log("BMS", line.rstrip())
    proc.wait()
    if proc.returncode != 0:
        sys.exit(proc.returncode)


if __name__ == "__main__":
    main()
