"""验证本机 LangGraph 1.2.24 + SqliteSaver 3.1.3 的 interrupt/resume API。

运行方式（项目根目录）：
    python scripts/probe_langgraph_api.py

这个脚本不碰业务库、不调用任何大模型，只验证三件事：
1. 图在 interrupt() 处能否挂起，挂起结果里 __interrupt__ 的结构长什么样；
2. Command(resume=...) 能否恢复，恢复值是否能被 interrupt() 拿到；
3. 同一个 thread_id 的中间状态是否真的落在 checkpoints.db。
"""

import sqlite3
import tempfile
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt


class ProbeState(TypedDict):
    value: str
    approved: bool


def gate_node(state: ProbeState) -> dict:
    """触发人工确认中断，恢复后接收 resume 返回值。"""
    decision = interrupt({"ask": "confirm?", "value": state["value"]})
    return {"approved": decision == "approve"}


def main() -> None:
    """运行最小挂起-恢复闭环验证。"""
    with tempfile.TemporaryDirectory() as td:
        db_file = Path(td) / "probe_cp.db"
        conn = sqlite3.connect(str(db_file), check_same_thread=False)
        try:
            saver = SqliteSaver(conn)
            saver.setup()

            builder = StateGraph(ProbeState)
            builder.add_node("gate", gate_node)
            builder.add_edge(START, "gate")
            builder.add_edge("gate", END)
            graph = builder.compile(checkpointer=saver)

            cfg = {"configurable": {"thread_id": "probe-1"}}

            # [1] 首次执行：应在 interrupt() 处挂起
            first = graph.invoke({"value": "refund_299", "approved": False}, config=cfg)
            print("[1] 挂起返回 keys:", list(first.keys()))
            print("[1] __interrupt__ 内容:", first.get("__interrupt__"))
            assert "__interrupt__" in first, "未按预期挂起：返回里没有 __interrupt__"
            assert first["approved"] is False, "挂起前不应写入 approved"

            # [2] 流式视角：确认 updates 模式下中断事件的键名与结构
            cfg2 = {"configurable": {"thread_id": "probe-2"}}
            for chunk in graph.stream({"value": "stream_probe", "approved": False}, config=cfg2, stream_mode="updates"):
                for key, payload in chunk.items():
                    print(f"[2] stream chunk key={key!r} payload={payload!r}")

            # [3] 恢复：Command(resume=...) 应让 interrupt() 返回传入值
            second = graph.invoke(Command(resume="approve"), config=cfg)
            print("[3] 恢复结果:", second)
            assert second["approved"] is True, "resume 后 approved 应为 True"

            # [4] checkpoint 是否真的落盘
            cp_count = conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
            print("[4] checkpoints 表记录数:", cp_count)
            assert cp_count > 0, "checkpoint 未落盘"

            print("[OK] LangGraph 1.2.24 + SqliteSaver 3.1.3 API 校验通过！")
        finally:
            conn.close()


if __name__ == "__main__":
    main()
