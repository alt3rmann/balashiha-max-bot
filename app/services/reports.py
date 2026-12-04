import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ErrorReport, User


async def add_error_report(
    session: AsyncSession,
    user: User,
    text: str,
    event_id: uuid.UUID | str | None = None,
) -> ErrorReport:
    report = ErrorReport(
        user_id=user.id,
        event_id=uuid.UUID(str(event_id)) if event_id else None,
        text=text.strip(),
    )
    session.add(report)
    await session.commit()
    await session.refresh(report)
    return report
