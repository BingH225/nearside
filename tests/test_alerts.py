import json
import smtplib
import ssl
import sys
from dataclasses import replace

import pytest
import yaml

from app import __main__ as cli
from app.alerts.service import AlertKind, create_alert_service
from app.alerts.smtp import SMTPMailer
from app.config import AlertSettings, load_settings


@pytest.fixture
def smtp_settings(settings):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    document["alerts"]["smtp"].update(
        host="smtp.example.test", sender="sender@example.test",
        recipients=["first@example.test", "second@example.test"],
    )
    path.write_text(yaml.safe_dump(document))
    return load_settings(settings.data_dir)


@pytest.mark.parametrize("smtp", [None, {"host": None, "sender": None, "recipients": None}])
def test_alert_defaults_without_smtp(settings, monkeypatch, caplog, smtp):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    document.pop("alerts")
    if smtp is not None:
        document["alerts"] = {"smtp": smtp}
    path.write_text(yaml.safe_dump(document))
    settings = load_settings(settings.data_dir)
    assert settings.alerts == AlertSettings()
    monkeypatch.setenv("SMTP_PASSWORD", "fixture-env")
    with caplog.at_level("INFO"):
        assert create_alert_service(settings) is None
    assert caplog.text.count("邮件告警未启用") == 1
    assert not (settings.data_dir / "alerts.log").exists()


def test_smtp_password_uses_only_data_file(smtp_settings, monkeypatch, caplog):
    monkeypatch.setenv("SMTP_PASSWORD", "fixture-env")
    with caplog.at_level("INFO"):
        assert create_alert_service(smtp_settings) is None
    assert "数据目录 .env 缺少 SMTP_PASSWORD" in caplog.text
    (smtp_settings.data_dir / ".env").write_text("SMTP_PASSWORD=fixture-file\n")
    alerts = create_alert_service(smtp_settings)
    assert alerts.mailer.password == "fixture-file"
    assert "fixture-file" not in caplog.text
    assert "fixture-file" not in repr(alerts.mailer)


@pytest.mark.parametrize(("encryption", "port"), [("ssl", 465), ("starttls", 587)])
def test_smtp_uses_tls_before_authentication(smtp_settings, monkeypatch, encryption, port):
    calls = []

    class Client:
        def __init__(self, kind, host, actual_port, *, timeout, context=None):
            calls.append(kind)
            assert host == "smtp.example.test"
            assert actual_port == port
            assert timeout > 0
            if kind == "ssl":
                assert context.verify_mode == ssl.CERT_REQUIRED
                assert context.check_hostname
            else:
                assert context is None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def starttls(self, *, context):
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert context.check_hostname
            calls.append("starttls")

        def login(self, username, password):
            assert (username, password) == ("sender@example.test", "fixture-password")
            calls.append("login")

        def send_message(self, message):
            assert message["To"] == "first@example.test, second@example.test"
            assert message["From"] == "sender@example.test"
            assert message["Subject"] == "测试"
            assert message.get_content() == "正文\n"
            calls.append("send")
            return {}

    def connect_ssl(*args, **kwargs):
        return Client("ssl", *args, **kwargs)

    def connect_plain(*args, **kwargs):
        return Client("plain", *args, **kwargs)

    monkeypatch.setattr(smtplib, "SMTP_SSL", connect_ssl)
    monkeypatch.setattr(smtplib, "SMTP", connect_plain)
    config = replace(smtp_settings.alerts.smtp, encryption=encryption, port=None)
    SMTPMailer(config, "fixture-password").send("测试", "正文")
    expected_connection = ["ssl"] if encryption == "ssl" else ["plain", "starttls"]
    assert calls == [*expected_connection, "login", "send"]


@pytest.mark.parametrize("fail", [False, True], ids=["delivered", "failed"])
def test_alert_test_cli_uses_no_persona(smtp_settings, monkeypatch, capsys, fail):
    (smtp_settings.data_dir / ".env").write_text("SMTP_PASSWORD=fixture-file\n")
    assert not smtp_settings.card.exists()
    messages = []

    def send(self, subject, body):
        messages.append((subject, body))
        if fail:
            raise smtplib.SMTPServerDisconnected("fixture-private-error")

    monkeypatch.setattr(SMTPMailer, "send", send)
    monkeypatch.setattr(sys, "argv", ["app", "alert-test", "--data-dir", str(smtp_settings.data_dir)])
    if fail:
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        assert "测试邮件发送失败" in capsys.readouterr().err
    else:
        cli.main()
        assert "SMTP 已接受测试邮件" in capsys.readouterr().out
    assert len(messages) == 1
    subject, body = messages[0]
    assert subject.endswith("邮件告警测试")
    assert [line.split("：", 1)[0] for line in body.splitlines()] == ["事件类型", "时间", "持续时长", "处理建议"]
    assert "fixture-file" not in body
    records = [json.loads(line) for line in (smtp_settings.data_dir / "alerts.log").read_text().splitlines()]
    assert [item["status"] for item in records] == (["test", "smtp_failed"] if fail else ["test"])


async def test_reminders_and_recovery_for_an_ongoing_incident(running_alerts):
    async with running_alerts(reminder_hours=0.00005) as (alerts, messages):
        kind = AlertKind.QQ_OFFLINE
        alerts.observe(kind, failed=True)
        first = await messages.get()
        alerts.observe(kind, failed=True)
        assert messages.empty()
        reminder = await messages.get()
        assert reminder[0] == first[0]
        alerts.observe(kind, failed=False)
        assert (await messages.get())[0].endswith("已恢复")
        alerts.observe(kind, failed=False)
        assert messages.empty()


async def test_alert_cooldown_and_recovery_survive_restart(running_alerts):
    kind = AlertKind.QQ_OFFLINE
    async with running_alerts() as (alerts, messages):
        alerts.observe(kind, failed=True)
        assert (await messages.get())[0].endswith("QQ 离线")
    async with running_alerts() as (alerts, messages):
        alerts.observe(kind, failed=True)
        alerts.observe(kind, failed=False)
        assert (await messages.get())[0].endswith("QQ 离线已恢复")
    assert [json.loads(line)["status"] for line in alerts.path.read_text().splitlines()] == ["alert", "recovery"]
