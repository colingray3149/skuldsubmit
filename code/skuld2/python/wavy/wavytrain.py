# Source: skuld2 (private repo) python/wavy/wavytrain.py at 6b7e8b9, verbatim.
# Shows: PhysicsNeMo surrogate training: Transolver, GeoTransolver, FNO, DoMINO, wall CNN.
"""Train wavy-wall surrogates: wave amplitudes, stretch and back pressure -> hub and shroud wall p/p0 and tau/p0.

  wavytrain.py <data dir> <out dir> --model wall|mlp|transolver|domino|geotransolver [--epochs N] [--jump W]
              [--holdout 20] [--holdout-seed 0]

<data dir> holds wavydata samples (*.npz or <run>/sample.npz). The measured configuration (a1 = a2 = a3 = lam = 1,
pb = 16 kPa) is never trained on (--keep-baseline is for smoke tests only). A seeded `--holdout` of the sweep is held
out: training curves report it and the checkpoint kept is the epoch with the lowest held-out hub p/p0 relative L2.
  wall        1D dilated residual CNN on the 800-point wall grid: x, y_wall, slope and the five parameters per point.
  mlp         baseline: an MLP from the five parameters straight to the 4 x 800 wall values (grid index as coordinate).
  transolver  PhysicsNeMo Transolver on the fluid cells (x, y; d_hub, log distances to both walls, parameters) ->
              M, p/p0, T/T0, Ux/a0, Uy/a0. Wall p is read from the predicted cells 10-30 um off the hub (as wavypost
              reads RANS); the sign of tau from the tangential velocity in the cells below 10 um.
  domino      PhysicsNeMo DoMINO, surface mode: hub and shroud as a point cloud plus SDF, pb as the global parameter
              -> p/p0 and tau/p0 at the wall points.
  geotransolver  PhysicsNeMo GeoTransolver on the same 2 x 800 wall points (the Rotor37 surface recipe): per-point
              coordinates, normals and wall flag, the wall points as geometry context, the five parameters as global
              context -> p/p0 and signed tau/p0 from direct heads.
--jump W adds W x the error in normalised p/p0 jumps between adjacent wall points (shock-aware loss; wall, mlp,
domino with all points, geotransolver). Choose W on the held-out curves only.
Writes <out>/<model>.pt (state, normalisation, train/held-out ids) and <out>/<model>-train.json (curves).
"""
import argparse, copy, importlib.util, json, math, os, sys, time
from functools import lru_cache
from pathlib import Path
import numpy as np
import torch
from torch import nn
sys.path.insert(0, str(Path(__file__).parent))
from wavypost import SUBLAYER_BAND  # noqa: E402
from wavydata import N_WALL, X0  # noqa: E402

TEMPLATE = Path(__file__).resolve().parents[2] / "templates/wavy-2d/case"
PNAMES = ["a1", "a2", "a3", "lam", "pb"]
BASE = np.array([1, 1, 1, 1, 16e3])
WAVES = 0.33
FIELDS = ["M", "p/p0", "T/T0", "Ux/a0", "Uy/a0"]


# ---------------------------------------------------------------- data
def sample_files(d):
    d = Path(d)
    return sorted(d.glob("*.npz")) + sorted(d.glob("*/sample.npz"))


def load(f, cells=False):
    z = np.load(f)
    s = dict(id=f.parent.name if f.name == "sample.npz" else f.stem, P=z["params"][:5].astype(np.float64),
             x=z["hub"][:, 0].astype(np.float64), y=z["hub"][:, 1].astype(np.float64), hub=z["hub"], shroud=z["shroud"])
    if cells:
        s["cells"] = z["cells"]
    return s


def is_base(P):
    return bool(np.allclose(P, BASE, rtol=1e-4))


def split(files, n, seed, keep_baseline=False):
    """Held-out ids: a seeded n of the sweep, never the measured configuration."""
    P = {f: np.load(f)["params"][:5] for f in files}
    pool = [f for f in files if keep_baseline or not is_base(P[f])]
    if len(pool) <= n:
        raise SystemExit(f"{len(pool)} samples cannot hold out {n} and still train")
    perm = np.random.default_rng(seed).permutation(len(pool))
    return [pool[i] for i in sorted(perm[n:])], [pool[i] for i in sorted(perm[:n])]


