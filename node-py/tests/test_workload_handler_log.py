"""A connection that times out before its request line is logged, not turned into a traceback.

The authority's handle_one_request timeout path calls log_error -> log_message before any request line was parsed,
so `command` and `path` do not exist yet; reading them raised AttributeError on every idle or stalled connection
(xc-tower-ubuntu authority journal, 2026-12-02: 59 tracebacks in a day)."""
import logging
import socket

from livestack_node.workloads import edge_forward, http


def unparsed(handler_class):
    # The state BaseHTTPRequestHandler is in when reading the first request line times out.
    return handler_class.__new__(handler_class)


def test_log_before_any_request_line(caplog):
    caplog.set_level(logging.INFO)
    for handler_class, prefix in ((http.Handler, 'workloads'), (edge_forward.Handler, 'edge')):
        unparsed(handler_class).log_error('Request timed out: %r', socket.timeout('timed out'))
        assert caplog.records[-1].getMessage() == f'{prefix} - -'


def test_log_after_a_request_keeps_command_and_path_without_query(caplog):
    caplog.set_level(logging.INFO)
    handler = unparsed(http.Handler)
    handler.command, handler.path = 'GET', '/v1/workloads/jobs/abc?token=secret'
    handler.log_message('%s', 'x')
    assert caplog.records[-1].getMessage() == 'workloads GET /v1/workloads/jobs/abc'
