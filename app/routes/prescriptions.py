import logging
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, model_validator

from app.auth import require_role, get_current_user
from app.database import get_connection
from app.utils import now_brt, today_brt

logger = logging.getLogger(__name__)
router = APIRouter()


# -------------------------
# MODELS
# -------------------------

class MedicationSchedule(BaseModel):
    scheduled_time: str


def _validate_weekdays(weekdays: Optional[List[int]]) -> Optional[List[int]]:
    if weekdays is None:
        return None
    if len(weekdays) == 0:
        return []
    invalid = [d for d in weekdays if d < 0 or d > 6]
    if invalid:
        raise ValueError("weekdays deve conter apenas inteiros entre 0 (Seg) e 6 (Dom)")
    return sorted(set(weekdays))


class MedicationCreate(BaseModel):
    name: str
    dosage: str
    indication: Optional[str] = None
    notes: Optional[str] = None
    start_date: str
    end_date: Optional[str] = None
    continuous_use: bool = False
    weekly: bool = False
    weekdays: Optional[List[int]] = None
    frequency: Optional[str] = None
    schedules: List[MedicationSchedule]

    @model_validator(mode="after")
    def validate_fields(self):
        if not self.continuous_use and not self.end_date:
            raise ValueError("end_date é obrigatório quando continuous_use é False")
        if self.continuous_use:
            self.end_date = None

        normalized = _validate_weekdays(self.weekdays)
        if not self.weekly or not normalized:
            self.weekdays = None
        else:
            self.weekdays = normalized
        return self


class PrescriptionCreate(BaseModel):
    doctor_id: int
    patient_id: int
    notes: Optional[str] = None
    medications: List[MedicationCreate]


class MedicationUpdate(BaseModel):
    medication_id: Optional[int] = None
    name: Optional[str] = None
    dosage: Optional[str] = None
    indication: Optional[str] = None
    notes: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    continuous_use: Optional[bool] = None
    weekly: Optional[bool] = None
    weekdays: Optional[List[int]] = None
    frequency: Optional[str] = None
    schedules: Optional[List[MedicationSchedule]] = None

    @model_validator(mode="after")
    def validate_fields(self):
        if self.weekdays is not None:
            self.weekdays = _validate_weekdays(self.weekdays)
        return self


class PrescriptionUpdate(BaseModel):
    notes: Optional[str] = None
    medications: Optional[List[MedicationUpdate]] = None


# -------------------------
# HELPERS
# -------------------------

CONTINUOUS_USE_DAYS = 90


def _generate_doses(
    cursor,
    medication_id: int,
    schedule_id: int,
    start_date: str,
    end_date: Optional[str],
    continuous_use: bool,
    weekly: bool = False,
    weekdays: Optional[List[int]] = None,
):
    clean_weekdays = sorted(set(weekdays)) if weekdays else None

    if weekly and clean_weekdays:
        logger.info(
            f"[Doses] med={medication_id} weekly=True weekdays={clean_weekdays} continuous_use={continuous_use}"
        )
        # EXTRACT(ISODOW FROM gs)::int - 1 mapeia exatamente para Python date.weekday() (0=Seg .. 6=Dom)
        if continuous_use or end_date is None:
            cursor.execute(
                """
                INSERT INTO doses (medication_id, schedule_id, scheduled_date)
                SELECT %s, %s, gs::date
                FROM generate_series(%s::date, %s::date + INTERVAL '%s days', '1 day'::interval) AS gs
                WHERE (EXTRACT(ISODOW FROM gs)::int - 1) = ANY(%s)
                """,
                (medication_id, schedule_id, start_date, start_date, CONTINUOUS_USE_DAYS, clean_weekdays),
            )
        else:
            cursor.execute(
                """
                INSERT INTO doses (medication_id, schedule_id, scheduled_date)
                SELECT %s, %s, gs::date
                FROM generate_series(%s::date, %s::date, '1 day'::interval) AS gs
                WHERE (EXTRACT(ISODOW FROM gs)::int - 1) = ANY(%s)
                """,
                (medication_id, schedule_id, start_date, end_date, clean_weekdays),
            )
        return

    interval = "7 days" if weekly else "1 day"
    logger.info(f"[Doses] med={medication_id} weekly={weekly} continuous_use={continuous_use} interval={interval}")

    if continuous_use or end_date is None:
        cursor.execute(
            f"""
            INSERT INTO doses (medication_id, schedule_id, scheduled_date)
            SELECT %s, %s, generate_series(%s::date, %s::date + INTERVAL '%s days', '{interval}'::interval)::date
            """,
            (medication_id, schedule_id, start_date, start_date, CONTINUOUS_USE_DAYS),
        )
    else:
        cursor.execute(
            f"""
            INSERT INTO doses (medication_id, schedule_id, scheduled_date)
            SELECT %s, %s, generate_series(%s::date, %s::date, '{interval}'::interval)::date
            """,
            (medication_id, schedule_id, start_date, end_date),
        )


