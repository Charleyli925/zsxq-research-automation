"""Source/phase incidents and completion backed by immutable batch membership."""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from ._time import from_iso
from .notification_digest import PHASE_LABELS
from .notify import (
    enqueue_pipeline_status_notification,
    render_batch_complete_notice,
    notification_idempotency_key,
    _source_label,
)
from .tasks import RESOURCES, SCAN_TIMEOUT_SECONDS, TRANSIENT_SCAN_CODES, TaskQueue, encoded

QUIET_CODES = {
    "",
    "scan_yield",
    "reconcile_yield",
    "resource_busy",
    "stage_deferred",
    "daily_yield",
    "daily_deferred",
}

# A single overdue retry is actionable as a delivery delay after ten minutes.
TOPICS_RETRY_GRACE_SECONDS = 10 * 60
ACTION_STATES = {"needs_action", "quarantined", "needs_reconciliation"}
LOGIN_CODES = {"need_reauth", "api_status_401", "api_error_401"}
REPORT_PHASES = {"prepare", "publish", "download"}
REASONS = {
    "model_catalog_invalid": "模型目录不可用，请修复配置后补跑摘要，无需重下 PDF",
    "codex_summary_failed": "摘要生成失败，请核对正文和模型返回后补跑",
    "no_usable_text": "已下载但未识别出正文，请核对原件",
    "staging_collision": "下载暂存文件冲突，请核对附件后恢复",
    "download_receipt_invalid": "下载结果校验失败，请核对文件格式",
    "lark_publish_failed": "飞书发布未确认，请先核对线上文档",
}


def _report_impact(rows, stamp, timezone):
    """Summarize current tasks without leaking CLI output, file paths or credentials."""
    local = datetime.fromtimestamp(stamp, ZoneInfo(timezone))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    blocked = Counter()
    today = retrying = running = 0
    for row in rows:
        code = row["error_code"]
        if row["state"] in ACTION_STATES or _needs_login(row):
            if code == "codex_summary_failed" and "routing model_catalog_json" in (row["error_detail"] or ""):
                code = "model_catalog_invalid"  # Pre-upgrade receipts.
            blocked[code] += 1
            today += (row["finished_at_epoch"] or row["updated_at_epoch"]) >= midnight
        elif row["state"] == "retry_wait":
            retrying += 1
        else:
            running += 1
    parts = []
    if blocked:
        parts.append(f"仍需处理 {blocked.total()} 项（今日新增 {today} 项）")
        for code, count in sorted(blocked.items(), key=lambda pair: (-pair[1], pair[0])):
            reason = "请在专用浏览器中登录知识星球" if code in LOGIN_CODES else REASONS.get(code, f"待核对（{code}）")
            parts.append(f"{count} 项{reason}")
    if retrying:
        parts.append(f"{retrying} 项自动重试中，无需操作")
    if running:
        parts.append(f"{running} 项已重新调度")
    return "。".join(parts) + "。"


def _needs_login(task):
    return task["kind"] in {"scan", "download"} and task["error_code"] in LOGIN_CODES


def _first_retry_deadline(row, topics_due):
    due = max(row["available_at_epoch"], topics_due) + TOPICS_RETRY_GRACE_SECONDS
    if row["state"] == "running":
        due = max(due, row["started_at_epoch"] + SCAN_TIMEOUT_SECONDS)
    return due


def _waiting_for_first_topics_retry(row, now, topics_due):
    return (
        row["kind"] == "scan"
        and row["error_code"] in TRANSIENT_SCAN_CODES
        and row["state"] in {"retry_wait", "running"}
        and row["failure_count"] == 1
        and now < _first_retry_deadline(row, topics_due)
    )


