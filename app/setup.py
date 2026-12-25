"""Interactive first-run setup for the two independent data directories."""
import json
import os
import secrets
import shlex
from pathlib import Path

from app.clone import config as clone_config
from app.clone.visitors import FACTS_HINT
from app.config import DEFAULT_DATA_DIR, load_settings
from app.memory.data_repository import init_data_repository, update_card
from app.memory.store import MemoryStore
from app.persona.registry import card_file
from app.web.auth import read_secret

ROOT = Path(__file__).resolve().parents[1]
CARDS = ROOT / "examples/cards"


def _config(clone: bool) -> str:
    name = input("怎么称呼你？[小舟] ").strip() or "小舟"
    sample = ROOT / ("app/clone/config.clone.example.yaml" if clone else "config.example.yaml")
    text = sample.read_text(encoding="utf-8")
    if clone:
        text = text.replace("visitors:\n  enabled: false", "visitors:\n  enabled: true")
    return text.replace('  name: "小舟"', f"  name: {json.dumps(name, ensure_ascii=False)}", 1)


def _credentials(clone: bool) -> str:
    key = "DEEPSEEK_CLONE_API_KEY" if clone else "DEEPSEEK_INNER_API_KEY"
    deepseek = read_secret("DeepSeek API key（留空使用假回复）：").strip()
    keys = {key: deepseek}
    if not clone:
        keys["SILICONFLOW_API_KEY"] = read_secret("硅基流动 API key（可留空，聊天照常，长期记忆不会自动整理）：").strip()
    keys.update(
        PA_LIVE_LLM="1" if deepseek else "0",
        WEB_PASSWORD_HASH="",
        WEB_SESSION_SECRET=secrets.token_hex(32),
    )
    if not deepseek:
        print(f"服务将使用假回复。要启用真实模型，请在数据目录的 .env 填写 {key} 并设置 PA_LIVE_LLM=1。")
    return "".join(f"{key}={value}\n" for key, value in keys.items())


def _exists(path: Path) -> bool:
    if path.exists():
        print(f"已存在，保留 {path}")
        return True
    return False


def _create(path: Path, content: str) -> None:
    with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        file.write(content)
    print(f"已创建 {path}")


def _inner_files(root: Path) -> None:
    settings = load_settings(root)
    existing = _exists(root / ".git")
    repository = init_data_repository(root)
    if not existing:
        print(f"已创建 {repository}")
    if not _exists(root / "db/memory.sqlite"):
        print(f"已创建 {MemoryStore(root, settings.embedding).path}")
    card = root / card_file("wangshu")
    if not _exists(card):
        update_card(root, CARDS / "wangshu.json", "wangshu")
        print(f"已导入 {card}")


def _clone_files(root: Path) -> None:
    card = clone_config.local_path(root, Path("persona/clone_card.json"))
    if not _exists(card):
        _create(card, (CARDS / "twin.json").read_text(encoding="utf-8"))
    facts = clone_config.local_path(root, Path("public/facts.md"))
    if not _exists(facts):
        facts.parent.mkdir(mode=0o700, exist_ok=True)
        _create(facts, FACTS_HINT)


def setup_data(directory: Path | None, *, clone: bool) -> None:
    default = clone_config.DEFAULT_DATA_DIR if clone else DEFAULT_DATA_DIR
    root = (directory or default).resolve()
    if clone:
        clone_config.prepare_directory(root)
    else:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        (root / "archive/raw").mkdir(parents=True, exist_ok=True)
    config, env = root / "config.yaml", root / ".env"
    if not _exists(config):
        _create(config, _config(clone))
    if not _exists(env):
        _create(env, _credentials(clone))
    if clone:
        _clone_files(root)
    else:
        _inner_files(root)

    if os.environ.get("PA_WEB_PORT"):
        command = "docker compose --profile clone up -d" if clone else "docker compose up -d"
        port = os.environ["PA_WEB_PORT"]
    else:
        command = "uv run python -m app " + ("clone " if clone else "") + "serve"
        if directory is not None:
            command += f" --data-dir {shlex.quote(str(directory))}"
        port = 8080
        if clone:
            print("分身提供 API。请同时启动对内服务并配置同源代理，见 docs/self-hosting.md。")
    print(f"启动命令  {command}")
    print(f"打开  http://127.0.0.1:{port}/#/{'clone' if clone else 'chat'}")
    print("默认不设密码，只能在本机打开。要从其他设备或公网访问，先设置密码，见 docs/self-hosting.md。")
