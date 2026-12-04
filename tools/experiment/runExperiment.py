"""Run an experiment campaign under docs/ExperimentContract.md and write results/<experiment-id>/.

Example, the smoke runs: python -m tools.experiment.runExperiment --experiment-id smoke-1 --instances ibm32 bcspwr01 bcsstk01 --repetitions 1 --time-limit 10
Run it from the repository root. Each attempt runs in a fresh worker process, one at a time. An existing results/<experiment-id>/ is continued: every (instance, method, repetition) that already has a record is skipped, except a run that --rerun names.
Rerun a disturbed attempt as the next attempt number, keeping its record: add --rerun ash85-ilp_gurobi-r3-a1 --rerun-reason "laptop slept; no network for the license" to the experiment's own arguments.
"""

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from scripts.shared.graphInput import ManifestInstance, loadManifestInstance, readManifest
from scripts.shared.labeling import checkLabeling, commonLowerBound
from tools.experiment.environment import backendInventory, describeEnvironment, gitRevision
from tools.experiment.methods import METHOD_IDS, PAIRWISE_AMO_SAT_METHOD_IDS, REPOSITORY_ROOT, REQUIRED_METHOD_IDS
from tools.experiment.worker import attemptPaths, findPeakRssKiB, writeJsonAtomically

SCHEMA_VERSION: int = 1
DEFAULT_MANIFEST: Path = REPOSITORY_ROOT / "data" / "HarwellBoeing" / "Manifest.json"
SAT_SKIPPED_INSTANCES: dict[str, str] = {
    name: "the pairwise at-most-one clauses of the SAT order encoding need more memory than the 15 GiB laptop has; see the Experiment Conditions section of docs/ExperimentContract.md"
    for name in ["dwt_310", "bcspwr05", "west0479", "bcsstk20", "pores_3", "can_838", "sherman1"]
}
POLL_INTERVAL_SECONDS: float = 0.05
MEMORY_SAMPLE_EVERY_POLLS: int = 10
# Used when the variable is not exported, so a forgotten export cannot drop a method from the campaign. `docplex config --upgrade` puts cpoptimizer next to the venv's python; the group keeps the Gurobi license in the course workspace that holds this repository.
DEFAULT_CPO_EXECUTABLE: Path = Path(sys.executable).parent / "cpoptimizer"
DEFAULT_GUROBI_LICENSE_FILE: Path = REPOSITORY_ROOT.parent / "Exercises" / "gurobi.lic"