def _topics_retry_action(state, zone_name, task, now, topics_due):
    window_id = json.loads(task["payload_json"]).get("window_id")
    scan = state._connection.execute(
        """SELECT d.page_count,w.window_start_iso,w.window_end_iso FROM discovery_scans d
        JOIN source_windows w ON w.id=d.window_id WHERE d.window_id=?""",
        (window_id,),
    ).fetchone()
    zone = ZoneInfo(zone_name)
    progress = ""
    if scan:
        start = from_iso(scan["window_start_iso"]).astimezone(zone)
        end = from_iso(scan["window_end_iso"]).astimezone(zone)
        progress = (
            f"窗口 #{window_id}（{start:%Y-%m-%d %H:%M} 至 {end:%Y-%m-%d %H:%M}）"
            f"已保存 {scan['page_count']} 页，从第 {scan['page_count'] + 1} 页续读。"
        )
    earliest = max(task["available_at_epoch"], topics_due)
    if task["state"] == "running":
        timing = "正在重试"
    elif earliest <= now:
        timing = "已到重试时间，等待调度"
    else:
        due = datetime.fromtimestamp(earliest, zone)
        timing = f"最早重试时间为 {due:%m-%d %H:%M}（{zone_name}）"
    return f"{progress}{timing}"


def _scan_delay_message(state, zone_name, task, now, topics_due):
    return (
        "主题列表尚未读完，新增研报份数待确认。系统会自动重试，无需操作。\n\n"
        + _topics_retry_action(state, zone_name, task, now, topics_due) + "。"
    )


def _topics_due(state):
    return state._connection.execute(
        """SELECT COALESCE(MAX(available_at_epoch),0) FROM dependency_cooldowns
        WHERE scope='topics' AND reason_code<>'topics_pacing'"""
    ).fetchone()[0]


def recheck_unsent_incidents(state, now, timezone):
    """Run in the digest/claim transaction. Attempted messages keep their original key and body."""
    db = state._connection
    stamp = int(now.timestamp())
    notices = db.execute(
        """SELECT n.id,n.event,n.payload_json,i.scope,i.state FROM notification_outbox n
        JOIN incidents i ON i.scope=json_extract(n.payload_json,'$.scope_key')
        WHERE n.status IN ('queued','pending') AND n.attempt_count=0
        AND n.event IN ('incident_open','incident_reminder','incident_brief')"""
    ).fetchall()
    topics_due = _topics_due(state) if notices else 0
    for notice in notices:
        payload = json.loads(notice["payload_json"])
        code = payload.get("reason_code")
        source, kind = notice["scope"].rsplit(":", 1)
        rows = db.execute(
            """SELECT * FROM tasks WHERE resource=? AND kind=? AND COALESCE(NULLIF(source,''),'pipeline')=?
            AND state IN ('queued','retry_wait','running','needs_action','quarantined','needs_reconciliation')
            AND error_code=? ORDER BY failure_count DESC,id""",
            (RESOURCES.get(kind), kind, source, code),
        ).fetchall()
        if kind in REPORT_PHASES and notice["state"] == "open" and notice["event"] != "incident_brief":
            current = [r for r in db.execute(
                """SELECT * FROM tasks WHERE kind=? AND source=? AND state<>'succeeded'""", (kind, source)
            ) if r["error_code"] not in QUIET_CODES]
            if current and (rows or notice["event"] == "incident_reminder"):
                impact = _report_impact(current, stamp, timezone)
                title = payload["markdown"].split("\n", 1)[0]
                diagnostics = "、".join(f"`{c}`" for c in sorted({r["error_code"] for r in current}))
                db.execute(
                    """UPDATE notification_outbox SET payload_json=json_set(payload_json,
                    '$.impact',?,'$.markdown',?) WHERE id=?""",
                    (impact, f"{title}\n\n{impact}\n\n诊断码 {diagnostics}", notice["id"]),
                )
                continue
        if not rows or notice["state"] == "resolved" or notice["event"] == "incident_brief":
            db.execute(
                """UPDATE notification_outbox SET status='superseded',error_code='superseded',
                updated_at_epoch=?,updated_at_iso=? WHERE id=?""", (stamp, now.isoformat(), notice["id"]),
            )
            continue
        if rows[0]["kind"] != "scan" or code not in TRANSIENT_SCAN_CODES:
            continue
        reportable = next((r for r in rows if not _waiting_for_first_topics_retry(r, stamp, topics_due)), None)
        if reportable is None:
            # Keep the unattempted notice eligible if this retry never finishes.
            deadline = min(_first_retry_deadline(r, topics_due) for r in rows)
            db.execute(
                """UPDATE notification_outbox SET available_at_epoch=?,available_at_iso=? WHERE id=?""",
                (deadline, datetime.fromtimestamp(deadline, UTC).isoformat(), notice["id"]),
            )
        elif notice["event"] == "incident_open":
            title = _source_label(reportable["source"]) + "更新延迟"
            action = _scan_delay_message(state, timezone, reportable, stamp, topics_due)
            diagnostics = payload["markdown"].partition("\n\n诊断码 ")[2] or f"`{code}`"
            db.execute(
                """UPDATE notification_outbox SET payload_json=json_set(payload_json,'$.markdown',?),
                available_at_epoch=NULL,available_at_iso=NULL WHERE id=?""",
                (f"## {title}\n\n{action}\n\n诊断码 {diagnostics}", notice["id"]),
            )


