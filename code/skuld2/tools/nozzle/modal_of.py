# Source: skuld2 (private repo) tools/nozzle/modal_of.py at 6b7e8b9, verbatim.
# Shows: running packed OpenFOAM cases on Modal CPUs with the same Nix OpenFOAM closure.
"""Run skuld2-packed OpenFOAM-14 cases on Modal CPUs with the exact nix closure skuld2 runs at home.

  modal run modal_of.py::solve --tar <Run.tar> --cpus 32       (fields stay on the volume skuld2-runs)
  modal run modal_of.py::render --run <RunID> --out <dir>      (stills, movie and centreline JSON back home)
"""
import os, subprocess, tarfile, io, json
from pathlib import Path
import modal

HERE = Path(__file__).parent
JET = Path(os.environ.get("SKULD2_JET", HERE.parent.parent / "python" / "jet"))
# the skuld2 .#openfoam closure as a zstd tar: tar -cf - $(nix path-info -r $OF) | zstd -6 -o of14-closure.tar.zst
CLOSURE = Path(os.environ.get("SKULD2_OF_CLOSURE", Path.home() / "knowledge/media/cfd/work/modal/of14-closure.tar.zst"))
OF = os.environ.get("SKULD2_OF", "/nix/store/f3jc1fzahr5ihl229y6xmlqlplinjcpw-skuld2-openfoam-env")
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("zstd", "ffmpeg", "libgl1", "libxrender1", "libxext6")
    .pip_install("numpy", "scipy", "matplotlib", "vtk")
    .add_local_file(str(CLOSURE), "/tmp/of.tar.zst", copy=True)
    .run_commands("zstd -dc /tmp/of.tar.zst | tar -xf - -C / && rm /tmp/of.tar.zst")
    .add_local_file(str(JET / "jetpost.py"), "/opt/jet/jetpost.py")
    .add_local_file(str(JET / "jetrender.py"), "/opt/jet/jetrender.py")
    .add_local_file(str(JET / "jetdata.py"), "/opt/jet/jetdata.py")
)
vol = modal.Volume.from_name("skuld2-runs", create_if_missing=True)
app = modal.App("skuld2-openfoam", image=image)


def sh(cmd, cwd, log):
    with open(Path(cwd) / log, "w") as f:
        r = subprocess.run(["bash", "-c", f"source {OF}/libexec/foam-setup.sh >/dev/null 2>&1; {cmd}"], cwd=cwd,
                           stdout=f, stderr=subprocess.STDOUT)
    if r.returncode:
        raise RuntimeError(f"{cmd} failed in {cwd}: see {log}: " + (Path(cwd) / log).read_text()[-2000:])


@app.function(cpu=32.0, memory=32768, timeout=8 * 3600, volumes={"/runs": vol})
def solve_remote(tar_bytes: bytes, ranks: int):
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as t:
        rid = t.getnames()[0].split("/")[0]
        t.extractall("/runs")
    case = Path("/runs") / rid / "case"
    d = (case / "system/decomposeParDict").read_text()
    import re
    (case / "system/decomposeParDict").write_text(re.sub(r"numberOfSubdomains\s+\d+;", f"numberOfSubdomains {ranks};", d))
    for c in ["blockMesh", "checkMesh"] + (["setFields"] if (case / "system/setFieldsDict").exists() else []) + ["decomposePar -force"]:
        sh(c, case, f"log.{c.split()[0]}")
    vol.commit()
    p = subprocess.Popen(["bash", "-c", f"source {OF}/libexec/foam-setup.sh >/dev/null 2>&1; mpirun --allow-run-as-root --oversubscribe -np {ranks} foamRun -parallel > log.foamRun 2>&1"], cwd=case)
    import time
    while p.poll() is None:
        time.sleep(300); vol.commit()
    vol.commit()
    tail = (case / "log.foamRun").read_text()[-1500:]
    if p.returncode:
        raise RuntimeError("foamRun failed: " + tail)
    sh("reconstructPar -latestTime", case, "log.reconstructPar")
    vol.commit()
    return rid, tail


@app.function(cpu=8.0, memory=16384, timeout=3 * 3600, volumes={"/runs": vol})
def render_remote(rid: str, title: str, x_hi_De: float, r_hi_De: float):
    import sys
    sys.path.insert(0, "/opt/jet")
    import jetrender as jr, jetpost as jp
    case = Path("/runs") / rid / "case"
    out = Path("/runs") / rid / "renders"; out.mkdir(exist_ok=True)
    xmd = jr.still(str(case), str(out / f"{rid}-still.png"), title=title, x_hi_De=x_hi_De, r_hi_De=r_hi_De)
    jr.movie(str(case), str(out / f"{rid}-movie.mp4"), x_hi_De=x_hi_De, r_hi_De=r_hi_De)
    vol.commit()
    return {f.name: f.read_bytes() for f in out.iterdir()}, xmd


