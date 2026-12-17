"""Append-only Wiki revisions and one durable change per proposed page."""
from sqlalchemy import Column, Integer, String, Table, Text, Index, LargeBinary, BigInteger
from sqlmodel import SQLModel

revision = Table(
    'wiki_revision', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('path', String(640), nullable=False),
    Column('digest', String(64), nullable=False),
    Column('body', Text, nullable=False),
    Column('details', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Column('actor', String(40), nullable=False),
    Column('job', String(32), nullable=False),
    Column('note', Text, nullable=False),
    Index('ix_wiki_revision_path_id', 'path', 'id'),
)

change = Table(
    'wiki_change', SQLModel.metadata,
    Column('key', String(64), primary_key=True),
    Column('job', String(32), nullable=False, index=True),
    Column('path', String(640), nullable=False),
    Column('base', String(64), nullable=False),
    Column('draft', Text, nullable=False),
    Column('details', Text, nullable=False),
    Column('reason', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Column('state', String(20), nullable=False, index=True),
    Column('decided', String(40), nullable=False, default=''),
    Column('note', Text, nullable=False, default=''),
    Column('prior_id', Integer, nullable=True),
    Column('result_id', Integer, nullable=True),
)

# A receipt and all associated review entries are committed in the same SQL transaction.
submission = Table(
    'wiki_mcp_submission', SQLModel.metadata,
    Column('request_hash', String(64), primary_key=True),
    Column('payload_hash', String(64), nullable=False),
    Column('job', String(32), nullable=False, unique=True),
    Column('report', Text, nullable=False),
    Column('created', String(40), nullable=False),
)

# A receipt preserves each original decision and its compensating version.
withdrawal = Table(
    'wiki_withdrawal', SQLModel.metadata,
    Column('job', String(32), primary_key=True),
    Column('created', String(40), nullable=False),
    Column('note', Text, nullable=False),
    Column('items', Text, nullable=False),
)

# A durable research question is independent of any one day's allocation.
question = Table(
    'wiki_research_question', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('identity', String(64), nullable=False, unique=True),
    Column('subject', String(80), nullable=False),
    Column('domain', String(80), nullable=False),
    Column('title', String(300), nullable=False),
    Column('keywords', String(240), nullable=False),
    Column('lane', String(16), nullable=False),
    Column('priority', Integer, nullable=False),
    Column('level', Integer, nullable=False),
    Column('target', Integer, nullable=False),
    Column('cost', Integer, nullable=False),
    Column('reuse', Integer, nullable=False),
    Column('urgency', Integer, nullable=False),
    Column('state', String(16), nullable=False, index=True),
    Column('since_id', Integer, nullable=False),
    Column('created', String(40), nullable=False),
    Column('updated', String(40), nullable=False),
    Column('version', Integer, nullable=False),
)

# A template produces ordinary questions in the existing planner. Keep its slot
# across edits so reapplying a template never replaces a user's local wording.
framework_slot = Table(
    'wiki_framework_slot', SQLModel.metadata,
    Column('question_id', Integer, primary_key=True, autoincrement=False),
    Column('code', String(40), nullable=False),
)

# A review binds an exact question identity to a set of immutable Wiki versions.
# Changed or withdrawn material invalidates current coverage, never the history.
question_review = Table(
    'wiki_question_review', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('question_id', Integer, nullable=False),
    Column('question_identity', String(64), nullable=False),
    Column('title', String(300), nullable=False),
    Column('level', Integer, nullable=False),
    Column('note', Text, nullable=False),
    Column('refs', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Index('ix_wiki_qreview_qid_id', 'question_id','id'),
)

# One row per exact source span. Agreement across jobs preserves provenance.
claim = Table(
    'wiki_claim', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('fingerprint', String(64), nullable=False, unique=True),
    Column('group_key', String(64), nullable=False),
    Column('option', String(64), nullable=False),
    Column('question_id', Integer, nullable=False),
    Column('question_identity', String(64), nullable=False),
    Column('question_title', String(300), nullable=False),
    Column('entity', String(140), nullable=False),
    Column('qualifier', String(140), nullable=False),
    Column('predicate', String(140), nullable=False),
    Column('scope', String(180), nullable=False),
    Column('value', Text, nullable=False),
    Column('kind', String(16), nullable=False),
    Column('reason', Text, nullable=False),
    Column('version', Integer, nullable=False, index=True),
    Column('path', String(640), nullable=False),
    Column('job', String(32), nullable=False),
    Column('start', Integer, nullable=False),
    Column('quote', Text, nullable=False),
    Column('line', Integer, nullable=False),
    Column('actor', String(20), nullable=False),
    Column('created', String(40), nullable=False),
    Index('ix_claim_job_group','job','group_key'),
    Index('ix_claim_group_id','group_key','id'),
    Index('ix_claim_question_id','question_id','id'),
)

claim_decision = Table(
    'wiki_claim_decision', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('group_key', String(64), nullable=False),
    Column('option', String(64), nullable=False),
    Column('selected', Text, nullable=False),
    Column('considered', Text, nullable=False),
    Column('note', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Index('ix_claim_decision_group_id','group_key','id'),
)

template_proposal = Table(
    'wiki_template_proposal', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('question_id', Integer, nullable=False),
    Column('original', String(300), nullable=False),
    Column('domain', String(80), nullable=False),
    Column('title', String(300), nullable=False),
    Column('terms', String(120), nullable=False),
    Column('target', Integer, nullable=False),
    Column('reason', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Column('state', String(16), nullable=False, index=True),
    Column('note', Text, nullable=False, default=''),
    Column('decided', String(40), nullable=False, default=''),
    Column('active_key', String(64), unique=True, nullable=True),
)

# A reviewed branch links a local question to its parent without changing either
# question's existing identity or taking ownership of its answer.
branch_proposal = Table(
    'wiki_branch_proposal', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('fingerprint', String(64), nullable=False, unique=True),
    Column('parent_id', Integer, nullable=False),
    Column('parent_identity', String(64), nullable=False),
    Column('parent_title', String(300), nullable=False),
    Column('subject', String(80), nullable=False),
    Column('domain', String(80), nullable=False),
    Column('actor', String(16), nullable=False),
    Column('topic', String(640), nullable=False),
    Column('title', String(300), nullable=False),
    Column('keywords', String(240), nullable=False),
    Column('target', Integer, nullable=False),
    Column('reason', Text, nullable=False),
    Column('refs', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Column('state', String(16), nullable=False),
    Column('child_id', Integer, nullable=True, unique=True),
    Column('decision', Text, nullable=False, default=''),
    Column('decided', String(40), nullable=False, default=''),
    Column('adopted_title', String(300), nullable=False, default=''),
    Index('ix_wiki_branch_parent_state','parent_id','state'),
)

# The proposal is also the current catalogue entry. Frozen editions survive
# changes and rollbacks. Missing rows on pre-1.1 installations imply edition 1.
template_edition = Table(
    'wiki_template_edition', SQLModel.metadata,
    Column('proposal_id', Integer, primary_key=True, autoincrement=False),
    Column('number', Integer, primary_key=True, autoincrement=False),
    Column('action', String(16), nullable=False),
    Column('origin', Integer, nullable=False),
    Column('title', String(300), nullable=False),
    Column('terms', String(120), nullable=False),
    Column('target', Integer, nullable=False),
    Column('note', Text, nullable=False),
    Column('trial', Text, nullable=False),
    Column('created', String(40), nullable=False),
)

# A local question keeps the edition from which it was created even if the
# wording or level is later customized. Legacy slots implicitly use v1.
template_binding = Table(
    'wiki_template_binding', SQLModel.metadata,
    Column('question_id', Integer, primary_key=True, autoincrement=False),
    Column('proposal_id', Integer, nullable=False, index=True),
    Column('number', Integer, nullable=False),
)

# Country-level policy is independent of task state and assessed evidence.
# A unique per-rule sequence makes even concurrent first writes conditional.
country_goal = Table(
    'wiki_country_goal', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('series', String(64), nullable=False),
    Column('version', Integer, nullable=False),
    Column('scope', String(12), nullable=False),
    Column('domain', String(80), nullable=False),
    Column('label', String(80), nullable=False),
    Column('members', Text, nullable=False),
    Column('priority', Integer, nullable=False),
    Column('target', Integer, nullable=False),
    Column('days', Integer, nullable=False),
    Column('note', Text, nullable=False),
    Column('active', Integer, nullable=False),
    Column('created', String(40), nullable=False),
    Index('uq_wiki_country_goal_version','series','version',unique=True),
)

# A planning draft is a snapshot, never a work order. Retain the revision on clear.
research_draft = Table(
    'wiki_research_draft', SQLModel.metadata,
    Column('domain', String(80), primary_key=True),
    Column('revision', Integer, nullable=False),
    Column('payload', Text, nullable=False),
    Column('updated', String(40), nullable=False),
)

# Daily intake is a derived ledger. Versions are valid in [opened, closed).
# Zero means still visible. No row mutates a source record or a Wiki revision.
daily_job = Table(
    'wiki_daily_job', SQLModel.metadata,
    Column('day', String(10), primary_key=True),
    Column('owner', String(32), nullable=False),
    Column('state', String(16), nullable=False),
    Column('origin', String(12), nullable=False),
    Column('started', String(40), nullable=False),
    Column('touched', String(40), nullable=False),
    Column('stage', String(80), nullable=False),
    Column('count', Integer, nullable=False),
    Column('batch', Integer, nullable=False),
)
daily_batch = Table(
    'wiki_daily_batch', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('day', String(10), nullable=False),
    Column('created', String(40), nullable=False),
    Column('origin', String(12), nullable=False),
    Column('signature', String(64), nullable=False),
    Column('stats', Text, nullable=False),
    Index('ix_wiki_daily_day_batch','day','id'),
)
daily_item = Table(
    'wiki_daily_item', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('day', String(10), nullable=False),
    Column('key', String(64), nullable=False),
    Column('route', String(16), nullable=False),
    Column('digest', String(64), nullable=False),
    Column('payload', Text, nullable=False),
    Column('opened', Integer, nullable=False),
    Column('closed', Integer, nullable=False),
    Index('uq_wiki_daily_period','day','key','opened',unique=True),
    Index('ix_wiki_daily_active','day','closed','key'),
    Index('ix_wiki_daily_category','day','route','key'),
)
daily_review = Table(
    'wiki_daily_review', SQLModel.metadata,
    Column('evidence_item', Integer, nullable=False),
    Column('item', Integer, primary_key=True, autoincrement=False),
    Column('proposal', String(64), primary_key=True),
    Column('choice', String(16), nullable=False),
    Column('question', Integer, nullable=False),
    Column('created', String(40), nullable=False),
)

# One row per distinct suggested question per item version. The group's oldest
# active item anchors its decision across same-day arrivals.
daily_suggestion = Table(
    'wiki_daily_suggestion', SQLModel.metadata,
    Column('item', Integer, primary_key=True, autoincrement=False),
    Column('proposal', String(64), primary_key=True),
    Index('ix_daily_suggestion_proposal','proposal','item'),
)

# A compact, transactional projection of change cues in published daily items.
# Closed items keep their original first observation for duplicate suppression.
event_hit = Table(
    'wiki_event_hit', SQLModel.metadata,
    Column('item', Integer, primary_key=True, autoincrement=False),
    Column('question', Integer, primary_key=True, autoincrement=False),
    Column('version', Integer, nullable=False),
    Column('domain', String(80), nullable=False),
    Column('day', String(10), nullable=False),
    Column('event', String(64), nullable=False),
    Column('evidence', Text, nullable=False),
    Index('ix_wiki_event_period','domain','day','question'),
    Index('ix_wiki_event_first','event','question','day','item'),
)

event_index = Table(
    'wiki_event_index', SQLModel.metadata,
    Column('day', String(10), primary_key=True),
    Column('batch', Integer, nullable=False),
)

# One human-approved global trial per Shanghai day. The compact pending list
# contains only unchanged, eligible deferrals, not copies of all source evidence.
budget_day = Table(
    'wiki_budget_day', SQLModel.metadata,
    Column('day', String(10), primary_key=True),
    Column('revision', Integer, nullable=False),
    Column('updated', String(40), nullable=False),
    Column('token', String(64), nullable=False),
    Column('settings', Text, nullable=False),
    Column('snapshot', Text, nullable=False),
    Column('pending', Text, nullable=False),
)

# Frozen ranking inputs, one compressed record per retained joint plan.
replay_day = Table(
    'wiki_replay_day', SQLModel.metadata,
    Column('day', String(10), primary_key=True),
    Column('revision', Integer, nullable=False),
    Column('token', String(64), nullable=False),
    Column('fingerprint', String(64), nullable=False),
    Column('payload', LargeBinary, nullable=False),
)

# Separate from plan lifetime: withdrawal cannot erase a remote execution.
dispatch_job = Table(
    'wiki_dispatch_job', SQLModel.metadata,
    Column('id', String(32), primary_key=True),
    Column('mode', String(12), nullable=False),
    Column('binding', String(64), nullable=False),
    Column('day', String(10), nullable=False),
    Column('revision', Integer, nullable=False),
    Column('plan', String(64), nullable=False),
    Column('position', Integer, nullable=False),
    Column('lane', String(12), nullable=False),
    Column('item', String(64), nullable=False),
    Column('subject', Text, nullable=False),
    Column('domain', Text, nullable=False),
    Column('title', Text, nullable=False),
    Column('cost', Integer, nullable=False),
    Column('state', String(24), nullable=False),
    Column('attempt', Integer, nullable=False),
    Column('operation', String(80), nullable=False),
    Column('payload', Text, nullable=False),
    Column('remote', String(128), nullable=False),
    Column('session', String(128), nullable=False),
    Column('run', String(128), nullable=False),
    Column('stop', Integer, nullable=False),
    Column('lease', String(32), nullable=False),
    Column('until', String(40), nullable=False),
    Column('updated', String(40), nullable=False),
    Column('note', Text, nullable=False),
    Index('ix_dispatch_day','mode','day','item'),
    Index('ix_dispatch_active','mode','state'),
)

dispatch_log = Table(
    'wiki_dispatch_log', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('job', String(32), nullable=False),
    Column('created', String(40), nullable=False),
    Column('attempt', Integer, nullable=False),
    Column('operation', String(80), nullable=False),
    Column('remote', String(128), nullable=False),
    Column('session', String(128), nullable=False),
    Column('run', String(128), nullable=False),
    Column('state', String(24), nullable=False),
    Column('note', Text, nullable=False),
    Index('ix_dispatch_log','job','id'),
)

# A result belongs to a successful dispatch attempt. Financial receipts also cover
# failed and cancelled attempts and outlive withdrawal of a conclusion.
feedback = Table(
    'wiki_feedback', SQLModel.metadata,
    Column('operation',String(80),primary_key=True),
    Column('job',String(32),nullable=False,unique=True),
    Column('mode',String(12),nullable=False),
    Column('item',String(64),nullable=False),
    Column('domain',Text,nullable=False),
    Column('created',String(40),nullable=False),
    Column('origin',String(24),nullable=False),
    Column('payload',Text,nullable=False),
    Column('fingerprint',String(64),nullable=False),
    Column('state',String(16),nullable=False),
    Column('question_id',Integer,nullable=False),
    Column('review_id',Integer,nullable=False),
    Column('version',Integer,nullable=False),
    Column('notice',Text,nullable=False),
    Column('audit',Text,nullable=False),
    Index('ix_feedback_domain','domain','state'),
    Index('ix_feedback_mode','mode','created'),
)

feedback_source = Table(
    'wiki_feedback_source', SQLModel.metadata,
    Column('claim_id',Integer,primary_key=True),
    Column('path',Text,nullable=False),
    Column('version',Integer,nullable=False),
    Column('start',Integer,nullable=False),
)

feedback_cost = Table(
    'wiki_feedback_cost', SQLModel.metadata,
    Column('operation',String(80),primary_key=True),
    Column('job',String(32),nullable=False),
    Column('mode',String(12),nullable=False),
    Column('day',String(10),nullable=False),
    Column('currency',String(3),nullable=False),
    Column('micros',BigInteger,nullable=False),
    Column('receipt',String(160),nullable=False),
    Column('origin',String(24),nullable=False),
    Column('created',String(40),nullable=False),
    Index('uq_feedback_cost_receipt','mode','receipt',unique=True),
    Index('ix_feedback_cost_day','mode','day','currency'),
)
