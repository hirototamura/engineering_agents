import json
import os
from pathlib import Path

import pytest

pytest.importorskip("wabi_ledger.cube_scoring", reason="The current evaluator requires the Wabi Ledger checkout")

from integrations.wabi_ledger.mechanical_bridge import MechanicalBridge
from scenario.balancing_cube.adapter import BalancingCubeAdapter
from scenario.balancing_cube.evaluation import aggregate, selection_key
from scenario.balancing_cube.memory import EngineeringMemory

WORKSPACE = Path(__file__).resolve().parents[3]
STORE = Path(os.environ.get("EA_WABI_LEDGER_STORE", WORKSPACE / "wabi_ledger/projects/balancing-cube/store"))


@pytest.fixture(scope="module")
def snapshot():
    if not STORE.exists():
        pytest.skip("Integration requires the sibling canonical Cube store")
    bridge = MechanicalBridge(STORE, snapshot_revision="requirement-scoring-20261115-2")
    # A metadata-only checkout still validates canonical records and references.
    # These scoring tests provide their own rollouts and do not consume archived objects.
    check = bridge.store.check(bridge.project_id)
    with pytest.MonkeyPatch.context() as patch:
        if check["errors"] == ["Missing artifact object"]:
            patch.setattr(bridge.store, "check", lambda _project: {"ok": True})
        return bridge.load_snapshot()


def record(tilt=1, drift=1):
    rows = [{"time_s": i * .015, "tilt_total_deg": tilt, "pivot_displacement_mm": drift} for i in range(668)]
    return {"run_id": "case-1", "domain_id": "nominal", "condition_id": "release", "seed": 1,
            "summary": {"simulated_duration_s": 10.005, "status": "completed"}, "rows": rows,
            "screening": [], "paired_metrics": {"passed": False}}


def test_adapter_feedback_returns_measured_requirement_values_and_exact_contract(snapshot):
    data = record(3)
    result = aggregate([data], snapshot, [("nominal", "release", 1)])
    result["candidate_id"] = "test-candidate"
    feedback = BalancingCubeAdapter(snapshot).feedback(result)
    assert feedback["scoring_contract_ref"] == snapshot["scoring_contract_ref"]
    assert feedback["score"] == pytest.approx(-.5)
    rms = next(r for r in feedback["requirement_evaluation"]["cases"][0]["requirement_results"] if r["requirement_ref"]["id"] == "R-RMS")
    assert rms["value"] == pytest.approx(3)
    assert rms["limit"] == 2
    assert rms["deficit"] == pytest.approx(.5)
    assert feedback["requirement_evaluation"]["physical_status"] == "unjudged"
    assert selection_key(result)[0] == 0


def test_new_score_ties_after_pass_and_rejects_missing_or_duplicate_matrix(snapshot):
    a = aggregate([record()], snapshot, [("nominal", "release", 1)])
    b = aggregate([record(.01, .01)], snapshot, [("nominal", "release", 1)])
    assert selection_key(a) == selection_key(b) == (1, 0)
    with pytest.raises(ValueError, match="matrix"):
        aggregate([record(), record()], snapshot, [("nominal", "release", 1)])
    with pytest.raises(ValueError, match="matrix"):
        aggregate([record()], snapshot, [("nominal", "different", 1)])
    missing = record()
    missing["rows"] = []
    result = aggregate([missing], snapshot, [("nominal", "release", 1)])
    assert result["score"] is None
    assert selection_key(result)[0] == -1


def test_feedback_keeps_worst_case_values_without_repeating_every_rule(snapshot):
    a, b = record(.01, .01), record(3)
    b.update(run_id="case-2", seed=2)
    result = aggregate([a, b], snapshot, [("nominal", "release", 1), ("nominal", "release", 2)])
    result["candidate_id"] = "candidate"
    feedback = BalancingCubeAdapter(snapshot).feedback(result)["requirement_evaluation"]
    assert feedback["case_projection"]["total"] == 2
    assert len(feedback["requirement_results"]) == 4
    assert len(feedback["unjudged_requirements"]) == 18
    assert any(c["case_ref"]["run_id"] == "case-2" for c in feedback["cases"])
    assert len(result["requirement_evaluation"]["cases"]) == 2


