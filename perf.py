#!/usr/bin/env python3
"""Collect remote perf data and generate flame graphs for robot processes."""

import argparse
import re
import shlex
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
PLATFORMS = ("s100", "x5")
REMOTE_FLAMEGRAPH_DIR = "/ota/FlameGraph"
REMOTE_DBGSYM_DIR = "/userdata/dbgsym"
REPO_ROOT = Path(__file__).resolve().parent

_lock = threading.Lock()


@dataclass(frozen=True)
class TargetProcess:
    platform: str
    host: str
    pid: str
    sn: str

    @property
    def sn_suffix(self) -> str:
        return self.sn[-7:] if len(self.sn) >= 7 else self.sn


@dataclass(frozen=True)
class ProfileResult:
    target: TargetProcess
    remote_data_path: str
    local_data_path: Path | None
    local_svg_path: Path
    remote_svg_path: str


def log(label: str, msg: str) -> None:
    with _lock:
        print(f"[{label:<4}] {msg}", flush=True)


def ssh_result(host: str, remote_cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["ssh", *SSH_OPTIONS, host, remote_cmd],
        capture_output=True,
        text=True,
    )


def ssh_error_message(result: subprocess.CompletedProcess[str]) -> str:
    message = (result.stderr or result.stdout).strip()
    return message or f"ssh exited with code {result.returncode}"


def check_ssh_ready(host: str) -> None:
    result = ssh_result(host, "true")
    if result.returncode != 0:
        raise RuntimeError(f"ssh FAILED -> {host}: {ssh_error_message(result)}")


def query_remote_sn(host: str) -> str | None:
    result = ssh_result(host, "sn=$(/app/efuse/query_sn | xargs); printf '%s\n' \"$sn\"")
    if result.returncode != 0:
        return None
    sn = result.stdout.strip()
    return sn or None


def sanitize_process_name(process_name: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "_", process_name).strip("_.-")
    return sanitized or "process"


def ensure_remote_perf(host: str) -> None:
    result = ssh_result(host, "command -v perf >/dev/null 2>&1")
    if result.returncode != 0:
        raise RuntimeError(f"perf not found on {host}")


def ensure_remote_flamegraph(host: str) -> None:
    check_cmd = (
        f"command -v perl >/dev/null 2>&1 && "
        f"test -x {shlex.quote(REMOTE_FLAMEGRAPH_DIR + '/flamegraph.pl')} && "
        f"test -x {shlex.quote(REMOTE_FLAMEGRAPH_DIR + '/stackcollapse-perf.pl')}"
    )
    result = ssh_result(host, check_cmd)
    if result.returncode == 0:
        return

    parent_dir = str(Path(REMOTE_FLAMEGRAPH_DIR).parent)
    clone_cmd = (
        f"mkdir -p {shlex.quote(parent_dir)} && "
        f"rm -rf {shlex.quote(REMOTE_FLAMEGRAPH_DIR)} && "
        f"git clone https://github.com/brendangregg/FlameGraph {shlex.quote(REMOTE_FLAMEGRAPH_DIR)}"
    )
    result = ssh_result(host, clone_cmd)
    if result.returncode != 0:
        raise RuntimeError(f"failed to clone FlameGraph on {host}: {ssh_error_message(result)}")


def make_pgrep_safe_pattern(pattern: str) -> str:
    match = re.search(r"[A-Za-z0-9]", pattern)
    if not match:
        return pattern
    idx = match.start()
    ch = pattern[idx]
    return f"{pattern[:idx]}[{ch}]{pattern[idx + 1:]}"


def find_remote_pids(host: str, pattern: str) -> list[str]:
    direct_pattern = shlex.quote(pattern)
    result = ssh_result(host, f"pgrep {direct_pattern} || true")
    if result.returncode not in (0, 1):
        raise RuntimeError(f"failed to query pids on {host}: {ssh_error_message(result)}")
    pids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if pids:
        return pids

    safe_pattern = shlex.quote(make_pgrep_safe_pattern(pattern))
    fallback = ssh_result(host, f"pgrep -f {safe_pattern} || true")
    if fallback.returncode not in (0, 1):
        raise RuntimeError(f"failed to query pids on {host}: {ssh_error_message(fallback)}")
    return [line.strip() for line in fallback.stdout.splitlines() if line.strip()]


