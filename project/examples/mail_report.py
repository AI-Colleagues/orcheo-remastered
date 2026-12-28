"""Example for an enrolled mail_ops package with the ops-mail connection."""
from orcheo import END, START, Input, StateGraph, state, tool

send = tool("mail_ops.send_message", connection="ops-mail")

graph = StateGraph(inputs={"summary": Input(str, min_length=1)})
graph.add_node("notify", send(to=["reports@example.invalid"], subject="Daily report",
                              bodyText=state.summary))
graph.add_edge(START, "notify")
graph.add_edge("notify", END)

workflow = graph.compile(name="mail-report", output={})
