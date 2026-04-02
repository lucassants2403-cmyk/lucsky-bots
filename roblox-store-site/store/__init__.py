import os

from dotenv import load_dotenv
from flask import Flask
from flask_login import LoginManager
from sqlalchemy import inspect, text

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
    Setting,
    SiteLog,
    User,
    db,
)


login_manager = LoginManager()
login_manager.login_view = "login"
login_manager.login_message = "Entre na sua conta para continuar."


def create_app():
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    load_dotenv(os.path.join(base_dir, ".env"))
    load_dotenv(os.path.join(os.path.dirname(base_dir), ".env"))
    database_uri = normalize_database_uri(os.getenv("DATABASE_URL", "sqlite:///store.db"))
    app = Flask(
        __name__,
        template_folder=os.path.join(base_dir, "templates"),
        static_folder=os.path.join(base_dir, "static"),
    )
    app.config["UPLOAD_FOLDER"] = os.path.join(app.static_folder, "uploads")
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key")
    app.config["SQLALCHEMY_DATABASE_URI"] = database_uri
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
    app.config["STORE_NAME"] = os.getenv("STORE_NAME", "LucSky Bot Panel")
    app.config["DISCORD_CLIENT_ID"] = os.getenv("DISCORD_CLIENT_ID", "")
    app.config["DISCORD_CLIENT_SECRET"] = os.getenv("DISCORD_CLIENT_SECRET", "")
    app.config["DISCORD_REDIRECT_URI"] = os.getenv("DISCORD_REDIRECT_URI", "http://127.0.0.1:5000/auth/discord/callback")
    app.config["DISCORD_BOT_TOKEN"] = os.getenv("DISCORD_TOKEN", "")
    public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    app.config["PUBLIC_BASE_URL"] = public_base_url
    app.config["MERCADOPAGO_CLIENT_ID"] = os.getenv("MERCADOPAGO_CLIENT_ID", "")
    app.config["MERCADOPAGO_CLIENT_SECRET"] = os.getenv("MERCADOPAGO_CLIENT_SECRET", "")
    app.config["MERCADOPAGO_REDIRECT_URI"] = os.getenv(
        "MERCADOPAGO_REDIRECT_URI",
        f"{public_base_url}/auth/mercadopago/callback" if public_base_url else "http://127.0.0.1:5000/auth/mercadopago/callback",
    )
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    os.makedirs(os.path.join(app.config["UPLOAD_FOLDER"], "branding"), exist_ok=True)
    os.makedirs(os.path.join(app.config["UPLOAD_FOLDER"], "hero"), exist_ok=True)
    os.makedirs(os.path.join(app.config["UPLOAD_FOLDER"], "products"), exist_ok=True)
    os.makedirs(os.path.join(app.config["UPLOAD_FOLDER"], "panels"), exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)

    from .routes import register_routes

    register_routes(app)

    with app.app_context():
        db.create_all()
        run_lightweight_migrations()
        seed_defaults(app)
        sync_runtime_config_from_database(app)

    return app


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def seed_defaults(app):
    owner_email = os.getenv("OWNER_EMAIL", "owner@example.com").strip().lower()
    owner_password = os.getenv("OWNER_PASSWORD", "ChangeMe123!")

    full_permissions = {
        "view_admin_dashboard",
        "manage_products",
        "manage_categories",
        "manage_panels",
        "manage_orders",
        "manage_coupons",
        "manage_storefront",
        "manage_payments",
        "manage_discord",
        "view_logs",
        "manage_users",
        "manage_invites",
    }

    owner = User.query.filter_by(email=owner_email).first()
    if not owner:
        owner = User(name="Owner", email=owner_email, role="owner")
        owner.set_password(owner_password)
        owner.set_permissions(full_permissions)
        db.session.add(owner)
    elif owner.role == "owner":
        owner.set_permissions(full_permissions)

    settings = {
        "store_name": app.config["STORE_NAME"],
        "brand_mode": "text",
        "brand_initials": "LB",
        "brand_logo_path": "",
        "brand_tagline": "Painel de vendas no Discord",
        "nav_home_label": "Início",
        "nav_login_label": "Entrar",
        "nav_register_label": "Começar agora",
        "hero_title": "Crie e venda com seu próprio bot no Discord",
        "hero_subtitle": "Assine, conecte o token do seu bot e tenha painéis, carrinhos privados, pagamentos automáticos e entrega manual em um sistema completo com a cara da sua loja.",
        "hero_eyebrow": "Sistema de bots para vendas no Discord",
        "hero_media_mode": "text",
        "hero_image_path": "",
        "hero_video_path": "",
        "login_eyebrow": "Acesso",
        "login_title": "Entrar na central de bots",
        "login_button": "Continuar com Discord",
        "payment_eyebrow": "Pagamento",
        "payment_subtitle": "Escolha um provedor, faça o login no app ou site do banco e libere automaticamente o acesso ao seu bot assim que o pagamento for aprovado.",
        "support_whatsapp": "",
        "pix_key": "",
        "pix_key_type": "email",
        "pix_holder_name": "",
        "manual_payment_notice": "Pagamento aprovado manualmente. A entrega segue para a próxima etapa apenas após a confirmação do pagamento pela equipe.",
        "orders_expire_minutes": "9",
        "payments_manual_pix_enabled": "1",
        "payments_mercadopago_enabled": "0",
        "payments_mercadopago_access_token": "",
        "payments_mercadopago_public_key": "",
        "payments_mercadopago_webhook_secret": "",
        "payments_efi_enabled": "0",
        "payments_efi_client_id": "",
        "payments_efi_client_secret": "",
        "payments_efi_pix_key": "",
        "payments_efi_certificate_path": "",
        "payments_efi_sandbox": "1",
        "saas_payments_mercadopago_enabled": "0",
        "saas_payments_mercadopago_access_token": "",
        "saas_payments_mercadopago_public_key": "",
        "saas_payments_mercadopago_webhook_secret": "",
        "saas_payments_efi_enabled": "0",
        "saas_payments_efi_client_id": "",
        "saas_payments_efi_client_secret": "",
        "saas_payments_efi_certificate_path": "",
        "saas_payments_efi_sandbox": "1",
        "discord_cart_category_id": "",
        "discord_cart_category_name": "Carrinhos",
        "discord_staff_role_name": "Staff",
        "discord_logs_category_name": "LucSky Logs",
        "discord_channel_store_name": "🏪・sua-loja",
        "discord_channel_out_of_stock_name": "📦・sem-estoque",
        "discord_channel_refunds_name": "😭・reembolsos",
        "discord_channel_reposts_name": "📢・repostagens",
        "discord_channel_reports_name": "💩・denúncias-med",
        "discord_archive_category_name": "Pedidos Finalizados",
        "discord_out_of_stock_role_id": "",
        "discord_feedback_channel_id": "",
        "discord_feedback_prompt": "Seu pedido foi concluído. Se puder, deixe seu feedback no canal abaixo.",
        "discord_order_completed_message": "O pedido **{payment_reference}** foi entregue e aprovado com sucesso.\n{feedback_prompt}",
        "discord_order_canceled_message": "O pedido **{payment_reference}** foi encerrado com status `{final_status}`.",
    }

    for key, value in settings.items():
        if not Setting.query.filter_by(key=key).first():
            db.session.add(Setting(key=key, value=value))

    cleanup_values = {
        "brand_tagline": "Painel de vendas no Discord",
        "hero_title": "Crie e venda com seu próprio bot no Discord",
        "hero_subtitle": "Assine, conecte o token do seu bot e tenha painéis, carrinhos privados, pagamentos automáticos e entrega manual em um sistema completo com a cara da sua loja.",
        "hero_eyebrow": "Sistema de bots para vendas no Discord",
        "login_title": "Entrar na central de bots",
        "login_button": "Continuar com Discord",
        "payment_subtitle": "Escolha um provedor, faça o login no app ou site do banco e libere automaticamente o acesso ao seu bot assim que o pagamento for aprovado.",
        "manual_payment_notice": "Pagamento aprovado manualmente. A entrega segue para a próxima etapa apenas após a confirmação do pagamento pela equipe.",
        "nav_home_label": "Início",
        "nav_register_label": "Começar agora",
        "discord_feedback_prompt": "Seu pedido foi concluído. Se puder, deixe seu feedback no canal abaixo.",
    }
    for key, value in cleanup_values.items():
        setting = Setting.query.filter_by(key=key).first()
        if setting:
            setting.value = value

    channel_default_migrations = {
        "discord_channel_store_name": ("sua-loja", "🏪・sua-loja"),
        "discord_channel_out_of_stock_name": ("sem-estoque", "📦・sem-estoque"),
        "discord_channel_refunds_name": ("reembolsos", "😭・reembolsos"),
        "discord_channel_reposts_name": ("repostagens", "📢・repostagens"),
        "discord_channel_reports_name": ("denuncias-med", "💩・denúncias-med"),
    }
    for key, (old_value, new_value) in channel_default_migrations.items():
        setting = Setting.query.filter_by(key=key).first()
        if setting and (not setting.value.strip() or setting.value.strip() == old_value):
            setting.value = new_value

    if BotPlan.query.count() == 0:
        plan = BotPlan(
            name="Pro",
            slug="pro",
            monthly_price=14.99,
            description="Plano único para liberar a central, conectar seu próprio bot e automatizar toda a estrutura de vendas no Discord.",
            highlight_text="Plano principal",
            sort_order=0,
            is_active=True,
        )
        plan.set_features(
            [
                "1 bot configurável com a sua marca",
                "Painel completo de produtos, pedidos, cupons e painéis",
                "Carrinhos privados, feedback e estrutura automática no Discord",
                "Assinatura automática via Mercado Pago ou Efí",
            ]
        )
        db.session.add(plan)

    plans = BotPlan.query.order_by(BotPlan.id.asc()).all()
    single_plan_features = [
        "1 bot configurável com a sua marca",
        "Painel completo de produtos, pedidos, cupons e painéis",
        "Carrinhos privados, feedback e estrutura automática no Discord",
        "Assinatura automática via Mercado Pago ou Efí",
    ]
    if plans:
        primary_plan = next((plan for plan in plans if plan.slug == "pro"), plans[0])
        primary_plan.name = "Pro"
        primary_plan.slug = "pro"
        primary_plan.monthly_price = 14.99
        primary_plan.description = "Plano único para liberar a central e configurar o próprio bot com toda a estrutura pronta."
        primary_plan.highlight_text = "Plano principal"
        primary_plan.sort_order = 0
        primary_plan.is_active = True
        primary_plan.set_features(single_plan_features)
        for plan in plans:
            if plan.id != primary_plan.id:
                plan.is_active = False
                plan.name = f"Plano legado {plan.id}"

    if Category.query.count() == 0:
        gamepads = Category(
            name="Gamepads",
            slug="gamepads",
            description="Acessos, passes e opções para acelerar vendas via Roblox.",
        )
        robux = Category(
            name="Robux",
            slug="robux",
            description="Pacotes para recarga e assistência de compra.",
        )
        items = Category(
            name="Itens",
            slug="itens",
            description="Itens digitais e colecionáveis para o seu público.",
        )
        db.session.add_all([gamepads, robux, items])
        db.session.flush()

        db.session.add_all(
            [
                Product(
                    category_id=gamepads.id,
                    name="Gamepad Creator Pack",
                    slug="gamepad-creator-pack",
                    short_description="Pacote inicial para criadores que vendem passes e acessos.",
                    description="Inclui material de apoio, organização de entrega e modelo de oferta para vendas Roblox.",
                    price=39.90,
                    stock=25,
                    badge="Popular",
                    is_featured=True,
                ),
                Product(
                    category_id=robux.id,
                    name="Pacote de entrega manual",
                    slug="pacote-entrega-manual",
                    short_description="Produto de exemplo para testar pagamento, entrega manual e aprovação.",
                    description="Use este item para validar o fluxo completo do bot com carrinho privado, pagamento e aprovação da staff.",
                    price=89.90,
                    stock=99,
                    badge="Novo",
                    is_featured=True,
                ),
                Product(
                    category_id=items.id,
                    name="Mystic Limited Item",
                    slug="mystic-limited-item",
                    short_description="Item premium com entrega manual organizada pelo painel.",
                    description="Produto digital para operações com itens raros, status de pedido e observações internas.",
                    price=149.90,
                    stock=5,
                    badge="Raro",
                    is_featured=False,
                ),
            ]
        )

    if Coupon.query.count() == 0:
        db.session.add(
            Coupon(
                name="Boas-vindas",
                code="LUC10",
                discount_type="percent",
                discount_value=10,
                minimum_amount=20,
                usage_limit=100,
                per_user_limit=1,
                applies_to="all",
                is_active=True,
            )
        )

    if SalesPanel.query.count() == 0:
        panel = SalesPanel(
            name="Painel principal",
            slug="painel-principal",
            description="Painel inicial da loja para abrir carrinhos no Discord.",
            embed_title="LucSky Store • Painel principal",
            embed_body="Selecione um produto no menu abaixo para abrir seu carrinho privado.\nO pagamento pode ser confirmado manualmente ou automaticamente, mas o pedido só será concluído após a entrega manual e a aprovação da staff.",
            embed_color="#5865F2",
            embed_footer="Painel de vendas automático",
            logo_path="",
            banner_path="",
            discord_guild_id="",
            discord_channel_id="",
            is_active=True,
        )
        db.session.add(panel)
        db.session.flush()
        products = Product.query.order_by(Product.created_at.asc()).all()
        for index, product in enumerate(products):
            db.session.add(
                SalesPanelItem(
                    panel_id=panel.id,
                    product_id=product.id,
                    label_override="",
                    emoji="",
                    sort_order=index,
                    is_active=True,
                )
            )

    if SiteLog.query.count() == 0:
        db.session.add(
            SiteLog(
                level="info",
                event_type="system.bootstrap",
                message="Estrutura inicial da loja criada com sucesso.",
                actor_name="Sistema",
                actor_email="system@local",
            )
        )

    if AccessInvite.query.count() == 0:
        invite = AccessInvite(token="owner-bootstrap-invite", label="Convite inicial do owner", role="staff")
        invite.set_permissions({"view_admin_dashboard", "manage_orders"})
        db.session.add(invite)

    if owner:
        primary_workspace = BotWorkspace.query.filter_by(owner_user_id=owner.id, is_primary=True).first()
        default_plan = BotPlan.query.filter_by(slug="pro", is_active=True).first() or BotPlan.query.order_by(BotPlan.sort_order.asc()).first()
        if not primary_workspace:
            primary_workspace = BotWorkspace(
                owner_user_id=owner.id,
                current_plan_id=default_plan.id if default_plan else None,
                name=app.config["STORE_NAME"],
                slug="lucsky-store-principal",
                description="Bot principal já configurado pelo owner dentro da central.",
                status="active",
                billing_cycle="monthly",
                monthly_price=default_plan.monthly_price if default_plan else 0.0,
                store_name=app.config["STORE_NAME"],
                bot_display_name=app.config["STORE_NAME"],
                setup_state="ready",
                is_primary=True,
            )
            db.session.add(primary_workspace)
        elif default_plan:
            primary_workspace.current_plan_id = default_plan.id
            primary_workspace.monthly_price = default_plan.monthly_price

        if primary_workspace:
            Order.query.filter(Order.workspace_id.is_(None)).update(
                {"workspace_id": primary_workspace.id},
                synchronize_session=False,
            )
            PanelPublishJob.query.filter(PanelPublishJob.workspace_id.is_(None)).update(
                {"workspace_id": primary_workspace.id},
                synchronize_session=False,
            )
            DiscordGuildCache.query.filter(DiscordGuildCache.workspace_id.is_(None)).update(
                {"workspace_id": primary_workspace.id},
                synchronize_session=False,
            )
            DiscordChannelCache.query.filter(DiscordChannelCache.workspace_id.is_(None)).update(
                {"workspace_id": primary_workspace.id},
                synchronize_session=False,
            )

    default_plan = BotPlan.query.filter_by(slug="pro", is_active=True).first()
    if default_plan:
        for workspace in BotWorkspace.query.all():
            workspace.current_plan_id = default_plan.id
            workspace.monthly_price = default_plan.monthly_price

    db.session.commit()


