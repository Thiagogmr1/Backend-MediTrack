import logging
import os
from collections import defaultdict
from datetime import timedelta
from apscheduler.schedulers.background import BackgroundScheduler

from app.database import get_connection
from app.services.whatsapp import send_reminder, send_grouped_reminder
from app.utils import BRT, now_brt, today_brt

logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler(timezone=BRT)

REMINDER_LOOKBACK_MINUTES = 10
REMINDER_LOOKAHEAD_MINUTES = 1
CONTINUOUS_RENEWAL_THRESHOLD_DAYS = 15
CONTINUOUS_RENEWAL_EXTENSION_DAYS = 90


def check_and_send_reminders():
    conn = get_connection()
    cursor = conn.cursor()

    try:
        now = now_brt().replace(tzinfo=None)
        window_start = now - timedelta(minutes=REMINDER_LOOKBACK_MINUTES)
        window_end = now + timedelta(minutes=REMINDER_LOOKAHEAD_MINUTES)

        logger.info(
            f"[Scheduler] Horário BRT: {now.strftime('%Y-%m-%d %H:%M:%S')} — "
            f"Janela: {window_start.strftime('%Y-%m-%d %H:%M')} a {window_end.strftime('%Y-%m-%d %H:%M')}"
        )

        # Compara timestamp completo (scheduled_date + scheduled_time) para
        # funcionar corretamente na virada de meia-noite (23:59 -> 00:00) e tolerar
        # pequenos atrasos ou reinícios do servidor.
        cursor.execute(
            """
            SELECT
                d.id AS dose_id,
                u.phone,
                m.name AS medication_name,
                m.dosage,
                p.id AS prescription_id,
                d.scheduled_date,
                ms.scheduled_time
            FROM doses d
            JOIN medications m ON m.id = d.medication_id
            JOIN medication_schedules ms ON ms.id = d.schedule_id
            JOIN prescriptions p ON p.id = m.prescription_id
            JOIN users u ON u.id = p.patient_id
            JOIN patient_consent pc ON pc.patient_id = u.id AND pc.status = 'accepted'
            WHERE d.reminder_sent = FALSE
              AND d.status = 'pending'
              AND m.status = 'active'
              AND p.status = 'active'
              AND u.phone IS NOT NULL
              AND TRIM(u.phone) <> ''
              AND (d.scheduled_date + ms.scheduled_time) BETWEEN %s AND %s
            ORDER BY d.scheduled_date, ms.scheduled_time, d.id
            """,
            (window_start, window_end),
        )

        rows = cursor.fetchall()
        logger.info(f"[Scheduler] Doses encontradas: {len(rows)}")

        # Agrupa por (telefone, prescrição, data, horário)
        groups = defaultdict(list)
        for row in rows:
            dose_id, phone, medication_name, dosage, prescription_id, scheduled_date, scheduled_time = row
            key = (phone, prescription_id, scheduled_date, scheduled_time)
            groups[key].append(
                {
                    "dose_id": dose_id,
                    "name": medication_name,
                    "dosage": dosage,
                }
            )

        for (phone, _prescription_id, _scheduled_date, _scheduled_time), meds in groups.items():
            if len(meds) == 1:
                logger.info(f"[Scheduler] Enviando individual para {phone} — {meds[0]['name']}")
                success = send_reminder(phone, meds[0]["name"], meds[0]["dosage"])
            else:
                names = ", ".join(m["name"] for m in meds)
                logger.info(f"[Scheduler] Enviando agrupado para {phone} — {names}")
                success = send_grouped_reminder(phone, meds)

            if success:
                dose_ids = [m["dose_id"] for m in meds]
                cursor.execute(
                    "UPDATE doses SET reminder_sent = TRUE WHERE id = ANY(%s)",
                    (dose_ids,),
                )
                conn.commit()
                logger.info(f"[Scheduler] Lembrete enviado para {phone} — {len(meds)} medicamento(s)")

    except Exception as e:
        logger.error(f"[Scheduler] Erro ao verificar lembretes: {e}")
        conn.rollback()
    finally:
        cursor.close()
        conn.close()


