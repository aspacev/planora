"""HTTP around the AI intake. No business logic here — it is in app/ai/."""

import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session as DbSession

from app.access import Action, can, parse_role
from app.ai import intake, usage
from app.ai.catalog import CATALOG
from app.ai.credentials import (
    KeyRequired,
    available_models,
    credential,
    provider_for,
    save_credential,
)
from app.ai.provider import LlmError, LlmProvider
from app.ai.spec import UPLOAD_PATH, SpecError, extract, max_chars
from app.api.deps import project_granted
from app.auth import current_user
from app.config import get_settings
from app.db import get_db
from app.models import (
    AiSession,
    LlmProviderKind,
    Membership,
    Organization,
    Project,
    Task,
    User,
)
from app.orgs import current_membership
from app import throttle

router = APIRouter(prefix="/api/ai", tags=["ai"])


# The membership comes from current_membership — that is, from the organization
# chosen by the switcher on the session — rather than "the first one by id", as
# it used to. First-by-id made AI blind to the switcher: a person working in
# their second organization read and configured the first one's LLM key, spent
# its tokens and filed AI sessions into it — that is, into an organization
# foreign to the current screen.


def _admin(membership: Membership = Depends(current_membership)) -> Membership:
    if not can(parse_role(membership.role), Action.ORG_ADMIN):
        raise HTTPException(status_code=403, detail="forbidden")
    return membership


def _writer(membership: Membership = Depends(current_membership)) -> Membership:
    if not can(parse_role(membership.role), Action.PROJECT_WRITE):
        raise HTTPException(status_code=403, detail="forbidden")
    return membership


def _creator(membership: Membership = Depends(current_membership)) -> Membership:
    """Whoever may create a project — the interview ends in exactly that.

    The same rule as POST /api/projects: a membership narrowed to particular
    projects has no grant on a project that does not exist yet, so it creates
    none. Asking for the role alone let a narrowed editor make projects through
    the interview — around the narrowing — and read the organization's other
    interviews along the way.
    """
    if not can(
        parse_role(membership.role), Action.PROJECT_WRITE, scoped=membership.project_scoped
    ):
        raise HTTPException(status_code=403, detail="forbidden")
    return membership


def _refuse(error: Exception) -> HTTPException:
    """A model failure is not a 500.

    A timeout, garbage instead of a schema and an exhausted key limit are states
    a person is told about in words, while the conversation and the draft are
    preserved: the session continues from the same place.
    """
    code = getattr(error, "code", "llm_failed")
    if code == "llm_not_configured":
        return HTTPException(status_code=409, detail=code)
    return HTTPException(status_code=502, detail=code)


# --- the LLM connection ------------------------------------------------------


class ProviderOut(BaseModel):
    id: LlmProviderKind
    #: The provider's proper name; empty for `custom`, which the screen names itself.
    name: str
    #: None — the organization types the address.
    base_url: str | None


@router.get("/providers", response_model=list[ProviderOut])
def read_providers(membership: Membership = Depends(_admin)):
    """The providers the connection form offers, in the catalogue's order."""
    return [
        ProviderOut(id=spec.kind, name=spec.name, base_url=spec.base_url)
        for spec in CATALOG.values()
    ]


class ConnectionIn(BaseModel):
    """What names a connection before a model is chosen: where, and with which key."""

    model_config = ConfigDict(extra="forbid")

    #: `custom` when absent: a client that sends only an address means exactly that.
    provider: LlmProviderKind = LlmProviderKind.CUSTOM
    #: Read for `custom` only; a listed provider's address comes from the catalogue.
    base_url: str = Field(default="", max_length=300)
    #: Empty means the stored key. The key is never handed outward, and demanding
    #: it in order to change the model would be demanding the impossible.
    api_key: str = Field(default="", max_length=500)


class CredentialIn(ConnectionIn):
    model: str = Field(min_length=1, max_length=100)


class CredentialOut(BaseModel):
    provider: str
    base_url: str
    model: str
    #: A flag only. The key itself is not here and cannot be.
    configured: bool


@router.get("/credential", response_model=CredentialOut)
def read_credential(
    membership: Membership = Depends(_admin), db: DbSession = Depends(get_db)
):
    row = credential(db, db.get(Organization, membership.org_id))
    if row is None:
        return CredentialOut(provider="", base_url="", model="", configured=False)
    return CredentialOut(
        provider=row.provider, base_url=row.base_url, model=row.model, configured=True
    )


