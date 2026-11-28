# 混战加权实验报告（winLoss，warm-start 10k → 30k）

日期：2026-10-31 · 基线模型：`ai/runs/full-winloss-10k`（10240 步，holdout 37.7%）

## 结论（先看这里）

1. 按你的要求改权并续训后，**同一套 holdout 560 局从 37.7% 升到 43.8%（+6.1 pp）**，看起来是正收益。
2. 但加了一组控制实验（同样 30k 步、保持原权重）后，**这 +6.1 pp 里约 +4.6 pp 来自「多跑 20k 步」，加权本身只有 +1.4 pp**（配对 95% 区间含 0）。
3. **混战（FFA）单独看：+1.7 pp（29.2% → 30.8%，区间含 0，只有 5/10 个种子簇占优）。** 训练里混战样本从 25% 提到 65.7%（约 2.6 倍），混战胜率几乎没动。
4. 因此假设「混战差是因为训练里混战样本只占 25%」**不成立**：混战样本不是瓶颈。**必须进入第二类工作（对手池 / 自博弈）**，并补上混战专属的奖励与目标选择。
5. 补充证据：三组模型在 FFA 对 `rules` 的胜率分别是 26.7% / 24.2% / 28.3%，而 4 人局随机水平就是 25%。**混战对启发式基本停在随机水平**，而单挑能到 51%～60%，说明这是能力结构问题，不是曝光量问题。

## 一、本次改动

| 项目 | 基线 | 本次实验 |
| --- | --- | --- |
| 奖励 | winLoss | winLoss（不变） |
| 单挑（duel）权重 | 6 | 3 |
| 2v2（team）权重 | 1 | 1（未改动） |
| 混战（ffa）权重 | 1 | 4 |
| 一个采样循环的配比 | 单挑 50% / 2v2 25% / 混战 25% | 单挑 16.7% / 2v2 16.7% / 混战 66.7% |
| 步数 | 10000（实际 10240） | warm-start 自 10240 起，再跑 30000（实际 30720） |

- 配置：`ai/configs/full-match-winloss-melee4-duel3.json`
- 说明：本仓库 `ai/README.md` 把课程写作「单挑、2v2、混战」，且原配比下混战恰为 12/48 = 25%，所以这里把「混战」按 FFA 处理，2v2 权重保持 1。
- warm-start 语义为「只继承 policy+critic 权重，重置优化器、rollout 与步数」（`train.py` 中记录在 `run.json.warmStartedFrom`），因此两个 30k 实验条件对等。

## 二、训练事实

| 运行 | 配置 | 仿真步数 | 局数（单挑/2v2/混战） | 实际配比 | 用时 |
| --- | --- | --- | --- | --- | --- |
| 基线 | `full-match-winloss.json` | 10240 | 63（32/13/18） | 51/21/29% | 166 s |
| 控制组 | `full-match-winloss-control30k.json` | 30720 | 192（96/47/49） | 50/24/26% | 379 s |
| 本次实验 | `full-match-winloss-melee4-duel3.json` | 30720 | 198（37/31/130） | 19/16/66% | 402 s |

两次 30k 训练均为 15 次 PPO 更新、seed 7、2 worker、CPU，未出现技术失败（`failures/` 为空，`summary.json` 均为 `completed`）。

## 三、同一套 holdout 560 局的结果

评测套件：`ai/configs/evaluation-mixed-560-holdout-20261031.json`（10 个种子 × 28 个席位 × rules/random），随机采样、逐局配对，与基线 37.7% 完全同一批对局。

| 对手 | 模式 | 基线 10k | 控制组 30k（原权重） | 实验组 30k（混战×4） |
| --- | --- | --- | --- | --- |
| 全部 | 全部 | 37.7% (211/560) | 42.3% (237/560) | **43.8% (245/560)** |
| 全部 | 单挑 | 51.2% (41/80) | 60.0% (48/80) | 53.8% (43/80) |
| 全部 | 2v2 | 45.8% (110/240) | 49.6% (119/240) | 53.3% (128/240) |
| 全部 | 混战 | 25.0% (60/240) | 29.2% (70/240) | **30.8% (74/240)** |
| rules | 全部 | 35.7% (100/280) | 36.1% (101/280) | 38.6% (108/280) |
| rules | 混战 | 26.7% (32/120) | 24.2% (29/120) | 28.3% (34/120) |
| random | 全部 | 39.6% (111/280) | 48.6% (136/280) | 48.9% (137/280) |
| random | 混战 | 23.3% (28/120) | 34.2% (41/120) | 33.3% (40/120) |

## 四、归因：加权 vs 多训练

配对比较（同一批 560 局，按种子簇做 20000 次 bootstrap）：

**A. 控制组 30k（原权重）− 基线 10k = 纯「多跑 20k 步」效应**

- 总胜率 +4.6 pp，配对平均奖励差 +0.0929，95% 区间 [+0.0464, +0.1357]（不含 0），9/10 个种子簇占优
- 混战 +4.2 pp，区间 [−0.0250, +0.1833]（含 0）
- 提升主要由单挑（+8.8 pp）与对 random 的对局（39.6% → 48.6%）贡献；对 rules 几乎没动（+0.4 pp）

**B. 实验组 30k（混战×4）− 控制组 30k（原权重）= 纯「加权」效应**

