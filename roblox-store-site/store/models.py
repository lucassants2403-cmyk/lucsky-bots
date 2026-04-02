import json
from datetime import datetime

from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash


db = SQLAlchemy()


class TimestampMixin:
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class User(UserMixin, TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    discord_id = db.Column(db.String(40), unique=True, nullable=True, index=True)
    discord_username = db.Column(db.String(120), default="")
    discord_avatar = db.Column(db.String(255), default="")
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="customer")
    is_active_user = db.Column(db.Boolean, default=True, nullable=False)
    permissions_json = db.Column(db.Text, default="[]", nullable=False)
    orders = db.relationship("Order", backref="user", lazy=True)
    bot_workspaces = db.relationship(
        "BotWorkspace",
        backref="owner",
        lazy=True,
        cascade="all, delete-orphan",
        foreign_keys="BotWorkspace.owner_user_id",
    )
    bot_billing_orders = db.relationship(
        "BotBillingOrder",
        backref="user",
        lazy=True,
        cascade="all, delete-orphan",
        foreign_keys="BotBillingOrder.user_id",
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def has_role(self, *roles):
        return self.role in roles

    def permission_set(self):
        try:
            raw = json.loads(self.permissions_json or "[]")
        except json.JSONDecodeError:
            raw = []
        return {item for item in raw if isinstance(item, str)}

    def set_permissions(self, permissions):
        self.permissions_json = json.dumps(sorted({item for item in permissions if item}))

    def can(self, permission):
        if self.role == "owner":
            return True
        return permission in self.permission_set()

    @property
    def is_active(self):
        return self.is_active_user


class Category(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)
    slug = db.Column(db.String(140), nullable=False, unique=True)
    description = db.Column(db.Text, default="")
    products = db.relationship("Product", backref="category", lazy=True)


class Product(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("category.id"), nullable=False)
    name = db.Column(db.String(140), nullable=False)
    slug = db.Column(db.String(160), nullable=False, unique=True)
    short_description = db.Column(db.String(255), default="")
    description = db.Column(db.Text, default="")
    price = db.Column(db.Float, nullable=False, default=0.0)
    stock = db.Column(db.Integer, nullable=False, default=0)
    badge = db.Column(db.String(40), default="")
    image_url = db.Column(db.String(255), default="")
    is_featured = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    order_items = db.relationship("OrderItem", backref="product", lazy=True)
    panel_items = db.relationship("SalesPanelItem", backref="product", lazy=True)


class Order(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    workspace_id = db.Column(db.Integer, db.ForeignKey("bot_workspace.id"), nullable=True, index=True)
    customer_name = db.Column(db.String(120), nullable=False)
    customer_email = db.Column(db.String(255), nullable=False)
    customer_phone = db.Column(db.String(60), default="")
    customer_username = db.Column(db.String(120), default="")
    total_amount = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(30), nullable=False, default="awaiting_payment")
    payment_method = db.Column(db.String(30), nullable=False, default="pix")
    payment_reference = db.Column(db.String(120), nullable=False, unique=True)
    provider_payment_id = db.Column(db.String(120), default="")
    payment_payload = db.Column(db.Text, default="")
    payment_qr_code_base64 = db.Column(db.Text, default="")
    payment_ticket_url = db.Column(db.String(500), default="")
    discord_guild_id = db.Column(db.String(40), default="")
    discord_channel_id = db.Column(db.String(40), default="")
    discord_user_id = db.Column(db.String(40), default="")
    notes = db.Column(db.Text, default="")
    admin_notes = db.Column(db.Text, default="")
    items = db.relationship("OrderItem", backref="order", lazy=True, cascade="all, delete-orphan")
    logs = db.relationship("SiteLog", backref="order", lazy=True)


class OrderItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    product_name = db.Column(db.String(140), nullable=False)
    unit_price = db.Column(db.Float, nullable=False, default=0.0)
    quantity = db.Column(db.Integer, nullable=False, default=1)


class Setting(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(120), nullable=False, unique=True)
    value = db.Column(db.Text, default="")


class BotPlan(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)
    slug = db.Column(db.String(140), nullable=False, unique=True, index=True)
    monthly_price = db.Column(db.Float, nullable=False, default=0.0)
    setup_price = db.Column(db.Float, nullable=False, default=0.0)
    highlight_text = db.Column(db.String(120), default="")
    description = db.Column(db.Text, default="")
    features_json = db.Column(db.Text, default="[]", nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    workspaces = db.relationship("BotWorkspace", backref="plan", lazy=True)
    billing_orders = db.relationship("BotBillingOrder", backref="plan", lazy=True)

    def feature_list(self):
        try:
            raw = json.loads(self.features_json or "[]")
        except json.JSONDecodeError:
            raw = []
        return [item for item in raw if isinstance(item, str) and item.strip()]

    def set_features(self, features):
        cleaned = [str(item).strip() for item in features if str(item).strip()]
        self.features_json = json.dumps(cleaned, ensure_ascii=True)


class BotWorkspace(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    owner_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    current_plan_id = db.Column(db.Integer, db.ForeignKey("bot_plan.id"), nullable=True, index=True)
    name = db.Column(db.String(140), nullable=False)
    slug = db.Column(db.String(160), nullable=False, unique=True, index=True)
    description = db.Column(db.Text, default="")
    status = db.Column(db.String(30), nullable=False, default="active")
    billing_cycle = db.Column(db.String(20), nullable=False, default="monthly")
    monthly_price = db.Column(db.Float, nullable=False, default=0.0)
    store_name = db.Column(db.String(160), default="")
    bot_display_name = db.Column(db.String(160), default="")
    bot_token = db.Column(db.Text, default="")
    application_id = db.Column(db.String(60), default="")
    support_url = db.Column(db.String(255), default="")
    brand_logo_url = db.Column(db.String(500), default="")
    hero_banner_url = db.Column(db.String(500), default="")
    setup_state = db.Column(db.String(30), nullable=False, default="ready")
    is_primary = db.Column(db.Boolean, default=False, nullable=False)
    notes = db.Column(db.Text, default="")
    billing_orders = db.relationship(
        "BotBillingOrder",
        backref="workspace",
        lazy=True,
        cascade="all, delete-orphan",
    )

    def has_token(self):
        return bool((self.bot_token or "").strip())


class BotBillingOrder(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("bot_workspace.id"), nullable=False, index=True)
    plan_id = db.Column(db.Integer, db.ForeignKey("bot_plan.id"), nullable=False, index=True)
    provider = db.Column(db.String(30), nullable=False, default="mercadopago")
    status = db.Column(db.String(30), nullable=False, default="pending", index=True)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    external_reference = db.Column(db.String(120), nullable=False, unique=True, index=True)
    provider_payment_id = db.Column(db.String(120), default="")
    checkout_url = db.Column(db.String(500), default="")
    metadata_json = db.Column(db.Text, default="{}", nullable=False)
    approved_at = db.Column(db.DateTime, nullable=True)

    def metadata_payload(self):
        try:
            raw = json.loads(self.metadata_json or "{}")
        except json.JSONDecodeError:
            raw = {}
        return raw if isinstance(raw, dict) else {}

    def set_metadata(self, payload):
        safe_payload = payload if isinstance(payload, dict) else {}
        self.metadata_json = json.dumps(safe_payload, ensure_ascii=True)


class SalesPanel(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)
    slug = db.Column(db.String(140), nullable=False, unique=True)
    description = db.Column(db.Text, default="")
    embed_title = db.Column(db.String(180), default="")
    embed_body = db.Column(db.Text, default="")
    embed_color = db.Column(db.String(7), default="#5865F2")
    embed_footer = db.Column(db.String(180), default="")
    logo_path = db.Column(db.String(255), default="")
    banner_path = db.Column(db.String(255), default="")
    discord_guild_id = db.Column(db.String(40), default="")
    discord_channel_id = db.Column(db.String(40), default="")
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    items = db.relationship(
        "SalesPanelItem",
        backref="panel",
        lazy=True,
        cascade="all, delete-orphan",
        order_by="SalesPanelItem.sort_order.asc()",
    )
    publish_jobs = db.relationship(
        "PanelPublishJob",
        backref="panel",
        lazy=True,
        cascade="all, delete-orphan",
    )


class SalesPanelItem(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    panel_id = db.Column(db.Integer, db.ForeignKey("sales_panel.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    label_override = db.Column(db.String(120), default="")
    emoji = db.Column(db.String(20), default="")
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, default=True, nullable=False)


class PanelPublishJob(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    panel_id = db.Column(db.Integer, db.ForeignKey("sales_panel.id"), nullable=False, index=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("bot_workspace.id"), nullable=True, index=True)
    requested_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    guild_id = db.Column(db.String(40), nullable=False, default="")
    channel_id = db.Column(db.String(40), nullable=False, default="")
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    error_message = db.Column(db.String(255), default="")
    published_message_id = db.Column(db.String(40), default="")
    processed_at = db.Column(db.DateTime, nullable=True)


class DiscordGuildCache(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("bot_workspace.id"), nullable=True, index=True)
    guild_id = db.Column(db.String(40), nullable=False, unique=True, index=True)
    name = db.Column(db.String(160), nullable=False)
    icon_url = db.Column(db.String(500), default="")


class DiscordChannelCache(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("bot_workspace.id"), nullable=True, index=True)
    guild_id = db.Column(db.String(40), nullable=False, index=True)
    channel_id = db.Column(db.String(40), nullable=False, unique=True, index=True)
    name = db.Column(db.String(160), nullable=False)
    channel_type = db.Column(db.Integer, nullable=False, default=0)
    position = db.Column(db.Integer, nullable=False, default=0)


class AccessInvite(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), nullable=False, unique=True, index=True)
    label = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(255), default="", index=True)
    role = db.Column(db.String(20), nullable=False, default="staff")
    permissions_json = db.Column(db.Text, default="[]", nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)
    used_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def permission_set(self):
        try:
            raw = json.loads(self.permissions_json or "[]")
        except json.JSONDecodeError:
            raw = []
        return {item for item in raw if isinstance(item, str)}

    def set_permissions(self, permissions):
        self.permissions_json = json.dumps(sorted({item for item in permissions if item}))


class Coupon(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    code = db.Column(db.String(60), nullable=False, unique=True, index=True)
    discount_type = db.Column(db.String(20), nullable=False, default="percent")
    discount_value = db.Column(db.Float, nullable=False, default=0.0)
    minimum_amount = db.Column(db.Float, nullable=False, default=0.0)
    usage_limit = db.Column(db.Integer, nullable=False, default=0)
    per_user_limit = db.Column(db.Integer, nullable=False, default=1)
    starts_at = db.Column(db.DateTime, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    applies_to = db.Column(db.String(255), default="all")
    is_active = db.Column(db.Boolean, default=True, nullable=False)


class SiteLog(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    level = db.Column(db.String(20), nullable=False, default="info")
    event_type = db.Column(db.String(80), nullable=False, index=True)
    message = db.Column(db.Text, nullable=False)
    actor_name = db.Column(db.String(120), default="")
    actor_email = db.Column(db.String(255), default="")
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=True)
