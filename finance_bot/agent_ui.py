"""Conversational entry points. The model proposes actions; callbacks authorize writes."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from finance_bot.analytics import match_analytics_label
from finance_bot.gigachat import GigaChat, ModelError
from finance_bot.sheets import CategoryOption, SheetsError, TransactionNotWrittenError
from finance_bot.v2_sheets import TaxonomyChangedError

_SESSION = "finance_agent_session"
_TTL = 30 * 60
_DAY = re.compile(
    r"\b(?:сегодня|вчера|позавчера|завтра|число)\b|"
    r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./](?:0?[1-9]|1[0-2])(?:[./]\d{2,4})?(?!\d)|"
    r"\b\d{4}-\d{2}-\d{2}\b|"
    r"\b\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b",
    re.IGNORECASE,
)
_DATE_EDIT = re.compile(r"\b(?:дата|дату|датой|понедельник\w*|вторник\w*|среду|четверг\w*|пятниц\w*|суббот\w*|воскресень\w*)\b", re.IGNORECASE)
_CORRECTION = re.compile(r"^\s*(?:нет\b|уточнение\b|исправ\w*\b|поменя\w*\b|измени\w*\b|поставь\b)", re.IGNORECASE)
_ANALYTICS_QUERY = re.compile(r"\b(?:сколько|траты|расходы|доходы|аналитик\w*|потрат\w*)\b", re.IGNORECASE)
_DAILY_UNAVAILABLE = "Итоги за отдельный день пока недоступны. Могу показать расходы за месяц, выбранный в «Аналитике»."

_NEW_OPERATION = re.compile(r"^\s*(?:добавь|запиши|ещ[её]|новая операция)\b", re.IGNORECASE)
_AMOUNT_ONLY = re.compile(
    r"^(?:(?:ой|нет|уточнение)[,!:\s]+)?"
    r"(?:(?:исправь|поменяй|измени|обнови|поставь)\s+)?"
    r"(?:сумм[ау]\s*(?:на\s+|[:=]\s*)?)?"
    r"([0-9]{1,16}(?:[ \u00a0][0-9]{3})*)\s*(?:руб(?:ль|ля|лей)?\.?|₽)?[.!]?$",
    re.IGNORECASE,
)
_GREETING = re.compile(r"(?:привет(?:ик)?|здравствуй(?:те)?|добрый (?:день|вечер)|доброе утро)[!. ]*", re.IGNORECASE)
_CAPABILITIES = re.compile(r"что ты (?:можешь|умеешь)(?: делать)?[?!. ]*", re.IGNORECASE)
_CANCEL = re.compile(
    r"(?:отмен(?:а|и(?:\s+(?:(?:текущий\s+)?черновик|ввод|операцию))?)|"
    r"сбрось\s+(?:черновик|ввод)|забудь\s+(?:черновик|эту операцию))[!. ]*",
    re.IGNORECASE,
)
_DELETE_REQUEST = re.compile(r"\b(?:удал\w*|стереть|сотри)\s+(?:последн\w*\s+)?(?:операци\w*|трат\w*|запис\w*|транзакци\w*)\b", re.IGNORECASE)
_CATEGORY_ADMIN = re.compile(
    r"\b(?:переимен\w*|созда\w*|добав\w*|удал\w*|перенес\w*|деактив\w*|восстанов\w*)"
    r"\s+(?:(?:новую|эту)\s+)?(?:под)?категори[юий]\b", re.IGNORECASE,
)
_NOTE = re.compile(r"(?:^|[\s,])(?:примечание|комментарий)\s*[:=]\s*(.*)$", re.IGNORECASE | re.DOTALL)
_MUTATION_CLAIM = re.compile(r"\b(?:сохранил[аи]?|записал[аи]?|добавил[аи]?|удалил[аи]?|"
                             r"сохранен[аоы]?|записан[аоы]?|добавлен[аоы]?|удален[аоы]?)\b", re.IGNORECASE)


def _function(name, description, **fields):
    return {"name": name, "description": description, "parameters": {
        "type": "object", "properties": {
            key: {"type": kind} for key, kind in fields.items()
        },
    }}


_FUNCTIONS = [
    _function("draft", "Подготовить или исправить одну операцию. Передавай только явно новые поля. "
              "Дата ISO YYYY-MM-DD. Тип Расход или Доход. Сумма целыми рублями. "
              "category — подсказка о новой категории, подкатегории или назначении. "
              "new=true для отдельной новой операции, false для исправления или уточнения.",
              new="boolean", date="string", kind="string", amount="integer", category="string", note="string"),
    _function("recent", "Показать последние десять операций."),
    _function("analytics", "Сводка текущей книги или сумма категории. "
              "period YYYY-MM для запрошенного календарного месяца; пусто для периода книги. "
              "detail только для подкатегорий или их разбивки.",
              period="string", category="string", subcategory="string", detail="boolean"),
    _function("manual", "Направить в штатное меню для управления категориями, удаления "
              "операций или закрытия месяца.", menu="string"),
]
_PAIR = [_function("pair", "Выбрать индекс одной подходящей активной пары или 0 при неоднозначности.",
                   index="integer")]
_INSTRUCTION = (
    "Ты разговорный помощник FinanceBot. Отвечай кратко по-русски. "
    "Организуй действия только описанными функциями. Для сообщения о покупке или доходе "
    "используй draft, даже если поля неполные. Для правки текущего черновика меняй только "
    "запрошенные поля и передавай new=false; повтор имени зарплаты или покупки "
    "при уточнении суммы не означает новую операцию. Для исправлений не дублируй поля из черновика. "
    "Приветствие и вопрос о возможностях не относятся к предыдущей теме. "
    "Не обещай бюджетные советы или действия вне описанных функций. Не используй дату как примечание. "
    "Даты сегодня и вчера вычисляй по полю сегодня. Если дата не указана, "
    "оставь поле пустым. Для вопросов о книге всегда выбирай функцию, не придумывай цифры. "
    "Запись выполняется после нажатия кнопки владельцем. Никогда не утверждай, что уже "
    "сохранил, удалил или изменил данные. Для администрирования выбирай manual."
)


@dataclass
class Session:
    owner: int
    book: str
    expires: float
    fields: dict = field(default_factory=dict)
    pair: CategoryOption | None = None
    category_hint: str = ""
    confirmation: str = ""
    last_exchange: tuple[str, str] = ("", "")
    pending_analytics: dict = field(default_factory=dict)

    def reset_draft(self):
        self.fields.clear()
        self.pair = None
        self.category_hint = ""
        self.confirmation = ""


def _session(context, settings, owner):
    book = settings.spreadsheet_id_for_user(owner)
    session = context.user_data.get(_SESSION)
    if not session or (session.owner, session.book) != (owner, book) or session.expires <= monotonic():
        session = Session(owner, book, monotonic() + _TTL)
        context.user_data[_SESSION] = session
    return session


def _authorized(update, settings):
    user, chat, query = update.effective_user, update.effective_chat, update.callback_query
    return (settings.finance_agent_enabled and user is not None
            and user.id in settings.authorized_telegram_user_ids
            and chat is not None and chat.type == "private"
            and (query is None or query.from_user.id == user.id))


def _model(context, settings):
    data = context.application.bot_data
    if "finance_agent_model" not in data:
        data["finance_agent_model"] = GigaChat(settings)
    return data["finance_agent_model"]


def _string(args, key, limit=128):
    value = args.get(key, "")
    if not isinstance(value, str) or len(value) > limit:
        raise ModelError
    return value.strip()


async def _draft(session, store, model, text, args):
    from finance_bot import bot

    session.confirmation = ""
    new = args.get("new", False)
    if type(new) is not bool or set(args) - {"new", "date", "kind", "amount", "category", "note"}:
        raise ModelError
    if new and not (
        session.fields and (
            _CORRECTION.search(text) or (
                not _NEW_OPERATION.search(text) and not {"kind", "amount", "date"} <= args.keys()
            )
        )
    ):
        session.reset_draft()
    fields = dict(session.fields)
    kind = _string(args, "kind")
    if kind:
        if kind not in {"Доход", "Расход"}:
            raise ModelError
        fields["kind"] = kind
    date_text = _string(args, "date")
    if date_text and (_DAY.search(text) or _DATE_EDIT.search(text)):
        fields["date"] = bot._format_date(bot._parse_date(date_text))
    if "amount" in args:
        amount = args["amount"]
        if type(amount) is not int or not 0 < amount <= 2**53 - 1:
            raise ModelError
        fields["amount"] = amount
    if note := _NOTE.search(text):
        fields["note"] = _string({"note": note[1]}, "note", 1000)
    category_hint = _string(args, "category")
    hint = category_hint or session.category_hint
    pair = session.pair
    if kind and pair and pair.transaction_type != kind:
        pair = None
    if category_hint and (
        pair is None or category_hint.casefold() not in {
            pair.category.casefold(), pair.subcategory.casefold(), session.category_hint.casefold(),
        }
    ):
        pair = None
    session.fields, session.pair, session.category_hint = fields, pair, hint
    for key, question in (
        ("kind", "Это расход или доход?"),
        ("amount", "Какая сумма в целых рублях?"),
        ("date", "Когда была операция?"),
    ):
        if key not in fields:
            return question, None
    if pair is None:
        options = [item for item in await asyncio.to_thread(store.load_taxonomy)
                   if item.transaction_type == fields["kind"]]
        if not options:
            return "В справочнике нет активных категорий для этого типа операции.", None
        pair = await _choose_pair(model, options, hint, text)
        if pair is None:
            return "Уточните категорию и подкатегорию операции из вашего справочника.", None
        session.pair = pair
    session.confirmation = uuid4().hex
    record = _row(session)
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("Подтвердить", callback_data=f"agent:save:{session.confirmation}"),
        InlineKeyboardButton("Отмена", callback_data=f"agent:cancel:{session.confirmation}"),
    ]])
    category, subcategory = record[1:3]
    preview = (
        f"Черновик операции\n\nДата: {fields['date']}\nТип: {fields['kind']}\n"
        f"Категория: {category}\nПодкатегория или источник: {subcategory}\n"
        f"Сумма: {fields['amount']} ₽"
    )
    if fields.get("note"):
        preview += f"\nПримечание: {fields['note']}"
    return preview, buttons


async def _choose_pair(model, options, hint, text):
    hint_words = hint.casefold()
    matches = [
        option for option in options
        if re.search(r"(?<!\w)" + re.escape(option.subcategory.casefold()) + r"(?!\w)", hint_words)
    ]
    if len(matches) > 1:
        matches = [option for option in matches if option.category.casefold() in hint_words]
    if len(matches) == 1:
        return matches[0]
    name, choice = await model.choose(
        "Выбери одну подходящую пару вызовом pair. Используй индекс из списка. "
        "Если название подкатегории явно указано, выбирай её. "
        "Для неоднозначного назначения верни 0.",
        {"сообщение": text, "подсказка": hint, "варианты": [
            [i, option.category, option.subcategory]
            for i, option in enumerate(options, start=1)
        ]}, _PAIR,
    )
    index = choice.get("index")
    if name != "pair" or type(index) is not int or not 0 <= index <= len(options):
        raise ModelError
    return options[index - 1] if index else None


def _row(session):
    fields, pair = session.fields, session.pair
    return [fields["date"], pair.category, pair.subcategory, fields["amount"],
            fields["kind"], fields.get("note", "")]


async def _analytics(store, args, session):
    from finance_bot import bot

    category = _string(args, "category")
    subcategory = _string(args, "subcategory")
    period = _string(args, "period")
    detail = args.get("detail", False)
    if set(args) - {"category", "subcategory", "period", "detail"}:
        raise ModelError
    if _DAY.search(period):
        return _DAILY_UNAVAILABLE
    if period and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        return "Уточните месяц. Доступна аналитика за период, выбранный в книге."
    if type(detail) is not bool:
        raise ModelError
    if subcategory or detail:
        if not category:
            return "По какой категории нужна детализация?"
        data = await asyncio.to_thread(store.get_category_analytics_by_name, category)
    else:
        data = await asyncio.to_thread(store.get_monthly_analytics)
    label = bot._analytics_period(data)
    if period and period != f"{data.year:04d}-{data.month:02d}":
        return f"В книге доступен отчёт за {label}. Запрошенный период недоступен."
    if subcategory:
        choices = data.subcategories
        query = subcategory
    elif detail:
        return bot._category_analytics_text(data, label)
    elif category:
        choices = data.categories
        query = category
    else:
        return bot._monthly_analytics_text(data)
    names = [item.label for item in choices]
    chosen = match_analytics_label(query, names)
    if chosen is None:
        session.pending_analytics = args
        options = ", ".join(names[:12])
        return f"За {label} не нашёл однозначного совпадения. Уточните название. Варианты: {options or 'нет'}."
    match = next(item for item in choices if item.label == chosen)
    return f"{match.label}, {label}: {bot._format_rubles(match.amount)} ₽."


async def handle_text(update, context):
    from finance_bot import bot

    settings = bot._get_settings(context)
    if not _authorized(update, settings):
        return
    message = update.effective_message
    if any(key in context.user_data for key in bot._FLOW_KEYS):
        await message.reply_text("Завершите текущий диалог с помощью кнопок или отмените его.")
        return
    text = message.text.strip()
    if not text or len(text) > 2000:
        await message.reply_text("Пришлите текст длиной до 2000 символов.")
        return
    session = _session(context, settings, update.effective_user.id)
    model = _model(context, settings)
    store = bot._store(context, update)
    markup = None
    name = ""
    try:
        today = datetime.now(bot._timezone(context)).date().isoformat()
        pending, session.pending_analytics = session.pending_analytics, {}
        category_reply = re.fullmatch(r"категория\s+(.+)", text, re.IGNORECASE)
        if _ANALYTICS_QUERY.search(text) and _DAY.search(text):
            await message.reply_text(_DAILY_UNAVAILABLE)
            return
        amount_only = _AMOUNT_ONLY.fullmatch(text) if session.fields else None
        if amount_only:
            name, args = "draft", {"amount": int(re.sub(r"\s", "", amount_only[1]))}
        elif _CANCEL.fullmatch(text):
            name, args = "cancel", {}
        elif _GREETING.fullmatch(text):
            name, args = "reply", {"text": "Привет! Можно записать расход или спросить об итогах месяца."}
        elif _CAPABILITIES.fullmatch(text):
            name, args = "reply", {
                "text": "Подготовлю расход или доход к подтверждению, покажу последние операции и итоги месяца."
            }
        elif _DELETE_REQUEST.search(text):
            name, args = "manual", {"menu": "delete"}
        elif _CATEGORY_ADMIN.search(text):
            name, args = "manual", {"menu": "categories"}
        elif pending and category_reply:
            name, args = "analytics", {**pending, "category": category_reply[1]}
        else:
            name, args = await model.choose(_INSTRUCTION, {
                "сегодня": today, "сообщение": text,
                "черновик": session.fields, "предыдущий запрос аналитики": pending,
                "предыдущая реплика": session.last_exchange,
                "категория черновика": (
                    [session.pair.category, session.pair.subcategory] if session.pair else session.category_hint
                ),
            }, _FUNCTIONS)
            if name == "cancel":
                raise ModelError
        if name == "draft":
            reply, markup = await _draft(session, store, model, text, args)
        elif name == "recent":
            for part in bot._recent_transaction_messages(await asyncio.to_thread(store.get_recent_transactions)):
                await message.reply_text(part)
            return
        elif name == "analytics":
            reply = await _analytics(store, args, session)
        elif name == "manual":
            if args.get("menu") == "delete":
                reply = "Для удаления откройте «Удалить последнюю» или «Выбрать для удаления» и проверьте запись перед подтверждением."
            else:
                reply = "Для этого действия используйте штатное меню. Справочник редактируется через «Категории»."
        elif name == "cancel":
            session.reset_draft()
            reply = "Черновик отменён."
        elif name == "reply":
            reply = _string(args, "text", 1500)
            if not reply or _MUTATION_CLAIM.search(reply.replace("ё", "е").replace("Ё", "Е")):
                raise ModelError
        else:
            raise ModelError
    except SheetsError as exc:
        reply = str(exc)
    except (ModelError, ValueError):
        reply = "Не удалось обработать запрос помощником. Попробуйте переформулировать или воспользуйтесь меню."
    session.last_exchange = (
        text[:500], reply[:500] if name in ("reply", "draft", "manual", "cancel") else ""
    )
    session.expires = monotonic() + _TTL
    if len(reply) <= bot._MAX_REPLY_TEXT_LENGTH or markup:
        await message.reply_text(reply, reply_markup=markup)
    else:
        for offset in range(0, len(reply), bot._MAX_REPLY_TEXT_LENGTH):
            await message.reply_text(reply[offset:offset + bot._MAX_REPLY_TEXT_LENGTH])


async def handle_confirmation(update, context):
    from finance_bot import bot

    query = update.callback_query
    settings = bot._get_settings(context)
    if not _authorized(update, settings):
        await query.answer()
        return
    session = _session(context, settings, update.effective_user.id)
    _, action, confirmation = query.data.split(":")
    if not session.confirmation or session.confirmation != confirmation or any(
        key in context.user_data for key in bot._FLOW_KEYS
    ):
        await query.answer("Подтверждение устарело или открыт другой диалог.", show_alert=True)
        return
    row, pair = _row(session), session.pair
    session.reset_draft()
    await query.answer()
    if action == "cancel":
        await query.edit_message_text("Черновик отменён.")
        return
    try:
        await asyncio.to_thread(
            bot._store(context, update).append_transaction, row,
            category_id=pair.category_id, subcategory_id=pair.subcategory_id,
            expected_revision=pair.revision, transaction_id=str(uuid4()),
        )
    except (TaxonomyChangedError, TransactionNotWrittenError) as exc:
        await query.edit_message_text(str(exc))
    except SheetsError:
        await query.edit_message_text(
            "Не удалось подтвердить запись. Бот не повторял запрос. Проверьте лист «Траты» перед новой попыткой."
        )
    else:
        await query.edit_message_text(bot._saved_transaction_text(row), parse_mode="HTML")
