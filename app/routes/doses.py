import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, Depends

from app.auth import require_role
from app.database import get_connection
from app.utils import today_brt

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/today/{patient_id}")
def get_today_doses(patient_id: int, current_user: dict = Depends(require_role("patient"))):
    if int(current_user.get("sub")) != patient_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT
                d.id AS dose_id,
                m.name AS medication_name,
                m.dosage,
                m.indication,
                ms.scheduled_time,
                CASE WHEN dl.id IS NOT NULL OR d.status = 'taken' THEN 'taken' ELSE 'pending' END AS status
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            JOIN prescriptions p ON p.id = m.prescription_id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = %s
            WHERE d.scheduled_date = %s
              AND p.patient_id = %s
              AND p.status = 'active'
              AND m.status = 'active'
              AND d.status != 'cancelled'
            ORDER BY ms.scheduled_time
            """,
            (patient_id, today_brt(), patient_id),
        )

        rows = cursor.fetchall()
        return [
            {
                "dose_id": row[0],
                "medication_name": row[1],
                "dosage": row[2],
                "indication": row[3],
                "scheduled_time": str(row[4]),
                "status": row[5],
            }
            for row in rows
        ]

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Doses] Erro ao buscar doses de hoje do paciente {patient_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


@router.post("/{dose_id}/take")
def take_dose(
    dose_id: int,
    patient_id: Optional[int] = None,
    current_user: dict = Depends(require_role("patient")),
):
    authenticated_patient_id = int(current_user.get("sub"))
    if patient_id is not None and patient_id != authenticated_patient_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Valida ownership da dose e que a prescrição/medicamento/dose estão ativos
        cursor.execute(
            """
            SELECT d.id, d.status, m.status, p.status
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN prescriptions p ON p.id = m.prescription_id
            WHERE d.id = %s AND p.patient_id = %s
            """,
            (dose_id, authenticated_patient_id),
        )
        dose_row = cursor.fetchone()
        if not dose_row:
            raise HTTPException(status_code=404, detail="Dose não encontrada")

        _d_id, dose_status, med_status, presc_status = dose_row
        if dose_status == "cancelled" or med_status != "active" or presc_status != "active":
            raise HTTPException(status_code=400, detail="Dose cancelada ou prescrição inativa")

        cursor.execute(
            "SELECT id FROM dose_logs WHERE dose_id = %s AND patient_id = %s",
            (dose_id, authenticated_patient_id),
        )
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="Dose já registrada!")

        cursor.execute(
            "INSERT INTO dose_logs (dose_id, patient_id) VALUES (%s, %s) RETURNING id",
            (dose_id, authenticated_patient_id),
        )
        cursor.execute(
            "UPDATE doses SET status = 'taken' WHERE id = %s",
            (dose_id,),
        )
        conn.commit()
        return {"message": "Dose registrada com sucesso!"}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Doses] Erro ao registrar dose {dose_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()
