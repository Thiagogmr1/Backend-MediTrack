import asyncio
import json
import os
import unittest
from datetime import date, time
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

# Garante variáveis mínimas para importação dos módulos em ambiente de teste
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("TWILIO_ACCOUNT_SID", "AC_TEST")
os.environ.setdefault("TWILIO_AUTH_TOKEN", "test_auth_token")
os.environ.setdefault("TWILIO_WHATSAPP_NUMBER", "whatsapp:+14155238886")
os.environ.setdefault("TWILIO_TEMPLATE_SID", "HX_SINGLE")
os.environ.setdefault("TWILIO_TEMPLATE_GROUP_SID", "HX_GROUP")
os.environ.setdefault("TWILIO_TEMPLATE_CONSENT_SID", "HX_CONSENT")
os.environ["SCHEDULER_ENABLED"] = "false"

import main
from app.auth import create_access_token
from app.services import consent_service
from app.utils import format_whatsapp_to, normalize_br_phone, only_digits, phone_lookup_variants


def asgi_request(
    method: str,
    path: str,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    form_body: dict[str, str] | None = None,
) -> tuple[int, dict | str]:
    """Executa requisição HTTP diretamente contra a aplicação ASGI FastAPI (sem depender de httpx)."""
    raw_headers = []
    body_bytes = b""

    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        raw_headers.append((b"content-type", b"application/json"))
    elif form_body is not None:
        body_bytes = urlencode(form_body).encode("utf-8")
        raw_headers.append((b"content-type", b"application/x-www-form-urlencoded"))

    raw_headers.append((b"content-length", str(len(body_bytes)).encode("utf-8")))
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("utf-8"), v.encode("utf-8")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    sent = False
    status_code = 500
    response_chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            response_chunks.append(message.get("body", b""))

    asyncio.run(main.app(scope, receive, send))
    raw_body = b"".join(response_chunks).decode("utf-8")
    try:
        return status_code, json.loads(raw_body)
    except Exception:
        return status_code, raw_body


class TestUtils(unittest.TestCase):
    def test_phone_normalization(self):
        self.assertEqual(normalize_br_phone("whatsapp:+5511987654321"), "11987654321")
        self.assertEqual(normalize_br_phone("whatsapp:+551187654321"), "11987654321")
        self.assertEqual(normalize_br_phone("(11) 98765-4321"), "11987654321")
        self.assertEqual(normalize_br_phone("+55 (11) 8765-4321"), "11987654321")
        self.assertEqual(format_whatsapp_to("(11) 98765-4321"), "whatsapp:+5511987654321")

    def test_phone_lookup_variants(self):
        variants = phone_lookup_variants("whatsapp:+5511987654321")
        self.assertIn("11987654321", variants)
        self.assertIn("1187654321", variants)
        self.assertIn("5511987654321", variants)
        self.assertIn("551187654321", variants)

    def test_only_digits(self):
        self.assertEqual(only_digits("123.456.789-00"), "12345678900")
        self.assertEqual(only_digits(None), "")


