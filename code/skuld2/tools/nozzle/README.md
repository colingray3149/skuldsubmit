# nozzle-axi sweeps

Run the `nozzle-axi` template many times, on this host or on Modal, and turn each run into a training sample.

- `run_case.sh <dir> <run_id> <ranks> k=v ...` packs one case with `skuld2 case pack`, runs it with `skuld2 case-run`
  (OpenFOAM env from `SKULD2_FOAM_ENV`), then extracts its sample with `python/jet/jetdata.py`.
- `run_queue.sh <queue.tsv> <dir> <ranks>` is one worker: it claims the next line of `<queue.tsv>` (`RunID<TAB>k=v ...`)
  under a lock and runs it; start several with `systemd-run --user`.
- `sweep.py [cells_per_throat_radius]` writes the training design; `valcases.py` the CFD runs at Love et al. (1959)
  conditions. `hinpr_patch*.py` move NPR > 55 lines to Minmod at max_co 0.35 (vanLeer goes negative in the lip
  expansion there).
- `pack_batch.sh <queue.tsv> <dir> <ranks>` packs a queue into tarballs; `modal_of.py` runs them on Modal CPUs with the
  same OpenFOAM closure (`sweep`, `solve`, `render`, `status`, `harvest`).
