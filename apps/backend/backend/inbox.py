"""Transactional event intake and conservative reply delivery tracking."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from maxapi.enums import ChatType
from maxapi.types import MessageCreated
from sqlalchemy import Engine, select, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database import InboxEvent, PollingCursor, ReplyOutbox
from backend.rate_limit import SharedRateLimiter
from backend.replies import choose_reply
from backend.submissions import process_message


@dataclass(frozen=True)
class ReceivedMessage:
    message_id: str
    chat_id: int | None
    text: str
    has_photo: bool
    reply_text: str | None
    sender_id: int | None = None
    media_count: int = 0


def normalize_message(raw_event: dict) -> ReceivedMessage:
    event = MessageCreated.model_validate(raw_event)
    message = event.message
    if message.body is None or not message.body.mid:
        raise ValueError("У события нет идентификатора сообщения")
    text = message.body.text or ""
    media_count = sum(
        a.type in {"image", "file"} for a in message.body.attachments or []
    )
    has_photo = media_count == 1
    can_reply = (
        message.recipient.chat_type == ChatType.DIALOG
        and message.recipient.chat_id is not None
        and message.sender is not None
        and not message.sender.is_bot
    )
    return ReceivedMessage(
        message_id=message.body.mid,
        chat_id=message.recipient.chat_id if can_reply else None,
        text=text if can_reply else "",
        has_photo=has_photo if can_reply else False,
        reply_text=(
            "Присылайте по одному фото или файлу в сообщении. Заявка не создана."
            if media_count > 1
            else choose_reply(text, has_photo=has_photo)
        )
        if can_reply
        else None,
        sender_id=message.sender.user_id if can_reply and message.sender else None,
        media_count=media_count if can_reply else 0,
    )


@dataclass(frozen=True)
class PendingReply:
    event_id: UUID
    chat_id: int
    text: str


class InboxStore:
    def __init__(
        self,
        engine: Engine,
        source_id: str,
        bot_id: int,
        *,
        campaign_id: UUID | None = None,
        initial_marker: int | None = 0,
        inbound_limiter: SharedRateLimiter | None = None,
    ):
        if not source_id or len(source_id) > 128:
            raise ValueError("MAX_SOURCE_ID должен содержать от 1 до 128 символов")
        self.engine = engine
        self.source_id = source_id
        self.bot_id = bot_id
        self.campaign_id = campaign_id
        self.initial_marker = initial_marker
        self.inbound_limiter = inbound_limiter

    def marker(self) -> int | None:
        with Session(self.engine) as session, session.begin():
            session.execute(
                insert(PollingCursor)
                .values(
                    source_id=self.source_id,
                    bot_id=self.bot_id,
                    marker=self.initial_marker,
                )
                .on_conflict_do_nothing()
            )
            return session.execute(
                select(PollingCursor.marker).where(
                    PollingCursor.source_id == self.source_id,
                    PollingCursor.bot_id == self.bot_id,
                )
            ).scalar_one()

    def save_batch(
        self, marker: int | None, next_marker: int, messages: list[ReceivedMessage]
    ) -> None:
        if (
            not isinstance(next_marker, int)
            or isinstance(next_marker, bool)
            or next_marker < 0
        ):
            raise ValueError("Некорректный маркер MAX")
        with Session(self.engine) as session, session.begin():
            cursor = session.execute(
                select(PollingCursor)
                .where(
                    PollingCursor.source_id == self.source_id,
                    PollingCursor.bot_id == self.bot_id,
                )
                .with_for_update()
            ).scalar_one()
            if cursor.marker != marker:
                raise RuntimeError("Маркер изменён другим процессом; остановите дубль")
            for message in messages:
                event_id = session.execute(
                    insert(InboxEvent)
                    .values(
                        id=uuid4(),
                        source_id=self.source_id,
                        bot_id=self.bot_id,
                        update_type="message_created",
                        message_id=message.message_id,
                        chat_id=message.chat_id,
                        message_text=message.text,
                        sender_id=message.sender_id,
                        has_photo=message.has_photo,
                        reply_text=message.reply_text,
                        state="pending"
                        if message.reply_text is not None
                        else "ignored",
                        received_at=datetime.now(UTC),
                    )
                    .on_conflict_do_nothing(constraint="uq_max_event")
                    .returning(InboxEvent.id)
                ).scalar_one_or_none()
                limited = False
                if (
                    event_id is not None
                    and message.reply_text is not None
                    and message.sender_id is not None
                    and self.inbound_limiter is not None
                ):
                    result = self.inbound_limiter.check(
                        direction="inbound",
                        source_id=self.source_id,
                        bot_id=self.bot_id,
                        subject_id=message.sender_id,
                        operation_id=message.message_id,
                    )
                    limited = not result.allowed
                    if limited:
                        event = session.get(InboxEvent, event_id)
                        if event is None:
                            raise RuntimeError("Запись inbox не найдена после вставки")
                        event.reply_text = "Слишком много сообщений. Попробуйте позже."
                if (
                    event_id is not None
                    and not limited
                    and self.campaign_id is not None
                    and message.reply_text is not None
                    and message.media_count <= 1
                ):
                    event = session.get(InboxEvent, event_id)
                    if event is None:
                        raise RuntimeError("Запись inbox не найдена после вставки")
                    event.reply_text = process_message(session, event, self.campaign_id)
                    session.flush()
                if event_id is not None and message.reply_text is not None:
                    session.add(ReplyOutbox(event_id=event_id))
            cursor.marker = next_marker

    def pending_reply(self, event_id: UUID) -> PendingReply | None:
        """Inspect an eligible recipient without claiming the external send."""
        with Session(self.engine) as session:
            event = session.execute(
                select(InboxEvent).where(
                    InboxEvent.id == event_id,
                    InboxEvent.source_id == self.source_id,
                    InboxEvent.bot_id == self.bot_id,
                    InboxEvent.state == "pending",
                )
            ).scalar_one_or_none()
            if event is None:
                return None
            if event.chat_id is None or event.reply_text is None:
                raise RuntimeError("Неполные данные ответа в inbox")
            return PendingReply(event.id, event.chat_id, event.reply_text)

    def claim_reply(self, event_id: UUID | None = None) -> PendingReply | None:
        with Session(self.engine) as session, session.begin():
            event = session.execute(
                select(InboxEvent)
                .where(
                    InboxEvent.source_id == self.source_id,
                    InboxEvent.bot_id == self.bot_id,
                    InboxEvent.state == "pending",
                    InboxEvent.id == event_id if event_id else true(),
                )
                .order_by(InboxEvent.received_at, InboxEvent.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            ).scalar_one_or_none()
            if event is None:
                return None
            if event.chat_id is None or event.reply_text is None:
                raise RuntimeError("Неполные данные ответа в inbox")
            event.state = "sending"
            return PendingReply(event.id, event.chat_id, event.reply_text)

    def finish_reply(self, event_id: UUID, state: str) -> None:
        if state not in {"sent", "unknown"}:
            raise ValueError("Недопустимый результат отправки")
        with Session(self.engine) as session, session.begin():
            session.execute(
                update(InboxEvent)
                .where(
                    InboxEvent.id == event_id,
                    InboxEvent.source_id == self.source_id,
                    InboxEvent.bot_id == self.bot_id,
                    InboxEvent.state == "sending",
                )
                .values(state=state)
            )

    def unresolved_count(self) -> int:
        from sqlalchemy import func

        with Session(self.engine) as session:
            return session.execute(
                select(func.count())
                .select_from(InboxEvent)
                .where(
                    InboxEvent.source_id == self.source_id,
                    InboxEvent.bot_id == self.bot_id,
                    InboxEvent.state.in_(["sending", "unknown"]),
                )
            ).scalar_one()
