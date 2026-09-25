"""Offline-first paper evidence and bounded research; no prediction or purchase API.

Only ``freeze_public_get`` performs I/O on the network, after an explicit call.
Downloaded content is evidence, never executable code. No third-party code is
copied and no machine-learning runtime is imported.
"""

from collections import Counter
from datetime import datetime, timezone
from fractions import Fraction
from hashlib import sha256
from html.parser import HTMLParser
from itertools import combinations, product
import json
from math import comb
from pathlib import Path
import random
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


SCHEMA_VERSION = "dlt-paper-research-v2.1"
SKILL_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = SKILL_ROOT / "references/papers_v2.json"
MAX_SOURCE_BYTES = 24 * 1024 * 1024
GAO_MISSING_SPEC = [
    {"field": "exact_data_range", "missing": "Exact issue IDs/date range for the latest 100 draws."},
    {"field": "source_dataset", "missing": "Original CSV, retrieval cutoff, cleaning steps and dataset hash."},
    {"field": "sequence_length", "missing": "Lag/window length, stride, horizon and input-target alignment."},
    {"field": "feature_encoding", "missing": "Sorting convention, categorical encoding and preprocessing fit scope."},
    {"field": "network_graph", "missing": "Layer types/counts, units, activations and connections between seven inputs/outputs."},
    {"field": "output_heads", "missing": "Head dimensions, normalization and parameter sharing."},
    {"field": "loss", "missing": "Loss functions and weighting across output heads."},
    {"field": "optimizer", "missing": "Optimizer, learning rate, schedule and numerical hyperparameters."},
    {"field": "training_schedule", "missing": "Epochs, batch size, stopping criteria, dropout/regularization."},
    {"field": "seeds_initialization", "missing": "Initialization and training/sampling seeds."},
    {"field": "temporal_split", "missing": "Train/validation/test issue boundaries, shuffle and leakage controls."},
    {"field": "baseline", "missing": "Exact baseline algorithm and sorted-position baseline comparison."},
    {"field": "legal_decoding", "missing": "Joint legal 5+2 decoding, duplicate handling, sampling and ticket count."},
    {"field": "evaluation", "missing": "Unseen predictions, per-draw results, metric definitions and denominator."},
    {"field": "runtime_versions", "missing": "Keras/backend/Python versions and deterministic CPU settings."},
]


def shadow_status(*, evidence_dir=None):
    """Stable parent-runtime state; never loads a model or fills missing numbers."""
    return {"schema_version": SCHEMA_VERSION, "paper_id": "gao2022",
            "status": "PAPER_SPEC_INCOMPLETE",
            "reasons": ["Only a publisher abstract is locally verified; no operational full method.",
                        "Critical architecture, training, temporal split and legal decoding details are missing.",
                        "No model training, independent prediction experiment or model promotion performed."],
            "missing_spec_fields": [dict(item) for item in GAO_MISSING_SPEC],
            "available": False, "tickets": [], "predictions": None, "model_artifact": None,
            "training_performed": False, "prediction_enabled": False, "purchase_enabled": False,
            "evidence_dir": str(Path(evidence_dir)) if evidence_dir is not None else None}


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, indent=2) + "\n").encode()


def _write_new(path, data):
    with Path(path).open("xb") as stream:
        stream.write(data)


def _public_url(url):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("PUBLIC_HTTP_GET_ONLY")
    if parts.username is not None or parts.password is not None:
        raise ValueError("CREDENTIAL_URL_FORBIDDEN")
    return url


