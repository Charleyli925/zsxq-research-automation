"""Durable, ordered delivery of direct Lark notifications.

The SQLite outbox is the authority.  This module intentionally does not keep
another mutable queue or infer business completion from a legacy JSONL file:
publication can be successful while the bot delivery is waiting to retry.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .lark import LarkCommandError
from .model import NotificationClaim, NotificationRecord, PublicationRecord
from .notification_digest import ERROR_EVENTS, prepare_notification_digests
from .retry import retry_delay
from .state import PipelineState


DOCUMENT_EVENT = "document_ready"
TERMINAL_EVENTS = frozenset({"run_complete", "run_partial", "run_failed"})
DOWNLOAD_COMPLETE_EVENT = "download_complete"
DOWNLOAD_BLOCKED_EVENT = "download_blocked"
SUMMARY_STARTED_EVENT = "summary_started"
SUMMARY_PROGRESS_EVENT = "summary_progress"
BATCH_COMPLETE_EVENT = "batch_complete"
PIPELINE_STATUS_EVENTS = frozenset(
    {
        DOWNLOAD_COMPLETE_EVENT,
        DOWNLOAD_BLOCKED_EVENT,
        SUMMARY_STARTED_EVENT,
        SUMMARY_PROGRESS_EVENT,
        BATCH_COMPLETE_EVENT,
        "batch_partial",
        "incident_open", "incident_brief", "incident_reminder", "incident_resolved", "incident_recovered",
    }
)
_ACTIVE_NOTIFICATION_STATES = frozenset({"queued", "pending", "retry_wait", "running", "digest_pending"})


class NotificationError(RuntimeError):
    """A payload cannot safely be delivered through the notification outbox."""


class LarkNotificationClient(Protocol):
    """The small bot-only surface consumed by the durable drainer."""

    def notify_once(self, chat_id: str, markdown: str, *, idempotency_key: str, compact_document: bool = False) -> Any: ...


@dataclass(frozen=True, slots=True)
class NotificationDelivery:
    """One local outcome; remote message IDs deliberately stay diagnostic-only."""

    idempotency_key: str
    event: str
    status: str
    deferred: bool = False
    error: str = ""


def notification_idempotency_key(event: str, identity: str) -> str:
    """Return a deterministic Lark-safe idempotency key no longer than 50 bytes.

    The stable digest avoids exposing an arbitrary source filename or document
    URL as a remote idempotency key while making distinct publication/run
    identities non-colliding for practical purposes.
    """

    normalized_event = "".join(character for character in str(event).lower() if character.isalnum() or character in "_-" )
    normalized_event = normalized_event[:12] or "event"
    digest = hashlib.sha256(f"{event}\0{identity}".encode("utf-8")).hexdigest()[:32]
    return f"zsxq-{normalized_event}-{digest}"


def _payload(*, chat_id: str, markdown: str, scope_key: str, terminal: bool) -> dict[str, str | bool]:
    chat = str(chat_id).strip()
    body = str(markdown).strip()
    scope = str(scope_key).strip()
    if not chat:
        raise NotificationError("notification chat_id is required")
    if not body:
        raise NotificationError("notification Markdown is required")
    if not scope:
        raise NotificationError("notification scope_key is required")
    return {"chat_id": chat, "markdown": body, "scope_key": scope, "terminal": bool(terminal)}


def enqueue_document_notification(
    state: PipelineState,
    publication: PublicationRecord,
    *,
    chat_id: str,
    markdown: str,
    scope_key: str,
) -> NotificationRecord:
    """Queue one document notice after (and only after) publication success."""

    if publication.state.value != "success":
        raise NotificationError("document notifications require a successful publication")
    identity = f"publication:{publication.id}:{publication.remote_reference or ''}"
    return state.enqueue_notification(
        notification_idempotency_key(DOCUMENT_EVENT, identity),
        event=DOCUMENT_EVENT,
        payload=_payload(chat_id=chat_id, markdown=markdown, scope_key=scope_key, terminal=False),
        publication_id=publication.id,
    )


def enqueue_pipeline_status_notification(
    state: PipelineState,
    *,
    event: str,
    identity: str,
    chat_id: str,
    markdown: str,
    scope_key: str,
    terminal: bool = False,
    requires_action: bool | None = None,
    reason_code: str = "",
    task_ids: list[int] | None = None,
) -> NotificationRecord:
    """Queue one low-frequency pipeline status with a durable cohort identity.

    Status notifications are deliberately independent from a process run ID.
    A source window can span multiple bounded worker invocations, so its start,
    milestones, and completion must deduplicate across every invocation while
    remaining recoverable through the shared outbox.
    """

    event_name = str(event).strip()
    if event_name not in PIPELINE_STATUS_EVENTS:
        raise NotificationError(f"unsupported pipeline status event: {event_name}")
    normalized_identity = str(identity).strip()
    if not normalized_identity:
        raise NotificationError("pipeline status identity is required")
    payload = _payload(chat_id=chat_id, markdown=markdown, scope_key=scope_key, terminal=terminal)
    if task_ids:
        payload["task_ids"] = task_ids
    if requires_action is not None:
        payload["requires_action"] = requires_action
    if reason_code:
        payload["reason_code"] = reason_code
    return state.enqueue_notification(
        notification_idempotency_key(event_name, normalized_identity),
        event=event_name,
        payload=payload,
    )


def enqueue_terminal_notification(
    state: PipelineState,
    *,
    event: str,
    chat_id: str,
    markdown: str,
    scope_key: str,
    preserve_errors: bool = False,
) -> NotificationRecord:
    """Queue a run-level terminal message behind all document notices in scope."""

    event_name = str(event).strip()
    if event_name not in TERMINAL_EVENTS:
        raise NotificationError(f"unsupported terminal notification event: {event_name}")
    key = notification_idempotency_key(event_name, scope_key)
    # A newer run conclusion replaces any undelivered older terminal state.
    # Document notices are deliberately excluded: each successfully published
    # document remains useful even when a later batch conclusion supersedes.
    state.supersede_pending_notifications(
        events=("run_complete",) if preserve_errors else TERMINAL_EVENTS, superseded_by=key,
    )
    return state.enqueue_notification(
        key,
        event=event_name,
        payload=_payload(chat_id=chat_id, markdown=markdown, scope_key=scope_key, terminal=True),
    )


def document_entry_total(state: PipelineState, publication: PublicationRecord) -> int | None:
    """Count all successful writes through this publication, including appends.

    Unknown/user-managed document history cannot support an exact total.
    """
    records = [record for record in state.list_publications(
        target=publication.target, states=("success",),
    ) if record.remote_reference == publication.remote_reference and record.id <= publication.id]
    if not any(record.details.get("created_document") is True for record in records):
        return None
    counts = [record.details.get("entry_count") for record in records]
    if any(type(count) is not int or count < 1 for count in counts):
        return None
    return sum(counts)


def render_document_notice(
    publication: PublicationRecord, *, title: str, count: int,
    filenames: Sequence[str] = (), total: int | None = None,
) -> str:
    """Describe this increment rather than repeat the document's first report."""
    reference = str(publication.remote_reference or "").strip()
    if not reference:
        raise NotificationError("successful publication has no remote reference")
    created = publication.details.get("created_document") is True
    action = "新建文档" if created else "已追加到原文档"
    lines = ["## 知识星球研报更新", "", f"{action}｜本次新增 {int(count)} 篇"]
    if total is not None:
        lines[-1] += f"｜文档累计 {total} 篇"
    lines.extend(("", "本次新增研报："))
    for index, filename in enumerate(filenames, 1):
        name = " ".join(str(filename).split())
        if name.lower().endswith(".pdf"):
            name = name[:-4]
        lines.append(f"{index}. {name}")
    if not filenames:
        lines.append(" ".join(str(title).split()) or "研报总结")
    lines.extend(("", f"[打开文档]({reference})"))
    return "\n".join(lines)