def window_complete_ready(state, window_id, progress=None):
    progress = progress or state.source_window_progress(window_id)
    if not progress or not progress["total"] or progress["blocked"]:
        return False
    if any(
        progress[name] != progress["total"]
        for name in ("downloaded", "summarized", "published")
    ):
        return False
    row = state._connection.execute(
        """SELECT w.checkpoint_eligible,s.state FROM source_windows w
        LEFT JOIN discovery_scans s ON s.window_id=w.id WHERE w.id=?""",
        (window_id,),
    ).fetchone()
    if row is None or not (
        row["state"] == "complete"
        or row["state"] is None
        and row["checkpoint_eligible"]
    ):
        return False
    projection = state._connection.execute(
        """SELECT 1 FROM tasks t JOIN window_download_members m
        ON m.document_id=json_extract(t.payload_json,'$.document_id')
        WHERE m.window_id=? AND t.kind='projection' AND t.state<>'succeeded'
          AND json_extract(t.payload_json,'$.summary_artifact_id')=(SELECT s.output_artifact_id
            FROM stage_attempts s WHERE s.document_id=m.document_id AND s.stage='summary'
            AND s.state='succeeded' ORDER BY s.id DESC LIMIT 1) LIMIT 1""",
        (window_id,),
    ).fetchone()
    if projection:
        return False
    # Document delivery must finish before the cohort conclusion, even though
    # the document and window scopes differ. Match accepted summary identities.
    pending = state._connection.execute(
        """SELECT 1 FROM notification_outbox n JOIN publications p ON p.id=n.publication_id
        JOIN json_each(p.details_json,'$.entries') e
        WHERE n.event='document_ready' AND n.status IN ('queued','pending','retry_wait','running','digest_pending')
        AND json_extract(e.value,'$.summary_sha256') IN (
          SELECT a.content_sha256 FROM window_download_members m
          JOIN stage_attempts s ON s.document_id=m.document_id AND s.stage='summary' AND s.state='succeeded'
          JOIN artifacts a ON a.id=s.output_artifact_id WHERE m.window_id=?) LIMIT 1""",
        (window_id,),
    ).fetchone()
    return pending is None