def discover_targets(robot_id: str, process_name: str) -> list[TargetProcess]:
    targets: list[TargetProcess] = []
    for platform in PLATFORMS:
        host = f"vita-{robot_id}-{platform}"
        check_ssh_ready(host)
        pids = find_remote_pids(host, process_name)
        if not pids:
            log(platform.upper(), f"no process matched: {process_name}")
            continue
        if len(pids) > 1:
            raise RuntimeError(f"multiple pids matched on {host}: {', '.join(pids)}")
        sn = query_remote_sn(host) or "unknown"
        targets.append(TargetProcess(platform=platform, host=host, pid=pids[0], sn=sn))

    if not targets:
        raise RuntimeError(f"no process matched on s100 or x5: {process_name}")
    return targets


def cleanup_remote_perf_artifacts(host: str) -> None:
    cmd = "sh -lc 'rm -f /ota/perf_*.data /ota/*.folded /ota/*.perf /ota/*.svg'"
    result = ssh_result(host, cmd)
    if result.returncode != 0:
        raise RuntimeError(f"failed to cleanup old perf artifacts on {host}: {ssh_error_message(result)}")


def remote_available_bytes(host: str) -> int | None:
    result = ssh_result(host, "sh -lc \"df -B1 /ota | tail -n 1\"")
    if result.returncode != 0:
        return None
    match = re.search(r"\s(\d+)\s+\d+%\s+/ota$", result.stdout.strip())
    if match:
        return int(match.group(1))
    numbers = re.findall(r"\d+", result.stdout)
    return int(numbers[2]) if len(numbers) >= 3 else None


def ensure_remote_space(host: str, required_bytes: int) -> None:
    available = remote_available_bytes(host)
    if available is not None and available >= required_bytes:
        return
    cleanup_remote_perf_artifacts(host)
    available = remote_available_bytes(host)
    if available is None:
        raise RuntimeError(f"failed to query /ota free space on {host}")
    if available < required_bytes:
        raise RuntimeError(f"insufficient /ota space on {host}: need {required_bytes}, have {available}")


def run_perf_record(target: TargetProcess, process_label: str, duration: int, freq: int) -> str:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    remote_path = f"/ota/perf_{target.platform}_{process_label}_{timestamp}.data"
    cmd = (
        f"perf record -F {freq} -g -p {shlex.quote(target.pid)} "
        f"-o {shlex.quote(remote_path)} -- sleep {duration}"
    )
    log(target.platform.upper(), f"recording pid {target.pid} for {duration}s")
    result = ssh_result(target.host, cmd)
    if result.returncode != 0:
        raise RuntimeError(f"perf record failed on {target.host}: {ssh_error_message(result)}")
    return remote_path


