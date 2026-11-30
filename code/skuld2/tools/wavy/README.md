# tools/wavy

Reproduction of Braun et al. 2024 (wavy wall, Mach 2, LEAF) and the checks every wavy run gets. Decisions and their
evidence: skuld2-eggs `experiments/wavy-wall/`; failures and fixes: `lessons/2026-11-20-shockfluid-steady-rans.md`.
Run Python beside solvers with `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1`.

| script | what |
|---|---|
| `digitise.py` | hub contour from thesis Fig. 4.1; panel a vs b cross-check (0.25 mm on the nozzle) |
| `digitise_fig4.py` | paper Fig. 4 wall P0/P: Scanivalve, Kulite (error bars), PSP (min-max band), Braun's RANS |
| `post.py` | wall p (10-30 um band), Cf, separation/reattachment, shock onset, Mach and theta at z = 0.30 m, `wall.png` |
| `render.py` | Mach (full section) and numerical schlieren from cell `grad(rho)` |
| `shocks.py` | shock angles: Radon line search + ridge fit, R^2 >= 0.96 (the paper's acceptance) |
| `checks.py` | deterministic verdicts, `post/checks.json` |

The template `templates/wavy-2d` is the single source of geometry, mesh and initial field (`case/system/wavy.py`).
`case.py` is only the generator of the grid-study meshes (L05, L0.71, L1), kept so the three levels stay identical
in construction. Warm starts read `case/constant/reference-<model>.npz` (not tracked; `reference.py` writes it from a
run that passes `checks.py`). Without it a case starts from the quasi-1D field and needs ~30k iterations.

| `queue.py` | sweep runner: Sobol design, claims shared across hosts, case pack, case-run, sample, checks; reports run events to Odin and collects each finished export |
| `convergence.py` | wall pressure and separation at every write: the iteration count a sweep needs |
| `gci.py` | grid convergence index from three levels (Celik et al. 2008) |
| `compare.py` | hub P0/P of several runs against all of Braun's data |
| `reference.py` | a converged run as the template's warm start |

## Checks and why each exists
- **y+ max on hub and shroud <= 3.** Low-Re SST and SA need the first cell inside the sublayer.
- **T max / T0 <= 1.05.** Steady flow cannot exceed the reservoir by more than the boundary-layer overshoot.
- **Mass-weighted T0 / T0 = 1 +/- 0.5% at two stations.** Energy conservation across the channel.
- **Local T0 max / T0 <= 1.05.** Catches energy that is conserved but misplaced. It found the Cv/Cp error in the
  turbulent heat flux, which the conservation check passed.
- **Inlet/outlet mass imbalance <= 0.5%.** Steadiness and conservation.
- **Separation drift between the last two writes <= 0.002 z/L; hub wall log-p change <= 1% rms.** Convergence on
  the quantities reported, not on residuals.
- **Validation (measured configuration only).**
  - Scanivalve P0/P median error.
  - Momentum thickness at the paper's reference station.
  - Separation-shock onset against 0.722-0.725 and 0.82-0.83.
  - Shock angles against Table 4 (tolerance 2 sd + 0.5 deg).

## Measurement choices
- **Wall pressure is read at 10-30 um (y+ ~ 5), not in the first cell.** The 2.5 um cells carry a 2% ripple from the
  Kurganov flux at near-zero local Mach. Ripple against wall distance: 1.6-2.0% at 0-4 um, 0.5% at 10-30 um,
  0.35% at 0.1-1 mm. dp/dy = 0 across the 30 um sublayer.
- **Separation-shock position is reported as both onset (pressure minimum) and steepest rise.** The paper's numbers
  sit at the onset.
- **Schlieren is log |grad rho| from cell gradients.** Differentiating an interpolant prints the triangulation.
