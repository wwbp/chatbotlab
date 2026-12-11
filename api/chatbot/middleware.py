import logging
import time
from contextvars import ContextVar

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.conf import settings
from django.db.backends.signals import connection_created
from django.dispatch import receiver
from django.utils.deprecation import MiddlewareMixin

logger = logging.getLogger(__name__)

# [queries, seconds] of the request being served. A context variable because
# under ASGI a view's queries run in a worker thread, on that thread's
# connection: the context (and so this one list) follows the request there.
_request_sql = ContextVar("request_sql", default=None)


def _count_sql(execute, sql, params, many, context):
    stats = _request_sql.get()
    if stats is None:  # not in a request: a management command, the shell
        return execute(sql, params, many, context)
    start = time.perf_counter()
    try:
        return execute(sql, params, many, context)
    finally:
        stats[0] += 1
        stats[1] += time.perf_counter() - start


@receiver(connection_created)
def _watch_connection(connection, **kwargs):
    # Sent each time a connection opens; the wrapper list outlives it.
    if _count_sql not in connection.execute_wrappers:
        connection.execute_wrappers.append(_count_sql)


class XFrameOptionsMiddleware(MiddlewareMixin):
    def process_response(self, request, response):
        response["X-Frame-Options"] = settings.X_FRAME_OPTIONS
        response["Content-Security-Policy"] = "frame-ancestors *"
        return response


class RequestTimingMiddleware:
    """
    Logs method, path, status, wall-clock duration, and the number of SQL
    queries and the time spent in them, for every request: a slow page with
    most of its time in SQL is a query problem, and the line says so.
    Supports both sync (WSGI) and async (ASGI) stacks per Django 4.1+ pattern.
    """

    async_capable = True
    sync_capable = True

    def __init__(self, get_response):
        self.get_response = get_response
        if iscoroutinefunction(self.get_response):
            markcoroutinefunction(self)

    def __call__(self, request):
        start = time.perf_counter()
        token = _request_sql.set([0, 0.0])
        try:
            response = self.get_response(request)
            self._log(request, response, start)
        finally:
            _request_sql.reset(token)
        return response

    async def __acall__(self, request):
        start = time.perf_counter()
        token = _request_sql.set([0, 0.0])
        try:
            response = await self.get_response(request)
            self._log(request, response, start)
        finally:
            _request_sql.reset(token)
        return response

    @staticmethod
    def _log(request, response, start):
        queries, seconds = _request_sql.get()
        logger.info(
            "perf %s %s → %d %.1fms sql=%d sql_ms=%.1f",
            request.method,
            request.path,
            response.status_code,
            (time.perf_counter() - start) * 1000,
            queries,
            seconds * 1000,
        )