class TestConsentService(unittest.TestCase):
    def test_stop_command_variations(self):
        for msg in [
            "parar",
            "PARE",
            "Parar.",
            "pare!",
            "STOP",
            "cancelar",
            "Sair",
            "desativar",
            "Não quero mais",
            "pare por favor",
            "parar lembretes",
        ]:
            self.assertTrue(consent_service.is_stop_command(msg), f"Deveria detectar opt-out em: {msg}")

        for non_stop in ["tomei", "ok", "obrigado", "aceitar", ""]:
            self.assertFalse(consent_service.is_stop_command(non_stop), f"Não deveria detectar opt-out em: {non_stop}")

    def test_reactivate_command_variations(self):
        for msg in ["ACEITAR", "aceitar!", "reativar", "Ativar", "quero receber"]:
            self.assertTrue(consent_service.is_reactivate_command(msg), f"Deveria detectar reativação em: {msg}")

    def test_button_accept_and_idempotency(self):
        cur = MagicMock()
        res = consent_service.handle_consent_button(cur, (10, 1, "pending", "Maria"), "accept", "SM1")
        self.assertEqual(res["status"], "accepted")
        self.assertIsNotNone(res["reply_text"])
        self.assertEqual(cur.execute.call_count, 2)

        cur.reset_mock()
        res2 = consent_service.handle_consent_button(cur, (10, 1, "accepted", "Maria"), "accept", "SM2")
        self.assertEqual(res2["status"], "already_accepted")
        self.assertEqual(cur.execute.call_count, 0)

    def test_button_decline_pending_vs_accepted(self):
        cur = MagicMock()
        res_pending = consent_service.handle_consent_button(cur, (10, 1, "pending", "Maria"), "decline", "SM1")
        self.assertEqual(res_pending["status"], "declined")
        self.assertIn("ACEITAR", res_pending["reply_text"])

        cur.reset_mock()
        res_accepted = consent_service.handle_consent_button(cur, (10, 1, "accepted", "Maria"), "decline", "SM2")
        self.assertEqual(res_accepted["status"], "revoked")
        self.assertIn("interrompidos", res_accepted["reply_text"])

    def test_free_text_stop_revokes_consent(self):
        cur = MagicMock()
        res = consent_service.handle_consent_free_text(cur, (10, 1, "accepted", "Maria"), "Parar por favor!", "SM3")
        self.assertEqual(res["status"], "revoked")
        self.assertEqual(res["action"], "send_freeform_reply")
        self.assertEqual(cur.execute.call_count, 2)

    def test_free_text_reactivate_from_revoked(self):
        cur = MagicMock()
        res = consent_service.handle_consent_free_text(cur, (10, 1, "revoked", "Maria"), "aceitar", "SM4")
        self.assertEqual(res["action"], "resend_initial_template")
        self.assertEqual(res["status"], "pending")
        self.assertEqual(res["patient_name"], "Maria")

    def test_free_text_tomei_passes_through(self):
        cur = MagicMock()
        res = consent_service.handle_consent_free_text(cur, (10, 1, "accepted", "Maria"), "Tomei", "SM5")
        self.assertIsNone(res)