def sync_runtime_config_from_database(app):
    primary_workspace = (
        BotWorkspace.query.filter(BotWorkspace.is_primary.is_(True))
        .order_by(BotWorkspace.updated_at.desc(), BotWorkspace.id.desc())
        .first()
    )
    if primary_workspace and (primary_workspace.bot_token or "").strip():
        app.config["DISCORD_BOT_TOKEN"] = primary_workspace.bot_token.strip()


def normalize_database_uri(raw_uri: str) -> str:
    cleaned = str(raw_uri or "").strip()
    if not cleaned:
        return "sqlite:///store.db"
    if cleaned.startswith("postgres://"):
        return f"postgresql+psycopg://{cleaned[len('postgres://') :]}"
    if cleaned.startswith("postgresql://"):
        return f"postgresql+psycopg://{cleaned[len('postgresql://') :]}"
    return cleaned


def run_lightweight_migrations():
    inspector = inspect(db.engine)
    dialect = db.engine.dialect.name

    def has_column(table_name, column_name):
        try:
            if dialect == "sqlite":
                safe_table_name = table_name.replace('"', '""')
                rows = db.session.execute(text(f'PRAGMA table_info("{safe_table_name}")')).fetchall()
                return any(row[1] == column_name for row in rows)
            columns = inspector.get_columns(table_name)
        except Exception:
            return False
        return any(column.get("name") == column_name for column in columns)

    def execute_ddl(sqlite_sql: str, postgres_sql: str | None = None):
        statement = sqlite_sql if dialect == "sqlite" else (postgres_sql or sqlite_sql)
        db.session.execute(text(statement))

    if has_column("user", "permissions_json") is False:
        execute_ddl(
            "ALTER TABLE user ADD COLUMN permissions_json TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE \"user\" ADD COLUMN permissions_json TEXT NOT NULL DEFAULT '[]'",
        )
    if has_column("user", "discord_id") is False:
        execute_ddl(
            "ALTER TABLE user ADD COLUMN discord_id VARCHAR(40)",
            "ALTER TABLE \"user\" ADD COLUMN discord_id VARCHAR(40)",
        )
        execute_ddl(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_user_discord_id ON user (discord_id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_user_discord_id ON \"user\" (discord_id)",
        )
    if has_column("user", "discord_username") is False:
        execute_ddl(
            "ALTER TABLE user ADD COLUMN discord_username VARCHAR(120) NOT NULL DEFAULT ''",
            "ALTER TABLE \"user\" ADD COLUMN discord_username VARCHAR(120) NOT NULL DEFAULT ''",
        )
    if has_column("user", "discord_avatar") is False:
        execute_ddl(
            "ALTER TABLE user ADD COLUMN discord_avatar VARCHAR(255) NOT NULL DEFAULT ''",
            "ALTER TABLE \"user\" ADD COLUMN discord_avatar VARCHAR(255) NOT NULL DEFAULT ''",
        )
    if has_column("product", "is_deleted") is False:
        execute_ddl(
            "ALTER TABLE product ADD COLUMN is_deleted BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE product ADD COLUMN is_deleted BOOLEAN NOT NULL DEFAULT FALSE",
        )
    if has_column("order", "discord_guild_id") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN discord_guild_id VARCHAR(40) NOT NULL DEFAULT ''",
            "ALTER TABLE \"order\" ADD COLUMN discord_guild_id VARCHAR(40) NOT NULL DEFAULT ''",
        )
    if has_column("order", "discord_channel_id") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN discord_channel_id VARCHAR(40) NOT NULL DEFAULT ''",
            "ALTER TABLE \"order\" ADD COLUMN discord_channel_id VARCHAR(40) NOT NULL DEFAULT ''",
        )
    if has_column("order", "discord_user_id") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN discord_user_id VARCHAR(40) NOT NULL DEFAULT ''",
            "ALTER TABLE \"order\" ADD COLUMN discord_user_id VARCHAR(40) NOT NULL DEFAULT ''",
        )
    if has_column("order", "provider_payment_id") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN provider_payment_id VARCHAR(120) NOT NULL DEFAULT ''",
            "ALTER TABLE \"order\" ADD COLUMN provider_payment_id VARCHAR(120) NOT NULL DEFAULT ''",
        )
    if has_column("order", "payment_payload") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN payment_payload TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE \"order\" ADD COLUMN payment_payload TEXT NOT NULL DEFAULT ''",
        )
    if has_column("order", "payment_qr_code_base64") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN payment_qr_code_base64 TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE \"order\" ADD COLUMN payment_qr_code_base64 TEXT NOT NULL DEFAULT ''",
        )
    if has_column("order", "payment_ticket_url") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN payment_ticket_url VARCHAR(500) NOT NULL DEFAULT ''",
            "ALTER TABLE \"order\" ADD COLUMN payment_ticket_url VARCHAR(500) NOT NULL DEFAULT ''",
        )
    if has_column("order", "workspace_id") is False:
        execute_ddl(
            "ALTER TABLE 'order' ADD COLUMN workspace_id INTEGER",
            "ALTER TABLE \"order\" ADD COLUMN workspace_id INTEGER",
        )
    if has_column("sales_panel", "discord_guild_id") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN discord_guild_id VARCHAR(40) NOT NULL DEFAULT ''")
    if has_column("sales_panel", "discord_channel_id") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN discord_channel_id VARCHAR(40) NOT NULL DEFAULT ''")
    if has_column("sales_panel", "logo_path") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN logo_path VARCHAR(255) NOT NULL DEFAULT ''")
    if has_column("sales_panel", "banner_path") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN banner_path VARCHAR(255) NOT NULL DEFAULT ''")
    if has_column("sales_panel", "embed_title") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN embed_title VARCHAR(180) NOT NULL DEFAULT ''")
    if has_column("sales_panel", "embed_body") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN embed_body TEXT NOT NULL DEFAULT ''")
    if has_column("sales_panel", "embed_color") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN embed_color VARCHAR(7) NOT NULL DEFAULT '#5865F2'")
    if has_column("sales_panel", "embed_footer") is False:
        execute_ddl("ALTER TABLE sales_panel ADD COLUMN embed_footer VARCHAR(180) NOT NULL DEFAULT ''")
    if "panel_publish_job" not in inspector.get_table_names():
        execute_ddl(
            """
            CREATE TABLE panel_publish_job (
                id INTEGER NOT NULL PRIMARY KEY,
                panel_id INTEGER NOT NULL,
                workspace_id INTEGER,
                requested_by_user_id INTEGER,
                guild_id VARCHAR(40) NOT NULL DEFAULT '',
                channel_id VARCHAR(40) NOT NULL DEFAULT '',
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                error_message VARCHAR(255) NOT NULL DEFAULT '',
                published_message_id VARCHAR(40) NOT NULL DEFAULT '',
                processed_at DATETIME,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(panel_id) REFERENCES sales_panel (id),
                FOREIGN KEY(workspace_id) REFERENCES bot_workspace (id),
                FOREIGN KEY(requested_by_user_id) REFERENCES user (id)
            )
            """,
            """
            CREATE TABLE panel_publish_job (
                id SERIAL PRIMARY KEY,
                panel_id INTEGER NOT NULL REFERENCES sales_panel (id),
                workspace_id INTEGER REFERENCES bot_workspace (id),
                requested_by_user_id INTEGER REFERENCES "user" (id),
                guild_id VARCHAR(40) NOT NULL DEFAULT '',
                channel_id VARCHAR(40) NOT NULL DEFAULT '',
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                error_message VARCHAR(255) NOT NULL DEFAULT '',
                published_message_id VARCHAR(40) NOT NULL DEFAULT '',
                processed_at TIMESTAMP NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
        )
    elif has_column("panel_publish_job", "workspace_id") is False:
        execute_ddl("ALTER TABLE panel_publish_job ADD COLUMN workspace_id INTEGER")

    if has_column("discord_guild_cache", "workspace_id") is False:
        execute_ddl("ALTER TABLE discord_guild_cache ADD COLUMN workspace_id INTEGER")
    if has_column("discord_channel_cache", "workspace_id") is False:
        execute_ddl("ALTER TABLE discord_channel_cache ADD COLUMN workspace_id INTEGER")

    db.session.commit()
