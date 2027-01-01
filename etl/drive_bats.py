import time
from io import BytesIO
import pandas as pd
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload


def _log(log_cb, message: str):
    if log_cb:
        log_cb(message)
    else:
        print(message)


def execute_with_backoff(request, max_retries=5, log_cb=None):
    for attempt in range(max_retries):
        try:
            return request.execute()
        except HttpError as e:
            if e.resp.status in [403, 429]:
                sleep_time = (2 ** attempt) + 1
                _log(log_cb, f"⚠️ Límit de quota Drive ({e.resp.status}). Reintentant en {sleep_time}s...")
                time.sleep(sleep_time)
            else:
                raise e
    return request.execute()


def _list_drive_items(drive_service, query, fields, log_cb=None):
    """Llista tots els elements d'una consulta de Drive gestionant paginació."""
    items = []
    page_token = None
    while True:
        req = drive_service.files().list(
            q=query,
            fields=f"nextPageToken, {fields}",
            pageSize=1000,
            pageToken=page_token,
        )
        res = execute_with_backoff(req, log_cb=log_cb)
        items.extend(res.get("files", []))
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return items


def get_location_map(supabase):
    res = supabase.table("locations").select("id, location_code").eq("is_active", True).execute()
    return {item["location_code"]: item["id"] for item in (res.data or [])}


def get_all_files_in_subfolders(
    drive_service, parent_id, location_map, log_cb=None, progress_cb=None
):
    try:
        req = drive_service.files().get(fileId=parent_id, fields="name")
        res = execute_with_backoff(req, log_cb=log_cb)
        parent_folder_name = res.get("name", "Folder_Principal")
    except Exception:
        parent_folder_name = "Folder_Principal"

    _log(log_cb, f"📂 Llistant carpetes dins de '{parent_folder_name}'...")
    query_folders = (
        f"'{parent_id}' in parents and mimeType = 'application/vnd.google-apps.folder' "
        "and trashed = false"
    )
    subfolders = _list_drive_items(drive_service, query_folders, "files(id, name)", log_cb=log_cb)

    all_files_data = []
    valid_folders = [f for f in subfolders if f["name"] in location_map]
    total_folders = len(valid_folders)
    _log(log_cb, f"🔍 S'exploraran {total_folders} carpetes de localització seleccionades...")

    for idx, folder in enumerate(valid_folders, start=1):
        location_name = folder["name"]
        remaining = total_folders - idx
        _log(log_cb, f"📁 [{idx}/{total_folders}] Explorant carpeta '{location_name}'...")
        if progress_cb and total_folders > 0:
            progress_cb(
                idx / total_folders,
                f"Buscant a la carpeta '{location_name}' ({idx}/{total_folders}, en falten {remaining})...",
            )

        query_contents = f"'{folder['id']}' in parents and trashed = false"
        try:
            items = _list_drive_items(
                drive_service,
                query_contents,
                "files(id, name, mimeType, modifiedTime)",
                log_cb=log_cb,
            )
        except Exception as e:
            _log(log_cb, f"❌ Error llegint continguts de {location_name}: {e}")
            continue

        for item in items:
            if (
                item["mimeType"] != "application/vnd.google-apps.spreadsheet"
                and item["name"].lower().endswith(".csv")
            ):
                all_files_data.append({
                    "drive_id": item["id"],
                    "file_name": item["name"],
                    "location": location_name,
                    "parent_folder_name": parent_folder_name,
                    "last_modified_drive": item["modifiedTime"],
                })
            elif item["mimeType"] == "application/vnd.google-apps.folder":
                query_inner = f"'{item['id']}' in parents and trashed = false"
                try:
                    inner_items = _list_drive_items(
                        drive_service,
                        query_inner,
                        "files(id, name, mimeType, modifiedTime)",
                        log_cb=log_cb,
                    )
                except Exception as e:
                    _log(log_cb, f"❌ Error llegint subcarpeta {item['name']}: {e}")
                    continue

                for inner_item in inner_items:
                    if (
                        inner_item["mimeType"] != "application/vnd.google-apps.spreadsheet"
                        and inner_item["name"].lower().endswith(".csv")
                    ):
                        all_files_data.append({
                            "drive_id": inner_item["id"],
                            "file_name": inner_item["name"],
                            "location": location_name,
                            "parent_folder_name": parent_folder_name,
                            "last_modified_drive": inner_item["modifiedTime"],
                        })

    return all_files_data

