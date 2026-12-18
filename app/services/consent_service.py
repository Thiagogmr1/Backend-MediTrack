"""
Serviço de gerenciamento de consentimento (LGPD) e opt-out via WhatsApp.

Estados possíveis em `patient_consent.status`:
- pending  : aguardando manifestação do paciente (não recebe lembretes)
- accepted : consentimento ativo (recebe lembretes normalmente)
- declined : recusou o convite inicial (não recebe lembretes)
- revoked  : revogou o consentimento após aceite / enviou PARAR (não recebe lembretes)

Regras de negócio:
- Botão "accept"  : ativa consentimento e confirma ao paciente.
- Botão "decline" : se pending -> declined; se accepted -> revoked (respeita opt-out).
- Texto livre de opt-out (PARAR, PARE, STOP, CANCELAR, SAIR, DESATIVAR, NÃO QUERO MAIS...):
  revoga imediatamente o consentimento, interrompe lembretes, grava histórico e confirma ao paciente.
- Texto livre de reativação (ACEITAR, ATIVAR, REATIVAR, QUERO RECEBER):
  se declined/revoked -> volta para pending e reenvia o template inicial com os termos;
  se pending -> reenvia o template inicial.
"""
import logging
import re
import unicodedata

from app.utils import phone_lookup_variants

logger = logging.getLogger(__name__)

CONSENT_TERM_VERSION = "1.0"

BTN_ACCEPT = "accept"
BTN_DECLINE = "decline"
CONSENT_BUTTON_PAYLOADS = {BTN_ACCEPT, BTN_DECLINE}

STOP_EXACT_COMMANDS = {
    "PARE",
    "PARAR",
    "STOP",
    "CANCELAR",
    "SAIR",
    "DESATIVAR",
    "DESCADASTRAR",
    "INTERROMPER",
    "NAO QUERO",
    "NAO QUERO MAIS",
}

STOP_PREFIXES = (
    "PARE ",
    "PARAR ",
    "STOP ",
    "CANCELAR ",
    "DESATIVAR ",
    "NAO QUERO ",
)

REACTIVATE_EXACT_COMMANDS = {
    "ACEITAR",
    "ATIVAR",
    "REATIVAR",
    "QUERO RECEBER",
    "CONTINUAR",
}

ACCEPT_CONFIRMATION_MESSAGE = (
    "Consentimento registrado com sucesso! A partir de agora você receberá "
    "seus lembretes de medicação por aqui. Se quiser interromper os lembretes "
    "a qualquer momento, basta enviar PARAR."
)

ALREADY_ACCEPTED_MESSAGE = (
    "Seu consentimento já está ativo e seus lembretes de medicação estão habilitados. "
    "Se desejar interromper os lembretes, envie PARAR."
)

DECLINE_CONFIRMATION_MESSAGE = (
    "Entendido! Você não receberá lembretes de medicação pelo WhatsApp. "
    "Caso mude de ideia no futuro, basta enviar ACEITAR nesta conversa para "
    "receber novamente os termos e ativar os lembretes."
)

STOP_CONFIRMATION_MESSAGE = (
    "Seus lembretes de medicação pelo WhatsApp foram interrompidos imediatamente. "
    "Recomendamos informar seu médico caso tenha alterado ou suspendido o tratamento. "
    "Se quiser voltar a receber os lembretes no futuro, envie ACEITAR nesta conversa."
)


def normalize_command(text: str | None) -> str:
    """Remove acentos e pontuação, colapsa espaços e converte para maiúsculas."""
    raw = (text or "").strip().upper()
    no_accents = "".join(
        c for c in unicodedata.normalize("NFD", raw) if unicodedata.category(c) != "Mn"
    )
    cleaned = re.sub(r"[^A-Z0-9\s]", " ", no_accents)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_stop_command(text: str | None) -> bool:
    normalized = normalize_command(text)
    if not normalized:
        return False
    if normalized in STOP_EXACT_COMMANDS:
        return True
    return any(normalized.startswith(prefix) for prefix in STOP_PREFIXES)


def is_reactivate_command(text: str | None) -> bool:
    normalized = normalize_command(text)
    return normalized in REACTIVATE_EXACT_COMMANDS


def is_message_processed(cursor, message_sid: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM processed_whatsapp_messages WHERE message_sid = %s",
        (message_sid,),
    )
    return cursor.fetchone() is not None


def mark_message_processed(cursor, message_sid: str) -> None:
    cursor.execute(
        "INSERT INTO processed_whatsapp_messages (message_sid) VALUES (%s) ON CONFLICT DO NOTHING",
        (message_sid,),
    )


