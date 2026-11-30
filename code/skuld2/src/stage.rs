// Source: skuld2 (private repo) src/stage.rs at 6b7e8b9, verbatim.
// Shows: staging a case set for Odin pods: the manifest cfd launch generates, so no agent copies one by hand.
//! Host side, before any pod: cases from templates (idempotent on the spec), runs allocated and staged as
//! tarballs on a node, and sweeps planned from a campaign file. skuld2 never launches pods; `cfd launch`
//! (`ops::launch`) prints the launch spec Odin's `cfd.launch` turns into one `create_many` call.

use crate::case::template::{Template, Values};
use crate::caserun::StageManifest;
use crate::config::Config;
use crate::eggs;
use crate::files;
use crate::run::{Mark, Run, now};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::Command;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CaseRecord {
    pub schema: String,
    pub case_id: String,
    pub template: String,
    pub template_version: u32,
    pub spec_sha256: String,
    pub params: BTreeMap<String, Value>,
    pub family: String,
    #[serde(default)]
    pub sweep: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub validation: Vec<toml::Table>,
    pub created: String,
}

fn spec_digest(template: &Template, params: &BTreeMap<String, Value>, validation: &[toml::Table]) -> String {
    files::sha256_bytes(
        json!({"template": template.id, "version": template.version, "params": params, "validation": validation})
            .to_string()
            .as_bytes(),
    )
}

/// Write `cases/<id>/{case.json,template.toml}` unless a case with the same spec exists; returns its id and
/// whether it was new. The caller commits.
pub fn create_case(
    config: &Config,
    template: &Template,
    given: &BTreeMap<String, Value>,
    sweep: Option<&str>,
) -> Result<(String, bool)> {
    let mut given = given.clone();
    let validation: Vec<toml::Table> = match given.remove("validation") {
        Some(value) => serde_json::from_value(value).context("invalid validation overrides")?,
        None => Vec::new(),
    };
    let mut seen = std::collections::BTreeSet::new();
    for row in &validation {
        let metric = row.get("metric").and_then(toml::Value::as_str).context("validation override needs a metric")?;
        ensure!(seen.insert(metric), "duplicate validation override for {metric}");
        ensure!(template.validation.iter().filter(|v| v.get("metric").and_then(toml::Value::as_str) == Some(metric)).count() == 1,
            "validation override metric {metric} must match exactly one template row");
        let original = template.validation.iter().find(|v| v.get("metric").and_then(toml::Value::as_str) == Some(metric)).unwrap();
        for (key, value) in row {
            match key.as_str() {
                "metric" => {},
                "id" => ensure!(value.as_str().is_some_and(|s| !s.is_empty()), "validation id must be a nonempty string"),
                "function" => ensure!(original.get(key) == Some(value), "validation function cannot be changed"),
                "expected" => ensure!(value.as_float().is_some_and(f64::is_finite) || value.as_integer().is_some(), "validation expected must be finite numeric"),
                "tolerance" => {
                    let tolerances = value.as_table().context("validation tolerance must be a table")?;
                    ensure!(!tolerances.is_empty(), "validation tolerance is empty");
                    for (unit, amount) in tolerances {
                        ensure!(["abs", "rel", "count", "cells", "deg", "gci_band"].contains(&unit.as_str()), "unknown tolerance unit {unit}");
                        let n = amount.as_float().or_else(|| amount.as_integer().map(|x| x as f64)).context("tolerance must be numeric")?;
                        ensure!(n.is_finite() && n >= 0.0, "tolerance must be finite and nonnegative");
                    }
                },
                _ => bail!("unsupported validation override {key}"),
            }
        }
    }
    let values = template.values(&given, 1)?;
    let params: BTreeMap<_, _> = values
        .iter()
        .filter(|(k, _)| template.params.contains_key(*k))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    let digest = spec_digest(template, &params, &validation);
    let eggs = &config.repositories.eggs;
    if let Ok(entries) = std::fs::read_dir(eggs.join("cases")) {
        for entry in entries {
            let path = entry?.path().join("case.json");
            if let Ok(record) = files::read_json::<CaseRecord>(&path)
                && record.spec_sha256 == digest
            {
                return Ok((record.case_id, false));
            }
        }
    }
    let case_id = eggs::next_id(eggs, "cases", "Case")?;
    let family = match params.get("family") {
        Some(Value::String(family)) => family.clone(),
        _ => template.family.clone(),
    };
    let record = CaseRecord {
        schema: "skuld2.case/1".into(),
        case_id: case_id.clone(),
        template: template.id.clone(),
        template_version: template.version,
        spec_sha256: digest,
        params,
        family,
        sweep: sweep.map(str::to_owned),
        validation,
        created: now(),
    };
    let dir = eggs.join("cases").join(&case_id);
    files::write_json(&dir.join("case.json"), &record)?;
    std::fs::copy(
        template.dir.join("template.toml"),
        dir.join("template.toml"),
    )?;
    Ok((case_id, true))
}

