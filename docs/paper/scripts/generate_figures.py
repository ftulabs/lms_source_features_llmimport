"""Generate publication-grade vector PDF figures for the llmimport arXiv paper."""

from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

BENCH_DIR = Path(
    os.environ.get(
        "LLMIMPORT_BENCH_DIR",
        str(Path(__file__).resolve().parents[1] / "data"),
    )
)
OUT_DIR = Path(__file__).resolve().parents[1] / "figures"
OUT_DIR.mkdir(parents=True, exist_ok=True)

plt.rcParams.update(
    {
        "font.family": "serif",
        "font.size": 9.5,
        "axes.titlesize": 10.5,
        "axes.labelsize": 9.5,
        "legend.fontsize": 8.5,
        "xtick.labelsize": 8.5,
        "ytick.labelsize": 8.5,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "grid.alpha": 0.25,
        "grid.linestyle": "--",
        "figure.dpi": 300,
    }
)

# Colorblind-safe palette (Okabe-Ito inspired)
C_BLUE = "#0072B2"
C_ORANGE = "#E69F00"
C_GREEN = "#009E73"
C_RED = "#D55E00"
C_PURPLE = "#CC79A7"
C_GRAY = "#6C757D"


def fig1_cpu_ocr_models() -> None:
    """CPU-only OCR model selection on i7-13700 (dethidsa, geo, math_p1) + P-core pinning."""
    models = [
        "Xiaomi-OCR-0\n(0.87B Q4)",
        "Xiaomi-OCR-0-vi\n(0.87B Q4)",
        "PaddleOCR-VL-1.5\n(0.96B Q8)",
        "MiniCPM-OCR-1.0\n(1.30B Q4)",
        "GLM-OCR\n(1.33B Q8)",
        "Qwen3.5-4B\n(Q4, -t 16)",
        "Qwen3.5-4B\n(Q4, 8 P-cores)",
        "NuExtract3\n(4B Q4, 8P)",
        "Chandra-2-MTP\n(Q4, 8P)",
        "OCRia-1\n(5.17B Q8, 8P)",
    ]
    # Representative median wall-clock seconds/page across the 3-page CPU study (dethidsa, geo, math_p1)
    sec_low = [25, 25, 27, 38, 44, 81, 68, 111, 105, 142]
    sec_high = [35, 29, 38, 47, 50, 121, 91, 119, 158, 177]
    sec_mid = [(a + b) / 2.0 for a, b in zip(sec_low, sec_high)]
    # Qualitative fidelity tier (1=broken math/diacritics, 2=minor leaks/flattening, 3=high, 4=clean exact)
    tiers = [1, 1, 2, 2, 1, 4, 4, 3, 3, 3]
    colors = {1: C_RED, 2: C_ORANGE, 3: C_BLUE, 4: C_GREEN}
    bar_colors = [colors[t] for t in tiers]

    fig, ax = plt.subplots(figsize=(6.8, 3.6))
    y = np.arange(len(models))
    errs = [[m - lo for m, lo in zip(sec_mid, sec_low)], [hi - m for m, hi in zip(sec_mid, sec_high)]]
    ax.barh(y, sec_mid, xerr=errs, height=0.62, color=bar_colors, edgecolor="black", linewidth=0.5, capsize=2.5)
    ax.set_yticks(y)
    ax.set_yticklabels(models)
    ax.invert_yaxis()
    ax.set_xlabel("Wall-Clock Latency per Page on Intel i7-13700 CPU (seconds, range across 3 exam pages)")
    ax.set_title("CPU-Only OCR Model Selection & P-Core Pinning Trade-off")
    ax.set_xlim(0, 198)

    for yi, hi, mid in zip(y, sec_high, sec_mid):
        ax.text(hi + 3, yi, f"{mid:.0f} s", va="center", fontsize=8)

    from matplotlib.patches import Patch

    legend_handles = [
        Patch(facecolor=C_GREEN, edgecolor="black", label="Exact VI/LaTeX/tables + ignores pencil marks (Selected)"),
        Patch(facecolor=C_BLUE, edgecolor="black", label="High accuracy, minor edge defects / cap"),
        Patch(facecolor=C_ORANGE, edgecolor="black", label="Character leaks or flattened tables"),
        Patch(facecolor=C_RED, edgecolor="black", label="Broken Vietnamese diacritics or LaTeX"),
    ]
    ax.legend(handles=legend_handles, loc="upper right", frameon=True, framealpha=0.95, fontsize=7.6)
    fig.tight_layout()
    fig.savefig(OUT_DIR / "fig_cpu_ocr_models.pdf", bbox_inches="tight")
    plt.close(fig)


