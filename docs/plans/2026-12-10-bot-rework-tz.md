# Доработка бота по ТЗ заказчика — Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Перестроить MAX-бота афиши Балашихи по ТЗ заказчика: двухветочная навигация (Соревнования / Физкультура для всех), статусы жизненного цикла событий, регулярные события с календарём проведения и отменой/переносом отдельных дат, редактируемые инфо-страницы (ГТО, катки), служебные сценарии (вопрос организаторам, фидбек после события, поиск по дате).

**Architecture:** FastAPI + PostgreSQL + Jinja2 (server-rendered admin), MAX-бот на inline-кнопках, worker для напоминаний/генерации повторов. Админка — единственный источник данных (импорт из Google Sheets выключен, уже сделано). Изменения схемы БД через idempotent DDL в `init_db` (миграционного фреймворка нет). Все новые выборки для бота фильтруют по `status`/`deleted_at`.

**Tech Stack:** Python 3.13, FastAPI, SQLAlchemy async, PostgreSQL (prod) / SQLite (tests), MAX Bot API, pytest.

**Verified decisions (user-confirmed 2026-12-10):**
- Импорт из Google Sheets выключен и скрыт (уже сделано, commit pending).
- Статусы: полный жизненный цикл `draft → announced → registration → ongoing → results → archive` + отдельный `cancelled`. Внимание: пользователь подтвердил «Полный жизненный цикл». Карточка меняется при переходе, не создаётся новая.
- Отменённое событие остаётся в БД, помечается «отменено», из афиши скрывается.
- Поиск «рядом»: только по дате (период уже есть), «место» во вторую очередь.
- Регулярные события: одно событие + календарь повторов; конкретная дата может отменяться/переноситься; уведомления об изменении/отмене конкретных дат.
- ГТО и катки — редактируемые инфо-страницы.
- «Отслеживать» регулярной серии = уведомления об изменениях расписания (вариант А), напоминания ставятся на конкретные даты.

**Test command:** `cd /Users/alt3rmann/develop/balashiha && env -u PYTHONPATH .venv/bin/python -m pytest -q` (env -u PYTHONPATH обязателен).

---

## Phase 1: Event statuses (life cycle)

**Objective:** enum-статус события вместо пары `is_active`/`is_cancelled`; бот показывает только видимые статусы, админка управляет переходами.

Statuses (model `EventStatus`):
- `draft` — черновик, не в боте
- `announced` — анонс, в боте
- `registration` — регистрация открыта, в боте (пометка в карточке)
- `ongoing` — идёт, в боте (пометка)
- `results` — итоги, в боте не показывается в афише, но доступно по прямой ссылке/в отслеживаемом
- `archive` — архив, не в боте
- `cancelled` — отменено, не в боте, подписчики уведомлены

Visible-in-afisha statuses: `announced`, `registration`, `ongoing`. `VISIBLE_STATUSES = ("announced", "registration", "ongoing")`.

### Task 1.1: EventStatus enum + column + backfill in init_db

**Files:**
- Modify: `app/models.py` — add `EventStatus` str-enum, `Event.status` column (`Enum(EventStatus)`, default `announced`, index=True).
- Modify: `app/db.py` — in `init_db` idempotent DDL: `ALTER TABLE events ADD COLUMN IF NOT EXISTS status VARCHAR(20)`; backfill: `is_cancelled=1 → 'cancelled'`, `is_active=1 → 'announced'`, `is_active=0 → 'draft'` WHERE status IS NULL; then `UPDATE ... SET status='announced' WHERE status IS NULL` safety net.

Backfill SQL (run inside init_db after create_all):

```sql
ALTER TABLE events ADD COLUMN IF NOT EXISTS status VARCHAR(20);
UPDATE events SET status='cancelled' WHERE status IS NULL AND is_cancelled IS TRUE;
UPDATE events SET status='announced' WHERE status IS NULL AND is_active IS TRUE;
UPDATE events SET status='draft' WHERE status IS NULL;
CREATE INDEX IF NOT EXISTS ix_events_status ON events(status);
```

Note: existing SQLite test DBs may lack the column; tests use fresh `create_all` per session, so the enum column comes from the model. For prod PG the DDL above is the migration. Do NOT drop `is_active`/`is_cancelled` columns yet — keep them in sync during transition (write both), remove in Phase 6 cleanup.

**Step 1 — failing test** `tests/test_statuses.py`:

