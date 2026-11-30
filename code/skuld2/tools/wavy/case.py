# Source: skuld2 (private repo) tools/wavy/case.py at 6b7e8b9, verbatim.
# Shows: wavy-wall geometry generation: Braun's measured wall plus the design knobs and extra waves.
"""Write an OpenFOAM-14 shockFluid case for the LEAF wavy test article (Braun et al. 2024).

    python case.py <hub.csv> <case-dir> [--level 1] [--amp 1.0] [--p0 2e5] [--T0 290] [--pb 16e3] [--Tu 0.05]

Coordinates: x streamwise (thesis z), y up, shroud at y = 0, tunnel floor at y = -H. The test article sits on the floor
from x = 0 to its end; its upper surface is the digitised hub. Upstream and downstream blocks copy the domain of
Braun's design RANS (thesis Fig. 4.1a). `--amp` scales the three waves about the smooth mean contour.
"""

import argparse
import math
from pathlib import Path

import numpy as np
from scipy.interpolate import UnivariateSpline
from scipy.signal import savgol_filter

H = 0.1655  # floor to shroud (thesis Fig. 4.1a: 489.5 px at 2955 px/m; paper Fig. 1a: 0.165 m)
X_IN = -0.0445  # inlet plane (thesis Fig. 4.1a, left edge of the RANS domain)
X_OUT = 0.581  # outlet plane (thesis Fig. 4.1a, right edge)
WAVES = 0.33  # waves start here; upstream of it the contour is the smooth nozzle
SIGMA = 1.0e-4  # digitising noise of the hub stroke [m]
WALL_CELL = 2.5e-6  # first cell height at a 45 mm gap (y+ ~ 1 at Mach 2, see PROGRESS.md)
GROWTH = 1.15


