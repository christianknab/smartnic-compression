import colorsys
import math
from pathlib import Path
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.colors import to_rgb
from matplotlib.figure import Figure
from matplotlib.patches import Patch
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

# Optional default path; pass a path via CLI (`python plot_trials.py data.csv`) or use the GUI picker
DEFAULT_CSV_PATH = "test_trials.csv"

# Parameter and metadata columns excluded from the plottable metrics list
NON_METRIC_COLS = {
    "run",
    "success",
    "sync",
    "mode",
    "w",
    "pkt",
    "data",
    "send_receiver_done",
}


def sorted_values(values) -> list:
  """Sort values numerically when possible, falling back to string order."""
  items = list(values)
  try:
    return sorted(items, key=lambda v: float(v))
  except (ValueError, TypeError):
    return sorted(items, key=str)


def fmt_number(val: float) -> str:
  """Format small error metrics, throughput rates, and large byte counts cleanly."""
  if not np.isfinite(val):
    return str(val)
  abs_val = abs(val)
  if abs_val == 0:
    return "0"
  if abs_val < 0.01 or abs_val >= 1e6:
    return f"{val:.2e}"
  if abs_val >= 100:
    return f"{val:.1f}"
  return f"{val:.3f}"


def build_mode_base_colors(modes: list) -> dict[object, tuple[float, float, float]]:
  """Assign a distinct base RGB color to each mode."""
  cmap = plt.get_cmap("tab10" if len(modes) <= 10 else "tab20")
  return {mode: to_rgb(cmap(i % cmap.N)) for i, mode in enumerate(modes)}


def get_mode_shades(
    base_rgb: tuple[float, float, float], count: int
) -> list[tuple[float, float, float]]:
  """Generate `count` light-to-dark variations of `base_rgb` preserving hue."""
  if count <= 1:
    return [base_rgb]
  h, _l, s = colorsys.rgb_to_hls(*base_rgb)
  sat = min(1.0, max(s, 0.65))
  lightness_levels = np.linspace(0.72, 0.30, count)
  return [colorsys.hls_to_rgb(h, float(l_val), sat) for l_val in lightness_levels]


