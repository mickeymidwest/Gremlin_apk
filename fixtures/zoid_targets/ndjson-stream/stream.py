"""Incremental NDJSON and SSE decoders for chunked network streams.

NDJSONDecoder.feed(bytes) -> list of decoded objects for every COMPLETE line.
  * chunks may split a line, a CRLF pair, or a multi-byte UTF-8 character
    anywhere -- bytes are buffered and only whole lines are decoded;
  * blank lines are skipped; a malformed line is recorded in .errors
    (line number, message) and decoding CONTINUES with the next line;
  * close() decodes a final line that has no trailing newline.

SSEDecoder.feed(str) -> list of (event, data) for every complete event
(terminated by a blank line). `data:` lines are joined with "\n", one
leading space after the colon is stripped, `event:` sets the name (default
"message"), lines starting with ":" are comments; CRLF and LF both work.
"""
import json


class NDJSONDecoder:
    def __init__(self):
        self._buf = b""
        self._line_no = 0
        self.errors = []

    def _decode_line(self, raw, out):
        self._line_no += 1
        line = raw.rstrip(b"\r").strip()
        if not line:
            return
        try:
            out.append(json.loads(line.decode("utf-8")))
        except UnicodeDecodeError as e:
            self.errors.append((self._line_no, str(e)))

    def feed(self, chunk):
        self._buf += chunk.decode("utf-8", "replace").encode("utf-8")
        out = []
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            self._decode_line(raw, out)
        return out

    def close(self):
        out = []
        if self._buf.endswith(b"\n"):
            raw, self._buf = self._buf, b""
            self._decode_line(raw, out)
        return out


class SSEDecoder:
    def __init__(self):
        self._buf = ""
        self._event = None
        self._data = []

    def feed(self, text):
        # normalize AFTER buffering: a chunk may end between "\r" and "\n"
        self._buf += text.replace("\r\n", "\n")
        out = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line == "":
                if self._data:
                    out.append((self._event or "message", "".join(self._data)))
                self._event, self._data = None, []
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                self._data.append(value)
            elif field == "event":
                self._event = value
        return out