def _cancel_passed_today_doses(cursor, medication_id: int, schedule_id: int, today: date, current_time):
    cursor.execute(
        """
        UPDATE doses SET status = 'cancelled'
        WHERE medication_id = %s
          AND schedule_id = %s
          AND scheduled_date = %s
          AND status = 'pending'
          AND reminder_sent = FALSE
          AND (
              SELECT ms2.scheduled_time
              FROM medication_schedules ms2
              WHERE ms2.id = %s
          ) < %s
        """,
        (medication_id, schedule_id, today, schedule_id, current_time),
    )


def _assert_doctor_owns_prescription(cursor, prescription_id: int, doctor_id: int):
    """Lança 403 se a prescrição não pertence ao médico ou já foi encerrada."""
    cursor.execute(
        "SELECT id FROM prescriptions WHERE id = %s AND doctor_id = %s AND status != 'ended'",
        (prescription_id, doctor_id),
    )
    if not cursor.fetchone():
        raise HTTPException(status_code=403, detail="Acesso negado ou prescrição não encontrada")


# -------------------------
# CREATE PRESCRIPTION
# -------------------------

@router.post("/")
def create_prescription(prescription: PrescriptionCreate, current_user: dict = Depends(require_role("doctor"))):
    if int(current_user.get("sub")) != prescription.doctor_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Valida vínculo médico-paciente
        cursor.execute(
            "SELECT 1 FROM doctor_patients WHERE doctor_id = %s AND patient_id = %s",
            (prescription.doctor_id, prescription.patient_id),
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=403, detail="Paciente não vinculado a este médico")

        cursor.execute(
            "INSERT INTO prescriptions (doctor_id, patient_id, notes) VALUES (%s, %s, %s) RETURNING id",
            (prescription.doctor_id, prescription.patient_id, prescription.notes),
        )
        prescription_id = cursor.fetchone()[0]

        for med in prescription.medications:
            cursor.execute(
                """
                INSERT INTO medications
                (prescription_id, name, dosage, indication, notes, start_date, end_date, continuous_use, weekly, weekdays, frequency)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
                """,
                (
                    prescription_id,
                    med.name,
                    med.dosage,
                    med.indication,
                    med.notes,
                    med.start_date,
                    med.end_date,
                    med.continuous_use,
                    med.weekly,
                    med.weekdays,
                    med.frequency,
                ),
            )
            medication_id = cursor.fetchone()[0]

            for schedule in med.schedules:
                cursor.execute(
                    "INSERT INTO medication_schedules (medication_id, scheduled_time) VALUES (%s, %s) RETURNING id",
                    (medication_id, schedule.scheduled_time),
                )
                schedule_id = cursor.fetchone()[0]
                _generate_doses(
                    cursor,
                    medication_id,
                    schedule_id,
                    med.start_date,
                    med.end_date,
                    med.continuous_use,
                    med.weekly,
                    med.weekdays,
                )

        conn.commit()
        return {"message": "Prescrição criada com sucesso", "prescription_id": prescription_id}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Prescriptions] Erro ao criar prescrição: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# LIST PRESCRIPTIONS (médico vê todas de um paciente)