def sampleGroupPeakRssKiB(processGroup: int) -> int:
    """The largest VmHWM among the processes of a process group that still have a memory map."""
    peakKiB: int = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # The command name in field 2 may contain spaces, so fields are counted after its closing parenthesis: state, parent pid, process group.
            fields: list[str] = (entry / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if int(fields[2]) != processGroup:
                continue
            # A process of the group can start exiting at any moment, and from then on it has no VmHWM; it holds no memory, so it adds nothing. A check of its state before this read cannot exclude it: on 2026-11-14 the campaign crashed twice on such a process, the second time after a state check.
            processPeakKiB: int | None = findPeakRssKiB(entry.name)
            if processPeakKiB is not None:
                peakKiB = max(peakKiB, processPeakKiB)
        except (FileNotFoundError, ProcessLookupError):
            # The process ended between the listing, open, and read.
            continue
    return peakKiB


def runAttempt(experimentDir: Path, spec: dict, killAfterSeconds: float) -> tuple[int, float, bool, float]:
    """Run one worker; kill its whole process group after killAfterSeconds. Returns (exit code, sampled peak RSS in MiB, killed, kill time on time.monotonic).

    The sampled peak covers the live processes of the group every MEMORY_SAMPLE_EVERY_POLLS polls, so it can miss the last half second and short-lived children. It is used only when the worker reports no peak of its own.
    """
    paths: dict[str, Path] = attemptPaths(experimentDir, spec["runId"])
    writeJsonAtomically(paths["spec"], spec)
    with open(paths["log"], "w", encoding="utf-8") as logStream:
        # A new session makes the worker a process-group leader, so one kill also ends the cpoptimizer program and the SAT search child.
        worker = subprocess.Popen(
            [sys.executable, "-m", "tools.experiment.worker", str(paths["spec"])], cwd=REPOSITORY_ROOT, stdout=logStream, stderr=subprocess.STDOUT, start_new_session=True
        )
        killAt: float = time.monotonic() + killAfterSeconds
        killed: bool = False
        killTime: float = 0.0
        sampledPeakKiB: int = 0
        polls: int = 0
        while True:
            if time.monotonic() >= killAt:
                sampledPeakKiB = max(sampledPeakKiB, sampleGroupPeakRssKiB(worker.pid))
                os.killpg(worker.pid, signal.SIGKILL)
                killed, killTime = True, time.monotonic()
                worker.wait()
                break
            if worker.poll() is not None:
                break
            if polls % MEMORY_SAMPLE_EVERY_POLLS == 0:
                sampledPeakKiB = max(sampledPeakKiB, sampleGroupPeakRssKiB(worker.pid))
            polls += 1
            time.sleep(POLL_INTERVAL_SECONDS)
        try:
            # Ends descendants that outlived a worker that exited by itself.
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return worker.returncode, sampledPeakKiB / 1024, killed, killTime


def buildRecord(experimentDir: Path, spec: dict, graph: tuple[int, list], exitCode: int, sampledPeakRssMiB: float, killed: bool, killTime: float) -> dict:
    paths: dict[str, Path] = attemptPaths(experimentDir, spec["runId"])
    numVertices, edges = graph
    result: dict = json.loads(paths["result"].read_text(encoding="utf-8")) if paths["result"].is_file() else {}
    progress: dict = json.loads(paths["progress"].read_text(encoding="utf-8")) if paths["progress"].is_file() else {}
    record: dict = {
        "schema_version": SCHEMA_VERSION, "experiment_id": spec["experimentId"], "run_id": spec["runId"], "attempt": spec["attempt"],
        "instance": spec["instance"], "input_sha256": spec["graphSha256"], "n": numVertices, "m": len(edges),
        "method": spec["method"], "backend": result.get("backend"), "backend_version": result.get("backendVersion"), "git_commit": spec["gitCommit"],
        "repetition": spec["repetition"], "requested_seed": spec["seed"], "effective_seed": result.get("effectiveSeed"), "threads": result.get("threads"),
        "time_limit_seconds": spec["timeLimitSeconds"], "termination_reason": result.get("terminationReason"), "status": result.get("status"),
        "bandwidth": result.get("bandwidth"), "lower_bound": result.get("lowerBound"), "initial_upper_bound": result.get("initialUpperBound"), "incumbent_origin": result.get("incumbentOrigin"),
        "elapsed_seconds": result.get("elapsedSeconds"), "construction_seconds": result.get("constructionSeconds"), "search_seconds": result.get("searchSeconds"), "validation_seconds": None,
        "peak_rss_mib": round(result.get("peakRssMiB", sampledPeakRssMiB), 1), "peak_rss_scope": "worker" if "peakRssMiB" in result else "sampled",
        "variables": result.get("variables"), "constraints": result.get("constraints"), "clauses": result.get("clauses"),
        "labeling_file": None, "trace_file": paths["trace"].relative_to(experimentDir).as_posix() if paths["trace"].is_file() else None,
        "log_file": paths["log"].relative_to(experimentDir).as_posix(), "error": result.get("error"),
        "deadline_overshoot_seconds": result.get("deadlineOvershootSeconds"), "native_status": result.get("nativeStatus"),
        "hint_submitted": result.get("hintSubmitted"), "hint_accepted": result.get("hintAccepted"), "worker_exit_code": exitCode,
        "rerun_of": spec["rerunOf"], "rerun_reason": spec["rerunReason"],
    }
    if paths["solverLog"].is_file():
        record["solver_log_file"] = paths["solverLog"].relative_to(experimentDir).as_posix()

    if killed:
        # The worker missed its own deadline by the whole grace period. Its saved incumbent still counts; the kill proves nothing about the bound.
        record["termination_reason"] = "runner_kill"
        record["lower_bound"] = commonLowerBound(edges)
        record["incumbent_origin"] = progress.get("incumbentOrigin")
        if progress.get("solveCalledAtMonotonic") is not None:
            record["elapsed_seconds"] = killTime - progress["solveCalledAtMonotonic"]
            record["deadline_overshoot_seconds"] = max(0.0, record["elapsed_seconds"] - spec["timeLimitSeconds"])
    elif not result:
        record.update(status="ERROR", termination_reason="crash", error=f"worker exited with code {record['worker_exit_code']} and wrote no result; -9 can be the OS out-of-memory killer. See {record['log_file']}.")
        return record
    elif "error" in result:
        record.update(status="ERROR", termination_reason="error")
        return record

    if not paths["labeling"].is_file():
        record.update(status="UNKNOWN", bandwidth=None)
        return record
    validationStart: float = time.perf_counter()
    try:
        checkedBandwidth: int = checkLabeling(numVertices, edges, json.loads(paths["labeling"].read_text(encoding="utf-8")))
    except ValueError as error:
        record.update(status="ERROR", error=f"saved labeling failed the shared checker: {error!r}")
        return record
    record["validation_seconds"] = time.perf_counter() - validationStart
    record["labeling_file"] = paths["labeling"].relative_to(experimentDir).as_posix()
    if killed:
        record["bandwidth"] = checkedBandwidth
        record["status"] = "OPTIMAL" if checkedBandwidth == record["lower_bound"] else "FEASIBLE"
    elif checkedBandwidth != record["bandwidth"]:
        record.update(status="ERROR", error=f"method claims bandwidth {record['bandwidth']}, but its saved labeling checks to {checkedBandwidth}")
    return record


def parseArguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--experiment-id", required=True, help="results/<experiment-id>/ receives the artifacts")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--instances", nargs="+", help="instance names; default: every manifest instance, in manifest order")
    parser.add_argument("--methods", nargs="+", choices=METHOD_IDS, default=REQUIRED_METHOD_IDS, help="method order of repetition 1; the default is the required methods")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--time-limit", type=float, default=300.0, help="seconds of model construction plus search per attempt")
    parser.add_argument("--grace", type=float, default=60.0, help="seconds after the time limit before the runner kills a worker; covers process startup, imports and license checks, which the budget excludes")
    parser.add_argument("--results-dir", type=Path, default=REPOSITORY_ROOT / "results")
    parser.add_argument("--allow-tracked-changes", action="store_true", help="run although tracked files differ from the commit; the results then match no commit")
    parser.add_argument("--rerun", nargs="+", default=[], metavar="RUN_ID", help="run_id of a recorded attempt that a disturbance made invalid; it runs again as the next attempt, and its record stays")
    parser.add_argument("--rerun-reason", help="why the --rerun attempts are invalid; stored in rerun_reason of each new record")
    arguments: argparse.Namespace = parser.parse_args()
    if bool(arguments.rerun) != bool(arguments.rerun_reason):
        parser.error("--rerun and --rerun-reason go together")
    return arguments