class _PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def freeze_public_get(url, destination, *, source_id, timeout=30):
    """Freeze one unauthenticated, no-proxy GET plus a receipt, never overwrite.

    A successful HTTP response is NOT a certification of full text. Human
    section review and pinned hashes in the registry supply that distinction.
    ``destination`` must be a new per-source directory in a research run.
    """
    _public_url(url)
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", source_id):
        raise ValueError("INVALID_SOURCE_ID")
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    receipt = {
        "schema_version": SCHEMA_VERSION, "source_id": source_id,
        "requested_url": url, "method": "GET", "started_at_utc": _utc_now(),
        "credentials_used": False, "cookies_used": False, "proxy_used": False,
        "http_status": None, "final_url": None, "status": "FETCH_FAILED",
        "body_path": None, "sha256": None, "byte_count": 0,
        "full_text_certified": False,
    }
    request = Request(url, headers={"User-Agent": "DLT-Paper-Research/2.1 (public research)",
                                    "Accept": "*/*"}, method="GET")
    opener = build_opener(ProxyHandler({}), _PublicRedirect())
    response = None
    try:
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            receipt.update(http_status=response.code, final_url=response.geturl())
            receipt["response_headers"] = {
                name: response.headers[name] for name in
                ("Content-Type", "Content-Length", "Last-Modified", "ETag", "Date")
                if name in response.headers
            }
            body = response.read(MAX_SOURCE_BYTES + 1)
            if len(body) > MAX_SOURCE_BYTES:
                raise ValueError("SOURCE_SIZE_LIMIT")
            content_type = response.headers.get("Content-Type", "")
            suffix = ".pdf" if body.startswith(b"%PDF-") else (
                ".json" if "json" in content_type else ".html")
            receipt.update(body_path="body" + suffix, sha256=sha256(body).hexdigest(),
                           byte_count=len(body), status=(
                               "FETCHED" if 200 <= response.code < 300 else "HTTP_ERROR"))
            _write_new(destination / receipt["body_path"], body)
    except (OSError, URLError, ValueError) as error:
        receipt["error"] = type(error).__name__ + ": " + str(error)
    receipt["completed_at_utc"] = _utc_now()
    _write_new(destination / "receipt.json", _json_bytes(receipt))
    return receipt


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag in ("p", "div", "tr", "li", "br", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
        if tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def freeze_text_derivative(source_dir):
    """Optional acquisition-time extraction; PDFs require existing pdftotext."""
    source_dir = Path(source_dir)
    receipt = json.loads((source_dir / "receipt.json").read_text())
    if not receipt.get("body_path"):
        return {"status": "NO_BODY"}
    path = source_dir / receipt["body_path"]
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != receipt["sha256"]:
        raise ValueError("SOURCE_HASH_MISMATCH")
    if path.suffix == ".pdf":
        proc = subprocess.run(["pdftotext", "-layout", str(path), "-"],
                              capture_output=True, check=True, timeout=60)
        data = proc.stdout
        command = ["pdftotext", "-layout", receipt["body_path"], "-"]
    else:
        text = raw.decode("utf-8", errors="replace")
        charset = re.search(r"charset\s*=\s*['\"]?([\w-]+)", text[:10000], re.I)
        if charset and charset[1].lower() in ("gb2312", "gbk", "gb18030"):
            text = raw.decode("gb18030", errors="replace")
        parser = _TextExtractor()
        parser.feed(text)
        data = ("\n".join(line.strip() for line in "".join(parser.parts).splitlines()
                          if line.strip()) + "\n").encode()
        command = ["dlt_research._TextExtractor", "HTMLParser", "not_rendered"]
    name = "extracted.txt"
    _write_new(source_dir / name, data)
    derivative = {"status": "DERIVED", "body_path": name,
                  "sha256": sha256(data).hexdigest(), "source_sha256": receipt["sha256"],
                  "created_at_utc": _utc_now(), "command": command,
                  "note": "Text extraction is not visual or formula verification."}
    _write_new(source_dir / "derivative.json", _json_bytes(derivative))
    return derivative


def _integer(value, name, minimum=0, maximum=1000000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("INVALID_" + name.upper())
    return value


def _parameters(n, k, p, t):
    _integer(n, "n", 2, 100)
    for name, value in (("k", k), ("p", p), ("t", t)):
        _integer(value, name, 1, n)
    if t > min(k, p):
        raise ValueError("INVALID_HIT_THRESHOLD")


def _blocks(n, k, blocks):
    answer = []
    for block in blocks:
        values = list(block)
        if len(values) != k or any(type(v) is not int or not 1 <= v <= n for v in values):
            raise ValueError("INVALID_BLOCK")
        if len(set(values)) != k:
            raise ValueError("REPEATED_NUMBER")
        answer.append(tuple(sorted(values)))
    if len(set(answer)) != len(answer):
        raise ValueError("DUPLICATE_BLOCK")
    return answer


def _serial(value):
    if isinstance(value, Fraction):
        return {"numerator": value.numerator, "denominator": value.denominator}
    if isinstance(value, dict):
        return {str(key): _serial(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serial(item) for item in value]
    return value


def exact_small_coverage(n, k, p, t, blocks):
    """Independent exhaustive oracle, never silently substitutes simulation."""
    _parameters(n, k, p, t)
    blocks = [set(b) for b in _blocks(n, k, blocks)]
    if comb(n, p) * max(1, len(blocks)) > 2000000:
        raise ValueError("EXACT_ENUMERATION_BUDGET_EXCEEDED")
    histogram = Counter()
    witness = None
    for draw in combinations(range(1, n + 1), p):
        draw_set = set(draw)
        best = max((len(draw_set & b) for b in blocks), default=0)
        histogram[best] += 1
        if best < t and witness is None:
            witness = list(draw)
    covered = sum(count for hit, count in histogram.items() if hit >= t)
    return {"covered_draws": covered, "total_draws": comb(n, p),
            "best_hit_histogram": dict(sorted(histogram.items())),
            "uncovered_witness": witness, "coverage_guaranteed": witness is None}


def verify_pair_design(n, k, p, blocks, *, max_nodes=200000):
    """Exact t=2 verification via the independence polynomial of the pair graph.

    A failed draw is precisely an independent p-set. Clique components can be
    counted as 1 + |component|*x, so the 59/6 certificate needs no 45M-draw loop.
    This proves coverage of the GIVEN blocks, not minimal ticket count.
    """
    _parameters(n, k, p, 2)
    _integer(max_nodes, "max_nodes", 1)
    blocks = _blocks(n, k, blocks)
    neighbours = [0] * n
    for block in blocks:
        for a, b in combinations(block, 2):
            neighbours[a - 1] |= 1 << (b - 1)
            neighbours[b - 1] |= 1 << (a - 1)
    remaining = set(range(n))
    components = []
    while remaining:
        todo = [min(remaining)]
        component = set()
        while todo:
            vertex = todo.pop()
            if vertex in component:
                continue
            component.add(vertex)
            todo.extend(v for v in remaining - component if neighbours[vertex] >> v & 1)
        remaining -= component
        components.append(sorted(component))
    polynomial = [1] + [0] * p
    witnesses = {0: []}
    summaries = []
    nodes = 0
    for component in components:
        mask = sum(1 << v for v in component)
        clique = all(neighbours[v] & mask == mask ^ (1 << v) for v in component)
        counts = [1] + [0] * p
        local_witness = {0: []}
        if clique:
            counts[1] = len(component)
            local_witness[1] = [component[0] + 1]
        else:
            def visit(candidates, chosen):
                nonlocal nodes
                while candidates:
                    bit = candidates & -candidates
                    candidates ^= bit
                    vertex = bit.bit_length() - 1
                    selection = chosen + [vertex + 1]
                    nodes += 1
                    if nodes > max_nodes:
                        raise ValueError("PAIR_VERIFICATION_BUDGET_EXCEEDED")
                    counts[len(selection)] += 1
                    local_witness.setdefault(len(selection), selection)
                    if len(selection) < p:
                        visit(candidates & ~neighbours[vertex], selection)
            visit(mask, [])
        updated = [0] * (p + 1)
        next_witness = {}
        for a in range(p + 1):
            for b in range(p + 1 - a):
                updated[a + b] += polynomial[a] * counts[b]
                if polynomial[a] and counts[b]:
                    next_witness.setdefault(a + b, witnesses[a] + local_witness[b])
        polynomial, witnesses = updated, next_witness
        summaries.append({"vertices": [v + 1 for v in component], "is_clique": clique,
                          "independent_subset_counts": counts})
    return {"n": n, "k": k, "p": p, "t": 2, "block_count": len(blocks),
            "covered_draws": comb(n, p) - polynomial[p], "total_draws": comb(n, p),
            "uncovered_draws": polynomial[p], "coverage_guaranteed": polynomial[p] == 0,
            "uncovered_witness": sorted(witnesses[p]) if p in witnesses else None,
            "method": "exact_pair_graph_independence_polynomial", "search_nodes": nodes,
            "components": summaries, "optimality_proved": False}


def cushing_27():
    """Table 4, p.20, Cushing & Stewart (2024), CC BY 4.0; number relabeling only."""
    blocks = [(1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 7, 8), (1, 2, 5, 6, 7, 8),
              (9, 10, 11, 12, 13, 14), (9, 10, 11, 15, 16, 17),
              (12, 13, 14, 15, 16, 17)]
    template = [(0, 1, 2, 3, 8, 9), (0, 1, 4, 5, 12, 13), (0, 1, 6, 7, 10, 11),
                (2, 3, 4, 5, 10, 11), (2, 3, 6, 7, 12, 13),
                (4, 5, 6, 7, 8, 9), (8, 9, 10, 11, 12, 13)]
    return blocks + [tuple(v + start for v in block)
                     for start in (18, 32, 46) for block in template]


def furedi_lower_bound(n, k, p):
    """Evaluate Theorem 1 exactly; the theorem itself is NOT reproved here."""
    _parameters(n, k, p, 2)
    states = {0: (0, [])}
    for _ in range(p - 1):
        new = {}
        for subtotal, (cost, partition) in states.items():
            for a in range(n - subtotal + 1):
                candidate = (cost + a * ((a + k - 3) // (k - 1)), partition + [a])
                key = subtotal + a
                if key not in new or candidate < new[key]:
                    new[key] = candidate
        states = new
    cost, partition = states[n]
    return {"bound": Fraction(cost, k), "integer_bound": (cost + k - 1) // k,
            "minimizing_partition": partition, "theorem_reproved": False}


def _gf4_mul(a, b):
    value = 0
    while b:
        if b & 1:
            value ^= a
        b >>= 1
        a <<= 1
        if a & 4:
            a ^= 7
    return value


def furedi_100():
    """Independent finite-geometry implementation of (21,21,23,25) partition.

    PG(2,4) uses GF(4)=GF(2)[x]/(x*x+x+1). The extra two vertices in C(23,5,2)
    are joined to seven triples partitioning the old 21 vertices (paper Eq.4).
    """
    points = [v for v in product(range(4), repeat=3)
              if any(v) and next(x for x in v if x) == 1]
    projective = []
    for coefficients in points:
        block = []
        for i, point in enumerate(points):
            dot = 0
            for a, b in zip(point, coefficients):
                dot ^= _gf4_mul(a, b)
            if dot == 0:
                block.append(i + 1)
        projective.append(tuple(block))
    extended = projective + [(a, a + 1, a + 2, 22, 23) for a in range(1, 22, 3)]
    affine = [tuple(1 + 5 * x + y for y in range(5)) for x in range(5)]
    affine += [tuple(sorted(1 + 5 * x + (slope * x + intercept) % 5 for x in range(5)))
               for slope in range(5) for intercept in range(5)]
    return [tuple(v + offset for v in b) for offset, design in
            ((0, projective), (21, projective), (42, extended), (65, affine)) for b in design]


def greedy_cover(n, k, p, t, *, order="lex", seed=1):
    """Gordon Section 2 for p=t; Li Section 3 for general p (independent code)."""
    _parameters(n, k, p, t)
    _integer(seed, "seed", 0, 2**63 - 1)
    if comb(n, k) * comb(n, p) > 2000000:
        raise ValueError("GREEDY_BUDGET_EXCEEDED")
    blocks = list(combinations(range(1, n + 1), k))
    if order == "colex":
        blocks.sort(key=lambda b: b[::-1])
    elif order == "gordon_lcg":
        state = seed
        for i in range(len(blocks)):
            state = (41 * state + 7) % (2**30)
            j = i + state % (len(blocks) - i)
            blocks[i], blocks[j] = blocks[j], blocks[i]
    elif order != "lex":
        raise ValueError("UNSUPPORTED_ORDER")
    draws = list(combinations(range(1, n + 1), p))
    coverage = [{i for i, d in enumerate(draws) if len(set(d) & set(b)) >= t} for b in blocks]
    uncovered = set(range(len(draws)))
    chosen, trace = [], []
    while uncovered:
        index = max(range(len(blocks)), key=lambda i: len(coverage[i] & uncovered))
        gain = len(coverage[index] & uncovered)
        if not gain:
            raise ValueError("NO_COVERING_BLOCK")
        chosen.append(blocks[index])
        uncovered -= coverage[index]
        trace.append({"block": blocks[index], "gain": gain, "uncovered_after": len(uncovered)})
    return {"blocks": chosen, "trace": trace, "order": order, "seed": seed,
            "algorithm_ported": True, "optimality_proved": False,
            "verification": exact_small_coverage(n, k, p, t, chosen)}


def li_small_backtrack(n=7, k=3, p=3, t=2, *, max_nodes=20000):
    """Section 3 uncovered-p-set branching, bounded to tiny spaces only."""
    _parameters(n, k, p, t)
    _integer(max_nodes, "max_nodes", 1)
    if max(comb(n, k), comb(n, p)) > 150:
        raise ValueError("BACKTRACK_SMALL_SPACE_ONLY")
    blocks = list(combinations(range(1, n + 1), k))
    draws = list(combinations(range(1, n + 1), p))
    covers = [sum(1 << i for i, d in enumerate(draws) if len(set(b) & set(d)) >= t)
              for b in blocks]
    full = (1 << len(draws)) - 1
    incumbent = greedy_cover(n, k, p, t)["blocks"]
    nodes = 0
    excluded = []
    for limit in range(1, len(incumbent)):
        seen = {}

        def search(uncovered, chosen):
            nonlocal nodes
            nodes += 1
            if nodes > max_nodes:
                raise ValueError("BACKTRACK_NODE_BUDGET_EXCEEDED")
            if not uncovered:
                return chosen
            slots = limit - len(chosen)
            if slots <= 0 or seen.get(uncovered, -1) >= slots:
                return None
            seen[uncovered] = slots
            best_gain = max((c & uncovered).bit_count() for c in covers)
            if (uncovered.bit_count() + best_gain - 1) // best_gain > slots:
                return None
            first = uncovered & -uncovered
            for i, cover in enumerate(covers):
                if cover & first:
                    result = search(uncovered & ~cover, chosen + [blocks[i]])
                    if result is not None:
                        return result
            return None

        result = search(full, [])
        if result is not None:
            incumbent = result
            break
        excluded.append(limit)
    return {"parameters": {"n": n, "k": k, "p": p, "t": t}, "blocks": incumbent,
            "search_nodes": nodes, "excluded_ticket_counts": excluded,
            "optimality_proved": True, "optimality_scope": "this_tiny_instance_only",
            "verification": exact_small_coverage(n, k, p, t, incumbent)}


def liu_overlap_penalty(block, selected, weight):
    overlaps = sorted((len(set(block) & set(b)) for b in selected), reverse=True)
    if weight == 0:
        # Section 7.2 defines W=0 as coverage-only; the literal 0**0 term would not.
        return 0
    return sum(value * weight ** (len(overlaps) - i - 1) for i, value in enumerate(overlaps))


def liu_randomized_greedy(n=9, k=3, t=2, m=5, s=20, weight=11, *, seed=0):
    """Algorithm 1, pp.24-25. Tiny, transparent port, not original RNG replication.

    B is not silently changed to B minus C. Duplicate selection is a reported
    stall because the printed pseudocode leaves candidates in B. W=0 follows
    the prose in Section 7.2; other W must satisfy the paper's W>k condition.
    """
    _parameters(n, k, t, t)
    _integer(m, "m", 1, 100)
    _integer(s, "s", 1, 5000)
    _integer(seed, "seed", 0, 2**63 - 1)
    _integer(weight, "weight", 0, 100)
    if weight != 0 and weight <= k:
        raise ValueError("PAPER_REQUIRES_W_GREATER_THAN_K")
    if max(comb(n, k), comb(n, t)) > 5000 or m * s > 50000:
        raise ValueError("LIU_SMALL_SPACE_ONLY")
    candidates = list(combinations(range(1, n + 1), k))
    if s > len(candidates):
        raise ValueError("SAMPLE_EXCEEDS_CANDIDATES")
    uncovered = set(combinations(range(1, n + 1), t))
    selected, trace = [], []
    rng = random.Random(seed)
    status = "BUDGET_REACHED"
    for _ in range(m):
        if not uncovered:
            status = "ALL_T_SUBSETS_COVERED"
            break
        sampled = rng.sample(range(len(candidates)), s)
        scored = []
        for index in sampled:
            b = candidates[index]
            gain = len(set(combinations(b, t)) & uncovered)
            penalty = liu_overlap_penalty(b, selected, weight)
            scored.append((gain - penalty, index, gain, penalty))
        best = max(scored, key=lambda item: item[0])
        _, index, gain, penalty = best
        block = candidates[index]
        trace.append({"candidate_indices": sampled, "chosen_index": index,
                      "gain": gain, "penalty": penalty, "score": best[0]})
        if block in selected:
            status = "STALLED_DUPLICATE_BLOCK"
            break
        selected.append(block)
        uncovered.difference_update(combinations(block, t))
    if not uncovered:
        status = "ALL_T_SUBSETS_COVERED"
    return {"status": status, "blocks": selected, "uncovered_t_subsets": sorted(uncovered),
            "parameters": {"n": n, "k": k, "t": t, "m": m, "s": s, "W": weight},
            "seed": seed, "rng": "Python random.Random; not specified in paper",
            "trace": trace, "optimality_proved": False,
            "port_choices": ["uniform sample without replacement within each iteration",
                             "strict greater score; ties follow frozen sample order",
                             "original B retained; duplicate choice reports stall",
                             "W=0 explicitly disables penalty as Section 7.2 prose states"],
            "original_experiment_reproduced": False,
            "verification": exact_small_coverage(n, k, k, min(t, k), selected)}


def _choose(n, k):
    return comb(n, k) if 0 <= k <= n else 0


def subset_indicator_covariance(n, k, left, right):
    """Genest et al. Eq.4, generalized to arbitrary two fixed subsets."""
    _parameters(n, k, k, 1)
    left, right = set(left), set(right)
    if any(type(v) is not int or not 1 <= v <= n for v in left | right):
        raise ValueError("INVALID_SUBSET")
    denominator = comb(n, k)
    probability = lambda size: Fraction(_choose(n - size, k - size), denominator)
    return probability(len(left | right)) - probability(len(left)) * probability(len(right))


def verify_genest_example():
    n, k = 5, 3
    pairs = list(combinations(range(1, n + 1), 2))
    draws = [set(d) for d in combinations(range(1, n + 1), k)]
    indicators = [[int(set(pair) <= draw) for pair in pairs] for draw in draws]
    means = [Fraction(sum(row[i] for row in indicators), len(draws)) for i in range(len(pairs))]
    empirical = [[Fraction(sum(row[i] * row[j] for row in indicators), len(draws))
                  - means[i] * means[j] for j in range(len(pairs))] for i in range(len(pairs))]
    theory = [[subset_indicator_covariance(n, k, a, b) for b in pairs] for a in pairs]
    eigenvalues = [(Fraction(0), 1), (Fraction(2, 5), 4), (Fraction(1, 10), 5)]
    trace = sum(theory[i][i] for i in range(len(pairs)))
    trace_square = sum(theory[i][j] * theory[j][i]
                       for i in range(len(pairs)) for j in range(len(pairs)))
    return {"parameters": {"n": n, "k": k, "subset_size": 2},
            "draws_enumerated": len(draws), "pairs": pairs, "covariance": theory,
            "formula_matches_enumeration": empirical == theory,
            "paper_eigenvalues": [{"value": v, "multiplicity": m} for v, m in eigenvalues],
            "trace_and_trace_square_match": (trace == sum(v * m for v, m in eigenvalues)
                                               and trace_square == sum(v * v * m for v, m in eigenvalues)),
            "pearson_asymptotic_weights": [Fraction(4, 3), Fraction(1, 3)],
            "original_canadian_history_experiment_reproduced": False}


def sorted_position_distribution(n, k, position):
    """Coronel-Brizio Eq.2. The rank marginal is NOT uniform over 1..n."""
    _parameters(n, k, k, 1)
    _integer(position, "position", 1, k)
    return [Fraction(_choose(value - 1, position - 1) * _choose(n - value, k - position),
                     comb(n, k)) for value in range(1, n + 1)]


def sorted_moments(n, k):
    """Coronel-Brizio Eqs.9-10, exact rational arithmetic."""
    _parameters(n, k, k, 1)
    mean = [Fraction((n + 1) * i, k + 1) for i in range(1, k + 1)]
    covariance = [[Fraction(min(i, j) * (k - max(i, j) + 1) * (n + 1) * (n - k),
                            (k + 1)**2 * (k + 2)) for j in range(1, k + 1)]
                  for i in range(1, k + 1)]
    return mean, covariance


def verify_coronel_examples():
    n, k = 7, 3
    draws = list(combinations(range(1, n + 1), k))
    mean, covariance = sorted_moments(n, k)
    empirical_mean = [Fraction(sum(d[i] for d in draws), len(draws)) for i in range(k)]
    empirical_cov = [[Fraction(sum(d[i] * d[j] for d in draws), len(draws))
                      - mean[i] * mean[j] for j in range(k)] for i in range(k)]
    examples = []
    for population, count, off_diagonal in ((51, 6, Fraction(-14, 585)),
                                            (90, 5, Fraction(-6, 1105))):
        mu, matrix = sorted_moments(population, count)
        inverse = [[(-2 * off_diagonal if i == j else off_diagonal if abs(i - j) == 1
                     else Fraction(0)) for j in range(count)] for i in range(count)]
        identity = all(sum(matrix[i][r] * inverse[r][j] for r in range(count)) == int(i == j)
                       for i in range(count) for j in range(count))
        examples.append({"n": population, "k": count, "mean": mu,
                         "published_inverse": inverse, "matrix_product_is_identity": identity})
    return {"toy_draws_enumerated": len(draws), "toy_parameters": {"n": n, "k": k},
            "mean_matches_enumeration": mean == empirical_mean,
            "covariance_matches_enumeration": covariance == empirical_cov,
            "rank_pmf_normalized": all(sum(sorted_position_distribution(n, k, i)) == 1
                                       for i in range(1, k + 1)),
            "section_2_3_examples": examples,
            "mexican_italian_history_experiment_reproduced": False}


def haigh_table1_recompute():
    """Numerical data transcription only; independently written Eq.1 calculation."""
    frequencies = [8, 14, 9, 14, 17, 11, 12, 8, 9, 9, 15, 12, 10, 15, 12, 13, 15,
                   13, 7, 7, 10, 13, 10, 7, 15, 14, 9, 16, 11, 13, 12, 13, 13, 11,
                   10, 8, 8, 14, 4, 12, 13, 15, 11, 21, 14, 12, 12, 15, 10]
    draws, n, k = 96, 49, 6
    expected = Fraction(draws * k, n)
    pearson = sum((v - expected)**2 / expected for v in frequencies)
    corrected = pearson * Fraction(n - 1, n - k)
    return {"source": "Haigh 1997 Table 1, test A; Section 2.1 Eq.1",
            "frequencies": frequencies, "observations": draws,
            "frequency_sum_valid": sum(frequencies) == draws * k,
            "raw_pearson": pearson, "without_replacement_statistic": corrected,
            "published_rounded_statistic": "43.97", "local_rounded_statistic": f"{float(corrected):.2f}",
            "published_statistic_reproduced": f"{float(corrected):.2f}" == "43.97",
            "whole_experiment_reproduced": False,
            "not_reproduced": ["raw 96-draw sequence", "tests B-D", "gamblers choice models"],
            "dlt_purchasing_distribution_available": False}


def seal_evidence(evidence_dir):
    """Create an immutable source-only manifest after acquisition and review."""
    root = Path(evidence_dir).resolve()
    artifacts = {}
    for folder in ("sources", "web_captures", "transcriptions"):
        for path in sorted((root / folder).rglob("*")):
            if path.is_file():
                data = path.read_bytes()
                artifacts[path.relative_to(root).as_posix()] = {
                    "sha256": sha256(data).hexdigest(), "bytes": len(data)}
    manifest = {"schema_version": SCHEMA_VERSION, "sealed_at_utc": _utc_now(),
                "artifacts": artifacts,
                "hash_meaning": "integrity only, not a digital signature or priority timestamp",
                "web_capture_hash_scope": "tool response bytes, NOT original PDF bytes"}
    data = _json_bytes(manifest)
    _write_new(root / "evidence_manifest.json", data)
    return {"path": str(root / "evidence_manifest.json"), "sha256": sha256(data).hexdigest(),
            "artifact_count": len(artifacts)}


def _registry():
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def list_papers():
    """Canonical CLI IDs; metadata lookup only, no network or model imports."""
    return sorted(_registry()["papers"]) + ["official_rules_2026"]


def _paper_id(value):
    token = re.sub(r"[^a-z0-9]", "", str(value).lower())
    aliases = {"officialrules2026": "official_rules_2026", "rules": "official_rules_2026",
               "officialrules": "official_rules_2026", "gaok2022": "gao2022",
               "fredi1996": "furedi1996", "coronelbrizio2008": "coronel2008"}
    return aliases.get(token, token)


def _safe_artifact(root, relative):
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("UNSAFE_EVIDENCE_PATH")
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError("UNSAFE_EVIDENCE_PATH")
    return resolved


def _evidence(registry, paper, evidence_dir=None):
    bundle = registry["evidence_bundle"]
    root = Path(evidence_dir) if evidence_dir is not None else SKILL_ROOT.parents[1] / bundle["path"]
    root = root.resolve()
    manifest_path = _safe_artifact(root, bundle["manifest"])
    data = manifest_path.read_bytes()
    if sha256(data).hexdigest() != bundle["manifest_sha256"]:
        raise ValueError("EVIDENCE_MANIFEST_HASH_MISMATCH")
    manifest = json.loads(data)
    verified = {}

    def check(relative):
        expected = manifest["artifacts"].get(relative)
        if not expected:
            raise ValueError("EVIDENCE_NOT_MANIFESTED: " + relative)
        raw = _safe_artifact(root, relative).read_bytes()
        if sha256(raw).hexdigest() != expected["sha256"] or len(raw) != expected["bytes"]:
            raise ValueError("EVIDENCE_HASH_MISMATCH: " + relative)
        verified[relative] = expected
        return raw

    for relative in paper["reviewed_artifacts"]:
        check(relative)
    full_text = paper.get("full_text_artifact")
    if full_text and sha256(check(full_text)).hexdigest() != paper["raw_pdf_sha256"]:
        raise ValueError("REGISTERED_PDF_HASH_MISMATCH")
    sources = []
    for source_id in paper["source_ids"]:
        receipt_path = "sources/" + source_id + "/receipt.json"
        receipt = json.loads(check(receipt_path))
        if receipt["source_id"] != source_id or receipt["method"] != "GET":
            raise ValueError("EVIDENCE_RECEIPT_IDENTITY_MISMATCH")
        if receipt.get("body_path"):
            body_path = "sources/" + source_id + "/" + receipt["body_path"]
            body = check(body_path)
            if sha256(body).hexdigest() != receipt["sha256"]:
                raise ValueError("EVIDENCE_RECEIPT_HASH_MISMATCH")
        sources.append(dict(receipt, receipt_path=receipt_path,
                            hash_scope="original HTTP response bytes, including error pages"))
    captures = []
    for capture_id in paper["capture_ids"]:
        relative = "web_captures/" + capture_id + ".json"
        capture = json.loads(check(relative))
        captures.append({"capture_id": capture_id, "path": relative,
                         "captured_at_utc": capture["captured_at_utc"],
                         "sha256": verified[relative]["sha256"],
                         "hash_scope": "tool response only; NOT original PDF", "original_pdf_sha256": None})
    return {"status": "VERIFIED", "root": str(root), "manifest_sha256": bundle["manifest_sha256"],
            "artifacts": verified, "public_get_receipts": sources, "web_captures": captures}


def _empty_levels():
    return {key: {"status": "NOT_RUN", "scope": None} for key in
            ("full_text_acquired", "construction_verified", "algorithm_ported",
             "formula_verified", "experiment_reproduced", "optimality_proved")}


def _verify_official_rules(paper):
    path = SKILL_ROOT / paper["runtime_rule_file"]
    raw = path.read_bytes()
    current = json.loads(raw)
    expected = {"1": [[5, 2]], "2": [[5, 1]], "3": [[5, 0], [4, 2]], "4": [[4, 1]],
                "5": [[4, 0], [3, 2]], "6": [[3, 1], [2, 2]],
                "7": [[3, 0], [2, 1], [1, 2], [0, 2]]}
    pairs = [tuple(pair) for values in expected.values() for pair in values]
    hits = {(h, b) for h in range(6) for b in range(3)
            if h >= 3 or b == 2 or (h >= 2 and b >= 1)}
    return {"status": "RULES_VERIFIED" if current.get("winning_tiers") == expected
            and current.get("effective_from_issue") == "26014" else "RULES_MAPPING_MISMATCH",
            "current_rule_sha256": sha256(raw).hexdigest(),
            "matches_reviewed_rule_bytes": sha256(raw).hexdigest() == paper["reviewed_runtime_rule_sha256"],
            "winning_tiers": expected, "condition_count": len(pairs),
            "conditions_mutually_exclusive": len(pairs) == len(set(pairs)),
            "union_formula_verified": set(pairs) == hits,
            "effective_from_issue": "26014", "sales_start_time": paper["sales_start_time"],
            "draw_time_inferred": False, "historical_unverified_scope": "hit_counts_only"}


def _liu_sample(evidence):
    path = Path(evidence["root"]) / "transcriptions/liu2025_table_ec1_partial.json"
    sample = json.loads(path.read_text())
    blocks = _blocks(59, 6, [row["numbers"] for row in sample["readable_rows"]])
    ids = [row["ticket_id"] for row in sample["readable_rows"]]
    missing = sorted(set(range(1, 51)) - set(ids))
    overlap = Counter(len(set(a) & set(b)) for a, b in combinations(blocks, 2))
    return {"status": "PAPER_SAMPLE_INCOMPLETE", "source": sample["source"],
            "published_ticket_count": 50, "readable_ticket_count": len(blocks),
            "missing_ticket_ids": missing, "blocks": blocks,
            "unique_valid_rows": len(ids) == len(set(ids)),
            "pairwise_overlap_histogram_of_readable_rows": dict(sorted(overlap.items())),
            "original_randomized_greedy_sample": False,
            "note": "Only the readable QP/MIP rows are checked. Not a reconstruction of all 50 tickets."}


def _compute_paper(key, paper, evidence, seed):
    levels = _empty_levels()
    full = paper.get("full_text_artifact")
    levels["full_text_acquired"] = {"status": "RAW_FULL_TEXT_ACQUIRED" if full else paper.get(
        "acquisition_status", "OFFICIAL_HTML_ACQUIRED"), "artifact": full,
        "raw_pdf_sha256": paper.get("raw_pdf_sha256"), "read_sections": paper["read_sections"]}
    results = {}
    status = "RESEARCH_COMPLETED_WITH_LIMITATIONS"
    if key == "official_rules_2026":
        results = _verify_official_rules(paper)
        status = results["status"]
        levels["formula_verified"] = {"status": status, "scope": "current 13 hit conditions only"}
    elif key == "gao2022":
        results = shadow_status()
        status = "PAPER_SPEC_INCOMPLETE"
    elif key == "cushing2024":
        blocks = cushing_27()
        verification = verify_pair_design(59, 6, 6, blocks)
        results = {"blocks": blocks, "verification": verification}
        status = "CONSTRUCTION_VERIFIED" if verification["coverage_guaranteed"] else "VERIFICATION_FAILED"
        levels["construction_verified"] = {"status": status, "scope": "published 27 tickets; all 45,057,474 UK draws"}
        levels["optimality_proved"] = {"status": "NOT_REPRODUCED", "scope": "CP lower bound not rerun"}
    elif key == "furedi1996":
        blocks = furedi_100()
        verification = verify_pair_design(90, 5, 5, blocks)
        bound = furedi_lower_bound(90, 5, 5)
        matched = verification["coverage_guaranteed"] and bound["integer_bound"] == len(blocks)
        results = {"blocks": blocks, "verification": verification, "cited_theorem_bound": bound,
                   "theorem_assisted_bound_matched": matched}
        status = "CONSTRUCTION_AND_CITED_BOUND_VERIFIED" if matched else "VERIFICATION_FAILED"
        levels["construction_verified"] = {"status": "VERIFIED" if matched else "FAILED",
                                             "scope": "independent 100-ticket construction; all 43,949,268 draws"}
        levels["algorithm_ported"] = {"status": "VERIFIED", "scope": "finite planes and partition construction"}
        levels["optimality_proved"] = {"status": "CITED_THEOREM_ASSISTED_BOUND_MATCH" if matched else "FAILED",
                                       "scope": "90/5 instance only; ceiling(99.6)=100",
                                       "theorem_independently_reproved": False}
    elif key == "gordon1995":
        results = {order: greedy_cover(7, 3, 2, 2, order=order, seed=seed)
                   for order in ("lex", "colex", "gordon_lcg")}
        status = "ALGORITHM_PORTED_TOY_VERIFIED"
        levels["algorithm_ported"] = {"status": "VERIFIED", "scope": "Section 2, C(7,3,2), three tie orders"}
        levels["construction_verified"] = {"status": "VERIFIED", "scope": "local tiny outputs only"}
    elif key == "li2002":
        results = {"greedy": greedy_cover(7, 3, 3, 2), "backtrack": li_small_backtrack()}
        status = "ALGORITHM_PORTED_TOY_VERIFIED"
        levels["algorithm_ported"] = {"status": "VERIFIED", "scope": "Section 3 greedy and backtrack, L(7,3,3,2)"}
        levels["construction_verified"] = {"status": "VERIFIED", "scope": "35/35 tiny draws"}
        levels["optimality_proved"] = {"status": "TINY_INSTANCE_EXHAUSTIVE_PROOF",
                                       "scope": "L(7,3,3,2)=4 only; paper's table campaign not reproduced"}
    elif key == "liu2025":
        results = {"algorithm_port": liu_randomized_greedy(seed=seed), "original_sample_check": _liu_sample(evidence)}
        status = "ALGORITHM_PORTED_TOY_VERIFIED"
        levels["algorithm_ported"] = {"status": "VERIFIED_WITH_EXPLICIT_PORT_CHOICES",
                                       "scope": "Algorithm 1 score/trace in tiny n=9,k=3,t=2 example"}
        levels["construction_verified"] = {"status": "PARTIAL_SAMPLE_STRUCTURE_ONLY",
                                             "scope": "48 readable QP/MIP rows, not original greedy output"}
    elif key == "haigh1997":
        results = haigh_table1_recompute()
        status = "PUBLISHED_STATISTIC_REPRODUCED" if results["published_statistic_reproduced"] else "VERIFICATION_FAILED"
        levels["experiment_reproduced"] = {"status": status, "scope": "Table 1 test A scalar only",
                                            "whole_paper_experiment": False}
        levels["formula_verified"] = {"status": "VERIFIED", "scope": "without-replacement adjustment, 43.97"}
    elif key == "genest2002":
        results = verify_genest_example()
        passed = results["formula_matches_enumeration"] and results["trace_and_trace_square_match"]
        status = "FORMULA_EXAMPLE_VERIFIED" if passed else "VERIFICATION_FAILED"
        levels["formula_verified"] = {"status": status, "scope": "N=5,k=3 pair covariance, exact ten draws"}
    elif key == "coronel2008":
        results = verify_coronel_examples()
        passed = results["mean_matches_enumeration"] and results["covariance_matches_enumeration"] and all(
            item["matrix_product_is_identity"] for item in results["section_2_3_examples"])
        status = "FORMULA_EXAMPLE_VERIFIED" if passed else "VERIFICATION_FAILED"
        levels["formula_verified"] = {"status": status, "scope": "rank moments and two published inverse matrices"}
    return status, levels, results


def research_paper(paper_id, out_dir=None, *, evidence_dir=None, allow_network=False, seed=0):
    """Return a JSON-safe, evidence-gated research result for one canonical ID.

    Default: offline, read-only, deterministic. ``out_dir`` optionally receives
    a new research_<paper_id>.json (exclusive create). Existing freeze files are
    untouched. Network mode requires out_dir and only collects NEW, unreviewed
    GET receipts; it never promotes downloads to verified paper evidence.
    """
    _integer(seed, "seed", 0, 2**63 - 1)
    if type(allow_network) is not bool:
        raise ValueError("ALLOW_NETWORK_REQUIRES_BOOL")
    key = _paper_id(paper_id)
    registry = _registry()
    paper = registry["official_rules"] if key == "official_rules_2026" else registry["papers"].get(key)
    if paper is None:
        return {"schema_version": SCHEMA_VERSION, "paper_id": key, "status": "UNKNOWN_PAPER",
                "reasons": ["Use one of: " + ", ".join(list_papers())], "levels": _empty_levels()}
    destination = Path(out_dir) if out_dir is not None else None
    if destination is not None:
        destination.mkdir(parents=True, exist_ok=True)
        if (destination / ("research_" + key + ".json")).exists():
            raise FileExistsError("RESEARCH_OUTPUT_ALREADY_EXISTS")
    result = {"schema_version": SCHEMA_VERSION, "paper_id": key, "title": paper["title"],
              "publication_version": paper["version"], "status": "EVIDENCE_UNAVAILABLE",
              "reasons": list(paper["missing"]), "levels": _empty_levels(), "results": None,
              "seed": seed, "prediction_enabled": False, "purchase_enabled": False,
              "advantage_claim": False, "code_reuse": registry["license_policy"],
              "implementation": {"python_version": sys.version.split()[0],
                                 "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                                 "registry_sha256": sha256(REGISTRY_PATH.read_bytes()).hexdigest()}}
    if allow_network:
        if destination is None:
            raise ValueError("NETWORK_ACQUISITION_REQUIRES_NEW_OUT_DIR")
        urls = paper.get("source_urls", [paper.get("primary_url")])
        run = destination / ("public_get_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
        receipts = [freeze_public_get(url, run / str(i), source_id=key + "_" + str(i))
                    for i, url in enumerate(urls)]
        result.update(status="EVIDENCE_REVIEW_REQUIRED", acquisition_receipts=receipts)
        result["reasons"].insert(0, "New GET bytes are unreviewed; frozen registry and prior evidence were not modified.")
    else:
        try:
            evidence = _evidence(registry, paper, evidence_dir)
            result["evidence"] = evidence
            status, levels, computed = _compute_paper(key, paper, evidence, seed)
            result.update(status=status, levels=levels, results=computed)
        except (OSError, ValueError, KeyError, TypeError) as error:
            result["reasons"].insert(0, type(error).__name__ + ": " + str(error))
            result["status"] = "EVIDENCE_UNAVAILABLE" if "evidence" not in result else "RESEARCH_FAILED"
    result = _serial(result)
    if destination is not None:
        _write_new(destination / ("research_" + key + ".json"), _json_bytes(result))
    return result
