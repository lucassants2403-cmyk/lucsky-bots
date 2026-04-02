import base64
import hashlib
import json
import os
import secrets
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import quote, unquote, urlencode, urlparse, urlunsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from flask import abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_
from werkzeug.utils import secure_filename

from payment_gateways import (
    create_efi_checkout_redirect,
    create_efi_pix_charge,
    create_mercadopago_checkout_redirect,
    create_mercadopago_pix_charge,
    fetch_efi_notification_payload,
)
from .models import (
    AccessInvite,
    BotBillingOrder,
    BotPlan,
    BotWorkspace,
    Category,
    Coupon,
    DiscordChannelCache,
    DiscordGuildCache,
    Order,
    PanelPublishJob,
    Product,
    SalesPanel,
    SalesPanelItem,
    SiteLog,
    User,
    db,
)
from .utils import (
    bool_setting,
    format_date_pt,
    format_long_date_pt,
    format_weekday_date_pt,
    generate_pix_payload,
    get_setting,
    log_site_event,
    money,
    order_status_label,
    parse_money_to_float,
    qr_code_data_uri,
    set_setting,
    slugify,
)


ORDER_ACTIONS = {
    "mark_paid_manual": {"from": {"awaiting_payment", "expired"}, "to": "paid_waiting_delivery", "message": "Pagamento manual confirmado pela equipe.", "event": "order.payment.manual_approved"},
    "mark_paid_auto": {"from": {"awaiting_payment", "expired"}, "to": "paid_waiting_delivery", "message": "Pagamento automÃ¡tico confirmado via gateway.", "event": "order.payment.gateway_confirmed"},
    "mark_delivered": {"from": {"paid_waiting_delivery"}, "to": "delivered_waiting_approval", "message": "Entrega manual registrada pela equipe.", "event": "order.fulfillment.delivered"},
    "approve": {"from": {"delivered_waiting_approval"}, "to": "completed", "message": "Pedido aprovado pela staff apÃ³s a entrega.", "event": "order.approved"},
    "cancel": {"from": {"awaiting_payment", "paid_waiting_delivery", "delivered_waiting_approval", "expired"}, "to": "canceled_manual", "message": "Pedido cancelado manualmente pela equipe.", "event": "order.canceled.manual"},
    "refund": {"from": {"paid_waiting_delivery", "delivered_waiting_approval", "completed"}, "to": "refunded_manual", "message": "Pedido reembolsado manualmente pela equipe.", "event": "order.refunded.manual"},
    "expire": {"from": {"awaiting_payment"}, "to": "expired", "message": "Pedido expirado manualmente para limpeza operacional.", "event": "order.expired.manual"},
}

PANEL_PERMISSIONS = {
    "view_admin_dashboard": "Ver dashboard",
    "manage_products": "Gerenciar produtos",
    "manage_categories": "Gerenciar categorias",
    "manage_panels": "Gerenciar painÃ©is",
    "manage_orders": "Gerenciar pedidos",
    "manage_coupons": "Gerenciar cupons",
    "manage_storefront": "Gerenciar branding e textos",
    "manage_payments": "Gerenciar pagamentos",
    "manage_discord": "Gerenciar Discord",
    "view_logs": "Ver logs",
    "manage_users": "Gerenciar usuÃ¡rios",
    "manage_invites": "Gerenciar convites",
}


