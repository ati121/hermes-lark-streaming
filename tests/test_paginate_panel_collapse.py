"""paginate_card must never flatten a collapsible_panel.

A panel that does not fit on a page used to be exploded into bare top-level
elements, which dropped its ``expanded`` flag. A sealed card therefore
rendered with every folded tool step and reasoning round exposed — the
"the card auto-expanded at the end" report.

The panel wrapper (and its ``expanded`` state) must survive pagination; only
its children may be folded into the "N items folded" hint row.
"""

from __future__ import annotations

import copy

import pytest
from hermes_lark_streaming.cardkit.budget import card_fits, json_size
from hermes_lark_streaming.cardkit.cards import paginate_card
from hermes_lark_streaming.cardkit.elements import (
    COLLAPSE_HINT_ELEMENT_ID,
    build_unified_panel,
)


def _oversized_panel(*, expanded: bool) -> dict:
    """A collapsed panel whose children alone blow the page budget."""
    return {
        "tag": "collapsible_panel",
        "element_id": "agent_process_panel",
        "expanded": expanded,
        "header": {
            "title": {"tag": "plain_text", "content": "智能体执行过程"},
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined"},
            "icon_position": "right",
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": "4px",
        "padding": "8px 8px 8px 8px",
        "elements": [
            {"tag": "markdown", "content": "工具输出内容 " * 400}
            for _ in range(40)
        ],
    }


def _card(elements: list[dict]) -> dict:
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {"elements": elements},
    }


def _panels(pages: list[dict]) -> list[dict]:
    return [
        element
        for page in pages
        for element in page["body"]["elements"]
        if element.get("tag") == "collapsible_panel"
    ]


class TestPaginateKeepsPanel:

    def test_oversized_collapsed_panel_survives(self):
        """The reported bug: a collapsed panel must not be flattened."""
        pages = paginate_card(_card([_oversized_panel(expanded=False)]))

        panels = _panels(pages)
        assert panels, "collapsible_panel was flattened into bare elements"
        assert panels[0]["expanded"] is False

    def test_oversized_expanded_panel_survives(self):
        """An expanded panel keeps expanded=True, not reset to a default."""
        pages = paginate_card(_card([_oversized_panel(expanded=True)]))

        panels = _panels(pages)
        assert panels, "collapsible_panel was flattened into bare elements"
        assert panels[0]["expanded"] is True

    def test_trimmed_children_are_recorded_in_a_hint_row(self):
        """Folding is not silent: dropped rows are counted in the hint."""
        panel = _oversized_panel(expanded=False)
        original_children = len(panel["elements"])
        pages = paginate_card(_card([panel]))

        kept = _panels(pages)[0]
        hints = [
            child for child in kept["elements"]
            if child.get("element_id") == COLLAPSE_HINT_ELEMENT_ID
        ]
        assert hints, "trimmed children were dropped without a hint row"

        assert len(kept["elements"]) < original_children
        assert "已折叠" in hints[0]["content"]

    def test_every_page_stays_within_budget(self):
        """Trimming must not produce a page Feishu rejects."""
        pages = paginate_card(_card([_oversized_panel(expanded=False)]))

        for page in pages:
            assert card_fits(page), (
                f"page exceeds budget: {json_size(page)} bytes"
            )

    def test_source_panel_is_not_mutated(self):
        """paginate_card renders a card; it must not edit the caller's copy."""
        panel = _oversized_panel(expanded=False)
        before = copy.deepcopy(panel)

        paginate_card(_card([panel]))

        assert panel == before


class TestPaginateRegression:

    def test_small_panel_is_untouched(self):
        """A panel that already fits is yielded verbatim."""
        panel = build_unified_panel(
            reasoning_rounds=[],
            current_reasoning_text="",
            tool_steps=[
                {"name": "read", "title": "读取文件", "title_zh": "读取文件",
                 "status": "success", "emoji": "📄"},
            ],
            expanded=False,
        )
        pages = paginate_card(_card([panel]))

        assert len(pages) == 1
        assert pages[0]["body"]["elements"][0] is panel

    def test_oversized_markdown_still_splits(self):
        """The markdown path keeps its existing split behaviour."""
        card = _card([
            {"tag": "markdown", "content": "正文内容 " * 5000},
        ])
        pages = paginate_card(card)

        assert len(pages) > 1
        for page in pages:
            assert card_fits(page)

    def test_unfittable_component_still_raises(self):
        """A component that cannot fit even alone must not hang or loop."""
        card = _card([
            {"tag": "unknown_tag", "content": "x" * 400_000},
        ])

        with pytest.raises(ValueError):
            paginate_card(card)
