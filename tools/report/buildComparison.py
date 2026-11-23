"""Write the report's result tables, report/generated/<family>_results.tex, from checked campaign records in results/<experiment-id>/.

Run from the repository root: python -m tools.report.buildComparison --experiments cp-2026-11-22 ilp-2026-11-14 sat-2026-11-23
"""

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from scripts.shared.graphInput import ManifestInstance, loadManifestInstance, readManifest
from scripts.shared.labeling import checkLabeling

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
    Family("sat", "SAT", ["sat_order_repeated", "sat_order_incremental"]),
    Family("cp", "CP", ["cp_ortools", "cp_cpo"]),
    Family("ilp", "ILP", ["ilp_cplex", "ilp_gurobi"]),
]
METHOD_LABELS: dict[str, str] = {
    "sat_order_repeated": "Repeated", "sat_order_incremental": "Incremental",
    "cp_ortools": "OR-Tools", "cp_cpo": "CP Optimizer",
    "ilp_cplex": "CPLEX", "ilp_gurobi": "Gurobi",
}
# Statuses the tables can show. ERROR and UNKNOWN have no column, so a record with either stops the build instead of disappearing from the counts.
SHOWN_STATUSES: frozenset[str] = frozenset({"OPTIMAL", "FEASIBLE"})


@dataclass(frozen=True)
class Experiment:
    config: dict
    records: list[dict]


