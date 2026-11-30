# Source: skuld2 (private repo) tools/wavy/shocks.py at 6b7e8b9, verbatim.
# Shows: shock-angle extraction from the CFD field, compared with Braun's shadowgraph means.
"""Shock angles of a wavy case, measured the way Braun et al. 2024 measured their shadowgraphs (Table 4): a straight
line fitted to the shock, angle to the axial direction, accepted only if R^2 >= 0.96.

    OMP_NUM_THREADS=1 python shocks.py <case> [--time latest]    (needs foamPostProcess -func "grad(rho)" first)

Each shock has a search window. The line maximising the mean |grad rho| along it (a discrete Radon transform over
angle and offset) seeds a ridge trace: on each row the |grad rho| maximum within 1.5 mm of the line. The angle is the
least-squares fit to those points. Writes <case>/post/shocks.json.
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python" / "wavy"))
sys.path.insert(0, str(Path(__file__).parent))
from wavypost import blocks, cells, reader  # noqa: E402
from render import grid  # noqa: E402

# name: (x range [m], y range [m], angle range [deg, to +x, counter-clockwise], measured, Braun RANS)
SHOCKS = {
    "compression C1": ((0.36, 0.43), (-0.040, -0.012), (25, 45), (34.6, 0.4), 34.3),
    "first separation": ((0.39, 0.46), (-0.044, -0.026), (18, 35), (26.7, 1.47), 26.0),
    "SBLI 1 (reflection)": ((0.42, 0.47), (-0.030, -0.004), (-50, -25), (39.1, 2.0), 34.6),
}
PX = 1.0e-4  # sampling grid [m]


def best_line(G, xi, yi, xr, yr, ar):
    """Discrete Radon search: the straight line through the window with the largest mean |grad rho|."""
    X0, Y0 = np.meshgrid(xi, yi)
    win = (X0 >= xr[0]) & (X0 <= xr[1]) & (Y0 >= yr[0]) & (Y0 <= yr[1])
    yc = 0.5 * (yr[0] + yr[1])
    best = (-np.inf, None, None)
    ys = yi[(yi >= yr[0]) & (yi <= yr[1])]
    for ang in np.arange(ar[0], ar[1] + 1e-9, 0.25):
        t = np.tan(np.radians(ang))
        for xc in np.arange(xr[0], xr[1], 2 * PX):
            xs = xc + (ys - yc) / t
            j = np.round((xs - xi[0]) / PX).astype(int)
            k = np.round((ys - yi[0]) / PX).astype(int)
            ok = (j >= 0) & (j < len(xi))
            ok &= win[k.clip(0, len(yi) - 1), j.clip(0, len(xi) - 1)]
            if ok.sum() < 0.8 * len(ys):
                continue
            score = np.nanmean(G[k[ok], j[ok]])
            if score > best[0]:
                best = (score, ang, xc)
    return best[1], best[2], yc


def ridge(G, xi, yi, yr, ang, xc, yc):
    """Row-wise |grad rho| maximum within 1.5 mm of the seed line, then a least-squares line through the points."""
    t = np.tan(np.radians(ang))
    pts = []
    for k in np.where((yi >= yr[0]) & (yi <= yr[1]))[0]:
        x_line = xc + (yi[k] - yc) / t
        j = np.where(np.abs(xi - x_line) <= 1.5e-3)[0]
        if j.size and np.isfinite(G[k, j]).all():
            pts.append((xi[j[np.argmax(G[k, j])]], yi[k]))
    pts = np.array(pts)
    a, b = np.polyfit(pts[:, 0], pts[:, 1], 1)  # y = a x + b
    pred = a * pts[:, 0] + b
    r2 = 1 - ((pts[:, 1] - pred) ** 2).sum() / ((pts[:, 1] - pts[:, 1].mean()) ** 2).sum()
    return float(np.degrees(np.arctan(a))), float(r2), len(pts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("case", type=Path)
    ap.add_argument("--time", default="latest")
    a = ap.parse_args()

    mb, t = reader(a.case, a.time)
    X, d = cells(blocks(mb)["internalMesh"])
    hub = np.loadtxt(a.case / "hub.csv", delimiter=",", skiprows=1)
    g = np.linalg.norm(d["grad(rho)"][:, :2], axis=1)
    x0, x1, y0 = 0.35, 0.48, -0.050
    xi, yi, (G,) = grid(X, [g], hub, x0, x1, y0, int(round((x1 - x0) / PX)) + 1, int(round(-y0 / PX)) + 1)

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(12, 4.6))
    ax.imshow(np.log10(G + 1e-3), extent=[xi[0], xi[-1], yi[0], yi[-1]], origin="lower", cmap="gray_r",
              aspect="equal", vmin=np.nanpercentile(np.log10(G + 1e-3), 5),
              vmax=np.nanpercentile(np.log10(G + 1e-3), 99.7))
    ax.plot(hub[:, 0], hub[:, 1], color="#2b59c3", lw=1)
    ax.set_xlim(xi[0], xi[-1])
    ax.set_ylim(yi[0], 0)
    out = {"time": t}
    for name, (xr, yr, ar, (meas, sd), braun) in SHOCKS.items():
        ang, xc, yc = best_line(G, xi, yi, xr, yr, ar)
        fit, r2, n = ridge(G, xi, yi, yr, ang, xc, yc)
        mag = abs(fit)
        out[name] = {"angle_deg": round(mag, 2), "r2": round(r2, 4), "points": n, "accepted": r2 >= 0.96,
                     "measured_deg": meas, "measured_sd": sd, "braun_rans_deg": braun,
                     "error_deg": round(mag - meas, 2), "x_at_y-0.02": round(xc + (-0.02 - yc) / np.tan(np.radians(ang)), 4)}
        ys = np.array(yr)
        ax.add_patch(plt.Rectangle((xr[0], yr[0]), xr[1] - xr[0], yr[1] - yr[0], fill=False, ec="#999", lw=0.6, ls="--"))
        ax.plot(xc + (ys - yc) / np.tan(np.radians(ang)), ys, color="#c0392b", lw=1.6)
        ax.text(xr[0] + 0.001, yr[1] + 0.001, f"{name}: {mag:.1f} deg (exp {meas})", fontsize=7, color="#c0392b")
        print(f"{name:22s} {mag:6.2f} deg (R2 {r2:.3f}, n {n})   measured {meas} +/- {sd}   Braun RANS {braun}")
    (a.case / "post").mkdir(exist_ok=True)
    ax.set_xlabel("z [m]")
    ax.set_ylabel("y [m]")
    fig.tight_layout()
    fig.savefig(a.case / "post/shocks.png", dpi=160)
    (a.case / "post/shocks.json").write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
