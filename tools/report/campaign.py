"""Load the checked campaign records in results/<experiment-id>/ that the report's tables and charts are built from."""

import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from scripts.shared.graphInput import ManifestInstance, loadManifestInstance, readManifest
from scripts.shared.labeling import checkLabeling
from tools.experiment.methods import PAIRWISE_AMO_SAT_METHOD_IDS

REPOSITORY_ROOT: Path = Path(__file__).resolve().parents[2]
RESULTS_DIR: Path = REPOSITORY_ROOT / "results"
OUTPUT_DIR: Path = REPOSITORY_ROOT / "report" / "generated"
MANIFEST: Path = REPOSITORY_ROOT / "data" / "HarwellBoeing" / "Manifest.json"


@dataclass(frozen=True)
class Family:
    key: str
    title: str
    methods: list[str]


FAMILIES: list[Family] = [
    Family("sat", "SAT", ["sat_order_repeated", "sat_order_incremental", "sat_order_binary_repeated", "sat_order_binary_incremental"]),
    Family("cp", "CP", ["cp_ortools", "cp_cpo"]),
    Family("ilp", "ILP", ["ilp_cplex", "ilp_gurobi"]),
]
METHODS: list[str] = [method for family in FAMILIES for method in family.methods]
METHOD_LABELS: dict[str, str] = {
    "sat_order_repeated": "SAT Order (Rep.)", "sat_order_incremental": "SAT Order (Inc.)",
    "sat_order_binary_repeated": "SAT Order-Binary (Rep.)", "sat_order_binary_incremental": "SAT Order-Binary (Inc.)",
    "cp_ortools": "CP OR-Tools", "cp_cpo": "CP Optimizer",
    "ilp_cplex": "ILP CPLEX", "ilp_gurobi": "ILP Gurobi",
}
# Statuses the tables can show. ERROR and UNKNOWN have no column, so a record with either stops the build instead of disappearing from the counts.
SHOWN_STATUSES: frozenset[str] = frozenset({"OPTIMAL", "FEASIBLE"})
# The tables put records of separate experiments side by side (including dataset-expansion campaigns that run only new instances), so the experiments must share the execution conditions held fixed; each record's input_sha256 is verified individually against the manifest.
SHARED_CONFIG_KEYS: list[str] = ["repetitions", "seeds", "time_limit_seconds", "threads"]


@dataclass(frozen=True)
class Campaign:
    experimentIds: list[str]
    config: dict
    records: list[dict]
    cells: dict[tuple[str, str], list[dict]]
    vertices: dict[str, int]
    bestBandwidth: dict[str, int]
    provedOptimal: dict[str, bool]

    @property
    def commonInstances(self) -> list[str]:
        """The instances that every method runs: all but those the pairwise at-most-one SAT methods skip."""
        return [instance for instance in self.config["instances"] if instance not in self.config["sat_skipped_instances"]]

    @property
    def satSkippedInstances(self) -> list[str]:
        return [instance for instance in self.config["instances"] if instance in self.config["sat_skipped_instances"]]

    def runs(self, instance: str, method: str) -> list[dict]:
        """The valid runs of one cell; empty when the method skips the instance."""
        return self.cells.get((instance, method), [])


def integerBound(value: float) -> int:
    """A proved lower bound; CP-SAT reports it as a float, which must still be integral."""
    if not float(value).is_integer():
        sys.exit(f"lower bound {value} is not an integer")
    return int(value)


def loadExperimentRecords(experimentId: str, graphs: dict[str, tuple[int, list]], manifest: dict[str, ManifestInstance]) -> tuple[dict, list[dict]]:
    """Load one experiment's valid records: a record that a rerun replaced is dropped, and every kept record is checked again."""
    experimentDir: Path = RESULTS_DIR / experimentId
    config: dict = json.loads((experimentDir / "Config.json").read_text(encoding="utf-8"))
    allRecords: list[dict] = [json.loads(line) for line in (experimentDir / "Runs.jsonl").read_text(encoding="utf-8").splitlines()]
    superseded: set[str] = {record["rerun_of"] for record in allRecords if record.get("rerun_of")}
    records: list[dict] = [record for record in allRecords if record["run_id"] not in superseded]

    expectedCells: set[tuple[str, str]] = {
        (instance, method) for instance in config["instances"] for method in config["method_order"]
        if not (method in PAIRWISE_AMO_SAT_METHOD_IDS and instance in config["sat_skipped_instances"])
    }
    repetitions: dict[tuple[str, str], list[int]] = defaultdict(list)
    for record in records:
        repetitions[(record["instance"], record["method"])].append(record["repetition"])
    expectedRepetitions: list[int] = list(range(1, config["repetitions"] + 1))
    for cell in sorted(expectedCells | set(repetitions)):
        if sorted(repetitions.get(cell, [])) != expectedRepetitions:
            sys.exit(f"{experimentId}: {cell} has repetitions {sorted(repetitions.get(cell, []))}, expected {expectedRepetitions}")

    for record in records:
        if record["status"] not in SHOWN_STATUSES:
            sys.exit(f"{experimentId}: {record['run_id']} has status {record['status']}, which the tables have no column for")
        if record["input_sha256"] != manifest[record["instance"]].graphSha256:
            sys.exit(f"{experimentId}: {record['run_id']} ran on input {record['input_sha256']}, not the manifest's graph")
        numVertices, edges = graphs[record["instance"]]
        labeling: list[int] = json.loads((experimentDir / record["labeling_file"]).read_text(encoding="utf-8"))
        bandwidth: int = checkLabeling(numVertices, edges, labeling)
        if bandwidth != record["bandwidth"]:
            sys.exit(f"{experimentId}: {record['run_id']} claims bandwidth {record['bandwidth']}, its labeling has {bandwidth}")
    return config, records


