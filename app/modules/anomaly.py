# [zh] fix: 修复单次超时 / 恢复日误报 (2026-12-03)
#  A. RTT 特征只用成功小时历史；当前小时全失败、或成功历史不足 3 个样本时，RTT 特征不计分
#  B. 丢包只算恶化（恢复不计分）且需持续（相邻小时也有丢包才计分）
#  C. 上报的 max_change_ratio 封顶 1000.0（仅显示，不影响打分）
#  D. 变化率保底（45/60/75）需 |cur-hist_mean|>=10ms；RTT hist_std 下限 2.0ms
# 验证：25042693 55.4->19.2、25139657 62.1->23.7、25139247 82.0->0.0，5633 真故障 55.0 不变照告警
# [zh] fix: 修复持续时延劣化漏报 (2026-12-11，25040300 时延 2037ms 只打 41.2 不告警)
#  E. 基线改中位数 + MAD 稳健标准差：异常日混进历史不再污染基线
#     （原均值/标准差下同小时历史 [10,11,2037] 均值 686、std 1170，z 只剩 1.15）
#  F. 绝对时延兜底：当天连续 >=6 小时 rtt_mean>=1000ms 直接 100 分告警，
#     不依赖相对偏离、不受历史样本门槛限制（纯时延无丢包时保底 75x0.55=41.25
#     天然过不了 50 分告警线，2000ms 这种量级必须有绝对规则）
# app/modules/anomaly.py
import re
import math
import asyncio
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

import pandas as pd
import numpy as np

from app.core.logger import log
from app.core.database import BaseStationCache, CacheMutex
from app.modules.alarm import send_alarm
from app.schemas.alarm import AlarmType, AlarmParam
from app.core.loop import get_main_loop

# 绝对时延兜底：当天连续这么多小时 rtt_mean 超过阈值，直接满分告警。
# 纯时延无丢包时相对打分上限是保底 75x(0.30+0.25)=41.25，过不了 50 分
# 告警线；>=1000ms 已是业务不可用量级，不该再靠相对偏离判断。
ABS_RTT_THRESHOLD_MS = 1000.0
ABS_RTT_CONSECUTIVE_HOURS = 6

# ====================== 结果对象（上报/落盘仍用） ======================
class AnomalyResult:
    def __init__(self, **kwargs):
        self.station_id = kwargs.get("station_id")
        self.date = kwargs.get("date")
        self.anomaly_score = kwargs.get("anomaly_score", 0.0)
        self.alert_level = kwargs.get("alert_level", "normal")
        self.rtt_mean = kwargs.get("rtt_mean", 0.0)
        self.baseline_rtt = kwargs.get("baseline_rtt", 0.0)
        self.max_change_ratio = kwargs.get("max_change_ratio", 0.0)
        self.rtt_contrib = kwargs.get("rtt_contrib", 0.0)
        self.rtt_p95_contrib = kwargs.get("rtt_p95_contrib", 0.0)
        self.loss_contrib = kwargs.get("loss_contrib", 0.0)
        self.data_points = kwargs.get("data_points", 0)
        self.history_days = kwargs.get("history_days", 0)
        self.continuous_fail_hours = kwargs.get("continuous_fail_hours", 0)

# ====================== 主入口 ======================
def detect_network_anomaly():
    """每天凌晨2点执行基站网络异常检测（小时级同小时对比）"""
    start = datetime.now()
    log.info("=== 开始执行基站网络异常检测任务（pandas + 小时级同小时对比） ===")

    df = fetch_last_n_days_data(days=7)
    if df is None or df.empty:
        log.warning("未找到任何日志数据，跳过检测")
        return

    results = calculate_anomaly(df)
    alert_count = 0
    for r in results:
        if r.anomaly_score >= 50 or r.continuous_fail_hours >= 12:
            alert_count += 1
            log.warning(
                f"【异常】基站 {r.station_id} | 分数 {r.anomaly_score:.1f} | {r.alert_level} | "
                f"当前RTT {r.rtt_mean:.2f}ms | 基线 {r.baseline_rtt:.2f}ms | "
                f"突变 {r.max_change_ratio:.1f}% | 连续失败 {r.continuous_fail_hours} 小时"
            )
            _report_anomaly_alarm(r)

    log.info(
        f"异常检测完成！共检测 {len(results)} 个基站，发现 {alert_count} 个异常/关注，"
        f"耗时 {datetime.now() - start}"
    )
    save_anomaly_results(results)

