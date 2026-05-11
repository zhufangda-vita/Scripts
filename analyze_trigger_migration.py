#!/usr/bin/env python3
# pyright: reportUnknownArgumentType=false, reportUnknownMemberType=false, reportUnknownParameterType=false, reportUnknownVariableType=false
"""Analyze trigger_data_sa migration metrics and generate comparison plots/summaries."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.ticker import FuncFormatter, MaxNLocator


MetricRow = dict[str, Any]


OVERALL_METRICS: list[tuple[str, str]] = [
    ("cpu_pct", "CPU %"),
    ("memory_used_pct", "Memory Used %"),
    ("write_bytes_per_sec", "Write B/s"),
    ("page_faults_per_sec", "Page Faults/s"),
]

TRIGGER_METRICS: list[tuple[str, str]] = [
    ("cpu_pct", "CPU %"),
    ("memory_rss_bytes", "RSS Bytes"),
    ("write_bytes_per_sec", "Write B/s"),
    ("minor_page_faults_per_sec", "Minor Faults/s"),
]


@dataclass(frozen=True)
class RunData:
    phase: str
    host: str
    sn: str
    path: Path
    rows: list[MetricRow]

    @property
    def global_rows(self) -> list[MetricRow]:
        return [row for row in self.rows if row.get("scope") == "global"]

    def process_rows(self, process_name: str) -> list[MetricRow]:
        return [row for row in self.rows if row.get("scope") == "process" and row.get("name") == process_name]


@dataclass(frozen=True)
class SummaryStat:
    count: int
    mean: float
    median: float
    p99: float
    p999: float
    max: float


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Analyze before/after profiling metrics and generate comparison plots/summaries.")
    parser.add_argument("--before-dir", type=Path, default=Path("metric_plots_master"), help="Directory with pre-migration jsonl files")
    parser.add_argument("--after-dir", type=Path, default=Path("metric_plots_s100_migrate"), help="Directory with post-migration jsonl files")
    parser.add_argument("--output-dir", type=Path, default=Path("metric_migration_analysis"), help="Directory for generated reports")
    parser.add_argument("--report-title", default="Trigger Migration Analysis", help="Top-level report title")
    parser.add_argument("--subject-process", default="trigger_data_sa", help="Process name for the focused process comparison section")
    parser.add_argument("--subject-before-host", default="x5", help="Host to use for the focused process comparison in before-dir")
    parser.add_argument("--subject-after-host", default="s100", help="Host to use for the focused process comparison in after-dir")
    parser.add_argument("--dpi", type=int, default=140, help="PNG dpi")
    return parser.parse_args()


def read_jsonl(path: Path) -> list[MetricRow]:
    rows: list[MetricRow] = []
    with path.open("r", encoding="utf-8") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            raw_row = json.loads(line)
            if isinstance(raw_row, dict) and isinstance(raw_row.get("timestamp"), (int, float)):
                rows.append(raw_row)
    rows.sort(key=lambda row: float(row["timestamp"]))
    return rows


def load_phase_runs(phase: str, directory: Path) -> dict[str, RunData]:
    runs: dict[str, RunData] = {}
    for path in sorted(directory.glob("*.jsonl")):
        rows = read_jsonl(path)
        if not rows:
            continue
        host = first_string(rows, "hostname") or infer_host_from_path(path)
        sn = first_string(rows, "sn")
        if not host:
            continue
        runs[host] = RunData(phase=phase, host=host, sn=sn, path=path, rows=rows)
    return runs


def infer_host_from_path(path: Path) -> str:
    stem = path.stem.lower()
    for host in ("x5", "s100"):
        if host in stem:
            return host
    return ""


def first_string(rows: list[MetricRow], key: str) -> str:
    for row in rows:
        value = row.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def numeric_values(rows: list[MetricRow], key: str) -> list[float]:
    values: list[float] = []
    for row in rows:
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
            values.append(float(value))
    return values


def percentile(values: list[float], percent: float) -> float:
    if not values:
        return math.nan
    sorted_values = sorted(values)
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * percent / 100.0
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def summarize_metric(rows: list[MetricRow], key: str) -> SummaryStat:
    values = numeric_values(rows, key)
    if not values:
        return SummaryStat(0, math.nan, math.nan, math.nan, math.nan, math.nan)
    sorted_values = sorted(values)
    count = len(sorted_values)
    mean = sum(sorted_values) / count
    if count % 2 == 1:
        median = sorted_values[count // 2]
    else:
        median = (sorted_values[count // 2 - 1] + sorted_values[count // 2]) / 2.0
    return SummaryStat(
        count=count,
        mean=mean,
        median=median,
        p99=percentile(sorted_values, 99.0),
        p999=percentile(sorted_values, 99.9),
        max=max(sorted_values),
    )


def elapsed_series(rows: list[MetricRow], key: str) -> tuple[list[float], list[float]]:
    if not rows:
        return [], []
    base_timestamp = float(rows[0]["timestamp"])
    xs: list[float] = []
    ys: list[float] = []
    for row in rows:
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
            xs.append(float(row["timestamp"]) - base_timestamp)
            ys.append(float(value))
    return xs, ys


def format_elapsed(seconds: float, _pos: int | None = None) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = seconds / 60.0
    if minutes < 60:
        return f"{minutes:.1f}m"
    return f"{minutes / 60.0:.1f}h"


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


def format_percent(value: float, _pos: int | None = None) -> str:
    return f"{value:.0f}%"


def format_rate(value: float, _pos: int | None = None) -> str:
    if abs(value) >= 1_000_000:
        return f"{value / 1_000_000:.1f}M/s"
    if abs(value) >= 1_000:
        return f"{value / 1_000:.1f}k/s"
    return f"{value:.0f}/s"


def metric_formatter(metric: str):
    if metric.endswith("_pct"):
        return format_percent
    if metric.endswith("_bytes"):
        return format_bytes
    if metric.endswith("_bytes_per_sec"):
        return format_bytes_per_sec
    return format_rate


def style_axis(ax: Axes, ylabel: str, metric: str) -> None:
    ax.set_ylabel(ylabel)
    ax.grid(True, color="#d7dce2", linewidth=0.7, alpha=0.8)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.xaxis.set_major_formatter(FuncFormatter(format_elapsed))
    ax.xaxis.set_major_locator(MaxNLocator(nbins=8))
    ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
    ax.yaxis.set_major_formatter(FuncFormatter(metric_formatter(metric)))
    ax.set_ylim(bottom=0)


def plot_comparison(output_path: Path, title: str, metrics: list[tuple[str, str]], left_rows: list[MetricRow], right_rows: list[MetricRow], left_label: str, right_label: str, dpi: int) -> None:
    fig, axes = plt.subplots(len(metrics), 1, figsize=(15, 3.0 * len(metrics)), sharex=True, constrained_layout=True)
    axes_list = [axes] if isinstance(axes, Axes) else list(axes.flat)
    for ax, (metric, ylabel) in zip(axes_list, metrics):
        left_xs, left_ys = elapsed_series(left_rows, metric)
        right_xs, right_ys = elapsed_series(right_rows, metric)
        if left_xs:
            ax.plot(left_xs, left_ys, linewidth=1.8, label=left_label)
        if right_xs:
            ax.plot(right_xs, right_ys, linewidth=1.8, label=right_label)
        style_axis(ax, ylabel, metric)
        handles, labels = ax.get_legend_handles_labels()
        if handles:
            ax.legend(handles, labels, loc="upper left", fontsize=9, frameon=False)
    axes_list[-1].set_xlabel("Elapsed time")
    fig.suptitle(title, fontsize=14)
    fig.savefig(output_path, dpi=dpi)
    plt.close(fig)


def format_stat(value: float, metric: str) -> str:
    if not math.isfinite(value):
        return "n/a"
    if metric.endswith("_pct"):
        return f"{value:.2f}%"
    if metric.endswith("_bytes"):
        return format_bytes(value)
    if metric.endswith("_bytes_per_sec"):
        return format_bytes_per_sec(value)
    return format_rate(value)


def emit_summary_table(title: str, metrics: list[tuple[str, str]], datasets: list[tuple[str, list[MetricRow]]]) -> list[str]:
    lines = [f"## {title}", "", "| Metric | Dataset | Count | Mean | Median | P99 | P999 | Max |", "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for metric, metric_label in metrics:
        for dataset_label, rows in datasets:
            stats = summarize_metric(rows, metric)
            lines.append(
                "| "
                + " | ".join(
                    [
                        metric_label,
                        dataset_label,
                        str(stats.count),
                        format_stat(stats.mean, metric),
                        format_stat(stats.median, metric),
                        format_stat(stats.p99, metric),
                        format_stat(stats.p999, metric),
                        format_stat(stats.max, metric),
                    ]
                )
                + " |"
            )
    lines.extend(["", ""])
    return lines


def headline(title: str, metric: str, before_rows: list[MetricRow], after_rows: list[MetricRow]) -> str:
    before_stats = summarize_metric(before_rows, metric)
    after_stats = summarize_metric(after_rows, metric)
    if not math.isfinite(before_stats.mean) or not math.isfinite(after_stats.mean):
        return f"- {title}: insufficient data"
    delta = after_stats.mean - before_stats.mean
    delta_pct = (delta / before_stats.mean * 100.0) if before_stats.mean else math.nan
    delta_str = f"{delta_pct:+.1f}%" if math.isfinite(delta_pct) else "n/a"
    return f"- {title}: mean {format_stat(before_stats.mean, metric)} -> {format_stat(after_stats.mean, metric)} ({delta_str})"


def sanitize_slug(value: str) -> str:
    return "_".join(part for part in "".join(ch if ch.isalnum() else "_" for ch in value.lower()).split("_") if part)


def main() -> int:
    args = parse_args()
    before_runs = load_phase_runs("before", args.before_dir)
    after_runs = load_phase_runs("after", args.after_dir)
    required_hosts = {"x5", "s100"}
    if not required_hosts.issubset(before_runs) or not required_hosts.issubset(after_runs):
        raise SystemExit("Both before/after directories must contain x5 and s100 jsonl files")

    process_before_rows = before_runs[args.subject_before_host].process_rows(args.subject_process)
    process_after_rows = after_runs[args.subject_after_host].process_rows(args.subject_process)
    if not process_before_rows or not process_after_rows:
        raise SystemExit(
            f"Expected {args.subject_process} in before/{args.subject_before_host} and after/{args.subject_after_host} datasets"
        )

    subject_slug = sanitize_slug(args.subject_process)
    process_plot_name = f"{subject_slug}_before_{args.subject_before_host}_vs_after_{args.subject_after_host}.png"
    process_heading = f"{args.subject_process} Before on {args.subject_before_host} vs After on {args.subject_after_host}"

    args.output_dir.mkdir(parents=True, exist_ok=True)

    plot_comparison(
        args.output_dir / "global_x5_before_vs_after.png",
        "X5 Global Metrics: Before vs After Migration",
        OVERALL_METRICS,
        before_runs["x5"].global_rows,
        after_runs["x5"].global_rows,
        "before/x5",
        "after/x5",
        args.dpi,
    )
    plot_comparison(
        args.output_dir / "global_s100_before_vs_after.png",
        "S100 Global Metrics: Before vs After Migration",
        OVERALL_METRICS,
        before_runs["s100"].global_rows,
        after_runs["s100"].global_rows,
        "before/s100",
        "after/s100",
        args.dpi,
    )
    plot_comparison(
        args.output_dir / process_plot_name,
        f"{args.subject_process}: Before on {args.subject_before_host.upper()} vs After on {args.subject_after_host.upper()}",
        TRIGGER_METRICS,
        process_before_rows,
        process_after_rows,
        f"before/{args.subject_before_host}",
        f"after/{args.subject_after_host}",
        args.dpi,
    )

    summary_lines: list[str] = [
        f"# {args.report_title}",
        "",
        "## Headline",
        "",
        "### 1. Global x5 Before vs After",
        headline("CPU", "cpu_pct", before_runs["x5"].global_rows, after_runs["x5"].global_rows),
        headline("Memory Used", "memory_used_pct", before_runs["x5"].global_rows, after_runs["x5"].global_rows),
        headline("Write Throughput", "write_bytes_per_sec", before_runs["x5"].global_rows, after_runs["x5"].global_rows),
        headline("Page Fault Rate", "page_faults_per_sec", before_runs["x5"].global_rows, after_runs["x5"].global_rows),
        "",
        "### 2. Global s100 Before vs After",
        headline("CPU", "cpu_pct", before_runs["s100"].global_rows, after_runs["s100"].global_rows),
        headline("Memory Used", "memory_used_pct", before_runs["s100"].global_rows, after_runs["s100"].global_rows),
        headline("Write Throughput", "write_bytes_per_sec", before_runs["s100"].global_rows, after_runs["s100"].global_rows),
        headline("Page Fault Rate", "page_faults_per_sec", before_runs["s100"].global_rows, after_runs["s100"].global_rows),
        "",
        f"### 3. {process_heading}",
        headline("CPU", "cpu_pct", process_before_rows, process_after_rows),
        headline("RSS", "memory_rss_bytes", process_before_rows, process_after_rows),
        headline("Write Throughput", "write_bytes_per_sec", process_before_rows, process_after_rows),
        headline("Minor Fault Rate", "minor_page_faults_per_sec", process_before_rows, process_after_rows),
        "",
    ]

    summary_lines.extend(
        emit_summary_table(
            "Global X5 Before vs After",
            OVERALL_METRICS,
            [("before/x5", before_runs["x5"].global_rows), ("after/x5", after_runs["x5"].global_rows)],
        )
    )
    summary_lines.extend(
        emit_summary_table(
            "Global S100 Before vs After",
            OVERALL_METRICS,
            [("before/s100", before_runs["s100"].global_rows), ("after/s100", after_runs["s100"].global_rows)],
        )
    )
    summary_lines.extend(
        emit_summary_table(
            process_heading,
            TRIGGER_METRICS,
            [
                (f"before/{args.subject_before_host}", process_before_rows),
                (f"after/{args.subject_after_host}", process_after_rows),
            ],
        )
    )

    summary_path = args.output_dir / "summary.md"
    summary_path.write_text("\n".join(summary_lines), encoding="utf-8")

    print(args.output_dir / "global_x5_before_vs_after.png")
    print(args.output_dir / "global_s100_before_vs_after.png")
    print(args.output_dir / process_plot_name)
    print(summary_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())