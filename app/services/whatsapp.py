import json
import logging
import os
import requests
from dotenv import load_dotenv

from app.utils import format_whatsapp_to

load_dotenv()

logger = logging.getLogger(__name__)

account_sid = os.getenv("TWILIO_ACCOUNT_SID")
auth_token = os.getenv("TWILIO_AUTH_TOKEN")
twilio_number = os.getenv("TWILIO_WHATSAPP_NUMBER")
template_sid = os.getenv("TWILIO_TEMPLATE_SID")
template_group_sid = os.getenv("TWILIO_TEMPLATE_GROUP_SID")
template_consent_sid = os.getenv("TWILIO_TEMPLATE_CONSENT_SID")

TWILIO_TIMEOUT_SECONDS = 15

if not all([account_sid, auth_token, twilio_number, template_sid, template_group_sid]):
    raise RuntimeError("Variáveis de ambiente obrigatórias do Twilio não configuradas corretamente")

if not template_consent_sid:
    logger.warning(
        "[WhatsApp] TWILIO_TEMPLATE_CONSENT_SID não configurado — "
        "envios do template inicial de consentimento serão ignorados até a configuração."
    )


def _post_twilio_message(phone: str, payload: dict) -> bool:
    if not phone:
        logger.warning("[WhatsApp] Telefone vazio — envio cancelado.")
        return False

    try:
        formatted_phone = format_whatsapp_to(phone)
        url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"

        data = {
            "From": twilio_number,
            "To": formatted_phone,
            **payload,
        }

        logger.info(f"[WhatsApp] Enviando para {formatted_phone}")
        response = requests.post(
            url,
            data=data,
            auth=(account_sid, auth_token),
            timeout=TWILIO_TIMEOUT_SECONDS,
        )

        if response.status_code in (200, 201):
            result = response.json()
            logger.info(f"[WhatsApp] Mensagem enviada para {formatted_phone}: {result.get('sid')}")
            return True

        logger.error(f"[WhatsApp] Erro HTTP {response.status_code} ao enviar para {formatted_phone}: {response.text[:300]}")
        return False

    except Exception as e:
        logger.error(f"[WhatsApp] Falha ao enviar mensagem para {phone}: {e}")
        return False


def _send_template(phone: str, content_sid: str, content_variables: dict | None = None) -> bool:
    if not content_sid:
        logger.error("[WhatsApp] ContentSid não configurado — template não enviado.")
        return False

    payload = {"ContentSid": content_sid}
    if content_variables is not None:
        payload["ContentVariables"] = json.dumps(content_variables)

    logger.info(f"[WhatsApp] Template: {content_sid} | Variáveis: {content_variables}")
    return _post_twilio_message(phone, payload)


def send_reminder(phone: str, medication_name: str, dosage: str) -> bool:
    """Envia lembrete de um único medicamento (template original)."""
    return _send_template(phone, template_sid, {"1": medication_name, "2": dosage})


def send_grouped_reminder(phone: str, medications: list[dict]) -> bool:
    """Envia lembrete agrupado de vários medicamentos no mesmo horário."""
    medication_list = "\n".join(f"• {m['name']} {m['dosage']}" for m in medications)
    return _send_template(phone, template_group_sid, {"1": medication_list})


def send_initial_consent_template(phone: str, patient_name: str) -> bool:
    """Envia o template inicial de Termos de Uso e Política de Privacidade (LGPD)."""
    consent_sid = os.getenv("TWILIO_TEMPLATE_CONSENT_SID") or template_consent_sid
    if not consent_sid:
        logger.error(
            "[WhatsApp] TWILIO_TEMPLATE_CONSENT_SID não configurado; "
            f"não foi possível enviar consentimento para {phone}."
        )
        return False
    return _send_template(phone, consent_sid, {"1": patient_name})


def send_freeform_text(phone: str, body: str) -> bool:
    """
    Envia mensagem de texto livre dentro da janela de 24h aberta pela mensagem do paciente
    (usado para confirmações de aceite, recusa e interrupção de lembretes).
    """
    return _post_twilio_message(phone, {"Body": body})
