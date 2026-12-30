"""LangGraph wiring.

    START
      │
    guard_input ──(blocked)──────────────────────────────┐
      │                                                   │
    load_memory                                           │
      │                                                   ▼
    supervisor ──► route_next ──► retrieval_agent ─┐   respond ◄──(retry)──┐
                     ▲   │──────► research_agent ──┤      │                │
                     │   │──────► human_approval ──► tool_agent            │
                     │   │                         │      ▼                │
                     └───┴─────────────────────────┘   validator ──────────┘
                         │ (plan exhausted)               │
                         └──────────────► respond         ▼
                                                     update_memory ──► END

The supervisor produces a task list; `route_next` dispatches tasks one at a
time and every specialist returns to the router, which is the classic
supervisor/worker topology. A checkpointer is required for the
human-in-the-loop interrupt (and lets a paused turn be resumed by id).
"""
from __future__ import annotations

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from app.agents.common import current_task
from app.agents.research_agent import research_agent
from app.agents.response_agent import response_agent, route_after_validation, update_memory, validator
from app.agents.retrieval_agent import retrieval_agent
from app.agents.state import AgentState
from app.agents.supervisor import guard_input, load_memory, route_after_guard, supervisor
from app.agents.tool_agent import approval_node, needs_approval, tool_agent
from app.observability import emit

AGENT_TO_NODE = {"retrieval": "retrieval_agent", "research": "research_agent", "tools": "tool_agent"}


def route_next(state: AgentState) -> str:
    task = current_task(state)
    if task is None:
        emit("route", next="response_agent", reason="plan complete")
        return "respond"
    if needs_approval(state):
        emit("route", next="human_approval", task=task)
        return "human_approval"
    node = AGENT_TO_NODE.get(task.get("agent"), "respond")
    emit("route", next=node, task_index=state.get("task_index", 0), task=task)
    return node


def build_graph(checkpointer=None):
    g = StateGraph(AgentState)
    g.add_node("guard_input", guard_input)
    g.add_node("load_memory", load_memory)
    g.add_node("supervisor", supervisor)
    g.add_node("retrieval_agent", retrieval_agent)
    g.add_node("research_agent", research_agent)
    g.add_node("human_approval", approval_node)
    g.add_node("tool_agent", tool_agent)
    g.add_node("respond", response_agent)
    g.add_node("validator", validator)
    g.add_node("update_memory", update_memory)

    g.add_edge(START, "guard_input")
    g.add_conditional_edges("guard_input", route_after_guard, {"respond": "respond", "load_memory": "load_memory"})
    g.add_edge("load_memory", "supervisor")

    routes = {"retrieval_agent": "retrieval_agent", "research_agent": "research_agent", "tool_agent": "tool_agent",
              "human_approval": "human_approval", "respond": "respond"}
    for node in ("supervisor", "retrieval_agent", "research_agent", "tool_agent"):
        g.add_conditional_edges(node, route_next, routes)
    g.add_edge("human_approval", "tool_agent")

    g.add_edge("respond", "validator")
    g.add_conditional_edges("validator", route_after_validation, {"respond": "respond", "update_memory": "update_memory", "end": END})
    g.add_edge("update_memory", END)
    return g.compile(checkpointer=checkpointer or InMemorySaver())


_graph = None


def get_graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph
