"""Local diagnostics without exception messages, request data or traceback locals."""
import logging
import json
import os
import re
import ssl
import sqlite3
import sys
import time
import traceback
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx

from sales_manager import __version__

logger = logging.getLogger('sales_manager.diagnostics')
logger.propagate = False
logger.addHandler(logging.NullHandler())


def configure_diagnostics(root):
    if any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers):
        return True
    directory = root / 'logs'
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(directory / 'app.log', maxBytes=5 * 1024 * 1024,
                                      backupCount=2, encoding='utf-8')
    except OSError:
        return False
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.info('app.start version=%s pid=%s frozen=%s', __version__, os.getpid(),
                bool(getattr(sys, 'frozen', False) or '__compiled__' in globals()))
    return True


def log_app_exit(exit_code):
    logger.info('app.exit code=%s', exit_code)


def log_exception(context, exc, *, run_id=None, company_id=None):
    """Record a traceback without dynamically supplied text or source lines."""
    error_id = uuid.uuid4().hex[:8].upper()
    seen = set()
    traces = []
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        frames = '\n'.join(f'  {Path(frame.f_code.co_filename).name}:{line} ({frame.f_code.co_name})'
                           for frame, line in traceback.walk_tb(exc.__traceback__))
        traces.append(f'Traceback ({type(exc).__name__})\n{frames}')
        exc = exc.__cause__ or exc.__context__
    logger.error('%s · %s · run_id=%s company_id=%s\n%s', error_id, context,
                 run_id if type(run_id) is int else '—', company_id if type(company_id) is int else '—',
                 '\n'.join(traces))
    return error_id


def log_market(event, run_id, **fields):
    """Log only application-generated metrics and identifiers."""
    logger.info('market.%s %s', event, json.dumps({'run_id': run_id, **fields}, ensure_ascii=False))


def log_transport(provider, operation, started, *, status=None, error=None, http_status=None, **fields):
    if http_status is None:
        http_status = status if type(status) is int else getattr(error, 'http_status', None)
    payload = {'provider': provider, 'operation': operation, 'seconds': round(time.monotonic() - started, 3),
               'status': status, 'http_status': http_status,
               'error': type(error).__name__ if error else None, **fields}
    if error is not None:
        if reason := getattr(error, 'diagnostic_reason', None):
            payload['reason'] = reason
        # Exception messages can echo credentials, URLs, request bodies and
        # local filenames. Log only exception types and numeric system codes.
        seen, causes = set(), []
        cause = error
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            detail = {'type': type(cause).__name__}
            if isinstance(cause, OSError):
                for key in ('errno', 'winerror'):
                    if type(value := getattr(cause, key, None)) is int:
                        detail[key] = value
            if isinstance(cause, ssl.SSLCertVerificationError) and type(
                    code := getattr(cause, 'verify_code', None)) is int:
                detail['verify_code'] = code
            causes.append(detail)
            cause = cause.__cause__ or cause.__context__
        payload['causes'] = causes
    logger.info('research.transport %s', json.dumps(payload, ensure_ascii=False))

def humanize_error(exc, error_id):
    if isinstance(exc, sqlite3.Error):
        return f'Ошибка локальной базы данных. Код ошибки: {error_id} (подробности в журнале).'
    if isinstance(exc, (httpx.RequestError, ConnectionError, TimeoutError)):
        return f'Нет соединения. Проверьте подключение и повторите. Код ошибки: {error_id} (подробности в журнале).'
    if isinstance(exc, (ValueError, RuntimeError)):
        message = str(exc)
        if re.search('[А-Яа-яЁё]', message):
            return message[:500]
    return f'Операция не завершена. Код ошибки: {error_id} (подробности в журнале).'
