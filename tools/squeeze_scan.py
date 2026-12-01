# -*- coding: utf-8 -*-
"""
挤压预警扫描 CLI

用法:
  # 1. 先探针：确认 OKX 衍生品接口的真实字段（本地不通时去 Actions 跑）
  python tools/squeeze_scan.py --probe BTCUSDT

  # 2. 小范围试跑
  python tools/squeeze_scan.py --symbols BTCUSDT,ETHUSDT,KITEUSDT,RIVERUSDT

  # 3. 全池扫描（成交额 Top N）
  python tools/squeeze_scan.py --top-n 120

  # 4. 输出 JSON 供后续分析
  python tools/squeeze_scan.py --top-n 120 --json output/squeeze.json

设计：本脚本不碰 scanner.py / PatternEngine，可与形态扫描并行独立运行。
"""
import argparse
import json
import logging
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "src"))

import yaml  # noqa: E402

from squeeze import (  # noqa: E402
    DerivSnapshot,
    OkxDerivClient,
    SqueezeAnalyzer,
    SqueezeMonitor,
    to_ccy,
    to_inst_id,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("squeeze_scan")


def load_cfg(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _w(text: str) -> int:
    """中文字符按 2 个宽度算，用于表格对齐"""
    return sum(2 if ord(ch) > 127 else 1 for ch in str(text))


def _pad(text: str, width: int) -> str:
    return str(text) + " " * max(0, width - _w(text))


def cmd_probe(cfg: dict, symbol: str) -> int:
    """
    打印每个接口的原始响应，用于校准字段名。
    设计动机：OKX 的 oiCcy / fundingRate 字段在不同 instType 下可能形态不同，
    与其猜，不如把原始 payload 打出来看一眼。
    """
    client = OkxDerivClient(
        timeout=cfg.get("timeout_seconds", 20),
        retry_max=cfg.get("retry_max", 1),
    )
    inst_id = to_inst_id(symbol)
    ccy = to_ccy(symbol)

    print(f"\n{'=' * 62}")
    print(f" 探针: {symbol}  ->  instId={inst_id}  ccy={ccy}")
    print(f"{'=' * 62}\n")

    probes = [
        ("资金费率当前", "/public/funding-rate", {"instId": inst_id}),
        ("资金费率历史", "/public/funding-rate-history",
         {"instId": inst_id, "limit": "5"}),
        ("持仓量", "/public/open-interest",
         {"instType": "SWAP", "instId": inst_id}),
        ("多空账户比", "/rubik/stat/contracts/long-short-account-ratio",
         {"ccy": ccy, "period": "5m"}),
        # 2026-12-01 补测：初版漏了这个。OI 历史序列是评分 C 分量(35分)的唯一来源，
        # 拿不到就等于整个模块退化成「只看费率」，区分不了充能与引爆。
        ("OI 历史(1H)", "/rubik/stat/contracts/open-interest-volume",
         {"ccy": ccy, "period": "1H"}),
        ("OI 历史(1D)", "/rubik/stat/contracts/open-interest-volume",
         {"ccy": ccy, "period": "1D"}),
    ]

    ok = 0
    for name, path, params in probes:
        data = client._get(path, params)
        if data is None:
            print(f"[FAIL] {name:<12} {path}")
            print(f"       params={params}\n")
            continue
        ok += 1
        preview = data[:2] if isinstance(data, list) else data
        print(f"[OK]   {name:<12} {path}")
        print(f"       条数={len(data) if isinstance(data, list) else '?'}"
              f"  样例={json.dumps(preview, ensure_ascii=False)}\n")

    print(f"结果: {ok}/{len(probes)} 个接口可用")
    if ok == 0:
        print("\n全部失败 —— 若在本地跑，大概率是没挂梯子（OKX 需港区节点）。")
        print("建议改用 GitHub Actions 跑：workflow 'squeeze-probe' 手动触发。")
    return 0 if ok == len(probes) else 1


def cmd_calibrate(sq_cfg: dict, symbols: str, max_workers: int = 3) -> int:
    """
    校准模式：对指定标的打印逐分量算分明细。

    动机：probe 只能证明「接口通」，证明不了「阈值对」。
    阈值错了模块照样静默跑，输出一堆误报或一堆漏报，还不报错。
    这里把中间过程全摊开 —— 一眼看出是费率阈值太松，还是 OI 判错。

    典型用法：拿几个已知结果的币去反推，比如
      RIVERUSDT（当时 -0.36% / OI +114%）应当高分
      BTCUSDT （费率中性）应当直接短路不出榜
    """
    from squeeze import SqueezeMonitor

    mon = SqueezeMonitor(sq_cfg)
    an = mon.analyzer
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]

    print(f"\n{'=' * 100}")
    print(f" 校准模式 · {len(syms)} 个标的")
    print(f" 阈值: min={an.min_score} high={an.high_score} extreme={an.extreme_score}")
    print(f" 费率: neg_watch={an.f_neg_watch} neg_severe={an.f_neg_severe} "
          f"pos_watch={an.f_pos_watch} pos_severe={an.f_pos_severe}")
    print(f" 多空比: low={an.ls_low} high={an.ls_high}")
    print(f" OI: surge={an.oi_surge_pct}% drain={an.oi_drain_pct}%")
    print(f"{'=' * 100}\n")

    hdr = (f"{_pad('标的', 13)}{_pad('费率%', 11)}{_pad('A/40', 7)}"
           f"{_pad('多空比', 9)}{_pad('B/25', 7)}"
           f"{_pad('OI变化%', 10)}{_pad('C/35', 7)}{_pad('趋势', 9)}"
           f"{_pad('总分', 7)}判定")
    print(hdr)
    print("-" * 100)

    for sym in syms:
        try:
            snap = mon.snapshot(sym)
        except Exception as exc:  # noqa: BLE001
            print(f"{_pad(sym, 13)}抓取异常: {exc}")
            continue

        a_score, direction = an._funding_score(snap.funding_now)
        ls = snap.ls_now
        oi_chg = an._oi_change(snap.oi_series)
        b_score = an._ls_score(ls, direction) if direction else 0.0
        c_score, oi_trend = an._oi_score(oi_chg)
        total = a_score + b_score + c_score

        if direction is None:
            verdict = "— 费率中性，短路"
        elif total < an.min_score:
            verdict = "未达线"
        elif total >= an.extreme_score:
            verdict = "EXTREME"
        elif total >= an.high_score:
            verdict = "high"
        else:
            verdict = "watch"

        f_disp = (f"{snap.funding_now * 100:.4f}"
                  if snap.funding_now is not None else "None")
        print(
            f"{_pad(sym, 13)}{_pad(f_disp, 11)}{_pad(f'{a_score:.0f}', 7)}"
            f"{_pad(f'{ls:.2f}' if ls else 'None', 9)}"
            f"{_pad(f'{b_score:.0f}', 7)}"
            f"{_pad(f'{oi_chg:+.1f}' if oi_chg is not None else 'None', 10)}"
            f"{_pad(f'{c_score:.0f}', 7)}{_pad(oi_trend, 9)}"
            f"{_pad(f'{total:.0f}', 7)}{verdict}"
        )
        note = f"      OI序列 {len(snap.oi_series)} 点"
        if snap.errors:
            note += f" | 缺失: {', '.join(snap.errors)}"
        print(note)

    print("-" * 100)
    print("判读提示：")
    print("  · 若'OI序列 0 点'或缺失含 oi_history → rubik 接口不可用，C 分量恒 17.5，需换源")
    print("  · 若多数币多空比都在 1.5~2.5 之间 → ls_high=2.0 太低，会误报，需上调")
    print("  · 若 RIVERUSDT 这类已知拥挤币拿不到 high → 费率阈值太松")
    return 0


def cmd_scan(cfg: dict, symbols, top_n, as_json, max_workers) -> int:
    sq_cfg = cfg.get("squeeze", {})
    monitor = SqueezeMonitor(sq_cfg)

    if symbols:
        syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
        log.info(f"指定标的 {len(syms)} 个: {', '.join(syms)}")
        results = monitor.scan(syms, max_workers=max_workers)
    else:
        results = monitor.scan_universe(top_n=top_n, max_workers=max_workers)

    print()
    if not results:
        print("无标的达到预警线。")
        print("（这是正常结果：挤压是少数事件，多数时候市场不拥挤。）")
        return 0

    header = f"{_pad('标的', 14)}{_pad('方向', 22)}{_pad('分数', 8)}" \
             f"{_pad('等级', 10)}{_pad('OI趋势', 10)}原因"
    print(header)
    print("-" * 110)

    for r in results:
        print(
            f"{_pad(r.symbol, 14)}"
            f"{_pad(r.direction_cn, 22)}"
            f"{_pad(r.score, 8)}"
            f"{_pad(r.level, 10)}"
            f"{_pad(r.oi_trend, 10)}"
            f"{'; '.join(r.reasons)}"
        )

    print("-" * 110)
    print(f"共 {len(results)} 个触发预警")

    extreme = [r for r in results if r.level == "extreme"]
    if extreme:
        print(f"\n[!] {len(extreme)} 个达 extreme 级别，优先人工复核")

    if as_json:
        os.makedirs(os.path.dirname(as_json) or ".", exist_ok=True)
        payload = {
            "generated_at": _now_iso(),
            "count": len(results),
            "items": [
                {
                    "symbol": r.symbol,
                    "direction": r.direction,
                    "score": r.score,
                    "level": r.level,
                    "oi_trend": r.oi_trend,
                    "funding": r.funding,
                    "ls_ratio": r.ls_ratio,
                    "oi_change_pct": r.oi_change_pct,
                    "reasons": r.reasons,
                }
                for r in results
            ],
        }
        with open(as_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"\nJSON 已写入 {as_json}")

    return 0


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    ap = argparse.ArgumentParser(description="衍生品挤压预警扫描")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--symbols", help="逗号分隔，如 BTCUSDT,ETHUSDT")
    ap.add_argument("--top-n", type=int, help="覆盖配置里的 squeeze.top_n")
    ap.add_argument("--workers", type=int, default=3, help="并发数(默认3)")
    ap.add_argument("--json", dest="json_path", help="结果写入 JSON 文件")
    ap.add_argument("--probe", metavar="SYMBOL",
                    help="打印原始接口响应后退出，如 --probe BTCUSDT")
    ap.add_argument("--calibrate", metavar="SYMBOLS",
                    help="校准模式：打印逐分量算分明细，如 --calibrate BTCUSDT,KITEUSDT")
    args = ap.parse_args()

    cfg_path = args.config
    if not os.path.isabs(cfg_path):
        cfg_path = os.path.join(_ROOT, cfg_path)

    cfg = load_cfg(cfg_path)
    sq_cfg = cfg.get("squeeze", {})

    if args.probe:
        return cmd_probe(sq_cfg, args.probe.upper())

    if args.calibrate:
        return cmd_calibrate(sq_cfg, args.calibrate, args.workers)

    if not sq_cfg.get("enabled", True):
        print("config 里 squeeze.enabled = false，跳过。")
        return 0

    top_n = args.top_n or sq_cfg.get("top_n", 120)
    return cmd_scan(cfg, args.symbols, top_n, args.json_path, args.workers)


if __name__ == "__main__":
    sys.exit(main())
