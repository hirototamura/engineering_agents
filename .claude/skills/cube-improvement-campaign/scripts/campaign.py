#!/usr/bin/env python3
"""Prepare, run, and summarize a Balancing Cube recursive-improvement campaign.

The campaign specification is written and hashed before the first simulation.
`run` refuses to start when the specification, a pinned source revision, or the
resolved record package differs from the prepared values.

Subcommands:
  find-ledger   List candidate Wabi Ledger checkouts below a workspace.
  versions      List tags, branch heads, and Cube snapshot revisions of a checkout.
  prepare       Write the complete campaign specification to a new campaign folder.
  run           Execute the prepared segments in order (resumable).
  status        Print the campaign state.

Only the Python standard library is used by this file. Engineering Agents and
the record package are reached through subprocesses with the selected Python.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SPEC_VERSION = 1
MAX_SEGMENT_ROUNDS = 20  # Engineering Agents' per-run round ceiling.
MAX_CANDIDATES = 80
MAX_WALL_S = 7200
# Wabi Ledger is the current name. Earlier names stay accepted for older checkouts.
RECORD_DIR_NAMES = ("wabi_ledger", "wabi-ledger", "wabi_record", "wabi-record", "one-piece", "one_piece")
RECORD_PACKAGES = ("wabi_ledger", "wabi_record", "onepiece")
RECORD_DIST_NAMES = ("wabi-ledger", "wabi_ledger", "wabi-record", "wabi_record", "one-piece-engineering", "one-piece", "onepiece")
STORE_RELATIVE = Path("projects/balancing-cube/store")
ENV_PREFIXES = ("LLM_", "OLLAMA_", "VLLM_", "CUDA_VISIBLE_DEVICES", "JAX_", "MUJOCO_")
SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")
SKILL_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EA_ROOT = Path(__file__).resolve().parents[4]


class CampaignError(RuntimeError):
    pass


# ---------------------------------------------------------------- utilities

def now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and result.returncode:
        raise CampaignError(f"git {' '.join(args)} failed in {repo}: {result.stderr.strip()}")
    return result.stdout.strip()


def git_provenance(repo: Path) -> dict:
    repo = repo.resolve()
    status = git(repo, "status", "--porcelain", "--untracked-files=no")
    return {
        "path": str(repo),
        "commit": git(repo, "rev-parse", "HEAD"),
        "describe": git(repo, "describe", "--tags", "--always", "--dirty", check=False) or None,
        "branch": git(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False) or None,
        "remote": git(repo, "remote", "get-url", "origin", check=False) or None,
        "tracked_changes": status.splitlines(),
    }


def masked_environment() -> dict:
    selected = {}
    for name, value in sorted(os.environ.items()):
        if name.startswith(ENV_PREFIXES):
            selected[name] = "<set>" if any(marker in name for marker in SECRET_MARKERS) else value
    return selected


def segment_rounds(iterations: int, per_segment: int) -> list[int]:
    if iterations < 1:
        raise CampaignError("iterations must be at least 1")
    if not 1 <= per_segment <= MAX_SEGMENT_ROUNDS:
        raise CampaignError(f"segment rounds must be 1..{MAX_SEGMENT_ROUNDS}")
    count = math.ceil(iterations / per_segment)
    base, extra = divmod(iterations, count)
    return [base + (1 if index < extra else 0) for index in range(count)]


def campaign_id_from(path: Path) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", path.name).strip("-.")
    return value or "cube-campaign"


# ------------------------------------------------------- record discovery

def is_record_checkout(path: Path) -> bool:
    return (path / ".git").exists() and (path / STORE_RELATIVE / "commits").is_dir()


def find_records(workspace: Path, max_depth: int = 3) -> list[dict]:
    found = []
    workspace = workspace.expanduser().resolve()
    for root, dirs, _files in os.walk(workspace):
        current = Path(root)
        depth = len(current.relative_to(workspace).parts)
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"node_modules", "__pycache__"}
                   and not d.startswith(("venv", ".venv"))]
        if depth >= max_depth:
            dirs[:] = []
        if is_record_checkout(current):
            entry = {"path": str(current), "name_match": current.name in RECORD_DIR_NAMES}
            try:
                entry.update(git_provenance(current))
            except CampaignError as error:
                entry["git_error"] = str(error)
            found.append(entry)
            dirs[:] = []
    return sorted(found, key=lambda item: (not item["name_match"], item["path"]))


def snapshot_revisions(store: Path, project_id: str, snapshot_id: str) -> list[dict]:
    revisions = {}
    for records_file in sorted((store / "commits").glob("*/records.json")):
        payload = read_json(records_file)
        records = payload if isinstance(payload, list) else payload.get("records", [])
        for record in records:
            if (record.get("kind") == "simulation_snapshot" and record.get("id") == snapshot_id
                    and record.get("project_id", project_id) == project_id):
                revisions[record["revision"]] = {
                    "revision": record["revision"],
                    "created_at": record.get("created_at"),
                    "status": record.get("status"),
                    "commit": records_file.parent.name,
                }
    return sorted(revisions.values(), key=lambda item: str(item.get("created_at")))


def record_versions(checkout: Path, project_id: str, snapshot_id: str, fetch: bool) -> dict:
    checkout = checkout.resolve()
    if fetch:
        git(checkout, "fetch", "--tags", "--prune", "origin", check=False)
    tags = []
    for line in git(checkout, "for-each-ref", "--sort=-creatordate",
                    "--format=%(refname:short)\t%(objectname)\t%(creatordate:iso-strict)\t%(subject)",
                    "refs/tags", check=False).splitlines():
        name, commit, date, subject = (line.split("\t") + ["", "", ""])[:4]
        tags.append({"tag": name, "commit": commit, "date": date, "subject": subject})
    branches = []
    for line in git(checkout, "for-each-ref", "--sort=-committerdate",
                    "--format=%(refname:short)\t%(objectname)\t%(committerdate:iso-strict)\t%(subject)",
                    "refs/remotes/origin", check=False).splitlines():
        name, commit, date, subject = (line.split("\t") + ["", "", ""])[:4]
        if name.endswith("/HEAD"):
            continue
        branches.append({"branch": name, "commit": commit, "date": date, "subject": subject})
    return {
        "checkout": git_provenance(checkout),
        "tags": tags[:15],
        "remote_branches": branches[:15],
        "snapshot_revisions_in_checked_out_store": snapshot_revisions(
            checkout / STORE_RELATIVE, project_id, snapshot_id),
        "note": "Snapshot revisions are read from the checked-out store. Check them again after checkout of another version.",
    }


# ------------------------------------------------------ evidence objects

def referenced_objects(store: Path) -> dict[str, Path]:
    """Map each referenced artifact SHA-256 to the commit folder that references it."""
    referenced = {}
    for records_file in sorted((store / "commits").glob("*/records.json")):
        payload = read_json(records_file)
        records = payload if isinstance(payload, list) else payload.get("records", [])
        for record in records:
            for artifact in record.get("artifacts") or []:
                digest = artifact.get("sha256")
                if digest and re.fullmatch(r"[0-9a-f]{64}", digest):
                    referenced.setdefault(digest, records_file.parent)
    return referenced


def present_objects(store: Path) -> set[str]:
    return {path.name for path in (store / "commits").glob("*/objects/*") if path.is_file()}


def restore_objects(store: Path, sources: list[Path]) -> dict:
    """Copy missing, hash-verified evidence objects from other local stores."""
    referenced = referenced_objects(store)
    missing = set(referenced) - present_objects(store)
    copied = []
    for source in sources:
        if not missing:
            break
        for candidate in (source / "commits").glob("*/objects/*"):
            if candidate.name in missing and candidate.is_file() and not candidate.is_symlink():
                if sha256_file(candidate) != candidate.name:
                    continue
                target = referenced[candidate.name] / "objects" / candidate.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate, target)
                missing.discard(candidate.name)
                copied.append(candidate.name)
    return {"sources": [str(source) for source in sources], "copied_objects": len(copied),
            "referenced_objects": len(referenced), "missing_after_local_copy": len(missing)}


FETCH = r"""
import importlib, json, sys
from pathlib import Path
store_path, project_dir = sys.argv[1:3]
for package in PACKAGES:
    try:
        Store = importlib.import_module(package).Store
        break
    except (ModuleNotFoundError, AttributeError):
        continue
