---
name: tdx-adjust-factor
description: 为本地通达信(TDX) A股 .day 日线数据计算前复权(forward-adjusted)与后复权(backward-adjusted)价格。复权因子由本地 gbbq 权息文件自算，零外部依赖、可离线复现。两套口径算法不同、用途不同：比例因子法（累计乘子，涨跌幅真实，回测/止损/收益统计用）与仿射法（Q = mul×P + add，价位对齐通达信官方显示，但涨跌幅被常数平移放大）。回测收益与止损一律用比例法 + 前复权；后复权只能用比例法。用于量化回测的跨除权日价格连续性、K线复权、技术指标计算；当用户提到复权、前复权、后复权、adj_factor、TDX 数据复权、除权缺口、分红送转价格跳空时触发本 Skill。
version: 3.2.0
display_name: 通达信复权因子
display_name_en: TDX Adjust Factor
description_zh: 为本地通达信 A 股 .day 日线计算前复权与后复权价格，复权因子由本地 gbbq 权息文件自算，零外网依赖、可离线复现。双口径算法不同、用途不同：比例因子法（涨跌幅真实，回测/止损/收益统计用）与仿射法（价位对齐通达信官方显示，涨跌幅失真）。回测收益与止损一律用比例法。
description_en: Compute forward- and backward-adjusted prices for local Tongdaxin (TDX) A-share daily bars. Factors are derived locally from the gbbq dividend/split file with no network dependency. Two models with different purposes: the ratio model (returns and stop-loss math are faithful to real price moves; use it for backtests and performance) and the affine model (matches official TDX price levels but distorts percentage changes). Use ratio + forward adjustment for returns and stop-loss; backward adjustment requires ratio.
author: Harker989
agent_created: true
---

# TDX A股复权因子工具

> **算法与基准是两个独立维度：算法决定「数字真不真」，基准决定「从哪一天起算」。**
> **回测收益、止损、跟踪止盈、绩效统计 → 一律用比例法（`--algo ratio`），基准取前复权；**
> **只有需要价位对齐通达信官方显示时才用仿射法（`--algo affine`，默认）；后复权只能用比例法。**
>
> 理由（实测，601336 全历史 3,605 天）：
>
> | | 不复权 | 仿射法 | 比例法 |
> |:--|--:|--:|--:|
> | 跌破 −10% 次数 | 5 | **38**（放大 7.6 倍，止损被误触发） | **5** |
> | 单日最大跌 | −10.01% | −23.71% | −10.01% |
> | 日波动率 std | 2.47% | 3.85% | **2.46%** |
>
> 算法差异源于公式本身：仿射 `Q = (mul×P + add) × scale` 中 `add` 承载现金分红的**固定金额截距**，常数平移改变比值分母，涨跌幅被系统性放大；比例 `Q = P × factor(d) / factor(b)` 纯乘性无截距，复权涨跌幅 ≈ 不复权涨跌幅。
> 基准差异只是**等比缩放**：同算法下前复权与后复权的总收益完全相同（仿射 328.2% / 328.2%，比例 171.1% / 171.1%），因为 `factor(基准)` 是公因子直接约掉。
> 后复权禁用仿射：`scale = P首/Q首`，而首日 `Q` 可能为负（茅台首日 `Q = −302.83` → `scale = −0.1608`），整条序列符号翻转。

## 使用前置条件（使用前先确认）

**以下 4 项缺一不可。未满足时脚本会明确报错，或输出 `status=NO_FACTOR`（等同原始价，不可当作复权结果使用）。**

| # | 前置条件 | 验证方式 | 缺失后果 |
|:--:|:--|:--|:--|
| 1 | 本机已安装通达信客户端，本地有 `vipdoc/<sh\|sz>/lday/*.day` 日线 | 能看到 `sh600519.day` 一类文件 | `adjust` 无输入 |
| 2 | 客户端已生成权息文件 `T0002/hq_cache/gbbq` | 文件存在且非空 | `build-local` 无法计算因子 |
| 3 | Python 3.9+；`build-local` 另需 `pip install pytdx` | `python -c "import pytdx"` | 建库失败；其余命令仅用标准库 |
| 4 | 已至少执行一次 `build-local` 生成因子库 | `info` 显示本地因子条数 > 0 | 输出 `NO_FACTOR`，不是有效复权结果 |

