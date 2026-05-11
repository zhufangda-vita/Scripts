#!/usr/bin/env python3
"""Monitor system-wide and per-process metrics from /proc at fixed intervals."""

from __future__ import annotations

import argparse
import csv
import json
import math
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, TypeAlias


def os_sysconf(name: str, default: int) -> int:
    try:
        import os

        value = os.sysconf(name)
    except (AttributeError, ValueError, OSError):
        return default
    return int(value)


PROC_PATH = Path("/proc")
CLK_TCK = os_sysconf("SC_CLK_TCK", 100)


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    name: str


@dataclass(frozen=True)
class SystemSample:
    timestamp: float
    total_cpu_ticks: int
    idle_cpu_ticks: int
    mem_total_bytes: int
    mem_available_bytes: int
    disk_read_bytes: int
    disk_write_bytes: int
    page_faults: int
    major_page_faults: int


@dataclass(frozen=True)
class ProcessSample:
    timestamp: float
    pid: int
    name: str
    cpu_ticks: int
    rss_bytes: int
    read_bytes: int
    write_bytes: int
    minor_faults: int
    major_faults: int


@dataclass(frozen=True)
class HostMetadata:
    hostname: str
    sn: str


MetricValue: TypeAlias = str | int | float | None
MetricRow: TypeAlias = dict[str, MetricValue]


def read_host_metadata() -> HostMetadata:
    hostname = "x5" if Path("/usr/vita/bin/nat_forward.sh").is_file() else "s100"
    sn = ""
    query_sn_path = Path("/app/efuse/query_sn")
    if query_sn_path.is_file() and query_sn_path.stat().st_mode & 0o111:
        try:
            result = subprocess.run(
                [str(query_sn_path)],
                capture_output=True,
                check=False,
                text=True,
                timeout=2.0,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        else:
            if result.returncode == 0:
                sn = result.stdout.strip()
    return HostMetadata(hostname=hostname, sn=sn)


def default_output_suffix(output_format: str) -> str:
    if output_format == "text":
        return "txt"
    return output_format


def build_default_output_path(host_metadata: HostMetadata, output_format: str) -> str:
    timestamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    suffix = default_output_suffix(output_format)
    return f"metric_{host_metadata.hostname}_{host_metadata.sn}_{timestamp}.{suffix}"


def parse_multi_values(raw_values: list[str]) -> list[str]:
    values: list[str] = []
    for raw_value in raw_values:
        for item in raw_value.split(","):
            normalized = item.strip()
            if normalized:
                values.append(normalized)
    return values


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor memory, CPU, IO and page faults for the host and selected processes.",
    )
    parser.add_argument("--interval", type=float, default=1.0, help="Sampling interval in seconds (default: 1.0)")
    parser.add_argument(
        "--count",
        type=int,
        default=0,
        help="Number of samples to collect; 0 means run forever and is the default",
    )
    parser.add_argument(
        "--pid",
        action="append",
        default=[],
        metavar="PID[,PID...]",
        help="PID list to monitor; repeat the flag or use comma-separated values",
    )
    parser.add_argument(
        "--name",
        action="append",
        default=[],
        metavar="NAME[,NAME...]",
        help="Process name list to monitor by exact comm/executable basename; repeat or comma-separate",
    )
    parser.add_argument(
        "--no-global",
        action="store_true",
        help="Disable system-wide metrics and only print per-process metrics",
    )
    parser.add_argument(
        "--format",
        choices=["text", "jsonl", "csv"],
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output file path; use '-' for stdout, or omit to auto-generate a metrics file path",
    )
    args = parser.parse_args()
    try:
        args.pid = [int(value) for value in parse_multi_values(args.pid)]
    except ValueError as exc:
        parser.error(f"invalid PID value: {exc}")
    args.name = parse_multi_values(args.name)
    return args


