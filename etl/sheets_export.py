import time
import pandas as pd
import gspread
from gspread_dataframe import set_with_dataframe
from googleapiclient.errors import HttpError


def _log(log_cb, message: str):
    if log_cb:
        log_cb(message)
    else:
        print(message)


def _fetch_all_rows(supabase, table_or_view: str, filters: dict = None, order_col: str = None):
    all_data = []
    chunk_size = 1000
    start = 0
    while True:
        query = supabase.table(table_or_view).select("*")
        if filters:
            for col, val in filters.items():
                query = query.eq(col, val)
        if order_col:
            query = query.order(order_col)
        response = query.range(start, start + chunk_size - 1).execute()
        chunk = response.data or []
        if not chunk:
            break
        all_data.extend(chunk)
        if len(chunk) < chunk_size:
            break
        start += chunk_size
    return pd.DataFrame(all_data)


def _write_sheet_with_retry(
    gspread_client,
    sheet_id: str,
    worksheet_name: str,
    df: pd.DataFrame,
    max_retries: int = 4,
    log_cb=None,
):
    """Obre i sobreescriu una pestanya de Google Sheets amb reintent automàtic en errors temporals (429/5xx)."""
    for attempt in range(max_retries):
        try:
            sh = gspread_client.open_by_key(sheet_id)
            try:
                ws = sh.worksheet(worksheet_name)
            except gspread.exceptions.WorksheetNotFound:
                ws = sh.add_worksheet(title=worksheet_name, rows="100", cols="10")
            ws.clear()
            set_with_dataframe(ws, df, include_index=False)
            return
        except gspread.exceptions.APIError as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                wait_s = (2 ** attempt) + 2
                _log(log_cb, f"   ⏳ Error temporal de Google ({status}). Reintentant en {wait_s}s...")
                time.sleep(wait_s)
            else:
                raise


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


def export_all_sheets(
    supabase,
    gspread_client,
    spreadsheet_name="Comptatge històric combinat",
    log_cb=None,
    progress_cb=None,
):
    if progress_cb:
        progress_cb(0.15, f"Exportant 'Dades agrupades' a '{spreadsheet_name}'...")
    rows_bats = export_view_to_sheet(
        supabase,
        gspread_client,
        view_name="bat_observations_full",
        spreadsheet_name=spreadsheet_name,
        worksheet_name="Dades agrupades",
        log_cb=log_cb,
    )
    if progress_cb:
        progress_cb(0.65, f"Exportant 'Històric Meteorologia' a '{spreadsheet_name}'...")
    rows_weather = export_view_to_sheet(
        supabase,
        gspread_client,
        view_name="weather_observations_history",
        spreadsheet_name=spreadsheet_name,
        worksheet_name="Històric Meteorologia",
        log_cb=log_cb,
    )
    if progress_cb:
        progress_cb(1.0, f"Google Sheet '{spreadsheet_name}' actualitzat.")
    return {"dades_agrupades": rows_bats, "historic_meteo": rows_weather}


def _find_drive_item(drive_service, parent_id: str, name: str, mime_type: str):
    """Busca una carpeta o fitxer concret dins d'un directori pare de Drive."""
    safe_name = name.replace("'", "\\'")
    query = (
        f"'{parent_id}' in parents and name = '{safe_name}' "
        f"and mimeType = '{mime_type}' and trashed = false"
    )
    res = drive_service.files().list(q=query, fields="files(id, name)", pageSize=5).execute()
    files = res.get("files", [])
    return files[0]["id"] if files else None


def _build_location_dataframe(supabase, location_id: int, location_code: str) -> pd.DataFrame:
    """Recupera les observacions d'una localització des de Supabase agrupades per hora sencera."""
    df_raw = _fetch_all_rows(
        supabase,
        "bat_observations",
        filters={"location_id": location_id},
        order_col="id",
    )
    if df_raw.empty:
        return pd.DataFrame()

    data_str = df_raw["observation_date"].astype(str).str.slice(0, 10)
    hora_int = pd.to_numeric(df_raw["observation_hour"], errors="coerce").fillna(0).astype(int)
    datetime_hour = data_str + " " + hora_int.apply(lambda h: f"{h:02d}:00:00")

    df_out = pd.DataFrame({
        "Datetime": datetime_hour,
        "Data": data_str,
        "Hora": hora_int,
        "Localització": location_code.replace("_", " "),
        "Espècie": df_raw["species"].astype(str),
        "Comptatge": pd.to_numeric(df_raw["count"], errors="coerce").fillna(0).astype(int),
        "Buzz": pd.to_numeric(df_raw["buzz"], errors="coerce").fillna(0).astype(int),
    })

    df_out = (
        df_out.groupby(["Datetime", "Data", "Hora", "Localització", "Espècie"], as_index=False)[
            ["Comptatge", "Buzz"]
        ]
        .sum()
        .sort_values(["Datetime", "Espècie"], ascending=[False, True])
        .reset_index(drop=True)
    )
    return df_out


