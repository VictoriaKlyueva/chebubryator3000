"""GitHub: issues, pull requests, ревью, Actions, файлы, публикация ветки (FR-AST-005, FR-TEAM-002).

Чтение — инструментами агента через цепочку политики; запись (issue, PR, комментарий, слияние, публикация ветки) —
только через аутбокс (ADR-0023). Аутентификация: токен из хранилища секретов (``GITHUB_TOKEN``), иначе переменная
окружения, иначе — ``gh auth token``. Идемпотентность: повтор не создаёт дубль — PR ищется по ветке, issue, комментарий
и коммит — по невидимой метке ключа в теле. Публикация ветки идёт через Git Data API из процесса ядра: песочнице не нужны
ни сеть, ни токен. Входящие события (FR-AST-005): вебхук и опрос изменений репозитория — разобранное событие забирает
служба триггеров.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping

from chebubryator3000.core.connectors.base import Conflict, Connector, ConnectorAction, ConnectorReadTool, ParsedEvent, Rejected, header_of, hidden_marker, marker
from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.paths import secret_tier
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.tools.base import Tool, ToolContext, relative_to_root

API_VERSION = "2022-11-28"
FILE_LIMIT = 20_000
BODY_LIMIT = 4_000
PUSH_FILE_LIMIT = 1_000_000  # один текстовый файл публикации
PUSH_TOTAL_LIMIT = 8_000_000  # вся публикация ветки; больше — git-ом на хосте


def _branch_ok(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._/\-]+", name)) and not name.startswith(("-", "/", ".")) and ".." not in name and "//" not in name and not name.endswith(("/", ".", ".lock"))


def push_payload(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Файлы публикации читаются из рабочей области в момент предложения (FR-TEAM-002): человек и журнал видят, что уйдёт.
    Секреты, не-текст и слишком большие файлы не публикуются (I-17)."""
    files: list[dict[str, Any]] = []
    total = 0
    for raw in args.get("files") or []:
        path = ctx.resolve(str(raw))
        relative = relative_to_root(path, ctx.root)
        if Path(relative).is_absolute() or not path.is_file():
            raise ConnectorError(f"Файл публикации «{raw}» не найден в рабочей области", code="connector.payload")
        if secret_tier(path.name):
            raise ConnectorError(f"«{relative}» похож на файл с секретом: через коннектор он не публикуется (I-17)", code="connector.payload")
        data = path.read_bytes()
        total += len(data)
        if b"\x00" in data or len(data) > PUSH_FILE_LIMIT or total > PUSH_TOTAL_LIMIT:
            raise ConnectorError(f"«{relative}» коннектор не публикует (не текст или слишком велик): закоммитьте и отправьте его git-ом", code="connector.payload")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ConnectorError(f"«{relative}» не в UTF-8: коннектор публикует только текст в UTF-8", code="connector.payload") from exc
        files.append({"path": relative, "content": text, "executable": bool(path.stat().st_mode & 0o111)})
    if not files:
        raise ConnectorError("В действии github.push_branch не заданы файлы публикации (files)", code="connector.payload")
    return {"request": args, "files": files}


def _text(value: Any, limit: int) -> str:
    return str(value or "")[:limit]


def _with_marker(body: Any, key: str) -> str:
    text = str(body or "")
    return text + ("\n\n" if text else "") + hidden_marker(key)


def _issue_summary(item: dict[str, Any], *, existed: bool = False) -> dict[str, Any]:
    return {"number": item.get("number"), "key": str(item.get("number")), "title": item.get("title"), "state": item.get("state"), "url": item.get("html_url"), "labels": [label.get("name") for label in item.get("labels") or []], "existed": existed}


def _pr_summary(item: dict[str, Any], *, existed: bool = False) -> dict[str, Any]:
    head = (item.get("head") or {}).get("ref")
    return {"number": item.get("number"), "key": str(item.get("number")), "title": item.get("title"), "state": item.get("state"), "merged": bool(item.get("merged")), "head": head, "base": (item.get("base") or {}).get("ref"), "url": item.get("html_url"), "existed": existed}


