"""M1 四个场景：把循环的每个判断都用假数据验证一遍。

这四个测试就是 M1 的验收标准，也是 `loop.py` 的任务书。
不许为了让测试变绿而改这里的断言 —— 断言写错了就说出来，我们一起改。

跑法：`uv run pytest tests/test_loop.py -v`
"""

from collections.abc import Sequence

import pytest
from fakes import (
    AddTool,
    BoomTool,
    CountingTool,
    ScriptedProvider,
    assistant_text,
    assistant_tool_calls,
    user_message,
)

from pop_engine.loop import AgentLoop
from pop_engine.tools import ToolRegistry
from pop_engine.types import LLMResponse, Message, ToolCall


def _loop(provider: ScriptedProvider, max_steps: int = 5) -> AgentLoop:
    return AgentLoop(provider, ToolRegistry([AddTool()]), max_steps=max_steps)


# ---------------------------------------------------------------- 场景 A
def test_a_end_turn_immediately() -> None:
    """模型一次就结束：循环跑一圈就退出，不再多调一次模型。"""
    provider = ScriptedProvider([assistant_text("你好，我是模型。")])

    result = _loop(provider).run([user_message("你好")])

    assert result.status == "ok"
    assert result.stop_reason == "end_turn"
    assert result.final_text == "你好，我是模型。"
    assert result.steps == 1
    assert result.error is None

    # 现场：只有一问一答，没有多余消息
    assert [m.role for m in result.messages] == ["user", "assistant"]
    assert result.messages[0].content == "你好"

    # 模型只被调用一次，且第一次就拿到了工具说明书
    assert len(provider.calls) == 1
    first_messages, first_specs = provider.calls[0]
    assert [m.role for m in first_messages] == ["user"]
    assert [spec.name for spec in first_specs] == ["add"]


# ---------------------------------------------------------------- 场景 B
def test_b_two_tool_calls_then_end_turn() -> None:
    """模型一次要 2 个工具，拿到结果后再结束。

    这是 M1 最核心的一条：结果必须按 tool_use_id 回到正确位置，
    且消息顺序必须是 user → assistant(带 tool_calls) → tool → tool → assistant。
    """
    provider = ScriptedProvider(
        [
            assistant_tool_calls(
                ToolCall(id="call_1", name="add", arguments={"a": 1, "b": 2}),
                ToolCall(id="call_2", name="add", arguments={"a": 10, "b": 20}),
            ),
            assistant_text("第一个是 3，第二个是 30。"),
        ]
    )

    result = _loop(provider).run([user_message("帮我算 1+2 和 10+20")])

    assert result.status == "ok"
    assert result.stop_reason == "end_turn"
    assert result.steps == 2
    assert result.final_text == "第一个是 3，第二个是 30。"

    # 完整现场
    assert [m.role for m in result.messages] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "assistant",
    ]
    # assistant 那条必须保留 tool_calls（否则 tool 消息就没有父节点了）
    assert [c.id for c in result.messages[1].tool_calls] == ["call_1", "call_2"]
    # 两条工具结果按调用顺序回填，各自身份正确
    tool_messages = [m for m in result.messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_messages] == ["call_1", "call_2"]
    assert [m.content for m in tool_messages] == ["3", "30"]

    # 关键：第二轮模型调用必须能看见上一条 assistant 和两条工具结果
    second_call_messages = provider.calls[1][0]
    assert [m.role for m in second_call_messages] == ["user", "assistant", "tool", "tool"]


# ---------------------------------------------------------------- 场景 C
def test_c_stop_at_max_steps() -> None:
    """模型永动机：到 max_steps 必须停，且模型调用次数绝不超过它。

    撞线那步撤走了工具说明书（M4 第 1 关问题 5），模型真违抗了也不执行 ——
    工具零执行那条由 test_l 钉，这里只钉调用次数这条护栏。
    """
    forever = [
        assistant_tool_calls(ToolCall(id=f"call_{i}", name="add", arguments={"a": 1, "b": 1}))
        for i in range(10)
    ]
    provider = ScriptedProvider(forever)

    result = _loop(provider, max_steps=3).run([user_message("永动机")])

    assert result.status == "failed"
    assert result.stop_reason == "max_steps"
    assert result.steps == 3
    assert len(provider.calls) == 3  # 护栏生效：绝不多要第 4 次
    assert result.messages[0].role == "user"
    # 撞线步的违抗回复进账本，但后面没有跟任何 tool 结果 —— 现场末尾就是它
    assert result.messages[-1].role == "assistant"