store = Store(store_path)
out = []
for manifest in sorted(Path(project_dir).glob("*manifest*.json")):
    data = json.loads(manifest.read_text())
    assets = ([data["bundle"]] if isinstance(data.get("bundle"), dict) else []) + list(data.get("packs") or [])
    for asset in assets:
        if asset.get("url") and asset.get("sha256"):
            result = store.fetch(asset["url"], expected_sha256=asset["sha256"])
            out.append({"manifest": manifest.name, "url": asset["url"], "sha256": asset["sha256"],
                        "restored_artifacts": result.get("restored_artifacts")})
print(json.dumps(out))
""".replace("PACKAGES", repr(RECORD_PACKAGES))


def fetch_release_evidence(python: str, ea_root: Path, store: Path, record_root: Path) -> list:
    result = subprocess.run([python, "-c", FETCH, str(store), str(record_root / STORE_RELATIVE.parent)],
                            cwd=ea_root, env=ea_env(ea_root), capture_output=True, text=True)
    if result.returncode:
        raise CampaignError("Release evidence fetch failed:\n" + (result.stderr or result.stdout)[-4000:])
    return json.loads(result.stdout.strip().splitlines()[-1])


# --------------------------------------------------------------- preflight

PREFLIGHT = r"""
import hashlib, importlib, importlib.metadata as md, json, sys
store, project, snapshot_id, revision, backend = sys.argv[1:6]
out = {}
bridge_module = None
for name in ("integrations.wabi_ledger.mechanical_bridge", "integrations.wabi_record.mechanical_bridge",
             "integrations.one_piece.mechanical_bridge"):
    try:
        bridge_module = importlib.import_module(name)
        out["bridge_module"] = name
        break
    except ModuleNotFoundError:
        continue
