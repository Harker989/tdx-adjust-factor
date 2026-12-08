#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
TDX A股本地日线 — 前复权 / 后复权计算工具
=========================================
全部因子由本地 gbbq 权息文件自算：无需联网、无需账号、无外部数据接口。
adjust / info / verify / check 仅依赖标准库；build-local 需要 pytdx。

复权公式（两套口径并存，用 --algo 切换）：
  【affine · 默认】Q = (aff_mul × P + aff_add) × scale
        scale = P_b / (aff_mul_b × P_b + aff_add_b)，与通达信官方前复权逐日对齐
  【ratio · 备选】Q = P × factor_d / factor_b
        factor 为累计比例乘子（首日归一 1.0），口径等同外部 adj_factor 累计乘子
  base_qfq 默认 = 行情末日，base_hfq 默认 = 行情首日
  volume / amount 不复权（与通达信官方一致）

两法差异的原因：现金分红是固定金额，仿射法的 add 项能精确承载「减 D」这一截距；
比例法把 D 折成比例，因子随历史价格水平漂移，高分红/低价股会系统性偏离官方价。
默认用 affine；只有需要与外部比例类因子对齐时才用 ratio。

路径配置：命令行参数 > 环境变量 TDX_ROOT / TDX_GBBQ / TDX_ADJ_CACHE_DB > 自动探测。
使用示例见 SKILL.md；完整原理见 references/adj_factor_principles.md。
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import os
import sqlite3
import struct
import sys
import tempfile
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
RECORD_SIZE = 32
PRICE_SCALE = 100.0
DATE_MIN, DATE_MAX = 19900101, 29991231
PRICE_KEYS = ("open", "high", "low", "close")


def detect_tdx_root() -> str:
    """探测 TDX vipdoc 根目录：环境变量 > 常见安装位置（找到 sh/lday 即采用）"""
    env = os.environ.get("TDX_ROOT")
    if env:
        return env
    candidates = [
        Path("C:/new_tdx/vipdoc"),
        Path("D:/new_tdx/vipdoc"),
        Path("C:/Program Files/TDX/vipdoc"),
        Path("D:/Program Files/TDX/vipdoc"),
        Path.home() / "new_tdx" / "vipdoc",
    ]
    for p in candidates:
        if (p / "sh" / "lday").exists():
            return str(p)
    return str(candidates[0])


