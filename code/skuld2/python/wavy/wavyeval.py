# Source: skuld2 (private repo) python/wavy/wavyeval.py at 6b7e8b9, verbatim.
# Shows: held-out evaluation: wall-pressure error, bubble parity, separation error.
"""Evaluate wavy-wall surrogates on the held-out sweep and, once, on Braun's measured configuration.

  wavyeval.py <data dir> <model dir> <out dir> --rans <sst2-L05.npz> [--rans <sa2-L05.npz>] --exp <fig4.csv>
              [--models wall transolver ...] [--map-n 40] [--map-model NAME]

Every <model dir>/<name>.pt is evaluated (or --models). Metrics are deterministic functions of the predicted wall:
  held out   hub p/p0 relative L2 (per-case median, p95, max), bubble detection (a bubble is a separation crossing of
             tau with the reattachment that follows; matched to the RANS bubble within 0.03 z/L), separation,
             reattachment and bubble-length errors of matched bubbles, false bubbles on attached cases, shock onsets
  measured   P0/P error at the Scanivalves and Kulites inside the sampled wall (z >= X0), separation-shock onsets
             against 0.722-0.725 and 0.82-0.83, the same numbers for each --rans run and Braun's RANS beside them,
             and the surrogate against the first --rans (test 1: the baseline RANS)
  inference  seconds per case on this device
Figures: measured-config.png, heldout-parity.png, design-map.png (with --map-n > 0). Writes eval.json.
"""
import argparse, csv, json, sys, time
from pathlib import Path
import numpy as np
import torch
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap
sys.path.insert(0, str(Path(__file__).parent))
from wavypost import L, SEP_PAPER, crossings, shock_feet  # noqa: E402
from wavydata import X0  # noqa: E402
import wavytrain as wt  # noqa: E402

INK, INK2, MUTED, SURF = "#0b0b0b", "#52514e", "#a3a29c", "#fcfcfb"
SLOTS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"]
KCOL = dict(zip(wt.KINDS, SLOTS))
BLUES = LinearSegmentedColormap.from_list("blue", ["#cde2fb", "#86b6ef", "#3987e5", "#256abf", "#184f95", "#0d366b"])
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
                     "axes.grid": True, "grid.alpha": 0.25, "grid.linewidth": 0.5, "figure.facecolor": SURF,
                     "axes.facecolor": SURF, "text.color": INK, "axes.labelcolor": INK, "xtick.color": INK2,
                     "ytick.color": INK2, "axes.edgecolor": INK2, "lines.linewidth": 2})
TOL = 0.03  # z/L within which a predicted bubble is the RANS bubble


def bubbles(x, tau):
    """(separation, reattachment) pairs in z/L from the sign of tau; reattachment NaN if none before the end."""
    out, s = [], None
    for k, z in crossings(x, tau, wt.WAVES):
        if k == "separation":
            s = float(z)
        elif s is not None:
            out.append((s, float(z))); s = None
    return out + ([(s, np.nan)] if s is not None else [])


def onsets(x, p, lam):
    """shock_feet's onsets with its windows moved through the stretch, so they follow the crests at any lam."""
    xu = np.where(x > wt.WAVES, wt.WAVES + (x - wt.WAVES) / lam, x)
    f = shock_feet(xu, p)
    back = lambda zl: float((wt.WAVES + (zl * L - wt.WAVES) * lam) / L) if zl * L > wt.WAVES else float(zl)
    return back(f["SR1"]["onset"]), back(f["SR2"]["onset"])


def hub_force(c, p):
    """Pressure force on the hub over the sampled wall (z >= X0), x component, / p0 L."""
    return float(np.trapezoid(p * np.gradient(c["y"], c["x"]), c["x"]) / L)


def sep_on_wave2(c, tau):
    """First separation on wave 2 or later (downstream of the first crest-to-crest midpoint, stretched), z/L."""
    edge = wt.WAVES + (wt._template().WAVE_EDGES[0] - wt.WAVES) * c["P"][3]
    s = [b[0] for b in bubbles(c["x"], tau) if b[0] * L > edge]
    return s[0] if s else np.nan


