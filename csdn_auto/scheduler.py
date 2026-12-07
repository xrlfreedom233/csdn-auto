from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Settings
from .service import PublishingService, save_preview, write_result

logger = logging.getLogger(__name__)
STATE_PATH = Path(".state/scheduler.json")


def _last_success(path: Path = STATE_PATH) -> datetime | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("last_success_at")
        return datetime.fromisoformat(value) if value else None
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _mark_success(value: datetime, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"last_success_at": value.isoformat()}, ensure_ascii=False),
        encoding="utf-8",
    )


def parse_daily_time(value: str) -> tuple[int, int]:
    """解析 HH:MM，兼容 8:00 / 08:00 两种写法。"""
    raw = (value or "").strip()
    parts = raw.split(":")
    if len(parts) != 2:
        raise ValueError(f"SCHEDULE_DAILY_TIME 必须是 HH:MM 格式，当前为：{raw!r}")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"SCHEDULE_DAILY_TIME 必须是 HH:MM 格式，当前为：{raw!r}") from exc
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(f"SCHEDULE_DAILY_TIME 超出范围：{raw!r}")
    return hour, minute


def next_slot(now: datetime, daily_time: str) -> datetime:
    hour, minute = parse_daily_time(daily_time)
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot <= now:
        slot += timedelta(days=1)
    return slot


def _is_due(
    now: datetime,
    last_success: datetime | None,
    daily_time: str = "08:00",
) -> bool:
    """每天固定时间点发一篇：到点且今天还没发过才算到期。"""
    slot = now.replace(
        hour=parse_daily_time(daily_time)[0],
        minute=parse_daily_time(daily_time)[1],
        second=0,
        microsecond=0,
    )
    if now < slot:
        return False
    if last_success is None:
        return True
    if last_success.tzinfo is None and now.tzinfo is not None:
        last_success = last_success.replace(tzinfo=now.tzinfo)
    return last_success < slot


def run_scheduler(settings: Settings) -> None:
    timezone = ZoneInfo(settings.schedule_timezone)
    daily_time = settings.schedule_daily_time
    parse_daily_time(daily_time)
    service = PublishingService(settings)
    logger.info(
        "定时器已启动：每天 %s（%s）发布一篇，当前时间 %s",
        daily_time,
        timezone,
        datetime.now(timezone).isoformat(timespec="seconds"),
    )

    while True:
        now = datetime.now(timezone)
        last_success = _last_success()
        if _is_due(now, last_success, daily_time):
            try:
                article, result = service.run_once()
                if result is None:
                    raise RuntimeError("发布结果为空")
                write_result(result)
                published_at = datetime.now(timezone)
                _mark_success(published_at)
                try:
                    save_preview(article)
                except OSError as exc:
                    logger.warning("发布成功但本地预览保存失败：%s", exc)
                logger.info("发布成功：%s %s", result.title, result.url)
                logger.info("下次发布时间：%s", next_slot(published_at, daily_time))
            except Exception:
                logger.exception("本次定时发布失败，5 分钟后重试")
                time.sleep(300)
                continue
        time.sleep(30)
