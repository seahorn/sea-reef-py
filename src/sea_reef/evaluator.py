"""Best-effort evaluator over sea-reef derivation and claim trees."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from sea_reef.errors import Finding, dedup_findings
from sea_reef.output import encode_label_segment, format_text_scalar, join_label
from sea_reef.store import (
    GoalGraph,
    GoalGraphNode,
    Store,
    StoredRecord,
)

EvalStatus = Literal[
    "claim-holds", "claim-holds-under", "claim-fails", "evidence", "open", "conflict"
]
WayKind = Literal["record", "derivation", "cycle", "conflict", "none"]

STATUS_EXIT_CODE: dict[EvalStatus, int] = {
    "claim-holds": 0,
    "claim-holds-under": 2,
    "open": 3,
    "evidence": 3,
    "claim-fails": 4,
    "conflict": 5,
}

_READING_TO_STATUS: dict[str, EvalStatus] = {
    "claim-holds": "claim-holds",
    "claim-fails": "claim-fails",
    "evidence": "evidence",
    "none": "open",
}


@dataclass(frozen=True, slots=True)
class ToolRef:
    """Reference to a tool binary recorded as a producer."""

    producer: str
    name: str
    version: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ManualRef:
    """Reference to a manual producer entry."""

    who: str
    note: str


@dataclass(frozen=True, slots=True)
class TrustedRef:
    """Reference to a trusted producer entry."""

    reason: str


@dataclass(frozen=True, slots=True)
class HandDeclaredDerivation:
    """Hand-declared derivation or hand-entered tool record."""

    sha: str
    relation: str
    support: str
    producer_type: str
    kind: Literal["derivation", "record"] = "derivation"


@dataclass(frozen=True, slots=True)
class RestsOn:
    """Summary of producers, assumptions, and hand-declared steps an evaluation rests on."""

    tools: tuple[ToolRef, ...]
    under: tuple[str, ...]
    manual: tuple[ManualRef, ...]
    trusted: tuple[TrustedRef, ...]
    hand_declared: tuple[HandDeclaredDerivation, ...]

    @classmethod
    def empty(cls) -> RestsOn:
        """Return an empty RestsOn summary."""
        return cls(tools=(), under=(), manual=(), trusted=(), hand_declared=())

    @classmethod
    def merge(cls, *items: RestsOn) -> RestsOn:
        """Merge multiple RestsOn summaries deterministically without duplicates."""
        if not items:
            return cls.empty()
        tools: set[ToolRef] = set()
        under: set[str] = set()
        manual: set[ManualRef] = set()
        trusted: set[TrustedRef] = set()
        hand_declared: set[HandDeclaredDerivation] = set()
        for item in items:
            tools.update(item.tools)
            under.update(item.under)
            manual.update(item.manual)
            trusted.update(item.trusted)
            hand_declared.update(item.hand_declared)
        return cls(
            tools=tuple(sorted(tools, key=lambda t: (t.name, t.producer, t.version, t.sha256))),
            under=tuple(sorted(under)),
            manual=tuple(sorted(manual, key=lambda m: (m.who, m.note))),
            trusted=tuple(sorted(trusted, key=lambda t: t.reason)),
            hand_declared=tuple(
                sorted(
                    hand_declared,
                    key=lambda h: (h.kind, h.relation, h.support, h.producer_type, h.sha),
                )
            ),
        )


_MAX_METRIC = 1_000_000
_MetricsTuple = tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class EvalNode:
    """Evaluated status and chosen justification subtree for one goal node."""

    goal: str
    label: str
    names: tuple[str, ...]
    status: EvalStatus
    way_kind: WayKind
    record: StoredRecord | None
    derivation: StoredRecord | None
    children: tuple[EvalNode, ...]
    conflict_ways: tuple[EvalNode, ...]
    own_rests_on: RestsOn
    rests_on_sources: tuple[EvalNode, ...]
    has_subtree_fails: bool
    ignored_cycles: int = 0
    under: frozenset[str] = frozenset()
    _cached_rests_on: RestsOn | None = field(default=None, init=False, repr=False, compare=False)
    _metrics_cache: _MetricsTuple | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def rests_on(self) -> RestsOn:
        """Lazily merge transitive RestsOn across this node's chosen DAG sources."""
        cached = self._cached_rests_on
        if cached is not None:
            return cached
        visited: set[int] = set()
        stack: list[EvalNode] = [self]
        parts: list[RestsOn] = []
        while stack:
            cur = stack.pop()
            cid = id(cur)
            if cid in visited:
                continue
            visited.add(cid)
            if cur._cached_rests_on is not None:
                parts.append(cur._cached_rests_on)
                continue
            parts.append(cur.own_rests_on)
            stack.extend(cur.rests_on_sources)
        merged = replace(RestsOn.merge(*parts), under=tuple(sorted(self.under)))
        object.__setattr__(self, "_cached_rests_on", merged)
        return merged


