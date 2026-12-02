# Strife-and-Strike 离线 AI

当前使用真实 Dart 内核、CPU MaskablePPO 和共享候选评分器：桥接观察 v4、数值观察/编码器 v5、模型动作 v3。操作命令、容量限制、角色隔离和发布门槛见 [架构与操作指南](ARCHITECTURE_V4.md)。检查点如何加载、观察/动作契约、候选布局、桥接 JSONL 协议与错误码见 [模型 API 文档](MODEL_API.md)。

- 每个合法候选使用相同的 `score(state, candidate)` 参数；适配层遍历分页，翻页不再是训练动作。
- 候选容量可保留为 1024；训练、评估和自博弈默认只编码、传输和保存实际候选及原动作索引。rollout 使用变长记录，只在当前推理批次或 minibatch 内按最大候选数补齐；外部 mask 与观察 mask 的交集一起保留。
- 候选静态规则摘要保存为整数引用，完整字典随策略保存一次，并在策略所在设备上按需查表。规则树、模式、卡牌顺序、重复卡牌的贡献和动态技能状态均保留；输出动作容量、可训练参数结构和梯度语义不变。
- 训练入口自动使用 `CompactMaskablePPO`、`CompactRolloutBuffer` 和紧凑向量环境。直接使用 `StrifeEnv` 时仍默认返回兼容标准 Gym/SB3 的稠密观察；需要紧凑路径时传入 `compact_observations=True` 并配合 `CompactMaskablePPO`（多进程使用 `CompactSubprocVecEnv`）。冻结实验继续执行原有源码与模型契约校验。
- 出牌、弃牌与特质费用均逐张选牌，固定数量选齐后一次提交，避免枚举整组组合；中途选择支持保存与恢复。
- DeFen-5 使用或复制「奉献」时，X 上限为 `floor(当前防御 / 2.25)`，并受技能原始上限约束；防御不足 2.25 时无合法 X。候选、参数展示和提交校验共用此判定。此补丁从内核交互规则 v36 起生效，旧存档仍按原版本重放；训练请使用新的输出目录。
- 技能提交期间先完成费用、冷却与返还 MP，再处理排队的触发器，避免回合末「霜冻」→「不死」→「天霜封印」交互恢复过期触发状态而卡住回合。修复从内核交互规则 v39 起生效；旧存档按原规则重放。旧训练实验冻结了内核源码，不能直接用新内核续训或评估；新训练请使用新的输出目录。
- 技能、特质和候选同时读取有序规则树及摘要，保留条件、分支、参数绑定、重复次数与传递引用；见 [结构化编码](RULE_ENCODING.md)。
- 混战观察包含玩家关系与相对威胁，长程状态包含可见历史、特质计数和本人延迟效果时钟。
- 两阶段角色课程、跨全部角色身份隔离的留出集，以及按角色、座位、模式、对手分组的评测。
- 独立配对验收核对置信区间、模型哈希和覆盖元数据；训练可用性与强度认证分别记录。

当前没有兼容数值观察 v5 的已训练模型，也没有通过新版独立验收的模型，尚未接入正式房间。恋慕继续在训练者、队友、对手中排除。生成课程和通过工程测试不等于完整机制或棋力认证，状态见 [coverage.json](coverage.json)。

## 开始

在仓库根目录执行：

```powershell
python -m pip install -e "./ai[train]"
python -m sns_ai.curriculum
python -m sns_ai.train --config ai/generated/curricula/composable-mechanisms.json --out ai/runs/composable-mechanisms
```

新目录必须不存在。训练会冻结内容、场景、词表、源码与验收门槛。完整 rollout 决定实际步数；Ctrl+C 一次等待当前更新完成后保存。第二阶段使用生成的 `composable-official.json`；v5 同契约模型支持权重热启动及携带冻结模型池的续训。

结构规则使用规则特征 v3、结构字典 v1 和共享评分器 v2。此前数值观察 v4 或规则特征 v1/v2 的检查点不能直接 resume、warm-start 或充当冻结对手；请使用新输出目录重新训练。

旧 v3/v2 模型在任何新版加载入口都会明确报不兼容，不能沿用旧迁移授权。历史百万步结果和当时的训练命令保存在 [SELF_PLAY.md](SELF_PLAY.md)，只适用于相应冻结源码。旧搜索示范、策略检查及其他依赖候选槽位/翻页的外部工具也需要适配新版契约后再使用。

## 日常筛选

先用固定的 120 局排错集和覆盖全部 84 个训练角色的每模型 2520 局开发集筛选少量候选，通过后再运行完整发布验收。支持固定的稀疏种子分配、席位与阵容轮换、基线来源校验与复用、配对模式等权统计，以及一次新增 20 种子的补评。命令和判据见 [日常模型筛选](SCREENING.md)。

## 并行发布评测

独立评测支持按完整对局动态分配任务。每个进程复用模型和 Dart 环境，主进程统一保存进度并按冻结套件顺序汇总；种子、配对统计和发布门槛保持原口径。

```powershell
$suite = Join-Path $run 'assets/acceptance-suite.json'
python -m sns_ai.evaluate --model $newModel --opponent-model $frozenV5 --suite $suite --out ai/reports/v5-new.json --workers 4 --worker-threads 1
python -m sns_ai.evaluate --model $baselineV5 --opponent-model $frozenV5 --suite $suite --out ai/reports/v5-baseline.json --workers 4 --worker-threads 1
python -m sns_ai.release --candidate ai/reports/v5-new.json --baseline ai/reports/v5-baseline.json --out ai/reports/v5-acceptance.json
```

默认 `--workers 1` 保留串行执行；`--worker-threads` 默认 1，仅控制并行工作进程的 Torch CPU 线程数。每个进程持有独立模型和后端，建议比较 1、2、4 进程的实际耗时和内存后选择并发数。短套件可能由进程启动成本主导。

训练期间的开发集评测自动使用训练配置中的 `workers` 作为评测进程数、`torchThreads` 作为每个评测进程的 Torch CPU 线程数。例如 `workers: 4`、`torchThreads: 1` 会启用最多 4 个评测进程，每个进程使用 1 个 Torch 计算线程；`workers: 1` 则串行执行。训练更新会等待本轮评测完成后继续。

中断后在原评测命令后加 `--resume`，只重新执行尚未保存的对局。恢复时可以改变进程数和线程数，但模型、套件、对手及规则契约必须保持一致。不要同时向同一个输出路径启动多个评测命令。

## 工程验证

```powershell
python -m unittest discover -s ai -p 'test_*.py' -v
python -m unittest discover -s ai -p 'test_evaluate_parallel.py' -v
dart test ai/test_checkpoint_commit.dart
dart test ai/card_selection_test.dart
dart test ai/defen_devotion_test.dart
dart analyze bin/ai_bridge.dart lib/development/ai packages/sns_kernel/lib/src/ai_decisions.dart packages/sns_kernel/lib/src/ai/decision_context.dart
```

`trainingMode=fullMatch` 只允许正式默认牌堆、技能池和开局规则；不允许初始状态补丁、命令前缀或缩水规则领取完整对局奖励。技术失败和容量溢出保留复现信息；截断不伪装为失败或平局。

历史规则与覆盖基线见 [BASELINE.md](BASELINE.md)。
