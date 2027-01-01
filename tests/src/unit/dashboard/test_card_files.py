"""Custom cards split into several files that import each other: a browser
fetches them, so the checks have to load them too."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from custom_components.ha_mcp_tools import card_page

from .._card_definitions_core import (
    card_source,
    cc,
    cd,
    counted_context_calls,
    kept_memory,
)
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import page_cards as page_cards

SPLIT = {"views": [{"cards": [{"type": "custom:split-card"}]}]}


def _split_card(folder: Path) -> Path:
    """A card as bundlers write it: chunks in a folder of their own, one that
    two files share, and a cache buster behind a file name."""
    chunks = folder / "chunks"
    chunks.mkdir(parents=True)
    (chunks / "shared.js").write_text(
        "globalThis.runs=(globalThis.runs||0)+1;const n=globalThis.runs;"
        "function t(){return'ran '+n}export{t as text,n as default};",
        encoding="utf-8",
    )
    (chunks / "base.js").write_text(
        'import{text as x}from"./shared.js?v=2";'
        "class B extends HTMLElement{verdict(){return x()}}export{B};\n"
        "//# sourceMappingURL=base.js.map",
        encoding="utf-8",
    )
    entry = folder / "card.js"
    entry.write_text(
        'import"./chunks/base.js";import{B as $}from"./chunks/base.js";'
        "import d,{text}from'./chunks/shared.js';\n"
        "import * as all from './chunks/shared.js';\n"
        "class C extends ${setConfig(){throw new Error("
        "[this.verdict(),d,text(),all.text()].join())}}"
        "customElements.define('split-card',C);",
        encoding="utf-8",
    )
    return entry


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_split_into_files_is_described_and_checked(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """Newer releases of popular cards ship this way; none of them was checked."""
    entry = _split_card(tmp_path / "card")

    page_cards.refresh([entry], {entry})

    assert page_cards.status()["resources"] == []
    assert page_cards.describe("split-card") is not None
    [notice] = definitions.validate(SPLIT, page_cards)
    assert "ran 1,1,ran 1,ran 1" in notice


def _written_card(folder: Path, imports: str, says: str) -> Path:
    """A card written by hand, which shows ``says`` as its error."""
    entry = folder / "card.js"
    show = f"setConfig() {{ throw new Error({says}); }}"
    entry.write_text(f"{imports}\n{card_source('split-card', show)}", "utf-8")
    return entry


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_written_as_several_files_is_checked(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """One that no bundler touched was called broken, though it works in the
    browser."""
    (tmp_path / "helpers.js").write_text(
        "export const NAME = 'name';\n"
        "export function say(x) { return 'say ' + x; }\n"
        "export async function* later() {}\n"
        "export default class { static word = 'default'; }\n"
        "// export const OLD = 1;\n/* export default old; */\n",
        encoding="utf-8",
    )
    (tmp_path / "named.js").write_text(
        "const type = 'image/*'; export default class Named { static word = 'named'; }\n"
        "Named.word += ' itself';\nexport let later = 'early';\nlater = 'late';\n"
        "// export default old;\n/* export { gone as later } */\n",
        encoding="utf-8",
    )
    entry = _written_card(
        tmp_path,
        "// import { dropped } from './helpers.js';\n"
        "import Base, {\n  NAME, // the name\n  say as tell,\n} from './helpers.js';\n"
        "import Named, { later } from './named.js';",
        "[Base.word, tell(NAME), Named.word, later].join()",
    )

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert "default,say name,named itself,late" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_text_that_looks_like_an_import_loads_no_file(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """An old file commented out ran beside the new one, and a string that held
    an import broke the card."""
    (tmp_path / "old.js").write_text(
        "globalThis.loaded = ' and the old file';", encoding="utf-8"
    )
    entry = _written_card(
        tmp_path,
        "// import './old.js';\nlet a; // import './old.js';\n"
        "/* no longer:\nimport './old.js';\n*/\n"
        "const texts = [\"import './old.js'\", \"import('./old.js')\"];\n"
        "const usage = `\nimport './old.js';\n`;\n"
        "texts.push(usage, /`/, 4 / 2 / 1);\n"
        "import { word } from './word.js';",
        "word + (globalThis.loaded || '') + texts.length",
    )
    (tmp_path / "word.js").write_text("export const word = 'the card';", "utf-8")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith("the card5")


@pytest.mark.usefixtures("fresh_card_state")
def test_a_cards_files_run_in_the_order_it_names_them(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A card whose first file sets up what the next one uses failed."""
    (tmp_path / "setup.js").write_text("globalThis.word = 'set up';", "utf-8")
    core = _written_card(tmp_path, "const { word } = globalThis;", "'' + word")
    core.rename(tmp_path / "core.js")
    entry = tmp_path / "card.js"
    entry.write_text("import './setup.js'; export * from './core.js';", "utf-8")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith("set up")


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize("order", [("shared.js", "card.js"), ("card.js", "shared.js")])
def test_a_resource_another_card_imports_runs_once(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    order: tuple[str, str],
) -> None:
    """What it set up was set up twice, unlike in the browser."""
    (tmp_path / "shared.js").write_text(
        "globalThis.runs = (globalThis.runs || 0) + 1;\n"
        "export const runs = () => globalThis.runs;\nexport default 'shared';",
        encoding="utf-8",
    )
    _written_card(
        tmp_path, "import name, { runs } from './shared.js';", "name + runs()"
    )
    files = [tmp_path / name for name in order]

    page_cards.refresh(files, set(files))

    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith("shared1")


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize(
    "unnamed",
    ["class extends HTMLElement {}", "function () {}", "async function* () {}"],
)
def test_a_card_goes_on_right_behind_an_unnamed_default_export(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    unnamed: str,
) -> None:
    """A minified card has no line break there; it was called broken."""
    entry = _written_card(tmp_path, f"export default {unnamed} (0, String)(1);", "'ok'")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith("ok")


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_may_name_its_imports_below_their_use(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A browser reads them first wherever they stand; the card failed here."""
    (tmp_path / "words.js").write_text("export const word = 'below';", "utf-8")
    entry = _written_card(tmp_path, "const said = word;", "said")
    with entry.open("a", encoding="utf-8") as stream:
        stream.write("\nimport { word } from './words.js';")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith("below")


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize(
    "source",
    [
        "import { word } from './shared.js'; let x = ;",
        "import './throws.js'; import { word } from './shared.js';",
    ],
)
def test_a_broken_card_leaves_the_file_it_shares_to_the_next_card(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    source: str,
) -> None:
    """The save blamed the working card too."""
    (tmp_path / "shared.js").write_text(
        "export const word = 'shared';", encoding="utf-8"
    )
    (tmp_path / "throws.js").write_text("throw new Error('broken');", "utf-8")
    broken = tmp_path / "broken.js"
    broken.write_text(source, encoding="utf-8")
    entry = _written_card(tmp_path, "import { word } from './shared.js';", "word")

    page_cards.refresh([broken, entry], {broken, entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith("shared")


@pytest.mark.usefixtures("fresh_card_state")
def test_files_that_import_each_other_are_named_as_not_loaded(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """Joining them could otherwise go on for ever."""
    (tmp_path / "a.js").write_text(
        "import { b } from './b.js'; export const a = 1;", encoding="utf-8"
    )
    (tmp_path / "b.js").write_text(
        "import { a } from './a.js'; export const b = 1;", encoding="utf-8"
    )
    entry = _written_card(tmp_path, "import { a } from './a.js';", "a")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert f"{entry} (resource could not run in the dashboard page)" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_whose_file_only_passes_on_another_is_checked(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """Some popular cards ship a file that holds nothing but this."""
    (tmp_path / "words.js").write_text(
        "export const a = 'a'; export const c = 'c'; export default 'd';",
        encoding="utf-8",
    )
    (tmp_path / "index.js").write_text(
        "export * from './words.js';\nexport { a as b, default } from './words.js';\n"
        "export * as all from './words.js';\nexport const c = 'own';",
        encoding="utf-8",
    )
    core = _written_card(
        tmp_path,
        "import d, { a, b, c, all } from './index.js';\nexport const z = 1;",
        "[d, a, b, c, all.a].join()",
    ).rename(tmp_path / "core.js")
    entry = tmp_path / "card.js"
    entry.write_text(f"export {{ z as default }} from './{core.name}';", "utf-8")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert "d,a,a,own,a" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_a_name_two_files_pass_on_is_none(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A browser gives a card that looks for it nothing; here it got one of the
    two. A name that comes from one file by two ways stays."""
    (tmp_path / "one.js").write_text("export const a = 1, x = 1;", "utf-8")
    (tmp_path / "two.js").write_text("export const a = 2;", "utf-8")
    (tmp_path / "way.js").write_text("export { b } from './three.js';", "utf-8")
    (tmp_path / "three.js").write_text("export const b = 3;", "utf-8")
    (tmp_path / "all.js").write_text(
        "".join(f"export * from './{n}.js';" for n in ("one", "two", "way", "three")),
        encoding="utf-8",
    )
    entry = _written_card(
        tmp_path, "import * as all from './all.js';", "Object.keys(all).join()"
    )

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith(": b")


def _card_with_an_editor(
    folder: Path, set_config: str = "", editor_file: str = "import(`./editor.js`)"
) -> Path:
    """Its form and its visual editor are files it asks for when they are shown;
    the editor imports the card's own file, which must not run a second time."""
    (folder / "form.js").write_text(
        "export const form = { schema: [{ name: 'from_form', selector: {} }] };",
        encoding="utf-8",
    )
    editor = card_source("split-editor", "setConfig() { throw new Error(says()); }")
    (folder / "editor.js").write_text(
        f"import {{ says }} from './card.js';\n{editor}", encoding="utf-8"
    )
    members = f"""
        setConfig() {{ {set_config} }}
        static async getConfigForm() {{
          if (globalThis.__hass) return (await import('./form.js')).form;
        }}
        static async getConfigElement() {{
          await {editor_file};
          return document.createElement('split-editor');
        }}"""
    entry = folder / "card.js"
    entry.write_text(
        "globalThis.runs = (globalThis.runs || 0) + 1;\n"
        "export const says = () => 'editor of run ' + globalThis.runs;\n"
        + card_source("split-card", members),
        encoding="utf-8",
    )
    return entry


@pytest.mark.usefixtures("fresh_card_state")
def test_an_editor_the_card_loads_later_is_checked(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """Every card of such a set was reported as having no editor that loads."""
    entry = _card_with_an_editor(tmp_path)

    page_cards.refresh([entry], {entry})

    described = page_cards.describe("split-card")
    assert described is not None and described["fields"] is not None
    assert [field["name"] for field in described["fields"]] == ["from_form"]
    [notice] = definitions.validate(SPLIT, page_cards)
    assert "editor of run 1" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_an_editor_whose_files_load_slowly_is_checked(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """On a small board it never answered in the time an editor has."""
    entry = _card_with_an_editor(tmp_path)
    spin = int(card_page.EDITOR_SECONDS * 1500)
    slow = f"const from = Date.now(); while (Date.now() - from < {spin}) {{}}"
    for name in ("form.js", "editor.js"):
        with (tmp_path / name).open("a", encoding="utf-8") as stream:
            stream.write(f"\n{{ {slow} }}")

    page_cards.refresh([entry], {entry})

    described = page_cards.describe("split-card")
    assert described is not None and described["fields"] is not None
    [notice] = definitions.validate(SPLIT, page_cards)
    assert "editor of run 1" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_a_form_too_large_for_its_sandbox_is_not_loaded(
    tmp_path: Path, page_cards: cc.CustomCards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compiling it could run out of memory and crash Home Assistant (#3568)."""
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", 24 * 1024 * 1024)
    entry = _card_with_an_editor(tmp_path, editor_file="Promise.resolve()")
    with (tmp_path / "form.js").open("a", encoding="utf-8") as stream:
        stream.write("\n//" + "x" * 7_500_000)

    with counted_context_calls(monkeypatch, "module") as compiled:
        page_cards.refresh([entry], {entry})
        described = page_cards.describe("split-card")

    assert described is not None and described["fields"] is None
    assert compiled == ["module"]


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_cannot_ask_for_any_other_file(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A card could otherwise read what Home Assistant can."""
    folder = tmp_path / "card"
    folder.mkdir()
    outside = tmp_path / "outside.js"
    outside.write_text("throw new Error('from outside');", encoding="utf-8")
    entry = _card_with_an_editor(folder, editor_file=f"__import({str(outside)!r})")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert "outside.js did not load: no file of the card imports it" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_an_editor_too_large_for_the_page_is_not_loaded(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """Compiling it could run out of memory and crash Home Assistant (#3568)."""
    # Leaves some 20 MB beside the frontend's own modules, half of what it needs.
    fill = kept_memory(card_page.PAGE_MEMORY - 80 * 1024 * 1024)
    entry = _card_with_an_editor(tmp_path, set_config=fill)
    with (tmp_path / "editor.js").open("a", encoding="utf-8") as stream:
        stream.write("\n//" + "x" * 7_000_000)

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert "editor.js did not load: no memory left for it" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_an_import_that_a_browser_refuses_is_not_passed_over(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """After a partial update the card is missing in the browser, while the save
    found nothing wrong with it."""
    (tmp_path / "helpers.js").write_text("export const a = 1;", encoding="utf-8")
    entry = _written_card(tmp_path, "import { gone } from './helpers.js';", "gone")

    page_cards.refresh([entry], {entry})

    [notice] = definitions.validate(SPLIT, page_cards)
    assert f"{entry} (resource could not run in the dashboard page)" in notice


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize("before", [None, "export const word = 'old';"])
def test_a_change_to_an_imported_file_is_noticed(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    before: str | None,
) -> None:
    """The card's own file stays the same. One whose missing file was added was
    called broken until Home Assistant restarted."""
    helpers = tmp_path / "helpers.js"
    if before is not None:
        helpers.write_text(before, encoding="utf-8")
        os.utime(helpers, (1, 1))
    entry = _written_card(tmp_path, "import { word } from './helpers.js';", "word")
    page_cards.refresh([entry], {entry})
    assert "new" not in "".join(definitions.validate(SPLIT, page_cards))

    helpers.write_text("export const word = 'new';", encoding="utf-8")
    page_cards.refresh([entry], {entry})

    assert page_cards.describe("split-card") is not None
    [notice] = definitions.validate(SPLIT, page_cards)
    assert notice.endswith("new")


@pytest.mark.usefixtures("fresh_card_state")
def test_only_files_in_the_cards_folder_are_read(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A card reaches nothing else on the disk, and the save names the card
    whose import was not loaded."""
    (tmp_path / "outside.js").write_text(
        "const secret='from outside';export{secret};", encoding="utf-8"
    )
    folder = tmp_path / "card"
    folder.mkdir()
    entry = folder / "card.js"
    entry.write_text(
        'import{secret as s}from"../outside.js";'
        + card_source("split-card", "setConfig() { throw new Error(s); }"),
        encoding="utf-8",
    )

    page_cards.refresh([entry], {entry})
    notices = definitions.validate(SPLIT, page_cards)

    assert str(entry) in " ".join(notices)
    assert "from outside" not in " ".join(notices)


def test_the_size_limit_counts_every_file_of_a_card(
    tmp_path: Path, custom_cards: cc.CustomCards
) -> None:
    """Many files below the limit would add up to more memory than Home
    Assistant can spare."""
    entry = _split_card(tmp_path / "card")
    for name in ("base.js", "shared.js"):
        with (entry.parent / "chunks" / name).open("a", encoding="utf-8") as stream:
            stream.write("\n//" + "x" * (cc.MAX_SOURCE_BYTES * 6 // 10))

    custom_cards.refresh([entry], {entry})

    assert custom_cards.status()["resources"] == [
        {"resource": str(entry), "reason": "source size limit"}
    ]