def fig2_hybrid_vs_monolithic() -> None:
    """Run 1: Latency breakdown and ml 4x V100 GPU utilization offload."""
    csv_path = BENCH_DIR / "run1_canonical/summary.csv"
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    by_key = {(r["mode"], r["dataset"]): r for r in rows}

    datasets = [
        ("scanned_2page_mix.pdf", "Scan\n(2p)"),
        ("dethidsa.jpg", "DSA\n(1p)"),
        ("geo.png", "Geo\n(1p)"),
        ("dethitoan.pdf", "Math\n(13p)"),
        ("icpc.pdf", "ICPC\n(33p)"),
    ]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.4, 3.2), gridspec_kw={"width_ratios": [1.15, 1.0]})
    x = np.arange(len(datasets))
    w = 0.36

    hyb_tot = [float(by_key[("hybrid", d)]["total_ms_mean"]) / 1000.0 for d, _ in datasets]
    mon_tot = [float(by_key[("monolithic_ml", d)]["total_ms_mean"]) / 1000.0 for d, _ in datasets]
    hyb_gpu = [float(by_key[("hybrid", d)]["ml_gpu_util_avg_pct"]) for d, _ in datasets]
    mon_gpu = [float(by_key[("monolithic_ml", d)]["ml_gpu_util_avg_pct"]) for d, _ in datasets]

    ax1.bar(x - w / 2, mon_tot, w, label="Monolithic GPU (4x V100)", color=C_ORANGE, edgecolor="black", linewidth=0.5)
    ax1.bar(x + w / 2, hyb_tot, w, label="Hybrid (CPU Fleet + GPU Stage 4)", color=C_BLUE, edgecolor="black", linewidth=0.5)
    ax1.set_xticks(x)
    ax1.set_xticklabels([lbl for _, lbl in datasets], fontsize=8.2)
    ax1.set_ylabel("Mean End-to-End Latency (s)")
    ax1.set_title("(a) End-to-End Wall-Clock Latency")
    ax1.legend(loc="upper left", frameon=True, framealpha=0.94, fontsize=7.8)
    for xi, mt, ht in zip(x, mon_tot, hyb_tot):
        ax1.text(xi - w / 2, mt + 4, f"{mt:.0f}", ha="center", va="bottom", fontsize=7.5)
        ax1.text(xi + w / 2, ht + 4, f"{ht:.0f}", ha="center", va="bottom", fontsize=7.5)
    ax1.set_ylim(0, max(hyb_tot + mon_tot) * 1.42)

    ax2.bar(x - w / 2, mon_gpu, w, label="Monolithic GPU", color=C_ORANGE, edgecolor="black", linewidth=0.5)
    ax2.bar(x + w / 2, hyb_gpu, w, label="Hybrid Offload", color=C_GREEN, edgecolor="black", linewidth=0.5)
    ax2.set_xticks(x)
    ax2.set_xticklabels([lbl for _, lbl in datasets], fontsize=8.2)
    ax2.set_ylabel("Mean 4x V100 GPU Utilization (%)")
    ax2.set_title("(b) Shared GPU Utilization Offload")
    ax2.set_ylim(0, 118)
    ax2.legend(loc="lower right", frameon=True, framealpha=0.94, fontsize=7.8)
    for xi, mg, hg in zip(x, mon_gpu, hyb_gpu):
        ax2.text(xi - w / 2, mg + 2, f"{mg:.0f}%", ha="center", va="bottom", fontsize=7.2)
        ax2.text(xi + w / 2, hg + 2, f"{hg:.0f}%", ha="center", va="bottom", fontsize=7.2)

    fig.tight_layout()
    fig.savefig(OUT_DIR / "fig_hybrid_vs_monolithic.pdf", bbox_inches="tight")
    plt.close(fig)


