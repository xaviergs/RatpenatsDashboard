import time
from datetime import date, datetime
import pandas as pd
import requests


def _log(log_cb, message: str):
    if log_cb:
        log_cb(message)
    else:
        print(message)


def get_xema_quota(api_key: str):
    """Consulta el consum actual dels plans de l'API de Meteocat."""
    url = "https://api.meteo.cat/quotes/v1/consum-actual"
    headers = {"x-api-key": api_key, "Accept": "application/json"}
    r = requests.get(url, headers=headers, timeout=15)
    r.raise_for_status()
    return r.json()


def get_weather_metrics_map(supabase):
    res = supabase.table("weather_metrics").select("id, target_column, aggregation").execute()
    if not res.data:
        return {}
    return {
        row["target_column"]: {
            "id": row["id"],
            "agg": row.get("aggregation", "mean"),
        }
        for row in res.data
        if row.get("target_column")
    }


def fetch_xema_data(station_code, target_date, metrics_map, api_key, log_cb=None):
    base_url = "https://api.meteo.cat/xema/v1/variables/mesurades"
    headers = {"x-api-key": api_key, "Accept": "application/json"}
    iso_date_str = target_date.strftime("%Y-%m-%d") if hasattr(target_date, "strftime") else str(target_date)

    day_data = {
        h: {
            "station_code": station_code,
            "observation_date": iso_date_str,
            "observation_hour": h,
        }
        for h in range(24)
    }

    for col_name, config in metrics_map.items():
        xema_id = config["id"]
        agg_type = config["agg"]
        y, m, d = iso_date_str.split("-")
        url = f"{base_url}/{xema_id}/{y}/{m}/{d}"

        response = requests.get(url, headers=headers, params={"codiEstacio": station_code}, timeout=20)
        if response.status_code == 429:
            raise PermissionError("Límit de quota excedit (429).")
        if response.status_code == 403:
            raise PermissionError("Accés denegat per l'API de Meteocat (403). Revisa la XEMA_API_KEY.")
        if response.status_code in [400, 404]:
            continue
        response.raise_for_status()

        lectures = response.json().get("lectures", [])
        if not lectures:
            continue

        df = pd.DataFrame(lectures)
        df["data"] = pd.to_datetime(df["data"])
        df_hourly = df.set_index("data").resample("1h").agg({"valor": agg_type}).reset_index()

        for _, row in df_hourly.iterrows():
            h = row["data"].hour
            if h in day_data and pd.notnull(row["valor"]):
                day_data[h][col_name] = round(float(row["valor"]), 2)
        time.sleep(0.3)

    return [vals for vals in day_data.values() if len(vals) > 3]


def save_weather_observations(supabase, observations_list):
    if not observations_list:
        return None
    for obs in observations_list:
        if "observation_date" in obs and isinstance(obs["observation_date"], (date, datetime)):
            obs["observation_date"] = obs["observation_date"].strftime("%Y-%m-%d")

    res = (
        supabase.table("weather_observations")
        .upsert(observations_list, on_conflict="station_code, observation_date, observation_hour")
        .execute()
    )
    return res.data


def sync_weather_from_xema(
    supabase, api_key, max_days=25, log_cb=None, progress_cb=None, error_cb=None
):
    metrics_map = get_weather_metrics_map(supabase)
    if not metrics_map:
        raise RuntimeError("No s'ha pogut carregar la taula weather_metrics de Supabase.")

    _log(log_cb, "🔎 Consultant a Supabase quins dies falten dades meteorològiques...")
    if progress_cb:
        progress_cb(0.05, "Consultant dies pendents de meteorologia a Supabase...")

    res = (
        supabase.table("missing_weather_days")
        .select("*")
        .order("observation_date", desc=True)
        .execute()
    )
    pending_work = res.data or []
    summary = {
        "pending_tasks": len(pending_work),
        "days_processed": 0,
        "hours_saved": 0,
        "errors": 0,
        "stopped_reason": None,
    }

    if not pending_work:
        _log(log_cb, "✅ Meteorologia al dia: no falta cap dia.")
        if progress_cb:
            progress_cb(1.0, "Meteorologia al dia.")
        return summary

    unique_dates = sorted({item["observation_date"] for item in pending_work}, reverse=True)
    dates_to_process = unique_dates[:max_days]
    total_days = len(dates_to_process)
    _log(log_cb, f"📅 S'han trobat {len(unique_dates)} dies pendents (es processaran fins a {total_days}).")

    for idx, current_date_str in enumerate(dates_to_process, start=1):
        remaining = total_days - idx
        target_date = date.fromisoformat(current_date_str)
        stations = [
            item["station_code"] for item in pending_work if item["observation_date"] == current_date_str
        ]

        for st_code in stations:
            _log(log_cb, f"📡 Demanant dades a la XEMA: estació {st_code} · dia {target_date}...")
            if progress_cb:
                progress_cb(
                    idx / total_days,
                    f"Demanant dades a la XEMA: estació {st_code} · {target_date} (dia {idx}/{total_days}, en falten {remaining})",
                )
            try:
                data_to_save = fetch_xema_data(st_code, target_date, metrics_map, api_key, log_cb=log_cb)
                if data_to_save:
                    save_weather_observations(supabase, data_to_save)
                    summary["hours_saved"] += len(data_to_save)
                    _log(log_cb, f"   ✅ Estació {st_code}: {len(data_to_save)} hores guardades.")
                else:
                    _log(log_cb, f"   ⚠️ Estació {st_code}: sense dades disponibles.")
            except PermissionError as e:
                summary["stopped_reason"] = str(e)
                summary["errors"] += 1
                if error_cb:
                    error_cb("Meteo XEMA", str(e), f"Estació {st_code} ({target_date})")
                return summary
            except Exception as e:
                summary["errors"] += 1
                _log(log_cb, f"   ❌ Error estació {st_code}: {e}")
                if error_cb:
                    error_cb("Meteo XEMA", str(e), f"Estació {st_code} ({target_date})")

        summary["days_processed"] += 1

    return summary