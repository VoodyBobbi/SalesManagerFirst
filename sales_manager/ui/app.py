"""Three concise native tabs; background network work and persistent product branches."""
import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import Qt, QLockFile, QSize, QSignalBlocker, QThreadPool, QTimer
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from sales_manager import __version__
from sales_manager.ai import AIService
from sales_manager.mail import MailService
from sales_manager.mail.service import daily_limit
from sales_manager.research import COUNTRIES, ResearchService
from sales_manager.research.geography import DEFAULT_COUNTRIES, canonical_countries
from sales_manager.research.market import MARKET_PERIOD_LABEL, import_statistics, market_evidence, market_ranking
from sales_manager.research.providers import RSSProvider, close_provider_http
from sales_manager.research.reporting import coverage_message, market_summary
from sales_manager.storage import Secrets, Store
from sales_manager.storage.settings_save import apply_settings
from sales_manager.storage.store import app_data_directory
from sales_manager.core.company_listing import visible_companies
from sales_manager.core.diagnostics import configure_diagnostics, humanize_error, log_app_exit, log_exception
from .dialogs import CompanyDialog, CountriesDialog, HistoryDialog, OfferDialog, SourcesDialog, confirm, label, open_site
from .theme import COLORS, STYLE, DemandDelegate, enable_row_hover, font as theme_font, notice_tone, palette as theme_palette
from .workers import Worker
from .busy import BusyOverlay


KEYED_SOURCES = {'tavily': 'Tavily', 'serper': 'Serper', 'exa': 'Exa', 'firecrawl': 'Firecrawl', 'jina': 'Jina Search'}
UNVERIFIABLE_KEYS = {'serper', 'exa', 'jina'}
KEYLESS_SOURCES = {'overpass': 'OpenStreetMap / Overpass', 'gdelt': 'GDELT', 'wikidata': 'Wikidata', 'mediawiki': 'Wikipedia', 'rss': 'RSS', 'comtrade': 'UN Comtrade · статистика торговли', 'ted': 'TED · закупки ЕС', 'catalog': 'Открытые каталоги', 'procurement': 'Публикации закупок'}


class CellButton(QPushButton):
    """Table column sizing must include the button's CSS insets and full label."""
    def sizeHint(self):
        hint = super().sizeHint()
        name = self.objectName()
        if name in ('cellAction', 'tableLink'):
            inset = 44 if name == 'cellAction' else 28
            hint.setWidth(max(hint.width(), self.fontMetrics().horizontalAdvance(self.text()) + inset))
        return hint

    def minimumSizeHint(self):
        return self.sizeHint()


class CompanyLink(QPushButton):
    """Long company names stay inside their own cell with an explicit ellipsis."""
    def __init__(self, text):
        super().__init__(text)
        self.full_text = text
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def resizeEvent(self, event):
        self.setText(self.fontMetrics().elidedText(self.full_text, Qt.TextElideMode.ElideRight, max(20, self.width() - 20)))
        super().resizeEvent(event)


def button(text, callback, primary=False):
    item = CellButton(text)
    if primary:
        item.setObjectName('primary')
    item.clicked.connect(callback)
    return item


def cell_control(table, row, column, control):
    """Reserve both button insets and the table's own cell padding."""
    table.setCellWidget(row, column, control)
    control.ensurePolished()
    hint = control.sizeHint()
    control.setMinimumWidth(hint.width())
    spacer = QTableWidgetItem('')
    spacer.setSizeHint(QSize(hint.width() + 24, max(50, hint.height() + 8)))
    table.setItem(row, column, spacer)


def field(placeholder='', secret=False):
    item = QLineEdit()
    item.setPlaceholderText(placeholder)
    if secret:
        item.setEchoMode(QLineEdit.EchoMode.Password)
    return item


def spin(minimum, maximum, value):
    item = QSpinBox()
    item.setRange(minimum, maximum)
    item.setValue(value)
    return item


def configure_application(application):
    """Apply one theme to windows, popups and dialogs in every launch mode."""
    application.setApplicationName('SalesManagerFirst')
    application.setOrganizationName('Argon')
    application.setApplicationVersion(__version__)
    application.setStyle('Fusion')
    application.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    application.setPalette(theme_palette())
    application.setFont(theme_font())
    application.setStyleSheet(STYLE)
    application.setWindowIcon(QIcon(str(Path(__file__).resolve().parents[1] / 'assets' / 'app.ico')))


