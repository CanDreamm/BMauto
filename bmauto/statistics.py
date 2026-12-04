"""Refresh per-publication Postmypost metrics in the originating Google Sheet."""

import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .core import Store
from .oauth import ProjectGoogle
from .oauth_server import connections_from_env
from .postmypost import Postmypost, remote_publication

MOSCOW = ZoneInfo("Europe/Moscow")
HOUR = 60 * 60
DAY = 24 * HOUR
METRICS = {
    "Просмотры": ("views", "views_count"),
    "Лайки": ("likes", "likes_count"),
    "Комментарии": ("comments", "comments_count"),
    "Репосты": ("reposts", "shares", "reposts_count", "shares_count"),
}


def publication_metrics(data):
    return {label: next((int(value) for key in keys if type(value := data.get(key)) in (int, float)
                         and 0 <= value <= 2**53 and value == int(value)), None)
            for label, keys in METRICS.items()}


def refresh_statistics(store, google, admins, now, client_factory=Postmypost):
    for key, project_id, job in store.due_pmp_statistics(now):
        source = job["statistics"]
        project = store.projects().get(project_id)
        owner = source["credential_owner"]
        credential = store.pmp_credential(owner)
        accounts = job["payload"]["account_ids"]
        next_check = now + DAY
        try:
            if (not project or project.get("spreadsheet_id") != source["book"] or not credential
                    or not store.can_access(project_id, owner, admins) or len(accounts) != 1):
                continue
            api = client_factory(credential["token"])
            try:
                remote = remote_publication(api, job["id"])
                if not remote or remote.get("publication_status") != 1 or remote.get("account_ids") != accounts:
                    scheduled_at = datetime.fromisoformat(job["payload"]["post_at"]).timestamp()
                    if remote and remote.get("publication_status") in (2, 5) and now < scheduled_at + DAY:
                        next_check = now + HOUR
                    continue
                published = datetime.fromisoformat(remote["post_at"])
                date = published.astimezone(MOSCOW).date()
                metrics = publication_metrics(api.publication_analytics(job["remote_project"], accounts[0], job["id"], date))
            finally:
                api.close()
            if not any(value is not None for value in metrics.values()):
                next_check = now + (HOUR if now < published.timestamp() + DAY else DAY)
                continue
            if (store.pmp_job(key) == job and store.projects().get(project_id) == project
                    and store.can_access(project_id, owner, admins)):
                google.for_project(project).write_plan_statistics(project, source, metrics)
        except Exception as exc:
            print(f"Не удалось обновить статистику Postmypost ({type(exc).__name__}).", flush=True)
            next_check = now + HOUR
        finally:
            store.defer_pmp_statistics(key, job, next_check)


def statistics_loop(data_path, admins):
    store = Store(data_path)
    google = ProjectGoogle(connections_from_env(store))
    while True:
        try:
            refresh_statistics(store, google, admins, time.time())
        except Exception as exc:
            print(f"Не удалось проверить статистику Postmypost ({type(exc).__name__}).", flush=True)
        time.sleep(60)
