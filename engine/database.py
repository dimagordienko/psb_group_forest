import hashlib
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]


def schema_for(folder):
    return (
        "msp_" + hashlib.sha256(str(folder.resolve()).lower().encode()).hexdigest()[:20]
    )


def config(folder):
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["folder"] = folder
    return cfg


def upgrade(folder):
    command.upgrade(config(folder), "head")