def read_proc_file(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def read_system_sample(timestamp: float) -> SystemSample:
    total_cpu_ticks, idle_cpu_ticks = read_cpu_ticks()
    mem_total_bytes, mem_available_bytes = read_meminfo()
    disk_read_bytes, disk_write_bytes = read_disk_bytes()
    page_faults, major_page_faults = read_vmstat_page_faults()
    return SystemSample(
        timestamp=timestamp,
        total_cpu_ticks=total_cpu_ticks,
        idle_cpu_ticks=idle_cpu_ticks,
        mem_total_bytes=mem_total_bytes,
        mem_available_bytes=mem_available_bytes,
        disk_read_bytes=disk_read_bytes,
        disk_write_bytes=disk_write_bytes,
        page_faults=page_faults,
        major_page_faults=major_page_faults,
    )


def read_cpu_ticks() -> tuple[int, int]:
    first_line = read_proc_file(PROC_PATH / "stat").splitlines()[0]
    fields = first_line.split()
    cpu_fields = [int(value) for value in fields[1:]]
    total = sum(cpu_fields)
    idle = cpu_fields[3] + (cpu_fields[4] if len(cpu_fields) > 4 else 0)
    return total, idle


def read_meminfo() -> tuple[int, int]:
    values: dict[str, int] = {}
    for line in read_proc_file(PROC_PATH / "meminfo").splitlines():
        key, raw_value = line.split(":", 1)
        value_str = raw_value.strip().split()[0]
        values[key] = int(value_str) * 1024
    return values["MemTotal"], values.get("MemAvailable", values.get("MemFree", 0))


def read_disk_bytes() -> tuple[int, int]:
    read_sectors = 0
    write_sectors = 0
    for line in read_proc_file(PROC_PATH / "diskstats").splitlines():
        fields = line.split()
        if len(fields) < 14:
            continue
        device_name = fields[2]
        if device_name.startswith(("loop", "ram", "dm-")):
            continue
        read_sectors += int(fields[5])
        write_sectors += int(fields[9])
    sector_size = 512
    return read_sectors * sector_size, write_sectors * sector_size


def read_vmstat_page_faults() -> tuple[int, int]:
    values: dict[str, int] = {}
    for line in read_proc_file(PROC_PATH / "vmstat").splitlines():
        key, value = line.split()
        if key in {"pgfault", "pgmajfault"}:
            values[key] = int(value)
    return values.get("pgfault", 0), values.get("pgmajfault", 0)


def iter_processes() -> Iterable[ProcessIdentity]:
    for entry in PROC_PATH.iterdir():
        if not entry.is_dir() or not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            comm = read_proc_file(entry / "comm").strip()
        except OSError:
            continue
        yield ProcessIdentity(pid=pid, name=comm)


def resolve_processes(explicit_pids: list[int], names: list[str]) -> list[ProcessIdentity]:
    identities: dict[int, ProcessIdentity] = {}
    target_names = set(names)
    for process in iter_processes():
        if process.pid in explicit_pids:
            identities[process.pid] = process
            continue
        if target_names and process.name in target_names:
            identities[process.pid] = process
            continue
        if target_names:
            cmdline_name = read_process_cmd_basename(process.pid)
            if cmdline_name and cmdline_name in target_names:
                identities[process.pid] = ProcessIdentity(pid=process.pid, name=cmdline_name)
    for pid in explicit_pids:
        identities.setdefault(pid, ProcessIdentity(pid=pid, name=read_process_name(pid) or "<unknown>"))
    return sorted(identities.values(), key=lambda item: item.pid)


def read_process_cmd_basename(pid: int) -> Optional[str]:
    try:
        raw = (PROC_PATH / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    first = raw.split(b"\0", 1)[0].decode("utf-8", errors="replace").strip()
    if not first:
        return None
    return Path(first).name


def read_process_name(pid: int) -> Optional[str]:
    try:
        return read_proc_file(PROC_PATH / str(pid) / "comm").strip()
    except OSError:
        return None


def read_process_sample(identity: ProcessIdentity, timestamp: float) -> Optional[ProcessSample]:
    proc_dir = PROC_PATH / str(identity.pid)
    try:
        stat_fields = read_proc_file(proc_dir / "stat").split()
        status_text = read_proc_file(proc_dir / "status")
        io_text = read_proc_file(proc_dir / "io")
    except OSError:
        return None

    rss_bytes = parse_status_value(status_text, "VmRSS") * 1024
    read_bytes = parse_io_value(io_text, "read_bytes")
    write_bytes = parse_io_value(io_text, "write_bytes")
    return ProcessSample(
        timestamp=timestamp,
        pid=identity.pid,
        name=identity.name,
        cpu_ticks=int(stat_fields[13]) + int(stat_fields[14]),
        rss_bytes=rss_bytes,
        read_bytes=read_bytes,
        write_bytes=write_bytes,
        minor_faults=int(stat_fields[9]),
        major_faults=int(stat_fields[11]),
    )


def parse_status_value(status_text: str, key: str) -> int:
    prefix = f"{key}:"
    for line in status_text.splitlines():
        if line.startswith(prefix):
            return int(line.split()[1])
    return 0


def parse_io_value(io_text: str, key: str) -> int:
    prefix = f"{key}:"
    for line in io_text.splitlines():
        if line.startswith(prefix):
            return int(line.split()[1])
    return 0


def build_system_row(current: SystemSample, previous: Optional[SystemSample], host_metadata: HostMetadata) -> MetricRow:
    interval = current.timestamp - previous.timestamp if previous else math.nan
    total_delta = current.total_cpu_ticks - previous.total_cpu_ticks if previous else 0
    idle_delta = current.idle_cpu_ticks - previous.idle_cpu_ticks if previous else 0
    cpu_pct = ((total_delta - idle_delta) / total_delta * 100.0) if total_delta > 0 else math.nan
    used_bytes = current.mem_total_bytes - current.mem_available_bytes
    read_bps = ((current.disk_read_bytes - previous.disk_read_bytes) / interval) if previous and interval > 0 else math.nan
    write_bps = ((current.disk_write_bytes - previous.disk_write_bytes) / interval) if previous and interval > 0 else math.nan
    faults_ps = ((current.page_faults - previous.page_faults) / interval) if previous and interval > 0 else math.nan
    major_faults_ps = ((current.major_page_faults - previous.major_page_faults) / interval) if previous and interval > 0 else math.nan
    return {
        "scope": "global",
        "hostname": host_metadata.hostname,
        "sn": host_metadata.sn,
        "timestamp": round(current.timestamp, 3),
        "interval_sec": round(interval, 3) if previous else None,
        "cpu_pct": round_or_none(cpu_pct),
        "memory_used_bytes": used_bytes,
        "memory_total_bytes": current.mem_total_bytes,
        "memory_used_pct": round_or_none(used_bytes / current.mem_total_bytes * 100.0),
        "read_bytes_per_sec": round_or_none(read_bps),
        "write_bytes_per_sec": round_or_none(write_bps),
        "page_faults_per_sec": round_or_none(faults_ps),
        "major_page_faults_per_sec": round_or_none(major_faults_ps),
    }


def build_process_row(
    current: ProcessSample,
    previous: Optional[ProcessSample],
    host_metadata: HostMetadata,
) -> MetricRow:
    interval = current.timestamp - previous.timestamp if previous else math.nan
    cpu_pct = ((current.cpu_ticks - previous.cpu_ticks) / (CLK_TCK * interval) * 100.0) if previous and interval > 0 else math.nan
    read_bps = ((current.read_bytes - previous.read_bytes) / interval) if previous and interval > 0 else math.nan
    write_bps = ((current.write_bytes - previous.write_bytes) / interval) if previous and interval > 0 else math.nan
    minor_faults_ps = ((current.minor_faults - previous.minor_faults) / interval) if previous and interval > 0 else math.nan
    major_faults_ps = ((current.major_faults - previous.major_faults) / interval) if previous and interval > 0 else math.nan
    return {
        "scope": "process",
        "hostname": host_metadata.hostname,
        "sn": host_metadata.sn,
        "timestamp": round(current.timestamp, 3),
        "interval_sec": round(interval, 3) if previous else None,
        "pid": current.pid,
        "name": current.name,
        "cpu_pct": round_or_none(cpu_pct),
        "memory_rss_bytes": current.rss_bytes,
        "read_bytes_per_sec": round_or_none(read_bps),
        "write_bytes_per_sec": round_or_none(write_bps),
        "minor_page_faults_per_sec": round_or_none(minor_faults_ps),
        "major_page_faults_per_sec": round_or_none(major_faults_ps),
    }


def round_or_none(value: float, digits: int = 2) -> Optional[float]:
    if math.isnan(value) or math.isinf(value):
        return None
    return round(value, digits)


class Emitter:
    def __init__(self, output_format: str, output_path: str) -> None:
        self.output_format = output_format
        self.output_path = output_path
        self.stream = sys.stdout if output_path == "-" else open(output_path, "w", encoding="utf-8", newline="")
        self.csv_writer: Optional[csv.DictWriter[str]] = None

    def close(self) -> None:
        if self.stream is not sys.stdout:
            self.stream.close()

    def emit(self, rows: list[MetricRow]) -> None:
        if not rows:
            return
        if self.output_format == "jsonl":
            for row in rows:
                self.stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.stream.flush()
            return
        if self.output_format == "csv":
            if self.csv_writer is None:
                fieldnames = sorted({key for row in rows for key in row.keys()})
                self.csv_writer = csv.DictWriter(self.stream, fieldnames=fieldnames)
                self.csv_writer.writeheader()
            for row in rows:
                self.csv_writer.writerow(row)
            self.stream.flush()
            return
        for row in rows:
            self.stream.write(format_text_row(row) + "\n")
        self.stream.flush()


def format_text_row(row: MetricRow) -> str:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float_value(row["timestamp"])))
    if row["scope"] == "global":
        return (
            f"[{timestamp}] GLOBAL "
            f"cpu={format_float(row.get('cpu_pct'))}% "
            f"mem={format_bytes(int_value(row['memory_used_bytes']))}/{format_bytes(int_value(row['memory_total_bytes']))} "
            f"({format_float(row.get('memory_used_pct'))}%) "
            f"io_r={format_bytes_per_sec(row.get('read_bytes_per_sec'))} "
            f"io_w={format_bytes_per_sec(row.get('write_bytes_per_sec'))} "
            f"pf={format_float(row.get('page_faults_per_sec'))}/s "
            f"majpf={format_float(row.get('major_page_faults_per_sec'))}/s"
        )
    return (
        f"[{timestamp}] PID={row['pid']} NAME={row['name']} "
        f"cpu={format_float(row.get('cpu_pct'))}% "
        f"rss={format_bytes(int_value(row['memory_rss_bytes']))} "
        f"io_r={format_bytes_per_sec(row.get('read_bytes_per_sec'))} "
        f"io_w={format_bytes_per_sec(row.get('write_bytes_per_sec'))} "
        f"pf={format_float(row.get('minor_page_faults_per_sec'))}/s "
        f"majpf={format_float(row.get('major_page_faults_per_sec'))}/s"
    )


