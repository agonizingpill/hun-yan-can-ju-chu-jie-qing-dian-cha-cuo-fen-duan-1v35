from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select

from core.audit import record
from core.db import transaction
from domain.evidence_tables import counts, daily_reports, issues
from domain.labels import IssueState, Segment

# 北京时间（UTC+8），缺件箱按签入时刻落在哪一天归日
BEIJING = timezone(timedelta(hours=8))
# 三段缺件责任段（balanced 表示数量平衡，不参与缺件漏判）
LOSS_SEGMENTS = (Segment.OUTBOUND, Segment.TABLE, Segment.COLLECTION)
THRESHOLD = 0.2


def beijing_day(value: datetime) -> date:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BEIJING).date()


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _day_bounds_utc(day: date):
    """北京时间某天 [00:00, 次日 00:00) 对应的 UTC naive 边界（signed_at 以 UTC 落库）。"""
    day_start = datetime(day.year, day.month, day.day, tzinfo=BEIJING)
    day_end = day_start + timedelta(days=1)
    return (day_start.astimezone(timezone.utc).replace(tzinfo=None),
            day_end.astimezone(timezone.utc).replace(tzinfo=None))


def _bounds(day: date, conn):
    """按有样本的分法计算该签入日三段漏判率上下限。

    样本数 N：当天签入的清点单（即当天有读数的箱）。
    缺件：当天签入产生的 count_loss 差错，结案与否都算回签入日。
    没结案（open/assigned）的箱可归任一段——assigned 仍可更正，段并未锁定：
      下限只计已结案、责任段已锁定到该段的缺件；
      上限把全部未结案缺件都摊给该段（已结案归该段的仍在其中）。
    N 为 0 时算不出比例，上下限留空。
    """
    start_utc, end_utc = _day_bounds_utc(day)
    frames = [dict(row) for row in conn.execute(
        select(counts).where(counts.c.signed_at >= start_utc,
                             counts.c.signed_at < end_utc)).mappings()]
    sample_size = len(frames)
    frame_codes = {frame['code'] for frame in frames}
    day_issues = [dict(row) for row in conn.execute(
        select(issues).where(issues.c.category == 'count_loss',
                             issues.c.frame_code.in_(frame_codes) if frame_codes
                             else False)).mappings()] if frame_codes else []
    open_loss = [item for item in day_issues if item['state'] != IssueState.RESOLVED]
    segments = {}
    for segment in LOSS_SEGMENTS:
        # 只有已结案缺件的责任段才算锁定；assigned 未结案，更正前不计入下限
        fixed = [item for item in day_issues
                 if item['state'] == IssueState.RESOLVED
                 and item['responsible_segment'] == segment]
        if sample_size == 0:
            lower = upper = None
            level = 'blank'
        else:
            lower = len(fixed) / sample_size
            upper = (len(fixed) + len(open_loss)) / sample_size
            # 下限过两成才确认；上限过两成先预警
            level = 'confirmed' if lower > THRESHOLD else \
                ('warning' if upper > THRESHOLD else 'normal')
        segments[segment] = {
            'segment': str(segment),
            'attributed_loss': len(fixed),
            'open_loss': len(open_loss),
            'lower': lower,
            'upper': upper,
            'level': level,
        }
    return {'report_date': day.isoformat(), 'sample_size': sample_size,
            'loss_total': len(day_issues), 'open_loss': len(open_loss),
            'segments': segments}


def _status(snapshot):
    """三段取同一刻数后的整体状态：任一确认即确认，任一预警即预警。"""
    levels = {line['level'] for line in snapshot['segments'].values()}
    if 'confirmed' in levels:
        return 'confirmed'
    if 'warning' in levels:
        return 'warning'
    if snapshot['sample_size'] == 0:
        return 'blank'
    return 'normal'


def live_warnings():
    """实时漏判预警：归责更正后按原签入日即时重算。"""
    with transaction() as conn:
        days = _days_with_data(conn)
        signed = {row['report_date']: dict(row) for row in
                  conn.execute(select(daily_reports)).mappings()}
        snapshots = [(day, _bounds(day, conn)) for day in days]
    result = []
    for day, snapshot in snapshots:
        snapshot['status'] = _status(snapshot)
        report = signed.get(day)
        snapshot['signed'] = bool(report)
        if report:
            snapshot['signed_snapshot'] = report['snapshot']
            snapshot['signed_by'] = report['signed_by']
            snapshot['signed_at'] = _as_utc(report['signed_at']).astimezone(BEIJING).isoformat()
        result.append(snapshot)
    return result


def _days_with_data(conn):
    days = set()
    for value in conn.execute(select(counts.c.signed_at)).scalars():
        days.add(beijing_day(value))
    for value in conn.execute(select(daily_reports.c.report_date)).scalars():
        days.add(value if isinstance(value, date) else date.fromisoformat(str(value)))
    return sorted(days, reverse=True)


def sign_report(day_text, user):
    """复核员签日报：单事务内三段取同一刻的数；已签日保留原数不可覆盖。"""
    try:
        day = date.fromisoformat(day_text)
    except ValueError:
        raise HTTPException(422, '日报日期格式应为 YYYY-MM-DD')
    with transaction() as conn:
        existing = conn.execute(
            select(daily_reports).where(daily_reports.c.report_date == day)
            .with_for_update()).mappings().first()
        if existing is not None:
            raise HTTPException(409, f'{day.isoformat()} 日报已签，原数冻结不可重签')
        start_utc, end_utc = _day_bounds_utc(day)
        # 先锁定当天清点单及其差错行：并发的结案/归责提交会阻塞到本快照提交，
        # 保证三段取的是同一刻的数（SQLite 下行锁为空操作，不影响本地测试）
        locked_frames = conn.execute(
            select(counts.c.code).where(counts.c.signed_at >= start_utc,
                                        counts.c.signed_at < end_utc)
            .with_for_update()).scalars().all()
        if locked_frames:
            conn.execute(select(issues.c.code)
                         .where(issues.c.frame_code.in_(locked_frames)).with_for_update()).all()
        snapshot = _bounds(day, conn)
        if snapshot['sample_size'] == 0:
            raise HTTPException(409, f'{day.isoformat()} 没有清点签入样本，漏判率算不出，暂不能签日报')
        snapshot['status'] = _status(snapshot)
        now = datetime.now(timezone.utc)
        conn.execute(daily_reports.insert().values(
            report_date=day, snapshot=snapshot,
            signed_by=user['sub'], signed_at=now))
        record(conn, user, f'daily-report:{day.isoformat()}:{snapshot["status"]}')
        snapshot['signed'] = True
        snapshot['signed_by'] = user['sub']
        snapshot['signed_at'] = now.astimezone(BEIJING).isoformat()
        return snapshot