@lru_cache(maxsize=None)
def _template():
    env = dict(os.environ)  # the template sets OMP_NUM_THREADS=1 on import
    spec = importlib.util.spec_from_file_location("wavytpl", TEMPLATE / "system/wavy.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    os.environ.clear(); os.environ.update(env)
    return m


@lru_cache(maxsize=4096)
def contour(a1, a2, a3, lam):
    """The template's own hub contour, so a new design is the geometry the sweep would have meshed."""
    cwd = os.getcwd(); os.chdir(TEMPLATE)
    try:
        return _template().contour(dict(a1=a1, a2=a2, a3=a3, lam=lam))
    finally:
        os.chdir(cwd)


def morph(ref, x, y, lam):
    """A reference case's cells moved onto a new contour: streamwise through the stretch, each column rescaled
    between hub and shroud, so the wall grading (and the 10-30 um band) survives."""
    cx, cy = ref["cells"][:, 0].astype(np.float64), ref["cells"][:, 1].astype(np.float64)
    eta = 1 - cy / np.interp(cx, ref["x"], ref["y"])  # 0 at the hub, 1 at the shroud
    xn = np.where(cx > WAVES, WAVES + (cx - WAVES) * lam / ref["P"][3], cx)
    yh = np.interp(xn, x, y)
    yn = yh * (1 - eta)
    return np.c_[xn, yn, yn - yh].astype(np.float32)


def design(P, ref=None):
    """A case for parameters P (a1 a2 a3 lam pb) that was never simulated: wall grid, contour, optional cells."""
    xs, ys = contour(*map(float, P[:4]))
    x = np.linspace(X0, xs[-1], N_WALL); y = np.interp(x, xs, ys)
    c = dict(id="design", P=np.asarray(P, np.float64), x=x, y=y)
    if ref is not None:
        c["cells"] = morph(ref, x, y, P[3])
    return c


def musd(a, axis):
    """Mean and std; a constant (one training case, or a fixed parameter) is scaled by its own size instead."""
    m, s = a.mean(axis), a.std(axis)
    return np.stack([m, np.where(s > 1e-6 * np.abs(m) + 1e-12, s, np.abs(m) + 1e-12)]).astype(np.float32)


def nz(a, st):
    return (a - st[0]) / st[1]


def bin_to(xw, x, v):
    """Average scattered (x, v) onto the grid xw, interpolating across empty bins."""
    i = np.clip(np.searchsorted(0.5 * (xw[1:] + xw[:-1]), x), 0, len(xw) - 1)
    n = np.bincount(i, minlength=len(xw)); s = np.bincount(i, v, len(xw)); k = n > 0
    return np.interp(xw, xw[k], s[k] / n[k])


def rel_l2(pred, true):
    return float(np.linalg.norm(pred - true) / np.linalg.norm(true))


def fit_loss(pred, true):
    e = pred - true
    return (e ** 2).mean() + 0.1 * e.abs().mean()


def jump_loss(pred_p, true_p, sd):
    """Mean square error of p/p0 differences between adjacent wall points, (B, walls, N_WALL), in units of the
    training jumps' std: weights shocks, which the pointwise loss smears."""
    return (((pred_p.diff(dim=-1) - true_p.diff(dim=-1)) / sd) ** 2).mean()


def jump_sd(walls_p, sd_p):
    """Std of normalised adjacent p jumps over the training walls (walls_p: list of (walls, N_WALL) arrays)."""
    return float(np.concatenate([np.diff(w / sd_p, axis=-1).ravel() for w in walls_p]).std())


# ---------------------------------------------------------------- (a) wall model
class WallNet(nn.Module):
    """Dilated residual 1D CNN. Receptive field > 800 points: a separation feeds pressure upstream over the section."""

    def __init__(self, cin, cout, w=64, dil=(1, 2, 4, 8, 16, 32, 64, 128, 256, 1, 2, 4, 8)):
        super().__init__()
        self.inp, self.out = nn.Conv1d(cin, w, 1), nn.Conv1d(w, cout, 1)
        self.blocks = nn.ModuleList(nn.Sequential(nn.GELU(), nn.Conv1d(w, w, 3, padding=d, dilation=d, padding_mode="replicate"),
                                                  nn.GELU(), nn.Conv1d(w, w, 1)) for d in dil)

    def forward(self, x):
        h = self.inp(x)
        for b in self.blocks:
            h = h + b(h)
        return self.out(h)


def wall_raw(c):
    return np.stack([c["x"], c["y"], np.gradient(c["y"], c["x"])])


def wall_targets(s):
    return np.stack([s["hub"][:, 2], s["hub"][:, 3], s["shroud"][:, 1], s["shroud"][:, 2]]).astype(np.float64)


class Wall:
    kind, cells = "wall", False

    @staticmethod
    def stats(train):
        y = musd(np.concatenate([wall_targets(s) for s in train], 1), 1)
        return dict(P=musd(np.stack([s["P"] for s in train]), 0), xin=musd(np.concatenate([wall_raw(s) for s in train], 1), 1),
                    y=y, dp=jump_sd([wall_targets(s)[[0, 2]] for s in train], y[1][[0, 2], None]))

    def __init__(self, st, dev, jump=0.0):
        self.st, self.dev, self.jump, self.net = st, dev, jump, WallNet(3 + 5, 4).to(dev)

    def inputs(self, cases):
        X = [np.r_[nz(wall_raw(c).T, self.st["xin"]).T, np.repeat(nz(c["P"], self.st["P"])[:, None], N_WALL, 1)] for c in cases]
        return torch.as_tensor(np.stack(X), dtype=torch.float32, device=self.dev)

    def loss(self, cases, points=None):
        y = torch.as_tensor(np.stack([nz(wall_targets(s).T, self.st["y"]).T for s in cases]), dtype=torch.float32, device=self.dev)
        pred = self.net(self.inputs(cases))
        return fit_loss(pred, y) + self.jump * jump_loss(pred[:, [0, 2]], y[:, [0, 2]], self.st["dp"])

    @torch.no_grad()
    def wall(self, cases):
        Y = self.net(self.inputs(cases)).float().cpu().numpy() * self.st["y"][1][None, :, None] + self.st["y"][0][None, :, None]
        return [dict(p=y[0], tau=y[1], sp=y[2], stau=y[3]) for y in Y]


class Mlp(Wall):
    """Baseline: parameters -> all 4 x 800 wall values at once, no geometry or coordinates."""
    kind = "mlp"

    def __init__(self, st, dev, jump=0.0):
        self.st, self.dev, self.jump = st, dev, jump
        self.net = nn.Sequential(nn.Linear(5, 256), nn.GELU(), nn.Linear(256, 256), nn.GELU(), nn.Linear(256, 256), nn.GELU(),
                                 nn.Linear(256, 4 * N_WALL), nn.Unflatten(1, (4, N_WALL))).to(dev)

    def inputs(self, cases):
        return torch.as_tensor(np.stack([nz(c["P"], self.st["P"]) for c in cases]), dtype=torch.float32, device=self.dev)


# ---------------------------------------------------------------- (b) Transolver on cells
def cell_raw(c):
    """Embedding (x, y) and features (d_hub, log10 distances to hub and shroud) per cell."""
    x, y, d = c["cells"][:, 0], c["cells"][:, 1], c["cells"][:, 2]
    return np.c_[x, y], np.c_[d, np.log10(np.maximum(d, 0) + 1e-7), np.log10(np.maximum(-y, 0) + 1e-7)]


class Transolver:
    kind, cells = "transolver", True

    @staticmethod
    def stats(train):
        E, F = zip(*[cell_raw(s) for s in train])
        return dict(P=musd(np.stack([s["P"] for s in train]), 0), emb=musd(np.concatenate(E), 0), f=musd(np.concatenate(F), 0),
                    y=musd(np.concatenate([s["cells"][:, 3:8] for s in train]), 0))

    def __init__(self, st, dev, jump=0.0):
        from physicsnemo.models.transolver import Transolver as T
        self.st, self.dev = st, dev
        self.net = T(functional_dim=3 + 5, embedding_dim=2, out_dim=5, n_layers=6, n_hidden=128, n_head=8, slice_num=64,
                     mlp_ratio=2, use_te=False).to(dev)

    def inputs(self, c, idx=None):
        e, f = cell_raw(c)
        if idx is not None:
            e, f = e[idx], f[idx]
        f = np.c_[nz(f, self.st["f"]), np.repeat(nz(c["P"], self.st["P"])[None], len(f), 0)]
        t = lambda a: torch.as_tensor(a, dtype=torch.float32, device=self.dev)
        return t(nz(e, self.st["emb"])), t(f)

    def loss(self, cases, points):
        E, F, Y = [], [], []
        for s in cases:
            idx = np.random.randint(len(s["cells"]), size=points)
            e, f = self.inputs(s, idx); E.append(e); F.append(f)
            Y.append(torch.as_tensor(nz(s["cells"][idx, 3:8], self.st["y"]), dtype=torch.float32, device=self.dev))
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.dev == "cuda"):
            pred = self.net(torch.stack(F), torch.stack(E))
        return fit_loss(pred.float(), torch.stack(Y))

    @torch.no_grad()
    def fields(self, c):
        e, f = self.inputs(c)
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.dev == "cuda"):
            y = self.net(f[None], e[None])[0].float().cpu().numpy()
        return y * self.st["y"][1] + self.st["y"][0]

    def wall(self, cases):
        out = []
        for c in cases:
            Y = self.fields(c)
            x, y, d = c["cells"][:, 0], c["cells"][:, 1], c["cells"][:, 2]
            s = np.interp(x, c["x"], np.gradient(c["y"], c["x"]))
            ut = (Y[:, 3] + Y[:, 4] * s) / np.sqrt(1 + s * s)  # hub-tangential velocity
            hb, sb = (d > SUBLAYER_BAND[0]) & (d < SUBLAYER_BAND[1]), (-y > SUBLAYER_BAND[0]) & (-y < SUBLAYER_BAND[1])
            hn, sn = (d > 0) & (d < SUBLAYER_BAND[0]), (-y > 0) & (-y < SUBLAYER_BAND[0])
            out.append(dict(p=bin_to(c["x"], x[hb], Y[hb, 1]), tau=bin_to(c["x"], x[hn], ut[hn]),
                            sp=bin_to(c["x"], x[sb], Y[sb, 1]), stau=bin_to(c["x"], x[sn], Y[sn, 3]),
                            tau_is_velocity=True))
        return out


