from pysat.card import CardEnc, EncType
from pysat.formula import IDPool

from orderEncoding import OrderEncoder


class OrderBinaryEncoder(OrderEncoder):
    """
    Order encoding whose "exactly one vertex per position" constraint uses PySAT's binary (bitwise) at-most-one instead of pairwise clauses.

    The order variables L(u, i), their IDs, the edge clauses and the decoding are those of OrderEncoder. The pairwise at-most-one needs n * n(n - 1) / 2 clauses, about 500 million at n = 1000, which does not fit in memory; the binary one needs about n * log2(n) per position, 14 million clauses in all at n = 1000.
    Binary was chosen over PySAT's sequential counter, ladder and totalizer: in 60-second incremental runs on ibm32, ash85, bcsstk04 and bcspwr04, it was the only one of the four to prove ash85 optimal and reached the lowest bandwidth on bcspwr04 (179, against 200 to 252); on bcsstk04 it reached 43, against 40 to 43.
    """

    def varX(self, u: int, i: int) -> int:
        """Position variable X(u, i): set when vertex u is at position i. IDs follow the n^2 order variables."""

        n = self.numVertices
        return n * n + (u - 1) * n + i

    def encode(self, ub: int, includeEdgeConstraints: bool = True) -> tuple[list[list[int]], dict]:
        """Return the CNF clauses and metadata; metadata["numVars"] is the largest variable ID, so a caller can number its own variables after it."""

        n = self.numVertices
        clauses: list[list[int]] = []

        # L(u, n): every vertex has a position.
        for u in range(1, n + 1):
            clauses.append([self.varL(u, n)])

        # L(u, i) -> L(u, i + 1)
        for u in range(1, n + 1):
            for i in range(1, n):
                clauses.append([-self.varL(u, i), self.varL(u, i + 1)])

        # X(u, i) <-> L(u, i) and not L(u, i - 1): u is at position i exactly when i is its first true L.
        for u in range(1, n + 1):
            for i in range(1, n + 1):
                if i == 1:
                    clauses.append([-self.varL(u, 1), self.varX(u, 1)])
                else:
                    clauses.append([-self.varL(u, i), self.varL(u, i - 1), self.varX(u, i)])
                    clauses.append([-self.varX(u, i), -self.varL(u, i - 1)])
                clauses.append([-self.varX(u, i), self.varL(u, i)])

        # Exactly one vertex per position. The at-most-one alone already makes the labeling a bijection, but on bcspwr05 (n = 443) CaDiCaL then found no labeling for the loose bound 434 in 100 s; with the redundant at-least-one, it found one in 0.1 s (both measured with the sequential-counter at-most-one).
        pool = IDPool(start_from=2 * n * n + 1)
        for i in range(1, n + 1):
            positionVars = [self.varX(u, i) for u in range(1, n + 1)]
            clauses.append(positionVars)
            atMostOne = CardEnc.atmost(positionVars, bound=1, vpool=pool, encoding=EncType.bitwise)
            clauses.extend(atMostOne.clauses)

        if includeEdgeConstraints:
            clauses.extend(self.edgeClauses(ub))

        metadata = {
            "numVars": max(pool.top, 2 * n * n),
            "numClauses": len(clauses),
            "encoding": "order_binary",
            "UB": ub,
        }

        return clauses, metadata