# Strife-and-Strike 离线 AI

当前使用真实 Dart 内核、CPU MaskablePPO 和共享候选评分器，支持单席 PPO 与组队 MAPPO。桥接观察 v4、数值观察/编码器 v5、模型动作 v3 保持兼容。操作命令、容量限制、角色隔离和发布门槛见 [架构与操作指南](ARCHITECTURE_V4.md)。检查点如何加载、观察/动作契约、候选布局、桥接 JSONL 协议与错误码见 [模型 API 文档](MODEL_API.md)。

- 每个合法候选使用相同的 `score(state, candidate)` 参数；适配层遍历分页，翻页不再是训练动作。
- 候选容量可保留为 1024；训练、评估和自博弈默认只编码、传输和保存实际候选及原动作索引。rollout 使用变长记录，只在当前推理批次或 minibatch 内按最大候选数补齐；外部 mask 与观察 mask 的交集一起保留。
- 候选静态规则摘要保存为整数引用，完整字典随策略保存一次，并在策略所在设备上按需查表。规则树、模式、卡牌顺序、重复卡牌的贡献和动态技能状态均保留；输出动作容量、可训练参数结构和梯度语义不变。
- 训练入口自动使用 `CompactMaskablePPO`、`CompactRolloutBuffer` 和紧凑向量环境。直接使用 `StrifeEnv` 时仍默认返回兼容标准 Gym/SB3 的稠密观察；需要紧凑路径时传入 `compact_observations=True` 并配合 `CompactMaskablePPO`（多进程使用 `CompactSubprocVecEnv`）。冻结实验继续执行原有源码与模型契约校验。
- 出牌、弃牌与特质费用均逐张选牌，固定数量选齐后一次提交，避免枚举整组组合；中途选择支持保存与恢复。
- AI 将「选择技能／特质 → 确定参数 → 释放」作为不可回退的行动事务。选定后只提供参数候选，参数齐全由 Arena 自动确认并记录内核命令；特质费用选牌也在选齐后自动提交，律令的专用确认窗口同样处理。模型不再选择 `cancelAbility`，也不能取消或撤选特质费用。复杂参数仍分步推理，避免枚举组合；各步共享 `private.abilityDecision.id` 与原始 `intent`，检查点保留事务，`decisionId` 仍逐步更新以校验过期请求。决策步数统计模型选择次数，自动确认只计入内核命令数。结算后的选择及对手响应单独处理，正式对局仍支持人工取消。
- 普通出牌／弃牌窗口检测重复状态：撤选或取消回到已访问状态后，本窗口关闭回退，仍可继续选牌和提交；编辑预算耗尽时保留可提交的出牌组合，无合法前进候选时才返回其他行动。冻结实验仍需按源码校验流程使用新运行时。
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
python -m sns_ai.curriculum --out ai/generated/curricula-mode-hybrid
python -m sns_ai.train --config ai/generated/curricula-mode-hybrid/composable-official-baseline.json --out ai/runs/baseline-hybrid
python -m sns_ai.train --config ai/generated/curricula-mode-hybrid/composable-official-team.json --out ai/runs/team-hybrid
python -m sns_ai.train --config ai/generated/curricula-mode-hybrid/composable-official-ffa.json --out ai/runs/ffa-hybrid
```

新目录必须不存在。每阶段生成混合基线（`baseline`，包含 duel、FFA、team）、Team 专项和 FFA 专项课程，分别训练、分别保存模型、优化器与自博弈池，均采用 state hybrid 奖励。混合基线三种模式的回合权重相等；不带后缀的 `composable-<stage>.json` 也保留完整混合课程。训练会冻结内容、场景、词表、源码与验收门槛。完整 rollout 决定实际步数；Ctrl+C 一次等待当前更新完成后保存。需要两阶段课程时，先训练对应的 `composable-mechanisms-baseline.json` / `composable-mechanisms-team.json` / `composable-mechanisms-ffa.json`，再给对应 official 训练传入 `--warm-start` 和第一阶段检查点路径。

结构规则使用规则特征 v3、结构字典 v1 和共享评分器 v2。此前数值观察 v4 或规则特征 v1/v2 的检查点不能直接 resume、warm-start 或充当冻结对手；请使用新输出目录重新训练。

旧 v3/v2 模型在任何新版加载入口都会明确报不兼容，不能沿用旧迁移授权。历史百万步结果和当时的训练命令保存在 [SELF_PLAY.md](SELF_PLAY.md)，只适用于相应冻结源码。旧搜索示范、策略检查及其他依赖候选槽位/翻页的外部工具也需要适配新版契约后再使用。

## 共享 Actor 与集中式 Critic

新生成的 Team 专项课程使用 `"algorithm": "mappo"`。对未指定算法的旧课程，`--mode team` 默认启用 MAPPO，其他入口保留单席 PPO。命令行 `--algorithm mappo` 或 `--algorithm ppo` 可以覆盖配置。在仓库根目录可直接用现有场景启动训练。

```powershell
python -m sns_ai.train --config ai/configs/full-match-self-play.json --mode team --algorithm mappo --out ai/runs/team-mappo
```

- **共享 Actor**。每局以 `learnerId` 确定学习阵营。所有同队席位使用同一套实时参数，各自只读取本人观察、历史和合法候选。决策经过掩码后采样。对手使用规则、随机或冻结快照，动作不进入训练。MAPPO 自博弈只维护对手池，忽略 `teammatePool`。单挑和混战中学习阵营仅有一席。
- **集中式 Critic**。训练桥接在学习方决策帧额外提供 `criticHands`。按行动席相对顺序对齐全场玩家，按卡牌定义统计手牌数量并做 `log1p` 变换。独立的价值网络结合这些计数、全局特征与玩家状态估计团队价值。Actor 编码器不读取该字段。评测、快照推理和 `model.predict` 都只需要本席观察。
- **轮流行动的 MAPPO**。一次学习方决策对应一条样本。下一步可以换队友，团队奖励和 GAE 沿同一条时间线传递。每步仅一名成员行动，PPO 裁剪比率使用该成员的动作概率。沿用紧凑 rollout、截断价值引导和 minibatch 优化。步数预算按学习方总决策数计算，报告的 `learningStepsBySeat` 给出每席贡献。
- 训练内开发评测默认让队友共享 Actor。独立评测加 `--teammates shared` 即可复用待测模型，也可与 `rules random snapshot` 组合对比。正式协作验收使用下文的 `team` 配置。PPO 与 MAPPO 的 Critic 参数结构不同，切换算法请新建实验。续训与热启动须使用相同算法、兼容网络和冻结源码。

运行 `python -m unittest ai.test_mappo` 可检查手牌对齐、Actor 信息隔离、真实双席训练与模型重载。

## 日常筛选

先用最多 120 局的排错集和覆盖全部训练角色的开发集筛选少量候选，通过后再运行完整发布验收。Screening 支持任意正数个训练角色，无需凑成 4 的倍数：每个角色在每种模式下评测 5 次、分别对战规则和快照对手，因此每模型开发集为 `角色数 × 30` 局（84 个角色为 2520 局）。各模式内每个种子的角色数最多相差 1；smoke 选取最多 20 个角色，共 `min(角色数, 20) × 6` 局。少于 4 个角色时，screen 和 extension 各只声明实际使用的 `角色数 × 5` 个种子；其余情况各使用 20 个种子。套件元数据中的 `charactersPerSeedMode` 记录每种子每模式的平均角色数，`charactersPerSeedModeRange` 记录实际最小值和最大值。

支持固定的稀疏种子分配、席位与阵容轮换、基线来源校验与复用、配对模式等权统计，以及一次使用独立新种子的补评。修改角色集合后，请用 `python -m sns_ai.screening prepare --run <训练目录> --out <新套件目录>` 重新生成套件。命令和判据见 [日常模型筛选](SCREENING.md)。

## 按模式拆分训练

已有混合课程可直接加 `--mode team` 或 `--mode ffa`，自动筛选训练与开发评测 cases，并将 winLoss 奖励替换为 state hybrid：

```powershell
python -m sns_ai.train --config ai/generated/curricula/composable-official.json --mode team --out ai/runs/team-hybrid
python -m sns_ai.train --config ai/generated/curricula/composable-official.json --mode ffa --out ai/runs/ffa-hybrid
```

模式与奖励已变化时必须新建实验，不能从旧混合实验 `--resume`。旧源码冻结检查仍生效；更新奖励实现之前的检查点不能直接绕过校验热启动。详细公式、参数和批处理命令见 [分模式 hybrid 训练](docs/mode-hybrid.md)。

## 独立队友池、对手池与多席位采样

单席 PPO 使用[自博弈配置](configs/full-match-self-play.json) 中的双池。每局先选一个学习席，再按队伍关系为其余每个席位独立、有放回地抽取策略。两个对手可以使用不同版本，也可能抽到同一版本。单挑和混战只使用对手池。每席独立维护观察、历史和随机流，整局策略固定，只有学习席的决策进入 PPO。

| 自博弈参数 | 队友池 `selfPlay.teammatePool` | 对手池 `selfPlay.opponentPool` |
| --- | --- | --- |
| `snapshotEveryUpdates` | 每 5 次更新 | 每 10 次更新 |
| `maxSnapshots` | 4 份 | 8 份 |

每个池保留初始版本和最近的若干版本。两个池可分别覆盖 `rulesProbability`（默认 0.2）、`randomProbability`（默认 0）和 `latestProbability`（默认 0.5）。前两项之和不能超过 1，剩余概率用于抽取神经策略。抽取神经策略时按最后一项概率选最新版本，其余概率均分给历史版本。只有一个版本时直接使用该版本。

两个池的版本列表一起写入检查点，同步更新时共用权重文件。只配置一个池时另一个池继承顶层参数。省略两个池时沿用旧版全局抽样。更换训练配置或冻结运行时需新建实验。

训练和评测的 case 都可以用 `"learnerIds": ["a", "b", "c", "d"]` 替换 `learnerId`。训练会按原权重将每席分别放入打乱的训练周期。评测会为每席、每个种子各开一局。以下示例使用 official 课程的组队场景，4 席 × 2 个种子，共 8 局。

```powershell
$models = 'ai/runs/team-hybrid/checkpoints'
python -m sns_ai.evaluate --model "$models/step-000100352" --suite ai/configs/seat-pools.json --teammate-model "$models/step-000100352" --opponent-model "$models/step-000000000" --opponent-model "$models/step-000100352" --workers 2 --out ai/reports/seat-pools.json
```

[逐席评测套件](configs/seat-pools.json) 设置了 `sampleSeats: true`，也可以通过 `--sample-seats` 开启。每个角色从各自列表中的规则策略、随机策略和每个传入的检查点中等概率抽取。可重复传入 `--teammate-model` 或 `--opponent-model`。报告的 `seatPolicyCounts` 汇总各类策略的席位数，每局 `seatPolicies` 记录席位、阵营关系、策略类型、快照哈希及决策数。训练报告也保留每局的席位分配。采样评测仅用于诊断，正式验收仍使用冻结套件。

## 单席推理与队友、对手独立评测

单席 `model.predict` 和自博弈的冻结策略会复用各自的规则树编码及候选规则投影。每份策略的投影缓存上限为 8 MiB，超长槽位按需计算。进入训练会清空缓存，更新权重或迁移设备后下次推理会重建。缓存只保存规则表示。玩家观察、历史、动作概率和采样结果不在席位之间共享。

单席推理先求内部合法动作与外部掩码的交集。只剩一个动作时直接返回原动作编号，随机模式仍消耗一次对应的采样，后续决策保持原随机序列。多个动作时，紧凑观察可直接作为单行张量输入。训练和批处理保留原有计算路径。策略实例的 `inference_counts` 记录快速路径次数、缓存命中和重建次数。

下列示例使用两个种子，在同一组队场景中交叉评测 3 种队友和 3 种对手，共 18 局。学习席和队友快照使用训练后的模型，对手快照使用初始模型。可将两条快照路径分别换成兼容的检查点。

```powershell
$models = 'ai/runs/mode-team-100k-v1.0/checkpoints'
python -m sns_ai.evaluate --model "$models/step-000100352" --suite ai/configs/team-inference.json --teammate-model "$models/step-000100352" --opponent-model "$models/step-000000000" --workers 2 --out ai/reports/team-matrix.json
```

- `--teammates` 和 `--opponents` 接受空格分隔的 `rules`、`random`、`snapshot`。队友还支持 `shared`。命令行覆盖套件中对应的列表。提供角色模型会自动加入该角色的 `snapshot`。例如固定规则队友、只测规则及随机对手时，省略两个模型参数并加上 `--teammates rules --opponents rules random`。
- 只有存在同队成员的学习席才展开队友组合。混合套件中的单挑和混战每个对手只跑一次。每个非学习席使用自己的观察、历史和随机流。同一快照可共享只读权重。
- 报告中 `byTeammate`、`byTeamOpponent`、`byTeammateAndOpponent` 分别按队友、对手和交叉组合统计有队友的对局，胜负均从学习席视角计算。`learnerInference` 汇总学习席决策和快速路径次数。每局的 `roleSteps`、`roleFastPath` 记录队友和对手各自的决策量与神经策略快速路径次数。
- 自定义矩阵仅用于诊断。更换模型或组合后请使用新输出路径。同一矩阵可用 `--resume` 续跑。

## 分模式独立验收

使用 `sns_ai.acceptance` 从同一参考课程生成一次套件，供多个实验复用。首次比较前确定用途、基线、冻结对手和待测检查点。不要用正式种子反复筛选检查点。下面以 Team 专项对比混合基线为例，固定混合基线作为快照对手。也可单独指定兼容的第三个检查点。

```powershell
$reference = 'ai/runs/baseline-hybrid'
$teamRun = 'ai/runs/team-hybrid'
$baseline = Join-Path $reference (Get-Content "$reference/latest.json" -Raw | ConvertFrom-Json).model
$candidate = Join-Path $teamRun (Get-Content "$teamRun/latest.json" -Raw | ConvertFrom-Json).model
$suite = 'ai/reports/team-suite.json'
python -m sns_ai.acceptance prepare --run $reference --profile team --opponent-model $baseline --out $suite
python -m sns_ai.acceptance compare --suite $suite --candidate $candidate --baseline $baseline --opponent-model $baseline --workers 4 --out ai/reports/team-result.json
```

| `--profile` | 主指标为训练角色对快照的配对平均终局收益差 | 额外防退化检查 |
|---|---|---|
| `mixed` | 单挑、组队、混战等权，组队使用规则队友 | 各模式对快照，另列共享队友诊断 |
| `team` | 双席共享各自待测模型的 Actor 对战固定快照 | 固定规则队友对快照 |
| `ffa` | 混战对快照 | 仅使用混战场景 |

三种配置均检查对规则策略表现以及已见机制留出角色的综合表现。全新机制单独报告。角色退化预警用于排查，不参与自动否决。参考课程必须覆盖所选模式、所有训练与留出角色，每种模式至少有一个已见机制留出角色。推荐使用同批生成的混合课程作为参考。候选和基线可有不同的训练、开发用例和算法，须共用训练角色集合、套件场景、内容、编码和内核决策上限。核验各模型的来源、源码、角色隔离及祖先种子范围。仅验证用实验无法参加。

每轮 20 个独立种子，每个模式下每个训练角色轮换席位与阵容评测 10 次，每个留出角色 20 次。分别对战规则、随机和冻结快照，组队额外展开两种队友。以 84 个训练角色、6 个留出角色为例，单模型首轮 mixed 11,520 局、team 5,760 局、ffa 2,880 局。首轮使用 22000001 至 22000020，仅在 `inconclusive` 时追加 22000021 至 22000040，并合并两轮统计。传 `--initial-only` 可暂缓补评，之后去掉此参数并使用新的报告文件名即可继续。

每局胜、平、负的收益为 +1、0、−1。按种子聚类进行 10,000 次配对 Bootstrap，两次判定采用 Bonferroni 校正，每次使用 97.5% 双侧区间。主指标均值至少 +0.05 且下界大于 0，防退化指标下界须大于 −0.05。区间上界低于对应均值门槛时拒绝，其他证据不足的情况保留为待定。阈值见 [acceptance_stats.py](src/sns_ai/acceptance_stats.py)，套件生成时冻结。

默认缓存目录为 `ai/reports/acceptance-cache`，可用 `--cache` 指定。重复运行自动续跑或复用已校验的候选和基线。请勿并发写入同一套件和检查点的缓存。更换源码或依赖后重新生成套件。已有输出不会被覆盖。遇到损坏的缓存或无效对局时先检查日志，修复后用新缓存目录运行。

比较命令同时写入 JSON 和同名 Markdown。报告给出收益、胜率、两者的配对差及区间、各角色表现、判据、补评记录和缓存来源。退出码 0 表示 `accepted`，1 表示 `rejected` 或 `inconclusive`，2 表示 `invalid` 或 `incompatible`。认证范围限定于报告中的模型哈希、用途和套件。新版不改写全局 `coverage.json` 或旧版 `model-status.json`，不启用正式房间。

## 旧版并行发布评测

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

评测进度采用增量保存：`NAME.progress.episodes.jsonl` 每行追加一局完整结果（含 `decisionTrace`），写入后刷新到磁盘；`NAME.progress.json` 只原子更新契约、计数、活动对局和状态，不再包含或重写全部历史对局。对局开始等仅更新状态的事件不会改写 JSONL，最终 `--out` 报告仍按原格式一次生成。

续跑会以 JSONL 中完整的行恢复已完成对局，即使上次来不及更新进度索引也不会重跑它们；未写完的末行会在校验通过后移除，完整行损坏、重复对局或已提交记录缺失则会报错。旧版含 `episodes` 的进度文件会在首次 `--resume` 时自动迁移，所有旧对局写入日志后才替换原进度文件；迁移中断后可以再次续跑。保留和移动进度时必须同时保留这两个文件。运行时读取完整记录可使用 `from sns_ai.evaluate import read_evaluation_progress` 后调用 `read_evaluation_progress(path)`，同时支持旧版和新版；`read_json(path)` 仅返回新版的小型进度索引。

存储格式兼容不豁免模型、规则或 Screening 源码指纹校验。评测源码更新后，Screening 仍需重新生成套件并使用新的输出路径。

## 工程验证

```powershell
python -m unittest discover -s ai -p 'test_*.py' -v
python -m unittest discover -s ai -p 'test_evaluate_parallel.py' -v
dart test ai/test_checkpoint_commit.dart
dart test ai/card_selection_test.dart
dart test ai/ability_decision_test.dart
dart test ai/defen_devotion_test.dart
dart analyze bin/ai_bridge.dart lib/development/ai packages/sns_kernel/lib/src/ai_decisions.dart packages/sns_kernel/lib/src/ai/decision_context.dart
```

`trainingMode=fullMatch` 只允许正式默认牌堆、技能池和开局规则；不允许初始状态补丁、命令前缀或缩水规则领取完整对局奖励。技术失败和容量溢出保留复现信息；截断不伪装为失败或平局。

历史规则与覆盖基线见 [BASELINE.md](BASELINE.md)。
