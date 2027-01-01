import os
import pandas as pd
import streamlit as st
from etl.google_auth import get_google_clients
from etl.drive_bats import sync_bats_from_drive
from etl.meteocat_xema import sync_weather_from_xema, get_xema_quota
from etl.sheets_export import export_all_sheets, sync_location_combined_sheets
from etl.error_logger import log_etl_error, get_etl_errors, clear_etl_errors
from etl.locations_manager import (
    get_all_locations,
    get_weather_stations,
    update_location_active_flags,
    create_location,
)


def _get_secret(key: str):
    """Llegeix una variable des de st.secrets (núvol) o os.environ (.env local)."""
    val = None
    try:
        val = st.secrets.get(key)
    except Exception:
        pass
    if val is None:
        val = os.environ.get(key)
    if isinstance(val, str):
        val = val.strip().strip('"').strip("'")
    return val


def _init_google_clients():
    """Carrega el Service Account des de st.secrets['gcp_service_account'] o fitxer JSON local."""
    sa_info = None
    try:
        sa_info = st.secrets.get("gcp_service_account")
    except Exception:
        pass
    sa_file = _get_secret("GOOGLE_SERVICE_ACCOUNT_FILE")
    return get_google_clients(service_account_info=sa_info, service_account_file=sa_file)


def _refresh_app_data():
    """Neteja la memòria cau i recarrega el dataset principal de l'app."""
    st.cache_data.clear()
    st.session_state.pop("df_full", None)
    st.rerun()