# ---------------------------------------------------------------- 场景 D
def test_d_provider_exception_is_captured() -> None:
    """模型层抛异常：循环不死，失败可读，现场保留。"""
    provider = ScriptedProvider([RuntimeError("connection reset by peer")])

    result = _loop(provider).run([user_message("你好")])

    assert result.status == "failed"
    assert result.stop_reason == "error"
    assert result.error is not None
    assert "connection reset by peer" in result.error
    # 已经产生的消息不能丢 —— 出问题时 messages 就是唯一的现场
    assert [m.role for m in result.messages] == ["user"]
    assert len(provider.calls) == 1


# ---------------------------------------------------------------- 场景 E
def test_e_tool_failure_is_fed_back_and_loop_survives() -> None:
    """工具炸了：循环不能死，而且模型必须能看见这件事。

    这条是 tools.py 存在的理由 —— 失败被翻译成一条 tool 消息，
    而不是一个向上冒的异常。
    """
    provider = ScriptedProvider(
        [
            assistant_tool_calls(ToolCall(id="call_1", name="boom", arguments={})),
            assistant_text("工具挂了，我换个办法。"),
        ]
    )
    loop = AgentLoop(provider, ToolRegistry([AddTool(), BoomTool()]), max_steps=5)

    result = loop.run([user_message("试试那个会炸的工具")])

    assert result.status == "ok"  # 循环活着走完了
    assert result.steps == 2
    failure_message = result.messages[2]
    assert failure_message.role == "tool"
    assert failure_message.tool_call_id == "call_1"
    assert "工具内部炸了" in failure_message.content


# ---------------------------------------------------------------- 构造器护栏
def test_max_steps_must_be_positive() -> None:
    """自己立的不变量也要有测试，不然就是没验证过的分支。"""
    provider = ScriptedProvider([])

    with pytest.raises(ValueError):
        AgentLoop(provider, ToolRegistry([AddTool()]), max_steps=0)


# ---------------------------------------------------------------- 场景 F
def test_f_unknown_stop_reason_stops_immediately() -> None:
    """unknown 必须当场收场，不许掉进工具分支空转到 max_steps。

    unknown 是「模型合法地以我们没建模的原因停下」（length 被截断 /
    content_filter 被拦）。这种响应的 tool_calls 一定是空的，所以它会
    悄悄穿过工具分支，一圈一圈把预算烧完，error 还是 None —— 2026-11-06
    复核实测：steps=8、模型调用 8 次、error=None。

    steps == 1 是这条测试的灵魂：ScriptedProvider 剧本里只有一条，loop
    若还想跑第二圈就会抛 AssertionError，被 loop 的 except 接住，steps 变 2。
    """
    provider = ScriptedProvider(
        [
            LLMResponse(
                message=Message(role="assistant", content=""),
                stop_reason="unknown",
            )
        ]
    )
    loop = AgentLoop(provider, ToolRegistry([AddTool()]), max_steps=8)

    result = loop.run([user_message("随便问点什么")])

    assert result.status == "failed"
    assert result.stop_reason == "error"
    assert result.steps == 1
    assert "unknown" in (result.error or "")


# ---------------------------------------------------------------- 事件（c 轮）
def test_g_end_turn_records_one_model_event() -> None:
    """一问一答：只有一条 model 事件，且把它该说的都说全了。

    事件是"给人看的时间线"，所以除了条数，还要验它带上了 step 和 stop_reason ——
    只断言 len == 1 的话，一个空的 StepEvent 也能过。
    """
    provider = ScriptedProvider([assistant_text("你好。")])

    result = _loop(provider).run([user_message("打个招呼")])

    assert len(result.events) == 1
    event = result.events[0]
    assert event.kind == "model"
    assert event.step == 1
    assert event.stop_reason == "end_turn"
    # 计时必须真的做了：0 是合法耗时，None 说明压根没埋点。
    assert event.duration_ms is not None
    assert event.duration_ms >= 0