@router.put("/credential", response_model=CredentialOut)
def write_credential(
    payload: CredentialIn,
    membership: Membership = Depends(_admin),
    db: DbSession = Depends(get_db),
):
    org = db.get(Organization, membership.org_id)
    try:
        row = save_credential(
            db,
            org,
            provider=payload.provider,
            base_url=payload.base_url,
            model=payload.model.strip(),
            api_key=payload.api_key.strip(),
        )
    except LlmError as error:
        # An unsafe address (not https, a private network) is a form refusal
        # with a code, not a 500 and not a silent save of a hole.
        raise HTTPException(status_code=422, detail=error.code)
    except KeyRequired:
        raise HTTPException(status_code=422, detail="api_key_required")
    return CredentialOut(
        provider=row.provider, base_url=row.base_url, model=row.model, configured=True
    )


class ModelOut(BaseModel):
    id: str
    name: str


@router.post("/models", response_model=list[ModelOut])
def read_models(
    payload: ConnectionIn,
    membership: Membership = Depends(_admin),
    db: DbSession = Depends(get_db),
):
    """The models the typed (or stored) key can reach at the chosen provider.

    A POST although it reads: the key rides in the body, and a key in a query
    string is a key in every access log on the way.
    """
    settings = get_settings()
    org = db.get(Organization, membership.org_id)
    # Each call is an outbound request made on the server's behalf to an address
    # the form names; the same per-organization rate as the model calls, on a
    # counter of its own so that looking at a list does not eat the interview's.
    if not throttle.hit(
        db,
        f"ai-models:org:{org.id}",
        limit=settings.ai_requests_per_minute,
        window_seconds=60,
    ):
        raise HTTPException(status_code=429, detail="ai_rate_limited")
    db.commit()
    try:
        return available_models(
            db,
            org,
            provider=payload.provider,
            base_url=payload.base_url,
            api_key=payload.api_key.strip(),
        )
    except KeyRequired:
        raise HTTPException(status_code=422, detail="api_key_required")
    except LlmError as error:
        if error.code.startswith("llm_url_"):
            raise HTTPException(status_code=422, detail=error.code)
        raise _refuse(error)


#: What the check asks the model for. The smallest schema there is: the question
#: is not what the model answers but whether it answers in a schema at all.
_CHECK_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}


class CheckOut(BaseModel):
    ok: bool


@router.post("/credential/check", response_model=CheckOut)
def check_credential(
    membership: Membership = Depends(_admin), db: DbSession = Depends(get_db)
):
    """One real request to the saved connection — the same kind the interview makes.

    Listing models proves the key; it does not prove that this model answers in
    a schema, and that is what every AI step here stands on. A model that
    cannot is better found now, in settings, than in the middle of an interview.
    The request goes through the same gates as any other and is counted against
    the same budget: it is a model call like any other.
    """
    provider = _provider(db, db.get(Organization, membership.org_id))
    try:
        answer, _ = provider.generate(
            [{"role": "user", "content": 'Reply with the JSON object {"ok": true}.'}],
            _CHECK_SCHEMA,
        )
    except LlmError as error:
        raise _refuse(error)
    if not isinstance(answer, dict) or not isinstance(answer.get("ok"), bool):
        raise HTTPException(status_code=502, detail="llm_schema_mismatch")
    return CheckOut(ok=True)


# --- the session -------------------------------------------------------------


def _session(db: DbSession, org: Organization, session_id: uuid.UUID) -> AiSession:
    session = db.get(AiSession, session_id)
    if session is None or session.org_id != org.id:
        raise HTTPException(status_code=404, detail="ai_session_not_found")
    return session


def _provider(db: DbSession, org: Organization) -> LlmProvider:
    """The organization's provider behind two gates: rate and daily budget.

    The gates stand here because this is where all paths to the model converge —
    the interview, the summary, the draft, splitting a task. A separate check in
    every route is a route where someone will forget it one day.

    The rate is counted in the database by the same mechanism as sign-in and
    registration: a limit that a restart resets is no limit. Consumption is
    recorded by MeteredProvider — after the model's answer, because before the
    answer it is unknown.
    """
    settings = get_settings()
    if not throttle.hit(
        db,
        f"ai:org:{org.id}",
        limit=settings.ai_requests_per_minute,
        window_seconds=60,
    ):
        raise HTTPException(status_code=429, detail="ai_rate_limited")
    # Committed at once, as at sign-in: a model call that ends in a refusal
    # raises, get_db rolls the request back, and the attempt would vanish with it
    # — the limit would count successes only. Nothing else is in the transaction
    # yet: every route asks for the provider before it writes anything.
    db.commit()
    if not usage.budget_left(db, org):
        raise HTTPException(status_code=429, detail="ai_budget_exhausted")
    try:
        return usage.MeteredProvider(provider_for(db, org), db, org)
    except LlmError as error:
        raise _refuse(error)