def test_reset_freezes_wabi_ledger_evaluator_sources(snapshot, monkeypatch):
    adapter = BalancingCubeAdapter(snapshot)
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: b"altered evaluator" if p.name == "cube_scoring.py" else original(p))
    with pytest.raises(ValueError, match="requirement evaluator changed"):
        adapter.reset()


def test_unscorable_candidate_is_not_selected_by_the_loop(snapshot, monkeypatch, tmp_path):
    from environment.mujoco import backend
    from scenario.balancing_cube.loop import run_design_loop
    def early(*args, **kwargs):
        value = record()
        value["rows"] = value["rows"][:401]
        value["summary"].update(status="lost_balance", simulated_duration_s=6.)
        return {**value, "frames": [], "metadata": {"accelerated": False}}
    monkeypatch.setattr(backend, "native_rollout", early)
    result = run_design_loop(snapshot=snapshot, output_dir=tmp_path / "run", llm_client=None, rounds=1)
    assert result["status"] == "inconclusive"
    assert result["best"] is None
    assert json.loads((tmp_path / "run/design_proposals.json").read_text())["selected_candidate"] is None


def test_legacy_frozen_contract_keeps_original_formula():
    source = json.loads((Path(__file__).parents[1] / "fixtures/balancing_cube_snapshot.json").read_text())
    from scenario.balancing_cube.evaluation import screening
    summary = {r["metric"]: r["limit"] for r in source["contract"]["screening"]["criteria"]}
    summary.update(status="completed", simulated_duration_s=6, final_1s_tilt_rms_deg=1., continuous_torque_exceeded_fraction=.05)
    result = aggregate([{**record(), "summary": summary}], source, [("nominal", "release", 1)])
    assert "requirement_evaluation" not in result
    assert result["score"] == pytest.approx(1 - .05 - .2 * .05)


def test_memory_does_not_choose_legacy_positive_score_as_new_contract_best(tmp_path):
    memory = EngineeringMemory(tmp_path / "episodes.jsonl")
    for i, feedback in enumerate([{"score": .99}, {"score": -.2, "scoring_contract_ref": {"id": "new", "revision": "1"}}]):
        memory.record_episode(run_id="run", round_index=i, feedback=feedback, proposal={}, status="evaluated")
    retrieved = memory.retrieve(scoring_contract_ref={"id": "new", "revision": "1"})
    items = retrieved["episodic_memory"]
    best = [r for r in items if "best_measured_score" in r["selection_reasons"]]
    assert len(best) == 1
    assert best[0]["measured_feedback"]["score"] == -.2


