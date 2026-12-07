import os
from workers import wsgi
from app import app

def sync_cloudflare_env(wsgi_app):
    def middleware(environ, start_response):
        cf_env = environ.get("cloudflare.env") or environ.get("env")
        if cf_env is not None:
            for key in dir(cf_env):
                if key.startswith("_"):
                    continue
                try:
                    val = getattr(cf_env, key)
                    if isinstance(val, str):
                        os.environ[key] = val
                except Exception:
                    pass
        if isinstance(environ, dict):
            for key, val in environ.items():
                if isinstance(key, str) and key.isupper() and isinstance(val, str):
                    os.environ[key] = val
        return wsgi_app(environ, start_response)
    return middleware

Default = wsgi.entrypoint(sync_cloudflare_env(app))
