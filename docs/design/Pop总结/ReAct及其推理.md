# ReAct 及其推理：PopEngine 到底算不算 ReAct

> 起因：2026-11-30 的疑问 ——「我这个引擎是不是没用 ReAct？那它用了什么架构？」
> 答案一句话：**用了 ReAct 的骨架（控制流），没用它的文本协议（`Thought` / `Action` / `Observation` 的解析）。**
>
> 词汇表以 [67335.md](67335.md) 为准；「七格」的判定沿用 [popengine-in-seven-grids.html](html/popengine-in-seven-grids.html)（2026-11-24）。
> 那份 HTML 的结论不变，只是代码已经从 `graph.py` 拆成 `graph/` 包，`provider.complete` 也已改名 `provider.chat`。

---

## 一、结论：不是「没用」，是「用了另一版」

| 说法 | 对不对 | 精确说法 |
| --- | --- | --- |
| 「我没用 ReAct」 | ❌ | 用了它的控制流 |
| 「我用了 ReAct」 | ⚠️ 半对 | 用的是 function-calling 版，不是论文的文本协议版 |
| 「我没实现 ReAct 的提示词协议」 | ✅ | 这是最准确的一句 |

按 [67335.md](67335.md) 的七架构表：**`loop.py` 是第 2 格（ReAct）**，不是第 1 格，也不是第 3 格。

---

## 二、论文版 vs 现码：差在哪

| 环节 | 2022 论文版 ReAct | PopEngine 现码 |
| --- | --- | --- |
| Reason（想） | 模型输出 `Thought: ...` 文本 | `content` + `tool_calls` 的组合，**能推出来，但没有独立位置** |
| Action（做） | 文本 `Action: search[...]`，代码正则解析 | 结构化 `tool_calls` |
| Observation（看） | 文本 `Observation: ...` 拼回 prompt | `role="tool"` 消息 |
| 控制流 | 想 → 做 → 看 → 再想 | 形状相同，**交错粒度不同**：论文 1 比 1，现码 k 比 1 |

两行都要说准，分开记：

**Reason 那行。** 不是「没有字段」，是**没有独立位置**。两种情形，各自的现状不同：

| 情形 | 现状 | 要什么 |
| --- | --- | --- |
| `content` 是「想」还是「答」 | **能推出来**：`content` 非空且 `tool_calls` 非空 = 想法；`tool_calls` 为空 = 结论 | 不用新字段，用现成的组合 |
| provider 原生的 thinking | **收到过，被扔了**：两个 fixture 都有 `reasoning_content`，`grep -rn reasoning src/` 零命中 | 一个位置 |

第二种情形更值得写进本文：`from_wire` 走白名单取键，把 provider 的思考挡在门外。**这不是漏建模，是一处刻意的过滤** —— 白名单是为了不让脏字段流进循环。

**控制流那行。** 「一模一样」过强。论文版是 1 比 1 交错：做一次、看一次、再想。现码是 k 比 1：模型一次给出 N 个 `tool_calls`，N 条结果一起回填，**中间没有再想的机会**。

后果具体在 `loop.py:254`：`invoke` 永远返回 `ToolResult`、不抛异常，所以一批里第 1 个失败，第 2 个照跑。这是**孤儿副作用的缩小版** —— 动作已经发生，而能改变决定的信息还没回来。

现码骨架（`src/pop_engine/loop.py`）：

```text
for step in range(1, self.max_steps + 1):               # :166
    response = self.provider.chat(messages, tool_specs) # :182
    if response.stop_reason == "end_turn": ...          # 出口一
    for call in response.message.tool_calls:            # :242
        result = self.tools.invoke(call)
        messages.append(Message(role="tool", ...))      # :266
```

文件头第 5 行自己写着：「调完工具带着结果绕回 `provider.chat`」—— 这一句就是 ReAct 的定义。

`grep -n "ReAct\|Thought" src/` → **零命中**。所以「没用 ReAct」的直觉来自这里：代码里没有它的名字，也没有它的协议。

---

## 三、「推理」在哪：引擎能证明的只有决策

文件名的另一半。诚实的边界是：

- **引擎不产生推理，只承载推理的结果。** 模型思考的过程发生在生成 assistant message 的时候，`loop.py` 不解析它、不单独保存它。
- 但要说清一件事：provider 的原生思考**进来过**。两个 fixture 里都有 `reasoning_content`，是 `from_wire` 的白名单把它挡在了门外 —— 这是**过滤**，不是没收到（详见 §二 那张表的第二行）。
- 引擎能证明的决策痕迹只有两样：`tool_calls`（下一步做什么）和 `stop_reason`（停不停）。
- 如果模型在 `tool_calls` 之外还输出了文字，它躺在 `Message(role="assistant").content` 里 —— **原文在账本里，语义不在引擎里**。
- `StepEvent` 的字段里也没有 `thought`：白名单只有 9 个（红线见 [`事件设计.md`](../事件设计.md)）。

所以：

> **这个引擎实现了「推理之后的决策」，没有实现「推理本身」。**
> 说它「做了 ReAct 式推理」要加限定：推理归模型，ReAct 归控制流。

这也解释了为什么目前做不了 Reflexion：没有独立的反思步骤，也没有把反思写回账本的机制（`before_model` 可以手工模拟，但引擎不提供这个语义）。

---

## 四、这个引擎实际用了什么架构

**不是一个架构，是两层 + 一个横切面：**

```text
Graph/Workflow（第 7 格）              graph/engine.py
  └─ 节点里放 loop（agent_node.py:53）
       └─ ReAct（第 2 格）             loop.py
横切：harness 的 ③④ 补丁（⑤ 还欠着）
```

