import re
from xml.etree import ElementTree as ET

from markupsafe import Markup, escape

from ..config import Failure


def read_page(fragment):
    if len(fragment) > 20000 or "<!" in fragment or "<?" in fragment:
        raise Failure("页面片段过长或包含不支持的标记")
    try:
        return ET.fromstring("<page>" + fragment + "</page>")
    except ET.ParseError:
        raise Failure('页面标签需要成对闭合，组件写作 <block ref="1"/>') from None


def page_parts(fragment, count):
    if fragment is None:
        return list(range(1, count + 1))
    parts, refs = [], []

    def visit(node, depth):
        if depth > 32:
            raise Failure("页面嵌套层级过深")
        tag, attrs = node.tag, dict(node.attrib)
        if tag == "block":
            ref = attrs.pop("ref", "")
            if attrs or len(node) or (node.text or "").strip() or not re.fullmatch(r"[1-9][0-9]{0,5}", ref):
                raise Failure('组件须使用 <block ref="序号"/>')
            parts.append(int(ref))
            refs.append(int(ref))
            return
        if tag not in {"div", "section", "details", "summary", "h2", "h3", "p"}:
            raise Failure(f"页面不支持标签 {tag}，请使用分区、标题、段落、折叠面板或组件")
        if tag in {"h2", "h3", "summary", "p"} and len(node):
            raise Failure("标题、折叠标题和段落只接受文本")
        if tag == "details" and (not len(node) or node[0].tag != "summary"):
            raise Failure("折叠面板的首个元素须为 summary 标题")
        span = attrs.pop("span", "12")
        accent = attrs.pop("accent", "")
        opened = attrs.pop("open", None) if tag == "details" else None
        if attrs or not re.fullmatch(r"[1-9]|1[0-2]", span) or accent and not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
            raise Failure("页面仅支持 span（1 至 12）、accent（六位色值）和 details 的 open 属性")
        style = f"--page-span:{span}" + (f";--accent:{accent}" if accent else "")
        parts.append(
            Markup(f'<{tag} class="page-{tag}" style="{style}"' + (" open" if opened is not None else "") + ">")
        )
        if node.text:
            parts.append(escape(node.text))
        for child in node:
            visit(child, depth + 1)
            if child.tail:
                parts.append(escape(child.tail))
        parts.append(Markup(f"</{tag}>"))

    root = read_page(fragment)
    if (root.text or "").strip():
        raise Failure("请将页面文字放在标题或段落内")
    for child in root:
        visit(child, 1)
    if sorted(refs) != list(range(1, count + 1)):
        raise Failure(f"页面须引用最终全部 {count} 个组件，每个序号各出现一次")
    return parts


def revise_page(fragment, old_count, new_count, removed):
    if not fragment or not removed and old_count == new_count:
        return fragment
    removed = set(removed or [])
    added = new_count - old_count + len(removed)
    start = min(removed, default=old_count + 1)
    root = read_page(fragment)
    new_slots = [ET.Element("block", ref=str(i)) for i in range(start, start + added)]
    for parent in list(root.iter()):
        for slot in list(parent.findall("block")):
            index = int(slot.get("ref"))
            if index in removed:
                position = list(parent).index(slot)
                parent.remove(slot)
                if index == start:
                    parent[position:position] = new_slots
            else:
                shift = added if index > start else 0
                slot.set("ref", str(index + shift - sum(i < index for i in removed)))
    if not removed:
        root.extend(new_slots)
    return "".join(ET.tostring(child, encoding="unicode") for child in root)


def without_observations(fragment):
    """The layout survives a data change, but model-written analysis belongs to the old snapshot."""
    if not fragment:
        return fragment
    root = read_page(fragment)
    for parent in root.iter():
        for paragraph in parent.findall("p"):
            parent.remove(paragraph)
    return "".join(ET.tostring(child, encoding="unicode") for child in root)