# ---------------------------------------------------------------- (c) DoMINO, surface mode
LO = np.array([0.29, -0.065, 0.0]); HI = np.array([0.58, 0.005, 0.0])
RES = [128, 32, 4]
ZG = np.array([-0.015, -0.005, 0.005, 0.015])  # thin slab around the z = 0 plane the 2D walls lie in


def dnorm(p2):
    return 2 * (p2 - LO[:2]) / (HI[:2] - LO[:2]) - 1


def domino_inputs(c, pb_st, dev, K=7):
    """Geometry: hub and shroud over the section (z = 0). Surface points: the same 2 x 800 wall points.
    SDF in metres x the x-scale, positive in the fluid."""
    from scipy.spatial import cKDTree
    x, y = c["x"], c["y"]
    hub, shr = np.c_[x, y], np.c_[x, np.zeros_like(x)]
    pts = np.r_[hub, shr]
    gx, gy = [np.linspace(-1, 1, RES[k]) for k in range(2)]
    G = np.stack(np.meshgrid(gx, gy, ZG, indexing="ij"), -1)
    phys = (G[..., :2].reshape(-1, 2) + 1) / 2 * (HI[:2] - LO[:2]) + LO[:2]
    dense = np.r_[np.c_[np.linspace(x[0], x[-1], 4000), np.interp(np.linspace(x[0], x[-1], 4000), x, y)],
                  np.c_[np.linspace(x[0], x[-1], 4000), np.zeros(4000)]]
    dist = cKDTree(dense).query(phys)[0]
    yh = np.interp(phys[:, 0], x, y)
    fluid = (phys[:, 1] > yh) & (phys[:, 1] < 0) & (phys[:, 0] >= x[0]) & (phys[:, 0] <= x[-1])
    sdf = np.where(fluid, dist, -dist).reshape(RES) * 2 / (HI[0] - LO[0])
    q = np.c_[dnorm(pts), np.zeros(len(pts))]
    sl = np.gradient(y, x)
    nrm = np.r_[np.c_[-sl, np.ones_like(x), 0 * x] / np.sqrt(1 + sl * sl)[:, None], np.tile([0.0, -1.0, 0.0], (len(x), 1))]
    ds = np.r_[np.gradient(x) * np.sqrt(1 + sl * sl), np.gradient(x)]
    nb = cKDTree(q[:, :2]).query(q[:, :2], k=K)[1][:, 1:]  # K-1 neighbours, self excluded
    com = q.mean(0)
    t = lambda a: torch.as_tensor(np.asarray(a, dtype=np.float32), device=dev)
    return dict(geo=t(q), grid=t(G), sdf=t(sdf), q=t(q), nrm=t(nrm), area=t(ds), nb=t(nb).long(), com=t(q - com),
                gp=t([[nz(c["P"][4], pb_st)]]))