def _source_label(source: str) -> str:
    normalized = str(source).strip()
    lowered = normalized.casefold()
    if "cicc" in lowered or "domestic" in lowered or "中金" in normalized:
        return "中金研报"
    if "foreign" in lowered or "海外" in normalized or "外资" in normalized:
        return "海外研报"
    return normalized or "知识星球研报"


def render_download_complete_notice(*, source: str, count: int) -> str:
    """Render one exact, non-empty download result."""

    total = int(count)
    if total < 1:
        raise NotificationError("download completion requires at least one PDF")
    return (
        "## 知识星球研报｜下载完成\n\n"
        f"{_source_label(source)}：本轮新增 **{total}** 份 PDF，已进入待总结队列。"
    )


def render_download_blocked_notice(*, source: str, reason_code: str) -> str:
    """Render one deduplicated alert while a source window stays retryable."""

    normalized = "".join(
        character if character.isalnum() or character in "_-" else "_"
        for character in str(reason_code).strip()
    )[:80]
    if not normalized:
        raise NotificationError("download blocked notice requires a reason code")
    if normalized == "need_reauth":
        action = "需要恢复专用浏览器登录态；该窗口不会被跳过。"
    elif normalized in {
        "blocked_browser_missing",
        "blocked_browser_configuration_invalid",
    }:
        action = "需要检查专用浏览器运行配置；该窗口不会被跳过。"
    else:
        action = "窗口与已保存进度已保留；待重试条件满足后继续处理。"
    return (
        "## ⚠️ 知识星球研报｜下载暂时受阻\n\n"
        f"{_source_label(source)}：本轮尚未完成。{action}\n\n"
        f"诊断码：`{normalized}`"
    )


