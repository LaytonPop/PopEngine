"""循环体：一次 agent run 的全部控制流。

一处判断，一条回边，三个出口 —— 整台引擎就这么大：
    看 stop_reason 分岔（end_turn 收工 / unknown 止损 / 其余去调工具）
    调完工具带着结果绕回 provider.chat
    出口只有 ok、failed(error)、failed(max_steps) 三种

M1 时的约束是「不加日志、不加事件」；M2 的 c 轮解冻了这一条：
现在每一步都会产出 `StepEvent`（见 types.py），攒在 `events` 里随 RunResult 交出去。
**loop 只负责"发生了什么"，序列化成 jsonl 是脚本的事** —— 它不认识文件，也不认识 JSON。

契约边界：types.py / llm/ / tools/ 是对外契约，改它们要说明理由。
`docs/history/M1-任务书.md` 是当时的作业书，已完成，留作记录。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from pop_engine.llm import LLMProvider
from pop_engine.tools import ToolRegistry
from pop_engine.types import LLMResponse, Message, RunResult, StepEvent

type BeforeModel = Callable[[int, list[Message]], list[Message]]
"""T1 插槽的类型：`(step, messages) -> messages`。

M4 第 2 关定形。三个决定都写进了 `run()` 的 docstring（插槽一节）：
账本派重新绑定、每步都调包括第 1 步、返回 None 直接拒绝。
"""

type OnMessage = Callable[[Message], None]
"""T3/T6 插槽的类型：`(message) -> None`。

账本写入回调：会话持久化（账本）逐条落盘 thread.jsonl、断点续跑。
语义在 `run()` 的 docstring（观测点一节）—— 只报 loop 自己 append 的消息。
"""

type ShouldStop = Callable[[int, LLMResponse, Sequence[Message]], str | None]
"""T4 插槽的类型：`(step, response, messages) -> reason | None`。