def domino_batch(ci, idx):
    one = lambda a: a.unsqueeze(0)
    nb = ci["nb"][idx]
    return {"geometry_coordinates": one(ci["geo"]), "surf_grid": one(ci["grid"]), "sdf_surf_grid": one(ci["sdf"]),
            "surface_mesh_centers": one(ci["q"][idx]), "surface_normals": one(ci["nrm"][idx]), "surface_areas": one(ci["area"][idx]),
            "surface_mesh_neighbors": one(ci["q"][nb]), "surface_neighbors_normals": one(ci["nrm"][nb]),
            "surface_neighbors_areas": one(ci["area"][nb]), "pos_surface_center_of_mass": one(ci["com"][idx]),
            "global_params_values": one(ci["gp"]), "global_params_reference": one(torch.ones_like(ci["gp"]))}


def domino_targets(s):
    return np.c_[np.r_[s["hub"][:, 2], s["shroud"][:, 1]], np.r_[s["hub"][:, 3], s["shroud"][:, 2]]].astype(np.float64)


class Domino:
    kind, cells = "domino", False

    @staticmethod
    def stats(train):
        y = musd(np.concatenate([domino_targets(s) for s in train]), 0)
        return dict(P=musd(np.stack([s["P"] for s in train]), 0), y=y,
                    dp=jump_sd([domino_targets(s)[:, 0].reshape(2, N_WALL) for s in train], y[1][0]))

    def __init__(self, st, dev, jump=0.0):
        from physicsnemo.models.domino import DoMINO
        from physicsnemo.models.domino.config import DEFAULT_MODEL_PARAMS
        c = copy.deepcopy(DEFAULT_MODEL_PARAMS)
        c.model_type = "surface"; c.interp_res = RES; c.encode_parameters = True; c.num_neighbors_surface = 7
        c.geometry_rep.geo_conv.surface_radii = [0.02, 0.06, 0.25]
        c.geometry_rep.geo_conv.surface_neighbors_in_radius = [16, 32, 128]
        for k in ("geometry_local", "nn_basis_functions", "aggregation_model", "parameter_model"):
            c[k].base_layer = 256
        c.position_encoder.base_neurons = 256
        self.st, self.dev, self.jump, self.cache = st, dev, jump, {}
        self.net = DoMINO(input_features=3, output_features_vol=None, output_features_surf=2, global_features=1,
                          model_parameters=c).to(dev)

    def ci(self, c):
        if c["id"] == "design" or c["id"] not in self.cache:
            ci = domino_inputs(c, self.st["P"][:, 4], self.dev)
            if c["id"] == "design":
                return ci
            self.cache[c["id"]] = ci
        return self.cache[c["id"]]

    def loss(self, cases, points):
        tot = 0
        for s in cases:
            ci = self.ci(s); n = len(ci["q"]); full = points >= n
            idx = torch.arange(n, device=self.dev) if full else torch.randperm(n, device=self.dev)[:points]
            y = torch.as_tensor(nz(domino_targets(s), self.st["y"]), dtype=torch.float32, device=self.dev)[idx]
            with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.dev == "cuda"):
                _, surf = self.net(domino_batch(ci, idx))
            pred = surf.float()[0]
            tot = tot + fit_loss(pred, y)
            if full and self.jump:
                tot = tot + self.jump * jump_loss(pred[:, 0].reshape(1, 2, N_WALL), y[:, 0].reshape(1, 2, N_WALL), self.st["dp"])
        return tot / len(cases)

    @torch.no_grad()
    def wall(self, cases):
        out = []
        for c in cases:
            ci = self.ci(c)
            with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.dev == "cuda"):
                _, surf = self.net(domino_batch(ci, torch.arange(len(ci["q"]), device=self.dev)))
            y = surf[0].float().cpu().numpy() * self.st["y"][1] + self.st["y"][0]
            out.append(dict(p=y[:N_WALL, 0], tau=y[:N_WALL, 1], sp=y[N_WALL:, 0], stau=y[N_WALL:, 1]))
        return out