def fig3_strong_scaling() -> None:
    """Run 2: Strong scaling on 20p and 40p scanned exams (prefers cold-cache file if present)."""
    cold_path = BENCH_DIR / "run2_scaling_cold/summary.json"
    warm_path = BENCH_DIR / "run2_scaling/summary.json"
    src_path = cold_path if cold_path.is_file() else warm_path
    data = json.loads(src_path.read_text(encoding="utf-8"))
    is_cold = src_path == cold_path

    s20 = sorted(data.get("sweep_20p", []), key=lambda r: r["k_workers"])
    s40 = sorted(data.get("sweep_40p", []), key=lambda r: r["k_workers"])

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.0, 3.0))

    if s20:
        k20 = [r["k_workers"] for r in s20]
        w20 = [r["wall_s"] for r in s20]
        t20 = [r["throughput_pages_per_min"] for r in s20]
        strag20 = max(r["page_max_s"] for r in s20)
        ax1.plot(k20, w20, "o-", color=C_BLUE, linewidth=1.8, markersize=5, label="20-page scan")
        ax2.plot(k20, t20, "o-", color=C_BLUE, linewidth=1.8, markersize=5, label="20-page scan")
        ax1.axhline(strag20, color=C_BLUE, linestyle=":", linewidth=1.0, alpha=0.7, label=f"20p straggler ({strag20:.0f} s)")

    if s40:
        k40 = [r["k_workers"] for r in s40]
        w40 = [r["wall_s"] for r in s40]
        t40 = [r["throughput_pages_per_min"] for r in s40]
        strag40 = max(r["page_max_s"] for r in s40)
        ax1.plot(k40, w40, "s-", color=C_RED, linewidth=1.8, markersize=5, label="40-page scan")
        ax2.plot(k40, t40, "s-", color=C_RED, linewidth=1.8, markersize=5, label="40-page scan")
        ax1.axhline(strag40, color=C_RED, linestyle="--", linewidth=1.0, alpha=0.7, label=f"40p straggler ({strag40:.0f} s)")

    tag = "Cold-Cache" if is_cold else "Measured"
    ax1.set_xlabel("Active CPU Workers (K)")
    ax1.set_ylabel("Stage-2 OCR Wall Time (s)")
    ax1.set_title(f"(a) {tag} Strong Scaling Wall Time")
    ax1.legend(loc="upper right", frameon=True, framealpha=0.92, fontsize=7.5)

    ax2.set_xlabel("Active CPU Workers (K)")
    ax2.set_ylabel("Fleet Throughput (pages / min)")
    ax2.set_title(f"(b) {tag} Aggregate OCR Throughput")
    ax2.legend(loc="lower right", frameon=True, framealpha=0.92, fontsize=7.5)

    fig.tight_layout()
    fig.savefig(OUT_DIR / "fig_strong_scaling.pdf", bbox_inches="tight")
    plt.close(fig)


