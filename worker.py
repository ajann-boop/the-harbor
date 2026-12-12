import os
from workers import wsgi
from app import app


def _copy_env_bindings(cf_env):
    if cf_env is None:
        return

    # 1. Read Cloudflare JS proxy bindings via Object.keys()
    try:
        from js import Object
        for key in Object.keys(cf_env):
            val = getattr(cf_env, key, None)
            if val is not None and not callable(val):
                os.environ[str(key)] = str(val)
    except Exception:
        pass

    # 2. Fallback for standard Python dict / attributes
    keys = cf_env.keys() if isinstance(cf_env, dict) else dir(cf_env)
    for key in keys:
        if str(key).startswith("_"):
            continue
        try:
            val = cf_env[key] if isinstance(cf_env, dict) else getattr(cf_env, key)
            if isinstance(val, (str, int, float)):
                os.environ[str(key)] = str(val)
        except Exception:
            pass


def sync_cloudflare_env(wsgi_app):
    def middleware(environ, start_response):
        for env_key in ("workers.env", "cloudflare.env", "env"):
            if env_key in environ:
                _copy_env_bindings(environ[env_key])

        if isinstance(environ, dict):
            for key, val in environ.items():
                if isinstance(key, str) and key.isupper() and isinstance(val, str):
                    os.environ[key] = val

        return wsgi_app(environ, start_response)

    return middleware


Default = wsgi.entrypoint(sync_cloudflare_env(app))