/// Allocate a run for `case_id`, render it, tar `<run_id>/{run.yaml,template.toml,case/}` into the node's stage
/// folder, write `runs/<run_id>/run.yaml` at CASE_BUILT. Returns the stage manifest (also written beside the tar).
pub fn stage_case(
    config: &Config,
    case_id: &str,
    node: &str,
    ranks: u32,
    group: &str,
) -> Result<StageManifest> {
    ensure!(case_id.strip_prefix("Case").is_some_and(|digits| digits.len() == 5 && digits.bytes().all(|b| b.is_ascii_digit())), "invalid case id {case_id:?}");
    validate_sweep_id(group)?;
    ensure!(ranks > 0, "ranks must be positive");
    let eggs = &config.repositories.eggs;
    let mut record: CaseRecord = files::read_json(&eggs.join("cases").join(case_id).join("case.json"))?;
    record.sweep = (group != "single").then(|| group.to_owned());
    let template = Template::load(&config.templates(), &record.template)?;
    ensure!(
        template.version == record.template_version,
        "template {} changed version since {case_id} was created",
        template.id
    );
    ensure!(
        config.nodes.contains_key(node),
        "node {node} is not declared in config [nodes]"
    );
    let run_id = eggs::next_id(eggs, "runs", "Run")?;
    let build = tempdir_under(&config.repositories.store.join("tmp"))?;
    let (run, mut manifest) = pack(
        config,
        &template,
        &record,
        &run_id,
        Some(node),
        ranks,
        &build,
    )?;
    manifest.tar = config
        .nodes_root
        .pod_stage
        .join(group)
        .join(format!("{run_id}.tar"))
        .to_string_lossy()
        .into_owned();
    files::write_json(&build.join(format!("{run_id}.json")), &manifest)?;
    deliver(config, node, &build, group, &run_id)?;
    run.save(&eggs.join("runs").join(&run_id))?;
    std::fs::remove_dir_all(&build)?;
    Ok(manifest)
}

/// Render `record` and write `<out>/<run_id>.tar` holding `<run_id>/{run.yaml,template.toml,case/}` at CASE_BUILT.
/// The manifest's `tar` is that local path. No eggs access: the gate and offload bundles use this directly.
pub fn pack(
    config: &Config,
    template: &Template,
    record: &CaseRecord,
    run_id: &str,
    node: Option<&str>,
    ranks: u32,
    out: &Path,
) -> Result<(Run, StageManifest)> {
    ensure!(
        config.openfoam.modules.contains(&template.module),
        "module {} is not in openfoam.modules",
        template.module
    );
    let values: Values = template.values(&record.params, ranks)?;
    let top = out.join(run_id);
    template.render(&values, &top.join("case"))?;
    let mut staged_template: toml::Value = toml::from_str(&std::fs::read_to_string(template.dir.join("template.toml"))?)?;
    if !record.validation.is_empty() {
        let rows = staged_template.get_mut("validation").and_then(toml::Value::as_array_mut).context("template has no validation rows")?;
        for override_row in &record.validation {
            let metric = override_row.get("metric").and_then(toml::Value::as_str).context("validation override needs a metric")?;
            let row = rows.iter_mut().find_map(|v| {
                let table = v.as_table_mut()?;
                (table.get("metric").and_then(toml::Value::as_str) == Some(metric)).then_some(table)
            }).with_context(|| format!("template has no validation metric {metric}"))?;
            row.extend(override_row.clone());
        }
    }
    std::fs::write(top.join("template.toml"), toml::to_string(&staged_template)?)?;
    let at = now();
    let sweep = record.sweep.as_ref().map(|id| load_sweep(&plan_path(config, id).with_file_name("sweep.toml"))).transpose()?;
    let run = Run {
        schema: "skuld2.run/1".into(),
        run_id: run_id.to_owned(),
        case_id: record.case_id.clone(),
        sweep: record.sweep.clone(),
        campaign: sweep.as_ref().map(|s| s.campaign.clone()),
        rung: sweep.as_ref().map(|s| s.rung.clone()),
        template: template.id.clone(),
        template_version: template.version,
        module: template.module.clone(),
        family: record.family.clone(),
        params: record.params.clone(),
        source_kind: Some("sim_self".into()),
        access: None,
        stage: "CASE_BUILT".into(),
        stages: vec![
            Mark {
                stage: "CREATED".into(),
                at: at.clone(),
            },
            Mark {
                stage: "CASE_BUILT".into(),
                at,
            },
        ],
        terminal: None,
        pause_reason: None,
        openfoam: format!(
            "{}-{}@{}",
            config.openfoam.distribution,
            config.openfoam.version,
            &config.openfoam.commit[..8]
        ),
        image: None,
        node: node.map(str::to_owned),
        ranks,
        manifest_sha256: Some(files::manifest_digest(&files::manifest(
            &top.join("case"),
        )?)?),
        mesh_sha256: None,
        cells: None,
        resolution: None,
        end_time_s: Some(template.number(&template.end_time, &values)?),
        sim_time_s: None,
        wall_s: None,
        last_time: None,
        judge: None,
        odin_folder: None,
        skuld2_commit: option_env!("SKULD2_COMMIT").map(str::to_owned),
        eggs_commit: None,
    };
    run.save(&top)?;
    let tar_path = out.join(format!("{run_id}.tar"));
    {
        let mut builder = tar::Builder::new(std::fs::File::create(&tar_path)?);
        builder.mode(tar::HeaderMode::Deterministic);
        builder.append_dir_all(run_id, &top)?;
        builder.finish()?;
    }
    std::fs::remove_dir_all(&top)?;
    let manifest = StageManifest {
        schema: "skuld2.stage/1".into(),
        run_id: run_id.to_owned(),
        case_id: record.case_id.clone(),
        tar: tar_path.to_string_lossy().into_owned(),
        sha256: files::sha256_file(&tar_path)?,
        bytes: std::fs::metadata(&tar_path)?.len(),
        campaign: run.campaign.clone(),
        rung: run.rung.clone(),
        params: record.params.iter().filter_map(|(name, value)| value.as_f64().filter(|v| v.is_finite()).map(|v| (name.clone(), v))).collect(),
    };
    Ok((run, manifest))
}

