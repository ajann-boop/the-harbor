import asyncio
import datetime
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import urllib.parse
import urllib.request

from flask import Flask, jsonify, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or "the-harbor-fallback-secret-key"
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 86400


def hash_member_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return f"sha256${salt}${digest}"


def verify_member_password(stored_hash: str, password: str) -> bool:
    if not stored_hash or not password:
        return False
    if stored_hash.startswith("sha256$"):
        parts = stored_hash.split("$", 2)
        if len(parts) != 3:
            return False
        _, salt, expected_digest = parts
        actual_digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
        return hmac.compare_digest(actual_digest, expected_digest)
    if stored_hash.startswith("pbkdf2:") and hasattr(hashlib, "pbkdf2_hmac"):
        return check_password_hash(stored_hash, password)
    return False

SMTP_EMAIL = (
    os.environ.get("SMTP_EMAIL")
    or os.environ.get("MAIL_USERNAME")
    or "theharborshareyourwalk@gmail.com"
)
SMTP_APP_PASSWORD = (
    os.environ.get("SMTP_APP_PASSWORD")
    or os.environ.get("MAIL_APP_PASSWORD")
    or ""
)
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "theharborshareyourwalk@gmail.com")
ADMIN_PIN_PRIMARY = os.environ.get("ADMIN_PIN_PRIMARY", "0722")
ADMIN_PIN_SECONDARY = os.environ.get("ADMIN_PIN_SECONDARY", "1990")
ADMIN_OWNER_PINS = {"0722", "1990", ADMIN_PIN_PRIMARY}

UPLOAD_CONTEST_DIR = os.path.join("static", "uploads", "contest")