```python
async def test_event_has_status_default_announced(session):
    ev = Event(source="admin", external_id="x1", title="T", starts_at=datetime.now(timezone.utc))
    session.add(ev)
    await session.commit()
    assert ev.status == EventStatus.announced
```

**Step 2:** run `env -u PYTHONPATH .venv/bin/python -m pytest tests/test_statuses.py -x -q` → FAIL (no attribute).

**Step 3:** implement model + init_db DDL.

**Step 4:** run test → PASS. Run full suite — expect failures in queries still using `is_active` only; that's fine, next tasks fix.

**Step 5:** commit `feat: event life-cycle status column with backfill`.

### Task 1.2: Centralize bot visibility filter

**Files:**
- Modify: `app/services/events.py` — add `VISIBLE_STATUSES` constant, helper `visible_events_clause()` returning `(Event.status.in_(VISIBLE_STATUSES), Event.deleted_at.is_(None))`; apply in `list_events_filtered`, `count_events_filtered`, `list_categories`.
- Keep `is_active` writes in sync: admin form checkbox «Опубликовано» now maps to status draft/announced toggle (Task 1.4); importer path writes status directly.

Rule: EVERY bot-facing query (`list_events_filtered`, `count_events_filtered`, `list_categories`, `get_event` for card rendering in bot context, favorites list, broadcast audiences) must exclude non-visible statuses and trashed rows. Broadcast audiences (`services/broadcast.event_audience`) check `visible` too — cancelled/draft events must not notify.

**Step 1 — test:** draft event does not appear in `list_events_filtered`, announced does; cancelled does not.

**Step 2-5:** TDD cycle, commit `feat: status-based visibility in bot queries`.

### Task 1.3: Status transitions + auto-archive

**Files:**
- Modify: `app/services/events.py` — `async def transition_status(session, ev, new_status)` guard: legal transitions only; auto-rules.
- Modify: `worker.py` — hourly slow lane: events past `ends_at`/`starts_at` in `announced/registration/ongoing` move to `archive` (auto). `ongoing` requires manual move to `results` first? Decision: auto-archive anything past end+24h regardless, EXCEPT cancelled/draft. `results` is a manual status the admin sets when publishing outcomes; results events stay visible-by-link for 30 days then auto-archive.

Transition table (legal):
```
draft → announced, cancelled
announced → registration, cancelled, archive
registration → ongoing, cancelled, archive
ongoing → results, archive
results → archive
cancelled → (terminal, only trash/restore)
archive → (terminal)
```

**Step 1 — tests:** legal/illegal transitions; auto-archive moves past events; cancelled never auto-moves.

**Step 5:** commit `feat: status transitions and auto-archive`.

### Task 1.4: Admin status control

**Files:**
- Modify: `app/admin_templates/event_form.html` — replace «Опубликовано» checkbox semantics: add status selector (select with the 7 statuses, Russian labels). Keep `is_active` hidden sync: published-ish statuses → is_active=True.
- Modify: `app/admin.py` — `_form_to_fields` parses `status`; `event_update` on transition to `cancelled` triggers cancel-flow (reminders cancelled; notification NOT auto — separate button as today); on transition into visible from non-visible triggers `notify_new_events` (existing `_notify_new_if_visible` logic, adapted).
- Modify: `app/admin_templates/events_list.html` — status column shows life-cycle status badge instead of «в боте/скрыто».

**Step 1 — tests:** POST edit with status=cancelled cancels pending reminders; form renders status select with `name="status"` (there is an existing test harness checking name= attributes — keep it passing).

**Step 5:** commit `feat: admin status lifecycle control`.

---

## Phase 2: Event types, blocks, format field

**Objective:** events split into competitions vs mass-culture events, with sub-blocks for the физкультура branch.

### Task 2.1: event_type + block + format columns

**Files:**
- Modify: `app/models.py`:
  - `event_type: Mapped[str]` — `competition` | `mass`, default `competition`, index.
  - `block: Mapped[str | None]` — for mass: `parks` | `grounds` | `ice` | `longevity` | `mass_events` | `gto`(not an event, see info pages — gto events are rare, but allow). NULL for competitions.
  - `format: Mapped[str | None]` — `личный` | `командный` | free short string (datalist), nullable.