def detect_gbbq(tdx_root) -> str:
    """gbbq 路径：环境变量 > 由 TDX 根目录推导（vipdoc 的父目录为安装根）"""
    env = os.environ.get("TDX_GBBQ")
    if env:
        return env
    root = Path(tdx_root)
    candidates = [
        root.parent / "T0002" / "hq_cache" / "gbbq",
        root / "T0002" / "hq_cache" / "gbbq",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return str(candidates[0])


# ================================================================
# 代码与路径工具
# ================================================================
def tdx_file_to_code(path) -> tuple[str, str] | None:
    """sh600000.day -> ('600000', 'sh'); 指数/非法文件名返回 None"""
    stem = Path(path).stem.lower()
    if len(stem) != 8 or stem[:2] not in ("sh", "sz", "bj"):
        return None
    code, market = stem[2:], stem[:2]
    if not code.isdigit():
        return None
    return code, market


def is_index(code: str, market: str) -> bool:
    if market == "sh":
        return code.startswith("000") or code.startswith("999")
    if market == "sz":
        return code.startswith("399")
    return False


SH_A_PREFIX = ("600", "601", "603", "605", "688", "689")
SZ_A_PREFIX = ("000", "001", "002", "003", "300", "301")


def is_a_share(code: str, market: str) -> bool:
    """仅沪深A股个股；排除基金/债券/指数。北交所暂不纳入（因子口径未验证）"""
    if market == "sh":
        return code.startswith(SH_A_PREFIX) and not is_index(code, market)
    if market == "sz":
        return code.startswith(SZ_A_PREFIX) and not is_index(code, market)
    return False


def infer_market(code: str) -> str:
    """按代码段推断市场：深市 000/001/002/003/300/301，其余归沪市"""
    return "sz" if code.startswith(("000", "001", "002", "003", "300", "301")) else "sh"


def tdx_to_tscode(code: str, market: str | None = None) -> str:
    """6位TDX代码 -> 标准证券代码（如 600000.SH）；未指定市场时按代码段推断"""
    if market in ("sz", "sh", "bj"):
        suffix = market.upper()
    else:
        suffix = infer_market(code).upper()
    return f"{code}.{suffix}"


def default_cache_db() -> str:
    """优先级：环境变量 > 当前目录 adj_factors_local.db > Skill 内置 cache 目录"""
    env = os.environ.get("TDX_ADJ_CACHE_DB")
    if env:
        return env
    local = Path.cwd() / "adj_factors_local.db"
    if local.exists():
        return str(local)
    return str(SKILL_DIR / "cache" / "adj_factors.db")


def writable_db(path: str) -> str:
    """原库不可写时退回临时副本，避免沙箱写入失败（复制现有因子，不丢数据）"""
    p = Path(path)
    parent = p.parent
    try:
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        probe = parent / (".tdx_adj_probe_" + str(os.getpid()))
        probe.write_bytes(b"")
        probe.unlink()
        return str(p)
    except OSError:
        import shutil
        alt = Path(tempfile.gettempdir()) / ("tdx_adj_" + p.name)
        if p.exists() and (not alt.exists() or p.stat().st_size != alt.stat().st_size):
            shutil.copy2(p, alt)
        print(f"[WARN] 缓存库不可写，使用临时副本: {alt}")
        return str(alt)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """因子表：同时容纳仿射参数与比例因子。

    列语义
      aff_mul / aff_add : 仿射参数，Q = aff_mul × P + aff_add（默认口径）
      adj_factor        : 累计比例乘子，首日归一 1.0（备选口径，可用 --algo ratio）
    两列由同一份 gbbq 事件与同一份 .day 收盘算出，可互相审计。

    兼容处理：旧库缺列时用 ALTER TABLE ADD COLUMN 就地补列（SQLite 只改元数据，
    1500 万行也是秒级，不重建、不丢数据）。补列后该列为 NULL，表示
    「旧库未按新口径计算」，需重跑 build-local 才会有值。
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS local_adj_factors (
            ts_code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            aff_mul REAL,
            aff_add REAL,
            adj_factor REAL,
            source TEXT NOT NULL DEFAULT 'gbbq',
            PRIMARY KEY (ts_code, trade_date)
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(local_adj_factors)")}
    for name in ("aff_mul", "aff_add", "adj_factor"):
        if name not in cols:
            conn.execute(f"ALTER TABLE local_adj_factors ADD COLUMN {name} REAL")
            print(f"[SCHEMA] 已补列 {name}（旧记录该列为 NULL，重跑 build-local 填充）")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_local_adj_code ON local_adj_factors(ts_code)")
    conn.commit()


def connect_db(path: str, create: bool = False) -> sqlite3.Connection:
    p = Path(path)
    if not p.exists():
        if not create:
            raise FileNotFoundError(f"因子缓存库不存在: {path}（先执行 build-local）")
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    ensure_schema(conn)
    return conn


# ================================================================
# TDX .day 读取：32 字节/条 <IIIIIII>，价格单位 1/100 元，volume 单位股
# ================================================================
def read_tdx_day(path) -> list[dict]:
    data = Path(path).read_bytes()
    records = []
    skipped = 0
    for offset in range(0, len(data) - RECORD_SIZE + 1, RECORD_SIZE):
        # TDX .day 32字节: date I, OHLC 4xI, amount f(float32,元), volume I(股), reserved I
        dv, o, h, l, c, amount, volume, _reserved = struct.unpack(
            "<IIIIIfII", data[offset:offset + RECORD_SIZE]
        )
        if not (DATE_MIN <= dv <= DATE_MAX):
            skipped += 1
            continue
        if o > 10_000_000 or h > 10_000_000 or l > 10_000_000 or c > 10_000_000:
            skipped += 1
            continue
        ds = str(dv)
        records.append({
            "date": f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}",
            "open": o / PRICE_SCALE, "high": h / PRICE_SCALE,
            "low": l / PRICE_SCALE, "close": c / PRICE_SCALE,
            "volume": volume, "amount": amount,
        })
    records.sort(key=lambda r: r["date"])
    return records, skipped


# ================================================================
# 因子读取与复权计算
# ================================================================
def load_factor_series(conn: sqlite3.Connection, ts_code: str):
    """读取本地因子序列（主键格式 600000.SH）。

    返回 (dates, muls, adds, ratios)：
      muls/adds → 复权价 Q = mul × P + add（仿射，默认口径）
      ratios    → 累计比例乘子，Q = P × ratio_d / ratio_b（备选口径）
    ratios 为 None 表示旧库未按新口径计算（v3.0.0 库该列不存在或为空）。
    比例因子做前向填充：除权只发生在事件日，日间不变。
    """
    rows = conn.execute(
        "SELECT trade_date, aff_mul, aff_add, adj_factor FROM local_adj_factors "
        "WHERE ts_code=? ORDER BY trade_date",
        (ts_code,),
    ).fetchall()
    dates, muls, adds, ratios = [], [], [], []
    last_ratio = None
    for trade_date, m, a, r in rows:
        d = str(trade_date)
        dates.append(f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 and d.isdigit() else d)
        muls.append(float(m) if m is not None else None)
        adds.append(float(a) if a is not None else None)
        if r is not None:
            last_ratio = float(r)
        ratios.append(last_ratio)
    return dates, muls, adds, ratios


def resolve_affine_base(dates, muls, adds, records, mode, as_of=None, base_date=None):
    """仿射基准：返回 (scale, 实际基准日, 基准价, 警告列表)

    Q_i = mul_i × P_i + add_i 是锚定行情末日的前复权序列；
    映射到任意基准日 b 只需整体乘 scale = P_b / (mul_b × P_b + add_b)。
    """
    warnings = []
    if not dates or not muls or not adds or not records:
        return None, None, None, warnings
    data_start = records[0]["date"]
    data_end = records[-1]["date"]
    if mode == "qfq":
        ref = as_of or data_end
    else:
        ref = base_date or data_start
    idx = bisect.bisect_right(dates, ref) - 1
    if idx < 0:
        warnings.append(f"基准日 {ref} 早于因子起始日，退用最早因子 {dates[0]}")
        idx = 0
        ref = dates[0]
    mul_b, add_b = muls[idx], adds[idx]
    if mul_b is None or add_b is None:
        return None, None, None, warnings
    # 基准日的原始价：取行情中 <= ref 的最近一条
    p_b = None
    for r in reversed(records):
        if r["date"] <= ref:
            p_b = r["close"]
            break
    if not p_b:
        p_b = records[-1]["close"]
        ref = records[-1]["date"]
    q_b = p_b * mul_b + add_b
    if q_b == 0:
        warnings.append(f"基准日 {ref} 复权价为 0，无法归一化")
        return None, None, None, warnings
    scale = p_b / q_b
    if mode == "qfq" and as_of and as_of < dates[-1]:
        warnings.append(f"前复权基准 {ref} 早于因子末日 {dates[-1]}，属定点复权口径")
    return scale, ref, p_b, warnings


def resolve_ratio_base(dates, ratios, records, mode, as_of=None, base_date=None):
    """比例法基准：返回 (factor_base, 实际基准日, 基准价, 警告列表)

    Q_i = P_i × factor_i / factor_base；factor_base 取基准日当天的累计乘子。
    """
    warnings = []
    if not dates or not ratios or not records:
        return None, None, None, warnings
    if all(r is None for r in ratios):
        warnings.append("比例因子列为空（该库由不含比例口径的版本建立），请重跑 build-local")
        return None, None, None, warnings
    data_start = records[0]["date"]
    data_end = records[-1]["date"]
    ref = (as_of or data_end) if mode == "qfq" else (base_date or data_start)
    idx = bisect.bisect_right(dates, ref) - 1
    if idx < 0:
        warnings.append(f"基准日 {ref} 早于因子起始日，退用最早因子 {dates[0]}")
        idx = 0
        ref = dates[0]
    f_b = ratios[idx]
    if f_b is None or f_b <= 0:
        warnings.append(f"基准日 {ref} 比例因子无效（{f_b}），无法归一化")
        return None, None, None, warnings
    p_b = None
    for r in reversed(records):
        if r["date"] <= ref:
            p_b = r["close"]
            break
    if not p_b:
        p_b = records[-1]["close"]
        ref = records[-1]["date"]
    if mode == "qfq" and as_of and as_of < dates[-1]:
        warnings.append(f"前复权基准 {ref} 早于因子末日 {dates[-1]}，属定点复权口径")
    return f_b, ref, p_b, warnings


def _audit_fields(item, mul_i, add_i, ratio_i):
    """写入溯源列（两种口径都尽量带上，便于互相审计）"""
    item["aff_mul"] = round(mul_i, 8) if mul_i is not None else None
    item["aff_add"] = round(add_i, 6) if add_i is not None else None
    item["adj_factor"] = round(ratio_i, 8) if ratio_i is not None else None


def _fallback(records, mode, algo, warnings):
    out = []
    for r in records:
        item = dict(r)
        for key in PRICE_KEYS:
            item["raw_" + key] = r[key]
        item["status"] = "NO_FACTOR" if algo == "affine" else "NO_RATIO"
        item["algo"] = algo
        out.append(item)
    return out, {
        "algo": algo, "mode": mode, "base_date": None, "base_scale": None,
        "start": records[0]["date"] if records else None,
        "end": records[-1]["date"] if records else None,
        "count": len(records),
    }, warnings + ["无有效因子，输出为原始价格（不是有效复权结果）"]


def apply_affine(records, factors, mode, as_of=None, base_date=None, precision=4):
    """仿射法复权：Q = (mul × P + add) × scale；volume/amount 不缩放（与通达信官方一致）"""
    dates, muls, adds, ratios = factors
    scale, base_date_actual, base_price, warnings = resolve_affine_base(
        dates, muls, adds, records, mode, as_of, base_date
    )
    if scale is None or not records:
        return _fallback(records, mode, "affine", warnings)

    out = []
    nonpositive = 0
    missing_before = 0
    for r in records:
        item = dict(r)
        for key in PRICE_KEYS:
            item["raw_" + key] = r[key]
        idx = bisect.bisect_right(dates, r["date"]) - 1
        if idx < 0:
            missing_before += 1
            idx = 0
        mul_i, add_i = muls[idx], adds[idx]
        if mul_i is None or add_i is None:
            mul_i, add_i = 1.0, 0.0
        for key in PRICE_KEYS:
            q = (r[key] * mul_i + add_i) * scale
            if q <= 0:
                nonpositive += 1
            item[key] = round(q, precision)
        _audit_fields(item, mul_i, add_i, ratios[idx] if ratios else None)
        item["aff_scale"] = round(scale, 8)
        item["ratio_scale"] = None
        item["algo"] = "affine"
        item["status"] = "OK"
        out.append(item)
    if missing_before:
        warnings.append(f"{missing_before} 条记录早于因子起始日，按最早因子近似（上市初价格可能失真）")
    if nonpositive:
        warnings.append(
            f"{nonpositive} 个复权价 ≤ 0（高分红/低价股仿射外推越界），请复核该股早期数据"
        )

    meta = {
        "algo": "affine",
        "mode": mode,
        "base_date": base_date_actual,
        "base_price": round(base_price, 4) if base_price else None,
        "base_scale": round(scale, 8),
        "factor_last": dates[-1] if dates else None,
        "start": records[0]["date"],
        "end": records[-1]["date"],
        "count": len(records),
    }
    return out, meta, warnings


def apply_ratio(records, factors, mode, as_of=None, base_date=None, precision=4):
    """比例因子法复权：Q = P × factor_d / factor_base。

    与仿射法的差别：纯乘性、无截距，早期不会出现负价；
    但把固定金额派息折成比例，高分红/低价股会系统性偏离通达信官方价。
    """
    dates, muls, adds, ratios = factors
    f_base, base_date_actual, base_price, warnings = resolve_ratio_base(
        dates, ratios, records, mode, as_of, base_date
    )
    if f_base is None or not records:
        return _fallback(records, mode, "ratio", warnings)

    out = []
    missing_before = 0
    missing_factor = 0
    for r in records:
        item = dict(r)
        for key in PRICE_KEYS:
            item["raw_" + key] = r[key]
        idx = bisect.bisect_right(dates, r["date"]) - 1
        if idx < 0:
            missing_before += 1
            idx = 0
        f_i = ratios[idx]
        if f_i is None:
            missing_factor += 1
            f_i = 1.0
        k = f_i / f_base
        for key in PRICE_KEYS:
            item[key] = round(r[key] * k, precision)
        _audit_fields(item, muls[idx] if muls else None,
                      adds[idx] if adds else None, f_i)
        item["aff_scale"] = None
        item["ratio_scale"] = round(k, 8)
        item["algo"] = "ratio"
        item["status"] = "OK"
        out.append(item)
    if missing_before:
        warnings.append(f"{missing_before} 条记录早于因子起始日，按最早因子近似（上市初价格可能失真）")
    if missing_factor:
        warnings.append(f"{missing_factor} 条记录比例因子为空，已按 1.0 处理（结果不可信）")

    meta = {
        "algo": "ratio",
        "mode": mode,
        "base_date": base_date_actual,
        "base_price": round(base_price, 4) if base_price else None,
        "base_scale": round(f_base, 8),
        "factor_last": dates[-1] if dates else None,
        "start": records[0]["date"],
        "end": records[-1]["date"],
        "count": len(records),
    }
    return out, meta, warnings


def apply_adjustment(records, factors, algo="affine", mode="qfq",
                     as_of=None, base_date=None, precision=4):
    """口径分发：algo=affine（默认）→ 仿射；algo=ratio → 比例因子"""
    if algo == "ratio":
        return apply_ratio(records, factors, mode, as_of, base_date, precision)
    return apply_affine(records, factors, mode, as_of, base_date, precision)


def check_factor_freshness(records, dates, meta, warnings):
    """TDX 数据末日超过因子末日 -> 基准因子可能不是真实最新，明确告警"""
    if not records or not dates:
        return
    data_end = records[-1]["date"]
    factor_end = dates[-1]
    if data_end > factor_end:
        warnings.append(
            f"因子缓存末日 {factor_end} 早于行情末日 {data_end}；"
            "该区间内的除权事件不会被复权，建议先 build-local 更新因子"
        )


# ================================================================
# 输出
# ================================================================
CSV_FIELDS = [
    "date", "open", "high", "low", "close", "volume", "amount",
    "status", "algo",
    "aff_mul", "aff_add", "aff_scale",
    "adj_factor", "ratio_scale",
    "raw_open", "raw_high", "raw_low", "raw_close",
]


def write_csv(records, path):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    return p


def write_day(records, path):
    """把复权后价格写回 TDX .day 格式；volume/amount 原样保留"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    zero_prices = 0
    with p.open("wb") as f:
        for r in records:
            dv = int(r["date"].replace("-", ""))
            prices = []
            for key in PRICE_KEYS:
                val = int(round(r[key] * PRICE_SCALE))
                zero_prices += (val == 0)
                prices.append(val)
            f.write(struct.pack("<IIIIIfII", dv, *prices, float(r["amount"]), int(r["volume"]), 0))
    return p, zero_prices


# ================================================================
# 子命令：info
# ================================================================
def cmd_info(args):
    db = writable_db(args.cache_db)
    conn = connect_db(db, create=True)
    print(f"因子库: {db}")
    n_local = conn.execute("SELECT COUNT(*) FROM local_adj_factors").fetchone()[0]
    n_local_codes = conn.execute("SELECT COUNT(DISTINCT ts_code) FROM local_adj_factors").fetchone()[0]
    print(f"本地gbbq因子: {n_local:,} 行 / {n_local_codes:,} 只")
    n_ratio = conn.execute(
        "SELECT COUNT(*) FROM local_adj_factors WHERE adj_factor IS NOT NULL"
    ).fetchone()[0]
    if n_ratio == n_local:
        print(f"双口径完整: 仿射 aff_mul/aff_add 与 比例 adj_factor 均已填充")
    else:
        print(f"[注意] 比例因子仅 {n_ratio:,} 行有值（共 {n_local:,} 行）；"
              f"--algo ratio 需要重跑 build-local 才是完整口径")
    rng = conn.execute("SELECT MIN(trade_date), MAX(trade_date) FROM local_adj_factors").fetchone()
    print(f"因子日期范围: {rng[0]} ~ {rng[1]}")
    if n_local == 0:
        print("[提示] 因子库为空，先执行 build-local 建立本地因子库")
    if args.code:
        code = args.code
        market = None
        if len(code) == 8 and code[:2].lower() in ("sh", "sz", "bj"):
            code, market = code[2:], code[:2].lower()
        ts_code = tdx_to_tscode(code, market)
        dates, muls, adds, ratios = load_factor_series(conn, ts_code)
        print(f"\n{ts_code}: {len(dates)} 条因子（双口径）")
        if dates:
            print(f"  [仿射] 首日 {dates[0]} mul={muls[0]:.6f} add={adds[0]:.4f} | "
                  f"末日 {dates[-1]} mul={muls[-1]:.6f} add={adds[-1]:.4f}")
            print(f"         末日应为 mul=1 / add=0（前复权锚点）")
            if ratios and ratios[-1] is not None:
                print(f"  [比例] 首日 factor={ratios[0]:.8f} | 末日 factor={ratios[-1]:.8f}"
                      f"（首日归一为 1.0）")
            else:
                print(f"  [比例] 无值（旧库未重建）")
            if args.tail:
                for d, m, a, r in list(zip(dates, muls, adds, ratios))[-args.tail:]:
                    rs = f"{r:.8f}" if r is not None else "None"
                    print(f"    {d}  mul={m:.6f} add={a:.4f} factor={rs}")
    conn.close()
    return 0


# ================================================================
# 子命令：build-local（本地 gbbq 建库，唯一需要 pytdx 的命令）
# ================================================================
def cmd_build_local(args):
    script_dir = Path(__file__).resolve().parent
    if str(script_dir) not in sys.path:
        sys.path.insert(0, str(script_dir))
    try:
        import gbbq_local
    except ImportError as exc:
        print(f"[ERROR] build-local 依赖 gbbq_local 模块: {exc}", file=sys.stderr)
        return 2

    gbbq = Path(args.gbbq or detect_gbbq(args.tdx_dir))
    if not gbbq.exists():
        print(f"[ERROR] gbbq 文件不存在: {gbbq}；用 --gbbq 或 TDX_GBBQ 指定", file=sys.stderr)
        return 2
    try:
        events, total_events = gbbq_local.load_gbbq_events(gbbq)
    except Exception as exc:
        print(f"[ERROR] 读取 gbbq 失败: {exc}", file=sys.stderr)
        return 2

    db = writable_db(args.cache_db)
    conn = connect_db(db, create=True)
    pairs = collect_codes(args)
    if not pairs:
        print("[ERROR] 未收集到股票代码；用 --tdx-dir 或 --codes-file", file=sys.stderr)
        conn.close()
        return 2

    print(f"[build-local] gbbq {gbbq} | 除权事件 {total_events:,} 条 / 涉及 {len(events):,} 只")
    print(f"[build-local] 目标 {len(pairs)} 只 | 库 {db}")
    stats = gbbq_local.build_local_db(conn, args, pairs, events)
    conn.close()
    print(f"[build-local] 完成 | 成功 {stats['ok']} 跳过 {stats['skipped']} "
          f"失败 {stats['failed']} 落库 {stats['inserted']:,} 行 | 耗时 {stats['elapsed']:.1f}s")
    return 0 if stats["failed"] == 0 else 1


# ================================================================
# 子命令共用：代码收集
# ================================================================
def collect_codes(args) -> list[tuple[str, str]]:
    pairs = []
    if args.codes:
        for token in args.codes.split(","):
            token = token.strip()
            if not token:
                continue
            if len(token) == 8 and token[:2].lower() in ("sh", "sz", "bj"):
                pair = tdx_file_to_code(token)
            else:
                pair = (token, infer_market(token))
            if pair:
                pairs.append(pair)
    if args.codes_file:
        for line in Path(args.codes_file).read_text(encoding="utf-8").splitlines():
            token = line.strip().split(",")[0].strip()
            if not token or token.startswith("#"):
                continue
            pair = tdx_file_to_code(token) if len(token) == 8 and token[:2].lower() in ("sh", "sz", "bj") else (token, infer_market(token))
            if pair:
                pairs.append(pair)
    # 显式代码清单优先：给了 --codes/--codes-file 时不再叠加 --tdx-dir 全市场扫描
    # （build-local 的 --tdx-dir 有默认值，仅用于定位 .day 文件，不应触发扫描）
    if args.tdx_dir and not (args.codes or args.codes_file):
        root = Path(args.tdx_dir)
        for market in ("sh", "sz", "bj"):
            lday = root / market / "lday"
            if not lday.exists():
                continue
            for path in lday.glob("*.day"):
                pair = tdx_file_to_code(path)
                if pair and is_a_share(pair[0], pair[1]):
                    pairs.append(pair)
    # 去重保序
    seen, unique = set(), []
    for code, market in pairs:
        if code not in seen:
            seen.add(code)
            unique.append((code, market))
    return unique




# ================================================================
# 子命令：adjust / batch
# ================================================================
def process_one(path, code_market, conn, args, output_path, prefix):
    records, skipped = read_tdx_day(path)
    if not records:
        print(f"  [SKIP] 无有效记录: {path}")
        return None, 0, 1
    code, market = code_market
    ts_code = tdx_to_tscode(code, market)
    factors = load_factor_series(conn, ts_code)
    algo = getattr(args, "algo", "affine")

    modes = ["qfq", "hfq"] if args.mode == "both" else [args.mode]
    results = {}
    all_warnings = []
    for mode in modes:
        adjusted, meta, warnings = apply_adjustment(
            records, factors, algo, mode,
            as_of=args.as_of, base_date=args.base_date, precision=args.precision,
        )
        check_factor_freshness(records, factors[0], meta, warnings)
        results[mode] = (adjusted, meta)
        all_warnings.extend(warnings)

    for warning in dict.fromkeys(all_warnings):
        print(f"  [WARN] {warning}")

    written = []
    for mode, (adjusted, meta) in results.items():
        ext = "day" if args.output_format == "day" else "csv"
        if args.output and args.mode != "both":
            out = Path(args.output)
        else:
            out = output_path.with_name(f"{prefix}{path.stem}.{algo}.{mode}.{ext}")
        if args.output_format == "day":
            _, zeros = write_day(adjusted, out)
            if zeros:
                print(f"  [WARN] {out.name}: {zeros} 个价格取整为0，提高 --precision 或改用 csv")
        else:
            write_csv(adjusted, out)
        written.append((mode, out, meta))

    for mode, out, meta in written:
        state = "WARN" if meta.get("base_scale") is None else "OK"
        print(f"  [{state}] {algo}/{mode} {ts_code} {meta['start']}~{meta['end']} "
              f"基准={meta['base_date']}(scale={meta['base_scale']}) -> {out}")
    return written, skipped, 0


def cmd_adjust(args):
    db = writable_db(args.cache_db)
    conn = connect_db(db)
    started = time.time()
    prefix = "" if args.prefix is None else args.prefix
    if args.mode == "both" and args.output_format == "csv":
        prefix = prefix or ""

    if args.input.is_dir() or args.batch:
        paths = sorted(args.input.glob(args.pattern))
        if args.limit:
            paths = paths[:args.limit]
        print(f"[batch] 输入 {args.input} | 匹配 {len(paths)} 个文件 | 口径 {args.algo} | 模式 {args.mode}")
        ok_files = skip_files = fail_files = skipped_records = 0
        for path in paths:
            pair = tdx_file_to_code(path)
            if pair is None or is_index(*pair):
                skip_files += 1
                continue
            if args.output_dir:
                out = Path(args.output_dir) / (path.stem + ".csv")
            else:
                out = Path.cwd() / (path.stem + ".csv")
            result, skipped, failed = process_one(path, pair, conn, args, out, prefix)
            skipped_records += skipped
            if failed:
                fail_files += 1
            else:
                ok_files += 1
        conn.close()
        print(f"[batch] 完成 | 成功 {ok_files} 跳过 {skip_files} 失败 {fail_files} "
              f"无效记录 {skipped_records} | 耗时 {time.time()-started:.1f}s")
        return 0 if fail_files == 0 else 1

    path = args.input
    pair = tdx_file_to_code(path)
    if pair is None:
        print(f"[ERROR] 无法从文件名解析股票代码: {path}", file=sys.stderr)
        conn.close()
        return 2
    if is_index(*pair):
        print(f"[ERROR] {pair[0]} 是指数，无复权因子；本工具仅处理个股", file=sys.stderr)
        conn.close()
        return 2
    if args.output and args.mode != "both":
        out = Path(args.output)
    elif args.output_dir:
        out = Path(args.output_dir) / (path.stem + ".csv")
    else:
        # 默认写入当前工作目录，避免污染 TDX 数据源目录
        out = Path.cwd() / (path.stem + ".csv")
    result, skipped, failed = process_one(path, pair, conn, args, out, prefix)
    conn.close()
    print(f"[adjust] 完成 | 无效记录 {skipped} | 耗时 {time.time()-started:.1f}s")
    return 0 if not failed else 1


# ================================================================
# 子命令：verify（同股票原始/前复权/后复权一致性自检）
# ================================================================
def cmd_verify(args):
    db = writable_db(args.cache_db)
    conn = connect_db(db)
    path = args.input
    pair = tdx_file_to_code(path)
    if pair is None or is_index(*pair):
        print("[ERROR] verify 仅支持个股 .day 文件", file=sys.stderr)
        return 2
    raw, skipped = read_tdx_day(path)
    factors = load_factor_series(conn, tdx_to_tscode(*pair))
    algo = getattr(args, "algo", "affine")
    qfq, qmeta, _ = apply_adjustment(raw, factors, algo, "qfq", precision=args.precision)
    hfq, hmeta, _ = apply_adjustment(raw, factors, algo, "hfq", precision=args.precision)
    conn.close()
    dates = factors[0]
    if len(dates) < 2:
        print(f"[FAIL] 因子记录仅 {len(dates)} 条，无法形成有效复权序列；先执行 build-local 补全")
        return 1

    def rel(a, b):
        return abs(a - b) / b if b else float("inf")

    last_raw, last_qfq = raw[-1]["close"], qfq[-1]["close"]
    first_raw, first_hfq = raw[0]["close"], hfq[0]["close"]
    checks = [
        ("前复权末日价格≈原始末日价格", rel(last_qfq, last_raw), 0.005),
        ("后复权首日价格≈原始首日价格", rel(first_hfq, first_raw), 0.005),
    ]
    if len(raw) > 1:
        ratio_q = qfq[-1]["close"] / raw[-1]["close"] if raw[-1]["close"] else 0
        ratio_h = hfq[0]["close"] / raw[0]["close"] if raw[0]["close"] else 0
        checks.append(("基准端因子归一", max(abs(ratio_q - 1), abs(ratio_h - 1)), 0.005))

    all_ok = True
    print(f"[verify] {path.name} | 口径 {algo} | 原始 {len(raw)} 条 | 因子 {len(dates)} 条 | 跳过 {skipped}")
    for name, diff, tol in checks:
        status = "PASS" if diff <= tol else "FAIL"
        all_ok &= (status == "PASS")
        print(f"  [{status}] {name}: 相对误差 {diff:.6f} (容差 {tol})")
    print(f"[verify] {'通过' if all_ok else '未通过'}")
    return 0 if all_ok else 1


# ================================================================
# 子命令：check（入库后校验：因子完整性）
# ================================================================
def cmd_check(args):
    db = writable_db(args.cache_db)
    conn = connect_db(db, create=True)
    pairs = collect_codes(args)
    if not pairs:
        print("[ERROR] 未收集到股票代码", file=sys.stderr)
        conn.close()
        return 2

    started = time.time()
    tdx_root = Path(args.tdx_dir)
    results = []
    for i, (code, market) in enumerate(pairs, 1):
        ts_code = tdx_to_tscode(code, market)
        path = tdx_root / market / "lday" / f"{market}{code}.day"
        if not path.exists():
            continue
        raw, _ = read_tdx_day(path)
        if not raw:
            continue
        quote_dates = {r["date"].replace("-", "") for r in raw}

        local_dates = {
            str(r[0]) for r in conn.execute(
                "SELECT trade_date FROM local_adj_factors WHERE ts_code=?", (ts_code,)
            )
        }
        missing = quote_dates - local_dates
        extra = local_dates - quote_dates

        item = {
            "ts_code": ts_code,
            "quote_count": len(quote_dates),
            "local_factor_count": len(local_dates),
            "missing_count": len(missing),
            "extra_count": len(extra),
            "missing_sample": sorted(missing)[:5],
        }

        results.append(item)
        if i % 1000 == 0 or i == len(pairs):
            print(f"  进度 {i}/{len(pairs)} 已检 {len(results)} 只 | {time.time()-started:.1f}s")

    complete = sum(1 for r in results if r["missing_count"] == 0)
    with_gaps = [r for r in results if r["missing_count"] > 0]
    with_gaps.sort(key=lambda r: -r["missing_count"])
    print(f"[check] 目标 {len(pairs)} | 已检 {len(results)} | 因子完整 {complete} | 有缺口 {len(with_gaps)}")
    if with_gaps:
        print(f"[check] 缺口最大的 5 只:")
        for r in with_gaps[:5]:
            print(f"  {r['ts_code']} 缺 {r['missing_count']} 日 "
                  f"行情{r['quote_count']}/因子{r['local_factor_count']} 样本 {r['missing_sample']}")

    summary = {
        "db": db,
        "checked": len(results),
        "complete": complete,
        "with_gaps": len(with_gaps),
        "elapsed": time.time() - started,
    }
    if args.report:
        p = Path(args.report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"summary": summary, "details": results}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"[check] 报告 {p}")
    conn.close()
    return 0 if len(with_gaps) == 0 else 1


