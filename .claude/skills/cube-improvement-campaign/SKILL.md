---
name: cube-improvement-campaign
description: Run a recursive improvement campaign for the self-balancing Cube. Use when asked to find Wabi Ledger, confirm its version with the user, pull the record into the workspace, set up the Cube simulation, and run a user-specified number of design iterations with a frozen campaign specification.
---

# Cube improvement campaign

This skill runs the Engineering Agents `balancing_cube` design loop for the number of iterations that the user specifies. It uses an exact Wabi Ledger version as the system-model source. It writes the complete simulation specification to the campaign folder before the first simulation, and it does not change that specification after the campaign starts.

Wabi Ledger is the current name of the record core. Its GitHub repository is `hirototamura/wabi_ledger` (formerly `hirototamura/wabi_record`; GitHub redirects the old URL). Older checkouts use the folder names `wabi_record` or `one-piece`, and the Python packages `wabi_record` or `onepiece`. The helper accepts all of these names.

The helper is [scripts/campaign.py](scripts/campaign.py). It uses only the Python standard library. It calls Engineering Agents and Wabi Ledger through the Python interpreter that you select with `--python`. Run it from the Engineering Agents checkout root:

```sh
CAMPAIGN=.claude/skills/cube-improvement-campaign/scripts/campaign.py
```

## Rules

- Do not start a simulation before the user confirms the Wabi Ledger version, the snapshot revision, and the iteration count. Ask for these items in one message.
- Do not change the user's existing Wabi Ledger checkout. Pull the selected version into a separate worktree. The campaign writes its evidence to a copy of the store in the campaign folder.
- Do not edit files in `spec/` after `prepare`. If an input must change, prepare a new campaign in a new folder.
- Physics, thresholds, seeds and requirements come from the SSOT snapshot. Do not override them. Changes to them need an approved Wabi Ledger revision.
- Report numerical evidence only. A selected candidate is not an adopted baseline, and `physical_verified` stays `false`. The user adopts baselines.

## 1. Find Wabi Ledger

Search the workspace that the user names. If the user names no workspace, use the parent folder of this Engineering Agents checkout.

```sh
python "$CAMPAIGN" find-ledger /path/to/workspace
```

The command lists Git checkouts that contain `projects/balancing-cube/store`, with their commit, branch, remote and tracked changes. If it finds more than one checkout, ask the user which checkout to use. If it finds none, ask the user for the path or for permission to clone `https://github.com/hirototamura/wabi_ledger` into the workspace as `wabi_ledger`. An existing checkout whose `origin` still names `wabi_record` works through the GitHub redirect; offer to update it with `git remote set-url origin https://github.com/hirototamura/wabi_ledger`.

## 2. Confirm the version with the user

```sh
python "$CAMPAIGN" versions /path/to/wabi-ledger-checkout
```

The command fetches tags from `origin` (use `--no-fetch` offline). It lists recent tags, remote branch heads, the checked-out commit, and the `cube.simulation.snapshot` revisions in the checked-out store. Show the user a short table and ask for these items in one message:

1. The Wabi Ledger version: a tag, a branch head, or a commit. Recommend the latest release tag or `origin/main` and state the commit SHA.
2. The snapshot revision. The default of Engineering Agents is in `src/scenario/balancing_cube/scenario.yaml` (`ssot.snapshot_revision`). Use only a revision that exists at the selected version; run `versions` again on the new worktree after step 3 to check.
3. The number of iterations. One iteration is one EN/PI/R/E design round.
4. The backend (`mujoco_cpu` by default, `mjx_gpu` only in a prepared GPU environment), and the LLM provider and model if they differ from the scenario default.
5. Optional per-segment budgets: candidates (at most 80) and wall time (at most 7200 s).

Wait for the answer. Record the user's words in the campaign purpose (`--purpose`).

## 3. Pull the record into the workspace

Create a detached worktree at the confirmed version beside the existing checkout. This keeps the user's checkout unchanged:

```sh
git -C /path/to/wabi-ledger-checkout fetch --tags origin
git -C /path/to/wabi-ledger-checkout worktree add --detach \
  /path/to/workspace/wabi_ledger-<version> <version>
```

If the folder exists, use a new name. Then prepare a dedicated Python environment so that the campaign imports the confirmed record package and not another installation:

```sh
python3 -m venv /path/to/workspace/.venv-cube-campaign
/path/to/workspace/.venv-cube-campaign/bin/python -m pip install -e '.[mujoco]' \
  -e /path/to/workspace/wabi_ledger-<version>
```

