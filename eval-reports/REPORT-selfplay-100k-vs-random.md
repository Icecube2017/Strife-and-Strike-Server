# 100k 自博弈模型 vs 随机出牌基线

2026-11-27。评测对象是 `ai/runs/self-play-100k` 的最后一个检查点，对手是 `random-v1`（`AiRandomPolicy`，从合法候选里均匀抽样）。

## 设置

| 项目 | 值 |
| --- | --- |
| 模型 | `ai/runs/self-play-100k/checkpoints/step-000100352/model.zip`（numTimesteps 100352，245 次更新） |
| 对照 | 同一实验的 `step-000000000`（0 步、未训练，同网络结构） |
| 对手 | `random`（`AiRandomPolicy`，只从合法候选均匀抽样，RNG 与对局 RNG 分离） |
| 套件 | `eval-paired/suite-random-holdout-100k.json`：28 个（场景、席位）× 20 个未见种子 = 560 局 |
| 场景 | 2 个 1v1（duel）、3 个 2v2（team）、3 个 4 人混战（ffa） |
| 采样 | `deterministic=false`（按策略分布采样，与训练评估一致） |
| 种子 | 18000001…18018944，均不在训练种子区间 [1000, 999999] 内 |

结果文件：`eval-paired/selfplay-100k-vs-random.json`、`eval-paired/selfplay-0-vs-random.json`（每局含 reward、步数、结束原因，全部正常结束、无截断、无技术失败）。

## 结果

胜率（reward=+1 的局数占比），括号内为 95% Wilson 区间。

| 模式 | 局数 | 100k | 未训练（0 步） |
| --- | --- | --- | --- |
| 全部 | 560 | 49.8% [45.7, 53.9] | 47.9% [43.8, 52.0] |
| duel（1v1） | 80 | 66.2% [55.4, 75.6] | 62.5% [51.5, 72.3] |
| team（2v2） | 240 | 59.2% [52.8, 65.2] | 59.2% [52.8, 65.2] |
| ffa（4 人混战） | 240 | 35.0% [29.2, 41.2] | 31.7% [26.1, 37.8] |

胜负明细（100k / 未训练）：全部 279 胜 280 负 1 平 / 268 胜 290 负 2 平。

配对比较（同一 (场景, 席位, 种子) 逐局相减；按种子做 cluster bootstrap，20000 次重采样）：

| 模式 | 100k − 未训练 平均奖励差 | seed-cluster 95% CI |
| --- | --- | --- |
| 全部 | +0.038 | [-0.061, +0.143] |
| duel | +0.075 | [-0.100, +0.250] |
| team | 0.000 | [-0.133, +0.142] |
| ffa | +0.063 | [-0.088, +0.200] |

## 结论

1. 对随机出牌策略，100k 模型整体 49.8%，未训练的同结构网络 47.9%；配对差 +0.038，置信区间跨 0。**100k 训练相对"未训练"没有可检测的提升**，即使有效果也只有个位数百分点，落在噪声内。
2. 分模式看，duel 和 team 的胜率主要来自"随机对手很弱 + 出手顺序/角色强弱"，不是训练成果。未训练模型在两个 1v1 场景的先手席位 a 都是 85%，100k 分别只有 85%（rondo）和 60%（ranger）；4 人混战里席位固定对应角色（不随场景轮换顺序变化），a（安德宁）在各场景 55–85%，c/d（樊求、妮可）只有 10–30%。同一套 560 局里，角色/席位差异远大于训练差异。
3. ffa 模式两者都低于 50%（35.0% / 31.7%），但 4 人局"随机水平"是 25%，所以仍高于随机；这属于模式难度，不是训练失败。
4. 该实验自身的训练曲线也吻合：`metrics/progress.csv` 的 `rollout/ep_rew_mean` 在 4 万步后就围绕 0 波动（-0.16…+0.08），没有持续上升；开发种子上的规则对手评测（28 局）为 32%→46%→50%→46%→43%，`best.json` 选的还是 61440 步。

## 注意

- 本结论只针对"对随机出牌"这一个弱对手。天花板效应明显（duel/a 未训练已 85%），想区分模型强弱应改用规则对手或历史快照互评；该实验自带的规则对手评测（单开发种子、28 局）是 42.9%。
- 560 局按种子聚成 20 个 cluster，置信区间已按 cluster 重采样；不要把它当作独立的 560 个样本。
- 运行环境问题：当前 DSH 沙箱给子进程虚拟化了 PID，`ai/src/sns_ai/bridge.py` 里 `psutil.Process(backend_pid).parents()` 会抛 `NoSuchProcess`。`bridge.py` 属于该实验的冻结运行源码，改文件会破坏 `verify_source` 契约，因此用 `eval-paired/run_eval_sandboxed.py` 在进程内把 `psutil.Process.parents` 置空后调用评测入口。正式修复应在 `bridge.py` 里对这段记账代码包 `try/except psutil.Error`，并按实验迁移流程处理。
- 复现命令：

```powershell
$env:SNS_DART='D:\Flutter\flutter\bin\cache\dart-sdk\bin\dart.exe'
python eval-paired\run_eval_sandboxed.py `
  --model ai/runs/self-play-100k/checkpoints/step-000100352/model.zip `
  --suite eval-paired/suite-random-holdout-100k.json `
  --out eval-paired/selfplay-100k-vs-random.json
```

单次约 9 分钟（560 局，522 s）。统计脚本：`eval-paired/summarize_eval.py`、`eval-paired/compare_evals.py`。
