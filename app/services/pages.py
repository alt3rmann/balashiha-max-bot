"""Info pages: seeding, lookups, subscriptions, manual subscriber broadcast.

Seeded content comes verbatim from the customer ТЗ (чат-бот тз.docx):
registration links for «Красная машина ДВОР» rotate every week, so the seed
keeps explicit placeholder entries the admin replaces in the edit form.
"""
import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, InfoPage, PageNotificationLog, PageSubscription, User
from .events import block_matches_clause, visible_events_clause
from .recurrence import is_recurring, upcoming_occurrences

logger = logging.getLogger(__name__)

RED_MACHINE_SLUG = "ice-red-machine"

_RED_MACHINE_BODY = """🚨«КРАСНАЯ МАШИНА ДВОР» — ПРИСОЕДИНЯЙСЯ!

РЕГИСТРАЦИЯ ОТКРЫТА! Хоккей во дворах ждёт своих участников!
Проект «Красная Машина ДВОР» снова в Балашихе, на катке в Пестовском парке! Выходите на лёд вместе с нами!
📍 Балашиха, Пестовский парк
👦 Хоккейные тренировки для детей от 5 до 14 лет
Учим кататься, работать с клюшкой и шайбой, играть в команде и получать удовольствие от хоккея!
Тренировки проходят под руководством тренеров
🏒Федерации хоккея России и школы 🚘 «Красная Машина Юниор»
в рамках национальной программы «Красная машина».
📍 Где: Пестовский парк
📅 Когда: суббота, воскресенье с 10:00 до 11:30
🎒 Что взять с собой:
— согласие от родителей
🏒 На время тренировки предоставляется экипировка:
— тренировочный свитер
— коньки
— клюшку
— шлем
— защиту локтей и коленей
☕️ После каждой тренировки горячий чай и вкусное угощение для всех участников!
❗️ Важно:
На тренировку обязательна предварительная регистрация — количество мест ограничено.

Присоединяйтесь! Выходите во двор и становитесь частью «Красной Машины»!
До встречи на коробке!"""

_PESTOVO_BODY = """Открытие катка - 1 декабря 2026 г.
Каток в Пестовском парке - место для активного, современного и комфортного отдыха! Покрытие катка - искусственный лед, поэтому кататься можно даже при плюсовых температурах. Каток оборудован теплой раздевалкой.
Перейди по ссылке и забронируй удобное для тебя время:
Бронирование доступно за 24 часа и в течение 20 минут после начала сеанса. Проводите время активно! Ждем вас на катке!"""

_ARENA_BODY = """Массовые катания в Ледовом дворце «Арена «Балашиха» им. Ю. Е. Ляпкина (адрес: г. Балашиха, ул. Парковая, 2) проходят на Малой (тренировочной) арене по выходным дням (суббота и воскресенье).
Чтобы ознакомиться с актуальным расписанием и записаться на массовое катание, пройди по ссылке:
 Стоимость: 300₽/сеанс
Дети до 6 лет бесплатно, в сопровождение взрослого(билет для сопровождающего — 100₽)
Прокат коньков: 200₽/сеанс (обращаем ваше внимание, что прокат коньков возможен только при предоставлении оригинала документов на весь сеанс: СНИЛС/ИНН/водительское удостоверение/военный билет, или залог в размере 2000₽)
К льготным категориям относятся: студенты, школьники, пенсионеры, многодетные семьи, участники боевых действий. (Стоимость льготного билета — 250₽)"""

_GTO_BODY = """Информация о записи на сдачу нормативов ГТО.

Расписание и адреса площадок ВФСК ГТО — по ссылке ниже.

Нормативы ГТО по возрастам и ступеням — на официальном сайте ГТО."""

SEED_PAGES: list[dict] = [
    {
        "slug": "gto",
        "title": "ГТО",
        "body": _GTO_BODY,
        "links": [
            {
                "label": "Расписание и адреса площадок ВФСК ГТО",
                "url": "https://gto-balashikha.ru/raspisaniye-i-adresa-ploshchadok-vfsk-gto",
            },
            {"label": "Нормативы ГТО", "url": "https://www.gto.ru/normativy/"},
        ],
    },
    {
        "slug": RED_MACHINE_SLUG,
        "title": "Красная машина ДВОР",
        "body": _RED_MACHINE_BODY,
        "links": [
            {"label": "Ссылка для регистрации на субботу", "url": "https://placeholder.example/registration-saturday"},
            {"label": "Ссылка для регистрации на воскресенье", "url": "https://placeholder.example/registration-sunday"},
        ],
    },
    {
        "slug": "ice-pestovo-booking",
        "title": "Бронирование катка в Пестовском парке",
        "body": _PESTOVO_BODY,
        "links": [
            {
                "label": "Забронировать время на катке",
                "url": "https://sport.mosreg.ru/ice-rinks/29ad9a19-3087-4030-b936-0f85860caadb",
            },
        ],
    },
    {
        "slug": "ice-arena",
        "title": "Массовые катания «Арена Балашиха»",
        "body": _ARENA_BODY,
        "links": [
            {
                "label": "Расписание и запись на массовое катание",
                "url": "https://n1930301.yclients.com/company/1700531/activity/select?o=act2026-12-10",
            },
        ],
    },
]