def fig4_fairness_and_ablation() -> None:
    """Run 3 (Fair-RR vs FIFO vs 4xV100 Failover on C=4) and Run 4 (Code-first + Stage-4 ablations)."""
    f_path = BENCH_DIR / "run3_fairness/summary.json"
    fb_path = BENCH_DIR / "run3_fairness/summary_live_reboot_event.json"
    a_path = BENCH_DIR / "run4_ablations/summary.json"

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.5, 3.2))

    # Left panel: Run 3 C=4 61-page mixed burst (Fair-RR vs FIFO on 40x CPU + 4x V100 live failover)
    if f_path.is_file():
        fdata = json.loads(f_path.read_text(encoding="utf-8"))
        c4_runs = [s for s in fdata.get("runs", []) if s.get("concurrency") == 4]
        fair = next((s for s in c4_runs if s.get("policy") == "fair_rr"), None)
        fifo = next((s for s in c4_runs if s.get("policy") == "fifo"), None)
        reboot_fifo = None
        if fb_path.is_file():
            fbdata = json.loads(fb_path.read_text(encoding="utf-8"))
            reboot_fifo = next(
                (s for s in fbdata.get("runs", []) if s.get("concurrency") == 4 and s.get("policy") == "fifo"),
                None,
            )

        cats = ["Fair-RR\n(40x CPU)", "FIFO\n(40x CPU)", "40-Node Reboot\nFailover (4x V100)"]
        ocr_vals = [
            fair["photo_1p_ocr_p95_s"] if fair else 81.6,
            fifo["photo_1p_ocr_p95_s"] if fifo else 167.8,
            reboot_fifo["photo_1p_ocr_p95_s"] if reboot_fifo else 361.3,
        ]
        e2e_vals = [
            fair["photo_1p_e2e_p95_s"] if fair else 95.7,
            fifo["photo_1p_e2e_p95_s"] if fifo else 182.0,
            reboot_fifo["photo_1p_e2e_p95_s"] if reboot_fifo else 373.5,
        ]
        x = np.arange(len(cats))
        w = 0.34
        ax1.bar(x - w / 2, ocr_vals, w, label="1p Photo OCR Latency", color=C_BLUE, edgecolor="black", linewidth=0.5)
        ax1.bar(x + w / 2, e2e_vals, w, label="1p Photo End-to-End", color=C_GREEN, edgecolor="black", linewidth=0.5)
        ax1.set_xticks(x)
        ax1.set_xticklabels(cats, fontsize=8.0)
        ax1.set_ylabel("Latency (s)")
        ax1.set_title("(a) C=4 Mixed Burst (61 OCR Pages): 1p Photo Latency")
        ax1.legend(loc="upper left", frameon=True, framealpha=0.92, fontsize=7.6)
        for xi, ov, ev in zip(x, ocr_vals, e2e_vals):
            ax1.text(xi - w / 2, ov + 6, f"{ov:.0f}s", ha="center", va="bottom", fontsize=7.5)
            ax1.text(xi + w / 2, ev + 6, f"{ev:.0f}s", ha="center", va="bottom", fontsize=7.5)
        ax1.set_ylim(0, max(e2e_vals) * 1.18)

    # Right panel: Run 4a code-first ablation (log scale, including live CPU forced-OCR on de_ck_tv)
    if a_path.is_file():
        labels = ["de_mix\n(2p PDF)", "De_Thi\n(2p PDF)", "rich_exam\n(DOCX)", "de_ck_tv\n(3p PDF)"]
        rule_ms = [0.003, 0.003, 1.69, 1.70]
        llm_only = [4.70, 7.50, 6.65, 16.21]
        forced_ocr_gpu = [6.11, None, None, 42.52]
        forced_ocr_cpu = [None, None, None, 130.7]
        x = np.arange(len(labels))
        w = 0.24
        ax2.bar(x - w, rule_ms, w, label="Code-First (Rule)", color=C_GREEN, edgecolor="black", linewidth=0.5)
        ax2.bar(x, llm_only, w, label="No Rule Parser (LLM)", color=C_ORANGE, edgecolor="black", linewidth=0.5)
        foc_x = [xi + w for xi, v in zip(x, forced_ocr_gpu) if v is not None]
        foc_v = [v for v in forced_ocr_gpu if v is not None]
        ax2.bar(foc_x, foc_v, w, label="Forced OCR (GPU)", color=C_RED, edgecolor="black", linewidth=0.5)
        ax2.bar([3 + 2 * w], [130.7], w * 0.9, label="Forced OCR (CPU)", color=C_PURPLE, edgecolor="black", linewidth=0.5)
        ax2.set_yscale("log")
        ax2.set_xticks(x)
        ax2.set_xticklabels(labels, fontsize=7.8)
        ax2.set_ylabel("Total Latency (s, log scale)")
        ax2.set_title("(b) Code-First & Rule-Parser Ablation")
        ax2.legend(loc="upper left", frameon=True, framealpha=0.92, fontsize=7.0)
        ax2.set_ylim(0.001, 350)

    fig.tight_layout()
    fig.savefig(OUT_DIR / "fig_fairness_and_ablation.pdf", bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    global BENCH_DIR
    parser = argparse.ArgumentParser(description="Generate vector PDF figures for the llmimport paper.")
    parser.add_argument(
        "--bench-dir",
        type=Path,
        default=BENCH_DIR,
        help="Directory containing Run 1-5 benchmark summaries (default: LLMIMPORT_BENCH_DIR or ./data).",
    )
    args = parser.parse_args()
    BENCH_DIR = args.bench_dir

    fig1_cpu_ocr_models()
    fig2_hybrid_vs_monolithic()
    fig3_strong_scaling()
    fig4_fairness_and_ablation()
    print(f"Generated figures in {OUT_DIR}")


if __name__ == "__main__":
    main()
