import logging
import os
import secrets
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import (
    hash_password,
    verify_password,
    create_access_token,
    get_current_user,
    require_role,
)
from app.database import get_connection
from app.limiter import limiter
from app.services import consent_service
from app.services.whatsapp import send_initial_consent_template
from app.utils import normalize_br_phone, only_digits

logger = logging.getLogger(__name__)
router = APIRouter()


# -------------------------
# MODELS
# -------------------------

class DoctorRegister(BaseModel):
    name: str
    email: str
    password: str
    birth_date: Optional[str] = None
    gender: Optional[str] = None


class PatientRegister(BaseModel):
    name: str
    cpf: str
    birth_date: str
    phone: Optional[str] = None
    doctor_id: Optional[int] = None


class DoctorLogin(BaseModel):
    email: str
    password: str


class PatientLogin(BaseModel):
    cpf: str
    birth_date: str


# -------------------------
# REGISTER DOCTOR (USO INTERNO RESTRITO À EQUIPE)
# -------------------------

def _normalize_gender(gender: Optional[str]) -> Optional[str]:
    if gender is None:
        return None
    cleaned = gender.strip().upper()
    if not cleaned:
        return None
    if cleaned in ("M", "MALE", "MASCULINO"):
        return "M"
    if cleaned in ("F", "FEMALE", "FEMININO"):
        return "F"
    raise HTTPException(status_code=400, detail="Gênero inválido (use 'M' ou 'F')")


def _create_doctor_account(user: DoctorRegister) -> dict:
    name = user.name.strip()
    email = user.email.strip().lower()
    password = user.password
    gender = _normalize_gender(user.gender)

    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Nome inválido (mínimo 2 caracteres)")
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Email inválido")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Senha muito curta (mínimo 6 caracteres)")

    birth_date = user.birth_date.strip() if user.birth_date else None
    if birth_date == "":
        birth_date = None

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM users WHERE LOWER(email) = %s", (email,))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="Email já cadastrado")

        hashed = hash_password(password)
        cursor.execute(
            "INSERT INTO users (name, email, password, role, birth_date, gender) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (name, email, hashed, "doctor", birth_date, gender),
        )
        user_id = cursor.fetchone()[0]
        conn.commit()
        return {
            "message": "Médico cadastrado com sucesso!",
            "user_id": user_id,
            "name": name,
            "email": email,
            "gender": gender,
        }

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Auth] Erro ao cadastrar médico: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


@router.post("/internal/doctors", status_code=201)
@limiter.limit("15/minute")
def create_internal_doctor(
    request: Request,
    user: DoctorRegister,
    _current_user: dict = Depends(require_role("admin")),
):
    """Cadastra uma conta de médico (uso exclusivo da equipe interna autenticada com role 'admin')."""
    return _create_doctor_account(user)


@router.post("/register/doctor")
@limiter.limit("15/minute")
def register_doctor(
    request: Request,
    user: DoctorRegister,
    _current_user: dict = Depends(require_role("admin")),
):
    """Rota legada protegida pelo mesmo controle de acesso interno (sem cadastro público)."""
    return _create_doctor_account(user)


# -------------------------
# REGISTER PATIENT
# -------------------------

@router.post("/register/patient")
def register_patient(
    user: PatientRegister,
    current_user: dict = Depends(require_role("doctor")),
):
    authenticated_doctor_id = int(current_user.get("sub"))
    if user.doctor_id is not None and user.doctor_id != authenticated_doctor_id:
        raise HTTPException(status_code=403, detail="Acesso negado")

    clean_cpf = only_digits(user.cpf)
    if len(clean_cpf) != 11:
        raise HTTPException(status_code=400, detail="CPF inválido (informe 11 dígitos)")

    clean_phone = normalize_br_phone(user.phone) if user.phone else None

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT id FROM users WHERE REGEXP_REPLACE(COALESCE(cpf, ''), '[^0-9]', '', 'g') = %s",
            (clean_cpf,),
        )
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="CPF já cadastrado")

        cursor.execute(
            "INSERT INTO users (name, cpf, birth_date, phone, role) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (user.name.strip(), clean_cpf, user.birth_date, clean_phone, "patient"),
        )
        user_id = cursor.fetchone()[0]

        cursor.execute(
            "INSERT INTO doctor_patients (doctor_id, patient_id) VALUES (%s, %s)",
            (authenticated_doctor_id, user_id),
        )

        # Cria o registro de consentimento como 'pending' (LGPD — dado de saúde sensível)
        consent_service.ensure_consent_record(
            cursor,
            patient_id=user_id,
            term_version=consent_service.CONSENT_TERM_VERSION,
            source_channel="registration",
        )

        conn.commit()

        # Disparo do template inicial ocorre após commit para não travar o cadastro
        consent_sent = False
        if clean_phone:
            try:
                consent_sent = send_initial_consent_template(clean_phone, user.name.strip())
            except Exception as e:
                logger.error(f"[Cadastro] Falha ao enviar template de consentimento para paciente {user_id}: {e}")

        return {
            "message": "Paciente cadastrado com sucesso!",
            "user_id": user_id,
            "consent_status": "pending",
            "consent_template_sent": consent_sent,
        }

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"[Auth] Erro ao cadastrar paciente: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# LOGIN DOCTOR
# -------------------------