def test_h_tool_call_records_start_and_end_in_order() -> None:
    """一次工具调用 = start + end 两条，且顺序不能反。

    断言的是完整的 kind 序列，不是"有没有两条 tool 事件" ——
    后者对「先 end 后 start」这种错误照样是绿的。
    而顺序正是这份日志的意义：它要能还原"先要工具、再拿到结果"这件事。
    """
    provider = ScriptedProvider(
        [
            assistant_tool_calls(ToolCall(id="call_1", name="add", arguments={"a": 1, "b": 2})),
            assistant_text("算完了，是 3。"),
        ]
    )

    result = _loop(provider).run([user_message("1 加 2 等于几")])

    assert [event.kind for event in result.events] == [
        "model",
        "tool_start",
        "tool_end",
        "model",
    ]
    start, end = result.events[1], result.events[2]
    # 两条必须对得上同一个调用，否则日志没法把"开始"和"结束"配成一对。
    assert start.tool_call_id == end.tool_call_id == "call_1"
    assert start.tool_name == end.tool_name == "add"
    assert end.is_error is False
    assert end.duration_ms is not None


def test_i_tool_failure_is_visible_as_is_error() -> None:
    """工具炸了也要留痕：is_error 是给日志用的，模型看到的只是那段文字。

    这条同时在验一件历史遗留：ToolResult.is_error 造出来之后一直没人读过，
    loop 只用 content 和 tool_call_id。这里是它第一个消费方。
    """
    provider = ScriptedProvider(
        [
            assistant_tool_calls(ToolCall(id="call_1", name="boom", arguments={})),
            assistant_text("工具挂了，我换个办法。"),
        ]
    )
    loop = AgentLoop(provider, ToolRegistry([AddTool(), BoomTool()]))

    result = loop.run([user_message("试试那个会炸的工具")])

    end = result.events[2]
    assert end.kind == "tool_end"
    assert end.is_error is True


def test_j_provider_exception_still_records_an_event() -> None:
    """模型层抛异常，也要留下一条事件。

    不然"这次 run 花了多久才炸"就无从谈起 —— 失败路径的事件
    恰恰是调 agent 时最想看的那一条。
    """
    provider = ScriptedProvider([RuntimeError("connection reset by peer")])

    result = _loop(provider).run([user_message("随便问问")])

    assert len(result.events) == 1
    event = result.events[0]
    assert event.kind == "model"
    assert event.stop_reason is None  # 没拿到响应，自然没有结束原因
    assert event.error is not None
    assert "connection reset by peer" in event.error
    assert event.duration_ms is not None


# ------------------------------------------------- 预算语义的边界（M3 前置）
def test_k_last_step_end_turn_still_succeeds() -> None:
    """恰好用满预算的那一步答完，算成功。

    这是**特征测试**（characterization test），不是修 bug —— 现在就是这个行为，
    写下来是为了把它从"靠 return 摆的位置凑出来的事实"变成"一条明说的契约"。

    为什么要钉：任何一次把控制流从 for 改成 while、或给末尾加兜底的人，
    都可能顺手把它改成"用满预算 = 失败"。那是个静悄悄的行为变更，
    没有测试就没人会发现。
    """
    calls = [
        assistant_tool_calls(ToolCall(id="c1", name="add", arguments={"a": 1, "b": 1})),
        assistant_tool_calls(ToolCall(id="c2", name="add", arguments={"a": 2, "b": 2})),
        assistant_text("好了，答案是 2。"),  # ← 第 3 次 = 预算的最后一次
    ]
    provider = ScriptedProvider(calls)

    result = _loop(provider, max_steps=3).run([user_message("数到三")])

    assert result.status == "ok"
    assert result.stop_reason == "end_turn"
    assert result.final_text == "好了，答案是 2。"
    assert result.steps == 3
    assert result.error is None
    # 预算限的是调用次数：正好 3 次，没有第 4 次
    assert len(provider.calls) == 3


