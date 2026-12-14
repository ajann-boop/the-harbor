import os
import workers
from workers import WorkerEntrypoint, wsgi
from app import app


def _to_clean_str(val):
    if val is None or callable(val):
        return None
    try:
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


def _sync_all_env_sources(environ=None, entry_env=None):
    _copy_env_bindings(entry_env)

    if isinstance(environ, dict):
        for env_key in ("workers.env", "cloudflare.env", "env"):
            if env_key in environ:
                _copy_env_bindings(environ[env_key])

        for key, val in environ.items():
            if isinstance(key, str) and key.isupper():
                cleaned = _to_clean_str(val)
                if cleaned is not None:
                    os.environ[key] = cleaned

    for attr_name in ("env",):
        _copy_env_bindings(getattr(workers, attr_name, None))

    present_keys = [
        k for k in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY", "RESEND_API_KEY")
        if (os.environ.get(k) or "").strip()
    ]
    print("Synced env keys present:", present_keys)


def sync_cloudflare_env(wsgi_app):
    def middleware(environ, start_response):
        _sync_all_env_sources(environ=environ)
        return wsgi_app(environ, start_response)

    return middleware


_wsgi_entrypoint = wsgi.entrypoint(sync_cloudflare_env(app))


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        _sync_all_env_sources(entry_env=getattr(self, "env", None))
        return await _wsgi_entrypoint.fetch(request)