if bridge_module is None:
    raise SystemExit("No Engineering Agents record bridge is importable")
for package in PACKAGES:
    try:
        module = importlib.import_module(package)
        out.setdefault("record_packages", {})[package] = module.__file__
    except ModuleNotFoundError:
        pass
for dist in DISTS:
    try:
        out.setdefault("record_distributions", {})[dist] = md.version(dist)
    except md.PackageNotFoundError:
        pass
bridge = bridge_module.MechanicalBridge(store, project_id=project, snapshot_id=snapshot_id,
                                        snapshot_revision=revision)
snapshot = bridge.load_snapshot()
encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str).encode()
out["snapshot_sha256"] = hashlib.sha256(encoded).hexdigest()
out["scoring_contract_ref"] = snapshot.get("scoring_contract_ref")
if backend == "mujoco_cpu":
    import mujoco
    out["mujoco"] = mujoco.__version__
else:
    import jax, mujoco
    out["mujoco"] = mujoco.__version__
    out["jax_devices"] = [str(device) for device in jax.devices()]
out["python"] = sys.version
out["executable"] = sys.executable
print(json.dumps(out))
""".replace("DISTS", repr(RECORD_DIST_NAMES)).replace("PACKAGES", repr(RECORD_PACKAGES))


def ea_env(ea_root: Path) -> dict:
    env = dict(os.environ)
    src = str(ea_root / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def run_preflight(python: str, ea_root: Path, store: Path, ssot: dict, backend: str) -> dict:
    result = subprocess.run(
        [python, "-c", PREFLIGHT, str(store), ssot["project_id"], ssot["snapshot_id"],
         ssot["snapshot_revision"], backend],
        cwd=ea_root, env=ea_env(ea_root), capture_output=True, text=True)
    if result.returncode:
        raise CampaignError("Preflight failed (store integrity, snapshot, record package or simulator):\n"
                            + (result.stderr.strip() or result.stdout.strip())[-4000:])
    return json.loads(result.stdout.strip().splitlines()[-1])


def package_inside(paths: dict, root: Path) -> bool:
    root = root.resolve()
    return any(Path(path).resolve().is_relative_to(root) for path in paths.values() if path)


# ------------------------------------------------------------------ prepare

def prepare(args) -> dict:
    campaign = Path(args.campaign_dir).expanduser().resolve()
    if campaign.exists() and any(campaign.iterdir()):
        raise CampaignError(f"Campaign folder must be new or empty: {campaign}")
    created = not campaign.exists()
    try:
        return _prepare(args, campaign)
    except BaseException:
        # A rejected preparation leaves no partial specification behind.
        if created:
            shutil.rmtree(campaign, ignore_errors=True)
        else:
            for child in campaign.iterdir():
                shutil.rmtree(child) if child.is_dir() else child.unlink()
        raise


def _prepare(args, campaign: Path) -> dict:
    ea_root = Path(args.engineering_agents).expanduser().resolve()
    record_root = Path(args.ledger).expanduser().resolve()
    source_store = Path(args.store).expanduser().resolve() if args.store else record_root / STORE_RELATIVE
    if not is_record_checkout(record_root):
        raise CampaignError(f"Not a Wabi Ledger checkout with a Cube store: {record_root}")
    if not (ea_root / "src/scenario/balancing_cube/scenario.yaml").is_file():
        raise CampaignError(f"Not an Engineering Agents checkout: {ea_root}")

    confirmed_commit = git(record_root, "rev-parse", f"{args.ledger_ref}^{{commit}}")
    record_git = git_provenance(record_root)
    if record_git["commit"] != confirmed_commit:
        raise CampaignError(
            f"Wabi Ledger HEAD {record_git['commit']} is not the confirmed version "
            f"{args.ledger_ref} ({confirmed_commit}). Check out the confirmed version first.")
    sources = {"wabi_ledger": record_git, "engineering_agents": git_provenance(ea_root)}
    if args.simulation:
        sources["balancing_cube_simulation"] = git_provenance(Path(args.simulation).expanduser())
    dirty = {name: info["tracked_changes"] for name, info in sources.items() if info["tracked_changes"]}
    if dirty and not args.allow_dirty:
        raise CampaignError(f"Tracked changes are present; commit them or pass --allow-dirty: {dirty}")

    ssot = {"project_id": args.project_id, "snapshot_id": args.snapshot_id,
            "snapshot_revision": args.snapshot_revision}
    available = {item["revision"] for item in snapshot_revisions(source_store, args.project_id, args.snapshot_id)}
    if args.snapshot_revision not in available:
        raise CampaignError(f"Snapshot revision {args.snapshot_revision!r} is not in {source_store}. "
                            f"Available: {sorted(available)}")

    rounds = segment_rounds(args.iterations, args.segment_rounds)
    max_candidates = args.max_candidates or min(MAX_CANDIDATES, max(20, 4 * max(rounds)))
    max_wall_s = args.max_wall_s or min(MAX_WALL_S, max(1800, 360 * max(rounds)))
    if not 1 <= max_candidates <= MAX_CANDIDATES or not 0 < max_wall_s <= MAX_WALL_S:
        raise CampaignError(f"Per-segment limits: 1..{MAX_CANDIDATES} candidates, <= {MAX_WALL_S} s")

    # Campaign-local copy of the record store. Runs publish their evidence to it,
    # so the pinned Wabi Ledger checkout is never changed by the campaign.
    store_copy = campaign / "ssot-store"
    shutil.copytree(source_store, store_copy,
                    ignore=shutil.ignore_patterns("index.sqlite*", "*.lock", ".lock"))
    restored = restore_objects(store_copy, [Path(p).expanduser().resolve() for p in args.object_source])
    if args.fetch_release_evidence:
        restored["release_fetch"] = fetch_release_evidence(args.python, ea_root, store_copy, record_root)
    missing = sorted(set(referenced_objects(store_copy)) - present_objects(store_copy))
    restored["missing_objects"] = len(missing)
    if missing:
        raise CampaignError(
            f"{len(missing)} referenced evidence objects are missing from the campaign store copy, so the "
            "store integrity check cannot pass. Add --object-source with a local store that holds them "
            "(for example the existing workspace checkout) and/or --fetch-release-evidence. "
            f"First missing: {missing[:3]}")
    manifests = sorted((store_copy / "commits").glob("*/manifest.json"))
    store_digest = hashlib.sha256("".join(
        f"{p.parent.name}:{sha256_file(p)}\n" for p in manifests).encode()).hexdigest()

    backend = {"cpu": "mujoco_cpu", "gpu": "mjx_gpu"}.get(args.backend, args.backend)
    preflight = run_preflight(args.python, ea_root, store_copy, ssot, backend)
    if not args.allow_foreign_record_package and not package_inside(preflight.get("record_packages", {}), record_root):
        raise CampaignError(
            "The record package imported by the selected Python is not the confirmed checkout: "
            f"{preflight.get('record_packages')}. Install it with `python -m pip install -e {record_root}` "
            "or pass --allow-foreign-record-package and state the reason.")

    campaign_id = campaign_id_from(campaign)
    spec_dir = campaign / "spec"
    llm = {"provider": args.llm_provider, "model": args.llm_model}
    llm = {key: value for key, value in llm.items() if value}
    segments = []
    previous_runs: list[str] = []
    for index, count in enumerate(rounds, start=1):
        name = f"s{index:02d}"
        run_dir = campaign / "runs" / name
        overrides = {
            "ssot": {"path": str(store_copy), **ssot},
            "backend": {"kind": backend},
            "agents": {"mode": "llm", **({"llm": llm} if llm else {})},
            "iteration": {"enabled": True, "count": count, "max_candidates": max_candidates,
                          "max_wall_s": max_wall_s,
                          "stagnation_rounds": min(args.stagnation_rounds or count, MAX_SEGMENT_ROUNDS),
                          "proposal_retries": args.proposal_retries},
            "memory": {"enabled": args.memory, "seed_runs": list(previous_runs) if args.memory else []},
        }
        override_path = spec_dir / "segments" / f"{name}.overrides.json"
        write_json(override_path, overrides)
        run_id = f"{campaign_id}-{name}"
        runspec_path = spec_dir / "segments" / f"{name}.runspec.json"
        command = [args.python, "-m", "tools.cli", "run", "balancing_cube",
                   "--override-file", str(override_path), "--output-dir", str(run_dir),
                   "--run-id", run_id, "--json"]
        # Without --json the dry run prints the fully resolved scenario configuration.
        dry = subprocess.run([part for part in command if part != "--json"]
                             + ["--dry-run", "--write-spec", str(runspec_path)],
                             cwd=ea_root, env=ea_env(ea_root), capture_output=True, text=True)
        if dry.returncode:
            raise CampaignError(f"Dry run rejected segment {name}:\n{(dry.stderr or dry.stdout)[-4000:]}")
        write_json(spec_dir / "segments" / f"{name}.resolved-config.json", json.loads(dry.stdout))
        segments.append({"name": name, "rounds": count, "run_id": run_id, "output_dir": str(run_dir),
                         "override_file": str(override_path), "runspec_file": str(runspec_path),
                         "memory_seed_runs": overrides["memory"]["seed_runs"],
                         "command": command, "cwd": str(ea_root)})
        previous_runs.append(str(run_dir))

    spec = {
        "spec_version": SPEC_VERSION,
        "campaign_id": campaign_id,
        "created_at": now(),
        "purpose": args.purpose,
        "operator_confirmation": {
            "wabi_ledger_ref": args.ledger_ref,
            "wabi_ledger_commit": confirmed_commit,
            "iterations": args.iterations,
            "confirmed_by_user": True,
        },
        "sources": sources,
        "record_store": {"source": str(source_store), "campaign_copy": str(store_copy),
                         "commit_count": len(manifests), "manifest_digest": store_digest,
                         "object_restoration": restored},
        "ssot": ssot,
        "simulation": {"scenario": "balancing_cube", "backend": backend,
                       "design_mode": "llm", "llm": llm or "scenario default (see dry-run files)",
                       "physics_thresholds_seeds": "frozen by the SSOT snapshot; not overridable"},
        "iteration_plan": {
            "iterations_requested": args.iterations,
            "definition": "One iteration is one EN/PI/R/E design round of the Engineering Agents Cube loop.",
            "segment_round_limit": args.segment_rounds,
            "segments": segments,
            "per_segment_budget": {"max_candidates": max_candidates, "max_wall_s": max_wall_s,
                                   "stagnation_rounds": args.stagnation_rounds or "equal to segment rounds",
                                   "proposal_retries": args.proposal_retries},
            "recursion": ("Each round re-reads persisted evidence and evolves the search policy. "
                          "Each later segment seeds agent memory with all earlier segment runs. "
                          "Every segment re-evaluates the frozen reference design first."),
            "early_stop": "A segment can stop before its round count on its recorded budget or failure reason.",
        },
        "halt_policy": {"continue_on_inconclusive": args.continue_on_inconclusive,
                        "on_drift": "abort before the next segment"},
        "evidence_limits": ("Numerical simulation evidence only. physical_verified stays false. "
                            "A selected candidate is not an adopted baseline; humans adopt baselines."),
        "preflight": preflight,
        "environment": masked_environment(),
        "host": {"platform": sys.platform, "python": args.python},
    }
    write_json(spec_dir / "campaign-spec.json", spec)
    (spec_dir / "campaign-spec.md").write_text(render_spec_markdown(spec), encoding="utf-8")
    sums = [f"{sha256_file(path)}  {path.relative_to(campaign).as_posix()}"
            for path in sorted(spec_dir.rglob("*")) if path.is_file() and path.name != "SHA256SUMS"]
    (spec_dir / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return {"campaign_dir": str(campaign), "spec": str(spec_dir / "campaign-spec.json"),
            "segments": [(s["name"], s["rounds"]) for s in segments]}


def render_spec_markdown(spec: dict) -> str:
    src = spec["sources"]
    lines = [
        f"# Cube improvement campaign {spec['campaign_id']}", "",
        f"Created {spec['created_at']}. This file renders `campaign-spec.json`; the JSON is authoritative.", "",
        "## Purpose", "", spec.get("purpose") or "(not stated)", "",
        "## Sources", "", "| Repository | Commit | Describe | Path |", "| --- | --- | --- | --- |",
    ]
    for name, info in src.items():
        lines.append(f"| {name} | `{info['commit']}` | {info.get('describe') or ''} | `{info['path']}` |")
    plan = spec["iteration_plan"]
    lines += [
        "", "## Record and model", "",
        f"- Confirmed Wabi Ledger version: `{spec['operator_confirmation']['wabi_ledger_ref']}`",
        f"- Snapshot: `{spec['ssot']['snapshot_id']}@{spec['ssot']['snapshot_revision']}`",
        f"- Snapshot SHA-256: `{spec['preflight'].get('snapshot_sha256')}`",
        f"- Campaign store copy: `{spec['record_store']['campaign_copy']}`",
        "", "## Simulation", "",
        f"- Backend: `{spec['simulation']['backend']}`; design mode `llm`; LLM {json.dumps(spec['simulation']['llm'])}",
        f"- Iterations requested: {plan['iterations_requested']} ({plan['definition']})",
        f"- Budget per segment: {json.dumps(plan['per_segment_budget'])}",
        f"- Recursion: {plan['recursion']}",
        "", "| Segment | Rounds | Run ID | Memory seeds |", "| --- | --- | --- | --- |",
    ]
    for segment in plan["segments"]:
        lines.append(f"| {segment['name']} | {segment['rounds']} | `{segment['run_id']}` | {len(segment['memory_seed_runs'])} |")
    lines += ["", "## Limits", "", spec["evidence_limits"], ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------- run

def verify_spec(campaign: Path) -> dict:
    sums = campaign / "spec" / "SHA256SUMS"
    if not sums.is_file():
        raise CampaignError("Missing spec/SHA256SUMS; prepare the campaign first")
    for line in sums.read_text(encoding="utf-8").splitlines():
        expected, relative = line.split("  ", 1)
        if sha256_file(campaign / relative) != expected:
            raise CampaignError(f"Campaign specification changed after preparation: {relative}")
    spec = read_json(campaign / "spec" / "campaign-spec.json")
    for name, info in spec["sources"].items():
        current = git_provenance(Path(info["path"]))
        if current["commit"] != info["commit"] or current["tracked_changes"] != info["tracked_changes"]:
            raise CampaignError(f"Source drift in {name}: spec {info['commit']}, now {current['commit']}")
    return spec


PACKAGE_PATHS = r"""
import importlib, json
out = {}
for package in PACKAGES:
    try:
        out[package] = importlib.import_module(package).__file__
    except ModuleNotFoundError:
        pass