**不需要**：联网、账号或任何第三方数据接口。因子全部由本地 gbbq 自算。

### 路径配置（三选一，优先级从高到低）

| 配置方式 | TDX 根目录 | gbbq 文件 | 因子库 |
|:--|:--|:--|:--|
| 命令行参数 | `--tdx-dir` | `--gbbq` | `--cache-db` |
| 环境变量 | `TDX_ROOT` | `TDX_GBBQ` | `TDX_ADJ_CACHE_DB` |
| 自动探测 | 常见安装路径，找到 `sh/lday` 即采用 | 由 TDX 根目录推导 | 当前目录 `adj_factors_local.db`，否则 Skill 内置 `cache/` |

自动探测未命中时脚本会打印明确提示，显式传 `--tdx-dir` 或设 `TDX_ROOT` 即可。

### 首次使用最小命令

```bash
python scripts/tdx_adjust.py build-local --tdx-dir <TDX_ROOT>   # 建库，一次
python scripts/tdx_adjust.py check                              # 校验完整性
python scripts/tdx_adjust.py adjust --input <文件.day> --mode both --output-dir ./out
```

**时效提醒**：gbbq 由通达信客户端更新，长期不登录会导致权息事件滞后；行情更新后先重跑 `build-local` 再复权。

## 概述

对本地 TDX `.day` 二进制日线执行前复权 / 后复权，输出带完整溯源列（原始价、因子、缩放比）的 CSV 或 TDX `.day`。不修改源文件；volume 与 amount 不复权。

**因子唯一来源：本地 `gbbq` 权息文件自算。** 无需联网、无需账号、无需任何第三方数据接口。一次性建库后可长期离线使用。

**两套口径并存**，用 `--algo` 切换，默认 `affine`（仅为兼容旧调用；**回测与止损请显式传 `--algo ratio`**）：

| 口径 | 公式 | 因子列 | 涨跌幅真实性 | 负价 | 什么时候用 |
|:--|:--|:--|:--|:--|:--|
| `affine`（默认） | `Q = (mul×P + add) × scale` | `aff_mul` / `aff_add` | **失真**（常数平移放大，−10% 显示 −24%） | 早期可能出现 | 价位对齐通达信官方、看 K 线、人工核对 |
| `ratio` | `Q = P × factor(d) / factor(b)` | `adj_factor` | **真实**（≈ 不复权涨跌幅） | 永不出现 | **回测、止损、跟踪止盈、绩效统计**、与外部因子对账 |

## 触发场景

- 通达信本地数据出现除权除息跳空，需还原价格连续性
- 回测前统一处理全市场历史行情
- 对比不同时期价格（跨分红送转）
- 核查某只股票的复权因子覆盖是否完整
- 建立 / 更新全市场复权因子库
- 需要与外部复权因子（第三方 `adj_factor` 序列）逐值对账
- 持仓跨除权日，需判断止损是否触发

## 复权口径（双算法）

### 仿射法（默认，与通达信官方前复权逐日对齐）

```
Q = (aff_mul × P + aff_add) × scale
scale = P_b / (aff_mul_b × P_b + aff_add_b)     b = 基准日
```

`b` 默认：前复权 = 行情末日，后复权 = 行情首日。锚定**行情端**而非因子表端，保证前复权末日、后复权首日与原始价一致。

**为什么用它对齐官方**：现金分红是**固定金额**，除权关系 `P_after = (P_before − D + R·K)/(1+S+R)` 本身就是带截距的一次函数。仿射法的 `mul`/`add` 两项恰好对应真实公式的两项，可精确还原价位。100 只高分红股逐日对标通达信官方前复权实测：**中位误差 0.000004%、最坏 0.094%、100/100 达标**。

**为什么它不能用于收益计算**：`add` 是常数，平移改变比值分母。实测 601336 跌破 −10% 触发 38 次（真实 5 次）、单日最大跌显示 −23.71%（真实 −10.01%）、日波动 3.85%（真实 2.47%）。`add` 越负扭曲越大。

因子缺失日用 forward-fill（`<= d` 最近参数），绝不使用未来因子。

### 比例因子法（`--algo ratio`，收益口径首选）

```
f = P_prev × (1+S+R) / (P_prev − D + R×K)      单次除权倍数
factor(d) = ∏ f_i                               累计乘子，首日归一 1.0
qfq: Q = P × factor(d) / factor(行情末日)
hfq: Q = P × factor(d) / factor(行情首日)
```