# -------------------------

@router.get("/doctor/{doctor_id}/patient/{patient_id}")
def list_prescriptions(doctor_id: int, patient_id: int, current_user: dict = Depends(require_role("doctor"))):
    if int(current_user.get("sub")) != doctor_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT
                p.id,
                p.notes,
                p.status,
                p.created_at,
                COUNT(DISTINCT m.id) AS total_medications,
                BOOL_OR(m.continuous_use) AS has_continuous,
                MAX(m.end_date) AS latest_end_date,
                MAX(ms.scheduled_time) AS latest_scheduled_time,
                ARRAY_AGG(DISTINCT m.name ORDER BY m.name) FILTER (WHERE m.name IS NOT NULL) AS medication_names
            FROM prescriptions p
            LEFT JOIN medications m ON m.prescription_id = p.id
            LEFT JOIN medication_schedules ms ON ms.medication_id = m.id
            WHERE p.doctor_id = %s AND p.patient_id = %s
            GROUP BY p.id, p.notes, p.status, p.created_at
            ORDER BY p.created_at DESC
            """,
            (doctor_id, patient_id),
        )

        rows = cursor.fetchall()
        return [
            {
                "prescription_id": row[0],
                "notes": row[1],
                "status": row[2],
                "created_at": str(row[3]),
                "total_medications": row[4],
                "has_continuous": row[5],
                "latest_end_date": str(row[6]) if row[6] else None,
                "latest_scheduled_time": str(row[7]) if row[7] else None,
                "medication_names": row[8] if row[8] else [],
            }
            for row in rows
        ]

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Prescriptions] Erro ao listar prescrições: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# GET PRESCRIPTION DETAIL
# -------------------------

@router.get("/{prescription_id}")
def get_prescription(prescription_id: int, current_user: dict = Depends(require_role("doctor"))):
    doctor_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT id, notes, status, created_at, patient_id FROM prescriptions WHERE id = %s AND doctor_id = %s",
            (prescription_id, doctor_id),
        )
        prescription = cursor.fetchone()
        if not prescription:
            raise HTTPException(status_code=403, detail="Acesso negado ou prescrição não encontrada")

        cursor.execute(
            """
            SELECT
                m.id,
                m.name,
                m.dosage,
                m.indication,
                m.notes,
                m.start_date,
                m.end_date,
                m.continuous_use,
                COALESCE(m.weekly, FALSE) AS weekly,
                m.weekdays,
                m.frequency,
                m.status,
                ARRAY_AGG(ms.scheduled_time::text ORDER BY ms.scheduled_time) AS schedules
            FROM medications m
            JOIN medication_schedules ms ON ms.medication_id = m.id
            WHERE m.prescription_id = %s
            GROUP BY m.id, m.name, m.dosage, m.indication, m.notes,
                     m.start_date, m.end_date, m.continuous_use, m.weekly, m.weekdays, m.frequency, m.status
            ORDER BY m.id
            """,
            (prescription_id,),
        )

        medications = cursor.fetchall()
        return {
            "prescription_id": prescription[0],
            "notes": prescription[1],
            "status": prescription[2],
            "created_at": str(prescription[3]),
            "patient_id": prescription[4],
            "medications": [
                {
                    "medication_id": m[0],
                    "name": m[1],
                    "dosage": m[2],
                    "indication": m[3],
                    "notes": m[4],
                    "start_date": str(m[5]),
                    "end_date": str(m[6]) if m[6] else None,
                    "continuous_use": m[7],
                    "weekly": m[8],
                    "weekdays": m[9],
                    "frequency": m[10],
                    "status": m[11],
                    "schedules": m[12],
                }
                for m in medications
            ],
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Prescriptions] Erro ao detalhar prescrição {prescription_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# EDIT PRESCRIPTION
# -------------------------

@router.patch("/{prescription_id}")
def update_prescription(prescription_id: int, data: PrescriptionUpdate, current_user: dict = Depends(require_role("doctor"))):
    doctor_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        _assert_doctor_owns_prescription(cursor, prescription_id, doctor_id)

        if data.notes is not None:
            cursor.execute(
                "UPDATE prescriptions SET notes = %s WHERE id = %s",
                (data.notes, prescription_id),
            )

        if data.medications:
            now = now_brt()
            today = now.date()
            current_time = now.time()

            for idx, med in enumerate(data.medications):
                # Prioriza matching explícito por medication_id; mantém fallback por ORDER BY id para retrocompatibilidade
                if med.medication_id is not None:
                    cursor.execute(
                        "SELECT id FROM medications WHERE id = %s AND prescription_id = %s",
                        (med.medication_id, prescription_id),
                    )
                else:
                    cursor.execute(
                        "SELECT id FROM medications WHERE prescription_id = %s ORDER BY id LIMIT 1 OFFSET %s",
                        (prescription_id, idx),
                    )
                row = cursor.fetchone()
                if not row:
                    continue
                medication_id = row[0]

                fields = []
                values = []
                for field in ["name", "dosage", "indication", "notes", "start_date", "end_date", "continuous_use", "weekly", "frequency"]:
                    val = getattr(med, field)
                    if val is not None:
                        fields.append(f"{field} = %s")
                        values.append(val)

                # Ao mudar para uso contínuo, limpa end_date explicitamente
                if med.continuous_use is True and med.end_date is None:
                    fields.append("end_date = NULL")

                # Trata weekdays: se weekly=False ou weekdays=[], limpa para NULL; se lista válida, salva
                if med.weekly is False:
                    fields.append("weekdays = NULL")
                elif med.weekdays is not None:
                    if len(med.weekdays) == 0:
                        fields.append("weekdays = NULL")
                    else:
                        fields.append("weekdays = %s")
                        values.append(med.weekdays)

                if fields:
                    values.append(medication_id)
                    cursor.execute(
                        f"UPDATE medications SET {', '.join(fields)} WHERE id = %s",
                        values,
                    )

                needs_dose_regeneration = (
                    med.schedules is not None
                    or med.start_date is not None
                    or med.end_date is not None
                    or med.continuous_use is not None
                    or med.weekly is not None
                    or med.weekdays is not None
                )

                if needs_dose_regeneration:
                    # Remove apenas doses futuras (ou de hoje) ainda não confirmadas, preservando histórico passado
                    cursor.execute(
                        """
                        DELETE FROM doses
                        WHERE medication_id = %s
                          AND scheduled_date >= %s
                          AND id NOT IN (SELECT dose_id FROM dose_logs)
                        """,
                        (medication_id, today),
                    )

                    cursor.execute(
                        "SELECT start_date, end_date, continuous_use, COALESCE(weekly, FALSE), weekdays FROM medications WHERE id = %s",
                        (medication_id,),
                    )
                    med_start, med_end, med_continuous, med_weekly, med_weekdays = cursor.fetchone()
                    gen_start = max(med_start, today)

                    if med.schedules is not None:
                        # Remove apenas horários sem doses confirmadas associadas (evita erro de FK)
                        cursor.execute(
                            """
                            DELETE FROM medication_schedules
                            WHERE medication_id = %s
                              AND id NOT IN (SELECT DISTINCT schedule_id FROM doses WHERE medication_id = %s)
                            """,
                            (medication_id, medication_id),
                        )

                        target_schedule_ids = []
                        for schedule in med.schedules:
                            # Reaproveita horário se ainda existir (por ter histórico) ou cria novo
                            cursor.execute(
                                """
                                SELECT id FROM medication_schedules
                                WHERE medication_id = %s AND scheduled_time = %s
                                LIMIT 1
                                """,
                                (medication_id, schedule.scheduled_time),
                            )
                            existing = cursor.fetchone()
                            if existing:
                                target_schedule_ids.append(existing[0])
                            else:
                                cursor.execute(
                                    "INSERT INTO medication_schedules (medication_id, scheduled_time) VALUES (%s, %s) RETURNING id",
                                    (medication_id, schedule.scheduled_time),
                                )
                                target_schedule_ids.append(cursor.fetchone()[0])
                    else:
                        cursor.execute(
                            "SELECT id FROM medication_schedules WHERE medication_id = %s",
                            (medication_id,),
                        )
                        target_schedule_ids = [r[0] for r in cursor.fetchall()]

                    if med_continuous or med_end is None or med_end >= gen_start:
                        for schedule_id in target_schedule_ids:
                            _generate_doses(
                                cursor,
                                medication_id,
                                schedule_id,
                                str(gen_start),
                                str(med_end) if med_end else None,
                                med_continuous,
                                med_weekly,
                                med_weekdays,
                            )
                            _cancel_passed_today_doses(cursor, medication_id, schedule_id, today, current_time)

        conn.commit()
        return {"message": "Prescrição atualizada com sucesso"}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Prescriptions] Erro ao atualizar prescrição {prescription_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# SUSPEND PRESCRIPTION
# -------------------------

@router.patch("/{prescription_id}/suspend")
def suspend_prescription(prescription_id: int, current_user: dict = Depends(require_role("doctor"))):
    doctor_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        _assert_doctor_owns_prescription(cursor, prescription_id, doctor_id)

        cursor.execute(
            "UPDATE prescriptions SET status = 'suspended' WHERE id = %s",
            (prescription_id,),
        )
        cursor.execute(
            "UPDATE medications SET status = 'suspended' WHERE prescription_id = %s AND status = 'active'",
            (prescription_id,),
        )

        # Cancela doses futuras e de hoje cujo lembrete ainda não foi enviado (mantém histórico passado)
        today = today_brt()
        cursor.execute(
            """
            UPDATE doses SET status = 'cancelled'
            WHERE medication_id IN (
                SELECT id FROM medications WHERE prescription_id = %s
            )
              AND (
                  scheduled_date > %s
                  OR (scheduled_date = %s AND reminder_sent = FALSE)
              )
              AND id NOT IN (SELECT dose_id FROM dose_logs)
            """,
            (prescription_id, today, today),
        )

        conn.commit()
        return {"message": "Prescrição suspensa com sucesso"}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Prescriptions] Erro ao suspender prescrição {prescription_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# REACTIVATE PRESCRIPTION
# -------------------------

@router.patch("/{prescription_id}/reactivate")
def reactivate_prescription(prescription_id: int, current_user: dict = Depends(require_role("doctor"))):
    doctor_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT id FROM prescriptions WHERE id = %s AND doctor_id = %s AND status = 'suspended'",
            (prescription_id, doctor_id),
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=403, detail="Prescrição não encontrada ou não está suspensa")

        cursor.execute(
            "UPDATE prescriptions SET status = 'active' WHERE id = %s",
            (prescription_id,),
        )
        cursor.execute(
            "UPDATE medications SET status = 'active' WHERE prescription_id = %s AND status = 'suspended'",
            (prescription_id,),
        )

        # Busca medicamentos ativos incluindo as flags weekly e weekdays
        cursor.execute(
            """
            SELECT id, end_date, continuous_use, COALESCE(weekly, FALSE), weekdays
            FROM medications
            WHERE prescription_id = %s AND status = 'active'
            """,
            (prescription_id,),
        )
        medications = cursor.fetchall()

        now = now_brt()
        today = now.date()
        current_time = now.time()

        for medication_id, end_date, continuous_use, weekly, weekdays in medications:
            if not continuous_use and end_date and end_date < today:
                continue

            cursor.execute(
                "SELECT id FROM medication_schedules WHERE medication_id = %s",
                (medication_id,),
            )
            schedules = cursor.fetchall()

            for (schedule_id,) in schedules:
                cursor.execute(
                    """
                    DELETE FROM doses
                    WHERE medication_id = %s
                      AND schedule_id = %s
                      AND scheduled_date >= %s
                      AND id NOT IN (SELECT dose_id FROM dose_logs)
                    """,
                    (medication_id, schedule_id, today),
                )

                _generate_doses(
                    cursor,
                    medication_id,
                    schedule_id,
                    str(today),
                    str(end_date) if end_date else None,
                    continuous_use,
                    weekly,
                    weekdays,
                )

                _cancel_passed_today_doses(cursor, medication_id, schedule_id, today, current_time)

        conn.commit()
        return {"message": "Prescrição reativada com sucesso"}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Prescriptions] Erro ao reativar prescrição {prescription_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# DELETE PRESCRIPTION (soft delete)
# -------------------------

@router.delete("/{prescription_id}")
def delete_prescription(prescription_id: int, current_user: dict = Depends(require_role("doctor"))):
    doctor_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        _assert_doctor_owns_prescription(cursor, prescription_id, doctor_id)

        cursor.execute(
            "UPDATE prescriptions SET status = 'ended' WHERE id = %s",
            (prescription_id,),
        )
        cursor.execute(
            "UPDATE medications SET status = 'ended' WHERE prescription_id = %s",
            (prescription_id,),
        )

        today = today_brt()
        cursor.execute(
            """
            UPDATE doses SET status = 'cancelled'
            WHERE medication_id IN (
                SELECT id FROM medications WHERE prescription_id = %s
            )
              AND (
                  scheduled_date > %s
                  OR (scheduled_date = %s AND reminder_sent = FALSE)
              )
              AND id NOT IN (SELECT dose_id FROM dose_logs)
            """,
            (prescription_id, today, today),
        )

        conn.commit()
        return {"message": "Prescrição encerrada com sucesso"}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Prescriptions] Erro ao encerrar prescrição {prescription_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# GET PATIENT MEDICATIONS
# -------------------------

@router.get("/patient/{patient_id}")
def get_patient_medications(patient_id: int, current_user: dict = Depends(get_current_user)):
    if int(current_user.get("sub")) != patient_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT
                m.id AS medication_id,
                m.name,
                m.dosage,
                m.indication,
                m.notes,
                m.start_date,
                m.end_date,
                COALESCE(m.weekly, FALSE) AS weekly,
                m.weekdays,
                ARRAY_AGG(ms.scheduled_time::text ORDER BY ms.scheduled_time) AS schedules
            FROM medications m
            JOIN prescriptions p ON p.id = m.prescription_id
            JOIN medication_schedules ms ON ms.medication_id = m.id
            WHERE p.patient_id = %s
              AND p.status = 'active'
              AND m.status = 'active'
              AND (m.end_date IS NULL OR m.end_date >= %s)
            GROUP BY m.id, m.name, m.dosage, m.indication, m.notes, m.start_date, m.end_date, m.weekly, m.weekdays
            ORDER BY m.name
            """,
            (patient_id, today_brt()),
        )

        rows = cursor.fetchall()
        return [
            {
                "medication_id": row[0],
                "name": row[1],
                "dosage": row[2],
                "indication": row[3],
                "notes": row[4],
                "start_date": str(row[5]),
                "end_date": str(row[6]) if row[6] else None,
                "weekly": row[7],
                "weekdays": row[8],
                "schedules": row[9],
            }
            for row in rows
        ]

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Prescriptions] Erro ao buscar medicamentos do paciente {patient_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()