def test_l_last_step_has_no_tools_so_no_orphan() -> None:
    """用满预算那一步不给工具：模型仍要了，引擎也不执行 → 孤儿副作用消失。

    2026-11-12 这条测试钉的是**相反**的行为：撞线步照常执行工具，结果模型
    永远读不到（"孤儿副作用"）。当时的理由是「M3 要保持两个引擎控制流形状
    一致才比得公平」。

    2026-12-02（M4 第 1 关问题 5）那个理由已经消失 —— M3 早已收口，对比跑完了。
    并且多了两条当年的设计里没有的代价：

      ① `on_message` 落地后（问题 3），孤儿结果会逐条写进 thread.jsonl：
         从"内存里的浪费"变成"账本上永久存在、永远没人读的一行"。
         账本是 append-only 的，删不掉 —— 同一个缺陷，代价变了。
      ② 撞线步拿到工具说明书本身就是对模型撒谎："你有这些工具"，它当然会要。
         这不是模型的错，是引擎给了错误的承诺。

    现在的契约：撞线步 `step_specs = []` → 模型不该要；真要了也不执行，
    当场 failed/max_steps。M5 的"重跑一次副作用会不会执行两遍"，
    起点从"必然发生"变成"不会发生"。
    """
    counter = CountingTool()

    def _count_call(i: int) -> LLMResponse:
        return assistant_tool_calls(ToolCall(id=f"c{i}", name="count", arguments={}))

    provider = ScriptedProvider([_count_call(i) for i in range(10)])
    loop = AgentLoop(provider, ToolRegistry([counter]), max_steps=3)

    result = loop.run([user_message("一直数")])

    assert result.status == "failed"
    assert result.stop_reason == "max_steps"
    assert result.steps == 3

    # 只执行了前两次 —— 第 3 步是撞线步，撤了说明书，违抗了也不执行
    assert len(counter.calls) == 2

    # 现场里只有两条工具结果，且每条都配到了它的 tool_call_id
    tool_messages = [m for m in result.messages if m.role == "tool"]
    assert len(tool_messages) == 2
    assert all("副作用已发生" in (m.content or "") for m in tool_messages)
    assert [m.tool_call_id for m in tool_messages] == ["c0", "c1"]

    # 事件层同样只有两次工具执行，最后一条 tool_end 停在第 2 步
    tool_ends = [e for e in result.events if e.kind == "tool_end"]
    assert len(tool_ends) == 2
    assert tool_ends[-1].step == 2

    # 撞线那步"连开始都没有" —— 这是"孤儿消失"最直接的证据
    # （不写这一条的话，一个"invoke 了但没记 tool_end"的实现也能过上面所有断言）
    assert [e for e in result.events if e.kind == "tool_start" and e.step == 3] == []


def test_l2_orphan_side_effect_is_only_at_the_boundary() -> None:
    """对照：没撞上预算时，工具结果一定被模型读到 —— 孤儿只发生在边界上。

    没有这条对照，上面那个测试也可以被解读成"工具结果本来就不回填"。
    两条一起看才说得清：孤儿副作用是**边界现象**，不是常态。
    """
    counter = CountingTool()

    provider = ScriptedProvider(
        [
            assistant_tool_calls(ToolCall(id="c1", name="count", arguments={})),
            assistant_text("数完了"),
        ]
    )
    loop = AgentLoop(provider, ToolRegistry([counter]), max_steps=5)

    result = loop.run([user_message("数一次")])

    assert result.status == "ok"
    assert len(counter.calls) == 1
    # 第 2 次调用时，模型确实看见了上一次的工具结果
    second_messages, _ = provider.calls[1]
    assert any(m.role == "tool" for m in second_messages)