def _report_anomaly_alarm(r: AnomalyResult):
    try:
        station_ip = get_station_ip(r.station_id)
        extra_para = [
            AlarmParam(name="station_id", value=str(r.station_id)),
            AlarmParam(name="station_ip", value=station_ip),
            AlarmParam(name="anomaly_score", value=f"{r.anomaly_score:.1f}"),
            AlarmParam(name="alert_level", value=r.alert_level),
            AlarmParam(name="rtt_mean", value=f"{r.rtt_mean:.2f}"),
            AlarmParam(name="baseline_rtt", value=f"{r.baseline_rtt:.2f}"),
            AlarmParam(name="max_change_ratio", value=f"{r.max_change_ratio:.1f}"),
            AlarmParam(name="continuous_fail_hours", value=str(r.continuous_fail_hours)),
            AlarmParam(name="history_days", value=str(r.history_days)),
        ]

        alarm_id = "50004000"
        alarm_identifier = "bs detect anomaly abnormal"   # 建议和 AgwAlarmIdMap 的 key 对齐

        # 在主 loop 里执行 send_alarm（线程安全）
        loop = get_main_loop()
        future = asyncio.run_coroutine_threadsafe(
            send_alarm(
                alarm_id=alarm_id,
                alarm_type=AlarmType.GENERATE,   # 或 "GENERATE"，看你枚举定义
                alarm_identifier=alarm_identifier,
                instance_id = str(r.station_id),
                extra_para=extra_para,
                send_anyway=True,
            ),
            loop,
        )
        # 可选：等放入队列完成（超时防止卡死）
        future.result(timeout=5)

        log.info(f"已强制提交基站 {r.station_id} 异常告警到上报队列")
    except Exception as e:
        log.error(f"上报基站 {r.station_id} 异常告警失败: {e}")

# ====================== 核心计算 ======================
def calculate_anomaly(df: pd.DataFrame) -> List[AnomalyResult]:
    """
    df 列: station_id, timestamp, rtt, is_ok
    """
    hourly = aggregate_to_hourly(df)
    results = []
    for station_id, g in hourly.groupby("station_id", sort=False):
        res = compute_single_station(int(station_id), g, df)
        results.append(res)
    results.sort(key=lambda x: x.anomaly_score, reverse=True)
    return results

def aggregate_to_hourly(df: pd.DataFrame) -> pd.DataFrame:
    """分钟级 → 小时级聚合；rtt_p95 为真实 95 分位（样本不足时回退 max）"""
    if df.empty:
        return pd.DataFrame(columns=[
            "station_id", "hour", "rtt_mean", "rtt_p95",
            "total_count", "ok_count", "loss_rate"
        ])

    work = df.copy()
    work["hour"] = work["timestamp"].dt.floor("h")

    # 每小时总次数
    total = (
        work.groupby(["station_id", "hour"], as_index=False)
        .size()
        .rename(columns={"size": "total_count"})
    )

    # 成功样本（is_ok 且 rtt > 0）
    ok_mask = work["is_ok"] & (work["rtt"] > 0)
    ok_df = work.loc[ok_mask]

    def _safe_p95(s: pd.Series) -> float:
        """样本 < 5 时用 max，否则用真实 95 分位"""
        n = len(s)
        if n == 0:
            return 0.0
        if n < 5:
            return float(s.max())
        return float(np.percentile(s.to_numpy(dtype=float), 95))

    if ok_df.empty:
        ok_stats = pd.DataFrame(
            columns=["station_id", "hour", "ok_count", "rtt_mean", "rtt_p95"]
        )
    else:
        ok_stats = (
            ok_df.groupby(["station_id", "hour"], as_index=False)
            .agg(
                ok_count=("rtt", "size"),
                rtt_mean=("rtt", "mean"),
                rtt_p95=("rtt", _safe_p95),
            )
        )

    hourly = total.merge(ok_stats, on=["station_id", "hour"], how="left")
    hourly["ok_count"] = hourly["ok_count"].fillna(0).astype(int)
    hourly["rtt_mean"] = hourly["rtt_mean"].fillna(0.0)
    hourly["rtt_p95"] = hourly["rtt_p95"].fillna(0.0)
    hourly["loss_rate"] = 1.0 - (
        hourly["ok_count"] / hourly["total_count"].clip(lower=1)
    )
    hourly = hourly.sort_values(["station_id", "hour"]).reset_index(drop=True)
    return hourly