def get_existing_drive_ids(supabase):
    """Recupera tots els drive_id registrats a file_registry amb paginació."""
    existing_ids = set()
    offset = 0
    chunk_size = 1000
    while True:
        res = (
            supabase.table("file_registry")
            .select("drive_id")
            .range(offset, offset + chunk_size - 1)
            .execute()
        )
        rows = res.data or []
        for r in rows:
            existing_ids.add(r["drive_id"])
        if len(rows) < chunk_size:
            break
        offset += chunk_size
    return existing_ids


def robust_read_sheet_to_dataframe(drive_service, file_id, max_retries=3, log_cb=None):
    for attempt in range(1, max_retries + 1):
        try:
            meta = drive_service.files().get(fileId=file_id, fields="mimeType").execute()
            mime_type = meta.get("mimeType")
            fh = BytesIO()
            if mime_type == "application/vnd.google-apps.spreadsheet":
                request = drive_service.files().export_media(fileId=file_id, mimeType="text/csv")
            else:
                request = drive_service.files().get_media(fileId=file_id)

            downloader = MediaIoBaseDownload(fh, request, chunksize=1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=2)

            fh.seek(0)
            return pd.read_csv(fh)
        except Exception as e:
            _log(log_cb, f"⚠️ Intent {attempt}/{max_retries} fallit descarregant {file_id}: {e}")
            if attempt < max_retries:
                time.sleep(2)
            else:
                raise e


def count_species_and_buzz_per_datetime(
    df_mostres,
    location_map,
    column_name="MANUAL ID",
    date_column="DATE",
    hour_column="HOUR",
    location_name="",
    buzz_keyword="BUZZ",
    no_noise=True,
):
    needed_cols = [column_name, date_column, hour_column, "TIME"]
    cols_present = [c for c in needed_cols if c in df_mostres.columns]
    df_sub = df_mostres[cols_present].copy()

    df_sub[date_column] = df_sub[date_column].astype(str).str.strip()
    if "TIME" in df_sub.columns:
        df_sub["TIME"] = df_sub["TIME"].astype(str).str.strip().str.split(".").str[0]

    def parse_date_safely(date_str, time_str=None):
        combined = f"{date_str} {time_str}" if time_str else date_str
        dt = pd.to_datetime(combined, format="%Y-%m-%d %H:%M:%S", errors="coerce")
        if pd.isna(dt):
            dt = pd.to_datetime(combined, format="%Y-%m-%d", errors="coerce")
        if pd.isna(dt):
            dt = pd.to_datetime(combined, dayfirst=True, errors="coerce")
        return dt

    if "TIME" in df_sub.columns:
        df_sub["temp_dt"] = df_sub.apply(
            lambda r: parse_date_safely(r[date_column], r["TIME"]), axis=1
        )
    else:
        df_sub["temp_dt"] = df_sub.apply(lambda r: parse_date_safely(r[date_column]), axis=1)

    df_sub = df_sub.dropna(subset=["temp_dt"])
    loc_id = location_map.get(location_name)
    if loc_id is None:
        return pd.DataFrame()

    records = []
    for _, row in df_sub.iterrows():
        val = row[column_name]
        if pd.isna(val) or str(val).lower() in ["nan", "none", ""]:
            continue
        items = [item.strip() for item in str(val).split(",")]
        last_species, species_counts, species_buzz_counts = None, {}, {}

        for item in items:
            if no_noise and item.lower() == "noise":
                continue
            if not item:
                continue
            if item == buzz_keyword:
                if last_species:
                    species_buzz_counts[last_species] = species_buzz_counts.get(last_species, 0) + 1
            else:
                species_counts[item] = species_counts.get(item, 0) + 1
                if item not in species_buzz_counts:
                    species_buzz_counts[item] = 0
                last_species = item

        for species in species_counts:
            records.append({
                "observation_timestamp": row["temp_dt"].strftime("%Y-%m-%d %H:%M:%S"),
                "observation_date": row["temp_dt"].strftime("%Y-%m-%d"),
                "observation_hour": int(row["temp_dt"].hour),
                "location_id": loc_id,
                "species": species,
                "count": species_counts[species],
                "buzz": species_buzz_counts.get(species, 0),
            })

    if not records:
        return pd.DataFrame()

    df_final = pd.DataFrame(records)
    return df_final.groupby(
        ["observation_timestamp", "observation_date", "observation_hour", "location_id", "species"],
        as_index=False,
    ).sum()


