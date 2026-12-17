"""Physical pagination of already rendered panels, independent of history callbacks."""

from copy import deepcopy

import pytest
from hermes_lark_streaming.cardkit.budget import (
    CARD_BUDGET_BYTES,
    CARD_ELEMENT_LIMIT,
    card_fits,
    count_elements,
    json_size,
)
from hermes_lark_streaming.cardkit.cards import card_visible_text, paginate_card
from hermes_lark_streaming.cardkit.elements import (
    _build_background_review_panel,
    _build_error_panel,
    _build_reasoning_round_title,
    _build_tool_step_elements,
    _collapse_hint,
    _reasoning_body_element,
    build_unified_panel,
)
from hermes_lark_streaming.cardkit.md import _open_fence_at_end


def raw_card(*elements):
    return {"schema": "2.0", "config": {"update_multi": True}, "body": {"elements": list(elements)}}


def process(rows, *, expanded=False):
    panel = build_unified_panel(reasoning_rounds=[], tool_steps=[], expanded=expanded)
    return {**panel, "elements": rows}


def fragments(card):
    original = deepcopy(card)
    panel, = original["body"]["elements"]
    pages = paginate_card(card)
    assert card == original
    assert len(pages) > 1
    result = []
    for page in pages:
        assert card_fits(page)
        part, = page["body"]["elements"]
        assert part == {**panel, "elements": part["elements"]}
        assert part["elements"]
        result.append(part["elements"])
    return result


@pytest.mark.parametrize("expanded", [False, True])
def test_large_panel_retains_every_row_and_expansion_state(expanded):
    rows = [{"tag": "markdown", "content": f"raw-{i:03d} " + "数据" * 650} for i in range(40)]
    card = raw_card(process(rows, expanded=expanded))
    assert json_size(card) > 150 * 1024
    assert [r for page in fragments(card) for r in page] == rows


def test_element_limit_alone_preserves_existing_hint_and_size():
    hint = _collapse_hint("还有 3 项已折叠", None)
    hint["text_size"] = "hls_notice"
    rows = [hint, *({"tag": "markdown", "content": str(i)} for i in range(CARD_ELEMENT_LIMIT))]
    card = raw_card(process(rows))
    assert json_size(card) < CARD_BUDGET_BYTES and count_elements(card) > CARD_ELEMENT_LIMIT
    assert [r for page in fragments(card) for r in page] == rows


@pytest.mark.parametrize("interactive", [False, True])
def test_tool_details_and_reasoning_stay_with_their_titles(interactive):
    groups = []
    for i in range(18):
        tool = _build_tool_step_elements({
            "title": f"Tool {i}", "detail": f"item-{i}", "result_block": {"content": "结果" * 640},
        })
        if interactive:
            tool[1] = {"tag": "interactive_container", "elements": [tool[1]]}
        groups.append(tool)
        groups.append([_build_reasoning_round_title(i + 1, 50, True), _reasoning_body_element("思考" * 410)])
    rows = [row for group in groups for row in group]
    boundaries = set()
    n = 0
    for group in groups:
        n += len(group)
        boundaries.add(n)
    seen = []
    for part in fragments(raw_card(process(rows))):
        seen.extend(part)
        assert len(seen) in boundaries
    assert seen == rows


def test_event_fitting_a_continuation_is_not_split_for_the_first_header():
    prefix = {"tag": "markdown", "content": "earlier"}
    group = _build_tool_step_elements({"title": "Tool", "detail": "detail", "result_block": {"content": "result"}})
    card = raw_card(process([prefix, *group]))
    card["header"] = {"title": {"tag": "plain_text", "content": "First page"}}
    group[-1]["content"] += "x" * (CARD_BUDGET_BYTES - json_size(card) + 50)
    assert card_fits(raw_card(process(group)))
    assert fragments(card) == [[prefix], group]


def test_tool_output_that_only_overflows_inside_panel_splits_after_detail():
    group = _build_tool_step_elements({
        "title": "Read file", "detail": "example.log", "result_block": {"content": "龘" * 7800},
    })
    assert card_fits(raw_card(group[-1]))
    assert not card_fits(raw_card(process([group[-1]])))
    parts = fragments(raw_card(process(group)))
    assert parts[0][:2] == group[:2]
    output = [r for part in parts for r in part][2:]
    assert all(r["tag"] == "markdown" and not _open_fence_at_end(r["content"]) for r in output)
    assert sum(r["content"].count("龘") for r in output) == 7800


def test_unsupported_oversized_component_is_not_silently_dropped():
    row = {"tag": "img", "img_key": "x" * CARD_BUDGET_BYTES}
    with pytest.raises(ValueError, match="cannot fit"):
        paginate_card(raw_card(process([row])))


def test_single_large_localized_fence_preserves_lines_and_unique_id():
    lines = [f"entry-{i:04d}" for i in range(2400)]
    row = {
        "tag": "markdown", "element_id": "long_output", "content": "```text\n" + "\n".join(lines) + "\n```",
        "i18n_content": {"zh_cn": "数据" * 8000}, "text_size": "notation",
    }
    pieces = [r for part in fragments(raw_card(process([row]))) for r in part]
    assert [p["element_id"] for p in pieces if "element_id" in p] == ["long_output"]
    assert all(not _open_fence_at_end(p["content"]) and p["text_size"] == "notation" for p in pieces)
    assert [s for p in pieces for s in p["content"].splitlines() if s.startswith("entry-")] == lines
    assert "".join(p["i18n_content"]["zh_cn"].strip() for p in pieces) == row["i18n_content"]["zh_cn"]


def test_small_panel_is_unchanged_and_surrounding_answer_stays_outside():
    rows = [{"tag": "markdown", "content": str(i) + "字" * 2000} for i in range(6)]
    small = raw_card(process(rows[:1]))
    assert paginate_card(small)[0] is small
    before = {"tag": "markdown", "content": "before"}
    after = {"tag": "markdown", "content": "answer"}
    pages = paginate_card(raw_card(before, process(rows), after))
    assert all(map(card_fits, pages))
    elements = [e for p in pages for e in p["body"]["elements"]]
    assert elements[0] == before and elements[-1] == after
    assert [r for e in elements[1:-1] for r in e["elements"]] == rows


@pytest.mark.parametrize("kind", ["error", "interrupt", "review"])
def test_unrelated_long_panels_preserve_details(kind):
    message = "begin-log " + "龘" * 10500 + " end-log"
    if kind == "review":
        panel = _build_background_review_panel([message], element_id="review")
    else:
        panel = _build_error_panel(message, is_aborted=kind == "interrupt", card_trace_id="trace-42")
    pages = paginate_card(raw_card(panel))
    assert len(pages) > 1 and all(map(card_fits, pages))
    text = "".join(map(card_visible_text, pages))
    assert text.count("龘") == 10500 and "begin-log" in text and "end-log" in text
    if kind == "error":
        assert "trace-42" in text
