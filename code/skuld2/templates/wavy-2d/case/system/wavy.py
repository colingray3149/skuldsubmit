"""Geometry, mesh and initial field for the wavy-2d template. Run from the case directory by the template's mesh steps:

    python3 -I system/wavy.py mesh   # contour from constant/hub-thesis.csv -> system/blockMeshDict, constant/hub.csv
    python3 -I system/wavy.py init   # after blockMesh: quasi-1D isentropic p, T, U into 0/

Parameters come from skuld2-params.json. Coordinates: x streamwise (Braun's z), y up, shroud at y = 0, tunnel floor at
y = -H. The test article sits on the floor from x = 0; its upper surface is the hub contour.
"""

import json
import math
import os
import sys
from pathlib import Path

# One thread: this runs beside other solvers on the node, and BLAS/OpenMP otherwise spawns one thread per core.
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import numpy as np  # noqa: E402
from scipy.interpolate import UnivariateSpline  # noqa: E402
from scipy.optimize import brentq  # noqa: E402
from scipy.signal import savgol_filter  # noqa: E402

H = 0.1655  # floor to shroud (thesis Fig. 4.1a: 489.5 px at 2955 px/m; paper Fig. 1a: 0.165 m)
X_IN = -0.0445  # inlet plane (thesis Fig. 4.1a, left edge of the RANS domain)
DUMP = 0.043  # outlet distance behind the article (thesis Fig. 4.1a: 0.581 - 0.538 m)
WAVES = 0.33  # the wave section starts here; the nozzle upstream of it is fixed
WAVE_EDGES = (0.413, 0.4705)  # midpoints between the crests at 0.385, 0.441, 0.500 m: wave 1 | wave 2 | wave 3
SIGMA = 1.0e-4  # digitising noise of the hub stroke [m] (0.34 mm pixels / sqrt(12))
WALL_CELL = 2.5e-6  # first cell height at a 45 mm gap: y+ ~ 1 at Mach 2
GROWTH = 1.15
BL, SUBLAYER = 3e-3, 3e-5  # initial boundary layer: 1/7-power profile over a linear sublayer
G, R = 1.4, 287.05


def params():
    return json.loads(Path("skuld2-params.json").read_text())