@dataclass(frozen=True, slots=True)
class EvalResult:
    """Result of best-effort evaluation across all selected root goals."""

    roots: tuple[EvalNode, ...]
    warnings: tuple[Finding, ...]
    exit_code: int


def _rests_on_from_producer(
    producer: Mapping[str, Any],
    *,
    under: Sequence[str] = (),
    hand_declared: tuple[HandDeclaredDerivation, ...] = (),
) -> RestsOn:
    ptype = producer["type"]
    tools: tuple[ToolRef, ...] = ()
    manual: tuple[ManualRef, ...] = ()
    trusted: tuple[TrustedRef, ...] = ()
    if ptype == "tool":
        tool_info = producer["tool"]
        tools = (
            ToolRef(
                producer=producer["name"],
                name=tool_info["name"],
                version=tool_info["version"],
                sha256=tool_info["sha256"],
            ),
        )
    elif ptype == "manual":
        manual = (ManualRef(who=producer["who"], note=producer["note"]),)
    elif ptype == "trusted":
        trusted = (TrustedRef(reason=producer["reason"]),)
    return RestsOn(
        tools=tools,
        under=tuple(sorted(set(under))),
        manual=manual,
        trusted=trusted,
        hand_declared=hand_declared,
    )


def _rests_on_for_derivation(deriv: StoredRecord) -> RestsOn:
    producer = deriv.data["producer"]
    ptype = producer["type"]
    hand: tuple[HandDeclaredDerivation, ...] = ()
    if ptype in ("manual", "trusted"):
        hand = (
            HandDeclaredDerivation(
                sha=deriv.sha,
                relation=deriv.data["relation"],
                support=deriv.data["support"],
                producer_type=ptype,
            ),
        )
    return _rests_on_from_producer(producer, hand_declared=hand)


def _way_sha(node: EvalNode) -> str:
    if node.record is not None:
        return node.record.sha
    if node.derivation is not None:
        return node.derivation.sha
    return ""


def _way_kind_rank(node: EvalNode) -> int:
    return 0 if node.way_kind == "record" else 1


def _way_start_ms(node: EvalNode) -> int:
    if node.record is not None:
        return int(node.record.data["start_ms"])
    return 0


def _way_metrics(node: EvalNode) -> _MetricsTuple:
    cached = node._metrics_cache
    if cached is not None:
        return cached
    stack: list[EvalNode] = [node]
    while stack:
        cur = stack[-1]
        if cur._metrics_cache is not None:
            stack.pop()
            continue
        missing = [child for child in cur.rests_on_sources if child._metrics_cache is None]
        if missing:
            stack.extend(reversed(missing))
            continue
        own = cur.own_rests_on
        under_cnt = min(_MAX_METRIC, len(own.under))
        mt_cnt = min(_MAX_METRIC, len(own.manual) + len(own.trusted))
        hand_cnt = min(_MAX_METRIC, len(own.hand_declared))
        for child in cur.rests_on_sources:
            c_metrics = child._metrics_cache
            assert c_metrics is not None
            cu, cmt, ch = c_metrics
            under_cnt = min(_MAX_METRIC, under_cnt + cu)
            mt_cnt = min(_MAX_METRIC, mt_cnt + cmt)
            hand_cnt = min(_MAX_METRIC, hand_cnt + ch)
        res: _MetricsTuple = (under_cnt, mt_cnt, hand_cnt)
        object.__setattr__(cur, "_metrics_cache", res)
        stack.pop()
    assert node._metrics_cache is not None
    return node._metrics_cache