/// A case record that lives outside eggs (gate and offload packs).
pub fn loose_record(
    template: &Template,
    params: &BTreeMap<String, Value>,
    case_id: &str,
) -> Result<CaseRecord> {
    let values = template.values(params, 1)?;
    let params: BTreeMap<_, _> = values
        .into_iter()
        .filter(|(k, _)| template.params.contains_key(k))
        .collect();
    let family = match params.get("family") {
        Some(Value::String(family)) => family.clone(),
        _ => template.family.clone(),
    };
    Ok(CaseRecord {
        schema: "skuld2.case/1".into(),
        case_id: case_id.to_owned(),
        template: template.id.clone(),
        template_version: template.version,
        spec_sha256: spec_digest(template, &params, &[]),
        params,
        family,
        sweep: None,
        validation: Vec::new(),
        created: now(),
    })
}

/// Copy the tarball and its manifest into `<stage>/<group>/` on `node` (local, or rsync over ssh with a sha256
/// check on arrival).
fn deliver(config: &Config, node: &str, build: &Path, group: &str, run_id: &str) -> Result<()> {
    let dest = config.nodes_root.stage.join(group);
    let names = [format!("{run_id}.tar"), format!("{run_id}.json")];
    if is_local(node) {
        std::fs::create_dir_all(&dest).with_context(|| format!("creating {}", dest.display()))?;
        for name in &names {
            std::fs::copy(build.join(name), dest.join(name))?;
        }
        return Ok(());
    }
    let remote = dest.to_string_lossy();
    ssh(node, &format!("mkdir -p '{remote}'"))?;
    let status = Command::new("rsync")
        .arg("-a")
        .args(names.iter().map(|n| build.join(n)))
        .arg(format!("{node}:{remote}/"))
        .stdout(std::process::Stdio::null())
        .status()?;
    ensure!(status.success(), "rsync of {run_id} to {node} failed");
    let want = files::sha256_file(&build.join(&names[0]))?;
    let got = ssh(node, &format!("sha256sum '{remote}/{}'", names[0]))?;
    ensure!(
        got.starts_with(&want),
        "{run_id}.tar arrived on {node} with a different sha256"
    );
    Ok(())
}

pub fn is_local(node: &str) -> bool {
    std::fs::read_to_string("/proc/sys/kernel/hostname").is_ok_and(|host| host.trim() == node)
}

