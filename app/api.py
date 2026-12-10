from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from io import BytesIO
import hashlib
import json
import math
import mimetypes
import re
import secrets
import logging
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from fastapi.responses import Response
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased
from openpyxl import load_workbook
from .database import get_db
from .models import User, Employee, KPI, Entry, EmployeeKPI, EmployeeSupervisor, EmployeeManager, ManagerPartner, PasswordResetToken
from .schemas import Token, EmployeeSignup, ForgotPasswordRequest, ResetPasswordRequest, ChangePasswordRequest, EmployeeCreate, EmployeeOut, EntryUpdate, AdminEntryActualUpdate, BulkEntrySubmission, ReviewUpdate, SupervisorAssignmentUpdate, ManagerAssignmentUpdate, ManagerPartnerAssignmentUpdate, GenerateRequest, EntryOut, KPIUpdate, KPICreate, KPIOut, EmployeeKPIAssignmentUpdate, UserRoleUpdate, UserOut
from .auth import verify_password, hash_password, create_token, current_user, require_roles
from .services import calculate, generate_month
from .config import settings
from .mailer import password_reset_email_configured, send_password_reset_email

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
CONTEXT_MAGIC = b"HLBCTX1\n"
MAX_CONTEXT_SIZE = 10 * 1024 * 1024
ALLOWED_CONTEXT_EXTENSIONS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv", ".png", ".jpg", ".jpeg"}
MAX_IMPORT_SIZE = 10 * 1024 * 1024

def _normalized_kpi_name(value) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"^[a-z]\s*[.)]\s*", "", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()

def _parse_excel_entry_rows(content: bytes) -> list[dict]:
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(400, "Could not read the workbook. Upload a valid .xlsx file.") from exc
    try:
        for sheet in workbook.worksheets:
            for row_index, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                headers = [_normalized_kpi_name(value) for value in values]
                kpi_col = next((i for i, value in enumerate(headers)
                                if value == "kpi" or value.startswith("kpi name") or value.startswith("description") or "key performance indicator" in value), None)
                id_col = next((i for i, value in enumerate(headers)
                               if value in ("kpi id", "kpi code", "kpi_id", "code")), None)
                actual_col = next((i for i, value in enumerate(headers) if "actual" in value), None)
                comments_col = next((i for i, value in enumerate(headers) if "comment" in value), None)
                if (kpi_col is not None or id_col is not None) and actual_col is not None:
                    parsed = []
                    for excel_row, data in enumerate(sheet.iter_rows(min_row=row_index + 1, values_only=True), start=row_index + 1):
                        label = data[kpi_col] if kpi_col is not None and kpi_col < len(data) else None
                        code = data[id_col] if id_col is not None and id_col < len(data) else None
                        actual = data[actual_col] if actual_col < len(data) else None
                        comments = data[comments_col] if comments_col is not None and comments_col < len(data) else None
                        if (label is not None or code is not None) and actual is not None and str(actual).strip() != "":
                            parsed.append({"label": str(label).strip() if label is not None else None,
                                           "code": str(code).strip() if code is not None else None,
                                           "actual": actual,
                                           "comments": str(comments).strip() if comments is not None else None,
                                           "row_number": excel_row})
                    if parsed:
                        return parsed
        raise HTTPException(422, "No KPI rows with Actual values were found. Include KPI name or KPI ID, Actual, and optional Comments columns.")
    finally:
        workbook.close()

def _match_import_kpi(row: dict, assignments: list[tuple[EmployeeKPI, KPI]]) -> KPI | None:
    if row.get("code"):
        raw_code = row["code"].strip()
        try:
            numeric_code = float(raw_code)
            if numeric_code.is_integer():
                raw_code = str(int(numeric_code))
        except ValueError:
            pass
        for _, kpi in assignments:
            if raw_code.casefold() == kpi.code.casefold() or raw_code == str(kpi.id):
                return kpi
    normalized = _normalized_kpi_name(row.get("label"))
    if not normalized:
        return None
    for _, kpi in assignments:
        if normalized == _normalized_kpi_name(kpi.name):
            return kpi
    candidate_scores = []
    tokens = set(normalized.split())
    for _, kpi in assignments:
        candidate = _normalized_kpi_name(kpi.name)
        candidate_tokens = set(candidate.split())
        overlap = len(tokens & candidate_tokens) / max(1, min(len(tokens), len(candidate_tokens)))
        score = max(SequenceMatcher(None, normalized, candidate).ratio(), overlap)
        candidate_scores.append((score, kpi))
    candidate_scores.sort(key=lambda item: item[0], reverse=True)
    if candidate_scores and candidate_scores[0][0] >= 0.58 and (len(candidate_scores) == 1 or candidate_scores[0][0] - candidate_scores[1][0] >= 0.08):
        return candidate_scores[0][1]
    return None

def _pack_context(filename: str, content_type: str, content: bytes) -> bytes:
    metadata = json.dumps({"filename": filename, "content_type": content_type}, ensure_ascii=False).encode("utf-8")
    return CONTEXT_MAGIC + len(metadata).to_bytes(4, "big") + metadata + content

def _unpack_context(value: bytes) -> tuple[str, str, bytes]:
    if value.startswith(CONTEXT_MAGIC) and len(value) >= len(CONTEXT_MAGIC) + 4:
        start = len(CONTEXT_MAGIC)
        header_size = int.from_bytes(value[start:start + 4], "big")
        header_start = start + 4
        header = json.loads(value[header_start:header_start + header_size].decode("utf-8"))
        return header["filename"], header["content_type"], value[header_start + header_size:]
    return "supporting-document", "application/octet-stream", value

def _linked_employee(user: User, db: Session) -> Employee|None:
    return db.query(Employee).filter(
        func.lower(Employee.email) == user.email.lower(), Employee.is_active.is_(True)
    ).first()

def _supervised_employee_ids(user: User, db: Session) -> set[int]:
    return {row[0] for row in db.query(EmployeeSupervisor.employee_id)
            .join(Employee, EmployeeSupervisor.employee_id == Employee.id)
            .filter(EmployeeSupervisor.supervisor_user_id == user.id, Employee.is_active.is_(True)).all()}

def _supervisor_assigned(employee_id: int, db: Session) -> bool:
    return db.query(EmployeeSupervisor.employee_id).filter(
        EmployeeSupervisor.employee_id == employee_id
    ).first() is not None

def _managed_employee_ids(user: User, db: Session) -> set[int]:
    return {row[0] for row in db.query(EmployeeManager.employee_id)
            .join(Employee, EmployeeManager.employee_id == Employee.id)
            .filter(EmployeeManager.manager_user_id == user.id, Employee.is_active.is_(True)).all()}