Add the `gpu` extra for `mjx_gpu`. `prepare` stops if the imported record package is not inside the confirmed worktree.

Git holds the record metadata only. Evidence objects are excluded from Git, and the store integrity check fails while any referenced object is missing. `prepare` restores objects into the campaign copy of the store from these sources:

- `--object-source PATH`: another local store that already holds the objects, normally `projects/balancing-cube/store` of the user's existing checkout. Objects are copied only when their SHA-256 matches. Repeat the option for more stores.
- `--fetch-release-evidence`: download the evidence packs that the project manifests (`projects/balancing-cube/*manifest*.json`) name, with their SHA-256 checks.

The published packs do not hold every object of later runs. If `prepare` reports missing objects, ask the user where the store with those objects is. Do not remove records to pass the check.

## 4. Set up the simulation and write the campaign specification

Use the `balancing_cube` scenario of this checkout. Record the `balancing-cube-simulation` checkout with `--simulation` when it is in the workspace. Check that the LLM service is reachable before a long campaign (see `docs/en/users/guides/llm.md`).

Use a new campaign folder. The default location is `experiments/balancing_cube/results/campaigns/<campaign-id>`, which Git ignores.

```sh
python "$CAMPAIGN" prepare \
  --campaign-dir experiments/balancing_cube/results/campaigns/<campaign-id> \
  --ledger /path/to/workspace/wabi_ledger-<version> --ledger-ref <version> \
  --snapshot-revision <revision> --iterations <N> \
  --python /path/to/workspace/.venv-cube-campaign/bin/python \
  --simulation /path/to/workspace/balancing-cube-simulation \
  --object-source /path/to/wabi-ledger-checkout/projects/balancing-cube/store \
  --purpose "<the user's goal and confirmation, in their words>"
```

Add `--backend`, `--llm-provider`, `--llm-model`, `--max-candidates`, `--max-wall-s`, `--stagnation-rounds` or `--no-memory` only when the user asked for them. `prepare` does these steps and removes the folder again if a step fails:

1. Checks that the worktree HEAD is the confirmed version and that no repository has tracked changes (`--allow-dirty` records them instead; use it only with the user's approval).
2. Copies the store to `ssot-store/` and restores evidence objects.
3. Loads the snapshot through the Engineering Agents record bridge. This runs the store integrity check, and it checks the simulator import.
4. Splits the iterations into segments of at most 20 rounds, because one Engineering Agents run accepts at most 20 rounds. Each later segment seeds agent memory with all earlier segment runs. Each segment evaluates the frozen reference design first.
5. Writes the override file of each segment, and runs the Engineering Agents CLI dry run with `--write-spec` for each segment.
6. Writes `spec/campaign-spec.json` (authoritative), `spec/campaign-spec.md`, and `spec/SHA256SUMS`.

By default each segment's stagnation limit equals its round count, so a segment stops early only on a budget or a failure. Show the user the `campaign-spec.md` summary before the run.

## 5. Run the iterations

```sh
python "$CAMPAIGN" run experiments/balancing_cube/results/campaigns/<campaign-id>
```

Before each segment, `run` checks `spec/SHA256SUMS` and the pinned commits. It stops on any change. It runs the segments in order, writes `logs/<segment>.log` and `campaign-log.jsonl`, and stops when a segment fails or is inconclusive, unless the specification allows inconclusive segments. A long campaign can run in the background. To continue after an interruption, run the same command again: it skips segments that have `summary.json`, and it stops at a partial run folder, which needs a decision from the user because runs are immutable.

Use `python "$CAMPAIGN" status <campaign-dir>` for progress.

## 6. Report

`run` writes `results/campaign-result.json`. Report to the user:

- The confirmed Wabi Ledger version and commit, the snapshot revision, and the campaign folder.
- Iterations requested and completed, and the stop reason of each segment.
- The selected candidate and `selection_status` of each segment, with the path to its `design_proposals.json`. Compare segments only with the scenario's recorded metrics; see `docs/en/users/scenarios/balancing_cube/results.md`.
- Halts, missing evidence, and deviations, with their log paths.
- That the evidence is numerical simulation evidence, and that a human must review and adopt any baseline.

The campaign evidence is in `ssot-store/` of the campaign folder, not in the Wabi Ledger checkout. Import it into the Wabi Ledger repository only when the user asks, through that repository's own procedure.
