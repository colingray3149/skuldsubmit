# Source: skuld2 (private repo) tools/wavy/queue.py at 6b7e8b9, verbatim.
# Shows: the sweep worker: claims the next case from a shared queue under a lock (mini walks it forward, pc in reverse), runs it, records the result.
"""Run a wavy-2d design on this host through skuld2's own path (case pack, case-run), one case at a time, then
extract its training sample and run the sanity checks. Restartable: finished cases are skipped.

    python queue.py design <out.csv> <n> <seed>                 # scrambled Sobol over the DESIGN.md box
    python queue.py run <design.csv> <root> <ranks> <claims> [--reverse]
    python queue.py recheck <root>               # sample and checks again for every completed case

Hosts share the design through claims: a case is taken by whoever first creates <claims>/<run> (`host:path` claims
over ssh with mkdir, which is atomic; a plain path is local). mini runs forward, pc with --reverse.

Environment: SKULD2 (checkout with templates/wavy-2d), SKULD2_EGGS, SKULD2_FOAM_ENV, SKULD2_NODE, and SKULD2_BIN
(default ~/.cache/skuld2/cargo/release/skuld2). Each case lives in <root>/<run>/{case.tar, work, export, log,
sample.npz, checks.json}.

Each case reports run_started, run_finished, run_failed or run_stalled to Odin (skuld2py.events), and a finished
case is collected into eggs from its export folder (`skuld2 collect --export-dir`).
"""

import csv
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

# Sweep 1: wave geometry at the measured back pressure (DESIGN.md). Perturbed shapes keep hovering (marginal bubbles,
# 2-4% wall-pressure change per 3000 iterations at 12k), so each case runs 16k warm-started iterations with a write
# every 2000, and its sample is the mean of the last three writes with their spread (PROGRESS.md).
BOX = {"a1": (0.5, 1.5), "a2": (0.5, 1.5), "a3": (0.5, 1.5), "lam": (0.85, 1.15)}
FIXED = {"model": "SST", "level": 0.5, "iters": 16000, "n_writes": 8, "pb": 16000.0}
AVERAGE = 3
HERE = Path(__file__).resolve().parent
PY = sys.executable
sys.path.append(str(HERE.parents[1] / "python"))   # skuld2py.events needs only the standard library
from skuld2py.events import event


def design(out, n, seed):
    from scipy.stats import qmc

    u = qmc.Sobol(len(BOX), scramble=True, seed=seed).random(n)
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["run"] + list(BOX))
        for i, row in enumerate(u):
            w.writerow([f"Run{95000 + i}"] + [f"{lo + v * (hi - lo):.6g}" for v, (lo, hi) in zip(row, BOX.values())])


def foam_env(env1):
    foam = dict(env1)
    for kv in Path(os.environ["SKULD2_FOAM_ENV"]).read_bytes().split(b"\0"):
        if b"=" in kv:
            k, v = kv.decode().split("=", 1)
            foam[k] = v
    return foam