**能力**：纯乘性、无截距，因此 ①**早期不会出现负价**；②**复权后涨跌幅 ≈ 不复权涨跌幅**（实测 std 2.46% vs 2.47%、最大跌 −10.01% vs −10.01%），止损阈值保持原义；③**任意基准下收益率相同**（`factor(基准)` 是公因子，直接约掉）。

**代价**：把固定金额派息 `D` 折成比例，等于假设「分红与股价成正比」，因子随历史价格水平漂移，**绝对价位偏离官方**。100 只高分红股实测：中位误差 1.79%、最坏 22.36%、仅 7/100 达标（同批样本仿射法 100/100）。

**结论**：**要收益用比例，要价位用仿射**。两者算出的数字不同，同一份回测里切换口径等于换了一套结论——回测前先定口径并全程锁死。

### 基准怎么选（前复权 / 后复权）

基准只影响「哪一天价格 = 原始价」，是**等比缩放，不改变任何收益率判断**。实测四组合（601336）：

| 组合 | 首日 Q | 末日 Q | 总收益 |
|:--|--:|--:|--:|
| 仿射 + 前复权 | 12.19 | 52.19 | +328.2% |
| 仿射 + 后复权 | 26.44 | 113.20 | +328.2% |
| 比例 + 前复权 | 19.25 | 52.19 | +171.1% |
| 比例 + 后复权 | 26.44 | 71.69 | +171.1% |

同算法下两个基准的收益差 **0.0pp**。所以：

| 场景 | 基准 |
|:--|:--|
| 持仓管理、止损判断（要与盘面价对照） | **前复权**（末日 = 原始价，浮盈直接对应实际下单价） |
| 算绝对累计收益、长周期净值 | 后复权 |
| **建仓日定点复权（最严谨）** | 用 `--as-of <建仓日>`（前复权）或 `--base-date <建仓日>`（后复权）——买入日复权价 = 实际成交价，成本价可直接入模型 |

**后复权禁用仿射**：`scale = P首/Q首`，而首日 `Q` 可能为负（茅台首日 `Q = −302.83` → `scale = −0.1608`），整条序列符号翻转（600519 后复权 5,098 条中 2,526 条 ≤0）。

## 因子算法（本地 gbbq）

### 仿射参数递推

```
倒序递推，锚定行情末日 mul=1, add=0；跨过除权日 e 时（k = 1+S+R）：
  add' = add + mul × (−D + R×K) / k
  mul' = mul / k
  D = 派息/10, S = 送转/10, R = 配股/10, K = 配股价（每股）
```

### 比例因子递推

```
正序递推，sigma 初值 1.0；在每个交易日先处理所有「事件日 <= 当日」的事件：
  f = P_prev × (1+S+R) / (P_prev − D + R×K)
  sigma *= f ；factor(当日) = sigma
  P_prev = 上一交易日的不复权收盘（不是复权价）
  同一停牌段内连续两次除权 → 第二个事件的 P_prev 用第一个事件的理论除权价 P_prev/f
  分母 <= 0（累计分红超过股价）→ 跳过该次除权，保持因子不变，不产生负因子
```

### 两法共用规则

- 只取 gbbq `category=1`（除权除息）；category=5/9 为股本变动记录，不参与因子计算
- **未来事件剔除**：事件日 > 该股行情末日的除权记录一律不施加（否则会把尚未实施的除权平移到最新价，601336 曾因此偏差 2.46%）
- 除权日停牌 → 仿射倒序递推天然顺延至复牌前一根 bar；比例法用理论除权价传递
- 逐日因子与除权事件对应关系见 `references/gbbq_format.md`

### 仿射法的固有边界：早期可能负价

仿射法把历史价外推到最新尺度，当**累计分红超过当年股价**时会得到负值。这不是 bug——**通达信官方前复权同样如此**：茅台（600519）官方前复权 2007-07-24 即为 **−225.38**，最小 −253.06，负价延续至 2016-09-29。本工具仿射序列与官方在该段**绝对误差中位 0.0095 元**（四舍五入到分的量级），负价条数完全一致。

