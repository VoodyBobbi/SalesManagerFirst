"""Opt-in release diagnostics with an isolated database and credential namespace."""
import json
import sys
from pathlib import Path


def smoke(directory):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QTabWidget, QPushButton
    from sales_manager.storage import Store, Secrets
    from sales_manager.ui.app import Window

    destination = Path(directory).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    app.setApplicationName('SalesManagerFirst diagnostics')
    store = Store(destination / 'smoke.sqlite3')
    # Namespace is separate; diagnostics never read a user's API keys or mailbox.
    secrets = Secrets(service='Argon.SalesManagerFirst.Diagnostics')
    window = Window(store=store, secrets=secrets)
    window.show()
    result = {'frozen': bool(getattr(sys, 'frozen', False) or '__compiled__' in globals()),
              'python': sys.version.split()[0], 'executable': sys.executable}
    from sales_manager import __version__
    result['application_version'] = __version__
    try:
        from sales_manager._release_manifest import SOURCE_MANIFEST_SHA256
        result['source_manifest_sha256'] = SOURCE_MANIFEST_SHA256
    except ModuleNotFoundError:
        result['source_manifest_sha256'] = 'unpackaged'
    result['schema_version'] = store.one('PRAGMA user_version')['user_version']
    from PySide6.QtGui import QIcon
    icon_path = Path(__file__).resolve().parents[1] / 'assets' / 'app.ico'
    icon = QIcon(str(icon_path))
    result['application_icon'] = not icon.isNull() and not icon.pixmap(32, 32).isNull()
    ui_root = Path(__file__).resolve().parents[1] / 'ui'
    result['ui_icons'] = all(not QIcon(str(ui_root / name)).pixmap(16, 16).isNull()
                             for name in ('check.svg', 'arrow-down.svg', 'arrow-up.svg'))
    window.setWindowIcon(icon)
    # Exercise certificate resource loading inside the actual frozen bundle, offline.
    import ssl
    tls = window.ai._tls()
    fallback_tls = window.ai._tls(bundled_ca=True)
    result['gigachat_tls'] = all(context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
                                for context in (tls, fallback_tls))
    # Load the actual bundled dictionary, rather than only importing its module.
    from sales_manager.ai.service import _count_noun
    result['russian_inflections'] = (_count_noun('магазинами') == _count_noun('магазинов')
                                      and _count_noun('принтерами') == _count_noun('принтеров')
                                      and _count_noun('принтеров') != _count_noun('сканеров'))

    def capture():
        try:
            tabs = window.findChild(QTabWidget)
            if tabs is None:
                raise RuntimeError('Missing tabs')
            result['tabs'] = [tabs.tabText(i) for i in range(tabs.count())]
            from sales_manager.research.registry import market_source_names
            result['market_source_total'] = len(market_source_names())
            result['market_ui'] = window.statusBar().isHidden() and not any(
                button.text() == 'Статистика импорта' for button in tabs.widget(0).findChildren(QPushButton))
            if result['tabs'] != ['Рынок', 'Компании', 'Настройки']:
                raise RuntimeError('Unexpected tabs')
            for i, name in enumerate(('market', 'companies', 'settings')):
                tabs.setCurrentIndex(i)
                app.processEvents()
                if not window.grab().save(str(destination / (name + '.png'))):
                    raise RuntimeError('Screenshot failed')
            tabs.setCurrentIndex(0)
            tabs.setEnabled(False)
            window.busy_overlay.start('Исследуем рынок. Ищем востребованные товары', window)
            app.processEvents()
            overlay = window.busy_overlay
            from PySide6.QtCore import QPoint
            center = window.mapToGlobal(window.rect().center())
            actual = overlay.geometry().center()
            area = overlay.width() * overlay.height() / (window.width() * window.height())
            first_step = overlay.spinner.step
            from PySide6.QtCore import QEventLoop
            wait = QEventLoop()
            QTimer.singleShot(160, wait.quit)
            wait.exec()
            result['busy_overlay'] = (abs(center.x() - actual.x()) <= 1 and abs(center.y() - actual.y()) <= 1
                                      and .22 < area < .28 and overlay.spinner.timer.isActive()
                                      and overlay.spinner.step != first_step and not tabs.isEnabled())
            # Composite the transparent tool card over its actual main-window image.
            from PySide6.QtGui import QPainter
            screenshot = window.grab()
            painter = QPainter(screenshot)
            position = window.mapFromGlobal(overlay.pos())
            painter.drawPixmap(QPoint(position.x(), position.y()), overlay.grab())
            painter.end()
            screenshot.save(str(destination / 'busy.png'))
            overlay.stop()
            tabs.setEnabled(True)
            result['busy_overlay'] = result['busy_overlay'] and not overlay.isVisible() and not overlay.spinner.timer.isActive()
            result['previous_launch_persistence'] = store.get_setting('diagnostics.persistence') == 'ok'
            store.set_setting('diagnostics.persistence', 'ok')
            store.close()
            reopened = Store(destination / 'smoke.sqlite3')
            result['persistence'] = reopened.get_setting('diagnostics.persistence') == 'ok'
            reopened.close()
            result['ok'] = bool(result['persistence'] and result['gigachat_tls']
                                and result['russian_inflections']
                                and result['application_icon'] and result['ui_icons']
                                and result['market_ui'] and result['busy_overlay'] and result['schema_version'] >= 5)
        except Exception as exc:
            result.update(ok=False, error=type(exc).__name__ + ': ' + str(exc))
        finally:
            (destination / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            window.close()
            app.quit()

    QTimer.singleShot(700, capture)
    app.exec()
    if not result.get('ok'):
        raise SystemExit(1)


def market_smoke(arguments):
    """Exercise the real market button in the Windows bundle with public sources."""
    import argparse
    import time

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from sales_manager.core.diagnostics import configure_diagnostics
    from sales_manager.research.normalization import COUNTRIES
    from sales_manager.storage import Store
    from sales_manager.ui.app import Window

    parser = argparse.ArgumentParser(description=market_smoke.__doc__)
    parser.add_argument('directory')
    parser.add_argument('--countries', nargs='+', default=COUNTRIES, choices=COUNTRIES)
    parser.add_argument('--cancel-after', type=float)
    options = parser.parse_args(arguments)
    destination = Path(options.directory).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    configure_diagnostics(destination)

    class PublicSources:
        warnings = []

        def get(self, name, default=''):
            return default

    store = Store(destination / 'market.sqlite3')
    store.set_setting('research.countries', options.countries)
    before = store.one("SELECT COALESCE(MAX(id),0) id FROM job_runs WHERE kind='market'")['id']
    app = QApplication.instance() or QApplication([])
    window = Window(store=store, secrets=PublicSources())
    window.timer.stop()
    window.startup_mail_timer.stop()
    window.show()
    result = {'countries': options.countries, 'frozen': bool(getattr(sys, 'frozen', False))}
    started = None
    cancelled = None
    timer = QTimer()
    timer.setInterval(50)

    def finish(ok):
        timer.stop()
        result['ok'] = ok
        (destination / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        window.close()
        app.quit()

    def check():
        nonlocal cancelled
        elapsed = time.monotonic() - started
        if (options.cancel_after is not None and cancelled is None and elapsed >= options.cancel_after
                and window.research_cancel is not None):
            token = window.research_cancel
            tick = time.monotonic()
            window.busy_overlay.cancel_button.click()
            cancelled = time.monotonic()
            result.update(cancel_click_ms=round(1000 * (cancelled - tick), 2),
                          cancel_acknowledged=token.is_set() and not window.busy_overlay.cancel_button.isEnabled())
        if elapsed > 340:
            finish(False)
            return
        if window.research_cancel is not None or window._foreground_worker is not None:
            return
        run = store.one("SELECT id,status,reason FROM job_runs WHERE kind='market' ORDER BY id DESC LIMIT 1")
        if not run:
            finish(False)
            return
        diagnostic = store.one("SELECT message FROM job_diagnostics WHERE run_id=? AND provider='market' "
                               "ORDER BY id DESC LIMIT 1", (run['id'],))
        rows = window.market_rows
        values = [row['demand_percent'] for row in rows]
        result.update(seconds=round(elapsed, 3), run=run, overlay_closed=not window.busy_overlay.isVisible(),
                      diagnostic=json.loads(diagnostic['message']) if diagnostic else None,
                      rows=[{field: row[field] for field in ('id', 'name', 'demand_percent', 'confidence', 'source_ids')}
                            for row in rows])
        if cancelled is not None:
            result['cancel_to_finish_ms'] = round(1000 * (time.monotonic() - cancelled), 2)
        status_ok = (run['status'] == 'complete' if options.cancel_after is None else
                     run['reason'] == 'user' and result.get('cancel_acknowledged'))
        window.grab().save(str(destination / 'market.png'))
        log_path = destination / 'logs' / 'app.log'
        result['log_bytes'] = log_path.stat().st_size if log_path.exists() else 0
        finish(bool(result['started_by_button'] and status_ok and result['overlay_closed'] and diagnostic
                    and result['log_bytes'] and all(0 <= value <= 100 for value in values)
                    and values == sorted(values, reverse=True) and len(rows) <= 10))

    def start():
        nonlocal started
        result['started_by_button'] = (store.one("SELECT COALESCE(MAX(id),0) id FROM job_runs WHERE kind='market'")['id']
                                       == before)
        started = time.monotonic()
        window.market_start.click()
        timer.start()

    timer.timeout.connect(check)
    QTimer.singleShot(500, start)
    app.exec()
    if not result.get('ok'):
        raise SystemExit(1)
