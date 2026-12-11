#!/usr/bin/env python3
"""
GitLab Wrapped — итоги года в GitLab через REST API (v4).
Токен: Personal Access Token со scope `read_api`
  (GitLab → Preferences → Access tokens).

Примеры:
  export GITLAB_TOKEN=glpat-xxxx
  python gitlab_wrapped.py
  python gitlab_wrapped.py --url https://gitlab.company.local --year 2026
  python gitlab_wrapped.py --user someone --out someone.html --json data.json
  python gitlab_wrapped.py --ca-bundle corp-ca.pem   # корпоративный/самоподписанный CA

Безопасность:
  * токен берётся из GITLAB_TOKEN или вводится скрыто (getpass); --token
    работает, но с предупреждением (история shell, список процессов);
  * http:// запрещён без --allow-http, --insecure — с предупреждением;
  * редиректы запрещены — токен не уйдёт на другой хост;
  * HTML экранируется, ссылки только http(s), плюс CSP без скриптов;
  * отчёты пишутся с правами 0600 (там названия приватных проектов).

Важно: GitLab хранит события (events) ~3 года, а API событий видит только
то, что доступно твоему токену. Приватные проекты коллег не попадут.
"""
from __future__ import annotations

import argparse
import getpass
import html
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

try:
    import requests
except ImportError:
    sys.exit("Нужен пакет requests:  pip install requests")


# ----------------------------------------------------------------------------
# API-клиент
# ----------------------------------------------------------------------------
MAX_RETRY_WAIT = 60  # сервер не может заставить нас спать дольше


def _retry_after(value: str | None, default: int) -> int:
    """Безопасный разбор Retry-After: только целые секунды, с потолком."""
    try:
        return max(0, min(int(value), MAX_RETRY_WAIT))
    except (TypeError, ValueError):
        return min(default, MAX_RETRY_WAIT)


class _BearerAuth(requests.auth.AuthBase):
    def __init__(self, token: str):
        self._token = token

    def __call__(self, r):
        r.headers["Authorization"] = f"Bearer {self._token}"
        return r

    def __repr__(self):  # чтобы токен не всплыл в логах/трейсбеках
        return "<BearerAuth ***>"


class GitLab:
    def __init__(self, url: str, token: str, verify: bool = True):
        self.base = url.rstrip("/") + "/api/v4"
        self.s = requests.Session()
        # Authorization: Bearer вместо PRIVATE-TOKEN: requests сам срезает
        # Authorization при переходе на другой хост, а кастомный заголовок — нет.
        # Явный auth-объект: так requests не подмешает логин из ~/.netrc.
        self.s.auth = _BearerAuth(token)
        self.s.headers["User-Agent"] = "gitlab-wrapped/1.1"
        self.s.verify = verify

    def _get(self, path: str, params: dict | None = None) -> requests.Response:
        r = None
        for attempt in range(5):
            # Редиректы запрещены: токен не должен уйти туда, куда его не посылали
            r = self.s.get(self.base + path, params=params, timeout=60, allow_redirects=False)
            if 300 <= r.status_code < 400:
                sys.exit(f"Сервер ответил редиректом ({r.status_code}) на "
                         f"{r.headers.get('Location', '?')}. Укажи точный --url "
                         f"(часто нужен https:// или другой хост). Запрос прерван, токен не отправлен дальше.")
            if r.status_code == 429:  # rate limit — подождём
                time.sleep(_retry_after(r.headers.get("Retry-After"), 2 ** attempt))
                continue
            if r.status_code >= 500 and attempt < 4:
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 401:
                sys.exit("401: токен неверный или просрочен.")
            if r.status_code == 403:
                sys.exit("403: у токена нет доступа (нужен scope read_api).")
            r.raise_for_status()
            return r
        r.raise_for_status()
        return r

    def get(self, path: str, **params):
        return self._get(path, params).json()

    def paginate(self, path: str, max_pages: int = 1000, **params):
        params.setdefault("per_page", 100)
        page = 1
        while page and page <= max_pages:
            params["page"] = page
            r = self._get(path, params)
            yield from r.json()
            nxt = r.headers.get("X-Next-Page", "")
            # только монотонно растущий номер — сервер не зациклит нас
            page = int(nxt) if nxt.isdigit() and int(nxt) > page else None

    def count(self, path: str, **params) -> int:
        """Кол-во объектов по заголовку X-Total (без выкачивания всего)."""
        params["per_page"] = 1
        r = self._get(path, params)
        total = r.headers.get("X-Total", "")
        if total.isdigit():
            return int(total)
        # X-Total отключается на больших выборках — считаем руками
        return sum(1 for _ in self.paginate(path, **{k: v for k, v in params.items() if k != "per_page"}))