影响范围（100 只高分红股实测）：负价高度集中在 **2021 年以前**，2022 年起归零。脚本会对每个 `≤0` 价格告警；回测场景应从该股**首个正价日**起算，或直接使用 CSV 中首个正价日之后的记录。

### 仿射法的第二个固有边界：常数平移会放大涨跌幅

`Q = P + add` 中 `add` 是常数，**平移会改变比值的分母**，因此复权后的单日涨跌幅不等于真实涨跌幅。

实测：601088 真实跌幅 −7.90%（26.20→24.13），`add=−12.6` 时复权成 13.60→11.53，显示 **−15.22%**。`add` 越负（即越早期、累计分红越多），扭曲越大。

对策略的影响（100 只高分红股，`MIN_PCT_CHG=2.5%` 阈值）：2023 年起窗口较轻微；2015 年起窗口显著放大，达标天数 30,078 vs 不复权 21,641（**+39%**）。

**推论**：仿射复权价适合做「持仓估值、跨期价格比较、K 线连续性」；若策略信号依赖涨跌幅阈值，需意识到该阈值在仿射口径下已不是真实涨跌幅。这一特性与通达信官方一致，不是本工具引入的偏差。

## 标准工作流

### Step 1 — 检查因子覆盖

```bash
python scripts/tdx_adjust.py info --code 600519
```

输出本地因子条数与起止日期。若显示 `本地gbbq因子: 0` 或目标股票无数据 → 进入 Step 2。

### Step 2 — 建立本地因子库（无需联网）

```bash
# 全市场（扫描 vipdoc 下全部沪深 A 股）
python scripts/tdx_adjust.py build-local --tdx-dir <TDX_ROOT>

# 单只 / 清单
python scripts/tdx_adjust.py build-local --codes 600519
python scripts/tdx_adjust.py build-local --codes-file codes.txt
```

`--codes` / `--codes-file` 优先于 `--tdx-dir`（后者仅用于 `.day` 定位根目录）。以 `INSERT OR REPLACE` 写入，可重复执行；源数据更新后重跑即可刷新。

### Step 3 — 入库后校验

```bash
python scripts/tdx_adjust.py check --report ./check_report.json
```

逐股检查「TDX 行情日 ⊆ 本地因子日」，输出缺口清单。退出码 0 = 无缺口，非 0 = 存在缺口。

### Step 4 — 执行复权

```bash
# 默认仿射口径
python scripts/tdx_adjust.py adjust --input <文件.day> --mode both --output-dir ./out
python scripts/tdx_adjust.py adjust --input <lday目录> --pattern "sh6*.day" --limit 10 --output-dir ./out

# 比例口径（与外部 adj_factor 序列对账时）
python scripts/tdx_adjust.py adjust --input <文件.day> --algo ratio --mode qfq --output-dir ./out_ratio
```

`--precision 2` 提供两位小数口径；默认 4 位小数。输出文件名固定为 `<代码>.<algo>.<mode>.csv`（如 `sh600519.affine.qfq.csv`），两种口径不会互相覆盖。

### Step 5 — 一致性自检

```bash
python scripts/tdx_adjust.py verify --input <文件.day>
python scripts/tdx_adjust.py verify --input <文件.day> --algo ratio
```

检查三项不变量：前复权末日≈原始末日、后复权首日≈原始首日、基准端因子归一，容差 0.005。两种口径都适用。

## 命令参考

| 子命令 | 用途 | 关键参数 |
|:--|:--|:--|
| `info` | 查看本地因子覆盖（同时显示两套因子） | `--code`、`--tail N` |
| `build-local` | **本地 gbbq 建因子库（主路径，一次写入两套口径）** | `--codes` / `--codes-file` / `--tdx-dir`、`--gbbq` |
| `check` | 入库后完整性校验 | `--codes` / `--codes-file`、`--tdx-dir`、`--report` |
| `adjust` | 单文件或目录复权 | `--algo affine\|ratio`、`--mode qfq\|hfq\|both`、`--as-of`、`--base-date`、`--precision`、`--output` / `--output-dir`、`--output-format csv\|day`、`--pattern`、`--limit` |
| `verify` | 复权结果一致性自检 | `--input`、`--algo`、`--precision` |

所有子命令支持 `--cache-db`。`--as-of` 指定前复权定点基准，`--base-date` 指定后复权基准，均接收 `YYYY-MM-DD`。`--algo` 默认 `affine`（兼容旧调用），但**收益/止损类任务必须显式传 `ratio`**。