def parse_links(page: InfoPage) -> list[dict]:
    """Decode the JSON links list, tolerant to admin-entered garbage."""
    try:
        data = json.loads(page.links or "[]")
    except (TypeError, ValueError):
        return []
    return [l for l in data if isinstance(l, dict) and l.get("url")]


async def seed_info_pages(session: AsyncSession) -> int:
    """INSERT-if-missing the 4 known pages. Idempotent: rows that exist
    (possibly admin-edited) are never overwritten. Returns rows created."""
    existing = set((await session.execute(select(InfoPage.slug))).scalars().all())
    created = 0
    for seed in SEED_PAGES:
        if seed["slug"] in existing:
            continue
        session.add(InfoPage(
            slug=seed["slug"], title=seed["title"], body=seed["body"],
            links=json.dumps(seed["links"], ensure_ascii=False),
        ))
        created += 1
    if created:
        await session.commit()
    return created


async def get_page_by_slug(session: AsyncSession, slug: str) -> InfoPage | None:
    return (await session.execute(
        select(InfoPage).where(InfoPage.slug == slug, InfoPage.is_active == True)  # noqa: E712
    )).scalar_one_or_none()


async def is_page_subscribed(session: AsyncSession, user: User, slug: str) -> bool:
    row = (await session.execute(
        select(PageSubscription).where(
            PageSubscription.user_id == user.id, PageSubscription.slug == slug)
    )).scalar_one_or_none()
    return row is not None


async def toggle_page_subscription(session: AsyncSession, user: User, slug: str) -> bool:
    """Subscribe if absent, unsubscribe if present. Returns the new state."""
    row = (await session.execute(
        select(PageSubscription).where(
            PageSubscription.user_id == user.id, PageSubscription.slug == slug)
    )).scalar_one_or_none()
    if row is not None:
        await session.delete(row)
        await session.commit()
        return False
    session.add(PageSubscription(user_id=user.id, slug=slug))
    await session.commit()
    return True


async def list_page_subscribers(session: AsyncSession, slug: str) -> list[User]:
    return list((await session.execute(
        select(User).join(PageSubscription, PageSubscription.user_id == User.id)
        .where(PageSubscription.slug == slug, User.is_active == True)  # noqa: E712
    )).scalars())


async def list_red_machine_events(session: AsyncSession) -> list[tuple[datetime, Event]]:
    """Next sessions of the named program, not the entire ice block."""
    now = datetime.now(timezone.utc)
    stmt = (
        select(Event)
        .where(*visible_events_clause(), Event.event_type == "mass", block_matches_clause("ice"))
    )
    sessions = []
    for event in (await session.execute(stmt)).scalars():
        if "красная машина" not in " ".join(event.title.casefold().split()):
            continue
        if is_recurring(event):
            for occurrence in await upcoming_occurrences(session, event, now=now):
                if occurrence.status != "cancelled":
                    sessions.append((occurrence.starts_at, event))
        elif (event.starts_at.replace(tzinfo=event.starts_at.tzinfo or timezone.utc)) > now:
            sessions.append((event.starts_at, event))
    sessions.sort(key=lambda item: item[0].replace(tzinfo=item[0].tzinfo or timezone.utc))
    return sessions[:5]


def page_update_text(page: InfoPage) -> str:
    """Broadcast text: fixed header + the page's current links (the part that
    actually rotates week to week)."""
    lines = [f"Обновление: {page.title}", ""]
    for link in published_page_links(page):
        lines.append(f"🔗 {link.get('label') or 'Ссылка'}: {link['url']}")
    return "\n".join(lines)


def published_page_links(page: InfoPage) -> list[dict]:
    """Keep editable registration placeholders out of public messages."""
    return [link for link in parse_links(page)
            if isinstance(link['url'], str)
            and not (page.slug == RED_MACHINE_SLUG and link['url'].startswith('https://placeholder.example/'))]


async def notify_page_subscribers(session: AsyncSession, client, slug: str) -> tuple[int, int]:
    """Manual admin-triggered broadcast to the page's subscribers.

    No dedup by design (sending is explicit and rare); every successful
    delivery is written to page_notification_log for audit.
    """
    page = (await session.execute(select(InfoPage).where(InfoPage.slug == slug))).scalar_one_or_none()
    if page is None:
        return 0, 0
    users = await list_page_subscribers(session, slug)
    text = page_update_text(page)
    from ..bot.ui import cb, keyboard

    attachments = keyboard(
        [cb("📄 Открыть страницу", f"pg:{slug}")],
        [cb("🏠 Главное меню", "menu")],
    )
    sent = failed = 0
    for user in users:
        try:
            await client.send_message(user_id=user.max_user_id, text=text, attachments=attachments)
        except Exception:
            failed += 1
            logger.exception("page notify %s to %s failed", slug, user.max_user_id)
            continue
        try:
            session.add(PageNotificationLog(user_id=user.id, slug=slug))
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("page notification log write failed for user %s", user.max_user_id)
        sent += 1
    return sent, failed