/// Runs `command` on `node` under POSIX sh, as local nodes run it: the remote login shell may be zsh, where a
/// glob that matches nothing is an error (pc's collect listing was skipped for it).
pub fn ssh(node: &str, command: &str) -> Result<String> {
    let out = Command::new("ssh")
        .args(["-o", "BatchMode=yes", node, &remote_sh(command)])
        .output()?;
    ensure!(
        out.status.success(),
        "ssh {node} {command}: {}",
        String::from_utf8_lossy(&out.stderr).trim()
    );
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

/// `sh -c '<command>'`, single-quoted for the remote shell that ssh hands it to.
fn remote_sh(command: &str) -> String {
    format!("sh -c '{}'", command.replace('\'', "'\\''"))
}

fn tempdir_under(parent: &Path) -> Result<PathBuf> {
    std::fs::create_dir_all(parent)?;
    let dir = parent.join(format!(
        "stage-{}-{}",
        std::process::id(),
        chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0)
    ));
    std::fs::create_dir(&dir)?;
    Ok(dir)
}

// ---- sweeps -------------------------------------------------------------------------------------------------

/// A campaign file: the template, the design over a parameter box, and the budget it declares. `campaign` and `rung`
/// are labels recorded on every run.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Sweep {
    pub id: String,
    pub campaign: String,
    pub rung: String,
    pub template: String,
    pub design: String,
    pub points: u32,
    pub seed: u32,
    #[serde(default)]
    pub node_preference: Vec<String>,
    #[serde(default)]
    pub ranks: Option<u32>,
    /// Pod deadline per case, seconds; with ranks and points it bounds the campaign's core-hours.
    pub deadline_seconds: u64,
    /// The campaign's declared core-hour budget; staging refuses a launch set whose worst case exceeds it.
    pub core_hours_cap: f64,
    #[serde(default)]
    pub params: BTreeMap<String, Axis>,
    #[serde(default)]
    pub fixed: BTreeMap<String, Value>,
    #[serde(default)]
    pub list: Vec<BTreeMap<String, Value>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Axis {
    pub lo: f64,
    pub hi: f64,
    #[serde(default)]
    pub scale: Option<String>,
    #[serde(default)]
    pub integer: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PlanEntry {
    pub case_id: String,
    pub params: BTreeMap<String, Value>,
    #[serde(default)]
    pub run_id: Option<String>,
    #[serde(default)]
    pub node: Option<String>,
}

pub fn load_sweep(path: &Path) -> Result<Sweep> {
    let sweep: Sweep = toml::from_str(
        &std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))?,
    )
    .with_context(|| format!("parsing {}", path.display()))?;
    ensure!(
        sweep
            .id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-'),
        "bad sweep id {}",
        sweep.id
    );
    ensure!(!sweep.id.is_empty(), "empty sweep id");
    ensure!(
        sweep.points > 0 && sweep.core_hours_cap > 0.0 && sweep.deadline_seconds > 0,
        "sweep {} needs positive points, deadline and core-hour cap",
        sweep.id
    );
    if sweep.design == "list" {
        ensure!(sweep.list.len() == sweep.points as usize, "list length must equal points");
    }
    Ok(sweep)
}

/// The design points: Sobol (Owen-scrambled), or the explicit list.
pub fn design(sweep: &Sweep) -> Result<Vec<BTreeMap<String, Value>>> {
    let mut points = Vec::new();
    match sweep.design.as_str() {
        "list" => points.extend(sweep.list.iter().cloned()),
        "sobol" => {
            for index in 0..sweep.points {
                let mut point = BTreeMap::new();
                for (dim, (name, axis)) in sweep.params.iter().enumerate() {
                    let u = sobol_burley::sample(index, dim as u32, sweep.seed) as f64;
                    let x = match axis.scale.as_deref() {
                        Some("log") => (axis.lo.ln() + u * (axis.hi.ln() - axis.lo.ln())).exp(),
                        None | Some("linear") => axis.lo + u * (axis.hi - axis.lo),
                        Some(other) => bail!("axis {name} has unknown scale {other}"),
                    };
                    point.insert(
                        name.clone(),
                        if axis.integer {
                            json!(x.round() as i64)
                        } else {
                            json!(x)
                        },
                    );
                }
                points.push(point);
            }
        }
        other => bail!("unknown design {other}; use sobol or list"),
    }
    for point in &mut points {
        for (key, value) in &sweep.fixed {
            point.entry(key.clone()).or_insert_with(|| value.clone());
        }
    }
    Ok(points)
}