## 输出字段

CSV 列：`date, open, high, low, close, volume, amount, status, algo, aff_mul, aff_add, aff_scale, adj_factor, ratio_scale, raw_open, raw_high, raw_low, raw_close`

| 列 | 含义 |
|:--|:--|
| `algo` | 本次使用的口径：`affine` / `ratio` |
| `aff_mul` / `aff_add` | 当日的仿射参数（无论用哪种口径都填，便于审计） |
| `aff_scale` | 仿射口径下实际乘的整体缩放比；`ratio` 口径时为空 |
| `adj_factor` | 当日的累计比例因子（首日归一 1.0）；旧库未重建时为空 |
| `ratio_scale` | 比例口径下实际乘的 `factor_d / factor_b`；`affine` 口径时为空 |
| `raw_*` | 原始未复权价 |

`status` 取值：

- `OK`：有效复权
- `NO_FACTOR`：仿射口径无因子，输出等同原始价，**不得当作复权结果使用**
- `NO_RATIO`：比例口径无因子（库由不含比例列的旧版本建立），**需先重跑 `build-local`**

输出默认落在当前工作目录，不写回 TDX 数据源目录；`--output-format day` 会生成 TDX 兼容的 32 字节记录（价格按 `round(price×100)` 写回，低价股可能取整为 0，此时脚本会告警）。

## 必须遵守的口径

1. 因子只来自本地 gbbq 自算；因子库为空时先执行 `build-local`，禁止用未复权价格冒充复权结果。
2. volume / amount 不参与复权（与通达信官方一致：实测官方前复权成交量与不复权完全相同）。
3. 每次复权读取因子末日并与行情末日比对；若因子滞后，脚本告警，需重跑 `build-local`。
4. 指数（sh000xxx / sz399xxx）无复权因子，脚本直接拒绝。
5. 价格精度：新分析用默认 4 位；需要两位小数时显式 `--precision 2`。
6. 报告结论时标注因子覆盖日期范围与来源，禁止在无因子或稀疏因子上给出复权后收益结论。
7. gbbq 由通达信客户端更新；长期不登录客户端会导致权息事件滞后，复权前检查 gbbq 文件日期。
8. 仿射法在早期高分红股上可能出现**负复权价**（与通达信官方一致）；脚本逐条告警，回测应从首个正价日起算。
9. **口径一次定死**：一旦选定就全程锁定，不得在同一份回测/对比中混用两种口径——两法价位与涨跌幅都不同，混用等于换了价格序列与止损阈值。
10. 用 `--algo ratio` 时先确认库里 `adj_factor` 列有值（`info` 会显示「双口径完整」或告警条数）；沿用旧库直接算会得到 `status=NO_RATIO` 的原始价。
11. **止损/跟踪止盈必须在比例口径上算**。仿射口径会把真实 −10% 显示成 −24%（601336 实测触发 38 次 vs 真实 5 次），阈值失去原义。若引擎的选股/买入用不复权价，卖出判断用比例法前复权价，则除权日外两者几乎逐日一致，止损语义自然对齐。

## 已知陷阱

- **amount 字段类型**：TDX `.day` 的 amount 是 float32（元），不是 uint32；按整数读取会得到无意义数值。本工具已修正，volume 单位仍为股。
- **基准锚点错配**：若锚定因子表首日而行情首日更晚，后复权首日价会被放大。本工具已锚定行情端。
- **停牌期漏算**：gbbq 除权日常落在停牌区间；若只在「交易日 == 事件日」处理会漏掉事件。本工具已实现顺延（比例法用理论除权价传递，不是停牌前收盘价）。
- **写回 `.day` 精度**：价格乘 100 取整会丢失小数，深度前复权的低价股可能归零，脚本会告警；需保真时用 CSV。
- **拿仿射法算回测收益**：仿射法价位对齐官方看着"正规"，但常数平移放大了涨跌幅，止损与涨幅阈值全部失真。**收益与止损一律比例法**，仿射只用于对价位。

## References

- `references/adj_factor_principles.md` — 公式推导、锚点原则、三项不变量、常见错误
- `references/tdx_format.md` — `.day` 二进制布局、代码映射、指数识别
- `references/gbbq_format.md` — gbbq 权息文件格式、解密、类别语义、因子推导