def _way_sort_key(node: EvalNode) -> tuple[int, int, int, int, str]:
    under_cnt, mt_cnt, hand_cnt = _way_metrics(node)
    manual_trust = min(_MAX_METRIC, mt_cnt + hand_cnt)
    return (
        under_cnt,
        manual_trust,
        _way_kind_rank(node),
        _way_start_ms(node),
        _way_sha(node),
    )


def _failing_subgoal_sort_key(
    node: EvalNode, edge_role: str
) -> tuple[int, int, int, int, str, str, str]:
    under_len, manual_cnt, kind_rank, start_ms, sha = _way_sort_key(node)
    return (under_len, manual_cnt, kind_rank, start_ms, edge_role, node.goal, sha)


def _pick_best_failing_subgoal(subgoals: Sequence[tuple[EvalNode, str]]) -> EvalNode:
    if len(subgoals) == 1:
        return subgoals[0][0]
    chosen, _ = min(subgoals, key=lambda pair: _failing_subgoal_sort_key(pair[0], pair[1]))
    return chosen


def _open_deriv_sort_key(node: EvalNode) -> tuple[int, int, int, str]:
    direct_fails = 0 if any(c.status == "claim-fails" for c in node.children) else 1
    subtree_fails = 0 if node.has_subtree_fails else 1
    progress = sum(
        1 for c in node.children if c.status in ("claim-holds", "claim-holds-under", "evidence")
    )
    return (direct_fails, subtree_fails, -progress, _way_sha(node))


def _make_cycle_eval_node(node: GoalGraphNode, label: str) -> EvalNode:
    return EvalNode(
        goal=node.goal,
        label=label,
        names=node.names,
        status="open",
        way_kind="cycle",
        record=None,
        derivation=None,
        children=(),
        conflict_ways=(),
        own_rests_on=RestsOn.empty(),
        rests_on_sources=(),
        has_subtree_fails=False,
    )


def _eval_record_way(node: GoalGraphNode, label: str, rec: StoredRecord) -> EvalNode:
    reading = rec.data["reading"]
    status = _READING_TO_STATUS.get(reading, "open")
    if status == "claim-holds" and rec.data["under"]:
        status = "claim-holds-under"
    if status == "open":
        own_rests = RestsOn.empty()
    else:
        producer = rec.data["producer"]
        hand: tuple[HandDeclaredDerivation, ...] = ()
        if producer["type"] == "tool" and rec.data.get("origin", "record") != "run":
            hand = (
                HandDeclaredDerivation(
                    sha=rec.sha,
                    relation=f"record:{producer['name']}",
                    support=str(reading),
                    producer_type="tool",
                    kind="record",
                ),
            )
        own_rests = _rests_on_from_producer(
            producer,
            under=rec.data["under"],
            hand_declared=hand,
        )
    return EvalNode(
        goal=node.goal,
        label=label,
        names=node.names,
        status=status,
        way_kind="record",
        record=rec,
        derivation=None,
        children=(),
        conflict_ways=(),
        own_rests_on=own_rests,
        rests_on_sources=(),
        has_subtree_fails=(status == "claim-fails"),
        under=frozenset(own_rests.under),
    )


