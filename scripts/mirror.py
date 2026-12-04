#!/usr/bin/env python3
"""
Зеркало модулей NCALayer.

1. Читает таблицу модулей на странице НУЦ РК
   https://help.pki.gov.kz/ru/ncalayer/obshhie-svedeniya/moduli/ruchnaya-ustanovkaobnovlenie-modulya/
2. Скачивает каждый модуль (.jar) по ссылке из таблицы.
3. Если версия новая (или файл той же версии изменился) — создаёт GitHub Release
   с этим файлом через `gh release create`.
4. Ведёт .github/mirror-state.json (что уже опубликовано, какие ссылки сломаны)
   и перегенерирует README.md: описание + таблица со ссылками на файлы в Releases.

Только стандартная библиотека Python 3.9+, плюс GitHub CLI `gh` для публикации.

Переменные окружения:
  GH_TOKEN / GITHUB_TOKEN   токен для gh (в GitHub Actions задаётся автоматически)
  GITHUB_REPOSITORY         owner/repo, куда публиковать (в Actions задаётся автоматически)
  ALLOW_INSECURE_TLS=1      если сайт отдаёт сертификат, которому не доверяет ОС
                            (частая история с .kz), скачать без проверки TLS.
                            В релизе это будет явно помечено.

Запуск:
  python3 scripts/mirror.py               # проверить и опубликовать новое
  python3 scripts/mirror.py --dry-run     # только проверить, ничего не публиковать
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.message
import hashlib
import html
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

PAGE_URL = ("https://help.pki.gov.kz/ru/ncalayer/obshhie-svedeniya/moduli/"
            "ruchnaya-ustanovkaobnovlenie-modulya/")
ROOT = Path(__file__).resolve().parents[1]          # корень репозитория
STATE_FILE = ROOT / ".github" / "mirror-state.json"
REPORT_FILE = ROOT / "README.md"
DEFAULT_REPO = "Mikita-ala/NCA_module_mirror"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
TIMEOUT = 45
MAX_SIZE = 200 * 1024 * 1024  # 200 МБ — с запасом, модули весят единицы МБ


# ---------------------------------------------------------------- парсинг страницы

@dataclass
class Module:
    name: str
    version: str
    url: str

    @property
    def slug(self) -> str:
        return slugify(self.name)


class _TableParser(HTMLParser):
    """Собирает строки всех таблиц: список ячеек (текст) + первая ссылка в строке."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[list[str], str | None]] = []
        self._in_row = False
        self._in_cell = False
        self._cells: list[str] = []
        self._buf: list[str] = []
        self._href: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._in_row, self._cells, self._href = True, [], None
        elif tag in ("td", "th") and self._in_row:
            self._in_cell, self._buf = True, []
        elif tag == "a" and self._in_row and self._href is None:
            href = dict(attrs).get("href")
            if href:
                self._href = href

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._in_cell:
            self._cells.append(" ".join("".join(self._buf).split()))
            self._in_cell = False
        elif tag == "tr" and self._in_row:
            self.rows.append((self._cells, self._href))
            self._in_row = False

    def handle_data(self, data):
        if self._in_cell:
            self._buf.append(data)


def parse_modules(page_html: str, base_url: str = PAGE_URL) -> list[Module]:
    p = _TableParser()
    p.feed(page_html)
    modules = []
    for cells, href in p.rows:
        if not href or len(cells) < 2:
            continue  # заголовок таблицы или пустая строка
        name = cells[0].strip()
        m = re.search(r"\d+(?:[.\-_]\d+)*", cells[1])
        version = m.group(0) if m else cells[1].strip() or "unknown"
        url = urllib.parse.urljoin(base_url, html.unescape(href.strip()))
        if name:
            modules.append(Module(name, version, url))
    return modules


# ---------------------------------------------------------------- утилиты

_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюяәғқңөұүһі",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o",
     "p", "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu",
     "ya", "a", "g", "k", "n", "o", "u", "u", "h", "i"]))


