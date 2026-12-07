# TDX 本地日线格式

## 1. 目录与文件

TDX 安装目录下的 `vipdoc` 为日线根目录，结构：

| 项 | 值 |
|:--|:--|
| 根目录 | `<TDX_ROOT>`（由 `--tdx-dir` / `TDX_ROOT` 指定，或自动探测） |
| 沪市日线 | `<TDX_ROOT>/sh/lday/` |
| 深市日线 | `<TDX_ROOT>/sz/lday/` |
| 北交所（可选） | `<TDX_ROOT>/bj/lday/` |

命名规则：`<市场><6位代码>.day`，市场前缀 `sh` / `sz` / `bj`，例如 `sh600000.day`。

## 2. 二进制布局

每条 32 字节，小端序，8 个 4 字节字段：

| 偏移 | 字段 | 类型 | 单位 / 含义 |
|:--:|:--|:--|:--|
| 0 | date | uint32 | `YYYYMMDD` 整数 |
| 4 | open | uint32 | 价格 ×100（分） |
| 8 | high | uint32 | 价格 ×100 |
| 12 | low | uint32 | 价格 ×100 |
| 16 | close | uint32 | 价格 ×100 |
| 20 | amount | **float32** | 成交额，单位元 |
| 24 | volume | uint32 | 成交量，单位**股**（非手） |
| 28 | reserved | uint32 | 保留 |

struct 格式：`<IIIIIfII`。

### amount 字段的坑

把 amount 当 uint32 读会得到无业务含义的大整数。volume 位置在第 7 字段，按 `<IIIIIII` 只读前 28 字节时 volume 位置仍正确，因此仅用 OHLCV 的旧代码不会受 amount 误读影响；但若需要成交额，必须按 float32 解析。本工具按 `<IIIIIfII` 读取。

## 3. 代码映射

```
sh + 6xxxxx  ->  600000.SH / 688xxx.SH（科创板）
sz + 0xxxxx  ->  000001.SZ（含 001/002/003）
sz + 3xxxxx  ->  300xxx.SZ / 301xxx.SZ
bj + 4xxxxx  ->  4xxxxx.BJ
bj + 8xxxxx  ->  8xxxxx.BJ
```

文件名解析出的代码为 6 位；`tdx_to_tscode(code, market)` 优先信任市场前缀，无前缀时按代码段推断（未知前缀归 SH，与常见实现一致）。`600000.SH` 这类标识是本工具因子库的主键格式，不涉及任何外部数据接口。

## 4. 指数识别（无复权因子）

| 市场 | 指数代码段 | 示例 |
|:--|:--|:--|
| sh | `000xxx`、`999xxx` | sh000001 上证指数 |
| sz | `399xxx` | sz399001 深证成指 |

`adjust` 遇到指数直接报错退出；`build-local --tdx-dir` 扫描时自动跳过。指数不需要复权，直接读原始 `.day`。

扫描时还会按代码前缀过滤基金与债券，仅保留沪深 A 股个股（600/601/603/605/688/689 + 000/001/002/003/300/301）。北交所暂不纳入建库（因子口径未验证），但单只指定仍可处理。

## 5. 写回 `.day`

`--output-format day` 按 `<IIIIIfII` 重新打包：价格 `int(round(price × 100))`，amount 用 float32，volume 原样保留，reserved 写 0。若复权后价格取整为 0（低价股深度前复权），脚本打印告警并建议改用 CSV 或提高 `--precision`。
