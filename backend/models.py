from datetime import datetime, timezone
from typing import List, Optional
from sqlmodel import SQLModel, Field, Column, JSON

CITY_COORDS = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}

class User(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(unique=True, index=True)
    password_hash: str
    token: str = Field(unique=True, index=True)
    city: str = "Bengaluru"
    address: str = "12 MG Road, Bengaluru"
    lat: float = 12.9716
    lng: float = 77.5946
    diet: str = "veg"  # veg | jain | eggetarian | nonveg
    allergens: List[str] = Field(default_factory=list, sa_column=Column(JSON))
    budget: int = 500

class Restaurant(SQLModel, table=True):
    id: str = Field(primary_key=True)  # R001..R120
    name: str = Field(index=True)
    city: str = Field(index=True)
    cuisine: str = Field(index=True)
    description: str
    lat: float
    lng: float
    rating: float
    open_hours: str
    is_open: bool
    price_band: int

class Dish(SQLModel, table=True):
    id: str = Field(primary_key=True)  # D0001..D3000
    restaurant_id: str = Field(foreign_key="restaurant.id", index=True)
    name: str = Field(index=True)
    veg_type: str  # veg | egg | nonveg
    jain_friendly: bool
    spice_level: int
    allergens: List[str] = Field(default_factory=list, sa_column=Column(JSON))
    price: int
    prep_minutes: int
    rating: float

class CartItem(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    restaurant_id: str = Field(foreign_key="restaurant.id")
    dish_id: str = Field(foreign_key="dish.id")
    quantity: int = 1

class CartSwitchRequest(SQLModel, table=True):
    id: str = Field(primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    target_dish_id: str = Field(foreign_key="dish.id")
    quantity: int
    original_cart_hash: str
    used: bool = False
    expires_at: datetime

class OrderPreview(SQLModel, table=True):
    confirmation_id: str = Field(primary_key=True)
    signature: str = ""
    user_id: int = Field(foreign_key="user.id", index=True)
    restaurant_id: str
    cart_hash: str
    total_amount: int
    eta_minutes: int
    requires_high_value_ack: bool = False
    used: bool = False
    expires_at: datetime

class Order(SQLModel, table=True):
    id: str = Field(primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    restaurant_id: str
    items_snapshot: List[dict] = Field(default_factory=list, sa_column=Column(JSON))
    total_amount: int
    delivery_address: str
    eta_minutes: int
    status: str = "PLACED"  # PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED | CANCELLED
    created_at: datetime = Field( default_factory=lambda: datetime.now(timezone.utc))