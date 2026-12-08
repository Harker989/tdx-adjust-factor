# tdx-adjust-factor

**本地通达信（TDX）A 股日线前复权 / 后复权工具。** 复权因子由本地 `gbbq` 权息文件自算，不联网、不需要账号、不依赖任何第三方数据接口，结果可离线复现。

算法默认采用**仿射法**（`Q = mul × P + add`），与通达信客户端官方前复权逐日对齐；同时提供**比例因子法**（累计乘子，`--algo ratio`），用于与 Tushare `adj_factor` 一类外部比例口径逐值对账。两套因子由同一份 `gbbq` 事件与同一份收盘序列算出，可互相审计。

---

## 为什么需要它

通达信 `.day` 日线是**不复权**的原始成交价。跨除权除息日会留下价格跳空：10 送 10 后股价凭空腰斩，任何基于历史价格的收益率、均线、动量、回撤统计都会失真。

修正价格的标准做法是乘以复权因子，但因子从哪来通常有三条路：

| 方案 | 问题 |
|:--|:--|
| 用现成的第三方因子接口 | 需联网、需 token，历史因子可能被事后修订，回测不可复现 |
| 用「后一天价格 ÷ 前一天价格」推因子 | 比例法：现金分红是**固定金额**而非比例，推出来的因子系统性偏高，长期累积偏离官方价格 |
| **本地 `gbbq` 自算**（本工具） | 权息事件本身就是客户端下载好的原始数据，离线可算、可复现 |

## 算法：仿射法

除权关系本身就是带截距的一次函数：

```
P_after = (P_before − D + R × K) / (1 + S + R)
```

其中 `D` 为每股派息、`S` 为每股送转、`R` 为每股配股、`K` 为配股价。分子里的 `− D` 是**固定金额**，无法用单一乘数表达——这正是比例法在高分红股上失真的原因。

仿射法用两个系数精确复现该式：

```
复权价 Q = (aff_mul × P + aff_add) × scale
```

因子由行情末日倒序递推（锚定末日 `mul=1, add=0`），跨过除权事件时：

```
k = 1 + S + R
aff_add += aff_mul × (−D + R × K) / k
aff_mul /= k
```

基准日 `b` 处乘 `scale = P_b / (aff_mul_b × P_b + aff_add_b)`，保证前复权末日、后复权首日与原始价完全一致。

### 精度实测

100 只高分红股（含多次 10 送 10、大额派息样本）逐日对标通达信客户端官方前复权：

| 指标 | 结果 |
|:--|:--|
| 逐日相对误差中位数 | **0.000004%** |
| 逐日相对误差最大值 | 0.094% |
| 达标（<1%）只数 | **100 / 100** |

全市场建库实测：5,272 只 A 股、约 1,500 万条因子记录、耗时约 135 秒、零失败；`check` 子命令逐股比对行情日与因子日，5,272/5,272 无缺口。

## 算法二：比例因子法（`--algo ratio`）

保留了传统的累计乘子口径，作为与外部因子对账的通道：

```
f = P_prev × (1 + S + R) / (P_prev − D + R × K)      单次除权倍数
factor(d) = ∏ f_i                                     首日归一为 1.0
qfq: Q = P × factor(d) / factor(行情末日)
hfq: Q = P × factor(d) / factor(行情首日)
```

**为什么不作为默认**：该式含 `P_prev`，把固定金额派息 `D` 折成比例，等价于假设「分红与股价成正比」。同一方案在 100 元股与 5 元股上得到的因子不同，高分红/低价股会系统性偏离官方价。100 只高分红股实测：**中位误差 1.79%、最坏 22.36%、仅 7/100 达标**（同批样本仿射法 100/100）。

**什么时候用它**：

| 场景 | 理由 |
|:--|:--|
| 与 Tushare `adj_factor` / 券商接口对账 | 必须同口径，否则差异无法归因 |
| 需要全历史无负价的纯乘性序列 | 比例法是纯乘法变换，早期不会出现 `Q ≤ 0` |
| 人工核对「上市以来累计复权倍数」 | `factor` 是单调递增单值，一眼能看懂 |

实现细节：正序递推，`sigma` 初值 1.0，每个交易日先处理所有「事件日 ≤ 当日」的事件；停牌段内连续除权时，第二个事件的 `P_prev` 取第一个事件的**理论除权价** `P_prev / f`，而不是停牌前收盘价；分母 `≤ 0`（累计分红超过股价）时跳过该次除权，不产生负因子。