@router.post("/login/doctor")
@limiter.limit("5/minute")
def login_doctor(request: Request, user: DoctorLogin):
    email_input = user.email.strip().lower()

    # Credencial interna da equipe (configurada via variáveis de ambiente, sem alterar o banco)
    admin_email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    admin_password = os.getenv("ADMIN_PASSWORD", "")
    if (
        admin_email
        and admin_password
        and secrets.compare_digest(email_input, admin_email)
        and secrets.compare_digest(user.password, admin_password)
    ):
        admin_name = os.getenv("ADMIN_NAME", "Equipe Elomedic").strip() or "Equipe Elomedic"
        token = create_access_token({"sub": "0", "role": "admin"})
        return {
            "access_token": token,
            "token_type": "bearer",
            "user_id": 0,
            "name": admin_name,
            "role": "admin",
            "gender": None,
        }

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT id, name, password, role, gender FROM users WHERE LOWER(email) = %s AND role IN ('doctor', 'admin')",
            (email_input,),
        )
        db_user = cursor.fetchone()

        if not db_user or not verify_password(user.password, db_user[2]):
            raise HTTPException(status_code=401, detail="Email ou senha incorretos")

        token = create_access_token({"sub": str(db_user[0]), "role": db_user[3]})
        return {
            "access_token": token,
            "token_type": "bearer",
            "user_id": db_user[0],
            "name": db_user[1],
            "role": db_user[3],
            "gender": db_user[4],
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Auth] Erro no login de médico: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# LOGIN PATIENT
# -------------------------

@router.post("/login/patient")
@limiter.limit("5/minute")
def login_patient(request: Request, user: PatientLogin):
    clean_cpf = only_digits(user.cpf)
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT id, name, role
            FROM users
            WHERE REGEXP_REPLACE(COALESCE(cpf, ''), '[^0-9]', '', 'g') = %s
              AND birth_date = %s
              AND role = 'patient'
            """,
            (clean_cpf, user.birth_date),
        )
        db_user = cursor.fetchone()

        if not db_user:
            raise HTTPException(status_code=401, detail="CPF ou data de nascimento incorretos")

        token = create_access_token({"sub": str(db_user[0]), "role": db_user[2]})
        return {
            "access_token": token,
            "token_type": "bearer",
            "user_id": db_user[0],
            "name": db_user[1],
            "role": db_user[2],
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Auth] Erro no login de paciente: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()


# -------------------------
# GET CURRENT USER
# -------------------------

@router.get("/me")
def get_me(current_user: dict = Depends(get_current_user)):
    user_id = int(current_user.get("sub"))
    if current_user.get("role") == "admin" and user_id == 0:
        admin_name = os.getenv("ADMIN_NAME", "Equipe Elomedic").strip() or "Equipe Elomedic"
        return {
            "user_id": 0,
            "name": admin_name,
            "role": "admin",
            "gender": None,
        }

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, name, role, gender FROM users WHERE id = %s", (user_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Usuário não encontrado")
        return {
            "user_id": row[0],
            "name": row[1],
            "role": row[2],
            "gender": row[3],
        }
    finally:
        cursor.close()
        conn.close()


# -------------------------
# GET PATIENT PROFILE (protegido por JWT + ownership)
# -------------------------

@router.get("/profile/{user_id}")
def get_patient_profile(user_id: int, current_user: dict = Depends(get_current_user)):
    role = current_user.get("role")
    requester_id = int(current_user.get("sub"))

    conn = get_connection()
    cursor = conn.cursor()
    try:
        if role == "patient" and requester_id != user_id:
            raise HTTPException(status_code=403, detail="Acesso negado")

        if role == "doctor":
            cursor.execute(
                "SELECT 1 FROM doctor_patients WHERE doctor_id = %s AND patient_id = %s",
                (requester_id, user_id),
            )
            if not cursor.fetchone():
                raise HTTPException(status_code=403, detail="Acesso negado")

        cursor.execute(
            """
            SELECT u.name, u.cpf, u.phone, u.birth_date, COALESCE(pc.status, 'pending') AS consent_status
            FROM users u
            LEFT JOIN patient_consent pc ON pc.patient_id = u.id
            WHERE u.id = %s AND u.role = 'patient'
            """,
            (user_id,),
        )

        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Paciente não encontrado")

        return {
            "name": row[0],
            "cpf": row[1],
            "phone": row[2],
            "birth_date": str(row[3]),
            "consent_status": row[4],
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Auth] Erro ao buscar perfil do paciente {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Erro interno do servidor")
    finally:
        cursor.close()
        conn.close()
