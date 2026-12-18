import logging
from datetime import timedelta
from fastapi import APIRouter, HTTPException, Depends

from app.auth import get_current_user, require_role
from app.database import get_connection
from app.utils import now_brt

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/overview/{doctor_id}")
def get_dashboard_overview(doctor_id: int, current_user: dict = Depends(require_role("doctor"))):
    if int(current_user.get("sub")) != doctor_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        now_naive = now_brt().replace(tzinfo=None)

        cursor.execute(
            """
            SELECT COUNT(DISTINCT dp.patient_id)
            FROM doctor_patients dp
            JOIN users u ON u.id = dp.patient_id
            WHERE dp.doctor_id = %s AND u.role = 'patient'
            """,
            (doctor_id,),
        )
        total_patients = cursor.fetchone()[0]

        # Contabiliza apenas medicamentos ativos em active_medications e apenas doses já vencidas (ou já tomadas) na adesão
        cursor.execute(
            """
            SELECT
                u.id,
                u.name,
                DATE_PART('year', AGE(u.birth_date)) AS age,
                COUNT(DISTINCT m.id) FILTER (WHERE m.status = 'active' AND p.status = 'active') AS active_medications,
                COUNT(d.id) FILTER (
                    WHERE d.status != 'cancelled'
                      AND ((d.scheduled_date + ms.scheduled_time) <= %s OR dl.id IS NOT NULL)
                ) AS total_doses,
                COUNT(dl.id) FILTER (
                    WHERE d.status != 'cancelled'
                      AND ((d.scheduled_date + ms.scheduled_time) <= %s OR dl.id IS NOT NULL)
                ) AS taken_doses,
                COALESCE(pc.status, 'pending') AS consent_status
            FROM doctor_patients dp
            JOIN users u ON u.id = dp.patient_id
            LEFT JOIN patient_consent pc ON pc.patient_id = u.id
            LEFT JOIN prescriptions p ON p.patient_id = u.id AND p.doctor_id = dp.doctor_id
            LEFT JOIN medications m ON m.prescription_id = p.id
            LEFT JOIN doses d ON d.medication_id = m.id
            LEFT JOIN medication_schedules ms ON ms.id = d.schedule_id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = u.id
            WHERE dp.doctor_id = %s
              AND u.role = 'patient'
            GROUP BY u.id, u.name, u.birth_date, pc.status
            ORDER BY u.name
            """,
            (now_naive, now_naive, doctor_id),
        )

        rows = cursor.fetchall()
        patients = []
        high_adherence = 0
        low_adherence = 0
        total_adherence = 0.0
        patients_with_doses = 0

        for row in rows:
            total_doses = row[4] or 0
            taken_doses = row[5] or 0
            adherence = round((taken_doses * 100.0) / total_doses, 2) if total_doses > 0 else 0.0

            if total_doses > 0:
                patients_with_doses += 1
                total_adherence += adherence
                if adherence >= 80:
                    high_adherence += 1
                else:
                    low_adherence += 1

            patients.append(
                {
                    "patient_id": row[0],
                    "name": row[1],
                    "age": int(row[2]) if row[2] is not None else None,
                    "active_medications": row[3] or 0,
                    "total_doses": total_doses,
                    "taken_doses": taken_doses,
                    "adherence": adherence,
                    "consent_status": row[6],
                }
            )

        general_adherence = round(total_adherence / patients_with_doses, 2) if patients_with_doses else 0
        high_adherence_pct = round(high_adherence * 100 / patients_with_doses, 2) if patients_with_doses else 0
        low_adherence_pct = round(low_adherence * 100 / patients_with_doses, 2) if patients_with_doses else 0

        return {
            "total_patients": total_patients,
            "general_adherence": general_adherence,
            "high_adherence_percentage": high_adherence_pct,
            "low_adherence_percentage": low_adherence_pct,
            "patients": patients,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Dashboard] Erro no overview do médico {doctor_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


@router.get("/patient/{patient_id}")
def get_patient_dashboard(patient_id: int, current_user: dict = Depends(get_current_user)):
    role = current_user.get("role")
    user_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        if role == "patient" and user_id != patient_id:
            raise HTTPException(status_code=403, detail="Acesso negado")

        if role == "doctor":
            cursor.execute(
                "SELECT 1 FROM doctor_patients WHERE doctor_id = %s AND patient_id = %s",
                (user_id, patient_id),
            )
            if not cursor.fetchone():
                raise HTTPException(status_code=403, detail="Acesso negado")

        cursor.execute(
            """
            SELECT u.name, u.phone, DATE_PART('year', AGE(u.birth_date)) AS age,
                   COALESCE(pc.status, 'pending') AS consent_status
            FROM users u
            LEFT JOIN patient_consent pc ON pc.patient_id = u.id
            WHERE u.id = %s AND u.role = 'patient'
            """,
            (patient_id,),
        )
        patient_info = cursor.fetchone()
        if not patient_info:
            raise HTTPException(status_code=404, detail="Paciente não encontrado")

        now_naive = now_brt().replace(tzinfo=None)
        today = now_naive.date()
        thirty_days_ago = today - timedelta(days=30)

        cursor.execute(
            """
            SELECT
                COUNT(d.id) AS total_doses,
                COUNT(dl.id) AS taken_doses,
                ROUND(COUNT(dl.id) * 100.0 / NULLIF(COUNT(d.id), 0), 2) AS adherence
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            JOIN prescriptions p ON p.id = m.prescription_id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = %s
            WHERE p.patient_id = %s
              AND d.status != 'cancelled'
              AND ((d.scheduled_date + ms.scheduled_time) <= %s OR dl.id IS NOT NULL)
            """,
            (patient_id, patient_id, now_naive),
        )
        general = cursor.fetchone()
        total_doses = general[0] or 0
        taken_doses = general[1] or 0
        general_adherence = float(general[2]) if general[2] is not None else 0.0
        missed_doses = total_doses - taken_doses

        cursor.execute(
            """
            SELECT
                d.scheduled_date,
                COUNT(d.id) AS total_doses,
                COUNT(dl.id) AS taken_doses,
                ROUND(COUNT(dl.id) * 100.0 / NULLIF(COUNT(d.id), 0), 2) AS adherence
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            JOIN prescriptions p ON p.id = m.prescription_id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = %s
            WHERE p.patient_id = %s
              AND d.status != 'cancelled'
              AND d.scheduled_date >= %s
              AND ((d.scheduled_date + ms.scheduled_time) <= %s OR dl.id IS NOT NULL)
            GROUP BY d.scheduled_date
            ORDER BY d.scheduled_date
            """,
            (patient_id, patient_id, thirty_days_ago, now_naive),
        )
        daily_rows = cursor.fetchall()

        daily_adherence = []
        consecutive_days = 0
        for row in daily_rows:
            adherence = float(row[3]) if row[3] is not None else 0.0
            if adherence == 100.0:
                consecutive_days += 1
            else:
                consecutive_days = 0
            daily_adherence.append(
                {
                    "date": str(row[0]),
                    "total_doses": row[1],
                    "taken_doses": row[2],
                    "adherence": adherence,
                }
            )

        cursor.execute(
            """
            SELECT
                DATE_TRUNC('week', d.scheduled_date) AS week,
                COUNT(d.id) AS total_doses,
                COUNT(dl.id) AS taken_doses,
                ROUND(COUNT(dl.id) * 100.0 / NULLIF(COUNT(d.id), 0), 2) AS adherence
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            JOIN prescriptions p ON p.id = m.prescription_id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = %s
            WHERE p.patient_id = %s
              AND d.status != 'cancelled'
              AND d.scheduled_date >= %s
              AND ((d.scheduled_date + ms.scheduled_time) <= %s OR dl.id IS NOT NULL)
            GROUP BY week
            ORDER BY week
            """,
            (patient_id, patient_id, thirty_days_ago, now_naive),
        )
        weekly_rows = cursor.fetchall()

        weekly_adherence = [
            {
                "week": str(row[0])[:10],
                "total_doses": row[1],
                "taken_doses": row[2],
                "adherence": float(row[3]) if row[3] is not None else 0.0,
            }
            for row in weekly_rows
        ]

        cursor.execute(
            """
            SELECT
                m.id AS medication_id,
                m.name,
                ms.scheduled_time,
                COUNT(d.id) AS total_doses,
                COUNT(dl.id) AS taken_doses,
                ROUND(COUNT(dl.id) * 100.0 / NULLIF(COUNT(d.id), 0), 2) AS adherence
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            JOIN prescriptions p ON p.id = m.prescription_id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = %s
            WHERE p.patient_id = %s
              AND d.status != 'cancelled'
              AND ((d.scheduled_date + ms.scheduled_time) <= %s OR dl.id IS NOT NULL)
            GROUP BY m.id, m.name, ms.scheduled_time
            ORDER BY adherence ASC NULLS LAST
            """,
            (patient_id, patient_id, now_naive),
        )
        medication_rows = cursor.fetchall()

        medication_adherence = [
            {
                "medication_id": row[0],
                "name": row[1],
                "scheduled_time": str(row[2]),
                "total_doses": row[3],
                "taken_doses": row[4],
                "adherence": float(row[5]) if row[5] is not None else 0.0,
            }
            for row in medication_rows
        ]

        return {
            "patient_name": patient_info[0],
            "patient_phone": patient_info[1],
            "patient_age": int(patient_info[2]) if patient_info[2] is not None else None,
            "consent_status": patient_info[3],
            "total_doses": total_doses,
            "taken_doses": taken_doses,
            "general_adherence": general_adherence,
            "missed_doses": missed_doses,
            "consecutive_days": consecutive_days,
            "daily_adherence": daily_adherence,
            "weekly_adherence": weekly_adherence,
            "medication_adherence": medication_adherence,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Dashboard] Erro no dashboard do paciente {patient_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()
