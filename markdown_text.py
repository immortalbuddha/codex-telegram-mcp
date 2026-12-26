"""Ответы агентов в Markdown как текст и разметка Telegram."""
import re
from urllib.parse import unquote, urlsplit

from aiogram.types import MessageEntity
from markdown_it import MarkdownIt

from agent_icons import utf16

# Маски вроде src/*.py и знаки после обратной черты в путях Windows остаются как есть.
LITERAL = re.compile(r"\\[*_~`\[\]!<&]|(?<=[/\\])(?:\*(?!\*)|\*\*(?=[/\\]))")


def literal(state, silent):
    found = LITERAL.match(state.src, state.pos)
    if not found or found.end() > state.posMax:
        return False
    if not silent:
        state.pending += found[0]
    state.pos = found.end()
    return True


# HTML выключен в js-default. Правило reference отключено, иначе строка «[INFO]: started» пропала бы из ответа.
PARSER = MarkdownIt("js-default").disable("reference")
PARSER.inline.ruler.at("escape", literal)
STYLES = {"strong": "bold", "em": "italic", "s": "strikethrough", "heading": "bold"}


class Renderer:
    def __init__(self, source):
        self.lines = source.split("\n")
        self.text, self.marks = "", []
        self.styles, self.link, self.quote = [], None, None
        self.depth, self.fresh = 0, True
        table = False
        for token in PARSER.parse(source):
            if token.type == "table_open":
                self.block(token)
                self.add("\n".join(self.lines[token.map[0]:token.map[1]]).strip(), "pre")
            table = token.type != "table_close" and (table or token.type == "table_open")
            if not table:
                self.token(token)

    def mark(self, kind, start, **extra):
        if start < len(self.text):
            self.marks.append((start, len(self.text), kind, extra))

    def add(self, text, kind=None, **extra):
        # Telegram не допускает код внутри другой разметки, поэтому стиль вокруг кода прерывается.
        code = kind and self.link is None and self.quote is None
        if code:
            self.pause()
        start = len(self.text)
        self.text += text
        if code:
            self.mark(kind, start, **extra)
            self.styles = [(style, len(self.text)) for style, _ in self.styles]

    def pause(self):
        for style, start in self.styles:
            self.mark(style, start)

    def block(self, token):
        # Пустые строки между блоками остаются как в исходном тексте.
        if not self.fresh:
            line = token.map[0]
            self.text += "\n" if self.lines[line - 1].strip(" \t>") else "\n\n"
            self.text += "  " * self.depth
        self.fresh = False

    def token(self, token):
        name, _, side = token.type.rpartition("_")
        if token.type == "inline":
            for child in token.children:
                self.inline(child)
        elif token.type in ("fence", "code_block"):
            self.block(token)
            self.add(token.content.rstrip("\n"), "pre", language=(token.info.split() or [None])[0])
        elif token.type == "hr":
            self.block(token)
            self.text += "———"
        elif side == "open" and name in ("paragraph", "heading"):
            self.block(token)
            if name == "heading":
                self.styles.append((name, len(self.text)))
        elif token.type == "heading_close":
            self.mark("bold", self.styles.pop()[1])
        elif side == "open" and name == "list_item":
            self.block(token)
            self.text += (token.info + token.markup if token.info else "•") + " "
            self.fresh = True
            self.depth += 1
        elif token.type == "list_item_close":
            self.fresh = False
            self.depth -= 1
        elif token.type == "blockquote_open" and self.quote is None:
            self.block(token)
            self.fresh = True
            self.quote = (len(self.text), token.level)
        elif token.type == "blockquote_close" and self.quote[1] == token.level:
            self.mark("blockquote", self.quote[0])
            self.quote, self.fresh = None, False

    def inline(self, token):
        name, _, side = token.type.rpartition("_")
        if token.type == "text":
            self.text += token.content
        elif token.type in ("softbreak", "hardbreak"):
            self.text += "\n" + "  " * self.depth
        elif token.type == "code_inline":
            self.add(token.content, "code")
        elif token.type == "image":
            start = len(self.text)
            self.text += token.content
            if self.link is None:
                self.href(start, token.attrs["src"])
        elif token.type == "link_open":
            self.link = (len(self.text), token.attrs["href"])
        elif token.type == "link_close":
            (start, href), self.link = self.link, None
            self.href(start, href)
        elif token.markup == "__":  # Имя __init__.py важнее редкой записи жирного текста.
            self.text += token.markup
        elif side == "open":
            self.styles.append((name, len(self.text)))
        elif side == "close":
            style, start = self.styles.pop()
            self.mark(style, start)

    def href(self, start, href):
        # Адрес без точки в имени узла Telegram не принимает. Пути к файлам остаются текстом.
        if href.startswith(("http://", "https://")) and "." in urlsplit(href).netloc and self.quote is None:
            if start == len(self.text):
                self.text += href
            self.mark("text_link", start, url=href)
        elif self.text[start:] not in (target := unquote(href)) or start == len(self.text):
            self.text += f" ({target})"


def render(source):
    result = Renderer(re.sub(r"\r\n?", "\n", source))
    marks = [(a, b, STYLES.get(kind, kind), extra) for a, b, kind, extra in result.marks]
    return result.text, sorted(marks, key=lambda m: (m[0], -m[1]))


def split(text, marks, limit):
    """Режет текст на сообщения. Telegram считает длину и смещения в единицах UTF-16."""
    start = 0
    while text[start:].strip():
        end = min(len(text), start + limit)
        while (extra := utf16(text[start:end]) - limit) > 0:
            end -= (extra + 1) // 2
        if end < len(text):
            end = max(text.rfind("\n", start + (end - start) // 3, end), 0) or end
        part = text[start:end]
        entities = []
        for a, b, kind, options in marks:
            a, b = max(a, start), min(b, end)
            if a < b:
                entities.append(MessageEntity(type=kind, offset=utf16(text[start:a]), length=utf16(text[a:b]), **options))
        if part.strip():
            yield part, entities
        start = end
        while text.startswith("\n", start):
            start += 1
