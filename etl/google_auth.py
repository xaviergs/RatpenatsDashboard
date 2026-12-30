import gspread
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]


def get_google_clients(service_account_info=None, service_account_file=None):
    """
    Inicialitza i retorna (drive_service, gspread_client) usant un Service Account.
    Accepta un diccionari (st.secrets) o la ruta a un fitxer JSON local.
    """
    if service_account_info:
        creds = Credentials.from_service_account_info(
            dict(service_account_info), scopes=SCOPES
        )
    elif service_account_file:
        creds = Credentials.from_service_account_file(
            service_account_file, scopes=SCOPES
        )
    else:
        raise ValueError(
            "Falten credencials de Google (service_account_info o service_account_file)."
        )

    drive_service = build("drive", "v3", credentials=creds, cache_discovery=False)
    gspread_client = gspread.authorize(creds)
    return drive_service, gspread_client