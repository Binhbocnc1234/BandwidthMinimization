"""SAT workflow tests: all six encoder-solver combinations, run through the experiment's method table, checked against the brute-force oracle."""

from pathlib import Path

import pytest

from scripts.shared.graphInput import loadColFile
from scripts.shared.labeling import checkLabeling, identityLabeling
from tests.oracle import CORRECTNESS_CASES, bruteForceBandwidth, colText
from tools.experiment.methods import METHODS, RunRequest


@pytest.mark.parametrize(
    "method",
    ["sat_pairwise_repeated", "sat_pairwise_incremental", "sat_order_repeated", "sat_order_incremental", "sat_order_binary_repeated", "sat_order_binary_incremental"],
)
@pytest.mark.parametrize("name,numVertices,edges", CORRECTNESS_CASES, ids=[case[0] for case in CORRECTNESS_CASES])
def test_solve_reaches_the_oracle_optimum(method: str, name: str, numVertices: int, edges: list[tuple[int, int]], tmp_path: Path) -> None:
    graphFile: Path = tmp_path / f"{name}.col"
    graphFile.write_text(colText(numVertices, edges), encoding="utf-8")
    numVertices, edges = loadColFile(graphFile)
    initUB: int = checkLabeling(numVertices, edges, identityLabeling(numVertices))
    events: list[tuple[list[int], int, str]] = []
    request: RunRequest = RunRequest(numVertices, edges, initUB, 30.0, 0, lambda *event: events.append(event), tmp_path / "solver.log", None)

    result: dict = METHODS[method](request)

    assert (result["status"], result["terminationReason"]) == ("OPTIMAL", "completed")
    assert result["bandwidth"] == result["lowerBound"] == bruteForceBandwidth(numVertices, edges)
    assert events[0] == (identityLabeling(numVertices), initUB, "identity")
    assert events[-1][1] == result["bandwidth"]
    for labeling, bandwidth, _ in events:
        assert checkLabeling(numVertices, edges, labeling) == bandwidth