def _partial_batch_files(state, window_id, progress):
    """Only report a settled batch whose missing publications all have a recorded blocker."""
    if not progress["blocked"] or progress["published"] + progress["blocked"] < progress["total"]:
        return []
    db = state._connection
    scan = db.execute("SELECT state FROM discovery_scans WHERE window_id=?", (window_id,)).fetchone()
    if scan and scan["state"] != "complete":
        return []
    if not scan and not db.execute(
        "SELECT 1 FROM source_windows WHERE id=? AND checkpoint_eligible=1", (window_id,)
    ).fetchone():
        return []
    # Limit each stage to its current workflow and omit documents already published.
    rows = db.execute(
        """WITH latest AS (
           SELECT s.*,ROW_NUMBER() OVER (PARTITION BY s.document_id,s.stage ORDER BY s.id DESC) AS n
           FROM window_download_members m JOIN stage_attempts s ON s.document_id=m.document_id
           WHERE m.window_id=?
        )
        SELECT d.id,d.filename,s.stage,s.error_code FROM latest s JOIN documents d ON d.id=s.document_id
        WHERE s.n=1 AND s.state IN ('blocked_auth','blocked_release','quarantined')
        AND NOT EXISTS (SELECT 1 FROM latest p WHERE p.n=1 AND p.document_id=s.document_id
                        AND p.stage='publish' AND p.state='succeeded')
        ORDER BY d.id,CASE s.stage WHEN 'download' THEN 1 WHEN 'text_extract' THEN 2
            WHEN 'summary' THEN 3 ELSE 4 END""", (window_id,),
    )
    missing = {}
    stages = {"download": "下载受阻", "text_extract": "正文提取受阻", "summary": "摘要生成受阻", "publish": "发布待核对"}
    for row in rows:
        reason = "正文识别失败" if row["error_code"] == "no_usable_text" else stages.get(row["stage"], "待核对")
        filename = " ".join(row["filename"].split()) or f"研报 #{row['id']}"
        missing.setdefault(row["id"], (filename, reason))
    if progress["published"] + len(missing) != progress["total"]:
        return []
    return list(missing.values())


def _queue_partial_batch(state, config, window_id, progress, files):
    label = _source_label(progress["source"])
    overview = (f"{progress['total']} 份研报中，已下载 {progress['downloaded']} 份，"
                f"已生成摘要 {progress['summarized']} 份，已确认发布 {progress['published']} 份。")
    scope = f"source-window:{window_id}"
    reported = datetime.now(ZoneInfo(config.schedule.timezone)).strftime("%m-%d %H:%M")
    # Keep long lists within the message limit even with multibyte PDF filenames.
    for offset in range(0, len(files), 20):
        lines = [f"## {label} · {len(files)} 份研报待处理", "", f"批次 #{window_id}，截至 {reported}。{overview}", ""]
        for index, (filename, reason) in enumerate(files[offset : offset + 20], offset + 1):
            name = re.sub(r"([\\`*_\[\]<>])", r"\\\1", filename)
            lines.append(f"{index}. {name}（{reason}）")
        enqueue_pipeline_status_notification(
            state, event="batch_partial", identity=f"{scope}:{offset}", chat_id=config.lark.target_chat_id,
            scope_key=scope, markdown="\n".join(lines),
        )


def _retire_scope(state, scope, now, *, keep_open=False):
    state._connection.execute(
        """UPDATE notification_outbox SET status='superseded',error_code='superseded',
        updated_at_epoch=? WHERE event IN ('incident_open','incident_reminder')
        AND json_extract(payload_json,'$.scope_key')=? AND status IN ('queued','pending','retry_wait')
        AND attempt_count=0 AND (event<>'incident_open' OR NOT ?)""",
        (now, scope, keep_open),
    )


def _warning_deliveries(state, scope, incident):
    if not incident["last_notified_epoch"]:
        return set()
    first_notice = json.loads(incident["details_json"]).get("first_notice_id")
    rows = state._connection.execute(
        """SELECT DISTINCT CASE
          WHEN status='digest_pending' THEN 'running'
          WHEN status='retry_wait' AND attempt_count>0 THEN 'running'
          ELSE status END
        FROM notification_outbox WHERE event IN ('incident_open','incident_reminder')
        AND status IN ('sent','running','digest_pending','queued','pending','retry_wait')
        AND json_extract(payload_json,'$.scope_key')=?
        AND CASE WHEN ? IS NULL THEN created_at_epoch>=? ELSE id>=? END""",
        (scope, first_notice, incident["first_seen_epoch"], first_notice),
    )
    return {row[0] for row in rows}