| 层 | 格 | 谁决定下一步 | 代码 |
| --- | --- | --- | --- |
| 外层 | 第 7 格 Graph/Workflow | `router(state)`，普通函数 | `graph/engine.py:185` |
| 内层 | 第 2 格 ReAct | 模型，每圈重问 | `loop.py:166` |

缝合点：`agent_node.py:53` 的 `result = loop.run([...])` —— graph 的一个节点里跑一整轮 ReAct。这就是「图包裹循环」，不是「图替换循环」。

**关键的边界**（`graph/engine.py:16`）：

> `router 是普通函数，不许在 router 里问模型 —— 一问，graph 就退化成 ReAct。`

所以两层的分工是：**模型判断「事实」，代码判断「流程」。**

---

## 五、七格里不是哪些

| 架构 | 为什么不是 |
| --- | --- |
| Single Agent | 工具结果回填后还要再问模型，是多轮，不是一问一答 |
| Plan & Execute | 没有独立 planner；路线是每圈现编的，不是先规划后执行 |
| Multi-Agent | 单角色，没有分工 |
| Router + Skill | `router` 选的是节点，不是「用哪套方法」；技能都挂在同一个工具注册表上 |
| Blackboard | `state` 是共享 dict，有第 6 格的**形状**；但串行、单角色、router 不许问模型 —— 停在黑板的门口 |

---

## 六、六个洞里补了哪些

ReAct 本身的账（[67335.md](67335.md)）：补 ① 不知道，新欠 ④ 停不下 · ② 做不对。PopEngine 还了多少：

| 洞 | 补丁 | 状态 |
| --- | --- | --- |
| ① 不知道 | loop + 工具（`list_dir` / `read_file`），允许边跑边查 | ✅ |
| ② 做不对 | `ToolSpec` schema + `from_wire` 强校验 | ✅ 一部分 |
| ③ 看不见 | `StepEvent`（model / tool_start / tool_end） | ✅ |
| ④ 停不下 | `max_steps` + 三个出口 | ✅ 一部分（`should_stop` 未做） |
| ⑤ 收不回 | 权限门 / 幂等 | ⬜ 不在仓库；M4 第 2 关才开始 |

一句话：**PopEngine = ReAct + ③④ 两块补丁，外面再套一层 Graph/Workflow。⑤ 的补丁还没进引擎。**

（这句沿用 `popengine-in-seven-grids.html` §C 的原话，只把「`graph.py`」换成了「Graph/Workflow」。）

---

## 七、面试怎么说

**30 秒版**：

> 我的引擎是两层：外层是 Graph/Workflow，节点之间的边由普通函数 router 决定；内层是 ReAct 循环，每个节点里模型自己想一步、调一次工具、看结果再想。区别在于我没用 ReAct 论文的文本协议 —— `Thought` / `Action` / `Observation` 全靠解析文本；我用的是原生 function calling，Action 是 `tool_calls`，Observation 是 `role="tool"` 消息。

**追问「那你和论文版到底差在哪」**（主动交代，别等人问）：

> 差两处，都是我自己知道的偏差。
>
> 一是粒度。论文是 1 比 1 交错 —— 做一次、看一次、再想。我是批量：一次给出 N 个调用，N 条结果一起回填，中间没有再想的机会。代价是批次里前一个失败了，后面照跑，因为我这一层把工具结果统一成 `ToolResult`，不抛异常。
>
> 二是原生的思考。解析层走白名单取键，provider 发来的 `reasoning_content` 被过滤掉了。所以不是我建模不全，是我明确选择只保留三种块：文本、调用、结果 —— 白名单是为了不让脏字段流进循环。

**追问「那你的推理在哪」**：

> 推理在模型里，引擎不解析。引擎能证明的是决策：调了哪个工具、为什么停。想要可审计的推理，得另外落原文，那是 M4 第 3 关 `on_message` 的事。

**追问「为什么不做 Plan & Execute」**：

> 这份实现里没有独立 planner，路线每圈现编。要不要加是另一个决定，不在本文范围 —— 按 67335.md 的判法，计划先定换来的是「长任务想得过来」，代价是「计划错就错到底」。

---

## 八、怎么在代码里验证

以下命令在 Windows PowerShell 下验证；Git Bash 的等价写法是 `grep -rn`。

```powershell
# 1. 没有 ReAct 文本协议
Select-String -Path src\pop_engine\*.py,src\pop_engine\graph\*.py -Pattern "ReAct","Thought"

# 2. 有 ReAct 控制流：看循环与回填
Select-String -Path src\pop_engine\loop.py -Pattern "for step","provider.chat","tool_calls","role=.tool"

# 3. 图包裹循环
Select-String -Path src\pop_engine\graph\agent_node.py -Pattern "loop.run"

# 4. router 不问模型
Select-String -Path src\pop_engine\graph\engine.py -Pattern "不许在 router 里问模型"
```

第 1 条期望无输出；第 2–4 条期望各有命中。

---

## 九、这份文件不回答什么

- 不回答 ReAct 好不好 —— 评判用 67335.md 的三板斧：补哪个洞、把哪个「不可靠」变成「可测」、假设决策器有多强
- 不回答 Plan & Execute 要不要做（当前没有计划）
- 不回答 Reflexion / 反思机制怎么落地（没有反思步骤，也不在 M4 四关里）
- 不回答上下文压缩与记忆（M4 第 4 关 + L2 还没开工的部分）
