"""
衍生品持仓结构 —— 挤压（squeeze）预警模块

动机（2026-12-01）：
  EVAA 24h +400%、RIVER 24h +123%，而同期 KITE -12%。
  三个币的 K 线形态无法解释这种分化 —— 真正的驱动是**持仓拥挤方向**：
    - EVAA：11/27、11/30 解锁，市场一致预期砸盘 → 空头拥挤 → 反向逼空
    - RIVER：资金费率 -0.36%，空头付钱给多头 → 自行回补
    - KITE：多头拥挤（账户多空比 36.7%）→ 解锁前抢跑砸盘 → 多头被埋
  形态扫描器天然抓不到这类行情，因为它不是几何结构，是杠杆结构。

本模块职责：
  1. 抓 OKX 公开衍生品数据：资金费率、持仓量(OI)、多空账户比
  2. 算一个「挤压评分」，分两个方向：
       short_squeeze —— 空头拥挤，向上踩踏风险（EVAA / RIVER 型）
       long_squeeze  —— 多头拥挤，向下踩踏风险（KITE 型）
  3. 区分「正在充能」与「已经引爆」：OI 趋势是关键
       OI 上升 + 费率极值 = 弹药还在堆积
       OI 下降 + 价格已大幅波动 = 爆完了，此处追单是接最后一棒

设计约束：
  - 不碰 src/market_data.py 的现有 K 线逻辑，避免污染回测
  - 所有阈值走 config.yaml，代码无魔法数字
  - 任一接口失败只降级，不抛异常（GitHub Actions 上宁缺勿崩）
  - 不依赖 Binance：Actions 是美国 IP，Binance futures 返回 451

已知局限（务必知情，别当真理用）：
  - OKX 的多空比是「账户数之比」，不是「持仓量之比」。
    散户爱开小单，大户爱开大单，账户比会被散户噪声主导。
  - OI 是全场总量，看不出多空各占多少。方向靠费率推断，是间接证据。
  - 数据是 5m/1h 快照，抓不到盘中瞬间的挤压。
  - 本模块只描述「结构脆弱程度」，不预测方向、不预测时间点。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

OKX_V5_ROOT = "https://www.okx.com/api/v5"


# ---------------------------------------------------------------- 工具函数

def to_inst_id(symbol: str) -> str:
    """BTCUSDT -> BTC-USDT-SWAP（OKX 永续合约命名）"""
    s = symbol.upper()
    if s.endswith("USDT"):
        base = s[:-4]
    elif s.endswith("USD"):
        base = s[:-3]
    else:
        base = s
    return f"{base}-USDT-SWAP"


def to_ccy(symbol: str) -> str:
    """
    BTCUSDT -> BTC（rubik 系列接口用 ccy 而不是 instId）

    OKX 的百倍/千倍合约命名有差异：1000PEPE-USDT-SWAP 的 ccy 是 PEPE。
    这里做前缀剥离，但真实对应关系需在 Actions 上跑 probe 校准
    （见 tools/probe_squeeze.py）。
    """
    s = symbol.upper()
    if s.endswith("USDT"):
        base = s[:-4]
    elif s.endswith("USD"):
        base = s[:-3]
    else:
        base = s

    for prefix in ("1000000", "10000", "1000", "100", "1M"):
        if base.startswith(prefix) and len(base) > len(prefix):
            return base[len(prefix):]
    return base


# ---------------------------------------------------------------- 数据抓取

class OkxDerivClient:
    """
    OKX v5 公开衍生品数据客户端（无需鉴权）

    端点：
      资金费率     /public/funding-rate
      费率历史     /public/funding-rate-history
      持仓量       /public/open-interest
      多空账户比   /rubik/stat/contracts/long-short-account-ratio

    限流：公开接口 20 请求 / 2 秒。这里按 ~7 req/s 节流留余量。
    """

    MIN_REQUEST_INTERVAL = 0.14

    def __init__(self, timeout: int = 20, retry_max: int = 2):
        self.session = requests.Session()
        # 同 OkxClient：不吃环境代理，避免失效代理掩盖真实网络状态
        self.session.trust_env = False
        self.timeout = timeout
        self.retry_max = retry_max
        self._last_req = 0.0

    def _throttle(self) -> None:
        elapsed = time.time() - self._last_req
        if elapsed < self.MIN_REQUEST_INTERVAL:
            time.sleep(self.MIN_REQUEST_INTERVAL - elapsed)
        self._last_req = time.time()

    def _get(self, path: str, params: Optional[dict] = None) -> Optional[list]:
        """GET /api/v5{path}，失败返回 None（调用方负责降级）"""
        url = f"{OKX_V5_ROOT}{path}"

        for attempt in range(self.retry_max + 1):
            self._throttle()
            try:
                resp = self.session.get(url, params=params or {}, timeout=self.timeout)

                if resp.status_code == 429:
                    logger.warning("[squeeze] OKX 429 限流，等待 5s")
                    time.sleep(5)
                    continue

                resp.raise_for_status()
                payload = resp.json()

                if payload.get("code") != "0":
                    logger.warning(
                        f"[squeeze] OKX {path} 返回错误 "
                        f"{payload.get('code')}: {payload.get('msg')}"
                    )
                    return None

                return payload.get("data", [])

            except Exception as exc:  # noqa: BLE001 —— 网络层任何异常都只降级
                if attempt < self.retry_max:
                    time.sleep(1.5 * (attempt + 1))
                else:
                    logger.warning(f"[squeeze] OKX {path} 请求失败: {exc}")

        return None

    # --- 具体接口 ---------------------------------------------------

    def funding_now(self, inst_id: str) -> Optional[float]:
        """当期资金费率。OKX 返回字符串小数，0.0001 = 0.01%"""
        data = self._get("/public/funding-rate", {"instId": inst_id})
        if not data:
            return None
        try:
            return float(data[0]["fundingRate"])
        except (KeyError, TypeError, ValueError):
            return None

    def funding_history(self, inst_id: str, limit: int = 21) -> List[float]:
        """历史资金费率，返回由旧到新的顺序"""
        data = self._get(
            "/public/funding-rate-history",
            {"instId": inst_id, "limit": str(min(limit, 100))},
        )
        if not data:
            return []

        rows: List[Tuple[int, float]] = []
        for row in data:
            try:
                rows.append((int(row["fundingTime"]), float(row["fundingRate"])))
            except (KeyError, TypeError, ValueError):
                continue

        rows.sort(key=lambda x: x[0])
        return [r[1] for r in rows]

    def open_interest(self, inst_id: str) -> Optional[float]:
        """
        当期持仓量，取 oiCcy（币本位数量）而非 oi（张数）。
        oiCcy 跨币种可直接比较百分比变化，张数不行（合约面值各异）。
        """
        data = self._get(
            "/public/open-interest", {"instType": "SWAP", "instId": inst_id}
        )
        if not data:
            return None
        row = data[0]
        for key in ("oiCcy", "oi"):
            try:
                val = float(row[key])
                if val > 0:
                    return val
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def long_short_ratio(self, ccy: str, period: str = "5m",
                         limit: int = 12) -> List[float]:
        """
        多空账户比时间序列，返回由旧到新。

        rubik 返回 [[ts, ratio], ...]，通常倒序；这里按 ts 排序保证顺序稳定。
        """
        data = self._get(
            "/rubik/stat/contracts/long-short-account-ratio",
            {"ccy": ccy, "period": period},
        )
        if not data:
            return []

        rows: List[Tuple[int, float]] = []
        for row in data:
            try:
                rows.append((int(row[0]), float(row[1])))
            except (IndexError, TypeError, ValueError):
                continue

        rows.sort(key=lambda x: x[0])
        series = [r[1] for r in rows]
        return series[-limit:] if limit else series

    def open_interest_history(self, ccy: str, period: str = "1H",
                              limit: int = 12) -> List[float]:
        """
        OI 历史序列，返回由旧到新。

        注意：这里的 OI 是 rubik 口径的 USD 总值，与 open_interest() 的
        oiCcy（币数量）单位不同。这里只用它算**相对变化率**，单位不影响趋势判断，
        但不要把两个值直接相减混用。

        rubik 的 period 只保证 1H / 1D 可用，5m 不一定支持 —— 拿不到就返回空，
        上层会降级成 oi_trend=unknown，不会崩。
        """
        data = self._get(
            "/rubik/stat/contracts/open-interest-volume",
            {"ccy": ccy, "period": period},
        )
        if not data:
            return []

        rows: List[Tuple[int, float]] = []
        for row in data:
            try:
                rows.append((int(row[0]), float(row[1])))
            except (IndexError, TypeError, ValueError):
                continue

        rows.sort(key=lambda x: x[0])
        series = [r[1] for r in rows]
        return series[-limit:] if limit else series


# ---------------------------------------------------------------- 快照结构

@dataclass
class DerivSnapshot:
    """单个标的的衍生品快照。任一字段可为 None（该接口失败）。"""
    symbol: str
    inst_id: str
    ccy: str
    funding_now: Optional[float] = None
    funding_series: List[float] = field(default_factory=list)
    oi_now: Optional[float] = None
    oi_series: List[float] = field(default_factory=list)
    ls_series: List[float] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def ls_now(self) -> Optional[float]:
        return self.ls_series[-1] if self.ls_series else None

    @property
    def has_data(self) -> bool:
        return self.funding_now is not None or self.oi_now is not None


@dataclass
class SqueezeResult:
    """一个标的的挤压评估结论"""
    symbol: str
    direction: str          # short_squeeze / long_squeeze
    score: float            # 0-100，越高越脆弱
    level: str              # watch / high / extreme
    oi_trend: str           # rising / falling / flat / unknown
    funding: Optional[float]
    ls_ratio: Optional[float]
    oi_change_pct: Optional[float]
    reasons: List[str] = field(default_factory=list)

    @property
    def direction_cn(self) -> str:
        return "空头拥挤（向上踩踏）" if self.direction == "short_squeeze" \
            else "多头拥挤（向下踩踏）"


# ---------------------------------------------------------------- 评分逻辑

class SqueezeAnalyzer:
    """
    纯计算，不碰网络 —— 方便单测。

    评分三块（合计 100）：
      A. 资金费率极值   0-40   方向信号的直接证据（谁在付钱）
      B. 多空账户比     0-25   散户情绪的间接证据
      C. OI 趋势        0-35   弹药是否还在堆积 —— 区分「充能」与「引爆」

    C 是相对 A/B 的乘数式修正：费率和多空比给出方向，OI 给出现在能不能打。
    """

    def __init__(self, cfg: dict):
        th = cfg.get("thresholds", {})
        self.f_neg_watch = th.get("funding_neg_watch", -0.0005)
        self.f_neg_severe = th.get("funding_neg_severe", -0.0030)
        self.f_pos_watch = th.get("funding_pos_watch", 0.0005)
        self.f_pos_severe = th.get("funding_pos_severe", 0.0015)
        self.ls_low = th.get("ls_ratio_low", 0.80)
        self.ls_high = th.get("ls_ratio_high", 2.00)
        self.oi_surge_pct = th.get("oi_surge_pct", 20.0)
        self.oi_drain_pct = th.get("oi_drain_pct", -15.0)
        self.min_score = th.get("min_score", 55.0)
        self.high_score = th.get("high_score", 72.0)
        self.extreme_score = th.get("extreme_score", 85.0)

    @staticmethod
    def _interp(value: float, lo: float, hi: float) -> float:
        """value 从 lo 走到 hi 时，返回 0->1 的线性比例（自动处理方向）"""
        if lo == hi:
            return 1.0
        ratio = (value - lo) / (hi - lo)
        return max(0.0, min(1.0, ratio))

    def _funding_score(self, funding: Optional[float]) -> Tuple[float, Optional[str]]:
        """资金费率分（0-40）与方向"""
        if funding is None:
            return 0.0, None

        if funding <= self.f_neg_watch:
            # 负费率 —— 空头在付钱给多头 —— 空头拥挤
            strength = self._interp(funding, self.f_neg_watch, self.f_neg_severe)
            return 40.0 * strength, "short_squeeze"

        if funding >= self.f_pos_watch:
            strength = self._interp(funding, self.f_pos_watch, self.f_pos_severe)
            return 40.0 * strength, "long_squeeze"

        # 费率中性区：按绝对值给一点点分，但不定方向
        return 0.0, None

    def _ls_score(self, ratio: Optional[float],
                  direction: str) -> float:
        """多空账户比分（0-25）"""
        if ratio is None or ratio <= 0:
            return 0.0

        if direction == "short_squeeze":
            lo, hi = self.ls_low, 0.5   # 0.8 起分，0.5 满分
            if ratio >= lo:
                return 0.0
            return 25.0 * self._interp(ratio, lo, hi)

        hi_bad, hi_worst = self.ls_high, 3.0
        if ratio <= hi_bad:
            return 0.0
        return 25.0 * self._interp(ratio, hi_bad, hi_worst)

    def _oi_score(self, oi_change_pct: Optional[float]) -> Tuple[float, str]:
        """
        OI 趋势分（0-35）

        rising：杠杆在堆积 → 弹药充足，给满分
        flat  ：没变化 → 给一半
        falling：杠杆在撤 → 已经爆过了或没人玩 → 低分
                （这正是 EVAA 的情形：价格涨 400% 但 OI 降 17%）
        """
        if oi_change_pct is None:
            return 17.5, "unknown"       # 拿不到就按中性处理

        if oi_change_pct >= self.oi_surge_pct:
            return 35.0, "rising"
        if oi_change_pct <= self.oi_drain_pct:
            return 6.0, "falling"

        # 0% 变化必须落在 17.5（中性）。不能用 [drain, surge] 直接插值：
        # 区间不对称（-15..+20）会把 0% 算成 7.5，把中性误读成"在撤"。
        if oi_change_pct >= 0:
            ratio = oi_change_pct / self.oi_surge_pct if self.oi_surge_pct else 1.0
            return 17.5 + 17.5 * min(1.0, ratio), "flat"

        ratio = oi_change_pct / self.oi_drain_pct if self.oi_drain_pct else 1.0
        return 17.5 + (6.0 - 17.5) * min(1.0, ratio), "flat"

    @staticmethod
    def _oi_change(series: List[float]) -> Optional[float]:
        """OI 首尾变化百分比"""
        if len(series) < 2:
            return None
        first, last = series[0], series[-1]
        if first <= 0:
            return None
        return (last - first) / first * 100.0

    def evaluate(self, snap: DerivSnapshot) -> Optional[SqueezeResult]:
        """
        返回达标结果；未达标返回 None。
        数据不足时不硬评 —— 宁可漏报，不要编。
        """
        if not snap.has_data:
            return None

        funding_score, direction = self._funding_score(snap.funding_now)
        if direction is None:
            return None

        ls_ratio = snap.ls_now
        oi_change = self._oi_change(snap.oi_series)

        ls_score = self._ls_score(ls_ratio, direction)
        oi_score, oi_trend = self._oi_score(oi_change)

        total = funding_score + ls_score + oi_score

        reasons: List[str] = []
        if snap.funding_now is not None:
            sign = "负" if snap.funding_now < 0 else "正"
            reasons.append(
                f"资金费率 {snap.funding_now * 100:.3f}%（{sign}，"
                f"年化 {snap.funding_now * 3 * 365 * 100:.1f}%）"
            )
        if ls_ratio is not None:
            reasons.append(f"多空账户比 {ls_ratio:.2f}")
        if oi_change is not None:
            reasons.append(f"OI {oi_change:+.1f}%（{oi_trend}）")
        if snap.errors:
            reasons.append(f"缺失字段 {len(snap.errors)} 项")

        if total < self.min_score:
            return None

        if total >= self.extreme_score:
            level = "extreme"
        elif total >= self.high_score:
            level = "high"
        else:
            level = "watch"

        return SqueezeResult(
            symbol=snap.symbol,
            direction=direction,
            score=round(total, 1),
            level=level,
            oi_trend=oi_trend,
            funding=snap.funding_now,
            ls_ratio=ls_ratio,
            oi_change_pct=round(oi_change, 2) if oi_change is not None else None,
            reasons=reasons,
        )


# ---------------------------------------------------------------- 编排层

class SqueezeMonitor:
    """把「抓数据」和「算分」串起来，对一批标的产出排行榜"""

    def __init__(self, cfg: dict, client: Optional[OkxDerivClient] = None):
        self.cfg = cfg
        self.client = client or OkxDerivClient(
            timeout=cfg.get("timeout_seconds", 20),
            retry_max=cfg.get("retry_max", 2),
        )
        self.analyzer = SqueezeAnalyzer(cfg)
        self.funding_lookback = int(cfg.get("funding_lookback", 21))
        self.ls_period = cfg.get("ls_period", "5m")
        self.oi_period = cfg.get("oi_period", "1H")
        self.oi_lookback = int(cfg.get("oi_lookback_points", 12))

    def snapshot(self, symbol: str) -> DerivSnapshot:
        inst_id = to_inst_id(symbol)
        ccy = to_ccy(symbol)
        snap = DerivSnapshot(symbol=symbol, inst_id=inst_id, ccy=ccy)

        snap.funding_now = self.client.funding_now(inst_id)
        if snap.funding_now is None:
            snap.errors.append("funding_now")

        snap.funding_series = self.client.funding_history(
            inst_id, self.funding_lookback
        )
        if not snap.funding_series:
            snap.errors.append("funding_history")

        snap.oi_now = self.client.open_interest(inst_id)
        if snap.oi_now is None:
            snap.errors.append("open_interest")

        snap.oi_series = self.client.open_interest_history(
            ccy, self.oi_period, self.oi_lookback
        )
        if not snap.oi_series:
            # 历史序列拿不到时，至少保留当期值，让 oi_now 仍然可报
            snap.oi_series = [snap.oi_now] if snap.oi_now else []
            snap.errors.append("oi_history")

        snap.ls_series = self.client.long_short_ratio(ccy, self.ls_period)
        if not snap.ls_series:
            snap.errors.append("long_short_ratio")

        return snap

    def scan(self, symbols: List[str],
             max_workers: int = 3) -> List[SqueezeResult]:
        """
        并发抓取一批标的。用线程池但限制并发，避开 OKX 限流。
        单个标的失败不影响整体。
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        results: List[SqueezeResult] = []
        total = len(symbols)

        def _work(sym: str) -> Optional[SqueezeResult]:
            try:
                return self.analyzer.evaluate(self.snapshot(sym))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[squeeze] {sym} 评估异常: {exc}")
                return None

        done = 0
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_work, s): s for s in symbols}
            for fut in as_completed(futures):
                done += 1
                if done % 20 == 0:
                    logger.info(f"[squeeze] 进度 {done}/{total}")
                res = fut.result()
                if res is not None:
                    results.append(res)

        results.sort(key=lambda r: r.score, reverse=True)
        return results

    def scan_universe(self, top_n: Optional[int] = None,
                      max_workers: int = 3) -> List[SqueezeResult]:
        """
        自动取标的池（成交额 Top N），不需要外部传 symbols。

        这里独立取 ticker，不复用 MarketDataClient —— 避免把 squeezed
        模块耦合进 scanners 的主流程，保持两边可独立运行/回滚。
        """
        top_n = top_n or int(self.cfg.get("top_n", 120))
        symbols = self._fetch_top_symbols(top_n)
        logger.info(f"[squeeze] 标的池 {len(symbols)} 个")
        return self.scan(symbols, max_workers=max_workers)

    def _fetch_top_symbols(self, top_n: int) -> List[str]:
        """OKX SWAP ticker 按 24h 成交额(USD) 排序取前 N"""
        data = self.client._get("/market/tickers", {"instType": "SWAP"})
        if not data:
            logger.error("[squeeze] 取 ticker 失败，标的池为空")
            return []

        rows: List[Tuple[float, str]] = []
        for row in data:
            inst_id = row.get("instId", "")
            if not inst_id.endswith("-USDT-SWAP"):
                continue
            try:
                vol_usd = float(row.get("volCcy24h", 0) or 0)
            except (TypeError, ValueError):
                continue
            # volCcy24h 是币数量，乘最新价得 USD 成交额
            try:
                last = float(row.get("last", 0) or 0)
            except (TypeError, ValueError):
                last = 0.0
            rows.append((vol_usd * last, inst_id))

        rows.sort(key=lambda x: x[0], reverse=True)

        symbols = []
        for _, inst_id in rows[:top_n]:
            base = inst_id.split("-")[0]
            symbols.append(f"{base}USDT")
        return symbols
