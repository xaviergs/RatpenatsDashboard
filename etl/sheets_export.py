import pandas as pd
import gspread
from gspread_dataframe import set_with_dataframe


def _log(log_cb, message: str):
    if log_cb:
        log_cb(message)
    else:
        print(message)


def _fetch_all_rows(supabase, view_name: str):
    all_data = []
    chunk_size = 1000
    start = 0
    while True:
        response = (
            supabase.table(view_name)
            .select("*")
            .range(start, start + chunk_size - 1)
            .execute()
        )
        chunk = response.data or []
        if not chunk:
            break
        all_data.extend(chunk)
        if len(chunk) < chunk_size:
            break
        start += chunk_size
    return pd.DataFrame(all_data)


def export_view_to_sheet(
    supabase,
    gspread_client,
    view_name: str,
    spreadsheet_name: str,
    worksheet_name: str,
    log_cb=None,
):
    _log(log_cb, f"📥 Baixant '{view_name}' de Supabase...")
    df = _fetch_all_rows(supabase, view_name)
    if df.empty:
        _log(log_cb, f"⚠️ La vista '{view_name}' està buida.")
        return 0

    _log(log_cb, f"📊 {len(df)} registres recuperats. Obrint '{spreadsheet_name}'...")
    sh = gspread_client.open(spreadsheet_name)

    try:
        worksheet = sh.worksheet(worksheet_name)
    except gspread.exceptions.WorksheetNotFound:
        worksheet = sh.add_worksheet(title=worksheet_name, rows="100", cols="20")

    worksheet.clear()
    set_with_dataframe(worksheet, df, include_index=False)
    _log(log_cb, f"✅ Exportades {len(df)} files a la pestanya '{worksheet_name}'.")
    return len(df)


def export_all_sheets(supabase, gspread_client, spreadsheet_name="Comptatge històric combinat", log_cb=None):
    rows_bats = export_view_to_sheet(
        supabase,
        gspread_client,
        view_name="bat_observations_full",
        spreadsheet_name=spreadsheet_name,
        worksheet_name="Dades agrupades",
        log_cb=log_cb,
    )
    rows_weather = export_view_to_sheet(
        supabase,
        gspread_client,
        view_name="weather_observations_history",
        spreadsheet_name=spreadsheet_name,
        worksheet_name="Històric Meteorologia",
        log_cb=log_cb,
    )
    return {"dades_agrupades": rows_bats, "historic_meteo": rows_weather}