def match(tb, pb):
    """Greedy nearest-separation matching -> matched pairs, false (pred only), missed (RANS only)."""
    pairs, free = [], list(pb)
    for t in tb:
        if free:
            j = int(np.argmin([abs(t[0] - p[0]) for p in free]))
            if abs(t[0] - free[j][0]) < TOL:
                pairs.append((t, free.pop(j))); continue
    return pairs, len(free), len(tb) - len(pairs)


def stat(v):
    v = np.asarray([e for e in v if np.isfinite(e)], float)
    return dict(n=len(v), median=float(np.median(v)), p95=float(np.percentile(v, 95)), max=float(v.max())) if len(v) else dict(n=0)


def predict(m, cases, bs=64):
    return [w for i in range(0, len(cases), bs) for w in m.wall(cases[i:i + bs])]


def heldout(m, test):
    W = predict(m, test)
    cr, crf, rl2, dev, es, ea, el, eo1, eo2, rows = [], [], [], [], [], [], [], [], [], []
    tp = fp = fn = fp_att = n_att = 0
    for s, w in zip(test, W):
        pt = s["hub"][:, 2]
        rl2.append(wt.rel_l2(w["p"], pt)); dev.append(float(np.linalg.norm(w["p"] - pt) / np.linalg.norm(pt - pt.mean())))
        if m.cells:  # the same 10-30 um read on the RANS cells: separates read error from model error
            c = s["cells"]; b = (c[:, 2] > wt.SUBLAYER_BAND[0]) & (c[:, 2] < wt.SUBLAYER_BAND[1])
            cr.append(wt.rel_l2(w["p"], wt.bin_to(s["x"], c[b, 0], c[b, 4]))); crf.append(wt.rel_l2(wt.bin_to(s["x"], c[b, 0], c[b, 4]), pt))
        tb, pbub = bubbles(s["x"], s["hub"][:, 3]), bubbles(s["x"], w["tau"])
        pairs, f, mi = match(tb, pbub)
        tp += len(pairs); fp += f; fn += mi
        if not tb:
            n_att += 1; fp_att += bool(pbub)
        for t, p in pairs:
            es.append(abs(t[0] - p[0])); ea.append(abs(t[1] - p[1])); el.append(abs((t[1] - t[0]) - (p[1] - p[0])))
        ot, op = onsets(s["x"], pt, s["P"][3]), onsets(s["x"], w["p"], s["P"][3])
        eo1.append(abs(ot[0] - op[0])); eo2.append(abs(ot[1] - op[1]))
        rows.append(dict(id=s["id"], rel_l2=rl2[-1], bubbles_rans=tb, bubbles_pred=pbub, onsets_rans=ot, onsets_pred=op))
    return dict(hub_p_rel_l2=stat(rl2), hub_p_rel_l2_of_deviation=stat(dev), hub_p_rel_l2_vs_cell_read=stat(cr), cell_read_floor=stat(crf),
                bubbles=dict(matched=tp, false=fp, missed=fn, precision=tp / max(tp + fp, 1), recall=tp / max(tp + fn, 1),
                             attached_cases=n_att, attached_with_false_bubble=fp_att, multi_bubble_cases=sum(len(r["bubbles_rans"]) > 1 for r in rows)),
                sep_err=stat(es), att_err=stat(ea), length_err=stat(el), onset1_err=stat(eo1), onset2_err=stat(eo2), cases=rows), W


def exp_rows(path):
    rows = list(csv.DictReader(open(path)))
    g = lambda src: np.array([[float(r["z_L"]), float(r["P0_P"]), float(r["lo"] or "nan"), float(r["hi"] or "nan")] for r in rows if r["source"] == src])
    return {k: g(k) for k in ("scanivalve", "kulite", "psp", "rans_braun")}