class Window(QMainWindow):
    def __init__(self, store=None, secrets=None):
        super().__init__()
        configure_application(QApplication.instance())
        self.store = store or Store(defer_legacy_review=True)
        self.secrets = secrets or Secrets()
        self.research = ResearchService(self.store, self.secrets)
        self.ai = AIService(self.store, self.secrets)
        self.research.ai = self.ai
        self.mail = MailService(self.store, self.secrets)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(4)
        self.workers = set()
        self.research_cancel = None
        self.research_kind = None
        self.market_rows = []
        self._market_request = 0
        self._market_started_scope = None
        self._market_run_id = None
        self._market_loaded_countries = None
        self._market_loading = False
        self.mail_busy = False
        self.mail_cancel = threading.Event()
        self.maintenance_cancel = None
        self.search_check_busy = False
        self._checking_source = None
        self._scope_generation = 0
        self._closing = False
        self._close_started = None
        self.product_id = None
        self.company_rows = []
        self.countries = canonical_countries(self.store.get_setting('research.countries', DEFAULT_COUNTRIES))
        self._scoped_view = self.store.get_setting('research.scoped_view', False)
        self.setWindowTitle('SALES MANAGER FIRST')
        self.resize(1200, 780)
        self.setMinimumSize(1020, 680)
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(22, 18, 22, 12)
        header = QHBoxLayout()
        title = label('SALES MANAGER FIRST')
        title.setObjectName('title')
        title.setWordWrap(False)
        header.addWidget(title)
        header.addStretch()
        tagline = label('Рынок → товар → клиент')
        tagline.setObjectName('muted')
        tagline.setWordWrap(False)
        header.addWidget(tagline)
        layout.addLayout(header)
        self.tabs = QTabWidget()
        self.tabs.setObjectName('mainTabs')
        layout.addWidget(self.tabs, 1)
        self.action_row = QWidget()
        action_layout = QHBoxLayout(self.action_row)
        action_layout.setContentsMargins(0, 0, 0, 0)
        self.action_notice = label('')
        self.action_notice.setObjectName('notice')
        action_layout.addWidget(self.action_notice, 1)
        self.force_close_button = button('Закрыть принудительно', self.force_close)
        self.force_close_button.hide()
        action_layout.addWidget(self.force_close_button)
        layout.insertWidget(1, self.action_row)
        self.action_row.hide()
        self.statusBar().hide()
        self.statusBar().messageChanged.connect(self.status_notice)
        self.build_market()
        self.build_companies()
        self.build_settings()
        self.busy_overlay = BusyOverlay(self)
        self._foreground_worker = None
        self._recovery_attempted = set()
        self._auto_recovery_enabled = True
        self.refresh_branches()
        self.refresh_market()
        self.refresh_companies()
        self.update_resume_labels()
        self.timer = QTimer(self)
        self.timer.setInterval(180_000)
        self.timer.timeout.connect(self.sync_mail)
        self.timer.start()
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(2000)
        self.refresh_timer.timeout.connect(self.refresh_research)
        self.refresh_timer.start()
        self.close_timer = QTimer(self)
        self.close_timer.setInterval(150)
        self.close_timer.timeout.connect(self._finish_close)
        self.startup_mail_timer = QTimer(self)
        self.startup_mail_timer.setSingleShot(True)
        self.startup_mail_timer.timeout.connect(self.sync_startup_mail)
        self.startup_mail_timer.start(800)
        self.recovery_timer = QTimer(self)
        self.recovery_timer.setSingleShot(True)
        self.recovery_timer.timeout.connect(self.recover_research)
        self.schedule_recovery(minimum_delay=400)

    def submit(self, function, success=None, owner=None, failed=None, finished=None, busy_message=None, silent=False,
               cancel=None, *, context=None, run_id=None, company_id=None, progress_callback=None,
               discard_on_cancel=False):
        if busy_message and self._foreground_worker is not None:
            return None
        worker = Worker(function, cleanup=self.store.close, context=context or busy_message or 'Фоновая операция',
                        run_id=run_id, company_id=company_id)
        self.workers.add(worker)
        owner = owner or self
        discarded = False
        def cancel_visible():
            nonlocal discarded
            discarded = True
            release_busy()
            cancel()
        if busy_message:
            self._foreground_worker = worker
            self.tabs.setEnabled(False)
            if owner is not self:
                owner.setEnabled(False)
            self.busy_overlay.start(busy_message, owner, cancel=cancel_visible if discard_on_cancel else cancel)
        def release_busy():
            if self._foreground_worker is worker and isValid(self):
                self._foreground_worker = None
                self.busy_overlay.stop()
                if not self._closing:
                    self.tabs.setEnabled(True)
                    if owner is not self and isValid(owner):
                        owner.setEnabled(True)
        def alive():
            return not discarded and not self._closing and isValid(self) and isValid(owner)
        def completed(result):
            release_busy()
            if alive():
                if success:
                    success(result)
                if isinstance(result, str) and not silent:
                    self.statusBar().showMessage(result[:220], 15000)
        def error(message):
            release_busy()
            if alive():
                if failed:
                    failed(message)
                else:
                    self.guide(message, settings='настройк' in message.casefold() or 'ключ' in message.casefold() or 'источник' in message.casefold(), tone='error')
        def progress(message):
            if alive():
                if busy_message and busy_message != 'Идёт поиск…':
                    self.busy_overlay.message.setText(self.operation_stage(message, busy_message))
                if progress_callback:
                    progress_callback(message)
        def cleanup():
            release_busy()
            self.workers.discard(worker)
            if not isValid(self):
                return
            if hasattr(self, 'ai_status') and not self._closing:
                self.update_ai_budget()
            if finished and not discarded:
                finished()
        worker.signals.succeeded.connect(completed)
        worker.signals.failed.connect(error)
        worker.signals.progress.connect(progress)
        worker.signals.finished.connect(cleanup)
        self.pool.start(worker)
        return worker

    @staticmethod
    def operation_stage(message, default):
        """Only business stages reach the card; provider details stay in diagnostics."""
        text = str(message).casefold()
        if any(word in text for word in ('gigachat', 'смыслов')):
            return ('GigaChat оценивает применимость · расход токенов учитывается'
                    if 'токенов' in text else 'GigaChat анализирует найденные сведения')
        if any(word in text for word in ('контакт', 'изучаем сайт', 'обрабатываем страниц')):
            return 'Изучаем сайты и собираем контакты'
        return default

    def guide(self, message, settings=False, tone='info'):
        """Keep the next action visible instead of silently ignoring a click."""
        notice_tone(self.action_notice, tone)
        self.action_notice.setText(message)
        self.action_row.show()
        self.statusBar().showMessage(message, 20000)

    def status_notice(self, message):
        if not message or self._closing:
            return
        if self.research_cancel is not None:
            return
        if hasattr(self, 'action_notice'):
            # guide() also writes the status bar; keep its tone for the same text.
            # A different later status restores the ordinary notice color.
            if self.action_notice.text() != message:
                notice_tone(self.action_notice, 'info')
            self.action_notice.setText(message)
            self.action_row.show()

    def open_settings(self):
        self.tabs.setCurrentIndex(2)

    def clear_guide(self):
        self.action_row.hide()

    def build_market(self):
        page = QWidget()
        page.setObjectName('marketPage')
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        row = QHBoxLayout()
        self.country_button = button('Выбрать регионы', self.choose_countries)
        self.market_start = button('Найти товары', self.start_market, True)
        row.addWidget(self.country_button)
        row.addWidget(self.market_start)
        row.addStretch()
        layout.addLayout(row)
        self.country_labels = label(' · '.join(self.countries))
        self.country_labels.setWordWrap(True)
        self.country_labels.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.country_labels)
        self.search_mode_label = label('Режим поиска: базовый — без API-ключей')
        self.search_mode_label.setObjectName('muted')
        layout.addWidget(self.search_mode_label)
        self.market_research_notice = label('')
        self.market_research_notice.setObjectName('warningNotice')
        self.market_research_notice.hide()
        layout.addWidget(self.market_research_notice)
        self.onboarding = label('Нажмите «Найти товары». Выбор товара откроет его компании.')
        self.onboarding.setObjectName('notice')
        layout.addWidget(self.onboarding)
        self.market_table = QTableWidget(0, 3)
        self.market_table.setObjectName('marketTable')
        self.market_table.setHorizontalHeaderLabels(['Товар', 'Спрос', 'Источники'])
        self.market_table.horizontalHeaderItem(1).setToolTip('Расчётный индекс востребованности от 0 до 100%')
        self.market_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.market_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.market_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.market_table.verticalHeader().hide()
        self.market_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.market_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.market_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.market_table.setWordWrap(False)
        self.market_table.setAlternatingRowColors(True)
        self.market_table.setShowGrid(False)
        enable_row_hover(self.market_table)
        self.market_table.setItemDelegateForColumn(1, DemandDelegate(self.market_table))
        self.market_table.horizontalHeader().setMaximumSectionSize(360)
        self.market_table.itemClicked.connect(lambda item: self.select_market_product() if item.column() == 0 else None)
        self.market_table.itemActivated.connect(lambda item: self.select_market_product() if item.column() < 2 else None)
        layout.addWidget(self.market_table, 1)
        hint = label('Выберите товар, чтобы открыть его компании.')
        hint.setObjectName('muted')
        layout.addWidget(hint)
        self.market_hint = hint
        self.tabs.addTab(page, 'Рынок')

    def country_text(self):
        return 'Выбрать регионы'

    def choose_countries(self):
        dialog = CountriesDialog(COUNTRIES, self.countries, self)
        if dialog.exec():
            selected = canonical_countries(dialog.selected())
            if not selected:
                self.statusBar().showMessage('Выберите хотя бы одну страну.', 10000)
                return
            if selected == self.countries:
                return
            self._scope_generation += 1
            self._scoped_view = True
            self.countries = selected
            self._market_started_scope = None
            self._market_run_id = None
            self._clear_market_view()
            self.company_rows = []
            self.company_table.setRowCount(0)
            if self.research_cancel is not None:
                self.research_cancel.shutdown = True
                self.research_cancel.set()
            self.country_button.setText(self.country_text())
            self.country_labels.setText(' · '.join(self.countries))
            apply_settings(self.store, self.secrets, {'research.countries': selected, 'research.scoped_view': True}, {})
            self.refresh_market()
            self.refresh_companies()
            self.restore_research_notices()

    def _clear_market_view(self):
        self._market_request += 1
        self._market_loaded_countries = None
        self.market_rows = []
        self.market_table.clearSelection()
        self.market_table.setRowCount(0)
        self._market_notice_countries = None
        self.market_research_notice.clear()
        self.market_research_notice.hide()
        self.market_hint.setText('Нажмите «Найти товары».')
        self.market_hint.setToolTip('')
        self.onboarding.show()

    def refresh_market(self):
        if self._closing:
            return
        if self._market_started_scope != tuple(self.countries):
            self._clear_market_view()
            return
        if self._market_loaded_countries != tuple(self.countries):
            self._market_loaded_countries = None
            self.market_rows = []
            self.market_table.setRowCount(0)
            self.market_hint.setText('Загружаем рейтинг по выбранным странам…')
            self.market_hint.setToolTip('')
        self._market_request += 1
        if not self._market_loading:
            self._load_market()

    def _load_market(self):
        request = self._market_request
        countries = tuple(self.countries)
        options = {'scoped': True} if self._scoped_view else {}
        if self._market_started_scope != countries:
            return
        self._market_loading = True

        def loaded(ranking):
            if (request == self._market_request and countries == tuple(self.countries)
                    and self._market_started_scope == countries):
                self._market_loaded_countries = countries
                self._show_market(ranking)
                self.restore_research_notices()

        def finished():
            self._market_loading = False
            if (not self._closing and request != self._market_request
                    and self._market_started_scope == tuple(self.countries)):
                self._load_market()

        self.submit(lambda emit: market_ranking(self.store, list(countries), **options), loaded, finished=finished)

    def _show_market(self, ranking):
        self.market_rows = ranking['rows']
        self.market_caption = f'По данным публикаций {MARKET_PERIOD_LABEL}'
        if newest := ranking.get('latest_publication'):
            self.market_caption += f' · Последняя публикация {date.fromisoformat(newest):%d.%m.%Y}'
        self.market_hint.setText(self.market_caption)
        self.market_hint.setToolTip(ranking.get('caption', self.market_caption))
        for index in range(self.market_table.rowCount()):
            previous = self.market_table.cellWidget(index, 2)
            if previous is not None:
                previous.hide()
                self.market_table.removeCellWidget(index, 2)
        self.market_table.setRowCount(len(self.market_rows))
        for index, row in enumerate(self.market_rows):
            name = QTableWidgetItem(row['name'])
            name.setData(Qt.ItemDataRole.UserRole, row['id'])
            font = name.font()
            font.setUnderline(True)
            name.setFont(font)
            name.setToolTip('Открыть компании для товара «' + row['name'] + '»')
            basis = row.get('basis') or 'Подтверждённый спрос'
            trend = row.get('trend')
            if trend:
                direction = {'rising': 'рост', 'falling': 'снижение', 'stable': 'устойчивый спрос',
                             'emerging': 'новая тенденция', 'unclear': 'динамика неясна'}.get(trend['direction'], '')
                basis += f'\nОценка GigaChat · {direction}. {trend["reason"]}'
            percent = row.get('demand_percent')
            evidence = QTableWidgetItem('—' if percent is None else f'{percent:g}%'.replace('.', ','))
            evidence.setToolTip((row.get('percent_basis') or basis) + '\n' + row.get('rank_reason', '') +
                                ('\n' + basis if trend and row.get('percent_basis') else ''))
            self.market_table.setItem(index, 0, name)
            self.market_table.setItem(index, 1, evidence)
            sources = button('Подтверждения · ' + str(row.get('count', len(row.get('source_ids', [])))),
                             lambda checked=False, product_id=row['id']: self.market_sources(product_id))
            sources.setObjectName('cellAction')
            sources.setToolTip('Факты и ссылки, на которых основана эта строка')
            cell_control(self.market_table, index, 2, sources)
            self.market_table.setRowHeight(index, max(50, sources.sizeHint().height() + 8, self.fontMetrics().height() + 20))
        self.onboarding.setVisible(not self.market_rows)

    def market_sources(self, product_id=None):
        if product_id is None:
            row = self.market_table.currentRow()
            if row < 0 or row >= len(self.market_rows):
                self.statusBar().showMessage('Выберите товар.', 6000)
                return
            product_id = self.market_rows[row]['id']
        countries = list(self.countries)
        review = next((row.get('trend') for row in self.market_rows if row['id'] == product_id), None)
        generation = self._scope_generation
        request = self._market_request
        options = {'scoped': True} if self._scoped_view else {}
        if review:
            options['review'] = review
        self.submit(lambda emit: market_evidence(self.store, product_id, countries, **options),
                    lambda sources: SourcesDialog(sources, self).exec()
                    if (generation == self._scope_generation and countries == self.countries
                        and request == self._market_request) else None)

    def show_import_statistics(self):
        sources = import_statistics(self.store, self.countries)
        if not sources:
            QMessageBox.information(self, 'Статистика импорта', 'Сохранённой статистики импорта пока нет.')
            return
        dialog = SourcesDialog(sources, self)
        dialog.setWindowTitle('Импорт UN Comtrade — отдельная статистика, не спрос')
        dialog.exec()

    def add_product(self):
        text = self.branches.currentText().strip()
        try:
            from sales_manager.research.normalization import branch_identity, clean_text
            normalized = branch_identity(text)
            # Older versions may have stored a misclassified device in its own branch.
            previous_branch = 'branch:' + clean_text(text).strip(' .,;:!?')
            product = None
            if previous_branch != normalized:
                product = self.store.one('SELECT id FROM products WHERE normalized=?', (previous_branch,))
            product = product or (self.store.ensure_product(text, normalized) if normalized.startswith('branch:')
                                  else self.store.ensure_generic_product(text, normalized))
        except (ValueError, RuntimeError) as exc:
            self.guide(str(exc), tone='error')
            return
        self.open_product(product['id'])
        return product['id']

    def select_market_product(self):
        row = self.market_table.currentRow()
        if row < 0:
            self.statusBar().showMessage('Выберите товар.', 10000)
            return
        self.open_product(self.market_rows[row]['id'])

    def open_product(self, product_id):
        ids = self.store.get_setting('product.branches', [])
        if product_id not in ids:
            ids.append(product_id)
            self.store.set_setting('product.branches', ids)
        self.store.set_setting('product.active', product_id)
        self.refresh_branches()
        self.tabs.setCurrentIndex(1)

    def build_companies(self):
        page = QWidget()
        page.setObjectName('companyPage')
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        row = QHBoxLayout()
        self.branches = QComboBox()
        self.branches.setObjectName('productBranches')
        self.branches.setMinimumWidth(180)
        self.branches.setEditable(True)
        self.branches.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.branches.lineEdit().setPlaceholderText('Выберите или введите товар → Enter')
        self.branches.lineEdit().setMaxLength(160)
        self.branches.lineEdit().returnPressed.connect(self.add_product)
        self.branches.setToolTip('Выберите сохранённый товар или введите свой и нажмите Enter')
        self.branches.currentIndexChanged.connect(self.branch_changed)
        self.branches.editTextChanged.connect(self.branch_changed)
        self.company_start = button('Найти компании', self.start_companies, True)
        self.company_more = QPushButton('Ещё')
        self.company_more.setObjectName('more')
        more = QMenu(self.company_more)
        self.manual_company = more.addAction('Добавить компанию по ссылке')
        self.manual_company.triggered.connect(self.add_company)
        self.resume_manual_action = more.addAction('Продолжить поиск по ссылке')
        self.resume_manual_action.triggered.connect(self.resume_manual_company)
        more.aboutToShow.connect(lambda: self.resume_manual_action.setEnabled(
            self.research_cancel is None and bool(self._saved_manual_runs())))
        self.refresh_mail_button = more.addAction('Проверить ответы')
        self.refresh_mail_button.triggered.connect(lambda: self.sync_mail(manual=True))
        self.review_reply_button = more.addAction('Проверить ответы с других адресов')
        self.review_reply_button.triggered.connect(self.review_external_replies)
        self.review_opt_out_button = more.addAction('Проверить просьбы об отписке')
        self.review_opt_out_button.triggered.connect(self.review_opt_outs)
        self.company_more.setMenu(more)
        row.addWidget(self.branches, 1)
        row.addWidget(self.company_start)
        self.company_more.hide()
        layout.addLayout(row)
        row = QHBoxLayout()
        self.company_search = field('Поиск по компаниям')
        self.company_search.textChanged.connect(self.refresh_companies)
        self.company_filter = QComboBox()
        self.company_filter.addItems(['Все', 'Подходят', 'Нужна проверка', 'Без УТП', 'Отправлено', 'Ответили', 'Не подходят'])
        self.company_filter.currentIndexChanged.connect(self.refresh_companies)
        row.addWidget(self.company_search, 1)
        self.company_filter.hide()
        layout.addLayout(row)
        self.company_empty = label('Выберите товар в «Рынке» или введите свой выше.')
        self.company_empty.setObjectName('notice')
        layout.addWidget(self.company_empty)
        self.company_research_notice = label('')
        self.company_research_notice.setObjectName('warningNotice')
        self.company_research_notice.hide()
        layout.addWidget(self.company_research_notice)
        self.company_table = QTableWidget(0, 6)
        self.company_table.setObjectName('companyTable')
        self.company_table.setHorizontalHeaderLabels(['Компания', 'Email', 'Телефон', 'УТП', 'Ответ', 'История'])
        self.company_table.verticalHeader().hide()
        self.company_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.company_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.company_table.setWordWrap(False)
        self.company_table.setAlternatingRowColors(True)
        self.company_table.setShowGrid(False)
        enable_row_hover(self.company_table)
        self.company_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 6):
            self.company_table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.company_table.cellDoubleClicked.connect(self.company_details)
        self.company_table.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        for action in (self.manual_company, self.resume_manual_action, self.refresh_mail_button,
                       self.review_reply_button, self.review_opt_out_button):
            self.company_table.addAction(action)
        layout.addWidget(self.company_table, 1)
        self.tabs.addTab(page, 'Компании')

    def refresh_branches(self):
        ids = self.store.get_setting('product.branches', [])
        active = self.store.get_setting('product.active')
        products = self.store.query('SELECT * FROM products ORDER BY id')
        self.branches.blockSignals(True)
        self.branches.clear()
        self.branches.addItem('', None)
        for product in products:
            if product['id'] in ids:
                self.branches.addItem(product['name'], product['id'])
        selected = self.branches.findData(active)
        self.branches.setCurrentIndex(max(0, selected))
        self.branches.blockSignals(False)
        self.branch_changed()

    def branch_changed(self, *_):
        product_id = self.branches.currentData() if self.branches.currentText() == self.branches.itemText(self.branches.currentIndex()) else None
        self.company_start.setEnabled(bool(product_id) and self.research_cancel is None)
        self.manual_company.setEnabled(bool(product_id) and self.research_cancel is None)
        if product_id == self.product_id:
            return
        self.product_id = product_id
        self.store.set_setting('product.active', product_id)
        self.refresh_companies()
        if hasattr(self, 'market_start'):
            self.update_resume_labels()

    def refresh_companies(self, *_):
        if not hasattr(self, 'company_table'):
            return
        mode = self.company_filter.currentText()
        scope = self.countries if self._scoped_view else None
        rows = visible_companies(self.store, self.product_id, include_rejected=mode == 'Не подходят',
                                 include_history=True, ready_only=True,
                                 countries=scope) if self.product_id else []
        if mode == 'Не подходят':
            rows = [row for row in rows if row['fit_status'] == 'NOT_FIT']
        search = self.company_search.text().strip().casefold()
        mode = self.company_filter.currentText()
        self.company_rows = [row for row in rows if (not search or search in ' '.join(str(row[k] or '') for k in ('name', 'email', 'phone')).casefold()) and (mode != 'Подходят' or row['fit_status'] == 'FIT') and (mode != 'Нужна проверка' or row['fit_status'] == 'INSUFFICIENT_EVIDENCE') and (mode != 'Без УТП' or not row['offer_id']) and (mode != 'Отправлено' or row['sent']) and (mode != 'Ответили' or row['replied'])]
        for index in range(self.company_table.rowCount()):
            for column in (0, 2, 3, 5):
                previous = self.company_table.cellWidget(index, column)
                if previous is not None:
                    previous.hide()
                    self.company_table.removeCellWidget(index, column)
        self.company_table.setRowCount(len(self.company_rows))
        for index, row in enumerate(self.company_rows):
            company = CompanyLink(row['name'])
            company.clicked.connect(lambda checked=False, url=row['url']: open_site(url))
            company.setObjectName('tableLink')
            company.setCursor(Qt.CursorShape.PointingHandCursor)
            company.setEnabled(bool(row['url']))
            company.setToolTip(row['name'] + '\n' + (row['url'] or '') + '\n' + (row['reason'] or '') +
                               '\nДвойной щелчок по строке — карточка компании')
            self.company_table.setCellWidget(index, 0, company)
            email_item = QTableWidgetItem(row['email'] or 'Email не найден')
            email_item.setToolTip((row['email'] + '\nСлужебный адрес, отправка недоступна')
                                  if row['email'] and not row['sendable_email'] else row['email'] or 'Email не найден')
            if not row['email']:
                email_item.setForeground(QColor(COLORS['muted']))
            self.company_table.setItem(index, 1, email_item)
            if row['phone']:
                phone = button(row['phone'], lambda checked=False, value=row['phone']: self.copy_phone(value))
                phone.setObjectName('tableLink')
                phone.setCursor(Qt.CursorShape.PointingHandCursor)
                phone.setToolTip('Скопировать телефон')
                cell_control(self.company_table, index, 2, phone)
            else:
                missing_phone = QTableWidgetItem('Телефон не найден')
                missing_phone.setForeground(QColor(COLORS['muted']))
                self.company_table.setItem(index, 2, missing_phone)
            if row['sent']:
                item = QTableWidgetItem('Отправлено ✓')
                item.setForeground(QColor(COLORS['success']))
                self.company_table.setItem(index, 3, item)
            elif row['uncertain']:
                review = button('Проверяется', lambda checked=False, company_id=row['id']: self.preview_offer(company_id))
                review.setObjectName('cellAction')
                review.setToolTip('Проверить состояние отправки')
                cell_control(self.company_table, index, 3, review)
            elif row['sendable_email'] and row['fit_status'] == 'FIT':
                offer = button('Отправить УТП', lambda checked=False, company_id=row['id']: self.preview_offer(company_id))
                offer.setObjectName('cellAction')
                offer.setToolTip('Подготовить и посмотреть письмо перед отправкой')
                account = self.store.one('SELECT connected FROM mail_accounts WHERE id=1') or {}
                if not account.get('connected'):
                    offer.setEnabled(False)
                    offer.setToolTip('Сначала подключите почту в настройках.')
                cell_control(self.company_table, index, 3, offer)
            else:
                status = 'Email не подходит для отправки' if row['email'] else 'Email не найден'
                item = QTableWidgetItem(status)
                if row['fit_status'] == 'INSUFFICIENT_EVIDENCE':
                    item.setForeground(QColor(COLORS['warning']))
                else:
                    item.setForeground(QColor(COLORS['muted']))
                self.company_table.setItem(index, 3, item)
            reply = QTableWidgetItem('✓' if row['replied'] else '—')
            reply.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if row['replied']:
                reply.setForeground(QColor(COLORS['success']))
                reply.setToolTip('Получен ответ')
            else:
                reply.setForeground(QColor(COLORS['muted']))
                reply.setToolTip('Ответ пока не получен')
            self.company_table.setItem(index, 4, reply)
            history = button('Открыть', lambda checked=False, company_id=row['id']: self.show_history(company_id))
            history.setObjectName('tableLink')
            history.setCursor(Qt.CursorShape.PointingHandCursor)
            history.setToolTip('История переписки')
            cell_control(self.company_table, index, 5, history)
            self.company_table.setRowHeight(index, max(50, self.fontMetrics().height() + 28))
        self.company_empty.setVisible(not self.company_rows)
        self.company_empty.setText('Нажмите «Найти компании».' if self.product_id else 'Выберите товар в «Рынке» или введите свой выше.')

    def copy_phone(self, value):
        QApplication.clipboard().setText(value)
        self.statusBar().showMessage('Телефон скопирован.', 3000)

    def company_details(self, row, column):
        if 0 <= row < len(self.company_rows):
            CompanyDialog(self.store, self.product_id, self.company_rows[row]['id'], self).exec()
            self.refresh_companies()

    def preview_offer(self, company_id):
        OfferDialog(self, company_id).exec()
        self.refresh_companies()

    def show_history(self, company_id):
        HistoryDialog(self.store, self.product_id, company_id, self).exec()

    def start_market(self):
        self.start_research('market')

    def start_companies(self):
        if self.product_id:
            signature = json.dumps(self.countries, ensure_ascii=False)
            run = self.store.one("SELECT id,kind FROM job_runs WHERE product_id=? AND countries=? AND kind='companies' AND status IN ('paused','failed','running','interrupted','complete_partial') AND reason!='user' ORDER BY id DESC LIMIT 1", (self.product_id, signature))
            self.start_research('companies', run_id=run['id'] if run else None,
                                manual_resume=bool(run and run['kind'].startswith('manual:')))
        else:
            self.guide('Сначала выберите товар в «Рынке» или введите свой товар.')

    def add_company(self):
        if not self.product_id:
            return
        dialog = QInputDialog(self)
        dialog.setWindowTitle('Добавить компанию')
        dialog.setLabelText('Ссылка на официальный сайт')
        dialog.setTextValue('https://')
        dialog.setOkButtonText('Добавить')
        dialog.setCancelButtonText('Отмена')
        dialog.resize(480, 140)
        recovery_scheduled = self.recovery_timer.isActive()
        self.recovery_timer.stop()
        if dialog.exec() and dialog.textValue().strip():
            self.start_research('companies', dialog.textValue().strip())
        if recovery_scheduled and self._auto_recovery_enabled:
            self.recovery_timer.start(100)

    def _saved_manual_runs(self):
        return self.store.query("""SELECT r.id, (SELECT json_extract(q.payload,'$.result.url')
            FROM job_queue q WHERE q.run_id=r.id AND json_extract(q.payload,'$.manual')=1
            ORDER BY q.id LIMIT 1) AS url FROM job_runs r
            WHERE r.product_id=? AND r.countries=? AND r.kind LIKE 'manual:%'
            AND r.status IN ('paused','failed','running','interrupted','complete_partial') AND r.reason!='user'
            AND EXISTS (SELECT 1 FROM job_queue q WHERE q.run_id=r.id AND q.status!='done')
            ORDER BY r.id DESC""", (self.product_id, json.dumps(self.countries, ensure_ascii=False)))

    def resume_manual_company(self):
        runs = self._saved_manual_runs()
        if not runs:
            return
        names = [f"{row['url'] or 'Сохранённый поиск'} (№ {row['id']})" for row in runs]
        name, accepted = QInputDialog.getItem(self, 'Поиск по ссылке', 'Выберите сохранённый поиск', names, 0, False)
        if accepted:
            self.start_research('companies', run_id=runs[names.index(name)]['id'], manual_resume=True)

    def start_research(self, kind, manual_url=None, run_id=None, manual_resume=False, recovery=False, saved_scope=None):
        if self._foreground_worker is not None:
            return
        if self.search_check_busy:
            self.statusBar().showMessage('Дождитесь проверки поискового источника.', 8000)
            return
        if self.research_cancel is not None:
            self.statusBar().showMessage('Дождитесь завершения текущего поиска.', 8000)
            return
        countries, product_id = saved_scope or (list(self.countries), self.product_id)
        if not countries:
            self.statusBar().showMessage('Выберите страны исследования.', 8000)
            return
        market_resume = kind == 'market' and bool(self.store.one(
            "SELECT id FROM job_runs WHERE kind='market' AND product_id IS NULL AND countries=? AND status IN ('paused','failed','running','interrupted','complete_partial') LIMIT 1",
            (json.dumps(self.countries, ensure_ascii=False),)))
        sources = (self.research.configured_sources(kind) if hasattr(self.research, 'configured_sources') else
                   self.research.available_sources(kind) if hasattr(self.research, 'available_sources') else None)
        if not manual_url and not manual_resume and not run_id and not market_resume and sources == []:
            diagnostic = getattr(self.research, 'no_sources_error', None)
            message = (str(diagnostic(kind)) if diagnostic else
                       'Нет доступных источников поиска. Проверьте подключения в настройках.')
            self.guide(message, settings=True)
            return
        self.recovery_timer.stop()
        visible_scope = countries == self.countries and (kind == 'market' or product_id == self.product_id)
        self.clear_guide()
        if kind == 'market' and visible_scope:
            if not recovery:
                self._clear_market_view()
                self._market_started_scope = tuple(countries)
                self._market_run_id = None
                self._market_notice_countries = None
                self._scoped_view = True
                self.store.set_setting('research.scoped_view', True)
            self._market_run_snapshot = False
            self.clear_guide()
            self.market_research_notice.setText('Идёт исследование рынка…')
            self.market_research_notice.show()
        elif visible_scope:
            self.company_research_notice.setText('Поиск идёт. Ищем компании, которым может подойти товар.')
            self.company_research_notice.show()
        self.research_cancel = threading.Event()
        self.research_kind = kind
        token = self.research_cancel
        generation = self._scope_generation
        def current_scope():
            return (generation == self._scope_generation and countries == self.countries
                    and (kind == 'market' or product_id == self.product_id))
        self.market_start.setEnabled(False)
        self.company_start.setEnabled(False)
        self.manual_company.setEnabled(False)
        self.branches.setEnabled(False)
        self.country_button.setEnabled(False)
        for check in self.source_checks.values():
            check.setEnabled(False)
        def execute(emit):
            if kind == 'market':
                if run_id is not None and hasattr(self.research, 'resume_market'):
                    return self.research.resume_market(run_id, countries, emit, token)
                return self.research.research_market(countries, emit, token)
            if run_id is not None:
                return self.research.resume_companies(run_id, product_id, countries, emit, token)
            return self.research.find_companies(product_id, countries, emit, token, manual_url=manual_url)
        def failed(message):
            if recovery and run_id is not None:
                self._recovery_attempted.add(run_id)
            try:
                self.store.audit('research.failed', str(message)[:1000])
            except Exception as exc:
                log_exception('Аудит сбоя исследования', exc, run_id=run_id)
            if not current_scope():
                return
            if kind == 'market':
                self.market_research_notice.setText('Не удалось закончить поиск. Найденные результаты сохранены.')
                self.market_research_notice.show()
                self.guide(message, tone='error')
            else:
                self.guide(message, tone='error')
        self.submit(execute, lambda result: self.research_done(result) if current_scope() else None,
                    finished=lambda: self.research_finished(refresh=current_scope()), failed=failed,
                    context='Исследование', busy_message='Идёт поиск…', cancel=self.cancel_research, run_id=run_id)

    def cancel_research(self):
        if self.research_cancel is not None:
            self.research_cancel.set()
            self.busy_overlay.message.setText('Остановка…')
            self.busy_overlay.cancel_button.setEnabled(False)
            notice = self.market_research_notice if self.research_kind == 'market' else self.company_research_notice
            notice.setText('Остановка… Найденные результаты сохраняются.')
            notice.show()
            self.statusBar().showMessage('Остановка…')

    def research_done(self, result):
        if isinstance(result, dict):
            if self.research_kind == 'market':
                self._market_run_id = result.get('run_id', self._market_run_id)
                self._market_notice_countries = json.dumps(self.countries, ensure_ascii=False)
                self.clear_guide()
                message = result.get('message')
                if (ranking := result.get('ranking')) is not None:
                    self._market_run_snapshot = True
                    self._market_loaded_countries = tuple(self.countries)
                    self._show_market(ranking)
                elif result.get('run_id'):
                    message = market_summary(self.store, result['run_id'], self.countries,
                                             count=result.get('count', len(self.market_rows)))['message']
                self.market_research_notice.setText(message or 'Исследование закончено. Результаты сохранены.')
                self.market_research_notice.show()
                return
            status = result.get('status')
            count = result.get('count', len(self.company_rows))
            exhausted = {'sources_exhausted': 'Доступные источники исчерпаны. ',
                         'sources_unavailable': 'Часть источников не ответила. '}.get(result.get('reason'), '')
            message = (f'Поиск завершён. {exhausted}Найдено компаний: {count}.' if status in ('complete', 'completed', 'complete_partial') else
                       'Не удалось закончить поиск. Найденные результаты сохранены.')
            if status == 'paused':
                message = result.get('message', message)
            if result.get('sources_total') and status in ('complete', 'completed', 'complete_partial'):
                message += coverage_message(result)
            if result.get('fit_pending'):
                message += f" Ожидают оценки GigaChat: {result['fit_pending']}."
            self.clear_guide()
            self.company_research_notice.setText(message)
            self.company_research_notice.show()

    def research_finished(self, *, refresh=True):
        kind = self.research_kind
        self.research_cancel = None
        if self._closing:
            return
        self.market_start.setEnabled(True)
        self.company_start.setEnabled(bool(self.product_id))
        self.manual_company.setEnabled(bool(self.product_id))
        self.branches.setEnabled(True)
        self.country_button.setEnabled(True)
        for check in self.source_checks.values():
            check.setEnabled(True)
        self.market_start.show()
        self.company_start.show()
        if refresh:
            self.refresh_companies()
        self.update_resume_labels()
        self.update_search_usage()
        self.update_ai_status()
        if not self.schedule_recovery():
            self.start_maintenance()

    def start_maintenance(self, *, startup=False):
        if self._closing or self._foreground_worker is not None:
            return
        if self.store.legacy_review_pending():
            def reviewed(_):
                self.refresh_companies()
                self.start_maintenance()
            self.submit(lambda emit: self.store.review_legacy_fit(), reviewed,
                        busy_message='Проверяем сохранённые оценки компаний')
        elif self.maintenance_cancel is None and self.store.retention_due() and not self.recovery_timer.isActive():
            token = self.maintenance_cancel = threading.Event()
            def finished():
                self.maintenance_cancel = None
            self.submit(lambda emit: self.store.retention(startup=True, cancel=token), finished=finished,
                        failed=lambda message: self.statusBar().showMessage(message, 15000))

    def update_resume_labels(self):
        self.market_start.setText('Найти товары')
        self.company_start.setText('Найти компании')
        self.restore_research_notices()

    def restore_research_notices(self):
        signature = json.dumps(self.countries, ensure_ascii=False)
        for kind, product_id, widget in (('market', None, self.market_research_notice),
                                         ('companies', self.product_id, self.company_research_notice)):
            if kind == 'market' and self._market_started_scope != tuple(self.countries):
                widget.clear()
                widget.hide()
                continue
            if kind == 'companies':
                row = self.store.one("""SELECT kind,status,message FROM job_runs WHERE
                    (kind='companies' OR kind LIKE 'manual:%') AND product_id IS ? AND countries=?
                    ORDER BY (status IN ('paused','failed','running','interrupted','complete_partial')) DESC,id DESC LIMIT 1""",
                                     (product_id, signature))
            else:
                row = self.store.one('SELECT status,message FROM job_runs WHERE kind=? AND product_id IS ? AND countries=? ORDER BY id DESC LIMIT 1', (kind, product_id, signature))
            if kind == 'market' and self._market_run_id is not None:
                text = market_summary(self.store, self._market_run_id, self.countries, count=len(self.market_rows))['message']
            elif kind == 'market':
                # No run id has been delivered for the active request yet.
                # Never read an older run's notice or assume it is a company.
                text = widget.text()
            else:
                if row and (row['status'] == 'complete_partial' or (
                        row['status'] == 'paused' and row['message'].startswith('Найдено'))) and self.research_cancel is None:
                    text = row['message']
                elif row and row['status'] in ('paused', 'failed', 'running', 'interrupted', 'complete_partial'):
                    text = ('Поиск идёт. Ищем компании, которым может подойти товар.' if self.research_cancel is not None else
                            'Незавершённый поиск сохранён.' + (
                                ' Продолжится в режиме автоматического восстановления.' if self._auto_recovery_enabled else
                                 ' В меню «Ещё» выберите «Продолжить поиск по ссылке».' if row['kind'].startswith('manual:') else
                                ' Нажмите «Найти компании», чтобы продолжить.'))
                else:
                    text = row['message'] if row else ''
            widget.setText(text)
            widget.setVisible(bool(text))

    def refresh_research(self):
        if self._closing:
            return
        # The final table is refreshed after the worker has safely stopped.
        return

    def _recovery_run(self):
        runs = self.store.query("""SELECT r.id,r.kind,r.product_id,r.countries,r.reason,
            COALESCE(MIN(CASE WHEN q.status IN ('pending','deferred')
                THEN COALESCE(json_extract(q.payload,'$.ready_at'),0) ELSE 0 END),0) AS ready_at
            FROM job_runs r LEFT JOIN job_queue q ON q.run_id=r.id AND q.status IN ('pending','deferred','running')
                AND (COALESCE(json_extract(q.payload,'$.phase'),'')!='fit_review' OR r.reason='ai_pending')
            WHERE r.reason!='user' AND (r.kind NOT LIKE 'manual:%' OR q.id IS NOT NULL) AND (
                r.status IN ('paused','interrupted','failed','running') OR
                (r.status='complete_partial' AND r.reason='ai_pending' AND q.id IS NOT NULL) OR
                (r.status='complete' AND r.kind='market' AND q.status='deferred'))
            GROUP BY r.id ORDER BY ready_at,r.id""")
        for run in runs:
            if run['id'] in self._recovery_attempted:
                continue
            if run['kind'] == 'market' and (
                    run['id'] != self._market_run_id or self._market_started_scope != tuple(self.countries)):
                continue
            if run['reason'] == 'ai_pending' and (
                    not self.store.get_setting('ai.auto_assess', True) or not self.secrets.get('gigachat_key')):
                continue
            try:
                countries = json.loads(run['countries'])
            except (ValueError, TypeError):
                continue
            if not isinstance(countries, list) or not (countries := canonical_countries(countries)):
                continue
            return run, countries
        return None

    def schedule_recovery(self, *, minimum_delay=100):
        if self._closing or not self._auto_recovery_enabled or not hasattr(self.research, 'resume_market'):
            return False
        saved = self._recovery_run()
        if saved is None:
            self.recovery_timer.stop()
            return False
        delay = int(max(0, saved[0]['ready_at'] - time.time()) * 1000) + 1
        self.recovery_timer.start(min(2_000_000_000, max(minimum_delay, delay)))
        return delay <= minimum_delay

    def recover_research(self):
        if self._closing or not self._auto_recovery_enabled:
            return
        if self._foreground_worker is not None or self.search_check_busy:
            self.recovery_timer.start(1000)
            return
        saved = self._recovery_run()
        if saved is None:
            self.start_maintenance()
            return
        run, countries = saved
        if run['ready_at'] > time.time():
            self.schedule_recovery()
            return
        if run['reason'] == 'ai_pending':
            self._recovery_attempted.add(run['id'])
        kind = 'market' if run['kind'] == 'market' else 'companies'
        self.start_research(kind, run_id=run['id'], manual_resume=run['kind'].startswith('manual:'),
                            recovery=True, saved_scope=(countries, run['product_id']))

    def build_settings(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 12, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget()
        content.setObjectName('settingsContent')
        grid = QGridLayout(content)
        grid.setContentsMargins(0, 0, 12, 6)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        ai_group = QGroupBox('GigaChat')
        ai_group.setObjectName('aiCard')
        form = QFormLayout(ai_group)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.giga_key = field('Ключ авторизации', True)
        self.giga_key.setText(self.secrets.get('gigachat_key'))
        self.ai_scope = QComboBox()
        self.ai_scope.addItems(['GIGACHAT_API_PERS', 'GIGACHAT_API_B2B', 'GIGACHAT_API_CORP'])
        self.ai_scope.setCurrentText(self.store.get_setting('ai.scope', 'GIGACHAT_API_PERS'))
        self.ai_model = QComboBox()
        models = list(dict.fromkeys(['GigaChat-2'] + self.store.get_setting('ai.models', [])))
        self.ai_model.addItems(models)
        self.ai_model.setCurrentText(self.store.get_setting('ai.model', 'GigaChat-2'))
        self.ai_limit = spin(1000, 1_000_000, self.store.get_setting('ai.token_limit', 30000))
        self.ai_status = label('Не подключено')
        self.ai_status.setObjectName('muted')
        self.ai_model.currentTextChanged.connect(lambda _: self.update_ai_status(refresh_models=False))
        self.ai_budget_status = label('')
        self.ai_budget_status.setObjectName('muted')
        self.ai_auto_assess = QCheckBox('Автоматически оценивать компании')
        self.ai_auto_assess.setChecked(self.store.get_setting('ai.auto_assess', True))
        self.ai_auto_assess.setToolTip('Если локальных фактов недостаточно, GigaChat может использовать токены для оценки.')
        self.ai_market_review = QCheckBox('Сопоставлять факты рынка в GigaChat')
        self.ai_market_review.setChecked(self.store.get_setting('ai.market_review', True))
        self.ai_market_review.setToolTip('После поиска отправляется компактный набор подтверждённых фактов. Используется лимит токенов.')
        self.ai_test = button('Проверить', self.test_ai)
        self.ai_reconcile = button('Сверить расход', self.reconcile_ai_usage)
        for title, widget in [('Ключ', self.giga_key), ('Доступ', self.ai_scope), ('Модель', self.ai_model), ('Лимит токенов', self.ai_limit)]:
            form.addRow(title, widget)
        form.addRow(self.ai_status)
        form.addRow(self.ai_budget_status)
        form.addRow(self.ai_auto_assess)
        form.addRow(self.ai_market_review)
        form.addRow(self.ai_test)
        form.addRow(self.ai_reconcile)
        grid.addWidget(ai_group, 0, 0)

        sender_group = QGroupBox('Компания-отправитель')
        sender_group.setObjectName('senderCard')
        form = QFormLayout(sender_group)
        self.sender_name = field('Компания')
        self.sender_name.setText(self.store.get_setting('sender.name', 'Аргон'))
        self.sender_signature = field('Имя, должность, контакты')
        self.sender_signature.setText(self.store.get_setting('sender.signature', ''))
        form.addRow('Название', self.sender_name)
        form.addRow('Подпись', self.sender_signature)

        mail_group = QGroupBox('Почта')
        mail_group.setObjectName('mailCard')
        form = QFormLayout(mail_group)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        account = self.store.one('SELECT * FROM mail_accounts WHERE id=1') or {}
        self.mail_provider = QComboBox()
        for key, title in [('gmail', 'Gmail (Google)'), ('yandex', 'Яндекс.Почта'), ('manual', 'Вручную (IMAP/SMTP)')]:
            self.mail_provider.addItem(title, key)
        self.mail_provider.setCurrentIndex(max(0, self.mail_provider.findData(account.get('provider', 'gmail'))))
        provider = self.mail_provider.currentData()
        host = 'gmail.com' if provider == 'gmail' else 'yandex.ru'
        self.mail_email = field('name@gmail.com' if provider == 'gmail' else 'name@yandex.ru')
        self.mail_email.setText(account.get('email', ''))
        self.mail_password = field('Отдельный пароль приложения', True)
        self.mail_password.setText(self.secrets.get('mail_password'))
        self.imap_host = field('imap.' + host)
        self.imap_host.setText(account.get('imap_host', 'imap.' + host))
        self.imap_port = spin(1, 65535, account.get('imap_port', 993))
        self.smtp_host = field('smtp.' + host)
        self.smtp_host.setText(account.get('smtp_host', 'smtp.' + host))
        self.smtp_port = QComboBox()
        self.smtp_port.addItems(['465', '587'])
        self.smtp_port.setCurrentText(str(account.get('smtp_port', 465)))
        self.mail_provider.setParent(self)
        self.mail_provider.hide()
        form.addRow('Email', self.mail_email)
        form.addRow('Пароль', self.mail_password)
        self.mail_advanced = QWidget()
        advanced = QFormLayout(self.mail_advanced)
        advanced.setContentsMargins(0, 0, 0, 0)
        for title, widget in [('IMAP', self.imap_host), ('Порт IMAP', self.imap_port), ('SMTP', self.smtp_host), ('Порт SMTP', self.smtp_port)]:
            advanced.addRow(title, widget)
        form.addRow(self.mail_advanced)
        self.mail_help = label('')
        self.mail_help.setObjectName('muted')
        form.addRow(self.mail_help)
        self.mail_help_toggle = QPushButton('Если пароль недоступен ▸')
        self.mail_help_toggle.setObjectName('textLink')
        self.mail_help_toggle.setCheckable(True)
        self.mail_help_detail = label('')
        self.mail_help_detail.setObjectName('muted')
        self.mail_help_toggle.toggled.connect(lambda expanded: self.mail_help_detail.setVisible(expanded))
        self.mail_help_toggle.setParent(self)
        self.mail_help_detail.setParent(self)
        self.mail_help_toggle.hide()
        self.mail_help_detail.hide()
        self.mail_password_link = button('Создать пароль Google', lambda: open_site('https://myaccount.google.com/apppasswords'))
        self.mail_password_link.setObjectName('textLink')
        self.mail_password_link.setParent(self)
        self.mail_password_link.hide()
        self.mail_provider.currentIndexChanged.connect(self.mail_provider_changed)
        self.mail_email.textChanged.connect(self.mail_provider_changed)
        self.mail_provider_changed()
        self.mail_status = label('Подключено' if account.get('connected') else 'Не подключено')
        self.mail_status.setObjectName('muted')
        form.addRow(self.mail_status)
        self.mail_daily_limit = spin(1, 1000, daily_limit(self.store))
        self.mail_daily_limit.setParent(self)
        self.mail_daily_limit.hide()
        self.mail_warmup = label('Для нового ящика начните с нескольких писем в день и увеличивайте объём постепенно.')
        self.mail_warmup.setObjectName('warningNotice')
        self.mail_warmup.hide()
        self.mail_warmup.setParent(self)
        self.mail_folder = button('Выбрать папку отправленных', self.choose_sent_folder)
        self.mail_folder.setParent(self)
        self.mail_folder.hide()
        self.mail_reply_folders = button('Выбрать дополнительные папки ответов', self.choose_reply_folders)
        self.mail_reply_folders.setParent(self)
        self.mail_reply_folders.hide()
        self.mail_context = QMenu(mail_group)
        self.mail_context.addAction('Выбрать папку отправленных', self.choose_sent_folder)
        self.mail_context.addAction('Выбрать папки ответов', self.choose_reply_folders)
        mail_group.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        for action in self.mail_context.actions():
            mail_group.addAction(action)
        row = QHBoxLayout()
        self.mail_test = button('Подключить', self.test_mail)
        self.mail_disconnect = button('Отключить', self.disconnect_mail)
        self.mail_disconnect.setVisible(bool(account.get('connected')))
        row.addWidget(self.mail_test)
        row.addWidget(self.mail_disconnect)
        form.addRow(row)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(sender_group)
        right_layout.addWidget(mail_group)
        right_layout.addStretch()
        grid.addWidget(right, 0, 1, 1, 1)
        grid.setAlignment(ai_group, Qt.AlignmentFlag.AlignTop)

        search_group = QGroupBox('Поисковые источники')
        search_group.setObjectName('searchCard')
        search_layout = QVBoxLayout(search_group)
        search_layout.addWidget(label('Доступен поиск без ключей. Для API-источников бесплатный доступ проверяется отдельно; Tavily Researcher поддерживает бесплатную квоту.'))
        self.source_list = QWidget()
        source_list_layout = QVBoxLayout(self.source_list)
        source_list_layout.setContentsMargins(0, 0, 0, 0)
        search_layout.addWidget(self.source_list)
        self.source_enabled = {}
        self.source_keys = {}
        self._source_key_generations = {}
        self.source_status = {}
        self.source_usage = {}
        self.source_checks = {}
        # Source selection belongs to the research engine, not the user.
        # Keep the legacy settings keys for compatibility and test isolation.
        automatic = {f'search.{name}_enabled': True
                     for name in (*KEYLESS_SOURCES, 'firecrawl', 'tavily')}
        if not self.store.get_setting('search.automatic_sources_v1', False):
            apply_settings(self.store, self.secrets, {**automatic, 'search.automatic_sources_v1': True}, {})
        for name, title in {**KEYLESS_SOURCES, **KEYED_SOURCES}.items():
            keyed = name in KEYED_SOURCES
            card = QGroupBox(title)
            card.setObjectName('sourceCard')
            card_grid = QGridLayout(card)
            card_grid.setColumnStretch(1, 1)
            enabled = QCheckBox('Использовать')
            enabled.setChecked(self.store.get_setting('search.' + name + '_enabled', not keyed or name in ('firecrawl', 'tavily')))
            enabled.setToolTip('Firecrawl может работать без ключа в доступной бесплатной квоте.' if name == 'firecrawl' else 'Включить источник для поиска')
            self.source_enabled[name] = enabled
            enabled.setParent(card)
            enabled.hide()
            if keyed:
                key_input = field('Необязательный ключ' if name == 'firecrawl' else 'API-ключ', True)
                key_input.setText(self.secrets.get(name + '_key'))
                self.source_keys[name] = key_input
                card_grid.addWidget(key_input, 0, 1)
                if name in UNVERIFIABLE_KEYS:
                    key_input.setReadOnly(True)
                    key_input.setPlaceholderText('Ключ пока не используется')
                    enabled.setEnabled(False)
                elif name == 'firecrawl':
                    key_input.setPlaceholderText('Оставьте пустым для доступа без ключа')
            else:
                card_grid.addWidget(label('Без ключа'), 0, 1)
            check = button('Проверить', lambda checked=False, source=name: self.test_search(source))
            self.source_checks[name] = check
            card_grid.addWidget(check, 0, 2)
            status = label('Неактивен')
            status.setObjectName('muted')
            self.source_status[name] = status
            roles = {'overpass': 'Компании', 'wikidata': 'Компании', 'mediawiki': 'Компании',
                     'catalog': 'Компании', 'comtrade': 'Статистика',
                     'procurement': 'Закупки · Рынок · Компании', 'rss': 'Рынок · Компании',
                     'gdelt': 'Рынок · Компании'}
            card_grid.addWidget(label(roles.get(name, 'Рынок · Компании')), 1, 0)
            card_grid.addWidget(status, 1, 1, 1, 2)
            usage = label('Учтено запросов: 0 · Остаток квоты: неизвестен')
            usage.setObjectName('muted')
            self.source_usage[name] = usage
            usage.hide()
            source_list_layout.addWidget(card)
        # Retain these attributes for existing integrations; all controls are per-source.
        self.exa_key, self.fire_key = self.source_keys['exa'], self.source_keys['firecrawl']
        self.exa_enabled, self.fire_enabled = self.source_enabled['exa'], self.source_enabled['firecrawl']
        self.search_test = self.source_checks['firecrawl']
        # Retained only for compatibility with existing integrations/settings.
        # A checkbox cannot prove billing is disabled and is no longer offered.
        self.free_confirmed = QCheckBox(self)
        self.free_confirmed.setChecked(self.store.get_setting('search.free_confirmed', False))
        self.free_confirmed.hide()
        # Recovery is part of the research workflow.
        self.auto_recovery = QCheckBox(self)
        self.auto_recovery.hide()
        self.extra_source_fields = {}
        for setting, title in [('rss_urls', 'RSS-ленты'), ('catalog_urls', 'Каталоги'), ('procurement_urls', 'Публикации закупок')]:
            item = field('URL через пробел; только разрешённые публичные страницы')
            urls = self.store.get_setting('search.' + setting, None if setting == 'rss_urls' else [])
            item.setText(' '.join(RSSProvider.effective_urls(urls) if setting == 'rss_urls' else urls))
            item.setToolTip('Собственные источники. Указывайте только адреса, разрешённые для автоматического чтения.')
            if setting == 'procurement_urls':
                item.setPlaceholderText('Прямые URL разрешённых публикаций через пробел')
                item.setToolTip('На вкладке «Рынок» читаются только указанные страницы. '
                                'Вводите прямые ссылки на публичные закупки, разрешённые для автоматического чтения.')
            self.extra_source_fields[setting] = item
            item.setParent(self)
            item.hide()
        self.search_status = label('')
        self.search_status.setObjectName('muted')
        self.search_status.setParent(self)
        self.search_status.hide()
        grid.addWidget(search_group, 1, 0, 1, 2)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        footer = QHBoxLayout()
        footer_note = label('Ключи защищены хранилищем Windows.')
        if getattr(self.secrets, 'warnings', []):
            warning = label('\n'.join(self.secrets.warnings))
            warning.setObjectName('warningNotice')
            layout.addWidget(warning)
        footer_note.setWordWrap(False)
        footer.addWidget(footer_note)
        footer.addStretch()
        self.save_settings_button = button('Сохранить', self.save_settings, True)
        footer.addWidget(self.save_settings_button)
        layout.addLayout(footer)
        self.tabs.addTab(page, 'Настройки')
        self.search_usage_timer = QTimer(self)
        self.search_usage_timer.setSingleShot(True)
        self.search_usage_timer.setInterval(250)
        self.search_usage_timer.timeout.connect(self.update_search_usage)
        for name, key_input in self.source_keys.items():
            self._source_key_generations[name] = 0
            key_input.textChanged.connect(lambda _, source=name: self._source_key_changed(source))
        for enabled in self.source_enabled.values():
            enabled.toggled.connect(lambda *_: self.search_usage_timer.start())
        self.update_ai_status()
        self.update_search_usage()

    def _source_key_changed(self, name):
        self._source_key_generations[name] += 1
        self.search_usage_timer.start()

    def mail_provider_changed(self, *_):
        self.mail_advanced.hide()
        self.mail_help.setText('Для Gmail используйте пароль приложения Google; обычный пароль может не подойти.')
        self.mail_help_toggle.setChecked(False)
        self.mail_help_detail.hide()
        self.mail_help_toggle.hide()
        self.mail_password_link.hide()
        self.mail_email.setPlaceholderText('Полный email')

    def _mail_values(self, email, old):
        from sales_manager.mail.service import address, provider_settings

        if address(email) != email:
            raise ValueError('Укажите один корректный email отправителя.')
        domain = email.rsplit('@', 1)[-1]
        provider = ('gmail' if domain in ('gmail.com', 'googlemail.com') else
                    'yandex' if domain in ('yandex.ru', 'yandex.com', 'ya.ru', 'yandex.by', 'yandex.kz') else '')
        if not provider:
            if old.get('provider') == 'manual' and old.get('email', '').casefold() == email:
                provider = 'manual'
            else:
                raise ValueError('Этот почтовый провайдер пока не поддерживается автоматически. Используйте Gmail или Яндекс.Почту.')
        settings = old if old.get('provider') == provider and old.get('email', '').casefold() == email else provider_settings(provider)
        imap_host, imap_port, smtp_host, smtp_port = (settings[key] for key in
            ('imap_host', 'imap_port', 'smtp_host', 'smtp_port'))
        if any(not re.fullmatch(r'[A-Za-z0-9.-]+', host or '') for host in (imap_host, smtp_host)):
            raise ValueError('Проверьте адреса почтовых серверов.')
        if int(imap_port) != 993 or int(smtp_port) not in (465, 587):
            raise ValueError('Поддерживаются IMAP 993 и SMTP 465/587 с TLS.')
        return email, provider, imap_host, imap_port, smtp_host, smtp_port

    def save_settings(self, *_, verified_mail=None):
        try:
            from sales_manager.mail.service import provider_settings

            # Phase 1: build and validate EVERYTHING, including the mailbox,
            # before changing a single database row or credential.
            email = self.mail_email.text().strip().casefold()
            if self.ai_scope.currentText() not in ('GIGACHAT_API_PERS', 'GIGACHAT_API_B2B', 'GIGACHAT_API_CORP'):
                raise ValueError('Выберите корректный доступ GigaChat.')
            settings = {
                'sender.name': self.sender_name.text().strip() or 'Аргон',
                'sender.signature': self.sender_signature.text().strip(),
                'ai.scope': self.ai_scope.currentText(), 'ai.model': self.ai_model.currentText(),
                'ai.token_limit': self.ai_limit.value(),
                'ai.auto_assess': self.ai_auto_assess.isChecked(),
                'ai.market_review': self.ai_market_review.isChecked(),
                'search.exa_enabled': self.exa_enabled.isChecked(),
                'search.firecrawl_enabled': self.fire_enabled.isChecked(),
                'search.free_confirmed': self.free_confirmed.isChecked(),
            }
            settings.update({'search.' + name + '_enabled': widget.isChecked()
                             for name, widget in self.source_enabled.items()})
            credentials = {'gigachat_key': self.giga_key.text().strip()}
            credentials.update({name + '_key': widget.text().strip()
                                for name, widget in self.source_keys.items()})
            if credentials['tavily_key'] and credentials['tavily_key'] != self.secrets.get('tavily_key'):
                settings['search.tavily_enabled'] = True
            ai_changed = (credentials['gigachat_key'] != self.secrets.get('gigachat_key') or
                          settings['ai.scope'] != self.store.get_setting('ai.scope', 'GIGACHAT_API_PERS'))
            if ai_changed:
                # A generation changes even if a user switches back to the old key:
                # replies from either previous connection must not overwrite it.
                settings.update({'ai.connection_generation': uuid.uuid4().hex,
                                 'ai.balance': None, 'ai.checked_at': '', 'ai.models': []})
            mail_values = None
            mail_password = None
            sent_folder = None
            old = self.store.one('SELECT * FROM mail_accounts WHERE id=1') or {}
            if email:
                values = self._mail_values(email, old)
                mail_password = self.mail_password.text()
                changed = (values != tuple(old.get(key) for key in
                           ('email', 'provider', 'imap_host', 'imap_port', 'smtp_host', 'smtp_port'))
                           or self.secrets.get('mail_password') != mail_password)
                if verified_mail is not None:
                    if verified_mail[:2] != (values, mail_password):
                        raise ValueError('Настройки почты изменились во время проверки. Подключите почту ещё раз.')
                    mail_values, sent_folder = values, verified_mail[2]
                elif changed:
                    if self.mail_busy:
                        raise ValueError('Дождитесь завершения работы с почтой перед сменой подключения.')
                    mail_values = values
            elif verified_mail is not None:
                raise ValueError('Настройки почты изменились во время проверки. Подключите почту ещё раз.')
            elif old.get('email') or old.get('connected') or self.secrets.get('mail_password'):
                if self.mail_busy:
                    raise ValueError('Дождитесь завершения работы с почтой перед сменой подключения.')
                # Retain mailbox configuration and all message history while
                # explicitly disabling the account and removing its password.
                defaults = provider_settings(self.mail_provider.currentData())
                mail_values = ('', old.get('provider') or self.mail_provider.currentData(),
                               old.get('imap_host') or defaults['imap_host'], old.get('imap_port') or defaults['imap_port'],
                               old.get('smtp_host') or defaults['smtp_host'], old.get('smtp_port') or defaults['smtp_port'])
                mail_password = ''
            # Phase 2: one SQLite transaction and compensating credential restore.
            apply_settings(self.store, self.secrets, settings, credentials,
                           mail_values, mail_password, sent_folder=sent_folder)
            self.source_enabled['tavily'].setChecked(settings['search.tavily_enabled'])
            if ai_changed:
                self._recovery_attempted.clear()
            self.schedule_recovery()
            if mail_values is not None:
                self.mail_status.setText('Подключено' if sent_folder is not None else 'Не подключено')
                self.mail_disconnect.setVisible(sent_folder is not None)
                if not email:
                    self.mail_password.clear()
            if ai_changed:
                self.update_ai_status()
            self.update_ai_budget()
            self.statusBar().showMessage('Настройки сохранены.', 5000)
            self.update_search_usage()
            return True
        except Exception as exc:
            error_id = log_exception('Сохранение настроек', exc)
            QMessageBox.information(self, 'Настройки', humanize_error(exc, error_id))
            return False

    def reconcile_ai_usage(self):
        estimate = max(0, int(self.store.get_setting('ai.unconfirmed_tokens', 0) or 0))
        if not estimate:
            QMessageBox.information(self, 'Сверка расхода', 'Неподтверждённого расхода нет.')
            return
        actual, accepted = QInputDialog.getInt(
            self, 'Сверка расхода',
            f'Оценка неподтверждённого расхода: {estimate} токенов.\n'
            'Проверьте у GigaChat и укажите общий фактический расход именно по этим запросам. '
            'Не включайте уже подтверждённый расход:', 0, 0, 2147483647)
        if not accepted:
            return
        if QMessageBox.question(self, 'Подтверждение сверки',
                                f'Заменить оценку {estimate} на проверенный расход {actual} токенов?') != QMessageBox.StandardButton.Yes:
            return
        try:
            self.ai.reconcile_uncertain_usage(actual, expected_estimate=estimate)
            self.update_ai_status()
        except Exception as exc:
            error_id = log_exception('Сверка расхода GigaChat', exc)
            QMessageBox.information(self, 'Сверка расхода', humanize_error(exc, error_id))

    def update_ai_status(self, *, refresh_models=True):
        models = self.store.get_setting('ai.models', [])
        if refresh_models and models:
            model = self.ai_model.currentText()
            if model not in models:
                model = self.store.get_setting('ai.model', 'GigaChat-2')
            with QSignalBlocker(self.ai_model):
                self.ai_model.clear()
                self.ai_model.addItems(models)
                self.ai_model.setCurrentText(model)
        usage = self.store.token_usage()
        balance = self.store.get_setting('ai.balance')
        checked = self.store.get_setting('ai.checked_at', '')
        if not checked:
            text = 'Не подключено'
        elif isinstance(balance, dict) and any(isinstance(balance.get(key), list) for key in ('balance', 'balances')):
            balances = balance.get('balance') or balance.get('balances') or []
            model = self.ai_model.currentText()
            entries = [(str(row.get('model') or row.get('usage') or ''), row.get('value', '—'))
                       for row in balances if isinstance(row, dict)]
            entries.sort(key=lambda row: row[0].casefold() != model.casefold())
            detail = ', '.join(f'{value} токенов ({name or "модель не указана"}'
                               + (', выбрана)' if name.casefold() == model.casefold() else ')')
                               for name, value in entries)
            text = ('Остаток: ' + detail if detail else 'Баланс получен') + ' · ' + str(checked)[:16]
        else:
            text = 'Баланс по API недоступен'
        incomplete = self.store.get_setting('ai.usage_incomplete', False)
        unconfirmed = max(0, int(self.store.get_setting('ai.unconfirmed_tokens', 0) or 0))
        uncertain = int(self.store.get_setting('ai.uncertain_requests', 0) or 0)
        tail = (f'\nНеподтверждённый расход (оценка, включая обрывы связи): {unconfirmed} токенов'
                + (f'; потерянных ответов: {uncertain}' if uncertain else '')
                if incomplete else '')
        self.ai_status.setText(f'{text}\nПодтверждённый расход: {usage} токенов{tail}')
        self.ai_status.setToolTip(json.dumps(balance, ensure_ascii=False) if balance else '')
        self.update_ai_budget()

    def update_ai_budget(self):
        used = self.store.token_usage()
        unconfirmed = max(0, int(self.store.get_setting('ai.unconfirmed_tokens', 0) or 0))
        limit = int(self.store.get_setting('ai.token_limit', 30000))
        self.ai_budget_status.setText(f'Остаток локального лимита: {max(0, limit - used - unconfirmed)} из {limit} токенов')
        if callable(getattr(type(self.ai), 'usage_by_operation', None)):
            by_operation = self.ai.usage_by_operation()
            labels = {'market_review': 'Спрос', 'buyer_plan': 'План поиска', 'fit': 'Оценка компаний',
                      'fit_batch': 'Пакетная оценка компаний', 'offer': 'УТП',
                      'product_names': 'Проверка названий товаров', 'manual_reconciliation': 'Ручная сверка'}
            lines = []
            for operation, data in by_operation.items():
                line = f'{labels.get(operation, operation)} · {data["tokens"]} токенов'
                if operation != 'manual_reconciliation':
                    line += f' / {data["requests"]} запросов'
                    if data.get('unknown_requests'):
                        line += f' · без данных о расходе: {data["unknown_requests"]}'
                lines.append(line)
            if unconfirmed:
                lines.append(f'Неподтверждённый расход · {unconfirmed} токенов зарезервировано')
            self.ai_budget_status.setToolTip('\n'.join(lines))

    def update_search_usage(self):
        self.search_usage_timer.stop()
        rows = self.store.search_usage()
        counts = {row['provider']: row['calls'] for row in rows}
        # The fields already hold the current credentials. A key edit must not
        # synchronously reread WinVault or inherit verification of the old key.
        keys = {name: control.text().strip() for name, control in self.source_keys.items()}
        bulk_status = hasattr(self.research, 'provider_statuses')
        states = self.research.provider_statuses(self.source_status, keys=keys) if bulk_status else {}
        for name, widget in self.source_status.items():
            state = states.get(name, {}) if bulk_status else (
                self.research.provider_status(name) if hasattr(self.research, 'provider_status') else {})
            enabled = self.source_enabled[name].isChecked()
            usable = (enabled and name not in UNVERIFIABLE_KEYS
                      and not (name == 'firecrawl' and keys.get(name))
                      and (name not in KEYED_SOURCES or name == 'firecrawl' or keys.get(name)))
            text = 'Работает' if usable and state.get('status') == 'Работает' and state.get('checked_at') else 'Неактивен'
            if name == self._checking_source:
                text = 'Проверяется…'
            widget.setText(text)
            widget.setStyleSheet('color: ' + COLORS['success' if text == 'Работает' else 'muted'] + ';')
            widget.setToolTip(state.get('message', 'Нажмите «Проверить» для проверки источника.')
                              if enabled else 'Источник отключён.')
            self.source_checks[name].setEnabled(name not in UNVERIFIABLE_KEYS and not self.search_check_busy
                                                and self.research_cancel is None)
            self.source_checks[name].setToolTip('Проверить подключение и условия бесплатного доступа')
            quota = state.get('quota')
            balance = str(quota) if quota is not None else 'неизвестен'
            self.source_usage[name].setText(f'Учтено запросов: {counts.get(name, 0)} · Остаток квоты: {balance}')
        mode = (self.research.search_mode(keys=keys) if bulk_status else self.research.search_mode()) if hasattr(self.research, 'search_mode') else 'Режим поиска: базовый — без API-ключей'
        self.search_mode_label.setText(mode)
        self.search_status.setText('Учтены запросы этого приложения. Остаток доступен только если его сообщил провайдер.')
        self.search_status.setToolTip('Локальный счётчик не подтверждает отсутствие оплаты у провайдера.')

    def test_ai(self):
        if self._foreground_worker is not None:
            return
        if not self.giga_key.text().strip():
            self.ai_status.setText('Нет ключа. Введите ключ авторизации GigaChat и нажмите «Проверить».')
            self.guide('Введите ключ GigaChat в настройках и нажмите «Проверить».', settings=True)
            return
        if not self.save_settings():
            return
        self.ai_test.setEnabled(False)
        generation = self.store.get_setting('ai.connection_generation', '')
        token = self._settings_cancel = threading.Event()
        self.ai_status.setText('Проверяем подключение GigaChat…')
        def failed(message):
            if generation != self.store.get_setting('ai.connection_generation', ''):
                return
            self.ai_status.setText(message)
            self.guide(message, settings=True, tone='error')
        def succeeded(result):
            if generation == self.store.get_setting('ai.connection_generation', ''):
                if isinstance(result, dict):
                    settings = {'ai.' + key: result[key] for key in ('models', 'balance', 'checked_at')}
                    if self.ai_model.currentText() not in result['models']:
                        settings['ai.model'] = result['models'][0]
                    apply_settings(self.store, self.secrets, settings, {})
                self.update_ai_status()
        def finished():
            self._settings_cancel = None
            self.ai_test.setEnabled(True)
        def cancel():
            token.set()
            finished()
            self.update_ai_status()
        self.submit(lambda emit: self.ai.test(expected_generation=generation, cancel=token, persist=False),
                    succeeded, failed=failed, finished=finished, busy_message='Проверяем подключение GigaChat',
                    cancel=cancel, discard_on_cancel=True)

    def test_search(self, name=None):
        if self._foreground_worker is not None:
            return
        if self.research_cancel is not None or self.search_check_busy:
            self.guide('Дождитесь завершения текущего поиска.')
            return
        name = name if isinstance(name, str) else 'firecrawl'
        if name in UNVERIFIABLE_KEYS:
            return
        if name in self.source_keys and name != 'firecrawl' and not self.source_keys[name].text().strip():
            self.guide('Введите API-ключ выбранного источника в настройках.', settings=True)
            return
        enabled = self.source_enabled[name].isChecked()
        key_widget = self.source_keys.get(name)
        checked_key = key_widget.text().strip() if key_widget is not None else None
        key_generation = self._source_key_generations.get(name)
        credentials = {name + '_key': checked_key} if key_widget is not None else {}
        try:
            apply_settings(self.store, self.secrets, {f'search.{name}_enabled': enabled}, credentials)
        except Exception as exc:
            error_id = log_exception('Настройки источника', exc)
            self.guide(humanize_error(exc, error_id), settings=True, tone='error')
            return
        self.search_check_busy = True
        self._checking_source = name
        token = self._settings_cancel = threading.Event()
        self.update_search_usage()
        def done(result):
            if key_widget is not None and (key_widget.text().strip() != checked_key
                    or self._source_key_generations.get(name) != key_generation
                    or self.secrets.get(name + '_key') != checked_key):
                return
            if isinstance(result, dict):
                apply_settings(self.store, self.secrets, result['settings'], {})
                self.guide(result['message'], settings=True, tone='error' if result.get('failed') else 'info')
            else:
                self.guide(str(result), settings=True)
        def failed(message):
            self.guide(message, settings=True, tone='error')
        def finished():
            self._settings_cancel = None
            self._checking_source = None
            self.search_check_busy = False
            if not self._closing:
                self.update_search_usage()
        def cancel():
            token.set()
            finished()
        def verify(emit):
            return ResearchService(self.store, self.secrets).test_provider(name, cancel=token)
        self.submit(verify, done,
                    failed=failed, finished=finished, busy_message='Проверяем поисковый источник',
                    cancel=cancel, discard_on_cancel=True)

    def test_mail(self):
        if self._foreground_worker is not None:
            return
        if self.mail_busy:
            self.guide('Подключение почты уже проверяется. Дождитесь результата.')
            return
        email, password = self.mail_email.text().strip().casefold(), self.mail_password.text()
        if not email or not password.strip():
            self.mail_status.setText('Введите полный email и отдельный пароль приложения, затем нажмите «Подключить».')
            self.guide(self.mail_status.text(), settings=True)
            return
        try:
            values = self._mail_values(email, self.store.one('SELECT * FROM mail_accounts WHERE id=1') or {})
        except ValueError as exc:
            self.mail_error(str(exc))
            return
        first_connection = self.store.get_setting('mail.warmup_account', '') != email
        self.mail_cancel = token = threading.Event()
        self.mail_busy = True
        self.mail_test.setEnabled(False)
        self.mail_status.setText('Проверяем…')
        def verify(emit):
            return {'sent_folder': self.mail.verify_connection(values, password, token)}

        def connected(result):
            if not self.save_settings(verified_mail=(values, password, result['sent_folder'])):
                self.mail_status.setText('Настройки почты не сохранены.')
            elif first_connection:
                self.mail_warmup.show()
                self.store.set_setting('mail.warmup_account', email)

        def cancel():
            token.set()
            account = self.store.one('SELECT connected FROM mail_accounts WHERE id=1') or {}
            self.mail_status.setText('Подключено' if account.get('connected') else 'Не подключено')
            self.mail_finished()
        self.submit(verify, connected, failed=self.mail_error, finished=self.mail_finished,
                    busy_message='Подключаем почту', cancel=cancel, discard_on_cancel=True)

    def mail_error(self, message):
        self.mail_status.setText(message)
        self.guide(message, settings=True, tone='error')

    def mail_finished(self):
        self.mail_busy = False
        if not self._closing:
            self.mail_test.setEnabled(True)
            self.refresh_mail_button.setEnabled(True)
            account = self.store.one('SELECT connected FROM mail_accounts WHERE id=1') or {}
            self.mail_disconnect.setVisible(bool(account.get('connected')))
            self.refresh_companies()

    def sync_startup_mail(self):
        if self._closing:
            return
        if (self._foreground_worker is not None and self.research_cancel is None) or self.mail_busy:
            self.startup_mail_timer.start(1000)
            return
        self.sync_mail()

    def sync_mail(self, manual=False):
        if self._foreground_worker is not None and (manual or self.research_cancel is None):
            return
        if self._closing or self.mail_busy:
            if manual and not self._closing:
                self.guide('Проверка почты уже выполняется. Дождитесь результата.')
            return
        account = self.store.one('SELECT connected FROM mail_accounts WHERE id=1')
        if not account or not account['connected']:
            if manual:
                self.guide('Чтобы проверить ответы, подключите почту в настройках: email, пароль приложения → «Подключить».', settings=True)
            return
        self.mail_cancel.clear()
        self.mail_busy = True
        self.refresh_mail_button.setEnabled(False)
        def sync(emit):
            return self.mail.sync(self.mail_cancel)
        def synced(_result):
            pending = self.mail.pending_opt_outs()
            if pending:
                self.guide(f'Возможные просьбы об отписке: {len(pending)}. Откройте «Ещё → Проверить просьбы об отписке».')
            elif replies := self.mail.pending_reply_reviews():
                self.guide(f'Ответов с других адресов для проверки: {len(replies)}. Откройте «Ещё → Проверить ответы с других адресов».')
            elif manual:
                self.statusBar().showMessage(_result, 15000)
        self.submit(sync, synced, failed=self.mail_error if manual else lambda message: self.mail_status.setText(message),
                    finished=self.mail_finished, busy_message='Проверяем ответы' if manual else None, silent=True)

    def choose_sent_folder(self):
        if self.mail_busy or self._foreground_worker is not None:
            self.guide('Дождитесь завершения работы с почтой.')
            return
        self.mail_cancel.clear()
        self.mail_busy = True

        def choose(folders):
            current = self.store.one('SELECT sent_folder FROM mail_accounts WHERE id=1') or {}
            selected = next((i for i, (_, wire) in enumerate(folders) if wire == current.get('sent_folder')), 0)
            names = []
            for display, _ in folders:
                name, suffix = display, 2
                while name in names:
                    name = f'{display} ({suffix})'
                    suffix += 1
                names.append(name)
            name, accepted = QInputDialog.getItem(self, 'Отправленные письма', 'Выберите папку отправленных',
                                                  names, selected, False)
            if accepted:
                try:
                    self.mail.set_sent_folder(folders[names.index(name)][1])
                except Exception as exc:
                    self.mail_error(humanize_error(exc, log_exception('Выбор папки отправленных', exc)))
                    return
                self.mail_status.setText('Папка отправленных: ' + name)

        self.submit(lambda emit: self.mail.list_folders(self.mail_cancel), choose, failed=self.mail_error,
                    finished=self.mail_finished, busy_message='Загружаем папки почты')

    def choose_reply_folders(self):
        if self.mail_busy or self._foreground_worker is not None:
            self.guide('Дождитесь завершения работы с почтой.')
            return
        self.mail_cancel.clear()
        self.mail_busy = True

        def choose(folders):
            if not folders:
                self.mail_status.setText('Почтовый сервер не вернул дополнительных папок.')
                return
            account = self.store.one('SELECT * FROM mail_accounts WHERE id=1') or {}
            selected = set(self.mail.get_reply_folders(account))
            dialog = QDialog(self)
            dialog.setWindowTitle('Папки с ответами покупателей')
            layout = QVBoxLayout(dialog)
            layout.addWidget(label('Отметьте папки, куда фильтры перемещают входящие ответы.'))
            listing = QListWidget()
            for name, folder in folders:
                item = QListWidgetItem(name, listing)
                item.setData(Qt.ItemDataRole.UserRole, folder)
                item.setCheckState(Qt.CheckState.Checked if folder in selected else Qt.CheckState.Unchecked)
            layout.addWidget(listing)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
            buttons.button(QDialogButtonBox.StandardButton.Save).setText('Сохранить')
            buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('Отмена')
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                items = (listing.item(i) for i in range(listing.count()))
                self.mail.set_reply_folders([item.data(Qt.ItemDataRole.UserRole) for item in items
                                             if item.checkState() == Qt.CheckState.Checked])
                self.mail_status.setText('Папки ответов сохранены.')

        self.submit(lambda emit: self.mail.list_folders(self.mail_cancel, replies=True), choose, failed=self.mail_error,
                    finished=self.mail_finished, busy_message='Загружаем папки почты')

    def review_external_replies(self):
        if self.mail_busy:
            self.guide('Дождитесь завершения работы с почтой.')
            return
        replies = self.mail.pending_reply_reviews()
        if not replies:
            self.guide('Ответов с других адресов для проверки нет.')
            return
        for row in replies:
            box = QMessageBox(QMessageBox.Icon.Question, 'Ответ с другого адреса',
                              f"Привязать письмо к компании «{row['company']}» по товару «{row['product']}»?",
                              parent=self)
            box.setTextFormat(Qt.TextFormat.PlainText)
            received = datetime.fromisoformat(row['sent_at']).astimezone().strftime('%d.%m.%Y %H:%M')
            box.setInformativeText(f"Отправитель — {row['sender']}\nТема — {row['subject']}\n"
                                   f'Дата письма — {received}\n'
                                   'Сверьте письмо в почтовом ящике перед подтверждением.')
            yes = box.addButton('Привязать ответ', QMessageBox.ButtonRole.YesRole)
            no = box.addButton('Пропустить письмо', QMessageBox.ButtonRole.NoRole)
            later = box.addButton('Решить позже', QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(later)
            box.exec()
            choice = box.clickedButton()
            if choice not in (yes, no):
                break
            try:
                self.mail.resolve_reply_review(row['message_id'], confirmed=choice is yes)
            except Exception as exc:
                self.mail_error(humanize_error(exc, log_exception('Подтверждение ответа', exc)))
                break
        self.refresh_companies()

    def review_opt_outs(self):
        if self.mail_busy:
            self.guide('Дождитесь завершения работы с почтой.')
            return
        requests = self.mail.pending_opt_outs()
        if not requests:
            self.guide('Новых просьб об отписке нет.')
            return
        for row in requests:
            box = QMessageBox(QMessageBox.Icon.Question, 'Возможная просьба об отписке',
                              f"Запретить отправку на {row['sender']}?\nТема письма: {row['subject']}",
                              parent=self)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setInformativeText((row['body'] or '')[:500])
            yes = box.addButton('Запретить отправку', QMessageBox.ButtonRole.YesRole)
            no = box.addButton('Пропустить это письмо', QMessageBox.ButtonRole.NoRole)
            later = box.addButton('Решить позже', QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(later)
            box.exec()
            choice = box.clickedButton()
            if choice not in (yes, no):
                return
            try:
                self.mail.resolve_opt_out(row['id'], confirmed=choice is yes)
            except Exception as exc:
                self.mail_error(humanize_error(exc, log_exception('Подтверждение отписки', exc)))
                return
        self.refresh_companies()

    def disconnect_mail(self):
        if self._foreground_worker is not None:
            return
        if self.mail_busy:
            self.statusBar().showMessage('Дождитесь завершения работы с почтой.', 8000)
            return
        self.mail_busy = True
        def done(result):
            self.mail_password.clear()
            self.mail_status.setText('Не подключено')
            self.mail_warmup.hide()
        self.submit(lambda emit: self.mail.disconnect(), done, finished=self.mail_finished)

    def closeEvent(self, event):
        self._closing = True
        self.startup_mail_timer.stop()
        self.recovery_timer.stop()
        if self.workers or self.pool.activeThreadCount():
            self.timer.stop()
            self.refresh_timer.stop()
            if self.research_cancel is not None and not self.research_cancel.is_set():
                self.research_cancel.shutdown = True
                self.research_cancel.set()
            if self.maintenance_cancel is not None:
                self.maintenance_cancel.set()
            if getattr(self, '_settings_cancel', None) is not None:
                self._settings_cancel.set()
            if self._close_started is None:
                self._close_started = time.monotonic()
                self.mail_cancel.set()
                if self.mail_busy:
                    self.mail.cancel_network()
                self.tabs.setEnabled(False)
                message = 'Завершаем текущую операцию…'
                self.action_notice.setText(message)
                self.action_row.show()
                if self.busy_overlay.isVisible():
                    self.busy_overlay.message.setText(message)
                self.statusBar().showMessage(message)
                self.close_timer.start()
            event.ignore()
        else:
            self.timer.stop()
            self.refresh_timer.stop()
            self.close_timer.stop()
            self.ai.close()
            self.store.close()
            event.accept()

    def _finish_close(self):
        if not self.workers and self.pool.activeThreadCount() == 0:
            self.close()
        elif time.monotonic() - self._close_started >= 10:
            self.busy_overlay.stop()
            self.force_close_button.show()

    def force_close(self):
        if not confirm(self, 'Закрыть принудительно?',
                       'Операции в фоне будут прерваны. При следующем запуске проверьте письма с неизвестным статусом.',
                       'Закрыть принудительно'):
            return
        if not self.workers and not self.pool.activeThreadCount():
            self.close()
            return
        # Exit all threads together. SQLite recovers unfinished transactions,
        # and the next Store launch marks interrupted sends as uncertain.
        os._exit(0)


def acquire_lock(lock):
    lock.setStaleLockTime(0)
    if lock.tryLock(0):
        return True
    if lock.error() != QLockFile.LockError.LockFailedError:
        raise OSError('Не удалось открыть файл блокировки приложения.')
    pid, hostname, process = lock.getLockInfo()
    if pid > 0 and hostname and process:
        QMessageBox.information(None, 'SALES MANAGER FIRST', f'Приложение уже открыто (PID {pid}).')
        return False
    if not confirm(None, 'Блокировка приложения',
                   'Файл блокировки повреждён. Если предыдущий экземпляр приложения закрыт, снимите блокировку.',
                   'Снять блокировку'):
        return False
    if lock.tryLock(0):
        return True
    pid, hostname, process = lock.getLockInfo()
    if (pid <= 0 or not hostname or not process) and lock.removeStaleLockFile() and lock.tryLock(0):
        return True
    QMessageBox.information(None, 'SALES MANAGER FIRST', 'Блокировка ещё действует. Проверьте, закрыт ли другой экземпляр.')
    return False


def run():
    root = app_data_directory()
    logging_ready = configure_diagnostics(root)
    application = QApplication.instance() or QApplication(sys.argv)
    configure_application(application)
    lock = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(root / 'application.lock'))
        if not acquire_lock(lock):
            log_app_exit(0)
            return 0
        window = Window()
    except Exception as exc:
        error_id = log_exception('Запуск приложения', exc)
        QMessageBox.critical(None, 'Не удалось открыть приложение', humanize_error(exc, error_id))
        if lock is not None and lock.isLocked():
            lock.unlock()
        log_app_exit(1)
        return 1
    previous_hook = sys.excepthook

    def show_unhandled(error_type, exc, traceback):
        if not isinstance(exc, Exception):
            previous_hook(error_type, exc, traceback)
            return
        error_id = log_exception('Интерфейс приложения', exc)
        QMessageBox.critical(window, 'Ошибка приложения', humanize_error(exc, error_id))

    sys.excepthook = show_unhandled
    exit_code = 1
    try:
        window.show()
        if not logging_ready:
            window.guide('Не удалось открыть журнал приложения. Проверьте доступ к папке logs '
                         'и свободное место на диске.', tone='error')
        window.start_maintenance(startup=True)
        exit_code = application.exec()
        return exit_code
    finally:
        sys.excepthook = previous_hook
        try:
            close_provider_http()
        finally:
            log_app_exit(exit_code)
            lock.unlock()