def sync_location_combined_sheets(
    supabase,
    drive_service,
    gspread_client,
    parent_folder_id: str,
    selected_location_codes: list[str] = None,
    output_file_name: str = "Comptatge combinat",
    worksheet_name: str = "Comptatge",
    log_cb=None,
    progress_cb=None,
    error_cb=None,
):
    """
    Actualitza el Google Sheet 'Comptatge combinat' (pestanya 'Comptatge') dins la carpeta
    de cada localització seleccionada directament a partir de les dades de Supabase.
    """
    res_locs = supabase.table("locations").select("id, location_code, is_active").execute()
    all_locs = res_locs.data or []

    if selected_location_codes is not None:
        selected_set = set(selected_location_codes)
        target_locs = [loc for loc in all_locs if loc["location_code"] in selected_set]
    else:
        target_locs = [loc for loc in all_locs if loc.get("is_active")]

    summary = {"updated": 0, "skipped": 0, "errors": 0, "total_rows": 0}
    total = len(target_locs)

    if total == 0:
        _log(log_cb, "⚠️ No hi ha cap localització seleccionada per actualitzar 'Comptatge combinat'.")
        if progress_cb:
            progress_cb(1.0, "Sense localitzacions seleccionades.")
        return summary

    for idx, loc in enumerate(target_locs, start=1):
        loc_code = loc["location_code"]
        loc_id = loc["id"]
        remaining = total - idx

        _log(log_cb, f"📄 [{idx}/{total}] Actualitzant '{output_file_name}' per a '{loc_code}'...")
        if progress_cb:
            progress_cb(
                idx / total,
                f"Comptatge combinat {idx}/{total} (en falten {remaining}): {loc_code}",
            )

        try:
            df_loc = _build_location_dataframe(supabase, loc_id, loc_code)
            if df_loc.empty:
                _log(log_cb, f"   ℹ️ '{loc_code}' no té observacions a Supabase. Saltat.")
                summary["skipped"] += 1
                continue

            subfolder_id = _find_drive_item(
                drive_service,
                parent_folder_id,
                loc_code,
                "application/vnd.google-apps.folder",
            )
            if not subfolder_id:
                msg = f"No s'ha trobat la carpeta '{loc_code}' dins del directori principal de Drive."
                _log(log_cb, f"   ❌ {msg}")
                summary["errors"] += 1
                if error_cb:
                    error_cb("Comptatge combinat", msg, loc_code)
                continue

            sheet_id = _find_drive_item(
                drive_service,
                subfolder_id,
                output_file_name,
                "application/vnd.google-apps.spreadsheet",
            )

            if not sheet_id:
                try:
                    file_meta = {
                        "name": output_file_name,
                        "mimeType": "application/vnd.google-apps.spreadsheet",
                        "parents": [subfolder_id],
                    }
                    created = drive_service.files().create(body=file_meta, fields="id").execute()
                    sheet_id = created.get("id")
                    _log(log_cb, f"   🆕 Creat fitxer nou '{output_file_name}' a '{loc_code}'.")
                except HttpError as he:
                    msg = (
                        f"No existeix '{output_file_name}' a '{loc_code}' i el Service Account no té quota per "
                        f"crear-lo de zero. Crea un Google Sheet buit amb aquest nom dins la carpeta '{loc_code}' "
                        f"i torna-ho a executar. ({he})"
                    )
                    _log(log_cb, f"   ❌ {msg}")
                    summary["errors"] += 1
                    if error_cb:
                        error_cb("Comptatge combinat", msg, loc_code)
                    continue

            # Escriu al Google Sheet amb reintent automàtic si Google fa un microtall (429 / 503)
            _write_sheet_with_retry(
                gspread_client, sheet_id, worksheet_name, df_loc, log_cb=log_cb
            )

            summary["updated"] += 1
            summary["total_rows"] += len(df_loc)
            _log(log_cb, f"   ✅ '{loc_code}': {len(df_loc)} files escrites a '{worksheet_name}'.")
            time.sleep(0.5)

        except Exception as e:
            _log(log_cb, f"   ❌ Error actualitzant '{loc_code}': {e}")
            summary["errors"] += 1
            if error_cb:
                error_cb("Comptatge combinat", str(e), loc_code)

    return summary