def contour(path, amp):
    z, y = np.loadtxt(path, delimiter=",", skiprows=1).T
    # Smoothing spline at the digitising noise (0.34 mm pixels: sigma ~ 0.1 mm). A moving-window filter left slope
    # jitter of ~4 deg over 2 mm, i.e. bumps hundreds of wall cells tall that the machined surface does not have.
    # Odd reflection past the trailing edge so the spline's free end does not curl (it doubled the last 4 mm's slope).
    n = 40
    zp = np.r_[z, 2 * z[-1] - z[-2 : -n - 2 : -1]]
    end = np.polyval(np.polyfit(z[-15:], y[-15:], 1), z[-1])  # robust end point (5 mm line fit)
    yp = np.r_[y, 2 * end - y[-2 : -n - 2 : -1]]
    fit = UnivariateSpline(zp, yp, k=4, s=len(zp) * SIGMA**2)
    z = np.r_[np.linspace(0.0, z[0], 8, endpoint=False), z]  # the first 6 mm hide under the axis ticks: extrapolate
    y = fit(z)
    if amp != 1.0:
        mean = savgol_filter(y, 2 * (int(0.058 / np.diff(z).mean()) // 2) + 1, 1)
        w = np.clip((z - WAVES) / 0.02, 0, 1)
        y = mean + (y - mean) * (1 + (amp - 1) * w)
    zs = np.linspace(0.0, z[-1], 600)
    return zs, np.interp(zs, z, y)


def segment(length, first, last, growth=GROWTH):
    """Cells and blockMesh expansion ratio for a run from size `first` to `last` (geometric, capped growth)."""
    n = max(1, math.ceil(math.log(last / first) / math.log(growth)) + 1)
    length_cells = first * (growth**n - 1) / (growth - 1)
    return n, last / first, length_cells


def cross_grading(level):
    """Wall-normal grading shared by every block that touches the channel: graded layers at hub and shroud, a uniform
    core. Fractions are of the local gap, so the first cell scales with it."""
    gap = 0.045
    core = 2.5e-4 / level
    n_w, r_w, t_w = segment(gap, WALL_CELL, core)
    n_c = math.ceil((gap - 2 * t_w) / core)
    f_w = t_w / gap
    spec = f"(({f_w:.5f} {n_w} {r_w:.4g}) ({1 - 2 * f_w:.5f} {n_c} 1) ({f_w:.5f} {n_w} {1 / r_w:.4g}))"
    return 2 * n_w + n_c, spec


def stream_grading(x_end, level):
    """Streamwise: 1 mm over the smooth nozzle, 0.25 mm over the waves, joined by a geometric transition."""
    coarse, fine = 1.0e-3 / level, 2.5e-4 / level
    n_t, r_t, l_t = segment(0, fine, coarse, 1.05)
    a = WAVES - l_t
    n_a = math.ceil(a / coarse)
    n_b = math.ceil((x_end - WAVES) / fine)
    L = x_end
    spec = f"(({a / L:.5f} {n_a} 1) ({l_t / L:.5f} {n_t} {1 / r_t:.4g}) ({(x_end - WAVES) / L:.5f} {n_b} 1))"
    return n_a + n_t + n_b, spec


def under(height, coarse, top):
    """Blocks below the hub level (ahead of and behind the test article) share a face with the channel's wall-graded
    cells: grade them up to that cell size so no interior face has a 1000x volume jump."""
    n_g, r_g, l_g = segment(height, top, coarse)
    n_u = max(1, math.ceil((height - l_g) / coarse))
    f = l_g / height
    return f"(({1 - f:.5f} {n_u} 1) ({f:.5f} {n_g} {1 / r_g:.4g}))", n_u + n_g


def block_mesh(zs, ys, level):
    xe = zs[-1]
    h0, he = ys[0], ys[-1]
    ny, ygrad = cross_grading(level)
    nx, xgrad = stream_grading(xe, level)
    n_in = math.ceil(-X_IN / (2e-3 / level))
    n_out = math.ceil((X_OUT - xe) / (5e-4 / level))
    lo_in, n_lo_in = under(H + h0, 2e-3 / level, WALL_CELL * -h0 / 0.045)
    lo_out, n_lo_out = under(H + he, 5e-4 / level, WALL_CELL * -he / 0.045)
    v = [
        (X_IN, -H), (0, -H), (0, h0), (X_IN, h0),  # 0-3 lower inlet block
        (0, 0), (X_IN, 0),  # 4-5 upper inlet block top
        (xe, he), (xe, 0),  # 6-7 channel exit
        (X_OUT, he), (X_OUT, 0),  # 8-9 dump upper
        (xe, -H), (X_OUT, -H),  # 10-11 dump lower
    ]
    nv = len(v)
    verts = "\n".join(f"    ({x:.6f} {y:.6f} 0)" for x, y in v) + "\n" + "\n".join(
        f"    ({x:.6f} {y:.6f} 1e-3)" for x, y in v
    )

    def hexb(a, b, c, d, nx_, ny_, grad):
        return f"    hex ({a} {b} {c} {d} {a + nv} {b + nv} {c + nv} {d + nv}) ({nx_} {ny_} 1) simpleGrading {grad}"

    blocks = [
        hexb(0, 1, 2, 3, n_in, n_lo_in, f"(1 {lo_in} 1)"),
        hexb(3, 2, 4, 5, n_in, ny, f"(1 {ygrad} 1)"),
        hexb(2, 6, 7, 4, nx, ny, f"({xgrad} {ygrad} 1)"),
        hexb(6, 8, 9, 7, n_out, ny, f"(1 {ygrad} 1)"),
        hexb(10, 11, 8, 6, n_out, n_lo_out, f"(1 {lo_out} 1)"),
    ]
    pts = " ".join(f"({x:.6f} {y:.6f} {{z}})" for x, y in zip(zs[1:-1], ys[1:-1]))
    edges = f"    polyLine 2 6 ({pts.format(z=0)})\n    polyLine {2 + nv} {6 + nv} ({pts.format(z='1e-3')})"

    def face(a, b):
        return f"({a} {b} {b + nv} {a + nv})"

    patches = {
        "inlet": ("patch", [face(0, 3), face(3, 5)]),
        "outlet": ("patch", [face(11, 8), face(8, 9)]),
        "shroud": ("wall", [face(5, 4), face(4, 7), face(7, 9)]),
        "hub": ("wall", [face(2, 6)]),
        "body": ("wall", [face(1, 0), face(1, 2), face(6, 10), face(10, 11)]),
    }
    bnd = "\n".join(
        f"    {name}\n    {{\n        type {t};\n        faces\n        (\n"
        + "\n".join(f"            {f}" for f in faces)
        + "\n        );\n    }"
        for name, (t, faces) in patches.items()
    )
    empty = "    frontAndBack\n    {\n        type empty;\n        faces\n        (\n" + "\n".join(
        f"            ({b[0]} {b[1]} {b[2]} {b[3]})\n            ({b[0] + nv} {b[3] + nv} {b[2] + nv} {b[1] + nv})"
        for b in [(0, 3, 2, 1), (3, 5, 4, 2), (2, 4, 7, 6), (6, 7, 9, 8), (10, 6, 8, 11)]
    ) + "\n        );\n    }"
    cells = n_in * (n_lo_in + ny) + nx * ny + n_out * (ny + n_lo_out)
    return (
        f"convertToMeters 1;\n\nvertices\n(\n{verts}\n);\n\nblocks\n(\n" + "\n".join(blocks)
        + f"\n);\n\nedges\n(\n{edges}\n);\n\nboundary\n(\n{bnd}\n{empty}\n);\n"
    ), cells


HEADER = "FoamFile\n{{\n    format ascii;\n    class {cls};\n    object {obj};\n}}\n\n"


def field(obj, cls, dims, internal, bcs):
    body = "\n".join(f"    {p}\n    {{\n" + "".join(f"        {k} {v};\n" for k, v in bc.items()) + "    }" for p, bc in bcs.items())
    return (
        HEADER.format(cls=cls, obj=obj)
        + f"dimensions {dims};\n\ninternalField uniform {internal};\n\nboundaryField\n{{\n{body}\n"
        + "    frontAndBack\n    {\n        type empty;\n    }\n}\n"
    )


TURB = {"SST": ("kOmegaSST", ("k", "omega")), "SA": ("SpalartAllmaras", ("nuTilda",))}
# SA inflow: nuTilda = 5 nu at the inlet (2 bar, 290 K: nu = 7.5e-6 m2/s), the fully turbulent value of Spalart and
# Rumsey, AIAA J. 45 (2007).
NUTILDA_IN = 3.8e-5


def initial_fields(a):
    walls = ("hub", "shroud", "body")
    k0, om0 = 1e-3, 1e3

    def per(inlet, outlet, wall):
        return {"inlet": inlet, "outlet": outlet, **{w: wall for w in walls}}

    zero_u = "uniform (0 0 0)"
    return {
        "p": field("p", "volScalarField", "[pressure]", a.pb, per(
            {"type": "totalPressure", "p0": f"uniform {a.p0}", "psi": "psi", "gamma": 1.4, "value": f"uniform {a.p0}"},
            {"type": "waveTransmissive", "field": "p", "psi": "psi", "gamma": 1.4, "fieldInf": a.pb, "lInf": 0.05,
             "value": f"uniform {a.pb}"},
            {"type": "zeroGradient"})),
        "T": field("T", "volScalarField", "[temperature]", a.T0, per(
            {"type": "totalTemperature", "T0": f"uniform {a.T0}", "gamma": 1.4, "value": f"uniform {a.T0}"},
            {"type": "inletOutlet", "inletValue": f"uniform {a.T0}", "value": f"uniform {a.T0}"},
            {"type": "zeroGradient"})),
        "U": field("U", "volVectorField", "[velocity]", "(0 0 0)", per(
            {"type": "pressureInletOutletVelocity", "value": zero_u},
            {"type": "inletOutlet", "inletValue": zero_u, "value": zero_u},
            {"type": "noSlip"})),
        "k": field("k", "volScalarField", "[turbulentKineticEnergy]", k0, per(
            {"type": "turbulentIntensityKineticEnergyInlet", "intensity": a.Tu, "value": f"uniform {k0}"},
            {"type": "inletOutlet", "inletValue": f"uniform {k0}", "value": f"uniform {k0}"},
            {"type": "fixedValue", "value": "uniform 1e-10"})),
        "omega": field("omega", "volScalarField", "[turbulentOmega]", om0, per(
            {"type": "turbulentMixingLengthFrequencyInlet", "mixingLength": a.lmix, "value": f"uniform {om0}"},
            {"type": "inletOutlet", "inletValue": f"uniform {om0}", "value": f"uniform {om0}"},
            {"type": "omegaWallFunction", "value": f"uniform {om0}"})),
        "nuTilda": field("nuTilda", "volScalarField", "[kinematicViscosity]", NUTILDA_IN, per(
            {"type": "fixedValue", "value": f"uniform {NUTILDA_IN}"},
            {"type": "inletOutlet", "inletValue": f"uniform {NUTILDA_IN}", "value": f"uniform {NUTILDA_IN}"},
            {"type": "fixedValue", "value": "uniform 0"})),
        "nut": field("nut", "volScalarField", "[turbulentViscosity]", 0, per(
            {"type": "calculated", "value": "uniform 0"},
            {"type": "calculated", "value": "uniform 0"},
            {"type": "nutLowReWallFunction", "value": "uniform 0"})),
        "alphat": field("alphat", "volScalarField", "[dynamicDiffusivity]", 0, per(
            {"type": "calculated", "value": "uniform 0"},
            {"type": "calculated", "value": "uniform 0"},
            {"type": "compressible::alphatWallFunction", "value": "uniform 0"})),
    }


SYSTEM = {
    "controlDict": """solver shockFluid;
startFrom latestTime;
startTime 0;
stopAt endTime;
endTime {iters};
deltaT 1;
writeControl timeStep;
writeInterval {write};
purgeWrite 3;
writeFormat binary;
writePrecision 10;
timePrecision 8;
runTimeModifiable true;

functions
{
    #includeFunc patchAverage(name=pIn, patch=inlet, fields=(p))
    #includeFunc wallShearStress(patches=(hub shroud))
    #includeFunc yPlus
    #includeFunc MachNo
    #includeFunc cellMax(fields=(T p {turb}))
    #includeFunc cellMin(fields=(T p))
    #includeFunc residuals(fields=(rho U e {turb}))
}
""",
    "fvSchemes": """fluxScheme Kurganov;

ddtSchemes { default localEuler; }
gradSchemes { default Gauss linear; }
divSchemes
{
    default none;
    div(phi,k) bounded Gauss limitedLinear 1;
    div(phi,omega) bounded Gauss limitedLinear 1;
    div(phi,nuTilda) bounded Gauss limitedLinear 1;
}
laplacianSchemes { default Gauss linear corrected; }
interpolationSchemes
{
    default linear;
    reconstruct(rho) vanAlbada;
    reconstruct(U) vanAlbadaV;
    reconstruct(T) vanAlbada;
}
snGradSchemes { default corrected; }
wallDist { method meshWave; }
""",
    "fvSolution": """solvers
{
    "(rho|rhoU|rhoE).*" { solver diagonal; }
    "(U|e).*" { solver PCG; preconditioner DIC; tolerance 1e-10; relTol 0.1; }
    "(k|omega|nuTilda).*" { solver PBiCGStab; preconditioner DILU; tolerance 1e-10; relTol 0.1; }
}

PIMPLE
{
    maxCo {maxCo};
    rDeltaTSmoothingCoeff 0.05;
}
""",
    "decomposeParDict": "numberOfSubdomains {np};\nmethod scotch;\n",
}

CONSTANT = {
    "physicalProperties": """thermoType
{
    type hePsiThermo;
    mixture pureMixture;
    transport sutherland;
    thermo eConst;
    equationOfState perfectGas;
    specie specie;
    energy sensibleInternalEnergy;
}

mixture
{
    specie { molWeight 28.96; }
    thermodynamics { Cv 717.5; Hf 0; }
    transport { As 1.458e-06; Ts 110.4; }
}
""",
    "momentumTransport": "simulationType RAS;\n\nRAS\n{\n    model {model};\n    turbulence on;\n}\n",
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("hub")
    ap.add_argument("case", type=Path)
    ap.add_argument("--level", type=float, default=1.0)
    ap.add_argument("--amp", type=float, default=1.0)
    ap.add_argument("--p0", type=float, default=2.0e5)
    ap.add_argument("--T0", type=float, default=290.0)
    ap.add_argument("--pb", type=float, default=16.0e3)
    ap.add_argument("--Tu", type=float, default=0.05)  # hot wire, 4-6% (paper appendix)
    ap.add_argument("--lmix", type=float, default=5e-3)
    ap.add_argument("--iters", type=int, default=30000)
    ap.add_argument("--maxCo", type=float, default=0.5)
    ap.add_argument("--np", type=int, default=8)
    ap.add_argument("--model", choices=TURB, default="SST")
    a = ap.parse_args()

    zs, ys = contour(a.hub, a.amp)
    mesh, cells = block_mesh(zs, ys, a.level)
    for d in ("0", "constant", "system"):
        (a.case / d).mkdir(parents=True, exist_ok=True)
    (a.case / "system/blockMeshDict").write_text(HEADER.format(cls="dictionary", obj="blockMeshDict") + mesh)
    for name, text in SYSTEM.items():
        subs = dict(iters=a.iters, write=max(1000, a.iters // 10), maxCo=a.maxCo, np=a.np, turb=" ".join(TURB[a.model][1]))
        for key, val in subs.items():
            text = text.replace("{" + key + "}", str(val))
        (a.case / "system" / name).write_text(HEADER.format(cls="dictionary", obj=name) + text)
    for name, text in CONSTANT.items():
        text = text.replace("{model}", TURB[a.model][0])
        (a.case / "constant" / name).write_text(HEADER.format(cls="dictionary", obj=name) + text)
    unused = {"k", "omega", "nuTilda"} - set(TURB[a.model][1])
    for name, text in initial_fields(a).items():
        if name not in unused:
            (a.case / "0" / name).write_text(text)
    np.savetxt(a.case / "hub.csv", np.c_[zs, ys], delimiter=",", header="x_m,y_m", comments="", fmt="%.6f")
    print(f"{a.case}: ~{cells} cells, hub {zs[0]:.3f}-{zs[-1]:.3f} m")


if __name__ == "__main__":
    main()