def _finish_derivation_way(
    node: GoalGraphNode,
    label: str,
    deriv_rec: StoredRecord,
    sub_evals: tuple[EvalNode, ...],
) -> EvalNode:
    support = deriv_rec.data["support"]
    if support not in ("proves", "refutes", "exact", "context"):
        return EvalNode(
            goal=node.goal,
            label=label,
            names=node.names,
            status="open",
            way_kind="derivation",
            record=None,
            derivation=deriv_rec,
            children=sub_evals,
            conflict_ways=(),
            own_rests_on=RestsOn.empty(),
            rests_on_sources=(),
            has_subtree_fails=False,
        )
    deriv_rests = _rests_on_for_derivation(deriv_rec)
    conflicts = [c for c in sub_evals if c.status == "conflict"]
    failing_pairs = [
        (c, str(sub["role"]))
        for sub, c in zip(deriv_rec.data["subgoals"], sub_evals, strict=True)
        if c.status == "claim-fails"
    ]
    holds_statuses = ("claim-holds", "claim-holds-under")
    all_hold_any = all(c.status in holds_statuses for c in sub_evals)
    # Assumptions left once every subgoal holds: what the subgoals rest on,
    # less what this derivation declares its subgoals account for together.
    held_under = frozenset().union(*(c.under for c in sub_evals)) - frozenset(
        deriv_rec.data.get("discharges", ())
    )
    all_hold_exact = all_hold_any and not held_under
    all_hold_or_evidence = all(c.status in (*holds_statuses, "evidence") for c in sub_evals)

    status: EvalStatus = "open"
    own_rests = RestsOn.empty()
    rests_sources: tuple[EvalNode, ...] = ()

    if support == "context":
        if all_hold_or_evidence:
            status = "evidence"
            own_rests = deriv_rests
            rests_sources = sub_evals
    elif conflicts:
        status = "conflict"
        own_rests = deriv_rests
        rests_sources = tuple(conflicts)
    elif support == "proves":
        if all_hold_exact:
            status = "claim-holds"
            own_rests = deriv_rests
            rests_sources = sub_evals
        elif all_hold_any:
            status = "claim-holds-under"
            own_rests = deriv_rests
            rests_sources = sub_evals
        elif all_hold_or_evidence:
            status = "evidence"
            own_rests = deriv_rests
            rests_sources = sub_evals
    elif support == "refutes":
        if failing_pairs:
            status = "claim-fails"
            chosen = _pick_best_failing_subgoal(failing_pairs)
            own_rests = deriv_rests
            rests_sources = (chosen,)
        elif all_hold_any:
            status = "evidence"
            own_rests = deriv_rests
            rests_sources = sub_evals
    elif support == "exact":
        if failing_pairs:
            status = "claim-fails"
            chosen = _pick_best_failing_subgoal(failing_pairs)
            own_rests = deriv_rests
            rests_sources = (chosen,)
        elif all_hold_exact:
            status = "claim-holds"
            own_rests = deriv_rests
            rests_sources = sub_evals
        elif all_hold_any:
            status = "claim-holds-under"
            own_rests = deriv_rests
            rests_sources = sub_evals
        elif all_hold_or_evidence:
            status = "evidence"
            own_rests = deriv_rests
            rests_sources = sub_evals

    subtree_fails = status == "claim-fails" or any(c.has_subtree_fails for c in sub_evals)
    if status in holds_statuses:
        under = held_under
    else:
        under = frozenset().union(*(c.under for c in rests_sources))
    return EvalNode(
        goal=node.goal,
        label=label,
        names=node.names,
        status=status,
        way_kind="derivation",
        record=None,
        derivation=deriv_rec,
        children=sub_evals,
        conflict_ways=(),
        own_rests_on=own_rests,
        rests_on_sources=rests_sources,
        has_subtree_fails=subtree_fails,
        under=under,
    )


def _pick_best_way(ways: Sequence[EvalNode]) -> EvalNode:
    if len(ways) == 1:
        return ways[0]
    return min(ways, key=_way_sort_key)


def _combine_goal_ways(node: GoalGraphNode, label: str, ways: Sequence[EvalNode]) -> EvalNode:
    if not ways:
        return EvalNode(
            goal=node.goal,
            label=label,
            names=node.names,
            status="open",
            way_kind="none",
            record=None,
            derivation=None,
            children=(),
            conflict_ways=(),
            own_rests_on=RestsOn.empty(),
            rests_on_sources=(),
            has_subtree_fails=False,
        )

    holds_ways = [w for w in ways if w.status == "claim-holds"]
    holds_under_ways = [w for w in ways if w.status == "claim-holds-under"]
    fails_ways = [w for w in ways if w.status == "claim-fails"]
    conflict_ways = [w for w in ways if w.status == "conflict"]
    evidence_ways = [w for w in ways if w.status == "evidence"]

    if holds_ways and fails_ways:
        best_holds = _pick_best_way(holds_ways)
        best_fails = _pick_best_way(fails_ways)
        return EvalNode(
            goal=node.goal,
            label=label,
            names=node.names,
            status="conflict",
            way_kind="conflict",
            record=None,
            derivation=None,
            children=(),
            conflict_ways=(best_holds, best_fails),
            own_rests_on=RestsOn.empty(),
            rests_on_sources=(best_holds, best_fails),
            has_subtree_fails=True,
            under=best_holds.under | best_fails.under,
        )
    if conflict_ways:
        return _pick_best_way(conflict_ways)
    if fails_ways:
        return _pick_best_way(fails_ways)
    if holds_ways:
        return _pick_best_way(holds_ways)
    if holds_under_ways:
        return _pick_best_way(holds_under_ways)
    if evidence_ways:
        return _pick_best_way(evidence_ways)

    open_derivs = [w for w in ways if w.way_kind == "derivation"]
    if len(open_derivs) == 1:
        return open_derivs[0]
    if open_derivs:
        return min(open_derivs, key=_open_deriv_sort_key)
    return min(ways, key=lambda w: (_way_start_ms(w), _way_sha(w)))