def compute_single_station(
    station_id: int,
    hourly: pd.DataFrame,
    all_df: pd.DataFrame,
) -> AnomalyResult:
    """
    hourly: 该基站的小时聚合表
    all_df: 原始 ping（用于连续失败检测）
    """
    if hourly.empty:
        return AnomalyResult(station_id=station_id, anomaly_score=0.0, alert_level="no data")

    hourly = hourly.copy()
    hourly["date"] = hourly["hour"].dt.date
    all_dates = sorted(hourly["date"].unique())
    # current 取最后一个完整日（最晚那天的前一天）：凌晨 2 点跑时最晚那天
    # 只有头 2 个小时，直接算它每天只剩 1~2 个小时打分，单小时噪音决定全天
    # 分数；改算前一天完整 24 小时。数据只有 1 天时退回最晚那天（随后的
    # 3 天门槛仍会判 Insufficient）。history 仍取 current 之前的日子，
    # 最晚那天未满的数据不进 history。
    latest_date = all_dates[-2] if len(all_dates) >= 2 else all_dates[-1]

    current = hourly[hourly["date"] == latest_date].copy()
    history = hourly[hourly["date"] < latest_date].copy()
    unique_hist_days = history["date"].nunique()

    def _cur_rtt():
        vals = current.loc[current["ok_count"] > 0, "rtt_mean"]
        return float(vals.mean()) if len(vals) else 0.0

    # 绝对时延兜底（先于历史门槛）：持续超阈值直接告警，
    # 历史不足/基线污染都不影响这条规则。
    high_rtt_hours = check_continuous_high_rtt(current)
    if high_rtt_hours >= ABS_RTT_CONSECUTIVE_HOURS:
        base_vals = history.loc[history["ok_count"] > 0, "rtt_mean"]
        return AnomalyResult(
            station_id=station_id,
            date=latest_date.strftime("%Y-%m-%d"),
            anomaly_score=100.0,
            alert_level=(
                f"rtt sustained above {ABS_RTT_THRESHOLD_MS:.0f}ms "
                f"for {high_rtt_hours} consecutive hours."
            ),
            rtt_mean=round(_cur_rtt(), 2),
            baseline_rtt=round(float(base_vals.median()), 2) if len(base_vals) else 0.0,
            max_change_ratio=100.0,
            data_points=int(current["total_count"].sum()),
            history_days=int(unique_hist_days),
        )

    # 历史不足 3 天
    if unique_hist_days < 3:
        return AnomalyResult(
            station_id=station_id,
            date=latest_date.strftime("%Y-%m-%d"),
            anomaly_score=0.0,
            alert_level="Insufficient data (less three days)",
            rtt_mean=round(_cur_rtt(), 2),
            data_points=int(current["total_count"].sum()),
            history_days=int(unique_hist_days),
        )

    # 连续 12 小时不通
    continuous_fail = check_continuous_fail(station_id, all_df, hours=12)
    if continuous_fail >= 12:
        return AnomalyResult(
            station_id=station_id,
            date=latest_date.strftime("%Y-%m-%d"),
            anomaly_score=100.0,
            alert_level="more than no service for 12 consecutive hours.",
            rtt_mean=0.0,
            baseline_rtt=0.0,
            max_change_ratio=100.0,
            data_points=int(current["total_count"].sum()),
            history_days=int(unique_hist_days),
            continuous_fail_hours=continuous_fail,
        )

    history["hod"] = history["hour"].dt.hour

    # 历史每小时典型样本数，用于过滤「不完整当前小时」
    hist_count_by_hod = (
        history.groupby("hod")["total_count"].median().to_dict()
        if not history.empty else {}
    )

    # 当天各钟点的丢包率（用于“持续丢包”判断：单次超时不算）
    cur_loss_by_hod = {int(r["hour"].hour): float(r["loss_rate"]) for _, r in current.iterrows()}

    AnomalyThreshold = 60.0
    WarningThreshold = 40.0
    ChangeThreshold = 0.30
    weights = {"rtt_mean": 0.30, "rtt_p95": 0.25, "loss_rate": 0.45}

    # RTT 绝对安全区：在此范围内大幅限制相对打分（按你的业务可调）
    RTT_SAFE_MEAN = 30.0   # ms
    RTT_SAFE_P95 = 50.0    # ms

    hour_scores = []

    for _, cur in current.iterrows():
        hod = int(cur["hour"].hour)
        hist = history[history["hod"] == hod]
        if len(hist) < 3:
            continue

        # 1) 跳过样本明显不足的当前小时（避免整天被半截小时拖垮）
        expected = hist_count_by_hod.get(hod, 0)
        if expected > 0 and cur["total_count"] < expected * 0.5:
            continue

        total_score = 0.0
        this_max_change = 0.0
        contribs = {}

        for feat in ("rtt_mean", "rtt_p95", "loss_rate"):
            # 失败小时没有真实时延：RTT 特征只用成功小时的历史；
            # 当前小时全失败、或成功历史不足 3 个样本时，RTT 特征不计分
            if feat != "loss_rate":
                hist_f = hist[hist["ok_count"] > 0]
                if len(hist_f) < 3 or int(cur["ok_count"]) == 0:
                    contribs[feat] = 0.0
                    continue
            else:
                hist_f = hist
            vals = hist_f[feat].astype(float).values
            cur_val = float(cur[feat])

            # 基线用中位数 + MAD 稳健标准差，不用均值/标准差：
            # 异常持续到第二天会混进历史，均值和 std 被一起拉爆，
            # z 分数失效、分数被压到告警线以下（25040300 实测）。
            # 中位数对少量异常样本不敏感，基线保持在正常水平。
            hist_mean = float(np.median(vals)) if len(vals) else 0.0
            if len(vals) >= 2:
                hist_std = float(np.median(np.abs(vals - hist_mean))) * 1.4826
            else:
                hist_std = 0.0
            hist_p95 = float(np.percentile(vals, 95)) if len(vals) else 0.0

            if feat == "loss_rate":
                hist_std = max(hist_std, 0.02)
                hist_p95_safe = max(hist_p95, 0.02)
                # 丢包只算恶化：当前丢包低于历史均值是恢复，不是异常
                if cur_val <= hist_mean:
                    contribs[feat] = 0.0
                    continue
                # 单次超时不算：每小时只有 1 次 ping 时丢包率非 0 即 1，
                # 只有相邻小时也有丢包才计分
                if cur_val > 0:
                    prev_loss = cur_loss_by_hod.get(hod - 1, 0.0)
                    next_loss = cur_loss_by_hod.get(hod + 1, 0.0)
                    if prev_loss <= 0 and next_loss <= 0:
                        contribs[feat] = 0.0
                        continue
                z = abs(cur_val - hist_mean) / hist_std
                percent_score = max(0.0, (cur_val - hist_p95_safe) / (hist_p95_safe + 1e-6))
                percent_score = min(percent_score, 3.0)
                score = min(100.0, z * 15 + percent_score * 40)
                if cur_val >= 0.20:
                    score = min(100.0, score + 40)
                elif cur_val >= 0.10:
                    score = min(100.0, score + 25)
                elif cur_val >= 0.05:
                    score = min(100.0, score + 10)
            else:
                # RTT：双向波动都计分（变好/变差都算跳变）
                hist_std = max(hist_std, hist_mean * 0.05 + 1e-6, 2.0)
                change = abs(cur_val - hist_mean) / (hist_mean + 1e-6)
                if feat == "rtt_mean":
                    this_max_change = change

                z = abs(cur_val - hist_mean) / hist_std
                percent_score = max(0.0, (cur_val - hist_p95) / (hist_p95 + 1e-6))
                # 变好时 cur 可能低于 hist_p95，percent_score 为 0，靠 change 补分
                percent_score = min(percent_score, 5.0)

                score = min(100.0, z * 15 + percent_score * 40)

                # ---- 大相对跳变加分（双向）----
                # 30% / 50% / 80% 三档，保证「大跳变」能进关注甚至重大
                # 变化率保底只在绝对变化够大时才触发：10ms 量级下几毫秒的抖动不触发
                if abs(cur_val - hist_mean) >= 10.0:
                    if change >= 0.80:
                        score = max(score, 75.0)
                    elif change >= 0.50:
                        score = max(score, 60.0)
                    elif change >= 0.30:
                        score = max(score, 45.0)

                # ---- 安全区：只限制「小波动」，不压制「大跳变」----
                # 绝对值仍很低且相对变化不大时，才封顶，避免正常抖动误报
                if feat == "rtt_mean" and cur_val < RTT_SAFE_MEAN and change < 0.30:
                    score = min(score, 40.0)
                if feat == "rtt_p95" and cur_val < RTT_SAFE_P95 and change < 0.30:
                    score = min(score, 40.0)

                # p95 相对 mean 过大 → 多为毛刺，降权（保留）
                if feat == "rtt_p95":
                    cur_mean = float(cur["rtt_mean"])
                    if cur_mean > 0 and cur_val > cur_mean * 2.5:
                        score *= 0.5

            contribs[feat] = round(min(100.0, score), 2)
            total_score += contribs[feat] * weights[feat]

        hour_score = min(100.0, round(total_score, 1))
        hour_scores.append({
            "score": hour_score,
            "max_change": this_max_change,
            "contribs": contribs,
            "hour": cur["hour"],
        })

    if not hour_scores:
        return AnomalyResult(
            station_id=station_id,
            date=latest_date.strftime("%Y-%m-%d"),
            anomaly_score=0.0,
            alert_level="Insufficient data (insufficient hourly history)",
            rtt_mean=round(_cur_rtt(), 2),
            data_points=int(current["total_count"].sum()),
            history_days=int(unique_hist_days),
            continuous_fail_hours=continuous_fail,
        )

    scores = [x["score"] for x in hour_scores]
    worst = max(hour_scores, key=lambda x: x["score"])
    # 4) 不全信最差 1 小时：与当天小时分数的 75 分位加权
    p75 = float(np.percentile(scores, 75))
    score = round(0.6 * worst["score"] + 0.4 * p75, 1)
    max_change = worst["max_change"]
    contribs = worst["contribs"]

    current_rtt = _cur_rtt()
    base_vals = history.loc[history["ok_count"] > 0, "rtt_mean"]
    baseline = float(base_vals.median()) if len(base_vals) else 0.0

    if max_change > ChangeThreshold and score >= AnomalyThreshold:
        alert = "重大突变"
    elif score >= WarningThreshold:
        alert = "关注"
    else:
        alert = "正常"

    return AnomalyResult(
        station_id=station_id,
        date=latest_date.strftime("%Y-%m-%d"),
        anomaly_score=score,
        alert_level=alert,
        rtt_mean=round(current_rtt, 2),
        baseline_rtt=round(baseline, 2),
        max_change_ratio=min(round(max_change * 100, 1), 1000.0),
        rtt_contrib=contribs.get("rtt_mean", 0),
        rtt_p95_contrib=contribs.get("rtt_p95", 0),
        loss_contrib=contribs.get("loss_rate", 0),
        data_points=int(current["total_count"].sum()),
        history_days=int(unique_hist_days),
        continuous_fail_hours=continuous_fail,
    )

