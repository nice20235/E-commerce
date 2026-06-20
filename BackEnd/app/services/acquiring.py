from __future__ import annotations

from typing import Any, Dict
from urllib.parse import urlsplit

import httpx

from app.core.config import settings

# Hosts for which an insecure http:// payment base is tolerated (local dev only).
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _validate_payment_base(base: str) -> str:
    """Reject a misconfigured payment base before we 302 an authenticated user to it.

    We only ever redirect to an operator-controlled config value, but a typo or a
    bad env (e.g. an http:// or scheme-less URL) would silently send users to an
    unexpected/insecure destination. Require an absolute http(s) URL with a host,
    and forbid plain http except for local development hosts.
    """
    parts = urlsplit(base)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"Invalid payment base URL: {base!r}")
    host = (parts.hostname or "").lower()
    if parts.scheme == "http" and host not in _LOCAL_HOSTS:
        raise ValueError(f"Refusing insecure (http) payment base for non-local host: {base!r}")
    return base


class AcquiringClient:
    """Client for calling acquirer REST methods.

    Methods strictly follow the specification:
    - POST api/info
    - POST api/debit
    - POST api/otp/confirm
    - GET api/info/{id}
    """

    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = base_url or settings.ACQUIRING_BASE_URL.rstrip("/")

    async def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/') }"
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            return resp.json()

    async def _get(self, path: str) -> Dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/') }"
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()

    async def info(
        self,
        *,
        clientId: str,
        invoiceId: str,
        amount: int,
        transactionType: str,
        currency: str,
    ) -> Dict[str, Any]:
        """Call POST api/info.

        Request:
        - clientId
        - invoiceId
        - amount (in tiyin)
        - transactionType
        - currency

        Response:
        - id
        - currency
        - amount
        - transactionType
        - properties
        """

        payload = {
            "clientId": clientId,
            "invoiceId": invoiceId,
            "amount": amount,
            "transactionType": transactionType,
            "currency": currency,
        }
        return await self._post("api/info", payload)

    async def debit(
        self,
        *,
        cardNumber: str,
        expiry: str,
        amount: int,
    ) -> Dict[str, Any]:
        """Call POST api/debit.

        Request:
        - cardNumber
        - expiry
        - amount (in tiyin)

        Response:
        - phone (masked)
        - otpId
        - codeLength
        """

        payload = {
            "cardNumber": cardNumber,
            "expiry": expiry,
            "amount": amount,
        }
        return await self._post("api/debit", payload)

    async def otp_confirm(self, *, otpId: str, code: str) -> Dict[str, Any]:
        """Call POST api/otp/confirm.

        Request:
        - otpId
        - code

        Response:
        - otpId
        """

        payload = {
            "otpId": otpId,
            "code": code,
        }
        return await self._post("api/otp/confirm", payload)

    async def get_info(self, *, id: str) -> Dict[str, Any]:
        """Call GET api/info/{id}.

        Response:
        - id
        - currency
        - amount
        - transactionType
        - client (imageName, name, imageContent)
        """

        path = f"api/info/{id}"
        return await self._get(path)

    async def get_payment_link(self, *, order_id: int, amount: int) -> str:
        """Temporary helper to obtain a payment URL for redirecting the user.

        NOTE: This is a stub implementation intended for development/testing only.
        Replace this method with a real call to the bank's API once their contract
        for creating payment links is finalized.

        For now we simply construct a demo URL based on the base_url so that the
        frontend flow can be wired and tested end-to-end.
        """

        # Build canonical payment URL using environment-provided values.
        # Format:
        # https://pay.apexbank.uz/merchant?clientId={PARTNER_ID}&invoice_id={order_id}&amount={amount}&currency=UZS

        partner = getattr(settings, "PARTNER_ID", None) or None
        payment_base = getattr(settings, "PAYMENT_BASE_URL", None) or None

        if not payment_base:
            # Fallback to the configured acquiring base if PAYMENT_BASE_URL not provided
            payment_base = self.base_url

        # Ensure no trailing slash
        payment_base = payment_base.rstrip("/")

        # Refuse to redirect users to a misconfigured/insecure destination.
        _validate_payment_base(payment_base)

        client_id = partner or ""

        # Amount is expected to be integer (tiyin) by the caller
        # Bank expects invoice_id query parameter; value is our internal order_id.
        return f"{payment_base}?clientId={client_id}&invoice_id={order_id}&amount={amount}&currency=UZS"