def _object(item: dict[str, Any], *, pull: bool, author: Any, body: str) -> dict[str, Any]:
    """Issue или pull request как объект события: ключ, заголовок, метки, ссылка, автор и текст."""
    return {**(_pr_summary(item) if pull else _issue_summary(item)), "key": f"#{item.get('number')}", "id": item.get("id"), "pull": pull, "author": author, "body": _text(body, BODY_LIMIT), "updated": item.get("updated_at")}


ACTION_NAMES = {"opened": "created", "edited": "updated"}


def github_webhook_event(payload: dict[str, Any], headers: Mapping[str, str] | None) -> ParsedEvent:
    """Вебхук GitHub → событие: ``ping``, ``issue_<действие>``, ``pull_<действие>``, ``comment_<действие>``,
    ``review_<действие>``, ``check_<итог>``. Идентификатор строится из содержимого — объект и отметка времени,
    номер комментария или ревью: повторная доставка и опрос того же изменения дают один и тот же ключ."""
    name = header_of(headers, "X-GitHub-Event")
    action = str(payload.get("action") or "")
    if payload.get("ping") or name == "ping":
        return "ping", "ping", {}
    run = payload.get("workflow_run") or payload.get("check_run") or {}
    if run:
        kind = f"check_{run.get('conclusion') or run.get('status') or 'updated'}"
        data = {"key": f"#{run.get('run_number') or run.get('id')}", "title": str(run.get("name") or ""), "url": run.get("html_url") or run.get("details_url"), "author": (run.get("actor") or run.get("sender") or {}).get("login"), "status": run.get("conclusion") or run.get("status")}
        return f"run:{run.get('id')}:{run.get('head_sha')}", kind, data
    pull, issue, comment, review = payload.get("pull_request") or {}, payload.get("issue") or {}, payload.get("comment"), payload.get("review")
    item = pull or issue
    if not item:
        kind = f"other:{name or 'unknown'}"
        return stable_hash([name, action, payload], length=16), kind, {}
    is_pull = bool(pull) or "pull_request" in issue
    what = "pull" if is_pull else "issue"
    verb = ACTION_NAMES.get(action, action or "updated")
    if review is not None and comment is None:
        kind, author, body, identity = f"review_{verb}", (review.get("user") or {}).get("login"), str(review.get("body") or ""), f"review:{review.get('id')}"
    elif comment is not None:
        kind, author, body, identity = f"comment_{verb}", (comment.get("user") or {}).get("login"), str(comment.get("body") or ""), f"comment:{comment.get('id')}"
    else:
        kind, author, body, identity = f"{what}_{verb}", (item.get("user") or {}).get("login"), str(item.get("body") or ""), str(item.get("updated_at"))
    return f"{item.get('id')}:{identity}", kind, _object(item, pull=is_pull, author=author, body=body)