class GeoTransolver(Domino):
    """Wall points as tokens (hub then shroud, 2 x 800), geometry context = the same points, global = parameters."""
    kind = "geotransolver"

    @staticmethod
    def stats(train):
        return Domino.stats(train)

    def __init__(self, st, dev, jump=0.0):
        from physicsnemo.models.geotransolver import GeoTransolver as G
        self.st, self.dev, self.jump, self.cache = st, dev, jump, {}
        self.net = G(functional_dim=5, out_dim=2, geometry_dim=3, global_dim=5, n_layers=4, n_hidden=128, n_head=8,
                     slice_num=32, mlp_ratio=2, use_te=False, include_local_features=True, radii=[0.02, 0.08],
                     neighbors_in_radius=[8, 32], n_hidden_local=32).to(dev)

    def ci(self, c):
        if c["id"] != "design" and c["id"] in self.cache:
            return self.cache[c["id"]]
        x, y = c["x"], c["y"]
        q = np.c_[dnorm(np.r_[np.c_[x, y], np.c_[x, 0 * x]]), np.zeros(2 * N_WALL)]
        sl = np.gradient(y, x)
        nrm = np.r_[np.c_[-sl, np.ones_like(x)] / np.sqrt(1 + sl * sl)[:, None], np.tile([0.0, -1.0], (N_WALL, 1))]
        t = lambda a: torch.as_tensor(np.asarray(a, dtype=np.float32), device=self.dev)
        ci = dict(f=t(np.c_[q[:, :2], nrm, np.r_[np.zeros(N_WALL), np.ones(N_WALL)]]), pos=t(q), g=t(nz(c["P"], self.st["P"])[None]))
        if c["id"] != "design":
            self.cache[c["id"]] = ci
        return ci

    def forward(self, cases):
        cis = [self.ci(c) for c in cases]
        st = lambda k: torch.stack([ci[k] for ci in cis])
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.dev == "cuda"):
            return self.net(st("f"), local_positions=st("pos"), global_embedding=st("g"), geometry=st("pos")).float()

    def loss(self, cases, points=None):
        y = torch.as_tensor(np.stack([nz(domino_targets(s), self.st["y"]) for s in cases]), dtype=torch.float32, device=self.dev)
        pred = self.forward(cases)
        B = len(cases)
        return fit_loss(pred, y) + self.jump * jump_loss(pred[..., 0].reshape(B, 2, N_WALL), y[..., 0].reshape(B, 2, N_WALL), self.st["dp"])

    @torch.no_grad()
    def wall(self, cases):
        Y = self.forward(cases).cpu().numpy() * self.st["y"][1] + self.st["y"][0]
        return [dict(p=y[:N_WALL, 0], tau=y[:N_WALL, 1], sp=y[N_WALL:, 0], stau=y[N_WALL:, 1]) for y in Y]


