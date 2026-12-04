from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bmauto.calendar import load_tasks
from bmauto.google import Google
from bmauto.statistics import DAY, HOUR, refresh_statistics
from bmauto.postmypost import PostmypostError, plan_accounts
from bmauto.statuses import PLAN_CHANGES, PLAN_READY, PLAN_REVIEW, StatusSheets
from postmypost_fakes import connect_postmypost
from test_projects import Conversation, bot_at
from test_workflow import FakeGoogle

SHEET_ID = 2017539248
HEADERS = ["Дата", "День", "время", "Площадка", "Формат", "тема", "статус",
           "материалы", "Готовая публикация", "комментарий"]


def test_plan_uses_the_stored_year_when_sheets_displays_only_day_and_month(project):
    class AbbreviatedGoogle(Google):
        def worksheets(self, _):
            return [{"sheetId": SHEET_ID, "title": "План"}]

        def request(self, method, path, *, json):
            assert method == "POST" and path.endswith(":batchGetByDataFilter")
            if json["valueRenderOption"] == "FORMATTED_VALUE":
                rows = [["ПЛАН ПУБЛИКАЦИЙ"], HEADERS, [],
                        ["06.12", "Вс", "13:45", "✈️ Telegram", "📝 Пост", "Тема"],
                        ["7.12", "Пн", "14:00", "🔵 ВКонтакте", "📝 Пост", "Тема"]]
            else:
                assert json["dataFilters"][0]["gridRange"] == {
                    "sheetId": SHEET_ID, "startColumnIndex": 0, "endColumnIndex": 1,
                    "startRowIndex": 2, "endRowIndex": 5,
                }
                rows = [[], [46362], [46363]]
            return {"valueRanges": [{"valueRange": {"values": rows}}]}

    google = AbbreviatedGoogle(None)
    tasks, warnings = load_tasks(google, project, date(2026, 12, 4))
    assert not warnings
    assert [(task["row"], task["day"], task["time"]) for task in tasks] == [
        (4, "2026-12-06", "13:45"), (5, "2026-12-07", "14:00"),
    ]


class PlanGoogle(FakeGoogle):
    set_link = Google.set_link
    set_status = StatusSheets.set_status
    validate_task = StatusSheets.validate_task
    write_plan_statistics = Google.write_plan_statistics

    def __init__(self):
        super().__init__()
        day = datetime.now(ZoneInfo("Europe/Moscow")).date() + timedelta(days=2)
        self.table = [["ПЛАН ПУБЛИКАЦИЙ"], HEADERS.copy(),
                      [day.strftime("%d.%m.%Y"), "Чт", "13:45", "✈️ Telegram", "📝 Пост",
                       "Тема публикации", PLAN_CHANGES, "Исходники", "", "Комментарий"]]

    def worksheets(self, project):
        return [{"sheetId": SHEET_ID, "title": "План"}]

    def rows(self, project):
        assert project["_sheet_id"] == SHEET_ID
        return self.table

    def request(self, method, path, **kwargs):
        if method == "GET":
            return {"sheets": [{"properties": {"sheetId": SHEET_ID, "gridProperties": {"columnCount": 13}}}]}
        assert method == "POST" and path.endswith(":batchUpdate")
        for request in kwargs["json"]["requests"]:
            if "appendDimension" in request:
                assert request["appendDimension"] == {"sheetId": SHEET_ID, "dimension": "COLUMNS", "length": 1}
                continue
            update = request["updateCells"]
            assert update["fields"] == "userEnteredValue"
            cell = update.get("start") or update["range"]
            assert cell["sheetId"] == SHEET_ID
            row = self.table[cell.get("rowIndex", cell.get("startRowIndex"))]
            col = cell.get("columnIndex", cell.get("startColumnIndex"))
            row.extend([""] * (col + 1 - len(row)))
            value = update["rows"][0]["values"][0]["userEnteredValue"]
            row[col] = next(iter(value.values()))
        return {}


@pytest.fixture
def ready(tmp_path, project):
    bot = bot_at(tmp_path, {"projects": [project]})
    bot.google = PlanGoogle()
    api = connect_postmypost(bot, project)
    chat = Conversation(bot)
    chat.send("edit_text")
    chat.send(text="Готовый текст")
    chat.send("publish")
    return bot, chat, api


def test_plan_writes_only_status_and_output_link_and_schedules_telegram(ready):
    bot, chat, api = ready
    sheet_row = bot.google.table[2]
    assert sheet_row[5:8] == ["Тема публикации", PLAN_REVIEW, "Исходники"]
    assert sheet_row[8].startswith("https://drive.google.com/drive/folders/")
    assert sheet_row[9] == "Комментарий"
    chat.send("approve")
    assert sheet_row[6] == PLAN_READY
    assert [payload["account_ids"] for payload in api.created] == [[21]]
    assert api.created[0]["post_at"].endswith("T10:45:00+00:00")
    chat.send("approve")
    assert len(api.created) == 1