@app.local_entrypoint()
def solve(tar: str, cpus: int = 32):
    rid, tail = solve_remote.remote(Path(tar).read_bytes(), cpus)
    print(rid, "done\n", tail[-600:])


@app.local_entrypoint()
def render(run: str, out: str, title: str = "", x_hi: float = 0.0, r_hi: float = 1.8):
    files, xmd = render_remote.remote(run, title or run, x_hi or None, r_hi)
    Path(out).mkdir(parents=True, exist_ok=True)
    for n, b in files.items():
        (Path(out) / n).write_bytes(b)
    print(run, "x_md/De =", xmd, sorted(files))


@app.function(cpu=4.0, memory=8192, timeout=3 * 3600, volumes={"/runs": vol}, retries=1)
def sample_remote(tar_bytes: bytes):
    """Solve one sweep case on 4 cores and return its extracted training sample (jetdata.one)."""
    import sys, numpy as np
    rid, tail = solve_remote.local(tar_bytes, 4)
    sys.path.insert(0, "/opt/jet")
    import jetdata
    r = jetdata.one(Path("/runs") / rid)
    buf = io.BytesIO()
    np.savez_compressed(buf, fields=r["fields"], mask=r["mask"], x=jetdata.xg, r=jetdata.rg)
    meta = {k: v for k, v in r.items() if k not in ("fields", "mask")}
    return rid, buf.getvalue(), json.dumps(meta), tail[-300:]


@app.local_entrypoint()
def sweep(tars: str, out: str):
    """tars: a file listing case tarballs; samples land in <out> as Run*.npz/json."""
    paths = [Path(p) for p in Path(tars).read_text().split()]
    Path(out).mkdir(parents=True, exist_ok=True)
    for res in sample_remote.map([p.read_bytes() for p in paths], return_exceptions=True, order_outputs=False):
        if isinstance(res, Exception):
            print("FAILED", repr(res)[:300], flush=True); continue
        rid, npz, meta, tail = res
        (Path(out) / f"{rid}.npz").write_bytes(npz); (Path(out) / f"{rid}.json").write_text(meta)
        print(rid, json.loads(meta)["x_md"], flush=True)


@app.function(cpu=2.0, timeout=600, volumes={"/runs": vol})
def status_remote():
    import re
    out = {}
    for d in sorted(Path("/runs").glob("Run*")):
        log = d / "case" / "log.foamRun"
        if not log.exists():
            out[d.name] = "no log"; continue
        b = log.read_bytes()
        tail = b[-200000:].decode(errors="ignore")
        times = re.findall(r"^Time = ([0-9.e+-]+)", tail, re.M)
        err = "FPE" if "sigFpe" in tail else "FATAL" if "FOAM FATAL" in tail else ("End" if tail.rstrip().endswith("End") or "Finalising parallel run" in tail else "")
        msg = ""
        if err in ("FPE", "FATAL"):
            m = re.search(r"(--> FOAM FATAL.*?\n.*?\n.*?\n)", tail, re.S)
            msg = m.group(1)[:200] if m else ""
        out[d.name] = f"{err:5s} t={times[-1] if times else '-'} {msg}"
    return out


@app.local_entrypoint()
def status():
    for k, v in status_remote.remote().items():
        print(k, v)


@app.function(cpu=2.0, memory=4096, timeout=1200, volumes={"/runs": vol})
def extract_remote(rid: str):
    import sys, numpy as np
    sys.path.insert(0, "/opt/jet")
    import jetdata
    r = jetdata.one(Path("/runs") / rid)
    buf = io.BytesIO()
    np.savez_compressed(buf, fields=r["fields"], mask=r["mask"], x=jetdata.xg, r=jetdata.rg)
    return rid, buf.getvalue(), json.dumps({k: v for k, v in r.items() if k not in ("fields", "mask")})


@app.local_entrypoint()
def harvest(out: str):
    """Extract every finished run on the volume that <out> does not hold yet."""
    have = {p.stem for p in Path(out).glob("Run*.npz")}
    done = [k for k, v in status_remote.remote().items() if v.startswith("End") and k not in have and k.startswith(("Run93", "Run95"))]
    print("harvesting", len(done), flush=True)
    for res in extract_remote.map(done, return_exceptions=True, order_outputs=False):
        if isinstance(res, Exception):
            print("FAILED", repr(res)[:200], flush=True); continue
        rid, npz, meta = res
        (Path(out) / f"{rid}.npz").write_bytes(npz); (Path(out) / f"{rid}.json").write_text(meta)
        print(rid, json.loads(meta)["x_md"], flush=True)