print(json.dumps(out))
""".replace("PACKAGES", repr(RECORD_PACKAGES))


def current_record_packages(python: str, ea_root: Path) -> dict:
    result = subprocess.run([python, "-c", PACKAGE_PATHS], cwd=ea_root, env=ea_env(ea_root),
                            capture_output=True, text=True)
    if result.returncode:
        raise CampaignError("Cannot import the record package: " + (result.stderr or result.stdout)[-2000:])
    return json.loads(result.stdout.strip().splitlines()[-1])


def verify_record_package(spec: dict, segment: dict) -> None:
    """Stop when the selected interpreter no longer imports the prepared record checkout."""
    expected = spec["preflight"].get("record_packages", {})
    current = current_record_packages(segment["command"][0], Path(segment["cwd"]))
    if current != expected:
        raise CampaignError(f"Record package changed after preparation: prepared {expected}, now {current}")


def summarize_run(run_dir: Path) -> dict:
    summary = read_json(run_dir / "summary.json")
    best = summary.get("best") or {}
    return {key: summary.get(key) for key in (
        "run_id", "status", "stopped_reason", "iterations_requested", "iterations_completed",
        "candidates_evaluated", "selection_status", "numeric_gpu_verified", "physical_verified",
        "wall_time_s")} | {"best_candidate_id": best.get("candidate_id"),
                            "design_proposals": str(run_dir / "design_proposals.json")}


def run(args) -> dict:
    campaign = Path(args.campaign_dir).expanduser().resolve()
    spec = verify_spec(campaign)
    log_path = campaign / "campaign-log.jsonl"
    logs = campaign / "logs"
    logs.mkdir(exist_ok=True)
    continue_inconclusive = spec["halt_policy"]["continue_on_inconclusive"]
    results, halted = [], None
    for segment in spec["iteration_plan"]["segments"]:
        run_dir = Path(segment["output_dir"])
        if (run_dir / "summary.json").is_file():
            entry = {"segment": segment["name"], **summarize_run(run_dir)}
            results.append(entry)
            if entry["status"] != "completed" and not continue_inconclusive:
                halted = f"{segment['name']} is {entry['status']} ({entry.get('stopped_reason')})"
                break
            continue
        if run_dir.exists() and any(run_dir.iterdir()):
            halted = f"{segment['name']} has a partial run folder without summary.json; runs are immutable"
            break
        verify_spec(campaign)
        verify_record_package(spec, segment)
        started = now()
        with (logs / f"{segment['name']}.log").open("w", encoding="utf-8") as handle:
            process = subprocess.run(segment["command"], cwd=segment["cwd"],
                                     env=ea_env(Path(segment["cwd"])), stdout=handle,
                                     stderr=subprocess.STDOUT, text=True)
        entry = {"segment": segment["name"], "started_at": started, "finished_at": now(),
                 "exit_code": process.returncode}
        if (run_dir / "summary.json").is_file():
            entry.update(summarize_run(run_dir))
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        results.append(entry)
        status = entry.get("status")
        # The executor exits nonzero for an inconclusive summary; only that case may continue.
        if status is None or (process.returncode and status != "inconclusive"):
            halted = f"{segment['name']} exited with {process.returncode}; see logs/{segment['name']}.log"
            break
        if status != "completed" and not continue_inconclusive:
            halted = f"{segment['name']} is {entry['status']} ({entry.get('stopped_reason')})"
            break
    result = build_result(spec, results, halted)
    write_json(campaign / "results" / "campaign-result.json", result)
    return result


def build_result(spec: dict, results: list[dict], halted: str | None) -> dict:
    planned = spec["iteration_plan"]["segments"]
    completed = sum(r.get("iterations_completed") or 0 for r in results)
    finished_all = len(results) == len(planned) and halted is None
    return {
        "campaign_id": spec["campaign_id"],
        "updated_at": now(),
        "state": "finished" if finished_all else ("halted" if halted else "in_progress"),
        "halt_reason": halted,
        "iterations_requested": spec["iteration_plan"]["iterations_requested"],
        "iterations_completed": completed,
        "segments": results,
        "physical_verified": False,
        "interpretation": ("Per-segment selections come from the scenario's deterministic scoring. "
                           "This file does not adopt a baseline or claim physical validation."),
    }


def status(args) -> dict:
    campaign = Path(args.campaign_dir).expanduser().resolve()
    spec = read_json(campaign / "spec" / "campaign-spec.json")
    results = []
    for segment in spec["iteration_plan"]["segments"]:
        run_dir = Path(segment["output_dir"])
        if (run_dir / "summary.json").is_file():
            results.append({"segment": segment["name"], **summarize_run(run_dir)})
        else:
            results.append({"segment": segment["name"],
                            "state": "partial" if run_dir.exists() else "not_started"})
    return {"campaign_id": spec["campaign_id"], "segments": results}


# ---------------------------------------------------------------------- CLI

def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = root.add_subparsers(dest="command", required=True)

    find = sub.add_parser("find-ledger", help="find Wabi Ledger checkouts in a workspace")
    find.add_argument("workspace")
    find.add_argument("--max-depth", type=int, default=3)

    versions = sub.add_parser("versions", help="list versions to confirm with the user")
    versions.add_argument("checkout")
    versions.add_argument("--project-id", default="balancing-cube")
    versions.add_argument("--snapshot-id", default="cube.simulation.snapshot")
    versions.add_argument("--no-fetch", action="store_true")

    prep = sub.add_parser("prepare", help="write the full campaign specification")
    prep.add_argument("--campaign-dir", required=True)
    prep.add_argument("--ledger", required=True, help="checkout at the confirmed version")
    prep.add_argument("--ledger-ref", required=True, help="tag, branch, or commit the user confirmed")
    prep.add_argument("--snapshot-revision", required=True)
    prep.add_argument("--iterations", type=int, required=True)
    prep.add_argument("--purpose", default="")
    prep.add_argument("--store")
    prep.add_argument("--project-id", default="balancing-cube")
    prep.add_argument("--snapshot-id", default="cube.simulation.snapshot")
    prep.add_argument("--engineering-agents", default=str(DEFAULT_EA_ROOT))
    prep.add_argument("--simulation", help="balancing-cube-simulation checkout to record")
    prep.add_argument("--python", default=sys.executable)
    prep.add_argument("--backend", default="mujoco_cpu", choices=["mujoco_cpu", "mjx_gpu", "cpu", "gpu"])
    prep.add_argument("--llm-provider")
    prep.add_argument("--llm-model")
    prep.add_argument("--segment-rounds", type=int, default=MAX_SEGMENT_ROUNDS)
    prep.add_argument("--max-candidates", type=int)
    prep.add_argument("--max-wall-s", type=float)
    prep.add_argument("--stagnation-rounds", type=int)
    prep.add_argument("--proposal-retries", type=int, default=0, choices=[0, 1, 2, 3])
    prep.add_argument("--no-memory", dest="memory", action="store_false")
    prep.add_argument("--continue-on-inconclusive", action="store_true")
    prep.add_argument("--object-source", action="append", default=[],
                      help="another local store to copy missing evidence objects from (repeatable)")
    prep.add_argument("--fetch-release-evidence", action="store_true",
                      help="download the evidence packs named in the project manifests")
    prep.add_argument("--allow-dirty", action="store_true")
    prep.add_argument("--allow-foreign-record-package", action="store_true")

    for name in ("run", "status"):
        command = sub.add_parser(name)
        command.add_argument("campaign_dir")
    return root


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "find-ledger":
            output = find_records(Path(args.workspace), args.max_depth)
        elif args.command == "versions":
            output = record_versions(Path(args.checkout), args.project_id, args.snapshot_id, not args.no_fetch)
        elif args.command == "prepare":
            output = prepare(args)
        elif args.command == "run":
            output = run(args)
        else:
            output = status(args)
    except CampaignError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(json.dumps(output, indent=2, ensure_ascii=False))
    if args.command == "run" and output.get("state") == "halted":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
