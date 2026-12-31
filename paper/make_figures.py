"""Paper figures for SEDSI 2027 proceedings.

Style follows common Decision Sciences practice: black and white, serif type,
no in-figure titles (captions are set in the paper), values labeled directly.
All values are taken from the published Career-Ladder-Analysis README.
"""
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

plt.rcParams.update({
    "font.family": "serif",
    "font.serif": ["Times New Roman", "Liberation Serif"],
    "font.size": 10,
    "axes.linewidth": 0.8,
    "axes.edgecolor": "black",
    "xtick.direction": "out",
    "ytick.direction": "out",
    "savefig.dpi": 300,
    "savefig.bbox": "tight",
    "hatch.linewidth": 0.6,
})
BLACK, GRAY, LIGHT = "black", "#808080", "#d9d9d9"


def fig1(path):
    labels = ["GS-9+", "GS-11+", "GS-13+", "GS-14+", "Supervisory"]
    pp = [18.14, 19.25, 11.81, 5.23, 5.72]
    odds = [3.66, 3.61, 3.06, 2.98, 2.69]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(6.5, 2.9))
    x = range(len(labels))
    ax1.bar(x, pp, color=GRAY, edgecolor=BLACK, linewidth=0.6, width=0.6)
    for xi, v in zip(x, pp):
        ax1.text(xi, v + 0.4, f"{v:.2f}", ha="center", va="bottom", fontsize=8.5)
    ax1.set_xticks(list(x))
    ax1.set_xticklabels(labels, rotation=30, ha="right")
    ax1.set_ylim(0, 23)
    ax1.set_ylabel("Percentage points")
    ax1.set_title("(a) Average marginal effect", fontsize=10)
    ax2.plot(list(x), odds, color=BLACK, marker="s", markersize=5, linewidth=1)
    for xi, v in zip(x, odds):
        ax2.text(xi, v + 0.06, f"{v:.2f}", ha="center", va="bottom", fontsize=8.5)
    ax2.axhline(1, color=GRAY, linewidth=0.6, linestyle="--")
    ax2.set_xticks(list(x))
    ax2.set_xticklabels(labels, rotation=30, ha="right")
    ax2.set_ylim(0, 4.6)
    ax2.set_ylabel("Odds ratio")
    ax2.set_title("(b) Odds ratio", fontsize=10)
    for ax in (ax1, ax2):
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
    fig.tight_layout(w_pad=2.5)
    fig.savefig(path)
    plt.close(fig)


def fig2(path):
    groups = ["Transfers, 40-44", "Transfers, 55-59", "New hires, 30-34", "New hires, 50-54"]
    below = [38.2, 34.7, 66.7, 58.7]
    equal = [25.9, 26.2, 16.6, 19.0]
    above = [35.9, 39.1, 16.7, 22.3]
    fig, ax = plt.subplots(figsize=(6.5, 2.6))
    y = list(range(len(groups)))[::-1]
    left2 = [b + e for b, e in zip(below, equal)]
    ax.barh(y, below, color=GRAY, edgecolor=BLACK, linewidth=0.6, height=0.55, label="Below incumbent")
    ax.barh(y, equal, left=below, color="white", edgecolor=BLACK, linewidth=0.6, height=0.55, label="Same grade")
    ax.barh(y, above, left=left2, color="white", edgecolor=BLACK, linewidth=0.6, height=0.55,
            hatch="////", label="Above incumbent")
    for yi, b, e, a, l2 in zip(y, below, equal, above, left2):
        for xc, v in ((b / 2, b), (b + e / 2, e), (l2 + a / 2, a)):
            ax.text(xc, yi, f"{v:.1f}", ha="center", va="center", fontsize=8.5,
                    bbox=dict(facecolor="white", edgecolor="none", pad=0.8))
    ax.set_yticks(y)
    ax.set_yticklabels(groups)
    ax.set_xlim(0, 100)
    ax.set_xlabel("Percent of entrants, by grade relative to same-age incumbents")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend(loc="upper center", bbox_to_anchor=(0.45, -0.3), ncol=3, frameon=False, fontsize=9)
    fig.savefig(path)
    plt.close(fig)


def fig3(path):
    occ = ["Mathematics and statistics", "Human resources", "Business and procurement",
           "Accounting and budget", "Information technology", "Medical", "Transportation"]
    transfers = [78.5, 40.7, 40.5, 40.0, 55.4, 14.7, 12.5]
    new_hires = [23.7, 6.8, 11.2, 10.7, 37.9, 8.4, 12.0]
    fig, ax = plt.subplots(figsize=(6.5, 3.2))
    y = list(range(len(occ)))[::-1]
    for yi, t, n in zip(y, transfers, new_hires):
        ax.plot([n, t], [yi, yi], color=BLACK, linewidth=0.8, zorder=1)
        ax.text(max(t, n) + 2, yi, f"{t - n:.1f} pp", va="center", fontsize=8.5)
    ax.scatter(new_hires, y, marker="o", s=30, facecolor="white", edgecolor=BLACK, linewidth=0.8,
               zorder=2, label="New hires")
    ax.scatter(transfers, y, marker="s", s=30, color=BLACK, zorder=3, label="Transfers")
    ax.set_yticks(y)
    ax.set_yticklabels(occ)
    ax.set_xlim(0, 95)
    ax.set_xlabel("Percent entering at GS-13 or above")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend(loc="lower right", frameon=False, fontsize=9)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


if __name__ == "__main__":
    fig1("Figure1_threshold_gap.png")
    fig2("Figure2_incumbent_comparison.png")
    fig3("Figure3_occupation_access.png")