def test_m_last_step_sees_empty_tool_specs() -> None:
    """撞线那步传给 provider 的是空说明书 —— 这是孤儿消失的**因**。

    test_l 验的是果（工具没执行）；这条验的是因（模型压根没被给工具）。
    分开钉的理由：只验果的话，一个"给了工具但 invoke 前拦一道"的实现也能
    全绿 —— 那种实现照样在对模型撒谎，只是把谎话变成了事后不认账。
    """
    forever = [
        assistant_tool_calls(ToolCall(id=f"c{i}", name="count", arguments={})) for i in range(10)
    ]
    provider = ScriptedProvider(forever)
    loop = AgentLoop(provider, ToolRegistry([CountingTool()]), max_steps=2)

    loop.run([user_message("永动机")])

    _, tools_step1 = provider.calls[0]
    _, tools_step2 = provider.calls[1]
    assert len(tools_step1) == 1  # 非撞线步：照常给说明书
    assert tools_step2 == []  # 撞线步：撤走


# ---------------------------------------------------------------- M4 第 2 关：T1 插槽
def test_before_model_called_each_step_with_step_number() -> None:
    """每一步模型调用前都会调钩子，step 与 max_steps 同一套计数。

    钉两条：① 包括第 1 步 —— 入参允许带完整历史（续跑场景），
    第 1 步往往 token 水位最高，跳过它等于在最该压的时刻不压；
    ② 钩子收到的是**当时**的账本：第 2 次必须已含 assistant 和 tool。
    """
    provider = ScriptedProvider(
        [
            assistant_tool_calls(ToolCall(id="c1", name="add", arguments={"a": 1, "b": 2})),
            assistant_text("算完了"),
        ]
    )
    seen: list[tuple[int, list[str]]] = []

    def spy(step: int, messages: list[Message]) -> list[Message]:
        seen.append((step, [m.role for m in messages]))
        return messages

    loop = AgentLoop(provider, ToolRegistry([AddTool()]), before_model=spy)
    result = loop.run([user_message("算 1+2")])

    assert result.status == "ok"
    assert seen == [
        (1, ["user"]),
        (2, ["user", "assistant", "tool"]),
    ]


def test_before_model_rebinds_what_provider_and_result_see() -> None:
    """重新绑定：provider 实际收到的、RunResult 交出的，都是投影后的账本。

    账本派下钩子的返回值不是建议而是决定 —— 这条测试把"决定"钉在
    两个消费方上：模型侧（provider.calls）和出口侧（result.messages）。
    问题 1 的「不修改入参」不变量在挂钩子时依然成立。
    """
    provider = ScriptedProvider([assistant_text("看到了")])

    def rebind(step: int, messages: list[Message]) -> list[Message]:
        return [Message(role="user", content=f"[投影] {messages[0].content}"), *messages[1:]]

    loop = AgentLoop(provider, ToolRegistry([AddTool()]), before_model=rebind)
    initial = [user_message("原始输入")]
    result = loop.run(initial)

    seen_messages, _ = provider.calls[0]
    assert seen_messages[0].content == "[投影] 原始输入"
    assert result.messages[0].content == "[投影] 原始输入"
    # 重绑定只换 loop 内部的变量，调用方的入参原样
    assert initial[0].content == "原始输入"


def test_before_model_none_is_rejected() -> None:
    """钩子返回 None 直接 ValueError：重新绑定语义下 None 不是合法账本。

    静默收下 None 会让它一路走进 provider 内部才炸 —— 和空入参守卫
    同一个理由：错误必须死在现场。type: ignore 是故意的，
    模拟的就是"绕过类型检查的动态场景"。
    """

    def returns_none(step: int, messages: list[Message]) -> list[Message]:
        return None  # type: ignore[return-value]

    provider = ScriptedProvider([assistant_text("不会走到这")])
    loop = AgentLoop(provider, ToolRegistry([AddTool()]), before_model=returns_none)

    with pytest.raises(ValueError, match="before_model"):
        loop.run([user_message("hi")])


def test_before_model_step_one_receives_full_history() -> None:
    """续跑场景：第 1 步就收到完整历史，且当场压掉。

    run(initial_messages) 的入参就是历史 —— 若照抄 waku 的
    "第 2 次迭代才开始压"，这个场景永远压不到（它只有 1 次调用）。
    """
    history = [
        user_message("第一轮问题"),
        Message(role="assistant", content="第一轮回答"),
        user_message("第二轮问题"),
    ]
    provider = ScriptedProvider([assistant_text("看到了")])
    seen: list[tuple[int, list[str]]] = []

    def compact(step: int, messages: list[Message]) -> list[Message]:
        seen.append((step, [m.role for m in messages]))
        return [messages[-1]]  # 只留最后一条

    loop = AgentLoop(provider, ToolRegistry([AddTool()]), before_model=compact)
    result = loop.run(history)

    assert result.status == "ok"
    assert seen == [(1, ["user", "assistant", "user"])]
    # provider 只看到投影后的 1 条
    seen_messages, _ = provider.calls[0]
    assert len(seen_messages) == 1
    assert seen_messages[0].content == "第二轮问题"


