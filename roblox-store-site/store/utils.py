import base64
import io
import re
from decimal import Decimal, ROUND_HALF_UP

import qrcode
import qrcode.image.svg

from .models import Setting, SiteLog, db


def slugify(value):
    value = re.sub(r"[^a-zA-Z0-9\s-]", "", value).strip().lower()
    return re.sub(r"[-\s]+", "-", value)


def money(value):
    return f"R$ {value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def get_setting(key, default=""):
    setting = Setting.query.filter_by(key=key).first()
    return setting.value if setting else default


def set_setting(key, value):
    setting = Setting.query.filter_by(key=key).first()
    if setting:
        setting.value = value
    else:
        db.session.add(Setting(key=key, value=value))


def bool_setting(key, default=False):
    raw = get_setting(key, "1" if default else "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


ORDER_STATUS_LABELS = {
    "awaiting_payment": "Aguardando pagamento",
    "paid_waiting_delivery": "Pago aguardando entrega",
    "delivered_waiting_approval": "Entregue aguardando aprovação",
    "completed": "Concluído",
    "canceled_manual": "Cancelado manualmente",
    "refunded_manual": "Reembolsado manualmente",
    "expired": "Expirado",
}


def order_status_label(status):
    return ORDER_STATUS_LABELS.get(status, status)


def log_site_event(event_type, message, level="info", actor=None, order_id=None):
    actor_name = ""
    actor_email = ""
    if actor is not None:
        actor_name = getattr(actor, "name", "") or ""
        actor_email = getattr(actor, "email", "") or ""

    db.session.add(
        SiteLog(
            level=level,
            event_type=event_type,
            message=message,
            actor_name=actor_name,
            actor_email=actor_email,
            order_id=order_id,
        )
    )


def parse_money_to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def format_pix_key(key):
    return (key or "").strip()


def _emv(field_id, value):
    value = str(value)
    return f"{field_id}{len(value):02d}{value}"


def generate_pix_payload(pix_key, amount, merchant_name, merchant_city="SAO PAULO", txid="PIXELVAULT"):
    pix_key = format_pix_key(pix_key)
    merchant_name = (merchant_name or "PIXELVAULT")[:25].upper()
    merchant_city = (merchant_city or "SAO PAULO")[:15].upper()
    txid = (txid or "PIXELVAULT")[:25].upper()
    amount = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    gui = _emv("00", "BR.GOV.BCB.PIX")
    key = _emv("01", pix_key)
    merchant_account = _emv("26", gui + key)
    payload = (
        _emv("00", "01")
        + _emv("01", "12")
        + merchant_account
        + _emv("52", "0000")
        + _emv("53", "986")
        + _emv("54", f"{amount:.2f}")
        + _emv("58", "BR")
        + _emv("59", merchant_name)
        + _emv("60", merchant_city)
        + _emv("62", _emv("05", txid))
        + "6304"
    )
    crc = crc16_ccitt(payload)
    return payload + crc


def crc16_ccitt(payload):
    crc = 0xFFFF
    for char in payload.encode("utf-8"):
        crc ^= char << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc <<= 1
            crc &= 0xFFFF
    return f"{crc:04X}"


def qr_code_data_uri(payload):
    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgImage)
    buffer = io.BytesIO()
    image.save(buffer)
    return "data:image/svg+xml;base64," + base64.b64encode(buffer.getvalue()).decode("utf-8")


def format_long_date_pt(date_obj):
    months = [
        "janeiro",
        "fevereiro",
        "março",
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
    return f"{date_obj.day} de {months[date_obj.month - 1]} de {date_obj.year}"


def format_weekday_date_pt(date_obj):
    weekdays = [
        "segunda-feira",
        "terça-feira",
        "quarta-feira",
        "quinta-feira",
        "sexta-feira",
        "sábado",
        "domingo",
    ]
    return f"{weekdays[date_obj.weekday()]}, {format_long_date_pt(date_obj)}"


def format_date_pt(date_obj):
    months = [
        "jan.",
        "fev.",
        "mar.",
        "abr.",
        "maio",
        "jun.",
        "jul.",
        "ago.",
        "set.",
        "out.",
        "nov.",
        "dez.",
    ]
    return f"{date_obj.day:02d} de {months[date_obj.month - 1]}"
