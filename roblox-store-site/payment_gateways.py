from __future__ import annotations

import base64
import json
import ssl
import uuid
from dataclasses import dataclass
from urllib.request import Request, build_opener, HTTPSHandler


@dataclass(slots=True)
class ChargeResult:
    provider: str
    provider_payment_id: str
    qr_code: str
    qr_code_base64: str
    ticket_url: str


@dataclass(slots=True)
class CheckoutRedirectResult:
    provider: str
    provider_payment_id: str
    checkout_url: str
    payload: dict


def _json_request(url: str, *, method: str = "GET", headers=None, data=None, ssl_context=None):
    request_headers = headers or {}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request_headers.setdefault(
        "User-Agent",
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        ),
    )
    request_obj = Request(url, data=body, headers=request_headers, method=method)
    if ssl_context is None:
        opener = build_opener()
    else:
        opener = build_opener(HTTPSHandler(context=ssl_context))
    with opener.open(request_obj, timeout=25) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def _efi_access_token(*, client_id: str, client_secret: str, certificate_path: str, sandbox: bool = True):
    ssl_context = ssl.create_default_context()
    ssl_context.load_cert_chain(certificate_path)
    basic_auth = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("utf-8")
    base_url = "https://pix-h.api.efipay.com.br" if sandbox else "https://pix.api.efipay.com.br"
    token_response = _json_request(
        f"{base_url}/oauth/token",
        method="POST",
        headers={"Authorization": f"Basic {basic_auth}"},
        data={"grant_type": "client_credentials"},
        ssl_context=ssl_context,
    )
    access_token = str(token_response.get("access_token") or "")
    if not access_token:
        raise ValueError("Não foi possível obter o access token da Efí.")
    return access_token, ssl_context


def create_mercadopago_pix_charge(
    *,
    access_token: str,
    amount: float,
    description: str,
    payer_email: str,
    external_reference: str,
) -> ChargeResult:
    idempotency_key = str(uuid.uuid4())
    response = _json_request(
        "https://api.mercadopago.com/v1/payments",
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "X-Idempotency-Key": idempotency_key,
        },
        data={
            "transaction_amount": round(amount, 2),
            "description": description,
            "payment_method_id": "pix",
            "external_reference": external_reference,
            "payer": {"email": payer_email},
        },
    )
    tx = ((response.get("point_of_interaction") or {}).get("transaction_data") or {})
    return ChargeResult(
        provider="mercadopago",
        provider_payment_id=str(response.get("id") or ""),
        qr_code=str(tx.get("qr_code") or ""),
        qr_code_base64=str(tx.get("qr_code_base64") or ""),
        ticket_url=str(tx.get("ticket_url") or ""),
    )


def create_mercadopago_checkout_redirect(
    *,
    access_token: str,
    amount: float,
    title: str,
    payer_email: str,
    external_reference: str,
    success_url: str,
    pending_url: str,
    failure_url: str,
    notification_url: str,
) -> CheckoutRedirectResult:
    response = _json_request(
        "https://api.mercadopago.com/checkout/preferences",
        method="POST",
        headers={"Authorization": f"Bearer {access_token}"},
        data={
            "items": [
                {
                    "title": title,
                    "quantity": 1,
                    "currency_id": "BRL",
                    "unit_price": round(amount, 2),
                }
            ],
            "payer": {"email": payer_email},
            "external_reference": external_reference,
            "notification_url": notification_url,
            "auto_return": "approved",
            "back_urls": {
                "success": success_url,
                "pending": pending_url,
                "failure": failure_url,
            },
        },
    )
    checkout_url = str(response.get("init_point") or response.get("sandbox_init_point") or "")
    if not checkout_url:
        raise ValueError("O Mercado Pago não retornou a URL de checkout.")
    return CheckoutRedirectResult(
        provider="mercadopago",
        provider_payment_id=str(response.get("id") or ""),
        checkout_url=checkout_url,
        payload=response,
    )


def create_efi_pix_charge(
    *,
    client_id: str,
    client_secret: str,
    pix_key: str,
    amount: float,
    txid: str,
    payer_message: str,
    certificate_path: str,
    sandbox: bool = True,
) -> ChargeResult:
    access_token, ssl_context = _efi_access_token(
        client_id=client_id,
        client_secret=client_secret,
        certificate_path=certificate_path,
        sandbox=sandbox,
    )
    base_url = "https://pix-h.api.efipay.com.br" if sandbox else "https://pix.api.efipay.com.br"
    response = _json_request(
        f"{base_url}/v2/cob/{txid}",
        method="PUT",
        headers={"Authorization": f"Bearer {access_token}"},
        data={
            "calendario": {"expiracao": 540},
            "valor": {"original": f"{amount:.2f}"},
            "chave": pix_key,
            "solicitacaoPagador": payer_message[:140],
        },
        ssl_context=ssl_context,
    )
    return ChargeResult(
        provider="efi",
        provider_payment_id=str(response.get("txid") or txid),
        qr_code=str(response.get("pixCopiaECola") or ""),
        qr_code_base64="",
        ticket_url=str(response.get("location") or ""),
    )


def create_efi_checkout_redirect(
    *,
    client_id: str,
    client_secret: str,
    amount: float,
    title: str,
    payer_email: str,
    external_reference: str,
    notification_url: str,
    success_url: str,
    certificate_path: str,
    sandbox: bool = True,
) -> CheckoutRedirectResult:
    access_token, ssl_context = _efi_access_token(
        client_id=client_id,
        client_secret=client_secret,
        certificate_path=certificate_path,
        sandbox=sandbox,
    )
    base_url = "https://apis-h.efipay.com.br" if sandbox else "https://apis.efipay.com.br"
    response = _json_request(
        f"{base_url}/v1/charge/one-step/link",
        method="POST",
        headers={"Authorization": f"Bearer {access_token}"},
        data={
            "items": [
                {
                    "name": title[:255],
                    "value": int(round(amount * 100)),
                    "amount": 1,
                }
            ],
            "metadata": {"custom_id": external_reference, "notification_url": notification_url},
            "payment": {
                "banking_billet": {
                    "expire_at": "",
                    "message": title[:3900],
                    "customer": {"email": payer_email},
                }
            },
            "redirect_link": success_url,
        },
        ssl_context=ssl_context,
    )
    data = response.get("data") or {}
    checkout_url = str(
        data.get("payment_url")
        or data.get("link")
        or data.get("url")
        or response.get("payment_url")
        or ""
    )
    if not checkout_url:
        raise ValueError("A Efí não retornou a URL do link de pagamento.")
    return CheckoutRedirectResult(
        provider="efi",
        provider_payment_id=str(data.get("charge_id") or data.get("chargeId") or response.get("id") or ""),
        checkout_url=checkout_url,
        payload=response,
    )


def fetch_efi_notification_payload(
    *,
    client_id: str,
    client_secret: str,
    notification_token: str,
    certificate_path: str,
    sandbox: bool = True,
):
    access_token, ssl_context = _efi_access_token(
        client_id=client_id,
        client_secret=client_secret,
        certificate_path=certificate_path,
        sandbox=sandbox,
    )
    base_url = "https://apis-h.efipay.com.br" if sandbox else "https://apis.efipay.com.br"
    return _json_request(
        f"{base_url}/v1/notification/{notification_token}",
        method="GET",
        headers={"Authorization": f"Bearer {access_token}"},
        ssl_context=ssl_context,
    )
