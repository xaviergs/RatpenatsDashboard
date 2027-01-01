def get_all_locations(supabase):
    """Retorna tots els punts de mostreig ordenats per nom visible."""
    res = (
        supabase.table("locations")
        .select("id, location_code, display_name, latitude, longitude, station_id, is_active")
        .order("display_name")
        .execute()
    )
    return res.data or []


def get_weather_stations(supabase):
    """Retorna totes les estacions meteorològiques disponibles."""
    res = (
        supabase.table("weather_stations")
        .select("id, station_code, name")
        .order("name")
        .execute()
    )
    return res.data or []


def update_location_active_flags(supabase, changes: list[dict]):
    """Actualitza el flag is_active per a les localitzacions modificades."""
    for item in changes:
        (
            supabase.table("locations")
            .update({"is_active": bool(item["is_active"])})
            .eq("id", item["id"])
            .execute()
        )


def create_location(
    supabase,
    location_code: str,
    display_name: str,
    latitude: float | None = None,
    longitude: float | None = None,
    station_id: int | None = None,
    is_active: bool = True,
):
    """Crea un nou punt de mostreig a la taula locations."""
    payload = {
        "location_code": location_code.strip(),
        "display_name": display_name.strip(),
        "latitude": latitude,
        "longitude": longitude,
        "station_id": station_id,
        "is_active": bool(is_active),
    }
    res = supabase.table("locations").insert(payload).execute()
    return res.data