def main() -> None:
    arguments: argparse.Namespace = parseArguments()
    experimentDir: Path = arguments.results_dir / arguments.experiment_id
    gitCommit, trackedChanges = gitRevision(REPOSITORY_ROOT)
    if trackedChanges and not arguments.allow_tracked_changes:
        sys.exit("tracked files differ from the commit; commit them, or pass --allow-tracked-changes for a run that is not part of the comparison")
    if "GRB_LICENSE_FILE" not in os.environ and DEFAULT_GUROBI_LICENSE_FILE.is_file():
        # Set before the backend probe; the workers inherit it.
        os.environ["GRB_LICENSE_FILE"] = str(DEFAULT_GUROBI_LICENSE_FILE)
    cpoExecutable: str | None = os.environ.get("CPO_EXECUTABLE", str(DEFAULT_CPO_EXECUTABLE) if DEFAULT_CPO_EXECUTABLE.is_file() else None)
    manifest: list[ManifestInstance] = readManifest(arguments.manifest)
    if arguments.instances:
        unknown: set[str] = set(arguments.instances) - {instance.name for instance in manifest}
        if unknown:
            sys.exit(f"instances not in {arguments.manifest}: {sorted(unknown)}")
        manifest = [instance for instance in manifest if instance.name in arguments.instances]

    if experimentDir.exists():
        config: dict = json.loads((experimentDir / "Config.json").read_text(encoding="utf-8"))
        # HEAD may have moved since the experiment started; each record keeps the commit it ran at in git_commit. A continued run must keep the conditions its earlier records ran under, so a mistyped argument cannot mix two configurations in one Runs.jsonl.
        requested: dict = {
            "dataset_manifest_sha256": hashlib.sha256(arguments.manifest.read_bytes()).hexdigest(), "instances": [instance.name for instance in manifest],
            "method_order": arguments.methods, "repetitions": arguments.repetitions, "time_limit_seconds": arguments.time_limit, "kill_grace_seconds": arguments.grace,
        }
        differing: list[str] = [key for key, value in requested.items() if config[key] != value]
        if differing:
            sys.exit(f"{experimentDir} ran with different settings {', '.join(f'{key}={config[key]!r}' for key in differing)}; repeat its arguments, or choose a new --experiment-id")
        inventory: dict[str, dict] = config["backend_inventory"]
    else:
        (experimentDir / "Solutions").mkdir(parents=True)
        (experimentDir / "Logs").mkdir()
        shutil.copyfile(arguments.manifest, experimentDir / "DatasetManifest.json")
        writeJsonAtomically(experimentDir / "Environment.json", describeEnvironment(REPOSITORY_ROOT, cpoExecutable))
        inventory = backendInventory(arguments.methods, cpoExecutable)
        writeJsonAtomically(experimentDir / "Config.json", {
            "experiment_id": arguments.experiment_id, "created_at_utc": datetime.now(timezone.utc).isoformat(), "git_commit": gitCommit,
            "dataset_manifest_sha256": hashlib.sha256(arguments.manifest.read_bytes()).hexdigest(),
            "instances": [instance.name for instance in manifest], "method_order": arguments.methods, "method_order_rule": "repetition r runs method_order rotated left by r - 1",
            "repetitions": arguments.repetitions, "seeds": {str(r): r - 1 for r in range(1, arguments.repetitions + 1)},
            "time_limit_seconds": arguments.time_limit, "kill_grace_seconds": arguments.grace, "threads": 1,
            "backend_inventory": inventory,
            "sat_skipped_instances": {name: reason for name, reason in SAT_SKIPPED_INSTANCES.items() if name in {instance.name for instance in manifest}},
        })
    for method, entry in inventory.items():
        if entry["availability"] != "AVAILABLE":
            print(f"UNAVAILABLE {method}: {entry['reason']}", flush=True)

    runsFile: Path = experimentDir / "Runs.jsonl"
    earlier: list[dict] = [json.loads(line) for line in runsFile.read_text(encoding="utf-8").splitlines()] if runsFile.is_file() else []
    # (instance, method, repetition) -> the run_id to repeat. A run already repeated is not due again, so continuing an interrupted rerun runs each one once.
    rerunDue: dict[tuple[str, str, int], str] = {}
    for runId in arguments.rerun:
        target: list[dict] = [r for r in earlier if r["run_id"] == runId]
        if not target:
            sys.exit(f"--rerun {runId}: no such record in {runsFile}")
        key: tuple[str, str, int] = (target[0]["instance"], target[0]["method"], target[0]["repetition"])
        if key in rerunDue:
            sys.exit(f"--rerun names {rerunDue[key]} and {runId}, two attempts of one run")
        if not any(r.get("rerun_of") == runId for r in earlier):
            rerunDue[key] = runId
    for instance in manifest:
        graph: tuple[int, list] = loadManifestInstance(instance)
        for repetition in range(1, arguments.repetitions + 1):
            shift: int = (repetition - 1) % len(arguments.methods)
            for method in arguments.methods[shift:] + arguments.methods[:shift]:
                if inventory[method]["availability"] != "AVAILABLE":
                    continue
                if method in PAIRWISE_AMO_SAT_METHOD_IDS and instance.name in SAT_SKIPPED_INSTANCES:
                    continue
                sameRun: list[dict] = [r for r in earlier if (r["instance"], r["method"], r["repetition"]) == (instance.name, method, repetition)]
                rerunOf: str | None = rerunDue.get((instance.name, method, repetition))
                if sameRun and rerunOf is None:
                    continue
                attempt: int = max((r["attempt"] for r in sameRun), default=0) + 1
                spec: dict = {
                    "experimentId": arguments.experiment_id, "experimentDir": str(experimentDir.resolve()), "runId": f"{instance.name}-{method}-r{repetition}-a{attempt}", "attempt": attempt,
                    "rerunOf": rerunOf, "rerunReason": arguments.rerun_reason if rerunOf else None,
                    "instance": instance.name, "graphPath": str(instance.graphPath), "graphSha256": instance.graphSha256, "numVertices": instance.numVertices, "numEdges": instance.numEdges,
                    "method": method, "repetition": repetition, "seed": repetition - 1, "timeLimitSeconds": arguments.time_limit, "cpoExecutable": cpoExecutable, "gitCommit": gitCommit,
                }
                exitCode, sampledPeakRssMiB, killed, killTime = runAttempt(experimentDir, spec, arguments.time_limit + arguments.grace)
                record: dict = buildRecord(experimentDir, spec, graph, exitCode, sampledPeakRssMiB, killed, killTime)
                with open(runsFile, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                print(f"{record['run_id']}: {record['status']} bandwidth={record['bandwidth']} lb={record['lower_bound']} elapsed={record['elapsed_seconds']} rss={record['peak_rss_mib']}MiB {record['termination_reason']}", flush=True)


if __name__ == "__main__":
    main()