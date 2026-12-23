import json
from pathlib import Path
from sqlmodel import Session, select
from models import Restaurant, Dish

def seed_database(session: Session, data_dir: str = "./twiggy_genie_v1"):
    if session.exec(select(Restaurant)).first():
        return

    base = Path(data_dir)
    restaurants = json.loads((base / "restaurants.json").read_text(encoding="utf-8"))
    for r in restaurants:
        session.add(Restaurant(**r))

    dishes = json.loads((base / "dishes.json").read_text(encoding="utf-8"))
    for d in dishes:
        session.add(Dish(**d))

    session.commit()
    print(f"Seeded {len(restaurants)} restaurants and {len(dishes)} dishes.")
