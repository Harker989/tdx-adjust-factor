#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
本地 gbbq -> 复权因子建库模块
=============================
仅在 build-local 子命令中导入；其余命令不依赖 pytdx。

数据来源：通达信 T0002/hq_cache/gbbq（加密权息文件，pytdx.GbbqReader 解密）

本模块同时产出两套因子，口径互不影响：

【仿射法 · 默认】Q = aff_mul × P + aff_add
  qfq 倒序递推（锚定行情末日 mul=1, add=0），跨过除权事件 e 时（k = 1+S+R）：
      add' = add + mul × (−D + R×K) / k
      mul' = mul / k
  仿射参数只依赖交易日历与除权事件，与价格水平无关；与通达信官方前复权逐日对齐
  （100 只高分红股实测 100/100 误差<1%，601336 归零）。

【比例因子法 · 备选】factor(d) = ∏ f_i，首日归一为 1.0
  单次除权倍数 f = P_prev × (1+S+R) / (P_prev − D + R×K)
  qfq = raw × factor(d) / factor(末日) ；hfq = raw × factor(d) / factor(首日)
  因子含 P_prev，把「固定金额派息」当比例处理，因子随历史价格水平漂移，
  高分红/低价股会系统性偏离官方价（实测最坏 >5%）。保留它是为了与
  外部 adj_factor 一类「比例口径」因子做交叉对照。

边界处理（两法共用）：
  · 事件日 > 行情末日 → 视为未来事件，直接剔除（否则会把未实施的除权施加到最新价）。
  · 停牌期事件 → 仿射倒序递推天然顺延到复牌前一根 bar；比例法在顺延时把
    上一事件的理论除权价作为下一事件的 P_prev（见 compute_ratio_series 的 chain_price）。