def render_plot(
    fig: Figure,
    subset: pd.DataFrame,
    metric_col: str,
    w_selection: str,
    title_suffix: str,
    chart_type: str,
    mode_base_colors: dict[object, tuple[float, float, float]],
) -> None:
  """Render data grouped by mode (e.g., cpu vs nic) with w-value shade variations."""
  fig.clear()

  if subset.empty:
    ax = fig.add_subplot(111)
    ax.text(
        0.5,
        0.5,
        "No trials match the current filter selection.",
        ha="center",
        va="center",
        transform=ax.transAxes,
    )
    return

  modes = sorted(subset["mode"].dropna().unique(), key=str)
  w_vals = sorted_values(subset["w"].dropna().unique())
  numeric_series = pd.to_numeric(subset[metric_col], errors="coerce")

  # --- CASE 1: Plot ALL w values grouped under each mode (cpu, nic, ...) ---
  if w_selection == "All":
    if chart_type == "Grouped Bar (Mean ± Std)":
      ax = fig.add_subplot(111)
      x = np.arange(len(modes))
      n_w = max(len(w_vals), 1)
      cluster_width = 0.76
      bar_width = cluster_width / n_w

      legend_handles = []
      inf_notes = []

      for m_idx, mode in enumerate(modes):
        base_rgb = mode_base_colors.get(mode, (0.2, 0.4, 0.8))
        shades = get_mode_shades(base_rgb, n_w)

        for w_idx, w_val in enumerate(w_vals):
          shade = shades[w_idx]
          legend_handles.append(
              Patch(
                  facecolor=shade,
                  edgecolor="black",
                  label=f"{mode} (w={w_val})",
              )
          )

          raw = numeric_series[
              (subset["mode"] == mode) & (subset["w"] == w_val)
          ].dropna()
          finite = raw[np.isfinite(raw)]
          inf_count = int(np.isinf(raw).sum())
          if inf_count > 0:
            inf_notes.append(f"{mode} w={w_val}: {inf_count} inf")

          if len(finite) == 0:
            continue

          mean_val = float(finite.mean())
          std_val = float(finite.std(ddof=1)) if len(finite) > 1 else 0.0
          offset = (w_idx - (n_w - 1) / 2.0) * bar_width

          bars = ax.bar(
              x[m_idx] + offset,
              mean_val,
              width=bar_width * 0.92,
              yerr=std_val,
              capsize=4,
              color=shade,
              edgecolor="black",
              alpha=0.92,
          )
          ax.bar_label(
              bars,
              labels=[fmt_number(mean_val)],
              padding=3,
              fontsize=8.5,
          )

      ax.set_xticks(x)
      ax.set_xticklabels([str(m) for m in modes], fontsize=11, fontweight="bold")
      ax.set_xlabel("mode")
      ax.set_ylabel(metric_col)
      ax.set_title(f"{metric_col} by mode and w ({title_suffix})")
      ax.grid(axis="y", linestyle="--", alpha=0.5)
      # Column-major layout puts each mode's w shades in its own legend column
      ax.legend(
          handles=legend_handles,
          ncol=max(1, len(modes)),
          title="mode / w",
          framealpha=0.9,
      )

      if inf_notes:
        ax.text(
            0.01,
            0.97,
            "Excluded inf: " + ", ".join(inf_notes),
            ha="left",
            va="top",
            transform=ax.transAxes,
            fontsize=8.5,
            bbox=dict(boxstyle="round,pad=0.3", facecolor="wheat", alpha=0.6),
        )
      return

    if chart_type == "Line Sweep (Mean ± Std)":
      ax = fig.add_subplot(111)
      x = np.arange(len(w_vals))
      n_w = max(len(w_vals), 1)

      for mode in modes:
        base_rgb = mode_base_colors.get(mode, (0.2, 0.4, 0.8))
        shades = get_mode_shades(base_rgb, n_w)
        means = []
        stds = []

        for w_val in w_vals:
          raw = numeric_series[
              (subset["mode"] == mode) & (subset["w"] == w_val)
          ].dropna()
          finite = raw[np.isfinite(raw)]
          if len(finite) > 0:
            means.append(float(finite.mean()))
            stds.append(float(finite.std(ddof=1)) if len(finite) > 1 else 0.0)
          else:
            means.append(np.nan)
            stds.append(0.0)

        means_arr = np.array(means, dtype=float)
        stds_arr = np.array(stds, dtype=float)
        valid = np.isfinite(means_arr)

        ax.errorbar(
            x[valid],
            means_arr[valid],
            yerr=stds_arr[valid],
            color=base_rgb,
            linewidth=2,
            capsize=4,
            label=str(mode),
            zorder=2,
        )
        for idx_pt in np.where(valid)[0]:
          ax.scatter(
              x[idx_pt],
              means_arr[idx_pt],
              color=shades[idx_pt],
              edgecolor="black",
              s=65,
              zorder=3,
          )

      ax.set_xticks(x)
      ax.set_xticklabels([str(w) for w in w_vals])
      ax.set_xlabel("w")
      ax.set_ylabel(metric_col)
      ax.set_title(f"{metric_col} across w by mode ({title_suffix})")
      ax.grid(axis="y", linestyle="--", alpha=0.5)
      ax.legend(title="mode")
      return

    # Histogram: one panel per mode (cpu, nic), overlaid w shades inside each panel
    finite_all = numeric_series[np.isfinite(numeric_series)]
    if finite_all.empty:
      ax = fig.add_subplot(111)
      ax.text(
          0.5,
          0.5,
          f"No finite numeric values in '{metric_col}' for this selection.",
          ha="center",
          va="center",
          transform=ax.transAxes,
      )
      return

    bins = np.histogram_bin_edges(finite_all, bins="auto")
    n_modes = len(modes)
    ncols = min(2, n_modes)
    nrows = math.ceil(n_modes / ncols)
    axes = fig.subplots(nrows, ncols, sharex=True, sharey=True, squeeze=False)

    for m_idx, mode in enumerate(modes):
      r, c = divmod(m_idx, ncols)
      ax = axes[r][c]
      base_rgb = mode_base_colors.get(mode, (0.2, 0.4, 0.8))
      shades = get_mode_shades(base_rgb, max(len(w_vals), 1))

      for w_idx, w_val in enumerate(w_vals):
        raw = numeric_series[
            (subset["mode"] == mode) & (subset["w"] == w_val)
        ].dropna()
        finite = raw[np.isfinite(raw)]
        ax.hist(
            finite,
            bins=bins,
            alpha=0.65,
            color=shades[w_idx],
            label=f"w={w_val} (n={len(finite)})",
            edgecolor="black",
        )
      ax.set_title(f"mode = {mode}", fontsize=11, fontweight="bold")
      ax.grid(axis="y", linestyle="--", alpha=0.4)
      ax.legend(title=str(mode), fontsize=8.5)

    for idx in range(n_modes, nrows * ncols):
      r, c = divmod(idx, ncols)
      axes[r][c].set_visible(False)

    fig.supxlabel(metric_col)
    fig.supylabel("Trial Count")
    fig.suptitle(f"{metric_col} histograms by mode and w ({title_suffix})", fontsize=12)
    return

  # --- CASE 2: Single w selected ---
  ax = fig.add_subplot(111)
  if chart_type in ("Grouped Bar (Mean ± Std)", "Line Sweep (Mean ± Std)"):
    means = []
    stds = []
    colors = []
    for mode in modes:
      raw = numeric_series[subset["mode"] == mode].dropna()
      finite = raw[np.isfinite(raw)]
      means.append(float(finite.mean()) if len(finite) > 0 else 0.0)
      stds.append(float(finite.std(ddof=1)) if len(finite) > 1 else 0.0)
      colors.append(mode_base_colors.get(mode, (0.2, 0.4, 0.8)))

    x = np.arange(len(modes))
    if chart_type == "Grouped Bar (Mean ± Std)":
      bars = ax.bar(
          x,
          means,
          yerr=stds,
          capsize=5,
          color=colors,
          edgecolor="black",
          alpha=0.88,
      )
      ax.bar_label(bars, labels=[fmt_number(m) for m in means], padding=4)
    else:
      ax.errorbar(
          x, means, yerr=stds, marker="o", linewidth=2, markersize=7, capsize=5
      )

    ax.set_xticks(x)
    ax.set_xticklabels([str(m) for m in modes], fontsize=11, fontweight="bold")
    ax.set_xlabel("mode")
    ax.set_ylabel(metric_col)
  else:
    finite_all = numeric_series[np.isfinite(numeric_series)]
    if finite_all.empty:
      ax.text(
          0.5,
          0.5,
          f"No finite numeric values in '{metric_col}' for this selection.",
          ha="center",
          va="center",
          transform=ax.transAxes,
      )
      return

    bins = np.histogram_bin_edges(finite_all, bins="auto")
    for mode in modes:
      raw = numeric_series[subset["mode"] == mode].dropna()
      finite = raw[np.isfinite(raw)]
      ax.hist(
          finite,
          bins=bins,
          alpha=0.6,
          color=mode_base_colors.get(mode, (0.2, 0.4, 0.8)),
          label=f"{mode} (n={len(finite)})",
          edgecolor="black",
      )
    ax.set_xlabel(metric_col)
    ax.set_ylabel("Trial Count")
    ax.legend(title="mode")

  ax.set_title(f"{metric_col} by mode ({title_suffix})")
  ax.grid(axis="y", linestyle="--", alpha=0.5)