class TestSecurityAndRoutes(unittest.TestCase):
    def setUp(self):
        self.doctor_token = create_access_token({"sub": "1", "role": "doctor"})
        self.patient_token = create_access_token({"sub": "2", "role": "patient"})

    def test_profile_requires_auth(self):
        status, _ = asgi_request("GET", "/auth/profile/2")
        self.assertEqual(status, 401)

    def test_register_patient_requires_doctor_auth(self):
        status, _ = asgi_request(
            "POST",
            "/auth/register/patient",
            json_body={"name": "Teste", "cpf": "12345678901", "birth_date": "1990-01-01"},
        )
        self.assertEqual(status, 401)

    def test_autocomplete_blocks_idor(self):
        status, _ = asgi_request(
            "GET",
            "/medications/autocomplete",
            query="q=los&doctor_id=99",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
        )
        self.assertEqual(status, 403)

    @patch("app.routes.doses.get_connection")
    def test_take_dose_blocks_idor(self, mock_conn):
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        mock_conn.return_value.cursor.return_value = cursor

        status, _ = asgi_request(
            "POST",
            "/doses/999/take",
            headers={"Authorization": f"Bearer {self.patient_token}"},
        )
        self.assertEqual(status, 404)

    @patch("app.routes.prescriptions.get_connection")
    def test_create_prescription_requires_doctor_patient_link(self, mock_conn):
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        mock_conn.return_value.cursor.return_value = cursor

        status, _ = asgi_request(
            "POST",
            "/prescriptions/",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
            json_body={
                "doctor_id": 1,
                "patient_id": 999,
                "medications": [
                    {
                        "name": "Losartana",
                        "dosage": "50mg",
                        "start_date": "2026-07-01",
                        "continuous_use": True,
                        "schedules": [{"scheduled_time": "08:00"}],
                    }
                ],
            },
        )
        self.assertEqual(status, 403)

    @patch("app.routes.prescriptions._generate_doses")
    @patch("app.routes.prescriptions.get_connection")
    def test_reactivate_preserves_weekly_flag(self, mock_conn, mock_gen):
        cursor = MagicMock()
        cursor.fetchone.return_value = (1,)
        cursor.fetchall.side_effect = [
            [(5, None, True, True, [0, 2, 4])],
            [(7,)],
        ]
        mock_conn.return_value.cursor.return_value = cursor

        status, _ = asgi_request(
            "PATCH",
            "/prescriptions/1/reactivate",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
        )
        self.assertEqual(status, 200)
        mock_gen.assert_called_once()
        # Argumentos posicionais: weekly=True e weekdays=[0, 2, 4]
        self.assertTrue(mock_gen.call_args[0][6])
        self.assertEqual(mock_gen.call_args[0][7], [0, 2, 4])

    def test_weekdays_schema_validation(self):
        from app.routes.prescriptions import MedicationCreate, MedicationSchedule
        from pydantic import ValidationError

        # Normaliza, ordena e deduplica
        med = MedicationCreate(
            name="Vitamina D",
            dosage="7000 UI",
            start_date="2026-07-01",
            continuous_use=True,
            weekly=True,
            weekdays=[4, 0, 2, 0],
            schedules=[MedicationSchedule(scheduled_time="08:00")],
        )
        self.assertEqual(med.weekdays, [0, 2, 4])

        # weekly=False limpa weekdays para None
        med_daily = MedicationCreate(
            name="Losartana",
            dosage="50mg",
            start_date="2026-07-01",
            continuous_use=True,
            weekly=False,
            weekdays=[0, 2],
            schedules=[MedicationSchedule(scheduled_time="08:00")],
        )
        self.assertIsNone(med_daily.weekdays)

        # Dia fora de 0..6 lança ValidationError
        with self.assertRaises(ValidationError):
            MedicationCreate(
                name="Vitamina D",
                dosage="7000 UI",
                start_date="2026-07-01",
                continuous_use=True,
                weekly=True,
                weekdays=[0, 7],
                schedules=[MedicationSchedule(scheduled_time="08:00")],
            )

    def test_generate_doses_weekdays_vs_fallback(self):
        from app.routes.prescriptions import _generate_doses

        cur = MagicMock()
        _generate_doses(cur, 1, 2, "2026-07-01", "2026-07-31", False, weekly=True, weekdays=[0, 2, 4])
        sql, params = cur.execute.call_args[0]
        self.assertIn("EXTRACT(ISODOW FROM gs)::int - 1", sql)
        self.assertIn("'1 day'::interval", sql)
        self.assertEqual(params[-1], [0, 2, 4])

        # Fallback: weekly=True e weekdays=None usa intervalo de 7 dias
        cur.reset_mock()
        _generate_doses(cur, 1, 2, "2026-07-01", "2026-07-31", False, weekly=True, weekdays=None)
        sql_fb, _ = cur.execute.call_args[0]
        self.assertIn("'7 days'::interval", sql_fb)
        self.assertNotIn("ISODOW", sql_fb)

    @patch("app.routes.prescriptions._generate_doses")
    @patch("app.routes.prescriptions.get_connection")
    def test_patch_weekdays_triggers_dose_regeneration(self, mock_conn, mock_gen):
        cursor = MagicMock()
        # 1. _assert_doctor_owns_prescription -> (1,)
        # 2. medication lookup by medication_id -> (5,)
        # 3. SELECT start_date, end_date, continuous_use, weekly, weekdays -> (...)
        cursor.fetchone.side_effect = [
            (1,),
            (5,),
            (date(2026, 7, 1), None, True, True, [0, 2, 4]),
        ]
        cursor.fetchall.return_value = [(7,)]  # existing schedules
        mock_conn.return_value.cursor.return_value = cursor

        status, _ = asgi_request(
            "PATCH",
            "/prescriptions/1",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
            json_body={
                "medications": [
                    {"medication_id": 5, "weekly": True, "weekdays": [0, 2, 4]}
                ]
            },
        )
        self.assertEqual(status, 200)
        mock_gen.assert_called_once()
        self.assertTrue(mock_gen.call_args[0][6])
        self.assertEqual(mock_gen.call_args[0][7], [0, 2, 4])

    @patch("app.scheduler.get_connection")
    def test_renew_continuous_respects_weekdays(self, mock_conn):
        from app.scheduler import renew_continuous_medications

        cursor = MagicMock()
        cursor.fetchall.return_value = [(5, 7, True, [0, 2, 4], date(2026, 12, 20))]
        mock_conn.return_value.cursor.return_value = cursor

        renew_continuous_medications()
        insert_sql, insert_params = cursor.execute.call_args_list[-1][0]
        self.assertIn("EXTRACT(ISODOW FROM gs)::int - 1", insert_sql)
        self.assertEqual(insert_params[-1], [0, 2, 4])

    @patch("app.routes.webhook.send_freeform_text")
    @patch("app.routes.webhook.validate_twilio_request", return_value=True)
    @patch("app.routes.webhook.get_connection")
    def test_webhook_stop_revokes_and_replies(self, mock_conn, _mock_val, mock_send):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [None, (10, 2, "accepted", "Maria")]
        mock_conn.return_value.cursor.return_value = cursor

        status, body = asgi_request(
            "POST",
            "/webhook/whatsapp",
            form_body={"From": "whatsapp:+5511987654321", "Body": "Parar!", "MessageSid": "SM123"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "revoked"})
        mock_send.assert_called_once()

    @patch("app.routes.webhook.validate_twilio_request", return_value=True)
    @patch("app.routes.webhook.get_connection")
    def test_webhook_tomei_blocked_without_consent(self, mock_conn, _mock_val):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [None, (10, 2, "revoked", "Maria")]
        mock_conn.return_value.cursor.return_value = cursor

        status, body = asgi_request(
            "POST",
            "/webhook/whatsapp",
            form_body={"From": "whatsapp:+5511987654321", "Body": "Tomei", "MessageSid": "SM124"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "consent_required"})

    @patch("app.routes.webhook.validate_twilio_request", return_value=True)
    @patch("app.routes.webhook.get_connection")
    def test_webhook_tomei_registers_and_marks_taken(self, mock_conn, _mock_val):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [
            None,
            (10, 2, "accepted", "Maria"),
            (55, 2, 100, time(8, 0)),
        ]
        cursor.fetchall.return_value = [(55,), (56,)]
        mock_conn.return_value.cursor.return_value = cursor

        status, body = asgi_request(
            "POST",
            "/webhook/whatsapp",
            form_body={"From": "whatsapp:+5511987654321", "Body": "Tomei", "MessageSid": "SM125"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "success", "doses_registered": 2})

        executed_sqls = " ".join(str(call.args[0]) for call in cursor.execute.call_args_list)
        self.assertIn("UPDATE doses SET status = 'taken'", executed_sqls)


