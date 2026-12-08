"""An organization's LLM connection: storing it and turning it into a provider."""

from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from app.ai.catalog import CATALOG, list_models, resolve_base_url
from app.ai.provider import HttpProvider, LlmError, LlmProvider
from app.config import get_settings
from app.crypto import DecryptionError, decrypt, encrypt
from app.models import LlmProviderKind, Organization, OrgLlmCredential


class KeyRequired(Exception):
    """There is no key to use: none is stored, or the stored one is for another address."""


def credential(db: DbSession, org: Organization) -> OrgLlmCredential | None:
    return db.scalar(select(OrgLlmCredential).where(OrgLlmCredential.org_id == org.id))


def _stored_key_for(row: OrgLlmCredential | None, base_url: str) -> str | None:
    """The stored key, if it was entered for this very address.

    A key belongs to the address it was typed for. Were it kept across a change
    of address, any owner could point the connection at a server of their own
    and read there, in the Authorization header, the key another owner entered —
    the one thing this module promises never to hand out.
    """
    if row is None or row.base_url != base_url:
        return None
    return row.encrypted_key


def save_credential(
    db: DbSession,
    org: Organization,
    *,
    provider: LlmProviderKind,
    base_url: str,
    model: str,
    api_key: str | None,
) -> OrgLlmCredential:
    """Saves the connection. An empty key means "keep the previous one".

    Otherwise changing the model would require entering the key again — and
    there is nowhere to get it from: it is never handed outward. Keeping holds
    only while the address stays the same (see `_stored_key_for`).
    """
    base_url = resolve_base_url(provider, base_url)
    # The address is validated on save so that an administrator learns about a
    # refusal right away, in the form, rather than on the first request to the
    # model. The check on every request stays regardless (see provider): DNS
    # could have changed since.
    from app.ai.netguard import ensure_public_https

    ensure_public_https(base_url)

    existing = credential(db, org)
    encrypted = encrypt(api_key) if api_key else _stored_key_for(existing, base_url)
    if encrypted is None:
        raise KeyRequired
    if existing is None:
        existing = OrgLlmCredential(org_id=org.id, encrypted_key=encrypted)
        db.add(existing)

    existing.provider = provider.value
    existing.base_url = base_url
    existing.model = model
    existing.encrypted_key = encrypted
    db.flush()
    return existing


def _decrypted(encrypted: str) -> str:
    try:
        return decrypt(encrypted)
    except DecryptionError as error:
        # APP_SECRET was changed without re-encrypting the keys. A separate
        # code: this is fixed not by entering the key again but by restoring the
        # previous secret — or by deliberately entering a new key.
        raise LlmError("llm_key_unreadable", str(error)) from error


def available_models(
    db: DbSession,
    org: Organization,
    *,
    provider: LlmProviderKind,
    base_url: str,
    api_key: str | None,
) -> list[dict]:
    """The models of a provider, asked with the typed key or — for the saved address — the stored one.

    Asked before anything is saved: a person picks a provider, types a key and
    chooses a model out of what that key can actually reach.
    """
    base_url = resolve_base_url(provider, base_url)
    if not api_key:
        encrypted = _stored_key_for(credential(db, org), base_url)
        if encrypted is None:
            raise KeyRequired
        api_key = _decrypted(encrypted)
    return list_models(provider, base_url, api_key)


def provider_for(db: DbSession, org: Organization) -> LlmProvider:
    """The organization's provider.

    No key means the AI buttons are inactive with a link into settings, and the
    refusal here carries its own code: this is not a breakage but an
    unconfigured installation.
    """
    row = credential(db, org)
    if row is None:
        raise LlmError("llm_not_configured", "подключение LLM не настроено")
    return HttpProvider(
        base_url=row.base_url,
        model=row.model,
        api_key=_decrypted(row.encrypted_key),
        timeout=get_settings().ai_request_timeout,
        extra_body=CATALOG[LlmProviderKind(row.provider)].extra_body,
    )