def refresh_notifications(state, config, *, now=None):
    now = int(time.time() if now is None else now)
    queue = TaskQueue(state)
    enabled = config.lark.notifications_enabled and bool(config.lark.target_chat_id)
    digest_enabled = bool(config.lark.notification_digest_times)
    reminder_seconds = 86400 if digest_enabled else 14400
    # Retire old queued per-window failure messages on upgrade. Sent messages
    # and in-flight delivery receipts stay intact.
    if not queue.metadata("incident_outbox_migrated"):
        state.supersede_pending_notifications(
            events=("download_blocked",), superseded_by="durable-incidents-v5"
        )
        queue.set_metadata("incident_outbox_migrated", True)
    with state._write_transaction():
        faults = defaultdict(list)
        unfinished = set()
        resumed_scans = set()
        topics_due = _topics_due(state)
        for row in state._connection.execute(
            "SELECT * FROM tasks WHERE state<>'succeeded'"
        ):
            unfinished.add(row["id"])
            if row["kind"] == "scan" and row["error_code"] == "scan_yield":
                resumed_scans.add(row["id"])
            if row["error_code"] not in QUIET_CODES:
                faults[f"{row['source'] or 'pipeline'}:{row['kind']}"].append(row)
        existing = {
            row["scope"]: dict(row)
            for row in state._connection.execute("SELECT * FROM incidents")
        }
        for scope, rows in faults.items():
            source, kind = scope.rsplit(":", 1)
            prior = existing.get(scope)
            fresh = not prior or prior["state"] == "resolved"
            generation = (
                (prior["generation"] + 1 if prior else 1)
                if fresh
                else prior["generation"]
            )
            reportable = [
                row
                for row in rows
                if not _waiting_for_first_topics_retry(row, now, topics_due)
            ]
            notified = 0 if fresh else prior["last_notified_epoch"]
            details = {} if fresh else json.loads(prior["details_json"])
            codes = {r["error_code"] for r in reportable}
            manual_codes = {r["error_code"] for r in reportable if r["state"] in ACTION_STATES or _needs_login(r)}
            # Pre-upgrade incidents already had a notification history. Start
            # from its recorded reasons without announcing that backlog again.
            known = set(details.setdefault("alerted_codes", details.get("codes", []) if notified else []))
            known_manual = set(details.setdefault("alerted_manual_codes", sorted(manual_codes & known)))
            new_reasons = (codes - known) | (manual_codes - known_manual)
            changed = digest_enabled and bool(notified and new_reasons)
            manual_ids = {r["id"] for r in reportable if r["state"] in ACTION_STATES}
            # More files with an already reported fault belong in the next
            # digest. One parked row suffices, as counts refresh at claim time.
            growth = (
                digest_enabled and kind in REPORT_PHASES and notified and not changed
                and bool(manual_ids.difference(details.get("manual_ids", details.get("task_ids", ()))))
                and not state._connection.execute(
                    """SELECT 1 FROM notification_outbox WHERE event='incident_reminder'
                    AND json_extract(payload_json,'$.scope_key')=? AND status IN ('queued','pending') LIMIT 1""",
                    (scope,),
                ).fetchone()
            )
            details["manual_ids"] = sorted(manual_ids)
            candidates = [r for r in reportable if r["error_code"] in new_reasons] if changed else reportable
            manual = next((r for r in candidates if r["state"] in ACTION_STATES or _needs_login(r)), None)
            primary = manual or (candidates or rows)[0]
            code = primary["error_code"]
            affected = unfinished.intersection(details.get("task_ids", ()))
            affected.update(r["id"] for r in rows)
            details.update(
                codes=sorted({r["error_code"] for r in rows}),
                task_ids=sorted(affected),
            )
            state._connection.execute(
                """INSERT INTO incidents VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(scope) DO UPDATE
                SET generation=excluded.generation,state='open',reason_code=excluded.reason_code,
                first_seen_epoch=excluded.first_seen_epoch,last_seen_epoch=excluded.last_seen_epoch,
                last_notified_epoch=excluded.last_notified_epoch,
                affected_count=excluded.affected_count,details_json=excluded.details_json""",
                (
                    scope,
                    generation,
                    "open",
                    code,
                    now if fresh else prior["first_seen_epoch"],
                    now,
                    notified,
                    len(affected),
                    encoded(details),
                ),
            )
            if enabled and reportable and (not notified or changed or growth or now - notified >= reminder_seconds):
                event = (
                    "incident_open" if fresh or not notified or changed else "incident_reminder"
                )
                if digest_enabled and event == "incident_reminder" and not growth and state._connection.execute(
                    """SELECT 1 FROM notification_outbox WHERE event='incident_open'
                    AND json_extract(payload_json,'$.scope_key')=?
                    AND status IN ('queued','pending','retry_wait','running','digest_pending') LIMIT 1""",
                    (scope,),
                ).fetchone():
                    continue
                label = _source_label(source) if source != "pipeline" else "研报系统"
                phase = PHASE_LABELS.get(kind, kind)
                title = f"{label} · {phase}需要处理" if manual else f"{label} · {phase}延迟"
                action = f"受影响任务 {len(affected)} 项。" + (
                    "请核对异常任务后重试。" if manual else "系统将自动重试，无需操作。"
                )
                impact = ""
                if kind in REPORT_PHASES:
                    impact = action = _report_impact(reportable, now, config.schedule.timezone)
                if _needs_login(primary):
                    title = f"{label} · 需要你登录知识星球"
                    action = f"{phase}正在等待登录。请在任务专用的 Chrome for Testing 中打开知识星球并登录，系统将在后续调度中继续。"
                elif kind == "prepare" and code in {"no_usable_text", "model_catalog_invalid", "codex_summary_failed"}:
                    title = f"{label} · 部分研报缺少摘要"
                elif kind == "scan" and code in TRANSIENT_SCAN_CODES and not manual:
                    title = f"{label}更新延迟"
                    action = _scan_delay_message(state, config.schedule.timezone, primary, now, topics_due)
                _retire_scope(state, scope, now, keep_open=changed or growth)
                visible_codes = [code, *sorted(codes - {code})] if digest_enabled else [code]
                diagnostics = "、".join(f"`{reason}`" for reason in visible_codes)
                details["alerted_codes"] = sorted(known | set(visible_codes))
                details["alerted_manual_codes"] = sorted(known_manual | manual_codes.intersection(visible_codes))
                identity = f"{scope}:{generation}:{now // reminder_seconds}"
                if growth:
                    identity = f"{scope}:{generation}:growth:{now}"
                if changed:
                    signature = encoded([details["alerted_codes"], details["alerted_manual_codes"]])
                    identity = f"{scope}:{generation}:change:{signature}"
                notice = enqueue_pipeline_status_notification(
                    state,
                    event=event,
                    requires_action=bool(manual),
                    reason_code=code,
                    impact=impact,
                    identity=identity,
                    chat_id=config.lark.target_chat_id,
                    scope_key=scope,
                    markdown=f"## {title}\n\n{action}\n\n诊断码 {diagnostics}",
                )
                details.setdefault("first_notice_id", notice.id)
                state._connection.execute(
                    "UPDATE incidents SET last_notified_epoch=?,details_json=? WHERE scope=?",
                    (now, encoded(details), scope),
                )
        for scope, prior in existing.items():
            if scope in faults or prior["state"] != "open":
                continue
            prior_ids = json.loads(prior["details_json"]).get("task_ids", [])
            pending = unfinished.intersection(prior_ids)
            resumed = bool(pending) and (
                scope.endswith(":scan")
                and prior["reason_code"] in TRANSIENT_SCAN_CODES
                and pending <= resumed_scans
            )
            if pending and not resumed:
                continue
            deliveries = _warning_deliveries(state, scope, prior)
            if "running" in deliveries:
                continue
            _retire_scope(state, scope, now)
            state._connection.execute(
                "UPDATE incidents SET state='resolved',last_seen_epoch=?,affected_count=0 WHERE scope=?",
                (now, scope),
            )
            if enabled and "sent" in deliveries:
                source, phase = scope.rsplit(":", 1)
                label = "研报系统" if source == "pipeline" else _source_label(source)
                phase_label = PHASE_LABELS.get(phase, phase)
                message = f"{label} · {phase_label}已恢复。"
                if resumed:
                    message = f"{label}的主题列表已从断点续读，后续页面仍按计划扫描。"
                elif phase == "scan":
                    message = f"{label} · 本次受影响的列表扫描已完成。"

                enqueue_pipeline_status_notification(
                    state,
                    event="incident_recovered" if digest_enabled and (
                        phase == "scan" or (phase == "download" and prior["reason_code"] in LOGIN_CODES)
                    ) else "incident_resolved",
                    identity=f"{scope}:{prior['generation']}",
                    chat_id=config.lark.target_chat_id,
                    scope_key=scope,
                    markdown=f"## 知识星球研报｜阶段故障已解除\n\n{message}",
                )
    if not enabled:
        return
    baseline = queue.metadata("completion_notification_baseline")
    if baseline is None:
        baseline = [
            row["id"]
            for row in state._connection.execute("SELECT id FROM source_windows")
            if window_complete_ready(state, row["id"])
        ]
        queue.set_metadata("completion_notification_baseline", baseline)
    baseline = set(baseline)
    legacy_ceiling = queue.metadata("legacy_notification_window_ceiling", 0)
    partial_baseline = queue.metadata("partial_batch_notification_baseline")
    initialize_partial = partial_baseline is None
    partial_baseline = set(partial_baseline or ())
    # Exhaust the read cursor before opening any write transactions. A worker
    # commit between windows would otherwise invalidate our WAL read snapshot.
    windows = state._connection.execute("SELECT id FROM source_windows").fetchall()
    for row in windows:
        if row["id"] in baseline or row["id"] <= legacy_ceiling:
            continue
        scope = f"source-window:{row['id']}"
        progress = state.source_window_progress(row["id"])
        if (progress["blocked"] and progress["published"] + progress["blocked"] >= progress["total"]
                and row["id"] not in partial_baseline
                and not state.get_notification(notification_idempotency_key("batch_partial", f"{scope}:0"))):
            with state._write_transaction():
                progress = state.source_window_progress(row["id"])
                files = _partial_batch_files(state, row["id"], progress)
                if files and initialize_partial:
                    partial_baseline.add(row["id"])
                elif files:
                    _queue_partial_batch(state, config, row["id"], progress, files)
        if (not state.get_notification(notification_idempotency_key("batch_complete", scope))
                and window_complete_ready(state, row["id"], progress)):
            enqueue_pipeline_status_notification(
                state,
                event="batch_complete",
                identity=scope,
                chat_id=config.lark.target_chat_id,
                scope_key=scope,
                terminal=True,
                markdown=render_batch_complete_notice(
                    source=progress["source"],
                    total=progress["total"],
                    summarized=progress["summarized"],
                    published=progress["published"],
                ),
            )
    if initialize_partial:
        queue.set_metadata("partial_batch_notification_baseline", sorted(partial_baseline))