def _out(session: AiSession) -> dict:
    gaps = intake.draft_coverage(session)
    return {
        "id": str(session.id),
        "status": session.status,
        "locale": session.locale,
        # The length, not the text: the specification is tens of kilobytes, and
        # it would ride in every response of the session for the sake of a
        # screen that only needs to know one was given.
        "spec_chars": len(session.spec),
        "transcript": session.transcript,
        "summary": session.summary,
        "draft": session.draft,
        # Which summary points the draft lost and which tasks have no origin.
        # `None` until there is a draft to judge.
        "coverage": gaps.as_json() if gaps is not None else None,
        "tokens_used": session.tokens_used,
        "project_id": str(session.project_id) if session.project_id else None,
        "applied_batch_id": (
            str(session.applied_batch_id) if session.applied_batch_id else None
        ),
    }


class StartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The interview's language is fixed on the session: otherwise someone who
    #: switched the interface mid-conversation would get a draft in two
    #: languages at once.
    locale: str | None = None
    #: The text of a specification to start from — pasted, or extracted from a
    #: file by the upload route and shown to the person first. Its length is
    #: checked in the intake, against the settings: a fixed bound here would be
    #: a second ceiling that disagrees with them.
    spec: str = ""


class LimitsOut(BaseModel):
    spec_max_bytes: int
    #: None when the installation sets no ceiling on the text — the default.
    spec_max_chars: int | None


@router.get("/limits", response_model=LimitsOut)
def read_limits(membership: Membership = Depends(_creator)):
    """The ceilings of a specification — so that the screen refuses a file before sending it."""
    settings = get_settings()
    return LimitsOut(
        spec_max_bytes=settings.ai_max_spec_bytes, spec_max_chars=max_chars()
    )


class SpecTextOut(BaseModel):
    text: str
    chars: int