def render_etl_tab(supabase_client):
    st.header("🔄 Actualitzar Dades")
    st.markdown(
        "Escull quins punts de mostreig vols comprovar i prem el botó per carregar fitxers nous, "
        "descarregar la meteorologia pendent, actualitzar el Google Sheet global i els "
        "**Comptatge combinat** de cada punt, i refrescar els gràfics."
    )

    parent_folder_id = _get_secret("PARENT_FOLDER_ID")
    xema_api_key = _get_secret("XEMA_API_KEY")

    if "etl_max_days" not in st.session_state:
        st.session_state["etl_max_days"] = 25
    if "etl_sheet_name" not in st.session_state:
        st.session_state["etl_sheet_name"] = "Comptatge històric combinat"

    # Mostrar resum persistent si venim d'una actualització completa que acaba de recarregar el dashboard
    last_summary = st.session_state.pop("etl_last_summary", None)
    if last_summary:
        if last_summary.get("has_errors"):
            st.warning(last_summary["text"])
        else:
            st.success(last_summary["text"])

    # Carreguem localitzacions i estacions de Supabase
    locations_list = get_all_locations(supabase_client)
    stations_list = get_weather_stations(supabase_client)
    station_name_by_id = {
        s["id"]: f"{s['name']} ({s['station_code']})" for s in stations_list
    }

    active_locations = [loc for loc in locations_list if loc.get("is_active")]
    active_codes = [loc["location_code"] for loc in active_locations]
    label_by_code = {
        loc["location_code"]: f"{loc['display_name']} ({loc['location_code']})"
        for loc in locations_list
    }

    # --- 1. SELECCIÓ DE PUNTS PER A AQUESTA CÀRREGA + GESTIÓ DE PUNTS ---
    with st.container(border=True):
        st.subheader("📍 Punts de mostreig a explorar")
        selected_codes = st.multiselect(
            "Per defecte es seleccionen tots els punts actius a la base de dades. "
            "Si només vols revisar o sincronitzar una carpeta concreta, deixa només la que t'interessi:",
            options=active_codes,
            default=active_codes,
            format_func=lambda c: label_by_code.get(c, c),
            key="etl_selected_locations",
        )

        with st.expander("⚙️ Gestionar punts de mostreig (activar, desactivar o afegir-ne un de nou)", expanded=False):
            sub_tab_list, sub_tab_add = st.tabs(["Activar / Desactivar punts", "➕ Afegir nou punt"])

            with sub_tab_list:
                if not locations_list:
                    st.info("No hi ha cap localització registrada.")
                else:
                    df_loc = pd.DataFrame(locations_list)
                    df_loc["estacio"] = df_loc["station_id"].map(station_name_by_id).fillna("Sense assignar")
                    df_loc["is_active"] = df_loc["is_active"].fillna(False).astype(bool)

                    edited_df = st.data_editor(
                        df_loc[["id", "is_active", "display_name", "location_code", "estacio", "latitude", "longitude"]],
                        use_container_width=True,
                        hide_index=True,
                        disabled=["id", "display_name", "location_code", "estacio", "latitude", "longitude"],
                        column_config={
                            "id": None,
                            "is_active": st.column_config.CheckboxColumn("Actiu", default=True),
                            "display_name": "Nom visible",
                            "location_code": "Carpeta Drive",
                            "estacio": "Estació XEMA",
                            "latitude": st.column_config.NumberColumn("Latitud", format="%.5f"),
                            "longitude": st.column_config.NumberColumn("Longitud", format="%.5f"),
                        },
                        key="etl_locations_editor",
                    )

                    if st.button("💾 Desar canvis d'activació", type="secondary"):
                        changes = []
                        orig_map = {row["id"]: bool(row.get("is_active")) for row in locations_list}
                        for _, row in edited_df.iterrows():
                            loc_id = int(row["id"])
                            new_val = bool(row["is_active"])
                            if orig_map.get(loc_id) != new_val:
                                changes.append({"id": loc_id, "is_active": new_val})

                        if not changes:
                            st.info("No hi ha cap canvi pendent de desar.")
                        else:
                            try:
                                update_location_active_flags(supabase_client, changes)
                                st.session_state.pop("etl_selected_locations", None)
                                st.success(f"S'han actualitzat {len(changes)} punts de mostreig.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Error desant canvis: {e}")

            with sub_tab_add:
                with st.form("form_add_location", clear_on_submit=True):
                    fc1, fc2 = st.columns(2)
                    with fc1:
                        new_display_name = st.text_input(
                            "Nom visible *", placeholder="Ex: Cap de Creus - Cala Culip"
                        )
                        new_lat = st.number_input(
                            "Latitud (opcional)", value=None, format="%.6f", placeholder="42.321000"
                        )
                    with fc2:
                        new_location_code = st.text_input(
                            "Nom exacte de la carpeta a Drive *", placeholder="Ex: CdC_Cala_Culip"
                        )
                        new_lon = st.number_input(
                            "Longitud (opcional)", value=None, format="%.6f", placeholder="3.298000"
                        )

                    station_options = [None] + [s["id"] for s in stations_list]
                    new_station_id = st.selectbox(
                        "Estació meteorològica XEMA vinculada:",
                        options=station_options,
                        format_func=lambda sid: "— Sense assignar —"
                        if sid is None
                        else station_name_by_id.get(sid, str(sid)),
                    )
                    new_is_active = st.checkbox("Actiu per defecte", value=True)

                    submitted = st.form_submit_button("➕ Crear punt de mostreig", type="primary")
                    if submitted:
                        if not new_display_name.strip() or not new_location_code.strip():
                            st.error("Cal omplir tant el Nom visible com el Nom exacte de la carpeta a Drive.")
                        else:
                            try:
                                create_location(
                                    supabase_client,
                                    location_code=new_location_code,
                                    display_name=new_display_name,
                                    latitude=new_lat,
                                    longitude=new_lon,
                                    station_id=new_station_id,
                                    is_active=new_is_active,
                                )
                                st.session_state.pop("etl_selected_locations", None)
                                st.success(f"✅ Punt '{new_display_name}' creat correctament!")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Error creant el punt de mostreig: {e}")

    # --- 2. ACCIÓ PRINCIPAL PER A L'USUARI FINAL ---
    run_all = st.button(
        f"🚀 Actualitzar totes les dades ({len(selected_codes)} punts seleccionats)",
        type="primary",
        use_container_width=True,
        disabled=len(selected_codes) == 0,
    )

    progress_container = st.container()

    # --- 3. ESPAI RESERVAT PER A LA BÚSTIA D'ERRORS ---
    errors_container = st.empty()

    # --- 4. SECCIÓ DE MANTENIMENT I CONFIGURACIÓ ---
    st.divider()
    run_drive = False
    run_xema = False
    run_sheets = False
    run_loc_sheets = False
    check_quota = False

    with st.expander("🛠️ Manteniment i Configuració", expanded=False):
        st.markdown("##### Estat de credencials")
        c1, c2, c3 = st.columns(3)
        c1.metric("Carpeta Drive", "✅ OK" if parent_folder_id else "❌ Falta")
        c2.metric("API Meteocat", "✅ OK" if xema_api_key else "❌ Falta")
        try:
            _init_google_clients()
            c3.metric("Google Service Account", "✅ OK")
        except Exception as e:
            c3.metric("Google Service Account", "❌ Error")
            st.caption(f"Detall: {e}")

        st.markdown("##### Paràmetres")
        col_cfg1, col_cfg2 = st.columns(2)
        with col_cfg1:
            st.number_input(
                "Màxim de dies a descarregar de la XEMA:",
                min_value=1,
                max_value=200,
                step=5,
                key="etl_max_days",
            )
        with col_cfg2:
            st.text_input(
                "Nom del Google Sheet global destí:",
                key="etl_sheet_name",
            )

        st.markdown("##### Accions individuals")
        b1, b2 = st.columns(2)
        run_drive = b1.button(
            "1️⃣ Només Drive → Supabase",
            use_container_width=True,
            disabled=len(selected_codes) == 0,
        )
        run_xema = b2.button("2️⃣ Només Meteo XEMA", use_container_width=True)

        b3, b4 = st.columns(2)
        run_sheets = b3.button("3️⃣a Només GSheet Global", use_container_width=True)
        run_loc_sheets = b4.button(
            f"3️⃣b Només Comptatge combinat ({len(selected_codes)} punts)",
            use_container_width=True,
            disabled=len(selected_codes) == 0,
        )

        b5, b6 = st.columns(2)
        check_quota = b5.button("📊 Consultar Quota XEMA", use_container_width=True)
        if b6.button("🔄 Recarregar Dashboard", use_container_width=True):
            _refresh_app_data()

        if check_quota:
            if not xema_api_key:
                st.error("Falta configurar XEMA_API_KEY.")
            else:
                with st.spinner("Consultant consum de l'API de Meteocat..."):
                    try:
                        quota = get_xema_quota(xema_api_key)
                        plans = quota.get("plans", [])
                        if plans:
                            st.caption("Nota: Meteocat actualitza aquests comptadors amb retard.")
                            cols = st.columns(min(len(plans), 4))
                            for i, p in enumerate(plans):
                                cols[i % len(cols)].metric(
                                    label=p.get("nom", "Pla"),
                                    value=f"{p.get('consultesRestants', '?')} restants",
                                    delta=f"{p.get('consultesRealitzades', 0)} / {p.get('maxConsultes', '?')} usades",
                                    delta_color="off",
                                )
                        else:
                            st.json(quota)
                    except Exception as e:
                        st.error(f"Error consultant la quota: {e}")

    # --- 5. EXECUCIÓ DELS PROCESSOS ---
    if run_all or run_drive or run_xema or run_sheets or run_loc_sheets:
        max_days_xema = int(st.session_state["etl_max_days"])
        sheet_name = st.session_state["etl_sheet_name"]
        error_count = 0

        def error_cb(step: str, message: str, context: str = None):
            nonlocal error_count
            error_count += 1
            log_etl_error(supabase_client, step=step, message=message, context=context)

        with progress_container:
            progress_bar = st.progress(0.0, text="Iniciant el procés...")
            status_box = st.status("Executant actualització...", expanded=True)
            logs = []
            log_placeholder = status_box.empty()

            def log_cb(msg: str):
                logs.append(msg)
                log_placeholder.code("\n".join(logs[-20:]), language="text")

            def make_phase_progress(start_pct: float, end_pct: float, prefix: str):
                def _cb(sub_pct: float, text: str):
                    clamped = min(max(float(sub_pct), 0.0), 1.0)
                    pct = start_pct + (end_pct - start_pct) * clamped
                    progress_bar.progress(min(max(pct, 0.0), 1.0), text=f"{prefix} · {text}")
                return _cb

            res_drive, res_xema, res_sheets, res_loc_sheets = None, None, None, None

            try:
                drive_service, gspread_client = None, None
                if run_all or run_drive or run_sheets or run_loc_sheets:
                    progress_bar.progress(0.02, text="Connectant amb Google Drive i Sheets...")
                    log_cb("🔑 Autenticant amb Google Service Account...")
                    drive_service, gspread_client = _init_google_clients()

                # FASE 1: DRIVE -> SUPABASE
                if run_all or run_drive:
                    if not parent_folder_id:
                        raise ValueError("Falta configurar PARENT_FOLDER_ID.")
                    p_cb = (
                        make_phase_progress(0.05, 0.40, "Pas 1/5 · Fitxers Drive")
                        if run_all
                        else make_phase_progress(0.05, 0.95, "Fitxers Drive")
                    )
                    res_drive = sync_bats_from_drive(
                        supabase_client,
                        drive_service,
                        parent_folder_id,
                        selected_location_codes=selected_codes,
                        log_cb=log_cb,
                        progress_cb=p_cb,
                        error_cb=error_cb,
                    )

                # FASE 2: XEMA -> SUPABASE
                if run_all or run_xema:
                    if not xema_api_key:
                        raise ValueError("Falta configurar XEMA_API_KEY.")
                    p_cb = (
                        make_phase_progress(0.40, 0.65, "Pas 2/5 · Meteorologia")
                        if run_all
                        else make_phase_progress(0.05, 0.95, "Meteorologia")
                    )
                    res_xema = sync_weather_from_xema(
                        supabase_client,
                        xema_api_key,
                        max_days=max_days_xema,
                        log_cb=log_cb,
                        progress_cb=p_cb,
                        error_cb=error_cb,
                    )

                # FASE 3A: SUPABASE -> GOOGLE SHEET GLOBAL
                if run_all or run_sheets:
                    p_cb = (
                        make_phase_progress(0.65, 0.78, "Pas 3/5 · GSheet Global")
                        if run_all
                        else make_phase_progress(0.05, 0.95, "GSheet Global")
                    )
                    res_sheets = export_all_sheets(
                        supabase_client,
                        gspread_client,
                        spreadsheet_name=sheet_name,
                        log_cb=log_cb,
                        progress_cb=p_cb,
                    )

                # FASE 3B: SUPABASE -> COMPTATGE COMBINAT PER LOCALITZACIÓ
                if run_all or run_loc_sheets:
                    if not parent_folder_id:
                        raise ValueError("Falta configurar PARENT_FOLDER_ID.")
                    p_cb = (
                        make_phase_progress(0.78, 0.95, "Pas 4/5 · Comptatge combinat")
                        if run_all
                        else make_phase_progress(0.05, 0.95, "Comptatge combinat")
                    )
                    res_loc_sheets = sync_location_combined_sheets(
                        supabase_client,
                        drive_service,
                        gspread_client,
                        parent_folder_id=parent_folder_id,
                        selected_location_codes=selected_codes,
                        log_cb=log_cb,
                        progress_cb=p_cb,
                        error_cb=error_cb,
                    )

                # RESUM I ACTUALITZACIÓ AUTOMÀTICA DEL DASHBOARD
                parts = []
                if res_drive is not None:
                    parts.append(f"{res_drive['processed']} fitxers nous carregats")
                if res_xema is not None:
                    parts.append(f"{res_xema['days_processed']} dies de meteo ({res_xema['hours_saved']} h)")
                if res_sheets is not None:
                    parts.append(
                        f"GSheet global al dia ({res_sheets['dades_agrupades']} + {res_sheets['historic_meteo']} files)"
                    )
                if res_loc_sheets is not None:
                    parts.append(
                        f"{res_loc_sheets['updated']} 'Comptatge combinat' actualitzats ({res_loc_sheets['total_rows']} files)"
                    )

                summary_text = " · ".join(parts)
                if error_count > 0:
                    summary_text = (
                        f"⚠️ Procés acabat amb {error_count} error(s) — revisa la taula d'errors més avall. "
                        f"Resum: {summary_text}."
                    )
                else:
                    summary_text = f"✅ Actualització completada! {summary_text}."

                if run_all:
                    progress_bar.progress(0.96, text="Pas 5/5 · Actualitzant els gràfics del dashboard...")
                    status_box.update(label="✅ Dades sincronitzades. Refrescant dashboard...", state="complete", expanded=False)
                    st.session_state["etl_last_summary"] = {
                        "text": summary_text,
                        "has_errors": error_count > 0,
                    }
                    _refresh_app_data()
                else:
                    progress_bar.progress(1.0, text="Tasca completada.")
                    status_box.update(label="✅ Tasca de manteniment completada.", state="complete", expanded=False)
                    if error_count > 0:
                        st.warning(summary_text)
                    else:
                        st.success(summary_text)

            except Exception as e:
                step_name = (
                    "Flux complet"
                    if run_all
                    else (
                        "Drive → Supabase"
                        if run_drive
                        else (
                            "Meteo XEMA"
                            if run_xema
                            else ("GSheet Global" if run_sheets else "Comptatge combinat")
                        )
                    )
                )
                error_cb(step_name, str(e), "Execució general")
                status_box.update(label="❌ S'ha produït un error.", state="error", expanded=True)
                st.error(f"Error: {e}")

    # --- 6. PINTAR BÚSTIA D'ERRORS (al final, per mostrar errors nous a l'instant) ---
    errors = get_etl_errors(supabase_client)
    if errors:
        with errors_container.container():
            st.divider()
            col_err_title, col_err_btn = st.columns([4, 1])
            with col_err_title:
                st.subheader(f"⚠️ Errors registrats ({len(errors)})")
            with col_err_btn:
                if st.button("🗑️ Esborrar errors", use_container_width=True):
                    try:
                        clear_etl_errors(supabase_client)
                        st.rerun()
                    except Exception as e:
                        st.error(f"No s'han pogut esborrar els errors: {e}")

            df_err = pd.DataFrame(errors)
            if "created_at" in df_err.columns:
                df_err["created_at"] = (
                    pd.to_datetime(df_err["created_at"], errors="coerce")
                    .dt.strftime("%Y-%m-%d %H:%M")
                )
            df_err = df_err.rename(
                columns={
                    "created_at": "Data i hora",
                    "step": "Pas",
                    "context": "Element",
                    "message": "Detall de l'error",
                }
            )
            cols_show = [
                c for c in ["Data i hora", "Pas", "Element", "Detall de l'error"]
                if c in df_err.columns
            ]
            st.dataframe(df_err[cols_show], use_container_width=True, hide_index=True)