def _get_supabase_config():
  base_url = (os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
  api_key = (
      os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
      or os.environ.get("SUPABASE_KEY")
      or ""
  ).strip()
  return base_url, api_key


def _cf_http_request(url, method="GET", headers=None, body=None):
  req_headers = dict(headers or {})
  if body is not None and isinstance(body, str):
    body_bytes = body.encode("utf-8")
  elif isinstance(body, (bytes, bytearray)):
    body_bytes = bytes(body)
  else:
    body_bytes = None

  # 1. Cloudflare Workers / Pyodide native HTTP bridge
  try:
    from pyodide.http import pyfetch

    async def _run():
      kwargs = {"method": method, "headers": req_headers}
      if body is not None:
        kwargs["body"] = (
            body
            if isinstance(body, str)
            else body_bytes.decode("utf-8", errors="replace")
        )
      resp = await pyfetch(url, **kwargs)
      text = await resp.string()
      return resp.status, text

    try:
      loop = asyncio.get_event_loop()
    except RuntimeError:
      loop = asyncio.new_event_loop()
      asyncio.set_event_loop(loop)

    return loop.run_until_complete(_run())
  except ImportError:
    pass

  # 2. Fallback for standard Python / local runs
  req = urllib.request.Request(
      url, data=body_bytes, headers=req_headers, method=method
  )
  with urllib.request.urlopen(req, timeout=10) as resp:
    return resp.status, resp.read().decode("utf-8", errors="replace")


def supabase_rest(table, method="GET", params=None, payload=None, prefer=None):
  base_url, api_key = _get_supabase_config()
  if not base_url or not api_key:
    missing = []
    if not base_url:
      missing.append("SUPABASE_URL")
    if not api_key:
      missing.append("SUPABASE_SERVICE_ROLE_KEY or SUPABASE_KEY")
    raise RuntimeError(
        f"Database connection unavailable: missing {', '.join(missing)}."
    )

  url = f"{base_url}/rest/v1/{table}"
  if params:
    url = f"{url}?{urllib.parse.urlencode(params, safe='(),.*:')}"

  headers = {
      "apikey": api_key,
      "Authorization": f"Bearer {api_key}",
      "Content-Type": "application/json",
      "Accept": "application/json",
  }
  if prefer:
    headers["Prefer"] = prefer

  body = json.dumps(payload) if payload is not None else None
  status, text = _cf_http_request(url, method=method, headers=headers, body=body)
  if not (200 <= status < 300):
    raise RuntimeError(f"Supabase REST ({status}) on {table}: {text}")

  if not text.strip():
    return []
  return json.loads(text)


def _upload_contest_photo_to_supabase(safe_name, file_bytes, content_type):
  base_url, api_key = _get_supabase_config()
  if not base_url or not api_key:
    return None
  encoded_path = urllib.parse.quote(safe_name)
  upload_url = f"{base_url}/storage/v1/object/contest-uploads/{encoded_path}"
  headers = {
      "apikey": api_key,
      "Authorization": f"Bearer {api_key}",
      "Content-Type": content_type or "image/jpeg",
      "x-upsert": "true",
  }
  status, text = _cf_http_request(
      upload_url, method="POST", headers=headers, body=file_bytes
  )
  if 200 <= status < 300:
    return f"{base_url}/storage/v1/object/public/contest-uploads/{encoded_path}"
  raise RuntimeError(f"Supabase Storage ({status}): {text}")


def send_harbor_email(to_email, subject, html_body):
  plain_text = re.sub(r"<[^>]+>", " ", html_body)
  plain_text = re.sub(r"\s+", " ", plain_text).strip()

  resend_key = (os.environ.get("RESEND_API_KEY") or "").strip()
  if resend_key:
    from_addr = (
        os.environ.get("RESEND_FROM")
        or "The Harbor <noreply@shareyourwalk.com>"
    ).strip()
    payload = json.dumps({
        "from": from_addr,
        "to": [to_email],
        "subject": subject,
        "html": html_body,
        "text": plain_text,
    })
    headers = {
        "Authorization": f"Bearer {resend_key}",
        "Content-Type": "application/json",
        "User-Agent": "TheHarbor/1.0 (+https://shareyourwalk.com)",
    }

    try:
      status, resp_text = _cf_http_request(
          "https://api.resend.com/emails",
          method="POST",
          headers=headers,
          body=payload,
      )
      if 200 <= status < 300:
        return True, None
      print(f"Resend API error ({status}): {resp_text}")
      return False, f"Resend ({status}): {resp_text}"
    except Exception as e:
      print("Resend send error:", e)
      return False, str(e)

  return (
      False,
      "RESEND_API_KEY is not configured in Cloudflare environment variables.",
  )


def get_mosaic_images():
  mosaic_dir = os.path.join(app.static_folder, "images", "mosaic")
  if not os.path.isdir(mosaic_dir):
    return []
  valid_exts = (".jpg", ".jpeg", ".png", ".webp", ".gif")
  return sorted(
      [f for f in os.listdir(mosaic_dir) if f.lower().endswith(valid_exts)]
  )


def get_contest_schedule_context(now=None):
  if now is None:
    now = datetime.datetime.now()
  iso_year, iso_week, _ = now.isocalendar()
  week_key = f"{iso_year}-W{iso_week:02d}"
  wd = now.weekday()

  if wd == 5:
    phase_label = "Saturday Final Tally & Winner Reveal"
  elif wd == 6:
    phase_label = "Sunday Winner Acknowledgement"
  else:
    phase_label = "Daily Showdown Open — Cast 1 Vote Per Day"

  return {
      "week_key": week_key,
      "weekday": wd,
      "today_str": now.strftime("%Y-%m-%d"),
      "phase_label": phase_label,
  }


def tally_and_fetch_champion(week_key, weekday):
  champs = supabase_rest(
      "harbor_contest_entries",
      method="GET",
      params={
          "select": "*",
          "week_key": f"eq.{week_key}",
          "is_champion": "is.true",
          "order": "votes.desc,id.asc",
          "limit": "1",
      },
  )
  if champs:
    return champs[0]

  if weekday in (5, 6):
    top_rows = supabase_rest(
        "harbor_contest_entries",
        method="GET",
        params={
            "select": "*",
            "week_key": f"eq.{week_key}",
            "order": "votes.desc,created_at.asc",
            "limit": "1",
        },
    )
    if top_rows:
      top_id = top_rows[0]["id"]
      updated = supabase_rest(
          "harbor_contest_entries",
          method="PATCH",
          params={"id": f"eq.{top_id}"},
          payload={"is_champion": True},
          prefer="return=representation",
      )
      if updated:
        return updated[0]

  fallback = supabase_rest(
      "harbor_contest_entries",
      method="GET",
      params={
          "select": "*",
          "is_champion": "is.true",
          "order": "id.desc",
          "limit": "1",
      },
  )
  return fallback[0] if fallback else None


@app.route("/")
def index():
  mosaic_images = get_mosaic_images()
  weekly_champion = None
  try:
    sched = get_contest_schedule_context()
    weekly_champion = tally_and_fetch_champion(
        sched["week_key"], sched["weekday"]
    )
  except Exception as e:
    print("Index champion lookup warning:", e)
  return render_template(
      "index.html",
      mosaic_images=mosaic_images,
      weekly_champion=weekly_champion,
  )


# ---------------- REGISTRATION & LOGIN ---------------- #


@app.route("/api/register/send-code", methods=["POST"])
def register_send_code():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    first_name = (data.get("first_name") or "").strip()
    last_name = (data.get("last_name") or "").strip()
    caregiver_role = (data.get("caregiver_role") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not first_name or not last_name or not email or len(password) < 8:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Please complete all required fields (password 8+ characters).",
                }
            ),
            400,
        )
    code = f"{random.randint(100000, 999999)}"
    try:
        pw_hash =hash_member_password(password)  #  generate_password_hash(password, method="pbkdf2:sha256")
        rows = supabase_rest(
            "harbor_members",
            method="GET",
            params={
                "select": "id,is_approved",
                "email": f"eq.{email}",
                "limit": "1",
            },
        )
        existing = rows[0] if rows else None
        if existing and existing.get("is_approved"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "An approved account already exists for that email.",
                    }
                ),
                400,
            )
        record = {
            "username": username,
            "first_name": first_name,
            "last_name": last_name,
            "caregiver_role": caregiver_role,
            "password_hash": pw_hash,
            "verification_code": code,
            "email_verified": False,
        }
        if existing:
            supabase_rest(
                "harbor_members",
                method="PATCH",
                params={"email": f"eq.{email}"},
                payload=record,
                prefer="return=minimal",
            )
        else:
            record["email"] = email
            supabase_rest(
                "harbor_members",
                method="POST",
                payload=record,
                prefer="return=minimal",
            )
        sent, err_detail = send_harbor_email(
            email,
            "The Harbor — Your 6-Digit Confirmation Code",
            f"<p>Hi {first_name},</p><p>Your confirmation code for <strong>The Harbor</strong> is:</p>"
            f"<h2 style='letter-spacing:4px; color:#0d9488;'>{code}</h2>"
            f"<p>Enter this code on the registration screen to complete your application.</p>",
        )
        if not sent:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": f"Could not send confirmation email: {err_detail}",
                    }
                ),
                500,
            )
        return jsonify({"ok": True, "message": f"6-digit confirmation code sent to {email}!"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/register/verify", methods=["POST"])
def register_verify():
  data = request.get_json(silent=True) or {}
  email = (data.get("email") or "").strip().lower()
  code = (data.get("code") or "").strip()
  bio = (data.get("bio") or "").strip()

  try:
    rows = supabase_rest(
        "harbor_members",
        method="GET",
        params={"select": "*", "email": f"eq.{email}", "limit": "1"},
    )
    member = rows[0] if rows else None
    if not member:
      return (
          jsonify(
              {"ok": False, "error": "No pending registration found for that email."}
          ),
          404,
      )
    if (member.get("verification_code") or "") != code:
      return (
          jsonify({
              "ok": False,
              "error": (
                  "That 6-digit code does not match. Please double-check your"
                  " email."
              ),
          }),
          400,
      )

    supabase_rest(
        "harbor_members",
        method="PATCH",
        params={"email": f"eq.{email}"},
        payload={
            "email_verified": True,
            "bio": bio,
            "verification_code": None,
        },
        prefer="return=minimal",
    )

    send_harbor_email(
        ADMIN_EMAIL,
        f"New Harbor Member Pending Review: {member.get('first_name')} {member.get('last_name')}",
        f"<p><strong>Name:</strong> {member.get('first_name')} {member.get('last_name')} (@{member.get('username')})</p>"
        f"<p><strong>Email:</strong> {email}</p>"
        f"<p><strong>Role:</strong> {member.get('caregiver_role')}</p>"
        f"<p><strong>About:</strong> {bio}</p>",
    )
    return jsonify({"ok": True})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/login", methods=["POST"])
def api_login():
  data = request.get_json(silent=True) or {}
  login_id = (data.get("login_id") or "").strip()
  password = (data.get("password") or "").strip()

  if not login_id or not password:
    return (
        jsonify({
            "ok": False,
            "error": "Please enter both your login ID and password.",
        }),
        400,
    )

  owner_aliases = ("ajann", "admin", "anthony", "asianmama_1", ADMIN_EMAIL.lower())
  mod_aliases = ("mod", "moderator", "harbormod")

  # 1. Full Owner Fast-Path
  if login_id.lower() in owner_aliases and password in ADMIN_OWNER_PINS:
    session["member_id"] = 0
    session["display_name"] = "Anthony"
    session["is_admin"] = True
    session["admin_role"] = "owner"
    return jsonify({
        "ok": True,
        "display_name": "Anthony",
        "caregiver_role": "PC|🧸 Pediatric Caregiver",
        "bio": "",
        "is_admin": True,
        "admin_role": "owner",
    })

  # 2. Community Moderator Fast-Path
  if (
      login_id.lower() in mod_aliases or login_id.lower() in owner_aliases
  ) and password == ADMIN_PIN_SECONDARY:
    session["member_id"] = 0
    session["display_name"] = "Community Moderator"
    session["is_admin"] = True
    session["admin_role"] = "moderator"
    return jsonify({
        "ok": True,
        "display_name": "Community Moderator",
        "caregiver_role": "🛡️ Community Moderator",
        "bio": "",
        "is_admin": True,
        "admin_role": "moderator",
    })

  try:
    rows = supabase_rest(
        "harbor_members",
        method="GET",
        params={
            "select": "*",
            "or": f"(email.ilike.{login_id},username.ilike.{login_id})",
            "limit": "1",
        },
    )
    member = rows[0] if rows else None

    if not member:
      return jsonify({"ok": False, "error": "Account not found."}), 401

    is_owner = (
        bool(member.get("is_admin"))
        or ((member.get("email") or "").lower() == ADMIN_EMAIL.lower())
        or (login_id.lower() in owner_aliases)
    )
    is_mod = bool(member.get("is_moderator")) or (
        login_id.lower() in mod_aliases
    )

    valid_pw = (
        verify_member_password(member["password_hash"], password)  # check_password_hash(member["password_hash"], password)
        or (is_owner and password in ADMIN_OWNER_PINS)
        or ((is_owner or is_mod) and password == ADMIN_PIN_SECONDARY)
    )
    if not valid_pw:
      return jsonify({"ok": False, "error": "Incorrect password."}), 401

    if not member.get("is_approved") and not (is_owner or is_mod):
      return (
          jsonify({
              "ok": False,
              "error": (
                  "Your membership is still pending admin review (allow up to 24"
                  " hours)."
              ),
          }),
          403,
      )

    admin_role = (
        "owner"
        if (is_owner and password != ADMIN_PIN_SECONDARY)
        else ("moderator" if (is_owner or is_mod) else None)
    )
    display_name = (
        member.get("username") or member.get("first_name") or "Member"
    )

    session["member_id"] = member["id"]
    session["display_name"] = display_name
    session["is_admin"] = bool(admin_role)
    session["admin_role"] = admin_role

    return jsonify({
        "ok": True,
        "display_name": display_name,
        "caregiver_role": member.get("caregiver_role") or "",
        "bio": member.get("bio") or "",
        "is_admin": bool(admin_role),
        "admin_role": admin_role,
    })
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/change-password", methods=["POST"])
def api_change_password():
  member_id = session.get("member_id")
  if not member_id:
    return (
        jsonify(
            {"ok": False, "error": "Please log in first to update your password."}
        ),
        401,
    )
  data = request.get_json(silent=True) or {}
  cur_pw = data.get("current_password") or ""
  new_pw = data.get("new_password") or ""
  if len(new_pw) < 6:
    return (
        jsonify(
            {"ok": False, "error": "New password must be at least 6 characters."}
        ),
        400,
    )
  try:
    rows = supabase_rest(
        "harbor_members",
        method="GET",
        params={
            "select": "password_hash",
            "id": f"eq.{member_id}",
            "limit": "1",
        },
    )
    row = rows[0] if rows else None
    if not row or not verify_member_password(
        row.get("password_hash") or "", cur_pw
    ):
      return (
          jsonify({"ok": False, "error": "Current password is incorrect."}),
          400,
      )
    supabase_rest(
        "harbor_members",
        method="PATCH",
        params={"id": f"eq.{member_id}"},
        payload={"password_hash": hash_member_password(new_pw)},
        prefer="return=minimal",
    )
    return jsonify({"ok": True, "message": "Password updated successfully!"})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/forgot-password/send-code", methods=["POST"])
def api_forgot_password_send_code():
  data = request.get_json(silent=True) or {}
  email = (data.get("email") or "").strip().lower()
  if not email:
    return (
        jsonify({"ok": False, "error": "Please enter your email address."}),
        400,
    )
  code = f"{random.randint(100000, 999999)}"
  try:
    rows = supabase_rest(
        "harbor_members",
        method="GET",
        params={"select": "id,first_name", "email": f"eq.{email}", "limit": "1"},
    )
    member = rows[0] if rows else None
    if member:
      supabase_rest(
          "harbor_members",
          method="PATCH",
          params={"id": f"eq.{member['id']}"},
          payload={"verification_code": code},
          prefer="return=minimal",
      )
      first_name = member.get("first_name") or "Friend"
      sent, err_detail = send_harbor_email(
          email,
          "The Harbor — Your Password Reset Code",
          f"<p>Hi {first_name},</p><p>Your password reset code for <strong>The Harbor</strong> is:</p>"
          f"<h2 style='letter-spacing:4px; color:#0d9488;'>{code}</h2>"
          "<p>Enter this code on the sign-in screen to set a new password.</p>",
      )
      if not sent:
        return (
            jsonify({
                "ok": False,
                "error": f"Could not send reset email: {err_detail}",
            }),
            500,
        )
    return jsonify({
        "ok": True,
        "message": (
            "If an account exists for that email, a 6-digit reset code has been"
            " sent."
        ),
    })
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/forgot-password/reset", methods=["POST"])
def api_forgot_password_reset():
  data = request.get_json(silent=True) or {}
  email = (data.get("email") or "").strip().lower()
  code = (data.get("code") or "").strip()
  new_pw = data.get("new_password") or ""
  if not email or not code or len(new_pw) < 8:
    return (
        jsonify({
            "ok": False,
            "error": (
                "Enter your email, 6-digit code, and a new password (8+"
                " characters)."
            ),
        }),
        400,
    )
  try:
    rows = supabase_rest(
        "harbor_members",
        method="GET",
        params={
            "select": "id,verification_code",
            "email": f"eq.{email}",
            "limit": "1",
        },
    )
    member = rows[0] if rows else None
    if not member or (member.get("verification_code") or "") != code:
      return (
          jsonify({"ok": False, "error": "Invalid or expired reset code."}),
          400,
      )
    supabase_rest(
        "harbor_members",
        method="PATCH",
        params={"id": f"eq.{member['id']}"},
        payload={
            "password_hash": hash_member_password(new_pw),
            "verification_code": None,
        },
        prefer="return=minimal",
    )
    return jsonify({
        "ok": True,
        "message": "Password reset! You can now log in with your new password.",
    })
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


# ---------------- ADMIN REVIEW ENDPOINTS ---------------- #


@app.route("/api/admin/members", methods=["GET"])
def api_admin_members():
  if not session.get("is_admin"):
    return jsonify({"ok": False, "error": "Admin access required."}), 403
  try:
    members = supabase_rest(
        "harbor_members",
        method="GET",
        params={
            "select": (
                "id,username,first_name,last_name,caregiver_role,email,bio,email_verified,created_at"
            ),
            "is_approved": "is.false",
            "order": "created_at.desc",
        },
    )
    return jsonify({"ok": True, "members": members})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/members/<int:member_id>/<action>", methods=["POST"])
def api_admin_review_member(member_id, action):
  if not session.get("is_admin"):
    return jsonify({"ok": False, "error": "Admin access required."}), 403
  try:
    rows = supabase_rest(
        "harbor_members",
        method="GET",
        params={"select": "*", "id": f"eq.{member_id}", "limit": "1"},
    )
    member = rows[0] if rows else None
    if not member:
      return jsonify({"ok": False, "error": "Member not found."}), 404

    if action == "approve":
      supabase_rest(
          "harbor_members",
          method="PATCH",
          params={"id": f"eq.{member_id}"},
          payload={"is_approved": True},
          prefer="return=minimal",
      )
      send_harbor_email(
          member["email"],
          "Welcome to The Harbor — Your Membership is Approved!",
          f"<p>Hi {member.get('first_name')},</p>"
          f"<p>Welcome to <strong>The Harbor</strong>! Your membership has been approved. "
          f"You can now log in anytime at <a href='https://shareyourwalk.com'>shareyourwalk.com</a>.</p>",
      )
    elif action == "decline":
      supabase_rest(
          "harbor_members",
          method="DELETE",
          params={"id": f"eq.{member_id}"},
          prefer="return=minimal",
      )
    else:
      return jsonify({"ok": False, "error": "Invalid action."}), 400
    return jsonify({"ok": True})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


# ---------------- WALL OF SERIOUSNESS ENDPOINTS ---------------- #


@app.route("/api/wall", methods=["GET", "POST"])
def api_serious_wall():
  if request.method == "GET":
    try:
      posts = supabase_rest(
          "serious_wall_posts",
          method="GET",
          params={"select": "*", "order": "created_at.desc"},
      )
      for p in posts:
        p["replies"] = supabase_rest(
            "serious_wall_replies",
            method="GET",
            params={
                "select": "*",
                "post_id": f"eq.{p['id']}",
                "order": "created_at.asc",
            },
        )
      return jsonify({"ok": True, "posts": posts})
    except Exception as e:
      return jsonify({"ok": False, "error": str(e)}), 500

  data = request.get_json(silent=True) or {}
  category = (data.get("category") or "⏳ Time-Sensitive").strip()
  topic = (data.get("topic") or "").strip()
  message = (data.get("message") or "").strip()
  author_name = (
      data.get("author_name")
      or session.get("display_name")
      or "A Fellow Caregiver"
  ).strip()

  if not topic or not message:
    return (
        jsonify(
            {"ok": False, "error": "Headline and question are required."}
        ),
        400,
    )

  try:
    created = supabase_rest(
        "serious_wall_posts",
        method="POST",
        payload={
            "category": category,
            "topic": topic,
            "message": message,
            "author_name": author_name,
        },
        prefer="return=representation",
    )
    new_id = created[0]["id"] if created else None
    return jsonify({"ok": True, "id": new_id})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/wall/<int:post_id>/reply", methods=["POST"])
def api_serious_wall_reply(post_id):
  data = request.get_json(silent=True) or {}
  reply_text = (data.get("reply_text") or "").strip()
  author_name = (
      data.get("author_name")
      or session.get("display_name")
      or "A Fellow Caregiver"
  ).strip()
  if not reply_text:
    return jsonify({"ok": False, "error": "Reply cannot be empty."}), 400

  try:
    supabase_rest(
        "serious_wall_replies",
        method="POST",
        payload={
            "post_id": post_id,
            "author_name": author_name,
            "reply_text": reply_text,
        },
        prefer="return=minimal",
    )
    return jsonify({"ok": True})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/wall/<int:post_id>", methods=["DELETE"])
def api_serious_wall_delete(post_id):
  try:
    supabase_rest(
        "serious_wall_posts",
        method="DELETE",
        params={"id": f"eq.{post_id}"},
        prefer="return=minimal",
    )
    return jsonify({"ok": True})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


# ---------------- CONTEST ENDPOINTS ---------------- #


@app.route("/api/contest/state", methods=["GET"])
def api_contest_state():
  sched = get_contest_schedule_context()
  voter_key = (
      request.args.get("voter_name")
      or session.get("display_name")
      or request.remote_addr
      or "guest"
  ).strip()
  try:
    weekly_champion = tally_and_fetch_champion(
        sched["week_key"], sched["weekday"]
    )
    round_entries = supabase_rest(
        "harbor_contest_entries",
        method="GET",
        params={
            "select": "*",
            "week_key": f"eq.{sched['week_key']}",
            "order": "votes.desc,created_at.desc",
        },
    )

    tue_rows = supabase_rest(
        "harbor_contest_entries",
        method="GET",
        params={
            "select": "*",
            "week_key": f"eq.{sched['week_key']}",
            "round_code": "eq.TUE",
            "order": "votes.desc,created_at.asc",
            "limit": "1",
        },
    )
    tue_row = tue_rows[0] if tue_rows else (
        round_entries[0] if len(round_entries) >= 1 else None
    )

    thu_rows = supabase_rest(
        "harbor_contest_entries",
        method="GET",
        params={
            "select": "*",
            "week_key": f"eq.{sched['week_key']}",
            "round_code": "eq.THU",
            "order": "votes.desc,created_at.asc",
            "limit": "1",
        },
    )
    thu_row = thu_rows[0] if thu_rows else (
        round_entries[1] if len(round_entries) >= 2 else None
    )

    vote_rows = supabase_rest(
        "harbor_contest_daily_votes",
        method="GET",
        params={
            "select": "id",
            "week_key": f"eq.{sched['week_key']}",
            "vote_date": f"eq.{sched['today_str']}",
            "voter_key": f"eq.{voter_key}",
            "limit": "1",
        },
    )
    voted_today = bool(vote_rows)

    return jsonify({
        "ok": True,
        "schedule": sched,
        "tuesday_pick": tue_row,
        "thursday_pick": thu_row,
        "round_entries": round_entries,
        "voted_today": voted_today,
        "weekly_champion": weekly_champion,
    })
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/contest/upload", methods=["POST"])
def api_contest_upload():
  photo = request.files.get("photo")
  caption = (request.form.get("caption") or "Caregiver Snapshot").strip()
  author_name = (
      request.form.get("author_name") or session.get("display_name") or "Member"
  ).strip()

  if not photo or not photo.filename:
    return (
        jsonify({"ok": False, "error": "Please select a photo to upload."}),
        400,
    )

  safe_name = secure_filename(photo.filename)
  if not safe_name:
    return jsonify({"ok": False, "error": "Invalid photo filename."}), 400

  sched = get_contest_schedule_context()
  round_code = "TUE" if sched["weekday"] in (6, 0, 1) else "THU"

  try:
    base_url, api_key = _get_supabase_config()
    if base_url and api_key:
      file_bytes = photo.read()
      content_type = photo.mimetype or "image/jpeg"
      image_url = _upload_contest_photo_to_supabase(
          safe_name, file_bytes, content_type
      )
    else:
      os.makedirs(UPLOAD_CONTEST_DIR, exist_ok=True)
      save_path = os.path.join(UPLOAD_CONTEST_DIR, safe_name)
      photo.save(save_path)
      image_url = f"/static/uploads/contest/{safe_name}"

    created = supabase_rest(
        "harbor_contest_entries",
        method="POST",
        payload={
            "week_key": sched["week_key"],
            "round_code": round_code,
            "caption": caption,
            "author_name": author_name,
            "image_url": image_url,
        },
        prefer="return=representation",
    )
    entry_id = created[0]["id"] if created else None
    return jsonify({"ok": True, "id": entry_id, "round_code": round_code})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/contest/vote", methods=["POST"])
def api_contest_vote():
  data = request.get_json(silent=True) or {}
  entry_id = data.get("entry_id")
  voter_name = (
      data.get("voter_name")
      or session.get("display_name")
      or request.remote_addr
      or "guest"
  ).strip()

  if not entry_id:
    return jsonify({"ok": False, "error": "Missing entry ID."}), 400

  sched = get_contest_schedule_context()
  try:
    existing_votes = supabase_rest(
        "harbor_contest_daily_votes",
        method="GET",
        params={
            "select": "id",
            "week_key": f"eq.{sched['week_key']}",
            "vote_date": f"eq.{sched['today_str']}",
            "voter_key": f"eq.{voter_name}",
            "limit": "1",
        },
    )
    if existing_votes:
      return (
          jsonify({
              "ok": False,
              "error": (
                  "You already cast today's vote! Come back tomorrow to vote"
                  " again before Saturday's final tally."
              ),
          }),
          400,
      )

    supabase_rest(
        "harbor_contest_daily_votes",
        method="POST",
        payload={
            "week_key": sched["week_key"],
            "vote_date": sched["today_str"],
            "voter_key": voter_name,
            "entry_id": entry_id,
        },
        prefer="return=minimal",
    )

    entry_rows = supabase_rest(
        "harbor_contest_entries",
        method="GET",
        params={"select": "votes", "id": f"eq.{entry_id}", "limit": "1"},
    )
    current_votes = (entry_rows[0].get("votes") or 0) if entry_rows else 0
    supabase_rest(
        "harbor_contest_entries",
        method="PATCH",
        params={"id": f"eq.{entry_id}"},
        payload={"votes": current_votes + 1},
        prefer="return=minimal",
    )

    return jsonify({"ok": True})
  except Exception as e:
    return jsonify({"ok": False, "error": str(e)}), 500


if __name__ == "__main__":
  port = int(os.environ.get("PORT", 5000))
  app.run(host="0.0.0.0", port=port)
