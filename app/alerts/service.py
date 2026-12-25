import asyncio
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from time import time

from app.alerts.smtp import SMTPMailer
from app.config import Settings, load_file_environment

logger = logging.getLogger(__name__)


class AlertKind(StrEnum):
    QQ_OFFLINE = "qq_offline"
    WEBSOCKET_DOWN = "websocket_down"
    PRIVATE_SEND_FAILED = "private_send_failed"
    EXTRACTION_FAILED = "extraction_failed"


EVENTS = {
    AlertKind.QQ_OFFLINE: ("QQ 离线", "检查 OneBot 服务的登录状态，按提示重新扫码或登录。"),
    AlertKind.WEBSOCKET_DOWN: ("OneBot WebSocket 断开", "检查 OneBot 服务、WebSocket 配置和登录状态。"),
    AlertKind.PRIVATE_SEND_FAILED: ("QQ 私聊发送失败（疑似假在线）", "检查 OneBot 服务，重新登录后确认私聊可发送。"),
    AlertKind.EXTRACTION_FAILED: ("批量抽取连续失败", "查看 app 日志，检查模型、嵌入服务和记忆库状态。"),
}


@dataclass
class Incident:
    started_at: float
    last_notice_at: float | None = None
    timer: asyncio.TimerHandle | None = None


@dataclass(frozen=True)
class Notification:
    kind: AlertKind | None
    status: str
    at: float
    duration: float


class AlertService:
    def __init__(self, settings: Settings, mailer: SMTPMailer) -> None:
        config = settings.alerts
        self.status_poll_seconds = config.status_poll_minutes * 60
        self.reminder_seconds = config.reminder_hours * 3600
        self.thresholds = {AlertKind.EXTRACTION_FAILED: config.extraction_failure_hours * 3600}
        if settings.onebot_enabled:
            self.thresholds.update({
                AlertKind.QQ_OFFLINE: 0,
                AlertKind.WEBSOCKET_DOWN: config.websocket_down_minutes * 60,
                AlertKind.PRIVATE_SEND_FAILED: 0,
            })
        self.timezone = settings.archive_timezone
        self.path = settings.data_dir / "alerts.log"
        self.mailer = mailer
        self.notifications: asyncio.Queue[Notification] = asyncio.Queue()
        self.incidents = self._restore_incidents()

    def observe(self, kind: AlertKind, *, failed: bool) -> None:
        if kind not in self.thresholds:
            return
        now = time()
        if failed:
            incident = self.incidents.setdefault(kind, Incident(now))
            if incident.timer is None:
                if incident.last_notice_at is None:
                    delay = self.thresholds[kind]
                else:
                    delay = max(0, self.reminder_seconds - (now - incident.last_notice_at))
                if delay > 0:
                    self._schedule(kind, incident, delay)
                else:
                    self._notify(kind, incident)
            return

        incident = self.incidents.pop(kind, None)
        if incident is not None:
            if incident.timer is not None:
                incident.timer.cancel()
            if incident.last_notice_at is not None:
                self.notifications.put_nowait(
                    Notification(kind, "recovery", now, max(0, now - incident.started_at))
                )

    def _schedule(self, kind: AlertKind, incident: Incident, delay: float) -> None:
        incident.timer = asyncio.get_running_loop().call_later(delay, self._notify, kind, incident)

    def _notify(self, kind: AlertKind, incident: Incident) -> None:
        now = time()
        self.notifications.put_nowait(Notification(kind, "alert", now, max(0, now - incident.started_at)))
        incident.last_notice_at = now
        self._schedule(kind, incident, self.reminder_seconds)

    async def run(self) -> None:
        try:
            while True:
                notification = await self.notifications.get()
                await asyncio.to_thread(self._deliver, notification)
        finally:
            for incident in self.incidents.values():
                if incident.timer is not None:
                    incident.timer.cancel()

    async def send_test(self) -> bool:
        return await asyncio.to_thread(self._deliver, Notification(None, "test", time(), 0))

    def _deliver(self, notification: Notification) -> bool:
        label, advice = ("邮件告警测试", "确认收件箱已收到测试邮件。")
        if notification.kind is not None:
            label, advice = EVENTS[notification.kind]
        if notification.status == "recovery":
            label += "已恢复"
            advice = "查看告警日志里的持续时长。"
        at = datetime.fromtimestamp(notification.at, self.timezone).isoformat()
        duration = timedelta(seconds=int(notification.duration))
        body = f"事件类型：{label}\n时间：{at}\n持续时长：{duration}\n处理建议：{advice}"
        self._append_log(notification, at, notification.status)
        try:
            self.mailer.send(f"[对内 bot] {label}", body)
        except Exception as exc:
            logger.warning("告警邮件发送失败（%s）", type(exc).__name__)
            self._append_log(notification, at, "smtp_failed")
            return False
        return True

    def _append_log(self, notification: Notification, at: str, status: str) -> None:
        event = notification.kind or "test"
        try:
            with self.path.open("a", encoding="utf-8") as file:
                file.write(json.dumps({
                    "event": event, "status": status, "time": at, "duration_seconds": notification.duration,
                }) + "\n")
        except OSError as exc:
            logger.warning("告警日志写入失败（%s）", type(exc).__name__)

    def _restore_incidents(self) -> dict[AlertKind, Incident]:
        # Reuse the alert log to preserve reminder limits across process restarts.
        incidents: dict[AlertKind, Incident] = {}
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as file:
                for line in file:
                    try:
                        record = json.loads(line)
                        kind = AlertKind(record["event"])
                        if kind not in self.thresholds:
                            continue
                        if record["status"] == "recovery":
                            incidents.pop(kind, None)
                        elif record["status"] == "alert":
                            at = datetime.fromisoformat(record["time"]).timestamp()
                            duration = record["duration_seconds"]
                            if math.isfinite(duration) and duration >= 0:
                                incidents[kind] = Incident(at - duration, at)
                    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                        continue
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("告警日志读取失败（%s）", type(exc).__name__)
        return incidents


def create_alert_service(settings: Settings) -> AlertService | None:
    smtp = settings.alerts.smtp
    if not (smtp.host and smtp.sender and smtp.recipients):
        logger.info("邮件告警未启用，缺少 SMTP 服务器、发件账号或收件人")
        return None
    try:
        password = load_file_environment(settings.data_dir, "SMTP_PASSWORD").get("SMTP_PASSWORD")
    except (OSError, UnicodeError) as exc:
        logger.warning("邮件告警未启用，无法读取 SMTP 配置（%s）", type(exc).__name__)
        return None
    if not password:
        logger.info("邮件告警未启用，数据目录 .env 缺少 SMTP_PASSWORD")
        return None
    logger.info("已启用 SMTP 邮件告警")
    return AlertService(settings, SMTPMailer(smtp, password))
