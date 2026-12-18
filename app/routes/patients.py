import logging
from fastapi import APIRouter, HTTPException, Depends

from app.auth import require_role
from app.database import get_connection
from app.services import consent_service
from app.services.whatsapp import send_initial_consent_template

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/doctor/{doctor_id}")
def get_patients_by_doctor(doctor_id: int, current_user: dict = Depends(require_role("doctor"))):
    if int(current_user.get("sub")) != doctor_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT
                u.id,
                u.name,
                u.cpf,
                u.birth_date,
                u.phone,
                COALESCE(pc.status, 'pending') AS consent_status,
                pc.updated_at AS consent_updated_at,
                pc.term_version AS consent_term_version
            FROM users u
            JOIN doctor_patients dp ON dp.patient_id = u.id
            LEFT JOIN patient_consent pc ON pc.patient_id = u.id
            WHERE dp.doctor_id = %s AND u.role = 'patient'
            ORDER BY u.name
            """,
            (doctor_id,),
        )
        rows = cursor.fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "cpf": r[2],
                "birth_date": str(r[3]),
                "phone": r[4],
                "consent_status": r[5],
                "consent_updated_at": str(r[6]) if r[6] else None,
                "consent_term_version": r[7],
            }
            for r in rows
        ]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Patients] Erro ao listar pacientes do médico {doctor_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


@router.post("/{patient_id}/resend-consent")
def resend_patient_consent(patient_id: int, current_user: dict = Depends(require_role("doctor"))):
    """Reenvia o template inicial de consentimento LGPD para um paciente do médico."""
    doctor_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT u.name, u.phone, pc.id, pc.status
            FROM users u
            JOIN doctor_patients dp ON dp.patient_id = u.id
            LEFT JOIN patient_consent pc ON pc.patient_id = u.id
            WHERE dp.doctor_id = %s AND u.id = %s AND u.role = 'patient'
            """,
            (doctor_id, patient_id),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Paciente não encontrado ou sem vínculo com o médico")

        name, phone, consent_id, status = row
        if not phone:
            raise HTTPException(status_code=400, detail="Paciente não possui telefone cadastrado")

        if status == "accepted":
            raise HTTPException(status_code=400, detail="Paciente já possui consentimento ativo")

        if consent_id is None:
            consent_service.ensure_consent_record(
                cursor,
                patient_id=patient_id,
                term_version=consent_service.CONSENT_TERM_VERSION,
                source_channel="doctor_resend",
            )
        elif status in ("declined", "revoked"):
            consent_service.transition_consent(
                cursor,
                consent_id=consent_id,
                new_status="pending",
                source_message_sid=None,
                source_channel="doctor_resend",
            )

        conn.commit()

        sent = send_initial_consent_template(phone, name)
        if not sent:
            raise HTTPException(
                status_code=502,
                detail="Falha ao enviar mensagem de consentimento via WhatsApp",
            )

        return {
            "message": "Template de consentimento reenviado com sucesso",
            "patient_id": patient_id,
            "consent_status": "pending",
        }

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Patients] Erro ao reenviar consentimento para paciente {patient_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()