def register_routes(app):
    @app.before_request
    def enforce_csrf():
        if request.method != "POST":
            return None
        if request.endpoint == "static":
            return None
        token = session.get("csrf_token", "")
        form_token = request.form.get("csrf_token", "")
        if not token or not form_token or token != form_token:
            abort(400)

    def save_uploaded_file(file_storage, folder, allowed_extensions):
        if not file_storage or not file_storage.filename:
            return ""
        filename = secure_filename(file_storage.filename)
        extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if extension not in allowed_extensions:
            return ""
        unique_name = f"{uuid.uuid4().hex}.{extension}"
        target_dir = os.path.join(app.config["UPLOAD_FOLDER"], folder)
        os.makedirs(target_dir, exist_ok=True)
        file_storage.save(os.path.join(target_dir, unique_name))
        return f"uploads/{folder}/{unique_name}"

    def normalize_asset_url(value):
        raw = str(value or "").strip()
        if not raw:
            return ""
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return ""
        safe_path = quote(unquote(parsed.path or ""), safe="/%._-~!$&'()*+,;=:@")
        safe_query = quote(unquote(parsed.query or ""), safe="=&%._-~!$'()*+,;:@/")
        return urlunsplit((parsed.scheme, parsed.netloc, safe_path, safe_query, parsed.fragment))

    def asset_src(value):
        normalized = normalize_asset_url(value)
        if normalized:
            return normalized
        raw = str(value or "").strip()
        if not raw:
            return ""
        return url_for("static", filename=raw)

    def normalize_discord_id(value):
        raw = str(value or "").strip()
        return raw if raw.isdigit() else ""

    def project_root_dir():
        return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

    def root_env_path():
        return os.path.join(project_root_dir(), ".env")

    def persist_root_env_value(key, value):
        env_path = root_env_path()
        desired_line = f"{key}={value}"
        existing_lines = []
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as env_file:
                existing_lines = env_file.read().splitlines()
        updated = False
        rewritten = []
        for line in existing_lines:
            if line.startswith(f"{key}="):
                rewritten.append(desired_line)
                updated = True
            else:
                rewritten.append(line)
        if not updated:
            rewritten.append(desired_line)
        with open(env_path, "w", encoding="utf-8") as env_file:
            env_file.write("\n".join(rewritten).rstrip() + "\n")

    def sync_primary_workspace_runtime(workspace):
        if not workspace or not workspace.is_primary:
            return
        token = (workspace.bot_token or "").strip()
        app.config["DISCORD_BOT_TOKEN"] = token
        persist_root_env_value("DISCORD_TOKEN", token)

    def primary_workspace_id():
        workspace = (
            BotWorkspace.query.filter(BotWorkspace.is_primary.is_(True))
            .order_by(BotWorkspace.updated_at.desc(), BotWorkspace.id.desc())
            .first()
        )
        return workspace.id if workspace else None

    def commit_with_integrity_error(error_message):
        try:
            db.session.commit()
            return True
        except IntegrityError:
            db.session.rollback()
            flash(error_message, "error")
            return False

    def resolve_asset_value(*, uploaded_path="", url_value="", existing_value="", clear_requested=False):
        if clear_requested:
            return ""
        normalized_url = normalize_asset_url(url_value)
        if uploaded_path:
            return uploaded_path
        if normalized_url:
            return normalized_url
        return existing_value

    @app.context_processor
    def inject_globals():
        cart = session.get("cart", {})
        csrf_token = session.setdefault("csrf_token", secrets.token_hex(16))
        return {
            "cart_count": sum(cart.values()),
            "store_name": get_setting("store_name", app.config["STORE_NAME"]),
            "manual_payment_notice": get_setting("manual_payment_notice"),
            "money": money,
            "content": get_setting,
            "order_status_label": order_status_label,
            "csrf_token": csrf_token,
            "panel_permissions": PANEL_PERMISSIONS,
            "normalize_asset_url": normalize_asset_url,
            "asset_src": asset_src,
            "discord_bot_ready_flag": discord_bot_ready(),
        }

    def role_required(*roles):
        def decorator(view):
            @wraps(view)
            @login_required
            def wrapped(*args, **kwargs):
                if not current_user.has_role(*roles):
                    flash("VocÃª nÃ£o tem permissÃ£o para acessar essa Ã¡rea.", "error")
                    return redirect(url_for("dashboard"))
                return view(*args, **kwargs)

            return wrapped

        return decorator

    def permission_required(permission):
        def decorator(view):
            @wraps(view)
            @login_required
            def wrapped(*args, **kwargs):
                if not current_user.can(permission):
                    flash("VocÃª nÃ£o tem permissÃ£o para acessar esta Ã¡rea.", "error")
                    return redirect(url_for("dashboard"))
                return view(*args, **kwargs)

            return wrapped

        return decorator

    def save_common_settings(fields):
        for field in fields:
            set_setting(field, request.form.get(field, "").strip())

    def safe_int(value, default=0):
        try:
            return int(str(value).strip() or default)
        except (TypeError, ValueError):
            return default

    def safe_float(value, default=0.0):
        try:
            return parse_money_to_float(value)
        except (TypeError, ValueError):
            return default

    def safe_datetime(value):
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None

    def normalize_hex_color(value, default="#5865F2"):
        raw = str(value or "").strip()
        if not raw:
            return default
        if not raw.startswith("#"):
            raw = f"#{raw}"
        if len(raw) != 7:
            return default
        try:
            int(raw[1:], 16)
        except ValueError:
            return default
        return raw.upper()

    def format_date_pt(date_value):
        months = ["jan.", "fev.", "mar.", "abr.", "maio", "jun.", "jul.", "ago.", "set.", "out.", "nov.", "dez."]
        return f"{date_value.day:02d} de {months[date_value.month - 1]}"

    def format_long_date_pt(date_value):
        months = [
            "janeiro",
            "fevereiro",
            "marÃ§o",
            "abril",
            "maio",
            "junho",
            "julho",
            "agosto",
            "setembro",
            "outubro",
            "novembro",
            "dezembro",
        ]
        return f"{date_value.day} de {months[date_value.month - 1]} de {date_value.year}"

    def format_weekday_date_pt(date_value):
        weekdays = [
            "segunda-feira",
            "terÃ§a-feira",
            "quarta-feira",
            "quinta-feira",
            "sexta-feira",
            "sÃ¡bado",
            "domingo",
        ]
        return f"{weekdays[date_value.weekday()]}, {format_long_date_pt(date_value)}"

    def month_diff(start_date, end_date):
        return max(0, (end_date.year - start_date.year) * 12 + (end_date.month - start_date.month))

    def build_chart_series(values, labels, formatter):
        width = 680
        viewbox_height = 220
        chart_height = 180
        baseline = chart_height - 8
        count = max(len(values), 1)
        max_value = max(values) if values else 0
        min_value = min(values) if values else 0
        spread = max(max_value - min_value, 1)
        step_x = width / max(count - 1, 1)
        points = []
        for index, value in enumerate(values or [0]):
            x = round(index * step_x, 2)
            normalized = (value - min_value) / spread
            y = round(baseline - (normalized * (chart_height - 36)), 2)
            points.append((x, y))
        line_path = " ".join(
            ("M" if index == 0 else "L") + f"{x},{y}"
            for index, (x, y) in enumerate(points)
        )
        area_path = f"{line_path} L{points[-1][0]},{baseline} L{points[0][0]},{baseline} Z"
        tick_indexes = sorted({0, max(count // 5, 1), max((count * 2) // 5, 1), max((count * 3) // 5, 1), max((count * 4) // 5, 1), count - 1})
        chart_points = [
            {
                "x": round((x / width) * 100, 2),
                "y": round((y / viewbox_height) * 100, 2),
                "label": format_weekday_date_pt(labels[index]),
                "value": formatter(values[index]),
            }
            for index, (x, y) in enumerate(points)
        ]
        return {
            "line_path": line_path,
            "area_path": area_path,
            "ticks": [{"x": points[index][0], "label": format_date_pt(labels[index])} for index in tick_indexes if index < len(points)],
            "points": chart_points,
        }

    def sorted_panel_products():
        product_items = []
        for raw_id in request.form.getlist("product_ids"):
            if not raw_id.isdigit():
                continue
            product_id = int(raw_id)
            sort_value = request.form.get(f"sort_order_{raw_id}", "0").strip()
            product_items.append(
                {
                    "product_id": product_id,
                    "sort_order": safe_int(sort_value, 0),
                    "label_override": request.form.get(f"label_override_{raw_id}", "").strip(),
                    "emoji": request.form.get(f"emoji_{raw_id}", "").strip(),
                }
            )
        product_items.sort(key=lambda item: (item["sort_order"], item["product_id"]))
        return product_items

    def product_metrics_snapshot(products, categories):
        return {
            "total": len(products),
            "active": sum(1 for product in products if product.is_active),
            "low_stock": sum(1 for product in products if product.is_active and 0 < product.stock <= 3),
            "out_of_stock": sum(1 for product in products if product.is_active and product.stock <= 0),
            "categories": len(categories),
        }

    def default_product_draft():
        return {
            "category_id": "",
            "name": "",
            "slug": "",
            "badge": "",
            "short_description": "",
            "description": "",
            "price": "",
            "stock": "",
            "is_featured": False,
            "is_active": True,
        }

    def load_product_draft():
        draft = default_product_draft()
        draft.update(session.get("product_wizard", {}))
        return draft

    def save_product_draft(draft):
        session["product_wizard"] = draft
        session.modified = True

    def clear_product_draft():
        session.pop("product_wizard", None)
        session.modified = True

    def apply_product_form(product):
        old_stock = product.stock
        category_id = safe_int(request.form.get("category_id"), product.category_id)
        if not db.session.get(Category, category_id):
            return False, "Selecione uma categoria valida para o produto.", old_stock, []
        product_name = request.form.get("name", "").strip()
        if not product_name:
            return False, "Informe um nome para o produto.", old_stock, []
        product.category_id = category_id
        product.name = product_name
        product.slug = slugify(request.form.get("slug", "").strip() or product.name)
        product.short_description = request.form.get("short_description", "").strip()
        product.description = request.form.get("description", "").strip()
        product.price = safe_float(request.form.get("price", 0), product.price)
        product.stock = safe_int(request.form.get("stock", 0), product.stock)
        product.badge = request.form.get("badge", "").strip()
        uploaded_image = save_uploaded_file(request.files.get("image_file"), "products", {"png", "jpg", "jpeg", "webp", "gif"})
        if request.form.get("clear_product_image"):
            product.image_url = ""
        elif uploaded_image:
            product.image_url = uploaded_image
        product.is_featured = bool(request.form.get("is_featured"))
        product.is_active = bool(request.form.get("is_active"))
        affected_panel_ids = [item.panel_id for item in product.panel_items]
        return True, "", old_stock, affected_panel_ids

    def run_order_action(order, action_name):
        action = ORDER_ACTIONS.get(action_name)
        if not action:
            return False, "Acao invalida."
        if order.status not in action["from"]:
            return False, "Esse pedido nÃ£o aceita essa transiÃ§Ã£o no estado atual."
        order.status = action["to"]
        extra_note = request.form.get("admin_notes", "").strip()
        if extra_note:
            order.admin_notes = extra_note
        log_site_event(action["event"], f"{action['message']} Pedido {order.payment_reference}.", level="warning" if action_name in {"cancel", "refund", "expire"} else "info", actor=current_user, order_id=order.id)
        return True, action["message"]

    def load_invite_or_none(token):
        if not token:
            return None
        invite = AccessInvite.query.filter_by(token=token, is_active=True).first()
        if not invite:
            return None
        if invite.expires_at and invite.expires_at < datetime.utcnow():
            return None
        if invite.used_by_user_id:
            return None
        return invite

    def active_bot_plans():
        return BotPlan.query.filter_by(is_active=True).order_by(BotPlan.sort_order.asc(), BotPlan.id.asc()).all()

    def user_workspaces(user=None):
        target_user = user or current_user
        if not getattr(target_user, "id", None):
            return []
        return (
            BotWorkspace.query.filter_by(owner_user_id=target_user.id)
            .order_by(BotWorkspace.is_primary.desc(), BotWorkspace.created_at.asc())
            .all()
        )

    def workspace_accessible_or_404(workspace_id):
        workspace = db.session.get(BotWorkspace, workspace_id)
        if not workspace:
            abort(404)
        if current_user.has_role("owner") or workspace.owner_user_id == current_user.id:
            return workspace
        abort(403)

    def build_workspace_summary(workspace):
        return {
            "workspace": workspace,
            "plan_name": workspace.plan.name if workspace.plan else "Sem plano",
            "status_label": {
                "active": "Ativo",
                "pending_payment": "Aguardando pagamento",
                "paused": "Pausado",
            }.get(workspace.status, workspace.status.replace("_", " ").capitalize()),
            "setup_label": {
                "ready": "Pronto para configurar",
                "incomplete": "ConfiguraÃ§Ã£o pendente",
            }.get(workspace.setup_state, workspace.setup_state.replace("_", " ").capitalize()),
        }

    def discord_oauth_ready():
        return all(
            [
                app.config.get("DISCORD_CLIENT_ID"),
                app.config.get("DISCORD_CLIENT_SECRET"),
                app.config.get("DISCORD_REDIRECT_URI"),
            ]
        )

    MERCADOPAGO_OAUTH_TARGETS = {
        "operation": {
            "prefix": "payments_mercadopago",
            "label": "pagamentos da operacao",
            "anchor": "#mercado-pago",
        },
        "saas": {
            "prefix": "saas_payments_mercadopago",
            "label": "assinaturas do sistema",
            "anchor": "#saas-gateways",
        },
    }

    def mercadopago_oauth_ready():
        return all(
            [
                app.config.get("MERCADOPAGO_CLIENT_ID"),
                app.config.get("MERCADOPAGO_CLIENT_SECRET"),
                app.config.get("MERCADOPAGO_REDIRECT_URI"),
            ]
        )

    def mercadopago_oauth_target(target):
        return MERCADOPAGO_OAUTH_TARGETS.get(str(target or "").strip().lower())

    def mercadopago_pkce_pair():
        code_verifier = secrets.token_urlsafe(72)
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("utf-8")).digest()
        ).rstrip(b"=").decode("utf-8")
        return code_verifier, code_challenge

    def mercadopago_authorize_url(*, state, code_challenge):
        params = {
            "client_id": app.config["MERCADOPAGO_CLIENT_ID"],
            "redirect_uri": app.config["MERCADOPAGO_REDIRECT_URI"],
            "response_type": "code",
            "platform_id": "mp",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"https://auth.mercadopago.com/authorization?{urlencode(params)}"

    def mercadopago_oauth_request(data):
        req_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/133.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        body = urlencode(data).encode("utf-8")
        request_obj = Request(
            "https://api.mercadopago.com/oauth/token",
            data=body,
            headers=req_headers,
            method="POST",
        )
        try:
            with urlopen(request_obj, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            error_body = ""
            try:
                error_body = exc.read().decode("utf-8")
            except Exception:
                error_body = ""
            raise ValueError(
                f"Mercado Pago OAuth falhou ({exc.code}). "
                f"Verifique as credenciais do aplicativo e o redirect URI. "
                f"Resposta: {error_body or exc.reason}"
            ) from exc

    def mercadopago_connection_info(prefix):
        access_token = get_setting(f"{prefix}_access_token")
        refresh_token = get_setting(f"{prefix}_refresh_token")
        collector_user_id = get_setting(f"{prefix}_collector_user_id")
        connected_at = get_setting(f"{prefix}_oauth_connected_at")
        public_key = get_setting(f"{prefix}_public_key")
        return {
            "connected": bool(access_token),
            "refresh_ready": bool(refresh_token),
            "collector_user_id": collector_user_id,
            "connected_at": connected_at,
            "public_key": public_key,
        }

    def save_mercadopago_connection(prefix, token_data):
        set_setting(f"{prefix}_enabled", "1")
        set_setting(f"{prefix}_access_token", str(token_data.get("access_token") or "").strip())
        set_setting(f"{prefix}_public_key", str(token_data.get("public_key") or "").strip())
        set_setting(f"{prefix}_refresh_token", str(token_data.get("refresh_token") or "").strip())
        set_setting(f"{prefix}_collector_user_id", str(token_data.get("user_id") or "").strip())
        set_setting(f"{prefix}_token_type", str(token_data.get("token_type") or "").strip())
        set_setting(f"{prefix}_scope", str(token_data.get("scope") or "").strip())
        set_setting(f"{prefix}_live_mode", "1" if token_data.get("live_mode") else "0")
        set_setting(f"{prefix}_oauth_connected_at", datetime.utcnow().isoformat(timespec="seconds"))

    def clear_mercadopago_connection(prefix):
        for suffix in (
            "enabled",
            "access_token",
            "public_key",
            "refresh_token",
            "collector_user_id",
            "token_type",
            "scope",
            "live_mode",
            "oauth_connected_at",
        ):
            set_setting(f"{prefix}_{suffix}", "")

    def discord_authorize_url(invite_token=""):
        params = {
            "client_id": app.config["DISCORD_CLIENT_ID"],
            "redirect_uri": app.config["DISCORD_REDIRECT_URI"],
            "response_type": "code",
            "scope": "identify email",
            "prompt": "consent",
        }
        if invite_token:
            params["state"] = invite_token
        return f"https://discord.com/api/oauth2/authorize?{urlencode(params)}"

    def discord_api_request(url, method="GET", data=None, headers=None):
        req_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/133.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
        req_headers.update(headers or {})
        body = None
        if data is not None:
            body = urlencode(data).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        request_obj = Request(url, data=body, headers=req_headers, method=method)
        try:
            with urlopen(request_obj, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            error_body = ""
            try:
                error_body = exc.read().decode("utf-8")
            except Exception:
                error_body = ""
            raise ValueError(
                f"Discord OAuth falhou ({exc.code}). "
                f"Verifique DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET e o redirect URI cadastrado. "
                f"Resposta: {error_body or exc.reason}"
            ) from exc

    def server_http_request(url, method="GET", data=None, headers=None):
        req_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/133.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
        req_headers.update(headers or {})
        body = None
        if data is not None:
            if isinstance(data, (dict, list)):
                body = json.dumps(data).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            else:
                body = data
        request_obj = Request(url, data=body, headers=req_headers, method=method)
        with urlopen(request_obj, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))

    def discord_bot_ready():
        return bool(app.config.get("DISCORD_BOT_TOKEN"))

    def discord_bot_request(path):
        if not discord_bot_ready():
            raise ValueError("O token do bot do Discord ainda nÃ£o foi configurado no servidor.")
        return server_http_request(
            f"https://discord.com/api/v10{path}",
            headers={"Authorization": f"Bot {app.config['DISCORD_BOT_TOKEN']}"},
        )

    def fetch_cached_guilds():
        query = DiscordGuildCache.query
        workspace_id = primary_workspace_id()
        if workspace_id is not None and hasattr(DiscordGuildCache, "workspace_id"):
            query = query.filter(
                or_(
                    DiscordGuildCache.workspace_id == workspace_id,
                    DiscordGuildCache.workspace_id.is_(None),
                )
            )
        guilds = [
            {"id": guild.guild_id, "name": guild.name}
            for guild in query.order_by(DiscordGuildCache.name.asc()).all()
            if str(guild.guild_id or "").strip()
        ]
        return guilds

    def fetch_cached_guild_text_channels(guild_id):
        if not guild_id or not str(guild_id).isdigit():
            return []
        query = DiscordChannelCache.query.filter_by(guild_id=str(guild_id))
        workspace_id = primary_workspace_id()
        if workspace_id is not None and hasattr(DiscordChannelCache, "workspace_id"):
            query = query.filter(
                or_(
                    DiscordChannelCache.workspace_id == workspace_id,
                    DiscordChannelCache.workspace_id.is_(None),
                )
            )
        channels = (
            query.filter(DiscordChannelCache.channel_type.in_([0, 5]))
            .order_by(DiscordChannelCache.position.asc(), DiscordChannelCache.name.asc())
            .all()
        )
        return [
            {"id": channel.channel_id, "name": channel.name}
            for channel in channels
            if str(channel.channel_id or "").strip()
        ]

    def fetch_bot_guilds():
        cached = fetch_cached_guilds()
        if cached:
            return cached
        try:
            payload = discord_bot_request("/users/@me/guilds")
        except Exception:
            return []
        guilds = []
        for guild in payload if isinstance(payload, list) else []:
            guild_id = str(guild.get("id") or "").strip()
            if guild_id:
                guilds.append({"id": guild_id, "name": str(guild.get("name") or guild_id)})
        guilds.sort(key=lambda item: item["name"].lower())
        return guilds

    def fetch_guild_text_channels(guild_id):
        if not guild_id or not str(guild_id).isdigit():
            return []
        cached = fetch_cached_guild_text_channels(guild_id)
        if cached:
            return cached
        try:
            payload = discord_bot_request(f"/guilds/{guild_id}/channels")
        except Exception:
            return []
        channels = []
        for channel in payload if isinstance(payload, list) else []:
            channel_type = int(channel.get("type", -1))
            if channel_type not in {0, 5}:
                continue
            channel_id = str(channel.get("id") or "").strip()
            if not channel_id:
                continue
            channels.append({"id": channel_id, "name": str(channel.get("name") or channel_id)})
        channels.sort(key=lambda item: item["name"].lower())
        return channels

    def queue_publish_job(panel_id, guild_id, channel_id):
        workspace_id = primary_workspace_id()
        pending = PanelPublishJob.query.filter_by(
            panel_id=panel_id,
            workspace_id=workspace_id,
            guild_id=str(guild_id),
            channel_id=str(channel_id),
            status="pending",
        ).first()
        if pending:
            return pending
        job = PanelPublishJob(
            panel_id=panel_id,
            workspace_id=workspace_id,
            requested_by_user_id=current_user.id if current_user.is_authenticated else None,
            guild_id=str(guild_id),
            channel_id=str(channel_id),
            status="pending",
        )
        db.session.add(job)
        return job

    def queue_panel_refresh_jobs(panel_ids, reason=""):
        panel_ids = [int(panel_id) for panel_id in panel_ids if str(panel_id).isdigit()]
        if not panel_ids:
            return 0
        workspace_id = primary_workspace_id()
        completed_query = PanelPublishJob.query.filter(
            PanelPublishJob.panel_id.in_(panel_ids),
            PanelPublishJob.status == "completed",
        )
        if workspace_id is not None and hasattr(PanelPublishJob, "workspace_id"):
            completed_query = completed_query.filter(
                or_(
                    PanelPublishJob.workspace_id == workspace_id,
                    PanelPublishJob.workspace_id.is_(None),
                )
            )
        completed_jobs = completed_query.order_by(PanelPublishJob.created_at.desc()).all()
        created = 0
        seen_pairs = set()
        for job in completed_jobs:
            key = (job.panel_id, job.guild_id, job.channel_id)
            if key in seen_pairs or not job.guild_id or not job.channel_id:
                continue
            seen_pairs.add(key)
            queued = queue_publish_job(job.panel_id, job.guild_id, job.channel_id)
            if queued.id is None:
                created += 1
        if created and reason:
            log_site_event(
                "panel.refresh_queued",
                f"{created} atualizacao(oes) de painel foram enfileiradas. Motivo: {reason}",
                actor=current_user if current_user.is_authenticated else None,
            )
        return created

    def mark_order_paid(order, provider_name, external_id="", payload=None):
        if not order:
            return False
        previous_status = order.status
        if order.status == "awaiting_payment":
            order.status = "paid_waiting_delivery"
        order.admin_notes = (
            f"Pagamento confirmado automaticamente via {provider_name}."
            + (f" ID externo: {external_id}" if external_id else "")
        )
        log_site_event(
            "order.payment.gateway_confirmed",
            f"Pedido {order.payment_reference} confirmado automaticamente via {provider_name}.",
            actor=None,
            order_id=order.id,
        )
        db.session.commit()
        return previous_status != order.status

    def platform_payment_settings():
        return {
            "mercadopago": {
                "enabled": bool_setting("saas_payments_mercadopago_enabled"),
                "access_token": get_setting("saas_payments_mercadopago_access_token"),
                "public_key": get_setting("saas_payments_mercadopago_public_key"),
                "webhook_secret": get_setting("saas_payments_mercadopago_webhook_secret"),
            },
            "efi": {
                "enabled": bool_setting("saas_payments_efi_enabled"),
                "client_id": get_setting("saas_payments_efi_client_id"),
                "client_secret": get_setting("saas_payments_efi_client_secret"),
                "certificate_path": get_setting("saas_payments_efi_certificate_path"),
                "sandbox": bool_setting("saas_payments_efi_sandbox", True),
            },
        }

    def available_platform_providers():
        settings = platform_payment_settings()
        providers = []
        if settings["mercadopago"]["enabled"] and settings["mercadopago"]["access_token"]:
            providers.append("mercadopago")
        if (
            settings["efi"]["enabled"]
            and settings["efi"]["client_id"]
            and settings["efi"]["client_secret"]
            and settings["efi"]["certificate_path"]
        ):
            providers.append("efi")
        return providers

    def generate_billing_reference():
        return f"BOT-{uuid.uuid4().hex[:12].upper()}"

    def latest_billing_order_for_workspace(workspace_id):
        return (
            BotBillingOrder.query.filter_by(workspace_id=workspace_id)
            .order_by(BotBillingOrder.created_at.desc(), BotBillingOrder.id.desc())
            .first()
        )

    def mark_billing_order_paid(billing_order, provider_name, external_id="", payload=None):
        if not billing_order:
            return False
        previous_status = billing_order.status
        billing_order.status = "approved"
        billing_order.provider_payment_id = external_id or billing_order.provider_payment_id
        if payload is not None:
            metadata = billing_order.metadata_payload()
            metadata["approved_payload"] = payload
            billing_order.set_metadata(metadata)
        if not billing_order.approved_at:
            billing_order.approved_at = datetime.utcnow()
        workspace = billing_order.workspace
        if workspace:
            workspace.status = "active"
            if workspace.setup_state not in {"ready", "incomplete"}:
                workspace.setup_state = "incomplete"
        log_site_event(
            "billing.approved",
            f"Assinatura {billing_order.external_reference} aprovada automaticamente via {provider_name}.",
            actor=None,
        )
        db.session.commit()
        return previous_status != billing_order.status

    def create_billing_checkout(billing_order, user, plan):
        provider = (billing_order.provider or "").strip().lower()
        settings = platform_payment_settings()
        description = f"Assinatura {plan.name} - {billing_order.workspace.name}"
        success_url = url_for("dashboard", _external=True)
        notification_url = url_for(
            "webhook_mercadopago" if provider == "mercadopago" else "webhook_efi",
            _external=True,
        )

        if provider == "mercadopago":
            access_token = settings["mercadopago"]["access_token"]
            if not access_token:
                raise ValueError("Mercado Pago da assinatura sem access token configurado.")
            result = create_mercadopago_checkout_redirect(
                access_token=access_token,
                title=description,
                amount=billing_order.amount,
                payer_email=user.email,
                external_reference=billing_order.external_reference,
                notification_url=notification_url,
                success_url=success_url,
            )
            billing_order.provider_payment_id = result.provider_payment_id
            billing_order.checkout_url = result.checkout_url
            metadata = billing_order.metadata_payload()
            metadata["checkout_provider"] = "mercadopago"
            metadata["checkout_payload"] = result.metadata
            billing_order.set_metadata(metadata)
            return result.checkout_url

        if provider == "efi":
            client_id = settings["efi"]["client_id"]
            client_secret = settings["efi"]["client_secret"]
            certificate_path = settings["efi"]["certificate_path"]
            if not client_id or not client_secret or not certificate_path:
                raise ValueError("EfÃ­ da assinatura sem credenciais completas.")
            result = create_efi_checkout_redirect(
                client_id=client_id,
                client_secret=client_secret,
                amount=billing_order.amount,
                title=description,
                external_reference=billing_order.external_reference,
                notification_url=notification_url,
                return_url=success_url,
                certificate_path=certificate_path,
                sandbox=settings["efi"]["sandbox"],
            )
            billing_order.provider_payment_id = result.provider_payment_id
            billing_order.checkout_url = result.checkout_url
            metadata = billing_order.metadata_payload()
            metadata["checkout_provider"] = "efi"
            metadata["checkout_payload"] = result.metadata
            billing_order.set_metadata(metadata)
            return result.checkout_url

        raise ValueError("Provedor de assinatura invÃ¡lido.")

    def create_gateway_charge_for_order(order):
        description = f"Pedido {order.payment_reference} - LucSky Store"
        if order.payment_method == "mercadopago" and bool_setting("payments_mercadopago_enabled"):
            access_token = get_setting("payments_mercadopago_access_token")
            if not access_token:
                raise ValueError("Mercado Pago ativado sem access token configurado.")
            charge = create_mercadopago_pix_charge(
                access_token=access_token,
                amount=order.total_amount,
                description=description,
                payer_email=order.customer_email,
                external_reference=order.payment_reference,
            )
            order.provider_payment_id = charge.provider_payment_id
            order.payment_payload = charge.qr_code
            order.payment_qr_code_base64 = charge.qr_code_base64
            order.payment_ticket_url = charge.ticket_url
            return charge

        if order.payment_method == "efi" and bool_setting("payments_efi_enabled"):
            client_id = get_setting("payments_efi_client_id")
            client_secret = get_setting("payments_efi_client_secret")
            pix_key = get_setting("payments_efi_pix_key")
            certificate_path = get_setting("payments_efi_certificate_path")
            sandbox = bool_setting("payments_efi_sandbox", True)
            if not client_id or not client_secret or not pix_key or not certificate_path:
                raise ValueError("EfÃ­ ativada sem credenciais/certificado completos.")
            charge = create_efi_pix_charge(
                client_id=client_id,
                client_secret=client_secret,
                pix_key=pix_key,
                amount=order.total_amount,
                txid=order.payment_reference,
                payer_message=description,
                certificate_path=certificate_path,
                sandbox=sandbox,
            )
            order.provider_payment_id = charge.provider_payment_id
            order.payment_payload = charge.qr_code
            order.payment_qr_code_base64 = charge.qr_code_base64
            order.payment_ticket_url = charge.ticket_url
            return charge

        return None

    @app.route("/")
    def home():
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        stats = {
            "products": Product.query.filter_by(is_deleted=False).count(),
            "panels": SalesPanel.query.count(),
            "orders": Order.query.count(),
            "users": User.query.count(),
            "workspaces": BotWorkspace.query.count(),
        }
        return render_template(
            "home.html",
            title="Sistema de bots",
            stats=stats,
            plans=active_bot_plans(),
            hero_title="Central de bots para vender no Discord com a sua marca",
            hero_subtitle="Assine um plano, conecte o token do seu bot e personalize toda a operaÃ§Ã£o sem depender de um sistema improvisado.",
            hero_media_mode=get_setting("hero_media_mode", "text"),
            hero_image_path=get_setting("hero_image_path"),
            hero_video_path=get_setting("hero_video_path"),
        )

    @app.route("/planos")
    def plans():
        stats = {
            "bots": BotWorkspace.query.count(),
            "plans": BotPlan.query.filter_by(is_active=True).count(),
            "orders": Order.query.count(),
        }
        return render_template(
            "plans.html",
            title="Assinaturas",
            plans=active_bot_plans(),
            stats=stats,
            enabled_platform_providers=available_platform_providers(),
        )

    @app.route("/catalogo")
    def catalog():
        flash("A vitrine publica foi desativada. Este site agora funciona como painel administrativo do bot.", "warning")
        return redirect(url_for("home"))

    @app.route("/produto/<slug>")
    def product_detail(slug):
        flash("A vitrine publica foi desativada. Gerencie os produtos pelo painel do bot.", "warning")
        return redirect(url_for("home"))

    @app.post("/carrinho/adicionar/<int:product_id>")
    def add_to_cart(product_id):
        product = db.session.get(Product, product_id)
        if not product or not product.is_active:
            flash("Produto nÃ£o encontrado.", "error")
            return redirect(url_for("home"))
        flash("O carrinho publico foi desativado. Abra a compra diretamente pelo painel publicado no Discord.", "warning")
        return redirect(url_for("home"))

    @app.post("/carrinho/atualizar/<int:product_id>")
    def update_cart(product_id):
        flash("O carrinho publico foi desativado. Use o fluxo de compra do Discord.", "warning")
        return redirect(url_for("home"))

    @app.post("/carrinho/cupom")
    def apply_coupon():
        flash("Os cupons do site publico foram desativados. A aplicacao agora acontece dentro do carrinho do Discord.", "warning")
        return redirect(url_for("home"))

    @app.route("/carrinho")
    def cart():
        flash("O carrinho publico foi desativado. O fluxo principal agora acontece no Discord.", "warning")
        return redirect(url_for("home"))

    @app.route("/cadastro", methods=["GET", "POST"])
    def register():
        invite = load_invite_or_none(request.args.get("invite", "").strip())
        if not invite:
            flash("Cadastro fechado. Use um link de convite gerado pelo owner.", "error")
            return redirect(url_for("login"))
        return redirect(url_for("login", invite=invite.token))

    @app.route("/login")
    def login():
        invite_token = request.args.get("invite", "").strip()
        invite = load_invite_or_none(invite_token)
        if invite_token and not invite:
            flash("Convite invalido ou expirado.", "error")
            return redirect(url_for("login"))
        return render_template(
            "login.html",
            title="Entrar",
            invite=invite,
            discord_oauth_ready=discord_oauth_ready(),
            discord_login_url=discord_authorize_url(invite.token if invite else ""),
        )

    @app.get("/auth/discord")
    def discord_login():
        if not discord_oauth_ready():
            flash("Discord OAuth ainda nÃ£o foi configurado no servidor.", "error")
            return redirect(url_for("login"))
        invite_token = request.args.get("invite", "").strip()
        invite = load_invite_or_none(invite_token) if invite_token else None
        if invite_token and not invite:
            flash("Convite invalido ou expirado.", "error")
            return redirect(url_for("login"))
        return redirect(discord_authorize_url(invite.token if invite else ""))

    @app.get("/auth/discord/callback")
    def discord_callback():
        if not discord_oauth_ready():
            flash("Discord OAuth ainda nÃ£o foi configurado no servidor.", "error")
            return redirect(url_for("login"))
        code = request.args.get("code", "").strip()
        invite_token = request.args.get("state", "").strip()
        if not code:
            flash("Discord nÃ£o retornou um cÃ³digo de autorizaÃ§Ã£o vÃ¡lido.", "error")
            return redirect(url_for("login"))

        try:
            token_data = discord_api_request(
                "https://discord.com/api/oauth2/token",
                method="POST",
                data={
                    "client_id": app.config["DISCORD_CLIENT_ID"],
                    "client_secret": app.config["DISCORD_CLIENT_SECRET"],
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": app.config["DISCORD_REDIRECT_URI"],
                },
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("login"))
        access_token = token_data.get("access_token", "")
        if not access_token:
            flash("NÃ£o foi possÃ­vel autenticar via Discord.", "error")
            return redirect(url_for("login"))

        try:
            profile = discord_api_request(
                "https://discord.com/api/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("login"))
        discord_id = str(profile.get("id", "")).strip()
        email = (profile.get("email", "") or "").strip().lower()
        display_name = (profile.get("global_name") or profile.get("username") or "Discord User").strip()
        username = (profile.get("username") or "").strip()
        avatar = (profile.get("avatar") or "").strip()
        avatar_url = f"https://cdn.discordapp.com/avatars/{discord_id}/{avatar}.pngsize=256" if discord_id and avatar else ""

        user = User.query.filter_by(discord_id=discord_id).first() if discord_id else None
        if not user and email:
            owner_email = os.getenv("OWNER_EMAIL", "owner@example.com").strip().lower()
            candidate = User.query.filter_by(email=email).first()
            if candidate and (candidate.role == "owner" or email == owner_email or invite_token):
                user = candidate

        if not user:
            invite = load_invite_or_none(invite_token)
            if invite and invite.email and invite.email.strip().lower() != email:
                flash("Este convite foi gerado para outro email do Discord.", "error")
                return redirect(url_for("login"))
            role = invite.role if invite else "customer"
            permissions = invite.permission_set() if invite else set()
            user = User(
                name=display_name,
                email=email or f"{discord_id}@discord.local",
                role=role or "customer",
                discord_id=discord_id,
                discord_username=username,
                discord_avatar=avatar_url,
            )
            user.set_password(secrets.token_urlsafe(32))
            user.set_permissions(permissions)
            db.session.add(user)
            db.session.flush()
            if invite:
                invite.used_by_user_id = user.id
                invite.is_active = False
                log_site_event("user.registered.discord.invite", f"Nova conta Discord criada para {user.email} via convite.", actor=user)
            else:
                log_site_event("user.registered.discord.customer", f"Nova conta de cliente criada para {user.email}.", actor=user)
        else:
            if not user.is_active_user:
                flash("Conta desativada. Fale com o owner da loja.", "error")
                return redirect(url_for("login"))
            user.discord_id = discord_id
            user.discord_username = username
            user.discord_avatar = avatar_url
            if display_name:
                user.name = display_name

        db.session.commit()
        login_user(user)
        flash("Login com Discord realizado com sucesso.", "success")
        return redirect(url_for("dashboard"))

    @app.get("/auth/mercadopago/connect/<target>")
    @permission_required("manage_payments")
    def mercadopago_connect(target):
        oauth_target = mercadopago_oauth_target(target)
        if not oauth_target:
            abort(404)
        if not mercadopago_oauth_ready():
            flash("Mercado Pago OAuth ainda nao foi configurado no servidor.", "error")
            return redirect(url_for("owner_payments"))
        state = secrets.token_urlsafe(24)
        code_verifier, code_challenge = mercadopago_pkce_pair()
        session["mercadopago_oauth_state"] = state
        session["mercadopago_oauth_target"] = target
        session["mercadopago_oauth_code_verifier"] = code_verifier
        return redirect(mercadopago_authorize_url(state=state, code_challenge=code_challenge))

    @app.get("/auth/mercadopago/callback")
    @permission_required("manage_payments")
    def mercadopago_callback():
        if not mercadopago_oauth_ready():
            flash("Mercado Pago OAuth ainda nao foi configurado no servidor.", "error")
            return redirect(url_for("owner_payments"))

        error = str(request.args.get("error", "") or "").strip()
        if error:
            error_description = str(request.args.get("error_description", "") or "").strip()
            flash(
                f"Mercado Pago nao autorizou a conexao. {error_description or error}",
                "error",
            )
            return redirect(url_for("owner_payments"))

        code = str(request.args.get("code", "") or "").strip()
        state = str(request.args.get("state", "") or "").strip()
        expected_state = str(session.pop("mercadopago_oauth_state", "") or "").strip()
        target = str(session.pop("mercadopago_oauth_target", "") or "").strip()
        code_verifier = str(session.pop("mercadopago_oauth_code_verifier", "") or "").strip()
        oauth_target = mercadopago_oauth_target(target)
        if not oauth_target or not code or not state or not expected_state or state != expected_state:
            flash("Mercado Pago nao retornou uma autorizacao valida para concluir a conexao.", "error")
            return redirect(url_for("owner_payments"))

        try:
            token_data = mercadopago_oauth_request(
                {
                    "client_id": app.config["MERCADOPAGO_CLIENT_ID"],
                    "client_secret": app.config["MERCADOPAGO_CLIENT_SECRET"],
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": app.config["MERCADOPAGO_REDIRECT_URI"],
                    "state": state,
                    "code_verifier": code_verifier,
                }
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("owner_payments"))

        access_token = str(token_data.get("access_token") or "").strip()
        if not access_token:
            flash("Mercado Pago nao retornou um access token valido para concluir a conexao.", "error")
            return redirect(url_for("owner_payments"))

        save_mercadopago_connection(oauth_target["prefix"], token_data)
        log_site_event(
            "payments.mercadopago.connected",
            f"Conta do Mercado Pago conectada via OAuth para {oauth_target['label']}.",
            actor=current_user,
        )
        db.session.commit()
        flash(
            f"Conta do Mercado Pago conectada com sucesso para {oauth_target['label']}.",
            "success",
        )
        return redirect(f"{url_for('owner_payments')}{oauth_target['anchor']}")

    @app.post("/auth/mercadopago/disconnect/<target>")
    @permission_required("manage_payments")
    def mercadopago_disconnect(target):
        oauth_target = mercadopago_oauth_target(target)
        if not oauth_target:
            abort(404)
        clear_mercadopago_connection(oauth_target["prefix"])
        log_site_event(
            "payments.mercadopago.disconnected",
            f"Conexao OAuth do Mercado Pago removida de {oauth_target['label']}.",
            actor=current_user,
        )
        db.session.commit()
        flash(
            f"Conexao do Mercado Pago removida de {oauth_target['label']}.",
            "success",
        )
        return redirect(f"{url_for('owner_payments')}{oauth_target['anchor']}")

    @app.post("/logout")
    @login_required
    def logout():
        logout_user()
        flash("Sessao encerrada.", "success")
        return redirect(url_for("home"))

    @app.route("/webhooks/mercadopago", methods=["GET", "POST", "PUT", "PATCH", "OPTIONS", "HEAD"])
    def webhook_mercadopago():
        try:
            if request.method in {"GET", "HEAD", "OPTIONS"}:
                return jsonify({"ok": True, "status": "ready"}), 200
            if not (bool_setting("payments_mercadopago_enabled") or bool_setting("saas_payments_mercadopago_enabled")):
                return jsonify({"ok": True, "ignored": True, "reason": "mercadopago_disabled"}), 200

            payload = request.get_json(silent=True) or {}
            event_type = str(payload.get("type") or payload.get("topic") or "").strip().lower()
            data_block = payload.get("data") or {}
            resource_id = str(data_block.get("id") or payload.get("id") or "").strip()
            if not resource_id:
                return jsonify({"ok": True, "ignored": True}), 200

            if event_type not in {"payment", "merchant_order"}:
                return jsonify({"ok": True, "ignored": True}), 200

            payment_data = None
            tokens = [
                get_setting("saas_payments_mercadopago_access_token"),
                get_setting("payments_mercadopago_access_token"),
            ]
            for access_token in [token for token in tokens if token]:
                try:
                    payment_data = server_http_request(
                        f"https://api.mercadopago.com/v1/payments/{resource_id}",
                        headers={"Authorization": f"Bearer {access_token}"},
                    )
                    break
                except Exception:
                    continue
            if not payment_data:
                return jsonify({"ok": True, "status": "payment_lookup_failed"}), 200

            payment_status = str(payment_data.get("status") or "").strip().lower()
            external_reference = str(payment_data.get("external_reference") or "").strip()
            if payment_status != "approved" or not external_reference:
                return jsonify({"ok": True, "status": payment_status}), 200

            order = Order.query.filter_by(payment_reference=external_reference).first()
            if order:
                changed = mark_order_paid(order, "Mercado Pago", external_id=resource_id, payload=payment_data)
                return jsonify({"ok": True, "changed": changed, "order": order.payment_reference})

            billing_order = BotBillingOrder.query.filter_by(external_reference=external_reference).first()
            if billing_order:
                changed = mark_billing_order_paid(billing_order, "Mercado Pago", external_id=resource_id, payload=payment_data)
                return jsonify({"ok": True, "changed": changed, "billing_order": billing_order.external_reference})

            return jsonify({"ok": True, "status": "reference_not_found"}), 200
        except Exception as exc:
            app.logger.exception("Falha ao processar webhook do Mercado Pago")
            return jsonify({"ok": True, "ignored": True, "reason": str(exc)[:160]}), 200

    def process_efi_webhook():
        if not (bool_setting("payments_efi_enabled") or bool_setting("saas_payments_efi_enabled")):
            return jsonify({"ok": True, "ignored": True, "reason": "efi_disabled"}), 200

        payload = request.get_json(silent=True) or {}
        pix_entries = payload.get("pix") or []
        if not isinstance(pix_entries, list):
            pix_entries = []

        changed_orders = []
        changed_billings = []
        for pix_entry in pix_entries:
            txid = str(pix_entry.get("txid") or "").strip()
            amount = parse_money_to_float((pix_entry.get("valor") or {}).get("original"))
            if not txid:
                continue
            order = Order.query.filter_by(payment_reference=txid).first()
            if not order:
                continue
            if amount and abs(order.total_amount - amount) > 0.01:
                continue
            changed = mark_order_paid(order, "EfÃ­", external_id=txid, payload=pix_entry)
            if changed:
                changed_orders.append(order.payment_reference)

        notification_token = (
            str(payload.get("notification") or payload.get("notificationToken") or request.args.get("notification", "")).strip()
        )
        if notification_token:
            credential_sets = [
                {
                    "client_id": get_setting("saas_payments_efi_client_id"),
                    "client_secret": get_setting("saas_payments_efi_client_secret"),
                    "certificate_path": get_setting("saas_payments_efi_certificate_path"),
                    "sandbox": bool_setting("saas_payments_efi_sandbox", True),
                },
                {
                    "client_id": get_setting("payments_efi_client_id"),
                    "client_secret": get_setting("payments_efi_client_secret"),
                    "certificate_path": get_setting("payments_efi_certificate_path"),
                    "sandbox": bool_setting("payments_efi_sandbox", True),
                },
            ]
            notification_payload = None
            for creds in credential_sets:
                if not creds["client_id"] or not creds["client_secret"] or not creds["certificate_path"]:
                    continue
                try:
                    notification_payload = fetch_efi_notification_payload(
                        client_id=creds["client_id"],
                        client_secret=creds["client_secret"],
                        notification_token=notification_token,
                        certificate_path=creds["certificate_path"],
                        sandbox=creds["sandbox"],
                    )
                    if notification_payload:
                        break
                except Exception:
                    continue

            notification_items = []
            if isinstance(notification_payload, dict):
                for key in ("data", "items", "notifications"):
                    raw_items = notification_payload.get(key)
                    if isinstance(raw_items, list):
                        notification_items = raw_items
                        break

            for item in notification_items:
                if not isinstance(item, dict):
                    continue
                event = item.get("data") if isinstance(item.get("data"), dict) else item
                status = str(
                    event.get("status")
                    or event.get("payment_status")
                    or event.get("pixStatus")
                    or ""
                ).strip().lower()
                if status and status not in {"approved", "paid", "succeeded", "concluded"}:
                    continue
                custom_reference = str(
                    event.get("custom_id")
                    or event.get("customId")
                    or event.get("external_reference")
                    or event.get("txid")
                    or ""
                ).strip()
                provider_payment_id = str(event.get("payment_token") or event.get("id") or custom_reference).strip()
                if not custom_reference:
                    continue
                billing_order = BotBillingOrder.query.filter_by(external_reference=custom_reference).first()
                if billing_order:
                    changed = mark_billing_order_paid(billing_order, "EfÃ­", external_id=provider_payment_id, payload=event)
                    if changed:
                        changed_billings.append(billing_order.external_reference)
                    continue
                order = Order.query.filter_by(payment_reference=custom_reference).first()
                if order:
                    changed = mark_order_paid(order, "EfÃ­", external_id=provider_payment_id, payload=event)
                    if changed:
                        changed_orders.append(order.payment_reference)

        return jsonify({"ok": True, "changed_orders": changed_orders, "changed_billings": changed_billings})

    @app.route("/webhooks/efi", methods=["GET", "POST"])
    def webhook_efi():
        if request.method == "GET":
            return jsonify({"ok": True, "status": "ready"}), 200
        return process_efi_webhook()

    @app.route("/webhooks/efi/pix", methods=["GET", "POST"])
    def webhook_efi_pix():
        if request.method == "GET":
            return jsonify({"ok": True, "status": "ready"}), 200
        return process_efi_webhook()

    @app.route("/checkout", methods=["GET", "POST"])
    @login_required
    def checkout():
        flash("O checkout publico foi desativado. Os pedidos devem ser iniciados pelo bot no Discord.", "warning")
        return redirect(url_for("dashboard"))

    @app.route("/pagamento/<int:order_id>")
    @login_required
    def payment_page(order_id):
        order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
        pix_key = get_setting("pix_key")
        payload = order.payment_payload or None
        qr_code_uri = None
        if order.payment_qr_code_base64:
            qr_code_uri = f"data:image/png;base64,{order.payment_qr_code_base64}"
        elif payload and order.payment_method in {"mercadopago", "efi"}:
            qr_code_uri = qr_code_data_uri(payload)
        elif pix_key:
            payload = generate_pix_payload(
                pix_key=pix_key,
                amount=order.total_amount,
                merchant_name=get_setting("pix_holder_name", "LUCSKY STORE") or "LUCSKY STORE",
                txid=order.payment_reference,
            )
            qr_code_uri = qr_code_data_uri(payload)

        return render_template(
            "payment.html",
            order=order,
            payload=payload,
            qr_code_uri=qr_code_uri,
            payment_link=url_for("payment_page", order_id=order.id, _external=True),
            pix_key=pix_key,
            expire_minutes=get_setting("orders_expire_minutes", "9"),
        )

    @app.route("/painel")
    @login_required
    def dashboard():
        orders = Order.query.filter_by(user_id=current_user.id).order_by(Order.created_at.desc()).all()
        workspaces = user_workspaces(current_user)
        workspace_summaries = [build_workspace_summary(workspace) for workspace in workspaces]
        active_workspaces = [item for item in workspace_summaries if item["workspace"].status == "active"]
        pending_workspaces = [item for item in workspace_summaries if item["workspace"].status == "pending_payment"]
        ready_workspaces = [item for item in workspace_summaries if item["workspace"].setup_state == "ready"]
        primary_workspace = next((item["workspace"] for item in workspace_summaries if item["workspace"].is_primary), workspaces[0] if workspaces else None)
        billing_orders = {}
        for workspace in workspaces:
            latest_order = latest_billing_order_for_workspace(workspace.id)
            if latest_order:
                billing_orders[workspace.id] = latest_order
        return render_template(
            "dashboard.html",
            title="Central de bots",
            orders=orders,
            plans=active_bot_plans(),
            workspaces=workspaces,
            workspace_summaries=workspace_summaries,
            owner_has_admin=current_user.can("view_admin_dashboard"),
            primary_workspace=primary_workspace,
            billing_orders=billing_orders,
            enabled_platform_providers=available_platform_providers(),
            metrics={
                "total": len(workspaces),
                "active": len(active_workspaces),
                "pending": len(pending_workspaces),
                "ready": len(ready_workspaces),
            },
        )

    @app.post("/painel/bots/criar")
    @login_required
    def create_workspace():
        plan_id = safe_int(request.form.get("plan_id"), 0)
        plan = db.session.get(BotPlan, plan_id)
        if not plan or not plan.is_active:
            flash("Plano invÃ¡lido para criar um novo bot.", "error")
            return redirect(url_for("dashboard"))

        provider = (request.form.get("provider", "") or "").strip().lower()
        enabled_platform_providers = available_platform_providers()
        if not current_user.has_role("owner") and provider not in enabled_platform_providers:
            flash("Escolha um provedor automÃ¡tico vÃ¡lido para concluir a assinatura.", "error")
            return redirect(url_for("plans"))

        base_name = request.form.get("workspace_name", "").strip() or f"{plan.name} Bot"
        base_slug = slugify(base_name) or f"bot-{uuid.uuid4().hex[:8]}"
        final_slug = base_slug
        counter = 2
        while BotWorkspace.query.filter_by(slug=final_slug).first():
            final_slug = f"{base_slug}-{counter}"
            counter += 1

        workspace = BotWorkspace(
            owner_user_id=current_user.id,
            current_plan_id=plan.id,
            name=base_name,
            slug=final_slug,
            description=f"InstÃ¢ncia criada a partir do plano {plan.name}.",
            status="active" if current_user.has_role("owner") else "pending_payment",
            billing_cycle="monthly",
            monthly_price=plan.monthly_price,
            store_name=base_name,
            bot_display_name=base_name,
            setup_state="incomplete",
            is_primary=False,
        )
        db.session.add(workspace)
        db.session.flush()

        billing_order = None
        if not current_user.has_role("owner"):
            billing_order = BotBillingOrder(
                user_id=current_user.id,
                workspace_id=workspace.id,
                plan_id=plan.id,
                provider=provider,
                status="pending",
                amount=plan.monthly_price,
                external_reference=generate_billing_reference(),
            )
            db.session.add(billing_order)

        db.session.commit()
        log_site_event(
            "workspace.created",
            f"Novo bot criado na central: {workspace.name} ({plan.name}).",
            actor=current_user,
        )
        if billing_order:
            try:
                checkout_url = create_billing_checkout(billing_order, current_user, plan)
                db.session.commit()
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("dashboard"))
            flash("Assinatura iniciada. Conclua o pagamento no provedor escolhido para liberar o bot automaticamente.", "success")
            return redirect(checkout_url)

        flash("Bot criado na sua central. Agora ajuste o token, nome e identidade visual.", "success")
        return redirect(url_for("workspace_settings", workspace_id=workspace.id))

    @app.get("/painel/assinaturas/<int:billing_order_id>/continuar")
    @login_required
    def continue_billing_checkout(billing_order_id):
        billing_order = BotBillingOrder.query.filter_by(id=billing_order_id, user_id=current_user.id).first_or_404()
        if billing_order.status == "approved":
            flash("Esse pagamento já foi aprovado e o bot já está liberado na sua central.", "success")
            return redirect(url_for("workspace_settings", workspace_id=billing_order.workspace_id))
        if billing_order.checkout_url:
            return redirect(billing_order.checkout_url)
        flash("Ainda não foi possível gerar o link de pagamento dessa assinatura.", "warning")
        return redirect(url_for("dashboard"))

    @app.route("/painel/bots/<int:workspace_id>/configurar", methods=["GET", "POST"])
    @login_required
    def workspace_settings(workspace_id):
        workspace = workspace_accessible_or_404(workspace_id)
        billing_order = latest_billing_order_for_workspace(workspace.id)
        workspace_locked = not current_user.has_role("owner") and workspace.status == "pending_payment"
        if request.method == "POST":
            if workspace_locked:
                flash("Esse bot ainda estÃ¡ aguardando a aprovaÃ§Ã£o do pagamento da assinatura.", "warning")
                return redirect(url_for("workspace_settings", workspace_id=workspace.id))
            workspace.name = request.form.get("name", "").strip() or workspace.name
            workspace.slug = slugify(request.form.get("slug", "").strip() or workspace.name)
            workspace.description = request.form.get("description", "").strip()
            workspace.store_name = request.form.get("store_name", "").strip() or workspace.name
            workspace.bot_display_name = request.form.get("bot_display_name", "").strip() or workspace.store_name
            workspace.bot_token = request.form.get("bot_token", "").strip()
            workspace.application_id = normalize_discord_id(request.form.get("application_id", ""))
            workspace.support_url = request.form.get("support_url", "").strip()
            workspace.brand_logo_url = normalize_asset_url(request.form.get("brand_logo_url", ""))
            workspace.hero_banner_url = normalize_asset_url(request.form.get("hero_banner_url", ""))
            workspace.notes = request.form.get("notes", "").strip()
            workspace.setup_state = "ready" if workspace.bot_token.strip() else "incomplete"
            if not commit_with_integrity_error("Não foi possível salvar esse bot. Revise o nome ou slug e tente novamente."):
                return redirect(url_for("workspace_settings", workspace_id=workspace.id))
            sync_primary_workspace_runtime(workspace)
            log_site_event(
                "workspace.updated",
                f"Configurações do bot {workspace.name} foram atualizadas.",
                actor=current_user,
            )
            flash("Configurações do bot salvas.", "success")
            return redirect(url_for("workspace_settings", workspace_id=workspace.id))

        return render_template(
            "workspace_settings.html",
            title=f"Configurar {workspace.name}",
            workspace=workspace,
            billing_order=billing_order,
            workspace_locked=workspace_locked,
        )

    @app.route("/painel/admin")
    @permission_required("view_admin_dashboard")
    def admin_dashboard():
        orders = Order.query.order_by(Order.created_at.asc()).all()
        recent_logs = SiteLog.query.order_by(SiteLog.created_at.desc()).limit(6).all()
        today = datetime.utcnow().date()
        first_order_date = orders[0].created_at.date() if orders else today
        labels = []
        current_day = first_order_date
        while current_day <= today:
            labels.append(current_day)
            current_day += timedelta(days=1)
        if not labels:
            labels = [today]

        revenue_by_day = defaultdict(float)
        sales_by_day = defaultdict(int)
        customers_by_day = defaultdict(set)
        for order in orders:
            order_day = order.created_at.date()
            revenue_by_day[order_day] += float(order.total_amount or 0)
            sales_by_day[order_day] += 1
            customer_key = (order.discord_user_id or order.customer_email or order.customer_name or "").strip().lower()
            if customer_key:
                customers_by_day[order_day].add(customer_key)

        revenue_values = [round(revenue_by_day[day], 2) for day in labels]
        sales_values = [sales_by_day[day] for day in labels]
        avg_ticket_values = [
            round((revenue_by_day[day] / sales_by_day[day]), 2) if sales_by_day[day] else 0
            for day in labels
        ]
        cumulative_customers = []
        seen_customers = set()
        for day in labels:
            seen_customers.update(customers_by_day[day])
            cumulative_customers.append(len(seen_customers))

        total_revenue = round(sum(revenue_values), 2)
        total_sales = sum(sales_values)
        average_ticket = round((total_revenue / total_sales), 2) if total_sales else 0
        total_customers = len(seen_customers)
        months_together = month_diff(first_order_date, today)

        dashboard_cards = [
            {
                "title": "Faturamento total",
                "description": "Este Ã© o seu relatÃ³rio de faturamento total, aqui vocÃª pode ver o ganho de cada dia.",
                "value": money(total_revenue),
                "suffix": "",
                "icon": "$",
                "tooltip_label": "Faturamento",
                "chart": build_chart_series(revenue_values, labels, money),
            },
            {
                "title": "Vendas totais",
                "description": "Aqui vocÃª pode ver quantas vendas foram feitas em cada dia.",
                "value": str(total_sales),
                "suffix": "vendas",
                "icon": "$",
                "tooltip_label": "Vendas",
                "chart": build_chart_series(sales_values, labels, lambda value: str(int(value))),
            },
            {
                "title": "Ticket mÃ©dio",
                "description": "O ticket mÃ©dio consiste no faturamento mÃ©dio por cada venda.",
                "value": money(average_ticket),
                "suffix": "",
                "icon": "$",
                "tooltip_label": "Ticket mÃ©dio",
                "chart": build_chart_series(avg_ticket_values, labels, money),
            },
            {
                "title": "Clientes",
                "description": "Veja quantos clientes compraram na sua loja.",
                "value": str(total_customers),
                "suffix": "clientes",
                "icon": "o",
                "tooltip_label": "Clientes",
                "chart": build_chart_series(cumulative_customers, labels, lambda value: str(int(value))),
            },
        ]

        return render_template(
            "admin/dashboard.html",
            dashboard_cards=dashboard_cards,
            first_order_date=first_order_date,
            first_order_date_label=format_long_date_pt(first_order_date),
            months_together=months_together,
            recent_logs=recent_logs,
        )

    @app.route("/painel/admin/produtos")
    @permission_required("manage_products")
    def admin_products():
        products = Product.query.filter_by(is_deleted=False).order_by(Product.created_at.desc()).all()
        categories = Category.query.order_by(Category.name.asc()).all()
        product_metrics = product_metrics_snapshot(products, categories)
        return render_template(
            "admin/products.html",
            products=products,
            categories=categories,
            product_metrics=product_metrics,
        )

    @app.route("/painel/admin/produtos/novo", methods=["GET", "POST"])
    @permission_required("manage_products")
    def admin_product_create():
        categories = Category.query.order_by(Category.name.asc()).all()
        if not categories:
            flash("Crie ao menos uma categoria antes de adicionar produtos.", "error")
            return redirect(url_for("admin_categories"))

        step = max(1, min(safe_int(request.args.get("step"), 1), 3))
        draft = load_product_draft()

        if request.method == "POST":
            submitted_step = safe_int(request.form.get("step"), step)
            action = request.form.get("action", "next").strip()
            step = max(1, min(submitted_step, 3))

            if step == 1:
                category_id = safe_int(request.form.get("category_id"), 0)
                if not db.session.get(Category, category_id):
                    flash("Selecione uma categoria valida para o produto.", "error")
                    return redirect(url_for("admin_product_create", step=1))
                product_name = request.form.get("name", "").strip()
                if not product_name:
                    flash("Informe um nome para o produto.", "error")
                    return redirect(url_for("admin_product_create", step=1))
                draft.update(
                    {
                        "category_id": str(category_id),
                        "name": product_name,
                        "slug": request.form.get("slug", "").strip(),
                        "badge": request.form.get("badge", "").strip(),
                        "short_description": request.form.get("short_description", "").strip(),
                        "description": request.form.get("description", "").strip(),
                    }
                )
                save_product_draft(draft)
                return redirect(url_for("admin_product_create", step=2))

            if step == 2:
                draft["price"] = request.form.get("price", "").strip()
                draft["is_featured"] = bool(request.form.get("is_featured"))
                save_product_draft(draft)
                if action == "back":
                    return redirect(url_for("admin_product_create", step=1))
                return redirect(url_for("admin_product_create", step=3))

            draft["stock"] = request.form.get("stock", "").strip()
            draft["is_active"] = bool(request.form.get("is_active"))
            save_product_draft(draft)
            if action == "back":
                return redirect(url_for("admin_product_create", step=2))

            category_id = safe_int(draft.get("category_id"), 0)
            if not db.session.get(Category, category_id):
                flash("Selecione uma categoria valida para o produto.", "error")
                return redirect(url_for("admin_product_create", step=1))

            product_name = str(draft.get("name", "")).strip()
            if not product_name:
                flash("Informe um nome para o produto.", "error")
                return redirect(url_for("admin_product_create", step=1))

            uploaded_image = save_uploaded_file(request.files.get("image_file"), "products", {"png", "jpg", "jpeg", "webp", "gif"})
            product = Product(
                category_id=category_id,
                name=product_name,
                slug=slugify(str(draft.get("slug", "")).strip() or product_name),
                short_description=str(draft.get("short_description", "")).strip(),
                description=str(draft.get("description", "")).strip(),
                price=safe_float(draft.get("price", 0), 0.0),
                stock=safe_int(draft.get("stock", 0), 0),
                badge=str(draft.get("badge", "")).strip(),
                image_url=uploaded_image,
                is_featured=bool(draft.get("is_featured")),
                is_active=bool(draft.get("is_active")),
            )
            db.session.add(product)
            log_site_event("catalog.product_created", f"Produto {product.name} criado no painel.", actor=current_user)
            if product.stock == 0:
                log_site_event("stock.empty", f"Produto {product.name} foi cadastrado sem estoque.", level="warning", actor=current_user)
            if not commit_with_integrity_error("NÃ£o foi possÃ­vel criar o produto. Revise o slug e tente novamente com um valor Ãºnico."):
                return redirect(url_for("admin_product_create", step=3))
            clear_product_draft()
            queue_panel_refresh_jobs(
                [item.panel_id for item in product.panel_items],
                reason=f"Produto {product.name} criado/atualizado no painel.",
            )
            db.session.commit()
            flash("Produto criado com sucesso.", "success")
            return redirect(url_for("admin_product_detail", product_id=product.id))

        return render_template(
            "admin/product_create.html",
            title="Novo produto",
            categories=categories,
            draft=draft,
            step=step,
        )

    @app.route("/painel/admin/produtos/<int:product_id>", methods=["GET", "POST"])
    @permission_required("manage_products")
    def admin_product_detail(product_id):
        product = db.session.get(Product, product_id)
        if not product:
            flash("Produto nÃ£o encontrado.", "error")
            return redirect(url_for("admin_products"))
        if request.method == "POST":
            ok, error_message, old_stock, affected_panel_ids = apply_product_form(product)
            if not ok:
                flash(error_message, "error")
                return redirect(url_for("admin_product_detail", product_id=product.id))
            log_site_event("catalog.product_updated", f"Produto {product.name} atualizado no painel.", actor=current_user)
            if old_stock > 0 and product.stock == 0:
                log_site_event("stock.empty", f"Produto {product.name} ficou sem estoque.", level="warning", actor=current_user)
            if not commit_with_integrity_error("NÃ£o foi possÃ­vel atualizar o produto. Revise o slug e tente novamente com um valor Ãºnico."):
                return redirect(url_for("admin_product_detail", product_id=product.id))
            queue_panel_refresh_jobs(
                affected_panel_ids,
                reason=f"Produto {product.name} atualizado no painel.",
            )
            db.session.commit()
            flash("Produto atualizado.", "success")
            return redirect(url_for("admin_product_detail", product_id=product.id))

        categories = Category.query.order_by(Category.name.asc()).all()
        linked_panels = [item.panel for item in product.panel_items if item.panel]
        return render_template(
            "admin/product_edit.html",
            title=f"Produto â€¢ {product.name}",
            product=product,
            categories=categories,
            linked_panels=linked_panels,
        )

    @app.post("/painel/admin/produtos/<int:product_id>/editar")
    @permission_required("manage_products")
    def admin_product_edit(product_id):
        product = db.session.get(Product, product_id)
        if not product:
            flash("Produto nÃ£o encontrado.", "error")
            return redirect(url_for("admin_products"))
        ok, error_message, old_stock, affected_panel_ids = apply_product_form(product)
        if not ok:
            flash(error_message, "error")
            return redirect(url_for("admin_product_detail", product_id=product.id))
        log_site_event("catalog.product_updated", f"Produto {product.name} atualizado no painel.", actor=current_user)
        if old_stock > 0 and product.stock == 0:
            log_site_event("stock.empty", f"Produto {product.name} ficou sem estoque.", level="warning", actor=current_user)
        if not commit_with_integrity_error("NÃ£o foi possÃ­vel atualizar o produto. Revise o slug e tente novamente com um valor Ãºnico."):
            return redirect(url_for("admin_product_detail", product_id=product.id))
        queue_panel_refresh_jobs(
            affected_panel_ids,
            reason=f"Produto {product.name} atualizado no painel.",
        )
        db.session.commit()
        flash("Produto atualizado.", "success")
        return redirect(url_for("admin_product_detail", product_id=product.id))

    @app.post("/painel/admin/produtos/<int:product_id>/apagar")
    @permission_required("manage_products")
    def admin_product_delete(product_id):
        product = db.session.get(Product, product_id)
        if not product:
            flash("Produto nÃ£o encontrado.", "error")
            return redirect(url_for("admin_products"))

        product_name = product.name
        has_order_history = bool(product.order_items)
        removed_from_panels = len(product.panel_items)
        affected_panel_ids = [item.panel_id for item in product.panel_items]

        if removed_from_panels:
            SalesPanelItem.query.filter_by(product_id=product.id).delete()

        if has_order_history:
            product.is_active = False
            product.is_deleted = True
            product.stock = 0
            product.badge = ""
            log_site_event(
                "catalog.product_archived",
                f"Produto {product_name} foi removido da venda, mas mantido no histÃ³rico por jÃ¡ possuir pedidos.",
                actor=current_user,
                level="warning",
            )
            db.session.commit()
            queue_panel_refresh_jobs(
                affected_panel_ids,
                reason=f"Produto {product_name} removido da venda.",
            )
            db.session.commit()
            flash("Produto removido da lista. Como ele jÃ¡ possui pedidos, o histÃ³rico foi preservado no banco.", "success")
            return redirect(url_for("admin_products"))

        db.session.delete(product)
        log_site_event(
            "catalog.product_deleted",
            f"Produto {product_name} foi apagado definitivamente do painel.",
            actor=current_user,
            level="warning",
        )
        db.session.commit()
        queue_panel_refresh_jobs(
            affected_panel_ids,
            reason=f"Produto {product_name} apagado definitivamente.",
        )
        db.session.commit()
        flash("Produto apagado com sucesso.", "success")
        return redirect(url_for("admin_products"))

    @app.route("/painel/admin/categorias", methods=["GET", "POST"])
    @permission_required("manage_categories")
    def admin_categories():
        if request.method == "POST":
            category_name = request.form.get("name", "").strip()
            if not category_name:
                flash("Informe um nome para a categoria.", "error")
                return redirect(url_for("admin_categories"))
            category = Category(name=category_name, slug=slugify(request.form.get("slug", "").strip() or category_name), description=request.form.get("description", "").strip())
            db.session.add(category)
            log_site_event("catalog.category_created", f"Categoria {category.name} criada no painel.", actor=current_user)
            if not commit_with_integrity_error("NÃ£o foi possÃ­vel criar a categoria. Revise o nome ou slug e tente novamente."):
                return redirect(url_for("admin_categories"))
            flash("Categoria criada.", "success")
            return redirect(url_for("admin_categories"))
        return render_template("admin/categories.html", categories=Category.query.order_by(Category.name.asc()).all())

    @app.post("/painel/admin/categorias/<int:category_id>/editar")
    @permission_required("manage_categories")
    def admin_category_edit(category_id):
        category = db.session.get(Category, category_id)
        if not category:
            flash("Categoria nÃ£o encontrada.", "error")
            return redirect(url_for("admin_categories"))
        category_name = request.form.get("name", "").strip()
        if not category_name:
            flash("Informe um nome para a categoria.", "error")
            return redirect(url_for("admin_categories"))
        category.name = category_name
        category.slug = slugify(request.form.get("slug", "").strip() or category.name)
        category.description = request.form.get("description", "").strip()
        log_site_event("catalog.category_updated", f"Categoria {category.name} atualizada no painel.", actor=current_user)
        if not commit_with_integrity_error("NÃ£o foi possÃ­vel atualizar a categoria. Revise o nome ou slug e tente novamente."):
            return redirect(url_for("admin_categories"))
        flash("Categoria atualizada.", "success")
        return redirect(url_for("admin_categories"))

    @app.route("/painel/admin/paineis", methods=["GET", "POST"])
    @permission_required("manage_panels")
    def admin_panels():
        if request.method == "POST":
            uploaded_logo = save_uploaded_file(request.files.get("logo_file"), "panels", {"png", "jpg", "jpeg", "webp", "gif"})
            uploaded_banner = save_uploaded_file(request.files.get("banner_file"), "panels", {"png", "jpg", "jpeg", "webp", "gif"})
            panel_name = request.form.get("name", "").strip()
            if not panel_name:
                flash("Informe um nome para o painel.", "error")
                return redirect(url_for("admin_panels"))
            panel = SalesPanel(
                name=panel_name,
                slug=slugify(request.form.get("slug", "").strip() or panel_name),
                description=request.form.get("description", "").strip(),
                embed_title=request.form.get("embed_title", "").strip(),
                embed_body=request.form.get("embed_body", "").strip(),
                embed_color=normalize_hex_color(request.form.get("embed_color", "#5865F2"), "#5865F2"),
                embed_footer=request.form.get("embed_footer", "").strip(),
                logo_path=resolve_asset_value(
                    uploaded_path=uploaded_logo,
                    url_value=request.form.get("logo_url", ""),
                ),
                banner_path=resolve_asset_value(
                    uploaded_path=uploaded_banner,
                    url_value=request.form.get("banner_url", ""),
                ),
                discord_guild_id=normalize_discord_id(request.form.get("discord_guild_id", "")),
                discord_channel_id=normalize_discord_id(request.form.get("discord_channel_id", "")),
                is_active=bool(request.form.get("is_active")),
            )
            db.session.add(panel)
            try:
                db.session.flush()
            except IntegrityError:
                db.session.rollback()
                flash("NÃ£o foi possÃ­vel criar o painel. Revise o nome ou slug e tente novamente com valores Ãºnicos.", "error")
                return redirect(url_for("admin_panels"))

            for product_item in sorted_panel_products():
                db.session.add(
                    SalesPanelItem(
                        panel_id=panel.id,
                        product_id=product_item["product_id"],
                        label_override=product_item["label_override"],
                        emoji=product_item["emoji"],
                        sort_order=product_item["sort_order"],
                        is_active=True,
                    )
                )

            log_site_event(
                "panel.created",
                f"Painel {panel.name} criado no painel administrativo.",
                actor=current_user,
            )
            if not commit_with_integrity_error("NÃ£o foi possÃ­vel criar o painel. Revise o nome ou slug e tente novamente com valores Ãºnicos."):
                return redirect(url_for("admin_panels"))
            flash("Painel criado com sucesso.", "success")
            return redirect(url_for("admin_panels"))

        latest_jobs = {}
        for job in PanelPublishJob.query.order_by(PanelPublishJob.created_at.desc()).all():
            if job.panel_id not in latest_jobs:
                latest_jobs[job.panel_id] = job
        discord_guilds = fetch_bot_guilds()
        return render_template(
            "admin/panels.html",
            panels=SalesPanel.query.order_by(SalesPanel.created_at.desc()).all(),
            products=Product.query.filter_by(is_active=True).order_by(Product.name.asc()).all(),
            latest_jobs=latest_jobs,
            discord_guilds=discord_guilds,
            discord_bot_ready=discord_bot_ready(),
            normalize_asset_url=normalize_asset_url,
        )

    @app.get("/painel/admin/discord/servidores/<guild_id>/canais")
    @permission_required("manage_panels")
    def admin_discord_guild_channels(guild_id):
        return jsonify(
            {
                "ok": True,
                "channels": fetch_guild_text_channels(guild_id),
            }
        )

    @app.post("/painel/admin/paineis/<int:panel_id>/editar")
    @permission_required("manage_panels")
    def admin_panel_edit(panel_id):
        panel = db.session.get(SalesPanel, panel_id)
        if not panel:
            flash("Painel nÃ£o encontrado.", "error")
            return redirect(url_for("admin_panels"))

        uploaded_logo = save_uploaded_file(request.files.get("logo_file"), "panels", {"png", "jpg", "jpeg", "webp", "gif"})
        uploaded_banner = save_uploaded_file(request.files.get("banner_file"), "panels", {"png", "jpg", "jpeg", "webp", "gif"})
        panel_name = request.form.get("name", "").strip()
        if not panel_name:
            flash("Informe um nome para o painel.", "error")
            return redirect(url_for("admin_panels"))
        panel.name = panel_name
        panel.slug = slugify(request.form.get("slug", "").strip() or panel.name)
        panel.description = request.form.get("description", "").strip()
        panel.embed_title = request.form.get("embed_title", "").strip()
        panel.embed_body = request.form.get("embed_body", "").strip()
        panel.embed_color = normalize_hex_color(request.form.get("embed_color", "#5865F2"), "#5865F2")
        panel.embed_footer = request.form.get("embed_footer", "").strip()
        panel.logo_path = resolve_asset_value(
            uploaded_path=uploaded_logo,
            url_value=request.form.get("logo_url", ""),
            existing_value=panel.logo_path,
            clear_requested=bool(request.form.get("clear_logo_path")),
        )
        panel.banner_path = resolve_asset_value(
            uploaded_path=uploaded_banner,
            url_value=request.form.get("banner_url", ""),
            existing_value=panel.banner_path,
            clear_requested=bool(request.form.get("clear_banner_path")),
        )
        panel.discord_guild_id = normalize_discord_id(request.form.get("discord_guild_id", ""))
        panel.discord_channel_id = normalize_discord_id(request.form.get("discord_channel_id", ""))
        panel.is_active = bool(request.form.get("is_active"))

        SalesPanelItem.query.filter_by(panel_id=panel.id).delete()
        for product_item in sorted_panel_products():
            db.session.add(
                SalesPanelItem(
                    panel_id=panel.id,
                    product_id=product_item["product_id"],
                    label_override=product_item["label_override"],
                    emoji=product_item["emoji"],
                    sort_order=product_item["sort_order"],
                    is_active=True,
                )
            )

        log_site_event(
            "panel.updated",
            f"Painel {panel.name} atualizado no painel administrativo.",
            actor=current_user,
        )
        if not commit_with_integrity_error("NÃ£o foi possÃ­vel atualizar o painel. Revise o nome ou slug e tente novamente com valores Ãºnicos."):
            return redirect(url_for("admin_panels"))
        queue_panel_refresh_jobs([panel.id], reason=f"Painel {panel.name} atualizado.")
        db.session.commit()
        flash("Painel atualizado.", "success")
        return redirect(url_for("admin_panels"))

    @app.post("/painel/admin/paineis/<int:panel_id>/itens/<int:item_id>/remover")
    @permission_required("manage_panels")
    def admin_panel_item_remove(panel_id, item_id):
        item = db.session.get(SalesPanelItem, item_id)
        if not item or item.panel_id != panel_id:
            flash("Item do painel nÃ£o encontrado.", "error")
            return redirect(url_for("admin_panels"))
        panel_name = item.panel.name
        product_name = item.product.name
        db.session.delete(item)
        log_site_event(
            "panel.item_removed",
            f"Produto {product_name} removido do painel {panel_name}.",
            actor=current_user,
        )
        db.session.commit()
        queue_panel_refresh_jobs([panel_id], reason=f"Produto removido do painel {panel_name}.")
        db.session.commit()
        flash("Produto removido do painel.", "success")
        return redirect(url_for("admin_panels"))

    @app.post("/painel/admin/paineis/<int:panel_id>/publicar")
    @permission_required("manage_panels")
    def admin_panel_publish(panel_id):
        panel = db.session.get(SalesPanel, panel_id)
        if not panel:
            flash("Painel nÃ£o encontrado.", "error")
            return redirect(url_for("admin_panels"))
        guild_id = normalize_discord_id(request.form.get("discord_guild_id", "")) or panel.discord_guild_id
        channel_id = normalize_discord_id(request.form.get("discord_channel_id", "")) or panel.discord_channel_id
        if not guild_id or not channel_id:
            flash("Selecione um servidor e um canal validos para publicar o painel.", "error")
            return redirect(url_for("admin_panels"))
        panel.discord_guild_id = guild_id
        panel.discord_channel_id = channel_id
        queue_publish_job(panel.id, guild_id, channel_id)
        log_site_event(
            "panel.publish_queued",
            f"Publicacao do painel {panel.name} enfileirada para o canal {channel_id}.",
            actor=current_user,
        )
        db.session.commit()
        flash("Publicacao enviada. O bot deve publicar o painel em poucos segundos.", "success")
        return redirect(url_for("admin_panels"))

    @app.post("/painel/admin/paineis/<int:panel_id>/apagar")
    @permission_required("manage_panels")
    def admin_panel_delete(panel_id):
        panel = db.session.get(SalesPanel, panel_id)
        if not panel:
            flash("Painel nÃ£o encontrado.", "error")
            return redirect(url_for("admin_panels"))
        panel_name = panel.name
        db.session.delete(panel)
        log_site_event(
            "panel.deleted",
            f"Painel {panel_name} apagado do painel administrativo.",
            actor=current_user,
        )
        db.session.commit()
        flash("Painel apagado com sucesso.", "success")
        return redirect(url_for("admin_panels"))

    @app.route("/painel/admin/pedidos")
    @permission_required("manage_orders")
    def admin_orders():
        orders = Order.query.order_by(Order.created_at.desc()).all()
        order_metrics = {
            "total": len(orders),
            "awaiting_payment": sum(1 for order in orders if order.status == "awaiting_payment"),
            "waiting_delivery": sum(1 for order in orders if order.status == "paid_waiting_delivery"),
            "waiting_approval": sum(1 for order in orders if order.status == "delivered_waiting_approval"),
            "completed_amount": sum(order.total_amount for order in orders if order.status == "completed"),
        }
        return render_template(
            "admin/orders.html",
            orders=orders,
            order_actions=ORDER_ACTIONS,
            order_metrics=order_metrics,
        )

    @app.post("/painel/admin/pedidos/<int:order_id>/acao")
    @permission_required("manage_orders")
    def admin_order_action(order_id):
        order = db.session.get(Order, order_id)
        if not order:
            flash("Pedido nÃ£o encontrado.", "error")
            return redirect(url_for("admin_orders"))
        success, message = run_order_action(order, request.form.get("action", "").strip())
        if success:
            db.session.commit()
            flash(message, "success")
        else:
            db.session.rollback()
            flash(message, "error")
        return redirect(url_for("admin_orders"))

    @app.route("/painel/admin/cupons", methods=["GET", "POST"])
    @permission_required("manage_coupons")
    def admin_coupons():
        if request.method == "POST":
            starts_at_raw = request.form.get("starts_at", "").strip()
            expires_at_raw = request.form.get("expires_at", "").strip()
            coupon_name = request.form.get("name", "").strip()
            coupon_code = request.form.get("code", "").strip().upper()
            if not coupon_name or not coupon_code:
                flash("Informe nome interno e cÃ³digo do cupom.", "error")
                return redirect(url_for("admin_coupons"))
            coupon = Coupon(
                name=coupon_name,
                code=coupon_code,
                discount_type=request.form.get("discount_type", "percent").strip(),
                discount_value=safe_float(request.form.get("discount_value", 0), 0.0),
                minimum_amount=safe_float(request.form.get("minimum_amount", 0), 0.0),
                usage_limit=safe_int(request.form.get("usage_limit", 0), 0),
                per_user_limit=safe_int(request.form.get("per_user_limit", 1), 1),
                starts_at=safe_datetime(starts_at_raw),
                expires_at=safe_datetime(expires_at_raw),
                applies_to=request.form.get("applies_to", "all").strip() or "all",
                is_active=bool(request.form.get("is_active")),
            )
            db.session.add(coupon)
            log_site_event("coupon.created", f"Cupom {coupon.code} criado no painel.", actor=current_user)
            if not commit_with_integrity_error("NÃ£o foi possÃ­vel criar o cupom. Revise o cÃ³digo e tente novamente com um valor Ãºnico."):
                return redirect(url_for("admin_coupons"))
            flash("Cupom criado com sucesso.", "success")
            return redirect(url_for("admin_coupons"))
        return render_template("admin/coupons.html", coupons=Coupon.query.order_by(Coupon.created_at.desc()).all())

    @app.post("/painel/admin/cupons/<int:coupon_id>/editar")
    @permission_required("manage_coupons")
    def admin_coupon_edit(coupon_id):
        coupon = db.session.get(Coupon, coupon_id)
        if not coupon:
            flash("Cupom nÃ£o encontrado.", "error")
            return redirect(url_for("admin_coupons"))
        starts_at_raw = request.form.get("starts_at", "").strip()
        expires_at_raw = request.form.get("expires_at", "").strip()
        coupon_name = request.form.get("name", "").strip()
        coupon_code = request.form.get("code", "").strip().upper()
        if not coupon_name or not coupon_code:
            flash("Informe nome interno e cÃ³digo do cupom.", "error")
            return redirect(url_for("admin_coupons"))
        coupon.name = coupon_name
        coupon.code = coupon_code
        coupon.discount_type = request.form.get("discount_type", "percent").strip()
        coupon.discount_value = safe_float(request.form.get("discount_value", 0), coupon.discount_value)
        coupon.minimum_amount = safe_float(request.form.get("minimum_amount", 0), coupon.minimum_amount)
        coupon.usage_limit = safe_int(request.form.get("usage_limit", 0), coupon.usage_limit)
        coupon.per_user_limit = safe_int(request.form.get("per_user_limit", 1), coupon.per_user_limit)
        coupon.starts_at = safe_datetime(starts_at_raw)
        coupon.expires_at = safe_datetime(expires_at_raw)
        coupon.applies_to = request.form.get("applies_to", "all").strip() or "all"
        coupon.is_active = bool(request.form.get("is_active"))
        log_site_event("coupon.updated", f"Cupom {coupon.code} atualizado no painel.", actor=current_user)
        if not commit_with_integrity_error("NÃ£o foi possÃ­vel atualizar o cupom. Revise o cÃ³digo e tente novamente com um valor Ãºnico."):
            return redirect(url_for("admin_coupons"))
        flash("Cupom atualizado.", "success")
        return redirect(url_for("admin_coupons"))

    @app.route("/painel/admin/pagamentos", methods=["GET", "POST"])
    @permission_required("manage_payments")
    def owner_payments():
        fields = [
            "pix_key",
            "pix_key_type",
            "pix_holder_name",
            "orders_expire_minutes",
            "payments_manual_pix_enabled",
            "payments_mercadopago_enabled",
            "payments_mercadopago_access_token",
            "payments_mercadopago_public_key",
            "payments_mercadopago_webhook_secret",
            "payments_efi_enabled",
            "payments_efi_client_id",
            "payments_efi_client_secret",
            "payments_efi_pix_key",
            "payments_efi_certificate_path",
            "payments_efi_sandbox",
            "manual_payment_notice",
            "saas_payments_mercadopago_enabled",
            "saas_payments_mercadopago_access_token",
            "saas_payments_mercadopago_public_key",
            "saas_payments_mercadopago_webhook_secret",
            "saas_payments_efi_enabled",
            "saas_payments_efi_client_id",
            "saas_payments_efi_client_secret",
            "saas_payments_efi_certificate_path",
            "saas_payments_efi_sandbox",
        ]
        if request.method == "POST":
            save_common_settings(fields)
            log_site_event("payments.settings_updated", "ConfiguraÃ§Ãµes de pagamento atualizadas no painel.", actor=current_user)
            db.session.commit()
            flash("ConfiguraÃ§Ãµes de pagamento salvas.", "success")
            return redirect(url_for("owner_payments"))
        settings = {field: get_setting(field) for field in fields}
        mercadopago_connections = {
            "operation": mercadopago_connection_info("payments_mercadopago"),
            "saas": mercadopago_connection_info("saas_payments_mercadopago"),
        }
        return render_template(
            "admin/payments.html",
            settings=settings,
            mercadopago_oauth_ready=mercadopago_oauth_ready(),
            mercadopago_connections=mercadopago_connections,
        )

    @app.route("/painel/admin/discord", methods=["GET", "POST"])
    @permission_required("manage_discord")
    def owner_discord():
        fields = [
            "discord_cart_category_name",
            "discord_cart_category_id",
            "discord_staff_role_name",
            "discord_logs_category_name",
            "discord_archive_category_name",
            "discord_out_of_stock_role_id",
            "discord_feedback_channel_id",
            "discord_feedback_prompt",
            "discord_order_completed_message",
            "discord_order_canceled_message",
            "discord_channel_store_name",
            "discord_channel_out_of_stock_name",
            "discord_channel_refunds_name",
            "discord_channel_reposts_name",
            "discord_channel_reports_name",
        ]
        if request.method == "POST":
            save_common_settings(fields)
            log_site_event("discord.settings_updated", "Configurações do Discord da loja atualizadas.", actor=current_user)
            db.session.commit()
            flash("Configurações do Discord salvas.", "success")
            return redirect(url_for("owner_discord"))
        settings = {field: get_setting(field) for field in fields}
        return render_template("admin/discord.html", settings=settings)

    @app.route("/painel/admin/logs")
    @permission_required("view_logs")
    def admin_logs():
        return render_template("admin/logs.html", logs=SiteLog.query.order_by(SiteLog.created_at.desc()).limit(200).all())

    @app.route("/painel/admin/configuracoes", methods=["GET", "POST"])
    @permission_required("manage_storefront")
    def owner_settings():
        if request.method == "POST":
            brand_logo = save_uploaded_file(request.files.get("brand_logo_file"), "branding", {"png", "jpg", "jpeg", "webp", "gif", "svg"})
            hero_image = save_uploaded_file(request.files.get("hero_image_file"), "hero", {"png", "jpg", "jpeg", "webp", "gif"})
            hero_video = save_uploaded_file(request.files.get("hero_video_file"), "hero", {"mp4", "webm", "mov"})
            fields = [
                "store_name",
                "brand_mode",
                "brand_initials",
                "brand_tagline",
                "hero_title",
                "hero_subtitle",
                "hero_eyebrow",
                "hero_media_mode",
                "login_eyebrow",
                "login_title",
                "login_button",
                "payment_eyebrow",
                "payment_subtitle",
                "support_whatsapp",
            ]
            save_common_settings(fields)
            if request.form.get("clear_brand_logo"):
                set_setting("brand_logo_path", "")
            elif brand_logo:
                set_setting("brand_logo_path", brand_logo)
            if request.form.get("clear_hero_image"):
                set_setting("hero_image_path", "")
            elif hero_image:
                set_setting("hero_image_path", hero_image)
            if request.form.get("clear_hero_video"):
                set_setting("hero_video_path", "")
            elif hero_video:
                set_setting("hero_video_path", hero_video)
            log_site_event("store.settings_updated", "Branding e textos do painel do bot atualizados pelo owner.", actor=current_user)
            db.session.commit()
            flash("Configurações críticas atualizadas pelo owner.", "success")
            return redirect(url_for("owner_settings"))

        fields = [
            "store_name",
            "brand_mode",
            "brand_initials",
            "brand_logo_path",
            "brand_tagline",
            "hero_title",
            "hero_subtitle",
            "hero_eyebrow",
            "hero_media_mode",
            "hero_image_path",
            "hero_video_path",
            "login_eyebrow",
            "login_title",
            "login_button",
            "payment_eyebrow",
            "payment_subtitle",
            "support_whatsapp",
        ]
        settings = {field: get_setting(field) for field in fields}
        return render_template("admin/settings.html", settings=settings, users=User.query.order_by(User.created_at.asc()).all())

    @app.post("/painel/admin/usuarios/<int:user_id>/papel")
    @permission_required("manage_users")
    def owner_update_role(user_id):
        user = db.session.get(User, user_id)
        if not user:
            flash("UsuÃ¡rio nÃ£o encontrado.", "error")
            return redirect(url_for("owner_settings"))
        user.role = request.form.get("role", user.role)
        user.is_active_user = bool(request.form.get("is_active_user"))
        selected_permissions = set(request.form.getlist("permissions"))
        if user.role == "owner":
            selected_permissions = set(PANEL_PERMISSIONS.keys())
        user.set_permissions(selected_permissions)
        log_site_event("user.role_updated", f"PermissÃµes de {user.email} atualizadas para {user.role}.", actor=current_user)
        db.session.commit()
        flash("PermissÃµes do usuÃ¡rio atualizadas.", "success")
        return redirect(url_for("owner_settings"))

    @app.route("/painel/admin/convites", methods=["GET", "POST"])
    @permission_required("manage_invites")
    def admin_invites():
        if request.method == "POST":
            expires_in_days = safe_int(request.form.get("expires_in_days", 7), 7)
            invite = AccessInvite(
                token=secrets.token_urlsafe(24),
                label=request.form.get("label", "").strip() or "Convite sem nome",
                email=request.form.get("email", "").strip().lower(),
                role=request.form.get("role", "staff").strip() or "staff",
                expires_at=datetime.utcnow() + timedelta(days=max(1, expires_in_days)),
                is_active=True,
            )
            invite.set_permissions(set(request.form.getlist("permissions")))
            db.session.add(invite)
            log_site_event("invite.created", f"Novo convite criado: {invite.label}.", actor=current_user)
            db.session.commit()
            flash("Convite criado com sucesso.", "success")
            return redirect(url_for("admin_invites"))
        invites = AccessInvite.query.order_by(AccessInvite.created_at.desc()).all()
        return render_template("admin/invites.html", invites=invites)

    @app.post("/painel/admin/convites/<int:invite_id>/desativar")
    @permission_required("manage_invites")
    def admin_invite_disable(invite_id):
        invite = db.session.get(AccessInvite, invite_id)
        if not invite:
            flash("Convite nÃ£o encontrado.", "error")
            return redirect(url_for("admin_invites"))
        invite.is_active = False
        log_site_event("invite.disabled", f"Convite {invite.label} desativado.", actor=current_user)
        db.session.commit()
        flash("Convite desativado.", "success")
        return redirect(url_for("admin_invites"))

