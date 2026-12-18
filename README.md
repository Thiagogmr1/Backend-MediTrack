# Hello Magic Backend (`medication-adherence-api`)

Backend em FastAPI da plataforma **Hello Magic**, responsável pelo acompanhamento de adesão medicamentosa, lembretes automatizados via WhatsApp (Twilio), controle de consentimento LGPD/opt-out e painel analítico para médicos e pacientes.

---

## Tecnologias

- **Python 3.12** / **FastAPI** / **Uvicorn**
- **PostgreSQL** (`psycopg2-binary`)
- **APScheduler** (fuso `America/Sao_Paulo`)
- **Twilio WhatsApp API** (templates + webhook com validação de assinatura)
- **JWT** (`python-jose`), **bcrypt** (`passlib`), **Rate Limit** (`slowapi`)

---

## Estrutura do Projeto

```text
main.py
Procfile
migrations/
└── 001_consent_and_whatsapp_schema.sql
app/
├── auth.py
├── database.py
├── limiter.py
├── scheduler.py
├── utils.py
├── services/
│   ├── consent_service.py
│   └── whatsapp.py
└── routes/
    ├── auth.py
    ├── dashboard.py
    ├── doses.py
    ├── medications.py
    ├── patients.py
    ├── prescriptions.py
    └── webhook.py
tests/
└── test_business_rules.py
```

---

## Variáveis de Ambiente (`.env`)

```env
# Banco de Dados (use DATABASE_URL em produção/Railway OU as variáveis DB_*)
DATABASE_URL=postgresql://user:password@host:port/dbname
DB_HOST=localhost
DB_PORT=5432
DB_NAME=meditrack
DB_USER=postgres
DB_PASSWORD=sua_senha

# Segurança e CORS
SECRET_KEY=chave_secreta_forte
ALLOWED_ORIGINS=http://localhost:3000

# Scheduler (defina false para pausar disparos sem derrubar a API)
SCHEDULER_ENABLED=true

# Twilio WhatsApp
TWILIO_ACCOUNT_SID=AC...
TWILIO_AUTH_TOKEN=...
TWILIO_WHATSAPP_NUMBER=whatsapp:+55...
TWILIO_TEMPLATE_SID=HX...
TWILIO_TEMPLATE_GROUP_SID=HX...
TWILIO_TEMPLATE_CONSENT_SID=HX...
```

---

## Migrações de Banco de Dados

Execute os scripts em `migrations/` no PostgreSQL (ex.: via pgAdmin). Os scripts são idempotentes:

- `migrations/001_consent_and_whatsapp_schema.sql`: cria `patient_consent`, `consent_status_history`, `processed_whatsapp_messages`, índice único em `dose_logs(dose_id, patient_id)` e backfill de consentimento `pending` para pacientes legados.

---

## Executando Localmente

```bash
# Ativar ambiente virtual (Windows)
venv\Scripts\activate

# Instalar dependências
pip install -r requirements.txt

# Iniciar API
uvicorn main:app --reload

# Executar testes automatizados
python -m unittest discover -s tests -v
```

API disponível em `http://localhost:8000` e documentação Swagger em `http://localhost:8000/docs`.

---

## Fluxo LGPD e WhatsApp

1. **Cadastro de paciente (`POST /auth/register/patient`):** exige autenticação de médico, cria registro em `patient_consent` (`status = 'pending'`) e dispara o template inicial de termos/privacidade (`TWILIO_TEMPLATE_CONSENT_SID`).
2. **Aceite / Recusa (botões `accept` / `decline`):** atualiza `patient_consent`, grava trilha auditável em `consent_status_history` e confirma ao paciente via WhatsApp.
3. **Interrupção de lembretes (opt-out):** mensagens como `PARAR`, `PARE`, `STOP`, `CANCELAR`, `SAIR`, `DESATIVAR` ou `NÃO QUERO MAIS` revogam imediatamente o consentimento (`status = 'revoked'`), bloqueiam novos disparos no scheduler e confirmam o cancelamento ao paciente.
4. **Reativação:** enviar `ACEITAR`, `ATIVAR` ou `REATIVAR` volta o status para `pending` e reenvia o template inicial com os termos.
5. **Reenvio manual pelo médico:** `POST /patients/{patient_id}/resend-consent`.
6. **Scheduler (`America/Sao_Paulo`):** envia lembretes apenas para pacientes com `patient_consent.status = 'accepted'`, prescrições/medicamentos ativos e doses pendentes; também renova automaticamente doses de medicamentos de uso contínuo diariamente às 03:00 BRT.
