import os
import workers
from workers import wsgi
from app import app

TARGET_ENV_KEYS = (
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_KEY",
    "RESEND_API_KEY",
    "RESEND_FROM",
    "SECRET_KEY",
    "ADMIN_EMAIL",
    "ADMIN_PIN_PRIMARY",
    "ADMIN_PIN_SECONDARY",
)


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


def _read_binding(cf_env, key):
  if cf_env is None:
    return None
  if isinstance(cf_env, dict):
    return cf_env.get(key)
  val = getattr(cf_env, key, None)
  if val is not None:
    return val
  try:
    return cf_env[key]
  except Exception:
    return None


def _copy_env_bindings(cf_env, discovered=None):
  if cf_env is None:
    return

  for key_str in TARGET_ENV_KEYS:
    cleaned = _to_clean_str(_read_binding(cf_env, key_str))
    if cleaned is not None:
      os.environ[key_str] = cleaned
      if discovered is not None:
        discovered.add(key_str)

  try:
    from js import Object

    for key in Object.keys(cf_env):
      key_str = str(key)
      if key_str.startswith("_"):
        continue
      cleaned = _to_clean_str(_read_binding(cf_env, key_str))
      if cleaned is not None:
        os.environ[key_str] = cleaned
        if discovered is not None:
          discovered.add(key_str)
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
    cleaned = _to_clean_str(_read_binding(cf_env, key_str))
    if cleaned is not None:
      os.environ[key_str] = cleaned
      if discovered is not None:
        discovered.add(key_str)


def _sync_all_env_sources(environ=None, entry_env=None):
  discovered = set()
  _copy_env_bindings(entry_env, discovered)

  if isinstance(environ, dict):
    for env_key in ("workers.env", "cloudflare.env", "env"):
      if env_key in environ:
        _copy_env_bindings(environ[env_key], discovered)

    for key, val in environ.items():
      if isinstance(key, str) and key.isupper():
        cleaned = _to_clean_str(val)
        if cleaned is not None:
          os.environ[key] = cleaned
          discovered.add(key)

  _copy_env_bindings(getattr(workers, "env", None), discovered)

  if os.environ.get("SECRET_KEY"):
    app.secret_key = os.environ["SECRET_KEY"]

  present_keys = [
      k
      for k in (
          "SUPABASE_URL",
          "SUPABASE_SERVICE_ROLE_KEY",
          "SUPABASE_KEY",
          "RESEND_API_KEY",
      )
      if (os.environ.get(k) or "").strip()
  ]
  print(
      "Synced env keys present:",
      present_keys,
      "| discovered:",
      sorted(discovered),
  )


def sync_cloudflare_env(wsgi_app):
  def middleware(environ, start_response):
    _sync_all_env_sources(environ=environ)
    return wsgi_app(environ, start_response)

  return middleware


_wsgi_entrypoint = wsgi.entrypoint(sync_cloudflare_env(app))


class Default(_wsgi_entrypoint):

  async def fetch(self, request):
    _sync_all_env_sources(entry_env=getattr(self, "env", None))
    return await super().fetch(request)