- `init_db` DDL: add columns idempotently; backfill `event_type='competition'` for existing rows? Careful: existing events are mixed. Backfill rule: all existing → `event_type='mass', block='mass_events'` is wrong too. Decision: existing rows get `event_type='competition'` ONLY if… honestly: backfill all existing as `mass`+`mass_events` is safer because most current events are народные. Better: leave existing rows `event_type='mass', block=NULL` and let admin reclassify; document in admin hint. Pick: backfill `mass`/NULL, admin reclassifies competitions manually (there are few dozen events max).

**Tests:** columns exist, defaults, DDL idempotent (run init_db twice).

Commit `feat: event_type/block/format fields`.

### Task 2.2: Admin form fields

Type selector (Соревнование / Массовое мероприятие), block selector (appears for mass; static list with Russian labels), format input with datalist (личный/командный/смешанный). Validation: block required when type=mass AND the event belongs in one of the four блока; actually mass_events is itself a block choice — «Массовые мероприятия» — so block is required for mass, forbidden/ignored for competition.

**Tests:** form renders `name="event_type"`, `name="block"`, `name="format"`; POST validates block requirement.

Commit `feat: admin form type/block/format`.

### Task 2.3: Bot queries accept type/block filters

`list_events_filtered(..., event_type=None, block=None)` — additive optional params; sport_match/categories listing scoped per branch later in Phase 4 (categories list for participant flow = categories of competition events only).

**Tests:** filtered listing by type/block.

Commit `feat: type/block query filters`.

---

## Phase 3: Recurring events (occurrences)

**Objective:** one event + calendar of occurrences; per-date cancel/move; notifications per date.

### Task 3.1: Occurrence model + recurrence fields on Event

**Files:**
- Modify: `app/models.py`:

```python
class OccurrenceStatus(str, enum.Enum):
    scheduled = "scheduled"
    cancelled = "cancelled"
    moved = "moved"

class EventOccurrence(Base):
    __tablename__ = "event_occurrences"
    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=_uuid)
    event_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("events.id", ondelete="CASCADE"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[OccurrenceStatus] = mapped_column(Enum(OccurrenceStatus), default=OccurrenceStatus.scheduled)
    moved_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)  # причина отмены/переноса
    manual_edits: Mapped[bool] = mapped_column(Boolean, default=False)  # admin touched — regenerate skips
    created_at: Mapped[datetime] = ...
    __table_args__ = (UniqueConstraint("event_id", "starts_at", name="uq_occ_event_start"),)
```

Event recurrence fields:
```python
recurrence_kind: Mapped[str] = mapped_column(String(20), default="none")  # none|weekly|manual
recurrence_days: Mapped[str | None] = mapped_column(String(50), nullable=True)  # "mon,thu,sat"
recurrence_until: Mapped[datetime | None]  # date, nullable = бессрочно
duration_minutes: Mapped[int | None]  # applied to generated occurrences
```

Note: for non-recurring events `starts_at` on Event stays the truth and NO occurrence rows are created — all existing logic untouched. For recurring events, Event.starts_at = first occurrence time (kept in sync for sorting/compat), real truth is occurrences.

**Tests:** model + DDL idempotent.

Commit `feat: occurrence model and recurrence fields`.

### Task 3.2: Generation service

**Files:**
- Create: `app/services/recurrence.py`:

```python
GENERATION_HORIZON_WEEKS = 8

async def generate_occurrences(session, event) -> int:
    """Materialize occurrences from recurrence_kind/days up to horizon.
    Weekly: for each weekday in recurrence_days, generate dates from max(today, starts_at date) to horizon or recurrence_until.
    Manual: recurrence-driven rows are NOT auto-generated (admin picks dates explicitly, they are created as rows at save time).
    Skip dates already present (unique constraint), never touch manual_edits rows.
    Returns count created."""

async def regenerate_future(session, event) -> None:
    """On series edit: delete future scheduled non-manual rows, regenerate.
    Cancelled/moved/manual rows survive."""

async def rolling_extend(session) -> int:
    """Worker hourly: for each recurring published event, extend horizon."""
```

Time-of-day: occurrence time = time component of Event.starts_at, dates roll over weekdays. Duration: ends_at = starts_at + duration_minutes when set.

**Tests (TDD, key cases):**
- weekly mon+sat, horizon 8 weeks → correct count, correct weekdays, correct time-of-day (MSK!).
- regeneration keeps cancelled/manual rows, replaces scheduled.
- past occurrences never regenerated/deleted.
- DST: MSK has no DST, but store tz-aware UTC.
- recurrence_until stops generation.

Commit `feat: occurrence generation service`.

### Task 3.3: Per-date cancel/move + notifications