循环熔断 / 策略早停：除 `max_steps` 硬上限外，按内容或状态决定整轮 run
停不停（补的是「④ 停不下」那个洞）。返回非空理由就收工，`None` / `""` 继续。
`messages` 是 `Sequence`（只读）而不是 `list` —— 它只做判断，不许改账本；
想改账本是 T1 `before_model` 的事。
"""



def _elapsed_ms(started: float) -> float:
    """从 started 到现在过了多少毫秒，保留两位小数。

    用 perf_counter 不用 time()：前者是单调时钟，不受系统改时间/对时影响；
    后者可能往回跳，算出来的耗时会是负数。计量一律用单调时钟。
    """
    return round((time.perf_counter() - started) * 1000, 2)


class AgentLoop:
    """一次 agent run。

    刻意是"无状态对象"：`max_steps` 这类配置放构造器，**运行状态只活在 run() 里**。
    好处是同一个 loop 可以被连续 run 很多次而不会串味 —— M3 的 graph 引擎
    会反复调用它，这一点是前提。
    """

    def __init__(
        self,
        provider: LLMProvider,
        tools: ToolRegistry,
        *,
        max_steps: int = 8,
        before_model: BeforeModel | None = None,
        on_message: OnMessage | None = None,
        should_stop: ShouldStop | None = None,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps 必须至少为 1")
        self.provider = provider
        self.tools = tools
        self.max_steps = max_steps
        self.before_model = before_model
        self.on_message = on_message
        self.should_stop = should_stop

    def run(self, initial_messages: Sequence[Message]) -> RunResult:
        """跑完一轮，返回结局。

        必须满足的四件事（就是那 4 个测试）：
          A. 模型一次就结束 → status="ok"，final_text=模型的话，steps=1
          B. 模型要工具 → 工具结果按 tool_call_id 回填成 role="tool" 消息，
             再喂回模型；顺序不能错
          C. 模型一直要工具 → 到 max_steps 停，status="failed"，
             stop_reason="max_steps"，模型调用次数绝不超过 max_steps
          D. 模型抛异常 → 不往上冒，status="failed"，stop_reason="error"，
             error 里带上异常信息，已积累的 messages 保留

        ── 入参形状（2026-11-28，M4 第 1 关 T0）──

        参数是**完整现场**，不是"一句话"：`run` 不构造任何消息，连 user 都不造。
        调用方负责把该说的话放进去 ——

            首轮    run([Message(role="user", content="查这个仓库")])
            续聊    run([*上次.messages, Message(role="user", content="第二个文件呢")])
            续跑    run(上次.messages)      ← 原样送回，末尾是还没人读的 tool

        **末尾必须是模型还没消费过的东西**：一条 `role="user"`，或一批没读的
        `role="tool"`。旧版本靠 `messages[0]` 是不是 user 来判"起点对不对"，
        现在那个保证没有了 —— 换成了这条更弱也更准的。

        `run` **不校验**入参合法性（历史合不合法归 session 层，见 M4 第 3 关），
        只挡一种情况：空入参。空的时候 `to_wire([])` 会静默返回 `[]`，
        一路无声地发出去，直到 API 那边 400 —— 静默的空比当场报错难查得多。

        `messages = list(initial_messages)` 那一步也不是顺手写的：它是
        「不修改入参」这条不变量的**唯一实现**（调用方传进来的 list 跑完不变）。

        ── T1 插槽：before_model（2026-11-29，M4 第 2 关）──

        每一步模型调用前都会调它，签名 `(step, messages) -> messages`，
        **包括第 1 步**。`step` 与 `max_steps` 同一套计数（1 起）。

        账本派语义：**返回值就是新账本**，循环 `messages = 返回值` 重新绑定，
        不是建议，是决定。「能压」跟「不是第 1 步」是两回事 —— `run` 允许
        续跑时入参带完整历史，第 1 步往往正是 token 水位最高的时刻
        （waku 的 trim 跳过第 1 步是因为它的 session 已经预折叠过，
        我们不预折叠，所以不能照抄）。什么时候压归钩子判（水位），
        loop 只保证每一步都给机会。

        返回 `None` 直接 `ValueError`：重新绑定语义下 None 不是合法账本，
        静默收下会让它一路走到 provider 内部才炸 —— 和空入参守卫同一理由。

        钩子抛的异常**不吞、不转**（不进 provider.chat 那个 try）：
        模型调用失败是引擎可建模的失败（转 failed/error），
        投影函数炸是调用方代码炸，替它翻译等于掩盖现场。

        这个插槽在 LVP 里是**投影函数**（P）：它决定"这一步发什么"，
        不动账本的证据 —— 证据在 `events`（M2 起累积），M4 第 3 关
        `on_message` 落盘后在线程文件里。不挂钩子时零侵入，
        行为与没有这个插槽逐字节一致。

        ── T3/T6 观测点：on_message（2026-11-30，M4 第 1 关）──

        只报告 loop 自己 append 的消息（assistant 回复、tool 结果），
        append 之后立刻调，不攒批。**连本次的 user 输入都不触发**：
        user 是调用方造的，调用方自己落盘；入参里的历史更不触发。
        一句话：loop 只报告自己生产的东西。

        它是账本写入回调 —— 第 3 关的 SessionStore 挂在它身上实现逐条
        落盘。压缩不走这条通道：压缩是替换不是追加，第 4 关自有出路。

        钩子抛异常**不吞、不转**：与 before_model 同一哲学，引擎不替
        调用方翻译失败。挂上去的多半就是落盘回调，静默吞掉 = 账本缺了
        一行还假装完整 —— 账本撒谎比 run 崩溃可怕。

        不挂钩子时零侵入，行为与没有这个插槽逐字节一致。

        ── T4 插槽：should_stop（2026-11-30，M4 第 1 关）──

        签名 `(step, response, messages) -> str | None`。返回**非空理由**就当场
        收工（`ok/stopped`），返回 `None` 或 `""` 继续跑。

        **位置是它的全部意义：拦在唯一有副作用的那一刻之前。** 调用点在模型
        回复 append 之后、工具循环之前 —— 放错位置（比如挪到工具之后），
        「拦」就退化成「事后通知」，工具已经跑完才喊停，副作用收不回来。
        graph 那边写过同一句话：护栏必须在跑节点之前。

        **只在 `tool_use` 步被问到**：`end_turn` 和 `unknown` 在前面的分支里
        已经收工了，走不到这里。也就是说它管的是「还要不要再做一批动作」，
        不是「模型说完了没有」。

        **`stopped` 配 `ok`，不是 `failed`。** 正常结束有两种宣告者 ——
        模型（end_turn）和政策（should_stop），两者都是 ok；失败只有一种：
        没人喊停、被硬护栏拦下（异常 / unknown / max_steps）。这条也是
        「撞线那步同时命中 should_stop 时报 stopped」能成立的前提：如果
        stopped 恒等于 failed，把 failed/max_steps 换成 failed/stopped
        只是换标签，政策就救不了场了。

        **理由字符串放在 `RunResult.error` 里**（复用字段，不加新字段）。
        `stopped` 下它的语义是「政策给的理由」，不是异常信息 —— 读的人要
        靠 `stop_reason` 判断这是哪一种。

        `messages` 参数是 `Sequence`（只读）：判停不需要改账本，想改走 T1。
        钩子抛异常**不吞、不转**：不在 `provider.chat` 那个 try 里，
        策略代码炸了就是炸了 —— 与另外两个插槽同一哲学。

        不挂钩子时零侵入，行为与没有这个插槽逐字节一致。

        ── 预算语义（2026-11-12 钉死；2026-12-02 补撞线禁工具）──

        `max_steps` 限的是**模型调用次数**，不是"成功次数"。第 N 次调用是
        **合法调用**，它跟前面 N-1 次没有任何区别。所以：

          · 第 N 次调用返回 end_turn  → **成功**。
            不是"end_turn 打赢了 max_steps"——根本没有两条规则在抢，
            是这次调用正当且答完了，没有理由判它失败。预算耗尽限制的是
            第 N+1 次，而它压根没发生。
          · 第 N 次调用返回 tool_use   → 失败（failed/max_steps），**工具零执行**。
            第 N 步不给工具说明书（`step_specs = tool_specs if step < max_steps
            else []`），所以模型本来就不该要；真要了（训练惯性 / 违抗），引擎
            也不执行 —— 孤儿副作用（工具跑了、结果没人读）在 M4 第 1 关问题 5
            被消灭，`test_l` 从"钉住缺陷"改成了"钉住缺陷已消失"。
            M5 的"重跑会不会执行两遍"那问，起点因此从"必然发生"变成"不会发生"。
          · 第 N 次调用抛异常 / 返回 unknown → 失败（error），不是"预算用完"。

        **撞线那步的语义是"收官"，不是"再来一批"**：撤走工具说明书后，它只能
        用手头信息作答 —— 要么 `end_turn`（ok），要么被 `should_stop` 判停
        （ok/stopped）。"预算耗尽"因此从必然失败变成一次真正的收尾机会。

        **不要把这个结论泛化成"正常结束永远优先于所有护栏"。** 权限拒绝、
        用户中断、成本上限的检查时机和语义都不一样，各有各的规则，不能
        往同一张排序表里塞。这里只说了 end_turn 和步数预算这一对。

        ── 交出去的那份现场（2026-11-28）──

        `RunResult.messages` 是**到这次 run 结束为止的完整现场**，不是"本次新增"：
        传进来的那部分原样在里面，后面接本次产生的。恢复要用的就是它，整份存整份喂。
        所以别拿 `len(result.messages)` 当工作量看 —— 那不是进度条。

        `steps` 则只算**本次**的模型调用次数，不跨 run 累计。两句话是一对：
        现场是累积的，计数是本轮的。

        Q&A&sum:
            一个完整的数据模型包括：模型返回结果，用户传入的信息，工具返回结果

        """
        if not initial_messages:
            raise ValueError("initial_messages 不能为空：run 不再替你造 user 消息")
        messages = list(initial_messages)

        # 工具在一次 run 里不变，完整说明书只算一次。
        # 提到循环外不只是省几个列表推导 —— 它钉死了一件事：除撞线那步外，
        # 每一步看到的说明书来自同一份快照，不会中途变脸。
        tool_specs = self.tools.specs()

        # 事件只在这里攒，序列化不归 loop 管 —— 它不认识 JSON，也不认识文件。
        # 换 stdout / SQLite / 远端：改的永远是消费方，这个文件不用动。
        events: list[StepEvent] = []

        for step in range(1, self.max_steps + 1):
            started = time.perf_counter()

            # T1 插槽：账本交出去，投影后的回来。重新绑定（messages = 返回值）
            # 是账本派的全部实现 —— 语义、None 拒绝、异常不吞的理由都在
            # run() docstring 的插槽一节，那里是权威，这里不重复。
            if self.before_model is not None:
                projected = self.before_model(step, messages)
                if projected is None:
                    raise ValueError(
                        "before_model 返回了 None：重新绑定语义下返回值就是新账本，"
                        "不操作请原样返回 messages，不能返回 None"
                    )
                messages = projected

            # 撞线那步撤走说明书：模型没有工具可要，就不会产生"执行了却没人读"
            # 的孤儿结果。空列表是安全的 —— provider 那边是 `if wire_tools:`，
            # 不会发出非法的 "tools": []。语义详见 run() docstring 的预算语义一节。
            step_specs = tool_specs if step < self.max_steps else []

            try:
                response = self.provider.chat(list(messages), step_specs)
            except Exception as exc:
                # 失败也要记：不然"这次 run 花了多久才炸"就无从谈起。
                events.append(
                    StepEvent(
                        kind="model",
                        step=step,
                        duration_ms=_elapsed_ms(started),
                        error=f"{type(exc).__name__}:{exc}",
                    )
                )
                return RunResult(
                    status="failed",
                    stop_reason="error",
                    final_text="",  # 没拿到回复，自然没有最终文本
                    messages=tuple(messages),
                    steps=step,
                    error=f"{type(exc).__name__}:{exc}",
                    events=tuple(events),
                )

            events.append(
                StepEvent(
                    kind="model",
                    step=step,
                    stop_reason=response.stop_reason,
                    duration_ms=_elapsed_ms(started),
                )
            )

            # 先记录模型的请求，再记录工具的结果，保证结果有对应得到请求，先请求后结果的原因是因为
            messages.append(response.message)
            if self.on_message is not None:
                self.on_message(messages[-1])

            if response.stop_reason == "end_turn":
                return RunResult(
                    status="ok",
                    stop_reason="end_turn",
                    final_text=response.message.content,
                    messages=tuple(messages),
                    steps=step,
                    error=None,
                    events=tuple(events),
                )

            # unknown 也是终点：它是「模型合法地以我们没建模的原因停下」
            # （length 被截断 / content_filter 被拦）。这种响应的 tool_calls
            # 一定是空的，若放它往下走，for 一次不跑、同一响应再绕一圈，
            # 会把整个预算烧完而 error 还是 None。
            if response.stop_reason == "unknown":
                return RunResult(
                    status="failed",
                    stop_reason="error",
                    final_text="",
                    messages=tuple(messages),
                    steps=step,
                    error=f"模型以未建模的原因停下（stop_reason=unknown），第 {step} 步中止",
                    events=tuple(events),
                )

            # T4 插槽：拦在工具循环之前 —— 这是全 run 里唯一有副作用的那一刻，
            # 放它后面「拦」就变成「事后通知」。语义详见 run() docstring 的 T4 一节。
            if self.should_stop is not None:
                reason = self.should_stop(step, response, messages)
                if reason:
                    return RunResult(
                        status="ok",
                        stop_reason="stopped",
                        final_text="",
                        messages=tuple(messages),
                        steps=step,
                        error=reason,
                        events=tuple(events),
                    )

            # 撞线那步已经撤走了工具说明书。模型若仍然要工具（训练惯性 / 违抗），
            # 不执行、不留孤儿：直接按预算耗尽收工。
            # 放在 should_stop 之后是有意的 —— 政策有权先救场（问题 4 的优先级），
            # 政策不喊停，才轮到"模型违抗禁工具"这条兜底。
            if step == self.max_steps and response.message.tool_calls:
                return RunResult(
                    status="failed",
                    stop_reason="max_steps",
                    final_text="",
                    messages=tuple(messages),
                    steps=step,
                    error=f"超过 max_steps={self.max_steps} 步仍未结束",
                    events=tuple(events),
                )

            # 工具失败也会返回 ToolResult，这里不需要额外的 try/except
            for call in response.message.tool_calls:
                # start / end 两条：中途没有可观测点（无流式、无异步），
                # 但"开始了没有结束"这件事能在日志里显形（比如进程被 kill）。
                events.append(
                    StepEvent(
                        kind="tool_start",
                        step=step,
                        tool_name=call.name,
                        tool_call_id=call.id,
                    )
                )
                started_tool = time.perf_counter()
                result = self.tools.invoke(call)
                events.append(
                    StepEvent(
                        kind="tool_end",
                        step=step,
                        tool_name=call.name,
                        tool_call_id=result.tool_call_id,
                        # is_error 造出来之后一直没人读过，这里是第一个消费方
                        is_error=result.is_error,
                        duration_ms=_elapsed_ms(started_tool),
                    )
                )
                messages.append(
                    Message(
                        role="tool",
                        content=result.content,
                        tool_call_id=result.tool_call_id,
                        name=call.name,
                    )
                )
                if self.on_message is not None:
                    self.on_message(messages[-1])
        # 最后一轮的工具仍会执行，但不会再发起超出预算的模型调用
        return RunResult(
            status="failed",
            stop_reason="max_steps",
            final_text="",
            messages=tuple(messages),
            steps=self.max_steps,
            error=f"超过 max_steps={self.max_steps} 步仍未结束",
            events=tuple(events),
        )