pub fn validate_sweep_id(id: &str) -> Result<()> {
    ensure!(!id.is_empty() && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'), "invalid sweep id {id:?}");
    Ok(())
}

pub fn plan_path(config: &Config, id: &str) -> PathBuf {
    config
        .repositories
        .eggs
        .join("sweeps")
        .join(id)
        .join("plan.json")
}

/// Create one case per design point, write `sweeps/<id>/{sweep.toml,plan.json}`. The caller commits.
pub fn plan(config: &Config, sweep_file: &Path) -> Result<(Sweep, Vec<PlanEntry>)> {
    let sweep = load_sweep(sweep_file)?;
    let template = Template::load(&config.templates(), &sweep.template)?;
    let points = design(&sweep)?;
    let path = plan_path(config, &sweep.id);
    ensure!(
        !path.exists(),
        "sweep {} is already planned; give the campaign file a new id to launch it again",
        sweep.id
    );
    let mut entries = Vec::new();
    for point in points {
        let (case_id, _) = create_case(config, &template, &point, Some(&sweep.id))?;
        entries.push(PlanEntry {
            case_id,
            params: point,
            run_id: None,
            node: None,
        });
    }
    files::atomic_write(&path.with_file_name("sweep.toml"), toml::to_string(&sweep)?.as_bytes())?;
    files::write_json(&path, &entries)?;
    Ok((sweep, entries))
}

/// Stage every planned case without a run on `node`, after the core-hour check. Returns the launch list.
pub fn stage_sweep(config: &Config, id: &str, node: &str) -> Result<Vec<StageManifest>> {
    validate_sweep_id(id)?;
    let sweep = load_sweep(&plan_path(config, id).with_file_name("sweep.toml"))?;
    ensure!(
        sweep.node_preference.iter().any(|n| n == node),
        "node {node} is not in sweep {id}'s node_preference {:?}",
        sweep.node_preference
    );
    let ranks = match sweep.ranks {
        Some(ranks) => ranks,
        None => {
            config
                .nodes
                .get(node)
                .with_context(|| format!("node {node} is not declared"))?
                .ranks_default
        }
    };
    let mut entries: Vec<PlanEntry> = files::read_json(&plan_path(config, id))?;
    let pending = entries.iter().filter(|e| e.run_id.is_none()).count() as f64;
    let staged = (entries.len() as f64) - pending;
    let worst = (staged + pending) * ranks as f64 * sweep.deadline_seconds as f64 / 3600.0;
    ensure!(
        worst <= sweep.core_hours_cap,
        "sweep {id}: {} cases x {ranks} ranks x {} s is {worst:.0} core-h, over its core_hours_cap {}",
        entries.len(),
        sweep.deadline_seconds,
        sweep.core_hours_cap
    );
    let mut launches = Vec::new();
    for entry in entries.iter_mut().filter(|e| e.run_id.is_none()) {
        let manifest = stage_case(config, &entry.case_id, node, ranks, id)?;
        entry.run_id = Some(manifest.run_id.clone());
        entry.node = Some(node.to_owned());
        launches.push(manifest);
    }
    files::write_json(&plan_path(config, id), &entries)?;
    Ok(launches)
}

/// Counts by stage and terminal state, and failure classes, over the sweep's runs.
pub fn sweep_status(config: &Config, id: &str) -> Result<Value> {
    validate_sweep_id(id)?;
    let entries: Vec<PlanEntry> = files::read_json(&plan_path(config, id))?;
    let mut stages: BTreeMap<String, u64> = BTreeMap::new();
    let mut terminals: BTreeMap<String, u64> = BTreeMap::new();
    let mut failures: BTreeMap<String, u64> = BTreeMap::new();
    for entry in &entries {
        let Some(run_id) = &entry.run_id else {
            *stages.entry("PLANNED".into()).or_default() += 1;
            continue;
        };
        let run = Run::load(&config.repositories.eggs.join("runs").join(run_id))?;
        *stages.entry(run.stage.clone()).or_default() += 1;
        if let Some(terminal) = &run.terminal {
            *terminals.entry(terminal.state.clone()).or_default() += 1;
            if terminal.state != "COMPLETED" {
                *failures.entry(terminal.name.clone()).or_default() += 1;
            }
        }
    }
    Ok(
        json!({"sweep": id, "cases": entries.len(), "stages": stages, "terminal": terminals, "failure_names": failures}),
    )
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_remote_command_runs_under_sh_with_its_quotes_intact() {
        let script = "for m in /nonexistent-skuld2-dir/*/x; do [ -f \"$m\" ] || continue; echo \"$m\"; done; echo 'it'\"'\"'s ok'";
        let out = std::process::Command::new("sh").args(["-c", &super::remote_sh(script)]).output().unwrap();
        assert!(out.status.success());
        assert_eq!(String::from_utf8_lossy(&out.stdout), "it's ok\n");
    }
}