def float_value(value: MetricValue) -> float:
    if isinstance(value, (float, int)):
        return float(value)
    raise TypeError(f"Expected numeric value, got {value!r}")


def int_value(value: MetricValue) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    raise TypeError(f"Expected integer-compatible value, got {value!r}")


def format_float(value: MetricValue) -> str:
    if value is None:
        return "n/a"
    return f"{float_value(value):.2f}"


def format_bytes(value: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    number = float(value)
    for unit in units:
        if number < 1024.0 or unit == units[-1]:
            return f"{number:.1f}{unit}"
        number /= 1024.0
    return f"{number:.1f}TiB"


def format_bytes_per_sec(value: MetricValue) -> str:
    if value is None:
        return "n/a"
    return f"{format_bytes(int(float_value(value)))}/s"


def main() -> int:
    args = parse_args()
    if args.interval <= 0:
        print("--interval must be > 0", file=sys.stderr)
        return 2
    if args.count < 0:
        print("--count must be >= 0", file=sys.stderr)
        return 2

    host_metadata = read_host_metadata()
    output_path = args.output if args.output is not None else build_default_output_path(host_metadata, args.format)
    emitter = Emitter(args.format, output_path)
    if output_path == "-":
        print("Writing metrics to stdout", file=sys.stderr)
    else:
        print(f"Writing metrics to {Path(output_path).resolve()}", file=sys.stderr)
    previous_system: Optional[SystemSample] = None
    previous_processes: dict[int, ProcessSample] = {}
    sample_index = 0

    try:
        while args.count == 0 or sample_index < args.count:
            started_at = time.time()
            rows: list[MetricRow] = []

            if not args.no_global:
                current_system = read_system_sample(started_at)
                rows.append(build_system_row(current_system, previous_system, host_metadata))
                previous_system = current_system

            for identity in resolve_processes(args.pid, args.name):
                current_process = read_process_sample(identity, started_at)
                if current_process is None:
                    continue
                rows.append(build_process_row(current_process, previous_processes.get(identity.pid), host_metadata))
                previous_processes[identity.pid] = current_process

            emitter.emit(rows)
            sample_index += 1

            elapsed = time.time() - started_at
            if args.count == 0 or sample_index < args.count:
                remaining = args.interval - elapsed
                if remaining > 0:
                    time.sleep(remaining)
    except KeyboardInterrupt:
        return 130
    finally:
        emitter.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())