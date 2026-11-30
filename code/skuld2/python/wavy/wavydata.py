# Source: skuld2 (private repo) python/wavy/wavydata.py at 6b7e8b9, verbatim.
# Shows: CFD runs to training samples (wall points, fields, separation intervals).
"""One training sample per wavy-2d run: what the surrogates see and predict.

    OMP_NUM_THREADS=1 python wavydata.py <export-or-case dir> <out.npz> [--time latest | --average N]

Accepts a skuld2 export (case/ plus observations/<t>/<t>/) or a plain case directory. With --average N (a case-run
work directory with its writes reconstructed) the sample is the mean of the last N writes, and the spread across
them is stored: the separated regions are unsteady in the experiment (St 0.01-0.2, Braun et al. 2024), steady RANS
hovers around them rather than settling, and the Scanivalves measure the time mean. The sample holds
  params      a1 a2 a3 lam pb p0 T0 (from skuld2-params.json)
  hub, shroud wall on N_WALL points over x in [X0, end of article]: x, y_wall (hub), p/p0 (10-30 um band), tau_x/p0
  cells       fluid cells with x >= X0 above the hub: x, y, distance to hub, M, p/p0, T/T0, Ux/a0, Uy/a0
  spread      over the averaged writes: hub p/p0 standard deviation on the wall grid, range of each separation and
              reattachment point
  scalars     hub separation and reattachment z/L of the first two bubbles at least 0.003 z/L long (NaN if
              absent), separation-shock onsets,
              hub pressure force per unit span over [X0, end] (x component, / p0 L) and the mass-averaged total-pressure ratio at the
              article's end
a0 is the reservoir speed of sound. Everything is dimensionless so cases at different p0, T0 share one scale.
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from wavypost import L, blocks, cells, crossings, reader, shock_feet, wall  # noqa: E402

X0 = 0.26  # the samples start upstream of the waves (0.33 m), in the shared nozzle, and cover all 26 Scanivalves
N_WALL = 800
G, R = 1.4, 287.05


def case_view(src):
    """A readable case directory for an export: case/{system,constant} plus the frozen final time."""
    if (src / "system").exists():
        return src, None
    obs = sorted((src / "observations").iterdir(), key=lambda p: float(p.name))[-1]
    tmp = Path(tempfile.mkdtemp(prefix="wavydata-"))
    for d in ("system", "constant"):
        os.symlink(src / "case" / d, tmp / d)
    os.symlink(obs / obs.name, tmp / obs.name)
    return tmp, src / "case"


def bubbles(x, tau, lo=0.33, min_len=0.003):
    """(separation, reattachment) in z/L of hub bubbles at least min_len long, downstream of lo [m]."""
    out, cr = [], crossings(x, tau, lo)
    for (k1, a), (k2, b) in zip(cr[:-1], cr[1:]):
        if k1 == "separation" and k2 == "reattachment" and b - a >= min_len:
            out.append((a, b))
    return out


def read(case, t, p0, hub):
    mb, t = reader(case, t)
    bl = blocks(mb)
    X, d = cells(bl["internalMesh"])
    return t, X, d, wall(bl, "hub", p0, X, d, hub), wall(bl, "shroud", p0, X, d, hub)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--time", default="latest")
    ap.add_argument("--average", type=int, default=1)
    a = ap.parse_args()

    case, root = case_view(a.src.resolve())
    root = root or case
    prm = json.loads((root / "skuld2-params.json").read_text())
    p0, T0 = prm["p0"], prm["T0"]
    a0 = np.sqrt(G * R * T0)
    hub = np.loadtxt(root / "constant" / "hub.csv", delimiter=",", skiprows=1)
    x_end = hub[-1, 0]

    xw = np.linspace(X0, x_end, N_WALL)
    if a.average > 1:
        times = sorted((float(p.name) for p in case.glob("[0-9]*") if p.name != "0"))[-a.average:]
    else:
        times = [a.time]
    reads = [read(case, t, p0, hub) for t in times]
    t, X, d = reads[-1][0], reads[-1][1], {k: v.copy() for k, v in reads[-1][2].items()}
    for k in ("p", "T", "Ma", "U", "rho"):
        if k in d:
            d[k] = np.mean([r[2][k] for r in reads], axis=0)
    on = lambda xs, ys: np.interp(xw, xs, ys)
    hp_w = np.array([on(r[3][0], r[3][1]) for r in reads])
    ht_w = np.array([on(r[3][0], r[3][3]) for r in reads])
    sp_w = np.array([on(r[4][0], r[4][1]) for r in reads])
    st_w = np.array([on(r[4][0], r[4][3]) for r in reads])
    hx, hp, ht = xw, hp_w.mean(0), ht_w.mean(0)
    sx, sp, st = xw, sp_w.mean(0), st_w.mean(0)
    per = [bubbles(xw, row)[:2] for row in ht_w]
    flat = [[v for b in (q + [(np.nan, np.nan)] * 2)[:2] for v in b] for q in per]
    spread_pts = np.nanmax(flat, 0) - np.nanmin(flat, 0) if len(flat) > 1 else np.zeros(4)

    dist = X[:, 1] - np.interp(X[:, 0], hub[:, 0], hub[:, 1])
    sel = (X[:, 0] >= X0) & (X[:, 0] <= x_end) & (dist > 0)
    rho = d["rho"] if "rho" in d else d["p"] / (R * d["T"])

    bub = bubbles(hx, ht)[:2]
    sep, att = [b[0] for b in bub], [b[1] for b in bub]
    pad = lambda v: (v + [np.nan, np.nan])[:2]
    feet = shock_feet(hx, hp, prm["lam"])
    # hub force: pressure on the hub surface, x component per unit span: -p n_x ds = p dy (outward normal into flow)
    k = (hx >= X0) & (hx <= x_end)
    yh = np.interp(hx[k], hub[:, 0], hub[:, 1])
    force = float(np.trapezoid(hp[k] * np.gradient(yh, hx[k]), hx[k])) / (p0 * L)
    # mass-averaged total pressure at the article's end, isentropic from local M and p
    end = np.abs(X[:, 0] - (x_end - 1e-3)) < 7e-4
    M = d["Ma"][end]
    pt = d["p"][end] * (1 + (G - 1) / 2 * M**2) ** (G / (G - 1))
    w = rho[end] * np.abs(d["U"][end, 0])
    pt_ratio = float((w * pt).sum() / w.sum() / p0)

    np.savez_compressed(
        a.out,
        params=np.array([prm[k] for k in ("a1", "a2", "a3", "lam", "pb", "p0", "T0")], np.float32),
        param_names=np.array(["a1", "a2", "a3", "lam", "pb", "p0", "T0"]),
        hub=np.c_[xw, np.interp(xw, hub[:, 0], hub[:, 1]), hp / p0, ht / p0].astype(np.float32),
        shroud=np.c_[xw, sp / p0, st / p0].astype(np.float32),
        hub_p_std=(hp_w.std(0) / p0).astype(np.float32),
        sep_spread=np.asarray(spread_pts, np.float32),
        writes=np.array(times, np.float32),
        cells=np.c_[X[sel], dist[sel], d["Ma"][sel], d["p"][sel] / p0, d["T"][sel] / T0,
                    d["U"][sel, 0] / a0, d["U"][sel, 1] / a0].astype(np.float32),
        cell_names=np.array(["x", "y", "d_hub", "M", "p/p0", "T/T0", "Ux/a0", "Uy/a0"]),
        scalars=np.array(pad(sep) + pad(att) + [feet["SR1"]["onset"], feet["SR2"]["onset"], force, pt_ratio],
                         np.float32),
        scalar_names=np.array(["sep1", "sep2", "att1", "att2", "onset1", "onset2", "hub_force", "pt_ratio"]),
        time=np.float32(t),
    )
    print(f"{a.out}: {sel.sum()} cells, {len(times)} writes, bubbles {bub}, spread {np.round(spread_pts, 4)}, "
          f"hub p std max {float((hp_w.std(0) / p0).max()):.4f}, force {force:.4f}, pt ratio {pt_ratio:.3f}")


if __name__ == "__main__":
    main()
