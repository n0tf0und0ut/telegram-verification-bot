from html.parser import HTMLParser


def rich_reply_markup(markup):
    if markup is None:
        return None
    rows = []
    for row in markup.inline_keyboard:
        converted = []
        for button in row:
            item = {"text": button.text}
            if button.callback_data is not None:
                item["callback_data"] = button.callback_data
            elif button.url is not None:
                item["url"] = button.url
            converted.append(item)
        rows.append(converted)
    return {"inline_keyboard": rows}


class MessageFormatter(HTMLParser):
    """Convert the bot's small HTML vocabulary to native Telegram text entities."""
    BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "footer"}
    ENTITY = {"b": "bold", "strong": "bold", "i": "italic", "em": "italic", "code": "code", "u": "underline", "s": "strikethrough", "del": "strikethrough"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.entities = []
        self.stack = []

    def current_length(self):
        return sum(len(part.encode("utf-16-le")) // 2 for part in self.parts)

    def separator(self, count=1):
        current = "".join(self.parts)
        needed = max(0, count - (len(current) - len(current.rstrip("\n"))))
        if needed:
            self.parts.append("\n" * needed)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "br":
            self.separator(1)
            return
        if tag == "hr":
            self.separator(2)
            return
        if tag in self.BLOCK:
            self.separator(2 if tag in {"p", "h1", "h2", "h3", "h4", "h5", "h6"} else 1)
        if tag == "li":
            self.parts.append("• ")
        kind = "bold" if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} else self.ENTITY.get(tag)
        if tag == "a" and attrs.get("href"):
            kind = "text_link"
        if kind:
            self.stack.append((tag, kind, self.current_length(), attrs.get("href")))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            opened, kind, start, url = self.stack[index]
            if opened == tag:
                del self.stack[index]
                end = self.current_length()
                if end > start:
                    entity = {"type": kind, "offset": start, "length": end - start}
                    if url:
                        entity["url"] = url
                    self.entities.append(entity)
                break
        if tag in self.BLOCK:
            self.separator(2 if tag in {"p", "h1", "h2", "h3", "h4", "h5", "h6"} else 1)

    def handle_data(self, data):
        self.parts.append(data)

    def result(self):
        text = "".join(self.parts).strip()
        trim_start = len("".join(self.parts)) - len("".join(self.parts).lstrip())
        trim_end = len("".join(self.parts).rstrip())
        def units(value):
            return len(value.encode("utf-16-le")) // 2
        start_units = units("".join(self.parts)[:trim_start])
        end_units = units("".join(self.parts)[:trim_end])
        entities = []
        for item in self.entities:
            left, right = item["offset"], item["offset"] + item["length"]
            left, right = max(left, start_units), min(right, end_units)
            if right > left:
                entity = dict(item)
                entity["offset"], entity["length"] = left - start_units, right - left
                entities.append(entity)
        entities.sort(key=lambda item: (item["offset"], -item["length"]))
        return text, entities


def rich_content(html):
    """Return native Telegram text and entities from the existing HTML message templates."""
    parser = MessageFormatter()
    parser.feed(html.replace("\\r\\n", "\\n"))
    return parser.result()


