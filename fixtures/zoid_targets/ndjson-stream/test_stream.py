from stream import NDJSONDecoder, SSEDecoder


def chunks(data, n):
    return [data[i:i + n] for i in range(0, len(data), n)]


def test_ndjson_any_chunking_including_split_utf8():
    payload = '{"city": "Zürich", "temp": 3}\n{"emoji": "🐍"}\r\n\n{"n": 1}\n'.encode("utf-8")
    for size in (1, 2, 3, 5, 64):
        d = NDJSONDecoder()
        got = [o for c in chunks(payload, size) for o in d.feed(c)] + d.close()
        assert got == [{"city": "Zürich", "temp": 3}, {"emoji": "🐍"}, {"n": 1}], size
        assert d.errors == []


def test_ndjson_malformed_line_is_recorded_and_stream_continues():
    d = NDJSONDecoder()
    got = d.feed(b'{"a": 1}\n{"b": \n{"c": 3}\n')
    assert got == [{"a": 1}, {"c": 3}]
    assert len(d.errors) == 1 and d.errors[0][0] == 2


def test_ndjson_close_flushes_final_unterminated_line():
    d = NDJSONDecoder()
    assert d.feed(b'{"a": 1}\n{"tail"') == [{"a": 1}]
    assert d.feed(b': true}') == []
    assert d.close() == [{"tail": True}]


def test_sse_multiline_data_events_comments_and_crlf():
    stream = ": keepalive\r\nevent: delta\r\ndata: hello\r\ndata:  world\r\n\r\ndata: x\n\n"
    for size in (1, 2, 3, 4, 7, 100):   # some sizes split "\r" from "\n"
        s = SSEDecoder()
        got = [e for c in chunks(stream, size) for e in s.feed(c)]
        assert got == [("delta", "hello\n world"), ("message", "x")], size
