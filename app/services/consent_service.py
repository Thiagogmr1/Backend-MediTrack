"""
Lógica de consentimento — versão final.
- Aceito/Não aceito: sem confirmação extra.
- ACEITAR (texto livre, estando declined): reenvia o template inicial.
- Pare/Parar (texto livre, a qualquer momento): só responde com orientação
  fixa para contatar o médico. Não muda status nenhum.
"""
import logging
import unicodedata

logger = logging.getLogger(__name__)

BTN_ACCEPT = "accept"
BTN_DECLINE = "decline"
CONSENT_BUTTON_PAYLOADS = {BTN_ACCEPT, BTN_DECLINE}

CMD_ACCEPT_AGAIN = "ACEITAR"
CMD_STOP = {"PARE", "PARAR"}

STOP_ORIENTATION_MESSAGE = (
    "Para interromper o recebimento de lembretes de medicação, entre em "
    "contato com o médico responsável pelo seu cadastro e solicite a "
    "suspensão ou o encerramento da sua prescrição. Essa é uma decisão que "
    "precisa ser registrada por ele(a), junto ao seu acompanhamento de "
    "tratamento."
)


def normalize_command(text: str) -> str:
    """Upper-case, sem acento, sem espaço nas pontas — para comparar comandos de texto livre."""
    text = (text or "").strip().upper()
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


def is_message_processed(cursor, message_sid: str) -> bool:
    cursor.execute("SELECT 1 FROM processed_whatsapp_messages WHERE message_sid = %s", (message_sid,))
    return cursor.fetchone() is not None


def mark_message_processed(cursor, message_sid: str):
    cursor.execute(
        "INSERT INTO processed_whatsapp_messages (message_sid) VALUES (%s) ON CONFLICT DO NOTHING",
        (message_sid,),
    )


def get_consent_by_phone(cursor, phone: str):
    """
    Busca o registro de consentimento pelo telefone, com a mesma normalização
    (REGEXP_REPLACE) usada no restante do app. Também traz o nome do paciente,
    necessário para reenviar o template inicial (variável {{1}}).
    Retorna (patient_consent_id, patient_id, status, patient_name) ou None.
    """
    cursor.execute(
        """
        SELECT pc.id, pc.patient_id, pc.status, u.name
        FROM patient_consent pc
        JOIN users u ON u.id = pc.patient_id
        WHERE REGEXP_REPLACE(u.phone, '[^0-9]', '', 'g') = REGEXP_REPLACE(%s, '[^0-9]', '', 'g')
        """,
        (phone,),
    )
    return cursor.fetchone()


def _transition(cursor, consent_id: int, new_status: str, source_message_sid: str | None):
    cursor.execute(
        "UPDATE patient_consent SET status = %s, updated_at = NOW() WHERE id = %s",
        (new_status, consent_id),
    )
    cursor.execute(
        "INSERT INTO consent_status_history (patient_consent_id, status, source_message_sid) VALUES (%s, %s, %s)",
        (consent_id, new_status, source_message_sid),
    )


def handle_consent_button(cursor, consent_row, button_payload: str, message_sid: str):
    """Processa clique em Aceito/Não aceito. Sem etapa de confirmação extra."""
    consent_id, patient_id, status, patient_name = consent_row

    if button_payload == BTN_ACCEPT:
        _transition(cursor, consent_id, "accepted", message_sid)
        # TODO: liberar agendamento dos lembretes de medicamento para este paciente
        return {"status": "accepted"}

    if button_payload == BTN_DECLINE:
        _transition(cursor, consent_id, "declined", message_sid)
        # TODO: notificar painel do médico que o paciente está sem consentimento ativo
        return {"status": "declined"}

    return {"status": "unknown_payload_ignored"}


def handle_consent_free_text(cursor, consent_row, body: str, message_sid: str):
    """
    Trata comandos de texto livre:
    - ACEITAR (só se status == declined): marca para reenvio do template inicial.
    - Pare/Parar (qualquer status): sinaliza para enviar a orientação fixa.
    Retorna um dict com uma "action" para o webhook decidir o que disparar,
    ou None se o texto não for um comando reconhecido — o caller segue então
    para o fluxo normal (ex.: registro de dose "tomei").
    """
    consent_id, patient_id, status, patient_name = consent_row
    normalized = normalize_command(body)

    if normalized == CMD_ACCEPT_AGAIN and status == "declined":
        _transition(cursor, consent_id, "pending", message_sid)
        return {"action": "resend_initial_template", "patient_name": patient_name}

    if normalized in CMD_STOP:
        # Não muda status nenhum — só orienta.
        return {"action": "send_stop_orientation"}

    return None  # não é comando de consentimento — segue fluxo normal