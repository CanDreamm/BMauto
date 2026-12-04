"""Choose monthly worksheets and keep the origin of each publication task."""
from calendar import monthrange
from dataclasses import asdict

from .core import DEFAULT_COLUMNS, plan_columns, table_layout, tasks_from_rows, time_sort_key

MONTHS = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")


def load_tasks(google, project, today):
    project = {**DEFAULT_COLUMNS, **project}
    sheets = google.worksheets(project)
    warnings = []
    plans = [sheet for sheet in sheets if sheet["title"].strip().casefold() == "план"]
    if len(plans) == 1:
        sheet = plans[0]
        source = {**project, "worksheet": sheet["title"], "_sheet_id": sheet["sheetId"]}
        rows = google.rows(source)
        if not rows:
            return [], warnings
        if not plan_columns(table_layout(rows, source)[1]):
            raise ValueError("На вкладке «План» не найдены колонки плана публикаций")
        return [sourced_task(task, source) for task in tasks_from_rows(rows, source, today)], warnings
    try:
        google.sync_statuses(project, sheets, today=today)
    except Exception:
        warnings.append("Не удалось обновить статусы в колонке A. Проверьте право редактирования таблицы и откройте проект повторно")

    def read_month(year, month):
        title = MONTHS[month - 1]
        matches = [s for s in sheets if s["title"].strip().casefold() == title.casefold()]
        if len(matches) != 1:
            warnings.append(f"Вкладка «{title}» {'не найдена' if not matches else 'указана неоднозначно'}")
            return []
        sheet = matches[0]
        source = {**project, "worksheet": sheet["title"], "_sheet_id": sheet["sheetId"]}
        try:
            tasks = tasks_from_rows(google.rows(source), source, today)
        except ValueError as exc:
            warnings.append(f"Вкладка «{sheet['title']}»: {exc}")
            return []
        return [sourced_task(t, source) for t in tasks if (t.day.year, t.day.month) == (year, month)]

    current = read_month(today.year, today.month)
    remaining = monthrange(today.year, today.month)[1] - today.day + 1
    result = list(current)
    if remaining <= 7 or not current:
        year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        result.extend(read_month(year, month))
    return sorted(result, key=lambda t: (t["day"], time_sort_key(t.get("time", "")), t["row"])), warnings


def sourced_task(task, source):
    return {**asdict(task), "day": task.day.isoformat(), "worksheet": source["worksheet"],
            "sheet_id": source["_sheet_id"], "source_spreadsheet_id": source["spreadsheet_id"]}
