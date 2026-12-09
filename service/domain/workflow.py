"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, closing, decisions, desk, index, releases


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    closing.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "stage-caption-guide-layouts": stage,
    "publish-caption-guide-layouts": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "find-caption-control-playbook": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-caption-layout-file": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    # 闭场后引座台 → 夜班问题单移交汇总（按闭场号）
    "import-closing-handover": closing.ingest_handover,
    "ingest-closing-handover": closing.ingest_handover,
    "import-closing-tickets": closing.ingest_handover,
    "build-closing-summary": closing.build_summary,
    "generate-closing-summary": closing.build_summary,
    "compile-closing-summary": closing.build_summary,
    "publish-closing-summary": closing.build_summary,
    "create-closing-summary": closing.build_summary,
    "closing-summary": closing.build_summary,
    "get-closing-summary": closing.get_summary,
    "read-closing-summary": closing.get_summary,
    "query-closing-summary": closing.get_summary,
    "closing-summary-query": closing.get_summary,
    "list-night-shift": closing.list_night_shift,
    "night-shift-list": closing.list_night_shift,
    "list-closing-night-shift": closing.list_night_shift,
    "list-night-shift-tickets": closing.list_night_shift,
    "query-night-shift": closing.list_night_shift,
    "dispatch-closing-ticket": closing.dispatch_ticket,
    "dispatch-ticket": closing.dispatch_ticket,
    "assign-night-shift-ticket": closing.dispatch_ticket,
    "create-closing-dispatch": closing.dispatch_ticket,
    "list-closing-dispatches": closing.list_dispatches,
    "list-ticket-dispatches": closing.list_dispatches,
    "list-dispatch-orders": closing.list_dispatches,
    "query-closing-dispatches": closing.list_dispatches,
    "restore-closing-permission": closing.restore_permission,
    "restore-closing-access": closing.restore_permission,
    "restore-ticket-permission": closing.restore_permission,
}

REPLAY_ACTIONS = set()