def loadCampaign(experimentIds: list[str]) -> Campaign:
    """Load and cross-check the experiments that together hold the campaign; any gap or contradiction stops the program."""
    manifest: dict[str, ManifestInstance] = {instance.name: instance for instance in readManifest(MANIFEST)}
    graphs: dict[str, tuple[int, list]] = {name: loadManifestInstance(instance) for name, instance in manifest.items()}
    loaded: list[tuple[dict, list[dict]]] = [loadExperimentRecords(experimentId, graphs, manifest) for experimentId in experimentIds]
    for key in SHARED_CONFIG_KEYS:
        values: list[str] = [json.dumps(config[key], sort_keys=True) for config, _ in loaded]
        if len(set(values)) > 1:
            sys.exit(f"the experiments differ in {key}: {values}")

    mergedInstancesSet: set[str] = {instance for config, _ in loaded for instance in config["instances"]}
    mergedInstances: list[str] = [name for name in manifest if name in mergedInstancesSet]
    mergedSkipped: dict[str, str] = {}
    for config, _ in loaded:
        for name, reason in config["sat_skipped_instances"].items():
            mergedSkipped.setdefault(name, reason)
    for config, _ in loaded:
        # Every experiment that includes an instance must agree on whether pairwise-AMO SAT skips it.
        expectedHere: set[str] = set(config["instances"]) & set(mergedSkipped)
        actualHere: set[str] = set(config["sat_skipped_instances"])
        if actualHere != expectedHere:
            sys.exit(f"{config['experiment_id']}: sat_skipped_instances {sorted(actualHere)} disagrees with merged {sorted(expectedHere)}")

    records: list[dict] = [record for _, experimentRecords in loaded for record in experimentRecords]
    cells: dict[tuple[str, str], list[dict]] = defaultdict(list)
    seenCellExperiments: dict[tuple[str, str], str] = {}
    for config, experimentRecords in loaded:
        for record in experimentRecords:
            cell: tuple[str, str] = (record["instance"], record["method"])
            previous: str | None = seenCellExperiments.get(cell)
            if previous is not None and previous != config["experiment_id"]:
                sys.exit(f"cell {cell} appears in both {previous} and {config['experiment_id']}")
            seenCellExperiments[cell] = config["experiment_id"]
            cells[cell].append(record)
    missing: list[str] = [method for method in METHODS if not any(record["method"] == method for record in records)]
    if missing:
        sys.exit(f"no experiment holds the methods {missing}")
    expectedMergedCells: set[tuple[str, str]] = {
        (instance, method) for instance in mergedInstances for method in METHODS
        if not (method in PAIRWISE_AMO_SAT_METHOD_IDS and instance in mergedSkipped)
    }
    missingCells: list[tuple[str, str]] = sorted(expectedMergedCells - set(cells))
    if missingCells:
        sys.exit(f"merged campaign is missing cells: {missingCells[:10]}")

    mergedConfig: dict = dict(loaded[0][0])
    mergedConfig["instances"] = mergedInstances
    mergedConfig["sat_skipped_instances"] = mergedSkipped

    bestBandwidth: dict[str, int] = {}
    provedOptimal: dict[str, bool] = {}
    for instance in mergedInstances:
        instanceRecords: list[dict] = [record for record in records if record["instance"] == instance]
        optima: set[int] = {record["bandwidth"] for record in instanceRecords if record["status"] == "OPTIMAL"}
        best: int = min(record["bandwidth"] for record in instanceRecords)
        bestBound: int = max(integerBound(record["lower_bound"]) for record in instanceRecords)
        # Every proved optimum of an instance is the same value, and no proved lower bound exceeds a checked bandwidth.
        if len(optima) > 1 or bestBound > best or (optima and optima != {best}):
            sys.exit(f"{instance}: proved optima {sorted(optima)}, best bandwidth {best}, best lower bound {bestBound} contradict each other")
        bestBandwidth[instance] = best
        provedOptimal[instance] = bool(optima)
    return Campaign(experimentIds, mergedConfig, records, dict(cells), {name: graphs[name][0] for name in graphs}, bestBandwidth, provedOptimal)