class TrialPlotterGUI:

  def __init__(self, root: tk.Tk, csv_path: str):
    self.root = root
    self.root.title("Test Trial Interactive Plotter")
    self.root.geometry("1200x760")

    self.df: pd.DataFrame | None = None
    self.metric_cols: list[str] = []
    self.mode_base_colors: dict[object, tuple[float, float, float]] = {}
    self.w_map: dict[str, object] = {}
    self.pkt_map: dict[str, object] = {}
    self.data_map: dict[str, object] = {}
    self.sync_map: dict[str, object] = {}

    self._build_ui()
    self._load_initial_csv(csv_path)

  def _build_ui(self) -> None:
    controls = ttk.Frame(self.root, padding=(10, 8))
    controls.pack(side=tk.TOP, fill=tk.X)

    # Row 0: CSV loader and trial parameter filters
    ttk.Button(controls, text="Open CSV...", command=self._browse_csv).grid(
        row=0, column=0, padx=(0, 12), pady=4, sticky="w"
    )

    ttk.Label(controls, text="w:").grid(row=0, column=1, sticky="e")
    self.w_var = tk.StringVar(value="All")
    self.w_combo = ttk.Combobox(
        controls, textvariable=self.w_var, state="readonly", width=10
    )
    self.w_combo.grid(row=0, column=2, padx=(4, 12), pady=4)
    self.w_combo.bind("<<ComboboxSelected>>", self._on_w_selected)

    ttk.Label(controls, text="pkt:").grid(row=0, column=3, sticky="e")
    self.pkt_var = tk.StringVar()
    self.pkt_combo = ttk.Combobox(
        controls, textvariable=self.pkt_var, state="readonly", width=10
    )
    self.pkt_combo.grid(row=0, column=4, padx=(4, 12), pady=4)
    self.pkt_combo.bind("<<ComboboxSelected>>", lambda _e: self.update_plot())

    ttk.Label(controls, text="data:").grid(row=0, column=5, sticky="e")
    self.data_var = tk.StringVar(value="All")
    self.data_combo = ttk.Combobox(
        controls, textvariable=self.data_var, state="readonly", width=14
    )
    self.data_combo.grid(row=0, column=6, padx=(4, 12), pady=4)
    self.data_combo.bind("<<ComboboxSelected>>", lambda _e: self.update_plot())

    ttk.Label(controls, text="sync:").grid(row=0, column=7, sticky="e")
    self.sync_var = tk.StringVar(value="All")
    self.sync_combo = ttk.Combobox(
        controls, textvariable=self.sync_var, state="readonly", width=10
    )
    self.sync_combo.grid(row=0, column=8, padx=(4, 12), pady=4)
    self.sync_combo.bind("<<ComboboxSelected>>", lambda _e: self.update_plot())

    self.only_success_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(
        controls,
        text="Only success",
        variable=self.only_success_var,
        command=self.update_plot,
    ).grid(row=0, column=9, padx=(4, 0), pady=4, sticky="w")

    # Row 1: Metric selector, chart view selector, and status readout
    ttk.Label(controls, text="Metric:").grid(row=1, column=1, sticky="e")
    self.metric_var = tk.StringVar()
    self.metric_combo = ttk.Combobox(
        controls, textvariable=self.metric_var, state="readonly", width=30
    )
    self.metric_combo.grid(
        row=1, column=2, columnspan=3, padx=(4, 12), pady=4, sticky="we"
    )
    self.metric_combo.bind("<<ComboboxSelected>>", lambda _e: self.update_plot())

    ttk.Label(controls, text="Chart:").grid(row=1, column=5, sticky="e")
    self.chart_var = tk.StringVar(value="Grouped Bar (Mean ± Std)")
    self.chart_combo = ttk.Combobox(
        controls,
        textvariable=self.chart_var,
        values=[
            "Grouped Bar (Mean ± Std)",
            "Line Sweep (Mean ± Std)",
            "Histogram",
        ],
        state="readonly",
        width=22,
    )
    self.chart_combo.grid(row=1, column=6, padx=(4, 12), pady=4, sticky="w")
    self.chart_combo.bind("<<ComboboxSelected>>", lambda _e: self.update_plot())

    self.status_var = tk.StringVar(value="")
    ttk.Label(controls, textvariable=self.status_var).grid(
        row=1, column=7, columnspan=3, padx=(4, 0), pady=4, sticky="w"
    )

    # Embedded Matplotlib Figure
    self.fig = Figure(figsize=(11, 6), dpi=100)
    self.canvas = FigureCanvasTkAgg(self.fig, master=self.root)
    self.canvas.get_tk_widget().pack(side=tk.TOP, fill=tk.BOTH, expand=True)

    # Interactive Matplotlib Navigation Toolbar (Pan, Zoom, History, Save)
    toolbar_frame = ttk.Frame(self.root)
    toolbar_frame.pack(side=tk.BOTTOM, fill=tk.X)
    self.toolbar = NavigationToolbar2Tk(self.canvas, toolbar_frame)
    self.toolbar.update()

  def _load_initial_csv(self, csv_path: str) -> None:
    path = Path(csv_path)
    if path.is_file():
      self.load_csv(str(path))
    else:
      self._browse_csv()

  def _browse_csv(self) -> None:
    file_path = filedialog.askopenfilename(
        title="Select Trial CSV File",
        filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
    )
    if file_path:
      self.load_csv(file_path)

  def load_csv(self, file_path: str) -> None:
    try:
      df = pd.read_csv(file_path)
      df.columns = [c.strip() for c in df.columns]

      required = {"mode", "w", "pkt"}
      missing = required - set(df.columns)
      if missing:
        raise KeyError(f"Missing required columns: {sorted(missing)}")

      metric_cols = [c for c in df.columns if c not in NON_METRIC_COLS]
      if not metric_cols:
        raise ValueError("No metric columns found in CSV.")
    except Exception as exc:
      messagebox.showerror("CSV Load Error", str(exc))
      return

    self.df = df
    self.metric_cols = metric_cols
    all_modes = sorted(self.df["mode"].dropna().unique(), key=str)
    self.mode_base_colors = build_mode_base_colors(all_modes)
    self.root.title(f"Test Trial Interactive Plotter — {Path(file_path).name}")

    w_values = sorted_values(self.df["w"].dropna().unique())
    self.w_map = {str(v): v for v in w_values}
    self.w_combo["values"] = ["All"] + list(self.w_map.keys())
    self.w_var.set("All")

    self._populate_optional_filter(
        "data", self.data_combo, self.data_var, "data_map"
    )
    self._populate_optional_filter(
        "sync", self.sync_combo, self.sync_var, "sync_map"
    )

    self.metric_combo["values"] = self.metric_cols
    default_metric = (
        "recv_goodput_mbps"
        if "recv_goodput_mbps" in self.metric_cols
        else self.metric_cols[0]
    )
    self.metric_var.set(default_metric)

    self._refresh_pkt_options()
    self.update_plot()

  def _populate_optional_filter(
      self, col: str, combo: ttk.Combobox, var: tk.StringVar, map_attr: str
  ) -> None:
    if self.df is None or col not in self.df.columns:
      combo["values"] = ["All"]
      var.set("All")
      setattr(self, map_attr, {})
      return

    vals = sorted_values(self.df[col].dropna().unique())
    mapping = {str(v): v for v in vals}
    setattr(self, map_attr, mapping)
    combo["values"] = ["All"] + list(mapping.keys())
    var.set("All")

  def _refresh_pkt_options(self) -> None:
    if self.df is None:
      return
    w_key = self.w_var.get()
    if w_key == "All":
      pkt_series = self.df["pkt"].dropna().unique()
    elif w_key in self.w_map:
      pkt_series = (
          self.df.loc[self.df["w"] == self.w_map[w_key], "pkt"]
          .dropna()
          .unique()
      )
    else:
      return

    pkt_values = sorted_values(pkt_series)
    self.pkt_map = {str(v): v for v in pkt_values}
    pkt_labels = list(self.pkt_map.keys())

    prev_pkt = self.pkt_var.get()
    self.pkt_combo["values"] = pkt_labels
    if prev_pkt in self.pkt_map:
      self.pkt_var.set(prev_pkt)
    elif pkt_labels:
      self.pkt_var.set(pkt_labels[0])

  def _on_w_selected(self, _event=None) -> None:
    self._refresh_pkt_options()
    self.update_plot()

  def update_plot(self) -> None:
    if self.df is None:
      return
    w_key = self.w_var.get()
    pkt_key = self.pkt_var.get()
    metric = self.metric_var.get()
    if pkt_key not in self.pkt_map or not metric:
      return

    pkt_val = self.pkt_map[pkt_key]
    mask = self.df["pkt"] == pkt_val
    title_parts = []

    if w_key != "All" and w_key in self.w_map:
      w_val = self.w_map[w_key]
      mask &= self.df["w"] == w_val
      title_parts.append(f"w={w_val}")

    title_parts.append(f"pkt={pkt_val}")

    data_key = self.data_var.get()
    if (
        data_key != "All"
        and data_key in self.data_map
        and "data" in self.df.columns
    ):
      mask &= self.df["data"] == self.data_map[data_key]
      title_parts.append(f"data={data_key}")

    sync_key = self.sync_var.get()
    if (
        sync_key != "All"
        and sync_key in self.sync_map
        and "sync" in self.df.columns
    ):
      mask &= self.df["sync"] == self.sync_map[sync_key]
      title_parts.append(f"sync={sync_key}")

    if self.only_success_var.get() and "success" in self.df.columns:
      success_mask = (
          self.df["success"]
          .astype(str)
          .str.strip()
          .str.lower()
          .isin({"1", "true", "yes"})
      )
      mask &= success_mask

    subset = self.df[mask]
    modes_present = sorted(subset["mode"].dropna().unique(), key=str)
    self.status_var.set(
        f"{len(subset)} trials | modes: {', '.join(modes_present) or 'none'}"
    )

    render_plot(
        self.fig,
        subset,
        metric,
        w_key,
        ", ".join(title_parts),
        self.chart_var.get(),
        self.mode_base_colors,
    )
    self.fig.tight_layout()
    self.toolbar.update()
    self.canvas.draw_idle()


def main() -> None:
  csv_arg = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CSV_PATH
  root = tk.Tk()
  TrialPlotterGUI(root, csv_arg)
  root.mainloop()


if __name__ == "__main__":
  main()