def contour(p):
    z, y = np.loadtxt("constant/hub-thesis.csv", delimiter=",", skiprows=1).T
    # Smoothing spline at the digitising noise, with odd reflection past the trailing edge so the free end does not
    # curl. A moving window left ~4 deg slope jitter: bumps hundreds of wall cells tall.
    n = 40
    end = np.polyval(np.polyfit(z[-15:], y[-15:], 1), z[-1])
    fit = UnivariateSpline(np.r_[z, 2 * z[-1] - z[-2 : -n - 2 : -1]], np.r_[y, 2 * end - y[-2 : -n - 2 : -1]],
                           k=4, s=(len(z) + n) * SIGMA**2)
    zs = np.linspace(0.0, z[-1], 1200)  # the first 6 mm hide under the figure's axis ticks: extrapolated
    ys = fit(zs)

    # Scale each wave about the running mean over one wavelength (58 mm), then stretch the wave section.
    mean = savgol_filter(ys, 2 * (int(0.058 / (zs[1] - zs[0])) // 2) + 1, 1)
    step = lambda x0: 0.5 * (1 + np.tanh((zs - x0) / 0.003))
    amp = p["a1"] + (p["a2"] - p["a1"]) * step(WAVE_EDGES[0]) + (p["a3"] - p["a2"]) * step(WAVE_EDGES[1])
    ramp = np.clip((zs - WAVES) / 0.02, 0, 1)
    ys = mean + (ys - mean) * (1 + (amp - 1) * ramp)
    zs = np.where(zs > WAVES, WAVES + p["lam"] * (zs - WAVES), zs)
    return zs, ys


def segment(first, last, growth=GROWTH):
    """Cells, expansion ratio and length of a geometric run from size `first` to `last`."""
    n = max(1, math.ceil(math.log(last / first) / math.log(growth)) + 1)
    return n, last / first, first * (growth**n - 1) / (growth - 1)


def cross_grading(level):
    """Wall-normal grading of every block touching the channel: graded layers at hub and shroud, uniform core.
    Fractions are of the local gap, so the first cell scales with it."""
    gap, core = 0.045, 2.5e-4 / level
    n_w, r_w, t_w = segment(WALL_CELL, core)
    n_c = math.ceil((gap - 2 * t_w) / core)
    f = t_w / gap
    return 2 * n_w + n_c, f"(({f:.5f} {n_w} {r_w:.4g}) ({1 - 2 * f:.5f} {n_c} 1) ({f:.5f} {n_w} {1 / r_w:.4g}))"


def stream_grading(x_end, level):
    """Streamwise: 1 mm over the nozzle, 0.25 mm over the waves, a 5%-growth transition between. The nozzle cell is
    capped at 1.2 mm so the wall cells at the throat (~1.5 um) stay under checkMesh's aspect-ratio limit of 1000."""
    coarse, fine = min(1.0e-3 / level, 1.2e-3), 2.5e-4 / level
    n_t, r_t, l_t = segment(fine, coarse, 1.05)
    a = WAVES - l_t
    n_a, n_b = math.ceil(a / coarse), math.ceil((x_end - WAVES) / fine)
    L = x_end
    return n_a + n_t + n_b, (f"(({a / L:.5f} {n_a} 1) ({l_t / L:.5f} {n_t} {1 / r_t:.4g}) "
                             f"({(x_end - WAVES) / L:.5f} {n_b} 1))")


def under(height, coarse, top):
    """Blocks below the hub level (ahead of and behind the article) share a face with the channel's wall-graded
    cells: grade them up to that size so no interior face carries a 1000x volume jump."""
    n_g, r_g, l_g = segment(top, coarse)
    n_u = max(1, math.ceil((height - l_g) / coarse))
    f = l_g / height
    return f"(({1 - f:.5f} {n_u} 1) ({f:.5f} {n_g} {1 / r_g:.4g}))", n_u + n_g


def block_mesh(zs, ys, level):
    xe, h0, he = zs[-1], ys[0], ys[-1]
    x_out = xe + DUMP
    ny, ygrad = cross_grading(level)
    nx, xgrad = stream_grading(xe, level)
    n_in = math.ceil(-X_IN / min(2e-3 / level, 2e-3))  # its bottom row meets ~4 um cells at the hub level
    n_out = math.ceil(DUMP / (5e-4 / level))
    lo_in, n_lo_in = under(H + h0, 2e-3 / level, WALL_CELL * -h0 / 0.045)
    lo_out, n_lo_out = under(H + he, 5e-4 / level, WALL_CELL * -he / 0.045)
    v = [(X_IN, -H), (0, -H), (0, h0), (X_IN, h0), (0, 0), (X_IN, 0), (xe, he), (xe, 0),
         (x_out, he), (x_out, 0), (xe, -H), (x_out, -H)]
    nv = len(v)
    verts = "\n".join(f"    ({x:.6f} {y:.6f} {z})" for z in (0, 1e-3) for x, y in v)

    def hexb(a, b, c, d, n1, n2, grad):
        return f"    hex ({a} {b} {c} {d} {a + nv} {b + nv} {c + nv} {d + nv}) ({n1} {n2} 1) simpleGrading {grad}"

    blocks = "\n".join([
        hexb(0, 1, 2, 3, n_in, n_lo_in, f"(1 {lo_in} 1)"),
        hexb(3, 2, 4, 5, n_in, ny, f"(1 {ygrad} 1)"),
        hexb(2, 6, 7, 4, nx, ny, f"({xgrad} {ygrad} 1)"),
        hexb(6, 8, 9, 7, n_out, ny, f"(1 {ygrad} 1)"),
        hexb(10, 11, 8, 6, n_out, n_lo_out, f"(1 {lo_out} 1)"),
    ])
    pts = lambda z: " ".join(f"({x:.6f} {y:.6f} {z})" for x, y in zip(zs[1:-1], ys[1:-1]))
    edges = f"    polyLine 2 6 ({pts(0)})\n    polyLine {2 + nv} {6 + nv} ({pts(1e-3)})"
    face = lambda a, b: f"({a} {b} {b + nv} {a + nv})"
    patches = {
        "inlet": ("patch", [face(0, 3), face(3, 5)]),
        # One non-reflecting outlet over the jet and the dump. A separate totalPressure dump patch let the jet's lower
        # edge leave supersonically through a fixed static pressure and diverged (Run99205).
        "outlet": ("patch", [face(11, 8), face(8, 9)]),
        "shroud": ("wall", [face(5, 4), face(4, 7), face(7, 9)]),
        "hub": ("wall", [face(2, 6)]),
        "body": ("wall", [face(1, 0), face(1, 2), face(6, 10), face(10, 11)]),
    }
    quads = [(0, 3, 2, 1), (3, 5, 4, 2), (2, 4, 7, 6), (6, 7, 9, 8), (10, 6, 8, 11)]
    patches["frontAndBack"] = ("empty", [f"({a} {b} {c} {d})" for a, b, c, d in quads]
                               + [f"({a + nv} {d + nv} {c + nv} {b + nv})" for a, b, c, d in quads])
    bnd = "\n".join(f"    {name}\n    " + "{" + f"\n        type {t};\n        faces\n        (\n"
                    + "\n".join(f"            {q}" for q in faces) + "\n        );\n    }"
                    for name, (t, faces) in patches.items())
    head = "FoamFile\n" + "{" + "\n    format ascii;\n    class dictionary;\n    object blockMeshDict;\n" + "}" + "\n\n"
    return (head + f"convertToMeters 1;\n\nvertices\n(\n{verts}\n);\n\nblocks\n(\n{blocks}\n);\n\n"
            f"edges\n(\n{edges}\n);\n\nboundary\n(\n{bnd}\n);\n")


def mesh():
    p = params()
    zs, ys = contour(p)
    Path("system/blockMeshDict").write_text(block_mesh(zs, ys, p["level"]))
    np.savetxt("constant/hub.csv", np.c_[zs, ys], delimiter=",", header="x_m,y_m", comments="", fmt="%.7f")
    unused = {"SST": ("nuTilda",), "SA": ("k", "omega")}[p["model"]]
    for name in unused:
        Path("0", name).unlink(missing_ok=True)


def area_ratio(M):
    return (1 / M) * ((2 / (G + 1)) * (1 + (G - 1) / 2 * M * M)) ** ((G + 1) / (2 * (G - 1)))


def mach(ar, supersonic):
    lo, hi = (1.0, 50.0) if supersonic else (1e-6, 1.0)
    return brentq(lambda m: area_ratio(m) - max(ar, 1.0), lo, hi)


def centres():
    import vtk
    from vtk.util.numpy_support import vtk_to_numpy

    r = vtk.vtkOpenFOAMReader()
    r.SetFileName("system/controlDict")
    r.UpdateInformation()
    r.DisableAllPatchArrays()
    r.SetPatchArrayStatus("internalMesh", 1)
    r.Update()
    it = r.GetOutput().NewIterator()
    it.InitTraversal()
    cc = vtk.vtkCellCenters()
    cc.SetInputData(it.GetCurrentDataObject())
    cc.Update()
    return vtk_to_numpy(cc.GetOutput().GetPoints().GetData())[:, :2]


def write_internal(name, cls, values):
    path = Path("0", name)
    head, tail = path.read_text().split("internalField", 1)
    tail = tail.split(";", 1)[1]
    rows = "\n".join(f"{v:.6g}" for v in values) if values.ndim == 1 else "\n".join(
        f"({u:.6g} {w:.6g} 0)" for u, w in values)
    path.write_text(f"{head}internalField nonuniform List<{cls}>\n{len(values)}\n(\n{rows}\n);{tail}")


def warm(p, x, y, hx, hy):
    """Fields of a converged reference solution (constant/reference-<model>.npz: cell centres, its hub contour, p, T,
    U and the turbulence fields of that model) interpolated onto this mesh, or None without one.

    Over the article both meshes are mapped to channel coordinates (x', eta) with eta = y / y_hub(x): 1 on the hub,
    0 on the shroud, and x' the reference position (the wave stretch undone). Each new wall cell then inherits a
    reference wall cell. Plain (x, y) interpolation put mid-channel velocities into the wall cells wherever a crest
    rose above the reference crest, and the case died in 17 iterations."""
    path = Path(f"constant/reference-{p['model']}.npz")
    if not path.exists():
        return None
    from scipy.interpolate import LinearNDInterpolator, NearestNDInterpolator

    ref = np.load(path)
    rhx, rhy = ref["hub_x"], ref["hub_y"]
    names = [n for n in ref.files if n not in ("x", "y", "hub_x", "hub_y", "pb")]
    vals = np.column_stack([ref[n] for n in names])

    def channel(xs, ys, cx, cy):
        inside = (xs >= 0) & (xs <= cx[-1])
        eta = np.where(inside, ys / np.interp(xs, cx, cy), np.nan)
        return inside, eta

    xr = np.where(x > WAVES, WAVES + (x - WAVES) / p["lam"], x)  # new position -> reference position
    xr = np.where(x > hx[-1], rhx[-1] + (x - hx[-1]), xr)  # the dump follows the article's end
    r_in, r_eta = channel(ref["x"], ref["y"], rhx, rhy)
    n_in, n_eta = channel(x, y, hx, hy)
    out = np.full((len(x), vals.shape[1]), np.nan)
    for want, have, q, qr in ((n_in, r_in, np.c_[xr, n_eta], np.c_[ref["x"], r_eta]),
                              (~n_in, ~r_in, np.c_[xr, y], np.c_[ref["x"], ref["y"]])):
        if want.any():
            out[want] = LinearNDInterpolator(qr[have], vals[have])(q[want])
            gap = want & np.isnan(out).any(1)
            if gap.any():
                out[gap] = NearestNDInterpolator(qr[have], vals[have])(q[gap])
    cols, i = {}, 0
    for n in names:
        w = 1 if ref[n].ndim == 1 else ref[n].shape[1]
        cols[n] = out[:, i] if w == 1 else out[:, i : i + w]
        i += w
    cols["pb_ref"] = float(ref["pb"]) if "pb" in ref.files else p["pb"]
    return cols


def init():
    """Warm start from constant/reference-<model>.npz when present; otherwise a quasi-1D isentropic field: subsonic to the
    throat, supersonic after; turbulent boundary layers at constant total enthalpy; flow angle blended from the hub
    slope to the flat shroud; dead zones at rest."""
    p = params()
    hx, hy = np.loadtxt("constant/hub.csv", delimiter=",", skiprows=1).T
    xy0 = centres()
    w = warm(p, xy0[:, 0], xy0[:, 1], hx, hy)
    if w is not None:
        # The dump below the article's end starts at rest at this case's back pressure, as the boundary there
        # imposes it: a reference at another pb left a jump that entered at the dead zone's huge local time steps
        # and heated the dump floor 300 -> 460 K in eight iterations.
        # Only when this case's back pressure differs from the reference's: rebuilding the dump's recirculation is
        # slow under local time stepping and feeds upstream through the subsonic SR2 bubble (Run99206 drifted 2% in
        # the measured section over 12k iterations after an unneeded reset).
        if abs(p["pb"] / float(w.pop("pb_ref", p["pb"])) - 1) > 0.02:
            dead = (xy0[:, 0] > hx[-1]) & (xy0[:, 1] <= hy[-1])
            w["p"][dead], w["T"][dead], w["U"][dead] = p["pb"], p["T0"], 0.0
        for name, cls in (("p", "scalar"), ("T", "scalar"), ("U", "vector"), ("k", "scalar"), ("omega", "scalar"),
                          ("nuTilda", "scalar"), ("nut", "scalar"), ("alphat", "scalar")):
            if name in w and Path("0", name).exists():
                write_internal(name, cls, w[name])
        print(f"{len(xy0)} cells, warm start from constant/reference-{p['model']}.npz")
        return
    gap = -hy
    throat, x_t = gap.min(), hx[np.argmin(gap)]
    x, y = xy0[:, 0], xy0[:, 1]

    M = np.zeros_like(x)
    channel = (x >= 0) & (x <= hx[-1])  # the body is not meshed: every cell over the article is channel flow
    for i in np.where(channel)[0]:
        M[i] = mach(np.interp(x[i], hx, gap) / throat, x[i] > x_t)
    M[(x < 0) & (y > hy[0])] = mach(gap[0] / throat, False)
    jet = (x > hx[-1]) & (y > hy[-1])
    M[jet] = mach(gap[-1] / throat, True)

    f = 1 + (G - 1) / 2 * M**2
    pr = p["p0"] / f ** (G / (G - 1))
    pr[(x > hx[-1]) & (y <= hy[-1])] = p["pb"]
    u = M * np.sqrt(G * R * p["T0"] / f)
    wall = np.minimum(-y, np.where(x >= 0, y - np.interp(x, hx, hy), np.inf))
    u *= np.where(wall < SUBLAYER, (SUBLAYER / BL) ** (1 / 7) * wall / SUBLAYER,
                  np.clip(wall / BL, 0, 1) ** (1 / 7))
    T = p["T0"] - u**2 / (2 * G * R / (G - 1))
    theta = np.where(channel, np.clip(y / np.interp(x, hx, hy), 0, 1), 0) * np.interp(
        x, hx, np.arctan(np.gradient(hy, hx)))

    write_internal("p", "scalar", pr)
    write_internal("T", "scalar", T)
    write_internal("U", "vector", np.c_[u * np.cos(theta), u * np.sin(theta)])
    print(f"{len(x)} cells, throat {throat * 1e3:.2f} mm at x = {x_t:.3f} m, exit M {M[jet].max():.2f}")


if __name__ == "__main__":
    {"mesh": mesh, "init": init}[sys.argv[1]]()
