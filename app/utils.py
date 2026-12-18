from datetime import date, datetime
from zoneinfo import ZoneInfo

BRT = ZoneInfo("America/Sao_Paulo")


def now_brt() -> datetime:
    """Data e hora atuais no fuso de Brasília (America/Sao_Paulo)."""
    return datetime.now(BRT)


def today_brt() -> date:
    """Data atual no fuso de Brasília (America/Sao_Paulo)."""
    return now_brt().date()


def only_digits(value: str | None) -> str:
    """Remove todos os caracteres não numéricos."""
    if not value:
        return ""
    return "".join(ch for ch in str(value) if ch.isdigit())


def normalize_br_phone(phone: str | None) -> str:
    """
    Normaliza telefone brasileiro para formato nacional de dígitos (DDD + número).
    - Remove prefixo 'whatsapp:', '+', espaços, traços e parênteses.
    - Remove DDI '55' quando presente (12 ou 13 dígitos).
    - Insere o 9º dígito para celulares de 10 dígitos (DDD + 8 dígitos).
    """
    raw = (phone or "").strip()
    if raw.lower().startswith("whatsapp:"):
        raw = raw[len("whatsapp:"):]

    digits = only_digits(raw)
    if digits.startswith("55") and len(digits) in (12, 13):
        digits = digits[2:]

    if len(digits) == 10:
        digits = digits[:2] + "9" + digits[2:]

    return digits


def phone_lookup_variants(phone: str | None) -> list[str]:
    """
    Gera variantes numéricas equivalentes para busca resiliente no banco
    (cobre registros salvos com ou sem 9º dígito e com ou sem DDI 55).
    """
    normalized = normalize_br_phone(phone)
    if not normalized:
        return []

    variants = {normalized, f"55{normalized}"}
    if len(normalized) == 11 and normalized[2] == "9":
        without_nine = normalized[:2] + normalized[3:]
        variants.add(without_nine)
        variants.add(f"55{without_nine}")

    return sorted(variants)


def format_whatsapp_to(phone: str) -> str:
    """Formata telefone no padrão exigido pela API do WhatsApp na Twilio."""
    normalized = normalize_br_phone(phone)
    return f"whatsapp:+55{normalized}"