def _manager_for_employee(employee_id: int, db: Session) -> int|None:
    assignment = db.get(EmployeeManager, employee_id)
    if assignment:
        return assignment.manager_user_id
    employee = db.get(Employee, employee_id)
    if employee and employee.email:
        manager = db.query(User).filter(func.lower(User.email) == employee.email.lower(),
                                        User.role == "Manager", User.is_active.is_(True)).first()
        return manager.id if manager else None
    return None

def _partner_for_manager(manager_user_id: int, db: Session) -> int|None:
    assignment = db.get(ManagerPartner, manager_user_id)
    return assignment.partner_user_id if assignment else None

def _partner_for_employee(employee_id: int, db: Session) -> int|None:
    manager_user_id = _manager_for_employee(employee_id, db)
    return _partner_for_manager(manager_user_id, db) if manager_user_id else None

def _submission_status(user: User, employee_id: int, db: Session) -> str:
    if user.role == "Manager":
        if not _is_own_employee(user, employee_id, db):
            raise HTTPException(404, "Entry not found")
        if not _partner_for_manager(user.id, db):
            raise HTTPException(409, "An Admin must assign a Partner to your Manager account before you can submit")
        return "Submitted to Partner"
    if user.role == "Supervisor" and _is_own_employee(user, employee_id, db):
        manager_user_id = _manager_for_employee(employee_id, db)
        if not manager_user_id:
            raise HTTPException(409, "An Admin must assign a Manager to review your KPI entries")
        if not _partner_for_manager(manager_user_id, db):
            raise HTTPException(409, "An Admin must assign a Partner to your Manager before you can submit")
        return "Submitted to Manager"
    if user.role not in ("Employee", "Supervisor", "Partner", "Manager"):
        raise HTTPException(403, "This account cannot submit personal KPI actuals")
    if not _supervisor_assigned(employee_id, db):
        raise HTTPException(409, "An Admin must assign a Supervisor before you can submit KPI actuals")
    if not db.get(EmployeeManager, employee_id):
        raise HTTPException(409, "An Admin must assign a Manager after the Supervisor before you can submit KPI actuals")
    if not _partner_for_employee(employee_id, db):
        raise HTTPException(409, "An Admin must assign a Partner to the employee's Manager before you can submit")
    return "Submitted"

def _is_own_employee(user: User, employee_id: int, db: Session) -> bool:
    own = _linked_employee(user, db)
    return bool(own and own.id == employee_id)

def _can_review_entry(user: User, entry: Entry, db: Session) -> bool:
    if entry.workflow_bypassed:
        return False
    if user.role == "Supervisor":
        return entry.status == "Submitted" and entry.employee_id in _supervised_employee_ids(user, db) and not _is_own_employee(user, entry.employee_id, db)
    if user.role == "Manager":
        return entry.status in ("Supervisor Approved", "Submitted to Manager") and entry.employee_id in _managed_employee_ids(user, db) and not _is_own_employee(user, entry.employee_id, db)
    if user.role == "Partner":
        return (entry.status in ("Manager Approved", "Submitted to Partner")
                and _partner_for_employee(entry.employee_id, db) == user.id
                and not _is_own_employee(user, entry.employee_id, db))
    return False

def _check_entry_access(entry: Entry, user: User, db: Session):
    if user.role == "Employee":
        employee = _linked_employee(user, db)
        if not employee or employee.id != entry.employee_id:
            raise HTTPException(404, "Entry not found")
    elif user.role == "Supervisor":
        if not (_is_own_employee(user, entry.employee_id, db) or entry.employee_id in _supervised_employee_ids(user, db)):
            raise HTTPException(404, "Entry not found")
    elif user.role == "Manager":
        if not (_is_own_employee(user, entry.employee_id, db) or entry.employee_id in _managed_employee_ids(user, db)):
            raise HTTPException(404, "Entry not found")
    elif user.role not in ("Admin", "Manager", "Partner"):
        raise HTTPException(403, "Insufficient permissions")

@router.post("/auth/signup", response_model=Token, status_code=201)
def signup(data: EmployeeSignup, db: Session = Depends(get_db)):
    email = data.email.lower()
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(409, "An account with this email already exists")
    employee = db.query(Employee).filter(func.lower(Employee.email) == email, Employee.is_active.is_(True)).first()
    if not employee:
        raise HTTPException(403, "Your work email was not found. Ask your administrator to add your employee record first.")
    user = User(email=email, full_name=data.full_name.strip(), password_hash=hash_password(data.password), role="Employee", company=employee.team)
    db.add(user)
    db.commit()
    return Token(access_token=create_token(user.email))

@router.post("/auth/forgot-password")
def forgot_password(data: ForgotPasswordRequest, db: Session=Depends(get_db)):
    if not password_reset_email_configured():
        raise HTTPException(503, "Password reset email is not configured. Contact your administrator.")
    user = db.query(User).filter(func.lower(User.email) == data.email.lower(), User.is_active.is_(True)).first()
    if user:
        now = datetime.utcnow()
        db.query(PasswordResetToken).filter(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None)
        ).update({PasswordResetToken.used_at: now}, synchronize_session=False)
        token = secrets.token_urlsafe(32)
        reset_token = PasswordResetToken(
            user_id=user.id,
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            expires_at=now + timedelta(minutes=30),
        )
        db.add(reset_token)
        db.commit()
        reset_url = f"{settings.frontend_url.rstrip('/')}/reset-password?token={quote(token)}"
        try:
            send_password_reset_email(user.email, reset_url)
        except Exception as exc:
            reset_token.used_at = datetime.utcnow()
            db.commit()
            logger.error("Unable to send a password reset email via SMTP host %r: %s", settings.smtp_host, exc)
    return {"message": "If an active account exists for that email, a reset link will be sent shortly."}

@router.post("/auth/reset-password")
def reset_password(data: ResetPasswordRequest, db: Session=Depends(get_db)):
    token_hash = hashlib.sha256(data.token.encode("utf-8")).hexdigest()
    reset_token = db.query(PasswordResetToken).filter(
        PasswordResetToken.token_hash == token_hash,
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.expires_at > datetime.utcnow(),
    ).first()
    if not reset_token:
        raise HTTPException(400, "This password reset link is invalid or has expired. Request a new link.")
    user = db.get(User, reset_token.user_id)
    if not user or not user.is_active:
        raise HTTPException(400, "This password reset link is invalid or has expired. Request a new link.")
    now = datetime.utcnow()
    user.password_hash = hash_password(data.new_password)
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
    ).update({PasswordResetToken.used_at: now}, synchronize_session=False)
    db.commit()
    return {"message": "Your password has been reset. You can now sign in with your new password."}

