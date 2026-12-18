import logging
import os
from fastapi import APIRouter, Request, HTTPException
from twilio.request_validator import RequestValidator

from app.database import get_connection
from app.services import consent_service
from app.services.whatsapp import send_initial_consent_template, send_freeform_text
from app.utils import normalize_br_phone, phone_lookup_variants, today_brt

logger = logging.getLogger(__name__)
router = APIRouter()


def validate_twilio_request(request: Request, form_data: dict) -> bool:
    auth_token = os.getenv("TWILIO_AUTH_TOKEN")
    if not auth_token:
        logger.error("[Webhook] TWILIO_AUTH_TOKEN não configurado")
        return False

    validator = RequestValidator(auth_token)
    signature = request.headers.get("X-Twilio-Signature", "")

    # Corrige http -> https quando rodando atrás de proxy reverso (ex.: Railway)
    url = str(request.url)
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").lower()
    if url.startswith("http://") and (
        forwarded_proto == "https"
        or request.url.hostname not in ("localhost", "127.0.0.1")
    ):
        url = url.replace("http://", "https://", 1)

    return validator.validate(url, dict(form_data), signature)


@router.post("/whatsapp")
async def whatsapp_webhook(request: Request):
    form_data = await request.form()

    if not validate_twilio_request(request, dict(form_data)):
        logger.warning("[Webhook] Requisição inválida — assinatura Twilio não confere")
        raise HTTPException(status_code=403, detail="Requisição inválida")

    raw_from = str(form_data.get("From", ""))
    phone = normalize_br_phone(raw_from)
    message = str(form_data.get("Body", "")).strip()
    button_payload = str(form_data.get("ButtonPayload", "")).strip().lower()
    message_sid = str(form_data.get("MessageSid", "")).strip()

    response_text = button_payload if button_payload else message.lower()

    logger.info(f"[Webhook] Telefone: {phone} | Mensagem: '{message}' | Payload: '{button_payload}' | SID: {message_sid}")

    conn = get_connection()
    cursor = conn.cursor()

    try:
        # 1. Idempotência: evita reprocessar retries da Twilio
        if message_sid and consent_service.is_message_processed(cursor, message_sid):
            logger.info(f"[Webhook] Mensagem duplicada ignorada: {message_sid}")
            return {"status": "duplicate_ignored"}

        # 2. Fluxo de consentimento (botões Aceito/Não aceito e comandos PARAR/ACEITAR)
        consent_row = consent_service.get_consent_by_phone(cursor, phone)

        if consent_row is not None:
            if button_payload in consent_service.CONSENT_BUTTON_PAYLOADS:
                result = consent_service.handle_consent_button(cursor, consent_row, button_payload, message_sid)
                if message_sid:
                    consent_service.mark_message_processed(cursor, message_sid)
                conn.commit()

                if result.get("reply_text"):
                    send_freeform_text(phone, result["reply_text"])
                return {"status": result["status"]}

            consent_result = consent_service.handle_consent_free_text(cursor, consent_row, message, message_sid)
            if consent_result is not None:
                if message_sid:
                    consent_service.mark_message_processed(cursor, message_sid)
                conn.commit()

                action = consent_result["action"]
                if action == "resend_initial_template":
                    send_initial_consent_template(phone, consent_result["patient_name"])
                elif action == "send_freeform_reply" and consent_result.get("reply_text"):
                    send_freeform_text(phone, consent_result["reply_text"])

                return {"status": consent_result["status"]}

        # 3. Fluxo de confirmação de dose ("tomei")
        if "tomei" not in response_text:
            logger.info(f"[Webhook] Resposta ignorada: {response_text}")
            return {"status": "ignored"}

        # Apenas pacientes com consentimento ativo podem confirmar doses via WhatsApp
        if consent_row is None or consent_row[2] != "accepted":
            logger.info(f"[Webhook] Confirmação 'tomei' bloqueada — paciente sem consentimento ativo ({phone})")
            return {"status": "consent_required"}

        today = today_brt()
        variants = phone_lookup_variants(phone)

        # Acha a dose pendente mais próxima de hoje para prescrição/medicamento ativos
        cursor.execute(
            """
            SELECT d.id, p.patient_id, m.prescription_id, ms.scheduled_time
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            JOIN prescriptions p ON p.id = m.prescription_id
            JOIN users u ON u.id = p.patient_id
            JOIN patient_consent pc ON pc.patient_id = u.id AND pc.status = 'accepted'
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = u.id
            WHERE d.scheduled_date = %s
              AND d.status = 'pending'
              AND m.status = 'active'
              AND p.status = 'active'
              AND dl.id IS NULL
              AND u.role = 'patient'
              AND REGEXP_REPLACE(COALESCE(u.phone, ''), '[^0-9]', '', 'g') = ANY(%s)
            ORDER BY d.reminder_sent DESC, ms.scheduled_time ASC
            LIMIT 1
            """,
            (today, variants),
        )

        row = cursor.fetchone()
        if not row:
            logger.info(f"[Webhook] Nenhuma dose pendente ativa hoje para {phone}")
            return {"status": "no_pending_dose"}

        _reference_dose_id, patient_id, prescription_id, scheduled_time = row

        # Busca TODAS as doses pendentes ativas da mesma prescrição + mesmo horário
        cursor.execute(
            """
            SELECT d.id
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = %s
            WHERE m.prescription_id = %s
              AND m.status = 'active'
              AND ms.scheduled_time = %s
              AND d.scheduled_date = %s
              AND d.status = 'pending'
              AND dl.id IS NULL
            """,
            (patient_id, prescription_id, scheduled_time, today),
        )

        dose_ids = [r[0] for r in cursor.fetchall()]

        for dose_id in dose_ids:
            cursor.execute(
                """
                INSERT INTO dose_logs (dose_id, patient_id)
                VALUES (%s, %s)
                ON CONFLICT (dose_id, patient_id) DO NOTHING
                """,
                (dose_id, patient_id),
            )

        if dose_ids:
            cursor.execute(
                "UPDATE doses SET status = 'taken' WHERE id = ANY(%s)",
                (dose_ids,),
            )

        if message_sid:
            consent_service.mark_message_processed(cursor, message_sid)

        conn.commit()

        logger.info(
            f"[Webhook] {len(dose_ids)} dose(s) registrada(s) para paciente {patient_id} "
            f"— prescrição {prescription_id} às {scheduled_time}"
        )
        return {"status": "success", "doses_registered": len(dose_ids)}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Webhook] Erro ao processar mensagem: {e}")
        return {"status": "error"}
    finally:
        cursor.close()
        conn.close()