class GitHubConnector(Connector):
    name = "github"
    default_base_url = "https://api.github.com"
    actions = {
        "create_issue": ConnectorAction(
            "create_issue",
            Effect.ADDITIVE,
            "Создать issue в репозитории проекта (уходит через аутбокс — после гейта)",
            ("GITHUB_TOKEN",),
            "github_create_issue",
            {
                "type": "object",
                "properties": {"title": {"type": "string", "maxLength": 256}, "body": {"type": "string"}, "labels": {"type": "array", "items": {"type": "string"}}},
                "required": ["title"],
                "additionalProperties": False,
            },
        ),
        "open_pr": ConnectorAction(
            "open_pr",
            Effect.ADDITIVE,
            "Открыть pull request из ветки (уходит через аутбокс — после гейта)",
            ("GITHUB_TOKEN",),
            "github_open_pr",
            {
                "type": "object",
                "properties": {"head": {"type": "string", "description": "Ветка с изменениями"}, "base": {"type": "string", "description": "Целевая ветка (по умолчанию — основная ветка репозитория)"}, "title": {"type": "string"}, "body": {"type": "string"}, "draft": {"type": "boolean"}},
                "required": ["head", "title"],
                "additionalProperties": False,
            },
        ),
        "comment": ConnectorAction(
            "comment",
            Effect.ADDITIVE,
            "Комментарий к issue или pull request (уходит через аутбокс — после гейта)",
            ("GITHUB_TOKEN",),
            "github_comment",
            {
                "type": "object",
                "properties": {"issue": {"type": "string", "description": "Номер issue или PR"}, "body": {"type": "string"}},
                "required": ["issue", "body"],
                "additionalProperties": False,
            },
        ),
        "merge_pr": ConnectorAction(
            "merge_pr",
            Effect.MODIFY,
            "Слить pull request (уходит через аутбокс; по умолчанию — с одобрения человека)",
            ("GITHUB_TOKEN",),
            "github_merge_pr",
            {
                "type": "object",
                "properties": {"number": {"type": "integer"}, "method": {"type": "string", "enum": ["squash", "merge", "rebase"]}},
                "required": ["number"],
                "additionalProperties": False,
            },
        ),
        "push_branch": ConnectorAction(
            "push_branch",
            Effect.ADDITIVE,
            "Опубликовать файлы рабочей области веткой в репозитории проекта (уходит через аутбокс — после гейта); затем откройте pull request",
            ("GITHUB_TOKEN",),
            "github_push_branch",
            {
                "type": "object",
                "properties": {
                    "branch": {"type": "string", "description": "Ветка в репозитории: новая или существующая, не основная; коммит ложится поверх её головы"},
                    "message": {"type": "string", "maxLength": 1000, "description": "Описание коммита"},
                    "files": {"type": "array", "items": {"type": "string"}, "description": "Текстовые файлы рабочей области (относительные пути)"},
                    "base": {"type": "string", "description": "Откуда создаётся новая ветка (по умолчанию — основная ветка репозитория)"},
                },
                "required": ["branch", "message", "files"],
                "additionalProperties": False,
            },
            prepare=push_payload,
            request_key="request",
        ),
    }

    def __init__(self, context: Any) -> None:
        super().__init__(context)
        self._token: str | None = None
        self._default_branch: str | None = None

    # --- аутентификация и адреса ---------------------------------------------------------------------------------
    def token(self) -> str:
        """Токен из хранилища — всегда свежий: владелец добавляет его из интерфейса без перезапуска ядра (FR-ROLE-010).
        Запасные источники (переменные окружения, ``gh``) читаются один раз."""
        stored = self.context.secrets.get("GITHUB_TOKEN")
        if stored:
            return stored
        if self._token is None:
            self._token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or self._gh_token()
        return self._token

    @staticmethod
    def _gh_token() -> str:
        """Токен установленного `gh` (аутентификация через CLI); значение сразу уходит в заголовок и нигде не логируется."""
        try:
            done = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10, shell=False, check=False)
        except (OSError, subprocess.SubprocessError):
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""

    def auth_headers(self) -> dict[str, str]:
        headers = {"X-GitHub-Api-Version": API_VERSION}
        token = self.token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def repo(self) -> str:
        repo = self.context.setting("repo")
        if "/" not in repo:
            raise ConnectorError("В config.yaml у коннектора github не задан репозиторий: connectors.github.repo: owner/name", code="connector.config")
        return repo

    # --- запись (аутбокс) ------------------------------------------------------------------------------------------
    async def send(self, action: str, payload: dict[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        return await getattr(self, f"_{action}")(payload, idempotency_key)

    async def _create_issue(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        repo = self.repo()
        found = await self._marked_issue(repo, key)
        if found is not None:
            return found
        body: dict[str, Any] = {"title": str(payload.get("title") or ""), "body": _with_marker(payload.get("body"), key)}
        if payload.get("labels"):
            body["labels"] = [str(label) for label in payload["labels"]]
        data = await self._json("POST", f"/repos/{repo}/issues", what="создание issue", json_body=body, headers={"Idempotency-Key": key})
        return _issue_summary(data)

    async def _marked_issue(self, repo: str, key: str) -> dict[str, Any] | None:
        """Issue с этой меткой ключа уже создан — повтор отправки возвращает его, а не дубль."""
        items = await self._json("GET", f"/repos/{repo}/issues", what="поиск issue по ключу", params={"state": "all", "per_page": 50, "sort": "created", "direction": "desc"})
        for item in items or []:
            if "pull_request" not in item and marker(key) in str(item.get("body") or ""):
                return _issue_summary(item, existed=True)
        return None

    async def _open_pr(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        repo = self.repo()
        head = str(payload.get("head") or "")
        base = str(payload.get("base") or "") or await self.default_branch(repo)
        existing = await self._json("GET", f"/repos/{repo}/pulls", what="поиск pull request", params={"head": f"{repo.split('/')[0]}:{head}", "state": "open"})
        if existing:
            return _pr_summary(existing[0], existed=True)
        data = await self._json(
            "POST",
            f"/repos/{repo}/pulls",
            what="создание pull request",
            json_body={"title": str(payload.get("title") or ""), "head": head, "base": base, "body": _with_marker(payload.get("body"), key), "draft": bool(payload.get("draft"))},
            headers={"Idempotency-Key": key},
        )
        return _pr_summary(data)

    async def default_branch(self, repo: str) -> str:
        if self._default_branch is None:
            data = await self._json("GET", f"/repos/{repo}", what="репозиторий")
            self._default_branch = str(data.get("default_branch") or "main")
        return self._default_branch

    # --- входящие события (опрос и вебхук) ------------------------------------------------------------------------
    def webhook_event(self, payload: dict[str, Any], headers: Mapping[str, str] | None) -> ParsedEvent | None:
        return github_webhook_event(payload, headers)

    async def triggers(self, since: str, *, filter: str = "") -> list[ParsedEvent]:
        """Issues и pull requests, изменённые с ``since``: созданные за период — ``issue_created``/``pull_opened``,
        остальные — обновления. Одно событие на каждую отметку изменения объекта."""
        repo = self.repo()
        items = await self._json("GET", f"/repos/{repo}/issues", what="опрос событий", params={"state": "all", "sort": "updated", "direction": "asc", "since": since, "per_page": 100})
        found: list[ParsedEvent] = []
        for item in items or []:
            pull = "pull_request" in item
            created = str(item.get("created_at") or "") >= since
            kind = ("pull_opened" if created else "pull_updated") if pull else ("issue_created" if created else "issue_updated")
            found.append((f"{item.get('id')}:{item.get('updated_at')}", kind, _object(item, pull=pull, author=(item.get("user") or {}).get("login"), body=str(item.get("body") or ""))))
        return found

    async def _comment(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        repo = self.repo()
        number = str(payload.get("issue") or "")
        if not number.isdigit():
            raise ConnectorError("В действии github.comment не задан номер issue или PR (issue)", code="connector.payload")
        comments = await self._json("GET", f"/repos/{repo}/issues/{number}/comments", what="поиск комментария по ключу", params={"per_page": 100})
        for comment in comments or []:
            if marker(key) in str(comment.get("body") or ""):
                return {"id": comment.get("id"), "url": comment.get("html_url"), "existed": True}
        data = await self._json("POST", f"/repos/{repo}/issues/{number}/comments", what="комментарий", json_body={"body": _with_marker(payload.get("body"), key)}, headers={"Idempotency-Key": key})
        return {"id": data.get("id"), "url": data.get("html_url")}

    async def _merge_pr(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        repo = self.repo()
        number = int(payload.get("number") or 0)
        if number <= 0:
            raise ConnectorError("В действии github.merge_pr не задан номер pull request (number)", code="connector.payload")
        pull = await self._json("GET", f"/repos/{repo}/pulls/{number}", what="pull request")
        if pull.get("merged"):
            return {"number": number, "merged": True, "sha": (pull.get("merge_commit_sha") or "")[:12], "existed": True}
        data = await self._json("PUT", f"/repos/{repo}/pulls/{number}/merge", what="слияние pull request", json_body={"merge_method": str(payload.get("method") or "squash")}, headers={"Idempotency-Key": key})
        return {"number": number, "merged": bool(data.get("merged", True)), "sha": str(data.get("sha") or "")[:12]}

    async def _ref(self, repo: str, branch: str) -> str | None:
        """Коммит, на который указывает ветка; ``None`` — ветки нет."""
        try:
            data = await self._json("GET", f"/repos/{repo}/git/refs/heads/{branch}", what="ветка")
        except Rejected as exc:
            if exc.status == 404:
                return None
            raise
        return str((data.get("object") or {}).get("sha") or "") or None

    async def _pushed(self, repo: str, branch: str, key: str) -> dict[str, Any] | None:
        """Повтор отправки: коммит с этой меткой ключа уже в истории ветки — нового не создаём."""
        commits = await self._json("GET", f"/repos/{repo}/commits", what="история ветки", params={"sha": branch, "per_page": 30})
        for item in commits or []:
            if marker(key) in str((item.get("commit") or {}).get("message") or ""):
                return {"branch": branch, "commit": str(item.get("sha") or "")[:12], "existed": True}
        return None

    async def _push_branch(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        """Публикация ветки через Git Data API (FR-TEAM-002): блобы → дерево поверх головы → коммит → ссылка, без force.
        Прямая запись в основную ветку не выполняется."""
        repo = self.repo()
        request = payload.get("request") if isinstance(payload.get("request"), dict) else payload
        branch = str(request.get("branch") or "").strip()
        default = await self.default_branch(repo)
        if not _branch_ok(branch):
            raise ConnectorError("В действии github.push_branch имя ветки (branch) не задано или недопустимо", code="connector.payload")
        if branch == default:
            raise ConnectorError(f"Прямая запись в основную ветку «{default}» через коннектор не выполняется: опубликуйте ветку и откройте pull request", code="connector.payload")
        head = await self._ref(repo, branch)
        if head is not None and (found := await self._pushed(repo, branch, key)) is not None:
            return found
        parent = head if head is not None else await self._ref(repo, str(request.get("base") or "") or default)
        if parent is None:
            raise ConnectorError("Базовая ветка не найдена: у репозитория нет коммитов — первый коммит делает человек", code="connector.payload")
        message = str(request.get("message") or "").strip()
        if not message:
            raise ConnectorError("В действии github.push_branch не задано описание коммита (message)", code="connector.payload")
        base_tree = (await self._json("GET", f"/repos/{repo}/git/commits/{parent}", what="родительский коммит")).get("tree") or {}
        entries = []
        for item in payload.get("files") or []:
            blob = await self._json("POST", f"/repos/{repo}/git/blobs", what="файл публикации", json_body={"content": item["content"], "encoding": "utf-8"})
            entries.append({"path": item["path"], "mode": "100755" if item.get("executable") else "100644", "type": "blob", "sha": blob.get("sha")})
        tree = (await self._json("POST", f"/repos/{repo}/git/trees", what="дерево публикации", json_body={"base_tree": base_tree.get("sha"), "tree": entries})).get("sha")
        commit = await self._json("POST", f"/repos/{repo}/git/commits", what="коммит публикации", json_body={"message": _with_marker(message, key), "tree": tree, "parents": [parent]})
        try:
            if head is None:
                await self._json("POST", f"/repos/{repo}/git/refs", what="ветка публикации", json_body={"ref": f"refs/heads/{branch}", "sha": commit.get("sha")})
            else:
                await self._json("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", what="ветка публикации", json_body={"sha": commit.get("sha"), "force": False})
        except Rejected as exc:
            raise Conflict(f"Ветка «{branch}» ушла вперёд, пока шла публикация: {exc}") from exc
        return {"branch": branch, "commit": str(commit.get("sha") or "")[:12], "parent": parent[:12], "files": len(entries), "created": head is None, "url": f"https://github.com/{repo}/tree/{branch}", "existed": False}

    # --- чтение (инструменты агента) -------------------------------------------------------------------------------
    def tools(self) -> list[Tool]:
        host = self.host()
        return [
            ConnectorReadTool(
                self.name,
                "github_search_issues",
                "Найти issues и pull requests репозитория проекта (GitHub): номер, заголовок, состояние, метки, ссылка.",
                {"type": "object", "properties": {"query": {"type": "string", "description": "Строка поиска (слова, is:open, label:bug, author:…)"}, "state": {"type": "string", "enum": ["open", "closed", "all"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["query"], "additionalProperties": False},
                self.search_issues,
                host_name=host,
            ),
            ConnectorReadTool(
                self.name,
                "github_list_runs",
                "Прогонки GitHub Actions репозитория: ветка, статус, завершение — «какие CI упали».",
                {"type": "object", "properties": {"branch": {"type": "string"}, "status": {"type": "string", "enum": ["failure", "success", "cancelled", "in_progress", "queued", "all"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "additionalProperties": False},
                self.list_runs,
                host_name=host,
            ),
            ConnectorReadTool(
                self.name,
                "github_get_pr",
                "Pull request GitHub: ветки, состояние, описание и отзывы ревьюеров.",
                {"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"], "additionalProperties": False},
                self.get_pr,
                host_name=host,
            ),
            ConnectorReadTool(
                self.name,
                "github_get_file",
                "Прочитать файл из репозитория GitHub (по ветке или коммиту).",
                {"type": "object", "properties": {"path": {"type": "string"}, "ref": {"type": "string", "description": "Ветка, тег или коммит (по умолчанию — основная ветка)"}}, "required": ["path"], "additionalProperties": False},
                self.get_file,
                host_name=host,
            ),
        ]

    async def search_issues(self, args: dict[str, Any]) -> Any:
        repo = self.repo()
        state = str(args.get("state") or "open")
        query = f"{args['query']} repo:{repo}" + ("" if state == "all" else f" is:{state}")
        data = await self._json("GET", "/search/issues", what="поиск issues", params={"q": query, "per_page": int(args.get("limit") or 20)})
        return {"total": data.get("total_count"), "items": [_issue_summary(item) for item in data.get("items") or []]}

    async def list_runs(self, args: dict[str, Any]) -> Any:
        repo = self.repo()
        params: dict[str, Any] = {"per_page": int(args.get("limit") or 20)}
        if args.get("branch"):
            params["branch"] = str(args["branch"])
        status = str(args.get("status") or "failure")
        if status != "all":
            params["status"] = status
        data = await self._json("GET", f"/repos/{repo}/actions/runs", what="прогонки Actions", params=params)
        keys = ("id", "name", "workflow_name", "head_branch", "event", "status", "conclusion", "created_at")
        return {"runs": [{**{key: run.get(key) for key in keys}, "url": run.get("html_url")} for run in data.get("workflow_runs") or []]}

    async def get_pr(self, args: dict[str, Any]) -> Any:
        repo = self.repo()
        number = int(args.get("number") or 0)
        pull = await self._json("GET", f"/repos/{repo}/pulls/{number}", what="pull request")
        reviews = await self._json("GET", f"/repos/{repo}/pulls/{number}/reviews", what="отзывы ревьюеров", params={"per_page": 50})
        return {
            **_pr_summary(pull),
            "user": (pull.get("user") or {}).get("login"),
            "body": _text(pull.get("body"), 2000),
            "reviews": [{"user": (review.get("user") or {}).get("login"), "state": review.get("state"), "body": _text(review.get("body"), 300)} for review in reviews or []],
        }

    async def get_file(self, args: dict[str, Any]) -> Any:
        repo = self.repo()
        path = str(args.get("path") or "").strip("/")
        params = {"ref": str(args["ref"])} if args.get("ref") else {}
        data = await self._json("GET", f"/repos/{repo}/contents/{path}", what="файл", params=params)
        if isinstance(data, list):
            return {"path": path, "entries": [{"name": entry.get("name"), "type": entry.get("type"), "size": entry.get("size")} for entry in data]}
        raw = base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")
        return {"path": data.get("path"), "sha": data.get("sha"), "size": data.get("size"), "content": raw[:FILE_LIMIT], "truncated": len(raw) > FILE_LIMIT}