def _compute_sccs(
    nodes: Mapping[str, GoalGraphNode], root_shas: Sequence[str]
) -> tuple[list[list[str]], dict[str, int]]:
    """Compute SCCs iteratively via Tarjan's algorithm in reverse topological order."""

    def get_neighbors(goal_sha: str) -> list[str]:
        g_node = nodes.get(goal_sha)
        if g_node is None:
            return []
        nbrs: list[str] = []
        for deriv in g_node.derivations:
            for sub in deriv.data["subgoals"]:
                nbrs.append(sub["goal"])
        return nbrs

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []
    goal_to_scc: dict[str, int] = {}

    order = [*root_shas, *sorted(nodes)]
    for start in order:
        if start in indices:
            continue
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)
        call_stack: list[tuple[str, list[str], int]] = [(start, get_neighbors(start), 0)]

        while call_stack:
            v, nbrs, idx = call_stack[-1]
            if idx < len(nbrs):
                call_stack[-1] = (v, nbrs, idx + 1)
                w = nbrs[idx]
                if w not in indices:
                    indices[w] = index_counter
                    lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, get_neighbors(w), 0))
                elif w in on_stack and indices[w] < lowlink[v]:
                    lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    scc: list[str] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        scc.append(w)
                        if w == v:
                            break
                    scc_id = len(sccs)
                    for w in scc:
                        goal_to_scc[w] = scc_id
                    sccs.append(scc)

    return sccs, goal_to_scc


def _mark_shown_goals(roots: Sequence[EvalNode], shown: set[str], expanded: set[str]) -> None:
    """Mark every goal reachable from chosen ways (including conflict alternatives)."""
    stack: list[tuple[EvalNode, bool]] = [(root, False) for root in roots]
    while stack:
        node, is_conflict_way = stack.pop()
        shown.add(node.goal)
        if not is_conflict_way and node.way_kind != "cycle":
            if node.goal in expanded:
                continue
            expanded.add(node.goal)
        for c_way in node.conflict_ways:
            stack.append((c_way, True))
        for child in node.children:
            stack.append((child, False))


def _compute_parent_label_hints(
    graph: GoalGraph,
    eval_by_goal: Mapping[str, EvalNode],
) -> dict[str, str]:
    """Compute shortest-depth parent role path label hints for goals reachable from roots."""
    hints: dict[str, str] = {}
    visited: set[str] = set()
    queue: deque[tuple[str, str, int]] = deque()
    for root_sha in graph.roots:
        rnode = eval_by_goal[root_sha]
        queue.append((root_sha, rnode.label, 0))
        visited.add(root_sha)
    while queue:
        g_sha, g_label, depth = queue.popleft()
        g_node = graph.nodes.get(g_sha)
        if g_node is None:
            continue
        for deriv in g_node.derivations:
            for sub in deriv.data["subgoals"]:
                sub_sha = str(sub["goal"])
                role_str = str(sub["role"])
                next_depth = depth + 1
                if next_depth > 32:
                    sub_label = f"@{g_sha[:8]}/{encode_label_segment(role_str)}"
                else:
                    sub_label = join_label(g_label, role_str)
                hints.setdefault(sub_sha, sub_label)
                if sub_sha not in visited:
                    visited.add(sub_sha)
                    queue.append((sub_sha, sub_label, next_depth))
    return hints