**Files:**
- Modify: `app/services/recurrence.py` — `async def cancel_occurrence(session, occ, note)`, `move_occurrence(session, occ, new_start, note)`:
  - cancel: status→cancelled, note saved; cancel pending reminders WHERE occurrence_id=occ.id; return audience user list for notification.
  - move: moved_from=old starts_at, starts_at=new, status=moved, manual_edits=True; existing reminders on the occurrence stay (they fire relative to new time — recompute fire_at! recompute from new starts_at per lead) — decision: recompute reminder fire_at, user already asked to be reminded about this session, moving keeps that intent. Notification about the move is sent separately by admin action.
- Modify: `app/models.py` — `Reminder.occurrence_id` nullable FK; `NotificationLog.occurrence_id` nullable, extend unique key `(event_id, user_id, kind, occurrence_id)` — drop+recreate constraint in init_db (project already does drop+add constraint pattern).
- Modify: `app/services/broadcast.py` — `deliver(...)` and `event_audience(...)` gain optional `occurrence` scoping: occurrence audience = users with reminder/tracking on this occurrence + series trackers (favorites on parent event). Dedup key includes occurrence.

**Tests:**
- cancel_occurrence cancels only that occurrence's reminders (others survive).
- move recomputes fire_at.
- notification dedup: same event, different occurrence → both delivered; same occurrence twice → once.

Commit `feat: per-date cancel/move with notifications`.

### Task 3.4: Admin UI for recurrence

**Files:**
- Modify: `event_form.html` + `admin.py` — recurrence block: select нет/еженедельно/вручную; weekly → weekday checkboxes + until date; manual → multi-date picker (input type=date with «добавить дату» JS appending hidden inputs `manual_dates`). Duration input. On save: parse + `regenerate_future`.
- Create occurrence manager section on edit page: table of upcoming occurrences (date, status, note) with per-row forms: перенести (datetime-local + причина), отменить (причина), восстановить; each form posts to `/admin/events/{id}/occurrences/{occ_id}/{action}`; after action redirect back with anchor (existing anchor pattern). Notification sending: separate explicit button per row «Разослать уведомление» rendered after a cancel/move (pattern of existing notify-change/notify-cancel: pure broadcast, deduped).
- `data-confirm-title`/`data-confirm-ok` on every form (existing confirm component requirement).

**Tests:** form fields have names; cancel endpoint cancels; restore endpoint restores; move validates new time in future-ish (allow past with warning? no — validate not-in-past); notification endpoint dedups.

Commit `feat: admin recurrence UI`.

### Task 3.5: Worker rolling generation

**Files:** `worker.py` — in slow lane (hourly): `await rolling_extend(session)`. Also `init_db` already shared.

**Test:** integration-ish unit test on service level (worker wiring is thin).

Commit `feat: worker rolling occurrence generation`.

---

## Phase 4: Info pages (ГТО, катки, Красная машина)

### Task 4.1: InfoPage model + CRUD admin

```python
class InfoPage(Base):
    __tablename__ = "info_pages"
    id, slug (unique, e.g. "gto", "ice-red-machine", "ice-pestovo-booking", "ice-arena"),
    title, body (Text, markdown-ish plain text with newlines),
    links (JSON text: list of {label, url}),
    is_active bool, updated_at
```

Admin: new sidebar item «Страницы», list + edit form (title, body textarea, repeatable link rows label+url, active checkbox). No free creation of slugs in MVP: slugs seeded by migration for the 4 known pages; admin edits content only. Seeding in init_db: INSERT IF NOT EXISTS 4 pages with placeholder bodies (actual text from ТЗ for Красная машина/каток/Арена — take verbatim from ТЗ doc).

**Tests:** seeding idempotent, CRUD edit saves.

Commit `feat: info pages model and admin CRUD`.

### Task 4.2: Red-machine link-change tracking

`info_pages` gain nothing; instead track subscriptions: reuse existing `Favorite`-like mechanism? Cleaner: new table `page_subscriptions` (user_id, slug, unique). Bot «Отслеживать» button on the red-machine page toggles it. Admin edit form for that page: when links/body change, button «Разослать обновление подписчикам» — explicit, dedup per (slug,user,date-of-change)? Dedup: simplest — use notification_log-like table `page_notification_log(user_id, slug, page_updated_at)` or just send on explicit click without dedup but flash count. Decision: explicit click sends to all current subscribers, no dedup needed because sending is manual and rare; log row per send for audit.

