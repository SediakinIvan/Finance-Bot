import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from telegram import Update
from telegram.ext import Application

from finance_bot.analytics import AnalyticsValue, CategoryAnalytics, MonthlyAnalytics
from finance_bot.bot import register_handlers
from finance_bot.config import Settings
from finance_bot.gigachat import GigaChat, ModelError
from finance_bot.sheets import CategoryOption, SheetsError, TransactionNotWrittenError
from finance_bot.v2_sheets import TaxonomyChangedError
from test_category_conversation import CHAT, USER, MemoryBotAPI


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = MemoryBotAPI()
        self.app = Application.builder().token("999:offline").request(self.api).build()
        self.settings = Settings("999:offline", 1, Path("unused"), "ift",
                                 finance_agent_enabled=True)
        self.model = SimpleNamespace(choose=AsyncMock())
        self.store = SimpleNamespace(
            load_taxonomy=Mock(return_value=[
                CategoryOption("Расход", "Кафе", "Кофе", "parent", "coffee", 3),
                CategoryOption("Расход", "Кафе", "Обед", "parent", "lunch", 3),
                CategoryOption("Доход", "Доход", "Зарплата", "income", "salary", 3),
            ]),
            append_transaction=Mock(),
            get_recent_transactions=Mock(return_value=[]),
            get_monthly_analytics=Mock(return_value=MonthlyAnalytics(
                11, 2026, Decimal(350), Decimal(1000), Decimal(650),
                (AnalyticsValue("Кафе", Decimal(350)),),
            )),
            get_category_analytics_by_name=Mock(return_value=CategoryAnalytics(
                "Кафе", 11, 2026, Decimal(350), (AnalyticsValue("Кофе", Decimal(350)),),
            )),
        )
        self.app.bot_data.update(settings=self.settings, sheets_stores={1: self.store},
                                 finance_agent_model=self.model)
        register_handlers(self.app, self.settings)
        self.errors = []

        async def error(update, context):
            self.errors.append(context.error)

        self.app.add_error_handler(error)
        await self.app.initialize()
        self.counter = 0

    async def asyncTearDown(self):
        await self.app.shutdown()

    async def process(self, key, data):
        self.counter += 1
        await self.app.process_update(Update.de_json(
            {"update_id": self.counter, key: data}, self.app.bot,
        ))
        self.assertEqual(self.errors, [])
        return self.api.messages.get(self.api.last_id, {}).get("text")

    async def message(self, text, *, chat=CHAT, user=USER, command=False):
        message = {"message_id": self.counter + 1, "date": 1, "chat": chat, "from": user, "text": text}
        if command:
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        return await self.process("message", message)

    async def callback(self, message_id, data):
        return await self.process("callback_query", {
            "id": str(self.counter + 1), "from": USER, "chat_instance": "test",
            "message": self.api.messages[message_id], "data": data,
        })

    def confirmation(self):
        key = self.api.last_id
        return key, self.api.messages[key]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    async def prepare_draft(self):
        self.model.choose.side_effect = [
            ("draft", {"date": "2026-11-20", "kind": "Расход", "amount": 350, "category": "кофе"}),
        ]
        await self.message("20.11.2026 кофе 350")
        return self.confirmation()

    async def test_manual_conversation_has_priority_and_other_chats_are_ignored(self):
        self.model.choose.return_value = ("reply", {"text": "Привет!"})
        self.assertIn("Привет!", await self.message("привет"))
        self.model.choose.reset_mock()
        await self.message("привет", chat={"id": -1, "type": "group", "title": "Group"})
        await self.message("привет", user={**USER, "id": 20})
        await self.message("/add", command=True)
        await self.message("20.11.2026")
        await self.message("это расход")
        self.model.choose.assert_not_awaited()

    async def test_draft_revision_and_repeated_callback(self):
        old_key, old_code = await self.prepare_draft()
        self.model.choose.side_effect = [("draft", {"category": "обед"})]
        self.assertIn("Обед", await self.message("Нет, это обед"))
        self.assertEqual(self.store.load_taxonomy.call_count, 2)
        key, code = self.confirmation()
        await self.callback(old_key, old_code)
        self.store.append_transaction.assert_not_called()
        self.assertIn("<b><u>350 ₽</u></b>", await self.callback(key, code))
        await self.callback(key, code)
        self.store.append_transaction.assert_called_once()
        args, kwargs = self.store.append_transaction.call_args
        self.assertEqual(args[0], ["20.11.2026", "Кафе", "Обед", 350, "Расход", ""])
        self.assertEqual(kwargs["expected_revision"], 3)
        self.assertEqual(kwargs["subcategory_id"], "lunch")

    async def test_failed_append_is_consumed_without_retry(self):
        for error, expected in (
            (TaxonomyChangedError("Справочник изменился"), "Справочник изменился"),
            (TransactionNotWrittenError("HTTP 429"), "HTTP 429"),
            (SheetsError("unknown result"), "Не удалось подтвердить запись"),
        ):
            with self.subTest(error=error):
                self.store.append_transaction.reset_mock(side_effect=True)
                self.store.append_transaction.side_effect = error
                key, code = await self.prepare_draft()
                self.assertIn(expected, await self.callback(key, code))
                await self.callback(key, code)
                self.store.append_transaction.assert_called_once()

    async def test_date_change_needs_a_date_in_the_message(self):
        await self.prepare_draft()
        self.model.choose.side_effect = [
            ("draft", {"new": True, "amount": 450, "date": "2026-11-21"}),
            ("draft", {"date": "2026-11-22"}),
        ]
        self.assertIn("Дата: 20.11.2026", await self.message("Исправь сумму на 450 за кофе"))
        self.assertIn("Дата: 22.11.2026", await self.message("Поменяй дату на 22.11"))
        key, code = self.confirmation()
        await self.callback(key, code)
        self.assertEqual(self.store.append_transaction.call_args.args[0][0], "22.11.2026")

    async def test_short_amount_corrections_do_not_call_the_model_or_write(self):
        original_key, original_code = await self.prepare_draft()
        self.model.choose.reset_mock()
        self.model.choose.side_effect = ModelError()
        for message, amount in (("Ой, 200 рублей", 200), ("Исправь сумму: 250 рублей", 250)):
            with self.subTest(message=message):
                reply = await self.message(message)
                self.assertIn(f"Сумма: {amount} ₽", reply)
                self.assertIn("Дата: 20.11.2026", reply)
                self.assertIn("Подкатегория или источник: Кофе", reply)
        await self.callback(original_key, original_code)
        self.model.choose.assert_not_awaited()
        self.store.load_taxonomy.assert_called_once()
        self.store.append_transaction.assert_not_called()

    async def test_greeting_and_delete_do_not_reuse_analytics_intent(self):
        self.model.choose.return_value = ("analytics", {"category": "Кафе"})
        await self.message("Сколько на кафе?")
        self.model.choose.reset_mock()
        self.assertIn("Привет!", await self.message("Привет"))
        self.assertIn("итоги месяца", await self.message("Что ты можешь"))
        self.assertIn("«Удалить последнюю»", await self.message("Удали последнюю операцию"))
        self.assertIn("«Категории»", await self.message("Переименуй категорию Кафе"))
        self.model.choose.assert_not_awaited()
        self.store.get_monthly_analytics.assert_called_once()
        self.store.get_recent_transactions.assert_not_called()

    async def test_write_receipt_requires_callback_even_with_model_claim(self):
        self.model.choose.side_effect = [
            ("draft", {"date": "2026-11-20", "kind": "Расход", "amount": 500,
                       "category": "кофе", "note": "вчера"}),
            ("reply", {"text": "✅ Операция добавлена в лист «Траты»."}),
        ]
        reply = await self.message("Вчера кафе 500 рублей")
        self.assertIn("Черновик", reply)
        self.assertNotIn("Примечание", reply)
        key, code = self.confirmation()
        self.assertIn("Не удалось обработать", await self.message("Ты записал операцию?"))
        self.store.append_transaction.assert_not_called()
        self.assertIn("✅ Операция добавлена", await self.callback(key, code))
        self.store.append_transaction.assert_called_once()

    async def test_monthly_category_aliases_and_unsupported_day(self):
        monthly = self.store.get_monthly_analytics.return_value
        self.store.get_monthly_analytics.return_value = MonthlyAnalytics(
            monthly.month, monthly.year, monthly.expenses, monthly.income, monthly.balance,
            (AnalyticsValue("Кафе / Рестораны", Decimal(350)),),
        )
        self.assertIn("отдельный день", await self.message("Сколько потратил на рестораны за 04.12?"))
        self.store.get_monthly_analytics.assert_not_called()
        self.model.choose.side_effect = [
            ("analytics", {"category": "рестораны"}),
            ("analytics", {"category": "заведения"}),
        ]
        self.assertIn("Кафе / Рестораны, ноябрь 2026: 350", await self.message("Сколько на рестораны?"))
        self.assertIn("Уточните название", await self.message("Сколько на заведения?"))
        self.assertIn("Кафе / Рестораны, ноябрь 2026: 350", await self.message("Категория рестораны/кафе"))
        self.assertEqual(self.model.choose.await_count, 2)

    async def test_ambiguous_alias_does_not_choose_a_total(self):
        self.store.get_monthly_analytics.return_value = MonthlyAnalytics(
            11, 2026, Decimal(350), Decimal(0), Decimal(0),
            (AnalyticsValue("Кафе / Рестораны", Decimal(200)),
             AnalyticsValue("Рестораны / Доставка", Decimal(150))),
        )
        self.model.choose.return_value = ("analytics", {"category": "рестораны"})
        reply = await self.message("Сколько на рестораны?")
        self.assertIn("Уточните название", reply)
        self.assertNotIn("200 ₽", reply)
        self.assertNotIn("150 ₽", reply)

    async def test_income_can_be_completed_across_turns(self):
        self.model.choose.side_effect = [
            ("draft", {"new": True, "kind": "Доход", "amount": 1000, "category": "зарплата"}),
            ("draft", {"date": "2026-11-20"}),
            ("draft", {"amount": 1200, "category": "Доход / Зарплата"}),
        ]
        self.assertIn("Когда", await self.message("получил зарплату 1000"))
        self.store.load_taxonomy.assert_not_called()
        self.assertIn("Зарплата", await self.message("20 ноября"))
        self.assertIn("1200 ₽", await self.message("Зарплата была 1200"))
        key, code = self.confirmation()
        self.assertIn("Источник дохода: Зарплата", await self.callback(key, code))
        self.store.append_transaction.assert_called_once()

    async def test_one_read_per_answer_no_calls_for_category_administration(self):
        self.model.choose.side_effect = [
            ("analytics", {"category": "Кафе"}),
            ("analytics", {"category": "Кафе", "subcategory": "Кофе"}),
            ("analytics", {"period": "2026-12"}),
            ("recent", {}),
            ("manual", {"menu": "categories"}),
        ]
        self.assertIn("кафе, ноябрь 2026: 350", (await self.message("сколько на кафе")).lower())
        self.store.get_monthly_analytics.assert_called_once()
        self.assertIn("Кофе, ноябрь 2026: 350", await self.message("из них на кофе?"))
        self.store.get_category_analytics_by_name.assert_called_once_with("Кафе")
        self.assertIn("недоступен", await self.message("а за декабрь?"))
        self.assertIn("пока нет", await self.message("последние операции"))
        self.store.get_recent_transactions.assert_called_once()
        self.assertIn("«Категории»", await self.message("переименуй кафе"))
        self.store.load_taxonomy.assert_not_called()
        self.store.append_transaction.assert_not_called()

    async def test_model_and_read_quota_failure(self):
        self.model.choose.side_effect = [ModelError(), ("recent", {})]
        self.store.get_recent_transactions.side_effect = SheetsError("HTTP 429")
        self.assertIn("Не удалось обработать", await self.message("Расскажи о себе подробнее"))
        self.assertIn("429", await self.message("последние операции"))
        self.store.get_recent_transactions.assert_called_once()


class GigaChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_token_exchange_function_call_and_token_reuse(self):
        requests = []

        def response(request):
            requests.append(request)
            if request.url.path.endswith("/oauth"):
                return httpx.Response(200, json={"access_token": "temporary"})
            return httpx.Response(200, json={"choices": [{"message": {"function_call": {
                "name": "recent", "arguments": "{}",
            }}}]})

        factory = httpx.AsyncClient
        with patch("finance_bot.gigachat.httpx.AsyncClient",
                   side_effect=lambda **kwargs: factory(transport=httpx.MockTransport(response), **kwargs)):
            settings = Settings("unused", 1, Path("unused"), "ift", gigachat_key="test")
            model = GigaChat(settings)
            for _ in range(2):
                self.assertEqual(await model.choose("instructions", {"text": "recent"}, []), ("recent", {}))
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0].headers["authorization"], "Basic test")
        self.assertEqual(requests[2].headers["authorization"], "Bearer temporary")