def finish(d, rid, env1):
    """Reconstruct the last writes in the case-run work directory, extract the averaged sample, run the checks."""
    case = (d / "work" / rid / "case").resolve()
    times = sorted((t.name for t in (case / "processor0").glob("[0-9]*") if t.name != "0"), key=float)[-AVERAGE:]
    for t in times:
        if not (case / t).exists():
            subprocess.run(["reconstructPar", "-time", t], cwd=case, env=foam_env(env1), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    subprocess.run([PY, "-I", str(HERE.parents[1] / "python/wavy/wavydata.py"), str(case), str(d / "sample.npz"),
                    "--average", str(min(AVERAGE, len(times)))],
                   env=env1, stdout=open(d / "sample.log", "w"), stderr=subprocess.STDOUT)
    check_case(d, rid, env1)


def check_case(d, rid, env1):
    """Checks on the case-run work directory: it holds every write (the export keeps only the last), and the
    convergence checks compare the last two. Writes <d>/checks.json."""
    case = (d / "work" / rid / "case").resolve()
    times = sorted((t.name for t in (case / "processor0").glob("[0-9]*") if t.name != "0"), key=float)[-2:]
    for t in times:
        if not (case / t).exists():
            subprocess.run(["reconstructPar", "-time", t], cwd=case, env=foam_env(env1), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    subprocess.run([PY, "-I", str(HERE / "checks.py"), str(case)], env=env1,
                   stdout=open(d / "checks.log", "w"), stderr=subprocess.STDOUT)
    out = case / "post/checks.json"
    (d / "checks.json").write_text(out.read_text() if out.exists() else "[]")


def running(rid):
    """Whether a case-run for <rid> is alive on this host (a restarted worker must not start a second one in the
    same work directory: Run95001 and Run95126 were lost that way)."""
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"case-run" in args and any(a.endswith(f"{rid}/work".encode()) for a in args):
            return True
    return False


def report(rid, attempt, kind, **detail):
    """One run event to Odin; <attempt> is when this try started, so a restarted case has fresh keys."""
    event(kind, f"{rid}-{kind}-{attempt}", run=rid, **detail)


def terminal(run_yaml):
    """The run record's terminal state and name, ("none", "") when it never got one."""
    m = re.search(r"^terminal:\n  state: (\w+)\n  name: (.*)", run_yaml, re.M)
    return (m[1], m[2]) if m else ("none", "")


def failed_checks(d):
    checks = json.loads((d / "checks.json").read_text()) if (d / "checks.json").exists() else []
    return sum(not c["pass"] for c in checks)


def claim(claims, rid):
    if ":" in claims:
        host, path = claims.split(":", 1)
        return subprocess.run(["ssh", host, "mkdir", "-p", path, "&&", "mkdir", f"{path}/{rid}"],
                              stderr=subprocess.DEVNULL).returncode == 0
    Path(claims).mkdir(parents=True, exist_ok=True)
    try:
        (Path(claims) / rid).mkdir()
        return True
    except FileExistsError:
        return False


def run(design_csv, root, ranks, claims, reverse):
    binary = os.environ.get("SKULD2_BIN", str(Path.home() / ".cache/skuld2/cargo/release/skuld2"))
    rows = list(csv.DictReader(open(design_csv)))
    env1 = dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    for row in (reversed(rows) if reverse else rows):
        rid = row.pop("run")
        d = Path(root) / rid
        if (d / "checks.json").exists() or running(rid) or (not d.exists() and not claim(claims, rid)):
            continue
        d.mkdir(parents=True, exist_ok=True)
        attempt = int(time.time())
        params = {**FIXED, **{key: float(v) for key, v in row.items()}}
        args = [binary, "case", "pack", "wavy-2d", "--run-id", rid, "--ranks", str(ranks), "--out", str(d)]
        for key, v in params.items():
            args += ["-p", f"{key}={v}"]
        if not (d / f"{rid}.tar").exists():
            subprocess.run(args, check=True, stdout=open(d / "stage.json", "w"))
        export = d / "export" / rid
        if not (export / "run.yaml").exists():
            (d / "work").mkdir(exist_ok=True)
            (d / "export").mkdir(exist_ok=True)
            report(rid, attempt, "run_started", host=socket.gethostname())
            subprocess.run([binary, "case-run", "--input", str(d / f"{rid}.tar"), "--work", str(d / "work"),
                            "--export", str(d / "export"), "--deadline-seconds", "7000"],
                           stdout=open(d / "log", "w"), stderr=subprocess.STDOUT)
        state = (export / "run.yaml").read_text() if (export / "run.yaml").exists() else ""
        if "state: COMPLETED" not in state:
            (d / "checks.json").write_text(json.dumps([{"check": "terminal", "pass": False, "value": state[-300:]}]))
            end_state, end_name = terminal(state)
            report(rid, attempt, "run_stalled" if end_name == "STALL" else "run_failed", terminal=f"{end_state} {end_name}")
            print(f"{rid}: not completed", flush=True)
            continue
        finish(d, rid, env1)
        report(rid, attempt, "run_finished", failed_checks=failed_checks(d))
        subprocess.run([binary, "collect", "--export-dir", str(export)], check=False)
        print(f"{rid}: done, sample {'ok' if (d / 'sample.npz').exists() else 'MISSING'}", flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "recheck":
        env1 = dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
        for d in sorted(Path(sys.argv[2]).glob("Run*")):
            if "state: COMPLETED" in ((d / "export" / d.name / "run.yaml").read_text()
                                      if (d / "export" / d.name / "run.yaml").exists() else ""):
                finish(d, d.name, env1)
                print(d.name, flush=True)
    elif cmd == "design":
        design(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
    else:
        run(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], "--reverse" in sys.argv)
