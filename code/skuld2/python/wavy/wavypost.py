# Source: skuld2 (private repo) python/wavy/wavypost.py at 6b7e8b9, verbatim.
# Shows: post-processing of the surrogate predictions.
"""Shared readers and wall measurements for wavy-2d cases (Braun et al. 2024 LEAF article).

A case is an OpenFOAM case directory with its contour in hub.csv or constant/hub.csv (x, y in metres).
"""

import numpy as np

L = 0.54
X_REF = 0.30  # paper Table 1: Mach 2.01 and momentum thickness ~0.5 mm, 0.3 m from the inlet
SEP_PAPER = {"SR1 separation shock": (0.722, 0.725), "SR2 separation shock": (0.82, 0.83)}


def reader(case, time):
    import vtk

    r = vtk.vtkOpenFOAMReader()
    r.SetFileName(str(case / "system/controlDict"))
    r.UpdateInformation()
    times = r.GetTimeValues()
    t = max(times.GetValue(i) for i in range(times.GetNumberOfValues())) if time == "latest" else float(time)
    r.UpdateTimeStep(t)
    r.EnableAllCellArrays()
    r.EnableAllPatchArrays()
    r.Update()
    return r.GetOutput(), t


def blocks(mb, prefix=""):
    import vtk

    out = {}
    for i in range(mb.GetNumberOfBlocks()):
        name = mb.GetMetaData(i).Get(vtk.vtkCompositeDataSet.NAME())
        b = mb.GetBlock(i)
        if b is None:
            continue
        if b.IsA("vtkMultiBlockDataSet"):
            out.update(blocks(b, f"{prefix}{name}/"))
        else:
            out[f"{prefix}{name}"] = b
    return out


def cells(block):
    import vtk
    from vtk.util.numpy_support import vtk_to_numpy

    cc = vtk.vtkCellCenters()
    cc.SetInputData(block)
    cc.Update()
    X = vtk_to_numpy(cc.GetOutput().GetPoints().GetData())[:, :2]
    cd = block.GetCellData()
    return X, {cd.GetArrayName(i): vtk_to_numpy(cd.GetArray(i)) for i in range(cd.GetNumberOfArrays())}


SUBLAYER_BAND = (1e-5, 3e-5)  # wall distance [m] at which wall pressure is read (y+ ~ 5)


def wall(bl, name, p0, X, d, hub):
    """Wall shear from the wall faces; wall pressure from the cells 10-30 um off the wall. Across the 30 um viscous
    sublayer dp/dy = 0, but the first (2.5 um) cells carry a 2% numerical ripple (Kurganov flux at near-zero local
    Mach) that is down to 0.5% by this band (wavy-wall PROGRESS.md)."""
    key = next(k for k in bl if k.endswith(name))
    Xw, dw = cells(bl[key])
    o = np.argsort(Xw[:, 0])
    x = Xw[o, 0]
    tau = -dw["wallShearStress"][o, 0] if "wallShearStress" in dw else np.full_like(x, np.nan)
    dist = X[:, 1] - np.interp(X[:, 0], hub[:, 0], hub[:, 1]) if name == "hub" else -X[:, 1]
    band = (dist > SUBLAYER_BAND[0]) & (dist < SUBLAYER_BAND[1]) & (X[:, 0] >= x[0]) & (X[:, 0] <= x[-1])
    xb = X[band, 0]
    j = np.clip(np.searchsorted(x, xb), 1, len(x) - 1)
    face = np.where(np.abs(x[j - 1] - xb) <= np.abs(x[j] - xb), j - 1, j)  # nearest wall face
    p = np.bincount(face, d["p"][band], len(x)) / np.maximum(np.bincount(face, minlength=len(x)), 1)
    keep = np.bincount(face, minlength=len(x)) > 0
    return x[keep], p[keep], p0 / p[keep], tau[keep]


def crossings(x, tau, lo):
    s = np.sign(tau)
    i = np.where((s[:-1] != s[1:]) & (x[:-1] > lo))[0]
    out = []
    for j in i:
        xc = x[j] - tau[j] * (x[j + 1] - x[j]) / (tau[j + 1] - tau[j])
        out.append(("separation" if tau[j] > 0 else "reattachment", round(xc / L, 4)))
    return out


def shock_feet(x, p, lam=1.0, start=0.33):
    """Separation-shock positions from wall pressure, per separated region: the onset of the rise (pressure minimum,
    i.e. the P0/P peak) and the steepest rise. The paper's 0.722-0.725 and 0.82 sit at the onset in its Fig. 4.
    The search windows (z/L, baseline geometry) move with the wave section's stretch lam about `start` [m]."""
    from scipy.signal import savgol_filter

    zl = x / L
    dpdx = np.gradient(savgol_filter(np.log(p), 9, 2), zl)
    out = {}
    for name, (lo, hi) in {"SR1": (0.70, 0.76), "SR2": (0.80, 0.86)}.items():
        lo, hi = ((start + lam * (v * L - start)) / L for v in (lo, hi))
        m = (zl > lo) & (zl < hi)
        out[name] = {"onset": round(float(zl[m][np.argmin(p[m])]), 4),
                     "steepest": round(float(zl[m][np.argmax(dpdx[m])]), 4)}
    return out


def station(X, d, hub, x_ref):
    """Mass-averaged Mach and each wall's boundary-layer momentum thickness on the vertical line x = x_ref.
    Mesh columns are slightly slanted, so fields are interpolated onto the line (graded towards both walls)."""
    from scipy.interpolate import LinearNDInterpolator

    near = np.abs(X[:, 0] - x_ref) < 3e-3
    rho = d["rho"] if "rho" in d else d["p"] / (287.05 * d["T"])
    f = LinearNDInterpolator(X[near], np.c_[rho[near], d["U"][near, 0], d["Ma"][near]])
    yh = float(np.interp(x_ref, hub[:, 0], hub[:, 1]))
    s = np.linspace(0, 1, 4001)
    y = yh + (0 - yh) * (0.5 - 0.5 * np.cos(np.pi * s))  # cosine clustering at hub and shroud
    v = f(np.c_[np.full_like(y, x_ref), y])
    ok = ~np.isnan(v).any(1)
    y, (r, u, Ma) = y[ok], v[ok].T
    dy = np.gradient(y)
    mdot = r * u * dy
    M_avg = float((Ma * mdot).sum() / mdot.sum())
    mid = 0.5 * (y[0] + y[-1])
    thetas = {}
    for side, sel in (("hub", y < mid), ("shroud", y >= mid)):
        ys, r_, u_, d_ = y[sel], r[sel], u[sel], dy[sel]
        e = np.argmax(u_)  # the core velocity peak is each layer's edge
        w = (ys <= ys[e]) if side == "hub" else (ys >= ys[e])
        thetas[side] = float((r_[w] * u_[w] / (r_[e] * u_[e]) * (1 - u_[w] / u_[e]) * d_[w]).sum())
    return x_ref, M_avg, thetas