def loadExperiment(experimentId: str, graphs: dict[str, tuple[int, list]], manifest: dict[str, ManifestInstance]) -> Experiment:
    """Load one experiment's valid records: a record that a rerun replaced is dropped, and every kept record is checked again."""
    experimentDir: Path = RESULTS_DIR / experimentId
    config: dict = json.loads((experimentDir / "Config.json").read_text(encoding="utf-8"))
    allRecords: list[dict] = [json.loads(line) for line in (experimentDir / "Runs.jsonl").read_text(encoding="utf-8").splitlines()]
    superseded: set[str] = {record["rerun_of"] for record in allRecords if record.get("rerun_of")}
    records: list[dict] = [record for record in allRecords if record["run_id"] not in superseded]

    expectedCells: set[tuple[str, str]] = {
        (instance, method) for instance in config["instances"] for method in config["method_order"]
        if not (method.startswith("sat_") and instance in config["sat_skipped_instances"])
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
    return Experiment(config, records)


def integerBound(value: float) -> int:
    """A proved lower bound; CP-SAT reports it as a float, which must still be integral."""
    if not float(value).is_integer():
        sys.exit(f"lower bound {value} is not an integer")
    return int(value)


def checkAgreement(records: list[dict]) -> None:
    """Every proved optimum of an instance is the same value, and no proved lower bound exceeds a checked bandwidth."""
    byInstance: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        byInstance[record["instance"]].append(record)
    for instance, instanceRecords in byInstance.items():
        optima: set[int] = {record["bandwidth"] for record in instanceRecords if record["status"] == "OPTIMAL"}
        bestBandwidth: int = min(record["bandwidth"] for record in instanceRecords)
        bestBound: int = max(integerBound(record["lower_bound"]) for record in instanceRecords)
        if len(optima) > 1 or bestBound > bestBandwidth:
            sys.exit(f"{instance}: proved optima {sorted(optima)}, best bandwidth {bestBandwidth}, best lower bound {bestBound} contradict each other")


def medianWithRange(values: list[float], digits: int) -> str:
    low, middle, high = (f"{value:.{digits}f}" for value in (min(values), statistics.median(values), max(values)))
    if low == high:
        return middle
    return f"{middle} [{low}--{high}]"


def familyTable(family: Family, instances: list[str], skipped: dict[str, str], cells: dict[tuple[str, str], list[dict]], timeLimit: float) -> str:
    rows: list[str] = []
    for instance in instances:
        for index, method in enumerate(family.methods):
            name: str = instance if index == 0 else ""
            if family.key == "sat" and instance in skipped:
                rows.append(f"{name} & {METHOD_LABELS[method]} & \\multicolumn{{5}}{{l}}{{skipped: the encoding needs more memory than the machine has}} \\\\")
                continue
            runs: list[dict] = cells[(instance, method)]
            optimal: int = sum(record["status"] == "OPTIMAL" for record in runs)
            bandwidth: str = medianWithRange([record["bandwidth"] for record in runs], 0)
            bound: int = max(integerBound(record["lower_bound"]) for record in runs)
            elapsed: str = medianWithRange([record["elapsed_seconds"] for record in runs], 1)
            memory: str = f"{statistics.median(record['peak_rss_mib'] for record in runs):.0f}"
            rows.append(f"{name} & {METHOD_LABELS[method]} & {optimal} & {bandwidth} & {bound} & {elapsed} & {memory} \\\\")
        rows.append("\\midrule")
    rows[-1] = "\\bottomrule"
    caption: str = (
        f"{family.title} results over three repetitions per instance. OPT is the number of runs that proved an optimum; "
        f"$B$ is the checked bandwidth and Time the elapsed seconds, each as the median with the [minimum--maximum] when the runs differ; "
        f"$LB$ is the largest lower bound that a run proved; Memory is the median peak resident set in MiB. "
        f"A run that reached the {timeLimit:.0f}-second limit shows a time of about {timeLimit:.0f}~s."
    )
    lines: list[str] = [
        "% Generated by tools/report/buildComparison.py; do not edit.",
        "\\begin{table}[h]",
        f"\\caption{{{caption}}}",
        f"\\label{{tab:{family.key}-results}}",
        "\\centering",
        "\\small",
        "\\begin{tabular}{llrlrlr}",
        "\\toprule",
        "\\textbf{Instance} & \\textbf{Backend} & \\textbf{OPT} & $\\boldsymbol{B}$ & $\\boldsymbol{LB}$ & \\textbf{Time (s)} & \\textbf{Memory} \\\\",
        "\\midrule",
        *rows,
        "\\end{tabular}",
        "\\end{table}",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--experiments", nargs="+", required=True, help="experiment IDs under results/ that together hold the campaign")
    arguments: argparse.Namespace = parser.parse_args()

    manifestInstances: list[ManifestInstance] = readManifest(MANIFEST)
    manifest: dict[str, ManifestInstance] = {instance.name: instance for instance in manifestInstances}
    graphs: dict[str, tuple[int, list]] = {name: loadManifestInstance(instance) for name, instance in manifest.items()}
    experiments: list[Experiment] = [loadExperiment(experimentId, graphs, manifest) for experimentId in arguments.experiments]

    # The tables put records of separate experiments side by side, so the experiments must share the conditions the comparison holds fixed.
    sharedKeys: list[str] = ["instances", "repetitions", "seeds", "time_limit_seconds", "threads", "dataset_manifest_sha256", "sat_skipped_instances"]
    for key in sharedKeys:
        values: list[str] = [json.dumps(experiment.config[key], sort_keys=True) for experiment in experiments]
        if len(set(values)) > 1:
            sys.exit(f"the experiments differ in {key}: {values}")
    first: dict = experiments[0].config

    records: list[dict] = [record for experiment in experiments for record in experiment.records]
    cells: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for record in records:
        cells[(record["instance"], record["method"])].append(record)
    covered: set[str] = {record["method"] for record in records}
    missing: list[str] = [method for family in FAMILIES for method in family.methods if method not in covered]
    if missing:
        sys.exit(f"no experiment holds the methods {missing}")
    checkAgreement(records)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    for family in FAMILIES:
        path: Path = OUTPUT_DIR / f"{family.key}_results.tex"
        path.write_text(familyTable(family, first["instances"], first["sat_skipped_instances"], cells, first["time_limit_seconds"]), encoding="utf-8")
        print(f"wrote {path.relative_to(REPOSITORY_ROOT)}")


if __name__ == "__main__":
    main()