def slugify(text: str) -> str:
    s = "".join(_TRANSLIT.get(ch, ch) for ch in text.lower())
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "module"


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _ssl_context(insecure: bool) -> ssl.SSLContext:
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def http_get(url: str, dest: Path | None = None, timeout: int = TIMEOUT) -> tuple[bytes | None, dict, bool]:
    """GET с повтором без проверки TLS (если разрешено). Возвращает (body|None, headers, tls_verified)."""
    allow_insecure = os.environ.get("ALLOW_INSECURE_TLS") == "1"
    attempts = [False, True] if allow_insecure else [False]
    last_exc: Exception | None = None
    for insecure in attempts:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=timeout,
                                        context=_ssl_context(insecure)) as resp:
                headers = {k.lower(): v for k, v in resp.headers.items()}
                headers["_final_url"] = resp.geturl()
                if dest is None:
                    return resp.read(MAX_SIZE + 1), headers, not insecure
                size = 0
                with open(dest, "wb") as f:
                    while chunk := resp.read(1 << 16):
                        size += len(chunk)
                        if size > MAX_SIZE:
                            raise RuntimeError("файл больше лимита MAX_SIZE")
                        f.write(chunk)
                return None, headers, not insecure
        except urllib.error.HTTPError:
            raise  # 404 и т.п. — повтор без TLS не поможет
        except (ssl.SSLError, urllib.error.URLError) as e:
            last_exc = e
            reason = getattr(e, "reason", e)
            if not isinstance(reason, ssl.SSLError) and not isinstance(e, ssl.SSLError):
                raise  # не TLS-ошибка (DNS, таймаут) — дальше не пробуем
    assert last_exc is not None
    raise last_exc


def filename_for(module: Module, headers: dict) -> str:
    cd = headers.get("content-disposition", "")
    name = None
    if cd:
        msg = email.message.Message()
        msg["content-disposition"] = cd
        name = msg.get_filename()
    if not name:
        final = urllib.parse.urlparse(headers.get("_final_url", module.url))
        qs = urllib.parse.parse_qs(final.query)
        for key in ("code", "fileName", "filename", "file"):
            if qs.get(key) and qs[key][0].lower().endswith(".jar"):
                name = qs[key][0]
                break
        if not name:
            name = Path(urllib.parse.unquote(final.path)).name
    name = re.sub(r"[^\w.\-]+", "_", Path(name or "").name)
    if not name.lower().endswith(".jar"):
        name = f"{module.slug}-{module.version}.jar"
    return name


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def is_jar(path: Path) -> bool:
    with open(path, "rb") as f:
        return f.read(4) == b"PK\x03\x04"


# ---------------------------------------------------------------- GitHub

def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=check)


def release_exists(tag: str) -> bool:
    return gh("release", "view", tag, check=False).returncode == 0


def publish(module: Module, tag: str, asset: Path, digest: str, tls_verified: bool) -> None:
    notes = [
        f"**{module.name}**, версия {module.version}",
        "",
        f"Источник: {module.url}",
        f"Страница НУЦ РК: {PAGE_URL}",
        f"SHA-256: `{digest}`",
        f"Скачано: {now_iso()}",
    ]
    if not tls_verified:
        notes += ["", "⚠️ Сертификат сайта-источника не прошёл проверку TLS — "
                      "сверяйте SHA-256 с другими источниками."]
    gh("release", "create", tag, str(asset),
       "--title", f"{module.name} {module.version}",
       "--notes", "\n".join(notes))


# ---------------------------------------------------------------- основной цикл

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text("utf-8"))
    return {"modules": {}}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                          "utf-8")


README_HEADER = """# Модули NCALayer

Зеркало модулей NCALayer из списка НУЦ РК. Все файлы лежат в Releases этого репозитория \
и обновляются автоматически: раз в день GitHub Actions проверяет список и выкладывает новые версии.
"""