@router.post("/auth/change-password")
def change_password(data: ChangePasswordRequest, user: User=Depends(current_user), db: Session=Depends(get_db)):
    if not verify_password(data.current_password, user.password_hash):
        raise HTTPException(400, "Current password is incorrect")
    if verify_password(data.new_password, user.password_hash):
        raise HTTPException(422, "Choose a new password different from your current password")
    user.password_hash = hash_password(data.new_password)
    db.commit()
    return {"message": "Your password has been changed successfully."}

@router.post("/auth/token", response_model=Token)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.query(User).filter(func.lower(User.email) == form.username.lower()).first()
    if not user or not verify_password(form.password, user.password_hash): raise HTTPException(401, "Incorrect credentials")
    return Token(access_token=create_token(user.email))

@router.get("/auth/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "full_name": user.full_name, "role": user.role}

@router.get("/profile")
def employee_profile(user: User = Depends(current_user), db: Session = Depends(get_db)):
    employee = db.query(Employee).filter(func.lower(Employee.email) == user.email.lower()).first()
    if not employee:
        raise HTTPException(404, "No employee profile is linked to this account")
    rows = (db.query(Entry.month, func.sum(Entry.final_score), func.sum(Entry.actual))
            .filter(Entry.employee_id == employee.id)
            .group_by(Entry.month).order_by(Entry.month).all())
    recorded_rows = [(month, score or 0, actual or 0) for month, score, actual in rows if (score or 0) != 0]
    total_score = sum(score for _, score, _ in recorded_rows)
    actual_sum = sum(actual for _, _, actual in recorded_rows)
    average_score = total_score / len(recorded_rows) if recorded_rows else 0
    return {"employee": {"id": employee.id, "name": employee.name, "email": employee.email,
                          "team": employee.team, "service_line": employee.service_line},
            "total_score": total_score, "average_score": average_score,
            "actual_sum": actual_sum, "recorded_months": len(recorded_rows),
            "points": [{"month": month.isoformat(), "total_score": score or 0, "actual_sum": actual or 0}
                       for month, score, actual in recorded_rows]}

@router.get("/employees", response_model=list[EmployeeOut])
def employees(db: Session=Depends(get_db), user: User=Depends(current_user)):
    query = db.query(Employee).filter(Employee.is_active.is_(True))
    if user.role == "Employee":
        own = _linked_employee(user, db)
        return [own] if own else []
    if user.role == "Supervisor":
        allowed_ids = _supervised_employee_ids(user, db)
        own = _linked_employee(user, db)
        if own:
            allowed_ids.add(own.id)
        return query.filter(Employee.id.in_(allowed_ids)).all() if allowed_ids else []
    if user.role == "Manager":
        allowed_ids = _managed_employee_ids(user, db)
        return query.filter(Employee.id.in_(allowed_ids)).all() if allowed_ids else []
    if user.role not in ("Admin", "Partner", "Manager"):
        raise HTTPException(403, "Insufficient permissions")
    return query.all()

@router.get("/admin/users", response_model=list[UserOut])
def list_users(db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
#def list_users(db: Session=Depends(get_db), _=Depends(current_user)):
    return db.query(User).order_by(User.full_name, User.email).all()

@router.get("/reviewers", response_model=list[UserOut])
def list_reviewers(db: Session=Depends(get_db), _=Depends(require_roles("Admin", "Partner"))):
    return (db.query(User).filter(User.is_active.is_(True), User.role == "Supervisor")
            .order_by(User.full_name, User.email).all())

@router.get("/admin/supervision")
def list_supervision(db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    SupervisorAccount = aliased(User)
    ManagerAccount = aliased(User)
    rows = (db.query(Employee, EmployeeSupervisor.supervisor_user_id, SupervisorAccount.full_name,
                     EmployeeManager.manager_user_id, ManagerAccount.full_name)
            .outerjoin(EmployeeSupervisor, EmployeeSupervisor.employee_id == Employee.id)
            .outerjoin(SupervisorAccount, SupervisorAccount.id == EmployeeSupervisor.supervisor_user_id)
            .outerjoin(EmployeeManager, EmployeeManager.employee_id == Employee.id)
            .outerjoin(ManagerAccount, ManagerAccount.id == EmployeeManager.manager_user_id)
            .filter(Employee.is_active.is_(True)).order_by(Employee.name).all())
    return [{"employee_id": employee.id, "employee_name": employee.name,
             "supervisor_user_id": supervisor_id, "supervisor_name": supervisor_name,
             "manager_user_id": manager_id, "manager_name": manager_name}
            for employee, supervisor_id, supervisor_name, manager_id, manager_name in rows]

@router.put("/admin/employees/{employee_id}/supervisor")
def assign_employee_supervisor(employee_id: int, data: SupervisorAssignmentUpdate,
                               db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    employee = db.get(Employee, employee_id)
    if not employee or not employee.is_active:
        raise HTTPException(404, "Employee not found")
    assignment = db.get(EmployeeSupervisor, employee_id)
    if data.supervisor_user_id is None:
        if assignment:
            db.delete(assignment)
        db.commit()
        return {"employee_id": employee_id, "supervisor_user_id": None}
    supervisor = db.get(User, data.supervisor_user_id)
    if not supervisor or not supervisor.is_active or supervisor.role != "Supervisor":
        raise HTTPException(422, "Choose an active user with the Supervisor role")
    if employee.email and employee.email.lower() == supervisor.email.lower():
        raise HTTPException(422, "An employee cannot supervise their own KPI entries")
    if assignment is None:
        assignment = EmployeeSupervisor(employee_id=employee_id, supervisor_user_id=supervisor.id)
        db.add(assignment)
    else:
        assignment.supervisor_user_id = supervisor.id
    db.commit()
    return {"employee_id": employee_id, "supervisor_user_id": supervisor.id,
            "supervisor_name": supervisor.full_name}

@router.put("/admin/employees/{employee_id}/manager")
def assign_employee_manager(employee_id: int, data: ManagerAssignmentUpdate,
                            db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    employee = db.get(Employee, employee_id)
    if not employee or not employee.is_active:
        raise HTTPException(404, "Employee not found")
    assignment = db.get(EmployeeManager, employee_id)
    if data.manager_user_id is None:
        if assignment:
            db.delete(assignment)
        db.commit()
        return {"employee_id": employee_id, "manager_user_id": None}
    manager = db.get(User, data.manager_user_id)
    if not manager or not manager.is_active or manager.role != "Manager":
        raise HTTPException(422, "Choose an active user with the Manager role")
    if employee.email and employee.email.lower() == manager.email.lower():
        raise HTTPException(422, "Managers' own entries route to their assigned Partner; do not assign the Manager to themselves")
    if assignment is None:
        assignment = EmployeeManager(employee_id=employee_id, manager_user_id=manager.id)
        db.add(assignment)
    else:
        assignment.manager_user_id = manager.id
    db.commit()
    return {"employee_id": employee_id, "manager_user_id": manager.id, "manager_name": manager.full_name}

@router.get("/admin/manager-partners")
def list_manager_partners(db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    PartnerAccount = aliased(User)
    rows = (db.query(User, ManagerPartner.partner_user_id, PartnerAccount.full_name)
            .outerjoin(ManagerPartner, ManagerPartner.manager_user_id == User.id)
            .outerjoin(PartnerAccount, PartnerAccount.id == ManagerPartner.partner_user_id)
            .filter(User.role == "Manager", User.is_active.is_(True))
            .order_by(User.full_name, User.email).all())
    return [{"manager_user_id": manager.id, "manager_name": manager.full_name,
             "partner_user_id": partner_id, "partner_name": partner_name}
            for manager, partner_id, partner_name in rows]

@router.put("/admin/managers/{manager_user_id}/partner")
def assign_manager_partner(manager_user_id: int, data: ManagerPartnerAssignmentUpdate,
                           db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    manager = db.get(User, manager_user_id)
    if not manager or not manager.is_active or manager.role != "Manager":
        raise HTTPException(404, "Active Manager not found")
    assignment = db.get(ManagerPartner, manager_user_id)
    if data.partner_user_id is None:
        if assignment:
            db.delete(assignment)
        db.commit()
        return {"manager_user_id": manager_user_id, "partner_user_id": None}
    partner = db.get(User, data.partner_user_id)
    if not partner or not partner.is_active or partner.role != "Partner":
        raise HTTPException(422, "Choose an active user with the Partner role")
    if assignment is None:
        assignment = ManagerPartner(manager_user_id=manager.id, partner_user_id=partner.id)
        db.add(assignment)
    else:
        assignment.partner_user_id = partner.id
    db.commit()
    return {"manager_user_id": manager.id, "partner_user_id": partner.id, "partner_name": partner.full_name}

@router.patch("/admin/users/{user_id}/role", response_model=UserOut)
def update_user_role(user_id: int, data: UserRoleUpdate, db: Session=Depends(get_db), admin: User=Depends(require_roles("Admin"))):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(404, "User not found")
    if user.id == admin.id and data.role != "Admin":
        raise HTTPException(400, "You cannot change your own role")
    if user.role == "Supervisor" and data.role != "Supervisor":
        assigned_count = db.query(EmployeeSupervisor).filter(EmployeeSupervisor.supervisor_user_id == user.id).count()
        if assigned_count:
            raise HTTPException(409, "Reassign or remove this supervisor's employees before changing their role")
    if user.role == "Manager" and data.role != "Manager":
        assigned_employees = db.query(EmployeeManager).filter(EmployeeManager.manager_user_id == user.id).count()
        partner_assignment = db.get(ManagerPartner, user.id)
        if assigned_employees or partner_assignment:
            raise HTTPException(409, "Reassign this Manager's employees and Partner before changing their role")
    if user.role == "Partner" and data.role != "Partner":
        if db.query(ManagerPartner).filter(ManagerPartner.partner_user_id == user.id).count():
            raise HTTPException(409, "Assign another Partner to this Manager before changing the role")
    if user.role == "Admin" and data.role != "Admin":
        active_admins = db.query(User).filter(User.role == "Admin", User.is_active.is_(True)).count()
        if active_admins <= 1:
            raise HTTPException(409, "At least one active Admin account must remain")
    user.role = data.role
    db.commit()
    db.refresh(user)
    return user

@router.delete("/admin/users/{user_id}", status_code=204)
def delete_user(user_id: int, db: Session=Depends(get_db), admin: User=Depends(require_roles("Admin"))):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(404, "User not found")
    if user.id == admin.id:
        raise HTTPException(400, "You cannot delete your own account")
    if user.role == "Admin" and user.is_active:
        active_admins = db.query(User).filter(User.role == "Admin", User.is_active.is_(True)).count()
        if active_admins <= 1:
            raise HTTPException(409, "At least one active Admin account must remain")
    db.query(EmployeeSupervisor).filter(EmployeeSupervisor.supervisor_user_id == user.id).delete(synchronize_session=False)
    db.query(EmployeeManager).filter(EmployeeManager.manager_user_id == user.id).delete(synchronize_session=False)
    db.query(ManagerPartner).filter(or_(ManagerPartner.manager_user_id == user.id,
                                        ManagerPartner.partner_user_id == user.id)).delete(synchronize_session=False)
    db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user.id).delete(synchronize_session=False)
    db.delete(user)
    db.commit()
    return Response(status_code=204)

@router.get("/kpis", response_model=list[KPIOut])
# def list_kpis(db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
def list_kpis(db: Session=Depends(get_db)):
    return db.query(KPI).order_by(KPI.code).all()

@router.post("/kpis", response_model=KPIOut, status_code=201)
def create_kpi(data: KPICreate, db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    code = data.code.strip()
    name = data.name.strip()
    perspective = data.perspective.strip()
    if not code or not name or not perspective:
        raise HTTPException(422, "KPI code, name, and perspective cannot be blank")
    if db.query(KPI).filter(func.lower(KPI.code) == code.lower()).first():
        raise HTTPException(409, "A KPI with this code already exists")
    kpi = KPI(code=code, name=name, perspective=perspective,
              perspective_weight=data.perspective_weight, kpi_weight=data.kpi_weight,
              target=data.target, unit_notes=data.unit_notes.strip() or None if data.unit_notes else None)
    db.add(kpi)
    db.commit()
    db.refresh(kpi)
    return kpi

def _employee_kpi_assignments(db: Session, employee_id: int):
    rows = (db.query(EmployeeKPI, KPI).join(KPI, EmployeeKPI.kpi_id == KPI.id)
            .filter(EmployeeKPI.employee_id == employee_id, EmployeeKPI.is_active.is_(True))
            .order_by(KPI.code).all())
    return [{"employee_id": assignment.employee_id, "kpi_id": kpi.id, "code": kpi.code,
             "name": kpi.name, "perspective": kpi.perspective,
             "perspective_weight": assignment.perspective_weight if assignment.perspective_weight is not None else kpi.perspective_weight,
             "kpi_weight": assignment.kpi_weight if assignment.kpi_weight is not None else kpi.kpi_weight,
             "target": assignment.target} for assignment, kpi in rows]

@router.get("/admin/employees/{employee_id}/kpis")
def get_employee_kpis(employee_id: int, db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    employee = db.get(Employee, employee_id)
    if not employee or not employee.is_active:
        raise HTTPException(404, "Employee not found")
    return _employee_kpi_assignments(db, employee_id)

@router.put("/admin/employees/{employee_id}/kpis")
def set_employee_kpis(employee_id: int, data: EmployeeKPIAssignmentUpdate, db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    employee = db.get(Employee, employee_id)
    if not employee or not employee.is_active:
        raise HTTPException(404, "Employee not found")
    ids = [assignment.kpi_id for assignment in data.assignments]
    if len(ids) != len(set(ids)):
        raise HTTPException(422, "Each KPI can only be assigned once")
    kpis = {kpi.id: kpi for kpi in db.query(KPI).filter(KPI.id.in_(ids)).all()} if ids else {}
    if len(kpis) != len(ids):
        raise HTTPException(422, "One or more KPI IDs do not exist")
    for assignment in db.query(EmployeeKPI).filter(EmployeeKPI.employee_id == employee_id).all():
        assignment.is_active = False
    for item in data.assignments:
        if item.target < 0:
            raise HTTPException(422, "Targets cannot be negative")
        assignment = db.get(EmployeeKPI, (employee_id, item.kpi_id))
        changed = assignment is None or (assignment.target != item.target or assignment.kpi_weight != item.kpi_weight
                                         or assignment.perspective_weight != item.perspective_weight)
        if assignment is None:
            assignment = EmployeeKPI(employee_id=employee_id, kpi_id=item.kpi_id, target=item.target,
                                     kpi_weight=item.kpi_weight, perspective_weight=item.perspective_weight, is_active=True)
            db.add(assignment)
        else:
            assignment.target = item.target
            assignment.kpi_weight = item.kpi_weight
            assignment.perspective_weight = item.perspective_weight
            assignment.is_active = True
        if changed:
            for entry in db.query(Entry).filter(
                Entry.employee_id == employee_id, Entry.kpi_id == item.kpi_id,
                Entry.status.in_(("Draft", "Rejected"))
            ).all():
                entry.target_snapshot = item.target
                calculate(entry, kpis[item.kpi_id], assignment)
    db.commit()
    return _employee_kpi_assignments(db, employee_id)

@router.patch("/kpis/{kpi_id}", response_model=KPIOut)
def update_kpi(kpi_id: int, data: KPIUpdate, db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    kpi = db.get(KPI, kpi_id)
    if not kpi:
        raise HTTPException(404, "KPI not found")
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "No KPI changes provided")
    if any(value is None for field, value in changes.items() if field != "unit_notes"):
        raise HTTPException(422, "KPI name, perspective, weights, and target cannot be empty")
    for field in ("name", "perspective", "unit_notes"):
        if field in changes and changes[field] is not None:
            changes[field] = changes[field].strip() or (None if field == "unit_notes" else "")
    if not changes.get("name", kpi.name).strip() or not changes.get("perspective", kpi.perspective).strip():
        raise HTTPException(422, "KPI name and perspective cannot be blank")
    for field, value in changes.items():
        setattr(kpi, field, value)
    for entry in db.query(Entry).filter(Entry.kpi_id == kpi.id).all():
        assignment = db.get(EmployeeKPI, (entry.employee_id, entry.kpi_id))
        calculate(entry, kpi, assignment)
    db.commit()
    db.refresh(kpi)
    return kpi

@router.get("/my/entries")
def my_entries(month: date|None=None, user: User=Depends(current_user), db: Session=Depends(get_db)):
    employee = _linked_employee(user, db)
    if not employee:
        raise HTTPException(404, "No employee profile is linked to this account")
    query = db.query(Entry, KPI).join(KPI, Entry.kpi_id == KPI.id).filter(Entry.employee_id == employee.id)
    if month:
        query = query.filter(Entry.month == month)
    return [{"id": entry.id, "employee_id": entry.employee_id, "kpi_id": entry.kpi_id,
             "month": entry.month, "actual": entry.actual, "performance_pct": entry.performance_pct,
             "score": entry.score, "final_score": entry.final_score, "status": entry.status,
             "employee_comments": entry.employee_comments, "supervisor_comments": entry.supervisor_comments,
             "manager_comments": entry.manager_comments, "partner_comments": entry.partner_comments,
             "kpi_name": kpi.name, "kpi_code": kpi.code, "target": entry.target_snapshot if entry.target_snapshot is not None else kpi.target,
             "unit_notes": kpi.unit_notes, "perspective": kpi.perspective,
             "has_context": entry.context is not None,
             "context_filename": _unpack_context(entry.context)[0] if entry.context else None}
            for entry, kpi in query.order_by(KPI.perspective, KPI.name).all()]

@router.post("/my/entries/submit")
def submit_month_entries(month: date, data: BulkEntrySubmission, user: User=Depends(current_user), db: Session=Depends(get_db)):
    if user.role not in ("Employee", "Supervisor", "Partner", "Manager"):
        raise HTTPException(403, "This account cannot submit personal KPI actuals")
    employee = _linked_employee(user, db)
    if not employee:
        raise HTTPException(404, "No active employee profile is linked to this account")
    submission_status = _submission_status(user, employee.id, db)
    submitted_ids = [item.entry_id for item in data.entries]
    if len(submitted_ids) != len(set(submitted_ids)):
        raise HTTPException(422, "Each KPI entry can only be included once")
    editable_rows = (db.query(Entry, KPI).join(KPI, Entry.kpi_id == KPI.id)
                     .filter(Entry.employee_id == employee.id, Entry.month == month,
                             Entry.status.in_(("Draft", "Rejected"))).all())
    editable_ids = {entry.id for entry, _ in editable_rows}
    if not editable_ids:
        raise HTTPException(400, "There are no draft or rejected KPI entries to submit for this month")
    if set(submitted_ids) != editable_ids:
        raise HTTPException(422, "Submit every draft or rejected KPI entry for the selected month together")
    actuals = {item.entry_id: item for item in data.entries}
    for entry, kpi in editable_rows:
        item = actuals[entry.id]
        entry.actual = item.actual
        entry.employee_comments = item.employee_comments
        calculate(entry, kpi, db.get(EmployeeKPI, (entry.employee_id, entry.kpi_id)))
        entry.status = submission_status
    db.commit()
    return {"submitted": len(editable_rows), "month": month.isoformat()}


@router.post("/employees", response_model=EmployeeOut)
def add_employee(data: EmployeeCreate, db: Session=Depends(get_db), _=Depends(require_roles("Admin","Partner"))):
    obj=Employee(**data.model_dump())
    db.add(obj)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Employee could not be saved (duplicate record). or conflicting Id(pkey)")
    db.refresh(obj) 
    # db.commit(); 
    # db.refresh(obj); 
    return obj

@router.delete("/admin/employees/{employee_id}", status_code=204)
def delete_employee(employee_id: int, db: Session=Depends(get_db), admin: User=Depends(require_roles("Admin"))):
    employee = db.get(Employee, employee_id)
    if not employee:
        raise HTTPException(404, "Employee not found")
    linked_user = None
    if employee.email:
        linked_user = db.query(User).filter(func.lower(User.email) == employee.email.lower()).first()
        if linked_user:
            if linked_user.id == admin.id:
                raise HTTPException(409, "Cannot delete the employee record linked to your admin account")
            if linked_user.role == "Admin" and linked_user.is_active:
                active_admins = db.query(User).filter(User.role == "Admin", User.is_active.is_(True)).count()
                if active_admins <= 1:
                    raise HTTPException(409, "At least one active Admin account must remain")
    employee.is_active = False
    assignment = db.get(EmployeeSupervisor, employee_id)
    if assignment:
        db.delete(assignment)
    manager_assignment = db.get(EmployeeManager, employee_id)
    if manager_assignment:
        db.delete(manager_assignment)
    if linked_user:
        db.query(EmployeeSupervisor).filter(EmployeeSupervisor.supervisor_user_id == linked_user.id).delete(synchronize_session=False)
        db.query(EmployeeManager).filter(EmployeeManager.manager_user_id == linked_user.id).delete(synchronize_session=False)
        db.query(ManagerPartner).filter(or_(ManagerPartner.manager_user_id == linked_user.id,
                                            ManagerPartner.partner_user_id == linked_user.id)).delete(synchronize_session=False)
        db.query(PasswordResetToken).filter(PasswordResetToken.user_id == linked_user.id).delete(synchronize_session=False)
        db.delete(linked_user)
    db.commit()
    return Response(status_code=204)

@router.get("/entries", response_model=list[EntryOut])
def entries(month: str|None=None, employee_id: int|None=None, db: Session=Depends(get_db), user:User=Depends(current_user)):
    q=db.query(Entry, Employee.name, KPI).join(Employee, Entry.employee_id==Employee.id).join(KPI, Entry.kpi_id==KPI.id)
    if month: q=q.filter(Entry.month==month)
    if user.role == "Employee":
        employee = _linked_employee(user, db)
        if not employee: raise HTTPException(404, "No employee profile is linked to this account")
        q=q.filter(Entry.employee_id==employee.id)
    elif user.role == "Supervisor":
        visible_ids = _supervised_employee_ids(user, db)
        q = q.filter(Entry.employee_id.in_(visible_ids)) if visible_ids else q.filter(Entry.id == -1)
        if employee_id:
            q = q.filter(Entry.employee_id == employee_id)
    elif user.role == "Manager":
        visible_ids = _managed_employee_ids(user, db)
        q = q.filter(Entry.employee_id.in_(visible_ids)) if visible_ids else q.filter(Entry.id == -1)
        if employee_id:
            q = q.filter(Entry.employee_id == employee_id)
    elif user.role in ("Partner", "Admin"):
        if employee_id:
            q=q.filter(Entry.employee_id==employee_id)
    else:
        raise HTTPException(403, "Insufficient permissions")
    rows = q.all()
    own_employee = _linked_employee(user, db) if user.role in ("Supervisor", "Manager", "Partner") else None
    supervised_ids = _supervised_employee_ids(user, db) if user.role == "Supervisor" else set()
    managed_ids = _managed_employee_ids(user, db) if user.role == "Manager" else set()
    return [{"id": entry.id, "employee_id": entry.employee_id, "employee_name": employee_name,
             "kpi_id": entry.kpi_id, "kpi_name": kpi.name, "month": entry.month,
             "actual": entry.actual, "performance_pct": entry.performance_pct, "score": entry.score,
             "target": entry.target_snapshot if entry.target_snapshot is not None else kpi.target,
             "final_score": entry.final_score, "status": entry.status,
             "workflow_bypassed": entry.workflow_bypassed,
             "employee_comments": entry.employee_comments,
             "supervisor_comments": entry.supervisor_comments, "manager_comments": entry.manager_comments,
             "partner_comments": entry.partner_comments,
             "can_review": ((user.role == "Supervisor" and entry.status == "Submitted" and not entry.workflow_bypassed and entry.employee_id in supervised_ids and (not own_employee or own_employee.id != entry.employee_id)) or
                            (user.role == "Manager" and entry.status in ("Supervisor Approved", "Submitted to Manager") and not entry.workflow_bypassed and entry.employee_id in managed_ids and (not own_employee or own_employee.id != entry.employee_id)) or
                            (user.role == "Partner" and entry.status in ("Manager Approved", "Submitted to Partner") and not entry.workflow_bypassed and _partner_for_employee(entry.employee_id, db) == user.id and (not own_employee or own_employee.id != entry.employee_id))),
             "has_context": entry.context is not None,
             "context_filename": _unpack_context(entry.context)[0] if entry.context else None}
            for entry, employee_name, kpi in rows]

@router.delete("/entries/{entry_id}", status_code=204)
def delete_entry(entry_id: int, db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    entry = db.get(Entry, entry_id)
    if not entry:
        raise HTTPException(404, "KPI entry not found")
    db.delete(entry)
    db.commit()
    return Response(status_code=204)

@router.post("/entries/{entry_id}/context")
def upload_entry_context(entry_id: int, file: UploadFile=File(...), db: Session=Depends(get_db), user: User=Depends(current_user)):
    entry = db.get(Entry, entry_id)
    if not entry:
        raise HTTPException(404, "Entry not found")
    _check_entry_access(entry, user, db)
    if entry.status not in ("Draft", "Rejected"):
        raise HTTPException(400, "Documents can only be added to draft or rejected entries")
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    extension = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if not filename or extension not in ALLOWED_CONTEXT_EXTENSIONS:
        raise HTTPException(415, "Attach a PDF, Word, Excel, PowerPoint, TXT, CSV, PNG, or JPG document")
    content = file.file.read(MAX_CONTEXT_SIZE + 1)
    if not content:
        raise HTTPException(400, "The selected document is empty")
    if len(content) > MAX_CONTEXT_SIZE:
        raise HTTPException(413, "Documents must be 10 MB or smaller")
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    entry.context = _pack_context(filename, content_type, content)
    db.commit()
    return {"has_context": True, "context_filename": filename, "size": len(content)}

@router.get("/entries/{entry_id}/context")
def download_entry_context(entry_id: int, db: Session=Depends(get_db), user: User=Depends(current_user)):
    entry = db.get(Entry, entry_id)
    if not entry:
        raise HTTPException(404, "Entry not found")
    _check_entry_access(entry, user, db)
    if not entry.context:
        raise HTTPException(404, "No document is attached to this entry")
    filename, content_type, content = _unpack_context(entry.context)
    safe_filename = quote(filename, safe="")
    return Response(content=content, media_type=content_type,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{safe_filename}",
                             "X-Content-Type-Options": "nosniff"})

@router.delete("/entries/{entry_id}/context", status_code=204)
def delete_entry_context(entry_id: int, db: Session=Depends(get_db), user: User=Depends(current_user)):
    entry = db.get(Entry, entry_id)
    if not entry:
        raise HTTPException(404, "Entry not found")
    _check_entry_access(entry, user, db)
    if entry.status not in ("Draft", "Rejected"):
        raise HTTPException(400, "Documents can only be removed from draft or rejected entries")
    entry.context = None
    db.commit()

@router.patch("/entries/{entry_id}", response_model=EntryOut, response_model_exclude_unset=True)
def update_entry(entry_id:int, data:EntryUpdate, db:Session=Depends(get_db), user:User=Depends(current_user)):
    if user.role not in ("Employee", "Supervisor", "Partner", "Manager"):
        raise HTTPException(403, "This account cannot edit personal KPI actuals")
    obj=db.get(Entry, entry_id)
    if not obj or obj.status not in ("Draft","Rejected"): raise HTTPException(400,"Entry unavailable for editing")
    employee = _linked_employee(user, db)
    if not employee or obj.employee_id != employee.id: raise HTTPException(404, "Entry not found")
    for k,v in data.model_dump(exclude_unset=True).items(): setattr(obj,k,v)
    calculate(obj, db.get(KPI,obj.kpi_id), db.get(EmployeeKPI, (obj.employee_id, obj.kpi_id))); db.commit(); db.refresh(obj); return obj

@router.patch("/entries/{entry_id}/review-edit", response_model=EntryOut, response_model_exclude_unset=True)
def reviewer_edit_entry(entry_id: int, data: EntryUpdate, db: Session=Depends(get_db), user: User=Depends(current_user)):
    entry = db.get(Entry, entry_id)
    if not entry:
        raise HTTPException(404, "Entry not found")
    if not _can_review_entry(user, entry, db):
        raise HTTPException(403, "This entry is not in your review queue")
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "No entry changes provided")
    for field, value in changes.items():
        setattr(entry, field, value)
    calculate(entry, db.get(KPI, entry.kpi_id), db.get(EmployeeKPI, (entry.employee_id, entry.kpi_id)))
    db.commit()
    db.refresh(entry)
    return entry

@router.patch("/admin/entries/{entry_id}/actual", response_model=EntryOut, response_model_exclude_unset=True)
def admin_update_entry_actual(entry_id: int, data: AdminEntryActualUpdate,
                              db: Session=Depends(get_db), _=Depends(require_roles("Admin"))):
    entry = db.get(Entry, entry_id)
    if not entry:
        raise HTTPException(404, "Entry not found")
    if data.actual is not None and not math.isfinite(data.actual):
        raise HTTPException(422, "Actual must be a finite number")
    entry.actual = data.actual
    calculate(entry, db.get(KPI, entry.kpi_id), db.get(EmployeeKPI, (entry.employee_id, entry.kpi_id)))
    db.commit()
    db.refresh(entry)
    return entry

@router.post("/entries/{entry_id}/submit", response_model=EntryOut, response_model_exclude_unset=True)
def submit(entry_id:int, db:Session=Depends(get_db), user:User=Depends(current_user)):
    if user.role not in ("Employee", "Supervisor", "Partner", "Manager"):
        raise HTTPException(403, "This account cannot submit personal KPI actuals")
    obj=db.get(Entry,entry_id)
    if not obj or obj.actual is None: raise HTTPException(400,"Actual is required")
    employee = _linked_employee(user, db)
    if not employee or obj.employee_id != employee.id: raise HTTPException(404, "Entry not found")
    if obj.status not in ("Draft", "Rejected"): raise HTTPException(400, "Entry unavailable for submission")
    obj.status=_submission_status(user, employee.id, db); db.commit(); db.refresh(obj); return obj

@router.patch("/entries/{entry_id}/review", response_model=EntryOut, response_model_exclude_unset=True)
def review(entry_id:int, data:ReviewUpdate, db:Session=Depends(get_db), user:User=Depends(current_user)):
    obj=db.get(Entry,entry_id)
    if not obj: raise HTTPException(404,"Entry not found")
    if not _can_review_entry(user, obj, db):
        raise HTTPException(403, "This entry is not in your review queue")
    is_supervisor_review = user.role == "Supervisor"
    is_manager_review = user.role == "Manager"
    comments = data.supervisor_comments if is_supervisor_review else data.manager_comments if is_manager_review else data.partner_comments
    if data.status == "Rejected" and not (comments or "").strip():
        raise HTTPException(422, "Add reviewer feedback before rejecting an entry")
    if data.status == "Approved" and obj.actual is None:
        raise HTTPException(400, "An actual value is required before approval")
    if is_supervisor_review:
        obj.supervisor_comments = comments
        obj.status = "Supervisor Approved" if data.status == "Approved" else "Rejected"
    elif is_manager_review:
        obj.manager_comments = comments
        obj.status = "Manager Approved" if data.status == "Approved" else "Rejected"
    else:
        obj.partner_comments = comments
        obj.status = "Approved" if data.status == "Approved" else "Rejected"
    db.commit(); db.refresh(obj); return obj

@router.post("/admin/generate-month")
def generate(data:GenerateRequest, db:Session=Depends(get_db), _=Depends(require_roles("Admin","Partner"))): return {"created":generate_month(db,data.month)}

@router.post("/entries/import-excel")
def import_entry_actuals(file: UploadFile=File(...), month: date=Form(...), employee_id: int|None=Form(default=None),
                         bypass_approval: bool=Form(default=False),
                         db: Session=Depends(get_db), user: User=Depends(current_user)):
    if bypass_approval and user.role != "Admin":
        raise HTTPException(403, "Only Admins can bypass the approval workflow")
    if user.role in ("Employee", "Supervisor", "Partner", "Manager"):
        employee = _linked_employee(user, db)
        if not employee:
            raise HTTPException(404, "No employee profile is linked to this account")
    elif user.role == "Admin":
        if employee_id is None:
            raise HTTPException(422, "Select an employee for this import")
        employee = db.get(Employee, employee_id)
        if not employee:
            raise HTTPException(404, "Employee not found")
    else:
        raise HTTPException(403, "This account cannot import KPI actuals")

    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(415, "Upload an Excel .xlsx workbook")
    content = file.file.read(MAX_IMPORT_SIZE + 1)
    if len(content) > MAX_IMPORT_SIZE:
        raise HTTPException(413, "Excel workbooks must be 10 MB or smaller")
    rows = _parse_excel_entry_rows(content)
    reporting_month = date(month.year, month.month, 1)
    assignments = (db.query(EmployeeKPI, KPI).join(KPI, EmployeeKPI.kpi_id == KPI.id)
                   .filter(EmployeeKPI.employee_id == employee.id, EmployeeKPI.is_active.is_(True)).all())
    if not assignments:
        raise HTTPException(400, "This employee has no active KPI assignments")

    issues = []
    resolved = []
    seen_kpis = set()
    for row in rows:
        excel_row = row.get("row_number")
        kpi = _match_import_kpi(row, assignments)
        if not kpi:
            issues.append({"row": excel_row, "kpi": row.get("label") or row.get("code"), "reason": "Could not match to an active employee KPI"})
            continue
        if kpi.id in seen_kpis:
            issues.append({"row": excel_row, "kpi": kpi.name, "reason": "Duplicate KPI row; the first matching row was kept"})
            continue
        seen_kpis.add(kpi.id)
        try:
            actual = float(row["actual"])
        except (TypeError, ValueError):
            issues.append({"row": excel_row, "kpi": kpi.name, "reason": "Actual must be a number"})
            continue
        if not math.isfinite(actual):
            issues.append({"row": excel_row, "kpi": kpi.name, "reason": "Actual must be a finite number"})
            continue
        resolved.append((row, kpi, actual))

    created_entries = 0
    for assignment, kpi in assignments:
        entry = db.query(Entry).filter_by(employee_id=employee.id, kpi_id=kpi.id, month=reporting_month).first()
        if entry is None:
            entry = Entry(employee_id=employee.id, kpi_id=kpi.id, month=reporting_month,
                          target_snapshot=assignment.target, status="Draft")
            db.add(entry)
            db.flush()
            created_entries += 1

    imported = 0
    protected = 0
    for row, kpi, actual in resolved:
        entry = db.query(Entry).filter_by(employee_id=employee.id, kpi_id=kpi.id, month=reporting_month).first()
        importable_statuses = ("Draft", "Rejected")
        if entry.status not in importable_statuses and not (bypass_approval and entry.status in ("Submitted", "Supervisor Approved")):
            protected += 1
            issues.append({"row": None, "kpi": kpi.name, "reason": f"Entry is {entry.status}; existing reviewed data was left unchanged"})
            continue
        if entry.target_snapshot is None:
            entry.target_snapshot = next(assignment.target for assignment, assigned_kpi in assignments if assigned_kpi.id == kpi.id)
        entry.actual = actual
        entry.employee_comments = row["comments"]
        calculate(entry, kpi, next(assignment for assignment, assigned_kpi in assignments if assigned_kpi.id == kpi.id))
        if bypass_approval:
            entry.status = "Submitted"
            entry.workflow_bypassed = True
        imported += 1

    db.commit()
    return {"employee_id": employee.id, "employee_name": employee.name, "month": reporting_month.isoformat(),
            "imported": imported, "created_entries": created_entries, "protected": protected,
            "approval_bypassed": bool(bypass_approval), "issues": issues}

@router.get("/dashboard")
def dashboard(month:str, db:Session=Depends(get_db), _=Depends(require_roles("Manager","Partner","Admin"))):
    team_rows=(db.query(Employee.team,func.avg(Entry.final_score)).join(Entry).filter(Entry.month==month).group_by(Employee.team).all())
    people=(db.query(Employee.id, Employee.name, Employee.team, func.sum(Entry.final_score))
            .join(Entry).filter(Entry.month==month).group_by(Employee.id).all())
    return {"month":month,"teams":[{"team":x,"average_score":y or 0} for x,y in team_rows],"employees":[{"employee_id":employee_id,"employee":name,"team":team,"total_score":total_score or 0,"percentage_score":(total_score or 0) / 5 * 100} for employee_id,name,team,total_score in people]}

@router.get("/dashboard/employee-trend")
def employee_trend(employee_id:int, start_month:str|None=None, end_month:str|None=None, year:int|None=None,
                   db:Session=Depends(get_db), _=Depends(require_roles("Manager","Partner","Admin"))):
    employee = db.get(Employee, employee_id)
    if not employee: raise HTTPException(404, "Employee not found")
    if start_month is None and end_month is None:
        selected_year = year or date.today().year
        start, end = date(selected_year, 1, 1), date(selected_year, 12, 1)
    elif start_month is None or end_month is None:
        raise HTTPException(422, "Provide both start_month and end_month")
    else:
        try:
            start = date.fromisoformat(f"{start_month}-01")
            end = date.fromisoformat(f"{end_month}-01")
        except ValueError:
            raise HTTPException(422, "Months must use YYYY-MM format")
        if start > end:
            raise HTTPException(422, "Start month must be on or before end month")
    rows = (db.query(Entry.month, func.sum(Entry.final_score))
              .filter(Entry.employee_id == employee_id, Entry.month >= start, Entry.month <= end)
              .group_by(Entry.month).order_by(Entry.month).all())
    percentage_by_month = {month: (total_score or 0) / 5 * 100 for month, total_score in rows}
    points = []
    current = start
    while current <= end:
        points.append({"month": current.isoformat(), "percentage_score": percentage_by_month.get(current, 0)})
        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)
    return {"employee_id":employee.id,"employee":employee.name,
            "start_month":start.isoformat(),"end_month":end.isoformat(),"points":points}
