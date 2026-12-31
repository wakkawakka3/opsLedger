from __future__ import annotations

import json
import uuid

from sqlalchemy.orm import Session

from app.database.models import Conversation, Message, utcnow


def get_or_create_conversation(
    db: Session,
    conversation_id: str | None = None,
    title: str = "Support Session",
) -> Conversation:
    if conversation_id:
        existing = db.get(Conversation, conversation_id)
        if existing:
            return existing

    new_id = conversation_id or f"CONV-{uuid.uuid4().hex[:10].upper()}"
    conv = Conversation(id=new_id, title=title)
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def append_message(
    db: Session,
    conversation: Conversation,
    role: str,
    content: str,
    metadata: dict | None = None,
) -> Message:
    msg = Message(
        conversation_id=conversation.id,
        role=role,
        content=content,
        metadata_json=json.dumps(metadata or {}, default=str),
    )
    db.add(msg)
    if role == "user":
        conversation.turn_count += 1
        if conversation.turn_count == 1:
            conversation.title = content.strip()[:64] or "Support Session"
    conversation.updated_at = utcnow()
    db.commit()
    db.refresh(msg)
    return msg


def get_recent_history(db: Session, conversation_id: str, limit: int = 8) -> list[dict]:
    rows = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.id.desc())
        .limit(limit)
        .all()
    )
    rows.reverse()
    return [{"role": row.role, "content": row.content} for row in rows]


def update_conversation_state(
    db: Session,
    conversation: Conversation,
    active_order_id: str | None = None,
    pending_intent: str | None = None,
    pending_request_type: str | None = None,
    clear_pending: bool = False,
) -> None:
    if active_order_id is not None:
        conversation.active_order_id = active_order_id
    if clear_pending:
        conversation.pending_intent = None
        conversation.pending_request_type = None
    else:
        if pending_intent is not None:
            conversation.pending_intent = pending_intent
        if pending_request_type is not None:
            conversation.pending_request_type = pending_request_type
    conversation.updated_at = utcnow()
    db.commit()
    db.refresh(conversation)
