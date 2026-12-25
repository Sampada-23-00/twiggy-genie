"""Create tables and load the Twiggy dataset. Idempotent: `python -m twiggy.seed`."""
from __future__ import annotations

import json

from sqlalchemy import func, select

from twiggy.config import get_settings
from twiggy.db import Base, engine, session_scope
from twiggy.models import Dish, Restaurant


def init_db() -> None:
    Base.metadata.create_all(engine)
    with session_scope() as db:
        if db.scalar(select(func.count()).select_from(Restaurant)):
            return
        data = get_settings().data_dir
        restaurants = json.loads((data / "restaurants.json").read_text(encoding="utf-8"))
        dishes = json.loads((data / "dishes.json").read_text(encoding="utf-8"))
        db.add_all(Restaurant(**r) for r in restaurants)
        db.flush()
        db.add_all(Dish(**d) for d in dishes)


if __name__ == "__main__":
    init_db()
    with session_scope() as db:
        print(
            "restaurants:", db.scalar(select(func.count()).select_from(Restaurant)),
            "dishes:", db.scalar(select(func.count()).select_from(Dish)),
        )
