import logging
import statistics
from datetime import date, timedelta
from fastapi import APIRouter, HTTPException, Depends

from app.auth import get_current_user, require_role
from app.database import get_connection
from app.utils import now_brt, today_brt

logger = logging.getLogger(__name__)
router = APIRouter()

AGE_GROUP_ORDER = ("Até 29", "30 a 44", "45 a 59", "60 ou mais")


def _calculate_age(birth_date, reference_date: date) -> int | None:
    if birth_date is None:
        return None
    if isinstance(birth_date, str):
        birth_date = date.fromisoformat(birth_date[:10])
    return (
        reference_date.year
        - birth_date.year
        - ((reference_date.month, reference_date.day) < (birth_date.month, birth_date.day))
    )


def _classify_age_group(age: int | None) -> str | None:
    if age is None:
        return None
    if age < 30:
        return "Até 29"
    if age <= 44:
        return "30 a 44"
    if age <= 59:
        return "45 a 59"
    return "60 ou mais"


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round((numerator / denominator) * 100.0, 1)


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


@router.get("/metrics/{doctor_id}")
def get_doctor_metrics(doctor_id: int, current_user: dict = Depends(require_role("doctor"))):
    if int(current_user.get("sub")) != doctor_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        today = today_brt()

        # 1. Totais de prescrições e medicamentos exclusivamente dos pacientes vinculados ao médico
        cursor.execute(
            """
            SELECT
                COUNT(DISTINCT p.id) AS total_prescriptions,
                COUNT(DISTINCT p.id) FILTER (WHERE p.status = 'active') AS active_prescriptions,
                COUNT(DISTINCT m.id) AS total_medications
            FROM doctor_patients dp
            JOIN users u ON u.id = dp.patient_id AND u.role = 'patient'
            LEFT JOIN prescriptions p ON p.patient_id = u.id AND p.doctor_id = dp.doctor_id
            LEFT JOIN medications m ON m.prescription_id = p.id
            WHERE dp.doctor_id = %s
            """,
            (doctor_id,),
        )
        presc_row = cursor.fetchone()
        total_prescriptions = presc_row[0] or 0
        active_prescriptions = presc_row[1] or 0
        total_medications = presc_row[2] or 0

        # 2. Métricas por paciente vinculado (apenas doses com reminder_sent = TRUE entram na adesão)
        cursor.execute(
            """
            SELECT
                u.id AS patient_id,
                u.name,
                u.birth_date,
                COUNT(DISTINCT m.id) FILTER (WHERE m.status = 'active' AND p.status = 'active') AS active_medications,
                COUNT(DISTINCT d.id) FILTER (WHERE d.reminder_sent = TRUE) AS reminders_sent,
                COUNT(DISTINCT d.id) FILTER (
                    WHERE d.reminder_sent = TRUE AND (dl.id IS NOT NULL OR d.status = 'taken')
                ) AS reminders_confirmed,
                COUNT(DISTINCT d.scheduled_date) FILTER (WHERE d.reminder_sent = TRUE) AS patient_days_with_reminder,
                COUNT(DISTINCT d.scheduled_date) FILTER (
                    WHERE d.reminder_sent = TRUE AND (dl.id IS NOT NULL OR d.status = 'taken')
                ) AS patient_days_with_interaction,
                MIN(d.scheduled_date) FILTER (WHERE d.reminder_sent = TRUE) AS first_dose_date,
                MAX(d.scheduled_date) FILTER (WHERE d.reminder_sent = TRUE) AS last_reminder_date
            FROM doctor_patients dp
            JOIN users u ON u.id = dp.patient_id AND u.role = 'patient'
            LEFT JOIN prescriptions p ON p.patient_id = u.id AND p.doctor_id = dp.doctor_id
            LEFT JOIN medications m ON m.prescription_id = p.id
            LEFT JOIN doses d ON d.medication_id = m.id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = u.id
            WHERE dp.doctor_id = %s
            GROUP BY u.id, u.name, u.birth_date
            ORDER BY u.name
            """,
            (doctor_id,),
        )
        patient_rows = cursor.fetchall()

        # 3. Evolução semanal (semanas iniciando na segunda-feira com ao menos 1 lembrete enviado)
        cursor.execute(
            """
            SELECT
                DATE_TRUNC('week', d.scheduled_date)::date AS week_start,
                COUNT(DISTINCT d.id) AS reminders_sent,
                COUNT(DISTINCT d.id) FILTER (WHERE dl.id IS NOT NULL OR d.status = 'taken') AS reminders_confirmed
            FROM doctor_patients dp
            JOIN users u ON u.id = dp.patient_id AND u.role = 'patient'
            JOIN prescriptions p ON p.patient_id = u.id AND p.doctor_id = dp.doctor_id
            JOIN medications m ON m.prescription_id = p.id
            JOIN doses d ON d.medication_id = m.id
            LEFT JOIN dose_logs dl ON dl.dose_id = d.id AND dl.patient_id = u.id
            WHERE dp.doctor_id = %s
              AND d.reminder_sent = TRUE
            GROUP BY week_start
            HAVING COUNT(DISTINCT d.id) > 0
            ORDER BY week_start ASC
            """,
            (doctor_id,),
        )
        weekly_rows = cursor.fetchall()

        by_patient = []
        ages = []
        age_buckets = {
            group: {"group": group, "patients": 0, "reminders_sent": 0, "reminders_confirmed": 0}
            for group in AGE_GROUP_ORDER
        }

        total_reminders_sent = 0
        total_reminders_confirmed = 0
        total_patient_days_reminder = 0
        total_patient_days_interaction = 0
        patients_with_reminders = 0
        patients_who_confirmed = 0
        first_dates = []
        last_dates = []

        for row in patient_rows:
            (
                p_id,
                p_name,
                p_birth_date,
                p_active_meds,
                p_sent,
                p_confirmed,
                p_days_reminder,
                p_days_interaction,
                p_first_date,
                p_last_date,
            ) = row

            p_active_meds = p_active_meds or 0
            p_sent = p_sent or 0
            p_confirmed = p_confirmed or 0
            p_days_reminder = p_days_reminder or 0
            p_days_interaction = p_days_interaction or 0

            age = _calculate_age(p_birth_date, today)
            age_group = _classify_age_group(age)

            if age is not None:
                ages.append(age)
                bucket = age_buckets[age_group]
                bucket["patients"] += 1
                bucket["reminders_sent"] += p_sent
                bucket["reminders_confirmed"] += p_confirmed

            if p_sent > 0:
                patients_with_reminders += 1
            if p_confirmed > 0:
                patients_who_confirmed += 1

            total_reminders_sent += p_sent
            total_reminders_confirmed += p_confirmed
            total_patient_days_reminder += p_days_reminder
            total_patient_days_interaction += p_days_interaction

            if p_first_date is not None:
                first_dates.append(
                    date.fromisoformat(str(p_first_date)[:10]) if isinstance(p_first_date, str) else p_first_date
                )
            if p_last_date is not None:
                last_dates.append(
                    date.fromisoformat(str(p_last_date)[:10]) if isinstance(p_last_date, str) else p_last_date
                )

            by_patient.append(
                {
                    "patient_id": p_id,
                    "name": p_name,
                    "age": age,
                    "age_group": age_group,
                    "active_medications": p_active_meds,
                    "reminders_sent": p_sent,
                    "reminders_confirmed": p_confirmed,
                    "confirmation_rate": _rate(p_confirmed, p_sent),
                    "patient_days_with_reminder": p_days_reminder,
                    "patient_days_with_interaction": p_days_interaction,
                    "interaction_rate": _rate(p_days_interaction, p_days_reminder),
                }
            )

        first_dose_date = min(first_dates) if first_dates else None
        last_reminder_date = max(last_dates) if last_dates else None
        monitoring_days = (
            (last_reminder_date - first_dose_date).days + 1
            if first_dose_date and last_reminder_date
            else 0
        )

        age_summary = (
            {
                "average": round(sum(ages) / len(ages), 1),
                "median": round(float(statistics.median(ages)), 1),
                "min": min(ages),
                "max": max(ages),
            }
            if ages
            else {
                "average": None,
                "median": None,
                "min": None,
                "max": None,
            }
        )

        by_age_group = [
            {
                "group": group,
                "patients": age_buckets[group]["patients"],
                "reminders_sent": age_buckets[group]["reminders_sent"],
                "reminders_confirmed": age_buckets[group]["reminders_confirmed"],
                "confirmation_rate": _rate(
                    age_buckets[group]["reminders_confirmed"],
                    age_buckets[group]["reminders_sent"],
                ),
            }
            for group in AGE_GROUP_ORDER
        ]

        weekly_evolution = [
            {
                "week_start": str(w_row[0])[:10],
                "reminders_sent": w_row[1] or 0,
                "reminders_confirmed": w_row[2] or 0,
                "confirmation_rate": _rate(w_row[2] or 0, w_row[1] or 0),
            }
            for w_row in weekly_rows
            if (w_row[1] or 0) > 0
        ]

        return {
            "summary": {
                "total_patients": len(by_patient),
                "patients_with_reminders": patients_with_reminders,
                "patients_who_confirmed": patients_who_confirmed,
                "total_prescriptions": total_prescriptions,
                "active_prescriptions": active_prescriptions,
                "total_medications": total_medications,
                "reminders_sent": total_reminders_sent,
                "reminders_confirmed": total_reminders_confirmed,
                "confirmation_rate": _rate(total_reminders_confirmed, total_reminders_sent),
                "patient_days_with_reminder": total_patient_days_reminder,
                "patient_days_with_interaction": total_patient_days_interaction,
                "interaction_rate": _rate(total_patient_days_interaction, total_patient_days_reminder),
                "first_dose_date": str(first_dose_date) if first_dose_date else None,
                "last_reminder_date": str(last_reminder_date) if last_reminder_date else None,
                "monitoring_days": monitoring_days,
            },
            "age_summary": age_summary,
            "by_age_group": by_age_group,
            "weekly_evolution": weekly_evolution,
            "by_patient": by_patient,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Dashboard] Erro nas métricas consolidadas do médico {doctor_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()