# ----------------------------------------------------------------------------
# Сбор статистики
# ----------------------------------------------------------------------------
def parse_dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def collect(gl: GitLab, username: str | None, year: int, tz) -> dict:
    me = gl.get("/user")
    if username and username != me["username"]:
        users = gl.get("/users", username=username)
        if not users:
            sys.exit(f"Пользователь {username} не найден")
        user = users[0]
    else:
        user = me
    uid = int(user["id"])  # id идёт в путь URL — только целое число
    print(f"→ Пользователь: {user['name']} (@{user['username']})")

    # after/before у events — эксклюзивные границы по датам
    after = (date(year, 1, 1) - timedelta(days=1)).isoformat()
    before = (date(year, 12, 31) + timedelta(days=1)).isoformat()

    print("→ Тяну события за год (может занять минуту)…")
    events = list(gl.paginate(f"/users/{uid}/events", after=after, before=before, sort="asc"))
    print(f"  событий: {len(events)}")

    commits = 0
    pushes = 0
    branches_created = set()
    by_month = Counter()
    by_weekday = Counter()
    by_hour = Counter()
    active_days = set()
    per_day = Counter()
    project_activity = Counter()
    actions = Counter()
    commit_titles = []

    for e in events:
        dt = parse_dt(e["created_at"]).astimezone(tz)
        if dt.year != year:
            continue
        d = dt.date()
        active_days.add(d)
        per_day[d] += 1
        by_month[dt.month] += 1
        by_weekday[dt.weekday()] += 1
        by_hour[dt.hour] += 1
        if isinstance(e.get("project_id"), int):  # id идёт в путь URL
            project_activity[e["project_id"]] += 1

        action = e.get("action_name", "")
        ttype = e.get("target_type") or ""
        actions[f"{action} {ttype}".strip()] += 1

        pd = e.get("push_data")
        if pd:
            pushes += 1
            commits += pd.get("commit_count") or 0
            if pd.get("action") == "created" and pd.get("ref_type") == "branch":
                branches_created.add((e.get("project_id"), pd.get("ref")))
            if pd.get("commit_title"):
                commit_titles.append(pd["commit_title"])

    # Самая длинная серия активных дней
    longest, cur, prev = 0, 0, None
    streak_end = None
    for d in sorted(active_days):
        cur = cur + 1 if prev and (d - prev).days == 1 else 1
        if cur > longest:
            longest, streak_end = cur, d
        prev = d
    streak_start = streak_end - timedelta(days=longest - 1) if streak_end else None

    # Merge requests / issues — точные цифры через отдельные эндпоинты
    print("→ Считаю MR и issues…")
    y0 = f"{year}-01-01T00:00:00Z"
    y1 = f"{year + 1}-01-01T00:00:00Z"
    mr_created = gl.count("/merge_requests", scope="all", author_id=uid,
                          created_after=y0, created_before=y1, state="all")
    mr_merged_list = list(gl.paginate("/merge_requests", scope="all", author_id=uid,
                                      created_after=y0, created_before=y1, state="merged"))
    mr_merged = len(mr_merged_list)
    mr_reviewed = gl.count("/merge_requests", scope="all", reviewer_id=uid,
                           created_after=y0, created_before=y1, state="all")
    issues_created = gl.count("/issues", scope="all", author_id=uid,
                              created_after=y0, created_before=y1, state="all")
    issues_closed_as_assignee = gl.count("/issues", scope="all", assignee_id=uid,
                                         updated_after=y0, created_before=y1, state="closed")

    # Время жизни MR (от создания до мержа)
    lead_hours = []
    biggest_mr = None
    for mr in mr_merged_list:
        if mr.get("merged_at"):
            h = (parse_dt(mr["merged_at"]) - parse_dt(mr["created_at"])).total_seconds() / 3600
            lead_hours.append(h)
        if mr.get("user_notes_count", 0) and (biggest_mr is None or
                                              mr["user_notes_count"] > biggest_mr["user_notes_count"]):
            biggest_mr = mr
    lead_hours.sort()
    median_lead = lead_hours[len(lead_hours) // 2] if lead_hours else None

    # Комментарии — из событий
    comments = sum(v for k, v in actions.items() if k.startswith("commented on"))
    approvals = sum(v for k, v in actions.items() if k.startswith("approved"))

    # Топ проектов + языки
    print("→ Тяну топ проектов и языки…")
    top_projects = []
    langs = Counter()
    for pid, cnt in project_activity.most_common(5):
        try:
            p = gl.get(f"/projects/{pid}")
            name = p["path_with_namespace"]
            web = p.get("web_url", "")
            for lang, pct in gl.get(f"/projects/{pid}/languages").items():
                langs[lang] += pct * cnt  # взвешиваем на твою активность в проекте
        except requests.HTTPError:
            name, web = f"project #{pid}", ""
        top_projects.append({"name": name, "url": web, "events": cnt})
    total_w = sum(langs.values()) or 1
    top_langs = [(l, round(v / total_w * 100, 1)) for l, v in langs.most_common(5)]

    busiest_day = per_day.most_common(1)[0] if per_day else None

    # Слова из заголовков коммитов (для веселья)
    stop = {"the", "a", "to", "and", "of", "in", "for", "on", "with", "fix", "add",
            "merge", "branch", "into", "update", "from", "и", "в", "на", "для", "с", "по"}
    words = Counter()
    for t in commit_titles:
        for w in t.lower().replace(":", " ").replace("'", " ").split():
            w = w.strip(".,()[]{}#!?\"`")
            if len(w) > 2 and w not in stop and not w.isdigit():
                words[w] += 1

    return {
        "year": year,
        "user": {"name": user["name"], "username": user["username"],
                 "avatar": user.get("avatar_url"), "web_url": user.get("web_url")},
        "events_total": sum(per_day.values()),
        "commits": commits,
        "pushes": pushes,
        "branches_created": len(branches_created),
        "mr_created": mr_created,
        "mr_merged": mr_merged,
        "mr_reviewed": mr_reviewed,
        "median_mr_lead_hours": round(median_lead, 1) if median_lead is not None else None,
        "most_discussed_mr": ({"title": biggest_mr["title"], "url": biggest_mr["web_url"],
                               "comments": biggest_mr["user_notes_count"]} if biggest_mr else None),
        "issues_created": issues_created,
        "issues_closed_assigned": issues_closed_as_assignee,
        "comments": comments,
        "approvals": approvals,
        "active_days": len(active_days),
        "longest_streak": longest,
        "streak_range": ([streak_start.isoformat(), streak_end.isoformat()] if streak_end else None),
        "busiest_day": ({"date": busiest_day[0].isoformat(), "events": busiest_day[1]}
                        if busiest_day else None),
        "by_month": [by_month.get(m, 0) for m in range(1, 13)],
        "by_weekday": [by_weekday.get(d, 0) for d in range(7)],
        "by_hour": [by_hour.get(h, 0) for h in range(24)],
        "top_projects": top_projects,
        "top_languages": top_langs,
        "top_words": words.most_common(10),
        "actions": dict(actions.most_common()),
    }


# ----------------------------------------------------------------------------
# «Личность» по статистике
# ----------------------------------------------------------------------------
MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
          "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def persona(s: dict) -> tuple[str, str]:
    hours = s["by_hour"]
    total = sum(hours) or 1
    night = sum(hours[h] for h in (0, 1, 2, 3, 4, 22, 23)) / total
    morning = sum(hours[h] for h in range(5, 10)) / total
    weekend = (s["by_weekday"][5] + s["by_weekday"][6]) / (sum(s["by_weekday"]) or 1)
    if night > 0.3:
        return "🦉 Ночная сова", "Самый продуктивный, когда все спят. Прод тоже спит — повезло."
    if weekend > 0.25:
        return "🏕 Воин выходного дня", "Суббота — тоже рабочий день, если очень хочется."
    if s["mr_reviewed"] > s["mr_created"] * 1.5 and s["mr_reviewed"] > 10:
        return "🔍 Страж кодовой базы", "Ревьюишь больше, чем пишешь. Без тебя бы всё сломалось."
    if s["comments"] > s["commits"] and s["comments"] > 50:
        return "💬 Голос разума", "Твои комментарии в MR читают чаще, чем документацию."
    if morning > 0.3:
        return "🌅 Ранняя пташка", "Коммит до кофе — это стиль жизни."
    if s["longest_streak"] >= 20:
        return "🔥 Марафонец", f"{s['longest_streak']} дней подряд без перерыва. Уважение."
    return "⚙️ Стабильный инженер", "Ровно, предсказуемо, надёжно. Как хороший CI."


# ----------------------------------------------------------------------------
# Вывод в консоль
# ----------------------------------------------------------------------------
def bar(v: int, mx: int, width: int = 30) -> str:
    return "█" * (round(v / mx * width) if mx else 0)


def print_console(s: dict) -> None:
    p_title, p_desc = persona(s)
    print("\n" + "=" * 60)
    print(f"  🎁 GitLab Wrapped {s['year']} — {s['user']['name']} (@{s['user']['username']})")
    print("=" * 60)
    print(f"  Коммитов:            {s['commits']}  (пушей: {s['pushes']})")
    print(f"  Новых веток:         {s['branches_created']}")
    print(f"  MR создано/смёржено: {s['mr_created']} / {s['mr_merged']}")
    print(f"  MR на ревью:         {s['mr_reviewed']}   апрувов: {s['approvals']}")
    print(f"  Issues создано:      {s['issues_created']}   закрыто (на тебе): {s['issues_closed_assigned']}")
    print(f"  Комментариев:        {s['comments']}")
    print(f"  Активных дней:       {s['active_days']}   самая длинная серия: {s['longest_streak']}")
    if s["median_mr_lead_hours"] is not None:
        print(f"  Медиана жизни MR:    {s['median_mr_lead_hours']} ч")
    if s["busiest_day"]:
        print(f"  Самый жаркий день:   {s['busiest_day']['date']} ({s['busiest_day']['events']} событий)")
    print(f"\n  Твой архетип: {p_title} — {p_desc}")

    print("\n  По месяцам:")
    mx = max(s["by_month"]) or 1
    for i, v in enumerate(s["by_month"]):
        print(f"   {MONTHS[i][:3]} {bar(v, mx):<30} {v}")
    print("\n  По дням недели:")
    mx = max(s["by_weekday"]) or 1
    for i, v in enumerate(s["by_weekday"]):
        print(f"   {WEEKDAYS[i]}  {bar(v, mx):<30} {v}")

    if s["top_projects"]:
        print("\n  Топ проектов:")
        for i, p in enumerate(s["top_projects"], 1):
            print(f"   {i}. {p['name']} — {p['events']} событий")
    if s["top_languages"]:
        print("\n  Языки: " + ", ".join(f"{l} {p}%" for l, p in s["top_languages"]))
    if s["top_words"]:
        print("  Любимые слова в коммитах: " + ", ".join(w for w, _ in s["top_words"][:7]))
    print()


# ----------------------------------------------------------------------------
# HTML
# ----------------------------------------------------------------------------
def safe_url(u) -> str:
    """Пропускаем в href/src только http(s) — никаких javascript:/data: от сервера."""
    if not isinstance(u, str):
        return ""
    scheme = urlsplit(u.strip()).scheme.lower()
    return html.escape(u.strip(), quote=True) if scheme in ("http", "https") else ""


def render_html(s: dict) -> str:
    def e(v) -> str:
        return html.escape("" if v is None else str(v), quote=True)
    p_title, p_desc = persona(s)

    def bars(values, labels, color):
        mx = max(values) or 1
        cols = "".join(
            f'<div class="col"><div class="b" style="height:{v / mx * 100:.0f}%;background:{color}" '
            f'title="{v}"></div><span>{e(l)}</span></div>'
            for v, l in zip(values, labels))
        return f'<div class="bars">{cols}</div>'

    def card(big, small, accent="#fc6d26"):
        return f'<div class="card"><div class="big" style="color:{accent}">{big}</div><div class="small">{small}</div></div>'

    best_month_i = max(range(12), key=lambda i: s["by_month"][i])
    best_hour = max(range(24), key=lambda h: s["by_hour"][h])

    projects = "".join(
        f'<li><a href="{safe_url(p["url"])}" rel="noopener noreferrer">{e(p["name"])}</a><b>{int(p["events"])}</b></li>'
        for p in s["top_projects"]) or "<li>—</li>"
    langs = "".join(
        f'<div class="lang"><span>{e(l)}</span><div class="lb"><i style="width:{pct}%"></i></div><b>{pct}%</b></div>'
        for l, pct in s["top_languages"]) or "<p>—</p>"
    words = " ".join(
        f'<span class="w" style="font-size:{14 + min(c, 20)}px">{e(w)}</span>' for w, c in s["top_words"])
    mr_line = ""
    if s["most_discussed_mr"]:
        m = s["most_discussed_mr"]
        mr_line = (f'<p class="note">Самый горячий MR: <a href="{safe_url(m["url"])}" rel="noopener noreferrer">'
                   f'{e(m["title"])}</a> — {int(m["comments"])} комментариев 🔥</p>')
    streak = ""
    if s["streak_range"]:
        streak = f'<p class="note">Серия: {s["streak_range"][0]} → {s["streak_range"][1]}</p>'
    av = safe_url(s["user"].get("avatar"))
    avatar = f'<img src="{av}" alt="" referrerpolicy="no-referrer">' if av else ""

    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src https: http:; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GitLab Wrapped {s['year']}</title>
<style>
:root{{--bg:#140f24;--fg:#f4f2fa;--mut:#a69fc0;--card:#211a38;--acc:#fc6d26;--acc2:#a989f5}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);
font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
.wrap{{max-width:920px;margin:auto;padding:32px 16px 64px}}
header{{text-align:center;padding:32px 0}}header img{{width:88px;height:88px;border-radius:50%;border:3px solid var(--acc)}}
h1{{font-size:clamp(32px,7vw,64px);margin:12px 0 4px;background:linear-gradient(90deg,var(--acc),var(--acc2));
-webkit-background-clip:text;background-clip:text;color:transparent}}
h2{{margin:48px 0 16px;font-size:24px}}.mut{{color:var(--mut)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px}}
.card{{background:var(--card);border-radius:18px;padding:22px}}
.big{{font-size:44px;font-weight:800;line-height:1}}.small{{color:var(--mut);margin-top:8px}}
.persona{{background:linear-gradient(135deg,#6e49cb,#fc6d26);border-radius:24px;padding:32px;text-align:center;margin-top:32px}}
.persona .t{{font-size:34px;font-weight:800}}
.bars{{display:flex;align-items:flex-end;gap:4px;height:180px;background:var(--card);border-radius:18px;padding:16px 12px 28px}}
.col{{flex:1;height:100%;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;position:relative}}
.col .b{{width:100%;border-radius:6px 6px 2px 2px;min-height:2px}}
.col span{{position:absolute;bottom:-20px;font-size:11px;color:var(--mut)}}
ol{{background:var(--card);border-radius:18px;padding:16px 16px 16px 40px;margin:0}}
li{{padding:8px 0;display:flex;justify-content:space-between;gap:12px}}a{{color:var(--fg)}}
.lang{{display:flex;align-items:center;gap:12px;margin:10px 0}}.lang span{{width:110px}}
.lb{{flex:1;height:12px;background:var(--card);border-radius:6px;overflow:hidden}}
.lb i{{display:block;height:100%;background:linear-gradient(90deg,var(--acc),var(--acc2))}}
.words{{background:var(--card);border-radius:18px;padding:20px;line-height:2}}.w{{margin-right:14px;color:var(--acc2)}}
.note{{color:var(--mut)}}footer{{margin-top:56px;text-align:center;color:var(--mut);font-size:13px}}
</style></head><body><div class="wrap">
<header>{avatar}<h1>GitLab Wrapped {s['year']}</h1>
<div class="mut">{e(s['user']['name'])} · @{e(s['user']['username'])}</div></header>

<div class="grid">
{card(s['commits'], 'коммитов')}
{card(s['mr_merged'], f"MR смёржено из {s['mr_created']}", '#a989f5')}
{card(s['mr_reviewed'], 'MR на ревью')}
{card(s['comments'], 'комментариев', '#a989f5')}
{card(s['active_days'], 'активных дней')}
{card(s['longest_streak'], 'дней — самая длинная серия', '#a989f5')}
{card(s['issues_created'], 'issues создано')}
{card(s['branches_created'], 'новых веток', '#a989f5')}
</div>
{streak}{mr_line}
{f'<p class="note">Медиана от открытия MR до мержа: {s["median_mr_lead_hours"]} ч</p>' if s['median_mr_lead_hours'] is not None else ''}

<div class="persona"><div class="t">{e(p_title)}</div><p>{e(p_desc)}</p></div>

<h2>Год по месяцам <span class="mut">· пик — {MONTHS[best_month_i]}</span></h2>
{bars(s['by_month'], [m[:3] for m in MONTHS], 'var(--acc)')}
<h2>Дни недели</h2>
{bars(s['by_weekday'], WEEKDAYS, 'var(--acc2)')}
<h2>Часы <span class="mut">· чаще всего в {best_hour}:00</span></h2>
{bars(s['by_hour'], [str(h) if h % 3 == 0 else '' for h in range(24)], 'var(--acc)')}

<h2>Топ проектов</h2><ol>{projects}</ol>
<h2>Языки</h2>{langs}
{f'<h2>Слова из коммитов</h2><div class="words">{words}</div>' if words else ''}
{f'<p class="note">Самый насыщенный день: {s["busiest_day"]["date"]} — {s["busiest_day"]["events"]} событий</p>' if s['busiest_day'] else ''}

<footer>Сгенерировано gitlab_wrapped.py · {datetime.now().strftime('%Y-%m-%d %H:%M')}</footer>
</div></body></html>"""


# ----------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="GitLab Wrapped — итоги года")
    ap.add_argument("--url", default=os.getenv("GITLAB_URL", "https://gitlab.com"),
                    help="адрес GitLab (по умолчанию $GITLAB_URL или gitlab.com)")
    ap.add_argument("--token", default=None,
                    help="PAT с read_api. НЕ рекомендуется: виден в истории shell и списке процессов. "
                         "Лучше $GITLAB_TOKEN или интерактивный ввод")
    ap.add_argument("--year", type=int, default=datetime.now().year)
    ap.add_argument("--user", help="username (по умолчанию — владелец токена)")
    ap.add_argument("--out", default=None, help="путь к HTML (по умолчанию gitlab_wrapped_<год>.html)")
    ap.add_argument("--json", dest="json_out", help="сохранить сырые данные в JSON")
    ap.add_argument("--ca-bundle", help="путь к CA-сертификату корпоративного GitLab (вместо --insecure)")
    ap.add_argument("--insecure", action="store_true",
                    help="НЕ проверять SSL-сертификат (опасно: токен можно перехватить)")
    ap.add_argument("--allow-http", action="store_true",
                    help="разрешить http:// (токен уйдёт открытым текстом)")
    args = ap.parse_args()

    # --- URL: только http(s), http — лишь по явному согласию ---
    parts = urlsplit(args.url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        sys.exit(f"Некорректный --url: {args.url!r} (нужен https://host)")
    if parts.username or parts.password:
        sys.exit("Не указывай логин/пароль в --url.")
    if parts.scheme == "http" and not args.allow_http:
        sys.exit("http:// передаст токен открытым текстом. Используй https:// "
                 "или явно добавь --allow-http, если понимаешь риск.")

    # --- Токен: env > интерактивный ввод > --token (с предупреждением) ---
    token = os.getenv("GITLAB_TOKEN") or args.token
    if args.token:
        print("⚠ Токен передан аргументом: он останется в истории shell и виден в списке "
              "процессов. Лучше используй GITLAB_TOKEN.", file=sys.stderr)
    if not token and sys.stdin.isatty():
        token = getpass.getpass("GitLab token (read_api): ").strip()
    if not token:
        sys.exit("Нужен токен: переменная GITLAB_TOKEN или интерактивный ввод")

    verify: bool | str = True
    if args.ca_bundle:
        verify = args.ca_bundle
    if args.insecure:
        print("⚠ Проверка SSL отключена: токен может перехватить любой, кто в середине канала. "
              "Лучше --ca-bundle /path/to/ca.pem", file=sys.stderr)
        verify = False
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    tz = datetime.now().astimezone().tzinfo  # локальная таймзона машины
    gl = GitLab(args.url, token, verify=verify)
    del token
    stats = collect(gl, args.user, args.year, tz)

    print_console(stats)

    out = args.out or f"gitlab_wrapped_{args.year}.html"
    with open_private(out) as f:
        f.write(render_html(stats))
    print(f"✅ HTML-отчёт: {os.path.abspath(out)}")

    if args.json_out:
        with open_private(args.json_out) as f:
            json.dump(stats, f, ensure_ascii=False, indent=2, default=str)
        print(f"✅ JSON: {os.path.abspath(args.json_out)}")


def open_private(path: str):
    """Отчёт содержит названия приватных проектов и MR — права 0600 (на Unix).
    Симлинк на месте файла не переходим (O_NOFOLLOW), чтобы не перезаписать чужое."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


if __name__ == "__main__":
    main()
