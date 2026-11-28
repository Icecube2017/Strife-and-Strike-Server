# 历史模型自博弈训练

在服务器根目录运行以下 PowerShell 命令。继续使用 CPU MaskablePPO、观测 v3 和动作 v2，无需更换网络结构。

## 训练机制

每局从课程中选择一个训练席位。其他所有席位（2v2 中包括队友）使用同一份冻结的历史模型，各自只读取自己的玩家可见信息和合法动作。只有训练席位的决策进入 PPO rollout；模型对手的操作属于环境推进，不重复加入训练样本。训练席位被淘汰后继续推进到整局结果，按所属队伍/玩家结算胜负。

默认 20% 对局使用规则机器人，80% 使用历史模型。在历史模型对局中，50% 使用最新快照，50% 从其他池内版本均匀抽取；只有一个快照时直接使用该版本。模型对手默认按策略概率采样动作。每局固定模型版本，更新模型池不会替换正在进行的对局对手。

每 10 次 PPO 更新保存一个只包含策略/价值网络参数的快照。默认每次更新为 `1024 × 2 = 2048` 个训练席位决策，因此每 20,480 步加入一个版本。活动池最多 8 个版本，保留初始策略和最近 7 个版本。模型池文件及其哈希写入训练检查点；续训恢复该检查点对应的池，而不是原实验后来更新的池。

这是基于历史策略的自博弈 PPO，不包含 MCTS、Elo 晋级联赛或同时更新所有席位。

## 从已有模型开始（推荐）

本机已安装训练依赖。新机器先运行：

```powershell
python -m pip install -e "./ai[train]"
```

以下选用工作区已有的 30k 模型作为起点，并不表示它已被认证为最强版本。也可以把 `$baseRun` 换成其他兼容实验目录。

```powershell
$baseRun = 'ai/runs/full-winloss-melee4-duel3-30k'
$baseModel = Join-Path $baseRun (Get-Content (Join-Path $baseRun 'latest.json') -Raw | ConvertFrom-Json).model

python -m sns_ai.train `
  --config ai/configs/full-match-self-play.json `
  --warm-start $baseModel `
  --steps 100000 `
  --out ai/runs/self-play-100k
```

`--warm-start` 继承策略和价值网络权重，重新建立优化器、步数和模型池，适合从规则对手训练切换到自博弈。现有 v3/v2 模型无需重新训练输入层。旧编码、不同网络结构或其他未迁移的规则版本会明确报错。

输出目录必须不存在。100,000 步会按完整 rollout 向上取整为 100,352 步；这些是学习者决策数，不是局数或全部玩家的操作数。Ctrl+C 一次会完成本次 PPO 更新并保存，再次按下才立即中断。

训练会按配置定期对规则机器人进行开发集评测。完整对局和评测可能较慢，可以查看 `metrics/progress.csv`、`progress.json` 和 `summary.json`。`progress.json` 包含已结束对局按模式/对手类型的数量及池大小；`summary.json` 记录逐局对手哈希、对手操作数与结果。

只验证本机运行环境时，可先使用一个单独的短训目录：

```powershell
python -m sns_ai.train `
  --config ai/configs/full-match-self-play.json `
  --warm-start $baseModel `
  --steps 2048 --skip-evaluation `
  --out ai/runs/self-play-smoke
```

这个短训只有一次更新，不足以形成多代对手池，也不用于判断强度。

## 从零开始

省略 `--warm-start` 即可。初始随机网络会成为第一个冻结对手；默认规则对手混合保持开启。

```powershell
python -m sns_ai.train --config ai/configs/full-match-self-play.json --steps 100000 --out ai/runs/self-play-from-scratch
```

## 断点续训

```powershell
$previousRun = 'ai/runs/self-play-100k'
$checkpoint = Join-Path $previousRun (Get-Content (Join-Path $previousRun 'latest.json') -Raw | ConvertFrom-Json).model

python -m sns_ai.train `
  --config ai/configs/full-match-self-play.json `
  --resume $checkpoint `
  --steps 100000 `
  --out ai/runs/self-play-next-100k
```

这里的 `--steps` 是**额外**训练步数。恢复优化器、累计步数和检查点的对手池，开启新对局和新 rollout；不是逐随机数完全一致的重放。不能把固定对手模型直接 `--resume` 成自博弈，也不能在 `--resume` 时改变奖励、课程、网络或模型池配置；这些变化应使用 `--warm-start` 建立独立实验。

`self-play/pool.json` 只列出当前活动版本，但历史 `.pt` 文件会保留，以便任意旧检查点可恢复。不要单独删除这些文件后再尝试从对应检查点续训。每个 128×128 网络策略快照约 47 MiB，完整 PPO 检查点约 141 MiB；长期训练需要预留磁盘空间。每个 worker 最多缓存一份模型对手，CPU 推理和内存消耗高于固定规则对手。

