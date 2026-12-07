# 按战斗模式拆分训练与单独测试

2026-12-07。目标：验证「`team` 与 `ffa` 的策略需求不同」这一假设，方法是让两个专家模型分别只在该模式下继续训练，再用同一份冻结套件按模式做配对评测，并与同预算的混合训练对照。

本文只描述开发筛选流程，不是独立发布验收；所有结果都带 `strengthCertified: false`。

## 现状

当前正式训练使用一个共享网络，`duel` / `team` / `ffa` 三种模式同时采样，模式只作为观察里的一个输入特征。课程权重使三种模式的回合数近似相等（`duel` 权重 6，`team`/`ffa` 权重 3）。评测报告本来就按模式分组，`screening.py compare` 会输出 `snapshot/team`、`snapshot/ffa` 等分模式配对差。

现有 100k 共享模型（`composable-official-1024-v1.1`）在 840 局开发集上对规则机器人：

| 模式 | 完成局 | 胜率 | 平均收益 |
| --- | ---: | ---: | ---: |
| duel | 168 | 51.2% | +0.030 |
| team | 336 | 50.3% | +0.009 |
| ffa | 335 | 42.1% | -0.158 |

FFA 明显是短板，支持“分开训练”的动机；但这是开发集观察，不是强度认证。

## 方案

所有变体从**同一个共享 100k 检查点**热启动（`--warm-start`），只改变训练回合的组成：

| 变体 | 训练 cases | 预算 | 作用 |
| --- | --- | ---: | --- |
| 共享基线 | `duel/team/ffa` 混合 | 已有 100k | 参照；同时作为冻结对手 |
| `mode-team` | 仅 `team`（2v2） | +30k | team 专家 |
| `mode-ffa` | 仅 `ffa`（4 人混战） | +30k | ffa 专家 |
| `mixed-control` | `duel/team/ffa` 混合 | +30k | 排除“只是多训了 30k”的解释 |

- 引擎、观察编码、候选评分器、动作空间和内容都不变，只是 `cases` 列表被过滤；生成的配置仍指向完整场景目录，冻结资产里保留全部场景，因此专家模型也能在未见过的模式上评测。
- 热启动只继承策略/价值权重，优化器、步数、rollout 和回放都是新的；不要把这种实验写成 `--resume`。
- 训练期间的开发评测会随配置只剩目标模式（`team` 或 `ffa`，336 局），`best.json` 也只在该模式内选择。
- 预冻结的 `acceptance-suite.json` 仍按原有规则补全留出角色，覆盖三种模式；本次比较不使用它做发布认证。

## 文件

| 文件 | 用途 |
| --- | --- |
| [mode_split.py](mode_split.py) | 从共享课程生成 `mode-team` / `mode-ffa` / `mixed-control` 配置与 manifest；`report` 子命令把 compare 结果按模式拉平 |
| [run_mode_split.ps1](run_mode_split.ps1) | 一键生成配置、准备套件、训练、评测、配对比较；`-PlanOnly` 只打印命令 |
| [test_mode_split.py](test_mode_split.py) | 过滤、控制组、manifest、报告解析的单元测试 |
| `mode-split/configs/` | 已生成的配置与 `manifest.json`（含基线与检查点 SHA-256） |
| `mode-split/screening/official-v1/` | 从共享基线生成的冻结开发套件（`smoke` / `screen` / `extension`） |

`mode-split/` 是运行产物目录，已在 `.gitignore` 中忽略；配置由脚本确定性生成。

## 运行

在仓库根目录执行。默认每变体 30k 步、4 个评测进程、2520 局/模型的 `screen` 套件。

```powershell
# 先看完整计划，不训练、不写文件
./ai/run_mode_split.ps1 -PlanOnly

# 正式跑：生成配置 -> 准备套件 -> 三个变体训练 -> 评测 -> 比较 -> 报告
./ai/run_mode_split.ps1 -Steps 30000 -Workers 4
```

也可以分步执行：

```powershell
$env:PYTHONPATH = 'ai/src'

# 1. 生成配置（可重复执行，覆盖同名文件）
python ai/mode_split.py prepare `
  --base-config ai/generated/curricula/composable-official.json `
  --base-run ai/runs/composable-official-1024-v1.1 `
  --out mode-split/configs --steps 30000