@router.post(UPLOAD_PATH.removeprefix(router.prefix), response_model=SpecTextOut)
def extract_spec(
    filename: str = Query(min_length=1, max_length=255),
    data: bytes = Body(media_type="application/octet-stream"),
    # The same gate as starting a session: reading a specification is the first
    # step of creating a project, and whoever cannot create one has no use for it.
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    """A specification file turned into text. The model is not called and nothing is stored.

    The text goes back to the screen rather than straight into a session:
    extraction is lossy, and the person has to see what the model will be given.

    The body is the file itself rather than a multipart form: one file needs no
    form, and a form would need a parser the application does not otherwise have.
    """
    settings = get_settings()
    # The middleware's ceiling trusts Content-Length; this one counts what arrived.
    if len(data) > settings.ai_max_spec_bytes:
        raise HTTPException(status_code=413, detail="body_too_large")
    # Parsing a PDF costs CPU, and the route is open to every editor: the same
    # per-organization rate as the model calls, on a counter of its own so that
    # uploads do not eat the interview's allowance.
    if not throttle.hit(
        db,
        f"ai-spec:org:{membership.org_id}",
        limit=settings.ai_requests_per_minute,
        window_seconds=60,
    ):
        raise HTTPException(status_code=429, detail="ai_rate_limited")
    # Committed at once, for the reason given in _provider: a file that is refused
    # raises, the request is rolled back, and the limit would count only the
    # uploads that parsed — that is, not the ones it exists to bound.
    db.commit()
    try:
        text = extract(filename, data)
    except SpecError as error:
        raise HTTPException(status_code=422, detail=error.code)
    return SpecTextOut(text=text, chars=len(text))


@router.post("/sessions", status_code=201)
def start_session(
    payload: StartIn, user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    org = db.get(Organization, membership.org_id)
    provider = _provider(db, org)
    try:
        session = intake.start(
            db,
            org=org,
            user=user,
            locale=payload.locale or user.locale,
            provider=provider,
            spec=payload.spec,
        )
    except intake.IntakeError as error:
        # A specification over the ceiling: a refusal of the form, before the
        # model is called and before a session exists.
        raise HTTPException(status_code=422, detail=error.code)
    except LlmError as error:
        raise _refuse(error)
    return _out(session)


@router.get("/sessions/{session_id}")
def read_session(
    session_id: uuid.UUID, user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    org = db.get(Organization, membership.org_id)
    return _out(_session(db, org, session_id))


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000)


@router.post("/sessions/{session_id}/answers")
def answer_question(
    session_id: uuid.UUID,
    payload: AnswerIn,
    user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    org = db.get(Organization, membership.org_id)
    session = _session(db, org, session_id)
    try:
        intake.answer(db, session, payload.text, _provider(db, org))
    except intake.IntakeError as error:
        raise HTTPException(status_code=409, detail=error.code)
    except LlmError as error:
        raise _refuse(error)
    return _out(session)


@router.post("/sessions/{session_id}/summary")
def build_summary(
    session_id: uuid.UUID, user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    """Gate 1: "here is what I understood about the project"."""
    org = db.get(Organization, membership.org_id)
    session = _session(db, org, session_id)
    try:
        intake.make_summary(db, session, _provider(db, org))
    except LlmError as error:
        raise _refuse(error)
    return _out(session)


class SummaryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theses: list[str]


@router.put("/sessions/{session_id}/summary")
def edit_summary(
    session_id: uuid.UUID,
    payload: SummaryIn,
    user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    org = db.get(Organization, membership.org_id)
    session = _session(db, org, session_id)
    try:
        intake.edit_summary(db, session, payload.theses)
    except intake.IntakeError as error:
        raise HTTPException(status_code=409, detail=error.code)
    return _out(session)


@router.post("/sessions/{session_id}/draft")
def build_draft(
    session_id: uuid.UUID, user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    """Gate 2, the main one: the draft. Nothing has been written into the project."""
    org = db.get(Organization, membership.org_id)
    session = _session(db, org, session_id)
    try:
        intake.make_draft(db, session, _provider(db, org))
    except intake.IntakeError as error:
        raise HTTPException(status_code=409, detail=error.code)
    except LlmError as error:
        # The session stays on the previous step: the conversation and
        # everything established are still there, and the same request can be
        # repeated.
        raise _refuse(error)
    return _out(session)


class DraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft: dict


@router.put("/sessions/{session_id}/draft")
def edit_draft(
    session_id: uuid.UUID,
    payload: DraftIn,
    user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    org = db.get(Organization, membership.org_id)
    session = _session(db, org, session_id)
    try:
        intake.edit_draft(db, session, payload.draft)
    except intake.IntakeError as error:
        raise HTTPException(status_code=409, detail=error.code)
    except LlmError as error:
        # A person's edit is validated by the schema just like the model's
        # answer: otherwise a draft spoiled by hand would make it to being applied.
        raise HTTPException(status_code=422, detail=error.code)
    return _out(session)


class ApplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


@router.post("/sessions/{session_id}/apply", status_code=201)
def apply_session(
    session_id: uuid.UUID,
    payload: ApplyIn,
    user: User = Depends(current_user),
    membership: Membership = Depends(_creator),
    db: DbSession = Depends(get_db),
):
    """Step 4: applying as a batch of mutations with a shared batch_id."""
    org = db.get(Organization, membership.org_id)
    session = _session(db, org, session_id)
    try:
        project, batch_id = intake.apply_draft(db, session, name=payload.name, actor=user)
    except intake.IntakeError as error:
        raise HTTPException(status_code=409, detail=error.code)
    except LlmError as error:
        raise HTTPException(status_code=422, detail=error.code)
    return {"project_id": str(project.id), "batch_id": str(batch_id), "session": _out(session)}


# --- a single, targeted action -----------------------------------------------


def _own_task(
    db: DbSession, membership: Membership, user: User, task_id: uuid.UUID
) -> tuple[Project, Task]:
    """A task this person may edit — or a 404, as for any project they cannot see.

    The organization alone is not the boundary: a membership narrowed to
    particular projects edits only those it was granted, and a task of any other
    project must look to it exactly like a task that does not exist.
    """
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task_not_found")
    project = db.get(Project, task.project_id)
    if project is None or project.org_id != membership.org_id:
        raise HTTPException(status_code=404, detail="task_not_found")
    if not can(
        parse_role(membership.role),
        Action.PROJECT_WRITE,
        project_granted=project_granted(db, project.id, user.id),
        scoped=membership.project_scoped,
    ):
        raise HTTPException(status_code=404, detail="task_not_found")
    return project, task


@router.post("/tasks/{task_id}/split")
def propose_split(
    task_id: uuid.UUID, user: User = Depends(current_user),
    membership: Membership = Depends(_writer),
    db: DbSession = Depends(get_db),
):
    """A suggestion to split a task. Writes nothing: it is applied by a button."""
    org = db.get(Organization, membership.org_id)
    _, task = _own_task(db, membership, user, task_id)
    try:
        parts = intake.propose_split(db, task, _provider(db, org), locale=user.locale)
    except LlmError as error:
        raise _refuse(error)
    return {"task_id": str(task.id), "parts": parts}


class SplitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parts: list[dict]


@router.post("/tasks/{task_id}/split/apply", status_code=201)
def apply_split(
    task_id: uuid.UUID,
    payload: SplitIn,
    user: User = Depends(current_user),
    membership: Membership = Depends(_writer),
    db: DbSession = Depends(get_db),
):
    org = db.get(Organization, membership.org_id)
    project, task = _own_task(db, membership, user, task_id)
    try:
        batch_id = intake.apply_split(db, project, task, payload.parts, actor=user)
    except LlmError as error:
        raise HTTPException(status_code=422, detail=error.code)
    return {"batch_id": str(batch_id)}
