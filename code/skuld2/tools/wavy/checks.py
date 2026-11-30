# Source: skuld2 (private repo) tools/wavy/checks.py at 6b7e8b9, verbatim.
# Shows: the non-LLM label checks a finished run must pass before it may train a surrogate.
"""Deterministic checks for a wavy case: physical sanity for every run, validation against Braun et al. 2024 where
the case is the measured configuration. No judgement calls: each check has a value, a reference, a tolerance and a
verdict, and writes <case>/post/checks.json for whoever acts on runs (Kubert, Var, the sweep driver).

    OMP_NUM_THREADS=1 python checks.py <case> [--validation]

Needs post.py (summary.json, hub.csv) and, with --validation, shocks.py (shocks.json) run on the latest time.
Sanity tolerances are stated beside each check; validation tolerances are the experiment's own spread.
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python" / "wavy"))
sys.path.insert(0, str(Path(__file__).parent))
from wavypost import L, blocks, cells, reader, shock_feet, wall  # noqa: E402


def table(path):
    """An OpenFOAM postProcessing .dat file as rows of floats (patch-name columns dropped)."""
    rows = []
    for line in Path(path).read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        parts = line.split()
        rows.append([parts[0]] + parts[1:])
    return rows


def latest_dat(case, func):
    files = sorted((case / "postProcessing" / func).glob("*/*.dat"), key=lambda p: float(p.parent.name))
    return files[-1] if files else None


def check(name, value, ref, ok, note):
    return {"check": name, "value": value, "reference": ref, "pass": bool(ok), "note": note}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("case", type=Path)
    ap.add_argument("--validation", action="store_true")
    a = ap.parse_args()
    c = a.case
    summary = c / "post/summary.json"
    if summary.exists():
        s = json.loads(summary.read_text())
    else:
        s = {"time": max(float(p.name) for p in c.glob("[0-9]*") if p.name != "0")}
        (c / "post").mkdir(exist_ok=True)
    out = []

    # y+ on the measured walls: low-Re SST and SA need the first cell centre inside the viscous sublayer.
    rows = table(latest_dat(c, "yPlus"))
    yp = {r[1]: (float(r[2]), float(r[3]), float(r[4])) for r in rows if r[0] == rows[-1][0]}
    for patch in ("hub", "shroud"):
        mx, mean = yp[patch][1], yp[patch][2]
        out.append(check(f"y+ max {patch}", round(mx, 2), "<= 3", mx <= 3.0, f"mean {mean:.2f}; wall-resolved models need y+ ~ 1"))

    # Energy: adiabatic walls and a 290 K reservoir. Steady flow cannot exceed T0 except a few percent in the outer
    # boundary layer (Pr < 1); more is a numerical defect.
    cmax = next(f for f in (latest_dat(c, p.name) for p in sorted((c / "postProcessing").glob("cellMax*"))) if f)
    tmax = float(table(cmax)[-1][1])
    t0 = 290.0
    out.append(check("T max / T0", round(tmax / t0, 3), "<= 1.05", tmax / t0 <= 1.05, "steady adiabatic flow is bounded by T0"))

    # Energy, per station: the mass-weighted total temperature must equal the reservoir's (conservation), and the
    # local total temperature must stay within a few percent of it (a turbulent boundary layer overshoots T0 by
    # ~2-4% at most). The second check caught a heat-flux formulation error the first could not: energy conserved
    # but piled up at the wall (recovery ~1.3).
    hub = np.loadtxt(c / "hub.csv" if (c / "hub.csv").exists() else c / "constant/hub.csv", delimiter=",",
                     skiprows=1)
    mb, _ = reader(c, s["time"])
    X, d = cells(blocks(mb)["internalMesh"])
    T0f = d["T"] + (d["U"][:, :2] ** 2).sum(1) / (2 * 1004.5)
    from scipy.interpolate import LinearNDInterpolator
    for xs in (0.30, 0.45):
        near = np.abs(X[:, 0] - xs) < 3e-3
        f = LinearNDInterpolator(X[near], np.c_[d["rho"][near], d["U"][near, 0], T0f[near]])
        yh = float(np.interp(xs, hub[:, 0], hub[:, 1]))
        yy = yh * (0.5 + 0.5 * np.cos(np.pi * np.linspace(0, 1, 6001)))
        v = f(np.c_[np.full_like(yy, xs), yy])
        v = v[~np.isnan(v).any(1)]
        m = v[:, 0] * v[:, 1] * np.abs(np.gradient(yy[: len(v)]))
        mw = float((m * v[:, 2]).sum() / m.sum())
        out.append(check(f"mass-weighted T0 / T0 at z = {xs} m", round(mw / t0, 4), "1 +/- 0.005",
                         abs(mw / t0 - 1) <= 0.005, "energy conservation across the channel"))
        out.append(check(f"local T0 max / T0 at z = {xs} m", round(float(v[:, 2].max()) / t0, 3), "<= 1.05",
                         v[:, 2].max() / t0 <= 1.05, "boundary-layer total-temperature overshoot"))

    # Mass: inlet and outlet flow rates must agree once steady.
    fi, fo, fd = latest_dat(c, "massIn"), latest_dat(c, "massOut"), latest_dat(c, "massDump")
    if fi and fo:
        mi = abs(float(table(fi)[-1][-1]))
        mo = float(table(fo)[-1][-1]) + (float(table(fd)[-1][-1]) if fd else 0.0)  # net outflow, dump may entrain
        imb = abs(mi - mo) / mi
        out.append(check("mass imbalance", round(imb, 5), "<= 0.005", imb <= 0.005, f"in {mi:.5g} kg/s, out {mo:.5g} kg/s"))

    # Convergence: separation and wall pressure must not move between the last two written times.
    times = sorted(float(p.name) for p in c.glob("processor0/[0-9]*") if p.name != "0") or \
        sorted(float(p.name) for p in c.glob("[0-9]*") if p.name != "0")
    if len(times) >= 2:
        snaps = []
        for t in times[-2:]:
            mb, _ = reader(c, t)
            bl = blocks(mb)
            X, d = cells(bl["internalMesh"])
            snaps.append(wall(bl, "hub", 2.0e5, X, d, hub))
        (x1, p1, _, t1), (x2, p2, _, t2) = snaps
        dp = float(np.sqrt(np.mean((np.log(p2) - np.log(np.interp(x2, x1, p1))) ** 2)))
        def seps(x, tau):
            """Separation points of bubbles at least 0.003 z/L long (~1.6 mm): slivers near the trailing edge come
            and go between writes without the main bubbles moving."""
            sgn = np.sign(tau)
            k = np.where((sgn[:-1] != sgn[1:]) & (x[:-1] > 0.33))[0]
            xs, down = x[k] / L, sgn[k] > 0
            return np.array([a for a, b, d in zip(xs[:-1], xs[1:], down[:-1]) if d and b - a >= 0.003])
        s1, s2 = seps(x1, t1), seps(x2, t2)
        drift = float(np.max(np.abs(s1 - s2))) if len(s1) == len(s2) and len(s1) else float("inf")
        out.append(check("separation drift (last two writes)", round(drift, 5), "<= 0.002 z/L", drift <= 0.002,
                         f"{times[-2]:.0f} -> {times[-1]:.0f}"))
        out.append(check("hub wall log-p change (last two writes)", round(dp, 4), "<= 0.01", dp <= 0.01, "rms"))

    if a.validation:
        sc = s["scanivalve_P0P_rel_err"]
        out.append(check("Scanivalve P0/P median |error|", sc["median_abs"], "<= 0.10", sc["median_abs"] <= 0.10,
                         f"n = {sc['n']}; Braun's own 2D RANS is the comparison, not a pass mark"))
        out.append(check("momentum thickness at z = 0.30 m (hub)", s["theta_mm"]["hub"], "0.5 mm (+/- 20%)",
                         abs(s["theta_mm"]["hub"] / 0.5 - 1) <= 0.2, "paper Table 1 (from their RANS)"))
        feet = s["separation_shock_x_L"]
        for name, (lo, hi) in {"SR1": (0.722, 0.725), "SR2": (0.82, 0.83)}.items():
            v = feet[name]["onset"]
            out.append(check(f"{name} separation-shock onset z/L", v, f"{lo}-{hi}", lo - 0.005 <= v <= hi + 0.005,
                             "tolerance: measurement range +/- 0.005 (one PSP pixel column ~ 0.002)"))
        sh = json.loads((c / "post/shocks.json").read_text())
        for name, r in sh.items():
            if name == "time":
                continue
            ok = r["accepted"] and abs(r["error_deg"]) <= 2 * r["measured_sd"] + 0.5
            out.append(check(f"shock angle: {name}", r["angle_deg"], f"{r['measured_deg']} +/- {r['measured_sd']}", ok,
                             f"R2 {r['r2']}; Braun RANS {r['braun_rans_deg']}; tolerance 2 sd + 0.5 deg"))

    (c / "post/checks.json").write_text(json.dumps(out, indent=1))
    w = max(len(o["check"]) for o in out)
    for o in out:
        print(f"{'PASS' if o['pass'] else 'FAIL'}  {o['check']:<{w}}  {o['value']!s:>9}  (ref {o['reference']})  {o['note']}")


if __name__ == "__main__":
    main()