# 2. 冻结开发套件；必须从共享基线 run 生成，不要从专家 run 生成
python ai/src/sns_ai/screening.py prepare `
  --run ai/runs/composable-official-1024-v1.1 `
  --out mode-split/screening/official-v1

# 3. 训练（输出目录必须不存在；同一命令只跑一个变体）
python -m sns_ai.train `
  --config mode-split/configs/mode-team.json `
  --warm-start ai/runs/composable-official-1024-v1.1/checkpoints/step-000100352/model.zip `
  --steps 30000 `
  --out ai/runs/mode-split/mode-team-30000

# 4. 评测：每个模型都面对同一个冻结基线对手和同一套种子
python -m sns_ai.evaluate `
  --model ai/runs/mode-split/mode-team-30000/checkpoints/step-000030208/model.zip `
  --opponent-model ai/runs/composable-official-1024-v1.1/checkpoints/step-000100352/model.zip `
  --suite mode-split/screening/official-v1/screen.json `
  --out ai/reports/mode-split/candidate-mode-team.json `
  --workers 4 --worker-threads 1

# 5. 与基线报告做分模式配对比较
python ai/src/sns_ai/screening.py compare `
  --suite mode-split/screening/official-v1 --stage screen `
  --candidate ai/reports/mode-split/candidate-mode-team.json `
  --baseline ai/reports/mode-split/baseline.json `
  --opponent ai/runs/composable-official-1024-v1.1/checkpoints/step-000100352/model.zip `
  --out ai/reports/mode-split/mode-team-comparison.json

# 6. 汇总
python ai/mode_split.py report ai/reports/mode-split/*-comparison.json
```

检查点步数会向上取整到完整 rollout（`256 × 2 = 512`），30,000 步实际是 30,208，以 `latest.json` 为准；脚本会自动读取。

## 判读

主指标是候选减基线的**配对平均收益差**（-1/0/+1），同一场景、席位、种子、对手成对：

- 看 `snapshot/team` 判断 team 专家是否真的在 team 变强；看 `snapshot/ffa` 判断 ffa 专家。
- 同时看另一个模式的 `snapshot/*` 行：专家可能在目标模式变强、在别的模式退化。`screening` 的 `reject` 判据会检查所有分组的下界。
- 与 `mixed-control` 的比较是更严格的“同预算”对照；与共享基线的比较还包含“多训 30k”的效应。
- 不要用绝对平均收益跨模式比较：4 人混战的平均收益上限本身就低于单挑。
- 20 个种子簇给的是探索性 95% 区间；这不是独立发布验收，也不能据此声称棋力已认证。

## 局限与注意事项

- `team` 训练场景目前只有 2v2（`twoTeams`）；房间规则里的 `threeTeams`（2v2v2，6 人）没有对应课程，本文方案覆盖不到。
- 专家模型只适合按模式路由使用；正式房间接入仍是独立开发事项。当前没有模型通过新版独立验收。
- 从共享模型热启动是为了隔离“数据组成”这一变量。若要从随机初始化直接训练专家，可省略 `--warm-start`，但 30k 步通常不足以从零学好，且与基线不可比。
- 开发套件与运行时源码绑定：改了 `ai/src/sns_ai`、内核或 Dart 可执行文件后，必须重新生成套件并重新评测基线。
- 评测种子 `21000001` 起是开发筛选种子，不能混作训练或独立验收种子。
- 本机沙箱会阻止写入 `ai/` 子目录和多进程管道；运行训练/并行评测需要完全权限（或把输出目录放到可写位置后自行改路径）。在受限会话里，`run_mode_split.ps1` 会把 `mode-split/shim` 加入 `PYTHONPATH`，规避 `psutil` 在祖先进程已退出时抛错；该补丁只影响进程祖先遍历，不改变训练语义，正常环境下可忽略或删除。

## 已完成的冒烟验证

2026-12-07，用 `mode-team` 配置从 100k 共享检查点热启动跑 512 步（1 次 PPO 更新）：

- 训练 2 局，`episodesByMode = {team: 2}`，`resolvedCases` 仅 `team`（672 个 cases）。
- 冻结资产仍含 1800 个场景（三种模式），因此跨模式推理可用。
- 该检查点通过 `screening.py check-model`：角色隔离、种子范围和 2520 局套件覆盖均满足。
- 在 team + ffa 的 4 局探针中全部完成，无技术失败或截断。
- `python -m unittest ai.test_mode_split -v`：6 项通过。

这些只证明流程与契约可用，不构成强度结论。