## 检查是否变强

先按相同独立种子评测规则/随机对手，再加入训练前模型作为固定对手：

```powershell
$trainedRun = 'ai/runs/self-play-100k'
$trainedModel = Join-Path $trainedRun (Get-Content (Join-Path $trainedRun 'latest.json') -Raw | ConvertFrom-Json).model

python -m sns_ai.evaluate `
  --model $trainedModel `
  --opponent-model $baseModel `
  --suite ai/configs/evaluation-mixed-560-fresh-20261031.json `
  --out ai/reports/self-play-100k-vs-base.json
```

`--opponent-model` 在评测套件的原有对手之外增加 `snapshot` 组，所有非训练席位使用指定冻结模型。`byOpponent`、`byOpponentAndMode` 分开统计；不要把规则机器人和模型对手的胜率混在一起判断。评测可在同一命令后加 `--resume` 恢复未完成的输出。`--deterministic` 会让双方模型都选择最高概率动作。

大型独立评测比短训耗时长。自博弈训练回报会受对手版本变化影响；应同时比较对规则对手和固定旧模型的完整对局胜率、各模式表现、截断率。出现 `technicalFailure` 应先检查 `failures/`，而不是把它计成失败对局。默认训练中的 `best.json` 仍然只按开发集固定对手选择，未自动改为联赛冠军。

## 可调参数

配置文件：`ai/configs/full-match-self-play.json`。

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `workers` | 2 | 并行对局进程数，可设 1～4；batchSize 必须整除 workers × rolloutSteps |
| `selfPlay.snapshotEveryUpdates` | 10 | 完整 PPO 更新多少次后加入快照 |
| `selfPlay.maxSnapshots` | 8 | 活动池容量，至少 2，始终保留初始策略 |
| `selfPlay.rulesProbability` | 0.2 | 一局选择规则机器人的概率，可设 0，必须小于 1 |
| `selfPlay.latestProbability` | 0.5 | 神经网络对局选择最新版本的概率 |
| `selfPlay.deterministic` | false | 模型对手是否总选最高概率动作 |

默认使用纯胜负奖励，单挑、2v2、混战及所有席位沿用完整对局课程。也支持现有 hybrid 奖励，修改后需新建实验。当前仍限于已有四角色场景；自博弈不会自动扩展内容覆盖或认证棋力。

## 开发验证

无需 pytest，使用 Python 自带 unittest：

```powershell
python -m unittest discover -s ai -p test_self_play.py -v
dart analyze bin/ai_bridge.dart
```

测试覆盖模型池抽样/保留/恢复/损坏检测，以及真实 Dart 内核三种模式的视角、合法动作、截断、hybrid 奖励、对手随机流隔离、种子重放和整局版本固定。

本次验证：5 项 unittest 通过，Dart 静态分析无问题；使用已有 30k 模型完成双进程 16 步短训，生成 3 个快照，再从第 8 步检查点恢复并完成一次更新。另完成 4 场完整单挑评测（规则对手、旧模型各两席位），无截断或技术失败。验证产物位于 `ai/reports/self-play-validation/`；这些结果只验证工程流程，不足以认证强度提升。

## 百万步配置与配对验收

10 万步自博弈只产生 49 次 PPO 更新。对 840 局做逐局配对验收后（`ai/reports/control-30k-paired-comparison.json`），新模型与起点 30k 模型 109:110 打平、配对平均收益差 -0.006，95% 区间 [-0.058, +0.042]：没有任何可测差异。`ai/configs/full-match-self-play-1m.json` 把训练预算和对手池覆盖一起放大，课程与奖励保持不变，使差异只来自训练量与优化参数。

| 参数 | `full-match-self-play.json` | `full-match-self-play-1m.json` | 目的 |
| --- | --- | --- | --- |
| `totalDecisionSteps` | 100000（49 次更新） | 1000000（245 次更新） | 10 倍梯度信号 |
| `workers` | 2 | 4 | 本机 32 逻辑核，约 2 倍吞吐 |
| `learningRate` | 3e-4 | 2e-4 | 降低 warm-start 后的早期扰动 |
| `selfPlay.snapshotEveryUpdates` | 10 | 10（每 40960 步） | 24 个快照，池内 7 个近期版本覆盖约 28.7 万步 |
| `selfPlay.latestProbability` | 0.5 | 0.4 | 初始锚点（30k）在池满后约占模型对局的 8.6%，实测全程 22.1%（前期池小，锚点占比高） |
| `selfPlay.rulesProbability` | 0.2 | 0.2 | 保持规则对手混合，避免自博弈塌缩 |
| `checkpointEveryUpdates` / `evaluateEveryUpdates` | 10 / 10 | 20 / 20 | 12 个完整检查点、12 次开发集评测 |
| `evaluation.seeds` | `[11000001]` | `[17000001, 17000998]` | 开发集 28 局提到 56 局，降低 `best.json` 选择噪声 |
| `seed` | 7 | 11 | 与上一版训练随机流不同 |