def write_report(state: dict, repo: str | None) -> None:
    repo = repo or DEFAULT_REPO
    lines = [README_HEADER, "| Модуль | Версия | Скачать |", "|---|---|---|"]
    rows = [m for m in state["modules"].values() if not m.get("removed")]
    for m in sorted(rows, key=lambda m: m["name"].lower()):
        if m.get("tag") and m.get("file"):
            url = f"https://github.com/{repo}/releases/download/{m['tag']}/{m['file']}"
            lines.append(f"| {m['name']} | {m['version']} | [{m['file']}]({url}) |")
        else:
            lines.append(f"| {m['name']} | {m.get('page_version', '—')} | N/A |")
    if not rows:
        lines.append("| — | — | файлы появятся после первого запуска |")
    REPORT_FILE.write_text("\n".join(lines) + "\n", "utf-8")


def run(dry_run: bool) -> int:
    repo = os.environ.get("GITHUB_REPOSITORY")
    print(f"Загружаю страницу {PAGE_URL}")
    for attempt in range(1, 4):
        try:
            body, _, _ = http_get(PAGE_URL, timeout=120)
            break
        except Exception as e:  # noqa: BLE001
            print(f"  попытка {attempt}: {e}")
            if attempt == 3:
                print("❗ Страница НУЦ РК недоступна с этого сервера", file=sys.stderr)
                return 3
    modules = parse_modules(body.decode("utf-8", "replace"))
    if not modules:
        print("❗ На странице не найдено ни одного модуля — вёрстка изменилась?", file=sys.stderr)
        return 2
    print(f"Найдено модулей: {len(modules)}")

    state = load_state()
    seen: set[str] = set()
    published, failed = [], []
    tmp = Path(tempfile.mkdtemp(prefix="ncamods-"))
    try:
        for mod in modules:
            slug = mod.slug
            if slug in seen:  # два модуля с одинаковым названием
                slug = f"{slug}-{len(seen)}"
            seen.add(slug)
            entry = state["modules"].setdefault(slug, {})
            entry.update(name=mod.name, page_version=mod.version, url=mod.url,
                         checked_at=now_iso())
            entry.pop("removed", None)

            work = tmp / slug
            work.mkdir()
            part = work / "download.part"
            try:
                _, headers, tls_ok = http_get(mod.url, dest=part)
                if not is_jar(part):
                    raise RuntimeError("скачан не .jar (вероятно, HTML-страница)")
            except urllib.error.HTTPError as e:
                entry.update(status="error", error=f"HTTP {e.code}")
                failed.append((mod, entry["error"]))
                print(f"  ❌ {mod.name} {mod.version}: {entry['error']}")
                continue
            except Exception as e:  # noqa: BLE001 — сеть ведёт себя как угодно
                msg = str(getattr(e, "reason", e))[:120]
                entry.update(status="error", error=msg)
                failed.append((mod, msg))
                print(f"  ❌ {mod.name} {mod.version}: {msg}")
                continue

            asset = work / filename_for(mod, headers)
            part.rename(asset)
            digest = sha256(asset)
            entry.update(status="ok", error=None)

            if entry.get("sha256") == digest:
                print(f"  =  {mod.name} {mod.version}: без изменений")
                continue

            tag = f"{slug}-v{mod.version}"
            # та же версия, но другой файл — отдельный тег с хэшем
            if entry.get("version") == mod.version or (not dry_run and release_exists(tag)):
                tag = f"{tag}-{digest[:8]}"

            print(f"  ⬆  {mod.name} {mod.version}: новый файл {asset.name} → {tag}")
            if not dry_run:
                if release_exists(tag):
                    print(f"     релиз {tag} уже есть, пропускаю публикацию")
                else:
                    publish(mod, tag, asset, digest, tls_ok)
                entry.update(version=mod.version, sha256=digest, tag=tag,
                             file=asset.name, published_at=now_iso())
            published.append((mod, tag))

        for slug, entry in state["modules"].items():
            if slug not in seen:
                entry["removed"] = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    state["checked_at"] = now_iso()
    if not dry_run:
        save_state(state)
        write_report(state, repo)

    print(f"\nИтого: новых {len(published)}, с ошибками {len(failed)}, всего {len(modules)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true",
                    help="только проверить ссылки, ничего не публиковать и не сохранять")
    args = ap.parse_args()
    if not args.dry_run and not shutil.which("gh"):
        print("Нужен GitHub CLI (gh) — или запустите с --dry-run", file=sys.stderr)
        return 2
    return run(args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
