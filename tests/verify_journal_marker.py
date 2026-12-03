r"""Автоперевірка маркера теки журналів Claude Code.

Чому цей тест існує окремо: `verify_sources.py` перевіряє АДАПТЕРИ
(`claude_code.discover()`) на фікстурі з текою, названою буквально
`fixture`, тож маркерну логіку `_sources()` він не торкається. Через це
дефект «точка не замінювалась» пройшов 37 зелених перевірок, а наслідок
був мовчазний: `sessions_seen: 0` читається як «сесій не було», а не як
«шукали не там».

Шляхи тут СИНТЕТИЧНІ навмисно: `verify_public_paths` забороняє машинні
шляхи в публічному тексті, і обходити цей гейт склеюванням рядків було б
обманом перевірки, а не виправленням. Реальні числа знімка 2026-12-03
лишені в докстрінгу `journal_marker`, без літералів шляхів.

Реверси, без яких тест нічого не доводить:

* шлях БЕЗ точки мусить давати той самий маркер, що й раніше — інакше
  виправлення зламало б уже працюючі репозиторії;
* шлях ІЗ точкою мусить влучати у відповідну теку — це сам дефект, і
  тест мусить падати на старій редакції (перевірка 6);
* збіг мусить лишатися префіксним, щоб worktree того самого проєкту
  (`<slug>--claude-worktrees-...`) далі знаходились;
* маркер не має влучати в ІНШИЙ проєкт зі схожим початком — інакше
  виправлення принесло б чужі сесії в чужу зону.

ВІДОМА МЕЖА, закріплена перевіркою 5a: збіг префіксний в ОБА боки, тож
коротший шлях (`/srv/shop`) тягне теку довшого (`-srv-shop-loc`). Це
успадковано з первісної редакції `startswith`, а не внесено заміною
точки. Справжнє лікування — відбір за полем `cwd` усередині журналу, як
уже роблять гілки Codex і OpenCode; тут лише закріплено наявну поведінку,
щоб майбутнє виправлення було видно падінням, а не тишею.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.index_agent_history import journal_marker  # noqa: E402

# Слаги у форматі Claude Code для синтетичних шляхів нижче.
FOLDERS = (
    "-srv-shop-loc",
    "-srv-shop-loc--claude-worktrees-musing-jones-ebc8c5",
    "-srv-shop-two-loc",
    "-srv-portal-one",
    "-srv-plain",
)


def matches(repo: str) -> list[str]:
    marker = journal_marker(Path(repo))
    return [f for f in FOLDERS if f.lower().startswith(marker)]


def old_marker(repo: str) -> str:
    """Стара редакція: точку не заміняла."""
    return (str(repo).replace(":", "-").replace("\\", "-")
            .replace("/", "-").lower())


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    # 1. Шлях без точки: поведінка не змінилась.
    checks.append(("шлях без точки дає незмінний маркер",
                   journal_marker(Path("/srv/plain")) == "-srv-plain",
                   journal_marker(Path("/srv/plain"))))

    # 2. Сам дефект: шлях із точкою мусить влучати.
    hit = matches("/srv/shop.loc")
    checks.append(("шлях із точкою влучає в теку журналів",
                   "-srv-shop-loc" in hit, str(hit)[:40]))

    # 3. Префіксний збіг: worktree того самого проєкту знаходиться.
    checks.append(("worktree того самого проєкту знайдено",
                   any("claude-worktrees" in f for f in hit), str(len(hit))))

    # 4. Точка в іншій позиції: `portal.one` теж мусить влучати.
    one = matches("/srv/portal.one")
    checks.append(("точка перед іншим суфіксом влучає",
                   one == ["-srv-portal-one"], str(one)))

    # 5. Реверс проти над-збігу в ОДНОМУ напрямі: довший маркер не тягне
    #    сусіда. `shop.loc` НЕ має тягнути `shop-two.loc`.
    checks.append(("маркер не тягне сусідній проєкт",
                   all("shop-two" not in f for f in hit), str(hit)[:40]))

    # 5a. НАЗВАНА МЕЖА, а не покриття. У зворотному напрямі збіг Є:
    #     коротший шлях тягне теку довшого, бо відбір префіксний
    #     (`startswith`) і це успадковано з первісної редакції, не внесено
    #     виправленням точки. Перевірка закріплює НИНІШНЮ поведінку, щоб
    #     майбутнє виправлення було видно падінням саме тут, а не тишею.
    #     Справжнє лікування — відбір за полем `cwd` усередині журналу
    #     (так уже роблять гілки Codex і OpenCode), а не за іменем теки.
    short = matches("/srv/shop")
    checks.append(("ВІДОМА МЕЖА: коротший шлях тягне чужу теку",
                   "-srv-shop-loc" in short, str(short)[:40]))

    # 6. Реверс на старій редакції: без заміни точки влучань нуль.
    #    Доводить, що тест ловить дефект, а не проходить завжди.
    old_hits = [f for f in FOLDERS
                if f.lower().startswith(old_marker("/srv/shop.loc"))]
    checks.append(("стара редакція дала б нуль влучань",
                   old_hits == [], str(old_hits)))

    # 7. Розділювач Windows теж зводиться до дефіса (без літерала диска).
    checks.append(("зворотний слеш зводиться до дефіса",
                   journal_marker(Path(r"\srv\shop.loc")) == "-srv-shop-loc",
                   journal_marker(Path(r"\srv\shop.loc"))))

    good = 0
    for label, ok, detail in checks:
        print(f"  {'ok  ' if ok else 'FAIL'} {label:48} | {detail[:40]}")
        good += int(ok)
    print(f"ВЕРДИКТ: маркер теки журналів ({good}/{len(checks)})")
    return 0 if good == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