# ------------------------------------------------- T3/T6 观测点 on_message
def test_on_messages_reports_only_loop_produced() -> None:
    """只报 loop 自己 append 的：入参里的 user / assistant 一律不触发。

    入参特意放一条 assistant —— 只给两条 user 的话，一个「跳过
    role=user 的入参」的错误实现也能过，钉不住「入参一律不报」。
    回调里记下当时的模型调用次数，同时钉住「立即调，不攒批」：
    assistant #1 和 tool 都发生在第 2 次模型调用之前。
    """

    call = ToolCall(id="c1", name="count", arguments={})
    provider = ScriptedProvider([assistant_tool_calls(call), assistant_text("好了")])
    seen: list[tuple[str, int]] = []

    def on_message(message: Message) -> None:
        seen.append((message.role, len(provider.calls)))

    loop = AgentLoop(provider, ToolRegistry([CountingTool()]), on_message=on_message)
    result = loop.run(
        [
            user_message("上一轮"),
            Message(role="assistant", content="上一轮的回答"),
            user_message("继续"),
        ]
    )

    assert result.status == "ok"
    assert seen == [("assistant", 1), ("tool", 1), ("assistant", 2)]


def test_on_message_exception_propagates() -> None:
    """钩子抛的异常从 run() 冒出来，且死在回调点：工具没跑、模型没再调。

    落盘回调失败宁可 run 死 —— 与 before_model 同一哲学。
    """
    call = ToolCall(id="c1", name="count", arguments={})
    provider = ScriptedProvider([assistant_tool_calls(call), assistant_text("好了")])
    tool = CountingTool()
    seen: list[Message] = []

    def on_message(message: Message) -> None:
        seen.append(message)
        raise RuntimeError("落盘失败")

    loop = AgentLoop(provider, ToolRegistry([tool]), on_message=on_message)
    with pytest.raises(RuntimeError, match="落盘失败"):
        loop.run([user_message("继续")])

    assert [m.role for m in seen] == ["assistant"]
    assert len(provider.calls) == 1  # 第 2 次模型调用没发生
    assert tool.calls == []  # 工具执行在回调之后，没跑到

# ------------------------------------------------- T4 观测点 should_stop

def test_should_stop_fires_before_tool_execution() -> None:
    """返回非空理由时当场 ok/stopped 收工：本步工具零执行，后续模型零调用。"""
    call = ToolCall(id="c1", name="count", arguments={})
    provider = ScriptedProvider([assistant_tool_calls(call), assistant_text("不会走到这")])
    tool = CountingTool()

    def stop_now(step: int, response: LLMResponse, messages: Sequence[Message]) -> str | None:
        return "连续同参，熔断"

    loop = AgentLoop(provider, ToolRegistry([tool]), should_stop=stop_now)
    result = loop.run([user_message("开始")])

    assert result.status == "ok"
    assert result.stop_reason == "stopped"
    assert result.final_text == ""
    assert result.steps == 1
    assert result.error == "连续同参，熔断"
    assert tool.calls == []  # 拦在副作用之前：工具一次没跑
    assert len(provider.calls) == 1  # 第 2 步模型没调
    assert [e.kind for e in result.events] == ["model"]  # 事件不虚胖

