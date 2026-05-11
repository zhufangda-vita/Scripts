#!/usr/bin/env python3
# pyright: reportUnknownArgumentType=false, reportUnknownMemberType=false, reportUnknownParameterType=false, reportUnknownVariableType=false
"""Plot human-readable dashboards from monitor_metrics.py JSONL output."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, cast

os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.ticker import FuncFormatter, MaxNLocator


MetricRow = dict[str, Any]
AxisFormatter = Callable[[float, int | None], str]


@dataclass(frozen=True)
class MetricFile:
    path: Path
    label: str
    rows: list[MetricRow]
    hostname: str
    sn: str

    @property
    def global_rows(self) -> list[MetricRow]:
        return [row for row in self.rows if row.get("scope") == "global"]

    @property
    def process_rows(self) -> list[MetricRow]:
        return [row for row in self.rows if row.get("scope") == "process"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Visualize jsonl metrics produced by tools/scripts/monitor_metrics.py.",
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="Input .jsonl files. Defaults to s100_metric.jsonl and x5_metric.jsonl when present.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path("metric_plots"),
        help="Directory for generated PNG files (default: metric_plots)",
    )
    parser.add_argument(
        "--prefix",
        default="",
        help="Optional filename prefix for generated plots.",
    )
    parser.add_argument(
        "--title",
        default="VITA Robot Metrics",
        help="Title prefix shown on generated figures.",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=140,
        help="PNG DPI (default: 140)",
    )
    return parser.parse_args()


def default_input_files() -> list[Path]:
    metric_candidates = sorted(Path.cwd().glob("metric_*.jsonl"))
    if metric_candidates:
        return metric_candidates
    legacy_candidates = [Path("s100_metric.jsonl"), Path("x5_metric.jsonl")]
    return [path for path in legacy_candidates if path.exists()]


def read_jsonl(path: Path) -> list[MetricRow]:
    rows: list[MetricRow] = []
    with path.open("r", encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                raw_row = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"skip invalid JSON in {path}:{line_no}: {exc}", file=sys.stderr)
                continue
            if isinstance(raw_row, dict) and is_number(raw_row.get("timestamp")):
                row = cast(MetricRow, raw_row)
                rows.append(row)
    rows.sort(key=lambda item: float(item["timestamp"]))
    return rows


def label_for_path(path: Path) -> str:
    name = path.stem
    return name[:-7] if name.endswith("_metric") else name


def metric_hostname(rows: list[MetricRow]) -> str:
    for row in rows:
        hostname = row.get("hostname")
        if isinstance(hostname, str) and hostname:
            return hostname
    return ""


def metric_sn(rows: list[MetricRow]) -> str:
    for row in rows:
        sn = row.get("sn")
        if isinstance(sn, str) and sn:
            return sn
    return ""


def label_for_metrics(path: Path, rows: list[MetricRow]) -> str:
    hostname = metric_hostname(rows)
    sn = metric_sn(rows)
    if hostname and sn:
        return f"{hostname} ({sn})"
    if hostname:
        return hostname
    return label_for_path(path)


def output_stem(metric_file: MetricFile) -> str:
    if metric_file.hostname and metric_file.sn:
        return f"{metric_file.hostname}_{metric_file.sn}"
    if metric_file.hostname:
        return metric_file.hostname
    return metric_file.path.stem.replace(" ", "_")


def comparison_label(metric_file: MetricFile, host_counts: dict[str, int]) -> str:
    if metric_file.hostname and host_counts.get(metric_file.hostname, 0) == 1:
        return metric_file.hostname
    if metric_file.hostname and metric_file.sn:
        return f"{metric_file.hostname} ({metric_file.sn})"
    return metric_file.label


def normalize_axes(axes_obj: Any) -> list[Axes]:
    if isinstance(axes_obj, Axes):
        return [axes_obj]
    flat = getattr(axes_obj, "flat", None)
    if flat is not None:
        return [cast(Axes, axis) for axis in flat]
    return [cast(Axes, axis) for axis in cast(Iterable[Any], axes_obj)]


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def first_timestamp(files: list[MetricFile]) -> float:
    timestamps = [float(row["timestamp"]) for metric_file in files for row in metric_file.rows]
    return min(timestamps)


def series(rows: list[MetricRow], key: str, base_timestamp: float) -> tuple[list[float], list[float]]:
    points = [
        (float(row["timestamp"]) - base_timestamp, float(row[key]))
        for row in rows
        if is_number(row.get(key))
    ]
    if not points:
        return [], []
    xs, ys = zip(*points)
    return list(xs), list(ys)


def format_elapsed(seconds: float, _pos: int | None = None) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = seconds / 60.0
    if minutes < 60:
        return f"{minutes:.1f}m" if minutes < 10 else f"{minutes:.0f}m"
    hours = minutes / 60.0
    return f"{hours:.1f}h"


def format_bytes(value: float, _pos: int | None = None) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    number = float(value)
    for unit in units:
        if abs(number) < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{number:.0f} {unit}"
            return f"{number:.1f} {unit}" if abs(number) < 10 else f"{number:.0f} {unit}"
        number /= 1024.0
    return f"{number:.1f} TiB"


def format_bytes_per_sec(value: float, pos: int | None = None) -> str:
    return f"{format_bytes(value, pos)}/s"


def format_rate(value: float, _pos: int | None = None) -> str:
    abs_value = abs(value)
    if abs_value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M/s"
    if abs_value >= 1_000:
        return f"{value / 1_000:.1f}k/s"
    return f"{value:.0f}/s"


def format_percent(value: float, _pos: int | None = None) -> str:
    return f"{value:.0f}%"


def style_axis(ax: Axes, ylabel: str, formatter: AxisFormatter | None = None) -> None:
    ax.set_ylabel(ylabel)
    ax.grid(True, color="#d7dce2", linewidth=0.7, alpha=0.8)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.xaxis.set_major_formatter(FuncFormatter(format_elapsed))
    ax.xaxis.set_major_locator(MaxNLocator(nbins=8))
    ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
    if formatter:
        ax.yaxis.set_major_formatter(FuncFormatter(formatter))


def style_twin_axis(ax: Axes, ylabel: str, formatter: AxisFormatter | None = None) -> None:
    ax.set_ylabel(ylabel)
    ax.spines["top"].set_visible(False)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
    if formatter:
        ax.yaxis.set_major_formatter(FuncFormatter(formatter))


def plot_line(
    ax: Axes,
    rows: list[MetricRow],
    key: str,
    base_timestamp: float,
    label: str,
    *,
    scale: float = 1.0,
) -> bool:
    xs, ys = series(rows, key, base_timestamp)
    if not xs:
        return False
    ax.plot(xs, [value * scale for value in ys], linewidth=1.8, label=label)
    return True


def plot_dashboard(metric_file: MetricFile, base_timestamp: float, output_path: Path, title: str, dpi: int) -> None:
    process_groups = group_processes(metric_file.process_rows)
    has_process = bool(process_groups)
    row_count = 4 + (4 * len(process_groups) if has_process else 0)
    fig, axes = plt.subplots(row_count, 1, figsize=(15, 2.65 * row_count), sharex=True, constrained_layout=True)
    axes_list = normalize_axes(axes)

    global_rows = metric_file.global_rows
    plot_line(axes_list[0], global_rows, "cpu_pct", base_timestamp, "global cpu")
    axes_list[0].set_ylim(bottom=0)
    style_axis(axes_list[0], "CPU", format_percent)

    plot_line(axes_list[1], global_rows, "memory_used_bytes", base_timestamp, "used")
    plot_line(axes_list[1], global_rows, "memory_total_bytes", base_timestamp, "total")
    style_axis(axes_list[1], "Memory", format_bytes)

    plot_dual_axis(
        axes_list[2],
        global_rows,
        "read_bytes_per_sec",
        "read",
        global_rows,
        "write_bytes_per_sec",
        "write",
        base_timestamp,
        left_ylabel="Disk read",
        right_ylabel="Disk write",
        formatter=format_bytes_per_sec,
    )

    plot_line(axes_list[3], global_rows, "page_faults_per_sec", base_timestamp, "minor+major")
    plot_line(axes_list[3], global_rows, "major_page_faults_per_sec", base_timestamp, "major")
    axes_list[3].set_ylim(bottom=0)
    style_axis(axes_list[3], "Page faults", format_rate)

    next_axis = 4
    for process_label, process_rows in process_groups.items():
        plot_line(axes_list[next_axis], process_rows, "cpu_pct", base_timestamp, process_label)
        axes_list[next_axis].set_ylim(bottom=0)
        style_axis(axes_list[next_axis], f"{process_label}\nCPU", format_percent)
        next_axis += 1

        plot_line(axes_list[next_axis], process_rows, "memory_rss_bytes", base_timestamp, process_label)
        style_axis(axes_list[next_axis], f"{process_label}\nRSS", format_bytes)
        next_axis += 1

        plot_dual_axis(
            axes_list[next_axis],
            process_rows,
            "read_bytes_per_sec",
            "read",
            process_rows,
            "write_bytes_per_sec",
            "write",
            base_timestamp,
            left_ylabel=f"{process_label}\nread",
            right_ylabel="write",
            formatter=format_bytes_per_sec,
        )
        next_axis += 1

        plot_dual_axis(
            axes_list[next_axis],
            process_rows,
            "minor_page_faults_per_sec",
            "minor",
            process_rows,
            "major_page_faults_per_sec",
            "major",
            base_timestamp,
            left_ylabel=f"{process_label}\nminor faults",
            right_ylabel="major faults",
            formatter=format_rate,
        )
        next_axis += 1

    for ax in axes_list:
        if ax.get_legend() is not None:
            continue
        handles, _labels = ax.get_legend_handles_labels()
        if handles:
            ax.legend(loc="upper left", ncol=min(4, len(handles)), fontsize=8, frameon=False)

    start_label = datetime.fromtimestamp(base_timestamp).strftime("%Y-%m-%d %H:%M:%S")
    details = metric_file.label
    if metric_file.hostname and metric_file.sn:
        details = f"{metric_file.hostname}   sn={metric_file.sn}"
    fig.suptitle(f"{title}: {details}   start={start_label}", fontsize=14)
    axes_list[-1].set_xlabel("Elapsed time")
    fig.savefig(output_path, dpi=dpi)
    plt.close(fig)


def group_processes(rows: list[MetricRow]) -> dict[str, list[MetricRow]]:
    grouped: dict[str, list[MetricRow]] = defaultdict(list)
    for row in rows:
        pid = row.get("pid", "?")
        name = row.get("name", "process")
        grouped[f"{name} pid={pid}"].append(row)
    return dict(sorted(grouped.items()))


def plot_process_metric(
    ax: Axes,
    groups: dict[str, list[MetricRow]],
    key: str,
    base_timestamp: float,
    *,
    suffix: str = "",
    linestyle: str = "-",
) -> None:
    for label, rows in groups.items():
        xs, ys = series(rows, key, base_timestamp)
        if xs:
            ax.plot(xs, ys, linewidth=1.5, linestyle=linestyle, label=f"{label}{suffix}")


def plot_dual_axis(
    left_ax: Axes,
    left_rows: list[MetricRow],
    left_key: str,
    left_label: str,
    right_rows: list[MetricRow],
    right_key: str,
    right_label: str,
    base_timestamp: float,
    *,
    left_ylabel: str,
    right_ylabel: str,
    formatter: AxisFormatter,
) -> None:
    right_ax = left_ax.twinx()
    left_xs, left_ys = series(left_rows, left_key, base_timestamp)
    right_xs, right_ys = series(right_rows, right_key, base_timestamp)
    if left_xs:
        left_ax.plot(left_xs, left_ys, linewidth=1.8, color="#1f77b4", label=left_label)
    if right_xs:
        right_ax.plot(right_xs, right_ys, linewidth=1.8, color="#d62728", label=right_label)
    left_ax.set_ylim(bottom=0)
    right_ax.set_ylim(bottom=0)
    style_axis(left_ax, left_ylabel, formatter)
    style_twin_axis(right_ax, right_ylabel, formatter)
    handles, labels = left_ax.get_legend_handles_labels()
    right_handles, right_labels = right_ax.get_legend_handles_labels()
    handles.extend(right_handles)
    labels.extend(right_labels)
    if handles:
        left_ax.legend(handles, labels, loc="upper left", ncol=min(4, len(handles)), fontsize=8, frameon=False)


def plot_global_comparison(files: list[MetricFile], base_timestamp: float, output_path: Path, title: str, dpi: int) -> None:
    fig, axes = plt.subplots(4, 1, figsize=(15, 10.5), sharex=True, constrained_layout=True)
    axes_list = normalize_axes(axes)
    metrics: list[tuple[str, str, AxisFormatter]] = [
        ("cpu_pct", "CPU", format_percent),
        ("memory_used_pct", "Memory used", format_percent),
        ("write_bytes_per_sec", "Disk write", format_bytes_per_sec),
        ("page_faults_per_sec", "Page faults", format_rate),
    ]
    host_counts: dict[str, int] = defaultdict(int)
    for metric_file in files:
        if metric_file.hostname:
            host_counts[metric_file.hostname] += 1

    for ax, (key, ylabel, formatter) in zip(axes_list, metrics):
        for metric_file in files:
            plot_line(ax, metric_file.global_rows, key, base_timestamp, comparison_label(metric_file, host_counts))
        ax.set_ylim(bottom=0)
        style_axis(ax, ylabel, formatter)
        handles, _labels = ax.get_legend_handles_labels()
        if handles:
            ax.legend(loc="upper left", ncol=min(4, len(handles)), fontsize=8, frameon=False)
    fig.suptitle(f"{title}: global comparison", fontsize=14)
    axes_list[-1].set_xlabel("Elapsed time")
    fig.savefig(output_path, dpi=dpi)
    plt.close(fig)


def main() -> int:
    args = parse_args()
    input_files = args.files or default_input_files()
    if not input_files:
        print("No input files. Pass .jsonl files or run from a directory containing s100_metric.jsonl/x5_metric.jsonl.", file=sys.stderr)
        return 2

    metric_files: list[MetricFile] = []
    for path in input_files:
        rows = read_jsonl(path)
        if not rows:
            print(f"skip empty metrics file: {path}", file=sys.stderr)
            continue
        hostname = metric_hostname(rows)
        sn = metric_sn(rows)
        metric_files.append(
            MetricFile(
                path=path,
                label=label_for_metrics(path, rows),
                rows=rows,
                hostname=hostname,
                sn=sn,
            )
        )
    if not metric_files:
        print("No valid metric rows found.", file=sys.stderr)
        return 2

    args.output_dir.mkdir(parents=True, exist_ok=True)
    base_timestamp = first_timestamp(metric_files)
    written: list[Path] = []
    for metric_file in metric_files:
        output_path = args.output_dir / f"{args.prefix}{output_stem(metric_file)}_dashboard.png"
        plot_dashboard(metric_file, base_timestamp, output_path, args.title, args.dpi)
        written.append(output_path)

    if len(metric_files) > 1:
        output_path = args.output_dir / f"{args.prefix}global_comparison.png"
        plot_global_comparison(metric_files, base_timestamp, output_path, args.title, args.dpi)
        written.append(output_path)

    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