def render_summary_started_notice(*, source: str, total: int) -> str:
    """Render the single start notice for one durable source window."""

    count = int(total)
    if count < 1:
        raise NotificationError("summary start requires at least one PDF")
    return (
        "## 知识星球研报｜开始总结\n\n"
        f"{_source_label(source)}：本批共 **{count}** 份 PDF。后续仅在关键进度和完成时更新。"
    )


def render_summary_progress_notice(
    *,
    source: str,
    total: int,
    summarized: int,
    published: int,
    milestone: int,
) -> str:
    """Render one of the bounded 25/50/75 percent progress milestones."""

    count = int(total)
    summary_count = int(summarized)
    publish_count = int(published)
    percentage = int(milestone)
    if count < 1 or not (0 <= summary_count <= count) or not (0 <= publish_count <= count):
        raise NotificationError("pipeline progress counts are inconsistent")
    if percentage not in {25, 50, 75}:
        raise NotificationError("pipeline progress milestone must be 25, 50, or 75")
    return (
        f"## 知识星球研报｜进度 {percentage}%\n\n"
        f"{_source_label(source)}｜总结 **{summary_count}/{count}**｜发布 **{publish_count}/{count}**"
    )


def render_batch_complete_notice(*, source: str, total: int, summarized: int, published: int) -> str:
    """Render the one terminal success notice for a durable source window."""

    count = int(total)
    summary_count = int(summarized)
    publish_count = int(published)
    if count < 1 or summary_count != count or publish_count != count:
        raise NotificationError("batch completion requires every PDF to be summarized and published")
    return (
        "## ✅ 知识星球研报｜本批完成\n\n"
        f"{_source_label(source)}｜总结 **{summary_count}/{count}**｜发布 **{publish_count}/{count}**"
    )