def update_file_status(supabase, file_info, location_map, status="completed", error_msg=None):
    record = {
        "drive_id": file_info["drive_id"],
        "file_name": file_info["file_name"],
        "location_id": location_map.get(file_info["location"]),
        "status": status,
        "error_details": error_msg,
        "last_modified_drive": file_info.get("last_modified_drive"),
    }
    supabase.table("file_registry").upsert(record, on_conflict="drive_id").execute()


def insert_observations_to_supabase(supabase, df_clean, drive_id, folder_name, location_map):
    loc_id = location_map.get(folder_name)
    if not loc_id:
        return False, f"Localització '{folder_name}' no trobada."

    data_to_insert = df_clean.to_dict(orient="records")
    for record in data_to_insert:
        record["file_drive_id"] = drive_id

    try:
        for i in range(0, len(data_to_insert), 1000):
            supabase.table("bat_observations").insert(data_to_insert[i : i + 1000]).execute()
        return True, None
    except Exception as e:
        return False, str(e)


def sync_bats_from_drive(
    supabase,
    drive_service,
    parent_folder_id,
    selected_location_codes=None,
    log_cb=None,
    progress_cb=None,
    error_cb=None,
):
    """Flux complet de sincronització de CSVs de Drive cap a Supabase."""
    location_map = get_location_map(supabase)

    if selected_location_codes is not None:
        selected_set = set(selected_location_codes)
        location_map = {k: v for k, v in location_map.items() if k in selected_set}

    if not location_map:
        _log(log_cb, "⚠️ No hi ha cap localització seleccionada per explorar.")
        if progress_cb:
            progress_cb(1.0, "Cap localització seleccionada.")
        return {"total_drive": 0, "new_found": 0, "processed": 0, "skipped": 0, "errors": 0}

    def scan_progress(sub_pct, text):
        if progress_cb:
            progress_cb(0.05 + sub_pct * 0.40, text)

    all_files = get_all_files_in_subfolders(
        drive_service,
        parent_folder_id,
        location_map,
        log_cb=log_cb,
        progress_cb=scan_progress,
    )

    if progress_cb:
        progress_cb(0.48, "Comparant fitxers trobats amb els ja registrats a Supabase...")
    existing_ids = get_existing_drive_ids(supabase)
    new_files = [f for f in all_files if f["drive_id"] not in existing_ids]

    _log(
        log_cb,
        f"📊 Balanç Drive: {len(all_files)} fitxers trobats, {len(existing_ids)} ja a la BD, {len(new_files)} nous.",
    )

    summary = {
        "total_drive": len(all_files),
        "new_found": len(new_files),
        "processed": 0,
        "skipped": 0,
        "errors": 0,
    }

    if not new_files:
        if progress_cb:
            progress_cb(1.0, "No s'han trobat fitxers nous a les carpetes seleccionades.")
        return summary

    total = len(new_files)
    for idx, f in enumerate(new_files, start=1):
        remaining = total - idx
        context = f"{f['location']} / {f['file_name']}"
        _log(log_cb, f"📦 [{idx}/{total}] Carregant fitxer '{f['file_name']}' ({f['location']})...")
        if progress_cb:
            progress_cb(
                0.50 + (idx / total) * 0.50,
                f"Processant fitxer {idx}/{total} (en falten {remaining}): {f['file_name']} ({f['location']})",
            )

        try:
            update_file_status(supabase, f, location_map, status="processing")
            df_raw = robust_read_sheet_to_dataframe(drive_service, f["drive_id"], log_cb=log_cb)
            df_clean = count_species_and_buzz_per_datetime(
                df_raw, location_map, location_name=f["location"]
            )

            if df_clean is not None and not df_clean.empty:
                ok, err = insert_observations_to_supabase(
                    supabase, df_clean, f["drive_id"], f["location"], location_map
                )
                if ok:
                    update_file_status(supabase, f, location_map, status="completed")
                    summary["processed"] += 1
                    _log(log_cb, f"   ✅ Guardats {len(df_clean)} registres.")
                else:
                    update_file_status(supabase, f, location_map, status="error", error_msg=err)
                    summary["errors"] += 1
                    if error_cb:
                        error_cb("Drive → Supabase", str(err), context)
            else:
                update_file_status(
                    supabase, f, location_map, status="completed", error_msg="Sense observacions vàlides"
                )
                summary["skipped"] += 1
                _log(log_cb, "   ℹ️ Sense observacions vàlides.")
        except Exception as e:
            update_file_status(supabase, f, location_map, status="error", error_msg=str(e))
            summary["errors"] += 1
            if error_cb:
                error_cb("Drive → Supabase", str(e), context)

    return summary