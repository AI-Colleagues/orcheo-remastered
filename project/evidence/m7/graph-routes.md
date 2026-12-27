# M7 graph routes

The compiler accepts acyclic forks, list-source joins and Boolean routes
that compare a state path with a literal using `==` or `!=`. It checks
every combination of up to eight conditions. A step can read only values
available on every path to it. A join cannot wait for a skipped predecessor,
and concurrent paths cannot trigger the same step through separate edges.
Writes must run alone in a graph step until the invocation limits and
parallel write handling in the later M7 tasks are implemented.

The adapter passes the edges to LangGraph using generated names. Calls sharing
a connection are serialized on its transport session. A failed dispatch stops
queued sibling calls before they can send.

The [semantics probe](../../checks/langgraph_semantics.py) checks LangGraph's
join and exclusive-route behavior. [Route tests](../../../tests/test_graph_routes.py)
cover slow and fast reads, conditional writes and invalid graphs.
[The PostgreSQL test](../../../tests/test_graph_service.py) publishes a fork
and join, then runs the joined reads and an approved write through the worker.

```sh
uv run --locked python project/checks/langgraph_semantics.py
uv run --locked pytest -q tests/test_graph_routes.py
ORCHEO_TEST_DSN=postgresql://orcheo@localhost/orcheo_test \
  uv run --locked pytest -q tests/test_graph_service.py
```

Use a disposable PostgreSQL 17 database for the service test. Custom nodes,
iteration and parallel writes remain separate M7 tasks.