**两法不可混用**：算出的价位不同，同一份回测里切换口径等于换了一套价格序列。`--algo` 默认 `affine`，选定后全程锁死。

## 安装

### 方式一：作为 WorkBuddy / Claude Skill 使用

把整个目录复制到本机 skills 目录：

```bash
# macOS / Linux
cp -r tdx-adjust-factor ~/.workbuddy/skills/
# Windows (Git Bash / PowerShell)
xcopy tdx-adjust-factor "%USERPROFILE%\.workbuddy\skills\tdx-adjust-factor\" /E /I
```

之后在对话里提到「前复权 / 后复权 / 除权跳空 / adj_factor」即可自动触发。

### 方式二：当命令行工具用

```bash
git clone https://github.com/Harker989/tdx-adjust-factor.git
cd tdx-adjust-factor
pip install pytdx          # 仅 build-local 需要；其余命令只用标准库
```

## 使用前置条件

| # | 条件 | 缺失后果 |
|:--:|:--|:--|
| 1 | 本机有通达信客户端，存在 `vipdoc/<sh\|sz>/lday/*.day` | 无输入数据 |
| 2 | 存在 `T0002/hq_cache/gbbq` 权息文件 | `build-local` 无法计算因子 |
| 3 | Python 3.9+，`build-local` 另需 `pytdx` | 建库失败 |
| 4 | 至少执行过一次 `build-local` | 输出 `status=NO_FACTOR`，等同原始价 |

## 快速开始

```bash
# 1) 建因子库（一次，全市场约 2 分钟）
python scripts/tdx_adjust.py build-local --tdx-dir "C:/new_tdx"

# 2) 校验完整性（行情日是否都被因子覆盖）
python scripts/tdx_adjust.py check --report ./check_report.json

# 3) 复权（前复权 + 后复权同时输出 CSV）
python scripts/tdx_adjust.py adjust --input "C:/new_tdx/vipdoc/sh/lday/sh600519.day" \
        --mode both --output-dir ./out

# 3b) 比例口径（与外部 adj_factor 对账用）
python scripts/tdx_adjust.py adjust --input "C:/new_tdx/vipdoc/sh/lday/sh600519.day" \
        --algo ratio --mode qfq --output-dir ./out_ratio

# 4) 一致性自检（三项不变量，容差 0.005）
python scripts/tdx_adjust.py verify --input "C:/new_tdx/vipdoc/sh/lday/sh600519.day"
```

批量：

```bash
python scripts/tdx_adjust.py adjust --input "C:/new_tdx/vipdoc/sh/lday" \
        --pattern "sh6*.day" --limit 10 --output-dir ./out
```

### 命令一览

| 子命令 | 用途 | 关键参数 |
|:--|:--|:--|
| `info` | 查看某只股票的本地因子覆盖（同时显示两套因子） | `--code`、`--tail N` |
| `build-local` | 由本地 `gbbq` 建因子库（一次写入两套口径） | `--codes` / `--codes-file` / `--tdx-dir`、`--gbbq` |
| `check` | 入库后完整性校验 | `--codes`、`--tdx-dir`、`--report` |
| `adjust` | 单文件 / 目录复权 | `--algo affine\|ratio`、`--mode qfq\|hfq\|both`、`--as-of`、`--base-date`、`--precision`、`--output-format csv\|day` |
| `verify` | 复权结果一致性自检 | `--input`、`--algo`、`--precision` |

输出文件名固定为 `<代码>.<algo>.<mode>.csv`（如 `sh600519.affine.qfq.csv`），两种口径不会互相覆盖。

### 输出字段

```
date, open, high, low, close, volume, amount,
status, algo, aff_mul, aff_add, aff_scale, adj_factor, ratio_scale,
raw_open, raw_high, raw_low, raw_close
```

- `algo` — 本次使用的口径：`affine` / `ratio`
- `aff_mul` / `aff_add` — 当日的仿射参数（两种口径都填，便于审计）
- `aff_scale` — 仿射口径下实际乘的整体缩放比；`ratio` 口径时为空
- `adj_factor` — 当日的累计比例因子；旧库未重建时为空
- `ratio_scale` — 比例口径下实际乘的 `factor_d / factor_b`；`affine` 口径时为空
- `status=OK` — 有效复权
- `status=NO_FACTOR` — 仿射口径无因子，价格等同原始价，**不得当作复权结果使用**
- `status=NO_RATIO` — 比例口径无因子（库由旧版本建立），需先重跑 `build-local`
- `raw_*` — 原始不复权价，便于逐行核对
- `volume` / `amount` **不复权**（与官方口径一致：实测官方前复权成交量与不复权完全相同）

