"""Validate acyclic graph routes against every possible branch outcome."""

from itertools import product

from .core import Diagnostic

START = "__start__"
END = "__end__"
MAX_SCENARIOS = 256


def invalid(code="UNSUPPORTED_GRAPH_SHAPE", **details):
    raise Diagnostic(code, **details)


def analyze(nodes, edges, branches):
    """Return a topological route and the state guaranteed at each node."""
    incoming = {name: set() for name in nodes}
    direct, joins = {}, []
    branch_by_source = {}

    def endpoint(name, *, source=False):
        if name not in nodes and name != (START if source else END):
            invalid("UNKNOWN_ENDPOINT")

    def link(source, target):
        endpoint(source, source=True)
        endpoint(target)
        if source in nodes and target in nodes:
            incoming[target].add(source)

    seen = set()
    for sources, target in edges:
        sources = sources if isinstance(sources, list) else [sources]
        if not sources or len(set(sources)) != len(sources):
            invalid()
        key = (tuple(sorted(sources)), target)
        if key in seen:
            invalid()
        seen.add(key)
        for source in sources:
            link(source, target)
        if len(sources) == 1:
            direct.setdefault(sources[0], []).append(target)
        else:
            if START in sources or target == END:
                invalid()
            joins.append((sources, target))
    for branch in branches:
        source = branch["from"]
        if (
            source == START
            or source in branch_by_source
            or source in direct
            or any(source in sources for sources, _ in joins)
        ):
            invalid()
        for target in (branch["true"], branch["false"]):
            link(source, target)
        branch_by_source[source] = branch
    for sources, target in joins:
        if (
            any(target in targets for targets in direct.values())
            or any(target in (branch["true"], branch["false"]) for branch in branches)
            or sum(other == target for _, other in joins) != 1
        ):
            invalid()
    for name in nodes:
        if (
            name not in direct
            and name not in branch_by_source
            and not any(name in sources for sources, _ in joins)
        ):
            invalid("UNREACHABLE_STEP", step=name, hint="Connect each step to END.")

    # Kahn's algorithm also rejects cycles in branches that may be skipped.
    remaining = {name: set(parents) for name, parents in incoming.items()}
    route = []
    while remaining:
        ready = [name for name, parents in remaining.items() if not parents]
        if not ready:
            invalid("CYCLE")
        for name in ready:
            route.append(name)
            del remaining[name]
        for parents in remaining.values():
            parents.difference_update(ready)
    if 2 ** len(branches) > MAX_SCENARIOS:
        invalid(hint=f"A graph may have at most {MAX_SCENARIOS} branch combinations.")

    before = {}
    final = None
    visited = set()
    parallel = set()
    for choices in product((False, True), repeat=len(branches)):
        selected = dict(zip(branch_by_source, choices))
        active = set(direct.get(START, []))
        done = set()
        ended = END in active
        active.discard(END)
        while active:
            if active & done:
                invalid(hint="A step could run more than once. Use a list-source join.")
            if len(active) > 1:
                parallel.update(active)
            for name in active:
                before[name] = before.get(name, set(done)) & done
            visited.update(active)
            done.update(active)
            triggers = []
            for name in active:
                triggers.extend(direct.get(name, []))
                if name in branch_by_source:
                    branch = branch_by_source[name]
                    triggers.append(branch["true" if selected[name] else "false"])
            for sources, target in joins:
                if set(sources) <= done and set(sources) & active:
                    triggers.append(target)
            following = set(triggers)
            if any(triggers.count(target) > 1 for target in following - {END}):
                invalid(hint="Use a list-source join for concurrent incoming steps.")
            ended |= END in following
            following.discard(END)
            active = following
        for sources, _ in joins:
            if set(sources) & done and not set(sources) <= done:
                invalid(hint="A join cannot wait for a potentially skipped step.")
        if not ended:
            invalid("UNREACHABLE_STEP", hint="Every branch must reach END.")
        final = set(done) if final is None else final & done
    if visited != set(nodes):
        invalid(
            "UNREACHABLE_STEP",
            expected=sorted(set(nodes) - visited),
            hint="Connect every step to START and END.",
        )
    return route, before, final or set(), parallel
