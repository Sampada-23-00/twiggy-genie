"""Distance and delivery-ETA model.

ETA (minutes) = prep_minutes + pickup buffer + travel, where travel is the haversine distance
scaled by a road-winding factor and divided by the rider speed.
"""
from __future__ import annotations

import math

from twiggy.config import get_settings

CITY_CENTERS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}
CITY_ALIASES = {
    "bangalore": "Bengaluru", "bengaluru": "Bengaluru", "blr": "Bengaluru",
    "mumbai": "Mumbai", "bombay": "Mumbai",
    "delhi": "Delhi", "new delhi": "Delhi",
    "hyderabad": "Hyderabad", "hyd": "Hyderabad",
    "chennai": "Chennai", "madras": "Chennai",
    "pune": "Pune",
}
ROAD_FACTOR = 1.3


def normalize_city(city: str | None) -> str | None:
    if not city:
        return None
    return CITY_ALIASES.get(city.strip().lower(), city.strip().title())


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def travel_minutes(distance_km: float) -> int:
    s = get_settings()
    return s.pickup_buffer_minutes + math.ceil(distance_km * ROAD_FACTOR / s.rider_speed_kmph * 60)


def user_location(user) -> tuple[float, float]:
    if user.lat is not None and user.lng is not None:
        return user.lat, user.lng
    return CITY_CENTERS.get(user.city, CITY_CENTERS["Bengaluru"])


def delivery_estimate(user, restaurant, prep_minutes: int) -> dict:
    ulat, ulng = user_location(user)
    km = haversine_km(ulat, ulng, restaurant.lat, restaurant.lng)
    travel = travel_minutes(km)
    return {
        "distance_km": round(km, 1),
        "prep_minutes": prep_minutes,
        "travel_minutes": travel,
        "eta_minutes": prep_minutes + travel,
    }