def vs_exp(x, p, lam, E):
    """P0/P error at the transducers inside [x0, x_end] and onsets against the measured bands."""
    out = {}
    for src in ("scanivalve", "kulite"):
        e = E[src]; z = e[:, 0] * L; ins = (z >= x[0]) & (z <= x[-1])
        pr = 1 / np.interp(z[ins], x, p); ex = e[ins, 1]
        out[src] = dict(n=int(ins.sum()), outside=int((~ins).sum()), median_abs=float(np.median(np.abs(pr - ex))),
                        max_abs=float(np.abs(pr - ex).max()), median_rel=float(np.median(np.abs(pr - ex) / ex)),
                        max_rel=float((np.abs(pr - ex) / ex).max()))
        if src == "kulite":
            out[src]["within_band"] = int(((pr >= e[ins, 2]) & (pr <= e[ins, 3])).sum())
    for i, (name, (lo, hi)) in enumerate(SEP_PAPER.items()):
        o = onsets(x, p, lam)[i]
        out[f"onset{i + 1}"] = dict(pred=o, band=[lo, hi], err=float(max(lo - o, 0, o - hi)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data"); ap.add_argument("models"); ap.add_argument("out")
    ap.add_argument("--rans", action="append", required=True); ap.add_argument("--exp", required=True)
    ap.add_argument("--models", dest="names", nargs="*"); ap.add_argument("--map-n", type=int, default=40)
    ap.add_argument("--map-model"); ap.add_argument("--keep-baseline", action="store_true", help="smoke tests only")
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    mdir = Path(a.models)
    names = a.names or sorted(p.stem for p in mdir.glob("*.pt"))
    surs = {n: wt.load_surrogate(mdir / f"{n}.pt") for n in names}
    dev = wt.device()
    files = {(f.parent.name if f.name == "sample.npz" else f.stem): f for f in wt.sample_files(a.data)}
    rans = [wt.load(Path(f), cells=True) for f in a.rans]
    meas = rans[0]
    assert wt.is_base(meas["P"]), f"{a.rans[0]} is not the measured configuration: {meas['P']}"
    E = exp_rows(a.exp)
    report = dict(device=dev, measured={}, heldout={})

    # 1. held-out sweep
    tests, preds = {}, {}
    for n, m in surs.items():
        ids = m.ck["test"]
        for i in ids:
            if i not in tests:
                tests[i] = wt.load(files[i], cells=True)
        assert a.keep_baseline or not any(wt.is_base(tests[i]["P"]) for i in ids), "the measured configuration is in a held-out set"
        report["heldout"][n], preds[n] = heldout(m, [tests[i] for i in ids])
        h = report["heldout"][n]
        print(f"{n:16s} held out ({len(ids)}): hub p rel L2 median {h['hub_p_rel_l2']['median']:.4f} max {h['hub_p_rel_l2']['max']:.4f}; "
              f"bubbles {h['bubbles']['matched']} matched {h['bubbles']['false']} false {h['bubbles']['missed']} missed; "
              f"sep err median {h['sep_err'].get('median', np.nan):.4f}", flush=True)

    report["selected"] = min(surs, key=lambda n: report["heldout"][n]["hub_p_rel_l2"]["median"])  # chosen before the experiment
    print("selected on held-out hub p:", report["selected"])

    # 2. measured configuration: RANS rows first, surrogates scored once
    for r, f in zip(rans, a.rans):
        report["measured"][f"rans:{Path(f).stem}"] = vs_exp(r["x"], r["hub"][:, 2], 1.0, E)
    br = E["rans_braun"]; o = np.argsort(br[:, 0])
    bo = o[(br[o, 0] * L >= meas["x"][0]) & (br[o, 0] * L <= meas["x"][-1])]  # the same transducers as the surrogate
    report["measured"]["rans:braun"] = vs_exp(br[bo, 0] * L, 1 / br[bo, 1], 1.0, E)
    mw = {}
    for n, m in surs.items():
        w = m.wall([meas])[0]; mw[n] = w
        r = vs_exp(meas["x"], w["p"], 1.0, E)
        r["vs_rans"] = dict(hub_p_rel_l2=wt.rel_l2(w["p"], meas["hub"][:, 2]), bubbles_rans=bubbles(meas["x"], meas["hub"][:, 3]),
                            bubbles_pred=bubbles(meas["x"], w["tau"]))
        report["measured"][n] = r
    for k, r in report["measured"].items():
        print(f"{k:18s} Scanivalve P0/P |err| median {100 * r['scanivalve']['median_rel']:.1f}% max {100 * r['scanivalve']['max_rel']:.1f}% "
              f"(n {r['scanivalve']['n']}); Kulite median {100 * r['kulite']['median_rel']:.1f}% max {100 * r['kulite']['max_rel']:.1f}%; "
              f"onsets {r['onset1']['pred']:.4f} {r['onset2']['pred']:.4f}")

    # 3. inference time per case
    for n, m in surs.items():
        m.wall([meas]); torch.cuda.synchronize() if dev == "cuda" else None
        t0 = time.perf_counter()
        for _ in range(5):
            m.wall([meas])
        torch.cuda.synchronize() if dev == "cuda" else None
        report["heldout"][n]["infer_s"] = (time.perf_counter() - t0) / 5
        print(f"{n:16s} inference {report['heldout'][n]['infer_s'] * 1e3:.1f} ms/case on {dev}")

    # figure: measured configuration
    fig, ax = plt.subplots(figsize=(11.5, 5.2), constrained_layout=True)
    for i, (lo, hi) in enumerate(SEP_PAPER.values()):
        ax.axvspan(lo, hi, color=MUTED, alpha=0.35, lw=0, label="measured separation-shock onset" if i == 0 else None)
    ax.plot(E["psp"][:, 0], E["psp"][:, 1], ".", ms=4, color=MUTED, label="PSP")
    ax.plot(br[o, 0], br[o, 1], "--", lw=1.2, color=INK2, label="Braun RANS")
    ax.plot(meas["x"] / L, 1 / meas["hub"][:, 2], color=INK, lw=1.6, label=f"skuld2 RANS ({Path(a.rans[0]).stem})")
    for n, w in mw.items():
        k = surs[n].ck["kind"]
        ax.plot(meas["x"] / L, 1 / w["p"], color=KCOL[k], ls="-" if n == k else "--", label=f"surrogate: {n}")
    ax.plot(E["scanivalve"][:, 0], E["scanivalve"][:, 1], "o", ms=7, mfc=SURF, mec=INK, mew=1.4, label="Scanivalve")
    ku = E["kulite"]
    ax.errorbar(ku[:, 0], ku[:, 1], yerr=[ku[:, 1] - ku[:, 2], ku[:, 3] - ku[:, 1]], fmt="D", ms=7, color=INK, capsize=3, lw=1, label="Kulite (range)")
    ax.axvline(X0 / L, color=INK2, lw=0.8, ls=":"); ax.text(X0 / L + 0.003, 0.02, "surrogate wall starts", transform=ax.get_xaxis_transform(), fontsize=8, color=INK2)
    ax.set_xlim(0.48, 1.0); ax.set_xlabel("z / L"); ax.set_ylabel("P0 / P  (hub wall)")
    ax.set_title("Measured configuration (a = 1, λ = 1, pb = 16 kPa), never trained on", loc="left", fontsize=11)
    ax.legend(fontsize=8, frameon=False, loc="upper left", bbox_to_anchor=(1.01, 1))
    fig.savefig(out / "measured-config.png", dpi=150); plt.close(fig)

    # figure: held-out parity, one panel per model
    fig, axs = plt.subplots(1, len(surs), figsize=(3.6 * len(surs), 3.9), squeeze=False, constrained_layout=True)
    for ax, n in zip(axs[0], surs):
        pts = {"separation": [], "reattachment": [], "shock onset": []}
        for r in report["heldout"][n]["cases"]:
            for t, p in match(r["bubbles_rans"], r["bubbles_pred"])[0]:
                pts["separation"].append((t[0], p[0])); pts["reattachment"].append((t[1], p[1]))
            pts["shock onset"] += list(zip(r["onsets_rans"], r["onsets_pred"]))
        for (lab, v), c, mk in zip(pts.items(), SLOTS, "os^"):
            if v:
                v = np.array(v); ax.scatter(v[:, 0], v[:, 1], s=34, color=c, marker=mk, edgecolor=SURF, lw=0.8, label=lab, zorder=3)
        ax.plot([0.6, 1.05], [0.6, 1.05], color=INK2, lw=1); ax.set_xlim(0.6, 1.05); ax.set_ylim(0.6, 1.05); ax.set_aspect("equal")
        b = report["heldout"][n]["bubbles"]
        ax.set_title(f"{n}\n{b['matched']} matched, {b['false']} false, {b['missed']} missed bubbles", loc="left", fontsize=9)
        ax.set_xlabel("RANS z / L (held out)")
    axs[0][0].set_ylabel("surrogate z / L"); axs[0][0].legend(fontsize=8, frameon=False, loc="upper left")
    fig.savefig(out / "heldout-parity.png", dpi=150); plt.close(fig)

    # figure: design map from the model with the lowest held-out hub p error
    if a.map_n > 0:
        best = a.map_model or report["selected"]
        m = surs[best]; N = a.map_n
        pb = np.linspace(12e3, 24e3, N)
        panels = [("lam", np.linspace(0.85, 1.15, N), 3, "SR2 separation  z / L", lambda c, w: sep_on_wave2(c, w["tau"]), "; blank: no separation"),
                  ("a2", np.linspace(0.5, 1.5, N), 1, "hub pressure force (z ≥ 0.30 m) / p0 L", lambda c, w: hub_force(c, w["p"]), "")]
        fig, axs = plt.subplots(1, 2, figsize=(11, 4.6), constrained_layout=True)
        report["design_map"] = dict(model=best)
        for ax, (pn, v, j, lab, f, note) in zip(axs, panels):
            t0 = time.perf_counter()
            cases = []
            for vv in v:
                for pp in pb:
                    P = wt.BASE.astype(float).copy(); P[j] = vv; P[4] = pp
                    cases.append(wt.design(P, meas if m.cells else None))
            Z = np.array([f(c, w) for c, w in zip(cases, predict(m, cases))]).reshape(N, N)
            dt = time.perf_counter() - t0
            report["design_map"][pn] = dict(seconds=dt, cases=N * N)
            im = ax.pcolormesh(pb / 1e3, v, np.ma.masked_invalid(Z), cmap=BLUES, shading="nearest")
            if np.isfinite(Z).sum() > 4 and np.nanmax(Z) > np.nanmin(Z):
                cs = ax.contour(pb / 1e3, v, np.ma.masked_invalid(Z), levels=6, colors=SURF, linewidths=0.8)
                ax.clabel(cs, fontsize=7, fmt="%.3f")
            ax.plot(16, 1, "*", ms=14, color=SLOTS[1], mec=INK, mew=0.8)
            ax.set_xlabel("back pressure pb  [kPa]"); ax.set_ylabel(pn); ax.grid(False)
            ax.set_title(f"{lab}\n{N * N} designs in {dt:.1f} s ({best}, {dev}){note}; ★ measured configuration", loc="left", fontsize=9)
            fig.colorbar(im, ax=ax, label=lab, fraction=0.05)
        fig.savefig(out / "design-map.png", dpi=150); plt.close(fig)
        print(f"design map ({best}): " + ", ".join(f"{k} {v['cases']} cases in {v['seconds']:.1f} s" for k, v in report["design_map"].items() if k != "model"))
    (out / "eval.json").write_text(json.dumps(report, indent=1, default=float))


if __name__ == "__main__":
    main()