@pytest.mark.parametrize("column,value", [(2, ""), (3, "🔵 ВКонтакте"), (6, PLAN_CHANGES)])
def test_approval_rejects_changes_made_after_task_was_opened(ready, column, value):
    bot, chat, api = ready
    bot.google.table[2][column] = value
    chat.send("approve")
    assert not api.created


def test_missing_time_prevents_scheduling_even_after_refresh(ready, project):
    bot, chat, api = ready
    bot.google.table[2][2] = ""
    chat.send("project", p=project["id"])
    chat.send("task", i=0)
    chat.send("approve")
    assert not api.created
    assert any("Укажите в таблице время публикации" in message for message, _ in bot.vk.messages[-4:])


def test_vk_variants_and_ambiguous_connections():
    fields = dict.fromkeys(HEADERS, "")
    accounts = [{"id": 20, "name": "vk · Основная группа · Бренд"},
                {"id": 22, "name": "vk · Группа ВЕ · Бренд", "plan_platforms": ["вконтакте ве"]},
                {"id": 23, "name": "vk · Группа ОА · Бренд", "plan_platforms": ["вконтакте оа"]}]
    for label, ident in [("🔵 ВКонтакте", 20), ("ВКонтакте ВЕ", 22), ("Вконтакте ОА", 23)]:
        fields["Площадка"] = label
        assert [item["id"] for item in plan_accounts({"fields": fields}, accounts)] == [ident]
    fields["Площадка"] = "🔵 ВКонтакте"
    with pytest.raises(PostmypostError, match="укажите один аккаунт"):
        plan_accounts({"fields": fields}, accounts + [{"id": 24, "name": "vk · Ещё одна группа · Бренд"}])


def test_binding_menu_accepts_only_accounts_of_the_selected_platform(ready, project):
    bot, chat, _ = ready
    chat.send("pmp_bindings")
    revision = bot.store.pmp_connection(project["id"])["revision"]
    chat.send("pmp_bind_platform", i=3, r=revision)
    nonce = bot.store.session(1)["pmp_binding"]["nonce"]
    chat.send("pmp_bind_account", i=1, n=nonce)
    assert bot.store.pmp_connection(project["id"])["revision"] == revision
    chat.send("pmp_bind_account", i=0, n=nonce)
    accounts = bot.store.pmp_connection(project["id"])["accounts"]
    assert accounts[0]["plan_platforms"] == ["вконтакте ве"]
    assert not accounts[1]["plan_platforms"]


def test_statistics_follow_the_original_row_after_a_move_and_refresh(ready, project):
    bot, chat, api = ready
    chat.send("approve")
    key, _ = bot.draft_for(bot.store.session(1), project)
    job = bot.store.pmp_job(key)
    scheduled = job["statistics"]["next_check"]
    api.publication_analytics = lambda *_: pytest.fail("A queued post has no analytics")
    class ProjectGoogle:
        def for_project(self, selected):
            assert selected["id"] == project["id"]
            return bot.google
    google = ProjectGoogle()
    refresh_statistics(bot.store, google, bot.allowed, scheduled, api.factory)
    assert bot.store.pmp_job(key)["statistics"]["next_check"] == scheduled + HOUR
    assert bot.google.table[1] == HEADERS
    api.records[job["id"]]["publication_status"] = 1
    api.publication_analytics = lambda *_: {"views": 120, "likes": 0.0, "shares": 3}
    original = bot.google.table[2]
    bot.google.table[2:2] = [["", "", "", "", "", "Примечание"]]
    refresh_statistics(bot.store, google, bot.allowed, scheduled + HOUR, api.factory)
    assert bot.google.table[1][10:] == ["Просмотры", "Лайки", "Комментарии", "Репосты"]
    assert bot.google.table[2] == ["", "", "", "", "", "Примечание"]
    assert original[10:] == [120, 0, "", 3]
    assert bot.store.pmp_job(key)["statistics"]["next_check"] == scheduled + HOUR + DAY
    api.publication_analytics = lambda *_: {"views": 151, "comments": 7}
    refresh_statistics(bot.store, google, bot.allowed, scheduled + HOUR + DAY, api.factory)
    assert original[10:] == [151, 0, 7, 3]
    assert bot.store.pmp_job(key)["statistics"]["next_check"] == scheduled + HOUR + DAY * 2