def build_parser():
    parser = argparse.ArgumentParser(
        description="TDX A股本地日线前复权/后复权工具（因子由本地 gbbq 自算）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  python tdx_adjust.py info --code sh600000
  python tdx_adjust.py build-local --tdx-dir <TDX_ROOT>
  python tdx_adjust.py check --report ./check_report.json
  python tdx_adjust.py adjust --input <TDX_ROOT>/sh/lday/sh600000.day --mode both --output-dir ./out
  python tdx_adjust.py adjust --input <TDX_ROOT>/sh/lday --pattern "sh6*.day" --limit 10 --output-dir ./out
  python tdx_adjust.py adjust --input <文件.day> --algo ratio --mode qfq --output-dir ./out
  python tdx_adjust.py verify --input <TDX_ROOT>/sh/lday/sh600000.day

路径可通过 --tdx-dir / --gbbq / --cache-db 指定，或设环境变量
TDX_ROOT / TDX_GBBQ / TDX_ADJ_CACHE_DB；均未提供时按常见安装位置自动探测。
""",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, cache=True):
        if cache:
            p.add_argument("--cache-db", default=default_cache_db(), help="因子SQLite路径")
        return p

    p_info = sub.add_parser("info", help="查看本地因子覆盖情况")
    common(p_info)
    p_info.add_argument("--code", help="个股代码，如 600000 或 sh600000")
    p_info.add_argument("--tail", type=int, default=0, help="打印末尾N条因子")
    p_info.set_defaults(func=cmd_info)

    p_local = sub.add_parser("build-local", help="从本地gbbq计算复权因子建库（需pytdx，无需联网）")
    common(p_local)
    p_local.add_argument("--codes", help="逗号分隔代码，如 600000,000001")
    p_local.add_argument("--codes-file", help="每行一个代码的文件")
    p_local.add_argument("--tdx-dir", default=detect_tdx_root(), help="TDX vipdoc 根目录（或 TDX_ROOT）")
    p_local.add_argument("--gbbq", help="gbbq 权息文件路径（默认由TDX根目录推导，或 TDX_GBBQ）")
    p_local.set_defaults(func=cmd_build_local)

    p_adj = sub.add_parser("adjust", help="对单个文件或整个目录做复权")
    common(p_adj)
    p_adj.add_argument("--input", required=True, type=Path, help=".day 文件或目录")
    p_adj.add_argument("--mode", choices=["qfq", "hfq", "both"], default="qfq")
    p_adj.add_argument("--algo", choices=["affine", "ratio"], default="affine",
                       help="复权口径：affine=仿射（默认，对齐通达信官方）；ratio=比例因子（对齐外部因子）")
    p_adj.add_argument("--as-of", help="前复权基准日 YYYY-MM-DD（默认行情末日）")
    p_adj.add_argument("--base-date", help="后复权基准日 YYYY-MM-DD（默认行情首日）")
    p_adj.add_argument("--precision", type=int, default=4, help="价格小数位")
    p_adj.add_argument("--output", help="单文件输出路径")
    p_adj.add_argument("--output-dir", help="批量输出目录")
    p_adj.add_argument("--output-format", choices=["csv", "day"], default="csv")
    p_adj.add_argument("--prefix", help="输出文件名前缀")
    p_adj.add_argument("--batch", action="store_true", help="强制目录批量模式")
    p_adj.add_argument("--pattern", default="*.day", help="批量匹配模式")
    p_adj.add_argument("--limit", type=int, help="批量最多处理文件数（冒烟用）")
    p_adj.set_defaults(func=cmd_adjust)

    p_chk = sub.add_parser("check", help="入库后校验：因子完整性")
    common(p_chk)
    p_chk.add_argument("--codes", help="逗号分隔代码")
    p_chk.add_argument("--codes-file", help="每行一个代码的文件")
    p_chk.add_argument("--tdx-dir", default=detect_tdx_root(), help="TDX vipdoc 根目录（或 TDX_ROOT）")
    p_chk.add_argument("--report", help="JSON 报告输出路径")
    p_chk.set_defaults(func=cmd_check)

    p_ver = sub.add_parser("verify", help="复权结果一致性自检")
    common(p_ver)
    p_ver.add_argument("--input", required=True, type=Path, help="个股 .day 文件")
    p_ver.add_argument("--algo", choices=["affine", "ratio"], default="affine",
                       help="复权口径：affine（默认）或 ratio")
    p_ver.add_argument("--precision", type=int, default=4)

    p_ver.set_defaults(func=cmd_verify)
    return parser


def main():
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
