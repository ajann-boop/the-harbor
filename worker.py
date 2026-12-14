import os
from workers import wsgi
from app import app


def _to_clean_str(val):
    if val is None or callable(val):
        return None
    try:
        # Handle Pyodide JsProxy / string-like values safely
        s = str(val.to_py() if hasattr(val, "to_py") else val)
    except Exception:
        try:
            s = str(val)
        except Exception:
            return None
    s = s.strip()
    return s if s else None


def _copy_env_bindings(cf_env):
    if cf_env is None:
        return

    # 1. Read Cloudflare JS proxy bindings via Object.keys()
    try:
        from js import Object
        for key in Object.keys(cf_env):
            key_str = str(key)
            if key_str.startswith("_"):
                continue
            cleaned = _to_clean_str(getattr(cf_env, key_str, None))
            if cleaned is not None:
                os.environ[key_str] = cleaned
    except Exception:
        pass

    # 2. Fallback for standard Python dict / attributes
    try:
        keys = cf_env.keys() if isinstance(cf_env, dict) else dir(cf_env)
    except Exception:
        keys = []

    for key in keys:
        key_str = str(key)
        if key_str.startswith("_"):
            continue
        try:
            raw_val = cf_env[key] if isinstance(cf_env, dict) else getattr(cf_env, key)
            cleaned = _to_clean_str(raw_val)
            if cleaned is not None:
                os.environ[key_str] = cleaned
        except Exception:
            pass


def sync_cloudflare_env(wsgi_app):
    def middleware(environ, start_response):
        for env_key in ("workers.env", "cloudflare.env", "env"):
            if isinstance(environ, dict) and env_key in environ:
                _copy_env_bindings(environ[env_key])

        if isinstance(environ, dict):
            for key, val in environ.items():
                if isinstance(key, str) and key.isupper():
                    cleaned = _to_clean_str(val)
                    if cleaned is not None:
                        os.environ[key] = cleaned

        # Helpful diagnostic line showing presence only (never values)
        present_keys = [
            k for k in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY", "RESEND_API_KEY")
            if (os.environ.get(k) or "").strip()
        ]
        print("Synced env keys present:", present_keys)

        return wsgi_app(environ, start_response)

    return middleware


Default = wsgi.entrypoint(sync_cloudflare_env(app))
