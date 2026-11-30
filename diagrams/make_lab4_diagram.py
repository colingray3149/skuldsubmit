"""Write the Lab 4 agent design diagram (full, and once per highlighted component) with graphviz."""
import subprocess, sys

NODES = {
    "colin": ("Colin\nsets goals, decides,\nchecks results", "owner"),
    "sinmara": ("Sinmara (Odin principal)\nto-do list, live watches,\nreads every session's journal", "A"),
    "research": ("Research pods\nliterature + papers\n→ CFD paper library", "A"),
    "study": ("Study agent (Claude Code)\nplans cases, writes code,\nruns the sweeps", "B"),
    "skuld2": ("skuld2\npack · stage · launch\n(cfd launch = 1 call)", "B"),
    "mini": ("mini · k3s server\nOpenFOAM pods, 12 cores", "B"),
    "pc": ("pc · k3s agent\nOpenFOAM + RTX 3070", "B"),
    "modal": ("Modal CPUs\nsame Nix OpenFOAM", "B"),
    "kubert": ("Kubert\nchecks each running pod\non a timer", "C"),
    "events": ("run events\nstarted · finished ·\nfailed · stalled (30 min)", "C"),
    "eggs": ("skuld2-eggs (git)\nrun.yaml · log · metrics\ncollected by skuld2-collect", "C"),
    "checks": ("Non-LLM checks\nBraun taps · shock angles ·\ngrid study · label stability", "D"),
    "train": ("PhysicsNeMo surrogates\nTransolver · GeoTransolver ·\nFNO · DoMINO · wall CNN", "E"),
    "design": ("Design screen\n10,240 walls in 67 s;\npick min / max / disagree", "F"),
    "brain": ("Brain (memory)\nlessons · PROGRESS · HANDOFF\ninjected into next sessions", "A"),
}
EDGES = [
    ("colin", "sinmara", "asks"), ("sinmara", "research", "launches"), ("sinmara", "study", "delegates"),
    ("research", "brain", "papers"), ("study", "skuld2", "case specs"), ("skuld2", "mini", ""),
    ("skuld2", "pc", ""), ("skuld2", "modal", ""), ("mini", "events", ""), ("pc", "events", ""),
    ("events", "kubert", "wakes"), ("kubert", "sinmara", "! = trouble"), ("mini", "eggs", "export"),
    ("pc", "eggs", ""), ("modal", "eggs", "harvest"), ("eggs", "checks", ""), ("checks", "train", "passing labels"),
    ("train", "design", ""), ("design", "skuld2", "fresh CFD on picks"), ("study", "brain", "lessons"),
    ("brain", "sinmara", "memory"), ("sinmara", "colin", "reports"),
]
COLORS = {"owner": "#F3E8FF", "A": "#E6F0FB", "B": "#E8F5E9", "C": "#FFF4E0", "D": "#FDE8E8", "E": "#EDE7F6", "F": "#E0F7FA"}


def dot(highlight=None):
    out = ['digraph G { rankdir=LR; bgcolor="white"; nodesep=0.25; ranksep=0.45;',
           'node [shape=box style="rounded,filled" fontname="Arial" fontsize=11 penwidth=1.2];',
           'edge [fontname="Arial" fontsize=9 color="#555555" arrowsize=0.7];']
    for k, (label, group) in NODES.items():
        fill, pen, font = COLORS[group], "#888888", "#1A1A1A"
        if highlight and group != highlight and group != "owner":
            fill, pen, font = "#F5F5F5", "#CCCCCC", "#9A9A9A"
        if highlight and group == highlight:
            pen = "#1B5FAA"
        width = 3 if highlight and group == highlight else 1.2
        out.append(f'{k} [label="{label}" fillcolor="{fill}" color="{pen}" fontcolor="{font}" penwidth={width}];')
    for a, b, l in EDGES:
        out.append(f'{a} -> {b} [label="{l}"];')
    out.append("}")
    return "\n".join(out)


for name, hl in [("diagram", None)] + [(f"diagram-{g}", g) for g in "ABCDEF"]:
    subprocess.run(["dot", "-Tpng", "-Gdpi=200", "-o", f"{name}.png"], input=dot(hl).encode(), check=True)
    subprocess.run(["dot", "-Tsvg", "-o", f"{name}.svg"], input=dot(hl).encode(), check=True)