## 路径配置

优先级从高到低：命令行参数 → 环境变量 → 自动探测。

| 项 | 命令行 | 环境变量 | 默认 |
|:--|:--|:--|:--|
| TDX 根目录 | `--tdx-dir` | `TDX_ROOT` | 常见安装路径自动探测 |
| gbbq 文件 | `--gbbq` | `TDX_GBBQ` | 由 TDX 根目录推导 |
| 因子库 | `--cache-db` | `TDX_ADJ_CACHE_DB` | 当前目录 `adj_factors_local.db` |

## 已知边界

**1. 早期历史可能出现负复权价。** 仿射法把历史价外推到最新尺度，当累计分红超过当年股价时会得到负值。这不是 bug —— 通达信官方前复权同样如此：贵州茅台（600519）官方前复权 2007-07-24 为 **−225.38**，最小 −253.06，负价延续至 2016-09-29，本工具与官方在该段**负价条数完全一致、绝对误差中位 0.0095 元**。实测 100 只高分红股的负价高度集中在 2021 年以前，2022 年起为零。回测应从该股**首个正价日**起算。

**2. 常数平移会放大涨跌幅。** `Q = P + add` 中 `add` 是常数，平移改变比值分母，复权后的单日涨跌幅不等于真实涨跌幅。实测 601088 真实 −7.90%，`add = −12.6` 时复权显示 −15.22%。`add` 越负（越早期、累计分红越多）扭曲越大。因此：仿射复权价适合做**持仓估值、跨期价格比较、K 线连续性**；若策略信号直接卡涨跌幅阈值（如「涨幅 ≥ 2.5%」），需知道该阈值在仿射口径下已不是真实涨跌幅。该特性与官方一致，不是本工具引入的偏差。

**3. 指数无复权因子。** `sh000xxx` / `sz399xxx` 会被直接拒绝。

**4. gbbq 时效性。** 权息文件由通达信客户端下载更新，长期不登录会导致权息事件滞后。行情更新后先重跑 `build-local` 再复权；脚本会比对因子末日与行情末日并告警。

**5. 写回 `.day` 有精度损失。** 价格为 `round(price × 100)` 整数，深度前复权的低价股可能取整为 0，脚本会告警；需保真时输出 CSV。

**6. 比例口径偏离官方价。** `--algo ratio` 在高分红/低价股上系统性偏离（中位 1.79%、最坏 22.36%）。它只在「与外部比例因子对账」这类场景有意义，不要用它出回测结论。

## 实现细节

- `.day` 记录 32 字节，`<IIIIIfII`：date, open, high, low, close, **amount(float32)**, volume, reserved。`amount` 是 float32 而非整数，按整数读取会得到无意义数值——这是常见的解析陷阱。
- `gbbq` 用 `pytdx.reader.gbbq_reader.GbbqReader` 解密；只取 `category=1`（除权除息），`category=5/9` 是股本变动记录，不参与因子。
- **未来事件剔除**：事件日晚于该股行情末日的除权记录一律不施加，否则会把尚未实施的除权平移到最新价（曾导致 601336 偏差 2.46%）。
- 除权日停牌时，仿射倒序递推天然顺延至复牌前一根 bar；比例法用理论除权价传递，不漏算。
- 因子缺失日用 forward-fill（`<= d` 的最近参数），绝不使用未来因子。
- 比例法重写后与原实现逐值对账：104 只 / 301,955 行，最大相对差 4.95e-09（纯 10 位小数取整噪声）。

## 目录结构

```
tdx-adjust-factor/
├── SKILL.md                        # Skill 主文档（触发词、工作流、口径）
├── scripts/
│   ├── tdx_adjust.py               # CLI：info / build-local / check / adjust / verify
│   └── gbbq_local.py               # gbbq 解密 + 仿射/比例双口径递推 + 因子库读写
└── references/
    ├── adj_factor_principles.md    # 公式推导、锚点原则、两法对比、三项不变量
    ├── tdx_format.md               # .day 二进制布局、代码映射、指数识别
    └── gbbq_format.md              # gbbq 格式、解密、类别语义、因子推导
```

## 致谢与许可

`gbbq` 解密基于开源项目 [pytdx](https://github.com/rainx/pytdx) 的格式研究。

MIT License，见 [LICENSE](LICENSE)。

> 本工具只做数据加工，不构成任何投资建议。复权口径会实质影响回测结论，用前请自行在样本上核对。
