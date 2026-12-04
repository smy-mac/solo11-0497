# 道路光环境验收与住户窗面复核台

`roadlight` 是供道路照明养护班、夜巡员和社区协调员使用的离线 SQLite 台账。仓内配光、路网、窗面、仪表和回执均为合成数据，判据仅用于软件演示。运行需要 Python 3.11 或更新版本及其标准库。从仓库根目录可直接执行所有命令。可用 `python3 -B -m pip install --no-build-isolation --no-index .` 离线安装。

## 运行

```bash
D=$(mktemp -d /tmp/roadlight.XXXXXX)
python3 -B -m roadlight --help
python3 -B -m roadlight 验收 --db "$D/road.sqlite" --夹具 roadlight/fixtures/survey-normal.json
python3 -B -m roadlight 调光 --db "$D/light.sqlite" --夹具 roadlight/fixtures/lighting-normal.json
python3 -B -m roadlight 调光 --db "$D/trial.sqlite" --夹具 roadlight/fixtures/trial-two-point.json
python3 -B -m roadlight 试查 --db "$D/trial.sqlite" --试调 两点试调
python3 -B -m roadlight 试诊 --db "$D/trial.sqlite" --申请 roadlight/fixtures/trial-application.json --受理时刻 2026-01-02T20:40:00+08:00
python3 -B -m roadlight 投诉 --db "$D/case.sqlite" --夹具 roadlight/fixtures/complaint-normal.json
python3 -B -m roadlight 演示 --db "$D/demo.sqlite"
python3 -B -m roadlight 审计 --db "$D/demo.sqlite"
python3 -B -m roadlight 时点 --db "$D/demo.sqlite" --业务时刻 2026-01-02T21:50:00+08:00 --截至序号 54
python3 -B -m roadlight 历史 --db "$D/demo.sqlite" --窗面 窗一 --灯位 A --业务时刻 2026-01-02T22:03:00+08:00
python3 -B -m unittest discover -s tests -v
rm -r "$D"
```

三个业务入口都接受配置、校准和初始实档作为前置材料。投诉入口还接受道路实测以证明道路服务。各入口的 `*-failure.json` 可从空库运行。验收反例有最低值达标但分布不均，另有 `survey-dark-failure.json` 显示暗区扩到路口。调光反例以逐灯贡献说明审批拒绝。投诉反例的窗面值已合格，路口验收仍未通过。`replacement.json`、`stuck.json`、`calibration.json` 是逐段扩展的完整演示夹具，可在空库导入 Python API `roadlight.__main__.consume`，也可以在同库重复导入前缀测试幂等。`演示` 导入覆盖三段的 `calibration.json`。

## 导入与证据

夹具是 UTF-8 JSON 事件数组。事件字段为 `event_id`、`object_id`、`type`、`at`、`expected_version`、`rule_version` 和 `data`。每次提交成功消费一个对象版本，其中批准、下发和执行共同占用计划的版本流，受理、处置和关闭共同占用案件的版本流。合法业务拒绝在回执中返回 `accepted: false` 及中文理由，并保存到达序号及原因。字段错误或并发版本冲突返回错误且回滚当前事件，夹具此前已提交的事件仍然有效。原样重试返回原回执，事件 ID 与内容不符时报冲突。

