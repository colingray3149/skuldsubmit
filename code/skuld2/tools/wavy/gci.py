# Source: skuld2 (private repo) tools/wavy/gci.py at 6b7e8b9, verbatim.
# Shows: the three-level grid convergence index (GCI) study.
"""Grid convergence of a wavy case (Roache's GCI, Celik et al. 2008, J. Fluids Eng. 130 078001) from three grids.

    OMP_NUM_THREADS=1 python gci.py <coarse> <medium> <fine> <out.json> [--levels lc lm lf]

Each case needs post.py's post/summary.json and shocks.py's post/shocks.json. By default the representative cell
size is h = (A / N)^(1/2) from the total cell counts. With --levels the ratios are the nominal ones: wavy meshes hold
the wall layer fixed (y+ ~ 1) and refine only core and streamwise spacing (0.25 mm / level over the waves), which is
where every quantity here lives; total cell counts understate that refinement.
Quantities: separation-shock onsets, wall-shear separation and reattachment points, shock angles, the Scanivalve
median error. Reports the observed order p, the extrapolated value and GCI_fine (safety factor 1.25), or the
oscillatory/divergent flag when the three values do not converge monotonically.
"""

import json
import sys
from pathlib import Path

import numpy as np
from scipy.optimize import brentq


def quantities(case):
    s = json.loads((case / "post/summary.json").read_text())
    sh = json.loads((case / "post/shocks.json").read_text())
    q = {
        "SR1 onset z/L": s["separation_shock_x_L"]["SR1"]["onset"],
        "SR2 onset z/L": s["separation_shock_x_L"]["SR2"]["onset"],
        "Scanivalve median |err|": s["scanivalve_P0P_rel_err"]["median_abs"],
    }
    cr = s["hub_tau_crossings_x_L"]
    for i, (kind, x) in enumerate(cr[:4]):
        q[f"{kind} {i // 2 + 1} z/L"] = x
    for name, r in sh.items():
        if name != "time":
            q[f"angle {name}"] = r["angle_deg"]
    return q


def cells(case):
    """Cell count from the mesh itself (the owner file's header note), whatever logs the case kept."""
    import re

    head = (case / "constant/polyMesh/owner").read_bytes()[:2000].decode(errors="ignore")
    m = re.search(r"nCells:\s*(\d+)", head)
    if not m:
        raise SystemExit(f"no cell count in {case}/constant/polyMesh/owner")
    return int(m.group(1))


def gci(f1, f2, f3, r21, r32):
    """f1 fine, f3 coarse. Returns (p, extrapolated, GCI_fine) or a flag."""
    e21, e32 = f2 - f1, f3 - f2
    if e21 == 0 or e32 == 0 or np.sign(e21) != np.sign(e32):
        # Celik et al. 2008: oscillatory convergence is reported as half the range of the three solutions
        half = 0.5 * (max(f1, f2, f3) - min(f1, f2, f3))
        return {"flag": "oscillatory" if e21 * e32 < 0 else "converged at this precision", "values": [f3, f2, f1],
                "uncertainty_half_range": round(half, 5)}
    s = np.sign(e32 / e21)

    def eq(p):
        return p - abs(np.log(abs(e32 / e21)) + np.log((r21**p - s) / (r32**p - s))) / np.log(r21)

    try:
        p = brentq(eq, 0.05, 20)
    except ValueError:
        return {"flag": "no observed order", "values": [f3, f2, f1]}
    ext = (r21**p * f1 - f2) / (r21**p - 1)
    g = 1.25 * abs((f1 - f2) / f1) / (r21**p - 1) if f1 else float("nan")
    return {"p": round(p, 2), "extrapolated": round(ext, 5), "gci_fine": round(g, 5), "values": [f3, f2, f1]}


def main():
    coarse, medium, fine, out = map(Path, sys.argv[1:5])
    n = [cells(c) for c in (coarse, medium, fine)]
    if "--levels" in sys.argv:
        lv = [float(v) for v in sys.argv[sys.argv.index("--levels") + 1 :][:3]]
        r32, r21 = lv[1] / lv[0], lv[2] / lv[1]
    else:
        r32, r21 = (n[1] / n[0]) ** 0.5, (n[2] / n[1]) ** 0.5
    qs = [quantities(c) for c in (coarse, medium, fine)]
    res = {"cells": n, "r21": round(r21, 3), "r32": round(r32, 3)}
    for k in qs[2]:
        if all(k in q for q in qs):
            res[k] = gci(qs[2][k], qs[1][k], qs[0][k], r21, r32)
    Path(out).write_text(json.dumps(res, indent=1))
    for k, v in res.items():
        print(f"{k:32s} {v}")


if __name__ == "__main__":
    main()