def check_continuous_high_rtt(current: pd.DataFrame) -> int:
    """当天 rtt_mean 连续超过绝对阈值的最长小时数（缺小时/失败小时中断）。"""
    if current is None or current.empty:
        return 0
    best = run = 0
    prev_hour = None
    for _, row in current.sort_values("hour").iterrows():
        high = int(row["ok_count"]) > 0 and float(row["rtt_mean"]) >= ABS_RTT_THRESHOLD_MS
        contiguous = prev_hour is not None and (row["hour"] - prev_hour) == pd.Timedelta(hours=1)
        if high and (run == 0 or contiguous):
            run += 1
        elif high:
            run = 1
        else:
            run = 0
        prev_hour = row["hour"]
        best = max(best, run)
    return best

def check_continuous_fail(station_id: int, df: pd.DataFrame, hours: int = 12) -> int:
    """最近 N 小时是否全部失败，返回连续失败小时数"""
    if df is None or df.empty:
        return 0

    cutoff = datetime.now() - timedelta(hours=hours)
    sub = df[(df["station_id"] == station_id) & (df["timestamp"] >= cutoff)]
    if sub.empty:
        return 0

    sub = sub.copy()
    sub["hour"] = sub["timestamp"].dt.floor("h")
    # 每小时是否全失败
    hour_ok = sub.groupby("hour")["is_ok"].any()  # True=该小时至少一次成功
    # 从近到远
    for continuous, (h, any_ok) in enumerate(hour_ok.sort_index(ascending=False).items(), start=0):
        if any_ok:
            return continuous
        # 若一直全失败，循环结束时返回总数
    return len(hour_ok)