- `matrix` 登记不可变配光表。键依次是安装高度、变换后的相对坐标两轴、朝向和遮光件版本。`lamp` 登记灯具世代和配置，`run` 登记独立的实档证据。运行的左闭右开区间由相同配置的下一回执或下一次配置切换截断。新配置在适用的实档回执前显示未知。离散配光先逐灯向下取整再求和，缺格保留为未知。
- `zone` 定义区间、网格和阈值。`measure` 需要网格、读数、仪表校准版本以及采样面涉及的实际组合。组合每项依次填写灯位、配置版本和千分比档位。缺点与越界点分别报告。暗区按网格四邻接划分，显式豁免点仍要测量暗区。更正沿用原测量对象和业务时刻，增加预期版本。`withdraw` 用声明区间纠正截至序号内的授信认知，区间外的读数仍可使用。
- `plan` 冻结计划版本、档位、世代、时间窗和受光面。`surface_rules` 按计划窗内的变化时点保存道路与窗面规则标识、证据序号、有效期与阈值，`draft_precheck` 保存草拟时的路口预审结果。事件的 `rule_version` 在计划里用 `rule` 表示，受光面规则各有自己的版本。`approve` 与 `dispatch` 在写事务内核对冻结规则及路口下限。相关规则有变化时，拒绝回执列出受影响点及新旧规则依据，须显式草拟新计划。`execute` 从有效执行时刻改变实际运行，并逐灯区分成功或卡档。历史世代的迟到回执进入原生效区间。
- `window` 定义独立夜间规则。`claim` 以窗面、夜间窗、配置组合和重叠时段归并在办诉称。`witness` 记录方向、校准、实际组合和读数。`treatment` 使用事件 ID 或到达序号引用已生效运行回执，复核覆盖相关道路网格与窗面。`close` 记录签收人并冻结当次道路裁定、窗面见证及规则。档位偏差或证据失信可复开，旧关闭证据仍可查询。

验收和关闭均依赖实测。报告中的 `predictions` 列出取样点、配光格、灯具配置和计算过程。`时点` 把业务时刻与到达序号分别作为筛选条件，时刻归一到 UTC。调整 `--截至序号` 可以查看当时裁定与迟到证据后的结论。`acceptance_history` 和 `review_history` 保存裁定变化，`closures` 保存不可变关闭快照。审计从原始事件构建独立临时库，逐表比较事件与回执、配置和裁定投影、依赖边。

## 离线试调诊断（`roadlight/diagnosis.py`）

`调光` 入口在原有的矩阵、灯具、实档与计划事件之外，新增 `trial`（试调申请与离线裁决）和 `trial_read`（两份试测读数）两类事件，随 `调光 --夹具` 事件数组或 Python API `roadlight.store.submit` 提交；只读预检用 `python3 -B -m roadlight 试诊 --db ... --申请 申请.json`，裁决查询用 `python3 -B -m roadlight 试查 --db ... --试调 标识 [--业务时刻 ...] [--截至序号 ...]`。`时点` 与 `report.timeline` 的输出新增 `trials`、`trial_reads`、`trial_verdicts` 和 `trial_rulings`，裁决按业务时刻与到达序号实时还原。

一次申请限一个交叉口网格（`zone`+`cell`，网格类别须为 `交叉口`）、一个试调窗口（`start`/`end`）、一次降档（`dim.lamp`+`dim.level`，目标档须在灯具可用档内且低于窗口起点有回执的当前实档），并给出 `suspicious` 可疑灯位与若干套各含两个槽位的 `arrangements`；槽位用 `phase: before|after` 表示降档前/后，`xy` 必须是该交叉口规则覆盖的采样点。现场假设固定为：可疑灯中恰有一盏完全失光，其余灯照常出光，同一轮两次读数共用一个未知整数偏移。光学计算完全复用 `lighting.predict` 的配光格键、配置、离散档位与逐灯 `full*level//1000` 取整，失光灯在假设下贡献强制为 0。

开试前，`diagnosis.safety_checks` 逐一假定每盏可疑灯失光，沿 `lighting._boundaries` 收集的窗口起点与窗口内已登记的运行/灯具/规则边界时刻，对全部路口采样点核对原档阶段（当前实档）与降档阶段（降档灯取目标档）：缺配光格或实档、或任一必查点低于当时生效规则的 `junction_min`，整份申请返回 `accepted:false` 与 `safety_failures`，不发许可。两点路口样例（`trial-two-point.json`，P=(0,0)、Q=(1,0)，A/B/C 满档贡献 12/12/0 与 0/12/12，不参与试调的 D 两点各 24）在下限 24 时许可；下限提到 25 时，B 失光且 A 降零档会使 P 只剩 24，即使照常出光预测为 36 也拒发。