def export_notification_audit(state: PipelineState, path: str | Path) -> None:
    """Write a compatibility-only JSONL projection; it is never read for truth."""

    destination = Path(path).expanduser().resolve(strict=False)
    destination.parent.mkdir(parents=True, exist_ok=True)
    rows = state.list_notifications()
    rendered = "".join(
        json.dumps(
            {
                "idempotency_key": row.idempotency_key,
                "event": row.event,
                "status": row.status,
                "publication_id": row.publication_id,
                "attempt_count": row.attempt_count,
                "payload": dict(row.payload),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n"
        for row in rows
    )
    temporary = destination.with_name(f".{destination.name}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(destination)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _payload_text(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise NotificationError(f"notification payload.{name} is required")
    return value.strip()


def _is_terminal(claim: NotificationClaim) -> bool:
    return claim.event in TERMINAL_EVENTS or bool(claim.payload.get("terminal", False))


def _has_pending_document(state: PipelineState, claim: NotificationClaim) -> bool:
    """Keep every terminal status behind any still-actionable document link."""

    for record in state.list_notifications(statuses=_ACTIVE_NOTIFICATION_STATES):
        if record.id == claim.id or record.event != DOCUMENT_EVENT:
            continue
        return True
    return False


def is_auth_error(exc: Exception) -> bool:
    """Recognize explicit auth failures for publication and notification."""

    if is_login_error(exc):
        return True
    # A failed request to an OAuth/token endpoint can still be a transport
    # failure. Prefer the CLI's structured category to words in its URL.
    if isinstance(exc, LarkCommandError):
        try:
            payload = json.loads(exc.diagnostic)
        except (TypeError, ValueError):
            payload = None
        error = payload.get("error") if isinstance(payload, Mapping) else None
        if isinstance(error, Mapping):
            kind = str(error.get("type", "")).lower()
            if kind in {"network", "transport", "timeout"}:
                return False
            if kind in {"auth", "authentication", "authorization", "permission", "permission_denied", "insufficient_scope"}:
                return True
    text = str(exc).lower()
    if re.search(r"\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?)\s*[:=]?\s*(?:401|403)\b", text):
        return True
    return any(marker in text for marker in (
        "unauthorized", "forbidden", "authentication failed", "authentication error",
        "authentication_error", "authorization required", "requires authentication",
        "auth required", "auth error", "login required", "not logged in",
        "please log in", "please login", "please sign in", "invalid_api_key", "invalid api key",
        "invalid access token", "invalid token", "expired access token", "token expired",
        "token has expired", "token is expired", "refresh token expired",
        "token refresh failed", "failed to refresh", "refresh_token_reused",
        "user identity is missing", "permission denied", "permission_denied",
        "insufficient permission", "access denied", "missing scope", "missing_scope", "missing required scope",
        "insufficient_scope", "keychain access denied", "keychain get failed", "keychain not initialized",
    ))


def is_login_error(error: Exception | str) -> bool:
    """Identify credentials a user can repair, excluding permission failures.

    A valid login does not grant missing scopes or resource permissions. Only
    explicit credential/login failures receive an automatic cooldown retry.
    """
    rendered = str(error)
    diagnostic = error.diagnostic if isinstance(error, LarkCommandError) else ""
    if not diagnostic:
        prefix, separator, remainder = rendered.partition("{")
        if separator and prefix.lstrip().startswith("lark-cli ") and " failed with status " in prefix:
            # Stage recovery persists str(exc), not the exception object. Keep
            # the CLI's structured category authoritative after that boundary.
            diagnostic = "{" + remainder
    payload = None
    start = diagnostic.find("{")
    if start >= 0:
        try:
            payload, _end = json.JSONDecoder().raw_decode(diagnostic[start:])
        except (TypeError, ValueError):
            pass
    details = payload.get("error") if isinstance(payload, Mapping) else None
    kind = str(details.get("type", "")).lower() if isinstance(details, Mapping) else ""
    if kind in {
        "network", "transport", "timeout", "permission", "permission_denied", "insufficient_scope",
    }:
        return False
    text = rendered.lower()
    if re.search(r"\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?)\s*[:=]?\s*403\b", text):
        return False
    if any(marker in text for marker in (
        "forbidden", "permission denied", "permission_denied", "insufficient permission",
        "access denied", "missing scope", "missing_scope", "missing required scope", "insufficient_scope",
    )):
        return False
    if kind in {"auth", "authentication", "authentication_error", "login"}:
        return True
    if re.search(r"\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?)\s*[:=]?\s*401\b", text):
        return True
    return any(marker in text for marker in (
        "unauthorized", "authentication failed", "authentication error", "authentication_error",
        "authentication required", "authorization required", "requires authentication", "auth required", "credentials missing",
        "login required", "not logged in", "please log in", "please login", "please sign in",
        "session expired", "session has expired", "reauthentication required",
        "user identity is missing", "invalid_api_key", "invalid api key",
        "invalid access token", "invalid_access_token", "invalid refresh token", "invalid token",
        "expired access token", "expired refresh token", "access_token_expired", "refresh_token_expired",
        "token expired", "token has expired", "token is expired", "refresh token expired",
        "token refresh failed", "failed to refresh", "refresh_token_reused",
    ))


class NotificationDrainer:
    """Claim and send the durable outbox without coupling it to publication."""

    def __init__(
        self,
        state: PipelineState,
        notifier: LarkNotificationClient,
        *,
        retry_delay: timedelta = timedelta(minutes=5),
        lease_seconds: int = 120,
        clock: Callable[[], datetime] = _now,
        digest_times: tuple[str, ...] = (),
        digest_timezone: str = "Asia/Shanghai",
    ) -> None:
        if retry_delay.total_seconds() <= 0:
            raise ValueError("retry_delay must be positive")
        if int(lease_seconds) <= 0:
            raise ValueError("lease_seconds must be positive")
        self.state = state
        self.notifier = notifier
        self.retry_delay = retry_delay
        self.lease_seconds = int(lease_seconds)
        self.clock = clock
        self.digest_times = digest_times
        self.digest_timezone = digest_timezone

    def drain(self, *, max_items: int = 100) -> tuple[NotificationDelivery, ...]:
        """Deliver due rows in order; a failure never rolls back publication."""

        if int(max_items) < 1:
            raise ValueError("max_items must be positive")
        from .incidents import recheck_unsent_incidents

        delivered: list[NotificationDelivery] = []
        for _ in range(int(max_items)):
            now = self.clock()
            with self.state._write_transaction():
                recheck_unsent_incidents(self.state, now, self.digest_timezone)
                prepare_notification_digests(self.state, self.digest_times, self.digest_timezone, now)
                claim = self.state.claim_due_notification(
                    lease_seconds=self.lease_seconds, now=now, prioritize_errors=bool(self.digest_times),
                )
            if claim is None:
                break
            urgent_error = self.digest_times and claim.event in ERROR_EVENTS
            if not urgent_error and _is_terminal(claim) and _has_pending_document(self.state, claim):
                self.state.fail_notification(
                    claim,
                    retry_at=now + self.retry_delay,
                    error_code="document_before_terminal",
                    error_detail="a document notification in this run is not delivered yet",
                    now=now,
                )
                delivered.append(
                    NotificationDelivery(claim.idempotency_key, claim.event, "retry_wait", deferred=True)
                )
                # A second immediate claim can only make ordering worse.
                break
            try:
                self.notifier.notify_once(
                    _payload_text(claim.payload, "chat_id"),
                    _payload_text(claim.payload, "markdown"),
                    idempotency_key=claim.idempotency_key,
                    **({"compact_document": True} if claim.event == DOCUMENT_EVENT else {}),
                )
            except Exception as exc:
                error = str(exc).strip() or type(exc).__name__
                if is_login_error(exc):
                    record = self.state.fail_notification(
                        claim,
                        retry_at=now + retry_delay(claim.attempt_count),
                        error_code="notification_login_required",
                        error_detail=error,
                        now=now,
                    )
                elif is_auth_error(exc):
                    record = self.state.fail_notification(
                        claim,
                        error_code="notification_auth",
                        error_detail=error,
                        now=now,
                    )
                else:
                    record = self.state.fail_notification(
                        claim,
                        retry_at=now + self.retry_delay,
                        error_code="notification_send_failed",
                        error_detail=error,
                        now=now,
                    )
                delivered.append(NotificationDelivery(claim.idempotency_key, claim.event, record.status, error=error))
                # Preserve FIFO/document-before-terminal across a transient outage.
                break
            record = self.state.complete_notification(claim, now=now)
            delivered.append(NotificationDelivery(claim.idempotency_key, claim.event, record.status))
        return tuple(delivered)


__all__ = [
    "BATCH_COMPLETE_EVENT",
    "DOCUMENT_EVENT",
    "DOWNLOAD_BLOCKED_EVENT",
    "DOWNLOAD_COMPLETE_EVENT",
    "PIPELINE_STATUS_EVENTS",
    "SUMMARY_PROGRESS_EVENT",
    "SUMMARY_STARTED_EVENT",
    "TERMINAL_EVENTS",
    "LarkNotificationClient",
    "NotificationDelivery",
    "NotificationDrainer",
    "NotificationError",
    "enqueue_document_notification",
    "enqueue_pipeline_status_notification",
    "enqueue_terminal_notification",
    "export_notification_audit",
    "notification_idempotency_key",
    "is_auth_error",
    "is_login_error",
    "render_batch_complete_notice",
    "render_download_blocked_notice",
    "render_download_complete_notice",
    "render_document_notice",
    "render_summary_progress_notice",
    "render_summary_started_notice",
]
