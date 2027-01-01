"""Names recognized by the static workflow compiler.

Check workflows with the CLI and publish and run them in the console or through
an agent. These declarations are importable for editor tooling and intentionally
cannot build or execute a host Python graph.
"""

__version__ = "0.1.0"
START = "__start__"
END = "__end__"


def _declaration(*args, **kwargs):
    raise RuntimeError("Compile this workflow with the orcheo CLI.")


tool = _declaration
Input = _declaration
StateGraph = _declaration
node = _declaration
each = _declaration
item = _declaration
schedule = _declaration
webhook = _declaration


class _State:
    def __getattr__(self, _name):
        raise RuntimeError("Compile this workflow with the orcheo CLI.")


state = _State()