- 总胜率 +1.4 pp，配对平均奖励差 +0.0286，95% 区间 [−0.0286, +0.0821]（**含 0**），5/10 个种子簇占优
- 混战 +1.7 pp，区间 [−0.0917, +0.1583]（**含 0**），5/10 个种子簇占优
- 单挑 −6.2 pp，区间含 0；2v2 +3.7 pp，区间 [+0.0167, +0.1333]（2v2 权重没变，属溢出的迁移效应）

即：**加权带来的点估计是 +1.4 pp（混战 +1.7 pp），在噪声范围之内**；而同样的算力花在「继续训练」上有 +4.6 pp。

## 五、假设为什么不成立（结构性证据）

1. 混战曝光量提高 2.6 倍后，混战胜率只从 29.2% 动到 30.8%；训练里混战占 66% 也一样。
2. 混战对 `rules` 三组模型分别是 26.7% / 24.2% / 28.3%，4 人局随机水平 25%。**模型在 4 人局里对启发式对手没有可利用的优势**，而单挑对同一对手能到 51%～60%。
3. 训练中 60 个混战 4 座组里「至少一个座位获胜」的比例：73% → 88% → 83%，同样接近随机下的期望（1−0.75⁴ ≈ 68%）。
4. 只加同一种对手（rules）的样本，边际收益很快见底：30k 步对 rules 的胜率只 +0.4 pp（控制组），换权重后再 +2.5 pp。

## 六、下一步建议（按性价比排序）

1. **对手池 / 自博弈**（第二类工作）：混战弱在「面对同一批 rules 机器人没有优势」，靠加样本无法产生新信息。先做多档 rules 变体 + 随机/贪心混合池，再进 self-play。
2. **混战专属奖励与信用分配**：4 人局用名次/相对分而不是纯胜负（现为 winLoss），并对 FFA 加入「集火领先者」「避免送分」等目标选择信号，否则同一条胜负奖励对 3 个对手的信用分配几乎不可学。
3. **评测口径**：训练中每 10 次更新跑的开发集只有 28 局（1 个种子），本次它给出「实验组 57.1% vs 控制组 32.1%」的相反结论，而 560 局 holdout 只有 +1.4 pp。**不要用 28 局开发集做取舍**；至少用中规模配对套件，或直接看 holdout。
4. 若继续只做课程调参，把算力用在训练步数上比用在权重上更有效（+4.6 pp vs +1.4 pp）。

## 七、口径与局限

- 评测为随机采样（`deterministic=false`），按逐局配对比较；560 局只有 10 个种子簇，bootstrap 区间偏宽，属探索性估计。
- 两个 30k 实验都从 10240 步权重 warm-start 且重置优化器，因此 A/B 对等；但「多训练」效应里同时包含「优化器重置 + 更多步数」，未进一步拆分。
- 加权实验同时改变了单挑权重（6→3），所以 B 检验的是「整套课程改动」，不是「只提混战」的干净实验；若要单变量归因，需再跑一组「只把混战 1→4、单挑仍为 6」。
- 未做 seed 重复（每组 1 个训练 seed），训练侧随机性只由评测配对吸收。

## 八、复现

```powershell
# 实验组
python -m sns_ai.train --config ai/configs/full-match-winloss-melee4-duel3.json --steps 30000 `
  --warm-start ai/runs/full-winloss-10k/checkpoints/step-000010240 --out ai/runs/full-winloss-melee4-duel3-30k
# 控制组
python -m sns_ai.train --config ai/configs/full-match-winloss-control30k.json --steps 30000 `
  --warm-start ai/runs/full-winloss-10k/checkpoints/step-000010240 --out ai/runs/full-winloss-control30k
# 同一套 holdout 560 局
python eval-reports/run_eval.py --model ai/runs/full-winloss-melee4-duel3-30k/checkpoints/step-000030720/model.zip `
  --suite ai/configs/evaluation-mixed-560-holdout-20261031.json --out eval-reports/winloss-melee4-duel3-holdout.json
# 配对/分模式比较
python eval-reports/compare_holdout.py eval-reports/winloss-control30k-holdout.json `
  eval-reports/winloss-melee4-duel3-holdout.json eval-reports/melee4-vs-control30k.json
```

## 九、产物

| 文件 | 内容 |
| --- | --- |
| `ai/configs/full-match-winloss-melee4-duel3.json` | 本次实验训练配置（混战 4 / 单挑 3 / 2v2 1，30k 步） |
| `ai/configs/full-match-winloss-control30k.json` | 控制组配置（原权重，30k 步） |
| `ai/runs/full-winloss-melee4-duel3-30k/` | 实验组完整运行（含 `run.json` 血统、检查点、指标） |
| `ai/runs/full-winloss-control30k/` | 控制组完整运行 |
| `eval-reports/winloss-melee4-duel3-holdout.json` | 实验组 560 局评测 |
| `eval-reports/winloss-control30k-holdout.json` | 控制组 560 局评测 |
| `eval-reports/melee4-vs-winloss-comparison.json` | 实验组 vs 10k 基线（配对 + 分模式） |
| `eval-reports/control30k-vs-winloss.json` | 控制组 vs 10k 基线（纯多训练效应） |
| `eval-reports/melee4-vs-control30k.json` | 实验组 vs 控制组（纯加权效应） |
| `eval-reports/compare_holdout.py` | 配对比较脚本 |
