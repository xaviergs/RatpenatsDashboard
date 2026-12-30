import os
import streamlit as st
from etl.google_auth import get_google_clients
from etl.drive_bats import sync_bats_from_drive
from etl.meteocat_xema import sync_weather_from_xema, get_xema_quota
from etl.sheets_export import export_all_sheets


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
    st.header("🔄 Actualització i Sincronització de Dades")
    st.markdown(
        "Executa la càrrega de nous fitxers de Google Drive, descarrega les dades meteorològiques "
        "pendents de la XEMA i actualitza el Google Sheet històric."
    )

    parent_folder_id = _get_secret("PARENT_FOLDER_ID")
    xema_api_key = _get_secret("XEMA_API_KEY")

    # Comprovació ràpida de configuració
    with st.expander("⚙️ Estat de credencials i paràmetres", expanded=False):
        c1, c2, c3 = st.columns(3)
        c1.metric("Carpeta Drive (PARENT_FOLDER_ID)", "✅ OK" if parent_folder_id else "❌ Falta")
        c2.metric("API Meteocat (XEMA_API_KEY)", "✅ OK" if xema_api_key else "❌ Falta")
        try:
            _init_google_clients()
            c3.metric("Google Service Account", "✅ OK")
        except Exception as e:
            c3.metric("Google Service Account", "❌ Error")
            st.caption(f"Detall: {e}")

    # --- PARÀMETRES GLOBALS ---
    col_cfg1, col_cfg2, col_cfg3 = st.columns([2, 2, 1])
    with col_cfg1:
        max_days_xema = st.number_input(
            "Màxim de dies a descarregar de la XEMA:",
            min_value=1,
            max_value=200,
            value=25,
            step=5,
            key="etl_max_days",
        )
    with col_cfg2:
        sheet_name = st.text_input(
            "Nom del Google Sheet destí:",
            value="Comptatge històric combinat",
            key="etl_sheet_name",
        )
    with col_cfg3:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("🔄 Recarregar Dashboard", use_container_width=True):
            _refresh_app_data()

    st.divider()

    # --- BOTÓ PRINCIPAL: FLUX COMPLET ---
    run_all = st.button(
        "🚀 Executar flux complet (Drive → XEMA → Google Sheets)",
        type="primary",
        use_container_width=True,
    )

    # --- BOTONS INDIVIDUALS ---
    b1, b2, b3, b4 = st.columns(4)
    run_drive = b1.button("1️⃣ Només Drive → Supabase", use_container_width=True)
    run_xema = b2.button("2️⃣ Només Meteo XEMA", use_container_width=True)
    run_sheets = b3.button("3️⃣ Només Exportar GSheets", use_container_width=True)
    check_quota = b4.button("📊 Consultar Quota XEMA", use_container_width=True)

    # --- CONSULTA DE QUOTA METEOCAT ---
    if check_quota:
        if not xema_api_key:
            st.error("Falta configurar XEMA_API_KEY.")
        else:
            with st.spinner("Consultant consum de l'API de Meteocat..."):
                try:
                    quota = get_xema_quota(xema_api_key)
                    plans = quota.get("plans", [])
                    if plans:
                        st.subheader("📊 Consum actual de Meteocat")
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

    # --- EXECUCIÓ DELS PROCESSOS ETL ---
    if run_all or run_drive or run_xema or run_sheets:
        logs = []
        status_box = st.status("Executant procés d'actualització...", expanded=True)
        progress_bar = st.progress(0.0, text="Iniciant...")
        log_placeholder = status_box.empty()

        def log_cb(msg: str):
            logs.append(msg)
            # Mostrem les últimes 25 línies perquè sigui fàcil de llegir
            log_placeholder.code("\n".join(logs[-25:]), language="text")

        def progress_cb(pct: float, text: str):
            progress_bar.progress(min(max(float(pct), 0.0), 1.0), text=text)

        try:
            drive_service, gspread_client = None, None
            if run_all or run_drive or run_sheets:
                log_cb("🔑 Autenticant amb Google Service Account...")
                drive_service, gspread_client = _init_google_clients()

            # PAS 1: DRIVE -> SUPABASE
            if run_all or run_drive:
                if not parent_folder_id:
                    raise ValueError("Falta configurar PARENT_FOLDER_ID.")
                log_cb("\n--- PAS 1: SINCRONITZACIÓ DE DRIVE ---")
                res_drive = sync_bats_from_drive(
                    supabase_client,
                    drive_service,
                    parent_folder_id,
                    log_cb=log_cb,
                    progress_cb=progress_cb,
                )
                st.success(
                    f"Drive completat: {res_drive['processed']} processats, "
                    f"{res_drive['skipped']} saltats, {res_drive['errors']} errors "
                    f"(de {res_drive['new_found']} nous)."
                )

            # PAS 2: XEMA -> SUPABASE
            if run_all or run_xema:
                if not xema_api_key:
                    raise ValueError("Falta configurar XEMA_API_KEY.")
                log_cb("\n--- PAS 2: METEOROLOGIA XEMA ---")
                res_xema = sync_weather_from_xema(
                    supabase_client,
                    xema_api_key,
                    max_days=int(max_days_xema),
                    log_cb=log_cb,
                    progress_cb=progress_cb,
                )
                if res_xema.get("stopped_reason"):
                    st.warning(
                        f"XEMA aturat: {res_xema['stopped_reason']} "
                        f"({res_xema['days_processed']} dies / {res_xema['hours_saved']} hores gravades)."
                    )
                else:
                    st.success(
                        f"XEMA completat: {res_xema['days_processed']} dies processats "
                        f"({res_xema['hours_saved']} hores gravades)."
                    )

            # PAS 3: SUPABASE -> GOOGLE SHEETS
            if run_all or run_sheets:
                log_cb("\n--- PAS 3: EXPORTACIÓ A GOOGLE SHEETS ---")
                progress_cb(0.5, "Exportant vistes a Google Sheets...")
                res_sheets = export_all_sheets(
                    supabase_client,
                    gspread_client,
                    spreadsheet_name=sheet_name,
                    log_cb=log_cb,
                )
                st.success(
                    f"Google Sheets actualitzat: {res_sheets['dades_agrupades']} files a "
                    f"'Dades agrupades' i {res_sheets['historic_meteo']} a 'Històric Meteorologia'."
                )

            progress_bar.progress(1.0, text="Procés finalitzat!")
            status_box.update(label="✅ Actualització completada!", state="complete", expanded=False)
            st.info("💡 Prem **🔄 Recarregar Dashboard** (a dalt a la dreta) per veure les dades noves als gràfics.")

        except Exception as e:
            status_box.update(label="❌ Hi ha hagut un error durant l'execució.", state="error", expanded=True)
            st.error(f"Error: {e}")