**Tests:** subscribe/unsubscribe; notify sends to subscribers only.

Commit `feat: red-machine page change notifications`.

### Task 4.3: Bot rendering of info pages

Bot screen builder: `info_page_view(page)` — title, body (trimmed to TEXT_LIMIT), links as text lines (MAX has no URL buttons per current usage — check: does MAX support link buttons? Current codebase uses only callback buttons and inline URLs in text; keep links in text), buttons: отслеживать (only red-machine), назад/меню.

**Tests:** pure-render unit test.

Commit `feat: bot info page rendering`.

---

## Phase 5: Bot navigation tree

**Objective:** the двухветочная навигация. Biggest bot-side change. All navigation state in callback payloads (no server-side session state — current design is stateless, keep it).

Payload grammar additions (keep <=64 chars):

```
menu                        главное меню (новое)
comp                        ветка соревнования → вопрос участник/зритель
comp:role:p                 участник → выбор вида спорта (категории competition)
comp:role:z                 зритель → афиша соревнований (все виды)
mass                        ветка физкультура → 4 блока
mass:gto                    инфо-страница ГТО
mass:sched                  системное расписание → подразделы
mass:sched:parks            перечень парков
mass:sched:grounds          адреса площадок
mass:sched:ice              катки → 3 карточки
mass:events                 афиша массовых мероприятий (месяц, фильтр по виду спорта)
mass:long                   активное долголетие → виды спорта
pg:<slug>                   инфо-страница по slug
occrem:<occ_id>             напомнить про конкретную дату
```

Назад/домой: since payloads are stateless, «назад» is a fixed payload per screen (each screen knows its parent) — simplest correct approach, no stack needed: tree depth is bounded (max 3-4 levels) and each level has exactly one parent. ТЗ requires «назад»/«домой» everywhere — parent payload + menu.

### Task 5.1: New main menu + branch screens

**Files:** `app/bot/ui.py` — `main_menu()` rewritten: buttons [🏆 Соревнования][🤸 Физкультура для всех] / [🔔 Отслеживаемое][❓ Помощь]. New screens: `competition_role_view()`, `mass_blocks_view()`, `mass_sched_view()`, `longevity_sports_view()`, park/ground pickers (data-driven: distinct locations of events in that block).

**Tests:** render tests — buttons exist, payloads correct, «назад» targets right parent.

Commit `feat: navigation tree screens`.

### Task 5.2: Handler routing + scoped afisha

**Files:** `app/bot/handler.py` — new actions dispatch. `_events_screen` gains `event_type`/`block` scoping. Participant flow: category picker listing only competition categories → afisha filtered. Viewer flow: afisha all competitions. Mass events: afisha block=mass_events period default month with sport filter (ТЗ: «Оставить фильтр по виду спорта»).

Longevity flow: pick sport (скандинавская ходьба/дыхательная гимнастика/лыжные гонки — but data-driven: categories existing among block=longevity events) → list of occurrences-schedule → card per date.

**Key design point — recurring events in afisha:** afisha rows must show next occurrence date, not Event.starts_at. Implementation: `list_events_filtered` for recurring events joins nearest future occurrence; simplest correct approach in MVP: after fetching events, for recurring ones compute next occurrence via small query per event (N small, fine) — display-only concern, sorting approximate. Filter by period: recurring event matches period if ANY future occurrence in period. Acceptable approximation: check next occurrence only.

**Tests:** participant flow shows only competitions; mass afisha only mass_events; park picker lists only locations having parks-events.

Commit `feat: navigation routing and scoped afisha`.

### Task 5.3: Event card upgrades

**Files:** `ui.event_card`:
- status badge line when регистрация/идёт («🟢 Регистрация открыта», «▶️ Идёт»).
- `format` line when set.
- recurring: расписание block — next 5 occurrences with status marks (❌ отменено / 🔁 перенесено с ...), each scheduled date row gets its own «🔔» reminder button `occrem:<id>` (compact: one row of small buttons aligned by index, or one button per row «🔔 14.12»); series «Отслеживать» semantics = change-notifications only (variant A): text adjusted «пришлю изменения расписания».
- cancelled occurrences visible with пометка (per ТЗ rationale).
- ТЗ: системные кнопки «назад», «домой», «отслеживать» везде.

**Tests:** recurring card shows schedule; occurrence reminder button payload; status lines.

Commit `feat: event card recurrence schedule and statuses`.