def test_event_window_matrix_and_rollout_keep_applied_profile_and_score_to_its_end(snapshot, monkeypatch):
    from environment.mujoco import backend
    from wabi_ledger import cube_scoring
    if not hasattr(cube_scoring, "hold_case_measurements"):
        pytest.skip("The proposed event window requires the Wabi Ledger hold-disturbance change")
    from copy import deepcopy
    from scenario.balancing_cube.design import trial_matrix

    draft = deepcopy(snapshot)
    contract = draft["contract"]
    partition = draft["plan"]["validation"]
    a, b = partition["conditions"]
    for condition in (a, b):
        condition["disturbances"][0]["start_s"] = 3.
    partition["domains"] = partition["domains"][:1]
    partition["seeds"] = partition["seeds"][:1]
    partition["conditions"] = [{"id": "unforced", "disturbances": []}, a, b]
    contract["screening"].update(required_duration_s=3,
        hold_window={"profiles": {c["id"]: c["disturbances"][0] for c in (a, b)},
                     "require_exact_control_tick": True, "require_continuous_target_support": True})
    hold = next(r for r in contract["requirement_scoring"]["rules"] if r["requirement_ref"]["id"] == "R-HOLD")
    hold["limit"] = 3

    trials = trial_matrix(draft["model"], draft, "candidate", "validation")
    assert [trial["case"]["duration_s"] for trial in trials] == [3., 6., 6.]
    assert [trial["case"]["disturbances"][0]["start_s"] for trial in trials[1:]] == [3., 3.]

    def duration_aware_rollout(config, case, _controller):
        period = config["physics"]["control_period_s"]
        rows = [{"time_s": i * period, "tilt_total_deg": 1., "pivot_displacement_mm": 1.,
                 "target_support_active": True}
                for i in range(round(case["duration_s"] / period) + 1)]
        return {"rows": rows, "frames": [], "metadata": {}, "summary": {
            "status": "completed", "simulated_duration_s": rows[-1]["time_s"],
            "peak_tilt_deg": 25., "peak_pivot_displacement_mm": 25.}}

    monkeypatch.setattr(backend, "native_rollout", duration_aware_rollout)
    adapter = BalancingCubeAdapter(draft)
    compiled = adapter.compile({"id": "candidate", "family": "reference", "hypothesis": "exercise the hold-window protocol"})
    result = adapter.rollout(compiled, stage="validation")
    assert result["all_screening_passed"]
    assert [r["disturbances"] for r in result["records"]] == [[], a["disturbances"], b["disturbances"]]
    assert all(r["summary"]["peak_tilt_deg"] == 25 and r["summary"]["peak_pivot_displacement_mm"] == 25
               for r in result["records"])
    assert all(r["hold_measurements"]["peak_tilt_deg"] == 1 and r["hold_measurements"]["peak_pivot_displacement_mm"] == 1
               for r in result["records"])
    assert all(all(rule["passed"] for rule in r["screening"]) for r in result["records"])


def test_native_pulses_start_at_three_seconds_and_run_to_six(snapshot, monkeypatch):
    mujoco = pytest.importorskip("mujoco")
    from environment.mujoco.backend import native_rollout
    from wabi_ledger import cube_scoring
    if not hasattr(cube_scoring, "hold_window"):
        pytest.skip("The disturbance protocol requires the Wabi Ledger hold-disturbance change")

    conditions = snapshot["plan"]["validation"]["conditions"]
    profiles = {c["id"]: {**c["disturbances"][0], "start_s": 3.} for c in conditions}
    contract = {"screening": {"required_duration_s": 3.,
                "hold_window": {"profiles": profiles, "require_exact_control_tick": True}}}
    config = snapshot["reference_model"]
    step = mujoco.mj_step
    applied = []

    def record_torque(model, data):
        cube = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, "cube")
        torque = data.xfrc_applied[cube, 3:]
        if torque.any():
            applied.append((data.time, torque.tolist()))
        step(model, data)

    monkeypatch.setattr(mujoco, "mj_step", record_torque)
    for condition in conditions:
        pulse = profiles[condition["id"]]
        _, end = cube_scoring.hold_window(
            contract, [pulse], control_period_s=config["physics"]["control_period_s"])
        applied.clear()
        case = {**condition, "duration_s": end, "disturbances": [pulse]}
        result = native_rollout(config, case, snapshot["controller"], capture=False)
        assert result["summary"]["status"] == "completed"
        assert all(row["target_support_active"] is True for row in result["rows"][1:])
        assert result["summary"]["simulated_duration_s"] == pytest.approx(6., abs=1e-9)
        physics_step = config["physics"]["timestep_s"]
        expected = [3. + i * physics_step for i in range(round(pulse["duration_s"] / physics_step))]
        assert [time for time, _ in applied] == pytest.approx(expected, abs=1e-9)
        assert all(torque == pulse["torque_world_nm"] for _, torque in applied)