class TestDoctorMetrics(unittest.TestCase):
    def setUp(self):
        self.doctor_token = create_access_token({"sub": "1", "role": "doctor"})
        self.patient_token = create_access_token({"sub": "2", "role": "patient"})

    def test_metrics_isolation_and_auth(self):
        # Sem token -> 401
        status, _ = asgi_request("GET", "/dashboard/metrics/1")
        self.assertEqual(status, 401)

        # Paciente tentando acessar -> 403
        status, _ = asgi_request(
            "GET",
            "/dashboard/metrics/1",
            headers={"Authorization": f"Bearer {self.patient_token}"},
        )
        self.assertEqual(status, 403)

        # Médico 1 tentando acessar métricas do médico 2 -> 403
        status, _ = asgi_request(
            "GET",
            "/dashboard/metrics/2",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
        )
        self.assertEqual(status, 403)

    @patch("app.routes.dashboard.today_brt", return_value=date(2026, 10, 10))
    @patch("app.routes.dashboard.get_connection")
    def test_metrics_zero_reminders_no_division_by_zero(self, mock_conn, _mock_today):
        cursor = MagicMock()
        # 1. prescriptions summary
        cursor.fetchone.return_value = (1, 1, 2)
        # 2. patient_rows (1 paciente sem lembretes e sem birth_date) + 3. weekly_rows (vazio)
        cursor.fetchall.side_effect = [
            [(10, "Paciente Novo", None, 2, 0, 0, 0, 0, None, None)],
            [],
        ]
        mock_conn.return_value.cursor.return_value = cursor

        status, body = asgi_request(
            "GET",
            "/dashboard/metrics/1",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["total_patients"], 1)
        self.assertEqual(body["summary"]["patients_with_reminders"], 0)
        self.assertEqual(body["summary"]["reminders_sent"], 0)
        self.assertIsNone(body["summary"]["confirmation_rate"])
        self.assertIsNone(body["summary"]["interaction_rate"])
        self.assertIsNone(body["summary"]["first_dose_date"])
        self.assertIsNone(body["summary"]["last_reminder_date"])
        self.assertEqual(body["summary"]["monitoring_days"], 0)
        self.assertEqual(body["age_summary"], {"average": None, "median": None, "min": None, "max": None})
        self.assertEqual(
            [g["group"] for g in body["by_age_group"]],
            ["Até 29", "30 a 44", "45 a 59", "60 ou mais"],
        )
        self.assertTrue(all(g["confirmation_rate"] is None for g in body["by_age_group"]))
        self.assertEqual(body["weekly_evolution"], [])
        self.assertEqual(len(body["by_patient"]), 1)
        self.assertIsNone(body["by_patient"][0]["confirmation_rate"])
        self.assertIsNone(body["by_patient"][0]["interaction_rate"])

    @patch("app.routes.dashboard.today_brt", return_value=date(2026, 10, 10))
    @patch("app.routes.dashboard.get_connection")
    def test_metrics_consistency_sql_filters_and_calculations(self, mock_conn, _mock_today):
        cursor = MagicMock()
        # 1. total_prescriptions=5, active_prescriptions=4, total_medications=8
        cursor.fetchone.return_value = (5, 4, 8)
        # 2. 4 pacientes em todas as faixas etárias (incluindo 1 paciente com 0 lembretes)
        #    Idades em 2026-10-10: 25 (Até 29), 35 (30 a 44), 52 (45 a 59), 65 (60 ou mais)
        cursor.fetchall.side_effect = [
            [
                (11, "Ana", date(2001, 5, 1), 1, 20, 10, 10, 6, date(2026, 9, 1), date(2026, 9, 10)),
                (12, "Bruno", date(1991, 1, 1), 2, 0, 0, 0, 0, None, None),
                (13, "Carla", date(1974, 3, 1), 3, 40, 36, 20, 18, date(2026, 9, 5), date(2026, 9, 25)),
                (14, "Dario", date(1961, 8, 1), 2, 40, 38, 20, 19, date(2026, 9, 10), date(2026, 9, 30)),
            ],
            # 3. weekly_evolution somando exatamente 100 enviados e 84 confirmados
            [
                (date(2026, 8, 31), 20, 10),
                (date(2026, 9, 7), 40, 36),
                (date(2026, 9, 14), 40, 38),
            ],
        ]
        mock_conn.return_value.cursor.return_value = cursor

        status, body = asgi_request(
            "GET",
            "/dashboard/metrics/1",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
        )
        self.assertEqual(status, 200)

        summary = body["summary"]
        by_patient = body["by_patient"]
        by_age_group = body["by_age_group"]
        weekly = body["weekly_evolution"]

        # Consistência matemática entre summary, by_patient, by_age_group e weekly_evolution
        self.assertEqual(summary["total_patients"], 4)
        self.assertEqual(summary["patients_with_reminders"], 3)
        self.assertEqual(summary["patients_who_confirmed"], 3)
        self.assertEqual(summary["reminders_sent"], sum(p["reminders_sent"] for p in by_patient))
        self.assertEqual(summary["reminders_confirmed"], sum(p["reminders_confirmed"] for p in by_patient))
        self.assertEqual(summary["reminders_sent"], sum(g["reminders_sent"] for g in by_age_group))
        self.assertEqual(summary["reminders_confirmed"], sum(g["reminders_confirmed"] for g in by_age_group))
        self.assertEqual(summary["reminders_sent"], sum(w["reminders_sent"] for w in weekly))
        self.assertEqual(summary["reminders_confirmed"], sum(w["reminders_confirmed"] for w in weekly))
        self.assertEqual(summary["patient_days_with_reminder"], sum(p["patient_days_with_reminder"] for p in by_patient))
        self.assertEqual(summary["patient_days_with_interaction"], sum(p["patient_days_with_interaction"] for p in by_patient))

        # Valores exatos esperados
        self.assertEqual(summary["confirmation_rate"], 84.0)
        self.assertEqual(summary["interaction_rate"], 86.0)
        self.assertEqual(summary["first_dose_date"], "2026-09-01")
        self.assertEqual(summary["last_reminder_date"], "2026-09-30")
        self.assertEqual(summary["monitoring_days"], 30)

        # Idades: [25, 35, 52, 65] -> avg=44.2 (44.25), median=43.5, min=25, max=65
        self.assertEqual(body["age_summary"], {"average": 44.2, "median": 43.5, "min": 25, "max": 65})
        self.assertEqual(
            [g["group"] for g in by_age_group],
            ["Até 29", "30 a 44", "45 a 59", "60 ou mais"],
        )

        # Garante via SQL que doses futuras (reminder_sent = FALSE) são excluídas e patient_days usa DISTINCT
        executed_sqls = " ".join(str(call.args[0]) for call in cursor.execute.call_args_list)
        self.assertIn("d.reminder_sent = TRUE", executed_sqls)
        self.assertIn("COUNT(DISTINCT d.scheduled_date)", executed_sqls)
        self.assertIn("DATE_TRUNC('week', d.scheduled_date)::date", executed_sqls)