def test_should_stop_none_or_empty_continues() -> None:
    """返回 None 或空串都不停；且 end_turn 步已经在前面收工，不会问到 should_stop。"""
    call1 = ToolCall(id="c1", name="count", arguments={})
    call2 = ToolCall(id="c2", name="count", arguments={})
    provider = ScriptedProvider(
        [assistant_tool_calls(call1), assistant_tool_calls(call2), assistant_text("搞定")]
    )
    tool = CountingTool()
    answers: list[str | None] = [None, ""]
    called_steps: list[int] = []

    def keep_going(step: int, response: LLMResponse, messages: Sequence[Message]) -> str | None:
        called_steps.append(step)
        return answers[step - 1]

    loop = AgentLoop(provider, ToolRegistry([tool]), should_stop=keep_going)
    result = loop.run([user_message("开始")])

    assert result.status == "ok"
    assert result.stop_reason == "end_turn"
    assert result.final_text == "搞定"
    assert result.steps == 3
    assert len(tool.calls) == 2
    assert called_steps == [1, 2]  # 第 3 步是 end_turn，不调 should_stop

def test_should_stop_receives_step_response_and_live_messages() -> None:
    """第 2 步触发时，钩子看到的是当时的账本。

    已含第 1 步的 assistant+tool，以及本步刚 append 的 assistant ——
    钉住调用点在 append 之后、工具循环之前。
    """
    call1 = ToolCall(id="c1", name="count", arguments={})
    call2 = ToolCall(id="c2", name="count", arguments={})
    provider = ScriptedProvider([assistant_tool_calls(call1), assistant_tool_calls(call2)])
    tool = CountingTool()
    seen: list[tuple[int, str, list[str]]] = []

    def stop_on_step_two(
        step: int, response: LLMResponse, messages: Sequence[Message]
    ) -> str | None:
        seen.append((step, response.stop_reason, [m.role for m in messages]))
        return "第二步够了" if step == 2 else None

    loop = AgentLoop(provider, ToolRegistry([tool]), should_stop=stop_on_step_two)
    result = loop.run([user_message("查一下")])

    assert result.status == "ok"
    assert result.stop_reason == "stopped"
    assert result.steps == 2
    assert result.error == "第二步够了"
    assert seen == [
        (1, "tool_use", ["user", "assistant"]),
        (2, "tool_use", ["user", "assistant", "tool", "assistant"]),
    ]
    assert len(tool.calls) == 1  # 第 1 步跑了，第 2 步被拦下

def test_should_stop_exception_propagates() -> None:
    """钩子抛的异常不吞、不转 failed/error，且当场中断不跑工具。"""
    call = ToolCall(id="c1", name="count", arguments={})
    provider = ScriptedProvider([assistant_tool_calls(call), assistant_text("不会走到这")])
    tool = CountingTool()

    def broken_policy(step: int, response: LLMResponse, messages: Sequence[Message]) -> str | None:
        raise RuntimeError("策略崩了")

    loop = AgentLoop(provider, ToolRegistry([tool]), should_stop=broken_policy)
    with pytest.raises(RuntimeError, match="策略崩了"):
        loop.run([user_message("开始")])

    assert len(provider.calls) == 1
    assert tool.calls == []


def test_should_stop_wins_over_max_steps_at_the_last_step() -> None:
    """撞线那步同时命中 should_stop：报 stopped，不报 max_steps。

    2026-11-28 §五 拍板。这条优先级是 should_stop 能「救场」的唯一理由 ——
    若 stopped 输给 max_steps，政策就永远无法把一次将要失败的 run 判成成功。
    实现上它成立是因为 should_stop 排在工具循环之前，第 N 步（撞线的那步）
    照样会被问到；问题 5 撤走撞线步的工具说明书之后，这条更关键。
    """
    call = ToolCall(id="c1", name="count", arguments={})
    provider = ScriptedProvider([assistant_tool_calls(call) for _ in range(2)])
    tool = CountingTool()

    def stop_at_last(step: int, response: LLMResponse, messages: Sequence[Message]) -> str | None:
        return "够了" if step == 2 else None

    loop = AgentLoop(
        provider, ToolRegistry([tool]), max_steps=2, should_stop=stop_at_last
    )
    result = loop.run([user_message("开始")])

    assert result.stop_reason == "stopped"  # 不是 max_steps
    assert result.status == "ok"  # 不是 failed
    assert result.steps == 2
    assert result.error == "够了"
    assert len(tool.calls) == 1  # 第 1 步跑了；第 2 步被拦，工具零执行
