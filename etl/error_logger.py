def log_etl_error(supabase, step: str, message: str, context: str = None):
    """Guarda un error a la taula etl_error_logs sense interrompre el flux."""
    try:
        supabase.table("etl_error_logs").insert({
            "step": step,
            "context": context,
            "message": str(message),
        }).execute()
    except Exception as e:
        print(f"Error guardant log a Supabase: {e}")

def get_etl_errors(supabase, limit: int = 100):
    """Recupera els últims errors registrats ordenats del més recent al més antic."""
    try:
        res = (
            supabase.table("etl_error_logs")
            .select("id, created_at, step, context, message")
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return res.data or []
    except Exception:
        return []


def clear_etl_errors(supabase):
    """Esborra tots els registres de la taula d'errors."""
    supabase.table("etl_error_logs").delete().gt("id", 0).execute()