def _collect_non_alternative_nodes(roots: Sequence[EvalNode]) -> list[EvalNode]:
    """Collect every non-alternative node emitted by eval output."""
    collected: list[EvalNode] = []
    seen_goals: set[str] = set()
    stack: list[EvalNode] = list(reversed(roots))
    while stack:
        node = stack.pop()
        if node.way_kind == "cycle":
            collected.append(node)
            continue
        if node.goal in seen_goals:
            continue
        seen_goals.add(node.goal)
        collected.append(node)
        for child in reversed(node.children):
            stack.append(child)
    return collected


def evaluate_graph(graph: GoalGraph) -> EvalResult:
    """Evaluate a flat goal graph under the SCC cycle rule and best-effort declared rules."""
    sccs, goal_to_scc = _compute_sccs(graph.nodes, graph.roots)
    eval_by_goal: dict[str, EvalNode] = {}
    warnings: list[Finding] = [f for f in graph.warnings if f.kind != "reef.cycle"]

    for scc_id, scc in enumerate(sccs):
        for goal_sha in sorted(scc):
            g_node = graph.nodes.get(
                goal_sha,
                GoalGraphNode(goal=goal_sha, names=(), derivations=(), records=()),
            )
            node_label = g_node.names[0] if g_node.names else g_node.goal[:8]
            ways: list[EvalNode] = [
                _eval_record_way(g_node, node_label, rec) for rec in g_node.records
            ]
            ignored_cycles = 0
            for deriv in g_node.derivations:
                subgoals_meta = deriv.data["subgoals"]
                if any(goal_to_scc[sub["goal"]] == scc_id for sub in subgoals_meta):
                    ignored_cycles += 1
                    warnings.append(
                        Finding(
                            "warning",
                            "reef.cycle",
                            f"derivation {deriv.sha[:8]} "
                            f"relation={format_text_scalar(str(deriv.data['relation']))} "
                            f"of goal {goal_sha} lies on a cycle; ignored",
                            notes=(goal_sha, deriv.sha),
                        )
                    )
                    continue
                sub_evals = tuple(eval_by_goal[sub["goal"]] for sub in subgoals_meta)
                ways.append(_finish_derivation_way(g_node, node_label, deriv, sub_evals))
            if not ways and ignored_cycles > 0:
                eval_by_goal[goal_sha] = replace(
                    _make_cycle_eval_node(g_node, node_label),
                    ignored_cycles=ignored_cycles,
                )
            else:
                chosen_node = _combine_goal_ways(g_node, node_label, ways)
                if ignored_cycles > 0:
                    chosen_node = replace(chosen_node, ignored_cycles=ignored_cycles)
                eval_by_goal[goal_sha] = chosen_node

    eval_roots = [eval_by_goal[root_sha] for root_sha in graph.roots]
    if graph.store_wide:
        shown: set[str] = set()
        expanded: set[str] = set()
        _mark_shown_goals(eval_roots, shown, expanded)
        parent_label_hints = _compute_parent_label_hints(graph, eval_by_goal)
        ordered_goals = [
            *sorted(
                (g for g, n in graph.nodes.items() if n.names),
                key=lambda g: (graph.nodes[g].names[0], g),
            ),
            *sorted(
                (g for g, n in graph.nodes.items() if not n.names),
                key=lambda g: (parent_label_hints.get(g, g), g),
            ),
        ]
        for goal_sha in ordered_goals:
            if goal_sha not in shown:
                extra = eval_by_goal[goal_sha]
                if not extra.names and goal_sha in parent_label_hints:
                    extra = replace(extra, label=parent_label_hints[goal_sha])
                eval_roots.append(extra)
                _mark_shown_goals((extra,), shown, expanded)
    if not eval_roots:
        exit_code = 3
    else:
        # A subgoal that holds under an assumption does not count by itself:
        # the assumption either reaches its root's status or was discharged
        # by a derivation above it.
        root_ids = {id(root) for root in eval_roots}
        exit_code = max(
            STATUS_EXIT_CODE[node.status]
            for node in _collect_non_alternative_nodes(eval_roots)
            if node.status != "claim-holds-under" or id(node) in root_ids
        )
    return EvalResult(
        roots=tuple(eval_roots), warnings=dedup_findings(warnings), exit_code=exit_code
    )


def evaluate_store(store: Store, goal_ref: str | None = None) -> EvalResult:
    """Load the goal graph once for goal_ref (or all roots) and return a best-effort EvalResult."""
    return evaluate_graph(store.load_goal_graph(goal_ref))