def ensure_consent_record(
    cursor,
    patient_id: int,
    term_version: str = CONSENT_TERM_VERSION,
    source_channel: str = "registration",
) -> int:
    """Cria o registro inicial de consentimento como 'pending' caso ainda não exista."""
    cursor.execute(
        """
        INSERT INTO patient_consent (patient_id, status, term_version)
        VALUES (%s, 'pending', %s)
        ON CONFLICT (patient_id) DO NOTHING
        RETURNING id
        """,
        (patient_id, term_version),
    )
    row = cursor.fetchone()
    if row:
        consent_id = row[0]
        cursor.execute(
            """
            INSERT INTO consent_status_history (patient_consent_id, status, source_message_sid, source_channel)
            VALUES (%s, 'pending', NULL, %s)
            """,
            (consent_id, source_channel),
        )
        return consent_id

    cursor.execute("SELECT id FROM patient_consent WHERE patient_id = %s", (patient_id,))
    return cursor.fetchone()[0]


def get_consent_by_phone(cursor, phone: str):
    """
    Busca o registro de consentimento pelo telefone (cobrindo variantes com/sem 9º dígito e DDI 55).
    Retorna (patient_consent_id, patient_id, status, patient_name) ou None.
    """
    variants = phone_lookup_variants(phone)
    if not variants:
        return None

    cursor.execute(
        """
        SELECT pc.id, pc.patient_id, pc.status, u.name
        FROM patient_consent pc
        JOIN users u ON u.id = pc.patient_id
        WHERE u.role = 'patient'
          AND REGEXP_REPLACE(COALESCE(u.phone, ''), '[^0-9]', '', 'g') = ANY(%s)
        ORDER BY pc.updated_at DESC, pc.id DESC
        LIMIT 1
        """,
        (variants,),
    )
    return cursor.fetchone()


def transition_consent(
    cursor,
    consent_id: int,
    new_status: str,
    source_message_sid: str | None = None,
    source_channel: str = "whatsapp",
) -> None:
    cursor.execute(
        "UPDATE patient_consent SET status = %s, updated_at = NOW() WHERE id = %s",
        (new_status, consent_id),
    )
    cursor.execute(
        """
        INSERT INTO consent_status_history (patient_consent_id, status, source_message_sid, source_channel)
        VALUES (%s, %s, %s, %s)
        """,
        (consent_id, new_status, source_message_sid, source_channel),
    )


def handle_consent_button(cursor, consent_row, button_payload: str, message_sid: str) -> dict:
    """Processa clique nos botões Aceito/Não aceito com validação de estado."""
    consent_id, patient_id, current_status, _patient_name = consent_row

    if button_payload == BTN_ACCEPT:
        if current_status == "accepted":
            return {"status": "already_accepted", "reply_text": ALREADY_ACCEPTED_MESSAGE}

        transition_consent(cursor, consent_id, "accepted", message_sid, source_channel="whatsapp_button")
        logger.info(f"[Consent] Paciente {patient_id} aceitou os termos ({current_status} -> accepted)")
        return {"status": "accepted", "reply_text": ACCEPT_CONFIRMATION_MESSAGE}

    if button_payload == BTN_DECLINE:
        if current_status in ("declined", "revoked"):
            return {"status": f"already_{current_status}", "reply_text": None}

        new_status = "revoked" if current_status == "accepted" else "declined"
        reply_text = STOP_CONFIRMATION_MESSAGE if new_status == "revoked" else DECLINE_CONFIRMATION_MESSAGE
        transition_consent(cursor, consent_id, new_status, message_sid, source_channel="whatsapp_button")
        logger.info(f"[Consent] Paciente {patient_id} recusou/revogou ({current_status} -> {new_status})")
        return {"status": new_status, "reply_text": reply_text}

    return {"status": "unknown_payload_ignored", "reply_text": None}


def handle_consent_free_text(cursor, consent_row, body: str, message_sid: str) -> dict | None:
    """
    Trata comandos de texto livre relacionados a opt-out e reativação de consentimento.
    Retorna dict com 'action' quando reconhecido, ou None para seguir o fluxo normal ('tomei').
    """
    consent_id, patient_id, current_status, patient_name = consent_row

    if is_stop_command(body):
        if current_status not in ("revoked", "declined"):
            transition_consent(cursor, consent_id, "revoked", message_sid, source_channel="whatsapp_stop")
            logger.info(f"[Consent] Paciente {patient_id} solicitou opt-out ({current_status} -> revoked)")
        else:
            logger.info(f"[Consent] Paciente {patient_id} enviou opt-out já estando '{current_status}'")

        return {
            "action": "send_freeform_reply",
            "status": "revoked",
            "reply_text": STOP_CONFIRMATION_MESSAGE,
        }

    if is_reactivate_command(body):
        if current_status in ("declined", "revoked"):
            transition_consent(cursor, consent_id, "pending", message_sid, source_channel="whatsapp_reactivate")
            logger.info(f"[Consent] Paciente {patient_id} solicitou reativação ({current_status} -> pending)")
            return {
                "action": "resend_initial_template",
                "status": "pending",
                "patient_name": patient_name,
            }

        if current_status == "pending":
            return {
                "action": "resend_initial_template",
                "status": "pending",
                "patient_name": patient_name,
            }

        return {
            "action": "send_freeform_reply",
            "status": "already_accepted",
            "reply_text": ALREADY_ACCEPTED_MESSAGE,
        }

    return None