def rsync_copy(src: str, dst: str) -> None:
    proc = subprocess.Popen(
        ["rsync", "-avzP", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=5", src, dst],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if proc.stdout is not None:
        for line in proc.stdout:
            stripped = line.rstrip()
            if stripped:
                log("RSYN", stripped)
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"rsync failed: {src} -> {dst}")


def remote_symbol_setup_cmd() -> str:
    debug_root = f"{REMOTE_DBGSYM_DIR}/usr/lib/debug"
    build_id_dir = f"{debug_root}/.build-id"
    build_id_cache = "$HOME/.debug/.build-id"

    return (
        f"if [ -d {shlex.quote(build_id_dir)} ]; then "
        f"mkdir -p \"{build_id_cache}\"; "
        f"cd {shlex.quote(build_id_dir)}; "
        "find . -type f -print | "
        "while IFS= read -r rel; do "
        f"dst=\"{build_id_cache}/${{rel#./}}\"; "
        "mkdir -p \"$(dirname \"$dst\")\"; "
        "ln -sf \"$PWD/${rel#./}\" \"$dst\"; "
        "done; "
        "fi; "
        f"if [ -d {shlex.quote(debug_root)} ]; then "
        f"cd {shlex.quote(debug_root)}; "
        "find . -type f ! -path './.build-id/*' -print | "
        "while IFS= read -r rel; do "
        f"dst={shlex.quote(REMOTE_DBGSYM_DIR)}/\"${{rel#./}}\"; "
        "mkdir -p \"$(dirname \"$dst\")\"; "
        "ln -sf \"$PWD/${rel#./}\" \"$dst\"; "
        "done; "
        "fi"
    )


def generate_remote_flamegraph(host: str, remote_data_path: str, remote_svg_path: str) -> None:
    remote_perf_text = f"{remote_svg_path}.perf"
    remote_folded = f"{remote_svg_path}.folded"
    flamegraph = f"{REMOTE_FLAMEGRAPH_DIR}/flamegraph.pl"
    stackcollapse = f"{REMOTE_FLAMEGRAPH_DIR}/stackcollapse-perf.pl"
    cmd = (
        "set -e; "
        f"{remote_symbol_setup_cmd()}; "
        f"perf script --symfs {shlex.quote(REMOTE_DBGSYM_DIR)} -i {shlex.quote(remote_data_path)} > {shlex.quote(remote_perf_text)}; "
        f"{shlex.quote(stackcollapse)} {shlex.quote(remote_perf_text)} > {shlex.quote(remote_folded)}; "
        f"{shlex.quote(flamegraph)} {shlex.quote(remote_folded)} > {shlex.quote(remote_svg_path)}; "
        f"rm -f {shlex.quote(remote_perf_text)} {shlex.quote(remote_folded)}"
    )
    result = ssh_result(host, f"sh -lc {shlex.quote(cmd)}")
    if result.returncode != 0:
        raise RuntimeError(f"remote flamegraph generation failed on {host}: {ssh_error_message(result)}")


def profile_target(
    target: TargetProcess,
    process_name: str,
    duration: int,
    freq: int,
    local_output_dir: Path,
) -> ProfileResult:
    process_label = sanitize_process_name(process_name)
    ensure_remote_perf(target.host)
    ensure_remote_flamegraph(target.host)
    ensure_remote_space(target.host, required_bytes=256 * 1024 * 1024)

    remote_data_path = run_perf_record(target, process_label, duration, freq)
    svg_name = f"{target.platform}_{process_label}_{target.sn_suffix}.svg"
    remote_svg_path = f"/ota/{svg_name}"
    generate_remote_flamegraph(target.host, remote_data_path, remote_svg_path)

    local_svg_path = local_output_dir / svg_name
    rsync_copy(f"{target.host}:{remote_svg_path}", str(local_svg_path))

    return ProfileResult(
        target=target,
        remote_data_path=remote_data_path,
        local_data_path=None,
        local_svg_path=local_svg_path,
        remote_svg_path=remote_svg_path,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect perf data and build flame graphs for robot processes.")
    parser.add_argument("robot_id", help="Robot ID, e.g. 213")
    parser.add_argument("process_name", help="Partial process name used with pgrep -f")
    parser.add_argument("--duration", type=int, default=30, help="Perf recording duration in seconds")
    parser.add_argument("--freq", type=int, default=99, help="Perf sampling frequency")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Local directory for perf.data and SVG outputs (default: repo-local timestamped directory)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    if args.output_dir:
        output_dir = Path(args.output_dir).expanduser().resolve()
    else:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_dir = REPO_ROOT / "perf_output" / f"{args.robot_id}_{sanitize_process_name(args.process_name)}_{timestamp}"
    output_dir.mkdir(parents=True, exist_ok=True)

    targets = discover_targets(args.robot_id, args.process_name)
    for target in targets:
        log(target.platform.upper(), f"pid={target.pid} sn={target.sn}")

    results: list[ProfileResult] = []
    for target in targets:
        results.append(
            profile_target(
                target=target,
                process_name=args.process_name,
                duration=args.duration,
                freq=args.freq,
                local_output_dir=output_dir,
            )
        )

    for result in results:
        label = result.target.platform.upper()
        log(label, f"remote perf.data: {result.remote_data_path}")
        log(label, f"local svg      : {result.local_svg_path}")
        log(label, f"remote svg     : {result.remote_svg_path}")

    log("INFO", f"local artifacts directory: {output_dir}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        log("ERR", str(exc))
        sys.exit(1)