预计本机约 2.5 小时（smoke 实测训练吞吐 125～145 fps，1M 步纯训练约 2 小时，12 次开发集评测再约 25 分钟），产物约 3 GB（13 个检查点 × 141 MiB + 24 个快照 × 47 MiB + 冻结源码）。

### 训练

```powershell
$baseRun = 'ai/runs/full-winloss-melee4-duel3-30k'
$baseModel = Join-Path $baseRun (Get-Content (Join-Path $baseRun 'latest.json') -Raw | ConvertFrom-Json).model

python -m sns_ai.train `
  --config ai/configs/full-match-self-play-1m.json `
  --warm-start $baseModel `
  --out ai/runs/self-play-1m
```

`best.json` 仍只按开发集（对规则机器人、56 局）选择，分辨率有限。最终验收请用 `latest`，或把 2～3 个检查点都跑一遍配对评测。

### 验收：只看配对差，不看绝对胜率

`ai/configs/evaluation-mixed-1120-holdout-20261127.json` 是 20 个全新种子（18000001+）× 28 个席位，双方用同一套种子和同一个冻结对手，逐局配对。每个模型 1680 局，约 31 分钟。

```powershell
$run = 'ai/runs/self-play-1m'
$model = Join-Path $run (Get-Content (Join-Path $run 'latest.json') -Raw | ConvertFrom-Json).model
$suite = 'ai/configs/evaluation-mixed-1120-holdout-20261127.json'

python -m sns_ai.evaluate --model $model --opponent-model $baseModel --suite $suite --out ai/reports/self-play-1m-holdout.json
python -m sns_ai.evaluate --model $baseModel --opponent-model $baseModel --suite $suite --out ai/reports/control30k-1120-holdout.json
python eval-reports/compare_holdout.py ai/reports/control30k-1120-holdout.json ai/reports/self-play-1m-holdout.json ai/reports/self-play-1m-vs-30k.json
```

判据：

- `pairedMeanRewardDifference` 是新模型减 30k 的配对平均收益差；只有 `bootstrap95CI` 整体大于 0、且 `clustersCandidateAhead` 至少 16/20 才算变强。
- 不要用 `winRateCompletedOnly` 或 `meanRewardCompletedOnly` 的绝对水平判断强弱：4 人混战的天花板是 25% 胜率、-0.5 平均收益，混算之后的绝对数值必然偏负，与模型强弱无关。
- 20 个种子的配对设计可分辨约 ±3.5 个百分点；单个模式或单个对手的分组分辨率差得多，只在总体结论成立后再参考。

### 1M 结果（2026-11-27）

`ai/runs/self-play-1m`：245 次更新、2981 局、池 8 版、3.15 小时。对 30k 的配对对比见 `ai/reports/self-play-1m-vs-30k.json`（1680 局、20 个种子）：

| 分组 | 30k | 1M | 配对差 | 95% CI |
| --- | --- | --- | --- | --- |
| 全部 | 43.0% | 49.7% | +0.134 | [+0.099, +0.171] |
| duel | 54.2% | 62.5% | +0.167 | [+0.033, +0.308] |
| team | 53.3% | 60.1% | +0.135 | [+0.051, +0.217] |
| ffa | 28.9% | 34.9% | +0.123 | [+0.070, +0.175] |
| 对冻结 30k | 39.9% | 44.5% | +0.093 | [+0.007, +0.181] |

19/20 个种子簇向好；1204 局打平，分歧的 472 局里 293:179（符号检验 p≈1.5e-7）。尚未解决的两点：FFA 对冻结旧模型仍是 26.8%→27.6%，基本没有增益；训练后段出现撞 10000 决策上限的僵局（该 holdout 上 4/1680，开发集在 737k/983k/1003k 检查点分别为 2/4/1 局，早期检查点没有）。

### 若配对结果仍无差异

按顺序各建一个新实验（用 `--warm-start`，不要用 `--resume` 改奖励、课程或池配置）：

1. 用 `--resume` 把预算续到 200 万步，先确认瓶颈是不是训练量。
2. `selfPlay.maxSnapshots` 提到 12～16、`latestProbability` 降到 0.25，让对手分布更宽（锚点份额会同步变小，可把 `maxSnapshots` 控制在 12）。
3. `policyHiddenSizes` 提到 `[256, 256]`：架构变了就不能 warm-start，需要从零训练，成本另算。
