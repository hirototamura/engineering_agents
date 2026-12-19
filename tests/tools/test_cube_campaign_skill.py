"""Regression tests for the cube-improvement-campaign skill helper."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".claude/skills/cube-improvement-campaign/scripts/campaign.py"


def load_helper():
    spec = importlib.util.spec_from_file_location("cube_campaign_helper", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


campaign = load_helper()


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def make_ledger(tmp_path: Path, *, object_bytes: bytes = b"evidence", store_object: bool = True) -> Path:
    repo = tmp_path / "wabi_ledger"
    commit = repo / "projects/balancing-cube/store/commits" / ("a" * 64)
    commit.mkdir(parents=True)
    digest = hashlib.sha256(object_bytes).hexdigest()
    records = [{
        "project_id": "balancing-cube", "kind": "simulation_snapshot", "id": "cube.simulation.snapshot",
        "revision": "rev-1", "created_at": "2026-12-01T00:00:00Z",
        "artifacts": [{"path": "frozen.json", "sha256": digest, "size_bytes": len(object_bytes)}],
    }]
    (commit / "records.json").write_text(json.dumps(records))
    (commit / "manifest.json").write_text(json.dumps({"record_count": 1}))
    (repo / ".gitignore").write_text("objects/\nindex.sqlite\n")
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "records")
    git(repo, "tag", "v1.0.0")
    if store_object:
        (commit / "objects").mkdir()
        (commit / "objects" / digest).write_bytes(object_bytes)
    return repo


def test_segments_split_iterations_within_the_round_ceiling():
    assert campaign.segment_rounds(5, 20) == [5]
    assert campaign.segment_rounds(45, 20) == [15, 15, 15]
    assert sum(campaign.segment_rounds(41, 20)) == 41
    assert max(campaign.segment_rounds(41, 20)) <= 20
    with pytest.raises(campaign.CampaignError):
        campaign.segment_rounds(0, 20)
    with pytest.raises(campaign.CampaignError):
        campaign.segment_rounds(5, 21)


def test_find_ledger_and_versions(tmp_path):
    repo = make_ledger(tmp_path)
    found = campaign.find_records(tmp_path)
    assert [entry["path"] for entry in found] == [str(repo)]
    assert found[0]["name_match"] is True
    versions = campaign.record_versions(repo, "balancing-cube", "cube.simulation.snapshot", fetch=False)
    assert versions["tags"][0]["tag"] == "v1.0.0"
    assert [item["revision"] for item in versions["snapshot_revisions_in_checked_out_store"]] == ["rev-1"]


def test_restore_objects_copies_only_hash_verified_missing_objects(tmp_path):
    source = make_ledger(tmp_path) / "projects/balancing-cube/store"
    target = tmp_path / "copy"
    target_commit = target / "commits" / ("a" * 64)
    target_commit.mkdir(parents=True)
    (target_commit / "records.json").write_text((source / "commits" / ("a" * 64) / "records.json").read_text())
    corrupt = tmp_path / "corrupt/commits/b/objects"
    corrupt.mkdir(parents=True)
    digest = next(iter(campaign.referenced_objects(target)))
    (corrupt / digest).write_bytes(b"not the evidence")

    result = campaign.restore_objects(target, [tmp_path / "corrupt"])
    assert result["missing_after_local_copy"] == 1
    result = campaign.restore_objects(target, [source])
    assert result == {"sources": [str(source)], "copied_objects": 1, "referenced_objects": 1,
                      "missing_after_local_copy": 0}
    assert campaign.sha256_file(target_commit / "objects" / digest) == digest


def prepare_args(tmp_path: Path, ledger: Path, **changes):
    argv = ["prepare", "--campaign-dir", str(tmp_path / "campaign"), "--ledger", str(ledger),
            "--ledger-ref", "v1.0.0", "--snapshot-revision", "rev-1", "--iterations", "25",
            "--engineering-agents", str(ROOT), "--python", sys.executable, "--allow-dirty",
            "--llm-provider", "ollama", "--llm-model", "llama3.2", "--purpose", "test"]
    for key, value in changes.items():
        argv += [f"--{key.replace('_', '-')}", str(value)]
    return campaign.parser().parse_args(argv)


def stub_preflight(monkeypatch, ledger: Path):
    monkeypatch.setattr(campaign, "run_preflight", lambda *args: {
        "record_packages": {"wabi_ledger": str(ledger / "src/wabi_ledger/__init__.py")},
        "snapshot_sha256": "0" * 64})


def test_prepare_writes_a_complete_hashed_specification(tmp_path, monkeypatch):
    pytest.importorskip("typer")
    ledger = make_ledger(tmp_path)
    stub_preflight(monkeypatch, ledger)
    output = campaign.prepare(prepare_args(tmp_path, ledger))
    root = Path(output["campaign_dir"])
    spec = json.loads((root / "spec/campaign-spec.json").read_text())

    assert output["segments"] == [("s01", 13), ("s02", 12)]
    assert spec["operator_confirmation"]["wabi_ledger_commit"] == git(ledger, "rev-parse", "HEAD")
    assert spec["sources"]["wabi_ledger"]["path"] == str(ledger)
    s01, s02 = spec["iteration_plan"]["segments"]
    assert s01["memory_seed_runs"] == [] and s02["memory_seed_runs"] == [s01["output_dir"]]
    overrides = json.loads(Path(s02["override_file"]).read_text())
    assert overrides["ssot"]["path"] == str(root / "ssot-store")
    assert overrides["iteration"]["count"] == 12 and overrides["iteration"]["stagnation_rounds"] == 12
    assert overrides["agents"] == {"mode": "llm", "llm": {"provider": "ollama", "model": "llama3.2"}}
    runspec = json.loads(Path(s02["runspec_file"]).read_text())
    assert runspec["scenario"] == "balancing_cube"
    assert (root / "ssot-store/commits").is_dir()
    assert not (root / "runs").exists()
    campaign.verify_spec(root)

    (root / "spec/campaign-spec.md").write_text("edited")
    with pytest.raises(campaign.CampaignError, match="changed after preparation"):
        campaign.verify_spec(root)


def test_prepare_rejects_unconfirmed_version_and_cleans_up(tmp_path, monkeypatch):
    ledger = make_ledger(tmp_path)
    stub_preflight(monkeypatch, ledger)
    (ledger / "README.md").write_text("later")
    git(ledger, "add", "-A")
    git(ledger, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "later")
    with pytest.raises(campaign.CampaignError, match="not the confirmed version"):
        campaign.prepare(prepare_args(tmp_path, ledger))
    assert not (tmp_path / "campaign").exists()


def test_prepare_rejects_missing_evidence_objects(tmp_path, monkeypatch):
    ledger = make_ledger(tmp_path, store_object=False)
    stub_preflight(monkeypatch, ledger)
    with pytest.raises(campaign.CampaignError, match="1 referenced evidence objects are missing"):
        campaign.prepare(prepare_args(tmp_path, ledger))
    assert not (tmp_path / "campaign").exists()


def test_prepare_rejects_a_record_package_outside_the_confirmed_checkout(tmp_path, monkeypatch):
    ledger = make_ledger(tmp_path)
    monkeypatch.setattr(campaign, "run_preflight", lambda *args: {
        "record_packages": {"onepiece": "/elsewhere/onepiece/__init__.py"}})
    with pytest.raises(campaign.CampaignError, match="not the confirmed checkout"):
        campaign.prepare(prepare_args(tmp_path, ledger))


def test_result_reports_halts_without_physical_claims():
    spec = {"campaign_id": "c", "iteration_plan": {"iterations_requested": 25,
            "segments": [{"name": "s01"}, {"name": "s02"}]}}
    result = campaign.build_result(spec, [{"segment": "s01", "iterations_completed": 13}],
                                   "s02 exited with 1")
    assert result["state"] == "halted"
    assert result["iterations_completed"] == 13
    assert result["physical_verified"] is False


def test_run_executes_segments_in_order_and_resumes(tmp_path, monkeypatch):
    pytest.importorskip("typer")
    ledger = make_ledger(tmp_path)
    stub_preflight(monkeypatch, ledger)
    root = Path(campaign.prepare(prepare_args(tmp_path, ledger))["campaign_dir"])
    real_run = subprocess.run
    launched = []

    def fake_run(command, *args, **kwargs):
        if command[0] == "git":
            return real_run(command, *args, **kwargs)
        run_dir = Path(command[command.index("--output-dir") + 1])
        launched.append(run_dir.name)
        run_dir.mkdir(parents=True)
        status = "completed" if run_dir.name == "s01" or len(launched) > 2 else "inconclusive"
        (run_dir / "summary.json").write_text(json.dumps({
            "run_id": run_dir.name, "status": status, "stopped_reason": "round_budget",
            "iterations_completed": 13 if run_dir.name == "s01" else 12,
            "best": {"candidate_id": f"{run_dir.name}-best"}, "physical_verified": False}))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)
    monkeypatch.setattr(campaign, "current_record_packages", lambda *args: {
        "wabi_ledger": str(ledger / "src/wabi_ledger/__init__.py")})
    result = campaign.run(campaign.parser().parse_args(["run", str(root)]))
    assert launched == ["s01", "s02"]
    assert result["state"] == "halted" and "s02 is inconclusive" in result["halt_reason"]
    assert (root / "results/campaign-result.json").is_file()
    assert len((root / "campaign-log.jsonl").read_text().splitlines()) == 2

    # Runs are immutable: a halted segment is not repeated on resume.
    result = campaign.run(campaign.parser().parse_args(["run", str(root)]))
    assert launched == ["s01", "s02"]
    assert result["state"] == "halted"
    assert result["iterations_completed"] == 25


def prepared_campaign(tmp_path, monkeypatch, **changes):
    pytest.importorskip("typer")
    ledger = make_ledger(tmp_path)
    stub_preflight(monkeypatch, ledger)
    args = prepare_args(tmp_path, ledger)
    for key, value in changes.items():
        setattr(args, key, value)
    return ledger, Path(campaign.prepare(args)["campaign_dir"])


def test_run_stops_when_the_record_package_moves(tmp_path, monkeypatch):
    _ledger, root = prepared_campaign(tmp_path, monkeypatch)
    monkeypatch.setattr(campaign, "current_record_packages", lambda *args: {
        "wabi_ledger": "/elsewhere/wabi_ledger/__init__.py"})
    with pytest.raises(campaign.CampaignError, match="Record package changed"):
        campaign.run(campaign.parser().parse_args(["run", str(root)]))
    assert not (root / "runs").exists()


def test_run_continues_past_an_inconclusive_exit_when_allowed(tmp_path, monkeypatch):
    ledger, root = prepared_campaign(tmp_path, monkeypatch, continue_on_inconclusive=True)
    real_run = subprocess.run
    launched = []

    def fake_run(command, *args, **kwargs):
        if command[0] == "git":
            return real_run(command, *args, **kwargs)
        run_dir = Path(command[command.index("--output-dir") + 1])
        launched.append(run_dir.name)
        run_dir.mkdir(parents=True)
        (run_dir / "summary.json").write_text(json.dumps({
            "run_id": run_dir.name, "status": "inconclusive", "iterations_completed": 1}))
        return subprocess.CompletedProcess(command, 2)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)
    monkeypatch.setattr(campaign, "current_record_packages", lambda *args: {
        "wabi_ledger": str(ledger / "src/wabi_ledger/__init__.py")})
    result = campaign.run(campaign.parser().parse_args(["run", str(root)]))
    assert launched == ["s01", "s02"]
    assert result["state"] == "finished"