def renew_continuous_medications():
    """
    Renova automaticamente doses de medicamentos ativos de uso contínuo
    cuja última dose agendada está a menos de 15 dias de vencer.
    """
    conn = get_connection()
    cursor = conn.cursor()

    try:
        today = today_brt()
        threshold_date = today + timedelta(days=CONTINUOUS_RENEWAL_THRESHOLD_DAYS)

        cursor.execute(
            """
            SELECT
                m.id AS medication_id,
                ms.id AS schedule_id,
                COALESCE(m.weekly, FALSE) AS weekly,
                m.weekdays,
                MAX(d.scheduled_date) AS last_scheduled_date
            FROM medications m
            JOIN prescriptions p ON p.id = m.prescription_id
            JOIN medication_schedules ms ON ms.medication_id = m.id
            LEFT JOIN doses d ON d.medication_id = m.id AND d.schedule_id = ms.id
            WHERE m.continuous_use = TRUE
              AND m.status = 'active'
              AND p.status = 'active'
            GROUP BY m.id, ms.id, m.weekly, m.weekdays
            HAVING MAX(d.scheduled_date) IS NULL OR MAX(d.scheduled_date) <= %s
            """,
            (threshold_date,),
        )

        rows = cursor.fetchall()
        renewed_count = 0

        for medication_id, schedule_id, weekly, weekdays, last_date in rows:
            clean_weekdays = sorted(set(weekdays)) if weekdays else None

            if weekly and clean_weekdays:
                next_start = today if (last_date is None or last_date < today) else last_date + timedelta(days=1)
                next_end = next_start + timedelta(days=CONTINUOUS_RENEWAL_EXTENSION_DAYS)
                cursor.execute(
                    """
                    INSERT INTO doses (medication_id, schedule_id, scheduled_date)
                    SELECT %s, %s, gs::date
                    FROM generate_series(%s::date, %s::date, '1 day'::interval) AS gs
                    WHERE (EXTRACT(ISODOW FROM gs)::int - 1) = ANY(%s)
                    """,
                    (medication_id, schedule_id, next_start, next_end, clean_weekdays),
                )
            else:
                step_days = 7 if weekly else 1
                interval = "7 days" if weekly else "1 day"

                if last_date is None or last_date < today:
                    next_start = today
                else:
                    next_start = last_date + timedelta(days=step_days)

                next_end = next_start + timedelta(days=CONTINUOUS_RENEWAL_EXTENSION_DAYS)

                cursor.execute(
                    f"""
                    INSERT INTO doses (medication_id, schedule_id, scheduled_date)
                    SELECT %s, %s, generate_series(%s::date, %s::date, '{interval}'::interval)::date
                    """,
                    (medication_id, schedule_id, next_start, next_end),
                )
            renewed_count += 1

        if renewed_count:
            conn.commit()
            logger.info(f"[Scheduler] Renovadas doses contínuas para {renewed_count} horário(s).")

    except Exception as e:
        logger.error(f"[Scheduler] Erro ao renovar medicamentos contínuos: {e}")
        conn.rollback()
    finally:
        cursor.close()
        conn.close()


def start_scheduler():
    if os.getenv("SCHEDULER_ENABLED", "true").lower() != "true":
        logger.warning("[Scheduler] DESATIVADO (SCHEDULER_ENABLED != true). Lembretes não serão enviados.")
        return

    if not scheduler.running:
        scheduler.add_job(
            check_and_send_reminders,
            "interval",
            minutes=1,
            id="check_and_send_reminders",
            replace_existing=True,
        )
        scheduler.add_job(
            renew_continuous_medications,
            "cron",
            hour=3,
            minute=0,
            id="renew_continuous_medications",
            replace_existing=True,
        )
        scheduler.start()
        logger.warning("[Scheduler] Agendador INICIADO (BRT)!")


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("[Scheduler] Agendador encerrado.")