class TestInternalDoctorRegistration(unittest.TestCase):
    def setUp(self):
        self.admin_token = create_access_token({"sub": "0", "role": "admin"})
        self.doctor_token = create_access_token({"sub": "1", "role": "doctor"})
        self.patient_token = create_access_token({"sub": "2", "role": "patient"})
        self.valid_payload = {
            "name": "Dra. Sofia Lima",
            "email": "sofia@elomedic.com",
            "password": "senha_segura_123",
            "birth_date": "1988-04-12",
            "gender": "F",
        }

    def test_admin_login_via_doctor_login_card_and_auth_me(self):
        with patch.dict(
            os.environ,
            {"ADMIN_EMAIL": "equipe@elomedic.com", "ADMIN_PASSWORD": "senha-equipe-forte"},
            clear=False,
        ):
            status, body = asgi_request(
                "POST",
                "/auth/login/doctor",
                json_body={"email": "EQUIPE@elomedic.com", "password": "senha-equipe-forte"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["role"], "admin")
            self.assertEqual(body["user_id"], 0)
            self.assertIn("access_token", body)

            # Verifica /auth/me com o token admin retornado
            me_status, me_body = asgi_request(
                "GET",
                "/auth/me",
                headers={"Authorization": f"Bearer {body['access_token']}"},
            )
            self.assertEqual(me_status, 200)
            self.assertEqual(me_body["role"], "admin")
            self.assertEqual(me_body["user_id"], 0)

    def test_internal_endpoints_reject_unauthenticated_doctors_and_patients(self):
        # Sem token -> 401
        s1, _ = asgi_request("POST", "/auth/internal/doctors", json_body=self.valid_payload)
        self.assertEqual(s1, 401)

        # Médico comum -> 403
        s2, _ = asgi_request(
            "POST",
            "/auth/internal/doctors",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
            json_body=self.valid_payload,
        )
        self.assertEqual(s2, 403)

        # Paciente -> 403
        s3, _ = asgi_request(
            "POST",
            "/auth/internal/doctors",
            headers={"Authorization": f"Bearer {self.patient_token}"},
            json_body=self.valid_payload,
        )
        self.assertEqual(s3, 403)

        # Rota legada /auth/register/doctor também bloqueada para público e médicos comuns
        s4, _ = asgi_request("POST", "/auth/register/doctor", json_body=self.valid_payload)
        self.assertEqual(s4, 401)
        s5, _ = asgi_request(
            "POST",
            "/auth/register/doctor",
            headers={"Authorization": f"Bearer {self.doctor_token}"},
            json_body=self.valid_payload,
        )
        self.assertEqual(s5, 403)

    @patch("app.routes.auth.get_connection")
    def test_internal_create_doctor_success_and_validations(self, mock_conn):
        cursor = MagicMock()
        mock_conn.return_value.cursor.return_value = cursor

        # 1. Criação com sucesso usando JWT admin -> 201 (normalizando gender)
        cursor.fetchone.side_effect = [None, (42,)]
        status, body = asgi_request(
            "POST",
            "/auth/internal/doctors",
            headers={"Authorization": f"Bearer {self.admin_token}"},
            json_body={**self.valid_payload, "gender": "feminino"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["user_id"], 42)
        self.assertEqual(body["email"], "sofia@elomedic.com")
        self.assertEqual(body["gender"], "F")

        # 2. Gênero inválido -> 400
        status_gen, _ = asgi_request(
            "POST",
            "/auth/internal/doctors",
            headers={"Authorization": f"Bearer {self.admin_token}"},
            json_body={**self.valid_payload, "gender": "X"},
        )
        self.assertEqual(status_gen, 400)

        # 3. Email duplicado -> 400
        cursor.fetchone.side_effect = [(42,)]
        status_dup, body_dup = asgi_request(
            "POST",
            "/auth/internal/doctors",
            headers={"Authorization": f"Bearer {self.admin_token}"},
            json_body=self.valid_payload,
        )
        self.assertEqual(status_dup, 400)
        self.assertIn("Email já cadastrado", body_dup["detail"])

        # 4. Senha curta -> 400
        status_pwd, _ = asgi_request(
            "POST",
            "/auth/internal/doctors",
            headers={"Authorization": f"Bearer {self.admin_token}"},
            json_body={**self.valid_payload, "password": "123"},
        )
        self.assertEqual(status_pwd, 400)

    @patch("app.routes.auth.verify_password", return_value=True)
    @patch("app.routes.auth.get_connection")
    def test_doctor_login_and_me_return_gender(self, mock_conn, _mock_verify):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [
            (7, "Sofia Lima", "hashed", "doctor", "F"),  # /auth/login/doctor
            (7, "Sofia Lima", "doctor", "F"),            # /auth/me
        ]
        mock_conn.return_value.cursor.return_value = cursor

        status, body = asgi_request(
            "POST",
            "/auth/login/doctor",
            json_body={"email": "sofia@elomedic.com", "password": "senha_segura_123"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["gender"], "F")

        me_status, me_body = asgi_request(
            "GET",
            "/auth/me",
            headers={"Authorization": f"Bearer {body['access_token']}"},
        )
        self.assertEqual(me_status, 200)
        self.assertEqual(me_body["gender"], "F")


if __name__ == "__main__":
    unittest.main()