# ====================== 落盘 ======================
def save_anomaly_results(results: List[AnomalyResult]):
    log_dir = Path("/var/log/monitor_agent")
    log_dir.mkdir(parents=True, exist_ok=True)
    filename = log_dir / f"anomaly_{datetime.now().strftime('%Y%m%d')}.csv"

    try:
        rows = [{
            "station_id": r.station_id,
            "date": r.date,
            "anomaly_score": r.anomaly_score,
            "alert_level": r.alert_level,
            "rtt_mean": r.rtt_mean,
            "baseline_rtt": r.baseline_rtt,
            "max_change_ratio": r.max_change_ratio,
            "loss_contrib": r.loss_contrib,
            "continuous_fail_hours": r.continuous_fail_hours,
            "history_days": r.history_days,
        } for r in results]

        file_not_exists = not filename.exists()
        pd.DataFrame(rows).to_csv(filename, index=False, encoding="utf-8")
        if file_not_exists:
            shutil.chown(filename, user="fsgeeker", group="fsgeeker")
        log.info(f"检测结果已保存为 {filename}")

    except Exception as e:
        log.error(f"保存异常结果失败: {e}")

    # 清理 30 天前文件
    try:
        cutoff = datetime.now() - timedelta(days=30)
        for f in log_dir.glob("anomaly_*.csv"):
            try:
                file_date = datetime.strptime(f.stem.split("_")[1], "%Y%m%d")
                if file_date < cutoff:
                    f.unlink()
                    log.info(f"已删除过期文件: {f.name}")
            except Exception:
                continue
    except Exception as e:
        log.warning(f"清理历史 anomaly 文件失败: {e}")

