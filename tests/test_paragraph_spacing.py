"""Top-level paragraph spacing in answer and notification cards."""

import pytest
from hermes_lark_streaming.cardkit import (
    build_answer_elements,
    build_cron_card,
    build_cron_cards,
    build_gateway_card,
    build_gateway_cards,
    build_streaming_card_v2,
)
from hermes_lark_streaming.cardkit.md import (
    render_answer_markdown,
    split_answer_spacing_blocks,
)

_SECTIONS = [
    "📌 <font color='blue'>**概览**</font>",
    "普通段落，包含 <font color='red'>结论</font>。",
    "---",
    "📋 <font color='purple'>**详情**</font>",
    "- 第一项\n- 第二项",
    "---",
    "✅ <font color='green'>**进度**</font>",
    "- 已完成\n- 待处理",
]
_MARGIN = "4px 0px 0px 0px"


@pytest.mark.parametrize("final", [False, True])
def test_sections_get_one_margin_per_blank_line(final):
    source = "\n\n".join(_SECTIONS)
    elements = build_answer_elements(render_answer_markdown(source, final=final))
    assert [e["content"] for e in elements] == _SECTIONS
    assert [e["margin"] for e in elements] == ["0px 0px 0px 0px"] + [_MARGIN] * 7
    assert len({e["element_id"] for e in elements}) == 8


@pytest.mark.parametrize("builder", [build_cron_card, build_gateway_card])
def test_static_sections_and_chunk_boundary(builder):
    blocks = ["A" * 2300, "B" * 150, *_SECTIONS]
    body = builder("\n\n".join(blocks))["body"]
    assert body["vertical_spacing"] == "12px"
    assert [e["content"] for e in body["elements"]] == blocks
    assert all(e["margin"] == _MARGIN for e in body["elements"][1:])


@pytest.mark.parametrize("builder", [build_cron_cards, build_gateway_cards])
def test_static_pages_keep_gaps_between_chunks_but_not_at_page_start(builder):
    blocks = [str(i) + "字" * 700 for i in range(25)]
    source = "\n\n".join(blocks)
    pages = builder(source)
    assert len(pages) > 1
    assert "".join(part for part, _ in pages) == source
    assert [e["content"] for _, card in pages for e in card["body"]["elements"]] == blocks
    for _, card in pages:
        elements = card["body"]["elements"]
        assert "margin" not in elements[0]
        assert all(e["margin"] == _MARGIN for e in elements[1:])


def test_native_card_has_no_implicit_gap_before_seal():
    assert build_streaming_card_v2()["body"]["vertical_spacing"] == "12px"


@pytest.mark.parametrize("block", [
    "普通正文\n下一行",
    "标题\n---\n普通正文",
    "- 一\n\n- 二\n\n  续段\n\n  - 子项",
    "1. 列表\n\n   A | B\n   ---|---\n   1 | 2\n\n   续段",
    "- 条目\n\n  ```md\n  代码\n\n  代码\n  ```",
    "```md\n- 项目\n\n正文\n```",
    "~~~~\n~~~\n\n---\n~~~~",
    "    代码\n\n    更多代码",
    "\t代码\n\n\t更多代码",
    "`行内\n\n代码`",
    "``行内 `\n\n代码``",
    "> 引用\n>\n> 续行\n\n> 同一组引用",
    "<font color='blue'>跨段\n\n颜色</font>",
    "**跨段\n\n加粗**",
    "[跨段\n\n链接](https://example.org)",
    "- ```py\n  a\n\n  b\n  ```",
])
def test_only_split_around_structured_content(block):
    parts = ["开头", block, "结尾"]
    assert split_answer_spacing_blocks("\n\n".join(parts)) == parts


@pytest.mark.parametrize("source", ["开头\n\n", "\n\n正文", "```py\nx\n\ny", "~~~\nx\n\ny"])
def test_stream_does_not_split_empty_or_unclosed_blocks(source):
    assert split_answer_spacing_blocks(source) == [source]


def test_blank_lines_preserve_crlf_and_spacing_budget_tail():
    parts = [f"段落 {i}\r\n换行" for i in range(250)]
    gap = "\r\n \t\r\n"
    blocks = split_answer_spacing_blocks(gap.join(parts))
    assert blocks == [*parts[:63], gap.join(parts[63:])]
