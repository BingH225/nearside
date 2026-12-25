from dataclasses import dataclass, fields
from sys import float_info


@dataclass(frozen=True)
class MergeWindowSettings:
    enabled: bool = True
    quiet_gap_seconds: float = 30
    quiet_wait_seconds: float = 12.0
    active_wait_seconds: float = 12.0
    continue_wait_seconds: float = 12.0
    max_wait_seconds: float = 30.0

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("web.merge_window.enabled 必须是布尔值")
        for item in fields(self):
            if item.name == "enabled":
                continue
            value = getattr(self, item.name)
            if type(value) not in (int, float) or not 0 < value <= float_info.max:
                raise ValueError(f"web.merge_window.{item.name} 必须是有限的正数")
        if self.max_wait_seconds < max(self.quiet_wait_seconds, self.active_wait_seconds, self.continue_wait_seconds):
            raise ValueError("web.merge_window.max_wait_seconds 必须不小于各项等待时间")


@dataclass(frozen=True)
class WebSettings:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8080
    secure_cookie: bool = True
    merge_window: MergeWindowSettings = MergeWindowSettings()
    async_replies: bool = False

    def __post_init__(self) -> None:
        for name in ("enabled", "secure_cookie", "async_replies"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"web.{name} 必须是布尔值")
        if not isinstance(self.host, str) or not self.host.strip():
            raise ValueError("web.host 必须是非空字符串")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("web.port 必须是有效端口")
        window = self.merge_window
        if isinstance(window, dict):
            # Configurations from the previous release may still contain these fields.
            legacy_fields = {"composing_grace_seconds", "composing_max_wait_seconds"}
            window = {key: value for key, value in window.items() if key not in legacy_fields}
            if window.keys() - {item.name for item in fields(MergeWindowSettings)}:
                raise ValueError("web.merge_window 必须使用已知的配置项")
            object.__setattr__(self, "merge_window", MergeWindowSettings(**window))
        elif not isinstance(window, MergeWindowSettings):
            raise ValueError("web.merge_window 必须是配置对象")