KINDS = {"wall": Wall, "mlp": Mlp, "transolver": Transolver, "domino": Domino, "geotransolver": GeoTransolver}


def device():
    return "cuda" if torch.cuda.is_available() else "cpu"


def load_surrogate(path, dev=None):
    ck = torch.load(path, weights_only=False)
    m = KINDS[ck["kind"]](ck["stats"], dev or device(), ck.get("jump", 0.0))
    m.net.load_state_dict(ck["state"]); m.net.eval(); m.ck = ck
    return m


def heldout_l2(m, test):
    m.net.eval()
    r = float(np.mean([rel_l2(w["p"], s["hub"][:, 2]) for s in test for w in m.wall([s])]))
    m.net.train()
    return r


# ---------------------------------------------------------------- training
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data"); ap.add_argument("out")
    ap.add_argument("--model", required=True, choices=list(KINDS))
    ap.add_argument("--epochs", type=int, default=None, help="default: wall 2000, mlp 4000, transolver 400, domino 300, geotransolver 800")
    ap.add_argument("--batch", type=int, default=None, help="cases per step (default: wall 8, mlp 16, transolver 2, domino 1, geotransolver 4)")
    ap.add_argument("--points", type=int, default=None, help="cells (transolver, default 16384) or wall points (domino, all 1600) per case and step")
    ap.add_argument("--lr", type=float, default=None)
    ap.add_argument("--holdout", type=int, default=20); ap.add_argument("--holdout-seed", type=int, default=0)
    ap.add_argument("--every", type=int, default=None, help="epochs between held-out checks")
    ap.add_argument("--jump", type=float, default=0.0, help="weight of the adjacent-point p/p0 jump loss")
    ap.add_argument("--tag", default="", help="checkpoint name suffix, e.g. -j0.3 for a --jump variant")
    ap.add_argument("--keep-baseline", action="store_true", help="smoke tests only: allow the measured configuration in")
    a = ap.parse_args()
    dflt = dict(wall=(2000, 8, None, 2e-3, 50), mlp=(4000, 16, None, 1e-3, 100), transolver=(400, 2, 16384, 1e-3, 10),
                domino=(300, 1, 1600, 5e-4, 10), geotransolver=(800, 4, None, 1e-3, 20))[a.model]
    epochs, bs, points, lr, every = [v if v is not None else d for v, d in zip((a.epochs, a.batch, a.points, a.lr, a.every), dflt)]
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    K = KINDS[a.model]; dev = device()
    tr_f, te_f = split(sample_files(a.data), a.holdout, a.holdout_seed, a.keep_baseline)
    train = [load(f, K.cells) for f in tr_f]; test = [load(f, K.cells) for f in te_f]
    st = K.stats(train)
    m = K(st, dev, a.jump)
    name = a.model + a.tag
    nparam = sum(p.numel() for p in m.net.parameters())
    opt = torch.optim.AdamW(m.net.parameters(), lr=lr, weight_decay=1e-5)
    steps = epochs * math.ceil(len(train) / bs)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=lr, total_steps=steps, pct_start=max(0.05, 3 / steps))
    print(f"{a.model}: {nparam} params, {len(train)} train, {len(test)} held out, {dev}", flush=True)
    t0 = time.time(); log = []; best = (math.inf, None, -1)
    m.net.train()
    for ep in range(epochs):
        idx = np.random.permutation(len(train)); tot = 0
        for i in range(0, len(train), bs):
            b = [train[j] for j in idx[i:i + bs]]
            loss = m.loss(b, points)
            opt.zero_grad(); loss.backward(); torch.nn.utils.clip_grad_norm_(m.net.parameters(), 1.0); opt.step(); sched.step()
            tot += loss.item() * len(b)
        if ep % every == 0 or ep == epochs - 1:
            v = heldout_l2(m, test)
            if v < best[0]:
                best = (v, copy.deepcopy(m.net.state_dict()), ep)
            log.append(dict(epoch=ep, loss=tot / len(train), heldout_hub_p_rel_l2=v, wall_s=round(time.time() - t0, 1)))
            print(json.dumps(log[-1]), flush=True)
    torch.save(dict(state=best[1], kind=a.model, stats=st, jump=a.jump, epoch=best[2], train=[s["id"] for s in train], test=[s["id"] for s in test],
                    holdout_seed=a.holdout_seed), out / f"{name}.pt")
    (out / f"{name}-train.json").write_text(json.dumps(dict(params=nparam, jump=a.jump, epochs=epochs, batch=bs, points=points, lr=lr, best_epoch=best[2],
                                                               best_heldout_hub_p_rel_l2=best[0], log=log, train=[s["id"] for s in train],
                                                               test=[s["id"] for s in test]), indent=1))
    print(f"kept epoch {best[2]}: held-out hub p/p0 rel L2 {best[0]:.4f}")


if __name__ == "__main__":
    main()