### Task 5.4: Occurrence reminders wiring

`occrem:<occ_id>` → creates reminders per configured leads for that occurrence+user; toggle off if exists. Reminder delivery worker: occurrence reminders fetch occurrence (not event) time; skip/mark-sent when occurrence cancelled (already cancelled at cancel time, double safety).

`reminder` fire recompute on move — done in 3.3.

**Tests:** create/toggle; delivery uses occurrence time; cancelled occurrence → no send.

Commit `feat: occurrence reminders`.

### Task 5.5: Free-text sport recognition per branch

Existing free-text sport matching continues to work globally; within participant branch text input isn't expected (buttons only) — no change needed except: categories recognized search should prefer competition events when user typed sport inside competition context — no context available in stateless design for free text. Keep global behavior (documented limitation).

Commit none (docs note in AGENTS.md/skill).

---

## Phase 6: Service scenarios

### Task 6.1: Search by date

Already exists via period filter (сегодня/завтра/неделя/месяц). ТЗ «что будет в эти выходные» — add period option «выходные» (upcoming Sat+Sun): code `we` in PERIOD_CODES. Implement in period→date-range mapping.

**Tests:** weekend period bounds correct on various weekdays.

Commit `feat: weekend period filter`.

### Task 6.2: Question-to-organizer flow

Bot: «❓ Вопрос организаторам» in help/menu. Stateless bot → need multi-step input: user taps button, bot says «напиши вопрос одним сообщением», sets pending flag. Pending state: new table or reuse settings? Small `user_states` table (user_id, state, payload, expires). When next text arrives and state=awaiting_question → save `organizer_questions` row (user, text, contact optional — user profile name/username auto), confirm, clear state. Admin: sidebar «Вопросы» list with statuses new/answered; notification to admin: flash on admin pages + optional Telegram notify via existing notify bot? Keep MVP: admin sees in sidebar with counter badge.

**Tests:** state machine unit tests; question saved; admin list renders.

Commit `feat: organizer question inbox`.

### Task 6.3: Post-event feedback

Table `event_feedback` (user, event, rating up/down, comment nullable, created). Worker: after event ends (+3h grace), send one feedback request to trackers (who had favorite/reminder), buttons «👍 понравилось / 👎 не очень» payload `fb:<event_ref>:up|down`; after rating bot asks «комментарий?» via user_states (optional, skip-able with button «пропустить»). Dedup: one feedback per user+event (unique).

**Tests:** request sent once (dedup on re-run), rating saved, comment flow.

Commit `feat: post-event feedback`.

### Task 6.4: reminder_leads add 2h default

`DEFAULT_REMINDER_LEADS = [24, 12]` → `[24, 2]`? ТЗ «за день / за 2 часа». Existing setting in prod DB overrides default — must update prod setting row post-deploy (manual admin action documented) or change default AND note. Decision: default becomes 24,2; prod row updated through admin UI once.

Commit `feat: default reminder leads 24,2`.

### Task 6.5: Cleanup — drop is_active/is_cancelled dual-write

After all consumers migrated: remove dual-write, keep columns (harmless) but stop reading. Actually simpler: keep dual-write forever as derived (`is_active = status in visible`) — zero risk. Decision: keep as derived compatibility, document. No task needed beyond a comment. SKIP as separate task.

---

## Phase 7: Final integration

- Full pytest run.
- Manual smoke checklist on staging/prod: create recurring event in admin → occurrences appear → cancel one date → notification button → bot shows расписание → occrem reminder fires (short lead test).
- Update `balashiha-afisha` skill: navigation tree, statuses, recurrence mechanics, info pages.
- Deploy via Coolify, verify containers fresh (`docker ps`), smoke bot.

## Dependency order for kanban/subagents

```
Phase 1 (statuses) ─┐
Phase 2 (types)     ├─→ Phase 3 (recurrence) ─→ Phase 5 (navigation) ─→ Phase 6 (services) ─→ Phase 7
Phase 4 (info pages)┘         (4 independent of 1-3, can parallel)
```

Practically: 1 → 2 → 3 strictly sequential (all touch Event model/init_db — parallel = merge hell). 4 can parallel with 3. 5 needs 1+2+3. 6 needs 5. Estimated: Phase1 ~1 day, Phase2 ~0.5, Phase3 ~2, Phase4 ~1, Phase5 ~2, Phase6 ~1.5, Phase7 ~0.5. Total ≈ 8.5 дней.