路径由调用方通过 --gbbq / TDX_GBBQ 提供，或从 TDX 根目录推导；本模块不含硬编码路径。
"""

from __future__ import annotations

import struct
import time
from collections import defaultdict
from pathlib import Path

MARKET_MAP = {0: "sz", 1: "sh", 2: "bj"}
CATEGORY_EXRIGHT = 1   # 除权除息（类别 5/9 为股本变动/送转实施，不直接用于因子）
RECORD_SIZE = 32
PRICE_SCALE = 100.0
DATE_MIN, DATE_MAX = 19900101, 29991231


def load_gbbq_events(gbbq_path: Path) -> tuple[dict, int]:
    """读 gbbq 中的除权除息事件，返回 {(market, code): [(date,D,K,S,R), ...]}, 总条数"""
    try:
        from pytdx.reader.gbbq_reader import GbbqReader
    except ImportError:
        raise RuntimeError("build-local 需要 pytdx，请先执行 pip install pytdx")

    if not Path(gbbq_path).exists():
        raise FileNotFoundError(f"gbbq 文件不存在: {gbbq_path}")

    df = GbbqReader().get_df(str(gbbq_path))
    events = defaultdict(list)
    count = 0
    for r in df.itertuples(index=False):
        if int(r.category) != CATEGORY_EXRIGHT:
            continue
        code = str(r.code).zfill(6)
        market = MARKET_MAP.get(int(r.market), "sh")
        events[(market, code)].append((
            str(r.datetime),
            float(r.hongli_panqianliutong),
            float(r.peigujia_qianzongguben),
            float(r.songgu_qianzongguben),
            float(r.peigu_houzongguben),
        ))
        count += 1
    for key in events:
        events[key].sort()
    return events, count


def read_tdx_closes(path: Path) -> dict[str, float]:
    """读 .day 的 date->close（不复权）；同时做基础合法性过滤"""
    if not Path(path).exists():
        return {}
    data = Path(path).read_bytes()
    out = {}
    for off in range(0, len(data) - RECORD_SIZE + 1, RECORD_SIZE):
        dv, _o, _h, _l, close, _amt, _vol, _res = struct.unpack(
            "<IIIIIfII", data[off:off + RECORD_SIZE]
        )
        if DATE_MIN <= dv <= DATE_MAX and 0 < close < 10_000_000:
            out[str(dv)] = close / PRICE_SCALE
    return out


def compute_affine_series(bars: dict[str, float], events: list) -> dict[str, tuple]:
    """
    仿射参数序列：返回 {YYYYMMDD: (mul, add)}，满足复权价 Q = mul × P + add。

    锚定行情末日：末日 mul=1、add=0（最新价与行情软件一致）。
    倒序递推，跨过除权日 e（k = 1+S+R）时：
        add' = add + mul × (-D + R×K) / k
        mul' = mul / k
    事件元组顺序同 load_gbbq_events：(date, D, K, S, R)，D/S/R 为每10股口径。

    关键边界：事件日 > 行情末日 的“未来事件”直接剔除，否则会把尚未实施的
    除权施加到最新价上（601336 曾因 20261210 未来分红整条序列被平移 0.73 元）。
    """
    if not bars:
        return {}
    dates = sorted(bars)
    last = dates[-1]
    pending = sorted([e for e in events if e[0] <= last])
    n = len(dates)
    mul = [0.0] * n
    add = [0.0] * n
    m, a = 1.0, 0.0
    ei = len(pending) - 1
    for i in range(n - 1, -1, -1):
        d = dates[i]
        while ei >= 0 and pending[ei][0] > d:
            _, D, K, S, R = pending[ei]
            ei -= 1
            D, S, R = D / 10.0, S / 10.0, R / 10.0
            k = 1.0 + S + R
            if k <= 0:
                continue
            a = a + m * (-D + R * K) / k
            m = m / k
        mul[i], add[i] = m, a
    return {dates[i]: (mul[i], add[i]) for i in range(n)}


def compute_ratio_series(bars: dict[str, float], events: list) -> dict[str, float]:
    """
    比例因子法（累计乘子）：返回 {YYYYMMDD: factor}，首日归一为 1.0。

    单次除权倍数：f = P_prev × (1 + S + R) / (P_prev − D + R × K)
        P_prev = 除权日前一交易日的不复权收盘价（每股口径的 D/S/R/K）
    累计：factor(d) = ∏ f_i（所有事件日 <= d）
    应用：qfq = raw × factor(d) / factor(基准日) ；hfq = raw × factor(d) / factor(首日)

    与仿射法的差别：本式含 P_prev，把「固定金额派息 D」当成比例处理，
    因此因子随历史价格水平漂移 —— 同一方案在 100 元股与 5 元股上因子不同，
    高分红/低价股会系统性偏离官方价。保留此口径是为了与外部比例类因子
    （第三方 adj_factor 序列等）对照，不作为默认。

    边界处理：
      · 事件日 > 行情末日 → 未来事件剔除（与仿射法一致）。
      · 停牌期连续除权 → 同一停牌段内第二个事件的 P_prev 用第一个事件的
        理论除权价 base/f，而非停牌前收盘价，否则跌幅被重复计入。
      · 分母 <= 0（累计分红超过股价）→ 跳过该次除权并保持因子不变，
        避免产生负因子。
    """
    if not bars:
        return {}
    dates = sorted(bars)
    last = dates[-1]
    pending = sorted([e for e in events if e[0] <= last])
    out = {}
    sigma = 1.0
    ei = 0
    prev_close = None    # 上一交易日原始收盘
    chain_price = None   # 同一停牌段内的理论除权价
    for d in dates:
        while ei < len(pending) and pending[ei][0] <= d:
            _, D, K, S, R = pending[ei]
            ei += 1
            D, S, R = D / 10.0, S / 10.0, R / 10.0
            base = chain_price if chain_price is not None else prev_close
            if base is None or base <= 0:
                continue
            denom = base - D + R * K
            if denom <= 0:
                continue
            f = base * (1.0 + S + R) / denom
            if f <= 0:
                continue
            sigma *= f
            chain_price = base / f     # 理论除权价，供同一停牌段后续事件使用
        out[d] = sigma
        prev_close = bars[d]
        chain_price = None             # 已出现交易日，链条重置
    return out


def build_local_db(conn, args, pairs, events, log=print):
    """逐股计算并写入 local_adj_factors 表；返回统计字典

    同时写入两套因子：aff_mul/aff_add（仿射，默认口径）与 adj_factor（比例因子）。
    两者由同一份 gbbq 事件与同一份 .day 收盘序列算出，必然自洽可对照。
    """
    started = time.time()
    tdx_root = Path(args.tdx_dir)
    ok = skipped = failed = inserted = 0
    for i, (code, market) in enumerate(pairs, 1):
        pair = (market, code)
        evs = events.get(pair, [])
        path = tdx_root / market / "lday" / f"{market}{code}.day"
        try:
            bars = read_tdx_closes(path)
            if not bars:
                skipped += 1
                log(f"  [{i}/{len(pairs)}] {market}{code} SKIP 无有效行情")
                continue
            aff = compute_affine_series(bars, evs)
            if not aff:
                skipped += 1
                continue
            ratio = compute_ratio_series(bars, evs)
            ts_code = f"{code}.{market.upper()}"
            rows = [
                (ts_code, d, round(m, 10), round(a, 8),
                 round(ratio[d], 10) if d in ratio else None)
                for d, (m, a) in aff.items()
            ]
            conn.executemany(
                "INSERT OR REPLACE INTO local_adj_factors "
                "(ts_code, trade_date, aff_mul, aff_add, adj_factor, source) "
                "VALUES (?,?,?,?,?,'gbbq')",
                rows,
            )
            conn.commit()
            ok += 1
            inserted += len(rows)
        except Exception as exc:
            failed += 1
            log(f"  [{i}/{len(pairs)}] {market}{code} FAIL {type(exc).__name__}: {str(exc)[:90]}")
        if i % 500 == 0 or i == len(pairs):
            log(f"  进度 {i}/{len(pairs)} | 成功 {ok} 跳过 {skipped} 失败 {failed} "
                f"新增 {inserted:,} 行 | {time.time()-started:.1f}s")
    return {"ok": ok, "skipped": skipped, "failed": failed,
            "inserted": inserted, "elapsed": time.time() - started}