每套安排的区分能力由两槽预测差签名推导：读数 `(r0,r1)` 能由失光假设 h 与同一偏移 δ 解释，当且仅当 `r0-p_h0 == r1-p_h1`（即两槽预测差相等，δ 为该差值）。差签名独占的灯位对任意偏移都能唯一查清；同签名灯位互相混淆。排试选择规则为：先取能唯一查清灯位最多的可行安排；并列时优先含降档前基线读数的前后对照安排（优先保住被降档灯位的定位机会）；再并列优先唯一灯位含被降档灯的安排；最后按申请顺序。许可回执与落账记录同时给出每套安排的 `identifiable`、`confusion`、选中安排的 `selection_reason`，明确班组仍会混淆哪些灯。样例中「前后 P」可唯一查清 A（预测 (36,36)，B/C 同签名混淆），「降后 P、Q」可唯一查清 C（A/B 同签名，读数 36/48 可由 A+δ0 或 B+δ12 解释）；默认选中「前后 P」。

试测单独归档为 `trial_read`，不进入道路验收。每份试测事件带采样时刻（事件 `at`）、槽位、点位、读数、仪表校准与现场组合；受理时核对点位与许可槽位一致、时刻在窗口内、槽位不重复。裁决 `diagnosis.adjudicate` 沿用 `survey.trust` 的校准有效期、`withdraw` 区间撤回与现场组合对照实际运行的授信语义：只有按各读数采样时刻的点-in-time 实档回执算出的组合与上报组合一致、且校准未失效的试测才参与解释，绝不用试调目标档补缺失实档。公开裁决五种状态：`证据尚缺`（读数未齐或所需配光/实档未知）、`证据失信`（校准未覆盖/被撤回或现场组合与实档不符，并指出是哪一份试测）、`全部矛盾`（有效读数与所有假设都不能共用偏移）、`多灯相容`（列出全部相容灯位与各自隐含偏移，不能因某点恰好吻合某假设就排除同签名灯位）、`唯一灯位`（给出 `lamp` 与偏移，`dispatchable:true` 方可派人检查该灯位）。

定位之后的迟到证据会实时改变当前裁决，而按旧到达序号查询仍还原当时结论：经原 `run` 入口补入业务时刻落在降档后读数与恢复之间的晚到满档记录，会使降档后那份试测的现场组合失去实档依据，当前 `试查` 撤下派查结论并点名该份试测；把覆盖任一试测时刻的校准事后用 `withdraw` 撤回，两份原始读数不变也不能继续派查。两种情形下原试测记录与满档恢复实档都仍可查询，`审计` 重放仍匹配。覆盖上述全部行为的回归测试在 `tests/test_diagnosis.py`（8 个用例，含临时 SQLite 台账与 CLI 子进程覆盖）。

## 三条业务链路

1. 原路口和窗面已签收。A 换代后路口待重测，远段裁定保持。迟到的旧世代执行回执仅补记旧区间。新道路验收通过仍须补窗面见证，随后才有第二个关闭快照。
2. 双灯计划中 B 成功，A 卡在高档，窗面预测越限触发复开。降低 A 的方案破坏路口下限而被拒。装上遮光罩后，用实档、窗面见证和道路复测完成签收，C 的运行及远段裁定保留。
3. 迟到撤回甲表部分时段的授信，影响该时段的道路裁定，原窗面读数仍可信，案件转待复核。原时点的签收快照可查。乙表重测恢复签收资格。测试在实测和道路投影已写入、投诉投影尚未执行时注入异常，再重开数据库验证回滚并重试。

## 首版范围边界

季节性树冠遮挡、湿路表面反射、相邻管理辖区共同受光、连续多夜侵扰累计、移动巡测轨迹归位、临时工区灯具纳管、配光矩阵来源与发布追溯、连续调光档间插值。