# ====================== 日志解析 ======================
def fetch_last_n_days_data(days: int = 7) -> pd.DataFrame:
    start = datetime.now()
    cutoff = datetime.now() - timedelta(days=days)
    frames = []

    with CacheMutex:
        stations = list(BaseStationCache.items())

    for station_id, bs in stations:
        log_file = Path("/var/log/monitor_agent") / f"ping_{station_id}.log"
        part = parse_log_file(str(log_file), station_id, cutoff)
        if not part.empty:
            frames.append(part)

    if not frames:
        log.info(f"日志解析完成，共读取 0 条记录（最近 {days} 天），耗时 {datetime.now() - start}")
        return pd.DataFrame(columns=["station_id", "timestamp", "rtt", "is_ok"])

    df = pd.concat(frames, ignore_index=True)
    # 压缩内存
    df["station_id"] = df["station_id"].astype("int32")
    df["rtt"] = df["rtt"].astype("float32")
    df["is_ok"] = df["is_ok"].astype("bool")
    log.info(
        f"日志解析完成，共读取 {len(df)} 条记录（最近 {days} 天），耗时 {datetime.now() - start}"
    )
    return df

def parse_log_file(filename: str, station_id: int, cutoff: datetime) -> pd.DataFrame:
    path = Path(filename)
    if not path.exists():
        return pd.DataFrame(columns=["station_id", "timestamp", "rtt", "is_ok"])

    # status 后允许 OK/FAIL；rtt 允许数字或 - (timeout/...)
    pattern = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*\|\s*seq=\d+\s*\|\s*(\w+)\s*\|\s*rtt=(.+)$"
    )
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                m = pattern.search(line)
                if not m:
                    continue
                ts_str, status, rtt_raw = m.groups()
                try:
                    ts = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
                if ts < cutoff:
                    continue

                status_u = status.strip().upper()
                is_ok = status_u == "OK"

                # 解析 rtt：数字则取值，否则 0
                rtt_raw = rtt_raw.strip()
                m_rtt = re.match(r"([\d.]+)", rtt_raw)
                if m_rtt and is_ok:
                    rtt = float(m_rtt.group(1))
                else:
                    rtt = 0.0
                    is_ok = False  # 无有效 rtt 一律当失败

                rows.append((station_id, ts, rtt, is_ok))
    except Exception as e:
        log.warning(f"解析日志文件失败 {filename}: {e}")
        return pd.DataFrame(columns=["station_id", "timestamp", "rtt", "is_ok"])

    if not rows:
        return pd.DataFrame(columns=["station_id", "timestamp", "rtt", "is_ok"])
    return pd.DataFrame(rows, columns=["station_id", "timestamp", "rtt", "is_ok"])

def get_station_ip(station_id) -> str:
    if station_id is None:
        return ""
    try:
        sid = int(station_id)
    except (TypeError, ValueError):
        return ""

    with CacheMutex:
        data = BaseStationCache.get(sid)
        if not data:
            return ""
        return (data.get("ip") or "").strip()